use std::sync::Mutex;

use deskweave_platform_api::{
    BackendKind, CapabilitySnapshot, CaptureSource, CredentialStore, DesktopSession,
    DisplayTopology, EmergencyControl, FeatureSet, FeatureStatus, InputClock, InputEmitter,
    InputRecorder, MAX_SAFE_INT, PausePoint, PlatformArch, PlatformError, PlatformOs,
    ProbeDeadline, TargetBinding, TopologyCoverage, TrajectoryVersion, UnimplementedPorts,
};
#[cfg(target_os = "linux")]
use deskweave_platform_api::{
    CleanupOutcome, HeldInput, NativeInputAction, SubmissionOutcome, TargetToken,
};

#[cfg(target_os = "linux")]
mod connection;
mod emergency;
#[cfg(target_os = "linux")]
mod takeover;
#[cfg(any(target_os = "linux", test))]
mod topology;
mod topology_tracker;
pub use topology_tracker::X11TopologyTracker;

pub use X11Display as X11HotkeyDisplay;
pub use emergency::X11Emergency;

/// A local X11 server socket and selected screen.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct X11Display {
    number: u16,
    screen: usize,
    endpoint: X11SocketIdentity,
}

impl X11Display {
    pub fn new(display: &str, endpoint: X11SocketIdentity) -> Option<Self> {
        Some(Self {
            number: parse_local_display_number(display)?.try_into().ok()?,
            screen: match display.trim().split_once('.') {
                Some((_, screen)) => screen.parse().ok()?,
                None => 0,
            },
            endpoint,
        })
    }
}

pub const BACKEND_VERSION: &str = "0.1.0";

/// Parses a local X11 display number from `DISPLAY` (e.g. `:0`, `:0.0`, `unix:1`, `unix/:2.0`).
/// Remote TCP displays like `host:0` return `None`.
pub fn parse_local_display_number(display: &str) -> Option<u32> {
    let trimmed = display.trim();
    let rest = trimmed
        .strip_prefix(':')
        .or_else(|| trimmed.strip_prefix("unix/:"))
        .or_else(|| trimmed.strip_prefix("unix:"))?;
    let (num_part, screen_part) = match rest.split_once('.') {
        Some((num, screen)) => (num, Some(screen)),
        None => (rest, None),
    };
    if num_part.is_empty() || !num_part.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    if let Some(screen) = screen_part
        && (screen.is_empty() || !screen.bytes().all(|b| b.is_ascii_digit()))
    {
        return None;
    }
    num_part.parse::<u32>().ok()
}

/// Stable kernel identity for a verified local X11 Unix socket endpoint.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct X11SocketIdentity {
    pub dev: u64,
    pub ino: u64,
    pub ctime: i64,
    pub ctime_nsec: i64,
}

/// Performs a bounded non-blocking `AF_UNIX` `SOCK_STREAM` liveness check on Linux.
///
/// Returns `true` only when a live listening peer exists on `path` (`connect` succeeds immediately,
/// returns `EAGAIN` due to a full listen backlog on an active `TCP_LISTEN` socket, or finishes
/// `EINPROGRESS` with `SO_ERROR == 0` within the bounded 50ms timeout). Stale socket files left
/// behind by crashed/closed servers return `ECONNREFUSED` -> `false`.
#[cfg(target_os = "linux")]
pub fn probe_unix_stream_listening(path: &std::path::Path) -> bool {
    probe_unix_stream_listening_with_deadline(path, &ProbeDeadline::unlimited()).unwrap_or(false)
}

#[cfg(target_os = "linux")]
pub fn probe_unix_stream_listening_with_deadline(
    path: &std::path::Path,
    probe: &ProbeDeadline,
) -> Result<bool, PlatformError> {
    use std::ffi::{c_int, c_short, c_ulong, c_ushort, c_void};
    use std::io::{Error, ErrorKind};
    use std::os::unix::ffi::OsStrExt;
    use std::time::Duration;

    const AF_UNIX: c_int = 1;
    const SOCK_STREAM: c_int = 1;
    const SOCK_NONBLOCK: c_int = 0o0004000;
    const SOCK_CLOEXEC: c_int = 0o2000000;
    const SOL_SOCKET: c_int = 1;
    const SO_ERROR: c_int = 4;
    const POLLOUT: c_short = 0x0004;
    const EINPROGRESS: i32 = 115;
    const PROBE_TIMEOUT: Duration = Duration::from_millis(50);
    const POLL_SLICE: Duration = Duration::from_millis(5);

    #[repr(C)]
    struct SockAddrUn {
        sun_family: c_ushort,
        sun_path: [u8; 108],
    }

    #[repr(C)]
    struct PollFd {
        fd: c_int,
        events: c_short,
        revents: c_short,
    }

    unsafe extern "C" {
        fn socket(domain: c_int, ty: c_int, protocol: c_int) -> c_int;
        fn connect(sockfd: c_int, addr: *const c_void, addrlen: u32) -> c_int;
        fn poll(fds: *mut PollFd, nfds: c_ulong, timeout: c_int) -> c_int;
        fn getsockopt(
            sockfd: c_int,
            level: c_int,
            optname: c_int,
            optval: *mut c_void,
            optlen: *mut u32,
        ) -> c_int;
        fn close(fd: c_int) -> c_int;
    }

    struct FdGuard(c_int);
    impl Drop for FdGuard {
        fn drop(&mut self) {
            // SAFETY: `self.0` is an owned socket file descriptor returned by `socket()`.
            unsafe {
                let _ = close(self.0);
            }
        }
    }

    probe.check()?;

    let bytes = path.as_os_str().as_bytes();
    if bytes.is_empty() || bytes.len() >= 108 || bytes.contains(&0) {
        return Ok(false);
    }

    // SAFETY: Creating a non-blocking close-on-exec AF_UNIX stream socket.
    let fd = unsafe { socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0) };
    if fd < 0 {
        return Ok(false);
    }
    let _guard = FdGuard(fd);

    let mut addr = SockAddrUn {
        sun_family: AF_UNIX as c_ushort,
        sun_path: [0u8; 108],
    };
    addr.sun_path[..bytes.len()].copy_from_slice(bytes);
    let addr_len = (std::mem::offset_of!(SockAddrUn, sun_path) + bytes.len() + 1) as u32;
    let budget = probe.effective_timeout(PROBE_TIMEOUT)?;
    let deadline = std::time::Instant::now() + budget;

    loop {
        probe.check()?;
        // SAFETY: `fd` is a valid socket descriptor and `addr` is valid for `addr_len` bytes.
        let rc = unsafe { connect(fd, (&raw const addr).cast::<c_void>(), addr_len) };
        if rc == 0 {
            return Ok(true);
        }
        let err = Error::last_os_error();
        match err.kind() {
            // On Linux AF_UNIX SOCK_STREAM, non-blocking connect returns EAGAIN only when a live
            // listening socket exists on that inode and its accept backlog is currently full.
            ErrorKind::WouldBlock => return Ok(true),
            ErrorKind::Interrupted => {
                probe.check()?;
                if std::time::Instant::now() >= deadline {
                    return Ok(false);
                }
                continue;
            }
            _ if err.raw_os_error() == Some(EINPROGRESS) => loop {
                probe.check()?;
                let Some(local_rem) = deadline.checked_duration_since(std::time::Instant::now())
                else {
                    probe.check()?;
                    return Ok(false);
                };
                let step_rem = probe.effective_timeout(local_rem.min(POLL_SLICE))?;
                let wait_ms = step_rem.as_millis().clamp(1, 5) as c_int;
                let mut pfd = PollFd {
                    fd,
                    events: POLLOUT,
                    revents: 0,
                };
                // SAFETY: `pfd` points to 1 valid `PollFd` entry.
                let ready = unsafe { poll(&raw mut pfd, 1, wait_ms) };
                if ready < 0 {
                    if Error::last_os_error().kind() == ErrorKind::Interrupted {
                        continue;
                    }
                    return Ok(false);
                }
                if ready == 0 {
                    continue;
                }
                let mut so_error: c_int = 0;
                let mut opt_len = std::mem::size_of::<c_int>() as u32;
                // SAFETY: `so_error` and `opt_len` are valid writable pointers.
                let opt_rc = unsafe {
                    getsockopt(
                        fd,
                        SOL_SOCKET,
                        SO_ERROR,
                        (&raw mut so_error).cast::<c_void>(),
                        &raw mut opt_len,
                    )
                };
                return Ok(opt_rc == 0 && so_error == 0);
            },
            _ => return Ok(false),
        }
    }
}

#[cfg(not(target_os = "linux"))]
pub fn probe_unix_stream_listening(path: &std::path::Path) -> bool {
    probe_unix_stream_listening_with_deadline(path, &ProbeDeadline::unlimited()).unwrap_or(false)
}

#[cfg(not(target_os = "linux"))]
pub fn probe_unix_stream_listening_with_deadline(
    path: &std::path::Path,
    probe: &ProbeDeadline,
) -> Result<bool, PlatformError> {
    let _ = path;
    probe.check()?;
    Ok(false)
}

/// Probes a specific local X11 Unix socket path on Linux, verifying it is a non-symlink Unix
/// socket with an active listening peer and returning its stable filesystem identity while
/// honoring `probe` deadlines and cancellation.
pub fn probe_x11_socket_path_with_deadline(
    path: &std::path::Path,
    probe: &ProbeDeadline,
) -> Result<Option<X11SocketIdentity>, PlatformError> {
    probe.check()?;
    #[cfg(target_os = "linux")]
    {
        for _ in 0..2 {
            probe.check()?;
            let Some(before) = x11_socket_path_identity(path) else {
                return Ok(None);
            };
            if !probe_unix_stream_listening_with_deadline(path, probe)? {
                return Ok(None);
            }
            probe.check()?;
            let Some(after) = x11_socket_path_identity(path) else {
                return Ok(None);
            };
            if before == after {
                return Ok(Some(after));
            }
        }
        Ok(None)
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = path;
        Ok(None)
    }
}

#[cfg(target_os = "linux")]
fn x11_socket_path_identity(path: &std::path::Path) -> Option<X11SocketIdentity> {
    use std::os::unix::fs::{FileTypeExt, MetadataExt};

    let metadata = std::fs::symlink_metadata(path).ok()?;
    metadata.file_type().is_socket().then(|| X11SocketIdentity {
        dev: metadata.dev(),
        ino: metadata.ino(),
        ctime: metadata.ctime(),
        ctime_nsec: metadata.ctime_nsec(),
    })
}

/// Probes a specific local X11 Unix socket path on Linux, verifying it is a non-symlink Unix
/// socket with an active listening peer and returning its stable filesystem identity.
pub fn probe_x11_socket_path(path: &std::path::Path) -> Option<X11SocketIdentity> {
    probe_x11_socket_path_with_deadline(path, &ProbeDeadline::unlimited())
        .ok()
        .flatten()
}

/// Probes the local X11 Unix socket `/tmp/.X11-unix/X<n>` on Linux while honoring `probe`
/// deadlines and cancellation.
pub fn x11_socket_identity_with_deadline(
    display: &str,
    probe: &ProbeDeadline,
) -> Result<Option<X11SocketIdentity>, PlatformError> {
    probe.check()?;
    let Some(num) = parse_local_display_number(display) else {
        return Ok(None);
    };
    let path = std::path::PathBuf::from(format!("/tmp/.X11-unix/X{num}"));
    probe_x11_socket_path_with_deadline(&path, probe)
}

/// Probes the local X11 Unix socket `/tmp/.X11-unix/X<n>` on Linux and returns its stable
/// filesystem identity when present as a non-symlink Unix socket with an active listener.
pub fn x11_socket_identity(display: &str) -> Option<X11SocketIdentity> {
    x11_socket_identity_with_deadline(display, &ProbeDeadline::unlimited())
        .ok()
        .flatten()
}

/// Checks whether the local X11 Unix socket `/tmp/.X11-unix/X<n>` exists on Linux.
pub fn x11_socket_exists(display: &str) -> bool {
    x11_socket_identity(display).is_some()
}

pub fn build_capabilities(
    arch: PlatformArch,
    session_active: bool,
    generation: u64,
) -> CapabilitySnapshot {
    let status = if session_active {
        FeatureStatus::unimplemented()
    } else {
        FeatureStatus::session_unavailable()
    };
    CapabilitySnapshot {
        os: PlatformOs::Linux,
        arch,
        backend: BackendKind::LinuxX11,
        backend_version: BACKEND_VERSION.to_owned(),
        generation,
        topology_version: None,
        topology_coverage: TopologyCoverage::Unknown,
        trajectory_versions: vec![TrajectoryVersion::V1_0, TrajectoryVersion::V1_1],
        features: FeatureSet::all(status),
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct ObservedX11State {
    active: bool,
    endpoint: Option<X11SocketIdentity>,
}

struct TrackedX11State {
    last_state: Option<ObservedX11State>,
    generation: u64,
    probe_seq: u64,
    committed_seq: u64,
    invalidate_seq: u64,
    committed_invalidate_seq: u64,
}

type X11ProbeFn =
    Box<dyn Fn(&ProbeDeadline) -> Result<ObservedX11State, PlatformError> + Send + Sync>;

pub struct LinuxX11Backend {
    arch: PlatformArch,
    probe: X11ProbeFn,
    state: Mutex<TrackedX11State>,
    topology_tracker: X11TopologyTracker,
    ports: UnimplementedPorts,
}

impl LinuxX11Backend {
    pub fn new(arch: PlatformArch, session_active: bool) -> Self {
        Self::with_probe(arch, move || session_active)
    }

    pub fn with_probe(
        arch: PlatformArch,
        probe: impl Fn() -> bool + Send + Sync + 'static,
    ) -> Self {
        Self::from_observed_probe(arch, move |p| {
            p.check()?;
            Ok(ObservedX11State {
                active: probe(),
                endpoint: None,
            })
        })
    }

    pub fn with_endpoint_probe(
        arch: PlatformArch,
        probe: impl Fn() -> Option<X11SocketIdentity> + Send + Sync + 'static,
    ) -> Self {
        Self::from_observed_probe(arch, move |p| {
            p.check()?;
            let endpoint = probe();
            p.check()?;
            Ok(ObservedX11State {
                active: endpoint.is_some(),
                endpoint,
            })
        })
    }

    pub fn with_deadline_probe(
        arch: PlatformArch,
        probe: impl Fn(&ProbeDeadline) -> Result<Option<X11SocketIdentity>, PlatformError>
        + Send
        + Sync
        + 'static,
    ) -> Self {
        Self::from_observed_probe(arch, move |p| {
            p.check()?;
            let endpoint = probe(p)?;
            p.check()?;
            Ok(ObservedX11State {
                active: endpoint.is_some(),
                endpoint,
            })
        })
    }

    fn from_observed_probe(
        arch: PlatformArch,
        probe: impl Fn(&ProbeDeadline) -> Result<ObservedX11State, PlatformError>
        + Send
        + Sync
        + 'static,
    ) -> Self {
        Self {
            arch,
            probe: Box::new(probe),
            topology_tracker: X11TopologyTracker::new(),
            state: Mutex::new(TrackedX11State {
                last_state: None,
                generation: 1,
                probe_seq: 0,
                committed_seq: 0,
                invalidate_seq: 0,
                committed_invalidate_seq: 0,
            }),
            ports: UnimplementedPorts::new(PlatformOs::Linux),
        }
    }

    pub fn invalidate(&self) {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        state.invalidate_seq = state.invalidate_seq.wrapping_add(1);
    }

    fn refresh_topology_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<
        (
            bool,
            u64,
            Result<deskweave_platform_api::DisplayLocalTopology, PlatformError>,
        ),
        PlatformError,
    > {
        let sequence = self.topology_tracker.begin()?;
        let (active, session_generation) = self.refresh_with_deadline(probe)?;
        let display = if active {
            let state = self
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            state
                .last_state
                .and_then(|s| s.endpoint)
                .and_then(|endpoint| X11Display::new(&std::env::var("DISPLAY").ok()?, endpoint))
        } else {
            None
        };
        let topology = if let Some(display) = display {
            #[cfg(target_os = "linux")]
            {
                display.query_topology(probe)
            }
            #[cfg(not(target_os = "linux"))]
            {
                let _ = display;
                Err(PlatformError::capability_not_implemented(
                    "当前系统不支持 X11 显示拓扑。",
                ))
            }
        } else {
            Err(PlatformError::session_unavailable(
                "无法核验当前活动 X11 会话的本地显示端点。",
            ))
        };
        probe.check()?;
        let (after_active, after_generation) = self.refresh_with_deadline(probe)?;
        let after_display = if after_active {
            let state = self
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            state
                .last_state
                .and_then(|s| s.endpoint)
                .and_then(|endpoint| X11Display::new(&std::env::var("DISPLAY").ok()?, endpoint))
        } else {
            None
        };
        if active != after_active
            || session_generation != after_generation
            || display != after_display
        {
            self.topology_tracker.invalidate_session(
                sequence,
                after_generation,
                session_generation == after_generation,
            )?;
            return Err(PlatformError::session_unavailable(
                "读取显示拓扑期间 X11 会话发生变化。",
            ));
        }
        let (generation, tracked) = self.topology_tracker.finish(
            sequence,
            session_generation,
            topology.as_ref().ok().cloned(),
        )?;
        let result = match (topology, tracked) {
            (_, Some(layout)) => Ok(layout),
            (Err(error), None) => Err(error),
            (Ok(_), None) => Err(PlatformError::session_unavailable("X11 显示拓扑已失效。")),
        };
        Ok((active, generation, result))
    }

    fn refresh(&self) -> (bool, u64) {
        self.refresh_with_deadline(&ProbeDeadline::unlimited())
            .unwrap_or_else(|_| {
                let state = self
                    .state
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner);
                (state.last_state.is_some_and(|s| s.active), state.generation)
            })
    }

    fn refresh_with_deadline(&self, probe: &ProbeDeadline) -> Result<(bool, u64), PlatformError> {
        probe.check()?;
        let topology_sequence = self.topology_tracker.begin()?;
        let (my_seq, seen_inv_seq) = {
            let mut state = self
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            state.probe_seq = state.probe_seq.saturating_add(1);
            (state.probe_seq, state.invalidate_seq)
        };
        let observed = match (self.probe)(probe) {
            Ok(observed) => observed,
            Err(error) => {
                if probe.check().is_ok() {
                    let generation = self
                        .state
                        .lock()
                        .unwrap_or_else(std::sync::PoisonError::into_inner)
                        .generation;
                    self.topology_tracker.invalidate_session(
                        topology_sequence,
                        generation,
                        true,
                    )?;
                }
                return Err(error);
            }
        };
        probe.check()?;
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let active = if my_seq > state.committed_seq {
            let inv_pending = seen_inv_seq != state.committed_invalidate_seq;
            match state.last_state {
                None => {
                    state.last_state = Some(observed);
                    state.committed_invalidate_seq = seen_inv_seq;
                    state.committed_seq = my_seq;
                }
                Some(prev) if prev != observed || inv_pending => {
                    state.generation = state.generation.saturating_add(1).min(MAX_SAFE_INT);
                    state.last_state = Some(observed);
                    state.committed_invalidate_seq = seen_inv_seq;
                    state.committed_seq = my_seq;
                }
                Some(_) => {
                    state.committed_seq = my_seq;
                }
            }
            observed.active
        } else {
            state.last_state.map_or(observed.active, |s| s.active)
        };
        let generation = state.generation;
        drop(state);
        self.topology_tracker
            .invalidate_session(topology_sequence, generation, false)?;
        Ok((active, generation))
    }
}

#[cfg(target_os = "linux")]
impl InputEmitter for LinuxX11Backend {
    fn submit_event(
        &self,
        token: &TargetToken,
        action: &NativeInputAction,
    ) -> Result<SubmissionOutcome, PlatformError> {
        self.ports.submit_event(token, action)
    }

    fn release_held(&self, held: &[HeldInput]) -> Result<CleanupOutcome, PlatformError> {
        self.ports.release_held(held)
    }

    fn verify_takeover_input_state(&self, probe: &ProbeDeadline) -> Result<(), PlatformError> {
        let current_display = || {
            let observed = (self.probe)(probe)?;
            Ok(observed
                .endpoint
                .and_then(|endpoint| X11Display::new(&std::env::var("DISPLAY").ok()?, endpoint)))
        };
        let display = current_display()?.ok_or_else(|| {
            PlatformError::session_unavailable("无法核验当前活动 X11 会话的本地显示端点。")
        })?;
        display.verify_takeover_input_state(probe, current_display)
    }
}

impl DesktopSession for LinuxX11Backend {
    fn os(&self) -> PlatformOs {
        PlatformOs::Linux
    }

    fn arch(&self) -> PlatformArch {
        self.arch
    }

    fn backend(&self) -> BackendKind {
        BackendKind::LinuxX11
    }

    fn backend_version(&self) -> &str {
        BACKEND_VERSION
    }

    fn capabilities(&self) -> CapabilitySnapshot {
        self.capabilities_with_deadline(&ProbeDeadline::unlimited())
            .unwrap_or_else(|_| {
                let (active, session_generation) = self.refresh();
                let snapshot = self
                    .topology_tracker
                    .current_for_session(session_generation);
                let generation = snapshot.as_ref().map_or(
                    session_generation.max(self.topology_tracker.current_generation()),
                    |(generation, _)| *generation,
                );
                let mut capabilities = build_capabilities(self.arch, active, generation);
                if let Some((_, Some(topology))) = snapshot {
                    capabilities.topology_version = Some(topology.version);
                    capabilities.topology_coverage = TopologyCoverage::All;
                }
                capabilities
            })
    }

    fn capabilities_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<CapabilitySnapshot, PlatformError> {
        let (active, generation, topology) = self.refresh_topology_with_deadline(probe)?;
        let mut capabilities = build_capabilities(self.arch, active, generation);
        if let Ok(topology) = topology {
            capabilities.topology_version = Some(topology.version);
            capabilities.topology_coverage = TopologyCoverage::All;
        }
        Ok(capabilities)
    }

    fn topology(&self) -> Result<DisplayTopology, PlatformError> {
        self.topology_with_deadline(&ProbeDeadline::unlimited())
    }

    fn topology_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<DisplayTopology, PlatformError> {
        let (_, _, topology) = self.refresh_topology_with_deadline(probe)?;
        topology.map(DisplayTopology::DisplayLocal)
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
        #[cfg(target_os = "linux")]
        {
            self
        }
        #[cfg(not(target_os = "linux"))]
        {
            &self.ports
        }
    }

    fn emergency(&self) -> &dyn EmergencyControl {
        &self.ports
    }

    fn credentials(&self) -> &dyn CredentialStore {
        &self.ports
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;
    use std::sync::atomic::{AtomicBool, Ordering};

    use super::*;
    use deskweave_platform_api::FeatureState;

    #[test]
    fn display_parser_handles_local_and_rejects_remote_tcp() {
        assert_eq!(parse_local_display_number(":0"), Some(0));
        assert_eq!(parse_local_display_number(":1.0"), Some(1));
        assert_eq!(parse_local_display_number("unix:2"), Some(2));
        assert_eq!(parse_local_display_number("unix/:10.0"), Some(10));
        assert_eq!(parse_local_display_number("127.0.0.1:0"), None);
        assert_eq!(parse_local_display_number("example.com:0.0"), None);
        assert_eq!(parse_local_display_number(":0.garbage"), None);
        assert_eq!(parse_local_display_number(":0."), None);
        assert_eq!(parse_local_display_number(":0.0.1"), None);
        assert_eq!(parse_local_display_number(""), None);
    }

    #[test]
    fn standalone_x11_session_loss_invalidates_high_topology_versions() {
        use deskweave_platform_api::{
            DisplayLocalTopology, LocalDisplay, LocalTopologyCoverage, NativeSpace, PixelSize,
            Rotation,
        };

        let mode = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let observed_mode = Arc::clone(&mode);
        let backend = LinuxX11Backend::with_deadline_probe(PlatformArch::X64, move |probe| {
            probe.check()?;
            match observed_mode.load(Ordering::Acquire) {
                0 => Ok(Some(X11SocketIdentity {
                    dev: 1,
                    ino: 2,
                    ctime: 3,
                    ctime_nsec: 4,
                })),
                1 => Ok(None),
                _ => Err(PlatformError::session_unavailable("合成会话不可用。")),
            }
        });
        let layout = |width| DisplayLocalTopology {
            version: 0,
            native_space: NativeSpace::X11RootPixels,
            coverage: LocalTopologyCoverage::All,
            displays: vec![LocalDisplay {
                display_id: "synthetic".to_owned(),
                name: "synthetic".to_owned(),
                output_names: vec!["synthetic".to_owned()],
                pixel_size: PixelSize {
                    width,
                    height: 1080,
                },
                layout_bounds: None,
                rotation: Rotation::Deg0,
                primary: Some(true),
                pixel_to_native: None,
            }],
        };
        let probe = ProbeDeadline::unlimited();
        let (_, session) = backend.refresh_with_deadline(&probe).unwrap();
        let mut generation = 0;
        for width in [1920, 1600, 1280] {
            let sequence = backend.topology_tracker.begin().unwrap();
            let (next, topology) = backend
                .topology_tracker
                .finish(sequence, session, Some(layout(width)))
                .unwrap();
            generation = next;
            assert!(topology.is_some());
        }
        mode.store(2, Ordering::Release);
        let failed = backend.capabilities();
        assert_eq!(failed.topology_version, None);
        assert!(failed.generation > generation);
        mode.store(1, Ordering::Release);
        let lost = backend.capabilities();
        assert_eq!(lost.topology_version, None);
        assert!(lost.generation >= failed.generation);
        mode.store(0, Ordering::Release);
        let (_, restored_session) = backend.refresh_with_deadline(&probe).unwrap();
        let sequence = backend.topology_tracker.begin().unwrap();
        let (restored_generation, restored) = backend
            .topology_tracker
            .finish(sequence, restored_session, Some(layout(1280)))
            .unwrap();
        assert!(restored_generation > lost.generation);
        assert_eq!(restored.unwrap().version, 4);
    }

    #[test]
    fn x11_capabilities_are_valid_and_honest() {
        let active = LinuxX11Backend::new(PlatformArch::X64, true);
        let caps = active.capabilities();
        caps.validate().unwrap();
        assert_eq!(caps.generation, 1);
        assert!(
            caps.features
                .entries()
                .iter()
                .all(|(_, s)| s.state == FeatureState::Unimplemented)
        );
        assert_eq!(active.topology().unwrap_err().code, "SESSION_UNAVAILABLE");

        let inactive = LinuxX11Backend::new(PlatformArch::Arm64, false);
        let icaps = inactive.capabilities();
        icaps.validate().unwrap();
        assert!(
            icaps
                .features
                .entries()
                .iter()
                .all(|(_, s)| s.state == FeatureState::SessionUnavailable)
        );
        assert_eq!(inactive.topology().unwrap_err().code, "SESSION_UNAVAILABLE");
    }

    #[test]
    fn x11_backend_refreshes_and_bumps_generation_on_session_change() {
        let active = Arc::new(AtomicBool::new(true));
        let reader = Arc::clone(&active);
        let backend =
            LinuxX11Backend::with_probe(PlatformArch::X64, move || reader.load(Ordering::Acquire));

        assert_eq!(backend.capabilities().generation, 1);
        assert_eq!(backend.capabilities().generation, 1);

        active.store(false, Ordering::Release);
        let c2 = backend.capabilities();
        c2.validate().unwrap();
        assert_eq!(c2.generation, 2);
        assert_eq!(
            c2.features.input_keyboard.state,
            FeatureState::SessionUnavailable
        );
        assert_eq!(backend.topology().unwrap_err().code, "SESSION_UNAVAILABLE");

        active.store(true, Ordering::Release);
        let c3 = backend.capabilities();
        c3.validate().unwrap();
        assert_eq!(c3.generation, 3);
        assert_eq!(
            c3.features.input_keyboard.state,
            FeatureState::Unimplemented
        );

        backend.invalidate();
        assert_eq!(backend.capabilities().generation, 4);
    }

    #[test]
    fn x11_backend_bumps_generation_on_same_path_endpoint_replacement() {
        use std::sync::{Arc, Mutex};

        let endpoint = Arc::new(Mutex::new(Some(X11SocketIdentity {
            dev: 1,
            ino: 100,
            ctime: 1_700_000_000,
            ctime_nsec: 10,
        })));
        let reader = Arc::clone(&endpoint);
        let backend = LinuxX11Backend::with_endpoint_probe(PlatformArch::X64, move || {
            *reader.lock().unwrap()
        });

        assert_eq!(backend.capabilities().generation, 1);
        assert_eq!(backend.capabilities().generation, 1);

        // Atomic replacement on the same display path without ever observing absence.
        *endpoint.lock().unwrap() = Some(X11SocketIdentity {
            dev: 1,
            ino: 101,
            ctime: 1_700_000_001,
            ctime_nsec: 20,
        });
        let replaced = backend.capabilities();
        assert_eq!(replaced.generation, 2);
        assert_eq!(
            replaced.features.input_keyboard.state,
            FeatureState::Unimplemented
        );
        assert_eq!(backend.capabilities().generation, 2);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn x11_live_socket_probe_detects_closed_listener_with_retained_file_and_replacement() {
        use std::fs;
        use std::os::unix::fs::{FileTypeExt, symlink};
        use std::os::unix::net::UnixListener;
        use std::path::PathBuf;
        use std::time::{SystemTime, UNIX_EPOCH};

        struct TempDirGuard(PathBuf);
        impl Drop for TempDirGuard {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }

        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("dw-x11-{}-{stamp}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        let _cleanup = TempDirGuard(dir.clone());

        let sock_path = dir.join("X99");
        let staged_path = dir.join("X99.new");
        let link_path = dir.join("X99.link");

        let listener1 = UnixListener::bind(&sock_path).unwrap();
        symlink(&sock_path, &link_path).unwrap();
        // Symlinks to live sockets must still be rejected.
        assert!(probe_x11_socket_path(&link_path).is_none());

        let probe_path = sock_path.clone();
        let backend = LinuxX11Backend::with_endpoint_probe(PlatformArch::X64, move || {
            probe_x11_socket_path(&probe_path)
        });

        // Probe repeatedly beyond UnixListener's default listen(128) backlog without calling
        // accept() to verify non-blocking EAGAIN handling never deadlocks or drops liveness.
        for _ in 0..140 {
            let caps = backend.capabilities();
            assert_eq!(caps.generation, 1);
            assert_eq!(
                caps.features.input_keyboard.state,
                FeatureState::Unimplemented
            );
        }

        // Atomic same-path replacement bumps generation without intermediate absence.
        let listener2 = UnixListener::bind(&staged_path).unwrap();
        fs::rename(&staged_path, &sock_path).unwrap();
        drop(listener1);
        let replaced = backend.capabilities();
        assert_eq!(replaced.generation, 2);
        assert_eq!(
            replaced.features.input_keyboard.state,
            FeatureState::Unimplemented
        );

        // Close listener WITHOUT unlinking the socket file node -> must detect dead listener,
        // degrade capabilities to SessionUnavailable, and bump generation to 3.
        drop(listener2);
        assert!(sock_path.exists());
        assert!(
            fs::symlink_metadata(&sock_path)
                .unwrap()
                .file_type()
                .is_socket()
        );
        let stale = backend.capabilities();
        assert_eq!(stale.generation, 3);
        assert_eq!(
            stale.features.input_keyboard.state,
            FeatureState::SessionUnavailable
        );
        assert_eq!(backend.topology().unwrap_err().code, "SESSION_UNAVAILABLE");
    }

    #[test]
    fn x11_with_deadline_runs_unlocked_and_honors_short_deadline_and_cancel() {
        use std::sync::mpsc;
        use std::time::{Duration, Instant};

        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let release_rx = Mutex::new(release_rx);
        let first_probe = AtomicBool::new(true);
        let backend = Arc::new(LinuxX11Backend::with_deadline_probe(
            PlatformArch::X64,
            move |probe| {
                if first_probe.swap(false, Ordering::SeqCst) {
                    entered_tx.send(()).unwrap();
                    let _ = probe.sleep(Duration::from_millis(200));
                    let _ = release_rx.lock().unwrap().recv();
                }
                probe.check()?;
                Ok(Some(X11SocketIdentity {
                    dev: 1,
                    ino: 200,
                    ctime: 1_700_000_000,
                    ctime_nsec: 0,
                }))
            },
        ));

        let b1 = Arc::clone(&backend);
        let t1 = std::thread::spawn(move || {
            let dl = ProbeDeadline::new(Some(Instant::now() + Duration::from_secs(5)), None);
            b1.capabilities_with_deadline(&dl)
        });
        entered_rx.recv().unwrap();

        // `invalidate()` and concurrent short-deadline queries must not block behind Thread 1.
        backend.invalidate();
        let cancel = deskweave_platform_api::ProbeCancel::new();
        cancel.cancel();
        let cancelled =
            ProbeDeadline::new(Some(Instant::now() + Duration::from_secs(5)), Some(cancel));
        assert_eq!(
            backend.topology_with_deadline(&cancelled).unwrap_err().code,
            "SESSION_UNAVAILABLE"
        );
        let expired = ProbeDeadline::new(Some(Instant::now()), None);
        assert_eq!(
            backend
                .capabilities_with_deadline(&expired)
                .unwrap_err()
                .code,
            "DEADLINE_EXCEEDED"
        );

        let healthy = ProbeDeadline::new(Some(Instant::now() + Duration::from_secs(5)), None);
        let fast_caps = backend.capabilities_with_deadline(&healthy).unwrap();
        assert_eq!(fast_caps.generation, 1);

        release_tx.send(()).unwrap();
        let late_caps = t1.join().unwrap().unwrap();
        assert_eq!(late_caps.generation, 1);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn x11_socket_probe_with_deadline_stops_on_cancel_and_expiry() {
        use std::fs;
        use std::os::unix::net::UnixListener;
        use std::path::PathBuf;
        use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

        struct TempDirGuard(PathBuf);
        impl Drop for TempDirGuard {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }

        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("dw-x11-dl-{}-{stamp}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        let _cleanup = TempDirGuard(dir.clone());
        let sock_path = dir.join("X98");
        let _listener = UnixListener::bind(&sock_path).unwrap();

        let healthy = ProbeDeadline::new(Some(Instant::now() + Duration::from_secs(2)), None);
        assert!(
            probe_x11_socket_path_with_deadline(&sock_path, &healthy)
                .unwrap()
                .is_some()
        );

        let cancel = deskweave_platform_api::ProbeCancel::new();
        cancel.cancel();
        let cancelled =
            ProbeDeadline::new(Some(Instant::now() + Duration::from_secs(2)), Some(cancel));
        assert_eq!(
            probe_x11_socket_path_with_deadline(&sock_path, &cancelled)
                .unwrap_err()
                .code,
            "SESSION_UNAVAILABLE"
        );

        let expired = ProbeDeadline::new(Some(Instant::now()), None);
        assert_eq!(
            probe_unix_stream_listening_with_deadline(&sock_path, &expired)
                .unwrap_err()
                .code,
            "DEADLINE_EXCEEDED"
        );
    }
}
