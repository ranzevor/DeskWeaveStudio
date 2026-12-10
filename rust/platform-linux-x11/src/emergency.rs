use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Instant;

use deskweave_platform_api::{
    EmergencyConfirmationBinding, EmergencyControl, EmergencyLatch, EmergencySnapshot,
    FeatureStatus, PlatformError, ProbeDeadline,
};
#[cfg(target_os = "linux")]
use deskweave_platform_api::{FeatureReason, FeatureState, NextAction};

use crate::{X11SocketIdentity, parse_local_display_number};

#[cfg(target_os = "linux")]
mod native;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct X11HotkeyDisplay {
    number: u16,
    endpoint: X11SocketIdentity,
}

impl X11HotkeyDisplay {
    pub fn new(display: &str, endpoint: X11SocketIdentity) -> Option<Self> {
        Some(Self {
            number: parse_local_display_number(display)?.try_into().ok()?,
            endpoint,
        })
    }
}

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

/// Shares the process-local emergency latch across the Linux session dispatcher.
pub struct X11Emergency {
    shared: Arc<Shared>,
    #[cfg(target_os = "linux")]
    probe: Arc<SessionProbe>,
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
        }
    }

    pub fn begin_session_probe(&self) -> u64 {
        self.shared.begin_session_probe()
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
        let _status = self.shared.current();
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
    fn observing_session_loss_invalidates_emergency_readiness_before_the_worker_polls() {
        let emergency = X11Emergency::with_session_probe(|_| None);
        let display = X11HotkeyDisplay::new(
            ":0",
            X11SocketIdentity {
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
