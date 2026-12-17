"""Atomic admission, lease and segment checkpoints for a single desktop action."""

from __future__ import annotations

import uuid

from deskweave.adapters import input_records as inputs
from deskweave.adapters import operation_records as records
from deskweave.adapters.backup_operations import OperationStore, _Change, _event, _select
from deskweave.adapters.receipts import find_receipt
from deskweave.adapters.workspace import utc_time
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps


def _require_local(session):
    session.revalidate()
    if not session.local or "desktop.input" not in session.permissions:
        raise DeskWeaveError("ACCESS_DENIED", "当前授权不允许访问此输入作业。")


def _require_asset(session, trajectory):
    if trajectory and "asset.read" not in session.permissions:
        raise DeskWeaveError("ACCESS_DENIED", "当前授权不允许访问此轨迹作业。")


class InputStore(OperationStore):
    method = records.SUBMIT
    isolate_writes = True

    def _change(self):
        return _InputChange(self)

    def _authorize(self, row, session):
        _require_local(session)
        if (
            session.client_id != row["owner_client_id"]
            or session.client_id != row["authorization_ref"]
            or session.authorization_version != row["authorization_version"]
        ):
            raise DeskWeaveError("ACCESS_DENIED", "当前授权不能读取此输入作业。")
        _require_asset(session, self.point(row)["assetVersion"] is not None)

    def point(self, row):
        return inputs.read_point(row, self.workspace._read_object, self.workspace.check_deadline)

    def snapshot(self, row):
        return inputs.snapshot(row, self.workspace._read_object, self.workspace.check_deadline)

    def _receipt(self, db, session, receipt):
        row = self.read(db, receipt["subject_id"], session)
        check, read = self.workspace.check_deadline, self.workspace._read_object
        if (
            receipt["method"] == records.SUBMIT
            and receipt["result"] == dumps(inputs.PENDING).decode()
        ):
            # request.status routes by a prior read. A grant or a refusal may
            # have committed between that lookup and this transaction.
            latest = find_receipt(db, session.client_id, receipt["request_id"])
            if latest is None or dict(receipt, result=latest["result"]) != dict(latest):
                raise records.corrupt()
            receipt = latest
        point = self.point(row)
        states = records.check_events(db, row, read, check, inputs.follows)
        final = inputs.snapshot(row, read, check, point)
        return row, inputs.validate_receipt(receipt, row, check, point, states, final)

    def replay(self, db, session, request_id, method, payload_hash):
        value = super().replay(db, session, request_id, method, payload_hash)
        if method == records.SUBMIT and value is not None:
            if value == inputs.PENDING:
                raise DeskWeaveError("EFFECT_UNCERTAIN", "输入准入尚未核实。", retry="afterQuery")
            if not value["accepted"]:
                error = inputs.failure(value["code"])
                raise DeskWeaveError(error["code"], error["message"], retry=error["retry"])
        return value

    def status(self, session, receipt):
        response = super().status(session, receipt)
        if response["result"] == inputs.PENDING:
            response.update(state="uncertain", result=None)
        return response

    def uncertain(self):
        with self.workspace.transaction() as db:
            return [
                row[0]
                for row in db.execute(
                    "SELECT id FROM operation WHERE method=? AND state='uncertain'", (self.method,)
                )
            ]


class _InputChange(_Change):
    def __init__(self, store):
        super().__init__(store)
        self._admission = None

    def confirmed(self, db):
        row = self._admission
        return super().confirmed(db) and (
            row is None or find_receipt(db, row["client_id"], row["request_id"]) == row
        )

    def create(
        self,
        session,
        request_id,
        params_hash,
        *,
        intent_id,
        action,
        agent_epoch,
        asset_version=None,
        asset_hash=None,
    ):
        _require_local(session)
        _require_asset(session, action == "input.trajectory")
        if not inputs.identifier(intent_id) or not inputs.identifier(request_id):
            raise DeskWeaveError("INVALID_ARGUMENT", "输入意图或请求标识无效。")
        if (
            self.db.execute(
                "SELECT 1 FROM operation WHERE owner_client_id=? AND intent_id=?",
                (session.client_id, intent_id),
            ).fetchone()
            or find_receipt(self.db, session.client_id, request_id) is not None
        ):
            raise DeskWeaveError("REQUEST_CONFLICT", "输入意图或请求标识已被使用。")
        identity, now = uuid.uuid4().hex, utc_time()
        row = {
            "id": identity,
            "method": records.SUBMIT,
            "workspace_id": self.workspace.id,
            "owner_client_id": session.client_id,
            "authorization_ref": session.client_id,
            "authorization_version": session.authorization_version,
            "params_hash": params_hash,
            "run_id": uuid.uuid4().hex,
            "intent_id": intent_id,
            "segment_id": uuid.uuid4().hex,
            "asset_version": asset_version,
            "state": "queued",
            "effect_stage": "queued",
            "created_at": now,
        }
        point = {
            **inputs.binding(row),
            "requestId": request_id,
            "action": action,
            "assetVersion": asset_version,
            "assetHash": asset_hash,
            "agentEpoch": agent_epoch,
            "leaseId": None,
            "generation": None,
            "payloadHash": None,
            "notSent": False,
            "receipt": None,
            "cleanup": "notRequired",
        }
        inputs.check_asset(self.db, row, point, admitting=True)
        row["checkpoint_hash"] = self.workspace._put_object(point)
        self.store.point(row)
        self.db.execute(
            "INSERT INTO operation(id,method,workspace_id,owner_client_id,authorization_ref,"
            "authorization_version,params_hash,run_id,intent_id,segment_id,asset_version,state,"
            "state_version,effect_stage,checkpoint_hash,created_at) "
            "VALUES(:id,:method,:workspace_id,:owner_client_id,:authorization_ref,"
            ":authorization_version,:params_hash,:run_id,:intent_id,:segment_id,:asset_version,"
            ":state,1,:effect_stage,:checkpoint_hash,:created_at)",
            row,
        )
        row = dict(_select(self.db, identity))
        self._event(row, now)
        self.receipt(row, request_id, records.SUBMIT, params_hash, inputs.PENDING)
        return row

    def _confirm_admission(self, row, point, error):
        # A refused grant must not turn an already issued acceptance into a refusal.
        request_id, owner = point["requestId"], row["owner_client_id"]
        original = find_receipt(self.db, owner, request_id)
        if (
            original is None
            or original["method"] != records.SUBMIT
            or original["payload_hash"] != row["params_hash"]
        ):
            raise records.corrupt()
        prior = records.read_receipt(original, row, self.workspace.check_deadline)
        accepted = inputs.accepted(row["id"])
        if prior == accepted and prior["accepted"] is True:
            return
        if prior != inputs.PENDING or prior["pending"] is not True:
            raise records.corrupt()
        value = accepted if error is None else inputs.refusal(error)
        if error is None and row["effect_stage"] != "leased":
            raise records.corrupt()
        changed = self.db.execute(
            "UPDATE command_receipt SET result=? WHERE client_id=? AND request_id=? "
            "AND subject_id=? AND result=?",
            (dumps(value).decode(), owner, request_id, row["id"], original["result"]),
        )
        if changed.rowcount != 1:
            raise records.corrupt()
        self._admission = find_receipt(self.db, owner, request_id)
        if self.command == original:
            self.command = self._admission

    def _released(self, row, point):
        # Recovery can confirm release while the original effect stays uncertain.
        # This is a checkpoint refinement, not another operation.state.changed.
        current = dict(row, checkpoint_hash=self.workspace._put_object(point))
        self.store.snapshot(current)
        changed = self.db.execute(
            "UPDATE operation SET checkpoint_hash=? WHERE id=? AND state_version=? "
            "AND checkpoint_hash=? AND method='input.submit' AND state='uncertain'",
            (current["checkpoint_hash"], row["id"], row["state_version"], row["checkpoint_hash"]),
        )
        if changed.rowcount != 1:
            raise DeskWeaveError("REVISION_CONFLICT", "作业检查点已变化。")
        self.operation = current
        self.event = _event(self.db, row["id"], row["state_version"])
        return current

    def move(
        self,
        row,
        state,
        *,
        stage=None,
        lease_id=None,
        generation=None,
        payload_hash=None,
        not_sent=False,
        receipt=None,
        cleanup=None,
        error=None,
    ):
        stage = row["effect_stage"] if stage is None else stage
        release = (
            state == row["state"] == "uncertain"
            and stage == row["effect_stage"]
            and cleanup in inputs.CLEAN
        )
        if not release and not inputs.follows((row["state"], row["effect_stage"]), (state, stage)):
            raise DeskWeaveError("REVISION_CONFLICT", "输入作业已进入其他阶段。")
        point = self.store.point(row)
        if release and point["cleanup"] in inputs.CLEAN:
            previous = point["receipt"]
            if not (
                previous
                and receipt
                and previous["state"] == receipt["state"] == "uncertain"
                and previous["cleanup"] not in inputs.CLEAN
                and receipt["cleanup"] in inputs.CLEAN
            ):
                return row
        if row["state"] == "queued" and stage == "acquiring":
            point["cleanup"] = "pending"
        if not_sent:
            point["notSent"] = True
        for key, value in (
            ("leaseId", lease_id),
            ("generation", generation),
            ("payloadHash", payload_hash),
        ):
            if value is not None:
                if point[key] is not None and point[key] != value:
                    raise records.corrupt()
                point[key] = value
        if receipt is not None:
            previous = point["receipt"]
            if previous and previous["state"] in {"sent", "rejected"} and receipt != previous:
                raise records.corrupt()
            point["receipt"] = receipt
        if cleanup is not None:
            point["cleanup"] = cleanup
        point["stage"] = stage
        if release:
            return self._released(row, point)
        if state in {"failed", "cancelled", "uncertain"}:
            default = {
                "failed": "PROCESS_INTERRUPTED",
                "cancelled": "CANCELLED",
                "uncertain": "EFFECT_UNCERTAIN",
            }
            error = inputs.failure(error or default[state])
        result = inputs.success(row, point) if state == "succeeded" else None
        current = self._publish(row, state, point, result, error)
        if (state, stage) == ("running", "leased") or state in records.TERMINAL:
            self._confirm_admission(current, point, error)
        return current
