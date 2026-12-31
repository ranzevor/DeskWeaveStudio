from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from weakref import WeakSet

from deskweave.adapters.draft_storage import check_drafts
from deskweave.adapters.effect_schema import check_versioned_schema, initialize_versioned_schema
from deskweave.adapters.receipts import find_receipt, replay_receipt, write_receipt
from deskweave.adapters.runtime_settings import read_runtime_settings
from deskweave.adapters.workspace_files import only_engine_locks, publish_new
from deskweave.domain.runs import validate_snapshot
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps, loads

_STORAGE_VERSION = 15


def utc_time(timestamp: float | None = None) -> str:
    value = datetime.now(UTC) if timestamp is None else datetime.fromtimestamp(timestamp, UTC)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_legacy_plans(connection, read_bytes, checkpoint):
    # Format 13 is the first workspace format that allows a non-default entry.
    # Validate the old plan format before advancing the version in this transaction.
    if connection.execute("PRAGMA user_version").fetchone()[0] >= 13:
        return
    for (identity,) in connection.execute("SELECT snapshot_hash FROM run"):
        checkpoint()
        if type(identity) is not str:
            raise DeskWeaveError("STORAGE_CORRUPT", "旧运行的计划引用无效。")
        try:
            plan = loads(read_bytes(identity), max_bytes=33_554_432, checkpoint=checkpoint)
            validate_snapshot(plan, checkpoint=checkpoint)
        except DeskWeaveError as error:
            if error.code not in {"INVALID_ARGUMENT", "LIMIT_EXCEEDED"}:
                raise
            raise DeskWeaveError("STORAGE_CORRUPT", "旧运行的计划内容损坏。") from error
        if plan["formatVersion"] != "1.0":
            raise DeskWeaveError("STORAGE_CORRUPT", "运行计划格式与旧工作空间版本不符。")


def register_workspace_sql(connection):
    connection.create_function(
        "fold",
        1,
        lambda value: unicodedata.normalize("NFC", value).casefold(),
        deterministic=True,
    )
    connection.create_collation(
        "UTF16",
        lambda left, right: (
            (left.encode("utf-16-be") > right.encode("utf-16-be"))
            - (left.encode("utf-16-be") < right.encode("utf-16-be"))
        ),
    )


class Workspace:
    def __init__(
        self,
        path: Path,
        *,
        create: bool = False,
        name: str = "工作空间",
        _identity: str | None = None,
        _directory=None,
        _open_deadline: float | None = None,
    ):
        if _identity is not None and (type(_identity) is not str or not 1 <= len(_identity) <= 128):
            raise ValueError("工作空间身份无效。")
        self.path = path.resolve()
        self._mutex = threading.RLock()
        self._backup_lock = threading.Lock()
        self._ownership_lock = threading.Lock()
        self._backup_pins = 0
        self.asset_readers = WeakSet()
        self._backup_ranges: dict[str, tuple[bool, int | None]] = {}
        self._closed = False
        self._deadline: float | None = None
        self._clock = time.monotonic
        self._authorize: Callable[[], None] | None = None
        self._progress = None
        self._isolated_write = False
        self._lock_deadlines = ()
        self._connection: sqlite3.Connection | None = None
        self._lock_file = None

        def check_directory():
            if _directory is not None:
                if self.path != _directory.path:
                    raise DeskWeaveError("RESOURCE_DENIED", "工作空间目录已改变。")
                _directory.check()

        def initializable():
            if _directory is not None:
                return _directory.only_engine_locks()
            return only_engine_locks(self.path)

        check_directory()
        if create and _directory is None:
            self.path.mkdir(parents=True, exist_ok=True)
        if not self.path.is_dir():
            raise DeskWeaveError("WORKSPACE_NOT_FOUND", "工作空间目录不存在。")
        descriptor = self.path / "workspace.json"
        if not descriptor.exists():
            if not create:
                raise DeskWeaveError("WORKSPACE_NOT_FOUND", "目录中没有工作空间。")
            if not initializable() and not descriptor.exists():
                raise DeskWeaveError("INVALID_ARGUMENT", "新工作空间需要空目录。")
        try:
            lock_path = self.path / ".engine.lock"
            if lock_path.is_symlink() or descriptor.is_symlink():
                raise DeskWeaveError("RESOURCE_DENIED", "工作空间元数据不能使用符号链接。")
            self._lock_file = (
                _directory.take_file(".engine.lock", write=True, create=True)
                if _directory is not None
                else lock_path.open("a+b")
            )
            if os.fstat(self._lock_file.fileno()).st_size == 0:
                self._lock_file.write(b"0")
                self._lock_file.flush()
            self._lock_file.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                raise DeskWeaveError(
                    "WORKSPACE_BUSY", "工作空间已由另一个 Engine 打开。"
                ) from error
            check_directory()
            if not descriptor.exists():
                if not create:
                    raise DeskWeaveError("WORKSPACE_NOT_FOUND", "目录中没有工作空间。")
                if not initializable():
                    raise DeskWeaveError("INVALID_ARGUMENT", "新工作空间需要空目录。")
                if not 1 <= len(name.strip()) <= 120:
                    raise DeskWeaveError("INVALID_ARGUMENT", "工作空间名称长度应为 1～120。")
                data = dumps(
                    {
                        "formatVersion": "1.0",
                        "id": _identity or uuid.uuid4().hex,
                        "name": name.strip(),
                        "createdAt": utc_time(),
                    }
                )
                try:
                    if _directory is None:
                        self._atomic_write(descriptor, data, exclusive=True)
                    else:
                        _directory.write("workspace.json", data, exclusive=True)
                except FileExistsError as error:
                    raise DeskWeaveError("RESOURCE_DENIED", "工作空间描述文件已出现。") from error
            if _directory is not None:
                data = _directory.read("workspace.json", limit=1048576)
                if data is None:
                    raise DeskWeaveError("RESOURCE_DENIED", "工作空间元数据已改变。")
            else:
                if descriptor.stat().st_size > 1048576:
                    raise DeskWeaveError("STORAGE_CORRUPT", "工作空间元数据超过大小限制。")
                data = descriptor.read_bytes()
            metadata = loads(data)
            if type(metadata) is not dict or metadata.get("formatVersion") != "1.0":
                raise DeskWeaveError("SCHEMA_UNSUPPORTED", "工作空间格式不受支持。")
            if type(metadata.get("id")) is not str or not 1 <= len(metadata["id"]) <= 128:
                raise DeskWeaveError("INVALID_ARGUMENT", "工作空间身份无效。")
            self.id = metadata["id"]
            self.format_version = metadata["formatVersion"]
            if _identity is not None and self.id != _identity:
                raise DeskWeaveError("RESOURCE_DENIED", "工作空间身份已改变。")
            if _directory is None:
                for directory in ("data", "objects/sha256", "staging", "recovery", "exports"):
                    location = self.path / directory
                    if not location.resolve().is_relative_to(self.path):
                        raise DeskWeaveError("RESOURCE_DENIED", "工作空间目录指向了外部位置。")
                    location.mkdir(parents=True, exist_ok=True)
                if (self.path / "data/workspace.db").is_symlink():
                    raise DeskWeaveError("RESOURCE_DENIED", "工作空间数据库不能使用符号链接。")
                self._connection = sqlite3.connect(
                    self.path / "data/workspace.db",
                    timeout=2,
                    isolation_level=None,
                    check_same_thread=False,
                )
            else:
                with (
                    _directory.subdirectory("data") as storage,
                    _directory.subdirectory("objects") as objects,
                    objects.subdirectory("sha256"),
                    _directory.subdirectory("staging"),
                    _directory.subdirectory("recovery"),
                    _directory.subdirectory("exports"),
                    storage.writable_file("workspace.db") as database,
                ):
                    check_directory()
                    # Only the bound file above may be created. SQLite must find it in place.
                    self._connection = sqlite3.connect(
                        database.as_uri() + "?mode=rw",
                        uri=True,
                        timeout=2,
                        isolation_level=None,
                        check_same_thread=False,
                    )
                check_directory()
            self._database_stat = (self.path / "data/workspace.db").stat()
            connection = self._connection
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= _STORAGE_VERSION:
                raise DeskWeaveError("SCHEMA_UNSUPPORTED", "工作空间数据库版本不受支持。")
            connection.execute("PRAGMA synchronous=FULL")
            self._initialize_storage(
                self.transaction(), self._read_bytes, self.check_deadline, workspace_id=self.id
            )
            if (
                version >= 11
                and connection.execute("SELECT 1 FROM asset_tombstone LIMIT 1").fetchone()
            ):
                from deskweave.adapters.asset_reclamation import reclaim_on_open

                check_directory()
                reclaim_on_open(self, _open_deadline)
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _initialize_storage(
        transaction, read_bytes=None, checkpoint=lambda: None, *, workspace_id=None
    ) -> None:
        with transaction as connection:
            check_versioned_schema(connection)
            register_workspace_sql(connection)
            statements = [
                "CREATE TABLE IF NOT EXISTS workflow (id TEXT PRIMARY KEY, name"
                " TEXT NOT NULL, head_revision TEXT NOT NULL, updated_at TEXT "
                "NOT NULL, sequence INTEGER NOT NULL)",
                "CREATE TABLE IF NOT EXISTS revision (sequence INTEGER PRIMARY "
                "KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, workflow_id TEXT "
                "NOT NULL, parent_id TEXT, name TEXT NOT NULL, definition_hash "
                "TEXT NOT NULL, dependencies_hash TEXT NOT NULL, created_at "
                "TEXT NOT NULL, name_key TEXT NOT NULL DEFAULT '', valid_until "
                "INTEGER)",
                "CREATE INDEX IF NOT EXISTS revision_workflow ON revision(workflow_id, sequence)",
                "CREATE TABLE IF NOT EXISTS command_receipt (client_id TEXT NOT"
                " NULL, request_id TEXT NOT NULL, method TEXT NOT NULL, "
                "subject_id TEXT NOT NULL, subject_kind TEXT NOT NULL DEFAULT 'workflow', "
                "authorization_ref TEXT, authorization_version INTEGER, "
                "payload_hash TEXT NOT NULL, result TEXT NOT NULL, "
                "created_at TEXT NOT NULL, PRIMARY "
                "KEY(client_id, request_id))",
            ]
            for statement in statements:
                connection.execute(statement)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(revision)")}
            if "name_key" not in columns:
                connection.execute(
                    "ALTER TABLE revision ADD COLUMN name_key TEXT NOT NULL DEFAULT ''"
                )
                connection.execute("UPDATE revision SET name_key=fold(name)")
            if "valid_until" not in columns:
                connection.execute("ALTER TABLE revision ADD COLUMN valid_until INTEGER")
                connection.execute(
                    "WITH bounds AS MATERIALIZED (SELECT sequence, LEAD(sequence) OVER "
                    "(PARTITION BY workflow_id ORDER BY sequence) AS end_sequence FROM revision) "
                    "UPDATE revision SET valid_until=(SELECT end_sequence FROM "
                    "bounds WHERE bounds.sequence=revision.sequence)"
                )
            for statement in (
                "CREATE INDEX IF NOT EXISTS revision_catalog_name_asc ON "
                "revision(name_key ASC, workflow_id ASC, sequence DESC)",
                "CREATE INDEX IF NOT EXISTS revision_catalog_name_desc ON "
                "revision(name_key DESC, workflow_id ASC, sequence DESC)",
                "DROP TABLE IF EXISTS query_cursor",
                "DROP TABLE IF EXISTS query_member",
                "DROP TABLE IF EXISTS query_snapshot",
                "CREATE TABLE query_snapshot (id TEXT PRIMARY KEY, owner TEXT "
                "NOT NULL, authorization_version INTEGER NOT NULL, binding TEXT"
                " NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,"
                " source TEXT NOT NULL, extra TEXT NOT NULL)",
                "CREATE TABLE query_cursor (token TEXT PRIMARY KEY, snapshot_id"
                " TEXT NOT NULL REFERENCES query_snapshot(id) ON DELETE "
                "CASCADE, position TEXT NOT NULL, UNIQUE(snapshot_id, "
                "position))",
                "CREATE TABLE IF NOT EXISTS asset (id TEXT PRIMARY KEY, kind TEXT NOT NULL "
                "CHECK(kind IN ('image','trajectory')), name TEXT NOT NULL, "
                "current_version TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS asset_name_claim (namespace TEXT NOT NULL, "
                "name_nfc TEXT NOT NULL, asset_id TEXT NOT NULL REFERENCES asset(id), "
                "PRIMARY KEY(namespace,name_nfc), UNIQUE(asset_id))",
                "CREATE TABLE IF NOT EXISTS asset_version (sequence INTEGER PRIMARY KEY "
                "AUTOINCREMENT, id TEXT UNIQUE NOT NULL, asset_id TEXT NOT NULL REFERENCES "
                "asset(id), content_hash TEXT NOT NULL, byte_length INTEGER NOT NULL, "
                "media_type TEXT NOT NULL, metadata TEXT NOT NULL, name TEXT NOT NULL, "
                "name_key TEXT NOT NULL, created_at TEXT NOT NULL, valid_until INTEGER)",
                "CREATE INDEX IF NOT EXISTS asset_version_asset ON "
                "asset_version(asset_id,sequence)",
                "CREATE INDEX IF NOT EXISTS asset_catalog_name_asc ON "
                "asset_version(name_key ASC,asset_id ASC,sequence DESC)",
                "CREATE INDEX IF NOT EXISTS asset_catalog_name_desc ON "
                "asset_version(name_key DESC,asset_id ASC,sequence DESC)",
                "CREATE TABLE IF NOT EXISTS revision_asset_ref (revision_id TEXT NOT NULL "
                "REFERENCES revision(id), asset_version TEXT NOT NULL "
                "REFERENCES asset_version(id), "
                "PRIMARY KEY(revision_id,asset_version))",
                "CREATE INDEX IF NOT EXISTS asset_ref_target ON revision_asset_ref(asset_version)",
                "CREATE TABLE IF NOT EXISTS revision_workflow_ref (revision_id TEXT NOT NULL "
                "REFERENCES revision(id), target_revision TEXT NOT NULL REFERENCES revision(id), "
                "PRIMARY KEY(revision_id,target_revision))",
                "CREATE INDEX IF NOT EXISTS workflow_ref_target ON "
                "revision_workflow_ref(target_revision)",
                "CREATE TABLE IF NOT EXISTS blob_chunk (content_hash TEXT NOT NULL, "
                "position INTEGER NOT NULL, sha256 TEXT NOT NULL, "
                "PRIMARY KEY(content_hash,position))",
            ):
                connection.execute(statement)

            receipt_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(command_receipt)")
            }
            if "workflow_id" in receipt_columns:
                connection.execute(
                    "ALTER TABLE command_receipt RENAME COLUMN workflow_id TO subject_id"
                )
            for name, definition in (
                ("subject_kind", "TEXT NOT NULL DEFAULT 'workflow'"),
                ("authorization_ref", "TEXT"),
                ("authorization_version", "INTEGER"),
            ):
                if name not in receipt_columns:
                    connection.execute(
                        f"ALTER TABLE command_receipt ADD COLUMN {name} {definition}"
                    )
            from deskweave.adapters.runs import initialize_run_storage

            initialize_run_storage(connection)
            from deskweave.adapters.execution import initialize_execution_storage

            initialize_execution_storage(connection)
            from deskweave.adapters.run_views import initialize_run_views

            initialize_run_views(connection)
            from deskweave.adapters.run_leases import initialize_run_leases

            initialize_run_leases(connection)
            initialize_versioned_schema(connection)
            read_runtime_settings(connection)
            if read_bytes is not None:
                from deskweave.adapters.settings_receipts import check_settings_receipts

                check_settings_receipts(connection, checkpoint, workspace_id)
                check_drafts(connection, read_bytes, checkpoint)
                _check_legacy_plans(connection, read_bytes, checkpoint)
            connection.execute(f"PRAGMA user_version={_STORAGE_VERSION}")

    def catalog_rows(self, connection, source, position, limit):
        asset = source.get("kind") == "asset"
        table = "asset_version" if asset else "revision"
        identity = "asset_id" if asset else "workflow_id"
        index_prefix = "asset_catalog" if asset else "revision_catalog"
        where = ["sequence<=?", "(valid_until IS NULL OR valid_until>?)", "instr(name_key,?)>0"]
        arguments = [source["watermark"], source["watermark"], source["nameContains"]]
        if not asset and source["workflowIds"] is not None:
            where.append("workflow_id IN (SELECT value FROM json_each(?))")
            arguments.append(dumps(source["workflowIds"]).decode())
        index = ""
        if source["order"] == "updatedDesc":
            order = "sequence DESC"
            if position is not None:
                where.append("sequence<?")
                arguments.append(position)
        elif source["order"] == "nameAsc":
            index = f" INDEXED BY {index_prefix}_name_asc"
            order = f"name_key ASC, {identity} ASC"
            if position is not None:
                where.append(f"(name_key,{identity})>(?,?)")
                arguments.extend(position)
        else:
            index = f" INDEXED BY {index_prefix}_name_desc"
            order = f"name_key DESC, {identity} ASC"
            if position is not None:
                where.append(f"name_key<=? AND (name_key<? OR {identity}>?)")
                arguments.extend((position[0], position[0], position[1]))
        rows = connection.execute(
            f"SELECT sequence,{identity},name,id,name_key FROM {table}"
            + index
            + " WHERE "
            + " AND ".join(where)
            + " ORDER BY "
            + order
            + " LIMIT ?",
            (*arguments, limit),
        )
        history_index = "asset_version_asset" if asset else "revision_workflow"
        watermark = source["watermark"]
        for row in rows:
            self.check_deadline()
            overlap = connection.execute(
                f"SELECT 1 FROM {table} INDEXED BY {history_index} WHERE {identity}=? "
                "AND sequence<=? AND (valid_until IS NULL OR valid_until>?) "
                "AND sequence<>? LIMIT 1",
                (row[identity], watermark, watermark, row["sequence"]),
            ).fetchone()
            if overlap is not None:
                self.check_deadline()
                raise DeskWeaveError(
                    "STORAGE_CORRUPT",
                    "资产目录快照中同一资产存在多个有效版本。"
                    if asset
                    else "流程目录快照中同一流程存在多个有效版本。",
                )
            key = (
                row["sequence"]
                if source["order"] == "updatedDesc"
                else [row["name_key"], row[identity]]
            )
            yield key, {"id": row[identity], "name": row["name"], "version": row["id"]}

    @staticmethod
    def revision_rows(connection, source, position, limit):
        rows = connection.execute(
            "SELECT * FROM revision WHERE workflow_id=? AND sequence<=? AND sequence<? "
            "ORDER BY sequence DESC LIMIT ?",
            (
                source["workflowId"],
                source["watermark"],
                source["watermark"] + 1 if position is None else position,
                limit,
            ),
        )
        for row in rows:
            yield (
                row["sequence"],
                {
                    "revision": row["id"],
                    "parentRevision": row["parent_id"],
                    "name": row["name"],
                    "createdAt": row["created_at"],
                    "definitionHash": row["definition_hash"],
                },
            )

    @staticmethod
    def _atomic_write(path: Path, data: bytes, *, exclusive=False) -> None:
        with NamedTemporaryFile(dir=path.parent, prefix=".writing-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            except BaseException:
                stream.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            if exclusive:
                publish_new(temporary, path)
            else:
                os.replace(temporary, path)
            if os.name != "nt":
                descriptor = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        finally:
            temporary.unlink(missing_ok=True)

    @property
    def closed(self) -> bool:
        return self._closed

    def check_deadline(self) -> None:
        if self._authorize is not None:
            self._authorize()
        if self._deadline is not None and self._clock() >= self._deadline:
            raise DeskWeaveError("DEADLINE_EXCEEDED", "请求处理超时。", retry="afterQuery")

    @staticmethod
    def _remaining_wait(deadlines):
        return min((deadline - clock() for deadline, clock in deadlines), default=2.0)

    def _set_lock_wait(self, connection):
        remaining = min(2.0, self._remaining_wait(self._lock_deadlines))
        connection.execute(f"PRAGMA busy_timeout={max(0, int(remaining * 1000))}")

    def _check_reentry(self):
        # The mutex is reentrant. An authorization callback on this same
        # thread must not publish a new handle or observe a pending receipt.
        if self._isolated_write:
            raise DeskWeaveError("RESOURCE_DENIED", "不能在独立写入期间重入工作空间。")

    @contextmanager
    def budget(self, deadline: float | None, clock=time.monotonic, *, authorize=None):
        with self._mutex:
            self._check_reentry()
            if self._closed or self._connection is None:
                raise DeskWeaveError("WORKSPACE_CLOSED", "工作空间已关闭。")
            previous = self._deadline, self._clock, self._authorize, self._progress
            outer_deadline, outer_clock, outer_authorize, outer_progress = previous

            def authorization():
                if outer_authorize is not None:
                    outer_authorize()
                if authorize is not None:
                    authorize()
                if outer_deadline is not None and outer_clock() >= outer_deadline:
                    raise DeskWeaveError("DEADLINE_EXCEEDED", "请求处理超时。", retry="afterQuery")

            interrupted = None

            def progress():
                nonlocal interrupted
                try:
                    self.check_deadline()
                except BaseException as error:
                    interrupted = error
                    return 1
                return 0

            self._deadline, self._clock = deadline, clock
            self._authorize, self._progress = authorization, progress
            connection = self._connection
            outer_limits = self._lock_deadlines
            if deadline is not None:
                self._lock_deadlines = (*outer_limits, (deadline, clock))
            try:
                self.check_deadline()
                self._set_lock_wait(connection)
                connection.set_progress_handler(progress, 1000)
                yield
                self.check_deadline()
            except sqlite3.Error as error:
                if interrupted is not None:
                    raise interrupted from error
                self.check_deadline()
                raise
            finally:
                connection.set_progress_handler(None, 0)
                self._deadline, self._clock, self._authorize, self._progress = previous
                self._lock_deadlines = outer_limits
                self._set_lock_wait(connection)
                connection.set_progress_handler(outer_progress, 1000 if outer_progress else 0)

    def _begin_or_commit(self, connection, limits, check_wait, *, commit, before_commit=None):
        def execute():
            if commit:
                connection.commit()
            else:
                connection.execute("BEGIN IMMEDIATE")

        if not limits and before_commit is None:
            execute()
            return
        # SQLite can oversleep a busy timeout. Bound lock retries by the
        # caller's clocks and the workspace's two-second contention limit.
        remaining = self._remaining_wait(limits)
        request_limited = remaining <= 2.0
        end = time.perf_counter() + min(2.0, remaining)
        connection.execute("PRAGMA busy_timeout=0")
        try:
            while True:
                if remaining <= 0:
                    raise DeskWeaveError("DEADLINE_EXCEEDED", "请求处理超时。", retry="afterQuery")
                # This check must follow the last authorization callback,
                # including the one after each rejected COMMIT.
                if before_commit is not None:
                    before_commit()
                try:
                    execute()
                    return
                except sqlite3.OperationalError as error:
                    # SQLITE_BUSY leaves a rejected BEGIN outside a transaction
                    # or a blocked COMMIT inside it. Never replay the body.
                    if (
                        getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY
                        or connection.in_transaction != commit
                    ):
                        raise
                    delay = min(0.01, end - time.perf_counter(), self._remaining_wait(limits))
                    if delay > 0:
                        time.sleep(delay)
                    check_wait()
                    remaining = self._remaining_wait(limits)
                    if remaining > 0 and time.perf_counter() >= end:
                        # The elapsed clock can reach the request limit before
                        # the caller's coarser clock advances to its next tick.
                        if request_limited:
                            raise DeskWeaveError(
                                "DEADLINE_EXCEEDED", "请求处理超时。", retry="afterQuery"
                            ) from error
                        raise
        finally:
            self._set_lock_wait(connection)

    def require_independent(self, *, allow_budget=False):
        # A reentrant write would only release a savepoint. External work
        # must wait for an independent commit, not an outer caller's decision.
        if not self._mutex.acquire(blocking=False):
            return
        try:
            db = self._connection
            if db is not None and (
                db.in_transaction or (not allow_budget and self._progress is not None)
            ):
                raise DeskWeaveError("RESOURCE_DENIED", "此操作需要在工作空间事务以外独立执行。")
        finally:
            self._mutex.release()

    @contextmanager
    def serialized(self):
        """Order a local state transition with request admission, without a SQL transaction."""
        with self._mutex:
            yield

    @contextmanager
    def _bounded_lock(self, acquire):
        acquire(self._mutex)
        try:
            yield
        finally:
            self._mutex.release()

    @contextmanager
    def transaction(
        self,
        *,
        deadline: float | None = None,
        clock=time.monotonic,
        authorize=None,
        acquire=None,
        check_wait=None,
        before_commit: Callable[[], None] | None = None,
        confirm_commit: Callable[[sqlite3.Connection], bool] | None = None,
        isolated=False,
    ):
        with self._mutex if acquire is None else self._bounded_lock(acquire):
            self._check_reentry()
            if isolated:
                self.require_independent(allow_budget=True)
            if self._closed or self._connection is None:
                raise DeskWeaveError("WORKSPACE_CLOSED", "工作空间已关闭。")
            connection = self._connection
            savepoint = f"txn_{uuid.uuid4().hex}" if connection.in_transaction else None
            budget = (
                self.budget(deadline, clock, authorize=authorize)
                if deadline is not None or authorize is not None
                else nullcontext()
            )
            started = False
            try:
                with budget:
                    self.check_deadline()
                    limits = self._lock_deadlines
                    authorization = self._authorize

                    def check():
                        if authorization is not None:
                            authorization()
                        if check_wait is not None:
                            check_wait()

                    if savepoint:
                        connection.execute(f"SAVEPOINT {savepoint}")
                    else:
                        self._begin_or_commit(connection, limits, check, commit=False)
                    started = True
                    self._isolated_write = isolated
                    yield connection
                    self.check_deadline()
                # 完成提交检查后，事务收尾不再被 SQLite 进度回调中断。
                connection.set_progress_handler(None, 0)
                if savepoint:
                    connection.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    try:
                        self._begin_or_commit(
                            connection, limits, check, commit=True, before_commit=before_commit
                        )
                    except sqlite3.Error:
                        # A failed acknowledgement can follow either COMMIT or rollback.
                        # Read back under the same writer lock, never repeat the transaction.
                        if (
                            confirm_commit is None
                            or connection.in_transaction
                            or not confirm_commit(connection)
                        ):
                            raise
            except BaseException:
                connection.set_progress_handler(None, 0)
                if (started or savepoint is None) and connection.in_transaction:
                    if savepoint:
                        connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                        connection.execute(f"RELEASE SAVEPOINT {savepoint}")
                    else:
                        connection.rollback()
                raise
            finally:
                self._isolated_write = False
                connection.set_progress_handler(self._progress, 1000 if self._progress else 0)

    def _put_object(self, value: object) -> str:
        self.check_deadline()
        data = dumps(value, max_bytes=33_554_432, checkpoint=self.check_deadline)
        return self._put_bytes(data)

    def _put_bytes(self, data: bytes) -> str:
        self.check_deadline()
        if len(data) > 33_554_432:
            raise DeskWeaveError("LIMIT_EXCEEDED", "工作空间对象超过大小限制。")
        identity = hashlib.sha256(data).hexdigest()
        path = self.path / "objects/sha256" / identity
        if path.is_symlink() or not path.resolve().is_relative_to(self.path):
            raise DeskWeaveError("RESOURCE_DENIED", "工作空间对象路径越界。")
        if path.exists():
            if path.stat().st_size != len(data) or path.read_bytes() != data:
                raise DeskWeaveError("STORAGE_CORRUPT", "工作空间对象内容损坏。")
        else:
            self._atomic_write(path, data)
        return identity

    def _read_object(self, identity: str):
        return loads(
            self._read_bytes(identity), max_bytes=33_554_432, checkpoint=self.check_deadline
        )

    def _read_bytes(self, identity: str) -> bytes:
        if len(identity) != 64 or any(char not in "0123456789abcdef" for char in identity):
            raise DeskWeaveError("STORAGE_CORRUPT", "工作空间对象引用无效。")
        path = self.path / "objects/sha256" / identity
        if path.is_symlink() or not path.resolve().is_relative_to(self.path):
            raise DeskWeaveError("RESOURCE_DENIED", "工作空间对象路径越界。")
        try:
            if path.stat().st_size > 33554432:
                raise DeskWeaveError("STORAGE_CORRUPT", "工作空间对象超过大小限制。")
            data = path.read_bytes()
        except FileNotFoundError as error:
            raise DeskWeaveError("STORAGE_CORRUPT", "工作空间引用的内容缺失。") from error
        if hashlib.sha256(data).hexdigest() != identity:
            raise DeskWeaveError("STORAGE_CORRUPT", "工作空间引用的内容损坏。")
        return data

    def _draft_receipt(self, client_id, request_id):
        """Read a committed draft receipt on the current, idle workspace connection."""
        with self._mutex:
            self.check_deadline()
            connection = self._connection
            if self._closed or connection is None:
                raise DeskWeaveError("WORKSPACE_CLOSED", "工作空间已关闭。")
            if self._isolated_write or connection.in_transaction:
                return False, None
            self._set_lock_wait(connection)
            cursor = connection.execute(
                "SELECT * FROM command_receipt WHERE client_id=? AND request_id=?",
                (client_id, request_id),
            )
            try:
                row = cursor.fetchone()
            finally:
                cursor.close()
            self.check_deadline()
            return True, row

    def save_receipt(self, client: str, request_id: str, params: dict) -> dict | None:
        payload_hash = digest(
            {"method": "workflow.save", "params": params}, checkpoint=self.check_deadline
        )
        with self.transaction() as connection:
            return replay_receipt(
                find_receipt(connection, client, request_id),
                "workflow.save",
                payload_hash,
                self.check_deadline,
            )

    def save(
        self,
        client: str,
        request_id: str,
        params: dict,
        *,
        request_params: dict | None = None,
        authorize_workflow=lambda _identity: None,
        authorize_asset=lambda: None,
    ) -> dict:
        payload_hash = digest(
            {
                "method": "workflow.save",
                "params": params if request_params is None else request_params,
            },
            checkpoint=self.check_deadline,
        )
        with self._mutex:
            with self.transaction() as connection:
                result = replay_receipt(
                    find_receipt(connection, client, request_id),
                    "workflow.save",
                    payload_hash,
                    self.check_deadline,
                )
                if result is not None:
                    return result
                current = connection.execute(
                    "SELECT head_revision FROM workflow WHERE id=?", (params["workflowId"],)
                ).fetchone()
                head = current["head_revision"] if current else None
                if head != params["baseRevision"]:
                    raise DeskWeaveError(
                        "REVISION_CONFLICT",
                        "流程已更新，请读取当前版本后保存。",
                        retry="afterQuery",
                    )
            from deskweave.adapters.dependencies import Dependencies

            dependencies = Dependencies(self, authorize_workflow, authorize_asset).bind(
                params["definition"], params["dependencies"]
            )
            definition_hash = self._put_object(params["definition"])
            dependencies_hash = self._put_object(dependencies)
            revision, created = uuid.uuid4().hex, utc_time()
            result = {
                "workflowId": params["workflowId"],
                "revision": revision,
                "draftVersion": params["draftVersion"],
                "definitionHash": definition_hash,
            }
            with self.transaction() as connection:
                row = connection.execute(
                    "INSERT INTO revision(id,workflow_id,parent_id,name,definition_hash,"
                    "dependencies_hash,created_at,name_key) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        revision,
                        params["workflowId"],
                        head,
                        params["definition"]["name"],
                        definition_hash,
                        dependencies_hash,
                        created,
                        unicodedata.normalize("NFC", params["definition"]["name"]).casefold(),
                    ),
                )
                for binding in dependencies.values():
                    if binding["kind"] == "workflow":
                        connection.execute(
                            "INSERT OR IGNORE INTO revision_workflow_ref VALUES(?,?)",
                            (revision, binding["revision"]),
                        )
                    else:
                        connection.execute(
                            "INSERT OR IGNORE INTO revision_asset_ref VALUES(?,?)",
                            (revision, binding["assetVersion"]),
                        )
                if head is not None:
                    connection.execute(
                        "UPDATE revision SET valid_until=? WHERE id=?", (row.lastrowid, head)
                    )
                connection.execute(
                    "INSERT INTO workflow VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                    "name=excluded.name,head_revision=excluded.head_revision,"
                    "updated_at=excluded.updated_at,sequence=excluded.sequence",
                    (
                        params["workflowId"],
                        params["definition"]["name"],
                        revision,
                        created,
                        row.lastrowid,
                    ),
                )
                write_receipt(
                    connection,
                    client_id=client,
                    request_id=request_id,
                    method="workflow.save",
                    subject_kind="workflow",
                    subject_id=params["workflowId"],
                    payload_hash=payload_hash,
                    result=result,
                    created_at=created,
                )
            return result

    def read(self, workflow_id: str, revision: str, *, describe_missing=False) -> dict:
        missing_message = "流程版本不存在。"
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM revision WHERE workflow_id=? AND id=?", (workflow_id, revision)
            ).fetchone()
            if row is None and describe_missing:
                registered = connection.execute(
                    "SELECT 1 FROM workflow WHERE id=?", (workflow_id,)
                ).fetchone()
                missing_message = (
                    "指定流程标识不对应当前工作空间的流程记录。"
                    if registered is None
                    else "指定版本标识不对应此流程的版本记录。"
                )
        if row is None:
            raise DeskWeaveError("RESOURCE_NOT_FOUND", missing_message)
        return {
            "workflowId": workflow_id,
            "revision": revision,
            "definition": self._read_object(row["definition_hash"]),
            "dependencies": self._read_object(row["dependencies_hash"]),
            "definitionHash": row["definition_hash"],
        }

    @contextmanager
    def _backup_gate(self, checkpoint, *, register=False, publication=None):
        # Never wait for publication while holding the writer mutex. Cancellation
        # callbacks can themselves need the workspace and run outside both locks.
        second = self._mutex if register else publication
        end = time.monotonic() + 2
        while True:
            checkpoint()
            if self._backup_lock.acquire(blocking=False):
                if second is None or second.acquire(blocking=False):
                    break
                self._backup_lock.release()
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise DeskWeaveError("WORKSPACE_BUSY", "工作空间正在写入或提交备份。")
            time.sleep(min(0.01, remaining))
        try:
            if self._closed or self._connection is None:
                raise DeskWeaveError("WORKSPACE_CLOSED", "工作空间已关闭。")
            yield
        finally:
            if second is not None:
                second.release()
            self._backup_lock.release()

    @contextmanager
    def _pin_backup(self, checkpoint, backup_id, *, job):
        # Retain engine ownership and immutable objects across the snapshot. Pin
        # release never waits for another backup's publication or a writer.
        with self._backup_gate(checkpoint, register=True):
            if self._connection.in_transaction or self._progress is not None:
                raise DeskWeaveError("RESOURCE_DENIED", "不能在工作空间事务内备份。")
            with self._ownership_lock:
                self._backup_pins += 1
                self._backup_ranges[backup_id] = job, None

        def captured(upper):
            # Called from the snapshot's read transaction, never wait for a
            # writer while retaining the SQLite reader.
            with self._ownership_lock:
                self._backup_ranges[backup_id] = job, upper

        try:
            checkpoint()
            yield captured
        finally:
            with self._ownership_lock:
                if not job:
                    del self._backup_ranges[backup_id]
                self._backup_pins -= 1
                if not self._backup_pins and self._closed:
                    self._lock_file.close()

    def backup_ranges(self):
        with self._ownership_lock:
            return self._backup_ranges.copy()

    def forget_backup(self, backup_id):
        # Service jobs keep their captured boundary through output cleanup
        # and the transaction recording the terminal state.
        with self._ownership_lock:
            self._backup_ranges.pop(backup_id, None)

    def close(self) -> None:
        with self._mutex, self._backup_lock, self._ownership_lock:
            if self._closed:
                return
            self._closed = True
            if self._connection is not None:
                self._connection.close()
            if self._lock_file is not None and not self._backup_pins:
                self._lock_file.close()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
