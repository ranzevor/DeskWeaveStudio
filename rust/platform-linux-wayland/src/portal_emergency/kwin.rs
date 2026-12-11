use std::io::{self, IoSliceMut};
use std::mem::MaybeUninit;
use std::os::unix::net::UnixStream;

use async_io::Async;
use futures_lite::io::AsyncWriteExt;
use rustix::net::sockopt::set_socket_passcred;
use rustix::net::{RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags, ReturnFlags, recvmsg};
use rustix::process::geteuid;

use super::Availability;

fn child_of(status: &str, parent: u32, uid: u32) -> bool {
    let field = |name: &str| status.lines().find_map(|line| line.strip_prefix(name));
    let ppid = field("PPid:").and_then(|s| s.trim().parse::<u32>().ok());
    let effective = field("Uid:")
        .and_then(|s| s.split_whitespace().nth(1))
        .and_then(|s| s.parse::<u32>().ok());
    ppid == Some(parent) && effective == Some(uid)
}

fn authenticated_read(
    stream: &UnixStream,
    data: &mut [u8],
    pid: u32,
    uid: u32,
    flags: RecvFlags,
) -> io::Result<usize> {
    let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmCredentials(1))];
    let mut control = RecvAncillaryBuffer::new(&mut space);
    let result = recvmsg(
        stream,
        &mut [IoSliceMut::new(data)],
        &mut control,
        flags | RecvFlags::CMSG_CLOEXEC,
    )?;
    let mut messages = control.drain();
    let trusted = matches!(messages.next(),Some(RecvAncillaryMessage::ScmCredentials(who))
        if who.pid.as_raw_pid() as u32 == pid && who.uid.as_raw()==uid);
    if !trusted
        || messages.next().is_some()
        || result
            .flags
            .intersects(ReturnFlags::CTRUNC | ReturnFlags::TRUNC)
    {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    if result.bytes == 0 {
        return Err(io::ErrorKind::UnexpectedEof.into());
    }
    Ok(result.bytes)
}

/// Check the kernel sender before handing the pending bytes to the Wayland protocol decoder.
pub(super) fn check_sender(socket: &UnixStream, pid: u32) -> io::Result<()> {
    authenticated_read(socket, &mut [0], pid, geteuid().as_raw(), RecvFlags::PEEK).map(|_| ())
}

async fn serves_display(mut socket: &Async<UnixStream>, pid: u32, uid: u32) -> io::Result<()> {
    // wl_display@1.sync(new wl_callback@2) on this otherwise unused Wayland connection.
    // SO_PEERCRED identifies the listener. SCM_CREDENTIALS on the callback identifies the
    // process actually serving its inherited socket, including when /proc/<pid>/fd is private.
    set_socket_passcred(socket, true)?;
    let mut request = [0u8; 12];
    request[..4].copy_from_slice(&1u32.to_ne_bytes());
    request[4..8].copy_from_slice(&(12u32 << 16).to_ne_bytes());
    request[8..12].copy_from_slice(&2u32.to_ne_bytes());
    socket.write_all(&request).await?;
    let mut reply = [0u8; 12];
    let mut filled = 0;
    while filled < reply.len() {
        filled += socket
            .read_with(|stream| {
                authenticated_read(stream, &mut reply[filled..], pid, uid, RecvFlags::empty())
            })
            .await?;
    }
    // wl_callback@2.done(uint32_t serial), with no descriptors.
    if reply[..4] != 2u32.to_ne_bytes() || reply[4..8] != (12u32 << 16).to_ne_bytes() {
        return Err(io::ErrorKind::InvalidData.into());
    }
    Ok(())
}

pub(super) async fn verify(
    socket: &Async<UnixStream>,
    listener: u32,
    wrapper: Option<u32>,
    kwin: Option<u32>,
) -> Result<(), Availability> {
    match (wrapper, kwin) {
        (None, None) => Ok(()),
        (None, Some(pid)) if pid == listener => Ok(()),
        (Some(parent), Some(child)) if parent == listener && child != parent => {
            let uid = geteuid().as_raw();
            let status = std::fs::read_to_string(format!("/proc/{child}/status"))
                .map_err(|_| Availability::SessionUnavailable)?;
            if !child_of(&status, parent, uid) {
                return Err(Availability::SessionUnavailable);
            }
            serves_display(socket, child, uid)
                .await
                .map_err(|_| Availability::SessionUnavailable)
        }
        _ => Err(Availability::SessionUnavailable),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};

    #[test]
    fn checking_a_wayland_reply_preserves_it_for_the_protocol_decoder() {
        let (mut client, mut server) = UnixStream::pair().unwrap();
        set_socket_passcred(&client, true).unwrap();
        server.write_all(b"reply").unwrap();
        let pid = std::process::id();
        assert!(check_sender(&client, pid + 1).is_err());
        check_sender(&client, pid).unwrap();
        let mut data = [0; 5];
        client.read_exact(&mut data).unwrap();
        assert_eq!(&data, b"reply");
    }

    #[test]
    fn wrapper_requires_kernel_parent_and_effective_uid() {
        let status = "Name:\tkwin_wayland\nPPid:\t71\nUid:\t1001 1001 1001 1001\n";
        assert!(child_of(status, 71, 1001));
        assert!(!child_of(status, 72, 1001));
        assert!(!child_of(status, 71, 1000));
    }

    #[test]
    fn wayland_callback_is_authenticated_on_the_connected_socket() {
        for (pid, object, accepted) in [
            (std::process::id(), 2u32, true),
            (std::process::id() + 1, 2, false),
            (std::process::id(), 3, false),
        ] {
            let (client, mut server) = UnixStream::pair().unwrap();
            let client = Async::new(client).unwrap();
            let sender = std::thread::spawn(move || {
                let mut request = [0u8; 12];
                server.read_exact(&mut request).unwrap();
                assert_eq!(&request[..4], &1u32.to_ne_bytes());
                assert_eq!(&request[4..8], &(12u32 << 16).to_ne_bytes());
                assert_eq!(&request[8..], &2u32.to_ne_bytes());
                request[..4].copy_from_slice(&object.to_ne_bytes());
                server.write_all(&request).unwrap();
            });
            assert_eq!(
                async_io::block_on(serves_display(&client, pid, geteuid().as_raw())).is_ok(),
                accepted
            );
            sender.join().unwrap();
        }
    }
}
