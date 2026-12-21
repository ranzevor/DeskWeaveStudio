use deskweave_platform_api::{
    DesktopSession, EmergencyHotkey, EmergencyHotkeyEvent, EmergencyHotkeyListener, PlatformError,
};
use ed25519_dalek::{Signature, VerifyingKey};
use serde::Serialize;
use serde_json::{Map, Value};
use std::io;
use std::process;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use crate::lease::{EmergencyUnlock, LeaseCoordinator};
use crate::native::{
    DeadlineIo, DeadlineReader, DeadlineWriter, SessionListener, SessionRead, SessionStream,
    SessionWrite, StopSignal,
};
use crate::protocol::{
    AttachChallenge, AttachHello, AttachReady, AttachRegistration, ConfirmationChallenge,
    ConfirmationClaim, ConfirmationError, ConfirmationRegister, ConfirmationRegistered,
    EmergencyAction, EmergencyAuthorization, EmergencyConfirmationClaim, EmergencyRedemption,
    ErrorBody, ErrorResponse, MAX_CONTROL_FRAME, MAX_FRAME, Pong, SuccessResponse, VERSION,
    attach_ready_proof, constant_time_eq, generate_session_id, is_hex, looks_like_protocol_version,
    parse_object, parse_strict_object, read_frame, sha256_hex, valid_envelope_id,
    valid_method_name, valid_workspace_id, write_frame,
};

use crate::resource_channel::{ResourceAccess, ResourceHub};
use crate::resources::Owner;

pub(crate) const MAX_CLIENTS: usize = 32;
pub(crate) const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(10);
pub(crate) const FRAME_READ_TIMEOUT: Duration = Duration::from_secs(10);
const WRITE_TIMEOUT: Duration = Duration::from_secs(10);
const MAX_DEADLINE_MS: u64 = 86_400_000;
const MAX_IN_FLIGHT_PER_SESSION: usize = 8;
const MAX_IN_FLIGHT_PAUSE: usize = 4;
const MAX_IN_FLIGHT_RELEASE: usize = 4;
const MAX_IN_FLIGHT_RENEW: usize = 4;
const MAX_IN_FLIGHT_QUERY: usize = 4;
const MAX_IN_FLIGHT_SEALS: usize = 2;
const EMERGENCY_CHALLENGE_TTL: Duration = Duration::from_secs(30);

pub(crate) struct ServerConfig {
    pub(crate) initial_engine_pid: u32,
    pub(crate) agent_epoch: String,
    pub(crate) scope: String,
    pub(crate) owner_identity: [String; 2],
    pub(crate) verification_key: VerifyingKey,
    pub(crate) idle_grace: Duration,
    pub(crate) handshake_timeout: Duration,
    pub(crate) frame_read_timeout: Duration,
    pub(crate) max_clients: usize,
    pub(crate) desktop: Arc<dyn DesktopSession>,
    pub(crate) native_emergency_hotkey: bool,
}

#[derive(Clone)]
pub(crate) struct SessionContext {
    pub(crate) agent_epoch: String,
    pub(crate) session_id: String,
    pub(crate) workspace_id: String,
}

struct ServerState {
    active_sessions: usize,
    total_connections: usize,
    attached_threads: usize,
    draining: bool,
    idle_since: Option<Instant>,
}

struct AttachedThreadGuard {
    shared: Arc<Shared>,
}

impl Drop for AttachedThreadGuard {
    fn drop(&mut self) {
        let mut state = self.shared.state.lock().unwrap();
        state.attached_threads -= 1;
        self.shared.changed.notify_all();
    }
}

struct Shared {
    config: ServerConfig,
    state: Mutex<ServerState>,
    changed: Condvar,
    stop: StopSignal,
    leases: Arc<LeaseCoordinator>,
    resources: Arc<ResourceHub>,
}

impl Shared {
    fn is_draining(&self) -> bool {
        self.state.lock().unwrap().draining
    }
}

struct ConnectionSlot {
    shared: Arc<Shared>,
    engine_pid: u32,
    authenticated: bool,
}

impl ConnectionSlot {
    fn promote(&mut self) -> bool {
        let mut state = self.shared.state.lock().unwrap();
        if state.draining {
            return false;
        }
        state.active_sessions += 1;
        state.idle_since = None;
        self.authenticated = true;
        self.shared.changed.notify_all();
        true
    }
}

impl Drop for ConnectionSlot {
    fn drop(&mut self) {
        let mut state = self.shared.state.lock().unwrap();
        if self.authenticated {
            state.active_sessions -= 1;
            if state.active_sessions == 0 {
                state.idle_since = Some(Instant::now());
            }
        }
        state.total_connections -= 1;
        self.shared.changed.notify_all();
    }
}

fn serialize_error(reply_to: &str, code: &str, message: &str, retry: &str) -> io::Result<Vec<u8>> {
    serialize_rpc_error(reply_to, code, message, retry, false)
}

fn serialize_rpc_error(
    reply_to: &str,
    code: &str,
    message: &str,
    retry: &str,
    segment_not_admitted: bool,
) -> io::Result<Vec<u8>> {
    let response = ErrorResponse {
        protocol_version: "1.0",
        kind: "response",
        reply_to,
        ok: false,
        error: ErrorBody {
            code,
            message,
            retry,
            details: segment_not_admitted.then(|| serde_json::json!({"segmentAdmitted": false})),
        },
    };
    serde_json::to_vec(&response).map_err(io::Error::other)
}

fn serialize_success<T: Serialize>(reply_to: &str, result: T) -> io::Result<Vec<u8>> {
    let response = SuccessResponse {
        protocol_version: "1.0",
        kind: "response",
        reply_to,
        ok: true,
        result,
    };
    let payload = serde_json::to_vec(&response).map_err(io::Error::other)?;
    if payload.len() > MAX_CONTROL_FRAME {
        return serialize_error(
            reply_to,
            "LIMIT_EXCEEDED",
            "Agent 响应超出控制帧预算。",
            "never",
        );
    }
    Ok(payload)
}

fn serialize_result<T: Serialize>(
    id: &str,
    res: Result<T, deskweave_platform_api::PlatformError>,
) -> io::Result<Vec<u8>> {
    match res {
        Ok(value) => serialize_success(id, value),
        Err(error) => serialize_error(id, error.code, &error.message, error.retry),
    }
}

#[derive(Clone)]
struct ConfirmationAuthority {
    verification_key: VerifyingKey,
    owner_identity: [String; 2],
    scope: String,
}

impl ConfirmationAuthority {
    fn from_config(config: &ServerConfig) -> Self {
        Self {
            verification_key: config.verification_key,
            owner_identity: config.owner_identity.clone(),
            scope: config.scope.clone(),
        }
    }

    #[cfg(test)]
    fn test() -> Self {
        Self {
            verification_key: ed25519_dalek::SigningKey::from_bytes(&[0; 32]).verifying_key(),
            owner_identity: ["test".to_owned(), "test".to_owned()],
            scope: "test".to_owned(),
        }
    }

    fn verify_signature(&self, claim: &str, signature: &[u8]) -> Result<(), PlatformError> {
        if !(1..=MAX_FRAME).contains(&claim.len()) {
            return Err(PlatformError::invalid_argument(
                "确认声明长度超出允许范围。",
            ));
        }
        let signature = Signature::from_slice(signature)
            .map_err(|_| PlatformError::new("ACCESS_DENIED", "确认声明签名格式无效。"))?;
        self.verification_key
            .verify_strict(claim.as_bytes(), &signature)
            .map_err(|_| PlatformError::new("ACCESS_DENIED", "确认声明宿主签名验证失败。"))
    }

    fn check_emergency_origin(
        &self,
        claim: &EmergencyConfirmationClaim,
        ctx: &SessionContext,
    ) -> Result<(), PlatformError> {
        let origin = &claim.origin;
        if claim.kind != "deskweave/agent-emergency-confirmation/v1"
            || claim.agent_pid != process::id()
            || claim.owner != self.owner_identity
            || claim.scope != self.scope
            || origin.agent_epoch != ctx.agent_epoch
            || origin.session_id != ctx.session_id
            || origin.workspace_id != ctx.workspace_id
            || !valid_envelope_id(&origin.window_id)
            || !valid_envelope_id(&origin.client_id)
        {
            return Err(PlatformError::new(
                "ACCESS_DENIED",
                "急停确认的 Agent 实例、连接或本地发起者不匹配。",
            ));
        }
        Ok(())
    }

    fn redeem_emergency<'a>(
        &self,
        ctx: &SessionContext,
        action: EmergencyAction,
        request_id: &str,
        request: &'a EmergencyRedemption,
    ) -> Result<EmergencyUnlock<'a>, PlatformError> {
        if request.expected_generation > deskweave_platform_api::MAX_SAFE_INT
            || request.confirmation_grant.len() != 32
            || !request
                .confirmation_grant
                .bytes()
                .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
        {
            return Err(PlatformError::invalid_argument(
                "急停确认能力或代次格式无效。",
            ));
        }
        self.verify_signature(&request.local_proof.claim, &request.local_proof.signature)?;
        let claim =
            parse_object::<EmergencyConfirmationClaim>(request.local_proof.claim.as_bytes())
                .map_err(|_| PlatformError::invalid_argument("急停兑换声明格式无效。"))?;
        self.check_emergency_origin(&claim, ctx)?;
        if claim.purpose != action
            || claim.expected_generation != request.expected_generation
            || !matches!(&claim.authorization, EmergencyAuthorization::Redeem {
                confirmation_grant,
                request_id: signed_id,
            } if confirmation_grant == &request.confirmation_grant && signed_id == request_id)
        {
            return Err(PlatformError::new(
                "ACCESS_DENIED",
                "急停兑换声明与确认能力、代次或用途不匹配。",
            ));
        }
        Ok(EmergencyUnlock {
            action,
            expected_generation: request.expected_generation,
            grant: &request.confirmation_grant,
            origin: claim.origin,
        })
    }
}

struct ValidatedRequest {
    id: String,
    method: String,
    deadline: Instant,
    write_budget: Duration,
    params: Map<String, Value>,
}

enum EnvelopeCheck {
    Valid(ValidatedRequest),
    EarlyResponse(Vec<u8>, Duration),
}

fn validate_request_envelope(
    map: &Map<String, Value>,
    ctx: &SessionContext,
) -> io::Result<EnvelopeCheck> {
    let reply_to = map
        .get("id")
        .and_then(Value::as_str)
        .filter(|value| valid_envelope_id(value))
        .unwrap_or("invalid");
    let reject = |code, message| {
        serialize_rpc_error(
            reply_to,
            code,
            message,
            "never",
            map.get("method").and_then(Value::as_str) == Some("segment.submit"),
        )
    };

    if map.len() != 8
        || !map.contains_key("protocolVersion")
        || !map.contains_key("kind")
        || !map.contains_key("id")
        || !map.contains_key("session")
        || !map.contains_key("workspace")
        || !map.contains_key("method")
        || !map.contains_key("deadlineMs")
        || !map.contains_key("params")
    {
        return Ok(EnvelopeCheck::EarlyResponse(
            reject("INVALID_ARGUMENT", "请求信封字段无效。")?,
            WRITE_TIMEOUT,
        ));
    }

    let Some(version) = map.get("protocolVersion").and_then(Value::as_str) else {
        return Ok(EnvelopeCheck::EarlyResponse(
            reject("INVALID_ARGUMENT", "协议版本类型无效。")?,
            WRITE_TIMEOUT,
        ));
    };
    if version != "1.0" {
        let code = if looks_like_protocol_version(version) {
            "PROTOCOL_UNSUPPORTED"
        } else {
            "INVALID_ARGUMENT"
        };
        return Ok(EnvelopeCheck::EarlyResponse(
            reject(code, "Agent 控制协议版本不受支持。")?,
            WRITE_TIMEOUT,
        ));
    }

    let Some(id) = map.get("id").and_then(Value::as_str) else {
        return Ok(EnvelopeCheck::EarlyResponse(
            reject("INVALID_ARGUMENT", "请求标识无效。")?,
            WRITE_TIMEOUT,
        ));
    };
    let Some(session) = map.get("session").and_then(Value::as_str) else {
        return Ok(EnvelopeCheck::EarlyResponse(
            reject("INVALID_ARGUMENT", "会话标识无效。")?,
            WRITE_TIMEOUT,
        ));
    };
    let Some(workspace) = map.get("workspace").and_then(Value::as_str) else {
        return Ok(EnvelopeCheck::EarlyResponse(
            reject("INVALID_ARGUMENT", "工作空间标识无效。")?,
            WRITE_TIMEOUT,
        ));
    };
    let Some(method) = map.get("method").and_then(Value::as_str) else {
        return Ok(EnvelopeCheck::EarlyResponse(
            reject("INVALID_ARGUMENT", "方法名称无效。")?,
            WRITE_TIMEOUT,
        ));
    };
    let Some(deadline_ms) = map
        .get("deadlineMs")
        .and_then(Value::as_u64)
        .filter(|ms| (1..=MAX_DEADLINE_MS).contains(ms))
    else {
        return Ok(EnvelopeCheck::EarlyResponse(
            reject("INVALID_ARGUMENT", "请求时限无效。")?,
            WRITE_TIMEOUT,
        ));
    };
    let Some(params) = map.get("params").and_then(Value::as_object) else {
        return Ok(EnvelopeCheck::EarlyResponse(
            reject("INVALID_ARGUMENT", "请求参数必须为对象。")?,
            WRITE_TIMEOUT,
        ));
    };

    if !valid_envelope_id(id)
        || !valid_envelope_id(session)
        || !valid_workspace_id(workspace)
        || !valid_method_name(method)
    {
        return Ok(EnvelopeCheck::EarlyResponse(
            reject("INVALID_ARGUMENT", "请求信封格式无效。")?,
            WRITE_TIMEOUT,
        ));
    }

    let write_budget = Duration::from_millis(deadline_ms).min(WRITE_TIMEOUT);
    let deadline = Instant::now() + Duration::from_millis(deadline_ms);

    if !constant_time_eq(session.as_bytes(), ctx.session_id.as_bytes())
        || workspace != ctx.workspace_id
    {
        return Ok(EnvelopeCheck::EarlyResponse(
            reject("ACCESS_DENIED", "请求会话或工作空间与已认证连接不匹配。")?,
            write_budget,
        ));
    }

    Ok(EnvelopeCheck::Valid(ValidatedRequest {
        id: id.to_owned(),
        method: method.to_owned(),
        deadline,
        write_budget,
        params: params.clone(),
    }))
}

#[allow(clippy::too_many_arguments)]
fn execute_validated_request(
    req: &ValidatedRequest,
    ctx: &SessionContext,
    authority: &ConfirmationAuthority,
    desktop: &dyn DesktopSession,
    leases: &LeaseCoordinator,
    is_draining: &dyn Fn() -> bool,
    session_closing: &AtomicBool,
    session_stop: &StopSignal,
    resources: Option<&ResourceAccess>,
) -> io::Result<Vec<u8>> {
    let id = &req.id;
    let params = &req.params;
    match req.method.as_str() {
        "resource.prepare" | "resource.seal" => {
            let Some(access) = resources else {
                return serialize_error(id, "RESOURCE_DENIED", "轨迹资源连接不可用。", "never");
            };
            if session_stop.is_triggered()
                || session_closing.load(Ordering::Acquire)
                || is_draining()
            {
                return serialize_error(id, "SESSION_UNAVAILABLE", "控制会话已结束。", "never");
            }
            if Instant::now() >= req.deadline {
                return serialize_error(id, "DEADLINE_EXCEEDED", "轨迹资源请求已超时。", "never");
            }
            let result = if req.method == "resource.prepare" {
                access.hub.store.prepare(&access.owner, params)
            } else {
                access.hub.store.seal(&access.owner, params, req.deadline)
            };
            serialize_result(id, result)
        }
        "emergency.stop" => serialize_result(id, leases.handle_emergency_stop(params, desktop)),
        "emergency.status" => serialize_result(
            id,
            leases.handle_emergency_status(params, desktop, req.deadline),
        ),
        "emergency.kde.context" | "emergency.xorg.context" => {
            if !params.is_empty() {
                return serialize_error(
                    id,
                    "INVALID_ARGUMENT",
                    "窗口上下文查询不接受额外参数。",
                    "never",
                );
            }
            let probe = deskweave_platform_api::ProbeDeadline::new(
                Some(req.deadline),
                Some(session_stop.probe_cancel()),
            );
            if req.method == "emergency.xorg.context" {
                serialize_result(id, desktop.emergency().x11_window_context(&probe))
            } else {
                serialize_result(id, desktop.emergency().kde_window_context(&probe))
            }
        }
        "emergency.rearm" | "emergency.takeover.complete" => {
            let action = if req.method == "emergency.rearm" {
                EmergencyAction::Rearm
            } else {
                EmergencyAction::CompleteTakeover
            };
            let result =
                serde_json::from_value::<EmergencyRedemption>(Value::Object(params.clone()))
                    .map_err(|_| PlatformError::invalid_argument("急停兑换参数格式无效。"))
                    .and_then(|redemption| {
                        let unlock = authority.redeem_emergency(ctx, action, id, &redemption)?;
                        let unavailable = || {
                            is_draining()
                                || session_closing.load(Ordering::Acquire)
                                || session_stop.is_triggered()
                        };
                        leases.handle_emergency_unlock(unlock, desktop, &unavailable, req.deadline)
                    });
            serialize_result(id, result)
        }
        "desktop.capabilities" => {
            if !params.is_empty() {
                return serialize_error(
                    id,
                    "INVALID_ARGUMENT",
                    "desktop.capabilities 不接受额外参数。",
                    "never",
                );
            }
            match leases.handle_desktop_capabilities_with_context(
                desktop,
                Some(req.deadline),
                Some(session_stop.probe_cancel()),
            ) {
                Ok(snapshot) => {
                    if snapshot.validate().is_err() {
                        return serialize_error(
                            id,
                            "INTERNAL_ERROR",
                            "Desktop Agent 生成的平台能力摘要不符合契约。",
                            "never",
                        );
                    }
                    serialize_success(id, snapshot)
                }
                Err(error) => serialize_error(id, error.code, &error.message, error.retry),
            }
        }
        "desktop.topology" => {
            if !params.is_empty() {
                return serialize_error(
                    id,
                    "INVALID_ARGUMENT",
                    "desktop.topology 不接受额外参数。",
                    "never",
                );
            }
            match leases.handle_desktop_topology_with_context(
                desktop,
                Some(req.deadline),
                Some(session_stop.probe_cancel()),
            ) {
                Ok(topology) => {
                    if topology.validate().is_err() {
                        return serialize_error(
                            id,
                            "INTERNAL_ERROR",
                            "Desktop Agent 生成的显示拓扑不符合契约。",
                            "never",
                        );
                    }
                    serialize_success(id, topology)
                }
                Err(error) => serialize_error(id, error.code, &error.message, error.retry),
            }
        }
        "target.bind" => serialize_result(
            id,
            leases.handle_target_bind_with_context(
                params,
                ctx,
                desktop,
                Some(req.deadline),
                Some(session_stop.probe_cancel()),
            ),
        ),
        "lease.acquire" => serialize_result(
            id,
            leases.handle_lease_acquire_with_close_and_cancel(
                params,
                ctx,
                desktop,
                is_draining,
                session_closing,
                req.deadline,
                Some(session_stop.probe_cancel()),
            ),
        ),
        "lease.renew" => serialize_result(
            id,
            leases.handle_lease_renew_with_context(
                params,
                ctx,
                desktop,
                req.deadline,
                Some(session_stop.probe_cancel()),
            ),
        ),
        "lease.release" => serialize_result(
            id,
            leases.handle_lease_release_with_context(params, ctx, desktop, Some(req.deadline)),
        ),
        "lease.pause" => serialize_result(
            id,
            leases.handle_lease_pause_with_context(
                params,
                ctx,
                desktop,
                req.deadline,
                Some(session_stop.probe_cancel()),
            ),
        ),
        "lease.status" => serialize_result(id, leases.handle_lease_status(params, ctx, desktop)),
        "lease.resume" => serialize_result(
            id,
            leases.handle_lease_resume_with_context(
                params,
                ctx,
                desktop,
                req.deadline,
                Some(session_stop.probe_cancel()),
            ),
        ),
        "segment.submit" => match leases.handle_segment_submit_with_deadline(
            params,
            ctx,
            desktop,
            req.deadline,
            Some(session_stop.probe_cancel()),
            resources,
        ) {
            Ok(result) => serialize_success(id, result),
            Err(failure) => {
                let error = failure.error;
                serialize_rpc_error(
                    id,
                    error.code,
                    &error.message,
                    error.retry,
                    failure.not_admitted,
                )
            }
        },
        "segment.status" => {
            serialize_result(id, leases.handle_segment_status(params, ctx, desktop))
        }
        _ => serialize_error(id, "METHOD_UNAVAILABLE", "此 Agent 方法尚未实现。", "never"),
    }
}

fn read_session_frame_bytes<R: SessionRead>(
    reader: &mut R,
    max_bytes: usize,
    assembly_timeout: Duration,
    stop: &StopSignal,
) -> io::Result<Option<Vec<u8>>> {
    use std::io::Read as _;

    let mut prefix = [0_u8; 4];
    {
        let mut idle_io = DeadlineReader::new(reader, None, stop);
        loop {
            match idle_io.read(&mut prefix[..1]) {
                Ok(0) => return Ok(None),
                Ok(_) => break,
                Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                Err(error) => return Err(error),
            }
        }
    }
    let deadline = Some(Instant::now() + assembly_timeout);
    let mut framed_io = DeadlineReader::new(reader, deadline, stop);
    framed_io.read_exact(&mut prefix[1..])?;
    let size = u32::from_le_bytes(prefix) as usize;
    if !(1..=max_bytes).contains(&size) {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let mut payload = vec![0_u8; size];
    framed_io.read_exact(&mut payload)?;
    Ok(Some(payload))
}

struct SessionWriter<W: SessionWrite> {
    inner: Mutex<W>,
    broken: AtomicBool,
    session_stop: StopSignal,
}

impl<W: SessionWrite> SessionWriter<W> {
    fn new(writer: W, session_stop: StopSignal) -> Self {
        Self {
            inner: Mutex::new(writer),
            broken: AtomicBool::new(false),
            session_stop,
        }
    }

    fn poison_and_stop(&self) {
        self.broken.store(true, Ordering::Release);
        self.session_stop.trigger();
    }

    fn write_framed(&self, payload: &[u8], budget: Duration) -> io::Result<()> {
        use std::io::Write as _;

        let mut guard = self.inner.lock().unwrap();
        if self.broken.load(Ordering::Acquire) || self.session_stop.is_triggered() {
            return Err(io::ErrorKind::BrokenPipe.into());
        }
        let mut frame = Vec::with_capacity(4 + payload.len());
        frame.extend_from_slice(&(payload.len() as u32).to_le_bytes());
        frame.extend_from_slice(payload);
        let deadline = Some(Instant::now() + budget);
        let res = DeadlineWriter::new(&mut *guard, deadline, &self.session_stop).write_all(&frame);
        if res.is_err() {
            self.poison_and_stop();
        }
        res
    }

    fn write_json(
        &self,
        value: &impl Serialize,
        max_bytes: usize,
        budget: Duration,
    ) -> io::Result<()> {
        let payload = serde_json::to_vec(value)?;
        if !(1..=max_bytes).contains(&payload.len()) {
            return Err(io::ErrorKind::InvalidData.into());
        }
        self.write_framed(&payload, budget)
    }
}

struct ConfirmationServices<'a, W: SessionWrite> {
    ctx: &'a SessionContext,
    authority: &'a ConfirmationAuthority,
    desktop: &'a dyn DesktopSession,
    leases: &'a LeaseCoordinator,
    writer: &'a SessionWriter<W>,
}

fn handle_confirmation_register<W: SessionWrite>(
    raw: &[u8],
    challenge: Option<([u8; 32], Instant)>,
    svc: &ConfirmationServices<'_, W>,
) -> io::Result<()> {
    let send_err = |code: &str, message: &str, retry: &str| {
        svc.writer.write_json(
            &ConfirmationError {
                kind: "agent.confirmation.error",
                code,
                message,
                retry,
            },
            MAX_CONTROL_FRAME,
            WRITE_TIMEOUT,
        )
    };

    if raw.len() > MAX_FRAME * 2 {
        return send_err("INVALID_ARGUMENT", "确认登记请求超出大小限制。", "never");
    }
    let Ok(req) = parse_object::<ConfirmationRegister>(raw) else {
        return send_err("INVALID_ARGUMENT", "确认登记请求格式无效。", "never");
    };
    if req.kind != "agent.confirmation.register" {
        return send_err("INVALID_ARGUMENT", "确认登记请求类型无效。", "never");
    }
    if req.version != VERSION {
        return send_err(
            "PROTOCOL_UNSUPPORTED",
            "确认登记协议版本不受支持。",
            "never",
        );
    }
    let Some((nonce, issued_at)) = challenge else {
        return send_err(
            "RESOURCE_DENIED",
            "缺少有效的确认登记挑战或挑战已使用。",
            "never",
        );
    };
    if let Err(err) = svc.authority.verify_signature(&req.claim, &req.signature) {
        return send_err(err.code, &err.message, err.retry);
    }
    let signed = req.claim.as_bytes();
    let registration = if let Ok(claim) = parse_object::<EmergencyConfirmationClaim>(signed) {
        svc.authority.check_emergency_origin(&claim, svc.ctx).and_then(|()| {
            if !matches!(claim.authorization, EmergencyAuthorization::Register { nonce: value } if value == nonce)
                || issued_at.elapsed() >= EMERGENCY_CHALLENGE_TTL
            {
                return Err(PlatformError::new("ACCESS_DENIED", "急停确认登记挑战不匹配或已过期。"));
            }
            svc.leases.register_emergency_confirmation(
                claim.expected_generation, claim.origin, claim.purpose, svc.desktop,
            )
        })
    } else if let Ok(claim) = parse_object::<ConfirmationClaim>(signed) {
        if claim.kind != "deskweave/agent-confirmation/v1"
            || claim.agent_pid != process::id()
            || claim.agent_epoch != svc.ctx.agent_epoch
            || claim.owner != svc.authority.owner_identity
            || claim.scope != svc.authority.scope
            || claim.workspace_id != svc.ctx.workspace_id
            || claim.nonce != nonce
        {
            return send_err(
                "ACCESS_DENIED",
                "确认声明的进程、工作空间、所有者或一次性挑战不匹配。",
                "never",
            );
        }
        svc.leases
            .register_host_confirmation(svc.ctx, svc.desktop, &claim)
    } else {
        return send_err("INVALID_ARGUMENT", "确认声明内容格式无效。", "never");
    };

    match registration {
        Ok((grant, expires_in_ms)) => svc.writer.write_json(
            &ConfirmationRegistered {
                kind: "agent.confirmation.registered",
                confirmation_grant: &grant,
                expires_in_ms,
            },
            MAX_CONTROL_FRAME,
            WRITE_TIMEOUT,
        ),
        Err(err) => send_err(err.code, &err.message, err.retry),
    }
}

pub(crate) struct InFlightGuard(Arc<AtomicUsize>);

impl ResourceAccess {
    pub(crate) fn try_trajectory_check(&self) -> Option<InFlightGuard> {
        try_acquire_worker_slot(&self.hub.sealing, MAX_IN_FLIGHT_SEALS)
    }
}

impl Drop for InFlightGuard {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::AcqRel);
    }
}

fn try_acquire_worker_slot(counter: &Arc<AtomicUsize>, limit: usize) -> Option<InFlightGuard> {
    let mut observed = counter.load(Ordering::Acquire);
    loop {
        if observed >= limit {
            return None;
        }
        match counter.compare_exchange_weak(
            observed,
            observed + 1,
            Ordering::AcqRel,
            Ordering::Acquire,
        ) {
            Ok(_) => return Some(InFlightGuard(Arc::clone(counter))),
            Err(actual) => observed = actual,
        }
    }
}

#[cfg(test)]
#[test]
fn worker_slot_admission_is_atomic_at_the_concurrent_limit() {
    use std::sync::Barrier;

    const LIMIT: usize = 4;
    const CONTENDERS: usize = 16;

    let counter = Arc::new(AtomicUsize::new(0));
    let acquired = Arc::new(AtomicUsize::new(0));
    let start = Arc::new(Barrier::new(CONTENDERS + 1));
    let attempted = Arc::new(Barrier::new(CONTENDERS + 1));
    let finish = Arc::new(Barrier::new(CONTENDERS + 1));
    let mut workers = Vec::with_capacity(CONTENDERS);

    for _ in 0..CONTENDERS {
        let counter = Arc::clone(&counter);
        let acquired = Arc::clone(&acquired);
        let start = Arc::clone(&start);
        let attempted = Arc::clone(&attempted);
        let finish = Arc::clone(&finish);
        workers.push(thread::spawn(move || {
            start.wait();
            let guard = try_acquire_worker_slot(&counter, LIMIT);
            if guard.is_some() {
                acquired.fetch_add(1, Ordering::AcqRel);
            }
            attempted.wait();
            finish.wait();
            drop(guard);
        }));
    }

    start.wait();
    attempted.wait();
    assert_eq!(acquired.load(Ordering::Acquire), LIMIT);
    assert_eq!(counter.load(Ordering::Acquire), LIMIT);
    finish.wait();

    for worker in workers {
        worker.join().unwrap();
    }
    assert_eq!(counter.load(Ordering::Acquire), 0);
}

#[cfg(test)]
pub(crate) fn serve_session<S: SessionStream + 'static>(
    stream: S,
    ctx: &SessionContext,
    desktop: Arc<dyn DesktopSession>,
    frame_read_timeout: Duration,
    stop: &StopSignal,
) -> io::Result<()> {
    let authority = ConfirmationAuthority::test();
    let leases = Arc::new(LeaseCoordinator::new());
    let is_draining: Arc<dyn Fn() -> bool + Send + Sync> = Arc::new(|| false);
    serve_session_with_coordinator(
        stream,
        ctx,
        &authority,
        desktop,
        leases,
        is_draining,
        frame_read_timeout,
        stop,
        None,
    )
}

#[allow(clippy::too_many_arguments)]
fn serve_session_with_coordinator<S: SessionStream + 'static>(
    stream: S,
    ctx: &SessionContext,
    authority: &ConfirmationAuthority,
    desktop: Arc<dyn DesktopSession>,
    leases: Arc<LeaseCoordinator>,
    is_draining: Arc<dyn Fn() -> bool + Send + Sync>,
    frame_read_timeout: Duration,
    stop: &StopSignal,
    slot: Option<ConnectionSlot>,
) -> io::Result<()> {
    leases.attach_desktop(Arc::clone(&desktop));
    let session_stop = stop.child()?;
    let (mut reader, writer) = stream.split()?;
    let registration = slot
        .as_ref()
        .map(|slot| {
            slot.shared.resources.register(
                Owner {
                    engine_pid: slot.engine_pid,
                    session: ctx.session_id.clone(),
                    workspace_id: ctx.workspace_id.clone(),
                },
                &session_stop,
            )
        })
        .transpose()?;
    let resources = registration.as_ref().map(|r| &r.0);
    let writer = Arc::new(SessionWriter::new(writer, session_stop.clone()));
    let session_closing = Arc::new(AtomicBool::new(false));
    let in_flight_blocking = Arc::new(AtomicUsize::new(0));
    let in_flight_pause = Arc::new(AtomicUsize::new(0));
    let in_flight_release = Arc::new(AtomicUsize::new(0));
    let in_flight_renew = Arc::new(AtomicUsize::new(0));
    let in_flight_query = Arc::new(AtomicUsize::new(0));
    let mut pending_confirmation = None;
    let mut workers: Vec<thread::JoinHandle<()>> = Vec::new();

    let loop_result: io::Result<()> = loop {
        let raw = match read_session_frame_bytes(
            &mut reader,
            MAX_CONTROL_FRAME,
            frame_read_timeout,
            &session_stop,
        ) {
            Ok(Some(raw)) => raw,
            Ok(None) => break Ok(()),
            Err(err) => break Err(err),
        };
        let map = match parse_strict_object(&raw) {
            Ok(map) => map,
            Err(err) => break Err(err),
        };

        match map.get("kind").and_then(Value::as_str) {
            Some("agent.ping") => {
                if map.len() != 2
                    || map.get("agentEpoch").and_then(Value::as_str)
                        != Some(ctx.agent_epoch.as_str())
                {
                    break Err(io::ErrorKind::PermissionDenied.into());
                }
                if let Err(err) = writer.write_json(
                    &Pong {
                        kind: "agent.pong",
                        agent_epoch: &ctx.agent_epoch,
                    },
                    MAX_CONTROL_FRAME,
                    WRITE_TIMEOUT,
                ) {
                    break Err(err);
                }
            }
            Some("agent.confirmation.challenge.request") => {
                if map.len() != 1 {
                    if let Err(err) = writer.write_json(
                        &ConfirmationError {
                            kind: "agent.confirmation.error",
                            code: "INVALID_ARGUMENT",
                            message: "确认挑战请求包含无效字段。",
                            retry: "never",
                        },
                        MAX_CONTROL_FRAME,
                        WRITE_TIMEOUT,
                    ) {
                        break Err(err);
                    }
                    continue;
                }
                let mut nonce = [0_u8; 32];
                if getrandom::fill(&mut nonce).is_err() {
                    break Err(io::Error::other("getrandom failed"));
                }
                pending_confirmation = Some((nonce, Instant::now()));
                if let Err(err) = writer.write_json(
                    &ConfirmationChallenge {
                        kind: "agent.confirmation.challenge",
                        version: VERSION,
                        agent_epoch: &ctx.agent_epoch,
                        nonce,
                    },
                    MAX_CONTROL_FRAME,
                    WRITE_TIMEOUT,
                ) {
                    break Err(err);
                }
            }
            Some("agent.confirmation.register") => {
                let challenge = pending_confirmation.take();
                let svc = ConfirmationServices {
                    ctx,
                    authority,
                    desktop: desktop.as_ref(),
                    leases: leases.as_ref(),
                    writer: &writer,
                };
                if let Err(err) = handle_confirmation_register(&raw, challenge, &svc) {
                    break Err(err);
                }
            }
            Some("request") => match validate_request_envelope(&map, ctx) {
                Err(err) => break Err(err),
                Ok(EnvelopeCheck::EarlyResponse(payload, budget)) => {
                    if let Err(err) = writer.write_framed(&payload, budget) {
                        break Err(err);
                    }
                }
                Ok(EnvelopeCheck::Valid(req)) => {
                    let worker_slot = match req.method.as_str() {
                        "resource.seal" if resources.is_some() => {
                            let Some(guard) =
                                resources.and_then(ResourceAccess::try_trajectory_check)
                            else {
                                let payload = serialize_error(
                                    &req.id,
                                    "LIMIT_EXCEEDED",
                                    "并发轨迹校验数量超出上限。",
                                    "afterQuery",
                                )?;
                                if let Err(err) = writer.write_framed(&payload, req.write_budget) {
                                    break Err(err);
                                }
                                continue;
                            };
                            Some(guard)
                        }
                        "lease.release" => {
                            let Some(guard) =
                                try_acquire_worker_slot(&in_flight_release, MAX_IN_FLIGHT_RELEASE)
                            else {
                                let payload = serialize_error(
                                    &req.id,
                                    "LIMIT_EXCEEDED",
                                    "并发租约释放请求数量超出上限。",
                                    "afterQuery",
                                )?;
                                if let Err(err) = writer.write_framed(&payload, req.write_budget) {
                                    break Err(err);
                                }
                                continue;
                            };
                            Some(guard)
                        }
                        "lease.pause" => {
                            let Some(guard) =
                                try_acquire_worker_slot(&in_flight_pause, MAX_IN_FLIGHT_PAUSE)
                            else {
                                let payload = serialize_error(
                                    &req.id,
                                    "LIMIT_EXCEEDED",
                                    "并发租约暂停请求数量超出上限。",
                                    "afterQuery",
                                )?;
                                if let Err(err) = writer.write_framed(&payload, req.write_budget) {
                                    break Err(err);
                                }
                                continue;
                            };
                            Some(guard)
                        }
                        "lease.renew" => {
                            let Some(guard) =
                                try_acquire_worker_slot(&in_flight_renew, MAX_IN_FLIGHT_RENEW)
                            else {
                                let payload = serialize_error(
                                    &req.id,
                                    "LIMIT_EXCEEDED",
                                    "并发续租请求数量超出上限。",
                                    "afterQuery",
                                )?;
                                if let Err(err) = writer.write_framed(&payload, req.write_budget) {
                                    break Err(err);
                                }
                                continue;
                            };
                            Some(guard)
                        }
                        "desktop.capabilities"
                        | "target.bind"
                        | "desktop.topology"
                        | "emergency.kde.context"
                        | "emergency.xorg.context"
                        | "emergency.takeover.complete" => {
                            let Some(guard) =
                                try_acquire_worker_slot(&in_flight_query, MAX_IN_FLIGHT_QUERY)
                            else {
                                let payload = serialize_error(
                                    &req.id,
                                    "LIMIT_EXCEEDED",
                                    "并发原生查询请求数量超出上限。",
                                    "afterQuery",
                                )?;
                                if let Err(err) = writer.write_framed(&payload, req.write_budget) {
                                    break Err(err);
                                }
                                continue;
                            };
                            Some(guard)
                        }
                        "segment.submit" | "lease.acquire" | "lease.resume" => {
                            let Some(guard) = try_acquire_worker_slot(
                                &in_flight_blocking,
                                MAX_IN_FLIGHT_PER_SESSION,
                            ) else {
                                let payload = serialize_rpc_error(
                                    &req.id,
                                    "LIMIT_EXCEEDED",
                                    "并发会话操作请求数量超出上限。",
                                    "afterQuery",
                                    req.method == "segment.submit",
                                )?;
                                if let Err(err) = writer.write_framed(&payload, req.write_budget) {
                                    break Err(err);
                                }
                                continue;
                            };
                            Some(guard)
                        }
                        _ => None,
                    };

                    if let Some(guard) = worker_slot {
                        workers.retain(|h| !h.is_finished());
                        let err_id = req.id.clone();
                        let err_budget = req.write_budget;
                        let is_submit = req.method == "segment.submit";
                        let w_ctx = ctx.clone();
                        let w_authority = authority.clone();
                        let w_desktop = Arc::clone(&desktop);
                        let w_leases = Arc::clone(&leases);
                        let w_draining = Arc::clone(&is_draining);
                        let w_closing = Arc::clone(&session_closing);
                        let w_stop = session_stop.clone();
                        let w_writer = Arc::clone(&writer);
                        let w_resources = resources.cloned();
                        match thread::Builder::new().spawn(move || {
                            let _guard = guard;
                            if let Ok(payload) = execute_validated_request(
                                &req,
                                &w_ctx,
                                &w_authority,
                                w_desktop.as_ref(),
                                w_leases.as_ref(),
                                w_draining.as_ref(),
                                w_closing.as_ref(),
                                &w_stop,
                                w_resources.as_ref(),
                            ) {
                                let _ = w_writer.write_framed(&payload, req.write_budget);
                            }
                        }) {
                            Ok(handle) => workers.push(handle),
                            Err(_) => {
                                let payload = serialize_rpc_error(
                                    &err_id,
                                    "INTERNAL_ERROR",
                                    "无法分派会话执行工作线程。",
                                    "never",
                                    is_submit,
                                )?;
                                if let Err(err) = writer.write_framed(&payload, err_budget) {
                                    break Err(err);
                                }
                            }
                        }
                    } else {
                        let payload = execute_validated_request(
                            &req,
                            ctx,
                            authority,
                            desktop.as_ref(),
                            leases.as_ref(),
                            is_draining.as_ref(),
                            session_closing.as_ref(),
                            &session_stop,
                            resources,
                        )?;
                        if let Err(err) = writer.write_framed(&payload, req.write_budget) {
                            break Err(err);
                        }
                    }
                }
            },
            _ => break Err(io::ErrorKind::InvalidData.into()),
        }
    };

    writer.poison_and_stop();
    session_closing.store(true, Ordering::Release);
    drop(registration);
    leases.on_session_closed(&ctx.session_id, desktop.as_ref());
    for handle in workers {
        let _ = handle.join();
    }
    leases.on_session_closed(&ctx.session_id, desktop.as_ref());
    drop(slot);
    drop(reader);
    drop(writer);
    loop_result
}

fn verify_attach(
    hello: &AttachHello,
    peer_pid: u32,
    expected_nonce: &[u8; 32],
    config: &ServerConfig,
) -> io::Result<AttachRegistration> {
    if hello.kind != "agent.attach.hello" || hello.version != VERSION {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    let signature =
        Signature::from_slice(&hello.signature).map_err(|_| io::ErrorKind::PermissionDenied)?;
    config
        .verification_key
        .verify_strict(hello.registration.as_bytes(), &signature)
        .map_err(|_| io::ErrorKind::PermissionDenied)?;
    let registration: AttachRegistration = parse_object(hello.registration.as_bytes())?;
    if registration.kind != "deskweave/agent-attach/v1"
        || registration.engine_pid != peer_pid
        || registration.agent_pid != process::id()
        || registration.agent_epoch != config.agent_epoch
        || !valid_workspace_id(&registration.workspace_id)
        || registration.owner != config.owner_identity
        || registration.scope != config.scope
        || registration.nonce != *expected_nonce
        || !is_hex(&registration.proof_key_hash)
    {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    let expected_hash = sha256_hex(&hello.proof_key);
    if !constant_time_eq(
        expected_hash.as_bytes(),
        registration.proof_key_hash.as_bytes(),
    ) {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    Ok(registration)
}

fn handle_attached<S: SessionStream + 'static>(
    _thread_guard: AttachedThreadGuard,
    mut stream: S,
    peer_pid: u32,
    shared: Arc<Shared>,
    mut slot: ConnectionSlot,
) {
    let deadline = Some(Instant::now() + shared.config.handshake_timeout);
    let mut nonce = [0_u8; 32];
    if getrandom::fill(&mut nonce).is_err() {
        return;
    }
    {
        let mut io = DeadlineIo::new(&mut stream, deadline, &shared.stop);
        let challenge = AttachChallenge {
            kind: "agent.attach.challenge",
            version: VERSION,
            agent_epoch: &shared.config.agent_epoch,
            scope: &shared.config.scope,
            nonce,
        };
        if write_frame(&mut io, &challenge).is_err() {
            return;
        }
    }
    let hello = {
        let mut io = DeadlineIo::new(&mut stream, deadline, &shared.stop);
        match read_frame::<AttachHello>(&mut io) {
            Ok(Some(hello)) => hello,
            Ok(None) | Err(_) => return,
        }
    };
    let Ok(registration) = verify_attach(&hello, peer_pid, &nonce, &shared.config) else {
        return;
    };
    let Ok(session_id) = generate_session_id() else {
        return;
    };
    let transfer = if let Some(chunk) = &registration.resource_chunk {
        let Some((owner, stop)) =
            shared
                .resources
                .authorize_chunk(peer_pid, &registration.workspace_id, chunk)
        else {
            return;
        };
        Some((chunk, owner, stop))
    } else {
        if !slot.promote() {
            return;
        }
        None
    };
    let proof = attach_ready_proof(
        &hello.proof_key,
        peer_pid,
        process::id(),
        &registration.workspace_id,
        &shared.config.agent_epoch,
        &nonce,
        &session_id,
    );
    {
        let mut io = DeadlineIo::new(&mut stream, deadline, &shared.stop);
        let ready = AttachReady {
            kind: "agent.attach.ready",
            agent_epoch: &shared.config.agent_epoch,
            workspace_id: &registration.workspace_id,
            session: &session_id,
            proof,
        };
        if write_frame(&mut io, &ready).is_err() {
            return;
        }
    }
    if let Some((chunk, owner, stop)) = transfer {
        let _ = shared.resources.receive_chunk(
            &mut stream,
            chunk,
            &owner,
            &stop,
            shared.config.frame_read_timeout,
        );
        return;
    }
    let ctx = SessionContext {
        agent_epoch: shared.config.agent_epoch.clone(),
        session_id,
        workspace_id: registration.workspace_id,
    };
    let authority = ConfirmationAuthority::from_config(&shared.config);
    let drain_shared = Arc::clone(&shared);
    let _ = serve_session_with_coordinator(
        stream,
        &ctx,
        &authority,
        Arc::clone(&shared.config.desktop),
        Arc::clone(&shared.leases),
        Arc::new(move || drain_shared.is_draining()),
        shared.config.frame_read_timeout,
        &shared.stop,
        Some(slot),
    );
}

pub(crate) fn run<S: SessionStream + 'static, L: SessionListener + 'static>(
    initial: S,
    initial_session: SessionContext,
    listener: L,
    config: ServerConfig,
    stop: StopSignal,
) -> io::Result<()> {
    run_with_leases(
        initial,
        initial_session,
        listener,
        config,
        Arc::new(LeaseCoordinator::new()),
        stop,
    )
}

fn run_with_leases<S: SessionStream + 'static, L: SessionListener + 'static>(
    initial: S,
    initial_session: SessionContext,
    listener: L,
    config: ServerConfig,
    leases: Arc<LeaseCoordinator>,
    stop: StopSignal,
) -> io::Result<()> {
    leases.attach_desktop(Arc::clone(&config.desktop));
    let shared = Arc::new(Shared {
        config,
        state: Mutex::new(ServerState {
            active_sessions: 1,
            total_connections: 1,
            attached_threads: 0,
            draining: false,
            idle_since: None,
        }),
        changed: Condvar::new(),
        stop,
        leases,
        resources: Arc::default(),
    });
    let hotkey = start_emergency_hotkey(&shared.config, &shared.leases);
    let result = run_sessions_with_hotkey(initial, initial_session, listener, &shared, hotkey);
    shared.leases.drain_cleanups(shared.config.desktop.as_ref());
    result
}

fn start_emergency_hotkey(
    config: &ServerConfig,
    leases: &Arc<LeaseCoordinator>,
) -> Option<Box<dyn EmergencyHotkeyListener>> {
    if !config.native_emergency_hotkey {
        return None;
    }
    let active_leases = Arc::downgrade(leases);
    let desktop = Arc::downgrade(&config.desktop);
    let on_event = Box::new(move |event| {
        let (Some(leases), Some(desktop)) = (active_leases.upgrade(), desktop.upgrade()) else {
            return;
        };
        match event {
            EmergencyHotkeyEvent::Pressed => {
                let _ = leases.trigger_emergency_stop(desktop.as_ref());
            }
            EmergencyHotkeyEvent::ReadinessLost => {
                leases.on_emergency_hotkey_lost(desktop.as_ref())
            }
        }
    });
    let hotkey = EmergencyHotkey::default_for(config.desktop.os());
    config
        .desktop
        .emergency()
        .listen_for_hotkey(&hotkey, on_event)
        .ok()
}

fn run_sessions_with_hotkey<S: SessionStream + 'static, L: SessionListener + 'static>(
    initial: S,
    initial_session: SessionContext,
    listener: L,
    shared: &Arc<Shared>,
    hotkey: Option<Box<dyn EmergencyHotkeyListener>>,
) -> io::Result<()> {
    #[cfg(target_os = "macos")]
    if let Some(mut hotkey) = hotkey {
        // AppKit owns the process's main thread; IPC and input work use the existing service path.
        return thread::scope(|scope| {
            let service = thread::Builder::new()
                .name("deskweave-agent-ipc".to_owned())
                .spawn_scoped(scope, move || {
                    run_sessions(initial, initial_session, listener, shared)
                })?;
            hotkey.run_until(&|| service.is_finished() || shared.stop.is_triggered());
            drop(hotkey);
            service
                .join()
                .unwrap_or_else(|panic| std::panic::resume_unwind(panic))
        });
    }
    let result = run_sessions(initial, initial_session, listener, shared);
    drop(hotkey);
    result
}

fn run_sessions<S: SessionStream + 'static, L: SessionListener + 'static>(
    initial: S,
    initial_session: SessionContext,
    mut listener: L,
    shared: &Arc<Shared>,
) -> io::Result<()> {
    let initial_shared = Arc::clone(shared);
    let initial_slot = ConnectionSlot {
        shared: Arc::clone(shared),
        engine_pid: shared.config.initial_engine_pid,
        authenticated: true,
    };
    let initial_handle = thread::Builder::new().spawn(move || {
        let authority = ConfirmationAuthority::from_config(&initial_shared.config);
        let drain_shared = Arc::clone(&initial_shared);
        let _ = serve_session_with_coordinator(
            initial,
            &initial_session,
            &authority,
            Arc::clone(&initial_shared.config.desktop),
            Arc::clone(&initial_shared.leases),
            Arc::new(move || drain_shared.is_draining()),
            initial_shared.config.frame_read_timeout,
            &initial_shared.stop,
            Some(initial_slot),
        );
    })?;

    let expiry_shared = Arc::clone(shared);
    let expiry_handle = match thread::Builder::new().spawn(move || {
        expiry_shared
            .leases
            .drive_expiry_loop(expiry_shared.config.desktop.as_ref(), &expiry_shared.stop);
    }) {
        Ok(handle) => handle,
        Err(err) => {
            shared.stop.trigger();
            shared.leases.notify_all();
            let _ = initial_handle.join();
            return Err(err);
        }
    };

    let monitor_shared = Arc::clone(shared);
    let monitor_handle = match thread::Builder::new().spawn(move || {
        monitor_shared.leases.drive_target_monitor_loop(
            monitor_shared.config.desktop.as_ref(),
            &monitor_shared.stop,
        );
    }) {
        Ok(handle) => handle,
        Err(err) => {
            shared.stop.trigger();
            shared.leases.notify_all();
            let _ = expiry_handle.join();
            let _ = initial_handle.join();
            return Err(err);
        }
    };

    let accept_shared = Arc::clone(shared);
    let accept_handle = match thread::Builder::new().spawn(move || {
        while !accept_shared.stop.is_triggered() {
            let (stream, peer_pid) = match listener.accept(&accept_shared.stop) {
                Ok(accepted) => accepted,
                Err(_) => break,
            };
            let (slot, thread_guard) = {
                let mut state = accept_shared.state.lock().unwrap();
                if state.draining || state.total_connections >= accept_shared.config.max_clients {
                    continue;
                }
                state.total_connections += 1;
                state.attached_threads += 1;
                (
                    ConnectionSlot {
                        shared: Arc::clone(&accept_shared),
                        engine_pid: peer_pid,
                        authenticated: false,
                    },
                    AttachedThreadGuard {
                        shared: Arc::clone(&accept_shared),
                    },
                )
            };
            let worker_shared = Arc::clone(&accept_shared);
            let _ = thread::Builder::new().spawn(move || {
                handle_attached(thread_guard, stream, peer_pid, worker_shared, slot)
            });
        }
        drop(listener);
    }) {
        Ok(handle) => handle,
        Err(err) => {
            shared.stop.trigger();
            shared.leases.notify_all();
            let _ = monitor_handle.join();
            let _ = expiry_handle.join();
            let _ = initial_handle.join();
            return Err(err);
        }
    };

    {
        let mut state = shared.state.lock().unwrap();
        loop {
            if state.active_sessions > 0 {
                let (guard, _) = shared
                    .changed
                    .wait_timeout(state, Duration::from_secs(1))
                    .unwrap();
                drop(guard);
                shared.resources.store.expire();
                state = shared.state.lock().unwrap();
                continue;
            }
            let since = *state.idle_since.get_or_insert_with(Instant::now);
            let elapsed = since.elapsed();
            if elapsed >= shared.config.idle_grace {
                state.draining = true;
                break;
            }
            let remaining = shared.config.idle_grace - elapsed;
            let (guard, _) = shared.changed.wait_timeout(state, remaining).unwrap();
            state = guard;
        }
    }

    shared.stop.trigger();
    shared.leases.notify_all();
    let _ = monitor_handle.join();
    let _ = expiry_handle.join();
    let _ = accept_handle.join();
    let _ = initial_handle.join();

    let mut state = shared.state.lock().unwrap();
    while state.total_connections > 0 || state.attached_threads > 0 {
        state = shared.changed.wait(state).unwrap();
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::lease::LEASE_TTL_US;
    use crate::platform::fake_desktop;
    use crate::protocol::{read_frame_bytes, write_frame_bounded};
    use deskweave_platform_api::{
        BackendKind, CapabilitySnapshot, DisplayTopology, EmergencyConfirmationBinding,
        EmergencyConfirmationOrigin, EmergencyConfirmationScope, FakeDesktopSession, FeatureSet,
        FeatureState, FeatureStatus, NativeInputAction, PlatformArch, PlatformError, PlatformOs,
        SubmissionOutcome, TargetDescriptor, TargetStatus, TopologyCoverage, TrajectoryVersion,
        compute_segment_payload_hash,
    };
    use ed25519_dalek::{Signer, SigningKey};
    use serde_json::json;
    use std::collections::VecDeque;
    use std::fs;
    use std::path::PathBuf;
    use std::sync::mpsc;

    struct PipeHalf {
        buf: VecDeque<u8>,
        closed: bool,
    }

    struct MemPipe {
        state: Mutex<PipeHalf>,
        ready: Condvar,
    }

    impl MemPipe {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                state: Mutex::new(PipeHalf {
                    buf: VecDeque::new(),
                    closed: false,
                }),
                ready: Condvar::new(),
            })
        }

        fn push(&self, data: &[u8]) -> io::Result<usize> {
            let mut state = self.state.lock().unwrap();
            if state.closed {
                return Err(io::ErrorKind::BrokenPipe.into());
            }
            state.buf.extend(data);
            self.ready.notify_all();
            Ok(data.len())
        }

        fn close(&self) {
            let mut state = self.state.lock().unwrap();
            state.closed = true;
            self.ready.notify_all();
        }
    }

    struct MemReader {
        reader: Arc<MemPipe>,
    }

    impl SessionRead for MemReader {
        fn read_chunk(
            &mut self,
            buf: &mut [u8],
            deadline: Option<Instant>,
            stop: &StopSignal,
        ) -> io::Result<usize> {
            read_mem_pipe(&self.reader, buf, deadline, stop)
        }
    }

    struct MemWriter {
        writer: Arc<MemPipe>,
    }

    impl Drop for MemWriter {
        fn drop(&mut self) {
            self.writer.close();
        }
    }

    impl SessionWrite for MemWriter {
        fn write_chunk(
            &mut self,
            buf: &[u8],
            _deadline: Option<Instant>,
            stop: &StopSignal,
        ) -> io::Result<usize> {
            if stop.is_triggered() {
                return Err(io::ErrorKind::ConnectionAborted.into());
            }
            self.writer.push(buf)
        }
    }

    fn read_mem_pipe(
        reader: &Arc<MemPipe>,
        buf: &mut [u8],
        deadline: Option<Instant>,
        stop: &StopSignal,
    ) -> io::Result<usize> {
        let mut state = reader.state.lock().unwrap();
        loop {
            if stop.is_triggered() {
                return Err(io::ErrorKind::ConnectionAborted.into());
            }
            if !state.buf.is_empty() {
                let count = buf.len().min(state.buf.len());
                for slot in buf.iter_mut().take(count) {
                    *slot = state.buf.pop_front().unwrap();
                }
                return Ok(count);
            }
            if state.closed {
                return Ok(0);
            }
            let wait = match deadline {
                Some(limit) => {
                    let now = Instant::now();
                    if now >= limit {
                        return Err(io::ErrorKind::TimedOut.into());
                    }
                    limit.duration_since(now).min(Duration::from_millis(10))
                }
                None => Duration::from_millis(10),
            };
            let (guard, _) = reader.ready.wait_timeout(state, wait).unwrap();
            state = guard;
        }
    }

    struct MemStream {
        reader: Arc<MemPipe>,
        writer: Option<Arc<MemPipe>>,
    }

    impl MemStream {
        fn pair() -> (Self, Self) {
            let a_to_b = MemPipe::new();
            let b_to_a = MemPipe::new();
            (
                Self {
                    reader: Arc::clone(&b_to_a),
                    writer: Some(Arc::clone(&a_to_b)),
                },
                Self {
                    reader: a_to_b,
                    writer: Some(b_to_a),
                },
            )
        }
    }

    impl Drop for MemStream {
        fn drop(&mut self) {
            if let Some(writer) = self.writer.take() {
                writer.close();
            }
        }
    }

    impl SessionStream for MemStream {
        type Reader = MemReader;
        type Writer = MemWriter;

        fn read_chunk(
            &mut self,
            buf: &mut [u8],
            deadline: Option<Instant>,
            stop: &StopSignal,
        ) -> io::Result<usize> {
            read_mem_pipe(&self.reader, buf, deadline, stop)
        }

        fn write_chunk(
            &mut self,
            buf: &[u8],
            _deadline: Option<Instant>,
            stop: &StopSignal,
        ) -> io::Result<usize> {
            if stop.is_triggered() {
                return Err(io::ErrorKind::ConnectionAborted.into());
            }
            let Some(ref writer) = self.writer else {
                return Err(io::ErrorKind::BrokenPipe.into());
            };
            writer.push(buf)
        }

        fn split(mut self) -> io::Result<(Self::Reader, Self::Writer)> {
            let writer = self
                .writer
                .take()
                .ok_or_else(|| io::Error::from(io::ErrorKind::BrokenPipe))?;
            Ok((
                MemReader {
                    reader: Arc::clone(&self.reader),
                },
                MemWriter { writer },
            ))
        }
    }

    struct MemListener {
        rx: mpsc::Receiver<(MemStream, u32)>,
    }

    impl SessionListener for MemListener {
        type Stream = MemStream;

        fn accept(&mut self, stop: &StopSignal) -> io::Result<(MemStream, u32)> {
            loop {
                if stop.is_triggered() {
                    return Err(io::ErrorKind::ConnectionAborted.into());
                }
                match self.rx.recv_timeout(Duration::from_millis(10)) {
                    Ok(item) => return Ok(item),
                    Err(mpsc::RecvTimeoutError::Timeout) => continue,
                    Err(mpsc::RecvTimeoutError::Disconnected) => {
                        return Err(io::ErrorKind::ConnectionAborted.into());
                    }
                }
            }
        }
    }

    fn test_config(
        signing_key: &SigningKey,
        idle_grace: Duration,
        max_clients: usize,
        desktop: Arc<dyn DesktopSession>,
    ) -> ServerConfig {
        ServerConfig {
            initial_engine_pid: process::id(),
            agent_epoch: "a".repeat(64),
            scope: "b".repeat(64),
            owner_identity: ["1".into(), "2".into()],
            verification_key: signing_key.verifying_key(),
            idle_grace,
            handshake_timeout: Duration::from_millis(200),
            frame_read_timeout: Duration::from_millis(200),
            max_clients,
            desktop,
            native_emergency_hotkey: false,
        }
    }

    fn initial_ctx() -> SessionContext {
        SessionContext {
            agent_epoch: "a".repeat(64),
            session_id: "1".repeat(32),
            workspace_id: "ws-1".to_owned(),
        }
    }

    fn emergency_origin(ctx: &SessionContext) -> EmergencyConfirmationOrigin {
        EmergencyConfirmationOrigin {
            agent_epoch: ctx.agent_epoch.clone(),
            session_id: ctx.session_id.clone(),
            workspace_id: ctx.workspace_id.clone(),
            window_id: "local-window".to_owned(),
            client_id: "stable-client".to_owned(),
        }
    }

    fn signed_emergency_proof(
        origin: &EmergencyConfirmationOrigin,
        generation: u64,
        purpose: &str,
        authorization: Value,
    ) -> Value {
        let claim = json!({
            "kind": "deskweave/agent-emergency-confirmation/v1",
            "agentPid": process::id(), "owner": ["test", "test"], "scope": "test",
            "origin": {
                "agentEpoch": origin.agent_epoch, "sessionId": origin.session_id,
                "workspaceId": origin.workspace_id, "windowId": origin.window_id,
                "clientId": origin.client_id
            },
            "purpose": purpose, "expectedGeneration": generation, "authorization": authorization
        })
        .to_string();
        let signature = SigningKey::from_bytes(&[0; 32]).sign(claim.as_bytes());
        json!({"claim": claim, "signature": signature.to_bytes().as_slice()})
    }

    fn emergency_unlock_params(
        origin: &EmergencyConfirmationOrigin,
        generation: u64,
        purpose: &str,
        grant: &str,
        request_id: &str,
    ) -> Value {
        json!({
            "expectedGeneration": generation, "confirmationGrant": grant,
            "localProof": signed_emergency_proof(
                origin, generation, purpose,
                json!({"kind": "redeem", "confirmationGrant": grant, "requestId": request_id})
            )
        })
    }

    fn register_emergency_on_wire(
        client: &mut MemStream,
        stop: &StopSignal,
        origin: &EmergencyConfirmationOrigin,
        generation: u64,
        purpose: &str,
    ) -> Value {
        let challenge = client_rpc(
            client,
            &json!({"kind": "agent.confirmation.challenge.request"}),
            stop,
        )
        .unwrap();
        let proof = signed_emergency_proof(
            origin,
            generation,
            purpose,
            json!({"kind": "register", "nonce": challenge["nonce"]}),
        );
        client_rpc(
            client,
            &json!({
                "kind": "agent.confirmation.register", "version": VERSION,
                "claim": proof["claim"], "signature": proof["signature"]
            }),
            stop,
        )
        .unwrap()
    }

    fn emergency_request(ctx: &SessionContext, id: &str, method: &str, params: Value) -> Value {
        json!({
            "protocolVersion": "1.0", "kind": "request", "id": id,
            "session": ctx.session_id, "workspace": ctx.workspace_id,
            "method": method, "deadlineMs": 5000, "params": params
        })
    }

    fn emergency_session(
        ctx: &SessionContext,
        desktop: &Arc<ScriptedDesktop>,
        leases: &Arc<LeaseCoordinator>,
        stop: &StopSignal,
    ) -> (MemStream, thread::JoinHandle<io::Result<()>>) {
        let (server, client) = MemStream::pair();
        let desktop = Arc::clone(desktop) as Arc<dyn DesktopSession>;
        let (ctx, leases, stop) = (ctx.clone(), Arc::clone(leases), stop.clone());
        let worker = thread::spawn(move || {
            serve_session_with_coordinator(
                server,
                &ctx,
                &ConfirmationAuthority::test(),
                desktop,
                leases,
                Arc::new(|| false),
                FRAME_READ_TIMEOUT,
                &stop,
                None,
            )
        });
        (client, worker)
    }

    fn client_attach(
        client: &mut MemStream,
        signing_key: &SigningKey,
        engine_pid: u32,
        workspace_id: &str,
        owner: [&str; 2],
        stop: &StopSignal,
    ) -> io::Result<Value> {
        let deadline = Some(Instant::now() + Duration::from_secs(2));
        let challenge: Value = read_frame(&mut DeadlineIo::new(client, deadline, stop))?
            .ok_or(io::ErrorKind::UnexpectedEof)?;
        assert_eq!(challenge["kind"], "agent.attach.challenge");
        assert_eq!(challenge["version"], VERSION);
        let nonce_vals = challenge["nonce"].as_array().unwrap();
        let mut nonce = [0_u8; 32];
        for (i, item) in nonce_vals.iter().enumerate() {
            nonce[i] = item.as_u64().unwrap() as u8;
        }
        let proof_key = [0x33_u8; 32];
        let claim = json!({
            "kind": "deskweave/agent-attach/v1",
            "enginePid": engine_pid,
            "agentPid": process::id(),
            "agentEpoch": "a".repeat(64),
            "workspaceId": workspace_id,
            "owner": [owner[0], owner[1]],
            "scope": "b".repeat(64),
            "nonce": nonce.to_vec(),
            "proofKeyHash": sha256_hex(&proof_key),
        });
        let encoded = serde_json::to_string(&claim).unwrap();
        let signature = signing_key.sign(encoded.as_bytes()).to_bytes().to_vec();
        let hello = json!({
            "kind": "agent.attach.hello",
            "version": VERSION,
            "proofKey": proof_key.to_vec(),
            "registration": encoded,
            "signature": signature,
        });
        write_frame(&mut DeadlineIo::new(client, deadline, stop), &hello)?;
        let ready: Value = read_frame(&mut DeadlineIo::new(client, deadline, stop))?
            .ok_or(io::ErrorKind::UnexpectedEof)?;
        let session = ready["session"].as_str().unwrap();
        let expected_proof = attach_ready_proof(
            &proof_key,
            engine_pid,
            process::id(),
            workspace_id,
            &"a".repeat(64),
            &nonce,
            session,
        );
        let actual_proof: Vec<u8> = ready["proof"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_u64().unwrap() as u8)
            .collect();
        assert_eq!(actual_proof, expected_proof.to_vec());
        Ok(ready)
    }

    fn client_ping(client: &mut MemStream, stop: &StopSignal) -> io::Result<Value> {
        let deadline = Some(Instant::now() + Duration::from_secs(2));
        write_frame(
            &mut DeadlineIo::new(client, deadline, stop),
            &json!({"kind": "agent.ping", "agentEpoch": "a".repeat(64)}),
        )?;
        read_frame(&mut DeadlineIo::new(client, deadline, stop))?
            .ok_or_else(|| io::Error::from(io::ErrorKind::UnexpectedEof))
    }

    fn client_rpc(client: &mut MemStream, request: &Value, stop: &StopSignal) -> io::Result<Value> {
        let deadline = Some(Instant::now() + Duration::from_secs(2));
        write_frame_bounded(
            &mut DeadlineIo::new(client, deadline, stop),
            request,
            MAX_CONTROL_FRAME,
        )?;
        let raw = read_frame_bytes(
            &mut DeadlineIo::new(client, deadline, stop),
            MAX_CONTROL_FRAME,
        )?
        .ok_or_else(|| io::Error::from(io::ErrorKind::UnexpectedEof))?;
        serde_json::from_slice(&raw).map_err(|_| io::ErrorKind::InvalidData.into())
    }

    #[test]
    fn shared_server_serves_multiple_engines_and_exits_after_idle_grace() {
        let key = SigningKey::from_bytes(&[0x5a; 32]);
        let (server_init, mut client_a) = MemStream::pair();
        let (tx, rx) = mpsc::channel();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let desktop = fake_desktop(Err(PlatformError::capability_not_implemented("none")));
        let config = test_config(&key, Duration::from_millis(300), 4, desktop);
        let server_thread = thread::spawn(move || {
            run(server_init, initial_ctx(), MemListener { rx }, config, stop)
        });

        assert_eq!(
            client_ping(&mut client_a, &client_stop).unwrap()["kind"],
            "agent.pong"
        );

        let (server_b, mut client_b) = MemStream::pair();
        tx.send((server_b, 2002)).unwrap();
        let ready_b =
            client_attach(&mut client_b, &key, 2002, "ws-2", ["1", "2"], &client_stop).unwrap();
        assert_eq!(ready_b["kind"], "agent.attach.ready");
        assert_eq!(ready_b["workspaceId"], "ws-2");

        // Closing launcher client A must NOT stop the shared server while B is active.
        drop(client_a);
        thread::sleep(Duration::from_millis(360));
        assert_eq!(
            client_ping(&mut client_b, &client_stop).unwrap()["kind"],
            "agent.pong"
        );

        // Closing client B triggers idle grace; attaching client C within idle grace cancels exit.
        drop(client_b);
        thread::sleep(Duration::from_millis(50));
        let (server_c, mut client_c) = MemStream::pair();
        tx.send((server_c, 3003)).unwrap();
        let ready_c =
            client_attach(&mut client_c, &key, 3003, "ws-3", ["1", "2"], &client_stop).unwrap();
        assert_eq!(ready_c["workspaceId"], "ws-3");
        thread::sleep(Duration::from_millis(350));
        assert_eq!(
            client_ping(&mut client_c, &client_stop).unwrap()["kind"],
            "agent.pong"
        );

        // Closing final client C allows idle grace to expire and server exits cleanly.
        drop(client_c);
        server_thread.join().unwrap().unwrap();
    }

    #[test]
    fn shared_server_waits_for_final_session_cleanup_after_idle_grace() {
        use deskweave_platform_api::{CleanupOutcome, HeldInput, LeaseState};

        let (topology, capabilities) = macos_topology_and_caps();
        let desktop = Arc::new(ScriptedDesktop::new(capabilities, Ok(topology)));
        desktop
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = Arc::new(LeaseCoordinator::new());
        let ctx = initial_ctx();
        let (server, mut client) = MemStream::pair();
        let (_listener_tx, rx) = mpsc::channel();
        let (done_tx, done_rx) = mpsc::channel();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let key = SigningKey::from_bytes(&[0x5a; 32]);
        let config = test_config(
            &key,
            Duration::from_millis(80),
            2,
            Arc::clone(&desktop) as Arc<dyn DesktopSession>,
        );
        let server_thread = {
            let (leases, stop, ctx) = (Arc::clone(&leases), stop.clone(), ctx.clone());
            thread::spawn(move || {
                let result = run_with_leases(server, ctx, MemListener { rx }, config, leases, stop);
                done_tx.send(result).unwrap();
            })
        };
        let mut rpc = |id, method, params| {
            let response = client_rpc(
                &mut client,
                &json!({
                    "protocolVersion": "1.0", "kind": "request", "id": id,
                    "session": ctx.session_id, "workspace": ctx.workspace_id,
                    "method": method, "deadlineMs": 2000, "params": params,
                }),
                &client_stop,
            )
            .unwrap();
            assert_eq!(response["ok"], true, "{response}");
            response["result"].clone()
        };
        rpc("bind", "target.bind", json!({"selectionGrant": "grant-a"}));
        let lease = rpc(
            "acquire",
            "lease.acquire",
            json!({"runId": "run-shutdown", "targets": ["target-a"], "waitMs": 0}),
        );
        let lease_id = lease["leaseId"].as_str().unwrap();
        let operation = json!({
            "id": "hold-key", "title": "按住按键", "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"}, "on": {}
        });
        let hash = compute_segment_payload_hash("target-a", &operation, None).unwrap();
        let segment = rpc(
            "submit",
            "segment.submit",
            json!({
                "leaseId": lease_id, "generation": lease["generation"],
                "segmentId": "seg-shutdown", "payloadHash": hash,
                "targetToken": "target-a", "operation": operation,
            }),
        );
        assert_eq!(segment["state"], "sent");

        let (entered, gate) = desktop.hold_all_releases();
        drop(client);
        entered.recv_timeout(Duration::from_secs(2)).unwrap();
        let until = Instant::now() + Duration::from_secs(2);
        while !stop.is_triggered() {
            assert!(Instant::now() < until, "server did not reach idle shutdown");
            thread::sleep(Duration::from_millis(5));
        }
        let early_exit = done_rx.recv_timeout(Duration::from_millis(200));
        {
            let (lock, changed) = &*gate;
            *lock.lock().unwrap() = true;
            changed.notify_all();
        }
        assert!(
            matches!(early_exit, Err(mpsc::RecvTimeoutError::Timeout)),
            "server exited before native release completed"
        );
        done_rx
            .recv_timeout(Duration::from_secs(2))
            .unwrap()
            .unwrap();
        server_thread.join().unwrap();
        assert_eq!(
            desktop.inner.released_batches(),
            vec![vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]]
        );
        let settled = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": lease_id})),
                &ctx,
                desktop.as_ref(),
            )
            .unwrap();
        assert_eq!(settled.state, LeaseState::Released);
        assert_eq!(settled.cleanup, CleanupOutcome::Succeeded);
        assert_eq!(settled.reason.as_deref(), Some("SESSION_CLOSED"));
        assert_eq!(leases.active_cleanup_workers(), 0);
        assert_eq!(leases.pending_cleanup_jobs(), 0);
    }

    #[test]
    fn shared_server_rejects_mismatched_owner_and_stalled_handshake_does_not_block_exit() {
        let key = SigningKey::from_bytes(&[0x5a; 32]);
        let (server_init, client_a) = MemStream::pair();
        let (tx, rx) = mpsc::channel();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let desktop = fake_desktop(Err(PlatformError::session_unavailable("inactive")));
        let config = test_config(&key, Duration::from_millis(80), 2, desktop);
        let server_thread = thread::spawn(move || {
            run(server_init, initial_ctx(), MemListener { rx }, config, stop)
        });

        let (server_bad, mut client_bad) = MemStream::pair();
        tx.send((server_bad, 4004)).unwrap();
        assert!(
            client_attach(
                &mut client_bad,
                &key,
                4004,
                "ws-bad",
                ["9", "9"],
                &client_stop
            )
            .is_err()
        );

        let (server_stalled, _client_stalled) = MemStream::pair();
        tx.send((server_stalled, 5005)).unwrap();
        thread::sleep(Duration::from_millis(20));

        let (server_over, mut client_over) = MemStream::pair();
        tx.send((server_over, 6006)).unwrap();
        let over_deadline = Some(Instant::now() + Duration::from_secs(1));
        assert!(
            read_frame::<Value>(&mut DeadlineIo::new(
                &mut client_over,
                over_deadline,
                &client_stop
            ))
            .unwrap()
            .is_none()
        );

        drop(client_a);
        server_thread.join().unwrap().unwrap();
    }

    #[test]
    fn shared_server_routes_capabilities_topology_and_enforces_envelope_boundaries() {
        let topo_path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../examples/platform/macos-topology.json");
        let topology: DisplayTopology =
            serde_json::from_slice(&fs::read(topo_path).unwrap()).unwrap();
        let key = SigningKey::from_bytes(&[0x5a; 32]);
        let (server_init, mut client_a) = MemStream::pair();
        let (tx, rx) = mpsc::channel();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let config = test_config(
            &key,
            Duration::from_millis(80),
            4,
            fake_desktop(Ok(topology.clone())),
        );
        let server_thread = thread::spawn(move || {
            run(server_init, initial_ctx(), MemListener { rx }, config, stop)
        });

        // 1. Valid desktop.capabilities
        let caps_resp = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-caps",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "desktop.capabilities",
                "deadlineMs": 5000,
                "params": {}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(caps_resp["ok"], true);
        assert_eq!(caps_resp["replyTo"], "req-caps");
        assert_eq!(caps_resp["result"]["backend"], "macos-quartz");

        // 2. Valid desktop.topology
        let topo_resp = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-topo",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "desktop.topology",
                "deadlineMs": 5000,
                "params": {}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(topo_resp["ok"], true);
        assert_eq!(topo_resp["result"]["version"], topology.version());

        // 3. Cross-workspace spoofing -> ACCESS_DENIED
        let spoof_resp = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-spoof",
                "session": "1".repeat(32),
                "workspace": "ws-other",
                "method": "desktop.capabilities",
                "deadlineMs": 5000,
                "params": {}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(spoof_resp["ok"], false);
        assert_eq!(spoof_resp["error"]["code"], "ACCESS_DENIED");

        // 4. Unsupported protocolVersion -> PROTOCOL_UNSUPPORTED
        let proto_resp = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "2.0",
                "kind": "request",
                "id": "req-proto",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "desktop.capabilities",
                "deadlineMs": 5000,
                "params": {}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(proto_resp["ok"], false);
        assert_eq!(proto_resp["error"]["code"], "PROTOCOL_UNSUPPORTED");

        // 5. Extra params -> INVALID_ARGUMENT
        let param_resp = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-params",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "desktop.capabilities",
                "deadlineMs": 5000,
                "params": {"extra": true}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(param_resp["ok"], false);
        assert_eq!(param_resp["error"]["code"], "INVALID_ARGUMENT");

        // 6. Unimplemented method -> METHOD_UNAVAILABLE
        let missing_resp = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-unimpl",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "capture.create",
                "deadlineMs": 5000,
                "params": {}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(missing_resp["ok"], false);
        assert_eq!(missing_resp["error"]["code"], "METHOD_UNAVAILABLE");

        // 7. Attached second Engine uses its own session/workspace independently
        let (server_b, mut client_b) = MemStream::pair();
        tx.send((server_b, 2002)).unwrap();
        let ready_b =
            client_attach(&mut client_b, &key, 2002, "ws-2", ["1", "2"], &client_stop).unwrap();
        let sess_b = ready_b["session"].as_str().unwrap();
        let b_resp = client_rpc(
            &mut client_b,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-b",
                "session": sess_b,
                "workspace": "ws-2",
                "method": "desktop.capabilities",
                "deadlineMs": 5000,
                "params": {}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(b_resp["ok"], true);

        drop(client_b);
        drop(client_a);
        server_thread.join().unwrap().unwrap();
    }

    #[test]
    fn serialize_success_falls_back_to_limit_exceeded_when_over_budget() {
        let oversized = "x".repeat(MAX_CONTROL_FRAME + 32);
        let bytes = serialize_success("req-big", json!({"blob": oversized})).unwrap();
        assert!(bytes.len() <= MAX_CONTROL_FRAME);
        let parsed: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(parsed["ok"], false);
        assert_eq!(parsed["replyTo"], "req-big");
        assert_eq!(parsed["error"]["code"], "LIMIT_EXCEEDED");
    }

    #[test]
    fn stalled_partial_header_and_partial_payload_time_out_and_release_slot() {
        let key = SigningKey::from_bytes(&[0x5a; 32]);
        let (server_init, mut client_idle) = MemStream::pair();
        let (tx, rx) = mpsc::channel();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let desktop = fake_desktop(Err(PlatformError::capability_not_implemented("none")));
        let mut config = test_config(&key, Duration::from_millis(250), 2, desktop);
        config.frame_read_timeout = Duration::from_millis(120);
        let server_thread = thread::spawn(move || {
            run(server_init, initial_ctx(), MemListener { rx }, config, stop)
        });

        // 1. Partial 1-byte frame header stalls -> server times out frame assembly and releases slot.
        let (server_hdr, mut client_hdr) = MemStream::pair();
        tx.send((server_hdr, 3001)).unwrap();
        let _ = client_attach(
            &mut client_hdr,
            &key,
            3001,
            "ws-hdr",
            ["1", "2"],
            &client_stop,
        )
        .unwrap();
        client_hdr.write_chunk(&[0x20], None, &client_stop).unwrap();
        // Wait for the server side to close the stalled connection and free the 2nd slot.
        let mut probe = [0_u8; 1];
        let closed_hdr = client_hdr
            .read_chunk(
                &mut probe,
                Some(Instant::now() + Duration::from_secs(2)),
                &client_stop,
            )
            .unwrap();
        assert_eq!(closed_hdr, 0);

        // 2. Partial payload after full 4-byte length prefix stalls -> server times out and releases slot.
        let (server_body, mut client_body) = MemStream::pair();
        tx.send((server_body, 3002)).unwrap();
        let _ = client_attach(
            &mut client_body,
            &key,
            3002,
            "ws-body",
            ["1", "2"],
            &client_stop,
        )
        .unwrap();
        let mut partial = 128_u32.to_le_bytes().to_vec();
        partial.extend_from_slice(br#"{"protocolVersion":"1.0""#);
        client_body
            .write_chunk(&partial, None, &client_stop)
            .unwrap();
        let closed_body = client_body
            .read_chunk(
                &mut probe,
                Some(Instant::now() + Duration::from_secs(2)),
                &client_stop,
            )
            .unwrap();
        assert_eq!(closed_body, 0);

        // 3. Slot is free again AND the idle healthy connection stayed alive beyond frame_read_timeout!
        thread::sleep(Duration::from_millis(180));
        let (server_ok, mut client_ok) = MemStream::pair();
        tx.send((server_ok, 3003)).unwrap();
        let ready_ok = client_attach(
            &mut client_ok,
            &key,
            3003,
            "ws-ok",
            ["1", "2"],
            &client_stop,
        )
        .unwrap();
        let sess_ok = ready_ok["session"].as_str().unwrap();
        let resp_ok = client_rpc(
            &mut client_ok,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-ok",
                "session": sess_ok,
                "workspace": "ws-ok",
                "method": "desktop.capabilities",
                "deadlineMs": 5000,
                "params": {}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(resp_ok["ok"], true);

        let idle_resp = client_rpc(
            &mut client_idle,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-idle",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "desktop.capabilities",
                "deadlineMs": 5000,
                "params": {}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(idle_resp["ok"], true);

        drop(client_hdr);
        drop(client_body);
        drop(client_ok);
        drop(client_idle);
        server_thread.join().unwrap().unwrap();
    }

    #[test]
    fn slot_is_released_before_peer_observes_session_eof() {
        let key = SigningKey::from_bytes(&[0x5a; 32]);
        let (server_init, client_idle) = MemStream::pair();
        let (tx, rx) = mpsc::channel();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let desktop = fake_desktop(Err(PlatformError::capability_not_implemented("none")));
        let config = test_config(&key, Duration::from_millis(250), 2, desktop);
        let server_thread = thread::spawn(move || {
            run(server_init, initial_ctx(), MemListener { rx }, config, stop)
        });

        for i in 0..20_u32 {
            let (server_conn, mut client_conn) = MemStream::pair();
            tx.send((server_conn, 3100 + i)).unwrap();
            client_attach(
                &mut client_conn,
                &key,
                3100 + i,
                &format!("ws-slot-{i}"),
                ["1", "2"],
                &client_stop,
            )
            .unwrap();
            client_conn
                .write_chunk(b"\x02\x00\x00\x00{}", None, &client_stop)
                .unwrap();
            let mut probe = [0_u8; 1];
            let closed = client_conn
                .read_chunk(
                    &mut probe,
                    Some(Instant::now() + Duration::from_secs(2)),
                    &client_stop,
                )
                .unwrap();
            assert_eq!(closed, 0);
        }

        drop(client_idle);
        server_thread.join().unwrap().unwrap();
    }

    #[test]
    fn desktop_capabilities_serves_live_refreshed_snapshot_and_generation() {
        let key = SigningKey::from_bytes(&[0x5a; 32]);
        let (server_init, mut client_a) = MemStream::pair();
        let (_tx, rx) = mpsc::channel();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();

        let initial_caps = CapabilitySnapshot {
            os: PlatformOs::Macos,
            arch: PlatformArch::Arm64,
            backend: BackendKind::MacosQuartz,
            backend_version: "0.1.0".to_owned(),
            generation: 1,
            topology_version: None,
            topology_coverage: TopologyCoverage::Unknown,
            trajectory_versions: vec![TrajectoryVersion::V1_0, TrajectoryVersion::V1_1],
            features: FeatureSet::all(FeatureStatus::unimplemented()),
        };
        let fake = Arc::new(FakeDesktopSession::new(
            initial_caps.clone(),
            Err(PlatformError::capability_not_implemented("none")),
        ));
        let desktop: Arc<dyn DesktopSession> = fake.clone();
        let config = test_config(&key, Duration::from_millis(200), 2, desktop);
        let server_thread = thread::spawn(move || {
            run(server_init, initial_ctx(), MemListener { rx }, config, stop)
        });

        let r1 = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-gen-1",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "desktop.capabilities",
                "deadlineMs": 5000,
                "params": {}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(r1["ok"], true);
        assert_eq!(r1["result"]["generation"], 1);
        assert_eq!(
            r1["result"]["features"]["input.keyboard"]["state"],
            "unimplemented"
        );

        // Simulate runtime permission revocation / session change on the shared DesktopSession.
        let mut updated = initial_caps;
        updated.generation = 2;
        updated.features = FeatureSet::all(FeatureStatus::session_unavailable());
        assert_eq!(
            updated.features.input_keyboard.state,
            FeatureState::SessionUnavailable
        );
        fake.set_capabilities(updated);

        let r2 = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-gen-2",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "desktop.capabilities",
                "deadlineMs": 5000,
                "params": {}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(r2["ok"], true);
        assert_eq!(r2["result"]["generation"], 2);
        assert_eq!(
            r2["result"]["features"]["input.keyboard"]["state"],
            "sessionUnavailable"
        );

        drop(client_a);
        server_thread.join().unwrap().unwrap();
    }

    #[test]
    fn desktop_lease_exclusivity_fifo_wait_pause_resume_segment_and_disconnect_cleanup() {
        use deskweave_platform_api::{
            HeldInput, PointerButton, TargetDescriptor, TargetKind, TargetToken,
            compute_segment_payload_hash,
        };

        let topo_path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../examples/platform/macos-topology.json");
        let topology: DisplayTopology =
            serde_json::from_slice(&fs::read(topo_path).unwrap()).unwrap();
        let key = SigningKey::from_bytes(&[0x5a; 32]);
        let (server_init, mut client_a) = MemStream::pair();
        let (tx, rx) = mpsc::channel();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();

        let caps = CapabilitySnapshot {
            os: PlatformOs::Macos,
            arch: PlatformArch::Arm64,
            backend: BackendKind::MacosQuartz,
            backend_version: "0.1.0".to_owned(),
            generation: 1,
            topology_version: Some(topology.version()),
            topology_coverage: TopologyCoverage::All,
            trajectory_versions: vec![TrajectoryVersion::V1_0, TrajectoryVersion::V1_1],
            features: FeatureSet::all(FeatureStatus::available()),
        };
        let fake = Arc::new(FakeDesktopSession::new(caps, Ok(topology)));
        fake.register_grant(
            "grant-win-a",
            TargetDescriptor {
                token: TargetToken("target-win-a".to_owned()),
                display_name: "Canvas A".to_owned(),
                kind: TargetKind::Window,
                target_version: "1".to_owned(),
                expires_at: "2099-01-01T00:00:00Z".to_owned(),
            },
        );
        fake.register_grant(
            "grant-win-b",
            TargetDescriptor {
                token: TargetToken("target-win-b".to_owned()),
                display_name: "Canvas B".to_owned(),
                kind: TargetKind::Window,
                target_version: "1".to_owned(),
                expires_at: "2099-01-01T00:00:00Z".to_owned(),
            },
        );

        let desktop: Arc<dyn DesktopSession> = fake.clone();
        let config = test_config(&key, Duration::from_millis(120), 4, desktop);
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&fake) as Arc<dyn DesktopSession>);
        let server_leases = Arc::clone(&leases);
        let server_thread = thread::spawn(move || {
            run_with_leases(
                server_init,
                initial_ctx(),
                MemListener { rx },
                config,
                server_leases,
                stop,
            )
        });

        let sess_a = "1".repeat(32);

        // 1. target.bind binds target-win-a and consumes selectionGrant once.
        let bind_a = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-bind-a",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "target.bind",
                "deadlineMs": 5000,
                "params": {"selectionGrant": "grant-win-a"}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(bind_a["ok"], true);
        assert_eq!(bind_a["result"]["targetToken"], "target-win-a");

        // Re-using consumed grant is rejected with RESOURCE_DENIED.
        let bind_dup = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-bind-dup",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "target.bind",
                "deadlineMs": 5000,
                "params": {"selectionGrant": "grant-win-a"}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(bind_dup["ok"], false);
        assert_eq!(bind_dup["error"]["code"], "RESOURCE_DENIED");

        // 2. Client A acquires lease.
        let acq_a = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-acq-a",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {
                    "runId": "run-a",
                    "targets": ["target-win-a"],
                    "waitMs": 0
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(acq_a["ok"], true);
        let lease_a = acq_a["result"]["leaseId"].as_str().unwrap().to_owned();
        let gen_a = acq_a["result"]["generation"].as_u64().unwrap();
        assert_eq!(acq_a["result"]["expiresInMs"], 2000);

        // 3. Attach Client B (workspace ws-2) and bind target-win-b.
        let (server_b, mut client_b) = MemStream::pair();
        tx.send((server_b, 2002)).unwrap();
        let ready_b =
            client_attach(&mut client_b, &key, 2002, "ws-2", ["1", "2"], &client_stop).unwrap();
        let sess_b = ready_b["session"].as_str().unwrap().to_owned();

        let bind_b = client_rpc(
            &mut client_b,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-bind-b",
                "session": sess_b,
                "workspace": "ws-2",
                "method": "target.bind",
                "deadlineMs": 5000,
                "params": {"selectionGrant": "grant-win-b"}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(bind_b["ok"], true);

        // Client B waitMs=0 gets immediate DESKTOP_BUSY while Client A holds lease.
        let busy_b = client_rpc(
            &mut client_b,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-busy-b",
                "session": sess_b,
                "workspace": "ws-2",
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {
                    "runId": "run-b",
                    "targets": ["target-win-b"],
                    "waitMs": 0
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(busy_b["ok"], false);
        assert_eq!(busy_b["error"]["code"], "DESKTOP_BUSY");

        // 4. Client A submits pointer.move + keyboard.down segment.
        let op_down = json!({
            "id": "hold-shift",
            "title": "按住 Shift",
            "action": "keyboard.down",
            "params": {
                "target": "main",
                "key": "ShiftLeft"
            },
            "on": {}
        });
        let hash_down = compute_segment_payload_hash("target-win-a", &op_down, None).unwrap();
        let seg_down = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-seg-down",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "segment.submit",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_a,
                    "generation": gen_a,
                    "segmentId": "seg-1",
                    "payloadHash": hash_down,
                    "targetToken": "target-win-a",
                    "operation": op_down
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(seg_down["ok"], true);
        assert_eq!(seg_down["result"]["state"], "sent");

        // Idempotent segment.submit replay returns identical receipt; different hash returns REQUEST_CONFLICT.
        let seg_replay = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-seg-replay",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "segment.submit",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_a,
                    "generation": gen_a,
                    "segmentId": "seg-1",
                    "payloadHash": hash_down,
                    "targetToken": "target-win-a",
                    "operation": op_down
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(seg_replay["ok"], true);
        assert_eq!(seg_replay["result"]["state"], "sent");

        let seg_status_conflict = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-seg-conflict",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "segment.status",
                "deadlineMs": 5000,
                "params": {
                    "segmentId": "seg-1",
                    "payloadHash": "0".repeat(64)
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(seg_status_conflict["ok"], false);
        assert_eq!(seg_status_conflict["error"]["code"], "REQUEST_CONFLICT");

        // 5. Client A pauses lease -> releases held ShiftLeft and produces valid PauseSnapshot.
        let pause_a = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-pause-a",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "lease.pause",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_a,
                    "generation": gen_a
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(pause_a["ok"], true);
        assert_eq!(pause_a["result"]["state"], "paused");
        assert_eq!(pause_a["result"]["cleanup"], "succeeded");
        let pause_id = pause_a["result"]["pauseSnapshot"]["pauseId"]
            .as_str()
            .unwrap()
            .to_owned();
        assert_eq!(
            pause_a["result"]["pauseSnapshot"]["inputTargetToken"],
            "target-win-a"
        );
        assert_eq!(
            fake.released_batches(),
            vec![vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]]
        );

        // Resuming with held inputs without confirmationGrant fails with LOCAL_CONFIRMATION_REQUIRED.
        let resume_no_grant = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-resume-nogrant",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "lease.resume",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_a,
                    "generation": gen_a,
                    "pauseId": pause_id,
                    "resumeAttemptId": "attempt-1",
                    "resumePlanHash": "f".repeat(64)
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(resume_no_grant["ok"], false);
        assert_eq!(
            resume_no_grant["error"]["code"],
            "LOCAL_CONFIRMATION_REQUIRED"
        );

        // Forged/unregistered confirmationGrant must be rejected with RESOURCE_DENIED.
        let resume_forged = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-resume-forged",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "lease.resume",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_a,
                    "generation": gen_a,
                    "pauseId": pause_id,
                    "resumeAttemptId": "attempt-1",
                    "resumePlanHash": "f".repeat(64),
                    "confirmationGrant": "forged-grant"
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(resume_forged["ok"], false);
        assert_eq!(resume_forged["error"]["code"], "RESOURCE_DENIED");

        let checkpoint_hash = pause_a["result"]["pauseSnapshot"]["checkpointHash"]
            .as_str()
            .unwrap()
            .to_owned();
        leases
            .register_confirmation(
                "confirm-1",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: "ws-1".to_owned(),
                    lease_id: lease_a.clone(),
                    pause_id: pause_id.clone(),
                    agent_epoch: "a".repeat(64),
                    generation: gen_a,
                    checkpoint_hash,
                    resume_plan_hash: "f".repeat(64),
                    restore_target_token: Some("target-win-a".to_owned()),
                    pointer_to_restore: None,
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();

        // Resuming with registered confirmationGrant restores held ShiftLeft and transitions back to active.
        let resume_ok = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-resume-ok",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "lease.resume",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_a,
                    "generation": gen_a,
                    "pauseId": pause_id,
                    "resumeAttemptId": "attempt-1",
                    "resumePlanHash": "f".repeat(64),
                    "confirmationGrant": "confirm-1"
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(resume_ok["ok"], true);
        assert_eq!(resume_ok["result"]["state"], "active");
        assert_eq!(resume_ok["result"]["lastResumeAttemptId"], "attempt-1");

        // 6. Press left mouse button on Client A, then disconnect Client A while Client B waits in FIFO queue.
        let op_btn = json!({
            "id": "press-left",
            "title": "按下左键",
            "action": "pointer.button",
            "params": {
                "target": "main",
                "button": "left",
                "state": "down"
            },
            "on": {}
        });
        let hash_btn = compute_segment_payload_hash("target-win-a", &op_btn, None).unwrap();
        let seg_btn = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-seg-btn",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "segment.submit",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_a,
                    "generation": gen_a,
                    "segmentId": "seg-2",
                    "payloadHash": hash_btn,
                    "targetToken": "target-win-a",
                    "operation": op_btn
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(seg_btn["ok"], true);

        // Drop Client A (simulating Engine disconnect Q19) -> auto-revokes lease_a and releases both Button(Left) and Key(ShiftLeft).
        drop(client_a);

        // Client B acquires lease with waitMs=1500 and succeeds as soon as Client A's disconnect is processed.
        let acq_b = client_rpc(
            &mut client_b,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-acq-b",
                "session": sess_b,
                "workspace": "ws-2",
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {
                    "runId": "run-b",
                    "targets": ["target-win-b"],
                    "waitMs": 1500
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(acq_b["ok"], true);
        let gen_b = acq_b["result"]["generation"].as_u64().unwrap();
        assert!(gen_b > gen_a);
        assert_eq!(
            fake.released_batches().last().unwrap(),
            &vec![
                HeldInput::Key {
                    key: "ShiftLeft".to_owned()
                },
                HeldInput::Button {
                    button: PointerButton::Left
                }
            ]
        );

        let lease_b = acq_b["result"]["leaseId"].as_str().unwrap().to_owned();
        let rel_b = client_rpc(
            &mut client_b,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-rel-b",
                "session": sess_b,
                "workspace": "ws-2",
                "method": "lease.release",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_b,
                    "generation": gen_b,
                    "reason": "finished"
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(rel_b["ok"], true);
        assert_eq!(rel_b["result"]["cleanup"], "notRequired");

        drop(client_b);
        server_thread.join().unwrap().unwrap();
    }

    #[test]
    fn desktop_lease_ttl_expiry_uncertain_cleanup_and_desktop_target_topology() {
        use deskweave_platform_api::{
            CleanupOutcome, HeldInput, TargetDescriptor, TargetKind, TargetToken,
            compute_segment_payload_hash,
        };

        let topo_path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../examples/platform/macos-topology.json");
        let topology: DisplayTopology =
            serde_json::from_slice(&fs::read(topo_path).unwrap()).unwrap();
        let key = SigningKey::from_bytes(&[0x5a; 32]);
        let (server_init, mut client_a) = MemStream::pair();
        let (_tx, rx) = mpsc::channel();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();

        let caps = CapabilitySnapshot {
            os: PlatformOs::Macos,
            arch: PlatformArch::Arm64,
            backend: BackendKind::MacosQuartz,
            backend_version: "0.1.0".to_owned(),
            generation: 1,
            topology_version: Some(topology.version()),
            topology_coverage: TopologyCoverage::All,
            trajectory_versions: vec![TrajectoryVersion::V1_0, TrajectoryVersion::V1_1],
            features: FeatureSet::all(FeatureStatus::available()),
        };
        let fake = Arc::new(FakeDesktopSession::new(caps, Ok(topology.clone())));
        fake.register_grant(
            "grant-desktop-all",
            TargetDescriptor {
                token: TargetToken("target-desktop-all".to_owned()),
                display_name: "All Displays".to_owned(),
                kind: TargetKind::Desktop,
                target_version: "1".to_owned(),
                expires_at: "2099-01-01T00:00:00Z".to_owned(),
            },
        );
        fake.register_grant(
            "grant-ttl-window",
            target_desc("target-ttl-window", "2099-01-01T00:00:00Z"),
        );

        let desktop: Arc<dyn DesktopSession> = fake.clone();
        let config = test_config(&key, Duration::from_millis(80), 2, desktop);
        let server_thread = thread::spawn(move || {
            run(server_init, initial_ctx(), MemListener { rx }, config, stop)
        });

        let sess_a = "1".repeat(32);

        // 1. target.bind with kind=desktop includes validated topology.
        let bind_resp = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-bind-desk",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "target.bind",
                "deadlineMs": 5000,
                "params": {"selectionGrant": "grant-desktop-all"}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(bind_resp["ok"], true);
        assert_eq!(bind_resp["result"]["kind"], "desktop");
        assert_eq!(
            bind_resp["result"]["topology"]["version"],
            topology.version()
        );

        // A desktop descriptor without a display input grant cannot authorize a lease.
        let denied = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0", "kind": "request", "id": "req-deny-desk",
                "session": sess_a, "workspace": "ws-1", "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {
                    "runId": "run-desktop", "targets": ["target-desktop-all"], "waitMs": 0
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(denied["error"]["code"], "RESOURCE_DENIED");

        // 2. Acquire a window lease, hold a key, then advance the clock by 2,000ms without renewal.
        let window = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0", "kind": "request", "id": "req-bind-ttl-window",
                "session": sess_a, "workspace": "ws-1", "method": "target.bind",
                "deadlineMs": 5000, "params": {"selectionGrant": "grant-ttl-window"}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(window["result"]["targetToken"], "target-ttl-window");
        let acq1 = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-acq-1",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {
                    "runId": "run-ttl",
                    "targets": ["target-ttl-window"],
                    "waitMs": 0
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(acq1["ok"], true);
        let lease_1 = acq1["result"]["leaseId"].as_str().unwrap().to_owned();
        let gen_1 = acq1["result"]["generation"].as_u64().unwrap();

        let op_key = json!({
            "id": "hold-ctrl",
            "title": "按住 Control",
            "action": "keyboard.down",
            "params": {
                "target": "main",
                "key": "ControlLeft"
            },
            "on": {}
        });
        let hash_key = compute_segment_payload_hash("target-ttl-window", &op_key, None).unwrap();
        let seg1 = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-seg-1",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "segment.submit",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_1,
                    "generation": gen_1,
                    "segmentId": "seg-ttl-1",
                    "payloadHash": hash_key,
                    "targetToken": "target-ttl-window",
                    "operation": op_key
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(seg1["ok"], true);

        // Advance clock by 2,000,000 us -> lease expires and releases ControlLeft.
        fake.fake_clock().advance_us(2_000_000);
        let renew_expired = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-renew-exp",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "lease.renew",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_1,
                    "generation": gen_1
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(renew_expired["ok"], false);
        assert_eq!(renew_expired["error"]["code"], "LEASE_EXPIRED");
        wait_for_release_count(|| fake.released_batches().len(), 1);
        assert_eq!(
            fake.released_batches(),
            vec![vec![HeldInput::Key {
                key: "ControlLeft".to_owned()
            }]]
        );

        let status_expired = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-status-exp",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "lease.status",
                "deadlineMs": 5000,
                "params": {"leaseId": lease_1}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(status_expired["ok"], true);
        assert_eq!(status_expired["result"]["state"], "released");
        assert_eq!(status_expired["result"]["reason"], "LEASE_EXPIRED");

        // 3. Acquire a new lease, hold a key, simulate cleanup failure on pause -> transitions to uncertain and blocks new lease.acquire.
        let acq2 = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-acq-2",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {
                    "runId": "run-uncertain",
                    "targets": ["target-ttl-window"],
                    "waitMs": 0
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(acq2["ok"], true);
        let lease_2 = acq2["result"]["leaseId"].as_str().unwrap().to_owned();
        let gen_2 = acq2["result"]["generation"].as_u64().unwrap();

        let seg2 = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-seg-2",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "segment.submit",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_2,
                    "generation": gen_2,
                    "segmentId": "seg-ttl-2",
                    "payloadHash": hash_key,
                    "targetToken": "target-ttl-window",
                    "operation": op_key
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(seg2["ok"], true);

        fake.set_cleanup_outcome(CleanupOutcome::Failed);
        let pause_fail = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-pause-fail",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "lease.pause",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_2,
                    "generation": gen_2
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(pause_fail["ok"], true);
        assert_eq!(pause_fail["result"]["state"], "uncertain");
        assert_eq!(pause_fail["result"]["cleanup"], "failed");
        assert!(pause_fail["result"]["pauseSnapshot"].is_null());

        let acq_blocked = client_rpc(
            &mut client_a,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-acq-blocked",
                "session": sess_a,
                "workspace": "ws-1",
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {
                    "runId": "run-3",
                    "targets": ["target-ttl-window"],
                    "waitMs": 0
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(acq_blocked["ok"], false);
        assert_eq!(acq_blocked["error"]["code"], "EFFECT_UNCERTAIN");
        assert_eq!(acq_blocked["error"]["retry"], "afterQuery");

        drop(client_a);
        server_thread.join().unwrap().unwrap();
    }

    type SubmitGate = (usize, mpsc::Sender<()>, mpsc::Receiver<()>);
    type VerifyHold = (mpsc::Sender<()>, Arc<(Mutex<bool>, Condvar)>);
    type InterruptibleSignal = Arc<(Mutex<bool>, Arc<std::sync::Condvar>)>;
    type InterruptibleHoldHandle = (mpsc::Receiver<()>, InterruptibleSignal);
    type InterruptibleHold = (mpsc::Sender<()>, InterruptibleSignal);
    type InterruptibleGate = (usize, mpsc::Sender<()>, InterruptibleSignal);
    type PointerOverride = Option<Result<deskweave_platform_api::PausePoint, PlatformError>>;
    type VerifyCallback = (usize, Box<dyn FnOnce(&FakeDesktopSession) + Send>);

    struct ScriptedDesktop {
        inner: FakeDesktopSession,
        #[cfg(target_os = "linux")]
        x11: Option<deskweave_platform_linux_x11::X11Emergency>,
        submit_outcomes: Mutex<VecDeque<Result<SubmissionOutcome, PlatformError>>>,
        verify_outcomes: Mutex<VecDeque<Result<TargetStatus, PlatformError>>>,
        bind_overrides: Mutex<VecDeque<Result<TargetDescriptor, PlatformError>>>,
        target_version_override: Mutex<Option<Result<Option<String>, PlatformError>>>,
        pointer_override: Mutex<PointerOverride>,
        pointer_after_submit: Mutex<PointerOverride>,
        submit_count: Mutex<usize>,
        submit_notify: Mutex<Option<(usize, mpsc::Sender<usize>)>>,
        submit_gate: Mutex<Option<SubmitGate>>,
        panic_on_submit: Mutex<Option<usize>>,
        trigger_emergency_on_pointer: Mutex<bool>,
        pointer_count: Mutex<usize>,
        pointer_gate: Mutex<Option<SubmitGate>>,
        pointer_interrupt_count: Mutex<usize>,
        pointer_interrupt_gate: Mutex<Option<InterruptibleGate>>,
        verify_count: Mutex<usize>,
        verify_gate: Mutex<Option<SubmitGate>>,
        verify_hold: Mutex<Option<VerifyHold>>,
        verify_interrupt_count: Mutex<usize>,
        verify_interrupt_gate: Mutex<Option<InterruptibleGate>>,
        verify_interrupt_hold: Mutex<Option<InterruptibleHold>>,
        capabilities_count: Mutex<usize>,
        capabilities_interrupt_gate: Mutex<Option<InterruptibleGate>>,
        capabilities_interrupt_hold: Mutex<Option<InterruptibleHold>>,
        capabilities_interrupt_limit: Mutex<Option<usize>>,
        topology_count: Mutex<usize>,
        topology_interrupt_gate: Mutex<Option<InterruptibleGate>>,
        topology_interrupt_hold: Mutex<Option<InterruptibleHold>>,
        topology_interrupt_limit: Mutex<Option<usize>>,
        bind_count: Mutex<usize>,
        bind_interrupt_gate: Mutex<Option<InterruptibleGate>>,
        bind_interrupt_hold: Mutex<Option<InterruptibleHold>>,
        verify_on_call: Mutex<Option<VerifyCallback>>,
        release_hold: Mutex<Option<VerifyHold>>,
        takeover_gate: Mutex<Option<(mpsc::Sender<()>, mpsc::Receiver<()>)>>,
    }

    impl ScriptedDesktop {
        fn new(caps: CapabilitySnapshot, topology: Result<DisplayTopology, PlatformError>) -> Self {
            Self {
                inner: FakeDesktopSession::new(caps, topology),
                #[cfg(target_os = "linux")]
                x11: None,
                submit_outcomes: Mutex::new(VecDeque::new()),
                verify_outcomes: Mutex::new(VecDeque::new()),
                bind_overrides: Mutex::new(VecDeque::new()),
                target_version_override: Mutex::new(None),
                pointer_override: Mutex::new(None),
                pointer_after_submit: Mutex::new(None),
                submit_count: Mutex::new(0),
                submit_notify: Mutex::new(None),
                submit_gate: Mutex::new(None),
                panic_on_submit: Mutex::new(None),
                trigger_emergency_on_pointer: Mutex::new(false),
                pointer_count: Mutex::new(0),
                pointer_gate: Mutex::new(None),
                pointer_interrupt_count: Mutex::new(0),
                pointer_interrupt_gate: Mutex::new(None),
                verify_count: Mutex::new(0),
                verify_gate: Mutex::new(None),
                verify_hold: Mutex::new(None),
                verify_interrupt_count: Mutex::new(0),
                verify_interrupt_gate: Mutex::new(None),
                verify_interrupt_hold: Mutex::new(None),
                capabilities_count: Mutex::new(0),
                capabilities_interrupt_gate: Mutex::new(None),
                capabilities_interrupt_hold: Mutex::new(None),
                capabilities_interrupt_limit: Mutex::new(None),
                topology_count: Mutex::new(0),
                topology_interrupt_gate: Mutex::new(None),
                topology_interrupt_hold: Mutex::new(None),
                topology_interrupt_limit: Mutex::new(None),
                bind_count: Mutex::new(0),
                bind_interrupt_gate: Mutex::new(None),
                bind_interrupt_hold: Mutex::new(None),
                verify_on_call: Mutex::new(None),
                release_hold: Mutex::new(None),
                takeover_gate: Mutex::new(None),
            }
        }

        fn push_submit_outcome(&self, outcome: Result<SubmissionOutcome, PlatformError>) {
            self.submit_outcomes.lock().unwrap().push_back(outcome);
        }

        fn hold_next_takeover_probe(&self) -> (mpsc::Receiver<()>, mpsc::Sender<()>) {
            let (entered, started) = mpsc::channel();
            let (finish, released) = mpsc::channel();
            *self.takeover_gate.lock().unwrap() = Some((entered, released));
            (started, finish)
        }

        fn rearm_after_local_confirmation(&self, generation: u64) {
            let binding = EmergencyConfirmationBinding {
                origin: emergency_origin(&initial_ctx()),
                scope: EmergencyConfirmationScope::Rearm,
            };
            let (grant, _) = self
                .emergency()
                .confirm_locally(generation, binding.clone())
                .unwrap();
            self.emergency()
                .rearm(
                    generation,
                    &grant,
                    &binding,
                    Instant::now() + Duration::from_secs(2),
                )
                .unwrap();
        }

        fn push_verify_outcome(&self, outcome: Result<TargetStatus, PlatformError>) {
            self.verify_outcomes.lock().unwrap().push_back(outcome);
        }

        fn push_bind_override(&self, descriptor: Result<TargetDescriptor, PlatformError>) {
            self.bind_overrides.lock().unwrap().push_back(descriptor);
        }

        fn set_target_version_override(
            &self,
            override_res: Option<Result<Option<String>, PlatformError>>,
        ) {
            *self.target_version_override.lock().unwrap() = override_res;
        }

        fn set_pointer_override(&self, override_res: PointerOverride) {
            *self.pointer_override.lock().unwrap() = override_res;
        }

        fn set_pointer_after_submit(&self, override_res: PointerOverride) {
            *self.pointer_after_submit.lock().unwrap() = override_res;
        }

        fn notify_submit_after(&self, count: usize, tx: mpsc::Sender<usize>) {
            *self.submit_count.lock().unwrap() = 0;
            *self.submit_notify.lock().unwrap() = Some((count, tx));
        }

        fn gate_submit_on(&self, count: usize) -> (mpsc::Receiver<()>, mpsc::Sender<()>) {
            let (entered_tx, entered_rx) = mpsc::channel();
            let (release_tx, release_rx) = mpsc::channel();
            *self.submit_count.lock().unwrap() = 0;
            *self.submit_gate.lock().unwrap() = Some((count, entered_tx, release_rx));
            (entered_rx, release_tx)
        }

        fn panic_on_submit_number(&self, count: usize) {
            *self.submit_count.lock().unwrap() = 0;
            *self.panic_on_submit.lock().unwrap() = Some(count);
        }

        fn set_trigger_emergency_on_pointer(&self, trigger: bool) {
            *self.trigger_emergency_on_pointer.lock().unwrap() = trigger;
        }

        fn gate_verify_on(&self, count: usize) -> (mpsc::Receiver<()>, mpsc::Sender<()>) {
            let (entered_tx, entered_rx) = mpsc::channel();
            let (release_tx, release_rx) = mpsc::channel();
            *self.verify_count.lock().unwrap() = 0;
            *self.verify_gate.lock().unwrap() = Some((count, entered_tx, release_rx));
            (entered_rx, release_tx)
        }

        fn hold_all_verifies(&self) -> (mpsc::Receiver<()>, Arc<(Mutex<bool>, Condvar)>) {
            let (entered_tx, entered_rx) = mpsc::channel();
            let gate = Arc::new((Mutex::new(false), Condvar::new()));
            *self.verify_hold.lock().unwrap() = Some((entered_tx, Arc::clone(&gate)));
            (entered_rx, gate)
        }

        fn clear_verify_hold(&self) {
            *self.verify_hold.lock().unwrap() = None;
        }

        fn hold_all_releases(&self) -> (mpsc::Receiver<()>, Arc<(Mutex<bool>, Condvar)>) {
            let (entered_tx, entered_rx) = mpsc::channel();
            let gate = Arc::new((Mutex::new(false), Condvar::new()));
            *self.release_hold.lock().unwrap() = Some((entered_tx, Arc::clone(&gate)));
            (entered_rx, gate)
        }

        fn gate_pointer_on(&self, count: usize) -> (mpsc::Receiver<()>, mpsc::Sender<()>) {
            let (entered_tx, entered_rx) = mpsc::channel();
            let (release_tx, release_rx) = mpsc::channel();
            *self.pointer_count.lock().unwrap() = 0;
            *self.pointer_gate.lock().unwrap() = Some((count, entered_tx, release_rx));
            (entered_rx, release_tx)
        }

        fn make_interruptible_gate(
            count_lock: &Mutex<usize>,
            gate_lock: &Mutex<Option<InterruptibleGate>>,
            count: usize,
        ) -> InterruptibleHoldHandle {
            let (entered_tx, entered_rx) = mpsc::channel();
            let pair = Arc::new((Mutex::new(false), Arc::new(std::sync::Condvar::new())));
            *count_lock.lock().unwrap() = 0;
            *gate_lock.lock().unwrap() = Some((count, entered_tx, Arc::clone(&pair)));
            (entered_rx, pair)
        }

        fn make_interruptible_hold(
            hold_lock: &Mutex<Option<InterruptibleHold>>,
        ) -> InterruptibleHoldHandle {
            let (entered_tx, entered_rx) = mpsc::channel();
            let pair = Arc::new((Mutex::new(false), Arc::new(std::sync::Condvar::new())));
            *hold_lock.lock().unwrap() = Some((entered_tx, Arc::clone(&pair)));
            (entered_rx, pair)
        }

        fn wait_interruptible(
            count_lock: &Mutex<usize>,
            gate_lock: &Mutex<Option<InterruptibleGate>>,
            hold_lock: Option<&Mutex<Option<InterruptibleHold>>>,
            hold_limit_lock: Option<&Mutex<Option<usize>>>,
            probe: &deskweave_platform_api::ProbeDeadline,
        ) -> Result<(), PlatformError> {
            let count = {
                let mut c = count_lock.lock().unwrap();
                *c += 1;
                *c
            };
            let gate = {
                let mut slot = gate_lock.lock().unwrap();
                if slot.as_ref().is_some_and(|(target, _, _)| *target == count) {
                    slot.take().map(|(_, tx, pair)| (tx, pair))
                } else {
                    None
                }
            };
            let hold = hold_lock.and_then(|h| {
                let within_limit = hold_limit_lock
                    .and_then(|lim| *lim.lock().unwrap())
                    .is_none_or(|max| count <= max);
                if within_limit {
                    h.lock().unwrap().clone()
                } else {
                    None
                }
            });
            for (entered_tx, pair) in gate.into_iter().chain(hold) {
                let _ = entered_tx.send(());
                let (lock, cv) = &*pair;
                let guard = lock
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner);
                let _guard = probe
                    .wait_while(cv, guard, |released| !*released)
                    .map_err(|(_, err)| err)?;
            }
            Ok(())
        }

        fn gate_verify_interruptible_on(&self, count: usize) -> InterruptibleHoldHandle {
            Self::make_interruptible_gate(
                &self.verify_interrupt_count,
                &self.verify_interrupt_gate,
                count,
            )
        }

        fn hold_all_verifies_interruptible(&self) -> InterruptibleHoldHandle {
            Self::make_interruptible_hold(&self.verify_interrupt_hold)
        }

        fn clear_verify_interrupt_hold(&self) {
            *self.verify_interrupt_hold.lock().unwrap() = None;
        }

        fn gate_pointer_interruptible_on(&self, count: usize) -> InterruptibleHoldHandle {
            Self::make_interruptible_gate(
                &self.pointer_interrupt_count,
                &self.pointer_interrupt_gate,
                count,
            )
        }

        fn hold_first_n_topologies_interruptible(
            &self,
            max_calls: usize,
        ) -> InterruptibleHoldHandle {
            *self.topology_count.lock().unwrap() = 0;
            *self.topology_interrupt_limit.lock().unwrap() = Some(max_calls);
            Self::make_interruptible_hold(&self.topology_interrupt_hold)
        }

        fn hold_first_n_capabilities_interruptible(
            &self,
            max_calls: usize,
        ) -> InterruptibleHoldHandle {
            *self.capabilities_count.lock().unwrap() = 0;
            *self.capabilities_interrupt_limit.lock().unwrap() = Some(max_calls);
            Self::make_interruptible_hold(&self.capabilities_interrupt_hold)
        }

        fn hold_all_binds_interruptible(&self) -> InterruptibleHoldHandle {
            Self::make_interruptible_hold(&self.bind_interrupt_hold)
        }

        fn on_verify_call(
            &self,
            count: usize,
            cb: impl FnOnce(&FakeDesktopSession) + Send + 'static,
        ) {
            *self.verify_count.lock().unwrap() = 0;
            *self.verify_on_call.lock().unwrap() = Some((count, Box::new(cb)));
        }
    }

    impl DesktopSession for ScriptedDesktop {
        fn ordinary_input_generation(&self) -> u64 {
            self.inner.ordinary_input_generation()
        }

        fn os(&self) -> PlatformOs {
            self.inner.os()
        }

        fn arch(&self) -> PlatformArch {
            self.inner.arch()
        }

        fn backend(&self) -> BackendKind {
            self.inner.backend()
        }

        fn backend_version(&self) -> &str {
            self.inner.backend_version()
        }

        fn capabilities(&self) -> CapabilitySnapshot {
            self.inner.capabilities()
        }

        fn capabilities_with_deadline(
            &self,
            probe: &deskweave_platform_api::ProbeDeadline,
        ) -> Result<CapabilitySnapshot, PlatformError> {
            probe.check()?;
            Self::wait_interruptible(
                &self.capabilities_count,
                &self.capabilities_interrupt_gate,
                Some(&self.capabilities_interrupt_hold),
                Some(&self.capabilities_interrupt_limit),
                probe,
            )?;
            let res = self.capabilities();
            probe.check()?;
            Ok(res)
        }

        fn topology(&self) -> Result<DisplayTopology, PlatformError> {
            self.inner.topology()
        }

        fn topology_with_deadline(
            &self,
            probe: &deskweave_platform_api::ProbeDeadline,
        ) -> Result<DisplayTopology, PlatformError> {
            probe.check()?;
            Self::wait_interruptible(
                &self.topology_count,
                &self.topology_interrupt_gate,
                Some(&self.topology_interrupt_hold),
                Some(&self.topology_interrupt_limit),
                probe,
            )?;
            let res = self.topology();
            probe.check()?;
            res
        }

        fn pointer_position(&self) -> Result<deskweave_platform_api::PausePoint, PlatformError> {
            let count = {
                let mut c = self.pointer_count.lock().unwrap();
                *c += 1;
                *c
            };
            let gate = {
                let mut slot = self.pointer_gate.lock().unwrap();
                if slot.as_ref().is_some_and(|(target, _, _)| *target == count) {
                    slot.take()
                } else {
                    None
                }
            };
            if let Some((_, entered_tx, release_rx)) = gate {
                let _ = entered_tx.send(());
                let _ = release_rx.recv();
            }
            {
                let mut trigger = self.trigger_emergency_on_pointer.lock().unwrap();
                if *trigger {
                    *trigger = false;
                    let _ = self.inner.emergency().trigger_lock();
                    return Err(PlatformError::new(
                        "RESOURCE_DENIED",
                        "emergency locked during pointer query",
                    ));
                }
            }
            if let Some(ref override_res) = *self.pointer_override.lock().unwrap() {
                return override_res.clone();
            }
            self.inner.pointer_position()
        }

        fn pointer_position_with_deadline(
            &self,
            probe: &deskweave_platform_api::ProbeDeadline,
        ) -> Result<deskweave_platform_api::PausePoint, PlatformError> {
            probe.check()?;
            Self::wait_interruptible(
                &self.pointer_interrupt_count,
                &self.pointer_interrupt_gate,
                None,
                None,
                probe,
            )?;
            let res = self.pointer_position();
            probe.check()?;
            res
        }

        fn clock(&self) -> &dyn deskweave_platform_api::InputClock {
            self.inner.clock()
        }

        fn targets(&self) -> &dyn deskweave_platform_api::TargetBinding {
            self
        }

        fn capture(&self) -> &dyn deskweave_platform_api::CaptureSource {
            self.inner.capture()
        }

        fn recorder(&self) -> &dyn deskweave_platform_api::InputRecorder {
            self.inner.recorder()
        }

        fn emitter(&self) -> &dyn deskweave_platform_api::InputEmitter {
            self
        }

        fn emergency(&self) -> &dyn deskweave_platform_api::EmergencyControl {
            #[cfg(target_os = "linux")]
            if let Some(ref port) = self.x11 {
                return port;
            }
            self.inner.emergency()
        }

        fn credentials(&self) -> &dyn deskweave_platform_api::CredentialStore {
            self.inner.credentials()
        }
    }

    impl deskweave_platform_api::TargetBinding for ScriptedDesktop {
        fn bind_selection(
            &self,
            selection_grant: &str,
        ) -> Result<deskweave_platform_api::TargetDescriptor, PlatformError> {
            if let Some(next) = self.bind_overrides.lock().unwrap().pop_front() {
                if let Ok(ref desc) = next {
                    self.inner.register_target(
                        desc.clone(),
                        deskweave_platform_api::TargetStatus::Active,
                    );
                }
                return next;
            }
            self.inner.targets().bind_selection(selection_grant)
        }

        fn bind_selection_with_deadline(
            &self,
            selection_grant: &str,
            probe: &deskweave_platform_api::ProbeDeadline,
        ) -> Result<deskweave_platform_api::TargetDescriptor, PlatformError> {
            probe.check()?;
            Self::wait_interruptible(
                &self.bind_count,
                &self.bind_interrupt_gate,
                Some(&self.bind_interrupt_hold),
                None,
                probe,
            )?;
            let res = self.bind_selection(selection_grant);
            probe.check()?;
            res
        }

        fn verify_target(
            &self,
            token: &deskweave_platform_api::TargetToken,
        ) -> Result<deskweave_platform_api::TargetStatus, PlatformError> {
            let count = {
                let mut c = self.verify_count.lock().unwrap();
                *c += 1;
                *c
            };
            let cb = {
                let mut hook = self.verify_on_call.lock().unwrap();
                if hook.as_ref().is_some_and(|(target, _)| *target == count) {
                    hook.take().map(|(_, f)| f)
                } else {
                    None
                }
            };
            if let Some(f) = cb {
                f(&self.inner);
            }
            let gate = {
                let mut slot = self.verify_gate.lock().unwrap();
                if slot.as_ref().is_some_and(|(target, _, _)| *target == count) {
                    slot.take()
                } else {
                    None
                }
            };
            if let Some((_, entered_tx, release_rx)) = gate {
                let _ = entered_tx.send(());
                let _ = release_rx.recv();
            }
            let hold = self.verify_hold.lock().unwrap().clone();
            if let Some((entered_tx, release_gate)) = hold {
                let _ = entered_tx.send(());
                let (lock, cv) = &*release_gate;
                let mut released = lock.lock().unwrap();
                while !*released {
                    released = cv.wait(released).unwrap();
                }
            }
            if let Some(next) = self.verify_outcomes.lock().unwrap().pop_front() {
                return next;
            }
            self.inner.targets().verify_target(token)
        }

        fn verify_target_with_deadline(
            &self,
            token: &deskweave_platform_api::TargetToken,
            probe: &deskweave_platform_api::ProbeDeadline,
        ) -> Result<deskweave_platform_api::TargetStatus, PlatformError> {
            probe.check()?;
            Self::wait_interruptible(
                &self.verify_interrupt_count,
                &self.verify_interrupt_gate,
                Some(&self.verify_interrupt_hold),
                None,
                probe,
            )?;
            let res = self.verify_target(token);
            probe.check()?;
            res
        }

        fn focus_target(
            &self,
            token: &deskweave_platform_api::TargetToken,
        ) -> Result<(), PlatformError> {
            self.inner.targets().focus_target(token)
        }

        fn target_version(
            &self,
            token: &deskweave_platform_api::TargetToken,
        ) -> Result<Option<String>, PlatformError> {
            if let Some(ref override_res) = *self.target_version_override.lock().unwrap() {
                return override_res.clone();
            }
            self.inner.targets().target_version(token)
        }

        fn target_version_with_deadline(
            &self,
            token: &deskweave_platform_api::TargetToken,
            probe: &deskweave_platform_api::ProbeDeadline,
        ) -> Result<Option<String>, PlatformError> {
            probe.check()?;
            let res = self.target_version(token);
            probe.check()?;
            res
        }
    }

    impl deskweave_platform_api::InputEmitter for ScriptedDesktop {
        fn supports_window_trajectory(&self) -> bool {
            self.inner.emitter().supports_window_trajectory()
        }

        fn submit_event(
            &self,
            token: &deskweave_platform_api::TargetToken,
            action: &deskweave_platform_api::NativeInputAction,
        ) -> Result<deskweave_platform_api::SubmissionOutcome, PlatformError> {
            let current = {
                let mut cnt = self.submit_count.lock().unwrap();
                *cnt += 1;
                *cnt
            };
            let gate = {
                let mut guard = self.submit_gate.lock().unwrap();
                if guard
                    .as_ref()
                    .is_some_and(|(target, _, _)| *target == current)
                {
                    guard.take()
                } else {
                    None
                }
            };
            if let Some((_, entered_tx, release_rx)) = gate {
                let _ = entered_tx.send(());
                let _ = release_rx.recv();
            }
            let should_panic = {
                let mut guard = self.panic_on_submit.lock().unwrap();
                if guard.as_ref().is_some_and(|&target| target == current) {
                    guard.take();
                    true
                } else {
                    false
                }
            };
            if should_panic {
                panic!("simulated native driver panic during submit_event");
            }
            let scripted = self.submit_outcomes.lock().unwrap().pop_front();
            let outcome = match scripted {
                Some(res) => res,
                None => self.inner.emitter().submit_event(token, action),
            };
            if matches!(outcome, Ok(SubmissionOutcome::Submitted))
                && let Some(next_ptr) = self.pointer_after_submit.lock().unwrap().take()
            {
                *self.pointer_override.lock().unwrap() = Some(next_ptr);
            }
            if let Some((target_cnt, ref tx)) = *self.submit_notify.lock().unwrap()
                && current == target_cnt
            {
                let _ = tx.send(current);
            }
            outcome
        }

        fn release_held(
            &self,
            held: &[deskweave_platform_api::HeldInput],
        ) -> Result<deskweave_platform_api::CleanupOutcome, PlatformError> {
            let hold = self.release_hold.lock().unwrap().clone();
            if let Some((entered_tx, gate)) = hold {
                let _ = entered_tx.send(());
                let (lock, cv) = &*gate;
                let mut released = lock.lock().unwrap();
                while !*released {
                    released = cv.wait(released).unwrap();
                }
            }
            self.inner.emitter().release_held(held)
        }

        fn verify_takeover_input_state(
            &self,
            probe: &deskweave_platform_api::ProbeDeadline,
        ) -> Result<(), PlatformError> {
            let gate = self.takeover_gate.lock().unwrap().take();
            if let Some((entered, release)) = gate {
                let _ = entered.send(());
                let _ = release.recv();
            }
            self.inner.emitter().verify_takeover_input_state(probe)
        }
    }

    #[test]
    fn expired_acquire_and_pause_requests_leave_the_lease_untouched() {
        let (topology, capabilities) = macos_topology_and_caps();
        let desktop = Arc::new(ScriptedDesktop::new(capabilities, Ok(topology)));
        desktop
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = LeaseCoordinator::new();
        leases.attach_desktop(Arc::clone(&desktop) as Arc<dyn DesktopSession>);
        let ctx = initial_ctx();
        let stop = StopSignal::new().unwrap();
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                desktop.as_ref(),
            )
            .unwrap();
        let expired = |method: &str, params: &Map<String, Value>| {
            let req = ValidatedRequest {
                id: "expired".to_owned(),
                method: method.to_owned(),
                params: params.clone(),
                deadline: Instant::now() - Duration::from_secs(1),
                write_budget: WRITE_TIMEOUT,
            };
            let bytes = execute_validated_request(
                &req,
                &ctx,
                &ConfirmationAuthority::test(),
                desktop.as_ref(),
                &leases,
                &|| false,
                &AtomicBool::new(false),
                &stop,
                None,
            )
            .unwrap();
            let response: Value = serde_json::from_slice(&bytes).unwrap();
            assert_eq!(response["ok"], false, "{response}");
            assert_eq!(response["error"]["code"], "DEADLINE_EXCEEDED");
        };
        let acquire = json_obj(json!({"runId": "run", "targets": ["target-a"], "waitMs": 0}));
        expired("lease.acquire", &acquire);
        let lease = leases
            .handle_lease_acquire(&acquire, &ctx, desktop.as_ref(), || false, 2000)
            .unwrap();
        let pause = json_obj(json!({"leaseId": lease.lease_id, "generation": lease.generation}));
        expired("lease.pause", &pause);
        let status = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": lease.lease_id})),
                &ctx,
                desktop.as_ref(),
            )
            .unwrap();
        assert_eq!(status.state, deskweave_platform_api::LeaseState::Active);
        assert!(status.pause_snapshot.is_none());
        assert!(desktop.inner.released_batches().is_empty());
    }

    #[test]
    fn segment_submit_does_not_reset_an_expired_rpc_deadline_before_validation() {
        let (topology, capabilities) = macos_topology_and_caps();
        let scripted = ScriptedDesktop::new(capabilities, Ok(topology));
        let leases = LeaseCoordinator::new();
        let ctx = initial_ctx();
        let result = leases.handle_segment_submit_with_deadline(
            &Map::new(),
            &ctx,
            &scripted,
            Instant::now() - Duration::from_millis(1),
            None,
            None,
        );
        let failure = result.unwrap_err();
        assert_eq!(failure.error.code, "DEADLINE_EXCEEDED");
        assert!(failure.not_admitted);
    }

    struct WindowPlayback {
        desktop: Arc<ScriptedDesktop>,
        leases: LeaseCoordinator,
        ctx: SessionContext,
        lease: deskweave_platform_api::LeaseAcquireResult,
        access: crate::resource_channel::Registration,
        reference: deskweave_platform_api::TrajectoryRef,
    }

    impl WindowPlayback {
        fn new(events: Value) -> Self {
            use deskweave_platform_api::TrajectoryRef;
            let (_, mut caps) = macos_topology_and_caps();
            let fixture: deskweave_platform_api::TrajectoryDocument = serde_json::from_slice(
                include_bytes!("../../../examples/platform/physical-v11.json"),
            )
            .unwrap();
            let topology = fixture.source.unwrap().as_topology();
            caps.topology_version = Some(topology.version());
            let desktop = Arc::new(ScriptedDesktop::new(caps, Ok(topology)));
            desktop
                .inner
                .register_grant("grant", target_desc("win", "2099-01-01T00:00:00Z"));
            let leases = LeaseCoordinator::new();
            leases.attach_desktop(Arc::clone(&desktop) as Arc<dyn DesktopSession>);
            let ctx = initial_ctx();
            leases
                .handle_target_bind(
                    &json_obj(json!({"selectionGrant":"grant"})),
                    &ctx,
                    desktop.as_ref(),
                )
                .unwrap();
            let lease = leases
                .handle_lease_acquire(
                    &json_obj(json!({"runId":"run","targets":["win"],"waitMs":0})),
                    &ctx,
                    desktop.as_ref(),
                    || false,
                    5000,
                )
                .unwrap();
            let owner = Owner {
                engine_pid: 1,
                session: ctx.session_id.clone(),
                workspace_id: ctx.workspace_id.clone(),
            };
            let hub = Arc::new(ResourceHub::default());
            let stop = StopSignal::new().unwrap();
            let access = hub.register(owner.clone(), &stop).unwrap();
            let deadline = || Instant::now() + Duration::from_secs(5);
            let bytes = serde_json::to_vec(&json!({
                "formatVersion":"1.0","coordinateMode":"event","events":events
            }))
            .unwrap();
            let digest = sha256_hex(&bytes);
            let upload = hub.store.prepare(&owner,&json_obj(json!({
            "purpose":"trajectory","mediaType":"application/json","length":bytes.len(),"sha256":digest
        }))).unwrap();
            let id = upload["uploadId"].as_str().unwrap();
            hub.store.append(&owner, id, 0, &bytes).unwrap();
            let sealed = hub
                .store
                .seal(&owner, &json_obj(json!({"uploadId":id})), deadline())
                .unwrap();
            let reference = TrajectoryRef {
                resource_id: sealed["resourceId"].as_str().unwrap().to_owned(),
                sha256: digest,
            };
            Self {
                desktop,
                leases,
                ctx,
                lease,
                access,
                reference,
            }
        }

        fn submit(
            &self,
            name: &str,
            action: &str,
            params: Value,
            resource: Option<&deskweave_platform_api::TrajectoryRef>,
        ) -> Result<deskweave_platform_api::SegmentResult, crate::lease::SegmentSubmitError>
        {
            let Self {
                desktop,
                leases,
                ctx,
                lease,
                access,
                ..
            } = self;
            let op = json!({"id":"input","title":"input","action":action,"params":params,"on":{}});
            let mut request = json!({
                "leaseId":lease.lease_id, "generation":lease.generation, "segmentId":name,
                "targetToken":"win","operation":op,
                "payloadHash":compute_segment_payload_hash("win",&op,resource).unwrap()
            });
            if let Some(item) = resource {
                request["trajectoryRef"] = json!(item);
            }
            leases.handle_segment_submit_with_deadline(
                request.as_object().unwrap(),
                ctx,
                desktop.as_ref(),
                Instant::now() + Duration::from_secs(5),
                None,
                Some(&access.0),
            )
        }

        fn play(
            &self,
            id: &str,
        ) -> Result<deskweave_platform_api::SegmentResult, crate::lease::SegmentSubmitError>
        {
            self.submit(
                id,
                "input.trajectory",
                json!({"target":"main","trajectory":"ink"}),
                Some(&self.reference),
            )
        }

        fn pause(&self) -> deskweave_platform_api::LeaseSnapshot {
            let Self {
                desktop,
                leases,
                ctx,
                lease,
                ..
            } = self;
            leases
                .handle_lease_pause(
                    &json_obj(json!({"leaseId":lease.lease_id,"generation":lease.generation})),
                    ctx,
                    desktop.as_ref(),
                    5000,
                )
                .unwrap()
        }

        fn resume(
            &self,
            pause_id: &str,
            attempt: &str,
        ) -> Result<deskweave_platform_api::LeaseSnapshot, PlatformError> {
            let params = json!({
                "leaseId": self.lease.lease_id, "generation": self.lease.generation,
                "pauseId": pause_id, "resumeAttemptId": attempt, "resumePlanHash": "b".repeat(64)
            });
            self.leases.handle_lease_resume(
                &json_obj(params),
                &self.ctx,
                self.desktop.as_ref(),
                5000,
            )
        }
    }

    #[test]
    fn ordinary_input_before_admission_exposes_the_pause_during_the_probe() {
        use deskweave_platform_api::LeaseState;
        let case = WindowPlayback::new(json!([{"atUs":0,"kind":"text","text":"A"}]));
        let status = || {
            case.leases.handle_lease_status(
                &json_obj(json!({"leaseId":case.lease.lease_id})),
                &case.ctx,
                case.desktop.as_ref(),
            )
        };
        let (entered, release) = case.desktop.gate_pointer_on(1);
        case.desktop.inner.signal_ordinary_input();
        let stop = StopSignal::new().unwrap();
        let (waiting, refused, joined, settled) = thread::scope(|scope| {
            scope.spawn(|| {
                case.leases
                    .drive_target_monitor_loop(case.desktop.as_ref(), &stop)
            });
            let gate = entered.recv_timeout(Duration::from_secs(5));
            let waiting = status();
            let refused = case.play("ink");
            let joined = case.leases.handle_lease_pause(
                &json_obj(
                    json!({"leaseId":case.lease.lease_id,"generation":case.lease.generation}),
                ),
                &case.ctx,
                case.desktop.as_ref(),
                5000,
            );
            let released = release.send(());
            let limit = Instant::now() + Duration::from_secs(5);
            let settled = loop {
                let current = status();
                if !current
                    .as_ref()
                    .is_ok_and(|s| s.state == LeaseState::Pausing)
                    || Instant::now() >= limit
                {
                    break current;
                }
                thread::sleep(Duration::from_millis(5));
            };
            stop.trigger();
            case.leases.notify_all();
            gate.unwrap();
            released.unwrap();
            (waiting, refused, joined, settled)
        });
        assert_eq!(waiting.unwrap().state, LeaseState::Pausing);
        let failure = refused.unwrap_err();
        assert!(failure.not_admitted);
        assert_eq!(failure.error.code, "DESKTOP_BUSY");
        assert_eq!(joined.unwrap().state, LeaseState::Pausing);
        assert_eq!(settled.unwrap().state, LeaseState::Paused);
        assert!(case.desktop.inner.submitted_actions().is_empty());
    }

    #[test]
    fn ordinary_input_during_resume_preserves_the_original_cursor() {
        use deskweave_platform_api::{LeaseState, SegmentState};
        let case = WindowPlayback::new(json!([{"atUs":0,"kind":"text","text":"A"}]));
        case.desktop
            .on_verify_call(1, FakeDesktopSession::signal_ordinary_input);
        let paused = case.play("ink").unwrap();
        assert_eq!(paused.state, SegmentState::Paused);
        let snapshot = case.pause().pause_snapshot.unwrap();
        assert_eq!(snapshot.cursor.as_ref().unwrap().next_event_index, 0);
        let resume = |attempt| case.resume(&snapshot.pause_id, attempt);
        case.desktop
            .on_verify_call(1, FakeDesktopSession::signal_ordinary_input);
        assert_eq!(resume("interrupted").unwrap_err().code, "RESOURCE_DENIED");
        assert_eq!(case.pause().pause_snapshot.as_ref(), Some(&snapshot));
        assert_eq!(case.play("ink").unwrap(), paused);
        assert!(case.desktop.inner.submitted_actions().is_empty());
        assert_eq!(resume("again").unwrap().state, LeaseState::Active);
        assert_eq!(case.play("ink").unwrap().state, SegmentState::Sent);
        assert_eq!(case.desktop.inner.submitted_actions().len(), 1);
    }

    #[test]
    fn ordinary_input_during_the_last_resumed_event_keeps_the_end_cursor() {
        use deskweave_platform_api::{LeaseState, SegmentState};
        let case = WindowPlayback::new(json!([{"atUs":0,"kind":"text","text":"A"}]));
        case.desktop.inner.signal_ordinary_input();
        let original = case.play("ink").unwrap();
        assert_eq!(original.state, SegmentState::Paused);
        let first = case.pause().pause_snapshot.unwrap();
        let start = first.cursor.unwrap();
        assert_eq!(start.next_event_index, 0);
        let paused = thread::scope(|scope| {
            let (entered, release) = case.desktop.gate_submit_on(1);
            let worker = scope.spawn(|| case.resume(&first.pause_id, "continue"));
            entered.recv_timeout(Duration::from_secs(5)).unwrap();
            case.desktop.inner.signal_ordinary_input();
            release.send(()).unwrap();
            worker.join().unwrap().unwrap()
        });
        assert_eq!(paused.state, LeaseState::Paused);
        let end = paused.pause_snapshot.unwrap();
        let cursor = end.cursor.unwrap();
        assert_ne!(end.pause_id, first.pause_id);
        assert_eq!(cursor.segment_id, start.segment_id);
        assert_eq!(cursor.payload_hash, start.payload_hash);
        assert_eq!((cursor.next_event_index, cursor.event_count), (1, 1));
        assert_eq!(case.play("ink").unwrap().state, SegmentState::Paused);
        assert_eq!(
            case.resume(&end.pause_id, "finish").unwrap().state,
            LeaseState::Active
        );
        assert_eq!(case.play("ink").unwrap().state, SegmentState::Sent);
        assert_eq!(case.desktop.inner.submitted_actions().len(), 1);
    }

    #[test]
    fn window_trajectory_paused_before_admission_keeps_the_original_seal() {
        use deskweave_platform_api::SegmentState;
        let case = WindowPlayback::new(json!([{"atUs":0,"kind":"text","text":"合成窗口"}]));
        case.desktop.inner.disable_input_history();
        let paused = thread::scope(|scope| {
            let (entered, release) = case.desktop.gate_verify_on(1);
            let work = scope.spawn(|| case.play("ink"));
            entered.recv_timeout(Duration::from_secs(5)).unwrap();
            let paused = case.pause();
            release.send(()).unwrap();
            for failure in [
                work.join().unwrap().unwrap_err(),
                case.play("ink").unwrap_err(),
            ] {
                assert_eq!(failure.error.code, "DESKTOP_BUSY");
                assert!(failure.not_admitted);
            }
            paused
        });
        let snapshot = paused.pause_snapshot.unwrap();
        assert!(snapshot.cursor.is_none());
        case.leases.handle_lease_resume(
            &json_obj(json!({
                "leaseId":case.lease.lease_id,"generation":case.lease.generation,
                "pauseId":snapshot.pause_id,"resumeAttemptId":"continue","resumePlanHash":"c".repeat(64)
            })),
            &case.ctx, case.desktop.as_ref(), 5000,
        ).unwrap();
        let sent = case.play("ink").unwrap();
        assert_eq!(sent.state, SegmentState::Sent);
        assert!(case.desktop.inner.submitted_actions().is_empty());
        case.pause();
        assert_eq!(case.play("ink").unwrap(), sent);
    }

    #[test]
    fn window_trajectory_at_zero_still_pauses_on_late_dispatch() {
        use deskweave_platform_api::{HeldInput, SegmentState};
        let case = WindowPlayback::new(json!([
            {"atUs":0,"kind":"key.down","key":"KeyA"},
            {"atUs":0,"kind":"key.up","key":"KeyA"}
        ]));
        let result = thread::scope(|scope| {
            let (entered, release) = case.desktop.gate_submit_on(1);
            let work = scope.spawn(|| case.play("zero"));
            entered.recv_timeout(Duration::from_secs(5)).unwrap();
            case.desktop.inner.fake_clock().advance_us(35_000);
            release.send(()).unwrap();
            work.join().unwrap().unwrap()
        });
        assert_eq!(result.state, SegmentState::Paused);
        assert_eq!(case.play("zero").unwrap(), result);
        let paused = case
            .leases
            .handle_lease_status(
                &json_obj(json!({"leaseId":case.lease.lease_id})),
                &case.ctx,
                case.desktop.as_ref(),
            )
            .unwrap();
        assert_eq!(paused.reason.as_deref(), Some("INPUT_TIMING_OVERRUN"));
        let snap = paused.pause_snapshot.unwrap();
        assert_eq!(
            case.desktop.inner.released_batches(),
            vec![vec![HeldInput::Key { key: "KeyA".into() }]]
        );
        let cursor = snap.cursor.unwrap();
        assert_eq!((cursor.next_event_index, cursor.event_count), (1, 2));
        assert_eq!(case.desktop.inner.submitted_actions().len(), 1);
        let plan = "a".repeat(64);
        case.leases
            .register_confirmation(
                "confirm-zero",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: case.ctx.workspace_id.clone(),
                    lease_id: case.lease.lease_id.clone(),
                    pause_id: snap.pause_id.clone(),
                    agent_epoch: case.ctx.agent_epoch.clone(),
                    generation: case.lease.generation,
                    checkpoint_hash: snap.checkpoint_hash,
                    resume_plan_hash: plan.clone(),
                    restore_target_token: Some("win".to_owned()),
                    pointer_to_restore: None,
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();
        let active = case
            .leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId":case.lease.lease_id, "generation":case.lease.generation,
                    "pauseId":snap.pause_id, "resumeAttemptId":"attempt-zero",
                    "resumePlanHash":plan, "confirmationGrant":"confirm-zero"
                })),
                &case.ctx,
                case.desktop.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(active.state, deskweave_platform_api::LeaseState::Active);
        assert_eq!(case.play("zero").unwrap().state, SegmentState::Sent);
        use NativeInputAction::{KeyDown, KeyUp};
        assert_eq!(
            case.desktop
                .inner
                .submitted_actions()
                .into_iter()
                .map(|(_, action)| action)
                .collect::<Vec<_>>(),
            vec![
                KeyDown("KeyA".into()),
                KeyDown("KeyA".into()),
                KeyUp("KeyA".into())
            ]
        );
    }

    #[test]
    fn window_trajectory_transfers_once_and_preserves_holds_across_nodes() {
        use deskweave_platform_api::{PhysicalPoint, PointerButton, SegmentState};
        let case = WindowPlayback::new(json!([
                {"atUs":0,"kind":"pointer.move","x":-3,"y":4},
                {"atUs":0,"kind":"key.down","key":"KeyA"},
                {"atUs":0,"kind":"pointer.button","button":"left","state":"down"},
                {"atUs":0,"kind":"pointer.delta","dx":3,"dy":5},
                {"atUs":0,"kind":"pointer.button","button":"left","state":"up"},
                {"atUs":0,"kind":"key.up","key":"KeyA"},
                {"atUs":0,"kind":"text","text":"织🧵"}
        ]));
        let key = |id: &str, action: &str, key: &str| {
            case.submit(id, action, json!({"target":"main","key":key}), None)
                .unwrap()
        };
        key("press", "keyboard.down", "KeyA");
        let conflict = case.play("conflict").unwrap_err();
        assert!(conflict.not_admitted);
        assert_eq!(conflict.error.code, "RESOURCE_DENIED");
        key("release", "keyboard.up", "KeyA");
        key("shift", "keyboard.down", "ShiftLeft");
        let sent = case.play("draw").unwrap();
        assert_eq!(sent.state, SegmentState::Sent);
        assert_eq!(case.play("draw").unwrap(), sent);
        let missing = case.play("next").unwrap_err();
        assert!(missing.not_admitted);
        assert_eq!(missing.error.code, "RESOURCE_NOT_FOUND");
        use NativeInputAction::*;
        assert_eq!(
            case.desktop
                .inner
                .submitted_actions()
                .into_iter()
                .map(|(_, action)| action)
                .collect::<Vec<_>>(),
            vec![
                KeyDown("KeyA".into()),
                KeyUp("KeyA".into()),
                KeyDown("ShiftLeft".into()),
                PointerMovePhysical(PhysicalPoint { x: -3, y: 4 }),
                KeyDown("KeyA".into()),
                PointerButtonDown(PointerButton::Left),
                PointerDelta { dx: 3.0, dy: 5.0 },
                PointerButtonUp(PointerButton::Left),
                KeyUp("KeyA".into()),
                UnicodeText("织🧵".into())
            ]
        );
        let paused = case.pause();
        assert_eq!(
            paused.pause_snapshot.unwrap().held_inputs,
            vec![deskweave_platform_api::HeldInput::Key {
                key: "ShiftLeft".into()
            }]
        );
    }

    #[test]
    fn segment_submit_marks_only_failures_before_admission() {
        use deskweave_platform_api::TrajectoryRef;

        let (topology, capabilities) = macos_topology_and_caps();
        let desktop = ScriptedDesktop::new(capabilities, Ok(topology));
        desktop
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = LeaseCoordinator::new();
        let ctx = initial_ctx();
        let stop = StopSignal::new().unwrap();
        let rpc = |id: &str, method: &str, params: Value| -> Value {
            let envelope = json_obj(emergency_request(&ctx, id, method, params));
            let bytes = match validate_request_envelope(&envelope, &ctx).unwrap() {
                EnvelopeCheck::EarlyResponse(bytes, _) => bytes,
                EnvelopeCheck::Valid(req) => execute_validated_request(
                    &req,
                    &ctx,
                    &ConfirmationAuthority::test(),
                    &desktop,
                    &leases,
                    &|| false,
                    &AtomicBool::new(false),
                    &stop,
                    None,
                )
                .unwrap(),
            };
            serde_json::from_slice(&bytes).unwrap()
        };
        let rejected = |reply: Value, code: &str, retry: &str| {
            assert_eq!(reply["error"]["code"], code, "{reply}");
            assert_eq!(reply["error"]["retry"], retry);
            assert_eq!(reply["error"]["details"], json!({"segmentAdmitted": false}));
        };
        let unmarked = |reply: Value, code: &str| {
            assert_eq!(reply["error"]["code"], code, "{reply}");
            assert!(reply["error"].get("details").is_none(), "{reply}");
        };
        rejected(
            rpc("bad", "segment.submit", json!([])),
            "INVALID_ARGUMENT",
            "never",
        );
        unmarked(rpc("other", "lease.acquire", json!([])), "INVALID_ARGUMENT");
        assert_eq!(
            rpc("bind", "target.bind", json!({"selectionGrant":"grant-a"}))["ok"],
            true
        );
        let grant = rpc(
            "lease",
            "lease.acquire",
            json!({"runId":"run", "targets":["target-a"], "waitMs":0}),
        );
        assert_eq!(grant["ok"], true);
        let segment = |id: &str| {
            let operation = json!({
                "id":"type", "title":"输入", "action":"keyboard.text",
                "params":{"target":"main", "text":"x", "intervalMs":0}, "on":{}
            });
            json!({
                "segmentId":id, "targetToken":"target-a",
                "leaseId":grant["result"]["leaseId"], "generation":grant["result"]["generation"],
                "payloadHash":compute_segment_payload_hash("target-a", &operation, None).unwrap(),
                "operation":operation
            })
        };
        let submit = |id: &str| rpc(id, "segment.submit", segment(id));
        let mut unsupported = segment("trajectory");
        let reference = TrajectoryRef {
            resource_id: "path".into(),
            sha256: "1".repeat(64),
        };
        unsupported["operation"] = json!({
            "id":"path", "title":"轨迹", "action":"input.trajectory",
            "params":{"target":"main", "trajectory":"line"}, "on":{}
        });
        unsupported["payloadHash"] = json!(
            compute_segment_payload_hash("target-a", &unsupported["operation"], Some(&reference))
                .unwrap()
        );
        unsupported["trajectoryRef"] = json!(reference);
        rejected(
            rpc("trajectory", "segment.submit", unsupported),
            "CAPABILITY_NOT_IMPLEMENTED",
            "never",
        );

        // The first probe gates admission. The next runs after the running receipt exists.
        for code in ["RESOURCE_DENIED", "DEADLINE_EXCEEDED"] {
            let error = PlatformError::new(code, "probe").with_retry("afterQuery");
            desktop.push_verify_outcome(Err(error.clone()));
            rejected(submit(&format!("before-{code}")), code, "afterQuery");
            desktop.push_verify_outcome(Ok(TargetStatus::Active));
            desktop.push_verify_outcome(Err(error));
            unmarked(submit(&format!("after-{code}")), code);
        }
        assert_eq!(*desktop.submit_count.lock().unwrap(), 0);
        desktop.push_submit_outcome(Err(PlatformError::new("RESOURCE_DENIED", "emitter")));
        unmarked(submit("emitter"), "RESOURCE_DENIED");
        assert_eq!(*desktop.submit_count.lock().unwrap(), 1);

        thread::scope(|scope| {
            let (started, finish) = desktop.gate_submit_on(1);
            let original = scope.spawn(|| submit("live"));
            started.recv_timeout(Duration::from_secs(2)).unwrap();
            rejected(submit("busy"), "DESKTOP_BUSY", "afterQuery");
            assert_eq!(submit("live")["result"]["state"], "running");
            let mut conflict = segment("live");
            conflict["generation"] = json!(grant["result"]["generation"].as_u64().unwrap() + 1);
            unmarked(
                rpc("conflict", "segment.submit", conflict),
                "REQUEST_CONFLICT",
            );
            finish.send(()).unwrap();
            let sent = original.join().unwrap();
            assert_eq!(sent["result"]["state"], "sent");
            assert_eq!(submit("live"), sent);
            assert_eq!(*desktop.submit_count.lock().unwrap(), 1);
        });

        desktop.on_verify_call(2, |d| {
            d.fake_clock().advance_us(LEASE_TTL_US + 1);
        });
        unmarked(submit("expired-during"), "LEASE_EXPIRED");
        rejected(submit("expired-before"), "LEASE_EXPIRED", "never");
    }

    #[test]
    fn ipc_emergency_status_reports_cross_workspace_cleanup_and_takeover() {
        use deskweave_platform_api::{CleanupOutcome, compute_segment_payload_hash};

        enum UncertainInput {
            BeforeStop,
            AfterStop(Result<SubmissionOutcome, PlatformError>),
        }

        for (release_outcome, uncertainty, expected_cleanup, requires_manual_takeover) in [
            (CleanupOutcome::Succeeded, None, "succeeded", false),
            (CleanupOutcome::Failed, None, "failed", true),
            (
                CleanupOutcome::Succeeded,
                Some(UncertainInput::BeforeStop),
                "succeeded",
                true,
            ),
            (
                CleanupOutcome::Succeeded,
                Some(UncertainInput::AfterStop(Ok(SubmissionOutcome::Uncertain))),
                "succeeded",
                true,
            ),
            (
                CleanupOutcome::Succeeded,
                Some(UncertainInput::AfterStop(Err(PlatformError::new(
                    "INPUT_INJECTION_FAILED",
                    "native dispatch result unknown",
                )))),
                "succeeded",
                true,
            ),
        ] {
            let (topology, capabilities) = macos_topology_and_caps();
            let desktop = Arc::new(ScriptedDesktop::new(capabilities, Ok(topology)));
            desktop.inner.register_grant(
                "grant-status",
                target_desc("target-a", "2099-01-01T00:00:00Z"),
            );
            desktop.inner.set_cleanup_outcome(release_outcome);
            let leases = Arc::new(LeaseCoordinator::new());
            leases.attach_desktop(Arc::clone(&desktop) as Arc<dyn DesktopSession>);
            let owner = make_ctx("owner-session", "owner-workspace");
            leases
                .handle_target_bind(
                    &json_obj(json!({"selectionGrant": "grant-status"})),
                    &owner,
                    desktop.as_ref(),
                )
                .unwrap();
            let lease = leases
                .handle_lease_acquire(
                    &json_obj(json!({"runId": "run-owner", "targets": ["target-a"], "waitMs": 0})),
                    &owner,
                    desktop.as_ref(),
                    || false,
                    5000,
                )
                .unwrap();
            let press = |id, key| {
                let operation = json!({
                    "id": id, "title": "保持按键", "action": "keyboard.down",
                    "params": {"target": "main", "key": key}, "on": {}
                });
                let hash = compute_segment_payload_hash("target-a", &operation, None).unwrap();
                leases.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lease.lease_id, "generation": lease.generation,
                        "segmentId": id, "payloadHash": hash, "targetToken": "target-a",
                        "operation": operation
                    })),
                    &owner,
                    desktop.as_ref(),
                    5000,
                )
            };
            assert_eq!(
                press("hold-shift", "ShiftLeft").unwrap().state,
                deskweave_platform_api::SegmentState::Sent
            );
            let (server_stream, mut client) = MemStream::pair();
            let ctx = initial_ctx();
            let stop = StopSignal::new().unwrap();
            let server = {
                let desktop = Arc::clone(&desktop) as Arc<dyn DesktopSession>;
                let (ctx, stop, leases) = (ctx.clone(), stop.clone(), Arc::clone(&leases));
                thread::spawn(move || {
                    serve_session_with_coordinator(
                        server_stream,
                        &ctx,
                        &ConfirmationAuthority::test(),
                        desktop,
                        leases,
                        Arc::new(|| false),
                        FRAME_READ_TIMEOUT,
                        &stop,
                        None,
                    )
                })
            };
            let rpc = |client: &mut MemStream, id: &str, method: &str, params| {
                client_rpc(
                    client,
                    &json!({
                        "protocolVersion": "1.0", "kind": "request", "id": id,
                        "session": ctx.session_id, "workspace": ctx.workspace_id,
                        "method": method, "deadlineMs": 5000, "params": params
                    }),
                    &stop,
                )
            };
            let (entered, gate) = desktop.hold_all_releases();
            let stop_rpc =
                |client: &mut MemStream| rpc(client, "stop", "emergency.stop", json!({}));
            let (stopped, uncertain) = thread::scope(|scope| match uncertainty {
                None => (stop_rpc(&mut client), None),
                Some(UncertainInput::BeforeStop) => {
                    desktop.push_submit_outcome(Ok(SubmissionOutcome::Uncertain));
                    let result = press("hold-control", "ControlLeft");
                    (stop_rpc(&mut client), Some(result))
                }
                Some(UncertainInput::AfterStop(outcome)) => {
                    desktop.push_submit_outcome(outcome);
                    let (entered, finish) = desktop.gate_submit_on(1);
                    let worker = scope.spawn(|| press("hold-control", "ControlLeft"));
                    let submitted = entered.recv_timeout(Duration::from_secs(2));
                    let stopped = stop_rpc(&mut client);
                    let unblocked = finish.send(());
                    submitted.unwrap();
                    unblocked.unwrap();
                    (stopped, Some(worker.join().unwrap()))
                }
            });
            let origin = emergency_origin(&ctx);
            let confirmation = leases.register_emergency_confirmation(
                desktop.emergency().generation(),
                origin.clone(),
                EmergencyAction::Rearm,
                desktop.as_ref(),
            );
            let release_started = entered.recv_timeout(Duration::from_secs(2));
            let pending = rpc(&mut client, "pending", "emergency.status", json!({}));
            let repeated = rpc(&mut client, "repeated", "emergency.status", json!({}));
            let private = rpc(
                &mut client,
                "private",
                "lease.status",
                json!({"leaseId": lease.lease_id}),
            );
            let invalid = rpc(
                &mut client,
                "invalid",
                "emergency.status",
                json!({"leaseId": lease.lease_id}),
            );
            {
                let (lock, changed) = &*gate;
                *lock.lock().unwrap() = true;
                changed.notify_all();
            }
            if let Some(uncertain) = uncertain {
                let input = uncertain.unwrap();
                assert_eq!(input.state, deskweave_platform_api::SegmentState::Uncertain);
                assert_eq!(input.cleanup, CleanupOutcome::Pending);
            }
            let stopped = stopped.unwrap();
            let generation = stopped["result"]["generation"].as_u64().unwrap();
            assert_eq!(stopped["result"]["cleanup"], "pending");
            release_started.unwrap();
            let pending_status = json!({
                "state": "locked", "generation": generation, "cleanup": "pending",
                "requiresManualTakeover": false
            });
            assert_eq!(pending.unwrap()["result"], pending_status);
            assert_eq!(repeated.unwrap()["result"], pending_status);
            assert_eq!(private.unwrap()["error"]["code"], "ACCESS_DENIED");
            assert_eq!(invalid.unwrap()["error"]["code"], "INVALID_ARGUMENT");

            let until = Instant::now() + Duration::from_secs(2);
            let mut poll = 0;
            let settled = loop {
                let id = format!("settled-{poll}");
                let reply = rpc(&mut client, id.as_str(), "emergency.status", json!({})).unwrap();
                let status = &reply["result"];
                if status["cleanup"] != "pending" {
                    break status.clone();
                }
                assert!(Instant::now() < until, "emergency cleanup stayed pending");
                poll += 1;
                thread::sleep(Duration::from_millis(5));
            };
            assert_eq!(
                settled,
                json!({
                    "state": "locked", "generation": generation, "cleanup": expected_cleanup,
                    "requiresManualTakeover": requires_manual_takeover
                })
            );
            let rearmed = rpc(
                &mut client,
                "rearm",
                "emergency.rearm",
                emergency_unlock_params(
                    &origin,
                    generation,
                    "emergency.rearm",
                    &confirmation.unwrap().0,
                    "rearm",
                ),
            )
            .unwrap();
            if requires_manual_takeover {
                assert_eq!(rearmed["error"]["code"], "RESOURCE_DENIED");
            } else {
                assert_eq!(rearmed["result"]["state"], "armed");
                let armed = rpc(&mut client, "armed", "emergency.status", json!({})).unwrap();
                assert_eq!(
                    armed["result"],
                    json!({
                        "state": "armed", "generation": rearmed["result"]["generation"],
                        "cleanup": "notRequired", "requiresManualTakeover": false
                    })
                );
            }
            drop(client);
            server.join().unwrap().unwrap();
        }
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn stalled_x11_origin_probe_cannot_strand_stop_or_session_shutdown() {
        for method in [
            "emergency.xorg.context",
            "agent.confirmation.register",
            "emergency.rearm",
        ] {
            let (topology, capabilities) = macos_topology_and_caps();
            let mut desktop = ScriptedDesktop::new(capabilities, Ok(topology));
            let (entered, started) = mpsc::channel();
            let (release, gate) = mpsc::channel();
            let gate = Mutex::new(gate);
            desktop.x11 = Some(
                deskweave_platform_linux_x11::X11Emergency::with_session_probe(move |_| {
                    let _ = entered.send(());
                    let _ = gate.lock().unwrap().recv_timeout(Duration::from_secs(6));
                    None
                }),
            );
            let desktop = Arc::new(desktop);
            let leases = Arc::new(LeaseCoordinator::new());
            let stop = StopSignal::new().unwrap();
            let ctx = initial_ctx();
            let (mut client, server) = emergency_session(&ctx, &desktop, &leases, &stop);
            let mut origin = emergency_origin(&ctx);
            origin.window_id = "x11:1:2:1:00ab210f:c1e8f04d4d4d4afbbbfaf6288bca4581".into();
            let generation = desktop.emergency().trigger_lock().unwrap();
            if method == "emergency.rearm" {
                let error = leases
                    .handle_emergency_unlock(
                        EmergencyUnlock {
                            action: EmergencyAction::Rearm,
                            expected_generation: generation,
                            grant: "1",
                            origin: origin.clone(),
                        },
                        desktop.as_ref(),
                        &|| true,
                        Instant::now() + Duration::from_secs(1),
                    )
                    .unwrap_err();
                assert_eq!(error.code, "RESOURCE_DENIED");
                assert!(started.try_recv().is_err());
            }
            let request = match method {
                "emergency.xorg.context" => emergency_request(&ctx, "query", method, json!({})),
                "emergency.rearm" => emergency_request(
                    &ctx,
                    "unlock",
                    method,
                    emergency_unlock_params(&origin, generation, method, &"1".repeat(32), "unlock"),
                ),
                _ => {
                    let challenge = client_rpc(
                        &mut client,
                        &json!({"kind":"agent.confirmation.challenge.request"}),
                        &stop,
                    )
                    .unwrap();
                    let proof = signed_emergency_proof(
                        &origin,
                        generation,
                        "emergency.rearm",
                        json!({"kind":"register", "nonce":challenge["nonce"]}),
                    );
                    json!({"kind":method, "version":VERSION, "claim":proof["claim"], "signature":proof["signature"]})
                }
            };
            let (mut reader, mut writer) = client.split().unwrap();
            write_json_frame(&mut writer, &request, &stop).unwrap();
            started.recv_timeout(Duration::from_secs(2)).unwrap();
            write_json_frame(
                &mut writer,
                &emergency_request(&ctx, "urgent", "emergency.stop", json!({})),
                &stop,
            )
            .unwrap();
            let mut reply = read_json_frame(&mut reader, &stop).unwrap();
            if reply["replyTo"] != "urgent" {
                assert!(
                    reply["code"] == "DEADLINE_EXCEEDED"
                        || reply["error"]["code"] == "DEADLINE_EXCEEDED"
                );
                reply = read_json_frame(&mut reader, &stop).unwrap();
            }
            assert_eq!(reply["replyTo"], "urgent");
            assert_eq!(reply["result"]["generation"], generation + 1);
            drop(writer);
            let until = Instant::now() + Duration::from_secs(1);
            while !server.is_finished() && Instant::now() < until {
                thread::sleep(Duration::from_millis(5));
            }
            assert!(server.is_finished(), "{method} held the connection open");
            server.join().unwrap().unwrap();
            release.send(()).unwrap();
            assert_eq!(desktop.emergency().generation(), generation + 1);
        }
    }

    #[test]
    fn emergency_confirmation_requires_the_same_authenticated_native_origin() {
        let (topology, capabilities) = macos_topology_and_caps();
        let desktop = Arc::new(ScriptedDesktop::new(capabilities, Ok(topology)));
        let leases = Arc::new(LeaseCoordinator::new());
        let stop = StopSignal::new().unwrap();
        let ctx = initial_ctx();
        let (mut client, server) = emergency_session(&ctx, &desktop, &leases, &stop);
        let origin = emergency_origin(&ctx);
        let generation = leases.trigger_emergency_stop(desktop.as_ref()).unwrap();
        let generation = serde_json::to_value(generation).unwrap()["generation"]
            .as_u64()
            .unwrap();

        let mut old_epoch = origin.clone();
        old_epoch.agent_epoch = "b".repeat(64);
        let denied = register_emergency_on_wire(
            &mut client,
            &stop,
            &old_epoch,
            generation,
            "emergency.rearm",
        );
        assert_eq!(denied["code"], "ACCESS_DENIED");
        let registered =
            register_emergency_on_wire(&mut client, &stop, &origin, generation, "emergency.rearm");
        assert_eq!(registered["expiresInMs"], 30_000);
        let grant = registered["confirmationGrant"].as_str().unwrap();
        let params =
            emergency_unlock_params(&origin, generation, "emergency.rearm", grant, "original");
        let rearm = |client: &mut MemStream, ctx: &SessionContext, id, params| {
            client_rpc(
                client,
                &emergency_request(ctx, id, "emergency.rearm", params),
                &stop,
            )
            .unwrap()
        };
        for other in [
            make_ctx("other-session", &ctx.workspace_id),
            make_ctx("other-session", "ws-2"),
        ] {
            let (mut other_client, other_server) =
                emergency_session(&other, &desktop, &leases, &stop);
            assert_eq!(
                rearm(&mut other_client, &other, "forwarded", params.clone())["error"]["code"],
                "ACCESS_DENIED"
            );
            let other_origin = emergency_origin(&other);
            let differently_signed = emergency_unlock_params(
                &other_origin,
                generation,
                "emergency.rearm",
                grant,
                "signed-other",
            );
            assert_eq!(
                rearm(
                    &mut other_client,
                    &other,
                    "signed-other",
                    differently_signed
                )["error"]["code"],
                "RESOURCE_DENIED"
            );
            drop(other_client);
            other_server.join().unwrap().unwrap();
        }

        let mut other_window = origin.clone();
        other_window.window_id = "other-window".to_owned();
        let mut other_client = origin.clone();
        other_client.client_id = "other-client".to_owned();
        for wrong_origin in [&other_window, &other_client] {
            let attempted = emergency_unlock_params(
                wrong_origin,
                generation,
                "emergency.rearm",
                grant,
                "wrong-native-origin",
            );
            assert_eq!(
                rearm(&mut client, &ctx, "wrong-native-origin", attempted)["error"]["code"],
                "RESOURCE_DENIED"
            );
        }
        let stale = emergency_unlock_params(
            &old_epoch,
            generation,
            "emergency.rearm",
            grant,
            "old-epoch",
        );
        assert_eq!(
            rearm(&mut client, &ctx, "old-epoch", stale)["error"]["code"],
            "ACCESS_DENIED"
        );
        let grant_only = json!({"expectedGeneration": generation, "confirmationGrant": grant});
        assert_eq!(
            rearm(&mut client, &ctx, "grant-only", grant_only)["error"]["code"],
            "INVALID_ARGUMENT"
        );
        let mut changed = params.clone();
        changed["localProof"]["claim"] = json!("{}");
        assert_eq!(
            rearm(&mut client, &ctx, "bad-signature", changed)["error"]["code"],
            "ACCESS_DENIED"
        );
        assert_eq!(
            rearm(&mut client, &ctx, "copied-proof", params.clone())["error"]["code"],
            "ACCESS_DENIED"
        );
        assert_eq!(desktop.emergency().generation(), generation);
        assert_eq!(
            rearm(&mut client, &ctx, "original", params.clone())["result"],
            json!({"state": "armed", "generation": generation + 1})
        );
        assert_eq!(
            rearm(&mut client, &ctx, "original", params)["error"]["code"],
            "RESOURCE_DENIED"
        );
        drop(client);
        server.join().unwrap().unwrap();
    }

    #[test]
    fn emergency_takeover_checks_input_then_finishes_the_original_lease_once() {
        check_takeover_after_native_release(deskweave_platform_api::CleanupOutcome::Succeeded);
    }

    #[test]
    fn emergency_takeover_can_verify_pending_release_after_worker_exits() {
        check_takeover_after_native_release(deskweave_platform_api::CleanupOutcome::Pending);
    }

    #[test]
    fn emergency_takeover_recovers_failed_cleanup_only_after_inputs_clear() {
        check_takeover_after_native_release(deskweave_platform_api::CleanupOutcome::Failed);
    }

    fn check_takeover_after_native_release(
        release_outcome: deskweave_platform_api::CleanupOutcome,
    ) {
        use deskweave_platform_api::{CleanupOutcome, LeaseState, SegmentState};

        let (topology, capabilities) = macos_topology_and_caps();
        let desktop = Arc::new(ScriptedDesktop::new(capabilities, Ok(topology)));
        desktop.inner.set_cleanup_outcome(release_outcome);
        desktop.inner.register_grant(
            "takeover-grant",
            target_desc("target-a", "2099-01-01T00:00:00Z"),
        );
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&desktop) as Arc<dyn DesktopSession>);
        let owner = make_ctx("owner-session", "owner-workspace");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "takeover-grant"})),
                &owner,
                desktop.as_ref(),
            )
            .unwrap();
        let acquire =
            json_obj(json!({"runId": "run-takeover", "targets": ["target-a"], "waitMs": 0}));
        let lease = leases
            .handle_lease_acquire(&acquire, &owner, desktop.as_ref(), || false, 5000)
            .unwrap();
        let operation = json!({
            "id": "uncertain-down", "title": "保持按键", "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"}, "on": {}
        });
        let hash = compute_segment_payload_hash("target-a", &operation, None).unwrap();
        let (cleanup_entered, cleanup_gate) = desktop.hold_all_releases();
        desktop.push_submit_outcome(Ok(SubmissionOutcome::Uncertain));
        let sent = leases.handle_segment_submit(
            &json_obj(json!({
                "leaseId": lease.lease_id, "generation": lease.generation, "segmentId": "uncertain-down",
                "payloadHash": hash, "targetToken": "target-a", "operation": operation
            })), &owner, desktop.as_ref(), 5000,
        ).unwrap();
        assert_eq!(sent.state, SegmentState::Uncertain);
        let receipt = json_obj(json!({"segmentId": "uncertain-down", "payloadHash": hash}));
        leases.on_session_closed(&owner.session_id, desktop.as_ref());

        let observer = initial_ctx();
        let origin = emergency_origin(&observer);
        let stop = StopSignal::new().unwrap();
        let (mut client, server) = emergency_session(&observer, &desktop, &leases, &stop);
        let rpc = |client: &mut MemStream, id, method, params| {
            client_rpc(
                client,
                &emergency_request(&observer, id, method, params),
                &stop,
            )
            .unwrap()
        };
        let stopped = rpc(&mut client, "stop", "emergency.stop", json!({}));
        let generation = stopped["result"]["generation"].as_u64().unwrap();
        let purpose = "emergency.takeover.complete";
        let release_started = cleanup_entered.recv_timeout(Duration::from_secs(2));
        let early_registration =
            register_emergency_on_wire(&mut client, &stop, &origin, generation, purpose);
        {
            let (released, changed) = &*cleanup_gate;
            *released.lock().unwrap() = true;
            changed.notify_all();
        }
        release_started.unwrap();
        assert_eq!(early_registration["code"], "RESOURCE_DENIED");
        let until = Instant::now() + Duration::from_secs(2);
        let settled = loop {
            let status = rpc(&mut client, "settled", "emergency.status", json!({}));
            if status["result"]["requiresManualTakeover"] == true {
                break status["result"].clone();
            }
            assert!(
                Instant::now() < until,
                "native release worker did not settle"
            );
            thread::sleep(Duration::from_millis(5));
        };
        assert_eq!(settled["cleanup"], json!(release_outcome));
        let before = leases
            .handle_segment_status(&receipt, &owner, desktop.as_ref())
            .unwrap();
        assert_eq!(before.state, SegmentState::Uncertain);
        assert_eq!(before.cleanup, release_outcome);
        let registered =
            register_emergency_on_wire(&mut client, &stop, &origin, generation, purpose);
        assert_eq!(registered["kind"], "agent.confirmation.registered");
        let grant = registered["confirmationGrant"].as_str().unwrap();
        let params = |id| emergency_unlock_params(&origin, generation, purpose, grant, id);
        let wrong_generation =
            emergency_unlock_params(&origin, generation + 1, purpose, grant, "wrong-generation");
        assert_eq!(
            rpc(&mut client, "wrong-generation", purpose, wrong_generation)["error"]["code"],
            "RESOURCE_DENIED"
        );
        let wrong_purpose = emergency_unlock_params(
            &origin,
            generation,
            "emergency.rearm",
            grant,
            "wrong-purpose",
        );
        assert_eq!(
            rpc(&mut client, "wrong-purpose", purpose, wrong_purpose)["error"]["code"],
            "ACCESS_DENIED"
        );
        let send = |client: &mut MemStream, id, params| {
            write_frame(
                &mut DeadlineIo::new(client, Some(Instant::now() + Duration::from_secs(2)), &stop),
                &emergency_request(&observer, id, purpose, params),
            )
            .unwrap();
        };
        let receive = |client: &mut MemStream| -> Value {
            read_frame(&mut DeadlineIo::new(
                client,
                Some(Instant::now() + Duration::from_secs(2)),
                &stop,
            ))
            .unwrap()
            .unwrap()
        };
        desktop.inner.set_takeover_input_clear(false);
        let (entered, release) = desktop.hold_next_takeover_probe();
        send(&mut client, "still-held", params("still-held"));
        entered.recv_timeout(Duration::from_secs(2)).unwrap();
        release.send(()).unwrap();
        let denied = receive(&mut client);
        assert_eq!(denied["replyTo"], "still-held");
        assert_eq!(denied["error"]["code"], "RESOURCE_DENIED");
        assert_eq!(
            rpc(&mut client, "locked", "emergency.status", json!({}))["result"],
            json!({"state": "locked", "generation": generation, "cleanup": release_outcome, "requiresManualTakeover": true})
        );
        let unresolved = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": lease.lease_id})),
                &owner,
                desktop.as_ref(),
            )
            .unwrap();
        assert_eq!(unresolved.state, LeaseState::Uncertain);
        assert_eq!(unresolved.cleanup, release_outcome);

        desktop.inner.set_takeover_input_clear(true);
        let (entered, release) = desktop.hold_next_takeover_probe();
        send(&mut client, "stale-probe", params("stale-probe"));
        entered.recv_timeout(Duration::from_secs(2)).unwrap();
        let stopped = rpc(&mut client, "stop-again", "emergency.stop", json!({}));
        assert_eq!(stopped["result"]["generation"], generation + 1);
        release.send(()).unwrap();
        let stale = receive(&mut client);
        assert_eq!(stale["replyTo"], "stale-probe");
        assert_eq!(stale["error"]["code"], "RESOURCE_DENIED");

        let generation = generation + 1;
        let registered =
            register_emergency_on_wire(&mut client, &stop, &origin, generation, purpose);
        let grant = registered["confirmationGrant"].as_str().unwrap();
        let params = |id| emergency_unlock_params(&origin, generation, purpose, grant, id);
        let (entered, release) = desktop.hold_next_takeover_probe();
        send(&mut client, "first-probe", params("first-probe"));
        entered.recv_timeout(Duration::from_secs(2)).unwrap();
        let recovered = rpc(
            &mut client,
            "concurrent-probe",
            purpose,
            params("concurrent-probe"),
        );
        release.send(()).unwrap();
        assert_eq!(
            recovered["result"],
            json!({"state": "armed", "generation": generation + 1})
        );
        let duplicate = receive(&mut client);
        assert_eq!(duplicate["replyTo"], "first-probe");
        assert_eq!(duplicate["error"]["code"], "RESOURCE_DENIED");
        assert_eq!(
            rpc(&mut client, "replay", purpose, params("replay"))["error"]["code"],
            "RESOURCE_DENIED"
        );

        let reconnected = make_ctx("owner-reconnected", &owner.workspace_id);
        let historical = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": lease.lease_id})),
                &reconnected,
                desktop.as_ref(),
            )
            .unwrap();
        assert_eq!(historical.state, LeaseState::Released);
        assert_eq!(
            historical.reason.as_deref(),
            Some("MANUAL_TAKEOVER_CONFIRMED")
        );
        assert_eq!(historical.cleanup, CleanupOutcome::Succeeded);
        let after = leases
            .handle_segment_status(&receipt, &reconnected, desktop.as_ref())
            .unwrap();
        assert_eq!(after, before);
        let next = leases
            .handle_lease_acquire(&acquire, &reconnected, desktop.as_ref(), || false, 5000)
            .unwrap();
        assert_ne!(next.lease_id, lease.lease_id);
        drop(client);
        server.join().unwrap().unwrap();
    }

    #[test]
    fn ipc_emergency_stop_releases_interrupted_input_before_local_rearm() {
        use deskweave_platform_api::{HeldInput, NativeInputAction, compute_segment_payload_hash};

        let (topology, capabilities) = macos_topology_and_caps();
        let desktop = Arc::new(ScriptedDesktop::new(capabilities, Ok(topology)));
        desktop.inner.register_grant(
            "grant-emergency",
            target_desc("target-a", "2099-01-01T00:00:00Z"),
        );
        let (server_stream, mut client) = MemStream::pair();
        let stop = StopSignal::new().unwrap();
        let ctx = initial_ctx();
        let server = {
            let desktop = Arc::clone(&desktop) as Arc<dyn DesktopSession>;
            let ctx = ctx.clone();
            let stop = stop.clone();
            thread::spawn(move || {
                serve_session(server_stream, &ctx, desktop, FRAME_READ_TIMEOUT, &stop)
            })
        };
        let request = |id: &str, method: &str, params: Value| {
            json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": id,
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": method,
                "deadlineMs": 5000,
                "params": params
            })
        };
        let rpc = |client: &mut MemStream, id, method, params| {
            client_rpc(client, &request(id, method, params), &stop).unwrap()
        };
        let invalid = rpc(
            &mut client,
            "invalid",
            "emergency.stop",
            json!({"target": "one"}),
        );
        assert_eq!(invalid["error"]["code"], "INVALID_ARGUMENT");
        let bound = rpc(
            &mut client,
            "bind",
            "target.bind",
            json!({"selectionGrant": "grant-emergency"}),
        );
        assert_eq!(bound["ok"], true);
        let acquire = json!({"runId": "run-emergency", "targets": ["target-a"], "waitMs": 0});
        let acquired = rpc(&mut client, "acquire", "lease.acquire", acquire.clone());
        assert_eq!(acquired["ok"], true);
        let lease_id = acquired["result"]["leaseId"].as_str().unwrap();
        let lease_generation = acquired["result"]["generation"].as_u64().unwrap();
        let segment = |id, operation: Value| {
            let hash = compute_segment_payload_hash("target-a", &operation, None).unwrap();
            json!({
                "leaseId": lease_id,
                "generation": lease_generation,
                "segmentId": id,
                "payloadHash": hash,
                "targetToken": "target-a",
                "operation": operation
            })
        };
        let hold = rpc(
            &mut client,
            "hold",
            "segment.submit",
            segment(
                "hold",
                json!({
                    "id": "hold", "title": "保持按键", "action": "keyboard.down",
                    "params": {"target": "main", "key": "ShiftLeft"}, "on": {}
                }),
            ),
        );
        assert_eq!(hold["result"]["state"], "sent");
        let text = segment(
            "typing",
            json!({
                "id": "typing", "title": "输入文字", "action": "keyboard.text",
                "params": {"target": "main", "text": "abc", "intervalMs": 0}, "on": {}
            }),
        );
        let (entered, finish_event) = desktop.gate_submit_on(2);
        let mut io = DeadlineIo::new(
            &mut client,
            Some(Instant::now() + Duration::from_secs(2)),
            &stop,
        );
        write_frame(&mut io, &request("typing", "segment.submit", text.clone())).unwrap();
        entered.recv_timeout(Duration::from_secs(2)).unwrap();

        let stopped = rpc(&mut client, "stop", "emergency.stop", json!({}));
        let generation = stopped["result"]["generation"].as_u64().unwrap();
        assert_eq!(
            stopped["result"],
            json!({"state": "locked", "generation": generation, "cleanup": "pending"})
        );
        let origin = emergency_origin(&ctx);
        let registration =
            register_emergency_on_wire(&mut client, &stop, &origin, generation, "emergency.rearm");
        let grant = registration["confirmationGrant"].as_str().unwrap();
        let rearm = |id| emergency_unlock_params(&origin, generation, "emergency.rearm", grant, id);
        let early = rpc(
            &mut client,
            "early-rearm",
            "emergency.rearm",
            rearm("early-rearm"),
        );
        assert_eq!(early["error"]["code"], "RESOURCE_DENIED");
        finish_event.send(()).unwrap();
        let mut io = DeadlineIo::new(
            &mut client,
            Some(Instant::now() + Duration::from_secs(2)),
            &stop,
        );
        let interrupted: Value = read_frame(&mut io).unwrap().unwrap();
        assert_eq!(interrupted["replyTo"], "typing");
        assert_eq!(interrupted["result"]["state"], "uncertain");
        assert_eq!(interrupted["result"]["cleanup"], "pending");

        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            let status = rpc(
                &mut client,
                "lease-status",
                "lease.status",
                json!({"leaseId": lease_id}),
            );
            if status["result"]["state"] == "released" {
                assert_eq!(status["result"]["cleanup"], "succeeded");
                assert_eq!(status["result"]["reason"], "EMERGENCY_LOCKED");
                break;
            }
            assert!(Instant::now() < deadline, "emergency lease did not settle");
            thread::sleep(Duration::from_millis(5));
        }
        let receipt = rpc(
            &mut client,
            "receipt",
            "segment.status",
            json!({
                "segmentId": "typing", "payloadHash": text["payloadHash"]
            }),
        );
        assert_eq!(receipt["result"]["state"], "uncertain");
        assert_eq!(receipt["result"]["cleanup"], "succeeded");
        assert_eq!(
            desktop.inner.released_batches(),
            vec![vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]]
        );
        assert_eq!(
            desktop
                .inner
                .submitted_actions()
                .iter()
                .filter_map(|(_, action)| match action {
                    NativeInputAction::UnicodeText(text) => Some(text.as_str()),
                    _ => None,
                })
                .collect::<Vec<_>>(),
            ["a"]
        );

        let stopped_again = rpc(&mut client, "stop-again", "emergency.stop", json!({}));
        assert_eq!(stopped_again["result"]["cleanup"], "succeeded");
        let new_generation = stopped_again["result"]["generation"].as_u64().unwrap();
        assert!(new_generation > generation);
        let stale = rpc(&mut client, "stale", "emergency.rearm", rearm("stale"));
        assert_eq!(stale["error"]["code"], "RESOURCE_DENIED");
        let forged = rpc(
            &mut client,
            "forged",
            "emergency.rearm",
            emergency_unlock_params(
                &origin,
                new_generation,
                "emergency.rearm",
                &"0".repeat(32),
                "forged",
            ),
        );
        assert_eq!(forged["error"]["code"], "RESOURCE_DENIED");
        let registration = register_emergency_on_wire(
            &mut client,
            &stop,
            &origin,
            new_generation,
            "emergency.rearm",
        );
        let grant = registration["confirmationGrant"].as_str().unwrap();
        let unlocked = rpc(
            &mut client,
            "rearm",
            "emergency.rearm",
            emergency_unlock_params(&origin, new_generation, "emergency.rearm", grant, "rearm"),
        );
        assert_eq!(
            unlocked["result"],
            json!({"state": "armed", "generation": new_generation + 1})
        );
        let old = rpc(
            &mut client,
            "renew-old",
            "lease.renew",
            json!({
                "leaseId": lease_id, "generation": lease_generation
            }),
        );
        assert_eq!(old["error"]["code"], "LEASE_EXPIRED");
        let new = rpc(&mut client, "new", "lease.acquire", acquire);
        assert_eq!(new["ok"], true);
        assert_ne!(new["result"]["leaseId"], lease_id);
        drop(client);
        server.join().unwrap().unwrap();
    }

    #[test]
    fn expired_emergency_rearm_keeps_the_lock_and_confirmation() {
        let (topology, capabilities) = macos_topology_and_caps();
        let desktop = ScriptedDesktop::new(capabilities, Ok(topology));
        let leases = LeaseCoordinator::new();
        let result =
            serde_json::to_value(leases.trigger_emergency_stop(&desktop).unwrap()).unwrap();
        let generation = result["generation"].as_u64().unwrap();
        let origin = emergency_origin(&initial_ctx());
        let (grant, _) = leases
            .register_emergency_confirmation(
                generation,
                origin.clone(),
                EmergencyAction::Rearm,
                &desktop,
            )
            .unwrap();
        let request = || EmergencyUnlock {
            action: EmergencyAction::Rearm,
            expected_generation: generation,
            grant: &grant,
            origin: origin.clone(),
        };

        let error = leases
            .handle_emergency_unlock(request(), &desktop, &|| false, Instant::now())
            .unwrap_err();
        assert_eq!(error.code, "DEADLINE_EXCEEDED");
        assert_eq!(
            desktop.emergency().state(),
            deskweave_platform_api::EmergencyState::Locked
        );
        assert_eq!(desktop.emergency().generation(), generation);

        let rearmed = leases
            .handle_emergency_unlock(
                request(),
                &desktop,
                &|| false,
                Instant::now() + Duration::from_secs(2),
            )
            .unwrap();
        assert_eq!(
            serde_json::to_value(rearmed).unwrap(),
            json!({"state": "armed", "generation": generation + 1})
        );
    }

    #[test]
    fn emergency_stop_cancels_lease_preparation_and_waiters_across_workspaces() {
        let (topology, capabilities) = macos_topology_and_caps();
        let desktop = Arc::new(ScriptedDesktop::new(capabilities, Ok(topology)));
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&desktop) as Arc<dyn DesktopSession>);
        let first = make_ctx("first-session", "first-workspace");
        let second = make_ctx("second-session", "second-workspace");
        for (ctx, key, target) in [
            (&first, "first-grant", "target-a"),
            (&second, "second-grant", "target-b"),
        ] {
            desktop
                .inner
                .register_grant(key, target_desc(target, "2099-01-01T00:00:00Z"));
            leases
                .handle_target_bind(
                    &json_obj(json!({"selectionGrant": key})),
                    ctx,
                    desktop.as_ref(),
                )
                .unwrap();
        }
        let (entered, gate) = desktop.hold_first_n_topologies_interruptible(1);
        let spawn_acquire = |ctx: SessionContext, target: &str, wait_ms| {
            let leases = Arc::clone(&leases);
            let desktop = Arc::clone(&desktop);
            let params =
                json_obj(json!({"runId": "run-emergency", "targets": [target], "waitMs": wait_ms}));
            let (finished, result) = mpsc::channel();
            let worker = thread::spawn(move || {
                let acquire =
                    leases.handle_lease_acquire(&params, &ctx, desktop.as_ref(), || false, 5000);
                let _ = finished.send(acquire);
            });
            (worker, result)
        };
        let (preparing, prepared_result) = spawn_acquire(first, "target-a", 0);
        entered.recv_timeout(Duration::from_secs(2)).unwrap();
        let (waiting, waiting_result) = spawn_acquire(second, "target-b", 5000);
        let deadline = Instant::now() + Duration::from_secs(2);
        while leases.wait_queue_len() == 0 && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(1));
        }
        let queued = leases.wait_queue_len();
        let stop = leases.trigger_emergency_stop(desktop.as_ref());
        let prepared_result = prepared_result.recv_timeout(Duration::from_secs(2));
        let waiting_result = waiting_result.recv_timeout(Duration::from_secs(2));
        let (lock, changed) = &*gate;
        *lock.lock().unwrap() = true;
        changed.notify_all();
        preparing.join().unwrap();
        waiting.join().unwrap();

        assert_eq!(queued, 1);
        let stopped = serde_json::to_value(stop.unwrap()).unwrap();
        assert_eq!(stopped["state"], "locked");
        assert_eq!(stopped["cleanup"], "notRequired");
        assert_eq!(
            prepared_result.unwrap().unwrap_err().code,
            "RESOURCE_DENIED"
        );
        assert_eq!(waiting_result.unwrap().unwrap_err().code, "RESOURCE_DENIED");
        assert_eq!(leases.wait_queue_len(), 0);
        assert!(desktop.inner.submitted_actions().is_empty());
    }

    #[test]
    fn lease_release_returns_pending_without_holding_state_lock_during_native_cleanup() {
        use deskweave_platform_api::{CleanupOutcome, LeaseState, compute_segment_payload_hash};

        let (topology, capabilities) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(capabilities, Ok(topology)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = initial_ctx();

        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acquired = leases
            .handle_lease_acquire(
                &json_obj(json!({
                    "runId": "run-release-cleanup",
                    "targets": ["target-a"],
                    "waitMs": 0
                })),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let hold_operation = json!({
            "id": "hold-shift",
            "title": "按住 Shift",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let payload_hash = compute_segment_payload_hash("target-a", &hold_operation, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acquired.lease_id,
                    "generation": acquired.generation,
                    "segmentId": "seg-release-cleanup",
                    "payloadHash": payload_hash,
                    "targetToken": "target-a",
                    "operation": hold_operation
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let (release_entered, release_gate) = scripted.hold_all_releases();
        let started = Instant::now();
        let release = leases
            .handle_lease_release_with_context(
                &json_obj(json!({
                    "leaseId": acquired.lease_id,
                    "generation": acquired.generation,
                    "reason": "cancelled"
                })),
                &ctx,
                scripted.as_ref(),
                Some(Instant::now() + Duration::from_secs(2)),
            )
            .unwrap();
        assert!(started.elapsed() < Duration::from_millis(250));
        assert_eq!(release.cleanup, CleanupOutcome::Pending);
        release_entered
            .recv_timeout(Duration::from_secs(2))
            .expect("native release did not enter the blocking test port");

        let (status_tx, status_rx) = mpsc::channel();
        let status_worker = {
            let leases = Arc::clone(&leases);
            let scripted = Arc::clone(&scripted);
            let ctx = ctx.clone();
            let lease_id = acquired.lease_id.clone();
            thread::spawn(move || {
                let status = leases.handle_lease_status(
                    &json_obj(json!({"leaseId": lease_id})),
                    &ctx,
                    scripted.as_ref(),
                );
                status_tx.send(status).unwrap();
            })
        };
        let pending_result = status_rx.recv_timeout(Duration::from_millis(250));

        {
            let (lock, cv) = &*release_gate;
            *lock.lock().unwrap() = true;
            cv.notify_all();
        }
        status_worker.join().unwrap();
        let pending = pending_result
            .expect("lease.status blocked behind native release cleanup")
            .unwrap();
        assert_eq!(pending.state, LeaseState::Uncertain);
        assert_eq!(pending.cleanup, CleanupOutcome::Pending);

        let until = Instant::now() + Duration::from_secs(2);
        loop {
            let status = leases
                .handle_lease_status(
                    &json_obj(json!({"leaseId": acquired.lease_id})),
                    &ctx,
                    scripted.as_ref(),
                )
                .unwrap();
            if status.state == LeaseState::Released {
                assert_eq!(status.cleanup, CleanupOutcome::Succeeded);
                break;
            }
            assert!(
                Instant::now() < until,
                "lease cleanup completion was not reflected in status"
            );
            thread::sleep(Duration::from_millis(5));
        }
    }

    fn macos_topology_and_caps() -> (DisplayTopology, CapabilitySnapshot) {
        let topo_path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../examples/platform/macos-topology.json");
        let topology: DisplayTopology =
            serde_json::from_slice(&fs::read(topo_path).unwrap()).unwrap();
        let caps = CapabilitySnapshot {
            os: PlatformOs::Macos,
            arch: PlatformArch::Arm64,
            backend: BackendKind::MacosQuartz,
            backend_version: "0.1.0".to_owned(),
            generation: 1,
            topology_version: Some(topology.version()),
            topology_coverage: TopologyCoverage::All,
            trajectory_versions: vec![TrajectoryVersion::V1_0, TrajectoryVersion::V1_1],
            features: FeatureSet::all(FeatureStatus::available()),
        };
        (topology, caps)
    }

    fn json_obj(val: Value) -> Map<String, Value> {
        match val {
            Value::Object(map) => map,
            _ => panic!("expected json object"),
        }
    }

    fn make_ctx(session_id: &str, workspace_id: &str) -> SessionContext {
        SessionContext {
            agent_epoch: "a".repeat(64),
            session_id: session_id.to_owned(),
            workspace_id: workspace_id.to_owned(),
        }
    }

    fn wait_for_release_count(mut read_count: impl FnMut() -> usize, expected: usize) {
        let deadline = Instant::now() + Duration::from_secs(2);
        while read_count() < expected {
            assert!(
                Instant::now() < deadline,
                "native input cleanup did not produce {expected} release batches"
            );
            thread::sleep(Duration::from_millis(5));
        }
    }

    fn wait_for_lease_cleanup(
        leases: &LeaseCoordinator,
        desktop: &dyn DesktopSession,
        ctx: &SessionContext,
        lease_id: &str,
    ) -> Result<deskweave_platform_api::LeaseSnapshot, PlatformError> {
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            let snapshot = leases.handle_lease_status(
                &json_obj(json!({"leaseId": lease_id})),
                ctx,
                desktop,
            )?;
            if snapshot.cleanup != deskweave_platform_api::CleanupOutcome::Pending {
                return Ok(snapshot);
            }
            leases.dispatch_pending_cleanup_for_test();
            assert!(
                Instant::now() < deadline,
                "lease cleanup did not settle for {lease_id}; active workers={}, queued jobs={}",
                leases.active_cleanup_workers(),
                leases.pending_cleanup_jobs()
            );
            thread::sleep(Duration::from_millis(5));
        }
    }

    fn target_desc(token: &str, expires_at: &str) -> deskweave_platform_api::TargetDescriptor {
        deskweave_platform_api::TargetDescriptor {
            token: deskweave_platform_api::TargetToken(token.to_owned()),
            display_name: format!("Target {token}"),
            kind: deskweave_platform_api::TargetKind::Window,
            target_version: "1".to_owned(),
            expires_at: expires_at.to_owned(),
        }
    }

    #[test]
    fn lease_resume_security_drift_and_mid_restore_failure_recovery() {
        use deskweave_platform_api::{
            CleanupOutcome, HeldInput, LeaseState, compute_segment_payload_hash,
        };

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo.clone())));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = LeaseCoordinator::new();
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-1", "ws-1");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-1", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let hold_shift = json!({
            "id": "hold-shift",
            "title": "按住 Shift",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h1 = compute_segment_payload_hash("target-a", &hold_shift, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-1",
                    "payloadHash": h1,
                    "targetToken": "target-a",
                    "operation": hold_shift
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let paused = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let pause_snap = paused.pause_snapshot.as_ref().unwrap();
        let plan_hash = "b".repeat(64);

        // 1. Reject forged/unregistered grant and mismatched plan hash.
        let forged_err = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": pause_snap.pause_id,
                    "resumeAttemptId": "att-forged",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": "unregistered"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(forged_err.code, "RESOURCE_DENIED");

        leases
            .register_confirmation(
                "grant-valid-1",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: ctx.workspace_id.clone(),
                    lease_id: acq.lease_id.clone(),
                    pause_id: pause_snap.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq.generation,
                    checkpoint_hash: pause_snap.checkpoint_hash.clone(),
                    resume_plan_hash: plan_hash.clone(),
                    restore_target_token: Some("target-a".to_owned()),
                    pointer_to_restore: None,
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();

        let wrong_plan_err = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": pause_snap.pause_id,
                    "resumeAttemptId": "att-bad-plan",
                    "resumePlanHash": "c".repeat(64),
                    "confirmationGrant": "grant-valid-1"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(wrong_plan_err.code, "RESOURCE_DENIED");

        // 2. Reject topology version drift (keep Paused).
        let mut drifted_topo = base_topo.clone();
        match &mut drifted_topo {
            DisplayTopology::Physical(t) => t.version += 1,
            DisplayTopology::DisplayLocal(t) => t.version += 1,
        }
        scripted.inner.set_topology(Ok(drifted_topo));
        let topo_drift_err = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": pause_snap.pause_id,
                    "resumeAttemptId": "att-topo-drift",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": "grant-valid-1"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(topo_drift_err.code, "TARGET_LOST");
        scripted.inner.set_topology(Ok(base_topo));

        // 3. Reject target version drift (keep Paused).
        scripted.inner.set_target_version("target-a", "2");
        let target_drift_err = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": pause_snap.pause_id,
                    "resumeAttemptId": "att-target-drift",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": "grant-valid-1"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(target_drift_err.code, "TARGET_LOST");
        scripted.inner.set_target_version("target-a", "1");

        // 4. Valid resume succeeds and consumes grant-valid-1.
        let resumed = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": pause_snap.pause_id,
                    "resumeAttemptId": "att-valid-1",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": "grant-valid-1"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(resumed.state, LeaseState::Active);

        // Hold a second key so held_inputs preserves press order [ShiftLeft, ControlLeft], pause, verify consumed grant cannot be reused.
        let hold_ctrl = json!({
            "id": "hold-ctrl",
            "title": "按住 Control",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ControlLeft"},
            "on": {}
        });
        let h2 = compute_segment_payload_hash("target-a", &hold_ctrl, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-2",
                    "payloadHash": h2,
                    "targetToken": "target-a",
                    "operation": hold_ctrl
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let paused_2 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let pause_snap_2 = paused_2.pause_snapshot.as_ref().unwrap();
        let reuse_err = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": pause_snap_2.pause_id,
                    "resumeAttemptId": "att-reuse",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": "grant-valid-1"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(reuse_err.code, "RESOURCE_DENIED");

        // 5. Mid-restore failure consumes grant-valid-2, records idempotent Uncertain receipt, and rolls back restored + ambiguous keys.
        leases
            .register_confirmation(
                "grant-valid-2",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: ctx.workspace_id.clone(),
                    lease_id: acq.lease_id.clone(),
                    pause_id: pause_snap_2.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq.generation,
                    checkpoint_hash: pause_snap_2.checkpoint_hash.clone(),
                    resume_plan_hash: plan_hash.clone(),
                    restore_target_token: Some("target-a".to_owned()),
                    pointer_to_restore: Some(pause_snap_2.pointer.clone()),
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();
        scripted.push_submit_outcome(Ok(SubmissionOutcome::Submitted));
        scripted.push_submit_outcome(Ok(SubmissionOutcome::Submitted));
        scripted.push_submit_outcome(Err(PlatformError::new(
            "INPUT_INJECTION_FAILED",
            "second key failed",
        )));
        scripted.inner.set_cleanup_outcome(CleanupOutcome::Failed);

        let mid_fail_snap = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": pause_snap_2.pause_id,
                    "resumeAttemptId": "att-mid-fail",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": "grant-valid-2"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(mid_fail_snap.state, LeaseState::Uncertain);
        assert_eq!(mid_fail_snap.cleanup, CleanupOutcome::Pending);
        let settled_mid_fail =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq.lease_id).unwrap();
        assert_eq!(settled_mid_fail.cleanup, CleanupOutcome::Failed);
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![
                HeldInput::Key {
                    key: "ShiftLeft".to_owned()
                },
                HeldInput::Key {
                    key: "ControlLeft".to_owned()
                }
            ]
        );

        let mid_fail_replay = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": pause_snap_2.pause_id,
                    "resumeAttemptId": "att-mid-fail",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": "grant-valid-2"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(mid_fail_replay, mid_fail_snap);
    }

    #[test]
    fn cleanup_pending_keeps_pausing_and_uncertain_desktop_lock() {
        use deskweave_platform_api::{CleanupOutcome, LeaseState, compute_segment_payload_hash};

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        scripted
            .inner
            .register_grant("grant-b", target_desc("target-b", "2099-01-01T00:00:00Z"));

        let leases = LeaseCoordinator::new();
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx_a = make_ctx("sess-a", "ws-a");
        let ctx_b = make_ctx("sess-b", "ws-b");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_a,
                scripted.as_ref(),
            )
            .unwrap();
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-b"})),
                &ctx_b,
                scripted.as_ref(),
            )
            .unwrap();

        let acq_a = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-a", "targets": ["target-a"], "waitMs": 0})),
                &ctx_a,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let hold_op = json!({
            "id": "hold",
            "title": "按住键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let hold_hash = compute_segment_payload_hash("target-a", &hold_op, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "segmentId": "seg-hold",
                    "payloadHash": hold_hash,
                    "targetToken": "target-a",
                    "operation": hold_op
                })),
                &ctx_a,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        scripted.inner.set_cleanup_outcome(CleanupOutcome::Pending);
        let pause_pending = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq_a.lease_id, "generation": acq_a.generation})),
                &ctx_a,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(pause_pending.state, LeaseState::Pausing);
        assert_eq!(pause_pending.cleanup, CleanupOutcome::Pending);
        assert!(pause_pending.pause_snapshot.is_none());

        let rel_pending = leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "reason": "cancelled"
                })),
                &ctx_a,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(rel_pending.cleanup, CleanupOutcome::Pending);

        let acq_b_err = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-b", "targets": ["target-b"], "waitMs": 0})),
                &ctx_b,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap_err();
        assert_eq!(acq_b_err.code, "EFFECT_UNCERTAIN");
    }

    #[test]
    fn mid_segment_concurrent_pause_produces_real_cursor_and_idempotent_receipt() {
        use deskweave_platform_api::{
            CleanupOutcome, HeldInput, LeaseState, SegmentState, compute_segment_payload_hash,
        };

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-a", "ws-a");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-a", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let op_chord = json!({
            "id": "chord",
            "title": "延迟组合键",
            "action": "keyboard.chord",
            "params": {
                "target": "main",
                "keys": ["ControlLeft", "KeyS"],
                "pressDurationMs": 450
            },
            "on": {}
        });
        let seg_hash = compute_segment_payload_hash("target-a", &op_chord, None).unwrap();
        let seg_params = json_obj(json!({
            "leaseId": acq.lease_id,
            "generation": acq.generation,
            "segmentId": "seg-mid-pause",
            "payloadHash": seg_hash,
            "targetToken": "target-a",
            "operation": op_chord
        }));

        let (tx, rx) = mpsc::channel();
        scripted.notify_submit_after(2, tx);

        let worker_leases = Arc::clone(&leases);
        let worker_desktop = Arc::clone(&scripted);
        let worker_ctx = ctx.clone();
        let worker_params = seg_params.clone();
        let handle = thread::spawn(move || {
            worker_leases.handle_segment_submit(
                &worker_params,
                &worker_ctx,
                worker_desktop.as_ref(),
                5000,
            )
        });

        assert_eq!(rx.recv_timeout(Duration::from_secs(2)).unwrap(), 2);

        let pause_snap_wrap = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(pause_snap_wrap.state, LeaseState::Paused);
        assert_eq!(pause_snap_wrap.cleanup, CleanupOutcome::Succeeded);

        let snap = pause_snap_wrap.pause_snapshot.as_ref().unwrap();
        let cursor = snap
            .cursor
            .as_ref()
            .expect("mid-segment pause must set cursor");
        assert_eq!(cursor.segment_id, "seg-mid-pause");
        assert_eq!(cursor.event_count, 4);
        assert_eq!(cursor.next_event_index, 2);
        assert!(cursor.remaining_delay_us > 0);
        assert_eq!(
            snap.held_inputs,
            vec![
                HeldInput::Key {
                    key: "ControlLeft".to_owned()
                },
                HeldInput::Key {
                    key: "KeyS".to_owned()
                }
            ]
        );
        assert_eq!(snap.input_target_token.as_deref(), Some("target-a"));

        let seg_res = handle.join().unwrap().unwrap();
        assert_eq!(seg_res.state, SegmentState::Paused);
        assert_eq!(seg_res.pause_id.as_deref(), Some(snap.pause_id.as_str()));

        // Idempotent replay of paused segment succeeds even while lease is Paused.
        let seg_replay = leases
            .handle_segment_submit(&seg_params, &ctx, scripted.as_ref(), 5000)
            .unwrap();
        assert_eq!(seg_replay, seg_res);

        let status_res = leases
            .handle_segment_status(
                &json_obj(json!({
                    "segmentId": "seg-mid-pause",
                    "payloadHash": seg_hash
                })),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(status_res, seg_res);
    }

    #[test]
    fn segment_submit_edge_cases_bindings_and_non_poisoning_errors() {
        use deskweave_platform_api::{
            LeaseState, SegmentState, TargetStatus, compute_segment_payload_hash,
        };

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = LeaseCoordinator::new();
        let ctx = make_ctx("sess-a", "ws-a");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq_1 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-1", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        // 1. Empty keyboard.text leaves inputTargetToken = null on subsequent lease.pause.
        let empty_text = json!({
            "id": "empty-text",
            "title": "空文本",
            "action": "keyboard.text",
            "params": {"target": "main", "text": "", "intervalMs": 0},
            "on": {}
        });
        let h_empty = compute_segment_payload_hash("target-a", &empty_text, None).unwrap();
        let res_empty = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_1.lease_id,
                    "generation": acq_1.generation,
                    "segmentId": "seg-empty",
                    "payloadHash": h_empty,
                    "targetToken": "target-a",
                    "operation": empty_text
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(res_empty.state, SegmentState::Sent);
        let paused_empty = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq_1.lease_id, "generation": acq_1.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let pause_empty_snap = paused_empty.pause_snapshot.unwrap();
        assert_eq!(pause_empty_snap.input_target_token, None);

        leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq_1.lease_id,
                    "generation": acq_1.generation,
                    "pauseId": pause_empty_snap.pause_id,
                    "resumeAttemptId": "att-empty",
                    "resumePlanHash": "d".repeat(64)
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        // 2. Index-0 pre-dispatch errors do not poison lease.
        let key_tap = json!({
            "id": "tap-a",
            "title": "按键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "KeyA"},
            "on": {}
        });
        let h_tap = compute_segment_payload_hash("target-a", &key_tap, None).unwrap();
        #[cfg(not(feature = "test-authority"))]
        {
            scripted.push_submit_outcome(Err(PlatformError::capability_not_implemented("unimpl")));
            let err_unimpl = leases
                .handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": acq_1.lease_id,
                        "generation": acq_1.generation,
                        "segmentId": "seg-unimpl",
                        "payloadHash": h_tap,
                        "targetToken": "target-a",
                        "operation": key_tap
                    })),
                    &ctx,
                    scripted.as_ref(),
                    5000,
                )
                .unwrap_err();
            assert_eq!(err_unimpl.code, "CAPABILITY_NOT_IMPLEMENTED");
            assert_eq!(
                leases
                    .handle_lease_status(
                        &json_obj(json!({"leaseId": acq_1.lease_id})),
                        &ctx,
                        scripted.as_ref()
                    )
                    .unwrap()
                    .state,
                LeaseState::Active
            );
        }

        scripted.push_submit_outcome(Err(PlatformError::invalid_argument("pre-dispatch")));
        let err_pre = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_1.lease_id,
                    "generation": acq_1.generation,
                    "segmentId": "seg-pre-dispatch",
                    "payloadHash": h_tap,
                    "targetToken": "target-a",
                    "operation": key_tap
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(err_pre.code, "INVALID_ARGUMENT");
        assert_eq!(
            leases
                .handle_lease_status(
                    &json_obj(json!({"leaseId": acq_1.lease_id})),
                    &ctx,
                    scripted.as_ref()
                )
                .unwrap()
                .state,
            LeaseState::Active
        );

        // 3. Index-0 Rejected returns Rejected without poisoning lease and binds receipt to (leaseId, generation).
        scripted.push_submit_outcome(Ok(SubmissionOutcome::Rejected));
        let rej_res = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_1.lease_id,
                    "generation": acq_1.generation,
                    "segmentId": "seg-rejected",
                    "payloadHash": h_tap,
                    "targetToken": "target-a",
                    "operation": key_tap
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(rej_res.state, SegmentState::Rejected);
        assert_eq!(
            leases
                .handle_lease_status(
                    &json_obj(json!({"leaseId": acq_1.lease_id})),
                    &ctx,
                    scripted.as_ref()
                )
                .unwrap()
                .state,
            LeaseState::Active
        );

        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_1.lease_id,
                    "generation": acq_1.generation,
                    "reason": "finished"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let acq_2 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-2", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let conflict_err = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_2.lease_id,
                    "generation": acq_2.generation,
                    "segmentId": "seg-rejected",
                    "payloadHash": h_tap,
                    "targetToken": "target-a",
                    "operation": key_tap
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(conflict_err.code, "REQUEST_CONFLICT");

        let lookup =
            |params| leases.handle_segment_status(&json_obj(params), &ctx, scripted.as_ref());
        let original = json!({
            "segmentId": "seg-rejected",
            "payloadHash": h_tap,
            "leaseId": acq_1.lease_id,
            "generation": acq_1.generation
        });
        assert_eq!(lookup(original.clone()).unwrap(), rej_res);
        for key in ["generation", "leaseId"] {
            let mut incomplete = original.clone();
            incomplete.as_object_mut().unwrap().remove(key);
            assert_eq!(lookup(incomplete).unwrap_err().code, "INVALID_ARGUMENT");
        }
        for (key, value) in [
            ("leaseId", json!(acq_2.lease_id)),
            ("generation", json!(acq_1.generation + 1)),
            ("payloadHash", json!("0".repeat(64))),
        ] {
            let mut other = original.clone();
            other[key] = value;
            assert_eq!(lookup(other).unwrap_err().code, "REQUEST_CONFLICT");
        }
        assert_eq!(
            lookup(json!({"segmentId": "seg-rejected", "payloadHash": h_tap})).unwrap(),
            rej_res
        );

        // 4. Mid-segment target loss after index 0 returns Uncertain consistently on first call and replay.
        let chord = json!({
            "id": "chord-loss",
            "title": "失焦测试",
            "action": "keyboard.chord",
            "params": {"target": "main", "keys": ["ControlLeft", "KeyS"], "pressDurationMs": 0},
            "on": {}
        });
        let h_chord = compute_segment_payload_hash("target-a", &chord, None).unwrap();
        scripted.push_verify_outcome(Ok(TargetStatus::Active));
        scripted.push_verify_outcome(Ok(TargetStatus::Active));
        scripted.push_verify_outcome(Ok(TargetStatus::Lost));

        let mid_loss_params = json_obj(json!({
            "leaseId": acq_2.lease_id,
            "generation": acq_2.generation,
            "segmentId": "seg-mid-loss",
            "payloadHash": h_chord,
            "targetToken": "target-a",
            "operation": chord
        }));
        let res_uncertain = leases
            .handle_segment_submit(&mid_loss_params, &ctx, scripted.as_ref(), 5000)
            .unwrap();
        assert_eq!(res_uncertain.state, SegmentState::Uncertain);

        let res_uncertain_replay = leases
            .handle_segment_submit(&mid_loss_params, &ctx, scripted.as_ref(), 5000)
            .unwrap();
        assert_eq!(res_uncertain_replay, res_uncertain);
    }

    #[test]
    fn target_expiry_and_cross_workspace_token_isolation() {
        use deskweave_platform_api::{compute_segment_payload_hash, format_utc_timestamp};
        use std::time::{SystemTime, UNIX_EPOCH};

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo)));
        let leases = LeaseCoordinator::new();
        let ctx_1 = make_ctx("sess-1", "ws-1");
        let ctx_2 = make_ctx("sess-2", "ws-2");

        // 1. target.bind rejects already-expired expiresAt.
        scripted.push_bind_override(Ok(target_desc("target-exp-past", "2020-01-01T00:00:00Z")));
        let err_past = leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-past"})),
                &ctx_1,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(err_past.code, "RESOURCE_DENIED");

        // 2. Cross-workspace overwrite of an already-bound TargetToken is rejected without stealing ownership.
        scripted.push_bind_override(Ok(target_desc("shared-tok", "2099-01-01T00:00:00Z")));
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-ws1"})),
                &ctx_1,
                scripted.as_ref(),
            )
            .unwrap();
        scripted.push_bind_override(Ok(target_desc("shared-tok", "2099-01-01T00:00:00Z")));
        let hijack_err = leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-ws2"})),
                &ctx_2,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(hijack_err.code, "RESOURCE_DENIED");

        // 3. Post-bind target expiry fails segment.submit and subsequent lease.acquire with TARGET_LOST.
        let now_secs = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs() as i64;
        let short_exp_secs = now_secs + 2;
        scripted.push_bind_override(Ok(target_desc(
            "target-short",
            &format_utc_timestamp(short_exp_secs),
        )));
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-short"})),
                &ctx_1,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-short", "targets": ["target-short"], "waitMs": 0})),
                &ctx_1,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        loop {
            let cur_secs = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_secs() as i64;
            if cur_secs >= short_exp_secs {
                break;
            }
            thread::sleep(Duration::from_millis(50));
        }

        let op_tap = json!({
            "id": "tap",
            "title": "击键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "KeyA"},
            "on": {}
        });
        let h_tap = compute_segment_payload_hash("target-short", &op_tap, None).unwrap();
        let err_seg_exp = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-after-exp",
                    "payloadHash": h_tap,
                    "targetToken": "target-short",
                    "operation": op_tap
                })),
                &ctx_1,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(err_seg_exp.code, "TARGET_LOST");

        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "reason": "cancelled"
                })),
                &ctx_1,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let err_acq_exp = leases
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-short-2", "targets": ["target-short"], "waitMs": 0}),
                ),
                &ctx_1,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap_err();
        assert_eq!(err_acq_exp.code, "TARGET_LOST");
    }

    #[test]
    fn lease_acquire_wait_queue_budgets_fifo_and_limit() {
        let (base_topo, caps) = macos_topology_and_caps();
        let desktop = Arc::new(FakeDesktopSession::new(caps, Ok(base_topo)));
        desktop.register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        desktop.register_grant("grant-b", target_desc("target-b", "2099-01-01T00:00:00Z"));
        desktop.register_grant("grant-c", target_desc("target-c", "2099-01-01T00:00:00Z"));

        let leases = Arc::new(LeaseCoordinator::new());
        let ctx_a = make_ctx("sess-a", "ws-a");
        let ctx_b = make_ctx("sess-b", "ws-b");
        let ctx_c = make_ctx("sess-c", "ws-c");
        for (grant, ctx) in [
            ("grant-a", &ctx_a),
            ("grant-b", &ctx_b),
            ("grant-c", &ctx_c),
        ] {
            leases
                .handle_target_bind(
                    &json_obj(json!({"selectionGrant": grant})),
                    ctx,
                    desktop.as_ref(),
                )
                .unwrap();
        }

        let acq_a = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-a", "targets": ["target-a"], "waitMs": 0})),
                &ctx_a,
                desktop.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        // 1. deadlineMs expiry returns DEADLINE_EXCEEDED before waitMs expires.
        let deadline_err = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-dl", "targets": ["target-b"], "waitMs": 5000})),
                &ctx_b,
                desktop.as_ref(),
                || false,
                25,
            )
            .unwrap_err();
        assert_eq!(deadline_err.code, "DEADLINE_EXCEEDED");

        // 2. waitMs expiry returns DESKTOP_BUSY before deadlineMs expires.
        let wait_err = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-wt", "targets": ["target-b"], "waitMs": 25})),
                &ctx_b,
                desktop.as_ref(),
                || false,
                5000,
            )
            .unwrap_err();
        assert_eq!(wait_err.code, "DESKTOP_BUSY");

        // 3. Multi-waiter strict FIFO [B, C].
        let leases_b = Arc::clone(&leases);
        let desk_b = Arc::clone(&desktop);
        let c_b = ctx_b.clone();
        let h_b = thread::spawn(move || {
            leases_b.handle_lease_acquire(
                &json_obj(json!({"runId": "run-b", "targets": ["target-b"], "waitMs": 5000})),
                &c_b,
                desk_b.as_ref(),
                || false,
                5000,
            )
        });
        while leases.wait_queue_len() < 1 {
            thread::sleep(Duration::from_millis(5));
        }

        let leases_c = Arc::clone(&leases);
        let desk_c = Arc::clone(&desktop);
        let c_c = ctx_c.clone();
        let h_c = thread::spawn(move || {
            leases_c.handle_lease_acquire(
                &json_obj(json!({"runId": "run-c", "targets": ["target-c"], "waitMs": 5000})),
                &c_c,
                desk_c.as_ref(),
                || false,
                5000,
            )
        });
        while leases.wait_queue_len() < 2 {
            thread::sleep(Duration::from_millis(5));
        }

        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "reason": "finished"
                })),
                &ctx_a,
                desktop.as_ref(),
                5000,
            )
            .unwrap();
        let acq_b = h_b.join().unwrap().unwrap();
        while leases.wait_queue_len() > 1 {
            thread::sleep(Duration::from_millis(5));
        }
        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_b.lease_id,
                    "generation": acq_b.generation,
                    "reason": "finished"
                })),
                &ctx_b,
                desktop.as_ref(),
                5000,
            )
            .unwrap();
        let acq_c = h_c.join().unwrap().unwrap();
        assert!(acq_b.generation < acq_c.generation);

        // 4. Exceeding MAX_WAIT_QUEUE (32) returns LIMIT_EXCEEDED.
        let (tx_done, rx_done) = mpsc::channel();
        let mut handles = Vec::with_capacity(32);
        for i in 0..32 {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&desktop);
            let ctx = ctx_b.clone();
            let done = tx_done.clone();
            handles.push(thread::spawn(move || {
                let res = l.handle_lease_acquire(
                    &json_obj(json!({
                        "runId": format!("run-q-{i}"),
                        "targets": ["target-b"],
                        "waitMs": 5000
                    })),
                    &ctx,
                    d.as_ref(),
                    || false,
                    5000,
                );
                let _ = done.send(res);
            }));
        }
        drop(tx_done);
        while leases.wait_queue_len() < 32 {
            thread::sleep(Duration::from_millis(5));
        }
        let full_err = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-q-33", "targets": ["target-b"], "waitMs": 5000})),
                &ctx_b,
                desktop.as_ref(),
                || false,
                5000,
            )
            .unwrap_err();
        assert_eq!(full_err.code, "LIMIT_EXCEEDED");

        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_c.lease_id,
                    "generation": acq_c.generation,
                    "reason": "finished"
                })),
                &ctx_c,
                desktop.as_ref(),
                5000,
            )
            .unwrap();
        for _ in 0..32 {
            let next = rx_done
                .recv_timeout(Duration::from_secs(2))
                .unwrap()
                .unwrap();
            leases
                .handle_lease_release(
                    &json_obj(json!({
                        "leaseId": next.lease_id,
                        "generation": next.generation,
                        "reason": "finished"
                    })),
                    &ctx_b,
                    desktop.as_ref(),
                    5000,
                )
                .unwrap();
        }
        for h in handles {
            h.join().unwrap();
        }
    }

    #[test]
    fn lease_release_rejects_uncertain_even_with_empty_held_inputs() {
        use deskweave_platform_api::{SegmentState, compute_segment_payload_hash};

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = LeaseCoordinator::new();
        let ctx_a = make_ctx("sess-a", "ws-a");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_a,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-a", "targets": ["target-a"], "waitMs": 0})),
                &ctx_a,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let move_op = json!({
            "id": "smooth-move",
            "title": "平滑移动",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "desktopPhysical", "x": 120, "y": 90},
                "durationMs": 20
            },
            "on": {}
        });
        let h_move = compute_segment_payload_hash("target-a", &move_op, None).unwrap();
        scripted.push_submit_outcome(Ok(SubmissionOutcome::Submitted));
        scripted.push_submit_outcome(Ok(SubmissionOutcome::Uncertain));
        let seg_res = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-uncertain-empty",
                    "payloadHash": h_move,
                    "targetToken": "target-a",
                    "operation": move_op
                })),
                &ctx_a,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(seg_res.state, SegmentState::Uncertain);

        let rel_err = leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "reason": "finished"
                })),
                &ctx_a,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(rel_err.code, "EFFECT_UNCERTAIN");
    }

    #[test]
    fn paused_lease_heartbeat_expiry_and_thirty_minute_retention_cap() {
        use deskweave_platform_api::LeaseState;

        let (base_topo, caps) = macos_topology_and_caps();
        let desktop = Arc::new(FakeDesktopSession::new(caps, Ok(base_topo)));
        desktop.register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = LeaseCoordinator::new();
        let ctx = make_ctx("sess-a", "ws-a");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                desktop.as_ref(),
            )
            .unwrap();

        // Part A: Paused lease without renew expires after 2s heartbeat TTL.
        let acq_1 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-1", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                desktop.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let p1 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq_1.lease_id, "generation": acq_1.generation})),
                &ctx,
                desktop.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(p1.state, LeaseState::Paused);

        desktop.fake_clock().advance_us(2_000_000);
        let exp_err = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_1.lease_id, "generation": acq_1.generation})),
                &ctx,
                desktop.as_ref(),
            )
            .unwrap_err();
        assert_eq!(exp_err.code, "LEASE_EXPIRED");
        let st_1 = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_1.lease_id})),
                &ctx,
                desktop.as_ref(),
            )
            .unwrap();
        assert_eq!(st_1.state, LeaseState::Released);
        assert_eq!(st_1.reason.as_deref(), Some("LEASE_EXPIRED"));

        // Part B: Paused lease expires after 30 minutes even under repeated lease.renew.
        let acq_2 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-2", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                desktop.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let p2 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq_2.lease_id, "generation": acq_2.generation})),
                &ctx,
                desktop.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(p2.state, LeaseState::Paused);

        let mut elapsed_us: u64 = 0;
        while elapsed_us + 1_500_000 < crate::lease::PAUSE_RETENTION_US {
            desktop.fake_clock().advance_us(1_500_000);
            elapsed_us += 1_500_000;
            let r = leases
                .handle_lease_renew(
                    &json_obj(json!({"leaseId": acq_2.lease_id, "generation": acq_2.generation})),
                    &ctx,
                    desktop.as_ref(),
                )
                .unwrap();
            let remaining_us = crate::lease::PAUSE_RETENTION_US - elapsed_us;
            let expected_ms = remaining_us.div_ceil(1_000).clamp(1, 2_000);
            assert_eq!(r.expires_in_ms, expected_ms);
        }

        desktop
            .fake_clock()
            .advance_us(crate::lease::PAUSE_RETENTION_US - elapsed_us);
        let cap_err = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_2.lease_id, "generation": acq_2.generation})),
                &ctx,
                desktop.as_ref(),
            )
            .unwrap_err();
        assert_eq!(cap_err.code, "LEASE_EXPIRED");
        let st_2 = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_2.lease_id})),
                &ctx,
                desktop.as_ref(),
            )
            .unwrap();
        assert_eq!(st_2.state, LeaseState::Released);
        assert_eq!(st_2.reason.as_deref(), Some("LEASE_EXPIRED"));
    }

    #[test]
    fn mid_segment_pause_resume_completes_remaining_events_and_release_invalidates_paused_receipt()
    {
        use deskweave_platform_api::{
            CleanupOutcome, LeaseState, NativeInputAction, SegmentState,
            compute_segment_payload_hash,
        };

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-a", "ws-a");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-a", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        // Part A: Mid-segment pause then resume must complete remaining KeyUp events & flip receipt to Sent.
        let chord_op = json!({
            "id": "chord-resume",
            "title": "续播组合键",
            "action": "keyboard.chord",
            "params": {
                "target": "main",
                "keys": ["ControlLeft", "KeyS"],
                "pressDurationMs": 220
            },
            "on": {}
        });
        let h1 = compute_segment_payload_hash("target-a", &chord_op, None).unwrap();
        let seg1_params = json_obj(json!({
            "leaseId": acq.lease_id,
            "generation": acq.generation,
            "segmentId": "seg-resume-1",
            "payloadHash": h1,
            "targetToken": "target-a",
            "operation": chord_op
        }));

        let (tx1, rx1) = mpsc::channel();
        scripted.notify_submit_after(2, tx1);
        let l_w = Arc::clone(&leases);
        let d_w = Arc::clone(&scripted);
        let c_w = ctx.clone();
        let p_w = seg1_params.clone();
        let h_seg =
            thread::spawn(move || l_w.handle_segment_submit(&p_w, &c_w, d_w.as_ref(), 5000));
        assert_eq!(rx1.recv_timeout(Duration::from_secs(2)).unwrap(), 2);

        let paused_1 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(paused_1.state, LeaseState::Paused);
        let seg1_paused = h_seg.join().unwrap().unwrap();
        assert_eq!(seg1_paused.state, SegmentState::Paused);
        let pause_snap = paused_1.pause_snapshot.as_ref().unwrap();
        assert_eq!(pause_snap.cursor.as_ref().unwrap().next_event_index, 2);

        let plan_hash = "b".repeat(64);
        leases
            .register_confirmation(
                "grant-resume-1",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: ctx.workspace_id.clone(),
                    lease_id: acq.lease_id.clone(),
                    pause_id: pause_snap.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq.generation,
                    checkpoint_hash: pause_snap.checkpoint_hash.clone(),
                    resume_plan_hash: plan_hash.clone(),
                    restore_target_token: Some("target-a".to_owned()),
                    pointer_to_restore: None,
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();

        let resumed = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": pause_snap.pause_id,
                    "resumeAttemptId": "att-resume-1",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": "grant-resume-1"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(resumed.state, LeaseState::Active);

        let actions: Vec<NativeInputAction> = scripted
            .inner
            .submitted_actions()
            .into_iter()
            .map(|(_, act)| act)
            .collect();
        assert_eq!(
            &actions[actions.len() - 2..],
            &[
                NativeInputAction::KeyUp("KeyS".to_owned()),
                NativeInputAction::KeyUp("ControlLeft".to_owned()),
            ]
        );

        let st_1 = leases
            .handle_segment_status(
                &json_obj(json!({"segmentId": "seg-resume-1", "payloadHash": h1})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_1.state, SegmentState::Sent);
        assert_eq!(st_1.cleanup, CleanupOutcome::NotRequired);
        assert_eq!(st_1.pause_id, None);

        // Verify held_inputs is now empty by pausing cleanly.
        let post_pause = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let p2_snap = post_pause.pause_snapshot.unwrap();
        assert!(p2_snap.held_inputs.is_empty());

        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "reason": "finished"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        // Part B: Releasing a paused mid-segment lease must invalidate Paused+pauseId receipt -> Uncertain.
        let acq_b = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-b", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let seg2_params = json_obj(json!({
            "leaseId": acq_b.lease_id,
            "generation": acq_b.generation,
            "segmentId": "seg-mid-release",
            "payloadHash": h1,
            "targetToken": "target-a",
            "operation": chord_op
        }));
        let (tx2, rx2) = mpsc::channel();
        scripted.notify_submit_after(2, tx2);
        let l_w2 = Arc::clone(&leases);
        let d_w2 = Arc::clone(&scripted);
        let c_w2 = ctx.clone();
        let p_w2 = seg2_params;
        let h_seg2 =
            thread::spawn(move || l_w2.handle_segment_submit(&p_w2, &c_w2, d_w2.as_ref(), 5000));
        assert_eq!(rx2.recv_timeout(Duration::from_secs(2)).unwrap(), 2);

        let paused_b = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq_b.lease_id, "generation": acq_b.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(paused_b.state, LeaseState::Paused);
        assert_eq!(h_seg2.join().unwrap().unwrap().state, SegmentState::Paused);

        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_b.lease_id,
                    "generation": acq_b.generation,
                    "reason": "cancelled"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let st_2 = leases
            .handle_segment_status(
                &json_obj(json!({"segmentId": "seg-mid-release", "payloadHash": h1})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_2.state, SegmentState::Uncertain);
        assert_eq!(st_2.cleanup, CleanupOutcome::Succeeded);
        assert_eq!(st_2.pause_id, None);

        // Part C: Silent expiry of a paused mid-segment lease must also invalidate stale Paused receipt.
        let acq_c = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-c", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let seg3_params = json_obj(json!({
            "leaseId": acq_c.lease_id,
            "generation": acq_c.generation,
            "segmentId": "seg-mid-expire",
            "payloadHash": h1,
            "targetToken": "target-a",
            "operation": chord_op
        }));
        let (tx3, rx3) = mpsc::channel();
        scripted.notify_submit_after(2, tx3);
        let l_w3 = Arc::clone(&leases);
        let d_w3 = Arc::clone(&scripted);
        let c_w3 = ctx.clone();
        let p_w3 = seg3_params;
        let h_seg3 =
            thread::spawn(move || l_w3.handle_segment_submit(&p_w3, &c_w3, d_w3.as_ref(), 5000));
        assert_eq!(rx3.recv_timeout(Duration::from_secs(2)).unwrap(), 2);

        let paused_c = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq_c.lease_id, "generation": acq_c.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(paused_c.state, LeaseState::Paused);
        assert_eq!(h_seg3.join().unwrap().unwrap().state, SegmentState::Paused);

        scripted.inner.fake_clock().advance_us(2_000_000);
        let st_3 = leases
            .handle_segment_status(
                &json_obj(json!({"segmentId": "seg-mid-expire", "payloadHash": h1})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_3.state, SegmentState::Uncertain);
        assert_eq!(st_3.pause_id, None);
    }

    #[test]
    fn mid_segment_pause_pending_cleanup_preserves_cursor_and_avoids_duplicate_finalize() {
        use deskweave_platform_api::{
            CleanupOutcome, LeaseState, SegmentState, compute_segment_payload_hash,
        };

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-a", "ws-a");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-a", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let chord_op = json!({
            "id": "chord-pending",
            "title": "待定清理测试",
            "action": "keyboard.chord",
            "params": {"target": "main", "keys": ["ControlLeft", "KeyS"], "pressDurationMs": 300},
            "on": {}
        });
        let seg_hash = compute_segment_payload_hash("target-a", &chord_op, None).unwrap();
        let seg_params = json_obj(json!({
            "leaseId": acq.lease_id,
            "generation": acq.generation,
            "segmentId": "seg-pending-pause",
            "payloadHash": seg_hash,
            "targetToken": "target-a",
            "operation": chord_op
        }));

        scripted.inner.set_cleanup_outcome(CleanupOutcome::Pending);
        let (tx, rx) = mpsc::channel();
        scripted.notify_submit_after(2, tx);

        let l_w = Arc::clone(&leases);
        let d_w = Arc::clone(&scripted);
        let c_w = ctx.clone();
        let h_seg =
            thread::spawn(move || l_w.handle_segment_submit(&seg_params, &c_w, d_w.as_ref(), 5000));
        assert_eq!(rx.recv_timeout(Duration::from_secs(2)).unwrap(), 2);

        let pause_1 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(pause_1.state, LeaseState::Pausing);
        assert_eq!(pause_1.cleanup, CleanupOutcome::Pending);
        assert!(pause_1.pause_snapshot.is_none());

        let seg_res = h_seg.join().unwrap().unwrap();
        assert_eq!(seg_res.state, SegmentState::Running);
        assert_eq!(seg_res.cleanup, CleanupOutcome::Pending);
        assert_eq!(seg_res.pause_id, None);
        assert_eq!(scripted.inner.released_batches().len(), 1);

        // Retry pause while Pausing(Pending): must return existing state without calling release_held again.
        let pause_2 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(pause_2, pause_1);
        assert_eq!(scripted.inner.released_batches().len(), 1);

        // Releasing Pausing(Pending) updates both lease and unfinished segment receipt to Uncertain(Pending).
        let rel = leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "reason": "cancelled"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(rel.cleanup, CleanupOutcome::Pending);

        let seg_status = leases
            .handle_segment_status(
                &json_obj(json!({"segmentId": "seg-pending-pause", "payloadHash": seg_hash})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(seg_status.state, SegmentState::Uncertain);
        assert_eq!(seg_status.cleanup, CleanupOutcome::Pending);
        assert_eq!(seg_status.pause_id, None);
    }

    #[test]
    fn pause_cleanup_keeps_controls_responsive_and_settles_segment_after_success_or_panic() {
        use deskweave_platform_api::{CleanupOutcome, HeldInput, LeaseState, SegmentState};

        for panics in [false, true] {
            let (topology, capabilities) = macos_topology_and_caps();
            let desktop = Arc::new(ScriptedDesktop::new(capabilities, Ok(topology)));
            desktop
                .inner
                .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
            let leases = Arc::new(LeaseCoordinator::new());
            leases.attach_desktop(Arc::clone(&desktop) as Arc<dyn DesktopSession>);
            let owner = make_ctx("owner", "workspace");
            let observer = make_ctx("observer", "workspace");
            leases
                .handle_target_bind(
                    &json_obj(json!({"selectionGrant": "grant-a"})),
                    &owner,
                    desktop.as_ref(),
                )
                .unwrap();
            let lease = leases
                .handle_lease_acquire(
                    &json_obj(json!({"runId": "run-pause", "targets": ["target-a"], "waitMs": 0})),
                    &owner,
                    desktop.as_ref(),
                    || false,
                    5000,
                )
                .unwrap();
            let lease_params =
                json_obj(json!({"leaseId": lease.lease_id, "generation": lease.generation}));
            let status_params = json_obj(json!({"leaseId": lease.lease_id}));
            let operation = json!({
                "id": "pause-chord",
                "title": "暂停组合键",
                "action": "keyboard.chord",
                "params": {"target": "main", "keys": ["ControlLeft", "KeyS"], "pressDurationMs": 300},
                "on": {}
            });
            let hash = compute_segment_payload_hash("target-a", &operation, None).unwrap();
            let segment_params = json_obj(json!({
                "leaseId": lease.lease_id, "generation": lease.generation,
                "segmentId": "seg-pause-chord", "targetToken": "target-a",
                "payloadHash": hash, "operation": operation
            }));
            let segment_status =
                json_obj(json!({"segmentId": "seg-pause-chord", "payloadHash": hash}));
            let (pressed, press_gate) = desktop.gate_submit_on(2);
            let segment = {
                let (leases, desktop, owner) =
                    (Arc::clone(&leases), Arc::clone(&desktop), owner.clone());
                thread::spawn(move || {
                    leases.handle_segment_submit(&segment_params, &owner, desktop.as_ref(), 5000)
                })
            };
            pressed.recv_timeout(Duration::from_secs(2)).unwrap();

            desktop.inner.set_release_panics(panics);
            let (release_entered, release_gate) = desktop.hold_all_releases();
            let pause = {
                let (leases, desktop, owner) =
                    (Arc::clone(&leases), Arc::clone(&desktop), owner.clone());
                let params = lease_params.clone();
                thread::spawn(move || {
                    leases.handle_lease_pause(&params, &owner, desktop.as_ref(), 5000)
                })
            };
            let until = Instant::now() + Duration::from_secs(2);
            while leases
                .handle_lease_status(&status_params, &observer, desktop.as_ref())
                .unwrap()
                .state
                != LeaseState::Pausing
            {
                assert!(
                    Instant::now() < until,
                    "pause did not reach the in-flight segment"
                );
                thread::sleep(Duration::from_millis(1));
            }
            press_gate.send(()).unwrap();
            release_entered
                .recv_timeout(Duration::from_secs(2))
                .unwrap();

            let (tx, rx) = mpsc::channel();
            let controls = {
                let (leases, desktop) = (Arc::clone(&leases), Arc::clone(&desktop));
                let (owner, observer) = (owner.clone(), observer.clone());
                let segment_status = segment_status.clone();
                thread::spawn(move || {
                    let release = json_obj(json!({
                        "leaseId": lease.lease_id, "generation": lease.generation, "reason": "cancelled"
                    }));
                    let rpc_deadline = Some(Instant::now() + Duration::from_millis(50));
                    let pending =
                        leases.handle_lease_status(&status_params, &observer, desktop.as_ref());
                    let running =
                        leases.handle_segment_status(&segment_status, &observer, desktop.as_ref());
                    let denied_renew =
                        leases.handle_lease_renew(&lease_params, &observer, desktop.as_ref());
                    let denied_release = leases.handle_lease_release_with_context(
                        &release,
                        &observer,
                        desktop.as_ref(),
                        rpc_deadline,
                    );
                    let renew = leases.handle_lease_renew(&lease_params, &owner, desktop.as_ref());
                    let release_timeout = leases.handle_lease_release_with_context(
                        &release,
                        &owner,
                        desktop.as_ref(),
                        Some(Instant::now() + Duration::from_millis(50)),
                    );
                    let _ = tx.send((
                        pending,
                        running,
                        denied_renew,
                        denied_release,
                        renew,
                        release_timeout,
                    ));
                })
            };
            let responses = rx.recv_timeout(Duration::from_secs(1));
            {
                let (lock, changed) = &*release_gate;
                *lock.lock().unwrap() = true;
                changed.notify_all();
            }
            controls.join().unwrap();
            let (pending, running, denied_renew, denied_release, renew, release_timeout) =
                responses.expect("native release blocked lease controls");
            let pending = pending.unwrap();
            assert_eq!(pending.state, LeaseState::Pausing);
            assert_eq!(pending.cleanup, CleanupOutcome::Pending);
            assert!(pending.pause_snapshot.is_none());
            let running = running.unwrap();
            assert_eq!(running.state, SegmentState::Running);
            assert_eq!(running.cleanup, CleanupOutcome::Pending);
            assert_eq!(denied_renew.unwrap_err().code, "ACCESS_DENIED");
            assert_eq!(denied_release.unwrap_err().code, "ACCESS_DENIED");
            assert_eq!(renew.unwrap().generation, pending.generation);
            assert_eq!(release_timeout.unwrap_err().code, "DEADLINE_EXCEEDED");

            let settled = pause.join().unwrap().unwrap();
            let segment = segment.join().unwrap().unwrap();
            assert_eq!(
                segment,
                leases
                    .handle_segment_status(&segment_status, &observer, desktop.as_ref())
                    .unwrap()
            );
            if panics {
                assert_eq!(settled.state, LeaseState::Uncertain);
                assert_eq!(settled.cleanup, CleanupOutcome::Failed);
                assert!(settled.pause_snapshot.is_none());
                assert_eq!(segment.state, SegmentState::Uncertain);
                assert_eq!(segment.cleanup, CleanupOutcome::Failed);
                assert!(segment.pause_id.is_none());
                assert!(desktop.inner.released_batches().is_empty());
            } else {
                assert_eq!(settled.state, LeaseState::Paused);
                assert_eq!(settled.cleanup, CleanupOutcome::Succeeded);
                let snapshot = settled.pause_snapshot.unwrap();
                assert_eq!(snapshot.cursor.as_ref().unwrap().next_event_index, 2);
                assert_eq!(segment.state, SegmentState::Paused);
                assert_eq!(segment.pause_id, Some(snapshot.pause_id));
                let held = vec![
                    HeldInput::Key {
                        key: "ControlLeft".to_owned(),
                    },
                    HeldInput::Key {
                        key: "KeyS".to_owned(),
                    },
                ];
                assert_eq!(snapshot.held_inputs, held);
                assert_eq!(desktop.inner.released_batches(), vec![held]);
            }
        }
    }

    #[test]
    fn lease_pause_timeout_racing_with_last_event_still_finalizes_pause_and_releases_keys() {
        use deskweave_platform_api::{
            CleanupOutcome, HeldInput, LeaseState, SegmentState, compute_segment_payload_hash,
        };

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-a", "ws-a");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-a", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let hold_op = json!({
            "id": "hold-shift-race",
            "title": "末事件竞争测试",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let hold_hash = compute_segment_payload_hash("target-a", &hold_op, None).unwrap();
        let (entered_rx, release_tx) = scripted.gate_submit_on(1);

        let l_w = Arc::clone(&leases);
        let d_w = Arc::clone(&scripted);
        let c_w = ctx.clone();
        let acq_id = acq.lease_id.clone();
        let acq_gen = acq.generation;
        let h_seg = thread::spawn(move || {
            l_w.handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_id,
                    "generation": acq_gen,
                    "segmentId": "seg-last-race",
                    "payloadHash": hold_hash,
                    "targetToken": "target-a",
                    "operation": hold_op
                })),
                &c_w,
                d_w.as_ref(),
                5000,
            )
        });
        entered_rx.recv_timeout(Duration::from_secs(2)).unwrap();

        let pause_timeout = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                20,
            )
            .unwrap();
        assert_eq!(pause_timeout.state, LeaseState::Pausing);

        release_tx.send(()).unwrap();
        assert_eq!(h_seg.join().unwrap().unwrap().state, SegmentState::Sent);

        let final_status = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(final_status.state, LeaseState::Paused);
        assert_eq!(final_status.cleanup, CleanupOutcome::Succeeded);
        let snap = final_status.pause_snapshot.unwrap();
        assert_eq!(
            snap.held_inputs,
            vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
    }

    #[test]
    fn concurrent_lease_release_and_disconnect_wait_for_in_flight_submit_without_key_leak() {
        use deskweave_platform_api::{
            CleanupOutcome, HeldInput, SegmentState, compute_segment_payload_hash,
        };

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        scripted
            .inner
            .register_grant("grant-b", target_desc("target-b", "2099-01-01T00:00:00Z"));

        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx_a = make_ctx("sess-a", "ws-a");
        let ctx_b = make_ctx("sess-b", "ws-b");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_a,
                scripted.as_ref(),
            )
            .unwrap();
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-b"})),
                &ctx_b,
                scripted.as_ref(),
            )
            .unwrap();

        // Part A: lease.release waits for blocked submit_event(ShiftLeft) and releases it before unlocking.
        let acq_1 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-rel-1", "targets": ["target-a"], "waitMs": 0})),
                &ctx_a,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let hold_shift = json!({
            "id": "hold-shift-rel",
            "title": "按住释放竞态",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_shift = compute_segment_payload_hash("target-a", &hold_shift, None).unwrap();
        let (entered_1, release_1) = scripted.gate_submit_on(1);

        let l_s1 = Arc::clone(&leases);
        let d_s1 = Arc::clone(&scripted);
        let c_s1 = ctx_a.clone();
        let acq1_id_s = acq_1.lease_id.clone();
        let acq1_gen_s = acq_1.generation;
        let seg_h1 = thread::spawn(move || {
            l_s1.handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq1_id_s,
                    "generation": acq1_gen_s,
                    "segmentId": "seg-rel-race",
                    "payloadHash": h_shift,
                    "targetToken": "target-a",
                    "operation": hold_shift
                })),
                &c_s1,
                d_s1.as_ref(),
                5000,
            )
        });
        entered_1.recv_timeout(Duration::from_secs(2)).unwrap();

        let l_r1 = Arc::clone(&leases);
        let d_r1 = Arc::clone(&scripted);
        let c_r1 = ctx_a.clone();
        let acq1_id = acq_1.lease_id.clone();
        let acq1_gen = acq_1.generation;
        let rel_h1 = thread::spawn(move || {
            l_r1.handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq1_id,
                    "generation": acq1_gen,
                    "reason": "cancelled"
                })),
                &c_r1,
                d_r1.as_ref(),
                5000,
            )
        });
        thread::sleep(Duration::from_millis(30));
        assert!(!rel_h1.is_finished());

        release_1.send(()).unwrap();
        assert_eq!(seg_h1.join().unwrap().unwrap().state, SegmentState::Sent);
        let rel_res = rel_h1.join().unwrap().unwrap();
        assert_eq!(rel_res.cleanup, CleanupOutcome::Pending);
        let settled_rel =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx_a, &acq_1.lease_id).unwrap();
        assert_eq!(
            settled_rel.state,
            deskweave_platform_api::LeaseState::Released
        );
        assert_eq!(settled_rel.cleanup, CleanupOutcome::Succeeded);
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );

        // Part B: on_session_closed waits for blocked Uncertain submit_event and keeps desktop locked.
        let acq_2 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-rel-2", "targets": ["target-a"], "waitMs": 0})),
                &ctx_a,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let hold_ctrl = json!({
            "id": "hold-ctrl-disc",
            "title": "断连不确定竞态",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ControlLeft"},
            "on": {}
        });
        let h_ctrl = compute_segment_payload_hash("target-a", &hold_ctrl, None).unwrap();
        scripted.push_submit_outcome(Ok(SubmissionOutcome::Uncertain));
        let (entered_2, release_2) = scripted.gate_submit_on(1);

        let l_s2 = Arc::clone(&leases);
        let d_s2 = Arc::clone(&scripted);
        let c_s2 = ctx_a.clone();
        let seg_h2 = thread::spawn(move || {
            l_s2.handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_2.lease_id,
                    "generation": acq_2.generation,
                    "segmentId": "seg-disc-uncertain",
                    "payloadHash": h_ctrl,
                    "targetToken": "target-a",
                    "operation": hold_ctrl
                })),
                &c_s2,
                d_s2.as_ref(),
                5000,
            )
        });
        entered_2.recv_timeout(Duration::from_secs(2)).unwrap();

        let l_d2 = Arc::clone(&leases);
        let d_d2 = Arc::clone(&scripted);
        let disc_h2 = thread::spawn(move || {
            l_d2.on_session_closed("sess-a", d_d2.as_ref());
        });
        thread::sleep(Duration::from_millis(30));
        assert!(!disc_h2.is_finished());

        release_2.send(()).unwrap();
        assert_eq!(
            seg_h2.join().unwrap().unwrap().state,
            SegmentState::Uncertain
        );
        disc_h2.join().unwrap();

        let acq_b_err = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-b-blocked", "targets": ["target-b"], "waitMs": 0})),
                &ctx_b,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap_err();
        assert_eq!(acq_b_err.code, "EFFECT_UNCERTAIN");
    }

    #[test]
    fn topology_and_target_version_errors_fail_closed_in_production_mode() {
        use deskweave_platform_api::LeaseState;

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo.clone())));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = LeaseCoordinator::new();
        let ctx = make_ctx("sess-a", "ws-a");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-a", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        scripted
            .inner
            .set_topology(Err(PlatformError::session_unavailable("locked")));
        let pause_topo_err = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(pause_topo_err.code, "SESSION_UNAVAILABLE");

        #[cfg(not(feature = "test-authority"))]
        {
            scripted
                .inner
                .set_topology(Err(PlatformError::capability_not_implemented("unimpl")));
            let pause_unimpl_err = leases
                .handle_lease_pause(
                    &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                    &ctx,
                    scripted.as_ref(),
                    5000,
                )
                .unwrap_err();
            assert_eq!(pause_unimpl_err.code, "CAPABILITY_NOT_IMPLEMENTED");
        }

        assert_eq!(
            leases
                .handle_lease_status(
                    &json_obj(json!({"leaseId": acq.lease_id})),
                    &ctx,
                    scripted.as_ref(),
                )
                .unwrap()
                .state,
            LeaseState::Active
        );

        scripted.inner.set_topology(Ok(base_topo.clone()));
        let paused = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(paused.state, LeaseState::Paused);
        let pause_id = paused.pause_snapshot.as_ref().unwrap().pause_id.clone();

        scripted
            .inner
            .set_topology(Err(PlatformError::session_unavailable("locked")));
        let resume_topo_err = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": pause_id,
                    "resumeAttemptId": "att-topo-err",
                    "resumePlanHash": "b".repeat(64)
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(resume_topo_err.code, "SESSION_UNAVAILABLE");

        scripted.inner.set_topology(Ok(base_topo));
        scripted.set_target_version_override(Some(Err(PlatformError::session_unavailable(
            "target-session-lost",
        ))));
        let resume_tv_err = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": pause_id,
                    "resumeAttemptId": "att-tv-err",
                    "resumePlanHash": "b".repeat(64)
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(resume_tv_err.code, "SESSION_UNAVAILABLE");

        assert_eq!(
            leases
                .handle_lease_status(
                    &json_obj(json!({"leaseId": acq.lease_id})),
                    &ctx,
                    scripted.as_ref(),
                )
                .unwrap()
                .state,
            LeaseState::Paused
        );
    }

    #[test]
    fn zero_delay_segment_enforces_deadline_and_expired_token_allows_cross_workspace_rebind() {
        use deskweave_platform_api::{
            NativeInputAction, SegmentState, compute_segment_payload_hash, format_utc_timestamp,
        };
        use std::time::{SystemTime, UNIX_EPOCH};

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo)));
        let leases = Arc::new(LeaseCoordinator::new());
        let ctx_1 = make_ctx("sess-1", "ws-1");
        let ctx_2 = make_ctx("sess-2", "ws-2");

        // Part A (P3-1): Expired unreferenced bound_targets entry owned by ws-1 allows ws-2 re-bind.
        let now_secs = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs() as i64;
        let short_exp_secs = now_secs + 1;
        scripted.push_bind_override(Ok(target_desc(
            "rebind-tok",
            &format_utc_timestamp(short_exp_secs),
        )));
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-rebind-1"})),
                &ctx_1,
                scripted.as_ref(),
            )
            .unwrap();
        loop {
            let cur_secs = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_secs() as i64;
            if cur_secs >= short_exp_secs {
                break;
            }
            thread::sleep(Duration::from_millis(50));
        }

        scripted.push_bind_override(Ok(target_desc("rebind-tok", "2099-01-01T00:00:00Z")));
        let rebound = leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-rebind-2"})),
                &ctx_2,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(rebound.target_token, "rebind-tok");

        // Part B (P2-2): In-flight segment.status returns Running; zero-delay loop checks deadlineMs.
        let acq = leases
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-zero-delay", "targets": ["rebind-tok"], "waitMs": 0}),
                ),
                &ctx_2,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let text_op = json!({
            "id": "zero-delay-text",
            "title": "零延迟文本",
            "action": "keyboard.text",
            "params": {"target": "main", "text": "abc", "intervalMs": 0},
            "on": {}
        });
        let h_text = compute_segment_payload_hash("rebind-tok", &text_op, None).unwrap();
        let (entered_2, release_2) = scripted.gate_submit_on(2);

        let l_w = Arc::clone(&leases);
        let d_w = Arc::clone(&scripted);
        let c_w = ctx_2.clone();
        let acq_id = acq.lease_id.clone();
        let acq_gen = acq.generation;
        let op_clone = text_op;
        let h_clone = h_text.clone();
        let h_seg = thread::spawn(move || {
            l_w.handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_id,
                    "generation": acq_gen,
                    "segmentId": "seg-zero-delay",
                    "payloadHash": h_clone,
                    "targetToken": "rebind-tok",
                    "operation": op_clone
                })),
                &c_w,
                d_w.as_ref(),
                25,
            )
        });

        entered_2.recv_timeout(Duration::from_secs(2)).unwrap();

        let running_status = leases
            .handle_segment_status(
                &json_obj(json!({"segmentId": "seg-zero-delay", "payloadHash": h_text})),
                &ctx_2,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(running_status.state, SegmentState::Running);

        // Same segmentId with different payloadHash while Running returns REQUEST_CONFLICT (not DESKTOP_BUSY).
        let other_op = json!({
            "id": "other",
            "title": "不同参数",
            "action": "keyboard.text",
            "params": {"target": "main", "text": "z", "intervalMs": 0},
            "on": {}
        });
        let h_other = compute_segment_payload_hash("rebind-tok", &other_op, None).unwrap();
        let conflict_err = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-zero-delay",
                    "payloadHash": h_other,
                    "targetToken": "rebind-tok",
                    "operation": other_op
                })),
                &ctx_2,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(conflict_err.code, "REQUEST_CONFLICT");

        thread::sleep(Duration::from_millis(40));
        release_2.send(()).unwrap();

        let finished = h_seg.join().unwrap().unwrap();
        assert_eq!(finished.state, SegmentState::Uncertain);
        let emitted: Vec<NativeInputAction> = scripted
            .inner
            .submitted_actions()
            .into_iter()
            .map(|(_, act)| act)
            .collect();
        assert!(!emitted.contains(&NativeInputAction::UnicodeText("c".to_owned())));
    }

    #[test]
    fn concurrent_pause_release_and_release_timeout_do_not_panic_or_corrupt_next_workspace_lease() {
        use deskweave_platform_api::{
            CleanupOutcome, HeldInput, LeaseState, NativeInputAction, SegmentState,
            compute_segment_payload_hash,
        };

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        scripted
            .inner
            .register_grant("grant-b", target_desc("target-b", "2099-01-01T00:00:00Z"));

        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx_a = make_ctx("sess-a", "ws-a");
        let ctx_b = make_ctx("sess-b", "ws-b");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_a,
                scripted.as_ref(),
            )
            .unwrap();
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-b"})),
                &ctx_b,
                scripted.as_ref(),
            )
            .unwrap();

        // Subcase A: lease.release timeout clears release_waiters cleanly and allows normal completion.
        let acq_a1 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-timeout", "targets": ["target-a"], "waitMs": 0})),
                &ctx_a,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let text_op = json!({
            "id": "rel-timeout-text",
            "title": "释放超时清理等待计数",
            "action": "keyboard.text",
            "params": {"target": "main", "text": "ab", "intervalMs": 0},
            "on": {}
        });
        let h_text = compute_segment_payload_hash("target-a", &text_op, None).unwrap();
        let (entered_a1, release_a1) = scripted.gate_submit_on(1);
        let seg_a1 = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx_a.clone();
            let lid = acq_a1.lease_id.clone();
            let lease_gen = acq_a1.generation;
            let op = text_op.clone();
            let h = h_text.clone();
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lease_gen,
                        "segmentId": "seg-rel-timeout",
                        "payloadHash": h,
                        "targetToken": "target-a",
                        "operation": op
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered_a1.recv().unwrap();
        let timeout_err = leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_a1.lease_id,
                    "generation": acq_a1.generation,
                    "reason": "cancelled"
                })),
                &ctx_a,
                scripted.as_ref(),
                20,
            )
            .unwrap_err();
        assert_eq!(timeout_err.code, "DEADLINE_EXCEEDED");
        release_a1.send(()).unwrap();
        assert_eq!(seg_a1.join().unwrap().unwrap().state, SegmentState::Sent);
        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_a1.lease_id,
                    "generation": acq_a1.generation,
                    "reason": "finished"
                })),
                &ctx_a,
                scripted.as_ref(),
                2000,
            )
            .unwrap();
        let _settled_a1 =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx_a, &acq_a1.lease_id).unwrap();

        // Subcase B: fresh_submit == false continuation aborted at dispatched_count == 0 records Rejected.
        scripted
            .inner
            .set_pause_pointer(deskweave_platform_api::PausePoint::Display(
                deskweave_platform_api::DisplayPoint {
                    display_id: "main".to_owned(),
                    x: 0.0,
                    y: 0.0,
                },
            ));
        let acq_a2 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-cont-abort", "targets": ["target-a"], "waitMs": 0})),
                &ctx_a,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let move_op = json!({
            "id": "slow-move-abort",
            "title": "恢复零派发释放中止",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "displayPixels", "displayId": "main", "x": 120.0, "y": 80.0},
                "durationMs": 200_000
            },
            "on": {}
        });
        let h_move = compute_segment_payload_hash("target-a", &move_op, None).unwrap();
        let seg_a2_pause = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx_a.clone();
            let lid = acq_a2.lease_id.clone();
            let lease_gen = acq_a2.generation;
            let op = move_op;
            let h = h_move.clone();
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lease_gen,
                        "segmentId": "seg-cont-abort",
                        "payloadHash": h,
                        "targetToken": "target-a",
                        "operation": op
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        let deadline_wait = std::time::Instant::now() + Duration::from_secs(2);
        loop {
            if let Ok(st) = leases.handle_segment_status(
                &json_obj(json!({"segmentId": "seg-cont-abort", "payloadHash": h_move})),
                &ctx_a,
                scripted.as_ref(),
            ) && st.state == SegmentState::Running
            {
                break;
            }
            assert!(std::time::Instant::now() < deadline_wait);
            thread::sleep(Duration::from_millis(1));
        }
        let paused_a2 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq_a2.lease_id, "generation": acq_a2.generation})),
                &ctx_a,
                scripted.as_ref(),
                2000,
            )
            .unwrap();
        assert_eq!(paused_a2.state, LeaseState::Paused);
        let pause_snap = paused_a2.pause_snapshot.unwrap();
        assert_eq!(pause_snap.cursor.as_ref().unwrap().next_event_index, 0);
        let pause_seg_res = seg_a2_pause.join().unwrap().unwrap();
        assert_eq!(pause_seg_res.state, SegmentState::Paused);

        let plan_hash_b = "d".repeat(64);
        leases
            .register_confirmation(
                "grant-cont-abort",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: ctx_a.workspace_id.clone(),
                    lease_id: acq_a2.lease_id.clone(),
                    pause_id: pause_snap.pause_id.clone(),
                    agent_epoch: ctx_a.agent_epoch.clone(),
                    generation: acq_a2.generation,
                    checkpoint_hash: pause_snap.checkpoint_hash.clone(),
                    resume_plan_hash: plan_hash_b.clone(),
                    restore_target_token: pause_snap.input_target_token.clone(),
                    pointer_to_restore: Some(pause_snap.pointer.clone()),
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();

        let (entered_restore_b, release_restore_b) = scripted.gate_submit_on(1);
        let h_res_b = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx_a.clone();
            let lid = acq_a2.lease_id.clone();
            let lease_gen = acq_a2.generation;
            let pid = pause_snap.pause_id.clone();
            thread::spawn(move || {
                l.handle_lease_resume(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lease_gen,
                        "pauseId": pid,
                        "resumeAttemptId": "att-cont-abort",
                        "resumePlanHash": plan_hash_b,
                        "confirmationGrant": "grant-cont-abort"
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered_restore_b.recv().unwrap();
        release_restore_b.send(()).unwrap();
        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_a2.lease_id,
                    "generation": acq_a2.generation,
                    "reason": "cancelled"
                })),
                &ctx_a,
                scripted.as_ref(),
                2000,
            )
            .unwrap();
        let _ = h_res_b.join().unwrap();
        let st_b = leases
            .handle_segment_status(
                &json_obj(json!({"segmentId": "seg-cont-abort", "payloadHash": h_move})),
                &ctx_a,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_b.state, SegmentState::Rejected);

        // Subcase C: Concurrent lease.pause + lease.release + immediate ws-b lease.acquire with held ShiftLeft.
        let acq_a3 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-race", "targets": ["target-a"], "waitMs": 0})),
                &ctx_a,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let hold_shift = json!({
            "id": "hold-shift-race",
            "title": "并发释放保持键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_shift = compute_segment_payload_hash("target-a", &hold_shift, None).unwrap();
        let shift_res = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_a3.lease_id,
                    "generation": acq_a3.generation,
                    "segmentId": "seg-shift-race",
                    "payloadHash": h_shift,
                    "targetToken": "target-a",
                    "operation": hold_shift
                })),
                &ctx_a,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(shift_res.state, SegmentState::Sent);

        let mid_text = json!({
            "id": "mid-race-text",
            "title": "并发暂停释放竞态",
            "action": "keyboard.text",
            "params": {"target": "main", "text": "ab", "intervalMs": 200},
            "on": {}
        });
        let h_mid = compute_segment_payload_hash("target-a", &mid_text, None).unwrap();
        let h_mid_q = h_mid.clone();
        let (entered_mid, release_mid) = scripted.gate_submit_on(1);
        let (mid_result_tx, mid_result_rx) = mpsc::channel();
        let h_seg_mid = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx_a.clone();
            let lid = acq_a3.lease_id.clone();
            let lease_gen = acq_a3.generation;
            thread::spawn(move || {
                let result = l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lease_gen,
                        "segmentId": "seg-mid-race",
                        "payloadHash": h_mid,
                        "targetToken": "target-a",
                        "operation": mid_text
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                );
                let _ = mid_result_tx.send(result);
            })
        };
        entered_mid.recv_timeout(Duration::from_secs(2)).unwrap();

        let h_pause = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx_a.clone();
            let lid = acq_a3.lease_id.clone();
            let lease_gen = acq_a3.generation;
            thread::spawn(move || {
                l.handle_lease_pause(
                    &json_obj(json!({"leaseId": lid, "generation": lease_gen})),
                    &c,
                    d.as_ref(),
                    2000,
                )
            })
        };
        let pause_deadline = Instant::now() + Duration::from_secs(2);
        while leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_a3.lease_id})),
                &ctx_a,
                scripted.as_ref(),
            )
            .unwrap()
            .state
            != LeaseState::Pausing
        {
            assert!(
                Instant::now() < pause_deadline,
                "pause request did not reach the held event"
            );
            thread::yield_now();
        }
        let h_release = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx_a.clone();
            let lid = acq_a3.lease_id.clone();
            let lease_gen = acq_a3.generation;
            thread::spawn(move || {
                l.handle_lease_release_with_context(
                    &json_obj(
                        json!({"leaseId": lid, "generation": lease_gen, "reason": "cancelled"}),
                    ),
                    &c,
                    d.as_ref(),
                    Some(Instant::now() + Duration::from_secs(2)),
                )
            })
        };
        assert!(leases.wait_for_release_waiter(&acq_a3.lease_id, Duration::from_secs(2)));
        let releases_before_mid = scripted.inner.released_batches().len();
        let (cleanup_entered, cleanup_gate) = scripted.hold_all_releases();
        let event_released = release_mid.send(());
        let cleanup_started = cleanup_entered.recv_timeout(Duration::from_secs(2));
        let mid_result = mid_result_rx.recv_timeout(Duration::from_secs(2));
        {
            let (lock, changed) = &*cleanup_gate;
            *lock.lock().unwrap() = true;
            changed.notify_all();
        }
        event_released.unwrap();
        cleanup_started.expect("native release did not reach the cleanup gate");
        h_seg_mid.join().unwrap();
        let mid_res = mid_result
            .expect("segment response blocked behind native release cleanup")
            .unwrap();
        assert_eq!(mid_res.state, SegmentState::Uncertain);
        assert_eq!(mid_res.cleanup, CleanupOutcome::Pending);

        let rel_res = h_release.join().unwrap().unwrap();
        assert_eq!(rel_res.cleanup, CleanupOutcome::Pending);
        let settled_release =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx_a, &acq_a3.lease_id).unwrap();
        assert_eq!(settled_release.state, LeaseState::Released);
        assert_eq!(settled_release.cleanup, CleanupOutcome::Succeeded);
        let released = scripted.inner.released_batches();
        assert_eq!(released.len(), releases_before_mid + 1);
        assert_eq!(
            released[releases_before_mid],
            vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );

        let acq_b = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-wsb-next", "targets": ["target-b"], "waitMs": 0})),
                &ctx_b,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let _pause_out = h_pause.join().unwrap();

        let st_b_lease = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_b.lease_id})),
                &ctx_b,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_b_lease.state, LeaseState::Active);

        let st_a_mid = leases
            .handle_segment_status(
                &json_obj(json!({"segmentId": "seg-mid-race", "payloadHash": h_mid_q})),
                &ctx_a,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_a_mid.state, SegmentState::Uncertain);
        assert_eq!(st_a_mid.cleanup, CleanupOutcome::Succeeded);
        assert!(
            scripted
                .inner
                .submitted_actions()
                .iter()
                .any(|(_, a)| matches!(a, NativeInputAction::UnicodeText(t) if t == "a"))
        );
    }

    #[test]
    fn resumed_zero_dispatched_pause_failure_marks_segment_rejected() {
        use deskweave_platform_api::{LeaseState, SegmentState, compute_segment_payload_hash};

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo)));
        scripted
            .inner
            .set_pause_pointer(deskweave_platform_api::PausePoint::Display(
                deskweave_platform_api::DisplayPoint {
                    display_id: "main".to_owned(),
                    x: 0.0,
                    y: 0.0,
                },
            ));
        scripted
            .inner
            .register_grant("grant-p", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = Arc::new(LeaseCoordinator::new());
        let ctx = make_ctx("sess-p", "ws-p");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-p"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-p2", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let move_op = json!({
            "id": "slow-move-p2",
            "title": "恢复零派发暂停失败标记拒绝",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "displayPixels", "displayId": "main", "x": 140.0, "y": 90.0},
                "durationMs": 200_000
            },
            "on": {}
        });
        let h_move = compute_segment_payload_hash("target-a", &move_op, None).unwrap();
        let h_move_q = h_move.clone();
        let h_seg = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq.lease_id.clone();
            let lease_gen = acq.generation;
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lease_gen,
                        "segmentId": "seg-p2",
                        "payloadHash": h_move,
                        "targetToken": "target-a",
                        "operation": move_op
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };

        let wait_limit = std::time::Instant::now() + Duration::from_secs(2);
        loop {
            if let Ok(st) = leases.handle_segment_status(
                &json_obj(json!({"segmentId": "seg-p2", "payloadHash": h_move_q})),
                &ctx,
                scripted.as_ref(),
            ) && st.state == SegmentState::Running
            {
                break;
            }
            assert!(std::time::Instant::now() < wait_limit);
            thread::sleep(Duration::from_millis(1));
        }

        let paused = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                2000,
            )
            .unwrap();
        assert_eq!(paused.state, LeaseState::Paused);
        let snap = paused.pause_snapshot.unwrap();
        assert_eq!(snap.cursor.as_ref().unwrap().next_event_index, 0);
        assert_eq!(h_seg.join().unwrap().unwrap().state, SegmentState::Paused);

        let plan_hash = "e".repeat(64);
        leases
            .register_confirmation(
                "grant-res-p2",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: ctx.workspace_id.clone(),
                    lease_id: acq.lease_id.clone(),
                    pause_id: snap.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq.generation,
                    checkpoint_hash: snap.checkpoint_hash.clone(),
                    resume_plan_hash: plan_hash.clone(),
                    restore_target_token: snap.input_target_token.clone(),
                    pointer_to_restore: Some(snap.pointer.clone()),
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();

        let h_resume = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq.lease_id.clone();
            let lease_gen = acq.generation;
            let pid = snap.pause_id.clone();
            thread::spawn(move || {
                l.handle_lease_resume(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lease_gen,
                        "pauseId": pid,
                        "resumeAttemptId": "att-p2",
                        "resumePlanHash": plan_hash,
                        "confirmationGrant": "grant-res-p2"
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        let resume_wait_limit = std::time::Instant::now() + Duration::from_secs(2);
        loop {
            if let Ok(st) = leases.handle_segment_status(
                &json_obj(json!({"segmentId": "seg-p2", "payloadHash": h_move_q})),
                &ctx,
                scripted.as_ref(),
            ) && st.state == SegmentState::Running
            {
                break;
            }
            assert!(std::time::Instant::now() < resume_wait_limit);
            thread::sleep(Duration::from_millis(1));
        }
        scripted.set_target_version_override(Some(Err(PlatformError::new(
            "SESSION_UNAVAILABLE",
            "目标版本暂不可用",
        ))));

        let pause_err = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                2000,
            )
            .unwrap_err();
        assert_eq!(pause_err.code, "SESSION_UNAVAILABLE");

        let res_snap = h_resume.join().unwrap().unwrap();
        assert_eq!(res_snap.state, LeaseState::Active);

        let final_seg = leases
            .handle_segment_status(
                &json_obj(json!({"segmentId": "seg-p2", "payloadHash": h_move_q})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(final_seg.state, SegmentState::Rejected);
    }

    struct HostConfirmInput<'a> {
        signing_key: &'a SigningKey,
        agent_epoch: &'a str,
        workspace_id: &'a str,
        nonce: &'a [u8],
        lease_id: &'a str,
        pause_id: &'a str,
        generation: u64,
        checkpoint_hash: &'a str,
        resume_plan_hash: &'a str,
        restore_target_token: Option<&'a str>,
        pointer_to_restore: Option<&'a deskweave_platform_api::PausePoint>,
        ttl_ms: u64,
    }

    fn sign_host_confirmation(input: HostConfirmInput<'_>) -> Value {
        let claim = json!({
            "kind": "deskweave/agent-confirmation/v1",
            "agentPid": process::id(),
            "agentEpoch": input.agent_epoch,
            "owner": ["1", "2"],
            "scope": "b".repeat(64),
            "workspaceId": input.workspace_id,
            "purpose": "lease.resume",
            "nonce": input.nonce,
            "leaseId": input.lease_id,
            "pauseId": input.pause_id,
            "generation": input.generation,
            "checkpointHash": input.checkpoint_hash,
            "resumePlanHash": input.resume_plan_hash,
            "restoreTargetToken": input.restore_target_token,
            "pointerToRestore": input.pointer_to_restore,
            "ttlMs": input.ttl_ms
        });
        let encoded = serde_json::to_string(&claim).unwrap();
        let signature = input
            .signing_key
            .sign(encoded.as_bytes())
            .to_bytes()
            .to_vec();
        json!({
            "kind": "agent.confirmation.register",
            "version": VERSION,
            "claim": encoded,
            "signature": signature
        })
    }

    fn read_json_frame(reader: &mut MemReader, stop: &StopSignal) -> io::Result<Value> {
        let deadline = Some(Instant::now() + Duration::from_secs(3));
        let raw = read_frame_bytes(
            &mut DeadlineReader::new(reader, deadline, stop),
            MAX_CONTROL_FRAME,
        )?
        .ok_or_else(|| io::Error::from(io::ErrorKind::UnexpectedEof))?;
        serde_json::from_slice(&raw).map_err(|_| io::ErrorKind::InvalidData.into())
    }

    fn read_json_response_for_id(
        reader: &mut MemReader,
        stop: &StopSignal,
        expected_reply_to: &str,
        pending: &mut std::collections::BTreeMap<String, Value>,
    ) -> Value {
        if let Some(response) = pending.remove(expected_reply_to) {
            return response;
        }
        loop {
            let response =
                read_json_frame(reader, stop).expect("IPC response frame must be readable");
            let reply_to = response
                .get("replyTo")
                .and_then(Value::as_str)
                .expect("IPC response must contain replyTo")
                .to_owned();
            if reply_to == expected_reply_to {
                return response;
            }
            assert!(
                pending.insert(reply_to.clone(), response).is_none(),
                "received duplicate IPC response for {reply_to}"
            );
        }
    }

    fn write_json_frame(
        writer: &mut MemWriter,
        value: &Value,
        stop: &StopSignal,
    ) -> io::Result<()> {
        let deadline = Some(Instant::now() + Duration::from_secs(3));
        write_frame_bounded(
            &mut DeadlineWriter::new(writer, deadline, stop),
            value,
            MAX_CONTROL_FRAME,
        )
    }

    #[test]
    fn production_host_confirmation_registration_and_resume_end_to_end() {
        use deskweave_platform_api::{HeldInput, PausePoint, PhysicalPoint};

        let key = SigningKey::from_bytes(&[0x5a; 32]);
        let wrong_key = SigningKey::from_bytes(&[0x6b; 32]);
        let (server_init, mut client) = MemStream::pair();
        let (_tx, rx) = mpsc::channel();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let (topo, caps) = macos_topology_and_caps();
        let fake = Arc::new(FakeDesktopSession::new(caps, Ok(topo)));
        fake.register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        fake.set_pointer(PhysicalPoint { x: 150, y: 210 });

        let config = test_config(
            &key,
            Duration::from_millis(120),
            4,
            Arc::clone(&fake) as Arc<dyn DesktopSession>,
        );
        let server_thread = {
            let stop = stop.clone();
            thread::spawn(move || run(server_init, initial_ctx(), MemListener { rx }, config, stop))
        };

        assert_eq!(
            client_ping(&mut client, &client_stop).unwrap()["kind"],
            "agent.pong"
        );

        let bind_res = client_rpc(
            &mut client,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-bind",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "target.bind",
                "deadlineMs": 5000,
                "params": {"selectionGrant": "grant-a"}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(bind_res["ok"], true);

        let acq = client_rpc(
            &mut client,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-acq",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {"runId": "run-prod", "targets": ["target-a"], "waitMs": 0}
            }),
            &client_stop,
        )
        .unwrap();
        let lease_id = acq["result"]["leaseId"].as_str().unwrap().to_owned();
        let lgen = acq["result"]["generation"].as_u64().unwrap();

        let hold_op = json!({
            "id": "hold-alt",
            "title": "按住 Alt",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "AltLeft"},
            "on": {}
        });
        let h_hold = compute_segment_payload_hash("target-a", &hold_op, None).unwrap();
        assert_eq!(
            client_rpc(
                &mut client,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "req-hold",
                    "session": "1".repeat(32),
                    "workspace": "ws-1",
                    "method": "segment.submit",
                    "deadlineMs": 5000,
                    "params": {
                        "leaseId": lease_id,
                        "generation": lgen,
                        "segmentId": "seg-hold",
                        "payloadHash": h_hold,
                        "targetToken": "target-a",
                        "operation": hold_op
                    }
                }),
                &client_stop
            )
            .unwrap()["ok"],
            true
        );

        let paused = client_rpc(
            &mut client,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-pause",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.pause",
                "deadlineMs": 5000,
                "params": {"leaseId": lease_id, "generation": lgen}
            }),
            &client_stop,
        )
        .unwrap();
        let pause_snap = &paused["result"]["pauseSnapshot"];
        let pause_id = pause_snap["pauseId"].as_str().unwrap().to_owned();
        let cp_hash = pause_snap["checkpointHash"].as_str().unwrap().to_owned();
        let plan_hash = "d".repeat(64);
        let expected_ptr = PausePoint::Physical(PhysicalPoint { x: 150, y: 210 });

        // 1. Wrong signing key fails with ACCESS_DENIED and consumes single-use nonce.
        let chal1 = client_rpc(
            &mut client,
            &json!({"kind": "agent.confirmation.challenge.request"}),
            &client_stop,
        )
        .unwrap();
        assert_eq!(chal1["kind"], "agent.confirmation.challenge");
        let nonce1: Vec<u8> = chal1["nonce"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_u64().unwrap() as u8)
            .collect();
        let epoch_str = "a".repeat(64);
        let bad_sig_req = sign_host_confirmation(HostConfirmInput {
            signing_key: &wrong_key,
            agent_epoch: &epoch_str,
            workspace_id: "ws-1",
            nonce: &nonce1,
            lease_id: &lease_id,
            pause_id: &pause_id,
            generation: lgen,
            checkpoint_hash: &cp_hash,
            resume_plan_hash: &plan_hash,
            restore_target_token: Some("target-a"),
            pointer_to_restore: Some(&expected_ptr),
            ttl_ms: 10_000,
        });
        let bad_sig_res = client_rpc(&mut client, &bad_sig_req, &client_stop).unwrap();
        assert_eq!(bad_sig_res["kind"], "agent.confirmation.error");
        assert_eq!(bad_sig_res["code"], "ACCESS_DENIED");

        // Replaying the consumed nonce with the real key also fails.
        let replay_nonce_req = sign_host_confirmation(HostConfirmInput {
            signing_key: &key,
            agent_epoch: &epoch_str,
            workspace_id: "ws-1",
            nonce: &nonce1,
            lease_id: &lease_id,
            pause_id: &pause_id,
            generation: lgen,
            checkpoint_hash: &cp_hash,
            resume_plan_hash: &plan_hash,
            restore_target_token: Some("target-a"),
            pointer_to_restore: Some(&expected_ptr),
            ttl_ms: 10_000,
        });
        let replay_nonce_res = client_rpc(&mut client, &replay_nonce_req, &client_stop).unwrap();
        assert_eq!(replay_nonce_res["code"], "RESOURCE_DENIED");

        // 2. Old hardcoded test-confirm format is rejected even under any feature set.
        let forged_res = client_rpc(
            &mut client,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-forged",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.resume",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_id,
                    "generation": lgen,
                    "pauseId": pause_id,
                    "resumeAttemptId": "att-forged",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": format!("test-confirm:{pause_id}:{cp_hash}:{plan_hash}")
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(forged_res["error"]["code"], "RESOURCE_DENIED");

        // 3. Valid Host-signed confirmation registration mints unpredictable grant, then expires if TTL lapses.
        let chal_exp = client_rpc(
            &mut client,
            &json!({"kind": "agent.confirmation.challenge.request"}),
            &client_stop,
        )
        .unwrap();
        let nonce_exp: Vec<u8> = chal_exp["nonce"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_u64().unwrap() as u8)
            .collect();
        let short_reg = sign_host_confirmation(HostConfirmInput {
            signing_key: &key,
            agent_epoch: &epoch_str,
            workspace_id: "ws-1",
            nonce: &nonce_exp,
            lease_id: &lease_id,
            pause_id: &pause_id,
            generation: lgen,
            checkpoint_hash: &cp_hash,
            resume_plan_hash: &plan_hash,
            restore_target_token: Some("target-a"),
            pointer_to_restore: Some(&expected_ptr),
            ttl_ms: 100,
        });
        let short_grant =
            client_rpc(&mut client, &short_reg, &client_stop).unwrap()["confirmationGrant"]
                .as_str()
                .unwrap()
                .to_owned();
        fake.fake_clock().advance_us(150_000);
        let exp_res = client_rpc(
            &mut client,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-exp-grant",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.resume",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_id,
                    "generation": lgen,
                    "pauseId": pause_id,
                    "resumeAttemptId": "att-exp-grant",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": short_grant
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(exp_res["error"]["code"], "RESOURCE_DENIED");

        // 4. Fresh challenge -> valid confirmation -> resume succeeds and restores AltLeft.
        let chal2 = client_rpc(
            &mut client,
            &json!({"kind": "agent.confirmation.challenge.request"}),
            &client_stop,
        )
        .unwrap();
        let nonce2: Vec<u8> = chal2["nonce"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_u64().unwrap() as u8)
            .collect();
        let reg_req = sign_host_confirmation(HostConfirmInput {
            signing_key: &key,
            agent_epoch: &epoch_str,
            workspace_id: "ws-1",
            nonce: &nonce2,
            lease_id: &lease_id,
            pause_id: &pause_id,
            generation: lgen,
            checkpoint_hash: &cp_hash,
            resume_plan_hash: &plan_hash,
            restore_target_token: Some("target-a"),
            pointer_to_restore: Some(&expected_ptr),
            ttl_ms: 30_000,
        });
        let reg_res = client_rpc(&mut client, &reg_req, &client_stop).unwrap();
        assert_eq!(reg_res["kind"], "agent.confirmation.registered");
        let grant = reg_res["confirmationGrant"].as_str().unwrap().to_owned();
        assert_eq!(grant.len(), 64);

        let resume_res = client_rpc(
            &mut client,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "req-res-ok",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.resume",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_id,
                    "generation": lgen,
                    "pauseId": pause_id,
                    "resumeAttemptId": "att-ok",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": grant
                }
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(resume_res["ok"], true);
        assert_eq!(resume_res["result"]["state"], "active");
        assert!(
            fake.submitted_actions()
                .iter()
                .any(|(_, a)| matches!(a, NativeInputAction::KeyDown(k) if k == "AltLeft"))
        );
        assert!(
            !fake.released_batches().is_empty()
                || matches!(
                    fake.released_batches().last().map(|b| &b[0]),
                    Some(HeldInput::Key { key }) if key == "AltLeft"
                )
        );

        drop(client);
        server_thread.join().unwrap().unwrap();
    }

    #[test]
    fn protocol_multiplexing_keeps_lease_renew_and_pause_responsive_during_segment() {
        use deskweave_platform_api::SegmentState;

        let key = SigningKey::from_bytes(&[0x5a; 32]);
        let (server_init, client) = MemStream::pair();
        let (mut c_reader, mut c_writer) = client.split().unwrap();
        let (_tx, rx) = mpsc::channel();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let config = test_config(
            &key,
            Duration::from_millis(120),
            4,
            Arc::clone(&scripted) as Arc<dyn DesktopSession>,
        );
        let server_thread = {
            let stop = stop.clone();
            thread::spawn(move || run(server_init, initial_ctx(), MemListener { rx }, config, stop))
        };

        let send_and_recv = |reader: &mut MemReader, writer: &mut MemWriter, req: &Value| {
            write_json_frame(writer, req, &client_stop).unwrap();
            read_json_frame(reader, &client_stop).unwrap()
        };

        let _ = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "mux-bind",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "target.bind",
                "deadlineMs": 5000,
                "params": {"selectionGrant": "grant-a"}
            }),
        );
        let acq = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "mux-acq",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {"runId": "run-mux", "targets": ["target-a"], "waitMs": 0}
            }),
        );
        let lease_id = acq["result"]["leaseId"].as_str().unwrap().to_owned();
        let lgen = acq["result"]["generation"].as_u64().unwrap();

        let (entered_tx, release_rx) = scripted.gate_submit_on(1);
        let long_text = json!({
            "id": "mux-text",
            "title": "长段多路复用控制",
            "action": "keyboard.text",
            "params": {"target": "main", "text": "ab", "intervalMs": 500},
            "on": {}
        });
        let h_text = compute_segment_payload_hash("target-a", &long_text, None).unwrap();

        // Send segment.submit WITHOUT waiting for its reply yet.
        write_json_frame(
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "mux-seg",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "segment.submit",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_id,
                    "generation": lgen,
                    "segmentId": "seg-mux",
                    "payloadHash": h_text,
                    "targetToken": "target-a",
                    "operation": long_text
                }
            }),
            &client_stop,
        )
        .unwrap();
        entered_tx.recv_timeout(Duration::from_secs(2)).unwrap();

        // Send lease.renew and lease.pause on the SAME connection while segment.submit is blocked in-flight.
        write_json_frame(
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "mux-renew",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.renew",
                "deadlineMs": 5000,
                "params": {"leaseId": lease_id, "generation": lgen}
            }),
            &client_stop,
        )
        .unwrap();
        let renew_reply = read_json_frame(&mut c_reader, &client_stop).unwrap();
        assert_eq!(renew_reply["replyTo"], "mux-renew");
        assert_eq!(renew_reply["ok"], true);

        write_json_frame(
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "mux-pause",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.pause",
                "deadlineMs": 5000,
                "params": {"leaseId": lease_id, "generation": lgen}
            }),
            &client_stop,
        )
        .unwrap();

        release_rx.send(()).unwrap();
        let r1 = read_json_frame(&mut c_reader, &client_stop).unwrap();
        let r2 = read_json_frame(&mut c_reader, &client_stop).unwrap();
        let mut by_id = std::collections::HashMap::new();
        by_id.insert(r1["replyTo"].as_str().unwrap().to_owned(), r1);
        by_id.insert(r2["replyTo"].as_str().unwrap().to_owned(), r2);

        assert_eq!(by_id["mux-pause"]["ok"], true);
        assert_eq!(by_id["mux-pause"]["result"]["state"], "paused");
        assert_eq!(by_id["mux-seg"]["ok"], true);
        let seg_res: deskweave_platform_api::SegmentResult =
            serde_json::from_value(by_id["mux-seg"]["result"].clone()).unwrap();
        assert_eq!(seg_res.state, SegmentState::Paused);
        assert_eq!(
            seg_res.pause_id.as_deref(),
            by_id["mux-pause"]["result"]["pauseSnapshot"]["pauseId"].as_str()
        );

        drop(c_reader);
        drop(c_writer);
        server_thread.join().unwrap().unwrap();
    }

    #[test]
    fn autonomous_watchdog_expires_idle_held_lease_and_stops_in_flight_segment_at_ttl() {
        use deskweave_platform_api::{
            HeldInput, LeaseState, SegmentState, compute_segment_payload_hash,
        };

        let key = SigningKey::from_bytes(&[0x5a; 32]);
        let (server_init, mut client) = MemStream::pair();
        let (_tx, rx) = mpsc::channel();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let config = test_config(
            &key,
            Duration::from_millis(120),
            4,
            Arc::clone(&scripted) as Arc<dyn DesktopSession>,
        );
        let server_thread = {
            let stop = stop.clone();
            thread::spawn(move || run(server_init, initial_ctx(), MemListener { rx }, config, stop))
        };

        assert_eq!(
            client_rpc(
                &mut client,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "wd-bind",
                    "session": "1".repeat(32),
                    "workspace": "ws-1",
                    "method": "target.bind",
                    "deadlineMs": 5000,
                    "params": {"selectionGrant": "grant-a"}
                }),
                &client_stop
            )
            .unwrap()["ok"],
            true
        );

        // Subcase A: Idle lease holding ShiftLeft is autonomously released by watchdog with zero incoming requests.
        let acq1 = client_rpc(
            &mut client,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "wd-acq1",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {"runId": "run-wd-1", "targets": ["target-a"], "waitMs": 0}
            }),
            &client_stop,
        )
        .unwrap();
        let l1 = acq1["result"]["leaseId"].as_str().unwrap().to_owned();
        let g1 = acq1["result"]["generation"].as_u64().unwrap();
        let hold_shift = json!({
            "id": "wd-hold",
            "title": "看门狗到期释放",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_hold = compute_segment_payload_hash("target-a", &hold_shift, None).unwrap();
        assert_eq!(
            client_rpc(
                &mut client,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "wd-hold",
                    "session": "1".repeat(32),
                    "workspace": "ws-1",
                    "method": "segment.submit",
                    "deadlineMs": 5000,
                    "params": {
                        "leaseId": l1,
                        "generation": g1,
                        "segmentId": "seg-wd-hold",
                        "payloadHash": h_hold,
                        "targetToken": "target-a",
                        "operation": hold_shift
                    }
                }),
                &client_stop
            )
            .unwrap()["ok"],
            true
        );

        scripted.inner.fake_clock().advance_us(LEASE_TTL_US + 5_000);
        let poll_deadline = Instant::now() + Duration::from_secs(2);
        while scripted.inner.released_batches().is_empty() {
            assert!(
                Instant::now() < poll_deadline,
                "watchdog failed to release idle held key"
            );
            thread::sleep(Duration::from_millis(10));
        }
        assert_eq!(
            scripted.inner.released_batches()[0],
            vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
        let st1 = client_rpc(
            &mut client,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "wd-st1",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.status",
                "deadlineMs": 5000,
                "params": {"leaseId": l1}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(st1["result"]["state"], "released");
        assert_eq!(st1["result"]["reason"], "LEASE_EXPIRED");

        // Subcase B: Segment completion does NOT refresh TTL; advancing remaining TTL expires the lease.
        let acq2 = client_rpc(
            &mut client,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "wd-acq2",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {"runId": "run-wd-2", "targets": ["target-a"], "waitMs": 0}
            }),
            &client_stop,
        )
        .unwrap();
        let l2 = acq2["result"]["leaseId"].as_str().unwrap().to_owned();
        let g2 = acq2["result"]["generation"].as_u64().unwrap();
        scripted.inner.fake_clock().advance_us(1_950_000);
        let quick_key = json!({
            "id": "wd-quick",
            "title": "段完成不自续租期",
            "action": "keyboard.up",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_quick = compute_segment_payload_hash("target-a", &quick_key, None).unwrap();
        assert_eq!(
            client_rpc(
                &mut client,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "wd-quick",
                    "session": "1".repeat(32),
                    "workspace": "ws-1",
                    "method": "segment.submit",
                    "deadlineMs": 5000,
                    "params": {
                        "leaseId": l2,
                        "generation": g2,
                        "segmentId": "seg-wd-quick",
                        "payloadHash": h_quick,
                        "targetToken": "target-a",
                        "operation": quick_key
                    }
                }),
                &client_stop
            )
            .unwrap()["result"]["state"],
            "sent"
        );
        scripted.inner.fake_clock().advance_us(100_000);
        let st2 = client_rpc(
            &mut client,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "wd-st2",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.status",
                "deadlineMs": 5000,
                "params": {"leaseId": l2}
            }),
            &client_stop,
        )
        .unwrap();
        assert_eq!(st2["result"]["state"], "released");
        assert_eq!(st2["result"]["reason"], "LEASE_EXPIRED");

        // Subcase C: In-flight segment stops before sending remaining events once TTL expires.
        let acq3 = client_rpc(
            &mut client,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "wd-acq3",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {"runId": "run-wd-3", "targets": ["target-a"], "waitMs": 0}
            }),
            &client_stop,
        )
        .unwrap();
        let l3 = acq3["result"]["leaseId"].as_str().unwrap().to_owned();
        let g3 = acq3["result"]["generation"].as_u64().unwrap();
        let (entered_s3, release_s3) = scripted.gate_submit_on(1);
        let text_op = json!({
            "id": "wd-inflight",
            "title": "在途段到期终止",
            "action": "keyboard.text",
            "params": {"target": "main", "text": "xy", "intervalMs": 500},
            "on": {}
        });
        let h_text = compute_segment_payload_hash("target-a", &text_op, None).unwrap();
        let count_before_y = scripted.inner.submitted_actions().len();
        let (mut c_r, mut c_w) = client.split().unwrap();
        write_json_frame(
            &mut c_w,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "wd-seg3",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "segment.submit",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": l3,
                    "generation": g3,
                    "segmentId": "seg-wd-3",
                    "payloadHash": h_text,
                    "targetToken": "target-a",
                    "operation": text_op
                }
            }),
            &client_stop,
        )
        .unwrap();
        entered_s3.recv_timeout(Duration::from_secs(2)).unwrap();
        release_s3.send(()).unwrap();
        scripted
            .inner
            .fake_clock()
            .advance_us(LEASE_TTL_US + 10_000);
        let seg3_reply = read_json_frame(&mut c_r, &client_stop).unwrap();
        let seg3_res: deskweave_platform_api::SegmentResult =
            serde_json::from_value(seg3_reply["result"].clone()).unwrap();
        assert_eq!(seg3_res.state, SegmentState::Uncertain);
        let tail_actions = &scripted.inner.submitted_actions()[count_before_y..];
        assert_eq!(tail_actions.len(), 1);
        assert_eq!(
            tail_actions[0].1,
            NativeInputAction::UnicodeText("x".to_owned())
        );
        let st3_lease = LeaseState::Released;
        write_json_frame(
            &mut c_w,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "wd-st3",
                "session": "1".repeat(32),
                "workspace": "ws-1",
                "method": "lease.status",
                "deadlineMs": 5000,
                "params": {"leaseId": l3}
            }),
            &client_stop,
        )
        .unwrap();
        let st3 = read_json_frame(&mut c_r, &client_stop).unwrap();
        assert_eq!(
            serde_json::from_value::<LeaseState>(st3["result"]["state"].clone()).unwrap(),
            st3_lease
        );
        assert_eq!(st3["result"]["reason"], "LEASE_EXPIRED");

        drop(c_r);
        drop(c_w);
        server_thread.join().unwrap().unwrap();
    }

    #[test]
    fn panicking_native_press_settles_segment_and_allows_session_close() {
        use deskweave_platform_api::{CleanupOutcome, HeldInput, LeaseState, SegmentState};

        for cleanup in [CleanupOutcome::Succeeded, CleanupOutcome::Failed] {
            let (topology, caps) = macos_topology_and_caps();
            let desktop = Arc::new(ScriptedDesktop::new(caps, Ok(topology)));
            desktop
                .inner
                .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
            let leases = Arc::new(LeaseCoordinator::new());
            leases.attach_desktop(Arc::clone(&desktop) as Arc<dyn DesktopSession>);
            let ctx = initial_ctx();
            leases
                .handle_target_bind(
                    &json_obj(json!({"selectionGrant": "grant-a"})),
                    &ctx,
                    desktop.as_ref(),
                )
                .unwrap();
            let lease = leases
                .handle_lease_acquire(
                    &json_obj(json!({"runId": "run", "targets": ["target-a"], "waitMs": 0})),
                    &ctx,
                    desktop.as_ref(),
                    || false,
                    5000,
                )
                .unwrap();
            let operation = json!({"id": "press", "title": "按住 Shift", "action": "keyboard.down", "params": {"target": "main", "key": "ShiftLeft"}, "on": {}});
            let hash = compute_segment_payload_hash("target-a", &operation, None).unwrap();
            desktop.panic_on_submit_number(1);
            desktop.inner.set_cleanup_outcome(cleanup);
            desktop.inner.set_release_blocked(true);
            let result = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": lease.lease_id, "generation": lease.generation, "segmentId": "press",
                    "payloadHash": hash, "targetToken": "target-a", "operation": operation,
                })),
                &ctx,
                desktop.as_ref(),
                5000,
            )
            .unwrap();
            assert_eq!(result.state, SegmentState::Uncertain);
            assert_eq!(result.cleanup, CleanupOutcome::Pending);
            let segment_status = || {
                leases
                    .handle_segment_status(
                        &json_obj(json!({"segmentId": "press", "payloadHash": hash})),
                        &ctx,
                        desktop.as_ref(),
                    )
                    .unwrap()
            };
            assert!(
                desktop
                    .inner
                    .wait_for_release_started(Duration::from_secs(2))
            );
            let pending = segment_status();
            desktop.inner.set_release_blocked(false);
            assert_eq!(pending, result);
            let status =
                wait_for_lease_cleanup(&leases, desktop.as_ref(), &ctx, &lease.lease_id).unwrap();
            assert_eq!(status.state, LeaseState::Uncertain);
            assert_eq!(status.cleanup, cleanup);
            let settled = segment_status();
            assert_eq!(settled.state, SegmentState::Uncertain);
            assert_eq!(settled.cleanup, cleanup);
            assert!(settled.pause_id.is_none());
            assert_eq!(
                desktop.inner.released_batches(),
                vec![vec![HeldInput::Key {
                    key: "ShiftLeft".to_owned()
                }]]
            );
            let (done, closed) = mpsc::channel();
            let worker = thread::spawn(move || {
                leases.on_session_closed(&ctx.session_id, desktop.as_ref());
                let _ = done.send(());
            });
            closed
                .recv_timeout(Duration::from_secs(2))
                .expect("session waited for a panicked emitter");
            worker.join().unwrap();
        }
    }

    #[test]
    fn uncertain_first_press_and_resume_uncertain_press_are_cleaned_up() {
        use deskweave_platform_api::{
            CleanupOutcome, HeldInput, PointerButton, SegmentState, compute_segment_payload_hash,
        };

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = LeaseCoordinator::new();
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-u", "ws-u");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-u1", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        // First KeyDown returning Uncertain at dispatched_count == 0 must clean up KeyDown conservatively.
        let key_down = json!({
            "id": "unc-key",
            "title": "不确定首次按键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ControlLeft"},
            "on": {}
        });
        let h_k = compute_segment_payload_hash("target-a", &key_down, None).unwrap();
        scripted.push_submit_outcome(Ok(SubmissionOutcome::Uncertain));
        let k_res = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-unc-key",
                    "payloadHash": h_k,
                    "targetToken": "target-a",
                    "operation": key_down
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(k_res.state, SegmentState::Uncertain);
        assert_eq!(k_res.cleanup, CleanupOutcome::Pending);
        let settled_k =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq.lease_id).unwrap();
        assert_eq!(settled_k.cleanup, CleanupOutcome::Succeeded);
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ControlLeft".to_owned()
            }]
        );

        // Fresh session/coordinator: PointerButtonDown returning Uncertain at dispatched_count == 0 cleans up button.
        let (topo2, caps2) = macos_topology_and_caps();
        let scripted2 = Arc::new(ScriptedDesktop::new(caps2, Ok(topo2)));
        scripted2
            .inner
            .register_grant("grant-b", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases2 = LeaseCoordinator::new();
        leases2.attach_desktop(Arc::clone(&scripted2) as Arc<dyn DesktopSession>);
        leases2
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-b"})),
                &ctx,
                scripted2.as_ref(),
            )
            .unwrap();
        let acq2 = leases2
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-u2", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted2.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let btn_down = json!({
            "id": "unc-btn",
            "title": "不确定首次按钮",
            "action": "pointer.button",
            "params": {"target": "main", "button": "left", "state": "down"},
            "on": {}
        });
        let h_b = compute_segment_payload_hash("target-a", &btn_down, None).unwrap();
        scripted2.push_submit_outcome(Ok(SubmissionOutcome::Uncertain));
        let b_res = leases2
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq2.lease_id,
                    "generation": acq2.generation,
                    "segmentId": "seg-unc-btn",
                    "payloadHash": h_b,
                    "targetToken": "target-a",
                    "operation": btn_down
                })),
                &ctx,
                scripted2.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(b_res.state, SegmentState::Uncertain);
        assert_eq!(b_res.cleanup, CleanupOutcome::Pending);
        let settled_b =
            wait_for_lease_cleanup(&leases2, scripted2.as_ref(), &ctx, &acq2.lease_id).unwrap();
        assert_eq!(settled_b.cleanup, CleanupOutcome::Succeeded);
        assert_eq!(
            scripted2.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Button {
                button: PointerButton::Left
            }]
        );

        // Fresh session/coordinator: handle_lease_resume cleans up Uncertain first KeyDown conservatively.
        let (topo3, caps3) = macos_topology_and_caps();
        let scripted3 = Arc::new(ScriptedDesktop::new(caps3, Ok(topo3)));
        scripted3
            .inner
            .register_grant("grant-c", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases3 = LeaseCoordinator::new();
        leases3.attach_desktop(Arc::clone(&scripted3) as Arc<dyn DesktopSession>);
        leases3
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-c"})),
                &ctx,
                scripted3.as_ref(),
            )
            .unwrap();
        let acq3 = leases3
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-u3", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted3.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let h_k3 = compute_segment_payload_hash("target-a", &key_down, None).unwrap();
        leases3
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq3.lease_id,
                    "generation": acq3.generation,
                    "segmentId": "seg-hold3",
                    "payloadHash": h_k3,
                    "targetToken": "target-a",
                    "operation": key_down
                })),
                &ctx,
                scripted3.as_ref(),
                5000,
            )
            .unwrap();
        let p3 = leases3
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq3.lease_id, "generation": acq3.generation})),
                &ctx,
                scripted3.as_ref(),
                5000,
            )
            .unwrap();
        let snap3 = p3.pause_snapshot.unwrap();
        let ph3 = "7".repeat(64);
        leases3
            .register_confirmation(
                "grant-u3",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: ctx.workspace_id.clone(),
                    lease_id: acq3.lease_id.clone(),
                    pause_id: snap3.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq3.generation,
                    checkpoint_hash: snap3.checkpoint_hash.clone(),
                    resume_plan_hash: ph3.clone(),
                    restore_target_token: snap3.input_target_token.clone(),
                    pointer_to_restore: Some(snap3.pointer.clone()),
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();
        scripted3.push_submit_outcome(Ok(SubmissionOutcome::Submitted));
        scripted3.push_submit_outcome(Ok(SubmissionOutcome::Uncertain));
        let r3 = leases3
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq3.lease_id,
                    "generation": acq3.generation,
                    "pauseId": snap3.pause_id,
                    "resumeAttemptId": "att-u3",
                    "resumePlanHash": ph3,
                    "confirmationGrant": "grant-u3"
                })),
                &ctx,
                scripted3.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(r3.state, deskweave_platform_api::LeaseState::Uncertain);
        let _settled_r3 =
            wait_for_lease_cleanup(&leases3, scripted3.as_ref(), &ctx, &acq3.lease_id).unwrap();
        assert_eq!(
            scripted3.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ControlLeft".to_owned()
            }]
        );
    }

    #[test]
    fn pointer_ledger_initializes_from_live_desktop_position_and_fails_closed() {
        use deskweave_platform_api::{PausePoint, PhysicalPoint, compute_segment_payload_hash};

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        scripted.inner.set_pointer(PhysicalPoint { x: 420, y: 315 });

        let leases = LeaseCoordinator::new();
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-ptr", "ws-ptr");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-ptr", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        // Keyboard-only pause preserves observed (420, 315) pointer instead of fake (0, 0).
        let kd = json!({
            "id": "ptr-kd",
            "title": "纯键盘暂停",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-kd",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let paused = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let snap = paused.pause_snapshot.unwrap();
        assert_eq!(
            snap.pointer,
            PausePoint::Physical(PhysicalPoint { x: 420, y: 315 })
        );

        let plan_hash = "1".repeat(64);
        leases
            .register_confirmation(
                "grant-ptr-res",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: ctx.workspace_id.clone(),
                    lease_id: acq.lease_id.clone(),
                    pause_id: snap.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq.generation,
                    checkpoint_hash: snap.checkpoint_hash.clone(),
                    resume_plan_hash: plan_hash.clone(),
                    restore_target_token: snap.input_target_token.clone(),
                    pointer_to_restore: Some(snap.pointer.clone()),
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();
        leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": snap.pause_id,
                    "resumeAttemptId": "att-ptr",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": "grant-ptr-res"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        // Timed pointer.move starts smoothly from (420, 315), not jumping near (0, 0).
        let before = scripted.inner.submitted_actions().len();
        let move_op = json!({
            "id": "ptr-move",
            "title": "非原点起始平滑移动",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "desktopPhysical", "x": 520, "y": 415},
                "durationMs": 40
            },
            "on": {}
        });
        let h_m = compute_segment_payload_hash("target-a", &move_op, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-move",
                    "payloadHash": h_m,
                    "targetToken": "target-a",
                    "operation": move_op
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let moved = &scripted.inner.submitted_actions()[before..];
        assert!(moved.len() >= 5);
        for (_, action) in moved {
            let NativeInputAction::PointerMovePhysical(pt) = action else {
                panic!("expected PointerMovePhysical");
            };
            assert!(pt.x >= 420 && pt.x <= 520);
            assert!(pt.y >= 315 && pt.y <= 415);
        }

        // Unimplemented/failing pointer_position fails closed when no prior pointer movement occurred.
        leases
            .handle_lease_release(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation, "reason": "finished"})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let _settled_release =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq.lease_id).unwrap();
        scripted
            .inner
            .set_pointer_error(Some(PlatformError::session_unavailable("no pointer")));
        let acq2 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-ptr-err", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let fail_move_err = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq2.lease_id,
                    "generation": acq2.generation,
                    "segmentId": "seg-fail-move",
                    "payloadHash": h_m,
                    "targetToken": "target-a",
                    "operation": move_op
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(fail_move_err.code, "SESSION_UNAVAILABLE");
        let fail_pause_err = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq2.lease_id, "generation": acq2.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(fail_pause_err.code, "SESSION_UNAVAILABLE");
    }

    #[test]
    fn mid_segment_target_or_topology_version_change_pauses_and_releases_held_inputs() {
        use deskweave_platform_api::{
            HeldInput, LeaseState, SegmentState, compute_segment_payload_hash,
        };

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo.clone())));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-ver", "ws-ver");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();

        // Subcase A: Target version drift mid-segment stops next event, pauses, and releases held ShiftLeft.
        let acq1 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-tv", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd = json!({
            "id": "tv-kd",
            "title": "版本漂移保持键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq1.lease_id,
                    "generation": acq1.generation,
                    "segmentId": "seg-tv-kd",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let txt = json!({
            "id": "tv-txt",
            "title": "目标版本变化中断",
            "action": "keyboard.text",
            "params": {"target": "main", "text": "ab", "intervalMs": 10},
            "on": {}
        });
        let h_txt = compute_segment_payload_hash("target-a", &txt, None).unwrap();
        let (entered1, release1) = scripted.gate_submit_on(1);
        let h_seg1 = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq1.lease_id.clone();
            let lg = acq1.generation;
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "segmentId": "seg-tv-txt",
                        "payloadHash": h_txt,
                        "targetToken": "target-a",
                        "operation": txt
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered1.recv().unwrap();
        scripted.inner.set_target_version("target-a", "2");
        release1.send(()).unwrap();
        let seg1_res = h_seg1.join().unwrap().unwrap();
        assert_eq!(seg1_res.state, SegmentState::Paused);
        assert!(seg1_res.pause_id.is_some());
        let st1 = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq1.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st1.state, LeaseState::Paused);
        assert_eq!(st1.reason.as_deref(), Some("TARGET_LOST"));
        let snap1 = st1.pause_snapshot.unwrap();
        assert_eq!(snap1.targets[0].target_version, "1");
        let plan_hash_tv = "a".repeat(64);
        leases
            .register_confirmation(
                "grant-tv-drift",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: "ws-ver".to_owned(),
                    lease_id: acq1.lease_id.clone(),
                    pause_id: snap1.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq1.generation,
                    checkpoint_hash: snap1.checkpoint_hash,
                    resume_plan_hash: plan_hash_tv.clone(),
                    restore_target_token: Some("target-a".to_owned()),
                    pointer_to_restore: None,
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();
        let tv_resume_err = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq1.lease_id,
                    "generation": acq1.generation,
                    "pauseId": snap1.pause_id,
                    "resumeAttemptId": "att-tv-drift",
                    "resumePlanHash": plan_hash_tv,
                    "confirmationGrant": "grant-tv-drift"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(tv_resume_err.code, "TARGET_LOST");
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
        assert!(
            !scripted
                .inner
                .submitted_actions()
                .iter()
                .any(|(_, a)| matches!(a, NativeInputAction::UnicodeText(s) if s == "b"))
        );

        // Subcase B: Topology version drift mid-segment pauses with TOPOLOGY_CHANGED and releases held keys.
        leases
            .handle_lease_release(
                &json_obj(json!({"leaseId": acq1.lease_id, "generation": acq1.generation, "reason": "fault"})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        scripted.inner.set_target_version("target-a", "1");
        let acq2 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-topo", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd2 = json!({
            "id": "topo-kd",
            "title": "拓扑变化保持键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ControlLeft"},
            "on": {}
        });
        let h_kd2 = compute_segment_payload_hash("target-a", &kd2, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq2.lease_id,
                    "generation": acq2.generation,
                    "segmentId": "seg-topo-kd",
                    "payloadHash": h_kd2,
                    "targetToken": "target-a",
                    "operation": kd2
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let txt2 = json!({
            "id": "topo-txt",
            "title": "拓扑代次变化中断",
            "action": "keyboard.text",
            "params": {"target": "main", "text": "mn", "intervalMs": 50},
            "on": {}
        });
        let h_txt2 = compute_segment_payload_hash("target-a", &txt2, None).unwrap();
        let (entered2, release2) = scripted.gate_submit_on(1);
        let h_seg2 = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq2.lease_id.clone();
            let lg = acq2.generation;
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "segmentId": "seg-topo-txt",
                        "payloadHash": h_txt2,
                        "targetToken": "target-a",
                        "operation": txt2
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered2.recv().unwrap();
        let base_topo_ver = base_topo.version().to_string();
        let mut topo_bumped = base_topo;
        match &mut topo_bumped {
            DisplayTopology::Physical(p) => p.version += 1,
            DisplayTopology::DisplayLocal(l) => l.version += 1,
        }
        scripted.inner.set_topology(Ok(topo_bumped));
        release2.send(()).unwrap();
        let seg2_res = h_seg2.join().unwrap().unwrap();
        assert_eq!(seg2_res.state, SegmentState::Paused);
        let st2 = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq2.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st2.reason.as_deref(), Some("TOPOLOGY_CHANGED"));
        let snap2 = st2.pause_snapshot.unwrap();
        assert_eq!(snap2.targets[0].topology_version, base_topo_ver);
        let plan_hash_topo = "b".repeat(64);
        leases
            .register_confirmation(
                "grant-topo-drift",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: "ws-ver".to_owned(),
                    lease_id: acq2.lease_id.clone(),
                    pause_id: snap2.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq2.generation,
                    checkpoint_hash: snap2.checkpoint_hash,
                    resume_plan_hash: plan_hash_topo.clone(),
                    restore_target_token: Some("target-a".to_owned()),
                    pointer_to_restore: None,
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();
        let topo_resume_err = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq2.lease_id,
                    "generation": acq2.generation,
                    "pauseId": snap2.pause_id,
                    "resumeAttemptId": "att-topo-drift",
                    "resumePlanHash": plan_hash_topo,
                    "confirmationGrant": "grant-topo-drift"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(topo_resume_err.code, "TARGET_LOST");
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ControlLeft".to_owned()
            }]
        );
        assert!(
            !scripted
                .inner
                .submitted_actions()
                .iter()
                .any(|(_, a)| matches!(a, NativeInputAction::UnicodeText(s) if s == "n"))
        );
    }

    #[test]
    fn absolute_deadlines_bounded_shift_and_timing_overrun_pause_preserve_frozen_state() {
        use deskweave_platform_api::{
            HeldInput, LeaseState, SegmentState, compute_segment_payload_hash,
        };

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-time", "ws-time");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();

        // Subcase A: Single >20ms stall triggers INPUT_TIMING_OVERRUN pause and releases held key.
        let acq1 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-over-1", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd = json!({
            "id": "over-kd",
            "title": "超时保持键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq1.lease_id,
                    "generation": acq1.generation,
                    "segmentId": "seg-over-kd",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let text_op = json!({
            "id": "over-txt",
            "title": "单次超限暂停",
            "action": "keyboard.text",
            "params": {"target": "main", "text": "abc", "intervalMs": 10},
            "on": {}
        });
        let h_txt = compute_segment_payload_hash("target-a", &text_op, None).unwrap();
        let (entered_s1, release_s1) = scripted.gate_submit_on(1);
        let h_seg1 = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq1.lease_id.clone();
            let lg = acq1.generation;
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "segmentId": "seg-over-txt",
                        "payloadHash": h_txt,
                        "targetToken": "target-a",
                        "operation": text_op
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered_s1.recv().unwrap();
        // Advance monotonic clock past event #1 deadline + 25ms single lateness budget before unblocking.
        scripted.inner.fake_clock().advance_us(35_000);
        release_s1.send(()).unwrap();
        let over_res = h_seg1.join().unwrap().unwrap();
        assert_eq!(over_res.state, SegmentState::Paused);
        assert!(over_res.pause_id.is_some());
        let st1 = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq1.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st1.state, LeaseState::Paused);
        assert_eq!(st1.reason.as_deref(), Some("INPUT_TIMING_OVERRUN"));
        assert_eq!(
            st1.pause_snapshot
                .as_ref()
                .unwrap()
                .cursor
                .as_ref()
                .unwrap()
                .next_event_index,
            1
        );
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );

        // Subcase B: Bounded 15ms suffix shifts accumulate across events and remain frozen across pause/resume.
        leases
            .handle_lease_release(
                &json_obj(json!({"leaseId": acq1.lease_id, "generation": acq1.generation, "reason": "fault"})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let acq2 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-over-2", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let long_txt = json!({
            "id": "cum-txt",
            "title": "累计顺延冻结验收",
            "action": "keyboard.text",
            "params": {"target": "main", "text": "abcde", "intervalMs": 10},
            "on": {}
        });
        let h_long = compute_segment_payload_hash("target-a", &long_txt, None).unwrap();
        let h_long_q = h_long.clone();
        let (entered1, release1) = scripted.gate_submit_on(1);
        let h_seg2 = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq2.lease_id.clone();
            let lg = acq2.generation;
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "segmentId": "seg-cum",
                        "payloadHash": h_long,
                        "targetToken": "target-a",
                        "operation": long_txt
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered1.recv().unwrap();
        // Event 0 complete; advance 25ms so event 1 (deadline 10ms) sees 15ms lateness (<20ms single, 15ms cum).
        scripted.inner.fake_clock().advance_us(25_000);
        let (entered2, release2) = scripted.gate_submit_on(1);
        release1.send(()).unwrap();
        entered2.recv().unwrap();
        // Event 1 complete (shifted deadline 25ms); advance 28ms so event 2 (deadline 35ms) sees 18ms lateness (cum=33ms <= 50ms).
        scripted.inner.fake_clock().advance_us(28_000);
        let (entered3, release3) = scripted.gate_submit_on(1);
        release2.send(()).unwrap();
        entered3.recv().unwrap();
        // Pause cleanly during event 2 so event 3 preserves cumulative_shift=33ms across pause/resume.
        let h_pause = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq2.lease_id.clone();
            let lg = acq2.generation;
            thread::spawn(move || {
                l.handle_lease_pause(
                    &json_obj(json!({"leaseId": lid, "generation": lg})),
                    &c,
                    d.as_ref(),
                    2000,
                )
            })
        };
        thread::sleep(Duration::from_millis(15));
        release3.send(()).unwrap();
        let paused2 = h_pause.join().unwrap().unwrap();
        assert_eq!(paused2.state, LeaseState::Paused);
        let seg2_paused = h_seg2.join().unwrap().unwrap();
        assert_eq!(seg2_paused.state, SegmentState::Paused);
        let snap2 = paused2.pause_snapshot.unwrap();

        let plan_hash2 = "2".repeat(64);
        leases
            .register_confirmation(
                "grant-cum-res",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: ctx.workspace_id.clone(),
                    lease_id: acq2.lease_id.clone(),
                    pause_id: snap2.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq2.generation,
                    checkpoint_hash: snap2.checkpoint_hash.clone(),
                    resume_plan_hash: plan_hash2.clone(),
                    restore_target_token: snap2.input_target_token.clone(),
                    pointer_to_restore: Some(snap2.pointer.clone()),
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();
        // On resume: submit #1 is restore pointer move, submit #2 is event 3 ("d").
        // Gate submit #2 so slice_clock_start_us is already anchored!
        let (entered4, release4) = scripted.gate_submit_on(2);
        let h_res2 = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq2.lease_id.clone();
            let lg = acq2.generation;
            let pid = snap2.pause_id.clone();
            thread::spawn(move || {
                l.handle_lease_resume(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "pauseId": pid,
                        "resumeAttemptId": "att-cum",
                        "resumePlanHash": plan_hash2,
                        "confirmationGrant": "grant-cum-res"
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered4.recv().unwrap();
        // Event 3 waited remaining 10ms on wall clock; advancing 39ms puts fake slice_elapsed at 39ms,
        // so event 4 (deadline 20ms) sees 19ms (<20ms single) + 33ms frozen shift = 52ms > 50ms -> INPUT_TIMING_OVERRUN!
        scripted.inner.fake_clock().advance_us(39_000);
        release4.send(()).unwrap();
        let resumed2 = h_res2.join().unwrap().unwrap();
        assert_eq!(resumed2.state, LeaseState::Paused);
        assert_eq!(resumed2.reason.as_deref(), Some("INPUT_TIMING_OVERRUN"));
        let final_seg2 = leases
            .handle_segment_status(
                &json_obj(json!({"segmentId": "seg-cum", "payloadHash": h_long_q})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(final_seg2.state, SegmentState::Paused);
    }

    #[test]
    fn admission_target_loss_releases_existing_held_inputs_and_leaves_active() {
        use deskweave_platform_api::{
            HeldInput, LeaseState, TargetStatus, compute_segment_payload_hash,
        };

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = LeaseCoordinator::new();
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-adm", "ws-adm");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-adm", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let kd = json!({
            "id": "adm-kd",
            "title": "按住按键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-adm-1",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        // Target loses focus BEFORE release segment arrives.
        scripted
            .inner
            .set_target_status("target-a", TargetStatus::Unfocused);
        let ku = json!({
            "id": "adm-ku",
            "title": "释放按键",
            "action": "keyboard.up",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_ku = compute_segment_payload_hash("target-a", &ku, None).unwrap();
        let err = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-adm-2",
                    "payloadHash": h_ku,
                    "targetToken": "target-a",
                    "operation": ku
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(err.code, "TARGET_LOST");
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
        let st = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_ne!(st.state, LeaseState::Active);
    }

    #[test]
    fn pointer_only_resume_plan_focuses_and_restores_pointer_and_handles_rejected_vs_uncertain() {
        use deskweave_platform_api::{
            CleanupOutcome, HeldInput, LeaseState, PausePoint, PhysicalPoint,
            compute_segment_payload_hash,
        };

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = LeaseCoordinator::new();
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-po", "ws-po");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-po", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        // Move pointer to (350, 260) with no held inputs and pause cleanly (heldInputs = [], cursor = None).
        let move_op = json!({
            "id": "po-move",
            "title": "定位指针",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "desktopPhysical", "x": 350, "y": 260},
                "durationMs": 0
            },
            "on": {}
        });
        let h_m = compute_segment_payload_hash("target-a", &move_op, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-po-1",
                    "payloadHash": h_m,
                    "targetToken": "target-a",
                    "operation": move_op
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let paused = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let snap = paused.pause_snapshot.unwrap();
        assert!(snap.held_inputs.is_empty());
        assert!(snap.cursor.is_none());
        let expected_ptr = PausePoint::Physical(PhysicalPoint { x: 350, y: 260 });
        assert_eq!(snap.pointer, expected_ptr);

        let plan_hash = "3".repeat(64);
        leases
            .register_confirmation(
                "grant-po-1",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: ctx.workspace_id.clone(),
                    lease_id: acq.lease_id.clone(),
                    pause_id: snap.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq.generation,
                    checkpoint_hash: snap.checkpoint_hash.clone(),
                    resume_plan_hash: plan_hash.clone(),
                    restore_target_token: Some("target-a".to_owned()),
                    pointer_to_restore: Some(expected_ptr),
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();

        // Finding [12] Subcase A: Explicit Rejected on pointer restore keeps Paused and preserves grant!
        scripted.push_submit_outcome(Ok(SubmissionOutcome::Rejected));
        let rej_err = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": snap.pause_id,
                    "resumeAttemptId": "att-po-rej",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": "grant-po-1"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(rej_err.code, "RESOURCE_DENIED");
        let st_after_rej = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_after_rej.state, LeaseState::Paused);

        // Retry with SAME grant now succeeds AND submits PointerMovePhysical(350, 260) (Finding [11]).
        let before_res = scripted.inner.submitted_actions().len();
        let res_ok = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": snap.pause_id,
                    "resumeAttemptId": "att-po-ok",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": "grant-po-1"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(res_ok.state, LeaseState::Active);
        assert!(
            scripted.inner.submitted_actions()[before_res..]
                .iter()
                .any(|(_, a)| matches!(a, NativeInputAction::PointerMovePhysical(p) if *p == PhysicalPoint { x: 350, y: 260 }))
        );

        // A rejection after successful restoration input rolls back the held key.
        for (sid, key_name) in [("seg-k1", "ControlLeft"), ("seg-k2", "ShiftLeft")] {
            let op = json!({
                "id": sid,
                "title": "按住多键",
                "action": "keyboard.down",
                "params": {"target": "main", "key": key_name},
                "on": {}
            });
            let h = compute_segment_payload_hash("target-a", &op, None).unwrap();
            leases
                .handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": acq.lease_id,
                        "generation": acq.generation,
                        "segmentId": sid,
                        "payloadHash": h,
                        "targetToken": "target-a",
                        "operation": op
                    })),
                    &ctx,
                    scripted.as_ref(),
                    5000,
                )
                .unwrap();
        }
        let paused2 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let snap2 = paused2.pause_snapshot.unwrap();
        let plan_hash2 = "4".repeat(64);
        let registration = crate::lease::RegisteredConfirmation {
            owner_workspace: ctx.workspace_id.clone(),
            lease_id: acq.lease_id.clone(),
            pause_id: snap2.pause_id.clone(),
            agent_epoch: ctx.agent_epoch.clone(),
            generation: acq.generation,
            checkpoint_hash: snap2.checkpoint_hash.clone(),
            resume_plan_hash: plan_hash2.clone(),
            restore_target_token: Some("target-a".to_owned()),
            pointer_to_restore: Some(snap2.pointer.clone()),
            expires_at_us: u64::MAX,
        };
        leases
            .register_confirmation("grant-po-2", registration.clone())
            .unwrap();
        scripted.push_submit_outcome(Ok(SubmissionOutcome::Submitted)); // pointer
        scripted.push_submit_outcome(Ok(SubmissionOutcome::Submitted)); // ControlLeft
        scripted.push_submit_outcome(Ok(SubmissionOutcome::Rejected)); // ShiftLeft rejected
        scripted
            .inner
            .set_cleanup_outcome(CleanupOutcome::Succeeded);
        let rej2 = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": snap2.pause_id,
                    "resumeAttemptId": "att-k-rej",
                    "resumePlanHash": plan_hash2,
                    "confirmationGrant": "grant-po-2"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(rej2.code, "RESOURCE_DENIED");
        let settled_rej2 =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq.lease_id).unwrap();
        assert_eq!(settled_rej2.state, LeaseState::Paused);
        assert_eq!(settled_rej2.pause_snapshot.as_ref(), Some(&snap2));
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ControlLeft".to_owned()
            }]
        );
        let mut retry = json_obj(json!({
            "leaseId": acq.lease_id,
            "generation": acq.generation,
            "pauseId": snap2.pause_id,
            "resumeAttemptId": "att-k-ok",
            "resumePlanHash": plan_hash2,
            "confirmationGrant": "grant-po-2"
        }));
        let actions = scripted.inner.submitted_actions();
        let releases = scripted.inner.released_batches();
        let denied = leases
            .handle_lease_resume(&retry, &ctx, scripted.as_ref(), 5000)
            .unwrap_err();
        assert_eq!(denied.code, "RESOURCE_DENIED");
        assert_eq!(scripted.inner.submitted_actions(), actions);
        assert_eq!(scripted.inner.released_batches(), releases);

        leases
            .register_confirmation("grant-po-3", registration.clone())
            .unwrap();
        retry.insert("confirmationGrant".into(), json!("grant-po-3"));
        let ok2 = leases
            .handle_lease_resume(&retry, &ctx, scripted.as_ref(), 5000)
            .unwrap();
        assert_eq!(ok2.state, LeaseState::Active);

        // If the first restoration move panics, the pointer effect is unknown.
        let paused = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap()
            .pause_snapshot
            .unwrap();
        leases
            .register_confirmation(
                "grant-po-panic",
                crate::lease::RegisteredConfirmation {
                    pause_id: paused.pause_id.clone(),
                    checkpoint_hash: paused.checkpoint_hash,
                    pointer_to_restore: Some(paused.pointer),
                    ..registration
                },
            )
            .unwrap();
        retry.insert("pauseId".into(), json!(paused.pause_id));
        retry.insert("resumeAttemptId".into(), json!("att-po-panic"));
        retry.insert("confirmationGrant".into(), json!("grant-po-panic"));
        let actions = scripted.inner.submitted_actions();
        let releases = scripted.inner.released_batches();
        scripted.panic_on_submit_number(1);
        let result = leases
            .handle_lease_resume(&retry, &ctx, scripted.as_ref(), 5000)
            .unwrap();
        assert_eq!(result.state, LeaseState::Uncertain);
        assert_eq!(result.cleanup, CleanupOutcome::NotRequired);
        assert!(result.pause_snapshot.is_none());
        assert_eq!(
            leases
                .handle_lease_resume(&retry, &ctx, scripted.as_ref(), 5000)
                .unwrap(),
            result
        );
        assert_eq!(scripted.inner.submitted_actions(), actions);
        assert_eq!(scripted.inner.released_batches(), releases);
    }

    #[test]
    fn expired_in_flight_lease_cannot_resurrect_and_emergency_beats_pause() {
        use deskweave_platform_api::{
            EmergencyState, HeldInput, LeaseState, SegmentState, compute_segment_payload_hash,
        };

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-exp-guard", "ws-exp-guard");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();

        // Part A: Late lease.renew / lease.pause must NOT resurrect an in-flight lease past TTL.
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-exp-1", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let txt_op = json!({
            "id": "exp-txt",
            "title": "到期守护段",
            "action": "keyboard.text",
            "params": {"target": "main", "text": "ab", "intervalMs": 50},
            "on": {}
        });
        let h_txt = compute_segment_payload_hash("target-a", &txt_op, None).unwrap();
        let (entered1, release1) = scripted.gate_submit_on(1);
        let h_seg = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq.lease_id.clone();
            let lg = acq.generation;
            let hash_c = h_txt.clone();
            let op_c = txt_op.clone();
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "segmentId": "seg-exp-guard",
                        "payloadHash": hash_c,
                        "targetToken": "target-a",
                        "operation": op_c
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered1.recv().unwrap();
        scripted.inner.fake_clock().advance_us(2_500_000);

        let renew_err = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(renew_err.code, "LEASE_EXPIRED");

        let pause_err = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                200,
            )
            .unwrap_err();
        assert_eq!(pause_err.code, "LEASE_EXPIRED");

        release1.send(()).unwrap();
        let seg_res = h_seg.join().unwrap().unwrap();
        assert_eq!(seg_res.state, SegmentState::Uncertain);
        let _settled_exp =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq.lease_id).unwrap();
        let st_exp = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_exp.state, LeaseState::Released);
        assert_eq!(st_exp.reason.as_deref(), Some("LEASE_EXPIRED"));

        // Part B: Emergency lock at segment.submit admission releases existing held inputs cleanly.
        let acq2 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-exp-2", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd = json!({
            "id": "emg-kd",
            "title": "急停清理按住键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq2.lease_id,
                    "generation": acq2.generation,
                    "segmentId": "seg-emg-kd",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let emg_gen = scripted.emergency().trigger_lock().unwrap();
        let ad_err = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq2.lease_id,
                    "generation": acq2.generation,
                    "segmentId": "seg-emg-adm",
                    "payloadHash": h_txt,
                    "targetToken": "target-a",
                    "operation": txt_op
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(ad_err.code, "RESOURCE_DENIED");
        let _settled_adm =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq2.lease_id).unwrap();
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
        let st_adm = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq2.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_adm.state, LeaseState::Released);

        // Part C: Emergency lock beats pending pause_req mid-segment.
        scripted.rearm_after_local_confirmation(emg_gen);
        assert_eq!(scripted.emergency().state(), EmergencyState::Armed);
        let acq3 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-exp-3", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let (entered3, release3) = scripted.gate_submit_on(1);
        let h_seg3 = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq3.lease_id.clone();
            let lg = acq3.generation;
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "segmentId": "seg-emg-mid",
                        "payloadHash": h_txt,
                        "targetToken": "target-a",
                        "operation": txt_op
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered3.recv().unwrap();
        let h_pause3 = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq3.lease_id.clone();
            let lg = acq3.generation;
            thread::spawn(move || {
                l.handle_lease_pause(
                    &json_obj(json!({"leaseId": lid, "generation": lg})),
                    &c,
                    d.as_ref(),
                    2000,
                )
            })
        };
        thread::sleep(Duration::from_millis(15));
        let _ = scripted.emergency().trigger_lock().unwrap();
        release3.send(()).unwrap();
        let _ = h_seg3.join().unwrap();
        let _ = h_pause3.join().unwrap();
        let st_emg3 = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq3.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_ne!(st_emg3.state, LeaseState::Paused);
    }

    #[test]
    fn session_writer_poisoning_prevents_frame_interleave_and_stops_session() {
        struct PartialFailingWriter {
            bytes: Arc<Mutex<Vec<u8>>>,
            calls: usize,
        }

        impl SessionWrite for PartialFailingWriter {
            fn write_chunk(
                &mut self,
                buf: &[u8],
                _deadline: Option<Instant>,
                _stop: &StopSignal,
            ) -> io::Result<usize> {
                self.calls += 1;
                if self.calls == 1 {
                    let prefix_only = buf.len().min(4);
                    self.bytes
                        .lock()
                        .unwrap()
                        .extend_from_slice(&buf[..prefix_only]);
                    return Ok(prefix_only);
                }
                Err(io::ErrorKind::TimedOut.into())
            }
        }

        let stop = StopSignal::new().unwrap();
        let session_stop = stop.child().unwrap();
        let written = Arc::new(Mutex::new(Vec::new()));
        let writer = SessionWriter::new(
            PartialFailingWriter {
                bytes: Arc::clone(&written),
                calls: 0,
            },
            session_stop.clone(),
        );

        let first_err = writer
            .write_framed(b"{\"hello\":1}", Duration::from_secs(1))
            .unwrap_err();
        assert_eq!(first_err.kind(), io::ErrorKind::TimedOut);
        assert!(session_stop.is_triggered());
        assert_eq!(written.lock().unwrap().len(), 4);

        let second_err = writer
            .write_framed(b"{\"second\":2}", Duration::from_secs(1))
            .unwrap_err();
        assert_eq!(second_err.kind(), io::ErrorKind::BrokenPipe);
        assert_eq!(written.lock().unwrap().len(), 4);
    }

    #[test]
    fn host_null_pointer_to_restore_skips_pointer_move_and_direct_resume_refreshes_pointer() {
        use deskweave_platform_api::{
            LeaseState, PausePoint, PhysicalPoint, compute_segment_payload_hash,
        };

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        scripted
            .inner
            .set_pause_pointer(PausePoint::Physical(PhysicalPoint { x: 100, y: 100 }));
        let leases = LeaseCoordinator::new();
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-null-ptr", "ws-null-ptr");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-np-1", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        // Hold ControlLeft and pause at (100, 100).
        let kd = json!({
            "id": "np-kd",
            "title": "按住控制键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ControlLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-np-kd",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let p1 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let snap1 = p1.pause_snapshot.unwrap();
        let plan_hash1 = "9".repeat(64);
        leases
            .register_confirmation(
                "grant-null-ptr",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: ctx.workspace_id.clone(),
                    lease_id: acq.lease_id.clone(),
                    pause_id: snap1.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq.generation,
                    checkpoint_hash: snap1.checkpoint_hash.clone(),
                    resume_plan_hash: plan_hash1.clone(),
                    restore_target_token: Some("target-a".to_owned()),
                    pointer_to_restore: None,
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();

        let actions_before = scripted.inner.submitted_actions().len();
        let res1 = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": snap1.pause_id,
                    "resumeAttemptId": "att-np-1",
                    "resumePlanHash": plan_hash1,
                    "confirmationGrant": "grant-null-ptr"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(res1.state, LeaseState::Active);
        let restored_actions: Vec<NativeInputAction> = scripted.inner.submitted_actions()
            [actions_before..]
            .iter()
            .map(|(_, a)| a.clone())
            .collect();
        assert_eq!(
            restored_actions,
            vec![NativeInputAction::KeyDown("ControlLeft".to_owned())]
        );

        // Release ControlLeft, move live pointer to (450, 320), pause with empty heldInputs/cursor,
        // move external pointer to (600, 400), direct resume, and verify pointer ledger refreshes.
        let ku = json!({
            "id": "np-ku",
            "title": "释放控制键",
            "action": "keyboard.up",
            "params": {"target": "main", "key": "ControlLeft"},
            "on": {}
        });
        let h_ku = compute_segment_payload_hash("target-a", &ku, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-np-ku",
                    "payloadHash": h_ku,
                    "targetToken": "target-a",
                    "operation": ku
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let move_op = json!({
            "id": "np-mv",
            "title": "移动指针",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "desktopPhysical", "x": 450, "y": 320},
                "durationMs": 0
            },
            "on": {}
        });
        let h_mv = compute_segment_payload_hash("target-a", &move_op, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-np-mv",
                    "payloadHash": h_mv,
                    "targetToken": "target-a",
                    "operation": move_op
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let p2 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let snap2 = p2.pause_snapshot.unwrap();
        assert_eq!(
            snap2.pointer,
            PausePoint::Physical(PhysicalPoint { x: 450, y: 320 })
        );

        scripted
            .inner
            .set_pause_pointer(PausePoint::Physical(PhysicalPoint { x: 600, y: 400 }));
        let plan_hash2 = "8".repeat(64);
        let res2 = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": snap2.pause_id,
                    "resumeAttemptId": "att-np-2",
                    "resumePlanHash": plan_hash2
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(res2.state, LeaseState::Active);

        let p3 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(
            p3.pause_snapshot.unwrap().pointer,
            PausePoint::Physical(PhysicalPoint { x: 600, y: 400 })
        );
    }

    #[test]
    fn concurrent_segment_submit_during_emergency_lock_preserves_in_flight_receipt_and_cleanup() {
        use deskweave_platform_api::{
            HeldInput, LeaseState, SegmentState, SubmissionOutcome, compute_segment_payload_hash,
        };

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-emg-inflight", "ws-emg-inflight");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-emg-in", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let kd_shift = json!({
            "id": "emg-in-s",
            "title": "按住Shift",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_shift = compute_segment_payload_hash("target-a", &kd_shift, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-emg1-kd",
                    "payloadHash": h_shift,
                    "targetToken": "target-a",
                    "operation": kd_shift
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let kd_ctrl = json!({
            "id": "emg-in-c",
            "title": "按住Control",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ControlLeft"},
            "on": {}
        });
        let h_ctrl = compute_segment_payload_hash("target-a", &kd_ctrl, None).unwrap();
        scripted.push_submit_outcome(Ok(SubmissionOutcome::Submitted));
        let (entered, release) = scripted.gate_submit_on(1);
        let h_seg1 = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq.lease_id.clone();
            let lg = acq.generation;
            let hc = h_ctrl.clone();
            let oc = kd_ctrl.clone();
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "segmentId": "seg-emg1-ctrl",
                        "payloadHash": hc,
                        "targetToken": "target-a",
                        "operation": oc
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered.recv().unwrap();
        scripted.emergency().trigger_lock().unwrap();

        let ku_shift = json!({
            "id": "emg-in-u",
            "title": "并发拒绝段",
            "action": "keyboard.up",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_up = compute_segment_payload_hash("target-a", &ku_shift, None).unwrap();
        let err = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-emg1-adm",
                    "payloadHash": h_up,
                    "targetToken": "target-a",
                    "operation": ku_shift
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(err.code, "RESOURCE_DENIED");
        assert!(scripted.inner.released_batches().is_empty());

        release.send(()).unwrap();
        let seg1_res = h_seg1.join().unwrap().unwrap();
        assert_eq!(seg1_res.state, SegmentState::Sent);
        let _settled =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq.lease_id).unwrap();
        let seg1_status = leases
            .handle_segment_status(
                &json_obj(json!({
                    "segmentId": "seg-emg1-ctrl",
                    "payloadHash": h_ctrl
                })),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(seg1_status.state, SegmentState::Sent);

        let released = scripted.inner.released_batches();
        assert_eq!(released.len(), 1);
        assert_eq!(released[0].len(), 2);
        assert!(released[0].contains(&HeldInput::Key {
            key: "ShiftLeft".to_owned()
        }));
        assert!(released[0].contains(&HeldInput::Key {
            key: "ControlLeft".to_owned()
        }));
        let lease_st = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(lease_st.state, LeaseState::Released);
        assert_eq!(lease_st.reason.as_deref(), Some("EMERGENCY_LOCKED"));
    }

    #[test]
    fn emergency_lock_before_first_event_revokes_held_lease_without_pausing() {
        use deskweave_platform_api::{
            EmergencyState, HeldInput, LeaseState, PausePoint, PhysicalPoint, PlatformError,
            SegmentState, compute_segment_payload_hash,
        };

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        scripted
            .inner
            .set_pause_pointer(PausePoint::Physical(PhysicalPoint { x: 100, y: 100 }));
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-emg-ev0", "ws-emg-ev0");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-emg-ev0", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let kd_shift = json!({
            "id": "emg0-kd",
            "title": "按住Shift",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd_shift, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-emg0-kd",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd_shift
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let move_op = json!({
            "id": "emg0-mv",
            "title": "首事件前急停",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "desktopPhysical", "x": 101, "y": 100},
                "durationMs": 2_000_000
            },
            "on": {}
        });
        let h_mv = compute_segment_payload_hash("target-a", &move_op, None).unwrap();
        let h_seg = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq.lease_id.clone();
            let lg = acq.generation;
            let hm = h_mv.clone();
            let om = move_op.clone();
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "segmentId": "seg-emg0-mv",
                        "payloadHash": hm,
                        "targetToken": "target-a",
                        "operation": om
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            if let Ok(st) = leases.handle_segment_status(
                &json_obj(json!({"segmentId": "seg-emg0-mv", "payloadHash": h_mv})),
                &ctx,
                scripted.as_ref(),
            ) && st.state == SegmentState::Running
            {
                break;
            }
            assert!(Instant::now() < deadline, "timed out waiting for Running");
            thread::sleep(Duration::from_millis(5));
        }

        let emg_gen = scripted.emergency().trigger_lock().unwrap();
        let mv_err = h_seg.join().unwrap().unwrap_err();
        assert_eq!(mv_err.code, "RESOURCE_DENIED");
        let st1 = wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq.lease_id).unwrap();
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
        assert_eq!(st1.state, LeaseState::Released);
        assert_eq!(st1.reason.as_deref(), Some("EMERGENCY_LOCKED"));

        // Sub-part 2: Pre-dispatch TargetLost during event 0 under EmergencyState::Locked must revoke, not Pause.
        scripted.rearm_after_local_confirmation(emg_gen);
        assert_eq!(scripted.emergency().state(), EmergencyState::Armed);
        let acq2 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-emg-pre", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq2.lease_id,
                    "generation": acq2.generation,
                    "segmentId": "seg-emg-pre-kd",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd_shift
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        scripted.push_submit_outcome(Err(PlatformError::target_lost("lost")));
        let (entered2, release2) = scripted.gate_submit_on(1);
        let kd_a = json!({
            "id": "emg-pre-a",
            "title": "失焦撞急停",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "KeyA"},
            "on": {}
        });
        let h_a = compute_segment_payload_hash("target-a", &kd_a, None).unwrap();
        let h_pre = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq2.lease_id.clone();
            let lg = acq2.generation;
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "segmentId": "seg-emg-preloss",
                        "payloadHash": h_a,
                        "targetToken": "target-a",
                        "operation": kd_a
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered2.recv().unwrap();
        let _ = scripted.emergency().trigger_lock().unwrap();
        release2.send(()).unwrap();

        let pre_err = h_pre.join().unwrap().unwrap_err();
        assert_eq!(pre_err.code, "TARGET_LOST");
        let st2 = wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq2.lease_id).unwrap();
        assert_eq!(
            st2.cleanup,
            deskweave_platform_api::CleanupOutcome::Succeeded
        );
        assert_eq!(scripted.inner.released_batches().len(), 2);
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
        assert_eq!(st2.state, LeaseState::Released);
        assert_eq!(st2.reason.as_deref(), Some("EMERGENCY_LOCKED"));
    }

    fn assert_interrupted_resume_rollback(
        expected_error: &str,
        interrupt: impl Fn(&ScriptedDesktop, &deskweave_platform_api::ProbeCancel),
    ) {
        use deskweave_platform_api::{
            CleanupOutcome, HeldInput, LeaseState, PhysicalPoint, ProbeCancel,
        };

        for cleanup in [
            CleanupOutcome::Succeeded,
            CleanupOutcome::Failed,
            CleanupOutcome::NotRequired,
        ] {
            let restore_key = cleanup != CleanupOutcome::NotRequired;
            let (topology, caps) = macos_topology_and_caps();
            let desktop = Arc::new(ScriptedDesktop::new(caps, Ok(topology)));
            let leases = LeaseCoordinator::new();
            leases.attach_desktop(Arc::clone(&desktop) as Arc<dyn DesktopSession>);
            let owner = initial_ctx();
            desktop
                .inner
                .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
            leases
                .handle_target_bind(
                    &json_obj(json!({"selectionGrant": "grant-a"})),
                    &owner,
                    desktop.as_ref(),
                )
                .unwrap();
            let lease = leases
                .handle_lease_acquire(
                    &json_obj(
                        json!({"runId": "run-rollback", "targets": ["target-a"], "waitMs": 0}),
                    ),
                    &owner,
                    desktop.as_ref(),
                    || false,
                    5000,
                )
                .unwrap();
            let (operation, expected_action) = if restore_key {
                (
                    json!({
                        "id": "input", "title": "按住 Control", "action": "keyboard.down",
                        "params": {"target": "main", "key": "ControlLeft"}, "on": {}
                    }),
                    NativeInputAction::KeyDown("ControlLeft".into()),
                )
            } else {
                (
                    json!({
                        "id": "input", "title": "移动指针", "action": "pointer.move",
                        "params": {
                            "target": "main",
                            "position": {"kind": "point", "space": "desktopPhysical", "x": 350, "y": 260},
                            "durationMs": 0
                        },
                        "on": {}
                    }),
                    NativeInputAction::PointerMovePhysical(PhysicalPoint { x: 350, y: 260 }),
                )
            };
            let payload_hash = compute_segment_payload_hash("target-a", &operation, None).unwrap();
            let segment = json_obj(json!({
                "leaseId": lease.lease_id,
                "generation": lease.generation,
                "segmentId": "input",
                "payloadHash": payload_hash,
                "targetToken": "target-a",
                "operation": operation
            }));
            leases
                .handle_segment_submit(&segment, &owner, desktop.as_ref(), 5000)
                .unwrap();
            let snapshot = leases
                .handle_lease_pause(
                    &json_obj(json!({"leaseId": lease.lease_id, "generation": lease.generation})),
                    &owner,
                    desktop.as_ref(),
                    5000,
                )
                .unwrap()
                .pause_snapshot
                .unwrap();
            let plan_hash = "a".repeat(64);
            let grant = crate::lease::RegisteredConfirmation {
                owner_workspace: owner.workspace_id.clone(),
                lease_id: lease.lease_id.clone(),
                pause_id: snapshot.pause_id.clone(),
                agent_epoch: owner.agent_epoch.clone(),
                generation: lease.generation,
                checkpoint_hash: snapshot.checkpoint_hash.clone(),
                resume_plan_hash: plan_hash.clone(),
                restore_target_token: snapshot.input_target_token.clone(),
                pointer_to_restore: (!restore_key).then(|| snapshot.pointer.clone()),
                expires_at_us: desktop.clock().now_us() + 1_000,
            };
            leases
                .register_confirmation("resume-grant", grant.clone())
                .unwrap();
            let request = json_obj(json!({
                "leaseId": lease.lease_id,
                "generation": lease.generation,
                "pauseId": snapshot.pause_id,
                "resumeAttemptId": "resume-once",
                "resumePlanHash": plan_hash,
                "confirmationGrant": "resume-grant"
            }));
            let submitted_before = desktop.inner.submitted_actions().len();
            let releases_before = desktop.inner.released_batches().len();
            desktop.inner.set_cleanup_outcome(cleanup);
            let cancel = ProbeCancel::new();
            let (probing, gate) = if restore_key {
                desktop.gate_pointer_interruptible_on(1)
            } else {
                // The first two checks precede pointer dispatch. The third follows it.
                desktop.gate_verify_interruptible_on(3)
            };
            let error = thread::scope(|scope| {
                let resume = scope.spawn(|| {
                    leases.handle_lease_resume_with_context(
                        &request,
                        &owner,
                        desktop.as_ref(),
                        Instant::now() + Duration::from_secs(5),
                        Some(cancel.clone()),
                    )
                });
                probing.recv_timeout(Duration::from_secs(2)).unwrap();
                let submitted = desktop.inner.submitted_actions();
                assert_eq!(submitted.len(), submitted_before + 1);
                assert_eq!(submitted.last().unwrap().1, expected_action);
                interrupt(&desktop, &cancel);
                let (open, changed) = &*gate;
                *open.lock().unwrap() = true;
                changed.notify_all();
                resume.join().unwrap().unwrap_err()
            });
            assert_eq!(error.code, expected_error);
            let settled =
                wait_for_lease_cleanup(&leases, desktop.as_ref(), &owner, &lease.lease_id).unwrap();
            assert_eq!(settled.cleanup, cleanup);
            if cleanup == CleanupOutcome::Failed {
                assert_eq!(settled.state, LeaseState::Uncertain);
                assert!(settled.pause_snapshot.is_none());
            } else {
                assert_eq!(settled.state, LeaseState::Paused);
                assert_eq!(settled.pause_snapshot.as_ref(), Some(&snapshot));
            }
            let released = desktop.inner.released_batches();
            assert_eq!(released.len(), releases_before + usize::from(restore_key));
            if restore_key {
                assert_eq!(
                    released.last().unwrap().as_slice(),
                    &[HeldInput::Key {
                        key: "ControlLeft".into()
                    }]
                );
            }
            let replay = leases.handle_lease_resume(&request, &owner, desktop.as_ref(), 5000);
            assert_eq!(replay.unwrap_err(), error);
            let observer = make_ctx("observer", &owner.workspace_id);
            let mut conflicting_request = request.clone();
            conflicting_request.insert("resumePlanHash".into(), json!("b".repeat(64)));
            for query in [&request, &conflicting_request] {
                let denied = leases
                    .handle_lease_resume(query, &observer, desktop.as_ref(), 5000)
                    .unwrap_err();
                assert_eq!(denied.code, "ACCESS_DENIED");
            }

            let mut retry = request.clone();
            retry.insert("resumeAttemptId".into(), json!("resume-again"));
            if cleanup != CleanupOutcome::Failed {
                let denied = leases
                    .handle_lease_resume(&retry, &owner, desktop.as_ref(), 5000)
                    .unwrap_err();
                assert_eq!(denied.code, "RESOURCE_DENIED");
            }
            assert_eq!(
                desktop.inner.submitted_actions().len(),
                submitted_before + 1
            );
            assert_eq!(desktop.inner.released_batches(), released);

            if cleanup != CleanupOutcome::Failed {
                leases
                    .register_confirmation(
                        "fresh-grant",
                        crate::lease::RegisteredConfirmation {
                            expires_at_us: desktop.clock().now_us() + 1_000,
                            ..grant
                        },
                    )
                    .unwrap();
                retry.insert("confirmationGrant".into(), json!("fresh-grant"));
                let resumed = leases
                    .handle_lease_resume(&retry, &owner, desktop.as_ref(), 5000)
                    .unwrap();
                assert_eq!(resumed.state, LeaseState::Active);
                assert_eq!(
                    resumed.last_resume_attempt_id.as_deref(),
                    Some("resume-again")
                );
                let submitted = desktop.inner.submitted_actions();
                assert_eq!(submitted.len(), submitted_before + 2);
                assert_eq!(submitted.last().unwrap().1, expected_action);
                assert_eq!(desktop.inner.released_batches(), released);
            }
        }
    }

    #[test]
    fn expired_confirmation_rolls_back_partial_resume() {
        assert_interrupted_resume_rollback("RESOURCE_DENIED", |desktop, _| {
            desktop.inner.fake_clock().advance_us(1_000);
        });
    }

    #[test]
    fn cancelled_probe_rolls_back_partial_resume() {
        assert_interrupted_resume_rollback("SESSION_UNAVAILABLE", |_, cancel| cancel.cancel());
    }

    #[test]
    fn resume_restoration_enforces_expiry_and_allows_concurrent_renew() {
        use deskweave_platform_api::{HeldInput, LeaseState, compute_segment_payload_hash};

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-res-exp", "ws-res-exp");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();

        // Subcase A: Expiry mid-restoration stops before next key, cleans up restored key, revokes lease.
        let acq1 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-res-exp", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        for (seg_id, key) in [("seg-re-1", "ControlLeft"), ("seg-re-2", "ShiftLeft")] {
            let op = json!({
                "id": seg_id,
                "title": "恢复期限测试按住键",
                "action": "keyboard.down",
                "params": {"target": "main", "key": key},
                "on": {}
            });
            let ph = compute_segment_payload_hash("target-a", &op, None).unwrap();
            leases
                .handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": acq1.lease_id,
                        "generation": acq1.generation,
                        "segmentId": seg_id,
                        "payloadHash": ph,
                        "targetToken": "target-a",
                        "operation": op
                    })),
                    &ctx,
                    scripted.as_ref(),
                    5000,
                )
                .unwrap();
        }
        let paused1 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq1.lease_id, "generation": acq1.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let snap1 = paused1.pause_snapshot.unwrap();
        let plan_h1 = "c".repeat(64);
        leases
            .register_confirmation(
                "grant-res-exp-1",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: "ws-res-exp".to_owned(),
                    lease_id: acq1.lease_id.clone(),
                    pause_id: snap1.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq1.generation,
                    checkpoint_hash: snap1.checkpoint_hash,
                    resume_plan_hash: plan_h1.clone(),
                    restore_target_token: Some("target-a".to_owned()),
                    pointer_to_restore: None,
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();

        let (entered1, release1) = scripted.gate_submit_on(1);
        let h_res1 = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq1.lease_id.clone();
            let lg = acq1.generation;
            let pid = snap1.pause_id;
            let ph = plan_h1;
            thread::spawn(move || {
                l.handle_lease_resume(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "pauseId": pid,
                        "resumeAttemptId": "att-res-exp-1",
                        "resumePlanHash": ph,
                        "confirmationGrant": "grant-res-exp-1"
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered1.recv().unwrap();
        let before_count = scripted.inner.submitted_actions().len();
        scripted
            .inner
            .fake_clock()
            .advance_us(crate::lease::LEASE_TTL_US);
        release1.send(()).unwrap();
        let exp_err = h_res1.join().unwrap().unwrap_err();
        assert_eq!(exp_err.code, "LEASE_EXPIRED");
        let _settled_exp =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq1.lease_id).unwrap();
        let after_actions: Vec<NativeInputAction> = scripted
            .inner
            .submitted_actions()
            .into_iter()
            .skip(before_count)
            .map(|(_, a)| a)
            .collect();
        assert_eq!(
            after_actions,
            vec![NativeInputAction::KeyDown("ControlLeft".to_owned())]
        );
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ControlLeft".to_owned()
            }]
        );
        let st_exp = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq1.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_exp.state, LeaseState::Released);
        assert_eq!(st_exp.reason.as_deref(), Some("LEASE_EXPIRED"));

        // Subcase B: Concurrent lease.renew succeeds while restoration mutex is released, extending past initial TTL.
        let acq2 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-res-renew", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        for (seg_id, key) in [("seg-rn-1", "ControlLeft"), ("seg-rn-2", "ShiftLeft")] {
            let op = json!({
                "id": seg_id,
                "title": "并发续期按住键",
                "action": "keyboard.down",
                "params": {"target": "main", "key": key},
                "on": {}
            });
            let ph = compute_segment_payload_hash("target-a", &op, None).unwrap();
            leases
                .handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": acq2.lease_id,
                        "generation": acq2.generation,
                        "segmentId": seg_id,
                        "payloadHash": ph,
                        "targetToken": "target-a",
                        "operation": op
                    })),
                    &ctx,
                    scripted.as_ref(),
                    5000,
                )
                .unwrap();
        }
        let paused2 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq2.lease_id, "generation": acq2.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let snap2 = paused2.pause_snapshot.unwrap();
        let plan_h2 = "d".repeat(64);
        leases
            .register_confirmation(
                "grant-res-renew-2",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: "ws-res-exp".to_owned(),
                    lease_id: acq2.lease_id.clone(),
                    pause_id: snap2.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq2.generation,
                    checkpoint_hash: snap2.checkpoint_hash,
                    resume_plan_hash: plan_h2.clone(),
                    restore_target_token: Some("target-a".to_owned()),
                    pointer_to_restore: None,
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();
        let (entered2, release2) = scripted.gate_submit_on(1);
        let h_res2 = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq2.lease_id.clone();
            let lg = acq2.generation;
            let pid = snap2.pause_id;
            let ph = plan_h2;
            thread::spawn(move || {
                l.handle_lease_resume(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "pauseId": pid,
                        "resumeAttemptId": "att-res-renew-2",
                        "resumePlanHash": ph,
                        "confirmationGrant": "grant-res-renew-2"
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered2.recv().unwrap();
        scripted.inner.fake_clock().advance_us(1_500_000);
        let renewed = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq2.lease_id, "generation": acq2.generation})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(renewed.lease_id, acq2.lease_id);
        scripted.inner.fake_clock().advance_us(1_000_000);
        release2.send(()).unwrap();
        let resumed2 = h_res2.join().unwrap().unwrap();
        assert_eq!(resumed2.state, LeaseState::Active);
    }

    #[test]
    fn cursor_only_pause_resumes_directly_without_confirmation_grant() {
        use deskweave_platform_api::{LeaseState, SegmentState, compute_segment_payload_hash};

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = Arc::new(LeaseCoordinator::new());
        let ctx = make_ctx("sess-cur", "ws-cur");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-cur", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let txt = json!({
            "id": "cur-txt",
            "title": "纯游标无确认继续",
            "action": "keyboard.text",
            "params": {"target": "main", "text": "xy", "intervalMs": 150},
            "on": {}
        });
        let h_txt = compute_segment_payload_hash("target-a", &txt, None).unwrap();
        let (sub_tx, sub_rx) = mpsc::channel();
        scripted.notify_submit_after(1, sub_tx);
        let h_seg = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq.lease_id.clone();
            let lg = acq.generation;
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "segmentId": "seg-cur-txt",
                        "payloadHash": h_txt,
                        "targetToken": "target-a",
                        "operation": txt
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        sub_rx.recv().unwrap();
        let paused = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(h_seg.join().unwrap().unwrap().state, SegmentState::Paused);
        let snap = paused.pause_snapshot.unwrap();
        assert!(snap.cursor.is_some());
        assert!(snap.held_inputs.is_empty());

        // Without confirmationGrant: unfocused target fails with TARGET_LOST (no focus hijack).
        scripted
            .inner
            .set_target_status("target-a", TargetStatus::Unfocused);
        let unfocused_err = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": snap.pause_id,
                    "resumeAttemptId": "att-cur-unfocus",
                    "resumePlanHash": "e".repeat(64)
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(unfocused_err.code, "TARGET_LOST");

        // Once active again, direct resume without confirmationGrant completes remaining text.
        scripted
            .inner
            .set_target_status("target-a", TargetStatus::Active);
        let resumed = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": snap.pause_id,
                    "resumeAttemptId": "att-cur-ok",
                    "resumePlanHash": "e".repeat(64)
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(resumed.state, LeaseState::Active);
        assert!(
            scripted
                .inner
                .submitted_actions()
                .iter()
                .any(|(_, a)| matches!(a, NativeInputAction::UnicodeText(s) if s == "y"))
        );
    }

    #[test]
    fn pointer_delta_observes_live_pointer_position_after_submission() {
        use deskweave_platform_api::{
            DisplayPoint, LeaseState, PausePoint, SegmentState, compute_segment_payload_hash,
        };

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = Arc::new(LeaseCoordinator::new());
        let ctx = make_ctx("sess-delta", "ws-delta");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();

        let observed_pt = PausePoint::Display(DisplayPoint {
            display_id: "secondary".to_owned(),
            x: 12.5,
            y: 34.5,
        });
        scripted.set_pointer_override(Some(Ok(PausePoint::Display(DisplayPoint {
            display_id: "main".to_owned(),
            x: 1900.0,
            y: 50.0,
        }))));
        scripted.set_pointer_after_submit(Some(Ok(observed_pt.clone())));

        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-delta", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let delta_op = json!({
            "id": "delta-cross",
            "title": "跨屏相对位移观察",
            "action": "pointer.delta",
            "params": {"target": "main", "dx": 100, "dy": 0, "durationMs": 0},
            "on": {}
        });
        let h_delta = compute_segment_payload_hash("target-a", &delta_op, None).unwrap();
        let seg_res = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-delta-1",
                    "payloadHash": h_delta,
                    "targetToken": "target-a",
                    "operation": delta_op
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(seg_res.state, SegmentState::Sent);

        // Pause checkpoint must contain observed secondary-display position, never out-of-bounds main(2000, 50).
        let paused = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(paused.pause_snapshot.as_ref().unwrap().pointer, observed_pt);

        // Resuming then running PointerDelta where live pointer query fails must clear stale ledger pointer.
        let resumed = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": paused.pause_snapshot.as_ref().unwrap().pause_id,
                    "resumeAttemptId": "att-delta-clear",
                    "resumePlanHash": "f".repeat(64)
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let delta_err_op = json!({
            "id": "delta-probe-fail",
            "title": "指针查询失败清除旧坐标",
            "action": "pointer.delta",
            "params": {"target": "main", "dx": 5, "dy": 5, "durationMs": 0},
            "on": {}
        });
        let h_delta_err = compute_segment_payload_hash("target-a", &delta_err_op, None).unwrap();
        scripted.set_pointer_after_submit(Some(Err(PlatformError::session_unavailable(
            "pointer unavailable",
        ))));
        let seg_res2 = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-delta-2",
                    "payloadHash": h_delta_err,
                    "targetToken": "target-a",
                    "operation": delta_err_op
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(seg_res2.state, SegmentState::Sent);
        assert_eq!(resumed.state, LeaseState::Active);
        let pause_fail = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(pause_fail.code, "SESSION_UNAVAILABLE");
    }

    #[test]
    fn keyboard_chord_pause_and_resume_preserves_original_press_order() {
        use deskweave_platform_api::{
            HeldInput, LeaseState, SegmentState, compute_segment_payload_hash,
        };

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-chord", "ws-chord");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-chord-order", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        // ControlLeft -> ShiftLeft -> KeyS sorts canonically as [ControlLeft, KeyS, ShiftLeft]
        // when hashing, yet restoration MUST press ControlLeft -> ShiftLeft -> KeyS.
        let chord = json!({
            "id": "chord-order",
            "title": "组合键恢复顺序",
            "action": "keyboard.chord",
            "params": {
                "target": "main",
                "keys": ["ControlLeft", "ShiftLeft", "KeyS"],
                "pressDurationMs": 250
            },
            "on": {}
        });
        let h_chord = compute_segment_payload_hash("target-a", &chord, None).unwrap();
        let (sub_tx, sub_rx) = mpsc::channel();
        scripted.notify_submit_after(3, sub_tx);
        let h_seg = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx.clone();
            let lid = acq.lease_id.clone();
            let lg = acq.generation;
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "segmentId": "seg-chord-order",
                        "payloadHash": h_chord,
                        "targetToken": "target-a",
                        "operation": chord
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        sub_rx.recv().unwrap();
        let paused = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(h_seg.join().unwrap().unwrap().state, SegmentState::Paused);
        let snap = paused.pause_snapshot.unwrap();
        assert_eq!(
            snap.held_inputs,
            vec![
                HeldInput::Key {
                    key: "ControlLeft".to_owned()
                },
                HeldInput::Key {
                    key: "KeyS".to_owned()
                },
                HeldInput::Key {
                    key: "ShiftLeft".to_owned()
                },
            ]
        );

        let before_resume = scripted.inner.submitted_actions().len();
        let plan_hash = "1".repeat(64);
        leases
            .register_confirmation(
                "grant-chord-1",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: "ws-chord".to_owned(),
                    lease_id: acq.lease_id.clone(),
                    pause_id: snap.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq.generation,
                    checkpoint_hash: snap.checkpoint_hash,
                    resume_plan_hash: plan_hash.clone(),
                    restore_target_token: Some("target-a".to_owned()),
                    pointer_to_restore: None,
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();
        let resumed = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": snap.pause_id,
                    "resumeAttemptId": "att-chord-1",
                    "resumePlanHash": plan_hash,
                    "confirmationGrant": "grant-chord-1"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(resumed.state, LeaseState::Active);
        let resumed_actions: Vec<NativeInputAction> = scripted
            .inner
            .submitted_actions()
            .into_iter()
            .skip(before_resume)
            .map(|(_, a)| a)
            .collect();
        assert_eq!(
            resumed_actions,
            vec![
                NativeInputAction::KeyDown("ControlLeft".to_owned()),
                NativeInputAction::KeyDown("ShiftLeft".to_owned()),
                NativeInputAction::KeyDown("KeyS".to_owned()),
                NativeInputAction::KeyUp("KeyS".to_owned()),
                NativeInputAction::KeyUp("ShiftLeft".to_owned()),
                NativeInputAction::KeyUp("ControlLeft".to_owned()),
            ]
        );

        // Subcase B: Explicitly held keys in non-lexical order retain press order across double pause/resume.
        for (seg_id, key) in [
            ("seg-ord-1", "KeyZ"),
            ("seg-ord-2", "ControlLeft"),
            ("seg-ord-3", "ShiftLeft"),
        ] {
            let op = json!({
                "id": seg_id,
                "title": "显式多键顺序保持",
                "action": "keyboard.down",
                "params": {"target": "main", "key": key},
                "on": {}
            });
            let ph = compute_segment_payload_hash("target-a", &op, None).unwrap();
            leases
                .handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": acq.lease_id,
                        "generation": acq.generation,
                        "segmentId": seg_id,
                        "payloadHash": ph,
                        "targetToken": "target-a",
                        "operation": op
                    })),
                    &ctx,
                    scripted.as_ref(),
                    5000,
                )
                .unwrap();
        }
        for (attempt, grant_id) in [("att-ord-1", "grant-ord-1"), ("att-ord-2", "grant-ord-2")] {
            let p_snap = leases
                .handle_lease_pause(
                    &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                    &ctx,
                    scripted.as_ref(),
                    5000,
                )
                .unwrap()
                .pause_snapshot
                .unwrap();
            assert_eq!(
                p_snap.held_inputs,
                vec![
                    HeldInput::Key {
                        key: "ControlLeft".to_owned()
                    },
                    HeldInput::Key {
                        key: "KeyZ".to_owned()
                    },
                    HeldInput::Key {
                        key: "ShiftLeft".to_owned()
                    },
                ]
            );
            let before = scripted.inner.submitted_actions().len();
            let ph = "2".repeat(64);
            leases
                .register_confirmation(
                    grant_id,
                    crate::lease::RegisteredConfirmation {
                        owner_workspace: "ws-chord".to_owned(),
                        lease_id: acq.lease_id.clone(),
                        pause_id: p_snap.pause_id.clone(),
                        agent_epoch: ctx.agent_epoch.clone(),
                        generation: acq.generation,
                        checkpoint_hash: p_snap.checkpoint_hash,
                        resume_plan_hash: ph.clone(),
                        restore_target_token: Some("target-a".to_owned()),
                        pointer_to_restore: None,
                        expires_at_us: u64::MAX,
                    },
                )
                .unwrap();
            let res = leases
                .handle_lease_resume(
                    &json_obj(json!({
                        "leaseId": acq.lease_id,
                        "generation": acq.generation,
                        "pauseId": p_snap.pause_id,
                        "resumeAttemptId": attempt,
                        "resumePlanHash": ph,
                        "confirmationGrant": grant_id
                    })),
                    &ctx,
                    scripted.as_ref(),
                    5000,
                )
                .unwrap();
            assert_eq!(res.state, LeaseState::Active);
            let pressed: Vec<NativeInputAction> = scripted
                .inner
                .submitted_actions()
                .into_iter()
                .skip(before)
                .map(|(_, a)| a)
                .collect();
            assert_eq!(
                pressed,
                vec![
                    NativeInputAction::KeyDown("KeyZ".to_owned()),
                    NativeInputAction::KeyDown("ControlLeft".to_owned()),
                    NativeInputAction::KeyDown("ShiftLeft".to_owned()),
                ]
            );
        }
    }

    #[test]
    fn resume_restoration_panic_cleans_up_restored_keys_and_unblocks_close() {
        use deskweave_platform_api::{
            CleanupOutcome, HeldInput, LeaseState, compute_segment_payload_hash,
        };

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-res-panic", "ws-res-panic");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-res-panic", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        for (seg_id, key) in [("seg-rp-1", "ControlLeft"), ("seg-rp-2", "ShiftLeft")] {
            let op = json!({
                "id": seg_id,
                "title": "恢复异常清理测试键",
                "action": "keyboard.down",
                "params": {"target": "main", "key": key},
                "on": {}
            });
            let ph = compute_segment_payload_hash("target-a", &op, None).unwrap();
            leases
                .handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": acq.lease_id,
                        "generation": acq.generation,
                        "segmentId": seg_id,
                        "payloadHash": ph,
                        "targetToken": "target-a",
                        "operation": op
                    })),
                    &ctx,
                    scripted.as_ref(),
                    5000,
                )
                .unwrap();
        }
        let snap = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap()
            .pause_snapshot
            .unwrap();

        let plan_hash = "3".repeat(64);
        leases
            .register_confirmation(
                "grant-res-panic",
                crate::lease::RegisteredConfirmation {
                    owner_workspace: "ws-res-panic".to_owned(),
                    lease_id: acq.lease_id.clone(),
                    pause_id: snap.pause_id.clone(),
                    agent_epoch: ctx.agent_epoch.clone(),
                    generation: acq.generation,
                    checkpoint_hash: snap.checkpoint_hash,
                    resume_plan_hash: plan_hash.clone(),
                    restore_target_token: Some("target-a".to_owned()),
                    pointer_to_restore: None,
                    expires_at_us: u64::MAX,
                },
            )
            .unwrap();

        // First restored key (ControlLeft) submits, second restored key (ShiftLeft) panics while state mutex is dropped.
        let request = json_obj(json!({
            "leaseId": acq.lease_id,
            "generation": acq.generation,
            "pauseId": snap.pause_id,
            "resumeAttemptId": "att-res-panic",
            "resumePlanHash": plan_hash,
            "confirmationGrant": "grant-res-panic"
        }));
        let actions_before = scripted.inner.submitted_actions().len();
        let releases_before = scripted.inner.released_batches().len();
        scripted.panic_on_submit_number(2);
        let receipt = leases
            .handle_lease_resume(&request, &ctx, scripted.as_ref(), 5000)
            .unwrap();
        assert_eq!(receipt.state, LeaseState::Uncertain);
        assert_eq!(receipt.cleanup, CleanupOutcome::Pending);
        assert!(receipt.pause_snapshot.is_none());

        // Coordinator state must remain unpoisoned, restored + in-flight keys released, Uncertain entered, and close unblocked.
        let settled =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq.lease_id).unwrap();
        assert_eq!(settled.state, LeaseState::Uncertain);
        assert_eq!(settled.cleanup, CleanupOutcome::Succeeded);
        let releases = scripted.inner.released_batches();
        assert_eq!(releases.len(), releases_before + 1);
        assert_eq!(
            releases.last().unwrap(),
            &vec![
                HeldInput::Key {
                    key: "ControlLeft".to_owned()
                },
                HeldInput::Key {
                    key: "ShiftLeft".to_owned()
                },
            ]
        );
        let actions = scripted.inner.submitted_actions();
        assert_eq!(actions.len(), actions_before + 1);
        assert_eq!(
            leases
                .handle_lease_resume(&request, &ctx, scripted.as_ref(), 5000)
                .unwrap(),
            receipt
        );
        assert_eq!(scripted.inner.submitted_actions(), actions);
        assert_eq!(scripted.inner.released_batches(), releases);

        let (closed_tx, closed_rx) = mpsc::channel();
        {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let sid = ctx.session_id.clone();
            thread::spawn(move || {
                l.on_session_closed(&sid, d.as_ref());
                let _ = closed_tx.send(());
            });
        }
        closed_rx.recv_timeout(Duration::from_secs(2)).unwrap();
    }

    #[test]
    fn resume_restoration_revalidates_target_state_between_events() {
        use deskweave_platform_api::{
            HeldInput, LeaseState, TargetStatus, compute_segment_payload_hash,
        };

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-reval", "ws-reval");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-reval", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        for (seg_id, key) in [("seg-d1", "ShiftLeft"), ("seg-d2", "ControlLeft")] {
            let down = json!({
                "id": seg_id,
                "title": "持有输入",
                "action": "keyboard.down",
                "params": {"target": "main", "key": key},
                "on": {}
            });
            let h = compute_segment_payload_hash("target-a", &down, None).unwrap();
            leases
                .handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": acq.lease_id,
                        "generation": acq.generation,
                        "segmentId": seg_id,
                        "payloadHash": h,
                        "targetToken": "target-a",
                        "operation": down
                    })),
                    &ctx,
                    scripted.as_ref(),
                    5000,
                )
                .unwrap();
        }
        let paused = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let snap = paused.pause_snapshot.unwrap();
        let plan_hash = "4".repeat(64);
        let registration = crate::lease::RegisteredConfirmation {
            owner_workspace: ctx.workspace_id.clone(),
            lease_id: acq.lease_id.clone(),
            pause_id: snap.pause_id.clone(),
            agent_epoch: ctx.agent_epoch.clone(),
            generation: acq.generation,
            checkpoint_hash: snap.checkpoint_hash.clone(),
            resume_plan_hash: plan_hash.clone(),
            restore_target_token: Some("target-a".to_owned()),
            pointer_to_restore: None,
            expires_at_us: u64::MAX,
        };
        let expected_held = [
            HeldInput::Key {
                key: "ShiftLeft".into(),
            },
            HeldInput::Key {
                key: "ControlLeft".into(),
            },
        ];
        let expected_actions = [
            NativeInputAction::KeyDown("ShiftLeft".into()),
            NativeInputAction::KeyDown("ControlLeft".into()),
        ];
        let resume_request = |attempt: &str, grant: &str| {
            json_obj(json!({
                "leaseId": acq.lease_id,
                "generation": acq.generation,
                "pauseId": snap.pause_id,
                "resumeAttemptId": attempt,
                "resumePlanHash": plan_hash,
                "confirmationGrant": grant
            }))
        };

        // Drift after either press prevents activation and rolls back what was submitted.
        for (change, status, version, pressed) in [
            ("version", TargetStatus::Active, Some("v-drifted"), 1),
            ("focus", TargetStatus::Unfocused, None, 1),
            ("final", TargetStatus::Active, Some("v-drifted-final"), 2),
        ] {
            let grant = format!("grant-reval-{change}");
            leases
                .register_confirmation(&grant, registration.clone())
                .unwrap();
            let request = resume_request(&format!("attempt-{change}"), &grant);
            let actions_before = scripted.inner.submitted_actions().len();
            let releases_before = scripted.inner.released_batches().len();
            let err = thread::scope(|scope| {
                let (entered, continue_submit) = scripted.gate_submit_on(pressed);
                let resume = scope
                    .spawn(|| leases.handle_lease_resume(&request, &ctx, scripted.as_ref(), 5000));
                entered.recv_timeout(Duration::from_secs(2)).unwrap();
                scripted.inner.set_target_status("target-a", status);
                scripted.set_target_version_override(version.map(|v| Ok(Some(v.to_owned()))));
                continue_submit.send(()).unwrap();
                resume.join().unwrap().unwrap_err()
            });
            assert_eq!(err.code, "TARGET_LOST");
            let settled =
                wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq.lease_id).unwrap();
            assert_eq!(settled.state, LeaseState::Paused);
            assert_eq!(settled.pause_snapshot.as_ref(), Some(&snap));
            let actions = scripted.inner.submitted_actions();
            let restored: Vec<_> = actions[actions_before..]
                .iter()
                .map(|(_, action)| action.clone())
                .collect();
            assert_eq!(restored.as_slice(), &expected_actions[..pressed]);
            let releases = scripted.inner.released_batches();
            assert_eq!(releases.len(), releases_before + 1);
            assert_eq!(
                releases.last().unwrap().as_slice(),
                &expected_held[..pressed]
            );

            scripted
                .inner
                .set_target_status("target-a", TargetStatus::Active);
            scripted.set_target_version_override(None);
            assert_eq!(
                leases
                    .handle_lease_resume(&request, &ctx, scripted.as_ref(), 5000)
                    .unwrap_err(),
                err
            );
            let reused = leases
                .handle_lease_resume(
                    &resume_request(&format!("reuse-{change}"), &grant),
                    &ctx,
                    scripted.as_ref(),
                    5000,
                )
                .unwrap_err();
            assert_eq!(reused.code, "RESOURCE_DENIED");
            assert_eq!(scripted.inner.submitted_actions(), actions);
            assert_eq!(scripted.inner.released_batches(), releases);
        }

        leases
            .register_confirmation("grant-reval-fresh", registration)
            .unwrap();
        let resumed = leases
            .handle_lease_resume(
                &resume_request("attempt-fresh", "grant-reval-fresh"),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(resumed.state, LeaseState::Active);
    }

    #[test]
    fn between_segment_pause_checkpoint_failure_releases_held_inputs_and_marks_uncertain() {
        use deskweave_platform_api::{
            CleanupOutcome, HeldInput, LeaseState, PointerButton, compute_segment_payload_hash,
        };

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo.clone())));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = LeaseCoordinator::new();
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-pause-fail", "ws-pause-fail");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();

        // Case 1: keyboard.down succeeds -> topology query fails on between-segment lease.pause.
        let acq_1 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-pf-1", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd = json!({
            "id": "pf-kd",
            "title": "按下Shift",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_1.lease_id,
                    "generation": acq_1.generation,
                    "segmentId": "seg-pf-1",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        scripted
            .inner
            .set_topology(Err(PlatformError::session_unavailable("topo-down")));
        let snap_1 = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq_1.lease_id, "generation": acq_1.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(snap_1.state, LeaseState::Uncertain);
        assert_eq!(snap_1.cleanup, CleanupOutcome::Pending);
        let settled_1 =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq_1.lease_id).unwrap();
        assert_eq!(settled_1.cleanup, CleanupOutcome::Succeeded);
        assert_eq!(snap_1.reason.as_deref(), Some("EFFECT_UNCERTAIN"));
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
        let renew_err_1 = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_1.lease_id, "generation": acq_1.generation})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(renew_err_1.code, "LEASE_EXPIRED");

        // Case 2: pointer.button down succeeds -> target_version fails on between-segment lease.pause.
        scripted.inner.set_topology(Ok(base_topo));
        scripted
            .inner
            .register_grant("grant-b", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases_2 = LeaseCoordinator::new();
        leases_2.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        leases_2
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-b"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();

        let acq_2 = leases_2
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-pf-2", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let pb = json!({
            "id": "pf-pb",
            "title": "按下鼠标左键",
            "action": "pointer.button",
            "params": {"target": "main", "button": "left", "state": "down"},
            "on": {}
        });
        let h_pb = compute_segment_payload_hash("target-a", &pb, None).unwrap();
        leases_2
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_2.lease_id,
                    "generation": acq_2.generation,
                    "segmentId": "seg-pf-2",
                    "payloadHash": h_pb,
                    "targetToken": "target-a",
                    "operation": pb
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        scripted
            .set_target_version_override(Some(Err(PlatformError::session_unavailable("tv-down"))));
        let snap_2 = leases_2
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq_2.lease_id, "generation": acq_2.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(snap_2.state, LeaseState::Uncertain);
        assert_eq!(snap_2.cleanup, CleanupOutcome::Pending);
        let settled_2 =
            wait_for_lease_cleanup(&leases_2, scripted.as_ref(), &ctx, &acq_2.lease_id).unwrap();
        assert_eq!(settled_2.cleanup, CleanupOutcome::Succeeded);
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Button {
                button: PointerButton::Left
            }]
        );
        let renew_err_2 = leases_2
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_2.lease_id, "generation": acq_2.generation})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(renew_err_2.code, "LEASE_EXPIRED");
    }

    #[test]
    fn between_segment_smooth_move_requires_live_pointer() {
        use deskweave_platform_api::{PausePoint, PhysicalPoint, compute_segment_payload_hash};

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = LeaseCoordinator::new();
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-ptr-refresh", "ws-ptr-refresh");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({
                    "runId": "run-ptr-refresh",
                    "targets": ["target-a"],
                    "waitMs": 0,
                    "interruptPolicy": "ignore"
                })),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        // Segment 1 populates both lease.pointer and lease.input_target_token at (100, 100).
        let move_1 = json!({
            "id": "ptr-move-1",
            "title": "初始移动",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "desktopPhysical", "x": 100, "y": 100},
                "durationMs": 0
            },
            "on": {}
        });
        let h_1 = compute_segment_payload_hash("target-a", &move_1, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-ptr-1",
                    "payloadHash": h_1,
                    "targetToken": "target-a",
                    "operation": move_1
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        // Simulate external pointer movement between segments while interruptPolicy=ignore.
        scripted.inner.set_pointer(PhysicalPoint { x: 400, y: 300 });
        let before = scripted.inner.submitted_actions();
        let move_2 = json!({
            "id": "ptr-move-2",
            "title": "跨段观测平滑移动",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "desktopPhysical", "x": 500, "y": 380},
                "durationMs": 40
            },
            "on": {}
        });
        let h_2 = compute_segment_payload_hash("target-a", &move_2, None).unwrap();
        let smooth_move = json_obj(json!({
            "leaseId": acq.lease_id,
            "generation": acq.generation,
            "segmentId": "seg-ptr-2",
            "payloadHash": h_2,
            "targetToken": "target-a",
            "operation": move_2
        }));
        let busy =
            PlatformError::new("DESKTOP_BUSY", "本次指针探测繁忙。").with_retry("afterQuery");
        scripted.inner.set_pointer_error(Some(busy.clone()));
        let error = leases
            .handle_segment_submit(&smooth_move, &ctx, scripted.as_ref(), 5000)
            .unwrap_err();
        assert_eq!(error, busy);
        assert_eq!(scripted.inner.submitted_actions(), before);

        scripted.inner.set_pointer_error(None);
        let retry = leases
            .handle_segment_submit(&smooth_move, &ctx, scripted.as_ref(), 5000)
            .unwrap();
        assert_eq!(
            retry.state,
            deskweave_platform_api::SegmentState::Sent,
            "stored pause: {}; fake actions submitted on retry: {}",
            leases
                .paused_segment_diagnostic(&ctx, &acq.lease_id, acq.generation, &retry)
                .as_deref()
                .unwrap_or("unavailable"),
            scripted
                .inner
                .submitted_actions()
                .len()
                .saturating_sub(before.len())
        );

        let moved = &scripted.inner.submitted_actions()[before.len()..];
        assert!(moved.len() >= 5);
        for (_, action) in moved {
            let NativeInputAction::PointerMovePhysical(pt) = action else {
                panic!("expected PointerMovePhysical");
            };
            assert!(
                (400..=500).contains(&pt.x) && (300..=380).contains(&pt.y),
                "unexpected jump away from live observed (400, 300) -> (500, 380): {pt:?}"
            );
        }

        // Another external pointer move before a non-pointer segment also refreshes ledger & pause snapshot.
        scripted.inner.set_pointer(PhysicalPoint { x: 610, y: 220 });
        let kd = json!({
            "id": "ptr-refresh-kd",
            "title": "按键检查刷新位置",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-ptr-kd",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let paused = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(
            paused.pause_snapshot.unwrap().pointer,
            PausePoint::Physical(PhysicalPoint { x: 610, y: 220 })
        );
    }

    #[test]
    fn overlapping_segment_admission_rejects_an_obsolete_pointer_sample() {
        use deskweave_platform_api::{PhysicalPoint, SegmentState};

        let (topo, caps) = macos_topology_and_caps();
        let desktop = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        desktop
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        desktop.inner.set_pointer(PhysicalPoint { x: 100, y: 100 });
        let leases = LeaseCoordinator::new();
        leases.attach_desktop(Arc::clone(&desktop) as Arc<dyn DesktopSession>);
        let ctx = initial_ctx();
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                desktop.as_ref(),
            )
            .unwrap();
        let lease = leases
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-ptr-overlap", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx,
                desktop.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let move_request = |id: &str, x: i64, y: i64, duration_ms: u64| {
            let operation = json!({
                "id": id,
                "title": "并发指针移动",
                "action": "pointer.move",
                "params": {
                    "target": "main",
                    "position": {"kind": "point", "space": "desktopPhysical", "x": x, "y": y},
                    "durationMs": duration_ms
                },
                "on": {}
            });
            let hash = compute_segment_payload_hash("target-a", &operation, None).unwrap();
            json_obj(json!({
                "leaseId": lease.lease_id,
                "generation": lease.generation,
                "segmentId": id,
                "payloadHash": hash,
                "targetToken": "target-a",
                "operation": operation
            }))
        };
        let smooth = move_request("smooth-move", 500, 380, 40);
        let direct = move_request("direct-move", 400, 300, 0);
        let (entered, gate) = desktop.hold_first_n_topologies_interruptible(1);
        let (stale, direct_result, direct_actions) = thread::scope(|scope| {
            let pending =
                scope.spawn(|| leases.handle_segment_submit(&smooth, &ctx, desktop.as_ref(), 5000));
            // The first admission reads the pointer before reaching the gated topology query.
            let blocked = entered.recv_timeout(Duration::from_secs(2));
            let direct_result = blocked
                .is_ok()
                .then(|| leases.handle_segment_submit(&direct, &ctx, desktop.as_ref(), 5000));
            let direct_actions = desktop.inner.submitted_actions();
            {
                let (open, changed) = &*gate;
                *open.lock().unwrap() = true;
                changed.notify_all();
            }
            blocked.expect("initial admission did not reach its topology query");
            (
                pending.join().unwrap(),
                direct_result.unwrap().unwrap(),
                direct_actions,
            )
        });
        assert_eq!(direct_result.state, SegmentState::Sent);
        assert_eq!(direct_actions.len(), 1);
        assert_eq!(
            direct_actions[0].1,
            NativeInputAction::PointerMovePhysical(PhysicalPoint { x: 400, y: 300 })
        );
        let error = stale.unwrap_err();
        assert_eq!(error.code, "DESKTOP_BUSY");
        assert_eq!(error.retry, "afterQuery");
        assert_eq!(desktop.inner.submitted_actions(), direct_actions);

        let retry = leases
            .handle_segment_submit(&smooth, &ctx, desktop.as_ref(), 5000)
            .unwrap();
        assert_eq!(retry.state, SegmentState::Sent);
        let actions = desktop.inner.submitted_actions();
        assert!(actions.len() >= direct_actions.len() + 5);
        for (_, action) in &actions[direct_actions.len()..] {
            let NativeInputAction::PointerMovePhysical(point) = action else {
                panic!("expected PointerMovePhysical");
            };
            assert!((400..=500).contains(&point.x) && (300..=380).contains(&point.y));
        }
        assert_eq!(desktop.inner.pointer(), PhysicalPoint { x: 500, y: 380 });
    }

    #[test]
    fn idle_held_lease_emergency_lock_revokes_clears_waiters_and_blocks_concurrent_renew() {
        use deskweave_platform_api::{
            CleanupOutcome, EmergencyState, HeldInput, LeaseState, compute_segment_payload_hash,
        };

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx_owner = make_ctx("sess-emg-idle", "ws-emg-idle");
        let ctx_waiter = make_ctx("sess-emg-waiter", "ws-emg-idle");
        let ctx_other_same_ws = make_ctx("sess-emg-other-same-ws", "ws-emg-idle");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_owner,
                scripted.as_ref(),
            )
            .unwrap();

        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-emg-idle", "targets": ["target-a"], "waitMs": 0})),
                &ctx_owner,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let kd = json!({
            "id": "emg-idle-kd",
            "title": "段间保持按键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-emg-idle-kd",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx_owner,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let stop_bg = StopSignal::new().unwrap();
        let bg_handle = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let s = stop_bg.clone();
            thread::spawn(move || {
                l.drive_expiry_loop(d.as_ref(), &s);
            })
        };

        // Subcase A1: Pure autonomous `drive_expiry_loop` revocation and cleanup with zero waiters and zero RPCs.
        let releases_before_bg = scripted.inner.released_batches().len();
        let bg_emg_gen = scripted.emergency().trigger_lock().unwrap();
        let bg_cleanup_deadline = Instant::now() + Duration::from_secs(2);
        while scripted.inner.released_batches().len() == releases_before_bg
            || leases.active_cleanup_workers() != 0
        {
            assert!(
                Instant::now() < bg_cleanup_deadline,
                "background emergency monitor did not release idle held inputs in time"
            );
            thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
        let non_owner_bg_renew_err = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx_other_same_ws,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(non_owner_bg_renew_err.code, "ACCESS_DENIED");
        let owner_bg_renew_err = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx_owner,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(owner_bg_renew_err.code, "RESOURCE_DENIED");
        let bg_status = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq.lease_id})),
                &ctx_owner,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(bg_status.state, LeaseState::Released);
        assert_eq!(bg_status.reason.as_deref(), Some("EMERGENCY_LOCKED"));
        scripted.rearm_after_local_confirmation(bg_emg_gen);
        assert_eq!(scripted.emergency().state(), EmergencyState::Armed);
        let after_bg_rearm_renew = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx_owner,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(after_bg_rearm_renew.code, "LEASE_EXPIRED");

        // Subcase A2: Wait for background cleanup and wait-queue drain before invoking any coordinator RPC.
        let acq_w = leases
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-emg-idle-waiter", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx_owner,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_w.lease_id,
                    "generation": acq_w.generation,
                    "segmentId": "seg-emg-idle-waiter-kd",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx_owner,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let waiter_handle = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = ctx_waiter;
            thread::spawn(move || {
                l.handle_lease_acquire(
                    &json_obj(json!({
                        "runId": "run-emg-waiter",
                        "targets": ["target-a"],
                        "waitMs": 5000
                    })),
                    &c,
                    d.as_ref(),
                    || false,
                    5000,
                )
            })
        };

        let queue_deadline = Instant::now() + Duration::from_secs(2);
        while leases.wait_queue_len() == 0 {
            assert!(
                Instant::now() < queue_deadline,
                "waiter did not enqueue in time"
            );
            thread::sleep(Duration::from_millis(5));
        }

        let releases_before_lock = scripted.inner.released_batches().len();
        let emg_gen = scripted.emergency().trigger_lock().unwrap();
        let cleanup_deadline = Instant::now() + Duration::from_secs(2);
        while scripted.inner.released_batches().len() == releases_before_lock
            || leases.wait_queue_len() != 0
            || leases.active_cleanup_workers() != 0
        {
            assert!(
                Instant::now() < cleanup_deadline,
                "idle emergency cleanup did not settle before RPC"
            );
            thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
        let waiter_err = waiter_handle.join().unwrap().unwrap_err();
        assert_eq!(waiter_err.code, "RESOURCE_DENIED");

        let non_owner_renew_err = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_w.lease_id, "generation": acq_w.generation})),
                &ctx_other_same_ws,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(non_owner_renew_err.code, "ACCESS_DENIED");

        let renew_err = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_w.lease_id, "generation": acq_w.generation})),
                &ctx_owner,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(renew_err.code, "RESOURCE_DENIED");

        let status = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_w.lease_id})),
                &ctx_owner,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(status.state, LeaseState::Released);
        assert_eq!(status.reason.as_deref(), Some("EMERGENCY_LOCKED"));

        scripted.rearm_after_local_confirmation(emg_gen);
        assert_eq!(scripted.emergency().state(), EmergencyState::Armed);
        let after_rearm_renew = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_w.lease_id, "generation": acq_w.generation})),
                &ctx_owner,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(after_rearm_renew.code, "LEASE_EXPIRED");

        stop_bg.trigger();
        leases.notify_all();
        bg_handle.join().unwrap();

        // Subcase B: sub-tick trigger_lock + immediate rearm without background loop still revokes idle held lease
        // and rejects any waiter woken after rearm with RESOURCE_DENIED (not SESSION_UNAVAILABLE).
        let acq_2 = leases
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-after-rearm", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx_owner,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        assert_ne!(acq_2.lease_id, acq.lease_id);
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_2.lease_id,
                    "generation": acq_2.generation,
                    "segmentId": "seg-emg-subtick-kd",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx_owner,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let waiter_rearm_handle = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let c = make_ctx("sess-emg-waiter-rearm", "ws-emg-idle");
            thread::spawn(move || {
                l.handle_lease_acquire(
                    &json_obj(json!({
                        "runId": "run-emg-waiter-rearm",
                        "targets": ["target-a"],
                        "waitMs": 5000
                    })),
                    &c,
                    d.as_ref(),
                    || false,
                    5000,
                )
            })
        };
        let queue_deadline_2 = Instant::now() + Duration::from_secs(2);
        while leases.wait_queue_len() == 0 {
            assert!(
                Instant::now() < queue_deadline_2,
                "second waiter did not enqueue in time"
            );
            thread::sleep(Duration::from_millis(5));
        }

        let releases_before_subtick = scripted.inner.released_batches().len();
        let subtick_lock_gen = scripted.emergency().trigger_lock().unwrap();
        scripted.rearm_after_local_confirmation(subtick_lock_gen);
        leases.notify_all();

        let waiter_rearm_err = waiter_rearm_handle.join().unwrap().unwrap_err();
        assert_eq!(waiter_rearm_err.code, "RESOURCE_DENIED");

        let subtick_renew_err = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_2.lease_id, "generation": acq_2.generation})),
                &ctx_owner,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(subtick_renew_err.code, "LEASE_EXPIRED");
        let status_2 =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx_owner, &acq_2.lease_id)
                .unwrap();
        assert_eq!(status_2.state, LeaseState::Released);
        assert_eq!(status_2.reason.as_deref(), Some("EMERGENCY_LOCKED"));
        assert_eq!(status_2.cleanup, CleanupOutcome::Succeeded);
        let released = scripted.inner.released_batches();
        assert_eq!(released.len(), releases_before_subtick + 1);
        assert_eq!(
            released[releases_before_subtick],
            vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );

        // Subcase C: Idle emergency lock with release failure marks Uncertain and blocks subsequent acquire after rearm.
        let acq_3 = leases
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-emg-uncertain", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx_owner,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_3.lease_id,
                    "generation": acq_3.generation,
                    "segmentId": "seg-emg-uncertain-kd",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx_owner,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        scripted.inner.set_cleanup_outcome(CleanupOutcome::Failed);
        let uncertain_lock_gen = scripted.emergency().trigger_lock().unwrap();
        let uncertain_renew_err = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_3.lease_id, "generation": acq_3.generation})),
                &ctx_owner,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(uncertain_renew_err.code, "RESOURCE_DENIED");
        let status_3 =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx_owner, &acq_3.lease_id)
                .unwrap();
        assert_eq!(status_3.state, LeaseState::Uncertain);
        assert_eq!(status_3.cleanup, CleanupOutcome::Failed);
        let origin = emergency_origin(&ctx_owner);
        let (grant, _) = leases
            .register_emergency_confirmation(
                uncertain_lock_gen,
                origin.clone(),
                EmergencyAction::Rearm,
                scripted.as_ref(),
            )
            .unwrap();
        let error = leases
            .handle_emergency_unlock(
                EmergencyUnlock {
                    action: EmergencyAction::Rearm,
                    expected_generation: uncertain_lock_gen,
                    grant: &grant,
                    origin,
                },
                scripted.as_ref(),
                &|| false,
                Instant::now() + Duration::from_secs(2),
            )
            .unwrap_err();
        assert_eq!(error.code, "RESOURCE_DENIED");
        assert_eq!(scripted.emergency().state(), EmergencyState::Locked);
        scripted.rearm_after_local_confirmation(uncertain_lock_gen);
        let after_uncertain_acq = leases
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-blocked-uncertain", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx_owner,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap_err();
        assert_eq!(after_uncertain_acq.code, "EFFECT_UNCERTAIN");

        // Subcases D/E/F on clean coordinator: paused resume emergency lock, TTL+emergency ordering, and pointer_position trigger during finalize_or_uncertain_pausing_locked.
        let (topo_2, caps_2) = macos_topology_and_caps();
        let scripted_2 = Arc::new(ScriptedDesktop::new(caps_2, Ok(topo_2)));
        scripted_2
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases_2 = Arc::new(LeaseCoordinator::new());
        leases_2.attach_desktop(Arc::clone(&scripted_2) as Arc<dyn DesktopSession>);
        let ctx_owner_2 = make_ctx("sess-emg-2-owner", "ws-emg-2");
        let ctx_other_2 = make_ctx("sess-emg-2-other", "ws-emg-2");
        leases_2
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_owner_2,
                scripted_2.as_ref(),
            )
            .unwrap();

        // Subcase D: Paused lease + trigger_lock() enforces ACCESS_DENIED / RESOURCE_DENIED on resume and stays revoked across rearm.
        let acq_d = leases_2
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-emg-paused-d", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx_owner_2,
                scripted_2.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let paused_d = leases_2
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq_d.lease_id, "generation": acq_d.generation})),
                &ctx_owner_2,
                scripted_2.as_ref(),
                5000,
            )
            .unwrap();
        let pause_id_d = paused_d.pause_snapshot.unwrap().pause_id;
        let emg_gen_d = scripted_2.emergency().trigger_lock().unwrap();
        let non_owner_resume_err = leases_2
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq_d.lease_id,
                    "generation": acq_d.generation,
                    "pauseId": pause_id_d,
                    "resumeAttemptId": "att-emg-non-owner",
                    "resumePlanHash": "a".repeat(64)
                })),
                &ctx_other_2,
                scripted_2.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(non_owner_resume_err.code, "ACCESS_DENIED");
        let owner_resume_err = leases_2
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq_d.lease_id,
                    "generation": acq_d.generation,
                    "pauseId": pause_id_d,
                    "resumeAttemptId": "att-emg-owner",
                    "resumePlanHash": "b".repeat(64)
                })),
                &ctx_owner_2,
                scripted_2.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(owner_resume_err.code, "RESOURCE_DENIED");
        scripted_2.rearm_after_local_confirmation(emg_gen_d);
        let status_d = leases_2
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_d.lease_id})),
                &ctx_owner_2,
                scripted_2.as_ref(),
            )
            .unwrap();
        assert_eq!(status_d.state, LeaseState::Released);
        assert_eq!(status_d.reason.as_deref(), Some("EMERGENCY_LOCKED"));
        let resume_after_rearm_err = leases_2
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq_d.lease_id,
                    "generation": acq_d.generation,
                    "pauseId": pause_id_d,
                    "resumeAttemptId": "att-emg-after-rearm",
                    "resumePlanHash": "c".repeat(64)
                })),
                &ctx_owner_2,
                scripted_2.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(resume_after_rearm_err.code, "LEASE_EXPIRED");

        // Subcase E: Idle lease with both trigger_lock() and 2s heartbeat TTL elapsed records EMERGENCY_LOCKED (not LEASE_EXPIRED) on segment.submit.
        let acq_e = leases_2
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-emg-ttl-e", "targets": ["target-a"], "waitMs": 0})),
                &ctx_owner_2,
                scripted_2.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let emg_gen_e = scripted_2.emergency().trigger_lock().unwrap();
        scripted_2.inner.fake_clock().advance_us(2_500_000);
        let seg_emg_err = leases_2
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_e.lease_id,
                    "generation": acq_e.generation,
                    "segmentId": "seg-emg-before-ttl",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx_owner_2,
                scripted_2.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(seg_emg_err.code, "RESOURCE_DENIED");
        let status_e = leases_2
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_e.lease_id})),
                &ctx_owner_2,
                scripted_2.as_ref(),
            )
            .unwrap();
        assert_eq!(status_e.state, LeaseState::Released);
        assert_eq!(status_e.reason.as_deref(), Some("EMERGENCY_LOCKED"));
        scripted_2.rearm_after_local_confirmation(emg_gen_e);

        // Subcase F: Emergency lock triggered inside pointer_position during in-flight pause revokes EMERGENCY_LOCKED rather than wedging Uncertain.
        let acq_f = leases_2
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-emg-ptr-pause-f", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx_owner_2,
                scripted_2.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let (entered_rx, release_tx) = scripted_2.gate_submit_on(1);
        let seg_handle_f = {
            let l = Arc::clone(&leases_2);
            let d = Arc::clone(&scripted_2);
            let c = ctx_owner_2.clone();
            let lid = acq_f.lease_id.clone();
            let lease_gen = acq_f.generation;
            let op = kd.clone();
            let ph = h_kd.clone();
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lease_gen,
                        "segmentId": "seg-emg-ptr-pause",
                        "payloadHash": ph,
                        "targetToken": "target-a",
                        "operation": op
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("gated segment did not enter submit");
        let pause_handle_f = {
            let l = Arc::clone(&leases_2);
            let d = Arc::clone(&scripted_2);
            let c = ctx_owner_2.clone();
            let lid = acq_f.lease_id.clone();
            let lease_gen = acq_f.generation;
            thread::spawn(move || {
                l.handle_lease_pause(
                    &json_obj(json!({"leaseId": lid, "generation": lease_gen})),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        let pausing_deadline = Instant::now() + Duration::from_secs(2);
        while leases_2
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_f.lease_id})),
                &ctx_owner_2,
                scripted_2.as_ref(),
            )
            .unwrap()
            .state
            != LeaseState::Pausing
        {
            assert!(
                Instant::now() < pausing_deadline,
                "lease did not enter Pausing state before release"
            );
            thread::sleep(Duration::from_millis(5));
        }
        scripted_2.set_trigger_emergency_on_pointer(true);
        release_tx.send(()).unwrap();
        let _ = seg_handle_f.join().unwrap().unwrap();
        let pause_err_f = pause_handle_f.join().unwrap().unwrap_err();
        assert_eq!(pause_err_f.code, "RESOURCE_DENIED");
        let status_f = wait_for_lease_cleanup(
            &leases_2,
            scripted_2.as_ref(),
            &ctx_owner_2,
            &acq_f.lease_id,
        )
        .unwrap();
        assert_eq!(status_f.state, LeaseState::Released);
        assert_eq!(status_f.reason.as_deref(), Some("EMERGENCY_LOCKED"));
        let emg_gen_f = scripted_2.emergency().generation();
        scripted_2.rearm_after_local_confirmation(emg_gen_f);
        let acq_after_f = leases_2
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-after-ptr-emg", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx_owner_2,
                scripted_2.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        leases_2
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_after_f.lease_id,
                    "generation": acq_after_f.generation,
                    "reason": "finished"
                })),
                &ctx_owner_2,
                scripted_2.as_ref(),
                5000,
            )
            .unwrap();

        // Subcase G: Emergency lock inside finalize_pause_locked via suspend_segment_on_pause_locked (dispatched_count == 0, held_inputs non-empty) revokes EMERGENCY_LOCKED instead of wedging Uncertain.
        let acq_g = leases_2
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-emg-suspend-zero-g", "targets": ["target-a"], "waitMs": 0})),
                &ctx_owner_2,
                scripted_2.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        leases_2
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_g.lease_id,
                    "generation": acq_g.generation,
                    "segmentId": "seg-emg-g-kd",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx_owner_2,
                scripted_2.as_ref(),
                5000,
            )
            .unwrap();
        let move_op_g = json!({
            "id": "slow-move-emg-g",
            "title": "未派发延迟段急停清理",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "desktopPhysical", "x": 140, "y": 90},
                "durationMs": 200_000
            },
            "on": {}
        });
        let h_move_g = compute_segment_payload_hash("target-a", &move_op_g, None).unwrap();
        let h_move_g_q = h_move_g.clone();
        let seg_handle_g = {
            let l = Arc::clone(&leases_2);
            let d = Arc::clone(&scripted_2);
            let c = ctx_owner_2.clone();
            let lid = acq_g.lease_id.clone();
            let lease_gen = acq_g.generation;
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lease_gen,
                        "segmentId": "seg-emg-g-move",
                        "payloadHash": h_move_g,
                        "targetToken": "target-a",
                        "operation": move_op_g
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        let running_deadline_g = Instant::now() + Duration::from_secs(2);
        loop {
            if let Ok(st) = leases_2.handle_segment_status(
                &json_obj(json!({"segmentId": "seg-emg-g-move", "payloadHash": h_move_g_q})),
                &ctx_owner_2,
                scripted_2.as_ref(),
            ) && st.state == deskweave_platform_api::SegmentState::Running
            {
                break;
            }
            assert!(
                Instant::now() < running_deadline_g,
                "delayed segment did not enter Running state in time"
            );
            thread::sleep(Duration::from_millis(2));
        }
        let rel_before_g = scripted_2.inner.released_batches().len();
        scripted_2.set_trigger_emergency_on_pointer(true);
        let pause_err_g = leases_2
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq_g.lease_id, "generation": acq_g.generation})),
                &ctx_owner_2,
                scripted_2.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(pause_err_g.code, "RESOURCE_DENIED");
        let seg_err_g = seg_handle_g.join().unwrap().unwrap_err();
        assert_eq!(seg_err_g.code, "RESOURCE_DENIED");
        let status_g = wait_for_lease_cleanup(
            &leases_2,
            scripted_2.as_ref(),
            &ctx_owner_2,
            &acq_g.lease_id,
        )
        .unwrap();
        assert_eq!(status_g.state, LeaseState::Released);
        assert_eq!(status_g.reason.as_deref(), Some("EMERGENCY_LOCKED"));
        assert_eq!(scripted_2.inner.released_batches().len(), rel_before_g + 1);
        assert_eq!(
            scripted_2.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
        let emg_gen_g = scripted_2.emergency().generation();
        scripted_2.rearm_after_local_confirmation(emg_gen_g);
        let acq_after_g = leases_2
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-after-suspend-zero-g", "targets": ["target-a"], "waitMs": 0})),
                &ctx_owner_2,
                scripted_2.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        leases_2
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_after_g.lease_id,
                    "generation": acq_after_g.generation,
                    "reason": "finished"
                })),
                &ctx_owner_2,
                scripted_2.as_ref(),
                5000,
            )
            .unwrap();
    }

    #[test]
    fn cross_segment_held_key_target_unfocus_and_drift_pauses_on_renew_and_monitor() {
        use deskweave_platform_api::{
            DisplayTopology, HeldInput, LeaseState, TargetStatus, compute_segment_payload_hash,
        };

        let (base_topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo.clone())));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-cross-focus", "ws-cross-focus");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();

        // Subcase A: interruptPolicy=ignore + cross-segment held ShiftLeft -> foreground switch -> lease.renew pauses & releases.
        let acq_a = leases
            .handle_lease_acquire(
                &json_obj(json!({
                    "runId": "run-focus-renew",
                    "targets": ["target-a"],
                    "waitMs": 0,
                    "interruptPolicy": "ignore"
                })),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_shift = json!({
            "id": "focus-kd-shift",
            "title": "跨段按住Shift",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_shift = compute_segment_payload_hash("target-a", &kd_shift, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "segmentId": "seg-focus-a",
                    "payloadHash": h_shift,
                    "targetToken": "target-a",
                    "operation": kd_shift
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        scripted
            .inner
            .set_target_status("target-a", TargetStatus::Unfocused);
        let renew_unfocus_err = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_a.lease_id, "generation": acq_a.generation})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(renew_unfocus_err.code, "TARGET_LOST");
        assert_eq!(renew_unfocus_err.retry, "afterQuery");
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
        let st_a = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_a.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_a.state, LeaseState::Paused);
        assert_eq!(st_a.reason.as_deref(), Some("TARGET_LOST"));
        assert_eq!(
            st_a.pause_snapshot.unwrap().held_inputs,
            vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "reason": "cancelled"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        // Subcase B: background monitor pauses & releases ControlLeft without awaiting another RPC.
        scripted
            .inner
            .set_target_status("target-a", TargetStatus::Active);
        let acq_b = leases
            .handle_lease_acquire(
                &json_obj(json!({
                    "runId": "run-focus-monitor",
                    "targets": ["target-a"],
                    "waitMs": 0,
                    "interruptPolicy": "ignore"
                })),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_ctrl = json!({
            "id": "focus-kd-ctrl",
            "title": "跨段按住Ctrl",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ControlLeft"},
            "on": {}
        });
        let h_ctrl = compute_segment_payload_hash("target-a", &kd_ctrl, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_b.lease_id,
                    "generation": acq_b.generation,
                    "segmentId": "seg-focus-b",
                    "payloadHash": h_ctrl,
                    "targetToken": "target-a",
                    "operation": kd_ctrl
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let releases_before = scripted.inner.released_batches().len();
        let stop_bg = StopSignal::new().unwrap();
        let bg_handle = {
            let l = Arc::clone(&leases);
            let d = Arc::clone(&scripted);
            let s = stop_bg.clone();
            thread::spawn(move || {
                l.drive_target_monitor_loop(d.as_ref(), &s);
            })
        };
        scripted
            .inner
            .set_target_status("target-a", TargetStatus::Unfocused);
        let release_deadline = Instant::now() + Duration::from_secs(2);
        while scripted.inner.released_batches().len() == releases_before {
            assert!(
                Instant::now() < release_deadline,
                "background monitor did not pause unfocused lease in time"
            );
            thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ControlLeft".to_owned()
            }]
        );
        let st_b = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_b.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_b.state, LeaseState::Paused);
        assert_eq!(st_b.reason.as_deref(), Some("TARGET_LOST"));
        assert_eq!(
            st_b.pause_snapshot.unwrap().held_inputs,
            vec![HeldInput::Key {
                key: "ControlLeft".to_owned()
            }]
        );
        stop_bg.trigger();
        leases.notify_all();
        bg_handle.join().unwrap();
        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_b.lease_id,
                    "generation": acq_b.generation,
                    "reason": "cancelled"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        // Subcase C: target_version drift and topology_version drift during renew pause & preserve pre-drift baseline.
        scripted
            .inner
            .set_target_status("target-a", TargetStatus::Active);
        let acq_c1 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-drift-tv", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_alt = json!({
            "id": "focus-kd-alt",
            "title": "跨段按住Alt",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "AltLeft"},
            "on": {}
        });
        let h_alt = compute_segment_payload_hash("target-a", &kd_alt, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_c1.lease_id,
                    "generation": acq_c1.generation,
                    "segmentId": "seg-focus-c1",
                    "payloadHash": h_alt,
                    "targetToken": "target-a",
                    "operation": kd_alt
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        scripted.inner.set_target_version("target-a", "2");
        let tv_err = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_c1.lease_id, "generation": acq_c1.generation})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(tv_err.code, "TARGET_LOST");
        assert_eq!(tv_err.retry, "afterQuery");
        let st_c1 = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_c1.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_c1.state, LeaseState::Paused);
        assert_eq!(st_c1.reason.as_deref(), Some("TARGET_LOST"));
        assert_eq!(st_c1.pause_snapshot.unwrap().targets[0].target_version, "1");
        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_c1.lease_id,
                    "generation": acq_c1.generation,
                    "reason": "cancelled"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        scripted.inner.set_target_version("target-a", "1");
        let acq_c2 = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-drift-topo", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_c2.lease_id,
                    "generation": acq_c2.generation,
                    "segmentId": "seg-focus-c2",
                    "payloadHash": h_alt,
                    "targetToken": "target-a",
                    "operation": kd_alt
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let expected_base_topo_ver = base_topo.version().to_string();
        let mut drifted_topo = base_topo;
        match &mut drifted_topo {
            DisplayTopology::Physical(t) => t.version += 1,
            DisplayTopology::DisplayLocal(t) => t.version += 1,
        }
        scripted.inner.set_topology(Ok(drifted_topo));
        let topo_err = leases
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_c2.lease_id, "generation": acq_c2.generation})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(topo_err.code, "TARGET_LOST");
        assert_eq!(topo_err.retry, "afterQuery");
        let st_c2 = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_c2.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_c2.state, LeaseState::Paused);
        assert_eq!(st_c2.reason.as_deref(), Some("TOPOLOGY_CHANGED"));
        assert_eq!(
            st_c2.pause_snapshot.unwrap().targets[0].topology_version,
            expected_base_topo_ver
        );

        // Subcase D: Multi-target un-held focus switch between authorized targets keeps lease Active until all bound targets lose focus or held_inputs is non-empty.
        let (topo_d, caps_d) = macos_topology_and_caps();
        let scripted_d = Arc::new(ScriptedDesktop::new(caps_d, Ok(topo_d)));
        scripted_d
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        scripted_d
            .inner
            .register_grant("grant-b", target_desc("target-b", "2099-01-01T00:00:00Z"));
        let leases_d = Arc::new(LeaseCoordinator::new());
        leases_d.attach_desktop(Arc::clone(&scripted_d) as Arc<dyn DesktopSession>);
        let ctx_d = make_ctx("sess-multi-focus", "ws-multi-focus");
        leases_d
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_d,
                scripted_d.as_ref(),
            )
            .unwrap();
        leases_d
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-b"})),
                &ctx_d,
                scripted_d.as_ref(),
            )
            .unwrap();

        let acq_d1 = leases_d
            .handle_lease_acquire(
                &json_obj(json!({
                    "runId": "run-multi-focus-1",
                    "targets": ["target-a", "target-b"],
                    "waitMs": 0,
                    "interruptPolicy": "ignore"
                })),
                &ctx_d,
                scripted_d.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let move_a = json!({
            "id": "multi-move-a",
            "title": "无按住切换焦点移动",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "desktopPhysical", "x": 110, "y": 120},
                "durationMs": 0
            },
            "on": {}
        });
        let h_move_a = compute_segment_payload_hash("target-a", &move_a, None).unwrap();
        leases_d
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_d1.lease_id,
                    "generation": acq_d1.generation,
                    "segmentId": "seg-multi-move-a",
                    "payloadHash": h_move_a,
                    "targetToken": "target-a",
                    "operation": move_a
                })),
                &ctx_d,
                scripted_d.as_ref(),
                5000,
            )
            .unwrap();

        scripted_d
            .inner
            .set_target_status("target-a", TargetStatus::Unfocused);
        let renew_ok = leases_d
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_d1.lease_id, "generation": acq_d1.generation})),
                &ctx_d,
                scripted_d.as_ref(),
            )
            .unwrap();
        assert_eq!(renew_ok.generation, acq_d1.generation);
        assert_eq!(
            leases_d
                .handle_lease_status(
                    &json_obj(json!({"leaseId": acq_d1.lease_id})),
                    &ctx_d,
                    scripted_d.as_ref(),
                )
                .unwrap()
                .state,
            LeaseState::Active
        );

        scripted_d
            .inner
            .set_target_status("target-b", TargetStatus::Unfocused);
        let renew_all_unfocused = leases_d
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_d1.lease_id, "generation": acq_d1.generation})),
                &ctx_d,
                scripted_d.as_ref(),
            )
            .unwrap_err();
        assert_eq!(renew_all_unfocused.code, "TARGET_LOST");
        let st_d1 = leases_d
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_d1.lease_id})),
                &ctx_d,
                scripted_d.as_ref(),
            )
            .unwrap();
        assert_eq!(st_d1.state, LeaseState::Paused);
        assert_eq!(st_d1.reason.as_deref(), Some("TARGET_LOST"));
        leases_d
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_d1.lease_id,
                    "generation": acq_d1.generation,
                    "reason": "cancelled"
                })),
                &ctx_d,
                scripted_d.as_ref(),
                5000,
            )
            .unwrap();

        scripted_d
            .inner
            .set_target_status("target-a", TargetStatus::Active);
        scripted_d
            .inner
            .set_target_status("target-b", TargetStatus::Active);
        let acq_d2 = leases_d
            .handle_lease_acquire(
                &json_obj(json!({
                    "runId": "run-multi-focus-2",
                    "targets": ["target-a", "target-b"],
                    "waitMs": 0,
                    "interruptPolicy": "ignore"
                })),
                &ctx_d,
                scripted_d.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        leases_d
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_d2.lease_id,
                    "generation": acq_d2.generation,
                    "segmentId": "seg-multi-kd-a",
                    "payloadHash": h_shift,
                    "targetToken": "target-a",
                    "operation": kd_shift
                })),
                &ctx_d,
                scripted_d.as_ref(),
                5000,
            )
            .unwrap();
        let rel_before_d2 = scripted_d.inner.released_batches().len();
        scripted_d
            .inner
            .set_target_status("target-a", TargetStatus::Unfocused);
        let renew_held_err = leases_d
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_d2.lease_id, "generation": acq_d2.generation})),
                &ctx_d,
                scripted_d.as_ref(),
            )
            .unwrap_err();
        assert_eq!(renew_held_err.code, "TARGET_LOST");
        let st_d2 = leases_d
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_d2.lease_id})),
                &ctx_d,
                scripted_d.as_ref(),
            )
            .unwrap();
        assert_eq!(st_d2.state, LeaseState::Paused);
        assert_eq!(st_d2.reason.as_deref(), Some("TARGET_LOST"));
        assert_eq!(scripted_d.inner.released_batches().len(), rel_before_d2 + 1);
        assert_eq!(
            scripted_d.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned()
            }]
        );
    }

    #[test]
    fn between_segment_external_pointer_move_samples_live_position_on_direct_pause() {
        use deskweave_platform_api::{
            DisplayPoint, LeaseState, PausePoint, PhysicalPoint, compute_segment_payload_hash,
        };

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));

        let leases = LeaseCoordinator::new();
        let ctx = make_ctx("sess-pause-live-ptr", "ws-pause-live-ptr");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({
                    "runId": "run-pause-live-ptr",
                    "targets": ["target-a"],
                    "waitMs": 0,
                    "interruptPolicy": "ignore"
                })),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let move_1 = json!({
            "id": "pause-ptr-move-1",
            "title": "记录初始坐标",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "desktopPhysical", "x": 120, "y": 140},
                "durationMs": 0
            },
            "on": {}
        });
        let h_1 = compute_segment_payload_hash("target-a", &move_1, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-live-1",
                    "payloadHash": h_1,
                    "targetToken": "target-a",
                    "operation": move_1
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        // Simulate external pointer movement after move_1, then directly pause.
        scripted.inner.set_pointer(PhysicalPoint { x: 520, y: 340 });
        let paused = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(paused.state, LeaseState::Paused);
        let snap = paused.pause_snapshot.unwrap();
        assert_eq!(
            snap.pointer,
            PausePoint::Physical(PhysicalPoint { x: 520, y: 340 })
        );

        let resumed = leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": snap.pause_id,
                    "resumeAttemptId": "att-live-ptr",
                    "resumePlanHash": "a".repeat(64)
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(resumed.state, LeaseState::Active);

        let move_disp = json!({
            "id": "pause-ptr-move-disp",
            "title": "切换到副屏前坐标",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "desktopPhysical", "x": 150, "y": 160},
                "durationMs": 0
            },
            "on": {}
        });
        let h_disp = compute_segment_payload_hash("target-a", &move_disp, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-live-disp",
                    "payloadHash": h_disp,
                    "targetToken": "target-a",
                    "operation": move_disp
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let disp_pt = PausePoint::Display(DisplayPoint {
            display_id: "secondary".to_owned(),
            x: 42.5,
            y: 88.25,
        });
        scripted.inner.set_pause_pointer(disp_pt.clone());
        let paused_disp = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        let snap_disp = paused_disp.pause_snapshot.unwrap();
        assert_eq!(snap_disp.pointer, disp_pt);
        leases
            .handle_lease_resume(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "pauseId": snap_disp.pause_id,
                    "resumeAttemptId": "att-live-disp",
                    "resumePlanHash": "b".repeat(64)
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        let move_2 = json!({
            "id": "pause-ptr-move-2",
            "title": "再次记录坐标",
            "action": "pointer.move",
            "params": {
                "target": "main",
                "position": {"kind": "point", "space": "desktopPhysical", "x": 200, "y": 200},
                "durationMs": 0
            },
            "on": {}
        });
        let h_2 = compute_segment_payload_hash("target-a", &move_2, None).unwrap();
        leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-live-2",
                    "payloadHash": h_2,
                    "targetToken": "target-a",
                    "operation": move_2
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        // If live pointer query fails on direct pause, do NOT reuse old ledger (200, 200).
        scripted
            .inner
            .set_pointer_error(Some(PlatformError::session_unavailable("pointer down")));
        let pause_err = leases
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(pause_err.code, "SESSION_UNAVAILABLE");

        #[cfg(not(feature = "test-authority"))]
        {
            scripted
                .inner
                .set_pointer_error(Some(PlatformError::capability_not_implemented("unimpl")));
            let pause_unimpl_err = leases
                .handle_lease_pause(
                    &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                    &ctx,
                    scripted.as_ref(),
                    5000,
                )
                .unwrap_err();
            assert_eq!(pause_unimpl_err.code, "CAPABILITY_NOT_IMPLEMENTED");
        }
    }

    #[test]
    fn pre_submit_native_target_probes_run_unlocked_and_recheck_ttl_and_rpc_deadline() {
        use deskweave_platform_api::{LeaseState, SegmentState, compute_segment_payload_hash};

        let kd = json!({
            "id": "probe-zero-kd",
            "title": "零延迟按下校验",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();

        // Subcase A: TTL consumed during drive_segment_events native probe aborts before key emit.
        let (topo_a, caps_a) = macos_topology_and_caps();
        let scripted_a = Arc::new(ScriptedDesktop::new(caps_a, Ok(topo_a)));
        scripted_a
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases_a = LeaseCoordinator::new();
        let ctx_a = make_ctx("sess-probe-ttl", "ws-probe-ttl");
        leases_a
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_a,
                scripted_a.as_ref(),
            )
            .unwrap();
        let acq_a = leases_a
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-probe-ttl", "targets": ["target-a"], "waitMs": 0})),
                &ctx_a,
                scripted_a.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        scripted_a.inner.fake_clock().advance_us(1_900_000);
        scripted_a.on_verify_call(2, |inner| {
            inner.fake_clock().advance_us(200_000);
        });
        let seg_err_a = leases_a
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "segmentId": "seg-probe-ttl",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx_a,
                scripted_a.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(seg_err_a.code, "LEASE_EXPIRED");
        assert!(scripted_a.inner.submitted_actions().is_empty());
        let st_a = leases_a
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_a.lease_id})),
                &ctx_a,
                scripted_a.as_ref(),
            )
            .unwrap();
        assert_eq!(st_a.state, LeaseState::Released);
        assert_eq!(st_a.reason.as_deref(), Some("LEASE_EXPIRED"));

        // Subcase B: Concurrent lease.renew succeeds while drive_segment_events probe is blocked unlocked.
        let (topo_b, caps_b) = macos_topology_and_caps();
        let scripted_b = Arc::new(ScriptedDesktop::new(caps_b, Ok(topo_b)));
        scripted_b
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases_b = Arc::new(LeaseCoordinator::new());
        let ctx_b = make_ctx("sess-probe-renew", "ws-probe-renew");
        leases_b
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_b,
                scripted_b.as_ref(),
            )
            .unwrap();
        let acq_b = leases_b
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-probe-renew", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx_b,
                scripted_b.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let (entered_rx, release_tx) = scripted_b.gate_verify_on(2);
        let seg_handle_b = {
            let l = Arc::clone(&leases_b);
            let d = Arc::clone(&scripted_b);
            let c = ctx_b.clone();
            let lid = acq_b.lease_id.clone();
            let lease_gen = acq_b.generation;
            let ph = h_kd.clone();
            let op = kd.clone();
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lease_gen,
                        "segmentId": "seg-probe-renew",
                        "payloadHash": ph,
                        "targetToken": "target-a",
                        "operation": op
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("drive_segment_events probe did not reach verify_target");
        scripted_b.inner.fake_clock().advance_us(1_900_000);
        let renew_b = leases_b
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_b.lease_id, "generation": acq_b.generation})),
                &ctx_b,
                scripted_b.as_ref(),
            )
            .unwrap();
        assert_eq!(renew_b.generation, acq_b.generation);
        scripted_b.inner.fake_clock().advance_us(200_000);
        release_tx.send(()).unwrap();
        let seg_res_b = seg_handle_b.join().unwrap().unwrap();
        assert_eq!(seg_res_b.state, SegmentState::Sent);
        assert_eq!(scripted_b.inner.submitted_actions().len(), 1);

        // Subcase C: RPC deadlineMs consumed during native probe fails with DEADLINE_EXCEEDED without pressing key.
        let (topo_c, caps_c) = macos_topology_and_caps();
        let scripted_c = Arc::new(ScriptedDesktop::new(caps_c, Ok(topo_c)));
        scripted_c
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases_c = LeaseCoordinator::new();
        let ctx_c = make_ctx("sess-probe-deadline", "ws-probe-deadline");
        leases_c
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_c,
                scripted_c.as_ref(),
            )
            .unwrap();
        let acq_c = leases_c
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-probe-deadline", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx_c,
                scripted_c.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        scripted_c.on_verify_call(2, |_| {
            thread::sleep(Duration::from_millis(80));
        });
        let seg_err_c = leases_c
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_c.lease_id,
                    "generation": acq_c.generation,
                    "segmentId": "seg-probe-deadline",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx_c,
                scripted_c.as_ref(),
                30,
            )
            .unwrap_err();
        assert_eq!(seg_err_c.code, "DEADLINE_EXCEEDED");
        assert!(scripted_c.inner.submitted_actions().is_empty());
    }

    #[test]
    fn segment_submit_checks_existing_baseline_before_admission_and_pauses_or_releases_on_drift() {
        use deskweave_platform_api::{
            DisplayTopology, HeldInput, LeaseState, NativeInputAction, SegmentState,
            compute_segment_payload_hash,
        };

        let make_kd = |id: &str, title: &str, key: &str| {
            json!({
                "id": id,
                "title": title,
                "action": "keyboard.down",
                "params": {"target": "main", "key": key},
                "on": {}
            })
        };

        let (base_topo, caps) = macos_topology_and_caps();
        let expected_base_topo_ver = base_topo.version().to_string();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(base_topo.clone())));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = LeaseCoordinator::new();
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
        let ctx = make_ctx("sess-baseline-drift", "ws-baseline-drift");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();

        // Subcase A: target version drift between segments pauses lease, preserves old baseline, and releases ShiftLeft without admitting KeyA.
        let acq_a = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-drift-a", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_shift = make_kd("base-kd-shift", "保持Shift", "ShiftLeft");
        let h_shift = compute_segment_payload_hash("target-a", &kd_shift, None).unwrap();
        let res_a1 = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "segmentId": "seg-drift-a1",
                    "payloadHash": h_shift,
                    "targetToken": "target-a",
                    "operation": kd_shift
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(res_a1.state, SegmentState::Sent);
        assert_eq!(scripted.inner.submitted_actions().len(), 1);
        assert!(scripted.inner.released_batches().is_empty());

        scripted.inner.set_target_version("target-a", "2");
        let kd_a = make_kd("base-kd-a", "目标版本漂移阻断", "KeyA");
        let h_a = compute_segment_payload_hash("target-a", &kd_a, None).unwrap();
        let err_a2 = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "segmentId": "seg-drift-a2",
                    "payloadHash": h_a,
                    "targetToken": "target-a",
                    "operation": kd_a
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(err_a2.code, "TARGET_LOST");
        assert_eq!(err_a2.retry, "afterQuery");
        let _settled_a =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq_a.lease_id).unwrap();
        let actions_a = scripted.inner.submitted_actions();
        assert_eq!(actions_a.len(), 1);
        assert!(
            !actions_a
                .iter()
                .any(|(_, act)| matches!(act, NativeInputAction::KeyDown(k) if k == "KeyA"))
        );
        assert_eq!(
            scripted.inner.released_batches(),
            vec![vec![HeldInput::Key {
                key: "ShiftLeft".to_owned(),
            }]]
        );
        let st_a = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_a.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_a.state, LeaseState::Paused);
        assert_eq!(st_a.reason.as_deref(), Some("TARGET_LOST"));
        let snap_a = st_a.pause_snapshot.unwrap();
        assert_eq!(
            snap_a.held_inputs,
            vec![HeldInput::Key {
                key: "ShiftLeft".to_owned(),
            }]
        );
        assert_eq!(snap_a.targets[0].target_version, "1");
        let seg_st_a2 = leases
            .handle_segment_status(
                &json_obj(json!({"segmentId": "seg-drift-a2", "payloadHash": h_a})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(seg_st_a2.code, "INVALID_ARGUMENT");
        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "reason": "cancelled"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        // Subcase B: topology version drift between segments pauses lease with TOPOLOGY_CHANGED and preserves old baseline.
        scripted.inner.set_target_version("target-a", "1");
        let acq_b = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-drift-b", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_ctrl = make_kd("base-kd-ctrl", "保持Ctrl", "ControlLeft");
        let h_ctrl = compute_segment_payload_hash("target-a", &kd_ctrl, None).unwrap();
        let res_b1 = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_b.lease_id,
                    "generation": acq_b.generation,
                    "segmentId": "seg-drift-b1",
                    "payloadHash": h_ctrl,
                    "targetToken": "target-a",
                    "operation": kd_ctrl
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(res_b1.state, SegmentState::Sent);
        assert_eq!(scripted.inner.submitted_actions().len(), 2);

        let mut drifted_topo = base_topo.clone();
        match &mut drifted_topo {
            DisplayTopology::Physical(t) => t.version += 1,
            DisplayTopology::DisplayLocal(t) => t.version += 1,
        }
        scripted.inner.set_topology(Ok(drifted_topo));
        let kd_b = make_kd("base-kd-b", "拓扑版本漂移阻断", "KeyB");
        let h_b = compute_segment_payload_hash("target-a", &kd_b, None).unwrap();
        let err_b2 = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_b.lease_id,
                    "generation": acq_b.generation,
                    "segmentId": "seg-drift-b2",
                    "payloadHash": h_b,
                    "targetToken": "target-a",
                    "operation": kd_b
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(err_b2.code, "TARGET_LOST");
        assert_eq!(err_b2.retry, "afterQuery");
        let _settled_b =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq_b.lease_id).unwrap();
        let actions_b = scripted.inner.submitted_actions();
        assert_eq!(actions_b.len(), 2);
        assert!(
            !actions_b
                .iter()
                .any(|(_, act)| matches!(act, NativeInputAction::KeyDown(k) if k == "KeyB"))
        );
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ControlLeft".to_owned(),
            }]
        );
        let st_b = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_b.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_b.state, LeaseState::Paused);
        assert_eq!(st_b.reason.as_deref(), Some("TOPOLOGY_CHANGED"));
        assert_eq!(
            st_b.pause_snapshot.unwrap().targets[0].topology_version,
            expected_base_topo_ver
        );
        let seg_st_b2 = leases
            .handle_segment_status(
                &json_obj(json!({"segmentId": "seg-drift-b2", "payloadHash": h_b})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(seg_st_b2.code, "INVALID_ARGUMENT");
        leases
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_b.lease_id,
                    "generation": acq_b.generation,
                    "reason": "cancelled"
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();

        // Subcase C: drift fallback revokes lease and cleans held AltLeft when pause snapshot fails.
        scripted.inner.set_topology(Ok(base_topo));
        let acq_c = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-drift-c", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_alt = make_kd("base-kd-alt", "保持Alt", "AltLeft");
        let h_alt = compute_segment_payload_hash("target-a", &kd_alt, None).unwrap();
        let res_c1 = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_c.lease_id,
                    "generation": acq_c.generation,
                    "segmentId": "seg-drift-c1",
                    "payloadHash": h_alt,
                    "targetToken": "target-a",
                    "operation": kd_alt
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(res_c1.state, SegmentState::Sent);
        assert_eq!(scripted.inner.submitted_actions().len(), 3);

        scripted.inner.set_target_version("target-a", "3");
        scripted.set_pointer_override(Some(Err(PlatformError::session_unavailable("ptr-down"))));
        let kd_c = make_kd("base-kd-c", "暂停失败回退释放", "KeyC");
        let h_c = compute_segment_payload_hash("target-a", &kd_c, None).unwrap();
        let err_c2 = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_c.lease_id,
                    "generation": acq_c.generation,
                    "segmentId": "seg-drift-c2",
                    "payloadHash": h_c,
                    "targetToken": "target-a",
                    "operation": kd_c
                })),
                &ctx,
                scripted.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(err_c2.code, "TARGET_LOST");
        assert_eq!(err_c2.retry, "afterQuery");
        let _settled_c =
            wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &acq_c.lease_id).unwrap();
        let actions_c = scripted.inner.submitted_actions();
        assert_eq!(actions_c.len(), 3);
        assert!(
            !actions_c
                .iter()
                .any(|(_, act)| matches!(act, NativeInputAction::KeyDown(k) if k == "KeyC"))
        );
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "AltLeft".to_owned(),
            }]
        );
        let st_c = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_c.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st_c.state, LeaseState::Released);
        assert_eq!(st_c.reason.as_deref(), Some("TARGET_LOST"));
    }

    #[test]
    fn stale_target_probes_across_pause_and_resume_are_discarded() {
        use deskweave_platform_api::{
            HeldInput, LeaseAcquireResult, LeaseState, SegmentState, TargetStatus,
            compute_segment_payload_hash,
        };

        let make_kd = |id: &str, title: &str, key: &str| {
            json!({
                "id": id,
                "title": title,
                "action": "keyboard.down",
                "params": {"target": "main", "key": key},
                "on": {}
            })
        };

        let setup_lease = |suffix: &str, key: &str, run_id: &str, seg_id: &str| {
            let (topo, caps) = macos_topology_and_caps();
            let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
            scripted
                .inner
                .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
            let leases = Arc::new(LeaseCoordinator::new());
            leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
            let ctx = make_ctx(
                &format!("sess-stale-{suffix}"),
                &format!("ws-stale-{suffix}"),
            );
            leases
                .handle_target_bind(
                    &json_obj(json!({"selectionGrant": "grant-a"})),
                    &ctx,
                    scripted.as_ref(),
                )
                .unwrap();
            let acq = leases
                .handle_lease_acquire(
                    &json_obj(json!({"runId": run_id, "targets": ["target-a"], "waitMs": 0})),
                    &ctx,
                    scripted.as_ref(),
                    || false,
                    5000,
                )
                .unwrap();
            let op_kd = make_kd(&format!("kd-{suffix}"), "保持按键", key);
            let h_kd = compute_segment_payload_hash("target-a", &op_kd, None).unwrap();
            let seg_res = leases
                .handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": acq.lease_id,
                        "generation": acq.generation,
                        "segmentId": seg_id,
                        "payloadHash": h_kd,
                        "targetToken": "target-a",
                        "operation": op_kd
                    })),
                    &ctx,
                    scripted.as_ref(),
                    5000,
                )
                .unwrap();
            assert_eq!(seg_res.state, SegmentState::Sent);
            assert!(scripted.inner.released_batches().is_empty());
            (scripted, leases, ctx, acq)
        };

        let pause_and_resume = |leases: &LeaseCoordinator,
                                scripted: &ScriptedDesktop,
                                ctx: &SessionContext,
                                acq: &LeaseAcquireResult,
                                grant_id: &str,
                                att_id: &str,
                                plan_ch: &str| {
            let paused = leases
                .handle_lease_pause(
                    &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                    ctx,
                    scripted,
                    5000,
                )
                .unwrap();
            assert_eq!(paused.state, LeaseState::Paused);
            let snap = paused.pause_snapshot.unwrap();
            let plan_hash = plan_ch.repeat(64);
            leases
                .register_confirmation(
                    grant_id,
                    crate::lease::RegisteredConfirmation {
                        owner_workspace: ctx.workspace_id.clone(),
                        lease_id: acq.lease_id.clone(),
                        pause_id: snap.pause_id.clone(),
                        agent_epoch: ctx.agent_epoch.clone(),
                        generation: acq.generation,
                        checkpoint_hash: snap.checkpoint_hash,
                        resume_plan_hash: plan_hash.clone(),
                        restore_target_token: Some("target-a".to_owned()),
                        pointer_to_restore: None,
                        expires_at_us: u64::MAX,
                    },
                )
                .unwrap();
            let resumed = leases
                .handle_lease_resume(
                    &json_obj(json!({
                        "leaseId": acq.lease_id,
                        "generation": acq.generation,
                        "pauseId": snap.pause_id,
                        "resumeAttemptId": att_id,
                        "resumePlanHash": plan_hash,
                        "confirmationGrant": grant_id
                    })),
                    ctx,
                    scripted,
                    5000,
                )
                .unwrap();
            assert_eq!(resumed.state, LeaseState::Active);
        };

        // Subcase A: Background monitor probe overlapping pause + resume is discarded.
        let (scripted_a, leases_a, ctx_a, acq_a) =
            setup_lease("bg", "ShiftLeft", "run-stale-bg", "seg-stale-bg-kd");
        let (entered1_rx, release1_tx) = scripted_a.gate_verify_on(1);
        let stop_bg = StopSignal::new().unwrap();
        let bg_handle = {
            let l = Arc::clone(&leases_a);
            let d = Arc::clone(&scripted_a);
            let s = stop_bg.clone();
            thread::spawn(move || {
                l.drive_target_monitor_loop(d.as_ref(), &s);
            })
        };
        entered1_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("background monitor probe did not enter verify_target");
        pause_and_resume(
            &leases_a,
            scripted_a.as_ref(),
            &ctx_a,
            &acq_a,
            "grant-stale-a",
            "att-stale-a",
            "a",
        );
        assert_eq!(scripted_a.inner.released_batches().len(), 1);
        scripted_a.push_verify_outcome(Ok(TargetStatus::Unfocused));
        let (entered2_rx, release2_tx) = scripted_a.gate_verify_on(1);
        release1_tx.send(()).unwrap();
        entered2_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("background monitor did not advance past discarded stale probe");
        let st_a = leases_a
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_a.lease_id})),
                &ctx_a,
                scripted_a.as_ref(),
            )
            .unwrap();
        assert_eq!(st_a.state, LeaseState::Active);
        assert_eq!(
            scripted_a.inner.released_batches(),
            vec![vec![HeldInput::Key {
                key: "ShiftLeft".to_owned(),
            }]]
        );
        stop_bg.trigger();
        leases_a.notify_all();
        release2_tx.send(()).unwrap();
        bg_handle.join().unwrap();
        leases_a
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "reason": "cancelled"
                })),
                &ctx_a,
                scripted_a.as_ref(),
                5000,
            )
            .unwrap();

        // Subcase B: Unlocked handle_lease_renew probe overlapping pause + resume is discarded.
        let (scripted_b, leases_b, ctx_b, acq_b) = setup_lease(
            "renew",
            "ControlLeft",
            "run-stale-renew",
            "seg-stale-renew-kd",
        );
        let (entered_r, release_r) = scripted_b.gate_verify_on(1);
        let renew_handle = {
            let l = Arc::clone(&leases_b);
            let d = Arc::clone(&scripted_b);
            let c = ctx_b.clone();
            let lid = acq_b.lease_id.clone();
            let lgen = acq_b.generation;
            thread::spawn(move || {
                l.handle_lease_renew(
                    &json_obj(json!({"leaseId": lid, "generation": lgen})),
                    &c,
                    d.as_ref(),
                )
            })
        };
        entered_r
            .recv_timeout(Duration::from_secs(2))
            .expect("renew probe did not enter verify_target");
        pause_and_resume(
            &leases_b,
            scripted_b.as_ref(),
            &ctx_b,
            &acq_b,
            "grant-stale-b",
            "att-stale-b",
            "b",
        );
        let releases_after_resume_b = scripted_b.inner.released_batches().len();
        scripted_b.push_verify_outcome(Ok(TargetStatus::Unfocused));
        release_r.send(()).unwrap();
        let renew_res = renew_handle.join().unwrap();
        assert!(renew_res.is_ok());
        let st_b = leases_b
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_b.lease_id})),
                &ctx_b,
                scripted_b.as_ref(),
            )
            .unwrap();
        assert_eq!(st_b.state, LeaseState::Active);
        assert_eq!(
            scripted_b.inner.released_batches().len(),
            releases_after_resume_b
        );
        leases_b
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_b.lease_id,
                    "generation": acq_b.generation,
                    "reason": "cancelled"
                })),
                &ctx_b,
                scripted_b.as_ref(),
                5000,
            )
            .unwrap();

        // Subcase C: Unlocked handle_segment_submit probe overlapping pause + resume is rejected without mutating held state.
        let (scripted_c, leases_c, ctx_c, acq_c) =
            setup_lease("submit", "AltLeft", "run-stale-submit", "seg-stale-sub-kd");
        let kd_a = make_kd("kd-stale-a", "暂停恢复期间入段拒收", "KeyA");
        let h_a = compute_segment_payload_hash("target-a", &kd_a, None).unwrap();
        let (entered_s, release_s) = scripted_c.gate_verify_on(1);
        let submit_handle = {
            let l = Arc::clone(&leases_c);
            let d = Arc::clone(&scripted_c);
            let c = ctx_c.clone();
            let lid = acq_c.lease_id.clone();
            let lgen = acq_c.generation;
            let op = kd_a.clone();
            let ph = h_a.clone();
            thread::spawn(move || {
                l.handle_segment_submit(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lgen,
                        "segmentId": "seg-stale-sub-a",
                        "payloadHash": ph,
                        "targetToken": "target-a",
                        "operation": op
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered_s
            .recv_timeout(Duration::from_secs(2))
            .expect("segment admission probe did not enter verify_target");
        pause_and_resume(
            &leases_c,
            scripted_c.as_ref(),
            &ctx_c,
            &acq_c,
            "grant-stale-c",
            "att-stale-c",
            "c",
        );
        let releases_after_resume_c = scripted_c.inner.released_batches().len();
        let actions_after_resume_c = scripted_c.inner.submitted_actions().len();
        scripted_c.push_verify_outcome(Ok(TargetStatus::Unfocused));
        release_s.send(()).unwrap();
        let submit_err = submit_handle.join().unwrap().unwrap_err();
        assert_eq!(submit_err.code, "DESKTOP_BUSY");
        assert_eq!(submit_err.retry, "afterQuery");
        let st_c = leases_c
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_c.lease_id})),
                &ctx_c,
                scripted_c.as_ref(),
            )
            .unwrap();
        assert_eq!(st_c.state, LeaseState::Active);
        assert_eq!(
            scripted_c.inner.released_batches().len(),
            releases_after_resume_c
        );
        assert_eq!(
            scripted_c.inner.submitted_actions().len(),
            actions_after_resume_c
        );
    }

    #[test]
    fn target_auth_expiry_during_unlocked_native_probes_blocks_dispatch_and_renew_and_monitor() {
        use std::time::{SystemTime, UNIX_EPOCH};

        use deskweave_platform_api::{
            HeldInput, LeaseState, SegmentState, compute_segment_payload_hash, format_utc_timestamp,
        };

        fn now_utc_secs() -> i64 {
            i64::try_from(
                SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .unwrap()
                    .as_secs(),
            )
            .unwrap()
        }
        fn wait_until_utc(target_secs: i64) {
            while now_utc_secs() < target_secs {
                thread::sleep(Duration::from_millis(20));
            }
        }
        let make_kd = |id: &str, title: &str, key: &str| {
            json!({
                "id": id,
                "title": title,
                "action": "keyboard.down",
                "params": {"target": "main", "key": key},
                "on": {}
            })
        };

        // Subcase A: target authorization expires during unlocked drive_segment_events probe (#2).
        let (topo_a, caps_a) = macos_topology_and_caps();
        let scripted_a = Arc::new(ScriptedDesktop::new(caps_a, Ok(topo_a)));
        let exp_secs_a = now_utc_secs() + 2;
        scripted_a.inner.register_grant(
            "grant-a",
            target_desc("target-a", &format_utc_timestamp(exp_secs_a)),
        );
        let leases_a = LeaseCoordinator::new();
        leases_a.attach_desktop(Arc::clone(&scripted_a) as Arc<dyn DesktopSession>);
        let ctx_a = make_ctx("sess-exp-sub", "ws-exp-sub");
        leases_a
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_a,
                scripted_a.as_ref(),
            )
            .unwrap();
        let acq_a = leases_a
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-exp-sub", "targets": ["target-a"], "waitMs": 0})),
                &ctx_a,
                scripted_a.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        scripted_a.on_verify_call(2, move |_| {
            wait_until_utc(exp_secs_a);
        });
        let kd_shift = make_kd("exp-kd-shift", "过期探测不派发", "ShiftLeft");
        let h_shift = compute_segment_payload_hash("target-a", &kd_shift, None).unwrap();
        let err_a = leases_a
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "segmentId": "seg-exp-sub",
                    "payloadHash": h_shift,
                    "targetToken": "target-a",
                    "operation": kd_shift
                })),
                &ctx_a,
                scripted_a.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(err_a.code, "TARGET_LOST");
        assert!(scripted_a.inner.submitted_actions().is_empty());
        let seg_st_a = leases_a
            .handle_segment_status(
                &json_obj(json!({"segmentId": "seg-exp-sub", "payloadHash": h_shift})),
                &ctx_a,
                scripted_a.as_ref(),
            )
            .unwrap_err();
        assert_eq!(seg_st_a.code, "INVALID_ARGUMENT");

        // Subcase B: target authorization expires during unlocked handle_lease_renew probe (#1).
        let (topo_b, caps_b) = macos_topology_and_caps();
        let scripted_b = Arc::new(ScriptedDesktop::new(caps_b, Ok(topo_b)));
        let exp_secs_b = now_utc_secs() + 2;
        scripted_b.inner.register_grant(
            "grant-b",
            target_desc("target-a", &format_utc_timestamp(exp_secs_b)),
        );
        let leases_b = LeaseCoordinator::new();
        leases_b.attach_desktop(Arc::clone(&scripted_b) as Arc<dyn DesktopSession>);
        let ctx_b = make_ctx("sess-exp-renew", "ws-exp-renew");
        leases_b
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-b"})),
                &ctx_b,
                scripted_b.as_ref(),
            )
            .unwrap();
        let acq_b = leases_b
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-exp-renew", "targets": ["target-a"], "waitMs": 0})),
                &ctx_b,
                scripted_b.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_ctrl = make_kd("exp-kd-ctrl", "续期过期保持键", "ControlLeft");
        let h_ctrl = compute_segment_payload_hash("target-a", &kd_ctrl, None).unwrap();
        let sent_b = leases_b
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_b.lease_id,
                    "generation": acq_b.generation,
                    "segmentId": "seg-exp-renew-kd",
                    "payloadHash": h_ctrl,
                    "targetToken": "target-a",
                    "operation": kd_ctrl
                })),
                &ctx_b,
                scripted_b.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(sent_b.state, SegmentState::Sent);
        scripted_b.on_verify_call(1, move |_| {
            wait_until_utc(exp_secs_b);
        });
        let renew_err = leases_b
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_b.lease_id, "generation": acq_b.generation})),
                &ctx_b,
                scripted_b.as_ref(),
            )
            .unwrap_err();
        assert_eq!(renew_err.code, "TARGET_LOST");
        assert_eq!(renew_err.retry, "afterQuery");
        let st_b = leases_b
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_b.lease_id})),
                &ctx_b,
                scripted_b.as_ref(),
            )
            .unwrap();
        assert_eq!(st_b.state, LeaseState::Paused);
        assert_eq!(st_b.reason.as_deref(), Some("TARGET_LOST"));
        assert_eq!(
            scripted_b.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ControlLeft".to_owned(),
            }]
        );

        // Subcase C: target authorization expires during unlocked background monitor probe (#1).
        let (topo_c, caps_c) = macos_topology_and_caps();
        let scripted_c = Arc::new(ScriptedDesktop::new(caps_c, Ok(topo_c)));
        let exp_secs_c = now_utc_secs() + 2;
        scripted_c.inner.register_grant(
            "grant-c",
            target_desc("target-a", &format_utc_timestamp(exp_secs_c)),
        );
        let leases_c = Arc::new(LeaseCoordinator::new());
        leases_c.attach_desktop(Arc::clone(&scripted_c) as Arc<dyn DesktopSession>);
        let ctx_c = make_ctx("sess-exp-mon", "ws-exp-mon");
        leases_c
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-c"})),
                &ctx_c,
                scripted_c.as_ref(),
            )
            .unwrap();
        let acq_c = leases_c
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-exp-mon", "targets": ["target-a"], "waitMs": 0})),
                &ctx_c,
                scripted_c.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_alt = make_kd("exp-kd-alt", "巡检过期保持键", "AltLeft");
        let h_alt = compute_segment_payload_hash("target-a", &kd_alt, None).unwrap();
        let sent_c = leases_c
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_c.lease_id,
                    "generation": acq_c.generation,
                    "segmentId": "seg-exp-mon-kd",
                    "payloadHash": h_alt,
                    "targetToken": "target-a",
                    "operation": kd_alt
                })),
                &ctx_c,
                scripted_c.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(sent_c.state, SegmentState::Sent);
        scripted_c.on_verify_call(1, move |_| {
            wait_until_utc(exp_secs_c);
        });
        let stop_bg = StopSignal::new().unwrap();
        let bg_handle = {
            let l = Arc::clone(&leases_c);
            let d = Arc::clone(&scripted_c);
            let s = stop_bg.clone();
            thread::spawn(move || {
                l.drive_target_monitor_loop(d.as_ref(), &s);
            })
        };
        let wait_deadline = Instant::now() + Duration::from_secs(4);
        while scripted_c.inner.released_batches().is_empty() {
            assert!(
                Instant::now() < wait_deadline,
                "background monitor did not pause and release held key on post-probe expiry"
            );
            thread::sleep(Duration::from_millis(10));
        }
        assert_eq!(
            scripted_c.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "AltLeft".to_owned(),
            }]
        );
        let st_c = leases_c
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_c.lease_id})),
                &ctx_c,
                scripted_c.as_ref(),
            )
            .unwrap();
        assert_eq!(st_c.state, LeaseState::Paused);
        assert_eq!(st_c.reason.as_deref(), Some("TARGET_LOST"));
        stop_bg.trigger();
        leases_c.notify_all();
        bg_handle.join().unwrap();
    }

    #[test]
    fn segment_submit_deadline_exhausted_during_expansion_returns_deadline_exceeded_without_dispatch()
     {
        use deskweave_platform_api::{LeaseState, compute_segment_payload_hash};

        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = LeaseCoordinator::new();
        let ctx = make_ctx("sess-expand-dl", "ws-expand-dl");
        leases
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-expand-dl", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        leases.set_after_expand_hook(|| {
            thread::sleep(Duration::from_millis(40));
        });
        let kd = json!({
            "id": "expand-dl-kd",
            "title": "展开超时不派发",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "KeyA"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
        let err = leases
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq.lease_id,
                    "generation": acq.generation,
                    "segmentId": "seg-expand-dl",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd
                })),
                &ctx,
                scripted.as_ref(),
                20,
            )
            .unwrap_err();
        assert_eq!(err.code, "DEADLINE_EXCEEDED");
        assert_eq!(err.retry, "afterQuery");
        assert!(scripted.inner.submitted_actions().is_empty());

        let seg_st = leases
            .handle_segment_status(
                &json_obj(json!({"segmentId": "seg-expand-dl", "payloadHash": h_kd})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap_err();
        assert_eq!(seg_st.code, "INVALID_ARGUMENT");

        let st = leases
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq.lease_id})),
                &ctx,
                scripted.as_ref(),
            )
            .unwrap();
        assert_eq!(st.state, LeaseState::Active);
    }

    #[test]
    fn lease_acquire_target_probes_run_outside_coordinator_mutex_and_after_busy_checks() {
        use deskweave_platform_api::{HeldInput, LeaseState, compute_segment_payload_hash};

        // Subcase A: busy waitMs=0 and queued waitMs>0 do not invoke verify_target while occupied;
        // owner renew and expiry loop continue unobstructed and hand off after expiry.
        let (topo_a, caps_a) = macos_topology_and_caps();
        let scripted_a = Arc::new(ScriptedDesktop::new(caps_a, Ok(topo_a)));
        scripted_a
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        scripted_a
            .inner
            .register_grant("grant-b", target_desc("target-b", "2099-01-01T00:00:00Z"));
        let leases_a = Arc::new(LeaseCoordinator::new());
        leases_a.attach_desktop(Arc::clone(&scripted_a) as Arc<dyn DesktopSession>);
        let ctx_a = make_ctx("sess-acq-a", "ws-acq-a");
        let ctx_b = make_ctx("sess-acq-b", "ws-acq-b");
        leases_a
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_a,
                scripted_a.as_ref(),
            )
            .unwrap();
        leases_a
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-b"})),
                &ctx_b,
                scripted_a.as_ref(),
            )
            .unwrap();
        let acq_a = leases_a
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-acq-a", "targets": ["target-a"], "waitMs": 0})),
                &ctx_a,
                scripted_a.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_shift = json!({
            "id": "acq-a-kd",
            "title": "占位保持键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_shift = compute_segment_payload_hash("target-a", &kd_shift, None).unwrap();
        leases_a
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "segmentId": "seg-acq-a-kd",
                    "payloadHash": h_shift,
                    "targetToken": "target-a",
                    "operation": kd_shift
                })),
                &ctx_a,
                scripted_a.as_ref(),
                5000,
            )
            .unwrap();

        let verify_before_busy = *scripted_a.verify_count.lock().unwrap();
        let busy_err = leases_a
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-acq-b-0", "targets": ["target-b"], "waitMs": 0})),
                &ctx_b,
                scripted_a.as_ref(),
                || false,
                5000,
            )
            .unwrap_err();
        assert_eq!(busy_err.code, "DESKTOP_BUSY");
        assert_eq!(*scripted_a.verify_count.lock().unwrap(), verify_before_busy);

        let waiter_handle = {
            let l = Arc::clone(&leases_a);
            let d = Arc::clone(&scripted_a);
            let c = ctx_b.clone();
            thread::spawn(move || {
                l.handle_lease_acquire(
                    &json_obj(
                        json!({"runId": "run-acq-b-wait", "targets": ["target-b"], "waitMs": 5000}),
                    ),
                    &c,
                    d.as_ref(),
                    || false,
                    5000,
                )
            })
        };
        while leases_a.wait_queue_len() < 1 {
            thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(*scripted_a.verify_count.lock().unwrap(), verify_before_busy);

        leases_a
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_a.lease_id, "generation": acq_a.generation})),
                &ctx_a,
                scripted_a.as_ref(),
            )
            .unwrap();

        let stop_bg = StopSignal::new().unwrap();
        let bg_handle = {
            let l = Arc::clone(&leases_a);
            let d = Arc::clone(&scripted_a);
            let s = stop_bg.clone();
            thread::spawn(move || {
                l.drive_expiry_loop(d.as_ref(), &s);
            })
        };
        scripted_a
            .inner
            .fake_clock()
            .advance_us(crate::lease::LEASE_TTL_US + 5_000);
        leases_a.notify_all();

        let acq_b = waiter_handle.join().unwrap().unwrap();
        assert!(acq_b.generation > acq_a.generation);
        let _settled_a =
            wait_for_lease_cleanup(&leases_a, scripted_a.as_ref(), &ctx_a, &acq_a.lease_id)
                .unwrap();
        assert_eq!(
            scripted_a.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned(),
            }]
        );
        stop_bg.trigger();
        leases_a.notify_all();
        bg_handle.join().unwrap();

        // Subcase B: acquisition target probe runs outside the coordinator mutex while
        // `acquiring_lease` protects exclusivity against concurrent acquirers and recovers cleanly.
        let (topo_b, caps_b) = macos_topology_and_caps();
        let scripted_b = Arc::new(ScriptedDesktop::new(caps_b, Ok(topo_b)));
        scripted_b
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        scripted_b
            .inner
            .register_grant("grant-b", target_desc("target-b", "2099-01-01T00:00:00Z"));
        scripted_b
            .inner
            .register_grant("grant-c", target_desc("target-c", "2099-01-01T00:00:00Z"));
        let leases_b = Arc::new(LeaseCoordinator::new());
        leases_b.attach_desktop(Arc::clone(&scripted_b) as Arc<dyn DesktopSession>);
        let ctx_b1 = make_ctx("sess-unlk-a", "ws-unlk-a");
        let ctx_b2 = make_ctx("sess-unlk-b", "ws-unlk-b");
        let ctx_b3 = make_ctx("sess-unlk-c", "ws-unlk-c");
        leases_b
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_b1,
                scripted_b.as_ref(),
            )
            .unwrap();
        leases_b
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-b"})),
                &ctx_b2,
                scripted_b.as_ref(),
            )
            .unwrap();

        let (entered_acq, release_acq) = scripted_b.gate_verify_on(1);
        let h_acq_a = {
            let l = Arc::clone(&leases_b);
            let d = Arc::clone(&scripted_b);
            let c = ctx_b1.clone();
            thread::spawn(move || {
                l.handle_lease_acquire(
                    &json_obj(json!({"runId": "run-unlk-a", "targets": ["target-a"], "waitMs": 0})),
                    &c,
                    d.as_ref(),
                    || false,
                    5000,
                )
            })
        };
        entered_acq.recv_timeout(Duration::from_secs(2)).unwrap();

        let concurrent_busy = leases_b
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-unlk-b", "targets": ["target-b"], "waitMs": 0})),
                &ctx_b2,
                scripted_b.as_ref(),
                || false,
                5000,
            )
            .unwrap_err();
        assert_eq!(concurrent_busy.code, "DESKTOP_BUSY");

        let bind_c = leases_b
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-c"})),
                &ctx_b3,
                scripted_b.as_ref(),
            )
            .unwrap();
        assert_eq!(bind_c.target_token, "target-c");

        let emg_gen = scripted_b.inner.emergency().trigger_lock().unwrap();
        release_acq.send(()).unwrap();
        let acq_a_err = h_acq_a.join().unwrap().unwrap_err();
        assert_eq!(acq_a_err.code, "RESOURCE_DENIED");

        scripted_b.rearm_after_local_confirmation(emg_gen);
        let acq_b_ok = leases_b
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-unlk-b2", "targets": ["target-b"], "waitMs": 0})),
                &ctx_b2,
                scripted_b.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        assert_eq!(acq_b_ok.run_id, "run-unlk-b2");

        // Subcase C: pre-resume probe runs outside the coordinator mutex so concurrent release
        // completes immediately and blocks stale resume from reviving the released lease.
        let (topo_c, caps_c) = macos_topology_and_caps();
        let scripted_c = Arc::new(ScriptedDesktop::new(caps_c, Ok(topo_c)));
        scripted_c
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases_c = Arc::new(LeaseCoordinator::new());
        leases_c.attach_desktop(Arc::clone(&scripted_c) as Arc<dyn DesktopSession>);
        let ctx_c = make_ctx("sess-unlk-res", "ws-unlk-res");
        leases_c
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_c,
                scripted_c.as_ref(),
            )
            .unwrap();
        let acq_c = leases_c
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-unlk-res", "targets": ["target-a"], "waitMs": 0})),
                &ctx_c,
                scripted_c.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let paused_c = leases_c
            .handle_lease_pause(
                &json_obj(json!({"leaseId": acq_c.lease_id, "generation": acq_c.generation})),
                &ctx_c,
                scripted_c.as_ref(),
                200,
            )
            .unwrap();
        let snap_c = paused_c.pause_snapshot.unwrap();

        let (entered_res, release_res) = scripted_c.gate_verify_on(1);
        let h_resume_c = {
            let l = Arc::clone(&leases_c);
            let d = Arc::clone(&scripted_c);
            let c = ctx_c.clone();
            let lid = acq_c.lease_id.clone();
            let lg = acq_c.generation;
            let pid = snap_c.pause_id.clone();
            thread::spawn(move || {
                l.handle_lease_resume(
                    &json_obj(json!({
                        "leaseId": lid,
                        "generation": lg,
                        "pauseId": pid,
                        "resumeAttemptId": "att-unlk-res",
                        "resumePlanHash": "a".repeat(64)
                    })),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered_res.recv_timeout(Duration::from_secs(2)).unwrap();

        leases_c
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_c.lease_id,
                    "generation": acq_c.generation,
                    "reason": "finished"
                })),
                &ctx_c,
                scripted_c.as_ref(),
                5000,
            )
            .unwrap();
        release_res.send(()).unwrap();
        let resume_err = h_resume_c.join().unwrap().unwrap_err();
        assert_eq!(resume_err.code, "LEASE_EXPIRED");
        let _settled_c =
            wait_for_lease_cleanup(&leases_c, scripted_c.as_ref(), &ctx_c, &acq_c.lease_id)
                .unwrap();

        let final_st = leases_c
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_c.lease_id})),
                &ctx_c,
                scripted_c.as_ref(),
            )
            .unwrap();
        assert_eq!(final_st.state, LeaseState::Released);
    }

    #[test]
    fn between_segment_pause_probes_run_outside_coordinator_mutex_and_recheck_expiry() {
        use deskweave_platform_api::{HeldInput, LeaseState, compute_segment_payload_hash};

        let make_kd = |id: &str, title: &str, key: &str| {
            json!({
                "id": id,
                "title": title,
                "action": "keyboard.down",
                "params": {"target": "main", "key": key},
                "on": {}
            })
        };

        // Subcase A: pointer probe blocked during between-segment pause does not block the expiry
        // loop or held-input cleanup past TTL, and stale pause returns LEASE_EXPIRED without refresh.
        let (topo_a, caps_a) = macos_topology_and_caps();
        let scripted_a = Arc::new(ScriptedDesktop::new(caps_a, Ok(topo_a)));
        scripted_a
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases_a = Arc::new(LeaseCoordinator::new());
        leases_a.attach_desktop(Arc::clone(&scripted_a) as Arc<dyn DesktopSession>);
        let ctx_a = make_ctx("sess-pause-unlk-a", "ws-pause-unlk-a");
        leases_a
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_a,
                scripted_a.as_ref(),
            )
            .unwrap();
        let acq_a = leases_a
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-pause-unlk-a", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx_a,
                scripted_a.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_shift = make_kd("pause-unlk-shift", "暂停探针超时释放", "ShiftLeft");
        let h_shift = compute_segment_payload_hash("target-a", &kd_shift, None).unwrap();
        leases_a
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "segmentId": "seg-pause-unlk-a",
                    "payloadHash": h_shift,
                    "targetToken": "target-a",
                    "operation": kd_shift
                })),
                &ctx_a,
                scripted_a.as_ref(),
                5000,
            )
            .unwrap();

        let (entered_a, release_a) = scripted_a.gate_pointer_on(1);
        let h_pause_a = {
            let l = Arc::clone(&leases_a);
            let d = Arc::clone(&scripted_a);
            let c = ctx_a.clone();
            let lid = acq_a.lease_id.clone();
            let lg = acq_a.generation;
            thread::spawn(move || {
                l.handle_lease_pause(
                    &json_obj(json!({"leaseId": lid, "generation": lg})),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered_a.recv_timeout(Duration::from_secs(2)).unwrap();

        let stop_bg = StopSignal::new().unwrap();
        let bg_handle = {
            let l = Arc::clone(&leases_a);
            let d = Arc::clone(&scripted_a);
            let s = stop_bg.clone();
            thread::spawn(move || {
                l.drive_expiry_loop(d.as_ref(), &s);
            })
        };
        scripted_a
            .inner
            .fake_clock()
            .advance_us(crate::lease::LEASE_TTL_US + 5_000);
        leases_a.notify_all();
        let wait_dl = Instant::now() + Duration::from_secs(2);
        while scripted_a.inner.released_batches().is_empty() {
            assert!(
                Instant::now() < wait_dl,
                "expiry loop did not revoke and release held key while pause probe ran unlocked"
            );
            thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(
            scripted_a.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned(),
            }]
        );
        stop_bg.trigger();
        leases_a.notify_all();
        bg_handle.join().unwrap();

        release_a.send(()).unwrap();
        let err_a = h_pause_a.join().unwrap().unwrap_err();
        assert_eq!(err_a.code, "LEASE_EXPIRED");
        let st_a = leases_a
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_a.lease_id})),
                &ctx_a,
                scripted_a.as_ref(),
            )
            .unwrap();
        assert_eq!(st_a.state, LeaseState::Released);
        assert_eq!(st_a.reason.as_deref(), Some("LEASE_EXPIRED"));

        // Subcase B: while pause probe is blocked outside the mutex, renew and release proceed
        // without blocking while segment.submit is rejected as DESKTOP_BUSY (`pause_probing`).
        let (topo_b, caps_b) = macos_topology_and_caps();
        let scripted_b = Arc::new(ScriptedDesktop::new(caps_b, Ok(topo_b)));
        scripted_b
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases_b = Arc::new(LeaseCoordinator::new());
        leases_b.attach_desktop(Arc::clone(&scripted_b) as Arc<dyn DesktopSession>);
        let ctx_b = make_ctx("sess-pause-unlk-b", "ws-pause-unlk-b");
        leases_b
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_b,
                scripted_b.as_ref(),
            )
            .unwrap();
        let acq_b = leases_b
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-pause-unlk-b", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx_b,
                scripted_b.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_ctrl = make_kd("pause-unlk-ctrl", "暂停探针并发续期释放", "ControlLeft");
        let h_ctrl = compute_segment_payload_hash("target-a", &kd_ctrl, None).unwrap();
        leases_b
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_b.lease_id,
                    "generation": acq_b.generation,
                    "segmentId": "seg-pause-unlk-b1",
                    "payloadHash": h_ctrl,
                    "targetToken": "target-a",
                    "operation": kd_ctrl
                })),
                &ctx_b,
                scripted_b.as_ref(),
                5000,
            )
            .unwrap();

        let (entered_b, release_b) = scripted_b.gate_pointer_on(1);
        let h_pause_b = {
            let l = Arc::clone(&leases_b);
            let d = Arc::clone(&scripted_b);
            let c = ctx_b.clone();
            let lid = acq_b.lease_id.clone();
            let lg = acq_b.generation;
            thread::spawn(move || {
                l.handle_lease_pause(
                    &json_obj(json!({"leaseId": lid, "generation": lg})),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered_b.recv_timeout(Duration::from_secs(2)).unwrap();

        leases_b
            .handle_lease_renew(
                &json_obj(json!({"leaseId": acq_b.lease_id, "generation": acq_b.generation})),
                &ctx_b,
                scripted_b.as_ref(),
            )
            .unwrap();

        let kd_extra = make_kd("pause-unlk-extra", "探测期间拒绝新段", "KeyA");
        let h_extra = compute_segment_payload_hash("target-a", &kd_extra, None).unwrap();
        let busy_sub = leases_b
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_b.lease_id,
                    "generation": acq_b.generation,
                    "segmentId": "seg-pause-unlk-b2",
                    "payloadHash": h_extra,
                    "targetToken": "target-a",
                    "operation": kd_extra
                })),
                &ctx_b,
                scripted_b.as_ref(),
                5000,
            )
            .unwrap_err();
        assert_eq!(busy_sub.code, "DESKTOP_BUSY");

        let release_result_b = leases_b
            .handle_lease_release(
                &json_obj(json!({
                    "leaseId": acq_b.lease_id,
                    "generation": acq_b.generation,
                    "reason": "cancelled"
                })),
                &ctx_b,
                scripted_b.as_ref(),
                5000,
            )
            .unwrap();
        assert_eq!(
            release_result_b.cleanup,
            deskweave_platform_api::CleanupOutcome::Pending
        );
        let settled_b =
            wait_for_lease_cleanup(&leases_b, scripted_b.as_ref(), &ctx_b, &acq_b.lease_id)
                .unwrap();
        assert_eq!(
            settled_b.cleanup,
            deskweave_platform_api::CleanupOutcome::Succeeded
        );
        assert_eq!(
            scripted_b.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ControlLeft".to_owned(),
            }]
        );
        release_b.send(()).unwrap();
        let err_b = h_pause_b.join().unwrap().unwrap_err();
        assert_eq!(err_b.code, "LEASE_EXPIRED");

        // Subcase C: even without a background expiry loop, expiring the clock mid-probe causes
        // handle_lease_pause to revoke and clean up held inputs on re-lock without refreshing TTL.
        let (topo_c, caps_c) = macos_topology_and_caps();
        let scripted_c = Arc::new(ScriptedDesktop::new(caps_c, Ok(topo_c)));
        scripted_c
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases_c = Arc::new(LeaseCoordinator::new());
        leases_c.attach_desktop(Arc::clone(&scripted_c) as Arc<dyn DesktopSession>);
        let ctx_c = make_ctx("sess-pause-unlk-c", "ws-pause-unlk-c");
        leases_c
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_c,
                scripted_c.as_ref(),
            )
            .unwrap();
        let acq_c = leases_c
            .handle_lease_acquire(
                &json_obj(
                    json!({"runId": "run-pause-unlk-c", "targets": ["target-a"], "waitMs": 0}),
                ),
                &ctx_c,
                scripted_c.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_alt = make_kd("pause-unlk-alt", "重锁复检到期", "AltLeft");
        let h_alt = compute_segment_payload_hash("target-a", &kd_alt, None).unwrap();
        leases_c
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_c.lease_id,
                    "generation": acq_c.generation,
                    "segmentId": "seg-pause-unlk-c",
                    "payloadHash": h_alt,
                    "targetToken": "target-a",
                    "operation": kd_alt
                })),
                &ctx_c,
                scripted_c.as_ref(),
                5000,
            )
            .unwrap();

        let (entered_c, release_c) = scripted_c.gate_pointer_on(1);
        let h_pause_c = {
            let l = Arc::clone(&leases_c);
            let d = Arc::clone(&scripted_c);
            let c = ctx_c.clone();
            let lid = acq_c.lease_id.clone();
            let lg = acq_c.generation;
            thread::spawn(move || {
                l.handle_lease_pause(
                    &json_obj(json!({"leaseId": lid, "generation": lg})),
                    &c,
                    d.as_ref(),
                    5000,
                )
            })
        };
        entered_c.recv_timeout(Duration::from_secs(2)).unwrap();
        scripted_c
            .inner
            .fake_clock()
            .advance_us(crate::lease::LEASE_TTL_US + 5_000);
        release_c.send(()).unwrap();

        let err_c = h_pause_c.join().unwrap().unwrap_err();
        assert_eq!(err_c.code, "LEASE_EXPIRED");
        let st_c = wait_for_lease_cleanup(&leases_c, scripted_c.as_ref(), &ctx_c, &acq_c.lease_id)
            .unwrap();
        assert_eq!(st_c.state, LeaseState::Released);
        assert_eq!(st_c.reason.as_deref(), Some("LEASE_EXPIRED"));
        assert_eq!(
            scripted_c.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "AltLeft".to_owned(),
            }]
        );
    }

    #[test]
    fn target_monitor_probe_stall_does_not_block_ttl_expiry_or_emergency_lock() {
        use deskweave_platform_api::{HeldInput, LeaseState, compute_segment_payload_hash};

        let make_kd = |id: &str, title: &str, key: &str| {
            json!({
                "id": id,
                "title": title,
                "action": "keyboard.down",
                "params": {"target": "main", "key": key},
                "on": {}
            })
        };

        // Subcase A: While target monitor's native verify_target probe stalls, drive_expiry_loop
        // still revokes the expired lease and releases held inputs automatically.
        let (topo_a, caps_a) = macos_topology_and_caps();
        let scripted_a = Arc::new(ScriptedDesktop::new(caps_a, Ok(topo_a)));
        scripted_a
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases_a = Arc::new(LeaseCoordinator::new());
        leases_a.attach_desktop(Arc::clone(&scripted_a) as Arc<dyn DesktopSession>);
        let ctx_a = make_ctx("sess-mon-ttl", "ws-mon-ttl");
        leases_a
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_a,
                scripted_a.as_ref(),
            )
            .unwrap();
        let acq_a = leases_a
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-mon-ttl", "targets": ["target-a"], "waitMs": 0})),
                &ctx_a,
                scripted_a.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_shift = make_kd("mon-ttl-kd", "监控阻塞期间超时释放", "ShiftLeft");
        let h_shift = compute_segment_payload_hash("target-a", &kd_shift, None).unwrap();
        leases_a
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_a.lease_id,
                    "generation": acq_a.generation,
                    "segmentId": "seg-mon-ttl",
                    "payloadHash": h_shift,
                    "targetToken": "target-a",
                    "operation": kd_shift
                })),
                &ctx_a,
                scripted_a.as_ref(),
                5000,
            )
            .unwrap();

        let (entered_a, release_a) = scripted_a.gate_verify_on(1);
        let stop_a = StopSignal::new().unwrap();
        let monitor_a = {
            let l = Arc::clone(&leases_a);
            let d = Arc::clone(&scripted_a);
            let s = stop_a.clone();
            thread::spawn(move || {
                l.drive_target_monitor_loop(d.as_ref(), &s);
            })
        };
        let expiry_a = {
            let l = Arc::clone(&leases_a);
            let d = Arc::clone(&scripted_a);
            let s = stop_a.clone();
            thread::spawn(move || {
                l.drive_expiry_loop(d.as_ref(), &s);
            })
        };
        entered_a
            .recv_timeout(Duration::from_secs(2))
            .expect("target monitor did not enter verify_target probe");

        scripted_a
            .inner
            .fake_clock()
            .advance_us(LEASE_TTL_US + 5_000);
        leases_a.notify_all();
        let ttl_deadline = Instant::now() + Duration::from_secs(2);
        while scripted_a.inner.released_batches().is_empty() {
            assert!(
                Instant::now() < ttl_deadline,
                "drive_expiry_loop did not revoke and release held key while monitor probe stalled"
            );
            thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(
            scripted_a.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned(),
            }]
        );
        let st_a = leases_a
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_a.lease_id})),
                &ctx_a,
                scripted_a.as_ref(),
            )
            .unwrap();
        assert_eq!(st_a.state, LeaseState::Released);
        assert_eq!(st_a.reason.as_deref(), Some("LEASE_EXPIRED"));

        stop_a.trigger();
        leases_a.notify_all();
        release_a.send(()).unwrap();
        expiry_a.join().unwrap();
        monitor_a.join().unwrap();

        // Subcase B: While target monitor's native verify_target probe stalls, drive_expiry_loop
        // still enforces emergency lock and releases held inputs immediately.
        let (topo_b, caps_b) = macos_topology_and_caps();
        let scripted_b = Arc::new(ScriptedDesktop::new(caps_b, Ok(topo_b)));
        scripted_b
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases_b = Arc::new(LeaseCoordinator::new());
        leases_b.attach_desktop(Arc::clone(&scripted_b) as Arc<dyn DesktopSession>);
        let ctx_b = make_ctx("sess-mon-emg", "ws-mon-emg");
        leases_b
            .handle_target_bind(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx_b,
                scripted_b.as_ref(),
            )
            .unwrap();
        let acq_b = leases_b
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-mon-emg", "targets": ["target-a"], "waitMs": 0})),
                &ctx_b,
                scripted_b.as_ref(),
                || false,
                5000,
            )
            .unwrap();
        let kd_ctrl = make_kd("mon-emg-kd", "监控阻塞期间急停释放", "ControlLeft");
        let h_ctrl = compute_segment_payload_hash("target-a", &kd_ctrl, None).unwrap();
        leases_b
            .handle_segment_submit(
                &json_obj(json!({
                    "leaseId": acq_b.lease_id,
                    "generation": acq_b.generation,
                    "segmentId": "seg-mon-emg",
                    "payloadHash": h_ctrl,
                    "targetToken": "target-a",
                    "operation": kd_ctrl
                })),
                &ctx_b,
                scripted_b.as_ref(),
                5000,
            )
            .unwrap();

        let (entered_b, release_b) = scripted_b.gate_verify_on(1);
        let stop_b = StopSignal::new().unwrap();
        let monitor_b = {
            let l = Arc::clone(&leases_b);
            let d = Arc::clone(&scripted_b);
            let s = stop_b.clone();
            thread::spawn(move || {
                l.drive_target_monitor_loop(d.as_ref(), &s);
            })
        };
        let expiry_b = {
            let l = Arc::clone(&leases_b);
            let d = Arc::clone(&scripted_b);
            let s = stop_b.clone();
            thread::spawn(move || {
                l.drive_expiry_loop(d.as_ref(), &s);
            })
        };
        entered_b
            .recv_timeout(Duration::from_secs(2))
            .expect("target monitor did not enter verify_target probe");

        scripted_b.emergency().trigger_lock().unwrap();
        leases_b.notify_all();
        let emg_deadline = Instant::now() + Duration::from_secs(2);
        while scripted_b.inner.released_batches().is_empty() {
            assert!(
                Instant::now() < emg_deadline,
                "drive_expiry_loop did not enforce emergency lock while monitor probe stalled"
            );
            thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(
            scripted_b.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ControlLeft".to_owned(),
            }]
        );
        let st_b = leases_b
            .handle_lease_status(
                &json_obj(json!({"leaseId": acq_b.lease_id})),
                &ctx_b,
                scripted_b.as_ref(),
            )
            .unwrap();
        assert_eq!(st_b.state, LeaseState::Released);
        assert_eq!(st_b.reason.as_deref(), Some("EMERGENCY_LOCKED"));

        stop_b.trigger();
        leases_b.notify_all();
        release_b.send(()).unwrap();
        expiry_b.join().unwrap();
        monitor_b.join().unwrap();
    }

    #[test]
    fn ipc_blocked_lease_renew_does_not_block_pause_or_release_and_enforces_bound() {
        use deskweave_platform_api::{HeldInput, compute_segment_payload_hash};

        let (server_stream, client_stream) = MemStream::pair();
        let (mut c_reader, mut c_writer) = client_stream.split().unwrap();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let ctx = initial_ctx();
        let server_thread = {
            let ctx_s = ctx.clone();
            let d = Arc::clone(&scripted) as Arc<dyn DesktopSession>;
            let s = stop.clone();
            thread::spawn(move || serve_session(server_stream, &ctx_s, d, FRAME_READ_TIMEOUT, &s))
        };

        let send_and_recv = |reader: &mut MemReader, writer: &mut MemWriter, req: &Value| {
            write_json_frame(writer, req, &client_stop).unwrap();
            read_json_frame(reader, &client_stop).unwrap()
        };

        let bind_reply = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "renew-conc-bind",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "target.bind",
                "deadlineMs": 5000,
                "params": {"selectionGrant": "grant-a"}
            }),
        );
        assert_eq!(bind_reply["ok"], true);

        let acq = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "renew-conc-acq",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {"runId": "run-renew-conc", "targets": ["target-a"], "waitMs": 0}
            }),
        );
        assert_eq!(acq["ok"], true);
        let lease_id = acq["result"]["leaseId"].as_str().unwrap().to_owned();
        let lgen = acq["result"]["generation"].as_u64().unwrap();

        let kd_op = json!({
            "id": "renew-conc-kd",
            "title": "续租阻塞控制",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd_op, None).unwrap();
        let seg_reply = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "renew-conc-seg",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "segment.submit",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lease_id,
                    "generation": lgen,
                    "segmentId": "seg-renew-conc",
                    "payloadHash": h_kd,
                    "targetToken": "target-a",
                    "operation": kd_op
                }
            }),
        );
        assert_eq!(seg_reply["ok"], true);

        let (entered_rx, release_gate) = scripted.hold_all_verifies();
        for idx in 0..MAX_IN_FLIGHT_RENEW {
            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": format!("renew-{idx}"),
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.renew",
                    "deadlineMs": 5000,
                    "params": {"leaseId": lease_id, "generation": lgen}
                }),
                &client_stop,
            )
            .unwrap();
        }
        for _ in 0..MAX_IN_FLIGHT_RENEW {
            entered_rx
                .recv_timeout(Duration::from_secs(2))
                .expect("lease.renew worker did not enter verify_target hold");
        }

        // Sending one more lease.renew beyond MAX_IN_FLIGHT_RENEW is bounded with LIMIT_EXCEEDED
        // immediately on the session reader without starving control requests.
        let overflow_reply = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "renew-overflow",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.renew",
                "deadlineMs": 5000,
                "params": {"leaseId": lease_id, "generation": lgen}
            }),
        );
        assert_eq!(overflow_reply["replyTo"], "renew-overflow");
        assert_eq!(overflow_reply["ok"], false);
        assert_eq!(overflow_reply["error"]["code"], "LIMIT_EXCEEDED");
        assert_eq!(overflow_reply["error"]["retry"], "afterQuery");

        // While all MAX_IN_FLIGHT_RENEW workers remain blocked in native verify_target,
        // lease.pause and lease.release on the SAME IPC connection execute and reply promptly.
        let pause_reply = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "ctl-pause",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.pause",
                "deadlineMs": 5000,
                "params": {"leaseId": lease_id, "generation": lgen}
            }),
        );
        assert_eq!(pause_reply["replyTo"], "ctl-pause");
        assert_eq!(pause_reply["ok"], true);
        assert_eq!(pause_reply["result"]["state"], "paused");
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned(),
            }]
        );

        write_json_frame(
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "ctl-release",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.release",
                "deadlineMs": 5000,
                "params": {"leaseId": lease_id, "generation": lgen, "reason": "cancelled"}
            }),
            &client_stop,
        )
        .unwrap();

        let mut replies = std::collections::HashMap::new();
        for _ in 0..(1 + MAX_IN_FLIGHT_RENEW) {
            let reply = read_json_frame(&mut c_reader, &client_stop).unwrap();
            replies.insert(reply["replyTo"].as_str().unwrap().to_owned(), reply);
        }
        assert_eq!(replies["ctl-release"]["ok"], true);
        for idx in 0..MAX_IN_FLIGHT_RENEW {
            let key = format!("renew-{idx}");
            assert_eq!(replies[&key]["ok"], false);
            assert_eq!(replies[&key]["error"]["code"], "LEASE_EXPIRED");
        }

        scripted.clear_verify_hold();
        {
            let (lock, cv) = &*release_gate;
            let mut released = lock.lock().unwrap();
            *released = true;
            cv.notify_all();
        }

        drop(c_reader);
        drop(c_writer);
        server_thread.join().unwrap().unwrap();
    }

    #[test]
    fn ipc_lease_renew_past_deadline_does_not_extend_lease_ttl() {
        let (server_stream, client_stream) = MemStream::pair();
        let (mut c_reader, mut c_writer) = client_stream.split().unwrap();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let ctx = initial_ctx();
        let server_thread = {
            let ctx_s = ctx.clone();
            let d = Arc::clone(&scripted) as Arc<dyn DesktopSession>;
            let s = stop.clone();
            thread::spawn(move || serve_session(server_stream, &ctx_s, d, FRAME_READ_TIMEOUT, &s))
        };

        let send_and_recv = |reader: &mut MemReader, writer: &mut MemWriter, req: &Value| {
            write_json_frame(writer, req, &client_stop).unwrap();
            read_json_frame(reader, &client_stop).unwrap()
        };

        assert_eq!(
            send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "renew-dl-bind",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "target.bind",
                    "deadlineMs": 5000,
                    "params": {"selectionGrant": "grant-a"}
                }),
            )["ok"],
            true
        );

        let acq = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "renew-dl-acq",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {"runId": "run-renew-dl", "targets": ["target-a"], "waitMs": 0}
            }),
        );
        assert_eq!(acq["ok"], true);
        let lease_id = acq["result"]["leaseId"].as_str().unwrap().to_owned();
        let lgen = acq["result"]["generation"].as_u64().unwrap();

        // Advance within the original LEASE_TTL_US (2s), so lease is still healthy.
        scripted.inner.fake_clock().advance_us(900_000);

        let (entered_rx, release_tx) = scripted.gate_verify_on(1);
        write_json_frame(
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "renew-short-dl",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.renew",
                "deadlineMs": 80,
                "params": {"leaseId": lease_id, "generation": lgen}
            }),
            &client_stop,
        )
        .unwrap();
        entered_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("lease.renew did not enter verify_target probe");

        let renew_reply = read_json_frame(&mut c_reader, &client_stop).unwrap();
        assert_eq!(renew_reply["replyTo"], "renew-short-dl");
        assert_eq!(renew_reply["ok"], false);
        assert_eq!(renew_reply["error"]["code"], "DEADLINE_EXCEEDED");
        assert_eq!(renew_reply["error"]["retry"], "afterQuery");

        release_tx.send(()).unwrap();

        // Advance past original 2s expiry (900k + 1_200k = 2_100k), still well before a hypothetical
        // renewed expiry (900k + 2_000k = 2_900k). Lease must already be expired.
        scripted.inner.fake_clock().advance_us(1_200_000);
        let st_reply = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "renew-dl-status",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.status",
                "deadlineMs": 5000,
                "params": {"leaseId": lease_id}
            }),
        );
        assert_eq!(st_reply["ok"], true);
        assert_eq!(st_reply["result"]["state"], "released");
        assert_eq!(st_reply["result"]["reason"], "LEASE_EXPIRED");

        drop(c_reader);
        drop(c_writer);
        server_thread.join().unwrap().unwrap();
    }

    #[test]
    fn ipc_duplicate_pauses_cannot_exhaust_release_capacity() {
        use deskweave_platform_api::{HeldInput, compute_segment_payload_hash};

        let (server_stream, client_stream) = MemStream::pair();
        let (mut c_reader, mut c_writer) = client_stream.split().unwrap();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let ctx = initial_ctx();
        let leases = Arc::new(LeaseCoordinator::new());
        let dummy_key = ed25519_dalek::SigningKey::from_bytes(&[0_u8; 32]).verifying_key();
        let authority = ConfirmationAuthority {
            verification_key: dummy_key,
            owner_identity: ["test".to_owned(), "test".to_owned()],
            scope: "test".to_owned(),
        };
        let server_thread = {
            let ctx_s = ctx.clone();
            let d = Arc::clone(&scripted) as Arc<dyn DesktopSession>;
            let l = Arc::clone(&leases);
            let a = authority.clone();
            let draining: Arc<dyn Fn() -> bool + Send + Sync> = Arc::new(|| false);
            let s = stop.clone();
            thread::spawn(move || {
                serve_session_with_coordinator(
                    server_stream,
                    &ctx_s,
                    &a,
                    d,
                    l,
                    draining,
                    FRAME_READ_TIMEOUT,
                    &s,
                    None,
                )
            })
        };

        let send_and_recv = |reader: &mut MemReader, writer: &mut MemWriter, req: &Value| {
            write_json_frame(writer, req, &client_stop).unwrap();
            read_json_frame(reader, &client_stop).unwrap()
        };

        assert_eq!(
            send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "p-rel-bind",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "target.bind",
                    "deadlineMs": 5000,
                    "params": {"selectionGrant": "grant-a"}
                }),
            )["ok"],
            true
        );

        // Subcase A: Blocked pause checkpoint + 3 duplicate pause requests (4 total concurrent pauses)
        // fast-fail DESKTOP_BUSY and leave lease.release capacity untouched.
        let acq_a = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "p-rel-acq-a",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {"runId": "run-pause-iso-a", "targets": ["target-a"], "waitMs": 0}
            }),
        );
        let lid_a = acq_a["result"]["leaseId"].as_str().unwrap().to_owned();
        let lgen_a = acq_a["result"]["generation"].as_u64().unwrap();

        let kd_shift = json!({
            "id": "p-rel-kd",
            "title": "暂停槽位隔离持键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_shift = compute_segment_payload_hash("target-a", &kd_shift, None).unwrap();
        assert_eq!(
            send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "p-rel-seg-a",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "segment.submit",
                    "deadlineMs": 5000,
                    "params": {
                        "leaseId": lid_a,
                        "generation": lgen_a,
                        "segmentId": "seg-pause-iso-a",
                        "payloadHash": h_shift,
                        "targetToken": "target-a",
                        "operation": kd_shift
                    }
                }),
            )["ok"],
            true
        );

        let (entered_ptr, release_ptr) = scripted.gate_pointer_on(1);
        write_json_frame(
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "pause-dup-1",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.pause",
                "deadlineMs": 5000,
                "params": {"leaseId": lid_a, "generation": lgen_a}
            }),
            &client_stop,
        )
        .unwrap();
        entered_ptr
            .recv_timeout(Duration::from_secs(2))
            .expect("pause-dup-1 did not enter checkpoint pointer_position");

        for idx in 2..=4 {
            let dup = send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": format!("pause-dup-{idx}"),
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.pause",
                    "deadlineMs": 5000,
                    "params": {"leaseId": lid_a, "generation": lgen_a}
                }),
            );
            assert_eq!(dup["ok"], false);
            assert_eq!(dup["error"]["code"], "DESKTOP_BUSY");
            assert_eq!(dup["error"]["retry"], "afterQuery");
        }

        let mut pending_responses = std::collections::BTreeMap::new();
        write_json_frame(
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "rel-a",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.release",
                "deadlineMs": 5000,
                "params": {"leaseId": lid_a, "generation": lgen_a, "reason": "cancelled"}
            }),
            &client_stop,
        )
        .unwrap();
        let rel_a =
            read_json_response_for_id(&mut c_reader, &client_stop, "rel-a", &mut pending_responses);
        assert_eq!(rel_a["replyTo"], "rel-a");
        assert_eq!(rel_a["ok"], true);
        wait_until_cleanup_workers_idle(&leases);
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned(),
            }]
        );

        release_ptr.send(()).unwrap();
        let pause_1_reply = read_json_response_for_id(
            &mut c_reader,
            &client_stop,
            "pause-dup-1",
            &mut pending_responses,
        );
        assert_eq!(pause_1_reply["replyTo"], "pause-dup-1");
        assert_eq!(pause_1_reply["ok"], false);
        assert_eq!(pause_1_reply["error"]["code"], "LEASE_EXPIRED");
        assert!(pending_responses.is_empty());
        wait_until_probe_workers_idle(&leases);

        // Subcase B: Saturating all MAX_IN_FLIGHT_PAUSE (4) slots during an in-flight segment still
        // allows lease.release on the dedicated release capacity without LIMIT_EXCEEDED.
        let acq_b = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "p-rel-acq-b",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {"runId": "run-pause-iso-b", "targets": ["target-a"], "waitMs": 0}
            }),
        );
        let lid_b = acq_b["result"]["leaseId"].as_str().unwrap().to_owned();
        let lgen_b = acq_b["result"]["generation"].as_u64().unwrap();

        let kd_ctrl = json!({
            "id": "p-rel-ctrl",
            "title": "暂停饱和期间释放",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ControlLeft"},
            "on": {}
        });
        let h_ctrl = compute_segment_payload_hash("target-a", &kd_ctrl, None).unwrap();
        let (entered_sub, release_sub) = scripted.gate_submit_on(1);
        write_json_frame(
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "p-rel-seg-b",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "segment.submit",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lid_b,
                    "generation": lgen_b,
                    "segmentId": "seg-pause-iso-b",
                    "payloadHash": h_ctrl,
                    "targetToken": "target-a",
                    "operation": kd_ctrl
                }
            }),
            &client_stop,
        )
        .unwrap();
        entered_sub
            .recv_timeout(Duration::from_secs(2))
            .expect("segment did not enter submit gate");

        for idx in 0..MAX_IN_FLIGHT_PAUSE {
            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": format!("pause-sat-{idx}"),
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.pause",
                    "deadlineMs": 5000,
                    "params": {"leaseId": lid_b, "generation": lgen_b}
                }),
                &client_stop,
            )
            .unwrap();
        }
        // Poll briefly so the session reader has dispatched all 4 pause workers into wait loop.
        let overflow_pause = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "pause-sat-overflow",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.pause",
                "deadlineMs": 5000,
                "params": {"leaseId": lid_b, "generation": lgen_b}
            }),
        );
        assert_eq!(overflow_pause["replyTo"], "pause-sat-overflow");
        assert_eq!(overflow_pause["ok"], false);
        assert_eq!(overflow_pause["error"]["code"], "LIMIT_EXCEEDED");

        // Send release while all MAX_IN_FLIGHT_PAUSE slots are saturated waiting on the segment.
        write_json_frame(
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "rel-b",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.release",
                "deadlineMs": 5000,
                "params": {"leaseId": lid_b, "generation": lgen_b, "reason": "cancelled"}
            }),
            &client_stop,
        )
        .unwrap();
        // Yield briefly to ensure `rel-b` was read and dispatched while pause slots are still held.
        thread::sleep(Duration::from_millis(20));
        release_sub.send(()).unwrap();

        let mut replies = std::collections::HashMap::new();
        for _ in 0..(MAX_IN_FLIGHT_PAUSE + 2) {
            let reply = read_json_frame(&mut c_reader, &client_stop).unwrap();
            replies.insert(reply["replyTo"].as_str().unwrap().to_owned(), reply);
        }
        assert_eq!(replies["rel-b"]["ok"], true);
        assert_eq!(replies["p-rel-seg-b"]["ok"], true);

        drop(c_reader);
        drop(c_writer);
        server_thread.join().unwrap().unwrap();
    }

    fn wait_until_cleanup_workers_idle(leases: &LeaseCoordinator) {
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            leases.dispatch_pending_cleanup_for_test();
            let active = leases.active_cleanup_workers();
            let queued = leases.pending_cleanup_jobs();
            if active == 0 && queued == 0 {
                return;
            }
            assert!(
                Instant::now() < deadline,
                "native cleanup did not converge: active workers={active}, queued jobs={queued}"
            );
            thread::sleep(Duration::from_millis(5));
        }
    }

    fn wait_until_probe_workers_idle(leases: &LeaseCoordinator) {
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            leases.dispatch_pending_cleanup_for_test();
            let probes = leases.active_probe_workers();
            let cleanups = leases.active_cleanup_workers();
            let queued = leases.pending_cleanup_jobs();
            if probes == 0 && cleanups == 0 && queued == 0 {
                return;
            }
            assert!(
                Instant::now() < deadline,
                "native workers did not converge: probes={probes}, cleanups={cleanups}, queued cleanups={queued}"
            );
            thread::sleep(Duration::from_millis(5));
        }
    }

    #[cfg(any(target_os = "macos", windows))]
    fn assert_capability_probe_cancellation_recovers(
        desktop: Arc<dyn DesktopSession>,
        started: mpsc::Receiver<()>,
        invalidate: impl FnOnce() + Send + 'static,
        expected_os: PlatformOs,
    ) {
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&desktop));

        let cancel = deskweave_platform_api::ProbeCancel::new();
        let cancel_for_call = cancel.clone();
        let leases_for_call = Arc::clone(&leases);
        let desktop_for_call = Arc::clone(&desktop);
        let call = std::thread::spawn(move || {
            leases_for_call.handle_desktop_capabilities_with_context(
                desktop_for_call.as_ref(),
                Some(Instant::now() + Duration::from_secs(5)),
                Some(cancel_for_call),
            )
        });
        started
            .recv_timeout(Duration::from_secs(2))
            .expect("deadline-aware platform probe did not enter its blocking substitute");
        assert_eq!(leases.active_probe_workers(), 1);

        let (invalidated_tx, invalidated_rx) = mpsc::channel();
        let invalidator = std::thread::spawn(move || {
            invalidate();
            let _ = invalidated_tx.send(());
        });
        let invalidated_before_cancel = invalidated_rx
            .recv_timeout(Duration::from_millis(500))
            .is_ok();

        cancel.cancel();
        let error = call.join().unwrap().unwrap_err();
        invalidator.join().unwrap();
        assert!(
            invalidated_before_cancel,
            "invalidate waited for the native capability probe"
        );
        assert_eq!(error.code, "SESSION_UNAVAILABLE");

        wait_until_probe_workers_idle(&leases);
        let recovered = leases
            .handle_desktop_capabilities_with_context(
                desktop.as_ref(),
                Some(Instant::now() + Duration::from_secs(5)),
                None,
            )
            .unwrap();
        assert_eq!(recovered.os, expected_os);
        assert_eq!(leases.active_probe_workers(), 0);
    }

    #[cfg(any(target_os = "macos", windows))]
    fn assert_capability_probe_deadline_recovers(
        desktop: Arc<dyn DesktopSession>,
        started: mpsc::Receiver<()>,
        expected_os: PlatformOs,
    ) {
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&desktop));

        let leases_for_call = Arc::clone(&leases);
        let desktop_for_call = Arc::clone(&desktop);
        let call = std::thread::spawn(move || {
            leases_for_call.handle_desktop_capabilities_with_context(
                desktop_for_call.as_ref(),
                Some(Instant::now() + Duration::from_millis(500)),
                None,
            )
        });
        started
            .recv_timeout(Duration::from_secs(2))
            .expect("deadline-aware platform probe did not enter its blocking substitute");
        let error = call.join().unwrap().unwrap_err();
        assert_eq!(error.code, "DEADLINE_EXCEEDED");

        wait_until_probe_workers_idle(&leases);
        let recovered = leases
            .handle_desktop_capabilities_with_context(
                desktop.as_ref(),
                Some(Instant::now() + Duration::from_secs(5)),
                None,
            )
            .unwrap();
        assert_eq!(recovered.os, expected_os);
        assert_eq!(leases.active_probe_workers(), 0);
    }

    #[cfg(target_os = "macos")]
    fn assert_topology_probe_cancellation_recovers(
        desktop: Arc<dyn DesktopSession>,
        started: mpsc::Receiver<()>,
    ) {
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&desktop));

        let cancel = deskweave_platform_api::ProbeCancel::new();
        let cancel_for_call = cancel.clone();
        let leases_for_call = Arc::clone(&leases);
        let desktop_for_call = Arc::clone(&desktop);
        let call = std::thread::spawn(move || {
            leases_for_call.handle_desktop_topology_with_context(
                desktop_for_call.as_ref(),
                Some(Instant::now() + Duration::from_secs(5)),
                Some(cancel_for_call),
            )
        });
        started
            .recv_timeout(Duration::from_secs(2))
            .expect("deadline-aware topology probe did not enter its blocking substitute");
        assert_eq!(leases.active_probe_workers(), 1);

        cancel.cancel();
        let error = call.join().unwrap().unwrap_err();
        assert_eq!(error.code, "SESSION_UNAVAILABLE");

        wait_until_probe_workers_idle(&leases);
        let recovered = leases
            .handle_desktop_topology_with_context(
                desktop.as_ref(),
                Some(Instant::now() + Duration::from_secs(5)),
                None,
            )
            .unwrap_err();
        assert_eq!(recovered.code, "CAPABILITY_NOT_IMPLEMENTED");
        assert_eq!(leases.active_probe_workers(), 0);
    }

    #[cfg(target_os = "macos")]
    fn assert_topology_probe_deadline_recovers(
        desktop: Arc<dyn DesktopSession>,
        started: mpsc::Receiver<()>,
    ) {
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&desktop));

        let leases_for_call = Arc::clone(&leases);
        let desktop_for_call = Arc::clone(&desktop);
        let call = std::thread::spawn(move || {
            leases_for_call.handle_desktop_topology_with_context(
                desktop_for_call.as_ref(),
                Some(Instant::now() + Duration::from_millis(500)),
                None,
            )
        });
        started
            .recv_timeout(Duration::from_secs(2))
            .expect("deadline-aware topology probe did not enter its blocking substitute");
        assert_eq!(leases.active_probe_workers(), 1);
        let error = call.join().unwrap().unwrap_err();
        assert_eq!(error.code, "DEADLINE_EXCEEDED");

        wait_until_probe_workers_idle(&leases);
        let recovered = leases
            .handle_desktop_topology_with_context(
                desktop.as_ref(),
                Some(Instant::now() + Duration::from_secs(5)),
                None,
            )
            .unwrap_err();
        assert_eq!(recovered.code, "CAPABILITY_NOT_IMPLEMENTED");
        assert_eq!(leases.active_probe_workers(), 0);
    }

    #[test]
    fn blocked_native_probes_do_not_block_server_shutdown_or_session_disconnect() {
        use deskweave_platform_api::{HeldInput, compute_segment_payload_hash};

        // Subcase A: Disconnecting a session while a lease.renew worker is blocked inside
        // interruptible native verify_target finishes serve_session, releases held inputs,
        // and recovers all probe worker capacity WITHOUT releasing the gate.
        let (server_stream, client_stream) = MemStream::pair();
        let (mut c_reader, mut c_writer) = client_stream.split().unwrap();
        let stop_a = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let (topo_a, caps_a) = macos_topology_and_caps();
        let scripted_a = Arc::new(ScriptedDesktop::new(caps_a, Ok(topo_a)));
        scripted_a
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let ctx_a = initial_ctx();
        let leases_a = Arc::new(LeaseCoordinator::new());
        leases_a.attach_desktop(Arc::clone(&scripted_a) as Arc<dyn DesktopSession>);
        let dummy_key = SigningKey::from_bytes(&[0_u8; 32]).verifying_key();
        let authority = ConfirmationAuthority {
            verification_key: dummy_key,
            owner_identity: ["test".to_owned(), "test".to_owned()],
            scope: "test".to_owned(),
        };
        let (done_a_tx, done_a_rx) = mpsc::channel();
        let server_a = {
            let ctx_s = ctx_a.clone();
            let d = Arc::clone(&scripted_a) as Arc<dyn DesktopSession>;
            let l = Arc::clone(&leases_a);
            let a = authority.clone();
            let draining: Arc<dyn Fn() -> bool + Send + Sync> = Arc::new(|| false);
            let s = stop_a.clone();
            thread::spawn(move || {
                let res = serve_session_with_coordinator(
                    server_stream,
                    &ctx_s,
                    &a,
                    d,
                    l,
                    draining,
                    FRAME_READ_TIMEOUT,
                    &s,
                    None,
                );
                let _ = done_a_tx.send(res);
            })
        };

        let send_and_recv = |reader: &mut MemReader, writer: &mut MemWriter, req: &Value| {
            write_json_frame(writer, req, &client_stop).unwrap();
            read_json_frame(reader, &client_stop).unwrap()
        };

        assert_eq!(
            send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "disc-bind",
                    "session": ctx_a.session_id,
                    "workspace": ctx_a.workspace_id,
                    "method": "target.bind",
                    "deadlineMs": 5000,
                    "params": {"selectionGrant": "grant-a"}
                }),
            )["ok"],
            true
        );
        let acq_a = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "disc-acq",
                "session": ctx_a.session_id,
                "workspace": ctx_a.workspace_id,
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {"runId": "run-disc-probe", "targets": ["target-a"], "waitMs": 0}
            }),
        );
        let lid_a = acq_a["result"]["leaseId"].as_str().unwrap().to_owned();
        let lgen_a = acq_a["result"]["generation"].as_u64().unwrap();
        let kd_shift = json!({
            "id": "disc-kd",
            "title": "断开时清理持键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_shift = compute_segment_payload_hash("target-a", &kd_shift, None).unwrap();
        assert_eq!(
            send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "disc-seg",
                    "session": ctx_a.session_id,
                    "workspace": ctx_a.workspace_id,
                    "method": "segment.submit",
                    "deadlineMs": 5000,
                    "params": {
                        "leaseId": lid_a,
                        "generation": lgen_a,
                        "segmentId": "seg-disc-probe",
                        "payloadHash": h_shift,
                        "targetToken": "target-a",
                        "operation": kd_shift
                    }
                }),
            )["ok"],
            true
        );

        let (entered_a, _held_a) = scripted_a.gate_verify_interruptible_on(1);
        write_json_frame(
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "disc-renew-stuck",
                "session": ctx_a.session_id,
                "workspace": ctx_a.workspace_id,
                "method": "lease.renew",
                "deadlineMs": 5000,
                "params": {"leaseId": lid_a, "generation": lgen_a}
            }),
            &client_stop,
        )
        .unwrap();
        entered_a
            .recv_timeout(Duration::from_secs(2))
            .expect("lease.renew did not enter verify_target probe");

        // Disconnect client while native verify_target gate remains unreleased.
        drop(c_reader);
        drop(c_writer);
        done_a_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("serve_session blocked on stuck lease.renew native probe")
            .unwrap();
        let status =
            wait_for_lease_cleanup(&leases_a, scripted_a.as_ref(), &ctx_a, lid_a.as_str()).unwrap();
        assert_eq!(status.state, deskweave_platform_api::LeaseState::Released);
        assert_eq!(
            scripted_a.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned(),
            }]
        );
        server_a.join().unwrap();
        wait_until_probe_workers_idle(&leases_a);

        // Subcase B: Full run(...) server exits cleanly while drive_target_monitor_loop is blocked
        // inside interruptible verify_target and recovers worker capacity WITHOUT releasing the gate.
        let key = SigningKey::from_bytes(&[0x6b; 32]);
        let (server_init, client_b) = MemStream::pair();
        let (mut b_reader, mut b_writer) = client_b.split().unwrap();
        let (_tx, rx) = mpsc::channel();
        let stop_b = StopSignal::new().unwrap();
        let (topo_b, caps_b) = macos_topology_and_caps();
        let scripted_b = Arc::new(ScriptedDesktop::new(caps_b, Ok(topo_b)));
        scripted_b
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let config = test_config(
            &key,
            Duration::from_millis(60),
            4,
            Arc::clone(&scripted_b) as Arc<dyn DesktopSession>,
        );
        let leases_b = Arc::new(LeaseCoordinator::new());
        leases_b.attach_desktop(Arc::clone(&scripted_b) as Arc<dyn DesktopSession>);
        let (done_b_tx, done_b_rx) = mpsc::channel();
        let server_b = {
            let stop_s = stop_b.clone();
            let l = Arc::clone(&leases_b);
            thread::spawn(move || {
                let res = run_with_leases(
                    server_init,
                    initial_ctx(),
                    MemListener { rx },
                    config,
                    l,
                    stop_s,
                );
                let _ = done_b_tx.send(res);
            })
        };

        assert_eq!(
            send_and_recv(
                &mut b_reader,
                &mut b_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "stop-bind",
                    "session": ctx_a.session_id,
                    "workspace": ctx_a.workspace_id,
                    "method": "target.bind",
                    "deadlineMs": 5000,
                    "params": {"selectionGrant": "grant-a"}
                }),
            )["ok"],
            true
        );
        let acq_b = send_and_recv(
            &mut b_reader,
            &mut b_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "stop-acq",
                "session": ctx_a.session_id,
                "workspace": ctx_a.workspace_id,
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {"runId": "run-stop-probe", "targets": ["target-a"], "waitMs": 0}
            }),
        );
        let lid_b = acq_b["result"]["leaseId"].as_str().unwrap().to_owned();
        let lgen_b = acq_b["result"]["generation"].as_u64().unwrap();
        let kd_alt = json!({
            "id": "stop-kd",
            "title": "退出时清理持键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "AltLeft"},
            "on": {}
        });
        let h_alt = compute_segment_payload_hash("target-a", &kd_alt, None).unwrap();

        assert_eq!(
            send_and_recv(
                &mut b_reader,
                &mut b_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "stop-seg",
                    "session": ctx_a.session_id,
                    "workspace": ctx_a.workspace_id,
                    "method": "segment.submit",
                    "deadlineMs": 5000,
                    "params": {
                        "leaseId": lid_b,
                        "generation": lgen_b,
                        "segmentId": "seg-stop-probe",
                        "payloadHash": h_alt,
                        "targetToken": "target-a",
                        "operation": kd_alt
                    }
                }),
            )["ok"],
            true
        );
        let (entered_b, _held_b) = scripted_b.gate_verify_interruptible_on(1);
        entered_b
            .recv_timeout(Duration::from_secs(2))
            .expect("background target monitor did not enter verify_target probe");

        // Close client so idle_grace triggers stop & monitor_handle join while verify_target gate remains unreleased.
        drop(b_reader);
        drop(b_writer);
        done_b_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("server shutdown blocked waiting for stuck native target monitor probe")
            .unwrap();
        assert_eq!(
            scripted_b.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "AltLeft".to_owned(),
            }]
        );
        server_b.join().unwrap();
        wait_until_probe_workers_idle(&leases_b);
    }

    #[test]
    fn blocked_segment_and_resume_probes_do_not_block_release_ttl_or_disconnect() {
        use deskweave_platform_api::{HeldInput, compute_segment_payload_hash};

        let client_stop = StopSignal::new().unwrap();
        let dummy_key = SigningKey::from_bytes(&[0_u8; 32]).verifying_key();
        let authority = ConfirmationAuthority {
            verification_key: dummy_key,
            owner_identity: ["test".to_owned(), "test".to_owned()],
            scope: "test".to_owned(),
        };
        let send_and_recv = |reader: &mut MemReader, writer: &mut MemWriter, req: &Value| {
            write_json_frame(writer, req, &client_stop).unwrap();
            read_json_frame(reader, &client_stop).unwrap()
        };

        // 1. Mid-segment drift probe (drive_segment_events) blocked -> lease.release cancels it cleanly
        //    and releases held inputs without touching any manual gate.
        {
            let (server_stream, client_stream) = MemStream::pair();
            let (mut c_reader, mut c_writer) = client_stream.split().unwrap();
            let stop = StopSignal::new().unwrap();
            let (topo, caps) = macos_topology_and_caps();
            let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
            scripted
                .inner
                .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
            let ctx = initial_ctx();
            let leases = Arc::new(LeaseCoordinator::new());
            leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
            let server = {
                let ctx_s = ctx.clone();
                let d = Arc::clone(&scripted) as Arc<dyn DesktopSession>;
                let l = Arc::clone(&leases);
                let a = authority.clone();
                let draining: Arc<dyn Fn() -> bool + Send + Sync> = Arc::new(|| false);
                let s = stop.clone();
                thread::spawn(move || {
                    serve_session_with_coordinator(
                        server_stream,
                        &ctx_s,
                        &a,
                        d,
                        l,
                        draining,
                        FRAME_READ_TIMEOUT,
                        &s,
                        None,
                    )
                })
            };

            assert_eq!(
                send_and_recv(
                    &mut c_reader,
                    &mut c_writer,
                    &json!({
                        "protocolVersion": "1.0",
                        "kind": "request",
                        "id": "drift-bind",
                        "session": ctx.session_id,
                        "workspace": ctx.workspace_id,
                        "method": "target.bind",
                        "deadlineMs": 5000,
                        "params": {"selectionGrant": "grant-a"}
                    }),
                )["ok"],
                true
            );
            let acq = send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "drift-acq",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.acquire",
                    "deadlineMs": 5000,
                    "params": {"runId": "run-drift-rel", "targets": ["target-a"], "waitMs": 0}
                }),
            );
            let lid = acq["result"]["leaseId"].as_str().unwrap().to_owned();
            let lgen = acq["result"]["generation"].as_u64().unwrap();
            let kd = json!({
                "id": "drift-kd",
                "title": "先按住按键",
                "action": "keyboard.down",
                "params": {"target": "main", "key": "ShiftLeft"},
                "on": {}
            });
            let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
            assert_eq!(
                send_and_recv(
                    &mut c_reader,
                    &mut c_writer,
                    &json!({
                        "protocolVersion": "1.0",
                        "kind": "request",
                        "id": "drift-seg-kd",
                        "session": ctx.session_id,
                        "workspace": ctx.workspace_id,
                        "method": "segment.submit",
                        "deadlineMs": 5000,
                        "params": {
                            "leaseId": lid,
                            "generation": lgen,
                            "segmentId": "seg-drift-kd",
                            "payloadHash": h_kd,
                            "targetToken": "target-a",
                            "operation": kd
                        }
                    }),
                )["ok"],
                true
            );

            // Admission calls verify_target #1; drive_segment_events drift probe hits #2.
            let (entered_drift, _held_drift) = scripted.gate_verify_interruptible_on(2);
            let move_op = json!({
                "id": "drift-mv",
                "title": "漂移探测卡住",
                "action": "pointer.move",
                "params": {
                    "target": "main",
                    "position": {"kind": "point", "space": "desktopPhysical", "x": 100, "y": 100},
                    "durationMs": 40
                },
                "on": {}
            });
            let h_mv = compute_segment_payload_hash("target-a", &move_op, None).unwrap();
            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "drift-seg-mv",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "segment.submit",
                    "deadlineMs": 5000,
                    "params": {
                        "leaseId": lid,
                        "generation": lgen,
                        "segmentId": "seg-drift-mv",
                        "payloadHash": h_mv,
                        "targetToken": "target-a",
                        "operation": move_op
                    }
                }),
                &client_stop,
            )
            .unwrap();
            entered_drift
                .recv_timeout(Duration::from_secs(2))
                .expect("drive_segment_events drift probe did not enter verify_target");

            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "drift-rel",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.release",
                    "deadlineMs": 5000,
                    "params": {"leaseId": lid, "generation": lgen, "reason": "cancelled"}
                }),
                &client_stop,
            )
            .unwrap();

            let mut replies = std::collections::HashMap::new();
            for _ in 0..2 {
                let r = read_json_frame(&mut c_reader, &client_stop).unwrap();
                replies.insert(r["replyTo"].as_str().unwrap().to_owned(), r);
            }
            assert_eq!(replies["drift-rel"]["ok"], true);
            wait_until_probe_workers_idle(&leases);
            wait_until_cleanup_workers_idle(&leases);
            assert_eq!(
                scripted.inner.released_batches().last().unwrap(),
                &vec![HeldInput::Key {
                    key: "ShiftLeft".to_owned(),
                }]
            );
            drop(c_reader);
            drop(c_writer);
            server.join().unwrap().unwrap();
            wait_until_probe_workers_idle(&leases);
        }

        // 2. Post-submit pointer.delta pointer_position blocked -> disconnect finishes and releases held keys
        //    without touching any manual gate.
        {
            let (server_stream, client_stream) = MemStream::pair();
            let (mut c_reader, mut c_writer) = client_stream.split().unwrap();
            let stop = StopSignal::new().unwrap();
            let (topo, caps) = macos_topology_and_caps();
            let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
            scripted
                .inner
                .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
            let ctx = initial_ctx();
            let leases = Arc::new(LeaseCoordinator::new());
            leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
            let (done_tx, done_rx) = mpsc::channel();
            let server = {
                let ctx_s = ctx.clone();
                let d = Arc::clone(&scripted) as Arc<dyn DesktopSession>;
                let l = Arc::clone(&leases);
                let a = authority.clone();
                let draining: Arc<dyn Fn() -> bool + Send + Sync> = Arc::new(|| false);
                let s = stop.clone();
                thread::spawn(move || {
                    let res = serve_session_with_coordinator(
                        server_stream,
                        &ctx_s,
                        &a,
                        d,
                        l,
                        draining,
                        FRAME_READ_TIMEOUT,
                        &s,
                        None,
                    );
                    let _ = done_tx.send(res);
                })
            };

            assert_eq!(
                send_and_recv(
                    &mut c_reader,
                    &mut c_writer,
                    &json!({
                        "protocolVersion": "1.0",
                        "kind": "request",
                        "id": "delta-bind",
                        "session": ctx.session_id,
                        "workspace": ctx.workspace_id,
                        "method": "target.bind",
                        "deadlineMs": 5000,
                        "params": {"selectionGrant": "grant-a"}
                    }),
                )["ok"],
                true
            );
            let acq = send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "delta-acq",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.acquire",
                    "deadlineMs": 5000,
                    "params": {"runId": "run-delta-disc", "targets": ["target-a"], "waitMs": 0}
                }),
            );
            let lid = acq["result"]["leaseId"].as_str().unwrap().to_owned();
            let lgen = acq["result"]["generation"].as_u64().unwrap();
            let kd = json!({
                "id": "delta-kd",
                "title": "先按住按键",
                "action": "keyboard.down",
                "params": {"target": "main", "key": "ShiftLeft"},
                "on": {}
            });
            let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
            assert_eq!(
                send_and_recv(
                    &mut c_reader,
                    &mut c_writer,
                    &json!({
                        "protocolVersion": "1.0",
                        "kind": "request",
                        "id": "delta-seg-kd",
                        "session": ctx.session_id,
                        "workspace": ctx.workspace_id,
                        "method": "segment.submit",
                        "deadlineMs": 5000,
                        "params": {
                            "leaseId": lid,
                            "generation": lgen,
                            "segmentId": "seg-delta-kd",
                            "payloadHash": h_kd,
                            "targetToken": "target-a",
                            "operation": kd
                        }
                    }),
                )["ok"],
                true
            );

            // Admission calls pointer_position #1; post-submit PointerDelta calls #2.
            let (entered_delta, _held_delta) = scripted.gate_pointer_interruptible_on(2);
            let delta_op = json!({
                "id": "delta-op",
                "title": "相对移动指针探测卡住",
                "action": "pointer.delta",
                "params": {"target": "main", "dx": 10, "dy": 5, "durationMs": 0},
                "on": {}
            });
            let h_delta = compute_segment_payload_hash("target-a", &delta_op, None).unwrap();
            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "delta-seg-op",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "segment.submit",
                    "deadlineMs": 5000,
                    "params": {
                        "leaseId": lid,
                        "generation": lgen,
                        "segmentId": "seg-delta-op",
                        "payloadHash": h_delta,
                        "targetToken": "target-a",
                        "operation": delta_op
                    }
                }),
                &client_stop,
            )
            .unwrap();
            entered_delta
                .recv_timeout(Duration::from_secs(2))
                .expect("post-delta pointer_position probe did not start");

            drop(c_reader);
            drop(c_writer);
            done_rx
                .recv_timeout(Duration::from_secs(2))
                .expect("on_session_closed blocked waiting for pointer.delta pointer probe")
                .unwrap();
            wait_until_cleanup_workers_idle(&leases);
            assert_eq!(
                scripted.inner.released_batches().last().unwrap(),
                &vec![HeldInput::Key {
                    key: "ShiftLeft".to_owned(),
                }]
            );
            server.join().unwrap();
            wait_until_probe_workers_idle(&leases);
        }

        // 3. Resume revalidate_resume_target_state probe blocked -> lease.release cancels it cleanly
        //    and releases restored held inputs without touching any manual gate.
        {
            let (server_stream, client_stream) = MemStream::pair();
            let (mut c_reader, mut c_writer) = client_stream.split().unwrap();
            let stop = StopSignal::new().unwrap();
            let (topo, caps) = macos_topology_and_caps();
            let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
            scripted
                .inner
                .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
            let ctx = initial_ctx();
            let leases = Arc::new(LeaseCoordinator::new());
            leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
            let server = {
                let ctx_s = ctx.clone();
                let d = Arc::clone(&scripted) as Arc<dyn DesktopSession>;
                let l = Arc::clone(&leases);
                let a = authority.clone();
                let draining: Arc<dyn Fn() -> bool + Send + Sync> = Arc::new(|| false);
                let s = stop.clone();
                thread::spawn(move || {
                    serve_session_with_coordinator(
                        server_stream,
                        &ctx_s,
                        &a,
                        d,
                        l,
                        draining,
                        FRAME_READ_TIMEOUT,
                        &s,
                        None,
                    )
                })
            };

            assert_eq!(
                send_and_recv(
                    &mut c_reader,
                    &mut c_writer,
                    &json!({
                        "protocolVersion": "1.0",
                        "kind": "request",
                        "id": "rev-bind",
                        "session": ctx.session_id,
                        "workspace": ctx.workspace_id,
                        "method": "target.bind",
                        "deadlineMs": 5000,
                        "params": {"selectionGrant": "grant-a"}
                    }),
                )["ok"],
                true
            );
            let acq = send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "rev-acq",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.acquire",
                    "deadlineMs": 5000,
                    "params": {"runId": "run-rev-rel", "targets": ["target-a"], "waitMs": 0}
                }),
            );
            let lid = acq["result"]["leaseId"].as_str().unwrap().to_owned();
            let lgen = acq["result"]["generation"].as_u64().unwrap();
            let kd = json!({
                "id": "rev-kd",
                "title": "按住按键后暂停",
                "action": "keyboard.down",
                "params": {"target": "main", "key": "ControlLeft"},
                "on": {}
            });
            let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
            assert_eq!(
                send_and_recv(
                    &mut c_reader,
                    &mut c_writer,
                    &json!({
                        "protocolVersion": "1.0",
                        "kind": "request",
                        "id": "rev-seg",
                        "session": ctx.session_id,
                        "workspace": ctx.workspace_id,
                        "method": "segment.submit",
                        "deadlineMs": 5000,
                        "params": {
                            "leaseId": lid,
                            "generation": lgen,
                            "segmentId": "seg-rev-kd",
                            "payloadHash": h_kd,
                            "targetToken": "target-a",
                            "operation": kd
                        }
                    }),
                )["ok"],
                true
            );
            let paused = send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "rev-pause",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.pause",
                    "deadlineMs": 5000,
                    "params": {"leaseId": lid, "generation": lgen}
                }),
            );
            assert_eq!(paused["ok"], true);
            let snap: deskweave_platform_api::PauseSnapshot =
                serde_json::from_value(paused["result"]["pauseSnapshot"].clone()).unwrap();
            let plan_hash = "2".repeat(64);
            leases
                .register_confirmation(
                    "grant-rev-res",
                    crate::lease::RegisteredConfirmation {
                        owner_workspace: ctx.workspace_id.clone(),
                        lease_id: lid.clone(),
                        pause_id: snap.pause_id.clone(),
                        agent_epoch: ctx.agent_epoch.clone(),
                        generation: lgen,
                        checkpoint_hash: snap.checkpoint_hash.clone(),
                        resume_plan_hash: plan_hash.clone(),
                        restore_target_token: Some("target-a".to_owned()),
                        pointer_to_restore: Some(snap.pointer.clone()),
                        expires_at_us: u64::MAX,
                    },
                )
                .unwrap();

            // handle_lease_resume verify_target #1; revalidate_resume_target_state after focus_target hits #2.
            let (entered_reval, _held_reval) = scripted.gate_verify_interruptible_on(2);
            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "rev-resume",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.resume",
                    "deadlineMs": 5000,
                    "params": {
                        "leaseId": lid,
                        "generation": lgen,
                        "pauseId": snap.pause_id,
                        "resumeAttemptId": "att-rev-rel",
                        "resumePlanHash": plan_hash,
                        "confirmationGrant": "grant-rev-res"
                    }
                }),
                &client_stop,
            )
            .unwrap();
            entered_reval
                .recv_timeout(Duration::from_secs(2))
                .expect("revalidate_resume_target_state did not enter verify_target");

            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "rev-rel",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.release",
                    "deadlineMs": 5000,
                    "params": {"leaseId": lid, "generation": lgen, "reason": "cancelled"}
                }),
                &client_stop,
            )
            .unwrap();

            let mut replies = std::collections::HashMap::new();
            for _ in 0..2 {
                let r = read_json_frame(&mut c_reader, &client_stop).unwrap();
                replies.insert(r["replyTo"].as_str().unwrap().to_owned(), r);
            }
            assert_eq!(replies["rev-resume"]["ok"], false);
            assert_eq!(replies["rev-rel"]["ok"], true);
            drop(c_reader);
            drop(c_writer);
            server.join().unwrap().unwrap();
            wait_until_probe_workers_idle(&leases);
        }

        // 4. execute_resume_restoration post-resume pointer_position blocked -> RPC deadline cancels it,
        //    cleans up re-pressed ControlLeft, keeps lease paused, and recovers worker capacity.
        {
            let (server_stream, client_stream) = MemStream::pair();
            let (mut c_reader, mut c_writer) = client_stream.split().unwrap();
            let stop = StopSignal::new().unwrap();
            let (topo, caps) = macos_topology_and_caps();
            let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
            scripted
                .inner
                .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
            let ctx = initial_ctx();
            let leases = Arc::new(LeaseCoordinator::new());
            leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
            let server = {
                let ctx_s = ctx.clone();
                let d = Arc::clone(&scripted) as Arc<dyn DesktopSession>;
                let l = Arc::clone(&leases);
                let a = authority;
                let draining: Arc<dyn Fn() -> bool + Send + Sync> = Arc::new(|| false);
                let s = stop.clone();
                thread::spawn(move || {
                    serve_session_with_coordinator(
                        server_stream,
                        &ctx_s,
                        &a,
                        d,
                        l,
                        draining,
                        FRAME_READ_TIMEOUT,
                        &s,
                        None,
                    )
                })
            };

            assert_eq!(
                send_and_recv(
                    &mut c_reader,
                    &mut c_writer,
                    &json!({
                        "protocolVersion": "1.0",
                        "kind": "request",
                        "id": "pptr-bind",
                        "session": ctx.session_id,
                        "workspace": ctx.workspace_id,
                        "method": "target.bind",
                        "deadlineMs": 5000,
                        "params": {"selectionGrant": "grant-a"}
                    }),
                )["ok"],
                true
            );
            let acq = send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "pptr-acq",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.acquire",
                    "deadlineMs": 5000,
                    "params": {"runId": "run-post-ptr", "targets": ["target-a"], "waitMs": 0}
                }),
            );
            let lid = acq["result"]["leaseId"].as_str().unwrap().to_owned();
            let lgen = acq["result"]["generation"].as_u64().unwrap();
            let kd = json!({
                "id": "pptr-kd",
                "title": "按住按键后暂停",
                "action": "keyboard.down",
                "params": {"target": "main", "key": "ControlLeft"},
                "on": {}
            });
            let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
            assert_eq!(
                send_and_recv(
                    &mut c_reader,
                    &mut c_writer,
                    &json!({
                        "protocolVersion": "1.0",
                        "kind": "request",
                        "id": "pptr-seg",
                        "session": ctx.session_id,
                        "workspace": ctx.workspace_id,
                        "method": "segment.submit",
                        "deadlineMs": 5000,
                        "params": {
                            "leaseId": lid,
                            "generation": lgen,
                            "segmentId": "seg-pptr-kd",
                            "payloadHash": h_kd,
                            "targetToken": "target-a",
                            "operation": kd
                        }
                    }),
                )["ok"],
                true
            );
            let paused = send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "pptr-pause",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.pause",
                    "deadlineMs": 5000,
                    "params": {"leaseId": lid, "generation": lgen}
                }),
            );
            let snap: deskweave_platform_api::PauseSnapshot =
                serde_json::from_value(paused["result"]["pauseSnapshot"].clone()).unwrap();
            let plan_hash = "3".repeat(64);
            leases
                .register_confirmation(
                    "grant-pptr-res",
                    crate::lease::RegisteredConfirmation {
                        owner_workspace: ctx.workspace_id.clone(),
                        lease_id: lid.clone(),
                        pause_id: snap.pause_id.clone(),
                        agent_epoch: ctx.agent_epoch.clone(),
                        generation: lgen,
                        checkpoint_hash: snap.checkpoint_hash.clone(),
                        resume_plan_hash: plan_hash.clone(),
                        restore_target_token: Some("target-a".to_owned()),
                        pointer_to_restore: None,
                        expires_at_us: u64::MAX,
                    },
                )
                .unwrap();

            let releases_before_timeout = scripted.inner.released_batches().len();
            let (rollback_entered, rollback_gate) = scripted.hold_all_releases();
            let (entered_ptr, _ptr_gate) = scripted.gate_pointer_interruptible_on(1);
            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "pptr-resume",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.resume",
                    "deadlineMs": 120,
                    "params": {
                        "leaseId": lid,
                        "generation": lgen,
                        "pauseId": snap.pause_id,
                        "resumeAttemptId": "att-post-ptr",
                        "resumePlanHash": plan_hash,
                        "confirmationGrant": "grant-pptr-res"
                    }
                }),
                &client_stop,
            )
            .unwrap();
            entered_ptr
                .recv_timeout(Duration::from_secs(2))
                .expect("post-resume pointer_position probe did not start");
            let res_timeout = loop {
                let response = read_json_frame(&mut c_reader, &client_stop).unwrap();
                if response["replyTo"] == "pptr-resume" {
                    break response;
                }
            };
            assert_eq!(res_timeout["replyTo"], "pptr-resume");
            assert_eq!(res_timeout["ok"], false);
            assert_eq!(res_timeout["error"]["code"], "DEADLINE_EXCEEDED");
            rollback_entered
                .recv_timeout(Duration::from_secs(2))
                .expect("resume rollback did not reach native input release");
            let pending = send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "pptr-rollback-pending",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.status",
                    "deadlineMs": 1000,
                    "params": {"leaseId": lid}
                }),
            );
            {
                let (lock, changed) = &*rollback_gate;
                *lock.lock().unwrap() = true;
                changed.notify_all();
            }
            assert_eq!(pending["ok"], true);
            assert_eq!(pending["result"]["state"], "uncertain");
            assert_eq!(pending["result"]["cleanup"], "pending");
            let settled = wait_for_lease_cleanup(&leases, scripted.as_ref(), &ctx, &lid).unwrap();
            assert_eq!(settled.state, deskweave_platform_api::LeaseState::Paused);
            assert_eq!(settled.pause_snapshot.as_ref(), Some(&snap));
            assert_eq!(
                scripted.inner.released_batches().len(),
                releases_before_timeout + 1
            );
            assert_eq!(
                scripted.inner.released_batches().last().unwrap(),
                &vec![HeldInput::Key {
                    key: "ControlLeft".to_owned(),
                }]
            );
            let status_after = send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "pptr-status",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.status",
                    "deadlineMs": 5000,
                    "params": {"leaseId": lid}
                }),
            );
            assert_eq!(status_after["ok"], true);
            assert_eq!(status_after["result"]["state"], "paused");
            assert_eq!(
                status_after["result"]["pauseSnapshot"],
                serde_json::to_value(&snap).unwrap()
            );

            let submitted_before_replay = scripted.inner.submitted_actions().len();
            for (id, attempt, hash, expected_code) in [
                (
                    "pptr-replay",
                    "att-post-ptr",
                    plan_hash.clone(),
                    "DEADLINE_EXCEEDED",
                ),
                (
                    "pptr-conflict",
                    "att-post-ptr",
                    "4".repeat(64),
                    "REQUEST_CONFLICT",
                ),
                (
                    "pptr-reuse-grant",
                    "att-new-with-old-grant",
                    plan_hash.clone(),
                    "RESOURCE_DENIED",
                ),
            ] {
                let reply = send_and_recv(
                    &mut c_reader,
                    &mut c_writer,
                    &json!({
                        "protocolVersion": "1.0", "kind": "request", "id": id,
                        "session": ctx.session_id, "workspace": ctx.workspace_id,
                        "method": "lease.resume", "deadlineMs": 5000,
                        "params": {
                            "leaseId": lid, "generation": lgen, "pauseId": snap.pause_id,
                            "resumeAttemptId": attempt, "resumePlanHash": hash,
                            "confirmationGrant": "grant-pptr-res"
                        }
                    }),
                );
                assert_eq!(reply["ok"], false);
                assert_eq!(reply["error"]["code"], expected_code);
                if id == "pptr-replay" {
                    assert_eq!(reply["error"], res_timeout["error"]);
                }
            }
            assert_eq!(
                scripted.inner.submitted_actions().len(),
                submitted_before_replay
            );
            assert_eq!(
                scripted.inner.released_batches().len(),
                releases_before_timeout + 1
            );

            // While paused, retry lease.resume with a 5s deadline, block at post-resume
            // pointer_position_with_deadline, and confirm lease.release cancels call_cancel immediately.
            leases
                .register_confirmation(
                    "grant-pptr-rel",
                    crate::lease::RegisteredConfirmation {
                        owner_workspace: ctx.workspace_id.clone(),
                        lease_id: lid.clone(),
                        pause_id: snap.pause_id.clone(),
                        agent_epoch: ctx.agent_epoch.clone(),
                        generation: lgen,
                        checkpoint_hash: snap.checkpoint_hash.clone(),
                        resume_plan_hash: plan_hash.clone(),
                        restore_target_token: Some("target-a".to_owned()),
                        pointer_to_restore: None,
                        expires_at_us: u64::MAX,
                    },
                )
                .unwrap();
            let (entered_pptr_rel, _held_pptr_rel) = scripted.gate_pointer_interruptible_on(1);
            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "pptr-resume-rel",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.resume",
                    "deadlineMs": 5000,
                    "params": {
                        "leaseId": lid,
                        "generation": lgen,
                        "pauseId": snap.pause_id,
                        "resumeAttemptId": "att-post-ptr-rel",
                        "resumePlanHash": plan_hash,
                        "confirmationGrant": "grant-pptr-rel"
                    }
                }),
                &client_stop,
            )
            .unwrap();
            entered_pptr_rel
                .recv_timeout(Duration::from_secs(2))
                .expect("post-resume pointer_position probe did not start");

            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "pptr-rel",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.release",
                    "deadlineMs": 5000,
                    "params": {"leaseId": lid, "generation": lgen, "reason": "cancelled"}
                }),
                &client_stop,
            )
            .unwrap();

            let mut pptr_replies = std::collections::HashMap::new();
            for _ in 0..2 {
                let r = read_json_frame(&mut c_reader, &client_stop).unwrap();
                pptr_replies.insert(r["replyTo"].as_str().unwrap().to_owned(), r);
            }
            assert_eq!(pptr_replies["pptr-resume-rel"]["ok"], false);
            assert_eq!(pptr_replies["pptr-rel"]["ok"], true);
            wait_until_probe_workers_idle(&leases);
            wait_until_cleanup_workers_idle(&leases);
            assert_eq!(
                scripted.inner.released_batches().last().unwrap(),
                &vec![HeldInput::Key {
                    key: "ControlLeft".to_owned(),
                }]
            );

            drop(c_reader);
            drop(c_writer);
            server.join().unwrap().unwrap();
            wait_until_probe_workers_idle(&leases);
        }
    }

    #[test]
    fn ipc_blocked_target_bind_and_topology_do_not_block_pause_or_release() {
        use deskweave_platform_api::{HeldInput, compute_segment_payload_hash};

        let (server_stream, client_stream) = MemStream::pair();
        let (mut c_reader, mut c_writer) = client_stream.split().unwrap();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let ctx = initial_ctx();
        let leases = Arc::new(LeaseCoordinator::new());
        let dummy_key = SigningKey::from_bytes(&[0_u8; 32]).verifying_key();
        let authority = ConfirmationAuthority {
            verification_key: dummy_key,
            owner_identity: ["test".to_owned(), "test".to_owned()],
            scope: "test".to_owned(),
        };
        let (done_tx, done_rx) = mpsc::channel();
        let server = {
            let ctx_s = ctx.clone();
            let d = Arc::clone(&scripted) as Arc<dyn DesktopSession>;
            let l = Arc::clone(&leases);
            let draining: Arc<dyn Fn() -> bool + Send + Sync> = Arc::new(|| false);
            let s = stop.clone();
            thread::spawn(move || {
                let res = serve_session_with_coordinator(
                    server_stream,
                    &ctx_s,
                    &authority,
                    d,
                    l,
                    draining,
                    FRAME_READ_TIMEOUT,
                    &s,
                    None,
                );
                let _ = done_tx.send(res);
            })
        };

        let send_and_recv = |reader: &mut MemReader, writer: &mut MemWriter, req: &Value| {
            write_json_frame(writer, req, &client_stop).unwrap();
            read_json_frame(reader, &client_stop).unwrap()
        };

        assert_eq!(
            send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "q-bind-init",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "target.bind",
                    "deadlineMs": 5000,
                    "params": {"selectionGrant": "grant-a"}
                }),
            )["ok"],
            true
        );
        let acq = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "q-acq",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {"runId": "run-q-iso", "targets": ["target-a"], "waitMs": 0}
            }),
        );
        let lid = acq["result"]["leaseId"].as_str().unwrap().to_owned();
        let lgen = acq["result"]["generation"].as_u64().unwrap();
        let kd = json!({
            "id": "q-kd",
            "title": "查询阻塞期间暂停并释放",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
        assert_eq!(
            send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "q-seg",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "segment.submit",
                    "deadlineMs": 5000,
                    "params": {
                        "leaseId": lid,
                        "generation": lgen,
                        "segmentId": "seg-q-kd",
                        "payloadHash": h_kd,
                        "targetToken": "target-a",
                        "operation": kd
                    }
                }),
            )["ok"],
            true
        );

        let (entered_topo, _held_topo) = scripted.hold_first_n_topologies_interruptible(2);
        let (entered_bind, _held_bind) = scripted.hold_all_binds_interruptible();

        // Fill MAX_IN_FLIGHT_QUERY (2 desktop.topology + 2 target.bind) using 24-hour deadlines.
        for idx in 0..2 {
            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": format!("q-topo-{idx}"),
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "desktop.topology",
                    "deadlineMs": MAX_DEADLINE_MS,
                    "params": {}
                }),
                &client_stop,
            )
            .unwrap();
            entered_topo
                .recv_timeout(Duration::from_secs(2))
                .expect("desktop.topology worker did not enter hold");
        }
        for idx in 0..2 {
            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": format!("q-bind-{idx}"),
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "target.bind",
                    "deadlineMs": MAX_DEADLINE_MS,
                    "params": {"selectionGrant": format!("grant-q-{idx}")}
                }),
                &client_stop,
            )
            .unwrap();
            entered_bind
                .recv_timeout(Duration::from_secs(2))
                .expect("target.bind worker did not enter hold");
        }

        // 5th query fails immediately with LIMIT_EXCEEDED without blocking control requests.
        let overflow = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "q-overflow",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "desktop.topology",
                "deadlineMs": 5000,
                "params": {}
            }),
        );
        assert_eq!(overflow["replyTo"], "q-overflow");
        assert_eq!(overflow["ok"], false);
        assert_eq!(overflow["error"]["code"], "LIMIT_EXCEEDED");
        assert_eq!(overflow["error"]["retry"], "afterQuery");

        // While all 4 24h query workers remain blocked, lease.pause and lease.release succeed cleanly.
        let pause_reply = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "q-pause",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.pause",
                "deadlineMs": 5000,
                "params": {"leaseId": lid, "generation": lgen}
            }),
        );
        assert_eq!(pause_reply["replyTo"], "q-pause");
        assert_eq!(pause_reply["ok"], true);
        assert_eq!(pause_reply["result"]["state"], "paused");
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned(),
            }]
        );

        let release_reply = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "q-release",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.release",
                "deadlineMs": 5000,
                "params": {"leaseId": lid, "generation": lgen, "reason": "cancelled"}
            }),
        );
        assert_eq!(release_reply["replyTo"], "q-release");
        assert_eq!(release_reply["ok"], true);

        // Disconnect cancels all 4 blocked 24h native queries without manual gate release.
        drop(c_reader);
        drop(c_writer);
        done_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("serve_session blocked on 24h blocked target.bind/desktop.topology")
            .unwrap();
        server.join().unwrap();
        wait_until_probe_workers_idle(&leases);
    }

    #[test]
    fn probe_executor_recovers_worker_capacity_after_timeouts_and_cancellations() {
        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);

        let ctx = make_ctx("sess-cap-rec", "ws-cap-rec");
        let bind = leases
            .handle_target_bind_with_context(
                &json_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                scripted.as_ref(),
                Some(Instant::now() + Duration::from_secs(5)),
                None,
            )
            .unwrap();
        assert_eq!(bind.target_token, "target-a");
        let acq = leases
            .handle_lease_acquire(
                &json_obj(json!({"runId": "run-cap-rec", "targets": ["target-a"], "waitMs": 0})),
                &ctx,
                scripted.as_ref(),
                || false,
                5000,
            )
            .unwrap();

        let (entered_hold, _held_forever) = scripted.hold_all_verifies_interruptible();

        // 1. Trigger > MAX_PROBE_WORKERS (20 total: 10 timeouts + 10 cancellations) without releasing hold.
        for _ in 0..10 {
            let err = leases
                .handle_lease_renew_with_context(
                    &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                    &ctx,
                    scripted.as_ref(),
                    Instant::now() + Duration::from_millis(15),
                    None,
                )
                .unwrap_err();
            assert_eq!(err.code, "DEADLINE_EXCEEDED");
        }
        for _ in 0..10 {
            let cancel = deskweave_platform_api::ProbeCancel::new();
            let cancel_trigger = cancel.clone();
            let leases_ref = Arc::clone(&leases);
            let ctx_ref = ctx.clone();
            let d_ref = Arc::clone(&scripted);
            let lid = acq.lease_id.clone();
            let h = thread::spawn(move || {
                leases_ref.handle_lease_renew_with_context(
                    &json_obj(json!({"leaseId": lid, "generation": acq.generation})),
                    &ctx_ref,
                    d_ref.as_ref(),
                    Instant::now() + Duration::from_secs(5),
                    Some(cancel),
                )
            });
            entered_hold
                .recv_timeout(Duration::from_secs(2))
                .expect("probe did not enter interruptible hold");
            cancel_trigger.cancel();
            let err = h.join().unwrap().unwrap_err();
            assert_eq!(err.code, "SESSION_UNAVAILABLE");
        }
        wait_until_probe_workers_idle(&leases);

        // 2. Fill all 16 ProbeExecutor slots concurrently, verify 17th fails with DESKTOP_BUSY,
        //    then cancel all 16 and verify capacity returns to 0 and subsequent probes succeed.
        let mut handles = Vec::new();
        let mut cancels = Vec::new();
        for _ in 0..16 {
            let cancel = deskweave_platform_api::ProbeCancel::new();
            cancels.push(cancel.clone());
            let leases_ref = Arc::clone(&leases);
            let ctx_ref = ctx.clone();
            let d_ref = Arc::clone(&scripted);
            let lid = acq.lease_id.clone();
            handles.push(thread::spawn(move || {
                leases_ref.handle_lease_renew_with_context(
                    &json_obj(json!({"leaseId": lid, "generation": acq.generation})),
                    &ctx_ref,
                    d_ref.as_ref(),
                    Instant::now() + Duration::from_secs(5),
                    Some(cancel),
                )
            }));
            entered_hold
                .recv_timeout(Duration::from_secs(2))
                .expect("concurrent probe worker did not enter hold");
        }
        assert_eq!(leases.active_probe_workers(), 16);

        let busy_err = leases
            .handle_lease_renew_with_context(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                Instant::now() + Duration::from_secs(5),
                None,
            )
            .unwrap_err();
        assert_eq!(busy_err.code, "DESKTOP_BUSY");

        for cancel in cancels {
            cancel.cancel();
        }
        for h in handles {
            assert_eq!(h.join().unwrap().unwrap_err().code, "SESSION_UNAVAILABLE");
        }
        wait_until_probe_workers_idle(&leases);

        scripted.clear_verify_interrupt_hold();
        let recovered = leases
            .handle_lease_renew_with_context(
                &json_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation})),
                &ctx,
                scripted.as_ref(),
                Instant::now() + Duration::from_secs(5),
                None,
            )
            .unwrap();
        assert_eq!(recovered.lease_id, acq.lease_id);
        assert_eq!(leases.active_probe_workers(), 0);

        // 3. Concurrent probes never starve behind a single blocked probe even when warm idle workers
        //    have not yet dequeued an already-dispatched blocking job.
        for idx in 0..5 {
            let warm_grant = format!("grant-warm-{idx}");
            scripted
                .inner
                .register_grant(&warm_grant, target_desc("target-a", "2099-01-01T00:00:00Z"));
            let leases_warm = Arc::new(LeaseCoordinator::new());
            leases_warm.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
            assert_eq!(
                leases_warm
                    .handle_target_bind_with_context(
                        &json_obj(json!({"selectionGrant": warm_grant})),
                        &ctx,
                        scripted.as_ref(),
                        Some(Instant::now() + Duration::from_secs(5)),
                        None,
                    )
                    .unwrap()
                    .target_token,
                "target-a"
            );
            let acq_w = leases_warm
                .handle_lease_acquire(
                    &json_obj(
                        json!({"runId": "run-warm-race", "targets": ["target-a"], "waitMs": 0}),
                    ),
                    &ctx,
                    scripted.as_ref(),
                    || false,
                    5000,
                )
                .unwrap();

            // Warm 1 idle worker in the pool first via a fast topology probe.
            assert!(
                leases_warm
                    .handle_desktop_topology_with_context(
                        scripted.as_ref(),
                        Some(Instant::now() + Duration::from_secs(2)),
                        None,
                    )
                    .is_ok()
            );

            let (entered_w, _held_w) = scripted.gate_verify_interruptible_on(1);
            let cancel_w = deskweave_platform_api::ProbeCancel::new();
            let cancel_w_bg = cancel_w.clone();
            let leases_w_ref = Arc::clone(&leases_warm);
            let ctx_w_ref = ctx.clone();
            let d_w_ref = Arc::clone(&scripted);
            let lid_w = acq_w.lease_id.clone();
            let blocked_h = thread::spawn(move || {
                leases_w_ref.handle_lease_renew_with_context(
                    &json_obj(json!({"leaseId": lid_w, "generation": acq_w.generation})),
                    &ctx_w_ref,
                    d_w_ref.as_ref(),
                    Instant::now() + Duration::from_secs(5),
                    Some(cancel_w_bg),
                )
            });

            // Dispatch a concurrent non-blocked topology probe right alongside the blocked verify probe.
            let topo_res = leases_warm.handle_desktop_topology_with_context(
                scripted.as_ref(),
                Some(Instant::now() + Duration::from_millis(500)),
                None,
            );
            assert!(
                topo_res.is_ok(),
                "concurrent probe starved behind blocked warm worker: {topo_res:?}"
            );

            entered_w
                .recv_timeout(Duration::from_secs(2))
                .expect("blocked verify probe did not start");
            cancel_w.cancel();
            assert_eq!(
                blocked_h.join().unwrap().unwrap_err().code,
                "SESSION_UNAVAILABLE"
            );
            wait_until_probe_workers_idle(&leases_warm);
        }
    }

    #[test]
    fn ipc_lease_release_cancels_blocked_pause_checkpoint_probe_and_recovers_capacity() {
        // 1. Real IPC test: lease.pause checkpoint pointer probe blocked for 24h; release on the SAME
        //    open IPC connection (without disconnecting or releasing the probe gate) cancels the probe,
        //    reclaims ProbeExecutor capacity immediately, and subsequent probes on the connection succeed.
        {
            let (server_stream, client_stream) = MemStream::pair();
            let (mut c_reader, mut c_writer) = client_stream.split().unwrap();
            let stop = StopSignal::new().unwrap();
            let client_stop = StopSignal::new().unwrap();
            let (topo, caps) = macos_topology_and_caps();
            let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
            scripted
                .inner
                .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
            let ctx = initial_ctx();
            let leases = Arc::new(LeaseCoordinator::new());
            let dummy_key = SigningKey::from_bytes(&[0_u8; 32]).verifying_key();
            let authority = ConfirmationAuthority {
                verification_key: dummy_key,
                owner_identity: ["test".to_owned(), "test".to_owned()],
                scope: "test".to_owned(),
            };
            let server = {
                let ctx_s = ctx.clone();
                let d = Arc::clone(&scripted) as Arc<dyn DesktopSession>;
                let l = Arc::clone(&leases);
                let draining: Arc<dyn Fn() -> bool + Send + Sync> = Arc::new(|| false);
                let s = stop.clone();
                thread::spawn(move || {
                    serve_session_with_coordinator(
                        server_stream,
                        &ctx_s,
                        &authority,
                        d,
                        l,
                        draining,
                        FRAME_READ_TIMEOUT,
                        &s,
                        None,
                    )
                })
            };

            let send_and_recv = |reader: &mut MemReader, writer: &mut MemWriter, req: &Value| {
                write_json_frame(writer, req, &client_stop).unwrap();
                read_json_frame(reader, &client_stop).unwrap()
            };

            assert_eq!(
                send_and_recv(
                    &mut c_reader,
                    &mut c_writer,
                    &json!({
                        "protocolVersion": "1.0",
                        "kind": "request",
                        "id": "pr-bind",
                        "session": ctx.session_id,
                        "workspace": ctx.workspace_id,
                        "method": "target.bind",
                        "deadlineMs": 5000,
                        "params": {"selectionGrant": "grant-a"}
                    }),
                )["ok"],
                true
            );
            let acq = send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "pr-acq",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.acquire",
                    "deadlineMs": 5000,
                    "params": {"runId": "run-pr", "targets": ["target-a"], "waitMs": 0}
                }),
            );
            assert_eq!(acq["ok"], true);
            let lid = acq["result"]["leaseId"].as_str().unwrap().to_owned();
            let lgen = acq["result"]["generation"].as_u64().unwrap();

            // First interruptible pointer call after resetting the gate is lease.pause checkpoint probe.
            let (entered_pause_probe, _held_pause_probe) =
                scripted.gate_pointer_interruptible_on(1);
            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "pr-pause",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.pause",
                    "deadlineMs": MAX_DEADLINE_MS,
                    "params": {"leaseId": lid, "generation": lgen}
                }),
                &client_stop,
            )
            .unwrap();
            entered_pause_probe
                .recv_timeout(Duration::from_secs(2))
                .expect("lease.pause checkpoint probe did not start");
            assert_eq!(leases.active_probe_workers(), 1);

            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "pr-release",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "lease.release",
                    "deadlineMs": 2000,
                    "params": {"leaseId": lid, "generation": lgen, "reason": "cancelled"}
                }),
                &client_stop,
            )
            .unwrap();

            let mut replies = std::collections::BTreeMap::new();
            for _ in 0..2 {
                let frame = read_json_frame(&mut c_reader, &client_stop).unwrap();
                let rid = frame["replyTo"].as_str().unwrap().to_owned();
                replies.insert(rid, frame);
            }
            assert_eq!(replies["pr-release"]["ok"], true);
            assert_eq!(replies["pr-pause"]["ok"], false);
            assert_eq!(replies["pr-pause"]["error"]["code"], "LEASE_EXPIRED");
            wait_until_probe_workers_idle(&leases);

            // Connection remains open and subsequent native probe succeeds.
            let topo_after = send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "pr-topo-after",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "desktop.topology",
                    "deadlineMs": 5000,
                    "params": {}
                }),
            );
            assert_eq!(topo_after["ok"], true);

            drop(c_reader);
            drop(c_writer);
            server.join().unwrap().unwrap();
        }

        // 2. TTL expiry & emergency lock also cancel blocked pause checkpoint probes and recover pool.
        for trigger_emergency in [false, true] {
            let (topo, caps) = macos_topology_and_caps();
            let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
            scripted
                .inner
                .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
            let leases = Arc::new(LeaseCoordinator::new());
            leases.attach_desktop(Arc::clone(&scripted) as Arc<dyn DesktopSession>);
            let stop = StopSignal::new().unwrap();
            let ctx = make_ctx("sess-pause-bg", "ws-pause-bg");
            let bind = leases
                .handle_target_bind_with_context(
                    &json_obj(json!({"selectionGrant": "grant-a"})),
                    &ctx,
                    scripted.as_ref(),
                    Some(Instant::now() + Duration::from_secs(5)),
                    None,
                )
                .unwrap();
            let acq = leases
                .handle_lease_acquire(
                    &json_obj(
                        json!({"runId": "run-p-bg", "targets": [bind.target_token], "waitMs": 0}),
                    ),
                    &ctx,
                    scripted.as_ref(),
                    || false,
                    5000,
                )
                .unwrap();

            let (entered_pause_probe, _held_pause_probe) =
                scripted.gate_pointer_interruptible_on(1);
            let pause_h = {
                let l_ref = Arc::clone(&leases);
                let c_ref = ctx.clone();
                let d_ref = Arc::clone(&scripted);
                let lid = acq.lease_id.clone();
                thread::spawn(move || {
                    l_ref.handle_lease_pause_with_context(
                        &json_obj(json!({"leaseId": lid, "generation": acq.generation})),
                        &c_ref,
                        d_ref.as_ref(),
                        Instant::now() + Duration::from_secs(10),
                        None,
                    )
                })
            };
            entered_pause_probe
                .recv_timeout(Duration::from_secs(2))
                .expect("pause probe did not start");

            let exp_h = {
                let l_ref = Arc::clone(&leases);
                let d_ref = Arc::clone(&scripted) as Arc<dyn DesktopSession>;
                let s_ref = stop.clone();
                thread::spawn(move || l_ref.drive_expiry_loop(d_ref.as_ref(), &s_ref))
            };
            if trigger_emergency {
                scripted.inner.emergency().trigger_lock().unwrap();
            } else {
                scripted.inner.fake_clock().advance_us(3_000_000);
            }
            let pause_err = pause_h.join().unwrap().unwrap_err();
            if trigger_emergency {
                assert_eq!(pause_err.code, "RESOURCE_DENIED");
            } else {
                assert_eq!(pause_err.code, "LEASE_EXPIRED");
            }
            wait_until_probe_workers_idle(&leases);
            stop.trigger();
            leases.notify_all();
            exp_h.join().unwrap();
        }
    }

    #[test]
    fn ipc_blocked_desktop_capabilities_does_not_block_pause_or_release() {
        use deskweave_platform_api::{HeldInput, compute_segment_payload_hash};

        let (server_stream, client_stream) = MemStream::pair();
        let (mut c_reader, mut c_writer) = client_stream.split().unwrap();
        let stop = StopSignal::new().unwrap();
        let client_stop = StopSignal::new().unwrap();
        let (topo, caps) = macos_topology_and_caps();
        let scripted = Arc::new(ScriptedDesktop::new(caps, Ok(topo)));
        scripted
            .inner
            .register_grant("grant-a", target_desc("target-a", "2099-01-01T00:00:00Z"));
        let ctx = initial_ctx();
        let leases = Arc::new(LeaseCoordinator::new());
        let dummy_key = SigningKey::from_bytes(&[0_u8; 32]).verifying_key();
        let authority = ConfirmationAuthority {
            verification_key: dummy_key,
            owner_identity: ["test".to_owned(), "test".to_owned()],
            scope: "test".to_owned(),
        };
        let (done_tx, done_rx) = mpsc::channel();
        let server = {
            let ctx_s = ctx.clone();
            let d = Arc::clone(&scripted) as Arc<dyn DesktopSession>;
            let l = Arc::clone(&leases);
            let draining: Arc<dyn Fn() -> bool + Send + Sync> = Arc::new(|| false);
            let s = stop.clone();
            thread::spawn(move || {
                let res = serve_session_with_coordinator(
                    server_stream,
                    &ctx_s,
                    &authority,
                    d,
                    l,
                    draining,
                    FRAME_READ_TIMEOUT,
                    &s,
                    None,
                );
                let _ = done_tx.send(res);
            })
        };

        let send_and_recv = |reader: &mut MemReader, writer: &mut MemWriter, req: &Value| {
            write_json_frame(writer, req, &client_stop).unwrap();
            read_json_frame(reader, &client_stop).unwrap()
        };

        assert_eq!(
            send_and_recv(
                &mut c_reader,
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "cap-bind-init",
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "target.bind",
                    "deadlineMs": 5000,
                    "params": {"selectionGrant": "grant-a"}
                }),
            )["ok"],
            true
        );
        let acq = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "cap-acq",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.acquire",
                "deadlineMs": 5000,
                "params": {"runId": "run-cap-ipc", "targets": ["target-a"], "waitMs": 0}
            }),
        );
        assert_eq!(acq["ok"], true);
        let lid = acq["result"]["leaseId"].as_str().unwrap().to_owned();
        let lgen = acq["result"]["generation"].as_u64().unwrap();

        let kd = json!({
            "id": "cap-kd",
            "title": "能力探测阻塞期间暂停并释放",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {}
        });
        let h_kd = compute_segment_payload_hash("target-a", &kd, None).unwrap();
        let seg_res = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "cap-seg",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "segment.submit",
                "deadlineMs": 5000,
                "params": {
                    "leaseId": lid,
                    "generation": lgen,
                    "segmentId": "seg-cap-1",
                    "targetToken": "target-a",
                    "payloadHash": h_kd,
                    "operation": kd
                }
            }),
        );
        assert_eq!(seg_res["ok"], true);

        // Hold all 4 MAX_IN_FLIGHT_QUERY slots using 24h desktop.capabilities requests.
        let (entered_caps, _held_caps) =
            scripted.hold_first_n_capabilities_interruptible(MAX_IN_FLIGHT_QUERY);
        for idx in 0..MAX_IN_FLIGHT_QUERY {
            write_json_frame(
                &mut c_writer,
                &json!({
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": format!("cap-block-{idx}"),
                    "session": ctx.session_id,
                    "workspace": ctx.workspace_id,
                    "method": "desktop.capabilities",
                    "deadlineMs": MAX_DEADLINE_MS,
                    "params": {}
                }),
                &client_stop,
            )
            .unwrap();
            entered_caps
                .recv_timeout(Duration::from_secs(2))
                .expect("desktop.capabilities probe did not start");
        }

        // A 5th desktop.capabilities request must fail immediately with LIMIT_EXCEEDED without
        // disturbing release/pause control capacity.
        let overflow = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "cap-overflow",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "desktop.capabilities",
                "deadlineMs": 5000,
                "params": {}
            }),
        );
        assert_eq!(overflow["replyTo"], "cap-overflow");
        assert_eq!(overflow["ok"], false);
        assert_eq!(overflow["error"]["code"], "LIMIT_EXCEEDED");

        // While all 4 desktop.capabilities probes remain blocked, pause & release on the SAME
        // connection must succeed immediately and release held keys.
        let pause_reply = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "cap-pause",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.pause",
                "deadlineMs": 5000,
                "params": {"leaseId": lid, "generation": lgen}
            }),
        );
        assert_eq!(pause_reply["replyTo"], "cap-pause");
        assert_eq!(pause_reply["ok"], true);
        assert_eq!(
            scripted.inner.released_batches().last().unwrap(),
            &vec![HeldInput::Key {
                key: "ShiftLeft".to_owned(),
            }]
        );

        let release_reply = send_and_recv(
            &mut c_reader,
            &mut c_writer,
            &json!({
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "cap-release",
                "session": ctx.session_id,
                "workspace": ctx.workspace_id,
                "method": "lease.release",
                "deadlineMs": 5000,
                "params": {"leaseId": lid, "generation": lgen, "reason": "cancelled"}
            }),
        );
        assert_eq!(release_reply["replyTo"], "cap-release");
        assert_eq!(release_reply["ok"], true);

        drop(c_reader);
        drop(c_writer);
        done_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("serve_session blocked on 24h desktop.capabilities")
            .unwrap();
        server.join().unwrap();
        wait_until_probe_workers_idle(&leases);
    }

    #[test]
    fn probe_executor_recovers_capacity_after_multi_step_deadline_and_cancel() {
        use deskweave_platform_api::ProbeDeadline;
        use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

        struct MultiStepDesktop {
            inner: FakeDesktopSession,
            steps_started: AtomicUsize,
            block_step: usize,
            block_once: AtomicBool,
            started_tx: Mutex<Option<mpsc::Sender<()>>>,
        }

        impl DesktopSession for MultiStepDesktop {
            fn os(&self) -> PlatformOs {
                self.inner.os()
            }
            fn arch(&self) -> PlatformArch {
                self.inner.arch()
            }
            fn backend(&self) -> BackendKind {
                self.inner.backend()
            }
            fn backend_version(&self) -> &str {
                self.inner.backend_version()
            }
            fn capabilities(&self) -> CapabilitySnapshot {
                self.inner.capabilities()
            }
            fn capabilities_with_deadline(
                &self,
                probe: &ProbeDeadline,
            ) -> Result<CapabilitySnapshot, PlatformError> {
                probe.check()?;
                for step in 0..4 {
                    probe.check()?;
                    self.steps_started.fetch_add(1, Ordering::SeqCst);
                    if step == self.block_step && self.block_once.swap(false, Ordering::SeqCst) {
                        if let Some(tx) = self.started_tx.lock().unwrap().take() {
                            let _ = tx.send(());
                        }
                        probe.sleep(Duration::from_secs(10))?;
                    } else {
                        probe.sleep(Duration::from_millis(8))?;
                    }
                }
                Ok(self.inner.capabilities())
            }
            fn topology(&self) -> Result<DisplayTopology, PlatformError> {
                self.inner.topology()
            }
            fn clock(&self) -> &dyn deskweave_platform_api::InputClock {
                self.inner.clock()
            }
            fn targets(&self) -> &dyn deskweave_platform_api::TargetBinding {
                self.inner.targets()
            }
            fn capture(&self) -> &dyn deskweave_platform_api::CaptureSource {
                self.inner.capture()
            }
            fn recorder(&self) -> &dyn deskweave_platform_api::InputRecorder {
                self.inner.recorder()
            }
            fn emitter(&self) -> &dyn deskweave_platform_api::InputEmitter {
                self.inner.emitter()
            }
            fn emergency(&self) -> &dyn deskweave_platform_api::EmergencyControl {
                self.inner.emergency()
            }
            fn credentials(&self) -> &dyn deskweave_platform_api::CredentialStore {
                self.inner.credentials()
            }
        }

        // 1. Short shared deadline aborts mid-chain without running subsequent steps and recovers pool.
        let (topo, caps) = macos_topology_and_caps();
        let desktop_short = Arc::new(MultiStepDesktop {
            inner: FakeDesktopSession::new(caps.clone(), Ok(topo.clone())),
            steps_started: AtomicUsize::new(0),
            block_step: 1,
            block_once: AtomicBool::new(true),
            started_tx: Mutex::new(None),
        });
        let leases_short = Arc::new(LeaseCoordinator::new());
        leases_short.attach_desktop(Arc::clone(&desktop_short) as Arc<dyn DesktopSession>);
        let short_err = leases_short
            .handle_desktop_capabilities_with_context(
                desktop_short.as_ref(),
                Some(Instant::now() + Duration::from_millis(25)),
                None,
            )
            .unwrap_err();
        assert_eq!(short_err.code, "DEADLINE_EXCEEDED");
        assert!(desktop_short.steps_started.load(Ordering::SeqCst) <= 2);
        wait_until_probe_workers_idle(&leases_short);

        // 2. Concurrent cancellation aborts blocked multi-step chain immediately and recovers pool.
        let (started_tx, started_rx) = mpsc::channel();
        let desktop_cancel = Arc::new(MultiStepDesktop {
            inner: FakeDesktopSession::new(caps, Ok(topo)),
            steps_started: AtomicUsize::new(0),
            block_step: 0,
            block_once: AtomicBool::new(true),
            started_tx: Mutex::new(Some(started_tx)),
        });
        let leases_cancel = Arc::new(LeaseCoordinator::new());
        leases_cancel.attach_desktop(Arc::clone(&desktop_cancel) as Arc<dyn DesktopSession>);
        let cancel = deskweave_platform_api::ProbeCancel::new();
        let cancel_bg = cancel.clone();
        let leases_ref = Arc::clone(&leases_cancel);
        let d_ref = Arc::clone(&desktop_cancel);
        let h = thread::spawn(move || {
            leases_ref.handle_desktop_capabilities_with_context(
                d_ref.as_ref(),
                Some(Instant::now() + Duration::from_secs(5)),
                Some(cancel_bg),
            )
        });
        started_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("multi-step probe did not start");
        cancel.cancel();
        assert_eq!(h.join().unwrap().unwrap_err().code, "SESSION_UNAVAILABLE");
        wait_until_probe_workers_idle(&leases_cancel);
        assert_eq!(desktop_cancel.steps_started.load(Ordering::SeqCst), 1);

        // Clean follow-up probe with unblocked step succeeds after capacity recovery.
        let ok_caps = leases_cancel.handle_desktop_capabilities_with_context(
            desktop_cancel.as_ref(),
            Some(Instant::now() + Duration::from_secs(5)),
            None,
        );
        assert!(ok_caps.is_ok());
        assert_eq!(desktop_cancel.steps_started.load(Ordering::SeqCst), 5);
        assert_eq!(leases_cancel.active_probe_workers(), 0);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn linux_desktop_session_deadline_and_cancel_recover_probe_executor_capacity() {
        use deskweave_platform_api::PlatformArch;
        use deskweave_platform_linux_wayland::{
            LinuxDesktopSession, resolve_portal_bus_endpoint_with_deadline,
        };
        use std::sync::atomic::{AtomicUsize, Ordering};

        let touched_sockets = Arc::new(AtomicUsize::new(0));
        let (first_started_tx, first_started_rx) = mpsc::channel();
        let touched_for_probe = Arc::clone(&touched_sockets);
        let linux_session = Arc::new(LinuxDesktopSession::with_deadline_probe(
            PlatformArch::X64,
            move |probe| {
                let t = Arc::clone(&touched_for_probe);
                let started = first_started_tx.clone();
                let _ = resolve_portal_bus_endpoint_with_deadline(
                    Some("unix:path=/tmp/dw-p1;unix:path=/tmp/dw-p2"),
                    probe,
                    move |_path, p| {
                        if t.fetch_add(1, Ordering::SeqCst) == 0 {
                            let _ = started.send(());
                        }
                        p.sleep(Duration::from_secs(10))?;
                        Ok(None::<()>)
                    },
                    |_| Ok(None),
                )?;
                Ok(Default::default())
            },
        ));
        let leases = Arc::new(LeaseCoordinator::new());
        leases.attach_desktop(Arc::clone(&linux_session) as Arc<dyn DesktopSession>);

        // 1. Cancelled multi-socket Linux session probe stops at socket 1 and reclaims worker.
        let cancel = deskweave_platform_api::ProbeCancel::new();
        let cancel_bg = cancel.clone();
        let leases_ref = Arc::clone(&leases);
        let ds_ref = Arc::clone(&linux_session);
        let h = thread::spawn(move || {
            leases_ref.handle_desktop_capabilities_with_context(
                ds_ref.as_ref(),
                Some(Instant::now() + Duration::from_secs(5)),
                Some(cancel_bg),
            )
        });
        first_started_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("linux capabilities probe did not start");
        cancel.cancel();
        assert_eq!(h.join().unwrap().unwrap_err().code, "SESSION_UNAVAILABLE");
        wait_until_probe_workers_idle(&leases);
        assert_eq!(touched_sockets.load(Ordering::SeqCst), 1);

        // 2. Short shared deadline aborts mid-chain and reclaims worker capacity.
        let short_err = leases
            .handle_desktop_capabilities_with_context(
                linux_session.as_ref(),
                Some(Instant::now() + Duration::from_millis(15)),
                None,
            )
            .unwrap_err();
        assert_eq!(short_err.code, "DEADLINE_EXCEEDED");
        wait_until_probe_workers_idle(&leases);
    }
    #[cfg(target_os = "macos")]
    #[test]
    fn macos_capability_probe_deadline_and_cancel_reclaim_worker_capacity() {
        use deskweave_platform_macos::{
            MacOsBackend, MacOsPermissionFacts, MacOsProbeState, MacOsSessionFacts, PermissionGrant,
        };
        use std::sync::atomic::{AtomicBool, Ordering};

        let facts = MacOsProbeState {
            session: MacOsSessionFacts {
                graphical_session: true,
            },
            permissions: MacOsPermissionFacts {
                screen_recording: PermissionGrant::Granted,
                input_monitoring: PermissionGrant::Granted,
                accessibility: PermissionGrant::Granted,
            },
        };
        let (started_tx, started_rx) = mpsc::channel();
        let block_once = Arc::new(AtomicBool::new(true));
        let block_probe = Arc::clone(&block_once);
        let backend = Arc::new(MacOsBackend::with_deadline_probe(
            PlatformArch::current(),
            move |probe| {
                if block_probe.swap(false, Ordering::SeqCst) {
                    started_tx.send(()).unwrap();
                    probe.sleep(Duration::from_secs(30))?;
                }
                Ok(facts)
            },
        ));
        let invalidated_backend = Arc::clone(&backend);
        assert_capability_probe_cancellation_recovers(
            Arc::clone(&backend) as Arc<dyn DesktopSession>,
            started_rx,
            move || invalidated_backend.invalidate(),
            PlatformOs::Macos,
        );

        let (started_tx, started_rx) = mpsc::channel();
        let block_once = Arc::new(AtomicBool::new(true));
        let block_probe = Arc::clone(&block_once);
        let deadline_backend = Arc::new(MacOsBackend::with_deadline_probe(
            PlatformArch::current(),
            move |probe| {
                if block_probe.swap(false, Ordering::SeqCst) {
                    started_tx.send(()).unwrap();
                    probe.sleep(Duration::from_secs(30))?;
                }
                Ok(facts)
            },
        ));
        assert_capability_probe_deadline_recovers(
            Arc::clone(&deadline_backend) as Arc<dyn DesktopSession>,
            started_rx,
            PlatformOs::Macos,
        );
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn macos_topology_session_probe_deadline_and_cancel_reclaim_worker_capacity() {
        use deskweave_platform_macos::{
            MacOsBackend, MacOsPermissionFacts, MacOsProbeState, MacOsSessionFacts, PermissionGrant,
        };
        use std::sync::atomic::{AtomicBool, Ordering};

        let facts = MacOsProbeState {
            session: MacOsSessionFacts {
                graphical_session: true,
            },
            permissions: MacOsPermissionFacts {
                screen_recording: PermissionGrant::Granted,
                input_monitoring: PermissionGrant::Granted,
                accessibility: PermissionGrant::Granted,
            },
        };

        let (started_tx, started_rx) = mpsc::channel();
        let block_once = Arc::new(AtomicBool::new(true));
        let block_session_probe = Arc::clone(&block_once);
        let cancel_backend = Arc::new(MacOsBackend::with_deadline_session_probe(
            PlatformArch::current(),
            move |probe| {
                probe.check()?;
                Ok(facts)
            },
            move |probe| {
                if block_session_probe.swap(false, Ordering::SeqCst) {
                    started_tx.send(()).unwrap();
                    probe.sleep(Duration::from_secs(30))?;
                }
                Ok(true)
            },
            Duration::from_secs(60),
        ));
        assert_topology_probe_cancellation_recovers(
            Arc::clone(&cancel_backend) as Arc<dyn DesktopSession>,
            started_rx,
        );

        let (started_tx, started_rx) = mpsc::channel();
        let block_once = Arc::new(AtomicBool::new(true));
        let block_session_probe = Arc::clone(&block_once);
        let deadline_backend = Arc::new(MacOsBackend::with_deadline_session_probe(
            PlatformArch::current(),
            move |probe| {
                probe.check()?;
                Ok(facts)
            },
            move |probe| {
                if block_session_probe.swap(false, Ordering::SeqCst) {
                    started_tx.send(()).unwrap();
                    probe.sleep(Duration::from_secs(30))?;
                }
                Ok(true)
            },
            Duration::from_secs(60),
        ));
        assert_topology_probe_deadline_recovers(
            Arc::clone(&deadline_backend) as Arc<dyn DesktopSession>,
            started_rx,
        );
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn macos_uninterruptible_session_probe_isolated_from_generic_probe_workers() {
        use deskweave_platform_api::ProbeCancel;
        use deskweave_platform_macos::{
            MacOsBackend, MacOsPermissionFacts, MacOsProbeState, MacOsSessionFacts, PermissionGrant,
        };
        use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

        let facts = MacOsProbeState {
            session: MacOsSessionFacts {
                graphical_session: true,
            },
            permissions: MacOsPermissionFacts {
                screen_recording: PermissionGrant::Granted,
                input_monitoring: PermissionGrant::Granted,
                accessibility: PermissionGrant::Granted,
            },
        };
        let (started_tx, started_rx) = mpsc::channel();
        let release = Arc::new((Mutex::new(false), Condvar::new()));
        let active = Arc::new(AtomicUsize::new(0));
        let block_once = Arc::new(AtomicBool::new(true));
        let release_probe = Arc::clone(&release);
        let active_probe = Arc::clone(&active);
        let block_once_probe = Arc::clone(&block_once);
        let backend = Arc::new(MacOsBackend::with_deadline_session_probe(
            PlatformArch::Arm64,
            move |probe| {
                probe.check()?;
                Ok(facts)
            },
            move |_probe| {
                active_probe.fetch_add(1, Ordering::SeqCst);
                if block_once_probe.swap(false, Ordering::SeqCst) {
                    started_tx.send(()).unwrap();
                    let (lock, changed) = &*release_probe;
                    let mut released = lock.lock().unwrap();
                    while !*released {
                        released = changed.wait(released).unwrap();
                    }
                }
                active_probe.fetch_sub(1, Ordering::SeqCst);
                Ok(true)
            },
            Duration::from_secs(60),
        ));
        let leases = Arc::new(LeaseCoordinator::new());
        let desktop = Arc::clone(&backend) as Arc<dyn DesktopSession>;
        leases.attach_desktop(Arc::clone(&desktop));

        let cancel = ProbeCancel::new();
        let cancel_for_call = cancel.clone();
        let leases_for_call = Arc::clone(&leases);
        let desktop_for_call = Arc::clone(&desktop);
        let topology_call = thread::spawn(move || {
            leases_for_call.handle_desktop_topology_with_context(
                desktop_for_call.as_ref(),
                Some(Instant::now() + Duration::from_secs(5)),
                Some(cancel_for_call),
            )
        });
        started_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("uninterruptible macOS session probe did not start");
        assert_eq!(active.load(Ordering::SeqCst), 1);

        let (capabilities_tx, capabilities_rx) = mpsc::channel();
        let leases_for_capabilities = Arc::clone(&leases);
        let desktop_for_capabilities = Arc::clone(&desktop);
        let capabilities_call = thread::spawn(move || {
            let result = leases_for_capabilities.handle_desktop_capabilities_with_context(
                desktop_for_capabilities.as_ref(),
                Some(Instant::now() + Duration::from_secs(1)),
                None,
            );
            let _ = capabilities_tx.send(result.is_ok());
            result
        });
        assert!(
            capabilities_rx
                .recv_timeout(Duration::from_millis(500))
                .expect("capability probe was blocked by the session FFI")
        );
        capabilities_call
            .join()
            .unwrap()
            .unwrap()
            .validate()
            .unwrap();

        let (invalidate_tx, invalidate_rx) = mpsc::channel();
        let backend_for_invalidate = Arc::clone(&backend);
        let invalidate_call = thread::spawn(move || {
            backend_for_invalidate.invalidate();
            invalidate_tx.send(()).unwrap();
        });
        invalidate_rx
            .recv_timeout(Duration::from_millis(250))
            .expect("invalidate waited for the uninterruptible session FFI");
        invalidate_call.join().unwrap();

        cancel.cancel();
        let error = topology_call.join().unwrap().unwrap_err();
        assert_eq!(error.code, "SESSION_UNAVAILABLE");
        wait_until_probe_workers_idle(&leases);
        assert_eq!(leases.active_probe_workers(), 0);
        assert_eq!(active.load(Ordering::SeqCst), 1);

        {
            let (lock, changed) = &*release;
            *lock.lock().unwrap() = true;
            changed.notify_all();
        }
        let recovery_deadline = Instant::now() + Duration::from_secs(2);
        while active.load(Ordering::SeqCst) != 0 && Instant::now() < recovery_deadline {
            thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(active.load(Ordering::SeqCst), 0);

        let recovered = leases
            .handle_desktop_topology_with_context(
                backend.as_ref(),
                Some(Instant::now() + Duration::from_secs(2)),
                None,
            )
            .unwrap_err();
        assert_eq!(recovered.code, "CAPABILITY_NOT_IMPLEMENTED");
        assert_eq!(leases.active_probe_workers(), 0);
    }

    #[cfg(windows)]
    #[test]
    fn windows_capability_probe_deadline_and_cancel_reclaim_worker_capacity() {
        use deskweave_platform_windows::{WindowsBackend, WindowsSessionFacts};
        use std::sync::atomic::{AtomicBool, Ordering};

        let facts = WindowsSessionFacts {
            interactive_session: true,
            desktop_name: Some("Default".to_owned()),
        };
        let cancel_facts = facts.clone();
        let (started_tx, started_rx) = mpsc::channel();
        let block_once = Arc::new(AtomicBool::new(true));
        let block_probe = Arc::clone(&block_once);
        let backend = Arc::new(WindowsBackend::with_deadline_probe(
            PlatformArch::current(),
            move |probe| {
                if block_probe.swap(false, Ordering::SeqCst) {
                    started_tx.send(()).unwrap();
                    probe.sleep(Duration::from_secs(30))?;
                }
                Ok(cancel_facts.clone())
            },
        ));
        let invalidated_backend = Arc::clone(&backend);
        assert_capability_probe_cancellation_recovers(
            Arc::clone(&backend) as Arc<dyn DesktopSession>,
            started_rx,
            move || invalidated_backend.invalidate(),
            PlatformOs::Windows,
        );

        let deadline_facts = facts;
        let (started_tx, started_rx) = mpsc::channel();
        let block_once = Arc::new(AtomicBool::new(true));
        let block_probe = Arc::clone(&block_once);
        let deadline_backend = Arc::new(WindowsBackend::with_deadline_probe(
            PlatformArch::current(),
            move |probe| {
                if block_probe.swap(false, Ordering::SeqCst) {
                    started_tx.send(()).unwrap();
                    probe.sleep(Duration::from_secs(30))?;
                }
                Ok(deadline_facts.clone())
            },
        ));
        assert_capability_probe_deadline_recovers(
            Arc::clone(&deadline_backend) as Arc<dyn DesktopSession>,
            started_rx,
            PlatformOs::Windows,
        );
    }
}
