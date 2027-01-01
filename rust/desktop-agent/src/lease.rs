use std::collections::{BTreeMap, BTreeSet, VecDeque};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use deskweave_platform_api::{
    AtomicInputEvent, CapabilitySnapshot, CleanupOutcome, DesktopSession, DisplaySelection,
    DisplayTopology, EmergencyConfirmationBinding, EmergencyConfirmationOrigin,
    EmergencyConfirmationScope, EmergencyState, HeldInput, InterruptPolicy, LeaseAcquireResult,
    LeaseReleaseReason, LeaseReleaseResult, LeaseSnapshot, LeaseState, LocalTopologyCoverage,
    MAX_COORD_F64, MAX_COORD_I64, MAX_SEGMENT_EVENTS, MIN_COORD_I64, NativeInputAction, PausePoint,
    PauseSnapshot, PhysicalPoint, PlatformError, PlatformOs, ProbeCancel, ProbeDeadline,
    SegmentCursor, SegmentResult, SegmentState, SubmissionOutcome, TargetBindResult,
    TargetDescriptor, TargetKind, TargetState, TargetStatus, TargetToken, TrajectoryRef,
    compute_segment_payload_hash, expand_input_operation, expand_window_trajectory,
    format_utc_timestamp, parse_utc_timestamp_nanos, sha256_bytes, sort_target_states,
};
use serde::Serialize;
use serde_json::{Map, Value};

use crate::native::StopSignal;
use crate::protocol::{ConfirmationClaim, EmergencyAction, is_hex};
use crate::resource_channel::ResourceAccess;
use crate::server::SessionContext;

pub(crate) const LEASE_TTL_US: u64 = 2_000_000;
pub(crate) const LEASE_EXPIRES_IN_MS: u64 = 2_000;
pub(crate) const PAUSE_RETENTION_US: u64 = 30 * 60 * 1_000_000;
const MAX_WAIT_QUEUE: usize = 32;
const MAX_SAFE_INT: u64 = 9_007_199_254_740_991;
const MAX_HELD_INPUTS: usize = 256;
const MAX_BOUND_TARGETS: usize = 512;
const MAX_HISTORICAL_LEASES: usize = 512;
const MAX_RESUME_RECEIPTS: usize = 1024;
const MAX_SEGMENT_RECEIPTS: usize = 4096;
const MAX_CONSUMED_TOKENS: usize = 4096;
const MAX_REGISTERED_CONFIRMATIONS: usize = 256;
const MAX_SINGLE_LATENESS_US: u64 = 20_000;
const MIN_CUMULATIVE_SHIFT_US: u64 = 50_000;
#[cfg(target_os = "macos")]
const BASE_CONDVAR_CUSHION_US: u64 = 25_000;
#[cfg(not(target_os = "macos"))]
const BASE_CONDVAR_CUSHION_US: u64 = 3_000;
const MAX_CONDVAR_CUSHION_US: u64 = 50_000;
const CONDVAR_OVERSHOOT_MARGIN_US: u64 = 4_000;
const MAX_PROBE_WORKERS: usize = 16;
const MAX_CLEANUP_WORKERS: usize = 4;
const MONITOR_PROBE_TIMEOUT: Duration = Duration::from_secs(5);
const CLEAN_WAIT_OVERSHOOT_US: u64 = 1_000;
const CONDVAR_CUSHION_DECAY_US: u64 = 50;
const CONDVAR_SLICE_MAX_US: u64 = 5_000;
const MIN_CONDVAR_SLICE_US: u64 = 1_000;
const CONTROL_DEADLINE_CUSHION_US: u64 = 3_000;

#[derive(Clone)]
pub(crate) struct RegisteredConfirmation {
    pub(crate) owner_workspace: String,
    pub(crate) lease_id: String,
    pub(crate) pause_id: String,
    pub(crate) agent_epoch: String,
    pub(crate) generation: u64,
    pub(crate) checkpoint_hash: String,
    pub(crate) resume_plan_hash: String,
    pub(crate) restore_target_token: Option<String>,
    pub(crate) pointer_to_restore: Option<PausePoint>,
    pub(crate) expires_at_us: u64,
}

#[derive(Serialize)]
pub(crate) struct EmergencyStopResult {
    state: EmergencyState,
    generation: u64,
    cleanup: CleanupOutcome,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct EmergencyStatusResult {
    state: EmergencyState,
    generation: u64,
    cleanup: CleanupOutcome,
    requires_manual_takeover: bool,
}

#[derive(Debug, Serialize)]
pub(crate) struct EmergencyRearmResult {
    state: EmergencyState,
    generation: u64,
}

pub(crate) struct EmergencyUnlock<'a> {
    pub(crate) action: EmergencyAction,
    pub(crate) expected_generation: u64,
    pub(crate) grant: &'a str,
    pub(crate) origin: EmergencyConfirmationOrigin,
}

#[derive(Clone)]
struct BoundTarget {
    descriptor: TargetDescriptor,
    display_click: Option<DisplaySelection>,
    expires_at_ns: i128,
    owner_workspace: String,
    synthetic: bool,
}

#[derive(Clone)]
struct WaitEntry {
    waiter_id: u64,
    session_id: String,
    emergency_generation: u64,
}

#[derive(Clone)]
struct InFlightSegment {
    target_token: String,
    pause_requested: bool,
    drift_pause_reason: Option<&'static str>,
}

#[derive(Clone)]
struct SuspendedSegment {
    receipt_key: (String, String),
    segment_id: String,
    payload_hash: String,
    target_token: String,
    events: Vec<AtomicInputEvent>,
    next_event_index: usize,
    remaining_delay_us: u64,
    active_elapsed_us: u64,
    original_duration_us: Option<u64>,
    cumulative_shift_us: u64,
    dispatched_count: usize,
    pause_cleanup: CleanupOutcome,
}

impl SuspendedSegment {
    fn cleanup_receipt(&self, generation: u64) -> CleanupReceipt {
        CleanupReceipt {
            key: self.receipt_key.clone(),
            generation,
            payload_hash: self.payload_hash.clone(),
        }
    }

    fn update_receipt(
        &self,
        receipts: &mut BTreeMap<(String, String), SegmentReceipt>,
        lease: &ActiveLease,
        state: SegmentState,
        cleanup: CleanupOutcome,
        pause_id: Option<&str>,
    ) {
        // Admission reserves the receipt until the lease ends.
        if let Some(receipt) = receipts.get_mut(&self.receipt_key).filter(|receipt| {
            receipt.lease_id == lease.lease_id
                && receipt.generation == lease.generation
                && receipt.payload_hash == self.payload_hash
        }) {
            receipt.result.state = state;
            receipt.result.cleanup = cleanup;
            receipt.result.pause_id = pause_id.map(str::to_owned);
        }
    }
}

#[derive(Clone)]
struct PendingPause {
    snapshot: PauseSnapshot,
    held_press_order: Vec<HeldInput>,
    reason: Option<String>,
    suspended_segment: Option<SuspendedSegment>,
}

#[derive(Clone)]
struct ActiveLease {
    lease_id: String,
    run_id: String,
    owner_session: String,
    owner_workspace: String,
    generation: u64,
    emergency_generation: u64,
    agent_epoch: String,
    targets: Vec<String>,
    display_click: Option<DisplaySelection>,
    baseline_targets: Option<Vec<TargetState>>,
    interrupt_policy: InterruptPolicy,
    ordinary_input_generation: u64,
    state: LeaseState,
    cleanup: CleanupOutcome,
    held_inputs: Vec<HeldInput>,
    paused_held_inputs: Vec<HeldInput>,
    pointer: Option<PausePoint>,
    physical_pointer: Option<PhysicalPoint>,
    input_target_token: Option<String>,
    in_flight: Option<InFlightSegment>,
    active_probes: BTreeMap<u64, ProbeCancel>,
    next_probe_id: u64,
    control_revision: u64,
    segment_revision: u64,
    resuming: bool,
    pause_probing: bool,
    release_waiters: usize,
    release_pending: bool,
    release_reason: Option<String>,
    release_receipt: Option<CleanupReceipt>,
    cleanup_in_flight: bool,
    pending_pause: Option<PendingPause>,
    suspended_segment: Option<SuspendedSegment>,
    pause_snapshot: Option<PauseSnapshot>,
    last_resume_attempt_id: Option<String>,
    reason: Option<String>,
    expires_at_us: u64,
    pause_expires_at_us: Option<u64>,
}

impl ActiveLease {
    fn ordinary_input_pending(&self, desktop: &dyn DesktopSession) -> bool {
        self.interrupt_policy == InterruptPolicy::Pause
            && self.ordinary_input_generation != desktop.ordinary_input_generation()
    }

    fn segment_pause_requested(&self, desktop: &dyn DesktopSession) -> bool {
        self.in_flight
            .as_ref()
            .is_some_and(|flight| flight.pause_requested)
            || self.ordinary_input_pending(desktop)
    }

    fn set_state(&mut self, next: LeaseState) {
        if self.state != next {
            self.state = next;
            self.control_revision = self.control_revision.wrapping_add(1);
        }
    }

    fn cancel_active_probes(&self) {
        for cancel in self.active_probes.values() {
            cancel.cancel();
        }
    }

    fn has_active_probes(&self) -> bool {
        !self.active_probes.is_empty()
    }

    fn can_revoke(&self) -> bool {
        self.state != LeaseState::Uncertain
            || (self.is_rolling_back_resume() && !self.release_pending)
    }

    fn is_rolling_back_resume(&self) -> bool {
        self.state == LeaseState::Uncertain
            && self.cleanup_in_flight
            && self.pause_snapshot.is_some()
    }

    fn to_snapshot(&self) -> LeaseSnapshot {
        LeaseSnapshot {
            lease_id: self.lease_id.clone(),
            generation: self.generation,
            agent_epoch: self.agent_epoch.clone(),
            state: self.state,
            cleanup: self.cleanup,
            pause_snapshot: (self.state == LeaseState::Paused)
                .then(|| self.pause_snapshot.clone())
                .flatten(),
            last_resume_attempt_id: self.last_resume_attempt_id.clone(),
            reason: if self.is_rolling_back_resume() {
                Some("RESUME_CLEANUP_PENDING".to_owned())
            } else {
                self.reason.clone()
            },
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum CleanupDisposition {
    Release,
    FinishPause,
    RestorePaused,
    Uncertain,
}

#[derive(Clone, PartialEq, Eq)]
struct CleanupReceipt {
    key: (String, String),
    generation: u64,
    payload_hash: String,
}

impl CleanupReceipt {
    fn set_cleanup(
        &self,
        receipts: &mut BTreeMap<(String, String), SegmentReceipt>,
        lease_id: &str,
        cleanup: CleanupOutcome,
    ) {
        if let Some(receipt) = receipts.get_mut(&self.key).filter(|receipt| {
            receipt.lease_id == lease_id
                && receipt.generation == self.generation
                && receipt.payload_hash == self.payload_hash
                && receipt.result.state == SegmentState::Uncertain
        }) {
            receipt.result.cleanup = cleanup;
        }
    }
}

#[derive(Clone)]
struct PendingLeaseCleanup {
    lease_id: String,
    generation: u64,
    reason: String,
    held_inputs: Vec<HeldInput>,
    disposition: CleanupDisposition,
    receipt: Option<CleanupReceipt>,
}

#[derive(Clone)]
struct HistoricalLease {
    owner_workspace: String,
    owner_session: String,
    snapshot: LeaseSnapshot,
}

#[derive(Clone, PartialEq, Eq)]
struct ResumeRequestKey {
    generation: u64,
    pause_id: String,
    resume_plan_hash: String,
    confirmation_grant: Option<String>,
}

struct ResumeFailureContext<'a> {
    coordinator: &'a LeaseCoordinator,
    desktop: &'a dyn DesktopSession,
    ctx: &'a SessionContext,
    receipt_lookup_key: (String, String, String),
    lease_id: String,
    request_key: ResumeRequestKey,
}

#[derive(Clone)]
struct ResumeReceipt {
    lease_id: String,
    owner_session: String,
    request: ResumeRequestKey,
    outcome: Result<LeaseSnapshot, PlatformError>,
}

#[derive(Debug)]
pub(crate) struct SegmentSubmitError {
    pub(crate) error: PlatformError,
    pub(crate) not_admitted: bool,
}

#[derive(Clone)]
struct SegmentReceipt {
    lease_id: String,
    generation: u64,
    payload_hash: String,
    result: SegmentResult,
}

struct CoordinatorState {
    generation: u64,
    next_lease_seq: u64,
    next_pause_seq: u64,
    next_waiter_id: u64,
    consumed_grants: BTreeSet<String>,
    consumed_grants_order: VecDeque<String>,
    consumed_confirmations: BTreeSet<String>,
    consumed_confirmations_order: VecDeque<String>,
    registered_confirmations: BTreeMap<String, RegisteredConfirmation>,
    bound_targets: BTreeMap<String, BoundTarget>,
    current_lease: Option<ActiveLease>,
    emergency_lease: Option<String>,
    historical_leases: BTreeMap<String, HistoricalLease>,
    historical_leases_order: VecDeque<String>,
    acquiring_lease: Option<ProbeCancel>,
    binding_grants: BTreeSet<String>,
    wait_queue: VecDeque<WaitEntry>,
    resume_receipts: BTreeMap<(String, String, String), ResumeReceipt>,
    resume_receipts_order: VecDeque<(String, String, String)>,
    segment_receipts: BTreeMap<(String, String), SegmentReceipt>,
    segment_receipts_order: VecDeque<(String, String)>,
    pending_cleanups: VecDeque<PendingLeaseCleanup>,
    running_cleanups: usize,
    cleanup_revision: u64,
}

impl CoordinatorState {
    fn require_input_readiness(
        &self,
        desktop: &dyn DesktopSession,
        targets: &[String],
    ) -> Result<(), PlatformError> {
        if cfg!(feature = "test-authority")
            && targets.iter().all(|token| {
                self.bound_targets
                    .get(token)
                    .is_some_and(|bound| bound.synthetic)
            })
        {
            return Ok(());
        }
        desktop.emergency().require_hotkey()
    }

    fn has_native_cleanup(&self) -> bool {
        self.running_cleanups != 0 || !self.pending_cleanups.is_empty()
    }

    fn emergency_cleanup(&self) -> CleanupOutcome {
        if self.has_native_cleanup() {
            return CleanupOutcome::Pending;
        }
        if let Some(lease) = &self.current_lease {
            return if lease.state == LeaseState::Uncertain {
                lease.cleanup
            } else {
                CleanupOutcome::Pending
            };
        }
        match self.emergency_lease.as_ref() {
            Some(id) => self
                .historical_leases
                .get(id)
                .map_or(CleanupOutcome::Pending, |lease| lease.snapshot.cleanup),
            None => CleanupOutcome::NotRequired,
        }
    }

    fn emergency_takeover_scope(&self) -> Result<EmergencyConfirmationScope, PlatformError> {
        let Some(lease) = self.current_lease.as_ref().filter(|lease| {
            lease.state == LeaseState::Uncertain
                && self.emergency_lease.as_deref() == Some(lease.lease_id.as_str())
                && !self.has_native_cleanup()
                && self.cleanup_revision < u64::MAX
                && !lease_cleanup_is_scheduled(self, lease)
                && lease.in_flight.is_none()
                && !lease.resuming
                && !lease.pause_probing
        }) else {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "没有已结束自动清理的人工接管租约。",
            )
            .with_retry("afterQuery"));
        };
        let receipts: Vec<_> = self
            .segment_receipts
            .values()
            .filter(|receipt| receipt.lease_id == lease.lease_id)
            .map(|receipt| (receipt.generation, &receipt.payload_hash, &receipt.result))
            .collect();
        let snapshot = serde_json::to_vec(&(
            &lease.lease_id,
            lease.generation,
            lease.control_revision,
            lease.cleanup,
            &lease.held_inputs,
            receipts,
            self.cleanup_revision,
        ))
        .map_err(|_| PlatformError::new("INTERNAL_ERROR", "无法绑定人工接管租约和输入收据。"))?;
        Ok(EmergencyConfirmationScope::Takeover {
            snapshot_hash: sha256_bytes(&snapshot),
        })
    }

    fn record_historical_lease(&mut self, lease: &ActiveLease) {
        let lease_id = lease.lease_id.clone();
        if !self.historical_leases.contains_key(&lease_id) {
            while self.historical_leases.len() >= MAX_HISTORICAL_LEASES {
                let Some(oldest) = self.historical_leases_order.pop_front() else {
                    break;
                };
                if self
                    .current_lease
                    .as_ref()
                    .is_some_and(|cur| cur.lease_id == oldest)
                {
                    self.historical_leases_order.push_back(oldest);
                    break;
                }
                self.historical_leases.remove(&oldest);
            }
            self.historical_leases_order.push_back(lease_id.clone());
        }
        self.historical_leases.insert(
            lease_id,
            HistoricalLease {
                owner_workspace: lease.owner_workspace.clone(),
                owner_session: lease.owner_session.clone(),
                snapshot: lease.to_snapshot(),
            },
        );
    }

    fn record_consumed_grant(&mut self, grant: String) {
        if self.consumed_grants.insert(grant.clone()) {
            while self.consumed_grants.len() > MAX_CONSUMED_TOKENS {
                if let Some(oldest) = self.consumed_grants_order.pop_front() {
                    self.consumed_grants.remove(&oldest);
                } else {
                    break;
                }
            }
            self.consumed_grants_order.push_back(grant);
        }
    }

    fn record_consumed_confirmation(&mut self, grant: String) {
        self.registered_confirmations.remove(&grant);
        if self.consumed_confirmations.insert(grant.clone()) {
            while self.consumed_confirmations.len() > MAX_CONSUMED_TOKENS {
                if let Some(oldest) = self.consumed_confirmations_order.pop_front() {
                    self.consumed_confirmations.remove(&oldest);
                } else {
                    break;
                }
            }
            self.consumed_confirmations_order.push_back(grant);
        }
    }

    fn ensure_resume_receipt_capacity(
        &mut self,
        key: &(String, String, String),
    ) -> Result<(), PlatformError> {
        let active_lease_id = self.current_lease.as_ref().map(|cur| cur.lease_id.as_str());
        ensure_receipt_capacity(
            &mut self.resume_receipts,
            &mut self.resume_receipts_order,
            key,
            MAX_RESUME_RECEIPTS,
            active_lease_id,
            |r| r.lease_id.as_str(),
            "当前租约恢复收据数量达到上限。",
        )
    }

    fn replay_resume_receipt(
        &self,
        key: &(String, String, String),
        owner_session: &str,
        request: &ResumeRequestKey,
    ) -> Option<Result<LeaseSnapshot, PlatformError>> {
        let receipt = self.resume_receipts.get(key)?;
        Some(if receipt.owner_session != owner_session {
            Err(PlatformError::new(
                "ACCESS_DENIED",
                "当前连接不是该桌面租约的拥有者。",
            ))
        } else if receipt.request != *request {
            Err(PlatformError::new(
                "REQUEST_CONFLICT",
                "相同 resumeAttemptId 的恢复参数与已有收据冲突。",
            ))
        } else {
            receipt.outcome.clone()
        })
    }

    fn record_resume_receipt(
        &mut self,
        key: (String, String, String),
        owner_session: &str,
        request: ResumeRequestKey,
        outcome: Result<LeaseSnapshot, PlatformError>,
    ) -> Result<LeaseSnapshot, PlatformError> {
        if !self.resume_receipts.contains_key(&key) {
            self.ensure_resume_receipt_capacity(&key)?;
            self.resume_receipts_order.push_back(key.clone());
        }
        let receipt = ResumeReceipt {
            lease_id: key.1.clone(),
            owner_session: owner_session.to_owned(),
            request,
            outcome: outcome.clone(),
        };
        self.resume_receipts.insert(key, receipt);
        outcome
    }

    fn ensure_segment_receipt_capacity(
        &mut self,
        key: &(String, String),
    ) -> Result<(), PlatformError> {
        let active_lease_id = self.current_lease.as_ref().map(|cur| cur.lease_id.as_str());
        ensure_receipt_capacity(
            &mut self.segment_receipts,
            &mut self.segment_receipts_order,
            key,
            MAX_SEGMENT_RECEIPTS,
            active_lease_id,
            |r| r.lease_id.as_str(),
            "当前租约输入段收据数量达到上限。",
        )
    }

    fn record_segment_receipt(
        &mut self,
        key: (String, String),
        receipt: SegmentReceipt,
    ) -> Result<(), PlatformError> {
        if !self.segment_receipts.contains_key(&key) {
            self.ensure_segment_receipt_capacity(&key)?;
            self.segment_receipts_order.push_back(key.clone());
        }
        self.segment_receipts.insert(key, receipt);
        Ok(())
    }

    fn remove_segment_receipt(&mut self, key: &(String, String)) {
        if self.segment_receipts.remove(key).is_some() {
            self.segment_receipts_order.retain(|item| item != key);
        }
    }
}

fn ensure_receipt_capacity<K: Ord, V>(
    map: &mut BTreeMap<K, V>,
    order: &mut VecDeque<K>,
    key: &K,
    limit: usize,
    active_lease_id: Option<&str>,
    entry_lease_id: impl Fn(&V) -> &str,
    limit_message: &'static str,
) -> Result<(), PlatformError> {
    if map.contains_key(key) {
        return Ok(());
    }
    let total = map.len();
    if total >= limit {
        let mut evicted = false;
        for _ in 0..total {
            let Some(oldest_key) = order.pop_front() else {
                break;
            };
            let belongs_to_active = map
                .get(&oldest_key)
                .is_some_and(|entry| active_lease_id == Some(entry_lease_id(entry)));
            if belongs_to_active {
                order.push_back(oldest_key);
            } else {
                map.remove(&oldest_key);
                evicted = true;
                break;
            }
        }
        if !evicted {
            return Err(PlatformError::new("LIMIT_EXCEEDED", limit_message));
        }
    }
    Ok(())
}

const PROBE_POOL_IDLE_TIMEOUT: Duration = Duration::from_secs(5);

type ProbeJob = Box<dyn FnOnce() + Send + 'static>;

struct ProbePoolState {
    queue: VecDeque<ProbeJob>,
    total_workers: usize,
    idle_workers: usize,
    busy_workers: usize,
    shutting_down: bool,
}

struct ProbeSlotGuard {
    pool: Arc<(Mutex<ProbePoolState>, Condvar)>,
}

impl Drop for ProbeSlotGuard {
    fn drop(&mut self) {
        let mut state = self
            .pool
            .0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        state.busy_workers = state.busy_workers.saturating_sub(1);
        self.pool.1.notify_all();
    }
}

struct ProbeFinishGuard {
    completed: bool,
    failed: Arc<AtomicBool>,
    wait_cv: Arc<Condvar>,
}

impl Drop for ProbeFinishGuard {
    fn drop(&mut self) {
        if !self.completed {
            self.failed.store(true, Ordering::Release);
        }
        self.wait_cv.notify_all();
    }
}

struct ProbeCancelOnExitGuard {
    worker_cancel: Option<ProbeCancel>,
}

impl ProbeCancelOnExitGuard {
    fn new(worker_cancel: ProbeCancel) -> Self {
        Self {
            worker_cancel: Some(worker_cancel),
        }
    }

    fn disarm(&mut self) {
        self.worker_cancel = None;
    }
}

impl Drop for ProbeCancelOnExitGuard {
    fn drop(&mut self) {
        if let Some(cancel) = self.worker_cancel.take() {
            cancel.cancel();
        }
    }
}

fn probe_worker_loop(pool: Arc<(Mutex<ProbePoolState>, Condvar)>) {
    let (lock, changed) = &*pool;
    let mut state = lock
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    loop {
        if let Some(job) = state.queue.pop_front() {
            drop(state);
            let _ = catch_unwind(AssertUnwindSafe(job));
            state = lock
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            continue;
        }
        if state.shutting_down {
            break;
        }
        state.idle_workers += 1;
        let (next, idle) = changed
            .wait_timeout_while(state, PROBE_POOL_IDLE_TIMEOUT, |state| {
                state.queue.is_empty() && !state.shutting_down
            })
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        state = next;
        state.idle_workers -= 1;
        if idle.timed_out() && state.queue.is_empty() {
            break;
        }
    }
    state.total_workers -= 1;
    changed.notify_all();
}

struct ProbeExecutor {
    pool: Arc<(Mutex<ProbePoolState>, Condvar)>,
    max_workers: usize,
}

impl ProbeExecutor {
    fn new() -> Self {
        Self::with_limit(MAX_PROBE_WORKERS)
    }

    fn with_limit(max_workers: usize) -> Self {
        Self {
            pool: Arc::new((
                Mutex::new(ProbePoolState {
                    queue: VecDeque::new(),
                    total_workers: 0,
                    idle_workers: 0,
                    busy_workers: 0,
                    shutting_down: false,
                }),
                Condvar::new(),
            )),
            max_workers,
        }
    }

    fn wait_for_capacity(&self) {
        let (lock, changed) = &*self.pool;
        let state = lock
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        drop(
            changed
                .wait_while(state, |pool| pool.busy_workers >= self.max_workers)
                .unwrap_or_else(std::sync::PoisonError::into_inner),
        );
    }

    fn shutdown_and_wait(&self) {
        let (lock, changed) = &*self.pool;
        let mut state = lock
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        state.shutting_down = true;
        changed.notify_all();
        drop(
            changed
                .wait_while(state, |pool| {
                    pool.total_workers != 0 || pool.busy_workers != 0
                })
                .unwrap_or_else(std::sync::PoisonError::into_inner),
        );
    }

    #[cfg(test)]
    fn busy_workers(&self) -> usize {
        self.pool
            .0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .busy_workers
    }

    fn reserve_slot(&self) -> Result<ProbeSlotGuard, PlatformError> {
        let mut state = self
            .pool
            .0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if state.shutting_down {
            return Err(PlatformError::session_unavailable(
                "原生探测执行器正在停止。",
            ));
        }
        if state.busy_workers >= self.max_workers {
            return Err(
                PlatformError::new("DESKTOP_BUSY", "原生探测并发执行数量超出上限。")
                    .with_retry("afterQuery"),
            );
        }
        state.busy_workers += 1;
        Ok(ProbeSlotGuard {
            pool: Arc::clone(&self.pool),
        })
    }

    fn schedule(&self, job: ProbeJob) -> Result<(), PlatformError> {
        let (lock, changed) = &*self.pool;
        let mut state = lock
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if state.shutting_down {
            return Err(PlatformError::session_unavailable(
                "原生探测执行器正在停止。",
            ));
        }
        if state.idle_workers <= state.queue.len() && state.total_workers < self.max_workers {
            let pool = Arc::clone(&self.pool);
            std::thread::Builder::new()
                .name("deskweave-probe".to_owned())
                .spawn(move || probe_worker_loop(pool))
                .map_err(|_| PlatformError::new("INTERNAL_ERROR", "无法启动原生探测工作线程。"))?;
            state.total_workers += 1;
        }
        state.queue.push_back(job);
        changed.notify_one();
        Ok(())
    }

    fn spawn(
        &self,
        desktop: Arc<dyn DesktopSession>,
        f: impl FnOnce(&dyn DesktopSession) + Send + 'static,
    ) -> Result<(), PlatformError> {
        let slot = self.reserve_slot()?;
        let job: ProbeJob = Box::new(move || {
            let _slot = slot;
            f(desktop.as_ref());
        });
        self.schedule(job)
    }

    fn run<T: Send + 'static>(
        &self,
        desktop: Arc<dyn DesktopSession>,
        probe: ProbeDeadline,
        f: impl FnOnce(&dyn DesktopSession, &ProbeDeadline) -> T + Send + 'static,
    ) -> Result<T, PlatformError> {
        probe.check()?;

        let slot = self.reserve_slot()?;
        let worker_probe = probe.child();
        let mut exit_cancel = ProbeCancelOnExitGuard::new(
            worker_probe
                .cancel
                .clone()
                .expect("child probe always carries a ProbeCancel"),
        );

        let result_lock = Arc::new(Mutex::new(None::<T>));
        let failed = Arc::new(AtomicBool::new(false));
        let wait_cv = Arc::new(Condvar::new());
        if let Some(ref cancel) = probe.cancel {
            cancel.register_waiter(&wait_cv);
        }

        let r_lock = Arc::clone(&result_lock);
        let w_failed = Arc::clone(&failed);
        let w_cv = Arc::clone(&wait_cv);
        let w_probe = worker_probe;
        let job: ProbeJob = Box::new(move || {
            let mut finish = ProbeFinishGuard {
                completed: false,
                failed: w_failed,
                wait_cv: Arc::clone(&w_cv),
            };
            // The caller can poll the result without waiting for notification.
            // Release capacity before publishing either a value or an unwind.
            let value = {
                let _slot = slot;
                f(desktop.as_ref(), &w_probe)
            };
            *r_lock
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(value);
            finish.completed = true;
        });

        self.schedule(job)?;

        let mut guard = result_lock.lock().unwrap();
        loop {
            if let Some(value) = guard.take() {
                exit_cancel.disarm();
                return Ok(value);
            }
            if failed.load(Ordering::Acquire) {
                return Err(PlatformError::new(
                    "INTERNAL_ERROR",
                    "原生探测工作线程异常中止。",
                ));
            }
            probe.check()?;
            let wait_slice = match probe.remaining() {
                Some(rem) if rem.is_zero() => {
                    probe.check()?;
                    Duration::from_millis(1)
                }
                Some(rem) => rem.min(Duration::from_millis(10)),
                None => Duration::from_millis(10),
            };
            let (next_guard, _) = wait_cv.wait_timeout(guard, wait_slice).unwrap();
            guard = next_guard;
        }
    }
}
impl Drop for ProbeExecutor {
    fn drop(&mut self) {
        let mut state = self
            .pool
            .0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        state.shutting_down = true;
        self.pool.1.notify_all();
    }
}

pub(crate) struct LeaseCoordinator {
    state: Arc<Mutex<CoordinatorState>>,
    wait_cv: Arc<Condvar>,
    condvar_cushion_us: AtomicU64,
    desktop: OnceLock<Arc<dyn DesktopSession>>,
    probe_executor: ProbeExecutor,
    cleanup_executor: ProbeExecutor,
    #[cfg(test)]
    after_expand_hook: Mutex<Option<Box<dyn FnOnce() + Send>>>,
}

impl LeaseCoordinator {
    pub(crate) fn new() -> Self {
        Self {
            state: Arc::new(Mutex::new(CoordinatorState {
                generation: 0,
                next_lease_seq: 0,
                next_pause_seq: 0,
                next_waiter_id: 0,
                consumed_grants: BTreeSet::new(),
                consumed_grants_order: VecDeque::new(),
                consumed_confirmations: BTreeSet::new(),
                consumed_confirmations_order: VecDeque::new(),
                registered_confirmations: BTreeMap::new(),
                bound_targets: BTreeMap::new(),
                current_lease: None,
                emergency_lease: None,
                historical_leases: BTreeMap::new(),
                historical_leases_order: VecDeque::new(),
                acquiring_lease: None,
                binding_grants: BTreeSet::new(),
                wait_queue: VecDeque::new(),
                resume_receipts: BTreeMap::new(),
                resume_receipts_order: VecDeque::new(),
                segment_receipts: BTreeMap::new(),
                segment_receipts_order: VecDeque::new(),
                pending_cleanups: VecDeque::new(),
                running_cleanups: 0,
                cleanup_revision: 0,
            })),
            wait_cv: Arc::new(Condvar::new()),
            condvar_cushion_us: AtomicU64::new(BASE_CONDVAR_CUSHION_US),
            desktop: OnceLock::new(),
            probe_executor: ProbeExecutor::new(),
            cleanup_executor: ProbeExecutor::with_limit(MAX_CLEANUP_WORKERS),
            #[cfg(test)]
            after_expand_hook: Mutex::new(None),
        }
    }

    pub(crate) fn attach_desktop(&self, desktop: Arc<dyn DesktopSession>) {
        let _ = self.desktop.set(desktop);
    }

    fn desktop_arc_for(&self, desktop: &dyn DesktopSession) -> Option<Arc<dyn DesktopSession>> {
        let arc = self.desktop.get()?;
        let attached_data = Arc::as_ptr(arc) as *const ();
        let caller_data = (desktop as *const dyn DesktopSession) as *const ();
        if attached_data == caller_data {
            Some(Arc::clone(arc))
        } else {
            None
        }
    }

    fn run_native_probe<T: Send + 'static>(
        &self,
        desktop: &dyn DesktopSession,
        probe: ProbeDeadline,
        f: impl FnOnce(&dyn DesktopSession, &ProbeDeadline) -> T + Send + 'static,
    ) -> Result<T, PlatformError> {
        probe.check()?;
        if let Some(arc) = self.desktop_arc_for(desktop) {
            self.probe_executor.run(arc, probe, f)
        } else {
            let value = f(desktop, &probe);
            probe.check()?;
            Ok(value)
        }
    }

    #[cfg(test)]
    pub(crate) fn active_probe_workers(&self) -> usize {
        self.probe_executor.busy_workers()
    }

    #[cfg(test)]
    pub(crate) fn active_cleanup_workers(&self) -> usize {
        self.cleanup_executor.busy_workers()
    }

    #[cfg(test)]
    pub(crate) fn pending_cleanup_jobs(&self) -> usize {
        self.state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .pending_cleanups
            .len()
    }

    #[cfg(test)]
    pub(crate) fn dispatch_pending_cleanup_for_test(&self) -> bool {
        let Some(desktop) = self.desktop.get() else {
            return false;
        };
        self.dispatch_next_pending_cleanup(desktop.as_ref())
    }

    pub(crate) fn handle_desktop_capabilities_with_context(
        &self,
        desktop: &dyn DesktopSession,
        deadline: Option<Instant>,
        cancel: Option<ProbeCancel>,
    ) -> Result<CapabilitySnapshot, PlatformError> {
        let probe_ctx = ProbeDeadline::new(deadline, cancel);
        self.run_native_probe(desktop, probe_ctx, |d, p| d.capabilities_with_deadline(p))?
    }

    pub(crate) fn handle_desktop_topology_with_context(
        &self,
        desktop: &dyn DesktopSession,
        deadline: Option<Instant>,
        cancel: Option<ProbeCancel>,
    ) -> Result<DisplayTopology, PlatformError> {
        let probe_ctx = ProbeDeadline::new(deadline, cancel);
        self.run_native_probe(desktop, probe_ctx, |d, p| d.topology_with_deadline(p))?
    }

    #[cfg(test)]
    pub(crate) fn set_after_expand_hook(&self, cb: impl FnOnce() + Send + 'static) {
        *self.after_expand_hook.lock().unwrap() = Some(Box::new(cb));
    }

    pub(crate) fn notify_all(&self) {
        self.wait_cv.notify_all();
    }

    pub(crate) fn handle_emergency_stop(
        &self,
        params: &Map<String, Value>,
        desktop: &dyn DesktopSession,
    ) -> Result<EmergencyStopResult, PlatformError> {
        if !params.is_empty() {
            return Err(PlatformError::invalid_argument(
                "emergency.stop 不接受额外参数。",
            ));
        }
        self.trigger_emergency_stop(desktop)
    }

    pub(crate) fn trigger_emergency_stop(
        &self,
        desktop: &dyn DesktopSession,
    ) -> Result<EmergencyStopResult, PlatformError> {
        let mut state = self.state.lock().unwrap();
        let was_locked = desktop.emergency().state() == EmergencyState::Locked;
        let generation = desktop.emergency().trigger_lock()?;
        if !was_locked {
            state.emergency_lease = None;
        }
        self.enforce_emergency_lock_locked(&mut state, desktop);
        self.wait_cv.notify_all();
        Ok(EmergencyStopResult {
            state: EmergencyState::Locked,
            generation,
            cleanup: state.emergency_cleanup(),
        })
    }

    pub(crate) fn on_emergency_hotkey_lost(&self, desktop: &dyn DesktopSession) {
        let mut state = self.state.lock().unwrap();
        self.enforce_emergency_lock_locked(&mut state, desktop);
        self.wait_cv.notify_all();
    }

    pub(crate) fn handle_emergency_status(
        &self,
        params: &Map<String, Value>,
        desktop: &dyn DesktopSession,
        deadline: Instant,
    ) -> Result<EmergencyStatusResult, PlatformError> {
        if !params.is_empty() {
            return Err(PlatformError::invalid_argument(
                "emergency.status 不接受额外参数。",
            ));
        }
        let state = self.state.lock().unwrap();
        if Instant::now() >= deadline {
            return Err(
                PlatformError::new("DEADLINE_EXCEEDED", "急停状态查询已超时。")
                    .with_retry("afterQuery"),
            );
        }
        let emergency = desktop.emergency().snapshot();
        let (cleanup, requires_manual_takeover) = if emergency.state == EmergencyState::Locked {
            let cleanup = state.emergency_cleanup();
            let requires_manual_takeover = cleanup == CleanupOutcome::Failed
                || state.current_lease.as_ref().is_some_and(|lease| {
                    lease.state == LeaseState::Uncertain
                        && !state.has_native_cleanup()
                        && !lease_cleanup_is_scheduled(&state, lease)
                });
            (cleanup, requires_manual_takeover)
        } else {
            (CleanupOutcome::NotRequired, false)
        };
        Ok(EmergencyStatusResult {
            state: emergency.state,
            generation: emergency.generation,
            cleanup,
            requires_manual_takeover,
        })
    }

    pub(crate) fn register_emergency_confirmation(
        &self,
        expected_generation: u64,
        origin: EmergencyConfirmationOrigin,
        action: EmergencyAction,
        desktop: &dyn DesktopSession,
    ) -> Result<(String, u64), PlatformError> {
        let state;
        let scope = match action {
            EmergencyAction::Rearm => EmergencyConfirmationScope::Rearm,
            EmergencyAction::CompleteTakeover => {
                state = self.state.lock().unwrap();
                state.emergency_takeover_scope()?
            }
        };
        desktop.emergency().confirm_locally(
            expected_generation,
            EmergencyConfirmationBinding { origin, scope },
        )
    }

    pub(crate) fn handle_emergency_unlock(
        &self,
        request: EmergencyUnlock<'_>,
        desktop: &dyn DesktopSession,
        is_unavailable: &dyn Fn() -> bool,
        deadline: Instant,
    ) -> Result<EmergencyRearmResult, PlatformError> {
        let EmergencyUnlock {
            action,
            expected_generation,
            grant,
            origin,
        } = request;
        let check_active = || {
            if Instant::now() >= deadline {
                return Err(
                    PlatformError::new("DEADLINE_EXCEEDED", "急停解除请求已超时。")
                        .with_retry("afterQuery"),
                );
            }
            if is_unavailable() {
                return Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "当前 Agent 连接不可接受急停解除。",
                ));
            }
            Ok(())
        };
        let lock_active = || {
            let state = self.state.lock().unwrap();
            check_active()?;
            Ok(state)
        };
        let binding;
        let (state, prepared) = match action {
            EmergencyAction::Rearm => {
                check_active()?;
                binding = EmergencyConfirmationBinding {
                    origin,
                    scope: EmergencyConfirmationScope::Rearm,
                };
                let prepared = desktop.emergency().prepare_rearm(
                    expected_generation,
                    grant,
                    &binding,
                    deadline,
                )?;
                (lock_active()?, prepared)
            }
            EmergencyAction::CompleteTakeover => {
                let state = lock_active()?;
                binding = EmergencyConfirmationBinding {
                    origin,
                    scope: state.emergency_takeover_scope()?,
                };
                (state, None)
            }
        };
        if action == EmergencyAction::Rearm
            && (state.current_lease.is_some()
                || !matches!(
                    state.emergency_cleanup(),
                    CleanupOutcome::Succeeded | CleanupOutcome::NotRequired
                ))
        {
            return Err(
                PlatformError::new("RESOURCE_DENIED", "急停输入清理尚未确认。")
                    .with_retry("afterQuery"),
            );
        }
        let mut state = if action == EmergencyAction::CompleteTakeover {
            desktop.emergency().check_confirmation(
                expected_generation,
                grant,
                &binding,
                deadline,
            )?;
            drop(state);
            let probe = ProbeDeadline::new(
                Some(deadline.min(Instant::now() + MONITOR_PROBE_TIMEOUT)),
                None,
            );
            self.run_native_probe(desktop, probe, |d, p| {
                d.emitter().verify_takeover_input_state(p)
            })??;
            let state = self.state.lock().unwrap();
            if is_unavailable() || state.emergency_takeover_scope()? != binding.scope {
                return Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "人工接管核验期间急停对象或连接已变化。",
                )
                .with_retry("afterQuery"));
            }
            state
        } else {
            state
        };
        let generation = match prepared {
            Some(commit) => commit()?,
            None => desktop
                .emergency()
                .rearm(expected_generation, grant, &binding, deadline)?,
        };
        if action == EmergencyAction::CompleteTakeover {
            let mut lease = state.current_lease.take().unwrap();
            state.generation += 1;
            lease.generation = state.generation;
            lease.set_state(LeaseState::Released);
            lease.held_inputs.clear();
            if matches!(
                lease.cleanup,
                CleanupOutcome::Pending | CleanupOutcome::Failed
            ) {
                lease.cleanup = CleanupOutcome::Succeeded;
            }
            lease.reason = Some("MANUAL_TAKEOVER_CONFIRMED".to_owned());
            state.record_historical_lease(&lease);
        }
        state.emergency_lease = None;
        self.wait_cv.notify_all();
        Ok(EmergencyRearmResult {
            state: EmergencyState::Armed,
            generation,
        })
    }

    pub(crate) fn drive_expiry_loop(&self, desktop: &dyn DesktopSession, stop: &StopSignal) {
        let mut state = self.state.lock().unwrap();
        while !stop.is_triggered() {
            drop(state);
            let dispatched_cleanup = self.dispatch_next_pending_cleanup(desktop);
            state = self
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            if dispatched_cleanup {
                let (guard, _) = self
                    .wait_cv
                    .wait_timeout(state, Duration::from_millis(5))
                    .unwrap_or_else(std::sync::PoisonError::into_inner);
                state = guard;
                continue;
            }
            let emergency_locked = self.enforce_emergency_lock_locked(&mut state, desktop);
            self.refresh_lease_expiry_locked(&mut state, desktop);
            let now_us = desktop.clock().now_us();
            let sleep_us = if let Some(lease) = state.current_lease.as_ref() {
                if emergency_locked && lease.state != LeaseState::Uncertain {
                    lease.cancel_active_probes();
                    self.wait_cv.notify_all();
                    5_000
                } else {
                    let mut deadline_us = lease.expires_at_us;
                    if lease.state == LeaseState::Paused
                        && let Some(pause_limit) = lease.pause_expires_at_us
                    {
                        deadline_us = deadline_us.min(pause_limit);
                    }
                    let rem_us = deadline_us.saturating_sub(now_us);
                    if rem_us == 0
                        && (lease.in_flight.is_some()
                            || lease.resuming
                            || lease.pause_probing
                            || lease.has_active_probes())
                    {
                        lease.cancel_active_probes();
                        self.wait_cv.notify_all();
                        5_000
                    } else if lease.state == LeaseState::Active {
                        rem_us.clamp(5_000, 25_000)
                    } else {
                        rem_us.clamp(5_000, 50_000)
                    }
                }
            } else if !state.wait_queue.is_empty() {
                25_000
            } else {
                50_000
            };
            let (guard, _) = self
                .wait_cv
                .wait_timeout(state, Duration::from_micros(sleep_us))
                .unwrap();
            state = guard;
        }
    }

    pub(crate) fn drive_target_monitor_loop(
        &self,
        desktop: &dyn DesktopSession,
        stop: &StopSignal,
    ) {
        let mut state = self.state.lock().unwrap();
        while !stop.is_triggered() {
            drop(state);
            let dispatched_cleanup = self.dispatch_next_pending_cleanup(desktop);
            state = self
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            if dispatched_cleanup {
                let (guard, _) = self
                    .wait_cv
                    .wait_timeout(state, Duration::from_millis(5))
                    .unwrap_or_else(std::sync::PoisonError::into_inner);
                state = guard;
                continue;
            }
            let emergency_locked = desktop.emergency().state() == EmergencyState::Locked;
            if !emergency_locked {
                state = self.monitor_active_lease_targets_if_needed(state, desktop, stop);
                if !stop.is_triggered() {
                    state = self.pause_on_ordinary_input(state, desktop, stop);
                }
            }
            if stop.is_triggered() {
                break;
            }
            let sleep_us = if !emergency_locked
                && state
                    .current_lease
                    .as_ref()
                    .is_some_and(|l| l.state == LeaseState::Active)
            {
                25_000
            } else {
                50_000
            };
            let (guard, _) = self
                .wait_cv
                .wait_timeout(state, Duration::from_micros(sleep_us))
                .unwrap();
            state = guard;
        }
    }

    fn enforce_emergency_lock_locked(
        &self,
        state: &mut CoordinatorState,
        desktop: &dyn DesktopSession,
    ) -> bool {
        let emergency = desktop.emergency().snapshot();
        if emergency.state == EmergencyState::Locked {
            let mut changed = false;
            if !state.wait_queue.is_empty() {
                state.wait_queue.clear();
                changed = true;
            }
            if !state.registered_confirmations.is_empty() {
                state.registered_confirmations.clear();
                changed = true;
            }
            if let Some(cancel) = &state.acquiring_lease {
                cancel.cancel();
            }
            let mut notify_active_work = false;
            if let Some(lease) = state.current_lease.as_ref() {
                if state.emergency_lease.as_deref() != Some(lease.lease_id.as_str()) {
                    state.emergency_lease = Some(lease.lease_id.clone());
                }
                if lease.in_flight.is_none()
                    && !lease.resuming
                    && !lease.pause_probing
                    && !lease.release_pending
                    && lease.can_revoke()
                {
                    self.revoke_current_lease_locked(state, desktop, "EMERGENCY_LOCKED");
                    changed = true;
                } else if lease.state != LeaseState::Uncertain
                    && (lease.in_flight.is_some()
                        || lease.resuming
                        || lease.pause_probing
                        || lease.has_active_probes())
                {
                    lease.cancel_active_probes();
                    notify_active_work = true;
                }
            }
            if changed || notify_active_work {
                self.wait_cv.notify_all();
            }
            return true;
        }

        let mut changed = false;
        let emg_gen = emergency.generation;
        let prev_waiters = state.wait_queue.len();
        state
            .wait_queue
            .retain(|waiter| waiter.emergency_generation == emg_gen);
        if state.wait_queue.len() != prev_waiters {
            changed = true;
        }
        let mut notify_active_work = false;
        if let Some(lease) = state.current_lease.as_ref()
            && lease.emergency_generation != emg_gen
            && lease.can_revoke()
        {
            if !state.registered_confirmations.is_empty() {
                state.registered_confirmations.clear();
                changed = true;
            }
            if lease.in_flight.is_none()
                && !lease.resuming
                && !lease.pause_probing
                && !lease.release_pending
            {
                self.revoke_current_lease_locked(state, desktop, "EMERGENCY_LOCKED");
                changed = true;
            } else if lease.in_flight.is_some()
                || lease.resuming
                || lease.pause_probing
                || lease.has_active_probes()
            {
                lease.cancel_active_probes();
                notify_active_work = true;
            }
        }
        if changed || notify_active_work {
            self.wait_cv.notify_all();
        }
        false
    }

    fn pause_on_ordinary_input<'a>(
        &'a self,
        state: MutexGuard<'a, CoordinatorState>,
        desktop: &dyn DesktopSession,
        stop: &StopSignal,
    ) -> MutexGuard<'a, CoordinatorState> {
        let Some(lease) = state.current_lease.as_ref() else {
            return state;
        };
        if lease.state != LeaseState::Active
            || lease.release_pending
            || lease.release_waiters > 0
            || lease.resuming
            || lease.pause_probing
            || !lease.ordinary_input_pending(desktop)
        {
            return state;
        }
        if lease.in_flight.is_some() {
            // The segment worker owns its cursor and pauses at the event boundary.
            self.wait_cv.notify_all();
            return state;
        }
        let ctx = SessionContext {
            agent_epoch: lease.agent_epoch.clone(),
            session_id: lease.owner_session.clone(),
            workspace_id: lease.owner_workspace.clone(),
        };
        let id = lease.lease_id.clone();
        let generation = lease.generation;
        self.finalize_or_uncertain_pausing(
            state,
            &id,
            generation,
            &ctx,
            desktop,
            ProbeDeadline::new(
                Some(Instant::now() + MONITOR_PROBE_TIMEOUT),
                Some(stop.probe_cancel()),
            ),
        )
    }

    fn monitor_active_lease_targets_if_needed<'a>(
        &'a self,
        mut state: MutexGuard<'a, CoordinatorState>,
        desktop: &dyn DesktopSession,
        stop: &StopSignal,
    ) -> MutexGuard<'a, CoordinatorState> {
        let probe = match build_active_target_probe_locked(&state) {
            None => return state,
            Some(Ok(probe)) => probe,
            Some(Err((_, reason))) => {
                if let Some(lease) = state.current_lease.as_mut() {
                    if lease.in_flight.is_none() {
                        let owner_ctx = SessionContext {
                            agent_epoch: lease.agent_epoch.clone(),
                            session_id: lease.owner_session.clone(),
                            workspace_id: lease.owner_workspace.clone(),
                        };
                        let lease_id = lease.lease_id.clone();
                        let generation = lease.generation;
                        return self.pause_active_lease_on_drift(
                            state,
                            &lease_id,
                            generation,
                            &owner_ctx,
                            desktop,
                            reason,
                            ProbeDeadline::new(
                                Some(Instant::now() + MONITOR_PROBE_TIMEOUT),
                                Some(stop.probe_cancel()),
                            ),
                        );
                    } else if let Some(ref mut flight) = lease.in_flight {
                        flight.pause_requested = true;
                        flight.drift_pause_reason.get_or_insert(reason);
                        self.wait_cv.notify_all();
                    }
                }
                return state;
            }
        };

        let probe_meta_id = probe.lease_id.clone();
        let probe_meta_gen = probe.generation;
        let probe_meta_rev = probe.control_revision;
        let probe_meta_epoch = probe.agent_epoch.clone();
        let probe_meta_session = probe.session_id.clone();
        let probe_meta_workspace = probe.workspace_id.clone();
        let stop_cancel = stop.probe_cancel();
        let (mon_probe_id, mon_call_cancel) = arm_call_probe_cancel(
            &mut state,
            &probe_meta_id,
            probe_meta_gen,
            Some(&stop_cancel),
        );
        drop(state);
        let mut mon_guard = CallProbeGuard::active(
            self,
            &probe_meta_id,
            probe_meta_gen,
            mon_probe_id,
            mon_call_cancel.clone(),
        );
        let probe_ctx = ProbeDeadline::new(
            Some(Instant::now() + MONITOR_PROBE_TIMEOUT),
            Some(mon_call_cancel),
        );
        let probe_res = self.run_native_probe(desktop, probe_ctx, move |d, p| {
            probe_active_targets_unlocked(d, &probe, p)
        });
        mon_guard.disarm();
        state = self.state.lock().unwrap();
        clear_call_probe_cancel(&mut state, &probe_meta_id, probe_meta_gen, mon_probe_id);

        if stop.is_triggered() {
            return state;
        }
        if self.enforce_emergency_lock_locked(&mut state, desktop) {
            return state;
        }
        self.refresh_lease_expiry_locked(&mut state, desktop);

        let still_active = state.current_lease.as_ref().is_some_and(|l| {
            l.lease_id == probe_meta_id
                && l.generation == probe_meta_gen
                && l.control_revision == probe_meta_rev
                && l.state == LeaseState::Active
                && !l.resuming
                && !l.pause_probing
                && !l.release_pending
        });
        if !still_active {
            return state;
        }

        let probe_outcome = match probe_res {
            Ok(inner) => inner,
            Err(_) => return state,
        };

        match probe_outcome {
            Ok(live_targets) => {
                if let Some(lease) = state.current_lease.as_mut()
                    && lease.baseline_targets.is_none()
                {
                    lease.baseline_targets = Some(live_targets);
                }
            }
            Err((err, _))
                if matches!(
                    err.code,
                    "DEADLINE_EXCEEDED" | "SESSION_UNAVAILABLE" | "DESKTOP_BUSY"
                ) =>
            {
                return state;
            }
            Err((_, reason)) => {
                let in_flight_now = state
                    .current_lease
                    .as_ref()
                    .is_some_and(|l| l.in_flight.is_some());
                if !in_flight_now {
                    let owner_ctx = SessionContext {
                        agent_epoch: probe_meta_epoch,
                        session_id: probe_meta_session,
                        workspace_id: probe_meta_workspace,
                    };
                    return self.pause_active_lease_on_drift(
                        state,
                        &probe_meta_id,
                        probe_meta_gen,
                        &owner_ctx,
                        desktop,
                        reason,
                        ProbeDeadline::new(
                            Some(Instant::now() + MONITOR_PROBE_TIMEOUT),
                            Some(stop.probe_cancel()),
                        ),
                    );
                } else if let Some(lease) = state.current_lease.as_mut()
                    && let Some(ref mut flight) = lease.in_flight
                {
                    flight.pause_requested = true;
                    flight.drift_pause_reason.get_or_insert(reason);
                    self.wait_cv.notify_all();
                }
            }
        }
        state
    }

    #[cfg(test)]
    pub(crate) fn register_confirmation(
        &self,
        grant: impl Into<String>,
        record: RegisteredConfirmation,
    ) -> Result<(), PlatformError> {
        let mut state = self.state.lock().unwrap();
        let active_lease_id = state.current_lease.as_ref().map(|l| l.lease_id.clone());
        if state.registered_confirmations.len() >= MAX_REGISTERED_CONFIRMATIONS {
            state
                .registered_confirmations
                .retain(|_, v| active_lease_id.as_deref() == Some(v.lease_id.as_str()));
            if state.registered_confirmations.len() >= MAX_REGISTERED_CONFIRMATIONS {
                return Err(PlatformError::new(
                    "LIMIT_EXCEEDED",
                    "恢复确认授权表已达上限。",
                ));
            }
        }
        state.registered_confirmations.insert(grant.into(), record);
        Ok(())
    }

    pub(crate) fn register_host_confirmation(
        &self,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        claim: &ConfirmationClaim,
    ) -> Result<(String, u64), PlatformError> {
        if claim.purpose != "lease.resume" {
            return Err(PlatformError::invalid_argument(
                "确认声明 purpose 必须为 lease.resume。",
            ));
        }
        if !(1..=60_000).contains(&claim.ttl_ms) {
            return Err(PlatformError::invalid_argument(
                "确认声明 ttlMs 必须在 1..=60000 之间。",
            ));
        }
        if claim.workspace_id != ctx.workspace_id || claim.agent_epoch != ctx.agent_epoch {
            return Err(PlatformError::new(
                "ACCESS_DENIED",
                "确认声明会话工作空间或代次不匹配。",
            ));
        }
        validate_identifier(&claim.lease_id, "leaseId")?;
        validate_identifier(&claim.pause_id, "pauseId")?;
        if !is_hex(&claim.checkpoint_hash) || !is_hex(&claim.resume_plan_hash) {
            return Err(PlatformError::invalid_argument(
                "确认声明摘要字段必须为 64 位小写十六进制字符串。",
            ));
        }
        if let Some(ref token) = claim.restore_target_token {
            validate_identifier(token, "restoreTargetToken")?;
        }
        if let Some(ref ptr) = claim.pointer_to_restore {
            ptr.validate()?;
        }

        let mut state = self.state.lock().unwrap();
        if self.enforce_emergency_lock_locked(&mut state, desktop) {
            ensure_lease_caller_authorized(&state, &claim.lease_id, ctx)?;
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "桌面处于急停锁定状态，无法登记本地确认授权。",
            ));
        }
        self.refresh_lease_expiry_locked(&mut state, desktop);

        let now_us = desktop.clock().now_us();
        let (pause_expires_at_us, lease_expires_at_us, snap) = {
            let lease =
                require_active_owner_lease_mut(&mut state, &claim.lease_id, claim.generation, ctx)?;
            if lease.state != LeaseState::Paused {
                return Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "仅处于 paused 状态的租约允许登记本地确认授权。",
                ));
            }
            let Some(snap) = lease.pause_snapshot.clone() else {
                return Err(PlatformError::new(
                    "INTERNAL_ERROR",
                    "暂停租约缺少实时检查点。",
                ));
            };
            if snap.pause_id != claim.pause_id
                || snap.checkpoint_hash != claim.checkpoint_hash
                || snap.agent_epoch != claim.agent_epoch
            {
                return Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "确认声明与当前暂停检查点不匹配。",
                ));
            }
            (lease.pause_expires_at_us, lease.expires_at_us, snap)
        };

        let requires_restore_target =
            !snap.held_inputs.is_empty() || claim.pointer_to_restore.is_some();
        if requires_restore_target && claim.restore_target_token.is_none() {
            return Err(PlatformError::invalid_argument(
                "包含指针或持有输入恢复的确认声明必须绑定 restoreTargetToken。",
            ));
        }
        if let Some(ref token) = claim.restore_target_token
            && (snap.input_target_token.as_deref() != Some(token.as_str())
                || !snap.targets.iter().any(|t| t.target_token == *token))
        {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "确认声明的 restoreTargetToken 与暂停检查点输入目标不匹配。",
            ));
        }
        if let Some(ref ptr) = claim.pointer_to_restore
            && *ptr != snap.pointer
        {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "确认声明的 pointerToRestore 与暂停检查点指针位置不匹配。",
            ));
        }
        if claim.restore_target_token.is_none()
            && claim.pointer_to_restore.is_none()
            && snap.held_inputs.is_empty()
        {
            return Err(PlatformError::invalid_argument(
                "该暂停检查点与继续计划无需本地确认授权。",
            ));
        }

        // The signed plan is one-use. A later heartbeat must not extend its lifetime.
        let target_ms = paused_target_limit_ms(&state, current_utc_nanos())?;
        let requested_exp = now_us
            .saturating_add(claim.ttl_ms.min(target_ms) * 1_000)
            .min(lease_expires_at_us);
        if requested_exp.saturating_sub(now_us) < 1_000 {
            return Err(PlatformError::new(
                "LEASE_EXPIRED",
                "原租约剩余时间不足以登记继续确认。",
            ));
        }
        let expires_at_us = match pause_expires_at_us {
            Some(limit) => {
                if now_us >= limit {
                    return Err(PlatformError::new(
                        "LEASE_EXPIRED",
                        "暂停租约保留期限已到期。",
                    ));
                }
                requested_exp.min(limit)
            }
            None => requested_exp,
        };
        let expires_in_ms = expires_at_us
            .saturating_sub(now_us)
            .div_ceil(1_000)
            .clamp(1, 60_000);

        let mut grant_bytes = [0_u8; 32];
        getrandom::fill(&mut grant_bytes)
            .map_err(|_| PlatformError::new("INTERNAL_ERROR", "无法生成随机本地确认授权令牌。"))?;
        let mut grant = String::with_capacity(64);
        for byte in grant_bytes {
            use std::fmt::Write as _;
            let _ = write!(&mut grant, "{byte:02x}");
        }

        let active_lease_id = state.current_lease.as_ref().map(|l| l.lease_id.clone());
        if state.registered_confirmations.len() >= MAX_REGISTERED_CONFIRMATIONS {
            state.registered_confirmations.retain(|_, v| {
                now_us < v.expires_at_us && active_lease_id.as_deref() == Some(v.lease_id.as_str())
            });
            if state.registered_confirmations.len() >= MAX_REGISTERED_CONFIRMATIONS {
                return Err(PlatformError::new(
                    "LIMIT_EXCEEDED",
                    "恢复确认授权表已达上限。",
                ));
            }
        }

        state.registered_confirmations.insert(
            grant.clone(),
            RegisteredConfirmation {
                owner_workspace: ctx.workspace_id.clone(),
                lease_id: claim.lease_id.clone(),
                pause_id: claim.pause_id.clone(),
                agent_epoch: claim.agent_epoch.clone(),
                generation: claim.generation,
                checkpoint_hash: claim.checkpoint_hash.clone(),
                resume_plan_hash: claim.resume_plan_hash.clone(),
                restore_target_token: claim.restore_target_token.clone(),
                pointer_to_restore: claim.pointer_to_restore.clone(),
                expires_at_us,
            },
        );
        Ok((grant, expires_in_ms))
    }

    #[cfg(test)]
    pub(crate) fn wait_queue_len(&self) -> usize {
        self.state.lock().unwrap().wait_queue.len()
    }

    #[cfg(test)]
    pub(crate) fn wait_for_release_waiter(&self, lease_id: &str, timeout: Duration) -> bool {
        let waiting = |state: &CoordinatorState| {
            state
                .current_lease
                .as_ref()
                .is_some_and(|lease| lease.lease_id == lease_id && lease.release_waiters > 0)
        };
        let (state, _) = self
            .wait_cv
            .wait_timeout_while(self.state.lock().unwrap(), timeout, |state| !waiting(state))
            .unwrap();
        waiting(&state)
    }

    fn refresh_lease_expiry_locked(
        &self,
        state: &mut CoordinatorState,
        desktop: &dyn DesktopSession,
    ) {
        let now_us = desktop.clock().now_us();
        let expired = match state.current_lease.as_ref() {
            Some(lease)
                if lease.state == LeaseState::Active
                    && lease.in_flight.is_none()
                    && !lease.release_pending =>
            {
                now_us >= lease.expires_at_us
            }
            Some(lease)
                if (lease.state == LeaseState::Paused
                    || (lease.state == LeaseState::Uncertain && lease.can_revoke()))
                    && !lease.resuming
                    && !lease.release_pending =>
            {
                now_us >= lease.expires_at_us
                    || lease
                        .pause_expires_at_us
                        .is_some_and(|limit| now_us >= limit)
            }
            Some(lease)
                if lease.state == LeaseState::Pausing
                    && lease.in_flight.is_none()
                    && !lease.release_pending =>
            {
                now_us >= lease.expires_at_us
            }
            _ => false,
        };

        if expired {
            self.revoke_current_lease_locked(state, desktop, "LEASE_EXPIRED");
            self.wait_cv.notify_all();
        }
    }

    pub(crate) fn on_session_closed(&self, session_id: &str, desktop: &dyn DesktopSession) {
        let mut state = self.state.lock().unwrap();
        state
            .wait_queue
            .retain(|entry| entry.session_id != session_id);
        let mut waited_lease: Option<(String, u64)> = None;
        while let Some(lease) = state.current_lease.as_mut()
            && lease.owner_session == session_id
            && lease.state != LeaseState::Uncertain
            && (lease.in_flight.is_some() || lease.resuming)
        {
            if waited_lease
                .as_ref()
                .is_none_or(|(lid, lgen)| *lid != lease.lease_id || *lgen != lease.generation)
            {
                lease.release_waiters += 1;
                waited_lease = Some((lease.lease_id.clone(), lease.generation));
            }
            lease.cancel_active_probes();
            self.wait_cv.notify_all();
            let (guard, _) = self
                .wait_cv
                .wait_timeout(state, Duration::from_millis(10))
                .unwrap();
            state = guard;
        }
        if let Some((lid, lgen)) = waited_lease
            && let Some(lease) = state.current_lease.as_mut()
            && lease.lease_id == lid
            && lease.generation == lgen
        {
            lease.release_waiters = lease.release_waiters.saturating_sub(1);
        }
        let should_release = state
            .current_lease
            .as_ref()
            .is_some_and(|lease| lease.owner_session == session_id && lease.can_revoke());

        if should_release {
            self.revoke_current_lease_locked(&mut state, desktop, "SESSION_CLOSED");
        }
        self.wait_cv.notify_all();
    }

    #[cfg(test)]
    pub(crate) fn handle_target_bind(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
    ) -> Result<TargetBindResult, PlatformError> {
        self.handle_target_bind_with_context(params, ctx, desktop, None, None)
    }

    pub(crate) fn handle_target_bind_with_context(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        deadline: Option<Instant>,
        cancel: Option<ProbeCancel>,
    ) -> Result<TargetBindResult, PlatformError> {
        if params.len() != 1 || !params.contains_key("selectionGrant") {
            return Err(PlatformError::invalid_argument(
                "target.bind 参数必须仅包含 selectionGrant。",
            ));
        }
        let selection_grant = require_non_empty_string(params, "selectionGrant")?;
        let probe_ctx = ProbeDeadline::new(deadline, cancel);

        let mut binding_guard = BindingGrantGuard::inactive(self, selection_grant.clone());
        {
            let mut state = self.state.lock().unwrap();
            if state.consumed_grants.contains(&selection_grant)
                || state.binding_grants.contains(&selection_grant)
            {
                return Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "目标选择授权已消耗或无效。",
                ));
            }
            state.binding_grants.insert(selection_grant.clone());
            binding_guard.arm();
        }

        let grant_for_probe = selection_grant.clone();
        let (descriptor, expires_at_ns, topology, display_click, synthetic) = self
            .run_native_probe(desktop, probe_ctx, move |d, p| {
                let (descriptor, scope, synthetic) = bind_target_selection(d, &grant_for_probe, p)?;
                let expires_at_ns = parse_utc_timestamp_nanos(&descriptor.expires_at)?;
                if expires_at_ns <= current_utc_nanos() {
                    return Err(PlatformError::new(
                        "RESOURCE_DENIED",
                        "目标选择授权已超过有效期。",
                    ));
                }
                let topology = selection_topology(d, descriptor.kind, scope.as_ref(), p)?;
                let display_click =
                    scope.filter(|_| d.targets().permits_display_click(&descriptor.token));
                Ok((
                    descriptor,
                    expires_at_ns,
                    topology,
                    display_click,
                    synthetic,
                ))
            })??;

        let result = TargetBindResult {
            target_token: descriptor.token.0.clone(),
            display_name: descriptor.display_name.clone(),
            kind: descriptor.kind,
            expires_at: descriptor.expires_at.clone(),
            topology,
        };
        result.validate()?;

        let mut state = self.state.lock().unwrap();
        state.binding_grants.remove(&selection_grant);
        binding_guard.disarm();

        let now_ns = current_utc_nanos();
        if state.consumed_grants.contains(&selection_grant) || expires_at_ns <= now_ns {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "目标选择授权已消耗或超过有效期。",
            ));
        }

        if let Some(existing) = state.bound_targets.get(&descriptor.token.0) {
            if matches!(
                existing.descriptor.kind,
                TargetKind::Desktop | TargetKind::Display
            ) || matches!(descriptor.kind, TargetKind::Desktop | TargetKind::Display)
            {
                return Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "显示目标令牌不能重新绑定到其他选择授权。",
                ));
            }
            let referenced_by_lease = state
                .current_lease
                .as_ref()
                .is_some_and(|lease| lease.targets.contains(&descriptor.token.0));
            if existing.owner_workspace != ctx.workspace_id
                && (referenced_by_lease || existing.expires_at_ns > now_ns)
            {
                return Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "目标令牌已被其他工作空间占用。",
                ));
            }
            if referenced_by_lease && existing.synthetic != synthetic {
                return Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "租约持有的目标来源已变化。",
                ));
            }
        }

        if !state.bound_targets.contains_key(&descriptor.token.0)
            && state.bound_targets.len() >= MAX_BOUND_TARGETS
        {
            let active_targets: BTreeSet<String> = state
                .current_lease
                .as_ref()
                .map(|l| l.targets.iter().cloned().collect())
                .unwrap_or_default();
            state
                .bound_targets
                .retain(|tok, entry| active_targets.contains(tok) || entry.expires_at_ns > now_ns);
            if state.bound_targets.len() >= MAX_BOUND_TARGETS {
                return Err(PlatformError::new(
                    "LIMIT_EXCEEDED",
                    "已绑定目标令牌数量超过上限。",
                ));
            }
        }

        state.record_consumed_grant(selection_grant);
        state.bound_targets.insert(
            descriptor.token.0.clone(),
            BoundTarget {
                descriptor,
                display_click,
                expires_at_ns,
                owner_workspace: ctx.workspace_id.clone(),
                synthetic,
            },
        );
        Ok(result)
    }

    #[cfg(test)]
    pub(crate) fn handle_lease_acquire(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        is_draining: impl Fn() -> bool,
        deadline_ms: u64,
    ) -> Result<LeaseAcquireResult, PlatformError> {
        let closing = AtomicBool::new(false);
        self.handle_lease_acquire_with_close(
            params,
            ctx,
            desktop,
            is_draining,
            &closing,
            deadline_ms,
        )
    }

    #[cfg(test)]
    pub(crate) fn handle_lease_acquire_with_close(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        is_draining: impl Fn() -> bool,
        session_closing: &AtomicBool,
        deadline_ms: u64,
    ) -> Result<LeaseAcquireResult, PlatformError> {
        self.handle_lease_acquire_with_close_and_cancel(
            params,
            ctx,
            desktop,
            is_draining,
            session_closing,
            Instant::now() + Duration::from_millis(deadline_ms),
            None,
        )
    }

    #[allow(clippy::too_many_arguments)]
    pub(crate) fn handle_lease_acquire_with_close_and_cancel(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        is_draining: impl Fn() -> bool,
        session_closing: &AtomicBool,
        deadline: Instant,
        cancel: Option<ProbeCancel>,
    ) -> Result<LeaseAcquireResult, PlatformError> {
        let probe_ctx = ProbeDeadline::new(Some(deadline), cancel);
        probe_ctx.check()?;
        for key in params.keys() {
            if !matches!(
                key.as_str(),
                "runId" | "targets" | "waitMs" | "interruptPolicy"
            ) {
                return Err(PlatformError::invalid_argument(format!(
                    "lease.acquire 包含未知参数字段：{key}"
                )));
            }
        }
        let run_id = require_non_empty_string(params, "runId")?;
        let wait_ms = require_u64_in_range(params, "waitMs", 0, 60_000)?;
        let interrupt_policy = match params.get("interruptPolicy") {
            None => InterruptPolicy::Pause,
            Some(Value::String(s)) if s == "pause" => InterruptPolicy::Pause,
            Some(Value::String(s)) if s == "ignore" => InterruptPolicy::Ignore,
            Some(_) => {
                return Err(PlatformError::invalid_argument(
                    "interruptPolicy 取值无效。",
                ));
            }
        };

        let Some(targets_val) = params.get("targets").and_then(Value::as_array) else {
            return Err(PlatformError::invalid_argument(
                "lease.acquire 的 targets 必须为数组。",
            ));
        };
        if targets_val.is_empty() || targets_val.len() > 32 {
            return Err(PlatformError::invalid_argument(
                "lease.acquire 的 targets 数量必须在 1..=32 之间。",
            ));
        }
        let mut targets = Vec::with_capacity(targets_val.len());
        let mut seen_targets = BTreeSet::new();
        for item in targets_val {
            let Some(token) = item.as_str() else {
                return Err(PlatformError::invalid_argument(
                    "targets 元素必须为字符串。",
                ));
            };
            validate_identifier(token, "targets")?;
            if !seen_targets.insert(token.to_owned()) {
                return Err(PlatformError::invalid_argument(
                    "lease.acquire 的 targets 不允许重复目标令牌。",
                ));
            }
            targets.push(token.to_owned());
        }

        if is_draining() {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "Agent 正在排空，拒绝新租约请求。",
            ));
        }
        let emergency = desktop.emergency().snapshot();

        let wall_start = Instant::now();
        let wall_wait_budget = Duration::from_millis(wait_ms);
        // Declared before `state` so `state` always drops first if unwinding occurs.
        let mut acquiring_guard = AcquiringLeaseGuard::inactive(self);
        let mut state = self.state.lock().unwrap();
        probe_ctx.check()?;
        let expected_emg_gen = emergency.generation;
        let locked = self.enforce_emergency_lock_locked(&mut state, desktop);
        let has_native_hotkey = matches!(desktop.os(), PlatformOs::Windows | PlatformOs::Macos)
            || desktop.emergency().native_hotkey_selected();
        if has_native_hotkey {
            state.require_input_readiness(desktop, &targets)?;
        }
        if locked
            || emergency.state == EmergencyState::Locked
            || desktop.emergency().generation() != expected_emg_gen
        {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "桌面处于急停锁定状态，无法获取租约。",
            ));
        }
        self.refresh_lease_expiry_locked(&mut state, desktop);
        let mut bound_fallbacks =
            collect_acquirable_target_fallbacks_locked(&state, &ctx.workspace_id, &targets)?;
        if !has_native_hotkey {
            state.require_input_readiness(desktop, &targets)?;
        }

        let unresolved_lease_cleanup = state.current_lease.as_ref().is_some_and(|lease| {
            lease.state == LeaseState::Uncertain
                && (wait_ms == 0 || !lease_cleanup_is_scheduled(&state, lease))
        });
        if unresolved_lease_cleanup {
            return Err(PlatformError::new(
                "EFFECT_UNCERTAIN",
                "上一桌面租约输入清理未确认，拒绝授予新租约。",
            )
            .with_retry("afterQuery"));
        }

        if state.current_lease.is_some()
            || state.acquiring_lease.is_some()
            || !state.wait_queue.is_empty()
        {
            if wait_ms == 0 {
                return Err(
                    PlatformError::new("DESKTOP_BUSY", "当前交互桌面已被其他运行占用。")
                        .with_retry("afterQuery"),
                );
            }
            if state.wait_queue.len() >= MAX_WAIT_QUEUE {
                return Err(
                    PlatformError::new("LIMIT_EXCEEDED", "桌面租约等待队列已达上限。")
                        .with_retry("afterQuery"),
                );
            }

            state.next_waiter_id += 1;
            let waiter_id = state.next_waiter_id;
            state.wait_queue.push_back(WaitEntry {
                waiter_id,
                session_id: ctx.session_id.clone(),
                emergency_generation: expected_emg_gen,
            });

            let clock_start_us = desktop.clock().now_us();
            let clock_wait_budget_us = wait_ms.saturating_mul(1_000);

            loop {
                let wall_elapsed = wall_start.elapsed();
                let clock_elapsed_us = desktop.clock().now_us().saturating_sub(clock_start_us);
                if Instant::now() >= deadline {
                    state.wait_queue.retain(|w| w.waiter_id != waiter_id);
                    self.wait_cv.notify_all();
                    return Err(PlatformError::new(
                        "DEADLINE_EXCEEDED",
                        "等待桌面租约超出请求 deadlineMs 时限。",
                    )
                    .with_retry("afterQuery"));
                }
                if wall_elapsed >= wall_wait_budget || clock_elapsed_us >= clock_wait_budget_us {
                    state.wait_queue.retain(|w| w.waiter_id != waiter_id);
                    self.wait_cv.notify_all();
                    return Err(PlatformError::new(
                        "DESKTOP_BUSY",
                        "等待桌面租约超时，当前桌面仍被占用。",
                    )
                    .with_retry("afterQuery"));
                }
                if session_closing.load(Ordering::Acquire) {
                    state.wait_queue.retain(|w| w.waiter_id != waiter_id);
                    self.wait_cv.notify_all();
                    return Err(PlatformError::session_unavailable(
                        "会话已关闭，取消租约等待。",
                    ));
                }
                if self.enforce_emergency_lock_locked(&mut state, desktop)
                    || desktop.emergency().generation() != expected_emg_gen
                {
                    state.wait_queue.retain(|w| w.waiter_id != waiter_id);
                    self.wait_cv.notify_all();
                    return Err(PlatformError::new(
                        "RESOURCE_DENIED",
                        "桌面进入急停锁定状态，取消租约等待。",
                    ));
                }
                if is_draining() {
                    state.wait_queue.retain(|w| w.waiter_id != waiter_id);
                    self.wait_cv.notify_all();
                    return Err(PlatformError::new(
                        "RESOURCE_DENIED",
                        "Agent 正在排空，取消租约等待。",
                    ));
                }
                let still_queued = state.wait_queue.iter().any(|w| w.waiter_id == waiter_id);
                if !still_queued {
                    self.wait_cv.notify_all();
                    return Err(PlatformError::session_unavailable(
                        "会话已关闭，取消租约等待。",
                    ));
                }

                self.refresh_lease_expiry_locked(&mut state, desktop);

                let unresolved_lease_cleanup = state.current_lease.as_ref().is_some_and(|lease| {
                    lease.state == LeaseState::Uncertain
                        && !lease_cleanup_is_scheduled(&state, lease)
                });
                if unresolved_lease_cleanup {
                    state.wait_queue.retain(|w| w.waiter_id != waiter_id);
                    self.wait_cv.notify_all();
                    return Err(PlatformError::new(
                        "EFFECT_UNCERTAIN",
                        "上一桌面租约输入清理未确认，拒绝授予新租约。",
                    )
                    .with_retry("afterQuery"));
                }

                let is_head = state
                    .wait_queue
                    .front()
                    .is_some_and(|front| front.waiter_id == waiter_id);
                if state.current_lease.is_none() && state.acquiring_lease.is_none() && is_head {
                    state.wait_queue.pop_front();
                    break;
                }

                let remaining_wall = wall_wait_budget
                    .saturating_sub(wall_elapsed)
                    .min(deadline.saturating_duration_since(Instant::now()));
                let slice = remaining_wall.min(Duration::from_millis(10));
                let (guard, _) = self.wait_cv.wait_timeout(state, slice).unwrap();
                state = guard;
            }

            bound_fallbacks = match collect_acquirable_target_fallbacks_locked(
                &state,
                &ctx.workspace_id,
                &targets,
            ) {
                Ok(fallbacks) => fallbacks,
                Err(err) => {
                    self.wait_cv.notify_all();
                    return Err(err);
                }
            };
        }

        if session_closing.load(Ordering::Acquire) {
            self.wait_cv.notify_all();
            return Err(PlatformError::session_unavailable(
                "会话已关闭，无法授予桌面租约。",
            ));
        }
        if is_draining() {
            self.wait_cv.notify_all();
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "Agent 正在排空，拒绝新租约请求。",
            ));
        }
        if Instant::now() >= deadline {
            self.wait_cv.notify_all();
            return Err(PlatformError::new(
                "DEADLINE_EXCEEDED",
                "等待桌面租约超出请求 deadlineMs 时限。",
            )
            .with_retry("afterQuery"));
        }

        let acquisition_probe = probe_ctx.child();
        state.acquiring_lease = acquisition_probe.cancel.clone();
        acquiring_guard.arm();
        drop(state);

        let probe_fallbacks = bound_fallbacks.clone();
        let probe_res = match self.run_native_probe(desktop, acquisition_probe, move |d, p| {
            probe_acquire_targets_unlocked(d, &probe_fallbacks, p)
        }) {
            Ok(inner) => inner,
            Err(exec_err) => Err(exec_err),
        };

        state = self.state.lock().unwrap();
        state.acquiring_lease = None;
        acquiring_guard.disarm();

        if session_closing.load(Ordering::Acquire) {
            self.wait_cv.notify_all();
            return Err(PlatformError::session_unavailable(
                "会话已关闭，无法授予桌面租约。",
            ));
        }
        if is_draining() {
            self.wait_cv.notify_all();
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "Agent 正在排空，拒绝新租约请求。",
            ));
        }
        if self.enforce_emergency_lock_locked(&mut state, desktop)
            || desktop.emergency().generation() != expected_emg_gen
        {
            self.wait_cv.notify_all();
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "桌面处于急停锁定状态，无法获取租约。",
            ));
        }
        if Instant::now() >= deadline {
            self.wait_cv.notify_all();
            return Err(PlatformError::new(
                "DEADLINE_EXCEEDED",
                "等待桌面租约超出请求 deadlineMs 时限。",
            )
            .with_retry("afterQuery"));
        }
        if let Err(err) =
            collect_acquirable_target_fallbacks_locked(&state, &ctx.workspace_id, &targets)
                .and_then(|_| state.require_input_readiness(desktop, &targets))
        {
            self.wait_cv.notify_all();
            return Err(err);
        }
        let (baseline_targets, initial_pointer) = match probe_res {
            Ok(v) => v,
            Err(err) => {
                self.wait_cv.notify_all();
                return Err(err);
            }
        };
        if state
            .current_lease
            .as_ref()
            .is_some_and(|lease| lease.state == LeaseState::Uncertain)
        {
            self.wait_cv.notify_all();
            return Err(PlatformError::new(
                "EFFECT_UNCERTAIN",
                "上一桌面租约输入清理未确认，拒绝授予新租约。",
            )
            .with_retry("afterQuery"));
        }
        if state.current_lease.is_some() {
            self.wait_cv.notify_all();
            return Err(
                PlatformError::new("DESKTOP_BUSY", "当前交互桌面已被其他运行占用。")
                    .with_retry("afterQuery"),
            );
        }

        let initial_physical = match initial_pointer {
            Some(PausePoint::Physical(pt)) => Some(pt),
            _ => None,
        };

        let now_us = desktop.clock().now_us();
        probe_ctx.check()?;
        state.generation += 1;
        state.next_lease_seq += 1;
        let generation = state.generation;
        let lease_id = format!("lease-{}", state.next_lease_seq);

        let lease = ActiveLease {
            lease_id: lease_id.clone(),
            run_id: run_id.clone(),
            owner_session: ctx.session_id.clone(),
            owner_workspace: ctx.workspace_id.clone(),
            generation,
            emergency_generation: expected_emg_gen,
            agent_epoch: ctx.agent_epoch.clone(),
            display_click: state.bound_targets[&targets[0]].display_click.clone(),
            targets,
            baseline_targets,
            interrupt_policy,
            ordinary_input_generation: desktop.ordinary_input_generation(),
            state: LeaseState::Active,
            cleanup: CleanupOutcome::NotRequired,
            held_inputs: Vec::new(),
            paused_held_inputs: Vec::new(),
            pointer: initial_pointer,
            physical_pointer: initial_physical,
            input_target_token: None,
            in_flight: None,
            active_probes: BTreeMap::new(),
            next_probe_id: 1,
            control_revision: 0,
            segment_revision: 0,
            resuming: false,
            pause_probing: false,
            release_waiters: 0,
            release_pending: false,
            release_reason: None,
            release_receipt: None,
            cleanup_in_flight: false,
            pending_pause: Option::None,
            suspended_segment: None,
            pause_snapshot: None,
            last_resume_attempt_id: None,
            reason: None,
            expires_at_us: now_us.saturating_add(LEASE_TTL_US),
            pause_expires_at_us: None,
        };
        state.current_lease = Some(lease);
        self.wait_cv.notify_all();

        let result = LeaseAcquireResult {
            lease_id,
            run_id,
            generation,
            agent_epoch: ctx.agent_epoch.clone(),
            expires_in_ms: LEASE_EXPIRES_IN_MS,
        };
        result.validate()?;
        Ok(result)
    }

    #[cfg(test)]
    pub(crate) fn handle_lease_renew(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
    ) -> Result<LeaseAcquireResult, PlatformError> {
        self.handle_lease_renew_with_context(
            params,
            ctx,
            desktop,
            Instant::now() + Duration::from_millis(5_000),
            None,
        )
    }

    pub(crate) fn handle_lease_renew_with_context(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        deadline: Instant,
        cancel: Option<ProbeCancel>,
    ) -> Result<LeaseAcquireResult, PlatformError> {
        if params.len() != 2
            || !params.contains_key("leaseId")
            || !params.contains_key("generation")
        {
            return Err(PlatformError::invalid_argument(
                "lease.renew 参数必须仅包含 leaseId 与 generation。",
            ));
        }
        let lease_id = require_non_empty_string(params, "leaseId")?;
        let generation = require_u64_in_range(params, "generation", 0, MAX_SAFE_INT)?;
        let probe_ctx = ProbeDeadline::new(Some(deadline), cancel);
        probe_ctx.check()?;

        let mut state = self.state.lock().unwrap();
        if self.enforce_emergency_lock_locked(&mut state, desktop) {
            ensure_lease_caller_authorized(&state, &lease_id, ctx)?;
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "桌面处于急停锁定状态，无法续期。",
            ));
        }
        self.refresh_lease_expiry_locked(&mut state, desktop);

        let renew_probe = {
            let lease = require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx)?;
            if lease.release_pending
                || !matches!(
                    lease.state,
                    LeaseState::Active | LeaseState::Paused | LeaseState::Pausing
                )
            {
                return Err(PlatformError::new(
                    "LEASE_EXPIRED",
                    "当前租约状态不允许续期。",
                ));
            }

            let now_us = desktop.clock().now_us();
            if now_us >= lease.expires_at_us {
                self.wait_cv.notify_all();
                return Err(PlatformError::new(
                    "LEASE_EXPIRED",
                    "桌面租约已过期，拒绝续期。",
                ));
            }

            probe_ctx.check()?;

            if lease.state == LeaseState::Active && !lease.resuming {
                if lease
                    .in_flight
                    .as_ref()
                    .and_then(|f| f.drift_pause_reason)
                    .is_some()
                {
                    return Err(
                        PlatformError::target_lost("输入目标已失焦、失效或拓扑已变化。")
                            .with_retry("afterQuery"),
                    );
                }
                build_active_target_probe_locked(&state)
            } else {
                None
            }
        };

        if let Some(probe_item) = renew_probe {
            let (probe_rev, probe_res) = match probe_item {
                Err(drift) => (None, Err(drift)),
                Ok(probe) => {
                    let rev = probe.control_revision;
                    let (renew_probe_id, renew_call_cancel) = arm_call_probe_cancel(
                        &mut state,
                        &lease_id,
                        generation,
                        probe_ctx.cancel.as_ref(),
                    );
                    drop(state);
                    let mut renew_guard = CallProbeGuard::active(
                        self,
                        &lease_id,
                        generation,
                        renew_probe_id,
                        renew_call_cancel.clone(),
                    );
                    let probe_call =
                        ProbeDeadline::new(probe_ctx.deadline, Some(renew_call_cancel));
                    let res = self.run_native_probe(desktop, probe_call, move |d, p| {
                        probe_active_targets_unlocked(d, &probe, p)
                    });
                    renew_guard.disarm();
                    state = self.state.lock().unwrap();
                    clear_call_probe_cancel(&mut state, &lease_id, generation, renew_probe_id);
                    match res {
                        Ok(inner) => (Some(rev), inner),
                        Err(exec_err) => {
                            if self.enforce_emergency_lock_locked(&mut state, desktop) {
                                ensure_lease_caller_authorized(&state, &lease_id, ctx)?;
                                return Err(PlatformError::new(
                                    "RESOURCE_DENIED",
                                    "桌面处于急停锁定状态，无法续期。",
                                ));
                            }
                            self.refresh_lease_expiry_locked(&mut state, desktop);
                            let _ = require_active_owner_lease_mut(
                                &mut state, &lease_id, generation, ctx,
                            )?;
                            return Err(exec_err);
                        }
                    }
                }
            };
            if self.enforce_emergency_lock_locked(&mut state, desktop) {
                ensure_lease_caller_authorized(&state, &lease_id, ctx)?;
                return Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "桌面处于急停锁定状态，无法续期。",
                ));
            }
            self.refresh_lease_expiry_locked(&mut state, desktop);
            probe_ctx.check()?;
            let (
                is_active_now,
                in_flight_now,
                resuming_now,
                pause_probing_now,
                same_control_revision,
                post_resume_drift_pending,
            ) = {
                let lease = require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx)?;
                if lease.release_pending
                    || !matches!(
                        lease.state,
                        LeaseState::Active | LeaseState::Paused | LeaseState::Pausing
                    )
                {
                    return Err(PlatformError::new(
                        "LEASE_EXPIRED",
                        "当前租约状态不允许续期。",
                    ));
                }
                if desktop.clock().now_us() >= lease.expires_at_us {
                    self.wait_cv.notify_all();
                    return Err(PlatformError::new(
                        "LEASE_EXPIRED",
                        "桌面租约已过期，拒绝续期。",
                    ));
                }
                (
                    lease.state == LeaseState::Active,
                    lease.in_flight.is_some(),
                    lease.resuming,
                    lease.pause_probing,
                    probe_rev.is_none_or(|rev| lease.control_revision == rev),
                    lease
                        .in_flight
                        .as_ref()
                        .and_then(|f| f.drift_pause_reason)
                        .is_some(),
                )
            };
            if same_control_revision {
                match probe_res {
                    Ok(live_targets) => {
                        if is_active_now
                            && let Some(lease) = state.current_lease.as_mut()
                            && lease.baseline_targets.is_none()
                        {
                            lease.baseline_targets = Some(live_targets);
                        }
                    }
                    Err((err, _))
                        if matches!(
                            err.code,
                            "DEADLINE_EXCEEDED" | "SESSION_UNAVAILABLE" | "DESKTOP_BUSY"
                        ) =>
                    {
                        return Err(err);
                    }
                    Err((err, reason)) => {
                        if is_active_now && !resuming_now && !pause_probing_now {
                            if !in_flight_now {
                                let _state = self.pause_active_lease_on_drift(
                                    state, &lease_id, generation, ctx, desktop, reason, probe_ctx,
                                );
                            } else if let Some(lease) = state.current_lease.as_mut()
                                && let Some(ref mut flight) = lease.in_flight
                            {
                                flight.pause_requested = true;
                                flight.drift_pause_reason.get_or_insert(reason);
                                self.wait_cv.notify_all();
                            }
                        }
                        return Err(err.with_retry("afterQuery"));
                    }
                }
            } else if is_active_now && !resuming_now && post_resume_drift_pending {
                return Err(
                    PlatformError::target_lost("输入目标已失焦、失效或拓扑已变化。")
                        .with_retry("afterQuery"),
                );
            }
        }

        probe_ctx.check()?;
        let paused = require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx)?.state
            == LeaseState::Paused;
        let target_ms = if paused {
            paused_target_limit_ms(&state, current_utc_nanos())?
        } else {
            LEASE_EXPIRES_IN_MS
        };
        let lease = state
            .current_lease
            .as_mut()
            .expect("owner checked under lock");
        let now_us = desktop.clock().now_us();
        if now_us >= lease.expires_at_us {
            self.wait_cv.notify_all();
            return Err(PlatformError::new(
                "LEASE_EXPIRED",
                "桌面租约已过期，拒绝续期。",
            ));
        }
        let candidate_exp = now_us.saturating_add(LEASE_TTL_US.min(target_ms * 1_000));
        let (new_exp, expires_in_ms) = match (lease.state, lease.pause_expires_at_us) {
            (LeaseState::Paused, Some(pause_limit)) => {
                if now_us >= pause_limit {
                    return Err(PlatformError::new(
                        "LEASE_EXPIRED",
                        "暂停租约保留期限已到期。",
                    ));
                }
                let clamped = candidate_exp.min(pause_limit);
                let rem_ms = clamped
                    .saturating_sub(now_us)
                    .div_ceil(1_000)
                    .clamp(1, LEASE_EXPIRES_IN_MS);
                (clamped, rem_ms)
            }
            _ => (candidate_exp, LEASE_EXPIRES_IN_MS),
        };
        probe_ctx.check()?;
        lease.expires_at_us = new_exp;
        let result = LeaseAcquireResult {
            lease_id: lease.lease_id.clone(),
            run_id: lease.run_id.clone(),
            generation: lease.generation,
            agent_epoch: lease.agent_epoch.clone(),
            expires_in_ms,
        };
        self.wait_cv.notify_all();
        result.validate()?;
        Ok(result)
    }

    #[cfg(test)]
    pub(crate) fn handle_lease_release(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        deadline_ms: u64,
    ) -> Result<LeaseReleaseResult, PlatformError> {
        if params.len() != 3
            || !params.contains_key("leaseId")
            || !params.contains_key("generation")
            || !params.contains_key("reason")
        {
            return Err(PlatformError::invalid_argument(
                "lease.release 参数必须仅包含 leaseId、generation 与 reason。",
            ));
        }
        let lease_id = require_non_empty_string(params, "leaseId")?;
        let generation = require_u64_in_range(params, "generation", 0, MAX_SAFE_INT)?;
        let reason_val = params
            .get("reason")
            .ok_or_else(|| PlatformError::invalid_argument("缺少 reason 参数。"))?;
        let reason: LeaseReleaseReason = serde_json::from_value(reason_val.clone())
            .map_err(|_| PlatformError::invalid_argument("lease.release 的 reason 取值无效。"))?;

        let mut state = self.state.lock().unwrap();
        self.enforce_emergency_lock_locked(&mut state, desktop);
        self.refresh_lease_expiry_locked(&mut state, desktop);

        let wait_start = Instant::now();
        let deadline_budget = Duration::from_millis(deadline_ms);
        let mut registered_waiter = false;
        let wait_res = loop {
            let need_wait =
                match require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx) {
                    Ok(lease) => {
                        if lease.state == LeaseState::Uncertain {
                            break Err(PlatformError::new(
                                "EFFECT_UNCERTAIN",
                                "桌面存在未确认输入状态，不能通过常规 lease.release 解锁。",
                            )
                            .with_retry("afterQuery"));
                        }
                        if lease.in_flight.is_some() || lease.resuming {
                            if !registered_waiter {
                                lease.release_waiters += 1;
                                registered_waiter = true;
                            }
                            lease.cancel_active_probes();
                            self.wait_cv.notify_all();
                            true
                        } else {
                            false
                        }
                    }
                    Err(err) => break Err(err),
                };
            if !need_wait {
                break Ok(());
            }
            let elapsed = wait_start.elapsed();
            if elapsed >= deadline_budget {
                break Err(PlatformError::new(
                    "DEADLINE_EXCEEDED",
                    "等待在途输入边界超时，拒绝提前释放桌面。",
                )
                .with_retry("afterQuery"));
            }
            let slice = deadline_budget
                .saturating_sub(elapsed)
                .min(Duration::from_millis(10));
            let (guard, _) = self.wait_cv.wait_timeout(state, slice).unwrap();
            state = guard;
        };
        if registered_waiter {
            if let Some(lease) = state.current_lease.as_mut()
                && lease.lease_id == lease_id
                && lease.generation == generation
            {
                lease.release_waiters = lease.release_waiters.saturating_sub(1);
            }
            self.wait_cv.notify_all();
        }
        wait_res?;

        {
            let lease = require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx)?;
            if lease.state == LeaseState::Uncertain {
                return Err(PlatformError::new(
                    "EFFECT_UNCERTAIN",
                    "桌面存在未确认输入状态，不能通过常规 lease.release 解锁。",
                )
                .with_retry("afterQuery"));
            }
        }
        let reason_str = match reason {
            LeaseReleaseReason::Finished => "finished",
            LeaseReleaseReason::Cancelled => "cancelled",
            LeaseReleaseReason::Yielded => "yielded",
            LeaseReleaseReason::Fault => "fault",
        };
        let (new_generation, cleanup) =
            self.revoke_current_lease_locked(&mut state, desktop, reason_str);
        self.wait_cv.notify_all();

        let result = LeaseReleaseResult {
            generation: new_generation,
            cleanup,
        };
        Ok(result)
    }

    pub(crate) fn handle_lease_release_with_context(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        deadline: Option<Instant>,
    ) -> Result<LeaseReleaseResult, PlatformError> {
        if params.len() != 3
            || !params.contains_key("leaseId")
            || !params.contains_key("generation")
            || !params.contains_key("reason")
        {
            return Err(PlatformError::invalid_argument(
                "lease.release 参数必须仅包含 leaseId、generation 与 reason。",
            ));
        }
        let lease_id = require_non_empty_string(params, "leaseId")?;
        let generation = require_u64_in_range(params, "generation", 0, MAX_SAFE_INT)?;
        let reason_val = params
            .get("reason")
            .ok_or_else(|| PlatformError::invalid_argument("缺少 reason 参数。"))?;
        let reason: LeaseReleaseReason = serde_json::from_value(reason_val.clone())
            .map_err(|_| PlatformError::invalid_argument("lease.release 的 reason 取值无效。"))?;
        let requested_reason = match reason {
            LeaseReleaseReason::Finished => "finished",
            LeaseReleaseReason::Cancelled => "cancelled",
            LeaseReleaseReason::Yielded => "yielded",
            LeaseReleaseReason::Fault => "fault",
        };

        let mut state = self.state.lock().unwrap();
        let emergency = desktop.emergency().snapshot();
        if emergency.state == EmergencyState::Locked
            || state
                .current_lease
                .as_ref()
                .is_some_and(|lease| lease.emergency_generation != emergency.generation)
        {
            state.wait_queue.clear();
            state.registered_confirmations.clear();
        }

        let retry_job = {
            let lease = require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx)?;
            if lease.state == LeaseState::Uncertain {
                if lease.cleanup_in_flight {
                    return Err(PlatformError::new("DESKTOP_BUSY", "原生输入清理仍在执行。")
                        .with_retry("afterQuery"));
                }
                if lease.release_reason.is_some()
                    && matches!(
                        lease.cleanup,
                        CleanupOutcome::Pending | CleanupOutcome::Failed
                    )
                    && !lease.held_inputs.is_empty()
                {
                    lease.cleanup_in_flight = true;
                    lease.cleanup = CleanupOutcome::Pending;
                    Some(PendingLeaseCleanup {
                        lease_id: lease.lease_id.clone(),
                        generation: lease.generation,
                        reason: lease.release_reason.clone().unwrap(),
                        held_inputs: lease.held_inputs.clone(),
                        disposition: CleanupDisposition::Release,
                        receipt: lease.release_receipt.clone(),
                    })
                } else {
                    return Err(PlatformError::new(
                        "EFFECT_UNCERTAIN",
                        "桌面存在未确认输入状态，不能通过常规 lease.release 解锁。",
                    )
                    .with_retry("afterQuery"));
                }
            } else {
                None
            }
        };

        if let Some(job) = retry_job {
            if let Some(receipt) = &job.receipt {
                receipt.set_cleanup(
                    &mut state.segment_receipts,
                    &lease_id,
                    CleanupOutcome::Pending,
                );
            }
            return self.schedule_pending_lease_cleanup(&mut state, desktop, job);
        }

        let mut registered_waiter = false;
        let mut wait_error = None;
        loop {
            let need_wait =
                match require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx) {
                    Ok(lease) => {
                        if lease.state == LeaseState::Uncertain {
                            wait_error = Some(
                                PlatformError::new(
                                    "EFFECT_UNCERTAIN",
                                    "桌面存在未确认输入状态，不能通过常规 lease.release 解锁。",
                                )
                                .with_retry("afterQuery"),
                            );
                            false
                        } else if lease.in_flight.is_some()
                            || lease.resuming
                            || lease.cleanup_in_flight
                        {
                            if !registered_waiter {
                                lease.release_waiters += 1;
                                registered_waiter = true;
                            }
                            lease.cancel_active_probes();
                            self.wait_cv.notify_all();
                            true
                        } else {
                            false
                        }
                    }
                    Err(err) => {
                        wait_error = Some(err);
                        false
                    }
                };
            if wait_error.is_some() || !need_wait {
                break;
            }

            let wait_slice = match deadline {
                Some(until) => {
                    let remaining = until.saturating_duration_since(Instant::now());
                    if remaining.is_zero() {
                        wait_error = Some(
                            PlatformError::new(
                                "DEADLINE_EXCEEDED",
                                "等待在途输入边界超时，拒绝提前释放桌面。",
                            )
                            .with_retry("afterQuery"),
                        );
                        break;
                    }
                    remaining.min(Duration::from_millis(10))
                }
                None => Duration::from_millis(10),
            };
            let (next_state, _) = self.wait_cv.wait_timeout(state, wait_slice).unwrap();
            state = next_state;
        }

        if registered_waiter {
            if let Some(lease) = state.current_lease.as_mut()
                && lease.lease_id == lease_id
                && lease.generation == generation
            {
                lease.release_waiters = lease.release_waiters.saturating_sub(1);
            }
            self.wait_cv.notify_all();
        }
        if let Some(err) = wait_error {
            return Err(err);
        }

        let (effective_reason, emergency_invalidated) = {
            let lease = require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx)?;
            let emergency_invalidated = lease_emergency_invalidated(lease, desktop);
            let expired = desktop.clock().now_us() >= lease.expires_at_us
                || lease
                    .pause_expires_at_us
                    .is_some_and(|pause_limit| desktop.clock().now_us() >= pause_limit);
            let effective_reason = if emergency_invalidated {
                "EMERGENCY_LOCKED"
            } else if expired {
                "LEASE_EXPIRED"
            } else {
                requested_reason
            };
            (effective_reason, emergency_invalidated)
        };
        if emergency_invalidated {
            state.wait_queue.clear();
            state.registered_confirmations.clear();
        }

        let (new_generation, cleanup_job) =
            begin_current_lease_release_locked(&mut state, effective_reason, None);
        self.wait_cv.notify_all();

        if let Some(job) = cleanup_job {
            self.schedule_pending_lease_cleanup(&mut state, desktop, job)
        } else {
            Ok(LeaseReleaseResult {
                generation: new_generation,
                cleanup: CleanupOutcome::NotRequired,
            })
        }
    }

    fn dispatch_next_pending_cleanup(&self, desktop: &dyn DesktopSession) -> bool {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let Some(job) = state.pending_cleanups.pop_front() else {
            return false;
        };
        if self
            .spawn_pending_lease_cleanup(&mut state, desktop, job.clone())
            .is_err()
        {
            state.pending_cleanups.push_front(job);
        }
        true
    }

    fn schedule_pending_lease_cleanup(
        &self,
        state: &mut CoordinatorState,
        desktop: &dyn DesktopSession,
        job: PendingLeaseCleanup,
    ) -> Result<LeaseReleaseResult, PlatformError> {
        if let Err(err) = self.spawn_pending_lease_cleanup(state, desktop, job.clone()) {
            self.mark_cleanup_not_scheduled(state, &job);
            return Err(err);
        }
        Ok(LeaseReleaseResult {
            generation: job.generation,
            cleanup: CleanupOutcome::Pending,
        })
    }

    fn spawn_pending_lease_cleanup(
        &self,
        state: &mut CoordinatorState,
        desktop: &dyn DesktopSession,
        job: PendingLeaseCleanup,
    ) -> Result<(), PlatformError> {
        let desktop_arc = self.desktop_arc_for(desktop).ok_or_else(|| {
            PlatformError::new(
                "INTERNAL_ERROR",
                "桌面会话未附加到租约协调器，无法调度原生输入清理。",
            )
        })?;
        let shared_state = Arc::clone(&self.state);
        let wait_cv = Arc::clone(&self.wait_cv);
        self.cleanup_executor
            .spawn(desktop_arc, move |worker_desktop| {
                run_native_cleanup(&shared_state, &wait_cv, worker_desktop, &job);
            })?;
        state.running_cleanups += 1;
        Ok(())
    }

    pub(crate) fn drain_cleanups(&self, desktop: &dyn DesktopSession) {
        // The server has joined every producer. Workers only commit their own result.
        loop {
            self.cleanup_executor.wait_for_capacity();
            let mut state = self.state.lock().unwrap();
            let Some(job) = state.pending_cleanups.pop_front() else {
                break;
            };
            if self
                .spawn_pending_lease_cleanup(&mut state, desktop, job.clone())
                .is_err()
            {
                // If the OS cannot start a worker, run this release on the shutdown thread.
                state.running_cleanups += 1;
                drop(state);
                run_native_cleanup(&self.state, &self.wait_cv, desktop, &job);
            }
        }
        self.cleanup_executor.shutdown_and_wait();
    }

    fn mark_cleanup_not_scheduled(&self, state: &mut CoordinatorState, job: &PendingLeaseCleanup) {
        if let Some(lease) = state.current_lease.as_mut()
            && lease.lease_id == job.lease_id
            && lease.generation == job.generation
        {
            lease.cleanup_in_flight = false;
            lease.cleanup = CleanupOutcome::Pending;
            lease.set_state(LeaseState::Uncertain);
            lease.reason = Some(if job.disposition == CleanupDisposition::Release {
                "INPUT_RELEASE_PENDING".to_owned()
            } else {
                job.reason.clone()
            });
        }
        self.wait_cv.notify_all();
    }

    #[cfg(test)]
    pub(crate) fn handle_lease_pause(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        deadline_ms: u64,
    ) -> Result<LeaseSnapshot, PlatformError> {
        self.handle_lease_pause_with_context(
            params,
            ctx,
            desktop,
            Instant::now() + Duration::from_millis(deadline_ms),
            None,
        )
    }

    pub(crate) fn handle_lease_pause_with_context(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        deadline: Instant,
        cancel: Option<ProbeCancel>,
    ) -> Result<LeaseSnapshot, PlatformError> {
        let probe_deadline = ProbeDeadline::new(Some(deadline), cancel);
        probe_deadline.check()?;
        if params.len() != 2
            || !params.contains_key("leaseId")
            || !params.contains_key("generation")
        {
            return Err(PlatformError::invalid_argument(
                "lease.pause 参数必须仅包含 leaseId 与 generation。",
            ));
        }
        let lease_id = require_non_empty_string(params, "leaseId")?;
        let generation = require_u64_in_range(params, "generation", 0, MAX_SAFE_INT)?;

        let mut state = self.state.lock().unwrap();
        probe_deadline.check()?;
        if self.enforce_emergency_lock_locked(&mut state, desktop) {
            ensure_lease_caller_authorized(&state, &lease_id, ctx)?;
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "桌面处于急停锁定状态，无法暂停。",
            ));
        }
        self.refresh_lease_expiry_locked(&mut state, desktop);

        let mut waited_on_segment = false;

        loop {
            if self.enforce_emergency_lock_locked(&mut state, desktop) {
                ensure_lease_caller_authorized(&state, &lease_id, ctx)?;
                return Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "桌面处于急停锁定状态，无法暂停。",
                ));
            }
            self.refresh_lease_expiry_locked(&mut state, desktop);
            if probe_deadline.is_cancelled() {
                return Err(PlatformError::session_unavailable(
                    "会话或服务已停止，暂停等待已取消。",
                )
                .with_retry("afterQuery"));
            }
            let now_us = desktop.clock().now_us();
            let need_wait = {
                let lease = require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx)?;
                if now_us >= lease.expires_at_us {
                    self.wait_cv.notify_all();
                    return Err(PlatformError::new(
                        "LEASE_EXPIRED",
                        "桌面租约已过期，无法暂停。",
                    ));
                }
                if !waited_on_segment && lease.pause_probing {
                    // The monitor can start a pause before the Engine sees
                    // the next segment refused. Join the same checkpoint.
                    if lease.state == LeaseState::Pausing
                        && lease.ordinary_input_pending(desktop)
                        && !lease.release_pending
                        && lease.release_waiters == 0
                    {
                        let snapshot = lease.to_snapshot();
                        snapshot.validate()?;
                        return Ok(snapshot);
                    }
                    return Err(PlatformError::new(
                        "DESKTOP_BUSY",
                        "当前桌面租约正在执行暂停探测。",
                    )
                    .with_retry("afterQuery"));
                }
                if lease.release_pending
                    || lease.release_waiters > 0
                    || lease.resuming
                    || lease.pause_probing
                    || (waited_on_segment
                        && lease.pending_pause.is_some()
                        && lease.cleanup_in_flight)
                {
                    self.wait_cv.notify_all();
                    true
                } else if lease.in_flight.is_some() {
                    if !waited_on_segment {
                        probe_deadline.check()?;
                    }
                    waited_on_segment = true;
                    if lease.state == LeaseState::Active {
                        lease.set_state(LeaseState::Pausing);
                    }
                    if let Some(ref mut flight) = lease.in_flight {
                        flight.pause_requested = true;
                    }
                    self.wait_cv.notify_all();
                    true
                } else {
                    false
                }
            };

            if !need_wait {
                break;
            }

            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                let lease = require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx)?;
                let snap = lease.to_snapshot();
                snap.validate()?;
                return Ok(snap);
            }
            let slice = remaining.min(Duration::from_millis(10));
            let (guard, _) = self.wait_cv.wait_timeout(state, slice).unwrap();
            state = guard;
        }

        let is_already_settled = {
            let lease = require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx)?;
            matches!(lease.state, LeaseState::Paused | LeaseState::Uncertain)
                || (lease.state == LeaseState::Pausing && lease.pending_pause.is_some())
        };
        if is_already_settled {
            let lease = state.current_lease.as_ref().unwrap();
            let snap = lease.to_snapshot();
            snap.validate()?;
            return Ok(snap);
        }

        let (mut state, lease_res) = self.finalize_pause(
            state,
            &lease_id,
            generation,
            ctx,
            desktop,
            None,
            None,
            None,
            None,
            true,
            probe_deadline.clone(),
        );
        match lease_res {
            Ok((snap, _)) => Ok(snap),
            Err(err) => {
                if err.code == "LEASE_EXPIRED"
                    || matches!(err.code, "DEADLINE_EXCEEDED" | "DESKTOP_BUSY")
                    || (err.code == "SESSION_UNAVAILABLE" && probe_deadline.is_cancelled())
                {
                    return Err(err);
                }
                if self.enforce_emergency_lock_locked(&mut state, desktop) {
                    ensure_lease_caller_authorized(&state, &lease_id, ctx)?;
                    return Err(PlatformError::new(
                        "RESOURCE_DENIED",
                        "桌面处于急停锁定状态，无法暂停。",
                    ));
                }
                if err.code == "RESOURCE_DENIED"
                    && !state
                        .current_lease
                        .as_ref()
                        .is_some_and(|l| l.lease_id == lease_id && l.generation == generation)
                {
                    return Err(PlatformError::new(
                        "LEASE_EXPIRED",
                        "桌面租约已因急停撤销。",
                    ));
                }
                if let Some(lease) = state.current_lease.as_mut().filter(|l| {
                    l.lease_id == lease_id
                        && l.generation == generation
                        && !l.release_pending
                        && l.release_waiters == 0
                        && (!l.held_inputs.is_empty() || l.state == LeaseState::Pausing)
                }) {
                    let _ = lease;
                    mark_pause_uncertain_locked(self, desktop, &mut state, &lease_id, generation);
                    let snap = state.current_lease.as_ref().unwrap().to_snapshot();
                    self.wait_cv.notify_all();
                    snap.validate()?;
                    return Ok(snap);
                }
                Err(err)
            }
        }
    }

    pub(crate) fn handle_lease_status(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
    ) -> Result<LeaseSnapshot, PlatformError> {
        if params.len() != 1 || !params.contains_key("leaseId") {
            return Err(PlatformError::invalid_argument(
                "lease.status 参数必须仅包含 leaseId。",
            ));
        }
        let lease_id = require_non_empty_string(params, "leaseId")?;

        let mut state = self.state.lock().unwrap();
        self.enforce_emergency_lock_locked(&mut state, desktop);
        self.refresh_lease_expiry_locked(&mut state, desktop);

        if let Some(lease) = state.current_lease.as_ref()
            && lease.lease_id == lease_id
        {
            if lease.owner_workspace != ctx.workspace_id {
                return Err(PlatformError::new(
                    "ACCESS_DENIED",
                    "无权查询其他工作空间的桌面租约状态。",
                ));
            }
            let snapshot = lease.to_snapshot();
            snapshot.validate()?;
            return Ok(snapshot);
        }

        if let Some(hist) = state.historical_leases.get(&lease_id) {
            if hist.owner_workspace != ctx.workspace_id {
                return Err(PlatformError::new(
                    "ACCESS_DENIED",
                    "无权查询其他工作空间的桌面租约状态。",
                ));
            }
            hist.snapshot.validate()?;
            return Ok(hist.snapshot.clone());
        }

        Err(PlatformError::new(
            "LEASE_EXPIRED",
            "指定的桌面租约不存在或已过期。",
        ))
    }

    #[cfg(test)]
    pub(crate) fn handle_lease_resume(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        deadline_ms: u64,
    ) -> Result<LeaseSnapshot, PlatformError> {
        self.handle_lease_resume_with_context(
            params,
            ctx,
            desktop,
            Instant::now() + Duration::from_millis(deadline_ms),
            None,
        )
    }

    pub(crate) fn handle_lease_resume_with_context(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        deadline: Instant,
        cancel: Option<ProbeCancel>,
    ) -> Result<LeaseSnapshot, PlatformError> {
        for key in params.keys() {
            if !matches!(
                key.as_str(),
                "leaseId"
                    | "generation"
                    | "pauseId"
                    | "resumeAttemptId"
                    | "resumePlanHash"
                    | "confirmationGrant"
            ) {
                return Err(PlatformError::invalid_argument(format!(
                    "lease.resume 包含未知参数字段：{key}"
                )));
            }
        }
        let lease_id = require_non_empty_string(params, "leaseId")?;
        let generation = require_u64_in_range(params, "generation", 0, MAX_SAFE_INT)?;
        let pause_id = require_non_empty_string(params, "pauseId")?;
        let resume_attempt_id = require_non_empty_string(params, "resumeAttemptId")?;
        let resume_plan_hash = require_sha256_hex(params, "resumePlanHash")?;
        let confirmation_grant = match params.get("confirmationGrant") {
            None => None,
            Some(Value::String(s)) => {
                validate_identifier(s, "confirmationGrant")?;
                Some(s.clone())
            }
            Some(_) => {
                return Err(PlatformError::invalid_argument(
                    "confirmationGrant 必须为非空字符串。",
                ));
            }
        };

        let request_key = ResumeRequestKey {
            generation,
            pause_id: pause_id.clone(),
            resume_plan_hash: resume_plan_hash.clone(),
            confirmation_grant: confirmation_grant.clone(),
        };

        let rpc_wall_start = Instant::now();
        let rpc_deadline_budget = deadline.saturating_duration_since(rpc_wall_start);
        // Declared before `state` so `state` always drops first if unwinding occurs.
        let mut resume_guard = ResumingGuard::inactive(self, desktop, lease_id.clone(), generation);

        let mut state = self.state.lock().unwrap();
        let receipt_lookup_key = (
            ctx.workspace_id.clone(),
            lease_id.clone(),
            resume_attempt_id.clone(),
        );
        if let Some(outcome) =
            state.replay_resume_receipt(&receipt_lookup_key, &ctx.session_id, &request_key)
        {
            return outcome;
        }

        if self.enforce_emergency_lock_locked(&mut state, desktop) {
            ensure_lease_caller_authorized(&state, &lease_id, ctx)?;
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "桌面处于急停锁定状态，无法继续运行。",
            ));
        }
        self.refresh_lease_expiry_locked(&mut state, desktop);

        // Ignore activity while paused (including local confirmation), but
        // keep any new interruption observed during target checks or restore.
        let ordinary_input_generation = desktop.ordinary_input_generation();
        let (targets, pause_snapshot, paused_held_inputs, resume_control_revision) = {
            let lease = require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx)?;
            if lease.resuming
                || lease.pause_probing
                || lease.release_pending
                || lease.release_waiters > 0
            {
                return Err(
                    PlatformError::new("DESKTOP_BUSY", "当前桌面租约正在恢复或释放中。")
                        .with_retry("afterQuery"),
                );
            }
            if lease.state != LeaseState::Paused {
                return Err(PlatformError::invalid_argument(
                    "仅处于 paused 状态的租约允许执行 lease.resume。",
                ));
            }
            let Some(snap) = lease.pause_snapshot.clone() else {
                return Err(PlatformError::new(
                    "INTERNAL_ERROR",
                    "暂停租约缺少实时检查点。",
                ));
            };
            if snap.pause_id != pause_id {
                return Err(PlatformError::invalid_argument(
                    "pauseId 与当前租约暂停检查点不匹配。",
                ));
            }
            let held_order = if lease.paused_held_inputs.is_empty() && !snap.held_inputs.is_empty()
            {
                snap.held_inputs.clone()
            } else {
                lease.paused_held_inputs.clone()
            };
            (
                lease.targets.clone(),
                snap,
                held_order,
                lease.control_revision,
            )
        };

        let bound_fallbacks =
            collect_acquirable_target_fallbacks_locked(&state, &ctx.workspace_id, &targets)?;
        let (pre_probe_id, pre_call_cancel) =
            arm_call_probe_cancel(&mut state, &lease_id, generation, cancel.as_ref());
        drop(state);
        let mut pre_guard = CallProbeGuard::active(
            self,
            &lease_id,
            generation,
            pre_probe_id,
            pre_call_cancel.clone(),
        );
        let probe_ctx = ProbeDeadline::new(
            Some(rpc_wall_start + rpc_deadline_budget),
            Some(pre_call_cancel),
        );
        let resume_fallbacks = bound_fallbacks.clone();
        let probe_res = match self.run_native_probe(desktop, probe_ctx.clone(), move |d, p| {
            probe_resume_targets_unlocked(d, &resume_fallbacks, p)
        }) {
            Ok(inner) => inner,
            Err(exec_err) => Err(exec_err),
        };
        pre_guard.disarm();
        state = self.state.lock().unwrap();
        clear_call_probe_cancel(&mut state, &lease_id, generation, pre_probe_id);

        if let Some(outcome) =
            state.replay_resume_receipt(&receipt_lookup_key, &ctx.session_id, &request_key)
        {
            return outcome;
        }
        if self.enforce_emergency_lock_locked(&mut state, desktop) {
            ensure_lease_caller_authorized(&state, &lease_id, ctx)?;
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "桌面处于急停锁定状态，无法继续运行。",
            ));
        }
        self.refresh_lease_expiry_locked(&mut state, desktop);

        {
            let lease = require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx)?;
            if lease.resuming
                || lease.pause_probing
                || lease.release_pending
                || lease.release_waiters > 0
            {
                return Err(
                    PlatformError::new("DESKTOP_BUSY", "当前桌面租约正在恢复或释放中。")
                        .with_retry("afterQuery"),
                );
            }
            if lease.state != LeaseState::Paused {
                return Err(PlatformError::invalid_argument(
                    "仅处于 paused 状态的租约允许执行 lease.resume。",
                ));
            }
            if lease.control_revision != resume_control_revision {
                return Err(PlatformError::invalid_argument(
                    "恢复探测期间租约控制版本已变化，请重新查询检查点。",
                ));
            }
            let Some(ref snap) = lease.pause_snapshot else {
                return Err(PlatformError::new(
                    "INTERNAL_ERROR",
                    "暂停租约缺少实时检查点。",
                ));
            };
            if snap.pause_id != pause_id || snap.checkpoint_hash != pause_snapshot.checkpoint_hash {
                return Err(PlatformError::invalid_argument(
                    "pauseId 与当前租约暂停检查点不匹配。",
                ));
            }
        }
        if rpc_wall_start.elapsed() >= rpc_deadline_budget {
            return Err(PlatformError::new(
                "DEADLINE_EXCEEDED",
                "恢复执行超出请求时限，保持 paused 状态。",
            )
            .with_retry("afterQuery"));
        }
        collect_acquirable_target_fallbacks_locked(&state, &ctx.workspace_id, &targets)?;

        let current_targets = probe_res?;
        if current_targets != pause_snapshot.targets {
            return Err(PlatformError::target_lost(
                "目标版本或显示拓扑已变化，保持 paused 状态。",
            ));
        }

        let requires_held_restoration = !pause_snapshot.held_inputs.is_empty();
        if requires_held_restoration && confirmation_grant.is_none() {
            return Err(PlatformError::new(
                "LOCAL_CONFIRMATION_REQUIRED",
                "恢复持有输入需要提供可信本地 confirmationGrant。",
            ));
        }

        let reg = match &confirmation_grant {
            Some(grant) => Some(verify_confirmation_grant(
                &state,
                &ctx.workspace_id,
                desktop.clock().now_us(),
                grant,
                &lease_id,
                generation,
                &pause_snapshot,
                &resume_plan_hash,
            )?),
            None => None,
        };

        state.ensure_resume_receipt_capacity(&receipt_lookup_key)?;

        let should_focus_target = requires_held_restoration
            || reg.as_ref().is_some_and(|r| {
                r.restore_target_token.is_some() || r.pointer_to_restore.is_some()
            });
        let should_restore_pointer = reg.as_ref().is_some_and(|r| r.pointer_to_restore.is_some());

        {
            let lease = state.current_lease.as_mut().unwrap();
            lease.ordinary_input_generation = ordinary_input_generation;
            lease.resuming = true;
            resume_guard.arm(confirmation_grant);
        }
        let check_ctx = ResumeCheckContext {
            workspace_id: &ctx.workspace_id,
            lease_id: &lease_id,
            generation,
            targets: &targets,
            pause_snapshot: &pause_snapshot,
            reg: reg.as_ref(),
            rpc_wall_start: &rpc_wall_start,
            rpc_deadline_budget,
            probe_cancel: cancel.clone(),
        };
        let (mut state, restoration_outcome) = self.execute_resume_restoration(
            state,
            desktop,
            &check_ctx,
            &paused_held_inputs,
            should_focus_target,
            should_restore_pointer,
            &mut resume_guard,
        );
        if let Some(lease) = state
            .current_lease
            .as_mut()
            .filter(|l| l.lease_id == lease_id && l.generation == generation)
        {
            lease.resuming = false;
        }
        if matches!(
            &restoration_outcome,
            ResumeRestorationOutcome::Completed { .. } | ResumeRestorationOutcome::Uncertain { .. }
        ) {
            resume_guard.consume_confirmation(&mut state);
        }
        let (restored_held, in_flight_press) = resume_guard.disarm();
        debug_assert!(in_flight_press.is_none());

        let resumed_pointer = match restoration_outcome {
            ResumeRestorationOutcome::Completed { resumed_pointer } => resumed_pointer,
            ResumeRestorationOutcome::FailedClean(err) => {
                self.wait_cv.notify_all();
                return state.record_resume_receipt(
                    receipt_lookup_key,
                    &ctx.session_id,
                    request_key,
                    Err(err),
                );
            }
            ResumeRestorationOutcome::CleanupPending {
                error,
                restore_paused,
            } => {
                if restore_paused {
                    schedule_resume_rollback_cleanup_locked(
                        self,
                        desktop,
                        &mut state,
                        &lease_id,
                        request_key.generation,
                        restored_held,
                    );
                }
                self.wait_cv.notify_all();
                return state.record_resume_receipt(
                    receipt_lookup_key,
                    &ctx.session_id,
                    request_key,
                    Err(error),
                );
            }
            ResumeRestorationOutcome::Uncertain { cleanup } => {
                let res = fail_resume_uncertain_locked(
                    &mut state,
                    ResumeFailureContext {
                        coordinator: self,
                        desktop,
                        ctx,
                        receipt_lookup_key,
                        lease_id,
                        request_key,
                    },
                    (cleanup, restored_held, resume_attempt_id),
                );
                self.wait_cv.notify_all();
                return res;
            }
        };

        let now_us = desktop.clock().now_us();
        let (suspended, snapshot) = {
            let lease = state.current_lease.as_mut().unwrap();
            lease.set_state(LeaseState::Active);
            lease.cleanup = CleanupOutcome::NotRequired;
            lease.held_inputs = restored_held;
            lease.paused_held_inputs.clear();
            lease.physical_pointer = match &resumed_pointer {
                Some(PausePoint::Physical(pt)) => Some(*pt),
                _ => None,
            };
            lease.pointer = resumed_pointer;
            lease.pause_snapshot = None;
            lease.pending_pause = None;
            lease.pause_expires_at_us = None;
            lease.last_resume_attempt_id = Some(resume_attempt_id);
            lease.reason = None;
            lease.baseline_targets = Some(current_targets.clone());
            lease.expires_at_us = now_us.saturating_add(LEASE_TTL_US);
            let suspended = lease.suspended_segment.take();
            if let Some(ref seg) = suspended {
                lease.in_flight = Some(InFlightSegment {
                    target_token: seg.target_token.clone(),
                    pause_requested: false,
                    drift_pause_reason: None,
                });
            }
            let snapshot = lease.to_snapshot();
            (suspended, snapshot)
        };
        self.wait_cv.notify_all();

        snapshot.validate()?;
        state.record_resume_receipt(
            receipt_lookup_key.clone(),
            &ctx.session_id,
            request_key.clone(),
            Ok(snapshot.clone()),
        )?;

        let Some(seg) = suspended else {
            return Ok(snapshot);
        };

        let seg_target_state = current_targets
            .iter()
            .find(|ts| ts.target_token == seg.target_token)
            .ok_or_else(|| PlatformError::target_lost("恢复段引用的目标不在实时检查点中。"))?;
        let expected_target_version = seg_target_state.target_version.clone();
        let expected_topology_version = seg_target_state.topology_version.clone();

        let running_result = SegmentResult {
            segment_id: seg.segment_id.clone(),
            state: SegmentState::Running,
            cleanup: CleanupOutcome::NotRequired,
            agent_epoch: ctx.agent_epoch.clone(),
            pause_id: None,
        };
        running_result.validate()?;
        state.record_segment_receipt(
            seg.receipt_key.clone(),
            SegmentReceipt {
                lease_id: lease_id.clone(),
                generation,
                payload_hash: seg.payload_hash.clone(),
                result: running_result,
            },
        )?;

        let (mut state, cont_res) = self.drive_segment_events(
            state,
            ctx,
            desktop,
            SegmentRun {
                lease_id: lease_id.clone(),
                generation,
                receipt_key: seg.receipt_key,
                segment_id: seg.segment_id,
                payload_hash: seg.payload_hash,
                target_token: seg.target_token,
                admission_targets: current_targets,
                expected_target_version,
                expected_topology_version,
                events: seg.events,
                start_index: seg.next_event_index,
                first_delay_override: Some(seg.remaining_delay_us),
                prior_active_elapsed_us: seg.active_elapsed_us,
                original_duration_us: seg.original_duration_us,
                prior_cumulative_shift_us: seg.cumulative_shift_us,
                dispatched_count: seg.dispatched_count,
                fresh_submit: false,
                probe_cancel: cancel,
            },
            rpc_wall_start,
            rpc_deadline_budget,
        );

        let final_snapshot = if let Some(lease) = state
            .current_lease
            .as_ref()
            .filter(|l| l.lease_id == lease_id)
        {
            lease.to_snapshot()
        } else if let Some(hist) = state.historical_leases.get(&lease_id) {
            hist.snapshot.clone()
        } else {
            return Err(cont_res.err().unwrap_or_else(|| {
                PlatformError::new("LEASE_EXPIRED", "继续运行期间桌面租约已失效。")
            }));
        };
        final_snapshot.validate()?;
        state.record_resume_receipt(
            receipt_lookup_key,
            &ctx.session_id,
            request_key,
            Ok(final_snapshot),
        )
    }

    fn revalidate_resume_target_state<'a>(
        &'a self,
        mut state: MutexGuard<'a, CoordinatorState>,
        desktop: &dyn DesktopSession,
        check_ctx: &ResumeCheckContext<'_>,
        restore_target: Option<&str>,
        resume_guard: &mut ResumingGuard<'_>,
    ) -> (
        MutexGuard<'a, CoordinatorState>,
        Option<ResumeRestorationOutcome>,
    ) {
        if let Some(early) = check_resume_boundary_locked(
            self,
            &mut state,
            desktop,
            check_ctx,
            &mut resume_guard.restored_held,
        ) {
            return (state, Some(early));
        }

        type ResumeFallbacks = (Vec<(String, String, i128)>, Option<(String, i128)>);
        let target_auth_res: Result<ResumeFallbacks, PlatformError> = (|| {
            let now_ns = current_utc_nanos();
            let mut fallbacks = Vec::with_capacity(check_ctx.targets.len());
            for token in check_ctx.targets {
                let bound = state.bound_targets.get(token).ok_or_else(|| {
                    PlatformError::new("RESOURCE_DENIED", format!("目标令牌未绑定：{token}"))
                })?;
                if bound.owner_workspace != check_ctx.workspace_id {
                    return Err(PlatformError::new(
                        "ACCESS_DENIED",
                        "目标令牌不属于当前工作空间。",
                    ));
                }
                let expires_at_ns = bound.expires_at_ns;
                if expires_at_ns <= now_ns {
                    return Err(PlatformError::target_lost(format!(
                        "目标授权已超过有效期：{token}"
                    )));
                }
                fallbacks.push((
                    token.clone(),
                    bound.descriptor.target_version.clone(),
                    expires_at_ns,
                ));
            }
            let restore_exp = if let Some(rt) = restore_target
                && !check_ctx.targets.iter().any(|t| t == rt)
            {
                let bound = state.bound_targets.get(rt).ok_or_else(|| {
                    PlatformError::new("RESOURCE_DENIED", format!("目标令牌未绑定：{rt}"))
                })?;
                if bound.owner_workspace != check_ctx.workspace_id {
                    return Err(PlatformError::new(
                        "ACCESS_DENIED",
                        "目标令牌不属于当前工作空间。",
                    ));
                }
                let expires_at_ns = bound.expires_at_ns;
                if expires_at_ns <= now_ns {
                    return Err(PlatformError::target_lost(format!(
                        "目标授权已超过有效期：{rt}"
                    )));
                }
                Some((rt.to_owned(), expires_at_ns))
            } else {
                None
            };
            Ok((fallbacks, restore_exp))
        })();

        let (bound_fallbacks, restore_exp) = match target_auth_res {
            Ok(fallbacks) => fallbacks,
            Err(err) => {
                let outcome = rollback_resume_error(err, &resume_guard.restored_held);
                return (state, Some(outcome));
            }
        };

        let (reval_probe_id, call_cancel) = arm_call_probe_cancel(
            &mut state,
            check_ctx.lease_id,
            check_ctx.generation,
            check_ctx.probe_cancel.as_ref(),
        );
        drop(state);
        let mut reval_guard = CallProbeGuard::active(
            self,
            check_ctx.lease_id,
            check_ctx.generation,
            reval_probe_id,
            call_cancel.clone(),
        );
        let probe_dl = ProbeDeadline::new(
            Some(*check_ctx.rpc_wall_start + check_ctx.rpc_deadline_budget),
            Some(call_cancel),
        );
        let expected_targets = check_ctx.pause_snapshot.targets.clone();
        let probe_fallbacks = bound_fallbacks.clone();
        let restore_target_owned = restore_target.map(str::to_owned);
        let restore_exp_owned = restore_exp.clone();
        let unlocked_res: Result<(), PlatformError> = match self.run_native_probe(
            desktop,
            probe_dl,
            move |d, p| -> Result<(), PlatformError> {
                let mut checked_rt = false;
                for (token, _, _) in &probe_fallbacks {
                    let status = verify_target_checked(d, token, p)?;
                    if restore_target_owned.as_deref() == Some(token.as_str()) {
                        checked_rt = true;
                        if status != TargetStatus::Active {
                            return Err(PlatformError::target_lost(
                                "恢复目标未处于前台焦点，保持 paused 状态。",
                            ));
                        }
                    } else if matches!(status, TargetStatus::Lost | TargetStatus::Expired) {
                        return Err(PlatformError::target_lost(format!(
                            "目标已失效或丢失：{token}"
                        )));
                    }
                }
                if let Some(rt) = restore_target_owned.as_deref()
                    && !checked_rt
                {
                    let status = verify_target_checked(d, rt, p)?;
                    if status != TargetStatus::Active {
                        return Err(PlatformError::target_lost(
                            "恢复目标未处于前台焦点，保持 paused 状态。",
                        ));
                    }
                }

                let topology_version = current_topology_version(d, p)?;
                let mut live_targets = Vec::with_capacity(probe_fallbacks.len());
                for (token, fallback_version, _) in &probe_fallbacks {
                    let live_version =
                        read_live_target_version_with_fallback(fallback_version, token, d, p)?;
                    live_targets.push(TargetState {
                        target_token: token.clone(),
                        target_version: live_version,
                        topology_version: topology_version.clone(),
                    });
                }
                sort_target_states(&mut live_targets);
                if live_targets != expected_targets {
                    return Err(PlatformError::target_lost(
                        "目标版本或显示拓扑已变化，保持 paused 状态。",
                    ));
                }
                check_bound_fallbacks_expiry(&probe_fallbacks).map_err(|(e, _)| e)?;
                if let Some((rt, expires_at_ns)) = &restore_exp_owned
                    && *expires_at_ns <= current_utc_nanos()
                {
                    return Err(PlatformError::target_lost(format!(
                        "目标授权已超过有效期：{rt}"
                    )));
                }
                Ok(())
            },
        ) {
            Ok(inner) => inner,
            Err(exec_err) => Err(exec_err),
        };
        reval_guard.disarm();
        state = self.state.lock().unwrap();
        clear_call_probe_cancel(
            &mut state,
            check_ctx.lease_id,
            check_ctx.generation,
            reval_probe_id,
        );

        if let Some(early) = check_resume_boundary_locked(
            self,
            &mut state,
            desktop,
            check_ctx,
            &mut resume_guard.restored_held,
        ) {
            return (state, Some(early));
        }

        if let Err(err) = unlocked_res {
            let outcome = rollback_resume_error(err, &resume_guard.restored_held);
            return (state, Some(outcome));
        }

        (state, None)
    }

    #[allow(clippy::too_many_arguments)]
    fn execute_resume_restoration<'a>(
        &'a self,
        mut state: MutexGuard<'a, CoordinatorState>,
        desktop: &dyn DesktopSession,
        check_ctx: &ResumeCheckContext<'_>,
        paused_held_inputs: &[HeldInput],
        should_focus_target: bool,
        should_restore_pointer: bool,
        resume_guard: &mut ResumingGuard<'_>,
    ) -> (MutexGuard<'a, CoordinatorState>, ResumeRestorationOutcome) {
        if let Some(early) = check_resume_boundary_locked(
            self,
            &mut state,
            desktop,
            check_ctx,
            &mut resume_guard.restored_held,
        ) {
            return (state, early);
        }

        if should_focus_target {
            let restore_target = match check_ctx
                .reg
                .and_then(|r| r.restore_target_token.as_deref())
                .or(check_ctx.pause_snapshot.input_target_token.as_deref())
            {
                Some(token) => token,
                None => {
                    return (
                        state,
                        ResumeRestorationOutcome::FailedClean(PlatformError::invalid_argument(
                            "恢复指针或持有输入时必须包含目标令牌。",
                        )),
                    );
                }
            };

            drop(state);
            let focus_res = focus_target_checked(desktop, restore_target);
            state = self.state.lock().unwrap();
            if let Err(err) = focus_res {
                return (state, ResumeRestorationOutcome::FailedClean(err));
            }
            let (next_state, early) = self.revalidate_resume_target_state(
                state,
                desktop,
                check_ctx,
                Some(restore_target),
                resume_guard,
            );
            state = next_state;
            if let Some(early) = early {
                return (state, early);
            }

            if should_restore_pointer {
                let target_pointer = check_ctx
                    .reg
                    .and_then(|r| r.pointer_to_restore.as_ref())
                    .expect("pointer_to_restore checked by should_restore_pointer");
                let move_action = match target_pointer {
                    PausePoint::Physical(pt) => NativeInputAction::PointerMovePhysical(*pt),
                    PausePoint::Display(pt) => NativeInputAction::PointerMoveDisplay(pt.clone()),
                };
                drop(state);
                let move_res = submit_native_action(desktop, restore_target, &move_action);
                state = self.state.lock().unwrap();
                match move_res {
                    Ok(SubmissionOutcome::Submitted) => {
                        resume_guard.consume_confirmation(&mut state);
                        let (next_state, early) = self.revalidate_resume_target_state(
                            state,
                            desktop,
                            check_ctx,
                            Some(restore_target),
                            resume_guard,
                        );
                        state = next_state;
                        if let Some(early) = early {
                            return (state, early);
                        }
                    }
                    Ok(SubmissionOutcome::Rejected) => {
                        return (
                            state,
                            ResumeRestorationOutcome::FailedClean(PlatformError::new(
                                "RESOURCE_DENIED",
                                "恢复指针位置被原生端明确拒绝，保持 paused 状态。",
                            )),
                        );
                    }
                    Err(err) if is_pre_dispatch_error(&err) => {
                        return (state, ResumeRestorationOutcome::FailedClean(err));
                    }
                    Ok(SubmissionOutcome::Uncertain) | Err(_) => {
                        return (
                            state,
                            ResumeRestorationOutcome::Uncertain {
                                cleanup: CleanupOutcome::NotRequired,
                            },
                        );
                    }
                }
            }

            for held in paused_held_inputs {
                let action = match held {
                    HeldInput::Key { key } => NativeInputAction::KeyDown(key.clone()),
                    HeldInput::Button { button } => NativeInputAction::PointerButtonDown(*button),
                };
                resume_guard.in_flight_press = Some(held.clone());
                drop(state);
                let submit_res = submit_native_action(desktop, restore_target, &action);
                state = self.state.lock().unwrap();
                resume_guard.in_flight_press = None;
                match submit_res {
                    Ok(SubmissionOutcome::Submitted) => {
                        resume_guard.consume_confirmation(&mut state);
                        resume_guard.restored_held.push(held.clone());
                        let (next_state, early) = self.revalidate_resume_target_state(
                            state,
                            desktop,
                            check_ctx,
                            Some(restore_target),
                            resume_guard,
                        );
                        state = next_state;
                        if let Some(early) = early {
                            return (state, early);
                        }
                    }
                    Ok(SubmissionOutcome::Rejected) => {
                        let cleanup = deferred_resume_cleanup_outcome(&resume_guard.restored_held);
                        let error = PlatformError::new(
                            "RESOURCE_DENIED",
                            "恢复持有输入被原生端明确拒绝，保持 paused 状态。",
                        );
                        let outcome = if cleanup == CleanupOutcome::NotRequired {
                            ResumeRestorationOutcome::FailedClean(error)
                        } else {
                            ResumeRestorationOutcome::CleanupPending {
                                error,
                                restore_paused: true,
                            }
                        };
                        return (state, outcome);
                    }
                    Err(err) if is_pre_dispatch_error(&err) => {
                        let outcome = rollback_resume_error(err, &resume_guard.restored_held);
                        return (state, outcome);
                    }
                    Ok(SubmissionOutcome::Uncertain) | Err(_) => {
                        record_potentially_held_press(&mut resume_guard.restored_held, &action);
                        let cleanup = deferred_resume_cleanup_outcome(&resume_guard.restored_held);
                        return (state, ResumeRestorationOutcome::Uncertain { cleanup });
                    }
                }
            }
        } else if let Some(restore_target) = check_ctx.pause_snapshot.input_target_token.as_deref()
        {
            let (next_state, early) = self.revalidate_resume_target_state(
                state,
                desktop,
                check_ctx,
                Some(restore_target),
                resume_guard,
            );
            state = next_state;
            if let Some(early) = early {
                return (state, early);
            }
        }

        let effective_restore_target = check_ctx
            .reg
            .and_then(|r| r.restore_target_token.as_deref())
            .or(check_ctx.pause_snapshot.input_target_token.as_deref());
        let resumed_pointer = if should_restore_pointer {
            check_ctx.reg.and_then(|r| r.pointer_to_restore.clone())
        } else {
            let (ptr_probe_id, call_cancel) = arm_call_probe_cancel(
                &mut state,
                check_ctx.lease_id,
                check_ctx.generation,
                check_ctx.probe_cancel.as_ref(),
            );
            drop(state);
            let mut ptr_guard = CallProbeGuard::active(
                self,
                check_ctx.lease_id,
                check_ctx.generation,
                ptr_probe_id,
                call_cancel.clone(),
            );
            let ptr_probe_dl = ProbeDeadline::new(
                Some(*check_ctx.rpc_wall_start + check_ctx.rpc_deadline_budget),
                Some(call_cancel.clone()),
            );
            let ptr_probe_res =
                self.run_native_probe(desktop, ptr_probe_dl, |d, p| query_pointer_position(d, p));
            ptr_guard.disarm();
            state = self.state.lock().unwrap();
            clear_call_probe_cancel(
                &mut state,
                check_ctx.lease_id,
                check_ctx.generation,
                ptr_probe_id,
            );
            let (next_state, early) = self.revalidate_resume_target_state(
                state,
                desktop,
                check_ctx,
                effective_restore_target,
                resume_guard,
            );
            state = next_state;
            if let Some(early) = early {
                return (state, early);
            }
            match ptr_probe_res {
                Ok(Ok(pt)) => Some(pt),
                Ok(Err(err))
                    if matches!(err.code, "DEADLINE_EXCEEDED" | "DESKTOP_BUSY")
                        || (err.code == "SESSION_UNAVAILABLE"
                            && (call_cancel.is_cancelled()
                                || check_ctx
                                    .probe_cancel
                                    .as_ref()
                                    .is_some_and(ProbeCancel::is_cancelled))) =>
                {
                    let outcome = rollback_resume_error(err, &resume_guard.restored_held);
                    return (state, outcome);
                }
                Err(exec_err) => {
                    let outcome = rollback_resume_error(exec_err, &resume_guard.restored_held);
                    return (state, outcome);
                }
                Ok(Err(_)) => None,
            }
        };

        (
            state,
            ResumeRestorationOutcome::Completed { resumed_pointer },
        )
    }

    #[cfg(test)]
    pub(crate) fn handle_segment_submit(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        deadline_ms: u64,
    ) -> Result<SegmentResult, PlatformError> {
        self.handle_segment_submit_with_context(params, ctx, desktop, deadline_ms, None)
    }

    #[cfg(test)]
    pub(crate) fn handle_segment_submit_with_context(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        deadline_ms: u64,
        cancel: Option<ProbeCancel>,
    ) -> Result<SegmentResult, PlatformError> {
        let submit_wall_start = Instant::now();
        self.handle_segment_submit_with_budget(
            params,
            ctx,
            desktop,
            submit_wall_start,
            Duration::from_millis(deadline_ms),
            None,
            cancel,
            None,
            &mut false,
        )
    }

    pub(crate) fn handle_segment_submit_with_deadline(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        deadline: Instant,
        cancel: Option<ProbeCancel>,
        resources: Option<&ResourceAccess>,
    ) -> Result<SegmentResult, SegmentSubmitError> {
        let mut receipt_seen = false;
        let submit_wall_start = Instant::now();
        let submit_deadline_budget = deadline.saturating_duration_since(submit_wall_start);
        self.handle_segment_submit_with_budget(
            params,
            ctx,
            desktop,
            submit_wall_start,
            submit_deadline_budget,
            Some(deadline),
            cancel,
            resources,
            &mut receipt_seen,
        )
        .map_err(|error| SegmentSubmitError {
            error,
            not_admitted: !receipt_seen,
        })
    }

    #[allow(clippy::too_many_arguments)]
    fn handle_segment_submit_with_budget(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        submit_wall_start: Instant,
        submit_deadline_budget: Duration,
        absolute_deadline: Option<Instant>,
        cancel: Option<ProbeCancel>,
        resources: Option<&ResourceAccess>,
        receipt_seen: &mut bool,
    ) -> Result<SegmentResult, PlatformError> {
        if submit_deadline_budget.is_zero() {
            return Err(
                PlatformError::new("DEADLINE_EXCEEDED", "输入段请求已超过截止时间。")
                    .with_retry("afterQuery"),
            );
        }
        for key in params.keys() {
            if !matches!(
                key.as_str(),
                "leaseId"
                    | "generation"
                    | "segmentId"
                    | "payloadHash"
                    | "targetToken"
                    | "operation"
                    | "trajectoryRef"
            ) {
                return Err(PlatformError::invalid_argument(format!(
                    "segment.submit 包含未知参数字段：{key}"
                )));
            }
        }
        let lease_id = require_non_empty_string(params, "leaseId")?;
        let generation = require_u64_in_range(params, "generation", 0, MAX_SAFE_INT)?;
        let segment_id = require_non_empty_string(params, "segmentId")?;
        let payload_hash = require_sha256_hex(params, "payloadHash")?;
        let target_token = require_non_empty_string(params, "targetToken")?;
        let operation = params
            .get("operation")
            .ok_or_else(|| PlatformError::invalid_argument("segment.submit 缺少 operation。"))?;

        let trajectory_ref: Option<TrajectoryRef> = match params.get("trajectoryRef") {
            None => None,
            Some(val) => {
                let parsed: TrajectoryRef = serde_json::from_value(val.clone()).map_err(|_| {
                    PlatformError::invalid_argument("segment.submit 的 trajectoryRef 结构无效。")
                })?;
                parsed.validate()?;
                Some(parsed)
            }
        };

        let expected_hash =
            compute_segment_payload_hash(&target_token, operation, trajectory_ref.as_ref())?;
        if expected_hash != payload_hash {
            return Err(PlatformError::invalid_argument(
                "segment.submit 的 payloadHash 与实际参数摘要不匹配。",
            ));
        }

        let mut state = self.state.lock().unwrap();

        let receipt_key = (ctx.workspace_id.clone(), segment_id.clone());
        if let Some(receipt) = state.segment_receipts.get(&receipt_key) {
            *receipt_seen = true;
            if receipt.lease_id == lease_id
                && receipt.generation == generation
                && receipt.payload_hash == payload_hash
            {
                return Ok(receipt.result.clone());
            }
            return Err(PlatformError::new(
                "REQUEST_CONFLICT",
                "相同 segmentId 的租约身份或参数摘要与已有收据冲突。",
            ));
        }

        if self.enforce_emergency_lock_locked(&mut state, desktop) {
            ensure_lease_caller_authorized(&state, &lease_id, ctx)?;
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "桌面处于急停锁定状态，拒绝派发输入段。",
            ));
        }
        self.refresh_lease_expiry_locked(&mut state, desktop);

        let needs_start_pointer = operation.get("action").and_then(Value::as_str)
            == Some("pointer.move")
            && operation
                .get("params")
                .and_then(|p| p.get("durationMs"))
                .and_then(Value::as_u64)
                .is_some_and(|d| d > 0);

        let (lease_targets, submit_control_revision, submit_segment_revision, display_click) = {
            let lease = require_segment_slot(&mut state, &lease_id, generation, ctx)?;
            if !lease.targets.contains(&target_token) {
                return Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "输入段 targetToken 不在该租约已授权的目标集合内。",
                ));
            }
            (
                lease.targets.clone(),
                lease.control_revision,
                lease.segment_revision,
                lease.display_click.clone(),
            )
        };

        let submit_probe_ctx = ProbeDeadline::new(
            absolute_deadline.or(Some(submit_wall_start + submit_deadline_budget)),
            cancel.clone(),
        );
        let bound_fallbacks =
            match verify_target_expiry_locked(&state, &target_token, current_utc_nanos())
                .and_then(|()| collect_bound_target_fallbacks_locked(&state, &lease_targets))
            {
                Ok(fallbacks) => fallbacks,
                Err(err) => {
                    let has_held = state
                        .current_lease
                        .as_ref()
                        .is_some_and(|l| !l.held_inputs.is_empty());
                    if has_held
                        && matches!(
                            err.code,
                            "TARGET_LOST" | "RESOURCE_DENIED" | "SESSION_UNAVAILABLE"
                        )
                    {
                        let _state = self.handle_admission_target_loss(
                            state,
                            &lease_id,
                            generation,
                            ctx,
                            desktop,
                            "TARGET_LOST",
                            submit_probe_ctx,
                        );
                    }
                    return Err(err);
                }
            };
        if display_click.is_some()
            && operation.get("action").and_then(Value::as_str) != Some("pointer.click")
        {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "该显示目标仅授权屏内点击。",
            ));
        }
        // Only the original window and the hold state observed on this lease
        // may be used. The revision checks below reject concurrent transitions.
        let replay = if let Some(reference) = trajectory_ref.as_ref() {
            if operation.get("action").and_then(Value::as_str) != Some("input.trajectory") {
                return Err(PlatformError::invalid_argument(
                    "trajectoryRef 仅用于轨迹动作。",
                ));
            }
            if !state
                .bound_targets
                .get(&target_token)
                .is_some_and(|target| {
                    target.descriptor.kind == TargetKind::Window
                        && target.owner_workspace == ctx.workspace_id
                })
            {
                return Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "轨迹回放需要已授权的窗口。",
                ));
            }
            Some((
                reference,
                state.current_lease.as_ref().unwrap().held_inputs.clone(),
            ))
        } else {
            None
        };

        let (submit_probe_id, submit_call_cancel) =
            arm_call_probe_cancel(&mut state, &lease_id, generation, cancel.as_ref());
        drop(state);
        let mut submit_guard = CallProbeGuard::active(
            self,
            &lease_id,
            generation,
            submit_probe_id,
            submit_call_cancel.clone(),
        );
        let submit_probe_dl =
            ProbeDeadline::new(submit_probe_ctx.deadline, Some(submit_call_cancel));
        let probe_token = target_token.clone();
        let probe_fallbacks = bound_fallbacks.clone();
        let (target_check, live_pointer, admission_targets_res, current_topology) = match self
            .run_native_probe(desktop, submit_probe_dl, move |d, p| {
                let target_check = match verify_target_checked(d, &probe_token, p) {
                    Ok(TargetStatus::Active) => Ok(()),
                    Ok(_) => Err(PlatformError::target_lost("输入目标已失焦、失效或丢失。")),
                    Err(err) => Err(err),
                };
                if target_check.is_ok() {
                    let ptr = d
                        .pointer_position_with_deadline(p)
                        .and_then(|pt| pt.validate().map(|()| pt));
                    let adm = build_target_states_from_fallbacks(&probe_fallbacks, d, p);
                    let topo = if adm.is_ok() {
                        d.topology_with_deadline(p).ok()
                    } else {
                        None
                    };
                    (target_check, Some(ptr), Some(adm), topo)
                } else {
                    (target_check, None, None, None)
                }
            }) {
            Ok(tuple) => tuple,
            Err(exec_err) => (Err(exec_err), None, None, None),
        };
        // Decode, verify and expand before re-locking the coordinator. Defer
        // errors until after the concurrent receipt and lease checks.
        let replay = replay
            .filter(|_| target_check.is_ok())
            .map(|(reference, held)| {
                submit_probe_ctx.check()?;
                if !desktop.emitter().supports_window_trajectory() {
                    return Err(PlatformError::capability_not_implemented(
                        "输入端口不支持窗口轨迹。",
                    ));
                }
                let access = resources.ok_or_else(|| {
                    PlatformError::capability_not_implemented("轨迹需要独立资源连接。")
                })?;
                if access.owner.session != ctx.session_id
                    || access.owner.workspace_id != ctx.workspace_id
                {
                    return Err(PlatformError::new(
                        "RESOURCE_DENIED",
                        "轨迹资源不属于当前控制会话。",
                    ));
                }
                let _slot = access.try_trajectory_check().ok_or_else(|| {
                    PlatformError::new("LIMIT_EXCEEDED", "并发轨迹校验数量超出上限。")
                        .with_retry("afterQuery")
                })?;
                let (source, document) = access.hub.store.playback(
                    &access.owner,
                    reference,
                    submit_wall_start + submit_deadline_budget,
                )?;
                submit_probe_ctx.check()?;
                let duration = document.events.last().map_or(0, |event| event.at_us());
                let events = expand_window_trajectory(
                    operation,
                    reference,
                    document,
                    current_topology.as_ref(),
                )?;
                check_trajectory_holds(&held, &events)?;
                Ok((source, events, duration))
            });
        submit_guard.disarm();
        let mut state = self.state.lock().unwrap();
        clear_call_probe_cancel(&mut state, &lease_id, generation, submit_probe_id);

        if let Some(receipt) = state.segment_receipts.get(&receipt_key) {
            *receipt_seen = true;
            if receipt.lease_id == lease_id
                && receipt.generation == generation
                && receipt.payload_hash == payload_hash
            {
                return Ok(receipt.result.clone());
            }
            return Err(PlatformError::new(
                "REQUEST_CONFLICT",
                "相同 segmentId 的租约身份或参数摘要与已有收据冲突。",
            ));
        }

        if self.enforce_emergency_lock_locked(&mut state, desktop) {
            ensure_lease_caller_authorized(&state, &lease_id, ctx)?;
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "桌面处于急停锁定状态，拒绝派发输入段。",
            ));
        }
        self.refresh_lease_expiry_locked(&mut state, desktop);

        {
            let lease = require_segment_slot(&mut state, &lease_id, generation, ctx)?;
            if lease.control_revision != submit_control_revision {
                return Err(PlatformError::new(
                    "DESKTOP_BUSY",
                    "输入段准入探测期间租约经历了暂停或恢复转换，请重新查询后提交。",
                )
                .with_retry("afterQuery"));
            }
            if lease.segment_revision != submit_segment_revision {
                return Err(PlatformError::new(
                    "DESKTOP_BUSY",
                    "准入探测期间该租约已接纳另一输入段，请重新查询后提交。",
                )
                .with_retry("afterQuery"));
            }
        }

        if submit_wall_start.elapsed() >= submit_deadline_budget {
            return Err(
                PlatformError::new("DEADLINE_EXCEEDED", "输入段执行超出时限。")
                    .with_retry("afterQuery"),
            );
        }
        submit_probe_ctx.check()?;

        if let Err(err) = target_check {
            if matches!(err.code, "DEADLINE_EXCEEDED" | "DESKTOP_BUSY")
                || (err.code == "SESSION_UNAVAILABLE" && submit_probe_ctx.is_cancelled())
            {
                return Err(err);
            }
            let has_held = state
                .current_lease
                .as_ref()
                .is_some_and(|l| !l.held_inputs.is_empty());
            if has_held
                && matches!(
                    err.code,
                    "TARGET_LOST" | "RESOURCE_DENIED" | "SESSION_UNAVAILABLE"
                )
            {
                let _state = self.handle_admission_target_loss(
                    state,
                    &lease_id,
                    generation,
                    ctx,
                    desktop,
                    "TARGET_LOST",
                    submit_probe_ctx,
                );
            }
            return Err(err);
        }

        if let Err(err) = verify_target_expiry_locked(&state, &target_token, current_utc_nanos()) {
            if state
                .current_lease
                .as_ref()
                .is_some_and(|l| !l.held_inputs.is_empty())
            {
                let _state = self.handle_admission_target_loss(
                    state,
                    &lease_id,
                    generation,
                    ctx,
                    desktop,
                    "TARGET_LOST",
                    submit_probe_ctx,
                );
            }
            return Err(err);
        }

        let admission_targets = match admission_targets_res.expect("targets built when active") {
            Ok(targets_state) => targets_state,
            Err(err) => {
                if matches!(err.code, "DEADLINE_EXCEEDED" | "DESKTOP_BUSY")
                    || (err.code == "SESSION_UNAVAILABLE" && submit_probe_ctx.is_cancelled())
                {
                    return Err(err);
                }
                if state
                    .current_lease
                    .as_ref()
                    .is_some_and(|l| !l.held_inputs.is_empty())
                {
                    let _state = self.handle_admission_target_loss(
                        state,
                        &lease_id,
                        generation,
                        ctx,
                        desktop,
                        "TARGET_LOST",
                        submit_probe_ctx,
                    );
                }
                return Err(err);
            }
        };
        if let Some(scope) = &display_click
            && current_topology.as_ref() != Some(scope.topology.as_ref())
        {
            return Err(PlatformError::new(
                "DISPLAY_TOPOLOGY_CHANGED",
                "显示拓扑在选择后发生了变化，请重新选择。",
            ));
        }
        let baseline_drift = state
            .current_lease
            .as_ref()
            .and_then(|lease| lease.baseline_targets.as_deref())
            .and_then(|baseline| check_baseline_target_drift(baseline, &admission_targets).err());
        if let Some((err, drift_reason)) = baseline_drift {
            let _state = self.pause_active_lease_on_drift(
                state,
                &lease_id,
                generation,
                ctx,
                desktop,
                drift_reason,
                submit_probe_ctx,
            );
            return Err(err.with_retry("afterQuery"));
        }

        let current_pointer = {
            let lease = state.current_lease.as_mut().unwrap();
            match live_pointer.expect("pointer probed when target active") {
                Ok(pt) => {
                    lease.physical_pointer = match &pt {
                        PausePoint::Physical(phys) => Some(*phys),
                        PausePoint::Display(_) => None,
                    };
                    lease.pointer = Some(pt);
                }
                #[cfg(feature = "test-authority")]
                Err(ref err) if err.code == "CAPABILITY_NOT_IMPLEMENTED" => {
                    if lease.pointer.is_none() {
                        let origin = PhysicalPoint { x: 0, y: 0 };
                        lease.physical_pointer = Some(origin);
                        lease.pointer = Some(PausePoint::Physical(origin));
                    }
                }
                Err(err) if needs_start_pointer => return Err(err),
                Err(_) => {}
            }
            lease.pointer.clone()
        };
        let target_admission = admission_targets
            .iter()
            .find(|ts| ts.target_token == target_token)
            .ok_or_else(|| PlatformError::target_lost("输入段目标不在租约实时检查集合中。"))?;
        let expected_target_version = target_admission.target_version.clone();
        let expected_topology_version = target_admission.topology_version.clone();

        let (playback, atomic_events, original_duration_us) = match replay {
            Some(prepared) => {
                let (source, events, duration) = prepared?;
                (Some(source), events, Some(duration))
            }
            None => {
                let events = expand_input_operation(
                    operation,
                    trajectory_ref.as_ref(),
                    current_pointer.as_ref(),
                    current_topology.as_ref(),
                )?;
                if let Some(scope) = &display_click {
                    let Some(NativeInputAction::PointerMoveDisplay(point)) =
                        events.first().map(|event| &event.action)
                    else {
                        return Err(PlatformError::invalid_argument("点击必须指定屏内像素点。"));
                    };
                    scope.check_click_point(point)?;
                }
                let duration = events
                    .iter()
                    .fold(0_u64, |acc, ev| acc.saturating_add(ev.delay_before_us));
                (None, events, (duration > 0).then_some(duration))
            }
        };
        #[cfg(test)]
        if let Some(hook) = self.after_expand_hook.lock().unwrap().take() {
            hook();
        }
        if atomic_events.len() as u64 > MAX_SEGMENT_EVENTS {
            return Err(PlatformError::new(
                "LIMIT_EXCEEDED",
                "输入段展开事件数量超过上限。",
            ));
        }

        state.ensure_segment_receipt_capacity(&receipt_key)?;
        if submit_wall_start.elapsed() >= submit_deadline_budget {
            return Err(
                PlatformError::new("DEADLINE_EXCEEDED", "输入段执行超出时限。")
                    .with_retry("afterQuery"),
            );
        }

        let running_result = SegmentResult {
            segment_id: segment_id.clone(),
            state: SegmentState::Running,
            cleanup: CleanupOutcome::NotRequired,
            agent_epoch: ctx.agent_epoch.clone(),
            pause_id: None,
        };
        running_result.validate()?;
        let publish = || {
            submit_probe_ctx.check()?;
            state.record_segment_receipt(
                receipt_key.clone(),
                SegmentReceipt {
                    lease_id: lease_id.clone(),
                    generation,
                    payload_hash: payload_hash.clone(),
                    result: running_result,
                },
            )
        };
        if let Some(recording) = playback {
            recording.admit(publish)?;
        } else {
            publish()?;
        }
        // From here on even a failure that removes the running receipt is post-admission.
        *receipt_seen = true;

        {
            let lease = require_active_owner_lease_mut(&mut state, &lease_id, generation, ctx)?;
            if lease.baseline_targets.is_none() {
                lease.baseline_targets = Some(admission_targets.clone());
            }
            lease.segment_revision = lease.segment_revision.wrapping_add(1);
            lease.in_flight = Some(InFlightSegment {
                target_token: target_token.clone(),
                pause_requested: false,
                drift_pause_reason: None,
            });
        }
        self.wait_cv.notify_all();

        let (_state, result) = self.drive_segment_events(
            state,
            ctx,
            desktop,
            SegmentRun {
                lease_id,
                generation,
                receipt_key,
                segment_id,
                payload_hash,
                target_token,
                admission_targets,
                expected_target_version,
                expected_topology_version,
                events: atomic_events,
                start_index: 0,
                first_delay_override: None,
                prior_active_elapsed_us: 0,
                original_duration_us,
                prior_cumulative_shift_us: 0,
                dispatched_count: 0,
                fresh_submit: true,
                probe_cancel: cancel,
            },
            submit_wall_start,
            submit_deadline_budget,
        );
        result
    }

    #[allow(clippy::too_many_arguments)]
    fn pause_active_lease_on_drift<'a>(
        &'a self,
        mut state: MutexGuard<'a, CoordinatorState>,
        lease_id: &str,
        generation: u64,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        reason: &str,
        probe_deadline: ProbeDeadline,
    ) -> MutexGuard<'a, CoordinatorState> {
        let baseline = state
            .current_lease
            .as_ref()
            .filter(|l| l.lease_id == lease_id && l.generation == generation)
            .and_then(|l| l.baseline_targets.clone());
        let baseline_opt = baseline.as_deref().map(|targets| (targets, true));
        let (next_state, res) = self.finalize_pause(
            state,
            lease_id,
            generation,
            ctx,
            desktop,
            None,
            None,
            baseline_opt,
            Some(reason),
            false,
            probe_deadline,
        );
        state = next_state;
        if res.is_err()
            && let Some(lease) = state
                .current_lease
                .as_ref()
                .filter(|l| l.lease_id == lease_id && l.generation == generation)
        {
            let now_us = desktop.clock().now_us();
            let revoke_reason = if lease_emergency_invalidated(lease, desktop) {
                "EMERGENCY_LOCKED"
            } else if now_us >= lease.expires_at_us {
                "LEASE_EXPIRED"
            } else {
                reason
            };
            self.revoke_current_lease_locked(&mut state, desktop, revoke_reason);
        }
        self.wait_cv.notify_all();
        state
    }

    #[allow(clippy::too_many_arguments)]
    fn finalize_idle_pause_or_drift<'a>(
        &'a self,
        state: MutexGuard<'a, CoordinatorState>,
        lease_id: &str,
        generation: u64,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        drift_pause_reason: Option<&str>,
        probe_deadline: ProbeDeadline,
    ) -> MutexGuard<'a, CoordinatorState> {
        if let Some(drift_reason) = drift_pause_reason {
            self.pause_active_lease_on_drift(
                state,
                lease_id,
                generation,
                ctx,
                desktop,
                drift_reason,
                probe_deadline,
            )
        } else {
            self.finalize_or_uncertain_pausing(
                state,
                lease_id,
                generation,
                ctx,
                desktop,
                probe_deadline,
            )
        }
    }

    fn finish_segment_emergency_stop_locked<'a>(
        &'a self,
        mut state: MutexGuard<'a, CoordinatorState>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        run: &SegmentRun,
        dispatched_count: usize,
    ) -> (
        MutexGuard<'a, CoordinatorState>,
        Result<SegmentResult, PlatformError>,
    ) {
        let interrupted =
            PlatformError::new("RESOURCE_DENIED", "桌面进入急停锁定状态，终止输入段。");
        let Some(lease) = state
            .current_lease
            .as_mut()
            .filter(|lease| lease.lease_id == run.lease_id && lease.generation == run.generation)
        else {
            return (state, Err(interrupted));
        };
        lease.in_flight = None;
        lease.suspended_segment = None;
        if dispatched_count == 0 {
            clear_or_reject_pending_receipt(&mut state, run, ctx);
            self.revoke_current_lease_locked(&mut state, desktop, "EMERGENCY_LOCKED");
            self.wait_cv.notify_all();
            return (state, Err(interrupted));
        }
        let result = finish_uncertain_segment_locked(
            self,
            &mut state,
            desktop,
            ctx,
            run.receipt_key.clone(),
            run.lease_id.clone(),
            run.generation,
            run.segment_id.clone(),
            run.payload_hash.clone(),
        );
        self.wait_cv.notify_all();
        (state, result)
    }

    fn finish_segment_deadline_exceeded_locked<'a>(
        &'a self,
        mut state: MutexGuard<'a, CoordinatorState>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        run: &SegmentRun,
        dispatched_count: usize,
    ) -> (
        MutexGuard<'a, CoordinatorState>,
        Result<SegmentResult, PlatformError>,
    ) {
        if let Some(lease) = state.current_lease.as_mut() {
            lease.in_flight = None;
            lease.suspended_segment = None;
        }
        self.wait_cv.notify_all();
        if dispatched_count == 0 {
            clear_or_reject_pending_receipt(&mut state, run, ctx);
            return (
                state,
                Err(
                    PlatformError::new("DEADLINE_EXCEEDED", "输入段执行超出时限。")
                        .with_retry("afterQuery"),
                ),
            );
        }
        let res = finish_uncertain_segment_locked(
            self,
            &mut state,
            desktop,
            ctx,
            run.receipt_key.clone(),
            run.lease_id.clone(),
            run.generation,
            run.segment_id.clone(),
            run.payload_hash.clone(),
        );
        (state, res)
    }

    #[allow(clippy::too_many_arguments)]
    fn handle_segment_pause_req_locked<'a>(
        &'a self,
        mut state: MutexGuard<'a, CoordinatorState>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        run: &SegmentRun,
        dispatched_count: usize,
        idx: usize,
        remaining_delay_us: u64,
        active_elapsed_us: u64,
        cumulative_shift_us: u64,
        drift_pause_reason: Option<&'static str>,
        probe_deadline: ProbeDeadline,
    ) -> (
        MutexGuard<'a, CoordinatorState>,
        Result<SegmentResult, PlatformError>,
    ) {
        if let Some(drift_reason) = drift_pause_reason {
            if dispatched_count == 0 {
                let should_pause = {
                    let lease = state.current_lease.as_mut().unwrap();
                    lease.in_flight = None;
                    lease.suspended_segment = None;
                    let has_held = !lease.held_inputs.is_empty();
                    let should_fin =
                        lease.state == LeaseState::Pausing && lease.pending_pause.is_none();
                    has_held || should_fin
                };
                clear_or_reject_pending_receipt(&mut state, run, ctx);
                if should_pause {
                    state = self.pause_active_lease_on_drift(
                        state,
                        &run.lease_id,
                        run.generation,
                        ctx,
                        desktop,
                        drift_reason,
                        probe_deadline,
                    );
                }
                self.wait_cv.notify_all();
                return (
                    state,
                    Err(PlatformError::target_lost(
                        "输入目标已失焦、失效或拓扑已变化。",
                    )),
                );
            }
            return self.suspend_segment_on_pause(
                state,
                ctx,
                desktop,
                run,
                dispatched_count,
                idx,
                remaining_delay_us,
                active_elapsed_us,
                cumulative_shift_us,
                Some(drift_reason),
                false,
                true,
                probe_deadline,
            );
        }
        self.suspend_segment_on_pause(
            state,
            ctx,
            desktop,
            run,
            dispatched_count,
            idx,
            remaining_delay_us,
            active_elapsed_us,
            cumulative_shift_us,
            None,
            true,
            false,
            probe_deadline,
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn handle_admission_target_loss<'a>(
        &'a self,
        state: MutexGuard<'a, CoordinatorState>,
        lease_id: &str,
        generation: u64,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        reason: &str,
        probe_deadline: ProbeDeadline,
    ) -> MutexGuard<'a, CoordinatorState> {
        self.pause_active_lease_on_drift(
            state,
            lease_id,
            generation,
            ctx,
            desktop,
            reason,
            probe_deadline,
        )
    }

    fn drive_segment_events<'a>(
        &'a self,
        mut state: MutexGuard<'a, CoordinatorState>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        run: SegmentRun,
        rpc_wall_start: Instant,
        rpc_deadline_budget: Duration,
    ) -> (
        MutexGuard<'a, CoordinatorState>,
        Result<SegmentResult, PlatformError>,
    ) {
        let _timer_guard = if run
            .original_duration_us
            .is_some_and(|duration| duration > 0)
        {
            HighResTimerGuard::new()
        } else {
            HighResTimerGuard::disabled()
        };
        let seg_wall_start = Instant::now();
        let seg_clock_start_us = desktop.clock().now_us();
        let slice_wall_start = Instant::now();
        let slice_clock_start_us = desktop.clock().now_us();
        let mut dispatched_count = run.dispatched_count;
        let mut next_deadline_us: u64 = 0;
        let mut cumulative_shift_us = run.prior_cumulative_shift_us;
        let max_cumulative_shift_us =
            MIN_CUMULATIVE_SHIFT_US.max(run.original_duration_us.unwrap_or_default() / 50);
        let mut condvar_cushion_us = self.condvar_cushion_us.load(Ordering::Relaxed);

        let active_elapsed_now = |wall_start: &Instant, clock_start_us: u64| {
            let cur = desktop
                .clock()
                .now_us()
                .saturating_sub(clock_start_us)
                .max(u64::try_from(wall_start.elapsed().as_micros()).unwrap_or(u64::MAX));
            run.prior_active_elapsed_us
                .saturating_add(cur)
                .min(86_400_000_000)
        };
        let slice_elapsed_now = || {
            desktop
                .clock()
                .now_us()
                .saturating_sub(slice_clock_start_us)
                .max(u64::try_from(slice_wall_start.elapsed().as_micros()).unwrap_or(u64::MAX))
        };

        for (idx, event) in run.events.iter().enumerate().skip(run.start_index) {
            let delay_us = if idx == run.start_index {
                run.first_delay_override.unwrap_or(event.delay_before_us)
            } else {
                event.delay_before_us
            };
            next_deadline_us = next_deadline_us.saturating_add(delay_us);

            loop {
                let (pause_req, drift_pause_reason, release_req, expires_at_us) =
                    {
                        let Some(lease) = state.current_lease.as_ref().filter(|l| {
                            l.lease_id == run.lease_id && l.generation == run.generation
                        }) else {
                            self.wait_cv.notify_all();
                            return (
                                state,
                                Err(PlatformError::new(
                                    "LEASE_EXPIRED",
                                    "输入段执行期间桌面租约已失效或撤销。",
                                )),
                            );
                        };
                        (
                            lease.segment_pause_requested(desktop),
                            lease.in_flight.as_ref().and_then(|f| f.drift_pause_reason),
                            lease.release_waiters > 0,
                            lease.expires_at_us,
                        )
                    };

                let now_slice_us = slice_elapsed_now();
                let remaining_delay_us = next_deadline_us.saturating_sub(now_slice_us);

                if release_req {
                    let remaining_rpc =
                        rpc_deadline_budget.saturating_sub(rpc_wall_start.elapsed());
                    let active_elapsed_us = active_elapsed_now(&seg_wall_start, seg_clock_start_us);
                    return self.abort_segment_on_release(
                        state,
                        ctx,
                        desktop,
                        &run,
                        dispatched_count,
                        idx,
                        remaining_delay_us,
                        active_elapsed_us,
                        cumulative_shift_us,
                        remaining_rpc,
                    );
                }

                let emg_invalidated = state.current_lease.as_ref().is_some_and(|l| {
                    l.lease_id == run.lease_id
                        && l.generation == run.generation
                        && lease_emergency_invalidated(l, desktop)
                });
                if desktop.emergency().state() == EmergencyState::Locked || emg_invalidated {
                    return self.finish_segment_emergency_stop_locked(
                        state,
                        ctx,
                        desktop,
                        &run,
                        dispatched_count,
                    );
                }

                let now_clock_us = desktop.clock().now_us();
                if now_clock_us >= expires_at_us {
                    let active_elapsed_us = active_elapsed_now(&seg_wall_start, seg_clock_start_us);
                    return self.expire_in_flight_segment_locked(
                        state,
                        ctx,
                        desktop,
                        &run,
                        dispatched_count,
                        idx,
                        active_elapsed_us,
                        cumulative_shift_us,
                    );
                }

                if pause_req {
                    let active_elapsed_us = active_elapsed_now(&seg_wall_start, seg_clock_start_us);
                    let pause_probe_dl = ProbeDeadline::new(
                        Some(
                            (rpc_wall_start + rpc_deadline_budget)
                                .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                        ),
                        run.probe_cancel.clone(),
                    );
                    return self.handle_segment_pause_req_locked(
                        state,
                        ctx,
                        desktop,
                        &run,
                        dispatched_count,
                        idx,
                        remaining_delay_us,
                        active_elapsed_us,
                        cumulative_shift_us,
                        drift_pause_reason,
                        pause_probe_dl,
                    );
                }

                let rpc_elapsed = rpc_wall_start.elapsed();
                if rpc_elapsed >= rpc_deadline_budget {
                    return self.finish_segment_deadline_exceeded_locked(
                        state,
                        ctx,
                        desktop,
                        &run,
                        dispatched_count,
                    );
                }

                if now_slice_us >= next_deadline_us {
                    break;
                }

                let remaining_rpc = rpc_deadline_budget.saturating_sub(rpc_elapsed);
                let ttl_rem_us = expires_at_us.saturating_sub(now_clock_us).max(1);
                if let Some(slice) = next_condvar_wait_slice(
                    remaining_delay_us,
                    ttl_rem_us,
                    remaining_rpc,
                    condvar_cushion_us,
                ) {
                    let wait_started = Instant::now();
                    let (guard, wait_result) = self.wait_cv.wait_timeout(state, slice).unwrap();
                    state = guard;
                    if wait_result.timed_out() {
                        let next_cushion_us = update_condvar_cushion_us(
                            condvar_cushion_us,
                            slice,
                            wait_started.elapsed(),
                        );
                        if next_cushion_us != condvar_cushion_us {
                            condvar_cushion_us = next_cushion_us;
                            self.condvar_cushion_us
                                .store(next_cushion_us, Ordering::Relaxed);
                        }
                    }
                } else {
                    // Sub-cushion waits avoid OS condvar tick overshoot while still yielding the coordinator lock every <= 250us for pause/release checks.
                    drop(state);
                    let spin_start = Instant::now();
                    while spin_start.elapsed() < Duration::from_micros(250)
                        && slice_elapsed_now() < next_deadline_us
                        && rpc_wall_start.elapsed() < rpc_deadline_budget
                        && desktop.clock().now_us() < expires_at_us
                    {
                        std::hint::spin_loop();
                    }
                    state = self.state.lock().unwrap();
                }
            }

            {
                let Some(lease_exp) = state
                    .current_lease
                    .as_ref()
                    .filter(|l| l.lease_id == run.lease_id && l.generation == run.generation)
                    .map(|l| l.expires_at_us)
                else {
                    self.wait_cv.notify_all();
                    return (
                        state,
                        Err(PlatformError::new(
                            "LEASE_EXPIRED",
                            "输入段执行期间桌面租约已失效或撤销。",
                        )),
                    );
                };
                if desktop.clock().now_us() >= lease_exp {
                    let active_elapsed_us = active_elapsed_now(&seg_wall_start, seg_clock_start_us);
                    return self.expire_in_flight_segment_locked(
                        state,
                        ctx,
                        desktop,
                        &run,
                        dispatched_count,
                        idx,
                        active_elapsed_us,
                        cumulative_shift_us,
                    );
                }

                enum DriftOutcome {
                    Ok,
                    HardLoss(PlatformError),
                    PausableDrift(PlatformError, &'static str),
                    ProbeAbort(PlatformError),
                }

                let probe_prep = (|| -> Result<(String, i128), PlatformError> {
                    let bound = state.bound_targets.get(&run.target_token).ok_or_else(|| {
                        PlatformError::new(
                            "RESOURCE_DENIED",
                            format!("目标令牌未绑定：{}", run.target_token),
                        )
                    })?;
                    let expires_at_ns = bound.expires_at_ns;
                    if expires_at_ns <= current_utc_nanos() {
                        return Err(PlatformError::target_lost(format!(
                            "目标授权已超过有效期：{}",
                            run.target_token
                        )));
                    }
                    Ok((bound.descriptor.target_version.clone(), expires_at_ns))
                })();

                // Run native target probes outside the coordinator mutex, then revalidate all lease and deadline invariants before emitting.
                let drift = match probe_prep {
                    Err(e) => DriftOutcome::HardLoss(e),
                    Ok((fallback_target_version, expires_at_ns)) => {
                        let (drift_probe_id, call_cancel) = arm_call_probe_cancel(
                            &mut state,
                            &run.lease_id,
                            run.generation,
                            run.probe_cancel.as_ref(),
                        );
                        drop(state);
                        let mut drift_guard = CallProbeGuard::active(
                            self,
                            &run.lease_id,
                            run.generation,
                            drift_probe_id,
                            call_cancel.clone(),
                        );
                        let drift_probe_dl = ProbeDeadline::new(
                            Some(rpc_wall_start + rpc_deadline_budget),
                            Some(call_cancel),
                        );
                        let probe_target_token = run.target_token.clone();
                        let probe_expected_tv = run.expected_target_version.clone();
                        let probe_expected_topo = run.expected_topology_version.clone();
                        let outcome = if expires_at_ns <= current_utc_nanos() {
                            DriftOutcome::HardLoss(PlatformError::target_lost(format!(
                                "目标授权已超过有效期：{probe_target_token}"
                            )))
                        } else {
                            match self.run_native_probe(desktop, drift_probe_dl, move |d, p| {
                                match verify_target_checked(d, &probe_target_token, p) {
                                    Err(e)
                                        if matches!(e.code, "DEADLINE_EXCEEDED" | "DESKTOP_BUSY")
                                            || p.is_cancelled() =>
                                    {
                                        DriftOutcome::ProbeAbort(e)
                                    }
                                    Err(e) if e.code == "DISPLAY_TOPOLOGY_CHANGED" => {
                                        DriftOutcome::PausableDrift(e, "TOPOLOGY_CHANGED")
                                    }
                                    Err(e) => DriftOutcome::HardLoss(e),
                                    Ok(TargetStatus::Unfocused) => DriftOutcome::PausableDrift(
                                        PlatformError::target_lost("输入目标已失去前台焦点。"),
                                        "TARGET_LOST",
                                    ),
                                    Ok(TargetStatus::Lost | TargetStatus::Expired) => {
                                        DriftOutcome::HardLoss(PlatformError::target_lost(
                                            "输入目标已失效或丢失。",
                                        ))
                                    }
                                    Ok(TargetStatus::Active) => {
                                        match read_live_target_version_with_fallback(
                                            &fallback_target_version,
                                            &probe_target_token,
                                            d,
                                            p,
                                        ) {
                                            Err(e)
                                                if matches!(
                                                    e.code,
                                                    "DEADLINE_EXCEEDED" | "DESKTOP_BUSY"
                                                ) || p.is_cancelled() =>
                                            {
                                                DriftOutcome::ProbeAbort(e)
                                            }
                                            Err(e) => DriftOutcome::PausableDrift(e, "TARGET_LOST"),
                                            Ok(tv) if tv != probe_expected_tv => {
                                                DriftOutcome::PausableDrift(
                                                    PlatformError::target_lost(
                                                        "输入目标版本已发生变化。",
                                                    ),
                                                    "TARGET_LOST",
                                                )
                                            }
                                            Ok(_) => match current_topology_version(d, p) {
                                                Err(e)
                                                    if matches!(
                                                        e.code,
                                                        "DEADLINE_EXCEEDED" | "DESKTOP_BUSY"
                                                    ) || p.is_cancelled() =>
                                                {
                                                    DriftOutcome::ProbeAbort(e)
                                                }
                                                Err(e) => DriftOutcome::PausableDrift(
                                                    e,
                                                    "TOPOLOGY_CHANGED",
                                                ),
                                                Ok(topo_ver) if topo_ver != probe_expected_topo => {
                                                    DriftOutcome::PausableDrift(
                                                        PlatformError::target_lost(
                                                            "显示拓扑代次已发生变化。",
                                                        ),
                                                        "TOPOLOGY_CHANGED",
                                                    )
                                                }
                                                Ok(_) => {
                                                    if expires_at_ns <= current_utc_nanos() {
                                                        DriftOutcome::HardLoss(
                                                            PlatformError::target_lost(format!(
                                                                "目标授权已超过有效期：{probe_target_token}"
                                                            )),
                                                        )
                                                    } else {
                                                        DriftOutcome::Ok
                                                    }
                                                }
                                            },
                                        }
                                    }
                                }
                            }) {
                                Ok(inner) => inner,
                                Err(exec_err) => DriftOutcome::ProbeAbort(exec_err),
                            }
                        };
                        drift_guard.disarm();
                        state = self.state.lock().unwrap();
                        clear_call_probe_cancel(
                            &mut state,
                            &run.lease_id,
                            run.generation,
                            drift_probe_id,
                        );
                        outcome
                    }
                };

                let (
                    pause_req,
                    drift_pause_reason,
                    release_req,
                    post_probe_exp_us,
                    emg_invalidated,
                ) =
                    {
                        let Some(lease) = state.current_lease.as_ref().filter(|l| {
                            l.lease_id == run.lease_id && l.generation == run.generation
                        }) else {
                            self.wait_cv.notify_all();
                            return (
                                state,
                                Err(PlatformError::new(
                                    "LEASE_EXPIRED",
                                    "输入段执行期间桌面租约已失效或撤销。",
                                )),
                            );
                        };
                        (
                            lease.segment_pause_requested(desktop),
                            lease.in_flight.as_ref().and_then(|f| f.drift_pause_reason),
                            lease.release_waiters > 0,
                            lease.expires_at_us,
                            lease_emergency_invalidated(lease, desktop),
                        )
                    };

                if release_req {
                    let remaining_rpc =
                        rpc_deadline_budget.saturating_sub(rpc_wall_start.elapsed());
                    let active_elapsed_us = active_elapsed_now(&seg_wall_start, seg_clock_start_us);
                    return self.abort_segment_on_release(
                        state,
                        ctx,
                        desktop,
                        &run,
                        dispatched_count,
                        idx,
                        0,
                        active_elapsed_us,
                        cumulative_shift_us,
                        remaining_rpc,
                    );
                }

                if desktop.emergency().state() == EmergencyState::Locked || emg_invalidated {
                    return self.finish_segment_emergency_stop_locked(
                        state,
                        ctx,
                        desktop,
                        &run,
                        dispatched_count,
                    );
                }

                if desktop.clock().now_us() >= post_probe_exp_us {
                    let active_elapsed_us = active_elapsed_now(&seg_wall_start, seg_clock_start_us);
                    return self.expire_in_flight_segment_locked(
                        state,
                        ctx,
                        desktop,
                        &run,
                        dispatched_count,
                        idx,
                        active_elapsed_us,
                        cumulative_shift_us,
                    );
                }

                if rpc_wall_start.elapsed() >= rpc_deadline_budget {
                    return self.finish_segment_deadline_exceeded_locked(
                        state,
                        ctx,
                        desktop,
                        &run,
                        dispatched_count,
                    );
                }

                let drift = match drift {
                    DriftOutcome::Ok => {
                        match verify_target_expiry_locked(
                            &state,
                            &run.target_token,
                            current_utc_nanos(),
                        ) {
                            Ok(()) => DriftOutcome::Ok,
                            Err(err) => DriftOutcome::HardLoss(err),
                        }
                    }
                    other => other,
                };

                match drift {
                    DriftOutcome::Ok => {}
                    DriftOutcome::ProbeAbort(err) => {
                        if err.code == "DEADLINE_EXCEEDED"
                            || rpc_wall_start.elapsed() >= rpc_deadline_budget
                        {
                            return self.finish_segment_deadline_exceeded_locked(
                                state,
                                ctx,
                                desktop,
                                &run,
                                dispatched_count,
                            );
                        }
                        if let Some(lease) = state.current_lease.as_mut() {
                            lease.in_flight = None;
                            lease.suspended_segment = None;
                        }
                        if dispatched_count == 0 {
                            clear_or_reject_pending_receipt(&mut state, &run, ctx);
                            self.wait_cv.notify_all();
                            return (state, Err(err));
                        }
                        let res = finish_uncertain_segment_locked(
                            self,
                            &mut state,
                            desktop,
                            ctx,
                            run.receipt_key,
                            run.lease_id,
                            run.generation,
                            run.segment_id,
                            run.payload_hash,
                        );
                        self.wait_cv.notify_all();
                        return (state, res);
                    }
                    DriftOutcome::HardLoss(err) => {
                        let (
                            pause_req,
                            drift_pause_reason,
                            release_req,
                            should_finalize_pausing,
                            has_held,
                            emg_invalidated,
                        ) = {
                            let lease = state.current_lease.as_mut().unwrap();
                            let pause_req = lease.segment_pause_requested(desktop);
                            let drift_pause_reason =
                                lease.in_flight.as_ref().and_then(|f| f.drift_pause_reason);
                            let release_req = lease.release_waiters > 0;
                            let emg_invalidated = lease_emergency_invalidated(lease, desktop);
                            lease.in_flight = None;
                            lease.suspended_segment = None;
                            let should_fin =
                                lease.state == LeaseState::Pausing && lease.pending_pause.is_none();
                            (
                                pause_req,
                                drift_pause_reason,
                                release_req,
                                should_fin,
                                !lease.held_inputs.is_empty(),
                                emg_invalidated,
                            )
                        };
                        if dispatched_count == 0 {
                            clear_or_reject_pending_receipt(&mut state, &run, ctx);
                            if !release_req && emg_invalidated {
                                self.revoke_current_lease_locked(
                                    &mut state,
                                    desktop,
                                    "EMERGENCY_LOCKED",
                                );
                            } else if !release_req && has_held {
                                state = self.handle_admission_target_loss(
                                    state,
                                    &run.lease_id,
                                    run.generation,
                                    ctx,
                                    desktop,
                                    "TARGET_LOST",
                                    ProbeDeadline::new(
                                        Some(
                                            (rpc_wall_start + rpc_deadline_budget)
                                                .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                                        ),
                                        run.probe_cancel.clone(),
                                    ),
                                );
                            } else if !release_req && (pause_req || should_finalize_pausing) {
                                state = self.finalize_idle_pause_or_drift(
                                    state,
                                    &run.lease_id,
                                    run.generation,
                                    ctx,
                                    desktop,
                                    drift_pause_reason,
                                    ProbeDeadline::new(
                                        Some(
                                            (rpc_wall_start + rpc_deadline_budget)
                                                .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                                        ),
                                        run.probe_cancel.clone(),
                                    ),
                                );
                            }
                            self.wait_cv.notify_all();
                            return (state, Err(err));
                        }
                        let res = finish_uncertain_segment_locked(
                            self,
                            &mut state,
                            desktop,
                            ctx,
                            run.receipt_key,
                            run.lease_id,
                            run.generation,
                            run.segment_id,
                            run.payload_hash,
                        );
                        self.wait_cv.notify_all();
                        return (state, res);
                    }
                    DriftOutcome::PausableDrift(err, drift_reason) => {
                        if dispatched_count == 0 {
                            let (
                                pause_req,
                                release_req,
                                should_finalize_pausing,
                                has_held,
                                emg_invalidated,
                            ) = {
                                let lease = state.current_lease.as_mut().unwrap();
                                let pause_req = lease.segment_pause_requested(desktop);
                                let release_req = lease.release_waiters > 0;
                                let emg_invalidated = lease_emergency_invalidated(lease, desktop);
                                lease.in_flight = None;
                                lease.suspended_segment = None;
                                let should_fin = lease.state == LeaseState::Pausing
                                    && lease.pending_pause.is_none();
                                (
                                    pause_req,
                                    release_req,
                                    should_fin,
                                    !lease.held_inputs.is_empty(),
                                    emg_invalidated,
                                )
                            };
                            clear_or_reject_pending_receipt(&mut state, &run, ctx);
                            if !release_req && emg_invalidated {
                                self.revoke_current_lease_locked(
                                    &mut state,
                                    desktop,
                                    "EMERGENCY_LOCKED",
                                );
                            } else if !release_req
                                && (has_held || pause_req || should_finalize_pausing)
                            {
                                state = self.handle_admission_target_loss(
                                    state,
                                    &run.lease_id,
                                    run.generation,
                                    ctx,
                                    desktop,
                                    drift_reason,
                                    ProbeDeadline::new(
                                        Some(
                                            (rpc_wall_start + rpc_deadline_budget)
                                                .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                                        ),
                                        run.probe_cancel.clone(),
                                    ),
                                );
                            }
                            self.wait_cv.notify_all();
                            return (state, Err(err));
                        }
                        let active_elapsed_us =
                            active_elapsed_now(&seg_wall_start, seg_clock_start_us);
                        return self.suspend_segment_on_pause(
                            state,
                            ctx,
                            desktop,
                            &run,
                            dispatched_count,
                            idx,
                            0,
                            active_elapsed_us,
                            cumulative_shift_us,
                            Some(drift_reason),
                            false,
                            true,
                            ProbeDeadline::new(
                                Some(
                                    (rpc_wall_start + rpc_deadline_budget)
                                        .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                                ),
                                run.probe_cancel.clone(),
                            ),
                        );
                    }
                }

                if pause_req {
                    let active_elapsed_us = active_elapsed_now(&seg_wall_start, seg_clock_start_us);
                    return self.handle_segment_pause_req_locked(
                        state,
                        ctx,
                        desktop,
                        &run,
                        dispatched_count,
                        idx,
                        0,
                        active_elapsed_us,
                        cumulative_shift_us,
                        drift_pause_reason,
                        ProbeDeadline::new(
                            Some(
                                (rpc_wall_start + rpc_deadline_budget)
                                    .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                            ),
                            run.probe_cancel.clone(),
                        ),
                    );
                }

                let would_exceed_held = {
                    let lease = state.current_lease.as_ref().unwrap();
                    match &event.action {
                        NativeInputAction::KeyDown(k) => {
                            let item = HeldInput::Key { key: k.clone() };
                            !lease.held_inputs.contains(&item)
                                && lease.held_inputs.len() >= MAX_HELD_INPUTS
                        }
                        NativeInputAction::PointerButtonDown(b) => {
                            let item = HeldInput::Button { button: *b };
                            !lease.held_inputs.contains(&item)
                                && lease.held_inputs.len() >= MAX_HELD_INPUTS
                        }
                        _ => false,
                    }
                };
                if would_exceed_held {
                    let (
                        pause_req,
                        drift_pause_reason,
                        release_req,
                        should_finalize_pausing,
                        emg_invalidated,
                    ) = {
                        let lease = state.current_lease.as_mut().unwrap();
                        let pause_req = lease.segment_pause_requested(desktop);
                        let drift_pause_reason =
                            lease.in_flight.as_ref().and_then(|f| f.drift_pause_reason);
                        let release_req = lease.release_waiters > 0;
                        let emg_invalidated = lease_emergency_invalidated(lease, desktop);
                        lease.in_flight = None;
                        lease.suspended_segment = None;
                        let should_fin =
                            lease.state == LeaseState::Pausing && lease.pending_pause.is_none();
                        (
                            pause_req,
                            drift_pause_reason,
                            release_req,
                            should_fin,
                            emg_invalidated,
                        )
                    };
                    if dispatched_count == 0 {
                        clear_or_reject_pending_receipt(&mut state, &run, ctx);
                        if !release_req && emg_invalidated {
                            self.revoke_current_lease_locked(
                                &mut state,
                                desktop,
                                "EMERGENCY_LOCKED",
                            );
                        } else if !release_req && (pause_req || should_finalize_pausing) {
                            state = self.finalize_idle_pause_or_drift(
                                state,
                                &run.lease_id,
                                run.generation,
                                ctx,
                                desktop,
                                drift_pause_reason,
                                ProbeDeadline::new(
                                    Some(
                                        (rpc_wall_start + rpc_deadline_budget)
                                            .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                                    ),
                                    run.probe_cancel.clone(),
                                ),
                            );
                        }
                        self.wait_cv.notify_all();
                        return (
                            state,
                            Err(PlatformError::new(
                                "LIMIT_EXCEEDED",
                                "同时按住的输入数量超过上限。",
                            )),
                        );
                    }
                    let res = finish_uncertain_segment_locked(
                        self,
                        &mut state,
                        desktop,
                        ctx,
                        run.receipt_key,
                        run.lease_id,
                        run.generation,
                        run.segment_id,
                        run.payload_hash,
                    );
                    self.wait_cv.notify_all();
                    return (state, res);
                }

                if run.original_duration_us.is_some() {
                    let now_slice_us = slice_elapsed_now();
                    let lateness_us = now_slice_us.saturating_sub(next_deadline_us);
                    if lateness_us > MAX_SINGLE_LATENESS_US {
                        let active_elapsed_us =
                            active_elapsed_now(&seg_wall_start, seg_clock_start_us);
                        return self.suspend_segment_on_pause(
                            state,
                            ctx,
                            desktop,
                            &run,
                            dispatched_count,
                            idx,
                            0,
                            active_elapsed_us,
                            cumulative_shift_us,
                            Some("INPUT_TIMING_OVERRUN"),
                            false,
                            false,
                            ProbeDeadline::new(
                                Some(
                                    (rpc_wall_start + rpc_deadline_budget)
                                        .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                                ),
                                run.probe_cancel.clone(),
                            ),
                        );
                    }
                    let next_event_delay_us = run
                        .events
                        .get(idx + 1)
                        .map_or(0, |next| next.delay_before_us);
                    if lateness_us >= 1_000
                        || (next_event_delay_us > 0 && lateness_us >= next_event_delay_us)
                    {
                        if cumulative_shift_us.saturating_add(lateness_us) > max_cumulative_shift_us
                        {
                            let active_elapsed_us =
                                active_elapsed_now(&seg_wall_start, seg_clock_start_us);
                            return self.suspend_segment_on_pause(
                                state,
                                ctx,
                                desktop,
                                &run,
                                dispatched_count,
                                idx,
                                0,
                                active_elapsed_us,
                                cumulative_shift_us,
                                Some("INPUT_TIMING_OVERRUN"),
                                false,
                                false,
                                ProbeDeadline::new(
                                    Some(
                                        (rpc_wall_start + rpc_deadline_budget)
                                            .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                                    ),
                                    run.probe_cancel.clone(),
                                ),
                            );
                        }
                        cumulative_shift_us = cumulative_shift_us.saturating_add(lateness_us);
                        next_deadline_us = next_deadline_us.saturating_add(lateness_us);
                    }
                }
            }

            // Release coordinator lock around native event emission so concurrent pause/status/release never blocks.
            let delta_probe_arm = if matches!(event.action, NativeInputAction::PointerDelta { .. })
            {
                Some(arm_call_probe_cancel(
                    &mut state,
                    &run.lease_id,
                    run.generation,
                    run.probe_cancel.as_ref(),
                ))
            } else {
                None
            };
            drop(state);
            let mut delta_guard = delta_probe_arm.as_ref().map(|(probe_id, cancel)| {
                CallProbeGuard::active(
                    self,
                    &run.lease_id,
                    run.generation,
                    *probe_id,
                    cancel.clone(),
                )
            });
            let submit_outcome = submit_native_action(desktop, &run.target_token, &event.action);
            let observed_delta_probe =
                match (&submit_outcome, &event.action, &delta_probe_arm) {
                    (
                        Ok(SubmissionOutcome::Submitted),
                        NativeInputAction::PointerDelta { .. },
                        Some((_, cancel)),
                    ) => {
                        let probe_dl = ProbeDeadline::new(
                            Some(rpc_wall_start + rpc_deadline_budget),
                            Some(cancel.clone()),
                        );
                        Some(self.run_native_probe(desktop, probe_dl, |d, p| {
                            query_pointer_position(d, p)
                        }))
                    }
                    _ => None,
                };
            if let Some(ref mut g) = delta_guard {
                g.disarm();
            }
            state = self.state.lock().unwrap();
            if let Some((delta_probe_id, _)) = delta_probe_arm {
                clear_call_probe_cancel(&mut state, &run.lease_id, run.generation, delta_probe_id);
            }

            let lease_still_matches = state
                .current_lease
                .as_ref()
                .is_some_and(|l| l.lease_id == run.lease_id && l.generation == run.generation);
            if !lease_still_matches {
                self.wait_cv.notify_all();
                return (
                    state,
                    Err(PlatformError::new(
                        "LEASE_EXPIRED",
                        "输入发送期间桌面租约已变更或撤销。",
                    )),
                );
            }

            let post_delta_probe_err = match &observed_delta_probe {
                Some(Err(err)) => Some(err.clone()),
                Some(Ok(Err(err)))
                    if matches!(err.code, "DEADLINE_EXCEEDED" | "DESKTOP_BUSY")
                        || delta_probe_arm
                            .as_ref()
                            .map(|(_, c)| c)
                            .is_some_and(ProbeCancel::is_cancelled)
                        || run
                            .probe_cancel
                            .as_ref()
                            .is_some_and(ProbeCancel::is_cancelled) =>
                {
                    Some(err.clone())
                }
                _ => None,
            };
            let observed_delta_pointer = match observed_delta_probe {
                Some(Ok(Ok(pt))) => Some(Some(pt)),
                Some(_) => Some(None),
                None => None,
            };

            match submit_outcome {
                Ok(SubmissionOutcome::Submitted) => {
                    dispatched_count += 1;
                    let lease = state.current_lease.as_mut().unwrap();
                    lease.input_target_token = Some(run.target_token.clone());
                    apply_action_to_lease_ledger(lease, &event.action, observed_delta_pointer);
                    if let Some(probe_err) = post_delta_probe_err
                        && idx + 1 < run.events.len()
                    {
                        let release_req = state
                            .current_lease
                            .as_ref()
                            .is_some_and(|l| l.release_waiters > 0);
                        let emg_invalidated = desktop.emergency().state() == EmergencyState::Locked
                            || state
                                .current_lease
                                .as_ref()
                                .is_some_and(|l| lease_emergency_invalidated(l, desktop));
                        let now_clock_us = desktop.clock().now_us();
                        let expired = state
                            .current_lease
                            .as_ref()
                            .is_some_and(|l| now_clock_us >= l.expires_at_us);
                        if release_req {
                            let remaining_rpc =
                                rpc_deadline_budget.saturating_sub(rpc_wall_start.elapsed());
                            let active_elapsed_us =
                                active_elapsed_now(&seg_wall_start, seg_clock_start_us);
                            return self.abort_segment_on_release(
                                state,
                                ctx,
                                desktop,
                                &run,
                                dispatched_count,
                                idx + 1,
                                0,
                                active_elapsed_us,
                                cumulative_shift_us,
                                remaining_rpc,
                            );
                        }
                        if emg_invalidated {
                            return self.finish_segment_emergency_stop_locked(
                                state,
                                ctx,
                                desktop,
                                &run,
                                dispatched_count,
                            );
                        }
                        if expired {
                            let active_elapsed_us =
                                active_elapsed_now(&seg_wall_start, seg_clock_start_us);
                            return self.expire_in_flight_segment_locked(
                                state,
                                ctx,
                                desktop,
                                &run,
                                dispatched_count,
                                idx + 1,
                                active_elapsed_us,
                                cumulative_shift_us,
                            );
                        }
                        if probe_err.code == "DEADLINE_EXCEEDED"
                            || rpc_wall_start.elapsed() >= rpc_deadline_budget
                        {
                            return self.finish_segment_deadline_exceeded_locked(
                                state,
                                ctx,
                                desktop,
                                &run,
                                dispatched_count,
                            );
                        }
                        if let Some(lease) = state.current_lease.as_mut() {
                            lease.in_flight = None;
                            lease.suspended_segment = None;
                        }
                        let res = finish_uncertain_segment_locked(
                            self,
                            &mut state,
                            desktop,
                            ctx,
                            run.receipt_key,
                            run.lease_id,
                            run.generation,
                            run.segment_id,
                            run.payload_hash,
                        );
                        self.wait_cv.notify_all();
                        return (state, res);
                    }
                }
                Ok(SubmissionOutcome::Rejected) if dispatched_count == 0 => {
                    let (
                        pause_req,
                        drift_pause_reason,
                        release_req,
                        should_finalize_pausing,
                        emg_invalidated,
                    ) = {
                        let lease = state.current_lease.as_mut().unwrap();
                        let pause_req = lease.segment_pause_requested(desktop);
                        let drift_pause_reason =
                            lease.in_flight.as_ref().and_then(|f| f.drift_pause_reason);
                        let release_req = lease.release_waiters > 0;
                        let emg_invalidated = lease_emergency_invalidated(lease, desktop);
                        lease.in_flight = None;
                        lease.suspended_segment = None;
                        let should_fin =
                            lease.state == LeaseState::Pausing && lease.pending_pause.is_none();
                        (
                            pause_req,
                            drift_pause_reason,
                            release_req,
                            should_fin,
                            emg_invalidated,
                        )
                    };
                    let rec_res =
                        record_rejected_segment_locked(&mut state, &run, ctx, run.generation);
                    if !release_req && emg_invalidated {
                        self.revoke_current_lease_locked(&mut state, desktop, "EMERGENCY_LOCKED");
                    } else if !release_req && (pause_req || should_finalize_pausing) {
                        state = self.finalize_idle_pause_or_drift(
                            state,
                            &run.lease_id,
                            run.generation,
                            ctx,
                            desktop,
                            drift_pause_reason,
                            ProbeDeadline::new(
                                Some(
                                    (rpc_wall_start + rpc_deadline_budget)
                                        .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                                ),
                                run.probe_cancel.clone(),
                            ),
                        );
                    }
                    self.wait_cv.notify_all();
                    return (state, rec_res);
                }
                Err(err) if dispatched_count == 0 && is_pre_dispatch_error(&err) => {
                    let (
                        pause_req,
                        drift_pause_reason,
                        release_req,
                        should_finalize_pausing,
                        has_held,
                        emg_invalidated,
                    ) = {
                        let lease = state.current_lease.as_mut().unwrap();
                        let pause_req = lease.segment_pause_requested(desktop);
                        let drift_pause_reason =
                            lease.in_flight.as_ref().and_then(|f| f.drift_pause_reason);
                        let release_req = lease.release_waiters > 0;
                        let emg_invalidated = lease_emergency_invalidated(lease, desktop);
                        lease.in_flight = None;
                        lease.suspended_segment = None;
                        let should_fin =
                            lease.state == LeaseState::Pausing && lease.pending_pause.is_none();
                        (
                            pause_req,
                            drift_pause_reason,
                            release_req,
                            should_fin,
                            !lease.held_inputs.is_empty(),
                            emg_invalidated,
                        )
                    };
                    clear_or_reject_pending_receipt(&mut state, &run, ctx);
                    if !release_req && emg_invalidated {
                        self.revoke_current_lease_locked(&mut state, desktop, "EMERGENCY_LOCKED");
                    } else if !release_req && (err.code == "TARGET_LOST" && has_held) {
                        state = self.handle_admission_target_loss(
                            state,
                            &run.lease_id,
                            run.generation,
                            ctx,
                            desktop,
                            "TARGET_LOST",
                            ProbeDeadline::new(
                                Some(
                                    (rpc_wall_start + rpc_deadline_budget)
                                        .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                                ),
                                run.probe_cancel.clone(),
                            ),
                        );
                    } else if !release_req && (pause_req || should_finalize_pausing) {
                        state = self.finalize_idle_pause_or_drift(
                            state,
                            &run.lease_id,
                            run.generation,
                            ctx,
                            desktop,
                            drift_pause_reason,
                            ProbeDeadline::new(
                                Some(
                                    (rpc_wall_start + rpc_deadline_budget)
                                        .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                                ),
                                run.probe_cancel.clone(),
                            ),
                        );
                    }
                    self.wait_cv.notify_all();
                    return (state, Err(err));
                }
                Ok(SubmissionOutcome::Rejected) => {
                    if let Some(lease) = state.current_lease.as_mut() {
                        lease.in_flight = None;
                        lease.suspended_segment = None;
                    }
                    let res = finish_uncertain_segment_locked(
                        self,
                        &mut state,
                        desktop,
                        ctx,
                        run.receipt_key,
                        run.lease_id,
                        run.generation,
                        run.segment_id,
                        run.payload_hash,
                    );
                    self.wait_cv.notify_all();
                    return (state, res);
                }
                Ok(SubmissionOutcome::Uncertain) => {
                    if let Some(lease) = state.current_lease.as_mut() {
                        record_potentially_held_press(&mut lease.held_inputs, &event.action);
                        lease.set_state(LeaseState::Uncertain);
                        lease.in_flight = None;
                        lease.suspended_segment = None;
                    }
                    let res = finish_uncertain_segment_locked(
                        self,
                        &mut state,
                        desktop,
                        ctx,
                        run.receipt_key,
                        run.lease_id,
                        run.generation,
                        run.segment_id,
                        run.payload_hash,
                    );
                    self.wait_cv.notify_all();
                    return (state, res);
                }
                Err(err) => {
                    if let Some(lease) = state.current_lease.as_mut() {
                        if !is_pre_dispatch_error(&err) {
                            record_potentially_held_press(&mut lease.held_inputs, &event.action);
                            lease.set_state(LeaseState::Uncertain);
                        }
                        lease.in_flight = None;
                        lease.suspended_segment = None;
                    }
                    let res = finish_uncertain_segment_locked(
                        self,
                        &mut state,
                        desktop,
                        ctx,
                        run.receipt_key,
                        run.lease_id,
                        run.generation,
                        run.segment_id,
                        run.payload_hash,
                    );
                    self.wait_cv.notify_all();
                    return (state, res);
                }
            }
        }

        let (pause_req, drift_pause_reason, release_req, should_finalize_pausing, emg_invalidated) = {
            let lease = state.current_lease.as_mut().unwrap();
            let requested = lease.in_flight.as_ref().is_some_and(|f| f.pause_requested);
            let ordinary_pause = !requested && lease.ordinary_input_pending(desktop);
            let pause_req = requested || ordinary_pause;
            let drift_pause_reason = lease.in_flight.as_ref().and_then(|f| f.drift_pause_reason);
            let release_req = lease.release_waiters > 0;
            let emg_invalidated = desktop.emergency().state() == EmergencyState::Locked
                || lease_emergency_invalidated(lease, desktop);
            // A continuation must identify the original segment even if user
            // input arrived during its last event. An end cursor settles it
            // on the next resume without dispatching that event again.
            if !run.fresh_submit
                && ordinary_pause
                && !release_req
                && !lease.release_pending
                && !emg_invalidated
                && desktop.clock().now_us() < lease.expires_at_us
            {
                return self.handle_segment_pause_req_locked(
                    state,
                    ctx,
                    desktop,
                    &run,
                    dispatched_count,
                    run.events.len(),
                    0,
                    active_elapsed_now(&seg_wall_start, seg_clock_start_us),
                    cumulative_shift_us,
                    None,
                    ProbeDeadline::new(
                        Some(
                            (rpc_wall_start + rpc_deadline_budget)
                                .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                        ),
                        run.probe_cancel.clone(),
                    ),
                );
            }
            lease.in_flight = None;
            lease.suspended_segment = None;
            let should_fin = lease.state == LeaseState::Pausing && lease.pending_pause.is_none();
            (
                pause_req,
                drift_pause_reason,
                release_req,
                should_fin,
                emg_invalidated,
            )
        };

        let result = SegmentResult {
            segment_id: run.segment_id,
            state: SegmentState::Sent,
            cleanup: CleanupOutcome::NotRequired,
            agent_epoch: ctx.agent_epoch.clone(),
            pause_id: None,
        };
        if let Err(err) = result.validate() {
            self.wait_cv.notify_all();
            return (state, Err(err));
        }
        if let Err(err) = state.record_segment_receipt(
            run.receipt_key,
            SegmentReceipt {
                lease_id: run.lease_id.clone(),
                generation: run.generation,
                payload_hash: run.payload_hash,
                result: result.clone(),
            },
        ) {
            self.wait_cv.notify_all();
            return (state, Err(err));
        }

        if !release_req && emg_invalidated {
            self.revoke_current_lease_locked(&mut state, desktop, "EMERGENCY_LOCKED");
        } else if !release_req && (pause_req || should_finalize_pausing) {
            state = self.finalize_idle_pause_or_drift(
                state,
                &run.lease_id,
                run.generation,
                ctx,
                desktop,
                drift_pause_reason,
                ProbeDeadline::new(
                    Some(
                        (rpc_wall_start + rpc_deadline_budget)
                            .min(Instant::now() + MONITOR_PROBE_TIMEOUT),
                    ),
                    run.probe_cancel.clone(),
                ),
            );
        } else if !release_req {
            self.refresh_lease_expiry_locked(&mut state, desktop);
        }

        self.wait_cv.notify_all();
        (state, Ok(result))
    }

    #[allow(clippy::too_many_arguments)]
    fn expire_in_flight_segment_locked<'a>(
        &'a self,
        mut state: MutexGuard<'a, CoordinatorState>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        run: &SegmentRun,
        dispatched_count: usize,
        next_event_index: usize,
        active_elapsed_us: u64,
        cumulative_shift_us: u64,
    ) -> (
        MutexGuard<'a, CoordinatorState>,
        Result<SegmentResult, PlatformError>,
    ) {
        if dispatched_count == 0 {
            if let Some(lease) = state
                .current_lease
                .as_mut()
                .filter(|l| l.lease_id == run.lease_id && l.generation == run.generation)
            {
                lease.in_flight = None;
                lease.release_pending = false;
                lease.suspended_segment = None;
            }
            clear_or_reject_pending_receipt(&mut state, run, ctx);
            if state
                .current_lease
                .as_ref()
                .is_some_and(|l| l.lease_id == run.lease_id && l.generation == run.generation)
            {
                self.revoke_current_lease_locked(&mut state, desktop, "LEASE_EXPIRED");
            }
            self.wait_cv.notify_all();
            return (
                state,
                Err(PlatformError::new(
                    "LEASE_EXPIRED",
                    "输入段执行期间桌面租约已过期。",
                )),
            );
        }

        if let Some(lease) = state
            .current_lease
            .as_mut()
            .filter(|l| l.lease_id == run.lease_id && l.generation == run.generation)
        {
            lease.in_flight = None;
            lease.release_pending = false;
            lease.suspended_segment = Some(SuspendedSegment {
                receipt_key: run.receipt_key.clone(),
                segment_id: run.segment_id.clone(),
                payload_hash: run.payload_hash.clone(),
                target_token: run.target_token.clone(),
                events: run.events.clone(),
                next_event_index,
                remaining_delay_us: 0,
                active_elapsed_us,
                original_duration_us: run.original_duration_us,
                cumulative_shift_us,
                dispatched_count,
                pause_cleanup: CleanupOutcome::NotRequired,
            });
            self.revoke_current_lease_locked(&mut state, desktop, "LEASE_EXPIRED");
        }
        self.wait_cv.notify_all();
        if let Some(res) = state
            .segment_receipts
            .get(&run.receipt_key)
            .filter(|receipt| {
                receipt.lease_id == run.lease_id
                    && receipt.generation == run.generation
                    && receipt.payload_hash == run.payload_hash
                    && receipt.result.state != SegmentState::Running
            })
            .map(|receipt| receipt.result.clone())
        {
            return (state, Ok(res));
        }
        (
            state,
            Err(PlatformError::new(
                "LEASE_EXPIRED",
                "输入段执行期间桌面租约已过期。",
            )),
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn suspend_segment_on_pause<'a>(
        &'a self,
        mut state: MutexGuard<'a, CoordinatorState>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        run: &SegmentRun,
        dispatched_count: usize,
        next_event_index: usize,
        remaining_delay_us: u64,
        active_elapsed_us: u64,
        cumulative_shift_us: u64,
        pause_reason: Option<&str>,
        refresh_ttl: bool,
        already_drifted: bool,
        probe_deadline: ProbeDeadline,
    ) -> (
        MutexGuard<'a, CoordinatorState>,
        Result<SegmentResult, PlatformError>,
    ) {
        let cursor = SegmentCursor {
            segment_id: run.segment_id.clone(),
            payload_hash: run.payload_hash.clone(),
            event_count: run.events.len() as u64,
            next_event_index: next_event_index as u64,
            active_elapsed_us,
            remaining_delay_us,
        };
        let suspended = SuspendedSegment {
            receipt_key: run.receipt_key.clone(),
            segment_id: run.segment_id.clone(),
            payload_hash: run.payload_hash.clone(),
            target_token: run.target_token.clone(),
            events: run.events.clone(),
            next_event_index,
            remaining_delay_us,
            active_elapsed_us,
            original_duration_us: run.original_duration_us,
            cumulative_shift_us,
            dispatched_count,
            pause_cleanup: CleanupOutcome::NotRequired,
        };
        if let Some(lease) = state.current_lease.as_mut() {
            lease.in_flight = None;
        }
        let (next_state, finalize_res) = self.finalize_pause(
            state,
            &run.lease_id,
            run.generation,
            ctx,
            desktop,
            Some(cursor),
            Some(suspended),
            Some((&run.admission_targets, already_drifted)),
            pause_reason,
            refresh_ttl,
            probe_deadline,
        );
        state = next_state;
        let res = match finalize_res {
            Ok((_snap, Some(seg_result))) => {
                self.wait_cv.notify_all();
                Ok(seg_result)
            }
            Ok((snap, None)) => {
                self.wait_cv.notify_all();
                segment_result_from_pause_snapshot(&run.segment_id, &ctx.agent_epoch, &snap)
            }
            Err(err) => {
                let matches_current = state
                    .current_lease
                    .as_ref()
                    .is_some_and(|l| l.lease_id == run.lease_id && l.generation == run.generation);
                if !matches_current {
                    if dispatched_count == 0 {
                        clear_or_reject_pending_receipt(&mut state, run, ctx);
                        self.wait_cv.notify_all();
                        Err(err)
                    } else {
                        let cleanup = state
                            .historical_leases
                            .get(&run.lease_id)
                            .map(|h| h.snapshot.cleanup)
                            .unwrap_or(CleanupOutcome::Failed);
                        let uncertain_result = SegmentResult {
                            segment_id: run.segment_id.clone(),
                            state: SegmentState::Uncertain,
                            cleanup,
                            agent_epoch: ctx.agent_epoch.clone(),
                            pause_id: None,
                        };
                        let rec_res = uncertain_result.validate().and_then(|()| {
                            state.record_segment_receipt(
                                run.receipt_key.clone(),
                                SegmentReceipt {
                                    lease_id: run.lease_id.clone(),
                                    generation: run.generation,
                                    payload_hash: run.payload_hash.clone(),
                                    result: uncertain_result.clone(),
                                },
                            )
                        });
                        self.wait_cv.notify_all();
                        rec_res.map(|()| uncertain_result)
                    }
                } else {
                    let emg_invalidated = desktop.emergency().state() == EmergencyState::Locked
                        || state
                            .current_lease
                            .as_ref()
                            .is_some_and(|l| lease_emergency_invalidated(l, desktop));
                    let lease_expired = state
                        .current_lease
                        .as_ref()
                        .is_some_and(|l| desktop.clock().now_us() >= l.expires_at_us);
                    if dispatched_count == 0 && (emg_invalidated || lease_expired) {
                        if let Some(lease) = state.current_lease.as_mut() {
                            lease.suspended_segment = None;
                        }
                        clear_or_reject_pending_receipt(&mut state, run, ctx);
                        let revoke_reason = if emg_invalidated {
                            "EMERGENCY_LOCKED"
                        } else {
                            "LEASE_EXPIRED"
                        };
                        self.revoke_current_lease_locked(&mut state, desktop, revoke_reason);
                        self.wait_cv.notify_all();
                        if emg_invalidated {
                            Err(PlatformError::new(
                                "RESOURCE_DENIED",
                                "桌面进入急停锁定状态，终止输入段。",
                            ))
                        } else {
                            Err(err)
                        }
                    } else {
                        let has_held = state
                            .current_lease
                            .as_ref()
                            .is_some_and(|l| !l.held_inputs.is_empty());
                        if dispatched_count == 0 && !has_held {
                            if let Some(lease) = state.current_lease.as_mut()
                                && lease.state == LeaseState::Pausing
                                && lease.pending_pause.is_none()
                            {
                                lease.set_state(LeaseState::Active);
                                lease.reason = None;
                            }
                            clear_or_reject_pending_receipt(&mut state, run, ctx);
                            self.wait_cv.notify_all();
                            Err(err)
                        } else {
                            let res = finish_uncertain_segment_locked(
                                self,
                                &mut state,
                                desktop,
                                ctx,
                                run.receipt_key.clone(),
                                run.lease_id.clone(),
                                run.generation,
                                run.segment_id.clone(),
                                run.payload_hash.clone(),
                            );
                            self.wait_cv.notify_all();
                            res
                        }
                    }
                }
            }
        };
        (state, res)
    }

    #[allow(clippy::too_many_arguments)]
    fn abort_segment_on_release<'a>(
        &'a self,
        mut state: MutexGuard<'a, CoordinatorState>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        run: &SegmentRun,
        dispatched_count: usize,
        next_event_index: usize,
        remaining_delay_us: u64,
        active_elapsed_us: u64,
        cumulative_shift_us: u64,
        wait_budget: Duration,
    ) -> (
        MutexGuard<'a, CoordinatorState>,
        Result<SegmentResult, PlatformError>,
    ) {
        if dispatched_count == 0 {
            if let Some(lease) = state
                .current_lease
                .as_mut()
                .filter(|l| l.lease_id == run.lease_id && l.generation == run.generation)
            {
                lease.in_flight = None;
                lease.release_pending = false;
                lease.suspended_segment = None;
            }
            clear_or_reject_pending_receipt(&mut state, run, ctx);
            self.wait_cv.notify_all();
            return (
                state,
                Err(PlatformError::new(
                    "LEASE_EXPIRED",
                    "输入段执行期间桌面租约被请求释放或关闭。",
                )),
            );
        }

        if let Some(lease) = state
            .current_lease
            .as_mut()
            .filter(|l| l.lease_id == run.lease_id && l.generation == run.generation)
        {
            lease.in_flight = None;
            lease.release_pending = true;
            lease.suspended_segment = Some(SuspendedSegment {
                receipt_key: run.receipt_key.clone(),
                segment_id: run.segment_id.clone(),
                payload_hash: run.payload_hash.clone(),
                target_token: run.target_token.clone(),
                events: run.events.clone(),
                next_event_index,
                remaining_delay_us,
                active_elapsed_us,
                original_duration_us: run.original_duration_us,
                cumulative_shift_us,
                dispatched_count,
                pause_cleanup: CleanupOutcome::NotRequired,
            });
        }
        self.wait_cv.notify_all();

        let wait_start = Instant::now();
        let max_wait = wait_budget.min(Duration::from_millis(500));
        while state.current_lease.as_ref().is_some_and(|l| {
            l.lease_id == run.lease_id && l.generation == run.generation && l.release_pending
        }) && wait_start.elapsed() < max_wait
        {
            let slice = max_wait
                .saturating_sub(wait_start.elapsed())
                .min(Duration::from_millis(5));
            let (guard, _) = self.wait_cv.wait_timeout(state, slice).unwrap();
            state = guard;
        }

        if let Some(res) = state
            .segment_receipts
            .get(&run.receipt_key)
            .filter(|receipt| {
                receipt.lease_id == run.lease_id
                    && receipt.generation == run.generation
                    && receipt.payload_hash == run.payload_hash
                    && receipt.result.state != SegmentState::Running
            })
            .map(|receipt| receipt.result.clone())
        {
            return (state, Ok(res));
        }

        if state
            .current_lease
            .as_ref()
            .is_some_and(|l| l.lease_id == run.lease_id && l.generation == run.generation)
        {
            if let Some(lease) = state.current_lease.as_mut() {
                lease.release_pending = false;
            }
            let res = finish_uncertain_segment_locked(
                self,
                &mut state,
                desktop,
                ctx,
                run.receipt_key.clone(),
                run.lease_id.clone(),
                run.generation,
                run.segment_id.clone(),
                run.payload_hash.clone(),
            );
            self.wait_cv.notify_all();
            return (state, res);
        }

        let uncertain_result = SegmentResult {
            segment_id: run.segment_id.clone(),
            state: SegmentState::Uncertain,
            cleanup: CleanupOutcome::Failed,
            agent_epoch: ctx.agent_epoch.clone(),
            pause_id: None,
        };
        let res = match uncertain_result.validate().and_then(|()| {
            state.record_segment_receipt(
                run.receipt_key.clone(),
                SegmentReceipt {
                    lease_id: run.lease_id.clone(),
                    generation: run.generation,
                    payload_hash: run.payload_hash.clone(),
                    result: uncertain_result.clone(),
                },
            )
        }) {
            Ok(()) => Ok(uncertain_result),
            Err(err) => Err(err),
        };
        self.wait_cv.notify_all();
        (state, res)
    }

    pub(crate) fn handle_segment_status(
        &self,
        params: &Map<String, Value>,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
    ) -> Result<SegmentResult, PlatformError> {
        let segment_id = require_non_empty_string(params, "segmentId")?;
        let payload_hash = require_sha256_hex(params, "payloadHash")?;
        // Legacy readers know only the workspace key. Recovery also pins the
        // original grant so a previous owner's receipt cannot settle this run.
        let binding = match params.len() {
            2 => None,
            4 => Some((
                require_non_empty_string(params, "leaseId")?,
                require_u64_in_range(params, "generation", 0, MAX_SAFE_INT)?,
            )),
            _ => {
                return Err(PlatformError::invalid_argument(
                    "segment.status 需要段标识和摘要，原租约标识和代次须成对提供。",
                ));
            }
        };

        let mut state = self.state.lock().unwrap();
        self.enforce_emergency_lock_locked(&mut state, desktop);
        self.refresh_lease_expiry_locked(&mut state, desktop);
        let receipt_key = (ctx.workspace_id.clone(), segment_id);
        let Some(receipt) = state.segment_receipts.get(&receipt_key) else {
            return Err(PlatformError::invalid_argument(
                "未找到对应输入段的提交收据。",
            ));
        };
        if receipt.payload_hash != payload_hash
            || binding.is_some_and(|(lease_id, generation)| {
                receipt.lease_id != lease_id || receipt.generation != generation
            })
        {
            return Err(PlatformError::new(
                "REQUEST_CONFLICT",
                "segment.status 的租约身份或参数摘要与已有收据冲突。",
            ));
        }
        Ok(receipt.result.clone())
    }

    #[cfg(test)]
    pub(crate) fn paused_segment_diagnostic(
        &self,
        ctx: &SessionContext,
        lease_id: &str,
        generation: u64,
        result: &SegmentResult,
    ) -> Option<String> {
        let pause_id = result.pause_id.as_deref()?;
        let state = self.state.lock().ok()?;
        let lease = state.current_lease.as_ref().filter(|lease| {
            lease.lease_id == lease_id
                && lease.generation == generation
                && lease.owner_workspace == ctx.workspace_id
                && lease.owner_session == ctx.session_id
                && lease.state == LeaseState::Paused
        })?;
        let receipt = state
            .segment_receipts
            .get(&(ctx.workspace_id.clone(), result.segment_id.clone()))?;
        let pause = lease.pause_snapshot.as_ref()?;
        let cursor = pause.cursor.as_ref()?;
        if receipt.lease_id != lease_id
            || receipt.generation != generation
            || &receipt.result != result
            || pause.pause_id != pause_id
            || cursor.segment_id != result.segment_id
        {
            return None;
        }
        let reason = match lease.reason.as_deref() {
            Some(code @ ("INPUT_TIMING_OVERRUN" | "TARGET_LOST" | "TOPOLOGY_CHANGED")) => code,
            Some(_) => "other",
            None => "none",
        };
        Some(format!(
            "reason={reason}, cursor={}/{}, active_elapsed_us={}",
            cursor.next_event_index, cursor.event_count, cursor.active_elapsed_us
        ))
    }
}

struct ResumingGuard<'a> {
    coordinator: &'a LeaseCoordinator,
    desktop: &'a dyn DesktopSession,
    lease_id: String,
    generation: u64,
    restored_held: Vec<HeldInput>,
    in_flight_press: Option<HeldInput>,
    confirmation_grant: Option<String>,
    active: bool,
}

impl<'a> ResumingGuard<'a> {
    fn inactive(
        coordinator: &'a LeaseCoordinator,
        desktop: &'a dyn DesktopSession,
        lease_id: String,
        generation: u64,
    ) -> Self {
        Self {
            coordinator,
            desktop,
            lease_id,
            generation,
            restored_held: Vec::new(),
            in_flight_press: None,
            confirmation_grant: None,
            active: false,
        }
    }

    fn arm(&mut self, confirmation_grant: Option<String>) {
        self.confirmation_grant = confirmation_grant;
        self.active = true;
    }

    fn consume_confirmation(&mut self, state: &mut CoordinatorState) {
        if let Some(grant) = self.confirmation_grant.take() {
            state.record_consumed_confirmation(grant);
        }
    }

    fn disarm(&mut self) -> (Vec<HeldInput>, Option<HeldInput>) {
        self.active = false;
        (
            std::mem::take(&mut self.restored_held),
            self.in_flight_press.take(),
        )
    }
}

impl Drop for ResumingGuard<'_> {
    fn drop(&mut self) {
        if !self.active {
            return;
        }
        let mut state = self
            .coordinator
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if self.in_flight_press.is_some() {
            self.consume_confirmation(&mut state);
        }
        if let Some(in_flight) = self.in_flight_press.take()
            && !self.restored_held.contains(&in_flight)
        {
            self.restored_held.push(in_flight);
        }
        let _ = defer_resume_cleanup_locked(
            self.coordinator,
            self.desktop,
            &mut state,
            &self.lease_id,
            self.generation,
            "EFFECT_UNCERTAIN",
            &mut self.restored_held,
        );
        if let Some(lease) = state.current_lease.as_mut()
            && lease.lease_id == self.lease_id
            && lease.generation == self.generation
        {
            lease.resuming = false;
        }
        self.coordinator.wait_cv.notify_all();
    }
}

struct BindingGrantGuard<'a> {
    coordinator: &'a LeaseCoordinator,
    grant: String,
    active: bool,
}

impl<'a> BindingGrantGuard<'a> {
    fn inactive(coordinator: &'a LeaseCoordinator, grant: String) -> Self {
        Self {
            coordinator,
            grant,
            active: false,
        }
    }

    fn arm(&mut self) {
        self.active = true;
    }

    fn disarm(&mut self) {
        self.active = false;
    }
}

impl Drop for BindingGrantGuard<'_> {
    fn drop(&mut self) {
        if !self.active {
            return;
        }
        let mut state = match self.coordinator.state.lock() {
            Ok(guard) => guard,
            Err(poisoned) => poisoned.into_inner(),
        };
        state.binding_grants.remove(&self.grant);
    }
}

struct AcquiringLeaseGuard<'a> {
    coordinator: &'a LeaseCoordinator,
    active: bool,
}

impl<'a> AcquiringLeaseGuard<'a> {
    fn inactive(coordinator: &'a LeaseCoordinator) -> Self {
        Self {
            coordinator,
            active: false,
        }
    }

    fn arm(&mut self) {
        self.active = true;
    }

    fn disarm(&mut self) {
        self.active = false;
    }
}

impl Drop for AcquiringLeaseGuard<'_> {
    fn drop(&mut self) {
        if !self.active {
            return;
        }
        let mut state = match self.coordinator.state.lock() {
            Ok(guard) => guard,
            Err(poisoned) => poisoned.into_inner(),
        };
        state.acquiring_lease = None;
        self.coordinator.wait_cv.notify_all();
    }
}

struct CallProbeGuard<'a> {
    coordinator: &'a LeaseCoordinator,
    lease_id: String,
    generation: u64,
    probe_id: u64,
    call_cancel: ProbeCancel,
    active: bool,
}

impl<'a> CallProbeGuard<'a> {
    fn active(
        coordinator: &'a LeaseCoordinator,
        lease_id: &str,
        generation: u64,
        probe_id: u64,
        call_cancel: ProbeCancel,
    ) -> Self {
        Self {
            coordinator,
            lease_id: lease_id.to_owned(),
            generation,
            probe_id,
            call_cancel,
            active: true,
        }
    }

    fn disarm(&mut self) {
        self.active = false;
    }
}

impl Drop for CallProbeGuard<'_> {
    fn drop(&mut self) {
        if !self.active {
            return;
        }
        self.call_cancel.cancel();
        let mut state = match self.coordinator.state.lock() {
            Ok(guard) => guard,
            Err(poisoned) => poisoned.into_inner(),
        };
        clear_call_probe_cancel(&mut state, &self.lease_id, self.generation, self.probe_id);
        self.coordinator.wait_cv.notify_all();
    }
}

struct PauseProbingGuard<'a> {
    coordinator: &'a LeaseCoordinator,
    lease_id: String,
    generation: u64,
    probe_id: u64,
    call_cancel: ProbeCancel,
    active: bool,
}

impl<'a> PauseProbingGuard<'a> {
    fn active(
        coordinator: &'a LeaseCoordinator,
        lease_id: &str,
        generation: u64,
        probe_id: u64,
        call_cancel: ProbeCancel,
    ) -> Self {
        Self {
            coordinator,
            lease_id: lease_id.to_owned(),
            generation,
            probe_id,
            call_cancel,
            active: true,
        }
    }

    fn disarm(&mut self) {
        self.active = false;
    }
}

impl Drop for PauseProbingGuard<'_> {
    fn drop(&mut self) {
        if !self.active {
            return;
        }
        self.call_cancel.cancel();
        let mut state = match self.coordinator.state.lock() {
            Ok(guard) => guard,
            Err(poisoned) => poisoned.into_inner(),
        };
        clear_call_probe_cancel(&mut state, &self.lease_id, self.generation, self.probe_id);
        if let Some(lease) = state
            .current_lease
            .as_mut()
            .filter(|l| l.lease_id == self.lease_id && l.generation == self.generation)
        {
            lease.pause_probing = false;
        }
        self.coordinator.wait_cv.notify_all();
    }
}

struct ResumeCheckContext<'a> {
    workspace_id: &'a str,
    lease_id: &'a str,
    generation: u64,
    targets: &'a [String],
    pause_snapshot: &'a PauseSnapshot,
    reg: Option<&'a RegisteredConfirmation>,
    rpc_wall_start: &'a Instant,
    rpc_deadline_budget: Duration,
    probe_cancel: Option<ProbeCancel>,
}

enum ResumeRestorationOutcome {
    Completed {
        resumed_pointer: Option<PausePoint>,
    },
    FailedClean(PlatformError),
    CleanupPending {
        error: PlatformError,
        restore_paused: bool,
    },
    Uncertain {
        cleanup: CleanupOutcome,
    },
}

/// The document already balances its own presses. They must not consume
/// a hold from an earlier node, or exceed the shared limit midway through.
fn check_trajectory_holds(
    held: &[HeldInput],
    events: &[AtomicInputEvent],
) -> Result<(), PlatformError> {
    let prior: BTreeSet<_> = held.iter().map(HeldInput::sort_key).collect();
    let mut count = held.len();
    for event in events {
        let pressed = match &event.action {
            NativeInputAction::KeyDown(key) => ("key", key.as_str()),
            NativeInputAction::PointerButtonDown(button) => ("button", button.as_str()),
            NativeInputAction::KeyUp(_) | NativeInputAction::PointerButtonUp(_) => {
                count -= 1;
                continue;
            }
            _ => continue,
        };
        if prior.contains(&pressed) {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "轨迹与当前已按住的输入冲突。",
            ));
        }
        count += 1;
        if count > MAX_HELD_INPUTS {
            return Err(PlatformError::new(
                "LIMIT_EXCEEDED",
                "轨迹同时按住的输入数量超过上限。",
            ));
        }
    }
    Ok(())
}

struct SegmentRun {
    lease_id: String,
    generation: u64,
    receipt_key: (String, String),
    segment_id: String,
    payload_hash: String,
    target_token: String,
    admission_targets: Vec<TargetState>,
    expected_target_version: String,
    expected_topology_version: String,
    events: Vec<AtomicInputEvent>,
    start_index: usize,
    first_delay_override: Option<u64>,
    prior_active_elapsed_us: u64,
    // Immediate actions have no timeline. A recording ending at 0 still has one.
    original_duration_us: Option<u64>,
    prior_cumulative_shift_us: u64,
    dispatched_count: usize,
    fresh_submit: bool,
    probe_cancel: Option<ProbeCancel>,
}

#[cfg(windows)]
struct HighResTimerGuard {
    active: bool,
}

#[cfg(windows)]
impl HighResTimerGuard {
    fn new() -> Self {
        use std::ffi::c_void;
        use std::sync::Once;

        const PROCESS_POWER_THROTTLING: u32 = 4;
        const PROCESS_POWER_THROTTLING_CURRENT_VERSION: u32 = 1;
        const PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION: u32 = 0x4;

        #[repr(C)]
        struct ProcessPowerThrottlingState {
            version: u32,
            control_mask: u32,
            state_mask: u32,
        }

        #[link(name = "kernel32")]
        unsafe extern "system" {
            fn GetCurrentProcess() -> *mut c_void;
            fn SetProcessInformation(
                process: *mut c_void,
                class: u32,
                info: *const c_void,
                size: u32,
            ) -> i32;
        }
        #[link(name = "winmm")]
        unsafe extern "system" {
            fn timeBeginPeriod(uPeriod: u32) -> u32;
        }

        static TIMER_THROTTLING_INIT: Once = Once::new();
        TIMER_THROTTLING_INIT.call_once(|| {
            let state = ProcessPowerThrottlingState {
                version: PROCESS_POWER_THROTTLING_CURRENT_VERSION,
                control_mask: PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION,
                state_mask: 0,
            };
            unsafe {
                let _ = SetProcessInformation(
                    GetCurrentProcess(),
                    PROCESS_POWER_THROTTLING,
                    (&raw const state).cast(),
                    size_of::<ProcessPowerThrottlingState>() as u32,
                );
            }
        });

        let active = unsafe { timeBeginPeriod(1) } == 0;
        Self { active }
    }

    fn disabled() -> Self {
        Self { active: false }
    }
}

#[cfg(windows)]
impl Drop for HighResTimerGuard {
    fn drop(&mut self) {
        if self.active {
            #[link(name = "winmm")]
            unsafe extern "system" {
                fn timeEndPeriod(uPeriod: u32) -> u32;
            }
            unsafe {
                let _ = timeEndPeriod(1);
            }
        }
    }
}

fn next_condvar_wait_slice(
    remaining_delay_us: u64,
    ttl_rem_us: u64,
    remaining_rpc: Duration,
    condvar_cushion_us: u64,
) -> Option<Duration> {
    let delay_budget_us = remaining_delay_us.checked_sub(condvar_cushion_us)?;
    let ttl_budget_us = ttl_rem_us.checked_sub(CONTROL_DEADLINE_CUSHION_US)?;
    let rpc_budget_us = u64::try_from(
        remaining_rpc
            .checked_sub(Duration::from_micros(CONTROL_DEADLINE_CUSHION_US))?
            .as_micros(),
    )
    .unwrap_or(u64::MAX);
    let slice_us = delay_budget_us
        .min(ttl_budget_us)
        .min(rpc_budget_us)
        .min(CONDVAR_SLICE_MAX_US);
    (slice_us >= MIN_CONDVAR_SLICE_US).then(|| Duration::from_micros(slice_us))
}

fn update_condvar_cushion_us(
    current_cushion_us: u64,
    requested_slice: Duration,
    actual_elapsed: Duration,
) -> u64 {
    let requested_us = u64::try_from(requested_slice.as_micros()).unwrap_or(u64::MAX);
    let actual_us = u64::try_from(actual_elapsed.as_micros()).unwrap_or(u64::MAX);
    let overshoot_us = actual_us.saturating_sub(requested_us);
    if overshoot_us > 0 {
        let target = overshoot_us
            .saturating_add(CONDVAR_OVERSHOOT_MARGIN_US)
            .min(MAX_CONDVAR_CUSHION_US);
        if target > current_cushion_us {
            return target;
        }
    }
    if overshoot_us <= CLEAN_WAIT_OVERSHOOT_US && current_cushion_us > BASE_CONDVAR_CUSHION_US {
        return current_cushion_us
            .saturating_sub(CONDVAR_CUSHION_DECAY_US)
            .max(BASE_CONDVAR_CUSHION_US);
    }
    current_cushion_us
}

#[cfg(target_os = "macos")]
mod macos_qos {
    use std::ffi::c_void;

    pub(super) const QOS_CLASS_USER_INTERACTIVE: u32 = 0x21;
    #[cfg(test)]
    pub(super) const QOS_CLASS_DEFAULT: u32 = 0x15;

    unsafe extern "C" {
        fn pthread_self() -> *mut c_void;
        fn pthread_get_qos_class_np(
            thread: *mut c_void,
            qos_class: *mut u32,
            relative_priority: *mut i32,
        ) -> i32;
        fn pthread_set_qos_class_self_np(qos_class: u32, relative_priority: i32) -> i32;
    }

    pub(super) fn current_thread_qos() -> Option<(u32, i32)> {
        let mut qos_class: u32 = 0;
        let mut rel_prio: i32 = 0;
        let ok = unsafe {
            pthread_get_qos_class_np(pthread_self(), &raw mut qos_class, &raw mut rel_prio)
        } == 0;
        ok.then_some((qos_class, rel_prio))
    }

    pub(super) fn set_current_thread_qos(qos_class: u32, rel_prio: i32) -> bool {
        unsafe { pthread_set_qos_class_self_np(qos_class, rel_prio) == 0 }
    }
}

#[cfg(target_os = "macos")]
struct HighResTimerGuard {
    restore: Option<(u32, i32)>,
}

#[cfg(target_os = "macos")]
impl HighResTimerGuard {
    fn new() -> Self {
        let prev = macos_qos::current_thread_qos();
        if matches!(prev, Some((macos_qos::QOS_CLASS_USER_INTERACTIVE, 0))) {
            return Self { restore: None };
        }
        let ok = macos_qos::set_current_thread_qos(macos_qos::QOS_CLASS_USER_INTERACTIVE, 0);
        let restore = match prev {
            Some((prev_class, prev_prio)) if ok && prev_class != 0 => Some((prev_class, prev_prio)),
            _ => None,
        };
        Self { restore }
    }

    fn disabled() -> Self {
        Self { restore: None }
    }
}

#[cfg(target_os = "macos")]
impl Drop for HighResTimerGuard {
    fn drop(&mut self) {
        if let Some((qos_class, rel_prio)) = self.restore {
            let _ = macos_qos::set_current_thread_qos(qos_class, rel_prio);
        }
    }
}

#[cfg(not(any(windows, target_os = "macos")))]
struct HighResTimerGuard;

#[cfg(not(any(windows, target_os = "macos")))]
impl HighResTimerGuard {
    fn new() -> Self {
        Self
    }

    fn disabled() -> Self {
        Self
    }
}

fn record_potentially_held_press(held_inputs: &mut Vec<HeldInput>, action: &NativeInputAction) {
    match action {
        NativeInputAction::KeyDown(key) => {
            let item = HeldInput::Key { key: key.clone() };
            if !held_inputs.contains(&item) {
                held_inputs.push(item);
            }
        }
        NativeInputAction::PointerButtonDown(button) => {
            let item = HeldInput::Button { button: *button };
            if !held_inputs.contains(&item) {
                held_inputs.push(item);
            }
        }
        _ => {}
    }
}

fn check_resume_boundary_locked(
    coordinator: &LeaseCoordinator,
    state: &mut CoordinatorState,
    desktop: &dyn DesktopSession,
    check_ctx: &ResumeCheckContext<'_>,
    restored_held: &mut Vec<HeldInput>,
) -> Option<ResumeRestorationOutcome> {
    let lease_id = check_ctx.lease_id;
    let generation = check_ctx.generation;
    let Some((
        l_state,
        expires_at_us,
        pause_expires_at_us,
        release_pending,
        release_waiters,
        emg_invalidated,
    )) = state
        .current_lease
        .as_ref()
        .filter(|l| l.lease_id == lease_id && l.generation == generation)
        .map(|l| {
            (
                l.state,
                l.expires_at_us,
                l.pause_expires_at_us,
                l.release_pending,
                l.release_waiters,
                desktop.emergency().state() == EmergencyState::Locked
                    || lease_emergency_invalidated(l, desktop),
            )
        })
    else {
        let cleanup = defer_resume_cleanup_locked(
            coordinator,
            desktop,
            state,
            lease_id,
            generation,
            "EFFECT_UNCERTAIN",
            restored_held,
        );
        let error = PlatformError::new("LEASE_EXPIRED", "恢复期间桌面租约已失效或撤销。");
        return Some(if cleanup == CleanupOutcome::NotRequired {
            ResumeRestorationOutcome::FailedClean(error)
        } else {
            ResumeRestorationOutcome::CleanupPending {
                error,
                restore_paused: false,
            }
        });
    };

    if l_state != LeaseState::Paused {
        let cleanup = defer_resume_cleanup_locked(
            coordinator,
            desktop,
            state,
            lease_id,
            generation,
            "EFFECT_UNCERTAIN",
            restored_held,
        );
        let error = PlatformError::new("LEASE_EXPIRED", "恢复期间桌面租约状态已变更。");
        return Some(if cleanup == CleanupOutcome::NotRequired {
            ResumeRestorationOutcome::FailedClean(error)
        } else {
            ResumeRestorationOutcome::Uncertain { cleanup }
        });
    }

    if emg_invalidated {
        if let Some(lease) = state
            .current_lease
            .as_mut()
            .filter(|lease| lease.lease_id == lease_id && lease.generation == generation)
        {
            append_held_inputs(&mut lease.held_inputs, restored_held);
        }
        let (_, cleanup) =
            coordinator.revoke_current_lease_locked(state, desktop, "EMERGENCY_LOCKED");
        let error = PlatformError::new("RESOURCE_DENIED", "桌面处于急停锁定状态，终止恢复。");
        return Some(if cleanup == CleanupOutcome::Pending {
            ResumeRestorationOutcome::CleanupPending {
                error,
                restore_paused: false,
            }
        } else {
            ResumeRestorationOutcome::FailedClean(error)
        });
    }

    if release_pending || release_waiters > 0 {
        if let Some(lease) = state
            .current_lease
            .as_mut()
            .filter(|lease| lease.lease_id == lease_id && lease.generation == generation)
        {
            append_held_inputs(&mut lease.held_inputs, restored_held);
        }
        return Some(ResumeRestorationOutcome::FailedClean(PlatformError::new(
            "LEASE_EXPIRED",
            "恢复期间桌面租约被请求释放或关闭。",
        )));
    }

    let now_us = desktop.clock().now_us();
    if now_us >= expires_at_us || pause_expires_at_us.is_some_and(|limit| now_us >= limit) {
        if let Some(lease) = state
            .current_lease
            .as_mut()
            .filter(|lease| lease.lease_id == lease_id && lease.generation == generation)
        {
            append_held_inputs(&mut lease.held_inputs, restored_held);
        }
        let (_, cleanup) = coordinator.revoke_current_lease_locked(state, desktop, "LEASE_EXPIRED");
        let error = PlatformError::new("LEASE_EXPIRED", "恢复期间桌面租约已过期。");
        return Some(if cleanup == CleanupOutcome::Pending {
            ResumeRestorationOutcome::CleanupPending {
                error,
                restore_paused: false,
            }
        } else {
            ResumeRestorationOutcome::FailedClean(error)
        });
    }

    let error = if check_ctx.reg.is_some_and(|r| now_us >= r.expires_at_us) {
        PlatformError::new("RESOURCE_DENIED", "恢复确认授权已超过有效期。")
    } else if check_ctx
        .probe_cancel
        .as_ref()
        .is_some_and(ProbeCancel::is_cancelled)
    {
        PlatformError::session_unavailable("恢复期间探测或会话已取消。").with_retry("afterQuery")
    } else if check_ctx.rpc_wall_start.elapsed() >= check_ctx.rpc_deadline_budget {
        PlatformError::new("DEADLINE_EXCEEDED", "恢复执行超出请求时限。").with_retry("afterQuery")
    } else if state
        .current_lease
        .as_ref()
        .is_some_and(|lease| lease.ordinary_input_pending(desktop))
    {
        PlatformError::new("RESOURCE_DENIED", "恢复期间收到用户操作，运行保持暂停。")
    } else {
        return None;
    };
    Some(rollback_resume_error(error, restored_held))
}

fn rollback_resume_error(
    error: PlatformError,
    restored_held: &[HeldInput],
) -> ResumeRestorationOutcome {
    if restored_held.is_empty() {
        ResumeRestorationOutcome::FailedClean(error)
    } else {
        ResumeRestorationOutcome::CleanupPending {
            error,
            restore_paused: true,
        }
    }
}

fn arm_call_probe_cancel(
    state: &mut CoordinatorState,
    lease_id: &str,
    generation: u64,
    parent: Option<&ProbeCancel>,
) -> (u64, ProbeCancel) {
    let call_cancel = match parent {
        Some(p) => p.child(),
        None => ProbeCancel::new(),
    };
    if let Some(lease) = state
        .current_lease
        .as_mut()
        .filter(|l| l.lease_id == lease_id && l.generation == generation)
    {
        let probe_id = lease.next_probe_id;
        lease.next_probe_id = lease.next_probe_id.wrapping_add(1).max(1);
        lease.active_probes.insert(probe_id, call_cancel.clone());
        return (probe_id, call_cancel);
    }
    call_cancel.cancel();
    (0, call_cancel)
}

fn clear_call_probe_cancel(
    state: &mut CoordinatorState,
    lease_id: &str,
    generation: u64,
    probe_id: u64,
) {
    if probe_id == 0 {
        return;
    }
    if let Some(lease) = state
        .current_lease
        .as_mut()
        .filter(|l| l.lease_id == lease_id && l.generation == generation)
    {
        lease.active_probes.remove(&probe_id);
    }
}

fn is_pre_dispatch_error(err: &PlatformError) -> bool {
    matches!(
        err.code,
        "CAPABILITY_NOT_IMPLEMENTED"
            | "INVALID_ARGUMENT"
            | "TARGET_LOST"
            | "SESSION_UNAVAILABLE"
            | "ACCESS_DENIED"
            | "RESOURCE_DENIED"
    )
}

fn query_pointer_position(
    desktop: &dyn DesktopSession,
    probe: &ProbeDeadline,
) -> Result<PausePoint, PlatformError> {
    match desktop.pointer_position_with_deadline(probe) {
        Ok(point) => {
            point.validate()?;
            Ok(point)
        }
        #[cfg(feature = "test-authority")]
        Err(err) if err.code == "CAPABILITY_NOT_IMPLEMENTED" => {
            Ok(PausePoint::Physical(PhysicalPoint { x: 0, y: 0 }))
        }
        Err(err) => Err(err),
    }
}

fn read_live_target_version_with_fallback(
    fallback_version: &str,
    token: &str,
    desktop: &dyn DesktopSession,
    probe: &ProbeDeadline,
) -> Result<String, PlatformError> {
    match desktop
        .targets()
        .target_version_with_deadline(&TargetToken(token.to_owned()), probe)
    {
        Ok(Some(v)) => Ok(v),
        Ok(None) => Ok(fallback_version.to_owned()),
        #[cfg(feature = "test-authority")]
        Err(err) if err.code == "CAPABILITY_NOT_IMPLEMENTED" => Ok(fallback_version.to_owned()),
        Err(err) => Err(err),
    }
}

fn clear_or_reject_pending_receipt(
    state: &mut CoordinatorState,
    run: &SegmentRun,
    ctx: &SessionContext,
) {
    if run.fresh_submit {
        state.remove_segment_receipt(&run.receipt_key);
    } else {
        let _ = record_rejected_segment_locked(state, run, ctx, run.generation);
    }
}

fn record_rejected_segment_locked(
    state: &mut CoordinatorState,
    run: &SegmentRun,
    ctx: &SessionContext,
    generation: u64,
) -> Result<SegmentResult, PlatformError> {
    let rejected_result = SegmentResult {
        segment_id: run.segment_id.clone(),
        state: SegmentState::Rejected,
        cleanup: CleanupOutcome::NotRequired,
        agent_epoch: ctx.agent_epoch.clone(),
        pause_id: None,
    };
    rejected_result.validate()?;
    state.record_segment_receipt(
        run.receipt_key.clone(),
        SegmentReceipt {
            lease_id: run.lease_id.clone(),
            generation,
            payload_hash: run.payload_hash.clone(),
            result: rejected_result.clone(),
        },
    )?;
    Ok(rejected_result)
}

fn mark_pause_uncertain_locked(
    coordinator: &LeaseCoordinator,
    desktop: &dyn DesktopSession,
    state: &mut CoordinatorState,
    lease_id: &str,
    generation: u64,
) {
    let cleanup_job = {
        let Some(lease) = state
            .current_lease
            .as_mut()
            .filter(|lease| lease.lease_id == lease_id && lease.generation == generation)
        else {
            return;
        };
        lease.set_state(LeaseState::Uncertain);
        lease.cleanup = if lease.held_inputs.is_empty() {
            CleanupOutcome::NotRequired
        } else {
            CleanupOutcome::Pending
        };
        lease.cleanup_in_flight = !lease.held_inputs.is_empty();
        lease.pause_snapshot = None;
        lease.paused_held_inputs.clear();
        lease.pending_pause = None;
        lease.suspended_segment = None;
        lease.pause_expires_at_us = None;
        lease.reason = Some("EFFECT_UNCERTAIN".to_owned());
        (!lease.held_inputs.is_empty()).then(|| PendingLeaseCleanup {
            lease_id: lease.lease_id.clone(),
            generation: lease.generation,
            reason: "EFFECT_UNCERTAIN".to_owned(),
            held_inputs: lease.held_inputs.clone(),
            disposition: CleanupDisposition::Uncertain,
            receipt: None,
        })
    };
    if let Some(job) = cleanup_job {
        coordinator.enqueue_pending_cleanup_locked(state, desktop, job);
    }
}

impl LeaseCoordinator {
    fn finalize_or_uncertain_pausing<'a>(
        &'a self,
        mut state: MutexGuard<'a, CoordinatorState>,
        lease_id: &str,
        generation: u64,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        probe_deadline: ProbeDeadline,
    ) -> MutexGuard<'a, CoordinatorState> {
        if desktop.emergency().state() == EmergencyState::Locked
            || state.current_lease.as_ref().is_some_and(|lease| {
                lease.lease_id == lease_id
                    && lease.generation == generation
                    && lease_emergency_invalidated(lease, desktop)
            })
        {
            self.revoke_current_lease_locked(&mut state, desktop, "EMERGENCY_LOCKED");
            return state;
        }
        let now_us = desktop.clock().now_us();
        if state.current_lease.as_ref().is_some_and(|lease| {
            lease.lease_id == lease_id
                && lease.generation == generation
                && now_us >= lease.expires_at_us
        }) {
            self.revoke_current_lease_locked(&mut state, desktop, "LEASE_EXPIRED");
            return state;
        }
        // Publish the autonomous pause before the native probe unlocks the
        // coordinator. A refused segment must be able to observe its cause.
        if let Some(lease) = state.current_lease.as_mut()
            && lease.lease_id == lease_id
            && lease.generation == generation
            && lease.state == LeaseState::Active
            && lease.ordinary_input_pending(desktop)
        {
            lease.set_state(LeaseState::Pausing);
        }
        let (next_state, res) = self.finalize_pause(
            state,
            lease_id,
            generation,
            ctx,
            desktop,
            None,
            None,
            None,
            None,
            true,
            probe_deadline,
        );
        state = next_state;
        if res.is_err()
            && let Some(lease) = state.current_lease.as_ref()
            && lease.lease_id == lease_id
            && lease.generation == generation
        {
            let now_us = desktop.clock().now_us();
            if lease_emergency_invalidated(lease, desktop) {
                self.revoke_current_lease_locked(&mut state, desktop, "EMERGENCY_LOCKED");
            } else if now_us >= lease.expires_at_us {
                self.revoke_current_lease_locked(&mut state, desktop, "LEASE_EXPIRED");
            } else if !lease.release_pending
                && lease.release_waiters == 0
                && let Some(lease) = state.current_lease.as_mut()
            {
                let _ = lease;
                mark_pause_uncertain_locked(self, desktop, &mut state, lease_id, generation);
            }
        }
        self.wait_cv.notify_all();
        state
    }
}

fn fail_resume_uncertain_locked(
    state: &mut CoordinatorState,
    context: ResumeFailureContext<'_>,
    outcome: (CleanupOutcome, Vec<HeldInput>, String),
) -> Result<LeaseSnapshot, PlatformError> {
    let ResumeFailureContext {
        coordinator,
        desktop,
        ctx,
        receipt_lookup_key,
        lease_id,
        request_key,
    } = context;
    let (cleanup, mut restored_held, resume_attempt_id) = outcome;
    if !state.current_lease.as_ref().is_some_and(|lease| {
        lease.lease_id == lease_id && lease.generation == request_key.generation
    }) {
        let cleanup = defer_resume_cleanup_locked(
            coordinator,
            desktop,
            state,
            &lease_id,
            request_key.generation,
            "EFFECT_UNCERTAIN",
            &mut restored_held,
        );
        return Err(PlatformError::new(
            if cleanup == CleanupOutcome::Pending {
                "EFFECT_UNCERTAIN"
            } else {
                "LEASE_EXPIRED"
            },
            "恢复期间租约已变化，恢复输入清理已提交。",
        ));
    }

    let (suspended, lease_gen, snap, cleanup_job) = {
        let lease = state.current_lease.as_mut().unwrap();
        let suspended = lease.suspended_segment.take();
        let has_new_cleanup = !restored_held.is_empty();
        if has_new_cleanup {
            append_held_inputs(&mut lease.held_inputs, &mut restored_held);
            lease.cleanup = CleanupOutcome::Pending;
            lease.cleanup_in_flight = true;
        } else {
            lease.cleanup = cleanup;
        }
        lease.paused_held_inputs.clear();
        lease.resuming = false;
        lease.set_state(LeaseState::Uncertain);
        lease.pause_snapshot = None;
        lease.pending_pause = None;
        lease.pause_expires_at_us = None;
        lease.last_resume_attempt_id = Some(resume_attempt_id);
        lease.reason = Some("EFFECT_UNCERTAIN".to_owned());
        let job = has_new_cleanup.then(|| PendingLeaseCleanup {
            lease_id: lease.lease_id.clone(),
            generation: lease.generation,
            reason: "EFFECT_UNCERTAIN".to_owned(),
            held_inputs: lease.held_inputs.clone(),
            disposition: CleanupDisposition::Uncertain,
            receipt: suspended
                .as_ref()
                .map(|seg| seg.cleanup_receipt(lease.generation)),
        });
        (suspended, lease.generation, lease.to_snapshot(), job)
    };
    if let Some(job) = cleanup_job {
        coordinator.enqueue_pending_cleanup_locked(state, desktop, job);
    }
    snap.validate()?;
    if let Some(seg) = suspended {
        let eff_cleanup = if cleanup != CleanupOutcome::NotRequired {
            cleanup
        } else {
            seg.pause_cleanup
        };
        let seg_res = SegmentResult {
            segment_id: seg.segment_id,
            state: SegmentState::Uncertain,
            cleanup: eff_cleanup,
            agent_epoch: ctx.agent_epoch.clone(),
            pause_id: None,
        };
        seg_res.validate()?;
        state.record_segment_receipt(
            seg.receipt_key,
            SegmentReceipt {
                lease_id: lease_id.clone(),
                generation: lease_gen,
                payload_hash: seg.payload_hash,
                result: seg_res,
            },
        )?;
    }
    state.record_resume_receipt(receipt_lookup_key, &ctx.session_id, request_key, Ok(snap))
}

fn current_topology_version(
    desktop: &dyn DesktopSession,
    probe: &ProbeDeadline,
) -> Result<String, PlatformError> {
    match desktop.topology_with_deadline(probe) {
        Ok(t) => Ok(t.version().to_string()),
        #[cfg(feature = "test-authority")]
        Err(err) if err.code == "CAPABILITY_NOT_IMPLEMENTED" => Ok("1".to_owned()),
        Err(err) => Err(err),
    }
}

fn collect_bound_target_fallbacks_locked(
    state: &CoordinatorState,
    targets: &[String],
) -> Result<Vec<(String, String)>, PlatformError> {
    let mut fallbacks = Vec::with_capacity(targets.len());
    for token in targets {
        let bound = state
            .bound_targets
            .get(token)
            .ok_or_else(|| PlatformError::target_lost("租约绑定的目标令牌已不存在。"))?;
        fallbacks.push((token.clone(), bound.descriptor.target_version.clone()));
    }
    Ok(fallbacks)
}

fn build_target_states_from_fallbacks(
    bound_fallbacks: &[(String, String)],
    desktop: &dyn DesktopSession,
    probe: &ProbeDeadline,
) -> Result<Vec<TargetState>, PlatformError> {
    let topology_version = current_topology_version(desktop, probe)?;
    let mut target_states = Vec::with_capacity(bound_fallbacks.len());
    for (token, fallback_version) in bound_fallbacks {
        let live_version =
            read_live_target_version_with_fallback(fallback_version, token, desktop, probe)?;
        target_states.push(TargetState {
            target_token: token.clone(),
            target_version: live_version,
            topology_version: topology_version.clone(),
        });
    }
    sort_target_states(&mut target_states);
    Ok(target_states)
}

struct ActiveTargetProbe {
    lease_id: String,
    generation: u64,
    control_revision: u64,
    workspace_id: String,
    session_id: String,
    agent_epoch: String,
    strict_focus_target: Option<String>,
    require_any_target_active: bool,
    baseline_targets: Option<Vec<TargetState>>,
    bound_fallbacks: Vec<(String, String, i128)>,
}

fn build_active_target_probe_locked(
    state: &CoordinatorState,
) -> Option<Result<ActiveTargetProbe, (PlatformError, &'static str)>> {
    let lease = state.current_lease.as_ref()?;
    if lease.state != LeaseState::Active
        || lease.resuming
        || lease.pause_probing
        || lease.release_pending
        || lease.in_flight.as_ref().is_some_and(|f| f.pause_requested)
    {
        return None;
    }

    let now_ns = current_utc_nanos();
    let mut bound_fallbacks = Vec::with_capacity(lease.targets.len());
    for token in &lease.targets {
        let Some(bound) = state.bound_targets.get(token) else {
            return Some(Err((
                PlatformError::new("RESOURCE_DENIED", format!("目标令牌未绑定：{token}")),
                "TARGET_LOST",
            )));
        };
        if bound.owner_workspace != lease.owner_workspace {
            return Some(Err((
                PlatformError::new("ACCESS_DENIED", "目标令牌不属于当前工作空间。"),
                "TARGET_LOST",
            )));
        }
        let expires_at_ns = bound.expires_at_ns;
        if expires_at_ns <= now_ns {
            return Some(Err((
                PlatformError::target_lost(format!("目标授权已超过有效期：{token}")),
                "TARGET_LOST",
            )));
        }
        bound_fallbacks.push((
            token.clone(),
            bound.descriptor.target_version.clone(),
            expires_at_ns,
        ));
    }

    let strict_focus_target = lease
        .in_flight
        .as_ref()
        .map(|f| f.target_token.clone())
        .or_else(|| {
            (!lease.held_inputs.is_empty())
                .then(|| lease.input_target_token.clone())
                .flatten()
        });
    let require_any_target_active =
        strict_focus_target.is_none() && lease.input_target_token.is_some();

    Some(Ok(ActiveTargetProbe {
        lease_id: lease.lease_id.clone(),
        generation: lease.generation,
        control_revision: lease.control_revision,
        workspace_id: lease.owner_workspace.clone(),
        session_id: lease.owner_session.clone(),
        agent_epoch: lease.agent_epoch.clone(),
        strict_focus_target,
        require_any_target_active,
        baseline_targets: lease.baseline_targets.clone(),
        bound_fallbacks,
    }))
}

fn check_baseline_target_drift(
    baseline: &[TargetState],
    live_targets: &[TargetState],
) -> Result<(), (PlatformError, &'static str)> {
    if let Some(topology_version) = live_targets.first().map(|ts| ts.topology_version.as_str())
        && baseline
            .iter()
            .any(|ts| ts.topology_version != topology_version)
    {
        return Err((
            PlatformError::target_lost("显示拓扑代次已发生变化。"),
            "TOPOLOGY_CHANGED",
        ));
    }
    if live_targets != baseline {
        return Err((
            PlatformError::target_lost("输入目标版本已发生变化。"),
            "TARGET_LOST",
        ));
    }
    Ok(())
}

fn check_bound_fallbacks_expiry(
    bound_fallbacks: &[(String, String, i128)],
) -> Result<(), (PlatformError, &'static str)> {
    let now_ns = current_utc_nanos();
    for (token, _, expires_at_ns) in bound_fallbacks {
        if *expires_at_ns <= now_ns {
            return Err((
                PlatformError::target_lost(format!("目标授权已超过有效期：{token}")),
                "TARGET_LOST",
            ));
        }
    }
    Ok(())
}

fn probe_active_targets_unlocked(
    desktop: &dyn DesktopSession,
    probe: &ActiveTargetProbe,
    deadline: &ProbeDeadline,
) -> Result<Vec<TargetState>, (PlatformError, &'static str)> {
    let mut any_target_active = false;
    for (token, _, expires_at_ns) in &probe.bound_fallbacks {
        if *expires_at_ns <= current_utc_nanos() {
            return Err((
                PlatformError::target_lost(format!("目标授权已超过有效期：{token}")),
                "TARGET_LOST",
            ));
        }
        let status = verify_target_checked(desktop, token, deadline).map_err(|e| {
            let reason = if e.code == "DISPLAY_TOPOLOGY_CHANGED" {
                "TOPOLOGY_CHANGED"
            } else {
                "TARGET_LOST"
            };
            (e, reason)
        })?;
        if status == TargetStatus::Active {
            any_target_active = true;
        }
        if probe.strict_focus_target.as_deref() == Some(token.as_str()) {
            match status {
                TargetStatus::Active => {}
                TargetStatus::Unfocused => {
                    return Err((
                        PlatformError::target_lost("输入目标已失去前台焦点。"),
                        "TARGET_LOST",
                    ));
                }
                TargetStatus::Lost | TargetStatus::Expired => {
                    return Err((
                        PlatformError::target_lost("输入目标已失效或丢失。"),
                        "TARGET_LOST",
                    ));
                }
            }
        } else if matches!(status, TargetStatus::Lost | TargetStatus::Expired) {
            return Err((
                PlatformError::target_lost(format!("目标已失效或丢失：{token}")),
                "TARGET_LOST",
            ));
        }
    }
    if probe.require_any_target_active && !any_target_active {
        return Err((
            PlatformError::target_lost("输入目标已失去前台焦点。"),
            "TARGET_LOST",
        ));
    }

    let topology_version =
        current_topology_version(desktop, deadline).map_err(|e| (e, "TOPOLOGY_CHANGED"))?;
    let mut live_targets = Vec::with_capacity(probe.bound_fallbacks.len());
    for (token, fallback_version, _) in &probe.bound_fallbacks {
        let live_version = match desktop
            .targets()
            .target_version_with_deadline(&TargetToken(token.clone()), deadline)
        {
            Ok(Some(v)) => v,
            Ok(None) => fallback_version.clone(),
            #[cfg(feature = "test-authority")]
            Err(err) if err.code == "CAPABILITY_NOT_IMPLEMENTED" => fallback_version.clone(),
            Err(err) => return Err((err, "TARGET_LOST")),
        };
        live_targets.push(TargetState {
            target_token: token.clone(),
            target_version: live_version,
            topology_version: topology_version.clone(),
        });
    }
    sort_target_states(&mut live_targets);

    if let Some(ref baseline) = probe.baseline_targets {
        check_baseline_target_drift(baseline, &live_targets)?;
    }
    check_bound_fallbacks_expiry(&probe.bound_fallbacks)?;

    Ok(live_targets)
}

fn lease_emergency_invalidated(lease: &ActiveLease, desktop: &dyn DesktopSession) -> bool {
    let emergency = desktop.emergency().snapshot();
    emergency.state == EmergencyState::Locked || emergency.generation != lease.emergency_generation
}

type FinalizePauseOutcome<'a> = (
    MutexGuard<'a, CoordinatorState>,
    Result<(LeaseSnapshot, Option<SegmentResult>), PlatformError>,
);

impl LeaseCoordinator {
    #[allow(clippy::too_many_arguments)]
    fn finalize_pause<'a>(
        &'a self,
        mut state: MutexGuard<'a, CoordinatorState>,
        lease_id: &str,
        generation: u64,
        ctx: &SessionContext,
        desktop: &dyn DesktopSession,
        cursor: Option<SegmentCursor>,
        suspended: Option<SuspendedSegment>,
        segment_admission_targets: Option<(&[TargetState], bool)>,
        pause_reason: Option<&str>,
        refresh_ttl: bool,
        probe_deadline: ProbeDeadline,
    ) -> FinalizePauseOutcome<'a> {
        if let Err(err) = probe_deadline.check() {
            return (state, Err(err));
        }
        let (targets, _lease_pointer, expected_control_revision, emg_invalidated) = {
            let lease = match require_active_owner_lease_mut(&mut state, lease_id, generation, ctx)
            {
                Ok(l) => l,
                Err(err) => return (state, Err(err)),
            };
            if lease.pause_probing {
                return (
                    state,
                    Err(
                        PlatformError::new("DESKTOP_BUSY", "当前桌面租约正在执行暂停探测。")
                            .with_retry("afterQuery"),
                    ),
                );
            }
            if !matches!(lease.state, LeaseState::Active | LeaseState::Pausing) {
                return (
                    state,
                    Err(PlatformError::new(
                        "LEASE_EXPIRED",
                        "当前租约状态不允许暂停。",
                    )),
                );
            }
            (
                lease.targets.clone(),
                lease.pointer.clone(),
                lease.control_revision,
                lease_emergency_invalidated(lease, desktop),
            )
        };
        if emg_invalidated {
            return (
                state,
                Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "桌面处于急停锁定状态，无法暂停。",
                )),
            );
        }
        if state.current_lease.as_ref().is_some_and(|l| {
            l.lease_id == lease_id
                && l.generation == generation
                && desktop.clock().now_us() >= l.expires_at_us
        }) {
            self.refresh_lease_expiry_locked(&mut state, desktop);
            self.wait_cv.notify_all();
            return (
                state,
                Err(PlatformError::new(
                    "LEASE_EXPIRED",
                    "桌面租约已过期，无法暂停。",
                )),
            );
        }

        let bound_fallbacks = if matches!(segment_admission_targets, Some((_, true))) {
            None
        } else {
            match collect_bound_target_fallbacks_locked(&state, &targets) {
                Ok(fallbacks) => Some(fallbacks),
                Err(err) => return (state, Err(err)),
            }
        };
        let (pause_probe_id, pause_call_cancel) = arm_call_probe_cancel(
            &mut state,
            lease_id,
            generation,
            probe_deadline.cancel.as_ref(),
        );
        if let Some(lease) = state.current_lease.as_mut() {
            lease.pause_probing = true;
        }
        drop(state);

        let probe_exec_res = {
            let mut pause_guard = PauseProbingGuard::active(
                self,
                lease_id,
                generation,
                pause_probe_id,
                pause_call_cancel.clone(),
            );
            let pause_probe_deadline =
                ProbeDeadline::new(probe_deadline.deadline, Some(pause_call_cancel));
            let probe_fallbacks = bound_fallbacks.clone();
            let _probe_lease_ptr = _lease_pointer.clone();
            let res = self.run_native_probe(desktop, pause_probe_deadline, move |d, p| {
                let pointer_res = match d
                    .pointer_position_with_deadline(p)
                    .and_then(|pt| pt.validate().map(|()| pt))
                {
                    Ok(live_pt) => Ok(live_pt),
                    #[cfg(feature = "test-authority")]
                    Err(ref err) if err.code == "CAPABILITY_NOT_IMPLEMENTED" => {
                        Ok(_probe_lease_ptr
                            .unwrap_or(PausePoint::Physical(PhysicalPoint { x: 0, y: 0 })))
                    }
                    Err(err) => Err(err),
                };
                let live_targets_res = match (&pointer_res, &probe_fallbacks) {
                    (Ok(_), Some(fallbacks)) => {
                        Some(build_target_states_from_fallbacks(fallbacks, d, p))
                    }
                    _ => None,
                };
                (pointer_res, live_targets_res)
            });
            pause_guard.disarm();
            res
        };

        state = self.state.lock().unwrap();
        clear_call_probe_cancel(&mut state, lease_id, generation, pause_probe_id);
        if let Some(lease) = state
            .current_lease
            .as_mut()
            .filter(|l| l.lease_id == lease_id && l.generation == generation)
        {
            lease.pause_probing = false;
        }
        if self.enforce_emergency_lock_locked(&mut state, desktop) {
            self.wait_cv.notify_all();
            return (
                state,
                Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "桌面处于急停锁定状态，无法暂停。",
                )),
            );
        }
        self.refresh_lease_expiry_locked(&mut state, desktop);

        let (pointer_res, live_targets_res) = match probe_exec_res {
            Ok(pair) => pair,
            Err(exec_err) => {
                self.wait_cv.notify_all();
                let current_lease_matches = state
                    .current_lease
                    .as_ref()
                    .is_some_and(|l| l.lease_id == lease_id && l.generation == generation);
                if !current_lease_matches {
                    return (
                        state,
                        Err(PlatformError::new(
                            "LEASE_EXPIRED",
                            "暂停探测期间桌面租约已释放或过期。",
                        )),
                    );
                }
                if exec_err.code == "SESSION_UNAVAILABLE" && !probe_deadline.is_cancelled() {
                    return (
                        state,
                        Err(PlatformError::new(
                            "LEASE_EXPIRED",
                            "暂停探测期间桌面租约状态已变更，无法暂停。",
                        )),
                    );
                }
                return (state, Err(exec_err));
            }
        };

        let (input_target_token, held_press_order, lease_epoch, lease_id_str) = {
            let lease = match require_active_owner_lease_mut(&mut state, lease_id, generation, ctx)
            {
                Ok(l) => l,
                Err(err) => {
                    self.wait_cv.notify_all();
                    return (state, Err(err));
                }
            };
            if !matches!(lease.state, LeaseState::Active | LeaseState::Pausing)
                || lease.release_pending
                || lease.release_waiters > 0
                || lease.resuming
                || lease.in_flight.is_some()
                || lease.control_revision != expected_control_revision
            {
                self.wait_cv.notify_all();
                return (
                    state,
                    Err(PlatformError::new(
                        "LEASE_EXPIRED",
                        "暂停探测期间桌面租约状态已变更，无法暂停。",
                    )),
                );
            }
            if lease_emergency_invalidated(lease, desktop) {
                self.wait_cv.notify_all();
                return (
                    state,
                    Err(PlatformError::new(
                        "RESOURCE_DENIED",
                        "桌面处于急停锁定状态，无法暂停。",
                    )),
                );
            }
            if desktop.clock().now_us() >= lease.expires_at_us {
                self.revoke_current_lease_locked(&mut state, desktop, "LEASE_EXPIRED");
                self.wait_cv.notify_all();
                return (
                    state,
                    Err(PlatformError::new(
                        "LEASE_EXPIRED",
                        "桌面租约已过期，无法暂停。",
                    )),
                );
            }
            (
                lease.input_target_token.clone(),
                lease.held_inputs.clone(),
                lease.agent_epoch.clone(),
                lease.lease_id.clone(),
            )
        };

        let pointer = match pointer_res {
            Ok(pt) => pt,
            Err(err) => {
                self.wait_cv.notify_all();
                return (state, Err(err));
            }
        };

        let mut target_states = match segment_admission_targets {
            Some((adm, true)) => adm.to_vec(),
            _ => {
                let live = match live_targets_res.expect("target states probed") {
                    Ok(v) => v,
                    Err(err) => {
                        self.wait_cv.notify_all();
                        return (state, Err(err));
                    }
                };
                match segment_admission_targets {
                    Some((adm, false)) if live != adm => adm.to_vec(),
                    _ => live,
                }
            }
        };
        sort_target_states(&mut target_states);
        let next_pause_seq = state.next_pause_seq + 1;
        let pause_id = format!("pause-{next_pause_seq}");
        let (created_at, expires_at) = current_and_expiry_utc_timestamps(1_800);
        let snapshot_input_target = if cursor.is_some() {
            suspended
                .as_ref()
                .map(|s| s.target_token.clone())
                .or(input_target_token)
        } else {
            input_target_token
        };

        // Build and validate snapshot BEFORE mutating lease state or releasing held inputs so
        // any construction failure never wedges the lease in `Pausing`.
        let candidate_snapshot = match PauseSnapshot::build(
            pause_id,
            lease_id_str,
            lease_epoch,
            generation,
            created_at,
            expires_at,
            cursor,
            held_press_order.clone(),
            pointer.clone(),
            target_states,
            snapshot_input_target,
        ) {
            Ok(snap) => snap,
            Err(err) => {
                self.wait_cv.notify_all();
                return (state, Err(err));
            }
        };

        if let Err(err) = probe_deadline.check() {
            self.wait_cv.notify_all();
            return (state, Err(err));
        }
        state.next_pause_seq = next_pause_seq;
        let now_us = desktop.clock().now_us();
        let receipt_key = suspended
            .as_ref()
            .map(|segment| segment.receipt_key.clone());
        let CoordinatorState {
            current_lease,
            segment_receipts,
            ..
        } = &mut *state;
        let lease = current_lease.as_mut().unwrap();
        lease.physical_pointer = match &pointer {
            PausePoint::Physical(pt) => Some(*pt),
            PausePoint::Display(_) => None,
        };
        lease.pointer = Some(pointer);
        lease.pause_expires_at_us = Some(now_us.saturating_add(PAUSE_RETENTION_US));
        if refresh_ttl {
            lease.expires_at_us = now_us.saturating_add(LEASE_TTL_US);
        }
        lease.pending_pause = Some(PendingPause {
            snapshot: candidate_snapshot,
            held_press_order,
            reason: pause_reason.map(str::to_owned),
            suspended_segment: suspended,
        });

        if lease.held_inputs.is_empty() {
            settle_pause(lease, segment_receipts, CleanupOutcome::NotRequired);
        } else {
            let job = PendingLeaseCleanup {
                lease_id: lease.lease_id.clone(),
                generation,
                reason: "INPUT_RELEASE_PENDING".to_owned(),
                held_inputs: lease.held_inputs.clone(),
                disposition: CleanupDisposition::FinishPause,
                receipt: None,
            };
            lease.cleanup_in_flight = true;
            settle_pause(lease, segment_receipts, CleanupOutcome::Pending);
            self.enqueue_pending_cleanup_locked(&mut state, desktop, job);
            while state.current_lease.as_ref().is_some_and(|lease| {
                lease.lease_id == lease_id
                    && lease.generation == generation
                    && lease.cleanup_in_flight
                    && !lease.release_pending
            }) && probe_deadline.check().is_ok()
            {
                let slice = probe_deadline
                    .remaining()
                    .unwrap_or(Duration::from_millis(10))
                    .min(Duration::from_millis(10));
                state = self.wait_cv.wait_timeout(state, slice).unwrap().0;
            }
        }
        self.wait_cv.notify_all();
        let result = require_active_owner_lease_mut(&mut state, lease_id, generation, ctx)
            .map(|lease| lease.to_snapshot())
            .and_then(|snapshot| {
                snapshot.validate()?;
                let segment = receipt_key
                    .and_then(|key| state.segment_receipts.get(&key))
                    .map(|receipt| receipt.result.clone());
                Ok((snapshot, segment))
            });
        (state, result)
    }
}

fn settle_pause(
    lease: &mut ActiveLease,
    receipts: &mut BTreeMap<(String, String), SegmentReceipt>,
    cleanup: CleanupOutcome,
) {
    let Some(mut pause) = lease.pending_pause.take() else {
        return;
    };
    lease.cleanup = cleanup;
    if let Some(segment) = &mut pause.suspended_segment {
        segment.pause_cleanup = cleanup;
        let state = match cleanup {
            CleanupOutcome::Succeeded | CleanupOutcome::NotRequired => SegmentState::Paused,
            CleanupOutcome::Pending => SegmentState::Running,
            CleanupOutcome::Failed => SegmentState::Uncertain,
        };
        let pause_id = (state == SegmentState::Paused).then_some(pause.snapshot.pause_id.as_str());
        segment.update_receipt(receipts, lease, state, cleanup, pause_id);
    }
    match cleanup {
        CleanupOutcome::Succeeded | CleanupOutcome::NotRequired => {
            lease.set_state(LeaseState::Paused);
            lease.pause_snapshot = Some(pause.snapshot);
            lease.paused_held_inputs = pause.held_press_order;
            lease.suspended_segment = pause.suspended_segment;
            lease.reason = pause.reason;
        }
        CleanupOutcome::Pending => {
            lease.set_state(LeaseState::Pausing);
            lease.reason = Some("INPUT_RELEASE_PENDING".to_owned());
            lease.pending_pause = Some(pause);
        }
        CleanupOutcome::Failed => {
            lease.set_state(LeaseState::Uncertain);
            lease.pause_snapshot = None;
            lease.paused_held_inputs.clear();
            lease.suspended_segment = None;
            lease.pause_expires_at_us = None;
            lease.reason = Some("INPUT_RELEASE_FAILED".to_owned());
        }
    }
}

fn segment_result_from_pause_snapshot(
    segment_id: &str,
    agent_epoch: &str,
    lease_snap: &LeaseSnapshot,
) -> Result<SegmentResult, PlatformError> {
    let result = match lease_snap.state {
        LeaseState::Paused => SegmentResult {
            segment_id: segment_id.to_owned(),
            state: SegmentState::Paused,
            cleanup: lease_snap.cleanup,
            agent_epoch: agent_epoch.to_owned(),
            pause_id: lease_snap
                .pause_snapshot
                .as_ref()
                .map(|p| p.pause_id.clone()),
        },
        _ => SegmentResult {
            segment_id: segment_id.to_owned(),
            state: SegmentState::Uncertain,
            cleanup: lease_snap.cleanup,
            agent_epoch: agent_epoch.to_owned(),
            pause_id: None,
        },
    };
    result.validate()?;
    Ok(result)
}

#[allow(clippy::too_many_arguments)]
fn finish_uncertain_segment_locked(
    coordinator: &LeaseCoordinator,
    state: &mut CoordinatorState,
    desktop: &dyn DesktopSession,
    ctx: &SessionContext,
    receipt_key: (String, String),
    lease_id: String,
    generation: u64,
    segment_id: String,
    payload_hash: String,
) -> Result<SegmentResult, PlatformError> {
    let receipt = CleanupReceipt {
        key: receipt_key.clone(),
        generation,
        payload_hash: payload_hash.clone(),
    };
    let lease = state.current_lease.as_mut().unwrap();
    // An unconfirmed native effect still needs takeover after the held inputs are released.
    let revoke_for_emergency =
        lease.state != LeaseState::Uncertain && lease_emergency_invalidated(lease, desktop);
    let cleanup = if revoke_for_emergency {
        lease.release_receipt = Some(receipt);
        coordinator
            .revoke_current_lease_locked(state, desktop, "EMERGENCY_LOCKED")
            .1
    } else {
        lease.release_pending = false;
        lease.set_state(LeaseState::Uncertain);
        lease.pause_snapshot = None;
        lease.paused_held_inputs.clear();
        lease.pending_pause = None;
        lease.suspended_segment = None;
        lease.pause_expires_at_us = None;
        lease.reason = Some("EFFECT_UNCERTAIN".to_owned());
        if lease.held_inputs.is_empty() {
            lease.cleanup = CleanupOutcome::NotRequired;
            lease.cleanup_in_flight = false;
            CleanupOutcome::NotRequired
        } else {
            lease.cleanup = CleanupOutcome::Pending;
            lease.cleanup_in_flight = true;
            let job = PendingLeaseCleanup {
                lease_id: lease.lease_id.clone(),
                generation: lease.generation,
                reason: "EFFECT_UNCERTAIN".to_owned(),
                held_inputs: lease.held_inputs.clone(),
                disposition: CleanupDisposition::Uncertain,
                receipt: Some(receipt),
            };
            coordinator.enqueue_pending_cleanup_locked(state, desktop, job);
            CleanupOutcome::Pending
        }
    };
    let uncertain_result = SegmentResult {
        segment_id,
        state: SegmentState::Uncertain,
        cleanup,
        agent_epoch: ctx.agent_epoch.clone(),
        pause_id: None,
    };
    uncertain_result.validate()?;
    state.record_segment_receipt(
        receipt_key,
        SegmentReceipt {
            lease_id,
            generation,
            payload_hash,
            result: uncertain_result.clone(),
        },
    )?;
    Ok(uncertain_result)
}

fn deferred_resume_cleanup_outcome(restored_held: &[HeldInput]) -> CleanupOutcome {
    if restored_held.is_empty() {
        CleanupOutcome::NotRequired
    } else {
        CleanupOutcome::Pending
    }
}

fn append_held_inputs(target: &mut Vec<HeldInput>, restored: &mut Vec<HeldInput>) {
    for held in restored.drain(..) {
        if !target.contains(&held) {
            target.push(held);
        }
    }
}

fn schedule_resume_rollback_cleanup_locked(
    coordinator: &LeaseCoordinator,
    desktop: &dyn DesktopSession,
    state: &mut CoordinatorState,
    lease_id: &str,
    generation: u64,
    restored_held: Vec<HeldInput>,
) {
    if restored_held.is_empty() {
        return;
    }
    let held_inputs = if let Some(lease) = state
        .current_lease
        .as_mut()
        .filter(|lease| lease.lease_id == lease_id && lease.generation == generation)
    {
        lease.held_inputs = restored_held.clone();
        lease.resuming = false;
        lease.set_state(LeaseState::Uncertain);
        lease.cleanup = CleanupOutcome::Pending;
        lease.cleanup_in_flight = true;
        lease.release_reason = None;
        if let Some(segment) = &lease.suspended_segment {
            segment.update_receipt(
                &mut state.segment_receipts,
                lease,
                SegmentState::Running,
                CleanupOutcome::Pending,
                None,
            );
        }
        lease.held_inputs.clone()
    } else {
        restored_held
    };
    coordinator.enqueue_pending_cleanup_locked(
        state,
        desktop,
        PendingLeaseCleanup {
            lease_id: lease_id.to_owned(),
            generation,
            reason: "RESUME_ROLLBACK".to_owned(),
            held_inputs,
            disposition: CleanupDisposition::RestorePaused,
            receipt: None,
        },
    );
}

fn defer_resume_cleanup_locked(
    coordinator: &LeaseCoordinator,
    desktop: &dyn DesktopSession,
    state: &mut CoordinatorState,
    lease_id: &str,
    generation: u64,
    reason: &str,
    restored_held: &mut Vec<HeldInput>,
) -> CleanupOutcome {
    if restored_held.is_empty() {
        return CleanupOutcome::NotRequired;
    }
    let restored = std::mem::take(restored_held);
    let job_inputs = if let Some(lease) = state
        .current_lease
        .as_mut()
        .filter(|lease| lease.lease_id == lease_id && lease.generation == generation)
    {
        for held in restored {
            if !lease.held_inputs.contains(&held) {
                lease.held_inputs.push(held);
            }
        }
        lease.resuming = false;
        lease.set_state(LeaseState::Uncertain);
        lease.cleanup = CleanupOutcome::Pending;
        lease.cleanup_in_flight = true;
        lease.release_reason = None;
        lease.pause_snapshot = None;
        lease.paused_held_inputs.clear();
        lease.pending_pause = None;
        if let Some(segment) = &lease.suspended_segment {
            segment.update_receipt(
                &mut state.segment_receipts,
                lease,
                SegmentState::Uncertain,
                CleanupOutcome::Pending,
                None,
            );
        }
        lease.pause_expires_at_us = None;
        lease.reason = Some(reason.to_owned());
        lease.held_inputs.clone()
    } else {
        restored
    };
    coordinator.enqueue_pending_cleanup_locked(
        state,
        desktop,
        PendingLeaseCleanup {
            lease_id: lease_id.to_owned(),
            generation,
            reason: reason.to_owned(),
            held_inputs: job_inputs,
            disposition: CleanupDisposition::Uncertain,
            receipt: None,
        },
    );
    CleanupOutcome::Pending
}

fn queue_pending_lease_cleanup(state: &mut CoordinatorState, job: PendingLeaseCleanup) {
    if let Some(existing) = state.pending_cleanups.iter_mut().find(|queued| {
        queued.lease_id == job.lease_id
            && queued.generation == job.generation
            && queued.disposition == job.disposition
            && queued.receipt == job.receipt
    }) {
        for held in job.held_inputs {
            if !existing.held_inputs.contains(&held) {
                existing.held_inputs.push(held);
            }
        }
        return;
    }
    state.pending_cleanups.push_back(job);
}

fn lease_cleanup_is_scheduled(state: &CoordinatorState, lease: &ActiveLease) -> bool {
    lease.cleanup_in_flight
        || state
            .pending_cleanups
            .iter()
            .any(|job| job.lease_id == lease.lease_id && job.generation == lease.generation)
}

fn begin_current_lease_release_locked(
    state: &mut CoordinatorState,
    reason: &str,
    completed_cleanup: Option<CleanupOutcome>,
) -> (u64, Option<PendingLeaseCleanup>) {
    let mut lease = state.current_lease.take().unwrap();
    lease.cancel_active_probes();
    lease.active_probes.clear();
    lease.in_flight = None;
    lease.resuming = false;
    lease.pause_probing = false;
    lease.release_pending = false;
    lease.release_waiters = 0;
    let unfinished = lease.suspended_segment.take().or_else(|| {
        lease
            .pending_pause
            .take()
            .and_then(|pause| pause.suspended_segment)
    });
    let old_generation = lease.generation;
    lease.release_receipt = unfinished
        .as_ref()
        .filter(|segment| segment.dispatched_count > 0)
        .map(|segment| segment.cleanup_receipt(old_generation))
        .or_else(|| lease.release_receipt.take());
    let held_inputs = lease.held_inputs.clone();
    let cleanup = completed_cleanup.unwrap_or(if held_inputs.is_empty() {
        CleanupOutcome::NotRequired
    } else {
        CleanupOutcome::Pending
    });
    state.generation += 1;
    let new_generation = state.generation;
    lease.generation = new_generation;
    lease.cleanup = cleanup;
    lease.pause_snapshot = None;
    lease.paused_held_inputs.clear();
    lease.pending_pause = None;
    lease.pause_expires_at_us = None;

    if let Some(segment) = unfinished {
        let result = if segment.dispatched_count > 0 {
            let effective_cleanup = if cleanup != CleanupOutcome::NotRequired {
                cleanup
            } else {
                segment.pause_cleanup
            };
            SegmentResult {
                segment_id: segment.segment_id,
                state: SegmentState::Uncertain,
                cleanup: effective_cleanup,
                agent_epoch: lease.agent_epoch.clone(),
                pause_id: None,
            }
        } else {
            SegmentResult {
                segment_id: segment.segment_id,
                state: SegmentState::Rejected,
                cleanup: CleanupOutcome::NotRequired,
                agent_epoch: lease.agent_epoch.clone(),
                pause_id: None,
            }
        };
        if result.validate().is_ok() {
            let _ = state.record_segment_receipt(
                segment.receipt_key,
                SegmentReceipt {
                    lease_id: lease.lease_id.clone(),
                    generation: old_generation,
                    payload_hash: segment.payload_hash,
                    result,
                },
            );
        }
    }

    if held_inputs.is_empty() {
        lease.set_state(LeaseState::Released);
        lease.reason = Some(reason.to_owned());
        lease.release_reason = None;
        lease.cleanup_in_flight = false;
        state.record_historical_lease(&lease);
        (new_generation, None)
    } else {
        lease.set_state(LeaseState::Uncertain);
        lease.reason = Some(
            if cleanup == CleanupOutcome::Failed {
                "INPUT_RELEASE_FAILED"
            } else {
                "INPUT_RELEASE_PENDING"
            }
            .to_owned(),
        );
        lease.release_reason = Some(reason.to_owned());
        lease.cleanup_in_flight = completed_cleanup.is_none();
        let job = lease.cleanup_in_flight.then(|| PendingLeaseCleanup {
            lease_id: lease.lease_id.clone(),
            generation: new_generation,
            reason: reason.to_owned(),
            held_inputs,
            disposition: CleanupDisposition::Release,
            receipt: lease.release_receipt.clone(),
        });
        state.current_lease = Some(lease.clone());
        state.record_historical_lease(&lease);
        (new_generation, job)
    }
}

fn run_native_cleanup(
    state: &Mutex<CoordinatorState>,
    changed: &Condvar,
    desktop: &dyn DesktopSession,
    job: &PendingLeaseCleanup,
) {
    let mut remaining = job.held_inputs.clone();
    let cleanup = catch_unwind(AssertUnwindSafe(|| {
        release_held_inputs(desktop, &mut remaining)
    }))
    .unwrap_or(CleanupOutcome::Failed);
    let mut state = state
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    // A stale generation can still have released real inputs on this desktop.
    state.running_cleanups -= 1;
    state.cleanup_revision = state.cleanup_revision.saturating_add(1);
    complete_pending_lease_cleanup(&mut state, job, cleanup, remaining);
    changed.notify_all();
}

fn complete_pending_lease_cleanup(
    state: &mut CoordinatorState,
    job: &PendingLeaseCleanup,
    cleanup: CleanupOutcome,
    remaining_held_inputs: Vec<HeldInput>,
) {
    let Some(lease) = state
        .current_lease
        .as_mut()
        .filter(|lease| lease.lease_id == job.lease_id && lease.generation == job.generation)
    else {
        return;
    };
    lease.held_inputs = remaining_held_inputs;
    lease.cleanup = cleanup;
    lease.cleanup_in_flight = false;
    if let Some(receipt) = &job.receipt {
        receipt.set_cleanup(&mut state.segment_receipts, &job.lease_id, cleanup);
    }

    if lease.release_pending
        && let Some(reason) = lease.release_reason.take()
    {
        begin_current_lease_release_locked(state, &reason, Some(cleanup));
        return;
    }
    let succeeded = matches!(
        cleanup,
        CleanupOutcome::Succeeded | CleanupOutcome::NotRequired
    );
    match job.disposition {
        CleanupDisposition::FinishPause => {
            settle_pause(lease, &mut state.segment_receipts, cleanup)
        }
        CleanupDisposition::Release if succeeded => {
            lease.set_state(LeaseState::Released);
            lease.reason = lease
                .release_reason
                .take()
                .or_else(|| Some(job.reason.clone()));
            let released = state.current_lease.take().unwrap();
            state.record_historical_lease(&released);
        }
        CleanupDisposition::RestorePaused if succeeded => {
            lease.set_state(LeaseState::Paused);
            if let (Some(segment), Some(snapshot)) =
                (&lease.suspended_segment, &lease.pause_snapshot)
            {
                segment.update_receipt(
                    &mut state.segment_receipts,
                    lease,
                    SegmentState::Paused,
                    segment.pause_cleanup,
                    Some(&snapshot.pause_id),
                );
            }
        }
        disposition => {
            lease.set_state(LeaseState::Uncertain);
            if let Some(segment) = lease.suspended_segment.take() {
                segment.update_receipt(
                    &mut state.segment_receipts,
                    lease,
                    SegmentState::Uncertain,
                    cleanup,
                    None,
                );
            }
            lease.pause_snapshot = None;
            lease.paused_held_inputs.clear();
            lease.pause_expires_at_us = None;
            lease.reason = Some(match disposition {
                CleanupDisposition::Uncertain => job.reason.clone(),
                _ if cleanup == CleanupOutcome::Failed => "INPUT_RELEASE_FAILED".to_owned(),
                _ => "INPUT_RELEASE_PENDING".to_owned(),
            });
        }
    }
}

impl LeaseCoordinator {
    fn enqueue_pending_cleanup_locked(
        &self,
        state: &mut CoordinatorState,
        desktop: &dyn DesktopSession,
        job: PendingLeaseCleanup,
    ) {
        if self
            .spawn_pending_lease_cleanup(state, desktop, job.clone())
            .is_err()
        {
            queue_pending_lease_cleanup(state, job);
        }
        self.wait_cv.notify_all();
    }

    fn revoke_current_lease_locked(
        &self,
        state: &mut CoordinatorState,
        desktop: &dyn DesktopSession,
        reason_str: &str,
    ) -> (u64, CleanupOutcome) {
        if reason_str == "EMERGENCY_LOCKED"
            && let Some(lease) = &state.current_lease
        {
            state.emergency_lease = Some(lease.lease_id.clone());
        }
        if let Some(lease) = state
            .current_lease
            .as_mut()
            .filter(|lease| lease.cleanup_in_flight)
        {
            if lease.release_reason.is_none() {
                lease.release_pending = true;
                lease.release_reason = Some(reason_str.to_owned());
                lease.cancel_active_probes();
                self.wait_cv.notify_all();
            }
            return (state.generation, CleanupOutcome::Pending);
        }
        let (generation, cleanup_job) = begin_current_lease_release_locked(state, reason_str, None);
        if let Some(job) = cleanup_job {
            self.enqueue_pending_cleanup_locked(state, desktop, job);
            (generation, CleanupOutcome::Pending)
        } else {
            (generation, CleanupOutcome::NotRequired)
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn verify_confirmation_grant(
    state: &CoordinatorState,
    workspace_id: &str,
    now_us: u64,
    grant: &str,
    lease_id: &str,
    generation: u64,
    pause_snapshot: &PauseSnapshot,
    resume_plan_hash: &str,
) -> Result<RegisteredConfirmation, PlatformError> {
    if state.consumed_confirmations.contains(grant) {
        return Err(PlatformError::new(
            "RESOURCE_DENIED",
            "恢复确认授权已消耗或无效。",
        ));
    }
    let Some(reg) = state.registered_confirmations.get(grant) else {
        return Err(PlatformError::new(
            "RESOURCE_DENIED",
            "恢复确认授权未登记或无效。",
        ));
    };
    if now_us >= reg.expires_at_us {
        return Err(PlatformError::new(
            "RESOURCE_DENIED",
            "恢复确认授权已超过有效期。",
        ));
    }
    if reg.owner_workspace != workspace_id
        || reg.lease_id != lease_id
        || reg.pause_id != pause_snapshot.pause_id
        || reg.agent_epoch != pause_snapshot.agent_epoch
        || reg.generation != generation
        || reg.checkpoint_hash != pause_snapshot.checkpoint_hash
        || reg.resume_plan_hash != resume_plan_hash
        || reg.restore_target_token != pause_snapshot.input_target_token
    {
        return Err(PlatformError::new(
            "RESOURCE_DENIED",
            "恢复确认授权与检查点或计划不匹配。",
        ));
    }
    if let Some(ref ptr) = reg.pointer_to_restore
        && *ptr != pause_snapshot.pointer
    {
        return Err(PlatformError::new(
            "RESOURCE_DENIED",
            "恢复确认授权的指针目标与检查点不匹配。",
        ));
    }
    Ok(reg.clone())
}

fn apply_action_to_lease_ledger(
    lease: &mut ActiveLease,
    action: &NativeInputAction,
    observed_delta_pointer: Option<Option<PausePoint>>,
) {
    match action {
        NativeInputAction::PointerMovePhysical(pt) => {
            let clamped = PhysicalPoint {
                x: pt.x.clamp(MIN_COORD_I64, MAX_COORD_I64),
                y: pt.y.clamp(MIN_COORD_I64, MAX_COORD_I64),
            };
            lease.physical_pointer = Some(clamped);
            lease.pointer = Some(PausePoint::Physical(clamped));
        }
        NativeInputAction::PointerMoveDisplay(pt) => {
            let mut bounded = pt.clone();
            bounded.x = bounded.x.clamp(0.0, MAX_COORD_F64);
            bounded.y = bounded.y.clamp(0.0, MAX_COORD_F64);
            lease.pointer = Some(PausePoint::Display(bounded));
        }
        NativeInputAction::PointerDelta { .. } => {
            let observed = observed_delta_pointer.flatten();
            lease.physical_pointer = match observed {
                Some(PausePoint::Physical(pt)) => Some(pt),
                _ => None,
            };
            lease.pointer = observed;
        }
        NativeInputAction::PointerButtonDown(button) => {
            let item = HeldInput::Button { button: *button };
            if !lease.held_inputs.contains(&item) {
                lease.held_inputs.push(item);
            }
        }
        NativeInputAction::PointerButtonUp(button) => {
            let item = HeldInput::Button { button: *button };
            lease.held_inputs.retain(|existing| existing != &item);
        }
        NativeInputAction::KeyDown(key) => {
            let item = HeldInput::Key { key: key.clone() };
            if !lease.held_inputs.contains(&item) {
                lease.held_inputs.push(item);
            }
        }
        NativeInputAction::KeyUp(key) => {
            let item = HeldInput::Key { key: key.clone() };
            lease.held_inputs.retain(|existing| existing != &item);
        }
        NativeInputAction::UnicodeText(_) | NativeInputAction::PointerScroll { .. } => {}
    }
}

fn ensure_lease_caller_authorized(
    state: &CoordinatorState,
    lease_id: &str,
    ctx: &SessionContext,
) -> Result<(), PlatformError> {
    if let Some(lease) = state.current_lease.as_ref()
        && lease.lease_id == lease_id
    {
        if lease.owner_workspace != ctx.workspace_id || lease.owner_session != ctx.session_id {
            return Err(PlatformError::new(
                "ACCESS_DENIED",
                "当前连接不是该桌面租约的拥有者。",
            ));
        }
    } else if let Some(hist) = state.historical_leases.get(lease_id)
        && (hist.owner_workspace != ctx.workspace_id || hist.owner_session != ctx.session_id)
    {
        return Err(PlatformError::new(
            "ACCESS_DENIED",
            "当前连接不是该桌面租约的拥有者。",
        ));
    }
    Ok(())
}

fn require_active_owner_lease_mut<'a>(
    state: &'a mut CoordinatorState,
    lease_id: &str,
    generation: u64,
    ctx: &SessionContext,
) -> Result<&'a mut ActiveLease, PlatformError> {
    if let Some(lease) = state.current_lease.as_mut()
        && lease.lease_id == lease_id
    {
        if lease.owner_workspace != ctx.workspace_id || lease.owner_session != ctx.session_id {
            return Err(PlatformError::new(
                "ACCESS_DENIED",
                "当前连接不是该桌面租约的拥有者。",
            ));
        }
        if lease.generation != generation {
            return Err(PlatformError::new(
                "LEASE_EXPIRED",
                "桌面租约代次不匹配或已过期。",
            ));
        }
        return Ok(lease);
    }

    if let Some(hist) = state.historical_leases.get(lease_id)
        && hist.owner_workspace != ctx.workspace_id
    {
        return Err(PlatformError::new(
            "ACCESS_DENIED",
            "无权操作其他工作空间的桌面租约。",
        ));
    }

    Err(PlatformError::new(
        "LEASE_EXPIRED",
        "指定的桌面租约不存在、已释放或已过期。",
    ))
}

fn require_segment_slot<'a>(
    state: &'a mut CoordinatorState,
    lease_id: &str,
    generation: u64,
    ctx: &SessionContext,
) -> Result<&'a ActiveLease, PlatformError> {
    let lease = require_active_owner_lease_mut(state, lease_id, generation, ctx)?;
    if matches!(lease.state, LeaseState::Released | LeaseState::Uncertain) {
        return Err(PlatformError::new(
            "LEASE_EXPIRED",
            "当前租约非活动状态，拒绝派发输入段。",
        ));
    }
    // A pause can win either before admission or while the coordinator is
    // unlocked for target checks and trajectory decoding. The lease still exists.
    if lease.state != LeaseState::Active
        || lease.in_flight.is_some()
        || lease.resuming
        || lease.pause_probing
        || lease.release_pending
        || lease.release_waiters > 0
    {
        return Err(PlatformError::new(
            "DESKTOP_BUSY",
            "当前租约正在执行输入段、暂停、恢复或释放。",
        )
        .with_retry("afterQuery"));
    }
    Ok(lease)
}

// A paused renewal feeds the Engine's resume plan. Bound it by every target,
// including targets other than the one which received the most recent event.
// Both callers have just checked the lease owner under the same state lock.
fn paused_target_limit_ms(state: &CoordinatorState, now_ns: i128) -> Result<u64, PlatformError> {
    let lease = state
        .current_lease
        .as_ref()
        .expect("owner checked under lock");
    let mut limit = LEASE_EXPIRES_IN_MS;
    for token in &lease.targets {
        let bound = state
            .bound_targets
            .get(token)
            .filter(|bound| bound.owner_workspace == lease.owner_workspace)
            .ok_or_else(|| PlatformError::target_lost("暂停目标的原授权不可用。"))?;
        let remaining_ms = bound.expires_at_ns.saturating_sub(now_ns) / 1_000_000;
        if remaining_ms < 1 {
            return Err(PlatformError::target_lost(
                "暂停目标的授权已到期或不足一毫秒。",
            ));
        }
        limit = limit.min(u64::try_from(remaining_ms).unwrap_or(u64::MAX));
    }
    Ok(limit)
}

fn verify_target_expiry_locked(
    state: &CoordinatorState,
    token: &str,
    now_ns: i128,
) -> Result<(), PlatformError> {
    let Some(bound) = state.bound_targets.get(token) else {
        return Err(PlatformError::new(
            "RESOURCE_DENIED",
            format!("目标令牌未绑定：{token}"),
        ));
    };
    if bound.expires_at_ns <= now_ns {
        return Err(PlatformError::target_lost(format!(
            "目标授权已超过有效期：{token}"
        )));
    }
    Ok(())
}

fn collect_acquirable_target_fallbacks_locked(
    state: &CoordinatorState,
    workspace_id: &str,
    targets: &[String],
) -> Result<Vec<(String, String, i128)>, PlatformError> {
    let now_ns = current_utc_nanos();
    let mut fallbacks = Vec::with_capacity(targets.len());
    for token in targets {
        let Some(bound) = state.bound_targets.get(token) else {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                format!("目标令牌未绑定：{token}"),
            ));
        };
        if bound.owner_workspace != workspace_id {
            return Err(PlatformError::new(
                "ACCESS_DENIED",
                "目标令牌不属于当前工作空间。",
            ));
        }
        if matches!(
            bound.descriptor.kind,
            TargetKind::Desktop | TargetKind::Display
        ) && (bound.display_click.is_none() || targets.len() != 1)
        {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "显示目标需要单独的点击授权和输入租约。",
            ));
        }
        let expires_at_ns = bound.expires_at_ns;
        if expires_at_ns <= now_ns {
            return Err(PlatformError::target_lost(format!(
                "目标授权已超过有效期：{token}"
            )));
        }
        fallbacks.push((
            token.clone(),
            bound.descriptor.target_version.clone(),
            expires_at_ns,
        ));
    }
    Ok(fallbacks)
}

fn probe_targets_usable_unlocked(
    desktop: &dyn DesktopSession,
    bound_fallbacks: &[(String, String, i128)],
    probe: &ProbeDeadline,
) -> Result<(), PlatformError> {
    for (token, _, expires_at_ns) in bound_fallbacks {
        if *expires_at_ns <= current_utc_nanos() {
            return Err(PlatformError::target_lost(format!(
                "目标授权已超过有效期：{token}"
            )));
        }
        let status = verify_target_checked(desktop, token, probe)?;
        if matches!(status, TargetStatus::Lost | TargetStatus::Expired) {
            return Err(PlatformError::target_lost(format!(
                "目标已失效或丢失：{token}"
            )));
        }
    }
    check_bound_fallbacks_expiry(bound_fallbacks).map_err(|(err, _)| err)?;
    Ok(())
}

fn probe_acquire_targets_unlocked(
    desktop: &dyn DesktopSession,
    bound_fallbacks: &[(String, String, i128)],
    probe: &ProbeDeadline,
) -> Result<(Option<Vec<TargetState>>, Option<PausePoint>), PlatformError> {
    probe_targets_usable_unlocked(desktop, bound_fallbacks, probe)?;
    let fallback_versions: Vec<(String, String)> = bound_fallbacks
        .iter()
        .map(|(token, version, _)| (token.clone(), version.clone()))
        .collect();
    let baseline_targets =
        build_target_states_from_fallbacks(&fallback_versions, desktop, probe).ok();
    let initial_pointer = query_pointer_position(desktop, probe).ok();
    check_bound_fallbacks_expiry(bound_fallbacks).map_err(|(err, _)| err)?;
    Ok((baseline_targets, initial_pointer))
}

fn probe_resume_targets_unlocked(
    desktop: &dyn DesktopSession,
    bound_fallbacks: &[(String, String, i128)],
    probe: &ProbeDeadline,
) -> Result<Vec<TargetState>, PlatformError> {
    probe_targets_usable_unlocked(desktop, bound_fallbacks, probe)?;
    let fallback_versions: Vec<(String, String)> = bound_fallbacks
        .iter()
        .map(|(token, version, _)| (token.clone(), version.clone()))
        .collect();
    let current_targets = build_target_states_from_fallbacks(&fallback_versions, desktop, probe)?;
    check_bound_fallbacks_expiry(bound_fallbacks).map_err(|(err, _)| err)?;
    Ok(current_targets)
}

fn selection_topology(
    desktop: &dyn DesktopSession,
    kind: TargetKind,
    scope: Option<&DisplaySelection>,
    probe: &ProbeDeadline,
) -> Result<Option<DisplayTopology>, PlatformError> {
    if kind != TargetKind::Desktop && scope.is_none() {
        // Older pickers can bind a display without reporting its topology.
        return Ok(None);
    }
    let mut topology = desktop.topology_with_deadline(probe)?;
    topology.validate()?;
    if let Some(original) = scope
        && original.topology.as_ref() != &topology
    {
        return Err(PlatformError::new(
            "DISPLAY_TOPOLOGY_CHANGED",
            "显示拓扑在选择后发生了变化，请重新选择。",
        ));
    }
    let display_id = scope.and_then(|s| s.display_id.as_deref());
    match (kind, display_id, &mut topology) {
        (TargetKind::Desktop, None, DisplayTopology::Physical(_)) => {}
        (TargetKind::Desktop, None, DisplayTopology::DisplayLocal(t))
            if t.coverage == LocalTopologyCoverage::All => {}
        (TargetKind::Display, Some(id), DisplayTopology::DisplayLocal(t)) => {
            t.displays.retain(|display| display.display_id == id);
            if t.displays.is_empty() {
                return Err(PlatformError::target_lost("所选显示区域已不可用。"));
            }
            t.coverage = LocalTopologyCoverage::Selected;
        }
        _ => {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "显示拓扑与所选范围不符。",
            ));
        }
    }
    Ok(Some(topology))
}

fn bind_target_selection(
    desktop: &dyn DesktopSession,
    selection_grant: &str,
    probe: &ProbeDeadline,
) -> Result<(TargetDescriptor, Option<DisplaySelection>, bool), PlatformError> {
    match desktop
        .targets()
        .bind_selection_with_display(selection_grant, probe)
    {
        Ok((desc, scope)) => Ok((desc, scope, false)),
        #[cfg(feature = "test-authority")]
        Err(err)
            if err.code == "CAPABILITY_NOT_IMPLEMENTED"
                && selection_grant.starts_with("test-grant-") =>
        {
            let suffix = &selection_grant["test-grant-".len()..];
            if suffix.is_empty() {
                return Err(PlatformError::invalid_argument(
                    "测试目标授权标识后缀不能为空。",
                ));
            }
            let (kind, display_suffix) = if let Some(rest) = suffix.strip_prefix("desktop-") {
                (TargetKind::Desktop, rest)
            } else if let Some(rest) = suffix.strip_prefix("display-") {
                (TargetKind::Display, rest)
            } else if let Some(rest) = suffix.strip_prefix("region-") {
                (TargetKind::Region, rest)
            } else {
                (TargetKind::Window, suffix)
            };
            if display_suffix.is_empty() {
                return Err(PlatformError::invalid_argument(
                    "测试目标令牌后缀不能为空。",
                ));
            }
            // Preserve the full suffix in TargetToken so distinct kinds/grants cannot collide.
            Ok((
                TargetDescriptor {
                    token: TargetToken(format!("target-{suffix}")),
                    display_name: format!("Test Target ({display_suffix})"),
                    kind,
                    target_version: "1".to_owned(),
                    expires_at: "2099-01-01T00:00:00Z".to_owned(),
                },
                None,
                true,
            ))
        }
        Err(err) => Err(err),
    }
}

fn verify_target_checked(
    desktop: &dyn DesktopSession,
    target_token: &str,
    probe: &ProbeDeadline,
) -> Result<TargetStatus, PlatformError> {
    let token = TargetToken(target_token.to_owned());
    match desktop.targets().verify_target_with_deadline(&token, probe) {
        Ok(status) => Ok(status),
        #[cfg(feature = "test-authority")]
        Err(err) if err.code == "CAPABILITY_NOT_IMPLEMENTED" => Ok(TargetStatus::Active),
        Err(err) => Err(err),
    }
}

fn focus_target_checked(
    desktop: &dyn DesktopSession,
    target_token: &str,
) -> Result<(), PlatformError> {
    let token = TargetToken(target_token.to_owned());
    match desktop.targets().focus_target(&token) {
        Ok(()) => Ok(()),
        #[cfg(feature = "test-authority")]
        Err(err) if err.code == "CAPABILITY_NOT_IMPLEMENTED" => Ok(()),
        Err(err) => Err(err),
    }
}

fn submit_native_action(
    desktop: &dyn DesktopSession,
    target_token: &str,
    action: &NativeInputAction,
) -> Result<SubmissionOutcome, PlatformError> {
    let token = TargetToken(target_token.to_owned());
    let submission = catch_unwind(AssertUnwindSafe(|| {
        desktop.emitter().submit_event(&token, action)
    }))
    .unwrap_or(Ok(SubmissionOutcome::Uncertain));
    match submission {
        Ok(outcome) => Ok(outcome),
        // The signed integration fixture exercises uncertain effects through the
        // normal takeover RPC while the platform's native emitter is unimplemented.
        #[cfg(feature = "test-authority")]
        Err(err)
            if err.code == "CAPABILITY_NOT_IMPLEMENTED"
                && matches!(
                    target_token,
                    "target-win-takeover-uncertain"
                        | "target-x11-takeover-uncertain"
                        | "target-takeover-uncertain"
                ) =>
        {
            Ok(SubmissionOutcome::Uncertain)
        }
        #[cfg(feature = "test-authority")]
        Err(err) if err.code == "CAPABILITY_NOT_IMPLEMENTED" => Ok(SubmissionOutcome::Submitted),
        Err(err) => Err(err),
    }
}

fn release_held_inputs(
    desktop: &dyn DesktopSession,
    held_inputs: &mut Vec<HeldInput>,
) -> CleanupOutcome {
    if held_inputs.is_empty() {
        return CleanupOutcome::NotRequired;
    }
    let snapshot = held_inputs.clone();
    let outcome = match desktop.emitter().release_held(&snapshot) {
        Ok(res) => res,
        #[cfg(feature = "test-authority")]
        Err(err) if err.code == "CAPABILITY_NOT_IMPLEMENTED" => CleanupOutcome::Succeeded,
        Err(_) => CleanupOutcome::Failed,
    };
    if matches!(
        outcome,
        CleanupOutcome::Succeeded | CleanupOutcome::NotRequired
    ) {
        held_inputs.clear();
    }
    outcome
}

fn validate_identifier(value: &str, field: &str) -> Result<(), PlatformError> {
    let count = value.chars().count();
    if !(1..=256).contains(&count) || value.contains('\0') {
        return Err(PlatformError::invalid_argument(format!(
            "字段 {field} 必须为 1..=256 个字符且不含空字符。"
        )));
    }
    Ok(())
}

fn require_non_empty_string(
    params: &Map<String, Value>,
    field: &str,
) -> Result<String, PlatformError> {
    let Some(val) = params.get(field).and_then(Value::as_str) else {
        return Err(PlatformError::invalid_argument(format!(
            "字段 {field} 必须为非空字符串。"
        )));
    };
    validate_identifier(val, field)?;
    Ok(val.to_owned())
}

fn require_sha256_hex(params: &Map<String, Value>, field: &str) -> Result<String, PlatformError> {
    let Some(val) = params.get(field).and_then(Value::as_str) else {
        return Err(PlatformError::invalid_argument(format!(
            "字段 {field} 必须为 64 位小写十六进制字符串。"
        )));
    };
    if val.len() != 64
        || !val
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(PlatformError::invalid_argument(format!(
            "字段 {field} 必须为 64 位小写十六进制字符串。"
        )));
    }
    Ok(val.to_owned())
}

fn require_u64_in_range(
    params: &Map<String, Value>,
    field: &str,
    min: u64,
    max: u64,
) -> Result<u64, PlatformError> {
    let Some(val) = params.get(field).and_then(Value::as_u64) else {
        return Err(PlatformError::invalid_argument(format!(
            "字段 {field} 必须为 {min}..={max} 范围内的整数。"
        )));
    };
    if !(min..=max).contains(&val) {
        return Err(PlatformError::invalid_argument(format!(
            "字段 {field} 超出允许范围 {min}..={max}。"
        )));
    }
    Ok(val)
}

fn current_utc_nanos() -> i128 {
    match SystemTime::now().duration_since(UNIX_EPOCH) {
        Ok(duration) => duration.as_nanos() as i128,
        Err(before_epoch) => -(before_epoch.duration().as_nanos() as i128),
    }
}

fn current_utc_secs() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| i64::try_from(d.as_secs()).unwrap_or(1_761_955_200))
        .unwrap_or(1_761_955_200)
}

fn current_and_expiry_utc_timestamps(ttl_secs: i64) -> (String, String) {
    let now_secs = current_utc_secs();
    let exp_secs = now_secs.saturating_add(ttl_secs.max(1));
    (
        format_utc_timestamp(now_secs),
        format_utc_timestamp(exp_secs),
    )
}

#[cfg(test)]
mod tests {
    use std::fs;
    use std::path::PathBuf;
    use std::sync::Arc;

    use deskweave_platform_api::{
        AtomicInputEvent, BackendKind, CapabilitySnapshot, DesktopSession, DisplayTopology,
        EmergencyState, FakeDesktopSession, FeatureSet, FeatureStatus, LeaseState,
        NativeInputAction, PlatformArch, PlatformOs, SegmentState, TargetDescriptor, TargetKind,
        TargetToken, TopologyCoverage, TrajectoryVersion, compute_segment_payload_hash,
    };
    use serde_json::{Map, Value, json};

    use super::*;

    fn to_obj(val: Value) -> Map<String, Value> {
        match val {
            Value::Object(map) => map,
            _ => panic!("expected json object"),
        }
    }

    fn fake_desktop() -> Arc<FakeDesktopSession> {
        let topo_path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../examples/platform/macos-topology.json");
        let topology: DisplayTopology =
            serde_json::from_slice(&fs::read(topo_path).unwrap()).unwrap();
        let caps = CapabilitySnapshot {
            os: PlatformOs::Macos,
            arch: PlatformArch::Arm64,
            backend: BackendKind::MacosQuartz,
            backend_version: "0.1.0".to_owned(),
            generation: 1,
            topology_version: Some(topology.version()),
            topology_coverage: TopologyCoverage::All,
            trajectory_versions: vec![TrajectoryVersion::V1_0, TrajectoryVersion::V1_1],
            features: FeatureSet::all(FeatureStatus::available()),
        };
        Arc::new(FakeDesktopSession::new(caps, Ok(topology)))
    }

    #[test]
    fn selection_only_picker_rejects_unknown_grants_reuse_and_input() {
        let topology = fake_desktop().topology().unwrap();
        let picker = crate::platform::fake_desktop(Ok(topology.clone()));
        let leases = LeaseCoordinator::new();
        let ctx = SessionContext {
            agent_epoch: "a".repeat(64),
            session_id: "1".repeat(32),
            workspace_id: "ws-1".to_owned(),
        };
        let bind = |grant: &str| {
            leases.handle_target_bind(
                &to_obj(json!({"selectionGrant": grant})),
                &ctx,
                picker.as_ref(),
            )
        };
        for grant in [
            "unknown",
            "test-grant-win-a",
            "topology-grant-display-other",
            "click-grant-display-left",
            "click-grant-desktop",
        ] {
            assert_eq!(bind(grant).unwrap_err().code, "RESOURCE_DENIED");
        }
        let result = bind("topology-grant-display-left").unwrap();
        assert_eq!(result.kind, TargetKind::Display);
        assert_eq!(
            bind("topology-grant-display-left").unwrap_err().code,
            "RESOURCE_DENIED"
        );
        let desktop = bind("topology-grant-desktop").unwrap();
        assert_eq!(desktop.topology, Some(topology));
        for token in [result.target_token, desktop.target_token] {
            let error = leases
                .handle_lease_acquire(
                    &to_obj(json!({"runId":"run-1","targets":[token],"waitMs":0})),
                    &ctx,
                    picker.as_ref(),
                    || false,
                    5000,
                )
                .unwrap_err();
            assert_eq!(error.code, "RESOURCE_DENIED");
        }
    }

    #[test]
    fn display_click_emits_only_the_selected_point_and_replays_the_original_receipt() {
        use deskweave_platform_api::{DisplayPoint, PointerButton};

        for (grant, display, x, y) in [
            ("click-grant-desktop", "left", 0.0, 0.0),
            ("click-grant-display-left", "left", 1919.75, 1079.5),
            ("click-grant-display-main", "main", 3023.5, 1963.25),
        ] {
            let fixture = DisplayClickFixture::bind(grant);
            let lease = fixture.acquire().unwrap();
            let op = display_click(display, x, y);
            let submit = fixture.segment(&lease, &op);
            let result = fixture.submit(&submit).unwrap();
            assert_eq!(result.state, SegmentState::Sent);
            assert_eq!(fixture.submit(&submit).unwrap(), result);
            let mut status = submit;
            status.remove("operation");
            status.remove("targetToken");
            assert_eq!(
                fixture
                    .leases
                    .handle_segment_status(&status, &fixture.ctx, fixture.desktop.as_ref())
                    .unwrap(),
                result
            );
            let token = TargetToken(fixture.token);
            assert_eq!(
                fixture.desktop.submitted_actions(),
                [
                    (
                        token.clone(),
                        NativeInputAction::PointerMoveDisplay(DisplayPoint {
                            display_id: display.into(),
                            x,
                            y,
                        })
                    ),
                    (
                        token.clone(),
                        NativeInputAction::PointerButtonDown(PointerButton::Left)
                    ),
                    (
                        token,
                        NativeInputAction::PointerButtonUp(PointerButton::Left)
                    ),
                ]
            );
        }
    }

    struct DisplayClickFixture {
        desktop: Arc<FakeDesktopSession>,
        leases: LeaseCoordinator,
        ctx: SessionContext,
        token: String,
    }

    impl DisplayClickFixture {
        fn bind(grant: &str) -> Self {
            Self::with_topology(grant, fake_desktop().topology().unwrap())
        }

        fn with_topology(grant: &str, topology: DisplayTopology) -> Self {
            let desktop = crate::platform::fake_display_picker(Ok(topology), true);
            let leases = LeaseCoordinator::new();
            leases.attach_desktop(desktop.clone());
            let ctx = SessionContext {
                agent_epoch: "a".repeat(64),
                session_id: "1".repeat(32),
                workspace_id: "ws-1".into(),
            };
            let bound = leases
                .handle_target_bind(
                    &to_obj(json!({"selectionGrant": grant})),
                    &ctx,
                    desktop.as_ref(),
                )
                .unwrap();
            Self {
                desktop,
                leases,
                ctx,
                token: bound.target_token,
            }
        }

        fn acquire(&self) -> Result<LeaseAcquireResult, PlatformError> {
            self.leases.handle_lease_acquire(
                &to_obj(json!({"runId": "run", "targets": [self.token], "waitMs": 0})),
                &self.ctx,
                self.desktop.as_ref(),
                || false,
                5000,
            )
        }

        fn segment(&self, lease: &LeaseAcquireResult, operation: &Value) -> Map<String, Value> {
            to_obj(json!({
                "leaseId": lease.lease_id, "generation": lease.generation, "targetToken": self.token,
                "segmentId": "click", "operation": operation,
                "payloadHash": compute_segment_payload_hash(&self.token, operation, None).unwrap(),
            }))
        }

        fn submit(&self, params: &Map<String, Value>) -> Result<SegmentResult, PlatformError> {
            self.leases
                .handle_segment_submit(params, &self.ctx, self.desktop.as_ref(), 5000)
        }

        fn refused(&self, lease: &LeaseAcquireResult, operation: &Value, code: &str) {
            let err = self
                .leases
                .handle_segment_submit_with_deadline(
                    &self.segment(lease, operation),
                    &self.ctx,
                    self.desktop.as_ref(),
                    Instant::now() + Duration::from_secs(5),
                    None,
                    None,
                )
                .unwrap_err();
            assert_eq!(err.error.code, code);
            assert!(err.not_admitted);
            assert!(self.desktop.submitted_actions().is_empty());
        }
    }

    fn display_click(display: &str, x: f64, y: f64) -> Value {
        json!({
            "id": "click", "title": "点击", "action": "pointer.click", "on": {},
            "params": {"target": "main", "button": "left", "clicks": 1, "intervalMs": 0,
                "pressDurationMs": 0, "position": {
                    "kind": "point", "space": "displayPixels", "displayId": display, "x": x, "y": y
                }
            }
        })
    }

    #[test]
    fn display_click_rejects_unregistered_grants_other_actions_and_out_of_scope_points() {
        let fixture = DisplayClickFixture::bind("click-grant-display-left");
        for grant in [
            "click-grant-display-left",
            "click-grant-display-other",
            "topology-grant-display-left",
            "test-grant-win-a",
            "test-grant-display-main",
        ] {
            let err = fixture
                .leases
                .handle_target_bind(
                    &to_obj(json!({"selectionGrant":grant})),
                    &fixture.ctx,
                    fixture.desktop.as_ref(),
                )
                .unwrap_err();
            assert_eq!(err.code, "RESOURCE_DENIED");
        }
        let second = fixture
            .leases
            .handle_target_bind(
                &to_obj(json!({"selectionGrant": "click-grant-desktop"})),
                &fixture.ctx,
                fixture.desktop.as_ref(),
            )
            .unwrap();
        let mixed = fixture.leases.handle_lease_acquire(
            &to_obj(json!({"runId":"mixed","waitMs":0,"targets":[fixture.token, second.target_token]})),
            &fixture.ctx, fixture.desktop.as_ref(), || false, 5000,
        ).unwrap_err();
        assert_eq!(mixed.code, "RESOURCE_DENIED");
        fixture.desktop.set_hotkey_ready(false);
        assert_eq!(fixture.acquire().unwrap_err().code, "RESOURCE_DENIED");
        fixture.desktop.set_hotkey_ready(true);
        assert_eq!(fixture.acquire().unwrap_err().code, "RESOURCE_DENIED");
        assert!(fixture.desktop.submitted_actions().is_empty());

        let fixture = DisplayClickFixture::bind("click-grant-display-left");
        let lease = fixture.acquire().unwrap();
        let point = display_click("left", 10.0, 20.0)["params"]["position"].clone();
        for (action, params) in [
            ("keyboard.down", json!({"target": "main", "key": "KeyA"})),
            (
                "pointer.move",
                json!({"target":"main","position": point,"durationMs":0}),
            ),
            (
                "pointer.drag",
                json!({"target":"main","from":point,"to":point,"button":"left","durationMs":0}),
            ),
            (
                "input.trajectory",
                json!({"target":"main","trajectory":"track"}),
            ),
        ] {
            let op =
                json!({"id":"other","title":"其他操作","action":action,"params":params,"on":{}});
            fixture.refused(&lease, &op, "RESOURCE_DENIED");
        }
        for display in ["main", "missing"] {
            fixture.refused(&lease, &display_click(display, 0.0, 0.0), "RESOURCE_DENIED");
        }
        for (x, y) in [(1920.0, 0.0), (0.0, 1080.0), (-1.0, 0.0), (0.0, -0.01)] {
            fixture.refused(&lease, &display_click("left", x, y), "INVALID_ARGUMENT");
        }
        let mut physical = display_click("left", 10.0, 20.0);
        physical["params"]["position"] =
            json!({"kind":"point","space":"desktopPhysical","x":1,"y":2});
        fixture.refused(&lease, &physical, "INVALID_ARGUMENT");
        fixture
            .desktop
            .set_target_status(&fixture.token, TargetStatus::Expired);
        fixture.refused(&lease, &display_click("left", 10.0, 20.0), "TARGET_LOST");
    }

    #[test]
    fn display_click_rejects_missing_native_mapping_and_expired_binding() {
        let DisplayTopology::DisplayLocal(mut local) = fake_desktop().topology().unwrap() else {
            panic!("expected a local topology");
        };
        local
            .displays
            .iter_mut()
            .find(|d| d.display_id == "left")
            .unwrap()
            .pixel_to_native = None;
        let fixture = DisplayClickFixture::with_topology(
            "click-grant-desktop",
            DisplayTopology::DisplayLocal(local),
        );
        let lease = fixture.acquire().unwrap();
        fixture.refused(&lease, &display_click("left", 10.0, 0.0), "RESOURCE_DENIED");
        fixture
            .leases
            .state
            .lock()
            .unwrap()
            .bound_targets
            .get_mut(&fixture.token)
            .unwrap()
            .expires_at_ns = current_utc_nanos();
        fixture.refused(&lease, &display_click("main", 0.0, 0.0), "TARGET_LOST");
    }

    #[test]
    fn display_click_checks_full_topology_before_lease_admission_and_dispatch() {
        let fixture = DisplayClickFixture::bind("click-grant-display-left");
        let desktop = &fixture.desktop;
        let original = desktop.topology().unwrap();
        let DisplayTopology::DisplayLocal(mut changed) = original.clone() else {
            panic!("expected a local topology");
        };
        // An unselected output changed without a version bump.
        changed.displays.retain(|d| d.display_id != "main");
        let drift = DisplayTopology::DisplayLocal(changed);
        desktop.set_topology(Ok(drift.clone()));
        assert_eq!(
            fixture.acquire().unwrap_err().code,
            "DISPLAY_TOPOLOGY_CHANGED"
        );
        desktop.set_topology(Ok(original.clone()));
        assert_eq!(
            fixture.acquire().unwrap_err().code,
            "DISPLAY_TOPOLOGY_CHANGED"
        );

        let fixture = DisplayClickFixture::bind("click-grant-display-left");
        let desktop = &fixture.desktop;
        let lease = fixture.acquire().unwrap();
        let op = display_click("left", 0.0, 0.0);
        let caps = desktop.capabilities();
        let mut revoked = caps.clone();
        revoked.features.input_pointer_absolute = FeatureStatus::unimplemented();
        desktop.set_capabilities(revoked);
        fixture.refused(&lease, &op, "RESOURCE_DENIED");
        desktop.set_capabilities(caps);
        desktop.set_topology(Ok(drift.clone()));
        fixture.refused(&lease, &op, "DISPLAY_TOPOLOGY_CHANGED");
        desktop.set_topology(Ok(original));
        fixture.refused(&lease, &op, "DISPLAY_TOPOLOGY_CHANGED");

        let fixture = DisplayClickFixture::bind("click-grant-display-left");
        let desktop = &fixture.desktop;
        let lease = fixture.acquire().unwrap();
        let late = desktop.clone();
        fixture
            .leases
            .set_after_expand_hook(move || late.set_topology(Ok(drift)));
        assert_eq!(
            fixture
                .submit(&fixture.segment(&lease, &op))
                .unwrap_err()
                .code,
            "DISPLAY_TOPOLOGY_CHANGED"
        );
        assert!(desktop.submitted_actions().is_empty());
    }

    #[test]
    fn selection_topology_restricts_the_picker_to_its_original_display() {
        let desktop = fake_desktop();
        let probe = ProbeDeadline::new(None, None);
        let original = desktop.topology().unwrap();
        let picker = crate::platform::fake_desktop(Ok(original.clone()));
        let (_, scope) = picker
            .targets()
            .bind_selection_with_display("topology-grant-display-left", &probe)
            .unwrap();
        let DisplayTopology::DisplayLocal(mut local) = original else {
            panic!("expected a local topology");
        };
        let read = || {
            selection_topology(
                desktop.as_ref(),
                TargetKind::Display,
                scope.as_ref(),
                &probe,
            )
        };
        let mut changed = local.clone();
        changed.version += 1;
        local.displays.retain(|d| d.display_id == "left");
        local.coverage = LocalTopologyCoverage::Selected;
        let subset = DisplayTopology::DisplayLocal(local);
        assert_eq!(read().unwrap(), Some(subset.clone()));
        desktop.set_topology(Ok(DisplayTopology::DisplayLocal(changed)));
        assert_eq!(read().unwrap_err().code, "DISPLAY_TOPOLOGY_CHANGED");
        desktop.set_topology(Ok(subset));
        assert_eq!(read().unwrap_err().code, "DISPLAY_TOPOLOGY_CHANGED");
        assert_eq!(
            selection_topology(desktop.as_ref(), TargetKind::Desktop, None, &probe)
                .unwrap_err()
                .code,
            "RESOURCE_DENIED"
        );
    }

    fn assert_probe_publication_order(panic_in_probe: bool) {
        use std::sync::mpsc;

        let executor = ProbeExecutor::with_limit(1);
        let desktop = fake_desktop();
        let bound = Duration::from_secs(5);
        let (step_tx, step_rx) = mpsc::channel();
        let (proceed, gate) = mpsc::channel();
        let (returned, response) = mpsc::channel();

        // Hold the pool mutex across the end of the probe. The caller polls
        // independently of notification, but must not observe completion yet.
        let outcome = std::thread::scope(|scope| {
            let executor = &executor;
            let target = desktop.clone();
            scope.spawn(move || {
                let deadline = Instant::now() + Duration::from_secs(1);
                let probe = ProbeDeadline::new(Some(deadline), None);
                let result = executor.run(target, probe, move |_, budget| {
                    step_tx.send(budget.check()).unwrap();
                    gate.recv_timeout(bound).unwrap();
                    step_tx.send(budget.check()).unwrap();
                    assert!(!panic_in_probe, "synthetic probe panic");
                });
                returned.send(result).unwrap();
            });
            step_rx.recv_timeout(bound).unwrap().unwrap();
            let state = executor.pool.0.lock().unwrap();
            assert_eq!(state.busy_workers, 1);
            proceed.send(()).unwrap();
            step_rx.recv_timeout(bound).unwrap().unwrap();
            let outcome = response.recv_timeout(bound);
            drop(state);
            outcome.unwrap()
        });
        assert_eq!(outcome.unwrap_err().code, "DEADLINE_EXCEEDED");

        // The timed-out caller did not own the slot. Let the worker return it,
        // then verify that a fresh result leaves capacity immediately reusable.
        let (lock, changed) = &*executor.pool;
        let (state, _) = changed
            .wait_timeout_while(lock.lock().unwrap(), bound, |state| state.busy_workers != 0)
            .unwrap();
        assert_eq!(state.busy_workers, 0);
        drop(state);
        let next = ProbeDeadline::new(Some(Instant::now() + bound), None);
        let result = executor.run(desktop, next, move |_, _| {
            assert!(!panic_in_probe, "synthetic probe panic");
            42
        });
        if panic_in_probe {
            assert_eq!(result.unwrap_err().code, "INTERNAL_ERROR");
        } else {
            assert_eq!(result.unwrap(), 42);
        }
        assert_eq!(executor.busy_workers(), 0);
        let _next_slot = executor.reserve_slot().unwrap();
    }

    #[test]
    fn probe_slot_is_released_before_publishing_success() {
        assert_probe_publication_order(false);
    }

    #[test]
    fn probe_slot_is_released_before_publishing_worker_failure() {
        assert_probe_publication_order(true);
    }

    fn synthetic_window_lease(
        session_id: &str,
        workspace_id: &str,
        run_id: &str,
        policy: Option<&str>,
    ) -> (
        Arc<FakeDesktopSession>,
        LeaseCoordinator,
        SessionContext,
        LeaseAcquireResult,
    ) {
        let fake = fake_desktop();
        fake.register_grant(
            "grant-a",
            TargetDescriptor {
                token: TargetToken("target-a".to_owned()),
                display_name: "Target A".to_owned(),
                kind: TargetKind::Window,
                target_version: "1".to_owned(),
                expires_at: "2099-01-01T00:00:00Z".to_owned(),
            },
        );

        let leases = LeaseCoordinator::new();
        let ctx = SessionContext {
            agent_epoch: "a".repeat(64),
            session_id: session_id.to_owned(),
            workspace_id: workspace_id.to_owned(),
        };
        leases
            .handle_target_bind(
                &to_obj(json!({"selectionGrant": "grant-a"})),
                &ctx,
                fake.as_ref(),
            )
            .unwrap();
        let mut request = to_obj(json!({"runId": run_id, "targets": ["target-a"], "waitMs": 0}));
        if let Some(policy) = policy {
            request.insert("interruptPolicy".to_owned(), json!(policy));
        }
        let acq = leases
            .handle_lease_acquire(&request, &ctx, fake.as_ref(), || false, 5000)
            .unwrap();
        (fake, leases, ctx, acq)
    }

    #[test]
    fn ordinary_input_obeys_the_lease_policy_at_dispatch_and_between_segments() {
        for policy in [None, Some("pause"), Some("ignore")] {
            let (fake, leases, ctx, acq) = synthetic_window_lease("session", "ws", "run", policy);
            leases.attach_desktop(fake.clone());
            let desktop = fake.as_ref();
            let op = json!({
                "id": "press", "title": "按住", "action": "keyboard.down",
                "params": {"target": "main", "key": "KeyA"}, "on": {}
            });
            let payload = compute_segment_payload_hash("target-a", &op, None).unwrap();
            let submit = to_obj(json!({
                "leaseId": acq.lease_id, "generation": acq.generation, "targetToken": "target-a",
                "segmentId": "segment", "payloadHash": payload, "operation": op
            }));
            fake.signal_ordinary_input();
            let result = leases
                .handle_segment_submit(&submit, &ctx, desktop, 5000)
                .unwrap();
            if policy == Some("ignore") {
                assert_eq!(result.state, SegmentState::Sent);
            } else {
                assert_eq!(result.state, SegmentState::Paused);
                assert!(fake.submitted_actions().is_empty());
                let pause = query_lease(&leases, desktop, &ctx, &acq.lease_id).unwrap();
                let snapshot = pause.pause_snapshot.unwrap();
                assert_eq!(snapshot.cursor.unwrap().next_event_index, 0);
                // Activity while already paused must not cancel a subsequent resume.
                fake.signal_ordinary_input();
                leases
                    .handle_lease_resume(
                        &to_obj(json!({
                            "leaseId": acq.lease_id, "generation": acq.generation,
                            "pauseId": snapshot.pause_id, "resumeAttemptId": "continue",
                            "resumePlanHash": "b".repeat(64)
                        })),
                        &ctx,
                        desktop,
                        5000,
                    )
                    .unwrap();
            }
            assert_eq!(fake.submitted_actions().len(), 1);
            fake.signal_ordinary_input();
            let stop = StopSignal::new().unwrap();
            let state = leases.state.lock().unwrap();
            drop(leases.pause_on_ordinary_input(state, desktop, &stop));
            if policy == Some("ignore") {
                assert_eq!(
                    query_lease(&leases, desktop, &ctx, &acq.lease_id)
                        .unwrap()
                        .state,
                    LeaseState::Active
                );
                // Explicit controls remain effective even in ignore mode.
                leases
                    .handle_lease_pause(
                        &to_obj(json!({
                            "leaseId": acq.lease_id, "generation": acq.generation
                        })),
                        &ctx,
                        desktop,
                        5000,
                    )
                    .unwrap();
            }
            let paused = query_lease(&leases, desktop, &ctx, &acq.lease_id).unwrap();
            assert_eq!(paused.state, LeaseState::Paused);
            assert_eq!(paused.cleanup, CleanupOutcome::Succeeded);
            assert_eq!(paused.pause_snapshot.unwrap().held_inputs.len(), 1);
            assert_eq!(fake.released_batches().len(), 1);
        }
    }

    fn setup_synthetic_segment_run(
        session_id: &str,
        workspace_id: &str,
        run_id: &str,
        segment_id: &str,
        delay_before_us: u64,
        lease_state: LeaseState,
        pause_requested: bool,
    ) -> (
        Arc<FakeDesktopSession>,
        LeaseCoordinator,
        SessionContext,
        LeaseAcquireResult,
        (String, String),
        SegmentRun,
    ) {
        let (fake, leases, ctx, acq) =
            synthetic_window_lease(session_id, workspace_id, run_id, None);
        let op = json!({
            "id": format!("op-{segment_id}"),
            "title": "合成输入段",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "KeyA"},
            "on": {}
        });
        let payload_hash = compute_segment_payload_hash("target-a", &op, None).unwrap();
        let receipt_key = (ctx.workspace_id.clone(), segment_id.to_owned());

        let run = {
            let mut state = leases.state.lock().unwrap();
            let lease = state.current_lease.as_mut().unwrap();
            assert!(lease.held_inputs.is_empty());
            lease.set_state(lease_state);
            lease.in_flight = Some(InFlightSegment {
                target_token: "target-a".to_owned(),
                pause_requested,
                drift_pause_reason: None,
            });
            let tv = fake
                .targets()
                .target_version(&TargetToken("target-a".to_owned()))
                .unwrap()
                .unwrap();
            let topov = fake.topology().unwrap().version().to_string();
            let running_res = SegmentResult {
                segment_id: segment_id.to_owned(),
                state: SegmentState::Running,
                cleanup: CleanupOutcome::NotRequired,
                agent_epoch: ctx.agent_epoch.clone(),
                pause_id: None,
            };
            state
                .record_segment_receipt(
                    receipt_key.clone(),
                    SegmentReceipt {
                        lease_id: acq.lease_id.clone(),
                        generation: acq.generation,
                        payload_hash: payload_hash.clone(),
                        result: running_res,
                    },
                )
                .unwrap();
            SegmentRun {
                lease_id: acq.lease_id.clone(),
                generation: acq.generation,
                receipt_key: receipt_key.clone(),
                segment_id: segment_id.to_owned(),
                payload_hash,
                target_token: "target-a".to_owned(),
                admission_targets: vec![TargetState {
                    target_token: "target-a".to_owned(),
                    target_version: tv.clone(),
                    topology_version: topov.clone(),
                }],
                expected_target_version: tv,
                expected_topology_version: topov,
                events: vec![AtomicInputEvent {
                    delay_before_us,
                    action: NativeInputAction::KeyDown("KeyA".to_owned()),
                }],
                start_index: 0,
                first_delay_override: None,
                prior_active_elapsed_us: 0,
                original_duration_us: (delay_before_us > 0).then_some(delay_before_us),
                prior_cumulative_shift_us: 0,
                dispatched_count: 0,
                fresh_submit: true,
                probe_cancel: None,
            }
        };

        (fake, leases, ctx, acq, receipt_key, run)
    }

    #[test]
    fn emergency_takeover_rejects_expired_or_closed_requests_before_inspecting_leases() {
        let (desktop, _, ctx, ..) = setup_synthetic_segment_run(
            "session",
            "workspace",
            "takeover",
            "expired",
            0,
            LeaseState::Uncertain,
            false,
        );
        let coordinator = LeaseCoordinator::new();
        let unlock = |deadline, closed| {
            coordinator
                .handle_emergency_unlock(
                    EmergencyUnlock {
                        action: EmergencyAction::CompleteTakeover,
                        expected_generation: 0,
                        grant: "grant",
                        origin: EmergencyConfirmationOrigin {
                            agent_epoch: ctx.agent_epoch.clone(),
                            session_id: ctx.session_id.clone(),
                            workspace_id: ctx.workspace_id.clone(),
                            window_id: "window".into(),
                            client_id: "client".into(),
                        },
                    },
                    desktop.as_ref(),
                    &|| closed,
                    deadline,
                )
                .unwrap_err()
        };
        assert_eq!(unlock(Instant::now(), false).code, "DEADLINE_EXCEEDED");
        assert_eq!(
            unlock(Instant::now() + Duration::from_secs(1), true).message,
            "当前 Agent 连接不可接受急停解除。"
        );
    }

    #[test]
    fn takeover_waits_for_stale_generation_releases_and_invalidates_their_old_grant() {
        let (desktop, coordinator, ctx, lease, ..) = setup_synthetic_segment_run(
            "session",
            "workspace",
            "takeover",
            "uncertain",
            0,
            LeaseState::Uncertain,
            false,
        );
        coordinator.attach_desktop(Arc::clone(&desktop) as Arc<dyn DesktopSession>);
        coordinator
            .state
            .lock()
            .unwrap()
            .current_lease
            .as_mut()
            .unwrap()
            .in_flight = None;
        let generation = coordinator
            .trigger_emergency_stop(desktop.as_ref())
            .unwrap()
            .generation;
        let origin = EmergencyConfirmationOrigin {
            agent_epoch: ctx.agent_epoch,
            session_id: ctx.session_id,
            workspace_id: ctx.workspace_id,
            window_id: "window".into(),
            client_id: "client".into(),
        };
        let register = || {
            coordinator.register_emergency_confirmation(
                generation,
                origin.clone(),
                EmergencyAction::CompleteTakeover,
                desktop.as_ref(),
            )
        };
        let unlock = |grant: &str| {
            coordinator.handle_emergency_unlock(
                EmergencyUnlock {
                    action: EmergencyAction::CompleteTakeover,
                    expected_generation: generation,
                    grant,
                    origin: origin.clone(),
                },
                desktop.as_ref(),
                &|| false,
                Instant::now() + Duration::from_secs(2),
            )
        };
        desktop.set_takeover_input_clear(true);
        let (prior, _) = register().unwrap();
        desktop.set_release_blocked(true);
        {
            let mut state = coordinator.state.lock().unwrap();
            queue_pending_lease_cleanup(
                &mut state,
                PendingLeaseCleanup {
                    lease_id: lease.lease_id.clone(),
                    generation: lease.generation - 1,
                    reason: "RESUME_ROLLBACK".into(),
                    held_inputs: vec![HeldInput::Key {
                        key: "ShiftLeft".into(),
                    }],
                    disposition: CleanupDisposition::Uncertain,
                    receipt: None,
                },
            );
            assert_eq!(state.emergency_cleanup(), CleanupOutcome::Pending);
        }
        assert_eq!(register().unwrap_err().code, "RESOURCE_DENIED");
        assert_eq!(unlock(&prior).unwrap_err().code, "RESOURCE_DENIED");
        assert!(coordinator.dispatch_next_pending_cleanup(desktop.as_ref()));
        let started = desktop.wait_for_release_started(Duration::from_secs(2));
        let in_progress = unlock(&prior);
        desktop.set_release_blocked(false);
        assert!(started);
        assert_eq!(in_progress.unwrap_err().code, "RESOURCE_DENIED");

        let (state, _) = coordinator
            .wait_cv
            .wait_timeout_while(
                coordinator.state.lock().unwrap(),
                Duration::from_secs(2),
                |s| s.has_native_cleanup(),
            )
            .unwrap();
        assert!(!state.has_native_cleanup());
        assert_eq!(
            state.current_lease.as_ref().unwrap().generation,
            lease.generation
        );
        drop(state);
        assert_eq!(unlock(&prior).unwrap_err().code, "RESOURCE_DENIED");
        let (fresh, _) = register().unwrap();
        assert_eq!(unlock(&fresh).unwrap().state, EmergencyState::Armed);
    }

    #[test]
    fn emergency_lock_before_first_event_clears_pausing_state_without_wedging() {
        let (fake, leases, ctx, acq, receipt_key, run) = setup_synthetic_segment_run(
            "sess-pausing-emg",
            "ws-pausing-emg",
            "run-pausing-emg",
            "seg-pausing-emg",
            100_000,
            LeaseState::Pausing,
            true,
        );

        assert_eq!(fake.emergency().state(), EmergencyState::Armed);
        fake.emergency().trigger_lock().unwrap();

        let state = leases.state.lock().unwrap();
        let (state, res) = leases.drive_segment_events(
            state,
            &ctx,
            fake.as_ref(),
            run,
            Instant::now(),
            Duration::from_millis(5000),
        );
        assert!(!state.segment_receipts.contains_key(&receipt_key));
        drop(state);

        let err = res.unwrap_err();
        assert_eq!(err.code, "RESOURCE_DENIED");
        let status = leases
            .handle_lease_status(
                &to_obj(json!({"leaseId": acq.lease_id})),
                &ctx,
                fake.as_ref(),
            )
            .unwrap();
        assert_eq!(status.state, LeaseState::Released);
        assert_eq!(status.reason.as_deref(), Some("EMERGENCY_LOCKED"));
    }

    #[test]
    fn native_target_with_test_grant_spelling_still_requires_hotkey_readiness() {
        let (fake, leases, ctx, ..) = setup_synthetic_segment_run(
            "session",
            "workspace",
            "run",
            "segment",
            0,
            LeaseState::Active,
            false,
        );
        fake.register_grant(
            "test-grant-native",
            TargetDescriptor {
                token: TargetToken("target-native".to_owned()),
                display_name: "native".to_owned(),
                kind: TargetKind::Window,
                target_version: "1".to_owned(),
                expires_at: "2099-01-01T00:00:00Z".to_owned(),
            },
        );
        leases
            .handle_target_bind(
                &to_obj(json!({"selectionGrant": "test-grant-native"})),
                &ctx,
                fake.as_ref(),
            )
            .unwrap();
        fake.set_hotkey_ready(false);
        let state = leases.state.lock().unwrap();
        let error = state
            .require_input_readiness(fake.as_ref(), &["target-native".to_owned()])
            .unwrap_err();
        assert_eq!(error.code, "RESOURCE_DENIED");
    }

    #[test]
    fn paused_renewal_and_confirmation_share_the_earliest_target_expiry() {
        let (fake, leases, ctx, acq, ..) = setup_synthetic_segment_run(
            "session",
            "workspace",
            "run",
            "segment",
            0,
            LeaseState::Active,
            false,
        );
        {
            let mut state = leases.state.lock().unwrap();
            let lease = state.current_lease.as_mut().unwrap();
            lease.in_flight = None;
            lease.input_target_token = Some("target-a".into());
        }
        let params = to_obj(json!({"leaseId": acq.lease_id, "generation": acq.generation}));
        let snap = leases
            .handle_lease_pause(&params, &ctx, fake.as_ref(), 5000)
            .unwrap()
            .pause_snapshot
            .unwrap();
        let claim = ConfirmationClaim {
            kind: "agent.confirmation".to_owned(),
            agent_pid: std::process::id(),
            agent_epoch: ctx.agent_epoch.clone(),
            owner: ["user".to_owned(), "session".to_owned()],
            scope: "test".to_owned(),
            workspace_id: ctx.workspace_id.clone(),
            purpose: "lease.resume".to_owned(),
            nonce: [1; 32],
            lease_id: acq.lease_id,
            pause_id: snap.pause_id,
            generation: acq.generation,
            checkpoint_hash: snap.checkpoint_hash,
            resume_plan_hash: "a".repeat(64),
            restore_target_token: Some("target-a".into()),
            pointer_to_restore: None,
            ttl_ms: 60_000,
        };
        {
            let mut state = leases.state.lock().unwrap();
            let mut second = state.bound_targets["target-a"].clone();
            let now = current_utc_nanos();
            second.expires_at_ns = now + 500_999_999;
            state.bound_targets.insert("target-b".into(), second);
            state
                .current_lease
                .as_mut()
                .unwrap()
                .targets
                .push("target-b".into());
            assert_eq!(paused_target_limit_ms(&state, now).unwrap(), 500);
            assert_eq!(
                paused_target_limit_ms(&state, now + 499_999_999).unwrap(),
                1
            );
            assert_eq!(
                paused_target_limit_ms(&state, now + 500_000_000)
                    .unwrap_err()
                    .code,
                "TARGET_LOST"
            );
            state
                .bound_targets
                .get_mut("target-b")
                .unwrap()
                .expires_at_ns = current_utc_nanos() + 1_900_000_000;
        }
        let renewed = leases
            .handle_lease_renew(&params, &ctx, fake.as_ref())
            .unwrap();
        assert!((1..=1900).contains(&renewed.expires_in_ms));
        let (_, ttl) = leases
            .register_host_confirmation(&ctx, fake.as_ref(), &claim)
            .unwrap();
        assert!(ttl <= renewed.expires_in_ms);
        {
            let mut state = leases.state.lock().unwrap();
            state
                .bound_targets
                .get_mut("target-b")
                .unwrap()
                .expires_at_ns = current_utc_nanos();
        }
        assert_eq!(
            leases
                .handle_lease_renew(&params, &ctx, fake.as_ref())
                .unwrap_err()
                .code,
            "TARGET_LOST"
        );
        assert_eq!(
            leases
                .register_host_confirmation(&ctx, fake.as_ref(), &claim)
                .unwrap_err()
                .code,
            "TARGET_LOST"
        );
        assert_eq!(
            leases.state.lock().unwrap().registered_confirmations.len(),
            1
        );
    }

    #[test]
    fn bound_target_expires_at_the_exact_fractional_instant() {
        let (fake, leases, ctx, ..) = setup_synthetic_segment_run(
            "session",
            "workspace",
            "run",
            "segment",
            0,
            LeaseState::Active,
            false,
        );
        fake.register_grant(
            "grant-fraction",
            TargetDescriptor {
                token: TargetToken("fraction".to_owned()),
                display_name: "fraction".to_owned(),
                kind: TargetKind::Window,
                target_version: "1".to_owned(),
                expires_at: "2099-01-01T01:00:00.000000002+01:00".to_owned(),
            },
        );
        leases
            .handle_target_bind(
                &to_obj(json!({"selectionGrant": "grant-fraction"})),
                &ctx,
                fake.as_ref(),
            )
            .unwrap();
        let state = leases.state.lock().unwrap();
        let second = i128::from(
            deskweave_platform_api::parse_utc_timestamp("2099-01-01T00:00:00Z").unwrap(),
        ) * 1_000_000_000;
        let targets = vec!["fraction".to_owned()];
        let fallbacks =
            collect_acquirable_target_fallbacks_locked(&state, &ctx.workspace_id, &targets)
                .unwrap();
        assert_eq!(fallbacks[0].2, second + 2);
        verify_target_expiry_locked(&state, "fraction", second + 1).unwrap();
        assert_eq!(
            verify_target_expiry_locked(&state, "fraction", second + 2)
                .unwrap_err()
                .code,
            "TARGET_LOST"
        );
        assert_eq!(
            verify_target_expiry_locked(&state, "fraction", second + 3)
                .unwrap_err()
                .code,
            "TARGET_LOST"
        );
    }

    #[test]
    fn expired_unreferenced_window_can_be_rebound_by_another_workspace() {
        let desktop = fake_desktop();
        let leases = LeaseCoordinator::new();
        let ctx_a = SessionContext {
            agent_epoch: "a".repeat(64),
            session_id: "1".repeat(32),
            workspace_id: "ws-1".to_owned(),
        };
        let ctx_b = SessionContext {
            agent_epoch: ctx_a.agent_epoch.clone(),
            session_id: "2".repeat(32),
            workspace_id: "ws-2".to_owned(),
        };
        let token = "rebind-tok";
        let descriptor = TargetDescriptor {
            token: TargetToken(token.to_owned()),
            display_name: "Window".to_owned(),
            kind: TargetKind::Window,
            target_version: "1".to_owned(),
            expires_at: "2099-01-01T00:00:00Z".to_owned(),
        };
        for grant in [
            "grant-rebind-a",
            "grant-rebind-before",
            "grant-rebind-after",
        ] {
            desktop.register_grant(grant, descriptor.clone());
        }
        let bind = |grant: &str, ctx: &SessionContext| {
            leases.handle_target_bind(
                &to_obj(json!({"selectionGrant": grant})),
                ctx,
                desktop.as_ref(),
            )
        };

        assert_eq!(bind("grant-rebind-a", &ctx_a).unwrap().target_token, token);
        let refused = bind("grant-rebind-before", &ctx_b).unwrap_err();
        assert_eq!(refused.code, "RESOURCE_DENIED");
        {
            let mut state = leases.state.lock().unwrap();
            assert!(state.current_lease.is_none());
            let original = state.bound_targets.get_mut(token).unwrap();
            assert_eq!(original.owner_workspace, ctx_a.workspace_id);
            original.expires_at_ns = 0;
        }

        let rebound = bind("grant-rebind-after", &ctx_b).unwrap();
        assert_eq!(rebound.target_token, token);
        let state = leases.state.lock().unwrap();
        assert_eq!(
            state.bound_targets[token].owner_workspace,
            ctx_b.workspace_id
        );
    }

    #[test]
    fn drive_segment_events_rejects_already_exhausted_rpc_deadline_without_dispatch() {
        let (fake, leases, ctx, _acq, receipt_key, run) = setup_synthetic_segment_run(
            "sess-exhausted-dl",
            "ws-exhausted-dl",
            "run-exhausted-dl",
            "seg-exhausted-dl",
            0,
            LeaseState::Active,
            false,
        );

        let exhausted_start = Instant::now()
            .checked_sub(Duration::from_millis(50))
            .unwrap_or_else(Instant::now);
        let state = leases.state.lock().unwrap();
        let (state, res) = leases.drive_segment_events(
            state,
            &ctx,
            fake.as_ref(),
            run,
            exhausted_start,
            Duration::from_millis(0),
        );
        assert!(!state.segment_receipts.contains_key(&receipt_key));
        assert!(
            state
                .current_lease
                .as_ref()
                .is_some_and(|l| l.in_flight.is_none())
        );
        drop(state);

        let err = res.unwrap_err();
        assert_eq!(err.code, "DEADLINE_EXCEEDED");
        assert_eq!(err.retry, "afterQuery");
        assert!(fake.submitted_actions().is_empty());
    }

    #[test]
    fn adaptive_condvar_cushion_grows_on_overshoot_and_caps_wait_slices() {
        let large_rpc = Duration::from_millis(500);
        assert_eq!(
            next_condvar_wait_slice(100_000, 100_000, large_rpc, 25_000),
            Some(Duration::from_millis(5))
        );
        assert_eq!(
            next_condvar_wait_slice(26_000, 100_000, large_rpc, 25_000),
            Some(Duration::from_millis(1))
        );
        assert_eq!(
            next_condvar_wait_slice(20_000, 100_000, large_rpc, 25_000),
            None
        );
        assert_eq!(
            next_condvar_wait_slice(100_000, 3_999, large_rpc, 25_000),
            None
        );
        assert_eq!(
            next_condvar_wait_slice(100_000, 100_000, Duration::from_micros(3_999), 25_000),
            None
        );
        assert_eq!(
            next_condvar_wait_slice(100_000, 4_500, large_rpc, 25_000),
            Some(Duration::from_micros(1_500))
        );
        assert_eq!(
            next_condvar_wait_slice(100_000, 100_000, Duration::from_micros(4_200), 25_000),
            Some(Duration::from_micros(1_200))
        );

        let initial = BASE_CONDVAR_CUSHION_US;
        assert_eq!(
            update_condvar_cushion_us(initial, Duration::from_millis(5), Duration::from_millis(5)),
            initial
        );
        assert_eq!(
            update_condvar_cushion_us(initial, Duration::from_millis(5), Duration::from_millis(4)),
            initial
        );

        let grown =
            update_condvar_cushion_us(initial, Duration::from_millis(5), Duration::from_millis(35));
        assert_eq!(grown, 30_000 + CONDVAR_OVERSHOOT_MARGIN_US);

        let decayed =
            update_condvar_cushion_us(grown, Duration::from_millis(5), Duration::from_millis(5));
        assert_eq!(decayed, grown - CONDVAR_CUSHION_DECAY_US);

        // Clean wakeups up to CLEAN_WAIT_OVERSHOOT_US (1_000us) also decay gently when above baseline.
        let decayed_at_limit =
            update_condvar_cushion_us(decayed, Duration::from_millis(5), Duration::from_millis(6));
        assert_eq!(decayed_at_limit, decayed - CONDVAR_CUSHION_DECAY_US);

        // Moderate overshoot (> 1_000us) whose target <= current holds steady without decaying.
        assert_eq!(
            update_condvar_cushion_us(
                decayed_at_limit,
                Duration::from_millis(5),
                Duration::from_millis(7)
            ),
            decayed_at_limit
        );
        // Clean wakeups never decay below BASE_CONDVAR_CUSHION_US.
        assert_eq!(
            update_condvar_cushion_us(
                BASE_CONDVAR_CUSHION_US + 20,
                Duration::from_millis(5),
                Duration::from_millis(5)
            ),
            BASE_CONDVAR_CUSHION_US
        );
        assert_eq!(
            update_condvar_cushion_us(
                decayed_at_limit,
                Duration::from_millis(5),
                Duration::from_millis(80)
            ),
            MAX_CONDVAR_CUSHION_US
        );
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn macos_high_res_timer_guard_elevates_and_restores_qos() {
        std::thread::spawn(|| {
            assert!(macos_qos::set_current_thread_qos(
                macos_qos::QOS_CLASS_DEFAULT,
                0,
            ));
            assert_eq!(
                macos_qos::current_thread_qos().map(|(cls, _)| cls),
                Some(macos_qos::QOS_CLASS_DEFAULT)
            );
            let guard = HighResTimerGuard::new();
            assert_eq!(
                macos_qos::current_thread_qos().map(|(cls, _)| cls),
                Some(macos_qos::QOS_CLASS_USER_INTERACTIVE)
            );
            drop(guard);
            assert_eq!(
                macos_qos::current_thread_qos().map(|(cls, _)| cls),
                Some(macos_qos::QOS_CLASS_DEFAULT)
            );
        })
        .join()
        .unwrap();
    }

    #[derive(Clone, Copy)]
    enum AutoRevokeTrigger {
        Ttl,
        Emergency,
        HotkeyLost,
        Disconnect,
    }

    fn setup_auto_revoke_case(
        suffix: &str,
    ) -> (
        Arc<FakeDesktopSession>,
        Arc<LeaseCoordinator>,
        SessionContext,
        LeaseAcquireResult,
    ) {
        let (fake, leases, ctx, acq, _, _) = setup_synthetic_segment_run(
            &format!("sess-auto-{suffix}"),
            &format!("ws-auto-{suffix}"),
            &format!("run-auto-{suffix}"),
            &format!("seg-auto-{suffix}"),
            0,
            LeaseState::Active,
            false,
        );
        let leases = Arc::new(leases);
        leases.attach_desktop(fake.clone());
        {
            let mut state = leases.state.lock().unwrap();
            let lease = state.current_lease.as_mut().unwrap();
            lease.in_flight = None;
            lease.held_inputs.push(HeldInput::Key {
                key: "KeyA".to_owned(),
            });
        }
        (fake, leases, ctx, acq)
    }

    fn trigger_auto_revoke(
        trigger: AutoRevokeTrigger,
        fake: &FakeDesktopSession,
        leases: &LeaseCoordinator,
        ctx: &SessionContext,
    ) {
        match trigger {
            AutoRevokeTrigger::Ttl => {
                fake.fake_clock().advance_us(LEASE_TTL_US + 1);
                let mut state = leases.state.lock().unwrap();
                leases.refresh_lease_expiry_locked(&mut state, fake);
            }
            AutoRevokeTrigger::Emergency => {
                let _generation = fake.emergency().trigger_lock();
                assert_eq!(fake.emergency().state(), EmergencyState::Locked);
                let mut state = leases.state.lock().unwrap();
                leases.enforce_emergency_lock_locked(&mut state, fake);
            }
            AutoRevokeTrigger::HotkeyLost => {
                fake.set_hotkey_ready(false);
                let locked = fake.emergency().snapshot();
                assert_eq!(locked.state, EmergencyState::Locked);
                leases.on_emergency_hotkey_lost(fake);
                assert_eq!(fake.emergency().snapshot(), locked);
            }
            AutoRevokeTrigger::Disconnect => {
                leases.on_session_closed(&ctx.session_id, fake);
            }
        }
    }

    fn query_lease(
        leases: &LeaseCoordinator,
        fake: &FakeDesktopSession,
        ctx: &SessionContext,
        lease_id: &str,
    ) -> Result<LeaseSnapshot, PlatformError> {
        leases.handle_lease_status(&to_obj(json!({"leaseId": lease_id})), ctx, fake)
    }

    #[test]
    fn automatic_revocation_cleanup_does_not_hold_coordinator_lock() {
        for (index, trigger) in [
            AutoRevokeTrigger::Ttl,
            AutoRevokeTrigger::Emergency,
            AutoRevokeTrigger::HotkeyLost,
            AutoRevokeTrigger::Disconnect,
        ]
        .into_iter()
        .enumerate()
        {
            let suffix = format!("blocked-{index}");
            let (fake, leases, ctx, acq) = setup_auto_revoke_case(&suffix);
            fake.set_release_blocked(true);
            trigger_auto_revoke(trigger, fake.as_ref(), leases.as_ref(), &ctx);
            assert_eq!(leases.state.lock().unwrap().pending_cleanups.len(), 0);
            assert_eq!(leases.active_cleanup_workers(), 1);
            assert!(fake.wait_for_release_started(Duration::from_secs(2)));

            let (tx, rx) = std::sync::mpsc::channel();
            let query_leases = Arc::clone(&leases);
            let query_fake = Arc::clone(&fake);
            let query_ctx = SessionContext {
                agent_epoch: ctx.agent_epoch.clone(),
                session_id: ctx.session_id.clone(),
                workspace_id: ctx.workspace_id.clone(),
            };
            let lease_id = acq.lease_id.clone();
            let query = std::thread::spawn(move || {
                let result = query_lease(
                    query_leases.as_ref(),
                    query_fake.as_ref(),
                    &query_ctx,
                    &lease_id,
                );
                let _ = tx.send(result);
            });
            let immediate = rx.recv_timeout(Duration::from_millis(250));
            let was_immediate = immediate.is_ok();
            fake.set_release_blocked(false);
            let result = match immediate {
                Ok(result) => result,
                Err(_) => rx.recv_timeout(Duration::from_secs(2)).unwrap(),
            };
            query.join().unwrap();
            assert!(
                was_immediate,
                "lease.status blocked behind native release for {suffix}"
            );
            let status = result.unwrap();
            assert_eq!(status.state, LeaseState::Uncertain);
            assert_eq!(status.cleanup, CleanupOutcome::Pending);

            let deadline = Instant::now() + Duration::from_secs(2);
            loop {
                let status =
                    query_lease(leases.as_ref(), fake.as_ref(), &ctx, &acq.lease_id).unwrap();
                if status.state == LeaseState::Released {
                    break;
                }
                assert!(
                    Instant::now() < deadline,
                    "cleanup did not complete for {suffix}"
                );
                std::thread::sleep(Duration::from_millis(5));
            }
        }
    }

    #[test]
    fn automatic_revocation_cleanup_catches_native_panics_for_all_triggers() {
        for (index, trigger) in [
            AutoRevokeTrigger::Ttl,
            AutoRevokeTrigger::Emergency,
            AutoRevokeTrigger::HotkeyLost,
            AutoRevokeTrigger::Disconnect,
        ]
        .into_iter()
        .enumerate()
        {
            let suffix = format!("panic-{index}");
            let (fake, leases, ctx, acq) = setup_auto_revoke_case(&suffix);
            fake.set_release_blocked(true);
            fake.set_release_panics(true);
            trigger_auto_revoke(trigger, fake.as_ref(), leases.as_ref(), &ctx);
            assert!(fake.wait_for_release_started(Duration::from_secs(2)));
            assert_eq!(leases.active_cleanup_workers(), 1);
            fake.set_release_blocked(false);

            let deadline = Instant::now() + Duration::from_secs(2);
            loop {
                let status =
                    query_lease(leases.as_ref(), fake.as_ref(), &ctx, &acq.lease_id).unwrap();
                if status.cleanup == CleanupOutcome::Failed {
                    assert_eq!(status.state, LeaseState::Uncertain);
                    break;
                }
                assert!(
                    Instant::now() < deadline,
                    "panic cleanup did not settle for {suffix}"
                );
                std::thread::sleep(Duration::from_millis(5));
            }
            assert!(
                leases.state.lock().is_ok(),
                "native cleanup panic poisoned coordinator state"
            );
            assert_eq!(
                leases
                    .state
                    .lock()
                    .unwrap()
                    .current_lease
                    .as_ref()
                    .unwrap()
                    .held_inputs
                    .len(),
                1
            );
        }
    }

    #[test]
    fn suspended_segment_receipt_follows_resume_rollback_and_unwind() {
        for (restore_checkpoint, cleanup_panics) in [(true, false), (true, true), (false, false)] {
            let (fake, leases, ctx, lease, _, mut run) = setup_synthetic_segment_run(
                "session",
                "workspace",
                "run",
                "segment",
                1_000,
                LeaseState::Pausing,
                true,
            );
            leases.attach_desktop(fake.clone());
            run.events.push(AtomicInputEvent {
                delay_before_us: 1_000,
                action: NativeInputAction::KeyUp("KeyA".to_owned()),
            });
            let held = HeldInput::Key {
                key: "KeyA".to_owned(),
            };
            let mut state = leases.state.lock().unwrap();
            state
                .current_lease
                .as_mut()
                .unwrap()
                .held_inputs
                .push(held.clone());
            let (state, pause_result) = leases.suspend_segment_on_pause(
                state,
                &ctx,
                fake.as_ref(),
                &run,
                1,
                1,
                1_000,
                0,
                0,
                None,
                true,
                false,
                ProbeDeadline::unlimited(),
            );
            let paused_receipt = pause_result.unwrap();
            let checkpoint = state
                .current_lease
                .as_ref()
                .unwrap()
                .pause_snapshot
                .clone()
                .unwrap();
            assert_eq!(paused_receipt.pause_id.as_ref(), Some(&checkpoint.pause_id));
            assert_eq!(checkpoint.cursor.as_ref().unwrap().next_event_index, 1);
            drop(state);
            fake.set_release_blocked(true);
            fake.set_release_panics(cleanup_panics);
            if restore_checkpoint {
                schedule_resume_rollback_cleanup_locked(
                    &leases,
                    fake.as_ref(),
                    &mut leases.state.lock().unwrap(),
                    &lease.lease_id,
                    lease.generation,
                    vec![held.clone()],
                );
            } else {
                let mut guard = ResumingGuard::inactive(
                    &leases,
                    fake.as_ref(),
                    lease.lease_id.clone(),
                    lease.generation,
                );
                guard.arm(None);
                guard.restored_held.push(held.clone());
            }
            let status = || {
                leases
                    .handle_segment_status(
                        &to_obj(
                            json!({"segmentId": run.segment_id, "payloadHash": run.payload_hash}),
                        ),
                        &ctx,
                        fake.as_ref(),
                    )
                    .unwrap()
            };
            let pending = status();
            assert_eq!(pending.cleanup, CleanupOutcome::Pending);
            assert!(pending.pause_id.is_none());
            fake.set_release_blocked(false);
            leases.drain_cleanups(fake.as_ref());
            let settled = query_lease(&leases, fake.as_ref(), &ctx, &lease.lease_id).unwrap();
            if restore_checkpoint && !cleanup_panics {
                assert_eq!(settled.pause_snapshot, Some(checkpoint));
                assert_eq!(status(), paused_receipt);
            } else {
                assert_eq!(settled.state, LeaseState::Uncertain);
                assert!(settled.pause_snapshot.is_none());
                let final_receipt = status();
                assert_eq!(final_receipt.state, SegmentState::Uncertain);
                assert_eq!(final_receipt.cleanup, settled.cleanup);
                assert!(final_receipt.pause_id.is_none());
            }
            assert_eq!(
                settled.cleanup,
                if cleanup_panics {
                    CleanupOutcome::Failed
                } else {
                    CleanupOutcome::Succeeded
                }
            );
            assert_eq!(
                fake.released_batches(),
                vec![vec![held]; if cleanup_panics { 1 } else { 2 }]
            );
        }
    }

    #[test]
    fn resume_guard_rollback_schedules_native_cleanup_without_holding_state_lock() {
        let (fake, leases, ctx, acq) = setup_auto_revoke_case("resume-guard");
        fake.set_release_blocked(true);
        {
            let mut state = leases.state.lock().unwrap();
            let lease = state.current_lease.as_mut().unwrap();
            lease.set_state(LeaseState::Paused);
            lease.resuming = true;
        }
        let mut guard = ResumingGuard::inactive(
            leases.as_ref(),
            fake.as_ref(),
            acq.lease_id.clone(),
            acq.generation,
        );
        guard.arm(None);
        guard.restored_held.push(HeldInput::Key {
            key: "KeyA".to_owned(),
        });
        drop(guard);
        assert_eq!(leases.state.lock().unwrap().pending_cleanups.len(), 0);
        assert_eq!(leases.active_cleanup_workers(), 1);
        assert!(fake.wait_for_release_started(Duration::from_secs(2)));

        let status = query_lease(leases.as_ref(), fake.as_ref(), &ctx, &acq.lease_id).unwrap();
        assert_eq!(status.state, LeaseState::Uncertain);
        assert_eq!(status.cleanup, CleanupOutcome::Pending);
        fake.set_release_blocked(false);
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            let status = query_lease(leases.as_ref(), fake.as_ref(), &ctx, &acq.lease_id).unwrap();
            if status.cleanup == CleanupOutcome::Succeeded {
                assert_eq!(status.state, LeaseState::Uncertain);
                break;
            }
            assert!(
                Instant::now() < deadline,
                "resume rollback cleanup did not complete"
            );
            std::thread::sleep(Duration::from_millis(5));
        }
    }

    #[test]
    fn cleanup_executor_saturation_preserves_jobs_and_fences_generation() {
        let (fake, leases, _ctx, acq) = setup_auto_revoke_case("executor-capacity");
        fake.set_release_blocked(true);
        {
            let mut state = leases.state.lock().unwrap();
            for index in 0..=MAX_CLEANUP_WORKERS {
                let lease_id = if index == 0 {
                    acq.lease_id.clone()
                } else {
                    format!("stale-cleanup-{index}")
                };
                queue_pending_lease_cleanup(
                    &mut state,
                    PendingLeaseCleanup {
                        lease_id,
                        generation: acq.generation + index as u64 + 1,
                        reason: "TEST_CLEANUP".to_owned(),
                        held_inputs: vec![HeldInput::Key {
                            key: format!("Key{index}"),
                        }],
                        disposition: CleanupDisposition::Uncertain,
                        receipt: None,
                    },
                );
            }
        }

        for _ in 0..=MAX_CLEANUP_WORKERS {
            assert!(leases.dispatch_next_pending_cleanup(fake.as_ref()));
        }
        assert!(fake.wait_for_release_started(Duration::from_secs(2)));
        assert_eq!(leases.active_cleanup_workers(), MAX_CLEANUP_WORKERS);
        assert_eq!(leases.state.lock().unwrap().pending_cleanups.len(), 1);
        {
            let state = leases.state.lock().unwrap();
            let current = state.current_lease.as_ref().unwrap();
            assert_eq!(current.lease_id, acq.lease_id);
            assert_eq!(current.generation, acq.generation);
            assert_eq!(current.state, LeaseState::Active);
        }

        fake.set_release_blocked(false);
        let deadline = Instant::now() + Duration::from_secs(2);
        while leases.active_cleanup_workers() != 0 {
            assert!(Instant::now() < deadline, "cleanup workers did not drain");
            std::thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(leases.state.lock().unwrap().pending_cleanups.len(), 1);
        leases.drain_cleanups(fake.as_ref());
        assert_eq!(leases.active_cleanup_workers(), 0);
        assert_eq!(fake.released_batches().len(), MAX_CLEANUP_WORKERS + 1);
        let state = leases.state.lock().unwrap();
        let current = state.current_lease.as_ref().unwrap();
        assert_eq!(current.lease_id, acq.lease_id);
        assert_eq!(current.generation, acq.generation);
        assert_eq!(current.state, LeaseState::Active);
        assert_eq!(current.held_inputs.len(), 1);
        assert!(state.pending_cleanups.is_empty());
    }
}
