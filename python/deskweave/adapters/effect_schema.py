"""Format 8 storage for input segments and their historical run views."""

from deskweave.errors import DeskWeaveError

_STATES = "'not_sent','in_flight','sent','verified','rejected','uncertain'"


def _identifier(column):
    # SQLite length() stops at NUL. The Agent rejects NUL anywhere in an identifier.
    return (
        f"typeof({column})='text' AND length({column}) BETWEEN 1 AND 256 "
        f"AND instr({column},char(0))=0"
    )


_SCHEMA = {
    "effect_intent": (
        "CREATE TABLE effect_intent ("
        "sequence INTEGER PRIMARY KEY AUTOINCREMENT,"
        f"segment_id TEXT NOT NULL UNIQUE CHECK({_identifier('segment_id')}),"
        f"run_id TEXT NOT NULL REFERENCES run(id) CHECK({_identifier('run_id')}),"
        f"agent_epoch TEXT NOT NULL CHECK({_identifier('agent_epoch')}),"
        f"lease_id TEXT NOT NULL CHECK({_identifier('lease_id')}),"
        "generation INTEGER NOT NULL CHECK(typeof(generation)='integer' "
        "AND generation BETWEEN 0 AND 9007199254740991),"
        "payload_hash TEXT NOT NULL CHECK(typeof(payload_hash)='text' "
        "AND length(payload_hash)=64 AND instr(payload_hash,char(0))=0 "
        "AND payload_hash NOT GLOB '*[^a-f0-9]*'),"
        "node_id TEXT NOT NULL CHECK(typeof(node_id)='text' AND length(node_id) BETWEEN 1 AND 64 "
        "AND instr(node_id,char(0))=0 AND node_id GLOB '[A-Za-z]*' "
        "AND node_id NOT GLOB '*[^A-Za-z0-9_-]*'),"
        "attempt INTEGER NOT NULL CHECK(typeof(attempt)='integer' AND attempt>=1),"
        f"target_version TEXT CHECK(target_version IS NULL OR ({_identifier('target_version')})),"
        f"state TEXT NOT NULL CHECK(state IN ({_STATES})),"
        "agent_receipt TEXT CHECK(agent_receipt IS NULL OR typeof(agent_receipt)='text'))"
    ),
    "run_effect_version": (
        "CREATE TABLE run_effect_version ("
        "segment_id TEXT NOT NULL REFERENCES effect_intent(segment_id),"
        "version INTEGER NOT NULL CHECK(typeof(version)='integer' AND version>=0),"
        f"state TEXT NOT NULL CHECK(state IN ({_STATES})),"
        "valid_until INTEGER CHECK(valid_until IS NULL OR "
        "(typeof(valid_until)='integer' AND valid_until>version)),"
        "PRIMARY KEY(segment_id,version))"
    ),
    "effect_run_sequence": "CREATE INDEX effect_run_sequence ON effect_intent(run_id,sequence)",
    "effect_run_attempt": (
        "CREATE INDEX effect_run_attempt ON effect_intent(run_id,node_id,attempt)"
    ),
    "run_effect_current": (
        "CREATE UNIQUE INDEX run_effect_current ON run_effect_version(segment_id) "
        "WHERE valid_until IS NULL"
    ),
}


def _objects(connection):
    names = ",".join("?" for _ in _SCHEMA)
    return {
        tuple(row)
        for row in connection.execute(
            f"SELECT name,sql FROM main.sqlite_master WHERE name COLLATE NOCASE IN ({names}) "
            "OR (type='trigger' AND tbl_name COLLATE NOCASE IN "
            "('effect_intent','run_effect_version'))",
            tuple(_SCHEMA),
        )
    }


def _validate_schema(connection, objects):
    # As with the lease table, the stored DDL covers CHECKs and partial index predicates.
    if objects != set(_SCHEMA.items()):
        raise DeskWeaveError("STORAGE_CORRUPT", "工作空间的输入段表或索引缺失或结构不符。")
    for table, expected in (("effect_intent", ["u"]), ("run_effect_version", ["c", "pk"])):
        indexes = connection.execute(f"PRAGMA main.index_list({table})")
        if sorted(row[3] for row in indexes if row[2]) != expected:
            raise DeskWeaveError("STORAGE_CORRUPT", "工作空间的输入段唯一约束不符。")


def check_run_effects(connection):
    # Dropping the previous session's query tables also drops their indexes and triggers.
    # Detect reserved names before that can erase a collision.
    objects = _objects(connection)
    if connection.execute("PRAGMA user_version").fetchone()[0] < 8:
        if objects:
            raise DeskWeaveError("STORAGE_CORRUPT", "旧版工作空间中已有同名的输入段对象。")
    else:
        _validate_schema(connection, objects)


def initialize_run_effects(connection):
    if connection.execute("PRAGMA user_version").fetchone()[0] < 8:
        for statement in _SCHEMA.values():
            connection.execute(statement)
        _validate_schema(connection, _objects(connection))
