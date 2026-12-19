use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use deskweave_platform_api::{
    EmergencyConfirmationBinding, EmergencyControl, EmergencyHotkeyEvent, EmergencyHotkeyListener,
    EmergencyLatch, EmergencySnapshot, FeatureReason, FeatureState, FeatureStatus, NextAction,
    PlatformError,
};
#[cfg(target_os = "macos")]
use deskweave_platform_api::{EmergencyHotkey, PlatformOs};

#[cfg(target_os = "macos")]
mod native;

#[cfg(target_os = "macos")]
pub(crate) use native::SessionWatch;

const PROBE_TIMEOUT: Duration = Duration::from_millis(100);
const PROBE_PERIOD: Duration = Duration::from_millis(75);
const SESSION_EVIDENCE_MAX_AGE: Duration = Duration::from_millis(250);

// Session evidence is dated at the start of the probe. Spending another
// full period after a slow read can expire it before the next result arrives.
fn session_probe_delay(elapsed: Duration) -> Duration {
    PROBE_PERIOD.saturating_sub(elapsed)
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Availability {
    Idle,
    Ready,
    SessionInactive,
    Conflict,
    RegistrationFailed(i32),
    ListenerFailed,
    ReadinessExpired,
}

impl Availability {
    fn feature(self) -> FeatureStatus {
        match self {
            Self::Idle => FeatureStatus::unimplemented(),
            Self::Ready => FeatureStatus::available(),
            Self::SessionInactive => FeatureStatus::session_unavailable(),
            Self::Conflict
            | Self::RegistrationFailed(_)
            | Self::ListenerFailed
            | Self::ReadinessExpired => FeatureStatus {
                state: FeatureState::Denied,
                reason: FeatureReason::BackendUnavailable,
                next_action: NextAction::None,
            },
        }
    }

    fn require_ready(self) -> Result<(), PlatformError> {
        let message = match self {
            Self::Ready => return Ok(()),
            Self::SessionInactive => {
                return Err(PlatformError::session_unavailable(
                    "当前 macOS 登录会话不可交互，原生急停快捷键未就绪。",
                ));
            }
            Self::Idle => "原生急停快捷键未就绪。".to_owned(),
            Self::Conflict => {
                "macOS 急停快捷键 Ctrl+Alt+F12 已被占用。请解除冲突后重新启动 Agent。".to_owned()
            }
            Self::RegistrationFailed(code) => {
                format!("macOS 原生急停快捷键注册失败（系统状态 {code}）。")
            }
            Self::ListenerFailed => "macOS 原生急停快捷键监听失败。".to_owned(),
            Self::ReadinessExpired => "macOS 原生急停快捷键的就绪状态已过期。".to_owned(),
        };
        Err(PlatformError::new("RESOURCE_DENIED", message))
    }
}

struct HotkeyStatus {
    availability: Availability,
    available_until: Option<Instant>,
    revision: u64,
    listening: bool,
}

struct Shared {
    latch: EmergencyLatch,
    status: Mutex<HotkeyStatus>,
}

impl Shared {
    fn current_status(&self) -> MutexGuard<'_, HotkeyStatus> {
        let mut status = self.status.lock().unwrap();
        if status
            .available_until
            .is_some_and(|until| until <= Instant::now())
        {
            self.update(&mut status, Availability::ReadinessExpired, None);
        }
        status
    }

    fn set_availability(
        &self,
        availability: Availability,
        available_until: Option<Instant>,
    ) -> bool {
        let mut status = self.status.lock().unwrap();
        self.update(&mut status, availability, available_until)
    }

    fn refresh_ready(&self, available_until: Instant) -> bool {
        let mut status = self.current_status();
        if status.availability != Availability::Ready || available_until <= Instant::now() {
            return false;
        }
        status.available_until = Some(available_until);
        true
    }

    fn update(
        &self,
        status: &mut HotkeyStatus,
        availability: Availability,
        available_until: Option<Instant>,
    ) -> bool {
        let old = status.availability;
        status.available_until = available_until;
        if old == availability {
            return false;
        }
        self.latch
            .set_hotkey_ready(availability == Availability::Ready);
        status.availability = availability;
        status.revision = status.revision.saturating_add(1);
        old == Availability::Ready
    }
}

#[derive(Clone)]
pub(super) struct MacOsEmergency {
    shared: Arc<Shared>,
}

impl MacOsEmergency {
    pub(super) fn new() -> Self {
        Self {
            shared: Arc::new(Shared {
                latch: EmergencyLatch::new(false),
                status: Mutex::new(HotkeyStatus {
                    availability: Availability::Idle,
                    available_until: None,
                    revision: 0,
                    listening: false,
                }),
            }),
        }
    }

    #[cfg(target_os = "macos")]
    pub(super) fn active_console_revision(&self) -> Result<u64, PlatformError> {
        if !native::console_is_active() {
            return Err(PlatformError::session_unavailable(
                "人工接管核验需要当前已解锁的 macOS 控制台会话。",
            ));
        }
        let status = self.shared.current_status();
        if status.availability != Availability::Ready {
            return Err(PlatformError::session_unavailable(
                "人工接管核验期间 macOS 急停会话已失效。",
            ));
        }
        Ok(status.revision)
    }

    pub(super) fn shortcut_status(&self) -> (FeatureStatus, u64) {
        let status = self.shared.current_status();
        (status.availability.feature(), status.revision)
    }

    fn start_listener<S: HotkeySource>(
        &self,
        open: impl FnOnce() -> Result<S, Availability>,
        on_event: Box<dyn Fn(EmergencyHotkeyEvent) + Send>,
    ) -> Result<Listener<S>, PlatformError> {
        let mut status = self.shared.status.lock().unwrap();
        if status.listening {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "macOS 原生急停快捷键已在监听。",
            ));
        }
        status.listening = true;
        drop(status);
        match open() {
            Ok(source) => Ok(Listener::new(self.shared.clone(), source, on_event)),
            Err(availability) => {
                self.shared.set_availability(availability, None);
                self.shared.status.lock().unwrap().listening = false;
                Err(availability.require_ready().unwrap_err())
            }
        }
    }
}

impl EmergencyControl for MacOsEmergency {
    fn snapshot(&self) -> EmergencySnapshot {
        let _status = self.shared.current_status();
        self.shared.latch.snapshot()
    }

    fn require_hotkey(&self) -> Result<(), PlatformError> {
        self.shared.current_status().availability.require_ready()
    }

    #[cfg(target_os = "macos")]
    fn listen_for_hotkey(
        &self,
        hotkey: &EmergencyHotkey,
        on_event: Box<dyn Fn(EmergencyHotkeyEvent) + Send>,
    ) -> Result<Box<dyn EmergencyHotkeyListener>, PlatformError> {
        if hotkey != &EmergencyHotkey::default_for(PlatformOs::Macos) {
            return Err(PlatformError::invalid_argument(
                "当前 macOS 急停入口使用 Ctrl+Alt+F12。",
            ));
        }
        Ok(Box::new(
            self.start_listener(native::NativeHotkey::open, on_event)?,
        ))
    }

    fn trigger_lock(&self) -> Result<u64, PlatformError> {
        Ok(self.shared.latch.trigger_lock())
    }

    fn confirm_locally(
        &self,
        expected_generation: u64,
        binding: EmergencyConfirmationBinding,
    ) -> Result<(String, u64), PlatformError> {
        let _status = self.shared.current_status();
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
        let _status = self.shared.current_status();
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
        let _status = self.shared.current_status();
        self.shared
            .latch
            .rearm(expected_generation, grant, binding, deadline)
    }
}

#[derive(Clone, Copy, Default)]
struct DesktopEvents {
    available_until: Option<Instant>,
    interrupted: bool,
    pressed: bool,
}

trait HotkeySource {
    fn sample(&mut self) -> DesktopEvents;
    fn register(&mut self, id: u32) -> Availability;
    fn unregister(&mut self);
    fn dispatch(&mut self) -> bool;
}

struct Listener<S> {
    shared: Arc<Shared>,
    source: S,
    on_event: Box<dyn Fn(EmergencyHotkeyEvent) + Send>,
    interactive: Option<bool>,
    registered: bool,
    registration_id: u32,
    failed: bool,
}

impl<S: HotkeySource> Listener<S> {
    fn new(
        shared: Arc<Shared>,
        source: S,
        on_event: Box<dyn Fn(EmergencyHotkeyEvent) + Send>,
    ) -> Self {
        Self {
            shared,
            source,
            on_event,
            interactive: None,
            registered: false,
            registration_id: 0,
            failed: false,
        }
    }

    fn observe(&mut self) {
        let event = self.source.sample();
        let available_until = event
            .available_until
            .filter(|until| *until > Instant::now());
        let interactive = available_until.is_some();
        let stale_registration = self.registered
            && !event.interrupted
            && available_until.is_some_and(|until| !self.shared.refresh_ready(until));
        let lost = event.interrupted
            || stale_registration
            || self.interactive == Some(true) && !interactive;
        if lost {
            let was_ready = self
                .shared
                .set_availability(Availability::SessionInactive, None);
            if was_ready || self.registered {
                (self.on_event)(EmergencyHotkeyEvent::ReadinessLost);
            }
            self.source.unregister();
            self.registered = false;
            self.interactive = None;
        }
        if self.interactive != Some(interactive) {
            self.interactive = Some(interactive);
            if let Some(until) = available_until {
                self.registration_id = self.registration_id.wrapping_add(1);
                let availability = self.source.register(self.registration_id);
                if availability == Availability::Ready {
                    if until > Instant::now() {
                        self.registered = true;
                        self.shared
                            .set_availability(Availability::Ready, Some(until));
                    } else {
                        self.source.unregister();
                        self.interactive = None;
                        self.set_availability(Availability::SessionInactive);
                    }
                } else {
                    self.set_availability(availability);
                }
            } else {
                self.set_availability(Availability::SessionInactive);
            }
        }
        if event.pressed
            && !lost
            && self.shared.current_status().availability == Availability::Ready
        {
            (self.on_event)(EmergencyHotkeyEvent::Pressed);
        }
    }
}

impl<S> Listener<S> {
    fn set_availability(&self, availability: Availability) {
        if self.shared.set_availability(availability, None) {
            (self.on_event)(EmergencyHotkeyEvent::ReadinessLost);
        }
    }
}

impl<S: HotkeySource> EmergencyHotkeyListener for Listener<S> {
    fn run_until(&mut self, finished: &dyn Fn() -> bool) {
        while !finished() {
            self.observe();
            if !self.source.dispatch() {
                self.failed = true;
                self.set_availability(Availability::ListenerFailed);
                return;
            }
        }
    }
}

impl<S> Drop for Listener<S> {
    fn drop(&mut self) {
        if !self.failed
            && self.shared.set_availability(Availability::Idle, None)
            && !std::thread::panicking()
        {
            (self.on_event)(EmergencyHotkeyEvent::ReadinessLost);
        }
        self.shared.status.lock().unwrap().listening = false;
    }
}

#[cfg(test)]
mod tests {
    use std::sync::mpsc;

    use deskweave_platform_api::{DesktopSession, EmergencyState, PlatformArch};

    use super::*;
    use crate::{MacOsBackend, MacOsRawProbe};

    #[test]
    fn session_probe_time_counts_towards_the_next_sample() {
        let fast = Duration::from_millis(20);
        assert_eq!(session_probe_delay(fast), Duration::from_millis(55));
        assert_eq!(session_probe_delay(PROBE_PERIOD), Duration::ZERO);

        // Two successful reads and one AppKit dispatch must fit within
        // the first sample's lifetime without extending the expiry.
        let dispatch = Duration::from_millis(50);
        for read in [
            Duration::from_millis(90),
            PROBE_TIMEOUT - Duration::from_nanos(1),
        ] {
            let wait = session_probe_delay(read);
            assert_eq!(wait, Duration::ZERO);
            assert!(read + wait + read + dispatch < SESSION_EVIDENCE_MAX_AGE);
        }
    }

    struct Fixture {
        sample: DesktopEvents,
        result: Availability,
        id: Option<u32>,
    }

    impl HotkeySource for Fixture {
        fn sample(&mut self) -> DesktopEvents {
            self.sample
        }
        fn register(&mut self, id: u32) -> Availability {
            self.id = (self.result == Availability::Ready).then_some(id);
            self.result
        }
        fn unregister(&mut self) {
            self.id = None;
        }
        fn dispatch(&mut self) -> bool {
            false
        }
    }

    #[test]
    fn fast_session_recovery_invalidates_the_generation_and_ignores_the_old_press() {
        let backend = MacOsBackend::with_raw_probe(PlatformArch::Arm64, || MacOsRawProbe {
            graphical_session: true,
            accessibility: false,
            screen_recording: false,
            input_monitoring: false,
        });
        let (sent, received) = mpsc::channel();
        let mut listener = backend
            .emergency
            .start_listener(
                || {
                    Ok(Fixture {
                        sample: DesktopEvents {
                            available_until: Some(
                                Instant::now() + std::time::Duration::from_secs(2),
                            ),
                            ..DesktopEvents::default()
                        },
                        result: Availability::Ready,
                        id: None,
                    })
                },
                Box::new(move |event| sent.send(event).unwrap()),
            )
            .unwrap();
        listener.observe();
        let initial = backend.emergency().snapshot();
        let caps = backend.capabilities();
        assert!(initial.hotkey_ready);
        assert_eq!(
            caps.features.control_global_shortcut,
            FeatureStatus::available()
        );
        assert_eq!(
            caps.features.input_keyboard.state,
            FeatureState::PermissionRequired
        );

        listener.source.sample.pressed = true;
        listener.observe();
        assert_eq!(received.try_recv().unwrap(), EmergencyHotkeyEvent::Pressed);
        let old_id = listener.source.id;

        listener.source.sample.interrupted = true;
        listener.observe();
        assert_eq!(
            received.try_recv().unwrap(),
            EmergencyHotkeyEvent::ReadinessLost
        );
        assert!(received.try_recv().is_err());
        assert_ne!(listener.source.id, old_id);
        let recovered = backend.emergency().snapshot();
        assert_eq!(recovered.state, EmergencyState::Locked);
        assert_eq!(recovered.generation, initial.generation + 1);
        assert!(recovered.hotkey_ready);
        assert!(backend.capabilities().generation > caps.generation);

        listener.source.sample = DesktopEvents::default();
        listener.observe();
        assert_eq!(
            received.try_recv().unwrap(),
            EmergencyHotkeyEvent::ReadinessLost
        );
        let error = backend.emergency().require_hotkey().unwrap_err();
        assert_eq!(error.code, "SESSION_UNAVAILABLE");
        assert_eq!(
            backend.capabilities().features.control_global_shortcut,
            FeatureStatus::session_unavailable()
        );
    }

    #[test]
    fn a_stalled_control_loop_expires_the_gate_and_fences_queued_presses() {
        let emergency = MacOsEmergency::new();
        let (sent, received) = mpsc::channel();
        let mut listener = emergency
            .start_listener(
                || {
                    Ok(Fixture {
                        sample: DesktopEvents {
                            available_until: Some(
                                Instant::now() + std::time::Duration::from_secs(2),
                            ),
                            ..DesktopEvents::default()
                        },
                        result: Availability::Ready,
                        id: None,
                    })
                },
                Box::new(move |event| sent.send(event).unwrap()),
            )
            .unwrap();
        listener.observe();
        let before = emergency.snapshot();
        let initial_id = listener.source.id;
        assert!(emergency.require_hotkey().is_ok());

        // Advance the current proof past its deadline without letting the listener run.
        emergency.shared.status.lock().unwrap().available_until = Some(Instant::now());
        let error = emergency.require_hotkey().unwrap_err();
        assert!(error.message.contains("就绪状态已过期"));
        let expired = emergency.snapshot();
        assert!(!expired.hotkey_ready);
        assert_eq!(expired.state, EmergencyState::Locked);
        assert_eq!(expired.generation, before.generation + 1);
        assert!(received.try_recv().is_err());

        listener.source.sample.pressed = true;
        listener.observe();
        assert_eq!(
            received.try_recv().unwrap(),
            EmergencyHotkeyEvent::ReadinessLost
        );
        assert!(received.try_recv().is_err());
        assert_ne!(listener.source.id, initial_id);
        let restored = emergency.snapshot();
        assert!(restored.hotkey_ready);
        assert_eq!(restored.state, EmergencyState::Locked);
        assert_eq!(restored.generation, expired.generation);
    }

    #[test]
    fn conflicts_and_listener_failure_leave_the_input_gate_closed() {
        let emergency = MacOsEmergency::new();
        let mut listener = emergency
            .start_listener(
                || {
                    Ok(Fixture {
                        sample: DesktopEvents {
                            available_until: Some(
                                Instant::now() + std::time::Duration::from_secs(2),
                            ),
                            ..DesktopEvents::default()
                        },
                        result: Availability::Conflict,
                        id: None,
                    })
                },
                Box::new(|_| panic!("hotkey was never ready")),
            )
            .unwrap();
        listener.observe();
        let error = emergency.require_hotkey().unwrap_err();
        assert_eq!(error.code, "RESOURCE_DENIED");
        assert!(error.message.contains("Ctrl+Alt+F12 已被占用"));

        listener.source.sample.interrupted = true;
        listener.source.result = Availability::RegistrationFailed(-50);
        listener.observe();
        assert!(
            emergency
                .require_hotkey()
                .unwrap_err()
                .message
                .contains("-50")
        );
        listener.run_until(&|| false);
        drop(listener);
        assert!(
            emergency
                .require_hotkey()
                .unwrap_err()
                .message
                .contains("监听失败")
        );
    }
}
