//! Read-only Quartz display observations on a dedicated run loop.

use std::ffi::{c_char, c_void};
use std::ptr;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::Duration;

use deskweave_platform_api::{DisplayTopology, LayoutRect, PlatformError, ProbeDeadline};

use super::{Geometry, RawDisplay, Tracker, invalid_geometry};

#[repr(C)]
#[derive(Clone, Copy)]
struct Point {
    x: f64,
    y: f64,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct Size {
    width: f64,
    height: f64,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct Rect {
    origin: Point,
    size: Size,
}

type Callback = unsafe extern "C" fn(u32, u32, *mut c_void);

#[link(name = "CoreGraphics", kind = "framework")]
unsafe extern "C" {
    fn CGDisplayRegisterReconfigurationCallback(callback: Callback, context: *mut c_void) -> i32;
    fn CGDisplayRemoveReconfigurationCallback(callback: Callback, context: *mut c_void) -> i32;
    fn CGGetOnlineDisplayList(max: u32, displays: *mut u32, count: *mut u32) -> i32;
    fn CGDisplayIsActive(display: u32) -> u32;
    fn CGDisplayIsMain(display: u32) -> u32;
    fn CGDisplayMirrorsDisplay(display: u32) -> u32;
    fn CGDisplayBounds(display: u32) -> Rect;
    fn CGDisplayRotation(display: u32) -> f64;
    fn CGDisplayCopyDisplayMode(display: u32) -> *const c_void;
    fn CGDisplayModeGetWidth(mode: *const c_void) -> usize;
    fn CGDisplayModeGetHeight(mode: *const c_void) -> usize;
    fn CGDisplayModeGetPixelWidth(mode: *const c_void) -> usize;
    fn CGDisplayModeGetPixelHeight(mode: *const c_void) -> usize;
}

#[link(name = "ColorSync", kind = "framework")]
unsafe extern "C" {
    fn CGDisplayCreateUUIDFromDisplayID(display: u32) -> *const c_void;
}

#[link(name = "CoreFoundation", kind = "framework")]
unsafe extern "C" {
    static kCFRunLoopDefaultMode: *const c_void;
    fn CFRelease(value: *const c_void);
    fn CFUUIDCreateString(allocator: *const c_void, uuid: *const c_void) -> *const c_void;
    fn CFStringGetCString(
        string: *const c_void,
        buffer: *mut c_char,
        size: isize,
        encoding: u32,
    ) -> u8;
    fn CFRunLoopRunInMode(mode: *const c_void, seconds: f64, return_after_source: u8) -> i32;
}

#[link(name = "Security", kind = "framework")]
unsafe extern "C" {
    fn SessionGetInfo(session: u32, actual: *mut u32, attributes: *mut u32) -> i32;
}

const BEGIN_CONFIGURATION: u32 = 1;
const CALLER_SECURITY_SESSION: u32 = u32::MAX;
const UTF8: u32 = 0x0800_0100;

fn changed() -> PlatformError {
    PlatformError::new(
        "DISPLAY_TOPOLOGY_CHANGED",
        "macOS 显示配置或登录会话已变化。",
    )
}

fn unavailable() -> PlatformError {
    PlatformError::session_unavailable("当前 macOS 控制台会话不可用。")
}

struct WatchState {
    revision: AtomicU64,
    configuring: AtomicBool,
    stop: AtomicBool,
    ready: Mutex<Option<bool>>,
    ready_cv: Arc<Condvar>,
}

unsafe extern "C" fn reconfigured(_display: u32, flags: u32, context: *mut c_void) {
    // The worker owns the Arc until the callback has been unregistered.
    let state = unsafe { &*context.cast::<WatchState>() };
    if flags & BEGIN_CONFIGURATION != 0 {
        state.configuring.store(true, Ordering::SeqCst);
    }
    let _ = state
        .revision
        .try_update(Ordering::SeqCst, Ordering::SeqCst, |n| {
            Some(n.saturating_add(1))
        });
    if flags & BEGIN_CONFIGURATION == 0 {
        // Quartz reports current state after the first post-configuration callback.
        state.configuring.store(false, Ordering::SeqCst);
    }
}

pub(super) struct Watch {
    state: Arc<WatchState>,
    session: Arc<crate::emergency::SessionWatch>,
    session_revision: Mutex<u64>,
}

impl Watch {
    pub(super) fn start() -> Result<Self, PlatformError> {
        let state = Arc::new(WatchState {
            revision: AtomicU64::new(1),
            configuring: AtomicBool::new(false),
            stop: AtomicBool::new(false),
            ready: Mutex::new(None),
            ready_cv: Arc::new(Condvar::new()),
        });
        let session = crate::emergency::SessionWatch::shared()?;
        let worker = Arc::clone(&state);
        thread::Builder::new()
            .name("deskweave-macos-display-watch".to_owned())
            .spawn(move || {
                let context = Arc::as_ptr(&worker).cast_mut().cast::<c_void>();
                // Registration and removal occur on the same run-loop thread.
                let registered =
                    unsafe { CGDisplayRegisterReconfigurationCallback(reconfigured, context) } == 0;
                *worker
                    .ready
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(registered);
                worker.ready_cv.notify_all();
                if registered {
                    while !worker.stop.load(Ordering::Acquire) {
                        let start = std::time::Instant::now();
                        unsafe { CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.05, 0) };
                        // A run loop without sources returns immediately.
                        if let Some(rest) = Duration::from_millis(50).checked_sub(start.elapsed()) {
                            thread::sleep(rest);
                        }
                    }
                    // Retain the callback context until Quartz confirms removal.
                    while unsafe { CGDisplayRemoveReconfigurationCallback(reconfigured, context) }
                        != 0
                    {
                        unsafe { CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.05, 0) };
                        thread::sleep(Duration::from_millis(50));
                    }
                }
            })
            .map_err(|_| PlatformError::new("INTERNAL_ERROR", "无法启动 macOS 显示配置监听。"))?;
        Ok(Self {
            state,
            session,
            session_revision: Mutex::new(0),
        })
    }

    fn revision(&self, probe: &ProbeDeadline) -> Result<u64, PlatformError> {
        let ready = self
            .state
            .ready
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let ready = probe
            .wait_while(&self.state.ready_cv, ready, |ready| ready.is_none())
            .map_err(|(_, error)| error)?;
        if *ready != Some(true) {
            return Err(PlatformError::capability_not_implemented(
                "无法注册 macOS 显示配置监听。",
            ));
        }
        let session_revision = self.session.fence(probe)?;
        let mut seen = self
            .session_revision
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if session_revision < *seen || session_revision == u64::MAX {
            return Err(changed());
        }
        if session_revision != *seen {
            *seen = session_revision;
            let _ = self
                .state
                .revision
                .try_update(Ordering::SeqCst, Ordering::SeqCst, |n| {
                    Some(n.saturating_add(1))
                });
        }
        drop(seen);
        if self.state.configuring.load(Ordering::SeqCst) {
            return Err(changed());
        }
        let revision = self.state.revision.load(Ordering::SeqCst);
        if revision == u64::MAX {
            return Err(changed());
        }
        probe.check()?;
        Ok(revision)
    }
}

impl Drop for Watch {
    fn drop(&mut self) {
        // The worker unregisters before releasing its Arc. No caller waits on a
        // potentially blocked WindowServer call during backend shutdown.
        self.state.stop.store(true, Ordering::Release);
    }
}

fn session(probe: &ProbeDeadline) -> Result<u32, PlatformError> {
    probe.check()?;
    let mut id = 0;
    let status = unsafe { SessionGetInfo(CALLER_SECURITY_SESSION, &mut id, ptr::null_mut()) };
    probe.check()?;
    if status != 0 || id == 0 || id == CALLER_SECURITY_SESSION {
        return Err(unavailable());
    }
    Ok(id)
}

fn uuid(display: u32) -> Result<String, PlatformError> {
    let uuid = unsafe { CGDisplayCreateUUIDFromDisplayID(display) };
    if uuid.is_null() {
        return Err(invalid_geometry());
    }
    let string = unsafe { CFUUIDCreateString(ptr::null(), uuid) };
    unsafe { CFRelease(uuid) };
    if string.is_null() {
        return Err(invalid_geometry());
    }
    let mut bytes = [0_i8; 64];
    let ok = unsafe { CFStringGetCString(string, bytes.as_mut_ptr(), bytes.len() as isize, UTF8) };
    unsafe { CFRelease(string) };
    if ok == 0 {
        return Err(invalid_geometry());
    }
    let bytes: Vec<u8> = bytes
        .iter()
        .take_while(|b| **b != 0)
        .map(|b| *b as u8)
        .collect();
    String::from_utf8(bytes).map_err(|_| invalid_geometry())
}

fn geometry(display: u32, probe: &ProbeDeadline) -> Result<Geometry, PlatformError> {
    probe.check()?;
    let bounds = unsafe { CGDisplayBounds(display) };
    probe.check()?;
    let mode = unsafe { CGDisplayCopyDisplayMode(display) };
    if mode.is_null() {
        return Err(invalid_geometry());
    }
    // The copy is always released before checking cancellation.
    let result = unsafe {
        let dimensions = (
            CGDisplayModeGetWidth(mode),
            CGDisplayModeGetHeight(mode),
            CGDisplayModeGetPixelWidth(mode),
            CGDisplayModeGetPixelHeight(mode),
        );
        CFRelease(mode);
        dimensions
    };
    probe.check()?;
    let rotation = unsafe { CGDisplayRotation(display) };
    probe.check()?;
    Ok(Geometry {
        bounds: LayoutRect {
            x: bounds.origin.x,
            y: bounds.origin.y,
            width: bounds.size.width,
            height: bounds.size.height,
        },
        mode_width: result.0,
        mode_height: result.1,
        pixel_width: result.2,
        pixel_height: result.3,
        rotation,
    })
}

fn displays(probe: &ProbeDeadline) -> Result<Vec<RawDisplay>, PlatformError> {
    let mut ids = [0_u32; 65];
    let mut count = 0;
    probe.check()?;
    let status = unsafe { CGGetOnlineDisplayList(ids.len() as u32, ids.as_mut_ptr(), &mut count) };
    probe.check()?;
    let listed = super::online_display_ids(status, count, &ids)?;
    let mut active = Vec::new();
    for &id in listed {
        probe.check()?;
        let mirror = unsafe { CGDisplayMirrorsDisplay(id) };
        let is_active = unsafe { CGDisplayIsActive(id) } != 0;
        if is_active || mirror != 0 {
            active.push((id, mirror));
        }
    }
    let mut result = Vec::with_capacity(active.len());
    for (id, mirror) in &active {
        probe.check()?;
        let id_string = uuid(*id)?;
        let mirror_of = if *mirror == 0 {
            None
        } else {
            Some(uuid(*mirror)?)
        };
        let primary = unsafe { CGDisplayIsMain(*id) } != 0;
        let geometry = if mirror_of.is_none() {
            Some(geometry(*id, probe)?)
        } else {
            None
        };
        result.push(RawDisplay {
            id: id_string,
            mirror_of,
            primary,
            geometry,
        });
    }
    probe.check()?;
    Ok(result)
}

impl Tracker {
    pub(crate) fn read(&self, probe: &ProbeDeadline) -> Result<DisplayTopology, PlatformError> {
        self.read_observation(probe, |expected, current| {
            let watch = self
                .watch
                .get_or_init(Watch::start)
                .as_ref()
                .map_err(Clone::clone)?;
            let session_before = session(probe)?;
            let revision = watch.revision(probe)?;
            if let Some((topology, fence)) = self.cached(expected, session_before, revision)? {
                *current = fence;
                if revision != watch.revision(probe)? || session_before != session(probe)? {
                    return Err(changed());
                }
                return Ok(Some(topology));
            }
            let raw = displays(probe)?;
            if revision != watch.revision(probe)? || session_before != session(probe)? {
                return Err(changed());
            }
            let topology = if raw.is_empty() {
                None
            } else {
                let topology = self.observe(expected, session_before, revision, raw)?;
                *current = expected.saturating_add(1);
                Some(topology)
            };
            if revision != watch.revision(probe)? {
                return Err(changed());
            }
            Ok(topology)
        })
    }
}
