mod lease;
mod native;
mod platform;
mod protocol;
mod resource_channel;
mod resources;
mod server;

use ed25519_dalek::{Signature, VerifyingKey};
use hmac::Mac;
use std::io::{self, Read, Write};
use std::process::{self, ExitCode};
use std::time::{Duration, Instant};

use native::{DeadlineIo, Listener, StopSignal};
use protocol::{
    Bootstrap, Challenge, Hello, Ready, Registration, generate_session_id, is_hex, parse_object,
    read_frame, valid_workspace_id, write_frame,
};
use server::{FRAME_READ_TIMEOUT, HANDSHAKE_TIMEOUT, MAX_CLIENTS, ServerConfig, SessionContext};

const BOOTSTRAP_TIMEOUT: Duration = Duration::from_secs(15);

#[cfg(all(feature = "test-authority", not(debug_assertions)))]
compile_error!("test-authority requires a debug test build");

fn verification_key() -> io::Result<VerifyingKey> {
    #[cfg(feature = "test-authority")]
    {
        Ok(ed25519_dalek::SigningKey::from_bytes(&[0x5a; 32]).verifying_key())
    }
    #[cfg(not(feature = "test-authority"))]
    {
        let encoded = option_env!("DESKWEAVE_AGENT_AUTHORITY_KEY")
            .filter(|value| is_hex(value))
            .ok_or(io::ErrorKind::PermissionDenied)?;
        let mut bytes = [0; 32];
        for (index, value) in bytes.iter_mut().enumerate() {
            *value = u8::from_str_radix(&encoded[index * 2..index * 2 + 2], 16)
                .map_err(|_| io::ErrorKind::InvalidData)?;
        }
        VerifyingKey::from_bytes(&bytes).map_err(|_| io::ErrorKind::InvalidData.into())
    }
}

fn authenticate(
    channel: &mut (impl Read + Write),
    bootstrap: &Bootstrap,
    owner: &[String; 2],
    verification_key: &VerifyingKey,
) -> io::Result<Registration> {
    let mut nonce = [0; 32];
    getrandom::fill(&mut nonce).map_err(|_| io::ErrorKind::Other)?;
    write_frame(
        channel,
        &Challenge {
            kind: "agent.challenge",
            nonce,
        },
    )?;
    let hello: Hello = read_frame(channel)?.ok_or(io::ErrorKind::UnexpectedEof)?;
    if hello.kind != "agent.hello" {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    bootstrap
        .proof(b"engine", None, None)
        .verify_slice(&hello.proof)
        .map_err(|_| io::ErrorKind::PermissionDenied)?;
    let signature =
        Signature::from_slice(&hello.signature).map_err(|_| io::ErrorKind::PermissionDenied)?;
    verification_key
        .verify_strict(hello.registration.as_bytes(), &signature)
        .map_err(|_| io::ErrorKind::PermissionDenied)?;
    let registration: Registration = parse_object(hello.registration.as_bytes())?;
    if registration.kind != "deskweave/agent-registration/v1"
        || registration.agent_pid != process::id()
        || registration.engine_pid != bootstrap.engine_pid
        || registration.agent_epoch != bootstrap.agent_epoch
        || !valid_workspace_id(&registration.workspace_id)
        || registration.owner != *owner
        || !is_hex(&registration.scope)
        || registration.nonce != nonce
    {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    Ok(registration)
}

fn answer(
    channel: &mut impl Write,
    bootstrap: &Bootstrap,
    address: Option<&str>,
    session: Option<&str>,
) -> io::Result<()> {
    let (kind, role) = match address {
        Some(_) => ("agent.ready", b"agent".as_slice()),
        None => ("agent.busy", b"busy".as_slice()),
    };
    write_frame(
        channel,
        &Ready {
            kind,
            agent_epoch: &bootstrap.agent_epoch,
            address,
            session,
            proof: bootstrap
                .proof(role, address, session)
                .finalize()
                .into_bytes()
                .into(),
        },
    )
}

fn busy(channel: &mut (impl Read + Write), bootstrap: &Bootstrap) -> io::Result<()> {
    answer(channel, bootstrap, None, None)?;
    if channel.read(&mut [0])? == 0 {
        Ok(())
    } else {
        Err(io::ErrorKind::PermissionDenied.into())
    }
}

fn acquire_scope<T>(
    scope: &str,
    claim: impl FnOnce(&str) -> io::Result<T>,
    channel: &mut (impl Read + Write),
    bootstrap: &Bootstrap,
) -> io::Result<Option<T>> {
    match claim(scope) {
        Ok(guard) => Ok(Some(guard)),
        Err(error)
            if matches!(
                error.kind(),
                io::ErrorKind::AlreadyExists | io::ErrorKind::AddrInUse
            ) =>
        {
            busy(channel, bootstrap)?;
            Ok(None)
        }
        Err(error) => Err(error),
    }
}

#[cfg(target_os = "linux")]
fn install_shortcut_retry_signal() -> io::Result<()> {
    extern "C" fn retry(_: libc::c_int) {
        deskweave_platform_linux_wayland::request_wayland_shortcut_retry();
    }
    // SAFETY: the C handler performs only a lock-free atomic operation. Install before
    // bootstrap so an authenticated running Agent on any Linux backend can receive SIGUSR1.
    unsafe {
        let mut action: libc::sigaction = std::mem::zeroed();
        action.sa_sigaction = retry as *const () as libc::sighandler_t;
        action.sa_flags = libc::SA_RESTART;
        if libc::sigemptyset(&mut action.sa_mask) != 0
            || libc::sigaction(libc::SIGUSR1, &action, std::ptr::null_mut()) != 0
        {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(())
}

#[cfg(all(target_os = "macos", feature = "test-authority", debug_assertions))]
fn test_latch_socket() -> Option<std::os::unix::net::UnixDatagram> {
    use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
    use std::os::unix::net::UnixDatagram;

    let mut args = std::env::args_os().skip(1);
    if args.next()? != "--test-native-emergency-hotkey" {
        return None;
    }
    let arg = args.next()?;
    let inherited: libc::c_int = arg
        .to_str()?
        .strip_prefix("--test-latch-fd=")?
        .parse()
        .ok()?;
    if inherited < 3 || args.next().is_some() {
        return None;
    }

    // SAFETY: fcntl checks the inherited descriptor and returns a fresh descriptor.
    let fd = unsafe { libc::fcntl(inherited, libc::F_DUPFD_CLOEXEC, 3) };
    if fd < 0 {
        return None;
    }
    // SAFETY: the successful duplication transferred ownership of this descriptor.
    let owned = unsafe { OwnedFd::from_raw_fd(fd) };
    let mut kind: libc::c_int = 0;
    let mut size = std::mem::size_of_val(&kind) as libc::socklen_t;
    // SAFETY: both output buffers are live and sized for the socket type query.
    let result = unsafe {
        libc::getsockopt(
            owned.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_TYPE,
            (&raw mut kind).cast(),
            &raw mut size,
        )
    };
    if result != 0 || kind != libc::SOCK_DGRAM {
        return None;
    }
    let socket = UnixDatagram::from(owned);
    if !socket.local_addr().ok()?.is_unnamed() || !socket.peer_addr().ok()?.is_unnamed() {
        return None;
    }

    // SAFETY: the fixture descriptor is open; keep it out of later execs.
    if unsafe { libc::fcntl(inherited, libc::F_SETFD, libc::FD_CLOEXEC) } < 0 {
        return None;
    }
    Some(socket)
}

fn run() -> io::Result<()> {
    #[cfg(all(target_os = "macos", feature = "test-authority", debug_assertions))]
    let test_latch_socket = test_latch_socket();
    #[cfg(target_os = "linux")]
    install_shortcut_retry_signal()?;
    let verification_key = verification_key()?;
    let bootstrap: Bootstrap =
        read_frame(&mut io::stdin().lock())?.ok_or(io::ErrorKind::UnexpectedEof)?;
    bootstrap.check()?;
    let owner = native::owner_file()?;
    let owner_identity = native::owner_identity(&owner)?;
    let stop = StopSignal::new()?;
    let mut channel = native::connect(&bootstrap.address, bootstrap.engine_pid)?;
    let deadline = Some(Instant::now() + BOOTSTRAP_TIMEOUT);
    let registration = {
        let mut io = DeadlineIo::new(&mut channel, deadline, &stop);
        authenticate(&mut io, &bootstrap, &owner_identity, &verification_key)?
    };
    let scope = {
        let mut io = DeadlineIo::new(&mut channel, deadline, &stop);
        match acquire_scope(
            &registration.scope,
            native::claim_scope,
            &mut io,
            &bootstrap,
        )? {
            Some(scope) => scope,
            None => return Ok(()),
        }
    };
    if let Err(error) = owner.try_lock().map_err(io::Error::from) {
        if error.kind() == io::ErrorKind::WouldBlock {
            let mut io = DeadlineIo::new(&mut channel, deadline, &stop);
            return busy(&mut io, &bootstrap);
        }
        return Err(error);
    }
    #[cfg(not(feature = "test-authority"))]
    let desktop = platform::current_session(bootstrap.wayland_backend.as_deref());
    #[cfg(feature = "test-authority")]
    let desktop = if let Some(mode @ ("--test-topology-desktop" | "--test-display-click")) =
        std::env::args_os()
            .nth(1)
            .as_deref()
            .and_then(std::ffi::OsStr::to_str)
    {
        let topology = serde_json::from_str(include_str!(
            "../../../examples/platform/macos-topology.json"
        ))?;
        if mode == "--test-display-click" {
            let fixture = platform::fake_display_picker(Ok(topology), true);
            fixture.disable_input_history();
            fixture as std::sync::Arc<dyn deskweave_platform_api::DesktopSession>
        } else {
            platform::fake_desktop(Ok(topology))
        }
    } else if std::env::args_os()
        .nth(1)
        .is_some_and(|arg| arg == "--test-workspace-contention")
    {
        use deskweave_platform_api::{
            BackendKind, CapabilitySnapshot, FakeDesktopSession, FeatureSet, FeatureStatus,
            PlatformArch, PlatformError, PlatformOs, TargetDescriptor, TargetKind, TargetToken,
            TopologyCoverage, TrajectoryVersion,
        };

        let mut features = FeatureSet::all(FeatureStatus::unimplemented());
        features.input_unicode_text = FeatureStatus::available();
        let fixture = FakeDesktopSession::new(
            CapabilitySnapshot {
                os: PlatformOs::Macos,
                arch: PlatformArch::Arm64,
                backend: BackendKind::MacosQuartz,
                backend_version: "0.1.0".to_owned(),
                generation: 1,
                topology_version: None,
                topology_coverage: TopologyCoverage::Unknown,
                trajectory_versions: vec![TrajectoryVersion::V1_0],
                features,
            },
            Err(PlatformError::capability_not_implemented(
                "合成工作空间竞争夹具不提供显示拓扑。",
            )),
        );
        fixture.disable_input_history();
        for side in ["a", "b"] {
            fixture.register_grant(
                format!("contention-grant-window-{side}"),
                TargetDescriptor {
                    token: TargetToken(format!("contention-target-window-{side}")),
                    display_name: format!("Test window {side}"),
                    kind: TargetKind::Window,
                    target_version: "1".to_owned(),
                    expires_at: "2099-01-01T00:00:00Z".to_owned(),
                },
            );
        }
        std::sync::Arc::new(fixture)
    } else {
        platform::current_session(bootstrap.wayland_backend.as_deref())
    };
    #[cfg(feature = "test-authority")]
    let desktop: std::sync::Arc<dyn deskweave_platform_api::DesktopSession> = if std::env::args_os()
        .nth(1)
        .is_some_and(|arg| arg == "--test-emergency-desktop")
    {
        use deskweave_platform_api::{
            FakeDesktopSession, PlatformError, TargetDescriptor, TargetKind, TargetToken,
        };
        let fixture = FakeDesktopSession::new(
            desktop.capabilities(),
            Err(PlatformError::capability_not_implemented(
                "合成急停桌面不提供显示拓扑。",
            )),
        );
        fixture.disable_input_history();
        fixture.register_grant(
            "test-grant-win-a",
            TargetDescriptor {
                token: TargetToken("target-win-a".to_owned()),
                display_name: "Test window".to_owned(),
                kind: TargetKind::Window,
                target_version: "1".to_owned(),
                expires_at: "2099-01-01T00:00:00Z".to_owned(),
            },
        );
        std::sync::Arc::new(fixture)
    } else {
        desktop
    };
    let initial_session_id = generate_session_id()?;
    let listener = Listener::bind()?;
    {
        let mut io = DeadlineIo::new(&mut channel, deadline, &stop);
        answer(
            &mut io,
            &bootstrap,
            Some(listener.address()),
            Some(&initial_session_id),
        )?;
    }
    let initial_session = SessionContext {
        agent_epoch: bootstrap.agent_epoch.clone(),
        session_id: initial_session_id,
        workspace_id: registration.workspace_id,
    };
    // Test-authority clients only reserve a system shortcut in the explicit native fixture.
    let allow_native_hotkey = !cfg!(feature = "test-authority")
        || std::env::args_os()
            .nth(1)
            .is_some_and(|arg| arg == "--test-native-emergency-hotkey");
    let native_emergency_hotkey = allow_native_hotkey
        && (cfg!(any(windows, target_os = "macos"))
            || cfg!(target_os = "linux")
                && matches!(
                    desktop.backend(),
                    deskweave_platform_api::BackendKind::LinuxX11
                        | deskweave_platform_api::BackendKind::LinuxWaylandPortal
                ));
    let config = ServerConfig {
        initial_engine_pid: bootstrap.engine_pid,
        agent_epoch: bootstrap.agent_epoch.clone(),
        scope: registration.scope,
        owner_identity,
        verification_key,
        idle_grace: bootstrap.idle_grace(),
        handshake_timeout: HANDSHAKE_TIMEOUT,
        frame_read_timeout: FRAME_READ_TIMEOUT,
        max_clients: MAX_CLIENTS,
        desktop,
        native_emergency_hotkey,
    };
    #[cfg(all(target_os = "macos", feature = "test-authority", debug_assertions))]
    if test_latch_socket.is_some() {
        deskweave_platform_api::emergency::test_latch_evidence::enable();
    }
    let result = server::run(channel, initial_session, listener, config, stop);
    drop(scope);
    result?;
    owner.unlock()?;

    #[cfg(all(target_os = "macos", feature = "test-authority", debug_assertions))]
    if let Some(socket) = test_latch_socket
        && socket.set_nonblocking(true).is_ok()
    {
        let _ = socket.send(&deskweave_platform_api::emergency::test_latch_evidence::frame());
    }
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(_) => ExitCode::FAILURE,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::native::{SessionRead, SessionStream, SessionWrite};
    use crate::protocol::{DEFAULT_IDLE_GRACE_MS, MAX_FRAME, Probe, VERSION};
    use serde_json::json;
    use std::io::Cursor;
    use std::sync::{Arc, Mutex};

    struct CursorReader {
        cursor: Arc<Mutex<Cursor<Vec<u8>>>>,
    }

    impl SessionRead for CursorReader {
        fn read_chunk(
            &mut self,
            buf: &mut [u8],
            _deadline: Option<Instant>,
            _stop: &StopSignal,
        ) -> io::Result<usize> {
            self.cursor.lock().unwrap().read(buf)
        }
    }

    struct CursorWriter {
        cursor: Arc<Mutex<Cursor<Vec<u8>>>>,
    }

    impl SessionWrite for CursorWriter {
        fn write_chunk(
            &mut self,
            buf: &[u8],
            _deadline: Option<Instant>,
            _stop: &StopSignal,
        ) -> io::Result<usize> {
            self.cursor.lock().unwrap().write(buf)
        }
    }

    struct CursorStream {
        cursor: Arc<Mutex<Cursor<Vec<u8>>>>,
    }

    impl CursorStream {
        fn new(bytes: Vec<u8>) -> Self {
            Self {
                cursor: Arc::new(Mutex::new(Cursor::new(bytes))),
            }
        }
    }

    impl SessionStream for CursorStream {
        type Reader = CursorReader;
        type Writer = CursorWriter;

        fn read_chunk(
            &mut self,
            buf: &mut [u8],
            _deadline: Option<Instant>,
            _stop: &StopSignal,
        ) -> io::Result<usize> {
            self.cursor.lock().unwrap().read(buf)
        }

        fn write_chunk(
            &mut self,
            buf: &[u8],
            _deadline: Option<Instant>,
            _stop: &StopSignal,
        ) -> io::Result<usize> {
            self.cursor.lock().unwrap().write(buf)
        }

        fn split(self) -> io::Result<(Self::Reader, Self::Writer)> {
            Ok((
                CursorReader {
                    cursor: Arc::clone(&self.cursor),
                },
                CursorWriter {
                    cursor: self.cursor,
                },
            ))
        }
    }

    fn frame(payload: &[u8]) -> Vec<u8> {
        let mut data = (payload.len() as u32).to_le_bytes().to_vec();
        data.extend(payload);
        data
    }

    #[test]
    fn frames_reject_truncation_and_out_of_budget_lengths() {
        assert!(read_frame::<Probe>(&mut &[][..]).unwrap().is_none());
        for mut partial in [&[20, 0][..], &[5, 0, 0, 0, b'{'][..]] {
            assert_eq!(
                read_frame::<Probe>(&mut partial).err().unwrap().kind(),
                io::ErrorKind::UnexpectedEof
            );
        }
        for size in [0, (MAX_FRAME + 1) as u32, u32::MAX] {
            assert_eq!(
                read_frame::<Probe>(&mut size.to_le_bytes().as_slice())
                    .err()
                    .unwrap()
                    .kind(),
                io::ErrorKind::InvalidData
            );
        }
    }

    #[test]
    fn duplicate_fields_and_old_epochs_are_rejected() {
        let duplicate = frame(br#"{"kind":"agent.ping","kind":"agent.ping","agentEpoch":"old"}"#);
        assert!(read_frame::<Probe>(&mut duplicate.as_slice()).is_err());
        let stale = frame(br#"{"kind":"agent.ping","agentEpoch":"old"}"#);
        let channel = CursorStream::new(stale);
        let stop = StopSignal::new().unwrap();
        let desktop = platform::current_session(None);
        let ctx = SessionContext {
            agent_epoch: "current".to_owned(),
            session_id: "1".repeat(32),
            workspace_id: "ws-1".to_owned(),
        };
        assert_eq!(
            server::serve_session(channel, &ctx, desktop, FRAME_READ_TIMEOUT, &stop)
                .unwrap_err()
                .kind(),
            io::ErrorKind::PermissionDenied
        );
    }

    #[test]
    fn frames_require_json_objects() {
        let array = frame(br#"["agent.ping","epoch"]"#);
        assert!(read_frame::<Probe>(&mut array.as_slice()).is_err());
        let value = json!(["agent.hello", vec![0; 32], "{}", vec![0; 64]]);
        let array = frame(&serde_json::to_vec(&value).unwrap());
        assert!(read_frame::<Hello>(&mut array.as_slice()).is_err());
        let value = json!([1, 123, "endpoint", "f".repeat(64), vec![0; 32]]);
        let array = frame(&serde_json::to_vec(&value).unwrap());
        assert!(read_frame::<Bootstrap>(&mut array.as_slice()).is_err());
    }

    fn test_bootstrap() -> Bootstrap {
        Bootstrap {
            version: VERSION,
            engine_pid: 1,
            address: String::from("endpoint"),
            agent_epoch: "a".repeat(64),
            secret: [0x11; 32],
            idle_grace_ms: DEFAULT_IDLE_GRACE_MS,
            wayland_backend: None,
        }
    }

    #[test]
    fn scope_is_exclusive_until_native_handle_closes() {
        let scope = format!("unit-{}", process::id());
        let first = native::claim_scope(&scope).unwrap();
        let error = native::claim_scope(&scope).err().unwrap();
        assert!(matches!(
            error.kind(),
            io::ErrorKind::AlreadyExists | io::ErrorKind::AddrInUse
        ));
        drop(first);
        assert!(native::claim_scope(&scope).is_ok());
    }

    #[test]
    fn scope_creation_failure_is_not_reported_as_busy() {
        let bootstrap = test_bootstrap();
        let mut channel = Cursor::new(Vec::new());
        let error = acquire_scope(
            "scope-a",
            |_| Err::<(), _>(io::Error::other("CFMessagePortCreateLocal failed")),
            &mut channel,
            &bootstrap,
        )
        .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::Other);
        assert!(channel.get_ref().is_empty());
    }

    #[test]
    fn occupied_scope_reports_busy_frame() {
        let bootstrap = test_bootstrap();
        for kind in [io::ErrorKind::AlreadyExists, io::ErrorKind::AddrInUse] {
            let mut channel = Cursor::new(Vec::new());
            let result = acquire_scope(
                "scope-a",
                |_| Err::<(), _>(kind.into()),
                &mut channel,
                &bootstrap,
            )
            .unwrap();
            assert!(result.is_none());
            let mut written = Cursor::new(channel.into_inner());
            let frame: serde_json::Value = read_frame(&mut written).unwrap().unwrap();
            assert_eq!(frame["kind"], "agent.busy");
            assert!(frame.get("address").is_none());
            assert!(frame.get("session").is_none());
        }
    }

    #[cfg(not(feature = "test-authority"))]
    #[test]
    fn unconfigured_build_has_no_authority() {
        if option_env!("DESKWEAVE_AGENT_AUTHORITY_KEY").is_none() {
            assert!(verification_key().is_err());
        }
    }
}
