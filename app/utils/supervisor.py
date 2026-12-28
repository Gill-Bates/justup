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
        self._maintenance_interruptions: set[str] = set()
        self._pause_timers: dict[str, asyncio.TimerHandle] = {}
        self._shutdown_requested = False
        super().__init__(policy, paused=self._maintenance_paused, **kwargs)

    def _maintenance_paused(self) -> bool:
        return bool(self._maintenance_interruptions) or maintenance.is_active()

    def begin_shutdown(self) -> None:
        self._shutdown_requested = True
        for timer in self._pause_timers.values():
            timer.cancel()
        self._pause_timers.clear()
        self._maintenance_interruptions.clear()
        super().begin_shutdown()

    async def stop(self, timeout: float = 5.0, cancel_timeout: float = 5.0) -> None:
        self.begin_shutdown()
        await super().stop(timeout=timeout, cancel_timeout=cancel_timeout)

    def add(self, spec: ServiceSpec) -> None:
        async def run() -> None:
            if self._shutdown_requested:
                return
            try:
                await spec.run()
            except maintenance.MaintenanceActiveError:
                self._maintenance_interruptions.add(spec.name)
                self._release_maintenance_interruption(spec.name)
                raise

        super().add(replace(spec, run=run))

    def _release_maintenance_interruption(self, name: str) -> None:
        loop = asyncio.get_running_loop()
        previous = self._pause_timers.pop(name, None)
        if previous is not None:
            previous.cancel()

        def check_pause() -> None:
            state = super(ServiceSupervisor, self).snapshot()[name].state
            if self._shutdown_requested or (not maintenance.is_active() and state is ServiceState.PAUSED):
                self._maintenance_interruptions.discard(name)
                self._pause_timers.pop(name, None)
                return
            self._pause_timers[name] = loop.call_later(self._pause_poll, check_pause)

        self._pause_timers[name] = loop.call_later(self._pause_poll, check_pause)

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
