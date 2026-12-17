import hashlib
import io
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from deskweave.adapters.assets import Assets
from deskweave.adapters.backup import backup_workspace, restore_workspace
from deskweave.adapters.blobs import BLOCK
from deskweave.adapters.effect_schema import LEGACY_OPERATIONS
from deskweave.adapters.runs import RunStore
from deskweave.adapters.runtime_settings import read_runtime_settings
from deskweave.adapters.workspace import Workspace, register_workspace_sql
from deskweave.contracts import validate
from deskweave.domain.frozen import Value
from deskweave.domain.runs import run_permissions
from deskweave.engine.run_planning import RunAccess, RunService
from deskweave.engine.scheduler import Runtime
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps, loads
from tests.engine.test_assets import trajectory
from tests.engine.test_draft_migration import DRAFT_TABLES, drop_draft_tables
from tests.engine.test_runs import definition
from tests.engine.test_runtime import node
from tests.engine.test_runtime import path as value_path
from tests.engine.test_service import EngineCase


def _save(workspace, request, value, dependencies=None, base=None):
    return workspace.save(
        "editor",
        request,
        {
            "workflowId": value["id"],
            "draftVersion": 1,
            "definition": value,
            "baseRevision": base,
            "dependencies": dependencies or {},
        },
    )["revision"]


def use_legacy_operations(db):
    # Pre-14 fixtures must have the backup-only DDL, including its original keys.
    jobs = db.execute("SELECT * FROM operation").fetchall()
    events = db.execute("SELECT * FROM object_event").fetchall()
    drop_operation_tables(db)
    for statement in LEGACY_OPERATIONS.values():
        db.execute(statement)
    columns = [entry[1] for entry in db.execute("PRAGMA table_info(operation)")]
    values = ",".join("?" for _ in columns)
    db.executemany(f"INSERT INTO operation VALUES({values})", (row[: len(columns)] for row in jobs))
    db.executemany("INSERT INTO object_event VALUES(?,?,?,?,?,?)", events)


def drop_operation_tables(db):
    db.execute("DROP TABLE object_event")
    db.execute("DROP TABLE operation")


def drop_pause_tables(db):
    db.execute("DROP TABLE resume_plan")
    db.execute("DROP TABLE pause_record")


def update_database_manifest(source, *, storage_version=None):
    # Match the modified SQLite bytes without changing the object inventory.
    raw = (source / "data/workspace.db").read_bytes()
    path = source / "manifest.json"
    manifest = loads(path.read_bytes())
    if storage_version is not None:
        manifest["storageVersion"] = storage_version
    manifest["totalBytes"] += len(raw) - manifest["databaseBytes"]
    manifest["databaseBytes"] = len(raw)
    manifest["databaseSha256"] = hashlib.sha256(raw).hexdigest()
    data = dumps(manifest)
    path.write_bytes(data)
    return data


class WorkspaceBackupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.workspace = self.enterContext(Workspace(self.root / "源", create=True))
        self.backup = self.root / "备份 1"
        self.restored = self.root / "恢复副本"

    def roundtrip(self):
        result = backup_workspace(self.workspace, self.backup)
        validate("urn:deskweave:operation-results:1#/$defs/workspace.backup", result)
        self.assertEqual(result["workspaceId"], self.workspace.id)
        raw = (self.backup / result["manifestResource"]).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), result["manifestSha256"])
        manifest = loads(raw)
        self.assertEqual(manifest["backupId"], result["backupId"])
        self.assertEqual(manifest["storageVersion"], 15)
        self.assertEqual(
            result["totalBytes"],
            sum(
                f.stat().st_size
                for f in self.backup.rglob("*")
                if f.is_file() and f.name != "manifest.json"
            ),
        )
        restored = restore_workspace(
            self.backup,
            self.restored,
            expected_manifest_sha256=result["manifestSha256"],
        )
        validate("urn:deskweave:operation-results:1#/$defs/workspace.restore", restored)
        for key in ("workspaceId", "backupId", "formatVersion", "manifestSha256"):
            self.assertEqual(restored[key], result[key])
        self.assertIs(restored["opened"], False)
        for root in (self.backup, self.restored):
            with self.read_snapshot(root) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
        self.assertFalse((self.restored / ".engine.lock").exists())
        self.assertFalse((self.backup / "workspace.json").exists())
        self.assertEqual(
            (self.restored / "workspace.json").read_bytes(),
            (self.workspace.path / "workspace.json").read_bytes(),
        )
        self.assertEqual((self.backup / "manifest.json").read_bytes(), raw)
        return result

    @staticmethod
    def read_snapshot(root):
        path = (root / "data/workspace.db").resolve(strict=True)
        return closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True))

    def test_empty_workspace_restores_as_an_independently_editable_copy(self):
        self.assertEqual(self.roundtrip()["objectCount"], 0)
        with Workspace(self.restored) as workspace:
            self.assertEqual(workspace.id, self.workspace.id)
            revision = _save(workspace, "after", definition())
        with Workspace(self.restored) as reopened:
            self.assertEqual(reopened.read("root", revision)["definition"], definition())
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM workflow").fetchone()[0], 0)
        other = self.root / "再次恢复"
        restore_workspace(self.backup, other)
        with Workspace(other) as workspace, workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM workflow").fetchone()[0], 0)

    def test_runtime_settings_and_older_update_receipts_survive_restore(self):
        from tests.engine.test_settings import batch, change, reset

        def client(workspace, engine):
            case = EngineCase()
            case.workspace, case.engine = workspace, engine
            case.editor = engine.open_session(
                "editor",
                {"settings.read", "settings.write"},
                local=True,
                capabilities={"platform-settings-v1"},
            )
            return case

        scope = {"scope": "workspace"}
        queue, policy = "runtime.maxQueuedRuns", "runtime.interruptPolicy"
        with closing(Engine(self.workspace, threaded=False)) as engine:
            source = client(self.workspace, engine)
            initial = source.success("settings.read", scope)
            self.assertEqual((initial["version"], initial["baseVersion"]), (0, 0))
            params = batch(initial, change(queue, 0), change(policy, "ignore"))
            original = source.success("settings.update", params, request_id="first")
            latest = source.success("settings.update", batch(original["snapshot"], reset(policy)))
            self.assertEqual(latest["snapshot"]["overrides"], {queue: 0})
            self.roundtrip()

        with (
            Workspace(self.restored) as workspace,
            closing(Engine(workspace, threaded=False)) as engine,
        ):
            restored = client(workspace, engine)
            self.assertEqual(restored.success("settings.read", scope), latest["snapshot"])
            status = restored.success("request.status", {"requestId": "first"})
            self.assertEqual((status["state"], status["result"]), ("finished", original))
            self.assertEqual(
                restored.success("settings.update", params, request_id="first"), original
            )
            self.assertEqual(restored.success("settings.read", scope), latest["snapshot"])

    def test_historical_versions_runs_values_and_receipts_survive_without_replay(self):
        raw = dumps(
            {
                "formatVersion": "1.0",
                "coordinateMode": "physical",
                "events": [{"kind": "pointer.move", "atUs": 0, "x": 1, "y": 2}],
            }
        )
        assets = Assets(self.workspace)
        old = assets.put("line", "线条", "trajectory", io.BytesIO(raw))
        child = definition("child")
        child["resources"] = {"trace": {"kind": "trajectory"}}
        bindings = {"trace": {k: old[k] for k in ("kind", "assetId", "assetVersion", "sha256")}}
        child_version = _save(self.workspace, "child", child, bindings)
        value = definition()
        value["variables"] = {"count": 7}
        value["runVariables"] = {"shared": {"value": "已保存"}}
        value["resources"] = {"child": {"kind": "workflow"}}
        dependencies = {
            "child": {"kind": "workflow", "workflowId": "child", "revision": child_version}
        }
        revision = _save(self.workspace, "root", value, dependencies)
        access = RunAccess(
            "runner", "grant", 2, frozenset({"workflow.read", "asset.read", "run.execute"})
        )
        params = {
            "workflowId": "root",
            "revision": revision,
            "inputs": {},
            "targets": {},
            "detached": False,
        }
        start = RunService(self.workspace).accept(access, "start", params)
        run_id = start["runId"]
        plan = RunStore(self.workspace).read(run_id)
        _save(self.workspace, "child-new", definition("child"), base=child_version)
        new = assets.put(
            "line", "线条", "trajectory", io.BytesIO(raw), expected_version=old["assetVersion"]
        )
        with self.workspace.transaction() as db:
            db.execute(
                "INSERT INTO run_input_lease VALUES(?, 'epoch', 'lease', 2, 'pending')", (run_id,)
            )
            db.execute(
                "INSERT INTO effect_intent(segment_id,run_id,agent_epoch,lease_id,generation,"
                "payload_hash,node_id,attempt,state) "
                "VALUES('s',?,'epoch','lease',2,?,'done',1,'in_flight')",
                (run_id, "ab" * 32),
            )
            db.execute("INSERT INTO run_effect_version VALUES('s',0,'in_flight',NULL)")
        objects = self.workspace.path / "objects/sha256"
        expected = {p.name for p in objects.iterdir()}
        orphan = self.workspace._put_object("未提交的对象")
        for directory in ("staging", "recovery", "exports"):
            (self.workspace.path / directory / "private").write_bytes(b"not in backup")
        result = self.roundtrip()
        self.assertEqual(result["objectCount"], len(expected))
        self.assertNotIn(orphan, expected)
        self.assertNotIn("ab" * 32, expected)
        for root in (self.backup, self.restored):
            self.assertEqual({p.name for p in (root / "objects/sha256").iterdir()}, expected)
            self.assertEqual(list(root.rglob("private")), [])
        with Workspace(self.restored) as copy:
            self.assertEqual(copy.read("child", child_version)["dependencies"], bindings)
            for asset in (old, new):
                self.assertEqual(
                    Assets(copy).read_range(asset["assetVersion"], 0, len(raw))[1], raw
                )
            self.assertEqual(RunStore(copy).read(run_id), plan)
            with copy.transaction() as db:
                values = db.execute(
                    "SELECT name,value_hash,labels_hash FROM execution_value"
                ).fetchall()
                self.assertEqual(
                    {name: copy._read_object(k) for name, k, _ in values},
                    {"count": 7, "shared": {"value": "已保存"}},
                )
                for _, _, labels in values:
                    copy._read_object(labels)
            with closing(Engine(copy, threaded=False)) as engine:
                self.assertEqual(engine.runs.runtime.pump(), 0)
                self.assertEqual(RunStore(copy).read(run_id)["state"], "interrupted")
                self.assertEqual(RunService(copy).accept(access, "start", params), start)
                with copy.transaction() as db:
                    self.assertEqual(
                        db.execute("SELECT state FROM effect_intent").fetchone()[0], "uncertain"
                    )
                    self.assertEqual(
                        db.execute("SELECT cleanup FROM run_input_lease").fetchone()[0], "pending"
                    )
        self.assertEqual(RunStore(self.workspace).read(run_id), plan)
        self.assertTrue((objects / orphan).is_file())

    def test_wal_reader_freezes_one_committed_generation_without_blocking_next_save(self):
        db = self.workspace._connection
        self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        db.execute("PRAGMA wal_autocheckpoint=0")
        revision = _save(self.workspace, "one", definition())
        self.assertGreater((self.workspace.path / "data/workspace.db-wal").stat().st_size, 0)
        frozen, resume = threading.Event(), threading.Event()

        def checkpoint():
            if not frozen.is_set() and (self.backup / "data/workspace.db").exists():
                frozen.set()
                self.assertTrue(resume.wait(10))

        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(backup_workspace, self.workspace, self.backup, checkpoint=checkpoint)
            try:
                self.assertTrue(frozen.wait(10))
                newer = _save(
                    self.workspace, "two", definition() | {"name": "新版本"}, base=revision
                )
            finally:
                resume.set()
            result = task.result(timeout=10)
        self.assertEqual(result["objectCount"], 2)
        restore_workspace(self.backup, self.restored)
        with Workspace(self.restored) as copy:
            self.assertEqual(copy.read("root", revision)["definition"], definition())
            with copy.transaction() as db:
                self.assertEqual(
                    db.execute("SELECT head_revision FROM workflow").fetchone()[0], revision
                )
                self.assertIsNone(
                    db.execute("SELECT 1 FROM command_receipt WHERE request_id='two'").fetchone()
                )
        self.assertEqual(self.workspace.read("root", newer)["definition"]["name"], "新版本")

    def test_cancel_while_waiting_for_writer_does_not_interrupt_its_transaction(self):
        started = threading.Event()

        def checkpoint():
            if started.is_set():
                raise DeskWeaveError("CANCELLED", "停止等待。")
            started.set()

        with ThreadPoolExecutor(max_workers=1) as pool, self.workspace.transaction() as db:
            task = pool.submit(backup_workspace, self.workspace, self.backup, checkpoint=checkpoint)
            with self.assertRaises(DeskWeaveError) as error:
                task.result(timeout=5)
            self.assertEqual(error.exception.code, "CANCELLED")
            self.assertFalse(self.backup.exists())
            self.assertTrue(db.in_transaction)
        self.roundtrip()

    def test_two_backups_share_a_live_workspace_but_not_a_destination(self):
        _save(self.workspace, "one", definition())
        other = self.root / "独立副本"
        barrier = threading.Barrier(2, timeout=10)

        def snapshot(target):
            active = False

            def checkpoint():
                nonlocal active
                if not active and (target / "data/workspace.db").exists():
                    active = True
                    barrier.wait()

            return backup_workspace(self.workspace, target, checkpoint=checkpoint)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(snapshot, (self.backup, other))
        self.assertNotEqual(first["backupId"], second["backupId"])
        self.assertEqual(first["objectCount"], second["objectCount"])
        self.assertEqual(first["objectCount"], 2)
        for directory in (self.backup, other):
            result = restore_workspace(directory, self.root / ("新" + directory.name))
            self.assertEqual(result["workspaceId"], self.workspace.id)

    def test_missing_binding_and_wrong_table_shape_cannot_be_published(self):
        child = _save(self.workspace, "child", definition("child"))
        root = definition()
        root["resources"] = {"child": {"kind": "workflow"}}
        revision = _save(
            self.workspace,
            "parent",
            root,
            {"child": {"kind": "workflow", "workflowId": "child", "revision": child}},
        )
        with self.workspace.transaction() as db:
            db.execute("DELETE FROM revision_workflow_ref")
        with self.assertRaises(DeskWeaveError) as error:
            backup_workspace(self.workspace, self.backup)
        self.assertEqual(error.exception.code, "STORAGE_CORRUPT")
        self.assertFalse((self.backup / "manifest.json").exists())
        with self.workspace.transaction() as db:
            db.execute("INSERT INTO revision_workflow_ref VALUES(?, ?)", (revision, child))
            db.execute("ALTER TABLE execution_run RENAME COLUMN steps TO unexpected_steps")
        bad_shape = self.root / "表结构不匹配"
        with self.assertRaises(DeskWeaveError) as error:
            backup_workspace(self.workspace, bad_shape)
        self.assertEqual(error.exception.code, "STORAGE_CORRUPT")
        self.assertFalse((bad_shape / "manifest.json").exists())

    def reject_backup(self, name):
        target = self.root / name
        with self.assertRaises(DeskWeaveError) as caught:
            backup_workspace(self.workspace, target)
        self.assertEqual(caught.exception.code, "STORAGE_CORRUPT")
        self.assertFalse((target / "manifest.json").exists())

    @contextmanager
    def inconsistent_backup(self, name):
        # Keep byte lengths and checksums correct so a refusal must cover the relationships.
        source = self.root / name
        backup_workspace(self.workspace, source)
        database = source / "data/workspace.db"
        objects = source / "objects/sha256"
        with closing(sqlite3.connect(database)) as db, db:
            register_workspace_sql(db)
            yield db, objects
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
        path = source / "manifest.json"
        manifest = loads(path.read_bytes())
        raw = database.read_bytes()
        manifest["databaseSha256"] = hashlib.sha256(raw).hexdigest()
        manifest["databaseBytes"] = len(raw)
        total = manifest["descriptorBytes"] + len(raw)
        inventory = hashlib.sha256()
        members = sorted(objects.iterdir())
        self.assertEqual(len(members), manifest["objectCount"])
        for member in members:
            data = member.read_bytes()
            self.assertEqual(member.name, hashlib.sha256(data).hexdigest())
            inventory.update(bytes.fromhex(member.name))
            inventory.update(len(data).to_bytes(8, "big"))
            total += len(data)
        manifest["objectsSha256"] = inventory.hexdigest()
        manifest["totalBytes"] = total
        path.write_bytes(dumps(manifest))
        target = self.root / ("恢复-" + name)
        with self.assertRaises(DeskWeaveError) as caught:
            restore_workspace(source, target)
        self.assertEqual(caught.exception.code, "STORAGE_CORRUPT")
        self.assertFalse((target / "workspace.json").exists())

    def test_restore_rejects_a_historical_definition_replaced_with_valid_json(self):
        previous = _save(self.workspace, "first", definition())
        _save(self.workspace, "second", definition(), base=previous)
        with self.inconsistent_backup("替换历史定义") as (db, _):
            db.execute(
                "UPDATE revision SET definition_hash=dependencies_hash WHERE id=?", (previous,)
            )
        self.assertEqual(self.workspace.read("root", previous)["definition"], definition())

    def test_restore_rejects_missing_binding_even_when_its_index_also_disappeared(self):
        child = _save(self.workspace, "child", definition("child"))
        parent = definition() | {"resources": {"child": {"kind": "workflow"}}}
        links = {"child": {"kind": "workflow", "workflowId": "child", "revision": child}}
        old = _save(self.workspace, "old", parent, links)
        _save(self.workspace, "current", parent, links, old)
        with self.inconsistent_backup("丢失依赖") as (db, _):
            db.execute("DELETE FROM revision_workflow_ref WHERE revision_id=?", (old,))
            db.execute(
                "UPDATE revision SET dependencies_hash=(SELECT dependencies_hash FROM revision "
                "WHERE id=?) WHERE id=?",
                (child, old),
            )

    def test_saved_definitions_require_matching_identity_structure_and_resource_kinds(self):
        child = _save(self.workspace, "child", definition("child"))
        root = definition() | {"resources": {"child": {"kind": "workflow"}}}
        link = {"kind": "workflow", "workflowId": "child", "revision": child}
        revision = _save(self.workspace, "parent", root, {"child": link})
        for field, changed in (
            ("id", "other"),
            ("name", "另一流程"),
            ("entry", "absent"),
            ("resources", {"child": {"kind": "image"}}),
        ):
            with self.subTest(field=field):
                identity = self.workspace._put_object({**root, field: changed})
                with self.workspace.transaction() as db:
                    db.execute(
                        "UPDATE revision SET definition_hash=? WHERE id=?", (identity, revision)
                    )
                self.reject_backup(field)
        original = self.workspace._put_object(root)
        for label, binding in (
            ("embedded", {**link, "definition": definition("child"), "dependencies": {}}),
            ("cycle", {**link, "workflowId": "root", "revision": revision}),
        ):
            with self.subTest(label=label):
                identity = self.workspace._put_object({"child": binding})
                with self.workspace.transaction() as db:
                    db.execute(
                        "UPDATE revision SET definition_hash=?,dependencies_hash=? WHERE id=?",
                        (original, identity, revision),
                    )
                    db.execute(
                        "UPDATE revision_workflow_ref SET target_revision=?", (binding["revision"],)
                    )
                self.reject_backup(label)

    def linked_run(self):
        asset = Assets(self.workspace).put(
            "line", "线条", "trajectory", io.BytesIO(dumps(trajectory()))
        )
        leaf = definition("leaf") | {"resources": {"line": {"kind": "trajectory"}}}
        link = {k: asset[k] for k in ("kind", "assetId", "assetVersion", "sha256")}
        version = _save(self.workspace, "leaf", leaf, {"line": link})
        middle = definition("middle") | {"resources": {"leaf": {"kind": "workflow"}}}
        mid = _save(
            self.workspace,
            "middle",
            middle,
            {"leaf": {"kind": "workflow", "workflowId": "leaf", "revision": version}},
        )
        aliases = {
            key: {"kind": "workflow", "workflowId": "middle", "revision": mid}
            for key in ("one", "two")
        }
        root = definition() | {
            "resources": {key: {"kind": "workflow"} for key in aliases},
            "targets": {"main": {"kind": "window", "required": True}},
            "variables": {"count": 1},
            "runVariables": {"shared": "default"},
            "parameters": {"p": {"type": "integer", "required": True, "sensitive": True}},
        }
        revision = _save(self.workspace, "root", root, aliases)
        access = RunAccess(
            "runner",
            "grant",
            2,
            frozenset({"workflow.read", "asset.read", "run.execute"}),
            authorize_target=lambda *_: None,
        )
        params = {
            "workflowId": "root",
            "revision": revision,
            "inputs": {"p": 7},
            "targets": {"main": "synthetic-window"},
            "runVariables": {"shared": "override"},
            "detached": True,
        }
        run = RunService(self.workspace).accept(access, "start", params)
        _save(self.workspace, "later-leaf", definition("leaf"), base=version)
        return RunStore(self.workspace).read(run["runId"])

    def test_restore_requires_the_transitive_closure_even_when_both_run_indexes_agree(self):
        run = self.linked_run()
        self.roundtrip()
        with Workspace(self.restored) as restored:
            self.assertEqual(RunStore(restored).read(run["runId"]), run)
        for kind in ("workflow", "asset"):
            with self.subTest(kind=kind), self.inconsistent_backup(kind) as (db, objects):
                old = objects / run["snapshotHash"]
                plan = loads(old.read_bytes())
                if kind == "workflow":
                    plan["workflows"] = [
                        row for row in plan["workflows"] if row["workflowId"] == "root"
                    ]
                    db.execute(
                        "DELETE FROM run_workflow_ref WHERE revision_id<>?",
                        (plan["root"]["revision"],),
                    )
                else:
                    plan["assets"] = []
                    plan["requiredPermissions"].remove("asset.read")
                    db.execute("DELETE FROM run_asset_ref")
                data = dumps(plan)
                identity = hashlib.sha256(data).hexdigest()
                old.write_bytes(data)
                old.rename(objects / identity)
                db.execute("UPDATE run SET snapshot_hash=?", (identity,))

    def test_run_plan_fields_are_checked_against_the_actual_versions_and_root(self):
        run = self.linked_run()
        for index, (path, wrong) in enumerate(
            (
                (("workflows", 0, "definitionLength"), 1),
                (("workflows", 1, "dependenciesLength"), 3),
                (("assets", 0, "kind"), "image"),
                (("assets", 0, "mediaType"), "image/png"),
                (("root", "entry"), "missing"),
                (("detached",), False),
                (("targetKinds", "main"), "region"),
                (("initialState", "variables", "count"), True),
                (("initialState", "inputs", "p"), "7"),
                (("initialState", "sensitiveInputs"), []),
                (("requiredPermissions",), ["run.execute", "workflow.read"]),
                (("authorization", "version"), 3),
            )
        ):
            with self.subTest(path=path):
                plan = deepcopy(run["snapshot"])
                field = plan
                for part in path[:-1]:
                    field = field[part]
                self.assertNotEqual(dumps(field[path[-1]]), dumps(wrong))
                field[path[-1]] = wrong
                identity = self.workspace._put_object(plan)
                with self.workspace.transaction() as db:
                    db.execute("UPDATE run SET snapshot_hash=?", (identity,))
                self.reject_backup(f"plan-{index}")

    def nested_run(self):
        # Keep three calls live at the backup point, then advance the leaf's head.
        access = RunAccess(
            "runtime", "grant", 1, frozenset({"workflow.read", "run.execute", "run.read"})
        )
        elapsed = [0.0]
        runtime = self.enterContext(
            closing(Runtime(self.workspace, clock=lambda: elapsed[0], threaded=False))
        )
        child = None
        revisions = {}
        for name in ("leaf", "middle", "root"):
            value = definition(name)
            if child is None:
                value["nodes"][0].update(action="time.wait", params={"durationMs": 1000})
            else:
                value["resources"] = {"call": {"kind": "workflow"}}
                value["nodes"][0].update(
                    action="flow.call", params={"workflow": "call", "mode": "wait", "inputs": {}}
                )
            links = {"call": child} if child else {}
            if name == "root":
                # Declaring the leaf as well does not let a frame skip its real parent.
                value["resources"]["unused"] = {"kind": "workflow"}
                links["unused"] = {
                    "kind": "workflow",
                    "workflowId": "leaf",
                    "revision": revisions["leaf"],
                }
                value["parameters"] = {
                    "p": {"type": "integer", "required": True, "sensitive": True}
                }
                value["variables"] = {"count": 1}
            revisions[name] = _save(self.workspace, name, value, links)
            child = {"kind": "workflow", "workflowId": name, "revision": revisions[name]}
        params = {
            "workflowId": "root",
            "revision": revisions["root"],
            "targets": {},
            "inputs": {"p": 7},
            "detached": False,
        }
        run = RunService(self.workspace).accept(access, "start", params)["runId"]
        runtime.attach(run, access)
        runtime.pump()
        with self.workspace.transaction() as db:
            ids = dict(db.execute("SELECT workflow_id,id FROM frame WHERE run_id=?", (run,)))
        self.assertEqual(ids.keys(), revisions.keys())
        newer = _save(self.workspace, "new", definition("leaf"), base=revisions["leaf"])
        return run, ids, newer, access, runtime, elapsed

    def test_frame_tree_is_pinned_to_the_original_calls_before_and_after_recovery(self):
        run, ids, newer, access, runtime, elapsed = self.nested_run()
        self.roundtrip()
        with (
            Workspace(self.restored) as restored,
            closing(Engine(restored, threaded=False)) as engine,
        ):
            self.assertEqual(RunStore(restored).read(run)["state"], "interrupted")
            value = engine.runs.runtime.read_value(run, "inputs", "p", access=access)
            self.assertEqual(value["visibility"], "redacted")
            backup_workspace(restored, self.root / "interrupted")
            restore_workspace(self.root / "interrupted", self.root / "recovered")
        elapsed[0] = 2
        runtime.pump()
        self.assertEqual(RunStore(self.workspace).read(run)["state"], "succeeded")
        for case, sql, args in (
            ("root-parent", "UPDATE frame SET parent_id=id WHERE id=?", (ids["root"],)),
            ("second-root", "UPDATE frame SET parent_id=NULL WHERE id=?", (ids["leaf"],)),
            (
                "skipped-parent",
                "UPDATE frame SET parent_id=? WHERE id=?",
                (ids["root"], ids["leaf"]),
            ),
            ("wrong-child", "UPDATE frame SET workflow_id='middle' WHERE id=?", (ids["leaf"],)),
            ("outside-plan", "UPDATE frame SET revision_id=? WHERE id=?", (newer, ids["leaf"])),
            ("history-node", "UPDATE run_frame_version SET node_id='other' WHERE version=0", ()),
            ("missing-child", "DELETE FROM execution_frame WHERE frame_id=?", (ids["leaf"],)),
            (
                "unhandled",
                "INSERT INTO execution_unhandled VALUES(?,?)",
                (ids["root"], ids["leaf"]),
            ),
        ):
            with self.subTest(case=case), self.inconsistent_backup(case) as (db, _):
                self.assertEqual(db.execute(sql, args).rowcount, 1)
        other = RunService(self.workspace).accept(
            access,
            "another",
            {
                "workflowId": "leaf",
                "revision": newer,
                "inputs": {},
                "targets": {},
                "detached": False,
            },
        )
        with self.inconsistent_backup("cross-owner") as (db, _):
            changed = db.execute(
                "UPDATE execution_frame SET run_id=? WHERE frame_id=?",
                (other["runId"], ids["leaf"]),
            )
            self.assertEqual(changed.rowcount, 1)

    def test_root_frame_cannot_point_at_another_workflow_in_its_plan(self):
        run = self.linked_run()
        with self.inconsistent_backup("wrong-root") as (db, _):
            db.execute(
                "UPDATE frame SET workflow_id='middle',revision_id="
                "(SELECT id FROM revision WHERE workflow_id='middle') WHERE id=?",
                (run["rootFrameId"],),
            )

    def test_swapping_root_and_child_state_or_dropping_live_input_labels_is_refused(self):
        run, ids, *_ = self.nested_run()
        with self.inconsistent_backup("initial-state") as (db, _):
            states = dict(db.execute("SELECT id,state_hash FROM frame"))
            self.assertNotEqual(states[ids["root"]], states[ids["leaf"]])
            db.executemany(
                "UPDATE frame SET state_hash=? WHERE id=?",
                [(states[ids["leaf"]], ids["root"]), (states[ids["root"]], ids["leaf"])],
            )
        with self.workspace.transaction() as db:
            changed = db.execute(
                "UPDATE execution_value SET labels_hash=(SELECT labels_hash FROM execution_value "
                "WHERE scope='local' AND name='count') "
                "WHERE run_id=? AND scope='inputs' AND name='p' AND version>0",
                (run,),
            )
            self.assertEqual(changed.rowcount, 1)
        self.reject_backup("typed-label")

    def test_version_zero_requires_the_complete_initial_values_and_labels_in_their_scopes(self):
        run = self.linked_run()
        for field in ("value_hash", "labels_hash"):
            with self.subTest(field=field), self.inconsistent_backup(field) as (db, _):
                hashes = dict(db.execute(f"SELECT name,{field} FROM execution_value"))
                self.assertNotEqual(hashes["p"], hashes["count"])
                db.executemany(
                    f"UPDATE execution_value SET {field}=? WHERE name=?",
                    [(hashes["count"], "p"), (hashes["p"], "count")],
                )
        with self.inconsistent_backup("shared-owner") as (db, _):
            db.execute(
                "UPDATE execution_value SET frame_id=? WHERE scope='shared'", (run["rootFrameId"],)
            )
        with self.inconsistent_backup("wrong-scope") as (db, _):
            db.execute("UPDATE execution_value SET scope='local' WHERE name='p'")
        with self.workspace.transaction() as db:
            db.execute("DELETE FROM execution_value WHERE name='count'")
        self.reject_backup("partial")

    def reopen_format_five(self):
        with self.workspace.transaction() as db:
            self.assertEqual(
                db.execute("SELECT min(version) FROM execution_value").fetchone()[0], 1
            )
            db.execute("DROP TABLE workspace_settings")
            drop_draft_tables(db)
            db.execute("DROP TABLE asset_tombstone")
            drop_operation_tables(db)
            drop_pause_tables(db)
            for table in (
                "run_effect_version",
                "effect_intent",
                "run_input_lease",
                "run_catalog_version",
                "run_frame_version",
                "run_metrics",
            ):
                db.execute(f"DROP TABLE {table}")
            for index in ("execution_inspection_names", "run_state_sequence", "frame_unfinished"):
                db.execute(f"DROP INDEX {index}")
            db.execute("PRAGMA user_version=5")
        self.workspace.close()
        self.workspace = self.enterContext(Workspace(self.workspace.path))

    def test_format_five_runs_without_version_zero_keep_their_initial_state_and_typed_labels(self):
        value = definition() | {
            "parameters": {"p": {"type": "integer", "required": True, "sensitive": True}},
            "variables": {"count": 1},
        }
        params = {
            "workflowId": "root",
            "revision": _save(self.workspace, "old", value),
            "inputs": {"p": 7},
            "targets": {},
            "detached": False,
        }
        access = RunAccess(
            "runtime", "grant", 1, frozenset({"run.execute", "run.read", "workflow.read"})
        )
        service = RunService(self.workspace)
        queued = service.accept(access, "queued", params)["runId"]
        finished = service.accept(access, "finished", params)["runId"]
        # Format 5 only wrote the initial values once the runtime attached.
        with self.workspace.transaction() as db:
            db.execute("DELETE FROM execution_value WHERE version=0")
        with closing(Runtime(self.workspace, threaded=False)) as runtime:
            runtime.attach(finished, access)
            runtime.pump()
        self.reopen_format_five()
        self.roundtrip()
        with (
            Workspace(self.restored) as restored,
            closing(Engine(restored, threaded=False)) as engine,
        ):
            self.assertEqual(RunStore(restored).read(queued)["state"], "interrupted")
            self.assertEqual(RunStore(restored).read(finished)["state"], "succeeded")
            value = engine.runs.runtime.read_value(finished, "inputs", "p", access=access)
            self.assertEqual(value["visibility"], "redacted")
            missing = engine.runs.runtime.read_value(queued, "inputs", "p", access=access)
            self.assertEqual(missing["visibility"], "unavailable")

    def child_inputs(self, *, cancel=False, legacy=False):
        secret = {"type": "integer", "required": True, "sensitive": True}
        ordinary = {**secret, "sensitive": False}
        child = definition("child") | {
            "parameters": {
                "x": secret,
                "fallback": {**secret, "required": False, "default": 8},
                "optional": {**ordinary, "required": False},
                "inherited": ordinary,
                "nested": {**ordinary, "type": "object"},
                "private": {**secret, "type": "object"},
                "options": {**ordinary, "type": "object"},
                "ordered": {**ordinary, "type": "object"},
                "public": ordinary,
            },
            "variables": {"count": 1},
        }
        if cancel:
            child["nodes"][0].update(action="time.wait", params={"durationMs": 60000})
        revision = _save(self.workspace, "child", child)
        target = {"kind": "workflow", "workflowId": "child", "revision": revision}
        parent = definition() | {
            "resources": {"child": {"kind": "workflow"}},
            "parameters": {"p": secret, "flag": {**secret, "type": "boolean"}},
            "variables": {"options": {"v": 1}},
        }
        inherited = value_path("inputs", "p")
        nested = {"left": [0, inherited], "right": inherited}
        parent["nodes"][0].update(
            action="flow.call",
            params={
                "workflow": "child",
                "mode": "wait",
                "inputs": {
                    "x": 9,
                    "inherited": inherited,
                    "nested": nested,
                    "private": nested,
                    "options": value_path("vars", "options"),
                    "ordered": value_path("vars", "ordered"),
                    "public": 3,
                },
            },
        )
        parent["entry"] = "build"
        parent["nodes"][:0] = [
            # The insertion order of these sensitive siblings differs from stored JSON key order.
            node(
                "build",
                "data.assign",
                {"name": "ordered", "value": {"z": inherited}},
                next="append",
            ),
            node(
                "append",
                "data.assign",
                {"name": "ordered", "path": ["a"], "value": inherited},
                next="choose",
            ),
            # A skipped write under sensitive control labels an absent key in the passed object.
            node(
                "choose",
                "logic.branch",
                {"condition": value_path("inputs", "flag")},
                yes="write",
                no="done",
            ),
            node(
                "write",
                "data.assign",
                {"name": "options", "path": ["hidden"], "value": 1},
                next="done",
            ),
        ]
        params = {
            "workflowId": "root",
            "revision": _save(self.workspace, "root", parent, {"child": target}),
            "inputs": {"p": 7, "flag": False},
            "targets": {},
            "detached": False,
        }
        access = RunAccess(
            "runtime", "grant", 1, frozenset({"workflow.read", "run.execute", "run.read"})
        )
        run = RunService(self.workspace).accept(access, "start", params)["runId"]
        if legacy:
            with self.workspace.transaction() as db:
                db.execute("DELETE FROM execution_value WHERE version=0")
        with closing(Runtime(self.workspace, threaded=False)) as runtime:
            runtime.attach(run, access)
            runtime.pump()
        with self.workspace.transaction() as db:
            frame, state = db.execute(
                "SELECT id,state FROM frame WHERE run_id=? AND revision_id=?", (run, revision)
            ).fetchone()
        self.assertEqual(state, "cancelled" if cancel else "succeeded")
        _save(self.workspace, "new-child", definition("child"), base=revision)
        if legacy:
            self.reopen_format_five()
        return run, frame, access

    def test_restore_rejects_loss_of_a_declared_sensitive_child_input_label(self):
        _, frame, _ = self.child_inputs()
        statement = (
            "UPDATE execution_value SET labels_hash=(SELECT labels_hash FROM execution_value "
            "WHERE scope='local' AND name='count') WHERE frame_id=? AND scope='inputs' AND name='x'"
        )
        with self.subTest(step="restore"), self.inconsistent_backup("child-label") as (db, _):
            self.assertEqual(db.execute(statement, (frame,)).rowcount, 1)
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute(statement, (frame,)).rowcount, 1)
        self.reject_backup("child-label-source")

    def test_cancelled_child_preserves_default_and_inherited_sensitive_inputs(self):
        run, frame, access = self.child_inputs(cancel=True, legacy=True)
        with self.workspace.transaction() as db:
            value_hash, labels_hash, created = db.execute(
                "SELECT value_hash,labels_hash,version FROM execution_value "
                "WHERE frame_id=? AND scope='inputs' AND name='ordered'",
                (frame,),
            ).fetchone()
            first_view = db.execute(
                "SELECT min(version) FROM run_frame_version WHERE frame_id=?", (frame,)
            ).fetchone()[0]
        self.assertGreater(first_view, created)
        raw = self.workspace._read_object(value_hash)
        labels = self.workspace._read_object(labels_hash)
        self.assertNotEqual(Value.freeze(raw, labels).labels(), labels)
        self.roundtrip()
        with (
            Workspace(self.restored) as restored,
            closing(Runtime(restored, threaded=False)) as runtime,
        ):

            def read(name):
                return runtime.read_value(run, "inputs", name, frame_id=frame, access=access)

            for name in ("x", "fallback", "inherited", "nested", "private", "options", "ordered"):
                with self.subTest(name=name):
                    projected = read(name)
                    self.assertEqual(projected["visibility"], "redacted")
                    self.assertNotIn("value", projected)
            self.assertEqual(read("optional"), {"visibility": "unavailable"})
            self.assertEqual(read("public")["value"], 3)

    def test_child_input_rows_match_the_frame_at_creation(self):
        _, frame, _ = self.child_inputs()
        for name, sql in (
            ("child-missing", "DELETE FROM execution_value WHERE name='inherited'"),
            (
                "child-extra",
                "INSERT INTO execution_value SELECT run_id,frame_id,scope,'optional',version,"
                "value_hash,labels_hash,valid_until FROM execution_value WHERE name='public'",
            ),
            ("child-version", "UPDATE execution_value SET version=1 WHERE name='x'"),
            (
                "nested-only",
                "UPDATE execution_value SET labels_hash=(SELECT labels_hash FROM execution_value "
                "WHERE name='nested') WHERE name='private'",
            ),
        ):
            with self.subTest(name=name), self.inconsistent_backup(name) as (db, _):
                self.assertEqual(db.execute(sql).rowcount, 1)
        with self.inconsistent_backup("child-value") as (db, _):
            values = dict(
                db.execute("SELECT name,value_hash FROM execution_value WHERE frame_id=?", (frame,))
            )
            db.executemany(
                "UPDATE execution_value SET value_hash=? WHERE name=?",
                [(values["public"], "x"), (values["x"], "public")],
            )

    def test_child_initial_data_requires_well_typed_inputs_defaults_and_locals(self):
        _, frame, _ = self.child_inputs()
        with self.workspace.transaction() as db:
            state = db.execute("SELECT state_hash FROM frame WHERE id=?", (frame,)).fetchone()[0]
        initial = self.workspace._read_object(state)
        inputs = initial["inputs"]
        for name, change in (
            ("not-an-object", {"inputs": []}),
            ("wrong-local", {"variables": {"count": True}}),
            ("wrong-type", {"inputs": {**inputs, "x": True}}),
            ("missing-default", {"inputs": {k: v for k, v in inputs.items() if k != "fallback"}}),
        ):
            with self.subTest(name=name):
                identity = self.workspace._put_object({**initial, **change})
                with self.workspace.transaction() as db:
                    db.execute("UPDATE frame SET state_hash=? WHERE id=?", (identity, frame))
                    if name == "wrong-type":
                        db.execute(
                            "UPDATE execution_value SET value_hash=? WHERE name='x'",
                            (self.workspace._put_object(True),),
                        )
                    if name == "missing-default":
                        db.execute("DELETE FROM execution_value WHERE name='fallback'")
                self.reject_backup(name)
                if name == "wrong-type":
                    with self.workspace.transaction() as db:
                        db.execute(
                            "UPDATE execution_value SET value_hash=? WHERE name='x'",
                            (self.workspace._put_object(inputs["x"]),),
                        )

    def test_child_nested_label_paths_must_describe_the_stored_value(self):
        _, frame, _ = self.child_inputs()
        for index, labels in enumerate(
            (
                {"format": 1, "nodes": [[-1, None, 2], [0, "missing", 1]]},
                {"format": 1, "nodes": [[-1, None, 2], [1, "left", 1]]},
                {"format": 1, "nodes": [[-1, None, 2], [0, "left", 0], [1, 3, 1]]},
                {"format": 1, "nodes": [[-1, None, 2], [0, "right", 1], [0, "right", 1]]},
                {"format": 1, "nodes": [[-1, None, 2]]},
            )
        ):
            with self.subTest(index=index):
                identity = self.workspace._put_object(labels)
                with self.workspace.transaction() as db:
                    db.execute(
                        "UPDATE execution_value SET labels_hash=? "
                        "WHERE frame_id=? AND name='nested'",
                        (identity, frame),
                    )
                self.reject_backup(f"bad-label-{index}")

    def test_run_permissions_cover_actions_and_asset_dependencies(self):
        base = {"workflow.read", "run.execute"}
        for action, extra in (
            ("flow.return", set()),
            ("keyboard.down", {"desktop.input"}),
            ("pointer.move", {"desktop.input"}),
            ("input.trajectory", {"desktop.input"}),
            ("screen.capture", {"capture.read"}),
            ("vision.match", {"capture.read", "vision.local"}),
            ("vision.observe", {"capture.read", "vision.remote"}),
        ):
            with self.subTest(action=action):
                self.assertEqual(run_permissions([action], has_assets=False), base | extra)
                self.assertEqual(
                    run_permissions([action], has_assets=True), base | extra | {"asset.read"}
                )

    def reopen_format_three(self):
        revision = _save(self.workspace, "one", definition())
        # In-place upgrades append these columns after the original receipt fields.
        with self.workspace.transaction() as db:
            for name in ("subject_kind", "authorization_ref", "authorization_version"):
                db.execute(f"ALTER TABLE command_receipt DROP COLUMN {name}")
            db.execute("ALTER TABLE command_receipt RENAME COLUMN subject_id TO workflow_id")
            db.execute("DROP TABLE workspace_settings")
            drop_draft_tables(db)
            db.execute("DROP TABLE asset_tombstone")
            drop_operation_tables(db)
            drop_pause_tables(db)
            db.execute("DROP TABLE run_effect_version")
            db.execute("DROP TABLE effect_intent")
            db.execute("DROP TABLE run_input_lease")
            db.execute("PRAGMA user_version=3")
        self.workspace.close()
        self.workspace = self.enterContext(Workspace(self.workspace.path))
        return revision

    def test_migrated_receipt_column_order_and_old_engine_write_gate(self):
        revision = self.reopen_format_three()
        self.roundtrip()
        database = self.restored / "data/workspace.db"
        before = database.read_bytes()
        for version in (7, 8, 9, 10, 11, 12, 13, 14):
            with (
                self.subTest(version=version),
                patch("deskweave.adapters.workspace._STORAGE_VERSION", version),
            ):
                with self.assertRaises(DeskWeaveError) as error, Workspace(self.restored):
                    self.fail("An older engine opened a format 15 database")
                self.assertEqual(error.exception.code, "SCHEMA_UNSUPPORTED")
                self.assertEqual(database.read_bytes(), before)
        with Workspace(self.restored) as copy:
            self.assertEqual(_save(copy, "one", definition()), revision)
            self.assertEqual(copy.read("root", revision)["definition"], definition())

    def assert_legacy_restore(self, revision, version):
        backup_workspace(self.workspace, self.backup)
        database = self.backup / "data/workspace.db"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("DROP TABLE workspace_settings")
            if version < 12:
                drop_draft_tables(db)
            if version < 11:
                db.execute("DROP TABLE asset_tombstone")
            if version < 10:
                drop_operation_tables(db)
            elif version < 14:
                use_legacy_operations(db)
            if version == 8:
                drop_pause_tables(db)
            db.execute(f"PRAGMA user_version={version}")
        manifest = update_database_manifest(self.backup, storage_version=version)
        digest = hashlib.sha256(manifest).hexdigest()
        before = database.read_bytes()

        result = restore_workspace(self.backup, self.restored, expected_manifest_sha256=digest)
        validate("urn:deskweave:operation-results:1#/$defs/workspace.restore", result)
        self.assertIs(result["opened"], False)
        self.assertEqual(result["manifestSha256"], digest)
        self.assertFalse((self.restored / ".engine.lock").exists())
        self.assertEqual((self.restored / "data/workspace.db").read_bytes(), before)
        with self.read_snapshot(self.restored) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], version)
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            self.assertNotIn("workspace_settings", tables)
            self.assertTrue({"effect_intent", "run_effect_version"} <= tables)
            if version < 12:
                self.assertFalse(set(DRAFT_TABLES) & tables)
            else:
                self.assertTrue(set(DRAFT_TABLES) <= tables)
            self.assertEqual("asset_tombstone" in tables, version >= 11)
            if version < 10:
                self.assertFalse({"operation", "object_event"} & tables)
            else:
                self.assertTrue({"operation", "object_event"} <= tables)
            if version == 8:
                self.assertFalse({"pause_record", "resume_plan"} & tables)
            else:
                self.assertTrue({"pause_record", "resume_plan"} <= tables)
            receipts = db.execute("SELECT * FROM command_receipt").fetchall()

        with Workspace(self.restored) as restored:
            self.assertEqual(restored.id, self.workspace.id)
            with restored.transaction() as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
                self.assertEqual(read_runtime_settings(db), (0, {}))
                self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
                for table in (
                    "pause_record",
                    "resume_plan",
                    "operation",
                    "object_event",
                    *DRAFT_TABLES,
                    "asset_tombstone",
                ):
                    self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
                rows = db.execute("SELECT * FROM command_receipt")
                self.assertEqual([tuple(row) for row in rows], receipts)
            self.assertEqual(_save(restored, "one", definition()), revision)
            updated = definition() | {"name": "恢复后编辑"}
            newer = _save(restored, "two", updated, base=revision)
        with Workspace(self.restored) as reopened:
            self.assertEqual(reopened.read("root", revision)["definition"], definition())
            self.assertEqual(reopened.read("root", newer)["definition"], updated)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual((self.backup / "manifest.json").read_bytes(), manifest)

    def test_format_eight_restore_defers_migration_until_explicit_open(self):
        self.assert_legacy_restore(_save(self.workspace, "one", definition()), 8)

    def test_format_eight_restore_keeps_receipts_migrated_from_format_three(self):
        self.assert_legacy_restore(self.reopen_format_three(), 8)

    def test_format_nine_restore_defers_migration_until_explicit_open(self):
        self.assert_legacy_restore(_save(self.workspace, "one", definition()), 9)

    def test_format_nine_restore_keeps_receipts_migrated_from_format_three(self):
        self.assert_legacy_restore(self.reopen_format_three(), 9)

    def test_format_eleven_restore_preserves_old_receipts_until_open(self):
        self.assert_legacy_restore(self.reopen_format_three(), 11)

    def test_format_ten_restore_defers_migration_until_explicit_open(self):
        self.assert_legacy_restore(_save(self.workspace, "one", definition()), 10)

    def test_format_ten_restore_keeps_receipts_migrated_from_format_three(self):
        self.assert_legacy_restore(self.reopen_format_three(), 10)

    def test_format_twelve_restore_preserves_old_receipts_until_open(self):
        self.assert_legacy_restore(self.reopen_format_three(), 12)

    def test_format_thirteen_restore_migrates_backup_only_jobs_at_open(self):
        self.assert_legacy_restore(self.reopen_format_three(), 13)

    def test_format_fourteen_restore_adds_settings_only_at_open(self):
        self.assert_legacy_restore(_save(self.workspace, "one", definition()), 14)

    def test_large_asset_range_reads_and_chunk_verification(self):
        from PIL import Image

        stream = io.BytesIO()
        Image.new("RGB", (520, 510), color=(151, 103, 220)).save(stream, format="BMP")
        raw = stream.getvalue()
        self.assertGreater(len(raw), 3 * BLOCK)
        asset = Assets(self.workspace).put("image", "色卡", "image", io.BytesIO(raw))
        self.assertEqual(self.roundtrip()["objectCount"], 1)
        with Workspace(self.restored) as copy:
            actual = Assets(copy).read_range(asset["assetVersion"], BLOCK - 2, 6)[1]
            self.assertEqual(actual, raw[BLOCK - 2 : BLOCK + 4])
        with self.workspace.transaction() as db:
            db.execute("UPDATE blob_chunk SET sha256=? WHERE position=1", ("0" * 64,))
        damaged = self.root / "bad-index"
        with self.assertRaises(DeskWeaveError) as error:
            backup_workspace(self.workspace, damaged)
        self.assertEqual(error.exception.code, "STORAGE_CORRUPT")
        self.assertFalse((damaged / "manifest.json").exists())

    def test_close_cancels_backup_and_retains_ownership_until_the_reader_exits(self):
        def checkpoint():
            if (self.backup / "data/workspace.db").exists():
                self.workspace.close()
                with self.assertRaises(DeskWeaveError) as error:
                    Workspace(self.workspace.path)
                self.assertEqual(error.exception.code, "WORKSPACE_BUSY")

        with self.assertRaises(DeskWeaveError) as error:
            backup_workspace(self.workspace, self.backup, checkpoint=checkpoint)
        self.assertEqual(error.exception.code, "WORKSPACE_CLOSED")
        self.assertFalse((self.backup / "manifest.json").exists())
        with Workspace(self.workspace.path) as reopened:
            self.assertEqual(reopened.id, self.workspace.id)
