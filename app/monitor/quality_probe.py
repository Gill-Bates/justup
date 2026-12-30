#!/usr/bin/env python3
#
# app/monitor/quality_probe.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""
Monitoring Quality Probe – measures the monitor's own connectivity.

This module implements a median-based quality gate that prevents false
alerts when the monitoring host itself has connectivity issues.

Supports two target types:
- HTTP URLs (https://..., http://...): HTTP HEAD request
- Plain IPs/hostnames: ICMP ping

The quality score (0-100) is computed from:
- Success ratio of probe targets (60% weight)
- Median latency compared to threshold (40% weight)

States:
- "down": Fewer than 2/3 of the targets reachable (any score), or fewer than the
  minimum successful probes (then score=None); target checks are suspended
- "degraded": >= 2/3 reachable but Score < MIN_SCORE; target checks are suspended
- "ok": >= 2/3 reachable and Score >= MIN_SCORE, all checks proceed normally
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import re
import statistics
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

from app.utils.constants import (
    QUALITY_MAX_TARGETS,
    QUALITY_MIN_SCORE_DEFAULT,
    QUALITY_MIN_TARGETS,
    QUALITY_RTT_THRESHOLD_MS_DEFAULT,
    SettingKeys,
)
from app.utils.runtime_fields import split_quality_targets
from app.utils.runtime_settings import get_runtime_int, get_runtime_setting
from app.utils.ssrf import redact_url

_log = logging.getLogger(__name__)

# Module-level state for score smoothing (EMA) with thread-safe access
_score_lock = threading.Lock()
_last_score: float | None = None

# Built-in defaults; targets, score and RTT threshold are tunable in Settings
DEFAULT_QUALITY_TARGETS = [
    "https://1.1.1.1",  # Cloudflare (HTTP)
    "8.8.8.8",  # Google DNS (Ping)
    "9.9.9.9",  # Quad9 (Ping)
    "https://www.de-cix.net",  # DE-CIX (HTTP)
    "https://cloudflare.com",  # Cloudflare (HTTP)
]
DEFAULT_MIN_SCORE = QUALITY_MIN_SCORE_DEFAULT
DEFAULT_RTT_THRESHOLD_MS = QUALITY_RTT_THRESHOLD_MS_DEFAULT
PROBE_TIMEOUT_SECONDS = 4.0  # Generous timeout for real networks
SCORE_SMOOTHING_FACTOR = 0.3  # EMA: 30% new, 70% previous
MAX_CONCURRENT_PROBES = 5  # Limit parallel probes to avoid self-DoS
PROBE_TOTAL_TIMEOUT_SECONDS = 20.0  # Hard cap for one run; the probe cycle is 30 s

# Regex to detect if target is a URL (has scheme)
URL_PATTERN = re.compile(r"^https?://", re.IGNORECASE)


@dataclass
class QualityResult:
    """Result of a quality probe run."""

    score: float | None  # 0-100, None if no connectivity
    median_latency_ms: float | None
    success_ratio: float  # 0.0-1.0
    state: str  # "ok" | "degraded" | "down"


def _is_ip_url(url: str) -> bool:
    """Check if URL target is an IP address (IPv4 or IPv6).

    Returns True for:
    - https://1.1.1.1
    - https://[2606:4700:4700::1111]
    """
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def get_quality_targets() -> list[str]:
    """
    Get the list of quality probe targets from the settings database.

    Supports mixed formats:
    - URLs: https://1.1.1.1, https://www.example.com
    - IPs: 8.8.8.8, 9.9.9.9 (will use ping)
    - Hostnames: dns.google (will use ping)

    Falls back to sensible defaults if not configured.
    """
    raw = str(get_runtime_setting(SettingKeys.QUALITY_TARGETS, "") or "")
    if raw.strip():
        targets = split_quality_targets(raw)
        if len(targets) > QUALITY_MAX_TARGETS:
            # Only a stored list from before the limit gets here; Settings rejects new ones.
            _log.warning("Quality targets: %d entries, using the first %d", len(targets), QUALITY_MAX_TARGETS)
            targets = targets[:QUALITY_MAX_TARGETS]
        if len(targets) >= QUALITY_MIN_TARGETS:
            return targets
        _log.warning("Quality targets: %d entries (minimum %d), using defaults", len(targets), QUALITY_MIN_TARGETS)
    return DEFAULT_QUALITY_TARGETS


def get_min_score() -> int:
    """Get minimum acceptable quality score."""
    return get_runtime_int(SettingKeys.QUALITY_MIN_SCORE, DEFAULT_MIN_SCORE, minimum=0, maximum=100)


def get_rtt_threshold() -> int:
    """Get RTT threshold in milliseconds."""
    return get_runtime_int(SettingKeys.QUALITY_RTT_THRESHOLD_MS, DEFAULT_RTT_THRESHOLD_MS, minimum=1, maximum=10000)


async def _measure_http_rtt(client: httpx.AsyncClient, url: str) -> float | None:
    """
    Measure round-trip time via HTTP HEAD request.

    Uses the passed client (with appropriate verify setting).
    Does not follow redirects to get accurate RTT for the target itself.
    Redirects (3xx) are treated as success (server responded).
    Returns RTT in milliseconds, or None on failure.
    """
    try:
        start = time.monotonic()
        resp = await client.head(url, follow_redirects=False)
        elapsed_ms = (time.monotonic() - start) * 1000

        # Treat server errors (5xx) as failures, but redirects (3xx) are OK
        # The probe measures "is the server responding", not "is content available"
        if resp.status_code >= 500:
            _log.debug("Quality probe HTTP %s returned %d", redact_url(url), resp.status_code)
            return None

        return elapsed_ms
    except httpx.TimeoutException:
        _log.debug("Quality probe HTTP %s timed out", redact_url(url))
        return None
    except httpx.RequestError as e:
        _log.debug("Quality probe HTTP %s failed: %s", redact_url(url), e)
        return None
    except Exception as e:  # noqa: BLE001 - quality-probe boundary: any failure degrades to no measurement
        _log.debug("Quality probe HTTP %s unexpected error: %s", redact_url(url), e)
        return None


async def _stop_process(proc: asyncio.subprocess.Process) -> None:
    """Terminate a still running child: SIGTERM, a short grace period, then SIGKILL; always reaped."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=0.5)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await asyncio.shield(proc.wait())


async def _measure_ping_rtt(host: str, timeout: float = PROBE_TIMEOUT_SECONDS) -> float | None:
    """
    Measure round-trip time via ICMP ping.

    Uses the system ping command with both OS-level and asyncio timeout protection.
    Returns RTT in milliseconds, or None on failure.

    Note: ping -W timeout semantics vary by platform:
    - Linux: -W is in seconds
    - macOS/BSD: -W is in milliseconds, use -t for seconds
    This implementation targets Linux (Docker container environment).
    """
    try:
        # -n: No reverse DNS lookup to avoid hanging on DNS failures
        # "--" keeps a host starting with "-" from being parsed as an option
        cmd = ["ping", "-c", "1", "-W", str(int(timeout)), "-n", "--", host]
        start = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        # Asyncio timeout wrapper to catch cases where ping process hangs
        try:
            stdout, _ = await asyncio.wait_for(
                proc.communicate(),
                timeout=timeout + 2.0,  # OS timeout + buffer
            )
        except TimeoutError:
            _log.debug("Quality probe ping %s timed out (asyncio)", host)
            return None
        finally:
            # Also reached on cancellation: never leave a ping child behind.
            await _stop_process(proc)

        elapsed_ms = (time.monotonic() - start) * 1000

        if proc.returncode == 0:
            # Try to extract RTT from ping output (more accurate)
            output = stdout.decode("utf-8", errors="ignore")
            # Look for "time=X.XX ms" in output
            match = re.search(r"time[=<]\s*([\d.]+)\s*ms", output, re.IGNORECASE)
            if match:
                return float(match.group(1))
            # Fallback to measured time
            return elapsed_ms
        _log.debug("Quality probe ping %s failed (exit %d)", host, proc.returncode)
        return None

    except TimeoutError:
        _log.debug("Quality probe ping %s timed out", host)
        return None
    except Exception as e:  # noqa: BLE001 - quality-probe boundary: any failure degrades to no measurement
        _log.debug("Quality probe ping %s error: %s", host, e)
        return None


async def _measure_target_rtt(
    client: httpx.AsyncClient,
    target: str,
    semaphore: asyncio.Semaphore,
) -> tuple[str, float | None]:
    """
    Measure RTT to a target, auto-detecting HTTP vs Ping.

    Uses semaphore to limit concurrent probes.
    Client is already configured with appropriate verify setting.
    Returns (target, rtt_ms) tuple.
    """
    async with semaphore:
        if URL_PATTERN.match(target):
            rtt = await _measure_http_rtt(client, target)
        else:
            rtt = await _measure_ping_rtt(target)

        return (target, rtt)


async def run_quality_probe() -> QualityResult:
    """
    Run the quality probe against all configured targets.

    Uses async HTTP HEAD requests for URLs and ICMP ping for IPs/hostnames.
    Median-based aggregation determines connectivity quality.

    Returns:
        QualityResult with score, latency, success ratio, and state.
    """
    global _last_score
    targets, rtt_threshold, min_score = await asyncio.to_thread(
        lambda: (get_quality_targets(), get_rtt_threshold(), get_min_score())
    )

    rtts: list[float] = []

    # Semaphore limits concurrent probes to avoid network/resource exhaustion
    probe_semaphore = asyncio.Semaphore(MAX_CONCURRENT_PROBES)

    # Separate clients for verified and unverified HTTPS (IP-based URLs need verify=False)
    # Most targets use the verified client, IP URLs get special treatment
    async with (
        httpx.AsyncClient(
            timeout=httpx.Timeout(PROBE_TIMEOUT_SECONDS),
            verify=True,
        ) as verified_client,
        httpx.AsyncClient(
            timeout=httpx.Timeout(PROBE_TIMEOUT_SECONDS),
            verify=False,  # noqa: S501 - IP-based HTTPS targets have no hostname cert; reachability probe, not a trust assertion
        ) as unverified_client,
    ):
        # Run probes with limited concurrency, selecting appropriate client per target
        tasks = []
        for target in targets:
            # Use unverified client for IP-based HTTPS URLs (IPv4 + IPv6)
            if _is_ip_url(target):
                tasks.append(_measure_target_rtt(unverified_client, target, probe_semaphore))
            else:
                tasks.append(_measure_target_rtt(verified_client, target, probe_semaphore))

        started = {asyncio.ensure_future(task) for task in tasks}
        try:
            done, pending = await asyncio.wait(started, timeout=PROBE_TOTAL_TIMEOUT_SECONDS)
            if pending:
                _log.warning(
                    "Quality probe: %d targets unfinished after %.0fs, counted as failed",
                    len(pending),
                    PROBE_TOTAL_TIMEOUT_SECONDS,
                )
        finally:
            # Also on cancellation of the whole run: every started task is cancelled and awaited.
            unfinished = [t for t in started if not t.done()]
            for task in unfinished:
                task.cancel()
            if unfinished:
                await asyncio.gather(*unfinished, return_exceptions=True)

        for finished in done:
            try:
                _target, rtt = finished.result()
            except Exception as exc:  # noqa: BLE001 - one failed probe must not abort the run
                _log.debug("Quality probe exception: %s", exc)
                continue
            if rtt is not None:
                rtts.append(rtt)

    total = len(targets)
    succeeded = len(rtts)
    success_ratio = succeeded / total if total > 0 else 0.0

    # Minimum required successes: the higher of 2 and floor(targets / 3) (integer division rounds down)
    # This ensures statistical validity for median calculation and prevents false positives
    # when most targets are unreachable.
    min_required = max(2, len(targets) // 3)
    if len(rtts) < min_required:
        with _score_lock:
            _last_score = None
        _log.warning(
            "Quality probe: only %d/%d targets reachable (min %d required) -> state=down",
            len(rtts),
            total,
            min_required,
        )
        return QualityResult(
            score=None,
            median_latency_ms=None,
            success_ratio=success_ratio,
            state="down",
        )

    # Compute median RTT (robust against outliers)
    median_rtt = statistics.median(rtts)

    # Score calculation with weighted components:
    # - 60% weight: success ratio (actual successful probes)
    #   Weighted higher because reliability is more important than speed for monitoring.
    # - 40% weight: latency score (1 - median/threshold, clamped 0-1)
    #   Penalizes high latency but doesn't dominate the score.
    latency_score = max(0.0, min(1.0, 1 - (median_rtt / rtt_threshold)))
    raw_score = (success_ratio * 0.6 + latency_score * 0.4) * 100

    # Apply asymmetric EMA smoothing: fast drop on degradation, slow recovery
    # This prevents delayed failure detection while avoiding alert flapping.
    with _score_lock:
        if _last_score is not None:
            if raw_score < _last_score:
                # Fast but not instant drop: 80% new, 20% previous
                # Prevents single-probe flapping while still reacting quickly
                score = round(_last_score * 0.2 + raw_score * 0.8, 1)
            else:
                # Slow recovery: smooth upward to avoid flapping
                score = round(_last_score * (1 - SCORE_SMOOTHING_FACTOR) + raw_score * SCORE_SMOOTHING_FACTOR, 1)
        else:
            score = round(raw_score, 1)
        _last_score = score

    # State determination: the 2/3 reachability rule precedes the score decision.
    # - "down": fewer than 2/3 of the targets reachable, regardless of score
    #   (integer math avoids float precision issues).
    # - "ok": 2/3+ reachable and score meets the threshold.
    # - "degraded": 2/3+ reachable but score below threshold (soft down).
    if succeeded * 3 < total * 2:
        state = "down"
    elif score >= min_score:
        state = "ok"
    else:
        state = "degraded"

    _log.debug(
        "Quality probe: score=%.1f, median_rtt=%.1fms, success=%d/%d, state=%s",
        score,
        median_rtt,
        len(rtts),
        total,
        state,
    )

    return QualityResult(
        score=score,
        median_latency_ms=round(median_rtt, 1),
        success_ratio=round(success_ratio, 2),
        state=state,
    )


def _reset_score_state() -> None:
    """Reset EMA state. For testing only."""
    global _last_score
    with _score_lock:
        _last_score = None
