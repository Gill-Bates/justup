#!/usr/bin/env python3
#
# app/monitor/checks.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Network check implementations (ping, HTTP, TCP, certificate) with SSRF safeguards."""

from __future__ import annotations

import asyncio
import functools
import inspect
import ipaddress
import logging
import re
import socket
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import IPv4Address, IPv6Address
from urllib.parse import ParseResult, urlparse
from weakref import WeakKeyDictionary

from cryptography import x509

from app.db.sqlite.network_ports import SERVICE_NAME_MAX, SERVICE_TEXT_MAX
from app.utils.http_status import DEFAULT_HTTP_SUCCESS_CODES, is_status_code_allowed
from app.utils.ssrf import is_blocked_ip, redact_url, resolve_validated

_log = logging.getLogger(__name__)

# Configuration Constants

# ThreadPool for blocking I/O (prevents thread explosion)
_EXECUTOR = ThreadPoolExecutor(max_workers=10, thread_name_prefix="check_")

# Separate pool for system-resolver calls: getaddrinfo cannot be cancelled, so a hung resolver
# may pin at most these threads and never starves the ping/TCP/cert workers above.
_DNS_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="check_dns_")

# Overall per-check deadline = timeout_seconds * factor + margin (covers DNS, HEAD->GET fallback, redirects)
CHECK_DEADLINE_FACTOR = 3.0
CHECK_DEADLINE_MARGIN_SECONDS = 10.0

# Semaphores for limiting concurrent operations (lazy-init per event loop)
# Use WeakKeyDictionary to avoid memory leaks when event loops are destroyed
_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Semaphore]] = WeakKeyDictionary()

# Maximum concurrent ping/tcp operations
MAX_CONCURRENT_PINGS = 5
MAX_CONCURRENT_TCP = 10
MAX_CONCURRENT_TCP_PER_TARGET = 3
MAX_CONCURRENT_DNS = 8

# DNS negative cache max size (prevents unbounded memory growth)
DNS_NEG_CACHE_MAX_SIZE = 1024

# Module-level DNS negative cache
# Maps hostname -> expiration timestamp (time.monotonic())
_DNS_NEG_CACHE: dict[str, float] = {}

# Maximum error detail length (prevents log poisoning)
MAX_ERROR_DETAIL_LENGTH = 200

# Blocked hostnames; IP policy lives in app.utils.ssrf (RFC 1918 stays allowed for internal monitoring).
BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}

# Default User-Agent (deterministic, identifiable)
DEFAULT_USER_AGENT = "justUp/1.0 (Uptime Monitor; +https://github.com/Gill-Bates/justUp)"


def _get_semaphore(name: str) -> asyncio.Semaphore:
    """Get or create a loop-local semaphore (must be called in async context).

    Semaphores are bound to the current event loop to prevent undefined behavior
    when multiple loops exist (tests, uvicorn reload, workers).
    """
    loop = asyncio.get_running_loop()
    if loop not in _SEMAPHORES:
        _SEMAPHORES[loop] = {}
    loop_sems = _SEMAPHORES[loop]

    if name not in loop_sems:
        limits = {
            "ping": MAX_CONCURRENT_PINGS,
            "tcp": MAX_CONCURRENT_TCP,
            "dns": MAX_CONCURRENT_DNS,
        }
        if name not in limits:
            raise ValueError(f"Unknown semaphore: {name}")
        loop_sems[name] = asyncio.Semaphore(limits[name])
    return loop_sems[name]


def _is_ip_blocked_for_ssrf(ip: IPv4Address | IPv6Address) -> bool:
    """Check if IP is blocked for SSRF protection.

    Blocks: loopback, link-local, multicast, reserved.
    Allows: RFC 1918 private networks (10.x, 172.16.x, 192.168.x) for internal monitoring.
    """
    return is_blocked_ip(ip, allow_private=True)


def _deterministic_user_agent(target_id: int | None = None) -> str:
    """
    Return a deterministic User-Agent.

    With a target_id the UA carries it as a suffix; otherwise the default UA is returned.
    """
    if target_id is not None:
        return f"{DEFAULT_USER_AGENT} target/{target_id}"
    return DEFAULT_USER_AGENT


# Helper Functions


NETWORK_UNREACHABLE = "network unreachable"


def _sanitize_error(error: Exception | str, max_length: int = MAX_ERROR_DETAIL_LENGTH) -> str:
    """
    Normalize an error message for logging/storage.

    - Collapses all whitespace (including newlines) to single spaces
    - Truncates to max_length, ending in "..."

    It does not remove or mask any content: secrets or hostnames inside the message stay in it.
    """
    msg = str(error)
    msg = " ".join(msg.split())
    # Truncate
    if len(msg) > max_length:
        msg = msg[: max_length - 3] + "..."
    return msg


_ERRNO_LABELS = {111: "connection refused", 110: "timeout", 101: NETWORK_UNREACHABLE}


def is_retryable_detail(detail: object) -> bool:
    """True when a failed check's detail marks a transient condition worth an exponential retry."""
    text = str(detail or "").lower()
    return "timeout" in text or NETWORK_UNREACHABLE in text


def _normalize_error_type(error: Exception) -> str:
    """Return a normalized error type string."""
    # Prefer isinstance checks for reliability across locales/OS
    if isinstance(error, TimeoutError):
        return "timeout"
    # httpx is imported lazily and its exceptions often carry an empty message
    # (ReadTimeout(''), ConnectError('')), so classify them by class name, not by str(error).
    class_names = {cls.__name__ for cls in type(error).__mro__}
    if "TimeoutException" in class_names:
        return "timeout"
    if isinstance(error, ConnectionRefusedError):
        return "connection refused"
    if isinstance(error, ConnectionResetError):
        return "connection reset"
    if isinstance(error, ssl.SSLError):
        return "ssl error"
    # Check OSError errno for specific cases: ECONNREFUSED, ETIMEDOUT, etc.
    # (111 connection refused, 110 timed out, 101 network unreachable)
    if isinstance(error, OSError) and error.errno in _ERRNO_LABELS:
        return _ERRNO_LABELS[error.errno]
    # Fallback to string matching for httpx and other library errors
    error_str = str(error).lower()
    if "timeout" in error_str or "timed out" in error_str:
        return "timeout"
    if "connection refused" in error_str:
        return "connection refused"
    if (
        "name or service not known" in error_str
        or "nodename nor servname" in error_str
        or "no address associated with hostname" in error_str
        or "[errno -5]" in error_str
    ):
        return "dns error"
    if "ssl" in error_str or "certificate" in error_str:
        return "ssl error"
    if "connection reset" in error_str:
        return "connection reset"
    # Never return an empty detail: the scheduler would report it as "Unknown error".
    return _sanitize_error(error) or type(error).__name__


async def _resolve_host_via_public_dns_first_answer(
    hostname: str,
    *,
    query_timeout_seconds: float = 2.0,
) -> str | None:
    """Resolve hostname via two public DNS servers concurrently.

    Queries Quad9 and Cloudflare at the same time and returns the first
    successful A/AAAA answer (family is not guaranteed). If the first finished query
    returns no answer, we keep waiting for the others.

    Returns an IP string or None.
    """
    # Lazy import so local dev doesn't break if deps aren't installed yet.
    try:
        import dns.resolver  # type: ignore
    except ImportError:
        return None

    loop = asyncio.get_running_loop()
    sem = _get_semaphore("dns")

    # Small negative cache to prevent DNS storms for broken domains.
    # (Only caches overall failure, not per-nameserver.)
    dns_neg_ttl_seconds = 30.0
    now = time.monotonic()
    exp = _DNS_NEG_CACHE.get(hostname)
    if exp is not None and now < exp:
        return None

    def _blocking_resolve(nameserver: str, rdtype: str) -> str | None:
        resolver = dns.resolver.Resolver(configure=False)
        resolver.nameservers = [nameserver]
        # Keep it short: this function is called inside overall HTTP timeouts.
        resolver.lifetime = query_timeout_seconds
        resolver.timeout = query_timeout_seconds
        try:
            answers = resolver.resolve(hostname, rdtype)
            a = answers[0]
            return getattr(a, "address", None) or str(a)
        except Exception:  # noqa: BLE001 - any resolver failure degrades to no-answer
            return None

    # All four queries run concurrently and the first answer wins; the list order is only the submit order.
    priority: list[tuple[str, str]] = [
        ("1.1.1.1", "A"),
        ("9.9.9.9", "A"),
        ("1.1.1.1", "AAAA"),
        ("9.9.9.9", "AAAA"),
    ]

    async def _submit(nameserver: str, rdtype: str) -> str | None:
        async with sem:
            return await loop.run_in_executor(_DNS_EXECUTOR, _blocking_resolve, nameserver, rdtype)

    tasks: set[asyncio.Task[str | None]] = set()
    for ns, qtype in priority:
        tasks.add(asyncio.create_task(_submit(ns, qtype)))

    # Wait for first successful answer; if first completion is None, keep waiting.
    deadline = loop.time() + (query_timeout_seconds * 1.25)
    while tasks:
        remaining = max(0.0, deadline - loop.time())
        if remaining <= 0.0:
            break
        done, pending = await asyncio.wait(tasks, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            break
        for finished in done:
            try:
                ip = finished.result()
            except Exception:  # noqa: BLE001 - any task failure degrades to no-IP
                ip = None
            if ip:
                for p in pending:
                    p.cancel()
                _DNS_NEG_CACHE.pop(hostname, None)
                return ip
        tasks = pending

    for p in tasks:
        p.cancel()
    # Limit cache size to prevent unbounded memory growth
    if len(_DNS_NEG_CACHE) >= DNS_NEG_CACHE_MAX_SIZE:
        _DNS_NEG_CACHE.clear()
    _DNS_NEG_CACHE[hostname] = time.monotonic() + dns_neg_ttl_seconds
    return None


def _resolve_and_check_host(host: str) -> bool:
    """
    Resolve hostname and check if any resulting IP is in the blocked networks.
    Returns True if blocked.

    Security: Fails closed (returns True = blocked) if DNS resolution fails.
    This is intentional to prevent SSRF via unresolvable hostnames that might
    resolve differently in the target environment.
    """
    try:
        # Use socket.getaddrinfo to resolve (supports IPv4 and IPv6)
        infos = socket.getaddrinfo(host, None)
    except OSError:
        # Fail closed: if we can't resolve, block the request for SSRF safety
        _log.debug("DNS resolution failed for host %s, blocking for SSRF safety", host)
        return True

    for _family, _, _, _, sockaddr in infos:
        try:
            ip_str = sockaddr[0]  # IP is first element of sockaddr tuple
            ip = ipaddress.ip_address(ip_str)
            if _is_ip_blocked_for_ssrf(ip):
                return True
        except ValueError, IndexError:
            continue

    return False


def _is_host_blocked(host: str) -> bool:
    """
    Check if a host is blocked for SSRF protection.

    Blocks:
    - Loopback addresses
    - Link-local addresses
    - Known local hostnames
    - Hostnames resolving to blocked IPs

    RFC 1918 private ranges are allowed on purpose (``allow_private=True``, see app.utils.ssrf): the
    monitor checks internal systems.
    """
    host_lower = host.lower().strip()
    if host_lower in BLOCKED_HOSTNAMES:
        return True

    # Try to parse as IP address directly first
    try:
        ip = ipaddress.ip_address(host_lower)
        return _is_ip_blocked_for_ssrf(ip)
    except ValueError:
        # Not an IP address, it's a hostname.
        pass

    return bool(_resolve_and_check_host(host_lower))


async def _run_in_dns_executor(func, *args, **kwargs):
    """Run a blocking resolver call in the bounded DNS pool (the thread itself cannot be cancelled)."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_DNS_EXECUTOR, functools.partial(func, *args, **kwargs))


async def _is_host_blocked_async(host: str) -> bool:
    """Same policy as _is_host_blocked, but DNS resolution runs off the event loop."""
    return await _run_in_dns_executor(_is_host_blocked, host)


async def _validate_url(url: str) -> tuple[bool, str | None]:
    """
    Validate URL for SSRF protection.

    Returns (is_valid, error_message).
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return False, "invalid URL format"

    # Only allow http/https
    if parsed.scheme not in ("http", "https"):
        return False, f"unsupported scheme: {parsed.scheme}"

    # Must have a host
    if not parsed.hostname:
        return False, "no hostname in URL"

    if await _is_host_blocked_async(parsed.hostname):
        return False, "blocked host"

    return True, None


@dataclass(frozen=True)
class CheckResult:
    """Result of a single check operation."""

    ok: bool
    latency_ms: float | None = None
    detail: str | None = None
    value: dict[str, object] | None = None


def _with_deadline(func):
    """Bound a whole check (DNS + transport) and report an overrun as a normal timeout result.

    Cancelling cannot interrupt a blocking thread: a hung resolver or socket call keeps its
    worker until the OS call returns, so the pools (_EXECUTOR, _DNS_EXECUTOR) are the leak bound.
    """
    signature = inspect.signature(func)

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        limit = float(bound.arguments["timeout_seconds"]) * CHECK_DEADLINE_FACTOR + CHECK_DEADLINE_MARGIN_SECONDS
        try:
            async with asyncio.timeout(limit) as scope:
                return await func(*args, **kwargs)
        except TimeoutError:
            if not scope.expired():
                raise
            _log.warning("%s exceeded its %.1fs deadline", func.__name__, limit)
            return CheckResult(ok=False, detail="timeout")

    return wrapper


_ping_time_re = re.compile(r"time[=<]([0-9.]+)\s*ms", re.IGNORECASE)


async def _resolve_probe_target(host: str, *, skip_ssrf_check: bool) -> tuple[str | None, bool]:
    """Return ``(connect_host, is_hostname)``; ``connect_host`` is ``None`` when the host is blocked.

    Hostnames are resolved via public DNS, falling back to the system resolver; the chosen address is
    SSRF-checked and returned, so the connection never re-resolves the name (skipped only with ``skip_ssrf_check``).
    """
    if not skip_ssrf_check and await _is_host_blocked_async(host):
        return None, False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        resolved_ip = await _resolve_host_via_public_dns_first_answer(host)
        if resolved_ip and not skip_ssrf_check:
            try:
                if _is_ip_blocked_for_ssrf(ipaddress.ip_address(resolved_ip)):
                    return None, True
            except ValueError:
                resolved_ip = None
        if not resolved_ip and not skip_ssrf_check:
            # Never hand the bare name to the connector: it would resolve it again after the check.
            pinned = await _run_in_dns_executor(resolve_validated, host, allow_private=True)
            if pinned is None:
                return None, True
            resolved_ip = str(pinned[0])
        return (resolved_ip or host), True
    return host, False


_MAX_PROBE_ADDRESSES = 4


def _system_addresses(host: str, skip_ssrf_check: bool) -> list[str]:
    """All A/AAAA addresses of the system resolver; blocked ones are dropped unless the check is skipped."""
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except OSError, UnicodeError:
        return []
    found: list[str] = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            continue
        if (skip_ssrf_check or not _is_ip_blocked_for_ssrf(ip)) and str(ip) not in found:
            found.append(str(ip))
    return found


async def _resolve_probe_addresses(host: str, *, skip_ssrf_check: bool) -> list[str]:
    """Validated addresses to try in order (empty: blocked or unresolvable).

    The primary address of ``_resolve_probe_target`` comes first, then the other IP family,
    so a broken family does not make a dual-stack host look down.
    """
    primary, is_hostname = await _resolve_probe_target(host, skip_ssrf_check=skip_ssrf_check)
    if primary is None:
        return []
    if not is_hostname:
        return [primary]
    try:
        extra = await _run_in_dns_executor(_system_addresses, host, skip_ssrf_check)
    except Exception:  # noqa: BLE001 - fallback addresses are optional
        extra = []
    try:
        primary_v6 = ipaddress.ip_address(primary).version == 6
    except ValueError:
        return [primary]  # skip_ssrf_check without any answer: keep the name
    others = [a for a in extra if a != primary]
    other_family = [a for a in others if (":" in a) != primary_v6]
    same_family = [a for a in others if (":" in a) == primary_v6]
    return ([primary, *other_family, *same_family])[:_MAX_PROBE_ADDRESSES]


def _attempt_budget(timeout_seconds: float, count: int) -> float:
    """Per-address share of the check timeout, so all fallbacks together stay within it."""
    return max(1.0, timeout_seconds / max(1, count))


@_with_deadline
async def ping(host: str, timeout_seconds: int = 4, *, skip_ssrf_check: bool = False) -> CheckResult:
    """
    Ping a host using system ping command.

    Args:
            host: Hostname or IP to ping
            timeout_seconds: Ping timeout (-W), backed by a hard process timeout
            skip_ssrf_check: If True, skip SSRF validation (for internal/LAN targets)

    Note:
            This implementation uses Linux ping syntax (-c, -W flags).
            On non-Linux platforms, the check will fail with 'unsupported platform'.
    """
    # Platform check: ping syntax is OS-specific
    if sys.platform not in ("linux", "linux2"):
        return CheckResult(ok=False, detail="unsupported platform")

    addresses = await _resolve_probe_addresses(host, skip_ssrf_check=skip_ssrf_check)
    if not addresses:
        return CheckResult(ok=False, detail="blocked host")

    def _run_one(effective_host: str, timeout_seconds: float) -> CheckResult:
        import subprocess

        start = time.perf_counter()
        try:
            is_v6 = ":" in effective_host
            # -W bounds the probe; the process timeout is a hard backstop. "--" ends option parsing.
            cp = subprocess.run(
                (["ping", "-6"] if is_v6 else ["ping"]) + ["-c", "1", "-W", str(timeout_seconds), "--", effective_host],
                capture_output=True,
                text=True,
                timeout=timeout_seconds + 2,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return CheckResult(ok=False, latency_ms=(time.perf_counter() - start) * 1000.0, detail="timeout")
        except Exception as e:  # noqa: BLE001 - probe boundary: any failure becomes a failed CheckResult
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            return CheckResult(ok=False, latency_ms=elapsed_ms, detail=_normalize_error_type(e))

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        out = (cp.stdout or "") + "\n" + (cp.stderr or "")
        m = _ping_time_re.search(out)
        lat = float(m.group(1)) if m else elapsed_ms

        if cp.returncode == 0:
            return CheckResult(ok=True, latency_ms=lat)
        # Classify failure type
        out_lower = out.lower()
        if "unreachable" in out_lower or "host unknown" in out_lower:
            # Hard failure: network/DNS issue
            detail = "unreachable" if "unreachable" in out_lower else "host unknown"
        elif lat >= (timeout_seconds * 1000 * 0.9):
            # Timeout: uncertain state (latency near timeout)
            detail = "timeout"
        else:
            detail = _sanitize_error(out.strip())
        return CheckResult(ok=False, latency_ms=lat, detail=detail)

    def _run() -> CheckResult:
        budget = _attempt_budget(timeout_seconds, len(addresses))
        first_failure: CheckResult | None = None
        for address in addresses:
            result = _run_one(address, int(budget))
            if result.ok:
                return result
            first_failure = first_failure or result
        return first_failure  # type: ignore[return-value]

    # Use semaphore to limit concurrent pings
    sem = _get_semaphore("ping")
    loop = asyncio.get_running_loop()
    async with sem:
        return await loop.run_in_executor(_EXECUTOR, _run)


def _host_header(hostname: str | None, port: int | None, scheme: str) -> str:
    """Build the Host header value: IPv6 literals bracketed (zone id dropped), default port omitted."""
    name = hostname or ""
    if ":" in name:
        name = f"[{name.split('%', 1)[0]}]"
    default_port = 443 if scheme == "https" else 80
    return name if port is None or port == default_port else f"{name}:{port}"


def _pinned_request(
    parsed: ParseResult,
    ip: str,
    host_header: str,
    ssl_extensions: dict[str, object] | None,
    base_headers: dict[str, str],
) -> tuple[str, dict[str, object] | None, dict[str, str]]:
    """Build a request that connects to ``ip`` while Host header and TLS SNI keep the original name."""
    if _is_ip_blocked_for_ssrf(ipaddress.ip_address(ip)):
        raise ValueError("blocked address")
    ip_for_netloc = f"[{ip}]" if ":" in ip else ip
    hostport = ip_for_netloc if not parsed.port else f"{ip_for_netloc}:{parsed.port}"
    userinfo = ""
    if parsed.username:
        userinfo = parsed.username
        if parsed.password:
            userinfo += f":{parsed.password}"
        userinfo += "@"
    url = parsed._replace(netloc=f"{userinfo}{hostport}").geturl()
    return url, ssl_extensions, {**base_headers, "Host": host_header}


async def _fetch_headers(client, method: str, url: str, extensions, headers):
    """Return status and headers without reading the body; the connection is closed on return."""
    async with client.stream(method, url, extensions=extensions, headers=headers) as response:
        return response


@_with_deadline
async def http_head(
    url: str,
    timeout_seconds: float = 5.0,
    basic_auth: tuple[str, str] | None = None,
    target_id: int | None = None,
    *,
    prefer_head: bool = True,
    success_status_codes: str | None = None,
    ignore_cert_errors: bool = False,
    skip_ssrf_check: bool = False,
) -> CheckResult:
    """
    HTTP availability check with optional BasicAuth.

    Args:
            url: URL to check
            timeout_seconds: Request timeout
            basic_auth: Optional (username, password) tuple
            prefer_head: If True, use HEAD request first (doesn't affect visitor counters).
                         If False, use GET directly. HEAD failures fallback to GET regardless.
            skip_ssrf_check: If True, skip SSRF validation

    Note:
            Authorization credentials are NOT forwarded across redirects for security.
            This is intentional SSRF/credential-leak protection.

            This availability check does not follow redirects. Redirect targets are
            validated for SSRF protection, but the request stops at the first 3xx.

            success_status_codes configures which HTTP status codes count as OK.
            Default is 200-399 (2xx + 3xx, including 302 redirects).
    """
    # SSRF protection
    if not skip_ssrf_check:
        is_valid, error = await _validate_url(url)
        if not is_valid:
            return CheckResult(ok=False, detail=error)

    # Lazy import: httpx is only needed if this check is enabled.
    import httpx

    parsed = urlparse(url)
    hostname = parsed.hostname
    port = parsed.port
    scheme = parsed.scheme

    host_header = _host_header(hostname, port, scheme)
    ssl_extensions: dict[str, object] | None = {"sni_hostname": hostname} if scheme == "https" else None

    # Every candidate is a literal IP that passed the SSRF check; the name is never re-resolved by the client.
    candidate_ips: list[str] = []
    if hostname:
        # Prefer our own parallel DNS lookup (Quad9 + Cloudflare): independent of the container resolver.
        try:
            ipaddress.ip_address(hostname)
            hostname_is_literal = True  # a literal needs no DNS query (and must not be sent to public resolvers)
        except ValueError:
            hostname_is_literal = False
        public_ip = None if hostname_is_literal else await _resolve_host_via_public_dns_first_answer(hostname)
        if public_ip:
            try:
                if not skip_ssrf_check and _is_ip_blocked_for_ssrf(ipaddress.ip_address(public_ip)):
                    return CheckResult(ok=False, detail="blocked host")
                candidate_ips.append(public_ip)
            except ValueError:
                pass
        if not skip_ssrf_check:
            system_ips = await _run_in_dns_executor(resolve_validated, hostname, allow_private=True)
            if system_ips is None:
                return CheckResult(ok=False, detail="blocked host")
            candidate_ips.extend(str(ip) for ip in system_ips if str(ip) not in candidate_ips)

    auth = httpx.BasicAuth(*basic_auth) if basic_auth else None
    base_headers = {"User-Agent": _deterministic_user_agent(target_id)}

    start = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            follow_redirects=False,  # Manual redirect handling for SSRF protection
            timeout=timeout_seconds,
            auth=auth,
            verify=not bool(ignore_cert_errors),
        ) as client:
            # Pinned IPs first; the original URL is a fallback only when the SSRF check is skipped.
            try_urls: list[tuple[str, dict[str, object] | None, dict[str, str]]] = []
            for candidate in candidate_ips:
                try:
                    try_urls.append(_pinned_request(parsed, candidate, host_header, ssl_extensions, base_headers))
                except ValueError:
                    _log.warning("HTTP check: dropped blocked address for %s", redact_url(url))
            if skip_ssrf_check:
                try_urls.append((url, None, base_headers))
            if not try_urls:
                return CheckResult(ok=False, detail="blocked host")

            last_exc: Exception | None = None
            resp = None
            for attempt, (try_url, ext, hdrs) in enumerate(try_urls):
                try:
                    current_url = try_url
                    current_ext = ext
                    current_headers = hdrs

                    while True:
                        # Use HEAD if preferred (avoids affecting visitor counters)
                        # Fallback to GET if HEAD returns 4xx/5xx (some servers don't support HEAD)
                        if prefer_head:
                            resp = await _fetch_headers(client, "HEAD", current_url, current_ext, current_headers)
                            if resp.status_code >= 400:
                                resp = await _fetch_headers(client, "GET", current_url, current_ext, current_headers)
                        else:
                            resp = await _fetch_headers(client, "GET", current_url, current_ext, current_headers)

                        # Redirects: validate target for SSRF, but do not follow.
                        if resp.status_code in (301, 302, 303, 307, 308):
                            location = resp.headers.get("location")
                            if location:
                                # Resolve relative URLs
                                if not location.startswith(("http://", "https://")):
                                    from urllib.parse import urljoin

                                    location = urljoin(current_url, location)
                                # SSRF check on redirect target
                                if not skip_ssrf_check:
                                    is_valid, error = await _validate_url(location)
                                    if not is_valid:
                                        _log.warning(
                                            "HTTP check: redirect to blocked URL: %s -> %s (%s)",
                                            redact_url(url),
                                            redact_url(location),
                                            error,
                                        )
                                        return CheckResult(
                                            ok=False,
                                            latency_ms=(time.perf_counter() - start) * 1000.0,
                                            detail=f"redirect blocked: {error}",
                                        )
                            break  # stop at first redirect

                        break  # Not a redirect, we're done
                    # A failure status on one pinned IP tries the next one, since public DNS may route elsewhere.
                    if attempt < len(try_urls) - 1 and resp.status_code >= 400:
                        continue
                    break
                except Exception as e:  # noqa: BLE001 - retry next candidate URL; last error re-raised if all fail
                    last_exc = e
                    continue
            if resp is None and last_exc is not None:
                raise last_exc
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        success_spec = success_status_codes or DEFAULT_HTTP_SUCCESS_CODES
        try:
            ok = is_status_code_allowed(resp.status_code, success_spec)
        except ValueError:
            # Defensive: if a misconfigured spec slips through (manual DB edits),
            # fall back to the default instead of flapping the target to DOWN.
            _log.warning("HTTP check: invalid success_status_codes=%r, using default", success_spec)
            success_spec = DEFAULT_HTTP_SUCCESS_CODES
            ok = is_status_code_allowed(resp.status_code, success_spec)
        value: dict[str, object] = {"status": resp.status_code}
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("location")
            if location:
                value["redirect_to"] = location
        if not ok:
            # Use info for client errors (4xx), warning for server errors (5xx)
            if 400 <= resp.status_code < 500:
                _log.info("HTTP check failed: url=%s status=%d", redact_url(url), resp.status_code)
            else:
                _log.warning("HTTP check failed: url=%s status=%d", redact_url(url), resp.status_code)
            detail = f"HTTP {resp.status_code}"
            return CheckResult(ok=False, latency_ms=elapsed_ms, detail=detail, value=value)
        return CheckResult(ok=True, latency_ms=elapsed_ms, value=value)
    except Exception as e:  # noqa: BLE001 - probe boundary: any failure becomes a failed CheckResult
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        error_detail = _normalize_error_type(e)
        _log.warning("HTTP check failed: url=%s error=%s (%s)", redact_url(url), error_detail, type(e).__name__)
        return CheckResult(ok=False, latency_ms=elapsed_ms, detail=error_detail)


_X509_V_ERR_CERT_HAS_EXPIRED = 10


@_with_deadline
async def cert_expiration(
    host: str,
    port: int = 443,
    timeout_seconds: float = 5.0,
    *,
    ignore_cert_errors: bool = False,
    skip_ssrf_check: bool = False,
) -> CheckResult:
    """
    Check SSL certificate expiration.

    Args:
            host: Hostname to check
            port: SSL port (default 443)
            timeout_seconds: Connection timeout
            skip_ssrf_check: If True, skip SSRF validation
    """
    connect_host, _ = await _resolve_probe_target(host, skip_ssrf_check=skip_ssrf_check)
    if connect_host is None:
        return CheckResult(ok=False, detail="blocked host")
    # A DNS target is verified against its name, an IP target against its IP SAN; never against connect_host.
    server_hostname = host

    def _fetch(verify: bool, timeout: float) -> bytes | None:
        ctx = ssl.create_default_context()
        if not verify:
            # Disable TLS verification to still retrieve the certificate (internal/test systems).
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        with (
            socket.create_connection((connect_host, port), timeout=timeout) as sock,
            ctx.wrap_socket(sock, server_hostname=server_hostname) as ssock,
        ):
            # Ensure SSL handshake respects timeout
            ssock.settimeout(timeout)
            # DER form works for CERT_NONE too; the dict form is empty there.
            return ssock.getpeercert(binary_form=True)

    def _run() -> CheckResult:
        # The retry's timeout is capped to the budget left after the first attempt.
        deadline = time.monotonic() + timeout_seconds
        retried = False
        try:
            try:
                der = _fetch(not ignore_cert_errors, timeout_seconds)
            except ssl.SSLCertVerificationError as e:
                if e.verify_code != _X509_V_ERR_CERT_HAS_EXPIRED:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return CheckResult(ok=False, detail="timeout")
                # An expired certificate must still report its (negative) remaining time.
                retried = True
                der = _fetch(False, remaining)
        except OSError as e:
            return CheckResult(ok=False, detail=_normalize_error_type(e))
        except ValueError:
            # wrap_socket rejects a server_hostname it cannot use for hostname verification.
            return CheckResult(ok=False, detail="hostname required for certificate verification")

        if not der:
            return CheckResult(ok=False, detail="no certificate presented")
        try:
            exp = x509.load_der_x509_certificate(der).not_valid_after_utc
        except ValueError:
            return CheckResult(ok=False, detail="cert parse error")
        remaining_days = (exp - datetime.now(tz=UTC)).total_seconds() / 86400.0
        if retried and remaining_days > 0:
            # The unverified retry may only confirm the expiry; any other certificate is untrusted.
            return CheckResult(ok=False, detail="certificate changed between attempts")
        return CheckResult(ok=True, value={"expires_at": exp.isoformat(), "remaining_days": remaining_days})

    # Use TCP semaphore (cert check is a TCP connection)
    sem = _get_semaphore("tcp")
    loop = asyncio.get_running_loop()
    async with sem:
        return await loop.run_in_executor(_EXECUTOR, _run)


class ProbeHostResolution:
    """Resolve and SSRF-check one host once; all port checks of a cycle share the pinned address.

    The lookup runs as one shielded task, so a port whose deadline expires does not cancel it for the others.
    """

    def __init__(self, host: str, *, skip_ssrf_check: bool = False) -> None:
        self._host = host
        self._skip_ssrf_check = skip_ssrf_check
        self._task: asyncio.Future[list[str]] | None = None

    async def addresses(self) -> list[str]:
        """Validated addresses in connect order; empty when the host is blocked or cannot be resolved."""
        if self._task is None:
            self._task = asyncio.ensure_future(
                _resolve_probe_addresses(self._host, skip_ssrf_check=self._skip_ssrf_check)
            )
        return await asyncio.shield(self._task)

    async def connect_host(self) -> str | None:
        """First validated address, or ``None`` when the host is blocked or cannot be resolved."""
        addresses = await self.addresses()
        return addresses[0] if addresses else None

    def close(self) -> None:
        """Cancel a lookup that is still running (a hung resolver after the cycle ended)."""
        if self._task is not None and not self._task.done():
            self._task.cancel()


@_with_deadline
async def tcp_connect(
    host: str,
    port: int,
    timeout_seconds: float = 5.0,
    *,
    skip_ssrf_check: bool = False,
    resolution: ProbeHostResolution | None = None,
) -> CheckResult:
    """
    Check if a TCP port is open and measure connection time.

    Args:
            host: Hostname or IP to check
            port: TCP port
            timeout_seconds: Connection timeout
            skip_ssrf_check: If True, skip SSRF validation
            resolution: Shared, already validated resolution of ``host``; resolved here when omitted
    """
    if resolution is not None:
        addresses = await resolution.addresses()
    else:
        addresses = await _resolve_probe_addresses(host, skip_ssrf_check=skip_ssrf_check)
    if not addresses:
        return CheckResult(ok=False, detail="blocked host")

    def _run() -> CheckResult:
        start = time.perf_counter()
        budget = _attempt_budget(timeout_seconds, len(addresses))
        first_error: OSError | None = None
        for address in addresses:
            try:
                with socket.create_connection((address, port), timeout=min(budget, timeout_seconds)):
                    pass
                return CheckResult(ok=True, latency_ms=(time.perf_counter() - start) * 1000.0)
            except OSError as e:
                first_error = first_error or e
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return CheckResult(ok=False, latency_ms=elapsed_ms, detail=_normalize_error_type(first_error))

    # Use semaphore to limit concurrent TCP connections
    sem = _get_semaphore("tcp")
    loop = asyncio.get_running_loop()
    async with sem:
        return await loop.run_in_executor(_EXECUTOR, _run)


async def tcp_connect_ports(
    host: str,
    ports: list[int],
    *,
    start_delays: list[float] | None = None,
    skip_ssrf_check: bool = False,
) -> list[CheckResult]:
    """Check several TCP ports of one host: one validated resolution, at most ``MAX_CONCURRENT_TCP_PER_TARGET`` at once.

    Results keep the order of ``ports``; each port is measured and bounded by its own deadline.
    ``start_delays`` staggers the connection starts (jitter) and is aligned with ``ports``.
    """
    resolution = ProbeHostResolution(host, skip_ssrf_check=skip_ssrf_check)
    gate = asyncio.Semaphore(MAX_CONCURRENT_TCP_PER_TARGET)
    delays = start_delays or [0.0] * len(ports)

    async def one(port: int, delay: float) -> CheckResult:
        if delay > 0:
            await asyncio.sleep(delay)
        async with gate:
            return await tcp_connect(host, port, skip_ssrf_check=skip_ssrf_check, resolution=resolution)

    try:
        outcomes = await asyncio.gather(
            *(one(p, d) for p, d in zip(ports, delays, strict=True)), return_exceptions=True
        )
    finally:
        resolution.close()
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    return outcomes  # type: ignore[return-value]


# Connectivity Check - Verify Application's Own Internet Connection

# Reference hosts that are considered "always available"
# We check multiple to avoid false positives if one is temporarily down
CONNECTIVITY_REFERENCE_HOSTS = [
    ("8.8.8.8", 53),  # Google Public DNS
    ("1.1.1.1", 53),  # Cloudflare DNS
    ("9.9.9.9", 53),  # Quad9 DNS
    ("208.67.222.222", 53),  # OpenDNS
]

# Minimum number of reference hosts that must be reachable
CONNECTIVITY_MIN_REACHABLE = 2

# Cache duration for connectivity status (seconds)
CONNECTIVITY_CACHE_SECONDS = 30


class ConnectivityStatus:
    """Tracks application's own internet connectivity status."""

    def __init__(self):
        self._last_check: float | None = None
        self._last_result: bool = True
        self._reachable_count: int = 0
        self._lock = asyncio.Lock()

    async def check(self, timeout_seconds: float = 2.0) -> bool:
        """
        Check if the application has internet connectivity.

        Returns True if at least CONNECTIVITY_MIN_REACHABLE reference hosts
        are reachable. Uses caching to avoid excessive checks.
        """
        async with self._lock:
            now = time.monotonic()

            # Use cached result if recent enough
            if self._last_check is not None and now - self._last_check < CONNECTIVITY_CACHE_SECONDS:
                return self._last_result

            # Check reference hosts in parallel
            results = await asyncio.gather(
                *[self._check_host(host, port, timeout_seconds) for host, port in CONNECTIVITY_REFERENCE_HOSTS],
                return_exceptions=True,
            )

            self._reachable_count = sum(1 for r in results if r is True)
            self._last_result = self._reachable_count >= CONNECTIVITY_MIN_REACHABLE
            self._last_check = now

            return self._last_result

    @staticmethod
    async def _check_host(host: str, port: int, timeout: float) -> bool:
        """Check if a single reference host is reachable."""

        def _run() -> bool:
            try:
                with socket.create_connection((host, port), timeout=timeout):
                    return True
            except OSError:
                return False

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_EXECUTOR, _run)

    @property
    def reachable_count(self) -> int:
        """Number of reference hosts that were reachable in last check."""
        return self._reachable_count

    @property
    def is_connected(self) -> bool:
        """Last known connectivity status (may be stale)."""
        return self._last_result


# Global connectivity status tracker
_connectivity = ConnectivityStatus()


async def check_connectivity(timeout_seconds: float = 2.0) -> CheckResult:
    """
    Check if the application has internet connectivity.

    This should be called before marking any target as "down" to distinguish
    between actual target failures and the application's own connectivity issues.

    Returns:
            CheckResult with ok=True if internet is available, ok=False otherwise.
            The 'value' field contains details about reachable reference hosts.
    """
    is_connected = await _connectivity.check(timeout_seconds)
    return CheckResult(
        ok=is_connected,
        detail=None if is_connected else "Application connectivity issue detected",
        value={
            "reachable_hosts": _connectivity.reachable_count,
            "required_hosts": CONNECTIVITY_MIN_REACHABLE,
            "total_hosts": len(CONNECTIVITY_REFERENCE_HOSTS),
        },
    )


# Network port checks (UDP via the Nmap worker) and service identity

# Port status is the transport dimension; service identity is a separate one (see assess_service_identity).
PORT_UP = "up"
PORT_DOWN = "down"
PORT_UNKNOWN = "unknown"
SERVICE_IDENTIFIED = "identified"
SERVICE_UNKNOWN = "unknown"
SERVICE_CHANGED = "changed"

# Only these Nmap states are unambiguous. filtered, open|filtered, closed|filtered, unfiltered and
# anything unexpected stay UNKNOWN: they never raise a downtime and open|filtered is never UP.
_UDP_STATE_STATUS = {"open": PORT_UP, "closed": PORT_DOWN}
UDP_SCAN_TIMEOUT_SECONDS = 60.0


def udp_state_status(state: str | None) -> str:
    """Map an Nmap UDP port state to the internal port status."""
    return _UDP_STATE_STATUS.get(state or "", PORT_UNKNOWN)


@dataclass(frozen=True)
class PortCheck:
    """Outcome of one protocol + port check; ``raw_state`` is the Nmap state, recorded unchanged."""

    protocol: str
    port: int
    status: str
    raw_state: str | None = None
    detail: str | None = None
    latency_ms: float | None = None


async def udp_scan_ports(
    host: str,
    ports: list[int],
    *,
    timeout_seconds: float = UDP_SCAN_TIMEOUT_SECONDS,
    scan=None,
) -> dict[int, PortCheck]:
    """Scan exactly the configured UDP ports (no service detection) and map each to a status.

    A failing scan engine (worker down, missing privileges, crash, invalid result, timeout) says nothing
    about the target, so every port becomes UNKNOWN with the error code; it never becomes DOWN. A port
    missing from the result is UNKNOWN too.
    """
    if scan is None:
        from app.services.nmap_client import request_scan as scan

    def unknown_all(detail: str) -> dict[int, PortCheck]:
        return {p: PortCheck("udp", p, PORT_UNKNOWN, None, detail) for p in ports}

    try:
        result = await scan(host, udp_ports=list(ports), timeout=timeout_seconds, detect_services=False)
    except Exception as exc:  # noqa: BLE001 - any scan-engine failure is UNKNOWN, never a target outage
        code = getattr(getattr(exc, "error", None), "code", None) or type(exc).__name__
        _log.warning("UDP scan engine failure for %s: %s", host, code)
        return unknown_all(f"scan {code}")
    observed = {(p.protocol, p.port): p for h in result.hosts for p in h.ports}
    checks: dict[int, PortCheck] = {}
    for port in ports:
        found = observed.get(("udp", port))
        if found is None or not result.complete:
            checks[port] = PortCheck("udp", port, PORT_UNKNOWN, found.state if found else None, "no result")
        else:
            checks[port] = PortCheck("udp", port, udp_state_status(found.state), found.state, found.reason)
    return checks


@dataclass(frozen=True)
class IdentityAssessment:
    """Result of comparing a fresh service detection with the stored base identity."""

    identity: str | None  # None: nothing to judge, keep the stored value
    detail: str | None = None
    adopt: bool = False  # store the observed service as the new base
    version: str | None = None
    version_changed: bool = False


def assess_service_identity(stored: dict | None, service) -> IdentityAssessment:
    """Compare an explicit service re-detection with the stored identity.

    A changed version string (an update) is only a diagnostic note. A different service name or product
    is SERVICE_CHANGED. Neither ever affects the port status: identity is not availability.
    """
    # Stored values are truncated on write, so compare the observed ones truncated alike.
    name = (getattr(service, "name", None) or "")[:SERVICE_NAME_MAX].strip()
    if service is None or getattr(service, "method", None) != "probed" or not name:
        return IdentityAssessment(None)
    product = (getattr(service, "product", None) or "")[:SERVICE_TEXT_MAX].strip()
    version = (getattr(service, "version", None) or "")[:SERVICE_TEXT_MAX].strip()
    old_name = ((stored or {}).get("service_name") or "").strip()
    if not old_name or (stored or {}).get("service_identity") != SERVICE_IDENTIFIED:
        return IdentityAssessment(SERVICE_IDENTIFIED, None, adopt=True, version=version)
    old_product = ((stored or {}).get("service_product") or "").strip()
    old_version = ((stored or {}).get("service_version") or "").strip()
    if name.lower() != old_name.lower() or product.lower() != old_product.lower():
        return IdentityAssessment(
            SERVICE_CHANGED, f"service identity changed: {old_product or old_name} -> {product or name}"
        )
    if version != old_version:
        return IdentityAssessment(
            SERVICE_IDENTIFIED,
            f"version changed: {old_version or '-'} -> {version or '-'}",
            version=version,
            version_changed=True,
        )
    return IdentityAssessment(SERVICE_IDENTIFIED)
