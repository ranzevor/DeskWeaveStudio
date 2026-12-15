"""Check a selected entry against the values available in a new run."""

from __future__ import annotations

from dataclasses import dataclass, field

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


OUTPUT_ACTIONS = frozenset({"flow.return", "flow.break", "flow.continue"})
_FIELDS = {"vars": "initialVariables", "run": "runVariables", "inputs": "inputs"}
_RUNTIME = object()
_PARTIAL = object()


@dataclass(frozen=True, slots=True, kw_only=True)
class _Handle(Value):
    """A symbolic string. Only a reachable background call can produce one."""

    definite: frozenset[str]
    possible: frozenset[str]
    output: object = _RUNTIME
    creation: object = field(default_factory=object)
    frames: tuple[dict, ...] = ()

    def bound(self, bindings):
        return _Handle(
            "",
            definite=self.definite,
            possible=self.possible,
            output=_Returned(self.output, bindings) if self.output is not _RUNTIME else _RUNTIME,
            creation=self.creation,
            frames=self.frames + bindings,
        )

    @property
    def invocation(self):
        # Keep the handle itself alongside this key so its frames stay alive.
        # Equal arguments at different call sites do not identify the same task.
        return self.creation, tuple(map(id, self.frames))

    def matches(self, other):
        return isinstance(other, _Handle) and self.invocation == other.invocation


@dataclass(frozen=True, slots=True)
class _PendingWrite:
    """Only the matching join can establish this background writer's result."""

    owner: _Handle
    value: object


@dataclass(frozen=True, slots=True)
class _Completion:
    """Origins shared by all successful exits, before binding call arguments."""

    output: dict | _Returned | _Record
    shared: dict
    pending: dict[str, _PendingWrite]
    definite: frozenset[str]
    possible: frozenset[str]


@dataclass(frozen=True, slots=True)
class _Provided:
    """Static value forwarded from one or more initial fields of the root run."""

    value: Value
    sources: frozenset[tuple[str, str]]


@dataclass(frozen=True, slots=True)
class _Parameter:
    """A path relative to a particular invocation's arguments or shared state."""

    path: tuple


@dataclass(frozen=True, slots=True)
class _Record:
    """Alternative records at a merge, plus fields replaced after that merge."""

    sources: tuple
    writes: dict


@dataclass(frozen=True, slots=True)
class _Returned:
    """An immutable return shape and its nested call-site bindings."""

    shape: dict | _Record | _Returned
    bindings: tuple[dict, ...]


def _select(result, tail, checkpoint, *, symbolic):
    # Only intersect fields that are actually read. The same record may reach
    # the read through many branches of a diamond with identical bindings.
    pending = [(result, tuple(tail), ())]
    seen, memo, selected = set(), {}, None
    while pending:
        value, rest, bindings = _follow(*pending.pop(), checkpoint, symbolic)
        if isinstance(value, _Record) and rest:
            key = id(value), rest, tuple(map(id, bindings))
            if key not in seen:
                seen.add(key)
                pending.extend((source, rest, bindings) for source in value.sources)
            continue
        if not pending and selected is None:
            return value, rest
        if rest:
            return _RUNTIME, ()
        selected = value if selected is None else _common(selected, value, memo, checkpoint)
        if selected is _RUNTIME:
            break
    return selected, ()


def _follow(result, tail, bindings, checkpoint, symbolic):
    while True:
        checkpoint()
        if isinstance(result, _Returned):
            bindings = result.bindings + bindings
            if len(bindings) > 32:  # Maximum workflow call depth.
                return _RUNTIME, (), ()
            result = result.shape
        elif isinstance(result, _Parameter):
            path = result.path
            if not bindings:
                if len(path) + len(tail) > 66:  # Two context names plus JSON depth.
                    return _RUNTIME, (), ()
                return _Parameter(path + tail), (), ()
            state, bindings = bindings[0], bindings[1:]
            if len(path) == 1:
                if not tail:
                    result = {k: v for (root, k), v in state.items() if root == path[0]}
                    continue
                path, tail = path + tail[:1], tail[1:]
            if (
                path[:2] not in state
                and path[0] == "run"
                and ("run", None) not in state
                and (bindings or symbolic)
            ):
                result = _Parameter(path)
                continue
            result = state.get(path[:2], _RUNTIME)
            if result is _PARTIAL:
                return _RUNTIME, (), ()
            tail = path[2:] + tail
        elif isinstance(result, _Record) and tail:
            if tail[0] not in result.writes:
                return result, tail, bindings
            result = result.writes[tail[0]]
            tail = tail[1:]
        elif type(result) is dict and tail:
            result = result.get(tail[0], _RUNTIME)
            tail = tail[1:]
        elif isinstance(result, _Handle) and bindings:
            return result.bound(bindings), tail, ()
        elif isinstance(result, (dict, _Record)) and bindings:
            return _Returned(result, bindings), (), ()
        else:
            return result, tail, ()


class _Deferred(Exception):
    """A reachable node, rather than an initial value, supplies this operand."""


# Retain proven handles and source fields without expanding an entire result
# after each assignment. Unmodified subtrees are shared.
def _origin(value):
    return isinstance(value, (_Handle, _Provided, _Parameter, _Returned, _Record, dict))


def _update(current, path, value, checkpoint):
    if not path:
        return value if _origin(value) else _RUNTIME
    key, *tail = path
    if isinstance(current, (_Record, _Returned, _Parameter)):
        record = current if isinstance(current, _Record) else _Record((current,), {})
        writes = record.writes.copy()
        child = None
        if tail:
            child, rest = _select(current, (key,), checkpoint, symbolic=True)
            if rest:
                child = None
        # An ordinary replacement must mask the old field even without an origin.
        writes[key] = _update(child, tail, value, checkpoint)
        return _Record(record.sources, writes)
    children = current.copy() if type(current) is dict else {}
    replacement = _update(children.get(key), tail, value, checkpoint)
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
    if isinstance(left, _Parameter) and isinstance(right, _Parameter) and left == right:
        return left
    if isinstance(left, _Handle) and isinstance(right, _Handle):
        if left.matches(right):
            return left
        return _Handle(
            "",
            definite=left.definite & right.definite,
            possible=left.possible | right.possible,
            output=_common(left.output, right.output, memo, checkpoint, depth + 1),
        )
    if isinstance(left, _Provided) and isinstance(right, _Provided):
        if left.value.kind == right.value.kind and left.value == right.value:
            return _Provided(left.value, left.sources | right.sources)
    if type(left) is Value and type(right) is Value and left.kind == right.kind and left == right:
        return left
    if isinstance(left, (dict, _Record, _Returned)) and isinstance(
        right, (dict, _Record, _Returned)
    ):
        if type(left) is not dict or type(right) is not dict:
            return _Record((left, right), {})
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


def _intersection(left, right, checkpoint):
    """Facts common to exits with the same continuation."""
    if left is None or right is None:
        return left or right
    memo = {}
    output = _common(left.output, right.output, memo, checkpoint)
    shared = _common(left.shared, right.shared, memo, checkpoint)
    return _Completion(
        output if _origin(output) else {},
        shared if type(shared) is dict else {},
        {k: v for k, v in left.pending.items() if right.pending.get(k) is v},
        left.definite & right.definite,
        left.possible | right.possible,
    )


def merge_inherited(previous, incoming, *, checkpoint):
    """Merge two call sites, retaining only child-visible facts common to both."""
    merged, memo = {}, {}
    for key in incoming.keys() | (previous or {}).keys():
        checkpoint()
        if key[0] not in ("run", "inputs", "writer"):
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
        child_returns,
        summarizing=False,
    ):
        self.on_call = on_call
        self.child_returns = child_returns or {}
        self.summarizing = summarizing
        self.exits = {}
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
            if summarizing or (scope == "run" and inherited is not None):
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
            result, tail = _select(result, tail, self.checkpoint, symbolic=self.summarizing)
            if isinstance(result, (dict, _Returned, _Parameter, _Record)) or result is _RUNTIME:
                raise _Deferred(result)
            if isinstance(result, _Provided):
                self.last_sources = result.sources
                result = result.value
            return self.lookup(path, result, tail)
        if (
            self.summarizing
            and key not in self.produced
            and (scope == "inputs" or (scope == "run" and len(path) > 1))
        ):
            raise _Deferred(_Parameter(tuple(path)))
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
            op = expression.get("$expr", {}).get("op") if type(expression) is dict else None
            try:
                value = self.read(path)
            except PathMissing:
                # A write on just one incoming edge can shadow a coalesce fallback.
                if op != "path" and self.produced.get(self.last_read) is _PARTIAL:
                    raise _Deferred from None
                raise
            # The initial value is required on at least one path, but must not
            # short-circuit checks for another path where it has been replaced.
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

    def after(self, available, definite, possible, shared=None, *, started=None, joined=None):
        result = available.copy()
        for name in possible:
            self.checkpoint()
            key, pending = ("run", name), ("writer", name)
            known = result.get(key, _PARTIAL) is not _PARTIAL
            value = _RUNTIME if known or name in definite else _PARTIAL
            writer = result.get(pending)
            completed = result.pop(("completed", name), None)
            if started is not None:
                result[pending] = (
                    _PendingWrite(started, shared.get(name, _RUNTIME))
                    if writer is None
                    else _RUNTIME
                )
            elif isinstance(writer, _PendingWrite) and writer.owner.matches(joined):
                del result[pending]
                if name in definite:
                    value = writer.value
            elif isinstance(writer, _PendingWrite):
                # A later write can win even if the background call is joined next.
                result[pending] = _PendingWrite(writer.owner, _RUNTIME)
            elif writer is None:
                if isinstance(completed, _PendingWrite) and completed.owner.matches(joined):
                    if name in definite:
                        value = completed.value
                elif shared and isinstance(shared.get(name), _PendingWrite):
                    # The enclosing call has collected this writer. A matching
                    # join can prove its result until the next possible write.
                    result["completed", name] = shared[name]
                elif shared and name in definite:
                    value = shared.get(name, value)
            result[key] = value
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
            elif key[0] == "writer":
                result[key] = _RUNTIME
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

    def bind_exit(self, summary, bindings, *, pending):
        output = _Returned(summary.output, (bindings,)) if summary.output else None
        writers = summary.pending if pending else {}
        fields = summary.shared
        if writers:
            fields = {**fields, **{k: writer.value for k, writer in writers.items()}}
        shape = _Returned(fields, (bindings,))
        shared = {}
        for name in fields:
            value, tail = _select(shape, (name,), self.checkpoint, symbolic=self.summarizing)
            if not tail and _origin(value):
                if name in writers:
                    value = _PendingWrite(writers[name].owner.bound((bindings,)), value)
                shared[name] = value
        return output, shared

    def invoke(self, action, params, available, count, ref):
        definite, possible = self.writes.get(self.node, ((), ()))
        failure_writes = possible
        mode = params.get("mode")

        def condition(state):
            self.produced = state
            value = self.field(params["condition"], f"{ref}/properties/condition/oneOf/0")
            return value.data if isinstance(value, Value) and value.kind == "boolean" else None

        # The while condition runs before the first call. The until condition
        # observes the completed child's writes, even with a one-iteration limit.
        first = condition(available) if mode == "while" else True
        if first is False or (action == "flow.repeat" and count == 0):
            return available.copy(), _RUNTIME, ()
        # A zero-iteration loop has no lastOutput. Only the successful path
        # of an invocation known to run can publish its final child's handles.
        guaranteed = first is True and (
            action != "flow.repeat" or (count is not None and count > 0)
        )
        resource = params["workflow"]
        exits = self.child_returns.get(resource) or {}
        summary = exits.get("flow.return")
        continuing = None
        if action != "flow.call":
            # Only the owning loop consumes a signal. Break bypasses both
            # the postcondition and the next iteration's arguments.
            continuing = _intersection(summary, exits.get("flow.continue"), self.checkpoint)
            summary = _intersection(continuing, exits.get("flow.break"), self.checkpoint)
        if summary:
            definite = summary.definite
            # A live background writer can still fail after modifying run state.
            if mode != "start":
                possible = summary.possible
        types, required = self.child_parameters.get(resource, ({}, set()))
        if resource in self.child_parameters:
            names = params["inputs"].keys()
            if names - types.keys():
                self.fail("子流程包含未声明的输入参数。")
            if required - names:
                self.fail("子流程缺少必填输入参数。")
        state = self.child_state(available, params["inputs"], types)
        if action != "flow.call" and (not exits or continuing):
            # One post-iteration pass suffices: any subsequent writes to the
            # same names are already represented by unknown runtime values.
            written, touched = (
                (continuing.definite, continuing.possible) if continuing else (definite, possible)
            )
            after = self.after(available, written, touched)
            repeat = count != 1
            if mode == "until":
                repeat &= condition(after) is not True
            elif mode == "while" and touched:
                repeat &= condition(after) is not False
            if repeat and touched:
                later = self.child_state(after, params["inputs"], types)
                state = merge_inherited(state, later, checkpoint=self.checkpoint)
        if self.on_call is not None:
            self.on_call(resource, state)
        if mode == "wait" and exits:
            # A signalled child terminates this frame without writing the
            # call's store or running its normal successor. Errors still route.
            if self.summarizing:
                for kind, signal in exits.items():
                    if kind != "flow.return":
                        result, writes = self.bind_exit(signal, state, pending=True)
                        success = self.after(available, signal.definite, signal.possible, writes)
                        self.collect(kind, result or {}, success)
            if summary is None:
                return None, _RUNTIME, failure_writes
        output, shared = _RUNTIME, {}
        if summary:
            # Background arguments are captured at spawn, but shared reads can
            # race the caller. Never bind those reads to the old run values.
            bindings = state
            if mode == "start":
                bindings = {k: v for k, v in state.items() if k[0] == "inputs"}
                # A nested lazy field must not fall through to an outer caller's run.
                bindings["run", None] = _RUNTIME
            returned, shared = self.bind_exit(
                summary, bindings, pending=guaranteed and mode != "start"
            )
            if guaranteed and returned:
                output = returned if action == "flow.call" else {"lastOutput": returned}
        if mode == "start":
            # Keep the creator's effects and bindings even when another frame joins.
            output = _Handle(
                "", definite=frozenset(definite), possible=frozenset(possible), output=output
            )
        if mode == "start" or not guaranteed:
            definite = ()
        success = self.after(
            available, definite, possible, shared, started=output if mode == "start" else None
        )
        return success, output, failure_writes

    def collect(self, kind, returned, success):
        # Summaries start with no run bindings, so only writes on paths
        # reaching this exit count. A signal may skip later assignments.
        touched = {name: value for (scope, name), value in success.items() if scope == "run"}
        shared = {name: value for name, value in touched.items() if _origin(value)}
        pending = {
            name: write
            for (scope, name), write in success.items()
            if scope in ("writer", "completed")
            and isinstance(write, _PendingWrite)
            and _origin(write.value)
        }
        current = _Completion(
            returned,
            shared,
            pending,
            frozenset(k for k, v in touched.items() if v is not _PARTIAL),
            frozenset(touched),
        )
        self.exits[kind] = _intersection(self.exits.get(kind), current, self.checkpoint)

    def visit(self, node, available):
        self.node, self.produced = node["id"], available
        action, params = node["action"], node["params"]
        ref = f"urn:deskweave:actions:1#/$defs/{action}/properties/params"
        fields = schema_contents(ref)["properties"]
        call = action in ("flow.call", "flow.repeat", "flow.loop")
        assigned, count, output = _RUNTIME, None, _RUNTIME
        definite, possible = (), ()
        returned, joined = {}, None
        for path, expression in value_roots(ref, params, self.checkpoint):
            if call and path[0] in ("inputs", "condition"):
                continue
            resolved = None
            if len(path) == 1 and "oneOf" in fields[path[0]]:
                resolved = f"{ref}/properties/{path[0]}/oneOf/0"
            value = self.field(expression, resolved)
            if self.summarizing and action in OUTPUT_ACTIONS and _origin(value):
                returned[path[1]] = value
            if path == ("handle",) and action == "flow.join":
                if isinstance(value, _Handle):
                    joined, output = value, value.output
                    # A later join reads the same outcome without repeating the
                    # writer's effects or restoring a field since overwritten.
                    if not value.matches(available.get(("joined", value.invocation))):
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
            success, output, possible = self.invoke(action, params, available, count, ref)
            if success is None:
                return None, possible
        else:
            success = self.after(available, definite, possible, joined=joined)
        if joined is not None and joined.possible:
            success["joined", joined.invocation] = joined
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
                current = available.get(key)
                if self.summarizing and key[0] == "run" and key not in available:
                    current = _Parameter(key)
                assigned = _update(current, path, assigned, self.checkpoint)
            elif isinstance(assigned, Value) and assigned.kind in ("array", "object"):
                assigned = _RUNTIME
            if key[0] == "run" and ("writer", key[1]) in available:
                success = self.after(available, {key[1]}, {key[1]})
            else:
                success[key] = assigned
            if key[0] == "run":
                success.pop(("completed", key[1]), None)
        if self.summarizing:
            outlets = ("yes", "no") if action == "logic.branch" else ("next",)
            # An implicit end still publishes the last assignment to run state.
            if action in OUTPUT_ACTIONS or any(node["on"].get(k) is None for k in outlets):
                self.collect(
                    action if action in OUTPUT_ACTIONS else "flow.return", returned, success
                )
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
    child_returns=None,
):
    """Return the variable requirements and diagnostics for a fresh root frame."""
    check = _Requirements(
        variables,
        shared,
        inputs,
        checkpoint,
        child_parameters,
        child_writes,
        inherited,
        on_call,
        child_returns,
    )
    _walk(check, definition, entry, inherited, checkpoint)
    required = [
        {"kind": "variable", "name": name, "satisfied": satisfied}
        for name, satisfied in check.requirements.items()
    ]
    return required, list(check.problems.values())


def return_origins(definition, *, child_returns, child_writes, checkpoint):
    """Keep separate origins for ordinary returns and each loop signal."""
    check = _Requirements(
        definition.get("variables", {}),
        {},
        {},
        checkpoint,
        None,
        child_writes,
        {},
        None,
        child_returns,
        summarizing=True,
    )
    _walk(check, definition, definition["entry"], {}, checkpoint)
    return check.exits


def _walk(check, definition, entry, inherited, checkpoint):
    nodes = {node["id"]: node for node in definition["nodes"]}
    incoming = {entry: merge_inherited(None, inherited or {}, checkpoint=checkpoint)}
    for identity in _order(nodes, entry, checkpoint):
        checkpoint()
        available = incoming.pop(identity, None)
        if available is None:
            continue
        node = nodes[identity]
        success, possible = check.visit(node, available)
        for outlet, target in node["on"].items():
            if target is None or (success is None and outlet != "error"):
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
