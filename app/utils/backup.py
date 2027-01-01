#!/usr/bin/env python3
#
# app/utils/backup.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Signed backup archive format, safe validation and extraction.

All functions here are blocking; async callers run them via ``asyncio.to_thread``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import sqlite3
import tarfile
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from gillbates_sqlite_toolkit import SqliteToolkitError, backup_to, connect

from ..db import sqlite as sqlite_db
from .crypto import decrypt_secret, derive_domain_keys

_log = logging.getLogger(__name__)

SCOPE_SETTINGS = "settings"
SCOPE_METRICS = "settings_metrics_7d"
METRICS_DAYS = 7
# The application database below the archive's "data" root and below a staging directory.
APP_DB_RELPATH = PurePosixPath("sqlite/justup.db")
APP_DB_MEMBER = (PurePosixPath("data") / APP_DB_RELPATH).as_posix()
# Schema object categories of manifest format_version 1; a new set needs a new format version.
SCHEMA_CATEGORIES_V1 = ("tables", "indexes", "views", "triggers")

MAX_BACKUP_UPLOAD_BYTES = 10 * 1024 * 1024 * 1024  # compressed upload
MAX_UNPACKED_BYTES = 40 * 1024 * 1024 * 1024  # sum of member sizes
MAX_MEMBERS = 500_000
MAX_MANIFEST_BYTES = 16 * 1024 * 1024  # lists every member
MANIFEST_PATH = "data/backup-manifest.json"
SIGNATURE_PATH = "data/backup-manifest.sig"
METRICS_MEMBER_RE = re.compile(r"data/tsdb/target-([1-9][0-9]*)\.db\Z")
_SIGNATURE_PURPOSE = b"justup-backup-signature"

SQLITE_SIDE_SUFFIXES = ("-wal", "-shm", "-journal")  # a snapshot is self-contained; side files never belong in a backup
_SHA256_RE = re.compile(r"[a-f0-9]{64}\Z")


def _connect_snapshot_readonly(db_file: Path) -> sqlite3.Connection:
    """Open a snapshot read-only and immutable, so inspecting it can neither write nor create side files."""
    return sqlite3.connect(f"{db_file.resolve().as_uri()}?mode=ro&immutable=1", uri=True)


def _canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def sign_manifest(raw: bytes) -> bytes:
    """Return the hex HMAC-SHA256 of the manifest bytes under the installation's signing key."""
    return hmac.new(derive_domain_keys(_SIGNATURE_PURPOSE)[0], raw, hashlib.sha256).hexdigest().encode("ascii")


def describe_member(path: str, file: Path) -> dict[str, object]:
    """Manifest entry of one archive member."""
    with file.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    return {"path": path, "size": file.stat().st_size, "sha256": digest}


def _schema_metadata(conn: sqlite3.Connection) -> tuple[int, dict[str, list[dict[str, str]]]]:
    schema_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    objects: dict[str, list[dict[str, str]]] = {name: [] for name in SCHEMA_CATEGORIES_V1}
    for kind, name, table_name, definition in conn.execute(
        """
        SELECT type, name, tbl_name, sql
        FROM sqlite_schema
        WHERE type IN ('table', 'index', 'view', 'trigger')
          AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'
        ORDER BY type, name
        """
    ):
        if definition is None:
            continue
        objects[f"{kind}s" if kind != "index" else "indexes"].append(
            {
                "name": name,
                "table": table_name,
                "definition_sha256": hashlib.sha256(definition.encode("utf-8")).hexdigest(),
            }
        )
    return schema_version, objects


def create_backup_manifest(db_file: Path, *, scope: str, members: list[dict[str, object]]) -> dict[str, object]:
    """Describe the actual application schema without exporting table data."""
    from .version import get_build_info, get_version

    try:
        conn = _connect_snapshot_readonly(db_file)
        try:
            schema_version, schema = _schema_metadata(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise BackupError("Backup failed: could not read the SQLite snapshot schema") from exc
    schema_digest = hashlib.sha256(_canonical_json({"schema_version": schema_version, "schema": schema})).hexdigest()
    return {
        "format_version": 1,
        "application": {"name": "justup", "version": get_version(), "build_id": get_build_info()},
        "database": {
            "engine": "sqlite",
            "schema_version": schema_version,
            "schema_sha256": schema_digest,
            "schema": schema,
        },
        "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "scope": scope,
        "members": sorted(members, key=lambda entry: entry["path"]),
    }


def serialize_backup_manifest(manifest: dict[str, object]) -> bytes:
    """Return the deterministic UTF-8 bytes that are stored and signed."""
    return _canonical_json(manifest) + b"\n"


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def validate_backup_manifest(raw: bytes) -> dict[str, object]:
    """Parse and validate the bounded, versioned backup format contract."""
    if len(raw) > MAX_MANIFEST_BYTES:
        raise BackupError("Backup corrupt! Cannot be imported. (Manifest exceeds the size limit)")
    try:
        manifest = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_json_keys)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise BackupError("Backup corrupt! Cannot be imported. (Manifest is invalid JSON)") from exc
    fields = {"format_version", "application", "database", "created_at", "scope", "members"}
    if not isinstance(manifest, dict) or set(manifest) != fields:
        raise BackupError("Backup corrupt! Cannot be imported. (Manifest fields are invalid)")
    if type(manifest["format_version"]) is not int or manifest["format_version"] != 1:
        raise BackupError("Backup incompatible! Manifest format version is not supported.")
    application = manifest["application"]
    if (
        not isinstance(application, dict)
        or set(application) != {"name", "version", "build_id"}
        or application.get("name") != "justup"
        or not all(isinstance(application.get(key), str) and application[key] for key in ("version", "build_id"))
        or len(application["version"]) > 128
        or len(application["build_id"]) > 128
    ):
        raise BackupError("Backup corrupt! Cannot be imported. (Application metadata is invalid)")
    database = manifest["database"]
    if (
        not isinstance(database, dict)
        or set(database) != {"engine", "schema_version", "schema_sha256", "schema"}
        or database.get("engine") != "sqlite"
        or type(database.get("schema_version")) is not int
        or database["schema_version"] < 1
        or not isinstance(database.get("schema_sha256"), str)
        or not _SHA256_RE.fullmatch(database["schema_sha256"])
    ):
        raise BackupError("Backup corrupt! Cannot be imported. (Database metadata is invalid)")
    schema = database["schema"]
    categories = SCHEMA_CATEGORIES_V1
    if not isinstance(schema, dict) or set(schema) != set(categories):
        raise BackupError("Backup corrupt! Cannot be imported. (Schema metadata is invalid)")
    for category in categories:
        entries = schema[category]
        if not isinstance(entries, list):
            raise BackupError("Backup corrupt! Cannot be imported. (Schema metadata is invalid)")
        names: list[str] = []
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or set(entry) != {"name", "table", "definition_sha256"}
                or not isinstance(entry.get("name"), str)
                or not entry["name"]
                or not isinstance(entry.get("table"), str)
                or not entry["table"]
                or not isinstance(entry.get("definition_sha256"), str)
                or not _SHA256_RE.fullmatch(entry["definition_sha256"])
            ):
                raise BackupError("Backup corrupt! Cannot be imported. (Schema metadata is invalid)")
            names.append(entry["name"])
        if names != sorted(set(names)):
            raise BackupError(
                "Backup corrupt! Cannot be imported. (Schema metadata contains duplicates or is unordered)"
            )
    schema_digest = hashlib.sha256(
        _canonical_json({"schema_version": database["schema_version"], "schema": schema})
    ).hexdigest()
    if not hmac.compare_digest(schema_digest, database["schema_sha256"]):
        raise BackupError("Backup corrupt! Cannot be imported. (Schema fingerprint does not match the manifest)")
    created_at = manifest["created_at"]
    try:
        created = datetime.fromisoformat(created_at) if isinstance(created_at, str) else None
    except ValueError as exc:
        raise BackupError("Backup corrupt! Cannot be imported. (Manifest timestamp is invalid)") from exc
    if created is None or created.tzinfo is None or created.utcoffset() != UTC.utcoffset(created):
        raise BackupError("Backup corrupt! Cannot be imported. (Manifest timestamp is invalid)")
    _validate_member_list(manifest["scope"], manifest["members"])
    return manifest


def _validate_member_list(scope: object, members: object) -> None:
    invalid = BackupError("Backup corrupt! Cannot be imported. (Member list is invalid)")
    if scope not in (SCOPE_SETTINGS, SCOPE_METRICS) or not isinstance(members, list):
        raise invalid
    paths: list[str] = []
    for entry in members:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"path", "size", "sha256"}
            or not isinstance(entry["path"], str)
            or type(entry["size"]) is not int
            or entry["size"] < 0
            or not isinstance(entry["sha256"], str)
            or not _SHA256_RE.fullmatch(entry["sha256"])
        ):
            raise invalid
        metrics = scope == SCOPE_METRICS and METRICS_MEMBER_RE.fullmatch(entry["path"])
        if entry["path"] != APP_DB_MEMBER and not metrics:
            raise invalid
        paths.append(entry["path"])
    if paths != sorted(set(paths)) or APP_DB_MEMBER not in paths:
        raise invalid


def validate_backup_compatibility(manifest: dict[str, object]) -> None:
    """Require the installed application version and current schema before extracting an archive."""
    from .version import get_build_info, get_version

    application = manifest["application"]
    database = manifest["database"]
    backup_version = application["version"]
    installed_version = get_version()
    if backup_version == "dev" or installed_version == "dev":
        if not (
            backup_version == installed_version == "dev"
            and application["build_id"] != "dev"
            and application["build_id"] == get_build_info()
        ):
            raise BackupError("Backup incompatible! Development builds require an identical, verifiable build ID.")
    elif backup_version != installed_version:
        raise BackupError("Backup incompatible! Application version must match the installed version exactly.")
    schema_version = database["schema_version"]
    if schema_version != sqlite_db.SCHEMA_VERSION:
        raise BackupError(
            f"Backup incompatible! Its database schema version {schema_version} must match the supported "
            f"version {sqlite_db.SCHEMA_VERSION} exactly. Existing data was not changed."
        )


class BackupError(Exception):
    """A backup is invalid, unsafe or of an unsupported format (message is user-presentable)."""


def snapshot_database(source: Path, dest: Path) -> None:
    """Copy a live database transaction-consistently with the SQLite online backup API."""
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        # Callers run the integrity and schema checks on the snapshot right after this copy.
        src_conn = connect(source, read_only=True, journal_mode=None, synchronous=None, busy_timeout_ms=30_000)
        try:
            backup_to(src_conn, dest, verify=False)
        finally:
            src_conn.close()
    except (sqlite3.Error, SqliteToolkitError, OSError) as exc:
        _log.error("SQLite snapshot of %s failed: %s", source.name, exc)
        raise BackupError(f"Backup failed: could not snapshot database {source.name}") from exc


def check_sqlite_integrity(db_file: Path, *, full: bool = False) -> None:
    """Raise BackupError unless the file is a SQLite database that passes quick_check (or integrity_check)."""
    pragma = "integrity_check" if full else "quick_check"
    try:
        conn = _connect_snapshot_readonly(db_file)
        try:
            rows = [row[0] for row in conn.execute(f"PRAGMA {pragma}").fetchall()]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        _log.error("Database %s is unreadable: %s", db_file.name, exc)
        raise BackupError("Backup corrupt! Cannot be imported. (Database is not a valid SQLite file)") from exc
    if rows != ["ok"]:
        _log.error("Database %s failed %s: %s", db_file.name, pragma, rows[:3])
        raise BackupError("Backup corrupt! Cannot be imported. (Database integrity check failed)")


def check_app_schema_compatible(db_file: Path) -> None:
    """Require the current version and complete application schema without changing the snapshot."""
    conn = None
    try:
        conn = _connect_snapshot_readonly(db_file)
        version = sqlite_db.get_schema_version(conn)
        if version != sqlite_db.SCHEMA_VERSION:
            raise BackupError(
                f"Backup incompatible! Its database schema version {version} must match the supported "
                f"version {sqlite_db.SCHEMA_VERSION} exactly. Existing data was not changed."
            )
        sqlite_db.check_schema_compatibility(conn)
    except sqlite_db.IncompatibleSchemaError as exc:
        _log.error("Backup database %s has an incompatible schema (%s): %s", db_file.name, exc.kind, exc)
        if exc.kind == sqlite_db.SCHEMA_CORRUPT:
            raise BackupError("Backup corrupt! Cannot be imported. (Database is not a valid SQLite file)") from exc
        if exc.kind == sqlite_db.SCHEMA_DRIFT:
            try:
                foreign_key_failure = conn.execute("PRAGMA foreign_key_check").fetchone() is not None
            except sqlite3.Error:
                foreign_key_failure = False
            if foreign_key_failure:
                raise BackupError("Backup foreign_key_check failed; existing data was not changed.") from exc
        stored = "unversioned" if exc.version in (None, 0) else str(exc.version)
        raise BackupError(
            f"Backup incompatible! Its database schema (version {stored}) is not supported by this release "
            f"(supports version {sqlite_db.SCHEMA_VERSION}): its table layout differs from the supported schema. "
            "Existing data was not changed."
        ) from exc
    except sqlite3.Error as exc:
        _log.error("Database %s is unreadable: %s", db_file.name, exc)
        raise BackupError("Backup corrupt! Cannot be imported. (Database is not a valid SQLite file)") from exc
    finally:
        if conn is not None:
            conn.close()


def verify_manifest_database(db_file: Path, manifest: dict[str, object]) -> None:
    """Verify that the extracted SQLite snapshot matches the authenticated schema metadata."""
    database = manifest["database"]
    try:
        conn = _connect_snapshot_readonly(db_file)
        try:
            schema_version, schema = _schema_metadata(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise BackupError("Backup corrupt! Cannot be imported. (Application database is unreadable)") from exc
    if schema_version != database["schema_version"] or schema != database["schema"]:
        raise BackupError("Backup corrupt! Cannot be imported. (Manifest does not match the application database)")
    schema_digest = hashlib.sha256(_canonical_json({"schema_version": schema_version, "schema": schema})).hexdigest()
    if not hmac.compare_digest(schema_digest, database["schema_sha256"]):
        raise BackupError("Backup corrupt! Cannot be imported. (Application database schema fingerprint mismatch)")


def _assert_no_foreign_objects(db_file: Path) -> None:
    """Reject triggers and views this schema does not define: a restored one would run SQL of the backup.

    The user <-> recipient triggers of the schema are accepted only with exactly their own definition.
    """
    try:
        conn = _connect_snapshot_readonly(db_file)
        try:
            rows = conn.execute(
                "SELECT type, name, sql FROM sqlite_schema WHERE type IN ('trigger', 'view')"
            ).fetchall()
        finally:
            conn.close()
        known = sqlite_db.expected_triggers()
        found = [
            (kind, name)
            for kind, name, sql in rows
            if kind != "trigger" or name not in known or sqlite_db.normalise_trigger_sql(sql) != known[name]
        ]
    except sqlite3.Error as exc:
        raise BackupError("Backup corrupt! Cannot be imported. (Application database is unreadable)") from exc
    if found:
        _log.error(
            "Backup database holds unexpected objects: %s", ", ".join(f"{kind} {name}" for kind, name in found[:5])
        )
        raise BackupError(
            "Backup incompatible! Its application database contains triggers or views this release does not "
            "define. Existing data was not changed."
        )


def verify_extracted_databases(extracted_data: Path, manifest: dict[str, object] | None = None) -> None:
    """Check every SQLite database; authenticated encryption does not imply a usable database.

    All databases must pass integrity checks; the application database must exist and match both the
    authenticated schema metadata and the current schema of this release.
    """
    app_db = extracted_data / APP_DB_RELPATH
    sqlite_dir = app_db.parent
    if not sqlite_dir.is_dir() or not app_db.is_file():
        raise BackupError("Backup corrupt! Cannot be imported. (Missing data/sqlite/justup.db)")
    if manifest is not None:
        verify_manifest_database(app_db, manifest)
    _assert_no_foreign_objects(app_db)
    for db_file in sorted(sqlite_dir.glob("*.db")):
        check_sqlite_integrity(db_file)
        if db_file == app_db:
            check_app_schema_compatible(db_file)


class _ArchiveValidator:
    """Exact member allowlist, applied member by member so a stream never has to be held in memory.

    Feed every member in archive order through ``check`` and call ``finish`` after the last one.
    """

    def __init__(self, *, max_members: int, max_bytes: int) -> None:
        self._max_members = max_members
        self._max_bytes = max_bytes
        self._count = 0
        self._total = 0
        self._seen: set[str] = set()

    def check(self, member: tarfile.TarInfo) -> str:
        """Validate one member and return its normalized archive path."""
        self._count += 1
        if self._count > self._max_members:
            raise BackupError("Backup corrupt! Cannot be imported. (Too many archive entries)")
        if not (member.isreg() or member.isdir()):
            raise BackupError("Backup corrupt! Cannot be imported. (Links or special files are not allowed)")
        path = PurePosixPath(member.name)
        if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] != "data":
            raise BackupError("Backup corrupt! Cannot be imported. (Unsafe path in archive)")
        normalized = path.as_posix()
        if normalized in self._seen:
            raise BackupError("Backup corrupt! Cannot be imported. (Duplicate archive path)")
        self._seen.add(normalized)
        if normalized.endswith(SQLITE_SIDE_SUFFIXES):
            raise BackupError("Backup corrupt! Cannot be imported. (SQLite side files are not allowed)")
        allowed = normalized in (APP_DB_MEMBER, MANIFEST_PATH, SIGNATURE_PATH)
        if not member.isreg() or not (allowed or METRICS_MEMBER_RE.fullmatch(normalized)):
            raise BackupError("Backup corrupt! Cannot be imported. (Unexpected content in archive)")
        if normalized == MANIFEST_PATH and member.size > MAX_MANIFEST_BYTES:
            raise BackupError("Backup corrupt! Cannot be imported. (Manifest exceeds the size limit)")
        self._total += member.size
        if self._total > self._max_bytes:
            raise BackupError("Backup corrupt! Cannot be imported. (Unpacked size exceeds the limit)")
        return normalized

    def finish(self) -> None:
        if MANIFEST_PATH not in self._seen:
            raise BackupError("Backup corrupt! Cannot be imported. (Missing backup manifest)")
        if SIGNATURE_PATH not in self._seen:
            raise BackupError("Backup corrupt! Cannot be imported. (Missing backup signature)")
        if APP_DB_MEMBER not in self._seen:
            raise BackupError("Backup corrupt! Cannot be imported. (Missing data/sqlite/justup.db)")


def validate_members(
    members: Iterable[tarfile.TarInfo], *, max_members: int = MAX_MEMBERS, max_bytes: int = MAX_UNPACKED_BYTES
) -> None:
    """Reject archives with unsafe, duplicate, oversized, unexpected or incomplete member lists."""
    validator = _ArchiveValidator(max_members=max_members, max_bytes=max_bytes)
    for member in members:
        validator.check(member)
    validator.finish()


def _iter_members(tar: tarfile.TarFile) -> Iterator[tarfile.TarInfo]:
    """Yield archive members one at a time; TarFile would otherwise keep every parsed header alive."""
    while (member := tar.next()) is not None:
        tar.members.clear()
        yield member


def _inspect_stream(raw: BinaryIO, *, max_members: int, max_bytes: int) -> dict[str, object]:
    try:
        validator = _ArchiveValidator(max_members=max_members, max_bytes=max_bytes)
        raw_manifest = signature = b""
        with tarfile.open(fileobj=raw, mode="r:bz2") as tar:
            for member in _iter_members(tar):
                path = validator.check(member)
                if path in (MANIFEST_PATH, SIGNATURE_PATH):
                    handle = tar.extractfile(member)
                    if handle is None:
                        raise BackupError("Backup corrupt! Cannot be imported. (Manifest cannot be read)")
                    with handle:
                        content = handle.read(min(member.size, MAX_MANIFEST_BYTES) + 1)
                    if path == MANIFEST_PATH:
                        raw_manifest = content
                    else:
                        signature = content
            validator.finish()
    except BackupError:
        raise
    except (tarfile.TarError, OSError, EOFError, ValueError) as exc:
        _log.error("Failed to inspect backup archive: %s", exc)
        raise BackupError("Backup corrupt! Cannot be imported. (Archive validation failed)") from exc
    if len(raw_manifest) <= MAX_MANIFEST_BYTES and not hmac.compare_digest(sign_manifest(raw_manifest), signature):
        raise BackupError(
            "Backup signature is invalid: it was made with a different installation key, or the file was "
            "modified. Existing data was not changed."
        )
    manifest = validate_backup_manifest(raw_manifest)
    validate_backup_compatibility(manifest)
    return manifest


def inspect_backup_archive(
    archive: Path, *, max_members: int = MAX_MEMBERS, max_bytes: int = MAX_UNPACKED_BYTES
) -> dict[str, object]:
    """Validate archive paths and authenticated metadata before the potentially large extraction."""
    try:
        with Path(archive).open("rb") as raw:
            return _inspect_stream(raw, max_members=max_members, max_bytes=max_bytes)
    except OSError as exc:
        _log.error("Failed to open backup archive: %s", exc)
        raise BackupError("Backup corrupt! Cannot be imported. (Archive validation failed)") from exc


def _extract_stream(
    raw: BinaryIO, dest: Path, manifest: dict[str, object], *, max_members: int, max_bytes: int
) -> None:
    """Validate every member right before extracting it and require the embedded manifest to match."""
    try:
        validator = _ArchiveValidator(max_members=max_members, max_bytes=max_bytes)
        with tarfile.open(fileobj=raw, mode="r:bz2") as tar:
            for member in _iter_members(tar):
                path = validator.check(member)
                tar.extract(member, dest, filter="data")
                if path == MANIFEST_PATH and validate_backup_manifest((dest / path).read_bytes()) != manifest:
                    raise BackupError("Backup corrupt! Cannot be imported. (Manifest changed during extraction)")
            validator.finish()
        _verify_members(dest, manifest)
    except BackupError:
        raise
    except (tarfile.TarError, OSError, EOFError, ValueError) as exc:
        _log.error("Failed to read backup archive: %s", exc)
        raise BackupError("Backup corrupt! Cannot be imported. (Extraction failed)") from exc


def _verify_members(dest: Path, manifest: dict[str, object]) -> None:
    """Require exactly the listed files with their listed size and hash, and make them private."""
    listed = {entry["path"]: entry for entry in manifest["members"]}
    found = {path.relative_to(dest).as_posix() for path in dest.rglob("*") if path.is_file()}
    if found - {MANIFEST_PATH, SIGNATURE_PATH} != set(listed):
        raise BackupError("Backup corrupt! Cannot be imported. (Archive content differs from the signed list)")
    for path, entry in listed.items():
        if describe_member(path, dest / path) != entry:
            raise BackupError(f"Backup corrupt! Cannot be imported. ({path} was modified)")
    # Extracted entries follow the umask, but live databases must not be group-writable.
    for path in dest.rglob("*"):
        path.chmod(0o700 if path.is_dir() else 0o600)


def extract_backup(
    archive: Path,
    dest: Path,
    *,
    max_members: int = MAX_MEMBERS,
    max_bytes: int = MAX_UNPACKED_BYTES,
    manifest: dict[str, object] | None = None,
) -> Path:
    """Validate and extract a backup archive into ``dest``; return the extracted ``data`` directory.

    The archive is opened once. Without a ``manifest`` it is inspected first on that handle; either way
    every member is validated again while it is extracted, so an archive that changed after an earlier
    inspection is rejected instead of trusted.
    """
    try:
        with Path(archive).open("rb") as raw:
            if manifest is None:
                manifest = _inspect_stream(raw, max_members=max_members, max_bytes=max_bytes)
                raw.seek(0)
            _extract_stream(raw, dest, manifest, max_members=max_members, max_bytes=max_bytes)
    except OSError as exc:
        _log.error("Failed to read backup archive: %s", exc)
        raise BackupError("Backup corrupt! Cannot be imported. (Extraction failed)") from exc
    extracted = dest / "data"
    if not extracted.is_dir():
        raise BackupError("Backup corrupt! Cannot be imported. (No data directory found)")
    verify_extracted_databases(extracted, manifest)
    return extracted


def validate_staged_database(root: Path, relpath: str | PurePosixPath = APP_DB_RELPATH) -> int:
    """Fully validate a self-contained current-schema snapshot read-only (backup snapshot or restore staging)."""
    db_file = root / relpath
    if any(Path(f"{db_file}{suffix}").exists() for suffix in SQLITE_SIDE_SUFFIXES):
        raise BackupError("Staging SQLite side files remain; existing data was not changed.")
    conn: sqlite3.Connection | None = None
    try:
        check_app_schema_compatible(db_file)
        check_sqlite_integrity(db_file, full=True)
        conn = _connect_snapshot_readonly(db_file)
        if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BackupError("Staging foreign_key_check failed; existing data was not changed.")
        try:
            for (raw,) in conn.execute("SELECT value FROM settings"):
                value = json.loads(raw)
                if isinstance(value, str) and value.startswith("enc$"):
                    decrypt_secret(value)
            for (value,) in conn.execute("SELECT http_password FROM targets WHERE http_password LIKE 'enc$%'"):
                decrypt_secret(value)
        except ValueError as exc:
            raise BackupError(
                "Stored credentials need the original installation key; existing data was not changed."
            ) from exc
    except BackupError:
        raise
    except Exception as exc:
        _log.error("Staged application database validation failed: %s", exc)
        raise BackupError("Backup validation failed on staging; existing data was not changed.") from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error as exc:
                raise BackupError("Staging database connection did not close; existing data was not changed.") from exc
    if any(Path(f"{db_file}{suffix}").exists() for suffix in SQLITE_SIDE_SUFFIXES):
        raise BackupError("Staging SQLite side files remain; existing data was not changed.")
    return sqlite_db.SCHEMA_VERSION
