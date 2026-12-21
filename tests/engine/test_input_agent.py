import io
import math
import time
from unittest.mock import patch

from deskweave.adapters.assets import Assets
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps
from tests.engine import test_assets, test_run_emergency_agent
from tests.engine.test_input_jobs import display_click, submit, wait_for
from tests.engine.test_run_text_agent import transmitted_inputs
from tests.engine.test_service import EngineCase
from tests.engine.test_settings import batch, change


class InputAgentTests(EngineCase):
    setUpClass = test_run_emergency_agent.RunEmergencyAgentTests.setUpClass
    make_engine = test_run_emergency_agent.RunEmergencyAgentTests.make_engine
    _desktop = test_run_emergency_agent.RunEmergencyAgentTests._desktop

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def select(self):
        self.editor = self.engine.open_session(
            "owner", {"desktop.input", "asset.read", "asset.write"}, local=True
        )
        return self.success("target.select", {"selectionGrant": "test-grant-win-a"})["targetToken"]

    def connect_displays(self):
        self.editor = self.engine.open_session(
            "owner", {"desktop.input"}, local=True, capabilities={"display-coordinates-v1"}
        )

    def _submit_with_lease_evidence(self, agent, writes, params, request_id):
        from deskweave.engine.input_task import InputTask

        run_input, finish, release = agent._run_input, InputTask.finish, InputTask._release
        segment = {"calls": 0, "returns": 0, "refusal_replies": 0, "not_admitted_replies": 0}
        segment_attempt = segment_error = None
        finish_errors = release_check = "unobserved"

        def error_code(error):
            if error is None:
                return "none"
            if isinstance(error, DeskWeaveError) and error.code in {
                "CANCELLED",
                "DEADLINE_EXCEEDED",
                "LEASE_EXPIRED",
                "SESSION_UNAVAILABLE",
                "TRANSPORT_CLOSED",
            }:
                return error.code
            return "other"

        def observe_input(method, params, budget, attempt):
            nonlocal segment_attempt, segment_error
            if method != "segment.submit":
                return run_input(method, params, budget, attempt)
            segment["calls"] += 1
            segment_attempt, segment_error = attempt, None
            try:
                result = run_input(method, params, budget, attempt)
            except Exception as error:
                segment_error = error
                raise
            finally:
                segment["refusal_replies"] += int(attempt.refusal is not None)
                segment["not_admitted_replies"] += int(attempt.not_admitted)
            segment["returns"] += 1
            return result

        def observe_finish(task, error, **options):
            nonlocal finish_errors
            if task.agent is agent and task.segment_write is segment_attempt:
                renewal = task._failure
                finish_errors = {
                    "error": error_code(error),
                    "renew_worker_error": error_code(renewal),
                    "is_renew_worker_error": error is not None and error is renewal,
                    "is_segment_error": error is not None and error is segment_error,
                }
            return finish(task, error, **options)

        def observe_release(task):
            nonlocal release_check
            outcome = release(task)
            if task.agent is agent and outcome in {"succeeded", "notRequired", "pending", "failed"}:
                release_check = outcome
            return outcome

        with (
            patch.object(agent, "_run_input", observe_input),
            patch.object(InputTask, "finish", observe_finish),
            patch.object(InputTask, "_release", observe_release),
        ):
            job = self.success("input.submit", params, request_id=request_id)
            final = wait_for(self, job)
        detail = final
        if final["state"] != "succeeded" and (final["error"] or {}).get("code") == "LEASE_EXPIRED":
            # The channel observer counts local writes, not validated replies or native delivery.
            channel = {
                name: sum(method == name for method, _ in writes)
                for name in ("lease.acquire", "segment.submit", "lease.release")
            }
            observed_error = (
                error_code(segment_error) if segment_attempt is not None else "unobserved"
            )
            detail = (
                f"LEASE_EXPIRED; submit_accepted={job['accepted'] is True}; "
                f"segment_rpc={segment}; observed_channel={channel}; "
                f"release_check={release_check}; segment_error={observed_error}; "
                f"finish_errors={finish_errors}"
            )
        self.assertEqual(final["state"], "succeeded", detail)
        return job, final

    def test_display_and_desktop_click_stay_in_scope_and_replay_only_the_receipt(self):
        with self._desktop(mode="--test-display-click") as (agent, _):
            self.connect_displays()
            selected = self.success("target.select", {"selectionGrant": "click-grant-display-left"})
            left = selected["targetToken"]
            self.assertEqual(selected["topology"]["coverage"], "selected")
            with transmitted_inputs(agent) as writes:
                for intent, display, x, error in (
                    ("other-display", "main", 1, "RESOURCE_DENIED"),
                    ("outside", "left", 1920, "INVALID_ARGUMENT"),
                ):
                    reply = self.request(
                        "input.submit",
                        display_click(left, display, x, 12, intent),
                        request_id=intent,
                    )
                    self.assertEqual(reply["error"]["code"], error, reply)
                self.assertEqual(writes, [])

            desktop = self.success("target.select", {"selectionGrant": "click-grant-desktop"})
            self.assertEqual(desktop["topology"]["coverage"], "all")
            # JSON decoding in the Agent must preserve both the input digest
            # and the last representable pixel position on the left display.
            last_x = math.nextafter(1920.0, 0.0)
            main_y = math.nextafter(100.0, math.inf)
            for intent, params in (
                ("left", display_click(left, "left", last_x, 1079.5, "left")),
                ("whole", display_click(desktop["targetToken"], "main", 2400, main_y, "whole")),
            ):
                with self.subTest(intent=intent), transmitted_inputs(agent) as writes:
                    if intent == "whole":
                        job, final = self._submit_with_lease_evidence(agent, writes, params, intent)
                    else:
                        job = self.success("input.submit", params, request_id=intent)
                        final = wait_for(self, job)
                        self.assertEqual(final["state"], "succeeded", final)
                    self.assertEqual(final["result"]["receipt"]["state"], "sent")
                    self.engine.close_session(self.editor.id)
                    self.connect_displays()
                    self.assertEqual(self.success("input.submit", params, request_id=intent), job)
                    self.assertEqual(wait_for(self, job), final)
                    self.assertEqual(
                        [m for m, _ in writes], ["lease.acquire", "segment.submit", "lease.release"]
                    )
                    segment = writes[1][1]
                    self.assertEqual(segment["targetToken"], params["targetToken"])
                    self.assertEqual(
                        segment["operation"]["params"]["position"],
                        params["operation"]["params"]["position"],
                    )
                    self.assertEqual(segment["segmentId"], final["result"]["receipt"]["segmentId"])

    def test_selection_only_display_does_not_authorize_a_click(self):
        with self._desktop(mode="--test-topology-desktop") as (agent, _):
            self.connect_displays()
            selected = self.success(
                "target.select", {"selectionGrant": "topology-grant-display-left"}
            )
            with transmitted_inputs(agent) as writes:
                params = display_click(selected["targetToken"], "left", 100, 20, "readonly")
                denied = self.request("input.submit", params, request_id="click")
                self.assertEqual(denied["error"]["code"], "RESOURCE_DENIED", denied)
                self.assertEqual(writes, [])

    def test_held_key_is_released_before_job_success(self):
        with self._desktop() as (agent, _), transmitted_inputs(agent) as writes:
            settings = self.engine.settings
            key = "runtime.interruptPolicy"
            settings.update(batch(settings.read("workspace"), change(key, "ignore")))
            params = submit(self.select(), "keyboard.down", key="ShiftLeft")
            job, state = self._submit_with_lease_evidence(agent, writes, params, "press")
            self.assertEqual(self.success("input.submit", params, request_id="press"), job)
            self.assertEqual(
                [m for m, _ in writes], ["lease.acquire", "segment.submit", "lease.release"]
            )
            self.assertEqual(writes[0][1]["waitMs"], 0)
            self.assertEqual(writes[0][1]["interruptPolicy"], "pause")
            segment = writes[1][1]
            self.assertEqual(
                state["result"]["receipt"],
                agent.segment_status(segment["segmentId"], segment["payloadHash"]),
            )
            lease = agent.lease_status(segment["leaseId"])
            self.assertEqual((lease["state"], lease["cleanup"]), ("released", "succeeded"))

    def test_busy_shared_desktop_returns_refusal_before_admission(self):
        with self._desktop() as (agent, _):
            token = self.select()
            lease = agent.lease_acquire("other", [token], wait_ms=0)
            with transmitted_inputs(agent) as writes:
                try:
                    reply = self.request("input.submit", submit(token), request_id="busy")
                    self.assertEqual(reply["error"]["code"], "DESKTOP_BUSY")
                finally:
                    agent.lease_release(lease["leaseId"], lease["generation"])
                self.assertEqual(
                    self.request("input.submit", submit(token), request_id="busy"), reply
                )
                self.assertEqual([m for m, _ in writes], ["lease.acquire", "lease.release"])

    def test_replay_uses_only_fixed_asset_bytes_and_releases_the_pin(self):
        with self._desktop() as (agent, _), transmitted_inputs(agent) as writes:
            store = Assets(self.workspace)
            raw = dumps(test_assets.trajectory()) + b"\n"
            old = store.put("draw", "线条", "trajectory", io.BytesIO(raw))
            store.put(
                "draw",
                "线条",
                "trajectory",
                io.BytesIO(dumps(test_assets.trajectory(18))),
                expected_version=old["assetVersion"],
            )
            params = submit(self.select(), "input.trajectory", trajectory="line")
            params["trajectoryVersions"] = {"line": old["assetVersion"]}
            read = Assets.read_window_trajectory
            with (
                patch.object(agent, "upload_trajectory", wraps=agent.upload_trajectory) as upload,
                patch.object(
                    Assets, "read_window_trajectory", autospec=True, side_effect=read
                ) as load,
            ):
                job, result = self._submit_with_lease_evidence(agent, writes, params, "draw")
                load.assert_called_once()
                upload.assert_called_once()
                self.assertEqual(upload.call_args.args[0], raw)
            segment = writes[1][1]
            self.assertEqual(segment["trajectoryRef"]["sha256"], old["sha256"])
            self.assertEqual(result["result"]["receipt"]["segmentId"], segment["segmentId"])
            references = self.success("asset.references", {"assetId": "draw"})
            self.assertEqual(references["totalReferences"], 0)
            limited = self.engine.open_session("owner", {"desktop.input"}, local=True)
            for method, query in (
                ("operation.get", {"operationId": job["operationId"]}),
                ("request.status", {"requestId": "draw"}),
            ):
                self.assertEqual(
                    self.request(method, query, session=limited)["error"]["code"], "ACCESS_DENIED"
                )

    def test_lost_segment_response_reads_the_original_receipt(self):
        with self._desktop() as (agent, _), transmitted_inputs(agent) as writes:
            params = submit(self.select())
            original = agent._exchange_frame

            def drop(key, request, **options):
                reply = original(key, request, **options)
                if request["method"] == "segment.submit":
                    raise DeskWeaveError("TRANSPORT_CLOSED", "模拟输入回执丢失。")
                return reply

            with patch.object(agent, "_exchange_frame", drop):
                accepted = self.success("input.submit", params, request_id="lost")
                result = wait_for(self, accepted)
            self.assertEqual(result["state"], "succeeded", result)
            self.assertEqual(self.success("input.submit", params, request_id="lost"), accepted)
            self.assertEqual(sum(m == "segment.submit" for m, _ in writes), 1)

    def test_cancel_during_text_keeps_partial_receipt_and_releases_lease(self):
        with self._desktop() as (agent, _), transmitted_inputs(agent) as writes:
            params = submit(self.select(), text="abcdefghi", intervalMs=1000)
            job = self.success("input.submit", params, request_id="stream")
            end = time.monotonic() + 8
            while True:
                segment = next((v for m, v in writes if m == "segment.submit"), None)
                if segment:
                    try:
                        current = agent.segment_status(segment["segmentId"], segment["payloadHash"])
                    except DeskWeaveError as error:
                        if error.code != "INVALID_ARGUMENT":
                            raise
                    else:
                        if current["state"] == "running":
                            break
                self.assertLess(time.monotonic(), end)
                time.sleep(0.01)
            cancel = self.success("operation.cancel", {"operationId": job["operationId"]})
            self.assertEqual(cancel["state"], "cancelling")
            final = wait_for(self, job)
            self.assertEqual(final["state"], "uncertain", final)
            self.assertEqual(final["error"]["retry"], "afterQuery")
            self.assertEqual(agent.lease_status(segment["leaseId"])["state"], "released")
            self.assertEqual(
                self.success("request.status", {"requestId": "stream"})["state"], "uncertain"
            )
            self.assertEqual(self.success("input.submit", params, request_id="stream"), job)
            self.assertEqual(sum(m == "segment.submit" for m, _ in writes), 1)
