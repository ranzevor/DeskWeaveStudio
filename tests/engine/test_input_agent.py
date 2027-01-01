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
            job = self.success("input.submit", params, request_id="press")
            state = wait_for(self, job)
            self.assertEqual(state["state"], "succeeded", state)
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
                job = self.success("input.submit", params, request_id="draw")
                result = wait_for(self, job)
                self.assertEqual(result["state"], "succeeded", result)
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
        from contextlib import suppress
        from types import SimpleNamespace

        from deskweave.engine import input_recovery, input_task

        with self._desktop() as (agent, _), transmitted_inputs(agent) as writes:
            params = submit(self.select())
            original = agent._exchange_frame
            query = input_recovery.query_receipt
            jobs = self.engine.inputs
            finalize = jobs.finalize
            observed = []

            def drop(key, request, **options):
                segment = request.get("method") == "segment.submit"
                if segment:
                    observed.append(("exchange", "entered"))
                try:
                    reply = original(key, request, **options)
                except Exception:
                    if segment:
                        observed.append(("exchange", "raised"))
                    raise
                if request["method"] == "segment.submit":
                    observed.append(("exchange", "returned"))
                    try:
                        raise DeskWeaveError("TRANSPORT_CLOSED", "模拟输入回执丢失。")
                    except DeskWeaveError:
                        observed.append(("drop", "raised"))
                        raise
                return reply

            def read_receipt(client, *args, **options):
                if client is not agent:
                    return query(client, *args, **options)
                observed.append(("query", "entered"))
                try:
                    receipt = query(client, *args, **options)
                except Exception:
                    observed.append(("query", "raised"))
                    raise
                state = receipt.get("state")
                if state not in ("accepted", "running", "paused", "sent", "uncertain", "rejected"):
                    state = "other"
                observed.append(("checked_receipt", state))
                return receipt

            def observe_finalize(identity, outcome):
                cleanup = outcome.cleanup
                if cleanup not in ("notRequired", "pending", "succeeded", "failed"):
                    cleanup = "other"
                observed.append(("cleanup", cleanup))
                observed.append(("finalize", "entered"))
                row = finalize(identity, outcome)
                observed.append(("finalize", "returnedRow" if row is not None else "returnedNone"))
                return row

            def note(error, boundary, failure=None):
                with suppress(Exception):
                    events = tuple(observed)
                    last = dict(events)
                    receipt = last.get("checked_receipt", "unobserved")
                    public = ""
                    if failure is not None:
                        code, retry = failure["code"], failure["retry"]
                        if code not in ("LEASE_EXPIRED", "DEADLINE_EXCEEDED", "INPUT_FAILED"):
                            code = "other"
                        if retry not in ("never", "sameRequest", "afterQuery"):
                            retry = "other"
                        public = f"; code={code}; retry={retry}"
                    error.add_note(
                        f"Lost reply {boundary}: exchange={last.get('exchange', 'unobserved')}; "
                        f"drop_raised={last.get('drop') == 'raised'}; "
                        f"query_calls={events.count(('query', 'entered'))}; "
                        f"query_errors={events.count(('query', 'raised'))}; "
                        f"checked_returns={sum(key == 'checked_receipt' for key, _ in events)}; "
                        f"checked_receipt={receipt}; cleanup={last.get('cleanup', 'unobserved')}; "
                        f"finalize={last.get('finalize', 'unobserved')}{public}"
                    )

            def assert_poll_limit(*args):
                try:
                    self.assertLess(*args)
                except self.failureException as error:
                    note(error, "wait_for")
                    raise

            with (
                patch.object(agent, "_exchange_frame", drop),
                patch.object(input_task, "query_receipt", read_receipt),
                patch.object(input_recovery, "query_receipt", read_receipt),
                patch.object(jobs, "finalize", observe_finalize),
            ):
                accepted = self.success("input.submit", params, request_id="lost")
                case = SimpleNamespace(success=self.success, assertLess=assert_poll_limit)
                result = wait_for(case, accepted)
            try:
                self.assertEqual(result["state"], "succeeded")
            except self.failureException as error:
                if result["state"] == "failed":
                    note(error, "terminal", result["error"])
                raise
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
