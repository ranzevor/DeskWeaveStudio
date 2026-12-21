import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock, patch

from deskweave.adapters.backup import backup_workspace
from deskweave.adapters.receipts import find_receipt
from deskweave.adapters.runtime_settings import read_settings_state
from deskweave.adapters.workspace import Workspace
from deskweave.contracts import validate
from deskweave.domain.settings import Settings
from deskweave.errors import DeskWeaveError
from tests.engine.test_service import EngineCase


def change(key, value):
    return {"op": "set", "key": key, "value": value}


def reset(key):
    return {"op": "reset", "key": key}


def batch(snapshot, *updates):
    return {
        "scope": snapshot["scope"],
        "expectedVersion": snapshot["version"],
        "expectedBaseVersion": snapshot["baseVersion"],
        "updates": list(updates),
    }


class SettingsStorageTests(unittest.TestCase):
    def test_read_identifies_invalid_persisted_runtime_settings(self):
        cases = (
            ((1, 3, None, None, 2), "设置版本或重启版本超出有效范围，或重启版本早于设置版本"),
            ((1, 0, 16, None, 0), "初始设置版本不能含有覆盖值"),
            ((1, 1, 129, None, 1), "排队上限（runtime.maxQueuedRuns）必须是 0 到 128 的整数"),
            (
                (1, 1, None, "unknown", 1),
                "接管策略（runtime.interruptPolicy）必须为 pause 或 ignore",
            ),
        )
        db = Mock(spec=sqlite3.Connection)
        for row, reason in cases:
            with self.subTest(reason=reason):
                db.execute.return_value.fetchall.return_value = [row]
                with self.assertRaises(DeskWeaveError) as raised:
                    read_settings_state(db)
                self.assertEqual(
                    raised.exception.as_dict(),
                    {
                        "code": "STORAGE_CORRUPT",
                        "message": (
                            f"工作空间运行设置损坏：{reason}。"
                            "请保留原工作空间；有完整备份时，可恢复到新目录。"
                        ),
                        "retry": "never",
                    },
                )


class SettingsReadTests(EngineCase):
    def setUp(self):
        super().setUp()
        self.editor = self.engine.open_session(
            "reader", {"settings.read"}, local=True, capabilities={"platform-settings-v1"}
        )

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def test_read_lists_current_overrides_sources_and_pending_user_version(self):
        settings = self.engine.settings
        key = "runtime.maxQueuedRuns"
        settings.update(batch(settings.read("user"), change(key, 5), change("ui.theme", "dark")))
        settings.update(batch(settings.read("workspace"), change(key, 3)))
        settings.update(batch(settings.read("user"), change("agent.previewHz", 10)))

        user = self.success("settings.read", {"scope": "user"})
        self.assertEqual(user, settings.read("user"))
        self.assertEqual((user["version"], user["baseVersion"], user["values"][key]), (2, None, 5))
        params = {"scope": "workspace"}
        workspace = self.success("settings.read", params, request_id="snapshot")
        self.assertEqual((workspace["version"], workspace["baseVersion"]), (1, 2))
        self.assertEqual(workspace["overrides"], {key: 3})
        self.assertEqual(workspace["sources"][key], "workspace")
        self.assertEqual(workspace["sources"]["ui.theme"], "user")
        self.assertEqual(workspace["sources"]["input.hotkeys"], "default")
        self.assertEqual(
            workspace["pending"],
            [{"key": "agent.previewHz", "activation": "restartAgent", "savedVersion": 2}],
        )
        workspace["values"]["input.hotkeys"].clear()
        workspace["pending"].clear()
        settings.update(batch(settings.read("workspace"), reset(key)))
        inherited = self.success("settings.read", params, request_id="snapshot")
        self.assertEqual(inherited, settings.read("workspace"))
        self.assertEqual((inherited["values"][key], inherited["sources"][key]), (5, "user"))
        self.assertEqual(inherited["pending"], user["pending"])
        self.assertEqual(inherited["values"]["input.hotkeys"], user["values"]["input.hotkeys"])

    def test_read_rejects_extra_fields_and_does_not_grant_write_permission(self):
        for params in ({}, {"scope": "default"}, {"scope": "user", "platform": "windows"}):
            reply = self.request("settings.read", params)
            self.assertEqual(reply["error"]["code"], "INVALID_ARGUMENT")
        snapshot = self.success("settings.read", {"scope": "workspace"})
        params = batch(snapshot, change("runtime.maxQueuedRuns", 3))
        self.assertEqual(self.request("settings.update", params)["error"]["code"], "ACCESS_DENIED")
        self.assertEqual(self.success("settings.read", {"scope": "workspace"}), snapshot)

    def test_viewer_must_still_be_authorized_after_reading_the_snapshot(self):
        read = self.engine.settings.read

        def close_reader(scope):
            result = read(scope)
            self.engine.close_session(self.editor.id)
            return result

        with patch.object(self.engine.settings, "read", side_effect=close_reader):
            reply = self.request("settings.read", {"scope": "user"})
        self.assertEqual(reply["error"]["code"], "ACCESS_DENIED")
        self.assertNotIn("result", reply)


class SettingsWriteTests(EngineCase):
    queue = "runtime.maxQueuedRuns"
    policy = "runtime.interruptPolicy"

    def setUp(self):
        super().setUp()
        self.editor = self.connect()

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def connect(self, client="host", *, rights=None, local=True, version=1, legacy=False):
        return self.engine.open_session(
            client,
            {"settings.read", "settings.write"} if rights is None else rights,
            local=local,
            authorization_version=version,
            capabilities=set() if legacy else {"platform-settings-v1"},
        )

    def reopen(self):
        self.engine.close()
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.editor = self.connect()

    def read(self):
        return self.success("settings.read", {"scope": "workspace"})

    def denied(self, code, method, params, **options):
        reply = self.request(method, params, **options)
        self.assertEqual(reply["error"]["code"], code)
        self.assertNotIn("result", reply)
        return reply["error"]

    def test_reset_inherits_user_values_and_both_versions_protect_the_batch(self):
        old = self.read()
        user = self.success("settings.read", {"scope": "user"})
        self.engine.settings.update(batch(user, change(self.queue, 3)))
        edits = change(self.queue, 0), change(self.policy, "ignore")
        stale = self.denied("SETTINGS_CONFLICT", "settings.update", batch(old, *edits))
        self.assertEqual(stale["details"], {"currentVersion": 0, "currentBaseVersion": 1})
        initial = self.read()
        changed = self.success("settings.update", batch(initial, *edits))
        self.assertEqual(changed["activation"], "nextRun")
        self.assertEqual(changed["snapshot"], self.read())
        self.assertEqual(changed["snapshot"]["overrides"], {self.queue: 0, self.policy: "ignore"})
        stale = self.denied("SETTINGS_CONFLICT", "settings.update", batch(initial, *edits))
        self.assertEqual(stale["details"], {"currentVersion": 1, "currentBaseVersion": 1})
        same = self.success("settings.update", batch(self.read(), *edits))
        self.assertEqual(same["activation"], "immediate")
        self.assertEqual(same["snapshot"], changed["snapshot"])
        self.assertEqual(
            [(row["key"], row["changed"]) for row in same["changes"]],
            [(self.queue, False), (self.policy, False)],
        )
        clear = batch(self.read(), reset(self.queue), reset(self.policy))
        restored = self.success("settings.update", clear)["snapshot"]
        self.assertEqual((restored["version"], restored["overrides"]), (2, {}))
        self.assertEqual(restored["values"][self.queue], 3)
        self.assertEqual(restored["sources"][self.queue], "user")
        self.assertEqual(restored["sources"][self.policy], "default")
        self.reopen()
        reopened = self.read()
        # The transient user layer is gone. Its old pair of versions must
        # not work again if a new user edit later takes the same base version.
        self.assertEqual((reopened["version"], reopened["overrides"]), (3, {}))
        self.assertEqual(reopened["values"][self.queue], 16)
        self.assertEqual(reopened["sources"][self.queue], "default")

    def test_unsupported_or_duplicate_changes_do_not_commit_any_part_of_a_batch(self):
        user = self.success("settings.read", {"scope": "user"})
        current = self.read()
        first = change(self.queue, 128)
        cache = "storage.imageCacheMiB"
        other = change(cache, 64)
        with self.workspace.transaction() as db:
            stored = read_settings_state(db)
        for params, repeated_at in (
            (batch(user, first), None),
            (batch(current, first, other), None),
            (batch(current, first, reset(self.queue)), 1),
            (batch(current, other, reset(cache)), 1),
            (batch(current, first, other, reset(cache)), 2),
            (batch(user, first, reset(self.queue)), 1),
        ):
            with self.subTest(params=params):
                code = "METHOD_UNAVAILABLE" if repeated_at is None else "INVALID_ARGUMENT"
                error = self.denied(code, "settings.update", params, request_id="edit")
                if repeated_at is not None:
                    self.assertEqual(error["details"], {"fieldPath": f"/updates/{repeated_at}/key"})
                self.assertEqual(self.read(), current)
                self.assertEqual(self.success("settings.read", {"scope": "user"}), user)
                status = self.success("request.status", {"requestId": "edit"})
                self.assertEqual((status["state"], status["result"]), ("notReceived", None))
                with self.workspace.transaction() as db:
                    self.assertEqual(read_settings_state(db), stored)

    def test_restart_keeps_latest_values_and_replays_the_original_receipt(self):
        first = batch(self.read(), change(self.queue, 128), change(self.policy, "ignore"))
        original = self.success("settings.update", first, request_id="edit")
        second = batch(original["snapshot"], change(self.queue, 0))
        latest = self.success("settings.update", second)["snapshot"]
        self.reopen()
        self.assertEqual(self.read(), latest)
        query = {"requestId": "edit"}
        status = self.success("request.status", query)
        self.assertEqual((status["state"], status["result"]), ("finished", original))
        self.assertEqual(self.success("settings.update", first, request_id="edit"), original)
        self.denied("REQUEST_CONFLICT", "settings.update", second, request_id="edit")
        self.assertEqual(self.read(), latest)

    def test_published_settings_follow_the_commit_even_if_its_acknowledgement_is_lost(self):
        before = self.read()
        params = batch(before, change(self.queue, 0), change(self.policy, "ignore"))
        query = {"requestId": "batch"}
        commit = self.workspace._begin_or_commit
        attempts = []

        def interrupt(db, *args, **kwargs):
            if not kwargs["commit"]:
                return commit(db, *args, **kwargs)
            self.assertEqual(self.engine.settings.read("workspace"), before)
            attempts.append(True)
            if len(attempts) == 2:
                commit(db, *args, **kwargs)
            raise sqlite3.OperationalError("interrupted commit")

        with patch.object(self.workspace, "_begin_or_commit", interrupt):
            self.denied("STORAGE_UNAVAILABLE", "settings.update", params, request_id="batch")
        self.assertEqual(self.read(), before)
        self.assertEqual(self.success("request.status", query)["state"], "notReceived")
        with patch.object(self.workspace, "_begin_or_commit", interrupt):
            result = self.success("settings.update", params, request_id="batch")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.read(), result["snapshot"])
        self.assertEqual(result["snapshot"]["version"], 1)
        self.assertEqual(self.success("request.status", query)["result"], result)
        self.reopen()
        self.assertEqual(self.read(), result["snapshot"])

    def test_historical_response_never_installs_user_values_or_unedited_host_overrides(self):
        host = self.engine.settings
        host.update(
            batch(host.read("user"), change("ui.theme", "dark"), change("agent.previewHz", 10))
        )
        host.update(batch(self.read(), change(self.policy, "ignore")))
        params = batch(self.read(), change(self.queue, 2))
        result = self.success("settings.update", params, request_id="history")
        self.assertEqual(result["snapshot"]["values"]["ui.theme"], "dark")
        self.assertEqual(result["snapshot"]["values"][self.policy], "ignore")
        self.reopen()
        self.assertEqual(self.success("settings.update", params, request_id="history"), result)
        self.assertEqual(self.read()["overrides"], {self.queue: 2})
        self.assertEqual(self.read()["values"][self.policy], "pause")
        self.assertEqual(self.read()["sources"]["ui.theme"], "default")
        self.assertEqual(self.engine.settings.read("user")["version"], 0)

    def test_offline_edit_cannot_reuse_a_temporary_version_after_restart(self):
        self.engine.settings.update(batch(self.read(), change(self.policy, "ignore")))
        old = self.read()
        self.assertEqual(old["version"], 1)
        self.reopen()
        reopened = self.read()
        self.assertEqual((reopened["version"], reopened["overrides"]), (2, {}))
        latest = self.success("settings.update", batch(reopened, change(self.policy, "pause")))
        stale = self.denied("SETTINGS_CONFLICT", "settings.update", batch(old, reset(self.policy)))
        self.assertEqual(stale["details"], {"currentVersion": 3, "currentBaseVersion": 0})
        self.assertEqual(self.read(), latest["snapshot"])

    def test_writing_an_existing_temporary_value_changes_the_persisted_layer(self):
        self.success("settings.update", batch(self.read(), change(self.queue, 8)))
        self.engine.settings.update(batch(self.read(), change(self.queue, 9)))
        self.success("settings.update", batch(self.read(), change(self.policy, "ignore")))
        for edit in (change(self.queue, 9), reset(self.policy)):
            if edit["op"] == "reset":
                self.engine.settings.update(batch(self.read(), edit))
            before = self.read()
            saved = self.success("settings.update", batch(before, edit))
            self.assertTrue(saved["changes"][0]["changed"])
            self.assertEqual(saved["activation"], "nextRun")
            self.assertEqual(saved["snapshot"]["version"], before["version"] + 1)
            again = self.success("settings.update", batch(self.read(), edit))
            self.assertFalse(again["changes"][0]["changed"])
            self.assertEqual(again["snapshot"], saved["snapshot"])
        self.reopen()
        self.assertEqual(self.read()["overrides"], {self.queue: 9})

    def test_failed_commit_readback_is_resolved_before_settings_are_used_again(self):
        self.engine.settings.update(batch(self.read(), change(self.queue, 3)))
        self.success("settings.update", batch(self.read(), change(self.policy, "ignore")))
        params = batch(self.read(), change(self.policy, "pause"))
        commit = self.workspace._begin_or_commit
        committed = False

        def lose_reply(db, *args, **options):
            nonlocal committed
            commit(db, *args, **options)
            if options["commit"]:
                committed = True
                raise sqlite3.OperationalError("lost reply")

        def lookup(*args):
            if committed:
                raise sqlite3.OperationalError("readback unavailable")
            return find_receipt(*args)

        with patch("deskweave.engine.settings_service.find_receipt", lookup):
            with patch.object(self.workspace, "_begin_or_commit", lose_reply):
                self.denied("STORAGE_UNAVAILABLE", "settings.update", params, request_id="once")
            self.denied("STORAGE_UNAVAILABLE", "settings.read", {"scope": "workspace"})
        self.assertEqual(self.engine.runs.planner.read_interrupt_policy(), "pause")
        result = self.success("request.status", {"requestId": "once"})["result"]
        self.assertEqual(self.read(), result["snapshot"])
        self.assertEqual(self.read()["overrides"], {self.queue: 3, self.policy: "pause"})
        self.assertEqual(self.success("settings.update", params, request_id="once"), result)
        self.reopen()
        self.assertEqual(self.read()["overrides"], {self.policy: "pause"})

    def test_a_current_receipt_with_transient_values_requires_a_newer_restart_version(self):
        self.engine.settings.update(batch(self.read(), change(self.policy, "ignore")))
        self.success("settings.update", batch(self.read(), change(self.queue, 8)))
        with self.workspace.transaction() as db:
            state = db.execute("SELECT version,restart_version FROM workspace_settings").fetchone()
            self.assertEqual(tuple(state), (2, 3))
            db.execute("UPDATE workspace_settings SET restart_version=version")
        destination = self.directory.parent / "backup"
        with self.assertRaises(DeskWeaveError) as backup:
            backup_workspace(self.workspace, destination)
        self.assertEqual(backup.exception.code, "STORAGE_CORRUPT")
        self.assertFalse((destination / "manifest.json").exists())
        self.engine.close()
        with self.assertRaises(DeskWeaveError) as opening:
            Workspace(self.directory)
        self.assertEqual(opening.exception.code, "STORAGE_CORRUPT")

    def test_receipt_validation_rejects_a_mismatched_inherited_value(self):
        params = batch(self.read(), change(self.queue, 3))
        self.success("settings.update", params, request_id="edit")
        with self.workspace.transaction() as db:
            db.execute(
                "UPDATE command_receipt SET result=json_set(result, ?, ?) "
                "WHERE method='settings.update'",
                ('$.snapshot.values."runtime.interruptPolicy"', "ignore"),
            )
        self.denied("STORAGE_CORRUPT", "request.status", {"requestId": "edit"})
        self.engine.close()
        with self.assertRaises(DeskWeaveError) as caught:
            Workspace(self.directory)
        self.assertEqual(caught.exception.code, "STORAGE_CORRUPT")

    def test_write_and_receipt_require_the_original_local_authorization(self):
        params = batch(self.read(), change(self.queue, 1))
        remote = self.connect(local=False)
        self.denied("ACCESS_DENIED", "settings.update", params, session=remote, request_id="edit")
        writer = self.connect(rights={"settings.write"})
        self.denied("ACCESS_DENIED", "settings.read", {"scope": "workspace"}, session=writer)
        saved = self.success("settings.update", params, session=writer, request_id="edit")
        self.engine.close_session(writer.id)
        query = {"requestId": "edit"}
        self.assertEqual(self.success("request.status", query)["result"], saved)
        reader = self.connect(rights={"settings.read"})
        for session in (reader, remote, self.connect(version=2)):
            self.denied("ACCESS_DENIED", "request.status", query, session=session)
            self.denied(
                "ACCESS_DENIED", "settings.update", params, session=session, request_id="edit"
            )
        other = self.success("request.status", query, session=self.connect("other"))
        self.assertEqual(other["state"], "notReceived")

    def test_platform_negotiation_precedes_the_write_and_applies_to_replay(self):
        legacy = self.connect(legacy=True)
        before = self.read()
        params = batch(before, change(self.policy, "ignore"))
        options = {"session": legacy, "request_id": "edit"}
        if before["platform"] == "windows":
            saved = self.success("settings.update", params, **options)
            self.assertNotIn("platform", saved["snapshot"])
        else:
            self.denied("SCHEMA_UNSUPPORTED", "settings.update", params, **options)
            self.assertEqual(self.read(), before)
        current = self.success("settings.update", params, request_id="edit")
        self.assertEqual(current["snapshot"]["platform"], before["platform"])
        query = {"requestId": "edit"}
        if before["platform"] == "windows":
            self.assertEqual(self.success("request.status", query, session=legacy)["result"], saved)
        else:
            self.denied("SCHEMA_UNSUPPORTED", "request.status", query, session=legacy)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings("windows")

    def apply(self, scope, *updates):
        result = self.settings.update(batch(self.settings.read(scope), *updates))
        validate("urn:deskweave:settings:1#/$defs/updateResult", result)
        self.assertEqual(result["snapshot"], self.settings.read(scope))
        return result

    def rejected(self, request, code="INVALID_ARGUMENT"):
        user = self.settings.read("user")
        workspace = self.settings.read("workspace")
        with self.assertRaises(DeskWeaveError) as caught:
            self.settings.update(request)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.settings.read("user"), user)
        self.assertEqual(self.settings.read("workspace"), workspace)
        return caught.exception

    def test_defaults_are_platform_specific_and_snapshots_are_detached(self):
        for platform in ("windows", "linux", "macos"):
            settings = Settings(platform)
            user = settings.read("user")
            workspace = settings.read("workspace")
            for snapshot in (user, workspace):
                validate("urn:deskweave:settings:1#/$defs/snapshot", snapshot)
                self.assertEqual(snapshot["platform"], platform)
                self.assertEqual(snapshot["version"], 0)
                self.assertEqual(snapshot["overrides"], {})
                self.assertEqual(set(snapshot["sources"].values()), {"default"})
                self.assertEqual(snapshot["sources"].keys(), snapshot["values"].keys())
                self.assertEqual(snapshot["pending"], [])
            self.assertIsNone(user["baseVersion"])
            self.assertEqual(workspace["baseVersion"], 0)
            self.assertEqual(user["values"], workspace["values"])
            keys = user["values"]["input.hotkeys"]
            expected = "Ctrl+Alt+F12" if platform == "macos" else "Ctrl+Alt+Pause"
            self.assertEqual(keys["emergencyStop"], expected)
            keys.clear()
            self.assertEqual(settings.read("user")["values"], workspace["values"])

    def test_workspace_reset_inherits_the_latest_user_value_and_null_is_a_value(self):
        key = "runtime.maxQueuedRuns"
        days = "storage.runRetentionDays"
        self.apply("user", change(key, 4))
        first = self.apply("workspace", change(key, 4), change(days, None))
        self.assertEqual(first["activation"], "mixed")
        self.assertTrue(all(item["changed"] for item in first["changes"]))
        self.assertIsNone(first["snapshot"]["overrides"][days])
        self.assertEqual(first["snapshot"]["sources"][key], "workspace")
        self.apply("user", change(key, 8))
        current = self.settings.read("workspace")
        self.assertEqual((current["version"], current["baseVersion"]), (1, 2))
        self.assertEqual(current["values"][key], 4)
        result = self.apply("workspace", reset(key), change(days, None))
        self.assertEqual(result["activation"], "nextRun")
        self.assertEqual([entry["changed"] for entry in result["changes"]], [True, False])
        snapshot = result["snapshot"]
        self.assertEqual(snapshot["sources"][key], "user")
        self.assertEqual(snapshot["values"][key], 8)
        self.assertNotIn(key, snapshot["overrides"])
        self.assertEqual(self.apply("workspace", reset(days))["snapshot"]["values"][days], 30)
        self.assertEqual(self.settings.read("user")["version"], 2)

    def test_noop_and_same_value_override_have_different_versions(self):
        key = "runtime.interruptPolicy"
        created = self.apply("user", change(key, "pause"))
        self.assertEqual(created["snapshot"]["version"], 1)
        self.assertEqual(created["snapshot"]["sources"][key], "user")
        same = self.apply("user", change(key, "pause"), reset("agent.previewHz"))
        self.assertEqual(same["activation"], "immediate")
        self.assertEqual(same["snapshot"], created["snapshot"])
        self.assertFalse(any(item["changed"] for item in same["changes"]))
        cleared = self.apply("user", reset(key))
        self.assertEqual(cleared["snapshot"]["version"], 2)
        self.assertEqual(cleared["snapshot"]["sources"][key], "default")

    def test_pending_restart_belongs_to_the_user_version(self):
        key = "agent.previewHz"
        pending = [{"key": key, "activation": "restartAgent", "savedVersion": 1}]
        mixed = self.apply(
            "user",
            change(key, 10),
            change("ui.theme", "dark"),
            change("runtime.interruptPolicy", "ignore"),
        )
        self.assertEqual(mixed["activation"], "mixed")
        self.assertEqual(mixed["snapshot"]["pending"], pending)
        self.assertEqual(self.settings.read("workspace")["pending"], pending)
        self.apply("user", change("ui.theme", "light"))
        self.apply("workspace", change("runtime.interruptPolicy", "pause"))
        self.assertEqual(self.settings.read("workspace")["pending"], pending)
        self.assertEqual(self.apply("user", reset(key))["activation"], "restartAgent")
        self.assertEqual(self.settings.read("workspace")["pending"], [])

    def test_validation_rejects_the_whole_batch_and_locates_the_field(self):
        key = "runtime.maxQueuedRuns"
        workspace = self.settings.read("workspace")
        for invalid in (
            change(key, True),
            change(key, -1),
            change(key, 129),
            change(key, 2.5),
            change("ui.theme", "dark"),
            reset("ui.theme"),
            reset("unknown"),
            change("runtime.interruptPolicy", "other"),
            reset("storage.imageCacheMiB"),
        ):
            with self.subTest(row=invalid):
                request = batch(workspace, change("storage.imageCacheMiB", 64), invalid)
                error = self.rejected(request)
                self.assertTrue(error.details["fieldPath"].startswith("/updates/1"))
        self.rejected(batch(workspace))
        self.rejected({**batch(workspace, change(key, 0)), "expectedBaseVersion": None})
        self.rejected({**batch(workspace, reset(key)), "expectedVersion": False})
        self.rejected({**batch(workspace, reset(key)), "other": "extra"})
        self.apply("workspace", change(key, 0))
        self.apply("workspace", change(key, 128))

    def test_retention_switches_do_not_enter_the_update_channel(self):
        for key in ("storage.runRetentionEnabled", "storage.observationRetentionEnabled"):
            for scope in ("user", "workspace"):
                snapshot = self.settings.read(scope)
                self.assertFalse(snapshot["values"][key])
                self.rejected(batch(snapshot, change(key, True)))
                self.rejected(batch(snapshot, reset(key)))

    def test_stale_base_and_stale_layer_report_actual_versions(self):
        first = self.settings.read("workspace")
        self.apply("user", change("runtime.maxQueuedRuns", 7))
        old = self.rejected(batch(first, reset("runtime.maxQueuedRuns")), "SETTINGS_CONFLICT")
        self.assertEqual(old.details, {"currentVersion": 0, "currentBaseVersion": 1})
        edit = self.settings.read("workspace")
        self.apply("workspace", change("runtime.maxQueuedRuns", 10))
        old = self.rejected(batch(edit, change("runtime.maxQueuedRuns", 11)), "SETTINGS_CONFLICT")
        self.assertEqual(old.details, {"currentVersion": 1, "currentBaseVersion": 1})

    def test_one_version_has_one_winning_writer(self):
        settings = self.settings
        snapshot = settings.read("workspace")
        ready = Barrier(2)

        def submit(size):
            request = batch(snapshot, change("runtime.maxQueuedRuns", size))
            ready.wait(timeout=5)
            try:
                settings.update(request)
            except DeskWeaveError as error:
                self.assertEqual(error.code, "SETTINGS_CONFLICT")
                return None
            return size

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, [7, 9]))
        self.assertEqual(results.count(None), 1)
        current = settings.read("workspace")
        self.assertEqual(current["version"], 1)
        self.assertEqual(current["values"]["runtime.maxQueuedRuns"], next(filter(None, results)))

    def test_hotkey_aliases_are_canonical_and_not_shared_with_the_caller(self):
        keys = self.settings.read("user")["values"]["input.hotkeys"]
        keys["recordToggle"] = " meta +\tCtrl + shift + b "
        result = self.apply("user", change("input.hotkeys", keys))
        snapshot = result["snapshot"]
        canonical = "Ctrl+Shift+Win+B"
        self.assertEqual(snapshot["values"]["input.hotkeys"]["recordToggle"], canonical)
        keys.clear()
        snapshot["overrides"]["input.hotkeys"].clear()
        self.assertEqual(
            self.settings.read("user")["values"]["input.hotkeys"]["recordToggle"], canonical
        )

    def test_reserved_conflicting_and_invalid_hotkeys_do_not_replace_valid_ones(self):
        for platform, key in (
            ("windows", "Meta+L"),
            ("windows", "Win+Meta+X"),
            ("windows", "Ctrl+Ctrl+K"),
            ("windows", "Ctrl+K+Alt"),
            ("macos", "Meta+Space"),
            ("linux", "Ctrl+Alt+F9"),
            ("macos", "Win+X"),
            ("linux", "Shift+A"),
            ("linux", "Alt+Ctrl+P"),
            ("windows", "Ctrl+K"),
            ("windows", "Ctrl+K\n"),
        ):
            with self.subTest(platform=platform, key=key):
                self.settings = Settings(platform)
                user = self.settings.read("user")
                keys = {**user["values"]["input.hotkeys"], "recordToggle": key}
                error = self.rejected(batch(user, change("input.hotkeys", keys)))
                self.assertIn("全局快捷键", error.message)
                self.assertTrue(error.details["fieldPath"].startswith("/updates/0/value"))
