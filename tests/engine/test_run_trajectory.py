import io
import time
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from deskweave.adapters.assets import Assets
from deskweave.adapters.runs import RunStore
from deskweave.domain.execution_control import compute_segment_payload_hash
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps, loads
from tests.engine import (
    test_assets,
    test_lease_control_agent,
    test_run_text_agent,
    test_text_actions,
)
from tests.engine.test_lease_control_agent import control
from tests.engine.test_run_text import RIGHTS, SyntheticAgent
from tests.engine.test_run_text_agent import transmitted_inputs
from tests.engine.test_runtime import flow, node, path
from tests.engine.test_service import EngineCase


class TrajectoryAssetReadTests(EngineCase):
    make_engine = test_text_actions.TextActionTests.make_engine

    def tearDown(self):
        try:
            self.engine.close()
        finally:
            super().tearDown()

    def test_accepted_runs_read_their_bound_trajectory_versions_after_an_update(self):
        runtime, monitor = self.engine.runs.runtime, self.engine.runs.emergency
        self.enterContext(patch.object(monitor, "_start"))
        agent = self.engine._desktop_agent = SyntheticAgent(self.engine, self.engine.clock)
        self.editor = self.engine.open_session(
            "trajectory-reader", RIGHTS | {"asset.read"}, local=True
        )
        target = self.success("target.select", {"selectionGrant": "synthetic-selection"})
        assets = Assets(self.workspace)
        value = flow(
            "read-stroke",
            [
                node("hold", "time.wait", {"durationMs": 0}, next="play"),
                node(
                    "play",
                    "input.trajectory",
                    {
                        "target": "editor",
                        "trajectory": "stroke",
                        "displayMapping": {"mode": "original"},
                    },
                ),
            ],
            targets={"editor": {"kind": "window", "required": True}},
            resources={"stroke": {"kind": "trajectory"}},
        )

        def save(x, *, base=None, expected_version=None):
            asset = assets.put(
                "line",
                "线条",
                "trajectory",
                io.BytesIO(dumps(test_assets.trajectory(x))),
                expected_version=expected_version,
            )
            saved = self.success(
                "workflow.save",
                {
                    "workflowId": value["id"],
                    "draftVersion": 1 if base is None else 2,
                    "baseRevision": base,
                    "definition": value,
                    "dependencies": {"stroke": test_assets.AssetsTests.binding(asset)},
                },
            )
            return asset["assetVersion"], saved["revision"]

        observed = []

        def refuse_upload(data, **_options):
            observed.append(
                tuple(
                    (event["x"], event["y"])
                    for event in loads(data)["events"]
                    if event["kind"] == "pointer.move"
                )
            )
            raise DeskWeaveError("METHOD_UNAVAILABLE", "合成观察不执行轨迹上传。")

        upload = self.enterContext(
            patch.object(agent, "upload_trajectory", side_effect=refuse_upload)
        )
        submit = self.enterContext(
            patch.object(
                agent,
                "segment_submit",
                side_effect=AssertionError("未上传的轨迹不能提交。"),
            )
        )

        def finish(run_id, revision):
            runtime.pump()
            monitor._poll()  # Release the existing synthetic lease.
            monitor._poll()  # Confirm the release through the normal observer.
            runtime.pump()
            snapshot = self.success("run.snapshot", {"runId": run_id})
            self.assertEqual((snapshot["revision"], snapshot["state"]), (revision, "failed"))
            self.assertEqual((snapshot["cleanup"], snapshot["effectCount"]), ("notRequired", 0))
            state = runtime.read_state(run_id, access=self.engine.run_access(self.editor))
            self.assertEqual(state["error"]["code"], "METHOD_UNAVAILABLE")

        first, old_revision = save(1)
        old_params = {
            "workflowId": value["id"],
            "revision": old_revision,
            "targets": {"editor": target["targetToken"]},
            "inputs": {},
            "detached": False,
        }
        old = self.success("run.start", old_params, request_id="read-old")
        self.assertEqual((old["accepted"], old["state"]), (True, "queued"))
        monitor._poll()
        for _ in range(3):  # Attach, start, then publish the waiting frame.
            self.assertTrue(runtime.tick())
        waiting = self.success("run.snapshot", {"runId": old["runId"]})
        self.assertEqual((waiting["state"], waiting["revision"]), ("running", old_revision))
        page = self.success(
            "query.read",
            {"collectionId": waiting["framesQuery"]["collectionId"], "kind": "runFrames"},
        )
        self.assertEqual(len(page["items"]), 1)
        frame = page["items"][0]["value"]
        self.assertEqual(
            (frame["parentId"], frame["nodeId"], frame["state"], frame["revision"]),
            (None, "hold", "waiting", old_revision),
        )
        upload.assert_not_called()

        second, new_revision = save(9, base=old_revision, expected_version=first)
        self.assertNotEqual(second, first)
        self.assertNotEqual(new_revision, old_revision)
        finish(old["runId"], old_revision)
        self.assertEqual(observed, [((1, 2), (2, 3))])

        new_params = old_params | {"revision": new_revision}
        new = self.success("run.start", new_params, request_id="read-new")
        self.assertEqual((new["accepted"], new["state"]), (True, "queued"))
        self.assertNotEqual(new["runId"], old["runId"])
        monitor._poll()
        finish(new["runId"], new_revision)
        self.assertEqual(observed, [((1, 2), (2, 3)), ((9, 2), (10, 3))])

        original_read = Assets.read_window_trajectory
        with patch.object(
            Assets, "read_window_trajectory", autospec=True, side_effect=original_read
        ) as read_trajectory:
            for request_id, params, accepted in (
                ("read-old", old_params, old),
                ("read-new", new_params, new),
            ):
                status = self.success("request.status", {"requestId": request_id})
                self.assertEqual((status["state"], status["result"]), ("finished", accepted))
                self.assertEqual(self.success("run.start", params, request_id=request_id), accepted)
            self.assertEqual(runtime.pump(), 0)
            read_trajectory.assert_not_called()
        self.assertEqual(upload.call_count, 2)
        submit.assert_not_called()


class TrajectoryRunTests(EngineCase):
    setUpClass = test_run_text_agent.TextRunAgentTests.setUpClass
    make_engine = test_run_text_agent.TextRunAgentTests.make_engine
    _desktop = test_run_text_agent.TextRunAgentTests._desktop
    _wait_for_state = test_run_text_agent.TextRunAgentTests._wait_for_state
    stored = test_run_text_agent.TextRunAgentTests.stored
    assert_effects = test_run_text_agent.TextRunAgentTests.assert_effects
    assert_sent = test_run_text_agent.TextRunAgentTests.assert_sent
    assert_released = test_run_text_agent.TextRunAgentTests.assert_released

    def setUp(self):
        super().setUp()
        self.assets = Assets(self.workspace)
        self.editor = self.engine.open_session("runner", RIGHTS | {"asset.read"}, local=True)

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def prepare_input(self, *, start_us=0, limit=4, mapping=None, picker=None):
        target = self.success(
            "target.select", {"selectionGrant": "test-grant-win-a"}, session=picker
        )
        value = test_assets.trajectory()
        for event in value["events"]:
            event["atUs"] += start_us
        raw = b"  " + dumps(value) + b"\n"
        asset = self.assets.put("line", "线条", "trajectory", io.BytesIO(raw))
        params = {"target": "editor", "trajectory": "stroke"}
        if mapping is not None:
            params["displayMapping"] = mapping
        play = node("play", "input.trajectory", params, next="done")
        play["store"] = "delivery"
        done = node("done", "flow.return", {"values": {"receipt": path("vars", "delivery")}})
        workflow = flow(
            "draw",
            [play, done],
            targets={"editor": {"kind": "window", "required": True}},
            resources={"stroke": {"kind": "trajectory"}},
        )
        workflow["limits"]["inputEvents"] = limit
        saved = self.success(
            "workflow.save",
            {
                "workflowId": "draw",
                "definition": workflow,
                "baseRevision": None,
                "draftVersion": 1,
                "dependencies": {"stroke": test_assets.AssetsTests.binding(asset)},
            },
        )
        return (
            asset,
            raw,
            {
                "workflowId": "draw",
                "revision": saved["revision"],
                "targets": {"editor": target["targetToken"]},
                "inputs": {},
                "detached": False,
            },
        )

    def test_prepared_replay_uses_original_version_bytes_and_one_receipt(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            asset, raw, params = self.prepare_input(mapping={"mode": "original"})
            self.assertIn("input.trajectory", self.success("system.capabilities", {})["actions"])
            plan = self.success("run.prepare", params)
            self.assertTrue(plan["valid"])
            self.assets.put(
                "line",
                "线条",
                "trajectory",
                io.BytesIO(dumps(test_assets.trajectory(9))),
                expected_version=asset["assetVersion"],
            )
            start = {**params, "planId": plan["planId"]}
            with patch.object(
                client, "upload_trajectory", wraps=client.upload_trajectory
            ) as upload:
                accepted = self.success("run.start", start, request_id="play")
                run = accepted["runId"]
                self._wait_for_state(run, "succeeded")
                self.assertEqual(self.success("run.start", start, request_id="play"), accepted)
                upload.assert_called_once()
                self.assertEqual(upload.call_args.args[0], raw)
            self.assertEqual(
                [m for m, _ in writes], ["lease.acquire", "segment.submit", "lease.release"]
            )
            segment = writes[1][1]
            reference = segment["trajectoryRef"]
            self.assertEqual(reference["sha256"], asset["sha256"])
            self.assertEqual(segment["operation"]["params"]["trajectory"], "stroke")
            self.assertEqual(
                segment["payloadHash"],
                compute_segment_payload_hash(
                    segment["targetToken"], segment["operation"], reference
                ),
            )
            self.assert_sent(client, run, segment)
            self.assertNotIn(reference["resourceId"], str(self.stored(segment["segmentId"])))

    def test_selected_entry_skips_playback_but_keeps_the_fixed_asset(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            asset, _, params = self.prepare_input(
                mapping={
                    "mode": "displayLocal",
                    "displays": [{"sourceDisplayId": "a", "targetDisplayId": "b"}],
                }
            )
            reached = self.request("run.prepare", params | {"startNode": "play"})
            self.assertEqual(reached["error"]["code"], "METHOD_UNAVAILABLE")
            params.update(startNode="done", initialVariables={"delivery": "skipped"}, targets={})
            self.editor = self.engine.open_session(
                "reader", {"run.execute", "run.read", "workflow.read", "asset.read"}, local=True
            )
            plan = self.success("run.prepare", params)
            self.assertTrue(plan["valid"])
            run = self.success("run.start", params | {"planId": plan["planId"]})["runId"]
            self._wait_for_state(run, "succeeded")
            snapshot = RunStore(self.workspace).read(run)["snapshot"]
            self.assertEqual(snapshot["assets"][0]["assetVersion"], asset["assetVersion"])
            self.assertIn("asset.read", snapshot["requiredPermissions"])
            self.assertNotIn("desktop.input", snapshot["requiredPermissions"])
            self.assertEqual(writes, [])

    def test_paused_stroke_resumes_original_cursor_after_local_confirmation(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            _, _, params = self.prepare_input(start_us=2_000_000)
            self.controller = self.engine.open_session("controller", {"run.control"})
            with patch.object(
                client, "upload_trajectory", wraps=client.upload_trajectory
            ) as upload:
                current, segment, _ = test_run_text_agent.TextRunAgentTests.active(
                    self, client, writes, params=params
                )
                run = current["runId"]
                self.success("run.pause", control(current))
                paused = self._wait_for_state(run, "paused")
                checkpoint = client.lease_status(segment["leaseId"])["pauseSnapshot"]
                cursor = checkpoint["cursor"]
                self.assertEqual(cursor["segmentId"], segment["segmentId"])
                self.assertEqual(cursor["eventCount"], 4)
                self.assertEqual(cursor["payloadHash"], segment["payloadHash"])
                self.assertEqual(paused["resume"]["availability"], "needsLocalConfirmation")
                # The synthetic Agent does not advance its lease clock during
                # local review. Keep the plan on that clock, without pausing IPC.
                plans = self.engine.runs.control.plans
                wall, mono = plans.clock(), time.monotonic()
                clock = SimpleNamespace(monotonic=lambda: mono)
                with (
                    patch("deskweave.engine.lease_control.time", clock),
                    patch("deskweave.engine.run_resume.time", clock),
                    patch.object(plans, "clock", lambda: wall),
                ):
                    _, confirmed = test_lease_control_agent.LeaseControlAgentTests.confirm(
                        self, paused, checkpoint
                    )
                    self.success("run.resume", confirmed)
                self._wait_for_state(run, "succeeded")
                upload.assert_called_once()
            self.assertEqual(
                [m for m, _ in writes],
                ["lease.acquire", "segment.submit", "lease.pause", "lease.resume", "lease.release"],
            )
            self.assert_sent(client, run, segment)

    def test_pause_during_admission_continues_only_a_known_unsent_segment(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            _, _, params = self.prepare_input()
            exchange = client._exchange_frame
            pending, rejected = Event(), Event()
            attempts = []

            def pause_before_admission(key, outgoing, **options):
                if outgoing["method"] == "segment.submit":
                    attempts.append(outgoing["params"]["segmentId"])
                    if len(attempts) == 1:
                        # Model a signed submit reaching the Agent while it is
                        # expanding the sealed trajectory outside the lease lock.
                        guard = options["guarded_write"]
                        guard.before_write()
                        guard.submitted = True
                        pending.set()
                        self.assertTrue(rejected.wait(8))
                        error = DeskWeaveError(
                            "DESKTOP_BUSY",
                            "租约已暂停。",
                            retry="afterQuery",
                            details={"segmentAdmitted": False},
                        )
                        return {
                            "protocolVersion": "1.0",
                            "kind": "response",
                            "replyTo": key,
                            "ok": False,
                            "error": error.as_dict(),
                        }
                return exchange(key, outgoing, **options)

            with patch.object(client, "_exchange_frame", side_effect=pause_before_admission):
                run = self.success("run.start", params)["runId"]
                try:
                    self.assertTrue(pending.wait(8))
                    current = self.success("run.snapshot", {"runId": run})
                    self.success("run.pause", control(current))
                    paused = self._wait_for_state(run, "paused")
                finally:
                    rejected.set()
                end = time.monotonic() + 5
                while self.stored(attempts[0])["state"] != "not_sent":
                    self.assertLess(time.monotonic(), end)
                    time.sleep(0.01)
                self.assertEqual([m for m, _ in writes], ["lease.acquire", "lease.pause"])
                self.success("run.resume", control(paused))
                self._wait_for_state(run, "succeeded")
            self.assertEqual(attempts, [attempts[0]] * 2)
            self.assertEqual([m for m, _ in writes].count("segment.submit"), 1)
            self.assertEqual(self.stored(attempts[0])["state"], "sent")

    def test_insufficient_budget_fails_before_upload_or_input(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            _, _, params = self.prepare_input(limit=3)
            with patch.object(
                client, "upload_trajectory", wraps=client.upload_trajectory
            ) as upload:
                run = self.success("run.start", params)["runId"]
                self._wait_for_state(run, "failed")
                upload.assert_not_called()
            self.assertEqual(writes, [])

    def test_a_bound_window_without_asset_access_cannot_offer_or_plan_a_replay(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            limited = self.engine.open_session("limited", RIGHTS, local=True)
            _, _, params = self.prepare_input(picker=limited)
            self.editor = limited
            actions = self.success("system.capabilities", {})["actions"]
            self.assertIn("keyboard.text", actions)
            self.assertNotIn("input.trajectory", actions)
            result = self.request("run.prepare", params)
            self.assertEqual(result["error"]["code"], "ACCESS_DENIED")
            self.assertEqual(writes, [])

    def test_display_mapping_is_not_silently_applied_to_window_coordinates(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            _, _, params = self.prepare_input(
                mapping={
                    "mode": "displayLocal",
                    "displays": [{"sourceDisplayId": "a", "targetDisplayId": "b"}],
                }
            )
            reply = self.request("run.prepare", params)
            self.assertEqual(reply["error"]["code"], "METHOD_UNAVAILABLE")
            self.assertEqual(writes, [])


class MissingTrajectoryRunTests(EngineCase):
    def make_engine(self):
        from deskweave.engine.service import Engine

        return Engine(
            self.workspace,
            clock=lambda: self.now[0],
            monotonic=lambda: self.elapsed[0],
            threaded=False,
        )

    def tearDown(self):
        try:
            self.engine.close()
        finally:
            super().tearDown()

    def test_accepted_run_does_not_replace_missing_bound_trajectory(self):
        from tests.engine.test_run_text import SyntheticAgent

        runtime, monitor = self.engine.runs.runtime, self.engine.runs.emergency
        self.enterContext(patch.object(monitor, "_start"))
        agent = self.engine._desktop_agent = SyntheticAgent(self.engine, self.engine.clock)
        self.editor = self.engine.open_session("runner", RIGHTS | {"asset.read"}, local=True)
        target = self.success("target.select", {"selectionGrant": "synthetic-selection"})
        assets = Assets(self.workspace)
        old = assets.put(
            "line",
            "线条",
            "trajectory",
            io.BytesIO(dumps(test_assets.trajectory(1))),
        )
        definition = flow(
            "missing-stroke",
            [
                node("hold", "time.wait", {"durationMs": 0}, next="play"),
                node(
                    "play",
                    "input.trajectory",
                    {
                        "target": "editor",
                        "trajectory": "stroke",
                        "displayMapping": {"mode": "original"},
                    },
                ),
            ],
            targets={"editor": {"kind": "window", "required": True}},
            resources={"stroke": {"kind": "trajectory"}},
        )
        saved = self.success(
            "workflow.save",
            {
                "workflowId": definition["id"],
                "draftVersion": 1,
                "baseRevision": None,
                "definition": definition,
                "dependencies": {"stroke": test_assets.AssetsTests.binding(old)},
            },
        )
        params = {
            "workflowId": definition["id"],
            "revision": saved["revision"],
            "targets": {"editor": target["targetToken"]},
            "inputs": {},
            "detached": False,
        }
        upload = self.enterContext(patch.object(agent, "upload_trajectory"))
        submit = self.enterContext(patch.object(agent, "segment_submit"))
        accepted = self.success("run.start", params, request_id="read-missing-stroke")
        self.assertEqual((accepted["accepted"], accepted["state"]), (True, "queued"))
        run_id = accepted["runId"]
        monitor._poll()
        for _ in range(3):
            self.assertTrue(runtime.tick())
        active = self.success("run.snapshot", {"runId": run_id})
        self.assertEqual((active["state"], active["revision"]), ("running", saved["revision"]))
        page = self.success(
            "query.read",
            {"collectionId": active["framesQuery"]["collectionId"], "kind": "runFrames"},
        )
        self.assertEqual(len(page["items"]), 1)
        frame = page["items"][0]["value"]
        self.assertEqual((frame["nodeId"], frame["state"]), ("hold", "waiting"))

        new_bytes = dumps(test_assets.trajectory(9))
        newest = assets.put(
            "line",
            "线条",
            "trajectory",
            io.BytesIO(new_bytes),
            expected_version=old["assetVersion"],
        )
        old_object = assets.get(old["assetVersion"])["content_hash"]
        (self.directory / "objects/sha256" / old_object).unlink()
        _, available = assets.read_range(newest["assetVersion"], 0, len(new_bytes))
        self.assertEqual(available, new_bytes)
        original_read = Assets.read_window_trajectory
        with patch.object(
            Assets,
            "read_window_trajectory",
            autospec=True,
            side_effect=original_read,
        ) as read:
            runtime.pump()
            monitor._poll()
            monitor._poll()
            runtime.pump()
        read.assert_called_once()
        self.assertEqual(read.call_args.args[1]["assetVersion"], old["assetVersion"])
        final = self.success("run.snapshot", {"runId": run_id})
        self.assertEqual((final["revision"], final["state"]), (saved["revision"], "failed"))
        self.assertEqual(final["effectCount"], 0)
        state = runtime.read_state(run_id, access=self.engine.run_access(self.editor))
        self.assertEqual(state["error"]["code"], "STORAGE_CORRUPT")
        self.assertEqual(
            self.success("request.status", {"requestId": "read-missing-stroke"})["result"],
            accepted,
        )
        upload.assert_not_called()
        submit.assert_not_called()
