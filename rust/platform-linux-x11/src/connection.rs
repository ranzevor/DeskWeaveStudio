use std::cell::Cell;
use std::io::{self, IoSlice};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::time::{Duration, Instant};

use deskweave_platform_api::{ProbeCancel, ProbeDeadline};
use rustix::event::{PollFd, PollFlags, Timespec, poll};
use rustix::net::sockopt::socket_peercred;
use rustix::net::{AddressFamily, SocketAddrUnix, SocketFlags, SocketType, connect, socket_with};
use rustix::process::{Uid, geteuid};
use x11rb::errors::ConnectError;
use x11rb::rust_connection::{DefaultStream, PollMode, RustConnection, Stream};
use x11rb::utils::RawFdContainer;

use crate::{X11Display, x11_socket_path_identity};

mod authority;

pub(crate) type X11Connection = RustConnection<BoundedStream>;

#[derive(Debug)]
pub(crate) enum OpenError {
    SessionUnavailable,
    AuthorizationFailed,
}

const SETUP_BUDGET: Duration = Duration::from_millis(400);

pub(crate) fn open(display: X11Display, probe: &ProbeDeadline) -> Result<X11Connection, OpenError> {
    let limit = Instant::now() + SETUP_BUDGET;
    let deadline = probe.deadline.map_or(limit, |deadline| deadline.min(limit));
    let setup = ProbeDeadline::new(Some(deadline), probe.cancel.clone());
    let path = PathBuf::from(format!("/tmp/.X11-unix/X{}", display.number));
    let verify_endpoint = || {
        if setup.check().is_ok() && x11_socket_path_identity(&path) == Some(display.endpoint) {
            Ok(())
        } else {
            Err(OpenError::SessionUnavailable)
        }
    };
    verify_endpoint()?;
    let address = SocketAddrUnix::new(&path).map_err(|_| OpenError::SessionUnavailable)?;
    let socket = socket_with(
        AddressFamily::UNIX,
        SocketType::STREAM,
        SocketFlags::CLOEXEC | SocketFlags::NONBLOCK,
        None,
    )
    .map_err(|_| OpenError::SessionUnavailable)?;
    connect(&socket, &address).map_err(|_| OpenError::SessionUnavailable)?;
    verify_endpoint()?;
    let peer = socket_peercred(&socket).map_err(|_| OpenError::AuthorizationFailed)?;
    if !is_x11_peer_authorized(peer.uid, geteuid()) {
        return Err(OpenError::AuthorizationFailed);
    }
    let (stream, (family, host)) = DefaultStream::from_unix_stream(UnixStream::from(socket))
        .map_err(|_| OpenError::SessionUnavailable)?;
    let (auth_name, auth_data) = authority::load(family, &host, display.number, &setup)?;
    verify_endpoint()?;
    let stream = BoundedStream {
        stream,
        deadline: Cell::new(deadline),
        cancel: probe.cancel.clone(),
    };
    let connection = RustConnection::connect_to_stream_with_auth_info(
        stream,
        display.screen,
        auth_name,
        auth_data,
    )
    .map_err(|error| match error {
        ConnectError::SetupFailed(_) | ConnectError::SetupAuthenticate(_) => {
            OpenError::AuthorizationFailed
        }
        _ => OpenError::SessionUnavailable,
    })?;
    verify_endpoint()?;
    Ok(connection)
}

fn is_x11_peer_authorized(peer: Uid, current: Uid) -> bool {
    peer == current || peer.is_root()
}

pub(crate) struct BoundedStream {
    stream: DefaultStream,
    deadline: Cell<Instant>,
    cancel: Option<ProbeCancel>,
}

impl BoundedStream {
    pub(crate) fn set_budget(&self, budget: Duration) {
        self.deadline.set(Instant::now() + budget);
    }

    fn remaining(&self) -> io::Result<Duration> {
        if self.cancel.as_ref().is_some_and(ProbeCancel::is_cancelled) {
            return Err(io::ErrorKind::ConnectionAborted.into());
        }
        let remaining = self
            .deadline
            .get()
            .saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            Err(io::ErrorKind::TimedOut.into())
        } else {
            Ok(remaining)
        }
    }
}

impl Stream for BoundedStream {
    fn poll(&self, mode: PollMode) -> io::Result<()> {
        let mut events = PollFlags::empty();
        if mode.readable() {
            events |= PollFlags::IN;
        }
        if mode.writable() {
            events |= PollFlags::OUT;
        }
        let mut fds = [PollFd::new(&self.stream, events)];
        loop {
            let remaining = self.remaining()?;
            let wait = if self.cancel.is_some() {
                remaining.min(Duration::from_millis(10))
            } else {
                remaining
            };
            let timeout = Timespec {
                tv_sec: wait.as_secs() as i64,
                tv_nsec: wait.subsec_nanos().into(),
            };
            match poll(&mut fds, Some(&timeout)) {
                Ok(0) => continue,
                Ok(_) => return Ok(()),
                Err(rustix::io::Errno::INTR) => continue,
                Err(error) => return Err(error.into()),
            }
        }
    }

    fn read(&self, buf: &mut [u8], fds: &mut Vec<RawFdContainer>) -> io::Result<usize> {
        self.remaining()?;
        self.stream.read(buf, fds)
    }

    fn write(&self, buf: &[u8], fds: &mut Vec<RawFdContainer>) -> io::Result<usize> {
        self.remaining()?;
        self.stream.write(buf, fds)
    }

    fn write_vectored(
        &self,
        bufs: &[IoSlice<'_>],
        fds: &mut Vec<RawFdContainer>,
    ) -> io::Result<usize> {
        self.remaining()?;
        self.stream.write_vectored(bufs, fds)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cancelling_an_idle_socket_aborts_a_pending_reply_read() {
        use std::sync::mpsc;
        use std::thread;

        let (client, _server) = UnixStream::pair().unwrap();
        let (stream, _) = DefaultStream::from_unix_stream(client).unwrap();
        let cancel = ProbeCancel::new();
        let waiting = BoundedStream {
            stream,
            deadline: Cell::new(Instant::now() + Duration::from_secs(5)),
            cancel: Some(cancel.clone()),
        };
        let (started, ready) = mpsc::channel();
        let (finished, result) = mpsc::channel();
        thread::scope(|scope| {
            scope.spawn(move || {
                started.send(()).unwrap();
                finished
                    .send(waiting.poll(PollMode::Readable).unwrap_err().kind())
                    .unwrap();
            });
            ready.recv().unwrap();
            cancel.cancel();
            assert_eq!(
                result.recv_timeout(Duration::from_secs(1)).unwrap(),
                io::ErrorKind::ConnectionAborted
            );
        });
    }

    #[test]
    fn xauthority_is_only_used_with_the_login_user_or_system_x_server() {
        let login_user = Uid::from_raw(1000);
        assert!(is_x11_peer_authorized(login_user, login_user));
        assert!(is_x11_peer_authorized(Uid::ROOT, login_user));
        assert!(!is_x11_peer_authorized(Uid::from_raw(1001), login_user));
    }
}
