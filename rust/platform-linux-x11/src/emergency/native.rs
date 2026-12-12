use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, mpsc};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use deskweave_platform_api::{
    EmergencyHotkey, EmergencyHotkeyEvent, EmergencyHotkeyListener, PlatformOs, ProbeCancel,
};
use x11rb::connection::{Connection, SequenceNumber};
use x11rb::errors::{ConnectionError, ReplyError};
use x11rb::protocol::xinput::{self, ConnectionExt as _};
use x11rb::protocol::xkb::{self, ConnectionExt as _};
use x11rb::protocol::xproto::{ConnectionExt as _, GrabMode, Mapping};
use x11rb::protocol::{ErrorKind, Event};

use super::{
    Availability, PlatformError, ProbeDeadline, SessionProbe, Shared, X11Emergency,
    X11HotkeyDisplay,
};

use crate::connection::{self, OpenError, X11Connection};

const POLL_INTERVAL: Duration = Duration::from_millis(15);
const SESSION_INTERVAL: Duration = Duration::from_millis(200);
pub(super) const PROBE_BUDGET: Duration = Duration::from_millis(120);
const EXIT_BUDGET: Duration = Duration::from_secs(1);
const READY_TTL: Duration = Duration::from_millis(650);

const PAUSE: u32 = 0xff13;
const CONTROL: [u32; 2] = [0xffe3, 0xffe4];
const ALT: [u32; 2] = [0xffe9, 0xffea];
const LOCK_KEYS: [u32; 4] = [0xff14, 0xff7f, 0xffe5, 0xffe6];

#[derive(Clone, Copy, PartialEq, Eq)]
struct ObservedDisplay {
    display: X11HotkeyDisplay,
    generation: u64,
}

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
        stop: ProbeCancel::new(),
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
    let stop = worker.stop.clone();
    let shared = Arc::clone(&worker.shared);
    let (finished, completion) = mpsc::channel();
    let thread = thread::Builder::new()
        .name("deskweave-x11-emergency".to_owned())
        .spawn(move || {
            worker.run();
            let _ = finished.send(());
        })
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
        shared,
        thread: Some(thread),
        completion,
    }))
}

struct Listener {
    stop: ProbeCancel,
    shared: Arc<Shared>,
    thread: Option<JoinHandle<()>>,
    completion: mpsc::Receiver<()>,
}

impl EmergencyHotkeyListener for Listener {}

impl Drop for Listener {
    fn drop(&mut self) {
        self.stop.cancel();
        {
            let mut status = self.shared.current();
            self.shared
                .update(&mut status, Availability::SessionUnavailable, None);
        }
        if let Some(thread) = self.thread.take() {
            thread.thread().unpark();
            // File-backed session data can outlive the I/O deadline on a stalled mount.
            if self.completion.recv_timeout(EXIT_BUDGET).is_ok() {
                let _ = thread.join();
            }
        }
    }
}

struct Worker {
    shared: Arc<Shared>,
    probe: Arc<SessionProbe>,
    stop: ProbeCancel,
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
        self.stop.is_cancelled()
    }

    fn observe_display(&self) -> Option<ObservedDisplay> {
        let sequence = self.shared.begin_session_probe();
        let deadline = ProbeDeadline::new(Some(Instant::now() + PROBE_BUDGET), None);
        let display = (self.probe)(&deadline).filter(|_| deadline.check().is_ok());
        let status = self.shared.observe_session(sequence, display);
        Some(ObservedDisplay {
            display: status.display?,
            generation: status.display_generation,
        })
    }

    fn refresh(&self, registration: &mut Option<Registration>) {
        let display = self.observe_display();
        if let Some(current) = registration.as_ref()
            && Some(current.observation) == display
            && current.ping().is_ok()
        {
            let mut status = self.shared.current();
            if status.availability == Availability::Ready(current.observation.display) {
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
        let outcome = Registration::open(display, &self.stop);
        if outcome.is_ok() && self.observe_display() != Some(display) {
            return;
        }
        let mut status = self.shared.current();
        if status.display_generation != display.generation || self.stopping() {
            return;
        }
        match outcome {
            Ok(active) => {
                self.shared.update(
                    &mut status,
                    Availability::Ready(display.display),
                    Some(Instant::now() + READY_TTL),
                );
                *registration = Some(active);
            }
            Err(reason) => self.shared.update(&mut status, reason, None),
        }
    }

    fn dispatch(&self, registration: &mut Registration) -> Result<(), Availability> {
        let ready = Availability::Ready(registration.observation.display);
        if self.shared.current().availability != ready {
            return Err(Availability::SessionUnavailable);
        }
        registration.connection.stream().set_budget(PROBE_BUDGET);
        for _ in 0..32 {
            let Some((event, sequence)) = registration
                .connection
                .poll_for_event_with_sequence()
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
                Event::XinputHierarchy(event) if event.response_type & 0x80 == 0 => {
                    registration.refresh_keyboards()?;
                    registration.check_bindings()?;
                }
                Event::XkbStateNotify(event) if event.response_type & 0x80 == 0 => {
                    // The queued notifications preserve state changes made while sampling.
                    if let Some(state) =
                        registration.keyboard_state.get_mut(&event.device_id.into())
                        && sequence >= state.subscribed_at
                    {
                        state.modifiers = event.grab_mods.into();
                    }
                }
                Event::XinputRawKeyPress(event) if event.response_type & 0x80 == 0 => {
                    if let Some(key) = registration.raw_key(&event, sequence) {
                        self.on_press(registration, ready, key, event.time);
                    }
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
                    self.on_press(registration, ready, event.detail, event.time);
                }
                Event::KeyRelease(event) if event.response_type & 0x80 == 0 => {
                    registration.held.remove(&event.detail);
                }
                _ => {}
            }
        }
        Ok(())
    }

    fn on_press(&self, registration: &mut Registration, ready: Availability, key: u8, time: u32) {
        // A key may arrive through both the passive grab and XI2 on the same connection.
        if registration.last_press != Some((key, time))
            && self.shared.current().availability == ready
            && !self.stopping()
        {
            registration.last_press = Some((key, time));
            (self.on_event)(EmergencyHotkeyEvent::Pressed);
        }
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

struct Registration {
    observation: ObservedDisplay,
    connection: X11Connection,
    bindings: Bindings,
    held: BTreeSet<u8>,
    keyboard_state: BTreeMap<xinput::DeviceId, KeyboardState>,
    last_press: Option<(u8, u32)>,
}

struct KeyboardState {
    modifiers: u16,
    subscribed_at: SequenceNumber,
    sampled_at: SequenceNumber,
}

impl Registration {
    fn open(observation: ObservedDisplay, stop: &ProbeCancel) -> Result<Self, Availability> {
        let probe = ProbeDeadline::new(None, Some(stop.clone()));
        let connection =
            connection::open(observation.display, &probe).map_err(|err| match err {
                OpenError::SessionUnavailable => Availability::SessionUnavailable,
                OpenError::AuthorizationFailed => Availability::AuthorizationFailed,
            })?;
        enable_keyboard_events(&connection)?;
        select_raw_hotkey_events(&connection)?;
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
        let mut registration = Self {
            observation,
            connection,
            bindings,
            held: BTreeSet::new(),
            keyboard_state: BTreeMap::new(),
            last_press: None,
        };
        registration.refresh_keyboards()?;
        Ok(registration)
    }

    fn raw_key(&self, event: &xinput::RawKeyPressEvent, sequence: SequenceNumber) -> Option<u8> {
        let key = u8::try_from(event.detail).ok()?;
        let state = self.keyboard_state.get(&event.deviceid)?;
        (sequence >= state.sampled_at
            && self.bindings.keys.contains(&key)
            && self.bindings.modifiers.contains(&state.modifiers)
            && u32::from(event.flags & xinput::KeyEventFlags::KEY_REPEAT) == 0)
            .then_some(key)
    }

    fn refresh_keyboards(&mut self) -> Result<(), Availability> {
        let reply = self
            .connection
            .xinput_xi_query_device(xinput::Device::ALL_MASTER)
            .map_err(session_error)?
            .reply()
            .map_err(request_error)?;
        let keyboards = reply
            .infos
            .iter()
            .filter(|info| info.enabled && info.type_ == xinput::DeviceType::MASTER_KEYBOARD)
            .map(|info| info.deviceid)
            .collect::<BTreeSet<_>>();
        if keyboards.is_empty() {
            return Err(Availability::ShortcutUnavailable);
        }
        self.keyboard_state
            .retain(|device, _| keyboards.contains(device));
        for device in keyboards {
            if let std::collections::btree_map::Entry::Vacant(entry) =
                self.keyboard_state.entry(device)
            {
                let subscription = self
                    .connection
                    .xkb_select_events(
                        device,
                        xkb::EventType::default(),
                        xkb::EventType::STATE_NOTIFY,
                        xkb::MapPart::default(),
                        xkb::MapPart::default(),
                        &xkb::SelectEventsAux::default(),
                    )
                    .map_err(session_error)?;
                let subscribed_at = subscription.sequence_number();
                subscription.check().map_err(request_error)?;
                let controls = self
                    .connection
                    .xkb_get_controls(device)
                    .map_err(session_error)?
                    .reply()
                    .map_err(request_error)?;
                let sample = self
                    .connection
                    .xkb_get_state(device)
                    .map_err(session_error)?;
                let sampled_at = sample.sequence_number();
                let state = sample.reply().map_err(request_error)?;
                // Derive the initial grab mask from the modifier components and active controls.
                let depressed_or_latched = u16::from(state.base_mods | state.latched_mods);
                let effective = depressed_or_latched | u16::from(state.locked_mods);
                let internal = u16::from(controls.internal_mods_mask);
                let ignore_lock = u16::from(controls.ignore_lock_mods_mask);
                let modifiers =
                    (effective & !internal & !ignore_lock) | (depressed_or_latched & ignore_lock);
                entry.insert(KeyboardState {
                    modifiers,
                    subscribed_at,
                    sampled_at,
                });
            }
        }
        Ok(())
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

fn select_raw_hotkey_events(connection: &X11Connection) -> Result<(), Availability> {
    let version = connection
        .xinput_xi_query_version(2, 1)
        .map_err(|error| match error {
            ConnectionError::UnsupportedExtension => Availability::ShortcutUnavailable,
            error => session_error(error),
        })?
        .reply()
        .map_err(request_error)?;
    if (version.major_version, version.minor_version) < (2, 1) {
        return Err(Availability::ShortcutUnavailable);
    }
    let root = connection
        .setup()
        .roots
        .first()
        .ok_or(Availability::ShortcutUnavailable)?
        .root;
    // XI2 delivers raw keys to the root even while another client has an active keyboard grab.
    // Modifier state comes from XKB; raw key events other than Pause are discarded.
    connection
        .xinput_xi_select_events(
            root,
            &[
                xinput::EventMask {
                    deviceid: xinput::Device::ALL_MASTER.into(),
                    mask: vec![xinput::XIEventMask::RAW_KEY_PRESS],
                },
                xinput::EventMask {
                    deviceid: xinput::Device::ALL.into(),
                    mask: vec![xinput::XIEventMask::HIERARCHY],
                },
            ],
        )
        .map_err(session_error)?
        .check()
        .map_err(request_error)
}

fn enable_keyboard_events(connection: &X11Connection) -> Result<(), Availability> {
    let extension = match connection.xkb_use_extension(1, 0) {
        Ok(cookie) => cookie.reply().map_err(request_error)?,
        Err(ConnectionError::UnsupportedExtension) => {
            return Err(Availability::ShortcutUnavailable);
        }
        Err(error) => return Err(session_error(error)),
    };
    if !extension.supported {
        return Err(Availability::ShortcutUnavailable);
    }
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
