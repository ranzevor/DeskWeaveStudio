"""Installation component for isolated window-host Agent integration tests."""

from __future__ import annotations

import errno
import hashlib
import os
import socket
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

from deskweave import agent
from deskweave.coordination.directory import Directory, runtime_directory
from deskweave.json import dumps, loads
from deskweave.transport.native import Installation, InstalledFile
from deskweave.transport.native.identity import digest_file

_ROOT = Path(__file__).resolve().parents[3]
_BUILD = _ROOT / "target/agent-fixture/debug"
_SUFFIX = ".exe" if sys.platform == "win32" else ""
_SIGNER = _BUILD / "examples" / ("agent-test-authority" + _SUFFIX)


class Signature:
    def __init__(self, claim, budget):
        self.value = subprocess.run(
            [str(_SIGNER)],
            input=claim,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=agent.remaining(budget),
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        ).stdout

    def poll(self):
        return self.value

    def close(self):
        pass


_LATCH_EVIDENCE = "macos-latch-evidence"
_LATCH_HEADER = b"DWL1\x00"
_LATCH_SLOTS = 16
_LATCH_FRAME_SIZE = len(_LATCH_HEADER) + _LATCH_SLOTS
_LATCH_CAUSES = {1: "ready_lost", 2: "stop_entry"}


def open_latch_evidence(root):
    try:
        fd = os.open(
            root / _LATCH_EVIDENCE,
            os.O_RDONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
    except OSError:
        return None
    try:
        return os.fdopen(fd, "rb", buffering=0)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _close_latch_evidence(resource):
    try:
        resource.close()
    except Exception:
        pass


def _valid_latch_frame(frame):
    return (
        len(frame) == _LATCH_FRAME_SIZE
        and frame.startswith(_LATCH_HEADER)
        and all(value == 0 or value in _LATCH_CAUSES for value in frame[len(_LATCH_HEADER) :])
    )


def report_latch_evidence(record, case, sample):
    try:
        observed = sample()
        if observed is None:
            return
        stage, generation = observed
        if not 1 <= generation <= _LATCH_SLOTS:
            return
        frame = record.read(_LATCH_FRAME_SIZE + 1)
        if _valid_latch_frame(frame):
            cause = _LATCH_CAUSES.get(frame[len(_LATCH_HEADER) + generation - 1])
            if cause is not None:
                print(
                    f"macOS latch observation: {case} {stage} locked/{generation} {cause}",
                    flush=True,
                )
    except Exception:
        pass
    finally:
        _close_latch_evidence(record)


def _open_latch_socket(scope):
    if scope is None:
        return None
    root, local = scope
    resources = ExitStack()
    try:
        directory = resources.enter_context(Directory(root, principal=local))
        record = resources.enter_context(directory.open(_LATCH_EVIDENCE, write=True))
        info = os.fstat(record.fileno())
        if info.st_size or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            _close_latch_evidence(resources)
            return None
        reader, writer = socket.socketpair(type=socket.SOCK_DGRAM)
        resources.enter_context(reader)
        resources.enter_context(writer)
        return resources, reader, writer, record
    except Exception:
        _close_latch_evidence(resources)
        return None


def _save_latch_evidence(reader, record):
    try:
        reader.setblocking(False)
        frame = reader.recv(_LATCH_FRAME_SIZE + 1)
        if not _valid_latch_frame(frame):
            return
        try:
            reader.recv(1)
        except (BlockingIOError, ConnectionResetError) as error:
            if isinstance(error, BlockingIOError) or error.errno == errno.ECONNRESET:
                record.write(frame)
    except Exception:
        pass


def _wait_for_release(process, evidence=None):
    # Closing a published Agent connection starts its idle grace period.
    # Carbon's desktop-wide shortcut can remain registered until process exit.
    try:
        code = process.wait(timeout=10)
        if code:
            raise AssertionError(f"macOS 快捷键测试 Agent 异常退出，退出码为 {code}。")
        if evidence is not None:
            _, reader, _, record = evidence
            _save_latch_evidence(reader, record)
    finally:
        if evidence is not None:
            _close_latch_evidence(evidence[0])


def fixture_launch(image, mode, children, *, latch_scope=None):
    popen = subprocess.Popen

    def spawn(command, **options):
        if command != [str(image)]:
            return popen(command, **options)
        args = [*command, mode]
        evidence = None
        if (
            sys.platform == "darwin"
            and mode == "--test-native-emergency-hotkey"
            and options.get("close_fds") is True
            and not options.get("pass_fds")
        ):
            evidence = _open_latch_socket(latch_scope)
        if evidence is not None:
            fd = evidence[2].fileno()
            args.append(f"--test-latch-fd={fd}")
            options["pass_fds"] = (fd,)
        try:
            process = popen(args, **options)
        except BaseException:
            if evidence is not None:
                _close_latch_evidence(evidence[0])
            raise
        finally:
            if evidence is not None:
                _close_latch_evidence(evidence[2])
        if sys.platform == "darwin":
            children.callback(_wait_for_release, process, evidence)
        return process

    return patch.object(agent.subprocess, "Popen", spawn)


@contextmanager
def configure_desktop_agent(local, workspace):
    image = _BUILD / ("deskweave-agent" + _SUFFIX)
    schema = _ROOT / "contracts/agent.schema.json"
    requirement = None
    if sys.platform == "darwin":
        signed = subprocess.run(
            ["/usr/bin/codesign", "-d", "-r-", str(image)],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        requirement = (signed.stdout + signed.stderr).split("designated => ", 1)[1].splitlines()[0]
    installation = Installation(
        InstalledFile(image, digest_file(image)[0]),
        (InstalledFile(schema, digest_file(schema)[0]),),
        requirement,
    )
    root = workspace.path.parent
    runtime = root / "agent-runtime"
    scope = hashlib.sha256(os.fsencode(runtime)).hexdigest()
    mode = "--test-emergency-desktop"
    if sys.platform == "darwin":
        mode = "--test-native-emergency-hotkey"
    elif sys.platform == "linux":
        if os.environ.get("XDG_SESSION_TYPE") == "x11":
            if (
                os.environ.get("XAUTHORITY") != str(root / "X11 test authority")
                or not os.environ.get("DISPLAY", "").startswith(":")
                or os.environ.get("WAYLAND_DISPLAY")
            ):
                raise AssertionError("Expected the private Xvfb display and its own authority")
        elif (
            os.environ.get("XDG_RUNTIME_DIR") != str(root / "wayland")
            or os.environ.get("WAYLAND_DISPLAY") != "wayland-0"
            or os.environ.get("DBUS_SESSION_BUS_ADDRESS") != f"unix:path={root}/bus"
        ):
            raise AssertionError("Expected the isolated KWin display and session bus")
        mode = "--test-native-emergency-hotkey"

    def sign_local(claim, budget):
        signature = Signature(claim, budget)
        if sys.platform in {"darwin", "linux"}:
            data = loads(claim)
            # The host checks the signed origin without receiving a nonce, grant or signature.
            observation = {
                "origin": data["origin"],
                "purpose": data["purpose"],
                "expectedGeneration": data["expectedGeneration"],
                "authorization": {"kind": data["authorization"]["kind"]},
            }
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                sender.settimeout(agent.remaining(budget))
                sender.sendto(dumps(observation), str(root / "signed-rearm"))
        return signature

    authority = agent.AgentAuthority(
        (local,), Signature, submit_local_emergency_signature=sign_local
    )

    with (
        ExitStack() as children,
        patch.object(agent, "_runtime", lambda binding: runtime_directory(binding, runtime)),
        patch.object(agent, "_scope", lambda _binding: scope),
        fixture_launch(image, mode, children, latch_scope=(root, local)),
    ):
        yield installation, authority
