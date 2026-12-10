use std::cell::Cell;
use std::ptr::{null, null_mut};
use std::time::{Duration, Instant};

use deskweave_platform_api::{PlatformError, ProbeDeadline};
use windows_sys::Win32::Foundation::{
    ERROR_FILE_NOT_FOUND, ERROR_SUCCESS, LPARAM, LRESULT, WPARAM,
};
use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
use windows_sys::Win32::System::Registry::{
    HKEY_CURRENT_USER, REG_DWORD, REG_SZ, RRF_RT_REG_DWORD, RRF_RT_REG_SZ, RegGetValueW,
};
use windows_sys::Win32::UI::Accessibility::{HWINEVENTHOOK, SetWinEventHook, UnhookWinEvent};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    CallNextHookEx, EVENT_SYSTEM_DESKTOPSWITCH, EVENT_SYSTEM_FOREGROUND, HC_ACTION, HHOOK, MSG,
    PM_NOREMOVE, PeekMessageW, SetWindowsHookExW, UnhookWindowsHookEx, WH_KEYBOARD_LL, WH_MOUSE_LL,
    WINDOWS_HOOK_ID, WINEVENT_OUTOFCONTEXT, WM_QUIT,
};

// LowLevelHooksTimeout is expressed in whole milliseconds. A successful sample
// never goes even one millisecond between deliveries of synchronous hook messages.
const MAX_PUMP_GAP: Duration = Duration::from_millis(1);

thread_local! {
    static INPUT_CHANGED: Cell<bool> = const { Cell::new(false) };
    static SCOPE_CHANGED: Cell<bool> = const { Cell::new(false) };
}

unsafe extern "system" fn on_scope_change(
    _hook: HWINEVENTHOOK,
    _event: u32,
    _window: windows_sys::Win32::Foundation::HWND,
    _object: i32,
    _child: i32,
    _thread: u32,
    _time: u32,
) {
    SCOPE_CHANGED.set(true);
}

fn check_changes() -> Result<(), PlatformError> {
    if SCOPE_CHANGED.get() {
        return Err(super::unavailable());
    }
    if INPUT_CHANGED.get() {
        return Err(changed());
    }
    Ok(())
}

pub(super) fn changed() -> PlatformError {
    PlatformError::new("RESOURCE_DENIED", "Windows 接管核验期间检测到输入变化。")
}

fn unavailable() -> PlatformError {
    PlatformError::new(
        "RESOURCE_DENIED",
        "无法连续观测 Windows 接管核验期间的输入变化。",
    )
}

fn note_input(code: i32) {
    if code == HC_ACTION as i32 {
        INPUT_CHANGED.set(true);
    }
}

unsafe extern "system" fn on_input(code: i32, message: WPARAM, data: LPARAM) -> LRESULT {
    note_input(code);
    // No event payload is inspected. All hardware and injected events continue normally.
    unsafe { CallNextHookEx(null_mut(), code, message, data) }
}

struct Hook {
    handle: HHOOK,
    unregister: unsafe extern "system" fn(HHOOK) -> i32,
}

impl Hook {
    fn input(kind: WINDOWS_HOOK_ID) -> Result<Self, PlatformError> {
        let module = unsafe { GetModuleHandleW(null()) };
        let handle = unsafe { SetWindowsHookExW(kind, Some(on_input), module, 0) };
        Self::new(handle, UnhookWindowsHookEx)
    }

    fn window_event(event: u32) -> Result<Self, PlatformError> {
        let handle = unsafe {
            SetWinEventHook(
                event,
                event,
                null_mut(),
                Some(on_scope_change),
                0,
                0,
                WINEVENT_OUTOFCONTEXT,
            )
        };
        Self::new(handle, UnhookWinEvent)
    }

    fn new(
        handle: HHOOK,
        unregister: unsafe extern "system" fn(HHOOK) -> i32,
    ) -> Result<Self, PlatformError> {
        if handle.is_null() {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                format!(
                    "Windows 输入变化通知注册失败（{}）。",
                    std::io::Error::last_os_error()
                ),
            ));
        }
        Ok(Self { handle, unregister })
    }

    fn remove(&mut self) -> bool {
        let handle = std::mem::replace(&mut self.handle, null_mut());
        handle.is_null() || unsafe { (self.unregister)(handle) } != 0
    }
}

impl Drop for Hook {
    fn drop(&mut self) {
        self.remove();
    }
}

// An explicit zero leaves no interval in which a delayed callback can be trusted.
fn require_positive_timeout() -> Result<(), PlatformError> {
    let mut storage = [0_u32; 16];
    let mut bytes = size_of_val(&storage) as u32;
    let mut kind = 0;
    let rc = unsafe {
        RegGetValueW(
            HKEY_CURRENT_USER,
            windows_sys::w!("Control Panel\\Desktop"),
            windows_sys::w!("LowLevelHooksTimeout"),
            RRF_RT_REG_DWORD | RRF_RT_REG_SZ,
            &raw mut kind,
            storage.as_mut_ptr().cast(),
            &raw mut bytes,
        )
    };
    if rc == ERROR_FILE_NOT_FOUND {
        // The default Windows timeout is positive. No particular default duration is assumed.
        return Ok(());
    }
    if rc != ERROR_SUCCESS || bytes as usize > size_of_val(&storage) {
        return Err(PlatformError::new(
            "RESOURCE_DENIED",
            "无法读取 Windows 输入变化通知的超时设置。",
        ));
    }
    let positive = match kind {
        REG_DWORD => bytes == 4 && storage[0] > 0,
        REG_SZ if bytes.is_multiple_of(2) => {
            // RegGetValueW includes the terminating UTF-16 NUL.
            let wide = unsafe {
                std::slice::from_raw_parts(storage.as_ptr().cast::<u16>(), bytes as usize / 2)
            };
            wide.strip_suffix(&[0])
                .and_then(|s| String::from_utf16(s).ok())
                .and_then(|s| s.trim().parse::<u32>().ok())
                .is_some_and(|n| n > 0)
        }
        _ => false,
    };
    if positive {
        Ok(())
    } else {
        Err(PlatformError::new(
            "RESOURCE_DENIED",
            "Windows 输入变化通知的超时设置不可用。",
        ))
    }
}

fn dispatch_sent() -> Result<(), PlatformError> {
    // PeekMessage dispatches nonqueued sent messages, including WH_*_LL. The
    // Agent's probe worker owns no UI and never removes another consumer's messages.
    let mut message = MSG::default();
    if unsafe { PeekMessageW(&raw mut message, null_mut(), 0, 0, PM_NOREMOVE) } != 0
        && message.message == WM_QUIT
    {
        return Err(super::unavailable());
    }
    Ok(())
}

pub(super) fn observe(
    probe: &ProbeDeadline,
    scan: impl FnOnce(&mut dyn FnMut() -> Result<(), PlatformError>) -> Result<(), PlatformError>,
) -> Result<(), PlatformError> {
    probe.check()?;
    require_positive_timeout()?;
    dispatch_sent()?; // Create the calling thread's queue before installing either hook.
    INPUT_CHANGED.set(false);
    SCOPE_CHANGED.set(false);
    let mut foreground = Hook::window_event(EVENT_SYSTEM_FOREGROUND)?;
    let mut desktop = Hook::window_event(EVENT_SYSTEM_DESKTOPSWITCH)?;
    let mut previous_pump = Instant::now();
    let mut keyboard = Hook::input(WH_KEYBOARD_LL)?;
    let mut mouse = Hook::input(WH_MOUSE_LL)?;
    let mut check = || {
        let started = Instant::now();
        dispatch_sent()?;
        check_changes()?;
        if previous_pump.elapsed() >= MAX_PUMP_GAP {
            return Err(unavailable());
        }
        previous_pump = started;
        probe.check()
    };
    let result = check()
        .and_then(|()| scan(&mut check))
        .and_then(|()| check());
    let mouse_removed = mouse.remove();
    let keyboard_removed = keyboard.remove();
    let gap = previous_pump.elapsed() >= MAX_PUMP_GAP;
    let foreground_removed = foreground.remove();
    let desktop_removed = desktop.remove();
    result?;
    check_changes()?;
    if !mouse_removed || !keyboard_removed || !foreground_removed || !desktop_removed {
        return Err(PlatformError::new(
            "RESOURCE_DENIED",
            "无法确认 Windows 输入变化通知已正常卸载。",
        ));
    }
    if gap {
        return Err(unavailable());
    }
    probe.check()
}

#[cfg(test)]
pub(super) fn fresh_test_sample(
    mut attempt: impl FnMut() -> (bool, Result<(), PlatformError>),
) -> Result<(), PlatformError> {
    let until = Instant::now() + Duration::from_secs(2);
    loop {
        let (acted, result) = attempt();
        // Never retry the actual transition or an unexpected rejection.
        if acted || result != Err(unavailable()) || Instant::now() >= until {
            return result;
        }
        std::thread::yield_now();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::takeover::scan_keys;
    use windows_sys::Win32::System::StationsAndDesktops::{
        CloseDesktop, CreateDesktopW, DESKTOP_CREATEWINDOW, DESKTOP_HOOKCONTROL,
        DESKTOP_READOBJECTS, SetThreadDesktop,
    };
    use windows_sys::Win32::System::Threading::GetCurrentThreadId;

    #[test]
    fn private_observer_vetoes_same_tick_handoff_and_dispatch_gap_but_allows_quiet_keys() {
        let (handle, results) = std::thread::spawn(|| {
            let name: Vec<_> = format!(
                "DeskWeaveInputObservation-{}-{}\0",
                std::process::id(),
                unsafe { GetCurrentThreadId() }
            )
            .encode_utf16()
            .collect();
            let desktop = unsafe {
                CreateDesktopW(
                    name.as_ptr(),
                    null(),
                    null(),
                    0,
                    DESKTOP_CREATEWINDOW | DESKTOP_READOBJECTS | DESKTOP_HOOKCONTROL,
                    null(),
                )
            };
            assert!(!desktop.is_null());
            assert_ne!(unsafe { SetThreadDesktop(desktop) }, 0);
            let probe = ProbeDeadline::unlimited();
            let quiet = || {
                fresh_test_sample(|| {
                    (
                        false,
                        observe(&probe, |check| scan_keys(&(), &probe, check, |_, _| Ok(0))),
                    )
                })
            };
            let before = quiet();
            let early_down = Cell::new(false);
            let late_down = Cell::new(true);
            let stamp = 42_u32;
            let mut events = Vec::new();
            let handoff = fresh_test_sample(|| {
                let result = observe(&probe, |check| {
                    scan_keys(&(), &probe, check, |_, vk| {
                        if vk == 0x80 {
                            early_down.set(true);
                            events.push((0x04, true, stamp));
                            note_input(HC_ACTION as i32);
                            assert!(late_down.replace(false));
                            events.push((0x86, false, stamp));
                            note_input(HC_ACTION as i32);
                        }
                        let held = vk == 0x04 && early_down.get() || vk == 0x86 && late_down.get();
                        Ok(if held { i16::MIN } else { 0 })
                    })
                });
                (!events.is_empty(), result)
            });
            let gap = fresh_test_sample(|| {
                let mut stalled = false;
                let result = observe(&probe, |check| {
                    stalled = true;
                    std::thread::sleep(Duration::from_millis(5));
                    check()
                });
                (stalled, result)
            });
            let after = quiet();
            (desktop.addr(), (before, handoff, events, gap, after))
        })
        .join()
        .unwrap();
        assert_ne!(unsafe { CloseDesktop(handle as _) }, 0);
        let (before, handoff, events, gap, after) = results;
        before.unwrap();
        assert_eq!(events, [(0x04, true, 42), (0x86, false, 42)]);
        assert_eq!(handoff.unwrap_err(), changed());
        assert_eq!(gap.unwrap_err(), unavailable());
        after.unwrap();
    }
}
