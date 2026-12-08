use std::cell::Cell;
use std::collections::BTreeSet;
use std::io::{self, IoSlice};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use deskweave_platform_api::{
    EmergencyHotkey, EmergencyHotkeyEvent, EmergencyHotkeyListener, PlatformOs,
};
use rustix::event::{PollFd, PollFlags, Timespec, poll};
use rustix::net::{AddressFamily, SocketAddrUnix, SocketFlags, SocketType, connect, socket_with};
use x11rb::connection::Connection;
use x11rb::errors::{ConnectError, ConnectionError, ReplyError};
use x11rb::protocol::xkb::{self, ConnectionExt as _};
use x11rb::protocol::xproto::{ConnectionExt as _, GrabMode, Mapping};
use x11rb::protocol::{ErrorKind, Event};
use x11rb::rust_connection::{DefaultStream, PollMode, RustConnection, Stream};
use x11rb::utils::RawFdContainer;
use x11rb_protocol::xauth;

use super::{
    Availability, PlatformError, ProbeDeadline, SessionProbe, Shared, X11Emergency,
    X11HotkeyDisplay,
};
use crate::x11_socket_path_identity;

const POLL_INTERVAL: Duration = Duration::from_millis(15);
const SESSION_INTERVAL: Duration = Duration::from_millis(200);
const PROBE_BUDGET: Duration = Duration::from_millis(120);
const SETUP_BUDGET: Duration = Duration::from_millis(400);
const READY_TTL: Duration = Duration::from_millis(650);

const PAUSE: u32 = 0xff13;
const CONTROL: [u32; 2] = [0xffe3, 0xffe4];
const ALT: [u32; 2] = [0xffe9, 0xffea];
const LOCK_KEYS: [u32; 4] = [0xff14, 0xff7f, 0xffe5, 0xffe6];

pub(super) fn start(
    emergency: &X11Emergency,
    hotkey: &EmergencyHotkey,
    on_event: Box<dyn Fn(EmergencyHotkeyEvent) + Send>,
) -> Result<Box<dyn EmergencyHotkeyListener>, PlatformError> {
    if *hotkey != EmergencyHotkey::default_for(PlatformOs::Linux) {
        return Err(PlatformError::invalid_argument(
            "当前 X11 急停入口使用 Ctrl+Alt+Pause。",
        ));
    }
    let worker = Worker {
        shared: Arc::clone(&emergency.shared),
        probe: Arc::clone(&emergency.probe),
        stop: Arc::new(AtomicBool::new(false)),
        on_event,
    };
    {
        let mut status = worker.shared.current();
        if status.listening {
            return Err(PlatformError::new(
                "RESOURCE_DENIED",
                "X11 原生急停快捷键已在监听。",
            ));
        }
        status.selected = true;
        status.listening = true;
        worker
            .shared
            .update(&mut status, Availability::SessionUnavailable, None);
    }
    let stop = Arc::clone(&worker.stop);
    let thread = thread::Builder::new()
        .name("deskweave-x11-emergency".to_owned())
        .spawn(move || worker.run())
        .map_err(|_| {
            let mut status = emergency.shared.current();
            status.listening = false;
            emergency
                .shared
                .update(&mut status, Availability::ShortcutUnavailable, None);
            PlatformError::new("RESOURCE_DENIED", "无法启动 X11 原生急停监听线程。")
        })?;
    Ok(Box::new(Listener {
        stop,
        thread: Some(thread),
    }))
}

struct Listener {
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl EmergencyHotkeyListener for Listener {}

impl Drop for Listener {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        if let Some(thread) = self.thread.take() {
            thread.thread().unpark();
            let _ = thread.join();
        }
    }
}

struct Worker {
    shared: Arc<Shared>,
    probe: Arc<SessionProbe>,
    stop: Arc<AtomicBool>,
    on_event: Box<dyn Fn(EmergencyHotkeyEvent) + Send>,
}

impl Worker {
    fn run(self) {
        let mut registration = None;
        let mut next_probe = Instant::now();
        while !self.stopping() {
            if Instant::now() >= next_probe {
                self.refresh(&mut registration);
                next_probe = Instant::now() + SESSION_INTERVAL;
            }
            if let Some(active) = registration.as_mut()
                && let Err(reason) = self.dispatch(active)
            {
                registration = None;
                self.unavailable(reason);
                next_probe = Instant::now();
            }
            self.notify_lost();
            thread::park_timeout(POLL_INTERVAL);
        }
        drop(registration);
        let mut status = self.shared.current();
        self.shared
            .update(&mut status, Availability::SessionUnavailable, None);
        status.listening = false;
    }

    fn stopping(&self) -> bool {
        self.stop.load(Ordering::Acquire)
    }

    fn observe_display(&self) -> Option<X11HotkeyDisplay> {
        let deadline = ProbeDeadline::new(Some(Instant::now() + PROBE_BUDGET), None);
        let display = (self.probe)(&deadline)?;
        deadline.check().ok()?;
        Some(display)
    }

    fn refresh(&self, registration: &mut Option<Registration>) {
        let display = self.observe_display();
        if let Some(current) = registration.as_ref()
            && Some(current.display) == display
            && current.ping().is_ok()
        {
            let mut status = self.shared.current();
            if status.availability == Availability::Ready(current.display) {
                status.ready_until = Some(Instant::now() + READY_TTL);
                return;
            }
        }
        if registration.take().is_some() {
            self.unavailable(Availability::SessionUnavailable);
        }
        let Some(display) = display.filter(|_| !self.stopping()) else {
            self.unavailable(Availability::SessionUnavailable);
            return;
        };
        match Registration::open(display) {
            Ok(active) if self.observe_display() == Some(display) && !self.stopping() => {
                let mut status = self.shared.current();
                self.shared.update(
                    &mut status,
                    Availability::Ready(display),
                    Some(Instant::now() + READY_TTL),
                );
                *registration = Some(active);
            }
            Ok(_) => self.unavailable(Availability::SessionUnavailable),
            Err(reason) => self.unavailable(reason),
        }
    }

    fn dispatch(&self, registration: &mut Registration) -> Result<(), Availability> {
        if self.shared.current().availability != Availability::Ready(registration.display) {
            return Err(Availability::SessionUnavailable);
        }
        registration.connection.stream().set_budget(PROBE_BUDGET);
        for _ in 0..32 {
            let Some(event) = registration
                .connection
                .poll_for_event()
                .map_err(session_error)?
            else {
                break;
            };
            match event {
                Event::MappingNotify(event) if event.request != Mapping::POINTER => {
                    registration.check_bindings()?;
                }
                Event::XkbMapNotify(_) | Event::XkbNewKeyboardNotify(_) => {
                    registration.check_bindings()?;
                }
                Event::KeyPress(event)
                    if event.response_type & 0x80 == 0
                        && registration.bindings.keys.contains(&event.detail)
                        && registration
                            .bindings
                            .modifiers
                            .contains(&(u16::from(event.state) & 0xff))
                        && registration.held.insert(event.detail) =>
                {
                    if self.shared.current().availability
                        == Availability::Ready(registration.display)
                        && !self.stopping()
                    {
                        (self.on_event)(EmergencyHotkeyEvent::Pressed);
                    }
                }
                Event::KeyRelease(event) if event.response_type & 0x80 == 0 => {
                    registration.held.remove(&event.detail);
                }
                _ => {}
            }
        }
        Ok(())
    }

    fn unavailable(&self, reason: Availability) {
        {
            let mut status = self.shared.current();
            self.shared.update(&mut status, reason, None);
        }
        self.notify_lost();
    }

    fn notify_lost(&self) {
        let lost = std::mem::take(&mut self.shared.current().readiness_lost);
        if lost && !self.stopping() {
            (self.on_event)(EmergencyHotkeyEvent::ReadinessLost);
        }
    }
}

fn session_error(_: ConnectionError) -> Availability {
    Availability::SessionUnavailable
}

fn request_error(error: ReplyError) -> Availability {
    match error {
        ReplyError::ConnectionError(_) => Availability::SessionUnavailable,
        ReplyError::X11Error(_) => Availability::ShortcutUnavailable,
    }
}

type X11Connection = RustConnection<BoundedStream>;

struct Registration {
    display: X11HotkeyDisplay,
    connection: X11Connection,
    bindings: Bindings,
    held: BTreeSet<u8>,
}

impl Registration {
    fn open(display: X11HotkeyDisplay) -> Result<Self, Availability> {
        let connection = open_connection(display)?;
        enable_keyboard_events(&connection)?;
        let bindings = Bindings::read(&connection)?;
        for root in &connection.setup().roots {
            for &key in &bindings.keys {
                for &modifiers in &bindings.modifiers {
                    connection
                        .grab_key(
                            false,
                            root.root,
                            modifiers.into(),
                            key,
                            GrabMode::ASYNC,
                            GrabMode::ASYNC,
                        )
                        .map_err(session_error)?
                        .check()
                        .map_err(|error| match error {
                            ReplyError::X11Error(ref event)
                                if event.error_kind == ErrorKind::Access =>
                            {
                                Availability::Conflict
                            }
                            error => request_error(error),
                        })?;
                }
            }
        }
        // Closing this dedicated connection releases even a partially registered shortcut.
        if connection.setup().roots.is_empty() || Bindings::read(&connection)? != bindings {
            return Err(Availability::ShortcutUnavailable);
        }
        Ok(Self {
            display,
            connection,
            bindings,
            held: BTreeSet::new(),
        })
    }

    fn ping(&self) -> Result<(), Availability> {
        self.connection.stream().set_budget(PROBE_BUDGET);
        self.connection
            .get_input_focus()
            .map_err(session_error)?
            .reply()
            .map_err(request_error)?;
        Ok(())
    }

    fn check_bindings(&self) -> Result<(), Availability> {
        if Bindings::read(&self.connection)? != self.bindings {
            return Err(Availability::ShortcutUnavailable);
        }
        Ok(())
    }
}

fn enable_keyboard_events(connection: &X11Connection) -> Result<(), Availability> {
    let extension = match connection.xkb_use_extension(1, 0) {
        Ok(cookie) => cookie.reply().map_err(request_error)?,
        Err(ConnectionError::UnsupportedExtension) => return Ok(()),
        Err(error) => return Err(session_error(error)),
    };
    if extension.supported {
        let events = xkb::EventType::NEW_KEYBOARD_NOTIFY | xkb::EventType::MAP_NOTIFY;
        let map = xkb::MapPart::KEY_TYPES
            | xkb::MapPart::KEY_SYMS
            | xkb::MapPart::MODIFIER_MAP
            | xkb::MapPart::VIRTUAL_MOD_MAP;
        connection
            .xkb_select_events(
                xkb::ID::USE_CORE_KBD.into(),
                xkb::EventType::default(),
                events,
                map,
                map,
                &xkb::SelectEventsAux::default(),
            )
            .map_err(session_error)?
            .check()
            .map_err(request_error)?;
        let repeat = xkb::PerClientFlag::DETECTABLE_AUTO_REPEAT;
        connection
            .xkb_per_client_flags(
                xkb::ID::USE_CORE_KBD.into(),
                repeat,
                repeat,
                Default::default(),
                Default::default(),
                Default::default(),
            )
            .map_err(session_error)?
            .reply()
            .map_err(request_error)?;
    }
    Ok(())
}

#[derive(Debug, PartialEq, Eq)]
struct Bindings {
    keys: BTreeSet<u8>,
    modifiers: BTreeSet<u16>,
}

impl Bindings {
    fn read(connection: &X11Connection) -> Result<Self, Availability> {
        let setup = connection.setup();
        let first = setup.min_keycode;
        let count = u8::try_from(u16::from(setup.max_keycode).saturating_sub(first.into()) + 1)
            .map_err(|_| Availability::ShortcutUnavailable)?;
        let keyboard = connection
            .get_keyboard_mapping(first, count)
            .map_err(session_error)?;
        let modifiers = connection.get_modifier_mapping().map_err(session_error)?;
        let keyboard = keyboard.reply().map_err(request_error)?;
        let modifiers = modifiers.reply().map_err(request_error)?;
        let width = usize::from(keyboard.keysyms_per_keycode);
        if width == 0
            || keyboard.keysyms.len() != width * usize::from(count)
            || modifiers.keycodes.is_empty()
            || !modifiers.keycodes.len().is_multiple_of(8)
        {
            return Err(Availability::ShortcutUnavailable);
        }

        let rows = keyboard.keysyms.chunks_exact(width);
        let keys = (first..=setup.max_keycode)
            .zip(rows.clone())
            .filter_map(|(key, row)| row.contains(&PAUSE).then_some(key))
            .collect::<BTreeSet<_>>();
        let mut control = Vec::new();
        let mut alt = Vec::new();
        let mut locks = Vec::new();
        for (bit, group) in modifiers
            .keycodes
            .chunks_exact(modifiers.keycodes.len() / 8)
            .enumerate()
        {
            let symbols = group
                .iter()
                .filter_map(|key| {
                    if *key == 0 {
                        return None;
                    }
                    let index = usize::from(key.checked_sub(first)?) * width;
                    keyboard.keysyms.get(index..index + width)
                })
                .flatten()
                .copied()
                .filter(|symbol| *symbol != 0)
                .collect::<Vec<_>>();
            let mask = 1u16 << bit;
            if symbols.iter().any(|symbol| CONTROL.contains(symbol)) {
                control.push(mask);
            }
            if symbols.iter().any(|symbol| ALT.contains(symbol)) {
                alt.push(mask);
            }
            if !symbols.is_empty() && symbols.iter().all(|symbol| LOCK_KEYS.contains(symbol)) {
                locks.push(mask);
            }
        }
        // A shared modifier bit cannot distinguish pressing Control from pressing Alt.
        control.retain(|mask| !alt.contains(mask));
        let mut chords = BTreeSet::new();
        for control in control {
            for &alt in &alt {
                chords.insert(control | alt);
            }
        }
        for lock in locks {
            let with_lock = chords.iter().map(|chord| chord | lock).collect::<Vec<_>>();
            chords.extend(with_lock);
        }
        if keys.is_empty() || chords.is_empty() {
            return Err(Availability::ShortcutUnavailable);
        }
        Ok(Self {
            keys,
            modifiers: chords,
        })
    }
}

fn open_connection(display: X11HotkeyDisplay) -> Result<X11Connection, Availability> {
    let path = PathBuf::from(format!("/tmp/.X11-unix/X{}", display.number));
    let verify_endpoint = || {
        if x11_socket_path_identity(&path) == Some(display.endpoint) {
            Ok(())
        } else {
            Err(Availability::SessionUnavailable)
        }
    };
    verify_endpoint()?;
    let address = SocketAddrUnix::new(&path).map_err(|_| Availability::SessionUnavailable)?;
    let socket = socket_with(
        AddressFamily::UNIX,
        SocketType::STREAM,
        SocketFlags::CLOEXEC | SocketFlags::NONBLOCK,
        None,
    )
    .map_err(|_| Availability::SessionUnavailable)?;
    connect(&socket, &address).map_err(|_| Availability::SessionUnavailable)?;
    verify_endpoint()?;
    let (stream, (family, host)) = DefaultStream::from_unix_stream(UnixStream::from(socket))
        .map_err(|_| Availability::SessionUnavailable)?;
    let (auth_name, auth_data) = load_authority(family, &host, display.number)?;
    verify_endpoint()?;
    let stream = BoundedStream {
        stream,
        deadline: Cell::new(Instant::now() + SETUP_BUDGET),
    };
    let connection = RustConnection::connect_to_stream_with_auth_info(
        stream, 0, auth_name, auth_data,
    )
    .map_err(|error| match error {
        ConnectError::SetupFailed(_) | ConnectError::SetupAuthenticate(_) => {
            Availability::AuthorizationFailed
        }
        _ => Availability::SessionUnavailable,
    })?;
    verify_endpoint()?;
    Ok(connection)
}

fn load_authority(
    family: xauth::Family,
    host: &[u8],
    number: u16,
) -> Result<(Vec<u8>, Vec<u8>), Availability> {
    let configured = std::env::var_os("XAUTHORITY");
    let from_home = std::env::var_os("HOME").map(|home| PathBuf::from(home).join(".Xauthority"));
    let Some(path) = configured
        .as_deref()
        .map(Path::new)
        .or(from_home.as_deref())
    else {
        return Ok((Vec::new(), Vec::new()));
    };
    match path.metadata() {
        Ok(metadata) if metadata.is_file() => xauth::get_auth(family, host, number)
            .map_err(|_| Availability::AuthorizationFailed)?
            .or_else(|| configured.is_none().then(|| (Vec::new(), Vec::new())))
            .ok_or(Availability::AuthorizationFailed),
        Err(error) if error.kind() == io::ErrorKind::NotFound && configured.is_none() => {
            Ok((Vec::new(), Vec::new()))
        }
        _ => Err(Availability::AuthorizationFailed),
    }
}

struct BoundedStream {
    stream: DefaultStream,
    deadline: Cell<Instant>,
}

impl BoundedStream {
    fn set_budget(&self, budget: Duration) {
        self.deadline.set(Instant::now() + budget);
    }

    fn remaining(&self) -> io::Result<Duration> {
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
            let timeout = Timespec {
                tv_sec: 0,
                tv_nsec: remaining.subsec_nanos().into(),
            };
            match poll(&mut fds, Some(&timeout)) {
                Ok(0) => return Err(io::ErrorKind::TimedOut.into()),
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
