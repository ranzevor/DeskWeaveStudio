use std::sync::Mutex;
use std::time::{Duration, Instant};

use crate::capabilities::MAX_SAFE_INT;
use crate::error::PlatformError;
use crate::jcs::sha256_bytes;
use crate::ports::EmergencyState;

const CONFIRMATION_TTL: Duration = Duration::from_secs(30);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct EmergencySnapshot {
    pub state: EmergencyState,
    pub generation: u64,
    pub hotkey_ready: bool,
}

struct RearmConfirmation {
    digest: [u8; 32],
    expires_at: Instant,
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
        }
        state.snapshot.hotkey_ready = ready;
    }

    pub fn trigger_lock(&self) -> u64 {
        self.state.lock().unwrap().lock()
    }

    /// Called by the native confirmation handler after the local user confirms this generation.
    pub fn confirm_rearm_locally(&self, expected_generation: u64) -> Result<String, PlatformError> {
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
        });
        Ok(grant)
    }

    pub fn rearm(
        &self,
        expected_generation: u64,
        grant: &str,
        deadline: Instant,
    ) -> Result<u64, PlatformError> {
        let digest = sha256_bytes(grant.as_bytes());
        let mut state = self.state.lock().unwrap();
        let now = Instant::now();
        if now >= deadline {
            return Err(
                PlatformError::new("DEADLINE_EXCEEDED", "急停解除请求已超时。")
                    .with_retry("afterQuery"),
            );
        }
        state.check_rearm(expected_generation)?;
        if !state.confirmation.as_ref().is_some_and(|confirmation| {
            confirmation.digest == digest && now < confirmation.expires_at
        }) {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "缺少有效的本地急停解除确认。",
            ));
        }
        if state.snapshot.generation == MAX_SAFE_INT {
            return Err(PlatformError::new("LIMIT_EXCEEDED", "急停代次达到上限。"));
        }
        state.confirmation = None;
        state.snapshot.generation += 1;
        state.snapshot.state = EmergencyState::Armed;
        Ok(state.snapshot.generation)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rearm_confirmation_is_single_use_expires_and_belongs_to_one_instance() {
        let latch = EmergencyLatch::new(true);
        let generation = latch.trigger_lock();
        let expired = latch.confirm_rearm_locally(generation).unwrap();
        latch
            .state
            .lock()
            .unwrap()
            .confirmation
            .as_mut()
            .unwrap()
            .expires_at = Instant::now();
        let deadline = Instant::now() + Duration::from_secs(2);
        assert!(latch.rearm(generation, &expired, deadline).is_err());

        let grant = latch.confirm_rearm_locally(generation).unwrap();
        let other_instance = EmergencyLatch::new(true);
        assert_eq!(other_instance.trigger_lock(), generation);
        assert!(other_instance.rearm(generation, &grant, deadline).is_err());
        let error = latch.rearm(generation, &grant, Instant::now()).unwrap_err();
        assert_eq!(error.code, "DEADLINE_EXCEEDED");
        assert_eq!(latch.snapshot().state, EmergencyState::Locked);
        assert_eq!(
            latch.rearm(generation, &grant, deadline).unwrap(),
            generation + 1
        );
        assert!(latch.rearm(generation + 1, &grant, deadline).is_err());
    }

    #[test]
    fn losing_hotkey_readiness_invalidates_pending_confirmation_and_locks_input() {
        let latch = EmergencyLatch::new(true);
        let generation = latch.trigger_lock();
        let grant = latch.confirm_rearm_locally(generation).unwrap();
        latch.set_hotkey_ready(false);
        let unavailable = latch.snapshot();
        assert_eq!(unavailable.state, EmergencyState::Locked);
        assert!(!unavailable.hotkey_ready);
        assert!(unavailable.generation > generation);
        assert!(latch.confirm_rearm_locally(unavailable.generation).is_err());

        latch.set_hotkey_ready(true);
        assert_eq!(latch.snapshot().state, EmergencyState::Locked);
        let deadline = Instant::now() + Duration::from_secs(2);
        assert!(
            latch
                .rearm(unavailable.generation, &grant, deadline)
                .is_err()
        );
        let grant = latch.confirm_rearm_locally(unavailable.generation).unwrap();
        assert_eq!(
            latch
                .rearm(unavailable.generation, &grant, deadline)
                .unwrap(),
            unavailable.generation + 1
        );
    }
}
