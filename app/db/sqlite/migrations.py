#!/usr/bin/env python3
#
# app/db/sqlite/migrations.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""SQLite schema validation and Greenfield initialization."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from typing import NamedTuple

from .connection import BUSY_TIMEOUT_MS, ensure_wal_mode, transaction
from .layout import (
    _SAFE_HINT,
    _SQLITE_CORRUPT_CODES,
    _database_file,
    _drift_error,
    _layout_problems,
    expected_triggers,
    normalise_trigger_sql,
)
from .schema import (
    SCHEMA_CORRUPT,
    SCHEMA_FUTURE,
    SCHEMA_NO_MIGRATION_PATH,
    SCHEMA_UNVERSIONED,
    SCHEMA_VERSION,
    IncompatibleSchemaError,
    _create_baseline_schema,
    _ensure_recipient_triggers,
    _ensure_unique_recipient_phone,
    get_schema_version,
)
from .users import ensure_user_recipients

_log = logging.getLogger("app.db.sqlite")


class Migration(NamedTuple):
    """Retained import shape; this release does not execute migration steps."""

    version: int
    description: str
    apply: Callable[[sqlite3.Connection], None]
    foreign_keys_off: bool = False


LEGACY_SCHEMA_VERSION = 10
MIGRATIONS: tuple[Migration, ...] = ()


def check_schema_compatibility(conn: sqlite3.Connection) -> int:
    """Read-only validation of an empty or current database in one snapshot.

    Unsupported versions are rejected without changing connection PRAGMAs or database contents.
    Missing recipient triggers remain repairable; existing trigger definitions must match the current schema.
    """
    owns_snapshot = not conn.in_transaction
    try:
        if owns_snapshot:
            conn.execute("BEGIN")
        version = get_schema_version(conn)
        where = f"Cannot use database {_database_file(conn)}"
        if version == 0:
            if conn.execute("SELECT 1 FROM sqlite_schema WHERE name NOT LIKE 'sqlite\\_%' ESCAPE '\\'").fetchone():
                raise IncompatibleSchemaError(
                    f"{where}: it contains schema objects but no schema version (unversioned database); "
                    f"the data was left untouched. {_SAFE_HINT}",
                    kind=SCHEMA_UNVERSIONED,
                    version=version,
                )
        elif version != SCHEMA_VERSION:
            kind = SCHEMA_FUTURE if version > SCHEMA_VERSION else SCHEMA_NO_MIGRATION_PATH
            raise IncompatibleSchemaError(
                f"{where}: its schema version is {version}, but this release supports only {SCHEMA_VERSION}; "
                f"database migration is not supported. {_SAFE_HINT}",
                kind=kind,
                version=version,
            )
        else:
            diffs = _layout_problems(conn)
            wanted = expected_triggers()
            for name, sql in conn.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'trigger'"):
                if name not in wanted or normalise_trigger_sql(sql) != wanted[name]:
                    diffs.append(f"trigger {name}: differs from the current schema")
            if diffs:
                raise _drift_error(conn, version, diffs)
            if any(row[0] != "ok" for row in conn.execute("PRAGMA integrity_check")):
                raise IncompatibleSchemaError(
                    f"{where}: its integrity check failed. {_SAFE_HINT}", kind=SCHEMA_CORRUPT, version=version
                )
            if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise _drift_error(conn, version, ["foreign key violations"])
        return version
    except sqlite3.DatabaseError as exc:
        if (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF in _SQLITE_CORRUPT_CODES:
            raise IncompatibleSchemaError(
                f"Cannot use database {_database_file(conn)}: it is not a readable SQLite database ({exc}). "
                + _SAFE_HINT,
                kind=SCHEMA_CORRUPT,
            ) from exc
        raise
    finally:
        if owns_snapshot and conn.in_transaction:
            conn.rollback()


def _missing_migrations(current: int) -> bool:
    """Unsupported versions have no migration path, regardless of the retained registry."""
    return current not in (0, SCHEMA_VERSION)


def init_schema(conn: sqlite3.Connection) -> None:
    """Create the baseline or initialize an already validated current database.

    Creation and the version stamp share an immediate transaction. Revalidation under the write lock
    prevents a concurrent initializer from creating or stamping the baseline twice.
    """
    current = check_schema_compatibility(conn)
    if current == 0:
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    elif int(conn.execute("PRAGMA auto_vacuum").fetchone()[0]) == 0:
        _log.info("Database has auto_vacuum=0; free pages are not returned incrementally (no automatic VACUUM)")
    # Concurrent WAL mode changes can return SQLITE_BUSY without invoking the connection's busy handler.
    deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
    max_attempts = 1 + BUSY_TIMEOUT_MS // 50
    for attempt in range(max_attempts):
        try:
            ensure_wal_mode(conn)
            break
        except sqlite3.OperationalError as exc:
            remaining = deadline - time.monotonic()
            if (
                (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF != sqlite3.SQLITE_BUSY
                or remaining <= 0
                or attempt == max_attempts - 1
            ):
                raise
            time.sleep(min(0.05, remaining))
    with transaction(conn, immediate=True):
        locked = check_schema_compatibility(conn)
        if locked != current:
            _log.info("Schema changed from version %d to %d while waiting for the write lock", current, locked)
        if locked == 0:
            _create_baseline_schema(conn)
            if diffs := _layout_problems(conn):
                raise _drift_error(conn, locked, diffs)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        else:
            _ensure_unique_recipient_phone(conn)
            _ensure_recipient_triggers(conn)
            if healed := ensure_user_recipients(conn):
                _log.warning("Created a missing recipient for %d user(s); the database was changed directly", healed)
    conn.execute("PRAGMA optimize")
