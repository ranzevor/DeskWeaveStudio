import io
import time
from unittest.mock import patch

from deskweave.adapters.assets import Assets
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps
from tests.engine import test_assets, test_run_emergency_agent
from tests.engine.test_input_jobs import submit, wait_for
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
