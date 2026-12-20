use std::sync::Mutex;

use deskweave_platform_api::{DisplayLocalTopology, MAX_SAFE_INT, PlatformError};

#[derive(Default)]
struct State {
    next_sequence: u64,
    committed_sequence: u64,
    session_generation: Option<u64>,
    layout: Option<DisplayLocalTopology>,
    topology_version: u64,
    capability_generation: u64,
}

/// Tracks the layout and session together without holding a lock during native queries.
/// Older probes cannot overwrite a newer observation.
#[derive(Default)]
pub struct X11TopologyTracker {
    state: Mutex<State>,
}

impl X11TopologyTracker {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn current_generation(&self) -> u64 {
        self.state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .capability_generation
    }

    pub fn begin(&self) -> Result<u64, PlatformError> {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        state.next_sequence = state.next_sequence.checked_add(1).ok_or_else(stale)?;
        Ok(state.next_sequence)
    }

    /// Invalidate observations from a prior session without discarding a newer
    /// successfully verified layout for the replacement session.
    pub fn invalidate_session(
        &self,
        sequence: u64,
        session_generation: u64,
        force: bool,
    ) -> Result<(), PlatformError> {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if sequence > state.next_sequence {
            return Err(stale());
        }
        if state
            .session_generation
            .is_some_and(|previous| previous > session_generation)
        {
            return Ok(());
        }
        if state.session_generation.is_none() && !force {
            return Ok(());
        }
        let new_session = state.session_generation != Some(session_generation);
        if !new_session && (!force || sequence <= state.committed_sequence) {
            return Ok(());
        }
        if new_session || state.layout.is_some() {
            let generation = if state.capability_generation == 0 {
                session_generation.max(1)
            } else {
                state
                    .capability_generation
                    .checked_add(1)
                    .ok_or_else(stale)?
                    .max(session_generation)
            };
            if generation > MAX_SAFE_INT {
                return Err(stale());
            }
            state.capability_generation = generation;
            state.session_generation = Some(session_generation);
            state.layout = None;
        }
        if force {
            state.committed_sequence = state.committed_sequence.max(sequence);
        }
        Ok(())
    }

    pub fn current_for_session(
        &self,
        session_generation: u64,
    ) -> Option<(u64, Option<DisplayLocalTopology>)> {
        let state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if state.session_generation != Some(session_generation) {
            return None;
        }
        let mut layout = state.layout.clone();
        if let Some(layout) = &mut layout {
            layout.version = state.topology_version;
        }
        Some((state.capability_generation, layout))
    }

    pub fn finish(
        &self,
        sequence: u64,
        session_generation: u64,
        mut layout: Option<DisplayLocalTopology>,
    ) -> Result<(u64, Option<DisplayLocalTopology>), PlatformError> {
        if let Some(layout) = &mut layout {
            layout.version = 0;
            layout.validate()?;
        }
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if sequence > state.next_sequence
            || state
                .session_generation
                .is_some_and(|previous| session_generation < previous)
        {
            return Err(stale());
        }
        if sequence <= state.committed_sequence {
            if state.session_generation != Some(session_generation) {
                return Err(stale());
            }
            let mut current = state.layout.clone();
            if let Some(layout) = &mut current {
                layout.version = state.topology_version;
            }
            return Ok((state.capability_generation, current));
        }
        let changed =
            state.session_generation != Some(session_generation) || state.layout != layout;
        if changed {
            let generation = if state.capability_generation == 0 {
                session_generation.max(1)
            } else {
                state
                    .capability_generation
                    .checked_add(1)
                    .ok_or_else(stale)?
                    .max(session_generation)
            };
            let version = if layout.is_some() {
                state.topology_version.checked_add(1).ok_or_else(stale)?
            } else {
                state.topology_version
            };
            if generation > MAX_SAFE_INT || version > MAX_SAFE_INT {
                return Err(stale());
            }
            state.capability_generation = generation;
            state.topology_version = version;
            state.session_generation = Some(session_generation);
            state.layout = layout.clone();
        }
        state.committed_sequence = sequence;
        if let Some(layout) = &mut layout {
            layout.version = state.topology_version;
        }
        Ok((state.capability_generation, layout))
    }
}

fn stale() -> PlatformError {
    PlatformError::session_unavailable("X11 会话或显示拓扑在核验期间发生变化。")
}

#[cfg(test)]
mod tests {
    use deskweave_platform_api::{LocalDisplay, LocalTopologyCoverage, NativeSpace, PixelSize};

    use super::*;

    fn layout(width: i64) -> DisplayLocalTopology {
        DisplayLocalTopology {
            version: 0,
            native_space: NativeSpace::X11RootPixels,
            coverage: LocalTopologyCoverage::All,
            displays: vec![LocalDisplay {
                display_id: "display".to_owned(),
                name: "output".to_owned(),
                output_names: vec!["output".to_owned()],
                pixel_size: PixelSize {
                    width,
                    height: 1080,
                },
                layout_bounds: None,
                rotation: deskweave_platform_api::Rotation::Deg0,
                primary: None,
                pixel_to_native: None,
            }],
        }
    }

    #[test]
    fn invalidation_preserves_newer_sessions_and_restoration_advances_versions() {
        let tracker = X11TopologyTracker::new();
        let first = tracker.begin().unwrap();
        let (g1, _) = tracker.finish(first, 7, Some(layout(1920))).unwrap();
        let second = tracker.begin().unwrap();
        let (g2, _) = tracker.finish(second, 7, Some(layout(1600))).unwrap();
        let third = tracker.begin().unwrap();
        let (g3, t3) = tracker.finish(third, 7, Some(layout(1280))).unwrap();
        assert!(g1 < g2 && g2 < g3);
        assert_eq!(t3.unwrap().version, 3);

        let old = tracker.begin().unwrap();
        let newer = tracker.begin().unwrap();
        tracker.invalidate_session(newer, 8, false).unwrap();
        let (lost_generation, lost) = tracker.current_for_session(8).unwrap();
        assert!(lost_generation > g3 && lost.is_none());
        assert!(tracker.finish(old, 7, Some(layout(1920))).is_err());
        let restored = tracker.begin().unwrap();
        let (restored_generation, restored_layout) =
            tracker.finish(restored, 8, Some(layout(1280))).unwrap();
        assert!(restored_generation > lost_generation);
        assert_eq!(restored_layout.unwrap().version, 4);

        tracker.invalidate_session(old, 7, true).unwrap();
        tracker.invalidate_session(old, 8, true).unwrap();
        let (after_generation, after_layout) = tracker.current_for_session(8).unwrap();
        assert_eq!(after_generation, restored_generation);
        assert_eq!(after_layout.unwrap().version, 4);
    }
    #[test]
    fn layout_and_session_changes_advance_versions_without_accepting_late_probes() {
        let tracker = X11TopologyTracker::new();
        let first = tracker.begin().unwrap();
        let (g1, t1) = tracker.finish(first, 1, Some(layout(1920))).unwrap();
        assert_eq!((g1, t1.unwrap().version), (1, 1));
        let old = tracker.begin().unwrap();
        let new = tracker.begin().unwrap();
        let (g2, t2) = tracker.finish(new, 1, Some(layout(1280))).unwrap();
        assert_eq!((g2, t2.unwrap().version), (2, 2));
        let (old_generation, old_layout) = tracker.finish(old, 1, Some(layout(1920))).unwrap();
        assert_eq!((old_generation, old_layout.unwrap().version), (2, 2));
        let same = tracker.begin().unwrap();
        let (g3, t3) = tracker.finish(same, 1, Some(layout(1280))).unwrap();
        assert_eq!((g3, t3.unwrap().version), (2, 2));
        let lost = tracker.begin().unwrap();
        let (g4, t4) = tracker.finish(lost, 2, None).unwrap();
        assert_eq!(g4, 3);
        assert!(t4.is_none());
        let restored = tracker.begin().unwrap();
        let (g5, t5) = tracker.finish(restored, 3, Some(layout(1280))).unwrap();
        assert_eq!((g5, t5.unwrap().version), (4, 3));
        let stale_session = tracker.begin().unwrap();
        assert!(tracker.finish(stale_session, 2, None).is_err());
    }
}
