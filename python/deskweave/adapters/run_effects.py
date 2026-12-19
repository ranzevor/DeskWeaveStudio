"""Durable input intent and the effect projection at each run data version."""

from __future__ import annotations

from dataclasses import dataclass

from deskweave.adapters.run_leases import InputStore
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps, loads

_MAX_VERSION = 9_007_199_254_740_991


def conflict():
    return DeskWeaveError("REQUEST_CONFLICT", "输入段标识已用于其他租约或参数。")


@dataclass(frozen=True, slots=True)
class Effect:
    segment_id: str
    run_id: str
    agent_epoch: str
    lease_id: str
    generation: int
    payload_hash: str
    state: str
    agent_receipt: str | None

    def check(self, params):
        if params["payloadHash"] != self.payload_hash or (
            "leaseId" in params
            and (params["leaseId"], params["generation"]) != (self.lease_id, self.generation)
        ):
            raise conflict()

    def status_params(self):
        return {
            "segmentId": self.segment_id,
            "payloadHash": self.payload_hash,
            "leaseId": self.lease_id,
            "generation": self.generation,
        }

    def receipt(self):
        if self.agent_receipt is None:
            return None
        return loads(self.agent_receipt)


def _read(db, segment_id):
    row = db.execute(
        "SELECT segment_id,run_id,agent_epoch,lease_id,generation,payload_hash,state,"
        "agent_receipt FROM effect_intent WHERE segment_id=?",
        (segment_id,),
    ).fetchone()
    return Effect(*row) if row else None


def _advance(db, run_id):
    row = db.execute(
        "UPDATE run SET data_version=data_version+1 WHERE id=? AND data_version<? "
        "RETURNING data_version",
        (run_id, _MAX_VERSION),
    ).fetchone()
    if row is None:
        raise DeskWeaveError("LIMIT_EXCEEDED", "运行数据版本无法继续增加。")
    return row[0]


def _publish(db, segment_id, version, state, *, initial=False):
    if not initial:
        updated = db.execute(
            "UPDATE run_effect_version SET valid_until=? "
            "WHERE segment_id=? AND valid_until IS NULL",
            (version, segment_id),
        )
        if updated.rowcount != 1:
            raise DeskWeaveError("STORAGE_CORRUPT", "输入段的当前视图缺失。")
    db.execute(
        "INSERT INTO run_effect_version(segment_id,version,state) VALUES(?,?,?)",
        (segment_id, version, state),
    )


def end_effects(db, run_id, version):
    """A terminal run cannot certify the effect of an unconfirmed input."""
    changed = db.execute(
        "UPDATE run_effect_version SET valid_until=? WHERE valid_until IS NULL AND segment_id IN "
        "(SELECT segment_id FROM effect_intent WHERE run_id=? AND state='in_flight')",
        (version, run_id),
    ).rowcount
    expected = db.execute(
        "INSERT INTO run_effect_version(segment_id,version,state) "
        "SELECT segment_id,?,'uncertain' FROM effect_intent WHERE run_id=? AND state='in_flight'",
        (version, run_id),
    ).rowcount
    if changed != expected:
        raise DeskWeaveError("STORAGE_CORRUPT", "待核对输入段的历史视图不完整。")
    if changed:
        db.execute(
            "UPDATE effect_intent SET state='uncertain' WHERE run_id=? AND state='in_flight'",
            (run_id,),
        )
    return bool(changed)


class RunEffectStore(InputStore):
    """No operation, target token, input text or live pause capability is stored."""

    def __init__(self, workspace, on_version):
        super().__init__(workspace)
        self.on_version = on_version

    def _resync(self, db, run_id):
        row = db.execute("SELECT data_version FROM run WHERE id=?", (run_id,)).fetchone()
        if row is not None:
            self.on_version(run_id, row[0])
            return row[0]
        return None

    def lookup(self, segment_id, budget):
        with self._transaction(budget) as db:
            return _read(db, segment_id)

    def interrupted(self, epoch, budget, *, limit):
        """Prefer recent receipts, which are least likely to have left Agent history."""
        with self._transaction(budget) as db:
            return [
                Effect(*row)
                for row in db.execute(
                    "SELECT e.segment_id,e.run_id,e.agent_epoch,e.lease_id,e.generation,"
                    "e.payload_hash,e.state,e.agent_receipt FROM effect_intent e "
                    "JOIN run r ON r.id=e.run_id WHERE r.state='interrupted' "
                    "AND e.agent_epoch=? AND e.state='uncertain' AND (e.agent_receipt IS NULL "
                    "OR CASE WHEN json_valid(e.agent_receipt) THEN "
                    "json_extract(e.agent_receipt,'$.cleanup') IN ('pending','failed') END) "
                    "ORDER BY e.sequence DESC LIMIT ?",
                    (epoch, limit),
                )
            ]

    def reserve(self, params, epoch, run_id, budget):
        """The intent must commit before the segment can enter the send queue."""
        segment = params["segmentId"]
        lease = params["leaseId"]
        generation = params["generation"]
        prepared = None

        def reconcile(db):
            if prepared is not None and self._resync(db, run_id) == version:
                # This invocation has not yet entered the transport. Only the
                # registration from this exact transaction may be withdrawn.
                _, updated = self.settle(prepared, "not_sent", None)
                self.on_version(run_id, updated)

        with self._transaction(budget, recover=reconcile) as db:
            prior = _read(db, segment)
            if prior is not None:
                prior.check(params)
                if prior.agent_epoch != epoch or run_id is not None and prior.run_id != run_id:
                    raise conflict()
                if prior.state != "not_sent" or run_id is None:
                    return prior, None

            if run_id is None:
                # A managed grant may be between registration, delivery and
                # shutdown. It cannot fall through to the standalone transport.
                if db.execute(
                    "SELECT 1 FROM run_input_lease WHERE agent_epoch=? AND lease_id=?",
                    (epoch, lease),
                ).fetchone():
                    raise DeskWeaveError("RESOURCE_DENIED", "输入段未绑定到可用的运行租约。")
                return None, None

            if not db.execute(
                "SELECT 1 FROM run_input_lease l JOIN run r ON r.id=l.run_id "
                "WHERE l.run_id=? AND l.agent_epoch=? AND l.lease_id=? AND l.generation=? "
                "AND l.cleanup='pending' AND r.state='running'",
                (run_id, epoch, lease, generation),
            ).fetchone():
                raise DeskWeaveError("RESOURCE_DENIED", "当前运行或输入租约不可用。")

            if prior is None:
                node = params["operation"]["id"]
                db.execute(
                    "INSERT INTO effect_intent(segment_id,run_id,agent_epoch,lease_id,generation,"
                    "payload_hash,node_id,attempt,state) "
                    "SELECT ?,?,?,?,?,?,?,COALESCE(MAX(attempt),0)+1,'in_flight' "
                    "FROM effect_intent WHERE run_id=? AND node_id=?",
                    (
                        segment,
                        run_id,
                        epoch,
                        lease,
                        generation,
                        params["payloadHash"],
                        node,
                        run_id,
                        node,
                    ),
                )
            else:
                db.execute(
                    "UPDATE effect_intent SET state='in_flight' WHERE segment_id=?", (segment,)
                )
            version = _advance(db, run_id)
            _publish(db, segment, version, "in_flight", initial=prior is None)
            prepared = _read(db, segment)
            return prepared, version

    def finish_released(self, run_id):
        # A new lease can already be active when the scheduler drains this
        # notification. Only touch rows without a matching live association.
        with self._transaction(recover=lambda db: self._resync(db, run_id)) as db:
            rows = db.execute(
                "SELECT e.segment_id FROM effect_intent e "
                "WHERE e.run_id=? AND e.state='in_flight' AND NOT EXISTS ("
                "SELECT 1 FROM run_input_lease l WHERE l.run_id=e.run_id "
                "AND l.agent_epoch=e.agent_epoch AND l.lease_id=e.lease_id "
                "AND l.generation=e.generation AND l.cleanup='pending')",
                (run_id,),
            ).fetchall()
            if not rows:
                return None
            version = _advance(db, run_id)
            for (segment,) in rows:
                _publish(db, segment, version, "uncertain")
                db.execute(
                    "UPDATE effect_intent SET state='uncertain' WHERE segment_id=?", (segment,)
                )
            return version

    def settle(self, effect, state, receipt, budget=None):
        """A late transport failure or stale live sample never replaces a final receipt."""
        segment = effect.segment_id
        with self._transaction(budget, recover=lambda db: self._resync(db, effect.run_id)) as db:
            current = _read(db, segment)
            if (
                current is None
                or current.run_id != effect.run_id
                or current.agent_epoch != effect.agent_epoch
            ):
                raise DeskWeaveError("STORAGE_CORRUPT", "输入段的原运行或 Agent 关联缺失。")
            current.check(effect.status_params())
            if current.state in {"sent", "rejected", "not_sent", "verified"}:
                return current, None
            if current.agent_receipt is not None:
                # Release retries can move failed cleanup back to pending.
                # A confirmed cleanup outcome remains final.
                if (
                    state != "uncertain"
                    or receipt is None
                    or current.receipt()["cleanup"] not in {"pending", "failed"}
                ):
                    return current, None
            if state == "in_flight":
                # Even an already in-flight row may outlive the lease while a
                # paused/running reply is in transit.
                active = db.execute(
                    "SELECT 1 FROM run r JOIN run_input_lease l ON l.run_id=r.id "
                    "WHERE r.id=? AND r.state IN ('running','pausing','paused') "
                    "AND l.agent_epoch=? AND l.lease_id=? AND l.generation=? "
                    "AND l.cleanup='pending'",
                    (current.run_id, current.agent_epoch, current.lease_id, current.generation),
                ).fetchone()
                if active is None:
                    state = "uncertain"
                elif current.state == "in_flight" or effect.state != "uncertain":
                    return current, None
            encoded = dumps(receipt).decode() if receipt is not None else None
            if current.state == state and encoded == current.agent_receipt:
                return current, None
            db.execute(
                "UPDATE effect_intent SET state=?,agent_receipt=? WHERE segment_id=?",
                (state, encoded, segment),
            )
            version = None
            if current.state != state:
                version = _advance(db, current.run_id)
                _publish(db, segment, version, state)
            return _read(db, segment), version
