//! On-demand KWin modifier-state query on the desktop authenticated by the Portal listener.
use std::io::{self, ErrorKind};
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::time::{Duration, Instant};

use deskweave_platform_api::{PlatformError, ProbeDeadline};
use rustix::event::{PollFd, PollFlags, Timespec, poll};
use rustix::net::sockopt::{set_socket_passcred, socket_peercred};
use rustix::net::{AddressFamily, SocketAddrUnix, SocketFlags, SocketType, connect, socket_with};
use rustix::process::geteuid;
use wayland_client::backend::WaylandError;
use wayland_client::protocol::{wl_callback, wl_registry};
use wayland_client::{Connection, Dispatch, EventQueue, QueueHandle};
use wayland_protocols_plasma::keystate::client::org_kde_kwin_keystate as keystate;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) struct KWinPeer {
    pub(super) listener: u32,
    pub(super) server: u32,
}

fn disconnected() -> PlatformError {
    PlatformError::session_unavailable("无法在原 Wayland 会话读取 KWin 修饰键状态。")
}

#[derive(Default)]
struct Reading {
    global: Option<u32>,
    removed: bool,
    synced: bool,
    // Only this request's modifier states, never ordinary key events.
    pressed: [Option<bool>; keystate::Key::Altgr as usize + 1],
}

impl Reading {
    fn modifier(&mut self, key: u32, value: u32) {
        if let Some(slot) = self.pressed.get_mut(key as usize) {
            *slot = keystate::State::try_from(value)
                .ok()
                .map(|v| v == keystate::State::Pressed);
        }
    }

    fn any_pressed(&self) -> Result<bool, PlatformError> {
        if self.pressed.iter().all(Option::is_none) {
            return Err(disconnected());
        }
        Ok(self.pressed.contains(&Some(true)))
    }
}

impl Dispatch<wl_registry::WlRegistry, ()> for Reading {
    fn event(
        state: &mut Self,
        _: &wl_registry::WlRegistry,
        event: wl_registry::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        match event {
            wl_registry::Event::Global {
                name,
                interface,
                version,
            } if interface == "org_kde_kwin_keystate" && version >= 5 => {
                if state.global.replace(name).is_some() {
                    state.removed = true;
                }
            }
            wl_registry::Event::GlobalRemove { name } if state.global == Some(name) => {
                state.removed = true;
            }
            _ => {}
        }
    }
}

impl Dispatch<wl_callback::WlCallback, ()> for Reading {
    fn event(
        state: &mut Self,
        _: &wl_callback::WlCallback,
        _: wl_callback::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        state.synced = true;
    }
}

impl Dispatch<keystate::OrgKdeKwinKeystate, ()> for Reading {
    fn event(
        reading: &mut Self,
        _: &keystate::OrgKdeKwinKeystate,
        event: keystate::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        if let keystate::Event::StateChanged { key, state } = event {
            reading.modifier(key, state);
        }
    }
}

fn wait(
    socket: &UnixStream,
    events: PollFlags,
    budget: &ProbeDeadline,
) -> Result<(), PlatformError> {
    let mut fds = [PollFd::new(socket, events)];
    loop {
        let interval = budget.effective_timeout(Duration::from_millis(20))?;
        let timeout = Timespec {
            tv_sec: 0,
            tv_nsec: interval.subsec_nanos().into(),
        };
        match poll(&mut fds, Some(&timeout)) {
            Ok(0) | Err(rustix::io::Errno::INTR) => {}
            Ok(_) if fds[0].revents().contains(events) => return Ok(()),
            _ => return Err(disconnected()),
        }
    }
}

fn roundtrip(
    connection: &Connection,
    queue: &mut EventQueue<Reading>,
    reading: &mut Reading,
    socket: &UnixStream,
    sender: u32,
    budget: &ProbeDeadline,
) -> Result<(), PlatformError> {
    reading.synced = false;
    connection.display().sync(&queue.handle(), ());
    loop {
        budget.check()?;
        queue
            .dispatch_pending(reading)
            .map_err(|_| disconnected())?;
        if reading.removed {
            return Err(disconnected());
        }
        if reading.synced {
            return Ok(());
        }
        match queue.flush() {
            Err(WaylandError::Io(e)) if e.kind() == ErrorKind::WouldBlock => {
                wait(socket, PollFlags::OUT, budget)?;
                continue;
            }
            result => result.map_err(|_| disconnected())?,
        }
        if let Some(guard) = queue.prepare_read() {
            wait(socket, PollFlags::IN, budget)?;
            super::kwin::check_sender(socket, sender).map_err(|_| disconnected())?;
            match guard.read() {
                Err(WaylandError::Io(e)) if e.kind() == ErrorKind::WouldBlock => {}
                result => {
                    result.map_err(|_| disconnected())?;
                }
            }
        }
    }
}

pub(super) fn any_modifier_pressed(
    path: &Path,
    peer: KWinPeer,
    probe: &ProbeDeadline,
) -> Result<bool, PlatformError> {
    let limit = probe.effective_timeout(Duration::from_secs(1))?;
    let budget = ProbeDeadline::new(Some(Instant::now() + limit), probe.cancel.clone());
    let open = || -> io::Result<UnixStream> {
        let fd = socket_with(
            AddressFamily::UNIX,
            SocketType::STREAM,
            SocketFlags::CLOEXEC | SocketFlags::NONBLOCK,
            None,
        )?;
        set_socket_passcred(&fd, true)?;
        connect(&fd, &SocketAddrUnix::new(path)?)?;
        let cred = socket_peercred(&fd)?;
        if cred.uid != geteuid() || cred.pid.as_raw_pid() as u32 != peer.listener {
            return Err(ErrorKind::PermissionDenied.into());
        }
        Ok(UnixStream::from(fd))
    };
    let socket = open().map_err(|_| disconnected())?;
    let connection = Connection::from_socket(socket.try_clone().map_err(|_| disconnected())?)
        .map_err(|_| disconnected())?;
    let mut queue = connection.new_event_queue();
    let registry = connection.display().get_registry(&queue.handle(), ());
    let mut reading = Reading::default();
    roundtrip(
        &connection,
        &mut queue,
        &mut reading,
        &socket,
        peer.server,
        &budget,
    )?;
    let name = reading.global.ok_or_else(|| {
        PlatformError::capability_not_implemented(
            "当前 KWin 未提供第 5 版修饰键状态接口，无法核验全桌面键鼠状态和在途释放。",
        )
    })?;
    let modifiers =
        registry.bind::<keystate::OrgKdeKwinKeystate, _, _>(name, 5, &queue.handle(), ());
    modifiers.fetchStates();
    roundtrip(
        &connection,
        &mut queue,
        &mut reading,
        &socket,
        peer.server,
        &budget,
    )?;
    budget.check()?;
    reading.any_pressed()
}

#[cfg(test)]
mod tests {
    use super::*;
    use deskweave_platform_api::ProbeCancel;

    #[test]
    fn a_current_pressed_modifier_is_distinct_from_locks_and_unknown_states() {
        let mut reading = Reading::default();
        let shift = keystate::Key::Shift as u32;
        assert_eq!(
            reading.any_pressed().unwrap_err().code,
            "SESSION_UNAVAILABLE"
        );
        reading.modifier(shift, keystate::State::Pressed as u32);
        assert!(reading.any_pressed().unwrap());
        for value in [
            keystate::State::Latched,
            keystate::State::Locked,
            keystate::State::Unlocked,
        ] {
            reading.modifier(shift, value as u32);
            assert!(!reading.any_pressed().unwrap());
        }
        reading.modifier(shift, u32::MAX);
        reading.modifier(u32::MAX, keystate::State::Pressed as u32);
        assert_eq!(
            reading.any_pressed().unwrap_err().code,
            "SESSION_UNAVAILABLE"
        );
    }

    #[test]
    fn a_silent_display_honors_the_deadline_and_cancellation() {
        let (reader, _writer) = UnixStream::pair().unwrap();
        let budget = ProbeDeadline::new(Some(Instant::now() + Duration::from_millis(10)), None);
        assert_eq!(
            wait(&reader, PollFlags::IN, &budget).unwrap_err().code,
            "DEADLINE_EXCEEDED"
        );
        let cancel = ProbeCancel::new();
        cancel.cancel();
        let budget = ProbeDeadline::new(None, Some(cancel));
        assert_eq!(
            wait(&reader, PollFlags::IN, &budget).unwrap_err().code,
            "SESSION_UNAVAILABLE"
        );
    }
}
