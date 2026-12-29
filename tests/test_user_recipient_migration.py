#!/usr/bin/env python3
#
# tests/test_user_recipient_migration.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Greenfield schema admission, recipient integrity, and concurrent startup."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import sqlite as sqlite_db
from app.models.users import hash_password
from app.utils import bootstrap, crypto
from tests import _support
from tests._legacy_db import build_v1_database, seed_v1_data


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "sqlite" / "justup.db"


def _init(path: Path) -> None:
    conn = sqlite_db.connect(path)
    try:
        sqlite_db.init_schema(conn)
    finally:
        sqlite_db.close_connection(conn)


def _files(directory: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}


@pytest.mark.parametrize("stamp", [1, 10])
@pytest.mark.parametrize("variant", ["intact", "drift", "duplicates", "blank", "scratch"])
def test_old_schema_is_rejected_without_changing_any_contents(path: Path, stamp: int, variant: str):
    build_v1_database(path, stamp=stamp)
    seed_v1_data(path)
    with closing(sqlite3.connect(path)) as raw:
        if variant == "drift":
            raw.execute("ALTER TABLE recipients ADD COLUMN junk TEXT")
        elif variant == "duplicates":
            raw.execute("DROP INDEX idx_recipients_phone")
            raw.execute("CREATE INDEX idx_recipients_phone ON recipients(phone)")
            raw.execute(
                "INSERT INTO recipients(name, phone, created_at, updated_at) "
                "VALUES ('duplicate', '+4915112345678', 't', 't')"
            )
        elif variant == "blank":
            raw.execute(
                "INSERT INTO recipients(name, phone, email, created_at, updated_at) VALUES ('blank', '', ' ', 't', 't')"
            )
        elif variant == "scratch":
            raw.execute("CREATE TABLE recipients_new(note TEXT)")
            raw.execute("INSERT INTO recipients_new VALUES ('keep me')")
        raw.commit()
    before = _files(path.parent)
    with closing(sqlite3.connect(path)) as conn:
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        for operation in (sqlite_db.check_schema_compatibility, sqlite_db.init_schema):
            with pytest.raises(sqlite_db.IncompatibleSchemaError) as exc:
                operation(conn)
            expected = (
                sqlite_db.SCHEMA_FUTURE if stamp > sqlite_db.SCHEMA_VERSION else sqlite_db.SCHEMA_NO_MIGRATION_PATH
            )
            assert exc.value.kind == expected
            assert exc.value.version == stamp
            assert not conn.in_transaction
        assert not any(statement.startswith("PRAGMA") and "=" in statement for statement in statements)
    assert _files(path.parent) == before


@pytest.mark.parametrize("stamp", [0, 1, 10, sqlite_db.SCHEMA_VERSION + 1])
def test_current_layout_does_not_override_an_unsupported_stamp(path: Path, stamp: int):
    _init(path)
    with closing(sqlite3.connect(path)) as raw:
        raw.execute(f"PRAGMA user_version = {stamp}")
    before = _files(path.parent)
    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(sqlite_db.IncompatibleSchemaError) as exc:
            sqlite_db.init_schema(conn)
        expected = sqlite_db.SCHEMA_UNVERSIONED if stamp == 0 else sqlite_db.SCHEMA_NO_MIGRATION_PATH
        if stamp > sqlite_db.SCHEMA_VERSION:
            expected = sqlite_db.SCHEMA_FUTURE
        assert exc.value.kind == expected
    assert _files(path.parent) == before


@pytest.mark.parametrize("statement", ["CREATE TABLE foreign_data(x)", "CREATE VIEW foreign_view AS SELECT 1"])
def test_unversioned_schema_objects_are_not_a_fresh_database(path: Path, statement: str):
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as raw:
        raw.execute(statement)
    before = _files(path.parent)
    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(sqlite_db.IncompatibleSchemaError) as exc:
            sqlite_db.init_schema(conn)
        assert exc.value.kind == sqlite_db.SCHEMA_UNVERSIONED
    assert _files(path.parent) == before


def test_current_database_retains_recipients_links_and_deleted_id_sequence(path: Path):
    _init(path)
    conn = sqlite_db.connect(path)
    try:
        uid = sqlite_db.create_user(
            conn, username="alice", password_hash=hash_password("Alice-secret!"), is_admin=False
        )
        rid = sqlite_db.create_recipient(conn, name="ops", email="ops@example.org")
        deleted = sqlite_db.create_recipient(conn, name="unused", email="unused@example.org")
        sqlite_db.delete_recipient(conn, deleted)
        tid = sqlite_db.create_target(
            conn, {"name": "t", "host": "example.org", "interval_seconds": 60, "retention_days": 30}
        )
        sqlite_db.set_target_recipients(conn, tid, [rid])
        schema_sql = "SELECT type, name, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        before_schema = conn.execute(schema_sql).fetchall()
        queries = (
            "SELECT * FROM users ORDER BY id",
            "SELECT * FROM recipients ORDER BY id",
            "SELECT * FROM targets ORDER BY id",
            "SELECT * FROM target_recipients ORDER BY target_id, recipient_id",
            "SELECT * FROM sqlite_sequence ORDER BY name",
        )
        before_data = [conn.execute(query).fetchall() for query in queries]
        for _ in range(2):
            sqlite_db.init_schema(conn)
        assert conn.execute(schema_sql).fetchall() == before_schema
        assert [conn.execute(query).fetchall() for query in queries] == before_data
        assert sqlite_db.get_target_recipient_ids(conn, tid) == [rid]
        assert sqlite_db.get_user_recipient(conn, uid)["is_enabled"] == 0
        assert sqlite_db.create_recipient(conn, name="next", email="next@example.org") > deleted
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        sqlite_db.close_connection(conn)


@pytest.mark.parametrize("damage", ["column", "index", "trigger", "foreign_key"])
def test_invalid_current_schema_or_data_is_rejected_before_writes(path: Path, damage: str):
    _init(path)
    with closing(sqlite3.connect(path)) as raw:
        if damage == "column":
            raw.execute("ALTER TABLE recipients ADD COLUMN junk TEXT")
        elif damage == "index":
            raw.execute("DROP INDEX idx_report_jobs_target")
        elif damage == "trigger":
            raw.execute("DROP TRIGGER trg_users_create_recipient")
            raw.execute("CREATE TRIGGER trg_users_create_recipient AFTER INSERT ON users BEGIN SELECT 1; END")
        else:
            raw.execute("INSERT INTO target_recipients VALUES (999, 999)")
        raw.commit()
    before = _files(path.parent)
    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(sqlite_db.IncompatibleSchemaError) as exc:
            sqlite_db.init_schema(conn)
        assert exc.value.kind == sqlite_db.SCHEMA_DRIFT
    assert _files(path.parent) == before


def test_failed_current_recipient_repair_rolls_back_and_can_restart(path: Path, monkeypatch: pytest.MonkeyPatch):
    _init(path)
    conn = sqlite_db.connect(path)
    try:
        conn.execute("DROP TRIGGER trg_users_create_recipient")
        conn.execute("INSERT INTO users(username, password_hash, created_at) VALUES ('orphan', 'x', 't')")
        conn.commit()
        before = list(conn.iterdump())
        repair = sqlite_db.migrations.ensure_user_recipients

        def failing_repair(connection):
            repair(connection)
            raise RuntimeError("repair failed")

        with monkeypatch.context() as patch:
            patch.setattr(sqlite_db.migrations, "ensure_user_recipients", failing_repair)
            with pytest.raises(RuntimeError, match="repair failed"):
                sqlite_db.init_schema(conn)
        assert list(conn.iterdump()) == before
        assert not conn.in_transaction
        sqlite_db.init_schema(conn)
        assert conn.execute("SELECT COUNT(*) FROM recipients").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        sqlite_db.close_connection(conn)


def test_parallel_fresh_starts_create_one_current_baseline(path: Path):
    barrier = threading.Barrier(2, timeout=10)
    errors: list[Exception] = []

    def start() -> None:
        conn = sqlite_db.connect(path)
        try:
            barrier.wait()
            sqlite_db.init_schema(conn)
        except (sqlite3.Error, RuntimeError) as exc:
            errors.append(exc)
        finally:
            sqlite_db.close_connection(conn)

    threads = [threading.Thread(target=start) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    with closing(sqlite3.connect(path)) as conn:
        assert sqlite_db.get_schema_version(conn) == sqlite_db.SCHEMA_VERSION
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_start_that_lost_the_race_rechecks_under_the_write_lock(path: Path, monkeypatch: pytest.MonkeyPatch):
    first, second = sqlite_db.connect(path), sqlite_db.connect(path)
    real_wal = sqlite_db.migrations.ensure_wal_mode

    def interleaved(conn):
        if conn is second:
            sqlite_db.init_schema(first)
        real_wal(conn)

    monkeypatch.setattr(sqlite_db.migrations, "ensure_wal_mode", interleaved)
    try:
        sqlite_db.init_schema(second)
        assert sqlite_db.get_schema_version(second) == sqlite_db.SCHEMA_VERSION
        assert second.execute("SELECT COUNT(*) FROM recipients").fetchone()[0] == 0
    finally:
        sqlite_db.close_connection(first)
        sqlite_db.close_connection(second)


@pytest.mark.parametrize("budget", [0, sqlite_db.BUSY_TIMEOUT_MS])
def test_wal_contention_retries_within_the_existing_budget(path: Path, monkeypatch: pytest.MonkeyPatch, budget: int):
    first, second = sqlite_db.connect(path), sqlite_db.connect(path)
    real_wal = sqlite_db.migrations.ensure_wal_mode
    attempts: list[int] = []

    def contend(conn):
        attempts.append(1)
        if len(attempts) == 1:
            first.execute("BEGIN IMMEDIATE")
            try:
                real_wal(conn)
            finally:
                first.rollback()
        else:
            real_wal(conn)

    monkeypatch.setattr(sqlite_db.migrations, "ensure_wal_mode", contend)
    monkeypatch.setattr(sqlite_db.migrations, "BUSY_TIMEOUT_MS", budget)
    try:
        if budget == 0:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                sqlite_db.init_schema(second)
            assert len(attempts) == 1
            assert sqlite_db.get_schema_version(second) == 0
            assert not second.in_transaction
        else:
            sqlite_db.init_schema(second)
            assert len(attempts) == 2
            assert sqlite_db.get_schema_version(second) == sqlite_db.SCHEMA_VERSION
    finally:
        sqlite_db.close_connection(first)
        sqlite_db.close_connection(second)


def test_validation_uses_the_callers_snapshot_and_preserves_its_transaction(path: Path):
    _init(path)
    first, second = sqlite_db.connect(path), sqlite_db.connect(path)
    try:
        first.execute("BEGIN")
        assert sqlite_db.check_schema_compatibility(first) == sqlite_db.SCHEMA_VERSION
        second.execute("ALTER TABLE recipients ADD COLUMN junk TEXT")
        assert sqlite_db.check_schema_compatibility(first) == sqlite_db.SCHEMA_VERSION
        assert first.in_transaction
        first.rollback()
        with pytest.raises(sqlite_db.IncompatibleSchemaError):
            sqlite_db.check_schema_compatibility(first)
        assert not first.in_transaction
    finally:
        sqlite_db.close_connection(first)
        sqlite_db.close_connection(second)


@pytest.fixture
def app_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("JUSTUP_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(bootstrap, "refresh_geoip", lambda *_a, **_k: None)
    crypto.validate_encryption_key()
    return tmp_path


@pytest.mark.parametrize("existing", [False, True])
def test_startup_serves_current_users_and_their_recipients(app_env: Path, existing: bool):
    from app.main import create_app

    db_file = app_env / "sqlite" / "justup.db"
    if existing:
        _init(db_file)
        conn = sqlite_db.connect(db_file)
        try:
            sqlite_db.create_user(conn, username="alice", password_hash=hash_password("Alice-secret!"), is_admin=False)
            sqlite_db.create_user(conn, username="admin", password_hash=hash_password("Admin-secret!"), is_admin=True)
        finally:
            sqlite_db.close_connection(conn)
    app = create_app()
    with TestClient(app) as client:
        app.state.bootstrap_gate_active = False
        conn = sqlite_db.connect(db_file)
        try:
            admin = sqlite_db.get_user_by_username(conn, "admin")
            sqlite_db.update_user_password(
                conn, admin["id"], hash_password("Sup3r-secret!"), must_change_password=False
            )
        finally:
            sqlite_db.close_connection(conn)
        client.get("/ui/login")
        response = client.post(
            "/login",
            json=_support.login_payload("admin", "Sup3r-secret!"),
            headers={"Origin": "http://testserver", "X-CSRF-Token": client.cookies.get("csrf_token")},
        )
        assert response.status_code == 200, response.text
        headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
        users_response = client.get("/users", headers=headers)
        recipients_response = client.get("/recipients", headers=headers)
        assert users_response.status_code == recipients_response.status_code == 200
        users, recipients = users_response.json(), recipients_response.json()
    assert {u["username"] for u in users} == ({"admin", "alice"} if existing else {"admin"})
    assert all(u["recipient"] is not None and not u["recipient"]["is_enabled"] for u in users)
    assert len(recipients) == len(users)
    assert all(r["is_user_linked"] and not r["is_enabled"] for r in recipients)


@pytest.mark.parametrize("stamp", [1, 10])
def test_startup_rejects_an_old_database_and_leaves_it_untouched(app_env: Path, stamp: int):
    from app.main import create_app

    db_file = app_env / "sqlite" / "justup.db"
    build_v1_database(db_file, stamp=stamp)
    seed_v1_data(db_file)
    before = _files(db_file.parent)
    app = create_app()
    with pytest.raises(sqlite_db.IncompatibleSchemaError), TestClient(app):
        pytest.fail("startup must reject the old schema")
    assert _files(db_file.parent) == before
