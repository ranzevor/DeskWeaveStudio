from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from deskweave.adapters.dependencies import Dependencies
from deskweave.adapters.receipts import find_receipt, replay_receipt
from deskweave.adapters.runs import RunStore
from deskweave.contracts import method_schema, validate
from deskweave.domain.runs import RunPlan, run_permissions
from deskweave.domain.start_scope import program_use, selected_requirements, start_scope
from deskweave.domain.values import matches_type
from deskweave.domain.workflow import validate_workflow
from deskweave.engine.actions import LOGIC_PORTS
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps, json_pointer, loads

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
    def __init__(
        self,
        workspace,
        *,
        ports=LOGIC_PORTS,
        max_unfinished: int | Callable[[], int] | None = None,
        read_interrupt_policy: Callable[[], str] = lambda: "pause",
    ):
        self.supported_actions = ports.actions
        self.workspace = workspace
        self.store = RunStore(workspace)
        self.max_unfinished = max_unfinished
        self.read_interrupt_policy = read_interrupt_policy

    def _parameters(self, params, *, preparing=False):
        value = loads(
            dumps(params, checkpoint=self.workspace.check_deadline),
            checkpoint=self.workspace.check_deadline,
        )
        validate(
            method_schema("run.prepare" if preparing else "run.start", "params"),
            value,
            checkpoint=self.workspace.check_deadline,
        )
        if "debug" in value or ("initialVariables" in value and "startNode" not in value):
            raise DeskWeaveError("METHOD_UNAVAILABLE", "该运行入口尚未接入执行服务。")
        if preparing:
            if "startNode" in value:
                value.setdefault("initialVariables", {})
            if "interruptPolicy" not in value:
                value["interruptPolicy"] = self.read_interrupt_policy()
        return value

    def _start_hash(self, params):
        return digest(
            {"method": "run.start", "params": params}, checkpoint=self.workspace.check_deadline
        )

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

    def _check_trajectories(self, resolver, root, programs):
        # The plan retains the entire dependency graph, but a declared asset
        # or an uncalled child need not be playable by this input port.
        pending, visited, checked = [root], set(), set()
        while pending:
            self.workspace.check_deadline()
            key = pending.pop()
            if key in visited:
                continue
            visited.add(key)
            bindings = resolver.bindings_for(*key)
            program = programs[key[1]]
            for name in program.links:
                child = bindings[name]
                pending.append((child["workflowId"], child["revision"]))
            for name, target_kind, mode in program.trajectories:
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
        checkpoint = self.workspace.check_deadline
        root, entry = None, params.get("startNode")
        programs, definitions = {}, {}
        total_bytes = 0
        resolver = Dependencies(
            self.workspace, access.workflow, lambda: access.require("asset.read")
        )

        def visit(identity, revision, definition):
            nonlocal root, total_bytes
            if entry is not None:
                total_bytes += resolver.byte_length(identity, revision)
                if total_bytes > 67_108_864:
                    raise DeskWeaveError("LIMIT_EXCEEDED", "运行定义总大小超过 64MiB。")
                definitions[revision] = definition
            if validate_workflow(definition, checkpoint=checkpoint):
                raise DeskWeaveError("INVALID_WORKFLOW", "运行引用的流程存在结构或连接错误。")
            is_root = (identity, revision) == (params["workflowId"], params["revision"])
            if is_root:
                root = definition
            programs[revision] = program_use(
                definition,
                resolver.bindings_for(identity, revision),
                entry=entry if is_root else None,
                checkpoint=checkpoint,
            )

        graph = resolver.resolve(params["workflowId"], params["revision"], visitor=visit)
        if root.get("kind", "workflow") != "workflow":
            raise DeskWeaveError("INVALID_WORKFLOW", "循环体不能作为根流程启动。")
        scope = None
        if entry is not None:
            scope = start_scope(params["revision"], programs, checkpoint=checkpoint)
            actions, locations = scope.actions, scope.location_actions
        else:
            actions = {a for program in programs.values() for a in program.actions}
            locations = {a for program in programs.values() for a in program.location_actions}
        unsupported = actions - self.supported_actions
        if unsupported:
            raise DeskWeaveError(
                "METHOD_UNAVAILABLE",
                "执行器不支持此流程中的动作。",
                details={"action": min(unsupported)},
            )
        if locations:
            raise DeskWeaveError(
                "METHOD_UNAVAILABLE",
                "执行器尚不支持用定位令牌指定指针位置。",
                details={"action": min(locations)},
            )
        required = run_permissions(actions, has_assets=bool(graph.assets))
        access.require(*required)
        if "input.trajectory" in actions:
            self._check_trajectories(resolver, graph.root, programs)
        manifest = graph.manifest()
        if report is not None:
            report["workflows"] = sorted({item["workflowId"] for item in manifest["workflows"]})
            report["definitionHash"] = next(
                item["definitionHash"]
                for item in manifest["workflows"]
                if (item["workflowId"], item["revision"])
                == (params["workflowId"], params["revision"])
            )
        if scope is not None and not programs[params["revision"]].actions:
            if report is None:
                _invalid("指定的启动节点不存在。", "startNode")
            report["diagnostics"].append(
                {
                    "code": "INVALID_ARGUMENT",
                    "message": "指定的启动节点不存在。",
                    "fieldPath": "/startNode",
                }
            )
            return None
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
        if scope is not None and scope.incompatible:
            for slot in sorted(scope.incompatible):
                message = "调用路径中缺少同名且类型匹配的子流程目标槽。"
                if report is None:
                    _invalid(message, "targets", slot)
                report["diagnostics"].append(
                    {
                        "code": "INVALID_ARGUMENT",
                        "message": message,
                        "fieldPath": json_pointer(("targets", slot)),
                    }
                )
        for slot, spec in root["targets"].items():
            if scope is not None and slot not in scope.targets and slot not in targets:
                continue
            needed = spec["required"] if scope is None else slot in scope.targets
            satisfied = not needed or slot in targets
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
        variables = root["variables"]
        if scope is not None:
            variables = {**variables, **params["initialVariables"]}
            validate(
                "urn:deskweave:workflow:1#/properties/variables", variables, checkpoint=checkpoint
            )
            needs, problems = selected_requirements(
                variables,
                shared,
                inputs,
                scope=scope,
                programs=programs,
                read=definitions.__getitem__,
                checkpoint=checkpoint,
            )
            if report is not None:
                invalid = {item["fieldPath"] for item in problems}
                for item in report["requirements"]:
                    if (
                        item["kind"] == "input"
                        and json_pointer(("inputs", item["name"])) in invalid
                    ):
                        item["satisfied"] = False
                report["requirements"].extend(needs)
                report["diagnostics"].extend(problems)
            elif problems:
                first = problems[0]
                raise DeskWeaveError(
                    first["code"], first["message"], details={"fieldPath": first["fieldPath"]}
                )
        limits = {
            key: min(int(root["limits"][key]), int(value))
            for key, value in params.get("limits", DEFAULT_LIMITS).items()
        }
        if report is not None:
            if scope is None:
                report["requirements"].extend(
                    {"name": name, "kind": "variable", "satisfied": True}
                    for name in root["variables"]
                )
            if report["diagnostics"]:
                return None
        snapshot = {
            "formatVersion": "1.1" if scope is not None else "1.0",
            "workspaceId": self.workspace.id,
            "name": root["name"],
            "root": {
                "workflowId": params["workflowId"],
                "revision": params["revision"],
                "entry": entry if scope is not None else root["entry"],
            },
            **manifest,
            "initialState": {
                "inputs": inputs,
                "variables": variables,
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
            self._start_hash(params),
        )

    def prepare(self, access: RunAccess, params: dict) -> RunPlan:
        with self.workspace.budget(None, authorize=access.revalidate):
            return self._prepare(access, self._parameters(params, preparing=True))

    def inspect(self, access, params):
        with self.workspace.budget(None, authorize=access.revalidate):
            normalized = self._parameters(params, preparing=True)
            report = {
                "diagnostics": [],
                "requirements": [],
                "binding": digest(normalized, checkpoint=self.workspace.check_deadline),
                "interruptPolicy": normalized["interruptPolicy"],
            }
            plan = self._prepare(access, normalized, report)
            report["requirements"].sort(
                key=lambda item: (item["kind"], item["name"].encode("utf-16-be"))
            )
            report["diagnostics"].sort(
                key=lambda item: (item.get("nodeId") or "", item.get("fieldPath", ""), item["code"])
            )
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
        default_policy: Callable[[], str] | None = None,
    ):
        if type(request_id) is not str or not 1 <= len(request_id) <= 128:
            _invalid("请求身份长度应为 1～128。", "requestId")
        with self.workspace.budget(None, authorize=access.revalidate):
            params = self._parameters(params)
            access.require("run.execute")
            with self.workspace.transaction() as connection:
                row = find_receipt(connection, access.client_id, request_id)
            if row is not None:
                if row["method"] != "run.start":
                    raise DeskWeaveError("REQUEST_CONFLICT", "请求标识已用于另一项修改。")
                snapshot = self.store.read(row["subject_id"])["snapshot"]
                # A receipt can outlive the Agent and the prepared plan.
                # Check its owner and permissions without reacquiring a target.
                access.check_permissions(snapshot)
                # Reconstruct the original effective request even if the plan
                # expired or the Engine restarted with different settings.
                params.setdefault("interruptPolicy", snapshot["interruptPolicy"])
                return replay_receipt(
                    row, "run.start", self._start_hash(params), self.workspace.check_deadline
                )
            if "planId" in params:
                if plan_provider is None:
                    raise DeskWeaveError("METHOD_UNAVAILABLE", "运行准备服务未接入。")
                source = plan_provider(params["planId"], params)
                snapshot = source.value(checkpoint=self.workspace.check_deadline)
                policy = snapshot["interruptPolicy"]
                if params.get("interruptPolicy", policy) != policy:
                    raise DeskWeaveError("RUN_PLAN_STALE", "启动接管策略与准备计划不一致。")
                params["interruptPolicy"] = policy
                access.check_snapshot(snapshot)
                if "desktop.input" in snapshot["requiredPermissions"] and any(
                    item["kind"] == "trajectory" for item in snapshot["assets"]
                ):
                    # Chunk indexes and trajectory metadata are outside the
                    # snapshot. Check them again before accepting a prepared run.
                    if self._prepare(access, params).content != source.content:
                        raise DeskWeaveError("RUN_PLAN_STALE", "轨迹运行计划已变化，请重新准备。")
                plan = RunPlan(source.content, self._start_hash(params))
            else:
                if "interruptPolicy" not in params:
                    params["interruptPolicy"] = (default_policy or self.read_interrupt_policy)()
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
