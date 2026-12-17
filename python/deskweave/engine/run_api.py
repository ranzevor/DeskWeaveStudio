from __future__ import annotations

import uuid
from dataclasses import dataclass

from deskweave.adapters.run_commands import RunCommand
from deskweave.adapters.workspace import utc_time
from deskweave.engine.run_emergency import DesktopAdmission
from deskweave.engine.run_resume import Checkpoint, ResumeRequest, _local
from deskweave.errors import DeskWeaveError
from deskweave.json import digest


@dataclass(frozen=True, slots=True)
class ResumePreparation:
    owner: str
    point: Checkpoint
    receipt: RunCommand


class RunAPI:
    def __init__(self, engine):
        self.engine, self.workspace = engine, engine.workspace
        self.plans = {}

    def release(self, owner):
        self.engine.runs.control.plans.release(owner)
        self.plans = {k: v for k, v in self.plans.items() if v["owner"] != owner}

    def prepare(self, session, params, _request_id):
        access = self.engine.run_access(session)
        plan, report = self.engine.runs.planner.inspect(access, params)
        snapshot = None if plan is None else plan.value(checkpoint=self.workspace.check_deadline)
        if snapshot and "desktop.input" in snapshot["requiredPermissions"]:

            def finish(ticket):
                access.check_snapshot(snapshot)
                self.engine.runs.emergency.check(ticket)
                return self._remember(session, plan, report, snapshot, ticket, access)

            return DesktopAdmission(finish)
        return self._remember(session, plan, report, snapshot, None, access)

    def _remember(self, session, plan, report, snapshot, ticket, original_access):
        self.plans = {
            k: v
            for k, v in self.plans.items()
            if v["deadline"] > self.engine.monotonic() and v["expires"] > self.engine.clock()
        }
        if (
            len(self.plans) >= 32
            or sum(v["owner"] == session.id for v in self.plans.values()) >= 8
            or sum(len(v["plan"].content) for v in self.plans.values() if v["plan"] is not None)
            + (len(plan.content) if plan is not None else 0)
            > 67_108_864
        ):
            raise DeskWeaveError("LIMIT_EXCEEDED", "运行准备计划数量或内容容量已满。")
        identity, expires = uuid.uuid4().hex, self.engine.clock() + 60
        requirements, problems = report["requirements"], report["diagnostics"]
        source = {
            "plan": snapshot,
            "workflows": report["workflows"],
            "version": plan.sha256 if plan is not None else report["binding"],
        }
        queries = self.engine.run_queries
        required = queries.collection(
            session,
            "runRequirements",
            len(requirements),
            expires=expires,
            items=requirements,
            **source,
        )
        try:
            diagnostics = queries.collection(
                session, "diagnostics", len(problems), expires=expires, items=problems, **source
            )
        except BaseException:
            queries.close(session.id, required["collectionId"])
            raise
        self.plans[identity] = {
            "owner": session.id,
            "plan": plan,
            "desktop": ticket,
            "original_access": original_access,
            "target_kinds": snapshot["targetKinds"] if snapshot is not None else {},
            "expires": expires,
            "deadline": self.engine.monotonic() + 60,
            "binding": report["binding"],
            "interrupt_policy": report["interruptPolicy"],
        }
        return {
            "planId": identity,
            "valid": plan is not None,
            "expiresAt": utc_time(expires),
            "definitionHash": report["definitionHash"],
            "requirementsQuery": required,
            "diagnosticsQuery": diagnostics,
            "requirementCount": len(requirements),
            "diagnosticCount": len(problems),
        }

    def start(self, session, params, request_id):
        if session.id in request_id or self.engine.targets.contains_token(
            session, params["targets"].values(), request_id
        ):
            raise DeskWeaveError("INVALID_ARGUMENT", "请求标识不能包含会话或目标授权。")

        validated = None

        def resolve(identity, normalized):
            nonlocal validated
            item = self.plans.get(identity)
            if (
                item is None
                or item["owner"] != session.id
                or item["deadline"] <= self.engine.monotonic()
                or item["expires"] <= self.engine.clock()
            ):
                raise DeskWeaveError("RUN_PLAN_EXPIRED", "运行准备计划已过期，请重新准备。")
            # The normalized request is private to this admission. Rechecking
            # the same plan after SQLite contention need not hash it again.
            if validated is not normalized:
                bound = {k: v for k, v in normalized.items() if k != "planId"}
                bound.setdefault("interruptPolicy", item["interrupt_policy"])
                if item["binding"] != digest(bound, checkpoint=self.workspace.check_deadline):
                    raise DeskWeaveError("RUN_PLAN_STALE", "启动参数已变化，请重新准备。")
                validated = normalized
            if item["plan"] is None:
                raise DeskWeaveError("INVALID_WORKFLOW", "运行准备存在未满足的前置要求。")
            if item["desktop"] is not None:
                self.engine.runs.emergency.check(item["desktop"])
            if normalized["targets"]:
                # A later exchange can reuse the same token string. It cannot
                # replace the original selection under a prepared plan.
                original = item["original_access"]
                try:
                    for slot, token in normalized["targets"].items():
                        original.target(
                            slot, original.reference_target(token), item["target_kinds"][slot]
                        )
                except DeskWeaveError as error:
                    if error.code not in {"RESOURCE_DENIED", "TARGET_LOST"}:
                        raise
                    raise DeskWeaveError(
                        "RUN_PLAN_STALE", "原目标绑定已变化，请重新准备。"
                    ) from error
            return item["plan"]

        return self.engine.runs.start(
            self.engine.run_access(session),
            request_id,
            params,
            plan_provider=resolve,
            defer_input=True,
        )

    def _plan_request(self, session, method, params, request_id):
        access = self.engine.run_access(session)
        self.engine.runs.runtime.store.check_access(params["runId"], access, "run.control")
        return RunCommand(
            access,
            request_id,
            method,
            params,
            deadline=None,
            clock=self.engine.monotonic,
            authorize=self.workspace.check_deadline,
            owner=digest(session.id),
        )

    def prepare_resume(self, session, params, request_id):
        run_id = params["runId"]
        receipt = self._plan_request(session, "run.resume.prepare", params, request_id)
        owner = digest(session.id)
        plans = self.engine.runs.control.plans
        with plans.report_expiry(), self.workspace.transaction() as db:
            replay = receipt.replay(db, self.workspace.check_deadline)
            if replay is not None:
                return plans.recover(db, owner, run_id, replay)
        point = self.engine.runs.control.point(run_id, params["expectedControlVersion"])
        return ResumePreparation(owner, point, receipt)

    def discard_resume(self, session, params, request_id):
        receipt = self._plan_request(session, "run.resume.discard", params, request_id)
        return self.engine.runs.control.plans.discard(digest(session.id), params, receipt)

    def control(self, session, method, params, request_id, deadline, authorize):
        selection = None
        if "resumePlanId" in params:
            if not session.local:
                raise _local(params["runId"])
            grant = params.get("confirmationGrant")
            if grant is not None and grant in request_id:
                raise DeskWeaveError("INVALID_ARGUMENT", "请求身份不能包含继续确认能力。")
            selection = ResumeRequest(digest(session.id), params["resumePlanId"], grant)
        access = self.engine.run_access(session)
        receipt = RunCommand(
            access,
            request_id,
            method,
            params,
            deadline=deadline,
            clock=self.engine.monotonic,
            authorize=authorize,
        )
        # After recovery a replay can be the first request of a new process.
        if self.engine.runs.threaded:
            self.engine.runs.runtime.start()
        return self.engine.runs.runtime.control(
            params["runId"],
            method.split(".")[1],
            params["expectedControlVersion"],
            access=access,
            receipt=receipt,
            resume=selection,
        )
