#!/usr/bin/env python3
#
# tests/test_backup_restore.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Password-encrypted backups, archive validation limits and the restore endpoint."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tarfile
import threading
from collections.abc import Iterable
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from app.api import settings as settings_api
from app.db import sqlite as sqlite_db
from app.db import tsdb
from app.models.users import hash_password, hash_token, new_token
from app.utils import backup as backup_mod
from app.utils import backup_encryption, backup_pipeline, backup_restore, crypto, maintenance
from app.utils.backup import BackupError
from app.utils.rate_limit import reset_all
from app.utils.version import get_version
from tests import _support  # noqa: F401 - imported for its sys.path side effect

# The env fixture replaces os.kill process-wide; a real SIGKILL for child processes needs the original.
_REAL_KILL = os.kill

PASSWORD = "correct horse battery"  # noqa: S105 - throwaway test value
BACKUP_PASSWORD = "backup passphrase " + "for tests"


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.delenv("SECRET_KEYS", raising=False)
    monkeypatch.setattr(crypto, "_primary_key", None)


@pytest.fixture(autouse=True)
def _reset_quiesce():
    """A successful restore leaves the database quiesced for the restart; never leak that into other tests."""
    sqlite_db.end_quiesce()
    maintenance.end_maintenance()
    reset_all()  # the heavy-endpoint rate limit is process-wide; many restore calls would hit it
    yield
    sqlite_db.end_quiesce()
    maintenance.end_maintenance()


def _tar(path: Path, entries: list[tuple[str, bytes | None]], *, extra=None) -> Path:
    """Write a bz2 tar. ``None`` content means a directory entry."""
    with tarfile.open(path, "w:bz2") as tar:
        for name, content in entries:
            info = tarfile.TarInfo(name)
            if content is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
        if extra:
            tar.addfile(extra)
    return path


def _db_bytes(schema_version: int = sqlite_db.SCHEMA_VERSION) -> bytes:
    """A current-layout database with a chosen version stamp for compatibility checks."""
    with TemporaryDirectory() as tmp:
        db = Path(tmp) / "justup.db"
        conn = sqlite_db.connect(db)
        sqlite_db.init_schema(conn)
        conn.execute(f"PRAGMA user_version = {schema_version}")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        sqlite_db.close_connection(conn)
        return db.read_bytes()


DB_BYTES = _db_bytes()


def _manifest_bytes(
    db: bytes,
    *,
    app_version: str | None = None,
    build_id: str | None = None,
    metrics: Iterable = (),
    stored: bytes | None = None,
) -> bytes:
    """A manifest describing ``db``; ``stored`` is the database actually archived, if it differs."""
    with TemporaryDirectory() as tmp:
        db_file = Path(tmp) / "justup.db"
        db_file.write_bytes(db)
        archived = Path(tmp) / "archived"
        archived.write_bytes(db if stored is None else stored)
        members = [backup_mod.describe_member(backup_mod.APP_DB_MEMBER, archived)]
        for name, content in metrics:
            file = Path(tmp) / "series"
            file.write_bytes(content)
            members.append(backup_mod.describe_member(name, file))
        scope = backup_mod.SCOPE_METRICS if len(members) > 1 else backup_mod.SCOPE_SETTINGS
        manifest = backup_mod.create_backup_manifest(db_file, scope=scope, members=members)
    manifest["created_at"] = "2026-01-01T00:00:00Z"
    if app_version is not None:
        manifest["application"]["version"] = app_version
    if build_id is not None:
        manifest["application"]["build_id"] = build_id
    return backup_mod.serialize_backup_manifest(manifest)


def _good(
    path: Path,
    db: bytes = DB_BYTES,
    *,
    manifest_db: bytes | None = None,
    app_version: str | None = None,
    build_id: str | None = None,
) -> Path:
    manifest_bytes = _manifest_bytes(
        db if manifest_db is None else manifest_db, app_version=app_version, build_id=build_id, stored=db
    )
    return _tar(path, _entries(db, manifest_bytes))


class TestPasswordEncryptedBackup:
    def test_export_is_gbpe_v1_without_a_filename_signature(self, env):
        resp = _backup(env)
        assert resp.status_code == 200, resp.text
        assert resp.content.startswith(b"GBPE\x01")
        assert resp.headers["content-type"] == "application/octet-stream"
        name = resp.headers["content-disposition"].split("filename=")[1]
        assert name.startswith("justup_backup_") and name.endswith(".jupbackup")
        assert len(name.removeprefix("justup_backup_").removesuffix(".jupbackup")) == 15

    def test_passwords_and_instance_keys_are_not_stored_in_the_backup_database(self, env):
        client, _token, _ = env
        resp = _backup(env)
        assert resp.status_code == 200, resp.text
        conn = sqlite_db.connect(client.app.state.db_path)
        try:
            stored = "\n".join(str(v) for row in conn.execute("SELECT value FROM settings") for v in row)
        finally:
            sqlite_db.close_connection(conn)
        assert PASSWORD not in stored and BACKUP_PASSWORD not in stored
        with TemporaryDirectory() as out:
            archive = _decrypted_backup(resp.content, Path(out))
            with tarfile.open(archive, mode="r:bz2") as tar:
                assert not any("crypto" in Path(name).parts for name in tar.getnames())
                member = tar.extractfile("data/sqlite/justup.db")
                assert member is not None
                database = member.read()
            assert PASSWORD.encode() not in database and BACKUP_PASSWORD.encode() not in database
            key = (env[2] / "crypto" / crypto.KEY_FILENAME).read_bytes()
            assert key not in database and key.hex().encode() not in database
            assert base64.b64encode(key) not in database and base64.urlsafe_b64encode(key) not in database

    @pytest.mark.parametrize("password", ["short", "x" * 11, "x" * 1025, "é" * 513])
    def test_create_rejects_invalid_password_without_echo_or_state_change(self, env, password):
        live = env[2] / "sqlite" / "justup.db"
        before = live.read_bytes()
        resp = _backup(env, password=password)
        assert resp.status_code == 422, resp.text
        assert password not in resp.text
        assert live.read_bytes() == before
        assert not maintenance.is_active()

    @pytest.mark.parametrize("password", ["é" * 12, "x" * 1024, "é" * 512])
    def test_create_accepts_character_and_utf8_byte_boundaries(self, env, password):
        resp = _backup(env, password=password)
        assert resp.status_code == 200, resp.text
        with TemporaryDirectory() as out:
            archive = _decrypted_backup(resp.content, Path(out), password)
            assert backup_mod.inspect_backup_archive(archive)["format_version"] == 1

    def test_password_whitespace_is_not_normalized(self, env):
        password = "  exact backup " + "password  "
        resp = _backup(env, password=password)
        assert resp.status_code == 200, resp.text
        _assert_upload_rejected(env, "renamed.jupbackup", resp.content, backup_password=password.strip())
        assert _post(env, "renamed.jupbackup", resp.content, backup_password=password).status_code == 200

    def test_create_requires_the_backup_password_field(self, env):
        client, token, _data_dir = env
        resp = client.post(
            "/settings/backup",
            headers={"Authorization": f"Bearer {token}", "X-CSRF-Token": client.cookies.get("csrf_token")},
        )
        assert resp.status_code == 422, resp.text

    def test_session_token_is_not_a_backup_decryption_password(self, env):
        resp = _backup(env)
        assert resp.status_code == 200, resp.text
        token = env[1]
        rejected = _assert_upload_rejected(env, "renamed.jupbackup", resp.content, backup_password=token)
        assert token not in rejected.text

    def test_forms_label_backup_and_administrator_passwords_separately(self):
        template_dir = Path(__file__).resolve().parents[1] / "app" / "templates" / "settings"
        create = (template_dir / "backup.html").read_text(encoding="utf-8")
        restore = (template_dir / "modals.html").read_text(encoding="utf-8")
        assert 'for="backup-password">Backup password</label>' in create
        assert 'for="backup-password-confirm">Confirm backup password</label>' in create
        assert 'accept=".jupbackup"' in create
        assert 'for="restore-backup-password" class="form-label">Backup password</label>' in restore
        assert 'for="restore-password" class="form-label">Current administrator password</label>' in restore


class TestEncryptionUnavailable:
    def test_missing_encryption_extra_fails_closed_before_snapshot_or_validation(self, env, monkeypatch):
        def unavailable(_name):
            raise ImportError("encryption extra missing")

        def unexpected(*_args, **_kwargs):
            raise AssertionError("Unavailable encryption must not reach archive processing")

        monkeypatch.setattr(backup_encryption, "import_module", unavailable)
        monkeypatch.setattr(settings_api, "create_backup_file", unexpected)
        monkeypatch.setattr(settings_api, "inspect_backup_archive", unexpected)
        live = env[2] / "sqlite" / "justup.db"
        before = live.read_bytes()
        created = _backup(env)
        assert created.status_code == 503
        assert "encryption extra" in created.json()["detail"]
        _assert_upload_rejected(env, "encrypted.jupbackup", b"GBPE\x01", status=503)
        assert live.read_bytes() == before


class TestBackupAuthorization:
    @pytest.mark.parametrize("authenticated", [False, True])
    def test_backup_and_restore_deny_missing_credentials_or_nonadmin(self, env, authenticated):
        client, _admin_token, _data_dir = env
        headers = {"X-CSRF-Token": client.cookies.get("csrf_token")}
        if authenticated:
            conn = sqlite_db.connect(client.app.state.db_path)
            try:
                uid = sqlite_db.create_user(
                    conn, username="ordinary", password_hash=hash_password(PASSWORD), is_admin=False
                )
                token, expires, max_expires = new_token()
                sqlite_db.issue_token(
                    conn, user_id=uid, token_hash=hash_token(token), expires_at=expires, max_expires_at=max_expires
                )
            finally:
                sqlite_db.close_connection(conn)
            headers["Authorization"] = f"Bearer {token}"
        live = client.app.state.db_path
        before = live.read_bytes()
        backup = client.post("/settings/backup", data={"backup_password": BACKUP_PASSWORD}, headers=headers)
        restore = client.post(
            "/settings/restore",
            data={"password": PASSWORD, "backup_password": BACKUP_PASSWORD},
            files={"file": ("encrypted.jupbackup", b"GBPE\x01", "application/octet-stream")},
            headers=headers,
        )
        assert backup.status_code == restore.status_code == (403 if authenticated else 401)
        assert live.read_bytes() == before
        assert not maintenance.is_active()


class TestBackupScopes:
    @pytest.mark.parametrize("scope", ["settings", "settings_metrics_7d"])
    def test_encrypted_export_preserves_scope_and_unknown_settings(self, env, scope):
        _client, _token, data_dir = env
        conn = sqlite_db.connect(data_dir / "sqlite" / "justup.db")
        try:
            sqlite_db.set_setting(conn, "future-setting", "preserved")
            _add_target(conn)
        finally:
            sqlite_db.close_connection(conn)
        now = tsdb.utcnow().replace(second=0, microsecond=0)
        for days, value in ((1, 1.0), (10, 10.0)):
            tsdb.append_point(
                data_dir / "tsdb",
                target_id=1,
                metric="ping_ms",
                value=value,
                retention_days=365,
                at=now - timedelta(days=days),
            )
        reports = data_dir / "pdf_reports"
        reports.mkdir(exist_ok=True)
        (reports / "report.pdf").write_bytes(b"%PDF-1.4 test")
        resp = _backup(env, scope=scope)
        assert resp.status_code == 200, resp.text
        with TemporaryDirectory() as out:
            extracted = backup_mod.extract_backup(_decrypted_backup(resp.content, Path(out)), Path(out) / "out")
            conn = sqlite3.connect(extracted / "sqlite" / "justup.db")
            try:
                assert (
                    json.loads(
                        conn.execute("SELECT value FROM settings WHERE key = ?", ("future-setting",)).fetchone()[0]
                    )
                    == "preserved"
                )
            finally:
                conn.close()
            if scope == "settings":
                assert not (extracted / "tsdb").exists()
            else:
                points = tsdb.query(extracted / "tsdb", target_id=1, metric="ping_ms", limit=100)
                assert [point.value for point in points] == [1.0]
            assert not (extracted / "pdf_reports").exists()
        name = resp.headers["content-disposition"].split("filename=")[1]
        restored = _post(env, name, resp.content)
        assert restored.status_code == 200, restored.text
        live = data_dir / "sqlite" / "justup.db"
        conn = sqlite3.connect(f"{live.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            assert (
                json.loads(conn.execute("SELECT value FROM settings WHERE key = ?", ("future-setting",)).fetchone()[0])
                == "preserved"
            )
        finally:
            conn.close()
        assert (reports / "report.pdf").is_file()

    @pytest.mark.parametrize("scope", ["all", "everything"])
    def test_removed_scopes_are_rejected(self, env, scope):
        assert _backup(env, scope=scope).status_code == 422


class TestArchiveValidation:
    def test_extracted_tsdb_is_private_under_a_group_writable_umask(self, tmp_path: Path):
        archive = _archive(tmp_path / "a.tar.bz2", DB_BYTES, extra=[("data/tsdb/target-1.db", b"series")])
        previous = os.umask(0o002)
        try:
            extracted = backup_mod.extract_backup(archive, tmp_path / "out")
        finally:
            os.umask(previous)
        assert (extracted / "tsdb").stat().st_mode & 0o777 == 0o700

    def test_valid_archive_extracts(self, tmp_path: Path):
        extracted = backup_mod.extract_backup(_good(tmp_path / "a.tar.bz2"), tmp_path / "out")
        assert (extracted / "sqlite" / "justup.db").read_bytes() == DB_BYTES

    def test_missing_manifest_and_duplicate_paths_are_rejected(self, tmp_path: Path):
        archive = _tar(
            tmp_path / "missing.tar.bz2",
            [("data/sqlite/justup.db", DB_BYTES)],
        )
        with pytest.raises(BackupError, match="Missing backup manifest"):
            backup_mod.inspect_backup_archive(archive)

        duplicate = _tar(tmp_path / "duplicate.tar.bz2", [*_entries(), ("data/sqlite/justup.db", DB_BYTES)])
        with pytest.raises(BackupError, match="Duplicate archive path"):
            backup_mod.inspect_backup_archive(duplicate)

    def test_missing_application_database_is_rejected(self, tmp_path: Path):
        archive = _tar(tmp_path / "missing-db.tar.bz2", _entries()[1:])
        with pytest.raises(BackupError, match=r"Missing data/sqlite/justup\.db"):
            backup_mod.inspect_backup_archive(archive)

    def test_unknown_metadata_and_fingerprint_mismatch_are_rejected(self):
        unknown = json.loads(_manifest_bytes(DB_BYTES))
        unknown["extra"] = True
        with pytest.raises(BackupError, match="Manifest fields"):
            backup_mod.validate_backup_manifest(json.dumps(unknown).encode())
        mismatched = json.loads(_manifest_bytes(DB_BYTES))
        mismatched["database"]["schema_sha256"] = "0" * 64
        with pytest.raises(BackupError, match="fingerprint"):
            backup_mod.validate_backup_manifest(json.dumps(mismatched).encode())

    def test_app_version_requires_an_exact_match_and_fails_closed(self, monkeypatch: pytest.MonkeyPatch):
        import app.utils.version as version_module

        manifest = backup_mod.validate_backup_manifest(_manifest_bytes(DB_BYTES, app_version="1.0.10"))
        monkeypatch.setattr(version_module, "get_version", lambda: "1.0.10")
        backup_mod.validate_backup_compatibility(manifest)
        with pytest.raises(BackupError, match="Application version must match"):
            backup_mod.validate_backup_compatibility(
                backup_mod.validate_backup_manifest(_manifest_bytes(DB_BYTES, app_version="1.0.11"))
            )
        with pytest.raises(BackupError, match="Application version must match"):
            backup_mod.validate_backup_compatibility(
                backup_mod.validate_backup_manifest(_manifest_bytes(DB_BYTES, app_version="unknown"))
            )

    def test_development_builds_require_an_identical_build_id(self, monkeypatch: pytest.MonkeyPatch):
        import app.utils.version as version_module

        monkeypatch.setattr(version_module, "get_version", lambda: "dev")
        monkeypatch.setattr(version_module, "get_build_info", lambda: "build-123")
        manifest = backup_mod.validate_backup_manifest(
            _manifest_bytes(DB_BYTES, app_version="dev", build_id="build-123")
        )
        backup_mod.validate_backup_compatibility(manifest)
        manifest["application"]["build_id"] = "build-other"
        with pytest.raises(BackupError, match="identical, verifiable build ID"):
            backup_mod.validate_backup_compatibility(manifest)

    def test_noncurrent_schema_is_rejected(self):
        manifest = backup_mod.validate_backup_manifest(_manifest_bytes(_db_bytes(9)))
        with pytest.raises(BackupError, match="schema version 9 must match"):
            backup_mod.validate_backup_compatibility(manifest)

    def test_too_many_members(self, tmp_path: Path):
        archive = _tar(tmp_path / "a.tar.bz2", [(f"data/tsdb/target-{i}.db", b"") for i in range(1, 6)])
        with pytest.raises(BackupError, match="Too many"):
            backup_mod.extract_backup(archive, tmp_path / "out", max_members=3)

    def test_unpacked_size_limit(self, tmp_path: Path):
        archive = _tar(tmp_path / "a.tar.bz2", [("data/tsdb/target-1.db", b"x" * 100)])
        with pytest.raises(BackupError, match="Unpacked size"):
            backup_mod.extract_backup(archive, tmp_path / "out", max_bytes=50)

    @pytest.mark.parametrize(
        ("kind", "name"),
        [
            (tarfile.SYMTYPE, "data/sqlite/link"),
            (tarfile.LNKTYPE, "data/sqlite/hard"),
            (tarfile.FIFOTYPE, "data/sqlite/f"),
        ],
    )
    def test_links_and_special_files_are_rejected(self, tmp_path: Path, kind, name):
        info = tarfile.TarInfo(name)
        info.type = kind
        info.linkname = "/etc/passwd"
        archive = _tar(tmp_path / "a.tar.bz2", [], extra=info)
        with pytest.raises(BackupError, match="Links or special"):
            backup_mod.extract_backup(archive, tmp_path / "out")

    @pytest.mark.parametrize(
        ("name", "reason"),
        [
            ("../evil", "Unsafe path"),
            ("data/../../evil", "Unsafe path"),
            ("/etc/passwd", "Unsafe path"),
            ("other/file", "Unsafe path"),
            ("data/unknown/x", "Unexpected content"),
        ],
    )
    def test_traversal_and_unexpected_paths_are_rejected(self, tmp_path: Path, name, reason):
        # A valid manifest and database are present, so only the path can cause the rejection.
        archive = _tar(tmp_path / "a.tar.bz2", _entries(extra=[(name, b"x")]))
        with pytest.raises(BackupError, match=reason):
            backup_mod.extract_backup(archive, tmp_path / "out")
        assert not (tmp_path / "evil").exists()
        assert not (tmp_path / "out" / "evil").exists()

    def test_garbage_is_reported_as_corrupt(self, tmp_path: Path):
        bad = tmp_path / "bad.tar.bz2"
        bad.write_bytes(b"BZh9notreallybzip")
        with pytest.raises(BackupError, match="Archive validation failed"):
            backup_mod.extract_backup(bad, tmp_path / "out")


def _entries(
    db: bytes = DB_BYTES, manifest_bytes: bytes | None = None, extra: Iterable[tuple[str, bytes | None]] = ()
) -> list[tuple[str, bytes | None]]:
    """The one definition of the required backup layout, signed with the current installation key."""
    extra = list(extra)
    metrics = [(name, content) for name, content in extra if backup_mod.METRICS_MEMBER_RE.fullmatch(name)]
    manifest_bytes = manifest_bytes or _manifest_bytes(db, metrics=metrics)
    return [
        (backup_mod.APP_DB_MEMBER, db),
        (backup_mod.MANIFEST_PATH, manifest_bytes),
        (backup_mod.SIGNATURE_PATH, backup_mod.sign_manifest(manifest_bytes)),
        *extra,
    ]


class TestExtractionRevalidatesTheArchive:
    """Extraction validates the stream it extracts from, also when a manifest was already inspected."""

    @staticmethod
    def _signed() -> tuple[bytes, dict[str, object]]:
        """Manifest bytes as embedded in the test archives, plus the parsed form a prior inspection returns."""
        raw = _manifest_bytes(DB_BYTES)
        return raw, backup_mod.validate_backup_manifest(raw)

    def test_unexpected_content_is_rejected_although_a_manifest_was_passed(self, tmp_path: Path):
        raw, manifest = self._signed()
        archive = _tar(tmp_path / "a.tar.bz2", [*_entries(manifest_bytes=raw), ("data/unknown/x", b"x")])
        with pytest.raises(BackupError, match="Unexpected content"):
            backup_mod.extract_backup(archive, tmp_path / "out", manifest=manifest)
        assert not (tmp_path / "out" / "data" / "unknown").exists()

    @pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE])
    def test_links_inside_the_archive_are_rejected_although_a_manifest_was_passed(self, tmp_path: Path, kind):
        raw, manifest = self._signed()
        info = tarfile.TarInfo("data/sqlite/link.db")
        info.type = kind
        info.linkname = "data/sqlite/justup.db" if kind == tarfile.LNKTYPE else "justup.db"
        archive = _tar(tmp_path / "a.tar.bz2", _entries(manifest_bytes=raw), extra=info)
        with pytest.raises(BackupError, match="Links or special"):
            backup_mod.extract_backup(archive, tmp_path / "out", manifest=manifest)
        assert not (tmp_path / "out" / "data" / "sqlite" / "link.db").exists()

    def test_duplicate_paths_are_rejected_although_a_manifest_was_passed(self, tmp_path: Path):
        raw, manifest = self._signed()
        archive = _tar(tmp_path / "a.tar.bz2", [*_entries(manifest_bytes=raw), ("data/sqlite/justup.db", b"other")])
        with pytest.raises(BackupError, match="Duplicate archive path"):
            backup_mod.extract_backup(archive, tmp_path / "out", manifest=manifest)

    def test_manifest_that_differs_from_the_inspected_one_is_rejected(self, tmp_path: Path):
        _raw, manifest = self._signed()
        other_db = _db_bytes(9)
        archive = _good(tmp_path / "other.tar.bz2", other_db)
        with pytest.raises(BackupError, match="Manifest changed"):
            backup_mod.extract_backup(archive, tmp_path / "out", manifest=manifest)

    def test_archive_changed_after_inspection_is_rejected(self, tmp_path: Path):
        raw, _manifest = self._signed()
        archive = _tar(tmp_path / "a.tar.bz2", _entries(manifest_bytes=raw))
        manifest = backup_mod.inspect_backup_archive(archive)
        _tar(archive, [*_entries(manifest_bytes=raw), ("data/unknown/x", b"x")])  # same path, new content
        with pytest.raises(BackupError, match="Unexpected content"):
            backup_mod.extract_backup(archive, tmp_path / "out", manifest=manifest)
        assert not (tmp_path / "out" / "data" / "unknown").exists()

    def test_archive_replaced_between_inspection_and_extraction_is_not_reopened(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        archive = _good(tmp_path / "a.tar.bz2")
        opened: list[Path] = []
        real_open = Path.open

        def spy(self, *args, **kwargs):
            if self == archive:
                opened.append(self)
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", spy)
        backup_mod.extract_backup(archive, tmp_path / "out")  # no manifest: inspection and extraction in one run
        assert len(opened) == 1

    def test_valid_archive_extracts_with_and_without_a_passed_manifest(self, tmp_path: Path):
        archive = _good(tmp_path / "a.tar.bz2")
        manifest = backup_mod.inspect_backup_archive(archive)
        extracted = backup_mod.extract_backup(archive, tmp_path / "out1", manifest=manifest)
        assert (extracted / "sqlite" / "justup.db").read_bytes() == DB_BYTES
        assert (extracted / "backup-manifest.json").is_file()
        assert backup_mod.extract_backup(archive, tmp_path / "out2") == tmp_path / "out2" / "data"


class TestBoundedMemberHandling:
    def test_member_limit_boundary(self, tmp_path: Path):
        archive = _good(tmp_path / "a.tar.bz2")  # three members
        backup_mod.inspect_backup_archive(archive, max_members=3)
        with pytest.raises(BackupError, match="Too many"):
            backup_mod.inspect_backup_archive(archive, max_members=2)
        assert backup_mod.extract_backup(archive, tmp_path / "ok", max_members=3).is_dir()
        with pytest.raises(BackupError, match="Too many"):
            backup_mod.extract_backup(archive, tmp_path / "no", max_members=2)

    def test_validate_members_boundary_for_generic_iterables(self):
        def members(count: int):
            for index in range(count):
                info = tarfile.TarInfo(f"data/tsdb/target-{index + 1}.db")
                yield info

        with pytest.raises(BackupError, match="Too many"):
            backup_mod.validate_members(members(4), max_members=3)
        with pytest.raises(BackupError, match="Missing backup manifest"):  # three members pass the limit check
            backup_mod.validate_members(members(3), max_members=3)

    def test_inspection_does_not_keep_every_member_in_the_tar_parser(self, tmp_path: Path, monkeypatch):
        entries = [*_entries(), *((f"data/tsdb/target-{i}.db", b"") for i in range(1, 3001))]
        archive = _tar(tmp_path / "a.tar.bz2", entries)
        opened: list[tarfile.TarFile] = []
        real_open = tarfile.open

        def spy(*args, **kwargs):
            tar = real_open(*args, **kwargs)
            opened.append(tar)
            return tar

        monkeypatch.setattr(backup_mod.tarfile, "open", spy)
        backup_mod.inspect_backup_archive(archive)
        assert opened and all(len(tar.members) <= 1 for tar in opened)

    def test_an_oversized_archive_stops_reading_at_the_limit(self, tmp_path: Path, monkeypatch):
        archive = _tar(tmp_path / "a.tar.bz2", [(f"data/tsdb/target-{i}.db", b"") for i in range(1, 5002)])
        parsed = 0
        real_next = tarfile.TarFile.next

        def counting_next(self):
            nonlocal parsed
            parsed += 1
            return real_next(self)

        monkeypatch.setattr(tarfile.TarFile, "next", counting_next)
        with pytest.raises(BackupError, match="Too many"):
            backup_mod.inspect_backup_archive(archive, max_members=50)
        assert 50 <= parsed <= 60  # aborted right after the limit instead of reading all 5001 headers

    def test_many_small_entries_stay_within_a_modest_memory_budget(self, tmp_path: Path):
        import tracemalloc

        entries = [*_entries(), *((f"data/tsdb/target-{i}.db", b"") for i in range(1, 60_001))]
        archive = _tar(tmp_path / "a.tar.bz2", entries)
        tracemalloc.start()
        try:
            backup_mod.inspect_backup_archive(archive)
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < MEMBER_MEMORY_BUDGET_BYTES


MEMBER_MEMORY_BUDGET_BYTES = 12 * 1024 * 1024


class TestBackupContractConstants:
    def test_missing_application_database_in_a_staged_directory(self, tmp_path: Path):
        (tmp_path / "sqlite").mkdir()
        (tmp_path / "sqlite" / "other.db").write_bytes(DB_BYTES)
        with pytest.raises(BackupError, match=r"Missing data/sqlite/justup\.db"):
            backup_mod.verify_extracted_databases(tmp_path)

    @pytest.mark.parametrize("version", [sqlite_db.SCHEMA_VERSION, 0, 1, 10, sqlite_db.SCHEMA_VERSION + 1])
    def test_application_database_is_required_at_one_archive_and_staging_path(self, tmp_path: Path, version: int):
        extracted = backup_mod.extract_backup(_good(tmp_path / "a.tar.bz2"), tmp_path / "out")
        assert (extracted / "sqlite" / "justup.db").is_file()
        db = extracted / "sqlite" / "justup.db"
        db.write_bytes(_db_bytes(version))
        before = db.read_bytes()
        if version == sqlite_db.SCHEMA_VERSION:
            assert backup_mod.validate_staged_database(extracted) == sqlite_db.SCHEMA_VERSION
        else:
            with pytest.raises(BackupError, match=f"schema version {version} must match"):
                backup_mod.validate_staged_database(extracted)
        assert db.read_bytes() == before
        assert not any(Path(f"{db}{suffix}").exists() for suffix in backup_mod.SQLITE_SIDE_SUFFIXES)

    def test_application_database_must_be_a_regular_archive_member(self, tmp_path: Path):
        archive = _tar(tmp_path / "a.tar.bz2", [(backup_mod.APP_DB_MEMBER, None), *_entries()[1:]])
        with pytest.raises(BackupError, match="Unexpected content"):
            backup_mod.inspect_backup_archive(archive)

    def test_created_manifest_has_exactly_the_v1_schema_categories(self, tmp_path: Path):
        db_file = tmp_path / "justup.db"
        db_file.write_bytes(DB_BYTES)
        manifest = backup_mod.create_backup_manifest(db_file, scope="settings", members=[])
        assert list(manifest["database"]["schema"]) == ["tables", "indexes", "views", "triggers"]
        backup_mod.validate_backup_manifest(_manifest_bytes(DB_BYTES))  # the generated V1 shape is accepted

    def test_v1_fingerprint_is_stable(self):
        empty = {"tables": [], "indexes": [], "views": [], "triggers": []}
        manifest = json.loads(_manifest_bytes(DB_BYTES))
        manifest["database"].update(
            schema_version=1,
            schema=empty,
            schema_sha256="201c4137a74b5c48e9edc4014204c419cd3b29669bd3ff08a57d6314914f9017",
        )
        assert backup_mod.validate_backup_manifest(json.dumps(manifest).encode())["database"]["schema"] == empty

    @pytest.mark.parametrize("change", ["extra", "missing"])
    def test_unexpected_or_missing_schema_categories_are_rejected(self, change):
        manifest = json.loads(_manifest_bytes(DB_BYTES))
        if change == "extra":
            manifest["database"]["schema"]["sequences"] = []
        else:
            del manifest["database"]["schema"]["views"]
        with pytest.raises(BackupError, match="Schema metadata is invalid"):
            backup_mod.validate_backup_manifest(json.dumps(manifest).encode())


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    with TemporaryDirectory(prefix="justup-restore-") as temp_dir:
        monkeypatch.setenv("JUSTUP_DATA_DIR", temp_dir)
        monkeypatch.setattr(settings_api.os, "kill", lambda *_: None)
        from app.main import create_app

        app = create_app()
        conn = sqlite_db.connect(app.state.db_path)
        try:
            sqlite_db.init_schema(conn)
            uid = sqlite_db.create_user(conn, username="root", password_hash=hash_password(PASSWORD), is_admin=True)
            token, expires, max_expires = new_token()
            sqlite_db.issue_token(
                conn, user_id=uid, token_hash=hash_token(token), expires_at=expires, max_expires_at=max_expires
            )
        finally:
            sqlite_db.close_connection(conn)
        client = TestClient(app)
        try:
            client.get("/ui/login")
            yield client, token, Path(temp_dir)
        finally:
            client.close()


def _add_target(conn, **values) -> int:
    target = {"name": "monitored", "host": "example.com", "interval_seconds": 60, "retention_days": 365} | values
    return sqlite_db.create_target(conn, target)


def _backup(env, *, scope: str = "settings_metrics_7d", password: str = BACKUP_PASSWORD):
    client, token, _ = env
    return client.post(
        "/settings/backup",
        params={"scope": scope},
        data={"backup_password": password},
        headers={"Authorization": f"Bearer {token}", "X-CSRF-Token": client.cookies.get("csrf_token")},
    )


def _post(env, name: str, payload: bytes, password: str = PASSWORD, *, backup_password: str = BACKUP_PASSWORD):
    client, token, _ = env
    return client.post(
        "/settings/restore",
        data={"password": password, "backup_password": backup_password},
        files={"file": (name, payload, "application/octet-stream")},
        headers={"Authorization": f"Bearer {token}", "X-CSRF-Token": client.cookies.get("csrf_token")},
    )


@lru_cache(maxsize=16)
def _encrypted_payload(content: bytes, password: str, purpose: str) -> bytes:
    # Identical immutable snapshots reuse ciphertext without reducing the production KDF cost.
    with TemporaryDirectory(prefix="justup-encryption-fixture-") as out:
        source = Path(out) / "source.tar.bz2"
        destination = Path(out) / "encrypted.jupbackup"
        source.write_bytes(content)
        backup_encryption.encryption_backend().encrypt_file(
            source, destination, password=password, purpose=purpose, max_bytes=backup_encryption.MAX_ARCHIVE_BYTES
        )
        return destination.read_bytes()


def _named(archive: Path, *, password: str = BACKUP_PASSWORD, purpose: str = "justup-backup") -> tuple[str, bytes]:
    return "justup_backup_20260101_000000.jupbackup", _encrypted_payload(archive.read_bytes(), password, purpose)


def _decrypted_backup(payload: bytes, directory: Path, password: str = BACKUP_PASSWORD) -> Path:
    source = directory / "download.jupbackup"
    destination = directory / "download.tar.bz2"
    source.write_bytes(payload)
    backup_encryption.decrypt_archive(source, destination, password)
    return destination


def _assert_upload_rejected(env, name: str, payload: bytes, *, status: int = 400, **passwords):
    live = env[2] / "sqlite" / "justup.db"
    marker = env[2] / "tsdb" / "keep.txt"
    marker.parent.mkdir(exist_ok=True)
    marker.write_text("live metrics", encoding="utf-8")
    before = live.read_bytes()
    generation = maintenance.current_generation()
    resp = _post(env, name, payload, **passwords)
    assert resp.status_code == status, resp.text
    assert live.read_bytes() == before
    assert marker.read_text(encoding="utf-8") == "live metrics"
    assert maintenance.current_generation() == generation
    assert not maintenance.is_active()
    assert not list(env[2].glob(".restore-*"))
    sqlite_db.close_connection(sqlite_db.connect(live))
    return resp


class TestRestoreEndpoint:
    def test_backup_then_restore_roundtrip(self, env):
        _client, _token, data_dir = env
        resp = _backup(env)
        assert resp.status_code == 200, resp.text
        name = resp.headers["content-disposition"].split("filename=")[1]
        assert name.endswith(".jupbackup")
        conn = sqlite_db.connect(data_dir / "sqlite" / "justup.db")
        try:
            sqlite_db.set_setting(conn, "after-backup", True)
        finally:
            sqlite_db.close_connection(conn)
        restored = _post(env, name, resp.content)
        assert restored.status_code == 200, restored.text
        conn = sqlite3.connect(data_dir / "sqlite" / "justup.db")
        try:
            assert conn.execute("SELECT 1 FROM settings WHERE key = 'after-backup'").fetchone() is None
        finally:
            conn.close()

    def test_roundtrip_keeps_native_series_identical(self, env):
        _client, _token, data_dir = env
        tsdb_dir = data_dir / "tsdb"
        now = tsdb.utcnow().replace(second=0, microsecond=0)
        conn = sqlite_db.connect(data_dir / "sqlite" / "justup.db")
        try:
            _add_target(conn)
        finally:
            sqlite_db.close_connection(conn)
        for metric, days in (("ping_ms", 6), ("http_ms", 2)):
            for i in range(days * 24):
                at = now - timedelta(hours=days * 24 - i)
                tsdb.append_point(tsdb_dir, target_id=1, metric=metric, value=float(i), retention_days=365, at=at)

        def snapshot():
            return {
                m: [(p.ts, p.value) for p in tsdb.query(tsdb_dir, target_id=1, metric=m, limit=10**6)]
                for m in ("ping_ms", "http_ms")
            }

        before = snapshot()
        assert (tsdb_dir / "target-1.db").is_file()
        resp = _backup(env)
        assert resp.status_code == 200, resp.text
        with (
            TemporaryDirectory() as out,
            tarfile.open(_decrypted_backup(resp.content, Path(out)), mode="r:bz2") as tar,
        ):
            archived = sorted(Path(n).name for n in tar.getnames() if n.startswith("data/tsdb/target-"))
        assert archived == ["target-1.db"]
        tsdb.delete_target(tsdb_dir, 1)
        assert snapshot() == {"ping_ms": [], "http_ms": []}
        name = resp.headers["content-disposition"].split("filename=")[1]
        assert _post(env, name, resp.content).status_code == 200
        assert snapshot() == before

    def test_wrong_password_is_rejected(self, env, tmp_path: Path):
        name, payload = _named(_good(tmp_path / "a.tar.bz2"))
        _assert_upload_rejected(env, name, payload, password=PASSWORD + "-wrong", status=401)

    def test_tampered_archive_is_rejected(self, env, tmp_path: Path):
        name, payload = _named(_good(tmp_path / "a.tar.bz2"))
        _assert_upload_rejected(env, name, payload + b"tamper")

    def test_wrong_backup_password_is_rejected_before_archive_validation(self, env, tmp_path, monkeypatch, caplog):
        name, payload = _named(_good(tmp_path / "a.tar.bz2"))

        def unexpected(*_args, **_kwargs):
            raise AssertionError("Unauthenticated plaintext must never be validated")

        monkeypatch.setattr(settings_api, "inspect_backup_archive", unexpected)
        wrong = BACKUP_PASSWORD + "-wrong"
        resp = _assert_upload_rejected(env, name, payload, backup_password=wrong)
        assert wrong not in resp.text and PASSWORD not in resp.text
        assert wrong not in caplog.text and PASSWORD not in caplog.text

    @pytest.mark.parametrize("damage", ["ciphertext", "tag", "truncated", "header"])
    def test_authenticated_envelope_damage_is_rejected_before_validation(self, env, tmp_path, monkeypatch, damage):
        name, payload = _named(_good(tmp_path / "a.tar.bz2"))
        changed = bytearray(payload)
        if damage == "truncated":
            changed = changed[:-1]
        else:
            index = {"ciphertext": 41, "tag": -1, "header": 5}[damage]
            changed[index] ^= 1

        def unexpected(*_args, **_kwargs):
            raise AssertionError("Unauthenticated plaintext must never be validated")

        monkeypatch.setattr(settings_api, "inspect_backup_archive", unexpected)
        _assert_upload_rejected(env, name, bytes(changed))

    def test_wrong_encryption_purpose_is_rejected(self, env, tmp_path):
        name, payload = _named(_good(tmp_path / "a.tar.bz2"), purpose="another-product-backup")
        _assert_upload_rejected(env, name, payload)

    def test_arbitrarily_renamed_encrypted_backup_restores(self, env, tmp_path):
        _name, payload = _named(_good(tmp_path / "a.tar.bz2"))
        resp = _post(env, "arbitrary-upload.bin", payload)
        assert resp.status_code == 200, resp.text
        assert (env[2] / "sqlite" / "justup.db").read_bytes() == DB_BYTES

    def test_renamed_plaintext_archive_is_still_rejected(self, env, tmp_path):
        archive = _good(tmp_path / "a.tar.bz2")
        _assert_upload_rejected(env, "renamed.jupbackup", archive.read_bytes())

    @pytest.mark.parametrize("password", ["x" * 1025, "é" * 513])
    def test_invalid_backup_password_is_rejected_without_echo(self, env, password):
        resp = _assert_upload_rejected(env, "encrypted.jupbackup", b"GBPE\x01", backup_password=password)
        assert password not in resp.text

    def test_restore_rejects_an_empty_backup_password(self, env):
        _assert_upload_rejected(env, "encrypted.jupbackup", b"GBPE\x01", backup_password="", status=422)

    def test_restore_accepts_the_original_short_password_of_an_encrypted_archive(self, env, tmp_path):
        password = BACKUP_PASSWORD[:1]
        name, payload = _named(_good(tmp_path / "a.tar.bz2"), password=password)
        resp = _post(env, name, payload, backup_password=password)
        assert resp.status_code == 200, resp.text
        assert (env[2] / "sqlite" / "justup.db").read_bytes() == DB_BYTES

    @pytest.mark.parametrize("missing", ["password", "backup_password", "file"])
    def test_restore_requires_each_multipart_field(self, env, missing):
        client, token, _data_dir = env
        data = {"password": PASSWORD, "backup_password": BACKUP_PASSWORD}
        files = {"file": ("encrypted.jupbackup", b"GBPE\x01", "application/octet-stream")}
        if missing == "file":
            files = {}
        else:
            del data[missing]
        live = env[2] / "sqlite" / "justup.db"
        before = live.read_bytes()
        resp = client.post(
            "/settings/restore",
            data=data,
            files=files,
            headers={"Authorization": f"Bearer {token}", "X-CSRF-Token": client.cookies.get("csrf_token")},
        )
        assert resp.status_code == 422, resp.text
        assert live.read_bytes() == before

    def test_unencrypted_archive_is_rejected_with_message(self, env, tmp_path: Path):
        archive = _good(tmp_path / "a.tar.bz2")
        resp = _assert_upload_rejected(
            env, "justup_backup_20260101_000000_0123456789abcdef.tar.bz2", archive.read_bytes()
        )
        assert resp.status_code == 400
        assert "encrypted backup is invalid" in resp.json()["detail"]

    def test_encrypted_but_unsafe_archive_is_rejected(self, env, tmp_path: Path):
        info = tarfile.TarInfo("data/sqlite/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        archive = _tar(tmp_path / "evil.tar.bz2", [], extra=info)
        name, payload = _named(archive)
        resp = _post(env, name, payload)
        assert resp.status_code == 400
        assert "Links or special" in resp.json()["detail"]

    def test_encrypted_backup_with_unsupported_schema_is_rejected_before_the_swap(self, env, tmp_path: Path):
        old_db = tmp_path / "old.db"
        raw = sqlite3.connect(old_db)
        raw.execute("CREATE TABLE t(a INTEGER)")
        raw.execute(f"PRAGMA user_version={sqlite_db.SCHEMA_VERSION + 1}")
        raw.commit()
        raw.close()
        archive = _archive(tmp_path / "old.tar.bz2", old_db.read_bytes())
        name, payload = _named(archive)
        live = env[2] / "sqlite" / "justup.db"
        before = live.read_bytes()
        resp = _post(env, name, payload)
        assert resp.status_code == 400
        assert "schema" in resp.json()["detail"]
        assert "not changed" in resp.json()["detail"]
        assert live.read_bytes() == before

    def test_backup_from_newer_application_is_rejected(self, env, tmp_path: Path):
        major, *_rest = get_version().split(".")
        newer = f"{int(major) + 1}.0.0"  # always newer than the installed application
        name, payload = _named(_good(tmp_path / "newer-app.tar.bz2", app_version=newer))
        resp = _post(env, name, payload)
        assert resp.status_code == 400
        assert "Application version must match" in resp.json()["detail"]

    def test_new_backup_carries_udp_configuration_and_port_metadata(self, env):
        _client, _token, data_dir = env
        live = data_dir / "sqlite" / "justup.db"
        conn = sqlite_db.connect(live)
        try:
            tid = sqlite_db.create_target(
                conn,
                {
                    "name": "multi",
                    "host": "multi.example.com",
                    "interval_seconds": 60,
                    "retention_days": 30,
                    "enable_ping": True,
                    "enable_tcp_connect": True,
                    "tcp_host": "multi.example.com",
                    "tcp_ports": "53",
                    "enable_udp_scan": True,
                    "udp_ports": "53",
                },
            )
            sqlite_db.sync_network_ports(conn, tid, tcp_ports=[53], udp_ports=[53])
            sqlite_db.update_network_port_status(conn, tid, "udp", 53, "unknown", raw_state="open|filtered")
            conn.commit()
        finally:
            sqlite_db.close_connection(conn)
        resp = _backup(env)
        assert resp.status_code == 200, resp.text
        name = resp.headers["content-disposition"].split("filename=")[1]
        conn = sqlite_db.connect(live)
        try:
            conn.execute("DELETE FROM targets")
            conn.commit()
        finally:
            sqlite_db.close_connection(conn)
        assert _post(env, name, resp.content).status_code == 200
        conn = sqlite3.connect(f"{live.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            assert conn.execute("SELECT enable_udp_scan, udp_ports FROM targets").fetchone() == (1, "53")
            rows = conn.execute(
                "SELECT protocol, port, status, raw_state, service_identity FROM target_network_ports ORDER BY protocol"
            ).fetchall()
            assert rows == [("tcp", 53, None, None, "unknown"), ("udp", 53, "unknown", "open|filtered", "unknown")]
        finally:
            conn.close()

    def test_failed_staging_validation_leaves_live_database_unchanged(
        self, env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        live = env[2] / "sqlite" / "justup.db"
        conn = sqlite_db.connect(live)
        sqlite_db.set_setting(conn, "live-marker", "unchanged")
        sqlite_db.close_connection(conn)
        before = live.read_bytes()

        def fail_validation(_extracted):
            raise BackupError("Backup validation failed on staging; existing data was not changed.")

        monkeypatch.setattr(settings_api, "validate_staged_database", fail_validation)
        name, payload = _named(_good(tmp_path / "validation-failure.tar.bz2"))
        resp = _post(env, name, payload)
        assert resp.status_code == 400
        assert "existing data was not changed" in resp.json()["detail"]
        assert live.read_bytes() == before

    def test_valid_encrypted_archive_restores(self, env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        def reject_initialization(*_args, **_kwargs):
            raise AssertionError("Restore must validate without initializing or migrating the database")

        monkeypatch.setattr(sqlite_db, "init_schema", reject_initialization)
        name, payload = _named(_good(tmp_path / "a.tar.bz2"))
        resp = _post(env, name, payload)
        assert resp.status_code == 200, resp.text
        assert "Metrics kept for 0 target(s)" in resp.json()["message"]
        assert set(resp.json()) == {
            "ok",
            "message",
            "metrics_kept",
            "metrics_filled",
            "backup_schema_version",
            "current_schema_version",
        }
        assert resp.json()["backup_schema_version"] == resp.json()["current_schema_version"] == sqlite_db.SCHEMA_VERSION
        assert (env[2] / "sqlite" / "justup.db").read_bytes() == DB_BYTES


class TestTokenIsolation:
    def test_other_installation_does_not_share_token_hashes(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        token = "session-token"  # noqa: S105 - throwaway test value
        before = hash_token(token)
        monkeypatch.setenv("JUSTUP_DATA_DIR", str(tmp_path / "other-installation"))
        monkeypatch.setattr(crypto, "_primary_key", None)
        assert hash_token(token) != before


class TestSnapshotAndIntegrity:
    def test_snapshot_is_consistent_during_active_writes(self, tmp_path: Path):
        src = tmp_path / "sqlite"
        src.mkdir()
        db = src / "justup.db"
        conn = sqlite_db.connect(db)
        conn.execute("CREATE TABLE ledger(id INTEGER PRIMARY KEY, a INTEGER NOT NULL, b INTEGER NOT NULL)")
        conn.commit()
        sqlite_db.close_connection(conn)
        stop, wrote = threading.Event(), threading.Event()
        errors: list[Exception] = []

        def writer():
            wconn = sqlite_db.connect(db)
            try:
                while not stop.is_set():
                    with sqlite_db.transaction(wconn):  # a and b always change together
                        wconn.execute("INSERT INTO ledger(a, b) VALUES (1, 1)")
                        wconn.execute("UPDATE ledger SET a = a + 1, b = b + 1")
                    wrote.set()
            except Exception as exc:  # noqa: BLE001 - surfaced by the assertion below
                errors.append(exc)
            finally:
                sqlite_db.close_connection(wconn)

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            assert wrote.wait(5)  # snapshots must overlap real writes
            for index in range(5):
                backup_mod.snapshot_database(src / "justup.db", tmp_path / f"snap{index}" / "justup.db")
        finally:
            stop.set()
            thread.join()
        assert not errors
        for index in range(5):
            backup_mod.check_sqlite_integrity(tmp_path / f"snap{index}" / "justup.db", full=True)
            snap = sqlite3.connect(tmp_path / f"snap{index}" / "justup.db")
            assert snap.execute("SELECT COUNT(*) FROM ledger WHERE a != b").fetchone()[0] == 0
            assert snap.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] > 0
            snap.close()
        assert not list((tmp_path / "snap0").glob("*-wal"))

    def test_snapshot_refuses_existing_destination_and_keeps_it(self, tmp_path: Path):
        src = tmp_path / "sqlite"
        src.mkdir(mode=0o700)
        db = src / "justup.db"
        seed = sqlite3.connect(db)
        seed.execute("CREATE TABLE t (x INTEGER)")
        seed.commit()
        seed.close()
        snap = tmp_path / "snap"
        snap.mkdir(mode=0o700)
        existing = snap / "justup.db"
        existing.write_bytes(b"previous snapshot")
        with pytest.raises(BackupError, match=r"could not snapshot database justup\.db"):
            backup_mod.snapshot_database(db, existing)
        assert existing.read_bytes() == b"previous snapshot"

    def test_authenticated_but_corrupt_database_is_rejected_before_any_swap(self, env, tmp_path: Path):
        data_dir = env[2]
        marker = data_dir / "sqlite" / "keep.txt"
        marker.write_text("original")
        corrupt = DB_BYTES[: len(DB_BYTES) // 2] + b"\x00" * (len(DB_BYTES) // 2)
        name, payload = _named(_good(tmp_path / "bad.tar.bz2", db=corrupt, manifest_db=DB_BYTES))
        resp = _post(env, name, payload)  # the envelope authenticates this corrupt database
        assert resp.status_code == 400
        assert "database" in resp.json()["detail"].lower()
        assert marker.read_text() == "original"

    def test_garbage_in_database_pages_fails_quick_check(self, tmp_path: Path):
        db = tmp_path / "broken.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE t(a TEXT)")
        conn.executemany("INSERT INTO t VALUES (?)", [("x" * 500,)] * 200)
        conn.commit()
        conn.close()
        raw = bytearray(db.read_bytes())
        raw[4096 * 2 : 4096 * 2 + 200] = b"\xff" * 200
        db.write_bytes(bytes(raw))
        with pytest.raises(BackupError):
            backup_mod.check_sqlite_integrity(db, full=True)

    def test_backup_endpoint_archives_a_consistent_snapshot(self, env):
        resp = _backup(env)
        assert resp.status_code == 200, resp.text
        with TemporaryDirectory() as out:
            archive = _decrypted_backup(resp.content, Path(out))
            with tarfile.open(archive) as tar:
                names = tar.getnames()
                manifest_file = tar.extractfile(backup_mod.MANIFEST_PATH)
                database_file = tar.extractfile("data/sqlite/justup.db")
                assert manifest_file is not None and database_file is not None
                manifest = backup_mod.validate_backup_manifest(manifest_file.read())
                snapshot_bytes = database_file.read()
            assert "data/sqlite/justup.db" in names
            assert backup_mod.MANIFEST_PATH in names
            assert resp.content.startswith(b"GBPE\x01")
            snapshot_db = Path(out) / "snapshot.db"
            snapshot_db.write_bytes(snapshot_bytes)
            actual_snapshot_manifest = backup_mod.create_backup_manifest(snapshot_db, scope="settings", members=[])
            assert manifest["format_version"] == 1
            assert manifest["application"]["version"] == get_version()
            assert manifest["database"] == actual_snapshot_manifest["database"]
            assert manifest["created_at"].endswith("Z")
            assert not any(n.endswith(("-wal", "-shm")) for n in names)
            extracted = backup_mod.extract_backup(archive, Path(out) / "x")  # runs the integrity check
            backup_mod.check_sqlite_integrity(extracted / "sqlite" / "justup.db", full=True)

    def test_backup_temp_archive_is_private_and_removed(self, env, monkeypatch):
        seen: list[tuple[Path, int]] = []
        real_temporary = settings_api.tempfile.TemporaryDirectory
        real_encrypt = backup_pipeline.encrypt_archive
        archives: list[tuple[Path, int]] = []

        def spy(*args, **kwargs):
            temporary = real_temporary(*args, **kwargs)
            path = Path(temporary.name)
            seen.append((path, path.stat().st_mode & 0o777))
            return temporary

        def observe_encrypt(source, destination, password):
            assert source.parent.stat().st_mode & 0o777 == 0o700
            real_encrypt(source, destination, password)
            archives.append((destination, destination.stat().st_mode & 0o777))

        monkeypatch.setattr(settings_api.tempfile, "TemporaryDirectory", spy)
        monkeypatch.setattr(backup_pipeline, "encrypt_archive", observe_encrypt)
        assert _backup(env).status_code == 200
        assert seen and all(mode == 0o700 for _path, mode in seen)
        assert archives and all(mode == 0o600 for _path, mode in archives)
        assert all(not path.exists() for path, _mode in [*seen, *archives])

    def test_backup_temp_archive_is_removed_when_archiving_fails(self, env, monkeypatch):
        paths: list[Path] = []
        real_temporary = settings_api.tempfile.TemporaryDirectory

        def spy(*args, **kwargs):
            temporary = real_temporary(*args, **kwargs)
            paths.append(Path(temporary.name))
            return temporary

        monkeypatch.setattr(settings_api.tempfile, "TemporaryDirectory", spy)

        def fail(*_a, **_k):
            raise BackupError("boom")

        monkeypatch.setattr(backup_pipeline, "snapshot_database", fail)
        assert _backup(env).status_code == 500
        assert paths and all(not path.exists() for path in paths)


def _live(env, *statements: str | tuple[str, tuple]) -> None:
    conn = sqlite_db.connect(env[2] / "sqlite" / "justup.db")
    try:
        for statement in statements:
            conn.execute(*((statement,) if isinstance(statement, str) else statement))
        conn.commit()
    finally:
        sqlite_db.close_connection(conn)


def _dump(database: Path) -> dict[str, list[tuple]]:
    conn = sqlite3.connect(database)
    try:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")]
        return {
            table: sorted(conn.execute(f"SELECT * FROM {table}").fetchall(), key=repr)  # noqa: S608
            for table in tables
            if not table.startswith("sqlite_stat")
        }
    finally:
        conn.close()


def _restart(env) -> None:
    """What the process restart after a restore resets, plus a fresh admin session."""
    _client, token, data_dir = env
    sqlite_db.end_quiesce()
    maintenance.end_maintenance()
    reset_all()
    conn = sqlite_db.connect(data_dir / "sqlite" / "justup.db")
    try:
        uid = sqlite_db.get_user_by_username(conn, "root")["id"]
        now = tsdb.utcnow() + timedelta(hours=1)
        sqlite_db.issue_token(conn, user_id=uid, token_hash=hash_token(token), expires_at=now, max_expires_at=now)
    finally:
        sqlite_db.close_connection(conn)


def _series(data_dir: Path, target_id: int) -> list[float]:
    return [point.value for point in tsdb.query(data_dir / "tsdb", target_id=target_id, metric="ping_ms", limit=100)]


def _point(data_dir: Path, target_id: int, value: float, *, days: float = 0) -> None:
    at = tsdb.utcnow() - timedelta(days=days, minutes=1)
    assert tsdb.append_point(
        data_dir / "tsdb", target_id=target_id, metric="ping_ms", value=value, retention_days=365, at=at
    )


def _targets(env, *names: str) -> list[int]:
    conn = sqlite_db.connect(env[2] / "sqlite" / "justup.db")
    try:
        return [_add_target(conn, name=name, host=f"{name}.example.com") for name in names]
    finally:
        sqlite_db.close_connection(conn)


class TestPipelineChecks:
    def test_damaged_application_database_gives_no_backup(self, env):
        _live(
            env,
            "PRAGMA foreign_keys = OFF",
            "INSERT INTO target_recipients(target_id, recipient_id) VALUES (999, 999)",
        )
        resp = _backup(env, scope="settings")
        assert resp.status_code == 500
        assert "did not pass its checks" in resp.json()["detail"]
        assert "attachment" not in resp.headers.get("content-disposition", "")
        _assert_no_backup_recorded(env)

    def test_damaged_metrics_give_no_backup_but_settings_only_still_works(self, env):
        data_dir = env[2]
        (target_id,) = _targets(env, "one")
        for hours in range(1, 30):
            _point(data_dir, target_id, float(hours), days=hours / 24)
        store = data_dir / "tsdb" / f"target-{target_id}.db"
        with tsdb.open_store(store, options=tsdb._OPTIONS, create=False) as opened:  # noqa: SLF001
            opened.flush()
        raw = sqlite3.connect(store)
        chunk_id, payload = raw.execute("SELECT chunk_id, payload FROM metric_chunks LIMIT 1").fetchone()
        damaged = bytearray(payload)
        damaged[len(damaged) // 2] ^= 0xFF  # SQLite pages stay valid; only the chunk checksum no longer matches
        raw.execute("UPDATE metric_chunks SET payload = ? WHERE chunk_id = ?", (bytes(damaged), chunk_id))
        raw.commit()
        raw.close()

        resp = _backup(env)
        assert resp.status_code == 500
        assert f"metrics of target {target_id} are damaged" in resp.json()["detail"]
        assert "settings only" in resp.json()["detail"]
        _assert_no_backup_recorded(env)
        assert _backup(env, scope="settings").status_code == 200

    def test_cleanup_removes_transient_rows_and_vacuum_leaves_the_rest_unchanged(self, env):
        data_dir = env[2]
        (target_id,) = _targets(env, "one")
        stamp = "2026-01-01T00:00:00+00:00"
        queue = (
            "INSERT INTO notification_queue(notification_type, channel_type, recipient_name, recipient_address, "
            "payload, status, next_retry_at, created_at, updated_at) "
            "VALUES ('alert', 'email', 'r', 'a@example.com', '{}', ?, ?, ?, ?)"
        )
        _live(
            env,
            *((queue, (status, stamp, stamp, stamp)) for status in ("pending", "processing", "sent", "failed")),
            (
                "INSERT INTO login_attempts(ip_address, last_attempt_at, created_at) VALUES ('x', ?, ?)",
                (stamp, stamp),
            ),
            ("INSERT INTO scheduler_runs VALUES ('run', ?, ?)", (stamp, stamp)),
            ("INSERT INTO target_locks VALUES (?, 'run', ?, ?)", (target_id, stamp, stamp)),
            (
                (
                    "INSERT INTO alert_dispatch_outbox(alert_id, event_type, target_id, target_name, failed_service, "
                    "started_at, next_attempt_at, created_at, updated_at) "
                    "VALUES ('a', 'open', ?, 't', 'ping', ?, ?, ?, ?)"
                ),
                (target_id, stamp, stamp, stamp, stamp),
            ),
        )
        live = data_dir / "sqlite" / "justup.db"
        before = _dump(live)
        resp = _backup(env, scope="settings")
        assert resp.status_code == 200, resp.text
        after = _dump(live)
        after["settings"] = [row for row in after["settings"] if row[0] != "last_backup_at"]
        assert after == before  # the live database is never cleaned
        with TemporaryDirectory() as out:
            extracted = backup_mod.extract_backup(_decrypted_backup(resp.content, Path(out)), Path(out) / "x")
            stored = _dump(extracted / "sqlite" / "justup.db")
        for table in ("auth_tokens", "login_attempts", "scheduler_runs", "target_locks", "alert_dispatch_outbox"):
            assert stored.pop(table) == [], table
            del before[table]
        assert sorted(row[7] for row in stored["notification_queue"]) == ["failed", "sent"]
        del before["notification_queue"], stored["notification_queue"]
        stored.pop("sqlite_sequence", None), before.pop("sqlite_sequence", None)
        assert stored == before


def _assert_no_backup_recorded(env) -> None:
    conn = sqlite_db.connect(env[2] / "sqlite" / "justup.db")
    try:
        assert sqlite_db.get_setting(conn, "last_backup_at", None) is None
    finally:
        sqlite_db.close_connection(conn)


class TestSignature:
    def test_tampered_member_is_rejected(self, env, tmp_path: Path):
        entries = dict(_entries())
        entries[backup_mod.APP_DB_MEMBER] = _app_db_with("DELETE FROM settings", "CREATE TABLE extra(a)")
        name, payload = _named(_tar(tmp_path / "a.tar.bz2", list(entries.items())))
        assert "was modified" in _assert_upload_rejected(env, name, payload).json()["detail"]

    def test_tampered_manifest_is_rejected(self, env, tmp_path: Path):
        entries = dict(_entries())
        entries[backup_mod.MANIFEST_PATH] = entries[backup_mod.MANIFEST_PATH].replace(b"2026-01-01", b"2026-01-02")
        name, payload = _named(_tar(tmp_path / "a.tar.bz2", list(entries.items())))
        assert "signature is invalid" in _assert_upload_rejected(env, name, payload).json()["detail"]

    def test_backup_of_another_installation_key_is_rejected(self, env, tmp_path: Path, monkeypatch):
        with monkeypatch.context() as patch:
            patch.setattr(backup_mod, "derive_domain_keys", lambda _info: [b"k" * 32])
            name, payload = _named(_good(tmp_path / "a.tar.bz2"))
        resp = _assert_upload_rejected(env, name, payload)
        assert "different installation key" in resp.json()["detail"]


class TestMetricsRestore:
    def test_existing_metrics_win_and_only_missing_ones_are_filled(self, env):
        data_dir = env[2]
        kept, missing, stale = _targets(env, "kept", "missing", "stale")
        for target_id in (kept, missing, stale):
            _point(data_dir, target_id, 1.0, days=1)
        payload = _backup(env).content
        _point(data_dir, kept, 2.0)
        _point(data_dir, kept, 3.0, days=30)
        tsdb.delete_target(data_dir / "tsdb", missing)
        tsdb.delete_target(data_dir / "tsdb", stale)
        _point(data_dir, stale, 4.0, days=30)  # nothing in the backup's window

        resp = _post(env, "a.jupbackup", payload)
        assert resp.status_code == 200, resp.text
        assert (resp.json()["metrics_kept"], resp.json()["metrics_filled"]) == (1, 2)
        assert _series(data_dir, kept) == [3.0, 1.0, 2.0]
        assert _series(data_dir, missing) == _series(data_dir, stale) == [1.0]

    def test_restoring_twice_equals_restoring_once(self, env):
        data_dir = env[2]
        first, second = _targets(env, "first", "second")
        _point(data_dir, first, 1.0, days=1)
        _point(data_dir, second, 2.0, days=1)
        payload = _backup(env).content
        tsdb.delete_target(data_dir / "tsdb", second)
        live = data_dir / "sqlite" / "justup.db"

        states = []
        for _ in range(2):
            assert _post(env, "a.jupbackup", payload).status_code == 200
            states.append((_dump(live), _series(data_dir, first), _series(data_dir, second)))
            assert not list(data_dir.glob(".restore-*"))
            _restart(env)
        states[0][0].pop("auth_tokens"), states[1][0].pop("auth_tokens")
        assert states[0] == states[1]

    @pytest.mark.parametrize("scope", ["settings", "settings_metrics_7d"])
    def test_a_reused_id_never_shows_another_targets_history(self, env, scope):
        data_dir = env[2]
        (target_id,) = _targets(env, "original")
        _point(data_dir, target_id, 1.0, days=1)
        payload = _backup(env, scope=scope).content
        _live(env, ("UPDATE targets SET created_at = '2030-01-01 00:00:00' WHERE id = ?", (target_id,)))
        tsdb.delete_target(data_dir / "tsdb", target_id)
        _point(data_dir, target_id, 9.0)

        assert _post(env, "a.jupbackup", payload).status_code == 200
        assert _series(data_dir, target_id) == ([] if scope == "settings" else [1.0])
        (retired,) = (data_dir / "tsdb-retired").glob("*.db")  # moved aside, not deleted
        assert retired.name.endswith(f"target-{target_id}.db")

    def test_ids_with_files_are_not_handed_out_again_and_keep_their_owner(self, env):
        data_dir = env[2]
        older = _backup(env, scope="settings").content
        (target_id,) = _targets(env, "later")
        _point(data_dir, target_id, 5.0, days=1)
        newer = _backup(env).content

        assert _post(env, "old.jupbackup", older).status_code == 200
        _restart(env)
        (fresh,) = _targets(env, "fresh")
        assert fresh > target_id
        _point(data_dir, target_id, 6.0)  # stands for history the newer backup does not have

        assert _post(env, "new.jupbackup", newer).status_code == 200
        assert _series(data_dir, target_id) == [5.0, 6.0]

    def test_empty_backup_keeps_live_older_history_even_on_double_restore(self, env):
        data_dir = env[2]
        (target_id,) = _targets(env, "paused")
        _point(data_dir, target_id, 4.0, days=30)
        payload = _backup(env).content

        for _ in range(2):
            resp = _post(env, "paused.jupbackup", payload)
            assert resp.status_code == 200, resp.text
            assert (resp.json()["metrics_kept"], resp.json()["metrics_filled"]) == (1, 0)
            assert _series(data_dir, target_id) == [4.0]
            assert not list((data_dir / "tsdb-retired").glob("*.db"))
            _restart(env)

    def test_replaced_readable_metrics_move_to_retired_and_double_restore_is_idempotent(self, env):
        data_dir = env[2]
        (target_id,) = _targets(env, "resumed")
        _point(data_dir, target_id, 1.0, days=1)
        payload = _backup(env).content
        tsdb.delete_target(data_dir / "tsdb", target_id)
        _point(data_dir, target_id, 4.0, days=30)

        first = _post(env, "resumed.jupbackup", payload)
        assert first.status_code == 200, first.text
        assert (first.json()["metrics_kept"], first.json()["metrics_filled"]) == (0, 1)
        assert _series(data_dir, target_id) == [1.0]
        retired = list((data_dir / "tsdb-retired").glob("*.db"))
        assert len(retired) == 1
        assert retired[0].name.endswith(f"target-{target_id}.db")
        _restart(env)

        second = _post(env, "resumed.jupbackup", payload)
        assert second.status_code == 200, second.text
        assert (second.json()["metrics_kept"], second.json()["metrics_filled"]) == (1, 0)
        assert _series(data_dir, target_id) == [1.0]
        assert len(list((data_dir / "tsdb-retired").glob("*.db"))) == 1

    def test_notification_worker_sends_nothing_again_after_restore(self, env, monkeypatch):
        from app.monitor.scheduler import MonitorScheduler
        from app.services.notifications import spooler as spooler_module

        # The spooler is a process-wide singleton bound to whichever database created it first.
        monkeypatch.setattr(spooler_module, "_spooler", None)
        data_dir = env[2]
        db_path = data_dir / "sqlite" / "justup.db"
        # Recent enough that a surviving row would be sent rather than expired.
        stamp = (tsdb.utcnow() - timedelta(minutes=1)).isoformat()
        queue = (
            "INSERT INTO notification_queue(notification_type, channel_type, recipient_name, recipient_address, "
            "payload, status, next_retry_at, created_at, updated_at) "
            "VALUES ('alert', 'email', 'r', 'a@example.com', '{}', ?, ?, ?, ?)"
        )
        outbox = (
            "INSERT INTO alert_dispatch_outbox(alert_id, event_type, target_id, target_name, failed_service, "
            "started_at, status, next_attempt_at, created_at, updated_at) "
            "VALUES ('a1', 'open', 1, 't', 'ping', ?, 'pending', ?, ?, ?)"
        )
        _live(env, *((queue, (status, stamp, stamp, stamp)) for status in ("pending", "processing", "sent", "failed")))
        _live(env, (outbox, (stamp, stamp, stamp, stamp)))
        payload = _backup(env, scope="settings").content

        assert _post(env, "spooler.jupbackup", payload).status_code == 200
        _restart(env)

        sched = MonitorScheduler(get_conn=lambda: sqlite_db.connect(db_path), tsdb_dir=data_dir / "tsdb")
        dispatcher, send_email = mock.Mock(), mock.Mock(return_value=True)
        monkeypatch.setattr(sched, "_run_epoch", 1)
        monkeypatch.setattr(sched, "_get_dispatcher", dispatcher)
        monkeypatch.setattr(sched, "_send_spooler_email", send_email)
        sched.on_notification_failed = mock.Mock()

        async def one_iteration() -> None:
            sched.on_notification_ok = sched.request_notification_stop
            await asyncio.wait_for(sched.run_notification_worker(), timeout=30)

        asyncio.run(one_iteration())
        sched.on_notification_failed.assert_not_called()
        dispatcher.assert_not_called()
        send_email.assert_not_called()


class TestRestoreQuiescing:
    def test_restore_does_not_close_foreign_connections_and_waits(self, env, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(settings_api, "RESTORE_QUIESCE_TIMEOUT_SECONDS", 0.3)
        app_db = env[2] / "sqlite" / "justup.db"
        other = sqlite_db.connect(app_db)  # a running user that never finishes
        try:
            name, payload = _named(_good(tmp_path / "a.tar.bz2"))
            resp = _post(env, name, payload)
            assert resp.status_code == 503
            assert other.execute("SELECT 1").fetchone()[0] == 1  # handle was NOT closed under its user
            _c = sqlite_db.connect(app_db)  # block lifted again: new connections work
            sqlite_db.close_connection(_c)
        finally:
            sqlite_db.close_connection(other)
            sqlite_db.end_quiesce()

    def test_restore_waits_for_a_live_sqlite_transaction_then_applies(self, env, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(settings_api, "RESTORE_QUIESCE_TIMEOUT_SECONDS", 5.0)
        db_path = env[2] / "sqlite" / "justup.db"
        other = sqlite_db.connect(db_path)
        other.execute("BEGIN IMMEDIATE")
        quiesce_waiting = threading.Event()
        real_sleep = sqlite_db.time.sleep

        def observe_quiesce_wait(seconds):
            quiesce_waiting.set()
            real_sleep(seconds)

        monkeypatch.setattr(sqlite_db.time, "sleep", observe_quiesce_wait)
        name, payload = _named(_good(tmp_path / "a.tar.bz2"))
        responses = []
        restore = threading.Thread(target=lambda: responses.append(_post(env, name, payload)))
        try:
            restore.start()
            assert quiesce_waiting.wait(5)  # endpoint is waiting for the open connection
            assert restore.is_alive()
            assert other.execute("SELECT 1").fetchone()[0] == 1
            sqlite_db.close_connection(other)  # closes the transaction and releases the restore
            restore.join(10)
            assert not restore.is_alive()
            assert len(responses) == 1 and responses[0].status_code == 200, (
                responses[0].text if responses else "restore request produced no response"
            )
        finally:
            sqlite_db.close_connection(other)
            if restore.ident is not None:
                restore.join(10)
            sqlite_db.end_quiesce()

    def test_successful_restore_keeps_database_quiesced_until_restart(self, env, tmp_path: Path):
        try:
            name, payload = _named(_good(tmp_path / "a.tar.bz2"))
            assert _post(env, name, payload).status_code == 200
            with pytest.raises(sqlite_db.DatabaseQuiescedError):
                sqlite_db.connect(env[2] / "sqlite" / "justup.db")
        finally:
            sqlite_db.end_quiesce()


class TestQuiesceRace:
    """begin_quiesce() and connect() are atomic against each other: no connection escapes uncounted."""

    def test_quiesce_waits_for_a_connect_already_past_admission(self, tmp_path: Path, monkeypatch):
        db = tmp_path / "race.db"
        sqlite_db.close_connection(sqlite_db.connect(db))
        connect_entered, release_connect, quiesce_waiting = threading.Event(), threading.Event(), threading.Event()
        connection_closed = threading.Event()
        real_connect = sqlite_db.sqlite3.connect
        real_sleep = sqlite_db.time.sleep
        results: list[bool] = []

        def gated_connect(database, **kwargs):
            if str(database) == str(db):
                connect_entered.set()
                if not release_connect.wait(5):
                    raise TimeoutError("test did not release the admitted SQLite connect")
            return real_connect(database, **kwargs)

        def observe_quiesce_wait(seconds):
            quiesce_waiting.set()
            real_sleep(seconds)

        monkeypatch.setattr(sqlite_db.sqlite3, "connect", gated_connect)
        monkeypatch.setattr(sqlite_db.time, "sleep", observe_quiesce_wait)

        def connect_and_close():
            conn = sqlite_db.connect(db)
            sqlite_db.close_connection(conn)
            connection_closed.set()

        connector = threading.Thread(target=connect_and_close)
        quiescer = threading.Thread(target=lambda: results.append(sqlite_db.begin_quiesce(timeout=5)))
        try:
            connector.start()
            assert connect_entered.wait(5)
            quiescer.start()
            assert quiesce_waiting.wait(5)  # begin_quiesce observed the pending connect and is draining it
            assert results == []
            release_connect.set()
            connector.join(5)
            quiescer.join(5)
            assert not connector.is_alive() and not quiescer.is_alive()
            assert connection_closed.is_set()
            assert results == [True]
            assert sqlite_db.get_connection_stats()["pending_connects"] == 0
            assert sqlite_db.get_connection_stats()["currently_open"] == 0
        finally:
            release_connect.set()
            connector.join(5)
            if quiescer.ident is not None:
                quiescer.join(5)
            sqlite_db.end_quiesce()

    def test_failed_connect_leaves_no_pending_count_and_does_not_block_quiesce(self, tmp_path: Path, monkeypatch):
        def boom(*_a, **_k):
            raise sqlite3.OperationalError("unable to open")

        monkeypatch.setattr(sqlite_db.sqlite3, "connect", boom)
        with pytest.raises(sqlite3.OperationalError):
            sqlite_db.connect(tmp_path / "x.db")
        monkeypatch.undo()
        assert sqlite_db.get_connection_stats()["pending_connects"] == 0
        assert sqlite_db.begin_quiesce(timeout=1)

    def test_invalid_pragma_rejects_before_open_and_releases_pending(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(sqlite_db, "SYNCHRONOUS_MODE", "FULL; SELECT 1")
        with pytest.raises(ValueError):
            sqlite_db.connect(tmp_path / "p.db")
        assert not (tmp_path / "p.db").exists()
        assert sqlite_db.get_connection_stats()["pending_connects"] == 0
        assert sqlite_db.get_connection_stats()["currently_open"] == 0

    def test_close_connection_is_idempotent(self, tmp_path: Path):
        before = sqlite_db.get_connection_stats()
        conn = sqlite_db.connect(tmp_path / "c.db")
        sqlite_db.close_connection(conn)
        sqlite_db.close_connection(conn)
        after = sqlite_db.get_connection_stats()
        assert after["total_closed"] - before["total_closed"] == 1
        assert after["currently_open"] == before["currently_open"]

    def test_second_quiesce_does_not_lift_the_first(self, tmp_path: Path):
        assert sqlite_db.begin_quiesce(timeout=1)
        assert not sqlite_db.begin_quiesce(timeout=0.1)
        with pytest.raises(sqlite_db.DatabaseQuiescedError):
            sqlite_db.connect(tmp_path / "q.db")


class TestCoordinatedMaintenance:
    """Backup and restore coordinate with TSDB/SQLite writers through the maintenance state."""

    def test_backup_archives_complete_tsdb_series_while_writers_append(self, env):
        _client, _token, data_dir = env
        tsdb_dir = data_dir / "tsdb"
        conn = sqlite_db.connect(data_dir / "sqlite" / "justup.db")
        try:
            _add_target(conn)
        finally:
            sqlite_db.close_connection(conn)
        for i in range(5):
            tsdb.append_point(tsdb_dir, target_id=1, metric="ping_ms", value=i, retention_days=30)
        stop = threading.Event()

        def writer():
            n = 0
            while not stop.is_set():
                tsdb.append_point(tsdb_dir, target_id=1, metric="ping_ms", value=float(n), retention_days=30)
                n += 1

        t = threading.Thread(target=writer)
        t.start()
        try:
            resp = _backup(env)
        finally:
            stop.set()
            t.join(5)
        assert resp.status_code == 200, resp.text
        with TemporaryDirectory() as out:
            archive = _decrypted_backup(resp.content, Path(out))
            with tarfile.open(archive) as tar:
                names = tar.getnames()
                member = tar.extractfile("data/tsdb/target-1.db")
                snapshot_dir = Path(out) / "snapshot"
                snapshot_dir.mkdir(mode=0o700)
                extracted = snapshot_dir / "target-1.db"
                extracted.write_bytes(member.read())
                extracted.chmod(0o600)
            assert not any(n.endswith((".lock", "-wal", "-shm", "-journal")) for n in names)
            points = tsdb.query(snapshot_dir, target_id=1, metric="ping_ms", limit=10**6)
            assert len(points) >= 5
            assert all(isinstance(point.value, float) for point in points)

    def test_backup_is_refused_with_retry_after_during_maintenance(self, env):
        assert maintenance.begin_maintenance(timeout=1)
        resp = _backup(env)
        assert resp.status_code == 503
        assert resp.headers["retry-after"] == "30"
        maintenance.end_maintenance()
        assert _backup(env).status_code == 200

    def test_restore_waits_until_a_running_backup_snapshot_finishes(self, env, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(settings_api, "RESTORE_QUIESCE_TIMEOUT_SECONDS", 5.0)
        backup_entered, release_backup, restore_waiting = threading.Event(), threading.Event(), threading.Event()
        real_snapshot = backup_pipeline.snapshot_database
        real_condition_wait = maintenance._COND.wait  # noqa: SLF001 - event hook for the restore drain

        def blocked_snapshot(source: Path, destination: Path):
            backup_entered.set()
            if not release_backup.wait(5):
                raise TimeoutError("test did not release the backup snapshot")
            return real_snapshot(source, destination)

        def observe_restore_wait(timeout=None):
            restore_waiting.set()
            return real_condition_wait(timeout)

        monkeypatch.setattr(backup_pipeline, "snapshot_database", blocked_snapshot)
        monkeypatch.setattr(maintenance._COND, "wait", observe_restore_wait)  # noqa: SLF001
        backup_responses, restore_responses = [], []
        backup = threading.Thread(target=lambda: backup_responses.append(_backup(env)))
        name, payload = _named(_good(tmp_path / "overlap.tar.bz2"))
        restore = threading.Thread(target=lambda: restore_responses.append(_post(env, name, payload)))
        try:
            backup.start()
            assert backup_entered.wait(5)  # snapshot is inside the backup work section
            restore.start()
            assert restore_waiting.wait(5)  # restore has begun draining active work
            assert maintenance.is_active()
            assert not backup_responses and not restore_responses
            release_backup.set()
            backup.join(15)
            restore.join(15)
            assert not backup.is_alive() and not restore.is_alive()
            assert len(backup_responses) == 1 and backup_responses[0].status_code == 200
            assert len(restore_responses) == 1 and restore_responses[0].status_code == 200
        finally:
            release_backup.set()
            backup.join(10)
            if restore.ident is not None:
                restore.join(10)
            sqlite_db.end_quiesce()
            maintenance.end_maintenance()

    def test_restore_waits_for_a_running_tsdb_writer_then_applies(self, env, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(settings_api, "RESTORE_QUIESCE_TIMEOUT_SECONDS", 5.0)
        name, payload = _named(_good(tmp_path / "a.tar.bz2"))
        entered, release = threading.Event(), threading.Event()
        restore_waiting = threading.Event()
        real_condition_wait = maintenance._COND.wait  # noqa: SLF001 - event hook for the restore drain

        def observe_restore_wait(timeout=None):
            restore_waiting.set()
            return real_condition_wait(timeout)

        monkeypatch.setattr(maintenance._COND, "wait", observe_restore_wait)  # noqa: SLF001

        def writer():
            with maintenance.work_section():  # e.g. a scheduler iteration writing TSDB points
                entered.set()
                release.wait(5)

        t = threading.Thread(target=writer)
        t.start()
        assert entered.wait(5)
        responses = []
        restore = threading.Thread(target=lambda: responses.append(_post(env, name, payload)))
        try:
            restore.start()
            assert restore_waiting.wait(5)
            assert restore.is_alive()
            release.set()
            restore.join(10)
            assert not restore.is_alive()
        finally:
            release.set()
            t.join(5)
            if restore.ident is not None:
                restore.join(10)
        assert len(responses) == 1 and responses[0].status_code == 200, (
            responses[0].text if responses else "restore request produced no response"
        )
        assert (env[2] / "sqlite" / "justup.db").read_bytes() == DB_BYTES

    def test_restore_503_changes_nothing_and_resets_the_state(self, env, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(settings_api, "RESTORE_QUIESCE_TIMEOUT_SECONDS", 0.3)
        db_file = env[2] / "sqlite" / "justup.db"
        before = db_file.read_bytes()
        name, payload = _named(_good(tmp_path / "a.tar.bz2"))
        entered, release = threading.Event(), threading.Event()

        def stuck_writer():
            with maintenance.work_section():
                entered.set()
                release.wait(5)

        t = threading.Thread(target=stuck_writer)
        t.start()
        assert entered.wait(5)
        try:
            resp = _post(env, name, payload)
        finally:
            release.set()
            t.join(5)
        assert resp.status_code == 503
        assert resp.headers["retry-after"] == "30"
        assert db_file.read_bytes() == before
        assert not list(env[2].glob(".restore-*"))  # staging directory cleaned up
        assert not maintenance.is_active()  # refusal lifted
        with maintenance.work_section():
            pass
        _c = sqlite_db.connect(db_file)  # database not left quiesced
        sqlite_db.close_connection(_c)

    def test_sqlite_user_timeout_also_resets_maintenance(self, env, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(settings_api, "RESTORE_QUIESCE_TIMEOUT_SECONDS", 0.3)
        other = sqlite_db.connect(env[2] / "sqlite" / "justup.db")
        try:
            name, payload = _named(_good(tmp_path / "a.tar.bz2"))
            assert _post(env, name, payload).status_code == 503
        finally:
            sqlite_db.close_connection(other)
        assert not maintenance.is_active()

    def test_failed_restore_with_rollback_resets_everything(self, env, tmp_path: Path, monkeypatch):
        from app.utils.time import utcnow

        def fail(*_a, **_k):
            raise backup_restore.RestoreFailedError("restore failed", rolled_back=True)

        monkeypatch.setattr(settings_api, "apply_restore", fail)
        name, payload = _named(_good(tmp_path / "a.tar.bz2"))
        generation_before = maintenance.current_generation()
        assert _post(env, name, payload).status_code == 500
        assert not maintenance.is_active()
        # No data was replaced (rolled back), so pre-restore in-flight work must not be made stale.
        assert maintenance.current_generation() == generation_before
        _c = sqlite_db.connect(env[2] / "sqlite" / "justup.db")
        sqlite_db.close_connection(_c)
        now = utcnow()
        tsdb_dir = env[2] / "tsdb"
        tsdb.append_point(tsdb_dir, target_id=1, metric="ping_ms", value=17, retention_days=30, at=now)
        points = tsdb.query_auto_resolution(
            tsdb_dir,
            target_id=1,
            metric="ping_ms",
            since=now - timedelta(seconds=1),
            until=now + timedelta(seconds=1),
            limit=10,
        )
        assert len(points) == 1 and points[0].value == 17

    def test_unexpected_error_during_swap_resets_everything(self, env, tmp_path: Path, monkeypatch):
        from app.utils.time import utcnow

        def explode(*_a, **_k):
            raise OSError("disk gone")

        monkeypatch.setattr(settings_api, "apply_restore", explode)
        name, payload = _named(_good(tmp_path / "a.tar.bz2"))
        generation_before = maintenance.current_generation()
        with pytest.raises(OSError, match="disk gone"):
            _post(env, name, payload)
        assert not maintenance.is_active()
        assert maintenance.current_generation() == generation_before  # swap never confirmed
        _c = sqlite_db.connect(env[2] / "sqlite" / "justup.db")
        sqlite_db.close_connection(_c)
        now = utcnow()
        tsdb_dir = env[2] / "tsdb"
        tsdb.append_point(tsdb_dir, target_id=1, metric="ping_ms", value=23, retention_days=30, at=now)
        points = tsdb.query_auto_resolution(
            tsdb_dir,
            target_id=1,
            metric="ping_ms",
            since=now - timedelta(seconds=1),
            until=now + timedelta(seconds=1),
            limit=10,
        )
        assert len(points) == 1 and points[0].value == 23

    def test_failed_rollback_keeps_the_system_blocked(self, env, tmp_path: Path, monkeypatch):
        def fail(*_a, **_k):
            raise backup_restore.RestoreFailedError("rollback failed", rolled_back=False, rollback_dir=tmp_path)

        monkeypatch.setattr(settings_api, "apply_restore", fail)
        name, payload = _named(_good(tmp_path / "a.tar.bz2"))
        generation_before = maintenance.current_generation()
        assert _post(env, name, payload).status_code == 500
        assert maintenance.is_active()  # data state unknown: no worker may write until restart
        # apply_restore never returned, so the swap was not confirmed and the generation is unchanged.
        assert maintenance.current_generation() == generation_before
        with pytest.raises(sqlite_db.DatabaseQuiescedError):
            sqlite_db.connect(env[2] / "sqlite" / "justup.db")

    def test_successful_restore_keeps_workers_blocked_until_restart(self, env, tmp_path: Path):
        name, payload = _named(_good(tmp_path / "a.tar.bz2"))
        generation_before = maintenance.current_generation()
        assert _post(env, name, payload).status_code == 200
        assert maintenance.is_active()
        # A confirmed swap advances the data generation so pre-restore work is rejected as stale.
        assert maintenance.current_generation() == generation_before + 1

    def test_two_simultaneous_restores_reject_second_before_extraction(self, env, tmp_path: Path, monkeypatch):
        name, payload = _named(_good(tmp_path / "a.tar.bz2"))

        real_extract = settings_api.extract_backup
        first_in = threading.Event()
        release = threading.Event()
        calls = {"n": 0}
        calls_lock = threading.Lock()

        def blocking_extract(upload_path, dest, *args, **kwargs):
            with calls_lock:
                calls["n"] += 1
                mine = calls["n"]
            if mine == 1:
                first_in.set()
                release.wait(5)  # first restore holds the guard here
            return real_extract(upload_path, dest, *args, **kwargs)

        monkeypatch.setattr(settings_api, "extract_backup", blocking_extract)

        first_result: list[int] = []

        def first_restore():
            first_result.append(_post(env, name, payload).status_code)

        t = threading.Thread(target=first_restore)
        t.start()
        try:
            assert first_in.wait(5)  # first restore is now blocked inside extraction, holding the guard
            open_before = sqlite_db.get_connection_stats()["currently_open"]

            # Second restore must be rejected fast, before any extraction of its own.
            second = _post(env, name, payload)
            assert second.status_code == 503
            assert second.headers["retry-after"] == "30"
            with calls_lock:
                assert calls["n"] == 1  # the second restore never reached extract_backup
            # No second handle was left open by the rejected restore.
            assert sqlite_db.get_connection_stats()["currently_open"] <= open_before
        finally:
            release.set()
            t.join(5)
        assert first_result == [200]


# Hardening of the manifest-based restore: versions and hostile databases


def _app_db_with(*statements: str, db: bytes = DB_BYTES) -> bytes:
    """An application database with extra statements applied (foreign keys off)."""
    with TemporaryDirectory() as tmp:
        db_file = Path(tmp) / "justup.db"
        db_file.write_bytes(db)
        raw = sqlite3.connect(db_file)
        try:
            raw.execute("PRAGMA foreign_keys = OFF")
            for statement in statements:
                raw.execute(statement)
            raw.commit()
        finally:
            raw.close()
        return db_file.read_bytes()


def _archive(path: Path, db: bytes, *, app_version: str | None = None, extra=()) -> Path:
    """A plaintext staging archive whose manifest describes ``db`` exactly."""
    manifest = None if app_version is None else _manifest_bytes(db, app_version=app_version)
    return _tar(path, _entries(db, manifest, extra))


def _database_with_secret(directory: Path, location: str, secret: str) -> bytes:
    path = directory / "source.db"
    path.write_bytes(DB_BYTES)
    conn = sqlite_db.connect(path)
    try:
        if location == "settings":
            sqlite_db.set_setting(conn, "future-encrypted-setting", secret)
        else:
            sqlite_db.create_target(
                conn,
                {
                    "name": "protected",
                    "host": "example.com",
                    "interval_seconds": 60,
                    "retention_days": 30,
                    "http_password": secret,
                },
            )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        sqlite_db.close_connection(conn)
    return path.read_bytes()


class TestStoredSecretCompatibility:
    @pytest.mark.parametrize("location", ["settings", "targets"])
    def test_source_key_failure_rejects_before_swap_without_state_change(self, env, tmp_path, monkeypatch, location):
        with monkeypatch.context() as source:
            source.setenv("JUSTUP_DATA_DIR", str(tmp_path / "source-installation"))
            crypto.validate_encryption_key()
            secret = crypto.encrypt_secret("source stored " + "credential")
        assert secret.startswith("enc$")
        database = _database_with_secret(tmp_path, location, secret)
        _assert_rejected(env, _archive(tmp_path / "source.tar.bz2", database), "existing data was not changed")

    @pytest.mark.parametrize("location", ["settings", "targets"])
    def test_same_installation_secrets_remain_decryptable_after_restore(self, env, tmp_path, location):
        plaintext = "stored test " + "credential"
        secret = crypto.encrypt_secret(plaintext)
        database = _database_with_secret(tmp_path, location, secret)
        name, payload = _named(_archive(tmp_path / "source.tar.bz2", database))
        resp = _post(env, name, payload)
        assert resp.status_code == 200, resp.text
        live = env[2] / "sqlite" / "justup.db"
        conn = sqlite3.connect(f"{live.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            if location == "settings":
                stored = conn.execute(
                    "SELECT value FROM settings WHERE key = ?", ("future-encrypted-setting",)
                ).fetchone()[0]
                stored = json.loads(stored)
            else:
                stored = conn.execute("SELECT http_password FROM targets").fetchone()[0]
            assert stored == secret and crypto.decrypt_secret(stored) == plaintext
        finally:
            conn.close()


def _assert_rejected(env, archive: Path, fragment: str, status: int = 400) -> None:
    live = env[2] / "sqlite" / "justup.db"
    before = live.read_bytes()
    name, payload = _named(archive)
    resp = _post(env, name, payload)
    assert resp.status_code == status, resp.text
    assert fragment in resp.json()["detail"], resp.json()["detail"]
    assert live.read_bytes() == before
    assert not maintenance.is_active()
    assert not list(env[2].glob(".restore-*"))
    sqlite_db.close_connection(sqlite_db.connect(live))  # still usable: nothing was quiesced


class TestApplicationVersionCompatibility:
    """Only the exact application release may restore its backups."""

    @pytest.fixture
    def installed(self, monkeypatch: pytest.MonkeyPatch):
        import app.utils.version as version_module

        def use(version: str) -> None:
            monkeypatch.setattr(version_module, "get_version", lambda: version)

        return use

    @staticmethod
    def _check(backup_version: str) -> None:
        manifest = backup_mod.validate_backup_manifest(_manifest_bytes(DB_BYTES, app_version=backup_version))
        backup_mod.validate_backup_compatibility(manifest)

    @pytest.mark.parametrize(
        ("installed_version", "backup_version"),
        [
            ("1.0.2", "1.0.2"),
            ("1.0.10", "1.0.10"),
            ("1.1.0rc1", "1.1.0rc1"),
            ("1.1.0+build7", "1.1.0+build7"),
        ],
    )
    def test_accepted(self, installed, installed_version: str, backup_version: str):
        installed(installed_version)
        self._check(backup_version)

    @pytest.mark.parametrize(
        ("installed_version", "backup_version"),
        [
            ("1.0.9", "1.0.10"),
            ("1.0.2", "1.0.2.1"),
            ("1.1.0rc1", "1.1.0"),
            ("1.0.2", "1.0.2.post1"),
            ("1.0.2", "1.0.2-1"),
            ("1.1.0rc1", "1.1.0rc2"),
            ("1.0.2", "v-unknown"),
            ("1.0.2", "1.0.2.0"),
            ("1.0.10", "1.0.9"),
            ("1.0.2.1", "1.0.2"),
            ("1.1.0", "1.1.0rc1"),
            ("1.1.0", "1.1.0+build7"),
        ],
    )
    def test_rejected(self, installed, installed_version: str, backup_version: str):
        installed(installed_version)
        with pytest.raises(BackupError, match="Application version must match"):
            self._check(backup_version)


class TestHostileBackupContent:
    def test_sqlite_side_files_are_not_accepted_in_an_archive(self, tmp_path: Path):
        for suffix in ("-wal", "-shm", "-journal"):
            archive = _archive(
                tmp_path / f"a{suffix}.tar.bz2", DB_BYTES, extra=((f"data/sqlite/justup.db{suffix}", b"x"),)
            )
            with pytest.raises(BackupError, match="side files"):
                backup_mod.inspect_backup_archive(archive)

    def test_triggers_and_views_in_the_application_database_are_rejected(self, env, tmp_path: Path):
        trigger = _app_db_with("CREATE TRIGGER evil AFTER INSERT ON settings BEGIN DELETE FROM users; END")
        _assert_rejected(env, _archive(tmp_path / "t.tar.bz2", trigger), "triggers or views")
        view = _app_db_with("CREATE VIEW sneaky AS SELECT * FROM users")
        _assert_rejected(env, _archive(tmp_path / "v.tar.bz2", view), "triggers or views")

    def test_the_schema_own_triggers_are_accepted_but_not_a_modified_copy_of_them(self, env, tmp_path: Path):
        assert set(sqlite_db.expected_triggers()) == {
            "trg_users_create_recipient",
            "trg_recipients_guard_delete",
            "trg_recipients_user_id_immutable",
        }
        tampered = _app_db_with(
            "DROP TRIGGER trg_users_create_recipient",
            "CREATE TRIGGER trg_users_create_recipient AFTER INSERT ON users BEGIN DELETE FROM settings; END",
        )
        _assert_rejected(env, _archive(tmp_path / "t.tar.bz2", tampered), "triggers or views")

    def test_foreign_key_violations_are_rejected_before_the_swap(self, env, tmp_path: Path):
        dangling = _app_db_with(
            "INSERT INTO alerts(id, target_id, target_name, failed_service, started_at, created_at, updated_at)"
            " VALUES ('x', 999, 't', 'ping', '2026-01-01 00:00:00', '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
        )
        _assert_rejected(env, _archive(tmp_path / "fk.tar.bz2", dangling), "foreign_key_check")

    def test_malformed_foreign_key_definition_is_a_controlled_rejection(self, env, tmp_path: Path):
        malformed = _app_db_with(
            "PRAGMA writable_schema=ON",
            "UPDATE sqlite_schema SET sql=replace(sql, 'REFERENCES groups(id)', 'REFERENCES groups(description)') "
            "WHERE name='targets' AND type='table'",
            "PRAGMA writable_schema=OFF",
        )
        _assert_rejected(env, _archive(tmp_path / "fk-mismatch.tar.bz2", malformed), "table layout differs")

    @pytest.mark.parametrize("when", ["before", "after", "close-error"])
    def test_invalid_connection_state_during_staging_validation_rejects_the_backup(
        self, env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
    ):
        real_validate = settings_api.validate_staged_database
        real_connect = backup_mod.sqlite3.connect

        class ConnectionWithWal(sqlite3.Connection):
            def close(self):
                path = Path(self.execute("PRAGMA database_list").fetchone()[2])
                super().close()
                if when == "close-error":
                    raise sqlite3.OperationalError("injected close failure")
                Path(f"{path}-wal").write_bytes(b"left behind")

        def connect_with_wal(*args, **kwargs):
            return real_connect(*args, **kwargs, factory=ConnectionWithWal)

        def validate_with_wal(extracted):
            if when == "before":
                path = extracted / backup_mod.APP_DB_RELPATH
                Path(f"{path}-wal").write_bytes(b"left behind")
                return real_validate(extracted)
            with monkeypatch.context() as patch:
                patch.setattr(backup_mod.sqlite3, "connect", connect_with_wal)
                return real_validate(extracted)

        monkeypatch.setattr(settings_api, "validate_staged_database", validate_with_wal)
        _assert_rejected(
            env,
            _archive(tmp_path / "a.tar.bz2", DB_BYTES),
            "existing data was not changed",
        )

    def test_unexpected_exception_while_opening_the_staged_database_rejects_the_backup(
        self, env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        real_validate = settings_api.validate_staged_database

        def broken_connect(*_args, **_kwargs):
            raise OSError("disk exploded")

        def validate_with_broken_open(extracted):
            with monkeypatch.context() as patch:
                patch.setattr(backup_mod.sqlite3, "connect", broken_connect)
                return real_validate(extracted)

        monkeypatch.setattr(settings_api, "validate_staged_database", validate_with_broken_open)
        _assert_rejected(env, _archive(tmp_path / "a.tar.bz2", DB_BYTES), "existing data was not changed")


class TestRestoreAfterRestore:
    def test_second_restore_before_the_restart_is_postponed_not_failed(self, env, tmp_path: Path):
        name, payload = _named(_archive(tmp_path / "a.tar.bz2", DB_BYTES))
        assert _post(env, name, payload).status_code == 200  # the instance now waits for its restart
        again = _post(env, name, payload)
        assert again.status_code == 503, again.text
        assert again.headers["retry-after"] == "30"


class TestOtherSchemaVersionBackup:
    """Other schema versions are rejected without importing data or invoking initialization."""

    def test_old_schema_with_side_data_is_rejected_before_swap(self, env, tmp_path: Path):
        marker = env[2] / "tsdb" / "keep.txt"
        marker.parent.mkdir(exist_ok=True)
        marker.write_text("live metrics")
        archive = _archive(
            tmp_path / "v1.tar.bz2",
            _db_bytes(1),
            extra=(("data/tsdb/target-1.db", b"old metrics"),),
        )
        _assert_rejected(env, archive, "schema version 1 must match")
        assert marker.read_text() == "live metrics"
        assert not (marker.parent / "target-1.db").exists()

    def test_next_initialization_after_rejection_keeps_live_data(self, env, tmp_path: Path):
        _assert_rejected(
            env,
            _archive(tmp_path / "v1.tar.bz2", _db_bytes(1)),
            "schema version 1 must match",
        )
        live = env[2] / "sqlite" / "justup.db"
        conn = sqlite_db.connect(live)

        def application_dump():
            # Initialization may refresh SQLite's planner statistics, not application data or schema.
            return [line for line in conn.iterdump() if not line.startswith(("ANALYZE ", 'INSERT INTO "sqlite_stat'))]

        try:
            before = application_dump()
            sqlite_db.init_schema(conn)
            assert sqlite_db.get_schema_version(conn) == sqlite_db.SCHEMA_VERSION
            assert [row[0] for row in conn.execute("SELECT username FROM users")] == ["root"]
            assert conn.execute("SELECT COUNT(*) FROM recipients").fetchone()[0] == 1
            assert application_dump() == before
        finally:
            sqlite_db.close_connection(conn)

    def test_failed_swap_leaves_live_database_untouched(self, env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        live = env[2] / "sqlite" / "justup.db"
        before = live.read_bytes()

        def failing_swap(*_a, **_k):
            raise backup_restore.RestoreFailedError("restore failed", rolled_back=True)

        monkeypatch.setattr(settings_api, "apply_restore", failing_swap)
        archive = _archive(tmp_path / "current.tar.bz2", DB_BYTES)
        name, payload = _named(archive)
        response = _post(env, name, payload)
        assert response.status_code == 500
        assert "rollback successful" in response.json()["detail"]
        assert live.read_bytes() == before
        assert not maintenance.is_active()


_OCT = {"Content-Type": "application/octet-stream"}


class TestRestoreBodyLimit:
    @pytest.fixture(autouse=True)
    def _small_limit(self, monkeypatch):
        from app.middleware import body_limit

        monkeypatch.setattr(body_limit, "MAX_RESTORE_BODY_BYTES", 4096)

    def test_oversized_content_length_rejected_before_auth(self, env):
        client, _, _ = env
        resp = client.post("/settings/restore", content=b"x" * 5000, headers=_OCT)
        assert resp.status_code == 413

    def test_chunked_without_content_length_rejected_early(self, env):
        client, _, _ = env
        boundary = "bnd"

        def body():
            yield f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.tar.bz2"\r\n\r\n'.encode()
            for _ in range(200):
                yield b"x" * 1024

        resp = client.post(
            "/settings/restore", content=body(), headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}
        )
        assert resp.status_code == 413

    def test_below_limit_reaches_the_endpoint(self, env):
        client, _, _ = env
        resp = client.post("/settings/restore", content=b"x" * 1000, headers=_OCT)
        assert resp.status_code != 413

    def test_other_paths_unaffected(self, env):
        client, _, _ = env
        resp = client.post("/csp-report", content=b"x" * 5000)
        assert resp.status_code != 413

    def test_real_multipart_oversized_single_chunk_one_413(self, env):
        client, _, _ = env
        files = {"file": ("a.tar.bz2", b"x" * 9000, "application/octet-stream")}
        resp = client.post("/settings/restore", files=files)
        assert resp.status_code == 413
        assert resp.json() == {"detail": "Request body too large"}

    def test_asgi_abort_sends_exactly_one_413_and_stops_reading(self):
        from app.middleware.body_limit import RestoreBodyLimitMiddleware

        reads = 0

        async def app(_scope, receive, send):
            while True:
                msg = await receive()
                if msg["type"] != "http.request":
                    raise RuntimeError("disconnect")
                if not msg.get("more_body"):
                    break
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        async def run(headers):
            nonlocal reads
            reads = 0
            chunks = [{"type": "http.request", "body": b"x" * 100, "more_body": True} for _ in range(500)]

            async def receive():
                nonlocal reads
                reads += 1
                return chunks.pop(0)

            sent = []

            async def send(m):
                sent.append(m)

            scope = {"type": "http", "method": "POST", "path": "/settings/restore", "headers": headers}
            await RestoreBodyLimitMiddleware(app)(scope, receive, send)
            return sent

        for headers in ([], [(b"content-length", b"50")]):
            sent = asyncio.run(run(headers))
            starts = [m for m in sent if m["type"] == "http.response.start"]
            assert [m["status"] for m in starts] == [413]
            assert reads < 500


def _enable_scheduled(env) -> None:
    client, token, _ = env
    headers = {"Authorization": f"Bearer {token}", "X-CSRF-Token": client.cookies["csrf_token"]}
    response = client.patch("/settings/backup/settings", json={"scheduled_enabled": True}, headers=headers)
    assert response.status_code == 200, response.text


def _dump_failures(db_path: Path) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT * FROM notifications WHERE event_type = 'system.scheduled_backup.failed'")
        return [repr(row) for row in rows]
    finally:
        conn.close()


# A request that stops at the point where plaintext exists, so the parent can SIGKILL the process there.
_BLOCKED_REQUEST = """
import sys, time
from pathlib import Path
from fastapi.testclient import TestClient
from app.api import settings
from app.main import create_app
from app.utils import backup_pipeline

phase, token, payload, password, backup_password = sys.argv[1:]

def block(*_args, **_kwargs):
    print("BLOCKED", flush=True)
    time.sleep(60)
    raise SystemExit(1)

client = TestClient(create_app())
client.get("/ui/login")
headers = {"Authorization": f"Bearer {token}", "X-CSRF-Token": client.cookies["csrf_token"]}
if phase == "backup":
    backup_pipeline.encrypt_archive = block
    client.post("/settings/backup", data={"backup_password": backup_password}, headers=headers)
else:
    settings._quiesced_swap = block
    client.post(
        "/settings/restore",
        data={"password": password, "backup_password": backup_password},
        files={"file": ("a.jupbackup", Path(payload).read_bytes())},
        headers=headers,
    )
"""


class TestScheduledBackup:
    def test_restore_between_snapshot_and_publication_discards_stale_backup(self, env, monkeypatch):
        from app.utils import scheduled_backup

        client, token, data_dir = env
        headers = {"Authorization": f"Bearer {token}", "X-CSRF-Token": client.cookies["csrf_token"]}
        response = client.patch("/settings/backup/settings", json={"scheduled_enabled": True}, headers=headers)
        assert response.status_code == 200

        def finish_after_restore(**kwargs):
            kwargs["destination"].write_bytes(b"old snapshot")
            assert maintenance.begin_maintenance(timeout=1)
            try:
                maintenance.confirm_data_replaced()
            finally:
                maintenance.end_maintenance()

        monkeypatch.setattr(backup_pipeline, "create_backup_file", finish_after_restore)
        result = scheduled_backup.run_scheduled_backup(db_path=data_dir / "sqlite" / "justup.db", data_dir=data_dir)
        assert result == {"skipped": True, "reason": "maintenance"}
        assert list((data_dir / "backup").iterdir()) == []

    def test_seconds_until_next_backup_targets_0300_utc(self):
        from datetime import UTC, datetime

        from app.utils.scheduled_backup import seconds_until_next_backup

        assert seconds_until_next_backup(now=datetime(2026, 6, 1, 2, 0, 0, tzinfo=UTC)) == 3600.0
        assert seconds_until_next_backup(now=datetime(2026, 6, 1, 3, 0, 0, tzinfo=UTC)) == 86400.0
        assert seconds_until_next_backup(now=datetime(2026, 6, 1, 2, 59, 30, tzinfo=UTC), min_gap=60.0) == 86430.0

    def test_scheduled_backup_lifecycle_retention_and_restore(self, env):
        import stat
        import time

        from app.utils.scheduled_backup import (
            BACKUP_MIN_FREE_BYTES,
            cleanup_expired_backups,
            run_scheduled_backup,
        )

        client, token, data_dir = env
        db_path = data_dir / "sqlite" / "justup.db"
        headers = {"Authorization": f"Bearer {token}", "X-CSRF-Token": client.cookies["csrf_token"]}

        # Disabled by default; enabling + running creates a 0600 file in 0700 data/backup/
        status_resp = client.get("/settings/backup/status", headers=headers)
        assert status_resp.status_code == 200, status_resp.text
        assert status_resp.json()["scheduled_enabled"] is False
        assert run_scheduled_backup(db_path=db_path, data_dir=data_dir)["reason"] == "disabled"

        patch = client.patch(
            "/settings/backup/settings",
            json={"scheduled_enabled": True, "scheduled_scope": "settings_metrics_7d", "retention_days": 7},
            headers=headers,
        )
        assert patch.status_code == 200
        assert patch.json()["scheduled_enabled"] is True

        (target_id,) = _targets(env, "sched-target")
        _point(data_dir, target_id, 2.5, days=1)

        res = run_scheduled_backup(db_path=db_path, data_dir=data_dir)
        assert res["ok"] is True
        backup_dir = data_dir / "backup"
        assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700
        backup_file = backup_dir / res["filename"]
        assert stat.S_IMODE(backup_file.stat().st_mode) == 0o600
        listed = client.get("/settings/backup/status", headers=headers).json()
        assert [item["content"] for item in listed["backups"]] == ["settings_metrics_7d"]
        assert listed["last_scheduled_backup_at"] == listed["backups"][0]["created_at"]
        # A manual backup sets its own "last backup" time only.
        assert _backup(env, scope="settings").status_code == 200
        after = client.get("/settings/backup/status", headers=headers).json()
        assert after["last_scheduled_backup_at"] == listed["last_scheduled_backup_at"]

        # Retention keeps the newest good backup even when expired, and ignores unrelated files
        foreign = backup_dir / "notes.txt"
        foreign.write_text("keep me", encoding="utf-8")
        old_time = time.time() - (10 * 86400)
        os.utime(backup_file, (old_time, old_time))
        assert cleanup_expired_backups(backup_dir, 1) == 0
        assert backup_file.exists()
        assert foreign.exists()

        # A second backup allows the expired older one to be pruned
        res2 = run_scheduled_backup(db_path=db_path, data_dir=data_dir)
        assert res2["ok"] is True
        assert res2["deleted_old_backups"] == 1
        assert not backup_file.exists()
        assert (backup_dir / res2["filename"]).exists()
        assert foreign.exists()

        # Path traversal and non-matching filenames are rejected
        for bad in ("..%2Fjustup.db", "notes.txt"):
            assert client.delete(f"/settings/backup/scheduled/{bad}", headers=headers).status_code in (400, 404)
            assert client.post(
                f"/settings/backup/scheduled/{bad}/restore",
                data={"password": PASSWORD},
                headers=headers,
            ).status_code in (400, 404)

        # Restore from the scheduled list using admin password only; data/backup/ survives restore
        _live(env, ("DELETE FROM targets WHERE id = ?", (target_id,)))
        restore_resp = client.post(
            f"/settings/backup/scheduled/{res2['filename']}/restore",
            data={"password": PASSWORD},
            headers=headers,
        )
        assert restore_resp.status_code == 200, restore_resp.text
        _restart(env)
        assert (backup_dir / res2["filename"]).exists()
        assert [row[0] for row in _dump(db_path)["targets"]] == [target_id]

        # Delete from the scheduled list
        del_resp = client.delete(f"/settings/backup/scheduled/{res2['filename']}", headers=headers)
        assert del_resp.status_code == 200
        assert not (backup_dir / res2["filename"]).exists()
        assert BACKUP_MIN_FREE_BYTES > 0

    def test_scheduled_backup_disk_full_notifies_once_without_flooding(self, env, monkeypatch):
        from collections import namedtuple

        from app.utils import scheduled_backup

        client, token, data_dir = env
        db_path = data_dir / "sqlite" / "justup.db"
        headers = {"Authorization": f"Bearer {token}", "X-CSRF-Token": client.cookies["csrf_token"]}
        patch = client.patch("/settings/backup/settings", json={"scheduled_enabled": True}, headers=headers)
        assert patch.status_code == 200, patch.text

        Usage = namedtuple("Usage", ["total", "used", "free"])
        monkeypatch.setattr(scheduled_backup.shutil, "disk_usage", lambda _p: Usage(1000, 999, 1024))

        for _ in range(3):
            out = scheduled_backup.run_scheduled_backup(db_path=db_path, data_dir=data_dir)
            assert out["ok"] is False

        conn = sqlite_db.connect(db_path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM notifications WHERE event_type = 'system.scheduled_backup.failed'"
            ).fetchone()[0]
            assert count == 1
        finally:
            sqlite_db.close_connection(conn)

    @pytest.mark.parametrize(
        "error",
        [sqlite3.OperationalError("secret-row-value"), KeyError("secret-row-value"), RuntimeError("secret-row-value")],
    )
    def test_every_failed_run_notifies_admins_without_the_error_text(self, env, monkeypatch, error):
        from app.utils import scheduled_backup

        data_dir = env[2]
        db_path = data_dir / "sqlite" / "justup.db"
        _enable_scheduled(env)
        monkeypatch.setattr(backup_pipeline, "create_backup_file", mock.Mock(side_effect=error))

        for _ in range(2):
            with pytest.raises(type(error)):
                scheduled_backup.run_scheduled_backup(db_path=db_path, data_dir=data_dir)

        (row,) = _dump_failures(db_path)
        assert type(error).__name__ in row
        assert "secret-row-value" not in row

    def test_leftovers_of_a_killed_backup_are_removed_and_nothing_else(self, env, tmp_path):
        from app.utils import scheduled_backup

        data_dir = env[2]
        backup_dir = scheduled_backup.backup_dir_for(data_dir)
        name = "justup_backup_20260101_000000_deadbeef_settings.jupbackup"
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")

        def leave_behind():
            work = backup_dir / ".backup-work-a1b2c_d3"
            work.mkdir()
            (work / "justup.db").write_text("plaintext")
            (backup_dir / f".{name}.tmp").write_text("partial")
            (backup_dir / ".password-encryption-a1b2c_d3").write_text("partial")

        foreign = [backup_dir / name, backup_dir / ".other.tmp", backup_dir / ".backup-work-notes"]
        for path in foreign:
            path.write_text("keep")
        link = backup_dir / ".backup-work-zzzzzzzz"
        link.symlink_to(outside, target_is_directory=True)
        expected = sorted(path.name for path in [*foreign, link])

        leave_behind()
        scheduled_backup.remove_backup_leftovers(data_dir)
        assert sorted(path.name for path in backup_dir.iterdir()) == expected
        leave_behind()  # a scheduled run cleans up too, even while the schedule is off
        scheduled_backup.run_scheduled_backup(db_path=data_dir / "sqlite" / "justup.db", data_dir=data_dir)
        assert sorted(path.name for path in backup_dir.iterdir()) == expected
        assert (outside / "keep").exists()

    def test_free_space_requirement_grows_with_the_included_files(self, env, monkeypatch):
        from collections import namedtuple

        from app.utils import scheduled_backup

        data_dir = env[2]
        db_path = data_dir / "sqlite" / "justup.db"
        _enable_scheduled(env)
        monkeypatch.setattr(scheduled_backup, "BACKUP_MIN_FREE_BYTES", 1)
        required = scheduled_backup.required_free_bytes(db_path, data_dir, include_metrics=False)
        assert required >= 3 * db_path.stat().st_size

        Usage = namedtuple("Usage", ["total", "used", "free"])
        monkeypatch.setattr(scheduled_backup.shutil, "disk_usage", lambda _p: Usage(0, 0, db_path.stat().st_size))
        out = scheduled_backup.run_scheduled_backup(db_path=db_path, data_dir=data_dir)
        assert out["ok"] is False
        assert "disk space" in out["error"]

    def test_stored_backup_deleted_during_use_is_reported_not_crashed(self, env, monkeypatch):
        from app.utils import scheduled_backup

        client, token, data_dir = env
        headers = {"Authorization": f"Bearer {token}", "X-CSRF-Token": client.cookies["csrf_token"]}
        _enable_scheduled(env)
        out = scheduled_backup.run_scheduled_backup(db_path=data_dir / "sqlite" / "justup.db", data_dir=data_dir)
        path = data_dir / "backup" / out["filename"]
        decrypt = settings_api.decrypt_archive

        def delete_then_decrypt(source, destination, password):
            path.unlink()
            decrypt(source, destination, password)

        monkeypatch.setattr(settings_api, "decrypt_archive", delete_then_decrypt)
        response = client.post(
            f"/settings/backup/scheduled/{path.name}/restore", data={"password": PASSWORD}, headers=headers
        )
        assert response.status_code == 404, response.text

        # Listed, then gone before its details are read
        ghost = path.with_name("justup_backup_20260101_000000_deadbeef_settings.jupbackup")
        iterdir = Path.iterdir
        monkeypatch.setattr(
            Path, "iterdir", lambda self: iter([*iterdir(self), ghost]) if self == path.parent else iterdir(self)
        )
        status = client.get("/settings/backup/status", headers=headers)
        assert status.status_code == 200, status.text
        assert status.json()["backups"] == []

    @pytest.mark.parametrize("phase", ["backup", "restore"])
    def test_a_killed_process_leaves_no_plaintext_after_the_next_start(self, env, tmp_path, phase):
        from app.main import create_app

        _client, token, data_dir = env
        _targets(env, "kept")
        payload = tmp_path / "upload.jupbackup"
        payload.write_bytes(_backup(env, scope="settings").content)
        system_temp = tmp_path / "system-temp"
        system_temp.mkdir()
        live = data_dir / "sqlite" / "justup.db"
        before = {table: _dump(live)[table] for table in ("users", "targets", "settings")}

        def plaintext() -> list[Path]:
            found = []
            for root in (data_dir, system_temp):
                for path in root.rglob("*"):
                    if path.is_file() and path.relative_to(root).parts[0] not in ("sqlite", "tsdb", "crypto"):
                        with path.open("rb") as handle:
                            head = handle.read(16)
                        if head == b"SQLite format 3\0" or head.startswith(b"BZh"):
                            found.append(path)
            return found

        child = subprocess.Popen(
            [sys.executable, "-c", _BLOCKED_REQUEST, phase, token, str(payload), PASSWORD, BACKUP_PASSWORD],
            cwd=Path(__file__).resolve().parents[1],
            env=os.environ | {"TMPDIR": str(system_temp), "SECRET_KEY": os.environ["SECRET_KEY"]},
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert any(line == "BLOCKED\n" for line in child.stdout), "the request never reached the block"
            assert plaintext()  # the state the next start has to remove
        finally:
            _REAL_KILL(child.pid, signal.SIGKILL)
            child.wait(10)
            child.stdout.close()

        with TestClient(create_app()):
            pass
        assert plaintext() == []
        after = _dump(live)
        assert {table: after[table] for table in ("users", "targets")} == {t: before[t] for t in ("users", "targets")}
        assert set(before["settings"]) <= set(after["settings"])  # the start only adds defaults

    def test_too_little_free_space_refuses_manual_backup_and_restore(self, env, monkeypatch):
        from app.utils import scheduled_backup

        data_dir = env[2]
        payload = _backup(env, scope="settings").content
        monkeypatch.setattr(scheduled_backup, "BACKUP_MIN_FREE_BYTES", 1 << 62)
        for response in (_backup(env), _post(env, "a.jupbackup", payload)):
            assert response.status_code == 507, response.text
            assert "disk space" in response.json()["detail"]
        assert list((data_dir / ".work").iterdir()) == []

    def test_download_work_directory_goes_when_the_client_disconnects(self, env):
        from app.utils import scheduled_backup

        data_dir = env[2]
        work = scheduled_backup.open_work_dir(data_dir, "backup")
        response = settings_api.WorkDirResponse(iter([b"x"]), work=work)

        async def gone(_message) -> None:
            raise OSError("client disconnected")

        async def receive() -> dict:
            return {"type": "http.disconnect"}

        with pytest.raises(ClientDisconnect):
            asyncio.run(response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, gone))
        assert not Path(work.name).exists()

    def test_scheduled_backup_skips_when_lock_held(self, env):
        from app.utils.scheduled_backup import release_backup_lock, run_scheduled_backup, try_acquire_backup_lock

        _client, _csrf, data_dir = env
        db_path = data_dir / "sqlite" / "justup.db"
        assert try_acquire_backup_lock()
        try:
            assert run_scheduled_backup(db_path=db_path, data_dir=data_dir) == {"skipped": True, "reason": "busy"}
        finally:
            release_backup_lock()

    def test_scheduled_backup_endpoints_require_admin(self, env):
        client, _admin_token, data_dir = env
        conn = sqlite_db.connect(data_dir / "sqlite" / "justup.db")
        try:
            uid = sqlite_db.create_user(conn, username="viewer", password_hash=hash_password(PASSWORD), is_admin=False)
            token, expires, max_expires = new_token()
            sqlite_db.issue_token(
                conn, user_id=uid, token_hash=hash_token(token), expires_at=expires, max_expires_at=max_expires
            )
        finally:
            sqlite_db.close_connection(conn)
        headers = {"Authorization": f"Bearer {token}", "X-CSRF-Token": client.cookies["csrf_token"]}
        assert client.get("/settings/backup/status", headers=headers).status_code == 403
        assert (
            client.patch("/settings/backup/settings", json={"scheduled_enabled": True}, headers=headers).status_code
            == 403
        )
        assert (
            client.delete(
                "/settings/backup/scheduled/justup_backup_20260101_000000_deadbeef_settings.jupbackup",
                headers=headers,
            ).status_code
            == 403
        )
