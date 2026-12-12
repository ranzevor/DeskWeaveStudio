use std::sync::{Arc, Mutex, MutexGuard};
#[cfg(target_os = "linux")]
use std::sync::{OnceLock, mpsc};
use std::time::Instant;

use deskweave_platform_api::{
    EmergencyConfirmationBinding, EmergencyControl, EmergencyLatch, EmergencySnapshot,
    FeatureStatus, PlatformError, ProbeDeadline,
};
#[cfg(target_os = "linux")]
use deskweave_platform_api::{FeatureReason, FeatureState, NextAction, X11WindowContext};

use crate::X11Display as X11HotkeyDisplay;

#[cfg(target_os = "linux")]
mod native;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Availability {
    Idle,
    #[cfg(target_os = "linux")]
    Ready(X11HotkeyDisplay),
    SessionUnavailable,
    #[cfg(target_os = "linux")]
    Conflict,
    #[cfg(target_os = "linux")]
    AuthorizationFailed,
    #[cfg(target_os = "linux")]
    ShortcutUnavailable,
}

impl Availability {
    fn feature(self) -> FeatureStatus {
        match self {
            Self::Idle => FeatureStatus::unimplemented(),
            #[cfg(target_os = "linux")]
            Self::Ready(_) => FeatureStatus::available(),
            Self::SessionUnavailable => FeatureStatus::session_unavailable(),
            #[cfg(target_os = "linux")]
            Self::AuthorizationFailed => FeatureStatus::denied(NextAction::None),
            #[cfg(target_os = "linux")]
            Self::Conflict | Self::ShortcutUnavailable => FeatureStatus {
                state: FeatureState::Denied,
                reason: FeatureReason::BackendUnavailable,
                next_action: NextAction::None,
            },
        }
    }

    fn require_ready(self) -> Result<(), PlatformError> {
        let message = match self {
            #[cfg(target_os = "linux")]
            Self::Ready(_) => return Ok(()),
            Self::SessionUnavailable => {
                return Err(PlatformError::session_unavailable(
                    "X11 会话不可用，原生急停快捷键未就绪。",
                ));
            }
            Self::Idle => "原生急停快捷键未就绪。",
            #[cfg(target_os = "linux")]
            Self::Conflict => "X11 急停快捷键 Ctrl+Alt+Pause 已被占用。",
            #[cfg(target_os = "linux")]
            Self::AuthorizationFailed => "X11 会话授权失败，无法注册原生急停快捷键。",
            #[cfg(target_os = "linux")]
            Self::ShortcutUnavailable => "当前 X11 键盘映射或服务器不支持注册 Ctrl+Alt+Pause。",
        };
        Err(PlatformError::new("RESOURCE_DENIED", message))
    }
}

struct HotkeyStatus {
    availability: Availability,
    ready_until: Option<Instant>,
    revision: u64,
    probe_sequence: u64,
    committed_probe: u64,
    display: Option<X11HotkeyDisplay>,
    display_generation: u64,
    #[cfg(target_os = "linux")]
    selected: bool,
    #[cfg(target_os = "linux")]
    listening: bool,
    #[cfg(target_os = "linux")]
    readiness_lost: bool,
}

#[cfg(target_os = "linux")]
impl HotkeyStatus {
    fn window_context(&self) -> Result<X11WindowContext, PlatformError> {
        self.availability.require_ready()?;
        let Some(display) = self
            .display
            .filter(|d| self.availability == Availability::Ready(*d))
        else {
            return Err(PlatformError::session_unavailable(
                "X11 急停监听与桌面端点不匹配。",
            ));
        };
        let socket = display.endpoint;
        Ok(X11WindowContext {
            display_number: display.number,
            screen: u8::try_from(display.screen)
                .map_err(|_| PlatformError::session_unavailable("X11 屏幕编号无效。"))?,
            display_device: socket.dev.to_string(),
            display_inode: socket.ino.to_string(),
            display_ctime_ns: u64::try_from(
                i128::from(socket.ctime) * 1_000_000_000 + i128::from(socket.ctime_nsec),
            )
            .map_err(|_| PlatformError::session_unavailable("X11 端点时间无效。"))?
            .to_string(),
            revision: self.revision.to_string(),
        })
    }

    fn check_origin(&self, binding: &EmergencyConfirmationBinding) -> Result<(), PlatformError> {
        let Some(origin) = binding.origin.window_id.strip_prefix("x11:") else {
            return Ok(());
        };
        let context = self.window_context()?;
        let prefix = format!(
            "{}:{}:{}:",
            context.display_device, context.display_inode, context.revision
        );
        if let Some((xid, nonce)) = origin.strip_prefix(&prefix).and_then(|s| s.split_once(':'))
            && xid.len() == 8
            && xid != "00000000"
            && nonce.len() == 32
            && xid
                .bytes()
                .chain(nonce.bytes())
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        {
            return Ok(());
        }
        Err(PlatformError::session_unavailable(
            "X11 窗口所属的桌面或急停监听已变化。",
        ))
    }
}

struct Shared {
    latch: EmergencyLatch,
    status: Mutex<HotkeyStatus>,
}

impl Shared {
    fn current(&self) -> MutexGuard<'_, HotkeyStatus> {
        let mut status = self.status.lock().unwrap();
        if status
            .ready_until
            .is_some_and(|until| Instant::now() >= until)
        {
            self.update(&mut status, Availability::SessionUnavailable, None);
        }
        status
    }

    fn update(
        &self,
        status: &mut HotkeyStatus,
        availability: Availability,
        ready_until: Option<Instant>,
    ) {
        status.ready_until = ready_until;
        if status.availability != availability {
            #[cfg(target_os = "linux")]
            {
                status.readiness_lost |= matches!(status.availability, Availability::Ready(_));
            }
            self.latch
                .set_hotkey_ready(availability.feature() == FeatureStatus::available());
            status.availability = availability;
            status.revision = status.revision.saturating_add(1);
        }
    }

    fn begin_session_probe(&self) -> u64 {
        let mut status = self.current();
        status.probe_sequence += 1;
        status.probe_sequence
    }

    fn observe_session(
        &self,
        probe_sequence: u64,
        display: Option<X11HotkeyDisplay>,
    ) -> MutexGuard<'_, HotkeyStatus> {
        let mut status = self.current();
        if probe_sequence > status.committed_probe {
            status.committed_probe = probe_sequence;
            if status.display != display {
                status.display = display;
                status.display_generation += 1;
                #[cfg(target_os = "linux")]
                if status.selected {
                    self.update(&mut status, Availability::SessionUnavailable, None);
                }
            }
        }
        status
    }
}

#[cfg(target_os = "linux")]
type SessionProbe = dyn Fn(&ProbeDeadline) -> Option<X11HotkeyDisplay> + Send + Sync;

#[cfg(target_os = "linux")]
struct WindowProbe {
    budget: ProbeDeadline,
    reply: mpsc::SyncSender<Option<X11HotkeyDisplay>>,
}

/// Shares the process-local emergency latch across the Linux session dispatcher.
pub struct X11Emergency {
    shared: Arc<Shared>,
    #[cfg(target_os = "linux")]
    probe: Arc<SessionProbe>,
    #[cfg(target_os = "linux")]
    window_probes: OnceLock<Option<mpsc::SyncSender<WindowProbe>>>,
}

impl X11Emergency {
    pub fn with_session_probe(
        probe: impl Fn(&ProbeDeadline) -> Option<X11HotkeyDisplay> + Send + Sync + 'static,
    ) -> Self {
        #[cfg(not(target_os = "linux"))]
        let _ = probe;
        Self {
            shared: Arc::new(Shared {
                latch: EmergencyLatch::new(false),
                status: Mutex::new(HotkeyStatus {
                    availability: Availability::Idle,
                    ready_until: None,
                    revision: 0,
                    probe_sequence: 0,
                    committed_probe: 0,
                    display: None,
                    display_generation: 0,
                    #[cfg(target_os = "linux")]
                    selected: false,
                    #[cfg(target_os = "linux")]
                    listening: false,
                    #[cfg(target_os = "linux")]
                    readiness_lost: false,
                }),
            }),
            #[cfg(target_os = "linux")]
            probe: Arc::new(probe),
            #[cfg(target_os = "linux")]
            window_probes: OnceLock::new(),
        }
    }

    pub fn begin_session_probe(&self) -> u64 {
        self.shared.begin_session_probe()
    }

    #[cfg(target_os = "linux")]
    fn probe_status(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<MutexGuard<'_, HotkeyStatus>, PlatformError> {
        // File-backed session data can block inside the kernel past a deadline.
        // One worker per port reads it. Only this caller may publish an observation
        // or touch the latch, and only before the caller's deadline.
        let mut budget = probe.child();
        budget.deadline = Some(Instant::now() + budget.effective_timeout(native::PROBE_BUDGET)?);
        let unavailable = || PlatformError::session_unavailable("X11 桌面端点探测暂不可用。");
        let queue = self
            .window_probes
            .get_or_init(|| {
                let (sender, queue) = mpsc::sync_channel::<WindowProbe>(1);
                let read = Arc::clone(&self.probe);
                std::thread::Builder::new()
                    .name("deskweave-x11-window".into())
                    .spawn(move || {
                        for task in queue {
                            if task.budget.check().is_ok() {
                                let result = read(&task.budget);
                                let _ = task.reply.send(result);
                            }
                        }
                    })
                    .ok()?;
                Some(sender)
            })
            .as_ref()
            .ok_or_else(unavailable)?;
        let sequence = self.begin_session_probe();
        let (reply, result) = mpsc::sync_channel(1);
        queue
            .try_send(WindowProbe {
                budget: budget.clone(),
                reply,
            })
            .map_err(|_| unavailable())?;
        let display = loop {
            let wait = budget.effective_timeout(std::time::Duration::from_millis(10))?;
            match result.recv_timeout(wait) {
                Ok(display) => break display,
                Err(mpsc::RecvTimeoutError::Timeout) => continue,
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    budget.check()?;
                    return Err(unavailable());
                }
            }
        };
        budget.check()?;
        let status = self.shared.observe_session(sequence, display);
        if display.is_none() || status.display != display {
            return Err(PlatformError::session_unavailable("原 X11 会话已失效。"));
        }
        Ok(status)
    }

    #[cfg(target_os = "linux")]
    fn check_window(
        &self,
        binding: &EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<MutexGuard<'_, HotkeyStatus>, PlatformError> {
        if !binding.origin.window_id.starts_with("x11:") {
            return Ok(self.shared.current());
        }
        if binding.scope != deskweave_platform_api::EmergencyConfirmationScope::Rearm {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "X11 本地确认不能用于人工接管。",
            ));
        }
        let probe = ProbeDeadline::new(
            Some(deadline.min(Instant::now() + native::PROBE_BUDGET)),
            None,
        );
        let status = self.probe_status(&probe)?;
        status.check_origin(binding)?;
        Ok(status)
    }

    pub fn observe_shortcut(
        &self,
        probe_sequence: u64,
        display: Option<X11HotkeyDisplay>,
    ) -> (FeatureStatus, u64) {
        let status = self.shared.observe_session(probe_sequence, display);
        #[cfg(target_os = "linux")]
        if let Availability::Ready(registered) = status.availability
            && Some(registered) != display
        {
            return (FeatureStatus::session_unavailable(), status.revision);
        }
        (status.availability.feature(), status.revision)
    }
}

impl EmergencyControl for X11Emergency {
    fn snapshot(&self) -> EmergencySnapshot {
        let _status = self.shared.current();
        self.shared.latch.snapshot()
    }

    #[cfg(target_os = "linux")]
    fn native_hotkey_selected(&self) -> bool {
        self.shared.current().selected
    }

    #[cfg(target_os = "linux")]
    fn x11_window_context(&self, probe: &ProbeDeadline) -> Result<X11WindowContext, PlatformError> {
        self.probe_status(probe)?.window_context()
    }

    fn require_hotkey(&self) -> Result<(), PlatformError> {
        self.shared.current().availability.require_ready()
    }

    #[cfg(target_os = "linux")]
    fn listen_for_hotkey(
        &self,
        hotkey: &deskweave_platform_api::EmergencyHotkey,
        on_event: Box<dyn Fn(deskweave_platform_api::EmergencyHotkeyEvent) + Send>,
    ) -> Result<Box<dyn deskweave_platform_api::EmergencyHotkeyListener>, PlatformError> {
        native::start(self, hotkey, on_event)
    }

    fn trigger_lock(&self) -> Result<u64, PlatformError> {
        Ok(self.shared.latch.trigger_lock())
    }

    fn confirm_locally(
        &self,
        expected_generation: u64,
        binding: EmergencyConfirmationBinding,
    ) -> Result<(String, u64), PlatformError> {
        #[cfg(target_os = "linux")]
        let _status = self.check_window(&binding, Instant::now() + native::PROBE_BUDGET)?;
        #[cfg(not(target_os = "linux"))]
        let _status = self.shared.current();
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
        #[cfg(target_os = "linux")]
        let _status = self.check_window(binding, deadline)?;
        #[cfg(not(target_os = "linux"))]
        let _status = self.shared.current();
        self.shared
            .latch
            .check_confirmation(expected_generation, grant, binding, deadline)
    }

    #[cfg(target_os = "linux")]
    fn prepare_rearm<'a>(
        &'a self,
        expected_generation: u64,
        grant: &'a str,
        binding: &'a EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<Option<deskweave_platform_api::ports::PreparedRearm<'a>>, PlatformError> {
        if !binding.origin.window_id.starts_with("x11:") {
            return Ok(None);
        }
        let deadline = deadline.min(Instant::now() + native::PROBE_BUDGET);
        drop(self.check_window(binding, deadline)?);
        Ok(Some(Box::new(move || {
            let status = self.shared.current();
            status.check_origin(binding)?;
            self.shared
                .latch
                .rearm(expected_generation, grant, binding, deadline)
        })))
    }

    fn rearm(
        &self,
        expected_generation: u64,
        grant: &str,
        binding: &EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<u64, PlatformError> {
        #[cfg(target_os = "linux")]
        let _status = self.check_window(binding, deadline)?;
        #[cfg(not(target_os = "linux"))]
        let _status = self.shared.current();
        self.shared
            .latch
            .rearm(expected_generation, grant, binding, deadline)
    }
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn x11_origin_reprobes_the_socket_without_waiting_for_the_listener() {
        use deskweave_platform_api::{
            EmergencyConfirmationOrigin, EmergencyConfirmationScope, EmergencyState,
        };

        let original = X11HotkeyDisplay::new(
            ":15.1",
            crate::X11SocketIdentity {
                dev: 1,
                ino: 2,
                ctime: 3,
                ctime_nsec: 4,
            },
        )
        .unwrap();
        let mut replaced = original;
        replaced.endpoint.ctime_nsec += 1;
        for step in [
            "register",
            "check",
            "rearm",
            "prepare",
            "interrupt",
            "accept",
        ] {
            let current = Arc::new(Mutex::new(original));
            let observed = current.clone();
            let emergency = X11Emergency::with_session_probe(move |probe| {
                assert!(probe.remaining().is_some_and(|d| d <= native::PROBE_BUDGET));
                Some(*observed.lock().unwrap())
            });
            emergency.observe_shortcut(emergency.begin_session_probe(), Some(original));
            let mut status = emergency.shared.current();
            status.selected = true;
            emergency
                .shared
                .update(&mut status, Availability::Ready(original), None);
            let revision = status.revision;
            drop(status);
            let generation = emergency.trigger_lock().unwrap();
            let binding = EmergencyConfirmationBinding {
                origin: EmergencyConfirmationOrigin {
                    agent_epoch: "epoch".into(),
                    session_id: "session".into(),
                    workspace_id: "workspace".into(),
                    client_id: "client".into(),
                    window_id: format!(
                        "x11:1:2:{revision}:00ab210f:c1e8f04d4d4d4afbbbfaf6288bca4581"
                    ),
                },
                scope: EmergencyConfirmationScope::Rearm,
            };
            let until = Instant::now() + Duration::from_secs(1);
            if step == "register" {
                *current.lock().unwrap() = replaced;
                assert!(emergency.confirm_locally(generation, binding).is_err());
            } else {
                let (grant, _) = emergency
                    .confirm_locally(generation, binding.clone())
                    .unwrap();
                if matches!(step, "interrupt" | "accept") {
                    let commit = emergency
                        .prepare_rearm(generation, &grant, &binding, until)
                        .unwrap()
                        .unwrap();
                    if step == "accept" {
                        assert_eq!(commit().unwrap(), generation + 1);
                        assert_eq!(emergency.state(), EmergencyState::Armed);
                        continue;
                    }
                    emergency.trigger_lock().unwrap();
                    assert!(commit().is_err());
                } else {
                    *current.lock().unwrap() = replaced;
                    match step {
                        "check" => assert!(
                            emergency
                                .check_confirmation(generation, &grant, &binding, until)
                                .is_err()
                        ),
                        "rearm" => assert!(
                            emergency
                                .rearm(generation, &grant, &binding, until)
                                .is_err()
                        ),
                        "prepare" => assert!(
                            emergency
                                .prepare_rearm(generation, &grant, &binding, until)
                                .is_err()
                        ),
                        _ => unreachable!(),
                    }
                }
            }
            assert_eq!(emergency.state(), EmergencyState::Locked);
            assert_eq!(emergency.generation(), generation + 1);
        }
    }

    #[test]
    fn x11_origin_requires_the_same_socket_and_uninterrupted_shortcut() {
        use deskweave_platform_api::{EmergencyConfirmationOrigin, EmergencyConfirmationScope};

        let display = X11HotkeyDisplay::new(
            ":15.1",
            crate::X11SocketIdentity {
                dev: 1,
                ino: 2,
                ctime: 3,
                ctime_nsec: 4,
            },
        )
        .unwrap();
        let emergency = X11Emergency::with_session_probe(move |_| Some(display));
        emergency.observe_shortcut(emergency.begin_session_probe(), Some(display));
        let ready = || {
            let mut status = emergency.shared.current();
            status.selected = true;
            emergency
                .shared
                .update(&mut status, Availability::Ready(display), None);
        };
        ready();
        let context = || {
            emergency
                .x11_window_context(&ProbeDeadline::unlimited())
                .unwrap()
        };
        let initial = context();
        assert_eq!((initial.display_number, initial.screen), (15, 1));
        assert_eq!(initial.display_ctime_ns, "3000000004");
        let generation = emergency.trigger_lock().unwrap();
        let binding = EmergencyConfirmationBinding {
            origin: EmergencyConfirmationOrigin {
                agent_epoch: "epoch".into(),
                session_id: "session".into(),
                workspace_id: "workspace".into(),
                client_id: "client".into(),
                window_id: format!(
                    "x11:1:2:{}:00ab210f:c1e8f04d4d4d4afbbbfaf6288bca4581",
                    initial.revision
                ),
            },
            scope: EmergencyConfirmationScope::Rearm,
        };
        let mut invalid = binding.clone();
        invalid.origin.window_id = invalid.origin.window_id.replace("x11:1:2:", "x11:1:3:");
        assert!(emergency.confirm_locally(generation, invalid).is_err());
        let (grant, _) = emergency
            .confirm_locally(generation, binding.clone())
            .unwrap();
        let until = Instant::now() + Duration::from_secs(1);
        emergency
            .check_confirmation(generation, &grant, &binding, until)
            .unwrap();
        emergency.shared.update(
            &mut emergency.shared.current(),
            Availability::SessionUnavailable,
            None,
        );
        ready();
        assert_ne!(initial.revision, context().revision);
        assert_eq!(
            emergency
                .rearm(generation, &grant, &binding, until)
                .unwrap_err()
                .code,
            "SESSION_UNAVAILABLE"
        );
        assert!(
            emergency
                .check_confirmation(generation, &grant, &binding, until)
                .is_err()
        );
    }

    #[test]
    fn observing_session_loss_invalidates_emergency_readiness_before_the_worker_polls() {
        let emergency = X11Emergency::with_session_probe(|_| None);
        let display = X11HotkeyDisplay::new(
            ":0",
            crate::X11SocketIdentity {
                dev: 1,
                ino: 2,
                ctime: 3,
                ctime_nsec: 4,
            },
        )
        .unwrap();
        let delayed = emergency.begin_session_probe();
        emergency.observe_shortcut(emergency.begin_session_probe(), Some(display));
        {
            let mut status = emergency.shared.current();
            status.selected = true;
            emergency.shared.update(
                &mut status,
                Availability::Ready(display),
                Some(Instant::now() + Duration::from_secs(1)),
            );
        }
        let ready = emergency.snapshot();
        assert!(ready.hotkey_ready);
        let (status, revision) = emergency.observe_shortcut(emergency.begin_session_probe(), None);
        assert_eq!(status, FeatureStatus::session_unavailable());
        assert_eq!(
            emergency.require_hotkey().unwrap_err().code,
            "SESSION_UNAVAILABLE"
        );
        let locked = emergency.snapshot();
        assert_eq!(locked.state, deskweave_platform_api::EmergencyState::Locked);
        assert_eq!(locked.generation, ready.generation + 1);
        assert_eq!(
            emergency.observe_shortcut(delayed, Some(display)),
            (status, revision)
        );
        emergency.observe_shortcut(emergency.begin_session_probe(), Some(display));
        assert_eq!(emergency.snapshot(), locked);
    }
}
