//! Quartz display geometry and generation tracking.

use std::collections::HashMap;
use std::sync::Mutex;

use deskweave_platform_api::{
    AffineTransform2D, DisplayLocalTopology, DisplayTopology, LayoutRect, LocalDisplay,
    LocalTopologyCoverage, MAX_SAFE_INT, NativeSpace, PixelSize, PlatformError, ProbeDeadline,
    Rotation,
};

#[derive(Debug, Clone)]
struct Geometry {
    bounds: LayoutRect,
    mode_width: usize,
    mode_height: usize,
    pixel_width: usize,
    pixel_height: usize,
    rotation: f64,
}

#[derive(Debug, Clone)]
struct RawDisplay {
    id: String,
    mirror_of: Option<String>,
    primary: bool,
    geometry: Option<Geometry>,
}

fn invalid_geometry() -> PlatformError {
    PlatformError::new(
        "CAPABILITY_NOT_IMPLEMENTED",
        "无法核对 macOS 显示屏的完整坐标映射。",
    )
}

fn online_display_ids(status: i32, count: u32, ids: &[u32]) -> Result<&[u32], PlatformError> {
    if status != 0 || count >= ids.len() as u32 {
        return Err(invalid_geometry());
    }
    Ok(&ids[..count as usize])
}

fn rotation(degrees: f64) -> Result<Rotation, PlatformError> {
    if !degrees.is_finite() {
        return Err(invalid_geometry());
    }
    let normalized = degrees.rem_euclid(360.0);
    for (angle, rotation) in [
        (0.0, Rotation::Deg0),
        (90.0, Rotation::Deg90),
        (180.0, Rotation::Deg180),
        (270.0, Rotation::Deg270),
        (360.0, Rotation::Deg0),
    ] {
        if (normalized - angle).abs() < 0.001 {
            return Ok(rotation);
        }
    }
    Err(invalid_geometry())
}

fn local_display(
    raw: &RawDisplay,
    output_names: Vec<String>,
) -> Result<LocalDisplay, PlatformError> {
    let g = raw.geometry.as_ref().ok_or_else(invalid_geometry)?;
    g.bounds.validate()?;
    if g.mode_width == 0 || g.mode_height == 0 || g.pixel_width == 0 || g.pixel_height == 0 {
        return Err(invalid_geometry());
    }
    let rotation = rotation(g.rotation)?;
    // Quartz mode dimensions can be reported in the mode's unrotated orientation.
    // Match the logical mode aspect ratio to the current global bounds before using
    // backing pixels. Never infer the backing scale from a Retina flag.
    let bounds_ratio = g.bounds.width / g.bounds.height;
    let mode_ratio = g.mode_width as f64 / g.mode_height as f64;
    let close = |a: f64, b: f64| (a - b).abs() <= 0.000_001 * a.abs().max(b.abs());
    let swapped = if close(bounds_ratio, mode_ratio) {
        false
    } else if matches!(rotation, Rotation::Deg90 | Rotation::Deg270)
        && close(bounds_ratio, 1.0 / mode_ratio)
    {
        true
    } else {
        return Err(invalid_geometry());
    };
    let (width, height) = if swapped {
        (g.pixel_height, g.pixel_width)
    } else {
        (g.pixel_width, g.pixel_height)
    };
    let pixel_size = PixelSize {
        width: i64::try_from(width).map_err(|_| invalid_geometry())?,
        height: i64::try_from(height).map_err(|_| invalid_geometry())?,
    };
    pixel_size.validate()?;
    let transform = AffineTransform2D([
        g.bounds.width / pixel_size.width as f64,
        0.0,
        0.0,
        g.bounds.height / pixel_size.height as f64,
        g.bounds.x,
        g.bounds.y,
    ]);
    transform.validate()?;
    Ok(LocalDisplay {
        display_id: format!("quartz:{}", raw.id),
        name: format!("Quartz display {}", raw.id),
        output_names,
        pixel_size,
        layout_bounds: Some(g.bounds),
        rotation,
        primary: Some(raw.primary),
        pixel_to_native: Some(transform),
    })
}

fn topology(raw: Vec<RawDisplay>) -> Result<DisplayLocalTopology, PlatformError> {
    if raw.is_empty() || raw.len() > 64 {
        return Err(invalid_geometry());
    }
    let mut by_id = HashMap::new();
    for display in &raw {
        if display.id.is_empty() || by_id.insert(display.id.as_str(), display).is_some() {
            return Err(invalid_geometry());
        }
    }
    let mut outputs: HashMap<&str, Vec<String>> = HashMap::new();
    for display in &raw {
        let root = display.mirror_of.as_deref().unwrap_or(&display.id);
        let master = by_id.get(root).ok_or_else(invalid_geometry)?;
        if master.mirror_of.is_some() || (display.mirror_of.is_some() && display.primary) {
            return Err(invalid_geometry());
        }
        outputs
            .entry(root)
            .or_default()
            .push(format!("quartz:{}", display.id));
    }
    let mut displays = Vec::new();
    for root in raw.iter().filter(|display| display.mirror_of.is_none()) {
        let mut names = outputs
            .remove(root.id.as_str())
            .ok_or_else(invalid_geometry)?;
        names.sort();
        displays.push(local_display(root, names)?);
    }
    if displays
        .iter()
        .filter(|display| display.primary == Some(true))
        .count()
        != 1
    {
        return Err(invalid_geometry());
    }
    displays.sort_by(|a, b| a.display_id.cmp(&b.display_id));
    let topology = DisplayLocalTopology {
        version: 0,
        native_space: NativeSpace::QuartzPoints,
        coverage: LocalTopologyCoverage::All,
        displays,
    };
    topology.validate()?;
    Ok(topology)
}

#[derive(Default)]
struct State {
    version: u64,
    invalidation: u64,
    last: Option<(u32, u64, DisplayLocalTopology)>,
}

#[derive(Default)]
pub(super) struct Tracker {
    state: Mutex<State>,
    #[cfg(target_os = "macos")]
    watch: std::sync::OnceLock<Result<native::Watch, PlatformError>>,
}

impl Tracker {
    pub(super) fn invalidate(&self) {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        state.invalidation = state.invalidation.saturating_add(1);
        state.last = None;
    }

    pub(super) fn revision(&self) -> u64 {
        self.state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .invalidation
    }

    pub(super) fn invalidate_if_current(&self, expected: u64) {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if state.invalidation == expected {
            state.invalidation = state.invalidation.saturating_add(1);
            state.last = None;
        }
    }

    // None is a successful native observation with no active displays.
    // A caller's timeout or cancellation is not evidence of a desktop change.
    pub(super) fn read_observation(
        &self,
        probe: &ProbeDeadline,
        read: impl FnOnce(u64, &mut u64) -> Result<Option<DisplayTopology>, PlatformError>,
    ) -> Result<DisplayTopology, PlatformError> {
        probe.check()?;
        let expected = self.revision();
        let mut current = expected;
        let result = match read(expected, &mut current) {
            Ok(Some(topology)) => probe.check().map(|()| topology),
            Ok(None) => {
                self.record_empty_observation(expected, probe)?;
                return Err(PlatformError::new(
                    "NO_ACTIVE_DISPLAYS",
                    "当前 macOS 会话没有活动显示区域。",
                ));
            }
            Err(error) => Err(error),
        };
        if result.is_err() && probe.check().is_ok() {
            self.invalidate_if_current(current);
        }
        result
    }

    fn record_empty_observation(
        &self,
        expected: u64,
        probe: &ProbeDeadline,
    ) -> Result<(), PlatformError> {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        probe.check()?;
        if expected == u64::MAX || state.invalidation != expected {
            return Err(PlatformError::new(
                "DISPLAY_TOPOLOGY_CHANGED",
                "显示拓扑查询期间会话已失效。",
            ));
        }
        state.invalidation += 1;
        state.last = None;
        Ok(())
    }

    pub(super) fn if_current<T>(
        &self,
        version: Option<u64>,
        commit: impl FnOnce() -> T,
    ) -> Option<T> {
        let state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if state.last.as_ref().map(|(_, _, layout)| layout.version) == version {
            Some(commit())
        } else {
            None
        }
    }
    // Quartz's reconfiguration callback fences the verified layout. A cache hit
    // still advances the read fence so an older failed probe cannot clear it.
    fn cached(
        &self,
        expected: u64,
        session: u32,
        revision: u64,
    ) -> Result<Option<(DisplayTopology, u64)>, PlatformError> {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if expected == u64::MAX || state.invalidation == u64::MAX {
            return Err(PlatformError::new(
                "DISPLAY_TOPOLOGY_CHANGED",
                "显示拓扑查询栅栏已耗尽。",
            ));
        }
        if let Some((old_session, old_revision, layout)) = &state.last
            && *old_session == session
            && *old_revision == revision
        {
            let topology = DisplayTopology::DisplayLocal(layout.clone());
            state.invalidation += 1;
            return Ok(Some((topology, state.invalidation)));
        }
        if state.invalidation != expected {
            return Err(PlatformError::new(
                "DISPLAY_TOPOLOGY_CHANGED",
                "显示拓扑查询期间会话已失效。",
            ));
        }
        Ok(None)
    }
    fn observe(
        &self,
        expected: u64,
        session: u32,
        revision: u64,
        raw: Vec<RawDisplay>,
    ) -> Result<DisplayTopology, PlatformError> {
        let mut layout = topology(raw)?;
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if state.invalidation != expected || expected == u64::MAX {
            return Err(PlatformError::new(
                "DISPLAY_TOPOLOGY_CHANGED",
                "显示拓扑查询期间会话已失效。",
            ));
        }
        let unchanged = state
            .last
            .as_ref()
            .is_some_and(|(old_session, old_revision, old)| {
                *old_session == session
                    && *old_revision == revision
                    && old.displays == layout.displays
            });
        if !unchanged {
            state.version = state
                .version
                .checked_add(1)
                .filter(|v| *v <= MAX_SAFE_INT)
                .ok_or_else(|| {
                    PlatformError::new("CAPABILITY_NOT_IMPLEMENTED", "显示拓扑版本已耗尽。")
                })?;
        }
        // Fence older in-flight reads even when their layout matched this one.
        state.invalidation = state.invalidation.saturating_add(1);
        layout.version = state.version;
        state.last = Some((session, revision, layout.clone()));
        Ok(DisplayTopology::DisplayLocal(layout))
    }
}

#[cfg(target_os = "macos")]
mod native;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn online_display_ids_use_the_reported_count() {
        let ids = [11_u32, 12];
        assert!(online_display_ids(0, 0, &ids).unwrap().is_empty());
        assert_eq!(online_display_ids(0, 1, &ids).unwrap(), &[11]);
        let capacity = ids.len() as u32;
        for (status, count) in [(1, 0), (0, capacity), (0, capacity + 1)] {
            assert_eq!(
                online_display_ids(status, count, &ids).unwrap_err().code,
                "CAPABILITY_NOT_IMPLEMENTED"
            );
        }
    }

    fn display(id: &str, x: f64, y: f64, rotation: f64) -> RawDisplay {
        RawDisplay {
            id: id.to_owned(),
            mirror_of: None,
            primary: id == "main",
            geometry: Some(Geometry {
                bounds: LayoutRect {
                    x,
                    y,
                    width: 1920.0,
                    height: 1080.0,
                },
                mode_width: 1920,
                mode_height: 1080,
                pixel_width: 3840,
                pixel_height: 2160,
                rotation,
            }),
        }
    }

    #[test]
    fn cached_layout_requires_the_verified_session_and_revision() {
        let tracker = Tracker::default();
        let initial = tracker
            .observe(
                tracker.revision(),
                7,
                11,
                vec![display("main", 0.0, 0.0, 0.0)],
            )
            .unwrap();
        let before = tracker.revision();
        let (cached, fence) = tracker.cached(before, 7, 11).unwrap().unwrap();
        assert_eq!(cached, initial);
        assert_eq!(tracker.revision(), fence);
        assert!(fence > before);
        // A failed older read cannot invalidate a newer cache hit.
        tracker.invalidate_if_current(before);
        assert_eq!(tracker.if_current(Some(initial.version()), || ()), Some(()));
        assert!(tracker.cached(tracker.revision(), 8, 11).unwrap().is_none());
        assert!(tracker.cached(tracker.revision(), 7, 12).unwrap().is_none());
        tracker.invalidate();
        assert!(tracker.cached(tracker.revision(), 7, 11).unwrap().is_none());
        let recovered = tracker
            .observe(
                tracker.revision(),
                7,
                11,
                vec![display("main", 0.0, 0.0, 0.0)],
            )
            .unwrap();
        assert!(recovered.version() > initial.version());
    }
    #[test]
    fn cancelled_or_expired_reads_preserve_the_last_verified_layout() {
        use deskweave_platform_api::{ProbeCancel, ProbeDeadline};
        use std::time::{Duration, Instant};

        let tracker = Tracker::default();
        let raw = || vec![display("main", 0.0, 0.0, 0.0)];
        let initial = tracker.observe(tracker.revision(), 1, 1, raw()).unwrap();
        let cancel = ProbeCancel::new();
        cancel.cancel();
        let cancelled = ProbeDeadline::new(None, Some(cancel));
        assert!(
            tracker
                .read_observation(&cancelled, |_, _| panic!("cancelled read started"))
                .is_err()
        );
        let expired = ProbeDeadline::new(Some(Instant::now() - Duration::from_secs(1)), None);
        assert!(
            tracker
                .read_observation(&expired, |_, _| panic!("expired read started"))
                .is_err()
        );

        let cancel = ProbeCancel::new();
        let during = ProbeDeadline::new(None, Some(cancel.clone()));
        assert!(
            tracker
                .read_observation(&during, |_, _| {
                    cancel.cancel();
                    Err(PlatformError::session_unavailable(
                        "synthetic cancelled probe",
                    ))
                })
                .is_err()
        );
        assert_eq!(tracker.if_current(Some(initial.version()), || ()), Some(()));
        assert_eq!(
            tracker.observe(tracker.revision(), 1, 1, raw()).unwrap(),
            initial
        );
    }

    #[test]
    fn late_failure_cannot_invalidate_a_newer_successful_read() {
        use deskweave_platform_api::ProbeDeadline;

        let tracker = Tracker::default();
        let raw = || vec![display("main", 0.0, 0.0, 0.0)];
        let initial = tracker.observe(tracker.revision(), 1, 1, raw()).unwrap();
        let result = tracker.read_observation(&ProbeDeadline::unlimited(), |expected, _| {
            tracker.observe(expected, 1, 1, raw())?;
            Err(PlatformError::session_unavailable(
                "synthetic stale failure",
            ))
        });
        assert!(result.is_err());
        assert_eq!(tracker.if_current(Some(initial.version()), || ()), Some(()));
        assert_eq!(
            tracker.observe(tracker.revision(), 1, 1, raw()).unwrap(),
            initial
        );

        let result = tracker.read_observation(&ProbeDeadline::unlimited(), |_, _| {
            Err(PlatformError::session_unavailable(
                "synthetic observed failure",
            ))
        });
        assert!(result.is_err());
        assert!(tracker.if_current(Some(initial.version()), || ()).is_none());
        assert!(
            tracker
                .observe(tracker.revision(), 1, 1, raw())
                .unwrap()
                .version()
                > initial.version()
        );
    }

    #[test]
    fn verified_empty_observations_require_current_fence_and_budget() {
        use deskweave_platform_api::ProbeCancel;

        let tracker = Tracker::default();
        let probe = ProbeDeadline::unlimited();
        let raw = || vec![display("main", 0.0, 0.0, 0.0)];
        let initial = tracker
            .read_observation(&probe, |expected, current| {
                let layout = tracker.observe(expected, 1, 1, raw())?;
                *current = expected + 1;
                Ok(Some(layout))
            })
            .unwrap();
        let before_empty = tracker.revision();
        let empty = tracker
            .read_observation(&probe, |_, _| Ok(None))
            .unwrap_err();
        assert_eq!(empty.code, "NO_ACTIVE_DISPLAYS");
        assert_eq!(tracker.revision(), before_empty + 1);
        assert!(tracker.if_current(Some(initial.version()), || ()).is_none());

        let mut newer = None;
        let stale = tracker
            .read_observation(&probe, |expected, _| {
                newer = Some(tracker.observe(expected, 1, 1, raw())?.version());
                Ok(None)
            })
            .unwrap_err();
        assert_eq!(stale.code, "DISPLAY_TOPOLOGY_CHANGED");
        let newer = newer.unwrap();
        assert!(newer > initial.version());
        assert_eq!(tracker.if_current(Some(newer), || ()), Some(()));

        let cancel = ProbeCancel::new();
        let during = ProbeDeadline::new(None, Some(cancel.clone()));
        let cancelled = tracker
            .read_observation(&during, |_, _| {
                cancel.cancel();
                Ok(None)
            })
            .unwrap_err();
        assert_eq!(cancelled.code, "SESSION_UNAVAILABLE");
        assert_eq!(tracker.if_current(Some(newer), || ()), Some(()));
    }

    #[test]
    fn mixed_scale_rotation_and_mirroring_use_current_screen_coordinates() {
        let main = display("main", 0.0, 0.0, 0.0);
        let mut portrait = display("portrait", -900.0, -120.0, 90.0);
        let geo = portrait.geometry.as_mut().unwrap();
        geo.bounds.width = 900.0;
        geo.bounds.height = 1600.0;
        geo.mode_width = 1600;
        geo.mode_height = 900;
        geo.pixel_width = 3200;
        geo.pixel_height = 1800;
        let mirror = RawDisplay {
            id: "mirror".to_owned(),
            mirror_of: Some("main".to_owned()),
            primary: false,
            geometry: None,
        };
        let topo = topology(vec![portrait, mirror, main]).unwrap();
        assert_eq!(topo.displays.len(), 2);
        let main = topo
            .displays
            .iter()
            .find(|d| d.display_id == "quartz:main")
            .unwrap();
        assert_eq!(main.output_names, ["quartz:main", "quartz:mirror"]);
        let portrait = topo
            .displays
            .iter()
            .find(|d| d.display_id == "quartz:portrait")
            .unwrap();
        assert_eq!(
            portrait.pixel_size,
            PixelSize {
                width: 1800,
                height: 3200
            }
        );
        assert_eq!(portrait.rotation, Rotation::Deg90);
        assert_eq!(
            portrait
                .pixel_to_native
                .unwrap()
                .pixel_to_native(100.0, 200.0)
                .unwrap(),
            (-850.0, -20.0)
        );
    }

    #[test]
    fn capability_snapshot_rechecks_session_after_a_concurrent_invalidation() {
        use std::sync::atomic::{AtomicBool, Ordering};
        use std::sync::{Arc, Barrier};
        use std::thread;

        use crate::{
            MacOsBackend, MacOsPermissionFacts, MacOsProbeState, MacOsSessionFacts, PermissionGrant,
        };
        use deskweave_platform_api::{PlatformArch, ProbeDeadline};

        let granted = Arc::new(AtomicBool::new(true));
        let observed = Arc::clone(&granted);
        let backend = Arc::new(
            MacOsBackend::with_probe(PlatformArch::X64, move || {
                let permission = if observed.load(Ordering::SeqCst) {
                    PermissionGrant::Granted
                } else {
                    PermissionGrant::Denied
                };
                MacOsProbeState {
                    session: MacOsSessionFacts {
                        graphical_session: true,
                    },
                    permissions: MacOsPermissionFacts {
                        screen_recording: permission,
                        input_monitoring: permission,
                        accessibility: permission,
                    },
                }
            })
            .with_isolated_executor(),
        );
        let barrier = Arc::new(Barrier::new(2));
        let worker_barrier = Arc::clone(&barrier);
        let worker_backend = Arc::clone(&backend);
        let worker = thread::spawn(move || {
            worker_barrier.wait();
            granted.store(false, Ordering::SeqCst);
            worker_backend.invalidate();
            worker_barrier.wait();
        });
        let mut attempts = 0;
        let snapshot = backend
            .capabilities_with_topology_probe(&ProbeDeadline::unlimited(), |probe| {
                probe.check()?;
                let tracker = &backend.topology_tracker;
                let topology = tracker.observe(
                    tracker.revision(),
                    1,
                    1,
                    vec![display("main", 0.0, 0.0, 0.0)],
                )?;
                attempts += 1;
                if attempts == 1 {
                    barrier.wait();
                    barrier.wait();
                }
                Ok(topology)
            })
            .unwrap();
        worker.join().unwrap();
        assert_eq!(attempts, 2);
        assert_eq!(snapshot.topology_version, Some(2));
        assert_eq!(
            snapshot.features.input_keyboard,
            crate::project_permission(PermissionGrant::Denied)
        );
    }

    #[test]
    fn capability_snapshot_does_not_publish_a_superseded_topology() {
        use crate::{
            MacOsBackend, MacOsPermissionFacts, MacOsProbeState, MacOsSessionFacts, PermissionGrant,
        };
        use deskweave_platform_api::{PlatformArch, ProbeDeadline};

        let backend = MacOsBackend::with_probe(PlatformArch::X64, || MacOsProbeState {
            session: MacOsSessionFacts {
                graphical_session: true,
            },
            permissions: MacOsPermissionFacts {
                screen_recording: PermissionGrant::Granted,
                input_monitoring: PermissionGrant::Granted,
                accessibility: PermissionGrant::Granted,
            },
        })
        .with_isolated_executor();
        let mut attempts = 0;
        let snapshot = backend
            .capabilities_with_topology_probe(&ProbeDeadline::unlimited(), |_| {
                let tracker = &backend.topology_tracker;
                let version = if attempts == 0 { 0.0 } else { 100.0 };
                let observed = tracker.observe(
                    tracker.revision(),
                    1,
                    1,
                    vec![display("main", version, 0.0, 0.0)],
                )?;
                if attempts == 0 {
                    tracker.observe(
                        tracker.revision(),
                        1,
                        1,
                        vec![display("main", 100.0, 0.0, 0.0)],
                    )?;
                }
                attempts += 1;
                Ok(observed)
            })
            .unwrap();
        assert_eq!(attempts, 2);
        assert_eq!(snapshot.topology_version, Some(2));
    }

    #[test]
    fn capability_generation_tracks_topology_availability_and_changes() {
        let mut state = crate::TrackedMacOsState {
            last_observation: None,
            last_topology: None,
            generation: 1,
            invalidation_revision: 0,
            applied_invalidation_revision: 0,
        };
        assert_eq!(state.observe_topology(Some(1)), 1);
        assert_eq!(state.observe_topology(Some(1)), 1);
        assert_eq!(state.observe_topology(Some(2)), 2);
        assert_eq!(state.observe_topology(None), 3);
        assert_eq!(state.observe_topology(Some(2)), 4);
    }
    #[test]
    fn generation_tracks_reconfiguration_session_and_invalidation() {
        let tracker = Tracker::default();
        let raw = || vec![display("main", 0.0, 0.0, 0.0)];
        let version = |session, rev| {
            tracker
                .observe(tracker.revision(), session, rev, raw())
                .unwrap()
                .version()
        };
        assert_eq!(version(1, 1), 1);
        assert_eq!(version(1, 1), 1);
        assert_eq!(version(1, 2), 2);
        assert_eq!(version(2, 2), 3);
        let old = tracker.revision();
        tracker.invalidate();
        assert_eq!(
            tracker.observe(old, 2, 2, raw()).unwrap_err().code,
            "DISPLAY_TOPOLOGY_CHANGED"
        );
        assert_eq!(version(2, 2), 4);
    }

    #[test]
    fn rejects_ambiguous_or_invalid_geometry_and_mirror_links() {
        let mut bad = display("main", 0.0, 0.0, 45.0);
        assert!(topology(vec![bad.clone()]).is_err());
        bad.geometry.as_mut().unwrap().rotation = 0.0;
        bad.geometry.as_mut().unwrap().mode_width = 123;
        assert!(topology(vec![bad.clone()]).is_err());
        bad.geometry.as_mut().unwrap().mode_width = 1920;
        let mirror = RawDisplay {
            id: "other".to_owned(),
            mirror_of: Some("missing".to_owned()),
            primary: false,
            geometry: None,
        };
        assert!(topology(vec![bad.clone(), mirror]).is_err());
        assert!(topology(vec![bad.clone(), bad]).is_err());
    }
}
