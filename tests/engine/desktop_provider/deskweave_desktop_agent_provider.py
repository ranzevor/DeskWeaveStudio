"""Installation component for the isolated Windows Agent integration tests."""

from __future__ import annotations

import hashlib
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from deskweave import agent
from deskweave.coordination.directory import runtime_directory
from deskweave.transport.native import Installation, InstalledFile
from deskweave.transport.native.identity import digest_file

_ROOT = Path(__file__).resolve().parents[3]
_BUILD = _ROOT / "target/agent-fixture/debug"
_SIGNER = _BUILD / "examples/agent-test-authority.exe"


class Signature:
    def __init__(self, claim, budget):
        self.value = subprocess.run(
            [str(_SIGNER)],
            input=claim,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=agent.remaining(budget),
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ).stdout

    def poll(self):
        return self.value

    def close(self):
        pass


@contextmanager
def configure_desktop_agent(local, workspace):
    image = _BUILD / "deskweave-agent.exe"
    schema = _ROOT / "contracts/agent.schema.json"
    installation = Installation(
        InstalledFile(image, digest_file(image)[0]),
        (InstalledFile(schema, digest_file(schema)[0]),),
    )
    authority = agent.AgentAuthority(
        (local,), Signature, submit_local_emergency_signature=Signature
    )
    runtime = workspace.path.parent / "agent-runtime"
    scope = hashlib.sha256(os.fsencode(runtime)).hexdigest()
    popen = subprocess.Popen

    def spawn(command, **options):
        if command == [str(image)]:
            command = [*command, "--test-emergency-desktop"]
        return popen(command, **options)

    with (
        patch.object(agent, "_runtime", lambda binding: runtime_directory(binding, runtime)),
        patch.object(agent, "_scope", lambda _binding: scope),
        patch.object(agent.subprocess, "Popen", spawn),
    ):
        yield installation, authority
