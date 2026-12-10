use std::fs::File;
use std::io::{self, BufRead, BufReader, Read};
use std::path::{Path, PathBuf};

use deskweave_platform_api::ProbeDeadline;
use rustix::fs::{Mode, OFlags, open};
use rustix::io::Errno;
use x11rb_protocol::xauth::Family;

use super::OpenError;

type Authority = (Vec<u8>, Vec<u8>);

pub(super) fn load(
    family: Family,
    host: &[u8],
    display: u16,
    probe: &ProbeDeadline,
) -> Result<Authority, OpenError> {
    let configured = std::env::var_os("XAUTHORITY");
    let home = std::env::var_os("HOME").map(|home| PathBuf::from(home).join(".Xauthority"));
    let Some(path) = configured.as_deref().map(Path::new).or(home.as_deref()) else {
        return Ok(Authority::default());
    };
    let flags = OFlags::RDONLY | OFlags::CLOEXEC | OFlags::NONBLOCK | OFlags::NOCTTY;
    let file = match open(path, flags, Mode::empty()) {
        Ok(fd) => File::from(fd),
        Err(Errno::NOENT) if configured.is_none() => return Ok(Authority::default()),
        Err(_) => return Err(OpenError::AuthorizationFailed),
    };
    if !file.metadata().is_ok_and(|metadata| metadata.is_file()) {
        return Err(OpenError::AuthorizationFailed);
    }
    find_cookie(
        BufReader::new(file),
        family,
        host,
        &display.to_string(),
        probe,
    )
    .map_err(|error| match error.kind() {
        io::ErrorKind::TimedOut | io::ErrorKind::ConnectionAborted => OpenError::SessionUnavailable,
        _ => OpenError::AuthorizationFailed,
    })?
    .or_else(|| configured.is_none().then(Authority::default))
    .ok_or(OpenError::AuthorizationFailed)
}

fn find_cookie(
    mut reader: impl BufRead,
    family: Family,
    host: &[u8],
    display: &str,
    probe: &ProbeDeadline,
) -> io::Result<Option<Authority>> {
    loop {
        if probe.is_cancelled() {
            return Err(io::ErrorKind::ConnectionAborted.into());
        }
        if probe.is_expired() {
            return Err(io::ErrorKind::TimedOut.into());
        }
        if reader.fill_buf()?.is_empty() {
            return Ok(None);
        }
        let entry_family = Family::from(read_u16(&mut reader)?);
        let address = read_field(&mut reader)?;
        let entry_display = read_field(&mut reader)?;
        let name = read_field(&mut reader)?;
        let data = read_field(&mut reader)?;
        if (entry_family == Family::WILD || (entry_family == family && address == host))
            && (entry_display.is_empty() || entry_display == display.as_bytes())
            && name == b"MIT-MAGIC-COOKIE-1"
        {
            return Ok(Some((name, data)));
        }
    }
}

fn read_u16(reader: &mut impl Read) -> io::Result<u16> {
    let mut bytes = [0; 2];
    reader.read_exact(&mut bytes)?;
    Ok(u16::from_be_bytes(bytes))
}

fn read_field(reader: &mut impl Read) -> io::Result<Vec<u8>> {
    let mut field = vec![0; usize::from(read_u16(reader)?)];
    reader.read_exact(&mut field)?;
    Ok(field)
}
