#!/usr/bin/env python3
#
# app/monitor/scheduler.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Async monitoring scheduler that runs target checks and updates cached status/metrics."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import random
import threading
import uuid
from collections import deque
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from app.db import retention as db_retention
from app.db import sqlite as sqlite_db
from app.db import tsdb as tsdb_db
from app.monitor import checks
from app.monitor.quality_probe import QualityResult, run_quality_probe
from app.services import event_bus
from app.services.notifications import (
    AlertPayload,
    NotificationDispatcher,
    get_spooler,
    smtp_settings,
    smtp_transport,
)
from app.services.notifications.signal_backend import get_signal_backend
from app.utils import maintenance
from app.utils.availability_rules import UDP_RESULT_MAX_AGE_FACTOR, udp_interval_seconds
from app.utils.cert_target import resolve_cert_target
from app.utils.constants import (
    DEFAULT_TARGET_DOWN_ALERT_DELAY_MINUTES,
    TARGET_DOWN_ALERT_DELAY_MINUTES_MAX,
    TARGET_DOWN_ALERT_DELAY_MINUTES_MIN,
)
from app.utils.crypto import decrypt_secret
from app.utils.ssrf import redact_url
from app.utils.status_helper import cert_severity
from app.utils.tcp_ports import parse_port_list, protocol_scan_hosts, tcp_ports_or_default
from app.utils.time import utcnow
from app.utils.uptime_metric import AVAILABILITY_CHECKS, availability_check_enabled, enabled_availability_metrics

_log = logging.getLogger(__name__)

# Status constants: plain strings instead of StrEnum.


class TargetStatus:
    """Constants for target status values."""

    UP: str = "up"
    DOWN: str = "down"
    UNKNOWN: str = "unknown"
    DISABLED: str = "disabled"


class PortStatus:
    """Constants for port status values (PORT_UP / PORT_DOWN / PORT_UNKNOWN)."""

    UP: str = checks.PORT_UP
    DOWN: str = checks.PORT_DOWN
    UNKNOWN: str = checks.PORT_UNKNOWN


class AlertStatus:
    """Constants for alert status values."""

    OPEN: str = "open"
    RESOLVED: str = "resolved"


class QualityState:
    """Constants for quality probe state."""

    OK: str = "ok"
    DEGRADED: str = "degraded"
    DOWN: str = "down"


_SERVICE_BASELINE_FIELDS = ("service_name", "service_product", "service_version", "service_identity")


def _service_baseline(row: Any) -> tuple[Any, ...]:
    """Return the stored service columns a preview must still find unchanged on confirm."""
    return tuple(row.get(field) for field in _SERVICE_BASELINE_FIELDS)


@dataclass(frozen=True)
class ServiceDetectionCandidate:
    protocol: str
    port: int
    kind: str
    previous: tuple[str | None, str | None, str | None, str | None]
    service: Any
    assessment: checks.IdentityAssessment

    def public(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "port": self.port,
            "kind": self.kind,
            "previous_name": self.previous[0],
            "previous_product": self.previous[1],
            "previous_version": self.previous[2],
            "name": self.service.name,
            "product": self.service.product,
            "version": self.service.version,
        }


@dataclass(frozen=True)
class PendingServiceDetection:
    owner_id: int
    target_id: int
    target_updated_at: str | None
    created_at: datetime
    candidates: tuple[ServiceDetectionCandidate, ...]


MAX_JITTER_SECONDS = 10
TOKEN_CLEANUP_RETRY_SECONDS = 300
DB_MAINTENANCE_INTERVAL_SECONDS = 3600
# Below the shutdown step bound, so stop() still returns when a backup is running.
BACKUP_STOP_WAIT_SECONDS = 10.0
SERVICE_PREVIEW_TTL = timedelta(minutes=5)  # service detection preview lifetime until confirmation

# Housekeeping: daily rollups with 5 minutes jitter spread
HOUSEKEEPING_INTERVAL_SECONDS = 86400  # 24 hours
HOUSEKEEPING_RETRY_SECONDS = 300  # next try while a target's compression backlog is not drained
HOUSEKEEPING_ERROR_RETRY_SECONDS = 3600  # after an I/O error (e.g. disk full): do not hammer the disk
HOUSEKEEPING_JITTER_SECONDS = 300  # 5 minutes

# Maximum backoff for retries (prevents unbounded growth if max_retries is high)
MAX_BACKOFF_SECONDS = 30
ALERT_DISPATCH_MAX_BACKOFF_SECONDS = 300


# Epoch of the scheduler run a coroutine belongs to; inherited by its tasks and worker threads.
_RUN_EPOCH: ContextVar[int | None] = ContextVar("scheduler_run_epoch", default=None)


class StaleRunError(maintenance.MaintenanceActiveError):
    """Thread work of a scheduler run that the supervisor has already replaced was refused."""


def _run_in_maintenance_section(generation: int, callback, *args, **kwargs):
    """Keep synchronous worker-thread work registered until the thread exits."""
    with maintenance.work_section(generation):
        return callback(*args, **kwargs)


def _stable_housekeeping_jitter(target_id: int) -> int:
    """
    Calculate a stable jitter offset (0-300 seconds) for housekeeping tasks.

    Spreads rollup/pruning work across 5 minutes to avoid I/O spikes.
    """
    h = hashlib.md5(f"housekeeping:{target_id}".encode(), usedforsecurity=False).hexdigest()
    return int(h[:8], 16) % (HOUSEKEEPING_JITTER_SECONDS + 1)


def _stable_jitter_offset(target_id: int) -> int:
    """
    Calculate a stable jitter offset (0-10 seconds) for a target.

    Uses hash of target_id to ensure deterministic, evenly distributed offsets.
    This spreads load across the check interval and prevents thundering herd.
    """
    h = hashlib.md5(str(target_id).encode(), usedforsecurity=False).hexdigest()
    return int(h[:8], 16) % (MAX_JITTER_SECONDS + 1)


def _align_to_interval(now: datetime, interval_seconds: int, offset_seconds: int) -> datetime:
    """
    Calculate the next run slot strictly after ``now``.

    Slots lie at ``k * interval + offset`` (epoch seconds), so a slot that is still ahead
    in the current interval is not skipped.

    Example with 60s interval, 7s offset:
      - now = 12:34:45 → next = 12:35:07
      - now = 12:35:01 → next = 12:35:07
      - now = 12:35:07 → next = 12:36:07
    """
    shifted = now.timestamp() - offset_seconds
    next_ts = ((shifted // interval_seconds) + 1) * interval_seconds + offset_seconds
    return datetime.fromtimestamp(next_ts, tz=UTC)


def _restorable_services(cfg: dict[str, Any], failed_service: str) -> list[str]:
    """Enabled availability checks to mark down again for a restored alert (cert never alerts here)."""
    enabled = [svc for svc, flag, _metric in AVAILABILITY_CHECKS if availability_check_enabled(cfg, svc, flag)]
    # Endpoint tokens such as "tcp:25" name their service before the colon.
    named = {s.strip().lower().split(":")[0] for s in failed_service.split(",")}
    return [svc for svc in enabled if svc in named] or enabled


def _decrypt_password(stored: str | None) -> str | None:
    """Decrypt http_password from database. Returns None on failure."""
    if not stored:
        return None
    try:
        return decrypt_secret(stored)
    except ValueError as e:
        _log.warning("Failed to decrypt http_password: %s", e)
        return None


def _lock_ttl_seconds(interval: int) -> int:
    """Initial target-lock lifetime; the running check renews it, so it only bounds a crashed run."""
    return interval * 2


def _lock_renew_period(ttl_seconds: int) -> float:
    """Renew well before expiry so one delayed beat cannot lose the lock."""
    return ttl_seconds / 3


def _stored_tcp_ports(value: str | int | None) -> list[int]:
    """Ports to check for a stored value: empty means the default port 80, an invalid list means no ports.

    An invalid stored list must never turn into a check of another service; the TCP check then reports
    the target as misconfigured (see ``_run_target``).
    """
    try:
        return tcp_ports_or_default(value)
    except ValueError:
        return []


def _stored_udp_ports(value: str | int | None) -> list[int]:
    """UDP ports to check: unlike TCP there is no default port; an invalid or empty list means none."""
    try:
        return parse_port_list(value)
    except ValueError:
        return []


def _row_value(row: Any, key: str, default: Any = None) -> Any:
    """Read a column that may be missing in rows of older fixtures."""
    try:
        return row[key]
    except KeyError, IndexError:
        return default


def _stored_datetime(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    normalized = value[:-1] + "+00:00" if isinstance(value, str) and value.endswith("Z") else value
    parsed = normalized if isinstance(normalized, datetime) else datetime.fromisoformat(normalized)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _apply_http_port_override(url: str, port: int | None) -> str:
    """
    Apply custom port to URL if URL has no explicit port.

    This is a request-port override (separate from certificate port).
    Moved to module level for reusability and testability.

    Args:
            url: The original URL (e.g., "https://example.com/path")
            port: Optional port override (e.g., 8443)

    Returns:
            URL with port applied if no explicit port was present
    """
    if not url or not port:
        return url
    try:
        split = urlsplit(url)
        if split.scheme not in ("http", "https"):
            return url
        # If URL already contains a port, do not override.
        if split.port is not None:
            return url
        default_port = 443 if split.scheme == "https" else 80
        if int(port) == default_port:
            return url
        host = split.hostname
        if not host:
            return url
        # Preserve optional userinfo
        userinfo = ""
        if split.username:
            userinfo = split.username
            if split.password:
                userinfo += ":" + split.password
            userinfo += "@"
        # IPv6 host must be bracketed
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{userinfo}{host}:{int(port)}"
        return urlunsplit((split.scheme, netloc, split.path, split.query, split.fragment))
    except ValueError:
        return url


# Jitter between multi-port TCP checks (milliseconds)
# Base jitter + random component to avoid synchronized hammering
TCP_PORT_JITTER_BASE_MS = 50
TCP_PORT_JITTER_MAX_MS = 200


@dataclass
class TargetRuntime:
    """In-memory runtime state for a target across scheduler iterations."""

    next_due: datetime
    last_overall_ok: bool | None = None
    last_uptime_calc_at: datetime | None = None
    # Per-service downtime tracking (prevents cross-check reset)
    down_since_by_service: dict[str, datetime | None] = field(
        default_factory=lambda: {
            "http": None,
            "ping": None,
            "tcp": None,
            "udp": None,
            "cert": None,
        }
    )
    # Latest per-port UDP outcome from the background scan task (never blocks the check cycle)
    udp_task: asyncio.Task | None = None
    udp_last_started: datetime | None = None
    udp_result: dict[int, checks.PortCheck] = field(default_factory=dict)
    udp_result_at: datetime | None = None
    udp_skipped_cycles: int = 0
    udp_seeded: bool = False
    # Consecutive "closed" scans per port: a single closed result never becomes DOWN (confirmation).
    udp_closed_streak: dict[int, int] = field(default_factory=dict)
    # True from the moment a scan ended until the next check cycle consumed it; only then points are written.
    udp_unconsumed: bool = False
    udp_new_result: bool = False
    # Endpoints (e.g. "tcp:25", "udp:53") that are down in the current cycle, for traceable alerts
    down_endpoints: dict[str, list[str]] = field(default_factory=dict)
    current_alert_id: str | None = None
    failed_services: set[str] = field(default_factory=set)
    cert_alert_sent: bool = False  # True if cert expiry alert was already sent
    cert_alert_id: str | None = None  # UUID of the cert expiry alert (for resolution)
    consecutive_failures: int = 0
    consecutive_successes: int = 0
    # Bounded deque: maxlen prevents unbounded memory growth during extreme flapping
    fail_timestamps: deque = field(default_factory=lambda: deque(maxlen=FAIL_THRESHOLD * 2))
    # Logging noise reduction: track last logged failure state per service
    last_logged_failures: set[str] = field(default_factory=set)


# Connectivity issue cooldown: wait before retrying checks after connectivity loss
CONNECTIVITY_COOLDOWN_SECONDS = 30

# Certificate expiration alert: days threshold (alert fires once when reached)
CERT_EXPIRY_ALERT_DAYS = 7

# Quality probe interval: run quality probe at this interval
QUALITY_PROBE_INTERVAL_SECONDS = 30

# Alert cooldown: minimum seconds between alerts for the same target (prevents flapping spam)
ALERT_COOLDOWN_SECONDS = 300  # 5 minutes

# Alert Stability Thresholds (Hysteresis) - DIAGNOSTIC CONSTANTS
# NOTE: These constants are used for diagnostics and debugging only.
# The actual alert decision logic uses the target's down_alert_delay_minutes,
# the down_since timestamp, and the fail_timestamps sliding window.
#
# The FSM behavior:
#   - DOWN alert: fires after MIN_DOWN_SECONDS of continuous failure
#   - RECOVERY alert: fires immediately when target becomes UP
#   - Quality Gate UNKNOWN: does NOT trigger alerts (neither DOWN nor RECOVERY)
#     If target was DOWN, then Quality Gate activates (UNKNOWN), then UP:
#     → the open alert stays open during UNKNOWN (current_alert_id is kept; only the "down since"
#       timers of a target WITHOUT an open alert are reset), and the first full UP resolves it and
#       sends RESOLVED through _maybe_alert (unless auto_close_alert is off: then the alert is only
#       deactivated and no recovery notification is sent).
FAIL_THRESHOLD = 3  # Cycles to confirm DOWN (diagnostic reference)
MIN_DOWN_SECONDS = 120  # Minimum duration before DOWN alert
FAIL_WINDOW_SECONDS = 300  # Sliding window: FAILs must occur within this time to count


# Simultaneous UDP scans across all targets; a slow scan never delays the check cycle of its target.
UDP_CONFIRM_SCANS = 2
UDP_MAX_PARALLEL_SCANS = 2
# Hard cap added on top of the scan timeout, so a hung worker connection cannot keep a target's scan slot.
UDP_HARD_TIMEOUT_MARGIN_SECONDS = 15.0


class MonitorScheduler:
    """Periodic scheduler that runs checks, writes metrics, and updates cached status."""

    def __init__(
        self, *, get_conn: Callable[[], Any], tsdb_dir, db_path: Path | None = None, refresh_seconds: int = 30
    ):
        self._get_conn = get_conn
        self._tsdb_dir = tsdb_dir
        self._db_path = (
            db_path
            if db_path is not None
            else (Path(tsdb_dir).parent / "sqlite" / "justup.db" if tsdb_dir is not None else None)
        )
        self._refresh_seconds = max(5, int(refresh_seconds))
        self._stop = asyncio.Event()
        self._notification_stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._targets: dict[int, dict[str, Any]] = {}
        self._rt: dict[int, TargetRuntime] = {}
        self._inflight: set[int] = set()  # Targets currently being checked
        # Global cap on simultaneous UDP scans; the Nmap worker enforces its own limit as well.
        self._udp_slots = asyncio.Semaphore(UDP_MAX_PARALLEL_SCANS)
        # After the first target load, a target without runtime state is new: check it right away.
        # Targets present at startup stay staggered by their jitter offset instead.
        self._initial_load_done = False
        self._refresh_requested = False
        self._last_refresh = 0.0
        # Housekeeping: track next rollup time per target
        self._housekeeping_due: dict[int, datetime] = {}
        # Quality probe tracking
        self._last_quality_probe_at: datetime | None = None
        self._quality_state: QualityState = QualityState.OK
        # Alert rate-limiting: track last alert time per target (DOWN alerts only)
        self._last_alert_at: dict[int, datetime] = {}
        # Notification spooler: process queue every 10 seconds
        # (immediate=True messages are picked up quickly, but still serialized)
        self._last_spooler_run_at: datetime | None = None
        self._spooler_interval_seconds: int = 10
        # Scheduler run ID for idempotency (Task 1: crash-safe scheduler)
        self._run_id: str = ""
        self._last_heartbeat_at: datetime | None = None
        self._last_db_maintenance: datetime | None = None
        self._last_db_optimize: datetime | None = None
        self._next_scheduled_backup_at: datetime | None = None
        self._backup_task: asyncio.Task | None = None
        self._heartbeat_interval_seconds: int = 30
        # Liveness hook for the service supervisor; called once per loop iteration.
        self.on_heartbeat: Callable[[], None] | None = None
        # Iteration outcome hooks for the supervisor (failure series -> degraded); exc class name only.
        self.on_iteration_failed: Callable[[str], None] | None = None
        self.on_iteration_ok: Callable[[], None] | None = None
        self.on_notification_heartbeat: Callable[[], None] | None = None
        self.on_notification_failed: Callable[[str], None] | None = None
        self.on_notification_ok: Callable[[], None] | None = None
        self._notification_failure_active = False
        self._quality_probe_failed = False
        self._persistence_failures: set[tuple[int, str]] = set()
        # Run epoch: a supervisor restart (e.g. after a hang) bumps it, so worker threads that
        # belong to the abandoned run refuse to start work and the new run waits for them.
        self._init_thread_call_state()
        self._service_previews: dict[str, PendingServiceDetection] = {}
        self._service_previews_lock = threading.Lock()
        self._service_detections_running: set[int] = set()

    @contextmanager
    def _db_conn(self):
        """Context manager for database connections. Ensures proper cleanup."""
        conn = self._get_conn()
        try:
            yield conn
        finally:
            with suppress(Exception):
                sqlite_db.close_connection(conn)

    @contextmanager
    def _publication_conn(self, storage_generation: int | None):
        # A cancelled caller can release its file admission before this worker finishes.
        # Reset holds the same SQLite write slot while invalidating the storage generation.
        with self._db_conn() as conn:
            if storage_generation is None:
                yield conn
                conn.commit()
                return
            with sqlite_db.transaction(conn, immediate=True):
                if storage_generation != tsdb_db.storage_generation():
                    raise tsdb_db.StoreBusyError("Publication belongs to a previous storage generation")
                yield conn

    def _get_dispatcher(self, conn) -> NotificationDispatcher:
        """Get or create NotificationDispatcher.

        The dispatcher enqueues all notifications into the spooler.
        It does NOT send directly — the spooler is the single exit point.
        """
        return NotificationDispatcher(
            conn=conn,
            db_conn_factory=self._get_conn,
        )

    def _register_run(self) -> None:
        """Register this scheduler run for idempotency and clean up runs left by a crash."""
        self._run_id = uuid.uuid4().hex
        try:
            with self._db_conn() as conn:
                sqlite_db.register_scheduler_run(conn, self._run_id)
                stale_count = sqlite_db.cleanup_stale_scheduler_runs(
                    conn, timeout_seconds=db_retention.SCHEDULER_RUN_STALE_SECONDS
                )
                if stale_count > 0:
                    _log.info("Cleaned up %d stale scheduler runs", stale_count)
        except Exception as e:  # noqa: BLE001 - scheduler-loop resilience boundary: log and continue
            _log.warning("Failed to register scheduler run: %s", e)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self.run())

    def _init_thread_call_state(self) -> None:
        """Initialise the run-epoch bookkeeping used by ``_thread_call``."""
        self._run_epoch = 0
        self._epoch_lock = threading.Lock()
        self._threads_active = 0
        self._stale_logged_epoch = -1

    def _epoch_for_thread(self) -> int:
        """Epoch of the run the calling coroutine belongs to, never the (newer) current one."""
        epoch = _RUN_EPOCH.get()
        return self._run_epoch if epoch is None else epoch

    def _thread_call(self, epoch: int, callback):
        """Wrap thread work so it is refused once its run was replaced and is tracked until it exits."""

        def call(*args, **kwargs):
            with self._epoch_lock:
                stale = epoch != self._run_epoch
                if stale:
                    first = self._stale_logged_epoch != self._run_epoch
                    self._stale_logged_epoch = self._run_epoch
                else:
                    self._threads_active += 1
            if stale:
                if first:
                    _log.warning("service=monitor_scheduler event=stale_run_discarded run_epoch=%d", epoch)
                raise StaleRunError("Scheduler run was replaced")
            try:
                return callback(*args, **kwargs)
            finally:
                with self._epoch_lock:
                    self._threads_active -= 1

        return call

    async def _drain_old_threads(self, timeout: float = 30.0) -> None:
        """Give worker threads of an abandoned run time to finish before the new run starts."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            with self._epoch_lock:
                active = self._threads_active
            if active == 0:
                return
            if asyncio.get_running_loop().time() >= deadline:
                _log.warning(
                    "service=monitor_scheduler event=old_threads_still_running count=%d waited=%.0fs", active, timeout
                )
                return
            await asyncio.sleep(0.2)

    async def run(self) -> None:
        """Run the scheduler loop in the calling task; restartable entry point for the supervisor."""
        current_task = asyncio.current_task()
        self._task = current_task
        try:
            with self._epoch_lock:
                self._run_epoch += 1
                _RUN_EPOCH.set(self._run_epoch)
            await self._cancel_udp_tasks()
            await self._finish_backup_task()
            await self._drain_old_threads()
            # A cancelled iteration never reached its cleanup, so drop stale in-flight markers.
            self._inflight.clear()
            await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), self._register_run))
            await self._run_loop()
        finally:
            if self._task is current_task:
                await self._cancel_udp_tasks()
                await self._finish_backup_task(BACKUP_STOP_WAIT_SECONDS if self._stop.is_set() else 0)
                self._task = None

    async def run_notification_worker(self) -> None:
        """Process alert outbox and delivery queue independently of monitoring and housekeeping."""
        while not self._notification_stop.is_set():
            if self.on_notification_heartbeat is not None:
                self.on_notification_heartbeat()
            try:
                if self._run_epoch == 0:
                    await asyncio.sleep(0.05)
                    continue
                generation = maintenance.current_generation()
                failure: Exception | None = None
                try:
                    await self._process_alert_dispatch_outbox(generation)
                except maintenance.MaintenanceActiveError:
                    raise
                except Exception as exc:  # noqa: BLE001 - worker boundary: isolate the independent loop
                    failure = exc
                try:
                    await self._process_notification_spooler(utcnow(), generation, raise_errors=True)
                except maintenance.MaintenanceActiveError:
                    raise
                except Exception as exc:  # noqa: BLE001 - worker boundary: report persistent processing errors
                    failure = failure or exc
                if failure is not None:
                    raise failure

                def pending_dispatches(expected_generation: int) -> bool:
                    with maintenance.work_section(expected_generation), self._db_conn() as conn:
                        return sqlite_db.has_pending_alert_dispatches(conn)

                has_pending = await asyncio.to_thread(
                    self._thread_call(self._epoch_for_thread(), pending_dispatches), generation
                )
                if not has_pending:
                    self._notification_failure_active = False
                if not self._notification_failure_active and self.on_notification_ok is not None:
                    self.on_notification_ok()
            except maintenance.MaintenanceActiveError:
                pass
            except Exception as exc:  # noqa: BLE001 - worker boundary: keep it alive and supervised
                self._notification_failure_active = True
                _log.exception("Notification worker iteration failed")
                if self.on_notification_failed is not None:
                    self.on_notification_failed(type(exc).__name__)
            with suppress(TimeoutError):
                await asyncio.wait_for(self._notification_stop.wait(), timeout=1.0)

    def request_stop(self) -> None:
        """Ask the loop to end without waiting for it."""
        self._stop.set()

    def request_notification_stop(self) -> None:
        self._notification_stop.set()

    async def stop(self) -> None:
        self._stop.set()
        task = self._task
        if task is not None and not task.done():
            # wait() never re-raises the task's outcome (the supervisor owns and logs it).
            await asyncio.wait({task})
        else:
            await self._cancel_udp_tasks()
            await self._finish_backup_task(BACKUP_STOP_WAIT_SECONDS)

    async def _finish_backup_task(self, wait_seconds: float = 0) -> None:
        """Wait for a running backup at most ``wait_seconds``, then stop awaiting it.

        Its worker thread cannot be interrupted; the backup lock keeps a second backup from starting.
        """
        task = self._backup_task
        if task is None:
            return
        try:
            if not task.done() and wait_seconds > 0:
                await asyncio.wait({task}, timeout=wait_seconds)
        finally:
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if self._backup_task is task:
            self._backup_task = None

    async def _cancel_udp_tasks(self) -> None:
        tasks = [rt.udp_task for rt in self._rt.values() if rt.udp_task is not None and not rt.udp_task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for rt in self._rt.values():
            if rt.udp_task is not None and (rt.udp_task.done() or rt.udp_task in tasks):
                rt.udp_task = None

    def request_refresh(self) -> None:
        """Pick up new or changed targets on the next loop tick instead of the next refresh interval."""
        self._refresh_requested = True

    def forget_target(self, target_id: int) -> None:
        self._targets.pop(target_id, None)
        rt = self._rt.pop(target_id, None)
        if rt is not None and rt.udp_task is not None and not rt.udp_task.done():
            rt.udp_task.cancel()
        self._inflight.discard(target_id)
        self._housekeeping_due.pop(target_id, None)
        self._last_alert_at.pop(target_id, None)
        self._persistence_failures = {item for item in self._persistence_failures if item[0] != target_id}

    async def _run_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._stop.is_set():
            if self.on_heartbeat is not None:
                self.on_heartbeat()
            try:
                generation = maintenance.current_generation()
                iteration_ok = await self._run_iteration(loop, generation)
            except maintenance.MaintenanceActiveError:
                if self.on_heartbeat is not None:
                    self.on_heartbeat()  # a restore is an intended pause, not a hang
                await asyncio.sleep(0.5)
                continue
            except Exception as exc:  # noqa: BLE001 - loop resilience: one bad iteration must not kill the scheduler
                _log.exception("Scheduler iteration failed; continuing")
                if self.on_iteration_failed is not None:
                    self.on_iteration_failed(type(exc).__name__)
            else:
                if not iteration_ok:
                    if self.on_iteration_failed is not None:
                        self.on_iteration_failed("SchedulerIterationFailed")
                    await self._idle_sleep()
                    continue
                if self.on_iteration_ok is not None:
                    self.on_iteration_ok()
            await self._idle_sleep()

    async def _run_iteration(self, loop: asyncio.AbstractEventLoop, generation: int | None = None) -> bool:
        generation = maintenance.current_generation() if generation is None else generation
        now = utcnow()
        # Production safety: explicit check instead of assert (assert is stripped in -O mode)
        offset = now.utcoffset()
        if offset is None or offset.total_seconds() != 0:
            raise RuntimeError("Scheduler requires UTC timestamps with timezone info")
        if self._refresh_requested or loop.time() - self._last_refresh >= self._refresh_seconds:
            self._refresh_requested = False
            try:
                await self._refresh_targets_async(now, generation)
            except BaseException:
                self._refresh_requested = True
                raise
            self._last_refresh = loop.time()

        # Heartbeat to keep run active
        if (
            not self._last_heartbeat_at
            or (now - self._last_heartbeat_at).total_seconds() >= self._heartbeat_interval_seconds
        ):
            try:

                def update_heartbeat() -> None:
                    with maintenance.work_section(generation), self._db_conn() as conn:
                        sqlite_db.update_scheduler_heartbeat(conn, self._run_id)

                await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), update_heartbeat))
                self._last_heartbeat_at = now
            except Exception as e:  # noqa: BLE001 - scheduler-loop resilience boundary: log and continue
                _log.warning("Failed to update heartbeat: %s", e)

        # Run quality probe (at configured interval)
        await self._run_quality_probe(now, generation)

        # IMPORTANT: Snapshot quality_state to avoid race condition.
        # _run_quality_probe may update _quality_state asynchronously.
        # By caching here, we ensure consistent behavior within this loop iteration.
        # This is "best effort" gating - a target may start checking just as
        # quality degrades, which is acceptable (check will complete normally).
        quality_state_snapshot = self._quality_state

        # Only run targets that are due AND not already inflight
        due_ids = [tid for tid, rt in self._rt.items() if rt.next_due <= now and tid not in self._inflight]
        target_check_failed = False
        if due_ids:
            # QUALITY GATE: Check quality state before running checks
            if quality_state_snapshot != QualityState.OK:
                # Quality degraded or down -> skip target checks
                # Parallelized for scalability (only DB writes + reschedule, no semantic dependencies)
                await asyncio.gather(*(self._handle_connectivity_issue(tid, now, generation) for tid in due_ids))
            else:
                # Quality OK, run normal checks
                for tid in due_ids:
                    self._inflight.add(tid)
                results = await asyncio.gather(
                    *(self._run_target(tid, now, generation) for tid in due_ids),
                    return_exceptions=True,
                )
                # Log any exceptions and remove from inflight
                for tid, result in zip(due_ids, results, strict=False):
                    self._inflight.discard(tid)
                    if isinstance(result, maintenance.MaintenanceActiveError):
                        raise result
                    if isinstance(result, Exception):
                        _log.error("Target %s check failed: %s", tid, result, exc_info=result)
                        target_check_failed = True

        # Run housekeeping for targets that are due
        await self._run_housekeeping(now, generation)
        await self._run_scheduled_backup(now, generation)
        return not self._quality_probe_failed and not self._persistence_failures and not target_check_failed

    async def _idle_sleep(self) -> None:
        # Adaptive sleep: wait until next target is due (min 0.5s, max 1.0s)
        # More efficient than fixed 1s polling for large target counts
        if self._rt:
            now_ts = utcnow()
            sleep_for = min(max((rt.next_due - now_ts).total_seconds(), 0.5) for rt in self._rt.values())
            await asyncio.sleep(min(sleep_for, 1.0))
        else:
            await asyncio.sleep(1.0)

    async def _run_quality_probe(self, now: datetime, generation: int | None = None) -> None:
        """
        Run the quality probe at configured intervals.

        Stores the result in SQLite and updates the in-memory quality state.
        """
        generation = maintenance.current_generation() if generation is None else generation
        if self._last_quality_probe_at is not None:
            elapsed = (now - self._last_quality_probe_at).total_seconds()
            if elapsed < QUALITY_PROBE_INTERVAL_SECONDS:
                return

        try:
            result: QualityResult = await run_quality_probe()

            def store_probe() -> None:
                with maintenance.work_section(generation), self._db_conn() as conn:
                    sqlite_db.insert_monitor_quality(
                        conn,
                        score=result.score,
                        median_latency_ms=result.median_latency_ms,
                        success_ratio=result.success_ratio,
                        state=result.state,
                    )
                    conn.commit()

            await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), store_probe))
            from ..services import event_bus

            if event_bus.has_subscribers():
                from ..api.quality import _target_details
                from .quality_probe import get_quality_targets

                def quality_details():
                    with maintenance.work_section(generation):
                        targets = get_quality_targets()
                        return targets, _target_details(targets)

                targets, target_details = await asyncio.to_thread(
                    self._thread_call(self._epoch_for_thread(), quality_details)
                )
                event_bus.publish(
                    "quality.updated",
                    {
                        "score": result.score,
                        "state": result.state,
                        "updated_at": now.isoformat(),
                        "note": "Quality score is based on recent probe runs",
                        "targets": targets,
                        "target_details": target_details,
                    },
                )
            with maintenance.work_section(generation):
                old_state = self._quality_state
                self._quality_state = result.state  # result.state is already a string
                self._quality_probe_failed = False
                self._last_quality_probe_at = now

            if old_state != result.state:
                if result.state == QualityState.OK:
                    _log.info("Quality gate: state recovered to OK (score=%.1f)", result.score or 0)
                else:
                    _log.warning(
                        "Quality gate: state changed to %s (score=%s, success_ratio=%.0f%%)",
                        result.state,
                        result.score or "N/A",
                        result.success_ratio * 100,
                    )

        except maintenance.MaintenanceActiveError:
            raise
        except Exception as e:  # noqa: BLE001 - scheduler-loop resilience boundary: log and continue
            _log.warning("Quality probe failed: %s", e)
            # On probe failure, assume degraded to be safe
            self._quality_state = QualityState.DEGRADED
            self._quality_probe_failed = True
            self._last_quality_probe_at = now

    def _send_spooler_email(
        self,
        generation: int,
        to_addr: str,
        subject: str,
        text_body: str,
        html_body: str,
        message_id_key: str | None = None,
    ) -> bool:
        """Send one spooled email, returns True on success.

        Builds the MIME message with the shared composer (plain-text + HTML
        alternative, inline CID logo) and routes it through the shared
        smtp_transport so the DECISIONS B6 encryption rules apply (implicit
        TLS on 465, mandatory STARTTLS otherwise, AUTH only over a protected
        connection). Alert and test mail both arrive here.
        """
        from app.services.notifications.email_template import build_email_message

        # Settings read is a short DB phase; the SMTP I/O below runs outside any section.
        with maintenance.work_section(generation), self._db_conn() as conn:
            config, smtp_from = smtp_settings.load_connection(conn)
        message_id = None
        if message_id_key:
            # Same queue row -> same Message-ID on every retry, so receivers can drop duplicates.
            domain = str(smtp_from).rpartition("@")[2].strip(" >") or "justup.invalid"
            message_id = f"<{message_id_key}@{domain}>"
        msg = build_email_message(
            subject=subject,
            html_body=html_body,
            text_body=text_body,
            from_addr=smtp_from,
            to_addr=to_addr,
            message_id=message_id,
        )
        smtp_transport.send_message(msg, config, timeout=30)
        return True

    async def _process_notification_spooler(
        self, now: datetime, generation: int | None = None, *, raise_errors: bool = False
    ) -> None:
        """
        Process the notification spooler queue (retries for failed notifications).

        Runs at _spooler_interval_seconds (default 10s) to avoid hammering.
        """
        generation = maintenance.current_generation() if generation is None else generation
        if self._last_spooler_run_at is not None:
            elapsed = (now - self._last_spooler_run_at).total_seconds()
            if elapsed < self._spooler_interval_seconds:
                return

        try:
            # First call runs a BEGIN IMMEDIATE that may wait for the SQLite busy timeout.
            def init_spooler():
                with maintenance.work_section(generation):
                    return get_spooler(self._get_conn)

            spooler = await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), init_spooler))

            def send_signal(phone: str, message: str, sender: str) -> bool:
                """Send Signal message, returns True on success."""
                try:
                    backend = get_signal_backend()
                    backend.send_message(phone, message, sender)
                    return True
                except Exception as e:
                    _log.warning("Spooler: Signal send failed: %s", e)
                    raise

            def send_email(
                to_addr: str, subject: str, text_body: str, html_body: str, message_id_key: str | None = None
            ) -> bool:
                """Send email, returns True on success (the spooler inspects this signature)."""
                return self._send_spooler_email(generation, to_addr, subject, text_body, html_body, message_id_key)

            # Process queue in a worker thread (SMTP/Signal I/O blocks). Only the claim and finalize
            # DB phases run in generation-tagged work sections; the network send runs outside, so a
            # restore never waits for it and a finalize after a restore is rejected as stale.
            processed, succeeded = await asyncio.to_thread(
                self._thread_call(self._epoch_for_thread(), spooler.process_queue_sync),
                send_signal,
                send_email,
                section=lambda: maintenance.work_section(generation),
                may_send=lambda: not maintenance.is_active() and maintenance.current_generation() == generation,
            )

            if processed > 0:
                _log.info(
                    "Spooler processed %d notifications (%d succeeded, %d failed/retried)",
                    processed,
                    succeeded,
                    processed - succeeded,
                )

            # Retention of sent/failed entries runs in the hourly DB maintenance, not on every spooler pass.

        except maintenance.MaintenanceActiveError:
            if raise_errors:
                raise
            return
        except Exception as e:
            _log.warning("Notification spooler error: %s", e)
            if raise_errors:
                raise

        self._last_spooler_run_at = now

    async def _process_alert_dispatch_outbox(self, generation: int | None = None) -> None:
        generation = maintenance.current_generation() if generation is None else generation

        def pending_dispatches():
            with maintenance.work_section(generation), self._db_conn() as conn:
                return sqlite_db.list_pending_alert_dispatches(conn, limit=20)

        rows = await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), pending_dispatches))

        failed = False
        for row in rows:
            error_type = None
            try:
                # An unparsable stored value fails this row only; it backs off like any other failure.
                payload = AlertPayload(
                    alert_id=row["alert_id"],
                    target_id=int(row["target_id"]),
                    target_name=row["target_name"],
                    failed_service=row["failed_service"],
                    status=AlertStatus.RESOLVED if row["event_type"] == "resolved" else AlertStatus.OPEN,
                    started_at=_stored_datetime(row["started_at"]) or utcnow(),
                    ended_at=_stored_datetime(row["ended_at"]),
                    duration_seconds=row["duration_seconds"],
                )

                def dispatch(alert_payload: AlertPayload = payload) -> Any:
                    with maintenance.work_section(generation), self._db_conn() as conn:
                        return self._get_dispatcher(conn).dispatch_alert(alert_payload)

                result = await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), dispatch))
                succeeded = result.channels_attempted == 0 or result.all_succeeded
                if not succeeded:
                    error_type = "DispatchIncomplete"
            except maintenance.MaintenanceActiveError:
                raise
            except Exception as exc:  # noqa: BLE001 - durable outbox retries the whole idempotent event
                succeeded = False
                error_type = type(exc).__name__

            retry_delay = 0
            if not succeeded:
                retry_delay = min(
                    5 * (2 ** min(int(row["attempts"]), 6)),
                    ALERT_DISPATCH_MAX_BACKOFF_SECONDS,
                )
                failed = True

            def record_attempt(
                alert_id: str, event_type: str, succeeded: bool, retry_delay: int, error_type: str | None
            ) -> None:
                with maintenance.work_section(generation), self._db_conn() as conn:
                    sqlite_db.record_alert_dispatch_attempt(
                        conn,
                        alert_id=alert_id,
                        event_type=event_type,
                        succeeded=succeeded,
                        retry_delay_seconds=retry_delay,
                        error=error_type,
                    )

            await asyncio.to_thread(
                self._thread_call(self._epoch_for_thread(), record_attempt),
                row["alert_id"],
                row["event_type"],
                succeeded,
                retry_delay,
                error_type,
            )

        if failed:
            raise RuntimeError("AlertDispatchPendingError")

    async def _handle_connectivity_issue(self, target_id: int, now: datetime, generation: int | None = None) -> None:
        """
        Handle a target check when connectivity is down.

        Does NOT record the target as "down" (that would be incorrect).
        Instead, sets status to "unknown" and reschedules.
        """
        generation = maintenance.current_generation() if generation is None else generation
        cfg = self._targets.get(target_id)
        if not cfg:
            return

        rt = self._rt.get(target_id)
        if not rt:
            return

        # Reschedule for after cooldown period
        rt.next_due = now + timedelta(seconds=CONNECTIVITY_COOLDOWN_SECONDS)

        # If we can't run checks due to connectivity/quality gate, do not let
        # "down since" timers accumulate (prevents false timeout-based alerts).
        if rt.current_alert_id is None:
            for k in rt.down_since_by_service:
                rt.down_since_by_service[k] = None
            rt.fail_timestamps.clear()
            rt.consecutive_failures = 0
            rt.consecutive_successes = 0

        if not cfg["is_enabled"]:
            return

        # Update status cache to reflect connectivity issue (NOT down!)
        try:

            def store_unknown_status() -> None:
                with maintenance.work_section(generation), self._db_conn() as conn:
                    existing = sqlite_db.get_target_status(conn, target_id)
                    uptime_percent = existing["uptime_percent"] if existing else None
                    uptime_percent_30d = existing["uptime_percent_30d"] if existing else None

                    sqlite_db.set_target_status_snapshot(
                        conn,
                        target_id,
                        ping_up=None,
                        ping_latency_ms=None,
                        http_up=None,
                        http_status=None,
                        http_latency_ms=None,
                        tcp_up=None,
                        tcp_latency_ms=None,
                        cert_days_left=None,
                        uptime_percent=uptime_percent,
                        uptime_percent_30d=uptime_percent_30d,
                        overall_status=TargetStatus.UNKNOWN,  # Already str constant
                    )
                    conn.commit()

            await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), store_unknown_status))
            event_bus.publish("target.status", {"target_id": target_id, "status": "unknown"})
            self._persistence_failures.discard((target_id, "status"))
        except maintenance.MaintenanceActiveError:
            return
        except Exception as e:  # noqa: BLE001 - scheduler-loop resilience boundary: log and continue
            self._persistence_failures.add((target_id, "status"))
            _log.warning("Failed to set unknown status for target %s (connectivity issue): %s", target_id, e)

    def _load_target_refresh_snapshot(self, generation: int):
        with maintenance.work_section(generation), self._db_conn() as conn:
            rows = sqlite_db.list_targets(conn)
            # A failure here must not look like "no open alerts"; the boundary handler retries next tick.
            alert_rows = sqlite_db.list_active_alerts(conn)
        return rows, alert_rows

    async def _refresh_targets_async(self, now: datetime, generation: int) -> None:
        snapshot = await asyncio.to_thread(
            self._thread_call(self._epoch_for_thread(), self._load_target_refresh_snapshot), generation
        )
        self._apply_target_refresh_snapshot(now, snapshot)

    def _refresh_targets(self, now: datetime) -> None:
        snapshot = self._load_target_refresh_snapshot(maintenance.current_generation())
        self._apply_target_refresh_snapshot(now, snapshot)

    def _apply_target_refresh_snapshot(self, now: datetime, snapshot) -> None:
        rows, alert_rows = snapshot

        # Use a regular dict to support multiple alerts per target (cert + availability).
        open_alerts: dict[int, list[dict]] = {}
        for row in alert_rows:
            try:
                started_at = _stored_datetime(row[2] or None)
            except (ValueError, TypeError) as e:
                _log.warning("Open alert %s has an unparsable started_at: %s", row[1], e)
                started_at = None
            open_alerts.setdefault(row[0], []).append(
                {"alert_id": row[1], "started_at": started_at, "failed_service": row[3]}
            )

        seen: set[int] = set()
        for r in rows:
            tid = int(r["id"])
            seen.add(tid)
            interval = int(r["interval_seconds"])
            cfg = {
                "id": tid,
                "name": r["name"],
                "is_enabled": bool(r["is_enabled"]),
                "interval_seconds": interval,
                "retention_days": int(r["retention_days"]),
                "_updated_at": r["updated_at"],
                "enable_ping": bool(r["enable_ping"]),
                "enable_http_check": bool(r["enable_http_check"]),
                "enable_cert_expiration": bool(r["enable_cert_expiration"]),
                "enable_tcp_connect": bool(r["enable_tcp_connect"]),
                "ping_host": r["ping_host"],
                "http_url": r["http_url"],
                "http_username": r["http_username"],
                "http_password": _decrypt_password(r["http_password"]),
                "http_prefer_head": bool(r["http_prefer_head"]),
                "http_basic_auth_enabled": bool(r["http_basic_auth_enabled"]),
                "http_success_codes": r["http_success_codes"] or None,
                "http_port": int(r["http_port"]) if r["http_port"] else None,
                "cert_host": r["cert_host"],
                "cert_port": int(r["cert_port"]) if r["cert_port"] else None,
                "ignore_cert_errors": bool(r["ignore_cert_errors"]),
                "host": r["host"],
                "tcp_host": r["tcp_host"],
                "tcp_ports": _stored_tcp_ports(r["tcp_ports"]),
                "enable_udp_scan": bool(_row_value(r, "enable_udp_scan", 0)),
                "udp_ports": _stored_udp_ports(_row_value(r, "udp_ports", "")),
                "max_retries": int(r["max_retries"]),
                # The DB CHECK only forbids <= 0, so a restored backup can exceed the API maximum.
                "down_alert_delay_minutes": min(
                    TARGET_DOWN_ALERT_DELAY_MINUTES_MAX,
                    max(TARGET_DOWN_ALERT_DELAY_MINUTES_MIN, int(r["down_alert_delay_minutes"])),
                ),
                "auto_close_alert": bool(r["auto_close_alert"]),
                "_jitter_offset": _stable_jitter_offset(tid),
            }
            previous = self._targets.get(tid)
            self._targets[tid] = cfg
            if tid in self._rt:
                rt = self._rt[tid]
                enabled = set(_restorable_services(cfg, "")) if cfg["is_enabled"] else set()
                for service in rt.down_since_by_service:
                    if service not in enabled:
                        rt.down_since_by_service[service] = None
            if (
                previous is not None
                and tid in self._rt
                and self._udp_scan_target(previous) != self._udp_scan_target(cfg)
            ):
                self._drop_udp_scan(self._rt[tid])
            if tid not in self._rt:
                offset = cfg["_jitter_offset"]
                if self._initial_load_done:
                    # Created while running: first measurement right away, then the aligned schedule
                    next_due = now
                else:
                    # Startup: align to next interval boundary + jitter to spread the load
                    next_due = max(_align_to_interval(now, interval, offset), now)
                rt = TargetRuntime(next_due=next_due)

                # Restore open alert state from database (idempotency on restart)
                if tid in open_alerts:
                    for alert_info in open_alerts[tid]:
                        failed_service = alert_info["failed_service"] or ""

                        # Distinguish between cert alerts and availability alerts
                        if "CERT" in failed_service.upper():
                            # Cert expiry alert
                            rt.cert_alert_sent = True
                            rt.cert_alert_id = alert_info["alert_id"]
                            _log.info(
                                "Restored cert alert %s for target %d",
                                rt.cert_alert_id,
                                tid,
                            )
                        else:
                            # Availability alert
                            rt.current_alert_id = alert_info["alert_id"]
                            # Restore down_since only for enabled availability checks named by the
                            # alert (all enabled ones if it names none); others stay None.
                            started = alert_info["started_at"]
                            if started:
                                for k in _restorable_services(cfg, failed_service):
                                    rt.down_since_by_service[k] = started
                            rt.failed_services = {failed_service} if failed_service else set()
                            earliest_down = min(
                                (s for s in rt.down_since_by_service.values() if s),
                                default=None,
                            )
                            _log.info(
                                "Restored open alert %s for target %d (down since %s)",
                                rt.current_alert_id,
                                tid,
                                earliest_down,
                            )

                self._rt[tid] = rt
                _log.debug("Target %s scheduled at %s (offset=%ds)", tid, next_due, offset)

        self._initial_load_done = True

        for tid in list(self._targets.keys()):
            if tid not in seen:
                self.forget_target(tid)

    @staticmethod
    def _udp_scan_target(cfg: dict[str, Any]) -> tuple[str, bool]:
        """What a UDP scan result belongs to: the scanned host and whether UDP scanning is on."""
        return protocol_scan_hosts(cfg)["udp"], bool(cfg.get("enable_udp_scan"))

    @staticmethod
    def _drop_udp_scan(rt: TargetRuntime) -> None:
        """Cancel a running UDP scan and forget results of the old host/configuration."""
        if rt.udp_task is not None and not rt.udp_task.done():
            rt.udp_task.cancel()
        rt.udp_task = None
        rt.udp_result = {}
        rt.udp_result_at = None
        rt.udp_last_started = None
        rt.udp_closed_streak.clear()

    def _snapshot_current(self, target_id: int, cfg: dict[str, Any]) -> bool:
        # The caller's work section already covers this thread; sections must not nest.
        with self._db_conn() as conn:
            return self._target_matches_snapshot(conn, target_id, cfg)

    @staticmethod
    def _target_matches_snapshot(conn, target_id: int, cfg: dict[str, Any]) -> bool:
        current = sqlite_db.get_target(conn, target_id)
        if current is None:
            return False
        expected_updated_at = cfg.get("_updated_at")
        return expected_updated_at is None or current["updated_at"] == expected_updated_at

    async def _run_target(self, target_id: int, now: datetime, generation: int | None = None) -> None:
        generation = maintenance.current_generation() if generation is None else generation
        cfg = self._targets.get(target_id)
        if not cfg:
            return

        interval = max(5, int(cfg["interval_seconds"]))
        offset = cfg.get("_jitter_offset", 0)
        ttl_seconds = _lock_ttl_seconds(interval)

        rt = self._rt.get(target_id)
        if not rt:
            self._rt[target_id] = TargetRuntime(next_due=now)
            rt = self._rt[target_id]

        # Try to acquire lock (idempotency: prevent duplicate checks on restart)
        lock_acquired = False
        try:

            def acquire_lock() -> bool | None:
                with maintenance.work_section(generation), self._db_conn() as conn:
                    if not self._target_matches_snapshot(conn, target_id, cfg):
                        return None
                    return sqlite_db.try_lock_target(conn, target_id, self._run_id, ttl_seconds)

            acquired = await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), acquire_lock))
            if acquired is None:
                self._refresh_requested = True
                return
            lock_acquired = acquired
        except maintenance.MaintenanceActiveError:
            return
        except Exception as e:  # noqa: BLE001 - scheduler-loop resilience boundary: log and continue
            _log.warning("Failed to acquire lock for target %d: %s", target_id, e)

        if not lock_acquired:
            # Already locked by another scheduler or recent run
            _log.debug("Target %d is locked, skipping check", target_id)
            rt.next_due = _align_to_interval(utcnow(), interval, offset)
            return

        # The lock outlives a slow check: it is renewed while the check runs and verified before results are written.
        lock_lost = asyncio.Event()
        storage_generation = tsdb_db.storage_generation()
        heartbeat = asyncio.create_task(self._keep_target_lock(target_id, ttl_seconds, generation, lock_lost))
        publication = ExitStack()
        try:

            def _log_check_failure(
                service: str, message: str, attempt: int, max_retries: int, level: str = "warning"
            ) -> None:
                """
                Log check failure only on state change (reduces noise for persistent failures).

                Args:
                        service: Service identifier (e.g., "ping", "http", "tcp_443")
                        message: Log message
                        attempt: Current retry attempt (0-based)
                        max_retries: Maximum retries configured
                        level: Log level ("warning" or "debug")
                """
                retry_info = f"[{attempt + 1}/{max_retries + 1}]"
                message_with_retry = f"{retry_info} {message}"

                failure_key = f"{service}:{message}"
                is_new_failure = failure_key not in rt.last_logged_failures

                if is_new_failure:
                    # State change: log at warning level
                    if level == "warning":
                        _log.warning(message_with_retry)
                    else:
                        _log.debug(message_with_retry)
                    rt.last_logged_failures.add(failure_key)
                else:
                    # Repeated failure: log at debug only
                    _log.debug("%s (repeated)", message_with_retry)

            if not cfg["is_enabled"]:
                rt.next_due = _align_to_interval(utcnow(), interval, offset)
                return

            max_retries = int(cfg.get("max_retries", 5))
            cert_host: str | None = None

            snapshot: dict[str, Any] = {
                "ping_up": None,
                "ping_latency_ms": None,
                "http_up": None,
                "http_status": None,
                "http_latency_ms": None,
                "tcp_up": None,
                "tcp_latency_ms": None,
                "udp_up": None,
                "cert_days_left": None,
            }

            for attempt in range(max_retries + 1):
                # If target was deleted while this task is running, abort to avoid writing new metrics
                if target_id not in self._targets:
                    return

                availability_results: list[bool] = []
                timeout_seen = False

                # Ping
                if cfg["enable_ping"]:
                    p_host = str(cfg.get("ping_host") or cfg.get("host") or "")
                    res = None
                    if not p_host:
                        _log.warning("Target %s: ping enabled but no host configured", target_id)
                        ping_ok = False
                    else:
                        # Strip www. prefix for ICMP ping (many servers don't respond to www. pings)
                        if p_host.lower().startswith("www."):
                            p_host = p_host[4:]
                        res = await checks.ping(p_host)
                        ping_ok = bool(res.ok)
                        if not ping_ok:
                            if res and checks.is_retryable_detail(res.detail):
                                timeout_seen = True
                            _log_check_failure(
                                "ping",
                                f"PING failed for target {target_id} ({p_host}): {res.detail}",
                                attempt,
                                max_retries,
                            )
                        else:
                            # Clear logged failures on success
                            rt.last_logged_failures = {k for k in rt.last_logged_failures if not k.startswith("ping:")}
                    availability_results.append(ping_ok)
                    lat_ms = float(res.latency_ms) if (res and res.latency_ms is not None) else None
                    snapshot["ping_up"] = 1 if ping_ok else 0
                    snapshot["ping_latency_ms"] = lat_ms

                # HTTP Check
                if cfg["enable_http_check"]:
                    h_url = str(cfg.get("http_url") or "")
                    if not h_url and cfg.get("host"):
                        h_url = f"https://{cfg['host']}/"
                    # IMPORTANT: honor configured custom port (e.g. 8443) if URL didn't include it
                    h_url = _apply_http_port_override(h_url, cfg.get("http_port"))
                    res = None
                    if not h_url:
                        _log.warning("Target %s: http enabled but no URL configured", target_id)
                        http_ok = False
                    else:
                        basic_auth = None
                        if cfg.get("http_basic_auth_enabled") and cfg.get("http_username") and cfg.get("http_password"):
                            basic_auth = (str(cfg["http_username"]), str(cfg["http_password"]))
                        # Use HEAD by default (avoids affecting visitor counters), unless disabled
                        prefer_head = cfg.get("http_prefer_head", True)
                        res = await checks.http_head(
                            h_url,
                            basic_auth=basic_auth,
                            prefer_head=prefer_head,
                            success_status_codes=cfg.get("http_success_codes"),
                            ignore_cert_errors=cfg.get("ignore_cert_errors", False),
                            target_id=target_id,
                        )
                        http_ok = bool(res.ok) if res else False
                        if not http_ok:
                            if res and checks.is_retryable_detail(res.detail):
                                timeout_seen = True
                            status = None
                            if res and isinstance(res.value, dict) and "status" in res.value:
                                status = res.value.get("status")
                            detail = (
                                res.detail
                                if (res and res.detail)
                                else (f"HTTP {status}" if status is not None else "Unknown error")
                            )
                            _log_check_failure(
                                "http",
                                f"HTTP failed for target {target_id} ({redact_url(h_url)}): {detail}",
                                attempt,
                                max_retries,
                            )
                        else:
                            # Clear logged failures on success
                            rt.last_logged_failures = {k for k in rt.last_logged_failures if not k.startswith("http:")}
                    availability_results.append(http_ok)
                    lat_ms = float(res.latency_ms) if (res and res.latency_ms is not None) else None
                    http_code = None
                    if res and isinstance(res.value, dict) and "status" in res.value:
                        http_code = int(res.value["status"])
                    snapshot["http_up"] = 1 if http_ok else 0
                    snapshot["http_latency_ms"] = lat_ms
                    snapshot["http_status"] = http_code

                if attempt == 0:
                    # Cert Expiration (informational only)
                    snapshot["cert_days_left"] = None
                    cert_host = None
                    cert_port = 443
                    if cfg["enable_cert_expiration"]:
                        try:
                            cert_host, cert_port = resolve_cert_target(cfg)
                        except ValueError as e:
                            _log.warning("Target %s: invalid certificate target configuration: %s", target_id, e)
                            cert_host = cfg.get("cert_host") or cfg.get("host")
                    if cert_host:
                        res = await checks.cert_expiration(
                            cert_host,
                            cert_port,
                            ignore_cert_errors=cfg.get("ignore_cert_errors", False),
                        )
                        if isinstance(res.value, dict) and "remaining_days" in res.value:
                            # floor: negative only once the expiry time has actually passed
                            days_left = math.floor(res.value["remaining_days"])
                            snapshot["cert_days_left"] = days_left
                            _log.debug("Target %s: cert check OK, %d days left", target_id, days_left)
                        else:
                            _log.warning(
                                "Target %s: cert check failed for %s:%d - %s",
                                target_id,
                                cert_host,
                                cert_port,
                                res.detail if res else "no result",
                            )
                    elif cfg["enable_cert_expiration"]:
                        _log.warning("Target %s: cert check enabled but no host could be determined", target_id)

                # TCP Connect (Multi-Port)
                if cfg["enable_tcp_connect"]:
                    t_host = protocol_scan_hosts(cfg)["tcp"]
                    tcp_ports: list[int] = cfg.get("tcp_ports") or []

                    if not t_host or not tcp_ports:
                        if not tcp_ports:
                            _log_check_failure(
                                "tcp_config",
                                f"TCP check for target {target_id} skipped: stored tcp_ports is invalid",
                                attempt,
                                max_retries,
                            )
                        else:
                            _log.warning("Target %s: tcp enabled but no host configured", target_id)
                        for port in tcp_ports:
                            snapshot[f"tcp_up_{port}"] = 0
                            snapshot[f"tcp_ms_{port}"] = None
                        snapshot["tcp_port_status"] = json.dumps({str(port): "down" for port in tcp_ports})
                        snapshot["tcp_up"] = 0
                        snapshot["tcp_latency_ms"] = None
                        availability_results.append(False)
                    else:
                        all_ports_ok = True
                        total_latency_ms = 0.0
                        latency_count = 0
                        num_ports = len(tcp_ports)

                        # Connection starts stay staggered by the same jitter as before; the host is resolved once.
                        start_delays: list[float] = []
                        stagger_ms = 0
                        for i in range(num_ports):
                            if i > 0:
                                stagger_ms += TCP_PORT_JITTER_BASE_MS + random.randint(  # noqa: S311 - scheduling jitter, not security-sensitive
                                    0,
                                    min(TCP_PORT_JITTER_MAX_MS, 50 * num_ports),
                                )
                            start_delays.append(stagger_ms / 1000.0)
                        port_results = await checks.tcp_connect_ports(t_host, tcp_ports, start_delays=start_delays)

                        for port, res in zip(tcp_ports, port_results, strict=True):
                            port_ok = bool(res.ok)
                            lat_ms = float(res.latency_ms) if (res and res.latency_ms is not None) else None

                            snapshot[f"tcp_up_{port}"] = 1 if port_ok else 0
                            snapshot[f"tcp_ms_{port}"] = lat_ms

                            if not port_ok:
                                if res and checks.is_retryable_detail(res.detail):
                                    timeout_seen = True
                                all_ports_ok = False
                                _log_check_failure(
                                    f"tcp_{port}",
                                    f"TCP failed for target {target_id} ({t_host}:{port}): "
                                    f"{res.detail or 'connection failed'}",
                                    attempt,
                                    max_retries,
                                )
                            else:
                                _log.debug("Target %s: TCP port %d OK (%.1fms)", target_id, port, lat_ms or 0)
                                # Clear logged failures on success
                                rt.last_logged_failures = {
                                    k for k in rt.last_logged_failures if not k.startswith(f"tcp_{port}:")
                                }
                                if lat_ms is not None:
                                    total_latency_ms += lat_ms
                                    latency_count += 1

                        snapshot["tcp_port_status"] = json.dumps(
                            {
                                str(port): PortStatus.UP if snapshot.get(f"tcp_up_{port}") == 1 else PortStatus.DOWN
                                for port in tcp_ports
                            }
                        )
                        snapshot["tcp_up"] = 1 if all_ports_ok else 0
                        snapshot["tcp_latency_ms"] = (total_latency_ms / latency_count) if latency_count > 0 else None
                        availability_results.append(all_ports_ok)

                # Determine overall_ok explicitly: None if no checks, else all must pass
                if not availability_results:
                    # No checks enabled → will be marked as "disabled" downstream
                    overall_ok = None
                else:
                    overall_ok = all(availability_results)

                if overall_ok:
                    break
                # Only retry on timeouts (spec: timeout -> exponential retries)
                if attempt >= max_retries or not timeout_seen:
                    break

                backoff = min(2 ** (attempt + 1), MAX_BACKOFF_SECONDS)
                _log.debug(
                    "Target %s: timeout retry attempt %d/%d after %ds",
                    target_id,
                    attempt + 1,
                    max_retries,
                    backoff,
                )
                await asyncio.sleep(backoff)

            # UDP runs as a background scan; the cycle only consumes its latest fresh result.
            udp_checks: list[checks.PortCheck] = []
            if cfg.get("enable_udp_scan") and cfg.get("udp_ports"):
                udp_checks = await self._udp_cycle(target_id, cfg, rt, utcnow(), generation)
                snapshot["udp_up"] = self._udp_aggregate(udp_checks)
            tcp_checks = self._tcp_port_checks(cfg, snapshot)
            rt.down_endpoints = {
                "tcp": [f"tcp:{c.port}" for c in tcp_checks if c.status == PortStatus.DOWN],
                "udp": [f"udp:{c.port}" for c in udp_checks if c.status == PortStatus.DOWN],
            }

            # If target was deleted while this task is running, abort to avoid writing new metrics
            if target_id not in self._targets:
                return

            # Fencing: results of a check whose lock is gone could duplicate another scheduler's measurement.
            if lock_lost.is_set() or not await self._renew_target_lock(target_id, ttl_seconds, generation):
                _log.warning("Target %s: check lock was lost, discarding results", target_id)
                return

            # Write-once policy: persist at most one point per metric per interval
            try:
                with maintenance.work_section(generation):
                    if not await asyncio.to_thread(
                        self._thread_call(self._epoch_for_thread(), self._snapshot_current),
                        target_id,
                        cfg,
                    ):
                        self._refresh_requested = True
                        return

                    # One stamp for all points of this cycle: the availability aggregation relies on it
                    # (app/utils/uptime_metric.py) and must not depend on how long storing takes.
                    cycle_at = utcnow()
                    points: list[tuple[str, int | float]] = []

                    def put(metric: str, value: int | float) -> None:
                        points.append((metric, value))

                    if cfg["enable_ping"] and snapshot["ping_up"] is not None:
                        put("ping_up", int(snapshot["ping_up"]))
                        if snapshot["ping_latency_ms"] is not None:
                            put("ping_ms", float(snapshot["ping_latency_ms"]))

                    if cfg["enable_http_check"] and snapshot["http_up"] is not None:
                        put("http_up", int(snapshot["http_up"]))
                        if snapshot["http_latency_ms"] is not None:
                            put("http_ms", float(snapshot["http_latency_ms"]))
                        if snapshot["http_status"] is not None:
                            put("http_status", int(snapshot["http_status"]))

                    if cfg["enable_tcp_connect"] and snapshot["tcp_up"] is not None:
                        put("tcp_up", int(snapshot["tcp_up"]))
                        if snapshot["tcp_latency_ms"] is not None:
                            put("tcp_ms", float(snapshot["tcp_latency_ms"]))

                        for port in cfg.get("tcp_ports") or []:
                            port_up = snapshot.get(f"tcp_up_{port}")
                            port_ms = snapshot.get(f"tcp_ms_{port}")
                            if port_up is not None:
                                put(f"tcp_up_{port}", int(port_up))
                            if port_ms is not None:
                                put(f"tcp_ms_{port}", float(port_ms))

                    # Ternary UDP state: only confirmed ports get a 0/1 point; UNKNOWN is its own flag
                    # series, so it can never be read as down (and the gap stays explainable).
                    # Points exist only for a scan that just ended: a cached result is never re-emitted as a
                    # new measurement (no artificial downtime from one scan).
                    new_udp = udp_checks if rt.udp_new_result else []
                    for c in new_udp:
                        if c.status == PortStatus.UNKNOWN:
                            put(f"udp_unknown_{c.port}", 1)
                        else:
                            put(f"udp_up_{c.port}", 1 if c.status == PortStatus.UP else 0)
                    # Same ternary state as the live status: written only when known (all up, or one down).
                    udp_aggregate = self._udp_aggregate(new_udp)
                    if udp_aggregate is not None:
                        put("udp_up", udp_aggregate)

                    if cfg["enable_cert_expiration"] and snapshot["cert_days_left"] is not None:
                        put("cert_days_left", float(snapshot["cert_days_left"]))

                # Disk writes run in a worker thread so a slow volume cannot stall the event loop.
                written = await asyncio.to_thread(
                    self._thread_call(self._epoch_for_thread(), self._write_metric_points),
                    generation,
                    target_id,
                    int(cfg["retention_days"]),
                    cycle_at,
                    points,
                    lock_lost,
                    storage_generation,
                )
                if not written:
                    if not lock_lost.is_set():
                        self._persistence_failures.add((target_id, "tsdb"))
                    _log.warning("Target %s: metric batch was not persisted, discarding results", target_id)
                    return
            except maintenance.MaintenanceActiveError:
                return
            except Exception as e:  # noqa: BLE001 - scheduler-loop resilience boundary: log and continue
                self._persistence_failures.add((target_id, "tsdb"))
                _log.warning("Failed to write TSDB metrics for target %s: %s", target_id, e)
            else:
                self._persistence_failures.discard((target_id, "tsdb"))

            async def _compute_uptime_percent(hours: int = 24) -> float | None:
                """Uptime of the window under the same rule as the overall status: all enabled checks up."""
                metrics = enabled_availability_metrics(cfg)
                if not metrics:
                    return None
                up, total = await asyncio.to_thread(
                    tsdb_db.count_availability,
                    self._tsdb_dir,
                    target_id=target_id,
                    metrics=metrics,
                    since=now - timedelta(hours=hours),
                )
                return (up / total * 100.0) if total else None

            overall_status = self._overall_status(cfg, snapshot)
            status_persisted = False
            try:
                uptime_percent: float | None = None
                uptime_percent_30d: float | None = None
                calculate_uptime = rt.last_uptime_calc_at is None or (now - rt.last_uptime_calc_at) >= timedelta(
                    minutes=5
                )
                if calculate_uptime:
                    uptime_percent = await _compute_uptime_percent(hours=24)
                    uptime_percent_30d = await _compute_uptime_percent(hours=24 * 30)

                # Native reads have closed; retain admission through every publication, not just append.
                publication.enter_context(tsdb_db.file_user(self._tsdb_dir, storage_generation))
            except maintenance.MaintenanceActiveError, tsdb_db.StoreBusyError:
                return
            except Exception as e:  # noqa: BLE001 - scheduler-loop resilience boundary: retry next cycle
                self._persistence_failures.add((target_id, "status"))
                _log.warning("Failed to prepare status cache for target %s: %s", target_id, e)
                return

            try:
                if cfg["enable_cert_expiration"] and snapshot.get("cert_days_left") is not None and cert_host:
                    await self._maybe_cert_alert(
                        target_id=target_id,
                        target_name=str(cfg["name"]),
                        days_left=int(snapshot["cert_days_left"]),
                        cert_host=str(cert_host),
                        generation=generation,
                        storage_generation=storage_generation,
                    )

                # per-service down-since tracking
                now_ts = now

                def _update_service(service: str, is_ok: int | None) -> None:
                    if is_ok == 1:
                        rt.down_since_by_service[service] = None
                    elif is_ok == 0 and rt.down_since_by_service[service] is None:
                        rt.down_since_by_service[service] = now_ts

                # Keep network checks and TSDB reads outside the restore guard. Revalidate the target
                # snapshot before writing so a target changed during the network checks is not updated
                # with a result from its old configuration.
                def persist_status() -> bool:
                    nonlocal uptime_percent, uptime_percent_30d
                    with maintenance.work_section(generation), self._publication_conn(storage_generation) as conn:
                        if not self._target_matches_snapshot(conn, target_id, cfg):
                            return False
                        if not calculate_uptime:
                            row = sqlite_db.get_target_status(conn, target_id)
                            uptime_percent = (
                                row["uptime_percent"] if (row and "uptime_percent" in row.keys()) else None  # noqa: SIM118
                            )
                            uptime_percent_30d = (
                                row["uptime_percent_30d"] if (row and "uptime_percent_30d" in row.keys()) else None  # noqa: SIM118
                            )
                        self._persist_tcp_ports(conn, target_id, tcp_checks)
                        sqlite_db.set_target_status_snapshot(
                            conn,
                            target_id,
                            ping_up=snapshot["ping_up"],
                            ping_latency_ms=snapshot["ping_latency_ms"],
                            http_up=snapshot["http_up"],
                            http_status=snapshot["http_status"],
                            http_latency_ms=snapshot["http_latency_ms"],
                            tcp_up=snapshot["tcp_up"],
                            tcp_latency_ms=snapshot["tcp_latency_ms"],
                            tcp_port_status=snapshot.get("tcp_port_status"),
                            cert_days_left=snapshot["cert_days_left"],
                            uptime_percent=uptime_percent,
                            uptime_percent_30d=uptime_percent_30d,
                            overall_status=overall_status,
                        )
                        return True

                if not await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), persist_status)):
                    self._refresh_requested = True
                    return
                status_persisted = True
                # Runtime state belongs to the event loop; a check disabled by a refresh during the
                # await must not get its down timer back from this (older) result.
                live = self._targets.get(target_id) or {}

                def still_enabled(flag: str) -> bool:
                    return bool(cfg.get(flag) and live.get(flag))

                if still_enabled("enable_http_check"):
                    _update_service("http", snapshot.get("http_up"))
                if still_enabled("enable_ping"):
                    _update_service("ping", snapshot.get("ping_up"))
                if still_enabled("enable_tcp_connect"):
                    _update_service("tcp", snapshot.get("tcp_up"))
                if still_enabled("enable_udp_scan") and availability_check_enabled(cfg, "udp", "enable_udp_scan"):
                    _update_service("udp", snapshot.get("udp_up"))
                    if snapshot.get("udp_up") is None:
                        rt.down_since_by_service["udp"] = None  # UNKNOWN restarts the confirmation
                if still_enabled("enable_cert_expiration") and snapshot.get("cert_days_left") is not None:
                    _update_service("cert", 1)
                # A switched-off check must not keep a "down since" time: it would raise a DOWN alert
                # that no later result can resolve.
                for service, flag in (
                    ("http", "enable_http_check"),
                    ("ping", "enable_ping"),
                    ("tcp", "enable_tcp_connect"),
                ):
                    if not still_enabled(flag):
                        rt.down_since_by_service[service] = None
                if not (still_enabled("enable_udp_scan") and availability_check_enabled(cfg, "udp", "enable_udp_scan")):
                    rt.down_since_by_service["udp"] = None
                if calculate_uptime and uptime_percent is not None:
                    rt.last_uptime_calc_at = now
                event_bus.publish("target.status", {"target_id": target_id, "status": str(overall_status)})
            except maintenance.MaintenanceActiveError:
                return
            except tsdb_db.StoreBusyError:
                _log.debug("Target %s: storage reset refused stale publication", target_id)
                return
            except Exception as e:  # noqa: BLE001 - scheduler-loop resilience boundary: log and continue
                self._persistence_failures.add((target_id, "status"))
                _log.warning("Failed to update status cache for target %s: %s", target_id, e)
            else:
                self._persistence_failures.discard((target_id, "status"))

            # Points are already appended to the TSDB here, so charts are stale even if the status write failed.
            event_bus.publish("target.measurement", {"target_id": target_id})

            overall_ok = overall_status == TargetStatus.UP
            # A failed status write defers alert evaluation to the next successful check, so
            # alerts never contradict target_status.
            if status_persisted and overall_status != TargetStatus.DISABLED:
                await self._maybe_alert(
                    target_id=target_id,
                    target_name=str(cfg["name"]),
                    overall_ok=overall_ok,
                    overall_status=overall_status,
                    generation=generation,
                    storage_generation=storage_generation,
                )

        finally:
            publication.close()
            rt.next_due = _align_to_interval(utcnow(), interval, offset)
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                # Swallow only the heartbeat's own cancellation, never ours.
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    await self._release_target_lock(target_id)
                    raise
            await self._release_target_lock(target_id)

    @staticmethod
    def _udp_aggregate(udp_checks: list[checks.PortCheck]) -> int | None:
        """Ternary UDP state: 0 if any port is confirmed down, 1 if all are up, None (UNKNOWN) otherwise."""
        statuses = [c.status for c in udp_checks]
        if PortStatus.DOWN in statuses:
            return 0
        if statuses and all(st == PortStatus.UP for st in statuses):
            return 1
        return None

    @staticmethod
    def _overall_status(cfg: dict[str, Any], snapshot: dict[str, Any]) -> str:
        """Overall status from the enabled checks; a confirmed outage outranks any unknown result."""
        # An unconfirmed UDP port (filtered, open|filtered, scan failure, stale result) is None, never 0.
        values: list[int | None] = [
            snapshot.get(metric)
            for svc, flag, metric in AVAILABILITY_CHECKS
            if availability_check_enabled(cfg, svc, flag)
        ]
        if not values:
            return TargetStatus.DISABLED
        if any(v == 0 for v in values):
            return TargetStatus.DOWN
        if any(v is None for v in values):
            return TargetStatus.UNKNOWN
        return TargetStatus.UP

    @staticmethod
    def _tcp_port_checks(cfg: dict[str, Any], snapshot: dict[str, Any]) -> list[checks.PortCheck]:
        """Per-port TCP outcomes of this cycle; an open port proves transport reachability only."""
        if not cfg.get("enable_tcp_connect"):
            return []
        result = []
        for port in cfg.get("tcp_ports") or []:
            up = snapshot.get(f"tcp_up_{port}")
            if up is None:
                continue
            result.append(
                checks.PortCheck(
                    "tcp",
                    port,
                    PortStatus.UP if up == 1 else PortStatus.DOWN,
                    "open" if up == 1 else "closed",
                    None,
                    snapshot.get(f"tcp_ms_{port}"),
                )
            )
        return result

    @staticmethod
    def _persist_tcp_ports(conn, target_id: int, port_checks: list[checks.PortCheck]) -> None:
        """Store the latest per-port TCP status; service identity is left to explicit re-detection."""
        for c in port_checks:
            sqlite_db.update_network_port_status(
                conn, target_id, c.protocol, c.port, c.status, c.detail, raw_state=c.raw_state, latency_ms=c.latency_ms
            )

    async def _udp_cycle(
        self, target_id: int, cfg: dict[str, Any], rt: TargetRuntime, now: datetime, generation: int | None
    ) -> list[checks.PortCheck]:
        """Start a due UDP scan in the background and return the latest fresh per-port outcome.

        At most one scan runs per target. A due cycle that finds the previous scan still running is
        skipped (counted and logged); results older than two UDP intervals are UNKNOWN, never DOWN.
        """
        ports: list[int] = list(cfg["udp_ports"])
        interval = max(5, int(cfg["interval_seconds"]))
        udp_interval = udp_interval_seconds(interval)
        if not rt.udp_seeded:
            # Marked seeded only after the persisted state was read: a maintenance refusal propagates and a
            # failed read is retried in the next cycle instead of silently skipping the seeding for good.
            rt.udp_seeded = await asyncio.to_thread(
                self._thread_call(self._epoch_for_thread(), self._seed_udp_result), target_id, rt, generation
            )
        elapsed = (now - rt.udp_last_started).total_seconds() if rt.udp_last_started else None
        # Below the UDP minimum the scan waits for it strictly (next regular cycle after it). At or above it the
        # target cycle is the cadence, so half a cycle only absorbs timing drift and avoids a skipped cycle.
        drift_tolerance = interval / 2 if udp_interval == interval else 0
        due = elapsed is None or elapsed >= udp_interval - drift_tolerance
        if rt.udp_task is not None and rt.udp_task.done():
            rt.udp_task = None
        if due and rt.udp_task is None:
            host = protocol_scan_hosts(cfg)["udp"]
            if host:
                rt.udp_last_started = now
                rt.udp_task = asyncio.create_task(
                    self._run_udp_scan(target_id, host, ports, udp_interval, rt, generation)
                )
                rt.udp_skipped_cycles = 0
        elif due:
            rt.udp_skipped_cycles += 1
            _log.log(
                logging.WARNING if rt.udp_skipped_cycles == 1 else logging.DEBUG,
                "Target %s: UDP scan still running, cycle skipped (%d in a row); results turn UNKNOWN when stale",
                target_id,
                rt.udp_skipped_cycles,
            )
        rt.udp_new_result = rt.udp_unconsumed
        rt.udp_unconsumed = False
        max_age = udp_interval * UDP_RESULT_MAX_AGE_FACTOR
        fresh = rt.udp_result_at is not None and (now - rt.udp_result_at).total_seconds() <= max_age
        outcome = []
        for port in ports:
            known = rt.udp_result.get(port) if fresh else None
            outcome.append(known or checks.PortCheck("udp", port, PortStatus.UNKNOWN, None, "no fresh result"))
        return outcome

    def _seed_udp_result(self, target_id: int, rt: TargetRuntime, generation: int | None) -> bool:
        """After a restart, reuse the persisted per-port status so a fresh result is not thrown away.

        Returns True once the persisted state was read (even if nothing was usable). Maintenance and stale-run
        refusals propagate; any other read failure returns False so the seeding is retried.
        """
        try:
            with maintenance.work_section(generation), self._db_conn() as conn:
                rows = sqlite_db.list_network_ports(conn, target_id)
        except maintenance.MaintenanceActiveError:
            raise
        except Exception as exc:  # noqa: BLE001 - seeding is best effort; UNKNOWN is the safe default
            _log.debug("Target %s: could not seed UDP state: %s", target_id, exc)
            return False
        oldest: datetime | None = None
        for row in rows:
            checked_at = _stored_datetime(row["checked_at"])
            if row["protocol"] != "udp" or checked_at is None or row["status"] not in (PortStatus.UP, PortStatus.DOWN):
                continue
            rt.udp_result[row["port"]] = checks.PortCheck(
                "udp", row["port"], row["status"], row["raw_state"], row["detail"]
            )
            if row["status"] == PortStatus.DOWN:
                rt.udp_closed_streak[row["port"]] = UDP_CONFIRM_SCANS  # a stored DOWN was already confirmed
            oldest = checked_at if oldest is None else min(oldest, checked_at)
        rt.udp_result_at = oldest
        rt.udp_last_started = oldest
        return True

    @staticmethod
    def _confirm_udp_closed(rt: TargetRuntime, outcome: dict[int, checks.PortCheck]) -> dict[int, checks.PortCheck]:
        """Report DOWN only after UDP_CONFIRM_SCANS consecutive ``closed`` scans of a port.

        The first closed result keeps the previous UP (or is UNKNOWN); any other result resets the streak.
        The Nmap state itself stays unchanged in ``raw_state``.
        """
        confirmed: dict[int, checks.PortCheck] = {}
        for port, c in outcome.items():
            if c.status != PortStatus.DOWN:
                rt.udp_closed_streak[port] = 0
                confirmed[port] = c
                continue
            streak = rt.udp_closed_streak.get(port, 0) + 1
            rt.udp_closed_streak[port] = streak
            if streak >= UDP_CONFIRM_SCANS:
                confirmed[port] = c
                continue
            previous = rt.udp_result.get(port)
            keep = PortStatus.UP if previous is not None and previous.status == PortStatus.UP else PortStatus.UNKNOWN
            confirmed[port] = checks.PortCheck("udp", port, keep, c.raw_state, "closed, awaiting confirmation scan")
        return confirmed

    async def _run_udp_scan(
        self, target_id: int, host: str, ports: list[int], udp_interval: int, rt: TargetRuntime, generation: int | None
    ) -> None:
        """Background UDP scan: result and port status are stored when it ends, however late that is."""
        timeout = min(checks.UDP_SCAN_TIMEOUT_SECONDS, max(5.0, udp_interval * 0.5))
        try:
            async with self._udp_slots:
                outcome = await asyncio.wait_for(
                    checks.udp_scan_ports(host, ports, timeout_seconds=timeout),
                    timeout=timeout + UDP_HARD_TIMEOUT_MARGIN_SECONDS,
                )
        except TimeoutError:
            outcome = {p: checks.PortCheck("udp", p, PortStatus.UNKNOWN, None, "scan timeout") for p in ports}
        except Exception as exc:  # noqa: BLE001 - a scan failure must never stop the scheduler
            _log.warning("Target %s: UDP scan task failed: %s", target_id, type(exc).__name__)
            outcome = {p: checks.PortCheck("udp", p, PortStatus.UNKNOWN, None, "scan failed") for p in ports}
        if self._rt.get(target_id) is not rt or target_id not in self._targets:
            return  # target deleted or re-created meanwhile: a late result must not be adopted
        if list(self._targets[target_id].get("udp_ports") or []) != ports:
            return  # port configuration changed while scanning
        if self._udp_scan_target(self._targets[target_id]) != (host, True):
            return  # host changed or UDP scanning was switched off while scanning
        outcome = self._confirm_udp_closed(rt, outcome)
        rt.udp_result = outcome
        rt.udp_result_at = utcnow()
        rt.udp_unconsumed = True
        try:

            def store_udp_ports() -> None:
                with maintenance.work_section(generation), self._db_conn() as conn:
                    for c in outcome.values():
                        sqlite_db.update_network_port_status(
                            conn, target_id, "udp", c.port, c.status, c.detail, raw_state=c.raw_state
                        )
                    conn.commit()

            await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), store_udp_ports))
        except maintenance.MaintenanceActiveError:
            return
        except Exception as exc:  # noqa: BLE001 - persistence failure is logged, the in-memory result stays
            _log.warning("Target %s: could not store UDP port status: %s", target_id, exc)

    async def preview_service_detection(self, target_id: int, owner_id: int) -> dict[str, Any]:
        """Scan configured ports and return proposed changes without storing observations.

        Only one detection per target runs at a time, so a double click cannot start a second scan.
        """
        with self._service_previews_lock:
            if target_id in self._service_detections_running:
                raise ValueError("Service detection already running")
            self._service_detections_running.add(target_id)
        try:
            return await self._preview_service_detection(target_id, owner_id)
        finally:
            with self._service_previews_lock:
                self._service_detections_running.discard(target_id)

    async def _preview_service_detection(self, target_id: int, owner_id: int) -> dict[str, Any]:
        cfg = self._targets.get(target_id)
        if not cfg:
            raise LookupError("Target not found in the monitoring snapshot")
        scan_hosts = protocol_scan_hosts(cfg)
        tcp_host, udp_host = scan_hosts["tcp"], scan_hosts["udp"]
        tcp = list(cfg.get("tcp_ports") or []) if cfg.get("enable_tcp_connect") else []
        udp = list(cfg.get("udp_ports") or []) if cfg.get("enable_udp_scan") else []
        if (tcp and not tcp_host) or (udp and not udp_host):
            raise ValueError("Target has no scan host")
        if not (tcp or udp):
            return {"token": None, "changes": []}
        from app.services.nmap_client import request_scan

        results = []
        if tcp and udp and tcp_host == udp_host:
            results.append(await request_scan(tcp_host, tcp_ports=tcp, udp_ports=udp, detect_services=True))
        else:
            if tcp:
                results.append(await request_scan(tcp_host, tcp_ports=tcp, detect_services=True))
            if udp:
                results.append(await request_scan(udp_host, udp_ports=udp, detect_services=True))
        observed = {(p.protocol, p.port): p for result in results for h in result.hosts for p in h.ports}
        generation = maintenance.current_generation()

        def compare() -> tuple[ServiceDetectionCandidate, ...]:
            with maintenance.work_section(generation), self._db_conn() as conn:
                if not self._target_matches_snapshot(conn, target_id, cfg):
                    raise ValueError("Target changed during service detection")
                stored = {(r["protocol"], r["port"]): r for r in sqlite_db.list_network_ports(conn, target_id)}
                candidates = []
                for key, found in observed.items():
                    previous = stored.get(key)
                    if previous is None:
                        continue
                    assessment = checks.assess_service_identity(previous, found.service)
                    if assessment.identity == checks.SERVICE_CHANGED:
                        kind = "service_changed"
                    elif assessment.adopt:
                        kind = "identified"
                    elif assessment.version_changed:
                        kind = "version_changed"
                    else:
                        continue
                    candidates.append(
                        ServiceDetectionCandidate(
                            key[0],
                            key[1],
                            kind,
                            _service_baseline(previous),
                            found.service,
                            assessment,
                        )
                    )
                return tuple(sorted(candidates, key=lambda item: (item.protocol, item.port)))

        candidates = await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), compare))
        if not candidates:
            return {"token": None, "changes": []}
        token = uuid.uuid4().hex
        with self._service_previews_lock:
            now = utcnow()
            self._service_previews = {
                key: value
                for key, value in self._service_previews.items()
                if now - value.created_at < SERVICE_PREVIEW_TTL
            }
            if len(self._service_previews) >= 64:
                oldest = min(self._service_previews, key=lambda key: self._service_previews[key].created_at)
                del self._service_previews[oldest]
            self._service_previews[token] = PendingServiceDetection(
                owner_id, target_id, cfg.get("_updated_at"), now, candidates
            )
        return {"token": token, "changes": [candidate.public() for candidate in candidates]}

    def confirm_service_detection(self, target_id: int, owner_id: int, token: str) -> list[dict[str, Any]]:
        """Apply one owner-bound preview after rechecking its target and stored baseline."""
        with self._service_previews_lock:
            pending = self._service_previews.get(token)
            if pending is None or pending.owner_id != owner_id or pending.target_id != target_id:
                raise LookupError("Service detection preview not found")
            if utcnow() - pending.created_at >= SERVICE_PREVIEW_TTL:
                del self._service_previews[token]
                raise ValueError("Service detection preview expired")
            generation = maintenance.current_generation()
            with (
                maintenance.work_section(generation),
                self._db_conn() as conn,
                sqlite_db.transaction(conn, immediate=True),
            ):
                current = sqlite_db.get_target(conn, target_id)
                if current is None or current["updated_at"] != pending.target_updated_at:
                    raise ValueError("Target changed after service detection")
                stored = {(r["protocol"], r["port"]): r for r in sqlite_db.list_network_ports(conn, target_id)}
                for candidate in pending.candidates:
                    row = stored.get((candidate.protocol, candidate.port))
                    if row is None or _service_baseline(row) != candidate.previous:
                        raise ValueError("Service metadata changed after detection")
                for candidate in pending.candidates:
                    adopt = candidate.kind in {"service_changed", "identified"}
                    sqlite_db.record_service_observation(
                        conn,
                        target_id,
                        candidate.protocol,
                        candidate.port,
                        identity=checks.SERVICE_IDENTIFIED,
                        detail=candidate.assessment.detail,
                        service=candidate.service,
                        adopt=adopt,
                        version=candidate.assessment.version,
                    )
            del self._service_previews[token]
        return [candidate.public() for candidate in pending.candidates]

    def _write_metric_points(
        self,
        generation: int | None,
        target_id: int,
        retention_days: int,
        at: datetime,
        points: list[tuple[str, int | float]],
        lock_lost: asyncio.Event,
        storage_generation: int | None = None,
    ) -> bool:
        """Persist one cycle's points together; discard the cycle if its lock was lost."""
        with maintenance.work_section(generation):
            if lock_lost.is_set():
                return False
            return tsdb_db.append_points(
                self._tsdb_dir,
                target_id=target_id,
                points=points,
                retention_days=retention_days,
                at=at,
                lock_lost=lock_lost.is_set,
                expected_generation=storage_generation,
            )

    def _renew_lock_sync(self, generation: int | None, target_id: int, ttl_seconds: int) -> bool:
        with maintenance.work_section(generation), self._db_conn() as conn:
            return sqlite_db.renew_target_lock(conn, target_id, self._run_id, ttl_seconds)

    async def _renew_target_lock(self, target_id: int, ttl_seconds: int, generation: int | None) -> bool:
        """Extend our lock; False when another run holds it or it cannot be verified (fail closed)."""
        try:
            return await asyncio.to_thread(
                self._thread_call(self._epoch_for_thread(), self._renew_lock_sync), generation, target_id, ttl_seconds
            )
        except Exception as e:  # noqa: BLE001 - an unverifiable lock must not let the results through
            _log.warning("Failed to renew lock for target %d: %s", target_id, e)
            return False

    async def _keep_target_lock(
        self, target_id: int, ttl_seconds: int, generation: int | None, lock_lost: asyncio.Event
    ) -> None:
        """Renew the target lock until cancelled; sets ``lock_lost`` once another run holds it."""
        while True:
            await asyncio.sleep(_lock_renew_period(ttl_seconds))
            try:
                held = await asyncio.to_thread(
                    self._thread_call(self._epoch_for_thread(), self._renew_lock_sync),
                    generation,
                    target_id,
                    ttl_seconds,
                )
            except maintenance.MaintenanceActiveError:
                continue
            except Exception as e:  # noqa: BLE001 - a failed beat is retried; the fence re-verifies before writing
                _log.warning("Failed to renew lock for target %d: %s", target_id, e)
                continue
            if not held:
                lock_lost.set()
                return

    async def _release_target_lock(self, target_id: int) -> None:
        """Release a check lock after maintenance, using the database's current generation."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 35.0
        while True:
            try:

                def release() -> None:
                    with maintenance.work_section(), self._db_conn() as conn:
                        sqlite_db.release_target_lock(conn, target_id, self._run_id)

                await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), release))
                return
            except maintenance.MaintenanceActiveError:
                if loop.time() >= deadline:
                    _log.warning("Could not release target %d lock before maintenance wait expired", target_id)
                    return
                await asyncio.sleep(0.05)
            except Exception as e:  # noqa: BLE001 - scheduler-loop resilience boundary: log and continue
                _log.warning("Failed to release lock for target %d: %s", target_id, e)
                return

    async def _maybe_alert(
        self,
        *,
        target_id: int,
        target_name: str,
        overall_ok: bool,
        overall_status: str,
        generation: int | None = None,
        storage_generation: int | None = None,
    ) -> None:
        """
        Alert state machine for DOWN/RECOVERY detection.

        Behavior (per spec):
        - Checks run on the configured interval (default: 60s).
        - Within the target's down alert delay (down_alert_delay_minutes, default: 5m), at least one full OK
          (all enabled checks OK) must occur to avoid an alarm.
        - If no full OK occurs within that window, a DOWN alert is emitted once.
        - The first subsequent full OK emits RESOLVED and monitoring starts over.

        Notes:
        - Never alert on 'unknown' (quality gate / connectivity issues).
        - A lightweight sliding window is kept for counters/debugging only.
        """
        generation = maintenance.current_generation() if generation is None else generation
        with maintenance.work_section(generation):
            rt = self._rt.get(target_id)
            if not rt:
                self._rt[target_id] = TargetRuntime(next_due=utcnow(), last_overall_ok=overall_ok)
                rt = self._rt[target_id]

            # Never alert on 'unknown' status (connectivity/quality gate).
            if overall_status == TargetStatus.UNKNOWN:  # Already str constant
                return

            now = utcnow()
            delay_minutes = self._targets.get(target_id, {}).get(
                "down_alert_delay_minutes", DEFAULT_TARGET_DOWN_ALERT_DELAY_MINUTES
            )
            down_alert_delay_seconds = int(max(1, delay_minutes)) * 60

            # per-service alert decision
            alerting_services: set[str] = set()
            for svc, since in rt.down_since_by_service.items():
                if since and (now - since).total_seconds() >= down_alert_delay_seconds:
                    alerting_services.add(svc)

            # Maintain lightweight history for counters/debugging
            while rt.fail_timestamps and (now - rt.fail_timestamps[0]).total_seconds() > FAIL_WINDOW_SECONDS:
                rt.fail_timestamps.popleft()

            if rt.current_alert_id and not alerting_services and overall_status != TargetStatus.UP:
                # Target is still down (e.g. another service failed but has not reached the timeout):
                # keep the open alert and its failure counters; only a full UP resolves it.
                rt.consecutive_successes = 0
                rt.last_overall_ok = False
                return

            if not alerting_services:
                rt.fail_timestamps.clear()
                rt.consecutive_failures = 0
                rt.consecutive_successes += 1
            else:
                rt.fail_timestamps.append(now)
                rt.consecutive_successes = 0
                rt.consecutive_failures = len(rt.fail_timestamps)

            if not rt.current_alert_id:
                if not alerting_services:
                    return
            # update while alert open (only when services are still failing)
            elif alerting_services:
                rt.failed_services = alerting_services

            # Execution
            rt.last_overall_ok = not bool(alerting_services)

            # Rate-limit DOWN alerts to prevent flapping spam
            # Note: Cooldown applies ONLY to DOWN alerts.
            # RECOVERY alerts are always sent immediately (users expect DOWN→UP pairs).
            if alerting_services:
                last_alert = self._last_alert_at.get(target_id)
                if last_alert is not None:
                    seconds_since_last = (now - last_alert).total_seconds()
                    if seconds_since_last < ALERT_COOLDOWN_SECONDS:
                        _log.debug(
                            "DOWN alert rate-limited for target %s (%.0fs since last, cooldown=%ds)",
                            target_id,
                            seconds_since_last,
                            ALERT_COOLDOWN_SECONDS,
                        )
                        return

            alert_id: str = ""
            should_notify: bool = False
            failed_service_str: str = "unknown"

            if alerting_services:
                # Host went DOWN - create alert record
                rt.failed_services = alerting_services

                # Name the failing endpoints (e.g. "tcp:25, udp:53") so the cause is traceable per port.
                failed_service_str = ", ".join(
                    sorted(endpoint for svc in alerting_services for endpoint in (rt.down_endpoints.get(svc) or [svc]))
                )

                # Only create a new alert record if we don't already have an active one
                is_new_alert = False
                if not rt.current_alert_id:
                    alert_id = str(uuid.uuid4())
                    # Create the database record first; the id becomes active only after the commit,
                    # so a failed insert is retried in the next cycle without a phantom open alert.
                    try:
                        # The caller's work section already covers this thread; sections must not nest.
                        def store_alert() -> None:
                            with self._publication_conn(storage_generation) as conn:
                                sqlite_db.create_alert(
                                    conn,
                                    alert_id=alert_id,
                                    target_id=target_id,
                                    target_name=target_name,
                                    failed_service=failed_service_str,
                                    started_at=now,
                                    recipients_notified=[],
                                    dispatch_outbox=True,
                                )

                        await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), store_alert))
                    except maintenance.MaintenanceActiveError:
                        raise
                    except Exception as e:  # noqa: BLE001 - scheduler-loop resilience boundary: retry next cycle
                        _log.warning("Failed to create alert for target %s (retry next cycle): %s", target_id, e)
                        return
                    rt.current_alert_id = alert_id
                    is_new_alert = True
                    event_bus.publish("alert.changed", {"target_id": target_id})
                else:
                    alert_id = rt.current_alert_id

                should_notify = is_new_alert
            else:
                # Recovery only when ALL services are up
                target_cfg = self._targets.get(target_id, {})
                auto_close = target_cfg.get("auto_close_alert", True)

                if auto_close and rt.current_alert_id:
                    # The outbox row written with the resolve carries the stored alert data and the duration.
                    open_alert_id = rt.current_alert_id

                    def resolve_alert() -> None:
                        with self._publication_conn(storage_generation) as conn:
                            sqlite_db.resolve_alert(conn, open_alert_id, now, dispatch_outbox=True)

                    await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), resolve_alert))
                    event_bus.publish("alert.changed", {"target_id": target_id})
                elif rt.current_alert_id:
                    open_alert_id = rt.current_alert_id

                    def deactivate_alert() -> None:
                        with self._publication_conn(storage_generation) as conn:
                            sqlite_db.deactivate_alert(conn, open_alert_id)

                    await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), deactivate_alert))
                    event_bus.publish("alert.changed", {"target_id": target_id})

                rt.current_alert_id = None
                rt.failed_services.clear()
                for k in rt.down_since_by_service:
                    rt.down_since_by_service[k] = None

        # Delivery is owned by the durable alert_dispatch_outbox row written with the alert record
        # (create_alert/resolve_alert with dispatch_outbox=True); the notification worker sends it,
        # retries it and recovers it after a restart. No direct dispatch happens here.
        if should_notify:
            # Record alert timestamp for rate-limiting (DOWN alerts only)
            self._last_alert_at[target_id] = now

    async def _maybe_cert_alert(
        self,
        *,
        target_id: int,
        target_name: str,
        days_left: int,
        cert_host: str,
        generation: int | None = None,
        storage_generation: int | None = None,
    ) -> None:
        """Send alert if SSL certificate is expiring soon (once only, resets when cert renewed)."""
        generation = maintenance.current_generation() if generation is None else generation
        stored_alert_id: str | None = None
        try:
            with maintenance.work_section(generation):
                rt = self._rt.get(target_id)
                if not rt:
                    return

                now = utcnow()
                if days_left > CERT_EXPIRY_ALERT_DAYS:
                    if rt.cert_alert_sent and rt.cert_alert_id:
                        cert_alert_id = rt.cert_alert_id

                        def resolve_cert_alert() -> None:
                            with self._publication_conn(storage_generation) as conn:
                                sqlite_db.resolve_alert(conn, cert_alert_id, now, dispatch_outbox=True)

                        await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), resolve_cert_alert))
                        event_bus.publish("alert.changed", {"target_id": target_id})
                        _log.info(
                            "Cert alert %s resolved for target %d (cert renewed, %d days left)",
                            cert_alert_id,
                            target_id,
                            days_left,
                        )
                        rt.cert_alert_id = None
                    rt.cert_alert_sent = False
                    return

                if rt.cert_alert_sent:
                    _log.debug("Cert alert already sent for target %s, skipping", target_id)
                    return

                severity = cert_severity(days_left)
                if severity == "expired":
                    failed_service = f"CERT EXPIRED - {cert_host}"
                elif severity == "critical":
                    failed_service = f"CERT CRITICAL ({days_left}d) - {cert_host}"
                else:
                    failed_service = f"CERT WARNING ({days_left}d) - {cert_host}"

                alert_id = str(uuid.uuid4())

                def store_cert_alert() -> None:
                    with self._publication_conn(storage_generation) as conn:
                        sqlite_db.create_alert(
                            conn,
                            alert_id=alert_id,
                            target_id=target_id,
                            target_name=target_name,
                            failed_service=failed_service,
                            started_at=now,
                            recipients_notified=[],
                            dispatch_outbox=True,
                        )

                await asyncio.to_thread(self._thread_call(self._epoch_for_thread(), store_cert_alert))
                event_bus.publish("alert.changed", {"target_id": target_id})
                rt.cert_alert_sent = True
                rt.cert_alert_id = alert_id
                stored_alert_id = alert_id
        except maintenance.MaintenanceActiveError:
            raise
        except Exception as e:  # noqa: BLE001 - scheduler-loop resilience boundary: log and continue
            _log.warning("Certificate alert update failed for target %s: %s", target_id, e)
            return

        if stored_alert_id:
            _log.info(
                "CERT_ALERT target_id=%d days_left=%d host=%s alert_id=%s",
                target_id,
                days_left,
                cert_host,
                stored_alert_id,
            )

    async def _run_housekeeping(self, now: datetime, generation: int | None = None) -> None:
        """
        Run daily housekeeping tasks: rollups, retention pruning and compression of closed days.
        Each target has a stable jitter offset (0-5 min) to spread I/O load.
        There is no user switch: rollups and compression are always on. A target whose compression
        backlog was not drained is retried after a few minutes.
        """
        generation = maintenance.current_generation() if generation is None else generation
        await self._run_db_maintenance(now, generation)
        # Snapshot to avoid RuntimeError if _refresh_targets modifies dict during iteration
        targets_snapshot = list(self._targets.items())
        # Disabled targets are included: pruning must not depend on monitoring state.
        # Housekeeping never runs network checks or writes raw points (rollup, prune, then compress).
        for tid, cfg in targets_snapshot:
            if tid not in self._housekeeping_due:
                jitter = _stable_housekeeping_jitter(tid)
                # Schedule first run: now + jitter (spread initial runs)
                self._housekeeping_due[tid] = now + timedelta(seconds=jitter)
                _log.debug(
                    "Target %s housekeeping scheduled at %s (jitter=%ds)", tid, self._housekeeping_due[tid], jitter
                )
            if self._housekeeping_due[tid] > now:
                continue
            jitter = _stable_housekeeping_jitter(tid)
            # Run housekeeping in thread pool to avoid blocking. Bind it to the originating
            # generation so rollup/prune never runs against a data set swapped in by a restore.
            try:
                retention_days = int(cfg.get("retention_days", tsdb_db.DEFAULT_RETENTION_DAYS))
                retry_after = await asyncio.to_thread(
                    self._thread_call(self._epoch_for_thread(), _run_in_maintenance_section),
                    generation,
                    self._do_housekeeping,
                    tid,
                    retention_days,
                )
                # The next slot depends on the actual outcome: a day after success, sooner otherwise.
                next_seconds = (retry_after or HOUSEKEEPING_INTERVAL_SECONDS) + jitter
            except maintenance.MaintenanceActiveError:
                _log.debug("Housekeeping for target %s skipped: maintenance or stale generation", tid)
                next_seconds = HOUSEKEEPING_RETRY_SECONDS
            except Exception as e:  # noqa: BLE001 - scheduler-loop resilience boundary: log and continue
                _log.warning("Housekeeping failed for target %s: %s", tid, e)
                next_seconds = HOUSEKEEPING_ERROR_RETRY_SECONDS
            self._housekeeping_due[tid] = now + timedelta(seconds=next_seconds)

    async def _run_scheduled_backup(self, now: datetime, generation: int | None = None) -> None:
        """Start the daily 03:00 UTC host backup beside the loop, so checks continue while it runs."""
        from app.utils.scheduled_backup import seconds_until_next_backup

        if self._next_scheduled_backup_at is None:
            self._next_scheduled_backup_at = now + timedelta(seconds=seconds_until_next_backup(now=now))
            return
        if now < self._next_scheduled_backup_at:
            return
        if self._backup_task is not None and not self._backup_task.done():
            return
        self._next_scheduled_backup_at = now + timedelta(seconds=seconds_until_next_backup(now=now, min_gap=60.0))
        generation = maintenance.current_generation() if generation is None else generation
        self._backup_task = asyncio.create_task(self._scheduled_backup_job(now, generation))
        self._backup_task.add_done_callback(self._log_backup_failure)

    @staticmethod
    def _log_backup_failure(task: asyncio.Task) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            _log.error("Scheduled backup task failed: %s", error, exc_info=error)

    async def _scheduled_backup_job(self, now: datetime, generation: int) -> None:
        from app.utils.scheduled_backup import run_scheduled_backup

        try:
            result = await asyncio.to_thread(
                self._thread_call(self._epoch_for_thread(), run_scheduled_backup),
                db_path=self._db_path,
                data_dir=self._tsdb_dir.parent,
                expected_generation=generation,
            )
            if result.get("skipped") and result.get("reason") in {"maintenance", "busy"}:
                self._next_scheduled_backup_at = now + timedelta(minutes=5)
        except maintenance.MaintenanceActiveError:
            _log.debug("Scheduled backup skipped: maintenance or stale generation")

    async def _run_db_maintenance(self, now: datetime, generation: int | None = None) -> None:
        """Hourly SQLite retention/WAL check, daily PRAGMA optimize; a failed or partial run retries in 5 min."""
        generation = maintenance.current_generation() if generation is None else generation
        last = self._last_db_maintenance
        if last is not None and (now - last).total_seconds() < DB_MAINTENANCE_INTERVAL_SECONDS:
            return
        daily = self._last_db_optimize is None or (now - self._last_db_optimize).total_seconds() >= 86400
        retry_at = now - timedelta(seconds=DB_MAINTENANCE_INTERVAL_SECONDS - TOKEN_CLEANUP_RETRY_SECONDS)
        try:
            # Retention deletes rows; bind it to the originating generation so it never runs
            # against a restored database.
            ok = await asyncio.to_thread(
                self._thread_call(self._epoch_for_thread(), _run_in_maintenance_section),
                generation,
                self._do_db_maintenance,
                daily,
            )
        except maintenance.MaintenanceActiveError:
            _log.debug("DB maintenance skipped: maintenance or stale generation")
            self._last_db_maintenance = retry_at
            return
        except Exception as e:  # noqa: BLE001 - housekeeping must not abort the loop
            _log.warning("DB maintenance failed (retry in %ds): %s", TOKEN_CLEANUP_RETRY_SECONDS, e)
            self._last_db_maintenance = retry_at
            return
        self._last_db_maintenance = now if ok else retry_at
        if daily and ok:
            self._last_db_optimize = now

    def _do_db_maintenance(self, daily: bool) -> bool:
        """Run retention + WAL checkpoint (+ optimize/stats once a day); True when every backlog is drained."""
        with self._db_conn() as conn:
            report = db_retention.run_retention(conn)
            db_retention.run_incremental_vacuum(conn)  # after the deletes, before the checkpoint
            wal = db_retention.checkpoint_wal(conn)
            if wal["mode"] == "TRUNCATE" or wal["busy"]:
                _log.info("WAL checkpoint: %s", wal)
            if daily:
                db_retention.run_optimize(conn)
                _log.info("DB stats: %s", db_retention.collect_db_stats(conn))
        return report.complete

    def _do_housekeeping(
        self,
        target_id: int,
        retention_days: int = tsdb_db.DEFAULT_RETENTION_DAYS,
    ) -> int | None:
        """Execute housekeeping synchronously (runs in thread pool); returns the seconds until a retry, if any."""
        result = tsdb_db.housekeep_target(
            self._tsdb_dir,
            target_id,
            retention_days,
            should_stop=lambda: self._stop.is_set() or maintenance.is_active(),
        )
        if result.rollups:
            _log.info("Target %s rollups: %s", target_id, result.rollups)
        if result.points_flushed:
            _log.info(
                "Target %s flushed %d point(s) into %d chunk(s)%s",
                target_id,
                result.points_flushed,
                result.chunks_written,
                "" if result.complete else " (more pending)",
            )
        _log.debug("Target %s housekeeping complete=%s skipped=%s", target_id, result.complete, result.skipped)
        if result.errors:
            return HOUSEKEEPING_ERROR_RETRY_SECONDS
        return None if result.complete else HOUSEKEEPING_RETRY_SECONDS


__all__ = ["AlertStatus", "MonitorScheduler", "PortStatus", "QualityState", "TargetStatus"]
