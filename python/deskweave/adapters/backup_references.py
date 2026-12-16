"""Check persisted workflow versions and run plans without opening a workspace."""

from collections import ChainMap
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter

from deskweave.adapters.dependencies import MAX_BINDINGS, AssetVersion, WorkflowVersion
from deskweave.contracts import validate
from deskweave.domain.frozen import Value
from deskweave.domain.runs import run_permissions, validate_snapshot
from deskweave.domain.start_requirements import reachable
from deskweave.domain.start_scope import ProgramUse, program_use, selected_requirements, start_scope
from deskweave.domain.values import matches_type, validate_result
from deskweave.domain.workflow import validate_workflow
from deskweave.errors import DeskWeaveError
from deskweave.json import digest


@dataclass(slots=True)
class _Revision:
    workflow_id: str
    definition_hash: str
    dependencies_hash: str
    children: set[str]
    assets: set[str]
    use: ProgramUse
    nodes: set[str]
    binding_count: int
    input_types: dict[str, str]
    required_inputs: set[str]
    sensitive_inputs: set[str]
    variables_hash: str

    def check_inputs(self, inputs):
        if (
            type(inputs) is not dict
            or not self.required_inputs <= inputs.keys() <= self.input_types.keys()
            or any(not matches_type(raw, self.input_types[key]) for key, raw in inputs.items())
        ):
            raise _invalid_plan()
        return self.sensitive_inputs & inputs.keys()

    def manifest(self, revision, byte_length):
        return WorkflowVersion(
            self.workflow_id,
            revision,
            self.definition_hash,
            byte_length(self.definition_hash),
            self.dependencies_hash,
            byte_length(self.dependencies_hash),
        ).manifest()


def check_bindings(db, read_document, checkpoint):
    # Validate every version, including historical revisions no run currently uses.
    graph = {}
    order = TopologicalSorter()
    for revision, workflow, name, definition_hash, dependencies_hash in db.execute(
        "SELECT id,workflow_id,name,definition_hash,dependencies_hash FROM revision"
    ):
        checkpoint()
        definition = read_document(definition_hash)
        if validate_workflow(definition, checkpoint=checkpoint) or (
            definition["id"],
            definition["name"],
        ) != (workflow, name):
            raise DeskWeaveError("STORAGE_CORRUPT", "流程定义与保存的版本不一致。")
        bindings = read_document(dependencies_hash)
        validate("urn:deskweave:dependencies:1", bindings, checkpoint=checkpoint)
        resources = definition["resources"]
        if bindings.keys() != resources.keys():
            raise DeskWeaveError("STORAGE_CORRUPT", "流程资源与依赖绑定不一致。")
        workflows, assets = set(), set()
        for key, item in bindings.items():
            checkpoint()
            # Embedded definitions are accepted on save, then normalized to version references.
            if item["kind"] != resources[key]["kind"] or "definition" in item:
                raise DeskWeaveError("STORAGE_CORRUPT", "流程依赖类型或版本引用格式无效。")
            if item["kind"] == "workflow":
                workflows.add((item["workflowId"], item["revision"]))
            else:
                assets.add((item["assetId"], item["assetVersion"], item["kind"], item["sha256"]))
        if workflows != set(
            db.execute(
                "SELECT r.workflow_id,r.id FROM revision_workflow_ref t "
                "JOIN revision r ON r.id=t.target_revision WHERE t.revision_id=?",
                (revision,),
            )
        ) or assets != set(
            db.execute(
                "SELECT v.asset_id,v.id,a.kind,v.content_hash FROM revision_asset_ref t "
                "JOIN asset_version v ON v.id=t.asset_version JOIN asset a ON a.id=v.asset_id "
                "WHERE t.revision_id=?",
                (revision,),
            )
        ):
            raise DeskWeaveError("STORAGE_CORRUPT", "流程依赖与固定版本不一致。")
        children = {version for _, version in workflows}
        order.add(revision, *children)
        parameters = definition["parameters"]
        graph[revision] = _Revision(
            workflow,
            definition_hash,
            dependencies_hash,
            children,
            {item[1] for item in assets},
            program_use(definition, bindings, checkpoint=checkpoint),
            {node["id"] for node in definition["nodes"]},
            len(bindings),
            input_types={k: v["type"] for k, v in parameters.items()},
            required_inputs={k for k, v in parameters.items() if v["required"] or "default" in v},
            sensitive_inputs={k for k, v in parameters.items() if v["sensitive"]},
            variables_hash=digest(definition["variables"], checkpoint=checkpoint),
        )
    try:
        order.prepare()
    except CycleError as error:
        raise DeskWeaveError("STORAGE_CORRUPT", "流程版本之间存在循环依赖。") from error
    return graph


def _invalid_plan():
    return DeskWeaveError("STORAGE_CORRUPT", "运行计划与固定流程或资产版本不一致。")


def _check_root(plan, root, contract, checkpoint, scope):
    state = plan["initialState"]
    targets = root["targets"]
    if (
        root.get("kind", "workflow") != "workflow"
        or plan["name"] != root["name"]
        or plan["root"]["entry"] not in contract.nodes
        or not plan["targets"].keys() <= targets.keys()
        or not root.get("runVariables", {}).keys() <= state["runVariables"].keys()
        or any(value > root["limits"][key] for key, value in plan["limits"].items())
    ):
        raise _invalid_plan()
    if scope is None:
        if (
            plan["root"]["entry"] != root["entry"]
            or digest(state["variables"], checkpoint=checkpoint) != contract.variables_hash
        ):
            raise _invalid_plan()
    else:
        if (
            not root["variables"].keys() <= state["variables"].keys()
            or scope.incompatible
            or not scope.targets <= plan["targets"].keys()
        ):
            raise _invalid_plan()
    if contract.check_inputs(state["inputs"]) != set(state["sensitiveInputs"]):
        raise _invalid_plan()
    for key, spec in targets.items():
        if key in plan["targets"]:
            if plan["targetKinds"][key] != spec["kind"]:
                raise _invalid_plan()
        elif scope is None and spec["required"]:
            raise _invalid_plan()


def _check_closure(db, run, revision, plan, graph, checkpoint, byte_length, scope):
    # Neither the plan nor the run indexes establish reachability. Both must describe
    # exactly the versions reached through the root's checked immutable bindings.
    workflows = {item["revision"]: item for item in plan["workflows"]}
    assets = {item["assetVersion"]: item for item in plan["assets"]}
    if len(workflows) != len(plan["workflows"]):
        raise _invalid_plan()
    pending, reached, versions, actions = {revision}, set(), set(), set()
    count = 0
    while pending:
        checkpoint()
        current = pending.pop()
        node = graph[current]
        if workflows.get(current) != node.manifest(current, byte_length):
            raise _invalid_plan()
        count += node.binding_count
        if count > MAX_BINDINGS:
            raise _invalid_plan()
        reached.add(current)
        pending.update(node.children - reached)
        versions.update(node.assets)
        if scope is None:
            actions.update(node.use.actions)
    if scope is not None:
        actions = scope.actions
    if (
        reached != workflows.keys()
        or versions != assets.keys()
        or set(plan["requiredPermissions"]) != run_permissions(actions, has_assets=bool(versions))
    ):
        raise _invalid_plan()
    for (identity,) in db.execute(
        "SELECT revision_id FROM run_workflow_ref WHERE run_id=?", (run,)
    ):
        checkpoint()
        if workflows.pop(identity, None) is None:
            raise _invalid_plan()
    for asset, version, kind, sha, size, media in db.execute(
        "SELECT v.asset_id,v.id,a.kind,v.content_hash,v.byte_length,v.media_type "
        "FROM run_asset_ref t JOIN asset_version v ON v.id=t.asset_version "
        "JOIN asset a ON a.id=v.asset_id WHERE t.run_id=?",
        (run,),
    ):
        checkpoint()
        item = AssetVersion(asset, version, kind, sha, size, media)
        if size != byte_length(sha) or assets.pop(version, None) != item.manifest():
            raise _invalid_plan()
    if workflows or assets:
        raise _invalid_plan()
    return reached


def _check_frames(db, run, root_frame, plan, revisions, graph, checkpoint, root_nodes, uses):
    root_state = digest(plan["initialState"], checkpoint=checkpoint)
    needs_origin = plan["formatVersion"] == "1.1"
    for (
        frame,
        parent,
        workflow,
        revision,
        state,
        caller,
        owner,
        version,
        node,
        status,
    ) in db.execute(
        "SELECT f.id,f.parent_id,f.workflow_id,f.revision_id,f.state_hash,p.revision_id,"
        "e.run_id,v.version,v.node_id,v.state FROM frame f "
        "JOIN run_frame_version v ON v.run_id=f.run_id AND v.frame_id=f.id "
        "LEFT JOIN frame p ON p.run_id=f.run_id AND p.id=f.parent_id AND p.sequence<f.sequence "
        "LEFT JOIN execution_frame e ON e.frame_id=f.id WHERE f.run_id=?",
        (run,),
    ):
        checkpoint()
        if (
            revision not in revisions
            or graph[revision].workflow_id != workflow
            or node not in (root_nodes if frame == root_frame else graph[revision].nodes)
            or (owner is not None and owner != run)
            or (version == 0 and (frame != root_frame or node != plan["root"]["entry"]))
        ):
            raise DeskWeaveError("STORAGE_CORRUPT", "调用帧或历史节点与运行计划不一致。")
        if frame == root_frame:
            if version == 0 and needs_origin:
                if status != "queued":
                    raise _invalid_plan()
                needs_origin = False
            if parent is not None or revision != plan["root"]["revision"] or state != root_state:
                raise DeskWeaveError("STORAGE_CORRUPT", "根调用帧与运行初始状态不一致。")
        elif owner is None or caller not in revisions or revision not in uses[caller].children:
            # Only an actual call, loop or repeat node can create a child frame.
            raise DeskWeaveError("STORAGE_CORRUPT", "子调用帧与父流程的调用目标不一致。")
    if needs_origin:
        raise _invalid_plan()


def _check_initial_values(db, run, root_frame, plan, parameters, checkpoint):
    initial = plan["initialState"]
    scopes = {
        (root_frame, "inputs"): initial["inputs"],
        (root_frame, "local"): initial["variables"],
        ("", "shared"): initial["runVariables"],
    }
    sensitive = set(initial["sensitiveInputs"])
    count = 0
    for frame, scope, name, version, value_hash, labels_hash in db.execute(
        "SELECT frame_id,scope,name,version,value_hash,labels_hash FROM execution_value "
        "WHERE run_id=? AND (version=0 OR (frame_id=? AND scope='inputs'))",
        (run, root_frame),
    ):
        checkpoint()
        entries = scopes.get((frame, scope))
        if entries is None or name not in entries:
            raise DeskWeaveError("STORAGE_CORRUPT", "运行初始变量的归属或名称不一致。")
        raw = entries[name]
        value = Value.freeze(raw).marked(scope == "inputs" and name in sensitive)
        if version == 0:
            count += 1
        else:
            # Attachment adds a declared type to root inputs without changing their contents.
            value = value.declared(parameters[name]["type"])
        if value_hash != digest(raw, checkpoint=checkpoint) or labels_hash != digest(
            value.labels(), checkpoint=checkpoint
        ):
            raise DeskWeaveError("STORAGE_CORRUPT", "运行初始值或敏感标签与计划不一致。")
    # Formats 4 and 5 had no version-zero projection. Where present, the primary key
    # makes membership plus count an exact comparison of the three initial scopes.
    if (count or plan["formatVersion"] == "1.1") and count != sum(
        len(entries) for entries in scopes.values()
    ):
        raise DeskWeaveError("STORAGE_CORRUPT", "运行初始变量记录不完整。")


def _invalid_child():
    return DeskWeaveError("STORAGE_CORRUPT", "子流程初始值或敏感标签与调用记录不一致。")


def _label_paths(raw, labels, checkpoint):
    # Node numbers depend on sibling insertion order. Compare paths instead, checking
    # the flat table before handing it to the runtime's trusted label decoder.
    if labels is None:
        return {}
    if (
        type(labels) is not dict
        or labels.keys() != {"format", "nodes"}
        or type(labels["format"]) is not int
        or labels["format"] != 1
        or type(labels["nodes"]) is not list
        or not labels["nodes"]
    ):
        raise _invalid_child()
    paths, values, result = [], [], {}
    for i, row in enumerate(labels["nodes"]):
        checkpoint()
        if type(row) is not list or len(row) not in (3, 4):
            raise _invalid_child()
        parent, key, flags = row[:3]
        if type(parent) is not int or type(flags) is not int:
            raise _invalid_child()
        if i == 0:
            if parent != -1 or key is not None:
                raise _invalid_child()
            path, value = (), raw
        else:
            if not 0 <= parent < i:
                raise _invalid_child()
            source = values[parent]
            if type(source) is dict and type(key) is str and key in source:
                value = source[key]
            elif type(source) is list and type(key) is int and 0 <= key < len(source):
                value = source[key]
            else:
                raise _invalid_child()
            path = (*paths[parent], key)
        if path in result:
            raise _invalid_child()
        if len(row) == 4:
            absent = row[3]
            if type(absent) is not list or not absent:
                raise _invalid_child()
            for missing in absent:
                checkpoint()
                if type(value) is dict and type(missing) is str and missing not in value:
                    continue
                if type(value) is list and type(missing) is int and not 0 <= missing < len(value):
                    continue
                raise _invalid_child()
        paths.append(path)
        values.append(value)
        result[path] = row[2:]
    return result


def _check_child_inputs(db, run, graph, read_document, checkpoint):
    # Each spawn writes loopLast and the immutable inputs in the same data version.
    # The first frame view can be newer after a format 5 migration.
    for frame, revision, state_hash, created in db.execute(
        "SELECT f.id,f.revision_id,f.state_hash,m.version FROM frame f "
        "LEFT JOIN execution_value m ON m.run_id=f.run_id AND m.frame_id=f.id "
        "AND m.scope='runtime' AND m.name='loopLast' AND m.valid_until IS NULL "
        "WHERE f.run_id=? AND f.parent_id IS NOT NULL",
        (run,),
    ):
        checkpoint()
        state = read_document(state_hash)
        spec = graph[revision]
        if (
            type(state) is not dict
            or state.keys() != {"inputs", "variables"}
            or digest(state["variables"], checkpoint=checkpoint) != spec.variables_hash
        ):
            raise _invalid_child()
        inputs = state["inputs"]
        sensitive = spec.check_inputs(inputs)
        validate_result(Value.freeze(inputs), checkpoint=checkpoint)
        pending = set(inputs)
        for name, version, value_hash, labels_hash in db.execute(
            "SELECT name,version,value_hash,labels_hash FROM execution_value "
            "WHERE run_id=? AND frame_id=? AND scope='inputs'",
            (run, frame),
        ):
            checkpoint()
            if name not in pending or version != created:
                raise _invalid_child()
            pending.remove(name)
            raw = inputs[name]
            if digest(raw, checkpoint=checkpoint) != value_hash:
                raise _invalid_child()
            labels = read_document(labels_hash)
            stored = _label_paths(raw, labels, checkpoint)
            # Keep labels inherited from the caller; a declaration can only add sensitivity.
            value = (
                Value.freeze(raw, labels).marked(name in sensitive).declared(spec.input_types[name])
            )
            if not value.present or stored != _label_paths(raw, value.labels(), checkpoint):
                raise _invalid_child()
        if pending:
            raise _invalid_child()


def check_plans(db, workspace_id, read_document, checkpoint, byte_length, bindings):
    if db.execute(
        "SELECT 1 FROM execution_value v LEFT JOIN frame f "
        "ON f.run_id=v.run_id AND f.id=v.frame_id "
        "WHERE v.scope='inputs' AND f.id IS NULL LIMIT 1"
    ).fetchone():
        raise _invalid_child()
    if db.execute(
        "SELECT 1 FROM execution_unhandled u JOIN frame f ON f.id=u.child_id "
        "WHERE f.parent_id IS NOT u.parent_id LIMIT 1"
    ).fetchone():
        raise DeskWeaveError("STORAGE_CORRUPT", "未处理调用错误与父帧不一致。")
    storage_version = db.execute("PRAGMA user_version").fetchone()[0]
    defaults = {key: contract.use for key, contract in bindings.items()}
    for run, workflow, revision, identity, client, ref, version, detached, root_frame in db.execute(
        "SELECT id,workflow_id,revision_id,snapshot_hash,owner_client_id,"
        "authorization_ref,authorization_version,detached,root_frame_id FROM run"
    ):
        checkpoint()
        plan = read_document(identity)
        validate_snapshot(plan, checkpoint=checkpoint)
        if plan["workspaceId"] != workspace_id:
            raise DeskWeaveError("WORKSPACE_MISMATCH", "运行计划与备份身份不一致。")
        if (
            plan["authorization"] != {"clientId": client, "ref": ref, "version": version}
            or (plan["root"]["workflowId"], plan["root"]["revision"]) != (workflow, revision)
            or revision not in bindings
            or bindings[revision].workflow_id != workflow
            or plan["detached"] != detached
        ):
            raise _invalid_plan()
        root = read_document(bindings[revision].definition_hash)
        uses, root_nodes, scope = defaults, bindings[revision].nodes, None
        if plan["formatVersion"] == "1.1":
            entry = plan["root"]["entry"]
            if storage_version < 13 or entry not in root_nodes:
                raise _invalid_plan()
            links = read_document(bindings[revision].dependencies_hash)
            use = program_use(root, links, entry=entry, checkpoint=checkpoint)
            uses = ChainMap({revision: use}, defaults)
            root_nodes = reachable(root, entry, checkpoint=checkpoint)
            scope = start_scope(revision, uses, checkpoint=checkpoint)
        revisions = _check_closure(
            db, run, revision, plan, bindings, checkpoint, byte_length, scope
        )
        _check_root(plan, root, bindings[revision], checkpoint, scope)
        if scope is not None:
            state = plan["initialState"]

            def definition_for(key, *, root_key=revision, current=root):
                return current if key == root_key else read_document(bindings[key].definition_hash)

            _, problems = selected_requirements(
                state["variables"],
                state["runVariables"],
                state["inputs"],
                scope=scope,
                programs=uses,
                read=definition_for,
                checkpoint=checkpoint,
            )
            if problems:
                raise _invalid_plan()
        _check_frames(
            db,
            run,
            root_frame,
            plan,
            revisions if scope is None else scope.revisions,
            bindings,
            checkpoint,
            root_nodes,
            uses,
        )
        _check_initial_values(db, run, root_frame, plan, root["parameters"], checkpoint)
        _check_child_inputs(db, run, bindings, read_document, checkpoint)
