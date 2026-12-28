#!/usr/bin/env python3
#
# app/utils/supervisor.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Application maintenance policy and JSON status adapter for the native watchdog."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

from gillbates_watchdog import (
    ServiceAlert,
    ServiceExitedError,
    ServiceHungError,
    ServiceSpec,
    ServiceState,
    SupervisionPolicy,
)
from gillbates_watchdog import ServiceSupervisor as Watchdog

from . import maintenance


class ServiceSupervisor(Watchdog):
    """Pause service restarts during maintenance and expose the application's JSON status shape."""

    def __init__(self, policy: SupervisionPolicy | None = None, **kwargs: Any) -> None:
        policy = policy or SupervisionPolicy()
        self._pause_poll = policy.pause_poll
        super().__init__(policy, paused=maintenance.is_active, **kwargs)

    def add(self, spec: ServiceSpec) -> None:
        async def run() -> None:
            while True:
                try:
                    await spec.run()
                    return
                except maintenance.MaintenanceActiveError:
                    await self._wait_for_maintenance()

        super().add(replace(spec, run=run))

    async def _wait_for_maintenance(self) -> None:
        await asyncio.sleep(self._pause_poll)
        resumed = asyncio.Event()
        loop = asyncio.get_running_loop()
        timer = None

        def check_pause() -> None:
            nonlocal timer
            if maintenance.is_active():
                timer = loop.call_later(self._pause_poll, check_pause)
            else:
                resumed.set()

        check_pause()
        try:
            await resumed.wait()
        finally:
            if timer is not None:
                timer.cancel()

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {name: status.as_dict() for name, status in super().snapshot().items()}


__all__ = [
    "ServiceAlert",
    "ServiceExitedError",
    "ServiceHungError",
    "ServiceSpec",
    "ServiceState",
    "ServiceSupervisor",
    "SupervisionPolicy",
]
