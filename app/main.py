#!/usr/bin/env python3
#
# app/main.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""FastAPI application factory and startup lifecycle wiring."""

from __future__ import annotations

import asyncio
import logging
import posixpath
import sys
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from gillbates_country_flags import bundled_flags_dir
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from .api import alerts as alerts_api
from .api import csp_report as csp_report_api
from .api import dashboard_layout as dashboard_layout_api
from .api import events as events_api
from .api import frontend as frontend_ui
from .api import groups as groups_api
from .api import health as health_api
from .api import metrics as metrics_api
from .api import network_scans as network_scans_api
from .api import notifications as notifications_api
from .api import pop as pop_api
from .api import quality as quality_api
from .api import recipients as recipients_api
from .api import reports as reports_api
from .api import settings as settings_api
from .api import signal as signal_api
from .api import targets as targets_api
from .api import users as users_api
from .db import sqlite as sqlite_db
from .middleware.body_limit import RestoreBodyLimitMiddleware
from .middleware.csrf import CSRFMiddleware
from .middleware.maintenance import MaintenanceWriteMiddleware, maintenance_unavailable_response
from .middleware.security_headers import SecurityHeadersMiddleware
from .monitor.scheduler import MonitorScheduler
from .services import event_bus, pdf_worker
from .services.geoip import close_all as close_geoip_readers
from .services.nmap_jobs import shutdown_jobs
from .services.nmap_local import start_local_worker, stop_local_worker
from .services.notifications.signal_backend import (
    get_signal_backend,
    reset_signal_backend,
)
from .services.service_alerts import ServiceAlertSink
from .utils import backup_restore, bootstrap, config, scheduled_backup
from .utils.banner import print_banner
from .utils.config import ConfigValidationError, load_config
from .utils.crypto import MissingEncryptionKeyError, validate_encryption_key
from .utils.rate_limit import RateLimitExceededError, rate_limit_exceeded_handler
from .utils.request_id import RequestIDMiddleware
from .utils.supervisor import ServiceSpec, ServiceSupervisor
from .utils.tls_scanner import shutdown_tls_scanner
from .utils.version import get_version

_log = logging.getLogger(__name__)

# Paths that stay reachable while the bootstrap admin password is unchanged.
_BOOTSTRAP_GATE_ALLOWED_EXACT_PATHS = frozenset(
    {
        "/",
        "/health",
        "/healthz",
        "/favicon.ico",
        "/robots.txt",
        "/ui/login",
        "/ui/change-password",
        "/login",
        "/login/challenge",
        "/logout",
        "/me/complete-required-change",
    }
)
_BOOTSTRAP_GATE_ALLOWED_PREFIXES = ("/static/", "/flags/")


@contextmanager
def _db_connection(factory):
    """Context manager for database connections with guaranteed cleanup."""
    conn = factory()
    try:
        yield conn
    finally:
        sqlite_db.close_connection(conn)


# A scheduler iteration can legitimately run long (daily VACUUM, slow checks), so only a long silence is a hang.
SCHEDULER_HEARTBEAT_TIMEOUT_SECONDS = 1800.0

# Pause after an unexpected POP refresh error so a failure that persists no run cannot busy-loop.
POP_ERROR_RETRY_SECONDS = 30.0

# Upper bound per shutdown phase; event_bus (5s) + scheduler (15s) + supervisor (15s)
# + parallel cleanup (15s) = 50s < stop_grace_period (60s).
SHUTDOWN_STEP_TIMEOUT_SECONDS = 15.0


async def _bounded_stop(awaitable, *, label: str, timeout: float = SHUTDOWN_STEP_TIMEOUT_SECONDS) -> None:
    """Await a shutdown step for at most ``timeout`` seconds; log (never raise) a failure or timeout."""
    try:
        await asyncio.wait_for(awaitable, timeout=timeout)
        _log.debug("%s stopped", label)
    except TimeoutError:
        _log.warning("%s did not stop within %.0fs, continuing shutdown", label, timeout)
    except Exception as e:  # noqa: BLE001 - lifespan boundary: startup/shutdown steps log and continue, never crash the app
        _log.warning("Error stopping %s: %s", label, e)


def _setup_logging(log_level: str) -> None:
    """Configure logging level from config."""
    level = getattr(logging, log_level, logging.INFO)
    logging.getLogger().setLevel(level)
    for logger_name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(logger_name).setLevel(level)
    # uvicorn emits access lines at INFO; keep them to LOG_LEVEL=DEBUG (health checks and HTMX polling are noisy)
    logging.getLogger("uvicorn.access").setLevel(level if level <= logging.DEBUG else logging.WARNING)


def _release_bootstrap_gate(app: FastAPI):
    """Return a callback that lifts the first-boot gate after the admin password changed."""

    def _release() -> None:
        if not app.state.bootstrap_gate_active:
            return
        app.state.bootstrap_gate_active = False
        app.state.bootstrap_gate_completed = True
        _log.info("BOOTSTRAP_GATE released: admin password changed.")

    return _release


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """
    Application lifespan manager.

    Handles startup (bootstrap, scheduler) and shutdown (cleanup).
    Uses context manager pattern to guarantee cleanup even on errors.
    """
    cfg = app.state.cfg
    app.state.shutting_down = False
    # Initialize all resource handles for safe cleanup even if startup fails.
    live_bus = None
    scheduler = None
    alert_sink = None
    supervisor = None
    signal_backend = None
    pdf_stop_event = None
    pdf_cleanup_stop_event = None
    pop_refresh_stop_event = None

    targets_api.reset_notification_shutdown()

    try:
        # ─── EVENT BUS ───────────────────────────────────────────
        # Started first so no publisher can race a missing loop; closed first on shutdown to end SSE streams.
        live_bus = event_bus.EventBus()
        live_bus.start(asyncio.get_running_loop())
        app.state.event_bus = live_bus
        event_bus.set_current_bus(live_bus)

        # ─── BOOTSTRAP ───────────────────────────────────────────
        # Before anything opens the database: a killed restore may have left it moved away.
        await asyncio.to_thread(backup_restore.recover_interrupted_restore, cfg.data_dir)
        await asyncio.to_thread(scheduled_backup.remove_backup_leftovers, cfg.data_dir)
        try:
            # Off the loop: the first start may download the GeoIP database (up to minutes).
            admin_created = await asyncio.to_thread(bootstrap.bootstrap, cfg.db_path, cfg.tsdb_dir, cfg.data_dir)
        except sqlite_db.IncompatibleSchemaError as e:
            _log.critical("%s", e)
            print(f"\n❌ FATAL: {e}\n", file=sys.stderr)  # noqa: T201 - fatal message, the server exits right after
            raise
        app.state.bootstrap_gate_active = admin_created
        app.state.bootstrap_gate_completed = not admin_created
        app.state.bootstrap_gate_release = _release_bootstrap_gate(app)
        if admin_created:
            _log.info(
                "First-boot mode: only login and password change are available until the bootstrap password is changed."
            )

        # ─── SIGNAL BACKEND ──────────────────────────────────────
        # Initialize eagerly so configuration issues surface at startup.
        try:
            signal_backend = get_signal_backend()
        except Exception as e:  # noqa: BLE001 - lifespan boundary: startup/shutdown steps log and continue, never crash the app
            _log.warning("Signal backend initialization failed: %s", e)

        # ─── POP LOCATIONS ───────────────────────────────────────
        from .db import pop_locations
        from .services.pop_codes import set_pop_db_connection_factory

        # Accepts optional db_path for API compatibility with cleanup_loop
        def _db_conn_factory(_db_path: Path | None = None):
            return sqlite_db.connect(cfg.db_path)

        with _db_connection(_db_conn_factory) as conn:
            pop_locations.ensure_pop_locations(conn)

            stale_runs = pop_locations.recover_stale_import_runs(conn)
            if stale_runs > 0:
                _log.info("Recovered %d stale POP import runs from previous crash", stale_runs)

            pop_count = pop_locations.get_pop_location_count(conn)
            active_count = pop_locations.count_active_pop_locations(conn)
            external_count = pop_locations.count_external_pop_locations(conn)

            if external_count == 0:
                _log.debug("POP locations: %d entries (seed-only, no external imports yet)", pop_count)
            else:
                _log.info(
                    "POP locations: %d total (%d active, %d from external sources)",
                    pop_count,
                    active_count,
                    external_count,
                )
            conn.commit()

        # Set factory for pop_codes lookups (thread-safe, no persistent connection)
        set_pop_db_connection_factory(_db_conn_factory)

        _log.info("Starting scheduler...")
        scheduler = MonitorScheduler(
            get_conn=_db_conn_factory,
            tsdb_dir=cfg.tsdb_dir,
            db_path=cfg.db_path,
            refresh_seconds=config.MONITOR_REFRESH_SECONDS,
        )
        # One watchdog restarts every background service with backoff; scheduler hangs are detected by heartbeat.
        # Crashes, degradation and recovery reach the admin inbox through the sink's own DB connection,
        # independent of the scheduler and the SMTP spooler.
        alert_sink = ServiceAlertSink(_db_conn_factory)
        supervisor = ServiceSupervisor(notifier=alert_sink)
        app.state.supervisor = supervisor
        scheduler.on_heartbeat = lambda: supervisor.heartbeat("monitor_scheduler")
        scheduler.on_iteration_failed = lambda exc_type: supervisor.report_failure("monitor_scheduler", exc_type)
        scheduler.on_iteration_ok = lambda: supervisor.report_success("monitor_scheduler")
        scheduler.on_notification_heartbeat = lambda: supervisor.heartbeat("notification_worker")
        scheduler.on_notification_failed = lambda exc_type: supervisor.report_failure("notification_worker", exc_type)
        scheduler.on_notification_ok = lambda: supervisor.report_success("notification_worker")
        supervisor.add(
            ServiceSpec(
                name="monitor_scheduler",
                label="Monitoring scheduler",
                run=scheduler.run,
                request_stop=scheduler.request_stop,
                heartbeat_timeout=SCHEDULER_HEARTBEAT_TIMEOUT_SECONDS,
            )
        )
        supervisor.add(
            ServiceSpec(
                name="notification_worker",
                label="Notification delivery worker",
                run=scheduler.run_notification_worker,
                request_stop=scheduler.request_notification_stop,
            )
        )

        # Set scheduler on app.state early (before any potential failures)
        # This ensures request handlers don't get AttributeError during startup
        app.state.scheduler = scheduler

        # ─── PDF WORKER ──────────────────────────────────────────
        # Mark any orphaned jobs from previous runs as failed (queue was lost)
        with _db_connection(_db_conn_factory) as conn:
            stale_count = sqlite_db.mark_stale_report_jobs_failed(conn)
            if stale_count > 0:
                _log.info("Marked %d stale PDF jobs as failed (server restart)", stale_count)
            conn.commit()

        pdf_worker.init_pdf_worker(cfg.data_dir)
        pdf_stop_event = asyncio.Event()
        pdf_cleanup_stop_event = asyncio.Event()
        supervisor.add(
            ServiceSpec(
                name="pdf_worker",
                label="PDF worker",
                run=lambda: pdf_worker.run_pdf_worker_loop(_db_conn_factory, pdf_stop_event),
                request_stop=pdf_stop_event.set,
            )
        )
        supervisor.add(
            ServiceSpec(
                name="pdf_cleanup",
                label="PDF cleanup",
                run=lambda: pdf_worker.cleanup_expired_jobs(
                    _db_conn_factory,
                    cfg.db_path,
                    pdf_cleanup_stop_event,
                    on_failure=lambda exc_type: supervisor.report_failure("pdf_cleanup", exc_type),
                    on_success=lambda: supervisor.report_success("pdf_cleanup"),
                ),
                request_stop=pdf_cleanup_stop_event.set,
                failure_limit=3,
            )
        )

        # ─── POP REFRESH TASK ────────────────────────────────────
        # Self-managing refresh of the external POP locations (PeeringDB). justUp decides itself when a
        # refresh is due from the persisted pop_import_runs history (last SUCCESSFUL import, not the
        # container start), so a restart never re-downloads fresh data and overdue refreshes are caught
        # up promptly. No user setting controls the interval or the startup delay any more.
        from .services import pop_refresh

        pop_refresh_stop_event = asyncio.Event()

        def _plan_delay() -> float:
            """Compute the next wait from persistent state (connection-scoped, off the event loop)."""
            with _db_connection(_db_conn_factory) as conn:
                return pop_refresh.plan_next_refresh(conn).delay_seconds

        def _count_active_pops() -> int:
            with _db_connection(_db_conn_factory) as conn:
                return pop_locations.count_active_pop_locations(conn)

        async def _pop_refresh_loop():
            """Background task that refreshes external POP data on demand, state-based.

            The wait before every attempt is computed from the import history, so the initial wait on a
            fresh install is a short jitter, a restart resumes from the persisted schedule instead of
            waiting out a fixed interval again, and a failure streak backs off exponentially.
            """

            async def _wait_stop(timeout: float) -> None:
                with suppress(TimeoutError):
                    await asyncio.wait_for(pop_refresh_stop_event.wait(), timeout=timeout)

            while not pop_refresh_stop_event.is_set():
                delay = await asyncio.to_thread(_plan_delay)
                if delay > 0:
                    # Interruptible wait so a shutdown during the delay never starts a refresh after.
                    await _wait_stop(delay)
                    continue
                if pop_refresh_stop_event.is_set():
                    break

                try:
                    _log.info("POP locations refresh is due, starting")
                    # Fetching PeeringDB data is blocking external I/O. The refresh service holds a
                    # maintenance section only for its local import phase, never during the fetch. Only
                    # sources with a real external import run (PeeringDB); the UN/LOCODE placeholder is
                    # never scheduled.
                    results = await asyncio.to_thread(pop_refresh.refresh_external_sources, _db_conn_factory)
                    for r in results:
                        if r.success:
                            _log.info(
                                "POP refresh %s: %d processed, %d inserted, %d updated, %d retired",
                                r.source,
                                r.processed,
                                r.inserted,
                                r.updated,
                                r.retired,
                            )
                        else:
                            _log.warning("POP refresh %s failed: %s", r.source, r.error)
                    if any(not r.success and r.error != "maintenance_in_progress" for r in results):
                        supervisor.report_failure("pop_refresh", "RefreshFailed")
                    elif results and all(r.success for r in results):
                        supervisor.report_success("pop_refresh")

                    if _log.isEnabledFor(logging.DEBUG) and any(r.success for r in results):
                        active_count = await asyncio.to_thread(_count_active_pops)
                        _log.debug("POP refresh complete: %d active locations in DB", active_count)

                    # A refresh refused by a restore persists no run (it never started one), so the
                    # state is unchanged and the plan would stay "due". Wait a short, bounded interval
                    # before retrying so an active restore cannot cause a tight re-attempt loop.
                    if any(r.error == "maintenance_in_progress" for r in results):
                        await _wait_stop(pop_refresh.POP_MAINTENANCE_RETRY_SECONDS)
                except Exception as e:  # noqa: BLE001 - lifespan boundary: startup/shutdown steps log and continue, never crash the app
                    _log.exception("POP refresh task error: %s", e)
                    supervisor.report_failure("pop_refresh", type(e).__name__)
                    # An error before any run was persisted leaves the plan "due"; pause so it cannot spin.
                    await _wait_stop(POP_ERROR_RETRY_SECONDS)

                # Loop back: the next delay (freshness window or backoff) is recomputed from the freshly
                # persisted run on the next iteration.

        supervisor.add(
            ServiceSpec(
                name="pop_refresh",
                label="POP location refresh",
                run=_pop_refresh_loop,
                request_stop=pop_refresh_stop_event.set,
                failure_limit=3,
            )
        )

        # ─── RELEASE CHECK ───────────────────────────────────────
        # Daily check for a newer published GitHub release; reports through the notification inbox.
        from .services.release_check import ReleaseChecker

        release_checker = ReleaseChecker(
            _db_conn_factory,
            on_failure=lambda exc_type: supervisor.report_failure("release_check", exc_type),
            on_success=lambda: supervisor.report_success("release_check"),
        )
        supervisor.add(
            ServiceSpec(
                name="release_check",
                label="Release check",
                run=release_checker.run,
                request_stop=release_checker.request_stop,
                failure_limit=3,
            )
        )

        try:
            await start_local_worker()
        except Exception as e:  # noqa: BLE001 - lifespan boundary: a missing scanner never blocks monitoring
            _log.warning("Nmap worker could not be started: %s", e)

        _log.info("Application started")

        yield
    finally:
        # ─── SHUTDOWN ────────────────────────────────────────────
        _log.info("Shutting down application...")

        # 0. Signal every background owner to stop before waiting on any of them, so none of
        #    them starts new work while another one is still being awaited.
        app.state.shutting_down = True
        # Close SSE streams first: open streams would otherwise outlive every later shutdown step.
        event_bus.set_current_bus(None)
        if live_bus is not None:
            await _bounded_stop(live_bus.close(), label="event_bus", timeout=5.0)
        # No service may be restarted from here on, whatever the stop order does to it.
        if supervisor is not None:
            supervisor.begin_shutdown()
        if pop_refresh_stop_event is not None:
            pop_refresh_stop_event.set()
        if pdf_stop_event is not None:
            pdf_stop_event.set()
        if pdf_cleanup_stop_event is not None:
            pdf_cleanup_stop_event.set()
        # Release any welcome task waiting out an in-progress restore so it cannot spin.
        targets_api.signal_notification_shutdown()

        # 1. Stop scheduler FIRST (most active DB user); bounded so a stuck check cannot hang shutdown
        if scheduler is not None:
            await _bounded_stop(scheduler.stop(), label="scheduler")

        # 2. Stop supervised background tasks (stop events are already set)
        if supervisor is not None:
            await _bounded_stop(supervisor.stop(), label="service_supervisor")

        # 3. Stop independent pools/workers in parallel so one hung stop stays inside the 60s grace period.
        parallel_stops = [
            _bounded_stop(shutdown_jobs(), label="nmap_discovery_jobs"),
            _bounded_stop(stop_local_worker(), label="nmap_local_worker"),
            # to_thread jobs cannot be cancelled; shutdown() joins the PDF thread pool, so keep it off the loop
            _bounded_stop(asyncio.to_thread(pdf_worker.shutdown_pdf_worker), label="pdf_worker_pool"),
        ]
        if alert_sink is not None:
            parallel_stops.append(_bounded_stop(alert_sink.aclose(), label="service_alert_sink"))
        await asyncio.gather(*parallel_stops)

        # TLS scan pool: cancels queued scans; running ones end by their own connection timeouts
        shutdown_tls_scanner()
        close_geoip_readers()

        # 4. Cleanup Signal backend (terminate any lingering link processes)
        # Must happen BEFORE closing DB connections (backend may query DB)
        if signal_backend is not None:
            try:
                # Reset singleton (close + clear global state)
                # This prevents subsequent get_signal_backend() from returning closed instance
                reset_signal_backend()
                _log.debug("Signal backend closed and reset")
            except Exception as e:  # noqa: BLE001 - lifespan boundary: startup/shutdown steps log and continue, never crash the app
                _log.debug("Signal backend cleanup (non-critical): %s", e)

        # 5. Close ALL tracked DB connections (graceful shutdown, last step)
        try:
            closed = sqlite_db.close_all_connections()
            _log.debug("Closed %d DB connections", closed)
        except Exception as e:  # noqa: BLE001 - lifespan boundary: startup/shutdown steps log and continue, never crash the app
            _log.warning("Error closing DB connections: %s", e)

        _log.info("Shutdown complete")


class BootstrapGateMiddleware:
    """Pure ASGI gate blocking everything but sign-in and password change until bootstrap password is replaced."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        app = scope.get("app")
        if app is None or not getattr(app.state, "bootstrap_gate_active", False):
            await self.app(scope, receive, send)
            return
        raw_path = scope.get("path", "")
        path = posixpath.normpath("/" + raw_path.lstrip("/")).lower() if raw_path else "/"
        if path in _BOOTSTRAP_GATE_ALLOWED_EXACT_PATHS or path.startswith(_BOOTSTRAP_GATE_ALLOWED_PREFIXES):
            await self.app(scope, receive, send)
            return
        if path == "/ui" or path.startswith("/ui/"):
            response = RedirectResponse(url="/ui/login", status_code=302)
        else:
            response = JSONResponse(
                status_code=423,
                content={"detail": "Bootstrap is waiting for the admin password change.", "bootstrap_gate": True},
                headers={"Retry-After": "30"},
            )
        await response(scope, receive, send)


class _RevalidatedStaticFiles(StaticFiles):
    # Settings fragments are served no-store while ES module imports carry no version, so a heuristically
    # cached script can run against newer markup (disabled backup form never enabled). Revalidate via ETag.
    def file_response(self, *args, **kwargs) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app() -> FastAPI:
    """Create and configure the FastAPI application instance."""
    print_banner()

    # Configure logging basics before validation (so critical messages are properly formatted)
    from .utils import logging_config  # noqa: F401 — side-effect import

    # Fail before serving requests if the persistent installation key or configuration is invalid.
    try:
        validate_encryption_key()
        cfg = load_config()
    except (MissingEncryptionKeyError, ConfigValidationError) as e:
        _log.critical(str(e))
        logging.shutdown()
        print(f"\n❌ FATAL: {e}\n", file=sys.stderr)  # noqa: T201 - fatal message after logging.shutdown()
        # Raise SystemExit (catchable by tests) instead of sys.exit()
        raise SystemExit(1) from e
    _setup_logging(cfg.log_level)

    app = FastAPI(title="justUp", version=get_version(), lifespan=_lifespan)
    app.state.cfg = cfg
    app.state.db_path = cfg.db_path
    app.state.tsdb_dir = cfg.tsdb_dir
    app.state.data_dir = cfg.data_dir
    app.state.bootstrap_gate_active = False
    app.state.bootstrap_gate_completed = True
    app.state.bootstrap_gate_release = None

    # Middleware stack (LIFO order: last added = first executed)
    # Refuse new state-changing requests while restore has exclusive file/database access.
    app.add_middleware(MaintenanceWriteMiddleware)
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(BootstrapGateMiddleware)
    # Request ID middleware (outside BootstrapGate and CSRF so 423/302/403 errors carry X-Request-ID)
    app.add_middleware(RequestIDMiddleware)
    # Outside auth, RequestID, and multipart parsing: caps the restore upload while the body streams in.
    app.add_middleware(RestoreBodyLimitMiddleware)

    app.add_exception_handler(RateLimitExceededError, rate_limit_exceeded_handler)

    @app.exception_handler(sqlite_db.DatabaseQuiescedError)
    async def _database_quiesced(_request, _exc):
        return maintenance_unavailable_response()

    static_dir = Path(__file__).parent / "static"
    app.mount("/static", _RevalidatedStaticFiles(directory=str(static_dir)), name="static")
    app.mount("/flags", StaticFiles(directory=str(bundled_flags_dir())), name="country-flags")

    @app.get("/robots.txt", response_class=PlainTextResponse)
    def robots_txt():
        return "User-agent: *\nDisallow: /"

    app.include_router(users_api.router)
    app.include_router(dashboard_layout_api.router)
    app.include_router(health_api.router)
    app.include_router(csp_report_api.router)
    app.include_router(events_api.router)
    app.include_router(groups_api.router)
    app.include_router(targets_api.router)
    app.include_router(alerts_api.router)
    app.include_router(notifications_api.router)
    app.include_router(metrics_api.router)
    app.include_router(network_scans_api.router)
    app.include_router(settings_api.router)
    app.include_router(signal_api.router)
    app.include_router(recipients_api.router)
    app.include_router(reports_api.router)
    app.include_router(reports_api.ui_router)
    app.include_router(quality_api.router)
    app.include_router(pop_api.router)
    app.include_router(frontend_ui.router)

    # Wrap the built stack so 500 responses of ServerErrorMiddleware carry the headers too.
    build_stack = app.build_middleware_stack
    app.build_middleware_stack = lambda: SecurityHeadersMiddleware(build_stack())

    return app


__all__ = ["create_app"]
