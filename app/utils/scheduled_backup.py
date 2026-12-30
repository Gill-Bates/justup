#!/usr/bin/env python3
#
# app/utils/scheduled_backup.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Scheduled daily host-side backups: key derivation, rolling retention, and failure alerts."""

from __future__ import annotations

import base64
import logging
import os
import re
import shutil
import threading
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..db import notifications as notif_db
from ..db import sqlite as sqlite_db
from . import backup_pipeline, crypto, maintenance
from .backup import SCOPE_METRICS, SCOPE_SETTINGS, BackupError
from .backup_encryption import BACKUP_SUFFIX
from .constants import SettingKeys
from .time import utcnow

_log = logging.getLogger(__name__)

BACKUP_SUBDIR = "backup"
BACKUP_RETENTION_OPTIONS = (1, 7, 14, 21, 30)
BACKUP_RETENTION_DEFAULT = 30
BACKUP_MIN_FREE_BYTES = 100 * 1024 * 1024  # 100 MiB minimum free space to start a scheduled backup
BACKUP_WARN_FREE_BYTES = 500 * 1024 * 1024  # 500 MiB low-disk warning threshold in UI
SCHEDULED_BACKUP_HOUR_UTC = 3

# Strict filename pattern: prevents path traversal and limits retention/listing to our own files.
SCHEDULED_BACKUP_FILENAME_RE = re.compile(
    r"justup_backup_\d{8}_\d{6}_[a-f0-9]{8}\.jupbackup",
    re.ASCII,
)

_SCHEDULED_BACKUP_KEY_PURPOSE = b"justup-scheduled-backup-encryption"

# Shared guard so manual and scheduled backups never run concurrently.
_BACKUP_OPERATION_LOCK = threading.Lock()


class BackupBusyError(Exception):
    """Another backup or restore operation is already in progress."""


def try_acquire_backup_lock() -> bool:
    """Acquire the process-wide backup lock without blocking."""
    return _BACKUP_OPERATION_LOCK.acquire(blocking=False)


def release_backup_lock() -> None:
    """Release the process-wide backup lock."""
    _BACKUP_OPERATION_LOCK.release()


def backup_dir_for(data_dir: Path) -> Path:
    """Return ``data/backup`` creating it with 0700 permissions if absent."""
    directory = data_dir / BACKUP_SUBDIR
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def validate_scheduled_filename(filename: str) -> str:
    """Validate a scheduled backup filename against the strict pattern."""
    if not SCHEDULED_BACKUP_FILENAME_RE.fullmatch(filename):
        raise ValueError("Invalid backup filename")
    return filename


def derive_scheduled_backup_password() -> str:
    """Derive a deterministic encryption password from the installation key for scheduled backups."""
    key_bytes = crypto.derive_domain_keys(_SCHEDULED_BACKUP_KEY_PURPOSE)[0]
    return base64.urlsafe_b64encode(key_bytes).decode("ascii")


def iter_scheduled_backups(backup_dir: Path) -> list[Path]:
    """Return matching regular backup files sorted newest-first by mtime then name."""
    if not backup_dir.is_dir():
        return []
    entries: list[tuple[float, str, Path]] = []
    for path in backup_dir.iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        if not SCHEDULED_BACKUP_FILENAME_RE.fullmatch(path.name):
            continue
        try:
            entries.append((path.stat().st_mtime, path.name, path))
        except OSError:
            continue
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in entries]


def cleanup_expired_backups(backup_dir: Path, retention_days: int) -> int:
    """Delete expired scheduled backups, always keeping the newest good backup."""
    files = iter_scheduled_backups(backup_dir)
    if len(files) <= 1:
        return 0
    cutoff = time.time() - (retention_days * 86400)
    deleted = 0
    for path in files[1:]:
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                _log.info("Deleted expired scheduled backup: %s", path.name)
                deleted += 1
        except OSError as exc:
            _log.warning("Failed to delete expired scheduled backup %s: %s", path.name, exc)
    return deleted


def seconds_until_next_backup(*, now: datetime | None = None, min_gap: float = 0.0) -> float:
    """Return seconds until the next 03:00 UTC strictly more than ``min_gap`` seconds ahead."""
    now_utc = (now if now is not None else datetime.now(UTC)).astimezone(UTC)
    for offset in range(3):
        day = now_utc.date() + timedelta(days=offset)
        target = datetime(day.year, day.month, day.day, SCHEDULED_BACKUP_HOUR_UTC, tzinfo=UTC)
        delta = (target - now_utc).total_seconds()
        if delta > min_gap:
            return delta
    raise RuntimeError("No backup time found within three days")  # pragma: no cover


def read_scheduled_settings(conn) -> tuple[bool, str, int]:
    """Read ``(enabled, scope, retention_days)`` with safe defaults."""
    raw_enabled = sqlite_db.get_setting(conn, SettingKeys.BACKUP_SCHEDULED_ENABLED, "false")
    enabled = str(raw_enabled).strip().lower() in ("true", "1", "yes")
    scope = sqlite_db.get_setting(conn, SettingKeys.BACKUP_SCHEDULED_SCOPE, SCOPE_SETTINGS)
    if scope not in (SCOPE_SETTINGS, SCOPE_METRICS):
        scope = SCOPE_SETTINGS
    raw_retention = sqlite_db.get_setting(conn, SettingKeys.BACKUP_RETENTION_DAYS, str(BACKUP_RETENTION_DEFAULT))
    try:
        retention = int(raw_retention)
    except TypeError, ValueError:
        retention = BACKUP_RETENTION_DEFAULT
    if retention not in BACKUP_RETENTION_OPTIONS:
        retention = BACKUP_RETENTION_DEFAULT
    return enabled, scope, retention


def compute_backup_status(conn, data_dir: Path) -> dict:
    """Collect scheduled backup settings, disk stats, and stored file list."""
    enabled, scope, retention = read_scheduled_settings(conn)
    backup_dir = backup_dir_for(data_dir)
    files = iter_scheduled_backups(backup_dir)
    items: list[dict] = []
    total_size = 0
    for path in files:
        stat = path.stat()
        total_size += stat.st_size
        items.append(
            {
                "filename": path.name,
                "size_bytes": stat.st_size,
                "created_at": datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(),
            }
        )
    disk_free = shutil.disk_usage(backup_dir).free
    disk_warning = disk_free < BACKUP_WARN_FREE_BYTES or (total_size > 0 and disk_free < total_size * 2)
    return {
        "scheduled_enabled": enabled,
        "scheduled_scope": scope,
        "retention_days": retention,
        "last_backup_at": sqlite_db.get_setting(conn, SettingKeys.LAST_BACKUP_AT, None),
        "backup_count": len(items),
        "backup_size_bytes": total_size,
        "disk_free_bytes": disk_free,
        "disk_warning": disk_warning,
        "backups": items,
    }


def _fsync_file_and_dir(path: Path) -> None:
    with path.open("rb") as handle:
        os.fsync(handle.fileno())
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _record_failure_notification(db_path: Path, reason: str) -> None:
    """Notify admins once per failure episode so repeated failures do not flood the inbox."""
    conn = None
    try:
        conn = sqlite_db.connect(db_path)
        episode = sqlite_db.get_setting(conn, SettingKeys.BACKUP_FAILURE_EPISODE, "")
        if not episode:
            episode = utcnow().strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(4).hex()
            sqlite_db.set_setting(conn, SettingKeys.BACKUP_FAILURE_EPISODE, episode)
        notif_db.emit(
            conn,
            event_type="system.scheduled_backup.failed",
            category="security",
            severity="error",
            title="Scheduled backup failed",
            body=reason,
            idempotency_key=f"system.scheduled_backup.failed:{episode}",
            audience=notif_db.AUDIENCE_ADMINS,
        )
    except Exception as exc:  # noqa: BLE001 - best-effort notification must not mask the backup error
        _log.warning("Failed to record scheduled backup failure notification: %s", exc)
    finally:
        if conn is not None:
            sqlite_db.close_connection(conn)


def run_scheduled_backup(*, db_path: Path, data_dir: Path, expected_generation: int | None = None) -> dict:
    """Execute one scheduled backup if enabled, updating LAST_BACKUP_AT and rolling retention."""
    if not try_acquire_backup_lock():
        _log.warning("Scheduled backup skipped: another backup is already in progress")
        return {"skipped": True, "reason": "busy"}

    tmp_dest: Path | None = None
    try:
        generation = maintenance.current_generation() if expected_generation is None else expected_generation
        with maintenance.work_section(generation):
            conn = sqlite_db.connect(db_path)
            try:
                enabled, scope, retention = read_scheduled_settings(conn)
            finally:
                sqlite_db.close_connection(conn)

            if not enabled:
                return {"skipped": True, "reason": "disabled"}

            backup_dir = backup_dir_for(data_dir)
            disk_free = shutil.disk_usage(backup_dir).free
            if disk_free < BACKUP_MIN_FREE_BYTES:
                reason = f"Insufficient disk space: {disk_free // (1024 * 1024)} MiB free, need at least 100 MiB"
                _log.error("Scheduled backup aborted: %s", reason)
                _record_failure_notification(db_path, reason)
                return {"ok": False, "error": reason}

        now = utcnow()
        filename = f"justup_backup_{now.strftime('%Y%m%d_%H%M%S')}_{os.urandom(4).hex()}{BACKUP_SUFFIX}"
        tmp_dest = backup_dir / f".{filename}.tmp"
        final_dest = backup_dir / filename

        password = derive_scheduled_backup_password()
        backup_pipeline.create_backup_file(
            db_path=db_path,
            data_dir=data_dir,
            destination=tmp_dest,
            include_metrics=(scope == SCOPE_METRICS),
            password=password,
            expected_generation=generation,
        )
        with maintenance.work_section(generation):
            tmp_dest.chmod(0o600)
            _fsync_file_and_dir(tmp_dest)
            tmp_dest.replace(final_dest)
            tmp_dest = None
            _fsync_file_and_dir(final_dest)

            size_bytes = final_dest.stat().st_size
            conn = sqlite_db.connect(db_path)
            try:
                sqlite_db.set_setting(conn, SettingKeys.LAST_BACKUP_AT, now.isoformat())
                sqlite_db.set_setting(conn, SettingKeys.BACKUP_FAILURE_EPISODE, "")
            finally:
                sqlite_db.close_connection(conn)

            deleted = cleanup_expired_backups(backup_dir, retention)
        _log.info("Scheduled backup created: %s (%d bytes, %d expired deleted)", filename, size_bytes, deleted)
        return {"ok": True, "filename": filename, "size_bytes": size_bytes, "deleted_old_backups": deleted}
    except maintenance.MaintenanceActiveError:
        _log.warning("Scheduled backup postponed: restore in progress")
        return {"skipped": True, "reason": "maintenance"}
    except (BackupError, OSError) as exc:
        reason = str(exc)
        _log.error("Scheduled backup failed: %s", reason)
        try:
            with maintenance.work_section(generation):
                _record_failure_notification(db_path, reason)
        except maintenance.MaintenanceActiveError:
            _log.warning("Scheduled backup failure notification skipped: restore in progress")
        return {"ok": False, "error": reason}
    finally:
        if tmp_dest is not None:
            with suppress(OSError):
                tmp_dest.unlink()
        release_backup_lock()
