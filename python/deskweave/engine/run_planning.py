from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from deskweave.adapters.dependencies import Dependencies
from deskweave.adapters.receipts import find_receipt, replay_receipt
from deskweave.adapters.runs import RunStore
from deskweave.contracts import method_schema, validate
from deskweave.domain.runs import RunPlan, run_permissions
from deskweave.domain.values import matches_type
from deskweave.domain.workflow import validate_workflow
from deskweave.engine.actions import LOGIC_PORTS
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps, json_pointer, loads

_POINTER_POSITIONS = {
    "pointer.move": ("position",),
    "pointer.click": ("position",),
    "pointer.drag": ("from", "to"),
}

DEFAULT_LIMITS = {
    "activeMs": 600_000,
    "steps": 10_000,
    "callDepth": 8,
    "parallelCalls": 8,
    "inputEvents": 100_000,
}


@dataclass(frozen=True, slots=True)
class _RunCheck:
    check: Callable[[], None] = field(repr=False)

    def __call__(self):
        try:
            self.check()
        except DeskWeaveError:
            raise
        except BaseException as error:
            from asyncio import CancelledError
            from concurrent.futures import CancelledError as FutureCancelled

            if isinstance(error, (CancelledError, FutureCancelled)):
                raise DeskWeaveError("ACCESS_DENIED", "运行授权检查已取消。") from None
            raise


@dataclass(frozen=True, slots=True)
class RunAccess:
    client_id: str
    authorization_ref: str
    authorization_version: int
    permissions: frozenset[str]
    workflow_ids: frozenset[str] | None = None
    revalidate: Callable[[], None] = field(default=lambda: None, repr=False, compare=False)
    authorize_target: Callable[[str, str, str], str | None] | None = field(
        default=None, repr=False, compare=False
    )
    reference_target: Callable[[str], str] = field(
        default=lambda token: token, repr=False, compare=False
    )
    target_remaining: Callable[[], float] = field(
        default=lambda: float("inf"), repr=False, compare=False
    )

    def __post_init__(self):
        if (
            type(self.client_id) is not str
            or not 1 <= len(self.client_id) <= 128
            or type(self.authorization_ref) is not str
            or not 1 <= len(self.authorization_ref) <= 256
            or type(self.authorization_version) is not int
            or not 1 <= self.authorization_version <= 9007199254740991
            or not callable(self.revalidate)
            or not callable(self.reference_target)
            or not callable(self.target_remaining)
            or self.authorize_target is not None
            and not callable(self.authorize_target)
        ):
            raise ValueError("运行授权上下文无效。")
        if not isinstance(self.revalidate, _RunCheck):
            object.__setattr__(self, "revalidate", _RunCheck(self.revalidate))
        object.__setattr__(self, "permissions", frozenset(self.permissions))
        if self.workflow_ids is not None:
            object.__setattr__(self, "workflow_ids", frozenset(self.workflow_ids))

    def require(self, *permissions):
        self.revalidate()
        if not set(permissions) <= self.permissions:
            raise DeskWeaveError("ACCESS_DENIED", "当前客户端缺少运行所需的权限。")

    def check_workflow_scope(self, identity):
        if self.workflow_ids is not None and identity not in self.workflow_ids:
            raise DeskWeaveError("ACCESS_DENIED", "当前客户端没有此流程的访问权限。")

    def workflow(self, identity):
        self.require("workflow.read")
        self.check_workflow_scope(identity)

    def target(self, slot, token, kind):
        self.revalidate()
        if self.authorize_target is None:
            raise DeskWeaveError("METHOD_UNAVAILABLE", "目标授权服务未接入。")
        return self.authorize_target(slot, token, kind)

    def check_permissions(self, snapshot):
        self.revalidate()
        if snapshot["authorization"] != {
            "clientId": self.client_id,
            "ref": self.authorization_ref,
            "version": self.authorization_version,
        }:
            raise DeskWeaveError("ACCESS_DENIED", "运行计划的授权上下文已变化。")
        self.require(*snapshot["requiredPermissions"])
        for item in snapshot["workflows"]:
            self.workflow(item["workflowId"])

    def check_snapshot(self, snapshot):
        self.check_permissions(snapshot)
        for slot, token in snapshot["targets"].items():
            self.target(slot, token, snapshot["targetKinds"][slot])


def _invalid(message, *path):
    raise DeskWeaveError("INVALID_ARGUMENT", message, details={"fieldPath": json_pointer(path)})


class RunService:
    def __init__(self, workspace, *, ports=LOGIC_PORTS, max_unfinished=None):
        self.supported_actions = ports.actions
        self.workspace = workspace
        self.store = RunStore(workspace)
        self.max_unfinished = max_unfinished

    def _parameters(self, params):
        value = loads(
            dumps(params, checkpoint=self.workspace.check_deadline),
            checkpoint=self.workspace.check_deadline,
        )
        validate(
            method_schema("run.start", "params"), value, checkpoint=self.workspace.check_deadline
        )
        if any(key in value for key in ("startNode", "initialVariables", "debug")):
            raise DeskWeaveError("METHOD_UNAVAILABLE", "该运行入口尚未接入执行服务。")
        return {"interruptPolicy": "pause", **value}

    def _inputs(self, definition, supplied, report=None):
        def invalid(message, key):
            if report is None:
                _invalid(message, "inputs", key)
            report["diagnostics"].append(
                {
                    "code": "INVALID_ARGUMENT",
                    "message": message,
                    "fieldPath": json_pointer(("inputs", key)),
                }
            )

        for key in supplied.keys() - definition["parameters"].keys():
            invalid("输入参数未在流程中声明。", key)
        inputs, sensitive = {}, []
        for key, spec in definition["parameters"].items():
            self.workspace.check_deadline()
            satisfied = True
            if key in supplied:
                value = supplied[key]
            elif "default" in spec:
                value = spec["default"]
            elif spec["required"]:
                invalid("缺少必填输入参数。", key)
                satisfied, value = False, None
            else:
                if report is not None:
                    report["requirements"].append({"name": key, "kind": "input", "satisfied": True})
                continue
            if satisfied and not matches_type(value, spec["type"]):
                invalid("输入参数类型不匹配。", key)
                satisfied = False
            if report is not None:
                report["requirements"].append(
                    {"name": key, "kind": "input", "satisfied": satisfied}
                )
            if satisfied:
                inputs[key] = value
                if spec["sensitive"]:
                    sensitive.append(key)
        return inputs, sorted(sensitive)

    def _check_trajectories(self, resolver, root, calls, trajectories):
        # The plan retains the entire dependency graph, but a declared asset
        # or an uncalled child need not be playable by this input port.
        pending, visited, checked = [root], set(), set()
        while pending:
            self.workspace.check_deadline()
            key = pending.pop()
            if key in visited:
                continue
            visited.add(key)
            bindings = resolver.records[key]["dependencies"]
            for name in calls.get(key, ()):
                child = bindings[name]
                pending.append((child["workflowId"], child["revision"]))
            for name, target_kind, mode in trajectories.get(key, ()):
                self.workspace.check_deadline()
                if target_kind != "window":
                    raise DeskWeaveError("METHOD_UNAVAILABLE", "轨迹回放仅支持窗口目标。")
                if mode != "original":
                    raise DeskWeaveError("METHOD_UNAVAILABLE", "窗口轨迹暂不支持逐屏映射。")
                binding = bindings[name]
                if binding["assetVersion"] not in checked:
                    resolver.assets.read_window_trajectory(binding)
                    checked.add(binding["assetVersion"])

    def _prepare(self, access, params, report=None):
        access.require("run.execute")
        root = None
        actions = set()
        calls, trajectories = {}, {}

        def visit(identity, revision, definition):
            nonlocal root
            if validate_workflow(definition, checkpoint=self.workspace.check_deadline):
                raise DeskWeaveError("INVALID_WORKFLOW", "运行引用的流程存在结构或连接错误。")
            if (identity, revision) == (params["workflowId"], params["revision"]):
                root = definition
            for node in definition["nodes"]:
                self.workspace.check_deadline()
                action = node["action"]
                if action not in self.supported_actions:
                    raise DeskWeaveError(
                        "METHOD_UNAVAILABLE",
                        "执行器不支持此流程中的动作。",
                        details={"action": action},
                    )
                for key in _POINTER_POSITIONS.get(action, ()):
                    position = node["params"][key]
                    # Expressions may still yield a point. Only inspect literal positions here.
                    if position.get("$literal", position).get("kind") == "location":
                        raise DeskWeaveError(
                            "METHOD_UNAVAILABLE",
                            "执行器尚不支持用定位令牌指定指针位置。",
                            details={"action": action},
                        )
                if action in {"flow.call", "flow.repeat", "flow.loop"}:
                    calls.setdefault((identity, revision), set()).add(node["params"]["workflow"])
                elif action == "input.trajectory":
                    source = node["params"]
                    trajectories.setdefault((identity, revision), []).append(
                        (
                            source["trajectory"],
                            definition["targets"][source["target"]]["kind"],
                            source.get("displayMapping", {}).get("mode", "original"),
                        )
                    )
                actions.add(action)

        resolver = Dependencies(
            self.workspace, access.workflow, lambda: access.require("asset.read")
        )
        graph = resolver.resolve(params["workflowId"], params["revision"], visitor=visit)
        if root.get("kind", "workflow") != "workflow":
            raise DeskWeaveError("INVALID_WORKFLOW", "循环体不能作为根流程启动。")
        required = run_permissions(actions, has_assets=bool(graph.assets))
        access.require(*required)
        if trajectories:
            self._check_trajectories(resolver, graph.root, calls, trajectories)
        manifest = graph.manifest()
        if report is not None:
            report["workflows"] = sorted({item["workflowId"] for item in manifest["workflows"]})
            report["definitionHash"] = next(
                item["definitionHash"]
                for item in manifest["workflows"]
                if (item["workflowId"], item["revision"])
                == (params["workflowId"], params["revision"])
            )
        inputs, sensitive = self._inputs(root, params["inputs"], report)
        # The engine can resolve a stored reference only against a live
        # selection. Never persist its native target token in plans or frames.
        targets = {
            slot: access.reference_target(token) for slot, token in params["targets"].items()
        }
        if not targets.keys() <= root["targets"].keys():
            if report is None:
                _invalid("目标槽未在流程中声明。", "targets")
            report["diagnostics"].append(
                {
                    "code": "INVALID_ARGUMENT",
                    "message": "目标槽未在流程中声明。",
                    "fieldPath": "/targets",
                }
            )
        for slot, spec in root["targets"].items():
            satisfied = not spec["required"] or slot in targets
            if not satisfied:
                if report is None:
                    _invalid("缺少必填目标槽。", "targets", slot)
                report["diagnostics"].append(
                    {
                        "code": "INVALID_ARGUMENT",
                        "message": "缺少必填目标槽。",
                        "fieldPath": json_pointer(("targets", slot)),
                    }
                )
            if report is not None:
                report["requirements"].append(
                    {"name": slot, "kind": "target", "satisfied": satisfied}
                )
            if slot in targets:
                access.target(slot, targets[slot], spec["kind"])
        shared = {**root.get("runVariables", {}), **params.get("runVariables", {})}
        validate(
            "urn:deskweave:workflow:1#/properties/runVariables",
            shared,
            checkpoint=self.workspace.check_deadline,
        )
        limits = {
            key: min(int(root["limits"][key]), int(value))
            for key, value in params.get("limits", DEFAULT_LIMITS).items()
        }
        if report is not None:
            report["requirements"].extend(
                {"name": name, "kind": "variable", "satisfied": True} for name in root["variables"]
            )
            if report["diagnostics"]:
                return None
        snapshot = {
            "formatVersion": "1.0",
            "workspaceId": self.workspace.id,
            "name": root["name"],
            "root": {
                "workflowId": params["workflowId"],
                "revision": params["revision"],
                "entry": root["entry"],
            },
            **manifest,
            "initialState": {
                "inputs": inputs,
                "variables": root["variables"],
                "runVariables": shared,
                "sensitiveInputs": sensitive,
            },
            "targets": targets,
            "targetKinds": {slot: root["targets"][slot]["kind"] for slot in targets},
            "limits": limits,
            "detached": params["detached"],
            "interruptPolicy": params["interruptPolicy"],
            "requiredPermissions": sorted(required),
            "authorization": {
                "clientId": access.client_id,
                "ref": access.authorization_ref,
                "version": access.authorization_version,
            },
        }
        validate("urn:deskweave:run-plan:1", snapshot, checkpoint=self.workspace.check_deadline)
        return RunPlan(
            dumps(snapshot, max_bytes=33_554_432, checkpoint=self.workspace.check_deadline),
            digest(
                {"method": "run.start", "params": params}, checkpoint=self.workspace.check_deadline
            ),
        )

    def prepare(self, access: RunAccess, params: dict) -> RunPlan:
        with self.workspace.budget(None, authorize=access.revalidate):
            return self._prepare(access, self._parameters(params))

    def inspect(self, access, params):
        report = {"diagnostics": [], "requirements": []}
        with self.workspace.budget(None, authorize=access.revalidate):
            plan = self._prepare(access, self._parameters(params), report)
            report["requirements"].sort(
                key=lambda item: (item["kind"], item["name"].encode("utf-16-be"))
            )
            report["diagnostics"].sort(key=lambda item: (item.get("fieldPath", ""), item["code"]))
        return plan, report

    def accept(
        self,
        access: RunAccess,
        request_id: str,
        params: dict,
        *,
        on_accept=None,
        plan_provider=None,
        check_input=None,
    ):
        if type(request_id) is not str or not 1 <= len(request_id) <= 128:
            _invalid("请求身份长度应为 1～128。", "requestId")
        with self.workspace.budget(None, authorize=access.revalidate):
            params = self._parameters(params)
            access.require("run.execute")
            payload_hash = digest(
                {"method": "run.start", "params": params}, checkpoint=self.workspace.check_deadline
            )
            with self.workspace.transaction() as connection:
                row = find_receipt(connection, access.client_id, request_id)
                replay = replay_receipt(
                    row, "run.start", payload_hash, self.workspace.check_deadline
                )
            if replay is not None:
                snapshot = self.store.read(row["subject_id"])["snapshot"]
                # The admission receipt survives expiry and restart. Reading it
                # does not attach, schedule or authorize a new desktop effect.
                access.check_permissions(snapshot)
                return replay
            if "planId" in params:
                if plan_provider is None:
                    raise DeskWeaveError("METHOD_UNAVAILABLE", "运行准备服务未接入。")
                source = plan_provider(params["planId"], params)
                snapshot = source.value(checkpoint=self.workspace.check_deadline)
                access.check_snapshot(snapshot)
                if "desktop.input" in snapshot["requiredPermissions"] and any(
                    item["kind"] == "trajectory" for item in snapshot["assets"]
                ):
                    # Chunk indexes and trajectory metadata are outside the
                    # snapshot. Check them again before accepting a prepared run.
                    if self._prepare(access, params).content != source.content:
                        raise DeskWeaveError("RUN_PLAN_STALE", "轨迹运行计划已变化，请重新准备。")
                plan = RunPlan(source.content, payload_hash)
            else:
                plan = self._prepare(access, params)

            def authorize(snapshot):
                if "planId" in params and plan_provider(params["planId"], params) is not source:
                    raise DeskWeaveError("RUN_PLAN_STALE", "运行准备计划已变化，请重新准备。")
                access.check_snapshot(snapshot)
                if check_input is not None and "desktop.input" in snapshot["requiredPermissions"]:
                    check_input()

            return self.store.create(
                plan,
                request_id,
                authorize=authorize,
                max_unfinished=self.max_unfinished,
                on_accept=on_accept,
            )
