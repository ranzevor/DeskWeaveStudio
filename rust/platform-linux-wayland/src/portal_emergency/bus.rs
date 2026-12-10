use std::cell::Cell;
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

use super::{Availability, Target, Worker};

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

async fn timeout<T>(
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

async fn reply(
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

async fn owner(connection: &Connection) -> Result<String, Availability> {
    let lookup = || {
        reply(
            DBUS,
            connection.call_method(Some(DBUS), DBUS_PATH, Some(DBUS), "GetNameOwner", &PORTAL),
        )
    };
    let message = match lookup().await {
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
            lookup().await?
        }
        result => result?,
    };
    message
        .body()
        .deserialize::<zbus::names::OwnedUniqueName>()
        .map(|name| name.to_string())
        .map_err(|_| Availability::Failed)
}

// Closing this dedicated peer also cancels outstanding Portal requests and closes its sessions,
// including when the worker is stopped in the middle of authentication or user interaction.
struct Peer(UnixStream);

impl Drop for Peer {
    fn drop(&mut self) {
        let _ = self.0.shutdown(Shutdown::Both);
    }
}

#[derive(PartialEq, Eq)]
pub(super) struct Attempt {
    target_generation: u64,
    bus_guid: String,
    owner: String,
}

pub(super) async fn listen(
    worker: &Worker,
    generation: u64,
    target: Target,
    last: &mut Option<Attempt>,
) -> Result<(), Availability> {
    let (connection, _peer) = timeout(RPC_BUDGET, async {
        let socket = Async::<UnixStream>::connect(&target.bus_path)
            .await
            .map_err(|_| Availability::SessionUnavailable)?;
        let credentials = socket_peercred(&socket).map_err(|_| Availability::SessionUnavailable)?;
        if credentials.uid != geteuid() {
            return Err(Availability::Denied);
        }
        if worker.observe_target() != (Some(target), generation) {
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
        Ok((connection, peer))
    })
    .await?;
    let changes = MatchRule::builder()
        .msg_type(Type::Signal)
        .sender(DBUS)
        .and_then(|r| r.path(DBUS_PATH))
        .and_then(|r| r.interface(DBUS))
        .and_then(|r| r.member("NameOwnerChanged"))
        .and_then(|r| r.add_arg(PORTAL))
        .map_err(error_reason)?
        .build();
    let mut changes = MessageStream::for_match_rule(changes, &connection, Some(8))
        .await
        .map_err(error_reason)?;
    let owner = match owner(&connection).await {
        Ok(owner) => owner,
        Err(reason @ (Availability::Unsupported | Availability::Denied)) => {
            worker.publish(generation, reason)?;
            owner_changed(&mut changes, None).await?;
            return Err(Availability::SessionUnavailable);
        }
        Err(reason) => return Err(reason),
    };
    let attempt = Attempt {
        target_generation: generation,
        bus_guid: connection.server_guid().to_string(),
        owner: owner.clone(),
    };
    // BindShortcuts permits one attempt per session. A capability read, cancellation, or a
    // backend that keeps closing its sessions must not keep opening new authorization dialogs.
    let outcome = if last.as_ref() == Some(&attempt) {
        owner_changed(&mut changes, Some(&owner)).await
    } else {
        *last = Some(attempt);
        future::or(
            owner_changed(&mut changes, Some(&owner)),
            register_and_listen(worker, generation, &connection, &owner),
        )
        .await
    };
    if outcome.is_ok() {
        *last = None;
    }
    outcome.and(Err(Availability::SessionUnavailable))
}

async fn next(stream: &mut MessageStream) -> Result<Message, Availability> {
    stream
        .next()
        .await
        .ok_or(Availability::SessionUnavailable)?
        .map_err(error_reason)
}

async fn owner_changed(
    stream: &mut MessageStream,
    expected: Option<&str>,
) -> Result<(), Availability> {
    loop {
        let message = next(stream).await?;
        if signal(&message, DBUS, DBUS_PATH, DBUS, "NameOwnerChanged")
            && let Ok((name, previous, new)) =
                message.body().deserialize::<(String, String, String)>()
            && name == PORTAL
            && expected.map_or(!new.is_empty(), |owner| previous == owner)
        {
            return Ok(());
        }
        future::yield_now().await;
    }
}

fn signal(message: &Message, owner: &str, path: &str, interface: &str, member: &str) -> bool {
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

struct Session<'a> {
    owner: &'a str,
    handle: OwnedObjectPath,
    sender_path: String,
    signals: MessageStream,
}

impl Session<'_> {
    async fn response(
        &mut self,
        token: &str,
        mut pending: Option<&mut PendingEvents>,
        call: impl Future<Output = zbus::Result<Message>>,
    ) -> Result<Properties, Availability> {
        let path = format!("{DESKTOP}/request/{}/{token}", self.sender_path);
        let handle = reply(self.owner, call)
            .await?
            .body()
            .deserialize::<OwnedObjectPath>()
            .map_err(|_| Availability::Failed)?;
        if handle.as_str() != path {
            return Err(Availability::Failed);
        }
        // The subscription precedes the method call, so a fast Response is already queued.
        // The user's decision can take longer than an RPC. Owner loss, logout and shutdown
        // cancel this future and close the dedicated peer while the dialog is open.
        loop {
            let msg = next(&mut self.signals).await?;
            if signal(&msg, self.owner, self.handle.as_str(), SESSION, "Closed") {
                return Err(Availability::SessionUnavailable);
            }
            if signal(&msg, self.owner, &path, REQUEST, "Response") {
                let (code, values) = msg
                    .body()
                    .deserialize::<(u32, Properties)>()
                    .map_err(|_| Availability::Failed)?;
                return match code {
                    0 => Ok(values),
                    1 => Err(Availability::Cancelled),
                    _ => Err(Availability::Failed),
                };
            }
            if let Some(events) = pending.as_deref_mut() {
                match event(self.owner, &self.handle, &msg)? {
                    Event::Pressed => events.pressed = true,
                    Event::Bound(bound) => events.changed = Some(bound),
                    Event::Ignored => {}
                }
            }
            future::yield_now().await;
        }
    }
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

#[derive(Default)]
struct PendingEvents {
    pressed: bool,
    changed: Option<bool>,
}

fn result_binding(mut result: Properties) -> Result<bool, Availability> {
    let shortcuts = result
        .remove("shortcuts")
        .and_then(|value| Shortcuts::try_from(value).ok())
        .ok_or(Availability::Failed)?;
    Ok(has_binding(&shortcuts))
}

fn binding_state(bound: bool) -> Availability {
    if bound {
        Availability::Ready
    } else {
        Availability::Unbound
    }
}

async fn register_and_listen(
    worker: &Worker,
    generation: u64,
    connection: &Connection,
    owner: &str,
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
    let unique = connection
        .unique_name()
        .ok_or(Availability::SessionUnavailable)?;
    let sender_path = unique.as_str().trim_start_matches(':').replace('.', "_");
    let session_token = token()?;
    let session_handle = format!("{DESKTOP}/session/{sender_path}/{session_token}");
    let handle = OwnedObjectPath::try_from(session_handle).map_err(|_| Availability::Failed)?;
    let mut session = Session {
        owner,
        handle,
        signals,
        sender_path,
    };
    let empty = HashMap::<&str, Value>::new();
    // Host registration must be the first Portal method on this peer. Older Portals infer the app ID.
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
    worker.publish(generation, Availability::Pending)?;
    let create_token = token()?;
    let options = HashMap::from([
        ("handle_token", Value::from(create_token.as_str())),
        ("session_handle_token", Value::from(session_token.as_str())),
    ]);
    let created = session
        .response(
            &create_token,
            None,
            connection.call_method(
                Some(owner),
                DESKTOP,
                Some(GLOBAL),
                "CreateSession",
                &options,
            ),
        )
        .await?;
    // GlobalShortcuts specifies the historical string encoding of the session object path.
    if created
        .get("session_handle")
        .and_then(|value| <&str>::try_from(value).ok())
        != Some(session.handle.as_str())
    {
        return Err(Availability::Failed);
    }

    let bind_token = token()?;
    let options = HashMap::from([("handle_token", Value::from(bind_token.as_str()))]);
    let shortcuts = [(
        SHORTCUT,
        HashMap::from([
            ("description", Value::from("DeskWeave Studio · 全局急停")),
            ("preferred_trigger", Value::from("CTRL+ALT+Pause")),
        ]),
    )];
    let handle = session.handle.clone();
    let args = (&handle, shortcuts.as_slice(), "", &options);
    let mut pending = PendingEvents::default();
    let result = session
        .response(
            &bind_token,
            Some(&mut pending),
            connection.call_method(Some(owner), DESKTOP, Some(GLOBAL), "BindShortcuts", &args),
        )
        .await?;
    let mut bound = result_binding(result)?;
    if pending.changed.take().is_some() {
        // Changes may precede the Bind response. Query the authoritative session on this peer
        // without another Bind or dialog. A new withdrawal during this query still takes priority.
        let list_token = token()?;
        let options = HashMap::from([("handle_token", Value::from(list_token.as_str()))]);
        let args = (&handle, options);
        let listed = timeout(
            RPC_BUDGET,
            session.response(
                &list_token,
                Some(&mut pending),
                connection.call_method(Some(owner), DESKTOP, Some(GLOBAL), "ListShortcuts", &args),
            ),
        )
        .await?;
        bound = result_binding(listed)? && pending.changed != Some(false);
    }
    let bound = Cell::new(bound);
    worker.publish(generation, binding_state(bound.get()))?;
    if pending.pressed && bound.get() {
        worker.press(generation);
    }
    let dispatch = async {
        loop {
            let message = next(&mut session.signals).await?;
            match event(owner, &session.handle, &message)? {
                Event::Pressed if bound.get() => worker.press(generation),
                Event::Bound(current) => {
                    bound.set(current);
                    worker.publish(generation, binding_state(current))?;
                }
                _ => {}
            }
            future::yield_now().await;
        }
    };
    let heartbeat = async {
        loop {
            Timer::after(HEARTBEAT).await;
            let response = timeout(
                Duration::from_millis(900),
                reply(
                    owner,
                    connection.call_method(
                        Some(owner),
                        DESKTOP,
                        Some("org.freedesktop.DBus.Peer"),
                        "Ping",
                        &(),
                    ),
                ),
            )
            .await;
            match response {
                Ok(_) => worker.publish(generation, binding_state(bound.get()))?,
                // Keep the existing session and subscription across a stalled peer. Restoring
                // communication never needs a second consent dialog and never rearms the latch.
                Err(Availability::SessionUnavailable) => {
                    worker.publish(generation, Availability::SessionUnavailable)?
                }
                Err(reason) => return Err(reason),
            }
        }
    };
    future::or(dispatch, heartbeat).await
}

#[cfg(test)]
mod tests {
    use super::*;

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
