from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from deskweave.engine.run_planning import RunAccess, RunService
from tests.engine.test_runs import definition
from tests.engine.test_service import EngineCase


class EffectQueryTests(EngineCase):
    def setUp(self):
        super().setUp()
        self.reader = self.engine.open_session("observer", {"run.read"}, workflow_ids={"root"})
        self.params = {
            "workflowId": "root",
            "revision": self.save(definition())["revision"],
            "inputs": {},
            "targets": {},
            "detached": False,
        }
        self.run_id = self.accept("start")

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def accept(self, request_id):
        access = RunAccess("maker", "grant", 1, frozenset({"workflow.read", "run.execute"}))
        return RunService(self.workspace).accept(access, request_id, self.params)["runId"]

    def publish(self, run_id, *changes):
        with self.workspace.transaction() as db:
            version = db.execute(
                "UPDATE run SET data_version=data_version+1 WHERE id=? RETURNING data_version",
                (run_id,),
            ).fetchone()[0]
            for segment, state in changes:
                db.execute(
                    "INSERT INTO effect_intent(segment_id,run_id,agent_epoch,lease_id,generation,"
                    "payload_hash,node_id,attempt,target_version,state) "
                    "VALUES(?,?,'epoch','lease',1,?,'done',1,'private-target',?) "
                    "ON CONFLICT(segment_id) DO UPDATE SET state=excluded.state",
                    (segment, run_id, "f" * 64, state),
                )
                db.execute(
                    "UPDATE run_effect_version SET valid_until=? "
                    "WHERE segment_id=? AND valid_until IS NULL",
                    (version, segment),
                )
                db.execute(
                    "INSERT INTO run_effect_version(segment_id,version,state) VALUES(?,?,?)",
                    (segment, version, state),
                )

    def snapshot(self):
        return self.success("run.snapshot", {"runId": self.run_id}, session=self.reader)

    @staticmethod
    def query(snapshot, **options):
        return {
            "collectionId": snapshot["effectsQuery"]["collectionId"],
            "kind": "runEffects",
            **options,
        }

    def page(self, query):
        return self.success("query.read", query, session=self.reader)

    def test_snapshot_keeps_counts_and_both_views_at_one_committed_version(self):
        empty = self.snapshot()
        self.publish(self.run_id, ("first", "in_flight"))
        old = self.snapshot()
        reading = Event()

        def read_snapshot():
            reading.set()
            return self.snapshot()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.workspace.transaction():
                self.publish(self.run_id, ("first", "sent"))
                pending = pool.submit(read_snapshot)
                self.assertTrue(reading.wait(5))
                self.assertFalse(pending.done())
                self.publish(self.run_id, ("next", "uncertain"))
            new = pending.result(timeout=5)

        self.assertLess(old["dataVersion"], new["dataVersion"])
        for snapshot, expected in (
            (empty, []),
            (old, [("first", "in_flight")]),
            (new, [("first", "sent"), ("next", "uncertain")]),
        ):
            with self.subTest(version=snapshot["dataVersion"]):
                self.assertEqual(snapshot["effectCount"], len(expected))
                self.assertEqual(snapshot["effectsQuery"]["itemCount"], len(expected))
                effects = self.page(self.query(snapshot, includeTotal=True))
                frames = self.page(
                    {"kind": "runFrames", "collectionId": snapshot["framesQuery"]["collectionId"]}
                )
                source = (
                    f"{snapshot['dataVersion']}:{snapshot['controlVersion']}:{snapshot['lastSeq']}"
                )
                self.assertEqual(effects["querySnapshot"]["sourceVersion"], source)
                self.assertEqual(frames["querySnapshot"]["sourceVersion"], source)
                self.assertEqual(effects["matchedCount"], len(expected))
                self.assertEqual(effects["countState"], "exact")
                self.assertIsNone(effects["nextCursor"])
                self.assertEqual(
                    effects["items"],
                    [
                        {"index": index, "value": {"segmentId": segment, "state": state}}
                        for index, (segment, state) in enumerate(expected)
                    ],
                )

    def test_filtered_pages_keep_original_run_indices_and_historical_states(self):
        other = self.accept("other")
        self.publish(self.run_id, ("z", "in_flight"), ("b", "sent"))
        self.publish(other, ("foreign", "sent"))
        self.publish(self.run_id, ("d", "not_sent"), ("a", "rejected"), ("e", "sent"))
        snapshot = self.snapshot()
        self.assertEqual(snapshot["effectCount"], 5)
        for order, indices in (("asc", [1, 3, 4]), ("desc", [4, 3, 1])):
            with self.subTest(order=order):
                query = self.query(
                    snapshot,
                    order=order,
                    filter={"states": ["sent", "rejected"]},
                    includeTotal=True,
                    pageSize=1,
                )
                first = self.page(query)
                self.assertEqual(first["matchedCount"], 3)
                self.assertEqual(first["items"][0]["index"], indices[0])
                if order == "asc":
                    self.publish(self.run_id, ("e", "verified"), ("new", "sent"))
                cursor = query | {"cursor": first["nextCursor"]}
                second = self.page(cursor | {"filter": {"states": ["rejected", "sent"]}})
                self.assertEqual(second, self.page(cursor))
                self.assertEqual(second["items"][0]["index"], indices[1])
                third = self.page(query | {"cursor": second["nextCursor"]})
                self.assertEqual(third["items"][0]["index"], indices[2])
                self.assertEqual(third["items"][0]["value"]["state"], "sent")
                self.assertEqual(first["querySnapshot"], third["querySnapshot"])
                self.assertIsNone(third["nextCursor"])
                for change in (
                    {"pageSize": 2},
                    {"filter": {}},
                    {"order": "desc" if order == "asc" else "asc"},
                ):
                    result = self.request("query.read", cursor | change, session=self.reader)
                    self.assertEqual(result["error"]["code"], "CURSOR_EXPIRED")
        latest = self.page(self.query(self.snapshot(), filter={"states": ["verified"]}))
        self.assertEqual(
            latest["items"], [{"index": 4, "value": {"segmentId": "e", "state": "verified"}}]
        )
        self.assertIsNone(latest["matchedCount"])
        self.assertEqual(latest["countState"], "notComputed")

    def history_snapshot_pair(self):
        self.publish(
            self.run_id,
            ("first", "sent"),
            ("second", "sent"),
            ("middle", "in_flight"),
            ("fourth", "sent"),
            ("fifth", "sent"),
        )
        previous = self.snapshot()
        self.publish(self.run_id, ("middle", "sent"))
        return previous, self.snapshot()

    def add_history_overlap(self, previous, current):
        # Damage only a historical view interval in the test-owned database.
        with self.workspace.transaction() as db:
            changed = db.execute(
                "UPDATE run_effect_version SET valid_until=? "
                "WHERE segment_id=? AND version=? AND valid_until=?",
                (
                    current["dataVersion"] + 1,
                    "middle",
                    previous["dataVersion"],
                    current["dataVersion"],
                ),
            )
            self.assertEqual(changed.rowcount, 1)

    def assert_effect_overlap(self, query):
        response = self.request("query.read", query, session=self.reader)
        self.assertEqual(
            response.get("error"),
            {
                "code": "STORAGE_CORRUPT",
                "message": "输入效果快照中同一输入段存在多个有效版本。",
                "retry": "never",
            },
            response,
        )
        self.assertFalse(response["ok"])
        self.assertNotIn("result", response)

    def test_effect_pages_reject_overlapping_versions_at_the_selected_snapshot(self):
        previous, current = self.history_snapshot_pair()
        self.assertEqual(current["effectCount"], 5)
        self.add_history_overlap(previous, current)
        for options in (
            {"includeTotal": True},
            {"filter": {"states": ["sent"]}, "includeTotal": True},
            {"filter": {"states": ["sent"]}, "includeTotal": True, "order": "desc"},
        ):
            with self.subTest(options=options):
                self.assert_effect_overlap(self.query(current, **options))
        # The predecessor is still a valid member of the actual older snapshot.
        earlier = self.page(self.query(previous, includeTotal=True))
        self.assertEqual(earlier["matchedCount"], 5)
        self.assertEqual([item["index"] for item in earlier["items"]], list(range(5)))
        self.assertEqual(
            earlier["items"][2]["value"], {"segmentId": "middle", "state": "in_flight"}
        )

    def test_effect_continuation_rejects_overlap_without_replacing_the_prior_page(self):
        previous, current = self.history_snapshot_pair()
        cursors = []
        for order, index in (("asc", 0), ("desc", 4)):
            query = self.query(current, order=order, filter={"states": ["sent"]}, pageSize=1)
            first = self.page(query)
            self.assertEqual(first["items"][0]["index"], index)
            self.assertIsNotNone(first["nextCursor"])
            cursors.append(query | {"cursor": first["nextCursor"]})
        self.add_history_overlap(previous, current)

        def registered_pages():
            with self.workspace.transaction() as db:
                return (
                    set(tuple(row) for row in db.execute("SELECT * FROM query_snapshot")),
                    set(tuple(row) for row in db.execute("SELECT * FROM query_cursor")),
                )

        before = registered_pages()
        for query in cursors:
            with self.subTest(order=query["order"]):
                self.assert_effect_overlap(query)
        with self.subTest(registration=True):
            self.assertEqual(registered_pages(), before)
        # The first two rows precede the overlap; a bounded read may still return the first.
        early = self.page(self.query(current, pageSize=1, includeTotal=True))
        self.assertEqual(early["matchedCount"], 5)
        self.assertEqual(
            early["items"], [{"index": 0, "value": {"segmentId": "first", "state": "sent"}}]
        )
        outsider = self.engine.open_session("outsider", {"run.read"})
        hidden = self.request("query.read", cursors[0], session=outsider)
        self.assertEqual(hidden["error"]["code"], "COLLECTION_NOT_FOUND")

    def test_byte_budget_resumes_after_the_last_returned_effect(self):
        segments = [letter * 240 for letter in "abc"]
        self.publish(self.run_id, *((segment, "sent") for segment in segments))
        query = self.query(self.snapshot(), pageSize=3, order="desc")
        with patch.object(self.engine, "result_limit", return_value=750):
            first = self.page(query)
        self.assertEqual([row["index"] for row in first["items"]], [2])
        rest = self.page(query | {"cursor": first["nextCursor"]})
        self.assertEqual([row["index"] for row in rest["items"]], [1, 0])
        self.assertIsNone(rest["nextCursor"])
        self.success("query.close", {"collectionId": query["collectionId"]}, session=self.reader)
        closed = self.request("query.read", query, session=self.reader)
        self.assertEqual(closed["error"]["code"], "COLLECTION_NOT_FOUND")

    def test_read_scope_session_isolation_and_revocation(self):
        self.publish(self.run_id, ("one", "sent"), ("two", "rejected"))
        restricted = self.engine.open_session("restricted", {"run.read"}, workflow_ids={"other"})
        for session in (restricted, self.editor):
            denied = self.request("run.snapshot", {"runId": self.run_id}, session=session)
            self.assertEqual(denied["error"]["code"], "ACCESS_DENIED")
        query = self.query(self.snapshot(), pageSize=1)
        cursor = query | {"cursor": self.page(query)["nextCursor"]}
        other = self.engine.open_session("observer", {"run.read"})
        hidden = self.request("query.read", cursor, session=other)
        self.assertEqual(hidden["error"]["code"], "COLLECTION_NOT_FOUND")
        self.assertEqual(self.page(cursor)["items"][0]["value"]["segmentId"], "two")
        self.engine.revoke_client("observer")
        revoked = self.request("query.read", cursor, session=self.reader)
        self.assertEqual(revoked["error"]["code"], "ACCESS_DENIED")
        fresh = self.engine.open_session("observer", {"run.read"}, authorization_version=2)
        hidden = self.request("query.read", cursor, session=fresh)
        self.assertEqual(hidden["error"]["code"], "COLLECTION_NOT_FOUND")

    def test_close_and_expiry_do_not_restart_a_query(self):
        self.publish(self.run_id, ("first", "sent"), ("second", "uncertain"))
        snapshot = self.snapshot()
        query = self.query(snapshot, pageSize=1)
        first = self.page(query)
        cursor = query | {"cursor": first["nextCursor"]}
        self.success(
            "query.close", {"snapshotId": first["querySnapshot"]["snapshotId"]}, session=self.reader
        )
        closed = self.request("query.read", cursor, session=self.reader)
        self.assertEqual(closed["error"]["code"], "CURSOR_EXPIRED")
        self.elapsed[0] += 50
        self.now[0] += 50
        second = self.page(query)
        self.assertEqual(
            second["querySnapshot"]["expiresAt"], snapshot["effectsQuery"]["expiresAt"]
        )
        self.elapsed[0] += 10
        self.now[0] += 10
        expired = self.request(
            "query.read", query | {"cursor": second["nextCursor"]}, session=self.reader
        )
        self.assertEqual(expired["error"]["code"], "CURSOR_EXPIRED")
