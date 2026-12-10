use std::ffi::c_void;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::ptr::null_mut;

use deskweave_platform_api::{
    CleanupOutcome, HeldInput, InputEmitter, NativeInputAction, PlatformError, ProbeDeadline,
    SubmissionOutcome, TargetToken,
};
use windows_sys::Win32::Foundation::{ERROR_NO_TOKEN, GetLastError, HANDLE, HWND};
use windows_sys::Win32::Security::{
    GetSidSubAuthority, GetSidSubAuthorityCount, GetTokenInformation, SECURITY_MAX_SID_SIZE,
    TOKEN_MANDATORY_LABEL, TOKEN_QUERY, TokenIntegrityLevel,
};
use windows_sys::Win32::System::LibraryLoader::{GetModuleHandleW, GetProcAddress};
use windows_sys::Win32::System::RemoteDesktop::{
    WTS_CURRENT_SERVER_HANDLE, WTS_CURRENT_SESSION, WTS_SESSIONSTATE_UNLOCK, WTSActive,
    WTSFreeMemory, WTSINFOEXW, WTSQuerySessionInformationW, WTSSessionInfoEx,
};
use windows_sys::Win32::System::StationsAndDesktops::{
    DESKTOP_HOOKCONTROL, DESKTOP_JOURNALRECORD, GetThreadDesktop, GetUserObjectInformationW,
    SetThreadDesktop, UOI_IO,
};
use windows_sys::Win32::System::Threading::{
    GetCurrentProcess, GetCurrentProcessId, GetCurrentThread, GetCurrentThreadId, OpenProcess,
    OpenProcessToken, OpenThreadToken, PROCESS_QUERY_LIMITED_INFORMATION,
};
use windows_sys::Win32::System::WindowsProgramming::PUBLIC_OBJECT_BASIC_INFORMATION;
use windows_sys::Win32::UI::Input::KeyboardAndMouse::GetAsyncKeyState;
use windows_sys::Win32::UI::WindowsAndMessaging::{GetForegroundWindow, GetWindowThreadProcessId};

use super::{WindowsBackend, user_object_name};

mod activity;
#[cfg(test)]
mod live_tests;

impl InputEmitter for WindowsBackend {
    fn submit_event(
        &self,
        token: &TargetToken,
        action: &NativeInputAction,
    ) -> Result<SubmissionOutcome, PlatformError> {
        self.ports.submit_event(token, action)
    }

    fn release_held(&self, held: &[HeldInput]) -> Result<CleanupOutcome, PlatformError> {
        // All Windows releases return synchronously through this boundary.
        let mut revision = self
            .release_revision
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        *revision = revision.saturating_add(1);
        self.ports.release_held(held)
    }

    fn verify_takeover_input_state(&self, probe: &ProbeDeadline) -> Result<(), PlatformError> {
        probe.check()?;
        let desktop = unsafe { GetThreadDesktop(GetCurrentThreadId()) };
        require_input_desktop(desktop)?;
        // A fresh, non-impersonating worker must never gain the caller's missing rights.
        let mut token = null_mut();
        if unsafe { OpenThreadToken(GetCurrentThread(), TOKEN_QUERY, 1, &raw mut token) } != 0 {
            drop(unsafe { OwnedHandle::from_raw_handle(token) });
            return Err(denied());
        }
        if unsafe { GetLastError() } != ERROR_NO_TOKEN {
            return Err(denied());
        }
        // The caller lends its exact desktop handle until this one-shot worker exits.
        // Its lifetime bounds both hooks even if an explicit Unhook fails.
        let desktop = desktop.addr();
        std::thread::scope(|scope| {
            std::thread::Builder::new()
                .name("deskweave-takeover".into())
                .spawn_scoped(scope, move || {
                    if unsafe { SetThreadDesktop(desktop as HANDLE) } == 0 {
                        return Err(unavailable());
                    }
                    self.verify_with(probe, InputContext::read, |context, probe| {
                        activity::observe(probe, |check| {
                            scan_keys(context, probe, check, InputContext::key_state)
                        })
                    })
                })
                .map_err(|_| unavailable())?
                .join()
                .map_err(|_| unavailable())?
        })
    }
}

impl WindowsBackend {
    fn idle_release_revision(&self) -> Result<u64, PlatformError> {
        self.release_revision
            .try_lock()
            .ok()
            .map(|revision| *revision)
            .filter(|revision| *revision < u64::MAX)
            .ok_or_else(|| {
                PlatformError::new("RESOURCE_DENIED", "无法确认 Windows 原生输入释放已结束。")
            })
    }

    fn verify_with<T: PartialEq>(
        &self,
        probe: &ProbeDeadline,
        mut context: impl FnMut() -> Result<T, PlatformError>,
        scan: impl FnOnce(&T, &ProbeDeadline) -> Result<(), PlatformError>,
    ) -> Result<(), PlatformError> {
        probe.check()?;
        let release_revision = self.idle_release_revision()?;
        let before = context()?;
        scan(&before, probe)?;
        let after = context()?;
        probe.check()?;
        if after != before {
            return Err(PlatformError::session_unavailable(
                "人工接管核验期间 Windows 会话、前台窗口或输入发生变化。",
            ));
        }
        if self.idle_release_revision()? != release_revision {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "人工接管核验期间 Windows 原生输入释放发生变化。",
            ));
        }
        Ok(())
    }
}

fn scan_keys<T>(
    context: &T,
    probe: &ProbeDeadline,
    check_activity: &mut dyn FnMut() -> Result<(), PlatformError>,
    mut key_state: impl FnMut(&T, i32) -> Result<i16, PlatformError>,
) -> Result<(), PlatformError> {
    // Includes physical L/R/M/X1/X2 buttons and both sides of each modifier.
    // Only the sign bit describes a current hold.
    for vk in 1..=0xfe {
        probe.check()?;
        check_activity()?;
        if key_state(context, vk)? < 0 {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "Windows 输入桌面仍有按键或鼠标按钮按下。",
            ));
        }
    }
    check_activity()
}

fn unavailable() -> PlatformError {
    PlatformError::session_unavailable("无法核验当前 Windows 会话的活动输入桌面与前台窗口。")
}

fn denied() -> PlatformError {
    PlatformError::new(
        "RESOURCE_DENIED",
        "当前 Agent 无法核验 Windows 前台窗口的输入状态。",
    )
}

#[derive(PartialEq)]
struct InputContext {
    session_id: u32,
    connect_time: i64,
    desktop: HANDLE,
    foreground: HWND,
    thread: u32,
    process: u32,
}

impl InputContext {
    fn require_foreground(&self) -> Result<(), PlatformError> {
        if unsafe { GetForegroundWindow() } != self.foreground {
            return Err(unavailable());
        }
        require_input_desktop(self.desktop)
    }

    fn key_state(&self, vk: i32) -> Result<i16, PlatformError> {
        self.require_foreground()?;
        let state = unsafe { GetAsyncKeyState(vk) };
        self.require_foreground()?;
        Ok(state)
    }

    fn read() -> Result<Self, PlatformError> {
        let (session_id, connect_time) = active_session()?;
        // SAFETY: Both desktop handles below are borrowed from their threads.
        let desktop = unsafe { GetThreadDesktop(GetCurrentThreadId()) };
        require_input_desktop(desktop)?;
        let name = user_object_name(desktop).ok_or_else(unavailable)?;
        if name.eq_ignore_ascii_case("Winlogon") || name.eq_ignore_ascii_case("Screen-saver") {
            return Err(unavailable());
        }
        let foreground = unsafe { GetForegroundWindow() };
        let mut process = 0;
        let thread = unsafe { GetWindowThreadProcessId(foreground, &raw mut process) };
        if foreground.is_null() || thread == 0 || process == 0 {
            return Err(unavailable());
        }
        require_foreground_access(desktop, process)?;
        require_input_desktop(unsafe { GetThreadDesktop(thread) })?;
        if unsafe { GetForegroundWindow() } != foreground {
            return Err(unavailable());
        }
        Ok(Self {
            session_id,
            connect_time,
            desktop,
            foreground,
            thread,
            process,
        })
    }
}

fn active_session() -> Result<(u32, i64), PlatformError> {
    let mut buffer = null_mut();
    let mut length = 0;
    // OpenInputDesktop can still return a desktop for a disconnected session.
    let ok = unsafe {
        WTSQuerySessionInformationW(
            WTS_CURRENT_SERVER_HANDLE,
            WTS_CURRENT_SESSION,
            WTSSessionInfoEx,
            &raw mut buffer,
            &raw mut length,
        )
    };
    if buffer.is_null() {
        return Err(unavailable());
    }
    // SAFETY: The WTS allocation is only read at its reported size and level.
    let active = unsafe {
        let info = buffer.cast::<WTSINFOEXW>();
        let state = if ok != 0 && length as usize >= size_of::<WTSINFOEXW>() && (*info).Level == 1 {
            let data = &(*info).Data.WTSInfoExLevel1;
            (data.SessionId != 0
                && data.SessionState == WTSActive
                && data.SessionFlags == WTS_SESSIONSTATE_UNLOCK as i32)
                .then_some((data.SessionId, data.ConnectTime))
        } else {
            None
        };
        WTSFreeMemory(buffer.cast());
        state
    };
    active.ok_or_else(unavailable)
}

fn require_input_desktop(desktop: HANDLE) -> Result<(), PlatformError> {
    let mut receives_input = 0_i32;
    let mut length = 0;
    if desktop.is_null()
        || unsafe {
            GetUserObjectInformationW(
                desktop,
                UOI_IO,
                (&raw mut receives_input).cast(),
                size_of::<i32>() as u32,
                &raw mut length,
            )
        } == 0
        || length != size_of::<i32>() as u32
        || receives_input == 0
    {
        return Err(unavailable());
    }
    Ok(())
}

fn granted_access(desktop: HANDLE) -> Result<u32, PlatformError> {
    type QueryObject = unsafe extern "system" fn(HANDLE, i32, *mut c_void, u32, *mut u32) -> i32;
    // NtQueryObject(ObjectBasicInformation) is the SDK's handle access-mask query.
    // Resolve the documented entry point at runtime as required by winternl.h.
    let module = unsafe { GetModuleHandleW(windows_sys::w!("ntdll.dll")) };
    if module.is_null() {
        return Err(denied());
    }
    let address =
        unsafe { GetProcAddress(module, c"NtQueryObject".as_ptr().cast()) }.ok_or_else(denied)?;
    let query = unsafe {
        std::mem::transmute::<unsafe extern "system" fn() -> isize, QueryObject>(address)
    };
    let mut info = PUBLIC_OBJECT_BASIC_INFORMATION::default();
    let mut length = 0;
    if unsafe {
        query(
            desktop,
            0,
            (&raw mut info).cast(),
            size_of_val(&info) as u32,
            &raw mut length,
        )
    } < 0
        || length as usize != size_of_val(&info)
    {
        return Err(denied());
    }
    Ok(info.GrantedAccess)
}

fn require_foreground_access(desktop: HANDLE, process: u32) -> Result<(), PlatformError> {
    if process == unsafe { GetCurrentProcessId() } {
        return Ok(());
    }
    // Zero from GetAsyncKeyState also means inaccessible. Check the rights
    // of the assigned handle (a separately opened handle could have more).
    if granted_access(desktop)? & (DESKTOP_HOOKCONTROL | DESKTOP_JOURNALRECORD) == 0 {
        return Err(denied());
    }
    let raw = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, process) };
    if raw.is_null() {
        return Err(denied());
    }
    let foreground_process = unsafe { OwnedHandle::from_raw_handle(raw) };
    if integrity_level(foreground_process.as_raw_handle())?
        > integrity_level(unsafe { GetCurrentProcess() })?
    {
        return Err(denied());
    }
    Ok(())
}

fn integrity_level(process: HANDLE) -> Result<u32, PlatformError> {
    let mut token = null_mut();
    if unsafe { OpenProcessToken(process, TOKEN_QUERY, &raw mut token) } == 0 {
        return Err(denied());
    }
    let token = unsafe { OwnedHandle::from_raw_handle(token) };
    #[repr(C)]
    #[derive(Default)]
    struct Label {
        label: TOKEN_MANDATORY_LABEL,
        sid_space: [u32; SECURITY_MAX_SID_SIZE as usize / size_of::<u32>()],
    }
    let mut data = Label::default();
    let mut length = 0;
    // SAFETY: The aligned buffer fits the native label and the maximum-size SID.
    if unsafe {
        GetTokenInformation(
            token.as_raw_handle(),
            TokenIntegrityLevel,
            (&raw mut data).cast(),
            size_of_val(&data) as u32,
            &raw mut length,
        )
    } == 0
    {
        return Err(denied());
    }
    let sid = data.label.Label.Sid;
    // TokenIntegrityLevel returns a mandatory label SID; its last RID gives the integrity level.
    if sid.is_null() {
        return Err(denied());
    }
    let count = unsafe { *GetSidSubAuthorityCount(sid) };
    let index = count.checked_sub(1).ok_or_else(denied)?;
    Ok(unsafe { *GetSidSubAuthority(sid, u32::from(index)) })
}

#[cfg(test)]
mod tests {
    use super::*;
    use deskweave_platform_api::{DesktopSession, ProbeCancel};
    use std::time::Instant;
    use windows_sys::Win32::System::StationsAndDesktops::{
        CloseDesktop, CreateDesktopW, DESKTOP_CREATEWINDOW, DESKTOP_READOBJECTS,
    };

    fn verify_synthetic<T: PartialEq>(
        backend: &WindowsBackend,
        probe: &ProbeDeadline,
        context: impl FnMut() -> Result<T, PlatformError>,
        key_state: impl FnMut(&T, i32) -> Result<i16, PlatformError>,
    ) -> Result<(), PlatformError> {
        backend.verify_with(probe, context, |ctx, probe| {
            scan_keys(ctx, probe, &mut || Ok(()), key_state)
        })
    }

    #[test]
    fn verifies_only_the_down_bit_across_the_virtual_keyboard_and_physical_mouse() {
        let backend = WindowsBackend::detect();
        let probe = ProbeDeadline::unlimited();
        let mut seen = Vec::new();
        verify_synthetic(
            &backend,
            &probe,
            || Ok(1),
            |_, vk| {
                seen.push(vk);
                Ok(1) // A past press of a released key.
            },
        )
        .unwrap();
        assert_eq!(seen, (1..=0xfe).collect::<Vec<_>>());
        for held in [0x01, 0x02, 0x04, 0x05, 0x06, 0x14, 0x41, 0xa3, 0xfe] {
            let error = verify_synthetic(
                &backend,
                &probe,
                || Ok(1),
                |_, vk| Ok(if vk == held { i16::MIN } else { 0 }),
            )
            .unwrap_err();
            assert_eq!(error.code, "RESOURCE_DENIED");
        }
    }

    #[test]
    fn refuses_a_changed_context_an_active_release_and_a_release_during_sampling() {
        let backend = WindowsBackend::detect();
        let probe = ProbeDeadline::unlimited();
        let mut context = 1;
        let stale = verify_synthetic(
            &backend,
            &probe,
            || {
                context += 1;
                Ok(context)
            },
            |_, _| Ok(0),
        );
        assert_eq!(stale.unwrap_err().code, "SESSION_UNAVAILABLE");

        let release = backend.release_revision.lock().unwrap();
        let busy = verify_synthetic(
            &backend,
            &probe,
            || -> Result<(), PlatformError> { panic!("busy release must stop the probe") },
            |_, _| Ok(0),
        );
        assert_eq!(busy.unwrap_err().code, "RESOURCE_DENIED");
        drop(release);

        let changed = verify_synthetic(
            &backend,
            &probe,
            || Ok(()),
            |_, vk| {
                if vk == 7 {
                    let result = backend.emitter().release_held(&[HeldInput::Key {
                        key: "ShiftLeft".into(),
                    }]);
                    assert_eq!(result.unwrap_err().code, "CAPABILITY_NOT_IMPLEMENTED");
                }
                Ok(0)
            },
        );
        assert_eq!(changed.unwrap_err().code, "RESOURCE_DENIED");
        verify_synthetic(&backend, &probe, || Ok(()), |_, _| Ok(0)).unwrap();
    }

    #[test]
    fn checks_deadline_and_cancellation_without_accepting_a_partial_scan() {
        let backend = WindowsBackend::detect();
        let expired = ProbeDeadline::new(Some(Instant::now()), None);
        let error = backend
            .emitter()
            .verify_takeover_input_state(&expired)
            .unwrap_err();
        assert_eq!(error.code, "DEADLINE_EXCEEDED");

        let cancel = ProbeCancel::new();
        let probe = ProbeDeadline::new(None, Some(cancel.clone()));
        let error = verify_synthetic(
            &backend,
            &probe,
            || Ok(()),
            |_, vk| {
                if vk == 0x20 {
                    cancel.cancel();
                }
                Ok(0)
            },
        )
        .unwrap_err();
        assert_eq!(error.code, "SESSION_UNAVAILABLE");
    }

    #[test]
    fn foreground_access_rejects_restricted_desktop_rights_and_a_lower_integrity_process() {
        let output = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "takeover::tests::check_cross_process_access_in_disposable_child",
                "--ignored",
                "--nocapture",
            ])
            .env(
                "DESKWEAVE_TAKEOVER_TEST_PARENT",
                std::process::id().to_string(),
            )
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(String::from_utf8_lossy(&output.stdout).contains("1 passed"));
    }

    #[test]
    #[ignore = "starts only as a disposable child of the cross-process access test"]
    fn check_cross_process_access_in_disposable_child() {
        use windows_sys::Win32::Security::{
            CreateWellKnownSid, SetTokenInformation, TOKEN_ADJUST_DEFAULT, WinLowLabelSid,
        };
        use windows_sys::Win32::System::StationsAndDesktops::OpenDesktopW;
        let parent: u32 = std::env::var("DESKWEAVE_TAKEOVER_TEST_PARENT")
            .unwrap()
            .parse()
            .unwrap();
        let desktop = unsafe { GetThreadDesktop(GetCurrentThreadId()) };
        let parent_raw = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, parent) };
        assert!(!parent_raw.is_null());
        let parent_process = unsafe { OwnedHandle::from_raw_handle(parent_raw) };
        let normal_level = integrity_level(parent_process.as_raw_handle()).unwrap();
        assert_eq!(
            normal_level,
            integrity_level(unsafe { GetCurrentProcess() }).unwrap()
        );
        require_foreground_access(desktop, parent).unwrap();
        let foreground = std::env::var("DESKWEAVE_TAKEOVER_TEST_WINDOW")
            .ok()
            .map(|v| v.parse::<usize>().unwrap() as HWND);
        if let Some(window) = foreground {
            let context = InputContext::read().unwrap();
            assert_eq!(context.foreground, window);
            assert_eq!(context.process, parent);
        }

        let name: Vec<_> = user_object_name(desktop)
            .unwrap()
            .encode_utf16()
            .chain(Some(0))
            .collect();
        let limited = unsafe { OpenDesktopW(name.as_ptr(), 0, 0, DESKTOP_READOBJECTS) };
        assert!(!limited.is_null());
        let insufficient = require_foreground_access(limited, parent);
        unsafe { CloseDesktop(limited) };
        assert_eq!(insufficient.unwrap_err().code, "RESOURCE_DENIED");

        let mut token = null_mut();
        assert_ne!(
            unsafe {
                OpenProcessToken(
                    GetCurrentProcess(),
                    TOKEN_QUERY | TOKEN_ADJUST_DEFAULT,
                    &raw mut token,
                )
            },
            0
        );
        let token = unsafe { OwnedHandle::from_raw_handle(token) };
        #[repr(C)]
        #[derive(Default)]
        struct LowLabel {
            header: TOKEN_MANDATORY_LABEL,
            sid: [u32; SECURITY_MAX_SID_SIZE as usize / size_of::<u32>()],
        }
        let mut label = LowLabel::default();
        let mut length = size_of_val(&label.sid) as u32;
        assert_ne!(
            unsafe {
                CreateWellKnownSid(
                    WinLowLabelSid,
                    null_mut(),
                    label.sid.as_mut_ptr().cast(),
                    &raw mut length,
                )
            },
            0
        );
        label.header.Label.Sid = label.sid.as_mut_ptr().cast();
        label.header.Label.Attributes = 0x20; // SE_GROUP_INTEGRITY.
        assert_ne!(
            unsafe {
                SetTokenInformation(
                    token.as_raw_handle(),
                    TokenIntegrityLevel,
                    (&raw const label).cast(),
                    size_of_val(&label) as u32,
                )
            },
            0
        );
        assert!(integrity_level(unsafe { GetCurrentProcess() }).unwrap() < normal_level);
        assert_eq!(
            require_foreground_access(desktop, parent).unwrap_err().code,
            "RESOURCE_DENIED"
        );
        if let Some(window) = foreground {
            assert_eq!(unsafe { GetForegroundWindow() }, window);
            assert_eq!(InputContext::read().err().unwrap().code, "RESOURCE_DENIED");
            let result = WindowsBackend::detect()
                .emitter()
                .verify_takeover_input_state(&ProbeDeadline::unlimited());
            assert_eq!(result.unwrap_err().code, "RESOURCE_DENIED");
        }
    }

    #[test]
    fn refuses_a_private_non_input_desktop_and_reads_its_actual_handle_rights() {
        // Assign only this worker to a fresh desktop. It never becomes the input desktop.
        let (desktop, assigned, actual_rights, outcome) = std::thread::spawn(|| {
            let name: Vec<_> = format!(
                "DeskWeaveTakeoverTest-{}-{}\0",
                std::process::id(),
                unsafe { GetCurrentThreadId() }
            )
            .encode_utf16()
            .collect();
            let desktop = unsafe {
                CreateDesktopW(
                    name.as_ptr(),
                    std::ptr::null(),
                    std::ptr::null(),
                    0,
                    DESKTOP_CREATEWINDOW | DESKTOP_READOBJECTS,
                    std::ptr::null(),
                )
            };
            assert!(!desktop.is_null(), "{}", std::io::Error::last_os_error());
            let assigned = unsafe { SetThreadDesktop(desktop) } != 0;
            let rights = granted_access(desktop);
            let outcome = assigned.then(|| {
                WindowsBackend::detect()
                    .emitter()
                    .verify_takeover_input_state(&ProbeDeadline::unlimited())
            });
            (desktop.addr(), assigned, rights, outcome)
        })
        .join()
        .unwrap();
        // The worker has exited, so its assigned user object can now be closed.
        assert_ne!(unsafe { CloseDesktop(desktop as HANDLE) }, 0);
        assert!(assigned);
        let actual_rights = actual_rights.unwrap();
        assert_eq!(actual_rights & DESKTOP_READOBJECTS, DESKTOP_READOBJECTS);
        assert_eq!(
            actual_rights & (DESKTOP_HOOKCONTROL | DESKTOP_JOURNALRECORD),
            0
        );
        assert_eq!(outcome.unwrap().unwrap_err().code, "SESSION_UNAVAILABLE");
    }
}
