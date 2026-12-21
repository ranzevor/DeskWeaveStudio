use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::Deserialize;

use crate::capabilities::MAX_SAFE_INT;
use crate::error::PlatformError;
use crate::jcs::sha256_bytes;
use crate::ports::EmergencyState;

const CONFIRMATION_TTL: Duration = Duration::from_secs(30);

#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct EmergencyConfirmationOrigin {
    pub agent_epoch: String,
    pub session_id: String,
    pub workspace_id: String,
    pub window_id: String,
    pub client_id: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum EmergencyConfirmationScope {
    Rearm,
    Takeover { snapshot_hash: [u8; 32] },
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct EmergencyConfirmationBinding {
    pub origin: EmergencyConfirmationOrigin,
    pub scope: EmergencyConfirmationScope,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct EmergencySnapshot {
    pub state: EmergencyState,
    pub generation: u64,
    pub hotkey_ready: bool,
}

struct RearmConfirmation {
    digest: [u8; 32],
    expires_at: Instant,
    binding: EmergencyConfirmationBinding,
}

struct LatchState {
    snapshot: EmergencySnapshot,
    confirmation: Option<RearmConfirmation>,
}

impl LatchState {
    fn lock(&mut self) -> u64 {
        self.snapshot.state = EmergencyState::Locked;
        self.snapshot.generation = (self.snapshot.generation + 1).min(MAX_SAFE_INT);
        self.confirmation = None;
        self.snapshot.generation
    }

    fn check_rearm(&self, expected_generation: u64) -> Result<(), PlatformError> {
        if self.snapshot.state != EmergencyState::Locked
            || self.snapshot.generation != expected_generation
        {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "当前急停代次已变化。",
            ));
        }
        if !self.snapshot.hotkey_ready {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "原生急停快捷键未就绪。",
            ));
        }
        Ok(())
    }

    fn check_confirmation(
        &self,
        expected_generation: u64,
        digest: [u8; 32],
        binding: &EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<(), PlatformError> {
        let now = Instant::now();
        if now >= deadline {
            return Err(
                PlatformError::new("DEADLINE_EXCEEDED", "急停解除请求已超时。")
                    .with_retry("afterQuery"),
            );
        }
        self.check_rearm(expected_generation)?;
        if !self.confirmation.as_ref().is_some_and(|confirmation| {
            confirmation.digest == digest
                && &confirmation.binding == binding
                && now < confirmation.expires_at
        }) {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "缺少与当前发起者和用途匹配的本地急停确认。",
            ));
        }
        if self.snapshot.generation == MAX_SAFE_INT {
            return Err(PlatformError::new("LIMIT_EXCEEDED", "急停代次达到上限。"));
        }
        Ok(())
    }
}

#[cfg(all(
    target_os = "macos",
    feature = "test-latch-evidence",
    debug_assertions
))]
pub mod test_latch_evidence {
    use std::sync::atomic::{AtomicBool, AtomicU8, Ordering};

    const SLOTS: usize = 16;
    static ENABLED: AtomicBool = AtomicBool::new(false);
    static INVALID: AtomicBool = AtomicBool::new(false);
    static CAUSES: [AtomicU8; SLOTS] = [const { AtomicU8::new(0) }; SLOTS];

    #[repr(u8)]
    pub(super) enum Cause {
        ReadinessLost = 1,
        StopEntry = 2,
    }

    pub fn enable() {
        ENABLED.store(true, Ordering::Relaxed);
    }

    pub(super) fn record(generation: u64, cause: Cause) {
        if !ENABLED.load(Ordering::Relaxed) {
            return;
        }
        if let Some(slot) = generation
            .checked_sub(1)
            .and_then(|index| CAUSES.get(index as usize))
            && slot
                .compare_exchange(0, cause as u8, Ordering::Relaxed, Ordering::Relaxed)
                .is_ok()
        {
            return;
        }
        INVALID.store(true, Ordering::Relaxed);
    }

    pub fn frame() -> [u8; 5 + SLOTS] {
        let mut frame = [0; 5 + SLOTS];
        frame[..4].copy_from_slice(b"DWL1");
        frame[4] = u8::from(INVALID.load(Ordering::Relaxed));
        for (output, cause) in frame[5..].iter_mut().zip(&CAUSES) {
            *output = cause.load(Ordering::Relaxed);
        }
        frame
    }
}

/// Process-local emergency state shared by the control worker and the input boundary.
pub struct EmergencyLatch {
    state: Mutex<LatchState>,
}

impl EmergencyLatch {
    pub fn new(hotkey_ready: bool) -> Self {
        Self {
            state: Mutex::new(LatchState {
                snapshot: EmergencySnapshot {
                    state: EmergencyState::Armed,
                    generation: 0,
                    hotkey_ready,
                },
                confirmation: None,
            }),
        }
    }

    pub fn snapshot(&self) -> EmergencySnapshot {
        self.state.lock().unwrap().snapshot
    }

    pub fn set_hotkey_ready(&self, ready: bool) {
        let mut state = self.state.lock().unwrap();
        if state.snapshot.hotkey_ready && !ready {
            state.lock();
            #[cfg(all(
                target_os = "macos",
                feature = "test-latch-evidence",
                debug_assertions
            ))]
            test_latch_evidence::record(
                state.snapshot.generation,
                test_latch_evidence::Cause::ReadinessLost,
            );
        }
        state.snapshot.hotkey_ready = ready;
    }

    pub fn trigger_lock(&self) -> u64 {
        let mut state = self.state.lock().unwrap();
        let generation = state.lock();
        #[cfg(all(
            target_os = "macos",
            feature = "test-latch-evidence",
            debug_assertions
        ))]
        test_latch_evidence::record(generation, test_latch_evidence::Cause::StopEntry);
        generation
    }

    /// Issues a capability after the trusted local confirmation handler verifies the origin.
    pub fn confirm_locally(
        &self,
        expected_generation: u64,
        binding: EmergencyConfirmationBinding,
    ) -> Result<(String, u64), PlatformError> {
        let mut random = [0; 16];
        getrandom::fill(&mut random)
            .map_err(|_| PlatformError::new("INTERNAL_ERROR", "无法生成急停解除确认能力。"))?;
        let grant = format!("{:032x}", u128::from_be_bytes(random));
        let digest = sha256_bytes(grant.as_bytes());
        let mut state = self.state.lock().unwrap();
        state.check_rearm(expected_generation)?;
        state.confirmation = Some(RearmConfirmation {
            digest,
            expires_at: Instant::now() + CONFIRMATION_TTL,
            binding,
        });
        Ok((grant, CONFIRMATION_TTL.as_secs() * 1_000))
    }

    pub fn check_confirmation(
        &self,
        expected_generation: u64,
        grant: &str,
        binding: &EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<(), PlatformError> {
        let digest = sha256_bytes(grant.as_bytes());
        self.state.lock().unwrap().check_confirmation(
            expected_generation,
            digest,
            binding,
            deadline,
        )
    }

    pub fn rearm(
        &self,
        expected_generation: u64,
        grant: &str,
        binding: &EmergencyConfirmationBinding,
        deadline: Instant,
    ) -> Result<u64, PlatformError> {
        let digest = sha256_bytes(grant.as_bytes());
        let mut state = self.state.lock().unwrap();
        state.check_confirmation(expected_generation, digest, binding, deadline)?;
        state.confirmation = None;
        state.snapshot.generation += 1;
        state.snapshot.state = EmergencyState::Armed;
        Ok(state.snapshot.generation)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn binding() -> EmergencyConfirmationBinding {
        EmergencyConfirmationBinding {
            origin: EmergencyConfirmationOrigin {
                agent_epoch: "epoch".to_owned(),
                session_id: "session".to_owned(),
                workspace_id: "workspace".to_owned(),
                window_id: "window".to_owned(),
                client_id: "client".to_owned(),
            },
            scope: EmergencyConfirmationScope::Rearm,
        }
    }

    #[test]
    fn rearm_confirmation_is_single_use_expires_and_belongs_to_one_instance() {
        let latch = EmergencyLatch::new(true);
        let generation = latch.trigger_lock();
        let binding = binding();
        let (expired, _) = latch.confirm_locally(generation, binding.clone()).unwrap();
        latch
            .state
            .lock()
            .unwrap()
            .confirmation
            .as_mut()
            .unwrap()
            .expires_at = Instant::now();
        let deadline = Instant::now() + Duration::from_secs(2);
        assert!(
            latch
                .rearm(generation, &expired, &binding, deadline)
                .is_err()
        );

        let (grant, _) = latch.confirm_locally(generation, binding.clone()).unwrap();
        let other_instance = EmergencyLatch::new(true);
        assert_eq!(other_instance.trigger_lock(), generation);
        assert!(
            other_instance
                .rearm(generation, &grant, &binding, deadline)
                .is_err()
        );
        let error = latch
            .rearm(generation, &grant, &binding, Instant::now())
            .unwrap_err();
        assert_eq!(error.code, "DEADLINE_EXCEEDED");
        assert_eq!(latch.snapshot().state, EmergencyState::Locked);
        assert_eq!(
            latch.rearm(generation, &grant, &binding, deadline).unwrap(),
            generation + 1
        );
        assert!(
            latch
                .rearm(generation + 1, &grant, &binding, deadline)
                .is_err()
        );
    }

    #[test]
    fn losing_hotkey_readiness_invalidates_pending_confirmation_and_locks_input() {
        let latch = EmergencyLatch::new(true);
        let generation = latch.trigger_lock();
        let binding = binding();
        let (grant, _) = latch.confirm_locally(generation, binding.clone()).unwrap();
        latch.set_hotkey_ready(false);
        let unavailable = latch.snapshot();
        assert_eq!(unavailable.state, EmergencyState::Locked);
        assert!(!unavailable.hotkey_ready);
        assert!(unavailable.generation > generation);
        assert!(
            latch
                .confirm_locally(unavailable.generation, binding.clone())
                .is_err()
        );

        latch.set_hotkey_ready(true);
        assert_eq!(latch.snapshot().state, EmergencyState::Locked);
        let deadline = Instant::now() + Duration::from_secs(2);
        assert!(
            latch
                .rearm(unavailable.generation, &grant, &binding, deadline)
                .is_err()
        );
        let (grant, _) = latch
            .confirm_locally(unavailable.generation, binding.clone())
            .unwrap();
        assert_eq!(
            latch
                .rearm(unavailable.generation, &grant, &binding, deadline)
                .unwrap(),
            unavailable.generation + 1
        );
    }
}
