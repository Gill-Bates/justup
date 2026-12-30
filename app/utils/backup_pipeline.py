#!/usr/bin/env python3
#
# app/utils/backup_pipeline.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Create a backup: snapshot, check, clean up, compress, sign, encrypt.

Blocking; async callers run it via ``asyncio.to_thread``.
"""

from __future__ import annotations

import io
import logging
import sqlite3
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

from ..db import tsdb as tsdb_db
from . import maintenance
from .backup import (
    APP_DB_MEMBER,
    MANIFEST_PATH,
    METRICS_DAYS,
    SCOPE_METRICS,
    SCOPE_SETTINGS,
    SIGNATURE_PATH,
    BackupError,
    create_backup_manifest,
    describe_member,
    serialize_backup_manifest,
    sign_manifest,
    snapshot_database,
    validate_staged_database,
)
from .backup_encryption import encrypt_archive

_log = logging.getLogger(__name__)

# Sessions, lockouts, leases and undelivered or unfinished work must not come back with a restore:
# it would revive logins or send and run things a second time. Sent/failed history is kept.
_CLEANUP_STATEMENTS = (
    "DELETE FROM auth_tokens",
    "DELETE FROM login_attempts",
    "DELETE FROM scheduler_runs",
    "DELETE FROM target_locks",
    "DELETE FROM notification_queue WHERE status IN ('pending', 'processing')",
    "DELETE FROM alert_dispatch_outbox WHERE status = 'pending'",
    "DELETE FROM report_jobs WHERE status IN ('pending', 'processing')",
)


def create_backup_file(
    *,
    db_path: Path,
    data_dir: Path,
    destination: Path,
    include_metrics: bool,
    password: str,
    expected_generation: int | None = None,
) -> None:
    """Write an encrypted, signed backup to ``destination``; on any failure nothing is left there.

    Temporary files live in a private directory next to ``destination``.
    """
    with tempfile.TemporaryDirectory(prefix=".backup-work-", dir=destination.parent) as work_name:
        work = Path(work_name)
        files = {APP_DB_MEMBER: work / "justup.db"}
        # A work section keeps a restore from swapping the files while they are being read
        with maintenance.work_section(expected_generation):
            database = files[APP_DB_MEMBER]
            if not db_path.is_file():
                raise BackupError("Backup failed: application database data/sqlite/justup.db is missing")
            snapshot_database(db_path, database)
            _check_database(database)
            _clean_database(database)
            _check_database(database)
            if include_metrics:
                files.update(_snapshot_metrics(data_dir / "tsdb", database, work / "tsdb"))

        archive = work / "archive.tar.bz2"
        _write_archive(archive, database, files, SCOPE_METRICS if include_metrics else SCOPE_SETTINGS)
        encrypt_archive(archive, destination, password)


def _check_database(database: Path) -> None:
    """Integrity, foreign key, schema and stored secret checks of a snapshot."""
    try:
        validate_staged_database(database.parent, database.name)
    except BackupError as exc:
        _log.error("Backup check of the application database failed: %s", exc)
        raise BackupError(
            "Backup failed: the application database did not pass its checks. No backup was created."
        ) from exc


def _clean_database(database: Path) -> None:
    """Remove transient rows from the snapshot and compact it."""
    try:
        with closing(sqlite3.connect(database, isolation_level=None)) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN")
            for statement in _CLEANUP_STATEMENTS:
                conn.execute(statement)
            conn.execute("COMMIT")
            conn.execute("VACUUM")
            conn.execute("PRAGMA journal_mode = DELETE")
    except sqlite3.Error as exc:
        _log.error("Backup cleanup failed: %s", exc)
        raise BackupError("Backup failed: the database copy could not be cleaned up.") from exc


def _snapshot_metrics(tsdb_dir: Path, database: Path, dest: Path) -> dict[str, Path]:
    with closing(sqlite3.connect(database)) as conn:
        target_ids = {row[0] for row in conn.execute("SELECT id FROM targets")}
    try:
        tsdb_db.snapshot_tsdb(tsdb_dir, dest, max_age_days=METRICS_DAYS, target_ids=target_ids)
    except tsdb_db.DamagedMetricsError as exc:
        _log.error("Backup failed: %s (%s)", exc, type(exc.__cause__).__name__)
        raise BackupError(
            f"Backup failed: the {exc}. No backup was created. You can still create a backup with settings only."
        ) from exc
    return {f"data/tsdb/{path.name}": path for path in tsdb_db.target_files(dest).values()}


def _write_archive(archive: Path, database: Path, files: dict[str, Path], scope: str) -> None:
    members = [describe_member(name, path) for name, path in files.items()]
    manifest = serialize_backup_manifest(create_backup_manifest(database, scope=scope, members=members))
    with tarfile.open(archive, mode="w:bz2") as tar:
        for name, path in sorted(files.items()):
            tar.add(path, arcname=name)
        for name, content in ((MANIFEST_PATH, manifest), (SIGNATURE_PATH, sign_manifest(manifest))):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
