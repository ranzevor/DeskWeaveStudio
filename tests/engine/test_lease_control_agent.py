import sys
import time
from contextlib import ExitStack, contextmanager, suppress
from threading import Event
from unittest.mock import Mock, patch

from deskweave.domain.execution_control import compute_segment_payload_hash
from deskweave.engine.scheduler import EmergencyPreempted, Runtime
from deskweave.errors import DeskWeaveError
from deskweave.json import digest
from tests.engine import test_run_emergency_agent as emergency
from tests.engine.test_service import EngineCase


def control(snapshot):
    return {"runId": snapshot["runId"], "expectedControlVersion": snapshot["controlVersion"]}


@contextmanager
def dispatches(client):
    # Observe actual RPCs while allowing status queries and heartbeats to run independently.
    exchange = client._exchange_frame
    writes = []

    def observe(key, outgoing, **kwargs):
        method = outgoing.get("method")
        if method in {
            "lease.acquire",
            "lease.pause",
            "lease.resume",
            "lease.release",
            "segment.submit",
        }:
            writes.append((method, outgoing["params"]))
        return exchange(key, outgoing, **kwargs)

    with patch.object(client, "_exchange_frame", observe):
        yield writes


@contextmanager
def _idle_pause_failure_note(client, other):
    abort, close, process = client._abort, client.close, client._process
    first = {}
    phase = ("setup", time.monotonic())

    def mark(name):
        nonlocal phase
        phase = (name, time.monotonic())

    def category(error):
        if isinstance(error, DeskWeaveError):
            code = error.code
            safe = {
                "ACCESS_DENIED",
                "AUTHENTICATION_FAILED",
                "CANCELLED",
                "DEADLINE_EXCEEDED",
                "INTERNAL_ERROR",
                "INVALID_ARGUMENT",
                "RESOURCE_DENIED",
                "TRANSPORT_CLOSED",
                "TRANSPORT_TRUNCATED",
            }
            return code if type(code) is str and code in safe else "DeskWeaveError"
        if error is None:
            return "none"
        return "OSError" if isinstance(error, OSError) else "other"

    def remember(operation, error=None):
        with suppress(Exception):
            if not first and not client._stopping.is_set():
                name, since = phase
                entry = (operation, category(error), name, int((time.monotonic() - since) * 1000))
                first.setdefault("entry", entry)

    def observe_abort(error):
        remember("abort", error)
        return abort(error)

    def observe_close():
        remember("close")
        return close()

    with (
        patch.object(client, "_abort", observe_abort),
        patch.object(client, "close", observe_close),
    ):
        try:
            yield mark
        except DeskWeaveError as error:
            if phase[0] == "pause" and error.code == "TRANSPORT_CLOSED":
                with suppress(Exception):
                    phase_ms = int((time.monotonic() - phase[1]) * 1000)
                    stopping = client._stopping.is_set()
                    session_present = client.session is not None
                    fatal = category(getattr(client, "_fatal_error", None))
                    other_lost = other.connection_lost
                    process_state = "unavailable"
                    with suppress(OSError):
                        if process is not None:
                            code = process.poll()
                            process_state = "running" if code is None else f"exit:{code}"
                    error.add_note(
                        f"Idle pause: scope_first={first.get('entry', 'unobserved')}; "
                        f"pause_ms={phase_ms}; stopping={stopping}; "
                        f"session_present={session_present}; latched={fatal}; "
                        f"process={process_state}; other_lost={other_lost}"
                    )
            raise


def _drag_pause_guard_site(caller):
    code = caller.f_code
    if code is Runtime._command.__code__ and caller.f_back is not None:
        return {
            Runtime._tick.__code__: "initial-check",
            Runtime._finish_control.__code__: "worker-return-check",
        }.get(caller.f_back.f_code, "unobserved")
    return {
        "Runtime._commit.<locals>.check": "commit-check",
        "Runtime._apply_command.<locals>.authorize": "apply-authorization",
        "RunManager._control_pending.<locals>.retention": "retention-check",
    }.get(code.co_qualname, "unobserved")


@contextmanager
def _drag_pause_failure_note(case, drag_run):
    request = case.request
    api = case.engine.run_api
    control_request = api.control
    seen = failed = False
    site = None

    def observe_request(method, params, **kwargs):
        nonlocal seen, failed
        if (
            seen
            or method != "run.pause"
            or params.get("runId") != drag_run
            or kwargs.get("request_id") != "pause"
        ):
            return request(method, params, **kwargs)
        seen = True
        runtime = case.engine.runs.runtime
        check_ordinary = runtime._check_ordinary
        captured = {}

        def observe_ordinary(run_id):
            try:
                return check_ordinary(run_id)
            except EmergencyPreempted as error:
                if run_id == drag_run:
                    # _command catches this exception before the Future sees it.
                    with suppress(Exception):
                        captured[id(error)] = (error, _drag_pause_guard_site(sys._getframe(1)))
                raise

        def observe_control(*args, **options):
            future = control_request(*args, **options)
            result = future.result

            def observe_result(*args, **options):
                nonlocal site
                try:
                    return result(*args, **options)
                except EmergencyPreempted as error:
                    original, label = captured.get(id(error), (None, "unobserved"))
                    site = label if original is error else "unobserved"
                    raise

            scope.enter_context(patch.object(future, "result", observe_result))
            return future

        with ExitStack() as scope:
            scope.enter_context(patch.object(runtime, "_check_ordinary", observe_ordinary))
            scope.enter_context(patch.object(api, "control", observe_control))
            response = request(method, params, **kwargs)
        error = response.get("error") if type(response) is dict else None
        failed = type(error) is dict and (error.get("code"), error.get("retry")) == (
            "REVISION_CONFLICT",
            "never",
        )
        return response

    with patch.object(case, "request", observe_request):
        try:
            yield
        except AssertionError as failure:
            if failed and site is not None:
                failure.add_note(f"Drag pause: guard={site}; emergency/lease-hold=unobserved")
            raise


class LeaseControlAgentTests(EngineCase):
    setUpClass = emergency.RunEmergencyAgentTests.setUpClass
    make_engine = emergency.RunEmergencyAgentTests.make_engine
    _desktop = emergency.RunEmergencyAgentTests._desktop
    _wait_for_state = emergency.RunEmergencyAgentTests._wait_for_state
    _start_waiting_runs = emergency.RunEmergencyAgentTests._start_waiting_runs
    _hold = emergency.RunEmergencyAgentTests._hold

    def setUp(self):
        super().setUp()
        self.editor = self.engine.open_session(
            "runner",
            {"workflow.read", "workflow.write", "run.execute", "run.read", "run.control"},
            local=True,
        )
        self.controller = self.engine.open_session("controller", {"run.control"})

    def pause(self, client, lease, held):
        run = lease["runId"]
        before = self.success("run.snapshot", {"runId": run})
        params = control(before)
        receipt = self.success("run.pause", params, request_id="pause")
        paused = self._wait_for_state(run, "paused")
        self.assertGreater(paused["controlVersion"], before["controlVersion"])
        self.assertEqual(self.success("run.pause", params, request_id="pause"), receipt)
        status = client.lease_status(lease["leaseId"])
        self.assertEqual(status["state"], "paused")
        self.assertEqual(status["cleanup"], "succeeded" if held else "notRequired")
        checkpoint = status["pauseSnapshot"]
        for field in ("leaseId", "agentEpoch", "generation"):
            self.assertEqual(checkpoint[field], lease[field])
        self.assertEqual(checkpoint["heldInputs"], held)
        summary = paused["resume"]
        self.assertEqual(summary["availability"], "needsLocalConfirmation" if held else "ready")
        for field in ("pauseId", "agentEpoch", "heldInputs"):
            self.assertEqual(summary[field], checkpoint[field])
        return paused, checkpoint

    def stop(self, client, lease, current, cleanup):
        params = control(current)
        receipt = self.success("run.stop", params, request_id="stop")
        self.assertEqual(receipt["state"], "stopping")
        terminal = self._wait_for_state(lease["runId"], "cancelled")
        self.assertEqual(terminal["cleanup"], cleanup)
        self.assertEqual(self.success("run.stop", params, request_id="stop"), receipt)
        released = client.lease_status(lease["leaseId"])
        self.assertEqual(released["agentEpoch"], lease["agentEpoch"])
        self.assertGreater(released["generation"], lease["generation"])
        self.assertEqual(
            (released["state"], released["reason"], released["cleanup"]),
            ("released", "cancelled", cleanup),
        )
        self.assertIsNone(released["pauseSnapshot"])

    def check_heartbeats(self, client, lease):
        # The synthetic desktop uses a manual clock. Require successful wire replies
        # on both sides of the original TTL instead of inferring renewal from liveness.
        exchange = client._exchange_frame
        after_ttl = Event()
        renewals = []
        ttl = lease["expiresInMs"] / 1000
        boundary = time.monotonic() + ttl

        def observe(key, outgoing, **kwargs):
            start = time.monotonic()
            response = exchange(key, outgoing, **kwargs)
            if outgoing.get("method") == "lease.renew" and response["ok"]:
                renewals.append((start, response["result"]))
                if start >= boundary:
                    after_ttl.set()
            return response

        with patch.object(client, "_exchange_frame", observe):
            self.assertTrue(after_ttl.wait(ttl + 3), "暂停期间未收到跨租期的续租回执")
        self.assertLess(renewals[0][0], boundary)
        for _, renewed in renewals:
            for field in ("runId", "leaseId", "generation", "agentEpoch"):
                self.assertEqual(renewed[field], lease[field])

    def test_idle_pause_renews_and_resumes_the_same_lease_once(self):
        with (
            self._desktop() as (client, other),
            _idle_pause_failure_note(client, other) as mark,
        ):
            accepted, queued = self._start_waiting_runs()
            run = accepted["runId"]
            target = client.target_bind("test-grant-win-a")["targetToken"]
            lease = client.lease_acquire(run, [target])
            with dispatches(client) as writes:
                mark("pause")
                paused, checkpoint = self.pause(client, lease, [])
                mark("after-pause")
                self.assertIsNone(checkpoint["cursor"])
                self.check_heartbeats(client, lease)
                params = control(paused)
                stale = {**params, "expectedControlVersion": paused["controlVersion"] - 1}
                refused = self.request("run.resume", stale, session=self.controller)
                self.assertEqual(refused["error"]["code"], "REVISION_CONFLICT")
                self.assertEqual(client.lease_status(lease["leaseId"])["pauseSnapshot"], checkpoint)
                options = {"session": self.controller, "request_id": "resume"}
                result = self.success("run.resume", params, **options)
                self.assertEqual(result["state"], "running")
                self.assertEqual(self.success("run.resume", params, **options), result)
                active = client.lease_status(lease["leaseId"])
                self.assertEqual(active["state"], "active")
                self.assertIsNone(active["pauseSnapshot"])
                resumed = self._wait_for_state(run, "running")
                self.assertEqual(resumed["resume"]["availability"], "notPaused")
                self.stop(client, lease, resumed, "notRequired")
            self._wait_for_state(queued, "running")
            self.assertEqual(
                [method for method, _ in writes], ["lease.pause", "lease.resume", "lease.release"]
            )
            binding = {key: lease[key] for key in ("leaseId", "generation")}
            self.assertEqual(writes[0][1], binding)
            resume = writes[1][1]
            self.assertEqual({key: resume[key] for key in binding}, binding)
            self.assertEqual(resume["pauseId"], checkpoint["pauseId"])
            self.assertEqual(resume["resumeAttemptId"], active["lastResumeAttemptId"])
            self.assertNotIn("confirmationGrant", resume)
            self.assertEqual(writes[2][1], {**binding, "reason": "cancelled"})

    def confirm(self, paused, checkpoint):
        params = control(paused)
        required = self.request("run.resume", params, session=self.controller)
        self.assertEqual(required["error"]["code"], "LOCAL_CONFIRMATION_REQUIRED")
        plan = self.success("run.resume.prepare", params)
        self.assertIs(plan["requiresConfirmation"], True)
        if plan["pointerToRestore"] is not None:
            self.assertEqual(plan["pointerToRestore"], checkpoint["pointer"])
        expected = {
            "runId": paused["runId"],
            "controlVersion": paused["controlVersion"],
            "pauseId": checkpoint["pauseId"],
            "agentEpoch": checkpoint["agentEpoch"],
            "generation": checkpoint["generation"],
            "heldInputs": checkpoint["heldInputs"],
            "pointerToRestore": plan["pointerToRestore"],
            "restoreTargetToken": checkpoint["inputTargetToken"],
            "expiresAt": plan["expiresAt"],
        }
        self.assertEqual({key: plan[key] for key in expected}, expected)
        self.assertEqual(
            plan["planHash"], digest({**expected, "checkpointHash": checkpoint["checkpointHash"]})
        )
        review = Mock(return_value=True)
        grant = self.engine.confirm_run_resume(self.editor, plan, review)
        review.assert_called_once_with(plan)
        return plan, {**params, "resumePlanId": plan["planId"], "confirmationGrant": grant}

    def test_held_key_requires_the_confirming_host_and_restores_once(self):
        with self._desktop() as (client, _other):
            accepted, _ = self._start_waiting_runs()
            run = accepted["runId"]
            target, lease, operation, receipt = self._hold(client, run)
            with dispatches(client) as writes:
                paused, checkpoint = self.pause(
                    client, lease, [{"kind": "key", "key": "ShiftLeft"}]
                )
                self.assertIsNone(checkpoint["cursor"])
                self.assertEqual(checkpoint["inputTargetToken"], target)
                plan, confirmed = self.confirm(paused, checkpoint)
                denied = self.request("run.resume", confirmed, session=self.controller)
                self.assertEqual(denied["error"]["code"], "LOCAL_CONFIRMATION_REQUIRED")
                self.assertEqual(client.lease_status(lease["leaseId"])["pauseSnapshot"], checkpoint)
                result = self.success("run.resume", confirmed, request_id="resume")
                self.assertEqual(result["state"], "running")
                self.assertEqual(self.success("run.resume", confirmed, request_id="resume"), result)
                consumed = self.request("run.resume", confirmed)
                self.assertEqual(consumed["error"]["code"], "RESUME_PLAN_CONSUMED")
                active = client.lease_status(lease["leaseId"])
                self.assertEqual(active["state"], "active")
                self.stop(client, lease, result, "succeeded")
            self.assertEqual(
                [method for method, _ in writes], ["lease.pause", "lease.resume", "lease.release"]
            )
            resume = writes[1][1]
            self.assertEqual(resume["resumePlanHash"], plan["planHash"])
            self.assertEqual(resume["resumeAttemptId"], active["lastResumeAttemptId"])
            self.assertIn("confirmationGrant", resume)
            self.assertEqual(
                client.segment_status("hold", compute_segment_payload_hash(target, operation)),
                receipt,
            )

    def test_drag_plan_uses_the_actual_target_and_discard_keeps_the_run_paused(self):
        with self._desktop() as (client, _other):
            accepted, _ = self._start_waiting_runs()
            run = accepted["runId"]
            target = client.target_bind("test-grant-win-a")["targetToken"]
            lease = client.lease_acquire(run, [target])
            position = {"kind": "point", "space": "desktopPhysical", "x": 120, "y": 75}
            for name, action, params in (
                ("press", "pointer.button", {"button": "left", "state": "down"}),
                ("move", "pointer.move", {"position": position, "durationMs": 0}),
            ):
                operation = {
                    "id": name,
                    "title": "合成拖动",
                    "action": action,
                    "params": {"target": "main", **params},
                    "on": {},
                }
                sent = client.segment_submit(
                    lease["leaseId"], lease["generation"], name, target, operation
                )
                self.assertEqual(sent["state"], "sent")
            with dispatches(client) as writes:
                with _drag_pause_failure_note(self, run):
                    paused, checkpoint = self.pause(
                        client, lease, [{"kind": "button", "button": "left"}]
                    )
                self.assertIsNone(checkpoint["cursor"])
                self.assertEqual(checkpoint["inputTargetToken"], target)
                self.assertEqual(checkpoint["pointer"], {"x": 120, "y": 75})
                plan, confirmed = self.confirm(paused, checkpoint)
                discarded = self.success(
                    "run.resume.discard", {**control(paused), "planId": plan["planId"]}
                )
                self.assertIs(discarded["discarded"], True)
                self.assertEqual(discarded["state"], "cancelled")
                self.assertFalse(self.request("run.resume", confirmed)["ok"])
                current = self._wait_for_state(run, "paused")
                self.assertEqual(current["controlVersion"], paused["controlVersion"])
                self.assertEqual(client.lease_status(lease["leaseId"])["pauseSnapshot"], checkpoint)
                self.stop(client, lease, current, "notRequired")
            self.assertEqual([method for method, _ in writes], ["lease.pause", "lease.release"])

    def test_reconnecting_to_same_agent_cannot_revive_a_lost_pause(self):
        with self._desktop() as (client, other):
            accepted, queued = self._start_waiting_runs()
            run = accepted["runId"]
            _, lease, _, _ = self._hold(client, run)
            paused, checkpoint = self.pause(client, lease, [{"kind": "key", "key": "ShiftLeft"}])
            _, confirmed = self.confirm(paused, checkpoint)
            session = client.session
            client.close()
            terminal = self._wait_for_state(run, "interrupted")
            self._wait_for_state(queued, "running")
            fresh = self.engine.start_desktop_agent(
                client.local, client.installation, client.authority, idle_grace=0.1
            )
            self.assertEqual(fresh.epoch, other.epoch)
            self.assertNotEqual(fresh.session, session)
            with dispatches(fresh) as writes:
                self.assertFalse(self.request("run.resume", confirmed)["ok"])
                self.assertFalse(self.request("run.resume", control(terminal))["ok"])
                after = self._wait_for_state(run, "interrupted")
                self.assertEqual(after["controlVersion"], terminal["controlVersion"])
                old = fresh.lease_status(lease["leaseId"])
                self.assertEqual((old["state"], old["reason"]), ("released", "SESSION_CLOSED"))
                self.assertIsNone(old["pauseSnapshot"])
            self.assertEqual(writes, [])
