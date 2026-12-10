use super::{
    AuditLogin, Availability, Connection, Fields, MANAGER, OwnedObjectPath, fields, name_owner,
    property, reply, session_for_pid, session_user, string,
};
use rustix::process::geteuid;
use std::collections::HashMap;

const SYSTEMD: &str = "org.freedesktop.systemd1";
const ROOT: &str = "/org/freedesktop/systemd1";
const UNIT_MANAGER: &str = "org.freedesktop.systemd1.Manager";

#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) enum Membership {
    Unscoped,
    UserManager {
        id: Option<String>,
        audit: Option<u32>,
    },
    Login(OwnedObjectPath),
}

impl Membership {
    pub(super) fn login(&self) -> Option<&OwnedObjectPath> {
        if let Self::Login(p) = self {
            Some(p)
        } else {
            None
        }
    }

    pub(super) fn permits(&self, path: &OwnedObjectPath) -> bool {
        self.login().is_none_or(|found| found == path)
    }

    pub(super) fn continues(&self, original: &Self, path: &OwnedObjectPath) -> bool {
        match self {
            Self::Login(found) => found == path,
            Self::UserManager { .. } => original.login().is_none(),
            Self::Unscoped => matches!(original, Self::Unscoped),
        }
    }
}

pub(super) fn manager_class(f: &Fields) -> bool {
    matches!(string(f, "Class"), Some("manager" | "manager-early"))
}

pub(super) fn login_class(f: &Fields) -> bool {
    string(f, "Class").is_some_and(|class| !class.is_empty() && !manager_class(f))
}

pub(super) async fn verify_manager(
    bus: &Connection,
    owner: &str,
    fields: &Fields,
) -> Result<(), Availability> {
    ManagerUnit::lookup(bus, owner)
        .await?
        .registered_manager(fields)
        .map(|_| ())
}

struct ManagerUnit {
    uid: u32,
    user: OwnedObjectPath,
    owner: String,
    unit: OwnedObjectPath,
    leader: u32,
    audit: Option<u32>,
}

fn effective_uid(pid: u32) -> Option<u32> {
    std::fs::read_to_string(format!("/proc/{pid}/status"))
        .ok()?
        .lines()
        .find_map(|line| line.strip_prefix("Uid:"))?
        .split_whitespace()
        .nth(1)?
        .parse()
        .ok()
}

impl ManagerUnit {
    async fn lookup(bus: &Connection, login_owner: &str) -> Result<Self, Availability> {
        let uid = geteuid().as_raw();
        let user: OwnedObjectPath = reply(
            login_owner,
            bus.call_method(
                Some(login_owner),
                super::ROOT,
                Some(MANAGER),
                "GetUser",
                &uid,
            ),
        )
        .await?
        .body()
        .deserialize()
        .map_err(|_| Availability::SessionUnavailable)?;
        let service = String::try_from(
            property(
                bus,
                login_owner,
                &user,
                "org.freedesktop.login1.User",
                "Service",
            )
            .await?,
        )
        .map_err(|_| Availability::SessionUnavailable)?;
        let owner = name_owner(bus, SYSTEMD).await?;
        let unit: OwnedObjectPath = reply(
            &owner,
            bus.call_method(
                Some(owner.as_str()),
                ROOT,
                Some(UNIT_MANAGER),
                "GetUnit",
                &service,
            ),
        )
        .await?
        .body()
        .deserialize()
        .map_err(|_| Availability::SessionUnavailable)?;
        let leader = u32::try_from(
            property(
                bus,
                &owner,
                &unit,
                "org.freedesktop.systemd1.Service",
                "MainPID",
            )
            .await?,
        )
        .map_err(|_| Availability::SessionUnavailable)?;
        if leader == 0 || effective_uid(leader) != Some(uid) {
            return Err(Availability::SessionUnavailable);
        }
        let audit = AuditLogin::for_pid(leader, uid).map(|value| value.session);
        Ok(Self {
            uid,
            user,
            owner,
            unit,
            leader,
            audit,
        })
    }

    fn registered_manager(&self, f: &Fields) -> Result<Membership, Availability> {
        let (uid, user) = session_user(f)?;
        let leader = f.get("Leader").and_then(|v| u32::try_from(v).ok());
        if !manager_class(f) || uid != self.uid || user != self.user || leader != Some(self.leader)
        {
            return Err(Availability::SessionUnavailable);
        }
        Ok(Membership::UserManager {
            id: Some(
                string(f, "Id")
                    .ok_or(Availability::SessionUnavailable)?
                    .to_owned(),
            ),
            audit: f
                .get("Audit")
                .and_then(|v| u32::try_from(v).ok())
                .filter(|id| *id != u32::MAX)
                .or(self.audit),
        })
    }

    async fn owns(&self, bus: &Connection, pid: u32) -> bool {
        if pid == self.leader {
            return true;
        }
        if effective_uid(pid) != Some(self.uid) {
            return false;
        }
        let Ok(message) = reply(
            &self.owner,
            bus.call_method(
                Some(self.owner.as_str()),
                ROOT,
                Some(UNIT_MANAGER),
                "GetUnitByPID",
                &pid,
            ),
        )
        .await
        else {
            return false;
        };
        message
            .body()
            .deserialize::<OwnedObjectPath>()
            .ok()
            .as_ref()
            == Some(&self.unit)
    }
}

pub(super) async fn observe(
    bus: &Connection,
    login_owner: &str,
    pids: impl IntoIterator<Item = u32>,
) -> Result<Vec<(u32, Membership)>, Availability> {
    let mut result = Vec::new();
    let mut paths = HashMap::<OwnedObjectPath, Membership>::new();
    let mut service = None;
    for pid in pids {
        if result.iter().any(|(known, _)| *known == pid) {
            continue;
        }
        let path = session_for_pid(bus, login_owner, pid).await?;
        if let Some(cached) = path.as_ref().and_then(|path| paths.get(path)) {
            result.push((pid, cached.clone()));
            continue;
        }
        let mut reported = None;
        if let Some(path) = path.as_ref() {
            let f = fields(bus, login_owner, path).await?;
            if session_user(&f)?.0 != geteuid().as_raw() {
                return Err(Availability::SessionUnavailable);
            }
            if login_class(&f) {
                let membership = Membership::Login(path.clone());
                paths.insert(path.clone(), membership.clone());
                result.push((pid, membership));
                continue;
            }
            reported = Some(f);
        }
        // Resolve the authenticated per-user system service at most once per observation.
        // Older logind versions return NoSessionForPID even for its main process.
        if service.is_none() {
            service = Some(ManagerUnit::lookup(bus, login_owner).await);
        }
        let membership = match (reported, service.as_ref().unwrap()) {
            (Some(f), Ok(unit)) => unit.registered_manager(&f)?,
            (Some(_), Err(_)) => return Err(Availability::SessionUnavailable),
            (None, Ok(unit)) if unit.owns(bus, pid).await => Membership::UserManager {
                id: None,
                audit: unit.audit,
            },
            (None, _) => Membership::Unscoped,
        };
        if let Some(path) = path {
            paths.insert(path, membership.clone());
        }
        result.push((pid, membership));
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use zbus::zvariant::{OwnedValue, Value};

    #[test]
    #[ignore = "requires a running system bus with a logind user and systemd user manager"]
    fn reads_live_logind_user_service_and_its_systemd_main_pid() {
        futures_lite::future::block_on(async {
            let bus = zbus::connection::Builder::address("unix:path=/run/dbus/system_bus_socket")
                .unwrap()
                .build()
                .await
                .unwrap();
            let login = name_owner(&bus, super::super::LOGIN).await.unwrap();
            let uid = geteuid().as_raw();
            let unit = ManagerUnit::lookup(&bus, &login).await.unwrap();
            let reported_uid = property(
                &bus,
                &login,
                &unit.user,
                "org.freedesktop.login1.User",
                "UID",
            )
            .await
            .unwrap();
            assert_eq!(u32::try_from(reported_uid).unwrap(), uid);
            let from_pid: OwnedObjectPath = reply(
                &unit.owner,
                bus.call_method(
                    Some(unit.owner.as_str()),
                    ROOT,
                    Some(UNIT_MANAGER),
                    "GetUnitByPID",
                    &unit.leader,
                ),
            )
            .await
            .unwrap()
            .body()
            .deserialize()
            .unwrap();
            assert_eq!(from_pid, unit.unit);
            assert_eq!(effective_uid(unit.leader), Some(uid));
            if let Some(session) = session_for_pid(&bus, &login, unit.leader).await.unwrap() {
                let data = fields(&bus, &login, &session).await.unwrap();
                assert!(matches!(
                    unit.registered_manager(&data),
                    Ok(Membership::UserManager { .. })
                ));
            } else {
                assert!(unit.owns(&bus, unit.leader).await);
            }
        });
    }

    #[test]
    fn manager_and_early_manager_require_the_real_user_unit_leader_and_uid() {
        for (uid, class) in [(1000_u32, "manager"), (0, "manager-early")] {
            let user = OwnedObjectPath::try_from(format!("/user/u{uid}")).unwrap();
            let unit = ManagerUnit {
                uid,
                user: user.clone(),
                owner: ":1.1".into(),
                unit: OwnedObjectPath::try_from("/unit/u").unwrap(),
                leader: 55,
                audit: None,
            };
            // Properties.GetAll returns a{sv}; deserialize the wire response just as login1 does.
            let call = zbus::Message::method_call("/org/freedesktop/login1/session/m", "GetAll")
                .unwrap()
                .build(&"org.freedesktop.login1.Session")
                .unwrap();
            let make = |account, pid, profile| {
                let values = Fields::from([
                    (
                        "Class".into(),
                        Value::from(profile).try_into_owned().unwrap(),
                    ),
                    ("Id".into(), Value::from("M").try_into_owned().unwrap()),
                    (
                        "User".into(),
                        Value::from((account, user.clone()))
                            .try_into_owned()
                            .unwrap(),
                    ),
                    ("Leader".into(), OwnedValue::from(pid)),
                ]);
                zbus::Message::method_return(&call.header())
                    .unwrap()
                    .build(&values)
                    .unwrap()
                    .body()
                    .deserialize::<Fields>()
                    .unwrap()
            };
            assert_eq!(
                unit.registered_manager(&make(uid, 55_u32, class)),
                Ok(Membership::UserManager {
                    id: Some("M".into()),
                    audit: None
                })
            );
            assert_eq!(
                unit.registered_manager(&make(uid + 1, 55_u32, class)),
                Err(Availability::SessionUnavailable)
            );
            assert_eq!(
                unit.registered_manager(&make(uid, 56_u32, class)),
                Err(Availability::SessionUnavailable)
            );
            assert_eq!(
                unit.registered_manager(&make(uid, 55_u32, "user")),
                Err(Availability::SessionUnavailable)
            );
            let mut wrong_type = make(uid, 55_u32, class);
            wrong_type.insert("Leader".into(), Value::from("55").try_into_owned().unwrap());
            assert_eq!(
                unit.registered_manager(&wrong_type),
                Err(Availability::SessionUnavailable)
            );
            let mut wrong_user_object = make(uid, 55_u32, class);
            let other = OwnedObjectPath::try_from("/org/freedesktop/login1/user/_999").unwrap();
            wrong_user_object.insert(
                "User".into(),
                Value::from((uid, other)).try_into_owned().unwrap(),
            );
            assert_eq!(
                unit.registered_manager(&wrong_user_object),
                Err(Availability::SessionUnavailable)
            );
            let mut absent_class = make(uid, 55_u32, class);
            absent_class.remove("Class");
            assert!(!login_class(&absent_class));
            assert_eq!(
                unit.registered_manager(&absent_class),
                Err(Availability::SessionUnavailable)
            );
        }
    }
}
