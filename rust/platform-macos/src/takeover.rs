//! Read-only takeover checks on the caller's active Quartz login session.
use deskweave_platform_api::{PlatformError, ProbeDeadline};

fn any_down<T>(
    probe: &ProbeDeadline,
    values: impl Iterator<Item = T>,
    mut read: impl FnMut(T) -> bool,
) -> Result<bool, PlatformError> {
    for value in values {
        probe.check()?;
        if read(value) {
            return Ok(true);
        }
    }
    Ok(false)
}

fn verify_inputs(
    probe: &ProbeDeadline,
    mut context: impl FnMut() -> Result<u64, PlatformError>,
    key_down: impl FnMut(u16) -> bool,
    button_down: impl FnMut(u32) -> bool,
) -> Result<(), PlatformError> {
    probe.check()?;
    let revision = context()?;
    // Quartz virtual key codes and the five buttons supported by the desktop protocol.
    let held = any_down(probe, 0..=0x7f, key_down)? || any_down(probe, 0..5, button_down)?;
    probe.check()?;
    let current = context()?;
    probe.check()?;
    if revision != current {
        return Err(PlatformError::session_unavailable(
            "人工接管核验期间 macOS 急停会话已变化。",
        ));
    }
    if held {
        return Err(PlatformError::new(
            "RESOURCE_DENIED",
            "Quartz 报告当前登录会话仍有按键或鼠标按钮按下。",
        ));
    }
    Err(PlatformError::capability_not_implemented(
        "Quartz 逐项读数无法证明键鼠在同一时刻全部松开，也无法确认在途释放已结束。",
    ))
}

#[cfg(target_os = "macos")]
mod native {
    use deskweave_platform_api::{
        CleanupOutcome, HeldInput, InputEmitter, NativeInputAction, PlatformError, ProbeDeadline,
        SubmissionOutcome, TargetToken,
    };

    use super::verify_inputs;
    use crate::{MacOsBackend, input_monitoring_granted};

    // kCGEventSourceStateCombinedSessionState is scoped to this user login session.
    const COMBINED_SESSION_STATE: i32 = 0;

    #[link(name = "CoreGraphics", kind = "framework")]
    unsafe extern "C" {
        fn CGEventSourceKeyState(state: i32, key: u16) -> bool;
        fn CGEventSourceButtonState(state: i32, button: u32) -> bool;
    }

    impl InputEmitter for MacOsBackend {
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
            let emergency = self.emergency.clone();
            self.native_probe_executor.run(probe, move |probe| {
                verify_inputs(
                    probe,
                    || {
                        let revision = emergency.active_console_revision()?;
                        probe.check()?;
                        if !input_monitoring_granted() {
                            return Err(PlatformError::new(
                                "RESOURCE_DENIED",
                                "当前 macOS Agent 缺少读取接管输入状态的输入监控授权。",
                            ));
                        }
                        Ok(revision)
                    },
                    |key| unsafe { CGEventSourceKeyState(COMBINED_SESSION_STATE, key) },
                    |button| unsafe { CGEventSourceButtonState(COMBINED_SESSION_STATE, button) },
                )
            })
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use deskweave_platform_api::ProbeCancel;
    use std::time::Instant;

    #[test]
    fn observed_keys_and_each_supported_button_deny_takeover() {
        let probe = ProbeDeadline::unlimited();
        for key in [0, 0x3c, 0x7f] {
            let error = verify_inputs(&probe, || Ok(1), |k| k == key, |_| false).unwrap_err();
            assert_eq!(error.code, "RESOURCE_DENIED");
        }
        for button in 0..5 {
            let error = verify_inputs(&probe, || Ok(1), |_| false, |b| b == button).unwrap_err();
            assert_eq!(error.code, "RESOURCE_DENIED");
        }
    }

    #[test]
    fn all_up_samples_do_not_complete_an_uncertain_lease() {
        let mut keys = 0;
        let mut buttons = 0;
        let error = verify_inputs(
            &ProbeDeadline::unlimited(),
            || Ok(1),
            |_| {
                keys += 1;
                false
            },
            |_| {
                buttons += 1;
                false
            },
        )
        .unwrap_err();
        assert_eq!((keys, buttons), (128, 5));
        assert_eq!(error.code, "CAPABILITY_NOT_IMPLEMENTED");
    }

    #[test]
    fn a_context_change_or_revocation_discards_the_observation() {
        for first_held in [true, false] {
            for after in [
                Ok(2),
                Err(PlatformError::new(
                    "RESOURCE_DENIED",
                    "输入监控授权已撤销。",
                )),
            ] {
                let expected = if after.is_ok() {
                    "SESSION_UNAVAILABLE"
                } else {
                    "RESOURCE_DENIED"
                };
                let mut contexts = [Ok(1), after].into_iter();
                let error = verify_inputs(
                    &ProbeDeadline::unlimited(),
                    || contexts.next().unwrap(),
                    |_| first_held,
                    |_| false,
                )
                .unwrap_err();
                assert_eq!(error.code, expected);
                if expected == "RESOURCE_DENIED" {
                    assert_eq!(error.message, "输入监控授权已撤销。");
                }
            }
        }
        let error = verify_inputs(
            &ProbeDeadline::unlimited(),
            || Err(PlatformError::session_unavailable("会话已锁定。")),
            |_| panic!("inactive desktop must not be read"),
            |_| panic!("inactive desktop must not be read"),
        )
        .unwrap_err();
        assert_eq!(error.code, "SESSION_UNAVAILABLE");
    }

    #[test]
    fn expired_and_cancelled_probes_do_not_publish_input() {
        let expired = ProbeDeadline::new(Some(Instant::now()), None);
        let error = verify_inputs(
            &expired,
            || panic!("expired probe must not read session"),
            |_| false,
            |_| false,
        )
        .unwrap_err();
        assert_eq!(error.code, "DEADLINE_EXCEEDED");
        let cancel = ProbeCancel::new();
        let probe = ProbeDeadline::new(None, Some(cancel.clone()));
        let error = verify_inputs(
            &probe,
            || Ok(1),
            |_| {
                cancel.cancel();
                true
            },
            |_| panic!("cancelled probe must not read more input"),
        )
        .unwrap_err();
        assert_eq!(error.code, "SESSION_UNAVAILABLE");
    }
}
