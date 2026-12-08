fn main() {
    #[cfg(target_os = "macos")]
    if std::env::var("DESKWEAVE_MACOS_HOTKEY_TEST").as_deref() == Ok("ci") {
        macos::run();
    }
}

#[cfg(target_os = "macos")]
mod macos {
    use std::cell::Cell;
    use std::ffi::c_void;
    use std::ptr::null_mut;
    use std::sync::Arc;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::time::{Duration, Instant};

    use deskweave_platform_api::{
        DesktopSession, EmergencyHotkey, EmergencyHotkeyEvent, EmergencyState, PlatformOs,
    };
    use deskweave_platform_macos::MacOsBackend;

    const KEYBOARD_CLASS: u32 = u32::from_be_bytes(*b"keyb");
    const HOTKEY_PRESSED: u32 = 5;
    const HOTKEY_RELEASED: u32 = 6;
    const DIRECT_OBJECT: u32 = u32::from_be_bytes(*b"----");
    const HOTKEY_ID_TYPE: u32 = u32::from_be_bytes(*b"hkid");
    const POST_TARGET: u32 = u32::from_be_bytes(*b"ptrg");
    const EVENT_TARGET_TYPE: u32 = u32::from_be_bytes(*b"etrg");
    const STANDARD_PRIORITY: i16 = 1;

    #[repr(C)]
    struct HotkeyId {
        signature: u32,
        id: u32,
    }

    #[link(name = "Carbon", kind = "framework")]
    unsafe extern "C" {
        fn CreateEvent(
            allocator: *mut c_void,
            class: u32,
            kind: u32,
            time: f64,
            attributes: u32,
            event: *mut *mut c_void,
        ) -> i32;
        fn GetCurrentEventTime() -> f64;
        fn GetApplicationEventTarget() -> *mut c_void;
        fn GetMainEventQueue() -> *mut c_void;
        fn SetEventParameter(
            event: *mut c_void,
            name: u32,
            kind: u32,
            size: usize,
            data: *const c_void,
        ) -> i32;
        fn PostEventToQueue(queue: *mut c_void, event: *mut c_void, priority: i16) -> i32;
        fn ReleaseEvent(event: *mut c_void);
    }

    fn post_hotkey(kind: u32, id: u32) -> Result<(), i32> {
        // The Agent's first registration uses signature DsWE and ID 1.
        let hotkey = HotkeyId {
            signature: u32::from_be_bytes(*b"DsWE"),
            id,
        };
        let mut event = null_mut();
        // SAFETY: This test runs on the main thread and posts only to its own application queue.
        unsafe {
            let created = CreateEvent(
                null_mut(),
                KEYBOARD_CLASS,
                kind,
                GetCurrentEventTime(),
                0,
                &raw mut event,
            );
            if created != 0 {
                return Err(created);
            }
            let target = GetApplicationEventTarget();
            let direct_object = SetEventParameter(
                event,
                DIRECT_OBJECT,
                HOTKEY_ID_TYPE,
                size_of::<HotkeyId>(),
                (&raw const hotkey).cast(),
            );
            let result = if direct_object == 0 {
                let destination = SetEventParameter(
                    event,
                    POST_TARGET,
                    EVENT_TARGET_TYPE,
                    size_of::<*mut c_void>(),
                    (&raw const target).cast(),
                );
                if destination == 0 {
                    PostEventToQueue(GetMainEventQueue(), event, STANDARD_PRIORITY)
                } else {
                    destination
                }
            } else {
                direct_object
            };
            // On success, the queue owns its own reference to the event.
            ReleaseEvent(event);
            if result != 0 {
                return Err(result);
            }
        }
        Ok(())
    }

    pub(super) fn run() {
        let desktop = Arc::new(MacOsBackend::detect());
        let emergency = desktop.emergency();
        let presses = Arc::new(AtomicUsize::new(0));
        let observed = Arc::clone(&presses);
        let listener_desktop = Arc::clone(&desktop);
        let mut listener = emergency
            .listen_for_hotkey(
                &EmergencyHotkey::default_for(PlatformOs::Macos),
                Box::new(move |event| {
                    if event == EmergencyHotkeyEvent::Pressed {
                        listener_desktop.emergency().trigger_lock().unwrap();
                        observed.fetch_add(1, Ordering::Relaxed);
                    }
                }),
            )
            .expect("could not start the native macOS hotkey listener");

        let deadline = Instant::now() + Duration::from_secs(5);
        let post_registered_at = Cell::new(None);
        let registered_event_posted = Cell::new(false);
        listener.run_until(&|| {
            let now = Instant::now();
            let observed = presses.load(Ordering::Relaxed);
            if registered_event_posted.get() {
                return observed > 0 || now >= deadline;
            }
            assert_eq!(observed, 0, "AppKit dispatched the unregistered hotkey");
            if now >= deadline {
                return true;
            }
            match post_registered_at.get() {
                None if emergency.require_hotkey().is_ok() => {
                    post_hotkey(HOTKEY_PRESSED, 0).expect("could not post an unregistered hotkey");
                    post_registered_at.set(Some(now + Duration::from_millis(200)));
                }
                Some(at) if now >= at => {
                    post_hotkey(HOTKEY_PRESSED, 1).expect("could not post the registered hotkey");
                    post_hotkey(HOTKEY_RELEASED, 1).expect("could not post the hotkey release");
                    registered_event_posted.set(true);
                }
                _ => {}
            }
            false
        });
        assert!(
            registered_event_posted.get(),
            "the native hotkey did not register in time: {:?}",
            emergency.require_hotkey()
        );
        assert_eq!(
            presses.load(Ordering::Relaxed),
            1,
            "AppKit did not dispatch the registered hotkey"
        );
        assert_eq!(emergency.snapshot().state, EmergencyState::Locked);
        println!(
            "AppKit dispatched the registered macOS emergency hotkey from its native event queue"
        );
    }
}
