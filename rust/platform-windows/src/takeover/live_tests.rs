use std::cell::Cell;
use std::time::{Duration, Instant};

use super::*;
use deskweave_platform_api::DesktopSession;
use windows_sys::Win32::Foundation::POINT;
use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
    GetLastInputInfo, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBDINPUT, KEYEVENTF_KEYUP,
    LASTINPUTINFO, MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, MOUSEEVENTF_XDOWN,
    MOUSEEVENTF_XUP, MOUSEINPUT, SendInput, VK_F7, VK_F23, VK_MBUTTON, VK_XBUTTON2,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    GA_ROOT, GetAncestor, GetCursorPos, MSG, PM_NOREMOVE, PeekMessageW, WindowFromPoint,
};

fn target() -> HWND {
    assert_eq!(
        std::env::var("DESKWEAVE_WINDOWS_TAKEOVER_TEST").as_deref(),
        Ok("ci")
    );
    let hwnd = std::env::var("DESKWEAVE_TAKEOVER_TEST_WINDOW")
        .unwrap()
        .parse::<usize>()
        .unwrap() as HWND;
    let pid: u32 = std::env::var("DESKWEAVE_TAKEOVER_TEST_PARENT")
        .unwrap()
        .parse()
        .unwrap();
    let mut owner = 0;
    assert_ne!(unsafe { GetWindowThreadProcessId(hwnd, &raw mut owner) }, 0);
    assert_eq!(pid, owner);
    assert_eq!(unsafe { GetForegroundWindow() }, hwnd);
    let mut pointer = POINT::default();
    assert_ne!(unsafe { GetCursorPos(&raw mut pointer) }, 0);
    assert_eq!(
        unsafe { GetAncestor(WindowFromPoint(pointer), GA_ROOT) },
        hwnd
    );
    hwnd
}

fn last_input() -> u32 {
    let mut last = LASTINPUTINFO {
        cbSize: size_of::<LASTINPUTINFO>() as u32,
        dwTime: 0,
    };
    assert_ne!(unsafe { GetLastInputInfo(&raw mut last) }, 0);
    last.dwTime
}

fn wait_for(predicate: impl Fn() -> bool) {
    let until = Instant::now() + Duration::from_secs(2);
    loop {
        unsafe { PeekMessageW(&mut MSG::default(), null_mut(), 0, 0, PM_NOREMOVE) };
        if predicate() {
            break;
        }
        assert!(
            Instant::now() < until,
            "synthetic input did not reach the input desktop"
        );
        std::thread::yield_now();
    }
}

#[derive(Clone, Copy)]
enum TestInput {
    Key(u16),
    Middle,
    X2,
}

impl TestInput {
    fn vk(self) -> i32 {
        i32::from(match self {
            Self::Key(key) => key,
            Self::Middle => VK_MBUTTON,
            Self::X2 => VK_XBUTTON2,
        })
    }

    fn down(self) -> bool {
        (unsafe { GetAsyncKeyState(self.vk()) }) < 0
    }

    fn event(self, down: bool, time: u32) -> INPUT {
        if let Self::Key(key) = self {
            return INPUT {
                r#type: INPUT_KEYBOARD,
                Anonymous: INPUT_0 {
                    ki: KEYBDINPUT {
                        wVk: key,
                        dwFlags: if down { 0 } else { KEYEVENTF_KEYUP },
                        time,
                        ..Default::default()
                    },
                },
            };
        }
        let (down_flag, up_flag, data) = match self {
            Self::Middle => (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, 0),
            Self::X2 => (MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, 2),
            Self::Key(_) => unreachable!(),
        };
        INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dwFlags: if down { down_flag } else { up_flag },
                    mouseData: data,
                    time,
                    ..Default::default()
                },
            },
        }
    }
}

struct Held {
    input: TestInput,
    active: Cell<bool>,
    timestamp: u32,
}

impl Held {
    fn release(&self) {
        if self.active.get() {
            let event = self.input.event(false, self.timestamp);
            if unsafe { SendInput(1, &raw const event, size_of::<INPUT>() as i32) } == 1 {
                self.active.set(false);
            }
        }
    }
}

impl Drop for Held {
    fn drop(&mut self) {
        self.release();
    }
}

#[test]
#[ignore = "driven by the isolated foreground Windows CI test window"]
fn same_timestamp_keyboard_and_button_handoffs_keep_takeover_locked() {
    let hwnd = target();
    let backend = WindowsBackend::detect();
    let probe = ProbeDeadline::unlimited();
    for (early, late) in [
        (TestInput::Key(VK_F7), TestInput::Key(VK_F23)),
        (TestInput::Middle, TestInput::X2),
        (TestInput::Middle, TestInput::Key(VK_F23)),
    ] {
        assert_eq!(target(), hwnd);
        assert!(!early.down() && !late.down());
        let timestamp = last_input().max(1);
        let early_hold = Held {
            input: early,
            active: Cell::new(false),
            timestamp,
        };
        let late_hold = Held {
            input: late,
            active: Cell::new(false),
            timestamp,
        };
        let initial = late.event(true, timestamp);
        assert_eq!(
            unsafe { SendInput(1, &raw const initial, size_of::<INPUT>() as i32) },
            1
        );
        late_hold.active.set(true);
        wait_for(|| late.down());
        let before = last_input();
        let transition_at = early.vk() + 1;
        let error = activity::fresh_test_sample(|| {
            let result = backend.verify_with(&probe, InputContext::read, |context, probe| {
                activity::observe(probe, |check| {
                    scan_keys(context, probe, check, |context, vk| {
                        if vk == transition_at {
                            assert_eq!(target(), hwnd);
                            // SendInput inserts this array in order. At least one input stays down.
                            let pair = [early.event(true, timestamp), late.event(false, timestamp)];
                            let sent =
                                unsafe { SendInput(2, pair.as_ptr(), size_of::<INPUT>() as i32) };
                            early_hold.active.set(sent >= 1);
                            late_hold.active.set(sent < 2);
                            assert_eq!(sent, 2);
                            wait_for(|| early.down() && !late.down());
                        }
                        context.key_state(vk)
                    })
                })
            });
            (early_hold.active.get(), result)
        })
        .unwrap_err();
        assert!(
            early_hold.active.get(),
            "the real handoff must occur inside the scan"
        );
        assert_eq!(
            last_input(),
            before,
            "both transitions must present the same last-input timestamp"
        );
        assert_eq!(error, activity::changed());
        early_hold.release();
        assert!(!early_hold.active.get());
        wait_for(|| !early.down() && !late.down());
        backend
            .emitter()
            .verify_takeover_input_state(&probe)
            .unwrap();
    }
}
