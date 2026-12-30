#!/usr/bin/env python3
#
# app/utils/backup_restore.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Swap a validated backup into the data directory, with metrics rules, rollback and crash recovery.

All functions are blocking. A restore works in one directory below ``data_dir``: the extracted backup
(``new``), the replaced originals (``old``) and a journal of the renames written before the first one.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ..db import tsdb as tsdb_db
from .backup import APP_DB_RELPATH, METRICS_DAYS, SQLITE_SIDE_SUFFIXES
from .constants import SettingKeys

_log = logging.getLogger(__name__)

_WORKSPACE_PREFIX = ".restore-"
_JOURNAL = "journal.json"
_COMMITTED = "committed"
# Metrics files of a target the restored database does not have under that id are kept here.
RETIRED_METRICS_DIR = "tsdb-retired"


class RestoreFailedError(Exception):
    """Applying the restore failed; ``rolled_back`` tells whether the original data was restored."""

    def __init__(self, message: str, *, rolled_back: bool, rollback_dir: Path | None = None) -> None:
        super().__init__(message)
        self.rolled_back = rolled_back
        self.rollback_dir = rollback_dir


@dataclass(frozen=True)
class RestoreResult:
    """Targets whose live metrics were kept and whose metrics came from the backup."""

    metrics_kept: int
    metrics_filled: int


@contextmanager
def restore_workspace(data_dir: Path) -> Iterator[Path]:
    """A private directory for one restore; kept only while it may hold the sole original data."""
    data_dir.mkdir(parents=True, exist_ok=True)
    workspace = data_dir / f"{_WORKSPACE_PREFIX}{os.urandom(8).hex()}"
    workspace.mkdir(mode=0o700)
    try:
        yield workspace
    finally:
        if not _needs_recovery(workspace):
            shutil.rmtree(workspace, ignore_errors=True)


def _needs_recovery(workspace: Path) -> bool:
    return (workspace / _JOURNAL).exists() and not (workspace / _COMMITTED).exists()


def recover_interrupted_restore(data_dir: Path) -> None:
    """Undo a restore that was killed or could not roll back, then drop finished workspaces.

    Raises when the originals cannot be moved back: the application must not start on a partial swap.
    """
    for workspace in sorted(data_dir.glob(f"{_WORKSPACE_PREFIX}*")):
        if _needs_recovery(workspace):
            _log.warning("Undoing an interrupted restore from %s", workspace)
            _undo(data_dir, workspace)
        shutil.rmtree(workspace)


def apply_restore(extracted_data: Path, data_dir: Path, *, created_at: datetime) -> RestoreResult:
    """Swap the database and the metrics files as one unit.

    ``extracted_data`` must be inside a ``restore_workspace``; writers and database users must be quiesced.
    """
    workspace = next(path for path in extracted_data.parents if path.name.startswith(_WORKSPACE_PREFIX))
    live_tsdb = data_dir / "tsdb"
    old = workspace / "old"
    moves: list[tuple[Path, Path]] = []
    kept = filled = 0

    staged_db = extracted_data / APP_DB_RELPATH
    try:
        moves_needed = _plan_metrics(extracted_data, data_dir, staged_db, created_at)
        for target_id, keep, install, retire in moves_needed:
            name = f"target-{target_id}.db"
            if keep:
                kept += 1
                continue
            destination = data_dir / RETIRED_METRICS_DIR if retire else old / "tsdb"
            prefix = f"{workspace.name.removeprefix(_WORKSPACE_PREFIX)}_" if retire else ""
            # Side files follow their database; stale ones must not attach to the installed file.
            moves.extend(
                (live_tsdb / f"{name}{suffix}", destination / f"{prefix}{name}{suffix}")
                for suffix in ("", *SQLITE_SIDE_SUFFIXES)
                if os.path.lexists(live_tsdb / f"{name}{suffix}")
            )
            if install is not None:
                moves.append((install, live_tsdb / name))
                filled += 1

        live_sqlite = data_dir / APP_DB_RELPATH.parent
        if os.path.lexists(live_sqlite):
            moves.append((live_sqlite, old / "sqlite"))
        moves.append((staged_db.parent, live_sqlite))

        for directory in {destination.parent for _source, destination in moves}:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_journal(workspace, data_dir, moves)
    except Exception as exc:
        _log.error("Restore failed before the swap: %s", exc)
        raise RestoreFailedError("restore failed", rolled_back=True) from exc

    try:
        for source, destination in moves:
            _rename(source, destination)
        _fsync_dirs(moves)
        _write_durably(workspace / _COMMITTED, b"")
    except Exception as exc:
        _log.error("Restore failed during the swap: %s. Attempting rollback...", exc)
        try:
            _undo(data_dir, workspace)
        except Exception as rollback_error:
            _log.critical("ROLLBACK FAILED: %s. Manual intervention required!", rollback_error)
            raise RestoreFailedError("rollback failed", rolled_back=False, rollback_dir=workspace) from rollback_error
        (workspace / _JOURNAL).unlink()
        raise RestoreFailedError("restore failed", rolled_back=True) from exc
    _log.info("Restore applied: metrics kept for %d target(s), filled for %d", kept, filled)
    return RestoreResult(metrics_kept=kept, metrics_filled=filled)


def _plan_metrics(
    extracted_data: Path, data_dir: Path, staged_db: Path, created_at: datetime
) -> list[tuple[int, bool, Path | None, bool]]:
    """Decide per restored target: ``(id, keep, file to install, retire the live file)``.

    Also records in the staged database who owns live files it has no target for, and keeps their
    ids from being handed out again. Both are derived from the disk, so a repeated restore agrees.
    """
    live_files = tsdb_db.target_files(data_dir / "tsdb")
    backup_files = tsdb_db.target_files(extracted_data / "tsdb")
    live_owners = _read_owners(data_dir / APP_DB_RELPATH)
    plan: list[tuple[int, bool, Path | None, bool]] = []
    with closing(sqlite3.connect(staged_db, isolation_level=None)) as conn:
        restored = {int(row[0]): str(row[1]) for row in conn.execute("SELECT id, created_at FROM targets")}
        for target_id, created in sorted(restored.items()):
            live = live_files.get(target_id)
            backup = backup_files.get(target_id)
            if live is None:
                if backup is not None:
                    plan.append((target_id, False, backup, False))
                continue
            if live_owners.get(target_id) != created:
                plan.append((target_id, False, backup, True))
                continue
            samples = tsdb_db.has_samples(live, since=created_at - timedelta(days=METRICS_DAYS), until=created_at)
            if samples or backup is None or (samples is False and not tsdb_db.has_samples(backup)):
                plan.append((target_id, True, None, False))
            else:
                plan.append((target_id, False, backup, samples is False))

        orphans = {
            str(target_id): live_owners[target_id]
            for target_id in sorted(live_files.keys() - restored.keys())
            if target_id in live_owners
        }
        conn.execute("BEGIN")
        conn.execute("DELETE FROM settings WHERE key = ?", (SettingKeys.METRICS_FILE_OWNERS,))
        if orphans:
            conn.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?)",
                (SettingKeys.METRICS_FILE_OWNERS, json.dumps(orphans), created_at.isoformat()),
            )
        highest = max(live_files, default=0)
        if highest:
            updated = conn.execute(
                "UPDATE sqlite_sequence SET seq = max(seq, ?) WHERE name = 'targets'", (highest,)
            ).rowcount
            if not updated:
                conn.execute("INSERT INTO sqlite_sequence(name, seq) VALUES ('targets', ?)", (highest,))
        conn.execute("COMMIT")
    return plan


def _read_owners(database: Path) -> dict[int, str]:
    """Target id -> created_at as far as the live database knows; empty if it cannot be read."""
    if not database.is_file():
        return {}
    try:
        with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=rw", uri=True)) as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (SettingKeys.METRICS_FILE_OWNERS,)
            ).fetchone()
            owners = {int(key): str(value) for key, value in (json.loads(row[0]) if row else {}).items()}
            owners.update((int(key), str(value)) for key, value in conn.execute("SELECT id, created_at FROM targets"))
            return owners
    except (sqlite3.Error, ValueError, AttributeError) as exc:
        _log.warning("Live database cannot be read, metrics owners are unknown: %s", exc)
        return {}


def _rename(source: Path, destination: Path) -> None:
    """Atomic rename on one filesystem; never falls back to copy (fails with EXDEV instead)."""
    source.replace(destination)


def _write_durably(path: Path, content: bytes) -> None:
    temporary = path.with_name(f"{path.name}.tmp")
    with temporary.open("wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)
    _fsync_dir(path.parent)


def _fsync_dir(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_dirs(moves: list[tuple[Path, Path]]) -> None:
    for directory in {path.parent for move in moves for path in move}:
        _fsync_dir(directory)


def _write_journal(workspace: Path, data_dir: Path, moves: list[tuple[Path, Path]]) -> None:
    relative = [[str(path.relative_to(data_dir)) for path in move] for move in moves]
    _write_durably(workspace / _JOURNAL, json.dumps(relative).encode("utf-8"))
    _fsync_dir(data_dir)


def _undo(data_dir: Path, workspace: Path) -> None:
    """Reverse the performed renames; raise unless every original is back in place."""
    moves = [(data_dir / a, data_dir / b) for a, b in json.loads((workspace / _JOURNAL).read_bytes())]
    failures: list[OSError] = []
    for source, destination in reversed(moves):
        try:
            if not os.path.lexists(destination):
                continue
            # Startup recreates empty data directories before the recovery runs.
            if source.is_dir() and not any(source.iterdir()):
                source.rmdir()
            if not os.path.lexists(source):
                _rename(destination, source)
        except OSError as exc:  # keep undoing the remaining moves
            failures.append(exc)
    if failures:
        raise failures[0]
    stranded = [b for a, b in moves if not a.is_relative_to(workspace) and os.path.lexists(b)]
    if stranded:
        raise OSError(f"Original data could not be moved back, kept at {stranded[0]}")
