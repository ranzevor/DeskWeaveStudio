use std::ffi::c_void;
use std::ptr::NonNull;

use super::{Availability, DesktopEvents, HotkeySource};

const SESSION_AVAILABLE: u32 = 1 << 0;
const SESSION_INTERRUPTED: u32 = 1 << 1;
const HOTKEY_PRESSED: u32 = 1 << 2;

unsafe extern "C" {
    fn dw_macos_hotkey_open(no_session: *mut bool) -> *mut c_void;
    fn dw_macos_hotkey_sample(context: *mut c_void) -> u32;
    fn dw_macos_hotkey_register(context: *mut c_void, id: u32, occupied: *mut bool) -> i32;
    fn dw_macos_hotkey_unregister(context: *mut c_void);
    fn dw_macos_hotkey_dispatch() -> bool;
    fn dw_macos_hotkey_close(context: *mut c_void);
}

pub(super) struct NativeHotkey(NonNull<c_void>);

impl NativeHotkey {
    pub(super) fn open() -> Result<Self, Availability> {
        let mut no_session = false;
        // SAFETY: The bridge checks for the AppKit main thread. The out parameter lives for the call.
        let context = unsafe { dw_macos_hotkey_open(&raw mut no_session) };
        NonNull::new(context).map(Self).ok_or(if no_session {
            Availability::SessionInactive
        } else {
            Availability::ListenerFailed
        })
    }
}

impl HotkeySource for NativeHotkey {
    fn sample(&mut self) -> DesktopEvents {
        // SAFETY: The listener owns this context, and only its creating thread reads it.
        let flags = unsafe { dw_macos_hotkey_sample(self.0.as_ptr()) };
        DesktopEvents {
            interactive: flags & SESSION_AVAILABLE != 0,
            interrupted: flags & SESSION_INTERRUPTED != 0,
            pressed: flags & HOTKEY_PRESSED != 0,
        }
    }

    fn register(&mut self, id: u32) -> Availability {
        let mut occupied = false;
        // SAFETY: The context and the output flag are live on the creating thread.
        let status = unsafe { dw_macos_hotkey_register(self.0.as_ptr(), id, &raw mut occupied) };
        match status {
            0 => Availability::Ready,
            _ if occupied => Availability::Conflict,
            _ => Availability::RegistrationFailed(status),
        }
    }

    fn unregister(&mut self) {
        // SAFETY: The listener owns the registration on this thread.
        unsafe { dw_macos_hotkey_unregister(self.0.as_ptr()) };
    }

    fn dispatch(&mut self) -> bool {
        // SAFETY: The listener cannot be moved off the AppKit thread that opened it.
        unsafe { dw_macos_hotkey_dispatch() }
    }
}

impl Drop for NativeHotkey {
    fn drop(&mut self) {
        // SAFETY: The bridge receives ownership of the retained handle exactly once.
        unsafe { dw_macos_hotkey_close(self.0.as_ptr()) };
    }
}
