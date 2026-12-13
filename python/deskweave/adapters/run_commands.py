from __future__ import annotations

from deskweave.adapters.receipts import find_receipt, replay_receipt, write_receipt
from deskweave.adapters.workspace import utc_time
from deskweave.contracts import method_schema, validate
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps, loads

CONTROL_METHODS = ("run.pause", "run.resume", "run.stop")
PLAN_METHODS = ("run.resume.prepare", "run.resume.discard")


def _invalid_control():
    return DeskWeaveError("STORAGE_CORRUPT", "运行控制回执与已保存的请求或运行不一致。")


def _stored_result(run_id, raw, checkpoint):
    if type(raw) is not str or type(run_id) is not str or not 1 <= len(run_id) <= 256:
        raise _invalid_control()
    try:
        value = loads(raw, checkpoint=checkpoint)
    except DeskWeaveError as error:
        if error.code not in ("INVALID_ARGUMENT", "LIMIT_EXCEEDED"):
            raise
        raise _invalid_control() from error
    if type(value) is not dict:
        raise _invalid_control()
    return value


def read_plan_result(db, method, run_id, raw, checkpoint, *, owner=None):
    value = _stored_result(run_id, raw, checkpoint)
    key = value.get("planId")
    if type(key) is not str or not 1 <= len(key) <= 256 or "\x00" in key:
        raise _invalid_control()
    row = db.execute(
        "SELECT state,owner_hash FROM resume_plan WHERE id=? AND run_id=?", (key, run_id)
    ).fetchone()
    if row is None:
        raise _invalid_control()
    if owner is not None and row[1] != owner:
        raise DeskWeaveError("RESOURCE_DENIED", "当前连接没有此继续计划。")
    if method == "run.resume.prepare":
        if value.keys() != {"planId"}:
            raise _invalid_control()
    elif (
        value.keys() != {"planId", "runId", "state", "discarded"}
        or value["runId"] != run_id
        or value["state"] != row[0]
        or row[0] not in ("cancelled", "expired", "consumed")
        or type(value["discarded"]) is not bool
        or (value["discarded"] and row[0] != "cancelled")
    ):
        raise _invalid_control()
    return value


def decode_control_result(method, run_id, raw, checkpoint, *, native=True):
    """Decode only persisted control outcomes; native details are never public results."""
    value = _stored_result(run_id, raw, checkpoint)
    try:
        if value.get("accepted") is True:
            validate(method_schema(method, "result"), value, checkpoint=checkpoint)
            if value["runId"] != run_id or type(value["controlVersion"]) is not int:
                raise _invalid_control()
        elif not native or method == "run.stop":
            raise _invalid_control()
        elif value.keys() == {"pendingControl"}:
            attempt = value["pendingControl"]
            if type(attempt) is not str or not 1 <= len(attempt) <= 256 or "\x00" in attempt:
                raise _invalid_control()
        elif (
            value.keys() != {"accepted", "code", "retry"}
            or value["accepted"] is not False
            or type(value["code"]) is not str
            or not 1 <= len(value["code"]) <= 80
            or value["retry"] not in ("never", "sameRequest", "afterQuery")
        ):
            raise _invalid_control()
    except DeskWeaveError as error:
        if error.code not in ("INVALID_ARGUMENT", "LIMIT_EXCEEDED"):
            raise
        raise _invalid_control() from error
    return value


def check_control_version(result, current_version, current_state):
    version = result["controlVersion"]
    if (
        type(current_version) is not int
        or version > current_version
        or (version == current_version and result["state"] != current_state)
    ):
        raise _invalid_control()


def read_control_result(db, row, checkpoint):
    run_id = row["subject_id"]
    result = decode_control_result(row["method"], run_id, row["result"], checkpoint)
    if result.get("accepted") is True:
        current = db.execute(
            "SELECT control_version,state FROM run WHERE id=?", (run_id,)
        ).fetchone()
        if current is None:
            raise _invalid_control()
        check_control_version(result, *current)
    elif row["method"] == "run.resume" and "pendingControl" in result:
        if not db.execute(
            "SELECT 1 FROM resume_plan WHERE run_id=? AND consumed_by_request=? "
            "AND resume_attempt_id=? AND state='consumed'",
            (run_id, row["request_id"], result["pendingControl"]),
        ).fetchone():
            raise _invalid_control()
    return result


class RunCommand:
    def __init__(
        self, access, request_id, method, params, *, deadline, clock, authorize, owner=None
    ):
        self.owner = owner
        self.reservation = None
        self.access = access
        self.request_id = request_id
        self.method = method
        self.run_id = params["runId"]
        self.payload_hash = digest({"method": method, "params": params})
        self.deadline, self.clock, self.authorize = deadline, clock, authorize

    def check_authority(self):
        self.access.require("run.control")
        self.authorize()

    def check(self):
        self.check_authority()
        if self.deadline is not None and self.clock() >= self.deadline:
            raise DeskWeaveError("DEADLINE_EXCEEDED", "运行控制请求已超时。", retry="afterQuery")

    def replay(self, connection, checkpoint):
        self.check()
        row = find_receipt(connection, self.access.client_id, self.request_id)
        if row is None:
            return None
        if row["method"] != self.method or row["payload_hash"] != self.payload_hash:
            raise DeskWeaveError("REQUEST_CONFLICT", "请求标识已用于另一项修改。")
        if (
            row["subject_kind"],
            row["subject_id"],
            row["authorization_ref"],
            row["authorization_version"],
        ) != ("run", self.run_id, self.access.authorization_ref, self.access.authorization_version):
            raise DeskWeaveError("ACCESS_DENIED", "当前授权不能读取此运行回执。")
        if self.method in PLAN_METHODS:
            if self.owner is None:
                raise DeskWeaveError("RESOURCE_DENIED", "当前连接没有此继续计划。")
            return read_plan_result(
                connection, self.method, self.run_id, row["result"], checkpoint, owner=self.owner
            )
        if self.method not in CONTROL_METHODS:
            return replay_receipt(row, self.method, self.payload_hash, checkpoint)
        result = read_control_result(connection, row, checkpoint)
        if "pendingControl" in result:
            if self.reservation is not None and result == self.reservation:
                return None
            raise DeskWeaveError(
                "EFFECT_UNCERTAIN", "原桌面控制已登记，请核对运行结果。", retry="afterQuery"
            )
        if result["accepted"] is False:
            raise DeskWeaveError(result["code"], "原桌面控制未获准执行。", retry=result["retry"])
        return result

    def matches(self, db, result):
        # Only for a lost commit acknowledgement under the workspace lock.
        # Caller permissions and the reply deadline cannot undo that commit.
        if result is None:
            return False
        row = find_receipt(db, self.access.client_id, self.request_id)
        return row is not None and (
            row["method"],
            row["payload_hash"],
            row["subject_kind"],
            row["subject_id"],
            row["authorization_ref"],
            row["authorization_version"],
            row["result"],
        ) == (
            self.method,
            self.payload_hash,
            "run",
            self.run_id,
            self.access.authorization_ref,
            self.access.authorization_version,
            dumps(result).decode(),
        )

    def confirm_reservation(self, db):
        return self.matches(db, self.reservation)

    def reserve(self, db, attempt):
        # Every modifying method sees the same key before the native write.
        if self.replay(db, self.check) is not None or self.reservation is not None:
            raise DeskWeaveError("REQUEST_CONFLICT", "运行控制请求已登记。")
        pending = {"pendingControl": attempt}
        self.write(db, pending)
        self.reservation = pending

    def _complete(self, db, result):
        updated = db.execute(
            "UPDATE command_receipt SET result=? WHERE client_id=? AND request_id=? "
            "AND method=? AND subject_kind='run' AND subject_id=? AND payload_hash=? AND result=?",
            (
                dumps(result).decode(),
                self.access.client_id,
                self.request_id,
                self.method,
                self.run_id,
                self.payload_hash,
                dumps(self.reservation).decode(),
            ),
        )
        if updated.rowcount != 1:
            raise DeskWeaveError("REQUEST_CONFLICT", "原桌面控制请求已变化。")

    def refuse(self, db, error):
        # Never retain details returned by the Agent (targets or host capabilities).
        if self.confirm_reservation(db):
            self._complete(db, {"accepted": False, "code": error.code, "retry": error.retry})

    @staticmethod
    def result(state):
        return {
            "accepted": True,
            **{name: state[name] for name in ("runId", "state", "controlVersion")},
        }

    def write(self, connection, result):
        self.check()
        if self.reservation is not None:
            self._complete(connection, result)
            return
        write_receipt(
            connection,
            client_id=self.access.client_id,
            request_id=self.request_id,
            method=self.method,
            subject_kind="run",
            subject_id=self.run_id,
            payload_hash=self.payload_hash,
            result=result,
            created_at=utc_time(),
            authorization_ref=self.access.authorization_ref,
            authorization_version=self.access.authorization_version,
        )


class InterruptedResumeReceipt:
    """A verified pause within a continuing native segment has one new checkpoint."""

    def __init__(self, resume, pause):
        self.resume = resume
        self.participants = tuple(r for r in (resume, pause) if r is not None)

    def check(self):
        if self.resume is not None:
            self.resume.check_authority()

    def matches(self, db, result):
        return all(r.matches(db, result) for r in self.participants)

    def write(self, db, result):
        # This path only finalizes previously authorized, reserved requests
        # for a proven new pause. Each caller's response still has its own deadline.
        self.check()
        for receipt in self.participants:
            if not receipt.confirm_reservation(db):
                raise DeskWeaveError("REQUEST_CONFLICT", "原桌面控制请求已变化。")
            receipt._complete(db, result)
