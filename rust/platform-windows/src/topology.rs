use std::collections::BTreeMap;

use deskweave_platform_api::{
    AffineTransform2D, DisplayLocalTopology, DisplayTopology, LayoutRect, LocalDisplay,
    LocalTopologyCoverage, NativeSpace, PhysicalRect, PixelSize, PlatformError, Rotation,
    sha256_hex,
};

#[derive(Debug, Clone)]
struct DisplayPath {
    source: (i32, u32, u32),
    bounds: PhysicalRect,
    rotation: Rotation,
    identity: String,
    name: String,
}

fn unavailable(message: &str) -> PlatformError {
    PlatformError::new("BACKEND_UNAVAILABLE", message).with_retry("afterQuery")
}

// A source can drive several cloned targets. A display represents the source
// rectangle and retains every target identity in its output names.
fn build_topology(paths: Vec<DisplayPath>) -> Result<DisplayTopology, PlatformError> {
    if paths.is_empty() {
        return Err(PlatformError::new(
            "NO_ACTIVE_DISPLAYS",
            "当前 Windows 桌面没有活动显示区域。",
        )
        .with_retry("afterQuery"));
    }
    let mut sources: BTreeMap<_, Vec<DisplayPath>> = BTreeMap::new();
    let mut targets = std::collections::HashSet::new();
    for path in paths {
        if !targets.insert(path.identity.clone()) {
            return Err(unavailable("Windows 显示目标身份重复。"));
        }
        sources.entry(path.source).or_default().push(path);
    }
    let mut displays: Vec<LocalDisplay> = Vec::with_capacity(sources.len());
    for mut outputs in sources.into_values() {
        outputs.sort_by(|a, b| a.identity.cmp(&b.identity));
        let first = &outputs[0];
        if outputs
            .iter()
            .any(|p| p.bounds != first.bounds || p.rotation != first.rotation)
        {
            return Err(unavailable("Windows 克隆输出的布局或方向不一致。"));
        }
        let bounds = first.bounds;
        bounds.validate()?;
        if displays.iter().any(|d| {
            d.layout_bounds.is_some_and(|r| {
                r.x < (bounds.x + bounds.width) as f64
                    && (bounds.x as f64) < r.x + r.width
                    && r.y < (bounds.y + bounds.height) as f64
                    && (bounds.y as f64) < r.y + r.height
            })
        }) {
            return Err(unavailable("Windows 显示区域重叠且无法核对克隆关系。"));
        }
        let identity = outputs
            .iter()
            .map(|p| p.identity.as_str())
            .collect::<Vec<_>>()
            .join("\0");
        let display_id = format!("win-{}", sha256_hex(identity.as_bytes()));
        let output_names = outputs
            .iter()
            .map(|p| {
                let name = if p.name.is_empty() {
                    "显示输出"
                } else {
                    &p.name
                };
                format!(
                    "{} ({})",
                    name.chars().take(200).collect::<String>(),
                    &p.identity[..12]
                )
            })
            .collect();
        let name = if first.name.is_empty() {
            format!("显示屏 {}", &first.identity[..12])
        } else {
            first.name.chars().take(256).collect()
        };
        displays.push(LocalDisplay {
            display_id,
            name,
            output_names,
            pixel_size: PixelSize {
                width: bounds.width,
                height: bounds.height,
            },
            layout_bounds: Some(LayoutRect {
                x: bounds.x as f64,
                y: bounds.y as f64,
                width: bounds.width as f64,
                height: bounds.height as f64,
            }),
            rotation: first.rotation,
            primary: Some(bounds.x == 0 && bounds.y == 0),
            // Source mode dimensions and position are already in the current
            // orientation and Windows physical desktop pixels.
            pixel_to_native: Some(AffineTransform2D([
                1.0,
                0.0,
                0.0,
                1.0,
                bounds.x as f64,
                bounds.y as f64,
            ])),
        });
    }
    if displays.iter().filter(|d| d.primary == Some(true)).count() != 1 {
        return Err(unavailable("Windows 显示拓扑缺少唯一主显示区域。"));
    }
    displays.sort_by(|a, b| {
        b.primary
            .cmp(&a.primary)
            .then_with(|| {
                a.layout_bounds
                    .unwrap()
                    .x
                    .total_cmp(&b.layout_bounds.unwrap().x)
            })
            .then_with(|| {
                a.layout_bounds
                    .unwrap()
                    .y
                    .total_cmp(&b.layout_bounds.unwrap().y)
            })
            .then_with(|| a.display_id.cmp(&b.display_id))
    });
    let topology = DisplayTopology::DisplayLocal(DisplayLocalTopology {
        version: 0,
        native_space: NativeSpace::WindowsPhysicalPixels,
        coverage: LocalTopologyCoverage::All,
        displays,
    });
    topology.validate()?;
    Ok(topology)
}

#[cfg(windows)]
pub(super) fn enumerate(
    probe: &deskweave_platform_api::ProbeDeadline,
) -> Result<DisplayTopology, PlatformError> {
    use std::ptr::null_mut;
    use windows_sys::Win32::Devices::Display::{
        DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME, DISPLAYCONFIG_MODE_INFO,
        DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE, DISPLAYCONFIG_PATH_INFO,
        DISPLAYCONFIG_ROTATION_IDENTITY, DISPLAYCONFIG_ROTATION_ROTATE90,
        DISPLAYCONFIG_ROTATION_ROTATE180, DISPLAYCONFIG_ROTATION_ROTATE270,
        DISPLAYCONFIG_TARGET_DEVICE_NAME, DisplayConfigGetDeviceInfo, GetDisplayConfigBufferSizes,
        QDC_ONLY_ACTIVE_PATHS, QueryDisplayConfig,
    };
    use windows_sys::Win32::Foundation::{ERROR_INSUFFICIENT_BUFFER, ERROR_SUCCESS};

    // Display configuration can change between sizing and querying. Retry a
    // bounded number of times, checking the caller's deadline at every call.
    for _ in 0..3 {
        probe.check()?;
        let (mut path_count, mut mode_count) = (0_u32, 0_u32);
        // SAFETY: Both output counters are valid writable pointers.
        let status = unsafe {
            GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS, &mut path_count, &mut mode_count)
        };
        probe.check()?;
        if status != ERROR_SUCCESS
            || path_count > 1024
            || (path_count != 0 && mode_count == 0)
            || mode_count > 2048
        {
            return Err(unavailable("无法读取 Windows 活动显示配置大小。"));
        }
        // The sizing call provides capacities, not the active paths. Query
        // into real buffers even when a capacity estimate is zero.
        path_count = path_count.max(1);
        mode_count = mode_count.max(1);
        let mut paths = vec![DISPLAYCONFIG_PATH_INFO::default(); path_count as usize];
        let mut modes = vec![DISPLAYCONFIG_MODE_INFO::default(); mode_count as usize];
        // SAFETY: Counts match their nonempty buffers. The optional topology
        // ID must be null for QDC_ONLY_ACTIVE_PATHS.
        let status = unsafe {
            QueryDisplayConfig(
                QDC_ONLY_ACTIVE_PATHS,
                &mut path_count,
                paths.as_mut_ptr(),
                &mut mode_count,
                modes.as_mut_ptr(),
                null_mut(),
            )
        };
        probe.check()?;
        if status == ERROR_INSUFFICIENT_BUFFER {
            continue;
        }
        if status != ERROR_SUCCESS
            || path_count as usize > paths.len()
            || mode_count as usize > modes.len()
        {
            return Err(unavailable("无法读取 Windows 活动显示配置。"));
        }
        paths.truncate(path_count as usize);
        modes.truncate(mode_count as usize);
        let mut observed = Vec::with_capacity(paths.len());
        for path in paths {
            probe.check()?;
            if path.targetInfo.targetAvailable == 0 {
                return Err(unavailable("Windows 活动显示目标已不可用。"));
            }
            // SAFETY: Without QDC_VIRTUAL_MODE_AWARE this union contains the
            // full modeInfoIdx field, not the packed virtual-mode indices.
            let index = unsafe { path.sourceInfo.Anonymous.modeInfoIdx } as usize;
            let mode = modes
                .get(index)
                .ok_or_else(|| unavailable("Windows 显示源模式缺失。"))?;
            let source = &path.sourceInfo;
            if mode.infoType != DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE
                || mode.id != source.id
                || mode.adapterId.LowPart != source.adapterId.LowPart
                || mode.adapterId.HighPart != source.adapterId.HighPart
            {
                return Err(unavailable("Windows 显示源模式身份不匹配。"));
            }
            // SAFETY: infoType was checked to identify the source-mode arm.
            let mode = unsafe { mode.Anonymous.sourceMode };
            let rotation = match path.targetInfo.rotation {
                DISPLAYCONFIG_ROTATION_IDENTITY => Rotation::Deg0,
                DISPLAYCONFIG_ROTATION_ROTATE90 => Rotation::Deg90,
                DISPLAYCONFIG_ROTATION_ROTATE180 => Rotation::Deg180,
                DISPLAYCONFIG_ROTATION_ROTATE270 => Rotation::Deg270,
                _ => return Err(unavailable("Windows 显示方向未知。")),
            };
            let mut target = DISPLAYCONFIG_TARGET_DEVICE_NAME::default();
            target.header.r#type = DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME;
            target.header.size = size_of::<DISPLAYCONFIG_TARGET_DEVICE_NAME>() as u32;
            target.header.adapterId = path.targetInfo.adapterId;
            target.header.id = path.targetInfo.id;
            probe.check()?;
            // SAFETY: The header identifies the initialized, correctly sized
            // target-name packet, which remains live through the call.
            let status = unsafe { DisplayConfigGetDeviceInfo(&raw mut target.header) };
            probe.check()?;
            if status != 0 {
                return Err(unavailable("无法核对 Windows 显示目标身份。"));
            }
            let utf16 = |s: &[u16]| {
                s.iter()
                    .position(|&v| v == 0)
                    .and_then(|n| String::from_utf16(&s[..n]).ok())
            };
            let device = utf16(&target.monitorDevicePath)
                .filter(|s| !s.is_empty())
                .ok_or_else(|| unavailable("Windows 显示目标缺少设备身份。"))?;
            // Windows device paths are case-insensitive. Only their stable
            // digest leaves the backend; native handles and paths do not.
            let identity = sha256_hex(device.to_lowercase().as_bytes());
            let name = utf16(&target.monitorFriendlyDeviceName).unwrap_or_default();
            observed.push(DisplayPath {
                source: (
                    source.adapterId.HighPart,
                    source.adapterId.LowPart,
                    source.id,
                ),
                bounds: PhysicalRect {
                    x: i64::from(mode.position.x),
                    y: i64::from(mode.position.y),
                    width: i64::from(mode.width),
                    height: i64::from(mode.height),
                },
                rotation,
                identity,
                name,
            });
        }
        probe.check()?;
        return build_topology(observed);
    }
    Err(unavailable("Windows 显示配置在查询期间发生变化。"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn path(
        source: u32,
        id: &str,
        x: i64,
        y: i64,
        width: i64,
        height: i64,
        rotation: Rotation,
    ) -> DisplayPath {
        DisplayPath {
            source: (0, 1, source),
            bounds: PhysicalRect {
                x,
                y,
                width,
                height,
            },
            rotation,
            identity: sha256_hex(id.as_bytes()),
            name: format!("屏 {id}"),
        }
    }

    #[test]
    fn stable_clones_negative_origins_and_rotated_pixels() {
        let main = path(1, "main", 0, 0, 2560, 1440, Rotation::Deg0);
        let clone = path(1, "clone", 0, 0, 2560, 1440, Rotation::Deg0);
        let left = path(2, "left", -1080, -80, 1080, 1920, Rotation::Deg90);
        let a = build_topology(vec![left.clone(), main.clone(), clone.clone()]).unwrap();
        let b = build_topology(vec![clone, left, main]).unwrap();
        assert_eq!(a, b);
        let DisplayTopology::DisplayLocal(t) = a else {
            panic!("expected local topology")
        };
        assert_eq!(t.displays.len(), 2);
        assert_eq!(t.displays[0].output_names.len(), 2);
        assert_eq!(t.displays[0].primary, Some(true));
        let left = &t.displays[1];
        assert_eq!(left.rotation, Rotation::Deg90);
        assert_eq!(
            left.pixel_size,
            PixelSize {
                width: 1080,
                height: 1920
            }
        );
        assert_eq!(
            left.pixel_to_native
                .unwrap()
                .pixel_to_native(10.5, 20.0)
                .unwrap(),
            (-1069.5, -60.0)
        );
    }

    #[test]
    fn incomplete_and_ambiguous_configurations_are_rejected() {
        let main = path(1, "main", 0, 0, 1920, 1080, Rotation::Deg0);
        let empty = build_topology(vec![]).unwrap_err();
        assert_eq!(
            (empty.code, empty.retry),
            ("NO_ACTIVE_DISPLAYS", "afterQuery")
        );
        assert_eq!(
            build_topology(vec![main.clone(), main.clone()])
                .unwrap_err()
                .code,
            "BACKEND_UNAVAILABLE"
        );
        assert!(
            build_topology(vec![
                main.clone(),
                path(2, "other", 0, 0, 1920, 1080, Rotation::Deg0)
            ])
            .is_err()
        );
        assert!(
            build_topology(vec![
                main,
                path(1, "clone", 0, 0, 1920, 1080, Rotation::Deg90)
            ])
            .is_err()
        );
    }
}
