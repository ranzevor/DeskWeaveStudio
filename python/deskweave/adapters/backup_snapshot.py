"""SQLite snapshots and immutable content references for workspace formats 8 to 15."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path

from deskweave.adapters.asset_tombstones import check_deletions
from deskweave.adapters.effect_schema import DRAFT_TABLES, LEGACY_OPERATIONS, check_versioned_schema
from deskweave.adapters.run_commands import read_plan_result
from deskweave.adapters.run_leases import initialize_run_leases
from deskweave.adapters.settings_receipts import check_settings_receipts
from deskweave.adapters.workspace import _STORAGE_VERSION, Workspace, register_workspace_sql
from deskweave.errors import DeskWeaveError

RESTORABLE_VERSIONS = (8, 9, 10, 11, 12, 13, 14, 15)

# Request, segment, pause and resume digests and chunk checksums authenticate
# other data. Only the following columns identify immutable workspace objects.
_REFERENCES = """
    WITH refs(hash, size, document) AS (
        SELECT definition_hash, NULL, 1 FROM revision
        UNION ALL SELECT dependencies_hash, NULL, 1 FROM revision
        UNION ALL SELECT content_hash, byte_length, 0 FROM asset_version
        UNION ALL SELECT snapshot_hash, NULL, 1 FROM run
        UNION ALL SELECT state_hash, NULL, 1 FROM frame
        UNION ALL SELECT payload_hash, NULL, 1 FROM run_event
        UNION ALL SELECT value_hash, NULL, 1 FROM execution_value
        UNION ALL SELECT labels_hash, NULL, 1 FROM execution_value
        {operations}
        {drafts}
    )
    SELECT hash, min(size), max(size), max(document) FROM refs
    GROUP BY hash ORDER BY hash
"""


# params_hash and output_ref identify a request and its selected destination.
_OPERATION_REFERENCES = """
        UNION ALL SELECT checkpoint_hash, NULL, 1 FROM operation
        UNION ALL SELECT result_hash, NULL, 1 FROM operation WHERE result_hash IS NOT NULL
        UNION ALL SELECT error_hash, NULL, 1 FROM operation WHERE error_hash IS NOT NULL
        UNION ALL SELECT payload_hash, NULL, 1 FROM object_event
"""


# Only the live branch pins content. Superseded receipts never pin old draft bytes.
_DRAFT_REFERENCES = """
        UNION ALL SELECT source_hash, NULL, 1 FROM draft
        UNION ALL SELECT model_hash, NULL, 1 FROM draft WHERE model_hash IS NOT NULL
        UNION ALL SELECT diagnostics_hash, NULL, 1 FROM draft
"""


# sqlite3_serialize allocates one contiguous SQLite buffer before Python receives
# the bytes. SQLite's single-allocation upper bound is SQLITE_MAX_ALLOCATION_SIZE.
_MAX_SERIALIZED_BYTES = 0x7FFFFEFF


def _structure(db):
    # Keep column order, constraints, index keys and partial-index predicates.
    return {
        (kind, name): (table, sql)
        for kind, name, table, sql in db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_schema "
            "WHERE name NOT GLOB 'sqlite_stat[1-4]'"
        )
    }


@lru_cache(maxsize=2)
def _reference_structure(legacy_operations):
    with closing(sqlite3.connect(":memory:")) as reference:
        Workspace._initialize_storage(reference)
        expected = _structure(reference)
        # The format 3 upgrade renamed workflow_id and appended receipt fields. Reuse
        # the migration itself to derive that layout, without relaxing other tables.
        reference.execute("ALTER TABLE command_receipt RENAME COLUMN subject_id TO workflow_id")
        for name in ("subject_kind", "authorization_ref", "authorization_version"):
            reference.execute(f"ALTER TABLE command_receipt DROP COLUMN {name}")
        Workspace._initialize_storage(reference)
        receipt = ("table", "command_receipt")
        migrated = _structure(reference)[receipt]
        if legacy_operations:
            # Derive the original operation constraints and auto-index identities.
            reference.execute("DROP TABLE object_event")
            reference.execute("DROP TABLE operation")
            for statement in LEGACY_OPERATIONS.values():
                reference.execute(statement)
            expected = _structure(reference) | {receipt: expected[receipt]}
        return expected, migrated


def _check_structure(db, version, *, allow_missing_revision_history_index=False):
    expected, migrated_receipt = _reference_structure(10 <= version < 14)
    if version < 15:
        omit = {"workspace_settings"}
        if version < 12:
            omit.update(DRAFT_TABLES)
        if version < 11:
            omit.add("asset_tombstone")
        if version < 10:
            omit.update(("operation", "object_event"))
        if version < 9:
            omit.update(("pause_record", "resume_plan"))
        expected = {key: item for key, item in expected.items() if item[0] not in omit}
    actual = _structure(db)
    history_index = ("index", "revision_workflow_created")
    if allow_missing_revision_history_index and not any(
        name.isascii() and name.lower() == history_index[1] for _, name in actual
    ):
        # The writable workspace creates this lookup index when opened.
        expected = expected.copy()
        del expected[history_index]
    receipt = ("table", "command_receipt")
    if actual.get(receipt) == migrated_receipt:
        actual[receipt] = expected[receipt]
    for key in actual.keys() - expected.keys():
        kind, name = key
        table, _sql = actual[key]
        # Ordinary, additional lookup indexes do not change write constraints.
        if (
            kind == "index"
            and db.execute(
                "SELECT 1 FROM pragma_index_list(?) WHERE name=? AND \"unique\"=0 AND origin='c'",
                (table, name),
            ).fetchone()
        ):
            del actual[key]
    if actual != expected:
        raise DeskWeaveError("STORAGE_CORRUPT", "备份数据库的表、约束或索引不符。")


def _check_history(db):
    for table, keys, start in (
        ("revision", "workflow_id", "sequence"),
        ("asset_version", "asset_id", "sequence"),
        ("run_catalog_version", "run_id", "sequence"),
        ("run_frame_version", "run_id,frame_id", "version"),
        ("run_effect_version", "segment_id", "version"),
        ("execution_value", "run_id,frame_id,scope,name", "version"),
    ):
        if db.execute(
            f"SELECT 1 FROM (SELECT {start} AS first,valid_until, "
            f"LEAD({start}) OVER (PARTITION BY {keys} ORDER BY {start}) AS following FROM {table}) "
            "WHERE typeof(first)<>'integer' OR first<0 OR valid_until IS NOT following LIMIT 1"
        ).fetchone():
            raise DeskWeaveError("STORAGE_CORRUPT", "历史版本范围或当前记录不一致。")
    if db.execute(
        "SELECT 1 FROM workflow w LEFT JOIN revision v "
        "ON v.id=w.head_revision AND v.workflow_id=w.id AND v.valid_until IS NULL "
        "WHERE v.id IS NULL OR w.name<>v.name OR w.sequence<>v.sequence "
        "OR w.updated_at<>v.created_at "
        "UNION ALL SELECT 1 FROM (SELECT workflow_id,parent_id,name,name_key, "
        "LAG(id) OVER (PARTITION BY workflow_id ORDER BY sequence) AS previous FROM revision) v "
        "LEFT JOIN workflow w ON w.id=v.workflow_id "
        "WHERE w.id IS NULL OR v.parent_id IS NOT v.previous OR v.name_key<>fold(v.name) "
        "UNION ALL SELECT 1 FROM asset a LEFT JOIN asset_version v "
        "ON v.id=a.current_version AND v.asset_id=a.id AND v.valid_until IS NULL "
        "LEFT JOIN asset_name_claim c ON c.asset_id=a.id AND c.namespace=a.kind "
        "WHERE v.id IS NULL OR v.name<>a.name OR c.name_nfc IS NOT a.name "
        "UNION ALL SELECT 1 FROM asset_version WHERE name_key<>fold(name) LIMIT 1"
    ).fetchone():
        raise DeskWeaveError("STORAGE_CORRUPT", "流程或资产头与版本历史不一致。")
    if db.execute(
        "SELECT 1 FROM run r JOIN revision v ON v.id=r.revision_id "
        "LEFT JOIN run_catalog_version c ON c.run_id=r.id AND c.valid_until IS NULL "
        "LEFT JOIN run_metrics m ON m.run_id=r.id "
        "WHERE c.run_id IS NULL OR c.revision_id<>v.id OR c.name<>v.name OR c.state<>r.state "
        "OR c.updated_at<>r.updated_at OR m.frame_count IS NOT "
        "(SELECT count(*) FROM frame f WHERE f.run_id=r.id) "
        "OR r.last_seq<>(SELECT count(*) FROM run_event e WHERE e.run_id=r.id) "
        "OR r.last_seq IS NOT (SELECT max(seq) FROM run_event e WHERE e.run_id=r.id) "
        "UNION ALL SELECT 1 FROM run_event WHERE seq<1 OR typeof(seq)<>'integer' "
        "UNION ALL SELECT 1 FROM frame f JOIN run r ON r.id=f.run_id "
        "LEFT JOIN run_frame_version v ON v.frame_id=f.id AND v.run_id=r.id "
        "AND v.valid_until IS NULL WHERE v.frame_id IS NULL OR v.version>r.data_version "
        "OR v.state<>f.state OR v.node_id<>f.node_id "
        "UNION ALL SELECT 1 FROM effect_intent e JOIN run r ON r.id=e.run_id "
        "LEFT JOIN run_effect_version v ON v.segment_id=e.segment_id AND v.valid_until IS NULL "
        "WHERE v.segment_id IS NULL OR v.version>r.data_version OR v.state<>e.state "
        "UNION ALL SELECT 1 FROM execution_value v JOIN run r ON r.id=v.run_id "
        "WHERE v.version>r.data_version LIMIT 1"
    ).fetchone():
        raise DeskWeaveError("STORAGE_CORRUPT", "运行、调用帧或输入段与持久化历史不一致。")


def _check_pause_history(db, checkpoint):
    # A release may already be confirmed while the terminal transition is pending.
    # Only the current pause is tied to the lease still held in the database.
    if db.execute(
        "SELECT 1 FROM pause_record p JOIN run r ON r.id=p.run_id "
        "LEFT JOIN run_input_lease l ON l.run_id=p.run_id "
        "WHERE (p.ended_by IS NULL AND (r.state<>'paused' OR r.control_version<>p.control_version "
        "OR l.agent_epoch IS NOT p.agent_epoch OR l.lease_id IS NOT p.lease_id "
        "OR l.generation IS NOT p.generation)) "
        "OR (p.ended_by IS NOT NULL AND p.control_version>=r.control_version) "
        "UNION ALL SELECT 1 FROM pause_record GROUP BY run_id,control_version HAVING count(*)>1 "
        "UNION ALL SELECT 1 FROM resume_plan n JOIN pause_record p "
        "USING(run_id,control_version,pause_id) WHERE n.state='prepared' "
        "AND p.ended_by IS NOT NULL "
        "UNION ALL SELECT 1 FROM resume_plan WHERE state='consumed' "
        "GROUP BY resume_attempt_id HAVING count(*)>1 LIMIT 1"
    ).fetchone():
        raise DeskWeaveError("STORAGE_CORRUPT", "暂停检查点与运行、租约或继续计划不一致。")

    for method, run, raw in db.execute(
        "SELECT c.method,r.id,c.result FROM command_receipt c "
        "LEFT JOIN run r ON c.subject_kind='run' AND r.id=c.subject_id "
        "WHERE c.method IN ('run.resume.prepare','run.resume.discard')"
    ):
        checkpoint()
        read_plan_result(db, method, run, raw, checkpoint)


def _check_version(connection, manifest_version=None):
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version not in RESTORABLE_VERSIONS or (
        manifest_version is None and version != _STORAGE_VERSION
    ):
        raise DeskWeaveError("SCHEMA_UNSUPPORTED", "备份数据库格式不受支持。")
    if manifest_version is not None and version != manifest_version:
        raise DeskWeaveError("STORAGE_CORRUPT", "完成清单与数据库格式版本不一致。")
    return version


def _database_uri(path):
    # For extended local drive names Path.as_uri() would use '?' as the URI
    # authority. SQLite accepts the equivalent local drive URI.
    if path.drive.startswith("\\\\?\\") and path.drive.endswith(":"):
        path = Path(str(path)[4:])
    return path.as_uri()


def snapshot_content(source, checkpoint, *, on_snapshot):
    # SQLite owns an unnamed private temporary database. No writable SQLite
    # connection is ever opened on a replaceable export path.
    with closing(sqlite3.connect("", timeout=0)) as writer:
        serialize = getattr(writer, "serialize", None)
        if not callable(serialize):
            raise DeskWeaveError("STORAGE_ERROR", "当前 SQLite 不支持备份快照序列化。")
        with closing(
            sqlite3.connect(_database_uri(source) + "?mode=ro", uri=True, timeout=0)
        ) as reader:
            reader.execute("BEGIN")
            _check_version(reader)
            upper = reader.execute("SELECT COALESCE(MAX(sequence),0) FROM asset_version")
            on_snapshot(upper.fetchone()[0])
            page_size = reader.execute("PRAGMA page_size").fetchone()[0]
            size = reader.execute("PRAGMA page_count").fetchone()[0] * page_size
            if size <= 0:
                raise DeskWeaveError("STORAGE_CORRUPT", "工作空间数据库没有有效页面。")
            if size > _MAX_SERIALIZED_BYTES:
                raise DeskWeaveError("LIMIT_EXCEEDED", "数据库快照超过 SQLite 单次序列化上限。")
            writer.execute(f"PRAGMA page_size={page_size}")
            busy_since = None

            def progress(status, _remaining, _total):
                nonlocal busy_since
                checkpoint()
                if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    if busy_since is None:
                        busy_since = time.monotonic()
                    elif time.monotonic() - busy_since >= 2:
                        raise DeskWeaveError("WORKSPACE_BUSY", "工作空间数据库被占用。")
                else:
                    busy_since = None

            reader.backup(writer, pages=64, progress=progress, sleep=0.01)
        checkpoint()
        try:
            raw = serialize()
        except OverflowError as error:
            raise DeskWeaveError("LIMIT_EXCEEDED", "数据库快照超过序列化上限。") from error
        except (MemoryError, sqlite3.Error) as error:
            raise DeskWeaveError("STORAGE_ERROR", "无法为备份快照分配空间或完成序列化。") from error
        checkpoint()
        if len(raw) != size:
            raise DeskWeaveError("STORAGE_CORRUPT", "备份数据库页面数量与实际长度不一致。")
        return raw


@contextmanager
def checked_snapshot(path, workspace_id, checkpoint, *, manifest_version=None):
    # Never run workspace initialization or migrations against an incoming backup.
    with closing(sqlite3.connect(_database_uri(path) + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        register_workspace_sql(db)
        interrupted = None

        def progress():
            nonlocal interrupted
            try:
                checkpoint()
            except BaseException as error:
                interrupted = error
                return 1
            return 0

        db.set_progress_handler(progress, 1000)
        try:
            version = _check_version(db, manifest_version)
            check_versioned_schema(db)
            initialize_run_leases(db)  # All supported formats only validate the existing table.
            _check_structure(
                db, version, allow_missing_revision_history_index=manifest_version is not None
            )
            if (
                db.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",)
                or db.execute("PRAGMA foreign_key_check").fetchone() is not None
            ):
                raise DeskWeaveError("STORAGE_CORRUPT", "备份数据库完整性检查失败。")
            if db.execute(
                "SELECT 1 FROM command_receipt WHERE subject_kind IN ('workspace','settings') "
                "AND subject_id<>? LIMIT 1",
                (workspace_id,),
            ).fetchone():
                raise DeskWeaveError("WORKSPACE_MISMATCH", "工作空间回执与备份身份不一致。")
            check_settings_receipts(db, checkpoint)
            _check_history(db)
            check_deletions(db, version, checkpoint)
            if version >= 9:
                _check_pause_history(db, checkpoint)
            yield db
        except sqlite3.Error as error:
            if interrupted is not None:
                raise interrupted from error
            raise


def references(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    query = _REFERENCES.format(
        operations=_OPERATION_REFERENCES if version >= 10 else "",
        drafts=_DRAFT_REFERENCES if version >= 12 else "",
    )
    for identity, size, other_size, document in db.execute(query):
        if (
            type(identity) is not str
            or len(identity) != 64
            or any(char not in "0123456789abcdef" for char in identity)
            or size != other_size
            or (size is not None and type(size) is not int)
        ):
            raise DeskWeaveError("STORAGE_CORRUPT", "不可变对象引用或长度无效。")
        yield identity, size, document
