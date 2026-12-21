import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from deskweave.domain.execution_control import compute_segment_payload_hash
from deskweave.errors import DeskWeaveError
from deskweave.json import loads
from tests.engine import test_effect_agent as effects
from tests.engine import test_lease_control_agent as lease_control
from tests.engine import test_run_emergency_agent as emergency
from tests.engine.test_lease_control_agent import control
from tests.engine.test_run_text import RIGHTS, TEXT, launch, text_flow
from tests.engine.test_service import EngineCase
from tests.engine.test_settings import batch, change, reset
from tests.engine.test_text_actions import assert_closing_blocks_input, timed_text
from tests.engine.test_window_actions import drawing, point, window_run


@contextmanager
def transmitted_inputs(client):
    # A shorter deadline can reject a frame before its first byte. Count each
    # submitted frame, including a failed write after submission, without deduplication.
    send = client._channel.send
    writes = []

    def observe(request, **kwargs):
        method = request.get("method")
        track = method in {
            "lease.acquire",
            "lease.pause",
            "lease.resume",
            "lease.release",
            "segment.submit",
        }
        try:
            result = send(request, **kwargs)
        except BaseException:
            if track and getattr(kwargs.get("budget"), "submitted", False):
                writes.append((method, request["params"]))
            raise
        if track:
            writes.append((method, request["params"]))
        return result

    with patch.object(client._channel, "send", observe):
        yield writes


def held_steps():
    return [
        ("keyboard.down", {"key": "ShiftLeft"}),
        ("pointer.button", {"button": "left", "state": "down"}),
        ("pointer.delta", {"dx": 24, "dy": -32, "durationMs": 32}),
        ("pointer.scroll", {"dx": 0.5, "dy": -1.25}),
        ("pointer.button", {"button": "left", "state": "up"}),
        ("keyboard.up", {"key": "ShiftLeft"}),
    ]


def _held_input_timeout_note(row):
    def count(field):
        value = row.get(field)
        return value if type(value) is int and value >= 0 else "unobserved"

    frames = count("frame_count")
    intents = count("effect_count")
    cleanup = row.get("cleanup")
    if type(cleanup) is not str or cleanup not in ("notRequired", "pending", "succeeded", "failed"):
        cleanup = "unobserved"
    return (
        f"Held input committed summary: frame_count={frames}; "
        f"effect_intent_count={intents}; cleanup={cleanup}"
    )


class TextRunAgentTests(EngineCase):
    setUpClass = emergency.RunEmergencyAgentTests.setUpClass
    make_engine = emergency.RunEmergencyAgentTests.make_engine
    _desktop = emergency.RunEmergencyAgentTests._desktop
    _wait_for_state = emergency.RunEmergencyAgentTests._wait_for_state
    stored = effects.EffectAgentTests.stored
    assert_effects = effects.EffectAgentTests.assert_effects

    def setUp(self):
        super().setUp()
        self.editor = self.engine.open_session("runner", RIGHTS, local=True)

    def select(self, *, text=TEXT, interval=0):
        target = self.success("target.select", {"selectionGrant": "test-grant-win-a"})
        self.assertEqual(target["kind"], "window")
        value = text_flow(interval=interval)
        value["limits"]["inputEvents"] = max(1, len(text))
        return launch(value, self.save(value)["revision"], target["targetToken"], text)

    def assert_released(self, client, segment, reason):
        lease = client.lease_status(segment["leaseId"])
        self.assertEqual(lease["agentEpoch"], client.epoch)
        self.assertGreater(lease["generation"], segment["generation"])
        self.assertEqual(
            (lease["state"], lease["reason"], lease["cleanup"]),
            ("released", reason, "notRequired"),
        )
        self.assertIsNone(lease["pauseSnapshot"])

    def assert_sent(self, client, run, segment):
        key = segment["segmentId"]
        # A status query can recover a lost reply. Inspect the committed result first.
        row = self.stored(key)
        self.assertEqual(row["state"], "sent")
        self.assertEqual(row["attempt"], 1)
        self.assertIsNotNone(row["agent_receipt"])
        with self.workspace.transaction() as db:
            self.assertIsNone(
                db.execute("SELECT 1 FROM run_input_lease WHERE run_id=?", (run,)).fetchone()
            )
        receipt = loads(row["agent_receipt"])
        self.assertEqual(receipt["state"], "sent")
        self.assertEqual(receipt["agentEpoch"], client.epoch)
        self.assertEqual(receipt["cleanup"], "notRequired")
        self.assertEqual(client.segment_status(key, segment["payloadHash"]), receipt)
        self.assertEqual(row["run_id"], run)
        self.assertEqual(row["lease_id"], segment["leaseId"])
        self.assertEqual(row["payload_hash"], segment["payloadHash"])
        result = self.engine.runs.runtime.result(run, access=self.engine.run_access(self.editor))
        self.assertEqual(
            result["output"]["value"],
            {"receipt": {"segmentId": key, "state": "sent", "cleanup": "notRequired"}},
        )
        self.assert_effects(run, (key, "sent"))
        self.assert_released(client, segment, "finished")

    def test_prepare_then_start_evaluates_once_and_returns_a_sent_receipt(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            settings = self.engine.settings
            key = "runtime.interruptPolicy"
            settings.update(batch(settings.read("workspace"), change(key, "ignore")))
            params = self.select()
            plan = self.success("run.prepare", params)
            self.assertTrue(plan["valid"])
            self.assertEqual(plan["diagnosticCount"], 0)
            self.assertEqual(writes, [])
            settings.update(batch(settings.read("workspace"), reset(key)))
            self.assertEqual(settings.read("workspace")["values"][key], "pause")
            start = {**params, "planId": plan["planId"]}
            accepted = self.success("run.start", start, request_id="write")
            run = accepted["runId"]
            self._wait_for_state(run, "succeeded")
            self.assertEqual(self.success("run.start", start, request_id="write"), accepted)
            status = self.success("request.status", {"requestId": "write"})
            self.assertEqual(status["result"], accepted)
            self.assertEqual(
                [method for method, _ in writes],
                ["lease.acquire", "segment.submit", "lease.release"],
            )
            target = params["targets"]["editor"]
            acquire, segment, release = (item for _, item in writes)
            self.assertEqual(acquire["targets"], [target])
            self.assertEqual(acquire["runId"], run)
            self.assertEqual(acquire["interruptPolicy"], "ignore")
            self.assertEqual(segment["targetToken"], target)
            operation = segment["operation"]
            self.assertEqual(operation["action"], "keyboard.text")
            self.assertEqual(operation["params"], {"target": "main", "text": TEXT, "intervalMs": 0})
            self.assertEqual(operation["on"], {})
            self.assertNotIn("store", operation)
            self.assertEqual(
                segment["payloadHash"], compute_segment_payload_hash(target, operation)
            )
            self.assertEqual(release["leaseId"], segment["leaseId"])
            self.assert_sent(client, run, segment)

    def test_empty_text_still_returns_a_receipt(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            run = self.success("run.start", self.select(text=""))["runId"]
            self._wait_for_state(run, "succeeded")
            (segment,) = [params for method, params in writes if method == "segment.submit"]
            self.assertEqual(segment["operation"]["params"]["text"], "")
            self.assert_sent(client, run, segment)

    def test_delayed_lease_and_segment_are_rebuilt_before_their_first_write(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            exchange = client._exchange_frame
            attempts = {"lease.acquire": [], "segment.submit": []}

            def delay_first_write(key, request, **options):
                frames = attempts.get(request.get("method"))
                if frames is not None:
                    guard = options["guarded_write"]
                    frames.append((request["params"], guard))
                    if len(frames) == 1:
                        # Let the encoded deadline go stale before the native write.
                        check = guard.before_write

                        def delayed_check():
                            time.sleep(0.085)
                            check()

                        with patch.object(guard, "before_write", delayed_check):
                            return exchange(key, request, **options)
                return exchange(key, request, **options)

            with patch.object(client, "_exchange_frame", delay_first_write):
                run = self.success("run.start", self.select(text=""))["runId"]
                self._wait_for_state(run, "succeeded")
            for frames in attempts.values():
                self.assertGreaterEqual(len(frames), 2)
                _, first = frames[0]
                self.assertTrue(first.refused)
                self.assertFalse(first.submitted)
            self.assertEqual(
                [method for method, _ in writes],
                ["lease.acquire", "segment.submit", "lease.release"],
            )
            segment = writes[1][1]
            self.assertEqual(segment["operation"]["params"]["text"], "")
            for params, _ in attempts["segment.submit"]:
                self.assertEqual(params, segment)
            self.assert_sent(client, run, segment)

    def test_window_actions_share_one_signed_lease_and_persist_each_receipt(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            target = self.success("target.select", {"selectionGrant": "test-grant-win-a"})
            params = drawing(self, target["targetToken"])
            run = self.success("run.start", params)["runId"]
            self._wait_for_state(run, "succeeded")
            self.assertEqual(
                [method for method, _ in writes],
                ["lease.acquire", *(["segment.submit"] * 4), "lease.release"],
            )
            segments = [p for method, p in writes if method == "segment.submit"]
            self.assertEqual(
                [segment["operation"]["action"] for segment in segments],
                ["keyboard.chord", "pointer.move", "pointer.click", "pointer.drag"],
            )
            for segment in segments:
                self.assertEqual(segment["leaseId"], segments[0]["leaseId"])
                self.assertEqual(segment["targetToken"], target["targetToken"])
                key = segment["segmentId"]
                receipt = loads(self.stored(key)["agent_receipt"])
                self.assertEqual(client.segment_status(key, segment["payloadHash"]), receipt)
                self.assertEqual(receipt["state"], "sent")
            self.assert_effects(run, *((item["segmentId"], "sent") for item in segments))
            self.assert_released(client, segments[-1], "finished")

    def test_pause_between_clicks_restores_the_original_point_only_after_local_confirmation(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            target = self.success("target.select", {"selectionGrant": "test-grant-win-a"})
            click = {
                "position": point(120, 75),
                "button": "left",
                "clicks": 2,
                "pressDurationMs": 0,
                "intervalMs": 2000,
            }
            params = window_run(self, target["targetToken"], [("pointer.click", click)], budget=5)
            current, segment, _ = self.active(client, writes, params=params)
            run = current["runId"]
            self.success("run.pause", control(current))
            paused = self._wait_for_state(run, "paused")
            self.assertEqual(paused["resume"]["availability"], "needsLocalConfirmation")
            checkpoint = client.lease_status(segment["leaseId"])["pauseSnapshot"]
            self.assertEqual(checkpoint["heldInputs"], [])
            self.assertEqual(checkpoint["inputTargetToken"], target["targetToken"])
            cursor = checkpoint["cursor"]
            self.assertEqual(cursor["segmentId"], segment["segmentId"])
            self.assertEqual((cursor["nextEventIndex"], cursor["eventCount"]), (3, 5))
            self.controller = self.engine.open_session("controller", {"run.control"})
            plan, confirmed = lease_control.LeaseControlAgentTests.confirm(self, paused, checkpoint)
            self.assertEqual(plan["pointerToRestore"], {"x": 120, "y": 75})
            self.success("run.resume", confirmed)
            self._wait_for_state(run, "succeeded")
            self.assertEqual(
                [method for method, _ in writes],
                ["lease.acquire", "segment.submit", "lease.pause", "lease.resume", "lease.release"],
            )
            self.assert_sent(client, run, segment)

    def test_held_inputs_span_relative_motion_and_scroll_on_one_lease(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            target = self.success("target.select", {"selectionGrant": "test-grant-win-a"})
            steps = held_steps()
            # Five movement events for 40 pixels, four presses/releases and one scroll.
            params = window_run(self, target["targetToken"], steps, budget=10)
            run = self.success("run.start", params)["runId"]
            self._wait_for_state(run, "succeeded", timeout_note=_held_input_timeout_note)
            self.assertEqual(
                [method for method, _ in writes],
                ["lease.acquire", *(["segment.submit"] * len(steps)), "lease.release"],
            )
            segments = [p for method, p in writes if method == "segment.submit"]
            for segment, (action, values) in zip(segments, steps, strict=True):
                self.assertEqual(segment["leaseId"], segments[0]["leaseId"])
                self.assertEqual(segment["targetToken"], target["targetToken"])
                self.assertEqual(segment["operation"]["action"], action)
                self.assertEqual(segment["operation"]["params"], {"target": "main", **values})
            self.assert_effects(run, *((item["segmentId"], "sent") for item in segments))
            self.assert_released(client, segments[-1], "finished")

    def test_pause_between_nodes_restores_held_inputs_then_stop_releases_them(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            target = self.success("target.select", {"selectionGrant": "test-grant-win-a"})
            steps = held_steps()
            steps.insert(4, ("time.wait", {"durationMs": 60000}))
            params = window_run(self, target["targetToken"], steps, budget=10)
            run = self.success("run.start", params)["runId"]
            # Wait for the committed scroll receipt, before either release node.
            end = time.monotonic() + 8
            while time.monotonic() < end:
                segments = [p for method, p in tuple(writes) if method == "segment.submit"]
                if (
                    len(segments) == 4
                    and segments[-1]["operation"]["action"] == "pointer.scroll"
                    and self.stored(segments[-1]["segmentId"])["state"] == "sent"
                ):
                    break
                time.sleep(0.02)
            else:
                self.fail("No completed scroll while holding the key and button")
            lease = {**client.lease_status(segments[0]["leaseId"]), "runId": run}
            held = [{"kind": "button", "button": "left"}, {"kind": "key", "key": "ShiftLeft"}]
            paused, checkpoint = lease_control.LeaseControlAgentTests.pause(
                self, client, lease, held
            )
            self.assertEqual(checkpoint["inputTargetToken"], target["targetToken"])
            self.assertIsNone(checkpoint["cursor"])
            self.assertEqual(checkpoint["pointer"], {"x": 24, "y": -32})
            self.controller = self.engine.open_session("controller", {"run.control"})
            # Match the synthetic Agent's stationary lease clock during local review.
            # The signed transport and its request deadlines still use real time.
            plans = self.engine.runs.control.plans
            wall, mono = plans.clock(), time.monotonic()
            clock = SimpleNamespace(monotonic=lambda: mono)
            with (
                patch("deskweave.engine.lease_control.time", clock),
                patch("deskweave.engine.run_resume.time", clock),
                patch.object(plans, "clock", lambda: wall),
            ):
                plan, confirmed = lease_control.LeaseControlAgentTests.confirm(
                    self, paused, checkpoint
                )
                self.assertEqual(plan["pointerToRestore"], checkpoint["pointer"])
                resumed = self.success("run.resume", confirmed)
                lease_control.LeaseControlAgentTests.stop(self, client, lease, resumed, "succeeded")
            self.assertEqual(
                [method for method, _ in writes],
                [
                    "lease.acquire",
                    *(["segment.submit"] * 4),
                    "lease.pause",
                    "lease.resume",
                    "lease.release",
                ],
            )

    def active(self, client, writes, text=TEXT, *, params=None):
        if params is None:
            params = self.select(text=text, interval=1000)
        accepted = self.success("run.start", params, request_id="write")
        run = accepted["runId"]
        end = time.monotonic() + 8
        while time.monotonic() < end:
            for method, segment in tuple(writes):
                if method != "segment.submit":
                    continue
                try:
                    status = client.segment_status(segment["segmentId"], segment["payloadHash"])
                except DeskWeaveError as error:
                    # A status query can arrive before the Agent admits the segment.
                    if error.code not in {"INVALID_ARGUMENT", "EFFECT_UNCERTAIN"}:
                        raise
                else:
                    if status["state"] == "running":
                        return self.success("run.snapshot", {"runId": run}), segment, params
            time.sleep(0.01)
        self.fail("No running window input segment")

    def test_pause_resume_keeps_the_same_segment_and_unicode_cursor(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            current, segment, _ = self.active(client, writes, TEXT)
            run = current["runId"]
            self.success("run.pause", control(current))
            paused = self._wait_for_state(run, "paused")
            self.assertEqual(paused["resume"]["availability"], "ready")
            lease = client.lease_status(segment["leaseId"])
            cursor = lease["pauseSnapshot"]["cursor"]
            self.assertEqual(cursor["segmentId"], segment["segmentId"])
            self.assertEqual(cursor["payloadHash"], segment["payloadHash"])
            self.assertEqual(cursor["eventCount"], 4)
            self.assertLess(cursor["nextEventIndex"], cursor["eventCount"])
            self.success("run.resume", control(paused))
            self._wait_for_state(run, "succeeded")
            self.assertEqual(
                [method for method, _ in writes],
                ["lease.acquire", "segment.submit", "lease.pause", "lease.resume", "lease.release"],
            )
            self.assert_sent(client, run, segment)

    def test_partial_text_stops_at_the_child_deadline_and_requires_takeover(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            token = self.success("target.select", {"selectionGrant": "test-grant-win-a"})[
                "targetToken"
            ]
            text = TEXT * 2
            params = timed_text(self, token, duration=3500, text=text)
            prepared = self.success("run.prepare", params)
            self.assertTrue(prepared["valid"])
            current, segment, _ = self.active(client, writes, text, params=params)
            run = current["runId"]
            self.success("run.pause", control(current))
            paused = self._wait_for_state(run, "paused")
            cursor = client.lease_status(segment["leaseId"])["pauseSnapshot"]["cursor"]
            self.assertEqual(cursor["segmentId"], segment["segmentId"])
            self.assertLess(cursor["nextEventIndex"], len(text))
            runtime = self.engine.runs.runtime
            active = runtime._active[run]
            child = next(f for f in active.frames.values() if f.parent == active.root)
            remaining_ms = (child.deadline - active.active(runtime.clock())) * 1000
            exchange = client._exchange_frame
            deadlines = []

            def capture(key, request, **options):
                if request["method"] == "lease.resume":
                    deadlines.append(request["deadlineMs"])
                return exchange(key, request, **options)

            with patch.object(client, "_exchange_frame", capture):
                reply = self.request("run.resume", control(paused))
            self.assertFalse(reply["ok"])
            self.assertEqual(len(deadlines), 1)
            self.assertLessEqual(deadlines[0], remaining_ms + 1)
            self._wait_for_state(run, "stopping")
            end = time.monotonic() + 5
            while (lease := client.lease_status(segment["leaseId"]))["state"] in {
                "active",
                "pausing",
                "paused",
            }:
                self.assertLess(time.monotonic(), end, lease["state"])
                time.sleep(0.02)
            self.assertEqual((lease["state"], lease["reason"]), ("uncertain", "EFFECT_UNCERTAIN"))
            status = client.segment_status(segment["segmentId"], segment["payloadHash"])
            self.assertEqual(status["state"], "uncertain")
            self.assert_effects(run, (segment["segmentId"], "uncertain"))
            version = assert_closing_blocks_input(self, run, params, prepared)
            self.assertGreater(version, paused["controlVersion"])

            # The synthetic desktop cannot attest that all controls are clear.
            generation = client.call("emergency.stop", {})["generation"]
            locked = client.emergency_status()
            self.assertEqual(locked["state"], "locked")
            self.assertTrue(locked["requiresManualTakeover"])
            locked_lease = client.lease_status(segment["leaseId"])
            self.assertEqual(locked_lease["state"], "uncertain")
            purpose = "emergency.takeover.complete"
            origin = {"window_id": "synthetic-local-window", "client_id": self.editor.client_id}
            grant = client.register_emergency_confirmation(purpose, generation, **origin)
            with self.assertRaises(DeskWeaveError) as denied:
                client.redeem_emergency_confirmation(purpose, generation, grant, **origin)
            self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
            self.assertEqual(client.emergency_status(), locked)
            self.assertEqual(client.lease_status(segment["leaseId"]), locked_lease)
            self.assertEqual(
                client.segment_status(segment["segmentId"], segment["payloadHash"]), status
            )
            pending = self.success("run.snapshot", {"runId": run})
            self.assertEqual((pending["state"], pending["cleanup"]), ("stopping", "pending"))
            self.assertEqual(pending["controlVersion"], version)
            self.assert_effects(run, (segment["segmentId"], "uncertain"))
            self.assertEqual(
                [m for m, _ in writes],
                ["lease.acquire", "segment.submit", "lease.pause", "lease.resume"],
            )

    def test_stop_during_text_cancels_and_leaves_the_partial_effect_uncertain(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            current, segment, _ = self.active(client, writes, TEXT * 3)
            self.success("run.stop", control(current))
            self._wait_for_state(current["runId"], "cancelled")
            self.assert_effects(current["runId"], (segment["segmentId"], "uncertain"))
            self.assert_released(client, segment, "cancelled")
            self.assertEqual([p for method, p in writes if method == "segment.submit"], [segment])

    def test_emergency_from_a_second_workspace_interrupts_text_on_the_original_lease(self):
        with self._desktop() as (client, other), transmitted_inputs(client) as writes:
            current, segment, _ = self.active(client, writes, TEXT * 3)
            other.call("emergency.stop", {})
            self._wait_for_state(current["runId"], "cancelled")
            self.assert_effects(current["runId"], (segment["segmentId"], "uncertain"))
            self.assert_released(client, segment, "EMERGENCY_LOCKED")
            self.assertEqual([p for method, p in writes if method == "segment.submit"], [segment])

    def test_disconnect_mid_text_keeps_the_original_receipt_and_never_replays_input(self):
        with self._desktop() as (client, _), transmitted_inputs(client) as writes:
            current, segment, params = self.active(client, writes, TEXT * 3)
            run = current["runId"]
            client.close()
            self._wait_for_state(run, "interrupted")
            self.assert_effects(run, (segment["segmentId"], "uncertain"))
            fresh = self.engine.start_desktop_agent(
                client.local, client.installation, client.authority, idle_grace=0.1
            )
            self.assertEqual(fresh.epoch, client.epoch)
            self.assertNotEqual(fresh.session, client.session)
            with transmitted_inputs(fresh) as new_writes:
                self.assert_released(fresh, segment, "SESSION_CLOSED")
                state = fresh.segment_status(segment["segmentId"], segment["payloadHash"])
                self.assertEqual(state["state"], "uncertain")
                response = self.success("request.status", {"requestId": "write"})
                self.assertEqual(response["result"]["runId"], run)
                replay = self.success("run.start", params, request_id="write")
                self.assertEqual(replay, response["result"])
                new = self.request("run.start", params, request_id="second")
                self.assertFalse(new["ok"], new)
                self.assertEqual(new["error"]["code"], "TARGET_LOST")
                self.assertNotIn(
                    "keyboard.text", self.success("system.capabilities", {})["actions"]
                )
                self.assert_effects(run, (segment["segmentId"], "uncertain"))
                self.assertEqual(new_writes, [])
            self.assertEqual([p for method, p in writes if method == "segment.submit"], [segment])
