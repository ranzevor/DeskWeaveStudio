"""Check the hosted command boundary with a real registered Engine session."""

from unittest.mock import patch

from deskweave.cli import invoke_host_command
from deskweave.domain.platform import current_platform_tag
from deskweave.json import loads
from tests.engine.test_service import EngineCase


class HostCommandTests(EngineCase):
    def test_capabilities_dispatches_through_the_registered_engine_session(self):
        request_id = "能力" * 64
        with patch.object(self.engine, "dispatch", wraps=self.engine.dispatch) as dispatch:
            output = invoke_host_command(
                ("capabilities", "--format", "json"),
                params_json=b" {}\n",
                request_id=request_id,
                engine_call=self.request,
            )
        dispatch.assert_called_once()
        session, request = dispatch.call_args.args
        self.assertEqual(session, self.editor.id)
        self.assertEqual(
            (request["method"], request["params"], request["id"]),
            ("system.capabilities", {}, request_id),
        )
        self.assertIsNone(output.error)
        self.assertEqual(output.stderr, b"")
        self.assertEqual(output.stdout.count(b"\n"), 1)
        self.assertEqual(loads(output.stdout), output.result)
        self.assertEqual(output.result["platform"], current_platform_tag())
        self.assertIn("engine", output.result["componentVersions"])
        self.assertIn("flow.return", output.result["actions"])
        self.assertNotIn("desktop", output.result)

    def test_capabilities_reports_native_io_failure_on_stderr(self):
        failure = {"code": "TRANSPORT_CLOSED", "message": "本机连接已关闭。", "retry": "never"}
        for style in ("human", "json"):
            with (
                self.subTest(style=style),
                patch.object(
                    self, "request", side_effect=OSError("synthetic native I/O detail")
                ) as call,
            ):
                output = invoke_host_command(
                    ("capabilities", "--format", style),
                    request_id="transport-read",
                    engine_call=call,
                )
                call.assert_called_once_with("system.capabilities", {}, request_id="transport-read")
                self.assertIsNone(output.result)
                self.assertEqual(output.stdout, b"")
                self.assertEqual(output.error, failure)
                if style == "json":
                    self.assertEqual(loads(output.stderr), failure)
                else:
                    self.assertEqual(output.stderr.decode(), "TRANSPORT_CLOSED：本机连接已关闭。\n")

    def test_preflight_refusals_do_not_dispatch(self):
        cases = (
            (("workspace", "open"), {}, "RESOURCE_DENIED"),
            (
                ("workspace", "open"),
                {"params_json": b'{"directoryGrant":"caller"}'},
                "INVALID_ARGUMENT",
            ),
            (("workspace", "open", "--workspace", "somewhere"), {}, "INVALID_ARGUMENT"),
            (("capabilities", "--format", "jsonl"), {}, "INVALID_ARGUMENT"),
            (("request", "status"), {}, "INVALID_ARGUMENT"),
            (("capabilities",), {"params_json": b'{"x":1,"x":2}'}, "INVALID_ARGUMENT"),
            (("capabilities",), {"params_json": b"\xff"}, "INVALID_ARGUMENT"),
            (("capabilities",), {"request_id": "界" * 129}, "INVALID_ARGUMENT"),
            (("capabilities",), {"request_id": "\ud800"}, "INVALID_ARGUMENT"),
        )
        with patch.object(self.engine, "dispatch", wraps=self.engine.dispatch) as dispatch:
            for argv, options, code in cases:
                with self.subTest(argv=argv, options=options):
                    output = invoke_host_command(
                        argv, engine_call=self.request, **({"request_id": "rejected"} | options)
                    )
                    self.assertEqual(output.error["code"], code)
                    self.assertIsNone(output.result)
                    self.assertEqual(output.stdout, b"")
                    self.assertTrue(output.stderr)
            dispatch.assert_not_called()

    def test_engine_session_denial_preserves_the_diagnostic_channel(self):
        self.engine.close_session(self.editor.id)
        output = invoke_host_command(
            ("capabilities", "--format", "json"),
            request_id="closed-session",
            engine_call=self.request,
        )
        self.assertEqual(
            output.error,
            {"code": "ACCESS_DENIED", "message": "客户端会话无效。", "retry": "never"},
        )
        self.assertEqual(loads(output.stderr), output.error)
        self.assertEqual(output.stdout, b"")
