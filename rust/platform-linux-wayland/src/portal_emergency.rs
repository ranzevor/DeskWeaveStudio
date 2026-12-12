use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, mpsc};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use async_io::Timer;
use deskweave_platform_api::{
    EmergencyConfirmationBinding, EmergencyControl, EmergencyHotkey, EmergencyHotkeyEvent,
    EmergencyHotkeyListener, EmergencyLatch, EmergencySnapshot, FeatureReason, FeatureState,
    FeatureStatus, KdeWindowContext, NextAction, PlatformError, PlatformOs, ProbeDeadline,
};
use futures_lite::future;

use crate::{
    LinuxFactsProbeFn, LinuxSessionFacts, SelectedLinuxBackend, SocketEndpointId,
    select_linux_session,
};

mod bus;
mod kwin;
mod login;
mod takeover;

/// The process-wide SIGUSR1 handler only claims a retry while a binding refusal is pending.
pub(super) struct RetryGate(std::sync::atomic::AtomicU8);
pub(super) static LOCAL_RETRY: RetryGate = RetryGate::new();

impl RetryGate {
    const IDLE: u8 = 0;
    const WAITING: u8 = 1;
    const REQUESTED: u8 = 2;

    const fn new() -> Self {
        Self(std::sync::atomic::AtomicU8::new(Self::IDLE))
    }

    fn disable(&self) {
        self.0.store(Self::IDLE, Ordering::Release);
    }
    fn enable(&self) {
        let _ = self.0.compare_exchange(
            Self::IDLE,
            Self::WAITING,
            Ordering::AcqRel,
            Ordering::Acquire,
        );
    }
    pub(super) fn signal(&self) {
        let _ = self.0.compare_exchange(
            Self::WAITING,
            Self::REQUESTED,
            Ordering::AcqRel,
            Ordering::Acquire,
        );
    }
    fn take(&self) -> bool {
        self.0
            .compare_exchange(
                Self::REQUESTED,
                Self::IDLE,
                Ordering::AcqRel,
                Ordering::Acquire,
            )
            .is_ok()
    }
}

const SESSION_INTERVAL: Duration = Duration::from_millis(200);
pub(super) const PROBE_BUDGET: Duration = Duration::from_millis(150);
const READY_TTL: Duration = Duration::from_secs(2);

#[derive(Clone, Debug, PartialEq, Eq)]
struct Target {
    display: SocketEndpointId,
    bus: SocketEndpointId,
    bus_path: PathBuf,
    bus_guid: Option<String>,
    display_path: PathBuf,
    login_id: Option<String>,
}

impl Target {
    fn from_facts(facts: &LinuxSessionFacts) -> Option<Self> {
        if select_linux_session(facts)
            != (SelectedLinuxBackend::WaylandPortal {
                active: true,
                portal_available: true,
            })
        {
            return None;
        }
        Some(Self {
            display: facts.wayland_endpoint?,
            bus: facts.portal_endpoint?,
            bus_path: facts.portal_bus_path.clone()?,
            bus_guid: facts.portal_bus_guid.clone(),
            display_path: facts.wayland_socket_path.clone()?,
            login_id: facts.logind_session_id.clone(),
        })
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
enum Availability {
    #[default]
    Idle,
    Pending,
    Cancelled,
    Denied,
    Unbound,
    Unsupported,
    Failed,
    SessionUnavailable,
    Ready,
}

impl Availability {
    fn feature(self) -> FeatureStatus {
        match self {
            Self::Idle => FeatureStatus::unimplemented(),
            Self::Pending | Self::Cancelled => FeatureStatus::permission_required(
                FeatureReason::PermissionMissing,
                NextAction::GrantPermission,
            ),
            Self::Denied | Self::Unbound => FeatureStatus::denied(NextAction::GrantPermission),
            Self::Unsupported => FeatureStatus::unsupported(
                FeatureReason::ProtocolMissing,
                NextAction::UpdateComponent,
            ),
            Self::Failed => FeatureStatus {
                state: FeatureState::Denied,
                reason: FeatureReason::BackendUnavailable,
                next_action: NextAction::UpdateComponent,
            },
            Self::SessionUnavailable => FeatureStatus::session_unavailable(),
            Self::Ready => FeatureStatus::available(),
        }
    }

    fn require_ready(self) -> Result<(), PlatformError> {
        let message = match self {
            Self::Ready => return Ok(()),
            Self::Idle => "原生急停快捷键未就绪。",
            Self::Pending => "正在等待 Wayland Portal 确认全局急停快捷键。",
            Self::Cancelled => "已取消 Wayland Portal 急停快捷键授权。",
            Self::Denied => "Wayland Portal 拒绝了急停快捷键授权。",
            Self::Unbound => "Wayland Portal 未绑定可用的急停快捷键。",
            Self::Unsupported => "当前 Wayland Portal 不提供全局快捷键接口。",
            Self::Failed => "Wayland Portal 未能完成急停快捷键登记。",
            Self::SessionUnavailable => {
                return Err(PlatformError::session_unavailable(
                    "Wayland 急停会话或 Portal 连接不可用。",
                ));
            }
        };
        Err(PlatformError::new("RESOURCE_DENIED", message))
    }
}

#[derive(Default)]
struct State {
    target: Option<Target>,
    target_generation: u64,
    next_probe: u64,
    committed_probe: u64,
    availability: Availability,
    kwin: Option<takeover::KWinPeer>,
    revision: u64,
    ready_until: Option<Instant>,
    selected: bool,
    listening: bool,
    lost: bool,
}

impl State {
    fn kde_context(&self) -> Result<KdeWindowContext, PlatformError> {
        self.availability.require_ready()?;
        let target = self
            .target
            .as_ref()
            .ok_or_else(|| PlatformError::session_unavailable("Wayland 急停会话已变化。"))?;
        let peer = self.kwin.ok_or_else(|| {
            PlatformError::capability_not_implemented(
                "当前 Wayland 会话未提供经核验的 KWin 合成器。",
            )
        })?;
        Ok(KdeWindowContext {
            display_device: target.display.dev.to_string(),
            display_inode: target.display.ino.to_string(),
            compositor_pid: peer.server,
            revision: self.revision.to_string(),
        })
    }

    fn check_kde_origin(
        &self,
        binding: &EmergencyConfirmationBinding,
    ) -> Result<(), PlatformError> {
        let Some(origin) = binding.origin.window_id.strip_prefix("kde:") else {
            return Ok(());
        };
        let context = self.kde_context()?;
        let prefix = format!(
            "{}:{}:{}:{}:",
            context.display_device, context.display_inode, context.compositor_pid, context.revision
        );
        if origin
            .strip_prefix(&prefix)
            .is_some_and(canonical_window_uuid)
        {
            return Ok(());
        }
        Err(PlatformError::session_unavailable(
            "KDE 窗口所属的合成器或急停监听已变化。",
        ))
    }
}

fn canonical_window_uuid(value: &str) -> bool {
    value.len() == 36
        && value != "00000000-0000-0000-0000-000000000000"
        && value.bytes().enumerate().all(|(i, c)| match i {
            8 | 13 | 18 | 23 => c == b'-',
            _ => c.is_ascii_digit() || (b'a'..=b'f').contains(&c),
        })
}

struct Shared {
    latch: EmergencyLatch,
    state: Mutex<State>,
}

impl Shared {
    fn current(&self) -> MutexGuard<'_, State> {
        let mut state = self.state.lock().unwrap();
        if state
            .ready_until
            .is_some_and(|until| Instant::now() >= until)
        {
            self.update(&mut state, Availability::SessionUnavailable);
        }
        state
    }

    fn update(&self, state: &mut State, availability: Availability) {
        state.ready_until =
            (availability == Availability::Ready).then(|| Instant::now() + READY_TTL);
        if state.availability != availability {
            state.lost |= state.availability == Availability::Ready;
            self.latch
                .set_hotkey_ready(availability == Availability::Ready);
            state.availability = availability;
            state.revision = state.revision.saturating_add(1);
        }
    }

    fn begin_probe(&self) -> u64 {
        let mut state = self.current();
        state.next_probe += 1;
        state.next_probe
    }

    fn observe(&self, sequence: u64, target: Option<Target>) -> MutexGuard<'_, State> {
        let mut state = self.current();
        if sequence > state.committed_probe {
            state.committed_probe = sequence;
            if state.target != target {
                state.target = target;
                state.kwin = None;
                state.target_generation += 1;
                if state.selected {
                    self.update(&mut state, Availability::SessionUnavailable);
                }
            }
        }
        state
    }
}

pub(super) struct PortalEmergency {
    shared: Arc<Shared>,
    probe: LinuxFactsProbeFn,
}

impl PortalEmergency {
    pub(super) fn new(probe: LinuxFactsProbeFn) -> Self {
        Self {
            shared: Arc::new(Shared {
                latch: EmergencyLatch::new(false),
                state: Mutex::new(State::default()),
            }),
            probe,
        }
    }

    pub(super) fn verify_takeover_input_state(
        &self,
        facts: &LinuxSessionFacts,
        probe: &ProbeDeadline,
    ) -> Result<(), PlatformError> {
        let changed = || PlatformError::session_unavailable("Wayland 急停会话或桌面端点已变化。");
        let target = Target::from_facts(facts).ok_or_else(changed)?;
        let binding = || {
            let state = self.shared.current();
            if state.target.as_ref() != Some(&target) {
                return Err(changed());
            }
            state.availability.require_ready()?;
            Ok((state.target_generation, state.revision, state.kwin))
        };
        let before = binding()?;
        let Some(peer) = before.2 else {
            return Err(PlatformError::capability_not_implemented(
                "当前 Wayland Portal 无法核验全桌面键鼠状态和在途释放。",
            ));
        };
        let observation = takeover::any_modifier_pressed(&target.display_path, peer, probe);
        let after = (self.probe)(probe)?;
        probe.check()?;
        if Target::from_facts(&after).as_ref() != Some(&target) || binding()? != before {
            return Err(changed());
        }
        if observation? {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "KWin 报告键盘修饰键仍按下。",
            ));
        }
        Err(PlatformError::capability_not_implemented(
            "KWin 修饰键读数无法证明键盘和鼠标在同一时刻全部松开，也无法确认在途释放已结束。",
        ))
    }

    pub(super) fn begin_session_probe(&self) -> u64 {
        self.shared.begin_probe()
    }

    pub(super) fn observe(&self, sequence: u64, facts: &LinuxSessionFacts) -> (FeatureStatus, u64) {
        let target = Target::from_facts(facts);
        let state = self.shared.observe(sequence, target.clone());
        let status = if state.availability == Availability::Ready && state.target != target {
            FeatureStatus::session_unavailable()
        } else {
            state.availability.feature()
        };
        (status, state.revision)
    }
}

impl EmergencyControl for PortalEmergency {
    fn snapshot(&self) -> EmergencySnapshot {
        let _state = self.shared.current();
        self.shared.latch.snapshot()
    }

    fn kde_window_context(&self, probe: &ProbeDeadline) -> Result<KdeWindowContext, PlatformError> {
        probe.check()?;
        let sequence = self.begin_session_probe();
        let facts = (self.probe)(probe)?;
        probe.check()?;
        let target = Target::from_facts(&facts);
        let state = self.shared.observe(sequence, target.clone());
        if target.is_none() || state.target != target {
            return Err(PlatformError::session_unavailable(
                "Wayland 急停会话或桌面端点已变化。",
            ));
        }
        state.kde_context()
    }

    fn native_hotkey_selected(&self) -> bool {
        self.shared.current().selected
    }

    fn require_hotkey(&self) -> Result<(), PlatformError> {
        self.shared.current().availability.require_ready()
    }

    fn trigger_lock(&self) -> Result<u64, PlatformError> {
        Ok(self.shared.latch.trigger_lock())
    }

    fn confirm_locally(
        &self,
        expected_generation: u64,
        binding: EmergencyConfirmationBinding,
    ) -> Result<(String, u64), PlatformError> {
        let state = self.shared.current();
        state.check_kde_origin(&binding)?;
        self.shared
            .latch
            .confirm_locally(expected_generation, binding)
    }

    fn check_confirmation(
        &self,
        expected_generation: u64,
        grant: &str,
        binding: &EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<(), PlatformError> {
        let state = self.shared.current();
        state.check_kde_origin(binding)?;
        self.shared
            .latch
            .check_confirmation(expected_generation, grant, binding, deadline)
    }

    fn rearm(
        &self,
        expected_generation: u64,
        grant: &str,
        binding: &EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<u64, PlatformError> {
        let state = self.shared.current();
        state.check_kde_origin(binding)?;
        self.shared
            .latch
            .rearm(expected_generation, grant, binding, deadline)
    }

    fn listen_for_hotkey(
        &self,
        hotkey: &EmergencyHotkey,
        on_event: Box<dyn Fn(EmergencyHotkeyEvent) + Send>,
    ) -> Result<Box<dyn EmergencyHotkeyListener>, PlatformError> {
        if *hotkey != EmergencyHotkey::default_for(PlatformOs::Linux) {
            return Err(PlatformError::invalid_argument(
                "当前 Wayland 急停入口使用桌面默认组合，可在系统授权界面更改绑定。",
            ));
        }
        {
            let mut state = self.shared.current();
            if state.listening {
                return Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "Wayland Portal 快捷键已在监听。",
                ));
            }
            state.selected = true;
            state.listening = true;
            self.shared
                .update(&mut state, Availability::SessionUnavailable);
        }
        let stop = Arc::new(AtomicBool::new(false));
        let (finished, completion) = mpsc::channel();
        let worker = Worker {
            login_id: std::sync::OnceLock::new(),
            shared: self.shared.clone(),
            probe: self.probe.clone(),
            stop: stop.clone(),
            on_event,
        };
        let thread = thread::Builder::new()
            .name("deskweave-portal-emergency".into())
            .spawn(move || {
                worker.run();
                let _ = finished.send(());
            })
            .map_err(|_| {
                let mut state = self.shared.current();
                state.listening = false;
                self.shared.update(&mut state, Availability::Failed);
                PlatformError::new("RESOURCE_DENIED", "无法启动 Wayland 急停监听线程。")
            })?;
        Ok(Box::new(Listener {
            stop,
            shared: self.shared.clone(),
            thread: Some(thread),
            completion,
        }))
    }
}

struct Listener {
    stop: Arc<AtomicBool>,
    shared: Arc<Shared>,
    thread: Option<JoinHandle<()>>,
    completion: mpsc::Receiver<()>,
}

impl EmergencyHotkeyListener for Listener {}

impl Drop for Listener {
    fn drop(&mut self) {
        LOCAL_RETRY.disable();
        self.stop.store(true, Ordering::Release);
        self.shared
            .update(&mut self.shared.current(), Availability::SessionUnavailable);
        if let Some(thread) = self.thread.take() {
            thread.thread().unpark();
            if self.completion.recv_timeout(Duration::from_secs(1)).is_ok() {
                let _ = thread.join();
            }
        }
    }
}

struct Worker {
    login_id: std::sync::OnceLock<String>,
    shared: Arc<Shared>,
    probe: LinuxFactsProbeFn,
    stop: Arc<AtomicBool>,
    on_event: Box<dyn Fn(EmergencyHotkeyEvent) + Send>,
}

impl Worker {
    fn run(&self) {
        let mut last_attempt = None;
        while !self.stop.load(Ordering::Acquire) {
            let (target, generation) = self.observe_target();
            let reconnect = target.is_some();
            if let Some(target) = target {
                // Stop/session checks continue while the bus authenticates or a user answers the dialog.
                let outcome = async_io::block_on(future::or(
                    self.watch_target(generation),
                    bus::listen(self, generation, target, &mut last_attempt),
                ));
                if let Err(reason) = outcome {
                    let _ = self.publish(generation, reason);
                }
            }
            self.notify_lost();
            thread::park_timeout(if reconnect {
                Duration::from_secs(1)
            } else {
                SESSION_INTERVAL
            });
        }
        let mut state = self.shared.current();
        self.shared
            .update(&mut state, Availability::SessionUnavailable);
        state.listening = false;
    }

    fn observe_target(&self) -> (Option<Target>, u64) {
        let sequence = self.shared.begin_probe();
        let deadline = ProbeDeadline::new(Some(Instant::now() + PROBE_BUDGET), None);
        let target = (self.probe)(&deadline)
            .ok()
            .filter(|_| deadline.check().is_ok())
            .as_ref()
            .and_then(Target::from_facts);
        let state = self.shared.observe(sequence, target);
        (state.target.clone(), state.target_generation)
    }

    async fn watch_target(&self, generation: u64) -> Result<(), Availability> {
        loop {
            Timer::after(SESSION_INTERVAL).await;
            if self.stop.load(Ordering::Acquire) || self.observe_target().1 != generation {
                return Err(Availability::SessionUnavailable);
            }
            self.notify_lost();
        }
    }

    fn publish(&self, generation: u64, availability: Availability) -> Result<(), Availability> {
        {
            let mut state = self.shared.current();
            if self.stop.load(Ordering::Acquire) || state.target_generation != generation {
                return Err(Availability::SessionUnavailable);
            }
            self.shared.update(&mut state, availability);
        }
        self.notify_lost();
        Ok(())
    }

    fn press(&self, generation: u64) {
        let ready = {
            let state = self.shared.current();
            state.target_generation == generation && state.availability == Availability::Ready
        };
        if ready && !self.stop.load(Ordering::Acquire) {
            (self.on_event)(EmergencyHotkeyEvent::Pressed);
        }
    }

    fn notify_lost(&self) {
        let lost = std::mem::take(&mut self.shared.current().lost);
        if lost && !self.stop.load(Ordering::Acquire) {
            (self.on_event)(EmergencyHotkeyEvent::ReadinessLost);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use deskweave_platform_api::EmergencyState;
    use std::sync::atomic::AtomicUsize;

    fn facts(active: bool) -> LinuxSessionFacts {
        let endpoint = SocketEndpointId {
            dev: 1,
            ino: 2,
            ctime: 3,
            ctime_nsec: 4,
        };
        LinuxSessionFacts {
            logind_session_type: Some("wayland".into()),
            logind_session_id: Some("original".into()),
            logind_session_active: Some(active),
            wayland_endpoint: Some(endpoint),
            portal_endpoint: Some(SocketEndpointId { ino: 5, ..endpoint }),
            portal_bus_path: Some(PathBuf::from("/test/bus")),
            wayland_socket_path: Some(PathBuf::from("/test/display")),
            ..Default::default()
        }
    }

    #[test]
    fn kde_window_confirmation_expires_with_the_observed_compositor_or_hotkey_revision() {
        use deskweave_platform_api::{EmergencyConfirmationOrigin, EmergencyConfirmationScope};
        let port = PortalEmergency::new(Arc::new(|_| Ok(facts(true))));
        port.observe(port.begin_session_probe(), &facts(true));
        {
            let mut state = port.shared.current();
            state.selected = true;
            port.shared.update(&mut state, Availability::Ready);
        }
        let context = || port.kde_window_context(&ProbeDeadline::unlimited());
        assert_eq!(context().unwrap_err().code, "CAPABILITY_NOT_IMPLEMENTED");
        port.shared.current().kwin = Some(takeover::KWinPeer {
            listener: 17,
            server: 18,
        });
        let original = context().unwrap();
        assert_eq!(
            (
                &original.display_device[..],
                &original.display_inode[..],
                original.compositor_pid
            ),
            ("1", "2", 18)
        );
        let binding = EmergencyConfirmationBinding {
            origin: EmergencyConfirmationOrigin {
                agent_epoch: "epoch".into(),
                session_id: "session".into(),
                workspace_id: "workspace".into(),
                client_id: "client".into(),
                window_id: format!(
                    "kde:1:2:18:{}:d596a927-2603-4d82-bb53-aaa8cc8ceb55",
                    original.revision
                ),
            },
            scope: EmergencyConfirmationScope::Rearm,
        };
        let generation = port.trigger_lock().unwrap();
        let (grant, _) = port.confirm_locally(generation, binding.clone()).unwrap();
        let mut malformed = binding.clone();
        malformed.origin.window_id.push('x');
        assert!(port.confirm_locally(generation, malformed).is_err());
        let deadline = Instant::now() + Duration::from_secs(1);
        port.check_confirmation(generation, &grant, &binding, deadline)
            .unwrap();
        port.shared.current().kwin = Some(takeover::KWinPeer {
            listener: 17,
            server: 19,
        });
        assert_eq!(
            port.rearm(generation, &grant, &binding, deadline)
                .unwrap_err()
                .code,
            "SESSION_UNAVAILABLE"
        );
        {
            let mut state = port.shared.current();
            state.kwin = Some(takeover::KWinPeer {
                listener: 17,
                server: 18,
            });
            port.shared
                .update(&mut state, Availability::SessionUnavailable);
            port.shared.update(&mut state, Availability::Ready);
        }
        assert_ne!(context().unwrap().revision, original.revision);
        assert!(
            port.confirm_locally(port.snapshot().generation, binding)
                .is_err()
        );
        assert_eq!(port.snapshot().state, EmergencyState::Locked);
    }

    #[test]
    fn inactive_login_invalidates_ready_shortcut_and_rejects_stale_registrations() {
        let probe: LinuxFactsProbeFn = Arc::new(|_| Ok(facts(true)));
        let port = PortalEmergency::new(probe.clone());
        let losses = Arc::new(AtomicUsize::new(0));
        let observed = losses.clone();
        let worker = Worker {
            login_id: std::sync::OnceLock::new(),
            probe,
            shared: port.shared.clone(),
            stop: Arc::new(AtomicBool::new(false)),
            on_event: Box::new(move |event| {
                if event == EmergencyHotkeyEvent::ReadinessLost {
                    observed.fetch_add(1, Ordering::SeqCst);
                }
            }),
        };
        port.shared.current().selected = true;
        let (_, generation) = worker.observe_target();
        worker.publish(generation, Availability::Ready).unwrap();
        let initially_ready = port.snapshot();
        let stale = port.begin_session_probe();
        let inactive = port.observe(port.begin_session_probe(), &facts(false));
        assert_eq!(inactive.0, FeatureStatus::session_unavailable());
        assert_eq!(port.snapshot().generation, initially_ready.generation + 1);
        assert_eq!(port.snapshot().state, EmergencyState::Locked);
        assert_eq!(port.observe(stale, &facts(true)), inactive);
        for observed in [facts(false), facts(true)] {
            let error = port
                .verify_takeover_input_state(&observed, &ProbeDeadline::unlimited())
                .unwrap_err();
            assert_eq!(error.code, "SESSION_UNAVAILABLE");
        }
        assert_eq!(
            worker.publish(generation, Availability::Ready),
            Err(Availability::SessionUnavailable)
        );
        assert_eq!(
            port.require_hotkey().unwrap_err().code,
            "SESSION_UNAVAILABLE"
        );
        let (_, restored) = worker.observe_target();
        worker.publish(restored, Availability::Ready).unwrap();
        assert_eq!(losses.load(Ordering::SeqCst), 1);
        assert!(port.snapshot().hotkey_ready);
        assert_eq!(port.snapshot().state, EmergencyState::Locked);
        assert_eq!(port.snapshot().generation, initially_ready.generation + 1);
        port.shared.current().ready_until = Some(Instant::now());
        assert!(!port.snapshot().hotkey_ready);
        assert_eq!(port.snapshot().generation, initially_ready.generation + 2);
    }

    #[test]
    fn a_bound_wayland_login_cannot_move_to_another_login_with_live_sockets() {
        let binding = std::sync::OnceLock::new();
        let mut original = facts(true);
        crate::preserve_logind_binding(&binding, &mut original);
        assert!(Target::from_facts(&original).is_some());
        for replacement in [Some("another".into()), None] {
            let mut other = LinuxSessionFacts {
                logind_session_id: replacement,
                ..original.clone()
            };
            crate::preserve_logind_binding(&binding, &mut other);
            assert!(Target::from_facts(&other).is_none());
            assert!(other.wayland_endpoint.is_some());
        }
    }
}
