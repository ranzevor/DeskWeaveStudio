use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, Weak};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};

use crate::capabilities::{BackendKind, CapabilitySnapshot, PlatformArch, PlatformOs};
use crate::control::PausePoint;
use crate::emergency::{EmergencyConfirmationBinding, EmergencyLatch, EmergencySnapshot};
use crate::error::PlatformError;
use crate::topology::{DisplayPoint, DisplayTopology, PhysicalPoint, PhysicalRect};
use crate::trajectory::{CoordinateMode, PointerButton, TrajectoryEvent};

/// Opaque target capability token issued by trusted native selection/binding.
/// Shared core never holds raw OS handles (HWND / CGEventRef / XID / PipeWire / EIS fd).
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(transparent)]
pub struct TargetToken(pub String);

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum TargetKind {
    Window,
    Display,
    Region,
    Desktop,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TargetDescriptor {
    pub token: TargetToken,
    pub display_name: String,
    pub kind: TargetKind,
    pub target_version: String,
    pub expires_at: String,
}

/// The picker pins the active display set and layout when it issues a grant.
/// A whole-desktop selection omits the individual display ID.
#[derive(Debug, Clone)]
pub struct DisplaySelection {
    pub topology: Arc<DisplayTopology>,
    pub display_id: Option<String>,
}

impl DisplaySelection {
    /// A click uses the pixel extent of the original output, never the layout
    /// bounds or the desktop's combined bounding rectangle.
    pub fn check_click_point(&self, point: &DisplayPoint) -> Result<(), PlatformError> {
        point.validate()?;
        let DisplayTopology::DisplayLocal(topology) = self.topology.as_ref() else {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "选择目标不支持屏内点击。",
            ));
        };
        let display = topology
            .displays
            .iter()
            .find(|d| {
                d.pixel_to_native.is_some()
                    && d.display_id == point.display_id
                    && self
                        .display_id
                        .as_ref()
                        .is_none_or(|id| id == &d.display_id)
            })
            .ok_or_else(|| {
                PlatformError::new("RESOURCE_DENIED", "所选目标不允许在此显示区域输入。")
            })?;
        if !display.contains_pixel(point.x, point.y) {
            return Err(PlatformError::invalid_argument(
                "点击位置超出显示区域的像素范围。",
            ));
        }
        Ok(())
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TargetStatus {
    Active,
    Unfocused,
    Lost,
    Expired,
}

struct ProbeCancelState {
    cancelled: bool,
    waiters: Vec<Weak<Condvar>>,
    callbacks: Vec<(u64, Box<dyn FnOnce() + Send>)>,
    children: Vec<Weak<ProbeCancelInner>>,
    next_id: u64,
}

impl Default for ProbeCancelState {
    fn default() -> Self {
        Self {
            cancelled: false,
            waiters: Vec::new(),
            callbacks: Vec::new(),
            children: Vec::new(),
            next_id: 1,
        }
    }
}

#[derive(Default)]
struct ProbeCancelInner {
    cancelled: AtomicBool,
    state: Mutex<ProbeCancelState>,
}

/// RAII handle removing an uncommitted `ProbeCancel::on_cancel` callback on drop.
pub struct CancelRegistration {
    inner: Weak<ProbeCancelInner>,
    id: u64,
}

impl Drop for CancelRegistration {
    fn drop(&mut self) {
        if self.id == 0 {
            return;
        }
        if let Some(inner) = self.inner.upgrade() {
            let mut state = inner
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            state.callbacks.retain(|(entry_id, _)| *entry_id != self.id);
        }
    }
}

/// Cooperative cancellation signal for interruptible, bounded native probes.
#[derive(Clone, Default)]
pub struct ProbeCancel {
    inner: Arc<ProbeCancelInner>,
}

impl ProbeCancel {
    pub fn new() -> Self {
        Self::default()
    }

    /// Creates a child signal cancelled whenever the parent is cancelled; child cancellation is independent.
    pub fn child(&self) -> Self {
        let child = Self::new();
        let mut state = self
            .inner
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if state.cancelled {
            drop(state);
            child.cancel();
            return child;
        }
        state.children.retain(|c| c.strong_count() > 0);
        state.children.push(Arc::downgrade(&child.inner));
        child
    }

    pub fn cancel(&self) {
        self.inner.cancelled.store(true, Ordering::Release);
        let (waiters, callbacks, children) = {
            let mut state = self
                .inner
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            if state.cancelled {
                return;
            }
            state.cancelled = true;
            let waiters: Vec<Arc<Condvar>> = state
                .waiters
                .drain(..)
                .filter_map(|w| Weak::upgrade(&w))
                .collect();
            let callbacks: Vec<Box<dyn FnOnce() + Send>> =
                state.callbacks.drain(..).map(|(_, cb)| cb).collect();
            let children: Vec<Self> = state
                .children
                .drain(..)
                .filter_map(|c| Weak::upgrade(&c).map(|inner| Self { inner }))
                .collect();
            (waiters, callbacks, children)
        };
        for cv in waiters {
            cv.notify_all();
        }
        for cb in callbacks {
            cb();
        }
        for child in children {
            child.cancel();
        }
    }

    pub fn is_cancelled(&self) -> bool {
        self.inner.cancelled.load(Ordering::Acquire)
    }

    pub fn register_waiter(&self, cv: &Arc<Condvar>) {
        if self.is_cancelled() {
            cv.notify_all();
            return;
        }
        let mut state = self
            .inner
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        state.waiters.retain(|w| w.strong_count() > 0);
        if state.cancelled {
            drop(state);
            cv.notify_all();
        } else {
            state.waiters.push(Arc::downgrade(cv));
        }
    }

    /// Registers a one-shot callback invoked promptly when cancelled; unregisters when dropped.
    pub fn on_cancel(&self, f: impl FnOnce() + Send + 'static) -> CancelRegistration {
        let mut state = self
            .inner
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if state.cancelled {
            drop(state);
            f();
            return CancelRegistration {
                inner: Weak::new(),
                id: 0,
            };
        }
        let id = state.next_id;
        state.next_id = state.next_id.wrapping_add(1).max(1);
        state.callbacks.push((id, Box::new(f)));
        CancelRegistration {
            inner: Arc::downgrade(&self.inner),
            id,
        }
    }
}

/// Execution budget and cooperative cancellation token passed into native probe operations.
#[derive(Clone, Default)]
pub struct ProbeDeadline {
    pub deadline: Option<Instant>,
    pub cancel: Option<ProbeCancel>,
}

impl ProbeDeadline {
    pub const fn unlimited() -> Self {
        Self {
            deadline: None,
            cancel: None,
        }
    }

    pub const fn new(deadline: Option<Instant>, cancel: Option<ProbeCancel>) -> Self {
        Self { deadline, cancel }
    }

    /// Derives a child `ProbeDeadline` sharing `deadline` whose cancellation cascades from parent
    /// without cancelling the parent when the child is cancelled.
    pub fn child(&self) -> Self {
        Self {
            deadline: self.deadline,
            cancel: Some(
                self.cancel
                    .as_ref()
                    .map_or_else(ProbeCancel::new, ProbeCancel::child),
            ),
        }
    }

    pub fn is_cancelled(&self) -> bool {
        self.cancel.as_ref().is_some_and(ProbeCancel::is_cancelled)
    }

    pub fn is_expired(&self) -> bool {
        self.deadline.is_some_and(|dl| Instant::now() >= dl)
    }

    pub fn remaining(&self) -> Option<Duration> {
        self.deadline
            .map(|dl| dl.saturating_duration_since(Instant::now()))
    }

    pub fn effective_timeout(&self, max_wait: Duration) -> Result<Duration, PlatformError> {
        self.check()?;
        match self.remaining() {
            Some(rem) if rem.is_zero() => Err(PlatformError::new(
                "DEADLINE_EXCEEDED",
                "原生探测超出请求或监控时限。",
            )
            .with_retry("afterQuery")),
            Some(rem) => Ok(rem.min(max_wait)),
            None => Ok(max_wait),
        }
    }

    pub fn on_cancel(&self, f: impl FnOnce() + Send + 'static) -> Option<CancelRegistration> {
        self.cancel.as_ref().map(|c| c.on_cancel(f))
    }

    pub fn check(&self) -> Result<(), PlatformError> {
        if self.is_cancelled() {
            return Err(
                PlatformError::session_unavailable("原生探测因会话或服务停止已取消。")
                    .with_retry("afterQuery"),
            );
        }
        if self.is_expired() {
            return Err(
                PlatformError::new("DEADLINE_EXCEEDED", "原生探测超出请求或监控时限。")
                    .with_retry("afterQuery"),
            );
        }
        Ok(())
    }

    /// Waits on `cv` until notified, cancelled, or expired.
    pub fn wait_condvar<'a, T>(
        &self,
        cv: &Arc<Condvar>,
        guard: MutexGuard<'a, T>,
    ) -> Result<MutexGuard<'a, T>, (MutexGuard<'a, T>, PlatformError)> {
        if let Some(ref cancel) = self.cancel {
            cancel.register_waiter(cv);
        }
        if let Err(err) = self.check() {
            return Err((guard, err));
        }
        let max_slice = Duration::from_millis(10);
        let wait_slice = match (self.remaining(), self.cancel.is_some()) {
            (Some(rem), true) => Some(rem.min(max_slice)),
            (Some(rem), false) => Some(rem),
            (None, true) => Some(max_slice),
            (None, false) => None,
        };
        let next_guard = match wait_slice {
            Some(rem) => {
                let (g, _) = cv
                    .wait_timeout(guard, rem)
                    .unwrap_or_else(std::sync::PoisonError::into_inner);
                g
            }
            None => cv
                .wait(guard)
                .unwrap_or_else(std::sync::PoisonError::into_inner),
        };
        if let Err(err) = self.check() {
            return Err((next_guard, err));
        }
        Ok(next_guard)
    }

    /// Waits on `cv` while `cond` stays true, aborting cleanly on cancellation or deadline expiry.
    pub fn wait_while<'a, T>(
        &self,
        cv: &Arc<Condvar>,
        mut guard: MutexGuard<'a, T>,
        mut cond: impl FnMut(&mut T) -> bool,
    ) -> Result<MutexGuard<'a, T>, (MutexGuard<'a, T>, PlatformError)> {
        if let Some(ref cancel) = self.cancel {
            cancel.register_waiter(cv);
        }
        let max_slice = Duration::from_millis(10);
        while cond(&mut *guard) {
            if let Err(err) = self.check() {
                return Err((guard, err));
            }
            let wait_slice = match (self.remaining(), self.cancel.is_some()) {
                (Some(rem), _) if rem.is_zero() => {
                    return Err((
                        guard,
                        PlatformError::new("DEADLINE_EXCEEDED", "原生探测超出请求或监控时限。")
                            .with_retry("afterQuery"),
                    ));
                }
                (Some(rem), true) => Some(rem.min(max_slice)),
                (Some(rem), false) => Some(rem),
                (None, true) => Some(max_slice),
                (None, false) => None,
            };
            guard = match wait_slice {
                Some(rem) => {
                    let (g, _) = cv
                        .wait_timeout(guard, rem)
                        .unwrap_or_else(std::sync::PoisonError::into_inner);
                    g
                }
                None => cv
                    .wait(guard)
                    .unwrap_or_else(std::sync::PoisonError::into_inner),
            };
        }
        if let Err(err) = self.check() {
            return Err((guard, err));
        }
        Ok(guard)
    }

    /// Sleeps up to `duration` while aborting promptly on cancellation or `self.deadline`.
    pub fn sleep(&self, duration: Duration) -> Result<(), PlatformError> {
        self.check()?;
        let wait_state = Arc::new((Mutex::new(false), Condvar::new()));
        let cb_state = Arc::clone(&wait_state);
        let _cancel_reg = self.on_cancel(move || {
            let (lock, cv) = &*cb_state;
            let mut cancelled = lock
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            *cancelled = true;
            cv.notify_all();
        });
        let target = Instant::now() + duration;
        let (lock, cv) = &*wait_state;
        let mut cancelled = lock
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        loop {
            self.check()?;
            if *cancelled {
                return Err(
                    PlatformError::session_unavailable("原生探测因会话或服务停止已取消。")
                        .with_retry("afterQuery"),
                );
            }
            let now = Instant::now();
            if now >= target {
                return Ok(());
            }
            let wait_for = match self.deadline {
                Some(dl) => {
                    if now >= dl {
                        self.check()?;
                    }
                    target.min(dl).saturating_duration_since(now)
                }
                None => target.saturating_duration_since(now),
            };
            let (next_cancelled, _) = cv
                .wait_timeout(cancelled, wait_for)
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            cancelled = next_cancelled;
        }
    }
}

/// Port 4: Opaque target binding & foreground/validity verification.
///
/// Normative interruptible probe contract: `*_with_deadline` methods must bound blocking
/// waits and abort promptly when `probe` is cancelled or expires, rather than leaving
/// underlying OS/IPC waits running past `probe`.
pub trait TargetBinding: Send + Sync {
    fn bind_selection(&self, selection_grant: &str) -> Result<TargetDescriptor, PlatformError>;
    fn verify_target(&self, token: &TargetToken) -> Result<TargetStatus, PlatformError>;
    fn focus_target(&self, token: &TargetToken) -> Result<(), PlatformError>;
    fn target_version(&self, _token: &TargetToken) -> Result<Option<String>, PlatformError> {
        Ok(None)
    }

    fn bind_selection_with_deadline(
        &self,
        selection_grant: &str,
        probe: &ProbeDeadline,
    ) -> Result<TargetDescriptor, PlatformError> {
        probe.check()?;
        let desc = self.bind_selection(selection_grant)?;
        probe.check()?;
        Ok(desc)
    }

    /// Keep the picker's original scope alongside its opaque descriptor.
    /// Never derive display identity from a token or display name.
    fn bind_selection_with_display(
        &self,
        selection_grant: &str,
        probe: &ProbeDeadline,
    ) -> Result<(TargetDescriptor, Option<DisplaySelection>), PlatformError> {
        self.bind_selection_with_deadline(selection_grant, probe)
            .map(|descriptor| (descriptor, None))
    }

    /// A display selection alone does not authorize input.
    fn permits_display_click(&self, _token: &TargetToken) -> bool {
        false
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

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct CaptureRoi {
    pub x: i64,
    pub y: i64,
    pub width: i64,
    pub height: i64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CapturedFrame {
    pub media_type: String,
    pub bytes: Vec<u8>,
    pub origin: PhysicalPoint,
    pub width: u32,
    pub height: u32,
    pub target_version: String,
    pub topology_version: u64,
}

/// Port 5: Screen/window capture source.
pub trait CaptureSource: Send + Sync {
    fn capture_frame(
        &self,
        token: &TargetToken,
        roi: Option<CaptureRoi>,
    ) -> Result<CapturedFrame, PlatformError>;
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RecordingConfig {
    pub target_token: TargetToken,
    pub coordinate_mode: CoordinateMode,
    pub include_pointer_motion: bool,
    pub expected_topology_version: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct RecordingHandle(pub String);

#[derive(Debug, Clone, PartialEq)]
pub struct RecordedBatch {
    pub events: Vec<TrajectoryEvent>,
    pub interrupted_reason: Option<&'static str>,
}

/// Port 6: Native passive input recorder.
pub trait InputRecorder: Send + Sync {
    fn start_recording(&self, config: &RecordingConfig) -> Result<RecordingHandle, PlatformError>;
    fn drain_events(&self, handle: &RecordingHandle) -> Result<RecordedBatch, PlatformError>;
    fn stop_recording(&self, handle: &RecordingHandle) -> Result<RecordedBatch, PlatformError>;
}

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "camelCase")]
pub enum HeldInput {
    Key { key: String },
    Button { button: PointerButton },
}

impl HeldInput {
    pub fn sort_key(&self) -> (&'static str, &str) {
        match self {
            Self::Button { button } => ("button", button.as_str()),
            Self::Key { key } => ("key", key.as_str()),
        }
    }

    pub fn validate(&self) -> Result<(), PlatformError> {
        match self {
            Self::Button { .. } => Ok(()),
            Self::Key { key } => {
                let chars = key.chars().count();
                if !(1..=32).contains(&chars) || key.bytes().any(|b| b == 0) {
                    return Err(PlatformError::invalid_argument("按键名称长度应为 1～32。"));
                }
                Ok(())
            }
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum NativeInputAction {
    PointerMovePhysical(PhysicalPoint),
    PointerMoveDisplay(DisplayPoint),
    PointerDelta { dx: f64, dy: f64 },
    PointerButtonDown(PointerButton),
    PointerButtonUp(PointerButton),
    PointerScroll { dx: f64, dy: f64 },
    KeyDown(String),
    KeyUp(String),
    UnicodeText(String),
}

/// Native submission outcome: distinguishes confirmed dispatch, clear refusal, and ambiguous state.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SubmissionOutcome {
    Submitted,
    Rejected,
    Uncertain,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum CleanupOutcome {
    Pending,
    Succeeded,
    Failed,
    NotRequired,
}

/// Port 7: Native single-event input emitter & held-input release boundary.
pub trait InputEmitter: Send + Sync {
    /// Opt in only when the emitter can submit isolated window recordings as stored.
    fn supports_window_trajectory(&self) -> bool {
        false
    }

    fn submit_event(
        &self,
        token: &TargetToken,
        action: &NativeInputAction,
    ) -> Result<SubmissionOutcome, PlatformError>;

    fn release_held(&self, held: &[HeldInput]) -> Result<CleanupOutcome, PlatformError>;

    /// Verifies actual keyboard and button state on the current desktop after local takeover.
    /// Success also confirms that no previously started native release can still change it.
    fn verify_takeover_input_state(&self, probe: &ProbeDeadline) -> Result<(), PlatformError> {
        probe.check()?;
        Err(PlatformError::capability_not_implemented(
            "原生人工接管输入状态核验尚未实现。",
        ))
    }
}

/// Port 8: Shared monotonic microsecond clock for lease heartbeats, deadlines, and playback.
pub trait InputClock: Send + Sync {
    fn now_us(&self) -> u64;
}

/// Default process-local monotonic clock anchored at creation time.
pub struct MonotonicClock {
    origin: Instant,
}

impl MonotonicClock {
    pub fn new() -> Self {
        Self {
            origin: Instant::now(),
        }
    }
}

impl Default for MonotonicClock {
    fn default() -> Self {
        Self::new()
    }
}

impl InputClock for MonotonicClock {
    fn now_us(&self) -> u64 {
        let elapsed = self.origin.elapsed().as_micros();
        u64::try_from(elapsed).unwrap_or(u64::MAX)
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct EmergencyHotkey {
    pub chord: String,
}

impl EmergencyHotkey {
    pub fn default_for(os: PlatformOs) -> Self {
        match os {
            PlatformOs::Macos => Self {
                chord: "Ctrl+Alt+F12".to_owned(),
            },
            PlatformOs::Windows | PlatformOs::Linux => Self {
                chord: "Ctrl+Alt+Pause".to_owned(),
            },
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum EmergencyState {
    Armed,
    Locked,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EmergencyHotkeyEvent {
    Pressed,
    ReadinessLost,
}

/// Owns the native registration and event loop until dropped.
pub trait EmergencyHotkeyListener {
    /// Run a caller-thread event loop on platforms that require one.
    fn run_until(&mut self, _finished: &dyn Fn() -> bool) {}
}

/// Socket and screen bound to the live X11 shortcut registration.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct X11WindowContext {
    pub display_number: u16,
    pub screen: u8,
    pub display_device: String,
    pub display_inode: String,
    pub display_ctime_ns: String,
    pub revision: String,
}

/// The Wayland socket and live KWin server authenticated by the Agent's Portal listener.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct KdeWindowContext {
    pub display_device: String,
    pub display_inode: String,
    pub compositor_pid: u32,
    pub revision: String,
}

/// A one-shot, nonblocking commit after the native origin has been probed.
pub type PreparedRearm<'a> = Box<dyn FnOnce() -> Result<u64, PlatformError> + 'a>;

/// Port 9: Independent emergency stop control & native global hotkey boundary.
pub trait EmergencyControl: Send + Sync {
    fn snapshot(&self) -> EmergencySnapshot;
    fn state(&self) -> EmergencyState {
        self.snapshot().state
    }
    fn generation(&self) -> u64 {
        self.snapshot().generation
    }
    fn hotkey_ready(&self) -> bool {
        self.snapshot().hotkey_ready
    }
    /// Whether the service selected this port for native shortcut registration.
    fn native_hotkey_selected(&self) -> bool {
        false
    }
    fn require_hotkey(&self) -> Result<(), PlatformError> {
        if self.hotkey_ready() {
            Ok(())
        } else {
            Err(PlatformError::new(
                "RESOURCE_DENIED",
                "原生急停快捷键未就绪。",
            ))
        }
    }
    fn x11_window_context(
        &self,
        _probe: &ProbeDeadline,
    ) -> Result<X11WindowContext, PlatformError> {
        Err(PlatformError::capability_not_implemented(
            "当前桌面未提供 X11 本地急停窗口确认。",
        ))
    }
    fn kde_window_context(
        &self,
        _probe: &ProbeDeadline,
    ) -> Result<KdeWindowContext, PlatformError> {
        Err(PlatformError::capability_not_implemented(
            "当前桌面未提供 KDE 本地急停窗口确认。",
        ))
    }
    /// Starts native registration. The port reports when registration is ready.
    /// `ReadinessLost` follows locking and invalidating local confirmations.
    fn listen_for_hotkey(
        &self,
        _hotkey: &EmergencyHotkey,
        _on_event: Box<dyn Fn(EmergencyHotkeyEvent) + Send>,
    ) -> Result<Box<dyn EmergencyHotkeyListener>, PlatformError> {
        Err(PlatformError::capability_not_implemented(
            "原生全局急停快捷键尚未实现。",
        ))
    }
    fn trigger_lock(&self) -> Result<u64, PlatformError>;
    fn confirm_locally(
        &self,
        expected_generation: u64,
        binding: EmergencyConfirmationBinding,
    ) -> Result<(String, u64), PlatformError>;
    fn check_confirmation(
        &self,
        expected_generation: u64,
        confirmation_grant: &str,
        binding: &EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<(), PlatformError>;
    /// Ports that need native I/O prepare ordinary rearm outside the lease lock.
    /// The returned operation rechecks the binding and generation under the lock.
    fn prepare_rearm<'a>(
        &'a self,
        _expected_generation: u64,
        _grant: &'a str,
        _binding: &'a EmergencyConfirmationBinding,
        _deadline: Instant,
    ) -> Result<Option<PreparedRearm<'a>>, PlatformError> {
        Ok(None)
    }
    fn rearm(
        &self,
        expected_generation: u64,
        confirmation_grant: &str,
        binding: &EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<u64, PlatformError>;
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CredentialErrorKind {
    Unavailable,
    Locked,
    NotFound,
    AccessDenied,
}

/// Port 10: Platform secret store boundary (never falls back to plaintext files).
pub trait CredentialStore: Send + Sync {
    fn read_secret(&self, service: &str, account: &str) -> Result<Vec<u8>, PlatformError>;
    fn write_secret(
        &self,
        service: &str,
        account: &str,
        secret: &[u8],
    ) -> Result<(), PlatformError>;
    fn delete_secret(&self, service: &str, account: &str) -> Result<(), PlatformError>;
}

/// Port 1: Root desktop session facade combining capability/topology inspection with all sub-ports.
///
/// Normative interruptible probe contract: `*_with_deadline` methods must bound blocking waits
/// and react promptly to `ProbeDeadline` / `ProbeCancel`.
pub trait DesktopSession: Send + Sync {
    fn os(&self) -> PlatformOs;
    fn arch(&self) -> PlatformArch;
    fn backend(&self) -> BackendKind;
    fn backend_version(&self) -> &str;
    fn capabilities(&self) -> CapabilitySnapshot;
    /// Returns a live-refreshed capability snapshot while honoring `probe` cancellation and
    /// deadline. Backends must detect session/endpoint/permission transitions (incrementing
    /// `generation` on observed changes or after `invalidate()`), may cache short-lived
    /// sub-probes only where safe, and must not block across external probes without checking
    /// `probe`.
    fn capabilities_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<CapabilitySnapshot, PlatformError> {
        probe.check()?;
        let snapshot = self.capabilities();
        probe.check()?;
        Ok(snapshot)
    }
    fn topology(&self) -> Result<DisplayTopology, PlatformError>;
    /// Nonblocking session counter for ordinary physical input only. Do not
    /// include injected events or use this signal for mandatory interruptions.
    /// Backends without an activity source keep the counter at zero.
    fn ordinary_input_generation(&self) -> u64 {
        0
    }
    fn pointer_position(&self) -> Result<PausePoint, PlatformError> {
        Err(PlatformError::capability_not_implemented(
            "当前平台适配器尚未实现原生指针位置查询。",
        ))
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
    fn clock(&self) -> &dyn InputClock;
    fn targets(&self) -> &dyn TargetBinding;
    fn capture(&self) -> &dyn CaptureSource;
    fn recorder(&self) -> &dyn InputRecorder;
    fn emitter(&self) -> &dyn InputEmitter;
    fn emergency(&self) -> &dyn EmergencyControl;
    fn credentials(&self) -> &dyn CredentialStore;
}

/// Shared unimplemented sub-port adapter used by M1 platform backends before M3 native drivers.
pub struct UnimplementedPorts {
    os: PlatformOs,
    clock: MonotonicClock,
    emergency: EmergencyLatch,
}

impl UnimplementedPorts {
    pub fn new(os: PlatformOs) -> Self {
        Self {
            os,
            clock: MonotonicClock::new(),
            emergency: EmergencyLatch::new(false),
        }
    }

    pub fn clock(&self) -> &dyn InputClock {
        &self.clock
    }

    pub fn default_hotkey(&self) -> EmergencyHotkey {
        EmergencyHotkey::default_for(self.os)
    }
}

impl TargetBinding for UnimplementedPorts {
    fn bind_selection(&self, _selection_grant: &str) -> Result<TargetDescriptor, PlatformError> {
        Err(PlatformError::capability_not_implemented(
            "原生目标绑定尚未实现。",
        ))
    }

    fn verify_target(&self, _token: &TargetToken) -> Result<TargetStatus, PlatformError> {
        Err(PlatformError::capability_not_implemented(
            "原生目标核验尚未实现。",
        ))
    }

    fn focus_target(&self, _token: &TargetToken) -> Result<(), PlatformError> {
        Err(PlatformError::capability_not_implemented(
            "原生目标激活尚未实现。",
        ))
    }

    fn bind_selection_with_deadline(
        &self,
        selection_grant: &str,
        probe: &ProbeDeadline,
    ) -> Result<TargetDescriptor, PlatformError> {
        probe.check()?;
        self.bind_selection(selection_grant)
    }

    fn verify_target_with_deadline(
        &self,
        token: &TargetToken,
        probe: &ProbeDeadline,
    ) -> Result<TargetStatus, PlatformError> {
        probe.check()?;
        self.verify_target(token)
    }

    fn target_version_with_deadline(
        &self,
        token: &TargetToken,
        probe: &ProbeDeadline,
    ) -> Result<Option<String>, PlatformError> {
        probe.check()?;
        self.target_version(token)
    }
}

impl CaptureSource for UnimplementedPorts {
    fn capture_frame(
        &self,
        _token: &TargetToken,
        _roi: Option<CaptureRoi>,
    ) -> Result<CapturedFrame, PlatformError> {
        Err(PlatformError::capability_not_implemented(
            "原生屏幕采集尚未实现。",
        ))
    }
}

impl InputRecorder for UnimplementedPorts {
    fn start_recording(&self, _config: &RecordingConfig) -> Result<RecordingHandle, PlatformError> {
        Err(PlatformError::capability_not_implemented(
            "原生输入录制尚未实现。",
        ))
    }

    fn drain_events(&self, _handle: &RecordingHandle) -> Result<RecordedBatch, PlatformError> {
        Err(PlatformError::capability_not_implemented(
            "原生输入录制尚未实现。",
        ))
    }

    fn stop_recording(&self, _handle: &RecordingHandle) -> Result<RecordedBatch, PlatformError> {
        Err(PlatformError::capability_not_implemented(
            "原生输入录制尚未实现。",
        ))
    }
}

impl InputEmitter for UnimplementedPorts {
    fn submit_event(
        &self,
        _token: &TargetToken,
        _action: &NativeInputAction,
    ) -> Result<SubmissionOutcome, PlatformError> {
        Err(PlatformError::capability_not_implemented(
            "原生输入发送尚未实现。",
        ))
    }

    fn release_held(&self, held: &[HeldInput]) -> Result<CleanupOutcome, PlatformError> {
        if held.is_empty() {
            Ok(CleanupOutcome::NotRequired)
        } else {
            Err(PlatformError::capability_not_implemented(
                "原生输入释放尚未实现。",
            ))
        }
    }
}

impl EmergencyControl for UnimplementedPorts {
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
        confirmation_grant: &str,
        binding: &EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<(), PlatformError> {
        self.emergency.check_confirmation(
            expected_generation,
            confirmation_grant,
            binding,
            deadline,
        )
    }

    fn rearm(
        &self,
        expected_generation: u64,
        confirmation_grant: &str,
        binding: &EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<u64, PlatformError> {
        self.emergency
            .rearm(expected_generation, confirmation_grant, binding, deadline)
    }
}

impl CredentialStore for UnimplementedPorts {
    fn read_secret(&self, _service: &str, _account: &str) -> Result<Vec<u8>, PlatformError> {
        Err(PlatformError::credential_unavailable(
            "系统凭据存储尚未接入。",
        ))
    }

    fn write_secret(
        &self,
        _service: &str,
        _account: &str,
        _secret: &[u8],
    ) -> Result<(), PlatformError> {
        Err(PlatformError::credential_unavailable(
            "系统凭据存储尚未接入。",
        ))
    }

    fn delete_secret(&self, _service: &str, _account: &str) -> Result<(), PlatformError> {
        Err(PlatformError::credential_unavailable(
            "系统凭据存储尚未接入。",
        ))
    }
}

/// Helper to keep `PhysicalRect` re-exported alongside capture ROI utilities.
pub fn roi_inside_bounds(roi: CaptureRoi, bounds: PhysicalRect) -> bool {
    roi.width >= 1
        && roi.height >= 1
        && bounds.width >= 1
        && bounds.height >= 1
        && i128::from(roi.x) >= i128::from(bounds.x)
        && i128::from(roi.y) >= i128::from(bounds.y)
        && i128::from(roi.x) + i128::from(roi.width)
            <= i128::from(bounds.x) + i128::from(bounds.width)
        && i128::from(roi.y) + i128::from(roi.height)
            <= i128::from(bounds.y) + i128::from(bounds.height)
}
