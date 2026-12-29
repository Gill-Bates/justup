#!/usr/bin/env python3
#
# tests/test_group_target_atomicity.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Group check-and-write atomicity and target-delete failure ordering (OPEN-TASKS review residue)."""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import groups, targets
from app.api.auth import get_current_user
from app.db import sqlite as sqlite_db
from app.db import tsdb
from app.utils.deps import get_conn
from tests import _support  # noqa: F401 - imported for its sys.path side effect


@pytest.fixture
def conn(db_path: Path):
    connection = sqlite_db.connect(db_path)
    yield connection
    sqlite_db.close_connection(connection)


def _values(name: str = "t", group: str | None = None) -> dict:
    values = {"name": name, "host": f"{name}.example.com", "interval_seconds": 60, "retention_days": 30}
    if group is not None:
        values["group"] = group
    return values


def _client(get_connection, *routers, raise_server_exceptions: bool = True) -> TestClient:
    app = FastAPI()
    app.state.tsdb_dir = Path(get_connection().execute("PRAGMA database_list").fetchone()[2]).parent
    for router in routers:
        app.include_router(router)
    app.dependency_overrides[get_conn] = get_connection
    app.dependency_overrides[get_current_user] = lambda: {"username": "root", "is_admin": 1}
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


# ─── group delete rule: refuse non-empty groups (409), unknown is 404 ─────────


def test_group_delete_status_codes(conn):
    client = _client(lambda: conn, groups.router)
    gid = client.post("/groups", json={"name": "core"}).json()["id"]
    tid = sqlite_db.create_target(conn, _values(group="core"))

    resp = client.delete(f"/groups/{gid}")
    assert resp.status_code == 409
    assert "1 target(s)" in resp.json()["detail"]
    assert sqlite_db.get_group(conn, gid) is not None
    # Targets are never moved to "Ungrouped" implicitly.
    assert sqlite_db.get_target(conn, tid)["group"] == "core"
    assert conn.execute("SELECT group_id FROM targets WHERE id = ?", (tid,)).fetchone()[0] == gid

    assert client.delete("/groups/9999").status_code == 404

    conn.execute("UPDATE targets SET group_id = NULL")
    conn.commit()
    assert client.delete(f"/groups/{gid}").status_code == 204
    assert sqlite_db.get_group(conn, gid) is None


def test_group_duplicate_and_unknown_statuses(conn):
    client = _client(lambda: conn, groups.router)
    a = client.post("/groups", json={"name": "a"}).json()["id"]
    client.post("/groups", json={"name": "b"})
    assert client.post("/groups", json={"name": "a"}).status_code == 409
    assert client.patch(f"/groups/{a}", json={"name": "b"}).status_code == 409
    assert client.patch("/groups/9999", json={"name": "zzz"}).status_code == 404
    assert client.patch(f"/groups/{a}", json={"description": "x"}).status_code == 200


# ─── concurrency: separate connections, one writer wins per race ──────────────


def _race(db_path: Path, funcs: list) -> list:
    """Run each ``func(conn)`` on its own connection and thread, released together."""
    barrier = threading.Barrier(len(funcs))
    results: list = [None] * len(funcs)

    def run(i: int, func) -> None:
        own = sqlite_db.connect(db_path)
        try:
            barrier.wait(timeout=10)
            try:
                results[i] = ("ok", func(own))
            except Exception as exc:  # noqa: BLE001 - outcome is asserted by the caller
                results[i] = ("err", exc)
        finally:
            sqlite_db.close_connection(own)

    threads = [threading.Thread(target=run, args=(i, f)) for i, f in enumerate(funcs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


def test_target_assignment_racing_group_delete_stays_consistent(db_path: Path):
    for round_no in range(15):
        setup = sqlite_db.connect(db_path)
        gid = sqlite_db.create_group(setup, name="g")
        sqlite_db.close_connection(setup)

        results = _race(
            db_path,
            [
                lambda c, n=round_no: sqlite_db.create_target(c, _values(f"t{n}", group="g")),
                lambda c, g=gid: sqlite_db.delete_group_if_empty(c, g),
            ],
        )
        check = sqlite_db.connect(db_path)
        try:
            assert check.execute("PRAGMA foreign_key_check").fetchall() == []
            target = check.execute(_target_sql(), (f"t{round_no}",)).fetchone()
            assert results[0][0] == "ok", results[0]
            # The target always ends up in a group that exists; a lost race never leaves a dangling reference.
            assert target["group"] == "g"
            if results[1][0] == "err":
                assert isinstance(results[1][1], sqlite_db.GroupNotEmptyError)
            check.execute("DELETE FROM targets")
            check.execute("DELETE FROM groups")
            check.commit()
        finally:
            sqlite_db.close_connection(check)


def _target_sql() -> str:
    return 'SELECT t.id, g.name AS "group" FROM targets t LEFT JOIN groups g ON g.id = t.group_id WHERE t.name = ?'


def test_duplicate_group_create_race_has_exactly_one_winner(db_path: Path):
    def create(own):
        client = _client(lambda: own, groups.router)
        return client.post("/groups", json={"name": "same"}).status_code

    results = _race(db_path, [create] * 6)
    codes = sorted(r[1] for r in results if r[0] == "ok")
    assert codes == [201] + [409] * 5, results
    check = sqlite_db.connect(db_path)
    assert check.execute("SELECT COUNT(*) FROM groups WHERE name = 'same'").fetchone()[0] == 1
    sqlite_db.close_connection(check)


def test_concurrent_target_creates_share_one_new_group(db_path: Path):
    results = _race(
        db_path, [lambda c, n=n: sqlite_db.create_target(c, _values(f"n{n}", group="fresh")) for n in range(5)]
    )
    assert all(r[0] == "ok" for r in results), results
    check = sqlite_db.connect(db_path)
    assert check.execute("SELECT COUNT(*) FROM groups WHERE name = 'fresh'").fetchone()[0] == 1
    assert check.execute("SELECT COUNT(DISTINCT group_id) FROM targets").fetchone()[0] == 1
    sqlite_db.close_connection(check)


def test_target_update_to_group_racing_rename_keeps_assignment(db_path: Path):
    setup = sqlite_db.connect(db_path)
    gid = sqlite_db.create_group(setup, name="old")
    tid = sqlite_db.create_target(setup, _values("t"))
    sqlite_db.close_connection(setup)

    results = _race(
        db_path,
        [
            lambda c: sqlite_db.update_target(c, target_id=tid, patch={"group": "old"}),
            lambda c: sqlite_db.update_group(c, group_id=gid, patch={"name": "new"}),
        ],
    )
    assert all(r[0] == "ok" for r in results), results
    check = sqlite_db.connect(db_path)
    row = sqlite_db.get_target(check, tid)
    assert row["group"] in {"old", "new"}  # follows the group when renamed first, else a fresh "old" group
    assert check.execute("PRAGMA foreign_key_check").fetchall() == []
    sqlite_db.close_connection(check)


# ─── target delete: failure ordering (files are removed before the commit) ────


class _FailingCommit:
    """Connection proxy whose commit can be made to fail (sqlite3.Connection.commit is read-only)."""

    def __init__(self, real: sqlite3.Connection) -> None:
        self._real = real
        self.fail = True

    def __getattr__(self, name: str):
        return getattr(self._real, name)

    def commit(self) -> None:
        if self.fail:
            raise sqlite3.OperationalError("disk I/O error")
        self._real.commit()


def _series(tsdb_dir: Path, tid: int) -> Path:
    tsdb.append_point(tsdb_dir, target_id=tid, metric="ping_ms", value=1, retention_days=30, at=datetime.now(UTC))
    path = tsdb_dir / f"target-{tid}.db"
    assert path.is_file()
    assert [p.value for p in tsdb.query(tsdb_dir, target_id=tid, metric="ping_ms")] == [1]
    return path


def test_delete_commit_failure_after_file_removal_is_retryable(conn, caplog):
    tid = sqlite_db.create_target(conn, _values("t"))
    proxy = _FailingCommit(conn)
    client = _client(lambda: proxy, targets.router, raise_server_exceptions=False)
    series = _series(client.app.state.tsdb_dir, tid)

    with caplog.at_level(logging.ERROR):
        resp = client.delete(f"/targets/{tid}")

    assert resp.status_code == 500
    assert "Repeat" in resp.json()["detail"]
    assert sqlite_db.get_target(conn, tid) is not None  # commit failed: row remains
    assert not series.exists()  # history already gone (the user asked for deletion anyway)
    assert "delete failed at commit" in caplog.text

    proxy.fail = False
    assert client.delete(f"/targets/{tid}").status_code == 204
    assert sqlite_db.get_target(conn, tid) is None
    assert not series.exists()


def test_delete_with_remaining_files_rolls_back_row_and_logs(conn, caplog):
    tid = sqlite_db.create_target(conn, _values("t"))
    client = _client(lambda: conn, targets.router, raise_server_exceptions=False)
    series = _series(client.app.state.tsdb_dir, tid)
    saved = series.with_suffix(".saved")
    series.rename(saved)
    series.mkdir()
    saved.rename(series / "history.db")
    with caplog.at_level(logging.WARNING):
        resp = client.delete(f"/targets/{tid}")

    assert resp.status_code == 500
    assert "repeated" in resp.json()["detail"]
    assert sqlite_db.get_target(conn, tid) is not None  # rolled back: no row without a way to retry
    assert series.exists()  # nothing was removed
    assert (series / "history.db").is_file()
    assert f"TSDB removal of target {tid} failed" in caplog.text

    (series / "history.db").rename(saved)
    series.rmdir()
    saved.rename(series)
    assert client.delete(f"/targets/{tid}").status_code == 204
    assert sqlite_db.get_target(conn, tid) is None
    assert not series.exists()


def test_delete_with_raising_file_removal_keeps_row_and_converges(conn, monkeypatch):
    tid = sqlite_db.create_target(conn, _values("t"))
    client = _client(lambda: conn, targets.router, raise_server_exceptions=False)
    series = _series(client.app.state.tsdb_dir, tid)
    real_delete = tsdb.delete_target

    def boom(*_a, **_k):
        raise OSError("io error")

    monkeypatch.setattr(tsdb, "delete_target", boom)
    assert client.delete(f"/targets/{tid}").status_code == 500
    assert sqlite_db.get_target(conn, tid) is not None
    assert series.exists()

    monkeypatch.setattr(tsdb, "delete_target", real_delete)
    assert client.delete(f"/targets/{tid}").status_code == 204
    assert sqlite_db.get_target(conn, tid) is None


@pytest.mark.parametrize("operation", ["delete", "reset"])
def test_target_removal_refuses_competing_drain_without_mutating_data(conn, operation):
    tid = sqlite_db.create_target(conn, _values("t"))
    client = _client(lambda: conn, targets.router)
    series = _series(client.app.state.tsdb_dir, tid)
    with tsdb.drain_tsdb(client.app.state.tsdb_dir) as drained:
        assert drained
        response = client.delete(f"/targets/{tid}") if operation == "delete" else client.post(f"/targets/{tid}/reset")
        assert response.status_code == 503
        assert sqlite_db.get_target(conn, tid) is not None
        assert series.is_file()
    response = client.delete(f"/targets/{tid}") if operation == "delete" else client.post(f"/targets/{tid}/reset")
    assert response.status_code == 204
    assert (sqlite_db.get_target(conn, tid) is None) == (operation == "delete")
    assert not series.exists()


@pytest.mark.parametrize("operation", ["delete", "reset"])
def test_target_metadata_commit_stays_fenced_after_files_are_removed(conn, operation):
    tid = sqlite_db.create_target(conn, _values("t"))
    root = Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent

    class FencedCommit:
        def __getattr__(self, name):
            return getattr(conn, name)

        def commit(self):
            assert not (root / f"target-{tid}.db").exists()
            assert not tsdb.append_point(root, target_id=tid, metric="ping_ms", value=2, retention_days=30)
            conn.commit()

    client = _client(FencedCommit, targets.router)
    _series(root, tid)
    response = client.delete(f"/targets/{tid}") if operation == "delete" else client.post(f"/targets/{tid}/reset")
    assert response.status_code == 204
    assert not (root / f"target-{tid}.db").exists()
    if operation == "reset":
        assert tsdb.append_point(root, target_id=tid, metric="ping_ms", value=3, retention_days=30)
        assert [p.value for p in tsdb.query(root, target_id=tid, metric="ping_ms")] == [3]
