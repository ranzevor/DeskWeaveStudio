"""Retire unreferenced asset bytes while a freshly opened writer is still exclusive."""

from __future__ import annotations

import re
import sqlite3
import time

from deskweave.adapters.asset_tombstones import check_deletions
from deskweave.adapters.backup import _check_workspace, _descriptor
from deskweave.adapters.backup_files import _version, layout, transfer
from deskweave.adapters.backup_snapshot import _check_structure, _check_version, references
from deskweave.adapters.blobs import MAX_BLOB
from deskweave.errors import DeskWeaveError


def _candidates(db, checkpoint):
    # Only a committed asset version registers chunks. Deletion removes all
    # versions in the same transaction as its tombstone, leaving their chunks.
    # Neither a bare object file nor a failed put registers a candidate.
    orphaned = {
        name
        for (name,) in db.execute(
            "SELECT content_hash FROM blob_chunk EXCEPT SELECT content_hash FROM asset_version"
        )
        if type(name) is str and re.fullmatch("[0-9a-f]{64}", name)
    }
    if not orphaned:
        return ()
    version = _check_version(db)
    _check_structure(db, version)
    check_deletions(db, version, checkpoint)
    # Each insert consumes one sequence number. If any missing versions
    # cannot be accounted for by committed deletions, defer reclamation.
    published, live, removed = db.execute(
        "SELECT (SELECT seq FROM sqlite_sequence WHERE name='asset_version'), "
        "(SELECT count(*) FROM asset_version), "
        "(SELECT sum(removed_version_count) FROM asset_tombstone)"
    ).fetchone()
    if (
        not removed
        or published != live + removed
        or len(orphaned) > removed
        or db.execute("PRAGMA foreign_key_check").fetchone()
    ):
        return ()
    # Other document owners can address exactly the same bytes. Share the
    # backup reference inventory, including historical frames and live drafts.
    for identity, _, _ in references(db):
        checkpoint()
        orphaned.discard(identity)
    return sorted(orphaned)


def _verify(workspace, db, source, name, remaining):
    directory = source.content
    chunks = db.execute(
        "SELECT position,sha256 FROM blob_chunk WHERE content_hash=? ORDER BY position", (name,)
    )
    chunks.row_factory = None
    verified = {}
    try:
        _, size = transfer(
            directory,
            name,
            workspace.check_deadline,
            expected=name,
            maximum=remaining,
            chunks=chunks,
            verified=verified,
        )
    except FileNotFoundError:
        # A restored backup omits unreferenced bytes. An interrupted pass can
        # also leave only the index when the unlink preceded the SQLite commit.
        _check_workspace(workspace, source)
        return 0, None
    return size, verified[name]


def _remove(workspace, source, name, version):
    def unchanged(stream):
        _check_workspace(workspace, source)
        _descriptor(source, "workspace.json", workspace.id)
        workspace.check_deadline()
        return _version(stream) == version

    if not source.content.remove_verified(name, matches=unchanged):
        return False
    source.content.sync()
    return True


def reclaim_on_open(workspace, open_deadline):
    # No published session or object writer can exist yet. The previous owner
    # keeps its engine lock until even a concurrently closing backup unpins.
    # Leave at least half the remaining startup time to the rest of the launch.
    deadline = None if open_deadline is None else (time.monotonic() + open_deadline) / 2
    try:
        with workspace.transaction(deadline=deadline, isolated=True) as db:
            candidates = _candidates(db, workspace.check_deadline)
            if not candidates:
                return
            with layout(workspace.path) as source:
                _check_workspace(workspace, source)
                _descriptor(source, "workspace.json", workspace.id)
                remaining = MAX_BLOB
                for name in candidates:
                    if not remaining:
                        break
                    workspace.check_deadline()
                    try:
                        size, version = _verify(workspace, db, source, name, remaining)
                        if version is not None:
                            # An unlink can succeed even when the directory sync fails.
                            # Charge its size before trying, and keep the index on error.
                            remaining -= size
                            if not _remove(workspace, source, name, version):
                                continue
                    except (DeskWeaveError, OSError):
                        # A locked, damaged or replaced object stays indexed.
                        continue
                    db.execute("DELETE FROM blob_chunk WHERE content_hash=?", (name,))
    except (DeskWeaveError, OSError, sqlite3.Error):
        # Cleanup is deferred. Never publish a writer with an unfinished rollback.
        if workspace._connection.in_transaction:
            raise
