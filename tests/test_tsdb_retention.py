#!/usr/bin/env python3
#
# tests/test_tsdb_retention.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Native TSDB retention caps, rollup handoff and aggregation semantics."""

from datetime import UTC, datetime, timedelta

import pytest
from gillbates_tsdb_sqlite import Reducer, StoreOptions, open_store

from app.db import tsdb

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
FIVE = 300_000_000
HOUR = 3_600_000_000


def _us(at):
    return int(at.timestamp() * 1_000_000)


def _seed(root, points, *, metric="http_ms", target_id=7):
    with open_store(root / f"target-{target_id}.db", options=StoreOptions(rollup_widths_us=(FIVE, HOUR))) as store:
        store.write(store.series(metric).series_id, [(_us(at), float(value)) for at, value in points])


def _level(root, width, *, metric="http_ms", target_id=7, reducer=Reducer.AVG):
    with open_store(root / f"target-{target_id}.db", read_only=True) as store:
        return store.aggregate(
            store.series(metric, create=False).series_id, 0, _us(NOW), bucket_us=width, level=width, reducer=reducer
        )


@pytest.mark.parametrize("retention_days", [1, 45, 365, 3650, 5000])
def test_each_resolution_is_pruned_at_its_target_limited_cap(tmp_path, monkeypatch, retention_days):
    monkeypatch.setattr(tsdb, "utcnow", lambda: NOW)
    caps = [min(cap, max(1, min(retention_days, 3650))) for cap in (30, 180, 3650)]
    points = sorted(
        {NOW - timedelta(days=cap, hours=delta): float(cap + delta) for cap in caps for delta in (-12, 12)}.items()
    )
    _seed(tmp_path, points)
    assert tsdb.housekeep_target(tmp_path, 7, retention_days).complete
    raw = tsdb.query(tmp_path, target_id=7, metric="http_ms", limit=100)
    assert [(p.ts, p.value) for p in raw] == [
        (at, value) for at, value in points if at >= NOW - timedelta(days=caps[0])
    ]
    for width, cap in zip((FIVE, HOUR), caps[1:], strict=True):
        actual = _level(tmp_path, width)
        assert [(p.start, p.value) for p in actual] == [
            (_us(at), value) for at, value in points if at >= NOW - timedelta(days=cap)
        ]


def test_rollups_handoff_without_losing_older_history_and_repeat_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(tsdb, "utcnow", lambda: NOW)
    points = [(NOW - timedelta(days=200), 10), (NOW - timedelta(days=40), 30), (NOW - timedelta(days=5), 50)]
    _seed(tmp_path, points)
    first = tsdb.housekeep_target(tmp_path, 7, 365)
    assert first.complete and first.points_flushed == 3 and first.chunks_written > 0
    assert first.rollups["5m"] > 0 and first.rollups["1h"] > 0
    assert [p.value for p in tsdb.query(tmp_path, target_id=7, metric="http_ms")] == [50]
    assert [p.value for p in _level(tmp_path, FIVE)] == [30, 50]
    assert [p.value for p in _level(tmp_path, HOUR)] == [10, 30, 50]
    shown = tsdb.query_auto_resolution(
        tmp_path, target_id=7, metric="http_ms", since=NOW - timedelta(days=365), until=NOW
    )
    assert [p.value for p in shown] == [10, 30, 50]
    before = [(p.start, p.value) for p in _level(tmp_path, HOUR)]
    second = tsdb.housekeep_target(tmp_path, 7, 365)
    assert second.complete and second.points_flushed == 0 and second.chunks_written == 0
    assert [(p.start, p.value) for p in _level(tmp_path, HOUR)] == before
    assert tsdb.list_metrics(tmp_path, 7) == ["http_ms"]


@pytest.mark.parametrize(
    ("metric", "values", "reducer", "expected"),
    [
        ("ping_ms", (10, 20, 90), Reducer.AVG, 40),
        ("udp_up_53", (1, 0, 1), Reducer.MIN, 0),
        ("udp_unknown_53", (0, 1, 0), Reducer.MAX, 1),
    ],
)
def test_native_rollups_preserve_numeric_average_outages_and_unknown_flags(
    tmp_path, monkeypatch, metric, values, reducer, expected
):
    monkeypatch.setattr(tsdb, "utcnow", lambda: NOW)
    start = NOW - timedelta(days=40)
    _seed(tmp_path, [(start + timedelta(seconds=30 * i), value) for i, value in enumerate(values)], metric=metric)
    assert tsdb.housekeep_target(tmp_path, 7, 365).complete
    assert [(p.start, p.value) for p in _level(tmp_path, FIVE, metric=metric, reducer=reducer)] == [
        (_us(start), expected)
    ]
    shown = tsdb.query_auto_resolution(
        tmp_path, target_id=7, metric=metric, since=start, until=start + timedelta(minutes=5)
    )
    assert [p.value for p in shown] == [expected]


def test_target_retention_is_isolated_in_flat_stores(tmp_path, monkeypatch):
    monkeypatch.setattr(tsdb, "utcnow", lambda: NOW)
    points = [(NOW - timedelta(days=100), 10), (NOW - timedelta(hours=12), 20)]
    for target_id in (7, 8):
        _seed(tmp_path, points, target_id=target_id)
    assert tsdb.housekeep_target(tmp_path, 7, 1).complete
    assert tsdb.housekeep_target(tmp_path, 8, 365).complete
    assert [p.value for p in _level(tmp_path, HOUR, target_id=7)] == [20]
    assert [p.value for p in _level(tmp_path, HOUR, target_id=8)] == [10, 20]


def test_rollup_configuration_uses_native_resolution_names():
    assert tsdb.ROLLUP_CONFIG == {"raw": (None, 30), "5m": (300, 180), "1h": (3600, 3650)}
