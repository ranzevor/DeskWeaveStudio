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
        fn IsEventInQueue(queue: *mut c_void, event: *mut c_void) -> u8;
        fn ReleaseEvent(event: *mut c_void);
    }

    struct QueuedEvent(*mut c_void);

    impl QueuedEvent {
        fn is_pending(&self) -> bool {
            // SAFETY: The test owns a reference to the event and runs on the queue's main thread.
            unsafe { IsEventInQueue(GetMainEventQueue(), self.0) != 0 }
        }
    }

    impl Drop for QueuedEvent {
        fn drop(&mut self) {
            // SAFETY: This releases the reference returned by CreateEvent.
            unsafe { ReleaseEvent(self.0) };
        }
    }

    fn post_hotkey(kind: u32, id: u32) -> Result<QueuedEvent, i32> {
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
            let event = QueuedEvent(event);
            let target = GetApplicationEventTarget();
            let direct_object = SetEventParameter(
                event.0,
                DIRECT_OBJECT,
                HOTKEY_ID_TYPE,
                size_of::<HotkeyId>(),
                (&raw const hotkey).cast(),
            );
            if direct_object != 0 {
                return Err(direct_object);
            }
            let destination = SetEventParameter(
                event.0,
                POST_TARGET,
                EVENT_TARGET_TYPE,
                size_of::<*mut c_void>(),
                (&raw const target).cast(),
            );
            if destination != 0 {
                return Err(destination);
            }
            let result = PostEventToQueue(GetMainEventQueue(), event.0, STANDARD_PRIORITY);
            // The queue retains a separate reference on success.
            if result == 0 { Ok(event) } else { Err(result) }
        }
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
        listener.run_until(&|| emergency.require_hotkey().is_ok() || Instant::now() >= deadline);
        emergency
            .require_hotkey()
            .expect("the native hotkey did not register in time");

        let unregistered =
            post_hotkey(HOTKEY_PRESSED, 0).expect("could not post an unregistered hotkey");
        assert!(
            unregistered.is_pending(),
            "the unregistered hotkey did not enter the queue"
        );
        let drained = Cell::new(false);
        listener.run_until(&|| {
            if drained.get() || Instant::now() >= deadline {
                return true;
            }
            // Let the listener sample once after AppKit removes the event.
            drained.set(!unregistered.is_pending());
            false
        });
        assert!(
            drained.get(),
            "AppKit did not dequeue the unregistered hotkey"
        );
        assert_eq!(
            presses.load(Ordering::Relaxed),
            0,
            "the listener accepted the unregistered hotkey"
        );

        // Session evidence can expire and cause a new registration before
        // or during dispatch. Drain each candidate before trying the next.
        for id in 1..=64 {
            if Instant::now() >= deadline {
                break;
            }
            let pressed = post_hotkey(HOTKEY_PRESSED, id).expect("could not post a hotkey");
            let released =
                post_hotkey(HOTKEY_RELEASED, id).expect("could not post the hotkey release");
            assert!(
                pressed.is_pending() && released.is_pending(),
                "the hotkey events did not enter the queue"
            );
            let drained = Cell::new(false);
            listener.run_until(&|| {
                if drained.get() || Instant::now() >= deadline {
                    return true;
                }
                // Sample once after both events have left the queue.
                drained.set(!pressed.is_pending() && !released.is_pending());
                false
            });
            assert!(drained.get(), "AppKit did not dequeue the hotkey events");
            if presses.load(Ordering::Relaxed) > 0 {
                break;
            }
        }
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
