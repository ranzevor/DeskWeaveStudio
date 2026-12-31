use std::sync::{Arc, Mutex, OnceLock};

use deskweave_platform_api::DisplayLocalTopology;
use deskweave_platform_api::{
    BackendKind, CapabilitySnapshot, CaptureSource, CredentialStore, DesktopSession,
    DisplayTopology, EmergencyControl, FeatureReason, FeatureSet, FeatureStatus, InputClock,
    InputEmitter, InputRecorder, MAX_SAFE_INT, NextAction, PausePoint, PlatformArch, PlatformError,
    PlatformOs, ProbeDeadline, TargetBinding, TopologyCoverage, TrajectoryVersion,
    UnimplementedPorts,
};
#[cfg(target_os = "linux")]
use deskweave_platform_api::{
    CleanupOutcome, HeldInput, NativeInputAction, SubmissionOutcome, TargetToken,
};
use deskweave_platform_linux_x11::{
    X11Display, X11Emergency, X11SocketIdentity, X11TopologyTracker,
};

#[cfg(target_os = "linux")]
mod portal_emergency;

/// Async-signal-safe local request to retry a previously refused Portal shortcut binding.
#[cfg(target_os = "linux")]
pub fn request_wayland_shortcut_retry() {
    portal_emergency::LOCAL_RETRY.signal();
}

pub const BACKEND_VERSION: &str = "0.1.0";

/// Explicit or automatic selection between `linux-wayland-portal` and `linux-wayland-compositor`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum WaylandBackendMode {
    /// Selects `linux-wayland-compositor` when a verified compositor integration socket is present,
    /// otherwise selects `linux-wayland-portal`.
    #[default]
    Auto,
    /// Forces the Portal backend (`linux-wayland-portal`).
    Portal,
    /// Forces the compositor-specific backend (`linux-wayland-compositor`).
    Compositor,
}

impl WaylandBackendMode {
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "auto" => Some(Self::Auto),
            "portal" => Some(Self::Portal),
            "compositor" => Some(Self::Compositor),
            _ => None,
        }
    }

    pub fn from_env() -> Self {
        std::env::var("DESKWEAVE_WAYLAND_BACKEND")
            .ok()
            .and_then(|value| Self::parse(&value))
            .unwrap_or_default()
    }
}

/// Stable kernel identity for a verified local Unix socket endpoint.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SocketEndpointId {
    pub dev: u64,
    pub ino: u64,
    pub ctime: i64,
    pub ctime_nsec: i64,
}

/// Read-only facts gathered from Linux login session metadata and real display/portal sockets.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct LinuxSessionFacts {
    pub logind_session_type: Option<String>,
    pub logind_session_id: Option<String>,
    pub logind_session_active: Option<bool>,
    pub xdg_session_type: Option<String>,
    pub wayland_display: Option<String>,
    pub wayland_socket_present: bool,
    pub wayland_endpoint: Option<SocketEndpointId>,
    pub portal_available: bool,
    pub portal_endpoint: Option<SocketEndpointId>,
    pub portal_bus_path: Option<std::path::PathBuf>,
    pub portal_bus_guid: Option<String>,
    pub wayland_socket_path: Option<std::path::PathBuf>,
    pub x11_display: Option<String>,
    pub x11_socket_present: bool,
    pub x11_endpoint: Option<SocketEndpointId>,
    pub wayland_backend_mode: WaylandBackendMode,
    pub compositor_endpoint_present: bool,
    pub compositor_endpoint: Option<SocketEndpointId>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SelectedLinuxBackend {
    WaylandPortal {
        active: bool,
        portal_available: bool,
    },
    WaylandCompositor {
        active: bool,
    },
    X11 {
        active: bool,
    },
    Inactive,
}

fn normalized_type(value: Option<&str>) -> Option<&str> {
    let trimmed = value?.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed)
    }
}

/// Selects the real Linux desktop backend without trusting `DISPLAY` alone.
///
/// Precedence rules (aligned with `docs/development/engineering.md` and `docs/architecture/platforms.md`):
/// 1. Real Wayland session (`logind`/`XDG_SESSION_TYPE == wayland` or live Wayland socket) takes
///    precedence even when `DISPLAY` is also set (XWayland).
/// 2. Within Wayland, `linux-wayland-compositor` is chosen when `WaylandBackendMode::Compositor`
///    is requested or when `WaylandBackendMode::Auto` observes a verified compositor integration
///    socket; otherwise `linux-wayland-portal` is selected with its live Portal bus state.
/// 3. Explicit `tty` / `unspecified` sessions without an active Wayland socket are inactive,
///    even if a stale `DISPLAY` environment variable is present.
/// 4. X11 is selected only when session metadata indicates `x11` (and no active Wayland socket).
pub fn select_linux_session(facts: &LinuxSessionFacts) -> SelectedLinuxBackend {
    let session_type = normalized_type(facts.logind_session_type.as_deref())
        .or_else(|| normalized_type(facts.xdg_session_type.as_deref()));

    let wayland_present = facts.wayland_socket_present || facts.wayland_endpoint.is_some();
    let wayland_active = wayland_present && facts.logind_session_active != Some(false);
    let portal_available = facts.portal_available || facts.portal_endpoint.is_some();
    let compositor_present =
        facts.compositor_endpoint_present || facts.compositor_endpoint.is_some();
    let x11_active = (facts.x11_socket_present || facts.x11_endpoint.is_some())
        && facts.logind_session_active != Some(false);

    let wayland_selected = matches!(session_type, Some("wayland")) || wayland_present;
    if wayland_selected {
        let use_compositor = match facts.wayland_backend_mode {
            WaylandBackendMode::Compositor => true,
            WaylandBackendMode::Portal => false,
            WaylandBackendMode::Auto => compositor_present,
        };
        return if use_compositor {
            SelectedLinuxBackend::WaylandCompositor {
                active: wayland_active,
            }
        } else {
            SelectedLinuxBackend::WaylandPortal {
                active: wayland_active,
                portal_available,
            }
        };
    }

    if matches!(session_type, Some("x11")) {
        return SelectedLinuxBackend::X11 { active: x11_active };
    }

    SelectedLinuxBackend::Inactive
}

/// Parses `TYPE=` from a systemd logind session file ONLY when `UID=` matches `expected_uid`.
pub fn parse_systemd_session_type(body: &str, expected_uid: u32) -> Option<String> {
    parse_systemd_session(body, expected_uid).0
}

fn parse_systemd_session(body: &str, expected_uid: u32) -> (Option<String>, Option<bool>) {
    let mut uid_matched = false;
    let mut session_type = None;
    let mut active = None;
    let mut closing = false;
    for line in body.lines() {
        if let Some(uid_raw) = line.strip_prefix("UID=") {
            if uid_raw.trim().parse::<u32>().ok() == Some(expected_uid) {
                uid_matched = true;
            }
        } else if let Some(type_raw) = line.strip_prefix("TYPE=") {
            let trimmed = type_raw.trim();
            if !trimmed.is_empty() {
                session_type = Some(trimmed.to_ascii_lowercase());
            }
        } else if let Some(value) = line.strip_prefix("ACTIVE=") {
            active = match value.trim() {
                "1" | "yes" => Some(true),
                "0" | "no" => Some(false),
                _ => None,
            };
        } else if let Some(value) = line.strip_prefix("STATE=") {
            closing = value.trim() == "closing";
        }
    }
    if uid_matched {
        (session_type, if closing { Some(false) } else { active })
    } else {
        (None, None)
    }
}

// The manager's state describes the per-user service, not the desktop served over Wayland.
#[cfg(any(target_os = "linux", test))]
fn login_desktop_hint(record: &str, uid: u32, wayland: bool) -> (Option<String>, Option<bool>) {
    if wayland
        && record
            .lines()
            .any(|line| matches!(line.trim(), "CLASS=manager" | "CLASS=manager-early"))
    {
        return (None, None);
    }
    parse_systemd_session(record, uid)
}

/// Validates a relative `WAYLAND_DISPLAY` socket name (single normal filename, no traversal).
pub fn is_safe_relative_wayland_display(display: &str) -> bool {
    !display.is_empty()
        && display.len() <= 255
        && display != "."
        && display != ".."
        && !display.bytes().any(|b| matches!(b, b'/' | b'\\' | 0))
}

fn is_valid_dbus_key(key: &str) -> bool {
    !key.is_empty()
        && key
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
}

fn is_dbus_optionally_escaped_byte(b: u8) -> bool {
    // D-Bus Server Addresses optionally-escaped byte set `[-0-9A-Za-z_/.\\*]` minus `\` for
    // path-separator safety; all other bytes (including spaces and non-ASCII) must be %-escaped.
    b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'/' | b'.' | b'*')
}

fn is_safe_dbus_unix_path_value(item: &str) -> bool {
    item.starts_with('/')
        && !item.split('/').any(|seg| seg == "..")
        && item.bytes().all(is_dbus_optionally_escaped_byte)
}

fn is_safe_dbus_param_value(item: &str) -> bool {
    let bytes = item.as_bytes();
    if bytes.is_empty() {
        return false;
    }
    let mut idx = 0;
    while idx < bytes.len() {
        let b = bytes[idx];
        if is_dbus_optionally_escaped_byte(b) {
            idx += 1;
            continue;
        }
        if b == b'%' && idx + 2 < bytes.len() {
            let hi = bytes[idx + 1];
            let lo = bytes[idx + 2];
            if hi.is_ascii_hexdigit() && lo.is_ascii_hexdigit() && !(hi == b'0' && lo == b'0') {
                idx += 3;
                continue;
            }
        }
        return false;
    }
    true
}

/// Extracts all safe absolute filesystem Unix socket paths from `DBUS_SESSION_BUS_ADDRESS`
/// (e.g. `unix:path=/run/user/1000/bus,guid=...;unix:path=/run/user/1000/bus2`).
///
/// Mirrors the Python launcher sanitizer and fails closed (`Vec::new()`) if any entry is malformed,
/// contains control characters, uses mutually exclusive `unix:` locator keys (`path` combined with
/// `abstract`/`tmpdir`/`dir`/`runtime`), has duplicate `path=` keys, or contains bytes outside the
/// D-Bus optionally-escaped set (`[-0-9A-Za-z_/.*]`), percent escapes in `unix:path=`, backslashes,
/// or `..` traversal. Accepts a single trailing `;` and parameterless non-unix fallback transports
/// (such as `autolaunch:`).
pub fn parse_dbus_unix_socket_paths(address: &str) -> Vec<&str> {
    parse_bus_addresses(address)
        .into_iter()
        .map(|entry| entry.path)
        .collect()
}

#[derive(Debug, PartialEq, Eq)]
struct BusAddress<'a> {
    path: &'a str,
    guid: Option<&'a str>,
}

fn parse_bus_addresses(address: &str) -> Vec<BusAddress<'_>> {
    if address.is_empty() || address.len() > 4096 || address.chars().any(char::is_control) {
        return Vec::new();
    }
    let body = address.strip_suffix(';').unwrap_or(address);
    if body.is_empty() {
        return Vec::new();
    }
    let mut paths = Vec::new();
    let mut entry_count = 0usize;
    for entry in body.split(';') {
        entry_count += 1;
        if entry.is_empty() || entry_count > 16 {
            return Vec::new();
        }
        let Some((transport, rest)) = entry.split_once(':') else {
            return Vec::new();
        };
        if transport.is_empty()
            || transport.len() > 32
            || !transport
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-'))
        {
            return Vec::new();
        }
        if rest.is_empty() {
            if transport == "unix" {
                return Vec::new();
            }
            continue;
        }
        let mut entry_path: Option<&str> = None;
        let mut guid = None;
        let mut seen_other_locator = false;
        for pair in rest.split(',') {
            let Some((key, item)) = pair.split_once('=') else {
                return Vec::new();
            };
            if !is_valid_dbus_key(key) || item.is_empty() {
                return Vec::new();
            }
            if transport == "unix" && key == "path" {
                if entry_path.is_some() || !is_safe_dbus_unix_path_value(item) {
                    return Vec::new();
                }
                entry_path = Some(item);
            } else {
                if !is_safe_dbus_param_value(item) {
                    return Vec::new();
                }
                if transport == "unix" && key == "guid" && guid.replace(item).is_some() {
                    return Vec::new();
                }
                if transport == "unix" && matches!(key, "abstract" | "tmpdir" | "dir" | "runtime") {
                    seen_other_locator = true;
                }
            }
        }
        if transport == "unix" && entry_path.is_some() && seen_other_locator {
            return Vec::new();
        }
        if let Some(path) = entry_path {
            paths.push(BusAddress { path, guid });
        }
    }
    paths
}

/// Extracts the first safe absolute filesystem Unix socket path from `DBUS_SESSION_BUS_ADDRESS`.
pub fn parse_dbus_unix_socket_path(address: &str) -> Option<&str> {
    parse_dbus_unix_socket_paths(address).into_iter().next()
}

/// Resolves the active D-Bus session bus socket endpoint for Wayland Portal.
///
/// Mirrors standard D-Bus client semantics: when `DBUS_SESSION_BUS_ADDRESS` is explicitly set
/// (any non-empty string, including unsupported addresses or sentinel markers), only safe
/// `unix:path=...` entries in that explicit address list are probed in order (never silently
/// falling back to `$XDG_RUNTIME_DIR/bus`); `$XDG_RUNTIME_DIR/bus` is consulted only when
/// `DBUS_SESSION_BUS_ADDRESS` is unset (`None`).
pub fn resolve_portal_bus_endpoint_with_deadline<T>(
    dbus_address: Option<&str>,
    probe: &ProbeDeadline,
    mut check_explicit_path: impl FnMut(&str, &ProbeDeadline) -> Result<Option<T>, PlatformError>,
    check_runtime_bus: impl FnOnce(&ProbeDeadline) -> Result<Option<T>, PlatformError>,
) -> Result<Option<T>, PlatformError> {
    resolve_bus_address(
        dbus_address,
        probe,
        |entry, p| check_explicit_path(entry.path, p),
        check_runtime_bus,
    )
}

fn resolve_bus_address<T>(
    dbus_address: Option<&str>,
    probe: &ProbeDeadline,
    mut check_explicit_path: impl FnMut(
        BusAddress<'_>,
        &ProbeDeadline,
    ) -> Result<Option<T>, PlatformError>,
    check_runtime_bus: impl FnOnce(&ProbeDeadline) -> Result<Option<T>, PlatformError>,
) -> Result<Option<T>, PlatformError> {
    probe.check()?;
    match dbus_address {
        Some(addr) => {
            for path in parse_bus_addresses(addr) {
                probe.check()?;
                if let Some(found) = check_explicit_path(path, probe)? {
                    return Ok(Some(found));
                }
            }
            Ok(None)
        }
        None => check_runtime_bus(probe),
    }
}

pub fn resolve_portal_bus_endpoint<T>(
    dbus_address: Option<&str>,
    mut check_explicit_path: impl FnMut(&str) -> Option<T>,
    check_runtime_bus: impl FnOnce() -> Option<T>,
) -> Option<T> {
    resolve_portal_bus_endpoint_with_deadline(
        dbus_address,
        &ProbeDeadline::unlimited(),
        |path, _| Ok(check_explicit_path(path)),
        |_| Ok(check_runtime_bus()),
    )
    .ok()
    .flatten()
}

/// Resolves whether a D-Bus session bus socket for Wayland Portal is available.
pub fn resolve_portal_bus_available(
    dbus_address: Option<&str>,
    mut check_explicit_path: impl FnMut(&str) -> bool,
    check_runtime_bus: impl FnOnce() -> bool,
) -> bool {
    resolve_portal_bus_endpoint(
        dbus_address,
        |path| check_explicit_path(path).then_some(()),
        || check_runtime_bus().then_some(()),
    )
    .is_some()
}

#[cfg(target_os = "linux")]
fn is_private_owned_dir(path: &std::path::Path, expected_uid: u32) -> bool {
    use std::fs;
    use std::os::unix::fs::MetadataExt;

    if !path.is_absolute()
        || path
            .components()
            .any(|c| matches!(c, std::path::Component::ParentDir))
    {
        return false;
    }
    match fs::symlink_metadata(path) {
        Ok(meta) => {
            meta.file_type().is_dir()
                && !meta.file_type().is_symlink()
                && meta.uid() == expected_uid
                && (meta.mode() & 0o077) == 0
        }
        Err(_) => false,
    }
}

#[cfg(target_os = "linux")]
fn verify_wayland_socket_with_deadline(
    display: &str,
    runtime_dir: Option<&str>,
    expected_uid: u32,
    probe: &ProbeDeadline,
) -> Result<Option<SocketEndpointId>, PlatformError> {
    use std::fs;
    use std::os::unix::fs::{FileTypeExt, MetadataExt};
    use std::path::{Component, Path, PathBuf};

    probe.check()?;
    if display.is_empty() || display.bytes().any(|b| b == 0) {
        return Ok(None);
    }
    let path = if Path::new(display).is_absolute() {
        let candidate = PathBuf::from(display);
        if candidate
            .components()
            .any(|c| matches!(c, Component::ParentDir))
        {
            return Ok(None);
        }
        let Some(parent) = candidate.parent() else {
            return Ok(None);
        };
        if !is_private_owned_dir(parent, expected_uid) {
            return Ok(None);
        }
        candidate
    } else {
        if !is_safe_relative_wayland_display(display) {
            return Ok(None);
        }
        let Some(runtime) = runtime_dir else {
            return Ok(None);
        };
        let runtime_path = Path::new(runtime);
        if !is_private_owned_dir(runtime_path, expected_uid) {
            return Ok(None);
        }
        runtime_path.join(display)
    };
    let read_identity = || {
        fs::symlink_metadata(&path)
            .ok()
            .filter(|meta| {
                meta.file_type().is_socket()
                    && !meta.file_type().is_symlink()
                    && meta.uid() == expected_uid
            })
            .map(|meta| SocketEndpointId {
                dev: meta.dev(),
                ino: meta.ino(),
                ctime: meta.ctime(),
                ctime_nsec: meta.ctime_nsec(),
            })
    };
    for _ in 0..2 {
        probe.check()?;
        let Some(before) = read_identity() else {
            return Ok(None);
        };
        if !deskweave_platform_linux_x11::probe_unix_stream_listening_with_deadline(&path, probe)? {
            return Ok(None);
        }
        probe.check()?;
        let Some(after) = read_identity() else {
            return Ok(None);
        };
        if before == after {
            return Ok(Some(after));
        }
    }
    Ok(None)
}

#[cfg(all(target_os = "linux", test))]
fn verify_wayland_socket(
    display: &str,
    runtime_dir: Option<&str>,
    expected_uid: u32,
) -> Option<SocketEndpointId> {
    verify_wayland_socket_with_deadline(
        display,
        runtime_dir,
        expected_uid,
        &ProbeDeadline::unlimited(),
    )
    .ok()
    .flatten()
}

#[cfg(target_os = "linux")]
pub fn probe_linux_session_facts_with_mode_and_deadline(
    override_mode: Option<WaylandBackendMode>,
    probe: &ProbeDeadline,
) -> Result<LinuxSessionFacts, PlatformError> {
    use std::env;
    use std::fs;
    use std::os::unix::fs::MetadataExt;

    probe.check()?;

    let read_env = |key: &str| {
        env::var(key)
            .ok()
            .map(|v| v.trim().to_owned())
            .filter(|v| !v.is_empty())
    };

    let current_euid = fs::metadata("/proc/self").ok().map(|meta| meta.uid());

    // Prefer kernel-authoritative `/proc/self/sessionid` over environment `XDG_SESSION_ID`.
    let session_id = fs::read_to_string("/proc/self/sessionid")
        .ok()
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty() && s != "0" && s != "4294967295")
        .or_else(|| read_env("XDG_SESSION_ID"));

    let logind_record = current_euid.and_then(|euid| {
        session_id
            .as_deref()
            .filter(|id| {
                !id.is_empty()
                    && id.len() <= 64
                    && id
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
            })
            .and_then(|id| fs::read_to_string(format!("/run/systemd/sessions/{id}")).ok())
            .map(|body| (body, euid))
    });

    probe.check()?;

    let xdg_session_type = read_env("XDG_SESSION_TYPE").map(|v| v.to_ascii_lowercase());
    let wayland_display = read_env("WAYLAND_DISPLAY");
    let xdg_runtime_dir = read_env("XDG_RUNTIME_DIR");
    let wayland_endpoint = match (current_euid, wayland_display.as_deref()) {
        (Some(euid), Some(disp)) => {
            verify_wayland_socket_with_deadline(disp, xdg_runtime_dir.as_deref(), euid, probe)?
        }
        _ => None,
    };

    probe.check()?;

    let (logind_session_type, logind_session_active) = logind_record
        .map(|(record, uid)| login_desktop_hint(&record, uid, wayland_endpoint.is_some()))
        .unwrap_or_default();

    // Preserve any non-empty DBUS_SESSION_BUS_ADDRESS verbatim (including whitespace-only or
    // sentinel values) so explicit configuration never silently falls back to $XDG_RUNTIME_DIR/bus.
    let dbus_address = env::var("DBUS_SESSION_BUS_ADDRESS")
        .ok()
        .filter(|v| !v.is_empty());
    let bus = match current_euid {
        Some(euid) => resolve_bus_address(
            dbus_address.as_deref(),
            probe,
            |entry, p| {
                Ok(
                    verify_wayland_socket_with_deadline(entry.path, None, euid, p)?.map(|id| {
                        (
                            id,
                            std::path::PathBuf::from(entry.path),
                            entry.guid.map(str::to_owned),
                        )
                    }),
                )
            },
            |p| {
                let Some(runtime) = xdg_runtime_dir.as_deref() else {
                    return Ok(None);
                };
                Ok(
                    verify_wayland_socket_with_deadline("bus", Some(runtime), euid, p)?
                        .map(|id| (id, std::path::Path::new(runtime).join("bus"), None)),
                )
            },
        )?,
        None => None,
    };
    let (portal_endpoint, portal_bus_path, portal_bus_guid) = match bus {
        Some((endpoint, path, guid)) => (Some(endpoint), Some(path), guid),
        None => (None, None, None),
    };
    let wayland_socket_path = wayland_endpoint.and_then(|_| {
        let display = std::path::Path::new(wayland_display.as_deref()?);
        if display.is_absolute() {
            Some(display.to_owned())
        } else {
            Some(std::path::Path::new(xdg_runtime_dir.as_deref()?).join(display))
        }
    });

    probe.check()?;

    let compositor_socket = read_env("DESKWEAVE_WAYLAND_COMPOSITOR_SOCKET");
    let compositor_endpoint = match (current_euid, compositor_socket.as_deref()) {
        (Some(euid), Some(sock)) => {
            verify_wayland_socket_with_deadline(sock, xdg_runtime_dir.as_deref(), euid, probe)?
        }
        _ => None,
    };

    probe.check()?;

    let x11_display = read_env("DISPLAY");
    let x11_endpoint = match x11_display.as_deref() {
        Some(disp) => deskweave_platform_linux_x11::x11_socket_identity_with_deadline(disp, probe)?
            .map(|id| SocketEndpointId {
                dev: id.dev,
                ino: id.ino,
                ctime: id.ctime,
                ctime_nsec: id.ctime_nsec,
            }),
        None => None,
    };

    let wayland_backend_mode = override_mode.unwrap_or_else(WaylandBackendMode::from_env);

    Ok(LinuxSessionFacts {
        logind_session_id: session_id.filter(|_| logind_session_type.is_some()),
        logind_session_type,
        logind_session_active,
        xdg_session_type,
        wayland_display,
        wayland_socket_present: wayland_endpoint.is_some(),
        wayland_endpoint,
        portal_available: portal_endpoint.is_some(),
        portal_endpoint,
        portal_bus_path,
        portal_bus_guid,
        wayland_socket_path,
        x11_display,
        x11_socket_present: x11_endpoint.is_some(),
        x11_endpoint,
        wayland_backend_mode,
        compositor_endpoint_present: compositor_endpoint.is_some(),
        compositor_endpoint,
    })
}

#[cfg(target_os = "linux")]
pub fn probe_linux_session_facts_with_mode(
    override_mode: Option<WaylandBackendMode>,
) -> LinuxSessionFacts {
    probe_linux_session_facts_with_mode_and_deadline(override_mode, &ProbeDeadline::unlimited())
        .unwrap_or_else(|_| LinuxSessionFacts {
            wayland_backend_mode: override_mode.unwrap_or_else(WaylandBackendMode::from_env),
            ..LinuxSessionFacts::default()
        })
}

#[cfg(not(target_os = "linux"))]
pub fn probe_linux_session_facts_with_mode_and_deadline(
    override_mode: Option<WaylandBackendMode>,
    probe: &ProbeDeadline,
) -> Result<LinuxSessionFacts, PlatformError> {
    probe.check()?;
    Ok(LinuxSessionFacts {
        wayland_backend_mode: override_mode.unwrap_or_else(WaylandBackendMode::from_env),
        ..LinuxSessionFacts::default()
    })
}

#[cfg(not(target_os = "linux"))]
pub fn probe_linux_session_facts_with_mode(
    override_mode: Option<WaylandBackendMode>,
) -> LinuxSessionFacts {
    LinuxSessionFacts {
        wayland_backend_mode: override_mode.unwrap_or_else(WaylandBackendMode::from_env),
        ..LinuxSessionFacts::default()
    }
}

pub fn probe_linux_session_facts_with_deadline(
    probe: &ProbeDeadline,
) -> Result<LinuxSessionFacts, PlatformError> {
    probe_linux_session_facts_with_mode_and_deadline(None, probe)
}

pub fn probe_linux_session_facts() -> LinuxSessionFacts {
    probe_linux_session_facts_with_mode(None)
}

pub fn build_portal_capabilities(
    arch: PlatformArch,
    session_active: bool,
    portal_available: bool,
    generation: u64,
) -> CapabilitySnapshot {
    let features = if !session_active {
        FeatureSet::all(FeatureStatus::session_unavailable())
    } else {
        let no_passive =
            FeatureStatus::unsupported(FeatureReason::NoPassiveCapture, NextAction::SwitchSession);
        let portal_feature = if portal_available {
            FeatureStatus::unimplemented()
        } else {
            FeatureStatus {
                state: deskweave_platform_api::FeatureState::SessionUnavailable,
                reason: FeatureReason::BackendUnavailable,
                next_action: NextAction::None,
            }
        };
        FeatureSet {
            capture_display: portal_feature,
            capture_window: portal_feature,
            record_pointer_absolute: no_passive,
            record_pointer_relative: no_passive,
            record_keyboard: no_passive,
            record_all_displays: no_passive,
            input_pointer_absolute: portal_feature,
            input_pointer_relative: portal_feature,
            input_keyboard: portal_feature,
            input_unicode_text: portal_feature,
            control_global_shortcut: portal_feature,
            control_focus_target: FeatureStatus::unsupported(
                FeatureReason::ProtocolMissing,
                NextAction::None,
            ),
        }
    };
    CapabilitySnapshot {
        os: PlatformOs::Linux,
        arch,
        backend: BackendKind::LinuxWaylandPortal,
        backend_version: BACKEND_VERSION.to_owned(),
        generation,
        topology_version: None,
        topology_coverage: TopologyCoverage::Unknown,
        trajectory_versions: vec![TrajectoryVersion::V1_0, TrajectoryVersion::V1_1],
        features,
    }
}

pub fn build_compositor_capabilities(
    arch: PlatformArch,
    session_active: bool,
    generation: u64,
) -> CapabilitySnapshot {
    let status = if session_active {
        FeatureStatus::unimplemented()
    } else {
        FeatureStatus::session_unavailable()
    };
    CapabilitySnapshot {
        os: PlatformOs::Linux,
        arch,
        backend: BackendKind::LinuxWaylandCompositor,
        backend_version: BACKEND_VERSION.to_owned(),
        generation,
        topology_version: None,
        topology_coverage: TopologyCoverage::Unknown,
        trajectory_versions: vec![TrajectoryVersion::V1_0, TrajectoryVersion::V1_1],
        features: FeatureSet::all(status),
    }
}

struct VersionedProbeInner<S> {
    last_state: Option<S>,
    generation: u64,
    probe_seq: u64,
    committed_seq: u64,
    invalidate_seq: u64,
    committed_invalidate_seq: u64,
}

struct VersionedProbeTracker<S> {
    inner: Mutex<VersionedProbeInner<S>>,
}

impl<S: Copy + Eq> VersionedProbeTracker<S> {
    fn new() -> Self {
        Self {
            inner: Mutex::new(VersionedProbeInner {
                last_state: None,
                generation: 1,
                probe_seq: 0,
                committed_seq: 0,
                invalidate_seq: 0,
                committed_invalidate_seq: 0,
            }),
        }
    }

    fn invalidate(&self) {
        let mut inner = self
            .inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        inner.invalidate_seq = inner.invalidate_seq.wrapping_add(1);
    }

    fn current(&self) -> (Option<S>, u64) {
        let inner = self
            .inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        (inner.last_state, inner.generation)
    }

    fn current_or(&self, fallback: S) -> (S, u64) {
        let (observed, generation) = self.current();
        (observed.unwrap_or(fallback), generation)
    }

    fn refresh_with_deadline(
        &self,
        probe: &ProbeDeadline,
        run_probe: &dyn Fn(&ProbeDeadline) -> Result<S, PlatformError>,
    ) -> Result<(S, u64), PlatformError> {
        probe.check()?;
        let (my_seq, seen_inv_seq) = {
            let mut inner = self
                .inner
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            inner.probe_seq = inner.probe_seq.saturating_add(1);
            (inner.probe_seq, inner.invalidate_seq)
        };
        let observed = run_probe(probe)?;
        probe.check()?;
        let mut inner = self
            .inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let effective = if my_seq > inner.committed_seq {
            let inv_pending = seen_inv_seq != inner.committed_invalidate_seq;
            match inner.last_state {
                None => {
                    inner.last_state = Some(observed);
                    inner.committed_invalidate_seq = seen_inv_seq;
                    inner.committed_seq = my_seq;
                }
                Some(prev) if prev != observed || inv_pending => {
                    inner.generation = inner.generation.saturating_add(1).min(MAX_SAFE_INT);
                    inner.last_state = Some(observed);
                    inner.committed_invalidate_seq = seen_inv_seq;
                    inner.committed_seq = my_seq;
                }
                Some(_) => {
                    inner.committed_seq = my_seq;
                }
            }
            observed
        } else {
            inner.last_state.unwrap_or(observed)
        };
        Ok((effective, inner.generation))
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct ObservedPortalState {
    session_active: bool,
    portal_available: bool,
    wayland_endpoint: Option<SocketEndpointId>,
    portal_endpoint: Option<SocketEndpointId>,
}

type PortalProbeFn =
    Box<dyn Fn(&ProbeDeadline) -> Result<ObservedPortalState, PlatformError> + Send + Sync>;

pub struct LinuxWaylandPortalBackend {
    arch: PlatformArch,
    probe: PortalProbeFn,
    tracker: VersionedProbeTracker<ObservedPortalState>,
    ports: UnimplementedPorts,
}

impl LinuxWaylandPortalBackend {
    pub fn new(arch: PlatformArch, session_active: bool, portal_available: bool) -> Self {
        Self::with_probe(arch, move || (session_active, portal_available))
    }

    pub fn with_probe(
        arch: PlatformArch,
        probe: impl Fn() -> (bool, bool) + Send + Sync + 'static,
    ) -> Self {
        Self::from_observed_probe(arch, move |p| {
            p.check()?;
            let (session_active, portal_available) = probe();
            p.check()?;
            Ok(ObservedPortalState {
                session_active,
                portal_available,
                wayland_endpoint: None,
                portal_endpoint: None,
            })
        })
    }

    pub fn with_endpoint_probe(
        arch: PlatformArch,
        probe: impl Fn() -> (Option<SocketEndpointId>, Option<SocketEndpointId>) + Send + Sync + 'static,
    ) -> Self {
        Self::from_observed_probe(arch, move |p| {
            p.check()?;
            let (wayland_endpoint, portal_endpoint) = probe();
            p.check()?;
            Ok(ObservedPortalState {
                session_active: wayland_endpoint.is_some(),
                portal_available: portal_endpoint.is_some(),
                wayland_endpoint,
                portal_endpoint,
            })
        })
    }

    fn from_observed_probe(
        arch: PlatformArch,
        probe: impl Fn(&ProbeDeadline) -> Result<ObservedPortalState, PlatformError>
        + Send
        + Sync
        + 'static,
    ) -> Self {
        Self {
            arch,
            probe: Box::new(probe),
            tracker: VersionedProbeTracker::new(),
            ports: UnimplementedPorts::new(PlatformOs::Linux),
        }
    }

    pub fn invalidate(&self) {
        self.tracker.invalidate();
    }

    fn refresh_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<(bool, bool, u64), PlatformError> {
        let (observed, generation) = self
            .tracker
            .refresh_with_deadline(probe, self.probe.as_ref())?;
        Ok((
            observed.session_active,
            observed.portal_available,
            generation,
        ))
    }
}

impl DesktopSession for LinuxWaylandPortalBackend {
    fn os(&self) -> PlatformOs {
        PlatformOs::Linux
    }

    fn arch(&self) -> PlatformArch {
        self.arch
    }

    fn backend(&self) -> BackendKind {
        BackendKind::LinuxWaylandPortal
    }

    fn backend_version(&self) -> &str {
        BACKEND_VERSION
    }

    fn capabilities(&self) -> CapabilitySnapshot {
        let (observed, generation) = self
            .tracker
            .refresh_with_deadline(&ProbeDeadline::unlimited(), self.probe.as_ref())
            .unwrap_or_else(|_| {
                self.tracker.current_or(ObservedPortalState {
                    session_active: false,
                    portal_available: false,
                    wayland_endpoint: None,
                    portal_endpoint: None,
                })
            });
        build_portal_capabilities(
            self.arch,
            observed.session_active,
            observed.portal_available,
            generation,
        )
    }

    fn capabilities_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<CapabilitySnapshot, PlatformError> {
        let (session_active, portal_available, generation) = self.refresh_with_deadline(probe)?;
        probe.check()?;
        Ok(build_portal_capabilities(
            self.arch,
            session_active,
            portal_available,
            generation,
        ))
    }

    fn topology(&self) -> Result<DisplayTopology, PlatformError> {
        self.topology_with_deadline(&ProbeDeadline::unlimited())
    }

    fn topology_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<DisplayTopology, PlatformError> {
        let (session_active, portal_available, _) = self.refresh_with_deadline(probe)?;
        probe.check()?;
        if !session_active {
            Err(PlatformError::session_unavailable(
                "当前进程不在活动 Wayland 图形会话中。",
            ))
        } else if !portal_available {
            Err(PlatformError::session_unavailable(
                "Wayland Portal 会话总线当前不可用。",
            ))
        } else {
            Err(PlatformError::capability_not_implemented(
                "Wayland Portal 显示拓扑枚举尚未实现。",
            ))
        }
    }

    fn pointer_position_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<PausePoint, PlatformError> {
        probe.check()?;
        let res = self.pointer_position();
        probe.check()?;
        res
    }

    fn clock(&self) -> &dyn InputClock {
        self.ports.clock()
    }

    fn targets(&self) -> &dyn TargetBinding {
        &self.ports
    }

    fn capture(&self) -> &dyn CaptureSource {
        &self.ports
    }

    fn recorder(&self) -> &dyn InputRecorder {
        &self.ports
    }

    fn emitter(&self) -> &dyn InputEmitter {
        &self.ports
    }

    fn emergency(&self) -> &dyn EmergencyControl {
        &self.ports
    }

    fn credentials(&self) -> &dyn CredentialStore {
        &self.ports
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct ObservedCompositorState {
    active: bool,
    wayland_endpoint: Option<SocketEndpointId>,
    compositor_endpoint: Option<SocketEndpointId>,
}

type CompositorProbeFn =
    Box<dyn Fn(&ProbeDeadline) -> Result<ObservedCompositorState, PlatformError> + Send + Sync>;

pub struct LinuxWaylandCompositorBackend {
    arch: PlatformArch,
    probe: CompositorProbeFn,
    tracker: VersionedProbeTracker<ObservedCompositorState>,
    ports: UnimplementedPorts,
}

impl LinuxWaylandCompositorBackend {
    pub fn new(arch: PlatformArch, session_active: bool) -> Self {
        Self::with_probe(arch, move || session_active)
    }

    pub fn with_probe(
        arch: PlatformArch,
        probe: impl Fn() -> bool + Send + Sync + 'static,
    ) -> Self {
        Self::from_observed_probe(arch, move |p| {
            p.check()?;
            Ok(ObservedCompositorState {
                active: probe(),
                wayland_endpoint: None,
                compositor_endpoint: None,
            })
        })
    }

    pub fn with_endpoint_probe(
        arch: PlatformArch,
        probe: impl Fn() -> (Option<SocketEndpointId>, Option<SocketEndpointId>) + Send + Sync + 'static,
    ) -> Self {
        Self::from_observed_probe(arch, move |p| {
            p.check()?;
            let (wayland_endpoint, compositor_endpoint) = probe();
            p.check()?;
            Ok(ObservedCompositorState {
                active: wayland_endpoint.is_some(),
                wayland_endpoint,
                compositor_endpoint,
            })
        })
    }

    fn from_observed_probe(
        arch: PlatformArch,
        probe: impl Fn(&ProbeDeadline) -> Result<ObservedCompositorState, PlatformError>
        + Send
        + Sync
        + 'static,
    ) -> Self {
        Self {
            arch,
            probe: Box::new(probe),
            tracker: VersionedProbeTracker::new(),
            ports: UnimplementedPorts::new(PlatformOs::Linux),
        }
    }

    pub fn invalidate(&self) {
        self.tracker.invalidate();
    }

    fn refresh_with_deadline(&self, probe: &ProbeDeadline) -> Result<(bool, u64), PlatformError> {
        let (current, generation) = self
            .tracker
            .refresh_with_deadline(probe, self.probe.as_ref())?;
        Ok((current.active, generation))
    }
}

impl DesktopSession for LinuxWaylandCompositorBackend {
    fn os(&self) -> PlatformOs {
        PlatformOs::Linux
    }

    fn arch(&self) -> PlatformArch {
        self.arch
    }

    fn backend(&self) -> BackendKind {
        BackendKind::LinuxWaylandCompositor
    }

    fn backend_version(&self) -> &str {
        BACKEND_VERSION
    }

    fn capabilities(&self) -> CapabilitySnapshot {
        let (observed, generation) = self
            .tracker
            .refresh_with_deadline(&ProbeDeadline::unlimited(), self.probe.as_ref())
            .unwrap_or_else(|_| {
                self.tracker.current_or(ObservedCompositorState {
                    active: false,
                    wayland_endpoint: None,
                    compositor_endpoint: None,
                })
            });
        build_compositor_capabilities(self.arch, observed.active, generation)
    }

    fn capabilities_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<CapabilitySnapshot, PlatformError> {
        let (session_active, generation) = self.refresh_with_deadline(probe)?;
        probe.check()?;
        Ok(build_compositor_capabilities(
            self.arch,
            session_active,
            generation,
        ))
    }

    fn topology(&self) -> Result<DisplayTopology, PlatformError> {
        self.topology_with_deadline(&ProbeDeadline::unlimited())
    }

    fn topology_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<DisplayTopology, PlatformError> {
        let (session_active, _) = self.refresh_with_deadline(probe)?;
        probe.check()?;
        if session_active {
            Err(PlatformError::capability_not_implemented(
                "Wayland 合成器专用显示拓扑枚举尚未实现。",
            ))
        } else {
            Err(PlatformError::session_unavailable(
                "当前进程不在活动 Wayland 图形会话中。",
            ))
        }
    }

    fn pointer_position_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<PausePoint, PlatformError> {
        probe.check()?;
        let res = self.pointer_position();
        probe.check()?;
        res
    }

    fn clock(&self) -> &dyn InputClock {
        self.ports.clock()
    }

    fn targets(&self) -> &dyn TargetBinding {
        &self.ports
    }

    fn capture(&self) -> &dyn CaptureSource {
        &self.ports
    }

    fn recorder(&self) -> &dyn InputRecorder {
        &self.ports
    }

    fn emitter(&self) -> &dyn InputEmitter {
        &self.ports
    }

    fn emergency(&self) -> &dyn EmergencyControl {
        &self.ports
    }

    fn credentials(&self) -> &dyn CredentialStore {
        &self.ports
    }
}

fn query_x11_topology(
    display: X11Display,
    probe: &ProbeDeadline,
) -> Result<DisplayLocalTopology, PlatformError> {
    #[cfg(target_os = "linux")]
    {
        display.query_topology(probe)
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = (display, probe);
        Err(PlatformError::capability_not_implemented(
            "当前系统不支持 X11 显示拓扑。",
        ))
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct EffectiveLinuxSessionState {
    selection: SelectedLinuxBackend,
    wayland_endpoint: Option<SocketEndpointId>,
    compositor_endpoint: Option<SocketEndpointId>,
    portal_endpoint: Option<SocketEndpointId>,
    x11_endpoint: Option<SocketEndpointId>,
    x11_display: Option<X11Display>,
    shortcut: Option<(FeatureStatus, u64)>,
}

impl EffectiveLinuxSessionState {
    const INACTIVE: Self = Self {
        selection: SelectedLinuxBackend::Inactive,
        wayland_endpoint: None,
        compositor_endpoint: None,
        portal_endpoint: None,
        x11_endpoint: None,
        x11_display: None,
        shortcut: None,
    };

    fn from_facts(
        selection: SelectedLinuxBackend,
        facts: &LinuxSessionFacts,
        shortcut: (FeatureStatus, u64),
    ) -> Self {
        match selection {
            SelectedLinuxBackend::WaylandCompositor { .. } => Self {
                selection,
                wayland_endpoint: facts.wayland_endpoint,
                compositor_endpoint: facts.compositor_endpoint,
                portal_endpoint: None,
                x11_endpoint: None,
                x11_display: None,
                shortcut: None,
            },
            SelectedLinuxBackend::WaylandPortal { .. } => Self {
                selection,
                wayland_endpoint: facts.wayland_endpoint,
                compositor_endpoint: None,
                portal_endpoint: facts.portal_endpoint,
                x11_endpoint: None,
                x11_display: None,
                shortcut: Some(shortcut),
            },
            SelectedLinuxBackend::X11 { .. } => Self {
                selection,
                wayland_endpoint: None,
                compositor_endpoint: None,
                portal_endpoint: None,
                x11_endpoint: facts.x11_endpoint,
                x11_display: x11_display(facts, selection),
                shortcut: Some(shortcut),
            },
            SelectedLinuxBackend::Inactive => Self::INACTIVE,
        }
    }
}

fn x11_display(facts: &LinuxSessionFacts, selection: SelectedLinuxBackend) -> Option<X11Display> {
    if selection != (SelectedLinuxBackend::X11 { active: true }) {
        return None;
    }
    let endpoint = facts.x11_endpoint?;
    X11Display::new(
        facts.x11_display.as_deref()?,
        X11SocketIdentity {
            dev: endpoint.dev,
            ino: endpoint.ino,
            ctime: endpoint.ctime,
            ctime_nsec: endpoint.ctime_nsec,
        },
    )
}

fn preserve_logind_binding(
    bound_session: &OnceLock<(String, String)>,
    facts: &mut LinuxSessionFacts,
) {
    if let (Some(kind @ ("x11" | "wayland")), Some(id)) = (
        facts.logind_session_type.as_deref(),
        facts.logind_session_id.as_ref(),
    ) {
        bound_session.get_or_init(|| (id.clone(), kind.to_owned()));
    }
    if let Some((id, kind)) = bound_session.get()
        && (facts.logind_session_id.as_ref() != Some(id)
            || facts.logind_session_type.as_ref() != Some(kind))
    {
        facts.logind_session_active = Some(false);
        facts
            .logind_session_type
            .get_or_insert_with(|| kind.clone());
    }
}

type LinuxFactsProbeFn =
    Arc<dyn Fn(&ProbeDeadline) -> Result<LinuxSessionFacts, PlatformError> + Send + Sync>;

/// Dynamic Linux `DesktopSession` that re-probes session/socket/portal/compositor facts on every
/// query without holding its state mutex across external probes, honors caller `ProbeDeadline`
/// and cancellation, and increments capability `generation` monotonically on observed changes.
type X11TopologyProbe =
    dyn Fn(X11Display, &ProbeDeadline) -> Result<DisplayLocalTopology, PlatformError> + Send + Sync;

pub struct LinuxDesktopSession {
    arch: PlatformArch,
    probe: LinuxFactsProbeFn,
    tracker: VersionedProbeTracker<EffectiveLinuxSessionState>,
    x11_topology_tracker: X11TopologyTracker,
    x11_topology_probe: Box<X11TopologyProbe>,
    ports: UnimplementedPorts,
    emergency: X11Emergency,
    #[cfg(target_os = "linux")]
    portal_emergency: portal_emergency::PortalEmergency,
    #[cfg(target_os = "linux")]
    portal_hotkey: OnceLock<bool>,
}

impl LinuxDesktopSession {
    pub fn detect(override_mode: Option<WaylandBackendMode>) -> Self {
        Self::with_deadline_probe(PlatformArch::current(), move |probe| {
            probe_linux_session_facts_with_mode_and_deadline(override_mode, probe)
        })
    }

    pub fn with_probe(
        arch: PlatformArch,
        probe: impl Fn() -> LinuxSessionFacts + Send + Sync + 'static,
    ) -> Self {
        Self::with_deadline_probe(arch, move |p| {
            p.check()?;
            let facts = probe();
            p.check()?;
            Ok(facts)
        })
    }

    pub fn with_deadline_probe(
        arch: PlatformArch,
        probe: impl Fn(&ProbeDeadline) -> Result<LinuxSessionFacts, PlatformError>
        + Send
        + Sync
        + 'static,
    ) -> Self {
        let bound_session = OnceLock::new();
        let probe: LinuxFactsProbeFn = Arc::new(move |deadline| {
            let mut facts = probe(deadline)?;
            deadline.check()?;
            preserve_logind_binding(&bound_session, &mut facts);
            Ok(facts)
        });
        let session_probe = Arc::clone(&probe);
        #[cfg(target_os = "linux")]
        let portal_emergency = portal_emergency::PortalEmergency::new(Arc::clone(&probe));
        Self {
            #[cfg(target_os = "linux")]
            portal_emergency,
            #[cfg(target_os = "linux")]
            portal_hotkey: OnceLock::new(),
            arch,
            probe,
            tracker: VersionedProbeTracker::new(),
            x11_topology_tracker: X11TopologyTracker::new(),
            x11_topology_probe: Box::new(query_x11_topology),
            ports: UnimplementedPorts::new(PlatformOs::Linux),
            emergency: X11Emergency::with_session_probe(move |deadline| {
                let facts = session_probe(deadline).ok()?;
                x11_display(&facts, select_linux_session(&facts))
            }),
        }
    }

    pub fn invalidate(&self) {
        self.tracker.invalidate();
    }

    fn refresh_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<(EffectiveLinuxSessionState, u64), PlatformError> {
        let topology_sequence = self.x11_topology_tracker.begin()?;
        let observed = self.tracker.refresh_with_deadline(probe, &|p| {
            let sequence = self.emergency.begin_session_probe();
            #[cfg(target_os = "linux")]
            let portal_sequence = self.portal_emergency.begin_session_probe();
            let facts = (self.probe)(p)?;
            let selection = select_linux_session(&facts);
            let shortcut = self
                .emergency
                .observe_shortcut(sequence, x11_display(&facts, selection));
            #[cfg(target_os = "linux")]
            let shortcut = {
                let portal = self.portal_emergency.observe(portal_sequence, &facts);
                if matches!(selection, SelectedLinuxBackend::WaylandPortal { .. }) {
                    portal
                } else {
                    shortcut
                }
            };
            #[cfg(not(target_os = "linux"))]
            let shortcut = if matches!(selection, SelectedLinuxBackend::WaylandPortal { .. }) {
                (FeatureStatus::unimplemented(), 0)
            } else {
                shortcut
            };
            Ok(EffectiveLinuxSessionState::from_facts(
                selection, &facts, shortcut,
            ))
        });
        match observed {
            Ok((state, generation)) => {
                self.x11_topology_tracker.invalidate_session(
                    topology_sequence,
                    generation,
                    false,
                )?;
                Ok((state, generation))
            }
            Err(error) => {
                if probe.check().is_ok() {
                    let (_, generation) = self
                        .tracker
                        .current_or(EffectiveLinuxSessionState::INACTIVE);
                    self.x11_topology_tracker.invalidate_session(
                        topology_sequence,
                        generation,
                        true,
                    )?;
                }
                Err(error)
            }
        }
    }

    fn refresh_topology_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<
        (
            EffectiveLinuxSessionState,
            u64,
            Result<DisplayLocalTopology, PlatformError>,
        ),
        PlatformError,
    > {
        let sequence = self.x11_topology_tracker.begin()?;
        let (state, session_generation) = self.refresh_with_deadline(probe)?;
        let topology = match state.selection {
            SelectedLinuxBackend::X11 { active: true } => state
                .x11_display
                .ok_or_else(|| {
                    PlatformError::session_unavailable("无法核验当前活动 X11 会话的本地显示端点。")
                })
                .and_then(|display| (self.x11_topology_probe)(display, probe)),
            SelectedLinuxBackend::WaylandPortal {
                active: true,
                portal_available: true,
            } => Err(PlatformError::capability_not_implemented(
                "Wayland Portal 显示拓扑枚举尚未实现。",
            )),
            SelectedLinuxBackend::WaylandPortal {
                active: true,
                portal_available: false,
            } => Err(PlatformError::session_unavailable(
                "Wayland Portal 会话总线当前不可用。",
            )),
            SelectedLinuxBackend::WaylandCompositor { active: true } => {
                Err(PlatformError::capability_not_implemented(
                    "Wayland 合成器专用显示拓扑枚举尚未实现。",
                ))
            }
            _ => Err(PlatformError::session_unavailable(
                "当前进程不在活动 Linux 图形会话中。",
            )),
        };
        probe.check()?;
        // The native query runs outside the session lock. Recheck the same
        // endpoint, backend and session generation before publishing its result.
        if matches!(state.selection, SelectedLinuxBackend::X11 { active: true }) {
            let (after, after_generation) = self.refresh_with_deadline(probe)?;
            if state != after || session_generation != after_generation {
                self.x11_topology_tracker.invalidate_session(
                    sequence,
                    after_generation,
                    session_generation == after_generation,
                )?;
                return Err(PlatformError::session_unavailable(
                    "读取显示拓扑期间 Linux 图形会话发生变化。",
                ));
            }
        }
        let (generation, tracked) = self.x11_topology_tracker.finish(
            sequence,
            session_generation,
            topology.as_ref().ok().cloned(),
        )?;
        let topology = match (topology, tracked) {
            (_, Some(layout)) => Ok(layout),
            (Err(error), None) => Err(error),
            (Ok(_), None) => Err(PlatformError::session_unavailable("显示拓扑已失效。")),
        };
        Ok((state, generation, topology))
    }

    fn build_capabilities_for(
        &self,
        state: EffectiveLinuxSessionState,
        generation: u64,
    ) -> CapabilitySnapshot {
        match state.selection {
            SelectedLinuxBackend::WaylandPortal {
                active,
                portal_available,
            } => {
                let mut capabilities =
                    build_portal_capabilities(self.arch, active, portal_available, generation);
                if active
                    && portal_available
                    && let Some((status, _)) = state.shortcut
                {
                    capabilities.features.control_global_shortcut = status;
                }
                capabilities
            }
            SelectedLinuxBackend::WaylandCompositor { active } => {
                build_compositor_capabilities(self.arch, active, generation)
            }
            SelectedLinuxBackend::X11 { active } => {
                let mut capabilities =
                    deskweave_platform_linux_x11::build_capabilities(self.arch, active, generation);
                if active && let Some((status, _)) = state.shortcut {
                    capabilities.features.control_global_shortcut = status;
                }
                capabilities
            }
            SelectedLinuxBackend::Inactive => {
                build_portal_capabilities(self.arch, false, false, generation)
            }
        }
    }
}

#[cfg(target_os = "linux")]
impl InputEmitter for LinuxDesktopSession {
    fn submit_event(
        &self,
        token: &TargetToken,
        action: &NativeInputAction,
    ) -> Result<SubmissionOutcome, PlatformError> {
        self.ports.submit_event(token, action)
    }

    fn release_held(&self, held: &[HeldInput]) -> Result<CleanupOutcome, PlatformError> {
        self.ports.release_held(held)
    }

    fn verify_takeover_input_state(&self, probe: &ProbeDeadline) -> Result<(), PlatformError> {
        let facts = (self.probe)(probe)?;
        let selection = select_linux_session(&facts);
        if self.portal_hotkey.get() == Some(&true)
            && !matches!(
                selection,
                SelectedLinuxBackend::WaylandPortal { active: true, .. }
            )
        {
            return Err(PlatformError::session_unavailable(
                "原 Wayland Portal 急停会话已不再活动。",
            ));
        }
        match selection {
            SelectedLinuxBackend::WaylandPortal { active: true, .. } => {
                return self
                    .portal_emergency
                    .verify_takeover_input_state(&facts, probe);
            }
            SelectedLinuxBackend::WaylandCompositor { active: true }
                if facts.compositor_endpoint.is_some() =>
            {
                return Err(PlatformError::capability_not_implemented(
                    "当前 Wayland 合成器集成未提供一致的键鼠状态与在途释放核验。",
                ));
            }
            SelectedLinuxBackend::X11 { .. } => {}
            _ => {
                return Err(PlatformError::session_unavailable(
                    "当前进程不在活动 Linux 图形会话中。",
                ));
            }
        }
        let display = x11_display(&facts, selection).ok_or_else(|| {
            PlatformError::session_unavailable("无法核验当前活动 X11 会话的本地显示端点。")
        })?;
        display.verify_takeover_input_state(probe, || {
            let facts = (self.probe)(probe)?;
            Ok(x11_display(&facts, select_linux_session(&facts)))
        })
    }
}

impl DesktopSession for LinuxDesktopSession {
    fn os(&self) -> PlatformOs {
        PlatformOs::Linux
    }

    fn arch(&self) -> PlatformArch {
        self.arch
    }

    fn backend(&self) -> BackendKind {
        let selection = self
            .refresh_with_deadline(&ProbeDeadline::unlimited())
            .map(|(state, _)| state.selection)
            .unwrap_or_else(|_| {
                self.tracker
                    .current_or(EffectiveLinuxSessionState::INACTIVE)
                    .0
                    .selection
            });
        match selection {
            SelectedLinuxBackend::WaylandPortal { .. } | SelectedLinuxBackend::Inactive => {
                BackendKind::LinuxWaylandPortal
            }
            SelectedLinuxBackend::WaylandCompositor { .. } => BackendKind::LinuxWaylandCompositor,
            SelectedLinuxBackend::X11 { .. } => BackendKind::LinuxX11,
        }
    }

    fn backend_version(&self) -> &str {
        BACKEND_VERSION
    }

    fn capabilities(&self) -> CapabilitySnapshot {
        self.capabilities_with_deadline(&ProbeDeadline::unlimited())
            .unwrap_or_else(|_| {
                let (state, session_generation) = self
                    .tracker
                    .current_or(EffectiveLinuxSessionState::INACTIVE);
                if let Ok(sequence) = self.x11_topology_tracker.begin() {
                    let _ = self.x11_topology_tracker.invalidate_session(
                        sequence,
                        session_generation,
                        false,
                    );
                }
                let snapshot = self
                    .x11_topology_tracker
                    .current_for_session(session_generation);
                let generation = snapshot.as_ref().map_or(
                    session_generation.max(self.x11_topology_tracker.current_generation()),
                    |(generation, _)| *generation,
                );
                let mut capabilities = self.build_capabilities_for(state, generation);
                if let Some((_, Some(topology))) = snapshot {
                    capabilities.topology_version = Some(topology.version);
                    capabilities.topology_coverage = TopologyCoverage::All;
                }
                capabilities
            })
    }

    fn capabilities_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<CapabilitySnapshot, PlatformError> {
        let (state, generation, topology) = self.refresh_topology_with_deadline(probe)?;
        probe.check()?;
        let mut capabilities = self.build_capabilities_for(state, generation);
        if let Ok(topology) = topology {
            capabilities.topology_version = Some(topology.version);
            capabilities.topology_coverage = TopologyCoverage::All;
        }
        Ok(capabilities)
    }

    fn topology(&self) -> Result<DisplayTopology, PlatformError> {
        self.topology_with_deadline(&ProbeDeadline::unlimited())
    }

    fn topology_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<DisplayTopology, PlatformError> {
        let (_, _, topology) = self.refresh_topology_with_deadline(probe)?;
        probe.check()?;
        topology.map(DisplayTopology::DisplayLocal)
    }

    fn pointer_position_with_deadline(
        &self,
        probe: &ProbeDeadline,
    ) -> Result<PausePoint, PlatformError> {
        probe.check()?;
        let res = self.pointer_position();
        probe.check()?;
        res
    }

    fn clock(&self) -> &dyn InputClock {
        self.ports.clock()
    }

    fn targets(&self) -> &dyn TargetBinding {
        &self.ports
    }

    fn capture(&self) -> &dyn CaptureSource {
        &self.ports
    }

    fn recorder(&self) -> &dyn InputRecorder {
        &self.ports
    }

    fn emitter(&self) -> &dyn InputEmitter {
        #[cfg(target_os = "linux")]
        {
            self
        }
        #[cfg(not(target_os = "linux"))]
        {
            &self.ports
        }
    }

    fn emergency(&self) -> &dyn EmergencyControl {
        // Keep the same latch for the Agent's entire lifetime, including login/session loss.
        #[cfg(target_os = "linux")]
        if *self.portal_hotkey.get_or_init(|| {
            let observed = self.tracker.current().0.or_else(|| {
                let probe = ProbeDeadline::new(
                    Some(std::time::Instant::now() + portal_emergency::PROBE_BUDGET),
                    None,
                );
                self.refresh_with_deadline(&probe)
                    .ok()
                    .map(|(state, _)| state)
            });
            !matches!(
                observed.map(|state| state.selection),
                Some(
                    SelectedLinuxBackend::X11 { .. }
                        | SelectedLinuxBackend::WaylandCompositor { .. }
                )
            )
        }) {
            return &self.portal_emergency;
        }
        &self.emergency
    }

    fn credentials(&self) -> &dyn CredentialStore {
        &self.ports
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use super::*;
    use deskweave_platform_api::FeatureState;

    fn synthetic_x11_facts(wayland: bool) -> LinuxSessionFacts {
        LinuxSessionFacts {
            xdg_session_type: Some("x11".to_owned()),
            x11_display: Some(":65535".to_owned()),
            x11_endpoint: Some(SocketEndpointId {
                dev: 1,
                ino: 2,
                ctime: 3,
                ctime_nsec: 4,
            }),
            wayland_socket_present: wayland,
            ..Default::default()
        }
    }

    fn synthetic_x11_topology(width: i64) -> DisplayLocalTopology {
        use deskweave_platform_api::{
            LocalDisplay, LocalTopologyCoverage, NativeSpace, PixelSize, Rotation,
        };
        DisplayLocalTopology {
            version: 0,
            native_space: NativeSpace::X11RootPixels,
            coverage: LocalTopologyCoverage::All,
            displays: vec![LocalDisplay {
                display_id: "synthetic".to_owned(),
                name: "synthetic".to_owned(),
                output_names: vec!["synthetic".to_owned()],
                pixel_size: PixelSize {
                    width,
                    height: 1080,
                },
                layout_bounds: None,
                rotation: Rotation::Deg0,
                primary: Some(true),
                pixel_to_native: None,
            }],
        }
    }

    #[test]
    fn x11_topology_and_capabilities_share_versions_and_reject_wayland() {
        use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
        let wayland = Arc::new(AtomicBool::new(false));
        let width = Arc::new(AtomicI64::new(1920));
        let session_wayland = Arc::clone(&wayland);
        let mut session = LinuxDesktopSession::with_probe(PlatformArch::X64, move || {
            synthetic_x11_facts(session_wayland.load(Ordering::Acquire))
        });
        let queried_width = Arc::clone(&width);
        session.x11_topology_probe = Box::new(move |_, probe| {
            probe.check()?;
            Ok(synthetic_x11_topology(
                queried_width.load(Ordering::Acquire),
            ))
        });
        let first = session.capabilities();
        assert_eq!(first.topology_version, Some(1));
        assert_eq!(first.topology_coverage, TopologyCoverage::All);
        assert_eq!(session.topology().unwrap().version(), 1);
        width.store(1280, Ordering::Release);
        let changed = session.capabilities();
        assert_eq!(changed.topology_version, Some(2));
        assert!(changed.generation > first.generation);
        wayland.store(true, Ordering::Release);
        let unavailable = session.capabilities();
        assert_eq!(unavailable.topology_version, None);
        assert_eq!(unavailable.topology_coverage, TopologyCoverage::Unknown);
        assert!(unavailable.generation > changed.generation);
        assert!(session.topology().is_err());
        wayland.store(false, Ordering::Release);
        let restored = session.capabilities();
        assert_eq!(restored.topology_version, Some(3));
        assert!(restored.generation > unavailable.generation);
    }

    #[test]
    fn x11_session_change_during_high_version_query_invalidates_capabilities() {
        use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
        let wayland = Arc::new(AtomicBool::new(false));
        let switch = Arc::new(AtomicBool::new(false));
        let width = Arc::new(AtomicI64::new(1920));
        let facts = Arc::clone(&wayland);
        let mut session = LinuxDesktopSession::with_probe(PlatformArch::X64, move || {
            synthetic_x11_facts(facts.load(Ordering::Acquire))
        });
        let query_wayland = Arc::clone(&wayland);
        let query_switch = Arc::clone(&switch);
        let query_width = Arc::clone(&width);
        session.x11_topology_probe = Box::new(move |_, probe| {
            probe.check()?;
            if query_switch.load(Ordering::Acquire) {
                query_wayland.store(true, Ordering::Release);
            }
            Ok(synthetic_x11_topology(query_width.load(Ordering::Acquire)))
        });
        assert_eq!(session.capabilities().topology_version, Some(1));
        width.store(1600, Ordering::Release);
        assert_eq!(session.capabilities().topology_version, Some(2));
        width.store(1280, Ordering::Release);
        let before = session.capabilities();
        assert_eq!(before.topology_version, Some(3));

        switch.store(true, Ordering::Release);
        let lost = session.capabilities();
        assert_eq!(lost.topology_version, None);
        assert_eq!(lost.topology_coverage, TopologyCoverage::Unknown);
        assert!(lost.generation > before.generation);

        switch.store(false, Ordering::Release);
        wayland.store(false, Ordering::Release);
        let restored = session.capabilities();
        assert_eq!(restored.topology_version, Some(4));
        assert_eq!(restored.topology_coverage, TopologyCoverage::All);
        assert!(restored.generation > lost.generation);
        assert_eq!(session.topology().unwrap().version(), 4);
    }

    #[test]
    fn x11_topology_is_discarded_if_session_changes_during_query() {
        use std::sync::atomic::{AtomicBool, Ordering};
        let changed = Arc::new(AtomicBool::new(false));
        let facts = Arc::clone(&changed);
        let mut session = LinuxDesktopSession::with_probe(PlatformArch::X64, move || {
            synthetic_x11_facts(facts.load(Ordering::Acquire))
        });
        session.x11_topology_probe = Box::new(move |_, _| {
            changed.store(true, Ordering::Release);
            Ok(synthetic_x11_topology(1920))
        });
        let error = session.topology().unwrap_err();
        assert_eq!(error.code, "SESSION_UNAVAILABLE");
        assert_eq!(session.capabilities().topology_version, None);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn takeover_uses_the_live_linux_session_and_rejects_replaced_displays() {
        use std::sync::atomic::{AtomicUsize, Ordering};

        let initial = LinuxSessionFacts {
            xdg_session_type: Some("x11".to_owned()),
            x11_display: Some(":65535".to_owned()),
            x11_endpoint: Some(SocketEndpointId {
                dev: 0,
                ino: 0,
                ctime: 0,
                ctime_nsec: 0,
            }),
            ..Default::default()
        };
        let calls = Arc::new(AtomicUsize::new(0));
        let count = Arc::clone(&calls);
        let session = LinuxDesktopSession::with_probe(PlatformArch::X64, move || {
            let mut facts = initial.clone();
            // The original X11 endpoint is gone. A Wayland session retaining DISPLAY
            // must never be queried as the former X11 desktop.
            if count.fetch_add(1, Ordering::Relaxed) != 0 {
                facts.wayland_socket_present = true;
            }
            facts
        });
        let probe = ProbeDeadline::unlimited();
        let changed = session
            .emitter()
            .verify_takeover_input_state(&probe)
            .unwrap_err();
        assert_eq!(changed.code, "SESSION_UNAVAILABLE");
        assert!(changed.message.contains("发生变化"));
        let wayland = session
            .emitter()
            .verify_takeover_input_state(&probe)
            .unwrap_err();
        assert_eq!(wayland.code, "SESSION_UNAVAILABLE");
        assert!(!wayland.message.contains("X11"));
        assert_eq!(calls.load(Ordering::Relaxed), 3);

        let inactive = LinuxDesktopSession::with_probe(PlatformArch::X64, || LinuxSessionFacts {
            xdg_session_type: Some("x11".to_owned()),
            ..Default::default()
        });
        assert_eq!(
            inactive
                .emitter()
                .verify_takeover_input_state(&probe)
                .unwrap_err()
                .code,
            "SESSION_UNAVAILABLE"
        );
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn takeover_distinguishes_a_replaced_portal_from_an_initial_compositor_backend() {
        let facts = Arc::new(Mutex::new(LinuxSessionFacts {
            xdg_session_type: Some("wayland".into()),
            wayland_socket_present: true,
            portal_available: true,
            ..Default::default()
        }));
        let observed = Arc::clone(&facts);
        let portal = LinuxDesktopSession::with_probe(PlatformArch::X64, move || {
            observed.lock().unwrap().clone()
        });
        portal.emergency().trigger_lock().unwrap();
        let locked = portal.emergency().snapshot();
        facts.lock().unwrap().compositor_endpoint = Some(SocketEndpointId {
            dev: 1,
            ino: 2,
            ctime: 3,
            ctime_nsec: 4,
        });
        let deadline = ProbeDeadline::unlimited();
        assert_eq!(
            portal
                .emitter()
                .verify_takeover_input_state(&deadline)
                .unwrap_err()
                .code,
            "SESSION_UNAVAILABLE"
        );
        assert_eq!(portal.emergency().snapshot(), locked);

        let compositor = LinuxDesktopSession::with_probe(PlatformArch::X64, move || {
            facts.lock().unwrap().clone()
        });
        compositor.emergency().trigger_lock().unwrap();
        let locked = compositor.emergency().snapshot();
        assert_eq!(
            compositor
                .emitter()
                .verify_takeover_input_state(&deadline)
                .unwrap_err()
                .code,
            "CAPABILITY_NOT_IMPLEMENTED"
        );
        assert_eq!(compositor.emergency().snapshot(), locked);
    }

    #[test]
    fn linux_session_selector_respects_wayland_xwayland_x11_compositor_and_tty_boundaries() {
        // Pure Wayland (auto without compositor integration -> Portal)
        assert_eq!(
            select_linux_session(&LinuxSessionFacts {
                logind_session_type: Some("wayland".to_owned()),
                wayland_display: Some("wayland-0".to_owned()),
                wayland_socket_present: true,
                portal_available: true,
                ..Default::default()
            }),
            SelectedLinuxBackend::WaylandPortal {
                active: true,
                portal_available: true,
            }
        );

        // XWayland (both Wayland socket and DISPLAY present): MUST choose Wayland, never X11!
        assert_eq!(
            select_linux_session(&LinuxSessionFacts {
                logind_session_type: Some("wayland".to_owned()),
                wayland_display: Some("wayland-0".to_owned()),
                wayland_socket_present: true,
                portal_available: true,
                x11_display: Some(":0".to_owned()),
                x11_socket_present: true,
                ..Default::default()
            }),
            SelectedLinuxBackend::WaylandPortal {
                active: true,
                portal_available: true,
            }
        );

        // Explicit Compositor backend selection on Wayland
        assert_eq!(
            select_linux_session(&LinuxSessionFacts {
                logind_session_type: Some("wayland".to_owned()),
                wayland_display: Some("wayland-0".to_owned()),
                wayland_socket_present: true,
                wayland_backend_mode: WaylandBackendMode::Compositor,
                ..Default::default()
            }),
            SelectedLinuxBackend::WaylandCompositor { active: true }
        );

        // Auto mode selects Compositor when verified compositor integration socket is present
        assert_eq!(
            select_linux_session(&LinuxSessionFacts {
                logind_session_type: Some("wayland".to_owned()),
                wayland_display: Some("wayland-0".to_owned()),
                wayland_socket_present: true,
                wayland_backend_mode: WaylandBackendMode::Auto,
                compositor_endpoint_present: true,
                ..Default::default()
            }),
            SelectedLinuxBackend::WaylandCompositor { active: true }
        );

        // Explicit Portal mode overrides compositor_endpoint_present
        assert_eq!(
            select_linux_session(&LinuxSessionFacts {
                logind_session_type: Some("wayland".to_owned()),
                wayland_display: Some("wayland-0".to_owned()),
                wayland_socket_present: true,
                portal_available: true,
                wayland_backend_mode: WaylandBackendMode::Portal,
                compositor_endpoint_present: true,
                ..Default::default()
            }),
            SelectedLinuxBackend::WaylandPortal {
                active: true,
                portal_available: true,
            }
        );

        // Pure X11 with real socket
        assert_eq!(
            select_linux_session(&LinuxSessionFacts {
                logind_session_type: Some("x11".to_owned()),
                x11_display: Some(":0".to_owned()),
                x11_socket_present: true,
                ..Default::default()
            }),
            SelectedLinuxBackend::X11 { active: true }
        );

        // Stray DISPLAY in TTY/headless session must NOT select X11
        assert_eq!(
            select_linux_session(&LinuxSessionFacts {
                logind_session_type: Some("tty".to_owned()),
                x11_display: Some(":0".to_owned()),
                x11_socket_present: true,
                ..Default::default()
            }),
            SelectedLinuxBackend::Inactive
        );

        // Missing session type with only DISPLAY must NOT select X11
        assert_eq!(
            select_linux_session(&LinuxSessionFacts {
                x11_display: Some(":0".to_owned()),
                x11_socket_present: true,
                ..Default::default()
            }),
            SelectedLinuxBackend::Inactive
        );

        // Declared Wayland without live socket -> inactive Wayland
        assert_eq!(
            select_linux_session(&LinuxSessionFacts {
                xdg_session_type: Some("wayland".to_owned()),
                wayland_socket_present: false,
                portal_available: false,
                ..Default::default()
            }),
            SelectedLinuxBackend::WaylandPortal {
                active: false,
                portal_available: false,
            }
        );
    }

    #[test]
    fn portal_and_compositor_capabilities_are_valid_and_honest() {
        let portal = LinuxWaylandPortalBackend::new(PlatformArch::X64, true, true);
        let pcaps = portal.capabilities();
        pcaps.validate().unwrap();
        for status in [
            pcaps.features.record_pointer_absolute,
            pcaps.features.record_pointer_relative,
            pcaps.features.record_keyboard,
            pcaps.features.record_all_displays,
        ] {
            assert_eq!(status.state, FeatureState::Unsupported);
            assert_eq!(status.reason, FeatureReason::NoPassiveCapture);
            assert_eq!(status.next_action, NextAction::SwitchSession);
        }
        assert_eq!(
            pcaps.features.control_focus_target.state,
            FeatureState::Unsupported
        );
        assert_eq!(
            pcaps.features.input_keyboard.state,
            FeatureState::Unimplemented
        );

        // Portal bus closed while Wayland active -> Portal features degrade to SessionUnavailable.
        let closed_portal = LinuxWaylandPortalBackend::new(PlatformArch::X64, true, false);
        let closed_caps = closed_portal.capabilities();
        closed_caps.validate().unwrap();
        assert_eq!(
            closed_caps.features.capture_display.state,
            FeatureState::SessionUnavailable
        );
        assert_eq!(
            closed_caps.features.record_all_displays.state,
            FeatureState::Unsupported
        );
        assert_eq!(
            closed_portal.topology().unwrap_err().code,
            "SESSION_UNAVAILABLE"
        );

        let compositor = LinuxWaylandCompositorBackend::new(PlatformArch::Arm64, true);
        let ccaps = compositor.capabilities();
        ccaps.validate().unwrap();
        assert!(
            ccaps
                .features
                .entries()
                .iter()
                .all(|(_, s)| s.state == FeatureState::Unimplemented)
        );
    }

    #[test]
    fn linux_desktop_session_refreshes_on_portal_close_compositor_restart_and_backend_switch() {
        let facts = Arc::new(Mutex::new(LinuxSessionFacts {
            logind_session_type: Some("wayland".to_owned()),
            wayland_display: Some("wayland-0".to_owned()),
            wayland_socket_present: true,
            portal_available: true,
            wayland_backend_mode: WaylandBackendMode::Auto,
            ..Default::default()
        }));
        let reader = Arc::clone(&facts);
        let session = LinuxDesktopSession::with_probe(PlatformArch::X64, move || {
            reader.lock().unwrap().clone()
        });

        // 1. Active Wayland Portal -> generation 1.
        let c1 = session.capabilities();
        c1.validate().unwrap();
        assert_eq!(c1.backend, BackendKind::LinuxWaylandPortal);
        assert_eq!(c1.generation, 1);
        assert_eq!(
            c1.features.input_keyboard.state,
            FeatureState::Unimplemented
        );
        assert_eq!(
            c1.features.record_all_displays.state,
            FeatureState::Unsupported
        );
        assert_eq!(session.capabilities().generation, 1);
        assert_eq!(
            session.topology().unwrap_err().code,
            "CAPABILITY_NOT_IMPLEMENTED"
        );

        // 2. Portal bus closes -> Portal capabilities degrade and generation bumps to 2.
        facts.lock().unwrap().portal_available = false;
        let c2 = session.capabilities();
        c2.validate().unwrap();
        assert_eq!(c2.backend, BackendKind::LinuxWaylandPortal);
        assert_eq!(c2.generation, 2);
        let unavailable = FeatureStatus {
            state: FeatureState::SessionUnavailable,
            reason: FeatureReason::BackendUnavailable,
            next_action: NextAction::None,
        };
        for status in [
            c2.features.capture_display,
            c2.features.capture_window,
            c2.features.input_pointer_absolute,
            c2.features.input_pointer_relative,
            c2.features.input_keyboard,
            c2.features.input_unicode_text,
            c2.features.control_global_shortcut,
        ] {
            assert_eq!(status, unavailable);
        }
        let no_passive =
            FeatureStatus::unsupported(FeatureReason::NoPassiveCapture, NextAction::SwitchSession);
        for status in [
            c2.features.record_pointer_absolute,
            c2.features.record_pointer_relative,
            c2.features.record_keyboard,
            c2.features.record_all_displays,
        ] {
            assert_eq!(status, no_passive);
        }
        assert_eq!(
            c2.features.control_focus_target,
            FeatureStatus::unsupported(FeatureReason::ProtocolMissing, NextAction::None)
        );
        let error = session.topology().unwrap_err();
        assert_eq!(error.code, "SESSION_UNAVAILABLE");
        assert_eq!(error.message, "Wayland Portal 会话总线当前不可用。");
        assert_eq!(error.retry, "never");

        // 3. Switch to Wayland Compositor backend -> backend identity changes, record.* is Unimplemented, generation 3.
        {
            let mut f = facts.lock().unwrap();
            f.wayland_backend_mode = WaylandBackendMode::Compositor;
        }
        let c3 = session.capabilities();
        c3.validate().unwrap();
        assert_eq!(c3.backend, BackendKind::LinuxWaylandCompositor);
        assert_eq!(c3.generation, 3);
        assert_eq!(
            c3.features.record_all_displays.state,
            FeatureState::Unimplemented
        );
        assert_eq!(
            session.topology().unwrap_err().code,
            "CAPABILITY_NOT_IMPLEMENTED"
        );

        // 4. Wayland compositor crashes/restarts (socket gone) -> SessionUnavailable, generation 4.
        facts.lock().unwrap().wayland_socket_present = false;
        let c4 = session.capabilities();
        c4.validate().unwrap();
        assert_eq!(c4.backend, BackendKind::LinuxWaylandCompositor);
        assert_eq!(c4.generation, 4);
        assert_eq!(
            c4.features.record_all_displays.state,
            FeatureState::SessionUnavailable
        );

        // 5. Explicit invalidation bumps generation to 5.
        session.invalidate();
        assert_eq!(session.capabilities().generation, 5);

        // 6. An inactive Portal session still reports session inactivity.
        facts.lock().unwrap().wayland_backend_mode = WaylandBackendMode::Portal;
        let inactive = session.capabilities();
        assert_eq!(inactive.backend, BackendKind::LinuxWaylandPortal);
        assert_eq!(
            inactive.features,
            FeatureSet::all(FeatureStatus::session_unavailable())
        );
        let error = session.topology().unwrap_err();
        assert_eq!(error.code, "SESSION_UNAVAILABLE");
        assert_eq!(error.message, "当前进程不在活动 Linux 图形会话中。");
    }

    #[test]
    fn user_manager_record_does_not_set_wayland_desktop_activity() {
        for class in ["manager", "manager-early"] {
            let record = format!("UID=1000\nTYPE=unspecified\nACTIVE=no\nCLASS={class}\n");
            assert_eq!(login_desktop_hint(&record, 1000, true), (None, None));
            assert_eq!(
                login_desktop_hint(&record, 1000, false),
                (Some("unspecified".into()), Some(false))
            );
        }
    }

    #[test]
    fn systemd_session_parser_dbus_parser_mode_parser_and_wayland_display_guardrails() {
        assert_eq!(
            parse_systemd_session_type("UID=1000\nTYPE=wayland\n", 1000),
            Some("wayland".to_owned())
        );
        assert_eq!(
            parse_systemd_session_type("UID=1001\nTYPE=wayland\n", 1000),
            None
        );
        assert_eq!(parse_systemd_session_type("TYPE=wayland\n", 1000), None);

        let session = "UID=1000\nTYPE=x11\nACTIVE=1\nSTATE=closing\n";
        let (logind_session_type, logind_session_active) = parse_systemd_session(session, 1000);
        assert_eq!(parse_systemd_session(session, 1001), (None, None));
        assert_eq!(
            select_linux_session(&LinuxSessionFacts {
                logind_session_type,
                logind_session_active,
                x11_display: Some(":0".to_owned()),
                x11_socket_present: true,
                ..Default::default()
            }),
            SelectedLinuxBackend::X11 { active: false }
        );

        assert_eq!(
            WaylandBackendMode::parse("auto"),
            Some(WaylandBackendMode::Auto)
        );
        assert_eq!(
            WaylandBackendMode::parse("PORTAL"),
            Some(WaylandBackendMode::Portal)
        );
        assert_eq!(
            WaylandBackendMode::parse("compositor"),
            Some(WaylandBackendMode::Compositor)
        );
        assert_eq!(WaylandBackendMode::parse("x11"), None);

        assert_eq!(
            parse_dbus_unix_socket_path("unix:path=/run/user/1000/bus"),
            Some("/run/user/1000/bus")
        );
        assert_eq!(
            parse_dbus_unix_socket_path("unix:path=/run/user/1000/bus;"),
            Some("/run/user/1000/bus")
        );
        assert_eq!(
            parse_dbus_unix_socket_path("unix:path=/run/user/1000/bus;autolaunch:"),
            Some("/run/user/1000/bus")
        );
        assert_eq!(
            parse_dbus_unix_socket_path("unix:path=/run/user/1000/bus,guid=deadbeef,foo_bar=1"),
            Some("/run/user/1000/bus")
        );
        assert_eq!(
            parse_dbus_unix_socket_path("unix:path=/run/user/1000/bus_0-a.sock"),
            Some("/run/user/1000/bus_0-a.sock")
        );
        assert_eq!(
            parse_dbus_unix_socket_path("unix:path=/run/user/1000/bus*0"),
            Some("/run/user/1000/bus*0")
        );
        assert_eq!(
            parse_dbus_unix_socket_path(
                "unix:abstract=/tmp/foo%20bar;unix:path=/run/user/1000/bus"
            ),
            Some("/run/user/1000/bus")
        );
        assert_eq!(
            parse_dbus_unix_socket_path("tcp:host=127.0.0.1;unix:path=/run/user/1000/bus"),
            Some("/run/user/1000/bus")
        );
        for rejected in [
            "unix:abstract=/tmp/dbus",
            "autolaunch:",
            "unsupported:",
            ";",
            ";unix:path=/run/user/1000/bus",
            "unix:path=/run/user/1000/bus;;unix:path=/run/user/1000/b",
            "unix:path=/run/user/1000/a,path=/run/user/1000/b",
            "unix:path=/run/user/1000/bus,abstract=/tmp/foo",
            "unix:path=/run/user/1000/bus,tmpdir=/tmp",
            "unix:path=/run/user/1000/bus,dir=/tmp",
            "unix:path=/run/user/1000/bus,runtime=yes",
            "unix:path=/run/user/1000/bus,garbage",
            "unix:path=/run/user/1000/bus,",
            "unix:path=/run/user/1000/bus socket",
            "unix:path=/run/user/1000/bus+1",
            "unix:path=/run/user/1000/bus@1",
            "unix:path=/run/user/1000/bus:1",
            "unix:path=/run/user/1000/会话/bus",
            "unix:path=/run/user/1000/bus%20socket",
            "unix:path=/run/user/1000/bus,guid=bad value",
            "unix:path=/run/user/1000/bus,guid=bad%ZZ",
            "unix:path=/run/user/1000/bus,guid=bad%00",
            "unix:path=/run/user/1000/bus\r\n",
            "unix:path=/run/user/1000/bus\n,guid=123",
            "unix:path=/run/user/1000/a\n;unix:path=/run/user/1000/b",
            "unix:path=/run/user/1000/bus,guid=\x07",
            "unix:path=/run/user/1000/good;unix:path=/run/../evil",
            "unix:path=/run/../tmp/bus",
            "unix:path=/run/user/1000/bus%00x",
            "unix:path=relative/bus",
        ] {
            assert_eq!(
                parse_dbus_unix_socket_path(rejected),
                None,
                "expected D-Bus address {rejected:?} to be rejected"
            );
        }
        assert_eq!(
            parse_dbus_unix_socket_paths(
                "unix:abstract=/tmp/a;unix:path=/run/user/1000/first;unix:path=/run/user/1000/second;autolaunch:"
            ),
            vec!["/run/user/1000/first", "/run/user/1000/second"]
        );

        assert!(is_safe_relative_wayland_display("wayland-0"));
        assert!(!is_safe_relative_wayland_display(""));
        assert!(!is_safe_relative_wayland_display("."));
        assert!(!is_safe_relative_wayland_display(".."));
        assert!(!is_safe_relative_wayland_display("../dbus"));
        assert!(!is_safe_relative_wayland_display("sub/wayland-0"));

        // Explicit DBUS_SESSION_BUS_ADDRESS must not silently fall back to $XDG_RUNTIME_DIR/bus.
        assert!(!resolve_portal_bus_available(
            Some("unix:path=/run/user/1000/custom-bus"),
            |_| false,
            || panic!("must not fall back to runtime bus when explicit D-Bus address is set"),
        ));
        assert!(resolve_portal_bus_available(
            Some("unix:path=/run/user/1000/custom-bus"),
            |p| p == "/run/user/1000/custom-bus",
            || panic!("must not consult runtime bus when explicit D-Bus address is set"),
        ));
        assert_eq!(
            resolve_portal_bus_endpoint(
                Some("unix:path=/run/user/1000/dead;unix:path=/run/user/1000/live"),
                |p| (p == "/run/user/1000/live").then_some(SocketEndpointId {
                    dev: 1,
                    ino: 42,
                    ctime: 100,
                    ctime_nsec: 200,
                }),
                || panic!("must not fall back to runtime bus for multi-address D-Bus"),
            ),
            Some(SocketEndpointId {
                dev: 1,
                ino: 42,
                ctime: 100,
                ctime_nsec: 200,
            })
        );
        for unsupported in [
            "tcp:host=127.0.0.1",
            "unix:abstract=/tmp/dbus-abs",
            "unsupported:",
            "   ",
        ] {
            assert!(!resolve_portal_bus_available(
                Some(unsupported),
                |_| true,
                || panic!("explicit unsupported D-Bus address must not fall back to runtime bus"),
            ));
        }
        assert!(resolve_portal_bus_available(None, |_| false, || true));
        assert!(!resolve_portal_bus_available(None, |_| true, || false));
    }

    #[test]
    fn portal_bus_preserves_the_selected_address_guid() {
        let addresses = Some("unix:path=/missing,guid=1111;unix:path=/selected,guid=2222");
        let selected = resolve_bus_address(
            addresses,
            &ProbeDeadline::unlimited(),
            |entry, _| Ok((entry.path == "/selected").then(|| entry.guid.unwrap().to_owned())),
            |_| panic!("explicit address must not use the runtime fallback"),
        )
        .unwrap();
        assert_eq!(selected.as_deref(), Some("2222"));
        assert!(parse_bus_addresses("unix:path=/bus,guid=aaaa,guid=bbbb").is_empty());
    }

    #[test]
    fn a_bound_x11_login_session_cannot_fall_back_to_the_original_environment() {
        let binding = OnceLock::new();
        let environment = LinuxSessionFacts {
            xdg_session_type: Some("x11".to_owned()),
            x11_display: Some(":0".to_owned()),
            x11_socket_present: true,
            ..Default::default()
        };
        let active = SelectedLinuxBackend::X11 { active: true };
        let inactive = SelectedLinuxBackend::X11 { active: false };
        let mut unmanaged = environment.clone();
        preserve_logind_binding(&binding, &mut unmanaged);
        assert_eq!(select_linux_session(&unmanaged), active);

        let original = LinuxSessionFacts {
            logind_session_type: Some("x11".to_owned()),
            logind_session_id: Some("original".to_owned()),
            logind_session_active: Some(true),
            ..environment.clone()
        };
        for (mut sample, expected) in [
            (original.clone(), active),
            (environment, inactive),
            (
                LinuxSessionFacts {
                    logind_session_id: Some("replacement".to_owned()),
                    ..original.clone()
                },
                inactive,
            ),
            (original, active),
        ] {
            preserve_logind_binding(&binding, &mut sample);
            assert_eq!(select_linux_session(&sample), expected);
        }
    }

    #[test]
    fn same_path_endpoint_replacement_bumps_generation_without_intermediate_absence() {
        use std::sync::{Arc, Mutex};

        let id = |ino: u64| SocketEndpointId {
            dev: 7,
            ino,
            ctime: 1_700_000_000 + ino as i64,
            ctime_nsec: 50,
        };

        // 1. LinuxDesktopSession: Portal mode replacing Wayland socket and D-Bus socket in place.
        let facts = Arc::new(Mutex::new(LinuxSessionFacts {
            logind_session_type: Some("wayland".to_owned()),
            wayland_display: Some("wayland-0".to_owned()),
            wayland_socket_present: true,
            wayland_endpoint: Some(id(10)),
            portal_available: true,
            portal_endpoint: Some(id(20)),
            wayland_backend_mode: WaylandBackendMode::Portal,
            ..LinuxSessionFacts::default()
        }));
        let reader = Arc::clone(&facts);
        let session = LinuxDesktopSession::with_probe(PlatformArch::X64, move || {
            reader.lock().unwrap().clone()
        });

        let c1 = session.capabilities();
        assert_eq!(c1.backend, BackendKind::LinuxWaylandPortal);
        assert_eq!(c1.generation, 1);
        assert_eq!(
            c1.features.input_keyboard.state,
            FeatureState::Unimplemented
        );
        assert_eq!(session.capabilities().generation, 1);

        // Replace Wayland socket in place (active stays true, never observed absent) -> gen 2.
        facts.lock().unwrap().wayland_endpoint = Some(id(11));
        let c2 = session.capabilities();
        assert_eq!(c2.backend, BackendKind::LinuxWaylandPortal);
        assert_eq!(c2.generation, 2);
        assert_eq!(
            c2.features.input_keyboard.state,
            FeatureState::Unimplemented
        );
        assert_eq!(session.capabilities().generation, 2);

        // Replace Portal D-Bus socket in place (portal_available stays true) -> gen 3.
        facts.lock().unwrap().portal_endpoint = Some(id(21));
        let c3 = session.capabilities();
        assert_eq!(c3.backend, BackendKind::LinuxWaylandPortal);
        assert_eq!(c3.generation, 3);
        assert_eq!(
            c3.features.input_keyboard.state,
            FeatureState::Unimplemented
        );

        // Switch to Auto + Compositor integration socket -> gen 4.
        {
            let mut f = facts.lock().unwrap();
            f.wayland_backend_mode = WaylandBackendMode::Auto;
            f.compositor_endpoint_present = true;
            f.compositor_endpoint = Some(id(30));
        }
        let c4 = session.capabilities();
        assert_eq!(c4.backend, BackendKind::LinuxWaylandCompositor);
        assert_eq!(c4.generation, 4);

        // Replace Compositor integration socket in place (active stays true) -> gen 5.
        facts.lock().unwrap().compositor_endpoint = Some(id(31));
        let c5 = session.capabilities();
        assert_eq!(c5.backend, BackendKind::LinuxWaylandCompositor);
        assert_eq!(c5.generation, 5);
        assert_eq!(
            c5.features.record_all_displays.state,
            FeatureState::Unimplemented
        );

        // 2. X11 session replacing X11 socket in place -> bumps generation without absence.
        let x11_facts = Arc::new(Mutex::new(LinuxSessionFacts {
            logind_session_type: Some("x11".to_owned()),
            x11_display: Some(":0".to_owned()),
            x11_socket_present: true,
            x11_endpoint: Some(id(40)),
            ..LinuxSessionFacts::default()
        }));
        let x11_reader = Arc::clone(&x11_facts);
        let x11_session = LinuxDesktopSession::with_probe(PlatformArch::X64, move || {
            x11_reader.lock().unwrap().clone()
        });
        assert_eq!(x11_session.capabilities().generation, 1);
        x11_facts.lock().unwrap().x11_endpoint = Some(id(41));
        assert_eq!(x11_session.capabilities().generation, 2);

        // 3. Standalone Portal & Compositor endpoint probes also bump generation on replacement.
        let portal_eps = Arc::new(Mutex::new((Some(id(50)), Some(id(60)))));
        let portal_reader = Arc::clone(&portal_eps);
        let portal = LinuxWaylandPortalBackend::with_endpoint_probe(PlatformArch::X64, move || {
            *portal_reader.lock().unwrap()
        });
        assert_eq!(portal.capabilities().generation, 1);
        portal_eps.lock().unwrap().1 = Some(id(61));
        assert_eq!(portal.capabilities().generation, 2);

        let comp_eps = Arc::new(Mutex::new((Some(id(70)), Some(id(80)))));
        let comp_reader = Arc::clone(&comp_eps);
        let comp =
            LinuxWaylandCompositorBackend::with_endpoint_probe(PlatformArch::X64, move || {
                *comp_reader.lock().unwrap()
            });
        assert_eq!(comp.capabilities().generation, 1);
        comp_eps.lock().unwrap().1 = Some(id(81));
        assert_eq!(comp.capabilities().generation, 2);
    }

    #[test]
    fn linux_desktop_session_runs_probes_unlocked_with_monotonic_generation_and_recovers_from_panic()
     {
        use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
        use std::sync::{Arc, Mutex, mpsc};
        use std::thread;
        use std::time::{Duration, Instant};

        let facts = Arc::new(Mutex::new(LinuxSessionFacts {
            logind_session_type: Some("wayland".to_owned()),
            wayland_display: Some("wayland-0".to_owned()),
            wayland_socket_present: true,
            portal_available: true,
            wayland_backend_mode: WaylandBackendMode::Portal,
            ..LinuxSessionFacts::default()
        }));
        let active_probes = Arc::new(AtomicUsize::new(0));
        let calls = Arc::new(AtomicUsize::new(0));
        let panic_next = Arc::new(AtomicBool::new(false));
        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let release_rx = Arc::new(Mutex::new(release_rx));

        let facts_p = Arc::clone(&facts);
        let active_p = Arc::clone(&active_probes);
        let calls_p = Arc::clone(&calls);
        let panic_p = Arc::clone(&panic_next);
        let release_p = Arc::clone(&release_rx);
        let session = Arc::new(LinuxDesktopSession::with_deadline_probe(
            PlatformArch::X64,
            move |probe| {
                struct ActiveGuard(Arc<AtomicUsize>);
                impl Drop for ActiveGuard {
                    fn drop(&mut self) {
                        self.0.fetch_sub(1, Ordering::SeqCst);
                    }
                }
                active_p.fetch_add(1, Ordering::SeqCst);
                let _guard = ActiveGuard(Arc::clone(&active_p));
                probe.check()?;

                if panic_p.swap(false, Ordering::SeqCst) {
                    panic!("simulated transient Linux probe failure");
                }

                let call_no = calls_p.fetch_add(1, Ordering::SeqCst);
                let snapshot = facts_p.lock().unwrap().clone();
                if call_no == 0 {
                    entered_tx.send(()).unwrap();
                    let rx = release_p.lock().unwrap();
                    while rx.recv_timeout(Duration::from_millis(5)).is_err() {
                        probe.check()?;
                    }
                }
                Ok(snapshot)
            },
        ));

        let s1 = Arc::clone(&session);
        let t1 = thread::spawn(move || {
            let dl = ProbeDeadline::new(Some(Instant::now() + Duration::from_secs(5)), None);
            s1.capabilities_with_deadline(&dl)
        });
        entered_rx.recv().unwrap();

        // While Thread 1 is blocked inside its external probe, `invalidate()` and concurrent
        // queries (including Portal bus closing) must execute immediately without waiting on Thread 1.
        facts.lock().unwrap().portal_available = false;
        let dl2 = ProbeDeadline::new(Some(Instant::now() + Duration::from_secs(5)), None);
        let c2 = session.capabilities_with_deadline(&dl2).unwrap();
        assert_eq!(c2.generation, 1);
        assert_eq!(
            c2.features.input_keyboard.state,
            FeatureState::SessionUnavailable
        );

        // Stale Thread 1 result must not overwrite newer committed state or falsely revert capabilities.
        release_tx.send(()).unwrap();
        let c1 = t1.join().unwrap().unwrap();
        assert_eq!(c1.generation, 1);
        assert_eq!(
            c1.features.input_keyboard.state,
            FeatureState::SessionUnavailable
        );
        assert_eq!(session.capabilities().generation, 1);

        // Subsequent transition bumps generation monotonically.
        facts.lock().unwrap().portal_available = true;
        let c3 = session
            .capabilities_with_deadline(&ProbeDeadline::new(
                Some(Instant::now() + Duration::from_secs(5)),
                None,
            ))
            .unwrap();
        assert_eq!(c3.generation, 2);
        assert_eq!(
            c3.features.input_keyboard.state,
            FeatureState::Unimplemented
        );

        // Panic recovery must preserve generation continuity and recover cleanly.
        panic_next.store(true, Ordering::SeqCst);
        assert!(
            std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| session.capabilities()))
                .is_err()
        );
        session.invalidate();
        let recovered = session.capabilities();
        assert_eq!(recovered.generation, 3);
        assert_eq!(
            recovered.features.input_keyboard.state,
            FeatureState::Unimplemented
        );
        assert_eq!(active_probes.load(Ordering::SeqCst), 0);
    }

    #[test]
    fn linux_multi_socket_probe_stops_after_cancel_or_short_deadline() {
        use deskweave_platform_api::ProbeCancel;
        use std::sync::atomic::{AtomicUsize, Ordering};
        use std::sync::mpsc;
        use std::time::{Duration, Instant};

        let probed_sockets = Arc::new(AtomicUsize::new(0));
        let (first_started_tx, first_started_rx) = mpsc::channel();
        let cancel = ProbeCancel::new();
        let deadline = ProbeDeadline::new(
            Some(Instant::now() + Duration::from_secs(5)),
            Some(cancel.clone()),
        );
        let probed_clone = Arc::clone(&probed_sockets);
        let handle = std::thread::spawn(move || {
            resolve_portal_bus_endpoint_with_deadline(
                Some("unix:path=/tmp/sock1;unix:path=/tmp/sock2;unix:path=/tmp/sock3"),
                &deadline,
                move |_path, p| {
                    let count = probed_clone.fetch_add(1, Ordering::SeqCst);
                    if count == 0 {
                        first_started_tx.send(()).unwrap();
                    }
                    p.sleep(Duration::from_secs(2))?;
                    Ok(None::<()>)
                },
                |_| Ok(None),
            )
        });
        first_started_rx.recv().unwrap();
        cancel.cancel();
        let err = handle.join().unwrap().unwrap_err();
        assert_eq!(err.code, "SESSION_UNAVAILABLE");
        assert_eq!(probed_sockets.load(Ordering::SeqCst), 1);

        // Short shared deadline aborts mid-chain and never touches subsequent sockets.
        let short_count = Arc::new(AtomicUsize::new(0));
        let short_clone = Arc::clone(&short_count);
        let short_dl = ProbeDeadline::new(Some(Instant::now() + Duration::from_millis(15)), None);
        let short_err = resolve_portal_bus_endpoint_with_deadline(
            Some("unix:path=/tmp/sockA;unix:path=/tmp/sockB;unix:path=/tmp/sockC"),
            &short_dl,
            move |_path, p| {
                short_clone.fetch_add(1, Ordering::SeqCst);
                p.sleep(Duration::from_millis(30))?;
                Ok(None::<()>)
            },
            |_| Ok(None),
        )
        .unwrap_err();
        assert_eq!(short_err.code, "DEADLINE_EXCEEDED");
        assert_eq!(short_count.load(Ordering::SeqCst), 1);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn wayland_live_socket_probe_rejects_stale_socket_file_when_listener_closes() {
        use std::fs;
        use std::os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt};
        use std::os::unix::net::UnixListener;
        use std::path::PathBuf;
        use std::time::{SystemTime, UNIX_EPOCH};

        struct TempDirGuard(PathBuf);
        impl Drop for TempDirGuard {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }

        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("dw-wl-live-{}-{stamp}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        fs::set_permissions(&dir, fs::Permissions::from_mode(0o700)).unwrap();
        let _cleanup = TempDirGuard(dir.clone());

        let euid = fs::metadata("/proc/self").unwrap().uid();
        let dir_str = dir.to_str().unwrap();
        let sock_path = dir.join("wayland-0");
        let listener = UnixListener::bind(&sock_path).unwrap();

        // Repeated probes beyond listen(128) backlog remain live and keep identical identity.
        let id1 = verify_wayland_socket("wayland-0", Some(dir_str), euid).unwrap();
        for _ in 0..140 {
            assert_eq!(
                verify_wayland_socket("wayland-0", Some(dir_str), euid),
                Some(id1)
            );
        }

        // Cancelled / expired ProbeDeadline aborts socket liveness probe immediately.
        let cancel = deskweave_platform_api::ProbeCancel::new();
        cancel.cancel();
        let cancelled = ProbeDeadline::new(
            Some(std::time::Instant::now() + std::time::Duration::from_secs(2)),
            Some(cancel),
        );
        assert_eq!(
            verify_wayland_socket_with_deadline("wayland-0", Some(dir_str), euid, &cancelled)
                .unwrap_err()
                .code,
            "SESSION_UNAVAILABLE"
        );
        let expired = ProbeDeadline::new(Some(std::time::Instant::now()), None);
        assert_eq!(
            verify_wayland_socket_with_deadline("wayland-0", Some(dir_str), euid, &expired)
                .unwrap_err()
                .code,
            "DEADLINE_EXCEEDED"
        );

        // Closing the listener WITHOUT unlinking leaves a stale socket node on disk; liveness
        // probe must immediately reject it as None.
        drop(listener);
        assert!(sock_path.exists());
        assert!(
            fs::symlink_metadata(&sock_path)
                .unwrap()
                .file_type()
                .is_socket()
        );
        assert!(verify_wayland_socket("wayland-0", Some(dir_str), euid).is_none());
    }
}
