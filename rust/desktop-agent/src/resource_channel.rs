use std::collections::HashMap;
use std::io::{self, Read};
use std::sync::atomic::AtomicUsize;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::json;

use crate::native::{DeadlineIo, SessionStream, StopSignal};
use crate::protocol::{ResourceChunk, write_frame};
use crate::resources::{MAX_CHUNK_BYTES, Owner, Resources};

#[derive(Default)]
pub(crate) struct ResourceHub {
    sessions: Mutex<HashMap<String, (Owner, StopSignal)>>,
    pub(crate) store: Resources,
    pub(crate) sealing: Arc<AtomicUsize>,
}

#[derive(Clone)]
pub(crate) struct ResourceAccess {
    pub(crate) hub: Arc<ResourceHub>,
    pub(crate) owner: Owner,
}

// Only the control reader owns the registration. A sealing worker cannot keep it alive.
pub(crate) struct Registration(pub(crate) ResourceAccess);

impl Drop for Registration {
    fn drop(&mut self) {
        let ResourceAccess { hub, owner } = &self.0;
        if let Some((_, stop)) = hub.sessions.lock().unwrap().remove(&owner.session) {
            stop.trigger();
        }
        hub.store.revoke(owner);
    }
}

impl ResourceHub {
    pub(crate) fn register(
        self: &Arc<Self>,
        owner: Owner,
        stop: &StopSignal,
    ) -> io::Result<Registration> {
        let mut sessions = self.sessions.lock().unwrap();
        if sessions.contains_key(&owner.session) {
            return Err(io::ErrorKind::AlreadyExists.into());
        }
        sessions.insert(owner.session.clone(), (owner.clone(), stop.clone()));
        Ok(Registration(ResourceAccess {
            hub: Arc::clone(self),
            owner,
        }))
    }

    // The frame has already been signed by the Engine and checked against the OS peer.
    pub(crate) fn authorize_chunk(
        &self,
        engine_pid: u32,
        workspace_id: &str,
        chunk: &ResourceChunk,
    ) -> Option<(Owner, StopSignal)> {
        if !(1..=MAX_CHUNK_BYTES).contains(&chunk.length)
            || chunk.offset > crate::resources::MAX_OBJECT_BYTES - chunk.length
            || chunk.upload_id.len() != 32
            || !chunk
                .upload_id
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        {
            return None;
        }
        self.sessions
            .lock()
            .unwrap()
            .get(&chunk.session)
            .filter(|(owner, stop)| {
                owner.engine_pid == engine_pid
                    && owner.workspace_id == workspace_id
                    && !stop.is_triggered()
            })
            .cloned()
    }

    pub(crate) fn receive_chunk<S: SessionStream>(
        &self,
        stream: &mut S,
        chunk: &ResourceChunk,
        owner: &Owner,
        stop: &StopSignal,
        timeout: Duration,
    ) -> io::Result<()> {
        let deadline = Instant::now() + timeout;
        let mut io = DeadlineIo::new(stream, Some(deadline), stop);
        let mut data = vec![0; chunk.length];
        io.read_exact(&mut data)?;
        if stop.is_triggered() || Instant::now() >= deadline {
            return Err(io::ErrorKind::TimedOut.into());
        }
        let response = match self
            .store
            .append(owner, &chunk.upload_id, chunk.offset, &data)
        {
            Ok(offset) => json!({
                "kind": "agent.resource.written", "uploadId": chunk.upload_id, "offset": offset,
            }),
            Err(error) => json!({
                "kind": "agent.resource.error", "code": error.code, "message": error.message,
                "retry": error.retry,
            }),
        };
        write_frame(&mut io, &response)
    }
}
