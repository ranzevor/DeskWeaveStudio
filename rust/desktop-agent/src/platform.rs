use std::sync::Arc;

use deskweave_platform_api::DesktopSession;

#[cfg(any(test, feature = "test-authority"))]
pub(crate) fn fake_desktop(
    topology: Result<
        deskweave_platform_api::DisplayTopology,
        deskweave_platform_api::PlatformError,
    >,
) -> Arc<dyn DesktopSession> {
    use deskweave_platform_api::{
        BackendKind, CapabilitySnapshot, DisplaySelection, DisplayTopology, FakeDesktopSession,
        FeatureSet, FeatureStatus, LocalTopologyCoverage, PlatformArch, PlatformOs,
        TargetDescriptor, TargetKind, TargetToken, TopologyCoverage, TrajectoryVersion,
    };

    let caps = CapabilitySnapshot {
        os: PlatformOs::Macos,
        arch: PlatformArch::Arm64,
        backend: BackendKind::MacosQuartz,
        backend_version: "0.1.0".to_owned(),
        generation: 1,
        topology_version: topology.as_ref().ok().map(DisplayTopology::version),
        topology_coverage: match &topology {
            Ok(DisplayTopology::DisplayLocal(t))
                if t.coverage == LocalTopologyCoverage::Selected =>
            {
                TopologyCoverage::Selected
            }
            Ok(_) => TopologyCoverage::All,
            Err(_) => TopologyCoverage::Unknown,
        },
        trajectory_versions: vec![TrajectoryVersion::V1_0, TrajectoryVersion::V1_1],
        features: FeatureSet::all(FeatureStatus::unimplemented()),
    };
    let mut grants = Vec::new();
    if let Ok(DisplayTopology::DisplayLocal(t)) = &topology {
        let original = Arc::new(DisplayTopology::DisplayLocal(t.clone()));
        let mut register = |key: &str, name: &str, kind, display_id| {
            grants.push((
                format!("topology-grant-{key}"),
                TargetDescriptor {
                    token: TargetToken(format!("topology-target-{key}")),
                    display_name: name.to_owned(),
                    kind,
                    target_version: t.version.to_string(),
                    expires_at: "2099-01-01T00:00:00Z".to_owned(),
                },
                DisplaySelection {
                    topology: Arc::clone(&original),
                    display_id,
                },
            ));
        };
        if t.coverage == LocalTopologyCoverage::All {
            register("desktop", "全部显示屏", TargetKind::Desktop, None);
        }
        for display in &t.displays {
            register(
                &format!("display-{}", display.display_id),
                &display.name,
                TargetKind::Display,
                Some(display.display_id.clone()),
            );
        }
    }
    Arc::new(FakeDesktopSession::new(caps, topology).with_selection_only_grants(grants))
}

pub(crate) fn current_session(wayland_backend: Option<&str>) -> Arc<dyn DesktopSession> {
    #[cfg(windows)]
    {
        let _ = wayland_backend;
        Arc::new(deskweave_platform_windows::WindowsBackend::detect())
    }
    #[cfg(target_os = "macos")]
    {
        let _ = wayland_backend;
        Arc::new(deskweave_platform_macos::MacOsBackend::detect())
    }
    #[cfg(target_os = "linux")]
    {
        use deskweave_platform_linux_wayland::{LinuxDesktopSession, WaylandBackendMode};

        let override_mode = wayland_backend.and_then(WaylandBackendMode::parse);
        Arc::new(LinuxDesktopSession::detect(override_mode))
    }
    #[cfg(not(any(windows, target_os = "macos", target_os = "linux")))]
    {
        compile_error!("unsupported target OS for deskweave-agent");
    }
}
