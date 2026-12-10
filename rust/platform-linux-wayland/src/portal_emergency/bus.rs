use std::collections::HashMap;
use std::future::Future;
use std::net::Shutdown;
use std::os::unix::net::UnixStream;
use std::time::Duration;

use async_io::{Async, Timer};
use futures_lite::{StreamExt, future};
use rustix::net::sockopt::socket_peercred;
use rustix::process::geteuid;
use zbus::message::Type;
use zbus::zvariant::{OwnedObjectPath, OwnedValue, Value};
use zbus::{Connection, MatchRule, Message, MessageStream};

use super::{Availability, Target, Worker, login::Login};

const DBUS: &str = "org.freedesktop.DBus";
const DBUS_PATH: &str = "/org/freedesktop/DBus";
const PORTAL: &str = "org.freedesktop.portal.Desktop";
const DESKTOP: &str = "/org/freedesktop/portal/desktop";
const GLOBAL: &str = "org.freedesktop.portal.GlobalShortcuts";
const REQUEST: &str = "org.freedesktop.portal.Request";
const SESSION: &str = "org.freedesktop.portal.Session";
const REGISTRY: &str = "org.freedesktop.host.portal.Registry";
const APP_ID: &str = "io.github.ranzevor.DeskWeaveStudio";
const SHORTCUT: &str = "emergency-stop";
const RPC_BUDGET: Duration = Duration::from_secs(5);
const HEARTBEAT: Duration = Duration::from_millis(500);

type Properties = HashMap<String, OwnedValue>;
type Shortcuts = Vec<(String, Properties)>;

pub(super) async fn timeout<T>(
    budget: Duration,
    task: impl Future<Output = Result<T, Availability>>,
) -> Result<T, Availability> {
    future::or(task, async {
        Timer::after(budget).await;
        Err(Availability::SessionUnavailable)
    })
    .await
}

fn error_reason(error: zbus::Error) -> Availability {
    match error {
        zbus::Error::MethodError(name, _, _) => match name.as_str() {
            "org.freedesktop.DBus.Error.UnknownMethod"
            | "org.freedesktop.DBus.Error.UnknownInterface"
            | "org.freedesktop.DBus.Error.ServiceUnknown"
            | "org.freedesktop.DBus.Error.NameHasNoOwner"
            | "org.freedesktop.portal.Error.NotImplemented" => Availability::Unsupported,
            "org.freedesktop.DBus.Error.AccessDenied"
            | "org.freedesktop.portal.Error.NotAllowed" => Availability::Denied,
            "org.freedesktop.portal.Error.Cancelled" => Availability::Cancelled,
            "org.freedesktop.DBus.Error.NoReply" | "org.freedesktop.DBus.Error.Disconnected" => {
                Availability::SessionUnavailable
            }
            _ => Availability::Failed,
        },
        zbus::Error::InputOutput(_) | zbus::Error::Handshake(_) | zbus::Error::Connection(..) => {
            Availability::SessionUnavailable
        }
        _ => Availability::Failed,
    }
}

pub(super) async fn reply(
    sender: &str,
    call: impl Future<Output = zbus::Result<Message>>,
) -> Result<Message, Availability> {
    timeout(RPC_BUDGET, async {
        let message = call.await.map_err(|error| {
            if let zbus::Error::MethodError(_, _, response) = &error {
                let header = response.header();
                if !header
                    .sender()
                    .is_some_and(|name| name.as_str() == sender || name.as_str() == DBUS)
                {
                    return Availability::Failed;
                }
            }
            error_reason(error)
        })?;
        if message.header().sender().map(|name| name.as_str()) != Some(sender) {
            return Err(Availability::Failed);
        }
        Ok(message)
    })
    .await
}

pub(super) async fn name_owner(
    connection: &Connection,
    name: &str,
) -> Result<String, Availability> {
    reply(
        DBUS,
        connection.call_method(Some(DBUS), DBUS_PATH, Some(DBUS), "GetNameOwner", &name),
    )
    .await?
    .body()
    .deserialize::<zbus::names::OwnedUniqueName>()
    .map(|name| name.to_string())
    .map_err(|_| Availability::Failed)
}

async fn owner_pid(connection: &Connection, name: &str) -> Result<u32, Availability> {
    reply(
        DBUS,
        connection.call_method(
            Some(DBUS),
            DBUS_PATH,
            Some(DBUS),
            "GetConnectionUnixProcessID",
            &name,
        ),
    )
    .await?
    .body()
    .deserialize()
    .map_err(|_| Availability::SessionUnavailable)
}

pub(super) async fn owner_watch(
    connection: &Connection,
    name: &str,
) -> Result<MessageStream, Availability> {
    let rule = MatchRule::builder()
        .msg_type(Type::Signal)
        .sender(DBUS)
        .and_then(|r| r.path(DBUS_PATH))
        .and_then(|r| r.interface(DBUS))
        .and_then(|r| r.member("NameOwnerChanged"))
        .and_then(|r| r.add_arg(name))
        .map_err(error_reason)?
        .build();
    MessageStream::for_match_rule(rule, connection, Some(16))
        .await
        .map_err(error_reason)
}

async fn portal_owner(connection: &Connection) -> Result<String, Availability> {
    match name_owner(connection, PORTAL).await {
        Err(Availability::Unsupported) => {
            reply(
                DBUS,
                connection.call_method(
                    Some(DBUS),
                    DBUS_PATH,
                    Some(DBUS),
                    "StartServiceByName",
                    &(PORTAL, 0_u32),
                ),
            )
            .await?;
            name_owner(connection, PORTAL).await
        }
        result => result,
    }
}

// A dedicated peer disappearing also closes its Portal sessions and unfinished requests.
struct Peer(UnixStream);
impl Drop for Peer {
    fn drop(&mut self) {
        let _ = self.0.shutdown(Shutdown::Both);
    }
}

#[derive(PartialEq, Eq)]
struct Authority {
    target: Target,
    guid: String,
    owner: String,
}

pub(super) struct Attempt {
    authority: Authority,
    requested: bool,
    refused: bool,
}

fn matches_guid(expected: Option<&str>, actual: &str) -> bool {
    let Some(expected) = expected else {
        return true;
    };
    // GUID bytes in an explicit D-Bus address may be percent-escaped.
    let mut bytes = expected.as_bytes().iter().copied();
    for hex in actual.bytes() {
        let Some(mut byte) = bytes.next() else {
            return false;
        };
        if byte == b'%' {
            let Some(a) = bytes.next().and_then(|b| char::from(b).to_digit(16)) else {
                return false;
            };
            let Some(b) = bytes.next().and_then(|b| char::from(b).to_digit(16)) else {
                return false;
            };
            byte = (a * 16 + b) as u8;
        }
        if !byte.eq_ignore_ascii_case(&hex) {
            return false;
        }
    }
    bytes.next().is_none()
}

struct Compositor {
    kde: bool,
    name: &'static str,
    owner: String,
    changes: MessageStream,
}

impl Compositor {
    async fn identify(
        connection: &Connection,
        display_pid: u32,
    ) -> Result<Option<Self>, Availability> {
        for (name, kde) in [
            ("org.kde.KWin", true),
            ("org.gnome.Mutter.DisplayConfig", false),
        ] {
            let changes = owner_watch(connection, name).await?;
            match name_owner(connection, name).await {
                Ok(owner) if owner_pid(connection, &owner).await? == display_pid => {
                    return Ok(Some(Self {
                        kde,
                        name,
                        owner,
                        changes,
                    }));
                }
                Ok(_) | Err(Availability::Unsupported) => {}
                Err(reason) => return Err(reason),
            }
        }
        // A socket-activating display manager may own the FD. In that case logind must
        // independently establish membership and the absence of another active graphical login.
        Ok(None)
    }

    async fn watch(mut self) -> Result<(), Availability> {
        owner_changed(&mut self.changes, self.name, Some(&self.owner)).await?;
        Err(Availability::SessionUnavailable)
    }
}

pub(super) async fn listen(
    worker: &Worker,
    generation: u64,
    target: Target,
    last: &mut Option<Attempt>,
) -> Result<(), Availability> {
    let (connection, _peer, display_pid) = timeout(RPC_BUDGET, async {
        let socket = Async::<UnixStream>::connect(&target.bus_path)
            .await
            .map_err(|_| Availability::SessionUnavailable)?;
        let display = Async::<UnixStream>::connect(&target.display_path)
            .await
            .map_err(|_| Availability::SessionUnavailable)?;
        let credentials = socket_peercred(&socket).map_err(|_| Availability::SessionUnavailable)?;
        let compositor = socket_peercred(&display).map_err(|_| Availability::SessionUnavailable)?;
        if credentials.uid != geteuid() || compositor.uid != geteuid() {
            return Err(Availability::Denied);
        }
        if worker.observe_target() != (Some(target.clone()), generation) {
            return Err(Availability::SessionUnavailable);
        }
        let stream = socket
            .into_inner()
            .map_err(|_| Availability::SessionUnavailable)?;
        let peer = Peer(
            stream
                .try_clone()
                .map_err(|_| Availability::SessionUnavailable)?,
        );
        let connection = zbus::connection::Builder::async_io_unix_stream(stream)
            .auth_mechanism(zbus::AuthMechanism::External)
            .method_timeout(RPC_BUDGET)
            .build()
            .await
            .map_err(error_reason)?;
        if !matches_guid(
            target.bus_guid.as_deref(),
            connection.server_guid().as_str(),
        ) {
            return Err(Availability::SessionUnavailable);
        }
        Ok((connection, peer, compositor.pid.as_raw_pid() as u32))
    })
    .await?;
    let mut changes = owner_watch(&connection, PORTAL).await?;
    let owner = match portal_owner(&connection).await {
        Ok(owner) => owner,
        Err(reason @ (Availability::Unsupported | Availability::Denied)) => {
            worker.publish(generation, reason)?;
            owner_changed(&mut changes, PORTAL, None).await?;
            return Err(Availability::SessionUnavailable);
        }
        Err(reason) => return Err(reason),
    };
    let authority = Authority {
        target: target.clone(),
        guid: connection.server_guid().to_string(),
        owner: owner.clone(),
    };
    if last.as_ref().is_none_or(|last| last.authority != authority) {
        *last = Some(Attempt {
            authority,
            requested: false,
            refused: false,
        });
    }
    let attempt = last.as_mut().unwrap();
    let run = async {
        if attempt.refused {
            return future::pending().await;
        }
        let compositor = Compositor::identify(&connection, display_pid).await?;
        let portal_pid = owner_pid(&connection, &owner).await?;
        let logind = timeout(
            Duration::from_secs(3),
            Login::open(
                worker,
                &target,
                display_pid,
                portal_pid,
                compositor.is_some(),
            ),
        )
        .await
        .map_err(|_| Availability::SessionUnavailable)?;
        let kde = logind.as_ref().is_some_and(|login| login.kde)
            || compositor.as_ref().is_some_and(|c| c.kde);
        let login_watch = async {
            match logind {
                Some(login) => login.watch().await,
                None => future::pending().await,
            }
        };
        let compositor_watch = async {
            match compositor {
                Some(c) => c.watch().await,
                None => future::pending().await,
            }
        };
        let preferred = if kde {
            "CTRL+SHIFT+F9"
        } else {
            "CTRL+ALT+Pause"
        };
        let registration =
            register_and_listen(worker, generation, &connection, &owner, preferred, attempt);
        let result = future::or(login_watch, future::or(compositor_watch, registration)).await;
        if !attempt.requested
            && matches!(result, Err(Availability::Denied | Availability::Cancelled))
        {
            attempt.refused = true;
        }
        result
    };
    let result = future::or(owner_changed(&mut changes, PORTAL, Some(&owner)), run).await;
    if result.is_ok() {
        *last = None;
    }
    result.and(Err(Availability::SessionUnavailable))
}

pub(super) async fn next(stream: &mut MessageStream) -> Result<Message, Availability> {
    stream
        .next()
        .await
        .ok_or(Availability::SessionUnavailable)?
        .map_err(error_reason)
}

pub(super) async fn owner_changed(
    stream: &mut MessageStream,
    watched: &str,
    expected: Option<&str>,
) -> Result<(), Availability> {
    loop {
        let message = next(stream).await?;
        if signal(&message, DBUS, DBUS_PATH, DBUS, "NameOwnerChanged")
            && let Ok((name, previous, new)) =
                message.body().deserialize::<(String, String, String)>()
            && name == watched
            && expected.map_or(!new.is_empty(), |owner| previous == owner)
        {
            return Ok(());
        }
        future::yield_now().await;
    }
}
pub(super) fn signal(
    message: &Message,
    owner: &str,
    path: &str,
    interface: &str,
    member: &str,
) -> bool {
    let header = message.header();
    header.message_type() == Type::Signal
        && header.sender().is_some_and(|name| name.as_str() == owner)
        && header.path().is_some_and(|name| name.as_str() == path)
        && header
            .interface()
            .is_some_and(|name| name.as_str() == interface)
        && header.member().is_some_and(|name| name.as_str() == member)
}

fn token() -> Result<String, Availability> {
    let mut bytes = [0_u8; 16];
    getrandom::fill(&mut bytes).map_err(|_| Availability::Failed)?;
    Ok(format!("deskweave_{:032x}", u128::from_be_bytes(bytes)))
}

#[derive(Default)]
struct Binding {
    published: bool,
    revision: u64,
    changed: Option<bool>,
    pressed_during_setup: bool,
}

// The signal stream is shared by requests and idle dispatch. Its order is preserved even when
// Response or a binding change arrives before the corresponding method returns a request handle.
struct Session<'a> {
    owner: &'a str,
    handle: OwnedObjectPath,
    sender_path: String,
    signals: MessageStream,
    worker: &'a Worker,
    generation: u64,
    binding: Binding,
}

impl Session<'_> {
    fn apply(&mut self, bound: bool) -> Result<(), Availability> {
        self.worker.publish(
            self.generation,
            if bound {
                Availability::Ready
            } else {
                Availability::Unbound
            },
        )?;
        self.binding.published = true;
        if std::mem::take(&mut self.binding.pressed_during_setup) && bound {
            self.worker.press(self.generation);
        }
        Ok(())
    }

    fn dispatch(&mut self, message: &Message) -> Result<(), Availability> {
        match event(self.owner, &self.handle, message)? {
            Event::Pressed if self.binding.published => self.worker.press(self.generation),
            Event::Pressed => self.binding.pressed_during_setup = true,
            Event::Bound(bound) => {
                self.binding.revision += 1;
                self.binding.changed = Some(bound);
                if self.binding.published {
                    self.apply(bound)?;
                }
            }
            Event::Ignored => {}
        }
        Ok(())
    }

    async fn response(
        &mut self,
        token: &str,
        call: impl Future<Output = zbus::Result<Message>>,
    ) -> Result<Properties, Availability> {
        enum Traffic {
            Handle(Result<Message, Availability>),
            Signal(Result<Message, Availability>),
        }
        let path = format!("{DESKTOP}/request/{}/{token}", self.sender_path);
        let mut call = std::pin::pin!(reply(self.owner, call));
        let mut accepted = false;
        let mut response = None;
        loop {
            if accepted && let Some(result) = response.take() {
                return result;
            }
            let traffic = if accepted {
                Traffic::Signal(next(&mut self.signals).await)
            } else {
                future::or(async { Traffic::Handle(call.as_mut().await) }, async {
                    Traffic::Signal(next(&mut self.signals).await)
                })
                .await
            };
            match traffic {
                Traffic::Handle(result) => {
                    let handle = result?
                        .body()
                        .deserialize::<OwnedObjectPath>()
                        .map_err(|_| Availability::Failed)?;
                    if handle.as_str() != path {
                        return Err(Availability::Failed);
                    }
                    accepted = true;
                }
                Traffic::Signal(result) => {
                    let msg = result?;
                    if signal(&msg, self.owner, &path, REQUEST, "Response") {
                        let (code, values) = msg
                            .body()
                            .deserialize::<(u32, Properties)>()
                            .map_err(|_| Availability::Failed)?;
                        if response.is_some() {
                            return Err(Availability::Failed);
                        }
                        response = Some(match code {
                            0 => Ok(values),
                            1 => Err(Availability::Cancelled),
                            _ => Err(Availability::Failed),
                        });
                    } else {
                        self.dispatch(&msg)?;
                    }
                }
            }
            future::yield_now().await;
        }
    }

    // A conflicting Changed signal is authoritative for immediate revocation/restoration. The
    // ambiguous List result is discarded in either direction and another read verifies the state.
    async fn list(
        &mut self,
        connection: &Connection,
        budget: Duration,
    ) -> Result<bool, Availability> {
        timeout(budget, async {
            loop {
                let before = self.binding.revision;
                let token = token()?;
                let options = HashMap::from([("handle_token", Value::from(token.as_str()))]);
                let args = (self.handle.clone(), options);
                let values = self
                    .response(
                        &token,
                        connection.call_method(
                            Some(self.owner),
                            DESKTOP,
                            Some(GLOBAL),
                            "ListShortcuts",
                            &args,
                        ),
                    )
                    .await?;
                let bound = result_binding(values)?;
                if self.binding.agrees(before, bound) {
                    return Ok(bound);
                }
            }
        })
        .await
    }

    async fn monitor(&mut self, connection: &Connection) -> Result<(), Availability> {
        loop {
            let wake = std::time::Instant::now() + HEARTBEAT;
            while let Some(msg) = future::or(
                async {
                    Timer::at(wake).await;
                    Ok(None)
                },
                async { next(&mut self.signals).await.map(Some) },
            )
            .await?
            {
                self.dispatch(&msg)?;
            }
            // ListShortcuts reaches the backend for this session, unlike a ping of the frontend.
            let bound = self.list(connection, Duration::from_millis(1100)).await?;
            self.apply(bound)?;
        }
    }
}

impl Binding {
    fn agrees(&self, before: u64, result: bool) -> bool {
        self.revision == before || self.changed == Some(result)
    }
}

fn result_binding(mut result: Properties) -> Result<bool, Availability> {
    let shortcuts = result
        .remove("shortcuts")
        .and_then(|value| Shortcuts::try_from(value).ok())
        .ok_or(Availability::Failed)?;
    Ok(has_binding(&shortcuts))
}
fn event(owner: &str, handle: &OwnedObjectPath, message: &Message) -> Result<Event, Availability> {
    if signal(message, owner, handle.as_str(), SESSION, "Closed") {
        return Err(Availability::SessionUnavailable);
    }
    if signal(message, owner, DESKTOP, GLOBAL, "Activated") {
        if let Ok((session, id, _, _)) = message
            .body()
            .deserialize::<(OwnedObjectPath, String, u64, Properties)>()
            && &session == handle
            && id == SHORTCUT
        {
            return Ok(Event::Pressed);
        }
    } else if signal(message, owner, DESKTOP, GLOBAL, "ShortcutsChanged") {
        let (session, shortcuts) = message
            .body()
            .deserialize::<(OwnedObjectPath, Shortcuts)>()
            .map_err(|_| Availability::Failed)?;
        if &session == handle {
            return Ok(Event::Bound(has_binding(&shortcuts)));
        }
    }
    Ok(Event::Ignored)
}

#[derive(Debug, PartialEq, Eq)]
enum Event {
    Pressed,
    Bound(bool),
    Ignored,
}

fn has_binding(shortcuts: &Shortcuts) -> bool {
    // trigger_description is localized display text. It can also describe a user-chosen chord.
    let mut ours = shortcuts.iter().filter(|(id, _)| id == SHORTCUT);
    ours.next().is_some_and(|(_, properties)| {
        properties
            .get("trigger_description")
            .and_then(|value| <&str>::try_from(value).ok())
            .is_some_and(|name| !name.trim().is_empty())
    }) && ours.next().is_none()
}

async fn register_and_listen(
    worker: &Worker,
    generation: u64,
    connection: &Connection,
    owner: &str,
    preferred: &str,
    attempt: &mut Attempt,
) -> Result<(), Availability> {
    let rule = MatchRule::builder()
        .msg_type(Type::Signal)
        .sender(owner)
        .and_then(|r| r.path_namespace(DESKTOP))
        .map_err(error_reason)?
        .build();
    let signals = MessageStream::for_match_rule(rule, connection, Some(64))
        .await
        .map_err(error_reason)?;
    let sender_path = connection
        .unique_name()
        .ok_or(Availability::SessionUnavailable)?
        .as_str()
        .trim_start_matches(':')
        .replace('.', "_");
    let session_token = token()?;
    let handle =
        OwnedObjectPath::try_from(format!("{DESKTOP}/session/{sender_path}/{session_token}"))
            .map_err(|_| Availability::Failed)?;
    let mut session = Session {
        owner,
        handle,
        signals,
        sender_path,
        worker,
        generation,
        binding: Binding::default(),
    };
    let empty = HashMap::<&str, Value>::new();
    match reply(
        owner,
        connection.call_method(
            Some(owner),
            DESKTOP,
            Some(REGISTRY),
            "Register",
            &(APP_ID, &empty),
        ),
    )
    .await
    {
        Ok(_) | Err(Availability::Unsupported) => {}
        Err(reason) => return Err(reason),
    }
    let create_token = token()?;
    let options = HashMap::from([
        ("handle_token", Value::from(create_token.as_str())),
        ("session_handle_token", Value::from(session_token.as_str())),
    ]);
    let created = timeout(
        RPC_BUDGET,
        session.response(
            &create_token,
            connection.call_method(
                Some(owner),
                DESKTOP,
                Some(GLOBAL),
                "CreateSession",
                &options,
            ),
        ),
    )
    .await?;
    if created
        .get("session_handle")
        .and_then(|value| <&str>::try_from(value).ok())
        != Some(session.handle.as_str())
    {
        return Err(Availability::Failed);
    }
    let mut bound = session.list(connection, RPC_BUDGET).await?;
    if bound {
        attempt.requested = true;
    } else if !attempt.requested {
        attempt.requested = true;
        worker.publish(generation, Availability::Pending)?;
        let bind_token = token()?;
        let options = HashMap::from([("handle_token", Value::from(bind_token.as_str()))]);
        let shortcuts = [(
            SHORTCUT,
            HashMap::from([
                ("description", Value::from("DeskWeave Studio · 全局急停")),
                ("preferred_trigger", Value::from(preferred)),
            ]),
        )];
        let args = (session.handle.clone(), shortcuts.as_slice(), "", &options);
        let before = session.binding.revision;
        let values = match session
            .response(
                &bind_token,
                connection.call_method(Some(owner), DESKTOP, Some(GLOBAL), "BindShortcuts", &args),
            )
            .await
        {
            Err(reason @ (Availability::Cancelled | Availability::Denied)) => {
                attempt.refused = true;
                return Err(reason);
            }
            result => result?,
        };
        bound = result_binding(values)?;
        if !session.binding.agrees(before, bound) {
            bound = session.list(connection, RPC_BUDGET).await?;
        }
    }
    session.apply(bound)?;
    session.monitor(connection).await
}
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn address_guid_is_pinned_to_the_authenticated_bus() {
        let guid = "a0b1c2d3e4f50123456789abcdef1234";
        assert!(matches_guid(None, guid));
        assert!(matches_guid(Some(guid), guid));
        assert!(matches_guid(
            Some("%610b1c2d3e4f50123456789abcdef1234"),
            guid
        ));
        assert!(!matches_guid(
            Some("a0b1c2d3e4f50123456789abcdef1235"),
            guid
        ));
        assert!(!matches_guid(Some("a0b1"), guid));
        assert!(!matches_guid(Some("%2g"), guid));
    }

    #[test]
    fn a_withdrawal_or_restoration_conflicting_with_a_list_requires_another_read() {
        for latest in [false, true] {
            let binding = Binding {
                published: true,
                revision: 7,
                changed: Some(latest),
                ..Default::default()
            };
            assert!(!binding.agrees(6, !latest));
            assert!(binding.agrees(6, latest));
            assert!(binding.agrees(7, !latest));
        }
    }

    fn session(name: &'static str) -> OwnedObjectPath {
        OwnedObjectPath::try_from(format!("{DESKTOP}/session/1_20/{name}")).unwrap()
    }

    fn property(trigger: &str) -> Properties {
        HashMap::from([(
            "trigger_description".into(),
            Value::from(trigger).try_into_owned().unwrap(),
        )])
    }

    #[test]
    fn activated_must_come_from_the_portal_for_this_session_and_id() {
        let owner = ":1.18";
        let ours = session("ours");
        let foreign = session("foreign");
        for (sender, path, member, handle, id, expected) in [
            (owner, DESKTOP, "Activated", &ours, SHORTCUT, Event::Pressed),
            (
                ":1.19",
                DESKTOP,
                "Activated",
                &ours,
                SHORTCUT,
                Event::Ignored,
            ),
            (
                owner,
                "/foreign",
                "Activated",
                &ours,
                SHORTCUT,
                Event::Ignored,
            ),
            (
                owner,
                DESKTOP,
                "Deactivated",
                &ours,
                SHORTCUT,
                Event::Ignored,
            ),
            (
                owner,
                DESKTOP,
                "Activated",
                &foreign,
                SHORTCUT,
                Event::Ignored,
            ),
            (owner, DESKTOP, "Activated", &ours, "other", Event::Ignored),
        ] {
            let message = Message::signal(path, GLOBAL, member)
                .unwrap()
                .sender(sender)
                .unwrap()
                .build(&(handle, id, 42_u64, Properties::new()))
                .unwrap();
            assert_eq!(event(owner, &ours, &message), Ok(expected));
        }
        let malformed = Message::signal(DESKTOP, GLOBAL, "Activated")
            .unwrap()
            .sender(owner)
            .unwrap()
            .build(&(ours.clone(), SHORTCUT))
            .unwrap();
        assert_eq!(event(owner, &ours, &malformed), Ok(Event::Ignored));
    }

    #[test]
    fn binding_changes_require_a_single_bound_shortcut_and_preserve_user_chosen_triggers() {
        let owner = ":1.18";
        let ours = session("ours");
        let changed = |path: &OwnedObjectPath, shortcuts: Shortcuts| {
            let message = Message::signal(DESKTOP, GLOBAL, "ShortcutsChanged")
                .unwrap()
                .sender(owner)
                .unwrap()
                .build(&(path, shortcuts))
                .unwrap();
            event(owner, &ours, &message)
        };
        assert_eq!(changed(&ours, vec![]), Ok(Event::Bound(false)));
        assert_eq!(
            changed(&ours, vec![(SHORTCUT.into(), property(" "))]),
            Ok(Event::Bound(false))
        );
        assert_eq!(
            changed(&ours, vec![("other".into(), property("Ctrl+B"))]),
            Ok(Event::Bound(false))
        );
        assert_eq!(
            changed(
                &ours,
                vec![
                    (SHORTCUT.into(), property("Ctrl+B")),
                    (SHORTCUT.into(), property("Ctrl+B"))
                ]
            ),
            Ok(Event::Bound(false))
        );
        assert_eq!(
            changed(&ours, vec![(SHORTCUT.into(), property("Strg+Ä"))]),
            Ok(Event::Bound(true))
        );
        assert_eq!(changed(&session("other"), vec![]), Ok(Event::Ignored));
        for (sender, handle, expected) in [
            (owner, ours.clone(), Err(Availability::SessionUnavailable)),
            (":1.11", ours.clone(), Ok(Event::Ignored)),
            (owner, session("other"), Ok(Event::Ignored)),
        ] {
            let message = Message::signal(handle.as_str(), SESSION, "Closed")
                .unwrap()
                .sender(sender)
                .unwrap()
                .build(&Properties::new())
                .unwrap();
            assert_eq!(event(owner, &ours, &message), expected);
        }
    }
}
