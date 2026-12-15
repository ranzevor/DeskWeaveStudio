"""Check a selected entry against the values available in a new run."""

from __future__ import annotations

from dataclasses import dataclass

from deskweave.contracts import schema_contents, schema_issues, value_roots
from deskweave.domain.frozen import PathMissing, Value
from deskweave.domain.values import ExpressionError, MissingPath, evaluate_value, matches_type
from deskweave.json import json_pointer


def _order(nodes, entry, checkpoint):
    """Reverse postorder for a validated acyclic workflow, including error edges."""
    result, seen, pending = [], set(), [(entry, False)]
    while pending:
        checkpoint()
        identity, done = pending.pop()
        if done:
            result.append(identity)
        elif identity in nodes and identity not in seen:
            seen.add(identity)
            pending.append((identity, True))
            pending.extend((target, False) for target in nodes[identity]["on"].values() if target)
    return reversed(result)


def reachable(definition, entry, *, checkpoint):
    nodes = {node["id"]: node for node in definition["nodes"]}
    return set(_order(nodes, entry, checkpoint))


_FIELDS = {"vars": "initialVariables", "run": "runVariables", "inputs": "inputs"}
_RUNTIME = object()
_PARTIAL = object()


@dataclass(frozen=True, slots=True, kw_only=True)
class _Handle(Value):
    """A symbolic string. Only a reachable background call can produce one."""

    definite: frozenset[str]
    possible: frozenset[str]


@dataclass(frozen=True, slots=True)
class _Provided:
    """Static value forwarded from one or more initial fields of the root run."""

    value: Value
    sources: frozenset[tuple[str, str]]


class _Deferred(Exception):
    """A reachable node, rather than an initial value, supplies this operand."""


# Retain proven handles and source fields without expanding an entire result
# after each assignment. Unmodified subtrees are shared.
def _origin(value):
    return isinstance(value, (_Handle, _Provided)) or type(value) is dict


def _update(current, path, value):
    if not path:
        return value if _origin(value) else _RUNTIME
    key, *tail = path
    children = current.copy() if type(current) is dict else {}
    replacement = _update(children.get(key), tail, value)
    if _origin(replacement):
        children[key] = replacement
    else:
        children.pop(key, None)
    return children or _RUNTIME


def _common(left, right, memo, checkpoint, depth=0):
    if left is right:
        return left
    if left is _PARTIAL or right is _PARTIAL:
        return _PARTIAL
    if isinstance(left, _Handle) and isinstance(right, _Handle):
        return _Handle(
            "",
            definite=left.definite & right.definite,
            possible=left.possible | right.possible,
        )
    if isinstance(left, _Provided) and isinstance(right, _Provided):
        if left.value.kind == right.value.kind and left.value == right.value:
            return _Provided(left.value, left.sources | right.sources)
    if type(left) is Value and type(right) is Value and left.kind == right.kind and left == right:
        return left
    if type(left) is not dict or type(right) is not dict or depth >= 64:
        return _RUNTIME
    # Repeatedly wrapping the same handle tree must not expand an exponential
    # number of paths. Deeper levels cannot occur in a valid JSON result.
    pair = id(left), id(right), depth
    if pair not in memo:
        kept = {}
        for key in left.keys() & right.keys():
            checkpoint()
            child = _common(left[key], right[key], memo, checkpoint, depth + 1)
            if _origin(child):
                kept[key] = child
        memo[pair] = kept or _RUNTIME
    return memo[pair]


def merge_inherited(previous, incoming, *, checkpoint):
    """Merge two call sites, retaining only child-visible facts common to both."""
    merged, memo = {}, {}
    for key in incoming.keys() | (previous or {}).keys():
        checkpoint()
        if key[0] not in ("run", "inputs"):
            continue
        value = incoming.get(key, _PARTIAL)
        if previous is not None:
            value = _common(previous.get(key, _PARTIAL), value, memo, checkpoint)
        merged[key] = value
    return merged


def _contains_effect(item, checkpoint):
    checkpoint()
    if type(item) is list:
        return any(_contains_effect(child, checkpoint) for child in item)
    if type(item) is not dict:
        return False
    if item.get("kind") == "location" and type(item.get("token")) is str:
        return True
    if type(item.get("locationToken")) is str and item["locationToken"]:
        return True
    if (
        type(item.get("segmentId")) is str
        and item.get("state") in ("accepted", "running", "sent", "rejected", "uncertain", "paused")
        and item.get("cleanup") in ("pending", "succeeded", "failed", "notRequired")
    ):
        return True
    return any(_contains_effect(child, checkpoint) for child in item.values())


class _Requirements:
    def __init__(
        self,
        variables,
        shared,
        inputs,
        checkpoint,
        child_parameters,
        child_writes,
        inherited,
        on_call,
    ):
        self.on_call = on_call
        self.writes = child_writes or {}
        self.child_parameters = child_parameters or {}
        self.checkpoint = checkpoint
        self.requirements = {}
        self.problems = {}
        self.node = None
        self.produced = {}
        self.child = inherited is not None
        self.sources = {}
        self.last_sources = frozenset()
        self.last_read = None
        initial = {"vars": variables, "run": shared, "inputs": inputs}
        for scope, fields in initial.items():
            if scope == "run" and inherited is not None:
                continue
            for name, raw in fields.items():
                if _contains_effect(raw, checkpoint):
                    self.fail(
                        "初始状态不能携带其他运行的定位令牌或输入段收据。",
                        self.initial_sources((scope, name)),
                    )
        self.initial = {**initial, "prev": None, "calls": {}}
        self.frozen = {}

    def require(self, key, satisfied):
        scope, name = key
        if scope in ("vars", "run") and type(name) is str and 1 <= len(name) <= 64:
            label = name if scope == "vars" else f"run.{name}"
            self.requirements[label] = self.requirements.get(label, True) and satisfied

    def initial_sources(self, key):
        scope, name = key
        if scope in _FIELDS and type(name) is str and (not self.child or scope == "run"):
            return frozenset({key})
        return frozenset()

    def fail(self, message, sources=()):
        for key in sorted(sources) or [None]:
            path = "/startNode"
            if key is not None:
                path = json_pointer((_FIELDS[key[0]], key[1]))
                self.require(key, False)
            item = {"code": "INVALID_ARGUMENT", "fieldPath": path, "message": message}
            if self.node:
                item["nodeId"] = self.node
            self.problems.setdefault((self.node, path, message), item)

    def lookup(self, path, value, tail):
        result = value.lookup(tail)
        self.sources[tuple(path)] = self.last_sources
        for key in self.last_sources:
            self.require(key, True)
        return result

    def read(self, path):
        scope = path[0]
        key = (scope, path[1]) if len(path) > 1 and scope != "prev" else (scope, None)
        self.last_read = key
        self.last_sources = frozenset()
        if scope == "runtime":
            raise _Deferred
        if key in self.produced and self.produced[key] is not _PARTIAL:
            result = self.produced[key]
            tail = path[1 if scope == "prev" else 2 :]
            while type(result) is dict and tail:
                result = result.get(tail[0], _RUNTIME)
                tail = tail[1:]
            if type(result) is dict or result is _RUNTIME:
                raise _Deferred(result)
            if isinstance(result, _Provided):
                self.last_sources = result.sources
                result = result.value
            return self.lookup(path, result, tail)
        if len(path) == 1 and any(root == scope for root, _ in self.produced):
            raise _Deferred
        self.last_sources = self.initial_sources(key)
        # Do not duplicate unrelated assets or large variable trees when only a
        # single field is read. The raw input is data, never another expression.
        if key not in self.frozen:
            raw = self.initial[scope]
            if key[1] is not None:
                if key[1] not in raw:
                    raise PathMissing(1)
                raw = raw[key[1]]
            self.frozen[key] = Value.freeze(raw)
        return self.lookup(path, self.frozen[key], path[1 if key[1] is None else 2 :])

    def source(self, expression=None):
        if type(expression) is dict and "$expr" in expression:
            path = tuple(expression["$expr"].get("path", ()))
            if path in self.sources:
                return self.sources[path]
        return frozenset().union(*self.sources.values())

    def bind(self, value):
        if type(value) is Value and self.sources and value.result_safe:
            sources = self.source()
            if sources:
                return _Provided(value, sources)
        return value

    def inspect(self, expression, optional=False):
        # The runtime evaluator handles raw literals, nested paths, coalescing and
        # short-circuiting. If a result is not known yet, check the other operands.
        def resolve(path):
            value = self.read(path)
            # The initial value is required on at least one path, but must not
            # short-circuit checks for another path where it has been replaced.
            op = expression.get("$expr", {}).get("op") if type(expression) is dict else None
            if self.produced.get(self.last_read) is _PARTIAL:
                self.partial = True
                if op != "path":
                    raise _Deferred
            if isinstance(value, _Handle) and op not in ("path", "coalesce"):
                raise _Deferred
            return value

        try:
            return evaluate_value(expression, resolve, checkpoint=self.checkpoint)
        except _Deferred as pending:
            if (
                pending.args
                and type(expression) is dict
                and expression.get("$expr", {}).get("op") == "path"
            ):
                return pending.args[0]
        except MissingPath:
            if not optional:
                self.fail("从所选节点启动缺少前置值或所需路径。", self.last_sources)
        except ExpressionError as error:
            if error.details["reason"] == "TYPE_MISMATCH":
                operand = expression
                for part in error.details["expressionPath"]:
                    operand = operand[part]
                self.fail("前置值类型与表达式要求不匹配。", self.source(operand))
            return _RUNTIME

        expected = ()
        if type(expression) is dict and "$expr" in expression:
            expr = expression["$expr"]
            op = expr["op"]
            optional |= op == "coalesce"
            if op in ("and", "or", "not"):
                expected = ("boolean",)
            elif op == "length":
                expected = ("string", "array")
            elif op not in ("equal", "notEqual", "coalesce", "path"):
                expected = ("number",)
            for child in expr.get("args", ()):
                self.sources.clear()
                value = self.inspect(child, optional)
                if expected and isinstance(value, Value) and value.kind not in expected:
                    self.fail("前置值类型与表达式要求不匹配。", self.source(child))
            return _RUNTIME
        if type(expression) is dict and "$literal" not in expression:
            children = expression.items()
        elif type(expression) is list:
            children = enumerate(expression)
        else:
            return _RUNTIME
        kept = {}
        for key, child in children:
            self.sources.clear()
            value = self.bind(self.inspect(child, optional))
            if _origin(value):
                kept[key] = value
        return kept or _RUNTIME

    def after(self, available, definite, possible):
        result = available.copy()
        for name in possible:
            self.checkpoint()
            key = ("run", name)
            known = result.get(key, _PARTIAL) is not _PARTIAL
            result[key] = _RUNTIME if known or name in definite else _PARTIAL
        return result

    def field(self, expression, resolved=None):
        self.sources.clear()
        self.partial = False
        value = self.inspect(expression)
        if resolved is not None and isinstance(value, Value):
            if next(schema_issues(resolved, value.raw(), self.checkpoint), None) is not None:
                self.fail("前置值类型或范围不符合动作参数要求。", self.source())
        if not _origin(value) and self.partial:
            return _RUNTIME
        return value

    def child_state(self, available, inputs, types):
        self.produced = available
        result = {}
        for key, value in available.items():
            if key[0] == "run":
                result[key] = value
        for name, expression in inputs.items():
            value = self.field(expression)
            expected = types.get(name)
            if (
                expected is not None
                and isinstance(value, Value)
                and not matches_type(value.raw(), expected)
            ):
                self.fail("子流程输入参数类型不匹配。", self.source(expression))
            # Only a proven handle in this run survives a transfer as a handle.
            result["inputs", name] = self.bind(value)
        return result

    def invoke(self, action, params, available, count, ref):
        definite, possible = self.writes.get(self.node, ((), ()))
        mode = params.get("mode")

        def condition(state):
            self.produced = state
            value = self.field(params["condition"], f"{ref}/properties/condition/oneOf/0")
            return value.data if isinstance(value, Value) and value.kind == "boolean" else None

        # The while condition runs before the first call. The until condition
        # observes the completed child's writes, even with a one-iteration limit.
        first = condition(available) if mode == "while" else True
        if first is False or (action == "flow.repeat" and count == 0):
            return (), ()
        resource = params["workflow"]
        types, required = self.child_parameters.get(resource, ({}, set()))
        if resource in self.child_parameters:
            names = params["inputs"].keys()
            if names - types.keys():
                self.fail("子流程包含未声明的输入参数。")
            if required - names:
                self.fail("子流程缺少必填输入参数。")
        state = self.child_state(available, params["inputs"], types)
        if action != "flow.call":
            # One post-iteration pass suffices: any subsequent writes to the
            # same names are already represented by unknown runtime values.
            after = self.after(available, definite, possible)
            repeat = count != 1
            if mode == "until":
                repeat &= condition(after) is not True
            elif mode == "while" and possible:
                repeat &= condition(after) is not False
            if repeat and possible:
                later = self.child_state(after, params["inputs"], types)
                state = merge_inherited(state, later, checkpoint=self.checkpoint)
        if self.on_call is not None:
            self.on_call(resource, state)
        if mode == "start" or first is None or (action == "flow.repeat" and count is None):
            definite = ()
        return definite, possible

    def visit(self, node, available):
        self.node, self.produced = node["id"], available
        action, params = node["action"], node["params"]
        ref = f"urn:deskweave:actions:1#/$defs/{action}/properties/params"
        fields = schema_contents(ref)["properties"]
        call = action in ("flow.call", "flow.repeat", "flow.loop")
        background = action == "flow.call" and params["mode"] == "start"
        assigned, count = _RUNTIME, None
        definite, possible = (), ()
        for path, expression in value_roots(ref, params, self.checkpoint):
            if call and path[0] in ("inputs", "condition"):
                continue
            resolved = None
            if len(path) == 1 and "oneOf" in fields[path[0]]:
                resolved = f"{ref}/properties/{path[0]}/oneOf/0"
            value = self.field(expression, resolved)
            if path == ("handle",) and action == "flow.join":
                if isinstance(value, _Handle):
                    definite, possible = value.definite, value.possible
                else:
                    self.fail("等待子流程需要本次运行已启动的后台调用。", self.source())
            if path == ("value",) and action == "data.assign":
                assigned = self.bind(value)
            if (
                path in (("count",), ("maxIterations",))
                and isinstance(value, Value)
                and value.kind == "number"
            ):
                count = value.data
        if call:
            definite, possible = self.invoke(action, params, available, count, ref)

        success = self.after(available, definite, possible)
        output = _RUNTIME
        if background:
            # A child may have an unrelated node with the same id as the creator.
            # Bind completion effects here, never look them up in a waiting frame.
            written, touched = self.writes.get(self.node, ((), ()))
            output = _Handle("", definite=frozenset(written), possible=frozenset(touched))
        if action == "data.assign":
            key = ("run" if params.get("scope") == "run" else "vars", params["name"])
            path = params.get("path", [])
            if path:
                try:
                    base = self.read(key)
                    base.updated(path, Value.freeze(None))
                except _Deferred:
                    pass
                except PathMissing:
                    self.fail("变量修改需要已存在的父路径和有效索引。", self.last_sources)
            # data.assign reports the written value, even for a nested path.
            if _origin(assigned):
                output = {"value": assigned}
            if path:
                assigned = _update(available.get(key), path, assigned)
            elif isinstance(assigned, Value) and assigned.kind in ("array", "object"):
                assigned = _RUNTIME
            success[key] = assigned
        success["prev", None] = output
        if "store" in node:
            success["vars", node["store"]] = output
        if action in ("flow.call", "flow.join", "flow.loop", "flow.repeat"):
            success["calls", self.node] = output
        return success, possible


def start_requirements(
    definition,
    entry,
    variables,
    shared,
    inputs,
    *,
    checkpoint,
    child_parameters=None,
    child_writes=None,
    inherited=None,
    on_call=None,
):
    """Return the variable requirements and diagnostics for a fresh root frame."""
    check = _Requirements(
        variables, shared, inputs, checkpoint, child_parameters, child_writes, inherited, on_call
    )
    nodes = {node["id"]: node for node in definition["nodes"]}
    incoming = {entry: merge_inherited(None, inherited or {}, checkpoint=checkpoint)}
    for identity in _order(nodes, entry, checkpoint):
        checkpoint()
        available = incoming.pop(identity)
        node = nodes[identity]
        success, possible = check.visit(node, available)
        for outlet, target in node["on"].items():
            if target is None:
                continue
            if outlet == "error":
                result = check.after(available, (), possible)
                result["prev", None] = _RUNTIME
            else:
                result = success
            if target not in incoming:
                incoming[target] = result
                continue
            previous = incoming[target]
            merged, memo = {}, {}
            for key in previous.keys() | result.keys():
                left, right = previous.get(key, _PARTIAL), result.get(key, _PARTIAL)
                merged[key] = _common(left, right, memo, checkpoint)
            incoming[target] = merged
    required = [
        {"kind": "variable", "name": name, "satisfied": satisfied}
        for name, satisfied in check.requirements.items()
    ]
    return required, list(check.problems.values())
