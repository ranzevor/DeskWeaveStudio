use std::sync::{Arc, Mutex};
use std::time::Instant;

use deskweave_platform_api::{
    EmergencyConfirmationBinding, EmergencyControl, EmergencyHotkeyEvent, EmergencyHotkeyListener,
    EmergencyLatch, EmergencySnapshot, FeatureReason, FeatureState, FeatureStatus, NextAction,
    PlatformError,
};
#[cfg(target_os = "macos")]
use deskweave_platform_api::{EmergencyHotkey, PlatformOs};

#[cfg(target_os = "macos")]
mod native;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Availability {
    Idle,
    Ready,
    SessionInactive,
    Conflict,
    RegistrationFailed(i32),
    ListenerFailed,
}

impl Availability {
    fn feature(self) -> FeatureStatus {
        match self {
            Self::Idle => FeatureStatus::unimplemented(),
            Self::Ready => FeatureStatus::available(),
            Self::SessionInactive => FeatureStatus::session_unavailable(),
            Self::Conflict | Self::RegistrationFailed(_) | Self::ListenerFailed => FeatureStatus {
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
        };
        Err(PlatformError::new("RESOURCE_DENIED", message))
    }
}

struct HotkeyStatus {
    availability: Availability,
    revision: u64,
    listening: bool,
}

struct Shared {
    latch: EmergencyLatch,
    status: Mutex<HotkeyStatus>,
}

impl Shared {
    fn set_availability(&self, availability: Availability) -> bool {
        let mut status = self.status.lock().unwrap();
        let old = status.availability;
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
                    revision: 0,
                    listening: false,
                }),
            }),
        }
    }

    pub(super) fn shortcut_status(&self) -> (FeatureStatus, u64) {
        let status = self.shared.status.lock().unwrap();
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
                self.shared.set_availability(availability);
                self.shared.status.lock().unwrap().listening = false;
                Err(availability.require_ready().unwrap_err())
            }
        }
    }
}

impl EmergencyControl for MacOsEmergency {
    fn snapshot(&self) -> EmergencySnapshot {
        self.shared.latch.snapshot()
    }

    fn require_hotkey(&self) -> Result<(), PlatformError> {
        self.shared
            .status
            .lock()
            .unwrap()
            .availability
            .require_ready()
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
        self.shared
            .latch
            .rearm(expected_generation, grant, binding, deadline)
    }
}

#[derive(Clone, Copy, Default)]
struct DesktopEvents {
    interactive: bool,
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
            registration_id: 0,
            failed: false,
        }
    }

    fn observe(&mut self) {
        let event = self.source.sample();
        let lost = event.interrupted || self.interactive == Some(true) && !event.interactive;
        if lost {
            self.set_availability(Availability::SessionInactive);
            self.source.unregister();
            self.interactive = None;
        }
        if self.interactive != Some(event.interactive) {
            self.interactive = Some(event.interactive);
            let availability = if event.interactive {
                self.registration_id = self.registration_id.wrapping_add(1);
                self.source.register(self.registration_id)
            } else {
                Availability::SessionInactive
            };
            self.set_availability(availability);
        }
        if event.pressed && !lost && self.shared.latch.snapshot().hotkey_ready {
            (self.on_event)(EmergencyHotkeyEvent::Pressed);
        }
    }
}

impl<S> Listener<S> {
    fn set_availability(&self, availability: Availability) {
        if self.shared.set_availability(availability) {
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
            && self.shared.set_availability(Availability::Idle)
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
                            interactive: true,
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
    fn conflicts_and_listener_failure_leave_the_input_gate_closed() {
        let emergency = MacOsEmergency::new();
        let mut listener = emergency
            .start_listener(
                || {
                    Ok(Fixture {
                        sample: DesktopEvents {
                            interactive: true,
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
