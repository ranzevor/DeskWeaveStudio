use std::collections::{BTreeMap, BTreeSet};

use deskweave_platform_api::{
    AffineTransform2D, DisplayLocalTopology, LayoutRect, LocalDisplay, LocalTopologyCoverage,
    NativeSpace, PixelSize, PlatformError, Rotation, sha256_hex,
};

use crate::X11SocketIdentity;

fn unavailable() -> PlatformError {
    PlatformError::session_unavailable("无法核验当前 X11 显示拓扑。")
}

fn unsupported() -> PlatformError {
    PlatformError::capability_not_implemented("当前 X11 显示布局无法建立可信的像素映射。")
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Output {
    id: u32,
    name: String,
    edid: Option<Vec<u8>>,
    crtc: u32,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Crtc {
    x: i16,
    y: i16,
    width: u16,
    height: u16,
    rotation: Rotation,
}

fn rotation(bits: u16) -> Result<Rotation, PlatformError> {
    match bits {
        1 => Ok(Rotation::Deg0),
        2 => Ok(Rotation::Deg90),
        4 => Ok(Rotation::Deg180),
        8 => Ok(Rotation::Deg270),
        _ => Err(unsupported()),
    }
}

fn has_xwayland_output_prefix(name: &[u8]) -> bool {
    const PREFIX: &[u8] = b"XWAYLAND";
    name.get(..PREFIX.len())
        .is_some_and(|prefix| prefix.eq_ignore_ascii_case(PREFIX))
}

// XRandR output IDs identify native output objects for the lifetime of the X server.
// Include the endpoint identity and available EDID to distinguish replacements on
// the same connector when the server supplies monitor identity data.
fn make_topology(
    endpoint: X11SocketIdentity,
    outputs: Vec<Output>,
    crtcs: &BTreeMap<u32, Crtc>,
    primary: Option<u32>,
) -> Result<DisplayLocalTopology, PlatformError> {
    if outputs.is_empty() {
        return Err(PlatformError::new(
            "NO_ACTIVE_DISPLAYS",
            "当前 X11 会话没有活动显示区域。",
        ));
    }
    if outputs.len() > 64 || crtcs.is_empty() {
        return Err(unavailable());
    }
    let primary = primary.filter(|id| outputs.iter().any(|output| output.id == *id));
    let mut ids = BTreeSet::new();
    let mut groups: BTreeMap<(i16, i16, u16, u16, u16), Vec<Output>> = BTreeMap::new();
    for output in outputs {
        if !ids.insert(output.id) {
            return Err(unsupported());
        }
        let crtc = crtcs.get(&output.crtc).ok_or_else(unavailable)?;
        if groups.keys().any(|&(x, y, width, height, rotation)| {
            (x, y, width, height) == (crtc.x, crtc.y, crtc.width, crtc.height)
                && rotation != crtc.rotation.degrees()
        }) {
            return Err(unsupported());
        }
        if crtc.width == 0
            || crtc.height == 0
            || output.name.is_empty()
            || output.name.chars().count() > 256
        {
            return Err(unsupported());
        }
        groups
            .entry((
                crtc.x,
                crtc.y,
                crtc.width,
                crtc.height,
                crtc.rotation.degrees(),
            ))
            .or_default()
            .push(output);
    }
    let mut displays = Vec::with_capacity(groups.len());
    for ((x, y, width, height, degrees), mut outputs) in groups {
        if outputs.len() > 16 {
            return Err(unsupported());
        }
        outputs.sort_by_key(|output| output.id);
        if outputs.windows(2).any(|pair| pair[0].id == pair[1].id) {
            return Err(unsupported());
        }
        let mut identity = Vec::new();
        for number in [
            endpoint.dev,
            endpoint.ino,
            endpoint.ctime as u64,
            endpoint.ctime_nsec as u64,
        ] {
            identity.extend_from_slice(&number.to_be_bytes());
        }
        let mut names = Vec::with_capacity(outputs.len());
        let is_primary = primary.map(|id| outputs.iter().any(|output| output.id == id));
        for output in outputs {
            identity.extend_from_slice(&output.id.to_be_bytes());
            match output.edid {
                Some(edid) => {
                    identity.push(1);
                    identity.extend_from_slice(&deskweave_platform_api::sha256_bytes(&edid));
                }
                None => identity.push(0),
            }
            names.push(output.name);
        }
        names.sort();
        if names.windows(2).any(|pair| pair[0] == pair[1]) {
            return Err(unsupported());
        }
        let rotation = rotation(match degrees {
            0 => 1,
            90 => 2,
            180 => 4,
            270 => 8,
            _ => return Err(unsupported()),
        })?;
        displays.push(LocalDisplay {
            display_id: format!("x11-{}", sha256_hex(&identity)),
            name: names[0].clone(),
            output_names: names,
            pixel_size: PixelSize {
                width: i64::from(width),
                height: i64::from(height),
            },
            layout_bounds: Some(LayoutRect {
                x: f64::from(x),
                y: f64::from(y),
                width: f64::from(width),
                height: f64::from(height),
            }),
            rotation,
            primary: is_primary,
            pixel_to_native: Some(AffineTransform2D([
                1.0,
                0.0,
                0.0,
                1.0,
                f64::from(x),
                f64::from(y),
            ])),
        });
    }
    displays.sort_by(|a, b| a.display_id.cmp(&b.display_id));
    let topology = DisplayLocalTopology {
        version: 0, // The owning session assigns the monotonic topology version.
        native_space: NativeSpace::X11RootPixels,
        coverage: LocalTopologyCoverage::All,
        displays,
    };
    topology.validate()?;
    Ok(topology)
}

fn make_verified_topology(
    endpoint: X11SocketIdentity,
    outputs: Vec<Output>,
    crtcs: &BTreeMap<u32, Crtc>,
    primary: Option<u32>,
    inactive_xwayland: bool,
) -> Result<DisplayLocalTopology, PlatformError> {
    if outputs.is_empty() && inactive_xwayland {
        return Err(unavailable());
    }
    make_topology(endpoint, outputs, crtcs, primary)
}

#[cfg(target_os = "linux")]
mod native {
    use std::collections::BTreeMap;

    use deskweave_platform_api::{DisplayLocalTopology, PlatformError, ProbeDeadline};
    use x11rb::connection::Connection as _;
    use x11rb::protocol::randr::{self, ConnectionExt as _};
    use x11rb::protocol::xproto::{AtomEnum, ConnectionExt as _};

    use super::{
        Crtc, Output, has_xwayland_output_prefix, make_verified_topology, rotation, unavailable,
        unsupported,
    };
    use crate::{X11Display, connection, x11_socket_path_identity};

    fn identity_transform(t: &x11rb::protocol::render::Transform) -> bool {
        [
            t.matrix11, t.matrix12, t.matrix13, t.matrix21, t.matrix22, t.matrix23, t.matrix31,
            t.matrix32, t.matrix33,
        ] == [65536, 0, 0, 0, 65536, 0, 0, 0, 65536]
    }

    pub(super) fn query(
        display: X11Display,
        probe: &ProbeDeadline,
    ) -> Result<DisplayLocalTopology, PlatformError> {
        probe.check()?;
        let connection = connection::open(display, probe).map_err(|error| match error {
            connection::OpenError::SessionUnavailable => unavailable(),
            connection::OpenError::AuthorizationFailed => {
                PlatformError::new("RESOURCE_DENIED", "当前 Agent 未获准读取 X11 显示拓扑。")
            }
        })?;
        // XWayland exposes a synthetic root. Its outputs cannot establish the
        // compositor's actual desktop geometry or authorize native input.
        if connection
            .query_extension(b"XWAYLAND")
            .map_err(|_| unavailable())?
            .reply()
            .map_err(|_| unavailable())?
            .present
        {
            return Err(unsupported());
        }
        let version = connection
            .randr_query_version(1, 3)
            .map_err(|_| unsupported())?
            .reply()
            .map_err(|_| unsupported())?;
        if version.major_version < 1 || (version.major_version == 1 && version.minor_version < 3) {
            return Err(unsupported());
        }
        let root = connection
            .setup()
            .roots
            .get(display.screen)
            .ok_or_else(unavailable)?
            .root;
        let resources = connection
            .randr_get_screen_resources_current(root)
            .map_err(|_| unavailable())?
            .reply()
            .map_err(|_| unavailable())?;
        // A zero-output reply still goes through the final configuration check.
        if resources.outputs.len() > 64 {
            return Err(unavailable());
        }
        let primary = connection
            .randr_get_output_primary(root)
            .map_err(|_| unavailable())?
            .reply()
            .map_err(|_| unavailable())?
            .output;
        let edid_atom = connection
            .intern_atom(true, b"EDID")
            .map_err(|_| unavailable())?
            .reply()
            .map_err(|_| unavailable())?
            .atom;
        let mut outputs = Vec::new();
        let mut inactive_xwayland = false;
        for id in &resources.outputs {
            probe.check()?;
            let info = connection
                .randr_get_output_info(*id, resources.config_timestamp)
                .map_err(|_| unavailable())?
                .reply()
                .map_err(|_| unavailable())?;
            if info.status != randr::SetConfig::SUCCESS {
                return Err(unavailable());
            }
            if info.crtc == 0 {
                inactive_xwayland |= has_xwayland_output_prefix(&info.name);
                continue;
            }
            if info.connection == randr::Connection::DISCONNECTED {
                return Err(unavailable());
            }
            let name = String::from_utf8(info.name).map_err(|_| unsupported())?;
            if has_xwayland_output_prefix(name.as_bytes()) {
                return Err(unsupported());
            }
            let edid = if edid_atom != 0 {
                let property = connection
                    .randr_get_output_property(*id, edid_atom, AtomEnum::ANY, 0, 1024, false, false)
                    .map_err(|_| unavailable())?
                    .reply()
                    .map_err(|_| unavailable())?;
                if property.type_ == 0 {
                    None
                } else if property.format == 8
                    && property.bytes_after == 0
                    && !property.data.is_empty()
                {
                    Some(property.data)
                } else {
                    return Err(unsupported());
                }
            } else {
                None
            };
            outputs.push(Output {
                id: *id,
                name,
                edid,
                crtc: info.crtc,
            });
        }
        let mut crtcs = BTreeMap::new();
        for output in &outputs {
            if crtcs.contains_key(&output.crtc) {
                continue;
            }
            probe.check()?;
            let info = connection
                .randr_get_crtc_info(output.crtc, resources.config_timestamp)
                .map_err(|_| unavailable())?
                .reply()
                .map_err(|_| unavailable())?;
            if info.status != randr::SetConfig::SUCCESS || info.mode == 0 {
                return Err(unavailable());
            }
            let transform = connection
                .randr_get_crtc_transform(output.crtc)
                .map_err(|_| unavailable())?
                .reply()
                .map_err(|_| unavailable())?;
            if transform.has_transforms && !identity_transform(&transform.current_transform) {
                return Err(unsupported());
            }
            let panning = connection
                .randr_get_panning(output.crtc)
                .map_err(|_| unavailable())?
                .reply()
                .map_err(|_| unavailable())?;
            if panning.status != randr::SetConfig::SUCCESS {
                return Err(unavailable());
            }
            if panning.width != 0 || panning.height != 0 {
                return Err(unsupported());
            }
            let rotation = rotation(u16::from(info.rotation))?;
            crtcs.insert(
                output.crtc,
                Crtc {
                    x: info.x,
                    y: info.y,
                    width: info.width,
                    height: info.height,
                    rotation,
                },
            );
        }
        probe.check()?;
        let after = connection
            .randr_get_screen_resources_current(root)
            .map_err(|_| unavailable())?
            .reply()
            .map_err(|_| unavailable())?;
        let after_primary = connection
            .randr_get_output_primary(root)
            .map_err(|_| unavailable())?
            .reply()
            .map_err(|_| unavailable())?
            .output;
        let path = std::path::PathBuf::from(format!("/tmp/.X11-unix/X{}", display.number));
        if resources.timestamp != after.timestamp
            || resources.config_timestamp != after.config_timestamp
            || resources.outputs != after.outputs
            || resources.crtcs != after.crtcs
            || primary != after_primary
            || (outputs.is_empty() && primary != 0 && !resources.outputs.contains(&primary))
            || x11_socket_path_identity(&path) != Some(display.endpoint)
        {
            return Err(unavailable());
        }
        probe.check()?;
        make_verified_topology(
            display.endpoint,
            outputs,
            &crtcs,
            (primary != 0).then_some(primary),
            inactive_xwayland,
        )
    }
}

#[cfg(target_os = "linux")]
impl crate::X11Display {
    /// Queries the verified local X server without changing its configuration.
    /// The caller assigns a monotonic version to the returned layout.
    pub fn query_topology(
        self,
        probe: &deskweave_platform_api::ProbeDeadline,
    ) -> Result<DisplayLocalTopology, PlatformError> {
        native::query(self, probe)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn endpoint() -> X11SocketIdentity {
        X11SocketIdentity {
            dev: 1,
            ino: 2,
            ctime: 3,
            ctime_nsec: 4,
        }
    }

    fn output(id: u32, name: &str, crtc: u32, edid: Option<Vec<u8>>) -> Output {
        Output {
            id,
            name: name.to_owned(),
            edid,
            crtc,
        }
    }

    #[test]
    fn groups_mirrors_and_maps_rotated_negative_origin_in_current_orientation() {
        let crtcs = BTreeMap::from([
            (
                10,
                Crtc {
                    x: -1080,
                    y: 0,
                    width: 1080,
                    height: 1920,
                    rotation: Rotation::Deg90,
                },
            ),
            (
                20,
                Crtc {
                    x: 0,
                    y: 0,
                    width: 1920,
                    height: 1080,
                    rotation: Rotation::Deg0,
                },
            ),
        ]);
        let topology = make_topology(
            endpoint(),
            vec![
                output(1, "DP-1", 10, None),
                output(2, "HDMI-1", 20, Some(vec![1, 2])),
                output(3, "DP-2", 20, Some(vec![3, 4])),
            ],
            &crtcs,
            Some(2),
        )
        .unwrap();
        assert_eq!(topology.displays.len(), 2);
        let portrait = topology
            .displays
            .iter()
            .find(|d| d.rotation == Rotation::Deg90)
            .unwrap();
        assert_eq!(
            portrait.pixel_size,
            PixelSize {
                width: 1080,
                height: 1920
            }
        );
        assert_eq!(
            portrait
                .pixel_to_native
                .unwrap()
                .pixel_to_native(12.5, 20.0)
                .unwrap(),
            (-1067.5, 20.0)
        );
        let primary = topology
            .displays
            .iter()
            .find(|d| d.primary == Some(true))
            .unwrap();
        assert_eq!(primary.output_names, ["DP-2", "HDMI-1"]);
        topology.validate().unwrap();
    }

    #[test]
    fn identities_are_order_independent_and_change_on_replacement_or_new_endpoint() {
        let crtcs = BTreeMap::from([(
            10,
            Crtc {
                x: 0,
                y: 0,
                width: 1920,
                height: 1080,
                rotation: Rotation::Deg0,
            },
        )]);
        let a = output(1, "DP-1", 10, Some(vec![1]));
        let b = output(2, "HDMI-1", 10, Some(vec![2]));
        let first = make_topology(endpoint(), vec![a.clone(), b.clone()], &crtcs, None).unwrap();
        let reordered =
            make_topology(endpoint(), vec![b.clone(), a.clone()], &crtcs, None).unwrap();
        assert_eq!(first, reordered);
        assert_eq!(first.displays[0].primary, None);
        let mut replaced = a.clone();
        replaced.edid = Some(vec![9]);
        let changed = make_topology(endpoint(), vec![replaced, b.clone()], &crtcs, None).unwrap();
        assert_ne!(first.displays[0].display_id, changed.displays[0].display_id);
        let changed_endpoint = X11SocketIdentity {
            ino: 99,
            ..endpoint()
        };
        let changed = make_topology(changed_endpoint, vec![a, b], &crtcs, None).unwrap();
        assert_ne!(first.displays[0].display_id, changed.displays[0].display_id);
    }

    #[test]
    fn distinguishes_no_active_displays_from_missing_crtc_data() {
        let crtcs = BTreeMap::new();
        assert_eq!(
            make_topology(endpoint(), Vec::new(), &crtcs, None)
                .unwrap_err()
                .code,
            "NO_ACTIVE_DISPLAYS"
        );
        assert_eq!(
            make_topology(endpoint(), vec![output(1, "DP-1", 10, None)], &crtcs, None)
                .unwrap_err()
                .code,
            "SESSION_UNAVAILABLE"
        );
    }

    #[test]
    fn inactive_legacy_xwayland_output_is_not_confirmed_display_absence() {
        let crtcs = BTreeMap::new();
        for (name, expected) in [
            (b"xWaYlAnD0".as_slice(), "SESSION_UNAVAILABLE"),
            (b"HDMI-A-\xff".as_slice(), "NO_ACTIVE_DISPLAYS"),
        ] {
            let error = make_verified_topology(
                endpoint(),
                Vec::new(),
                &crtcs,
                None,
                has_xwayland_output_prefix(name),
            )
            .unwrap_err();
            assert_eq!(error.code, expected);
        }
    }

    #[test]
    fn rejects_reflections_missing_crtcs_and_duplicate_outputs() {
        for invalid in [0, 3, 16, 17, 32, 40] {
            assert!(rotation(invalid).is_err());
        }
        let crtcs = BTreeMap::from([(
            10,
            Crtc {
                x: 0,
                y: 0,
                width: 1920,
                height: 1080,
                rotation: Rotation::Deg0,
            },
        )]);
        assert_eq!(
            make_topology(endpoint(), vec![output(1, "DP-1", 99, None)], &crtcs, None)
                .unwrap_err()
                .code,
            "SESSION_UNAVAILABLE"
        );
        assert!(
            make_topology(
                endpoint(),
                vec![output(1, "DP-1", 10, None), output(1, "DP-2", 10, None)],
                &crtcs,
                None
            )
            .is_err()
        );
    }
}
