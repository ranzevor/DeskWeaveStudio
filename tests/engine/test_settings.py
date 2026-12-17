import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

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

    def test_read_rejects_extra_fields_and_does_not_register_writes(self):
        for params in ({}, {"scope": "default"}, {"scope": "user", "platform": "windows"}):
            reply = self.request("settings.read", params)
            self.assertEqual(reply["error"]["code"], "INVALID_ARGUMENT")
        self.assertNotIn("settings.update", self.engine.methods)
        self.assertEqual(self.engine.settings.read("user")["version"], 0)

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
