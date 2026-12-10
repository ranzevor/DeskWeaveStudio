use std::collections::HashMap;
use std::time::Duration;

use async_io::Timer;
use futures_lite::future;
use rustix::process::geteuid;
use zbus::message::Type;
use zbus::zvariant::{OwnedObjectPath, OwnedValue};
use zbus::{Connection, MatchRule, Message, MessageStream};

use super::bus::{
    DBUS, DBUS_PATH, name_owner, next, owner_changed, owner_pid, owner_watch, reply, signal,
    timeout,
};
use super::{Availability, Target};

const LOGIN: &str = "org.freedesktop.login1";
const MANAGER: &str = "org.freedesktop.login1.Manager";
const SESSION: &str = "org.freedesktop.login1.Session";
const ROOT: &str = "/org/freedesktop/login1";
const PROPERTIES: &str = "org.freedesktop.DBus.Properties";
const CHECK: Duration = Duration::from_secs(1);

type Fields = HashMap<String, OwnedValue>;
type Sessions = Vec<(String, u32, String, String, OwnedObjectPath)>;

#[derive(Clone, Copy)]
pub(super) struct DesktopProcesses {
    pub(super) listener: u32,
    pub(super) compositor: Option<u32>,
    pub(super) portal: u32,
    pub(super) bus_listener: u32,
    pub(super) bus_server: Option<u32>,
}

impl DesktopProcesses {
    fn fully_scoped(
        &self,
        path: &OwnedObjectPath,
        members: &[(u32, Option<OwnedObjectPath>)],
    ) -> bool {
        self.compositor.is_some()
            && self.bus_server.is_some()
            && [
                Some(std::process::id()),
                Some(self.listener),
                self.compositor,
                Some(self.portal),
                Some(self.bus_listener),
                self.bus_server,
            ]
            .into_iter()
            .flatten()
            .all(|pid| {
                members
                    .iter()
                    .any(|(member, login)| *member == pid && login.as_ref() == Some(path))
            })
    }
}

struct SeatBus {
    private_path: std::path::PathBuf,
    private_id: (u64, u64),
    user_bus: std::path::PathBuf,
}

impl SeatBus {
    async fn resolve(
        system: &Connection,
        owner: &str,
        own: &Fields,
        target: &Target,
    ) -> Option<Self> {
        let (_, user) = session_user(own).ok()?;
        let response = reply(
            owner,
            system.call_method(
                Some(owner),
                user.as_str(),
                Some(PROPERTIES),
                "Get",
                &("org.freedesktop.login1.User", "RuntimePath"),
            ),
        )
        .await
        .ok()?;
        let runtime = String::try_from(response.body().deserialize::<OwnedValue>().ok()?).ok()?;
        let runtime = std::path::Path::new(&runtime);
        if !runtime.is_absolute() {
            return None;
        }
        Some(Self {
            private_path: target.bus_path.clone(),
            private_id: (target.bus.dev, target.bus.ino),
            user_bus: runtime.join("bus"),
        })
    }

    fn separate_from(&self, standard: std::io::Result<std::fs::Metadata>) -> bool {
        use std::os::unix::fs::{FileTypeExt, MetadataExt};
        self.private_path != self.user_bus
            && match standard {
                Ok(meta) => {
                    meta.file_type().is_socket() && (meta.dev(), meta.ino()) != self.private_id
                }
                Err(error) => error.kind() == std::io::ErrorKind::NotFound,
            }
    }

    fn still_separate(&self) -> bool {
        self.separate_from(std::fs::metadata(&self.user_bus))
    }
}

pub(super) struct Login {
    bus: Connection,
    session_bus: Connection,
    client_changes: Option<MessageStream>,
    owner: String,
    names: MessageStream,
    changes: MessageStream,
    path: OwnedObjectPath,
    id: String,
    pub(super) kde: bool,
    members: Vec<(u32, Option<OwnedObjectPath>)>,
    seat_bus: Option<SeatBus>,
    audit: Option<AuditLogin>,
}

fn string<'a>(fields: &'a Fields, key: &str) -> Option<&'a str> {
    fields
        .get(key)
        .and_then(|value| <&str>::try_from(value).ok())
}

fn boolean(fields: &Fields, key: &str) -> Option<bool> {
    fields.get(key).and_then(|value| bool::try_from(value).ok())
}

fn graphical(kind: &str) -> bool {
    matches!(kind, "wayland" | "x11" | "mir")
}

fn active_unlocked(fields: &Fields) -> bool {
    boolean(fields, "Active") == Some(true)
        && boolean(fields, "LockedHint") == Some(false)
        && string(fields, "State") == Some("active")
}

fn kde_desktop(name: &str) -> bool {
    name.split(':')
        .any(|name| name.eq_ignore_ascii_case("KDE") || name.eq_ignore_ascii_case("plasma"))
}

async fn session_for_pid(
    bus: &Connection,
    owner: &str,
    pid: u32,
) -> Result<Option<OwnedObjectPath>, Availability> {
    let call = bus.call_method(Some(owner), ROOT, Some(MANAGER), "GetSessionByPID", &pid);
    match call.await {
        Err(zbus::Error::MethodError(name, _, message))
            if name.as_str() == "org.freedesktop.login1.NoSessionForPID"
                && message
                    .header()
                    .sender()
                    .is_some_and(|s| s.as_str() == owner) =>
        {
            Ok(None)
        }
        Ok(message)
            if message
                .header()
                .sender()
                .is_some_and(|s| s.as_str() == owner) =>
        {
            message
                .body()
                .deserialize()
                .map(Some)
                .map_err(|_| Availability::SessionUnavailable)
        }
        _ => Err(Availability::SessionUnavailable),
    }
}

async fn fields(
    bus: &Connection,
    owner: &str,
    path: &OwnedObjectPath,
) -> Result<Fields, Availability> {
    reply(
        owner,
        bus.call_method(
            Some(owner),
            path.as_str(),
            Some(PROPERTIES),
            "GetAll",
            &SESSION,
        ),
    )
    .await?
    .body()
    .deserialize()
    .map_err(|_| Availability::SessionUnavailable)
}

async fn sessions(bus: &Connection, owner: &str) -> Result<Sessions, Availability> {
    reply(
        owner,
        bus.call_method(Some(owner), ROOT, Some(MANAGER), "ListSessions", &()),
    )
    .await?
    .body()
    .deserialize()
    .map_err(|_| Availability::SessionUnavailable)
}

async fn has_other_graphical(
    bus: &Connection,
    owner: &str,
    own: &OwnedObjectPath,
) -> Result<bool, Availability> {
    let uid = geteuid().as_raw();
    for (_, other_uid, _, _, path) in sessions(bus, owner).await? {
        if other_uid == uid
            && &path != own
            && competing_graphical(&fields(bus, owner, &path).await?)?
        {
            return Ok(true);
        }
    }
    Ok(false)
}

fn competing_graphical(other: &Fields) -> Result<bool, Availability> {
    // An inactive graphical login may still own the user-wide portal or compositor.
    Ok(graphical(
        string(other, "Type").ok_or(Availability::SessionUnavailable)?,
    ))
}

fn session_user(fields: &Fields) -> Result<(u32, OwnedObjectPath), Availability> {
    fields
        .get("User")
        .and_then(|value| value.try_clone().ok())
        .and_then(|value| <(u32, OwnedObjectPath)>::try_from(value).ok())
        .ok_or(Availability::SessionUnavailable)
}

fn session_uid(fields: &Fields) -> Result<u32, Availability> {
    session_user(fields).map(|(uid, _)| uid)
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct AuditLogin {
    uid: u32,
    session: u32,
}

impl AuditLogin {
    fn read() -> Option<Self> {
        Self::parse(
            &std::fs::read_to_string("/proc/self/loginuid").ok()?,
            &std::fs::read_to_string("/proc/self/sessionid").ok()?,
            geteuid().as_raw(),
        )
    }

    fn parse(login_uid: &str, session_id: &str, current_uid: u32) -> Option<Self> {
        let uid = login_uid.trim().parse().ok()?;
        let session = session_id.trim().parse().ok()?;
        (uid == current_uid && uid != u32::MAX && session != u32::MAX)
            .then_some(Self { uid, session })
    }

    fn matches(&self, own: &Fields) -> bool {
        session_uid(own).ok() == Some(self.uid)
            && own.get("Audit").and_then(|value| u32::try_from(value).ok()) == Some(self.session)
    }
}

fn unique_audited_login(
    audit: AuditLogin,
    same_compositor: bool,
    candidates: &[(OwnedObjectPath, Fields)],
) -> Result<OwnedObjectPath, Availability> {
    let [(path, own)] = candidates else {
        return Err(Availability::SessionUnavailable);
    };
    if !same_compositor
        || !audit.matches(own)
        || !active_unlocked(own)
        || !string(own, "Type").is_some_and(graphical)
    {
        return Err(Availability::SessionUnavailable);
    }
    Ok(path.clone())
}

async fn audited_path(
    bus: &Connection,
    owner: &str,
    same_compositor: bool,
) -> Result<(OwnedObjectPath, AuditLogin), Availability> {
    let audit = AuditLogin::read().ok_or(Availability::SessionUnavailable)?;
    if !same_compositor {
        return Err(Availability::SessionUnavailable);
    }
    let mut candidates = Vec::new();
    for (_, uid, _, _, path) in sessions(bus, owner).await? {
        if uid == audit.uid {
            let own = fields(bus, owner, &path).await?;
            if competing_graphical(&own)? {
                candidates.push((path, own));
            }
        }
    }
    Ok((
        unique_audited_login(audit, same_compositor, &candidates)?,
        audit,
    ))
}

impl Login {
    pub(super) async fn open(
        bound_login: &std::sync::OnceLock<String>,
        target: &Target,
        processes: DesktopProcesses,
        session_bus: &Connection,
    ) -> Result<Self, Availability> {
        let system = async {
            let bus = zbus::connection::Builder::address("unix:path=/run/dbus/system_bus_socket")
                .map_err(|_| Availability::SessionUnavailable)?
                .method_timeout(CHECK)
                .build()
                .await
                .map_err(|_| Availability::SessionUnavailable)?;
            let names = owner_watch(&bus, LOGIN).await?;
            let owner = name_owner(&bus, LOGIN).await?;
            Ok((bus, names, owner, session_bus.clone()))
        };
        Self::open_on(bound_login, target, processes, system).await
    }

    async fn open_on(
        bound_login: &std::sync::OnceLock<String>,
        target: &Target,
        processes: DesktopProcesses,
        system: impl std::future::Future<
            Output = Result<(Connection, MessageStream, String, Connection), Availability>,
        >,
    ) -> Result<Self, Availability> {
        // An identified compositor cannot supply logind's lock notifications.
        let (bus, names, owner, session_bus) = timeout(CHECK, system)
            .await
            .map_err(|_| Availability::SessionUnavailable)?;
        let rules = MatchRule::builder()
            .msg_type(Type::Signal)
            .sender(owner.as_str())
            .and_then(|r| r.path_namespace(ROOT))
            .map_err(|_| Availability::SessionUnavailable)?
            .build();
        // Session and manager signals are queued before discovering the path or reading LockedHint.
        let changes = MessageStream::for_match_rule(rules, &bus, Some(256))
            .await
            .map_err(|_| Availability::SessionUnavailable)?;
        let mut members = Vec::new();
        for pid in [
            Some(std::process::id()),
            Some(processes.listener),
            processes.compositor,
            Some(processes.portal),
            Some(processes.bus_listener),
            processes.bus_server,
        ]
        .into_iter()
        .flatten()
        {
            if !members.iter().any(|(known, _)| *known == pid) {
                members.push((pid, session_for_pid(&bus, &owner, pid).await?));
            }
        }
        let membership = |pid: u32| {
            members
                .iter()
                .find(|(member, _)| *member == pid)
                .and_then(|(_, path)| path.as_ref())
        };
        let listener = membership(processes.listener);
        let portal = membership(processes.portal);
        let same_compositor = processes.compositor.is_some();
        let (path, audit) = if let Some(path) = membership(std::process::id())
            .or(listener)
            .or_else(|| processes.compositor.and_then(membership))
        {
            (path.clone(), None)
        } else {
            let (path, audit) = audited_path(&bus, &owner, same_compositor).await?;
            (path, Some(audit))
        };
        if members
            .iter()
            .any(|(_, membership)| membership.as_ref().is_some_and(|known| known != &path))
        {
            return Err(Availability::SessionUnavailable);
        }
        let own = fields(&bus, &owner, &path).await?;
        let id = string(&own, "Id")
            .ok_or(Availability::SessionUnavailable)?
            .to_owned();
        if session_uid(&own)? != geteuid().as_raw()
            || target
                .login_id
                .as_ref()
                .is_some_and(|expected| *expected != id)
            || !active_unlocked(&own)
            || bound_login.get_or_init(|| id.clone()) != &id
        {
            return Err(Availability::SessionUnavailable);
        }
        // A PAM shell can own a nested Wayland display. A shared user-manager Portal alone
        // cannot bind it to that shell: verify both serving PIDs or the compositor's bus owner.
        if !string(&own, "Type").is_some_and(graphical)
            && !same_compositor
            && (listener.is_none() || portal.is_none())
        {
            return Err(Availability::SessionUnavailable);
        }
        let seat_bus = if processes.fully_scoped(&path, &members) {
            SeatBus::resolve(&bus, &owner, &own, target).await
        } else {
            None
        };
        let kde = string(&own, "Desktop").is_some_and(kde_desktop);
        let mut login = Self {
            bus,
            session_bus,
            client_changes: None,
            owner,
            names,
            changes,
            path,
            id,
            kde,
            members,
            seat_bus,
            audit,
        };
        login.check().await?;
        // Account for changes that were already queued during the initial property reads.
        while let Some(msg) = future::poll_once(next(&mut login.changes)).await {
            if login.changed(&msg?).await? {
                login.check().await?;
            }
        }
        Ok(login)
    }

    // A nonstandard socket may still be used by another login. The additional proof is
    // needed only when multiple graphical sessions exist for this UID.
    async fn current_client(&self, name: &str) -> Result<bool, Availability> {
        let pid = match owner_pid(&self.session_bus, name).await {
            Ok(pid) => pid,
            Err(reason) => {
                // Short-lived clients can leave between the bus inventory and credential lookup.
                let present: bool = reply(
                    DBUS,
                    self.session_bus.call_method(
                        Some(DBUS),
                        DBUS_PATH,
                        Some(DBUS),
                        "NameHasOwner",
                        &name,
                    ),
                )
                .await?
                .body()
                .deserialize()
                .map_err(|_| Availability::SessionUnavailable)?;
                if !present {
                    return Ok(true);
                }
                return Err(reason);
            }
        };
        if self.members.iter().any(|(member, _)| *member == pid) {
            return Ok(true);
        }
        Ok(session_for_pid(&self.bus, &self.owner, pid).await?.as_ref() == Some(&self.path))
    }

    async fn check_private_clients(&mut self) -> Result<(), Availability> {
        if self.client_changes.is_none() {
            let rule = MatchRule::builder()
                .msg_type(Type::Signal)
                .sender(DBUS)
                .and_then(|r| r.path(DBUS_PATH))
                .and_then(|r| r.interface(DBUS))
                .and_then(|r| r.member("NameOwnerChanged"))
                .and_then(|r| r.arg(1, ""))
                .map_err(|_| Availability::SessionUnavailable)?
                .build();
            self.client_changes = Some(
                MessageStream::for_match_rule(rule, &self.session_bus, Some(64))
                    .await
                    .map_err(|_| Availability::SessionUnavailable)?,
            );
        }
        let names: Vec<String> = reply(
            DBUS,
            self.session_bus
                .call_method(Some(DBUS), DBUS_PATH, Some(DBUS), "ListNames", &()),
        )
        .await?
        .body()
        .deserialize()
        .map_err(|_| Availability::SessionUnavailable)?;
        for name in names.iter().filter(|name| name.starts_with(':')) {
            if !self.current_client(name).await? {
                return Err(Availability::SessionUnavailable);
            }
        }
        Ok(())
    }

    async fn check(&mut self) -> Result<(), Availability> {
        let own = fields(&self.bus, &self.owner, &self.path).await?;
        if !active_unlocked(&own)
            || self
                .audit
                .is_some_and(|audit| !audit.matches(&own) || AuditLogin::read() != Some(audit))
            || string(&own, "Id") != Some(&self.id)
            || session_uid(&own)? != geteuid().as_raw()
        {
            return Err(Availability::SessionUnavailable);
        }
        for (pid, original) in &self.members {
            let membership = session_for_pid(&self.bus, &self.owner, *pid).await?;
            if membership
                .as_ref()
                .is_some_and(|current| current != &self.path)
                || (original.is_some() && membership.is_none())
            {
                return Err(Availability::SessionUnavailable);
            }
        }
        if has_other_graphical(&self.bus, &self.owner, &self.path).await? {
            if !self.seat_bus.as_ref().is_some_and(SeatBus::still_separate) {
                return Err(Availability::SessionUnavailable);
            }
            self.check_private_clients().await?;
        } else {
            self.client_changes = None;
        }
        Ok(())
    }

    async fn changed(&self, msg: &Message) -> Result<bool, Availability> {
        let update = activity(&self.owner, &self.path, &self.id, msg)?;
        match update {
            Change::Ignore => Ok(false),
            Change::Refresh => Ok(true),
            Change::Created(_) | Change::Activated(_)
                if self.seat_bus.as_ref().is_some_and(SeatBus::still_separate) =>
            {
                Ok(true)
            }
            Change::Created(path) | Change::Activated(path) => {
                // An activation can already have ended by the time the next inventory is read.
                let foreign = fields(&self.bus, &self.owner, &path).await?;
                if session_uid(&foreign)? == geteuid().as_raw()
                    && graphical(string(&foreign, "Type").ok_or(Availability::SessionUnavailable)?)
                {
                    return Err(Availability::SessionUnavailable);
                }
                Ok(true)
            }
        }
    }

    pub(super) async fn watch(mut self) -> Result<(), Availability> {
        enum Wake {
            Login(Message),
            Client(Message),
            Tick,
        }
        let mut check_at = std::time::Instant::now() + CHECK;
        loop {
            let portal_clients = async {
                match self.client_changes.as_mut() {
                    Some(stream) => next(stream).await.map(Wake::Client),
                    None => future::pending().await,
                }
            };
            let login = async { next(&mut self.changes).await.map(Wake::Login) };
            let names = async {
                owner_changed(&mut self.names, LOGIN, Some(&self.owner)).await?;
                Err(Availability::SessionUnavailable)
            };
            let timer = async {
                Timer::at(check_at).await;
                Ok(Wake::Tick)
            };
            match future::or(timer, future::or(names, future::or(login, portal_clients))).await? {
                Wake::Client(message) => {
                    if let Some(name) = arriving_client(&message)
                        && !timeout(CHECK, self.current_client(&name)).await?
                    {
                        return Err(Availability::SessionUnavailable);
                    }
                    continue;
                }
                Wake::Login(msg) if !timeout(CHECK, self.changed(&msg)).await? => continue,
                _ => {}
            }
            timeout(CHECK, self.check())
                .await
                .map_err(|_| Availability::SessionUnavailable)?;
            check_at = std::time::Instant::now() + CHECK;
        }
    }
}

fn arriving_client(msg: &Message) -> Option<String> {
    if !signal(msg, DBUS, DBUS_PATH, DBUS, "NameOwnerChanged") {
        return None;
    }
    let (name, old, new) = msg.body().deserialize::<(String, String, String)>().ok()?;
    (name.starts_with(':') && old.is_empty() && name == new).then_some(name)
}

#[derive(Debug, PartialEq, Eq)]
enum Change {
    Ignore,
    Refresh,
    Created(OwnedObjectPath),
    Activated(OwnedObjectPath),
}

fn activity(
    owner: &str,
    path: &OwnedObjectPath,
    id: &str,
    msg: &Message,
) -> Result<Change, Availability> {
    let header = msg.header();
    if !header.sender().is_some_and(|s| s.as_str() == owner) {
        return Ok(Change::Ignore);
    }
    let from_self = header.path().is_some_and(|p| p.as_str() == path.as_str());
    if from_self && signal(msg, owner, path.as_str(), SESSION, "Lock") {
        return Err(Availability::SessionUnavailable);
    }
    if signal(msg, owner, ROOT, MANAGER, "SessionRemoved") {
        let (removed, _): (String, OwnedObjectPath) = msg
            .body()
            .deserialize()
            .map_err(|_| Availability::SessionUnavailable)?;
        if removed == id {
            return Err(Availability::SessionUnavailable);
        }
        return Ok(Change::Refresh);
    }
    if signal(msg, owner, ROOT, MANAGER, "SessionNew") {
        let (_, added): (String, OwnedObjectPath) = msg
            .body()
            .deserialize()
            .map_err(|_| Availability::SessionUnavailable)?;
        return Ok(if added == *path {
            Change::Refresh
        } else {
            Change::Created(added)
        });
    }
    if !header.interface().is_some_and(|i| i.as_str() == PROPERTIES)
        || !header
            .member()
            .is_some_and(|m| m.as_str() == "PropertiesChanged")
    {
        return Ok(Change::Ignore);
    }
    let (interface, values, invalidated): (String, Fields, Vec<String>) = msg
        .body()
        .deserialize()
        .map_err(|_| Availability::SessionUnavailable)?;
    if interface != SESSION {
        return Ok(Change::Ignore);
    }
    if from_self
        && (boolean(&values, "LockedHint") == Some(true)
            || boolean(&values, "Active") == Some(false)
            || string(&values, "State").is_some_and(|state| state != "active")
            || invalidated
                .iter()
                .any(|key| matches!(key.as_str(), "LockedHint" | "Active" | "State")))
    {
        // Even if a subsequent read already sees the unlock, the intervening loss is binding.
        return Err(Availability::SessionUnavailable);
    }
    if !from_self
        && (boolean(&values, "Active") == Some(true) || string(&values, "State") == Some("active"))
    {
        let other = header
            .path()
            .ok_or(Availability::SessionUnavailable)?
            .clone()
            .into();
        return Ok(Change::Activated(other));
    }
    if ["Active", "State", "Type", "LockedHint"]
        .iter()
        .any(|key| values.contains_key(*key) || invalidated.iter().any(|k| k == key))
    {
        Ok(Change::Refresh)
    } else {
        Ok(Change::Ignore)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use zbus::zvariant::Value;

    fn properties(active: bool, locked: bool, kind: &str) -> Fields {
        Fields::from([
            ("Active".into(), OwnedValue::from(active)),
            ("LockedHint".into(), OwnedValue::from(locked)),
            (
                "State".into(),
                Value::from("active").try_into_owned().unwrap(),
            ),
            ("Type".into(), Value::from(kind).try_into_owned().unwrap()),
        ])
    }

    #[test]
    fn distinguishes_locked_and_competing_graphical_sessions() {
        assert!(active_unlocked(&properties(true, false, "wayland")));
        assert!(!active_unlocked(&properties(true, true, "wayland")));
        assert!(!active_unlocked(&properties(false, false, "wayland")));
        assert_eq!(
            competing_graphical(&properties(true, true, "x11")),
            Ok(true)
        );
        assert_eq!(
            competing_graphical(&properties(true, false, "tty")),
            Ok(false)
        );
        assert_eq!(
            competing_graphical(&properties(false, false, "wayland")),
            Ok(true)
        );
        assert!(!active_unlocked(&Fields::new()));
        assert!(kde_desktop("KDE:Plasma"));
        assert!(!kde_desktop("GNOME"));
    }

    #[test]
    fn audited_user_service_needs_a_unique_matching_graphical_login_and_kernel_identity() {
        let audit = AuditLogin::parse("1000\n", "19\n", 1000).unwrap();
        assert_eq!(AuditLogin::parse("1001", "19", 1000), None);
        assert_eq!(AuditLogin::parse("1000", "4294967295", 1000), None);
        let session = OwnedObjectPath::try_from("/org/freedesktop/login1/session/c1").unwrap();
        let candidate = |audit_id: u32, active: bool| {
            let mut values = properties(active, false, "wayland");
            values.insert("Audit".into(), OwnedValue::from(audit_id));
            let user = OwnedObjectPath::try_from("/org/freedesktop/login1/user/_1000").unwrap();
            values.insert(
                "User".into(),
                Value::from((1000_u32, user)).try_into_owned().unwrap(),
            );
            (session.clone(), values)
        };
        assert_eq!(
            unique_audited_login(audit, true, &[candidate(19, true)]),
            Ok(session.clone())
        );
        for (same, rows) in [
            (false, vec![candidate(19, true)]),
            (true, vec![candidate(20, true)]),
            (true, vec![candidate(19, false)]),
            (true, vec![candidate(19, true), candidate(20, false)]),
        ] {
            assert_eq!(
                unique_audited_login(audit, same, &rows),
                Err(Availability::SessionUnavailable)
            );
        }
    }

    #[test]
    fn dedicated_bus_watches_new_unique_client_names() {
        for (name, old, new, expected) in [
            (":1.42", "", ":1.42", Some(":1.42")),
            (":1.42", ":1.42", "", None),
            ("org.example.Demo", "", ":1.42", None),
        ] {
            let message = Message::signal(DBUS_PATH, DBUS, "NameOwnerChanged")
                .unwrap()
                .sender(DBUS)
                .unwrap()
                .build(&(name, old, new))
                .unwrap();
            assert_eq!(arriving_client(&message).as_deref(), expected);
        }
    }

    #[test]
    fn fully_scoped_private_desktop_can_coexist_with_another_login() {
        let b = OwnedObjectPath::try_from("/session/b").unwrap();
        let a = OwnedObjectPath::try_from("/session/a").unwrap();
        let roles = DesktopProcesses {
            listener: 10,
            compositor: Some(11),
            portal: 12,
            bus_listener: 13,
            bus_server: Some(14),
        };
        let all: Vec<_> = [std::process::id(), 10, 11, 12, 13, 14]
            .into_iter()
            .map(|pid| (pid, Some(b.clone())))
            .collect();
        assert!(roles.fully_scoped(&b, &all));
        for index in 0..all.len() {
            let mut unknown = all.clone();
            unknown[index].1 = None;
            assert!(!roles.fully_scoped(&b, &unknown));
            unknown[index].1 = Some(a.clone());
            assert!(!roles.fully_scoped(&b, &unknown));
        }
        assert!(
            !DesktopProcesses {
                compositor: None,
                ..roles
            }
            .fully_scoped(&b, &all)
        );
        assert!(
            !DesktopProcesses {
                bus_server: None,
                ..roles
            }
            .fully_scoped(&b, &all)
        );
        let (private, other) = std::os::unix::net::UnixStream::pair().unwrap();
        let metadata = |fd| {
            std::fs::File::from(std::os::fd::OwnedFd::from(fd))
                .metadata()
                .unwrap()
        };
        let meta = metadata(private);
        use std::os::unix::fs::MetadataExt;
        let mut proof = SeatBus {
            private_path: "/seat/b/bus".into(),
            private_id: (meta.dev(), meta.ino()),
            user_bus: "/seat/b/bus".into(),
        };
        assert!(!proof.separate_from(Err(std::io::ErrorKind::NotFound.into())));
        proof.user_bus = "/run/user/1000/bus".into();
        assert!(proof.separate_from(Err(std::io::ErrorKind::NotFound.into())));
        assert!(proof.separate_from(Ok(metadata(other))));
        assert!(!proof.separate_from(Ok(meta)));
        assert!(!proof.separate_from(Err(std::io::ErrorKind::PermissionDenied.into())));
    }

    #[test]
    fn matching_compositor_without_a_lock_observer_is_unavailable() {
        let failed = async { Err(Availability::Failed) };
        let result = async_io::block_on(Login::open_on(
            &std::sync::OnceLock::new(),
            &Target {
                display: crate::SocketEndpointId {
                    dev: 1,
                    ino: 2,
                    ctime: 0,
                    ctime_nsec: 0,
                },
                bus: crate::SocketEndpointId {
                    dev: 1,
                    ino: 3,
                    ctime: 0,
                    ctime_nsec: 0,
                },
                bus_path: "/test/bus".into(),
                bus_guid: None,
                display_path: "/test/display".into(),
                login_id: None,
            },
            DesktopProcesses {
                listener: 100,
                compositor: Some(100),
                portal: 101,
                bus_listener: 102,
                bus_server: Some(102),
            },
            failed,
        ));
        assert!(matches!(result, Err(Availability::SessionUnavailable)));
    }

    #[test]
    fn a_queued_lock_is_binding_even_if_the_next_state_is_unlocked() {
        let owner = ":1.10";
        let path = OwnedObjectPath::try_from("/org/freedesktop/login1/session/c1").unwrap();
        let update = |sender, locked| {
            Message::signal(path.as_str(), PROPERTIES, "PropertiesChanged")
                .unwrap()
                .sender(sender)
                .unwrap()
                .build(&(
                    SESSION,
                    Fields::from([("LockedHint".into(), OwnedValue::from(locked))]),
                    Vec::<String>::new(),
                ))
                .unwrap()
        };
        assert_eq!(
            activity(owner, &path, "c1", &update(owner, true)),
            Err(Availability::SessionUnavailable)
        );
        assert_eq!(
            activity(owner, &path, "c1", &update(owner, false)),
            Ok(Change::Refresh)
        );
        assert_eq!(
            activity(owner, &path, "c1", &update(":1.11", true)),
            Ok(Change::Ignore)
        );
    }
}
