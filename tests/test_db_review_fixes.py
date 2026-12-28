#!/usr/bin/env python3
#
# tests/test_db_review_fixes.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

# Regression tests for the external DB/middleware/models review (DB-REVIEW.md).
#
# ruff: noqa: SLF001
from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from unittest import mock

import pytest
from pydantic import ValidationError

from app.db import notifications as inbox
from app.db import sqlite as sqlite_db
from app.db import tsdb
from app.models.groups import GroupUpdate
from app.models.targets import normalize_ports
from app.utils.tcp_ports import parse_port, parse_port_list
from tests import _support  # noqa: F401 - imported for its sys.path side effect


@pytest.fixture
def mem():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    sqlite_db.init_schema(c)
    return c


# ─── G1: group rename keeps the target assignment ────────────────────────────


def test_group_rename_carries_targets_along(mem):
    gid = sqlite_db.create_group(mem, name="old")
    tid = sqlite_db.create_target(
        mem, {"name": "t", "host": "example.org", "interval_seconds": 60, "retention_days": 30, "group": "old"}
    )
    sqlite_db.update_group(mem, group_id=gid, patch={"name": "new"})
    assert sqlite_db.get_target(mem, tid)["group"] == "new"
    assert sqlite_db.count_targets_in_group(mem, "new") == 1
    assert sqlite_db.count_targets_in_group(mem, "old") == 0


def test_group_rename_collision_rolls_back_target_move(mem):
    a = sqlite_db.create_group(mem, name="a")
    sqlite_db.create_group(mem, name="b")
    tid = sqlite_db.create_target(
        mem, {"name": "t", "host": "example.org", "interval_seconds": 60, "retention_days": 30, "group": "a"}
    )
    with pytest.raises(sqlite3.IntegrityError):
        sqlite_db.update_group(mem, group_id=a, patch={"name": "b"})
    assert sqlite_db.get_target(mem, tid)["group"] == "a"


def test_group_description_only_update_leaves_targets(mem):
    gid = sqlite_db.create_group(mem, name="g")
    tid = sqlite_db.create_target(
        mem, {"name": "t", "host": "example.org", "interval_seconds": 60, "retention_days": 30, "group": "g"}
    )
    sqlite_db.update_group(mem, group_id=gid, patch={"description": "d"})
    assert sqlite_db.get_target(mem, tid)["group"] == "g"


# ─── P3: explicit null group name / bool and fractional TCP ports ─────────────


def test_group_update_rejects_explicit_null_name_but_allows_omission():
    with pytest.raises(ValidationError):
        GroupUpdate(name=None)
    assert GroupUpdate(description="x").model_dump(exclude_unset=True) == {"description": "x"}


@pytest.mark.parametrize("bad", [[True], [1.9], [80, False], [80.5]])
def test_tcp_port_list_rejects_bool_and_fractional(bad):
    with pytest.raises(ValueError):
        normalize_ports(bad)


def test_tcp_port_list_accepts_ints_numeric_strings_and_whole_floats():
    assert normalize_ports([80, "443", 8080.0]) == "80,443,8080"


@pytest.mark.parametrize(
    "bad",
    [
        Decimal("443.5"),
        Decimal("NaN"),
        Decimal("Infinity"),
        Fraction(887, 2),
        float("nan"),
        float("inf"),
        443.5,
        True,
        b"80",
        "80.5",
        "٨٠",
        0,
        65536,
        Decimal(65536),
        -1,
    ],
)
def test_tcp_port_parser_rejects_fractions_and_unsupported_types_before_conversion(bad):
    with pytest.raises(ValueError, match="Invalid TCP port"):
        parse_port_list([bad])


@pytest.mark.parametrize("good", [443, "443", " 443 ", 443.0, Decimal(443), Decimal("4.43E+2"), Fraction(443, 1)])
def test_tcp_port_parser_accepts_whole_numbers_of_every_supported_type(good):
    assert parse_port_list([good]) == [443]
    assert parse_port(good) == 443


# Native timestamp overwrites remain stable across flushing and late writes.

NOW = datetime(2026, 6, 10, 15, 30, tzinfo=UTC)


def test_last_write_wins_at_the_same_timestamp_before_and_after_flush(tmp_path, monkeypatch):
    monkeypatch.setattr(tsdb, "utcnow", lambda: NOW)
    day = NOW.replace(hour=0, minute=0) - timedelta(days=3)
    t0, t1 = day + timedelta(hours=1), day + timedelta(hours=2)
    for at, value in ((t0, 1.0), (t1, 2.0)):
        tsdb.append_point(tmp_path, target_id=1, metric="ping_ms", value=value, retention_days=365, at=at)
    assert tsdb.housekeep_target(tmp_path, 1, 365).complete
    for at, value in ((t1, 99.0), (t0, 1.0)):
        tsdb.append_point(tmp_path, target_id=1, metric="ping_ms", value=value, retention_days=365, at=at)
    assert tsdb.housekeep_target(tmp_path, 1, 365).complete
    pts = tsdb.query(tmp_path, target_id=1, metric="ping_ms", limit=1000)
    assert [(p.ts, p.value) for p in pts] == [(t0, 1.0), (t1, 99.0)]


# ─── G5: removal reports leftovers ───────────────────────────────────────────


def test_delete_target_and_purge_report_success(tmp_path):
    tsdb.append_point(tmp_path, target_id=7, metric="ping_ms", value=1, retention_days=30, at=NOW)
    assert tsdb.delete_target(tmp_path, 7) is True
    assert tsdb.delete_target(tmp_path, 7) is True  # repeatable
    tsdb.append_point(tmp_path, target_id=8, metric="ping_ms", value=1, retention_days=30, at=NOW)
    assert tsdb.purge_tsdb(tmp_path) is True and tmp_path.is_dir()
    assert list(tmp_path.iterdir()) == []


def test_delete_target_reports_remaining_data(tmp_path, caplog):
    tsdb.append_point(tmp_path, target_id=8, metric="ping_ms", value=1, retention_days=30, at=NOW)
    path = tmp_path / "target-8.db"

    saved = path.with_suffix(".saved")
    path.rename(saved)
    path.mkdir()
    saved.rename(path / "history.db")
    assert tsdb.delete_target(tmp_path, 8) is False
    assert path.exists()
    assert "TSDB removal of target 8 failed" in caplog.text
    (path / "history.db").rename(saved)
    path.rmdir()
    saved.rename(path)
    assert tsdb.delete_target(tmp_path, 8) is True  # retry succeeds


def test_purge_reports_remaining_data(tmp_path):
    root = tmp_path / "metrics"
    tsdb.append_point(root, target_id=1, metric="ping_ms", value=1, retention_days=30, at=NOW)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    assert tsdb.purge_tsdb(alias) is False
    assert (root / "target-1.db").exists()
    assert [p.value for p in tsdb.query(root, target_id=1, metric="ping_ms")] == [1]
    alias.unlink()
    assert tsdb.purge_tsdb(root)


# ─── G3: concurrent grouped deliveries are all counted ───────────────────────


def _count_of(conn, key):
    return conn.execute("SELECT event_count FROM notifications WHERE idempotency_key = ?", (key,)).fetchone()[0]


def test_lost_insert_race_still_counts_the_delivery(tmp_path, monkeypatch):
    path = tmp_path / "n.db"
    conn = sqlite_db.connect(path)
    sqlite_db.init_schema(conn)
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    key = f"delivery.email.sent:{int(now.timestamp()) // inbox.SENT_GROUP_SECONDS}"
    real = inbox._bump_grouped_delivery
    calls = {"n": 0}

    def racing(c, k, label):
        calls["n"] += 1
        if calls["n"] == 1:
            # The other delivery inserts the group between our check and our insert.
            inbox.emit(
                c,
                event_type="delivery.email.sent",
                category="delivery",
                severity="success",
                title="Email notifications sent",
                idempotency_key=k,
                audience=inbox.AUDIENCE_ADMINS,
                created_at=now,
            )
            return False
        return real(c, k, label)

    monkeypatch.setattr(inbox, "_bump_grouped_delivery", racing)
    inbox.emit_delivery_sent(conn, "email", now=now)
    assert _count_of(conn, key) == 2
    sqlite_db.close_connection(conn)


def test_parallel_deliveries_are_all_counted(tmp_path):
    path = tmp_path / "n.db"
    boot = sqlite_db.connect(path)
    sqlite_db.init_schema(boot)
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    key = f"delivery.signal.sent:{int(now.timestamp()) // inbox.SENT_GROUP_SECONDS}"
    barrier = threading.Barrier(4, timeout=10)

    def work():
        c = sqlite_db.connect(path)
        barrier.wait()
        inbox.emit_delivery_sent(c, "signal", now=now)
        sqlite_db.close_connection(c)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert not any(t.is_alive() for t in threads)
    assert _count_of(boot, key) == 4
    sqlite_db.close_connection(boot)


# ─── DRY contract tests (no behaviour change) ────────────────────────────────


def test_notification_categories_match_schema_check(mem):
    sql = mem.execute("SELECT sql FROM sqlite_schema WHERE name = 'notifications'").fetchone()[0]
    in_check = sql.split("category IN (", 1)[1].split(")", 1)[0]
    assert tuple(s.strip().strip("'") for s in in_check.split(",")) == inbox.CATEGORIES


def test_store_open_uses_native_rollup_widths(tmp_path):
    opened = []
    real_open = tsdb.open_store

    def tracked(*args, **kwargs):
        store = real_open(*args, **kwargs)
        opened.append(store)
        return store

    with mock.patch.object(tsdb, "open_store", side_effect=tracked):
        tsdb.append_point(tmp_path, target_id=1, metric="ping_ms", value=1, retention_days=30, at=NOW)
    assert opened and opened[0].options.rollup_widths_us == (300_000_000, 3_600_000_000)
    assert all(store.closed for store in opened)


def test_dashboard_row_bound_matches_schema_check(mem):
    from app.db import dashboard_layouts

    sql = mem.execute("SELECT sql FROM sqlite_schema WHERE name = 'dashboard_layouts'").fetchone()
    assert f"y + h <= {dashboard_layouts.DASHBOARD_MAX_Y}" in sql[0]


@pytest.mark.parametrize(
    ("raw", "stored", "ports"),
    [
        ("80,443", "80,443", [80, 443]),
        ("8080 443 443 80", "80,443,8080", [80, 443, 8080]),
        ([8080, "80"], "80,8080", [80, 8080]),
        (22, "22", [22]),
    ],
)
def test_tcp_port_rule_is_shared_by_model_and_scheduler(raw, stored, ports):
    from app.monitor.scheduler import _stored_tcp_ports

    assert normalize_ports(raw) == stored
    assert _stored_tcp_ports(stored) == ports == _stored_tcp_ports(raw)


@pytest.mark.parametrize("bad", ["80,abc", "0", "70000", "80.5", "\u00b2", "80;443", [80, True]])
def test_invalid_port_list_is_rejected_by_model_and_never_defaults_to_port_80(bad):
    from app.monitor.scheduler import _stored_tcp_ports

    with pytest.raises(ValueError):
        normalize_ports(bad)
    assert _stored_tcp_ports(bad) == []


def test_empty_port_value_means_default_in_model_and_scheduler():
    from app.monitor.scheduler import _stored_tcp_ports

    assert normalize_ports("", default="80") == "80"
    assert _stored_tcp_ports("") == _stored_tcp_ports(None) == [80]


# ─── target_status.last_down_at / port status parity ──────────────────────────────────────
def _snapshot(conn, tid, status):
    sqlite_db.set_target_status_snapshot(
        conn,
        tid,
        ping_up=None,
        ping_latency_ms=None,
        http_up=None,
        http_status=None,
        http_latency_ms=None,
        tcp_up=None,
        tcp_latency_ms=None,
        cert_days_left=None,
        uptime_percent=None,
        overall_status=status,
    )
    return sqlite_db.get_target_status(conn, tid)["last_down_at"]


@pytest.mark.parametrize("prev", ["up", "unknown", "partial", "error", "disabled"])
def test_last_down_at_set_on_every_transition_to_down(mem, prev):
    tid = sqlite_db.create_target(
        mem, {"name": "T", "host": "t.example.com", "interval_seconds": 60, "retention_days": 30}
    )
    mem.execute("UPDATE target_status SET last_down_at = NULL WHERE target_id = ?", (tid,))
    _snapshot(mem, tid, prev)
    mem.execute("UPDATE target_status SET last_down_at = '2000-01-01 00:00:00' WHERE target_id = ?", (tid,))
    assert _snapshot(mem, tid, "down") != "2000-01-01 00:00:00"


def test_last_down_at_kept_while_down_and_after_recovery(mem):
    tid = sqlite_db.create_target(
        mem, {"name": "T", "host": "t.example.com", "interval_seconds": 60, "retention_days": 30}
    )
    first = _snapshot(mem, tid, "down")
    assert first is not None
    assert _snapshot(mem, tid, "down") == first
    assert _snapshot(mem, tid, "up") == first


def test_network_port_status_values_match_schema_check(mem):
    tid = sqlite_db.create_target(
        mem, {"name": "T", "host": "t.example.com", "interval_seconds": 60, "retention_days": 30}
    )
    mem.execute(
        "INSERT INTO target_network_ports(target_id, protocol, port, source) VALUES (?, 'tcp', 80, 'manual')",
        (tid,),
    )
    for value in ("up", "down", "unknown", "partial", "error", "disabled", ""):
        try:
            mem.execute("UPDATE target_network_ports SET status = ? WHERE target_id = ?", (value, tid))
            in_schema = True
        except sqlite3.IntegrityError:
            in_schema = False
        try:
            sqlite_db.update_network_port_status(mem, tid, "tcp", 80, value)
            in_function = True
        except ValueError:
            in_function = False
        assert in_schema == in_function, value
