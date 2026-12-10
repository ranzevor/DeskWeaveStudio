use std::sync::{Arc, Condvar, Mutex};

use deskweave_platform_api::{
    BackendKind, CapabilitySnapshot, CaptureSource, CredentialStore, DesktopSession,
    DisplayTopology, EmergencyControl, FeatureSet, FeatureStatus, InputClock, InputEmitter,
    InputRecorder, MAX_SAFE_INT, PausePoint, PlatformArch, PlatformError, PlatformOs,
    ProbeDeadline, TargetBinding, TopologyCoverage, TrajectoryVersion, UnimplementedPorts,
};

#[cfg(windows)]
mod emergency;
#[cfg(windows)]
mod takeover;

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
        Ok(ProbeGateGuard { gate: self })
    }
}

impl Drop for ProbeGateGuard<'_> {
    fn drop(&mut self) {
        let mut active = self
            .gate
            .active
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        *active = false;
        self.gate.changed.notify_all();
    }
}

pub struct WindowsBackend {
    arch: PlatformArch,
    probe: WindowsProbeFn,
    probe_gate: ProbeGate,
    state: Mutex<TrackedWindowsState>,
    ports: UnimplementedPorts,
    #[cfg(windows)]
    emergency: emergency::WindowsEmergency,
    #[cfg(windows)]
    release_revision: Mutex<u64>,
}

impl WindowsBackend {
    pub fn detect() -> Self {
        Self::with_deadline_probe(
            PlatformArch::current(),
            WindowsSessionFacts::probe_with_deadline,
        )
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
            state: Mutex::new(TrackedWindowsState {
                last_observation: None,
                generation: 1,
                invalidation_revision: 0,
                applied_invalidation_revision: 0,
            }),
            ports: UnimplementedPorts::new(PlatformOs::Windows),
            #[cfg(windows)]
            emergency: emergency::WindowsEmergency::new(),
            #[cfg(windows)]
            release_revision: Mutex::new(0),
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
        let (facts, generation, shortcut) = self.refresh_with_deadline(probe)?;
        probe.check()?;
        let mut snapshot = build_capabilities(self.arch, &facts, generation);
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
        let (facts, _, _) = self.refresh_with_deadline(probe)?;
        probe.check()?;
        if facts.interactive_session {
            Err(PlatformError::capability_not_implemented(
                "Windows 原生显示拓扑枚举尚未实现。",
            ))
        } else {
            Err(PlatformError::session_unavailable(
                "当前进程不在可交互 Windows 桌面会话中。",
            ))
        }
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

    #[cfg(windows)]
    #[test]
    fn windows_live_probe_produces_valid_snapshot() {
        let backend = WindowsBackend::detect();
        backend.capabilities().validate().unwrap();
    }
}
