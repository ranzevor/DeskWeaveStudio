use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Condvar, Mutex};
use std::time::{Duration, Instant};

use crate::capabilities::{
    BackendKind, CapabilitySnapshot, FeatureStatus, PlatformArch, PlatformOs, TopologyCoverage,
};
use crate::control::PausePoint;
use crate::emergency::{EmergencyConfirmationBinding, EmergencyLatch, EmergencySnapshot};
use crate::error::PlatformError;
use crate::ports::{
    CaptureRoi, CaptureSource, CapturedFrame, CleanupOutcome, CredentialStore, DesktopSession,
    DisplaySelection, EmergencyControl, EmergencyState, HeldInput, InputClock, InputEmitter,
    InputRecorder, NativeInputAction, ProbeDeadline, RecordedBatch, RecordingConfig,
    RecordingHandle, SubmissionOutcome, TargetBinding, TargetDescriptor, TargetKind, TargetStatus,
    TargetToken,
};
use crate::topology::{DisplayTopology, MAX_COORD_F64, PhysicalPoint};

/// Deterministic manual clock for unit and integration tests.
pub struct FakeClock {
    now_us: AtomicU64,
}

impl FakeClock {
    pub fn new(initial_us: u64) -> Self {
        Self {
            now_us: AtomicU64::new(initial_us),
        }
    }

    pub fn advance_us(&self, delta_us: u64) -> u64 {
        self.now_us.fetch_add(delta_us, Ordering::AcqRel) + delta_us
    }
}

impl InputClock for FakeClock {
    fn now_us(&self) -> u64 {
        self.now_us.load(Ordering::Acquire)
    }
}

#[derive(Default)]
struct FakeReleaseGate {
    blocked: bool,
    entered: bool,
    panics: bool,
}

#[derive(Default)]
struct InputHistory {
    submitted: Vec<(TargetToken, NativeInputAction)>,
    released: Vec<Vec<HeldInput>>,
}

enum DisplayPicker {
    ReadOnly,
    Clicks(HashMap<String, DisplaySelection>),
    Stale,
}

fn topology_changed() -> PlatformError {
    PlatformError::new(
        "DISPLAY_TOPOLOGY_CHANGED",
        "显示拓扑在选择后发生了变化，请重新选择。",
    )
}

struct FakeState {
    capabilities: CapabilitySnapshot,
    topology: Result<DisplayTopology, PlatformError>,
    submission_outcome: SubmissionOutcome,
    cleanup_outcome: CleanupOutcome,
    takeover_input_clear: bool,
    pointer: PausePoint,
    pointer_error: Option<PlatformError>,
    targets: HashMap<String, (TargetDescriptor, TargetStatus)>,
    grants: HashMap<String, (TargetDescriptor, Option<DisplaySelection>)>,
    display_picker: Option<DisplayPicker>,
    history: Option<InputHistory>,
    secrets: HashMap<(String, String), Vec<u8>>,
}

impl FakeState {
    fn invalidate_clicks(&mut self) {
        if matches!(self.display_picker, Some(DisplayPicker::Clicks(_))) {
            self.display_picker = Some(DisplayPicker::Stale);
        }
    }

    fn display_input(
        &self,
        token: &TargetToken,
    ) -> Result<Option<&DisplaySelection>, PlatformError> {
        let scope = match &self.display_picker {
            None => return Ok(None),
            Some(DisplayPicker::Stale) => return Err(topology_changed()),
            Some(DisplayPicker::ReadOnly) => None,
            Some(DisplayPicker::Clicks(permissions)) => permissions.get(&token.0),
        }
        .ok_or_else(|| PlatformError::new("RESOURCE_DENIED", "选择目标未授予输入权限。"))?;
        if self.capabilities.features.input_pointer_absolute != FeatureStatus::available() {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "绝对指针输入不可用。",
            ));
        }
        if self.topology.as_ref().ok() != Some(scope.topology.as_ref())
            || self.capabilities.topology_version != Some(scope.topology.version())
            || self.capabilities.topology_coverage != TopologyCoverage::All
        {
            return Err(topology_changed());
        }
        Ok(Some(scope))
    }
}

/// In-memory controllable `DesktopSession` test double with zero OS side effects.
pub struct FakeDesktopSession {
    clock: FakeClock,
    ordinary_input: AtomicU64,
    backend_version: String,
    emergency: EmergencyLatch,
    state: Mutex<FakeState>,
    release_gate: Mutex<FakeReleaseGate>,
    release_cv: Condvar,
}

impl FakeDesktopSession {
    pub fn new(
        capabilities: CapabilitySnapshot,
        topology: Result<DisplayTopology, PlatformError>,
    ) -> Self {
        let backend_version = capabilities.backend_version.clone();
        Self {
            clock: FakeClock::new(0),
            ordinary_input: AtomicU64::new(0),
            backend_version,
            emergency: EmergencyLatch::new(true),
            state: Mutex::new(FakeState {
                capabilities,
                topology,
                submission_outcome: SubmissionOutcome::Submitted,
                cleanup_outcome: CleanupOutcome::Succeeded,
                takeover_input_clear: false,
                pointer: PausePoint::Physical(PhysicalPoint { x: 0, y: 0 }),
                pointer_error: None,
                targets: HashMap::new(),
                grants: HashMap::new(),
                display_picker: None,
                history: Some(InputHistory::default()),
                secrets: HashMap::new(),
            }),
            release_gate: Mutex::new(FakeReleaseGate::default()),
            release_cv: Condvar::new(),
        }
    }

    pub fn fake_clock(&self) -> &FakeClock {
        &self.clock
    }

    pub fn signal_ordinary_input(&self) {
        self.ordinary_input.fetch_add(1, Ordering::AcqRel);
    }

    pub fn set_capabilities(&self, capabilities: CapabilitySnapshot) {
        let mut state = self.state.lock().unwrap();
        if state.capabilities.topology_version != capabilities.topology_version
            || state.capabilities.topology_coverage != capabilities.topology_coverage
        {
            state.invalidate_clicks();
        }
        state.capabilities = capabilities;
    }

    pub fn set_topology(&self, topology: Result<DisplayTopology, PlatformError>) {
        let mut state = self.state.lock().unwrap();
        if state.topology != topology {
            state.invalidate_clicks();
        }
        state.topology = topology;
    }

    pub fn set_submission_outcome(&self, outcome: SubmissionOutcome) {
        self.state.lock().unwrap().submission_outcome = outcome;
    }

    pub fn set_cleanup_outcome(&self, outcome: CleanupOutcome) {
        self.state.lock().unwrap().cleanup_outcome = outcome;
    }

    pub fn set_takeover_input_clear(&self, clear: bool) {
        self.state.lock().unwrap().takeover_input_clear = clear;
    }

    pub fn set_release_blocked(&self, blocked: bool) {
        let mut gate = self.release_gate.lock().unwrap();
        gate.blocked = blocked;
        if !blocked {
            self.release_cv.notify_all();
        }
    }

    pub fn set_release_panics(&self, panics: bool) {
        self.release_gate.lock().unwrap().panics = panics;
    }

    pub fn wait_for_release_started(&self, timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        let mut gate = self.release_gate.lock().unwrap();
        while !gate.entered {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return false;
            }
            let (next, result) = self.release_cv.wait_timeout(gate, remaining).unwrap();
            gate = next;
            if result.timed_out() && !gate.entered {
                return false;
            }
        }
        true
    }

    pub fn set_hotkey_ready(&self, ready: bool) {
        self.emergency.set_hotkey_ready(ready);
    }

    pub fn set_pointer(&self, point: PhysicalPoint) {
        let mut state = self.state.lock().unwrap();
        state.pointer = PausePoint::Physical(point);
        state.pointer_error = None;
    }

    pub fn set_pause_pointer(&self, point: PausePoint) {
        let mut state = self.state.lock().unwrap();
        state.pointer = point;
        state.pointer_error = None;
    }

    pub fn set_pointer_error(&self, error: Option<PlatformError>) {
        self.state.lock().unwrap().pointer_error = error;
    }

    pub fn pointer(&self) -> PhysicalPoint {
        match self.state.lock().unwrap().pointer {
            PausePoint::Physical(pt) => pt,
            PausePoint::Display(_) => PhysicalPoint { x: 0, y: 0 },
        }
    }

    pub fn pause_pointer(&self) -> PausePoint {
        self.state.lock().unwrap().pointer.clone()
    }

    pub fn register_grant(&self, selection_grant: impl Into<String>, descriptor: TargetDescriptor) {
        let mut state = self.state.lock().unwrap();
        state.targets.insert(
            descriptor.token.0.clone(),
            (descriptor.clone(), TargetStatus::Active),
        );
        state
            .grants
            .insert(selection_grant.into(), (descriptor, None));
    }

    /// A read-only picker. Only the supplied one-shot grants can be redeemed,
    /// and none of the resulting tokens authorizes an input lease.
    pub fn with_selection_only_grants(
        mut self,
        grants: impl IntoIterator<Item = (String, TargetDescriptor, DisplaySelection)>,
    ) -> Self {
        let state = self.state.get_mut().unwrap();
        state.display_picker = Some(DisplayPicker::ReadOnly);
        state.grants = grants
            .into_iter()
            .map(|(key, descriptor, scope)| (key, (descriptor, Some(scope))))
            .collect();
        self
    }

    /// Only the picker's listed grants allow clicks in their original display scope.
    pub fn with_display_click_grants(
        self,
        grants: impl IntoIterator<Item = (String, TargetDescriptor, DisplaySelection)>,
    ) -> Self {
        let mut picker = self.with_selection_only_grants(grants);
        picker.state.get_mut().unwrap().display_picker =
            Some(DisplayPicker::Clicks(HashMap::new()));
        picker
    }

    pub fn register_target(&self, descriptor: TargetDescriptor, status: TargetStatus) {
        self.state
            .lock()
            .unwrap()
            .targets
            .insert(descriptor.token.0.clone(), (descriptor, status));
    }

    pub fn set_target_status(&self, token: &str, status: TargetStatus) {
        let mut state = self.state.lock().unwrap();
        if let Some(entry) = state.targets.get_mut(token) {
            entry.1 = status;
        }
    }

    pub fn set_target_version(&self, token: &str, version: impl Into<String>) {
        let mut state = self.state.lock().unwrap();
        if let Some(entry) = state.targets.get_mut(token) {
            entry.0.target_version = version.into();
        }
    }

    /// Long-lived fixtures need current input state, not copies of prior events.
    pub fn disable_input_history(&self) {
        self.state.lock().unwrap().history = None;
    }

    pub fn submitted_actions(&self) -> Vec<(TargetToken, NativeInputAction)> {
        self.state
            .lock()
            .unwrap()
            .history
            .as_ref()
            .map(|h| h.submitted.clone())
            .unwrap_or_default()
    }

    pub fn released_batches(&self) -> Vec<Vec<HeldInput>> {
        self.state
            .lock()
            .unwrap()
            .history
            .as_ref()
            .map(|h| h.released.clone())
            .unwrap_or_default()
    }
}

impl DesktopSession for FakeDesktopSession {
    fn ordinary_input_generation(&self) -> u64 {
        self.ordinary_input.load(Ordering::Acquire)
    }

    fn os(&self) -> PlatformOs {
        self.state.lock().unwrap().capabilities.os
    }

    fn arch(&self) -> PlatformArch {
        self.state.lock().unwrap().capabilities.arch
    }

    fn backend(&self) -> BackendKind {
        self.state.lock().unwrap().capabilities.backend
    }

    fn backend_version(&self) -> &str {
        &self.backend_version
    }

    fn capabilities(&self) -> CapabilitySnapshot {
        self.state.lock().unwrap().capabilities.clone()
    }

    fn capabilities_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<CapabilitySnapshot, PlatformError> {
        probe.check()?;
        let snapshot = self.capabilities();
        probe.check()?;
        Ok(snapshot)
    }

    fn topology(&self) -> Result<DisplayTopology, PlatformError> {
        self.state.lock().unwrap().topology.clone()
    }

    fn pointer_position(&self) -> Result<PausePoint, PlatformError> {
        let state = self.state.lock().unwrap();
        if let Some(err) = &state.pointer_error {
            return Err(err.clone());
        }
        Ok(state.pointer.clone())
    }

    fn topology_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<DisplayTopology, PlatformError> {
        probe.check()?;
        let topo = self.topology()?;
        probe.check()?;
        Ok(topo)
    }

    fn pointer_position_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<PausePoint, PlatformError> {
        probe.check()?;
        let pt = self.pointer_position()?;
        probe.check()?;
        Ok(pt)
    }

    fn clock(&self) -> &dyn InputClock {
        &self.clock
    }

    fn targets(&self) -> &dyn TargetBinding {
        self
    }

    fn capture(&self) -> &dyn CaptureSource {
        self
    }

    fn recorder(&self) -> &dyn InputRecorder {
        self
    }

    fn emitter(&self) -> &dyn InputEmitter {
        self
    }

    fn emergency(&self) -> &dyn EmergencyControl {
        self
    }

    fn credentials(&self) -> &dyn CredentialStore {
        self
    }
}

impl FakeDesktopSession {
    fn take_selection(
        &self,
        selection_grant: &str,
    ) -> Result<(TargetDescriptor, Option<DisplaySelection>), PlatformError> {
        if selection_grant.is_empty() {
            return Err(PlatformError::invalid_argument("选择授权无效。"));
        }
        let mut state = self.state.lock().unwrap();
        if let Some((desc, scope)) = state.grants.remove(selection_grant) {
            match (&mut state.display_picker, &scope) {
                (Some(DisplayPicker::Stale), _) => return Err(topology_changed()),
                (Some(DisplayPicker::Clicks(permissions)), Some(original)) => {
                    permissions
                        .entry(desc.token.0.clone())
                        .or_insert_with(|| original.clone());
                }
                _ => {}
            }
            state
                .targets
                .entry(desc.token.0.clone())
                .or_insert_with(|| (desc.clone(), TargetStatus::Active));
            return Ok((desc, scope));
        }
        if state.display_picker.is_some() {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "目标选择授权已消耗或无效。",
            ));
        }
        let desc = TargetDescriptor {
            token: TargetToken(format!("fake-target-{selection_grant}")),
            display_name: "Fake Target".to_owned(),
            kind: TargetKind::Desktop,
            target_version: "1".to_owned(),
            expires_at: "2099-01-01T00:00:00Z".to_owned(),
        };
        state
            .targets
            .entry(desc.token.0.clone())
            .or_insert_with(|| (desc.clone(), TargetStatus::Active));
        Ok((desc, None))
    }
}

impl TargetBinding for FakeDesktopSession {
    fn bind_selection(&self, selection_grant: &str) -> Result<TargetDescriptor, PlatformError> {
        self.take_selection(selection_grant).map(|(desc, _)| desc)
    }

    fn verify_target(&self, token: &TargetToken) -> Result<TargetStatus, PlatformError> {
        let state = self.state.lock().unwrap();
        state.display_input(token)?;
        if let Some((_, status)) = state.targets.get(&token.0) {
            return Ok(*status);
        }
        if token.0.starts_with("fake-target-") {
            Ok(TargetStatus::Active)
        } else {
            Ok(TargetStatus::Lost)
        }
    }

    fn permits_display_click(&self, token: &TargetToken) -> bool {
        matches!(self.state.lock().unwrap().display_input(token), Ok(Some(_)))
    }

    fn focus_target(&self, token: &TargetToken) -> Result<(), PlatformError> {
        let mut state = self.state.lock().unwrap();
        if let Some((_, status)) = state.targets.get_mut(&token.0) {
            return match *status {
                TargetStatus::Active | TargetStatus::Unfocused => {
                    *status = TargetStatus::Active;
                    Ok(())
                }
                TargetStatus::Lost | TargetStatus::Expired => {
                    Err(PlatformError::target_lost("目标已失效或不存在。"))
                }
            };
        }
        if token.0.starts_with("fake-target-") {
            Ok(())
        } else {
            Err(PlatformError::target_lost("目标不存在。"))
        }
    }

    fn target_version(&self, token: &TargetToken) -> Result<Option<String>, PlatformError> {
        let state = self.state.lock().unwrap();
        Ok(state
            .targets
            .get(&token.0)
            .map(|(desc, _)| desc.target_version.clone()))
    }

    fn bind_selection_with_display(
        &self,
        selection_grant: &str,
        probe: &ProbeDeadline,
    ) -> Result<(TargetDescriptor, Option<DisplaySelection>), PlatformError> {
        probe.check()?;
        let desc = self.take_selection(selection_grant)?;
        probe.check()?;
        Ok(desc)
    }

    fn verify_target_with_deadline(
        &self,
        token: &TargetToken,
        probe: &ProbeDeadline,
    ) -> Result<TargetStatus, PlatformError> {
        probe.check()?;
        let status = self.verify_target(token)?;
        probe.check()?;
        Ok(status)
    }

    fn target_version_with_deadline(
        &self,
        token: &TargetToken,
        probe: &ProbeDeadline,
    ) -> Result<Option<String>, PlatformError> {
        probe.check()?;
        let version = self.target_version(token)?;
        probe.check()?;
        Ok(version)
    }
}

impl CaptureSource for FakeDesktopSession {
    fn capture_frame(
        &self,
        token: &TargetToken,
        _roi: Option<CaptureRoi>,
    ) -> Result<CapturedFrame, PlatformError> {
        if !token.0.starts_with("fake-target-") {
            return Err(PlatformError::target_lost("目标不存在。"));
        }
        let topology_version = self
            .state
            .lock()
            .unwrap()
            .capabilities
            .topology_version
            .unwrap_or(0);
        Ok(CapturedFrame {
            media_type: "image/png".to_owned(),
            bytes: Vec::new(),
            origin: PhysicalPoint { x: 0, y: 0 },
            width: 1,
            height: 1,
            target_version: "1".to_owned(),
            topology_version,
        })
    }
}

impl InputRecorder for FakeDesktopSession {
    fn start_recording(&self, _config: &RecordingConfig) -> Result<RecordingHandle, PlatformError> {
        Ok(RecordingHandle("fake-recording-1".to_owned()))
    }

    fn drain_events(&self, _handle: &RecordingHandle) -> Result<RecordedBatch, PlatformError> {
        Ok(RecordedBatch {
            events: Vec::new(),
            interrupted_reason: None,
        })
    }

    fn stop_recording(&self, _handle: &RecordingHandle) -> Result<RecordedBatch, PlatformError> {
        Ok(RecordedBatch {
            events: Vec::new(),
            interrupted_reason: None,
        })
    }
}

impl InputEmitter for FakeDesktopSession {
    fn supports_window_trajectory(&self) -> bool {
        true
    }

    fn submit_event(
        &self,
        token: &TargetToken,
        action: &NativeInputAction,
    ) -> Result<SubmissionOutcome, PlatformError> {
        let mut state = self.state.lock().unwrap();
        let emergency = self.emergency.snapshot();
        if emergency.state == EmergencyState::Locked || !emergency.hotkey_ready {
            return Ok(SubmissionOutcome::Rejected);
        }
        // Recheck under the same lock that changes the synthetic pointer.
        // This also covers a change after the last interruptible Agent probe.
        if state.display_picker.is_some() {
            let Ok(Some(scope)) = state.display_input(token) else {
                return Ok(SubmissionOutcome::Rejected);
            };
            let point = match (action, &state.pointer) {
                (NativeInputAction::PointerMoveDisplay(point), _) => point,
                (
                    NativeInputAction::PointerButtonDown(_) | NativeInputAction::PointerButtonUp(_),
                    PausePoint::Display(point),
                ) => point,
                _ => return Ok(SubmissionOutcome::Rejected),
            };
            if !matches!(state.targets.get(&token.0), Some((_, TargetStatus::Active)))
                || scope.check_click_point(point).is_err()
            {
                return Ok(SubmissionOutcome::Rejected);
            }
        }
        if state.submission_outcome == SubmissionOutcome::Submitted {
            match action {
                NativeInputAction::PointerMovePhysical(pt) => {
                    state.pointer = PausePoint::Physical(*pt);
                }
                NativeInputAction::PointerMoveDisplay(pt) => {
                    state.pointer = PausePoint::Display(pt.clone());
                }
                NativeInputAction::PointerDelta { dx, dy } => match &mut state.pointer {
                    PausePoint::Physical(pt) => {
                        pt.x = pt.x.saturating_add(dx.round() as i64);
                        pt.y = pt.y.saturating_add(dy.round() as i64);
                    }
                    PausePoint::Display(pt) => {
                        pt.x = (pt.x + dx).clamp(0.0, MAX_COORD_F64);
                        pt.y = (pt.y + dy).clamp(0.0, MAX_COORD_F64);
                    }
                },
                _ => {}
            }
        }
        if let Some(history) = &mut state.history {
            history.submitted.push((token.clone(), action.clone()));
        }
        Ok(state.submission_outcome)
    }

    fn release_held(&self, held: &[HeldInput]) -> Result<CleanupOutcome, PlatformError> {
        if held.is_empty() {
            return Ok(CleanupOutcome::NotRequired);
        }
        let panics = {
            let mut gate = self.release_gate.lock().unwrap();
            gate.entered = true;
            self.release_cv.notify_all();
            while gate.blocked {
                gate = self.release_cv.wait(gate).unwrap();
            }
            gate.panics
        };
        assert!(!panics, "injected fake input-release panic");
        let mut state = self.state.lock().unwrap();
        let outcome = state.cleanup_outcome;
        if let Some(history) = &mut state.history {
            history.released.push(held.to_vec());
        }
        Ok(outcome)
    }

    fn verify_takeover_input_state(&self, probe: &ProbeDeadline) -> Result<(), PlatformError> {
        probe.check()?;
        if self.state.lock().unwrap().takeover_input_clear {
            return Ok(());
        }
        Err(PlatformError::new(
            "RESOURCE_DENIED",
            "当前输入状态尚未核对为可结束人工接管。",
        ))
    }
}

impl EmergencyControl for FakeDesktopSession {
    fn snapshot(&self) -> EmergencySnapshot {
        self.emergency.snapshot()
    }

    fn trigger_lock(&self) -> Result<u64, PlatformError> {
        Ok(self.emergency.trigger_lock())
    }

    fn confirm_locally(
        &self,
        expected_generation: u64,
        binding: EmergencyConfirmationBinding,
    ) -> Result<(String, u64), PlatformError> {
        self.emergency.confirm_locally(expected_generation, binding)
    }

    fn check_confirmation(
        &self,
        expected_generation: u64,
        grant: &str,
        binding: &EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<(), PlatformError> {
        self.emergency
            .check_confirmation(expected_generation, grant, binding, deadline)
    }

    fn rearm(
        &self,
        expected_generation: u64,
        grant: &str,
        binding: &EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<u64, PlatformError> {
        self.emergency
            .rearm(expected_generation, grant, binding, deadline)
    }
}

impl CredentialStore for FakeDesktopSession {
    fn read_secret(&self, service: &str, account: &str) -> Result<Vec<u8>, PlatformError> {
        self.state
            .lock()
            .unwrap()
            .secrets
            .get(&(service.to_owned(), account.to_owned()))
            .cloned()
            .ok_or_else(|| PlatformError::credential_unavailable("未找到凭据。"))
    }

    fn write_secret(
        &self,
        service: &str,
        account: &str,
        secret: &[u8],
    ) -> Result<(), PlatformError> {
        self.state
            .lock()
            .unwrap()
            .secrets
            .insert((service.to_owned(), account.to_owned()), secret.to_vec());
        Ok(())
    }

    fn delete_secret(&self, service: &str, account: &str) -> Result<(), PlatformError> {
        self.state
            .lock()
            .unwrap()
            .secrets
            .remove(&(service.to_owned(), account.to_owned()));
        Ok(())
    }
}
