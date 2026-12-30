#!/usr/bin/env python3
#
# tests/test_monitor_round4.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

# ruff: noqa: SLF001
"""Dual-stack probe fallback and alert deferral after a failed status write."""

from __future__ import annotations

import asyncio
import threading
import socket
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

from app.db import sqlite as sqlite_db
from app.monitor import checks, scheduler
from app.utils.time import utcnow
from tests import _support  # noqa: F401 - imported for its sys.path side effect
from tests.test_scheduler_alert_state import _sched, _target

V4, V6 = "93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"


def _infos(*ips: str):
    return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in ips]


def _resolve(system: list[str], first: str | None):
    """Patch DNS: public answer ``first`` (AAAA answered first) and the system resolver ``system``."""
    return (
        mock.patch.object(checks, "_is_host_blocked_async", mock.AsyncMock(return_value=False)),
        mock.patch.object(checks, "_resolve_host_via_public_dns_first_answer", mock.AsyncMock(return_value=first)),
        mock.patch("socket.getaddrinfo", return_value=_infos(*system)),
        mock.patch.object(checks, "resolve_validated", return_value=None),
    )


def _tcp(system, first, reachable: set[str]):
    tried: list[str] = []

    def connect(addr, **_kw):
        tried.append(addr[0])
        if addr[0] not in reachable:
            raise OSError(113, "no route")
        return mock.MagicMock()

    p = _resolve(system, first)
    with p[0], p[1], p[2], p[3], mock.patch.object(socket, "create_connection", side_effect=connect):
        return asyncio.run(checks.tcp_connect("dual.example", 443, timeout_seconds=2)), tried


def test_ipv6_first_but_unreachable_falls_back_to_ipv4():
    result, tried = _tcp([V6, V4], V6, {V4})
    assert result.ok and tried == [V6, V4]


def test_ipv6_only_and_ipv4_only_targets():
    assert _tcp([V6], V6, {V6})[0].ok
    assert _tcp([V4], V4, {V4})[0].ok


def test_both_families_unreachable_is_down():
    result, tried = _tcp([V6, V4], V6, set())
    assert not result.ok and set(tried) == {V4, V6}


def test_blocked_addresses_are_never_used():
    result, tried = _tcp(["127.0.0.1", "::1"], "127.0.0.1", {"127.0.0.1", "::1"})
    assert not result.ok and result.detail == "blocked host" and tried == []


def test_blocked_fallback_address_is_dropped():
    result, tried = _tcp([V6, "169.254.169.254"], V6, {"169.254.169.254"})
    assert not result.ok and "169.254.169.254" not in tried


def test_ping_falls_back_to_second_family():
    seen: list[str] = []

    def run(cmd, **_kw):
        seen.append(cmd[-1])
        code = 0 if cmd[-1] == V4 else 1
        return mock.Mock(returncode=code, stdout="time=1.5 ms", stderr="")

    p = _resolve([V6, V4], V6)
    with p[0], p[1], p[2], p[3], mock.patch("subprocess.run", side_effect=run):
        result = asyncio.run(checks.ping("dual.example", timeout_seconds=4))
    assert result.ok and seen == [V6, V4]


def test_certificate_falls_back_to_ipv4_and_keeps_hostname(monkeypatch):
    monkeypatch.setattr(checks, "_resolve_probe_addresses", mock.AsyncMock(return_value=[V6, V4]))
    socket_context = mock.MagicMock()
    tls = mock.MagicMock()
    tls.wrap_socket.return_value.__enter__.return_value.getpeercert.return_value = b"certificate"
    connect = mock.Mock(side_effect=[OSError(101, "network unreachable"), socket_context])
    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(checks.ssl, "create_default_context", lambda: tls)
    monkeypatch.setattr(
        checks.x509, "load_der_x509_certificate", lambda _der: SimpleNamespace(not_valid_after_utc=utcnow())
    )
    result = asyncio.run(checks.cert_expiration("dual.example", timeout_seconds=4))
    assert result.ok
    assert [call.args[0][0] for call in connect.call_args_list] == [V6, V4]
    assert tls.wrap_socket.call_args.kwargs["server_hostname"] == "dual.example"


@pytest.mark.parametrize("skip", [False, True])
@pytest.mark.parametrize("port", ["99999", "abc"])
def test_invalid_url_port_is_reported_as_check_failure(skip, port):
    result = asyncio.run(checks.http_head(f"http://example.com:{port}/", skip_ssrf_check=skip))
    assert not result.ok and result.detail == "invalid URL format"


def test_ping_network_unreachable_is_retryable():
    with (
        mock.patch.object(checks, "_resolve_probe_addresses", mock.AsyncMock(return_value=[V4])),
        mock.patch("subprocess.run", return_value=mock.Mock(returncode=1, stdout="Network is unreachable", stderr="")),
    ):
        result = asyncio.run(checks.ping("dual.example"))
    assert checks.is_retryable_detail(result.detail)


async def _run_backup(sched, now):
    await sched._run_scheduled_backup(now)
    await sched._backup_task


def test_checks_continue_while_a_scheduled_backup_is_blocked(tmp_path, monkeypatch):
    from app.utils import scheduled_backup

    release = threading.Event()
    calls = []

    def blocked(**_kwargs):
        calls.append(1)
        assert release.wait(10)
        return {"ok": True}

    monkeypatch.setattr(scheduled_backup, "run_scheduled_backup", blocked)

    async def scenario():
        sched = scheduler.MonitorScheduler(get_conn=lambda: None, tsdb_dir=tmp_path / "tsdb")
        checked = []

        async def check(target_id, _now, _generation):
            checked.append(target_id)

        sched._run_target = check
        sched._refresh_targets_async = mock.AsyncMock()
        sched._run_quality_probe = mock.AsyncMock()
        sched._run_housekeeping = mock.AsyncMock()
        sched._last_heartbeat_at = utcnow()
        loop = asyncio.get_running_loop()
        try:
            for _ in range(2):
                # Due again each time: a second backup must still not start beside the running one.
                sched._next_scheduled_backup_at = utcnow() - timedelta(seconds=1)
                sched._rt[1] = scheduler.TargetRuntime(next_due=utcnow())
                await asyncio.wait_for(sched._run_iteration(loop), timeout=5)
            assert checked == [1, 1]
            assert not sched._backup_task.done()

            stopping = asyncio.create_task(sched.stop())
            await asyncio.sleep(0.05)
            assert not stopping.done()  # stop waits for the running backup
            release.set()
            await asyncio.wait_for(stopping, timeout=5)
            assert sched._backup_task is None
            assert calls == [1]
        finally:
            release.set()

    asyncio.run(scenario())


def test_scheduled_backup_receives_the_configured_database(tmp_path, monkeypatch):
    from app.utils import scheduled_backup

    db_path = tmp_path / "custom.db"
    sched = scheduler.MonitorScheduler(get_conn=lambda: None, tsdb_dir=tmp_path / "tsdb", db_path=db_path)
    sched._next_scheduled_backup_at = utcnow() - timedelta(seconds=1)
    run = mock.Mock()
    monkeypatch.setattr(scheduled_backup, "run_scheduled_backup", run)
    asyncio.run(_run_backup(sched, utcnow()))
    run.assert_called_once_with(db_path=db_path, data_dir=tmp_path, expected_generation=mock.ANY)


def test_scheduled_backup_retries_after_maintenance(tmp_path, monkeypatch):
    from app.utils import scheduled_backup

    sched = scheduler.MonitorScheduler(get_conn=lambda: None, tsdb_dir=tmp_path / "tsdb")
    now = utcnow()
    sched._next_scheduled_backup_at = now - timedelta(seconds=1)
    monkeypatch.setattr(
        scheduled_backup, "run_scheduled_backup", lambda **_kwargs: {"skipped": True, "reason": "maintenance"}
    )
    asyncio.run(_run_backup(sched, now))
    assert sched._next_scheduled_backup_at == now + timedelta(minutes=5)


def test_stop_cancels_and_joins_background_udp_task(tmp_path):
    async def scenario():
        sched = scheduler.MonitorScheduler(get_conn=lambda: None, tsdb_dir=tmp_path / "tsdb")
        started = asyncio.Event()
        ended = asyncio.Event()

        async def scan():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                ended.set()

        rt = scheduler.TargetRuntime(next_due=utcnow())
        sched._rt[1] = rt
        rt.udp_task = asyncio.create_task(scan())
        await started.wait()
        await sched.stop()
        assert ended.is_set() and rt.udp_task is None

    asyncio.run(scenario())


def test_restart_cancels_previous_background_udp_task(tmp_path):
    async def scenario():
        sched = scheduler.MonitorScheduler(get_conn=lambda: None, tsdb_dir=tmp_path / "tsdb")
        started = asyncio.Event()
        ended = asyncio.Event()

        async def scan():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                ended.set()

        async def run_loop():
            assert ended.is_set() and rt.udp_task is None

        rt = scheduler.TargetRuntime(next_due=utcnow())
        sched._rt[1] = rt
        rt.udp_task = asyncio.create_task(scan())
        await started.wait()
        sched._register_run = mock.Mock()
        sched._run_loop = run_loop
        await sched.run()

    asyncio.run(scenario())


def test_failed_refresh_remains_requested(tmp_path):
    async def scenario():
        sched = scheduler.MonitorScheduler(get_conn=lambda: None, tsdb_dir=tmp_path / "tsdb")
        sched.request_refresh()
        sched._refresh_targets_async = mock.AsyncMock(side_effect=RuntimeError("refresh failed"))
        with pytest.raises(RuntimeError, match="refresh failed"):
            await sched._run_iteration(asyncio.get_running_loop())
        assert sched._refresh_requested

    asyncio.run(scenario())


def test_certificate_check_runs_once_across_availability_retries(db_path, tmp_path, monkeypatch):
    tid = _target(db_path, enable_ping=True, enable_cert_expiration=True, max_retries=1)
    sched = _sched(db_path, tmp_path)
    sched._refresh_targets(utcnow())
    ping = mock.AsyncMock(side_effect=[checks.CheckResult(ok=False, detail="timeout"), checks.CheckResult(ok=True)])
    cert = mock.AsyncMock(return_value=checks.CheckResult(ok=True, value={"remaining_days": 10.0}))
    monkeypatch.setattr(scheduler, "MAX_BACKOFF_SECONDS", 0)
    with (
        mock.patch.object(checks, "ping", ping),
        mock.patch.object(checks, "cert_expiration", cert),
        mock.patch.object(scheduler.tsdb_db, "append_points"),
    ):
        asyncio.run(sched._run_target(tid, utcnow()))
    assert ping.await_count == 2
    assert cert.await_count == 1


def test_status_write_failure_defers_alert(db_path, tmp_path):
    tid = _target(db_path, enable_ping=True)
    sched = _sched(db_path, tmp_path)
    sched._refresh_targets(utcnow())
    sched._rt[tid].down_since_by_service["ping"] = utcnow() - timedelta(minutes=30)
    failed = scheduler.checks.CheckResult(ok=False, detail="timeout")
    alert = mock.AsyncMock()
    sched._maybe_alert = alert
    with (
        mock.patch.object(scheduler.checks, "ping", mock.AsyncMock(return_value=failed)),
        mock.patch.object(scheduler.tsdb_db, "append_points"),
        mock.patch.object(sqlite_db, "set_target_status_snapshot", side_effect=OSError("disk")),
    ):
        asyncio.run(sched._run_target(tid, utcnow()))
    alert.assert_not_called()
    assert (tid, "status") in sched._persistence_failures

    with (
        mock.patch.object(scheduler.checks, "ping", mock.AsyncMock(return_value=failed)),
        mock.patch.object(scheduler.tsdb_db, "append_points"),
    ):
        asyncio.run(sched._run_target(tid, utcnow()))
    alert.assert_called_once()


@pytest.mark.parametrize("name", ["BLOCKED_NETWORKS"])
def test_unused_blocked_networks_constant_is_gone(name):
    assert not hasattr(checks, name)
