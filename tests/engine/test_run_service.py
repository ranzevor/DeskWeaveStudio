import sqlite3
from contextlib import closing
from unittest.mock import patch

from deskweave.adapters.run_commands import RunCommand
from deskweave.adapters.runs import RunStore
from deskweave.adapters.workspace import Workspace
from deskweave.engine.run_manager import RunManager
from deskweave.engine.run_planning import RunAccess, RunService
from deskweave.engine.scheduler import Runtime
from tests.engine.test_draft_migration import DRAFT_TABLES, drop_draft_tables
from tests.engine.test_runs import definition
from tests.engine.test_runtime import flow, node, operation, path
from tests.engine.test_service import EngineCase
from tests.engine.test_settings import batch, change, reset
from tests.engine.test_workspace_backup import use_legacy_operations


class RunStorageTests(EngineCase):
    def setUp(self):
        super().setUp()
        self.access = RunAccess(
            "runner",
            "grant",
            1,
            frozenset({"workflow.read", "run.execute", "run.control", "run.read"}),
        )
        self.runtime = Runtime(self.workspace, clock=lambda: self.elapsed[0], threaded=False)

    def tearDown(self):
        self.runtime.close()
        super().tearDown()

    def accepted(self):
        value = definition()
        saved = self.save(value, request_id="saved")
        return RunService(self.workspace).accept(
            self.access,
            "started",
            {
                "workflowId": value["id"],
                "revision": saved["revision"],
                "inputs": {},
                "targets": {},
                "detached": False,
            },
        )["runId"]

    def rows(self, table):
        with self.workspace.transaction() as connection:
            return [tuple(row) for row in connection.execute(f"SELECT * FROM {table}")]

    def test_run_and_frame_versions_preserve_prior_read_points(self):
        run = self.accepted()
        root = RunStore(self.workspace).read(run)["rootFrameId"]
        with self.workspace.transaction() as connection:
            watermark = connection.execute(
                "SELECT MAX(sequence) FROM run_catalog_version"
            ).fetchone()[0]
        self.runtime.attach(run, self.access)
        self.runtime.pump()
        self.assertEqual(self.runtime.result(run, access=self.access)["state"], "succeeded")
        with self.workspace.transaction() as connection:
            old = connection.execute(
                "SELECT state FROM run_catalog_version WHERE run_id=? AND sequence<=? "
                "AND (valid_until IS NULL OR valid_until>?)",
                (run, watermark, watermark),
            ).fetchone()[0]
            self.assertEqual(old, "queued")
            self.assertEqual(
                connection.execute(
                    "SELECT state FROM run_frame_version WHERE run_id=? AND frame_id=? "
                    "AND version<=0 AND (valid_until IS NULL OR valid_until>0)",
                    (run, root),
                ).fetchone()[0],
                "queued",
            )
            self.assertEqual(
                connection.execute(
                    "SELECT state FROM run_frame_version WHERE run_id=? AND frame_id=? "
                    "AND valid_until IS NULL",
                    (run, root),
                ).fetchone()[0],
                "succeeded",
            )
            self.assertEqual(
                connection.execute(
                    "SELECT frame_count FROM run_metrics WHERE run_id=?", (run,)
                ).fetchone()[0],
                1,
            )

    def test_failed_state_publication_rolls_back_views_and_events(self):
        from deskweave.adapters.run_views import record_run

        run = self.accepted()
        before = {
            name: self.rows(name)
            for name in (
                "run",
                "frame",
                "run_event",
                "run_catalog_version",
                "run_frame_version",
                "run_metrics",
            )
        }

        def fail(*args, **kwargs):
            record_run(*args, **kwargs)
            raise sqlite3.OperationalError("state publication failed")

        with patch("deskweave.adapters.execution.record_run", fail):
            with self.assertRaises(sqlite3.OperationalError):
                self.runtime.attach(run, self.access)
        self.assertNotIn(run, self.runtime._active)
        for name, rows in before.items():
            self.assertEqual(self.rows(name), rows, name)
        self.runtime.attach(run, self.access)
        self.runtime.pump()
        self.assertEqual(self.runtime.read_state(run, access=self.access)["state"], "succeeded")

    def format_five(self):
        self.runtime.close()
        self.workspace.close()
        with (
            closing(sqlite3.connect(self.directory / "data/workspace.db")) as connection,
            connection,
        ):
            for table in (
                "workspace_settings",
                *DRAFT_TABLES,
                "asset_tombstone",
                "object_event",
                "operation",
                "resume_plan",
                "pause_record",
                "run_effect_version",
                "effect_intent",
                "run_input_lease",
                "run_catalog_version",
                "run_frame_version",
                "run_metrics",
            ):
                connection.execute(f"DROP TABLE {table}")
            connection.execute("DROP INDEX execution_inspection_names")
            connection.execute("DROP INDEX run_state_sequence")
            connection.execute("DROP INDEX frame_unfinished")
            connection.execute("PRAGMA user_version=5")

    def test_format_five_upgrade_preserves_plans_and_receipts(self):
        run = self.accepted()
        original = RunStore(self.workspace).read(run)
        receipts = self.rows("command_receipt")
        self.format_five()
        self.workspace = Workspace(self.directory)
        self.assertEqual(RunStore(self.workspace).read(run), original)
        self.assertEqual(self.rows("command_receipt"), receipts)
        self.assertEqual(len(self.rows("run_frame_version")), 1)
        with self.workspace.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertEqual(
                connection.execute(
                    "SELECT frame_count FROM run_metrics WHERE run_id=?", (run,)
                ).fetchone()[0],
                1,
            )

    def test_format_upgrade_failure_rolls_back_all_new_tables(self):
        from deskweave.adapters.run_views import initialize_run_views

        run = self.accepted()
        self.format_five()

        def fail(connection):
            initialize_run_views(connection)
            raise sqlite3.OperationalError("format upgrade failed")

        with patch("deskweave.adapters.run_views.initialize_run_views", fail):
            with self.assertRaises(sqlite3.OperationalError):
                Workspace(self.directory)
        with (
            closing(sqlite3.connect(self.directory / "data/workspace.db")) as connection,
            connection,
        ):
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 5)
            for table in (
                "workspace_settings",
                *DRAFT_TABLES,
                "asset_tombstone",
                "object_event",
                "operation",
                "resume_plan",
                "pause_record",
                "run_effect_version",
                "effect_intent",
                "run_input_lease",
                "run_catalog_version",
                "run_frame_version",
                "run_metrics",
            ):
                self.assertIsNone(
                    connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
                    ).fetchone()
                )
        self.workspace = Workspace(self.directory)
        self.assertEqual(RunStore(self.workspace).read(run)["state"], "queued")

    @staticmethod
    def business_rows(connection):
        return {
            name: [tuple(row) for row in connection.execute(f"SELECT * FROM {name} ORDER BY rowid")]
            for name in (
                "workflow",
                "revision",
                "command_receipt",
                "run",
                "run_workflow_ref",
                "frame",
                "run_event",
                "execution_run",
                "execution_frame",
                "execution_value",
                "run_catalog_version",
                "run_frame_version",
                "run_metrics",
            )
        }

    def format_six(self):
        run = self.accepted()
        self.runtime.attach(run, self.access)
        self.runtime.pump()
        self.assertEqual(self.runtime.read_state(run, access=self.access)["state"], "succeeded")
        self.runtime.close()
        with self.workspace.transaction() as connection:
            connection.execute("DROP TABLE workspace_settings")
            drop_draft_tables(connection)
            connection.execute("DROP TABLE asset_tombstone")
            connection.execute("DROP TABLE object_event")
            connection.execute("DROP TABLE operation")
            connection.execute("DROP TABLE resume_plan")
            connection.execute("DROP TABLE pause_record")
            connection.execute("DROP TABLE run_effect_version")
            connection.execute("DROP TABLE effect_intent")
            connection.execute("DROP TABLE run_input_lease")
            connection.execute("PRAGMA user_version=6")
            original = self.business_rows(connection)
        self.workspace.close()
        return run, original

    def assert_original_database(self, version, original):
        with closing(sqlite3.connect(self.directory / "data/workspace.db")) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], version)
            self.assertIsNone(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name IN "
                    "('run_input_lease','effect_intent','run_effect_version',"
                    "'pause_record','resume_plan','operation','object_event','asset_tombstone',"
                    "'draft','draft_asset_ref','draft_workflow_ref','draft_tombstone')"
                ).fetchone()
            )
            self.assertEqual(self.business_rows(connection), original)

    def test_format_six_upgrade_preserves_execution_history_without_inventing_leases(self):
        run, original = self.format_six()
        self.workspace = Workspace(self.directory)
        with self.workspace.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertEqual(
                [row[1] for row in connection.execute("PRAGMA table_info(run_input_lease)")],
                ["run_id", "agent_epoch", "lease_id", "generation", "cleanup"],
            )
            self.assertIsNone(connection.execute("SELECT 1 FROM run_input_lease").fetchone())
            self.assertIsNone(connection.execute("PRAGMA foreign_key_check").fetchone())
            self.assertEqual(self.business_rows(connection), original)
        self.assertEqual(RunStore(self.workspace).read(run)["state"], "succeeded")

    def test_format_six_upgrade_commit_failure_rolls_back_table_and_version_then_retries(self):
        run, original = self.format_six()
        connect = sqlite3.connect

        class FailingConnection(sqlite3.Connection):
            def commit(self):
                if self.execute("PRAGMA user_version").fetchone()[0] == 15:
                    self.execute("SELECT run_id FROM run_input_lease")
                    raise sqlite3.OperationalError("format nine commit failed")
                super().commit()

        with (
            patch(
                "deskweave.adapters.workspace.sqlite3.connect",
                side_effect=lambda *args, **kwargs: connect(
                    *args, factory=FailingConnection, **kwargs
                ),
            ),
            self.assertRaisesRegex(sqlite3.OperationalError, "format nine commit failed"),
        ):
            Workspace(self.directory)
        self.assert_original_database(6, original)
        self.workspace = Workspace(self.directory)
        with self.workspace.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertIsNone(connection.execute("SELECT 1 FROM run_input_lease").fetchone())
            self.assertEqual(self.business_rows(connection), original)
        self.assertEqual(RunStore(self.workspace).read(run)["state"], "succeeded")

    def test_format_twelve_upgrade_preserves_plan_and_receipts_after_commit_failure(self):
        run = self.accepted()
        saved = RunStore(self.workspace).read(run)
        self.assertEqual(saved["snapshot"]["formatVersion"], "1.0")
        self.runtime.close()
        with self.workspace.transaction() as db:
            db.execute("DROP TABLE workspace_settings")
            use_legacy_operations(db)
            db.execute("PRAGMA user_version=12")
            original = self.business_rows(db)
        self.workspace.close()
        database = self.directory / "data/workspace.db"
        before = database.read_bytes()
        connect = sqlite3.connect

        class Interrupted(sqlite3.Connection):
            def commit(self):
                if self.execute("PRAGMA user_version").fetchone()[0] == 15:
                    raise sqlite3.OperationalError("format 15 commit interrupted")
                super().commit()

        with (
            patch(
                "deskweave.adapters.workspace.sqlite3.connect",
                side_effect=lambda *args, **kwargs: connect(*args, factory=Interrupted, **kwargs),
            ),
            self.assertRaisesRegex(sqlite3.OperationalError, "format 15 commit interrupted"),
        ):
            Workspace(self.directory)
        self.assertEqual(database.read_bytes(), before)
        self.workspace = Workspace(self.directory)
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertEqual(self.business_rows(db), original)
        self.assertEqual(RunStore(self.workspace).read(run), saved)

    def test_format_twelve_does_not_adopt_newer_or_incomplete_run_plans(self):
        from deskweave.errors import DeskWeaveError

        run = self.accepted()
        plan = RunStore(self.workspace).read(run)["snapshot"]
        self.runtime.close()
        newer = self.workspace._put_object({**plan, "formatVersion": "1.1"})
        incomplete = self.workspace._put_object({"formatVersion": "1.0"})
        self.workspace.close()
        database = self.directory / "data/workspace.db"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("DROP TABLE workspace_settings")
            use_legacy_operations(db)
            db.execute("PRAGMA user_version=12")
        for identity in (newer, incomplete):
            with self.subTest(identity=identity):
                with closing(sqlite3.connect(database)) as db, db:
                    db.execute("UPDATE run SET snapshot_hash=? WHERE id=?", (identity, run))
                before = database.read_bytes()
                with self.assertRaises(DeskWeaveError) as caught, Workspace(self.directory):
                    self.fail("Upgraded an old workspace containing an incompatible plan")
                self.assertEqual(caught.exception.code, "STORAGE_CORRUPT")
                self.assertEqual(database.read_bytes(), before)

    def test_future_format_rejected_without_initializing_storage(self):
        from deskweave.errors import DeskWeaveError

        _, original = self.format_six()
        with closing(sqlite3.connect(self.directory / "data/workspace.db")) as connection:
            connection.execute("PRAGMA user_version=16")
        with self.assertRaises(DeskWeaveError) as caught:
            Workspace(self.directory)
        self.assertEqual(caught.exception.code, "SCHEMA_UNSUPPORTED")
        self.assert_original_database(16, original)

    def lease_database(self):
        run = self.accepted()
        with self.workspace.transaction() as db:
            db.execute("DROP TABLE workspace_settings")
            drop_draft_tables(db)
            db.execute("DROP TABLE asset_tombstone")
            db.execute("DROP TABLE object_event")
            db.execute("DROP TABLE operation")
            db.execute("DROP TABLE resume_plan")
            db.execute("DROP TABLE pause_record")
            db.execute("DROP TABLE run_effect_version")
            db.execute("DROP TABLE effect_intent")
            db.execute("PRAGMA user_version=7")
            sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE name='run_input_lease'"
            ).fetchone()[0]
        self.runtime.close()
        self.workspace.close()
        return self.directory / "data/workspace.db", run, sql

    def assert_lease_drift_rejected(self, database):
        from deskweave.errors import DeskWeaveError

        def contents():
            with closing(sqlite3.connect(database)) as db:
                schema = db.execute(
                    "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
                ).fetchall()
                rows = None
                if any(
                    item[0] == "table" and item[1].lower() == "run_input_lease" for item in schema
                ):
                    rows = db.execute("SELECT * FROM run_input_lease").fetchall()
                version = db.execute("PRAGMA user_version").fetchone()[0]
                return version, schema, rows, self.business_rows(db)

        before = contents()
        with self.assertRaises(DeskWeaveError) as caught, Workspace(self.directory):
            pass
        self.assertEqual(caught.exception.code, "STORAGE_CORRUPT")
        self.assertEqual(contents(), before)

    def test_older_formats_never_adopt_an_existing_empty_lease_table(self):
        database, _, _ = self.lease_database()
        for version in range(7):
            with self.subTest(version=version):
                with closing(sqlite3.connect(database)) as db:
                    db.execute(f"PRAGMA user_version={version}")
                self.assert_lease_drift_rejected(database)

    def test_format_seven_requires_the_lease_table(self):
        database, _, _ = self.lease_database()
        with closing(sqlite3.connect(database)) as db:
            db.execute("DROP TABLE run_input_lease")
        self.assert_lease_drift_rejected(database)

    def test_lease_schema_drift_preserves_existing_pending_records(self):
        database, run, sql = self.lease_database()
        for version, old, new in (
            (6, " PRIMARY KEY", ""),
            (7, " PRIMARY KEY", ""),
            (7, " REFERENCES run(id)", ""),
            (7, "DEFAULT 'pending'", "DEFAULT 'failed'"),
            (7, "BETWEEN 0 AND 9007199254740991", "BETWEEN 0 AND 9007199254740992"),
        ):
            with self.subTest(version=version, constraint=old):
                altered = sql.replace(old, new)
                self.assertNotEqual(altered, sql)
                with closing(sqlite3.connect(database)) as db, db:
                    db.execute("DROP TABLE run_input_lease")
                    db.execute(altered)
                    db.execute(
                        "INSERT INTO run_input_lease VALUES(?, 'epoch', 'lease', 11, 'pending')",
                        (run,),
                    )
                    db.execute(f"PRAGMA user_version={version}")
                self.assert_lease_drift_rejected(database)

    def test_format_seven_rejects_lease_triggers_and_additional_unique_constraints(self):
        database, run, sql = self.lease_database()
        for statement in (
            "CREATE UNIQUE INDEX lease_epoch ON run_input_lease(agent_epoch)",
            "CREATE TRIGGER skip_lease BEFORE INSERT ON run_input_lease "
            "BEGIN SELECT RAISE(IGNORE); END",
        ):
            with self.subTest(statement=statement):
                with closing(sqlite3.connect(database)) as db, db:
                    db.execute("DROP TABLE run_input_lease")
                    db.execute(sql)
                    db.execute(
                        "INSERT INTO run_input_lease(run_id,agent_epoch) VALUES(?, 'epoch')", (run,)
                    )
                    db.execute(statement)
                self.assert_lease_drift_rejected(database)

    def test_original_format_seven_reopens_with_a_nonunique_index_and_pending_grant(self):
        database, run, sql = self.lease_database()
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("DROP TABLE run_input_lease")
            db.execute(sql.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
            db.execute("CREATE INDEX lease_cleanup ON run_input_lease(cleanup)")
            db.execute(
                "INSERT INTO run_input_lease VALUES(?, 'epoch', 'lease', 11, 'pending')", (run,)
            )
        self.workspace = Workspace(self.directory)
        self.assertEqual(self.rows("run_input_lease"), [(run, "epoch", "lease", 11, "pending")])
        with self.workspace.transaction() as db:
            indexes = {row[1] for row in db.execute("PRAGMA index_list(run_input_lease)")}
            self.assertIn("lease_cleanup", indexes)

    def command(self, run, method, version, request_id="control", deadline=100):
        return RunCommand(
            self.access,
            request_id,
            method,
            {"runId": run, "expectedControlVersion": version},
            deadline=deadline,
            clock=lambda: self.elapsed[0],
            authorize=lambda: None,
        )

    def test_control_replay_returns_original_result_after_later_transition(self):
        run = self.accepted()
        self.runtime.attach(run, self.access)
        original = self.runtime.read_state(run, access=self.access)
        receipt = self.command(run, "run.pause", original["controlVersion"])
        pending = self.runtime.control(
            run, "pause", original["controlVersion"], access=self.access, receipt=receipt
        )
        self.runtime.tick()
        paused = pending.result()
        resume = self.runtime.control(run, "resume", paused["controlVersion"], access=self.access)
        self.runtime.tick()
        resumed = resume.result()
        before = {
            name: self.rows(name)
            for name in ("run", "run_event", "command_receipt", "run_catalog_version")
        }
        replay = self.runtime.control(
            run, "pause", original["controlVersion"], access=self.access, receipt=receipt
        )
        self.runtime.tick()
        self.assertEqual(replay.result(), receipt.result(paused))
        self.assertEqual(
            self.runtime.read_state(run, access=self.access)["state"], resumed["state"]
        )
        for name, rows in before.items():
            self.assertEqual(self.rows(name), rows, name)
        conflict = self.runtime.control(
            run,
            "pause",
            resumed["controlVersion"],
            access=self.access,
            receipt=self.command(run, "run.pause", resumed["controlVersion"]),
        )
        self.runtime.tick()
        self.assertEqual(conflict.exception().code, "REQUEST_CONFLICT")
        self.runtime.close()

    def test_control_receipt_failure_rolls_back_control_and_event(self):
        from deskweave.adapters.run_commands import write_receipt

        run = self.accepted()
        self.runtime.attach(run, self.access)
        state = self.runtime.read_state(run, access=self.access)
        before = {
            name: self.rows(name)
            for name in ("run", "run_event", "command_receipt", "run_catalog_version")
        }
        receipt = self.command(run, "run.pause", state["controlVersion"])

        def fail(*args, **kwargs):
            write_receipt(*args, **kwargs)
            raise sqlite3.OperationalError("receipt commit failed")

        with patch("deskweave.adapters.run_commands.write_receipt", fail):
            pending = self.runtime.control(
                run, "pause", state["controlVersion"], access=self.access, receipt=receipt
            )
            self.runtime.tick()
            self.assertIsInstance(pending.exception(), sqlite3.OperationalError)
        for name, rows in before.items():
            self.assertEqual(self.rows(name), rows, name)
        retry = self.runtime.control(
            run, "pause", state["controlVersion"], access=self.access, receipt=receipt
        )
        self.runtime.tick()
        self.assertEqual(retry.result()["state"], "paused")
        self.runtime.close()

    def test_control_deadline_before_commit_preserves_prior_state(self):
        from deskweave.adapters.run_views import record_run

        run = self.accepted()
        self.runtime.attach(run, self.access)
        state = self.runtime.read_state(run, access=self.access)
        before = {
            name: self.rows(name)
            for name in ("run", "run_event", "command_receipt", "run_catalog_version")
        }

        def expire(*args, **kwargs):
            record_run(*args, **kwargs)
            self.elapsed[0] = 2

        with patch("deskweave.adapters.execution.record_run", expire):
            pending = self.runtime.control(
                run,
                "pause",
                state["controlVersion"],
                access=self.access,
                receipt=self.command(run, "run.pause", state["controlVersion"], deadline=1),
            )
            self.runtime.tick()
            self.assertEqual(pending.exception().code, "DEADLINE_EXCEEDED")
        for name, rows in before.items():
            self.assertEqual(self.rows(name), rows, name)
        self.runtime.close()


class RunManagerTests(EngineCase):
    def setUp(self):
        super().setUp()
        self.access = RunAccess(
            "runner",
            "grant",
            1,
            frozenset({"workflow.read", "run.execute", "run.control", "run.read"}),
        )
        self.manager = RunManager(self.workspace, clock=lambda: self.elapsed[0], threaded=False)
        value = definition("wait")
        value["nodes"] = [
            {
                "id": "wait",
                "title": "等待",
                "action": "time.wait",
                "params": {"durationMs": 1000},
                "on": {},
            }
        ]
        value["entry"] = "wait"
        saved = self.save(value)
        self.params = {
            "workflowId": "wait",
            "revision": saved["revision"],
            "inputs": {},
            "targets": {},
            "detached": False,
        }

    def tearDown(self):
        self.manager.close()
        super().tearDown()

    def start(self, request, **params):
        return self.manager.start(self.access, request, self.params | params)["runId"]

    def control(self, run, command):
        row = self.manager.lifecycle.read(run)
        result = self.manager.runtime.control(
            run, command, row["control_version"], access=self.access
        )
        self.manager.runtime.tick()
        return result

    def test_one_active_root_sixteen_waiting_and_replay_capacity(self):
        first = self.start("first")
        self.manager.runtime.pump()
        queued = [self.start(str(index)) for index in range(16)]
        self.assertEqual(self.start("first"), first)
        with self.assertRaises(Exception) as caught:
            self.start("overflow")
        self.assertEqual(caught.exception.code, "LIMIT_EXCEEDED")
        self.assertEqual(len(self.manager.runtime._active), 1)
        self.assertEqual(len(self.manager._pending), 16)
        self.assertEqual(self.control(first, "stop").result()["state"], "cancelled")
        self.manager.runtime.pump()
        self.assertEqual(tuple(self.manager.runtime._active), (queued[0],))
        self.start("next")
        self.assertTrue(self.manager.busy.is_set())

    def test_pending_pause_resume_and_retention(self):
        first = self.start("first")
        self.manager.runtime.pump()
        queued = self.start("queued")
        paused = self.control(queued, "pause").result()
        self.assertEqual(paused["state"], "paused")
        self.elapsed[0] = 10
        resumed = self.control(queued, "resume").result()
        self.assertEqual(resumed["state"], "queued")
        self.control(queued, "pause").result()
        self.elapsed[0] = 1810
        expired = self.control(queued, "resume")
        self.assertEqual(expired.exception().code, "TIMEOUT")
        self.assertEqual(self.manager.lifecycle.read(queued)["state"], "cancelled")
        self.assertEqual(self.manager.lifecycle.read(first)["state"], "running")

    def test_departure_pauses_attached_work_and_revocation_stops_all(self):
        attached = self.start("attached")
        self.manager.runtime.pump()
        detached = self.start("detached", detached=True)
        self.manager.client_exited(self.access.client_id)
        self.manager.runtime.pump()
        self.assertEqual(self.manager.lifecycle.read(attached)["state"], "paused")
        self.assertEqual(self.manager.lifecycle.read(detached)["state"], "queued")
        self.assertTrue(self.manager.has_owned_work(self.access.client_id))
        self.assertTrue(self.manager.busy.is_set())
        self.manager.revoke_client(self.access.client_id)
        self.manager.runtime.pump()
        self.assertEqual(self.manager.lifecycle.read(attached)["state"], "cancelled")
        self.assertEqual(self.manager.lifecycle.read(detached)["state"], "cancelled")
        self.assertFalse(self.manager.busy.is_set())
        self.assertFalse(self.manager.has_owned_work(self.access.client_id))


class RunPublicTests(EngineCase):
    def make_engine(self):
        from deskweave.engine.service import Engine

        return Engine(
            self.workspace,
            clock=lambda: self.now[0],
            monotonic=lambda: self.elapsed[0],
            threaded=False,
        )

    def setUp(self):
        super().setUp()
        self.editor = self.engine.open_session(
            "runner",
            {"workflow.read", "workflow.write", "run.execute", "run.control", "run.read"},
            capabilities={"contentRefsV1"},
        )
        self.remote = self.engine.open_session(
            "viewer", {"workflow.read", "run.read", "run.control"}, capabilities={"contentRefsV1"}
        )

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def start(self, value=None, *, request_id="start", **params):
        value = value or definition()
        revision = self.save(value)["revision"]
        self.params = {
            "workflowId": value["id"],
            "revision": revision,
            "inputs": {},
            "targets": {},
            "detached": False,
            **params,
        }
        return self.success("run.start", self.params, request_id=request_id)["runId"]

    def snapshot(self, run):
        return self.success("run.snapshot", {"runId": run}, session=self.remote)

    def raw_control(self, run, command, expected, **options):
        import time
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                self.request,
                "run." + command,
                {"runId": run, "expectedControlVersion": expected},
                **options,
            )
            until = time.monotonic() + 5
            while not future.done() and time.monotonic() < until:
                self.engine.runs.runtime.pump(1)
                time.sleep(0.001)
            return future.result(timeout=1)

    def control(self, run, command, expected, **options):
        result = self.raw_control(run, command, expected, **options)
        self.assertTrue(result["ok"], result)
        return result["result"]

    def test_run_expression_enforces_text_byte_budget_before_length(self):
        boundary = "汉" * 87_381 + "x"
        self.assertEqual(len(boundary.encode("utf-8")), 262_144)
        for source in ("literal", "input"):
            for over_limit in (False, True):
                with self.subTest(source=source, over_limit=over_limit):
                    text = boundary + ("x" if over_limit else "")
                    operand = path("inputs", "text") if source == "input" else text
                    workflow = flow(
                        f"text-budget-{source}-{int(over_limit)}",
                        [
                            node(
                                "measure",
                                "flow.return",
                                {"values": {"units": operation("length", operand)}},
                            )
                        ],
                    )
                    inputs = {}
                    if source == "input":
                        workflow["parameters"] = {
                            "text": {"type": "string", "required": True, "sensitive": False}
                        }
                        inputs["text"] = text
                    run = self.start(workflow, request_id=workflow["id"], inputs=inputs)
                    self.engine.runs.runtime.pump()
                    result = self.engine.runs.runtime.result(
                        run, access=self.engine.run_access(self.editor)
                    )
                    if over_limit:
                        self.assertEqual(result["state"], "failed", result)
                        self.assertEqual(result["error"]["code"], "LIMIT_EXCEEDED")
                        self.assertEqual(
                            result["error"]["message"],
                            "表达式使用的单个文本超过 262144 UTF-8 字节上限。",
                        )
                    else:
                        self.assertEqual(result["state"], "succeeded", result)
                        self.assertEqual(result["output"]["value"], {"units": len(boundary)})

    def test_new_runs_use_explicit_workspace_then_user_interrupt_policy(self):
        settings = self.engine.settings
        key = "runtime.interruptPolicy"
        settings.update(batch(settings.read("user"), change(key, "ignore")))
        inherited = self.start()

        def policy(run):
            return RunStore(self.workspace).read(run)["snapshot"]["interruptPolicy"]

        self.assertEqual(policy(inherited), "ignore")
        override = self.success("run.start", self.params | {"interruptPolicy": "pause"})
        self.assertEqual(policy(override["runId"]), "pause")
        settings.update(batch(settings.read("workspace"), change(key, "pause")))
        queued = self.success("run.start", self.params)
        self.assertEqual(policy(queued["runId"]), "pause")
        explicit = self.params | {"interruptPolicy": "ignore"}
        plan = self.success("run.prepare", explicit)
        prepared = self.params | {"planId": plan["planId"]}
        wrong = self.request("run.start", prepared | {"interruptPolicy": "pause"})
        self.assertEqual(wrong["error"]["code"], "RUN_PLAN_STALE")
        self.assertEqual(policy(self.success("run.start", prepared)["runId"]), "ignore")
        settings.update(batch(settings.read("workspace"), reset(key)))
        self.assertEqual(policy(self.success("run.start", self.params)["runId"]), "ignore")
        self.assertEqual(policy(queued["runId"]), "pause")
        self.assertEqual(policy(inherited), "ignore")

    def test_start_replay_uses_stored_policy_after_plan_expiry_and_restart(self):
        settings = self.engine.settings
        settings.update(
            batch(settings.read("workspace"), change("runtime.interruptPolicy", "ignore"))
        )
        direct = self.start()
        plan = self.success("run.prepare", self.params)
        prepared = self.params | {"planId": plan["planId"]}
        planned = self.success("run.start", prepared, request_id="planned")
        self.elapsed[0] += 61
        self.engine.close()
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.editor = self.engine.open_session("runner", self.editor.permissions)
        self.assertEqual(
            self.engine.settings.read("workspace")["values"]["runtime.interruptPolicy"], "pause"
        )
        with patch.object(
            self.engine.settings, "read", side_effect=AssertionError("reloaded settings")
        ):
            for key, params, run in (
                ("start", self.params, direct),
                ("planned", prepared, planned["runId"]),
            ):
                original = self.success("run.start", params, request_id=key)
                self.assertEqual(original["runId"], run)
                same = self.success(
                    "run.start", params | {"interruptPolicy": "ignore"}, request_id=key
                )
                self.assertEqual(same, original)
                changed = self.request(
                    "run.start", params | {"interruptPolicy": "pause"}, request_id=key
                )
                self.assertEqual(changed["error"]["code"], "REQUEST_CONFLICT")
        self.assertFalse(self.engine.has_work)
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM run").fetchone()[0], 2)

    def test_owner_departure_pauses_the_full_accepted_queue(self):
        host = self.engine.open_session(
            "settings",
            {"settings.read", "settings.write"},
            local=True,
            capabilities={"platform-settings-v1"},
        )
        settings = self.success("settings.read", {"scope": "workspace"}, session=host)
        self.success(
            "settings.update", batch(settings, change("runtime.maxQueuedRuns", 68)), session=host
        )
        runtime = self.engine.runs.runtime
        first = self.start(flow("wait", [node("wait", "time.wait", {"durationMs": 1000})]))
        runtime.pump()
        self.assertEqual(self.snapshot(first)["state"], "running")
        waiting = [
            self.success("run.start", self.params, request_id=f"queued-{index}")
            for index in range(64)
        ]
        detached = self.success("run.start", self.params | {"detached": True})["runId"]
        other = self.engine.open_session("other", self.editor.permissions)
        stopped = self.success("run.start", self.params, session=other)["runId"]
        independent = self.engine.open_session("independent", self.editor.permissions)
        retained = self.success("run.start", self.params, session=independent)["runId"]

        self.engine.client_exited(self.editor.client_id)
        self.engine.revoke_client(other.client_id)
        self.assertEqual(runtime.pump(1), 1)
        self.assertEqual(self.snapshot(stopped)["state"], "cancelled")
        self.engine.close_session(self.editor.id)
        reconnected = self.engine.open_session(
            self.editor.client_id,
            self.editor.permissions,
            authorization_version=self.editor.authorization_version,
        )
        new = self.success("run.start", self.params, session=reconnected)["runId"]
        runtime.pump()

        catalog = self.success(
            "workspace.catalog", {"kind": "run", "pageSize": 100}, session=self.remote
        )
        states = {item["id"]: item["state"] for item in catalog["items"]}
        owned = [first, *(receipt["runId"] for receipt in waiting)]
        self.assertEqual({run: states[run] for run in owned}, dict.fromkeys(owned, "paused"))
        self.assertEqual([states[detached], states[retained], states[new]], ["queued"] * 3)
        status = self.success("request.status", {"requestId": "queued-63"}, session=reconnected)
        self.assertEqual((status["state"], status["result"]), ("finished", waiting[-1]))

    def test_committed_settings_gate_new_admission_and_keep_the_original_plan_policy(self):
        first = self.start()
        plan = self.success("run.prepare", self.params)
        prepared = self.params | {"planId": plan["planId"]}
        host = self.engine.open_session(
            "settings",
            {"settings.read", "settings.write"},
            local=True,
            capabilities={"platform-settings-v1"},
        )
        before = self.success("settings.read", {"scope": "workspace"}, session=host)
        self.success(
            "settings.update",
            batch(
                before,
                change("runtime.maxQueuedRuns", 0),
                change("runtime.interruptPolicy", "ignore"),
            ),
            session=host,
        )
        self.assertEqual(self.request("run.start", prepared)["error"]["code"], "LIMIT_EXCEEDED")
        self.assertEqual(self.success("run.start", self.params, request_id="start")["runId"], first)
        self.engine.runs.runtime.pump()
        planned = self.success("run.start", prepared)["runId"]
        self.engine.runs.runtime.pump()
        new = self.success("run.start", self.params)["runId"]
        store = RunStore(self.workspace)
        self.assertEqual(
            [store.read(run)["snapshot"]["interruptPolicy"] for run in (first, planned, new)],
            ["pause", "pause", "ignore"],
        )

    def test_prepared_start_checks_the_queue_limit_at_admission(self):
        first = self.start()
        plan = self.success("run.prepare", self.params)
        prepared = self.params | {"planId": plan["planId"]}
        settings = self.engine.settings
        settings.update(batch(settings.read("user"), change("runtime.maxQueuedRuns", 0)))

        refused = self.request("run.start", prepared, request_id="planned")
        self.assertEqual(refused["error"]["code"], "LIMIT_EXCEEDED")
        status = self.success("request.status", {"requestId": "planned"})
        self.assertEqual(status["state"], "notReceived")
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM run").fetchone()[0], 1)

        self.engine.runs.runtime.pump()
        self.assertEqual(self.snapshot(first)["state"], "succeeded")
        accepted = self.success("run.start", prepared, request_id="planned")
        self.assertNotEqual(accepted["runId"], first)

    def test_new_limit_is_checked_again_in_the_run_write_transaction(self):
        first = self.start()
        settings = self.engine.settings
        store = self.engine.runs.planner.store
        verify = store._verify_content

        def reduce_limit(snapshot):
            verify(snapshot)
            settings.update(batch(settings.read("workspace"), change("runtime.maxQueuedRuns", 0.0)))

        with patch.object(store, "_verify_content", reduce_limit):
            reply = self.request("run.start", self.params, request_id="during")
        self.assertEqual(reply["error"]["code"], "LIMIT_EXCEEDED")
        self.assertEqual(
            self.success("request.status", {"requestId": "during"})["state"], "notReceived"
        )
        self.assertEqual(self.snapshot(first)["state"], "queued")

    def test_lowering_the_queue_limit_preserves_accepted_runs_and_receipts(self):
        settings = self.engine.settings
        key = "runtime.maxQueuedRuns"
        settings.update(batch(settings.read("user"), change(key, 0)))
        settings.update(batch(settings.read("workspace"), change(key, 1)))
        first = self.start(flow("wait", [node("wait", "time.wait", {"durationMs": 1000})]))
        self.engine.runs.runtime.pump()
        self.assertTrue(self.success("run.prepare", self.params)["valid"])
        queued = self.success("run.start", self.params, request_id="second")

        settings.update(batch(settings.read("workspace"), reset(key)))
        self.assertEqual(self.snapshot(first)["state"], "running")
        self.assertEqual(self.snapshot(queued["runId"])["state"], "queued")
        self.assertEqual(self.success("run.start", self.params, request_id="second"), queued)
        self.elapsed[0] += 1
        self.engine.runs.runtime.pump()
        self.assertEqual(self.snapshot(first)["state"], "succeeded")
        self.assertEqual(self.snapshot(queued["runId"])["state"], "running")

        refused = self.request("run.start", self.params, request_id="third")
        self.assertEqual(refused["error"]["code"], "LIMIT_EXCEEDED")
        settings.update(batch(settings.read("user"), change(key, 1)))
        self.assertTrue(self.success("run.start", self.params, request_id="third")["accepted"])

    def test_prepare_start_control_replay_and_cross_client_snapshot(self):
        value = definition("prepared")
        value["nodes"] = [
            {
                "id": "wait",
                "title": "等待",
                "action": "time.wait",
                "params": {"durationMs": 100000},
                "on": {},
            }
        ]
        value["entry"] = "wait"
        revision = self.save(value)["revision"]
        params = {
            "workflowId": value["id"],
            "revision": revision,
            "inputs": {},
            "targets": {},
            "detached": False,
        }
        plan = self.success("run.prepare", params)
        self.assertTrue(plan["valid"])
        result = self.success("run.start", params | {"planId": plan["planId"]}, request_id="start")
        run = result["runId"]
        self.engine.runs.runtime.pump()
        snapshot = self.snapshot(run)
        paused = self.control(
            run, "pause", snapshot["controlVersion"], session=self.remote, request_id="pause"
        )
        self.assertEqual(paused["state"], "paused")
        resumed = self.control(run, "resume", paused["controlVersion"])
        self.assertEqual(resumed["state"], "running")
        replay = self.control(
            run, "pause", snapshot["controlVersion"], session=self.remote, request_id="pause"
        )
        self.assertEqual(replay, paused)
        receipt = self.success("request.status", {"requestId": "pause"}, session=self.remote)
        self.assertEqual(receipt["result"], paused)
        self.assertEqual(
            self.success("request.status", {"requestId": "pause"})["state"], "notReceived"
        )
        self.elapsed[0] += 61
        self.assertEqual(
            self.success("run.start", params | {"planId": plan["planId"]}, request_id="start"),
            result,
        )
        self.control(run, "stop", resumed["controlVersion"])

    def test_running_flow_keeps_its_revision_when_the_head_is_saved(self):
        def save_revision(answer, base=None):
            value = flow(
                "edited",
                [
                    node("wait", "time.wait", {"durationMs": 1000}, next="done"),
                    node("done", "flow.return", {"values": {"answer": answer}}),
                ],
            )
            return self.save(value, base=base)["revision"]

        def root_frame(snapshot):
            frames = self.success(
                "query.read",
                {"collectionId": snapshot["framesQuery"]["collectionId"], "kind": "runFrames"},
                session=self.remote,
            )
            self.assertEqual(len(frames["items"]), 1)
            return frames["items"][0]["value"]

        old_revision = save_revision("旧结果")
        params = {
            "workflowId": "edited",
            "revision": old_revision,
            "inputs": {},
            "targets": {},
            "detached": False,
        }
        old_request = "start-old"
        old = self.success("run.start", params, request_id=old_request)
        runtime = self.engine.runs.runtime
        runtime.pump()
        waiting = self.snapshot(old["runId"])
        self.assertEqual((waiting["state"], waiting["revision"]), ("running", old_revision))
        frame = root_frame(waiting)
        self.assertEqual((frame["state"], frame["nodeId"]), ("waiting", "wait"))

        new_revision = save_revision("新结果", base=old_revision)
        self.assertNotEqual(new_revision, old_revision)
        new = self.success("run.start", params | {"revision": new_revision}, request_id="start-new")
        self.assertNotEqual(new["runId"], old["runId"])
        self.assertEqual(self.snapshot(new["runId"])["state"], "queued")

        for _ in range(2):
            self.elapsed[0] += 1.0
            runtime.pump()

        for run, revision, answer in (
            (old["runId"], old_revision, "旧结果"),
            (new["runId"], new_revision, "新结果"),
        ):
            with self.subTest(answer=answer):
                snapshot = self.snapshot(run)
                self.assertEqual((snapshot["state"], snapshot["revision"]), ("succeeded", revision))
                outputs = self.success(
                    "debug.variables.read",
                    {
                        "runId": run,
                        "frameId": root_frame(snapshot)["frameId"],
                        "scope": "outputs",
                        "snapshotId": None,
                    },
                    session=self.remote,
                )
                self.assertEqual(
                    [(item["name"], item["value"]) for item in outputs["items"]],
                    [("answer", answer)],
                )

        receipt = self.success("request.status", {"requestId": old_request})
        self.assertEqual((receipt["state"], receipt["result"]), ("finished", old))
        self.assertEqual(self.success("run.start", params, request_id=old_request), old)

    def test_run_catalog_rejects_invalid_selected_state_at_its_read_point(self):
        value = definition("catalogState")
        value["name"] = "Straße"
        with patch("deskweave.adapters.runs.utc_time", return_value="2026-10-29T02:00:00Z"):
            runs = [self.start(value)]
            for request in ("second", "third"):
                runs.append(self.success("run.start", self.params, request_id=request)["runId"])
        runs.sort()
        revision = self.params["revision"]

        def read(params):
            return self.success("workspace.catalog", params, session=self.remote)

        def item(run, state):
            return {"id": run, "name": "Straße", "version": revision, "state": state}

        def handles():
            with self.workspace.transaction() as db:
                return (
                    tuple(
                        tuple(row) for row in db.execute("SELECT * FROM query_snapshot ORDER BY id")
                    ),
                    tuple(
                        tuple(row)
                        for row in db.execute("SELECT * FROM query_cursor ORDER BY token")
                    ),
                    set(self.engine.contents.resources),
                )

        def reject(params):
            before = handles()
            reply = self.request("workspace.catalog", params, session=self.remote)
            self.assertEqual(
                reply.get("error"),
                {
                    "code": "STORAGE_CORRUPT",
                    "message": "运行目录快照中的持久状态不是有效运行状态。",
                    "retry": "never",
                },
            )
            self.assertNotIn("result", reply)
            self.assertEqual(handles(), before)

        pages = []
        for order in ("nameAsc", "nameDesc", "updatedDesc"):
            params = {"kind": "run", "order": order, "nameContains": "STRASSE", "pageSize": 1}
            first = read(params)
            self.assertEqual(first["items"], [item(runs[0], "queued")])
            self.assertIsNotNone(first["nextCursor"])
            pages.append((params, first))

        self.engine.runs.runtime.pump()
        self.assertEqual(
            read({"kind": "run", "order": "nameAsc"})["items"],
            [item(run, "succeeded") for run in runs],
        )
        continuations = []
        for params, first in pages:
            second_params = params | {"cursor": first["nextCursor"]}
            second = read(second_params)
            self.assertEqual(second["items"], [item(runs[1], "queued")])
            self.assertEqual(second["snapshotId"], first["snapshotId"])
            self.assertIsNotNone(second["nextCursor"])
            third_params = params | {"cursor": second["nextCursor"]}
            third = read(third_params)
            self.assertEqual(third["items"], [item(runs[2], "queued")])
            self.assertEqual(third["snapshotId"], first["snapshotId"])
            self.assertIsNone(third["nextCursor"])
            continuations.extend(((second_params, second), (third_params, third)))

        def replace_state(run, previous, next_state, *, historic):
            interval = "IS NOT NULL" if historic else "IS NULL"
            with self.workspace.transaction() as db:
                self.assertEqual(
                    db.execute(
                        "UPDATE run_catalog_version SET state=? WHERE run_id=? AND state=? "
                        f"AND valid_until {interval}",
                        (next_state, run, previous),
                    ).rowcount,
                    1,
                )

        invalid = "not-a-run-state"
        replace_state(runs[2], "queued", invalid, historic=True)
        try:
            for params, previous in continuations:
                with self.subTest(order=params["order"], direct=previous["nextCursor"] is None):
                    reject(params)
        finally:
            replace_state(runs[2], invalid, "queued", historic=True)
        for params, previous in continuations:
            self.assertEqual(read(params), previous)

        replace_state(runs[0], "succeeded", invalid, historic=False)
        try:
            with self.subTest(page="new"):
                reject({"kind": "run", "order": "nameAsc", "pageSize": 1})
            filtered = read({"kind": "run", "order": "nameAsc", "states": ["succeeded"]})
            self.assertEqual(filtered["items"], [item(run, "succeeded") for run in runs[1:]])
            self.assertIsNone(filtered["nextCursor"])
        finally:
            replace_state(runs[0], invalid, "succeeded", historic=False)

    def test_frame_pages_and_catalog_keep_source_version(self):
        run = self.start()
        old = self.snapshot(run)
        catalog = self.success("workspace.catalog", {"kind": "run"})
        self.assertEqual(catalog["items"][0]["state"], "queued")
        self.engine.runs.runtime.pump()
        page = self.success(
            "query.read",
            {
                "collectionId": old["framesQuery"]["collectionId"],
                "kind": "runFrames",
                "includeTotal": True,
            },
            session=self.remote,
        )
        self.assertEqual(page["items"][0]["value"]["state"], "waiting")
        self.assertEqual(page["matchedCount"], old["frameCount"])
        current = self.snapshot(run)
        page = self.success(
            "query.read",
            {"collectionId": current["framesQuery"]["collectionId"], "kind": "runFrames"},
            session=self.remote,
        )
        self.assertEqual(page["items"][0]["value"]["state"], "succeeded")
        self.assertEqual(current["state"], "succeeded")

    @staticmethod
    def _frame_page(snapshot, **options):
        return {
            "collectionId": snapshot["framesQuery"]["collectionId"],
            "kind": "runFrames",
            **options,
        }

    def _frame_page_handles(self):
        with self.workspace.transaction() as db:
            return (
                {tuple(row) for row in db.execute("SELECT id FROM query_snapshot")},
                {
                    tuple(row)
                    for row in db.execute("SELECT token,snapshot_id,position FROM query_cursor")
                },
                set(self.engine.run_queries.collections),
                set(self.engine.contents.resources),
            )

    def _assert_frame_page_error(self, params, message):
        before = self._frame_page_handles()
        reply = self.request("query.read", params, session=self.remote)
        self.assertEqual(
            reply.get("error"),
            {"code": "STORAGE_CORRUPT", "message": message, "retry": "never"},
            f"matchedCount={reply.get('result', {}).get('matchedCount')}",
        )
        self.assertNotIn("result", reply)
        self.assertTrue(before == self._frame_page_handles())

    def test_frame_pages_reject_invalid_stored_state_at_a_fixed_version(self):
        run = self.start(
            flow(
                "frameState",
                [
                    node("hold", "time.wait", {"durationMs": 1000}, next="done"),
                    node("done", "flow.return", {"values": {}}),
                ],
            )
        )
        queued = self.snapshot(run)
        self.assertEqual((queued["state"], queued["dataVersion"]), ("queued", 0))
        self.engine.runs.runtime.pump()
        waiting = self.snapshot(run)
        self.assertEqual(waiting["state"], "running")
        paused = self.control(run, "pause", waiting["controlVersion"])
        paused_snapshot = self.snapshot(run)
        self.assertEqual(paused_snapshot["state"], "paused")
        self.control(run, "resume", paused["controlVersion"])
        self.elapsed[0] += 1.0
        self.engine.runs.runtime.pump()
        self.assertEqual(self.snapshot(run)["state"], "succeeded")

        for snapshot, expected in ((queued, "waiting"), (paused_snapshot, "paused")):
            with self.subTest(state=expected):
                params = self._frame_page(
                    snapshot, filter={"states": [expected]}, includeTotal=True
                )
                page = self.success("query.read", params, session=self.remote)
                self.assertEqual(
                    (page["matchedCount"], page["items"][0]["value"]["state"]), (1, expected)
                )
                frame = page["items"][0]["value"]["frameId"]
                with self.workspace.transaction() as db:
                    row = db.execute(
                        "SELECT version,state FROM run_frame_version WHERE run_id=? AND frame_id=? "
                        "AND version<=? AND (valid_until IS NULL OR valid_until>?)",
                        (run, frame, snapshot["dataVersion"], snapshot["dataVersion"]),
                    ).fetchone()
                    self.assertEqual(row[1], "queued" if expected == "waiting" else "waiting")
                    db.execute(
                        "UPDATE run_frame_version SET state='not-a-frame-state' "
                        "WHERE run_id=? AND frame_id=? AND version=?",
                        (run, frame, row[0]),
                    )
                try:
                    self._assert_frame_page_error(
                        params, "调用帧快照中的持久状态不是有效调用帧状态。"
                    )
                finally:
                    with self.workspace.transaction() as db:
                        db.execute(
                            "UPDATE run_frame_version SET state=? WHERE run_id=? AND frame_id=? "
                            "AND version=?",
                            (row[1], run, frame, row[0]),
                        )
                recovered = self.success("query.read", params, session=self.remote)
                self.assertEqual(recovered["items"], page["items"])
                self.assertEqual(recovered["matchedCount"], 1)

    def _frame_history_run(self):
        child = flow(
            "frameHistoryChild",
            [
                node("hold", "time.wait", {"durationMs": 1000}, next="done"),
                node("done", "flow.return", {"values": {}}),
            ],
        )
        revision = self.save(child)["revision"]
        parent = flow(
            "frameHistoryParent",
            [
                node(
                    "first",
                    "flow.call",
                    {"workflow": "child", "inputs": {}, "mode": "wait"},
                    next="second",
                ),
                node(
                    "second",
                    "flow.call",
                    {"workflow": "child", "inputs": {}, "mode": "start"},
                    next="done",
                ),
                node("done", "flow.return", {"values": {}}),
            ],
            resources={"child": {"kind": "workflow"}},
        )
        saved = self.success(
            "workflow.save",
            {
                "workflowId": parent["id"],
                "draftVersion": 1,
                "baseRevision": None,
                "definition": parent,
                "dependencies": {
                    "child": {"kind": "workflow", "workflowId": child["id"], "revision": revision}
                },
            },
        )
        run = self.success(
            "run.start",
            {
                "workflowId": parent["id"],
                "revision": saved["revision"],
                "inputs": {},
                "targets": {},
                "detached": False,
            },
        )["runId"]
        runtime = self.engine.runs.runtime
        runtime.pump(1)
        ready = self.snapshot(run)
        runtime.pump()
        joining = self.snapshot(run)
        self.elapsed[0] += 1.0
        runtime.pump()
        collecting = self.snapshot(run)
        self.elapsed[0] += 1.0
        runtime.pump()
        completed = self.snapshot(run)
        self.assertEqual((completed["state"], completed["frameCount"]), ("succeeded", 3))
        for snapshot, expected in (
            (ready, ["running"]),
            (joining, ["waiting", "waiting"]),
            (collecting, ["waiting", "succeeded", "waiting"]),
        ):
            page = self.success("query.read", self._frame_page(snapshot), session=self.remote)
            self.assertEqual([item["value"]["state"] for item in page["items"]], expected)
            self.success(
                "query.close",
                {"snapshotId": page["querySnapshot"]["snapshotId"]},
                session=self.remote,
            )
        return run, completed

    def test_frame_pages_reject_selected_version_overlap_without_losing_cursor(self):
        run, snapshot = self._frame_history_run()
        params = self._frame_page(snapshot, pageSize=1)
        first = self.success("query.read", params, session=self.remote)
        root = first["items"][0]["value"]["frameId"]
        self.assertIsNone(first["items"][0]["value"]["parentId"])
        continuation = params | {"cursor": first["nextCursor"]}
        second = self.success("query.read", continuation, session=self.remote)
        third = self.success(
            "query.read", params | {"cursor": second["nextCursor"]}, session=self.remote
        )
        self.assertIsNone(third["nextCursor"])
        expected = [page["items"][0] for page in (first, second, third)]
        self.assertEqual([item["value"]["state"] for item in expected], ["succeeded"] * 3)
        self.assertEqual(
            [item["index"] for item in expected], sorted({item["index"] for item in expected})
        )
        filtered = self._frame_page(
            snapshot,
            filter={"parentId": root, "nodeId": "done", "states": ["succeeded"]},
            includeTotal=True,
            order="desc",
            pageSize=1,
        )
        descending = self.success("query.read", filtered, session=self.remote)
        self.assertEqual(descending["matchedCount"], 2)
        self.assertEqual(descending["items"], [expected[-1]])
        tail = self.success(
            "query.read", filtered | {"cursor": descending["nextCursor"]}, session=self.remote
        )
        self.assertEqual(tail["items"], [expected[1]])
        self.assertIsNone(tail["nextCursor"])
        self.assertEqual(
            self.request("query.read", continuation)["error"]["code"], "COLLECTION_NOT_FOUND"
        )

        frame = third["items"][0]["value"]["frameId"]
        self.assertEqual(third["items"][0]["value"]["nodeId"], "done")
        with self.workspace.transaction() as db:
            older = db.execute(
                "SELECT version,valid_until FROM run_frame_version "
                "WHERE run_id=? AND frame_id=? AND state='waiting' AND node_id='hold'",
                (run, frame),
            ).fetchone()
            self.assertIsNotNone(older)
            db.execute(
                "UPDATE run_frame_version SET valid_until=? WHERE run_id=? AND frame_id=? "
                "AND version=?",
                (snapshot["dataVersion"] + 1, run, frame, older[0]),
            )
        message = "调用帧快照中同一调用帧存在多个有效版本。"
        try:
            for case, query in (
                ("continuation", continuation),
                ("unfilteredTotal", params | {"includeTotal": True}),
                ("filteredPage", filtered | {"includeTotal": False}),
                ("filteredTotal", filtered),
            ):
                with self.subTest(case=case):
                    self._assert_frame_page_error(query, message)
            with self.workspace.transaction() as db:
                db.execute(
                    "UPDATE run_frame_version SET state='not-a-frame-state' "
                    "WHERE run_id=? AND frame_id=? AND version=?",
                    (run, frame, older[0]),
                )
            with self.subTest(case="overlapBeforeState"):
                self._assert_frame_page_error(continuation, message)
        finally:
            with self.workspace.transaction() as db:
                db.execute(
                    "UPDATE run_frame_version SET valid_until=?,state='waiting' "
                    "WHERE run_id=? AND frame_id=? AND version=?",
                    (older[1], run, frame, older[0]),
                )
        self.assertEqual(self.success("query.read", continuation, session=self.remote), second)
        self.assertEqual(
            self.success(
                "query.read", params | {"cursor": second["nextCursor"]}, session=self.remote
            ),
            third,
        )

    def test_waiting_run_keeps_its_asset_binding_when_the_head_changes(self):
        import io

        from deskweave.adapters.assets import Assets
        from deskweave.json import dumps
        from tests.engine import test_assets

        runner = self.engine.open_session(
            "asset-runner",
            {"asset.read", "run.execute", "run.read", "workflow.read", "workflow.write"},
        )
        assets = Assets(self.workspace)
        value = flow(
            "asset-pin",
            [
                node("hold", "time.wait", {"durationMs": 1000}, next="done"),
                node("done", "flow.return", {"values": {"ok": True}}),
            ],
            resources={"stroke": {"kind": "trajectory"}},
        )

        def save_revision(asset, *, base=None, draft_version=1):
            return self.success(
                "workflow.save",
                {
                    "workflowId": value["id"],
                    "draftVersion": draft_version,
                    "baseRevision": base,
                    "definition": value,
                    "dependencies": {"stroke": test_assets.AssetsTests.binding(asset)},
                },
                session=runner,
            )["revision"]

        def root_frame(snapshot):
            page = self.success(
                "query.read",
                {"collectionId": snapshot["framesQuery"]["collectionId"], "kind": "runFrames"},
                session=self.remote,
            )
            self.assertEqual(len(page["items"]), 1)
            return page["items"][0]["value"]

        first = assets.put(
            "line", "合成轨迹", "trajectory", io.BytesIO(dumps(test_assets.trajectory()))
        )
        old_revision = save_revision(first)
        params = {
            "workflowId": value["id"],
            "revision": old_revision,
            "inputs": {},
            "targets": {},
            "detached": False,
        }
        old = self.success("run.start", params, request_id="pin-old", session=runner)
        self.assertEqual((old["accepted"], old["state"]), (True, "queued"))
        self.engine.runs.runtime.pump()
        waiting = self.snapshot(old["runId"])
        self.assertEqual((waiting["revision"], waiting["state"]), (old_revision, "running"))
        frame = root_frame(waiting)
        self.assertEqual(
            (frame["parentId"], frame["nodeId"], frame["state"], frame["revision"]),
            (None, "hold", "waiting", old_revision),
        )

        second = assets.put(
            "line",
            "合成轨迹",
            "trajectory",
            io.BytesIO(dumps(test_assets.trajectory(9))),
            expected_version=first["assetVersion"],
        )
        self.assertNotEqual(second["assetVersion"], first["assetVersion"])
        new_revision = save_revision(second, base=old_revision, draft_version=2)
        self.assertNotEqual(new_revision, old_revision)
        new = self.success(
            "run.start", params | {"revision": new_revision}, request_id="pin-new", session=runner
        )
        self.assertTrue(new["accepted"])
        self.assertNotEqual(new["runId"], old["runId"])

        receipt = self.success("request.status", {"requestId": "pin-old"}, session=runner)
        self.assertEqual((receipt["state"], receipt["result"]), ("finished", old))
        replay = self.success("run.start", params, request_id="pin-old", session=runner)
        self.assertEqual(replay, old)

        unchanged = self.snapshot(old["runId"])
        self.assertEqual((unchanged["revision"], unchanged["state"]), (old_revision, "running"))
        self.assertEqual(root_frame(unchanged), frame)
        queued = self.snapshot(new["runId"])
        self.assertEqual((queued["revision"], queued["state"]), (new_revision, "queued"))

        references = self.success("asset.references", {"assetId": first["assetId"]}, session=runner)
        self.assertEqual(
            (references["currentVersion"], references["versionCount"]),
            (second["assetVersion"], 2),
        )
        self.assertCountEqual(
            [
                (ref["ownerKind"], ref["ownerId"], ref["assetVersion"])
                for ref in references["references"]
                if ref["ownerKind"] == "run"
            ],
            [
                ("run", old["runId"], first["assetVersion"]),
                ("run", new["runId"], second["assetVersion"]),
            ],
        )

    def test_variables_snapshot_redaction_and_private_resources(self):
        value = definition()
        value["variables"] = {"a": "x" * 5000, "b": 1, "c": 2}
        value["parameters"] = {
            "secret": {"type": "string", "required": False, "sensitive": True, "default": "hidden"}
        }
        run = self.start(value)
        root = self.engine.runs.runtime.runs.read(run)["rootFrameId"]
        params = {
            "runId": run,
            "snapshotId": None,
            "frameId": root,
            "scope": "local",
            "pageSize": 1,
        }
        first = self.success("debug.variables.read", params, session=self.remote)
        self.assertEqual(first["items"][0]["name"], "a")
        resource = first["items"][0]["valueResource"]["resourceId"]
        second = self.success(
            "debug.variables.read",
            params | {"snapshotId": first["snapshotId"], "cursor": first["nextCursor"]},
            session=self.remote,
        )
        self.assertEqual(second["items"][0]["name"], "b")
        secret = self.success(
            "debug.variables.read",
            params | {"snapshotId": first["snapshotId"], "scope": "inputs"},
            session=self.remote,
        )
        self.assertEqual(
            secret["items"], [{"name": "secret", "visibility": "redacted", "valueType": "string"}]
        )
        self.assertFalse(
            self.request("resource.read", {"resourceId": resource, "offset": 0, "length": 10})["ok"]
        )
        self.success(
            "resource.read",
            {"resourceId": resource, "offset": 0, "length": 10},
            session=self.remote,
        )
        self.elapsed[0] += 61
        expired = self.request(
            "debug.variables.read",
            params | {"snapshotId": first["snapshotId"]},
            session=self.remote,
        )
        self.assertEqual(expired["error"]["code"], "INSPECTION_SNAPSHOT_EXPIRED")

    def test_events_are_ordered_and_epoch_mismatch_requires_snapshot(self):
        run = self.start()
        subscription = self.success("event.subscribe", {"runId": run})
        self.engine.runs.runtime.pump()
        params = {
            "runId": run,
            "instanceEpoch": subscription["instanceEpoch"],
            "afterSeq": subscription["snapshot"]["lastSeq"],
            "limit": 2,
        }
        seqs = []
        while True:
            page = self.success("event.read", params)
            seqs.extend(int(event["seq"]) for event in page["events"])
            if not page["hasMore"]:
                break
            params["afterSeq"] = page["events"][-1]["seq"]
        self.assertEqual(seqs, list(range(seqs[0], seqs[-1] + 1)))
        mismatch = self.success("event.read", params | {"instanceEpoch": "old"})
        self.assertTrue(mismatch["resyncRequired"])
        self.success("event.unsubscribe", {"subscriptionId": subscription["subscriptionId"]})
        self.assertFalse(self.engine.events.subscriptions)

    def test_connection_close_and_explicit_client_exit_differ(self):
        run = self.start(detached=True)
        self.engine.close_session(self.editor.id)
        self.engine.runs.runtime.pump()
        self.assertEqual(self.snapshot(run)["state"], "succeeded")
        self.assertFalse(self.engine.has_work)

    def test_first_control_after_restart_replays_without_a_new_run(self):
        from deskweave.engine.service import Engine

        value = definition("wait")
        value["entry"] = "wait"
        value["nodes"] = [
            {
                "id": "wait",
                "title": "等待",
                "action": "time.wait",
                "params": {"durationMs": 60000},
                "on": {},
            }
        ]
        run = self.start(value)
        self.engine.runs.runtime.pump()
        before = self.snapshot(run)
        self.assertEqual(before["state"], "running")
        args = {"runId": run, "expectedControlVersion": before["controlVersion"]}
        paused = self.control(run, "pause", before["controlVersion"], request_id="saved-pause")
        self.workspace.close()
        self.workspace = Workspace(self.directory)
        self.engine = Engine(self.workspace)
        self.editor = self.engine.open_session(
            "runner", {"run.read", "run.control", "workflow.read"}
        )
        self.assertIsNone(self.engine.runs.runtime._thread)
        self.assertEqual(
            self.success("run.pause", args, request_id="saved-pause", deadline_ms=5000), paused
        )
        actual = self.success("run.snapshot", {"runId": run})
        self.assertEqual(actual["state"], "interrupted")
        self.assertEqual(
            self.request(
                "run.resume",
                {"runId": run, "expectedControlVersion": actual["controlVersion"]},
                deadline_ms=5000,
            )["error"]["code"],
            "INVALID_ARGUMENT",
        )
        self.assertFalse(self.engine.runs.runtime._commands)
        self.assertFalse(self.engine.has_work)

    def test_restart_interrupts_active_tree_and_preserves_committed_values(self):
        run = self.start()
        self.engine.runs.runtime.pump(2)
        old = self.snapshot(run)
        self.workspace.close()
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.remote = self.engine.open_session("new-reader", {"workflow.read", "run.read"})
        after = self.snapshot(run)
        self.assertEqual(after["state"], "interrupted")
        self.assertGreater(after["controlVersion"], old["controlVersion"])
        self.assertFalse(self.engine.has_work)

    def test_least_privilege_run_read_and_run_control_sessions(self):
        value = definition("leastPrivilege")
        value["variables"] = {"huge": "x" * 5000}
        value["nodes"] = [
            {
                "id": "wait",
                "title": "等待",
                "action": "time.wait",
                "params": {"durationMs": 100000},
                "on": {},
            }
        ]
        value["entry"] = "wait"
        run = self.start(value)
        self.engine.runs.runtime.pump()
        reader = self.engine.open_session("only-read", {"run.read"}, capabilities={"contentRefsV1"})
        controller = self.engine.open_session("only-control", {"run.control"})
        scoped_read = self.engine.open_session(
            "scoped-read", {"run.read"}, workflow_ids={"unrelated"}
        )
        scoped_control = self.engine.open_session(
            "scoped-control", {"run.control"}, workflow_ids={"unrelated"}
        )
        catalog = self.success("workspace.catalog", {"kind": "run"}, session=reader)
        self.assertEqual([item["id"] for item in catalog["items"]], [run])
        self.assertEqual(
            self.success("workspace.catalog", {"kind": "run"}, session=scoped_read)["items"], []
        )
        self.assertEqual(
            self.request("run.snapshot", {"runId": run}, session=scoped_read)["error"]["code"],
            "ACCESS_DENIED",
        )
        snapshot = self.success("run.snapshot", {"runId": run}, session=reader)
        self.assertEqual(snapshot["state"], "running")
        frames = self.success(
            "query.read",
            {"collectionId": snapshot["framesQuery"]["collectionId"], "kind": "runFrames"},
            session=reader,
        )
        self.assertEqual(len(frames["items"]), 1)
        variables = self.success(
            "debug.variables.read",
            {
                "runId": run,
                "snapshotId": None,
                "frameId": frames["items"][0]["value"]["frameId"],
                "scope": "local",
            },
            session=reader,
        )
        resource_id = variables["items"][0]["valueResource"]["resourceId"]
        self.success(
            "resource.read",
            {"resourceId": resource_id, "offset": 0, "length": 16},
            session=reader,
        )
        subscription = self.success("event.subscribe", {"runId": run}, session=reader)
        self.success(
            "event.read",
            {
                "runId": run,
                "instanceEpoch": subscription["instanceEpoch"],
                "afterSeq": "0",
                "limit": 10,
            },
            session=reader,
        )
        self.success(
            "event.unsubscribe", {"subscriptionId": subscription["subscriptionId"]}, session=reader
        )
        invalid = definition("invalid")
        del invalid["id"]
        validated = self.success("workflow.validate", {"definition": invalid}, session=self.editor)
        self.assertEqual(
            self.request(
                "query.read",
                {
                    "collectionId": validated["diagnosticsQuery"]["collectionId"],
                    "kind": "diagnostics",
                },
                session=reader,
            )["error"]["code"],
            "COLLECTION_NOT_FOUND",
        )
        self.assertEqual(
            self.raw_control(run, "pause", snapshot["controlVersion"], session=scoped_control)[
                "error"
            ]["code"],
            "ACCESS_DENIED",
        )
        paused = self.control(run, "pause", snapshot["controlVersion"], session=controller)
        self.assertEqual(paused["state"], "paused")
        resumed = self.control(run, "resume", paused["controlVersion"], session=controller)
        self.assertEqual(resumed["state"], "running")
        stopped = self.control(run, "stop", resumed["controlVersion"], session=controller)
        self.assertEqual(stopped["state"], "cancelled")

    def test_inspection_empty_name_and_error_resource_cleanup(self):
        from deskweave.domain.frozen import Value

        value = definition("inspectEmptyAndCleanup")
        value["variables"] = {"a": 1, "big1": "y" * 5000, "big2": "z" * 5000}
        run = self.start(value, request_id="start-inspect-1")
        root = self.engine.runs.runtime.runs.read(run)["rootFrameId"]
        empty_value = self.workspace._put_object("empty")
        empty_labels = self.workspace._put_object(Value.freeze("empty").labels())
        with self.workspace.transaction() as connection:
            connection.execute(
                "INSERT INTO execution_value VALUES(?,?,?,?,?,?,?,?)",
                (run, root, "local", "", 0, empty_value, empty_labels, None),
            )
        params = {
            "runId": run,
            "snapshotId": None,
            "frameId": root,
            "scope": "local",
            "pageSize": 2,
        }
        first = self.success("debug.variables.read", params, session=self.remote)
        self.assertEqual(first["total"], 4)
        self.assertEqual([item["name"] for item in first["items"]], ["", "a"])
        second = self.success(
            "debug.variables.read",
            params | {"snapshotId": first["snapshotId"], "cursor": first["nextCursor"]},
            session=self.remote,
        )
        self.assertEqual([item["name"] for item in second["items"]], ["big1", "big2"])
        self.assertEqual(len(self.engine.contents.resources), 2)

        before_snapshots = len(self.engine.inspection.snapshots)
        before_resources = len(self.engine.contents.resources)
        bad_frame = self.request(
            "debug.variables.read",
            params | {"frameId": "missing-frame"},
            session=self.remote,
        )
        self.assertEqual(bad_frame["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(len(self.engine.inspection.snapshots), before_snapshots)
        self.assertEqual(len(self.engine.contents.resources), before_resources)

        with patch.object(self.engine, "result_limit", return_value=400):
            bad_cursor = self.request(
                "debug.variables.read",
                {
                    "runId": run,
                    "snapshotId": first["snapshotId"],
                    "frameId": root,
                    "scope": "local",
                    "pageSize": 1,
                    "cursor": "expired-cursor",
                },
                session=self.remote,
            )
            self.assertEqual(bad_cursor["error"]["code"], "CURSOR_EXPIRED")
            self.assertEqual(len(self.engine.inspection.snapshots), before_snapshots)
            self.assertEqual(len(self.engine.contents.resources), before_resources)

        value_huge = definition("inspectResourceCleanup")
        value_huge["variables"] = {"a_big": "y" * 5000, "b_big": "z" * 5000}
        run_huge = self.start(value_huge, request_id="start-inspect-2")
        root_huge = self.engine.runs.runtime.runs.read(run_huge)["rootFrameId"]
        with patch.object(self.engine, "result_limit", return_value=400):
            oversize = self.request(
                "debug.variables.read",
                {
                    "runId": run_huge,
                    "snapshotId": None,
                    "frameId": root_huge,
                    "scope": "local",
                    "pageSize": 2,
                },
                session=self.remote,
            )
            self.assertEqual(oversize["error"]["code"], "QUERY_ITEM_TOO_LARGE")
            self.assertEqual(len(self.engine.inspection.snapshots), before_snapshots)
            self.assertEqual(len(self.engine.contents.resources), before_resources)

        with patch.object(self.engine, "result_limit", return_value=760):
            split = self.success(
                "debug.variables.read",
                {
                    "runId": run_huge,
                    "snapshotId": None,
                    "frameId": root_huge,
                    "scope": "local",
                    "pageSize": 2,
                },
                session=self.remote,
            )
        self.assertEqual([item["name"] for item in split["items"]], ["a_big"])
        self.assertEqual(len(self.engine.contents.resources), before_resources + 1)

    def _inspection_version_run(self):
        value = flow(
            "inspectionVersions",
            [
                node("local", "data.assign", {"name": "z", "value": 1}, next="shared"),
                node(
                    "shared",
                    "data.assign",
                    {"scope": "run", "name": "z", "value": 2},
                    next="done",
                ),
                node("done", "flow.return", {"values": {"a": 1, "𐀀": 2, "\ue000": 3}}),
            ],
            parameters={
                name: {
                    "type": "integer",
                    "required": False,
                    "sensitive": name == "z",
                    "default": 0,
                }
                for name in ("a", "b", "z")
            },
            variables={"a": "x" * 5000, "b": 0, "z": 0},
            runVariables={"a": 0, "b": 0, "z": 0},
        )
        run = self.start(value)
        root = self.engine.runs.runtime.runs.read(run)["rootFrameId"]
        return {"runId": run, "frameId": root, "snapshotId": None, "pageSize": 1}

    def _assert_inspection_version_conflict(self, response):
        self.assertEqual(
            response.get("error"),
            {
                "code": "STORAGE_CORRUPT",
                "message": "变量快照中同一值存在多个有效版本。",
                "retry": "never",
            },
        )
        self.assertNotIn("result", response)

    def test_inspection_rejects_overlapping_values_in_every_scope(self):
        params = self._inspection_version_run()
        for scope in ("previous", "outputs"):
            empty = self.success(
                "debug.variables.read", params | {"scope": scope}, session=self.remote
            )
            self.assertEqual((empty["total"], empty["items"], empty["nextCursor"]), (0, [], None))
        self.engine.runs.runtime.pump()
        snapshot = self.snapshot(params["runId"])
        self.assertEqual(snapshot["state"], "succeeded")
        version = snapshot["dataVersion"]

        for scope, expected in (
            ("inputs", ["a", "b", "z"]),
            ("local", ["a", "b", "z"]),
            ("shared", ["a", "b", "z"]),
            ("previous", ["name", "scope", "value", "version"]),
            ("outputs", ["a", "𐀀", "\ue000"]),
        ):
            with self.subTest(scope=scope):
                request = params | {
                    "scope": scope,
                    "frameId": None if scope == "shared" else params["frameId"],
                }
                first = self.success("debug.variables.read", request, session=self.remote)
                self.assertEqual(first["dataVersion"], version)
                self.assertEqual(first["total"], len(expected))
                names = [first["items"][0]["name"]]
                last = first
                while last["nextCursor"] is not None:
                    last = self.success(
                        "debug.variables.read",
                        request
                        | {
                            "snapshotId": first["snapshotId"],
                            "cursor": last["nextCursor"],
                        },
                        session=self.remote,
                    )
                    self.assertEqual(last["total"], len(expected))
                    names.extend(item["name"] for item in last["items"])
                self.assertEqual(names, expected)
                if scope == "inputs":
                    self.assertEqual(last["items"][0]["visibility"], "redacted")
                if scope == "outputs":
                    self.assertEqual(last["items"][0]["value"], 3)

                name = "" if scope in {"previous", "outputs"} else "z"
                key = (params["runId"], request["frameId"] or "", scope, name)
                with self.workspace.transaction() as db:
                    rows = db.execute(
                        "SELECT version,valid_until FROM execution_value "
                        "WHERE run_id=? AND frame_id=? AND scope=? AND name=? ORDER BY version",
                        key,
                    ).fetchall()
                    if scope == "outputs":
                        # Outputs have one captured version here; reuse the synthetic object refs.
                        self.assertEqual(len(rows), 1)
                        extra = 0 if rows[0][0] else 1
                        self.assertLessEqual(extra, version)
                        db.execute(
                            "INSERT INTO execution_value "
                            "SELECT run_id,frame_id,scope,name,?,value_hash,labels_hash,? "
                            "FROM execution_value WHERE run_id=? AND frame_id=? AND scope=? "
                            "AND name=? AND version=?",
                            (extra, version + 1, *key, rows[0][0]),
                        )
                    else:
                        self.assertGreaterEqual(len(rows), 2)
                        self.assertEqual(rows[-2][1], rows[-1][0])
                        db.execute(
                            "UPDATE execution_value SET valid_until=? WHERE run_id=? "
                            "AND frame_id=? AND scope=? AND name=? AND version=?",
                            (version + 1, *key, rows[-2][0]),
                        )
                try:
                    inspection = self.engine.inspection
                    old_handles = (
                        set(inspection.snapshots),
                        set(inspection.cursors),
                        set(self.engine.contents.resources),
                    )
                    with patch.object(
                        inspection.store, "value", wraps=inspection.store.value
                    ) as read:
                        response = self.request(
                            "debug.variables.read", request, session=self.remote
                        )
                    self._assert_inspection_version_conflict(response)
                    read.assert_not_called()
                    self.assertEqual(
                        (
                            set(inspection.snapshots),
                            set(inspection.cursors),
                            set(self.engine.contents.resources),
                        ),
                        old_handles,
                    )
                    if scope in {"previous", "outputs"}:
                        self.assertEqual(
                            self.success(
                                "debug.variables.read",
                                request | {"snapshotId": first["snapshotId"]},
                                session=self.remote,
                            ),
                            first,
                        )
                finally:
                    with self.workspace.transaction() as db:
                        if scope == "outputs":
                            db.execute(
                                "DELETE FROM execution_value WHERE run_id=? AND frame_id=? "
                                "AND scope=? AND name=? AND version=?",
                                (*key, extra),
                            )
                        else:
                            db.execute(
                                "UPDATE execution_value SET valid_until=? WHERE run_id=? "
                                "AND frame_id=? AND scope=? AND name=? AND version=?",
                                (rows[-2][1], *key, rows[-2][0]),
                            )

    def test_inspection_continuation_rejects_overlap_without_releasing_prior_page(self):
        params = self._inspection_version_run() | {"scope": "local"}
        self.engine.runs.runtime.pump()
        first = self.success("debug.variables.read", params, session=self.remote)
        self.assertEqual((first["total"], first["items"][0]["name"]), (3, "a"))
        resource = first["items"][0]["valueResource"]["resourceId"]
        continuation = params | {
            "snapshotId": first["snapshotId"],
            "cursor": first["nextCursor"],
        }
        self.assertEqual(
            self.request("debug.variables.read", continuation)["error"]["code"],
            "INSPECTION_SNAPSHOT_EXPIRED",
        )
        key = (params["runId"], params["frameId"], "local", "z")
        with self.workspace.transaction() as db:
            row = db.execute(
                "SELECT version,valid_until FROM execution_value WHERE run_id=? AND frame_id=? "
                "AND scope=? AND name=? AND valid_until IS NOT NULL",
                key,
            ).fetchone()
            self.assertIsNotNone(row)
            db.execute(
                "UPDATE execution_value SET valid_until=? WHERE run_id=? AND frame_id=? "
                "AND scope=? AND name=? AND version=?",
                (first["dataVersion"] + 1, *key, row[0]),
            )
        inspection = self.engine.inspection
        old_handles = (
            set(inspection.snapshots),
            inspection.cursors.copy(),
            set(self.engine.contents.resources),
        )
        try:
            with patch.object(inspection.store, "value", wraps=inspection.store.value) as read:
                response = self.request("debug.variables.read", continuation, session=self.remote)
            self._assert_inspection_version_conflict(response)
            read.assert_not_called()
            self.assertEqual(
                (
                    set(inspection.snapshots),
                    inspection.cursors,
                    set(self.engine.contents.resources),
                ),
                old_handles,
            )
            self.success(
                "resource.read",
                {"resourceId": resource, "offset": 0, "length": 16},
                session=self.remote,
            )
        finally:
            with self.workspace.transaction() as db:
                db.execute(
                    "UPDATE execution_value SET valid_until=? WHERE run_id=? AND frame_id=? "
                    "AND scope=? AND name=? AND version=?",
                    (row[1], *key, row[0]),
                )
        second = self.success("debug.variables.read", continuation, session=self.remote)
        self.assertEqual((second["total"], second["items"][0]["name"]), (3, "b"))
        third = self.success(
            "debug.variables.read",
            continuation | {"cursor": second["nextCursor"]},
            session=self.remote,
        )
        self.assertEqual((third["items"][0]["name"], third["items"][0]["value"]), ("z", 1))
        self.assertIsNone(third["nextCursor"])

    def test_diagnostics_text_code_and_null_node_id_filter(self):
        value = definition("diagFilter")
        value["parameters"] = {
            "count": {"type": "integer", "required": True, "sensitive": False, "default": "bad"}
        }
        value["nodes"] = [
            {
                "id": "wait",
                "title": "等待",
                "action": "time.wait",
                "params": {"durationMs": 1},
                "on": {"next": "missing"},
            }
        ]
        value["entry"] = "wait"
        validated = self.success("workflow.validate", {"definition": value})
        collection_id = validated["diagnosticsQuery"]["collectionId"]
        all_items = self.success(
            "query.read",
            {"collectionId": collection_id, "kind": "diagnostics", "filter": {}},
        )["items"]
        self.assertGreaterEqual(len(all_items), 2)
        workflow_level = self.success(
            "query.read",
            {"collectionId": collection_id, "kind": "diagnostics", "filter": {"nodeId": None}},
        )["items"]
        self.assertEqual([item["value"]["code"] for item in workflow_level], ["PARAMETER_TYPE"])
        node_level = self.success(
            "query.read",
            {"collectionId": collection_id, "kind": "diagnostics", "filter": {"nodeId": "wait"}},
        )["items"]
        self.assertEqual([item["value"]["code"] for item in node_level], ["OUTLET_NOT_FOUND"])

        prepared = definition("prepareDiag")
        prepared["parameters"] = {
            "requiredInput": {"type": "string", "required": True, "sensitive": False}
        }
        revision = self.save(prepared)["revision"]
        plan = self.success(
            "run.prepare",
            {
                "workflowId": prepared["id"],
                "revision": revision,
                "inputs": {},
                "targets": {},
                "detached": False,
            },
        )
        self.assertFalse(plan["valid"])
        diag_id = plan["diagnosticsQuery"]["collectionId"]
        by_code = self.success(
            "query.read",
            {
                "collectionId": diag_id,
                "kind": "diagnostics",
                "filter": {"text": "invalid_argument"},
            },
        )["items"]
        self.assertEqual(len(by_code), 1)
        self.assertEqual(by_code[0]["value"]["code"], "INVALID_ARGUMENT")
        by_null = self.success(
            "query.read",
            {"collectionId": diag_id, "kind": "diagnostics", "filter": {"nodeId": None}},
        )["items"]
        self.assertEqual(len(by_null), 1)
        by_node = self.success(
            "query.read",
            {"collectionId": diag_id, "kind": "diagnostics", "filter": {"nodeId": "wait"}},
        )["items"]
        self.assertEqual(by_node, [])

    def test_event_pending_round_robin_and_subscription_error_isolation(self):
        r1 = self.start(definition("subOne"), request_id="sub-start-1")
        r2 = self.start(definition("subTwo"), request_id="sub-start-2")
        s1 = self.success("event.subscribe", {"runId": r1})["subscriptionId"]
        self.engine.events.subscriptions["broken"] = {
            "owner": self.editor.id,
            "run": "missing-run",
            "after": 0,
            "active": True,
        }
        s2 = self.success("event.subscribe", {"runId": r2})["subscriptionId"]
        self.engine.events.activate(self.editor.id, s1)
        self.engine.events.activate(self.editor.id, s2)
        self.engine.runs.runtime.pump()
        first = self.engine.events.pending(self.editor)
        second = self.engine.events.pending(self.editor)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual({first[0], second[0]}, {s1, s2})
        self.assertNotIn("broken", self.engine.events.subscriptions)

    def test_event_read_preserves_page_limits_and_current_epoch(self):
        from deskweave.json import dumps

        run = self.start(definition("eventPages"))
        self.engine.runs.runtime.pump()
        self.assertEqual(self.snapshot(run)["state"], "succeeded")
        subscription = self.success("event.subscribe", {"runId": run}, session=self.remote)
        last = int(subscription["snapshot"]["lastSeq"])
        self.assertGreater(last, 1)
        params = {
            "runId": run,
            "instanceEpoch": subscription["instanceEpoch"],
            "afterSeq": "0",
            "limit": 100,
        }
        complete = self.success("event.read", params, session=self.remote)
        events = complete["events"]
        self.assertEqual([int(event["seq"]) for event in events], list(range(1, last + 1)))
        self.assertFalse(complete["hasMore"])
        self.assertFalse(complete["resyncRequired"])

        one = self.success("event.read", params | {"limit": 1}, session=self.remote)
        self.assertEqual(one, {"events": events[:1], "hasMore": True, "resyncRequired": False})
        empty_size = len(dumps({"events": [], "hasMore": False, "resyncRequired": False}))
        first_size = len(dumps(events[0]))
        with patch.object(self.engine, "result_limit", return_value=empty_size + first_size + 1):
            limited = self.success("event.read", params, session=self.remote)
        self.assertEqual(limited, one)
        with patch.object(self.engine, "result_limit", return_value=empty_size + first_size - 1):
            oversized = self.request("event.read", params, session=self.remote)
        self.assertEqual(oversized["error"]["code"], "QUERY_ITEM_TOO_LARGE")

        remainder = self.success("event.read", params | {"afterSeq": "1"}, session=self.remote)
        self.assertEqual(remainder["events"], events[1:])
        self.assertEqual(
            self.success("event.read", params | {"afterSeq": str(last)}, session=self.remote),
            {"events": [], "hasMore": False, "resyncRequired": False},
        )
        reader = self.remote
        self.engine.close_session(reader.id)
        reconnected = self.engine.open_session(
            reader.client_id,
            reader.permissions,
            authorization_version=reader.authorization_version,
            capabilities=reader.capabilities,
        )
        self.assertEqual(self.success("event.read", params, session=reconnected), complete)

    def test_event_read_rejects_observed_persisted_sequence_damage(self):
        cases = (
            ("gap", "运行事件序号不连续。"),
            ("tail", "运行事件记录在已登记末序号前结束。"),
            ("overrun", "运行事件序号超过已登记的末序号。"),
            ("noninteger", "运行事件序号不是正整数。"),
        )
        for index, (defect, message) in enumerate(cases):
            run = self.start(definition(f"eventDamage{index}"), request_id=f"start-{index}")
            self.engine.runs.runtime.pump()
            self.assertEqual(self.snapshot(run)["state"], "succeeded")
            subscription = self.success("event.subscribe", {"runId": run}, session=self.remote)
            last = int(subscription["snapshot"]["lastSeq"])
            self.assertGreaterEqual(last, 3)
            self.assertLess(last, 100)
            params = {
                "runId": run,
                "instanceEpoch": subscription["instanceEpoch"],
                "afterSeq": "0",
                "limit": 100,
            }
            healthy = self.success("event.read", params, session=self.remote)
            self.assertEqual(
                [int(event["seq"]) for event in healthy["events"]], list(range(1, last + 1))
            )
            with self.workspace.transaction() as connection:
                if defect == "gap":
                    connection.execute("DELETE FROM run_event WHERE run_id=? AND seq=2", (run,))
                    positions = ("0", "1")
                elif defect == "tail":
                    connection.execute(
                        "DELETE FROM run_event WHERE run_id=? AND seq=?", (run, last)
                    )
                    positions = ("0", str(last - 1))
                elif defect == "overrun":
                    connection.execute(
                        "UPDATE run_event SET seq=? WHERE run_id=? AND seq=?", (last + 1, run, last)
                    )
                    positions = (str(last),)
                else:
                    connection.execute(
                        "UPDATE run_event SET seq=1.5 WHERE run_id=? AND seq=1", (run,)
                    )
                    positions = ("0",)

            for changes in ({"instanceEpoch": "previous"}, {"afterSeq": str(last + 1)}):
                self.assertEqual(
                    self.success("event.read", params | changes, session=self.remote),
                    {"events": [], "hasMore": False, "resyncRequired": True},
                )
            if defect == "gap":
                legacy = self.engine.events.read(self.remote, params | {"afterSeq": "1"}, None)
                self.assertEqual(legacy["events"], healthy["events"][2:])
                self.assertFalse(legacy["resyncRequired"])
            for position in positions:
                with self.subTest(defect=defect, position=position):
                    response = self.request(
                        "event.read", params | {"afterSeq": position}, session=self.remote
                    )
                    result = response.get("result", {})
                    self.assertEqual(
                        response.get("error"),
                        {"code": "STORAGE_CORRUPT", "message": message, "retry": "never"},
                        (
                            response["ok"],
                            [event["seq"] for event in result.get("events", [])],
                            result.get("hasMore"),
                        ),
                    )
                    self.assertFalse(response["ok"])
                    self.assertNotIn("result", response)
            self.success(
                "event.unsubscribe",
                {"subscriptionId": subscription["subscriptionId"]},
                session=self.remote,
            )

    def test_worker_runtime_close_does_not_wait_on_paused_work(self):
        from pathlib import Path
        from types import SimpleNamespace

        from deskweave.process._worker import Runtime as WorkerRuntime
        from deskweave.transport.authority import ConnectionAuthority
        from deskweave.transport.protocol import PeerIdentity

        value = definition("pausedOnClose")
        value["nodes"] = [
            {
                "id": "wait",
                "title": "等待",
                "action": "time.wait",
                "params": {"durationMs": 100000},
                "on": {},
            }
        ]
        value["entry"] = "wait"
        run = self.start(value)
        self.engine.runs.runtime.pump()
        snap = self.snapshot(run)
        paused = self.control(run, "pause", snap["controlVersion"])
        self.assertEqual(paused["state"], "paused")
        self.assertTrue(self.engine.has_work)

        component = Path(self.temporary.name) / "component.py"
        component.write_bytes(b"")
        item = SimpleNamespace(
            path=component,
            sha256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        )
        installation = SimpleNamespace(
            executable=item, components=(item,), macos_requirement=None, digest="a" * 64
        )
        identity = PeerIdentity(
            "windows",
            "fixture-user",
            "fixture-session",
            100,
            "start",
            installation.digest,
            "instance",
        )
        binding = SimpleNamespace(
            identity=identity,
            installation=installation,
            check=lambda checkpoint: checkpoint(),
            _check_process=lambda: None,
            close=lambda: None,
        )
        parent = SimpleNamespace(
            identity=PeerIdentity(
                "windows",
                "fixture-user",
                "fixture-session",
                101,
                "start",
                installation.digest,
                "instance",
            ),
            installation=installation,
            check=lambda checkpoint: checkpoint(),
            _check_process=lambda: None,
            close=lambda: None,
        )
        listener = SimpleNamespace(local=binding, close=lambda: None)
        authority = ConnectionAuthority(self.engine, identity)
        runtime = WorkerRuntime(listener, authority, parent, max_states=16, max_bytes=16384)
        with patch.object(runtime.registry, "depart_clients", side_effect=AssertionError):
            runtime.close()
        self.assertTrue(authority._closed)

    def _connection_fixture(self):
        from types import SimpleNamespace

        from deskweave.transport.authority import ConnectionAuthority
        from deskweave.transport.connection import ClientConnection
        from deskweave.transport.protocol import ConnectionPolicy, PeerIdentity

        identity = PeerIdentity(
            "windows",
            "fixture-user",
            "fixture-session",
            100,
            "start",
            "a" * 64,
            "instance",
        )
        authority = ConnectionAuthority(self.engine, identity)
        credential = authority.authorize(ConnectionPolicy(frozenset({"run.read"})), lifetime=60.0)
        ticket = authority.issue(credential, identity)
        client = ClientConnection(ticket, identity, identity)
        channel = SimpleNamespace(
            local=identity,
            peer=identity,
            max_frame_bytes=16384,
            check=lambda _check_time=None: None,
            _check_identity=lambda _check_time=None: None,
            close=lambda: None,
        )
        return authority, credential, client, channel

    def test_serve_connection_subscribe_concurrent_revoke_does_not_fail(self):
        from threading import Event, current_thread

        from deskweave.errors import DeskWeaveError
        from deskweave.transport.native.service import serve_connection

        run = self.start()
        authority, credential, client, channel = self._connection_fixture()
        queued = [client.start()]
        receiver, revoked = current_thread(), Event()
        sweep = authority.sweep

        def sweep_after_revocation():
            # Isolate revocation during the subscription reply. The concurrent
            # maintenance rejection is exercised by _serve_during_revocation.
            if current_thread() is not receiver:
                self.assertTrue(revoked.wait(5))
            sweep()

        def receive(*, budget):
            budget.check()
            if not queued:
                raise DeskWeaveError("TRANSPORT_CLOSED", "传输已关闭。")
            return queued.pop(0)

        def send(payload, *, budget=None, **_kwargs):
            if budget is not None:
                budget.check()
            if payload.get("kind") == "connection.challenge":
                queued.append(client.receive(payload))
            elif payload.get("kind") == "connection.ready":
                client.receive(payload)
                queued.append(
                    client.request("event.subscribe", {"runId": run}, request_id="sub-race")
                )
            elif payload.get("replyTo") == "sub-race":
                self.assertTrue(payload["ok"], payload)
                self.assertIn(payload["result"]["subscriptionId"], self.engine.events.subscriptions)
                authority.revoke(credential)
                revoked.set()

        channel.receive, channel.send = receive, send
        with (
            patch.object(authority, "sweep", sweep_after_revocation),
            self.assertRaises(DeskWeaveError) as ctx,
        ):
            serve_connection(channel, authority)
        self.assertEqual(ctx.exception.code, "TRANSPORT_CLOSED")
        self.assertEqual(self.engine.events.subscriptions, {})

    def _serve_during_revocation(self, cleanup_error=None, *, revoke_at_send=False):
        from threading import Event

        from deskweave.transport.native._common import Budget
        from deskweave.transport.native.service import serve_connection

        authority, credential, client, channel = self._connection_fixture()
        waiting, sending, closed = Event(), Event(), Event()
        queued = [client.start()]

        def receive(*, budget):
            if queued:
                return queued.pop()
            waiting.set()
            if revoke_at_send:
                self.assertTrue(sending.wait(5))
                authority.revoke(credential)
            else:
                self.assertTrue(closed.wait(5))
            budget.check()
            self.fail("revoked connection still reading")

        def send(payload, *, cancel=None, **_options):
            if cancel is not None:
                sending.set()
                self.assertTrue(cancel.wait(5))
                Budget(2, cancel=cancel).check()
                self.fail("event delivered after revocation")
            answer = client.receive(payload)
            if answer is not None:
                queued.append(answer)

        def pending(_session):
            self.assertTrue(waiting.wait(5))
            if revoke_at_send:
                return "subscription", [{"seq": 1}]
            # Invalidate the grant between the two checks of the maintenance
            # budget, before the revoking thread closes the transport.
            with authority._lock:
                authority._revoke_client_locked(credential.client_id)

        def close():
            if not closed.is_set():
                closed.set()
                if cleanup_error is not None:
                    raise cleanup_error

        channel.receive, channel.send, channel.close = receive, send, close
        with patch.object(self.engine.events, "pending", pending):
            serve_connection(channel, authority)

    def test_maintenance_revocation_interrupts_receive_once(self):
        from deskweave.errors import DeskWeaveError

        with self.assertRaises(DeskWeaveError) as caught:
            self._serve_during_revocation()
        self.assertEqual(caught.exception.code, "ACCESS_DENIED")

    def test_revocation_cancels_a_pending_send_without_another_failure(self):
        from deskweave.errors import DeskWeaveError

        with self.assertRaises(DeskWeaveError) as caught:
            self._serve_during_revocation(revoke_at_send=True)
        self.assertEqual(caught.exception.code, "TRANSPORT_CLOSED")

    def test_maintenance_revocation_preserves_channel_close_failure(self):
        failure = OSError("channel cleanup")
        with self.assertRaises(BaseExceptionGroup) as caught:
            self._serve_during_revocation(failure)
        self.assertIn(failure, caught.exception.exceptions)
