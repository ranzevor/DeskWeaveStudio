use std::ffi::c_void;
use std::ptr::NonNull;
use std::sync::{Arc, Condvar, Mutex, OnceLock, Weak};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use deskweave_platform_api::{PlatformError, ProbeCancel, ProbeDeadline};

use super::{
    Availability, DesktopEvents, HotkeySource, PROBE_TIMEOUT, SESSION_EVIDENCE_MAX_AGE,
    session_probe_delay,
};
use crate::NativeProbeExecutor;

const SESSION_AVAILABLE: u32 = 1 << 0;
const SESSION_INTERRUPTED: u32 = 1 << 1;
const HOTKEY_PRESSED: u32 = 1 << 2;
const GRAPHICAL_SESSION: u32 = 1 << 3;

unsafe extern "C" {
    fn dw_macos_hotkey_probe_session() -> u32;
    fn dw_macos_hotkey_open() -> *mut c_void;
    fn dw_macos_hotkey_sample(context: *mut c_void) -> u32;
    fn dw_macos_hotkey_register(context: *mut c_void, id: u32, occupied: *mut bool) -> i32;
    fn dw_macos_hotkey_unregister(context: *mut c_void);
    fn dw_macos_hotkey_dispatch() -> bool;
    fn dw_macos_hotkey_close(context: *mut c_void);
}

fn session_flags() -> u32 {
    // SAFETY: This function only reads the caller's current WindowServer session.
    unsafe { dw_macos_hotkey_probe_session() }
}

pub(super) fn console_is_active() -> bool {
    session_flags() & SESSION_AVAILABLE != 0
}

#[derive(Clone, Copy)]
struct SessionEvidence {
    started: Instant,
    flags: u32,
}

#[derive(Clone, Copy, Default)]
struct SessionObservation {
    sampled: bool,
    evidence: Option<SessionEvidence>,
    loss_revision: u64,
}

impl SessionObservation {
    fn update(&mut self, evidence: Option<SessionEvidence>, published: Instant) {
        let was_available = self
            .evidence
            .is_some_and(|sample| sample.flags & SESSION_AVAILABLE != 0);
        let available = evidence.is_some_and(|sample| sample.flags & SESSION_AVAILABLE != 0);
        // A gap long enough to expire evidence also fences a recovered session.
        let expired = self.evidence.is_some_and(|sample| {
            published.saturating_duration_since(sample.started) >= SESSION_EVIDENCE_MAX_AGE
        });
        if was_available && (!available || expired) {
            self.loss_revision = self.loss_revision.saturating_add(1);
        }
        self.evidence = evidence;
        self.sampled = true;
    }
}

pub(crate) struct SessionWatch {
    observation: Arc<Mutex<SessionObservation>>,
    sampled: Arc<Condvar>,
    cancel: ProbeCancel,
    worker: Option<JoinHandle<()>>,
}

impl SessionWatch {
    pub(crate) fn shared() -> Result<Arc<Self>, PlatformError> {
        // Topology and the emergency listener share one bounded WindowServer probe.
        static SHARED: OnceLock<Mutex<Weak<SessionWatch>>> = OnceLock::new();
        let mut shared = SHARED
            .get_or_init(|| Mutex::new(Weak::new()))
            .lock()
            .unwrap();
        if let Some(watch) = shared.upgrade() {
            return Ok(watch);
        }
        let watch = Arc::new(
            Self::start(NativeProbeExecutor::shared(), session_flags)
                .map_err(|_| PlatformError::new("INTERNAL_ERROR", "无法启动 macOS 会话监听。"))?,
        );
        *shared = Arc::downgrade(&watch);
        Ok(watch)
    }

    pub(crate) fn fence(&self, probe: &ProbeDeadline) -> Result<u64, PlatformError> {
        let observation = self.observation.lock().unwrap();
        let observation = probe
            .wait_while(&self.sampled, observation, |observation| {
                !observation.sampled
            })
            .map_err(|(_, error)| error)?;
        if !observation.evidence.is_some_and(|evidence| {
            evidence.flags & SESSION_AVAILABLE != 0
                && evidence.started.elapsed() < SESSION_EVIDENCE_MAX_AGE
        }) {
            return Err(PlatformError::session_unavailable(
                "当前 macOS 控制台会话不可用。",
            ));
        }
        probe.check()?;
        Ok(observation.loss_revision)
    }

    fn start(
        executor: NativeProbeExecutor,
        read_session: fn() -> u32,
    ) -> Result<Self, Availability> {
        let observation = Arc::new(Mutex::new(SessionObservation::default()));
        let worker_observation = observation.clone();
        let sampled = Arc::new(Condvar::new());
        let worker_sampled = Arc::clone(&sampled);
        let cancel = ProbeCancel::new();
        let worker_cancel = cancel.clone();
        let worker = thread::Builder::new()
            .name("deskweave-macos-hotkey-session".to_owned())
            .spawn(move || {
                while !worker_cancel.is_cancelled() {
                    let started = Instant::now();
                    let budget = ProbeDeadline::new(
                        Some(started + PROBE_TIMEOUT),
                        Some(worker_cancel.clone()),
                    );
                    let evidence = executor
                        .sample_hotkey_session(&budget, read_session)
                        .ok()
                        .map(|flags| SessionEvidence { started, flags });
                    let mut observation = worker_observation.lock().unwrap();
                    observation.update(evidence, Instant::now());
                    drop(observation);
                    worker_sampled.notify_all();
                    let delay = session_probe_delay(started.elapsed());
                    if !delay.is_zero() {
                        thread::park_timeout(delay);
                    }
                }
            })
            .map_err(|_| Availability::ListenerFailed)?;
        Ok(Self {
            observation,
            sampled,
            cancel,
            worker: Some(worker),
        })
    }

    fn snapshot(&self) -> SessionObservation {
        let mut observation = *self.observation.lock().unwrap();
        observation.evidence = observation
            .evidence
            .filter(|evidence| evidence.started.elapsed() < SESSION_EVIDENCE_MAX_AGE);
        observation
    }
}

impl Drop for SessionWatch {
    fn drop(&mut self) {
        self.cancel.cancel();
        if let Some(worker) = self.worker.take() {
            worker.thread().unpark();
            let _ = worker.join();
        }
    }
}

pub(super) struct NativeHotkey {
    context: Option<NonNull<c_void>>,
    session: Arc<SessionWatch>,
    transitions: SessionTransitions,
}

#[derive(Default)]
struct SessionTransitions {
    loss_revision: u64,
    needs_sample_after: Option<Instant>,
}

impl SessionTransitions {
    fn observe(&mut self, flags: u32, session: SessionObservation, now: Instant) -> DesktopEvents {
        let native_interruption = flags & SESSION_INTERRUPTED != 0;
        if native_interruption {
            self.needs_sample_after = Some(now);
        }
        let interrupted = native_interruption || self.loss_revision != session.loss_revision;
        self.loss_revision = session.loss_revision;
        let available_until = session
            .evidence
            .filter(|evidence| {
                flags & SESSION_AVAILABLE != 0
                    && evidence.flags & SESSION_AVAILABLE != 0
                    && self
                        .needs_sample_after
                        .is_none_or(|boundary| evidence.started > boundary)
            })
            .map(|evidence| evidence.started + SESSION_EVIDENCE_MAX_AGE);
        DesktopEvents {
            available_until,
            interrupted,
            pressed: flags & HOTKEY_PRESSED != 0,
        }
    }
}

impl NativeHotkey {
    pub(super) fn open() -> Result<Self, Availability> {
        Ok(Self {
            context: None,
            session: SessionWatch::shared().map_err(|_| Availability::ListenerFailed)?,
            transitions: SessionTransitions::default(),
        })
    }
}

impl HotkeySource for NativeHotkey {
    fn sample(&mut self) -> DesktopEvents {
        let Some(context) = self.context else {
            return DesktopEvents::default();
        };
        // SAFETY: The listener owns this context, and only its creating thread reads it.
        let flags = unsafe { dw_macos_hotkey_sample(context.as_ptr()) };
        self.transitions
            .observe(flags, self.session.snapshot(), Instant::now())
    }

    fn register(&mut self, id: u32) -> Availability {
        let Some(context) = self.context else {
            return Availability::ListenerFailed;
        };
        let mut occupied = false;
        // SAFETY: The context and the output flag are live on the creating thread.
        let status = unsafe { dw_macos_hotkey_register(context.as_ptr(), id, &raw mut occupied) };
        match status {
            0 => Availability::Ready,
            _ if occupied => Availability::Conflict,
            _ => Availability::RegistrationFailed(status),
        }
    }

    fn unregister(&mut self) {
        if let Some(context) = self.context {
            // SAFETY: The listener owns the registration on this thread.
            unsafe { dw_macos_hotkey_unregister(context.as_ptr()) };
        }
    }

    fn dispatch(&mut self) -> bool {
        if self.context.is_none() {
            if !self
                .session
                .snapshot()
                .evidence
                .is_some_and(|evidence| evidence.flags & GRAPHICAL_SESSION != 0)
            {
                thread::sleep(Duration::from_millis(50));
                return true;
            }
            // SAFETY: The bridge checks for the AppKit main thread before creating its listener.
            self.context = NonNull::new(unsafe { dw_macos_hotkey_open() });
            if self.context.is_none() {
                return false;
            }
        }
        // SAFETY: The listener cannot be moved off the AppKit thread that opened it.
        unsafe { dw_macos_hotkey_dispatch() }
    }
}

impl Drop for NativeHotkey {
    fn drop(&mut self) {
        if let Some(context) = self.context.take() {
            // SAFETY: The bridge receives ownership of the retained handle exactly once.
            unsafe { dw_macos_hotkey_close(context.as_ptr()) };
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn busy_ordinary_probes_leave_the_session_watch_ready() {
        let executor = NativeProbeExecutor::new();
        let _ordinary_workers: Vec<_> = (0..crate::MAX_MACOS_NATIVE_PROBE_WORKERS)
            .map(|_| {
                NativeProbeExecutor::reserve(
                    &executor.active,
                    crate::MAX_MACOS_NATIVE_PROBE_WORKERS,
                )
                .unwrap()
            })
            .collect();
        let watch =
            SessionWatch::start(executor, || GRAPHICAL_SESSION | SESSION_AVAILABLE).unwrap();
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            let snapshot = watch.snapshot();
            if snapshot.evidence.is_some() {
                let events = SessionTransitions::default().observe(
                    SESSION_AVAILABLE,
                    snapshot,
                    Instant::now(),
                );
                assert!(!events.interrupted && events.available_until.is_some());
                break;
            }
            assert!(
                Instant::now() < deadline,
                "the session watch could not sample the active console"
            );
            thread::sleep(Duration::from_millis(5));
        }
    }

    #[test]
    fn session_fence_advances_on_loss_and_expired_evidence_even_after_recovery() {
        let mut observation = SessionObservation::default();
        let now = Instant::now();
        let active = |started| {
            Some(SessionEvidence {
                started,
                flags: GRAPHICAL_SESSION | SESSION_AVAILABLE,
            })
        };
        observation.update(active(now), now);
        assert_eq!(observation.loss_revision, 0);
        observation.update(None, now + Duration::from_millis(1));
        assert_eq!(observation.loss_revision, 1);
        let restored = now + Duration::from_millis(2);
        observation.update(active(restored), restored);
        assert_eq!(observation.loss_revision, 1);
        let expired = restored + SESSION_EVIDENCE_MAX_AGE;
        observation.update(active(expired), expired);
        assert_eq!(observation.loss_revision, 2);
    }

    #[test]
    fn session_fence_detects_expiry_while_the_next_sample_is_in_flight() {
        let now = Instant::now();
        let active = |started| {
            Some(SessionEvidence {
                started,
                flags: GRAPHICAL_SESSION | SESSION_AVAILABLE,
            })
        };
        let mut observation = SessionObservation::default();
        observation.update(active(now), now);
        observation.update(
            active(now + Duration::from_millis(200)),
            now + Duration::from_millis(299),
        );
        assert_eq!(observation.loss_revision, 1);

        let mut before_expiry = SessionObservation::default();
        before_expiry.update(active(now), now);
        before_expiry.update(
            active(now + Duration::from_millis(200)),
            now + Duration::from_millis(249),
        );
        assert_eq!(before_expiry.loss_revision, 0);

        let mut at_expiry = SessionObservation::default();
        at_expiry.update(active(now), now);
        at_expiry.update(
            active(now + Duration::from_millis(200)),
            now + SESSION_EVIDENCE_MAX_AGE,
        );
        assert_eq!(at_expiry.loss_revision, 1);
    }

    #[test]
    fn a_lock_notice_revokes_prior_evidence_and_later_console_evidence_restores_readiness() {
        let mut transitions = SessionTransitions::default();
        let initial = Instant::now();
        let lock_time = initial + Duration::from_millis(10);
        let old_console = SessionObservation {
            sampled: true,
            evidence: Some(SessionEvidence {
                started: initial,
                flags: GRAPHICAL_SESSION | SESSION_AVAILABLE,
            }),
            loss_revision: 0,
        };
        assert!(
            transitions
                .observe(SESSION_AVAILABLE, old_console, initial)
                .available_until
                .is_some()
        );
        let locked = transitions.observe(
            SESSION_AVAILABLE | SESSION_INTERRUPTED,
            old_console,
            lock_time,
        );
        assert!(locked.interrupted && locked.available_until.is_none());
        assert!(
            transitions
                .observe(SESSION_AVAILABLE, old_console, lock_time)
                .available_until
                .is_none()
        );

        let inactive_observation = SessionObservation {
            sampled: true,
            evidence: None,
            loss_revision: 1,
        };
        let observed_loss = transitions.observe(SESSION_AVAILABLE, inactive_observation, lock_time);
        assert!(observed_loss.interrupted && observed_loss.available_until.is_none());

        let restore_time = lock_time + Duration::from_millis(20);
        let restored = SessionObservation {
            sampled: true,
            evidence: Some(SessionEvidence {
                started: restore_time,
                flags: GRAPHICAL_SESSION | SESSION_AVAILABLE,
            }),
            loss_revision: 1,
        };
        let ready = transitions.observe(SESSION_AVAILABLE, restored, restore_time);
        assert!(!ready.interrupted && ready.available_until.is_some());
    }
}
