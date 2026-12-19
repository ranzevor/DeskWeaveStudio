import sqlite3
from contextlib import closing, contextmanager
from unittest.mock import patch

from deskweave.contracts import validate
from deskweave.domain.execution_control import compute_segment_payload_hash
from deskweave.errors import DeskWeaveError
from deskweave.json import loads
from tests.engine import test_run_emergency_agent as emergency
from tests.engine.test_service import EngineCase


def submission(lease, target, segment="typed", text="合成文本"):
    operation = {
        "id": "type",
        "action": "keyboard.text",
        "title": "合成输入",
        "params": {"target": "main", "text": text, "intervalMs": 0},
        "on": {},
    }
    return {
        "leaseId": lease["leaseId"],
        "generation": lease["generation"],
        "targetToken": target,
        "segmentId": segment,
        "operation": operation,
        "payloadHash": compute_segment_payload_hash(target, operation),
    }


class EffectAgentTests(EngineCase):
    # Use the signed synthetic desktop fixture without inheriting its emergency tests.
    setUpClass = emergency.RunEmergencyAgentTests.setUpClass
    make_engine = emergency.RunEmergencyAgentTests.make_engine
    _desktop = emergency.RunEmergencyAgentTests._desktop
    _wait_for_state = emergency.RunEmergencyAgentTests._wait_for_state
    _start_waiting_runs = emergency.RunEmergencyAgentTests._start_waiting_runs

    def setUp(self):
        super().setUp()
        self.editor = self.engine.open_session(
            "runner", {"workflow.read", "workflow.write", "run.execute", "run.read"}, local=True
        )

    def stored(self, segment="typed"):
        # Another SQLite connection can observe a committed intent before the first RPC byte.
        uri = (self.directory / "data/workspace.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(
                "SELECT * FROM effect_intent WHERE segment_id=?", (segment,)
            ).fetchone()

    def assert_effects(self, run, *expected):
        snapshot = self.success("run.snapshot", {"runId": run})
        self.assertEqual(snapshot["effectCount"], len(expected))
        page = self.success(
            "query.read",
            {"kind": "runEffects", "collectionId": snapshot["effectsQuery"]["collectionId"]},
        )
        self.assertEqual(
            [item["value"] for item in page["items"]],
            [{"segmentId": segment, "state": state} for segment, state in expected],
        )

    def test_intent_precedes_submit_and_replay_does_not_dispatch_again(self):
        with self._desktop() as (client, other):
            accepted, _ = self._start_waiting_runs()
            run = accepted["runId"]
            target = client.target_bind("test-grant-win-a")["targetToken"]
            lease = client.lease_acquire(run, [target])
            params = submission(lease, target)
            writes = []
            exchange = client._exchange_frame

            def observe(key, outgoing, **kwargs):
                if outgoing.get("method") == "segment.submit":
                    writes.append(self.stored(outgoing["params"]["segmentId"]))
                return exchange(key, outgoing, **kwargs)

            with patch.object(client, "_exchange_frame", observe):
                receipt = client.call("segment.submit", params)
                self.assertEqual(receipt["state"], "sent")
                replay = client.segment_submit(
                    lease["leaseId"], lease["generation"], "typed", target, params["operation"]
                )
                self.assertEqual(replay, receipt)
                with self.assertRaises(DeskWeaveError) as changed:
                    client.call("segment.submit", submission(lease, target, text="其他参数"))
                self.assertEqual(changed.exception.code, "REQUEST_CONFLICT")
                client.lease_release(lease["leaseId"], lease["generation"])
                self.assertEqual(loads(self.stored()["agent_receipt"]), receipt)
                self.assert_effects(run, ("typed", "sent"))

                new = client.lease_acquire(run, [target])
                self.assertNotEqual(new["leaseId"], lease["leaseId"])
                with self.assertRaises(DeskWeaveError) as conflict:
                    client.call("segment.submit", submission(new, target))
                self.assertEqual(conflict.exception.code, "REQUEST_CONFLICT")
                second = client.call("segment.submit", submission(new, target, "next"))
                self.assertEqual(second["state"], "sent")
                other.call("emergency.stop", {})

            self._wait_for_state(run, "cancelled")
            self.assertEqual(len(writes), 2)
            for index, (row, grant, result) in enumerate(
                zip(writes, (lease, new), (receipt, second), strict=True)
            ):
                self.assertEqual(row["run_id"], run)
                self.assertEqual(row["agent_epoch"], client.epoch)
                self.assertEqual(row["lease_id"], grant["leaseId"])
                self.assertEqual(row["generation"], grant["generation"])
                self.assertEqual(row["segment_id"], result["segmentId"])
                self.assertEqual(row["payload_hash"], params["payloadHash"])
                self.assertEqual(row["node_id"], params["operation"]["id"])
                self.assertEqual(row["attempt"], index + 1)
                self.assertEqual(row["state"], "in_flight")
                self.assertIsNone(row["agent_receipt"])
                self.assertEqual(loads(self.stored(row["segment_id"])["agent_receipt"]), result)
            self.assert_effects(run, ("typed", "sent"), ("next", "sent"))

    def lose_reply(self, client, params):
        exchange = client._exchange_frame
        replies = []

        def lose(key, outgoing, **kwargs):
            response = exchange(key, outgoing, **kwargs)
            if outgoing.get("method") == "segment.submit":
                replies.append(response)
                raise OSError("合成桌面已处理请求，模拟回包丢失。")
            return response

        with (
            patch.object(client, "_exchange_frame", lose),
            self.assertRaises(DeskWeaveError) as lost,
        ):
            client.call("segment.submit", params)
        self.assertEqual(
            (lost.exception.code, lost.exception.retry), ("EFFECT_UNCERTAIN", "afterQuery")
        )
        self.assertEqual(len(replies), 1)
        row = self.stored()
        self.assertEqual(row["state"], "uncertain")
        self.assertIsNone(row["agent_receipt"])
        return replies[0]

    @contextmanager
    def bound_query(self, client, params):
        exchange = client._exchange_frame
        calls = []

        def observe(key, outgoing, **kwargs):
            if outgoing.get("method") in {"segment.submit", "segment.status"}:
                calls.append((outgoing["method"], outgoing["params"]))
            return exchange(key, outgoing, **kwargs)

        with patch.object(client, "_exchange_frame", observe):
            yield
        binding = {
            key: params[key] for key in ("segmentId", "payloadHash", "leaseId", "generation")
        }
        self.assertEqual(calls, [("segment.status", binding)])

    def test_lost_reply_is_resolved_only_by_bound_status_after_reconnect(self):
        with self._desktop() as (client, other):
            accepted, _ = self._start_waiting_runs()
            run = accepted["runId"]
            target = client.target_bind("test-grant-win-a")["targetToken"]
            lease = client.lease_acquire(run, [target])
            params = submission(lease, target)
            reply = self.lose_reply(client, params)
            self.assertEqual(reply["result"]["state"], "sent")
            self.assert_effects(run, ("typed", "uncertain"))
            with self.assertRaises(DeskWeaveError) as missing:
                other.segment_status("typed", params["payloadHash"])
            self.assertEqual(missing.exception.code, "INVALID_ARGUMENT")
            original_session = client.session
            client.close()
            before = self._wait_for_state(run, "interrupted")
            self.assert_effects(run, ("typed", "uncertain"))
            calls = []
            exchange = type(client)._exchange_frame

            def observe(agent, key, outgoing, **kwargs):
                if outgoing.get("method") in {"segment.submit", "segment.status"}:
                    calls.append((agent, outgoing["method"], outgoing["params"]))
                return exchange(agent, key, outgoing, **kwargs)

            with patch.object(type(client), "_exchange_frame", observe):
                fresh = self.engine.start_desktop_agent(
                    client.local, client.installation, client.authority, idle_grace=0.1
                )
                self.engine.runs.emergency.join_effects()
                self.assertEqual(loads(self.stored()["agent_receipt"]), reply["result"])
                self.assert_effects(run, ("typed", "sent"))
                recovered = fresh.segment_status("typed", params["payloadHash"])
            binding = {
                key: params[key] for key in ("segmentId", "payloadHash", "leaseId", "generation")
            }
            self.assertEqual(calls, [(fresh, "segment.status", binding)])
            self.assertEqual(fresh.workspace_id, client.workspace_id)
            self.assertEqual(fresh.epoch, lease["agentEpoch"])
            self.assertNotEqual(fresh.session, original_session)
            self.assertEqual(recovered, reply["result"])
            old = self.success(
                "query.read",
                {"kind": "runEffects", "collectionId": before["effectsQuery"]["collectionId"]},
            )
            self.assertEqual(old["items"][0]["value"], {"segmentId": "typed", "state": "uncertain"})
            after = self.success("run.snapshot", {"runId": run})
            self.assertEqual(after["dataVersion"], before["dataVersion"] + 1)
            for key in ("state", "controlVersion", "lastSeq", "cleanup"):
                self.assertEqual(after[key], before[key])

    def test_lost_conflict_cannot_adopt_same_payload_from_an_unmanaged_lease(self):
        with self._desktop() as (client, _other):
            target = client.target_bind("test-grant-win-a")["targetToken"]
            external = client.lease_acquire("standalone", [target])
            original = client.call("segment.submit", submission(external, target))
            self.assertEqual(original["state"], "sent")
            client.lease_release(external["leaseId"], external["generation"])
            self.assertIsNone(self.stored())
            accepted, _ = self._start_waiting_runs()
            run = accepted["runId"]
            lease = client.lease_acquire(run, [target])
            params = submission(lease, target)
            reply = self.lose_reply(client, params)
            self.assertEqual(reply["error"]["code"], "REQUEST_CONFLICT")
            with self.bound_query(client, params), self.assertRaises(DeskWeaveError) as conflict:
                client.call("segment.submit", params)
            self.assertEqual(conflict.exception.code, "REQUEST_CONFLICT")
            self.assertIsNone(self.stored()["agent_receipt"])
            self.assert_effects(run, ("typed", "uncertain"))

    def test_missing_trajectory_resource_is_refused_before_dispatch(self):
        with self._desktop() as (client, _other):
            accepted, _ = self._start_waiting_runs()
            run = accepted["runId"]
            target = client.target_bind("test-grant-win-a")["targetToken"]
            lease = client.lease_acquire(run, [target])
            operation = {
                "id": "play",
                "title": "合成轨迹",
                "action": "input.trajectory",
                "params": {"target": "main", "trajectory": "stroke"},
                "on": {},
            }
            reference = {"resourceId": "res-1", "sha256": "a" * 64}
            with self.assertRaises(DeskWeaveError) as refusal:
                client.segment_submit(
                    lease["leaseId"],
                    lease["generation"],
                    "trajectory",
                    target,
                    operation,
                    trajectory_ref=reference,
                )
            self.assertEqual(refusal.exception.code, "RESOURCE_NOT_FOUND")
            self.assertIs(refusal.exception.details["segmentAdmitted"], False)
            validate(
                "urn:deskweave:message:1",
                {
                    "protocolVersion": "1.0",
                    "kind": "response",
                    "replyTo": "play",
                    "ok": False,
                    "error": refusal.exception.as_dict(),
                },
            )
            self.assert_effects(run, ("trajectory", "rejected"))
            self.assertIsNone(self.stored("trajectory")["agent_receipt"])
            self.assertEqual(client.lease_status(lease["leaseId"])["state"], "active")
