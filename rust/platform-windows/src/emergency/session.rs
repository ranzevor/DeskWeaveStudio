use std::cell::Cell;
use std::ffi::c_void;
use std::ptr::{null, null_mut};

const WS_POPUP: u32 = 0x8000_0000;
const NOTIFY_FOR_THIS_SESSION: u32 = 0;
const WM_WTSSESSION_CHANGE: u32 = 0x02b1;
const WTS_CONSOLE_CONNECT: usize = 0x1;
const WTS_CONSOLE_DISCONNECT: usize = 0x2;
const WTS_REMOTE_CONNECT: usize = 0x3;
const WTS_REMOTE_DISCONNECT: usize = 0x4;
const WTS_SESSION_LOGON: usize = 0x5;
const WTS_SESSION_LOGOFF: usize = 0x6;
pub(super) const WTS_SESSION_LOCK: usize = 0x7;
pub(super) const WTS_SESSION_UNLOCK: usize = 0x8;
const EVENT_SYSTEM_DESKTOPSWITCH: u32 = 0x0020;
const WINEVENT_OUTOFCONTEXT: u32 = 0;

type SubclassProc = extern "system" fn(*mut c_void, u32, usize, isize, usize, usize) -> isize;
type WinEventProc = extern "system" fn(*mut c_void, u32, *mut c_void, i32, i32, u32, u32);

#[link(name = "user32")]
unsafe extern "system" {
    fn CreateWindowExW(
        extended_style: u32,
        class_name: *const u16,
        title: *const u16,
        style: u32,
        x: i32,
        y: i32,
        width: i32,
        height: i32,
        parent: *mut c_void,
        menu: *mut c_void,
        instance: *mut c_void,
        parameter: *mut c_void,
    ) -> *mut c_void;
    fn DestroyWindow(window: *mut c_void) -> i32;
    fn SetWinEventHook(
        first: u32,
        last: u32,
        module: *mut c_void,
        callback: WinEventProc,
        process: u32,
        thread: u32,
        flags: u32,
    ) -> *mut c_void;
    fn UnhookWinEvent(hook: *mut c_void) -> i32;
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn GetCurrentProcessId() -> u32;
    fn ProcessIdToSessionId(process: u32, session: *mut u32) -> i32;
}

#[link(name = "comctl32")]
unsafe extern "system" {
    fn SetWindowSubclass(
        window: *mut c_void,
        callback: SubclassProc,
        id: usize,
        data: usize,
    ) -> i32;
    fn RemoveWindowSubclass(window: *mut c_void, callback: SubclassProc, id: usize) -> i32;
    fn DefSubclassProc(window: *mut c_void, message: u32, wparam: usize, lparam: isize) -> isize;
}

#[link(name = "wtsapi32")]
unsafe extern "system" {
    fn WTSRegisterSessionNotification(window: *mut c_void, flags: u32) -> i32;
    fn WTSUnRegisterSessionNotification(window: *mut c_void) -> i32;
}

#[derive(Clone, Copy)]
pub(super) struct SessionChanges {
    pub(super) interrupted: bool,
    locked: bool,
    disconnected: bool,
}

impl SessionChanges {
    const CLEAR: Self = Self {
        interrupted: false,
        locked: false,
        disconnected: false,
    };

    pub(super) fn permits_registration(self) -> bool {
        !self.locked && !self.disconnected
    }

    fn note_session_change(&mut self, event: usize) {
        match event {
            WTS_CONSOLE_DISCONNECT | WTS_REMOTE_DISCONNECT | WTS_SESSION_LOGOFF => {
                self.disconnected = true;
                self.interrupted = true;
            }
            WTS_SESSION_LOCK => {
                self.locked = true;
                self.interrupted = true;
            }
            WTS_CONSOLE_CONNECT | WTS_REMOTE_CONNECT | WTS_SESSION_LOGON => {
                self.disconnected = false;
            }
            WTS_SESSION_UNLOCK => self.locked = false,
            _ => {}
        }
    }
}

thread_local! {
    static SESSION_CHANGES: Cell<SessionChanges> = const { Cell::new(SessionChanges::CLEAR) };
}

pub(super) fn take_changes() -> SessionChanges {
    let changes = SESSION_CHANGES.get();
    SESSION_CHANGES.set(SessionChanges {
        interrupted: false,
        ..changes
    });
    changes
}

pub(super) struct SessionNotifications {
    _window: SessionWindow,
    desktop_hook: *mut c_void,
}

impl SessionNotifications {
    pub(super) fn register() -> Option<Self> {
        SESSION_CHANGES.set(SessionChanges::CLEAR);
        let window = SessionWindow::register()?;
        // SAFETY: The out-of-context callback is delivered on this thread's message loop.
        let desktop_hook = unsafe {
            SetWinEventHook(
                EVENT_SYSTEM_DESKTOPSWITCH,
                EVENT_SYSTEM_DESKTOPSWITCH,
                null_mut(),
                on_desktop_switch,
                0,
                0,
                WINEVENT_OUTOFCONTEXT,
            )
        };
        if desktop_hook.is_null() {
            return None;
        }
        Some(Self {
            _window: window,
            desktop_hook,
        })
    }
}

impl Drop for SessionNotifications {
    fn drop(&mut self) {
        // SAFETY: The hook stays on the thread that installed it.
        unsafe { UnhookWinEvent(self.desktop_hook) };
    }
}

struct SessionWindow {
    hwnd: *mut c_void,
    registered: bool,
}

impl SessionWindow {
    fn register() -> Option<Self> {
        let mut session_id = 0;
        // SAFETY: The output belongs to this call, and the current process ID is valid.
        if unsafe { ProcessIdToSessionId(GetCurrentProcessId(), &raw mut session_id) } == 0 {
            return None;
        }
        let class_name: Vec<u16> = "STATIC\0".encode_utf16().collect();
        // SAFETY: The class name is a terminated system class name. The popup remains hidden.
        let hwnd = unsafe {
            CreateWindowExW(
                0,
                class_name.as_ptr(),
                null(),
                WS_POPUP,
                0,
                0,
                0,
                0,
                null_mut(),
                null_mut(),
                null_mut(),
                null_mut(),
            )
        };
        if hwnd.is_null() {
            return None;
        }
        let mut window = Self {
            hwnd,
            registered: false,
        };
        // SAFETY: Both calls use the window owned by this thread.
        unsafe {
            if SetWindowSubclass(hwnd, on_session_message, 1, session_id as usize) == 0
                || WTSRegisterSessionNotification(hwnd, NOTIFY_FOR_THIS_SESSION) == 0
            {
                return None;
            }
        }
        window.registered = true;
        Some(window)
    }
}

impl Drop for SessionWindow {
    fn drop(&mut self) {
        // SAFETY: Unsubscribe before destroying the window on its owning thread.
        unsafe {
            if self.registered {
                WTSUnRegisterSessionNotification(self.hwnd);
            }
            RemoveWindowSubclass(self.hwnd, on_session_message, 1);
            DestroyWindow(self.hwnd);
        }
    }
}

extern "system" fn on_session_message(
    hwnd: *mut c_void,
    message: u32,
    wparam: usize,
    lparam: isize,
    _subclass: usize,
    session_id: usize,
) -> isize {
    if message == WM_WTSSESSION_CHANGE && lparam as usize == session_id {
        SESSION_CHANGES.update(|mut changes| {
            changes.note_session_change(wparam);
            changes
        });
        return 0;
    }
    // SAFETY: The remaining messages are forwarded from the installed subclass procedure.
    unsafe { DefSubclassProc(hwnd, message, wparam, lparam) }
}

extern "system" fn on_desktop_switch(
    _hook: *mut c_void,
    _event: u32,
    _hwnd: *mut c_void,
    _object: i32,
    _child: i32,
    _event_thread: u32,
    _time: u32,
) {
    SESSION_CHANGES.update(|changes| SessionChanges {
        interrupted: true,
        ..changes
    });
}

#[cfg(test)]
pub(super) fn send_session_change(event: usize) {
    on_session_message(null_mut(), WM_WTSSESSION_CHANGE, event, 1, 1, 1);
}

#[cfg(test)]
pub(super) fn send_desktop_switch() {
    on_desktop_switch(
        null_mut(),
        EVENT_SYSTEM_DESKTOPSWITCH,
        null_mut(),
        0,
        0,
        0,
        0,
    );
}
