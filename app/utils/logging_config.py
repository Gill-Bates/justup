#!/usr/bin/env python3
#
# app/utils/logging_config.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""
Early logging configuration.

This module is imported before uvicorn starts to ensure all logs
(including uvicorn's startup messages) have consistent formatting.
"""

from __future__ import annotations

import logging
import time

from gillbates_logging import LineLog


class HealthEndpointFilter(logging.Filter):
    """Filter that limits /health endpoint logging to once per minute.

    Under ``python -m app`` uvicorn's log_config replaces these handlers, so the filter
    only applies when uvicorn is started without that config.
    """

    def __init__(self, interval: int = 60):
        super().__init__()
        self.interval = interval
        self._last_health_log: float = 0.0

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "/health" in msg and "GET" in msg:
            now = time.time()
            if now - self._last_health_log < self.interval:
                return False
            self._last_health_log = now
        return True


# One line per record (UTC time | level | source | message), control characters escaped.
LOG = LineLog("justup")
LOG.setup("INFO")

# uvicorn loggers propagate to the root handler; only the access filter is added here.
logging.getLogger("uvicorn.access").addFilter(HealthEndpointFilter(interval=60))

# Reduce noise from HTTP clients
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("watchfiles").setLevel(logging.WARNING)
