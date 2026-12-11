//! On-demand KWin modifier-state query on the desktop authenticated by the Portal listener.
use std::io::{self, ErrorKind, Read, Write};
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

// Only verified bytes reach the SDK. Its read loop sees one finite batch at a time.
const CHUNK: usize = 4096;

struct DisplayQuery {
    connection: Connection,
    relay: UnixStream,
    remote: UnixStream,
    sender: u32,
}

impl DisplayQuery {
    fn new(remote: UnixStream, sender: u32) -> Result<Self, PlatformError> {
        let (decoder, relay) = UnixStream::pair().map_err(|_| disconnected())?;
        decoder.set_nonblocking(true).map_err(|_| disconnected())?;
        relay.set_nonblocking(true).map_err(|_| disconnected())?;
        let connection = Connection::from_socket(decoder).map_err(|_| disconnected())?;
        Ok(Self {
            connection,
            relay,
            remote,
            sender,
        })
    }

    fn send_requests(
        &mut self,
        queue: &EventQueue<Reading>,
        budget: &ProbeDeadline,
    ) -> Result<(), PlatformError> {
        let mut bytes = [0; CHUNK];
        loop {
            budget.check()?;
            let flushed = match queue.flush() {
                Ok(()) => true,
                Err(WaylandError::Io(e)) if e.kind() == ErrorKind::WouldBlock => false,
                _ => return Err(disconnected()),
            };
            loop {
                budget.check()?;
                let size = match self.relay.read(&mut bytes) {
                    Ok(0) => return Err(disconnected()),
                    Ok(n) => n,
                    Err(e) if e.kind() == ErrorKind::Interrupted => continue,
                    Err(e) if e.kind() == ErrorKind::WouldBlock => break,
                    Err(_) => return Err(disconnected()),
                };
                let mut pending = &bytes[..size];
                while !pending.is_empty() {
                    budget.check()?;
                    match self.remote.write(pending) {
                        Ok(0) => return Err(disconnected()),
                        Ok(n) => pending = &pending[n..],
                        Err(e) if e.kind() == ErrorKind::WouldBlock => {
                            wait(&self.remote, PollFlags::OUT, budget)?
                        }
                        Err(e) if e.kind() == ErrorKind::Interrupted => {}
                        Err(_) => return Err(disconnected()),
                    }
                }
            }
            if flushed {
                return Ok(());
            }
        }
    }

    fn receive(
        &self,
        bytes: &mut [u8; CHUNK],
        budget: &ProbeDeadline,
    ) -> Result<usize, PlatformError> {
        loop {
            budget.check()?;
            match super::kwin::authenticated_read(
                &self.remote,
                bytes,
                self.sender,
                geteuid().as_raw(),
            ) {
                Ok(n) => {
                    budget.check()?;
                    return Ok(n);
                }
                Err(e) if e.kind() == ErrorKind::Interrupted => {}
                Err(e) if e.kind() == ErrorKind::WouldBlock => {
                    wait(&self.remote, PollFlags::IN, budget)?
                }
                Err(_) => return Err(disconnected()),
            }
        }
    }

    fn roundtrip(
        &mut self,
        queue: &mut EventQueue<Reading>,
        reading: &mut Reading,
        budget: &ProbeDeadline,
    ) -> Result<(), PlatformError> {
        reading.synced = false;
        self.connection.display().sync(&queue.handle(), ());
        self.send_requests(queue, budget)?;
        let mut bytes = [0; CHUNK];
        while !reading.synced {
            let n = self.receive(&mut bytes, budget)?;
            let mut pending = &bytes[..n];
            while !pending.is_empty() {
                budget.check()?;
                match self.relay.write(pending) {
                    Ok(0) => return Err(disconnected()),
                    Ok(n) => pending = &pending[n..],
                    Err(e) if e.kind() == ErrorKind::Interrupted => continue,
                    Err(e) if e.kind() == ErrorKind::WouldBlock => {}
                    Err(_) => return Err(disconnected()),
                }
                if let Some(guard) = queue.prepare_read() {
                    match guard.read() {
                        Err(WaylandError::Io(e)) if e.kind() == ErrorKind::WouldBlock => {}
                        result => {
                            result.map_err(|_| disconnected())?;
                        }
                    }
                }
                queue
                    .dispatch_pending(reading)
                    .map_err(|_| disconnected())?;
                if reading.removed {
                    return Err(disconnected());
                }
            }
        }
        budget.check()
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
    let mut display = DisplayQuery::new(socket, peer.server)?;
    let mut queue = display.connection.new_event_queue();
    let registry = display
        .connection
        .display()
        .get_registry(&queue.handle(), ());
    let mut reading = Reading::default();
    display.roundtrip(&mut queue, &mut reading, &budget)?;
    let name = reading.global.ok_or_else(|| {
        PlatformError::capability_not_implemented(
            "当前 KWin 未提供第 5 版修饰键状态接口，无法核验全桌面键鼠状态和在途释放。",
        )
    })?;
    let modifiers =
        registry.bind::<keystate::OrgKdeKwinKeystate, _, _>(name, 5, &queue.handle(), ());
    modifiers.fetchStates();
    display.roundtrip(&mut queue, &mut reading, &budget)?;
    budget.check()?;
    reading.any_pressed()
}

#[cfg(test)]
mod tests {
    use super::*;
    use deskweave_platform_api::ProbeCancel;

    fn registry_global(registry: u32, name: u32, interface: &str, version: u32) -> Vec<u8> {
        let len = interface.len() + 1;
        let padded = len.next_multiple_of(4);
        let mut message = Vec::with_capacity(20 + padded);
        for value in [registry, ((20 + padded) as u32) << 16, name, len as u32] {
            message.extend(value.to_ne_bytes());
        }
        message.extend(interface.bytes());
        message.resize(16 + padded, 0);
        message.extend(version.to_ne_bytes());
        message
    }

    #[test]
    fn registry_roundtrip_handles_multiple_batches_and_a_live_display_that_lacks_a_reply() {
        use std::sync::atomic::{AtomicBool, Ordering};
        for acknowledge in [true, false] {
            let (remote, peer) = UnixStream::pair().unwrap();
            remote.set_nonblocking(true).unwrap();
            set_socket_passcred(&remote, true).unwrap();
            peer.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
            peer.set_write_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            let mut display = DisplayQuery::new(remote, std::process::id()).unwrap();
            let mut queue = display.connection.new_event_queue();
            let _registry = display
                .connection
                .display()
                .get_registry(&queue.handle(), ());
            let done = AtomicBool::new(false);
            std::thread::scope(|scope| {
                scope.spawn(|| {
                    let mut peer = &peer;
                    let mut requests = [0; 24];
                    peer.read_exact(&mut requests).unwrap();
                    let registry = u32::from_ne_bytes(requests[8..12].try_into().unwrap());
                    let callback = u32::from_ne_bytes(requests[20..24].try_into().unwrap());
                    // The compositor advertises only v4 and enough ordinary globals for several reads.
                    peer.write_all(&registry_global(registry, 1, "org_kde_kwin_keystate", 4))
                        .unwrap();
                    let mut initial = Vec::new();
                    for name in 2..150 {
                        initial.extend(registry_global(registry, name, "wl_output", 1));
                    }
                    peer.write_all(&initial).unwrap();
                    if acknowledge {
                        for word in [callback, 12 << 16, 1] {
                            peer.write_all(&word.to_ne_bytes()).unwrap();
                        }
                    } else {
                        // Normal registry changes keep arriving while this sync is still pending.
                        for name in 150..200 {
                            if done.load(Ordering::Acquire) {
                                break;
                            }
                            peer.write_all(&registry_global(registry, name, "wl_output", 1))
                                .unwrap();
                            std::thread::sleep(Duration::from_millis(5));
                        }
                    }
                });
                let limit = if acknowledge {
                    Duration::from_secs(2)
                } else {
                    Duration::from_millis(100)
                };
                let budget = ProbeDeadline::new(Some(Instant::now() + limit), None);
                let mut reading = Reading::default();
                let result = display.roundtrip(&mut queue, &mut reading, &budget);
                done.store(true, Ordering::Release);
                if acknowledge {
                    result.unwrap();
                    assert!(reading.synced);
                    assert_eq!(reading.global, None);
                } else {
                    assert_eq!(result.unwrap_err().code, "DEADLINE_EXCEEDED");
                    assert!(!reading.synced);
                }
            });
        }
    }

    #[test]
    fn each_received_batch_is_bounded_and_checked_for_its_sender() {
        let (remote, mut peer) = UnixStream::pair().unwrap();
        remote.set_nonblocking(true).unwrap();
        set_socket_passcred(&remote, true).unwrap();
        let mut query = DisplayQuery::new(remote, std::process::id()).unwrap();
        let budget = ProbeDeadline::new(Some(Instant::now() + Duration::from_secs(1)), None);
        let mut bytes = [0; CHUNK];
        peer.write_all(&[7; CHUNK + 1]).unwrap();
        assert_eq!(query.receive(&mut bytes, &budget).unwrap(), CHUNK);
        assert!(bytes.iter().all(|byte| *byte == 7));
        // The next byte is already readable. A changed expected identity still rejects this batch.
        query.sender += 1;
        assert_eq!(
            query.receive(&mut bytes, &budget).unwrap_err().code,
            "SESSION_UNAVAILABLE"
        );
    }

    #[test]
    fn a_ready_input_queue_still_checks_cancellation_and_expiry_between_batches() {
        let (remote, mut peer) = UnixStream::pair().unwrap();
        remote.set_nonblocking(true).unwrap();
        set_socket_passcred(&remote, true).unwrap();
        let query = DisplayQuery::new(remote, std::process::id()).unwrap();
        peer.write_all(&[3; CHUNK * 3]).unwrap();
        let cancel = ProbeCancel::new();
        let mut budget = ProbeDeadline::new(
            Some(Instant::now() + Duration::from_secs(1)),
            Some(cancel.clone()),
        );
        let mut bytes = [0; CHUNK];
        assert_eq!(query.receive(&mut bytes, &budget).unwrap(), CHUNK);
        budget.deadline = Some(Instant::now());
        assert_eq!(
            query.receive(&mut bytes, &budget).unwrap_err().code,
            "DEADLINE_EXCEEDED"
        );
        cancel.cancel();
        assert_eq!(
            query.receive(&mut bytes, &budget).unwrap_err().code,
            "SESSION_UNAVAILABLE"
        );
    }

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
