from __future__ import annotations

from deskweave.adapters.receipts import find_receipt, replay_receipt, write_receipt
from deskweave.adapters.workspace import utc_time
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps


class RunCommand:
    def __init__(self, access, request_id, method, params, *, deadline, clock, authorize):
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
        result = replay_receipt(row, self.method, self.payload_hash, checkpoint)
        if row is not None and (
            row["subject_kind"],
            row["subject_id"],
            row["authorization_ref"],
            row["authorization_version"],
        ) != ("run", self.run_id, self.access.authorization_ref, self.access.authorization_version):
            raise DeskWeaveError("ACCESS_DENIED", "当前授权不能读取此运行回执。")
        if result is not None and self.method in {"run.pause", "run.resume"}:
            if "pendingControl" in result:
                if self.reservation is not None and result == self.reservation:
                    return None
                raise DeskWeaveError(
                    "EFFECT_UNCERTAIN", "原桌面控制已登记，请核对运行结果。", retry="afterQuery"
                )
            if result.get("accepted") is False:
                raise DeskWeaveError(
                    result["code"], "原桌面控制未获准执行。", retry=result["retry"]
                )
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
