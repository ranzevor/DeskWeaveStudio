import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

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

    def test_only_desktop_stop_can_query_and_no_control_method_is_exposed(self):
        for method in ("emergency.stop", "emergency.rearm", "emergency.takeover.complete"):
            self.assertNotIn(method, self.engine.methods)
        controller = self.engine.open_session("controller", {"desktop.input", "run.control"})
        for session in (self.editor, controller):
            self.assertEqual(self.read(session=session)["error"]["code"], "ACCESS_DENIED")
        invalid = self.request("emergency.status", {"leaseId": "private"}, session=self.reader)
        self.assertEqual(invalid["error"]["code"], "INVALID_ARGUMENT")
        self.agent.emergency_status.assert_not_called()
        self.observe.assert_not_called()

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
