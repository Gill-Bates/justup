#!/usr/bin/env python3
#
# app/__main__.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Entry point for running the application (python -m app)."""

from __future__ import annotations

import contextlib
import logging
import sys

from gillbates_shutdown_handler import chain_signal_handlers

from .utils.logging_config import LOG


class _AccessToDebugFilter(logging.Filter):
    """Emit uvicorn access records (logged at INFO) only for LOG_LEVEL=DEBUG, labelled DEBUG."""

    def filter(self, record: logging.LogRecord) -> bool:
        # uvicorn.run(log_level=...) resets the access logger level, so the handler decides.
        # The root level is the configured LOG_LEVEL (set by app.main._setup_logging).
        if logging.getLogger().getEffectiveLevel() > logging.DEBUG:
            return False
        record.levelno = logging.DEBUG
        record.levelname = "DEBUG"
        return True


# Uvicorn log config dict (overrides internal defaults)
UVICORN_LOG_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "access_debug": {"()": _AccessToDebugFilter},
    },
    "loggers": {
        # No handlers: records propagate to the root handler that LineLog.setup installed.
        "uvicorn": {"level": "INFO"},
        "uvicorn.error": {"level": "INFO"},
        "uvicorn.access": {"level": "WARNING", "filters": ["access_debug"]},
    },
}


def make_server_class():
    """Build a uvicorn Server that ends SSE streams as soon as a stop signal arrives."""
    import uvicorn

    class _Server(uvicorn.Server):
        _event_stream_close_requested = False

        @contextlib.contextmanager
        def capture_signals(self):
            with super().capture_signals():
                restore = chain_signal_handlers(self.close_event_streams, force_exit_on_second_signal=False)
                try:
                    yield
                finally:
                    restore()

        def close_event_streams(self, _sig: int) -> None:
            if self._event_stream_close_requested:
                return
            self._event_stream_close_requested = True
            bus = getattr(getattr(self.config.app, "state", None), "event_bus", None)
            if bus is not None:
                bus.close_threadsafe()

        def handle_exit(self, sig, frame) -> None:
            # Both OS signals and direct embedding-thread stop calls close streams before Uvicorn waits.
            try:
                self.close_event_streams(sig)
            except RuntimeError, OSError:
                logging.getLogger(__name__).exception("Failed to close event streams during shutdown")
            finally:
                super().handle_exit(sig, frame)

    return _Server


def main() -> None:
    """Launch uvicorn with the FastAPI app."""
    import uvicorn

    from .main import create_app
    from .utils.config import ConfigValidationError, load_config

    try:
        cfg = load_config()
    except ConfigValidationError as exc:
        LOG.print_log("CRITICAL", LOG.tags["CRITICAL"], f"FATAL: {exc}")
        raise SystemExit(1) from exc
    app = create_app()

    config = uvicorn.Config(
        app,
        host=cfg.host,
        port=cfg.port,
        # Proxy headers are resolved by utils.client_ip (TRUSTED_PROXIES); uvicorn
        # would otherwise rewrite client/scheme from any peer's headers.
        proxy_headers=False,
        log_level=cfg.log_level.lower(),
        log_config=UVICORN_LOG_CONFIG,
        # Safety net only: streams are closed on the stop signal (see make_server_class).
        timeout_graceful_shutdown=5,
    )
    # Uvicorn re-raises the captured SIGINT after a clean shutdown; uvicorn.run() swallows it too.
    with contextlib.suppress(KeyboardInterrupt):
        make_server_class()(config).run()


if __name__ == "__main__":
    sys.exit(main() or 0)
