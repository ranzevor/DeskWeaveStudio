"""Resolve executable calls and inherited target slots for a selected root node."""

from __future__ import annotations

from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter

from deskweave.domain.start_requirements import (
    OUTPUT_ACTIONS,
    merge_inherited,
    reachable,
    return_origins,
    start_requirements,
)
from deskweave.errors import DeskWeaveError

_POSITION_KEYS = {
    "pointer.move": ("position",),
    "pointer.click": ("position",),
    "pointer.drag": ("from", "to"),
}


# (written on every successful return, possibly written before return or failure)
Writes = tuple[set[str], set[str]]


@dataclass(frozen=True, slots=True)
class SharedFlow:
    entry: str
    calls: dict[str, tuple[str, bool]]
    assignments: dict[str, str]
    exits: dict[str, tuple[tuple[str | None, ...], str | None]]

    def effects(self, children: dict[str, Writes], *, checking=False):
        result = {}
        for node, (revision, required) in self.calls.items():
            definite, possible = children[revision]
            if possible:
                # The expression checker decides whether a loop is entered or a
                # background call has been joined. A static summary cannot assume either.
                result[node] = (definite if required or checking else set(), possible)
        return result

    def summary(self, children: dict[str, Writes], checkpoint) -> Writes:
        calls = self.effects(children)
        possible = set(self.assignments.values())
        for _, writes in calls.values():
            possible.update(writes)
        if not possible:
            return set(), possible
        # Walk backwards, intersecting normal exits. The error edge can bypass
        # this node's writes even when the error handler itself returns normally.
        order = TopologicalSorter()
        for node, (success, error) in self.exits.items():
            checkpoint()
            order.add(node, *(s for s in (*success, error) if s is not None))
        definite = {None: set()}
        for node in order.static_order():
            checkpoint()
            success, error = self.exits[node]
            writes = set.intersection(*(definite[dest] for dest in success))
            if node in self.assignments:
                writes.add(self.assignments[node])
            if node in calls:
                writes.update(calls[node][0])
            if error is not None:
                writes.intersection_update(definite[error])
            definite[node] = writes
        return definite[self.entry], possible


def _must_call(action, params):
    if action == "flow.call":
        return params["mode"] == "wait"
    if action == "flow.loop":
        return params["mode"] == "until" or params["condition"] is True
    count = params["count"]
    if isinstance(count, dict):
        count = count.get("$literal")
    return type(count) in (int, float) and count >= 1


@dataclass(frozen=True, slots=True)
class ProgramUse:
    actions: set[str]
    links: dict[str, str]
    targets: dict[str, str]
    required: set[str]
    location_actions: set[str]
    trajectories: tuple[tuple[str, str, str], ...]
    parameters: tuple[dict[str, str], set[str]]
    flow: SharedFlow

    @property
    def children(self):
        return set(self.links.values())


@dataclass(frozen=True, slots=True)
class StartScope:
    actions: set[str]
    targets: set[str]
    incompatible: set[str]
    location_actions: set[str]
    revisions: set[str]
    caller_order: tuple[str, ...]
    writes: dict[str, Writes]


def program_use(definition, bindings, *, entry=None, checkpoint):
    """Children enter normally. Only the root starts in the middle of its graph."""
    selected = None if entry is None else reachable(definition, entry, checkpoint=checkpoint)
    actions, links, locations = set(), {}, set()
    trajectories = []
    calls, assignments, exits = {}, {}, {}
    targets = {key: spec["kind"] for key, spec in definition["targets"].items()}
    required = set()
    if entry is None:
        # The executor checks declared required slots on entry to every child frame.
        required.update(k for k, spec in definition["targets"].items() if spec["required"])
    for node in definition["nodes"]:
        checkpoint()
        if selected is not None and node["id"] not in selected:
            continue
        action, params = node["action"], node["params"]
        actions.add(action)
        if "target" in params:
            required.add(params["target"])
        if action == "input.trajectory":
            trajectories.append(
                (
                    params["trajectory"],
                    targets[params["target"]],
                    params.get("displayMapping", {}).get("mode", "original"),
                )
            )
        if action == "data.assign" and params.get("scope") == "run":
            assignments[node["id"]] = params["name"]
        if action in {"flow.call", "flow.repeat", "flow.loop"}:
            binding = bindings.get(params["workflow"])
            if not binding or binding.get("kind") != "workflow" or not binding.get("revision"):
                raise DeskWeaveError("DEPENDENCY_MISMATCH", "调用节点没有固定的子流程版本。")
            links[params["workflow"]] = binding["revision"]
            calls[node["id"]] = binding["revision"], _must_call(action, params)
        for key in _POSITION_KEYS.get(action, ()):
            position = params[key]
            if position.get("$literal", position).get("kind") == "location":
                locations.add(action)
    params = definition["parameters"]
    types = {k: spec["type"] for k, spec in params.items()}
    mandatory = {k for k, spec in params.items() if spec["required"] and "default" not in spec}
    if entry is None and (assignments or calls):
        for node in definition["nodes"]:
            checkpoint()
            edges = node["on"]
            outlets = ("yes", "no") if node["action"] == "logic.branch" else ("next",)
            exits[node["id"]] = tuple(edges.get(k) for k in outlets), edges.get("error")
    flow = SharedFlow(entry or definition["entry"], calls, assignments, exits)
    return ProgramUse(
        actions, links, targets, required, locations, tuple(trajectories), (types, mandatory), flow
    )


def selected_requirements(variables, shared, inputs, *, scope, programs, read, checkpoint):
    """Propagate shared state from each call site before visiting its child version."""
    # Compute reusable shapes bottom-up. Each caller binds its own arguments,
    # never the merged arguments used to check the child's preconditions.
    summaries = {}
    signals = bool(scope.actions & {"flow.break", "flow.continue"})
    if "flow.join" in scope.actions or signals:
        for revision in reversed(scope.caller_order[1:]):
            checkpoint()
            use = programs[revision]
            # A helper may publish a handle and end without a return node.
            # A successful join inside that helper can make a possible write definite.
            # A synchronous call may also forward a loop signal without
            # reaching the rest of the calling frame.
            if (
                use.actions & OUTPUT_ACTIONS
                or scope.writes[revision][1]
                or (signals and "flow.call" in use.actions)
            ):
                summaries[revision] = return_origins(
                    read(revision),
                    child_returns={k: summaries.get(v) for k, v in use.links.items()},
                    child_writes=use.flow.effects(scope.writes, checking=True),
                    checkpoint=checkpoint,
                )
    pending, required, diagnostics = {}, {}, {}
    for index, revision in enumerate(scope.caller_order):
        checkpoint()
        if index and revision not in pending:
            continue
        definition = read(revision)
        use = programs[revision]

        def collect(resource, state, *, links=use.links):
            target = links[resource]
            if target in pending:
                state = merge_inherited(pending[target], state, checkpoint=checkpoint)
            pending[target] = state

        local = definition["variables"] if index else variables
        arguments = (
            {k: p["default"] for k, p in definition["parameters"].items() if "default" in p}
            if index
            else inputs
        )
        needs, problems = start_requirements(
            definition,
            use.flow.entry,
            local,
            shared,
            arguments,
            checkpoint=checkpoint,
            child_parameters={key: programs[child].parameters for key, child in use.links.items()},
            child_writes=use.flow.effects(scope.writes, checking=True),
            inherited=pending.pop(revision, None),
            on_call=collect,
            child_returns={k: summaries.get(v) for k, v in use.links.items()},
        )
        for item in needs:
            name = item["name"]
            required[name] = required.get(name, True) and item["satisfied"]
        for problem in problems:
            # Field paths already refer to the root request. A child node id is
            # only meaningful in its own revision and may name a different root node.
            if index:
                problem.pop("nodeId", None)
            key = problem.get("nodeId"), problem["fieldPath"], problem["message"]
            diagnostics.setdefault(key, problem)
    return [
        {"name": key, "kind": "variable", "satisfied": ok} for key, ok in required.items()
    ], list(diagnostics.values())


def start_scope(revision, programs, *, checkpoint):
    """Keep the full dependency manifest, but compute effects only for reachable calls."""
    order = TopologicalSorter()
    pending, reached, actions, locations = {revision}, set(), set(), set()
    while pending:
        checkpoint()
        current = pending.pop()
        if current not in programs:
            raise DeskWeaveError("DEPENDENCY_MISMATCH", "调用的子流程未包含在固定版本中。")
        item = programs[current]
        reached.add(current)
        actions.update(item.actions)
        locations.update(item.location_actions)
        order.add(current, *item.children)
        pending.update(item.children - reached)
    needed, incompatible = {}, set()
    writes = {}
    try:
        ordered = tuple(order.static_order())
        for current in ordered:
            checkpoint()
            item = programs[current]
            if current != revision:
                writes[current] = item.flow.summary(writes, checkpoint)
            slots = needed[current] = item.required.copy()
            for child in item.children:
                checkpoint()
                for slot in needed[child]:
                    if item.targets.get(slot) != programs[child].targets.get(slot):
                        incompatible.add(slot)
                    else:
                        slots.add(slot)
    except CycleError as error:
        raise DeskWeaveError("INVALID_WORKFLOW", "固定流程的调用关系形成循环。") from error
    return StartScope(
        actions,
        needed[revision],
        incompatible,
        locations,
        reached,
        tuple(reversed(ordered)),
        writes,
    )
