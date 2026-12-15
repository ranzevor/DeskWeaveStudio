import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deskweave.adapters.workspace import Workspace
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps
from deskweave.transport.native._common import Budget, Cancellation
from tests.engine.test_service import EngineCase

ARMED = {
    "state": "armed",
    "generation": 0,
    "cleanup": "notRequired",
    "requiresManualTakeover": False,
}
LOCKED = {**ARMED, "state": "locked", "generation": 1, "cleanup": "pending"}
STOP = {"state": "locked", "generation": 1, "cleanup": "pending"}


class EmergencyStatusTests(EngineCase):
    def setUp(self):
        super().setUp()
        self.reader = self.engine.open_session("reader", {"desktop.stop"})
        self.agent = SimpleNamespace(
            epoch="agent-1",
            session="session-1",
            workspace_id=self.workspace.id,
            running=True,
            emergency_status=Mock(return_value=ARMED.copy()),
            _run_emergency_stop=Mock(return_value=STOP.copy()),
            close=Mock(),
        )
        self.engine._desktop_agent = self.agent
        self.observe = self.enterContext(patch.object(self.engine.runs.emergency, "observe"))

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def read(self, *, session=None, **kwargs):
        return self.request("emergency.status", {}, session=session or self.reader, **kwargs)

    def dispatch(self, authorize=None):
        return self.engine.dispatch(
            self.reader.id,
            {
                "protocolVersion": "1.0",
                "kind": "request",
                "id": "status",
                "session": self.reader.id,
                "workspace": self.workspace.id,
                "method": "emergency.status",
                "deadlineMs": 1000,
                "params": {},
            },
            authorize=authorize,
            max_frame_bytes=1024,
        )

    def test_status_is_fresh_and_only_exposes_the_desktop_summary(self):
        for status in (
            ARMED,
            LOCKED,
            {**LOCKED, "requiresManualTakeover": True},
            {**LOCKED, "cleanup": "succeeded", "requiresManualTakeover": True},
            {**LOCKED, "cleanup": "failed", "requiresManualTakeover": True},
            {**ARMED, "generation": 2},
        ):
            with self.subTest(status=status):
                self.agent.emergency_status.return_value = status.copy()
                result = self.success("emergency.status", {}, session=self.reader)
                self.assertEqual(result, status)
                self.observe.assert_called_once_with(self.agent, "agent-1", "session-1", status)
                result["generation"] = -1
                self.assertEqual(self.observe.call_args.args[-1], status)
                self.observe.reset_mock()

    def stop(self, key="stop", *, session=None, **kwargs):
        return self.request(
            "emergency.stop", {}, request_id=key, session=session or self.reader, **kwargs
        )

    def receipt(self, key="stop", *, session=None):
        return self.success("request.status", {"requestId": key}, session=session or self.reader)

    def test_only_desktop_stop_can_stop_or_query_and_unlock_stays_local(self):
        self.assertIn("emergency.stop", self.engine.methods)
        for method in ("emergency.rearm", "emergency.takeover.complete"):
            self.assertNotIn(method, self.engine.methods)
        controller = self.engine.open_session("controller", {"desktop.input", "run.control"})
        for session in (self.editor, controller):
            self.assertEqual(self.read(session=session)["error"]["code"], "ACCESS_DENIED")
            self.assertEqual(self.stop(session=session)["error"]["code"], "ACCESS_DENIED")
        for method in ("emergency.stop", "emergency.status"):
            invalid = self.request(method, {"leaseId": "private"}, session=self.reader)
            self.assertEqual(invalid["error"]["code"], "INVALID_ARGUMENT")
        self.agent._run_emergency_stop.assert_not_called()
        self.agent.emergency_status.assert_not_called()
        self.observe.assert_not_called()

    def test_pending_stop_releases_service_and_workspace_locks_and_never_redispatches(self):
        entered, finish = threading.Event(), threading.Event()

        def stop(attempt, *, timeout, cancel):
            attempt.before_submit(1000)
            attempt.submitted = True
            entered.set()
            self.assertTrue(finish.wait(5))
            return STOP.copy()

        self.agent._run_emergency_stop.side_effect = stop
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                with self.engine._mutex:
                    original = pool.submit(self.stop)
                    self.assertTrue(entered.wait(3))
                self.assertEqual(self.receipt()["state"], "uncertain")
                self.assertEqual(self.stop()["error"]["code"], "EFFECT_UNCERTAIN")
                self.assertEqual(self.read()["result"], ARMED)
            finally:
                finish.set()
            self.assertEqual(original.result(timeout=3)["result"], STOP)
        self.agent._run_emergency_stop.assert_called_once()
        self.assertEqual(self.receipt()["result"], STOP)

    def test_receipt_requires_the_original_authorization_and_survives_reopen(self):
        self.assertEqual(self.stop()["result"], STOP)
        for rights, version in ((set(), 1), ({"desktop.stop"}, 2)):
            changed = self.engine.open_session("reader", rights, authorization_version=version)
            reply = self.request("request.status", {"requestId": "stop"}, session=changed)
            self.assertEqual(reply["error"]["code"], "ACCESS_DENIED")
            self.assertEqual(self.stop(session=changed)["error"]["code"], "ACCESS_DENIED")
        other = self.engine.open_session("different", {"desktop.stop"})
        self.assertEqual(self.receipt(session=other)["state"], "notReceived")
        self.engine.close()
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.reader = self.engine.open_session("reader", {"desktop.stop"})
        self.assertEqual(self.receipt()["result"], STOP)
        self.assertEqual(self.stop()["result"], STOP)
        self.assertEqual(self.stop("new")["error"]["code"], "SESSION_UNAVAILABLE")
        self.assertEqual(self.receipt("new")["state"], "notReceived")

    def test_unconfirmed_stop_and_verified_refusal_remain_distinct(self):
        def refuse(attempt, **_):
            attempt.submitted = True
            attempt.refusal, attempt.refusal_retry = "INVALID_ARGUMENT", "never"
            raise DeskWeaveError(attempt.refusal, "internal detail")

        self.agent._run_emergency_stop.side_effect = refuse
        original = self.stop()
        self.assertEqual(original["error"]["code"], "INVALID_ARGUMENT")
        self.assertNotIn("internal detail", str(original))
        self.assertEqual(self.stop(), original)
        self.assertEqual(
            self.receipt()["result"],
            {"accepted": False, "code": "INVALID_ARGUMENT", "retry": "never"},
        )
        self.agent._run_emergency_stop.side_effect = [OSError(), ARMED.copy()]
        for key in ("disconnected", "wrong-shape"):
            self.assertEqual(self.stop(key)["error"]["code"], "EFFECT_UNCERTAIN")
            self.assertIsNone(self.receipt(key)["result"])
            self.assertEqual(self.stop(key)["error"]["code"], "EFFECT_UNCERTAIN")
        self.assertEqual(self.agent._run_emergency_stop.call_count, 3)

    def test_nested_write_and_request_collision_cannot_submit_a_stop(self):
        with self.workspace.transaction():
            self.assertEqual(self.stop()["error"]["code"], "RESOURCE_DENIED")
        self.assertEqual(self.receipt()["state"], "notReceived")
        owner = self.engine.open_session("reader", {"desktop.stop", "workflow.write"})
        self.save(request_id="same", session=owner)
        self.assertEqual(self.stop("same")["error"]["code"], "REQUEST_CONFLICT")
        self.agent._run_emergency_stop.assert_not_called()

    def test_first_write_rechecks_deadline_session_and_agent_epoch(self):
        from deskweave.agent import AgentProcess

        sent = []
        self.agent._stopping = threading.Event()
        self.agent._deadline_ms = AgentProcess._deadline_ms
        self.agent._call_with_budget = partial(AgentProcess._call_with_budget, self.agent)
        self.agent._run_emergency_stop = partial(AgentProcess._run_emergency_stop, self.agent)

        def delayed(change, _key, _request, *, guarded_write, **_options):
            change()
            guarded_write.before_write()
            sent.append(True)
            self.fail("已失效的请求仍可写入。")

        for code, change in (
            ("DEADLINE_EXCEEDED", lambda: self.elapsed.__setitem__(0, 1)),
            ("SESSION_UNAVAILABLE", lambda: setattr(self.agent, "epoch", "changed")),
            ("ACCESS_DENIED", lambda: self.engine.close_session(self.reader.id)),
        ):
            self.agent._exchange_frame = partial(delayed, change)
            self.assertEqual(self.stop(code, deadline_ms=500)["error"]["code"], code)
        self.assertEqual(sent, [])

    def test_no_live_connection_never_reports_an_armed_desktop(self):
        with patch.object(self.engine, "_desktop_agent", None):
            self.assertEqual(self.read()["error"]["code"], "SESSION_UNAVAILABLE")
        for field, value in (
            ("epoch", None),
            ("session", ""),
            ("workspace_id", "other"),
            ("running", False),
        ):
            with self.subTest(field=field), patch.object(self.agent, field, value):
                self.assertEqual(self.read()["error"]["code"], "SESSION_UNAVAILABLE")
        self.agent.emergency_status.assert_not_called()
        self.observe.assert_not_called()

    def test_invalid_status_and_rpc_failure_do_not_reach_run_manager(self):
        for status in (
            {**LOCKED, "ownerWorkspace": "private"},
            {**LOCKED, "generation": 2**53},
            {**ARMED, "cleanup": "pending"},
            {**ARMED, "requiresManualTakeover": True},
            {**LOCKED, "cleanup": "failed"},
        ):
            with self.subTest(status=status):
                self.agent.emergency_status.return_value = status
                self.assertEqual(self.read()["error"]["code"], "INTERNAL_ERROR")
        self.agent.emergency_status.side_effect = DeskWeaveError("METHOD_UNAVAILABLE", "旧版")
        self.assertEqual(self.read()["error"]["code"], "METHOD_UNAVAILABLE")
        self.agent.emergency_status.side_effect = OSError("disconnected")
        self.assertEqual(self.read()["error"]["code"], "SESSION_UNAVAILABLE")
        self.observe.assert_not_called()

    def test_status_needs_no_engine_or_sqlite_lock_and_allows_reentry(self):
        with ThreadPoolExecutor(max_workers=1) as pool, self.engine._mutex, self.workspace._mutex:
            self.assertEqual(pool.submit(self.read).result(timeout=2)["result"], ARMED)

        def read(**_kwargs):
            self.assertTrue(self.engine._desktop_lock.acquire(blocking=False))
            self.engine._desktop_lock.release()
            self.assertNotIn("desktop", self.success("system.capabilities", {}))
            return LOCKED

        self.agent.emergency_status.side_effect = read
        self.assertEqual(self.read()["result"], LOCKED)

    def test_lock_wait_and_agent_query_share_the_callers_deadline(self):
        def acquire(*, timeout):
            self.elapsed[0] += timeout
            return self.elapsed[0] >= 0.05

        with patch.object(self.engine, "_desktop_lock", acquire=acquire):
            self.assertEqual(self.read(deadline_ms=20)["error"]["code"], "DEADLINE_EXCEEDED")
            self.agent.emergency_status.assert_not_called()
            self.elapsed[0] = 0
            self.assertEqual(self.read(deadline_ms=125)["result"], ARMED)
        self.assertAlmostEqual(self.agent.emergency_status.call_args.kwargs["timeout"], 0.075)

    def test_native_process_probe_consumes_the_request_budget(self):
        elapsed = self.elapsed

        class SlowProbe(SimpleNamespace):
            @property
            def running(self):
                elapsed[0] += 0.04
                return True

        with patch.object(self.engine, "_desktop_agent", SlowProbe(**vars(self.agent))):
            self.assertEqual(self.read(deadline_ms=30)["error"]["code"], "DEADLINE_EXCEEDED")
            self.agent.emergency_status.assert_not_called()
            self.observe.assert_not_called()
            self.assertEqual(self.read(deadline_ms=1000)["result"], ARMED)
            self.assertAlmostEqual(self.agent.emergency_status.call_args.kwargs["timeout"], 0.96)

    def test_session_closed_during_run_notification_cannot_receive_the_reply(self):
        self.observe.side_effect = lambda *_: self.engine.close_session(self.reader.id)
        self.assertEqual(self.read()["error"]["code"], "ACCESS_DENIED")
        self.observe.assert_called_once_with(self.agent, "agent-1", "session-1", ARMED)

    def test_late_reply_or_replaced_agent_is_discarded(self):
        def expire(**_kwargs):
            self.elapsed[0] += 1
            return LOCKED

        self.agent.emergency_status.side_effect = expire
        self.assertEqual(self.read(deadline_ms=1000)["error"]["code"], "DEADLINE_EXCEEDED")

        def replace_agent(**_kwargs):
            self.engine._desktop_agent = SimpleNamespace(**vars(self.agent))
            return LOCKED

        self.agent.emergency_status.side_effect = replace_agent
        self.assertEqual(self.read()["error"]["code"], "SESSION_UNAVAILABLE")
        self.observe.assert_not_called()

    def test_result_encoding_rechecks_original_agent(self):
        respond = self.engine._response
        for field, value in (
            ("epoch", "agent-2"),
            ("session", "session-2"),
            ("workspace_id", "other"),
            ("running", False),
        ):

            def change(*args, field=field, value=value, **kwargs):
                response = respond(*args, **kwargs)
                setattr(self.agent, field, value)
                return response

            with (
                self.subTest(field=field),
                patch.object(self.agent, field, getattr(self.agent, field)),
                patch.object(self.engine, "_response", change),
            ):
                self.assertEqual(self.read()["error"]["code"], "SESSION_UNAVAILABLE")
        self.observe.assert_not_called()

    def test_revocation_cancels_only_the_waiting_caller(self):
        entered, cancelled = threading.Event(), threading.Event()

        def read(*, timeout, cancel):
            if entered.is_set():
                return ARMED
            stopped = threading.Event()
            budget = Budget(min(timeout, 3), Cancellation(cancel, stopped))
            entered.set()
            try:
                while True:
                    stopped.wait(budget.check_time())
            except DeskWeaveError as error:
                if error.code == "CANCELLED":
                    cancelled.set()
                raise

        self.agent.emergency_status.side_effect = read
        other = self.engine.open_session("other", {"desktop.stop"})
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.read)
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.read(session=other)["result"], ARMED)
            self.engine.revoke_client(self.reader.client_id)
            self.assertEqual(first.result(timeout=2)["error"]["code"], "ACCESS_DENIED")
            self.assertTrue(cancelled.wait(2))
        self.agent.close.assert_not_called()
        self.observe.assert_called_once_with(self.agent, "agent-1", "session-1", ARMED)

    def test_closed_session_or_expired_authorization_blocks_delivery(self):
        def close(**_kwargs):
            self.engine.close_session(self.reader.id)
            return LOCKED

        self.agent.emergency_status.side_effect = close
        self.assertEqual(self.read()["error"]["code"], "ACCESS_DENIED")
        valid = True

        def revalidate():
            if not valid:
                raise DeskWeaveError("ACCESS_DENIED", "授权已失效。")

        def revoke(**_kwargs):
            nonlocal valid
            valid = False
            return LOCKED

        other = self.engine.open_session("grant", {"desktop.stop"}, revalidate=revalidate)
        self.agent.emergency_status.side_effect = revoke
        self.assertEqual(self.read(session=other)["error"]["code"], "ACCESS_DENIED")
        self.observe.assert_not_called()

    def test_many_reads_use_only_their_existing_callers(self):
        local = threading.local()

        def read(*, timeout, cancel):
            self.assertTrue(local.calling)
            self.assertFalse(cancel.is_set())
            return {**LOCKED, "generation": local.generation}

        def dispatch(generation):
            local.calling, local.generation = True, generation
            return self.read()["result"]["generation"]

        self.agent.emergency_status.side_effect = read
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(list(pool.map(dispatch, range(1, 65))), list(range(1, 65)))

    def test_caller_cancellation_is_checked_outside_agent_locks(self):
        in_rpc = cancelled = False

        def authorize():
            self.assertFalse(in_rpc)
            if cancelled:
                raise DeskWeaveError("CANCELLED", "已取消状态读取。")

        def read(*, timeout, cancel):
            nonlocal in_rpc, cancelled
            in_rpc = cancelled = True
            self.assertFalse(cancel.is_set())
            in_rpc = False
            raise DeskWeaveError("TRANSPORT_CLOSED", "连接已断开。")

        self.agent.emergency_status.side_effect = read
        self.assertEqual(self.dispatch(authorize)["error"]["code"], "CANCELLED")
        self.observe.assert_not_called()

    def test_response_encoding_uses_callers_frame_limit_and_remaining_budget(self):
        def encode(value, **kwargs):
            if isinstance(value, dict) and value.get("kind") == "response" and value["ok"]:
                self.assertEqual(kwargs["max_bytes"], 1024)
                self.elapsed[0] = 1
            return dumps(value, **kwargs)

        with patch("deskweave.engine.service.dumps", encode):
            self.assertEqual(self.dispatch()["error"]["code"], "DEADLINE_EXCEEDED")
        self.observe.assert_not_called()

    def test_desktop_shutdown_cancels_an_inflight_query(self):
        def read(*, timeout, cancel):
            self.engine._desktop_stopping.set()
            self.assertTrue(cancel.is_set())
            raise DeskWeaveError("CANCELLED", "连接已关闭。")

        self.agent.emergency_status.side_effect = read
        self.assertEqual(self.read()["error"]["code"], "WORKSPACE_CLOSED")
        self.observe.assert_not_called()
