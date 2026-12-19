use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::time::{Duration, Instant};

use deskweave_platform_api::{
    BackendKind, CapabilitySnapshot, CaptureSource, CredentialStore, DesktopSession,
    DisplayTopology, EmergencyControl, FeatureReason, FeatureSet, FeatureState, FeatureStatus,
    InputClock, InputEmitter, InputRecorder, MAX_SAFE_INT, NextAction, PausePoint, PlatformArch,
    PlatformError, PlatformOs, ProbeCancel, ProbeDeadline, TargetBinding, TopologyCoverage,
    TrajectoryVersion, UnimplementedPorts,
};

#[cfg(any(target_os = "macos", test))]
mod emergency;
#[cfg(any(target_os = "macos", test))]
mod takeover;
#[cfg(any(target_os = "macos", test))]
mod topology;

pub const BACKEND_VERSION: &str = "0.1.0";
const LIVE_SESSION_PROBE_TTL: Duration = Duration::from_millis(50);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MacOsSessionFacts {
    pub graphical_session: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PermissionGrant {
    Granted,
    Missing,
    Denied,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MacOsPermissionFacts {
    pub screen_recording: PermissionGrant,
    pub input_monitoring: PermissionGrant,
    pub accessibility: PermissionGrant,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MacOsRawProbe {
    pub graphical_session: bool,
    pub screen_recording: bool,
    pub input_monitoring: bool,
    pub accessibility: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MacOsProbeState {
    pub session: MacOsSessionFacts,
    pub permissions: MacOsPermissionFacts,
}

/// Reconciles read-only macOS preflight booleans with previously observed grants so
/// runtime permission revocations surface as `Denied` rather than `Missing`.
#[derive(Debug, Default)]
pub struct MacOsPermissionTracker {
    screen_recording_ever_granted: bool,
    input_monitoring_ever_granted: bool,
    accessibility_ever_granted: bool,
}

impl MacOsPermissionTracker {
    pub fn new() -> Self {
        Self::default()
    }

    fn reconcile(ever_granted: &mut bool, granted_now: bool) -> PermissionGrant {
        if granted_now {
            *ever_granted = true;
            PermissionGrant::Granted
        } else if *ever_granted {
            PermissionGrant::Denied
        } else {
            PermissionGrant::Missing
        }
    }

    pub fn observe(&mut self, raw: MacOsRawProbe) -> MacOsProbeState {
        if !raw.graphical_session {
            return MacOsProbeState {
                session: MacOsSessionFacts {
                    graphical_session: false,
                },
                permissions: MacOsPermissionFacts {
                    screen_recording: if self.screen_recording_ever_granted {
                        PermissionGrant::Denied
                    } else {
                        PermissionGrant::Missing
                    },
                    input_monitoring: if self.input_monitoring_ever_granted {
                        PermissionGrant::Denied
                    } else {
                        PermissionGrant::Missing
                    },
                    accessibility: if self.accessibility_ever_granted {
                        PermissionGrant::Denied
                    } else {
                        PermissionGrant::Missing
                    },
                },
            };
        }
        MacOsProbeState {
            session: MacOsSessionFacts {
                graphical_session: true,
            },
            permissions: MacOsPermissionFacts {
                screen_recording: Self::reconcile(
                    &mut self.screen_recording_ever_granted,
                    raw.screen_recording,
                ),
                input_monitoring: Self::reconcile(
                    &mut self.input_monitoring_ever_granted,
                    raw.input_monitoring,
                ),
                accessibility: Self::reconcile(
                    &mut self.accessibility_ever_granted,
                    raw.accessibility,
                ),
            },
        }
    }
}

impl MacOsRawProbe {
    pub fn probe() -> Result<Self, PlatformError> {
        Self::probe_with_executor(&NativeProbeExecutor::shared())
    }

    fn probe_with_executor(executor: &NativeProbeExecutor) -> Result<Self, PlatformError> {
        executor.run(&ProbeDeadline::unlimited(), Self::probe_with_deadline)
    }

    fn probe_with_deadline(probe: &ProbeDeadline) -> Result<Self, PlatformError> {
        #[cfg(target_os = "macos")]
        {
            probe_macos_raw(probe)
        }
        #[cfg(not(target_os = "macos"))]
        {
            probe.check()?;
            Ok(Self {
                graphical_session: false,
                screen_recording: false,
                input_monitoring: false,
                accessibility: false,
            })
        }
    }
}

impl MacOsSessionFacts {
    pub fn probe() -> Result<Self, PlatformError> {
        Self::probe_with_executor(&NativeProbeExecutor::shared())
    }

    fn probe_with_executor(executor: &NativeProbeExecutor) -> Result<Self, PlatformError> {
        executor.run(&ProbeDeadline::unlimited(), Self::probe_with_deadline)
    }

    fn probe_with_deadline(probe: &ProbeDeadline) -> Result<Self, PlatformError> {
        #[cfg(target_os = "macos")]
        {
            Ok(Self {
                graphical_session: probe_macos_graphical_session(probe)?,
            })
        }
        #[cfg(not(target_os = "macos"))]
        {
            probe.check()?;
            Ok(Self {
                graphical_session: false,
            })
        }
    }
}

#[cfg(target_os = "macos")]
fn probe_macos_graphical_session(probe: &ProbeDeadline) -> Result<bool, PlatformError> {
    use std::ffi::c_void;

    #[link(name = "CoreGraphics", kind = "framework")]
    unsafe extern "C" {
        fn CGSessionCopyCurrentDictionary() -> *const c_void;
    }

    #[link(name = "CoreFoundation", kind = "framework")]
    unsafe extern "C" {
        fn CFRelease(value: *const c_void);
    }

    probe.check()?;
    // Read-only WindowServer session query; never triggers any TCC privacy prompt.
    let dict = unsafe { CGSessionCopyCurrentDictionary() };
    if dict.is_null() {
        probe.check()?;
        Ok(false)
    } else {
        // Release the returned CoreFoundation object before observing cancellation.
        unsafe { CFRelease(dict) };
        probe.check()?;
        Ok(true)
    }
}

#[cfg(target_os = "macos")]
fn input_monitoring_granted() -> bool {
    #[link(name = "CoreGraphics", kind = "framework")]
    unsafe extern "C" {
        fn CGPreflightListenEventAccess() -> u8;
    }
    // A preflight query never requests TCC permission.
    unsafe { CGPreflightListenEventAccess() != 0 }
}

#[cfg(target_os = "macos")]
fn probe_macos_raw(probe: &ProbeDeadline) -> Result<MacOsRawProbe, PlatformError> {
    #[link(name = "CoreGraphics", kind = "framework")]
    unsafe extern "C" {
        fn CGPreflightScreenCaptureAccess() -> u8;
    }

    #[link(name = "ApplicationServices", kind = "framework")]
    unsafe extern "C" {
        fn AXIsProcessTrusted() -> u8;
    }

    let graphical_session = probe_macos_graphical_session(probe)?;
    if !graphical_session {
        return Ok(MacOsRawProbe {
            graphical_session: false,
            screen_recording: false,
            input_monitoring: false,
            accessibility: false,
        });
    }

    // Each synchronous TCC query is bracketed by the caller's deadline/cancellation checks.
    probe.check()?;
    let screen_recording = unsafe { CGPreflightScreenCaptureAccess() != 0 };
    probe.check()?;
    let input_monitoring = input_monitoring_granted();
    probe.check()?;
    let accessibility = unsafe { AXIsProcessTrusted() != 0 };
    probe.check()?;

    Ok(MacOsRawProbe {
        graphical_session: true,
        screen_recording,
        input_monitoring,
        accessibility,
    })
}

pub fn project_permission(grant: PermissionGrant) -> FeatureStatus {
    match grant {
        PermissionGrant::Granted => FeatureStatus::unimplemented(),
        PermissionGrant::Missing => FeatureStatus::permission_required(
            FeatureReason::PermissionMissing,
            NextAction::GrantPermission,
        ),
        PermissionGrant::Denied => FeatureStatus::denied(NextAction::GrantPermission),
    }
}

pub fn build_capabilities(
    arch: PlatformArch,
    facts: MacOsSessionFacts,
    permissions: MacOsPermissionFacts,
    generation: u64,
) -> CapabilitySnapshot {
    let features = if !facts.graphical_session {
        FeatureSet::all(FeatureStatus::session_unavailable())
    } else {
        let capture = project_permission(permissions.screen_recording);
        let record = project_permission(permissions.input_monitoring);
        let input = project_permission(permissions.accessibility);
        let all_displays = if record.state == FeatureState::Unimplemented {
            FeatureStatus::unimplemented()
        } else {
            record
        };
        FeatureSet {
            capture_display: capture,
            capture_window: capture,
            record_pointer_absolute: record,
            record_pointer_relative: record,
            record_keyboard: record,
            record_all_displays: all_displays,
            input_pointer_absolute: input,
            input_pointer_relative: input,
            input_keyboard: input,
            input_unicode_text: input,
            control_global_shortcut: FeatureStatus::unimplemented(),
            control_focus_target: input,
        }
    };
    CapabilitySnapshot {
        os: PlatformOs::Macos,
        arch,
        backend: BackendKind::MacosQuartz,
        backend_version: BACKEND_VERSION.to_owned(),
        generation,
        topology_version: None,
        topology_coverage: TopologyCoverage::Unknown,
        trajectory_versions: vec![TrajectoryVersion::V1_0, TrajectoryVersion::V1_1],
        features,
    }
}

fn build_backend_unavailable_capabilities(
    arch: PlatformArch,
    generation: u64,
) -> CapabilitySnapshot {
    CapabilitySnapshot {
        os: PlatformOs::Macos,
        arch,
        backend: BackendKind::MacosQuartz,
        backend_version: BACKEND_VERSION.to_owned(),
        generation,
        topology_version: None,
        topology_coverage: TopologyCoverage::Unknown,
        trajectory_versions: vec![TrajectoryVersion::V1_0, TrajectoryVersion::V1_1],
        features: FeatureSet::all(FeatureStatus::unsupported(
            FeatureReason::BackendUnavailable,
            NextAction::None,
        )),
    }
}

#[cfg(any(target_os = "macos", test))]
impl TrackedMacOsState {
    fn observe_topology(&mut self, version: Option<u64>) -> u64 {
        if self
            .last_topology
            .is_some_and(|previous| previous != version)
        {
            self.generation = self.generation.saturating_add(1).min(MAX_SAFE_INT);
        }
        self.last_topology = Some(version);
        self.generation
    }
}

struct TrackedMacOsState {
    last_observation: Option<(MacOsProbeState, u64)>,
    #[cfg(any(target_os = "macos", test))]
    last_topology: Option<Option<u64>>,
    generation: u64,
    invalidation_revision: u64,
    applied_invalidation_revision: u64,
}

type MacOsProbeFn =
    Arc<dyn Fn(&ProbeDeadline) -> Result<MacOsProbeState, PlatformError> + Send + Sync>;
type MacOsSessionProbeFn = Arc<dyn Fn(&ProbeDeadline) -> Result<bool, PlatformError> + Send + Sync>;

const MAX_MACOS_NATIVE_PROBE_WORKERS: usize = 4;

struct NativeProbeSlotGuard {
    active: Arc<AtomicUsize>,
}

impl Drop for NativeProbeSlotGuard {
    fn drop(&mut self) {
        self.active.fetch_sub(1, Ordering::AcqRel);
    }
}

struct NativeProbeCancelOnExitGuard {
    cancel: Option<ProbeCancel>,
}

impl NativeProbeCancelOnExitGuard {
    fn new(cancel: ProbeCancel) -> Self {
        Self {
            cancel: Some(cancel),
        }
    }

    fn disarm(&mut self) {
        self.cancel = None;
    }
}

impl Drop for NativeProbeCancelOnExitGuard {
    fn drop(&mut self) {
        if let Some(cancel) = self.cancel.take() {
            cancel.cancel();
        }
    }
}

#[derive(Clone)]
struct NativeProbeExecutor {
    active: Arc<AtomicUsize>,
    #[cfg(any(target_os = "macos", test))]
    hotkey_active: Arc<AtomicUsize>,
}

impl NativeProbeExecutor {
    fn new() -> Self {
        Self {
            active: Arc::new(AtomicUsize::new(0)),
            #[cfg(any(target_os = "macos", test))]
            hotkey_active: Arc::new(AtomicUsize::new(0)),
        }
    }

    fn shared() -> Self {
        static SHARED: OnceLock<NativeProbeExecutor> = OnceLock::new();
        SHARED.get_or_init(Self::new).clone()
    }

    #[cfg(test)]
    fn active_workers(&self) -> usize {
        self.active.load(Ordering::Acquire)
    }

    fn reserve(
        workers: &Arc<AtomicUsize>,
        limit: usize,
    ) -> Result<NativeProbeSlotGuard, PlatformError> {
        let mut active = workers.load(Ordering::Acquire);
        loop {
            if active >= limit {
                return Err(
                    PlatformError::new("DESKTOP_BUSY", "macOS 原生探测执行数量达到上限。")
                        .with_retry("afterQuery"),
                );
            }
            match workers.compare_exchange_weak(
                active,
                active + 1,
                Ordering::AcqRel,
                Ordering::Acquire,
            ) {
                Ok(_) => {
                    return Ok(NativeProbeSlotGuard {
                        active: Arc::clone(workers),
                    });
                }
                Err(next) => active = next,
            }
        }
    }

    fn run<T: Send + 'static>(
        &self,
        probe: &ProbeDeadline,
        f: impl FnOnce(&ProbeDeadline) -> Result<T, PlatformError> + Send + 'static,
    ) -> Result<T, PlatformError> {
        Self::run_with_workers(&self.active, MAX_MACOS_NATIVE_PROBE_WORKERS, probe, f)
    }

    #[cfg(any(target_os = "macos", test))]
    fn sample_hotkey_session(
        &self,
        probe: &ProbeDeadline,
        read_session: fn() -> u32,
    ) -> Result<u32, PlatformError> {
        // One control probe can remain in WindowServer after its caller's deadline.
        Self::run_with_workers(&self.hotkey_active, 1, probe, move |_| Ok(read_session()))
    }

    fn run_with_workers<T: Send + 'static>(
        workers: &Arc<AtomicUsize>,
        limit: usize,
        probe: &ProbeDeadline,
        f: impl FnOnce(&ProbeDeadline) -> Result<T, PlatformError> + Send + 'static,
    ) -> Result<T, PlatformError> {
        probe.check()?;
        let slot = Self::reserve(workers, limit)?;
        let worker_probe = probe.child();
        let mut exit_cancel = NativeProbeCancelOnExitGuard::new(
            worker_probe
                .cancel
                .clone()
                .expect("child probe always carries a ProbeCancel"),
        );
        let result = Arc::new(Mutex::new(None::<Result<T, PlatformError>>));
        let wait_cv = Arc::new(Condvar::new());
        let worker_result = Arc::clone(&result);
        let worker_cv = Arc::clone(&wait_cv);
        let spawn_result = std::thread::Builder::new()
            .name("deskweave-macos-native-probe".to_owned())
            .spawn(move || {
                let worker_slot = slot;
                let value = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    worker_probe.check()?;
                    let result = f(&worker_probe);
                    worker_probe.check()?;
                    result
                }))
                .unwrap_or_else(|_| {
                    Err(PlatformError::new(
                        "INTERNAL_ERROR",
                        "macOS 原生探测工作线程异常中止。",
                    ))
                });
                drop(worker_slot);
                *worker_result
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(value);
                worker_cv.notify_all();
            });
        if spawn_result.is_err() {
            return Err(PlatformError::new(
                "INTERNAL_ERROR",
                "无法启动 macOS 原生探测工作线程。",
            ));
        }

        let mut guard = result
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        loop {
            if let Some(value) = guard.take() {
                probe.check()?;
                exit_cancel.disarm();
                return value;
            }
            guard = match probe.wait_while(&wait_cv, guard, |result| result.is_none()) {
                Ok(next) => next,
                Err((_, error)) => return Err(error),
            };
        }
    }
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

struct SessionProbeCacheEntry {
    revision: u64,
    cached: Option<(bool, Instant)>,
}

struct SessionProbeCache {
    ttl: Option<Duration>,
    entry: Mutex<SessionProbeCacheEntry>,
}

impl SessionProbeCache {
    fn disabled() -> Self {
        Self {
            ttl: None,
            entry: Mutex::new(SessionProbeCacheEntry {
                revision: 0,
                cached: None,
            }),
        }
    }

    fn with_ttl(ttl: Duration) -> Self {
        Self {
            ttl: Some(ttl),
            entry: Mutex::new(SessionProbeCacheEntry {
                revision: 0,
                cached: None,
            }),
        }
    }

    fn clear(&self) {
        let mut entry = self
            .entry
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        entry.revision = entry.revision.saturating_add(1);
        entry.cached = None;
    }

    fn revision(&self) -> u64 {
        self.entry
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .revision
    }

    fn record_if_revision(&self, expected_revision: u64, graphical_session: bool) -> bool {
        if self.ttl.is_none() {
            return true;
        }
        let mut entry = self
            .entry
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if entry.revision != expected_revision {
            return false;
        }
        entry.revision = entry.revision.saturating_add(1);
        entry.cached = Some((graphical_session, Instant::now()));
        true
    }

    fn get_or_probe(
        &self,
        session_probe: &MacOsSessionProbeFn,
        probe: &ProbeDeadline,
        gate: &ProbeGate,
        executor: &NativeProbeExecutor,
    ) -> Result<bool, PlatformError> {
        let _probe_guard = gate.acquire(probe)?;
        let Some(ttl) = self.ttl else {
            let session_probe = Arc::clone(session_probe);
            return executor.run(probe, move |probe| session_probe(probe));
        };

        loop {
            probe.check()?;
            let (revision, cached) = {
                let entry = self
                    .entry
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner);
                (
                    entry.revision,
                    entry
                        .cached
                        .filter(|(_, at)| at.elapsed() < ttl)
                        .map(|(cached, _)| cached),
                )
            };
            if let Some(cached) = cached {
                probe.check()?;
                return Ok(cached);
            }

            let session_probe = Arc::clone(session_probe);
            let live = executor.run(probe, move |probe| session_probe(probe))?;
            probe.check()?;
            let mut entry = self
                .entry
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            if entry.revision != revision {
                drop(entry);
                continue;
            }
            entry.revision = entry.revision.saturating_add(1);
            entry.cached = Some((live, Instant::now()));
            return Ok(live);
        }
    }
}

pub struct MacOsBackend {
    arch: PlatformArch,
    probe: MacOsProbeFn,
    probe_gate: ProbeGate,
    session_probe_gate: ProbeGate,
    session_probe: Option<MacOsSessionProbeFn>,
    session_cache: SessionProbeCache,
    native_probe_executor: NativeProbeExecutor,
    state: Mutex<TrackedMacOsState>,
    ports: UnimplementedPorts,
    #[cfg(any(target_os = "macos", test))]
    topology_tracker: Arc<topology::Tracker>,
    #[cfg(target_os = "macos")]
    native_topology: bool,
    #[cfg(any(target_os = "macos", test))]
    emergency: emergency::MacOsEmergency,
}

impl MacOsBackend {
    pub fn detect() -> Self {
        let tracker = Mutex::new(MacOsPermissionTracker::new());
        let backend = Self::with_deadline_session_probe(
            PlatformArch::current(),
            move |probe| {
                let raw = MacOsRawProbe::probe_with_deadline(probe)?;
                probe.check()?;
                Ok(tracker
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner)
                    .observe(raw))
            },
            |probe| {
                MacOsSessionFacts::probe_with_deadline(probe).map(|facts| facts.graphical_session)
            },
            LIVE_SESSION_PROBE_TTL,
        );
        #[cfg(target_os = "macos")]
        let backend = Self {
            native_topology: true,
            ..backend
        };
        backend
    }
    pub fn with_probe(
        arch: PlatformArch,
        probe: impl Fn() -> MacOsProbeState + Send + Sync + 'static,
    ) -> Self {
        Self::with_deadline_probe(arch, move |deadline| {
            deadline.check()?;
            let state = probe();
            deadline.check()?;
            Ok(state)
        })
    }

    pub fn with_deadline_probe(
        arch: PlatformArch,
        probe: impl Fn(&ProbeDeadline) -> Result<MacOsProbeState, PlatformError> + Send + Sync + 'static,
    ) -> Self {
        Self::with_deadline_probe_and_executor(arch, probe, NativeProbeExecutor::shared())
    }

    fn with_deadline_probe_and_executor(
        arch: PlatformArch,
        probe: impl Fn(&ProbeDeadline) -> Result<MacOsProbeState, PlatformError> + Send + Sync + 'static,
        native_probe_executor: NativeProbeExecutor,
    ) -> Self {
        Self {
            arch,
            probe: Arc::new(probe),
            probe_gate: ProbeGate::new(),
            session_probe_gate: ProbeGate::new(),
            session_probe: None,
            session_cache: SessionProbeCache::disabled(),
            native_probe_executor,
            state: Mutex::new(TrackedMacOsState {
                last_observation: None,
                #[cfg(any(target_os = "macos", test))]
                last_topology: None,
                generation: 1,
                invalidation_revision: 0,
                applied_invalidation_revision: 0,
            }),
            ports: UnimplementedPorts::new(PlatformOs::Macos),
            #[cfg(any(target_os = "macos", test))]
            topology_tracker: Arc::new(topology::Tracker::default()),
            #[cfg(target_os = "macos")]
            native_topology: false,
            #[cfg(any(target_os = "macos", test))]
            emergency: emergency::MacOsEmergency::new(),
        }
    }

    pub fn with_deadline_session_probe(
        arch: PlatformArch,
        probe: impl Fn(&ProbeDeadline) -> Result<MacOsProbeState, PlatformError> + Send + Sync + 'static,
        session_probe: impl Fn(&ProbeDeadline) -> Result<bool, PlatformError> + Send + Sync + 'static,
        cache_ttl: Duration,
    ) -> Self {
        let mut backend = Self::with_deadline_probe(arch, probe);
        backend.session_probe = Some(Arc::new(session_probe));
        backend.session_cache = SessionProbeCache::with_ttl(cache_ttl);
        backend
    }

    #[cfg(test)]
    fn with_isolated_executor(mut self) -> Self {
        self.native_probe_executor = NativeProbeExecutor::new();
        self
    }

    #[cfg(test)]
    fn with_session_probe(
        arch: PlatformArch,
        probe: impl Fn() -> MacOsProbeState + Send + Sync + 'static,
        session_probe: impl Fn() -> bool + Send + Sync + 'static,
    ) -> Self {
        let mut backend = Self::with_probe(arch, probe).with_isolated_executor();
        backend.session_probe = Some(Arc::new(move |probe| {
            probe.check()?;
            let live = session_probe();
            probe.check()?;
            Ok(live)
        }));
        backend
    }

    #[cfg(test)]
    fn with_cached_session_probe(
        arch: PlatformArch,
        probe: impl Fn() -> MacOsProbeState + Send + Sync + 'static,
        session_probe: impl Fn() -> bool + Send + Sync + 'static,
        ttl: Duration,
    ) -> Self {
        let mut backend = Self::with_session_probe(arch, probe, session_probe);
        backend.session_cache = SessionProbeCache::with_ttl(ttl);
        backend
    }

    pub fn with_raw_probe(
        arch: PlatformArch,
        probe: impl Fn() -> MacOsRawProbe + Send + Sync + 'static,
    ) -> Self {
        let tracker = Mutex::new(MacOsPermissionTracker::new());
        Self::with_probe(arch, move || {
            let raw = probe();
            tracker
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .observe(raw)
        })
    }

    pub fn from_facts(
        arch: PlatformArch,
        facts: MacOsSessionFacts,
        permissions: MacOsPermissionFacts,
    ) -> Self {
        let state = MacOsProbeState {
            session: facts,
            permissions,
        };
        Self::with_probe(arch, move || state)
    }

    /// Marks the current capability snapshot stale so the next observation increments generation.
    pub fn invalidate(&self) {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        state.invalidation_revision = state.invalidation_revision.saturating_add(1);
        self.session_cache.clear();
        #[cfg(any(target_os = "macos", test))]
        self.topology_tracker.invalidate();
    }

    fn refresh_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<(MacOsProbeState, u64, FeatureStatus), PlatformError> {
        let _probe_guard = self.probe_gate.acquire(probe)?;
        loop {
            probe.check()?;
            let seen_session_cache_revision = self.session_cache.revision();
            let seen_invalidation_revision = self
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .invalidation_revision;

            // The native probe runs without the state mutex held.
            let probe_fn = Arc::clone(&self.probe);
            let probed = self
                .native_probe_executor
                .run(probe, move |probe| probe_fn(probe))?;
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

            let (shortcut, revision) = self.shortcut_status();
            let observation = (probed, revision);
            let invalidated = state.applied_invalidation_revision != seen_invalidation_revision;
            if state
                .last_observation
                .is_some_and(|previous| previous != observation || invalidated)
            {
                state.generation = state.generation.saturating_add(1).min(MAX_SAFE_INT);
            }
            state.last_observation = Some(observation);
            state.applied_invalidation_revision = seen_invalidation_revision;
            // Do not replace a newer session observation committed after this refresh began.
            self.session_cache.record_if_revision(
                seen_session_cache_revision,
                probed.session.graphical_session,
            );
            return Ok((probed, state.generation, shortcut));
        }
    }

    #[cfg(any(target_os = "macos", test))]
    fn capabilities_with_topology_probe(
        &self,
        probe: &ProbeDeadline,
        mut topology_probe: impl FnMut(&ProbeDeadline) -> Result<DisplayTopology, PlatformError>,
    ) -> Result<CapabilitySnapshot, PlatformError> {
        // A topology query may block while session permissions or the shortcut
        // generation changes. Publish only a snapshot from one observation.
        for _ in 0..3 {
            let topology_revision = self.topology_tracker.revision();
            let (probed, generation, shortcut) = self.refresh_with_deadline(probe)?;
            let topology = if probed.session.graphical_session {
                match topology_probe(probe) {
                    Ok(topology) => Some(topology),
                    Err(error) if error.code == "DISPLAY_TOPOLOGY_CHANGED" => continue,
                    Err(error) if error.code == "SESSION_UNAVAILABLE" => return Err(error),
                    Err(_) => None,
                }
            } else {
                self.topology_tracker
                    .invalidate_if_current(topology_revision);
                None
            };
            probe.check()?;
            let (current, current_generation, current_shortcut) =
                self.refresh_with_deadline(probe)?;
            if current != probed || current_generation != generation || current_shortcut != shortcut
            {
                continue;
            }
            let version = topology.as_ref().map(DisplayTopology::version);
            let mut state = self
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            let (_, shortcut_revision) = self.shortcut_status();
            if state.generation != generation
                || state.applied_invalidation_revision != state.invalidation_revision
                || state.last_observation != Some((probed, shortcut_revision))
            {
                continue;
            }
            let Some(generation) = self
                .topology_tracker
                .if_current(version, || {
                    probe.check().map(|()| state.observe_topology(version))
                })
                .transpose()?
            else {
                continue;
            };
            drop(state);
            probe.check()?;
            let mut snapshot =
                build_capabilities(self.arch, probed.session, probed.permissions, generation);
            if probed.session.graphical_session {
                snapshot.features.control_global_shortcut = shortcut;
            }
            snapshot.topology_version = version;
            snapshot.topology_coverage = if version.is_some() {
                TopologyCoverage::All
            } else {
                TopologyCoverage::Unknown
            };
            return Ok(snapshot);
        }
        Err(PlatformError::session_unavailable(
            "读取显示拓扑期间 macOS 会话或能力代次已变化。",
        ))
    }

    fn shortcut_status(&self) -> (FeatureStatus, u64) {
        #[cfg(any(target_os = "macos", test))]
        {
            self.emergency.shortcut_status()
        }
        #[cfg(not(any(target_os = "macos", test)))]
        {
            (FeatureStatus::unimplemented(), 0)
        }
    }
}

impl DesktopSession for MacOsBackend {
    fn os(&self) -> PlatformOs {
        PlatformOs::Macos
    }

    fn arch(&self) -> PlatformArch {
        self.arch
    }

    fn backend(&self) -> BackendKind {
        BackendKind::MacosQuartz
    }

    fn backend_version(&self) -> &str {
        BACKEND_VERSION
    }

    fn capabilities(&self) -> CapabilitySnapshot {
        match self.capabilities_with_deadline(&ProbeDeadline::unlimited()) {
            Ok(snapshot) => snapshot,
            Err(_) => {
                let generation = self
                    .state
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner)
                    .generation;
                build_backend_unavailable_capabilities(self.arch, generation)
            }
        }
    }

    fn capabilities_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<CapabilitySnapshot, PlatformError> {
        #[cfg(target_os = "macos")]
        if self.native_topology {
            return self
                .capabilities_with_topology_probe(probe, |p| self.topology_with_deadline(p));
        }
        let (probed, generation, shortcut) = self.refresh_with_deadline(probe)?;
        probe.check()?;
        let mut snapshot =
            build_capabilities(self.arch, probed.session, probed.permissions, generation);
        if probed.session.graphical_session {
            snapshot.features.control_global_shortcut = shortcut;
        }
        Ok(snapshot)
    }

    fn topology(&self) -> Result<DisplayTopology, PlatformError> {
        self.topology_with_deadline(&ProbeDeadline::unlimited())
    }

    fn topology_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<DisplayTopology, PlatformError> {
        #[cfg(any(target_os = "macos", test))]
        let topology_revision = self.topology_tracker.revision();
        probe.check()?;
        let graphical_session = match &self.session_probe {
            Some(session_probe) => self.session_cache.get_or_probe(
                session_probe,
                probe,
                &self.session_probe_gate,
                &self.native_probe_executor,
            )?,
            None => {
                self.refresh_with_deadline(probe)?
                    .0
                    .session
                    .graphical_session
            }
        };
        probe.check()?;
        if !graphical_session {
            #[cfg(any(target_os = "macos", test))]
            self.topology_tracker
                .invalidate_if_current(topology_revision);
            return Err(PlatformError::session_unavailable(
                "当前进程不在活动 macOS 图形会话中。",
            ));
        }
        #[cfg(target_os = "macos")]
        if self.native_topology {
            let tracker = Arc::clone(&self.topology_tracker);
            return self
                .native_probe_executor
                .run(probe, move |probe| tracker.read(probe));
        }
        Err(PlatformError::capability_not_implemented(
            "当前 macOS 探测器未提供原生显示拓扑。",
        ))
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
        #[cfg(target_os = "macos")]
        {
            self
        }
        #[cfg(not(target_os = "macos"))]
        {
            &self.ports
        }
    }

    fn emergency(&self) -> &dyn EmergencyControl {
        #[cfg(any(target_os = "macos", test))]
        {
            &self.emergency
        }
        #[cfg(not(any(target_os = "macos", test)))]
        {
            &self.ports
        }
    }

    fn credentials(&self) -> &dyn CredentialStore {
        &self.ports
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use super::*;

    #[test]
    fn macos_capabilities_separate_tcc_domains_and_never_forge_available_in_m1() {
        let caps = build_capabilities(
            PlatformArch::Arm64,
            MacOsSessionFacts {
                graphical_session: true,
            },
            MacOsPermissionFacts {
                screen_recording: PermissionGrant::Missing,
                input_monitoring: PermissionGrant::Denied,
                accessibility: PermissionGrant::Granted,
            },
            2,
        );
        caps.validate().unwrap();
        assert_eq!(
            caps.features.capture_display.state,
            FeatureState::PermissionRequired
        );
        assert_eq!(
            caps.features.record_all_displays.state,
            FeatureState::Denied
        );
        assert_eq!(
            caps.features.input_keyboard.state,
            FeatureState::Unimplemented
        );

        let headless = MacOsBackend::from_facts(
            PlatformArch::Arm64,
            MacOsSessionFacts {
                graphical_session: false,
            },
            MacOsPermissionFacts {
                screen_recording: PermissionGrant::Granted,
                input_monitoring: PermissionGrant::Granted,
                accessibility: PermissionGrant::Granted,
            },
        )
        .with_isolated_executor();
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
    fn macos_backend_tracks_live_tcc_grant_revocation_and_session_transitions() {
        let raw = Arc::new(Mutex::new(MacOsRawProbe {
            graphical_session: true,
            screen_recording: false,
            input_monitoring: false,
            accessibility: false,
        }));
        let reader = Arc::clone(&raw);
        let backend =
            MacOsBackend::with_raw_probe(PlatformArch::Arm64, move || *reader.lock().unwrap())
                .with_isolated_executor();

        // Step 1: All three TCC permissions initially missing -> permissionRequired, generation 1.
        let c1 = backend.capabilities();
        c1.validate().unwrap();
        assert_eq!(c1.generation, 1);
        assert_eq!(
            c1.features.capture_display.state,
            FeatureState::PermissionRequired
        );
        assert_eq!(
            c1.features.record_keyboard.state,
            FeatureState::PermissionRequired
        );
        assert_eq!(
            c1.features.input_keyboard.state,
            FeatureState::PermissionRequired
        );
        assert_eq!(backend.capabilities().generation, 1);

        // Step 2: Grant Input Monitoring & Accessibility while Screen Recording remains missing.
        *raw.lock().unwrap() = MacOsRawProbe {
            graphical_session: true,
            screen_recording: false,
            input_monitoring: true,
            accessibility: true,
        };
        let c2 = backend.capabilities();
        c2.validate().unwrap();
        assert_eq!(c2.generation, 2);
        assert_eq!(
            c2.features.capture_display.state,
            FeatureState::PermissionRequired
        );
        assert_eq!(
            c2.features.record_all_displays.state,
            FeatureState::Unimplemented
        );
        assert_eq!(
            c2.features.input_keyboard.state,
            FeatureState::Unimplemented
        );

        // Step 3: Revoke Accessibility -> surfaces as Denied while Input Monitoring stays granted (Unimplemented).
        *raw.lock().unwrap() = MacOsRawProbe {
            graphical_session: true,
            screen_recording: false,
            input_monitoring: true,
            accessibility: false,
        };
        let c3 = backend.capabilities();
        c3.validate().unwrap();
        assert_eq!(c3.generation, 3);
        assert_eq!(
            c3.features.capture_display.state,
            FeatureState::PermissionRequired
        );
        assert_eq!(
            c3.features.record_keyboard.state,
            FeatureState::Unimplemented
        );
        assert_eq!(c3.features.input_keyboard.state, FeatureState::Denied);
        assert_eq!(
            c3.features.input_keyboard.reason,
            FeatureReason::PermissionDenied
        );

        // Step 4: Leave graphical session -> all SessionUnavailable, generation bumps to 4.
        *raw.lock().unwrap() = MacOsRawProbe {
            graphical_session: false,
            screen_recording: false,
            input_monitoring: false,
            accessibility: false,
        };
        let c4 = backend.capabilities();
        c4.validate().unwrap();
        assert_eq!(c4.generation, 4);
        assert!(
            c4.features
                .entries()
                .iter()
                .all(|(_, s)| s.state == FeatureState::SessionUnavailable)
        );
        assert_eq!(backend.topology().unwrap_err().code, "SESSION_UNAVAILABLE");

        // Step 5: Explicit invalidation bumps generation.
        backend.invalidate();
        assert_eq!(backend.capabilities().generation, 5);
    }

    #[test]
    fn macos_backend_serializes_concurrent_raw_probes_and_recovers_after_probe_failure() {
        use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
        use std::sync::{Arc, Mutex, mpsc};
        use std::thread;

        let raw = Arc::new(Mutex::new(MacOsRawProbe {
            graphical_session: true,
            screen_recording: true,
            input_monitoring: true,
            accessibility: true,
        }));
        let in_probe = Arc::new(AtomicBool::new(false));
        let calls = Arc::new(AtomicUsize::new(0));
        let panic_next = Arc::new(AtomicBool::new(false));
        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let release_rx = Arc::new(Mutex::new(release_rx));

        let raw_p = Arc::clone(&raw);
        let in_probe_p = Arc::clone(&in_probe);
        let calls_p = Arc::clone(&calls);
        let panic_p = Arc::clone(&panic_next);
        let release_p = Arc::clone(&release_rx);
        let backend = Arc::new(
            MacOsBackend::with_raw_probe(PlatformArch::Arm64, move || {
                assert!(
                    !in_probe_p.swap(true, Ordering::SeqCst),
                    "concurrent macOS TCC probe overlapped outside lock"
                );
                struct Guard(Arc<AtomicBool>);
                impl Drop for Guard {
                    fn drop(&mut self) {
                        self.0.store(false, Ordering::SeqCst);
                    }
                }
                let _guard = Guard(Arc::clone(&in_probe_p));

                if panic_p.swap(false, Ordering::SeqCst) {
                    panic!("simulated transient TCC probe failure");
                }

                let call_no = calls_p.fetch_add(1, Ordering::SeqCst);
                let snapshot = *raw_p.lock().unwrap();
                if call_no == 0 {
                    entered_tx.send(()).unwrap();
                    release_p.lock().unwrap().recv().unwrap();
                }
                snapshot
            })
            .with_isolated_executor(),
        );

        let b1 = Arc::clone(&backend);
        let t1 = thread::spawn(move || b1.capabilities());
        entered_rx.recv().unwrap();

        // Revoke Accessibility while Thread 1 is inside the initial granted probe.
        raw.lock().unwrap().accessibility = false;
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
        // Because Thread 1 strictly serialized before Thread 2, tracker observed Granted -> Denied!
        assert_eq!(c2.generation, 2);
        assert_eq!(c2.features.input_keyboard.state, FeatureState::Denied);
        assert_eq!(
            c2.features.input_keyboard.reason,
            FeatureReason::PermissionDenied
        );
        assert_eq!(backend.capabilities().generation, 2);

        // A transient native-probe panic degrades capabilities without panicking the caller.
        panic_next.store(true, Ordering::SeqCst);
        let unavailable = backend.capabilities();
        unavailable.validate().unwrap();
        assert_eq!(
            unavailable.features.input_keyboard.state,
            FeatureState::Unsupported
        );
        assert_eq!(
            unavailable.features.input_keyboard.reason,
            FeatureReason::BackendUnavailable
        );

        // A subsequent refresh retains the previously observed permission history.
        backend.invalidate();
        let recovered = backend.capabilities();
        assert_eq!(recovered.generation, 3);
        assert_eq!(
            recovered.features.input_keyboard.state,
            FeatureState::Denied
        );
    }

    #[test]
    fn macos_topology_uses_lightweight_session_probe_without_tcc_calls() {
        use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

        let full_probe_calls = Arc::new(AtomicUsize::new(0));
        let graphical_session = Arc::new(AtomicBool::new(true));

        let full_probe_calls_p = Arc::clone(&full_probe_calls);
        let graphical_p = Arc::clone(&graphical_session);
        let graphical_s = Arc::clone(&graphical_session);
        let backend = MacOsBackend::with_session_probe(
            PlatformArch::Arm64,
            move || {
                full_probe_calls_p.fetch_add(1, Ordering::SeqCst);
                MacOsProbeState {
                    session: MacOsSessionFacts {
                        graphical_session: graphical_p.load(Ordering::SeqCst),
                    },
                    permissions: MacOsPermissionFacts {
                        screen_recording: PermissionGrant::Missing,
                        input_monitoring: PermissionGrant::Missing,
                        accessibility: PermissionGrant::Missing,
                    },
                }
            },
            move || graphical_s.load(Ordering::SeqCst),
        );

        assert_eq!(
            backend.topology().unwrap_err().code,
            "CAPABILITY_NOT_IMPLEMENTED"
        );
        graphical_session.store(false, Ordering::SeqCst);
        assert_eq!(backend.topology().unwrap_err().code, "SESSION_UNAVAILABLE");
        graphical_session.store(true, Ordering::SeqCst);
        assert_eq!(
            backend.topology().unwrap_err().code,
            "CAPABILITY_NOT_IMPLEMENTED"
        );
        assert_eq!(full_probe_calls.load(Ordering::SeqCst), 0);

        let caps = backend.capabilities();
        caps.validate().unwrap();
        assert_eq!(full_probe_calls.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn macos_live_session_cache_reuses_within_ttl_and_clears_on_invalidate() {
        use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

        let session_probe_calls = Arc::new(AtomicUsize::new(0));
        let graphical_session = Arc::new(AtomicBool::new(true));

        let graphical_p = Arc::clone(&graphical_session);
        let calls_s = Arc::clone(&session_probe_calls);
        let graphical_s = Arc::clone(&graphical_session);
        let backend = MacOsBackend::with_cached_session_probe(
            PlatformArch::Arm64,
            move || MacOsProbeState {
                session: MacOsSessionFacts {
                    graphical_session: graphical_p.load(Ordering::SeqCst),
                },
                permissions: MacOsPermissionFacts {
                    screen_recording: PermissionGrant::Missing,
                    input_monitoring: PermissionGrant::Missing,
                    accessibility: PermissionGrant::Missing,
                },
            },
            move || {
                calls_s.fetch_add(1, Ordering::SeqCst);
                graphical_s.load(Ordering::SeqCst)
            },
            Duration::from_millis(200),
        );

        assert_eq!(
            backend.topology().unwrap_err().code,
            "CAPABILITY_NOT_IMPLEMENTED"
        );
        assert_eq!(
            backend.topology().unwrap_err().code,
            "CAPABILITY_NOT_IMPLEMENTED"
        );
        assert_eq!(session_probe_calls.load(Ordering::SeqCst), 1);

        graphical_session.store(false, Ordering::SeqCst);
        backend.invalidate();
        assert_eq!(backend.topology().unwrap_err().code, "SESSION_UNAVAILABLE");
        assert_eq!(session_probe_calls.load(Ordering::SeqCst), 2);

        let short_calls = Arc::new(AtomicUsize::new(0));
        let short_session = Arc::new(AtomicBool::new(true));
        let short_p = Arc::clone(&short_session);
        let short_calls_s = Arc::clone(&short_calls);
        let short_s = Arc::clone(&short_session);
        let short_backend = MacOsBackend::with_cached_session_probe(
            PlatformArch::Arm64,
            move || MacOsProbeState {
                session: MacOsSessionFacts {
                    graphical_session: short_p.load(Ordering::SeqCst),
                },
                permissions: MacOsPermissionFacts {
                    screen_recording: PermissionGrant::Missing,
                    input_monitoring: PermissionGrant::Missing,
                    accessibility: PermissionGrant::Missing,
                },
            },
            move || {
                short_calls_s.fetch_add(1, Ordering::SeqCst);
                short_s.load(Ordering::SeqCst)
            },
            Duration::from_millis(15),
        );

        assert_eq!(
            short_backend.topology().unwrap_err().code,
            "CAPABILITY_NOT_IMPLEMENTED"
        );
        assert_eq!(short_calls.load(Ordering::SeqCst), 1);

        short_session.store(false, Ordering::SeqCst);
        std::thread::sleep(Duration::from_millis(25));
        assert_eq!(
            short_backend.topology().unwrap_err().code,
            "SESSION_UNAVAILABLE"
        );
        assert_eq!(short_calls.load(Ordering::SeqCst), 2);
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn macos_live_probe_produces_valid_snapshot() {
        let backend = MacOsBackend::detect();
        let caps = backend.capabilities();
        caps.validate().unwrap();
        // Live macOS runner must never forge available in M1.
        assert!(
            caps.features
                .entries()
                .iter()
                .all(|(_, s)| s.state != FeatureState::Available)
        );
        match backend.topology() {
            Ok(topology) => {
                topology.validate().unwrap();
                assert!(matches!(
                    topology,
                    DisplayTopology::DisplayLocal(ref local)
                        if local.native_space == deskweave_platform_api::NativeSpace::QuartzPoints
                            && local.coverage == deskweave_platform_api::LocalTopologyCoverage::All
                ));
            }
            Err(error) => assert!(matches!(
                error.code,
                "CAPABILITY_NOT_IMPLEMENTED" | "SESSION_UNAVAILABLE" | "DISPLAY_TOPOLOGY_CHANGED"
            )),
        }
    }

    #[test]
    fn macos_native_probe_executor_bounds_unresponsive_calls_and_recovers() {
        let executor = NativeProbeExecutor::new();
        let release = Arc::new((Mutex::new(false), Condvar::new()));
        let active = Arc::new(AtomicUsize::new(0));
        let max_active = Arc::new(AtomicUsize::new(0));
        let started = Arc::new(AtomicUsize::new(0));
        let mut callers = Vec::new();

        for _ in 0..MAX_MACOS_NATIVE_PROBE_WORKERS {
            let executor = executor.clone();
            let release = Arc::clone(&release);
            let active = Arc::clone(&active);
            let max_active = Arc::clone(&max_active);
            let started = Arc::clone(&started);
            callers.push(std::thread::spawn(move || {
                let deadline =
                    ProbeDeadline::new(Some(Instant::now() + Duration::from_secs(2)), None);
                executor.run(&deadline, move |_probe| {
                    let current = active.fetch_add(1, Ordering::SeqCst) + 1;
                    max_active.fetch_max(current, Ordering::SeqCst);
                    started.fetch_add(1, Ordering::SeqCst);
                    let (lock, changed) = &*release;
                    let mut released = lock
                        .lock()
                        .unwrap_or_else(std::sync::PoisonError::into_inner);
                    while !*released {
                        released = changed
                            .wait(released)
                            .unwrap_or_else(std::sync::PoisonError::into_inner);
                    }
                    active.fetch_sub(1, Ordering::SeqCst);
                    Ok(true)
                })
            }));
        }

        let start_deadline = Instant::now() + Duration::from_secs(2);
        while started.load(Ordering::SeqCst) < MAX_MACOS_NATIVE_PROBE_WORKERS
            && Instant::now() < start_deadline
        {
            std::thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(
            started.load(Ordering::SeqCst),
            MAX_MACOS_NATIVE_PROBE_WORKERS
        );

        for caller in callers {
            let error = caller.join().unwrap().unwrap_err();
            assert_eq!(error.code, "DEADLINE_EXCEEDED");
        }
        assert_eq!(executor.active_workers(), MAX_MACOS_NATIVE_PROBE_WORKERS);

        let overflow = executor.run(
            &ProbeDeadline::new(Some(Instant::now() + Duration::from_secs(1)), None),
            |_| Ok(false),
        );
        assert_eq!(overflow.unwrap_err().code, "DESKTOP_BUSY");
        let budget = ProbeDeadline::unlimited();
        assert_eq!(executor.sample_hotkey_session(&budget, || 1).unwrap(), 1);
        let occupied = NativeProbeExecutor::reserve(&executor.hotkey_active, 1).unwrap();
        assert_eq!(
            executor
                .sample_hotkey_session(&budget, || 1)
                .unwrap_err()
                .code,
            "DESKTOP_BUSY"
        );
        drop(occupied);
        assert_eq!(executor.sample_hotkey_session(&budget, || 1).unwrap(), 1);
        assert_eq!(
            started.load(Ordering::SeqCst),
            MAX_MACOS_NATIVE_PROBE_WORKERS
        );
        assert_eq!(
            max_active.load(Ordering::SeqCst),
            MAX_MACOS_NATIVE_PROBE_WORKERS
        );

        assert_eq!(
            MacOsRawProbe::probe_with_executor(&executor)
                .unwrap_err()
                .code,
            "DESKTOP_BUSY"
        );
        assert_eq!(
            MacOsSessionFacts::probe_with_executor(&executor)
                .unwrap_err()
                .code,
            "DESKTOP_BUSY"
        );

        let probed_state = MacOsProbeState {
            session: MacOsSessionFacts {
                graphical_session: true,
            },
            permissions: MacOsPermissionFacts {
                screen_recording: PermissionGrant::Granted,
                input_monitoring: PermissionGrant::Granted,
                accessibility: PermissionGrant::Granted,
            },
        };
        let backend = MacOsBackend::with_deadline_probe_and_executor(
            PlatformArch::Arm64,
            move |probe| {
                probe.check()?;
                Ok(probed_state)
            },
            executor.clone(),
        );
        let unavailable = backend.capabilities();
        unavailable.validate().unwrap();
        assert_eq!(
            unavailable.features.input_keyboard.state,
            FeatureState::Unsupported
        );
        assert_eq!(
            unavailable.features.input_keyboard.reason,
            FeatureReason::BackendUnavailable
        );

        {
            let (lock, changed) = &*release;
            *lock
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner) = true;
            changed.notify_all();
        }

        let recovery_deadline = Instant::now() + Duration::from_secs(2);
        while executor.active_workers() != 0 && Instant::now() < recovery_deadline {
            std::thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(executor.active_workers(), 0);

        let _raw = MacOsRawProbe::probe_with_executor(&executor).unwrap();
        let _session = MacOsSessionFacts::probe_with_executor(&executor).unwrap();
        let recovered_capabilities = backend.capabilities();
        recovered_capabilities.validate().unwrap();
        assert_eq!(
            recovered_capabilities.features.input_keyboard.state,
            FeatureState::Unimplemented
        );

        let recovered = executor
            .run(
                &ProbeDeadline::new(Some(Instant::now() + Duration::from_secs(1)), None),
                |_| Ok(42_u8),
            )
            .unwrap();
        assert_eq!(recovered, 42);
    }

    #[test]
    fn macos_capability_refresh_allows_invalidation_while_native_probe_is_blocked() {
        let (started_tx, started_rx) = std::sync::mpsc::channel();
        let release = Arc::new((Mutex::new(false), Condvar::new()));
        let release_probe = Arc::clone(&release);
        let block_once = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let block_probe = Arc::clone(&block_once);
        let calls = Arc::new(AtomicUsize::new(0));
        let calls_probe = Arc::clone(&calls);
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
        let executor = NativeProbeExecutor::new();
        let backend = Arc::new(MacOsBackend::with_deadline_probe_and_executor(
            PlatformArch::Arm64,
            move |probe| {
                probe.check()?;
                calls_probe.fetch_add(1, Ordering::SeqCst);
                if block_probe.swap(false, Ordering::SeqCst) {
                    started_tx.send(()).unwrap();
                    let (lock, changed) = &*release_probe;
                    let mut released = lock
                        .lock()
                        .unwrap_or_else(std::sync::PoisonError::into_inner);
                    while !*released {
                        released = changed
                            .wait(released)
                            .unwrap_or_else(std::sync::PoisonError::into_inner);
                    }
                }
                probe.check()?;
                Ok(facts)
            },
            executor,
        ));

        assert_eq!(backend.capabilities().generation, 1);
        block_once.store(true, Ordering::SeqCst);

        let refresh_backend = Arc::clone(&backend);
        let refresh = std::thread::spawn(move || {
            refresh_backend.capabilities_with_deadline(&ProbeDeadline::new(
                Some(Instant::now() + Duration::from_secs(5)),
                None,
            ))
        });
        started_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("capability probe did not enter the blocking substitute");

        let (invalidate_tx, invalidate_rx) = std::sync::mpsc::channel();
        let invalidate_backend = Arc::clone(&backend);
        let invalidate = std::thread::spawn(move || {
            invalidate_backend.invalidate();
            invalidate_tx.send(()).unwrap();
        });
        let invalidation_completed = invalidate_rx
            .recv_timeout(Duration::from_millis(250))
            .is_ok();

        {
            let (lock, changed) = &*release;
            *lock
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner) = true;
            changed.notify_all();
        }

        let refreshed = refresh.join().unwrap().unwrap();
        invalidate.join().unwrap();
        assert!(
            invalidation_completed,
            "invalidate() waited for the blocked native capability probe"
        );
        assert_eq!(refreshed.generation, 2);
        assert_eq!(calls.load(Ordering::SeqCst), 3);
        refreshed.validate().unwrap();
    }

    #[test]
    fn macos_session_cache_invalidation_discards_in_flight_probe_result() {
        let (started_tx, started_rx) = std::sync::mpsc::channel();
        let release = Arc::new((Mutex::new(false), Condvar::new()));
        let calls = Arc::new(AtomicUsize::new(0));
        let release_probe = Arc::clone(&release);
        let calls_probe = Arc::clone(&calls);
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
        let backend = Arc::new(
            MacOsBackend::with_deadline_session_probe(
                PlatformArch::Arm64,
                move |probe| {
                    probe.check()?;
                    Ok(facts)
                },
                move |_probe| {
                    let call = calls_probe.fetch_add(1, Ordering::SeqCst) + 1;
                    if call == 1 {
                        started_tx.send(()).unwrap();
                        let (lock, changed) = &*release_probe;
                        let mut released = lock
                            .lock()
                            .unwrap_or_else(std::sync::PoisonError::into_inner);
                        while !*released {
                            released = changed
                                .wait(released)
                                .unwrap_or_else(std::sync::PoisonError::into_inner);
                        }
                        Ok(true)
                    } else {
                        Ok(false)
                    }
                },
                Duration::from_secs(60),
            )
            .with_isolated_executor(),
        );

        let backend_for_call = Arc::clone(&backend);
        let call = std::thread::spawn(move || {
            backend_for_call.topology_with_deadline(&ProbeDeadline::new(
                Some(Instant::now() + Duration::from_secs(5)),
                None,
            ))
        });
        started_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("uninterruptible session probe did not start");

        let (invalidate_tx, invalidate_rx) = std::sync::mpsc::channel();
        let backend_for_invalidate = Arc::clone(&backend);
        let invalidate_call = std::thread::spawn(move || {
            backend_for_invalidate.invalidate();
            invalidate_tx.send(()).unwrap();
        });
        invalidate_rx
            .recv_timeout(Duration::from_millis(250))
            .expect("cache invalidation waited for the uninterruptible probe");
        invalidate_call.join().unwrap();
        {
            let (lock, changed) = &*release;
            *lock
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner) = true;
            changed.notify_all();
        }

        assert_eq!(
            call.join().unwrap().unwrap_err().code,
            "SESSION_UNAVAILABLE"
        );
        assert_eq!(calls.load(Ordering::SeqCst), 2);
        assert_eq!(backend.topology().unwrap_err().code, "SESSION_UNAVAILABLE");
        assert_eq!(calls.load(Ordering::SeqCst), 2);
    }

    #[test]
    fn macos_session_cache_rejects_older_refresh_after_newer_session_observation() {
        let (refresh_started_tx, refresh_started_rx) = std::sync::mpsc::channel();
        let refresh_release = Arc::new((Mutex::new(false), Condvar::new()));
        let release_probe = Arc::clone(&refresh_release);
        let old_state = MacOsProbeState {
            session: MacOsSessionFacts {
                graphical_session: false,
            },
            permissions: MacOsPermissionFacts {
                screen_recording: PermissionGrant::Missing,
                input_monitoring: PermissionGrant::Missing,
                accessibility: PermissionGrant::Missing,
            },
        };
        let session_calls = Arc::new(AtomicUsize::new(0));
        let session_calls_probe = Arc::clone(&session_calls);
        let backend = Arc::new(
            MacOsBackend::with_deadline_session_probe(
                PlatformArch::Arm64,
                move |_probe| {
                    refresh_started_tx.send(()).unwrap();
                    let (lock, changed) = &*release_probe;
                    let mut released = lock
                        .lock()
                        .unwrap_or_else(std::sync::PoisonError::into_inner);
                    while !*released {
                        released = changed
                            .wait(released)
                            .unwrap_or_else(std::sync::PoisonError::into_inner);
                    }
                    Ok(old_state)
                },
                move |probe| {
                    probe.check()?;
                    session_calls_probe.fetch_add(1, Ordering::SeqCst);
                    Ok(true)
                },
                Duration::from_secs(60),
            )
            .with_isolated_executor(),
        );

        let refresh_backend = Arc::clone(&backend);
        let refresh = std::thread::spawn(move || {
            refresh_backend.capabilities_with_deadline(&ProbeDeadline::new(
                Some(Instant::now() + Duration::from_secs(5)),
                None,
            ))
        });
        refresh_started_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("older capability refresh did not start");

        assert_eq!(
            backend
                .topology_with_deadline(&ProbeDeadline::new(
                    Some(Instant::now() + Duration::from_secs(2)),
                    None,
                ))
                .unwrap_err()
                .code,
            "CAPABILITY_NOT_IMPLEMENTED"
        );

        {
            let (lock, changed) = &*refresh_release;
            *lock
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner) = true;
            changed.notify_all();
        }
        refresh.join().unwrap().unwrap();

        assert_eq!(
            backend
                .topology_with_deadline(&ProbeDeadline::new(
                    Some(Instant::now() + Duration::from_secs(2)),
                    None,
                ))
                .unwrap_err()
                .code,
            "CAPABILITY_NOT_IMPLEMENTED"
        );
        assert_eq!(session_calls.load(Ordering::SeqCst), 1);
    }
}
