use std::ffi::c_void;
use std::io;
use std::ptr::{null, null_mut};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Instant;

use deskweave_platform_api::{
    EmergencyConfirmationBinding, EmergencyControl, EmergencyHotkey, EmergencyHotkeyEvent,
    EmergencyHotkeyListener, EmergencyLatch, EmergencySnapshot, FeatureReason, FeatureState,
    FeatureStatus, NextAction, PlatformError, PlatformOs,
};

use super::{WindowsSessionFacts, user_object_name};

mod session;

const MAX_HOTKEY_ID: i32 = 0xbfff;
const WM_HOTKEY: u32 = 0x0312;
const WM_QUIT: u32 = 0x0012;
const MODIFIERS: u32 = 0x0001 | 0x0002; // Alt + Ctrl
const MOD_NOREPEAT: u32 = 0x4000;
const VK_CANCEL: u32 = 0x03;
const VK_PAUSE: u32 = 0x13;
const ERROR_HOTKEY_ALREADY_REGISTERED: i32 = 1409;
const SESSION_CHECK_MS: u32 = 50;
const QS_ALLINPUT: u32 = 0x04ff;
const MWMO_INPUTAVAILABLE: u32 = 0x0004;
const PM_REMOVE: u32 = 0x0001;
const WAIT_OBJECT_0: u32 = 0;
const WAIT_TIMEOUT: u32 = 258;
const WTS_CURRENT_SESSION: u32 = u32::MAX;
const WTS_CONNECT_STATE: i32 = 8;
const WTS_ACTIVE: i32 = 0;

#[repr(C)]
struct Message {
    hwnd: *mut c_void,
    message: u32,
    wparam: usize,
    lparam: isize,
    time: u32,
    point_x: i32,
    point_y: i32,
    private: u32,
}

#[link(name = "user32")]
unsafe extern "system" {
    fn RegisterHotKey(hwnd: *mut c_void, id: i32, modifiers: u32, vk: u32) -> i32;
    fn UnregisterHotKey(hwnd: *mut c_void, id: i32) -> i32;
    fn MsgWaitForMultipleObjectsEx(
        count: u32,
        handles: *const *mut c_void,
        timeout: u32,
        wake_mask: u32,
        flags: u32,
    ) -> u32;
    fn PeekMessageW(
        message: *mut Message,
        hwnd: *mut c_void,
        first: u32,
        last: u32,
        remove: u32,
    ) -> i32;
    fn DispatchMessageW(message: *const Message) -> isize;
    fn GetThreadDesktop(thread: u32) -> *mut c_void;
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn GetCurrentThreadId() -> u32;
}

#[link(name = "wtsapi32")]
unsafe extern "system" {
    fn WTSQuerySessionInformationW(
        server: *mut c_void,
        session: u32,
        info: i32,
        buffer: *mut *mut c_void,
        length: *mut u32,
    ) -> i32;
    fn WTSFreeMemory(buffer: *mut c_void);
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Availability {
    Idle,
    Ready,
    SessionInactive,
    Conflict,
    Failed,
}

impl Availability {
    fn feature(self) -> FeatureStatus {
        match self {
            Self::Ready => FeatureStatus::available(),
            Self::Idle => FeatureStatus::unimplemented(),
            Self::SessionInactive => FeatureStatus::session_unavailable(),
            Self::Conflict | Self::Failed => FeatureStatus {
                state: FeatureState::Denied,
                reason: FeatureReason::BackendUnavailable,
                next_action: NextAction::None,
            },
        }
    }

    fn require_ready(self) -> Result<(), PlatformError> {
        match self {
            Self::Ready => Ok(()),
            Self::Idle => Err(PlatformError::new(
                "RESOURCE_DENIED",
                "原生急停快捷键未就绪。",
            )),
            Self::SessionInactive => Err(PlatformError::session_unavailable(
                "当前 Windows 登录会话或输入桌面不可交互，原生急停快捷键未就绪。",
            )),
            Self::Conflict => Err(PlatformError::new(
                "RESOURCE_DENIED",
                "Windows 急停快捷键 Ctrl+Alt+Pause 已被占用。请解除冲突后重新启动 Agent。",
            )),
            Self::Failed => Err(PlatformError::new(
                "RESOURCE_DENIED",
                "Windows 原生急停快捷键注册或监听失败。",
            )),
        }
    }
}

struct Readiness {
    availability: Availability,
    listening: bool,
}

struct Shared {
    latch: EmergencyLatch,
    readiness: Mutex<Readiness>,
}

impl Shared {
    fn change(&self, state: &mut Readiness, next: Availability) -> bool {
        let lost = state.availability == Availability::Ready && next != Availability::Ready;
        if state.availability != next {
            self.latch.set_hotkey_ready(next == Availability::Ready);
            state.availability = next;
        }
        lost
    }
}

pub(super) struct WindowsEmergency {
    shared: Arc<Shared>,
}

impl WindowsEmergency {
    pub(super) fn new() -> Self {
        Self {
            shared: Arc::new(Shared {
                latch: EmergencyLatch::new(false),
                readiness: Mutex::new(Readiness {
                    availability: Availability::Idle,
                    listening: false,
                }),
            }),
        }
    }

    pub(super) fn shortcut_status(&self) -> FeatureStatus {
        self.shared.readiness.lock().unwrap().availability.feature()
    }
}

impl EmergencyControl for WindowsEmergency {
    fn snapshot(&self) -> EmergencySnapshot {
        self.shared.latch.snapshot()
    }

    fn require_hotkey(&self) -> Result<(), PlatformError> {
        self.shared
            .readiness
            .lock()
            .unwrap()
            .availability
            .require_ready()
    }

    fn listen_for_hotkey(
        &self,
        hotkey: &EmergencyHotkey,
        on_event: Box<dyn Fn(EmergencyHotkeyEvent) + Send>,
    ) -> Result<Box<dyn EmergencyHotkeyListener>, PlatformError> {
        if hotkey != &EmergencyHotkey::default_for(PlatformOs::Windows) {
            return Err(PlatformError::invalid_argument(
                "当前 Windows 急停入口使用 Ctrl+Alt+Pause。",
            ));
        }
        let mut state = self.shared.readiness.lock().unwrap();
        if state.listening {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "Windows 原生急停快捷键已在监听。",
            ));
        }
        state.listening = true;
        drop(state);

        let stop = Arc::new(AtomicBool::new(false));
        let listener = Listening {
            shared: Arc::clone(&self.shared),
            stop: Arc::clone(&stop),
            on_event,
        };
        let thread = thread::Builder::new()
            .name("deskweave-emergency-hotkey".to_owned())
            .spawn(move || listener.run())
            .map_err(|_| PlatformError::new("INTERNAL_ERROR", "无法启动 Windows 原生急停监听。"))?;
        Ok(Box::new(Worker {
            stop,
            thread: Some(thread),
        }))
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

struct Worker {
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl EmergencyHotkeyListener for Worker {}

impl Drop for Worker {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

struct Listening {
    shared: Arc<Shared>,
    stop: Arc<AtomicBool>,
    on_event: Box<dyn Fn(EmergencyHotkeyEvent) + Send>,
}

impl Listening {
    fn set_availability(&self, next: Availability) {
        let mut state = self.shared.readiness.lock().unwrap();
        let lost = self.shared.change(&mut state, next);
        drop(state);
        if lost {
            (self.on_event)(EmergencyHotkeyEvent::ReadinessLost);
        }
    }

    fn run(&self) {
        let Some(_notifications) = session::SessionNotifications::register() else {
            return;
        };
        // SAFETY: The thread's desktop handle is borrowed. This thread never switches desktops.
        let thread_desktop = unsafe { GetThreadDesktop(GetCurrentThreadId()) };
        let desktop_name = user_object_name(thread_desktop);
        self.watch(|| {
            let facts = WindowsSessionFacts::probe();
            facts.interactive_session
                && facts
                    .desktop_name
                    .as_ref()
                    .zip(desktop_name.as_ref())
                    .is_some_and(|(active, worker)| active.eq_ignore_ascii_case(worker))
                && session_is_active()
        });
    }

    fn watch(&self, can_listen: impl Fn() -> bool) {
        let mut registration = Registration::new();
        let mut next_message: Option<Message> = None;
        while !self.stop.load(Ordering::Acquire) {
            if next_message
                .as_ref()
                .is_some_and(|message| message.message == WM_QUIT)
            {
                break;
            }
            if let Some(message) = next_message.as_ref().filter(|msg| !msg.hwnd.is_null()) {
                // SAFETY: The message was removed from this thread's window message queue.
                unsafe { DispatchMessageW(message) };
            }
            let changes = session::take_changes();
            registration.observe(self, changes, &can_listen, register_emergency_hotkeys);
            if let Some(message) = next_message.take()
                && let Some(hotkeys) = &registration.hotkeys
                && hotkeys.iter().any(|hotkey| hotkey.matches(&message))
            {
                (self.on_event)(EmergencyHotkeyEvent::Pressed);
            }

            // SAFETY: There are no object handles. The wait only observes this thread's queue.
            let result = unsafe {
                MsgWaitForMultipleObjectsEx(
                    0,
                    null(),
                    SESSION_CHECK_MS,
                    QS_ALLINPUT,
                    MWMO_INPUTAVAILABLE,
                )
            };
            match result {
                WAIT_OBJECT_0 => next_message = take_message(),
                WAIT_TIMEOUT => {}
                _ => break,
            }
        }
        self.set_availability(self.exit_availability());
    }

    fn exit_availability(&self) -> Availability {
        if self.stop.load(Ordering::Acquire) {
            Availability::Idle
        } else {
            Availability::Failed
        }
    }
}

impl Drop for Listening {
    fn drop(&mut self) {
        let mut state = self.shared.readiness.lock().unwrap();
        let lost = self.shared.change(&mut state, self.exit_availability());
        state.listening = false;
        drop(state);
        if lost && !thread::panicking() {
            (self.on_event)(EmergencyHotkeyEvent::ReadinessLost);
        }
    }
}

struct Registration<T> {
    eligible: Option<bool>,
    next_id: i32,
    hotkeys: Option<T>,
}

impl<T> Registration<T> {
    fn new() -> Self {
        Self {
            eligible: None,
            next_id: 1,
            hotkeys: None,
        }
    }

    fn observe(
        &mut self,
        listener: &Listening,
        changes: session::SessionChanges,
        can_listen: impl FnOnce() -> bool,
        register: impl FnOnce(i32) -> io::Result<T>,
    ) {
        if changes.interrupted {
            // A loss event invalidates the old generation even when the desktop is active again.
            listener.set_availability(Availability::SessionInactive);
            self.hotkeys = None;
            self.eligible = None;
        }
        let eligible = changes.permits_registration() && can_listen();
        if self.eligible == Some(eligible) {
            return;
        }
        self.eligible = Some(eligible);
        if !eligible {
            listener.set_availability(Availability::SessionInactive);
            self.hotkeys = None;
            return;
        }

        // Queued hotkey messages from before the transition use the old registration IDs.
        let result = register(self.next_id);
        self.next_id = if self.next_id < MAX_HOTKEY_ID - 2 {
            self.next_id + 2
        } else {
            1
        };
        let availability = match result.as_ref() {
            Ok(_) => Availability::Ready,
            Err(error) if error.raw_os_error() == Some(ERROR_HOTKEY_ALREADY_REGISTERED) => {
                Availability::Conflict
            }
            Err(_) => Availability::Failed,
        };
        self.hotkeys = result.ok();
        listener.set_availability(availability);
    }
}

fn register_emergency_hotkeys(first_id: i32) -> io::Result<[RegisteredHotkey; 2]> {
    // Windows keyboards can send Break (VK_CANCEL) for Ctrl+Pause.
    Ok([
        RegisteredHotkey::register(first_id, VK_PAUSE)?,
        RegisteredHotkey::register(first_id + 1, VK_CANCEL)?,
    ])
}

struct RegisteredHotkey {
    id: i32,
    key: u32,
}

impl RegisteredHotkey {
    fn register(id: i32, key: u32) -> io::Result<Self> {
        // SAFETY: NULL registers the key against this thread's message queue.
        if unsafe { RegisterHotKey(null_mut(), id, MODIFIERS | MOD_NOREPEAT, key) } == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Self { id, key })
    }

    fn matches(&self, message: &Message) -> bool {
        let packed = message.lparam as u32;
        message.hwnd.is_null()
            && message.message == WM_HOTKEY
            && message.wparam == self.id as usize
            && packed >> 16 == self.key
            && packed & 0x000f == MODIFIERS
    }
}

impl Drop for RegisteredHotkey {
    fn drop(&mut self) {
        // SAFETY: The registration stays on the message thread that created it.
        unsafe { UnregisterHotKey(null_mut(), self.id) };
    }
}

fn take_message() -> Option<Message> {
    let mut message = std::mem::MaybeUninit::<Message>::zeroed();
    // SAFETY: The buffer matches Win32 MSG, including its reserved field.
    (unsafe { PeekMessageW(message.as_mut_ptr(), null_mut(), 0, 0, PM_REMOVE) } != 0)
        .then(|| unsafe { message.assume_init() })
}

fn session_is_active() -> bool {
    let mut buffer = null_mut();
    let mut length = 0;
    // SAFETY: This queries the local process's session and releases the returned WTS buffer.
    unsafe {
        let ok = WTSQuerySessionInformationW(
            null_mut(),
            WTS_CURRENT_SESSION,
            WTS_CONNECT_STATE,
            &raw mut buffer,
            &raw mut length,
        );
        if buffer.is_null() {
            return false;
        }
        let active = ok != 0
            && length >= size_of::<i32>() as u32
            && buffer.cast::<i32>().read_unaligned() == WTS_ACTIVE;
        WTSFreeMemory(buffer);
        active
    }
}

#[cfg(test)]
mod tests {
    use std::sync::mpsc;

    use deskweave_platform_api::{DesktopSession, EmergencyState, PlatformArch};

    use super::*;
    use crate::WindowsBackend;

    #[test]
    fn session_notifications_revoke_hotkeys_even_when_the_desktop_has_returned() {
        let backend = WindowsBackend::from_facts(
            PlatformArch::X64,
            WindowsSessionFacts {
                interactive_session: true,
                desktop_name: Some("Default".to_owned()),
            },
        );
        let (send, received) = mpsc::channel();
        let worker = Listening {
            shared: Arc::clone(&backend.emergency.shared),
            stop: Arc::new(AtomicBool::new(true)),
            on_event: Box::new(move |event| send.send(event).unwrap()),
        };
        let mut registration = Registration::new();
        let observe_active_desktop = |registration: &mut Registration<i32>| {
            registration.observe(&worker, session::take_changes(), || true, Ok);
        };
        observe_active_desktop(&mut registration);
        let original_id = registration.hotkeys.unwrap();
        let armed = backend.emergency().snapshot();
        assert_eq!(armed.state, EmergencyState::Armed);
        assert!(armed.hotkey_ready);
        let available = backend.capabilities();
        assert_eq!(
            available.features.control_global_shortcut,
            FeatureStatus::available()
        );

        session::send_session_change(session::WTS_SESSION_LOCK);
        observe_active_desktop(&mut registration);
        assert!(registration.hotkeys.is_none());
        assert_eq!(
            received.try_recv().unwrap(),
            EmergencyHotkeyEvent::ReadinessLost
        );
        let locked = backend.emergency().snapshot();
        assert_eq!(locked.state, EmergencyState::Locked);
        assert_eq!(locked.generation, armed.generation + 1);
        assert!(!locked.hotkey_ready);
        assert_eq!(
            backend.emergency().require_hotkey().unwrap_err().code,
            "SESSION_UNAVAILABLE"
        );
        let unavailable = backend.capabilities();
        assert!(unavailable.generation > available.generation);
        assert_eq!(
            unavailable.features.control_global_shortcut,
            FeatureStatus::session_unavailable()
        );

        observe_active_desktop(&mut registration);
        assert!(received.try_recv().is_err());
        session::send_session_change(session::WTS_SESSION_UNLOCK);
        observe_active_desktop(&mut registration);
        assert_ne!(registration.hotkeys.unwrap(), original_id);
        assert!(backend.emergency().require_hotkey().is_ok());
        let restored = backend.emergency().snapshot();
        assert_eq!(restored.state, EmergencyState::Locked);
        assert_eq!(restored.generation, locked.generation);
        assert!(backend.capabilities().generation > unavailable.generation);

        // Both notification callbacks run before the next observation of the live desktop.
        session::send_session_change(session::WTS_SESSION_LOCK);
        session::send_session_change(session::WTS_SESSION_UNLOCK);
        observe_active_desktop(&mut registration);
        assert_eq!(
            received.try_recv().unwrap(),
            EmergencyHotkeyEvent::ReadinessLost
        );
        let after_quick_unlock = backend.emergency().snapshot();
        assert!(after_quick_unlock.hotkey_ready);
        assert_eq!(after_quick_unlock.generation, restored.generation + 1);

        session::send_desktop_switch();
        observe_active_desktop(&mut registration);
        assert_eq!(
            received.try_recv().unwrap(),
            EmergencyHotkeyEvent::ReadinessLost
        );
        let after_desktop_switch = backend.emergency().snapshot();
        assert!(after_desktop_switch.hotkey_ready);
        assert_eq!(after_desktop_switch.state, EmergencyState::Locked);
        assert_eq!(
            after_desktop_switch.generation,
            after_quick_unlock.generation + 1
        );
    }
}
