#!/usr/bin/env python3
#
# tests/test_tsdb_query.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Public TSDB queries preserve inclusive ranges, chronological limits and cycle counts."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from gillbates_tsdb_sqlite import StoreOptions, open_store

from app.db import tsdb

BASE = datetime(2026, 1, 1, tzinfo=UTC)
OPTIONS = StoreOptions(rollup_widths_us=(300_000_000, 3_600_000_000))


def _seed(root, samples, *, target_id=1):
    with open_store(root / f"target-{target_id}.db", options=OPTIONS) as store:
        batch = {
            store.series(metric).series_id: [(int(at.timestamp() * 1_000_000), float(value)) for at, value in rows]
            for metric, rows in samples.items()
        }
        for series_id, rows in batch.items():
            store.write(series_id, rows)


@pytest.mark.parametrize("latest", [False, True])
@pytest.mark.parametrize("limit", [1, 7, 500, 50_000])
@pytest.mark.parametrize("window", [(None, None), (100, None), (None, 300), (1000, 1010), (4990, None), (9999, 12000)])
def test_matches_chronological_reference_with_inclusive_filters(tmp_path, latest, limit, window):
    rows = [(BASE + timedelta(minutes=i), i) for i in range(5000)]
    _seed(tmp_path, {"ping_ms": list(reversed(rows))})
    since = BASE + timedelta(minutes=window[0]) if window[0] is not None else None
    until = BASE + timedelta(minutes=window[1]) if window[1] is not None else None
    expected = [(at, value) for at, value in rows if (since is None or at >= since) and (until is None or at <= until)]
    expected = expected[-limit:] if latest else expected[:limit]
    actual = tsdb.query(tmp_path, target_id=1, metric="ping_ms", since=since, until=until, limit=limit, latest=latest)
    assert [(point.ts, point.value) for point in actual] == expected


def test_missing_store_and_nonpositive_limit_do_not_create_data(tmp_path):
    assert tsdb.query(tmp_path, target_id=1, metric="ping_ms", limit=5) == []
    assert list(tmp_path.iterdir()) == []
    _seed(tmp_path, {"ping_ms": [(BASE, 1)]})
    assert tsdb.query(tmp_path, target_id=1, metric="ping_ms", limit=0) == []
    assert tsdb.query_latest(tmp_path, target_id=1, metric="ping_ms", count=0) == []


def test_latest_crosses_chunk_and_buffer_boundaries_without_duplicates(tmp_path):
    rows = [(BASE + timedelta(seconds=i), i) for i in range(1200)]
    _seed(tmp_path, {"ping_ms": rows})
    with open_store(tmp_path / "target-1.db") as store:
        result = store.flush(before=int(rows[900][0].timestamp() * 1_000_000))
        assert result.points_flushed == 900
        assert result.chunks_written > 0
    assert [(p.ts, p.value) for p in tsdb.query_latest(tmp_path, target_id=1, metric="ping_ms", count=400)] == rows[
        -400:
    ]


def test_inclusive_range_keeps_exact_microseconds_and_timezone_offsets(tmp_path):
    points = [(BASE + timedelta(microseconds=i), i) for i in range(3)]
    _seed(tmp_path, {"ping_ms": points})
    edge = points[1][0]
    assert [(p.ts, p.value) for p in tsdb.query(tmp_path, target_id=1, metric="ping_ms", since=edge, until=edge)] == [
        points[1]
    ]
    assert (
        tsdb.query(tmp_path, target_id=1, metric="ping_ms", since=points[2][0], until=points[2][0])[-1].ts
        == points[2][0]
    )


def test_concurrent_append_and_housekeeping_keep_queries_consistent(tmp_path):
    now = datetime.now(UTC).replace(microsecond=0)
    rows = [(now - timedelta(seconds=400 - i), i) for i in range(200)]
    _seed(tmp_path, {"ping_ms": rows})
    stop = threading.Event()

    def writer():
        try:
            for i in range(200, 400):
                if stop.is_set():
                    break
                assert tsdb.append_points(
                    tmp_path,
                    target_id=1,
                    points=[("ping_ms", i)],
                    retention_days=30,
                    at=now + timedelta(seconds=i),
                    lock_lost=lambda: False,
                )
                if i % 50 == 0:
                    assert tsdb.housekeep_target(tmp_path, 1, 30).complete
        finally:
            stop.set()

    def reader():
        while not stop.is_set():
            points = tsdb.query(tmp_path, target_id=1, metric="ping_ms", limit=50, latest=True)
            stamps = [point.ts for point in points]
            assert stamps == sorted(set(stamps)) and len(points) <= 50

    with ThreadPoolExecutor(max_workers=2) as pool:
        written = pool.submit(writer)
        read = pool.submit(reader)
        try:
            written.result(timeout=30)
        finally:
            stop.set()
            read.result(timeout=10)
    assert len(tsdb.query(tmp_path, target_id=1, metric="ping_ms", limit=1000)) == 400


def _cycles(root, samples, *, skew_seconds=0, start=None):
    start = start or datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    _seed(
        root,
        {
            metric: [
                (start + timedelta(seconds=30 * cycle + offset * skew_seconds), value)
                for cycle, value in enumerate(values)
            ]
            for offset, (metric, values) in enumerate(samples.items())
        },
    )
    return start


def test_availability_is_down_when_any_enabled_metric_is_down(tmp_path):
    _cycles(tmp_path, {"http_up": [1, 1, 1, 1], "ping_up": [0, 0, 0, 0]})
    assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up", "ping_up")) == (0, 4)
    assert tsdb.count_binary_points(tmp_path, target_id=1, metric="http_up") == (4, 4)


def test_availability_counts_a_cycle_once_and_needs_every_metric_up(tmp_path):
    _cycles(tmp_path, {"http_up": [1, 1, 0, 1], "ping_up": [1, 0, 1, 1], "tcp_up": [1, 1, 1, 1]})
    assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up", "ping_up", "tcp_up")) == (2, 4)


def test_availability_ignores_metrics_without_points_in_a_cycle(tmp_path):
    _cycles(tmp_path, {"http_up": [1, 1, 1], "ping_up": [1]})
    assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up", "ping_up", "tcp_up")) == (3, 3)


def test_availability_without_any_series_is_empty(tmp_path):
    assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up", "ping_up")) == (0, 0)


def test_availability_ignores_checks_that_are_no_longer_enabled(tmp_path):
    _cycles(tmp_path, {"http_up": [1, 1, 1], "ping_up": [0, 0, 0]})
    assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up",)) == (3, 3)


@pytest.mark.parametrize(("skew_seconds", "expected"), [(0, (1, 2)), (1.9, (1, 2)), (3, (3, 4))])
def test_cycle_grouping_has_a_two_second_boundary(tmp_path, skew_seconds, expected):
    _cycles(tmp_path, {"http_up": [1, 1], "ping_up": [0, 1]}, skew_seconds=skew_seconds)
    assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up", "ping_up")) == expected


def test_a_check_enabled_later_does_not_count_against_earlier_cycles(tmp_path):
    start = _cycles(tmp_path, {"http_up": [1, 1, 1, 1]})
    _seed(tmp_path, {"ping_up": [(start + timedelta(seconds=30 * cycle), 0) for cycle in (2, 3)]})
    assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up", "ping_up")) == (2, 4)


def test_a_window_edge_between_two_cycles_never_splits_a_cycle(tmp_path):
    start = _cycles(tmp_path, {"http_up": [1, 1, 1], "ping_up": [1, 0, 1]})
    since = start + timedelta(seconds=30)
    assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up", "ping_up"), since=since) == (1, 2)
    assert tsdb.count_availability(
        tmp_path, target_id=1, metrics=("http_up", "ping_up"), since=since + timedelta(seconds=1)
    ) == (1, 1)


def test_cycles_are_unchanged_by_native_housekeeping(tmp_path):
    _cycles(tmp_path, {"http_up": [1, 1, 0, 1], "ping_up": [1, 0, 0, 1]}, start=datetime.now(UTC) - timedelta(days=5))
    assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up", "ping_up")) == (2, 4)
    assert tsdb.housekeep_target(tmp_path, 1, 30).complete
    assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up", "ping_up")) == (2, 4)


def test_availability_counts_the_entire_large_series_not_a_query_limit(tmp_path):
    cycles = 60_000
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=2)
    _seed(
        tmp_path,
        {
            metric: [(start + timedelta(seconds=i), int(i % 10 != 0 or metric == "http_up")) for i in range(cycles)]
            for metric in ("http_up", "ping_up")
        },
    )
    assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up", "ping_up")) == (
        cycles - cycles // 10,
        cycles,
    )
