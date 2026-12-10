use deskweave_platform_api::{PlatformError, ProbeDeadline};
use x11rb::connection::Connection;
use x11rb::errors::{ConnectionError, ReplyError};
use x11rb::protocol::ErrorKind;
use x11rb::protocol::xinput::{self, ConnectionExt as _, DeviceClassData};
use x11rb::protocol::xproto::{ConnectionExt as _, KeyButMask};

use crate::X11Display;
use crate::connection::{self, OpenError, X11Connection};

fn unavailable() -> PlatformError {
    PlatformError::session_unavailable("无法查询当前 X11 输入桌面的状态。")
}

fn denied() -> PlatformError {
    PlatformError::new(
        "RESOURCE_DENIED",
        "当前 Agent 未获准读取 X11 输入桌面的状态。",
    )
}

fn reply_error(error: ReplyError) -> PlatformError {
    match error {
        ReplyError::X11Error(x) if x.error_kind == ErrorKind::Access => denied(),
        _ => unavailable(),
    }
}

fn buttons_down(connection: &X11Connection) -> Result<bool, PlatformError> {
    let xi2 = match connection.xinput_xi_query_version(2, 0) {
        Ok(cookie) => cookie.reply().map_err(reply_error)?.major_version >= 2,
        Err(ConnectionError::UnsupportedExtension) => false,
        Err(_) => return Err(unavailable()),
    };
    if xi2 {
        let devices = connection
            .xinput_xi_query_device(xinput::Device::ALL)
            .map_err(|_| unavailable())?
            .reply()
            .map_err(reply_error)?;
        return Ok(devices.infos.iter().filter(|d| d.enabled).any(|device| {
            device.classes.iter().any(|class| {
                matches!(&class.data, DeviceClassData::Button(b) if b.state.iter().any(|word| *word != 0))
            })
        }));
    }
    let root = connection
        .setup()
        .roots
        .first()
        .ok_or_else(unavailable)?
        .root;
    let reply = connection
        .query_pointer(root)
        .map_err(|_| unavailable())?
        .reply()
        .map_err(reply_error)?;
    let buttons = KeyButMask::BUTTON1
        | KeyButMask::BUTTON2
        | KeyButMask::BUTTON3
        | KeyButMask::BUTTON4
        | KeyButMask::BUTTON5;
    Ok(u16::from(reply.mask & buttons) != 0)
}

fn verify_samples(
    probe: &ProbeDeadline,
    key_down: impl FnOnce() -> Result<bool, PlatformError>,
    button_down: impl FnOnce() -> Result<bool, PlatformError>,
) -> Result<(), PlatformError> {
    probe.check()?;
    if key_down()? {
        return Err(PlatformError::new(
            "RESOURCE_DENIED",
            "X11 输入桌面报告按键仍按下。",
        ));
    }
    probe.check()?;
    if button_down()? {
        return Err(PlatformError::new(
            "RESOURCE_DENIED",
            "X11 输入桌面报告鼠标按钮仍按下。",
        ));
    }
    // Separate logical snapshots neither establish an all-up instant nor drain
    // pending native releases from another connection.
    Err(PlatformError::capability_not_implemented(
        "当前 X11 后端无法确认全部按键与鼠标按钮在同一时刻均已松开，也无法确认先前的在途释放已结束。",
    ))
}

fn query_inputs(display: X11Display, probe: &ProbeDeadline) -> Result<(), PlatformError> {
    let connection = connection::open(display, probe).map_err(|error| match error {
        OpenError::SessionUnavailable => unavailable(),
        OpenError::AuthorizationFailed => denied(),
    })?;
    verify_samples(
        probe,
        || {
            let keys = connection
                .query_keymap()
                .map_err(|_| unavailable())?
                .reply()
                .map_err(reply_error)?
                .keys;
            Ok(keys.iter().any(|bits| *bits != 0))
        },
        || buttons_down(&connection),
    )
}

impl X11Display {
    /// Checks this verified local X11 endpoint, then revalidates its login session binding.
    pub fn verify_takeover_input_state(
        self,
        probe: &ProbeDeadline,
        current_display: impl FnOnce() -> Result<Option<Self>, PlatformError>,
    ) -> Result<(), PlatformError> {
        probe.check()?;
        let result = query_inputs(self, probe);
        probe.check()?;
        if current_display()? != Some(self) {
            return Err(PlatformError::session_unavailable(
                "人工接管核验期间 X11 会话或本地显示端点发生变化。",
            ));
        }
        probe.check()?;
        result
    }
}

#[cfg(test)]
mod tests {
    use std::cell::Cell;

    use deskweave_platform_api::ProbeCancel;

    use super::*;

    #[test]
    fn key_and_button_handoff_never_confirms_all_inputs_up() {
        let held = Cell::new((false, true));
        let result = verify_samples(
            &ProbeDeadline::unlimited(),
            || {
                let sampled_key = held.get().0;
                held.set((true, true));
                held.set((true, false));
                Ok(sampled_key)
            },
            || Ok(held.get().1),
        );
        assert_eq!(result.unwrap_err().code, "CAPABILITY_NOT_IMPLEMENTED");
        assert!(held.get().0);
    }

    #[test]
    fn key_or_button_observed_down_is_reported_even_if_later_released() {
        let probe = ProbeDeadline::unlimited();
        let key =
            verify_samples(&probe, || Ok(true), || panic!("key already observed")).unwrap_err();
        assert_eq!(key.code, "RESOURCE_DENIED");
        assert!(key.message.contains("按键仍按下"));
        let button = verify_samples(&probe, || Ok(false), || Ok(true)).unwrap_err();
        assert_eq!(button.code, "RESOURCE_DENIED");
        assert!(button.message.contains("鼠标按钮仍按下"));
    }

    #[test]
    fn cancelled_key_query_stops_before_pointer_query() {
        let cancel = ProbeCancel::new();
        let probe = ProbeDeadline::new(None, Some(cancel.clone()));
        let result = verify_samples(
            &probe,
            || {
                cancel.cancel();
                Ok(false)
            },
            || panic!("cancelled"),
        );
        assert_eq!(result.unwrap_err().code, "SESSION_UNAVAILABLE");
    }
}
