"""A manually driven scheduler and the production Agent transport admission path."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deskweave.adapters import execution
from deskweave.adapters.workspace import Workspace
from deskweave.engine.lease_control import LeaseChange, LeaseControl
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_FRAME, loads
from deskweave.transport.native import NativeChannel
from deskweave.transport.native._common import GuardedFrameWrite
from tests.engine import test_runtime as runtime
from tests.engine.test_run_emergency_monitor import ARMED, LOCKED, RELEASED, _Agent, pause_status
from tests.engine.test_run_text import TEXT, launch, text_flow
from tests.engine.test_runs import definition
from tests.engine.test_runtime import flow, node, path
from tests.engine.test_service import EngineCase


def timed_text(case, token, mode="wait", duration=1750, text=TEXT):
    child = text_flow("nested", interval=1000)
    child["limits"]["activeMs"] = duration if mode == "wait" else 50000
    params = {"workflow": "child", "inputs": {"message": text}}
    if mode == "loop":
        params.update(mode="until", condition=True, maxIterations=1, timeoutMs=duration)
        nodes = [node("loop", "flow.loop", params)]
    elif mode in {"join", "delayed"}:
        params.update(mode="start")
        call = node("call", "flow.call", params, next="delay" if mode == "delayed" else "join")
        call["store"] = "handle"
        nodes = [
            call,
            node("join", "flow.join", {"handle": path("vars", "handle"), "timeoutMs": duration}),
        ]
        if mode == "delayed":
            nodes.insert(1, node("delay", "time.wait", {"durationMs": 100}, next="join"))
    else:
        nodes = [node("call", "flow.call", {**params, "mode": "wait"})]
    parent = flow(
        "parent",
        nodes,
        resources={"child": {"kind": "workflow"}},
        targets=child["targets"],
    )
    parent["limits"]["activeMs"] = 60000
    dependency = {
        "kind": "workflow",
        "workflowId": child["id"],
        "revision": case.save(child)["revision"],
    }
    revision = runtime.RuntimeTests.save_flow(case, parent, {"child": dependency})
    return {**launch(parent, revision, token), "inputs": {}}


def assert_closing_blocks_input(case, run, params, prepared):
    before = case.success("run.snapshot", {"runId": run})
    case.assertEqual((before["state"], before["cleanup"]), ("stopping", "pending"))
    replay = case.success("run.start", params, request_id="write")
    case.assertEqual(replay["runId"], run)
    for method, arguments in (
        ("run.prepare", params),
        ("run.start", params),
        ("run.start", {**params, "planId": prepared["planId"]}),
    ):
        response = case.request(method, arguments)
        case.assertEqual(response["error"]["code"], "EFFECT_UNCERTAIN")
    after = case.success("run.snapshot", {"runId": run})
    case.assertEqual(after["controlVersion"], before["controlVersion"])
    with case.workspace.transaction() as db:
        counts = db.execute(
            "SELECT (SELECT count(*) FROM run), (SELECT count(*) FROM effect_intent), "
            "(SELECT count(*) FROM run_input_lease)"
        ).fetchone()
        case.assertEqual(tuple(counts), (1, 1, 1))
    return before["controlVersion"]


class TextActionTests(EngineCase):
    def make_engine(self):
        return Engine(
            self.workspace,
            clock=lambda: self.now[0],
            monotonic=lambda: self.elapsed[0],
            threaded=False,
        )

    def setUp(self):
        super().setUp()
        self.runtime = self.engine.runs.runtime
        self.monitor = self.engine.runs.emergency
        self.enterContext(patch.object(self.monitor, "_start"))
        self.agent = self.engine._desktop_agent = _Agent(self.monitor)
        self.agent.workspace_id = self.workspace.id
        self.agent.close = Mock()
        self.original = self.agent._exchange_frame
        self.agent._exchange_frame = self.exchange
        self.editor = self.engine.open_session(
            "operator",
            {
                "run.control",
                "workflow.read",
                "workflow.write",
                "run.read",
                "run.execute",
                "desktop.input",
            },
            local=True,
        )
        self.deadlines = {}
        self.writes = []
        self.attempts = []
        self.submit_state = "sent"
        self.status = Mock(return_value="sent")
        self.on_enter = None
        self.selection = {"selectionGrant": "synthetic-native-picker-grant"}
        self.token = self.success("target.select", self.selection, request_id="choose")[
            "targetToken"
        ]

    def tearDown(self):
        try:
            self.engine.close()
        finally:
            super().tearDown()

    def exchange(self, key, outgoing, **options):
        method = outgoing["method"]
        self.deadlines[method] = outgoing["deadlineMs"]
        if method == "target.bind":
            result = {
                "targetToken": "synthetic-window",
                "displayName": "合成窗口",
                "kind": "window",
                "expiresAt": datetime.fromtimestamp(self.now[0] + 60, UTC).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            }
        elif method == "segment.submit":
            args = outgoing["params"]
            self.attempts.append(args["segmentId"])
            if self.on_enter:
                self.on_enter(args)
            guarded = options["guarded_write"]
            guarded.before_write()
            guarded.submitted = True
            self.writes.append(args["segmentId"])
            result = {
                "segmentId": args["segmentId"],
                "state": self.submit_state,
                "cleanup": "notRequired",
                "agentEpoch": self.agent.epoch,
            }
        elif method == "segment.status":
            params = outgoing["params"]
            result = {
                "segmentId": params["segmentId"],
                "state": self.status(params),
                "cleanup": "notRequired",
                "agentEpoch": self.agent.epoch,
            }
        else:
            return self.original(key, outgoing, **options)
        return {
            "protocolVersion": "1.0",
            "kind": "response",
            "replyTo": key,
            "ok": True,
            "result": result,
        }

    def start(self, *, handle_error=False):
        value = definition()
        value["targets"] = {"editor": {"kind": "window", "required": True}}
        value["entry"] = "message"
        value["limits"]["inputEvents"] = 2
        value["nodes"].insert(
            0,
            {
                "id": "message",
                "title": "合成输入",
                "action": "keyboard.text",
                "params": {"target": "editor", "text": "织🚀", "intervalMs": 0},
                "on": {"next": "done"},
            },
        )
        if handle_error:
            value["nodes"][0]["on"]["error"] = "done"
        self.arguments = {
            "workflowId": value["id"],
            "revision": self.save(value)["revision"],
            "inputs": {},
            "targets": {"editor": self.token},
            "detached": False,
        }
        self.admission = self.success("run.start", self.arguments, request_id="send")
        self.run = self.admission["runId"]
        self.monitor._poll()
        self.assertTrue(self.runtime.tick())  # Attach.
        self.assertTrue(self.runtime.tick())  # Start.
        self.assertEqual(self.state(), "running")

    def state(self):
        return self.engine.runs.lifecycle.read(self.run)["state"]

    def finish(self, expected="succeeded"):
        self.runtime.pump()
        self.agent.lease_status.return_value = {
            **RELEASED,
            "reason": "finished",
            "cleanup": "notRequired",
        }
        self.monitor._poll()
        self.runtime.pump()
        self.assertEqual(self.state(), expected)

    def fail_once(self, state):
        original = execution.record_frame

        def fail(*args):
            original(*args)
            if args[4] == state:
                raise sqlite3.OperationalError("synthetic frame rollback")

        return patch.object(execution, "record_frame", fail)

    def test_dead_agent_cannot_supply_a_live_selection_receipt(self):
        self.agent.running = False
        for method, args in (
            ("request.status", {"requestId": "choose"}),
            ("target.select", self.selection),
        ):
            result = self.request(method, args, request_id="choose")
            self.assertEqual(result["error"]["code"], "TARGET_LOST")

    def test_selection_cannot_move_to_a_different_agent_while_awaiting_exchange(self):
        fresh = _Agent(self.monitor)
        fresh.workspace_id = self.workspace.id
        fresh.epoch = "new"
        fresh.session = "fresh"
        fresh.close = Mock()
        exchange = self.engine.targets.exchange

        def switch(*args):
            self.engine._desktop_agent = fresh
            return exchange(*args)

        with (
            patch.object(self.engine.targets, "exchange", switch),
            patch.object(fresh, "target_bind") as bind,
        ):
            result = self.request("target.select", {"selectionGrant": "other-grant"})
        self.assertEqual(result["error"]["code"], "SESSION_UNAVAILABLE")
        bind.assert_not_called()

    def test_selection_replay_checks_request_and_original_local_authorization(self):
        with patch.object(self.agent, "target_bind") as bind:
            result = self.success("target.select", self.selection, request_id="choose")
            self.assertEqual(result["targetToken"], self.token)
            status = self.success("request.status", {"requestId": "choose"})
            self.assertEqual((status["state"], status["result"]), ("finished", result))
            changed = self.request(
                "target.select", {"selectionGrant": "other"}, request_id="choose"
            )
            self.assertEqual(changed["error"]["code"], "REQUEST_CONFLICT")
            for options in ({"local": False}, {"local": True, "authorization_version": 2}):
                other = self.engine.open_session("operator", set(), **options)
                denied = self.request("request.status", {"requestId": "choose"}, session=other)
                self.assertEqual(denied["error"]["code"], "ACCESS_DENIED")
            self.now[0] += 61
            expired = self.request("target.select", self.selection, request_id="choose")
            self.assertEqual(expired["error"]["code"], "TARGET_LOST")
            bind.assert_not_called()

    def test_concurrent_selection_does_not_redeem_the_same_grant_twice(self):
        entered, released = threading.Event(), threading.Event()

        def denied(*_args, **_kwargs):
            entered.set()
            self.assertTrue(released.wait(6))
            raise DeskWeaveError("RESOURCE_DENIED", "synthetic-picker-diagnostic")

        def send():
            return self.request(
                "target.select", {"selectionGrant": "rejected-picker"}, request_id="other"
            )

        with (
            patch.object(self.agent, "target_bind", side_effect=denied) as bind,
            ThreadPoolExecutor(1) as pool,
        ):
            first = pool.submit(send)
            try:
                self.assertTrue(entered.wait(4))
                self.assertEqual(send()["error"]["code"], "EFFECT_UNCERTAIN")
                status = self.success("request.status", {"requestId": "other"})
                self.assertEqual((status["state"], status["result"]), ("uncertain", None))
            finally:
                released.set()
            for reply in (first.result(timeout=4), send()):
                self.assertEqual(reply["error"]["code"], "RESOURCE_DENIED")
                self.assertNotIn("synthetic-picker-diagnostic", str(reply))
            bind.assert_called_once()

    def test_restart_recovers_the_admission_without_persisting_selection_capabilities(self):
        self.start()
        self.finish()
        session = self.editor
        self.engine.close()
        for item in self.directory.rglob("*"):
            if item.is_file():
                raw = item.read_bytes()
                for private in (self.token, self.selection["selectionGrant"], session.id):
                    self.assertFalse(private.encode() in raw, item.name)
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.editor = self.engine.open_session("operator", session.permissions, local=True)
        self.assertEqual(
            self.success("run.start", self.arguments, request_id="send"), self.admission
        )
        status = self.success("request.status", {"requestId": "send"})
        self.assertEqual(status["result"], self.admission)
        stale = self.request("target.select", self.selection, request_id="choose")
        self.assertEqual(stale["error"]["code"], "TARGET_LOST")
        new = self.request("run.start", self.arguments, request_id="different")
        self.assertEqual(new["error"]["code"], "RESOURCE_DENIED")
        self.assertEqual(self.engine.runs.runtime.pump(), 0)
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM run").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM effect_intent").fetchone()[0], 1)

    def test_wait_commit_failure_prevents_admission_and_preserves_event_budget(self):
        self.start()
        with (
            self.fail_once("waiting"),
            self.assertRaisesRegex(sqlite3.OperationalError, "rollback"),
        ):
            self.runtime.tick()
        self.agent.acquire.assert_not_called()
        self.assertEqual(
            self.runtime._active[self.run].frames[self.runtime._active[self.run].root].input_events,
            0,
        )
        self.assertFalse(self.attempts)
        self.finish()
        self.assertEqual(len(self.writes), 1)

    def test_settled_frame_retries_only_the_database_change(self):
        self.start()
        self.assertTrue(self.runtime.tick())  # Persist waiting state.
        self.assertTrue(self.runtime.tick())  # Perform the input outside the lock.
        self.assertEqual(len(self.writes), 1)
        with self.fail_once("ready"), self.assertRaisesRegex(sqlite3.OperationalError, "rollback"):
            self.runtime.tick()
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT state FROM effect_intent").fetchone()[0], "sent")
        self.finish()
        self.assertEqual(self.attempts, self.writes)
        self.assertEqual(len(self.writes), 1)

    def test_waiting_frame_and_effect_visible_from_another_thread_before_send(self):
        self.start()

        def observe():
            with self.runtime.effect_update(), self.workspace.transaction() as db:
                return tuple(
                    db.execute(
                        "SELECT f.state,e.state FROM frame f "
                        "JOIN effect_intent e ON e.run_id=f.run_id WHERE f.run_id=?",
                        (self.run,),
                    ).fetchone()
                )

        checked = []
        with ThreadPoolExecutor(max_workers=1) as pool:
            self.on_enter = lambda _: checked.append(pool.submit(observe).result(timeout=4))
            self.finish()
        self.assertEqual(checked, [("waiting", "in_flight")])
        self.assertEqual(len(self.writes), 1)

    def test_only_the_text_applicant_can_claim_its_lease_request(self):
        self.start()
        original = self.agent.lease_acquire
        outcomes = []

        def claim(*args, **kwargs):
            future = other.submit(original, *args, **kwargs)
            outcomes.append(future.exception(timeout=5))
            return original(*args, **kwargs)

        with (
            ThreadPoolExecutor(max_workers=1) as other,
            patch.object(self.agent, "lease_acquire", claim),
        ):
            self.finish()
        self.assertEqual(len(outcomes), 1)
        self.assertIsInstance(outcomes[0], DeskWeaveError)
        self.assertEqual(outcomes[0].code, "RESOURCE_DENIED")
        self.agent.acquire.assert_called_once()
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.monitor._text_requests, {})

    def test_original_window_bounds_lease_wait_and_first_text_submission(self):
        self.now[0] += 50
        self.elapsed[0] = 54.75
        self.start()
        self.finish()
        self.assertEqual(len(self.writes), 1)
        self.agent.acquire.assert_called_once()
        self.assertGreater(self.agent.acquire.call_args.args[0]["waitMs"], 0)
        self.assertLessEqual(self.agent.acquire.call_args.args[0]["waitMs"], 3250)
        self.assertLessEqual(self.deadlines["lease.acquire"], 5250)
        self.assertLessEqual(self.deadlines["segment.submit"], 5250)

    def test_short_window_bounds_nested_frame_and_does_not_extend_the_agent_grant(self):
        self.now[0] += 55
        self.elapsed[0] = 59.5
        self.start_child("loop", state="sent")
        self.finish()
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.agent.acquire.call_args.args[0]["waitMs"], 0)
        self.assertLessEqual(self.deadlines["lease.acquire"], 500)
        self.assertLessEqual(self.deadlines["segment.submit"], 500)

    def use_synthetic_transport_clock(self):
        # The transport budget and the Engine's target deadline must advance
        # together when these tests inject a delay.
        initial, origin = self.elapsed[0], monotonic()
        clock = SimpleNamespace(monotonic=lambda: origin + (self.elapsed[0] - initial))
        for module in ("transport.native._common", "process.control"):
            self.enterContext(patch(f"deskweave.{module}.time", clock))

    def delay_encoded_window_request(self, method, *, before_encode=False, reply_results=None):
        encoded, written = [], []
        if method != "lease.resume":
            self.now[0] += 55
            self.elapsed[0] = 59.5

        def write(frame, guard):
            self.assertIsInstance(guard, GuardedFrameWrite)
            self.assertEqual(int.from_bytes(frame[:4], "little"), len(frame) - 4)
            request = loads(frame[4:])
            self.assertEqual(request["method"], method)
            if not encoded and not before_encode:
                # Both clocks advance after serialization, before the first byte.
                self.now[0] += 0.2
                self.elapsed[0] += 0.2
            encoded.append((request["params"].get("segmentId"), request["deadlineMs"]))
            guard.before_write()
            guard.submitted = True
            written.append(encoded[-1])
            return len(frame)

        channel = Mock(_write_lock=threading.Lock(), max_frame_bytes=MAX_FRAME)
        channel._raw.write.side_effect = write

        def intercept(key, request, **options):
            if request["method"] == method:
                guard = options["guarded_write"]
                if before_encode and not encoded:
                    self.assertGreater(request["deadlineMs"], 300)
                    # Advance the transport and both target clocks during
                    # the installation check, before JSON serialization.
                    sample = [monotonic()]
                    clock = SimpleNamespace(monotonic=lambda: sample[0])

                    def verify(checkpoint):
                        sample[0] += 0.2
                        self.now[0] += 0.2
                        self.elapsed[0] += 0.2
                        checkpoint()

                    channel.check.side_effect = verify
                    with (
                        patch("deskweave.transport.native._common.time", clock),
                        patch("deskweave.process.control.time", clock),
                    ):
                        NativeChannel.send(channel, request, budget=guard)
                else:
                    channel.check.side_effect = lambda checkpoint: checkpoint()
                    NativeChannel.send(channel, request, budget=guard)
            reply = self.exchange(key, request, **options)
            if reply_results is not None and request["method"] == method:
                reply_results.append(reply.get("ok") is True)
            return reply

        self.agent._exchange_frame = intercept
        return encoded, written

    def test_lease_deadline_refreshes_after_channel_check_before_encoding(self):
        encoded, written = self.delay_encoded_window_request("lease.acquire", before_encode=True)
        self.start_child("join", state="sent")
        self.finish()
        self.assertEqual(len(written), 1)
        self.assertEqual(encoded, written)
        self.assertLessEqual(written[0][1], 300)
        self.agent.acquire.assert_called_once()
        self.assertEqual(len(self.writes), 1)

    def test_encoded_lease_acquire_cannot_outlive_the_remaining_window(self):
        encoded, written = self.delay_encoded_window_request("lease.acquire")
        self.start_child("wait", state="sent")
        self.assertEqual(len(encoded), 1)
        self.assertGreater(encoded[0][1], 300)
        self.assertEqual(written, [])
        self.agent.acquire.assert_not_called()
        self.assertEqual(self.attempts, [])
        self.finish("failed")

    def test_unsent_lease_keeps_only_the_remaining_wait_budget(self):
        lease_replies = []
        encoded, written = self.delay_encoded_window_request(
            "lease.acquire", reply_results=lease_replies
        )
        self.elapsed[0] = 56
        self.use_synthetic_transport_clock()
        self.start()
        try:
            self.finish()
        except AssertionError as failure:
            try:
                error = self.runtime.store.snapshot(self.run)["error"]
                code = (error or {}).get("code")
            except Exception:
                code = "unavailable"
            failure.add_note(
                f"run error code={code}; lease.acquire replies ok={lease_replies}; "
                f"encoded={len(encoded)} deadlineMs={[ms for _, ms in encoded]}; "
                f"written={len(written)} deadlineMs={[ms for _, ms in written]}; "
                f"segment.submit attempts={len(self.attempts)} writes={len(self.writes)} "
                f"deadlineMs={self.deadlines.get('segment.submit')}"
            )
            raise
        self.assertEqual(len(encoded), 2)
        self.assertGreater(encoded[0][1], 3800)
        self.assertEqual(written, [encoded[1]])
        self.assertLessEqual(written[0][1], 3800)
        self.agent.acquire.assert_called_once()
        wait = self.agent.acquire.call_args.args[0]["waitMs"]
        self.assertGreater(wait, 0)
        self.assertLessEqual(wait, 1800)
        self.assertEqual(len(self.writes), 1)

    def test_spent_lease_wait_does_not_turn_into_an_immediate_acquisition(self):
        encoded, written = self.delay_encoded_window_request("lease.acquire")
        self.elapsed[0] = 57.9
        self.use_synthetic_transport_clock()
        self.start()
        self.finish("failed")
        self.assertEqual(len(encoded), 1)
        self.assertGreater(encoded[0][1], 2000)
        self.assertEqual(written, [])
        self.agent.acquire.assert_not_called()
        self.assertEqual(self.attempts, [])

    def test_encoded_segment_is_rebuilt_only_after_a_not_sent_receipt(self):
        encoded, written = self.delay_encoded_window_request("segment.submit")
        store = self.runtime.effect_store
        lookup = store.lookup
        confirmed = set()

        def observe(segment, budget):
            effect = lookup(segment, budget)
            if effect is not None and effect.state == "not_sent":
                confirmed.add((segment, len(encoded)))
            return effect

        with patch.object(store, "lookup", observe):
            self.start_child("loop", state="sent")
            self.finish()
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(len(written), 1)
        self.assertLessEqual(written[0][1], 300)
        self.assertGreater(encoded[0][1], 300)
        self.assertEqual(confirmed, {(self.writes[0], 1)})
        self.assertEqual([segment for segment, _ in encoded], self.writes * 2)
        self.assertEqual(written, [encoded[1]])
        self.agent.acquire.assert_called_once()

    def test_encoded_confirmed_resume_cannot_outlive_the_remaining_window(self):
        params = self.window_near_expiry("join")
        plan = self.prepare_window(params)
        grant = self.engine.confirm_run_resume(self.editor, plan, lambda _: True)
        segment = self.writes[0]
        original = self.runtime.effect_store.lookup(segment, None)
        encoded, written = self.delay_encoded_window_request("lease.resume")
        result = self.resume_window(params, plan, grant)
        self.assertEqual(len(encoded), 1)
        self.assertGreater(encoded[0][1], 300)
        self.assertEqual(written, [])
        self.agent.resume.assert_not_called()
        self.assertIsInstance(result.exception(timeout=2), DeskWeaveError)
        self.assertEqual(self.writes, [segment])
        self.assertEqual(self.runtime.effect_store.lookup(segment, None), original)
        self.assertEqual(self.state(), "paused")

    def test_normal_clock_quantization_neither_rejects_nor_reencodes_text(self):
        self.now[0] += 55
        self.elapsed[0] = 55
        self.start()
        frames = []

        def next_tick(key, request, **options):
            if request["method"] in {"lease.acquire", "segment.submit"}:
                # A wall tick can be visible just before the monotonic tick.
                self.now[0] += 0.015625
                frames.append((request["method"], request["deadlineMs"]))
            return self.exchange(key, request, **options)

        self.agent._exchange_frame = next_tick
        with patch("deskweave.engine.run_text._WINDOW_TICK", 0.015625):
            self.finish()
        self.assertEqual([method for method, _ in frames], ["lease.acquire", "segment.submit"])
        self.assertLessEqual(frames[0][1], 4984)
        self.assertLessEqual(frames[1][1], 4968)
        self.assertEqual(self.attempts, self.writes)

    def expire_lease_request(self, *, wall):
        self.start()

        def expire(key, request, **options):
            if request["method"] == "lease.acquire":
                clock = self.now if wall else self.elapsed
                clock[0] += 61
            return self.exchange(key, request, **options)

        self.agent._exchange_frame = expire
        self.finish("failed")
        self.agent.acquire.assert_not_called()
        self.assertEqual(self.attempts, [])
        self.assertEqual(self.monitor._text_requests, {})
        with self.workspace.transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM run_input_lease").fetchone())

    def test_wall_expiry_while_lease_request_is_queued_prevents_the_first_write(self):
        self.expire_lease_request(wall=True)

    def test_monotonic_expiry_while_lease_request_is_queued_prevents_the_first_write(self):
        self.expire_lease_request(wall=False)

    def test_wait_before_window_sample_cannot_mask_a_shorter_lease_deadline(self):
        self.start()
        self.use_synthetic_transport_clock()
        run = self.runtime._active[self.run]
        remaining = run.access.target_remaining

        def after_probe():
            self.now[0] += 0.25
            self.elapsed[0] += 0.25
            return remaining()

        def advance_wall(key, request, **options):
            if request["method"] == "lease.acquire":
                self.now[0] += 0.125
            return self.exchange(key, request, **options)

        run.access = replace(run.access, target_remaining=after_probe)
        self.agent._exchange_frame = advance_wall
        self.finish("failed")
        self.assertIn("lease.acquire", self.deadlines)
        self.agent.acquire.assert_not_called()
        self.assertEqual(self.attempts, [])

    def test_stop_from_owner_validation_cancels_queued_lease_request(self):
        queued = False
        stopped = False

        def revalidate():
            nonlocal stopped
            if queued and not stopped:
                self.runtime.signal(self.run, "stop")
                stopped = True

        def intercept(key, request, **options):
            nonlocal queued
            queued = request["method"] == "lease.acquire"
            try:
                return self.exchange(key, request, **options)
            finally:
                queued = False

        self.editor = self.engine.open_session(
            self.editor.client_id, self.editor.permissions, local=True, revalidate=revalidate
        )
        self.start()
        self.agent._exchange_frame = intercept
        self.finish("cancelled")
        self.assertTrue(stopped)
        self.agent.acquire.assert_not_called()
        self.assertEqual(self.attempts, [])
        with self.workspace.transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM run_input_lease").fetchone())

    def test_expiry_during_observer_contention_blocks_native_lease_request(self):
        self.start()
        monitor = self.monitor._condition
        held, waited = threading.Event(), threading.Event()
        acquire = monitor.acquire

        def holder():
            with monitor:
                held.set()
                self.assertTrue(waited.wait(5))
                self.elapsed[0] += 61

        def observe(*args, **kwargs):
            acquired = acquire(*args, **kwargs)
            if not acquired:
                waited.set()
            return acquired

        def contend(key, request, **options):
            if request["method"] != "lease.acquire":
                return self.exchange(key, request, **options)
            busy = executor.submit(holder)
            self.assertTrue(held.wait(5))
            try:
                with patch.object(monitor, "acquire", observe):
                    return self.exchange(key, request, **options)
            finally:
                waited.set()
                busy.result(timeout=5)

        self.agent._exchange_frame = contend
        with ThreadPoolExecutor(max_workers=1) as executor:
            self.finish("failed")
        self.assertTrue(held.is_set())
        self.agent.acquire.assert_not_called()
        self.assertEqual(self.writes, [])

    def test_a_shortened_window_reencodes_only_a_proven_unsent_segment(self):
        self.start()
        frames = []

        def shorten(key, request, **options):
            if request["method"] == "segment.submit":
                frames.append(request["deadlineMs"])
                if len(frames) == 1:
                    self.now[0] += 58
            return self.exchange(key, request, **options)

        self.agent._exchange_frame = shorten
        self.finish()
        self.assertEqual(len(frames), 2)
        self.assertLessEqual(frames[1], 2000)
        self.assertGreater(frames[0], frames[1])
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.attempts, self.writes * 2)
        self.agent.acquire.assert_called_once()

    def test_target_expiry_in_the_send_queue_fences_the_original_write(self):
        self.on_enter = lambda _: self.now.__setitem__(0, self.now[0] + 61)
        self.start()
        self.finish("failed")
        self.assertFalse(self.writes)
        self.assertEqual(len(self.attempts), 1)
        with self.workspace.transaction() as db:
            self.assertEqual(
                db.execute("SELECT state FROM effect_intent").fetchone()[0], "not_sent"
            )

    def pending_after_expiry(self):
        clock = self.enterContext(patch("deskweave.engine.run_text.time"))
        clock.monotonic.return_value = 0.0
        self.submit_state = "running"
        self.start(handle_error=True)
        self.runtime.pump()
        self.assertEqual(self.state(), "running")
        self.assertEqual(len(self.writes), 1)
        self.status.assert_not_called()
        self.now[0] += 61
        clock.monotonic.return_value = 1.0

    def assert_single_query(self, state):
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes, self.attempts)
        effect = self.runtime.effect_store.lookup(self.writes[0], None)
        self.status.assert_called_once_with(effect.status_params())
        self.assertEqual(effect.state, state)
        with self.workspace.transaction() as db:
            self.assertIsNone(
                db.execute("SELECT 1 FROM run_input_lease WHERE run_id=?", (self.run,)).fetchone()
            )

    def test_expiry_does_not_block_read_only_verification_of_a_dispatched_segment(self):
        self.pending_after_expiry()
        self.finish()
        self.assert_single_query("sent")

    def test_unverified_segment_after_expiry_cannot_take_the_error_outlet(self):
        self.pending_after_expiry()
        self.status.side_effect = OSError("synthetic missing status")
        self.finish("failed")
        self.assert_single_query("uncertain")

    def test_status_admission_failure_cannot_take_the_error_outlet(self):
        self.pending_after_expiry()
        with patch.object(
            self.monitor, "check_agent", side_effect=DeskWeaveError("RESOURCE_DENIED", "lost")
        ):
            self.runtime.pump()
        self.finish("failed")
        self.assertEqual(len(self.writes), 1)
        self.status.assert_not_called()
        self.assertEqual(self.runtime.effect_store.lookup(self.writes[0], None).state, "uncertain")

    def test_storage_failure_after_dispatch_only_retries_by_status(self):
        self.start(handle_error=True)
        settle = self.runtime.effect_store.settle
        failures = []

        def fail(effect, state, *args):
            if len(failures) < 3:
                failures.append(state)
                raise DeskWeaveError("STORAGE_ERROR", "synthetic write failure")
            return settle(effect, state, *args)

        with patch.object(self.runtime.effect_store, "settle", fail):
            self.finish()
        self.assertEqual(failures, ["sent", "sent", "uncertain"])
        self.assert_single_query("sent")

    def test_emergency_while_querying_preempts_the_error_outlet(self):
        self.pending_after_expiry()

        def emergency(_params):
            self.runtime.emergency(self.run, "cancelled", "notRequired")
            return "running"

        self.status.side_effect = emergency
        self.finish("cancelled")
        self.assert_single_query("uncertain")

    def test_stop_while_querying_preserves_a_confirmed_receipt(self):
        self.pending_after_expiry()

        def stop(_params):
            self.runtime.signal(self.run, "stop")
            return "sent"

        self.status.side_effect = stop
        self.finish("cancelled")
        self.assert_single_query("sent")

    def control_text(self, action):
        version = self.engine.runs.lifecycle.read(self.run)["control_version"]
        future = self.runtime.control(
            self.run, action, version, access=self.engine.run_access(self.editor)
        )
        self.assertTrue(self.runtime.tick())
        return future

    def start_child(self, mode, *, state="running"):
        self.submit_state = state
        self.arguments = timed_text(self, self.token, mode)
        self.run = self.success("run.start", self.arguments, request_id="write")["runId"]
        self.monitor._poll()
        self.runtime.pump()

    def pause_child(self, mode):
        clock = self.enterContext(patch("deskweave.engine.run_text.time"))
        clock.monotonic.return_value = 0
        self.start_child(mode)
        self.assertEqual(len(self.writes), 1)
        self.assertLessEqual(self.deadlines["segment.submit"], 1750)
        saved = self.runtime.effect_store.lookup(self.writes[0], None)
        cursor = {
            "segmentId": saved.segment_id,
            "payloadHash": saved.payload_hash,
            "eventCount": len(TEXT),
            "nextEventIndex": 1,
            "activeElapsedUs": 250000,
            "remainingDelayUs": 750000,
        }
        point = pause_status(
            token=self.token,
            cursor=cursor,
            targets=[{"targetToken": self.token, "targetVersion": "1", "topologyVersion": "1"}],
        )
        self.agent.pause.side_effect = None
        self.agent.pause.return_value = self.agent.lease_status.return_value = point
        self.elapsed[0] = 0.25
        self.assertEqual(self.control_text("pause").result(timeout=2)["state"], "paused")
        self.elapsed[0] += 20
        clock.monotonic.return_value = 1
        return self.runtime._active[self.run]

    def test_loop_deadline_limits_the_original_segment_and_its_continuation(self):
        self.pause_child("loop")
        self.assertEqual(self.control_text("resume").result(timeout=2)["state"], "running")
        self.assertLessEqual(self.deadlines["lease.resume"], 1500)
        self.finish()
        self.assert_single_query("sent")

    def test_join_timeout_during_send_queue_prevents_the_first_write(self):
        self.on_enter = lambda _: self.elapsed.__setitem__(0, 1.75)
        self.start_child("join")
        self.finish("failed")
        self.assertFalse(self.writes)
        self.assertEqual(len(self.attempts), 1)
        self.assertEqual(self.runtime.effect_store.lookup(self.attempts[0], None).state, "not_sent")

    def test_join_started_in_the_send_queue_shortens_the_first_and_only_native_write(self):
        def wait_for_join(_):
            self.on_enter = None
            self.elapsed[0] = 0.25
            self.runtime.pump()
            run = self.runtime._active[self.run]
            self.assertEqual(run.frames[run.root].phase["kind"], "join")

        self.on_enter = wait_for_join
        self.start_child("delayed", state="sent")
        self.finish()
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.attempts, self.writes * 2)
        self.assertLessEqual(self.deadlines["segment.submit"], 1750)
        self.agent.acquire.assert_called_once()

    def join_during_target_probe(self, method):
        joined = []

        def intercept(key, request, **options):
            if request["method"] == method and not joined:
                run = self.runtime._active[self.run]
                original = run.access.target_remaining

                def probe():
                    if not joined:
                        self.elapsed[0] = 0.11
                        pool.submit(self.runtime.pump).result(timeout=5)
                        current = self.runtime._active[self.run]
                        joined.append(current.frames[current.root].phase["kind"])
                    return original()

                run.access = replace(run.access, target_remaining=probe)
                # The channel already accounted for 110ms of queueing. The
                # new join is the only reason to shorten this frame further.
                self.assertGreater(request["deadlineMs"], 1860)
                request["deadlineMs"] -= 110
            return self.exchange(key, request, **options)

        self.agent._exchange_frame = intercept
        with ThreadPoolExecutor(max_workers=1) as pool:
            self.start_child("delayed", state="sent")
        self.assertEqual(joined, ["join"])

    def test_join_published_during_last_lease_probe_blocks_stale_acquisition(self):
        self.join_during_target_probe("lease.acquire")
        self.agent.acquire.assert_not_called()
        self.assertEqual(self.writes, [])
        self.finish("failed")

    def test_join_published_during_last_segment_probe_shortens_unsent_frame(self):
        self.join_during_target_probe("segment.submit")
        self.finish()
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.attempts, self.writes * 2)
        self.assertLessEqual(self.deadlines["segment.submit"], 1750)
        self.agent.acquire.assert_called_once()

    def test_cursor_must_still_match_the_waiting_text_segment(self):
        self.pause_child("wait")
        task = next(iter(self.runtime.text_inputs._pending.values()))
        task.payload_hash = "0" * 64
        self.assertEqual(self.control_text("resume").exception(timeout=2).code, "EFFECT_UNCERTAIN")
        self.agent.resume.assert_not_called()
        self.runtime.signal(self.run, "stop")
        self.finish("cancelled")

    def check_expired_held_child(self, *, pending):
        targets = {"editor": {"kind": "window", "required": True}}
        key = {"key": "ShiftLeft", "target": "editor"}
        child = flow(
            "nested",
            [
                node("press", "keyboard.down", key, next="hold"),
                node("hold", "time.wait", {"durationMs": 1000}, next="release"),
                node("release", "keyboard.up", key),
            ],
            targets=targets,
        )
        child["limits"]["activeMs"] = 1750
        call = {"workflow": "child", "inputs": {}, "mode": "wait"}
        parent = flow(
            "parent",
            [node("start", "flow.call", call)],
            resources={"child": {"kind": "workflow"}},
            targets=targets,
        )
        dependency = {
            "kind": "workflow",
            "workflowId": child["id"],
            "revision": self.save(child)["revision"],
        }
        revision = runtime.RuntimeTests.save_flow(self, parent, {"child": dependency})
        params = {**launch(parent, revision, self.token), "inputs": {}}
        self.run = self.success("run.start", params)["runId"]
        self.monitor._poll()
        while not self.writes:
            self.assertTrue(self.runtime.tick())
        if not pending:
            self.runtime.pump()
        self.assertEqual(bool(self.runtime.text_inputs._pending), pending)
        point = pause_status(held=[{"kind": "key", "key": "ShiftLeft"}], token=self.token)
        self.agent.pause.side_effect = None
        self.agent.pause.return_value = self.agent.lease_status.return_value = point
        self.elapsed[0] = 0.25
        self.assertEqual(self.control_text("pause").result(timeout=2)["state"], "paused")
        run = self.runtime._active[self.run]
        run.started = run.paused_at - 1.75
        self.assertEqual(self.control_text("resume").exception(timeout=2).code, "LIMIT_EXCEEDED")
        self.agent.resume.assert_not_called()
        self.finish("failed")
        self.assertEqual(len(self.writes), 1)

    def test_expired_child_cannot_restore_a_key_between_nodes(self):
        self.check_expired_held_child(pending=False)

    def test_expired_child_cannot_restore_a_key_before_processing_the_down_receipt(self):
        self.check_expired_held_child(pending=True)

    def test_expired_child_cannot_resume_a_paused_cursor(self):
        active = self.pause_child("wait")
        active.started = active.paused_at - 1.75
        self.assertEqual(self.control_text("resume").exception(timeout=2).code, "LIMIT_EXCEEDED")
        self.agent.resume.assert_not_called()
        self.finish("failed")
        self.assertEqual(self.runtime.effect_store.lookup(self.writes[0], None).state, "uncertain")

    def test_child_budget_rechecked_before_the_original_lease_resume_write(self):
        active = self.pause_child("loop")

        def intercept(key, request, **options):
            if request["method"] == "lease.resume":
                active.started = active.paused_at - 1.75
            return self.exchange(key, request, **options)

        self.agent._exchange_frame = intercept
        self.assertEqual(self.control_text("resume").exception(timeout=2).code, "LIMIT_EXCEEDED")
        self.agent.resume.assert_not_called()
        self.finish("failed")

    def window_near_expiry(self, mode):
        active = self.pause_child(mode)
        # Keep the Agent's own renewal clock fixed. The two Engine clocks
        # below determine which target limit is reached during the wait.
        sample = monotonic()
        clock = SimpleNamespace(monotonic=lambda: sample)
        for module in (
            "engine.lease_control",
            "engine.run_resume",
            "transport.native._common",
            "process.control",
        ):
            self.enterContext(patch(f"deskweave.{module}.time", clock))
        self.enterContext(patch("deskweave.engine.lease_control._WINDOW_TICK", 0.0))
        self.now[0] += 55
        self.elapsed[0] = 59.5
        self.agent.register_resume_confirmation = Mock(return_value="a" * 64)
        return {"runId": self.run, "expectedControlVersion": active.control_version}

    def resume_details(self):
        return self.success("run.snapshot", {"runId": self.run})["resume"]

    def prepare_window(self, params):
        plan = self.success("run.resume.prepare", params, request_id="review")
        self.assertTrue(plan["requiresConfirmation"])
        expires = datetime.fromisoformat(plan["expiresAt"]).timestamp()
        self.assertEqual(expires - self.now[0], 0.5)
        return plan

    def test_local_target_limits_plan_and_confirmation_even_if_agent_allows_longer(self):
        params = self.window_near_expiry("wait")
        self.assertEqual(self.resume_details()["availability"], "ready")
        plan = self.prepare_window(params)
        grant = self.engine.confirm_run_resume(self.editor, plan, lambda _: True)
        self.assertEqual(grant, self.agent.register_resume_confirmation.return_value)
        self.assertEqual(self.agent.register_resume_confirmation.call_args.kwargs["ttl_ms"], 500)
        result = self.resume_window(params, plan, grant).result(timeout=2)
        self.assertEqual(result["state"], "running")
        self.assertEqual(self.deadlines["lease.resume"], 500)
        self.agent.resume.assert_called_once()
        self.finish()
        self.assert_single_query("sent")

    def check_confirmation_error(self, stage):
        from deskweave.agent import AgentProcess

        params = self.window_near_expiry("wait")
        plan = self.prepare_window(params)
        agent = self.agent
        agent._io = threading.RLock()
        agent._peer = Mock()
        agent._owner_identity = Mock()
        agent.local = Mock()
        agent.authority = Mock()
        agent.register_resume_confirmation = AgentProcess.register_resume_confirmation.__get__(
            agent
        )
        agent._sign_confirmation = Mock(return_value=(b"{}", bytes(64)))

        def exchange(key, request, **options):
            if key == stage:
                return {
                    "kind": "agent.confirmation.error",
                    "code": "RESOURCE_DENIED",
                    "message": "synthetic refusal",
                    "retry": retry,
                }
            if key == "__confirm_challenge__":
                return {
                    "kind": "agent.confirmation.challenge",
                    "version": 1,
                    "agentEpoch": agent.epoch,
                    "nonce": [1] * 32,
                }
            return self.exchange(key, request, **options)

        with patch.object(agent, "_exchange_frame", exchange):
            for retry in ([], {}, "unknown", "never"):
                with self.subTest(retry=retry), patch.object(agent, "_abort") as abort:
                    with self.assertRaises(DeskWeaveError) as error:
                        self.engine.confirm_run_resume(self.editor, plan, lambda _: True)
                    if retry == "never":
                        self.assertEqual(error.exception.code, "RESOURCE_DENIED")
                        abort.assert_not_called()
                    else:
                        self.assertEqual(error.exception.code, "AUTHENTICATION_FAILED")
                        abort.assert_called_once()
        agent.resume.assert_not_called()
        self.assertEqual(self.state(), "paused")
        self.assertEqual(len(self.writes), 1)

    def test_invalid_confirmation_challenge_replies_keep_the_cursor_paused(self):
        self.check_confirmation_error("__confirm_challenge__")

    def test_invalid_confirmation_registration_replies_keep_the_cursor_paused(self):
        self.check_confirmation_error("__confirm_register__")

    def test_one_wall_tick_during_resume_remains_inside_the_window(self):
        params = self.window_near_expiry("wait")
        self.now[0] += 4.5

        def jump(key, request, **options):
            if request["method"] == "lease.resume":
                self.now[0] += 0.015625
            return self.exchange(key, request, **options)

        self.agent._exchange_frame = jump
        with patch("deskweave.engine.lease_control._WINDOW_TICK", 0.015625):
            self.assertEqual(self.resume_window(params).result(timeout=2)["state"], "running")
        self.assertEqual(self.deadlines["lease.resume"], 484)
        self.agent.resume.assert_called_once()
        self.finish()
        self.assert_single_query("sent")

    def test_resume_samples_the_window_again_after_the_plan_lock(self):
        params = self.window_near_expiry("loop")
        plans = self.engine.runs.control.plans
        claim, shorten = plans.claim, plans.shorten
        validated = False

        def observe_claim(*args, **kwargs):
            extra, check = claim(*args, **kwargs)

            def authorize():
                nonlocal validated
                check()
                validated = True

            return extra, authorize

        def contend(run_id, deadline):
            if validated:
                # The last frame check sampled the window before having to
                # wait for another operation updating the plan lifetimes.
                self.elapsed[0] += 0.2
                self.now[0] += 0.2
            shorten(run_id, deadline)

        with patch.object(plans, "claim", observe_claim), patch.object(plans, "shorten", contend):
            result = self.resume_window(params)
        self.assertTrue(validated)
        self.assertGreater(self.deadlines["lease.resume"], 300)
        self.agent.resume.assert_not_called()
        self.assertEqual(result.exception(timeout=2).code, "TARGET_LOST")
        self.assertEqual(self.state(), "paused")
        self.assertEqual(len(self.writes), 1)

    def test_wall_clock_shortening_the_encoded_resume_does_not_issue_the_frame(self):
        params = self.window_near_expiry("wait")
        self.now[0] += 4.5

        limit = LeaseChange._limit_resume

        def running(agent):
            if self.elapsed[0] == 59.5:
                self.now[0] += 0.25
                self.elapsed[0] += 0.25
            return True

        def waiting(change, budget):
            with patch.object(type(self.agent), "running", property(running)):
                limit(change, budget)

        def jump(key, request, **options):
            if request["method"] == "lease.resume":
                self.now[0] += 0.125
            return self.exchange(key, request, **options)

        self.agent._exchange_frame = jump
        with patch.object(LeaseChange, "_limit_resume", waiting):
            self.assertEqual(self.resume_window(params).exception(timeout=2).code, "TARGET_LOST")
        self.assertEqual(self.deadlines["lease.resume"], 250)
        self.agent.resume.assert_not_called()
        self.assertEqual(self.resume_details()["availability"], "ready")
        self.assertEqual(self.state(), "paused")

    def test_expired_window_hides_previous_plan_and_blocks_prepare_and_confirmation(self):
        params = self.window_near_expiry("loop")
        plan = self.prepare_window(params)
        self.assertEqual(self.success("request.status", {"requestId": "review"})["result"], plan)
        self.elapsed[0] += 0.6
        self.assertEqual(self.resume_details()["availability"], "unavailable")
        self.agent.renew.reset_mock()
        fresh = self.request("run.resume.prepare", params, request_id="fresh")
        self.assertEqual(fresh["error"]["code"], "TARGET_LOST")
        self.agent.renew.assert_not_called()
        replay = self.request("run.resume.prepare", params, request_id="review")
        self.assertEqual(replay["error"]["code"], "RESUME_PLAN_EXPIRED")
        self.elapsed[0] -= 1
        status = self.success("request.status", {"requestId": "review"})
        self.assertEqual(status["result"], {"planId": plan["planId"], "state": "expired"})
        visible = Mock(return_value=True)
        with self.assertRaises(DeskWeaveError):
            self.engine.confirm_run_resume(self.editor, plan, visible)
        visible.assert_not_called()
        self.agent.register_resume_confirmation.assert_not_called()
        self.assertEqual(self.resume_details()["availability"], "unavailable")
        self.assertEqual(self.control_text("resume").exception(timeout=2).code, "TARGET_LOST")
        self.agent.resume.assert_not_called()
        self.assertEqual(self.state(), "paused")

    def test_window_expiry_while_host_reviews_the_pause_prevents_registration(self):
        params = self.window_near_expiry("join")
        plan = self.prepare_window(params)

        def confirm(visible):
            self.assertEqual(visible, plan)
            self.elapsed[0] += 0.6
            return True

        with self.assertRaises(DeskWeaveError) as error:
            self.engine.confirm_run_resume(self.editor, plan, confirm)
        self.assertEqual(error.exception.code, "RESUME_PLAN_EXPIRED")
        self.agent.register_resume_confirmation.assert_not_called()
        self.assertEqual(self.resume_details()["availability"], "unavailable")
        status = self.success("request.status", {"requestId": "review"})
        self.assertEqual(status["result"], {"planId": plan["planId"], "state": "expired"})

    def test_window_expiry_during_confirmation_never_returns_a_live_grant(self):
        params = self.window_near_expiry("wait")
        plan = self.prepare_window(params)

        def register(**kwargs):
            self.elapsed[0] += 0.6
            return "a" * 64

        self.agent.register_resume_confirmation.side_effect = register
        with self.assertRaises(DeskWeaveError) as error:
            self.engine.confirm_run_resume(self.editor, plan, lambda _: True)
        self.assertEqual(error.exception.code, "RESUME_PLAN_EXPIRED")
        self.agent.register_resume_confirmation.assert_called_once()
        status = self.success("request.status", {"requestId": "review"})
        self.assertEqual(status["result"], {"planId": plan["planId"], "state": "expired"})
        self.agent.resume.assert_not_called()

    def resume_window(self, params, plan=None, grant=None):
        args = dict(params)
        if plan is not None:
            args.update(resumePlanId=plan["planId"], confirmationGrant=grant)
        future = self.engine.run_api.control(
            self.editor, "run.resume", args, "continue", None, lambda: None
        )
        self.assertTrue(self.runtime.tick())
        return future

    def expire_at_write(self, mode, *, explicit, wall):
        params = self.window_near_expiry(mode)
        plan = grant = None
        if explicit:
            plan = self.prepare_window(params)
            grant = self.engine.confirm_run_resume(self.editor, plan, lambda _: True)
        segment = self.writes[0]
        original = self.runtime.effect_store.lookup(segment, None)

        def intercept(key, request, **options):
            if request["method"] == "lease.resume":
                if wall:
                    self.now[0] += 5.1
                else:
                    self.elapsed[0] += 0.6
            return self.exchange(key, request, **options)

        self.agent._exchange_frame = intercept
        for _ in range(2):
            refused = self.resume_window(params, plan, grant).exception(timeout=2)
            self.assertEqual(refused.code, "TARGET_LOST")
        self.agent.resume.assert_not_called()
        self.assertEqual(self.state(), "paused")
        self.assertEqual(self.resume_details()["availability"], "unavailable")
        self.assertEqual(self.writes, [segment])
        self.assertEqual(self.runtime.effect_store.lookup(segment, None), original)
        self.agent.acquire.assert_called_once()
        status = self.success("request.status", {"requestId": "continue"})
        self.assertEqual(status["state"], "finished")
        self.assertEqual(
            status["result"], {"accepted": False, "code": "TARGET_LOST", "retry": "never"}
        )
        if explicit:
            status = self.success("request.status", {"requestId": "review"})
            self.assertEqual(status["result"], {"planId": plan["planId"], "state": "consumed"})

    def test_direct_resume_rechecks_monotonic_window_limit_at_write(self):
        self.expire_at_write("wait", explicit=False, wall=False)

    def test_confirmed_resume_rechecks_monotonic_window_limit_at_write(self):
        self.expire_at_write("join", explicit=True, wall=False)

    def test_confirmed_resume_rechecks_wall_window_limit_at_write(self):
        self.expire_at_write("loop", explicit=True, wall=True)

    def test_queued_pause_requires_its_original_window_before_a_lease_exists(self):
        self.pause_child("wait")
        queued = self.success("run.start", self.arguments, request_id="queued")["runId"]
        self.monitor._poll()
        self.runtime.pump()

        def snapshot():
            return self.success("run.snapshot", {"runId": queued})

        def control(name):
            future = self.runtime.control(
                queued,
                name,
                snapshot()["controlVersion"],
                access=self.engine.run_access(self.editor),
            )
            self.runtime.pump()
            return future

        self.assertEqual(snapshot()["state"], "queued")
        self.assertEqual(control("pause").result(timeout=2)["state"], "paused")
        self.assertEqual(snapshot()["resume"]["availability"], "ready")
        self.elapsed[0] = 60.1
        self.assertEqual(snapshot()["resume"]["availability"], "unavailable")
        self.assertEqual(control("resume").exception(timeout=2).code, "TARGET_LOST")
        self.agent.acquire.assert_called_once()
        self.agent.resume.assert_not_called()

    def test_resume_write_checks_original_owner_even_with_another_controller(self):
        expired = threading.Event()

        def revalidate():
            if expired.is_set():
                raise DeskWeaveError("ACCESS_DENIED", "synthetic permission expired")

        self.editor = self.engine.open_session(
            self.editor.client_id, self.editor.permissions, local=True, revalidate=revalidate
        )
        active = self.pause_child("loop")
        params = {"runId": self.run, "expectedControlVersion": active.control_version}
        self.editor = self.engine.open_session("control", {"run.control", "run.read"}, local=True)

        def intercept(key, request, **options):
            if request["method"] == "lease.resume":
                expired.set()
            return self.exchange(key, request, **options)

        self.agent._exchange_frame = intercept
        self.assertEqual(self.resume_window(params).exception(timeout=2).code, "ACCESS_DENIED")
        self.agent.resume.assert_not_called()
        self.assertEqual(len(self.writes), 1)
        status = self.success("request.status", {"requestId": "continue"})
        self.assertEqual(status["state"], "finished")
        self.assertEqual(status["result"]["code"], "ACCESS_DENIED")

    def wait_during_resume(self, *, at, outcome):
        revoked = threading.Event()

        def authorize():
            if revoked.is_set():
                raise DeskWeaveError("ACCESS_DENIED", "owner revoked")

        self.editor = self.engine.open_session(
            self.editor.client_id,
            self.editor.permissions,
            local=True,
            revalidate=authorize if outcome == "revoked" else None,
        )
        active = self.pause_child("wait")
        params = {"runId": self.run, "expectedControlVersion": active.control_version}
        self.editor = self.engine.open_session(
            "operator-2",
            {"run.control", "run.read"},
            local=True,
            revalidate=authorize if outcome == "controller" else None,
        )
        self.elapsed[0] = 59.5 if at == "summary" else 40
        self.now[0] += 40
        ready, held, waited = threading.Event(), threading.Event(), threading.Event()
        observed = self.monitor if at in {"observer", "summary"} else self.runtime
        condition = observed._condition

        # Let the holder advance clocks only when the real condition is busy.
        # Exercise both the blocking cancel check and the final try-lock.
        class ObservedCondition:
            def __getattr__(self, name):
                return getattr(condition, name)

            def __enter__(self):
                if held.is_set():
                    waited.set()
                return condition.__enter__()

            def __exit__(self, *args):
                return condition.__exit__(*args)

            def acquire(self, *args, **kwargs):
                acquired = condition.acquire(*args, **kwargs)
                if not acquired:
                    waited.set()
                return acquired

        def hold():
            self.assertTrue(ready.wait(5))
            with condition:
                held.set()
                self.assertTrue(waited.wait(5))
                if outcome == "monotonic":
                    self.elapsed[0] = 60.1
                elif outcome == "wall":
                    self.now[0] += 20.1
                elif outcome == "deadline":
                    self.elapsed[0] += 5
                elif outcome in {"revoked", "controller"}:
                    revoked.set()
                elif outcome == "stop":
                    self.runtime.signal(self.run, "stop")

        target, method = {
            "observer": (LeaseControl, "_target_window"),
            "summary": (LeaseControl, "_target_window"),
            "cancel": (LeaseChange, "before_submit"),
            "mark": (LeaseChange, "_remaining_active"),
        }[at]
        original = getattr(target, method)

        def race(change, *args, **kwargs):
            result = original(change, *args, **kwargs)
            if (at == "summary" or "lease.resume" in self.deadlines) and not ready.is_set():
                ready.set()
                self.assertTrue(held.wait(5))
            return result

        with (
            patch.object(target, method, race),
            patch.object(observed, "_condition", ObservedCondition()),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            owner = executor.submit(hold)
            if at == "summary":
                self.assertEqual(self.resume_details()["availability"], "unavailable")
                owner.result(timeout=5)
                return
            result = self.engine.run_api.control(
                self.editor,
                "run.resume",
                params,
                "resume",
                44 if outcome == "deadline" else 120,
                lambda: None,
            )
            self.assertTrue(self.runtime.tick())
            owner.result(timeout=5)
        self.assertEqual(len(self.writes), 1)
        if outcome == "live":
            self.assertEqual(result.result(timeout=2)["state"], "running")
            self.agent.resume.assert_called_once()
            with self.workspace.transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM resume_plan").fetchone()[0], 1)
            self.finish()
            self.assert_single_query("sent")
        else:
            expected = {
                "monotonic": "TARGET_LOST",
                "wall": "TARGET_LOST",
                "revoked": "ACCESS_DENIED",
                "controller": "ACCESS_DENIED",
                "stop": "REVISION_CONFLICT",
                "deadline": "DEADLINE_EXCEEDED",
            }[outcome]
            self.assertEqual(result.exception(timeout=2).code, expected)
            self.agent.resume.assert_not_called()

    def test_window_expiry_while_marking_the_resume_write(self):
        self.wait_during_resume(at="mark", outcome="monotonic")

    def test_wall_clock_jump_in_the_final_cancel_check_prevents_resume(self):
        self.wait_during_resume(at="cancel", outcome="wall")

    def test_control_deadline_during_final_wait_prevents_resume(self):
        self.wait_during_resume(at="cancel", outcome="deadline")

    def test_original_owner_revoked_in_the_final_wait_prevents_resume(self):
        self.wait_during_resume(at="mark", outcome="revoked")

    def test_new_stop_during_final_wait_preempts_resume(self):
        self.wait_during_resume(at="mark", outcome="stop")

    def test_brief_contention_does_not_consume_a_second_plan(self):
        self.wait_during_resume(at="mark", outcome="live")

    def test_resume_rechecks_owner_after_the_final_controller_callback(self):
        checked = threading.Event()
        revoked = threading.Event()

        def allowed():
            if revoked.is_set():
                raise DeskWeaveError("ACCESS_DENIED", "original authority expired")

        self.editor = self.engine.open_session(
            self.editor.client_id, self.editor.permissions, local=True, revalidate=allowed
        )
        params = self.window_near_expiry("wait")

        def controller():
            if checked.is_set():
                revoked.set()

        self.editor = self.engine.open_session(
            "controller", {"run.control", "run.read"}, local=True, revalidate=controller
        )
        controls = self.engine.runs.control
        original = controls._target_window

        def observed(run_id):
            result = original(run_id)
            if "lease.resume" in self.deadlines:
                checked.set()
            return result

        with patch.object(controls, "_target_window", observed):
            result = self.resume_window(params)
        self.assertTrue(revoked.is_set())
        self.assertEqual(result.exception(timeout=2).code, "ACCESS_DENIED")
        self.agent.resume.assert_not_called()

    def test_resume_summary_rechecks_target_expiry_after_observer_wait(self):
        self.wait_during_resume(at="summary", outcome="monotonic")

    def test_resume_summary_rechecks_original_owner_after_observer_wait(self):
        self.wait_during_resume(at="summary", outcome="revoked")

    def test_window_expires_while_rechecking_the_original_lease(self):
        self.wait_during_resume(at="observer", outcome="monotonic")

    def test_owner_revocation_during_observer_wait_fences_the_write(self):
        self.wait_during_resume(at="observer", outcome="revoked")

    def test_controller_revocation_during_observer_wait_fences_the_write(self):
        self.wait_during_resume(at="observer", outcome="controller")

    def test_control_request_deadline_covers_the_observer_wait(self):
        self.wait_during_resume(at="observer", outcome="deadline")

    def test_join_deadline_rechecked_before_publishing_the_resume_reply(self):
        self.pause_child("join")

        def late(params):
            self.elapsed[0] += 1.5
            return self.agent._resume(params)

        self.agent.resume.side_effect = late
        self.assertEqual(self.control_text("resume").exception(timeout=2).code, "LIMIT_EXCEEDED")
        self.assertLessEqual(self.deadlines["lease.resume"], 1500)
        self.agent.resume.assert_called_once()
        self.finish("failed")
        self.assertEqual(self.runtime.effect_store.lookup(self.writes[0], None).state, "uncertain")

    def expire_partial_text(self):
        def expire(params):
            self.elapsed[0] += 1.5
            lease = {
                **RELEASED,
                "generation": params["generation"],
                "lastResumeAttemptId": params["resumeAttemptId"],
                "state": "uncertain",
                "cleanup": "notRequired",
                "reason": "EFFECT_UNCERTAIN",
            }
            self.agent.lease_status.return_value = lease
            return lease

        self.agent.resume.side_effect = expire
        self.assertEqual(self.control_text("resume").exception(timeout=2).code, "LIMIT_EXCEEDED")
        self.monitor._poll()
        self.runtime.pump()
        self.status.return_value = "uncertain"
        effect = self.runtime.effect_store.lookup(self.writes[0], None)
        receipt = self.agent.segment_status(effect.segment_id, effect.payload_hash)
        self.assertEqual(receipt["state"], "uncertain")

    def test_only_confirmed_takeover_ends_uncertain_input_and_allows_new_plans(self):
        self.pause_child("wait")
        prepared = self.success("run.prepare", self.arguments)
        self.assertTrue(prepared["valid"])
        self.expire_partial_text()
        version = assert_closing_blocks_input(self, self.run, self.arguments, prepared)
        for action in ("pause", "resume", "stop"):
            self.assertEqual(
                self.control_text(action).exception(timeout=2).code, "REVISION_CONFLICT"
            )
        self.agent.emergency_status.return_value = {
            **LOCKED,
            "cleanup": "notRequired",
            "requiresManualTakeover": True,
        }
        self.monitor._poll()
        self.runtime.pump()
        current = self.success("run.snapshot", {"runId": self.run})
        self.assertEqual((current["state"], current["controlVersion"]), ("stopping", version))
        self.agent.release.assert_not_called()
        self.agent.emergency_status.return_value = {**ARMED, "generation": 4}
        self.agent.lease_status.return_value = {**RELEASED, "reason": "MANUAL_TAKEOVER_CONFIRMED"}
        self.monitor._poll()
        self.runtime.pump()
        ended = self.success("run.snapshot", {"runId": self.run})
        self.assertEqual((ended["state"], ended["cleanup"]), ("cancelled", "succeeded"))
        self.assertEqual(ended["controlVersion"], version + 1)
        self.assert_single_query("uncertain")
        self.assertTrue(self.success("run.prepare", self.arguments)["valid"])
        stale = self.request("run.start", {**self.arguments, "planId": prepared["planId"]})
        self.assertEqual(stale["error"]["code"], "RUN_PLAN_STALE")
        self.agent.acquire.assert_called_once()
        self.agent.resume.assert_called_once()

    def test_closing_after_capture_blocks_only_new_input(self):
        self.pause_child("wait")
        capture = self.monitor.capture

        def close_during_admission(**options):
            ticket = capture(**options)
            self.expire_partial_text()
            return ticket

        with patch.object(self.monitor, "capture", close_during_admission):
            result = self.request("run.start", self.arguments)
        self.assertEqual(result["error"]["code"], "EFFECT_UNCERTAIN")
        logic = definition("logic")
        request = {
            "workflowId": logic["id"],
            "revision": self.save(logic)["revision"],
            "inputs": {},
            "targets": {},
            "detached": False,
        }
        self.assertTrue(self.success("run.prepare", request)["valid"])
        self.assertEqual(self.success("run.start", request)["state"], "queued")
        self.agent.acquire.assert_called_once()
        self.assertEqual(len(self.writes), 1)

    def test_closing_before_another_acquire_is_written_blocks_the_grant(self):
        self.pause_child("wait")

        def finish_before_write(key, request, **options):
            if request["method"] == "lease.acquire":
                self.expire_partial_text()
            return self.exchange(key, request, **options)

        self.agent._exchange_frame = finish_before_write
        with self.assertRaises(DeskWeaveError) as denied:
            self.agent.lease_acquire("external", [self.token], wait_ms=0)
        self.assertEqual(denied.exception.code, "EFFECT_UNCERTAIN")
        self.agent.acquire.assert_called_once()
        self.assertEqual(len(self.writes), 1)

    def test_inflight_continuation_cannot_outlive_a_child(self):
        self.pause_child("wait")

        def late(params):
            self.elapsed[0] += 1.5
            self.assertTrue(self.runtime.tick())
            self.assertEqual(self.state(), "stopping")
            return self.agent._resume(params)

        self.agent.resume.side_effect = late
        self.assertIsInstance(self.control_text("resume").exception(timeout=2), DeskWeaveError)
        self.finish("failed")
        self.assertEqual(len(self.writes), 1)

    def test_only_join_targets_in_the_segment_lineage_shorten_its_deadline(self):
        run = self.pause_child("wait")
        task = next(iter(self.runtime.text_inputs._pending.values()))
        deadline = self.runtime.text_inputs._deadline
        parent = run.frames[run.root]
        waiter = replace(
            parent,
            id="sibling",
            parent=parent.id,
            phase={"kind": "join", "until": 1.0, "child": "other"},
        )
        run.frames[waiter.id] = waiter
        run.frames["other"] = replace(waiter, id="other", phase={"kind": "wait", "until": 0.5})
        self.assertEqual(deadline(run, task), 1.75)
        waiter.phase = {"kind": "wait", "until": 0.5}
        self.assertEqual(deadline(run, task), 1.75)
        waiter.phase = {"kind": "join", "until": 1.0, "child": task.frame_id}
        self.assertEqual(deadline(run, task), 1.0)
        waiter.deadline = 0.5
        self.assertEqual(deadline(run, task), 1.75)
        waiter.deadline = 10
        outer = replace(
            parent,
            id="outer",
            parent=parent.id,
            phase={"kind": "loop", "child": waiter.id, "deadline": 0.5},
        )
        run.frames[outer.id] = outer
        waiter.parent = outer.id
        self.assertEqual(deadline(run, task), 1.75)
        del run.frames[waiter.id], run.frames[outer.id], run.frames["other"]
        self.runtime.signal(self.run, "stop")
        self.finish("cancelled")

    def test_client_pause_before_write_waits_for_explicit_resume(self):
        self.start()
        self.on_enter = lambda _: self.engine.client_exited("operator")
        self.runtime.pump()
        self.assertEqual(self.state(), "paused")
        self.assertFalse(self.writes)
        self.assertEqual(len(self.attempts), 1)
        self.on_enter = None
        version = self.engine.runs.lifecycle.read(self.run)["control_version"]
        resumed = self.runtime.control(
            self.run, "resume", version, access=self.engine.run_access(self.editor)
        )
        self.assertTrue(self.runtime.tick())
        self.assertEqual(resumed.result(timeout=2)["state"], "running")
        self.finish()
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.attempts, self.writes * 2)
        self.agent.acquire.assert_called_once()
