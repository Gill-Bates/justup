#!/usr/bin/env python3
#
# app/db/tsdb.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Monitoring-domain adapter for the native SQLite time-series store."""

from __future__ import annotations

import heapq
import itertools
import logging
import math
import re
import shutil
import sqlite3
import statistics
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gillbates_sqlite_toolkit import SqliteToolkitError
from gillbates_tsdb_sqlite import (
    TS_MAX,
    VALUE_ABS_MAX,
    InvalidPointError,
    Reducer,
    RetentionPolicy,
    SeriesNotFoundError,
    StoreBusyError,
    StoreOptions,
    TsdbError,
    TsdbStore,
    open_store,
)

from ..utils.availability_rules import (
    MIN_DOWNTIME_SECONDS,
    Outage,
    gap_threshold_seconds,
    is_gap,
    measured_outages,
    merge_outages,
    series_interval_seconds,
)
from ..utils.availability_series import AvailabilityBuilder, AvailabilitySeries
from ..utils.time import elapsed_seconds, ensure_utc, utcnow
from ..utils.uptime_metric import combine_availability

_log = logging.getLogger(__name__)
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 3650
DEFAULT_RETENTION_DAYS = 365
ROLLUP_CONFIG = {"raw": (None, 30), "5m": (300, 180), "1h": (3600, MAX_RETENTION_DAYS)}
BINARY_METRICS = {"ping_up", "http_up", "tcp_up", "udp_up"}
NON_RESAMPLE_METRICS = {"http_status"}
_PORT_UP_RE = re.compile(r"^(?:tcp|udp)_up_([0-9]{1,5})$")
_UDP_UNKNOWN_RE = re.compile(r"^udp_unknown_([0-9]{1,5})$")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)
_DAY_US = 86_400_000_000
_OPTIONS = StoreOptions(chunk_window_us=3_600_000_000, rollup_widths_us=(300_000_000, 3_600_000_000))
_Window = tuple[str, datetime | None, datetime | None, int | None]
_FILE_USERS = threading.Condition()
_INFLIGHT: dict[Path, int] = {}
_DRAINING: dict[Path, int] = {}
_GENERATION = 0


def storage_generation() -> int:
    """Return the process-local revision used to reject checks started before a removal."""
    with _FILE_USERS:
        return _GENERATION


@contextmanager
def file_user(tsdb_dir: Path, expected_generation: int | None = None) -> Iterator[None]:
    """Register a native file user's full open-to-close lifetime, rejecting drains and stale work."""
    root = tsdb_dir.resolve()
    with _FILE_USERS:
        if root in _DRAINING:
            raise StoreBusyError("TSDB files are being removed")
        if expected_generation is not None and expected_generation != _GENERATION:
            raise StoreBusyError("TSDB work belongs to a previous storage generation")
        _INFLIGHT[root] = _INFLIGHT.get(root, 0) + 1
    try:
        yield
    finally:
        with _FILE_USERS:
            remaining = _INFLIGHT[root] - 1
            if remaining:
                _INFLIGHT[root] = remaining
            else:
                del _INFLIGHT[root]
                _FILE_USERS.notify_all()


@contextmanager
def drain_tsdb(tsdb_dir: Path, *, timeout: float = 30.0) -> Iterator[bool]:
    """Refuse new file users and drain existing ones; keep the fence through the caller's commit.

    The fence is process-local and directory-wide. Do not enter it from a file-user scope.
    A timeout or competing drain yields False without removing files or retaining a fence.
    """
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("TSDB drain timeout must be finite and nonnegative")
    root = tsdb_dir.resolve()
    deadline = time.monotonic() + timeout
    with _FILE_USERS:
        acquired = root not in _DRAINING
        if acquired:
            _DRAINING[root] = threading.get_ident()
    if not acquired:
        yield False
        return
    try:
        with _FILE_USERS:
            while _INFLIGHT.get(root, 0):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                _FILE_USERS.wait(remaining)
            drained = not _INFLIGHT.get(root, 0)
        yield drained
    finally:
        with _FILE_USERS:
            del _DRAINING[root]
            _FILE_USERS.notify_all()


def _invalidate_storage(tsdb_dir: Path) -> None:
    global _GENERATION
    root = tsdb_dir.resolve()
    with _FILE_USERS:
        if _DRAINING.get(root) != threading.get_ident() or _INFLIGHT.get(root, 0):
            raise RuntimeError("Removing TSDB files requires an owned, fully drained fence")
        _GENERATION += 1


@dataclass(frozen=True)
class MetricPoint:
    ts: datetime
    value: float


@dataclass
class HousekeepingResult:
    """Incomplete work is resumable; errors and skipped busy/stop runs are not success."""

    complete: bool = True
    skipped: bool = False
    errors: int = 0
    points_flushed: int = 0
    chunks_written: int = 0
    rollups: dict[str, int] = field(default_factory=dict)


def is_binary_metric(base: str) -> bool:
    if base in BINARY_METRICS:
        return True
    match = _PORT_UP_RE.fullmatch(base)
    return match is not None and 1 <= int(match.group(1)) <= 65535


def is_flag_metric(base: str) -> bool:
    match = _UDP_UNKNOWN_RE.fullmatch(base)
    return match is not None and 1 <= int(match.group(1)) <= 65535


def _db_path(tsdb_dir: Path, target_id: int) -> Path:
    if isinstance(target_id, bool) or not isinstance(target_id, int) or target_id <= 0:
        raise ValueError("target_id must be a positive integer")
    return tsdb_dir / f"target-{target_id}.db"


def _metric_name(metric: str) -> str:
    if not isinstance(metric, str) or "@" in metric:
        raise ValueError("metric must be a base series name, without a resolution alias")
    return metric


def _exists(path: Path) -> bool:
    try:
        path.stat()
    except FileNotFoundError:
        return False
    return True


def _to_us(at: datetime) -> int:
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("Naive timestamp is not allowed in TSDB")
    stamp = (ensure_utc(at) - _EPOCH) // _MICROSECOND
    if not 0 <= stamp <= TS_MAX:
        raise ValueError("Timestamp is outside the native TSDB range")
    return stamp


def _from_us(stamp: int) -> datetime:
    return _EPOCH + stamp * _MICROSECOND


def _bounds(since: datetime | None, until: datetime | None) -> tuple[int, int]:
    start = 0 if since is None else _to_us(since)
    end = TS_MAX + 1 if until is None else _to_us(until) + 1
    if start >= end:
        raise ValueError("since must be at or before until")
    return start, end


def _validate_retention(retention_days: int) -> int:
    return max(MIN_RETENTION_DAYS, min(int(retention_days), MAX_RETENTION_DAYS))


def _effective_retention_days(resolution: str, target_retention_days: int) -> int:
    return min(ROLLUP_CONFIG[resolution][1], _validate_retention(target_retention_days))


def _retention_policy(retention_days: int) -> RetentionPolicy:
    return RetentionPolicy(
        raw_max_age_us=_effective_retention_days("raw", retention_days) * _DAY_US,
        rollup_max_age_us=tuple(
            (seconds * 1_000_000, _effective_retention_days(name, retention_days) * _DAY_US)
            for name, (seconds, _days) in ROLLUP_CONFIG.items()
            if seconds is not None
        ),
    )


def init_tsdb(tsdb_dir: Path) -> None:
    # The SQLite toolkit rejects group-writable directories, which a umask of 0002 would create.
    tsdb_dir.mkdir(mode=0o700, parents=True, exist_ok=True)


def _rmtree_report(path: Path) -> bool:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        if _exists(path):
            _log.warning("TSDB removal incomplete, data remains in %s", path)
            return False
    except OSError as exc:
        _log.warning("TSDB removal of %s failed: %s", path, exc)
        return False
    if _exists(path):
        _log.warning("TSDB removal incomplete, data remains in %s", path)
        return False
    return True


def purge_tsdb(tsdb_dir: Path) -> bool:
    """Drain native file users before removing and recreating the store directory."""
    try:
        with drain_tsdb(tsdb_dir) as drained:
            if not drained:
                return False
            _invalidate_storage(tsdb_dir)
            if _exists(tsdb_dir) and not _rmtree_report(tsdb_dir):
                return False
            init_tsdb(tsdb_dir)
    except OSError as exc:
        _log.warning("TSDB directory recreation failed: %s", exc)
        return False
    return True


def target_files(tsdb_dir: Path) -> dict[int, Path]:
    """Map target id to its store file."""
    if not _exists(tsdb_dir):
        return {}
    matches = ((re.fullmatch(r"target-([1-9][0-9]*)\.db", path.name), path) for path in tsdb_dir.iterdir())
    return {int(match[1]): path for match, path in matches if match}


def has_samples(path: Path, *, since: datetime | None = None, until: datetime | None = None) -> bool | None:
    """Whether a store file holds a sample in the window; None if it cannot be read."""
    start, end = _bounds(since, until)
    try:
        with open_store(path, options=_OPTIONS, read_only=True, create=False) as store:
            return any(store.read(series.series_id, start, end, limit=1) for series in store.list_series())
    except (TsdbError, SqliteToolkitError, sqlite3.Error, OSError) as exc:
        _log.warning("Metrics file %s cannot be read: %s", path.name, exc)
        return None


def delete_target(tsdb_dir: Path, target_id: int, *, drained: bool = False) -> bool:
    """Remove a target's store; drained=True requires the caller to hold drain_tsdb."""
    if not drained:
        with drain_tsdb(tsdb_dir) as ready:
            return ready and delete_target(tsdb_dir, target_id, drained=True)
    path = _db_path(tsdb_dir, target_id)
    _invalidate_storage(tsdb_dir)
    files = tuple(Path(f"{path}{suffix}") for suffix in ("-wal", "-shm", "-journal", ""))
    try:
        for file in files:
            file.unlink(missing_ok=True)
        return not any(_exists(file) for file in files)
    except OSError as exc:
        _log.warning("TSDB removal of target %s failed: %s", target_id, exc)
        return False


class DamagedMetricsError(Exception):
    """A target's metrics file or its copy is damaged."""

    def __init__(self, target_id: int) -> None:
        super().__init__(f"metrics of target {target_id} are damaged")
        self.target_id = target_id


def snapshot_tsdb(
    tsdb_dir: Path, dest: Path, *, max_age_days: int | None = None, target_ids: Collection[int] | None = None
) -> int:
    """Back up the target stores (all, or ``target_ids``) and verify every copy; failures propagate."""
    with file_user(tsdb_dir):
        return _snapshot_tsdb(tsdb_dir, dest, max_age_days=max_age_days, target_ids=target_ids)


def _snapshot_tsdb(tsdb_dir: Path, dest: Path, *, max_age_days: int | None, target_ids: Collection[int] | None) -> int:
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    copied = 0
    if not _exists(tsdb_dir):
        return copied
    retention = None
    if max_age_days is not None:
        if max_age_days <= 0:
            raise ValueError("max_age_days must be positive")
        age_us = max_age_days * _DAY_US
        retention = RetentionPolicy(
            raw_max_age_us=age_us,
            rollup_max_age_us=tuple((width, age_us) for width in _OPTIONS.rollup_widths_us),
        )
    for target_id, source in sorted(target_files(tsdb_dir).items()):
        if target_ids is not None and target_id not in target_ids:
            continue
        destination = dest / source.name
        try:
            with open_store(source, options=_OPTIONS, read_only=True, create=False) as store:
                if retention is None:
                    store.backup(destination)
                else:
                    store.backup(destination, retention=retention)
            # Native backups use DELETE mode; reopening the new copy makes it readable by WAL-only stores.
            # The native backup checks SQLite pages only; verify() also decodes every chunk.
            with open_store(destination, options=_OPTIONS, create=False) as store:
                report = store.verify()
        except StoreBusyError:
            raise
        except (TsdbError, SqliteToolkitError, sqlite3.Error) as exc:
            raise DamagedMetricsError(target_id) from exc
        if not report.ok:
            raise DamagedMetricsError(target_id)
        copied += 1
    return copied


class _CheckLockLostError(Exception):
    pass


def append_point(
    tsdb_dir: Path,
    *,
    target_id: int,
    metric: str,
    value: Any,
    retention_days: int,
    at: datetime | None = None,
) -> bool:
    return append_points(
        tsdb_dir,
        target_id=target_id,
        points=((metric, value),),
        retention_days=retention_days,
        at=utcnow() if at is None else at,
        lock_lost=lambda: False,
    )


def append_points(
    tsdb_dir: Path,
    *,
    target_id: int,
    points: Sequence[tuple[str, Any]],
    retention_days: int,
    at: datetime,
    lock_lost: Callable[[], bool],
    expected_generation: int | None = None,
) -> bool:
    """Commit series creation and a whole check together, or return False without partial points."""
    path = _db_path(tsdb_dir, target_id)
    stamp = _to_us(at)
    _validate_retention(retention_days)
    if lock_lost():
        return False
    try:
        entries = []
        if len(points) > _OPTIONS.max_batch_points:
            raise InvalidPointError("Check contains too many metric points")
        for metric, value in points:
            name = _metric_name(metric)
            if not isinstance(value, int | float):
                raise InvalidPointError("Metric values must be numeric")
            number = float(value)
            if not math.isfinite(number) or abs(number) > VALUE_ABS_MAX:
                raise InvalidPointError("Metric values must be finite and within the native range")
            entries.append((name, number))
        with file_user(tsdb_dir, expected_generation):
            if not entries:
                return not lock_lost()
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with open_store(path, options=_OPTIONS) as store, store.savepoint():
                if lock_lost():
                    raise _CheckLockLostError
                batch: dict[int, list[tuple[int, float]]] = {}
                for name, number in entries:
                    sid = store.series(name).series_id
                    batch.setdefault(sid, []).append((stamp, number))
                store.write_many(batch)
                if lock_lost():
                    raise _CheckLockLostError
    except _CheckLockLostError:
        return False
    except (TsdbError, SqliteToolkitError, sqlite3.Error, OSError, OverflowError, ValueError) as exc:
        _log.warning("TSDB check persistence failed for target %s: %s", target_id, exc)
        return False
    return True


def _reducer(metric: str) -> Reducer:
    if is_binary_metric(metric):
        return Reducer.MIN
    if is_flag_metric(metric):
        return Reducer.MAX
    return Reducer.AVG


def _read_points(
    store: TsdbStore,
    metric: str,
    since: datetime | None,
    until: datetime | None,
    *,
    level: int | None = None,
    limit: int | None = None,
) -> list[MetricPoint]:
    name = _metric_name(metric)
    start, end = _bounds(since, until)
    try:
        sid = store.series(name, create=False).series_id
    except SeriesNotFoundError:
        return []
    if level is None:
        return [MetricPoint(_from_us(point.ts), point.value) for point in store.read(sid, start, end, limit=limit)]
    width = level * 1_000_000
    low = -(-start // width) * width
    high = min(-(-end // width) * width, (TS_MAX + 1) // width * width)
    if low >= high:
        return []
    buckets = store.aggregate(sid, low, high, bucket_us=width, reducer=_reducer(name), level=width)
    points = [MetricPoint(_from_us(bucket.start), bucket.value) for bucket in buckets if start <= bucket.start < end]
    return points if limit is None else points[:limit]


def _load_windows(tsdb_dir: Path, target_id: int, windows: Sequence[_Window]) -> list[list[MetricPoint]]:
    path = _db_path(tsdb_dir, target_id)
    for metric, start, end, _level in windows:
        _metric_name(metric)
        _bounds(start, end)
    with file_user(tsdb_dir):
        if not _exists(path):
            return [[] for _window in windows]
        # A read-only savepoint joins all series in one WAL snapshot, without taking the write slot.
        with open_store(path, options=_OPTIONS, read_only=True, create=False) as store, store.savepoint():
            return [_read_points(store, metric, start, end, level=level) for metric, start, end, level in windows]


def query(
    tsdb_dir: Path,
    *,
    target_id: int,
    metric: str,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 1000,
    latest: bool = False,
) -> list[MetricPoint]:
    """Read an inclusive UTC window, oldest first; latest selects its newest N points."""
    path = _db_path(tsdb_dir, target_id)
    _metric_name(metric)
    _bounds(since, until)
    if limit <= 0:
        return []
    with file_user(tsdb_dir):
        if not _exists(path):
            return []
        with open_store(path, options=_OPTIONS, read_only=True, create=False) as store:
            points = _read_points(store, metric, since, until, limit=None if latest else limit)
    return points[-limit:] if latest else points


def query_latest(tsdb_dir: Path, *, target_id: int, metric: str, count: int = 100) -> list[MetricPoint]:
    return query(tsdb_dir, target_id=target_id, metric=metric, limit=count, latest=True)


def query_zero_points(
    tsdb_dir: Path,
    *,
    target_id: int,
    metric: str,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 1000,
) -> list[MetricPoint]:
    if limit <= 0:
        return []
    (points,) = _load_windows(tsdb_dir, target_id, [(metric, since, until, None)])
    return list(deque((point for point in points if point.value == 0), maxlen=limit))


def count_binary_points(
    tsdb_dir: Path,
    *,
    target_id: int,
    metric: str,
    since: datetime | None = None,
    until: datetime | None = None,
) -> tuple[int, int]:
    (points,) = _load_windows(tsdb_dir, target_id, [(metric, since, until, None)])
    measured = [point.value for point in points if point.value in (0, 1)]
    return measured.count(1), len(measured)


def _availability_cycles(
    tsdb_dir: Path,
    target_id: int,
    metrics: Sequence[str],
    since: datetime | None,
    until: datetime | None,
) -> Iterator[tuple[datetime, int]]:
    windows = [(metric, since, until, None) for metric in metrics]
    loaded = _load_windows(tsdb_dir, target_id, windows)

    def events(metric: str, points: list[MetricPoint]) -> Iterator[tuple[datetime, str, int]]:
        for point in points:
            if point.value in (0, 1):
                yield point.ts, metric, int(point.value)

    streams = [events(metric, points) for metric, points in zip(metrics, loaded, strict=True)]
    yield from combine_availability(heapq.merge(*streams, key=lambda event: event[0]))


def count_availability(
    tsdb_dir: Path,
    *,
    target_id: int,
    metrics: Sequence[str],
    since: datetime | None = None,
    until: datetime | None = None,
) -> tuple[int, int]:
    up = total = 0
    for _stamp, value in _availability_cycles(tsdb_dir, target_id, metrics, since, until):
        total += 1
        up += value == 1
    return up, total


def query_availability_cycles(
    tsdb_dir: Path,
    *,
    target_id: int,
    metrics: Sequence[str],
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 500,
) -> list[MetricPoint]:
    if limit <= 0:
        return []
    return list(
        deque(
            (
                MetricPoint(stamp, value)
                for stamp, value in _availability_cycles(tsdb_dir, target_id, metrics, since, until)
            ),
            maxlen=limit,
        )
    )


def query_availability_runs(
    tsdb_dir: Path,
    *,
    target_id: int,
    metrics: Sequence[str],
    interval_seconds: float,
    since: datetime | None = None,
    until: datetime | None = None,
) -> AvailabilitySeries:
    builder = AvailabilityBuilder(interval_seconds)
    for stamp, value in _availability_cycles(tsdb_dir, target_id, metrics, since, until):
        builder.add(stamp, value)
    return builder.build()


def list_metrics(tsdb_dir: Path, target_id: int) -> list[str]:
    path = _db_path(tsdb_dir, target_id)
    with file_user(tsdb_dir):
        if not _exists(path):
            return []
        with open_store(path, options=_OPTIONS, read_only=True, create=False) as store:
            return sorted(info.name for info in store.list_series())


def _aggregate_bucket(base: str, values: list[float]) -> float:
    if is_binary_metric(base):
        return min(values)
    if is_flag_metric(base):
        return max(values)
    return statistics.median(values)


def _bucket_key(stamp: datetime, bucket_seconds: int) -> datetime:
    width = bucket_seconds * 1_000_000
    return _from_us(_to_us(stamp) // width * width)


def _resample_points(
    points: list[MetricPoint], *, metric: str, since: datetime, until: datetime, max_points: int
) -> list[MetricPoint]:
    """Visual sampling only: binary minima and unknown maxima survive each retained bucket."""
    if max_points <= 0 or len(points) <= max_points:
        return points
    if metric in NON_RESAMPLE_METRICS:
        step = len(points) / max_points
        result = [points[int(index * step)] for index in range(max_points)]
        result[0], result[-1] = points[0], points[-1]
        return result
    span = max(1.0, (ensure_utc(until) - ensure_utc(since)).total_seconds())
    seconds = max(1, math.ceil(span / max_points))
    buckets: dict[datetime, list[float]] = {}
    for point in points:
        buckets.setdefault(_bucket_key(point.ts, seconds), []).append(point.value)
    result = [MetricPoint(stamp, _aggregate_bucket(metric, values)) for stamp, values in sorted(buckets.items())]
    if len(result) > max_points:
        step = len(result) / max_points
        result = [result[int(index * step)] for index in range(max_points)]
    return result


def housekeep_target(
    tsdb_dir: Path,
    target_id: int,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    *,
    budget_seconds: float = 3.0,
    should_stop: Callable[[], bool] | None = None,
    max_steps: int = 64,
) -> HousekeepingResult:
    """Flush, downsample then retain; budgets are cooperative between native calls, not a hard deadline."""
    try:
        with file_user(tsdb_dir):
            return _housekeep_target(
                tsdb_dir,
                target_id,
                retention_days,
                budget_seconds=budget_seconds,
                should_stop=should_stop,
                max_steps=max_steps,
            )
    except StoreBusyError:
        return HousekeepingResult(complete=False, skipped=True)


def _housekeep_target(
    tsdb_dir: Path,
    target_id: int,
    retention_days: int,
    *,
    budget_seconds: float,
    should_stop: Callable[[], bool] | None,
    max_steps: int,
) -> HousekeepingResult:
    path = _db_path(tsdb_dir, target_id)
    result = HousekeepingResult()
    try:
        if not _exists(path):
            return result
    except OSError as exc:
        _log.warning("TSDB housekeeping cannot inspect target %s: %s", target_id, exc)
        return HousekeepingResult(complete=False, errors=1)
    if (
        not math.isfinite(budget_seconds)
        or budget_seconds < 0
        or isinstance(max_steps, bool)
        or not isinstance(max_steps, int)
        or max_steps <= 0
    ):
        raise ValueError("Housekeeping budget must be finite and nonnegative; max_steps must be positive")
    policy = _retention_policy(retention_days)
    deadline = time.monotonic() + budget_seconds
    now_us = _to_us(utcnow())

    def stopped() -> bool:
        return time.monotonic() >= deadline or (should_stop is not None and should_stop())

    if stopped():
        result.complete, result.skipped = False, True
        return result
    try:
        with open_store(path, options=_OPTIONS, create=False) as store:
            if stopped():
                result.complete, result.skipped = False, True
                return result
            flushed = store.flush(before=now_us // 3_600_000_000 * 3_600_000_000)
            result.points_flushed = flushed.points_flushed
            result.chunks_written = flushed.chunks_written
            while not stopped():
                sampled = store.downsample(until=now_us, max_steps=max_steps)
                for level in sampled.levels:
                    name = "5m" if level.width_us == 300_000_000 else "1h"
                    result.rollups[name] = result.rollups.get(name, 0) + level.buckets_written
                if sampled.complete:
                    break
            else:
                result.complete = False
                return result
            if stopped():
                result.complete = False
                return result
            retained = store.retention(policy, now=now_us)
            result.complete = not retained.clamped
            if not stopped():
                checkpoint = store.checkpoint()
                result.complete = result.complete and not checkpoint.busy
            else:
                result.complete = False
    except StoreBusyError as exc:
        result.complete, result.skipped = False, True
        _log.warning("TSDB housekeeping busy for target %s: %s", target_id, exc)
    except (TsdbError, SqliteToolkitError, sqlite3.Error, OSError) as exc:
        result.complete = False
        result.errors += 1
        _log.warning("TSDB housekeeping failed for target %s: %s", target_id, exc)
    return result


def _resolution_windows(metric: str, since: datetime, until: datetime) -> list[_Window]:
    now = utcnow()
    raw = now - timedelta(days=ROLLUP_CONFIG["raw"][1])
    five = now - timedelta(days=ROLLUP_CONFIG["5m"][1])
    windows: list[_Window] = [
        (metric, since, min(until, five - _MICROSECOND), 3600),
        (metric, max(since, five), min(until, raw - _MICROSECOND), 300),
        (metric, max(since, raw), until, None),
    ]
    if metric == "http_status":
        windows = windows[-1:]
    return [window for window in windows if window[1] <= window[2]]


def query_auto_resolution(
    tsdb_dir: Path,
    *,
    target_id: int,
    metric: str,
    since: datetime,
    until: datetime | None = None,
    limit: int = 1000,
) -> list[MetricPoint]:
    since = ensure_utc(since)
    until = utcnow() if until is None else ensure_utc(until)
    _bounds(since, until)
    if limit <= 0:
        return []
    windows = _resolution_windows(metric, since, until)
    points = sorted(
        (point for series in _load_windows(tsdb_dir, target_id, windows) for point in series),
        key=lambda point: point.ts,
    )
    return _resample_points(points, metric=metric, since=since, until=until, max_points=limit)


def query_display_series(
    tsdb_dir: Path,
    *,
    target_id: int,
    metric: str,
    since: datetime,
    until: datetime,
    bucket_seconds: int,
) -> dict[str, Any]:
    """Epoch-aligned native p50 raw buckets and AVG gauge rollups, with explicit raw-status coverage."""
    with file_user(tsdb_dir):
        return _query_display_series(
            tsdb_dir, target_id=target_id, metric=metric, since=since, until=until, bucket_seconds=bucket_seconds
        )


def _query_display_series(
    tsdb_dir: Path,
    *,
    target_id: int,
    metric: str,
    since: datetime,
    until: datetime,
    bucket_seconds: int,
) -> dict[str, Any]:
    since, until = ensure_utc(since), ensure_utc(until)
    _bounds(since, until)
    _metric_name(metric)
    if isinstance(bucket_seconds, bool) or not isinstance(bucket_seconds, int) or bucket_seconds <= 0:
        raise ValueError("bucket_seconds must be a positive integer")
    windows = _resolution_windows(metric, since, until)
    path = _db_path(tsdb_dir, target_id)
    status_counts: dict[str, int] = {}
    buckets: dict[int, dict[str, Any]] = {}
    width = bucket_seconds * 1_000_000
    if _exists(path):
        with open_store(path, options=_OPTIONS, read_only=True, create=False) as store, store.savepoint():
            try:
                sid = store.series(metric, create=False).series_id
            except SeriesNotFoundError:
                sid = None
            for _name, start, end, level in windows if sid is not None else ():
                low, high = _bounds(start, end)
                if metric == "http_status":
                    for point in store.read(sid, low, high):
                        code = int(point.value)
                        if point.value != code or (code != 0 and not 100 <= code <= 599):
                            continue
                        key = str(code) if code else "Error"
                        status_counts[key] = status_counts.get(key, 0) + 1
                        index = point.ts // width * width
                        bucket = buckets.setdefault(index, {"codes": [], "code_counts": {}})
                        bucket["codes"].append(point.value)
                        counts = bucket["code_counts"]
                        counts[key] = counts.get(key, 0) + 1
                    continue
                native_level = None if level is None else level * 1_000_000
                native_width = width if native_level is None else native_level
                source_low, source_high = low, high
                if native_level is not None:
                    low = -(-low // native_level) * native_level
                    high = min(-(-high // native_level) * native_level, (TS_MAX + 1) // native_level * native_level)
                    if low >= high:
                        continue
                chosen = _reducer(metric)
                aggregates = store.aggregate(sid, low, high, bucket_us=native_width, reducer=chosen, level=native_level)
                medians = {}
                if level is None and chosen is Reducer.AVG:
                    medians = {
                        bucket.start: bucket.values[0]
                        for bucket in store.bucket_percentiles(sid, low, high, bucket_us=native_width, ps=(50,))
                    }
                minima = maxima = {}
                if level is None:
                    minima = {
                        b.start: b.value for b in store.aggregate(sid, low, high, bucket_us=width, reducer=Reducer.MIN)
                    }
                    maxima = {
                        b.start: b.value for b in store.aggregate(sid, low, high, bucket_us=width, reducer=Reducer.MAX)
                    }
                for bucket in aggregates:
                    if level is not None and not source_low <= bucket.start < source_high:
                        continue
                    index = bucket.start // width * width
                    entry = buckets.setdefault(index, {"parts": [], "count": 0, "rollup": False})
                    entry["parts"].append((medians.get(index, bucket.value), bucket.count))
                    entry["count"] += bucket.count
                    entry["rollup"] = entry["rollup"] or level is not None
                    if index in minima:
                        entry["min"] = min(entry.get("min", minima[index]), minima[index])
                        entry["max"] = max(entry.get("max", maxima[index]), maxima[index])
    points = []
    for index, bucket in sorted(buckets.items()):
        start = max(since, _from_us(index))
        if start > until:
            continue
        end = min(until, _from_us(index) + timedelta(seconds=bucket_seconds))
        if metric == "http_status":
            values = bucket["codes"]
            value = max(values, key=lambda code: (6 if code == 0 else int(code) // 100, code))
            count, rollup = len(values), False
            low, high = min(values), max(values)
        else:
            parts = bucket["parts"]
            count, rollup = bucket["count"], bucket["rollup"]
            if is_binary_metric(metric):
                value = min(value for value, _count in parts)
            elif is_flag_metric(metric):
                value = max(value for value, _count in parts)
            else:
                value = sum(value * count for value, count in parts) / count
            low, high = (None, None) if rollup else (bucket["min"], bucket["max"])
        points.append(
            {
                "ts": start.isoformat(),
                "value": value,
                "min": low,
                "max": high,
                "count": count,
                "bucket_end": max(start, end).isoformat(),
                "rollup": rollup,
                "code_counts": bucket.get("code_counts"),
            }
        )
    return {
        "points": points,
        "bucket_seconds": bucket_seconds,
        "status_counts": status_counts if metric == "http_status" else None,
        "raw_status_only": metric == "http_status" and since < utcnow() - timedelta(days=ROLLUP_CONFIG["raw"][1]),
    }


@dataclass
class DowntimePeriod:
    start: datetime
    end: datetime | None
    duration_seconds: int | None
    failed_services: list[str] = field(default_factory=list)


def _collect_series_points(
    tsdb_dir: Path,
    target_id: int,
    series: Sequence[tuple[str, str]],
    since: datetime | None,
    until: datetime | None,
    check_interval_seconds: int,
) -> list[tuple[str, str, float, list[tuple[datetime, int | None]]]]:
    windows: list[_Window] = []
    layout = []
    for metric, label in series:
        interval = series_interval_seconds(metric, check_interval_seconds)
        start = None if since is None else max(_EPOCH, since - timedelta(seconds=gap_threshold_seconds(interval)))
        unknown = metric.startswith("udp_up_")
        layout.append((metric, label, interval, len(windows), unknown))
        windows.append((metric, start, until, None))
        if unknown:
            windows.append((f"udp_unknown_{metric.removeprefix('udp_up_')}", start, until, None))
    loaded = _load_windows(tsdb_dir, target_id, windows)
    collected = []
    for metric, label, interval, index, unknown in layout:
        seed = None
        points: list[tuple[datetime, int | None]] = []
        for point in loaded[index]:
            if since is not None and point.ts <= since:
                seed = point
            if (since is None or point.ts >= since) and point.value in (0, 1):
                points.append((point.ts, int(point.value)))
        if (
            seed is not None
            and since is not None
            and seed.ts < since
            and seed.value in (0, 1)
            and (since - seed.ts).total_seconds() <= gap_threshold_seconds(interval)
        ):
            points.insert(0, (since, int(seed.value)))
        if unknown:
            marks = [point for point in loaded[index + 1] if point.value == 1]
            prior_unknown = next((point for point in reversed(marks) if since is not None and point.ts < since), None)
            if prior_unknown is not None and (seed is None or prior_unknown.ts >= seed.ts):
                points = [(stamp, value) for stamp, value in points if since is None or stamp != since]
                points.insert(0, (since, None))
            points.extend((point.ts, None) for point in marks if since is None or point.ts >= since)
        points.sort(key=lambda point: point[0])
        collected.append((metric, label, interval, points))
    return collected


def query_downtime_periods(
    tsdb_dir: Path,
    *,
    target_id: int,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 20,
    min_duration_seconds: int = MIN_DOWNTIME_SECONDS,
    series: Sequence[tuple[str, str]] | None = None,
    check_interval_seconds: int = 60,
    now: datetime | None = None,
) -> list[DowntimePeriod]:
    """Confirmed outages only; explicit per-port requests never substitute generic service data."""
    if series is None:
        series = (("http_up", "HTTP"), ("ping_up", "Ping"), ("tcp_up", "TCP"))
    since = None if since is None else ensure_utc(since)
    until = None if until is None else ensure_utc(until)
    ref_now = utcnow() if now is None else ensure_utc(now)
    found: list[tuple[str, Outage]] = []
    for _metric, label, interval, points in _collect_series_points(
        tsdb_dir, target_id, series, since, until, check_interval_seconds
    ):
        closed = until is not None and until < ref_now - timedelta(seconds=interval)
        found.extend(
            (label, outage)
            for outage in measured_outages(points, interval_seconds=interval, now=ref_now, period_closed=closed)
        )
    periods = []
    for merged in merge_outages(found):
        if merged.end is None:
            periods.append(DowntimePeriod(merged.start, None, None, list(merged.services)))
        else:
            duration = elapsed_seconds(merged.start, merged.end)
            if duration >= min_duration_seconds:
                periods.append(DowntimePeriod(merged.start, merged.end, duration, list(merged.services)))
    return list(reversed(periods))[: max(0, limit)]


@dataclass
class UnmeasuredPeriod:
    kind: str
    start: datetime
    end: datetime
    services: list[str] = field(default_factory=list)

    @property
    def duration_seconds(self) -> int:
        return elapsed_seconds(self.start, self.end)


def _series_unmeasured(
    points: list[tuple[datetime, int | None]], *, interval_seconds: float
) -> list[tuple[str, datetime, datetime]]:
    found = []
    for (stamp, value), (next_stamp, _next_value) in itertools.pairwise(points):
        if value is None:
            found.append(("unknown", stamp, next_stamp))
        elif is_gap((next_stamp - stamp).total_seconds(), interval_seconds):
            found.append(("gap", stamp, next_stamp))
    if points and points[-1][1] is None:
        stamp = points[-1][0]
        found.append(("unknown", stamp, stamp + timedelta(seconds=interval_seconds)))
    return found


def query_unmeasured_periods(
    tsdb_dir: Path,
    *,
    target_id: int,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 20,
    series: Sequence[tuple[str, str]],
    check_interval_seconds: int = 60,
) -> list[UnmeasuredPeriod]:
    since = None if since is None else ensure_utc(since)
    until = None if until is None else ensure_utc(until)
    collected: dict[str, list[tuple[str, datetime, datetime]]] = {"gap": [], "unknown": []}
    for _metric, label, interval, points in _collect_series_points(
        tsdb_dir, target_id, series, since, until, check_interval_seconds
    ):
        for kind, start, end in _series_unmeasured(points, interval_seconds=interval):
            collected[kind].append((label, start, end))
    periods = []
    for kind, items in collected.items():
        merged: list[UnmeasuredPeriod] = []
        for label, start, end in sorted(items, key=lambda item: item[1]):
            last = merged[-1] if merged else None
            if last is not None and start < last.end:
                last.end = max(last.end, end)
                if label not in last.services:
                    last.services.append(label)
            else:
                merged.append(UnmeasuredPeriod(kind, start, end, [label]))
        periods.extend(merged)
    return sorted(periods, key=lambda period: period.start, reverse=True)[: max(0, limit)]


def _transitions(
    metric: str,
    windows: Sequence[_Window],
    loaded: Sequence[list[MetricPoint]],
    check_interval_seconds: int,
    unknown: Sequence[list[MetricPoint]] | None = None,
) -> list[dict[str, Any]]:
    expected_interval = series_interval_seconds(metric, check_interval_seconds)
    result: list[dict[str, Any]] = []
    previous_stamp = previous_up = interval = None
    for index, ((_name, _start, _end, level), points) in enumerate(zip(windows, loaded, strict=True)):
        events: dict[datetime, int | None] = {point.ts: int(point.value) for point in points if point.value in (0, 1)}
        if unknown is not None:
            for point in unknown[index]:
                # A historical MIN=DOWN is confirmed evidence; its transition already marks coverage unknown.
                if point.value == 1 and not (level is not None and events.get(point.ts) == 0):
                    events[point.ts] = None
        for stamp, up in sorted(events.items()):
            if up is None:
                if (
                    previous_stamp is not None
                    and previous_up is not None
                    and result[-1]["ts"] != previous_stamp.isoformat()
                ):
                    result.append({"ts": previous_stamp.isoformat(), "up": previous_up})
                result.append({"ts": stamp.isoformat(), "up": None})
                previous_stamp, previous_up = stamp, None
                continue
            if previous_stamp is not None:
                delta = (stamp - previous_stamp).total_seconds()
                if is_gap(delta, level or interval or expected_interval):
                    if previous_up is not None and result[-1]["ts"] != previous_stamp.isoformat():
                        result.append({"ts": previous_stamp.isoformat(), "up": previous_up})
                    if previous_up is not None:
                        result.append({"ts": (previous_stamp + _MICROSECOND).isoformat(), "up": None})
                    previous_up = None
                elif level is None and delta > 0:
                    interval = delta if interval is None else min(interval, delta)
            if level is not None and up == 0:
                result.append({"ts": stamp.isoformat(), "up": 0, "observed": True})
                result.append({"ts": (stamp + _MICROSECOND).isoformat(), "up": None})
                previous_up = None
            else:
                if previous_up != up:
                    result.append({"ts": stamp.isoformat(), "up": up})
                previous_up = up
            previous_stamp = stamp
    if previous_stamp is not None and previous_up is not None and result[-1]["ts"] != previous_stamp.isoformat():
        result.append({"ts": previous_stamp.isoformat(), "up": previous_up})
    return result


def _limit_availability_points(points: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    budget = max(int(limit), 1)
    if len(points) <= budget:
        return points
    episodes: list[tuple[int, int]] = []
    for index, point in enumerate(points):
        if point.get("up") == 1:
            continue
        low, high = max(index - 1, 0), min(index + 1, len(points) - 1)
        if episodes and low <= episodes[-1][1] + 1:
            episodes[-1] = (episodes[-1][0], high)
        else:
            episodes.append((low, high))
    last = len(points) - 1
    keep: set[int] = set()
    if not episodes or episodes[-1][1] != last:
        keep.add(last)
    for low, high in reversed(episodes):
        free = budget - len(keep)
        if free <= 0:
            break
        keep.update(range(max(low, high - free + 1), high + 1))
    return [points[index] for index in sorted(keep)]


def query_availability_series(
    tsdb_dir: Path,
    *,
    target_id: int,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 1000,
    enabled_services: set[str] | None = None,
    tcp_ports: list[int] | None = None,
    check_interval_seconds: int = 60,
    udp_ports: list[int] | None = None,
) -> dict[str, list[dict]]:
    wanted = []
    for metric, label in (("ping_up", "PING"), ("http_up", "HTTP")):
        if enabled_services is None or label in enabled_services:
            wanted.append((label, metric))
    for protocol, ports in (("TCP", tcp_ports), ("UDP", udp_ports)):
        if enabled_services is None or protocol in enabled_services:
            if ports:
                wanted.extend((f"{protocol}:{port}", f"{protocol.lower()}_up_{port}") for port in ports)
            else:
                wanted.append((protocol, f"{protocol.lower()}_up"))
    since = utcnow() - timedelta(days=30) if since is None else ensure_utc(since)
    until = utcnow() if until is None else ensure_utc(until)
    _bounds(since, until)
    plans = []
    for label, metric in wanted:
        own = _resolution_windows(metric, since, until)
        unknown = []
        if metric.startswith("udp_up_"):
            name = f"udp_unknown_{metric.removeprefix('udp_up_')}"
            unknown = [(name, start, end, level) for _metric, start, end, level in own]
        plans.append((label, metric, own, unknown))
    windows = [window for _label, _metric, own, unknown in plans for window in own + unknown]
    loaded = _load_windows(tsdb_dir, target_id, windows)
    result = {}
    offset = 0
    for label, metric, own, unknown in plans:
        end = offset + len(own)
        points = _transitions(
            metric,
            own,
            loaded[offset:end],
            check_interval_seconds,
            loaded[end : end + len(unknown)] if unknown else None,
        )
        offset = end + len(unknown)
        if points and limit > 0:
            result[label] = _limit_availability_points(points, limit)
    return result
