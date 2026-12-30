#!/usr/bin/env python3
#
# tests/test_db_contracts.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

# ruff: noqa: S106

"""SQLite DAL contracts: scheduler bookkeeping durability and token lookup write behaviour."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from app.db import sqlite as sqlite_db
from app.utils.time import utcnow
from tests import _support  # noqa: F401 - imported for its sys.path side effect


def _fresh(path: Path) -> sqlite3.Connection:
    conn = sqlite_db.connect(path)
    conn.execute("PRAGMA foreign_keys=OFF")  # lock rows are exercised without target fixtures
    return conn


def test_heartbeat_is_durable_after_connection_close(db_path: Path, monkeypatch: pytest.MonkeyPatch):
    c = _fresh(db_path)
    sqlite_db.register_scheduler_run(c, "run-a")
    before = c.execute("SELECT heartbeat_at FROM scheduler_runs WHERE run_id='run-a'").fetchone()[0]
    later = utcnow() + timedelta(minutes=5)
    monkeypatch.setattr("app.db.sqlite.scheduler_runs.utcnow", lambda: later)
    sqlite_db.update_scheduler_heartbeat(c, "run-a")
    sqlite_db.close_connection(c)
    c2 = _fresh(db_path)
    after = c2.execute("SELECT heartbeat_at FROM scheduler_runs WHERE run_id='run-a'").fetchone()[0]
    assert after > before  # the update was committed, not merely re-read
    sqlite_db.close_connection(c2)


def test_released_lock_is_immediately_available_to_other_run(db_path: Path):
    c = _fresh(db_path)
    assert sqlite_db.try_lock_target(c, 1, "run-a", 300)
    sqlite_db.release_target_lock(c, 1, "run-a")
    sqlite_db.close_connection(c)
    c2 = _fresh(db_path)
    assert sqlite_db.try_lock_target(c2, 1, "run-b", 300)
    sqlite_db.close_connection(c2)


def test_lock_held_by_other_run_blocks_and_foreign_release_is_noop(db_path: Path):
    c = _fresh(db_path)
    assert sqlite_db.try_lock_target(c, 1, "run-a", 300)
    sqlite_db.release_target_lock(c, 1, "run-b")
    assert not sqlite_db.try_lock_target(c, 1, "run-b", 300)
    sqlite_db.close_connection(c)


def _user_with_token(c: sqlite3.Connection, *, expires_in: timedelta, max_in: timedelta) -> str:
    uid = sqlite_db.create_user(c, username="alice", password_hash="x", is_admin=False)
    now = utcnow()
    sqlite_db.issue_token(c, user_id=uid, token_hash="h1", expires_at=now + expires_in, max_expires_at=now + max_in)
    return "h1"


def test_token_lookup_skips_write_when_renewal_is_negligible(db_path: Path):
    c = _fresh(db_path)
    h = _user_with_token(c, expires_in=timedelta(hours=6), max_in=timedelta(hours=24))
    before = c.execute("SELECT expires_at FROM auth_tokens").fetchone()[0]
    before_changes = c.total_changes
    assert sqlite_db.get_user_for_token(c, token_hash=h) is not None
    assert c.total_changes == before_changes
    assert c.execute("SELECT expires_at FROM auth_tokens").fetchone()[0] == before
    sqlite_db.close_connection(c)


def test_token_lookup_extends_but_never_beyond_max_expiry(db_path: Path):
    c = _fresh(db_path)
    h = _user_with_token(c, expires_in=timedelta(minutes=30), max_in=timedelta(hours=2))
    row = sqlite_db.get_user_for_token(c, token_hash=h)
    assert row is not None
    new_exp = c.execute("SELECT expires_at FROM auth_tokens").fetchone()[0]
    assert new_exp > utcnow() + timedelta(minutes=90)
    assert new_exp <= row["max_expires_at"]
    sqlite_db.close_connection(c)


def test_expired_revoked_or_inactive_tokens_are_rejected_and_cleanup_removes_expired(db_path: Path):
    c = _fresh(db_path)
    h = _user_with_token(c, expires_in=timedelta(seconds=-5), max_in=timedelta(hours=1))
    assert sqlite_db.get_user_for_token(c, token_hash=h) is None
    assert c.execute("SELECT COUNT(*) FROM auth_tokens").fetchone()[0] == 1  # lookup no longer deletes
    sqlite_db.cleanup_expired_tokens(c)
    assert c.execute("SELECT COUNT(*) FROM auth_tokens").fetchone()[0] == 0

    uid = sqlite_db.create_user(c, username="bob", password_hash="x", is_admin=False)
    now = utcnow()
    sqlite_db.issue_token(
        c, user_id=uid, token_hash="h2", expires_at=now + timedelta(hours=1), max_expires_at=now + timedelta(hours=2)
    )
    assert sqlite_db.get_user_for_token(c, token_hash="h2") is not None
    assert sqlite_db.revoke_token(c, token_hash="h2")
    assert sqlite_db.get_user_for_token(c, token_hash="h2") is None
    sqlite_db.close_connection(c)


# ─── Transactions: nesting, savepoints, post-commit cache invalidation ───────


def _target_values(name: str = "t") -> dict:
    return {"name": name, "host": "example.org", "interval_seconds": 60, "retention_days": 30}


def _count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608 - test-controlled name


def test_inner_helpers_do_not_commit_the_outer_transaction(db_path: Path):
    conn = sqlite_db.connect(db_path)
    other = sqlite_db.connect(db_path)
    with pytest.raises(RuntimeError, match="boom"), sqlite_db.transaction(conn):
        tid = sqlite_db.create_target(conn, _target_values())  # manage_transaction=True: nested
        sqlite_db.set_target_recipients(conn, tid, [])
        assert _count(other, "targets") == 0  # nothing visible before the OUTER commit
        raise RuntimeError("boom")
    assert _count(conn, "targets") == 0  # the outer rollback undid the inner "commit"
    with sqlite_db.transaction(conn):
        sqlite_db.create_target(conn, _target_values("kept"))
    assert _count(other, "targets") == 1
    sqlite_db.close_connection(conn)
    sqlite_db.close_connection(other)


def test_inner_failure_rolls_back_only_the_savepoint(db_path: Path):
    conn = sqlite_db.connect(db_path)
    with sqlite_db.transaction(conn):
        sqlite_db.create_target(conn, _target_values("outer"))
        with pytest.raises(sqlite3.IntegrityError), sqlite_db.transaction(conn):
            sqlite_db.create_target(conn, _target_values("inner"))
            conn.execute("INSERT INTO target_recipients(target_id, recipient_id) VALUES (9999, 9999)")
        assert [r["name"] for r in conn.execute("SELECT name FROM targets")] == ["outer"]
    assert [r["name"] for r in conn.execute("SELECT name FROM targets")] == ["outer"]
    assert not conn.in_transaction
    sqlite_db.close_connection(conn)


def test_immediate_transaction_takes_the_write_lock_up_front(db_path: Path):
    first = sqlite_db.connect(db_path)
    second = sqlite_db.connect(db_path)
    second.execute("PRAGMA busy_timeout=50")
    with sqlite_db.immediate_transaction(first), pytest.raises(sqlite3.OperationalError, match="locked"):
        second.execute("BEGIN IMMEDIATE")
    second.execute("BEGIN IMMEDIATE")  # free again after the commit
    second.rollback()
    sqlite_db.close_connection(first)
    sqlite_db.close_connection(second)


def test_settings_cache_is_invalidated_only_after_commit(db_path: Path):
    from app.utils import settings_cache

    conn = sqlite_db.connect(db_path)
    sqlite_db.set_setting(conn, "demo_key", "v1")
    assert settings_cache.get_setting_cached(conn, "demo_key", None) == "v1"
    with pytest.raises(RuntimeError), sqlite_db.transaction(conn):
        sqlite_db.set_setting(conn, "demo_key", "v2")
        sqlite_db.delete_setting(conn, "demo_key")
        raise RuntimeError("rollback")
    assert settings_cache.get_setting_cached(conn, "demo_key", None) == "v1"  # cache untouched, DB unchanged
    assert sqlite_db.get_setting(conn, "demo_key") == "v1"
    with sqlite_db.transaction(conn):
        sqlite_db.set_setting(conn, "demo_key", "v3")
    assert settings_cache.get_setting_cached(conn, "demo_key", None) == "v3"
    sqlite_db.close_connection(conn)


def test_delete_setting_invalidates_the_cache(db_path: Path):
    from app.utils import settings_cache

    conn = sqlite_db.connect(db_path)
    sqlite_db.set_setting(conn, "demo_key", "v1")
    assert settings_cache.get_setting_cached(conn, "demo_key", "default") == "v1"
    sqlite_db.delete_setting(conn, "demo_key")
    assert settings_cache.get_setting_cached(conn, "demo_key", "default") == "default"
    sqlite_db.close_connection(conn)


# ─── PRAGMAs / WAL ────────────────────────────────────────────────────────────


def test_file_backed_memory_journal_is_replaced_by_wal(tmp_path: Path):
    conn = sqlite3.connect(tmp_path / "memory-journal.db")
    try:
        assert conn.execute("PRAGMA journal_mode=MEMORY").fetchone()[0] == "memory"
        sqlite_db.ensure_wal_mode(conn)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()


def test_in_memory_database_keeps_its_memory_journal():
    conn = sqlite3.connect(":memory:")
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "memory"
        sqlite_db.ensure_wal_mode(conn)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "memory"
    finally:
        conn.close()


@pytest.mark.parametrize("operation", ["alert", "report"])
def test_read_then_write_operations_claim_wal_writer_before_read(db_path: Path, operation: str):
    owner = sqlite_db.connect(db_path)
    contender = sqlite_db.connect(db_path)
    try:
        target_id = sqlite_db.create_target(owner, _target_values())
        now = utcnow()
        if operation == "alert":
            owner.execute(
                "INSERT INTO alerts(id, target_id, target_name, failed_service, started_at, created_at, updated_at) "
                "VALUES ('race', ?, 'target', 'PING', ?, ?, ?)",
                (target_id, now, now, now),
            )
            read_sql = "SELECT started_at, target_id, target_name, failed_service FROM alerts"
            contender_sql = "UPDATE alerts SET target_name = 'contender' WHERE id = 'race'"
        else:
            sqlite_db.create_report_job(owner, "race", target_id)
            read_sql = "SELECT job_id FROM report_jobs"
            contender_sql = "UPDATE report_jobs SET progress = 1 WHERE job_id = 'race'"
        owner.commit()
        contender.execute("PRAGMA busy_timeout = 0")
        errors: list[int] = []

        def try_competing_write(statement: str) -> None:
            if read_sql not in statement or errors:
                return
            try:
                contender.execute(contender_sql)
                contender.commit()
                errors.append(0)
            except sqlite3.OperationalError as exc:
                errors.append(exc.sqlite_errorcode)
                contender.rollback()

        owner.set_trace_callback(try_competing_write)
        if operation == "alert":
            sqlite_db.resolve_alert(owner, "race", now + timedelta(seconds=2))
        else:
            assert sqlite_db.mark_stale_report_jobs_failed(owner) == 1
        owner.set_trace_callback(None)
        assert errors == [sqlite3.SQLITE_BUSY]
    finally:
        owner.set_trace_callback(None)
        sqlite_db.close_connection(contender)
        sqlite_db.close_connection(owner)


def test_pragmas_on_fresh_database(db_path: Path):
    conn = sqlite_db.connect(db_path)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"  # persisted by init_schema
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == sqlite_db.BUSY_TIMEOUT_MS
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    sqlite_db.close_connection(conn)


def test_connect_does_not_switch_the_journal_mode(tmp_path: Path):
    path = tmp_path / "plain.db"
    conn = sqlite_db.connect(path)
    conn.execute("CREATE TABLE t(a)")
    conn.commit()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"  # WAL only via ensure_wal_mode
    sqlite_db.ensure_wal_mode(conn)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    sqlite_db.close_connection(conn)


def test_pragma_failure_leaves_no_open_handle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    closed: list[bool] = []
    real_connect = sqlite3.connect

    class Exploding:
        def __init__(self, *args, **kwargs):
            self._conn = real_connect(*args, **kwargs)
            self.row_factory = None

        def execute(self, *_args):
            raise sqlite3.OperationalError("simulated PRAGMA failure")

        def close(self):
            closed.append(True)
            self._conn.close()

    monkeypatch.setattr(sqlite_db.sqlite3, "connect", Exploding)
    before = sqlite_db.get_connection_stats()["currently_open"]
    with pytest.raises(sqlite3.OperationalError):
        sqlite_db.connect(tmp_path / "x.db")
    assert closed == [True]
    assert sqlite_db.get_connection_stats()["currently_open"] == before


def test_parallel_readers_and_writers_do_not_hit_database_is_locked(db_path: Path):
    import threading

    errors: list[Exception] = []
    stop = threading.Event()

    def writer(n: int):
        conn = sqlite_db.connect(db_path)
        try:
            for i in range(40):
                with sqlite_db.immediate_transaction(conn):
                    sqlite_db.set_setting(conn, f"k{n}_{i}", i, auto_commit=False)
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)
        finally:
            sqlite_db.close_connection(conn)

    def reader():
        conn = sqlite_db.connect(db_path)
        try:
            while not stop.is_set():
                conn.execute("SELECT COUNT(*) FROM settings").fetchone()
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)
        finally:
            sqlite_db.close_connection(conn)

    readers = [threading.Thread(target=reader) for _ in range(3)]
    writers = [threading.Thread(target=writer, args=(n,)) for n in range(3)]
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join()
    stop.set()
    for t in readers:
        t.join()
    assert not errors
    check = sqlite_db.connect(db_path)
    assert check.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'k%'").fetchone()[0] == 120
    sqlite_db.close_connection(check)


# ─── Schema versioning ────────────────────────────────────────────────────────


def test_fresh_database_is_stamped_with_the_current_schema_version(db_path: Path):
    conn = sqlite_db.connect(db_path)
    assert sqlite_db.get_schema_version(conn) == sqlite_db.SCHEMA_VERSION
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
    sqlite_db.init_schema(conn)  # idempotent
    assert sqlite_db.get_schema_version(conn) == sqlite_db.SCHEMA_VERSION
    sqlite_db.close_connection(conn)


def test_target_identity_constraint_rejects_exact_checks_but_allows_other_service(db_path: Path):
    conn = sqlite_db.connect(db_path)
    first = {**_target_values("ping"), "enable_ping": True}
    first_id = sqlite_db.create_target(conn, first)
    signature = conn.execute("SELECT identity_signature FROM targets WHERE id = ?", (first_id,)).fetchone()[0]
    assert signature is not None
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
        conn.execute(
            "INSERT INTO targets(name, interval_seconds, retention_days, enable_ping, enable_http_check, "
            "enable_cert_expiration, identity_signature, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("duplicate", 60, 30, 1, 0, 0, signature, utcnow(), utcnow()),
        )
    conn.rollback()
    other = {**_target_values("http"), "enable_http_check": True, "http_url": "https://example.org/"}
    other_id = sqlite_db.create_target(conn, other)
    assert other_id != first_id
    sqlite_db.update_target(conn, target_id=other_id, patch={"http_url": "https://other.example.org/"})
    assert conn.execute("SELECT identity_signature FROM targets WHERE id = ?", (other_id,)).fetchone()[0] != signature
    sqlite_db.close_connection(conn)


def test_target_duplicate_check_includes_legacy_rows_without_signature(db_path: Path):
    conn = sqlite_db.connect(db_path)
    try:
        cursor = conn.execute(
            "INSERT INTO targets(name, interval_seconds, retention_days, enable_ping, enable_http_check, "
            "enable_cert_expiration, host, created_at, updated_at) VALUES (?, 60, 30, 1, 0, 0, ?, ?, ?)",
            ("legacy", "example.org", utcnow(), utcnow()),
        )
        conn.commit()
        with pytest.raises(sqlite_db.DuplicateTargetError) as exc:
            sqlite_db.create_target(conn, {**_target_values(), "enable_ping": True})
        assert exc.value.conflicts[0]["id"] == cursor.lastrowid
    finally:
        sqlite_db.close_connection(conn)


def test_registered_migrations_cannot_admit_an_older_database(db_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = sqlite_db.SCHEMA_VERSION
    calls: list[int] = []

    def add_table(conn):
        calls.append(base + 1)
        conn.execute("CREATE TABLE future_a (x INTEGER)")

    def add_index(conn):
        calls.append(base + 2)
        conn.execute("CREATE INDEX idx_future_a ON future_a(x)")

    monkeypatch.setattr(sqlite_db, "SCHEMA_VERSION", base + 2)
    monkeypatch.setattr(
        sqlite_db,
        "MIGRATIONS",
        (
            *sqlite_db.MIGRATIONS,
            sqlite_db.Migration(base + 2, "index", add_index),
            sqlite_db.Migration(base + 1, "table", add_table),
        ),
    )
    conn = sqlite_db.connect(db_path)
    try:
        before = list(conn.iterdump())
        with pytest.raises(sqlite_db.IncompatibleSchemaError) as exc:
            sqlite_db.init_schema(conn)
        assert exc.value.kind == sqlite_db.SCHEMA_NO_MIGRATION_PATH
        assert calls == []
        assert sqlite_db.get_schema_version(conn) == base
        assert list(conn.iterdump()) == before
    finally:
        sqlite_db.close_connection(conn)


def test_failing_baseline_creation_rolls_back_schema_and_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def broken(conn):
        conn.execute("CREATE TABLE half_done (x INTEGER)")
        raise RuntimeError("creation failed")

    monkeypatch.setattr(sqlite_db, "_create_baseline_schema", broken)
    conn = sqlite_db.connect(tmp_path / "empty.db")
    try:
        with pytest.raises(RuntimeError, match="creation failed"):
            sqlite_db.init_schema(conn)
        assert sqlite_db.get_schema_version(conn) == 0
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'half_done'").fetchone() is None
        assert not conn.in_transaction
        monkeypatch.undo()
        sqlite_db.init_schema(conn)
        assert sqlite_db.get_schema_version(conn) == sqlite_db.SCHEMA_VERSION
    finally:
        sqlite_db.close_connection(conn)


def test_database_without_migration_path_is_refused(db_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = sqlite_db.SCHEMA_VERSION
    monkeypatch.setattr(sqlite_db, "SCHEMA_VERSION", base + 1)  # no Migration(base + 1) registered
    conn = sqlite_db.connect(db_path)
    with pytest.raises(sqlite_db.IncompatibleSchemaError, match=f"supports only {base + 1}"):
        sqlite_db.init_schema(conn)
    sqlite_db.close_connection(conn)


# ─── Shutdown ordering ────────────────────────────────────────────────────────


def test_lifespan_stops_owners_before_closing_connections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.monitor.scheduler import MonitorScheduler
    from app.services import pdf_worker
    from app.utils import bootstrap

    monkeypatch.setenv("JUSTUP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(bootstrap, "refresh_geoip", lambda *_a, **_k: None)
    order: list[str] = []

    real_stop = MonitorScheduler.stop

    async def stop(self):
        order.append("scheduler.stop")
        await real_stop(self)

    real_pdf = pdf_worker.shutdown_pdf_worker
    real_close = sqlite_db.close_all_connections
    monkeypatch.setattr(MonitorScheduler, "stop", stop)
    monkeypatch.setattr(pdf_worker, "shutdown_pdf_worker", lambda: (order.append("pdf.shutdown"), real_pdf())[1])
    monkeypatch.setattr(sqlite_db, "close_all_connections", lambda: (order.append("db.close_all"), real_close())[1])

    app = create_app()
    with TestClient(app):
        assert app.state.shutting_down is False
    assert app.state.shutting_down is True
    assert order == ["scheduler.stop", "pdf.shutdown", "db.close_all"]


def test_lifespan_cleans_up_resources_on_startup_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.services import event_bus, pdf_worker
    from app.utils import bootstrap
    from app.utils.supervisor import ServiceSupervisor

    monkeypatch.setenv("JUSTUP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(bootstrap, "refresh_geoip", lambda *_a, **_k: None)

    events: list[str] = []
    real_set_bus = event_bus.set_current_bus
    real_sup_stop = ServiceSupervisor.stop
    real_close = sqlite_db.close_all_connections

    monkeypatch.setattr(
        event_bus,
        "set_current_bus",
        lambda bus: (events.append("bus.clear" if bus is None else "bus.set"), real_set_bus(bus))[1],
    )

    async def tracked_sup_stop(self, *args, **kwargs):
        events.append("supervisor.stop")
        await real_sup_stop(self, *args, **kwargs)

    monkeypatch.setattr(ServiceSupervisor, "stop", tracked_sup_stop)
    monkeypatch.setattr(sqlite_db, "close_all_connections", lambda: (events.append("db.close_all"), real_close())[1])
    monkeypatch.setattr(pdf_worker, "init_pdf_worker", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))

    with pytest.raises(RuntimeError, match="boom"), TestClient(create_app()):
        pass

    assert "bus.clear" in events
    assert "supervisor.stop" in events
    assert events[-1] == "db.close_all"


def test_lifespan_shutdown_bounds_parallel_stops_and_resets_notification_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import asyncio

    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient

    import app.main as main_mod
    from app.api import targets as targets_api
    from app.services.service_alerts import ServiceAlertSink
    from app.utils import bootstrap

    monkeypatch.setenv("JUSTUP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(bootstrap, "refresh_geoip", lambda *_a, **_k: None)

    entered: list[str] = []
    timed_out_before_third = False

    async def slow_async(name: str):
        entered.append(name)
        await asyncio.sleep(2.0)

    real_bounded = main_mod._bounded_stop  # noqa: SLF001

    async def bounded(awaitable, *, label: str, timeout: float = 0.2):
        nonlocal timed_out_before_third
        await real_bounded(awaitable, label=label, timeout=min(timeout, 0.2))
        if label in {"nmap_discovery_jobs", "nmap_local_worker", "service_alert_sink"} and len(entered) < 3:
            timed_out_before_third = True

    db_closed = False
    real_close = sqlite_db.close_all_connections

    def tracked_close():
        nonlocal db_closed
        db_closed = True
        return real_close()

    monkeypatch.setattr(main_mod, "_bounded_stop", bounded)
    monkeypatch.setattr(main_mod, "shutdown_jobs", lambda: slow_async("jobs"))
    monkeypatch.setattr(main_mod, "stop_local_worker", lambda: slow_async("local"))
    monkeypatch.setattr(ServiceAlertSink, "aclose", lambda _self: slow_async("sink"))
    monkeypatch.setattr(sqlite_db, "close_all_connections", tracked_close)

    targets_api.signal_notification_shutdown()
    try:
        with TestClient(main_mod.create_app()):
            assert not targets_api._notification_shutdown.is_set()  # noqa: SLF001
    finally:
        targets_api.reset_notification_shutdown()

    assert db_closed is True
    assert set(entered) == {"jobs", "local", "sink"}
    assert timed_out_before_third is False
    assert (5.0 + main_mod.SHUTDOWN_STEP_TIMEOUT_SECONDS * 3) < 60.0


# ─── targets.group_id: rename, delete, CHECK constraints ───────────────────────


def test_renaming_a_group_needs_no_target_update(db_path: Path):
    conn = sqlite_db.connect(db_path)
    gid = sqlite_db.create_group(conn, name="old")
    tid = sqlite_db.create_target(conn, {**_target_values(), "group": "old"})
    before = conn.execute("SELECT group_id, updated_at FROM targets WHERE id = ?", (tid,)).fetchone()
    sqlite_db.update_group(conn, group_id=gid, patch={"name": "new"})
    after = conn.execute("SELECT group_id, updated_at FROM targets WHERE id = ?", (tid,)).fetchone()
    assert tuple(after) == tuple(before)
    assert sqlite_db.get_target(conn, tid)["group"] == "new"
    sqlite_db.close_connection(conn)


def test_deleting_a_group_ungroups_its_targets(db_path: Path):
    conn = sqlite_db.connect(db_path)
    gid = sqlite_db.create_group(conn, name="g")
    tid = sqlite_db.create_target(conn, {**_target_values(), "group": "g"})
    assert sqlite_db.count_targets_in_group(conn, "g") == 1
    sqlite_db.delete_group(conn, gid)
    assert sqlite_db.get_target(conn, tid)["group"] is None
    sqlite_db.close_connection(conn)


def test_unknown_group_name_on_write_creates_the_group(db_path: Path):
    conn = sqlite_db.connect(db_path)
    tid = sqlite_db.create_target(conn, {**_target_values(), "group": "fresh"})
    assert sqlite_db.get_group_by_name(conn, "fresh") is not None
    assert sqlite_db.get_target(conn, tid)["group"] == "fresh"
    sqlite_db.close_connection(conn)


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("targets", "http_port", 0),
        ("targets", "http_port", 65536),
        ("targets", "cert_port", -1),
        ("targets", "sla_availability_pct", 100.5),
        ("targets", "sla_availability_pct", -0.1),
        ("target_status", "ping_up", 2),
        ("target_status", "http_up", -1),
        ("target_status", "tcp_up", 5),
        ("target_status", "overall_status", "banana"),
        ("report_jobs", "progress", 101),
        ("report_jobs", "progress", -1),
    ],
)
def test_fresh_schema_rejects_out_of_range_values(db_path: Path, table: str, column: str, value: object):
    conn = sqlite_db.connect(db_path)
    tid = sqlite_db.create_target(conn, _target_values())
    conn.execute("INSERT INTO target_status(target_id, updated_at) VALUES (?, ?)", (tid, utcnow()))
    conn.execute("INSERT INTO report_jobs(job_id, target_id, created_at) VALUES ('j', ?, ?)", (tid, utcnow()))
    key = {"targets": "id", "target_status": "target_id", "report_jobs": "job_id"}[table]
    ident = "j" if table == "report_jobs" else tid
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(f"UPDATE {table} SET {column} = ? WHERE {key} = ?", (value, ident))  # noqa: S608 - test-controlled names
    sqlite_db.close_connection(conn)


def test_fresh_schema_accepts_boundary_values_and_null(db_path: Path):
    conn = sqlite_db.connect(db_path)
    tid = sqlite_db.create_target(
        conn, {**_target_values(), "http_port": 65535, "cert_port": 1, "sla_availability_pct": 0}
    )
    conn.execute("INSERT INTO target_status(target_id, updated_at) VALUES (?, ?)", (tid, utcnow()))
    conn.execute("UPDATE target_status SET ping_up = 1, http_up = 0, tcp_up = NULL, overall_status = 'partial'")
    sqlite_db.close_connection(conn)


@pytest.mark.parametrize("lookup", ["get_user_for_token", "get_user_for_token_readonly"])
def test_token_lookups_reject_inactive_user_and_exhausted_session_lifetime(db_path: Path, lookup: str):
    c = _fresh(db_path)
    find = getattr(sqlite_db, lookup)
    now = utcnow()
    h = _user_with_token(c, expires_in=timedelta(hours=1), max_in=timedelta(hours=2))
    assert find(c, token_hash=h) is not None
    c.execute("UPDATE users SET is_active = 0")
    assert find(c, token_hash=h) is None  # deactivated user
    c.execute("UPDATE users SET is_active = 1")
    c.execute("UPDATE auth_tokens SET max_expires_at = ?", (now - timedelta(seconds=5),))
    assert find(c, token_hash=h) is None  # absolute lifetime exhausted although expires_at is in the future
    assert find(c, token_hash="unknown") is None
    sqlite_db.close_connection(c)
