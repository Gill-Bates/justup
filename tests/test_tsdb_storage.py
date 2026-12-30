#!/usr/bin/env python3
#
# tests/test_tsdb_storage.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Native store durability, atomic cycles, verified snapshots and fail-closed corruption."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest
from gillbates_tsdb_sqlite import DatabaseCorruptError, StoreBusyError, StoreOptions, open_store

from app.db import tsdb

NOW = datetime(2026, 6, 10, 15, 30, tzinfo=UTC)


def _batch(root, *, at=NOW, lock_lost=None, points=None):
    return tsdb.append_points(
        root,
        target_id=1,
        points=points or [("http_up", 1), ("http_ms", 12.5), ("http_status", 200)],
        retention_days=30,
        at=at,
        lock_lost=lock_lost if lock_lost is not None else lambda: False,
    )


def test_every_metric_of_a_cycle_is_durable_in_one_flat_database(tmp_path):
    assert _batch(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["target-1.db"]
    with open_store(tmp_path / "target-1.db", read_only=True) as store:
        assert sorted(s.name for s in store.list_series()) == ["http_ms", "http_status", "http_up"]
        assert store.stats().buffer_points == 3
        assert store.verify().ok
    assert [(p.ts, p.value) for p in tsdb.query(tmp_path, target_id=1, metric="http_ms")] == [(NOW, 12.5)]


def test_lost_lock_rolls_back_the_whole_cycle_and_preserves_existing_data(tmp_path):
    assert _batch(tmp_path, at=NOW - timedelta(minutes=1), points=[("http_up", 0)])
    calls = 0

    def lost():
        nonlocal calls
        calls += 1
        return calls > 2

    assert _batch(tmp_path, lock_lost=lost) is False
    assert tsdb.list_metrics(tmp_path, 1) == ["http_up"]
    assert [(p.ts, p.value) for p in tsdb.query(tmp_path, target_id=1, metric="http_up")] == [
        (NOW - timedelta(minutes=1), 0)
    ]
    assert _batch(tmp_path)
    assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up",)) == (1, 2)


def test_invalid_later_metric_cannot_publish_a_prefix(tmp_path):
    assert _batch(tmp_path, at=NOW - timedelta(minutes=1), points=[("http_up", 0)])
    assert _batch(tmp_path, points=[("http_up", 1), ("http_ms", float("nan"))]) is False
    assert tsdb.list_metrics(tmp_path, 1) == ["http_up"]
    assert [p.value for p in tsdb.query(tmp_path, target_id=1, metric="http_up")] == [0]


def test_store_open_failure_returns_false_and_next_call_recovers(tmp_path):
    with mock.patch.object(tsdb, "open_store", side_effect=OSError("disk full")):
        assert _batch(tmp_path) is False
    assert list(tmp_path.iterdir()) == []
    assert _batch(tmp_path)
    assert tsdb.count_binary_points(tmp_path, target_id=1, metric="http_up") == (1, 1)


def test_native_housekeeping_keeps_queries_identical_and_reports_flush_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(tsdb, "utcnow", lambda: NOW)
    with open_store(
        tmp_path / "target-1.db", options=StoreOptions(rollup_widths_us=(300_000_000, 3_600_000_000))
    ) as store:
        store.write(
            store.series("ping_ms").series_id,
            [(int((NOW - timedelta(days=5, seconds=i)).timestamp() * 1_000_000), float(i)) for i in range(1200)],
        )
    before = tsdb.query(tmp_path, target_id=1, metric="ping_ms", limit=2000)
    result = tsdb.housekeep_target(tmp_path, 1, 30)
    assert result.complete and not result.skipped and result.errors == 0
    assert result.points_flushed == 1200 and result.chunks_written > 0
    assert tsdb.query(tmp_path, target_id=1, metric="ping_ms", limit=2000) == before
    assert tsdb.query_latest(tmp_path, target_id=1, metric="ping_ms", count=7) == before[-7:]
    again = tsdb.housekeep_target(tmp_path, 1, 30)
    assert again.complete and again.points_flushed == 0


def test_housekeeping_failure_keeps_data_and_successful_retry_converges(tmp_path, monkeypatch):
    monkeypatch.setattr(tsdb, "utcnow", lambda: NOW)
    assert _batch(tmp_path, at=NOW - timedelta(days=5))
    before = tsdb.query(tmp_path, target_id=1, metric="http_ms")
    with mock.patch.object(tsdb, "open_store", side_effect=OSError("busy")):
        result = tsdb.housekeep_target(tmp_path, 1, 30)
    assert not result.complete and result.errors > 0
    assert tsdb.query(tmp_path, target_id=1, metric="http_ms") == before
    assert tsdb.housekeep_target(tmp_path, 1, 30).complete


def test_stop_requested_before_housekeeping_keeps_data_and_reports_pending(tmp_path):
    assert _batch(tmp_path)
    result = tsdb.housekeep_target(tmp_path, 1, 30, should_stop=lambda: True)
    assert not result.complete and result.errors == 0 and result.points_flushed == 0
    assert [p.value for p in tsdb.query(tmp_path, target_id=1, metric="http_ms")] == [12.5]


def test_status_distributions_and_chart_buckets_survive_native_flushing(tmp_path, monkeypatch):
    monkeypatch.setattr(tsdb, "utcnow", lambda: NOW)
    start = NOW - timedelta(days=5)
    for i, (latency, status) in enumerate(((10, 200), (20, 200), (90, 503), (40, 404), (50, 200))):
        assert _batch(tmp_path, at=start + timedelta(minutes=i), points=[("http_ms", latency), ("http_status", status)])

    def display(metric):
        return tsdb.query_display_series(
            tmp_path, target_id=1, metric=metric, since=start, until=start + timedelta(minutes=5), bucket_seconds=300
        )

    before = {metric: display(metric) for metric in ("http_ms", "http_status")}
    assert [p["value"] for p in before["http_ms"]["points"]] == [40]
    assert before["http_status"]["status_counts"] == {"200": 3, "404": 1, "503": 1}
    assert before["http_status"]["raw_status_only"] is False
    assert tsdb.housekeep_target(tmp_path, 1, 365).complete
    assert {metric: display(metric) for metric in before} == before


def test_cycle_reader_never_observes_a_half_published_native_batch(tmp_path):
    import threading

    assert _batch(tmp_path, at=NOW - timedelta(minutes=1), points=[("http_up", 1), ("ping_up", 1)])
    real_open = tsdb.open_store
    paused, release = threading.Event(), threading.Event()
    outcomes = []

    def opened(*args, **kwargs):
        real = real_open(*args, **kwargs)
        if kwargs.get("read_only"):
            return real
        proxy = mock.MagicMock(wraps=real)
        proxy.__enter__.return_value = proxy
        proxy.__exit__.side_effect = real.__exit__

        def write_many(batch):
            items = list(batch.items())
            real.write(*items[0])
            paused.set()
            assert release.wait(5), "waiting for the reader to inspect an uncommitted cycle"
            return real.write_many(dict(items[1:]))

        proxy.write_many.side_effect = write_many
        return proxy

    def writer():
        outcomes.append(_batch(tmp_path, points=[("http_up", 1), ("ping_up", 0)]))

    thread = threading.Thread(target=writer)
    with mock.patch.object(tsdb, "open_store", side_effect=opened):
        thread.start()
        try:
            assert paused.wait(5), "waiting for the first native write inside a savepoint"
            assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up", "ping_up")) == (1, 1)
        finally:
            release.set()
            thread.join(10)
    assert not thread.is_alive() and outcomes == [True]
    assert tsdb.count_availability(tmp_path, target_id=1, metrics=("http_up", "ping_up")) == (1, 2)


def test_snapshot_is_a_verified_independent_backup_of_buffer_and_chunks(tmp_path):
    root = tmp_path / "metrics"
    root.mkdir(mode=0o700)
    assert _batch(root, at=NOW - timedelta(days=5))
    with open_store(root / "target-1.db") as store:
        assert store.flush(before=int(NOW.timestamp() * 1_000_000)).chunks_written > 0
    assert _batch(root)
    before = {metric: tsdb.query(root, target_id=1, metric=metric) for metric in tsdb.list_metrics(root, 1)}
    destination = tmp_path / "snapshot"
    assert tsdb.snapshot_tsdb(root, destination) == 1
    assert sorted(p.name for p in destination.iterdir()) == ["target-1.db"]
    with open_store(destination / "target-1.db") as store:
        assert store.verify().ok
    assert {metric: tsdb.query(destination, target_id=1, metric=metric) for metric in before} == before
    assert _batch(root, at=NOW + timedelta(minutes=1))
    assert len(tsdb.query(root, target_id=1, metric="http_ms")) == 3
    assert tsdb.query(destination, target_id=1, metric="http_ms") == before["http_ms"]


def test_store_and_snapshot_directories_stay_private_under_a_group_writable_umask(tmp_path):
    root, destination = tmp_path / "metrics", tmp_path / "snapshot"
    previous = os.umask(0o002)
    try:
        tsdb.init_tsdb(root)
        assert _batch(root)
        assert tsdb.snapshot_tsdb(root, destination) == 1
    finally:
        os.umask(previous)
    assert [path.stat().st_mode & 0o777 for path in (root, destination)] == [0o700, 0o700]


def test_snapshot_failure_is_visible_and_preserves_source_data(tmp_path):
    root = tmp_path / "metrics"
    root.mkdir(mode=0o700)
    assert _batch(root)
    before = tsdb.query(root, target_id=1, metric="http_ms")
    with (
        mock.patch.object(tsdb, "open_store", side_effect=OSError("backup failed")),
        pytest.raises(OSError, match="backup failed"),
    ):
        tsdb.snapshot_tsdb(root, tmp_path / "snapshot")
    assert tsdb.query(root, target_id=1, metric="http_ms") == before


def test_corrupt_store_fails_closed_without_replacing_the_file(tmp_path):
    path = tmp_path / "target-1.db"
    damaged = b"not an SQLite database\x00"
    path.write_bytes(damaged)
    path.chmod(0o600)
    with pytest.raises(DatabaseCorruptError):
        tsdb.query(tmp_path, target_id=1, metric="http_ms")
    assert _batch(tmp_path) is False
    result = tsdb.housekeep_target(tmp_path, 1, 30)
    assert not result.complete and result.errors > 0
    assert path.read_bytes() == damaged


def test_insecure_store_symlink_never_modifies_its_external_database(tmp_path):
    root = tmp_path / "external"
    root.mkdir(mode=0o700)
    assert _batch(root)
    metrics = tmp_path / "metrics"
    metrics.mkdir(mode=0o700)
    (metrics / "target-1.db").symlink_to(root / "target-1.db")
    assert _batch(metrics, at=NOW + timedelta(minutes=1)) is False
    assert [(p.ts, p.value) for p in tsdb.query(root, target_id=1, metric="http_ms")] == [(NOW, 12.5)]


def test_deleted_target_housekeeping_is_a_noop_and_does_not_recreate_store(tmp_path):
    assert _batch(tmp_path)
    assert tsdb.delete_target(tmp_path, 1)
    assert tsdb.delete_target(tmp_path, 1)
    result = tsdb.housekeep_target(tmp_path, 1, 30)
    assert result.complete and result.rollups == {} and result.points_flushed == 0
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("operation", ["query", "windows", "display", "list", "write", "housekeep", "snapshot"])
def test_removal_refuses_to_unlink_while_a_native_file_user_is_running(tmp_path, monkeypatch, operation):
    assert _batch(tmp_path)
    entered, release = threading.Event(), threading.Event()
    native_open = tsdb.open_store
    native_drain = tsdb.drain_tsdb

    def opened(*args, **kwargs):
        store = native_open(*args, **kwargs)
        entered.set()
        if not release.wait(5):
            store.close()
            raise TimeoutError("file user was not released")
        return store

    calls = {
        "query": lambda: tsdb.query(tmp_path, target_id=1, metric="http_up"),
        "windows": lambda: tsdb.count_binary_points(tmp_path, target_id=1, metric="http_up"),
        "display": lambda: tsdb.query_display_series(
            tmp_path, target_id=1, metric="http_up", since=NOW, until=NOW, bucket_seconds=300
        ),
        "list": lambda: tsdb.list_metrics(tmp_path, 1),
        "write": lambda: _batch(tmp_path, at=NOW + timedelta(minutes=1)),
        "housekeep": lambda: tsdb.housekeep_target(tmp_path, 1),
        "snapshot": lambda: tsdb.snapshot_tsdb(tmp_path, tmp_path / "snapshot"),
    }
    monkeypatch.setattr(tsdb, "open_store", opened)
    monkeypatch.setattr(tsdb, "drain_tsdb", lambda root: native_drain(root, timeout=0))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(calls[operation])
        try:
            assert entered.wait(5), "native file user did not open its store"
            assert not tsdb.delete_target(tmp_path, 1)
            assert (tmp_path / "target-1.db").is_file()
        finally:
            release.set()
        future.result(timeout=5)
    assert tsdb.delete_target(tmp_path, 1)
    assert tsdb.query(tmp_path, target_id=1, metric="http_up") == []


def test_removal_waits_for_close_and_refuses_new_users_until_finished(tmp_path, monkeypatch):
    assert _batch(tmp_path)
    entered, release, waiting = threading.Event(), threading.Event(), threading.Event()

    class ObservedCondition(threading.Condition):
        def wait(self, timeout=None):
            waiting.set()
            return super().wait(timeout)

    monkeypatch.setattr(tsdb, "_FILE_USERS", ObservedCondition())

    def reader():
        with tsdb.file_user(tmp_path), open_store(tmp_path / "target-1.db", read_only=True) as store:
            entered.set()
            assert release.wait(5), "reader was not released"
            return store.verify().ok

    with ThreadPoolExecutor(max_workers=2) as pool:
        read = pool.submit(reader)
        removal = None
        try:
            assert entered.wait(5), "reader did not enter"
            removal = pool.submit(tsdb.delete_target, tmp_path, 1)
            assert waiting.wait(5), "removal did not start draining"
            assert not removal.done()
            assert (tmp_path / "target-1.db").is_file()
            assert not _batch(tmp_path)
            with pytest.raises(StoreBusyError):
                tsdb.query(tmp_path, target_id=1, metric="http_up")
        finally:
            release.set()
        assert read.result(timeout=5)
        assert removal is not None and removal.result(timeout=5)
    assert tsdb.query(tmp_path, target_id=1, metric="http_up") == []


def test_owned_drain_refuses_reopening_and_releases_after_failure(tmp_path):
    assert _batch(tmp_path)
    with pytest.raises(OSError, match="metadata commit failed"), tsdb.drain_tsdb(tmp_path) as drained:
        assert drained
        assert not _batch(tmp_path)
        with pytest.raises(StoreBusyError):
            tsdb.query(tmp_path, target_id=1, metric="http_up")
        assert tsdb.housekeep_target(tmp_path, 1).skipped
        with pytest.raises(StoreBusyError):
            tsdb.snapshot_tsdb(tmp_path, tmp_path / "snapshot")
        assert not tsdb.delete_target(tmp_path, 1)
        assert not tsdb.purge_tsdb(tmp_path)
        assert tsdb.delete_target(tmp_path, 1, drained=True)
        raise OSError("metadata commit failed")
    assert _batch(tmp_path)
    assert [p.value for p in tsdb.query(tmp_path, target_id=1, metric="http_up")] == [1]


def test_removal_rejects_stale_check_and_accepts_fresh_next_check(tmp_path):
    assert _batch(tmp_path)
    generation = tsdb.storage_generation()
    assert tsdb.delete_target(tmp_path, 1)
    assert not tsdb.append_points(
        tmp_path,
        target_id=1,
        points=[("http_up", 1)],
        retention_days=30,
        at=NOW,
        lock_lost=lambda: False,
        expected_generation=generation,
    )
    assert list(tmp_path.iterdir()) == []
    assert tsdb.append_points(
        tmp_path,
        target_id=1,
        points=[("http_up", 1)],
        retention_days=30,
        at=NOW,
        lock_lost=lambda: False,
        expected_generation=tsdb.storage_generation(),
    )
    assert [p.value for p in tsdb.query(tmp_path, target_id=1, metric="http_up")] == [1]


def test_claiming_a_drain_cannot_bypass_the_file_user_fence(tmp_path):
    assert _batch(tmp_path)
    with pytest.raises(RuntimeError, match="owned, fully drained"):
        tsdb.delete_target(tmp_path, 1, drained=True)
    assert [p.value for p in tsdb.query(tmp_path, target_id=1, metric="http_up")] == [1]


def test_purge_refuses_live_users_and_releases_its_fence_after_timeout(tmp_path, monkeypatch):
    assert _batch(tmp_path)
    entered, release = threading.Event(), threading.Event()
    native_open = tsdb.open_store
    native_drain = tsdb.drain_tsdb

    def opened(*args, **kwargs):
        store = native_open(*args, **kwargs)
        entered.set()
        if not release.wait(5):
            store.close()
            raise TimeoutError("reader was not released")
        return store

    monkeypatch.setattr(tsdb, "open_store", opened)
    monkeypatch.setattr(tsdb, "drain_tsdb", lambda root: native_drain(root, timeout=0))
    with ThreadPoolExecutor(max_workers=1) as pool:
        reader = pool.submit(tsdb.query, tmp_path, target_id=1, metric="http_up")
        try:
            assert entered.wait(5), "reader did not open the store"
            assert not tsdb.purge_tsdb(tmp_path)
            assert (tmp_path / "target-1.db").is_file()
        finally:
            release.set()
        assert [p.value for p in reader.result(timeout=5)] == [1]
    assert tsdb.purge_tsdb(tmp_path)
    assert list(tmp_path.iterdir()) == []
