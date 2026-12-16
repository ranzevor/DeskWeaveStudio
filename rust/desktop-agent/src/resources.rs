use std::collections::HashMap;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use deskweave_platform_api::{
    PlatformError, TrajectoryDocument, TrajectoryRef, TrajectoryVersion, format_utc_timestamp,
};
use serde::Deserialize;
use serde_json::{Map, Value, json};

use crate::protocol::{generate_session_id, is_hex, parse_strict_object, sha256_hex};

pub(crate) const MAX_CHUNK_BYTES: usize = 4 * 1024 * 1024;
pub(crate) const MAX_OBJECT_BYTES: usize = 32 * 1024 * 1024;
const MAX_RESERVED_BYTES: usize = 128 * 1024 * 1024;
const MAX_OBJECTS: usize = 32;
const MAX_PER_OWNER: usize = 8;
const RETENTION: Duration = Duration::from_secs(60);

#[derive(Clone, PartialEq, Eq)]
pub(crate) struct Owner {
    pub(crate) engine_pid: u32,
    pub(crate) session: String,
    pub(crate) workspace_id: String,
}

enum Phase {
    Uploading,
    Checking,
    Sealed(Value),
}

struct Entry {
    owner: Owner,
    length: usize,
    sha256: String,
    bytes: Arc<Vec<u8>>,
    expires: Instant,
    phase: Phase,
}

#[derive(Default)]
pub(crate) struct Resources {
    entries: Mutex<HashMap<String, Entry>>,
}

/// Keeps the checked allocation identifiable while parsing outside both locks.
pub(crate) struct Playback<'a> {
    store: &'a Resources,
    owner: &'a Owner,
    upload_id: String,
    bytes: Arc<Vec<u8>>,
}

fn missing() -> PlatformError {
    PlatformError::new("RESOURCE_NOT_FOUND", "未找到当前会话可用的封存轨迹。")
}

impl Playback<'_> {
    /// The coordinator already owns the lease lock. Only successful receipt
    /// publication transfers the recording from the upload pool to that segment.
    pub(crate) fn admit(
        self,
        publish: impl FnOnce() -> Result<(), PlatformError>,
    ) -> Result<(), PlatformError> {
        let mut entries = self.store.entries.lock().unwrap();
        if !entries.get(&self.upload_id).is_some_and(|item| {
            item.owner == *self.owner
                && matches!(item.phase, Phase::Sealed(_))
                && Arc::ptr_eq(&item.bytes, &self.bytes)
                && item.expires > Instant::now()
        }) {
            return Err(missing());
        }
        publish()?;
        entries.remove(&self.upload_id);
        Ok(())
    }
}

impl Resources {
    fn active(&self) -> MutexGuard<'_, HashMap<String, Entry>> {
        let mut entries = self.entries.lock().unwrap();
        let now = Instant::now();
        entries.retain(|_, item| item.expires > now);
        entries
    }

    pub(crate) fn expire(&self) {
        drop(self.active());
    }

    pub(crate) fn revoke(&self, owner: &Owner) {
        self.entries
            .lock()
            .unwrap()
            .retain(|_, item| item.owner != *owner);
    }

    pub(crate) fn prepare(
        &self,
        owner: &Owner,
        params: &Map<String, Value>,
    ) -> Result<Value, PlatformError> {
        let invalid = || PlatformError::invalid_argument("轨迹上传参数无效。");
        if params.len() != 4
            || params.get("mediaType").and_then(Value::as_str) != Some("application/json")
            || params.get("purpose").and_then(Value::as_str) != Some("trajectory")
        {
            return Err(invalid());
        }
        let length = params
            .get("length")
            .and_then(Value::as_f64)
            .filter(|n| n.fract() == 0.0 && (1.0..=MAX_OBJECT_BYTES as f64).contains(n))
            .map(|n| n as usize)
            .ok_or_else(invalid)?;
        let sha256 = params
            .get("sha256")
            .and_then(Value::as_str)
            .filter(|s| is_hex(s))
            .ok_or_else(invalid)?;

        let upload_id = new_id()?;
        let mut entries = self.active();
        if entries.len() >= MAX_OBJECTS
            || entries.values().filter(|e| e.owner == *owner).count() >= MAX_PER_OWNER
            || entries.values().map(|e| e.length).sum::<usize>() + length > MAX_RESERVED_BYTES
        {
            return Err(PlatformError::new("LIMIT_EXCEEDED", "轨迹暂存额度已用完。"));
        }
        if entries.contains_key(&upload_id) {
            return Err(PlatformError::new("INTERNAL_ERROR", "轨迹上传标识冲突。"));
        }
        // Reserve once so small chunks cannot grow the buffer beyond its declared quota.
        let mut bytes = Vec::new();
        bytes
            .try_reserve_exact(length)
            .map_err(|_| PlatformError::new("LIMIT_EXCEEDED", "无法分配轨迹暂存空间。"))?;
        entries.insert(
            upload_id.clone(),
            Entry {
                owner: owner.clone(),
                length,
                sha256: sha256.to_owned(),
                bytes: Arc::new(bytes),
                expires: Instant::now() + RETENTION,
                phase: Phase::Uploading,
            },
        );
        Ok(json!({"uploadId": upload_id, "maxChunkBytes": MAX_CHUNK_BYTES}))
    }

    pub(crate) fn append(
        &self,
        owner: &Owner,
        upload_id: &str,
        offset: usize,
        bytes: &[u8],
    ) -> Result<usize, PlatformError> {
        if !(1..=MAX_CHUNK_BYTES).contains(&bytes.len()) {
            return Err(PlatformError::invalid_argument("轨迹块大小无效。"));
        }
        let mut entries = self.active();
        let item = entries
            .get_mut(upload_id)
            .filter(|e| e.owner == *owner && matches!(e.phase, Phase::Uploading))
            .ok_or_else(denied)?;
        if offset != item.bytes.len() || bytes.len() > item.length - offset {
            return Err(PlatformError::new(
                "CONTENT_OFFSET_CONFLICT",
                "轨迹块偏移或长度与上传进度不符。",
            ));
        }
        let data = Arc::get_mut(&mut item.bytes).ok_or_else(denied)?;
        data.extend_from_slice(bytes);
        item.expires = Instant::now() + RETENTION;
        Ok(data.len())
    }

    pub(crate) fn playback<'a>(
        &'a self,
        owner: &'a Owner,
        reference: &TrajectoryRef,
        deadline: Instant,
    ) -> Result<(Playback<'a>, TrajectoryDocument), PlatformError> {
        let source = {
            let entries = self.active();
            let (id, item) = entries
                .iter()
                .find(|(_, entry)| {
                    entry.owner == *owner
                        && matches!(&entry.phase, Phase::Sealed(resource)
                    if resource["resourceId"] == reference.resource_id)
                })
                .ok_or_else(missing)?;
            if item.sha256 != reference.sha256 {
                return Err(PlatformError::new(
                    "CONTENT_HASH_MISMATCH",
                    "轨迹资源摘要不匹配。",
                ));
            }
            Playback {
                store: self,
                owner,
                upload_id: id.clone(),
                bytes: Arc::clone(&item.bytes),
            }
        };
        let document = decode(&source.bytes, &reference.sha256, deadline)?;
        Ok((source, document))
    }

    pub(crate) fn seal(
        &self,
        owner: &Owner,
        params: &Map<String, Value>,
        deadline: Instant,
    ) -> Result<Value, PlatformError> {
        let id = params
            .get("uploadId")
            .and_then(Value::as_str)
            .filter(|id| params.len() == 1 && (1..=256).contains(&id.chars().count()))
            .ok_or_else(|| PlatformError::invalid_argument("轨迹封存参数无效。"))?;
        let (bytes, sha256) = {
            let mut entries = self.active();
            check_time(deadline)?;
            let item = entries
                .get_mut(id)
                .filter(|e| e.owner == *owner)
                .ok_or_else(denied)?;
            match &item.phase {
                Phase::Sealed(result) => return Ok(result.clone()),
                Phase::Checking => {
                    return Err(PlatformError::new("DESKTOP_BUSY", "正在校验此轨迹。")
                        .with_retry("afterQuery"));
                }
                Phase::Uploading => {}
            }
            if item.bytes.len() != item.length {
                return Err(PlatformError::new(
                    "CONTENT_INCOMPLETE",
                    "轨迹尚未完整接收。",
                ));
            }
            item.phase = Phase::Checking;
            (Arc::clone(&item.bytes), item.sha256.clone())
        };

        // Validation holds no store lock. Only the same still-live allocation may publish.
        let checked = decode(&bytes, &sha256, deadline)
            .and_then(|document| {
                document.validate().map_err(|error| match error.code {
                    "SCHEMA_UNSUPPORTED" => error,
                    _ => PlatformError::new("INVALID_CONTENT", error.message),
                })
            })
            .and_then(|()| descriptor(bytes.len(), &sha256));
        self.publish(owner, id, &bytes, checked, deadline)
    }

    fn publish(
        &self,
        owner: &Owner,
        id: &str,
        bytes: &Arc<Vec<u8>>,
        checked: Result<Value, PlatformError>,
        deadline: Instant,
    ) -> Result<Value, PlatformError> {
        let mut entries = self.active();
        let item = entries
            .get_mut(id)
            .filter(|e| {
                e.owner == *owner
                    && matches!(e.phase, Phase::Checking)
                    && Arc::ptr_eq(&e.bytes, bytes)
            })
            .ok_or_else(denied)?;
        match check_time(deadline).and(checked) {
            Ok(value) => {
                item.expires = Instant::now() + RETENTION;
                item.phase = Phase::Sealed(value.clone());
                Ok(value)
            }
            Err(error) => {
                entries.remove(id);
                Err(error)
            }
        }
    }
}

fn denied() -> PlatformError {
    PlatformError::new("RESOURCE_DENIED", "轨迹上传不可用。")
}

fn new_id() -> Result<String, PlatformError> {
    generate_session_id()
        .map_err(|_| PlatformError::new("INTERNAL_ERROR", "无法生成轨迹资源标识。"))
}

fn check_time(deadline: Instant) -> Result<(), PlatformError> {
    if Instant::now() >= deadline {
        return Err(PlatformError::new("DEADLINE_EXCEEDED", "轨迹校验已超时。"));
    }
    Ok(())
}

fn decode(
    bytes: &[u8],
    sha256: &str,
    deadline: Instant,
) -> Result<TrajectoryDocument, PlatformError> {
    check_time(deadline)?;
    if sha256_hex(bytes) != sha256 {
        return Err(PlatformError::new(
            "CONTENT_HASH_MISMATCH",
            "轨迹摘要不匹配。",
        ));
    }
    check_time(deadline)?;
    let mut object = parse_strict_object(bytes)
        .map_err(|_| PlatformError::invalid_argument("轨迹必须是严格的 UTF-8 JSON 对象。"))?;
    check_time(deadline)?;
    if let Some(version @ Value::String(_)) = object.get("formatVersion")
        && TrajectoryVersion::deserialize(version).is_err()
    {
        return Err(PlatformError::schema_unsupported("轨迹格式版本不受支持。"));
    }
    // Serde also accepts positional structs and externally tagged unit enums.
    // The wire schema requires object fields, scalar enums and named arrays.
    if !normalize_fields(&mut object) {
        return Err(PlatformError::new("INVALID_CONTENT", "轨迹字段结构无效。"));
    }
    let document: TrajectoryDocument = serde_json::from_value(Value::Object(object))
        .map_err(|_| PlatformError::new("INVALID_CONTENT", "轨迹结构无效。"))?;
    check_time(deadline)?;
    Ok(document)
}

fn normalize_fields(object: &mut Map<String, Value>) -> bool {
    object
        .iter_mut()
        .all(|(field, value)| match (field.as_str(), value) {
            ("events" | "displays", Value::Array(items)) => items
                .iter_mut()
                .all(|item| item.as_object_mut().is_some_and(normalize_fields)),
            ("displayIds" | "outputNames" | "pixelToNative", Value::Array(_)) => true,
            (
                "source" | "topology" | "inputProfile" | "initialPointer" | "virtualBounds"
                | "bounds" | "pixelSize" | "layoutBounds",
                Value::Object(nested),
            ) => normalize_fields(nested),
            (_, Value::Object(_) | Value::Array(_)) => false,
            // JSON Schema accepts 2.0 or 2e0 in integer fields. Normalize only this
            // bounded validation tree; the sealed bytes and their digest stay intact.
            (_, Value::Number(number)) if number.is_f64() => {
                if let Some(n) = number.as_f64().filter(|n| n.fract() == 0.0) {
                    *number = (n as i64).into();
                }
                true
            }
            _ => true,
        })
}

fn descriptor(length: usize, sha256: &str) -> Result<Value, PlatformError> {
    let expires = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()
        .and_then(|now| now.checked_add(RETENTION))
        .and_then(|end| i64::try_from(end.as_secs()).ok())
        .ok_or_else(|| PlatformError::new("INTERNAL_ERROR", "无法计算轨迹有效期。"))?;
    Ok(json!({
        "resourceId": new_id()?,
        "mediaType": "application/json",
        "length": length,
        "sha256": sha256,
        "expiresAt": format_utc_timestamp(expires),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE: &[u8] = br#"{"formatVersion":"1.1","coordinateMode":"event","events":[{"atUs":0,"kind":"text","text":"sample"}]}"#;

    fn owner() -> Owner {
        Owner {
            engine_pid: 1,
            session: "first".into(),
            workspace_id: "test".into(),
        }
    }

    fn prepare(store: &Resources, owner: &Owner, data: &[u8]) -> String {
        let params = json!({
            "mediaType": "application/json",
            "purpose": "trajectory",
            "sha256": sha256_hex(data),
            "length": data.len(),
        });
        let result = store.prepare(owner, params.as_object().unwrap()).unwrap();
        assert_eq!(result["maxChunkBytes"], MAX_CHUNK_BYTES);
        result["uploadId"].as_str().unwrap().to_owned()
    }

    #[test]
    fn only_the_original_live_seal_can_be_transferred_to_a_segment() {
        let store = Resources::default();
        let who = owner();
        let id = prepare(&store, &who, SAMPLE);
        store.append(&who, &id, 0, SAMPLE).unwrap();
        let deadline = Instant::now() + RETENTION;
        let params = json!({"uploadId": id});
        let descriptor = store
            .seal(&who, params.as_object().unwrap(), deadline)
            .unwrap();
        let reference = TrajectoryRef {
            resource_id: descriptor["resourceId"].as_str().unwrap().to_owned(),
            sha256: sha256_hex(SAMPLE),
        };
        let other = Owner {
            session: "different".into(),
            ..who.clone()
        };
        assert!(matches!(
            store.playback(&other, &reference, deadline),
            Err(error) if error.code == "RESOURCE_NOT_FOUND"
        ));
        let wrong = TrajectoryRef {
            sha256: "0".repeat(64),
            ..reference.clone()
        };
        assert!(matches!(
            store.playback(&who, &wrong, deadline),
            Err(error) if error.code == "CONTENT_HASH_MISMATCH"
        ));

        let read = || store.playback(&who, &reference, deadline).unwrap().0;
        assert_eq!(
            read()
                .admit(|| Err(PlatformError::new("LIMIT_EXCEEDED", "full")))
                .unwrap_err()
                .code,
            "LIMIT_EXCEEDED"
        );
        let (expired, revoked) = (read(), read());
        store.entries.lock().unwrap().get_mut(&id).unwrap().expires = Instant::now();
        assert_eq!(
            expired
                .admit(|| panic!("expired seal admitted"))
                .unwrap_err()
                .code,
            "RESOURCE_NOT_FOUND"
        );
        store.revoke(&who);
        assert_eq!(
            revoked
                .admit(|| panic!("revoked seal admitted"))
                .unwrap_err()
                .code,
            "RESOURCE_NOT_FOUND"
        );
    }

    #[test]
    fn blocks_and_immutable_seals_belong_to_one_live_owner() {
        let store = Resources::default();
        let owner = owner();
        let id = prepare(&store, &owner, SAMPLE);
        let params = json!({"uploadId": id});
        let seal =
            |who: &Owner| store.seal(who, params.as_object().unwrap(), Instant::now() + RETENTION);
        for peer in [
            Owner {
                engine_pid: 2,
                ..owner.clone()
            },
            Owner {
                session: "second".into(),
                ..owner.clone()
            },
            Owner {
                workspace_id: "other".into(),
                ..owner.clone()
            },
        ] {
            assert_eq!(
                store.append(&peer, &id, 0, SAMPLE).unwrap_err().code,
                "RESOURCE_DENIED"
            );
            assert_eq!(seal(&peer).unwrap_err().code, "RESOURCE_DENIED");
        }
        assert_eq!(store.append(&owner, &id, 0, &SAMPLE[..1]), Ok(1));
        assert_eq!(
            store.append(&owner, &id, 1, SAMPLE).unwrap_err().code,
            "CONTENT_OFFSET_CONFLICT"
        );
        assert_eq!(seal(&owner).unwrap_err().code, "CONTENT_INCOMPLETE");
        assert_eq!(store.append(&owner, &id, 1, &SAMPLE[1..]), Ok(SAMPLE.len()));
        let result = seal(&owner).unwrap();
        assert_ne!(result["resourceId"], id);
        assert_eq!(result["sha256"], sha256_hex(SAMPLE));
        assert_eq!(seal(&owner).unwrap(), result);
        assert_eq!(
            store.append(&owner, &id, 0, SAMPLE).unwrap_err().code,
            "RESOURCE_DENIED"
        );
        store.entries.lock().unwrap().get_mut(&id).unwrap().expires = Instant::now();
        store.expire();
        assert!(store.entries.lock().unwrap().is_empty());
        assert_eq!(seal(&owner).unwrap_err().code, "RESOURCE_DENIED");
    }

    #[test]
    fn declared_length_accepts_only_integral_json_numbers_in_range() {
        let store = Resources::default();
        let who = owner();
        let mut params = json!({
            "purpose":"trajectory","mediaType":"application/json","sha256":sha256_hex(SAMPLE),
            "length":64.0,
        });
        store.prepare(&who, params.as_object().unwrap()).unwrap();
        for n in [
            json!(true),
            json!(1.5),
            json!(0),
            json!(MAX_OBJECT_BYTES + 1),
        ] {
            params["length"] = n;
            assert_eq!(
                store
                    .prepare(&who, params.as_object().unwrap())
                    .unwrap_err()
                    .code,
                "INVALID_ARGUMENT"
            );
        }
    }

    #[test]
    fn invalid_seals_drop_the_upload() {
        let store = Resources::default();
        let who = owner();
        let duplicate = r#"{"formatVersion":"1.1","formatVersion":"1.1"}"#;
        let unpaired = r#"{"formatVersion":"1.1","coordinateMode":"event","events":[{"atUs":0,"kind":"key.down","key":"A"}]}"#;
        let non_scalar = r#"{"formatVersion":{"1.1":null},"coordinateMode":"event","events":[{"atUs":0,"kind":"text","text":"sample"}]}"#;
        let fractional_time = r#"{"formatVersion":"1.1","coordinateMode":"event","events":[{"atUs":2.5,"kind":"text","text":"ok"}]}"#;
        for (payload, code) in [
            (fractional_time, "INVALID_CONTENT"),
            (duplicate, "INVALID_ARGUMENT"),
            (unpaired, "INVALID_CONTENT"),
            (non_scalar, "INVALID_CONTENT"),
        ] {
            let id = prepare(&store, &who, payload.as_bytes());
            store.append(&who, &id, 0, payload.as_bytes()).unwrap();
            let params = json!({"uploadId": id});
            let error = store
                .seal(
                    &who,
                    params.as_object().unwrap(),
                    Instant::now() + RETENTION,
                )
                .unwrap_err();
            assert_eq!(error.code, code);
            assert!(store.entries.lock().unwrap().is_empty());
        }
    }

    #[test]
    fn verification_cannot_republish_a_revoked_expired_or_timed_out_upload() {
        let store = Resources::default();
        let who = owner();
        for reason in ["revoke", "expire", "timeout"] {
            let id = prepare(&store, &who, SAMPLE);
            store.append(&who, &id, 0, SAMPLE).unwrap();
            let bytes = {
                let mut entries = store.entries.lock().unwrap();
                let item = entries.get_mut(&id).unwrap();
                item.phase = Phase::Checking;
                Arc::clone(&item.bytes)
            };
            let mut deadline = Instant::now() + RETENTION;
            match reason {
                "revoke" => store.revoke(&who),
                "expire" => {
                    store.entries.lock().unwrap().get_mut(&id).unwrap().expires = Instant::now()
                }
                _ => deadline = Instant::now(),
            }
            let checked = descriptor(bytes.len(), &sha256_hex(&bytes));
            assert!(store.publish(&who, &id, &bytes, checked, deadline).is_err());
            assert!(store.entries.lock().unwrap().is_empty());
        }
    }
}
