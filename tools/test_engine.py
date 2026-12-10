"""执行 Engine 测试；Linux CI 通过 PAM 创建真实登录会话。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def main():
    arguments = sys.argv[1:] or ["discover", "-s", "tests", "-q"]
    examples = {
        "--example": "examples/engine/native_connection.py",
        "--process-example": "examples/engine/process.py",
        "--coordination-example": "examples/engine/coordination.py",
    }
    command = (
        [sys.executable, examples[arguments[0]]]
        if len(arguments) == 1 and arguments[0] in examples
        else [sys.executable, "-m", "unittest", *arguments]
    )
    if sys.platform == "linux" and os.environ.get("CI") == "true":
        agent_environment = (
            ["--setenv=DESKWEAVE_AGENT_TEST_REQUIRED=1"]
            if os.environ.get("DESKWEAVE_AGENT_TEST_REQUIRED") == "1"
            else []
        )
        if os.environ.get("DESKWEAVE_X11_HOTKEY_TEST") == "1":
            agent_environment.extend(
                ["--setenv=DESKWEAVE_X11_HOTKEY_TEST=1", "--setenv=XDG_SESSION_TYPE=x11"]
            )
        if os.environ.get("DESKWEAVE_WAYLAND_HOTKEY_TEST") == "1":
            agent_environment.extend(
                ["--setenv=DESKWEAVE_WAYLAND_HOTKEY_TEST=1", "--setenv=XDG_SESSION_TYPE=wayland"]
            )
        command = [
            "sudo",
            "systemd-run",
            "--quiet",
            "--wait",
            "--pipe",
            "--collect",
            f"--uid={os.getuid()}",
            "--property=PAMName=login",
            f"--working-directory={Path.cwd()}",
            "--setenv=PYTHONUTF8=1",
            "--setenv=PYTHONIOENCODING=utf-8",
            *agent_environment,
            *command,
        ]
    return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
