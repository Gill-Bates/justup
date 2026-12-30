#!/usr/bin/env python3
#
# tests/test_nmap_worker_supervisor.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""docker/nmap-worker.sh: readiness handshake, bounded restarts and the published status."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "docker" / "nmap-worker.sh"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")

# Stand-in worker: binds the Unix socket like the real one, lives LIFETIME seconds, then exits.
FAKE_WORKER = """
import os, signal, socket, sys, time
if os.environ.get("FAKE_IGNORE_TERM") == "1":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if os.environ.get("FAKE_BIND") == "1":
    server = socket.socket(socket.AF_UNIX)
    server.bind(os.environ["JUSTUP_NMAP_SOCKET"])
time.sleep(float(os.environ["FAKE_LIFETIME"]))
"""


def run_supervisor(tmp_path: Path, *, bind: bool, lifetime: float, handshake_ok: bool = True, **limits):
    status = tmp_path / "status.json"
    launches = tmp_path / "launches"
    env = {
        **os.environ,
        "NMAP_WORKER_STATUS_FILE": str(status),
        "JUSTUP_NMAP_SOCKET": str(tmp_path / "nmap.sock"),
        "NMAP_WORKER_READY_TIMEOUT": str(limits.get("ready_timeout", 3)),
        "NMAP_WORKER_MAX_FAILURES": str(limits.get("max_failures", 3)),
        "NMAP_WORKER_MAX_BACKOFF": "1",
        "FAKE_BIND": "1" if bind else "0",
        "FAKE_LIFETIME": str(lifetime),
        "FAKE_IGNORE_TERM": "1" if limits.get("ignore_term") else "0",
        "FAKE_PYTHON": sys.executable,
        "FAKE_LAUNCHES": str(launches),
    }
    script = f"""
source '{SCRIPT}'
STOP_TIMEOUT=1
launch_worker() {{
    rm -f "$JUSTUP_NMAP_SOCKET"
    echo x >> "$FAKE_LAUNCHES"
    "$FAKE_PYTHON" -c "$FAKE_WORKER" &
}}
handshake() {{ {'[ -S "$JUSTUP_NMAP_SOCKET" ]' if handshake_ok else "return 1"}; }}
supervise
"""
    result = subprocess.run(
        ["bash", "-c", script],
        env={**env, "FAKE_WORKER": FAKE_WORKER},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    count = len(launches.read_text().split()) if launches.exists() else 0
    return result, json.loads(status.read_text()), count


def test_worker_that_dies_at_startup_is_retried_then_reported_failed(tmp_path):
    result, status, launches = run_supervisor(tmp_path, bind=False, lifetime=0)
    assert result.returncode == 1
    assert launches == 3  # bounded: no endless fast restart loop
    assert status["state"] == "failed"
    assert "exited during startup" in status["detail"]
    assert status["restarts"] == 2


def test_socket_that_never_becomes_ready_times_out(tmp_path):
    result, status, launches = run_supervisor(tmp_path, bind=False, lifetime=30, ready_timeout=1, max_failures=2)
    assert result.returncode == 1
    assert launches == 2
    assert status["state"] == "failed"
    assert "not ready within 1s" in status["detail"]


def test_worker_that_ignores_term_is_killed_and_the_failure_is_published(tmp_path):
    result, status, launches = run_supervisor(
        tmp_path, bind=False, lifetime=120, ready_timeout=1, max_failures=2, ignore_term=True
    )
    assert result.returncode == 1
    assert launches == 2
    assert status["state"] == "failed"
    assert "not ready within 1s, gave up" in status["detail"]
    assert "killing it" in result.stdout


def test_failing_handshake_is_not_ready_even_with_a_socket(tmp_path):
    result, status, _ = run_supervisor(
        tmp_path, bind=True, lifetime=30, handshake_ok=False, ready_timeout=1, max_failures=1
    )
    assert result.returncode == 1
    assert "not ready" in status["detail"]
    assert "worker ready" not in result.stdout


def test_worker_that_ends_after_being_ready_is_restarted_with_backoff_then_given_up(tmp_path):
    result, status, launches = run_supervisor(tmp_path, bind=True, lifetime=1.5)
    assert launches == 3
    assert result.stdout.count("worker ready") == 3
    assert "exited with status" in status["detail"]
    assert status["state"] == "failed"
    assert status["restarts"] == 2


def test_invalid_limit_fails_closed_without_launching_a_worker(tmp_path):
    result, status, launches = run_supervisor(tmp_path, bind=True, lifetime=0, ready_timeout="abc")
    assert result.returncode == 1
    assert launches == 0
    assert status["state"] == "failed"
    assert "NMAP_WORKER_READY_TIMEOUT" in status["detail"]


def test_status_detail_is_sanitised_and_file_is_world_readable(tmp_path):
    _, status, _ = run_supervisor(tmp_path, bind=False, lifetime=0, max_failures=1)
    assert set(status) == {"state", "detail", "restarts", "since"}
    assert (tmp_path / "status.json").stat().st_mode & 0o044 == 0o044


def test_write_status_sanitises_hostile_detail(tmp_path):
    status = tmp_path / "status.json"
    script = f"source '{SCRIPT}'; restarts=0; write_status failed 'a\"b\\c<x>'"
    subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "NMAP_WORKER_STATUS_FILE": str(status)},
        check=True,
        timeout=10,
    )
    assert json.loads(status.read_text())["detail"] == "a_b_c_x_"


def test_client_reports_the_published_worker_state_as_the_unavailable_reason(tmp_path, monkeypatch):
    import asyncio

    from app.services import nmap_client
    from app.services.nmap_scanner import NmapScannerError

    status = tmp_path / "status.json"
    status.write_text('{"state":"failed","detail":"worker not ready within 20s","restarts":2,"since":"x"}')
    monkeypatch.setattr(nmap_client, "WORKER_STATUS_PATH", status)
    monkeypatch.setattr(nmap_client, "SOCKET_PATH", str(tmp_path / "missing.sock"))
    with pytest.raises(NmapScannerError) as raised:
        asyncio.run(nmap_client.request_scan("192.0.2.1", tcp_ports=[80]))
    assert raised.value.error.code == "unavailable"
    assert "failed: worker not ready within 20s" in raised.value.error.message
    status.write_text("not json")
    assert nmap_client.worker_status()["state"] == "unknown"
