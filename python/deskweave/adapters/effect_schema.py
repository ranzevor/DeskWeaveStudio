"""Workspace storage for input segments, pause checkpoints and resume decisions."""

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


def _hash(column):
    return (
        f"typeof({column})='text' AND length({column})=64 AND instr({column},char(0))=0 "
        f"AND {column} NOT GLOB '*[^a-f0-9]*'"
    )


_PAUSE = {
    "pause_record": (
        "CREATE TABLE pause_record ("
        "run_id TEXT NOT NULL REFERENCES run(id),"
        "control_version INTEGER NOT NULL CHECK(typeof(control_version)='integer' "
        "AND control_version BETWEEN 0 AND 9007199254740991),"
        f"pause_id TEXT NOT NULL CHECK({_identifier('pause_id')}),"
        f"agent_epoch TEXT NOT NULL CHECK({_identifier('agent_epoch')}),"
        f"lease_id TEXT NOT NULL CHECK({_identifier('lease_id')}),"
        "generation INTEGER NOT NULL CHECK(typeof(generation)='integer' "
        "AND generation BETWEEN 0 AND 9007199254740991),"
        f"checkpoint_hash TEXT NOT NULL CHECK({_hash('checkpoint_hash')}),"
        f"held_inputs_hash TEXT NOT NULL CHECK({_hash('held_inputs_hash')}),"
        f"target_state_hash TEXT NOT NULL CHECK({_hash('target_state_hash')}),"
        "input_target_hash TEXT CHECK(input_target_hash IS NULL "
        f"OR ({_hash('input_target_hash')})),"
        "expires_at TEXT NOT NULL,ended_by TEXT CHECK(ended_by IS NULL OR ended_by IN "
        "('running','queued','stopping','cancelled','interrupted','succeeded','failed')),"
        "PRIMARY KEY(run_id,control_version,pause_id))"
    ),
    "pause_current": (
        "CREATE UNIQUE INDEX pause_current ON pause_record(run_id) WHERE ended_by IS NULL"
    ),
    "resume_plan": (
        "CREATE TABLE resume_plan ("
        f"id TEXT PRIMARY KEY NOT NULL CHECK({_identifier('id')}),"
        "run_id TEXT NOT NULL,control_version INTEGER NOT NULL,pause_id TEXT NOT NULL,"
        f"owner_hash TEXT NOT NULL CHECK({_hash('owner_hash')}),"
        f"plan_hash TEXT NOT NULL CHECK({_hash('plan_hash')}),"
        "restore_target_hash TEXT CHECK(restore_target_hash IS NULL "
        f"OR ({_hash('restore_target_hash')})),"
        "expires_at REAL NOT NULL CHECK(typeof(expires_at)='real'),"
        "state TEXT NOT NULL CHECK(state IN ('prepared','consumed','cancelled','expired')),"
        "consumed_by_request TEXT,resume_attempt_id TEXT,"
        "CHECK((state='consumed' AND consumed_by_request IS NOT NULL "
        f"AND {_identifier('resume_attempt_id')}) OR (state!='consumed' "
        "AND consumed_by_request IS NULL AND resume_attempt_id IS NULL)),"
        "FOREIGN KEY(run_id,control_version,pause_id) "
        "REFERENCES pause_record(run_id,control_version,pause_id))"
    ),
    "resume_prepared": (
        "CREATE INDEX resume_prepared ON resume_plan(run_id,expires_at) WHERE state='prepared'"
    ),
}

_FORMATS = (
    (8, _SCHEMA, {"effect_intent": ["u"], "run_effect_version": ["c", "pk"]}, "输入段"),
    (9, _PAUSE, {"pause_record": ["c", "pk"], "resume_plan": ["pk"]}, "暂停与继续"),
)


def _objects(connection, schema, tables):
    names = ",".join("?" for _ in schema)
    targets = ",".join("?" for _ in tables)
    return {
        tuple(row)
        for row in connection.execute(
            f"SELECT name,sql FROM main.sqlite_master WHERE name COLLATE NOCASE IN ({names}) "
            f"OR (type='trigger' AND tbl_name COLLATE NOCASE IN ({targets}))",
            (*schema, *tables),
        )
    }


def _validate(connection, schema, tables, label, objects):
    # The stored DDL includes CHECK constraints and partial index predicates.
    if objects != set(schema.items()):
        raise DeskWeaveError("STORAGE_CORRUPT", f"工作空间的{label}表或索引缺失或结构不符。")
    for table, expected in tables.items():
        indexes = connection.execute(f"PRAGMA main.index_list({table})")
        if sorted(row[3] for row in indexes if row[2]) != expected:
            raise DeskWeaveError("STORAGE_CORRUPT", f"工作空间的{label}唯一约束不符。")


def check_input_schema(connection):
    # Check names before dropping any old query tables, indexes or triggers.
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    for since, schema, tables, label in _FORMATS:
        objects = _objects(connection, schema, tables)
        if version >= since:
            _validate(connection, schema, tables, label, objects)
        elif objects:
            raise DeskWeaveError("STORAGE_CORRUPT", f"旧版工作空间中已有同名的{label}对象。")


def initialize_input_schema(connection):
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    for since, schema, tables, label in _FORMATS:
        if version < since:
            for statement in schema.values():
                connection.execute(statement)
            _validate(connection, schema, tables, label, _objects(connection, schema, tables))
