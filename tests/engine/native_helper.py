"""独立进程原生通道测试目标。控制材料仅通过父进程继承管道传入。"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import ExitStack, closing
from pathlib import Path

from deskweave.adapters.workspace import Workspace
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.transport.authority import ConnectionAuthority
from deskweave.transport.native import (
    Installation,
    InstalledFile,
    NativeListener,
    ProcessBinding,
    serve_connection,
)
from deskweave.transport.protocol import ConnectionPolicy


def output(value):
    print(json.dumps(value), flush=True)


def observe_frames(channel, stack):
    """Keep only frame counters and their latest transition times on this test connection."""
    marks = {}

    def watch(name):
        operation = getattr(channel, name)

        def exchange(*args, **kwargs):
            number = marks.get(name, (0, 0))[0] + 1
            marks[name] = number, time.monotonic_ns()
            result = operation(*args, **kwargs)
            marks[name + "_done"] = number, time.monotonic_ns()
            return result

        setattr(channel, name, exchange)
        stack.callback(delattr, channel, name)

    for name in ("send", "receive"):
        watch(name)

    def sample():
        snapshot = marks.copy()
        now = time.monotonic_ns()
        return {name: (number, (now - at) // 1_000_000) for name, (number, at) in snapshot.items()}

    return sample


def wait_sites(threads):
    """Only report code positions of the requested test threads, never frame data."""
    frames = sys._current_frames()
    sites = []
    for thread in threads:
        frame = frames.get(thread.ident)
        stack = []
        while frame is not None and len(stack) < 6:
            module = frame.f_globals.get("__name__", "")
            if module.startswith("deskweave."):
                stack.append(f"{module}.{frame.f_code.co_name}:{frame.f_lineno}")
            frame = frame.f_back
        if stack:
            sites.append(" <- ".join(stack))
    return sites


def start_progress(workers, workspace):
    background = [
        thread
        for thread in threading.enumerate()
        if thread.name in {"deskweave-runtime", "deskweave-ipc-expiry"}
    ]
    positions = wait_sites([*workers, *background])
    # The request can commit before its response arrives. Observe only the
    # synthetic receipt's presence at sampling time, without waiting on the writer.
    database = workspace.path / "data" / "workspace.db"
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            saved = (
                db.execute(
                    "SELECT 1 FROM command_receipt WHERE request_id='start' AND method='run.start'"
                ).fetchone()
                is not None
            )
    except sqlite3.Error:
        saved = None
    return {"positions": positions, "receipt": saved}


def main():
    os.set_inheritable(sys.stdin.fileno(), False)
    os.set_inheritable(sys.stdout.fileno(), False)
    config = json.loads(sys.stdin.readline())
    policy = Installation(
        InstalledFile(Path(config["executable"][0]), config["executable"][1]),
        tuple(InstalledFile(Path(path), digest) for path, digest in config["components"]),
        config["requirement"],
    )
    with ExitStack() as stack:
        local = stack.enter_context(
            ProcessBinding(os.getpid(), policy, instance_epoch="engine-test")
        )
        peer = stack.enter_context(
            ProcessBinding(config["parent"], policy, instance_epoch="client-test")
        )
        advance = [0.0]
        engine = Engine(
            Workspace(Path(config["workspace"]), create=True),
            monotonic=lambda: time.monotonic() + advance[0],
        )
        stack.callback(engine.close)
        authority = stack.enter_context(ConnectionAuthority(engine, local.identity))
        credential = authority.authorize(
            ConnectionPolicy(
                {"workflow.read", "workflow.write", "run.execute", "run.control", "run.read"},
                local=True,
            ),
            lifetime=300,
        )
        listener = stack.enter_context(NativeListener(local, directory=config["directory"]))
        output({"address": listener.address, "pid": os.getpid()})
        stop = threading.Event()
        channels, workers, errors = [], [], []
        sample_frames = dict

        def serve(channel):
            try:
                serve_connection(channel, authority, cancel=stop)
            except DeskWeaveError as error:
                errors.append(error.code)
            except BaseException as error:
                errors.append(type(error).__name__)

        try:
            for line in sys.stdin:
                command = json.loads(line)
                if command["action"] == "accept":
                    channel = listener.accept({config["parent"]: peer}, timeout=10)
                    channels.append(channel)
                    sample_frames = observe_frames(channel, stack)
                    ticket = authority.issue(credential, channel.peer)
                    output(
                        {
                            "ticket": ticket.ticket_id,
                            "secret": base64.b64encode(ticket.secret).decode(),
                            "client": ticket.client_id,
                            "version": ticket.authorization_version,
                            "workspace": ticket.workspace,
                        }
                    )
                    worker = threading.Thread(target=serve, args=(channel,))
                    workers.append(worker)
                    worker.start()
                elif command["action"] == "start-progress":
                    frame_times = sample_frames()
                    output({**start_progress(workers, engine.workspace), "frames": frame_times})
                elif command["action"] == "crash":
                    os._exit(0)
                elif command["action"] == "expire":
                    advance[0] += 301
                    output({"expired": True})
                elif command["action"] == "revoke":
                    authority.revoke(credential)
                    output({"revoked": True})
                elif command["action"] == "join":
                    for worker in workers:
                        worker.join(5)
                    output(
                        {"active": sum(worker.is_alive() for worker in workers), "errors": errors}
                    )
                elif command["action"] == "stop":
                    break
                else:
                    raise ValueError("未知控制命令。")
        finally:
            stop.set()
            for channel in channels:
                channel.close()
            for worker in workers:
                worker.join(5)
            if any(worker.is_alive() for worker in workers):
                raise RuntimeError("连接线程没有退出。")


if __name__ == "__main__":
    main()
