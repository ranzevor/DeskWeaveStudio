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
        BackendKind, CapabilitySnapshot, DisplayTopology, FakeDesktopSession, FeatureSet,
        FeatureStatus, PlatformArch, PlatformOs, TopologyCoverage, TrajectoryVersion,
    };

    let caps = CapabilitySnapshot {
        os: PlatformOs::Macos,
        arch: PlatformArch::Arm64,
        backend: BackendKind::MacosQuartz,
        backend_version: "0.1.0".to_owned(),
        generation: 1,
        topology_version: topology.as_ref().ok().map(DisplayTopology::version),
        topology_coverage: if topology.is_ok() {
            TopologyCoverage::All
        } else {
            TopologyCoverage::Unknown
        },
        trajectory_versions: vec![TrajectoryVersion::V1_0, TrajectoryVersion::V1_1],
        features: FeatureSet::all(FeatureStatus::unimplemented()),
    };
    Arc::new(FakeDesktopSession::new(caps, topology))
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
