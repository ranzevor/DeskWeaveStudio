"""Versioned workspace tables for input, pause, resume, backup, assets and drafts."""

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


def _uuid4(column):
    return (
        f"typeof({column})='text' AND length({column})=32 AND instr({column},char(0))=0 "
        f"AND {column} NOT GLOB '*[^a-f0-9]*' AND substr({column},13,1)='4' "
        f"AND substr({column},17,1) IN ('8','9','a','b')"
    )


def _positive(column):
    return f"typeof({column})='integer' AND {column} BETWEEN 1 AND 9007199254740991"


def _timestamp(column):
    return (
        f"typeof({column})='text' AND length({column})=20 AND instr({column},char(0))=0 "
        f"AND strftime('%Y-%m-%dT%H:%M:%SZ',{column},'+0 days') IS {column}"
    )


_OPERATION = {
    "operation": (
        "CREATE TABLE operation ("
        f"id TEXT PRIMARY KEY NOT NULL CHECK({_uuid4('id')}),"
        "method TEXT NOT NULL CHECK(method='workspace.backup'),"
        f"workspace_id TEXT NOT NULL CHECK({_identifier('workspace_id')}),"
        f"owner_client_id TEXT NOT NULL CHECK({_identifier('owner_client_id')}),"
        f"authorization_ref TEXT NOT NULL CHECK({_identifier('authorization_ref')}),"
        f"authorization_version INTEGER NOT NULL CHECK({_positive('authorization_version')}),"
        f"params_hash TEXT NOT NULL CHECK({_hash('params_hash')}),"
        f"backup_id TEXT NOT NULL UNIQUE CHECK({_uuid4('backup_id')}),"
        f"output_ref TEXT NOT NULL CHECK({_hash('output_ref')}),"
        "state TEXT NOT NULL CHECK(state IN "
        "('queued','running','cancelling','succeeded','failed','cancelled','uncertain')),"
        f"state_version INTEGER NOT NULL CHECK({_positive('state_version')}),"
        "effect_stage TEXT NOT NULL CHECK(effect_stage IN "
        "('queued','copying','publishing','published')),"
        f"checkpoint_hash TEXT NOT NULL CHECK({_hash('checkpoint_hash')}),"
        f"result_hash TEXT CHECK(result_hash IS NULL OR ({_hash('result_hash')})),"
        f"error_hash TEXT CHECK(error_hash IS NULL OR ({_hash('error_hash')})),"
        "cancel_requested_at TEXT CHECK(cancel_requested_at IS NULL OR "
        f"({_timestamp('cancel_requested_at')})),"
        f"created_at TEXT NOT NULL CHECK({_timestamp('created_at')}),"
        f"finished_at TEXT CHECK(finished_at IS NULL OR ({_timestamp('finished_at')})),"
        "CHECK((result_hash IS NOT NULL)=(state='succeeded')),"
        "CHECK((error_hash IS NOT NULL)=(state IN ('failed','cancelled','uncertain'))),"
        "CHECK((finished_at IS NOT NULL)=(state IN ('succeeded','failed','cancelled'))))"
    ),
    "operation_state": "CREATE INDEX operation_state ON operation(state,id)",
    "object_event": (
        "CREATE TABLE object_event ("
        "scope TEXT NOT NULL CHECK(scope='operation'),"
        "object_id TEXT NOT NULL REFERENCES operation(id),"
        f"seq INTEGER NOT NULL CHECK({_positive('seq')}),"
        "kind TEXT NOT NULL CHECK(kind='operation.state.changed'),"
        f"payload_hash TEXT NOT NULL CHECK({_hash('payload_hash')}),"
        f"occurred_at TEXT NOT NULL CHECK({_timestamp('occurred_at')}),"
        "PRIMARY KEY(scope,object_id,seq))"
    ),
}

_ASSET_DELETION = {
    "asset_tombstone": (
        "CREATE TABLE asset_tombstone ("
        # Asset identifiers can contain NUL. SQLite length(text) stops at NUL,
        # so the full character count is checked again when reading the receipt.
        "asset_id TEXT PRIMARY KEY NOT NULL CHECK(typeof(asset_id)='text' "
        "AND asset_id<>'' AND length(asset_id)<=256),"
        "current_version TEXT NOT NULL CHECK(typeof(current_version)='text' "
        "AND current_version<>'' AND length(current_version)<=256),"
        f"removed_version_count INTEGER NOT NULL CHECK({_positive('removed_version_count')}),"
        f"deleted_at TEXT NOT NULL CHECK({_timestamp('deleted_at')}))"
    ),
}


def _edit_version(column):
    return f"typeof({column})='integer' AND {column} BETWEEN 0 AND 9007199254740991"


_DRAFT_OWNER = (
    "workflow_id TEXT NOT NULL CHECK(typeof(workflow_id)='text' AND workflow_id<>'' "
    "AND length(workflow_id)<=256),"
    "editor_id TEXT NOT NULL CHECK(typeof(editor_id)='text' AND editor_id<>'' "
    "AND length(editor_id)<=256),"
    "owner_principal TEXT NOT NULL CHECK(typeof(owner_principal)='text' AND owner_principal<>'' "
    "AND length(owner_principal)<=128),"
    f"authorization_version INTEGER NOT NULL CHECK({_positive('authorization_version')}),"
)

_DRAFT_REF = (
    "FOREIGN KEY(workflow_id,editor_id) REFERENCES draft(workflow_id,editor_id) ON DELETE CASCADE"
)

_DRAFTS = {
    "draft": (
        "CREATE TABLE draft ("
        f"{_DRAFT_OWNER}"
        "base_revision TEXT REFERENCES revision(id),"
        f"edit_version INTEGER NOT NULL CHECK({_edit_version('edit_version')}),"
        f"source_hash TEXT NOT NULL CHECK({_hash('source_hash')}),"
        f"model_hash TEXT CHECK(model_hash IS NULL OR ({_hash('model_hash')})),"
        "model_edit_version INTEGER CHECK(model_edit_version IS NULL OR "
        f"({_edit_version('model_edit_version')})),"
        "validation_state TEXT NOT NULL CHECK(validation_state IN ('valid','invalid')),"
        f"diagnostics_hash TEXT NOT NULL CHECK({_hash('diagnostics_hash')}),"
        f"saved_at TEXT NOT NULL CHECK({_timestamp('saved_at')}),"
        "PRIMARY KEY(workflow_id,editor_id),"
        "CHECK((model_hash IS NULL)=(model_edit_version IS NULL)),"
        "CHECK((validation_state='valid' AND model_edit_version IS edit_version) OR "
        "(validation_state='invalid' AND "
        "(model_edit_version IS NULL OR model_edit_version<edit_version))))"
    ),
    "draft_tombstone": (
        "CREATE TABLE draft_tombstone ("
        f"{_DRAFT_OWNER}"
        f"discarded_version INTEGER NOT NULL CHECK({_edit_version('discarded_version')}),"
        "request_key TEXT NOT NULL CHECK(typeof(request_key)='text' AND request_key<>'' "
        "AND length(request_key)<=128),"
        f"discarded_at TEXT NOT NULL CHECK({_timestamp('discarded_at')}),"
        f"retain_until TEXT NOT NULL CHECK({_timestamp('retain_until')}),"
        "PRIMARY KEY(workflow_id,editor_id),"
        "CHECK(retain_until>=strftime('%Y-%m-%dT%H:%M:%SZ',discarded_at,'+1 day')))"
    ),
    "draft_asset_ref": (
        "CREATE TABLE draft_asset_ref (workflow_id TEXT NOT NULL,editor_id TEXT NOT NULL,"
        "asset_version TEXT NOT NULL REFERENCES asset_version(id),"
        f"PRIMARY KEY(workflow_id,editor_id,asset_version),{_DRAFT_REF})"
    ),
    "draft_asset_target": "CREATE INDEX draft_asset_target ON draft_asset_ref(asset_version)",
    "draft_workflow_ref": (
        "CREATE TABLE draft_workflow_ref (workflow_id TEXT NOT NULL,editor_id TEXT NOT NULL,"
        "target_revision TEXT NOT NULL REFERENCES revision(id),"
        f"PRIMARY KEY(workflow_id,editor_id,target_revision),{_DRAFT_REF})"
    ),
    "draft_workflow_target": (
        "CREATE INDEX draft_workflow_target ON draft_workflow_ref(target_revision)"
    ),
}

DRAFT_TABLES = ("draft", "draft_tombstone", "draft_asset_ref", "draft_workflow_ref")

_FORMATS = (
    (8, _SCHEMA, {"effect_intent": ["u"], "run_effect_version": ["c", "pk"]}, "输入段"),
    (9, _PAUSE, {"pause_record": ["c", "pk"], "resume_plan": ["pk"]}, "暂停与继续"),
    (10, _OPERATION, {"operation": ["pk", "u"], "object_event": ["pk"]}, "作业与事件"),
    (11, _ASSET_DELETION, {"asset_tombstone": ["pk"]}, "资产删除"),
    (12, _DRAFTS, {table: ["pk"] for table in DRAFT_TABLES}, "草稿"),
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


def check_versioned_schema(connection):
    # Check names before dropping any old query tables, indexes or triggers.
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    for since, schema, tables, label in _FORMATS:
        objects = _objects(connection, schema, tables)
        if version >= since:
            _validate(connection, schema, tables, label, objects)
        elif objects:
            raise DeskWeaveError("STORAGE_CORRUPT", f"旧版工作空间中已有同名的{label}对象。")


def initialize_versioned_schema(connection):
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    for since, schema, tables, label in _FORMATS:
        if version < since:
            for statement in schema.values():
                connection.execute(statement)
            _validate(connection, schema, tables, label, _objects(connection, schema, tables))
