"""Exercise local draft writes, recovery and discard through the document boundary."""

import errno
import hashlib
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stdout
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from examples.engine.draft import save as save_example

from deskweave.adapters.assets import Assets
from deskweave.adapters.workspace import Workspace
from deskweave.contracts import method_schema, validate
from deskweave.engine import draft_records
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps, loads
from tests.engine import test_assets
from tests.engine.test_service import EngineCase, workflow


def edit(document, text, version=1, expected=None, *, model=None, model_version=None):
    return {
        "workflowId": "hello",
        "editorId": document.editor_id,
        "editVersion": version,
        "expectedEditVersion": expected,
        "baseRevision": None,
        "source": {"kind": "inline", "text": text},
        "lastValidModel": {"kind": "inline", "value": model} if model is not None else None,
        "modelEditVersion": model_version,
    }


def sqlite_failure(code):
    error = sqlite3.OperationalError("合成 SQLite 故障")
    error.sqlite_errorcode = code
    return error


def write_failure(reply):
    validate("urn:deskweave:message:1", reply)
    if reply["ok"] or reply["error"]["retry"] != "never":
        raise AssertionError(reply)
    details = reply["error"]["details"]["draftWrite"]
    validate("urn:deskweave:draft:1#/$defs/writeFailureDetails", details)
    return details


def read_observation(event):
    if event["kind"] != "receipt":
        raise AssertionError(event)
    value = event["observation"]
    validate("urn:deskweave:draft:1#/$defs/receiptObservation", value)
    return value


@contextmanager
def commit_failure(workspace, *, after, error):
    original = workspace._begin_or_commit

    def begin_or_commit(connection, limits, check_wait, *, commit, before_commit=None):
        if commit and before_commit is not None and not after:
            before_commit()
            raise error
        original(connection, limits, check_wait, commit=commit, before_commit=before_commit)
        if commit and before_commit is not None:
            raise error

    with patch.object(workspace, "_begin_or_commit", side_effect=begin_or_commit):
        yield


def upload(document, role, data):
    key = document.begin(role, len(data), hashlib.sha256(data).hexdigest())
    for start in range(0, len(data), 524_288):
        document.write(key, start, data[start : start + 524_288])
    return document.seal(key)


class DraftTests(EngineCase):
    asset = test_assets.AssetsTests.asset

    def setUp(self):
        super().setUp()
        self.editor = self.connect()
        definition = workflow()
        self.model = {
            "source": dumps(definition).decode(),
            "definition": definition,
            "dependencies": {},
        }

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def connect(self, owner="local-studio", version=1):
        return self.engine.open_session(
            owner,
            {"workflow.read", "workflow.write", "asset.read", "asset.write"},
            local=True,
            authorization_version=version,
            capabilities={"contentRefsV1"},
        )

    def call(self, document, method, params, key=None, *, error=None):
        reply = document.call(method, params, request_id=key or uuid4().hex)
        validate("urn:deskweave:message:1", reply)
        if error is not None:
            self.assertFalse(reply["ok"], reply)
            self.assertEqual(reply["error"]["code"], error, reply)
            return
        self.assertTrue(reply["ok"], reply)
        validate(method_schema(method, "result"), reply["result"])
        return reply["result"]

    def page(self, document, editor=None, cursor=None):
        return self.call(
            document,
            "draft.read",
            {"workflowId": "hello", "editorId": editor, "cursor": cursor, "pageSize": 1},
        )

    def test_reopen_preserves_unfinished_text_and_the_last_valid_model_separately(self):
        text = '{\r\n  "name": "未完成的编辑🧵'
        with self.engine.open_document(self.editor, "hello") as document:
            identity = document.editor_id
            first = edit(document, self.model["source"], model=self.model, model_version=1)
            self.assertEqual(self.call(document, "draft.write", first)["validationState"], "valid")
            self.call(document, "draft.write", edit(document, text, 2, 1), error="INVALID_ARGUMENT")
            later = edit(document, text, 3, 1, model=self.model, model_version=1)
            result = self.call(document, "draft.write", later, "last")
            self.assertEqual(result["validationState"], "invalid")
            self.assertGreater(result["diagnosticCount"], 0)

        self.engine.close()
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.editor = self.connect()
        with self.engine.open_document(self.editor, "hello", editor_id=identity) as restored:
            status = self.call(restored, "request.status", {"requestId": "last"})
            self.assertEqual((status["state"], status["result"]["editVersion"]), ("finished", 3))
            (item,) = self.page(restored, identity)["items"]
            self.assertEqual((item["editVersion"], item["modelEditVersion"]), (3, 1))
            self.assertEqual(restored.read(item["sourceResource"]["resourceId"]), text.encode())
            self.assertEqual(
                loads(restored.read(item["lastValidModelResource"]["resourceId"])), self.model
            )
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM revision").fetchone()[0], 0)

    def test_sqlite_contention_reports_the_cause_and_preserves_the_draft(self):
        source = self.model["source"] + "\r\n"
        model = self.model | {"source": source}
        with self.engine.open_document(self.editor, "hello") as document:
            saved = self.call(
                document,
                "draft.write",
                edit(document, source, model=model, model_version=1),
                "draft-original",
            )
            pending = edit(document, '{"name":"未完成的编辑🧵', 2, 1, model=model, model_version=1)
            with closing(sqlite3.connect(self.directory / "data/workspace.db", timeout=0)) as db:
                db.execute("BEGIN IMMEDIATE")
                recovered = self.call(
                    document,
                    "draft.write",
                    edit(document, source, model=model, model_version=1),
                    "draft-original",
                )
                self.assertEqual(recovered, saved)
                reply = document.call("draft.write", pending, request_id="draft-busy")
            observed = write_failure(reply)
            self.assertEqual(reply["error"]["code"], "STORAGE_UNAVAILABLE")
            self.assertEqual(
                (
                    observed["phase"],
                    observed["writeEvidence"],
                    observed["receiptCheck"],
                    observed["receiptAction"],
                    observed["failureCause"],
                ),
                ("firstRead", "writeNotEntered", "absent", "none", "sqliteBusy"),
            )
            self.assertEqual(observed["failureNative"]["sqliteCode"] & 0xFF, sqlite3.SQLITE_BUSY)
            self.assertIn("未提交", reply["error"]["message"])
            original = self.call(document, "request.status", {"requestId": "draft-original"})
            self.assertEqual((original["state"], original["result"]), ("finished", saved))
            blocked = self.call(document, "request.status", {"requestId": "draft-busy"})
            self.assertEqual((blocked["state"], blocked["result"]), ("notReceived", None))
            (item,) = self.page(document, document.editor_id)["items"]
            self.assertEqual((item["editVersion"], item["modelEditVersion"]), (1, 1))
            self.assertEqual(document.read(item["sourceResource"]["resourceId"]), source.encode())
            self.assertEqual(
                loads(document.read(item["lastValidModelResource"]["resourceId"])), model
            )

    def test_a_delayed_write_and_a_replayed_receipt_do_not_replace_a_newer_edit(self):
        with self.engine.open_document(self.editor, "hello") as document:
            first = edit(document, "{")
            self.call(document, "draft.write", first, "one")
            self.call(document, "draft.write", edit(document, "{{", 2, 1))
            replay = self.call(document, "draft.write", first, "one")
            self.assertEqual(replay["editVersion"], 1)
            late = edit(document, "{{{", 3, 1)
            self.call(document, "draft.write", late, "one", error="REQUEST_CONFLICT")
            self.call(document, "draft.write", late, error="REVISION_CONFLICT")
            (item,) = self.page(document, document.editor_id)["items"]
            self.assertEqual(item["editVersion"], 2)
            self.assertEqual(document.read(item["sourceResource"]["resourceId"]), b"{{")

    def test_draft_publication_reports_known_storage_failures(self):
        cases = (
            (errno.ENOSPC, "空间不足"),
            (errno.EACCES, "写入权限"),
            (errno.EPERM, "写入权限"),
            (errno.EROFS, "只读"),
            (errno.EIO, "I/O 错误"),
            (errno.EINVAL, f"发生 OSError（errno={errno.EINVAL}）"),
            (None, "发生 OSError。"),
        )
        with self.engine.open_document(self.editor, "hello") as document:
            initial = self.call(document, "draft.write", edit(document, "{"), "initial")
            source = '{"name":'
            later = edit(document, source, 2, 1)
            for number, message in cases:
                with self.subTest(errno=number):
                    failure = (
                        OSError(number, "hidden native message")
                        if number is not None
                        else OSError("hidden native message")
                    )
                    with patch.object(
                        self.workspace, "_atomic_write", side_effect=failure
                    ) as write:
                        reply = document.call("draft.write", later, request_id="later")
                    write.assert_called_once()
                    self.assertEqual(write.call_args.args[1], source.encode())
                    self.assertEqual(reply["error"]["code"], "STORAGE_UNAVAILABLE")
                    observed = write_failure(reply)
                    self.assertEqual(
                        (observed["phase"], observed["writeEvidence"], observed["receiptCheck"]),
                        ("sourceObject", "writeNotEntered", "absent"),
                    )
                    self.assertEqual(observed["failurePhase"], "sourceObject")
                    self.assertEqual(
                        observed["failureNative"],
                        {"errno": number} if number is not None else {"category": "OSError"},
                    )
                    text = reply["error"]["message"]
                    self.assertIn("准备原文对象", text)
                    self.assertIn(message, text)
                    if number is not None:
                        self.assertIn(f"errno={number}", text)
                    self.assertNotIn("hidden native message", text)

            confirmed = self.call(document, "request.status", {"requestId": "initial"})
            self.assertEqual((confirmed["state"], confirmed["result"]), ("finished", initial))
            pending = self.call(document, "request.status", {"requestId": "later"})
            self.assertEqual((pending["state"], pending["result"]), ("notReceived", None))
            (saved,) = self.page(document, document.editor_id)["items"]
            self.assertEqual(saved["editVersion"], 1)
            self.assertEqual(document.read(saved["sourceResource"]["resourceId"]), b"{")
            accepted = self.call(document, "draft.write", later, "later")
            self.assertEqual(accepted["editVersion"], 2)

    def test_draft_publication_failure_preserves_request_deadline(self):
        def full(_path, _data):
            self.elapsed[0] += 1.0
            raise OSError(errno.ENOSPC, "write error")

        with (
            self.engine.open_document(self.editor, "hello") as document,
            patch.object(self.workspace, "_atomic_write", side_effect=full),
        ):
            reply = document.call(
                "draft.write", edit(document, "{"), request_id="late", deadline_ms=1000
            )
        self.assertEqual(reply["error"]["code"], "DEADLINE_EXCEEDED")
        details = write_failure(reply)
        self.assertEqual(details["phase"], "sourceObject")
        self.assertEqual(details["receiptCheck"], "absent")
        self.assertEqual(details["failureCause"], "noSpace")
        self.assertEqual(details["stopCause"], "deadlineStopped")
        self.assertEqual(details["failureNative"]["errno"], errno.ENOSPC)
        self.assertIn(f"errno={errno.ENOSPC}", reply["error"]["message"])
        self.assertIn("原草稿保存请求达到处理期限", reply["error"]["message"])

    def test_draft_admission_storage_failure_keeps_its_actual_cause(self):
        with self.engine.open_document(self.editor, "hello") as document:
            params = edit(document, "{")
            for failure, cause, native in (
                (OSError(errno.EIO, "synthetic"), "ioError", {"errno": errno.EIO}),
                (
                    sqlite_failure(sqlite3.SQLITE_LOCKED),
                    "sqliteLocked",
                    {"sqliteCode": sqlite3.SQLITE_LOCKED},
                ),
            ):
                with (
                    self.subTest(cause=cause),
                    patch.object(self.workspace, "require_independent", side_effect=failure),
                    patch.object(self.workspace, "_draft_receipt") as read,
                    patch.object(draft_records, "_store") as body,
                ):
                    events = list(document.save_draft(params, request_id="admission"))
                self.assertEqual(len(events), 1)
                details = write_failure(events[0]["reply"])
                self.assertEqual(
                    details,
                    {
                        "phase": "admission",
                        "writeEvidence": "writeNotEntered",
                        "receiptCheck": "admissionStopped",
                        "receiptAction": "none",
                        "failureCause": cause,
                        "failureNative": native,
                    },
                )
                read.assert_not_called()
                body.assert_not_called()

    def test_draft_scope_exit_can_admit_a_real_receipt_read(self):
        with self.engine.open_document(self.editor, "hello") as document:
            operation = document._operation

            @contextmanager
            def late_error(**options):
                with operation(**options):
                    yield
                if options.get("writing"):
                    raise OSError(errno.EIO, "synthetic completion error")

            with (
                patch.object(document, "_operation", side_effect=late_error),
                patch.object(draft_records, "_store", wraps=draft_records._store) as body,
                patch.object(
                    self.workspace, "_draft_receipt", wraps=self.workspace._draft_receipt
                ) as read,
            ):
                events = document.save_draft(edit(document, "{"), request_id="scope-exit")
                details = write_failure(next(events)["reply"])
                self.assertEqual(details["writeEvidence"], "commitReturned")
                self.assertEqual(details["receiptCheck"], "writeBudgetClosed")
                self.assertEqual(details["receiptAction"], "verifyOriginal")
                self.assertEqual(details["failureCause"], "ioError")
                self.assertEqual(details["failureNative"], {"errno": errno.EIO})
                read.assert_not_called()
                recovered = read_observation(next(events))
                self.assertEqual(recovered["receiptCheck"], "matched")
                self.assertEqual(
                    recovered["message"], "独立原回执读取：原草稿回执匹配，确认原保存结果。"
                )
                self.assertEqual(recovered["snapshot"]["editVersion"], 1)
                body.assert_called_once()
                read.assert_called_once()
                self.assertEqual(list(events), [])
                self.assertFalse(self.engine.has_work)

    def test_draft_write_and_completion_messages_keep_separate_evidence(self):
        with self.engine.open_document(self.editor, "hello") as document:
            operation = document._operation

            @contextmanager
            def finish(**options):
                with operation(**options):
                    yield
                if options.get("writing"):
                    raise OSError(errno.EIO, "hidden completion error")

            with (
                patch.object(
                    self.workspace,
                    "_atomic_write",
                    side_effect=OSError(errno.EINVAL, "hidden write"),
                ),
                patch.object(document, "_operation", side_effect=finish),
                patch.object(self.workspace, "_draft_receipt") as read,
            ):
                reply = document.call("draft.write", edit(document, "{"), request_id="two-phases")
            details = write_failure(reply)
            self.assertEqual(details["failurePhase"], "sourceObject")
            self.assertEqual(details["failureNative"], {"errno": errno.EINVAL})
            self.assertEqual(details["completionPhase"], "writeScopeExit")
            self.assertEqual(details["completionNative"], {"errno": errno.EIO})
            self.assertEqual(details["receiptCheck"], "absent")
            self.assertEqual(details["receiptAction"], "none")
            message = reply["error"]["message"]
            self.assertIn(f"准备原文对象：发生 OSError（errno={errno.EINVAL}）", message)
            self.assertIn(
                f"原保存调用收尾：存储出现 I/O 错误；OSError（errno={errno.EIO}）", message
            )
            self.assertNotIn("hidden", message)
            read.assert_not_called()

    def test_draft_native_authorization_review_failure_stops_receipt_delivery(self):
        with self.engine.open_document(self.editor, "hello") as document:
            operation, real_check = document._operation, document._check
            cases = (
                (False, OSError(errno.EACCES, "hidden review"), {"errno": errno.EACCES}),
                (True, sqlite3.OperationalError("hidden review"), {"category": "sqlite3.Error"}),
            )
            for version, (completion_error, failure, native) in enumerate(cases, 1):
                finished = [False]

                @contextmanager
                def finish(completion_error=completion_error, finished=finished, **options):
                    with operation(**options):
                        yield
                    if options.get("writing"):
                        finished[0] = True
                        if completion_error:
                            raise OSError(errno.ENOSPC, "hidden completion")

                def review(failure=failure, finished=finished):
                    if finished[0]:
                        raise failure
                    real_check()

                with (
                    self.subTest(completion_error=completion_error),
                    patch.object(document, "_operation", side_effect=finish),
                    patch.object(document, "_check", side_effect=review),
                    patch.object(self.workspace, "_draft_receipt") as read,
                    patch.object(draft_records, "_store", wraps=draft_records._store) as body,
                ):
                    before = set(document._handles)
                    events = list(
                        document.save_draft(
                            edit(document, "{" * version, version, version - 1 or None),
                            request_id=f"review-{version}",
                        )
                    )
                    self.assertEqual(len(events), 1)
                    reply = events[0]["reply"]
                    self.assertEqual(reply["error"]["code"], "STORAGE_UNAVAILABLE")
                    self.assertEqual(
                        write_failure(reply),
                        {
                            "phase": "authorizationReview",
                            "receiptCheck": "authorizationReviewStopped",
                            "receiptAction": "none",
                            "reviewNative": native,
                        },
                    )
                    message = reply["error"]["message"]
                    self.assertIn("原草稿保存的文档授权复核调用发生", message)
                    if completion_error:
                        self.assertIn("sqlite3.Error", message)
                        self.assertNotIn(f"errno={errno.ENOSPC}", message)
                        self.assertNotIn("sqliteCode=", message)
                    else:
                        self.assertIn(f"errno={errno.EACCES}", message)
                    self.assertNotIn("hidden", message)
                    self.assertEqual(set(document._handles), before)
                    read.assert_not_called()
                    body.assert_called_once()
                    self.assertFalse(self.engine.has_work)
                (current,) = self.page(document, document.editor_id)["items"]
                self.assertEqual(current["editVersion"], version)

    def test_independent_read_authorization_review_failure_withholds_snapshot(self):
        with self.engine.open_document(self.editor, "hello") as document:
            operation, real_check = document._operation, document._check
            completed_read = [False]

            @contextmanager
            def finish(**options):
                with operation(**options):
                    yield
                if not options.get("writing"):
                    completed_read[0] = True

            def review():
                if completed_read[0]:
                    raise OSError(errno.EACCES, "hidden independent review")
                real_check()

            with (
                commit_failure(
                    self.workspace, after=True, error=sqlite_failure(sqlite3.SQLITE_IOERR)
                ),
                patch(
                    "deskweave.engine.draft_receipts.find_receipt",
                    side_effect=sqlite_failure(sqlite3.SQLITE_PROTOCOL),
                ),
                patch.object(document, "_operation", side_effect=finish),
                patch.object(document, "_check", side_effect=review),
                patch.object(
                    self.workspace, "_draft_receipt", wraps=self.workspace._draft_receipt
                ) as read,
            ):
                events = document.save_draft(edit(document, "{"), request_id="review-read")
                initial = write_failure(next(events)["reply"])
                self.assertEqual(initial["receiptAction"], "verifyOriginal")
                self.assertEqual(initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_PROTOCOL})
                observed = read_observation(next(events))
                self.assertEqual(
                    observed,
                    {
                        "requestId": "review-read",
                        "receiptCheck": "authorizationReviewStopped",
                        "snapshot": None,
                        "nativeError": {"errno": errno.EACCES},
                        "message": (
                            "独立原回执读取的文档授权复核调用发生 "
                            f"OSError（errno={errno.EACCES}）。"
                        ),
                    },
                )
                self.assertEqual(initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_PROTOCOL})
                read.assert_called_once()
                self.assertFalse(self.engine.has_work)
                self.assertEqual(list(events), [])

    def test_example_displays_only_the_independent_reads_actual_error(self):
        with self.engine.open_document(self.editor, "hello") as document:
            code = sqlite3.SQLITE_CANTOPEN_FULLPATH
            cases = (
                (
                    sqlite_failure(code),
                    f"独立原回执读取：发生 sqlite3.Error（sqliteCode={code}）。",
                ),
                (
                    sqlite3.OperationalError("hidden independent read"),
                    "独立原回执读取：发生 sqlite3.Error。",
                ),
                (
                    DeskWeaveError("STORAGE_UNAVAILABLE", "hidden service error"),
                    "独立原回执读取：回执读取调用返回 STORAGE_UNAVAILABLE。",
                ),
            )
            for version, (failure, expected) in enumerate(cases, 1):
                output = StringIO()
                with (
                    self.subTest(version=version),
                    commit_failure(
                        self.workspace,
                        after=True,
                        error=sqlite_failure(sqlite3.SQLITE_IOERR_WRITE),
                    ),
                    patch(
                        "deskweave.engine.draft_receipts.find_receipt",
                        side_effect=sqlite_failure(sqlite3.SQLITE_PROTOCOL),
                    ),
                    patch.object(self.workspace, "_draft_receipt", side_effect=failure) as read,
                    patch.object(draft_records, "_store", wraps=draft_records._store) as body,
                    redirect_stdout(output),
                ):
                    confirmed = save_example(
                        document, edit(document, "{" * version, version, version - 1 or None)
                    )
                self.assertIsNone(confirmed)
                first, second = output.getvalue().splitlines()
                self.assertIn(f"sqliteCode={sqlite3.SQLITE_IOERR_WRITE}", first)
                self.assertIn(f"sqliteCode={sqlite3.SQLITE_PROTOCOL}", first)
                self.assertEqual(second, expected)
                self.assertNotIn(f"sqliteCode={sqlite3.SQLITE_IOERR_WRITE}", second)
                self.assertNotIn(f"sqliteCode={sqlite3.SQLITE_PROTOCOL}", second)
                self.assertNotIn("hidden", second)
                read.assert_called_once()
                body.assert_called_once()
                self.assertFalse(self.engine.has_work)
                (current,) = self.page(document, document.editor_id)["items"]
                self.assertEqual(current["editVersion"], version)

    def test_each_published_object_keeps_its_storage_phase(self):
        with self.engine.open_document(self.editor, "hello") as document:
            params = edit(document, self.model["source"], model=self.model, model_version=1)
            original = self.workspace._put_bytes
            for position, phase in enumerate(("modelObject", "sourceObject", "diagnosticsObject")):
                with self.subTest(phase=phase):
                    calls = []

                    def put(data, position=position, calls=calls):
                        calls.append(data)
                        if len(calls) == position + 1:
                            raise OSError(errno.ENOSPC, "synthetic publication failure")
                        return original(data)

                    with patch.object(self.workspace, "_put_bytes", side_effect=put):
                        reply = document.call("draft.write", params, request_id=phase)
                    details = write_failure(reply)
                    self.assertEqual(details["phase"], phase)
                    self.assertEqual(details["failureCause"], "noSpace")
                    self.assertEqual(details["receiptCheck"], "absent")
                    self.assertEqual(
                        self.call(document, "request.status", {"requestId": phase})["state"],
                        "notReceived",
                    )
            self.assertEqual(self.page(document, document.editor_id)["items"], [])

    def test_actual_commit_acknowledgement_returns_the_original_result(self):
        with self.engine.open_document(self.editor, "hello") as document:
            params = edit(document, "{")
            with (
                commit_failure(
                    self.workspace, after=True, error=sqlite_failure(sqlite3.SQLITE_IOERR)
                ),
                patch.object(draft_records, "_store", wraps=draft_records._store) as body,
            ):
                saved = self.call(document, "draft.write", params, "commit-ack")
            body.assert_called_once()
            recovered = self.call(document, "request.status", {"requestId": "commit-ack"})
            self.assertEqual(recovered["result"], saved)
            self.assertEqual(self.call(document, "draft.write", params, "commit-ack"), saved)

            with (
                commit_failure(
                    self.workspace, after=False, error=sqlite_failure(sqlite3.SQLITE_BUSY)
                ),
                patch.object(draft_records, "_store", wraps=draft_records._store) as body,
            ):
                refused = document.call(
                    "draft.write", edit(document, "{{", 2, 1), request_id="rollback"
                )
            body.assert_called_once()
            details = write_failure(refused)
            self.assertEqual(
                (
                    details["phase"],
                    details["writeEvidence"],
                    details["receiptCheck"],
                    details["receiptAction"],
                ),
                ("commit", "commitBoundaryReached", "absent", "none"),
            )
            self.assertEqual(
                self.call(document, "request.status", {"requestId": "rollback"})["state"],
                "notReceived",
            )
            current = self.page(document, document.editor_id)["items"][0]
            self.assertEqual(current["editVersion"], 1)
            self.assertEqual(document.read(current["sourceResource"]["resourceId"]), b"{")

    def test_embedded_host_consumes_one_independent_receipt_without_rewriting(self):
        self.engine.close()
        self.workspace = Workspace(self.directory)
        self.engine = Engine(
            self.workspace,
            clock=lambda: self.now[0],
            monotonic=lambda: self.elapsed[0],
            threaded=False,
        )
        host_thread = threading.get_ident()
        checked = []

        def revalidate():
            checked.append(threading.get_ident())
            self.assertEqual(threading.get_ident(), host_thread)

        self.editor = self.engine.open_session(
            "local-studio", {"workflow.read", "workflow.write"}, local=True, revalidate=revalidate
        )
        with self.engine.open_document(self.editor, "hello", revalidate=revalidate) as document:
            params = edit(document, "{")
            with (
                commit_failure(
                    self.workspace, after=True, error=sqlite_failure(sqlite3.SQLITE_IOERR)
                ),
                patch(
                    "deskweave.engine.draft_receipts.find_receipt",
                    side_effect=sqlite_failure(sqlite3.SQLITE_LOCKED),
                ) as confirmation,
                patch.object(draft_records, "_store", wraps=draft_records._store) as body,
                patch.object(
                    self.workspace, "_draft_receipt", wraps=self.workspace._draft_receipt
                ) as read,
            ):
                events = document.save_draft(params, request_id="lost-ack")
                write = next(events)
                self.assertEqual(write["kind"], "write")
                details = write_failure(write["reply"])
                self.assertEqual(
                    (
                        details["phase"],
                        details["writeEvidence"],
                        details["receiptCheck"],
                        details["receiptAction"],
                    ),
                    ("commit", "commitBoundaryReached", "sqliteLocked", "verifyOriginal"),
                )
                self.assertEqual(details["failureNative"]["sqliteCode"], sqlite3.SQLITE_IOERR)
                self.assertEqual(details["receiptNative"]["sqliteCode"], sqlite3.SQLITE_LOCKED)
                confirmation.assert_called_once()
                read.assert_not_called()
                body.assert_called_once()
                self.assertFalse(self.workspace._connection.in_transaction)
                self.assertIsNone(self.workspace._deadline)
                self.assertTrue(self.engine.has_work)
                self.assertFalse(self.engine.begin_idle_shutdown())
                checks_before = len(checked)
                recovered = read_observation(next(events))
                self.assertGreater(len(checked), checks_before)
                self.assertEqual(recovered["receiptCheck"], "matched")
                self.assertEqual(recovered["snapshot"]["editVersion"], 1)
                read.assert_called_once()
                body.assert_called_once()
                self.assertFalse(self.engine.has_work)
                self.assertEqual(list(events), [])
            status = self.call(document, "request.status", {"requestId": "lost-ack"})
            self.assertEqual(status["result"], recovered["snapshot"])
            old_handle = recovered["snapshot"]["sourceResource"]["resourceId"]
            with self.assertRaises(DeskWeaveError) as expired:
                document.read(old_handle)
            self.assertEqual(expired.exception.code, "RESOURCE_NOT_FOUND")
            current = self.page(document, document.editor_id)["items"][0]
            self.assertNotEqual(current["sourceResource"]["resourceId"], old_handle)
            self.assertEqual(document.read(current["sourceResource"]["resourceId"]), b"{")

    def test_embedded_host_observes_actual_receipt_lock_and_authoritative_miss(self):
        with (
            self.engine.open_document(self.editor, "hello") as document,
            patch.object(
                self.workspace, "_draft_receipt", wraps=self.workspace._draft_receipt
            ) as read,
            patch.object(draft_records, "_store", wraps=draft_records._store) as body,
        ):
            initial = edit(document, "{")
            database = self.directory / "data/workspace.db"
            with closing(sqlite3.connect(database, timeout=0)) as blocker:
                blocker.execute("BEGIN EXCLUSIVE")
                events = document.save_draft(initial, request_id="blocked")
                details = write_failure(next(events)["reply"])
                self.assertEqual(
                    (details["phase"], details["receiptCheck"], details["receiptAction"]),
                    ("firstRead", "sqliteBusy", "verifyOriginal"),
                )
                self.assertEqual(details["receiptNative"]["sqliteCode"] & 0xFF, sqlite3.SQLITE_BUSY)
                self.assertEqual(read.call_count, 1)
            observations = [read_observation(event) for event in events]
            self.assertEqual(len(observations), 1)
            self.assertEqual(observations[0]["receiptCheck"], "absent")
            self.assertIsNone(observations[0]["snapshot"])
            self.assertEqual(read.call_count, 2)
            body.assert_not_called()
            self.assertFalse(self.engine.has_work)

    def test_new_receipt_read_has_its_own_budget_after_saved_write_expires(self):
        original = self.workspace._begin_or_commit

        def finish_late(connection, limits, check_wait, *, commit, before_commit=None):
            original(connection, limits, check_wait, commit=commit, before_commit=before_commit)
            if commit and before_commit is not None:
                self.elapsed[0] += 1

        with (
            self.engine.open_document(self.editor, "hello") as document,
            patch.object(self.workspace, "_begin_or_commit", side_effect=finish_late),
            patch.object(draft_records, "_store", wraps=draft_records._store) as body,
        ):
            events = list(
                document.save_draft(edit(document, "{"), request_id="late-ack", deadline_ms=1000)
            )
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0]["reply"]["error"]["code"], "DEADLINE_EXCEEDED")
            details = write_failure(events[0]["reply"])
            self.assertEqual(details["writeEvidence"], "commitReturned")
            self.assertEqual(details["receiptCheck"], "deadlineStopped")
            self.assertEqual(details["receiptAction"], "verifyOriginal")
            recovered = read_observation(events[1])
            self.assertEqual(recovered["receiptCheck"], "matched")
            self.assertEqual(recovered["snapshot"]["editVersion"], 1)
            body.assert_called_once()

    def test_stopped_receipt_read_never_uses_wrong_thread_or_old_document(self):
        actual_thread = threading.get_ident()
        callbacks = []

        def revalidate():
            callbacks.append(threading.get_ident())
            self.assertEqual(threading.get_ident(), actual_thread)

        self.editor = self.engine.open_session(
            "local-studio", {"workflow.read", "workflow.write"}, local=True, revalidate=revalidate
        )
        with self.engine.open_document(self.editor, "hello", revalidate=revalidate) as doc:
            with (
                commit_failure(
                    self.workspace, after=True, error=sqlite_failure(sqlite3.SQLITE_IOERR)
                ),
                patch(
                    "deskweave.engine.draft_receipts.find_receipt",
                    side_effect=sqlite_failure(sqlite3.SQLITE_LOCKED),
                ),
                patch.object(
                    self.workspace, "_draft_receipt", wraps=self.workspace._draft_receipt
                ) as read,
            ):
                events = doc.save_draft(edit(doc, "{"), request_id="wrong-thread")
                self.assertEqual(
                    write_failure(next(events)["reply"])["receiptAction"], "verifyOriginal"
                )
                count = len(callbacks)
                with ThreadPoolExecutor(max_workers=1) as executor:
                    stopped = read_observation(executor.submit(next, events).result(timeout=5))
                self.assertEqual(stopped["receiptCheck"], "hostThreadMismatch")
                self.assertNotIn("nativeError", stopped)
                self.assertEqual(len(callbacks), count)
                read.assert_not_called()
                events.close()
            identity = doc.editor_id
            with (
                commit_failure(
                    self.workspace, after=True, error=sqlite_failure(sqlite3.SQLITE_IOERR)
                ),
                patch(
                    "deskweave.engine.draft_receipts.find_receipt",
                    side_effect=sqlite_failure(sqlite3.SQLITE_LOCKED),
                ),
                patch.object(
                    self.workspace, "_draft_receipt", wraps=self.workspace._draft_receipt
                ) as read,
            ):
                events = doc.save_draft(edit(doc, "{{", 2, 1), request_id="closed")
                initial = write_failure(next(events)["reply"])
                self.assertEqual(initial["receiptAction"], "verifyOriginal")
                self.assertEqual(initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_LOCKED})
                doc.close()
                stopped = read_observation(next(events))
                self.assertEqual(
                    stopped,
                    {
                        "requestId": "closed",
                        "receiptCheck": "documentClosed",
                        "snapshot": None,
                        "message": "独立原回执读取：原文档已关闭。",
                    },
                )
                self.assertEqual(initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_LOCKED})
                read.assert_not_called()
                self.assertFalse(self.engine.has_work)
        with self.engine.open_document(
            self.editor, "hello", editor_id=identity, read_only=True
        ) as reopened:
            status = self.call(reopened, "request.status", {"requestId": "closed"})
            self.assertEqual((status["state"], status["result"]["editVersion"]), ("finished", 2))
        with self.assertRaises(DeskWeaveError):
            self.engine.open_document(self.connect(version=2), "hello", editor_id=identity)

    def test_abandoned_or_expired_receipt_read_releases_admission(self):
        with self.engine.open_document(self.editor, "hello") as document:
            for mode, expected in (
                ("close", None),
                ("expire", "deadlineStopped"),
                ("revoke", "authorizationRevoked"),
            ):
                with (
                    self.subTest(mode=mode),
                    commit_failure(
                        self.workspace, after=True, error=sqlite_failure(sqlite3.SQLITE_IOERR)
                    ),
                    patch(
                        "deskweave.engine.draft_receipts.find_receipt",
                        side_effect=sqlite_failure(sqlite3.SQLITE_LOCKED),
                    ),
                    patch.object(
                        self.workspace, "_draft_receipt", wraps=self.workspace._draft_receipt
                    ) as read,
                ):
                    version = {"close": 1, "expire": 2, "revoke": 3}[mode]
                    events = document.save_draft(
                        edit(document, "{" * version, version, version - 1 or None),
                        request_id=mode,
                        receipt_deadline_ms=2000,
                    )
                    initial = write_failure(next(events)["reply"])
                    self.assertEqual(initial["receiptAction"], "verifyOriginal")
                    self.assertEqual(
                        initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_LOCKED}
                    )
                    self.assertTrue(self.engine.has_work)
                    if mode == "close":
                        events.close()
                    else:
                        if mode == "expire":
                            self.elapsed[0] += 2
                            self.assertFalse(self.engine.has_work)
                        else:
                            self.engine.revoke_client(self.editor.client_id)
                        stopped = read_observation(next(events))
                        self.assertEqual(
                            stopped,
                            {
                                "requestId": mode,
                                "receiptCheck": expected,
                                "snapshot": None,
                                "message": (
                                    "独立原回执读取：原回执读取达到请求期限。"
                                    if mode == "expire"
                                    else "独立原回执读取：原业务客户端授权已撤销。"
                                ),
                            },
                        )
                        self.assertEqual(
                            initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_LOCKED}
                        )
                        events.close()
                    read.assert_not_called()
                    self.assertFalse(self.engine.has_work)

    def test_low_level_advertises_only_the_actual_receipt_failure(self):
        with self.engine.open_document(self.editor, "hello") as doc:
            codes = (sqlite3.SQLITE_IOERR_READ, sqlite3.SQLITE_PROTOCOL, None)
            for version, read_code in enumerate(codes, 1):
                with (
                    self.subTest(read_code=read_code),
                    commit_failure(
                        self.workspace, after=True, error=sqlite_failure(sqlite3.SQLITE_IOERR)
                    ),
                    patch(
                        "deskweave.engine.draft_receipts.find_receipt",
                        side_effect=(
                            sqlite_failure(read_code)
                            if read_code is not None
                            else sqlite3.OperationalError("hidden receipt exception")
                        ),
                    ),
                ):
                    request_id = f"receipt-{version}"
                    reply = doc.call(
                        "draft.write",
                        edit(doc, "{" * version, version, version - 1 or None),
                        request_id=request_id,
                    )
                    details = write_failure(reply)
                    expected = (
                        "ioError" if read_code == sqlite3.SQLITE_IOERR_READ else "storageReadError"
                    )
                    self.assertEqual(details["receiptCheck"], expected)
                    self.assertEqual(
                        details["receiptNative"],
                        {"sqliteCode": read_code}
                        if read_code is not None
                        else {"category": "sqlite3.Error"},
                    )
                    message = reply["error"]["message"]
                    self.assertIn("提交草稿事务：存储出现 I/O 错误", message)
                    self.assertIn(f"sqliteCode={sqlite3.SQLITE_IOERR}", message)
                    self.assertIn("原保存调用内回执核对：", message)
                    if read_code is not None:
                        self.assertIn(f"sqliteCode={read_code}", message)
                    else:
                        self.assertIn("原保存调用内回执核对：发生 sqlite3.Error。", message)
                    self.assertNotIn("hidden receipt exception", message)
                    self.assertNotIn("合成 SQLite 故障", message)
                    self.assertEqual(details["receiptAction"], "none")
                    self.assertFalse(self.engine.has_work)
                status = self.call(doc, "request.status", {"requestId": request_id})
                self.assertEqual(
                    (status["state"], status["result"]["editVersion"]), ("finished", version)
                )

    def test_receipt_read_stops_on_live_window_authorization_failure(self):
        permitted = [True]

        def revalidate():
            if not permitted[0]:
                raise DeskWeaveError("ACCESS_DENIED", "授权已结束。")

        with (
            self.engine.open_document(self.editor, "hello", revalidate=revalidate) as doc,
            commit_failure(self.workspace, after=True, error=sqlite_failure(sqlite3.SQLITE_IOERR)),
            patch(
                "deskweave.engine.draft_receipts.find_receipt",
                side_effect=sqlite_failure(sqlite3.SQLITE_LOCKED),
            ),
            patch.object(
                self.workspace, "_draft_receipt", wraps=self.workspace._draft_receipt
            ) as read,
        ):
            events = doc.save_draft(edit(doc, "{"), request_id="lost-window")
            self.assertEqual(
                write_failure(next(events)["reply"])["receiptAction"], "verifyOriginal"
            )
            permitted[0] = False
            observation = read_observation(next(events))
            self.assertEqual(
                observation,
                {
                    "requestId": "lost-window",
                    "receiptCheck": "authorizationStopped",
                    "snapshot": None,
                    "message": "独立原回执读取：当前文档授权核验拒绝本次读取。",
                },
            )
            read.assert_not_called()
            self.assertFalse(self.engine.has_work)

    def test_receipt_read_deadline_covers_engine_and_workspace_lock_wait(self):
        with self.engine.open_document(self.editor, "hello") as doc:
            for version, lock in enumerate((self.engine._mutex, self.workspace._mutex), 1):
                with (
                    self.subTest(version=version),
                    commit_failure(
                        self.workspace, after=True, error=sqlite_failure(sqlite3.SQLITE_IOERR)
                    ),
                    patch(
                        "deskweave.engine.draft_receipts.find_receipt",
                        side_effect=sqlite_failure(sqlite3.SQLITE_LOCKED),
                    ),
                    patch.object(
                        self.workspace, "_draft_receipt", wraps=self.workspace._draft_receipt
                    ) as read,
                ):
                    events = doc.save_draft(
                        edit(doc, "{" * version, version, version - 1 or None),
                        request_id=f"locked-{version}",
                        receipt_deadline_ms=1000,
                    )
                    initial = write_failure(next(events)["reply"])
                    self.assertEqual(initial["receiptAction"], "verifyOriginal")
                    self.assertEqual(
                        initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_LOCKED}
                    )
                    entered, held, release = threading.Event(), threading.Event(), threading.Event()

                    def pin(lock=lock, held=held, entered=entered, release=release):
                        with lock:
                            held.set()
                            entered.set()
                            release.wait(timeout=5)
                            held.clear()

                    with ThreadPoolExecutor(max_workers=1) as executor:
                        blocker = executor.submit(pin)
                        try:
                            self.assertTrue(entered.wait(timeout=2))
                            stopped = read_observation(next(events))
                            self.assertEqual(
                                stopped,
                                {
                                    "requestId": f"locked-{version}",
                                    "receiptCheck": "deadlineStopped",
                                    "snapshot": None,
                                    "message": "独立原回执读取：原回执读取达到请求期限。",
                                },
                            )
                            self.assertEqual(
                                initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_LOCKED}
                            )
                            self.assertTrue(held.is_set())
                            read.assert_not_called()
                        finally:
                            release.set()
                        blocker.result(timeout=5)
                    events.close()

    def test_engine_close_cancels_admitted_receipt_before_closing_storage(self):
        with (
            self.engine.open_document(self.editor, "hello") as doc,
            commit_failure(self.workspace, after=True, error=sqlite_failure(sqlite3.SQLITE_IOERR)),
            patch(
                "deskweave.engine.draft_receipts.find_receipt",
                side_effect=sqlite_failure(sqlite3.SQLITE_LOCKED),
            ),
            patch.object(
                self.workspace, "_draft_receipt", wraps=self.workspace._draft_receipt
            ) as read,
        ):
            events = doc.save_draft(edit(doc, "{"), request_id="shutdown")
            initial = write_failure(next(events)["reply"])
            self.assertEqual(initial["receiptAction"], "verifyOriginal")
            self.assertEqual(initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_LOCKED})
            self.engine.close()
            stopped = read_observation(next(events))
            self.assertEqual(
                stopped,
                {
                    "requestId": "shutdown",
                    "receiptCheck": "engineClosing",
                    "snapshot": None,
                    "message": "独立原回执读取：Engine 已进入关闭流程。",
                },
            )
            self.assertEqual(initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_LOCKED})
            read.assert_not_called()
            self.assertTrue(self.workspace.closed)
            self.assertFalse(self.engine.has_work)
            events.close()

    def test_receipt_read_preserves_the_callers_outer_transaction(self):
        with (
            self.engine.open_document(self.editor, "hello") as doc,
            commit_failure(self.workspace, after=True, error=sqlite_failure(sqlite3.SQLITE_IOERR)),
            patch(
                "deskweave.engine.draft_receipts.find_receipt",
                side_effect=sqlite_failure(sqlite3.SQLITE_LOCKED),
            ),
            patch.object(
                self.workspace, "_draft_receipt", wraps=self.workspace._draft_receipt
            ) as read,
        ):
            events = doc.save_draft(edit(doc, "{"), request_id="outer-scope")
            initial = write_failure(next(events)["reply"])
            self.assertEqual(initial["receiptAction"], "verifyOriginal")
            self.assertEqual(initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_LOCKED})
            with self.workspace.transaction() as db:
                self.assertTrue(db.in_transaction)
                self.assertEqual(
                    read_observation(next(events)),
                    {
                        "requestId": "outer-scope",
                        "receiptCheck": "callerScopeBlocked",
                        "snapshot": None,
                        "message": (
                            "独立原回执读取：调用者处于外层事务或请求预算，本次读取要求独立执行。"
                        ),
                    },
                )
                self.assertTrue(db.in_transaction)
                read.assert_not_called()
            self.assertEqual(initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_LOCKED})
            self.assertFalse(self.engine.has_work)
            events.close()

    def test_session_close_terminates_only_its_original_receipt_read(self):
        other = self.connect(owner="second-studio")
        with (
            self.engine.open_document(self.editor, "hello") as doc,
            self.engine.open_document(other, "hello") as independent,
            commit_failure(self.workspace, after=True, error=sqlite_failure(sqlite3.SQLITE_IOERR)),
            patch(
                "deskweave.engine.draft_receipts.find_receipt",
                side_effect=sqlite_failure(sqlite3.SQLITE_LOCKED),
            ),
            patch.object(
                self.workspace, "_draft_receipt", wraps=self.workspace._draft_receipt
            ) as read,
        ):
            events = doc.save_draft(edit(doc, "{"), request_id="session-close")
            live = independent.save_draft(edit(independent, "["), request_id="independent")
            initial = write_failure(next(events)["reply"])
            remaining = write_failure(next(live)["reply"])
            self.assertEqual(initial["receiptAction"], "verifyOriginal")
            self.assertEqual(remaining["receiptAction"], "verifyOriginal")
            self.assertEqual(initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_LOCKED})
            self.engine.close_session(self.editor.id)
            self.assertEqual(
                read_observation(next(events)),
                {
                    "requestId": "session-close",
                    "receiptCheck": "sessionClosed",
                    "snapshot": None,
                    "message": "独立原回执读取：原业务会话已关闭。",
                },
            )
            self.assertEqual(initial["receiptNative"], {"sqliteCode": sqlite3.SQLITE_LOCKED})
            read.assert_not_called()
            self.assertTrue(self.engine.has_work)
            recovered = read_observation(next(live))
            self.assertEqual(recovered["receiptCheck"], "matched")
            self.assertEqual(recovered["snapshot"]["editorId"], independent.editor_id)
            read.assert_called_once()
            self.assertFalse(self.engine.has_work)
            events.close()
            live.close()

    def test_separate_editors_share_discovery_but_not_write_access(self):
        with (
            self.engine.open_document(self.editor, "hello") as left,
            self.engine.open_document(self.editor, "hello") as right,
        ):
            self.assertNotEqual(left.editor_id, right.editor_id)
            self.call(left, "draft.write", edit(left, "["))
            self.call(right, "draft.write", edit(right, "{"))
            with self.assertRaises(DeskWeaveError) as busy:
                self.engine.open_document(self.editor, "hello", editor_id=left.editor_id)
            self.assertEqual(busy.exception.code, "WORKSPACE_BUSY")
            self.call(right, "draft.write", edit(left, "late", 2, 1), error="RESOURCE_DENIED")
            first = self.page(left)
            self.assertIsNotNone(first["nextCursor"])
            second = self.page(left, cursor=first["nextCursor"])
            self.assertIsNone(second["nextCursor"])
            items = first["items"] + second["items"]
            self.assertEqual(
                {item["editorId"] for item in items}, {left.editor_id, right.editor_id}
            )
            self.assertEqual([item["editVersion"] for item in items], [1, 1])
        for outsider in (self.connect("other"), self.connect(version=2)):
            with self.assertRaises(DeskWeaveError) as denied:
                self.engine.open_document(outsider, "hello", editor_id=left.editor_id)
            self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
        with self.assertRaises(DeskWeaveError):
            self.engine.open_document(self.remote, "hello")

    def test_large_source_and_model_are_bound_to_their_document(self):
        source = b" " * 1_048_576 + self.model["source"].encode()
        with (
            self.engine.open_document(self.editor, "hello") as window,
            self.engine.open_document(self.editor, "hello") as other,
        ):
            args = edit(window, "", model_version=1)
            args["source"] = upload(window, "source", source)
            args["lastValidModel"] = upload(window, "model", dumps(self.model))
            self.call(
                other,
                "draft.write",
                {**args, "editorId": other.editor_id},
                error="CONTENT_REFERENCE_INVALID",
            )
            item = self.call(window, "draft.write", args)
            ref = item["sourceResource"]
            self.assertEqual(ref["length"], len(source))
            self.assertEqual(window.read(ref["resourceId"]), source)
            with self.assertRaises(DeskWeaveError):
                other.read(ref["resourceId"])
            public = self.request(
                "resource.read", {"resourceId": ref["resourceId"], "offset": 0, "length": 1}
            )
            self.assertEqual(public["error"]["code"], "RESOURCE_NOT_FOUND")

    def test_invalid_source_recovery_includes_the_full_diagnostics_resource(self):
        value = {**workflow(), **{f"extra-{n}": n for n in range(101)}}
        with self.engine.open_document(self.editor, "hello") as document:
            self.call(document, "draft.write", edit(document, dumps(value).decode()))
            (item,) = self.page(document, document.editor_id)["items"]
            self.assertEqual((item["validationState"], item["diagnosticCount"]), ("invalid", 101))
            self.assertIsNone(item["lastValidModelResource"])
            diagnostics = loads(document.read(item["diagnosticsResource"]["resourceId"]))
            self.assertEqual(len(diagnostics), 101)
            self.assertEqual(item["diagnostics"], diagnostics[:100])

    def test_read_rejects_non_array_stored_diagnostics(self):
        with self.engine.open_document(self.editor, "hello") as document:
            saved = self.call(
                document,
                "draft.write",
                edit(document, self.model["source"], model=self.model, model_version=1),
                "draft-original",
            )
            (item,) = self.page(document, document.editor_id)["items"]
            self.assertEqual((item["diagnosticCount"], item["diagnostics"]), (0, []))
            params = {
                "workflowId": "hello",
                "editorId": document.editor_id,
                "cursor": None,
                "pageSize": 1,
            }
            for stored in ({}, "not an array"):
                with self.subTest(stored=stored):
                    with self.workspace.transaction() as db:
                        identity = self.workspace._put_object(stored)
                        db.execute(
                            "UPDATE draft SET diagnostics_hash=? "
                            "WHERE workflow_id=? AND editor_id=?",
                            (identity, *document.key),
                        )
                    reply = document.call("draft.read", params, request_id=uuid4().hex)
                    validate("urn:deskweave:message:1", reply)
                    self.assertFalse(reply["ok"], reply)
                    self.assertEqual(
                        reply["error"],
                        {
                            "code": "STORAGE_CORRUPT",
                            "message": "已存草稿诊断内容不是数组，已停止读取。",
                            "retry": "never",
                        },
                    )
            status = self.call(document, "request.status", {"requestId": "draft-original"})
            self.assertEqual((status["state"], status["result"]), ("finished", saved))

    def test_discard_blocks_a_late_initial_write_and_a_reopen(self):
        with self.engine.open_document(self.editor, "hello") as document:
            identity = document.editor_id
            self.call(document, "draft.write", edit(document, "{"))
            discard = {"workflowId": "hello", "editorId": identity, "expectedEditVersion": 1}
            self.call(
                document,
                "draft.discard",
                {**discard, "expectedEditVersion": 2},
                error="REVISION_CONFLICT",
            )
            result = self.call(document, "draft.discard", discard)
            self.assertEqual((result["discarded"], result["editVersion"]), (True, 1))
            delayed = document.call("draft.write", edit(document, "old"), request_id="late")
            self.assertFalse(delayed["ok"], delayed)
        with self.assertRaises(DeskWeaveError) as denied:
            self.engine.open_document(self.editor, "hello", editor_id=identity)
        self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
        with self.engine.open_document(self.editor, "hello") as fresh:
            self.assertNotEqual(fresh.editor_id, identity)
            self.assertEqual(self.page(fresh)["items"], [])

    def test_restart_can_query_only_the_confirmed_discard_of_another_editor(self):
        with self.engine.open_document(self.editor, "hello") as document:
            identity = document.editor_id
            self.call(document, "draft.write", edit(document, "{"), "write-old")
            result = self.call(
                document,
                "draft.discard",
                {"workflowId": "hello", "editorId": identity, "expectedEditVersion": 1},
                "discard-old",
            )
            with self.assertRaises(DeskWeaveError):
                document.begin("source", 0, hashlib.sha256(b"").hexdigest())
        self.engine.close()
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.editor = self.connect()
        params = {"requestId": "discard-old"}
        with self.engine.open_document(self.editor, "hello") as recovery:
            status = self.call(recovery, "request.status", params)
            self.assertEqual(status["state"], "finished")
            self.assertEqual(status["result"], result)
            self.call(
                recovery, "request.status", {"requestId": "write-old"}, error="RESOURCE_DENIED"
            )
        for session, flow in ((self.connect(version=2), "hello"), (self.editor, "another")):
            with self.engine.open_document(session, flow) as other:
                self.call(other, "request.status", params, error="RESOURCE_DENIED")
        with self.assertRaises(DeskWeaveError):
            self.engine.open_document(self.editor, "hello", editor_id=identity)

    def test_successor_reads_the_original_receipt_after_committing_a_newer_edit(self):
        first_session = self.editor
        with self.engine.open_document(first_session, "hello") as first:
            editor_id = first.editor_id
            original = self.call(
                first,
                "draft.write",
                edit(first, self.model["source"], model=self.model, model_version=1),
                "first-edit",
            )
        self.engine.close_session(first_session.id)

        second_session = self.connect(first_session.client_id, first_session.authorization_version)
        self.assertNotEqual(second_session.id, first_session.id)
        text = '{\r\n  "name": "未完成的编辑🧵'
        with self.engine.open_document(second_session, "hello", editor_id=editor_id) as second:
            updated = self.call(
                second,
                "draft.write",
                edit(second, text, 2, 1, model=self.model, model_version=1),
                "second-edit",
            )
            self.assertEqual(updated["editVersion"], 2)

            status = self.call(second, "request.status", {"requestId": "first-edit"})
            self.assertEqual(
                status,
                {
                    "requestId": "first-edit",
                    "state": "finished",
                    "operationId": None,
                    "result": original,
                },
            )
            self.assertEqual(status["result"]["editVersion"], 1)
            self.call(
                second,
                "draft.write",
                edit(second, "{", 3, 1, model=self.model, model_version=1),
                "stale-edit",
                error="REVISION_CONFLICT",
            )

            (item,) = self.page(second, editor_id)["items"]
            self.assertEqual((item["editVersion"], item["modelEditVersion"]), (2, 1))
            self.assertEqual(second.read(item["sourceResource"]["resourceId"]), text.encode())
            self.assertEqual(
                loads(second.read(item["lastValidModelResource"]["resourceId"])), self.model
            )

    def test_only_fixed_child_references_can_be_recovered_and_scope_is_rechecked(self):
        child = workflow("child")
        revision = self.save(child)["revision"]
        binding = {"kind": "workflow", "workflowId": "child", "revision": revision}
        root = workflow()
        root["resources"] = {"child": {"kind": "workflow"}}
        model = {
            "source": dumps(root).decode(),
            "definition": root,
            "dependencies": {"child": {**binding, "definition": child, "dependencies": {}}},
        }
        with self.engine.open_document(self.editor, "hello") as doc:
            identity = doc.editor_id
            item = self.call(
                doc, "draft.write", edit(doc, model["source"], model=model, model_version=1)
            )
            ref = item["lastValidModelResource"]
            self.assertEqual(loads(doc.read(ref["resourceId"]))["dependencies"], {"child": binding})
            model["dependencies"] = {"child": binding}
            self.call(doc, "draft.write", edit(doc, "{", 2, 1, model=model, model_version=1))
        for rights in ({"workflow.write"}, {"workflow.write", "workflow.read"}):
            restricted = self.engine.open_session(
                "local-studio", rights, local=True, workflow_ids={"hello"}
            )
            with self.engine.open_document(restricted, "hello", editor_id=identity) as window:
                self.call(
                    window,
                    "draft.read",
                    {"workflowId": "hello", "editorId": identity, "cursor": None, "pageSize": 1},
                    error="ACCESS_DENIED",
                )

    def test_discovery_filters_denied_descendants_before_paging_and_hides_the_owner(self):
        self.assets = Assets(self.workspace)
        asset = self.asset()
        leaf_id = self.save(workflow("leaf"))["revision"]
        leaf = {"kind": "workflow", "workflowId": "leaf", "revision": leaf_id}
        child = workflow("child")
        child["resources"] = {"leaf": {"kind": "workflow"}}
        child_id = self.success(
            "workflow.save",
            {
                "workflowId": "child",
                "definition": child,
                "draftVersion": 1,
                "baseRevision": None,
                "dependencies": {"leaf": leaf},
            },
        )["revision"]

        root = workflow()
        root["resources"] = {"call": {"kind": "workflow"}, "line": {"kind": "trajectory"}}
        model = {
            "source": dumps(root).decode(),
            "definition": root,
            "dependencies": {
                "call": {"kind": "workflow", "workflowId": "child", "revision": child_id},
                "line": test_assets.AssetsTests.binding(asset),
            },
        }
        with self.engine.open_document(self.editor, "hello") as doc:
            hidden = doc.editor_id
            self.call(doc, "draft.write", edit(doc, model["source"], model=model, model_version=1))
        allowed = set()
        for raw in ("{", "["):
            with self.engine.open_document(self.editor, "hello") as doc:
                self.call(doc, "draft.write", edit(doc, raw))
                allowed.add(doc.editor_id)

        limited = self.engine.open_session(
            "local-studio", self.editor.permissions, local=True, workflow_ids={"hello", "child"}
        )
        with self.engine.open_document(limited, "hello", read_only=True) as recovery:
            first = self.page(recovery)
            self.assertIsNotNone(first["nextCursor"])
            last = self.page(recovery, cursor=first["nextCursor"])
            self.assertIsNone(last["nextCursor"])
            self.assertEqual({r["editorId"] for r in first["items"] + last["items"]}, allowed)
            self.call(
                recovery,
                "draft.read",
                {"workflowId": "hello", "editorId": hidden, "cursor": None, "pageSize": 1},
                error="ACCESS_DENIED",
            )
        query = {"assetVersion": asset["assetVersion"]}
        private = self.success("asset.references", query, session=limited)
        self.assertEqual((private["totalReferences"], private["hiddenReferences"]), (1, 1))
        self.assertEqual(private["references"], [])
        visible = self.success("asset.references", query)
        self.assertEqual(visible["references"][0]["ownerId"], hidden)
        denied = self.request(
            "asset.delete",
            {"assetId": "line", "expectedCurrentVersion": asset["assetVersion"]},
            session=limited,
        )
        self.assertEqual(denied["error"]["code"], "ASSET_REFERENCED")

    def test_draft_text_with_identical_bytes_survives_asset_reclamation(self):
        self.assets = Assets(self.workspace)
        item = self.asset()
        original = self.directory / "objects/sha256" / item["sha256"]
        text = original.read_text(encoding="utf-8")
        with self.engine.open_document(self.editor, "hello") as document:
            identity = document.editor_id
            self.call(document, "draft.write", edit(document, text))
        self.success(
            "asset.delete", {"assetId": "line", "expectedCurrentVersion": item["assetVersion"]}
        )
        self.engine.close()
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.editor = self.connect()
        with self.engine.open_document(self.editor, "hello", editor_id=identity) as document:
            (entry,) = self.page(document, identity)["items"]
            self.assertEqual(document.read(entry["sourceResource"]["resourceId"]), text.encode())
            self.call(
                document,
                "draft.discard",
                {"workflowId": "hello", "editorId": identity, "expectedEditVersion": 1},
            )
        self.engine.close()
        with Workspace(self.directory):
            self.assertFalse(original.exists())

    def test_an_old_version_in_the_retained_model_protects_the_entire_asset(self):
        self.assets = Assets(self.workspace)
        old = self.asset()
        head = self.asset(x=2, base=old["assetVersion"])
        definition = workflow()
        definition["resources"] = {"line": {"kind": "trajectory"}}
        model = {
            "definition": definition,
            "source": dumps(definition).decode(),
            "dependencies": {"line": test_assets.AssetsTests.binding(old)},
        }
        removal = {"assetId": "line", "expectedCurrentVersion": head["assetVersion"]}
        with self.engine.open_document(self.editor, "hello") as document:
            self.call(
                document,
                "draft.write",
                edit(document, model["source"], model=model, model_version=1),
            )
            self.call(
                document, "draft.write", edit(document, "{", 2, 1, model=model, model_version=1)
            )
            refs = self.success("asset.references", {"assetVersion": old["assetVersion"]})
            self.assertEqual(refs["totalReferences"], 1)
            self.assertEqual(
                self.request("asset.delete", removal)["error"]["code"], "ASSET_REFERENCED"
            )
            self.call(
                document,
                "draft.discard",
                {"workflowId": "hello", "editorId": document.editor_id, "expectedEditVersion": 2},
            )
        self.assertEqual(self.success("asset.delete", removal)["removedVersionCount"], 2)
