use std::sync::{Arc, Condvar, Mutex};

use deskweave_platform_api::{
    BackendKind, CapabilitySnapshot, CaptureSource, CredentialStore, DesktopSession,
    DisplayTopology, EmergencyControl, FeatureSet, FeatureStatus, InputClock, InputEmitter,
    InputRecorder, MAX_SAFE_INT, PausePoint, PlatformArch, PlatformError, PlatformOs, ProbeCancel,
    ProbeDeadline, TargetBinding, TopologyCoverage, TrajectoryVersion, UnimplementedPorts,
};

#[cfg(windows)]
mod emergency;
#[cfg(windows)]
mod takeover;
#[cfg(any(windows, test))]
mod topology;

pub const BACKEND_VERSION: &str = "0.1.0";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WindowsSessionFacts {
    pub interactive_session: bool,
    pub desktop_name: Option<String>,
}

impl WindowsSessionFacts {
    pub fn probe() -> Self {
        Self::probe_with_deadline(&ProbeDeadline::unlimited())
            .expect("unlimited Windows session probe cannot fail")
    }

    fn probe_with_deadline(probe: &ProbeDeadline) -> Result<Self, PlatformError> {
        #[cfg(windows)]
        {
            probe_windows_session(probe)
        }
        #[cfg(not(windows))]
        {
            probe.check()?;
            Ok(Self {
                interactive_session: false,
                desktop_name: None,
            })
        }
    }
}

#[cfg(windows)]
fn probe_windows_session(probe: &ProbeDeadline) -> Result<WindowsSessionFacts, PlatformError> {
    use std::ffi::c_void;

    const UOI_FLAGS: u32 = 1;
    const WSF_VISIBLE: u32 = 0x0001;
    const DESKTOP_READOBJECTS: u32 = 0x0001;

    #[repr(C)]
    struct UserObjectFlags {
        inherit: i32,
        reserved: i32,
        flags: u32,
    }

    #[link(name = "user32")]
    unsafe extern "system" {
        fn GetProcessWindowStation() -> *mut c_void;
        fn OpenInputDesktop(flags: u32, inherit: i32, desired_access: u32) -> *mut c_void;
        fn CloseDesktop(desktop: *mut c_void) -> i32;
        fn GetUserObjectInformationW(
            obj: *mut c_void,
            index: u32,
            info: *mut c_void,
            length: u32,
            needed: *mut u32,
        ) -> i32;
    }

    struct DesktopGuard(*mut c_void);

    impl Drop for DesktopGuard {
        fn drop(&mut self) {
            if !self.0.is_null() {
                // SAFETY: This guard owns the handle returned by OpenInputDesktop.
                unsafe {
                    let _ = CloseDesktop(self.0);
                }
            }
        }
    }

    probe.check()?;
    // Read-only query on the current process window station; never closes the returned handle.
    let winsta = unsafe { GetProcessWindowStation() };
    probe.check()?;
    let winsta_visible = if winsta.is_null() {
        false
    } else {
        let mut flags = UserObjectFlags {
            inherit: 0,
            reserved: 0,
            flags: 0,
        };
        let mut needed = 0_u32;
        probe.check()?;
        let ok = unsafe {
            GetUserObjectInformationW(
                winsta,
                UOI_FLAGS,
                (&raw mut flags).cast(),
                size_of::<UserObjectFlags>() as u32,
                &raw mut needed,
            )
        };
        probe.check()?;
        ok != 0 && (flags.flags & WSF_VISIBLE) != 0
    };

    if !winsta_visible {
        probe.check()?;
        return Ok(WindowsSessionFacts {
            interactive_session: false,
            desktop_name: None,
        });
    }

    // Read-only access to the input desktop. Disconnected sessions can still return a desktop.
    probe.check()?;
    let desktop = unsafe { OpenInputDesktop(0, 0, DESKTOP_READOBJECTS) };
    let desktop_guard = if desktop.is_null() {
        None
    } else {
        Some(DesktopGuard(desktop))
    };
    probe.check()?;
    if desktop.is_null() {
        return Ok(WindowsSessionFacts {
            interactive_session: false,
            desktop_name: None,
        });
    }
    let desktop_guard = desktop_guard.expect("non-null desktop handle has an owner");

    let desktop_name = user_object_name(desktop);
    drop(desktop_guard);
    probe.check()?;

    Ok(WindowsSessionFacts {
        interactive_session: true,
        desktop_name,
    })
}

#[cfg(windows)]
fn user_object_name(object: *mut std::ffi::c_void) -> Option<String> {
    use std::ffi::c_void;

    const UOI_NAME: u32 = 2;

    #[link(name = "user32")]
    unsafe extern "system" {
        fn GetUserObjectInformationW(
            object: *mut c_void,
            index: u32,
            info: *mut c_void,
            length: u32,
            needed: *mut u32,
        ) -> i32;
    }

    if object.is_null() {
        return None;
    }
    let mut name = [0_u16; 128];
    let mut needed = 0;
    // SAFETY: Both callers pass a live desktop handle; the buffer length is in bytes.
    let ok = unsafe {
        GetUserObjectInformationW(
            object,
            UOI_NAME,
            name.as_mut_ptr().cast(),
            size_of_val(&name) as u32,
            &raw mut needed,
        )
    };
    if ok == 0 {
        return None;
    }
    let len = name.iter().position(|&ch| ch == 0)?;
    (len != 0)
        .then(|| String::from_utf16(&name[..len]).ok())
        .flatten()
}

pub fn build_capabilities(
    arch: PlatformArch,
    facts: &WindowsSessionFacts,
    generation: u64,
) -> CapabilitySnapshot {
    let status = if facts.interactive_session {
        FeatureStatus::unimplemented()
    } else {
        FeatureStatus::session_unavailable()
    };
    CapabilitySnapshot {
        os: PlatformOs::Windows,
        arch,
        backend: BackendKind::WindowsWin32,
        backend_version: BACKEND_VERSION.to_owned(),
        generation,
        topology_version: None,
        topology_coverage: TopologyCoverage::Unknown,
        trajectory_versions: vec![TrajectoryVersion::V1_0, TrajectoryVersion::V1_1],
        features: FeatureSet::all(status),
    }
}

struct TrackedWindowsState {
    last_observation: Option<(WindowsSessionFacts, FeatureStatus)>,
    generation: u64,
    invalidation_revision: u64,
    applied_invalidation_revision: u64,
}

type WindowsProbeFn =
    Box<dyn Fn(&ProbeDeadline) -> Result<WindowsSessionFacts, PlatformError> + Send + Sync>;
type WindowsTopologyFn =
    Arc<dyn Fn(&ProbeDeadline) -> Result<DisplayTopology, PlatformError> + Send + Sync>;

struct TrackedWindowsTopology {
    last: Option<DisplayTopology>,
    session_generation: u64,
    version: u64,
    valid: bool,
}

struct ProbeGate {
    active: Mutex<bool>,
    changed: Arc<Condvar>,
}

struct ProbeGateGuard<'a> {
    gate: &'a ProbeGate,
}

impl ProbeGate {
    fn new() -> Self {
        Self {
            active: Mutex::new(false),
            changed: Arc::new(Condvar::new()),
        }
    }

    fn acquire(&self, probe: &ProbeDeadline) -> Result<ProbeGateGuard<'_>, PlatformError> {
        self.enter(probe)?;
        Ok(ProbeGateGuard { gate: self })
    }

    fn enter(&self, probe: &ProbeDeadline) -> Result<(), PlatformError> {
        let mut active = self
            .active
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        while *active {
            active = probe
                .wait_while(&self.changed, active, |active| *active)
                .map_err(|(_, error)| error)?;
        }
        probe.check()?;
        *active = true;
        Ok(())
    }

    fn release(&self) {
        let mut active = self
            .active
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        *active = false;
        self.changed.notify_all();
    }
}

impl Drop for ProbeGateGuard<'_> {
    fn drop(&mut self) {
        self.gate.release();
    }
}

// Native display-driver calls cannot be interrupted. The worker retains the
// single slot until the call really exits, even when its caller has cancelled.
#[derive(Clone)]
struct NativeTopologyExecutor {
    gate: Arc<ProbeGate>,
}

struct NativeTopologySlot(Arc<ProbeGate>);

impl Drop for NativeTopologySlot {
    fn drop(&mut self) {
        self.0.release();
    }
}

struct NativeTopologyCancel(ProbeCancel);

impl Drop for NativeTopologyCancel {
    fn drop(&mut self) {
        self.0.cancel();
    }
}

impl NativeTopologyExecutor {
    fn new() -> Self {
        Self {
            gate: Arc::new(ProbeGate::new()),
        }
    }

    #[cfg(windows)]
    fn shared() -> Self {
        static SHARED: std::sync::OnceLock<NativeTopologyExecutor> = std::sync::OnceLock::new();
        SHARED.get_or_init(Self::new).clone()
    }

    fn run(
        &self,
        probe: &ProbeDeadline,
        enumerate: WindowsTopologyFn,
    ) -> Result<DisplayTopology, PlatformError> {
        self.gate.enter(probe)?;
        let slot = NativeTopologySlot(Arc::clone(&self.gate));
        let child = probe.child();
        let _cancel = NativeTopologyCancel(child.cancel.clone().expect("child has cancellation"));
        let result = Arc::new(Mutex::new(None));
        let changed = Arc::new(Condvar::new());
        let worker_result = Arc::clone(&result);
        let worker_changed = Arc::clone(&changed);
        std::thread::Builder::new()
            .name("deskweave-windows-topology".to_owned())
            .spawn(move || {
                let value = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    child.check()?;
                    let value = enumerate(&child);
                    child.check()?;
                    value
                }))
                .unwrap_or_else(|_| {
                    Err(PlatformError::new(
                        "INTERNAL_ERROR",
                        "Windows 拓扑探测工作线程异常中止。",
                    ))
                });
                drop(slot);
                *worker_result
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(value);
                worker_changed.notify_all();
            })
            .map_err(|_| {
                PlatformError::new("INTERNAL_ERROR", "无法启动 Windows 拓扑探测工作线程。")
            })?;
        let mut value = result
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        loop {
            if let Some(result) = value.take() {
                probe.check()?;
                return result;
            }
            value = probe
                .wait_while(&changed, value, |v| v.is_none())
                .map_err(|(_, error)| error)?;
        }
    }
}

pub struct WindowsBackend {
    arch: PlatformArch,
    probe: WindowsProbeFn,
    probe_gate: ProbeGate,
    topology_probe: Option<WindowsTopologyFn>,
    topology_executor: NativeTopologyExecutor,
    topology_gate: ProbeGate,
    topology_state: Mutex<TrackedWindowsTopology>,
    state: Mutex<TrackedWindowsState>,
    ports: UnimplementedPorts,
    #[cfg(windows)]
    emergency: emergency::WindowsEmergency,
}

impl WindowsBackend {
    pub fn detect() -> Self {
        let backend = Self::with_deadline_probe(
            PlatformArch::current(),
            WindowsSessionFacts::probe_with_deadline,
        );
        #[cfg(windows)]
        let backend = Self {
            topology_probe: Some(Arc::new(topology::enumerate)),
            topology_executor: NativeTopologyExecutor::shared(),
            ..backend
        };
        backend
    }

    pub fn with_probe(
        arch: PlatformArch,
        probe: impl Fn() -> WindowsSessionFacts + Send + Sync + 'static,
    ) -> Self {
        Self::with_deadline_probe(arch, move |deadline| {
            deadline.check()?;
            let facts = probe();
            deadline.check()?;
            Ok(facts)
        })
    }

    pub fn with_deadline_probe(
        arch: PlatformArch,
        probe: impl Fn(&ProbeDeadline) -> Result<WindowsSessionFacts, PlatformError>
        + Send
        + Sync
        + 'static,
    ) -> Self {
        Self {
            arch,
            probe: Box::new(probe),
            probe_gate: ProbeGate::new(),
            topology_probe: None,
            topology_executor: NativeTopologyExecutor::new(),
            topology_gate: ProbeGate::new(),
            topology_state: Mutex::new(TrackedWindowsTopology {
                last: None,
                session_generation: 0,
                version: 1,
                valid: false,
            }),
            state: Mutex::new(TrackedWindowsState {
                last_observation: None,
                generation: 1,
                invalidation_revision: 0,
                applied_invalidation_revision: 0,
            }),
            ports: UnimplementedPorts::new(PlatformOs::Windows),
            #[cfg(windows)]
            emergency: emergency::WindowsEmergency::new(),
        }
    }

    pub fn from_facts(arch: PlatformArch, facts: WindowsSessionFacts) -> Self {
        Self::with_probe(arch, move || facts.clone())
    }

    /// Marks the current capability snapshot stale so the next observation increments generation.
    pub fn invalidate(&self) {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        state.invalidation_revision = state.invalidation_revision.saturating_add(1);
    }

    fn refresh_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<(WindowsSessionFacts, u64, FeatureStatus), PlatformError> {
        let _probe_guard = self.probe_gate.acquire(probe)?;
        loop {
            probe.check()?;
            let seen_invalidation_revision = self
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .invalidation_revision;

            // The native probe runs without the state mutex held.
            let facts = (self.probe)(probe)?;
            probe.check()?;

            let mut state = self
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            probe.check()?;
            if state.invalidation_revision != seen_invalidation_revision {
                drop(state);
                continue;
            }

            let shortcut = self.shortcut_status(&facts);
            let observation = (facts.clone(), shortcut);
            let invalidated = state.applied_invalidation_revision != seen_invalidation_revision;
            if state
                .last_observation
                .as_ref()
                .is_some_and(|prev| prev != &observation || invalidated)
            {
                state.generation = state.generation.saturating_add(1).min(MAX_SAFE_INT);
            }
            state.last_observation = Some(observation);
            state.applied_invalidation_revision = seen_invalidation_revision;
            return Ok((facts, state.generation, shortcut));
        }
    }

    fn invalidate_topology(&self) {
        let mut topology = self
            .topology_state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if topology.valid {
            topology.valid = false;
            let mut state = self
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            state.generation = state.generation.saturating_add(1).min(MAX_SAFE_INT);
        }
    }

    fn observe_topology(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<(DisplayTopology, u64), PlatformError> {
        let _guard = self.topology_gate.acquire(probe)?;
        let (before, generation, _) = self.refresh_with_deadline(probe)?;
        if !before.interactive_session {
            self.invalidate_topology();
            return Err(PlatformError::session_unavailable(
                "当前进程不在可交互 Windows 桌面会话中。",
            ));
        }
        let Some(enumerate) = &self.topology_probe else {
            return Err(PlatformError::capability_not_implemented(
                "Windows 原生显示拓扑枚举不可用。",
            ));
        };
        let result = self.topology_executor.run(probe, Arc::clone(enumerate));
        probe.check()?;
        let (after, current, _) = self.refresh_with_deadline(probe)?;
        if !after.interactive_session || current != generation {
            self.invalidate_topology();
            return Err(PlatformError::session_unavailable(
                "Windows 桌面会话在显示拓扑查询期间发生变化。",
            )
            .with_retry("afterQuery"));
        }
        match result {
            Ok(ref topology) => {
                if let Err(error) = topology.validate() {
                    self.invalidate_topology();
                    return Err(error);
                }
            }
            Err(ref error) if error.code == "NO_ACTIVE_DISPLAYS" => {}
            Err(error) => {
                self.invalidate_topology();
                return Err(error);
            }
        }
        let mut topology = self
            .topology_state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        probe.check()?;
        if state.generation != current
            || state.invalidation_revision != state.applied_invalidation_revision
        {
            return Err(
                PlatformError::session_unavailable("Windows 桌面会话已变化。")
                    .with_retry("afterQuery"),
            );
        }
        let mut observed = match result {
            Ok(topology) => topology,
            Err(empty) => {
                if topology.valid {
                    topology.valid = false;
                    state.generation = state.generation.saturating_add(1).min(MAX_SAFE_INT);
                }
                return Err(empty);
            }
        };
        let changed = topology.last.as_ref().is_none_or(|last| {
            !topology.valid
                || topology.session_generation != current
                || !last.same_layout_ignoring_version(&observed)
        });
        if changed {
            if topology.last.is_some() {
                topology.version = topology.version.saturating_add(1).min(MAX_SAFE_INT);
            }
            state.generation = state.generation.saturating_add(1).min(MAX_SAFE_INT);
        }
        match &mut observed {
            DisplayTopology::Physical(t) => t.version = topology.version,
            DisplayTopology::DisplayLocal(t) => t.version = topology.version,
        }
        topology.session_generation = state.generation;
        topology.valid = true;
        topology.last = Some(observed.clone());
        Ok((observed, state.generation))
    }

    fn shortcut_status(&self, facts: &WindowsSessionFacts) -> FeatureStatus {
        if !facts.interactive_session {
            return FeatureStatus::session_unavailable();
        }
        #[cfg(windows)]
        {
            self.emergency.shortcut_status()
        }
        #[cfg(not(windows))]
        FeatureStatus::unimplemented()
    }
}

impl DesktopSession for WindowsBackend {
    fn os(&self) -> PlatformOs {
        PlatformOs::Windows
    }

    fn arch(&self) -> PlatformArch {
        self.arch
    }

    fn backend(&self) -> BackendKind {
        BackendKind::WindowsWin32
    }

    fn backend_version(&self) -> &str {
        BACKEND_VERSION
    }

    fn capabilities(&self) -> CapabilitySnapshot {
        self.capabilities_with_deadline(&ProbeDeadline::unlimited())
            .expect("unlimited Windows capability probe cannot fail")
    }

    fn capabilities_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<CapabilitySnapshot, PlatformError> {
        let topology = if self.topology_probe.is_some() {
            match self.observe_topology(probe) {
                Ok((topology, generation)) => Some((topology.version(), generation)),
                Err(_) => {
                    probe.check()?;
                    None
                }
            }
        } else {
            None
        };
        let (facts, generation, shortcut) = self.refresh_with_deadline(probe)?;
        probe.check()?;
        let mut snapshot = build_capabilities(self.arch, &facts, generation);
        if let Some((version, observed_generation)) = topology
            && generation == observed_generation
            && facts.interactive_session
        {
            snapshot.topology_version = Some(version);
            snapshot.topology_coverage = TopologyCoverage::All;
        }
        snapshot.features.control_global_shortcut = shortcut;
        Ok(snapshot)
    }

    fn topology(&self) -> Result<DisplayTopology, PlatformError> {
        self.topology_with_deadline(&ProbeDeadline::unlimited())
    }

    fn topology_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<DisplayTopology, PlatformError> {
        self.observe_topology(probe).map(|(topology, _)| topology)
    }

    fn pointer_position_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<PausePoint, PlatformError> {
        probe.check()?;
        let res = self.pointer_position();
        probe.check()?;
        res
    }

    fn clock(&self) -> &dyn InputClock {
        self.ports.clock()
    }

    fn targets(&self) -> &dyn TargetBinding {
        &self.ports
    }

    fn capture(&self) -> &dyn CaptureSource {
        &self.ports
    }

    fn recorder(&self) -> &dyn InputRecorder {
        &self.ports
    }

    fn emitter(&self) -> &dyn InputEmitter {
        #[cfg(windows)]
        {
            self
        }
        #[cfg(not(windows))]
        &self.ports
    }

    fn emergency(&self) -> &dyn EmergencyControl {
        #[cfg(windows)]
        {
            &self.emergency
        }
        #[cfg(not(windows))]
        &self.ports
    }

    fn credentials(&self) -> &dyn CredentialStore {
        &self.ports
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use super::*;
    use deskweave_platform_api::FeatureState;

    #[test]
    fn windows_capabilities_are_valid_and_never_forge_available_in_m1() {
        let interactive = WindowsBackend::from_facts(
            PlatformArch::X64,
            WindowsSessionFacts {
                interactive_session: true,
                desktop_name: Some("Default".to_owned()),
            },
        );
        let caps = interactive.capabilities();
        caps.validate().unwrap();
        assert_eq!(caps.os, PlatformOs::Windows);
        assert_eq!(caps.backend, BackendKind::WindowsWin32);
        assert_eq!(caps.generation, 1);
        assert!(
            caps.features
                .entries()
                .iter()
                .all(|(_, s)| s.state == FeatureState::Unimplemented)
        );
        assert_eq!(
            interactive.topology().unwrap_err().code,
            "CAPABILITY_NOT_IMPLEMENTED"
        );

        let headless = WindowsBackend::from_facts(
            PlatformArch::X64,
            WindowsSessionFacts {
                interactive_session: false,
                desktop_name: None,
            },
        );
        let h_caps = headless.capabilities();
        h_caps.validate().unwrap();
        assert!(
            h_caps
                .features
                .entries()
                .iter()
                .all(|(_, s)| s.state == FeatureState::SessionUnavailable)
        );
        assert_eq!(headless.topology().unwrap_err().code, "SESSION_UNAVAILABLE");
    }

    #[test]
    fn windows_backend_refreshes_on_desktop_switch_and_bumps_generation() {
        let current = Arc::new(Mutex::new(WindowsSessionFacts {
            interactive_session: true,
            desktop_name: Some("Default".to_owned()),
        }));
        let reader = Arc::clone(&current);
        let backend =
            WindowsBackend::with_probe(PlatformArch::X64, move || reader.lock().unwrap().clone());

        let c1 = backend.capabilities();
        assert_eq!(c1.generation, 1);
        assert_eq!(
            c1.features.input_keyboard.state,
            FeatureState::Unimplemented
        );
        // Stable state keeps generation unchanged.
        assert_eq!(backend.capabilities().generation, 1);

        // Switching to a secure/locked desktop makes session unavailable and bumps generation.
        *current.lock().unwrap() = WindowsSessionFacts {
            interactive_session: false,
            desktop_name: None,
        };
        let c2 = backend.capabilities();
        c2.validate().unwrap();
        assert_eq!(c2.generation, 2);
        assert_eq!(
            c2.features.input_keyboard.state,
            FeatureState::SessionUnavailable
        );
        assert_eq!(backend.topology().unwrap_err().code, "SESSION_UNAVAILABLE");

        // Returning to interactive desktop restores unimplemented state and bumps generation again.
        *current.lock().unwrap() = WindowsSessionFacts {
            interactive_session: true,
            desktop_name: Some("Default".to_owned()),
        };
        let c3 = backend.capabilities();
        c3.validate().unwrap();
        assert_eq!(c3.generation, 3);
        assert_eq!(
            c3.features.input_keyboard.state,
            FeatureState::Unimplemented
        );

        // Switching between distinct interactive desktops bumps generation even when interactive stays true.
        *current.lock().unwrap() = WindowsSessionFacts {
            interactive_session: true,
            desktop_name: Some("DeskWeaveAlt".to_owned()),
        };
        assert_eq!(backend.capabilities().generation, 4);

        // Explicit invalidation bumps generation on next read.
        backend.invalidate();
        assert_eq!(backend.capabilities().generation, 5);
    }

    #[test]
    fn windows_backend_serializes_concurrent_probes_and_recovers_from_poison() {
        use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
        use std::sync::{Arc, Mutex, mpsc};
        use std::thread;

        let facts = Arc::new(Mutex::new(WindowsSessionFacts {
            interactive_session: true,
            desktop_name: Some("Default".to_owned()),
        }));
        let in_probe = Arc::new(AtomicBool::new(false));
        let calls = Arc::new(AtomicUsize::new(0));
        let panic_next = Arc::new(AtomicBool::new(false));
        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let release_rx = Arc::new(Mutex::new(release_rx));

        let facts_p = Arc::clone(&facts);
        let in_probe_p = Arc::clone(&in_probe);
        let calls_p = Arc::clone(&calls);
        let panic_p = Arc::clone(&panic_next);
        let release_p = Arc::clone(&release_rx);
        let backend = Arc::new(WindowsBackend::with_probe(PlatformArch::X64, move || {
            assert!(
                !in_probe_p.swap(true, Ordering::SeqCst),
                "concurrent probe overlapped outside lock"
            );
            struct Guard(Arc<AtomicBool>);
            impl Drop for Guard {
                fn drop(&mut self) {
                    self.0.store(false, Ordering::SeqCst);
                }
            }
            let _guard = Guard(Arc::clone(&in_probe_p));

            if panic_p.swap(false, Ordering::SeqCst) {
                panic!("simulated transient probe failure");
            }

            let call_no = calls_p.fetch_add(1, Ordering::SeqCst);
            let snapshot = facts_p.lock().unwrap().clone();
            if call_no == 0 {
                entered_tx.send(()).unwrap();
                release_p.lock().unwrap().recv().unwrap();
            }
            snapshot
        }));

        let b1 = Arc::clone(&backend);
        let t1 = thread::spawn(move || b1.capabilities());
        entered_rx.recv().unwrap();

        // Transition desktop state while Thread 1 is still inside probe holding the state lock.
        *facts.lock().unwrap() = WindowsSessionFacts {
            interactive_session: false,
            desktop_name: None,
        };
        let b2 = Arc::clone(&backend);
        let t2 = thread::spawn(move || b2.capabilities());

        release_tx.send(()).unwrap();
        let c1 = t1.join().unwrap();
        let c2 = t2.join().unwrap();

        assert_eq!(c1.generation, 1);
        assert_eq!(
            c1.features.input_keyboard.state,
            FeatureState::Unimplemented
        );
        assert_eq!(c2.generation, 2);
        assert_eq!(
            c2.features.input_keyboard.state,
            FeatureState::SessionUnavailable
        );
        // No stale overwrite or spurious generation jump on subsequent read.
        let c3 = backend.capabilities();
        assert_eq!(c3.generation, 2);
        assert_eq!(
            c3.features.input_keyboard.state,
            FeatureState::SessionUnavailable
        );

        // Poison recovery: a panic inside probe must not permanently brick the backend.
        panic_next.store(true, Ordering::SeqCst);
        assert!(
            std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| backend.capabilities()))
                .is_err()
        );
        backend.invalidate();
        let recovered = backend.capabilities();
        assert_eq!(recovered.generation, 3);
        assert_eq!(
            recovered.features.input_keyboard.state,
            FeatureState::SessionUnavailable
        );
    }

    fn synthetic_topology(width: i64) -> DisplayTopology {
        use deskweave_platform_api::{
            AffineTransform2D, DisplayLocalTopology, LayoutRect, LocalDisplay,
            LocalTopologyCoverage, NativeSpace, PixelSize, Rotation,
        };
        DisplayTopology::DisplayLocal(DisplayLocalTopology {
            version: 0,
            native_space: NativeSpace::WindowsPhysicalPixels,
            coverage: LocalTopologyCoverage::All,
            displays: vec![LocalDisplay {
                display_id: "synthetic-main".to_owned(),
                name: "合成主屏".to_owned(),
                output_names: vec!["synthetic-output".to_owned()],
                pixel_size: PixelSize {
                    width,
                    height: 1080,
                },
                layout_bounds: Some(LayoutRect {
                    x: 0.0,
                    y: 0.0,
                    width: width as f64,
                    height: 1080.0,
                }),
                rotation: Rotation::Deg0,
                primary: Some(true),
                pixel_to_native: Some(AffineTransform2D([1.0, 0.0, 0.0, 1.0, 0.0, 0.0])),
            }],
        })
    }

    #[test]
    fn windows_topology_versions_follow_layout_failures_and_session_invalidation() {
        use std::sync::Mutex;
        let current = Arc::new(Mutex::new(Err(PlatformError::new(
            "BACKEND_UNAVAILABLE",
            "合成查询失败。",
        ))));
        let reader = Arc::clone(&current);
        let mut backend = WindowsBackend::from_facts(
            PlatformArch::X64,
            WindowsSessionFacts {
                interactive_session: true,
                desktop_name: Some("Default".to_owned()),
            },
        );
        backend.topology_probe = Some(Arc::new(move |probe| {
            probe.check()?;
            reader.lock().unwrap().clone()
        }));

        let initial_failure = backend.capabilities();
        assert_eq!(initial_failure.topology_version, None);
        *current.lock().unwrap() = Ok(synthetic_topology(1920));
        let first = backend.topology().unwrap();
        assert!(backend.capabilities().generation > initial_failure.generation);
        assert_eq!(first.version(), 1);
        let caps = backend.capabilities();
        assert_eq!(caps.topology_version, Some(1));
        assert_eq!(caps.topology_coverage, TopologyCoverage::All);
        assert_eq!(backend.topology().unwrap(), first);

        *current.lock().unwrap() = Ok(synthetic_topology(2560));
        let second = backend.topology().unwrap();
        assert_eq!(second.version(), 2);
        assert!(backend.capabilities().generation > caps.generation);

        *current.lock().unwrap() = Err(PlatformError::new("BACKEND_UNAVAILABLE", "合成查询失败。"));
        assert!(backend.topology().is_err());
        let unavailable = backend.capabilities();
        assert_eq!(unavailable.topology_version, None);
        *current.lock().unwrap() = Ok(synthetic_topology(2560));
        assert_eq!(backend.topology().unwrap().version(), 3);
        let restored = backend.capabilities();
        assert!(restored.generation > unavailable.generation);

        *current.lock().unwrap() = Err(PlatformError::new(
            "NO_ACTIVE_DISPLAYS",
            "合成显示配置为空。",
        ));
        assert_eq!(backend.topology().unwrap_err().code, "NO_ACTIVE_DISPLAYS");
        let empty = backend.capabilities();
        assert_eq!(empty.topology_version, None);
        assert_eq!(empty.topology_coverage, TopologyCoverage::Unknown);
        assert_eq!(empty.generation, restored.generation + 1);
        assert_eq!(backend.capabilities().generation, empty.generation);
        *current.lock().unwrap() = Ok(synthetic_topology(2560));
        assert_eq!(backend.topology().unwrap().version(), 4);
        backend.invalidate();
        assert_eq!(backend.topology().unwrap().version(), 5);
    }

    #[test]
    fn windows_topology_rejects_a_session_switch_during_query() {
        use std::sync::Mutex;
        let facts = Arc::new(Mutex::new(WindowsSessionFacts {
            interactive_session: true,
            desktop_name: Some("Default".to_owned()),
        }));
        let session_reader = Arc::clone(&facts);
        let mut backend = WindowsBackend::with_probe(PlatformArch::X64, move || {
            session_reader.lock().unwrap().clone()
        });
        for result in [
            Ok(synthetic_topology(1920)),
            Err(PlatformError::new(
                "NO_ACTIVE_DISPLAYS",
                "合成显示配置为空。",
            )),
        ] {
            facts.lock().unwrap().interactive_session = true;
            let session_switcher = Arc::clone(&facts);
            backend.topology_probe = Some(Arc::new(move |probe| {
                probe.check()?;
                session_switcher.lock().unwrap().interactive_session = false;
                result.clone()
            }));
            assert_eq!(backend.topology().unwrap_err().code, "SESSION_UNAVAILABLE");
            assert_eq!(backend.capabilities().topology_version, None);
        }
    }

    #[test]
    fn windows_topology_cancel_and_deadline_preserve_verified_layout_and_bound_workers() {
        use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
        use std::sync::{Condvar, mpsc};
        use std::time::{Duration, Instant};

        let block = Arc::new(AtomicBool::new(false));
        let calls = Arc::new(AtomicUsize::new(0));
        let release = Arc::new((Mutex::new(false), Condvar::new()));
        let (started_tx, started_rx) = mpsc::channel();
        let mut backend = WindowsBackend::from_facts(
            PlatformArch::X64,
            WindowsSessionFacts {
                interactive_session: true,
                desktop_name: Some("Default".to_owned()),
            },
        );
        let worker_block = Arc::clone(&block);
        let worker_calls = Arc::clone(&calls);
        let worker_release = Arc::clone(&release);
        backend.topology_probe = Some(Arc::new(move |_| {
            worker_calls.fetch_add(1, Ordering::SeqCst);
            if worker_block.load(Ordering::SeqCst) {
                started_tx.send(()).unwrap();
                let (lock, changed) = &*worker_release;
                let mut released = lock.lock().unwrap();
                while !*released {
                    released = changed.wait(released).unwrap();
                }
                return Err(PlatformError::new(
                    "NO_ACTIVE_DISPLAYS",
                    "合成显示配置为空。",
                ));
            }
            Ok(synthetic_topology(1920))
        }));
        let backend = Arc::new(backend);
        let first = backend.topology().unwrap();
        let generation = backend.capabilities().generation;
        block.store(true, Ordering::SeqCst);
        let cancel = ProbeCancel::new();
        let worker_cancel = cancel.clone();
        let caller = Arc::clone(&backend);
        let thread = std::thread::spawn(move || {
            caller.topology_with_deadline(&ProbeDeadline::new(
                Some(Instant::now() + Duration::from_secs(3)),
                Some(worker_cancel),
            ))
        });
        started_rx.recv_timeout(Duration::from_secs(3)).unwrap();
        cancel.cancel();
        assert_eq!(
            thread.join().unwrap().unwrap_err().code,
            "SESSION_UNAVAILABLE"
        );
        let expired = ProbeDeadline::new(Some(Instant::now() + Duration::from_millis(50)), None);
        assert_eq!(
            backend.topology_with_deadline(&expired).unwrap_err().code,
            "DEADLINE_EXCEEDED"
        );
        assert_eq!(calls.load(Ordering::SeqCst), 3);
        block.store(false, Ordering::SeqCst);
        let (lock, changed) = &*release;
        *lock.lock().unwrap() = true;
        changed.notify_all();
        let recovered = ProbeDeadline::new(Some(Instant::now() + Duration::from_secs(3)), None);
        assert_eq!(backend.topology_with_deadline(&recovered).unwrap(), first);
        assert_eq!(backend.capabilities().generation, generation);
    }

    #[cfg(windows)]
    #[test]
    fn windows_live_probe_produces_valid_snapshot() {
        let backend = WindowsBackend::detect();
        backend.capabilities().validate().unwrap();
    }
}
