"""Installation component for isolated window-host Agent integration tests."""

from __future__ import annotations

import hashlib
import os
import socket
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

from deskweave import agent
from deskweave.coordination.directory import runtime_directory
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


def _wait_for_release(process):
    # Closing a published Agent connection starts its idle grace period.
    # Carbon's desktop-wide shortcut can remain registered until process exit.
    code = process.wait(timeout=10)
    if code:
        raise AssertionError(f"macOS 快捷键测试 Agent 异常退出，退出码为 {code}。")


def fixture_launch(image, mode, children):
    popen = subprocess.Popen

    def spawn(command, **options):
        if command != [str(image)]:
            return popen(command, **options)
        process = popen([*command, mode], **options)
        if sys.platform == "darwin":
            children.callback(_wait_for_release, process)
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
        fixture_launch(image, mode, children),
    ):
        yield installation, authority
