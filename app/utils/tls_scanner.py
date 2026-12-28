#!/usr/bin/env python3
#
# app/utils/tls_scanner.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""TLS scan execution and normalization (SSLyze adapter).

Responsibilities, kept apart on purpose:
  * target validation  -> tls_target.py
  * execution          -> ``scan_tls`` / ``scan_tls_async`` (bounded pool, deadline)
  * normalization      -> ``normalize_scan_result`` (the only code reading SSLyze objects)
  * result model       -> tls_model.py

A scan never returns "nothing": every failure becomes a FAILED result and every
check that could not be evaluated is UNKNOWN, so a failure cannot be mistaken
for a clean bill of health.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import threading
import time
import warnings
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import UTC, datetime
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed448, ed25519, rsa
from cryptography.x509.oid import ExtensionOID
from sslyze import (
    ScanCommand,
    Scanner,
    ServerNetworkConfiguration,
    ServerNetworkLocation,
    ServerScanRequest,
)
from sslyze.plugins.robot.implementation import RobotScanResultEnum
from sslyze.scanner.scan_command_attempt import ScanCommandAttemptStatusEnum
from sslyze.tls_config_checker.tls_config_checker import (
    SCAN_COMMANDS_NEEDED_BY_TLS_CONFIG_CHECKER,
    ServerNotCompliantWithTlsConfiguration,
    ServerScanResultIncomplete,
    TlsConfiguration,
    TlsConfigurationEnum,
    check_server_against_tls_configuration,
)

from .ssrf import redact_url
from .tls_model import (
    LEGACY_PROTOCOL_NAMES,
    CertificateInfo,
    Check,
    ProtocolResult,
    ScanStatus,
    TlsScanResult,
    Verdict,
)
from .tls_target import TlsTargetError, resolve_target

_log = logging.getLogger(__name__)

# Bundled trust-store certificates with legacy serials trigger a cryptography warning we cannot act on.
# A process-wide filter: catch_warnings() is not thread-safe and the warning fires in SSLyze threads.
warnings.filterwarnings("ignore", message=r"Parsed a .*serial number")

# (label, SSLyze command, legacy). SSL 2.0/3.0 and TLS 1.0/1.1 are deprecated (RFC 8996).
# The result attribute of a command is its ``value``.
_PROTOCOLS = (
    (LEGACY_PROTOCOL_NAMES[0], ScanCommand.SSL_2_0_CIPHER_SUITES, True),
    (LEGACY_PROTOCOL_NAMES[1], ScanCommand.SSL_3_0_CIPHER_SUITES, True),
    (LEGACY_PROTOCOL_NAMES[2], ScanCommand.TLS_1_0_CIPHER_SUITES, True),
    (LEGACY_PROTOCOL_NAMES[3], ScanCommand.TLS_1_1_CIPHER_SUITES, True),
    ("TLS 1.2", ScanCommand.TLS_1_2_CIPHER_SUITES, False),
    ("TLS 1.3", ScanCommand.TLS_1_3_CIPHER_SUITES, False),
)
_SCAN_COMMANDS = frozenset(
    {
        ScanCommand.CERTIFICATE_INFO,
        ScanCommand.SESSION_RESUMPTION,
        ScanCommand.TLS_1_3_EARLY_DATA,
        ScanCommand.TLS_FALLBACK_SCSV,
        ScanCommand.HTTP_HEADERS,
        ScanCommand.SUPPORTED_GROUPS,
        ScanCommand.ENCRYPTED_CLIENT_HELLO,
        ScanCommand.TLS_EXTENDED_MASTER_SECRET,
        ScanCommand.HEARTBLEED,
        ScanCommand.OPENSSL_CCS_INJECTION,
        ScanCommand.ROBOT,
        ScanCommand.SESSION_RENEGOTIATION,
        ScanCommand.TLS_COMPRESSION,
    }
    | {command for _label, command, _legacy in _PROTOCOLS}
)
_WEAK_HASHES = frozenset({"sha1", "md5", "md2", "md4"})
_MIN_RSA_BITS = 2048
_MIN_EC_BITS = 224

# Bounded parallelism: at most this many scans run (and queue) at once.
MAX_CONCURRENT_SCANS = 2
# Admission limit for running plus queued scans; further requests fail fast as "busy" instead of piling up.
MAX_PENDING_SCANS = 8
_admission = threading.BoundedSemaphore(MAX_PENDING_SCANS)
DEFAULT_DEADLINE_SECONDS = 120.0
_pool_lock = threading.Lock()
_pool: ThreadPoolExecutor | None = None


def _executor() -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_SCANS, thread_name_prefix="tls-scan")
        return _pool


def shutdown_tls_scanner() -> None:
    """Release the worker pool (application shutdown). Queued scans are cancelled."""
    global _pool
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


def _completed_result(attempt: Any) -> Any:
    """Result of a COMPLETED scan attempt; None for error, not-scheduled or missing attempts."""
    if attempt is None or getattr(attempt, "status", None) != ScanCommandAttemptStatusEnum.COMPLETED:
        return None
    return getattr(attempt, "result", None)


def _failed_result(host: str, port: int, error: str, ip: str | None = None) -> TlsScanResult:
    return TlsScanResult(host=host, port=port, status=ScanStatus.FAILED, error=error, ip_address=ip)


def _key_info(public_key: Any) -> tuple[str, int | None, Check]:
    if isinstance(public_key, rsa.RSAPublicKey):
        size = public_key.key_size
        return "RSA", size, Check.from_flag(size < _MIN_RSA_BITS, f"RSA {size}-bit")
    if isinstance(public_key, ec.EllipticCurvePublicKey):
        size = public_key.key_size
        return "EC", size, Check.from_flag(size < _MIN_EC_BITS, f"{public_key.curve.name}")
    if isinstance(public_key, dsa.DSAPublicKey):
        return "DSA", public_key.key_size, Check(Verdict.INSECURE, "DSA is deprecated")
    if isinstance(public_key, ed25519.Ed25519PublicKey):
        return "Ed25519", 256, Check(Verdict.SECURE)
    if isinstance(public_key, ed448.Ed448PublicKey):
        return "Ed448", 456, Check(Verdict.SECURE)
    return (
        type(public_key).__name__.removesuffix("PublicKey") or "unknown",
        None,
        Check.unknown("unrecognized key type"),
    )


def _san_entries(cert: x509.Certificate) -> tuple[str, ...]:
    try:
        ext = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME)
    except x509.ExtensionNotFound, ValueError:
        return ()
    return tuple(str(v) for v in ext.value.get_values_for_type(x509.DNSName)) + tuple(
        str(v) for v in ext.value.get_values_for_type(x509.IPAddress)
    )


def _hostname_matches(cert: x509.Certificate, host: str) -> bool:
    """RFC 6125 subset: SAN only (no CN fallback), single left-most wildcard label, IP SANs for IP targets."""
    try:
        san = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME).value
    except x509.ExtensionNotFound, ValueError:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return ip in san.get_values_for_type(x509.IPAddress)
    host = host.lower().rstrip(".")
    for pattern in (p.lower().rstrip(".") for p in san.get_values_for_type(x509.DNSName)):
        if pattern == host:
            return True
        if pattern.startswith("*.") and "." in host:
            label, _, rest = host.partition(".")
            if label and rest == pattern[2:]:
                return True
    return False


def _normalize_certificate(attempt: Any, host: str, now: datetime) -> tuple[tuple[CertificateInfo, ...], Check, int]:
    """Return (certificate info, outcome of the certificate command, count of unevaluable deployments)."""
    res = _completed_result(attempt)
    if res is None:
        return (), Check.unknown("certificate scan failed or did not run"), 0
    deployments = getattr(res, "certificate_deployments", None)
    if not deployments:
        return (), Check.unknown("server presented no certificate"), 0

    certificates = []
    unparsed = 0
    for deployment in deployments:
        chain = getattr(deployment, "received_certificate_chain", None)
        if not chain:
            unparsed += 1
            continue
        leaf = chain[0]
        try:
            valid_from, valid_until = leaf.not_valid_before_utc, leaf.not_valid_after_utc
            hash_alg = leaf.signature_hash_algorithm
            sig_name = hash_alg.name if hash_alg is not None else leaf.signature_algorithm_oid.dotted_string
            key_type, key_size, key_check = _key_info(leaf.public_key())
            subject, issuer = leaf.subject.rfc4514_string(), leaf.issuer.rfc4514_string()
        except (ValueError, TypeError, AttributeError) as exc:
            _log.warning("Certificate could not be parsed: %s", type(exc).__name__)
            unparsed += 1
            continue

        days = (valid_until - now).days
        verified = getattr(deployment, "verified_certificate_chain", None)
        trust = (
            Check(Verdict.SECURE, "chain validates against a trust store")
            if verified
            else Check(Verdict.INSECURE, "chain does not validate against any trust store")
        )
        expiry = Check.from_flag(valid_until <= now or valid_from > now, f"{days} days remaining")
        signature = Check.from_flag(sig_name.lower() in _WEAK_HASHES, sig_name)
        order_ok = getattr(deployment, "received_chain_has_valid_order", None)
        certificates.append(
            CertificateInfo(
                subject=subject,
                issuer=issuer,
                valid_from=valid_from,
                valid_until=valid_until,
                days_remaining=days,
                signature_algorithm=sig_name,
                key_type=key_type,
                key_size=key_size,
                san=_san_entries(leaf),
                chain_length=len(chain),
                trust=trust,
                expiry=expiry,
                signature=signature,
                key_strength=key_check,
                hostname_match=Check.from_flag(not _hostname_matches(leaf, host)),
                chain_order=Check.unknown() if order_ok is None else Check.from_flag(not order_ok),
            )
        )

    if not certificates:
        return (), Check.unknown("certificate deployments could not be parsed"), unparsed
    if unparsed:
        return (
            tuple(certificates),
            Check.unknown(f"{unparsed} certificate deployment(s) could not be evaluated"),
            unparsed,
        )
    return tuple(certificates), Check(Verdict.SECURE), 0


def _normalize_protocol(label: str, legacy: bool, attempt: Any) -> ProtocolResult:
    res = _completed_result(attempt)
    if res is None:
        return ProtocolResult(label, legacy, None)
    names = tuple(str(s.cipher_suite.name) for s in res.accepted_cipher_suites)
    return ProtocolResult(label, legacy, bool(names), names)


def _flag_check(attempt: Any, attr: str, *, insecure_when: bool) -> Check:
    res = _completed_result(attempt)
    value = None if res is None else getattr(res, attr, None)
    if value is None:
        return Check.unknown("scan command failed or did not run")
    return Check.from_flag(bool(value) is insecure_when)


def _robot_check(attempt: Any) -> Check:
    res = _completed_result(attempt)
    value = None if res is None else getattr(res, "robot_result", None)
    if value in (RobotScanResultEnum.VULNERABLE_WEAK_ORACLE, RobotScanResultEnum.VULNERABLE_STRONG_ORACLE):
        return Check(Verdict.INSECURE, str(value.value))
    if value in (RobotScanResultEnum.NOT_VULNERABLE_NO_ORACLE, RobotScanResultEnum.NOT_VULNERABLE_RSA_NOT_SUPPORTED):
        return Check(Verdict.SECURE, str(value.value))
    return Check.unknown("ROBOT result inconclusive" if value is not None else "scan command failed or did not run")


def _mozilla_profile_check(server_result: Any) -> Check:
    scan = getattr(server_result, "scan_result", None)
    if scan is None:
        return Check.unknown("scan result missing")
    for command in sorted(SCAN_COMMANDS_NEEDED_BY_TLS_CONFIG_CHECKER, key=lambda item: item.value):
        if _completed_result(getattr(scan, command.value, None)) is None:
            return Check.unknown(f"{command.value} result unavailable")
    certificate_result = _completed_result(getattr(scan, ScanCommand.CERTIFICATE_INFO.value, None))
    deployments = getattr(certificate_result, "certificate_deployments", None)
    if not deployments or any(
        not getattr(deployment, "received_certificate_chain", None) for deployment in deployments
    ):
        return Check.unknown("certificate deployment chain unavailable")
    try:
        profile = TlsConfiguration.get(TlsConfigurationEnum.INTERMEDIATE)
        check_server_against_tls_configuration(server_result, profile)
    except ServerNotCompliantWithTlsConfiguration as exc:
        detail = "; ".join(f"{key}: {value}" for key, value in sorted(exc.issues.items()))
        return Check(Verdict.INSECURE, detail or "not compliant")
    except ServerScanResultIncomplete as exc:
        return Check.unknown(str(exc))
    return Check(Verdict.SECURE, "compliant with Mozilla Intermediate")


def _optional_bool(attempt: Any, attr: str) -> bool | None:
    res = _completed_result(attempt)
    return None if res is None else getattr(res, attr, None)


def _session_resumption_summary(attempt: Any) -> str | None:
    res = _completed_result(attempt)
    if res is None:
        return None
    if getattr(res.session_id_resumption_result, "value", None) == "SERVER_IS_TLS_1_3_ONLY":
        return "TLS 1.3 only; session ID and ticket resumption not applicable"
    return (
        f"Session IDs: {res.session_id_successful_resumptions_count}/"
        f"{res.session_id_attempted_resumptions_count}; TLS tickets: "
        f"{res.tls_ticket_successful_resumptions_count}/{res.tls_ticket_attempted_resumptions_count}"
    )


def _elliptic_curves_summary(attempt: Any) -> str | None:
    res = _completed_result(attempt)
    if res is None:
        return None
    if not res.supports_elliptic_curve_key_exchange:
        return "ECDH key exchange not supported"
    return (
        ", ".join(group.value for group in (res.supported_elliptic_curve_groups or ()))
        or "No supported curves returned"
    )


def _http_headers_summary(attempt: Any) -> str | None:
    res = _completed_result(attempt)
    if res is None:
        return None
    if res.http_error_trace:
        return "No valid HTTP response"
    header = res.strict_transport_security_header
    if header is None:
        return "HSTS header not present"
    directives = [f"max-age={header.max_age}" if header.max_age is not None else "max-age missing"]
    if header.include_subdomains:
        directives.append("includeSubDomains")
    if header.preload:
        directives.append("preload")
    return "; ".join(directives)


def normalize_scan_result(server_result: Any, host: str, port: int, ip: str | None, now: datetime) -> TlsScanResult:
    """Convert an SSLyze ServerScanResult into the justUp model (the only place that reads SSLyze objects)."""
    scan = getattr(server_result, "scan_result", None)
    if scan is None:
        return _failed_result(host, port, "server could not be reached", ip)

    certificates, cert_check, unparsed = _normalize_certificate(getattr(scan, "certificate_info", None), host, now)
    protocols = tuple(
        _normalize_protocol(lbl, legacy, getattr(scan, command.value, None)) for lbl, command, legacy in _PROTOCOLS
    )
    errors: dict[str, str] = {}
    for command in _SCAN_COMMANDS:
        attempt = getattr(scan, command.value, None)
        if _completed_result(attempt) is None:
            reason = getattr(attempt, "error_reason", None)
            errors[command.value] = str(getattr(reason, "value", reason or "not completed"))
    return TlsScanResult(
        host=host,
        port=port,
        status=ScanStatus.PARTIAL if errors else ScanStatus.COMPLETED,
        ip_address=ip,
        certificate=certificates[0] if certificates else None,
        certificate_deployments=certificates,
        certificate_check=cert_check,
        unparsed_certificates=unparsed,
        protocols=protocols,
        mozilla_tls_profile=_mozilla_profile_check(server_result),
        fallback_scsv=_flag_check(
            getattr(scan, "tls_fallback_scsv", None), "supports_fallback_scsv", insecure_when=False
        ),
        extended_master_secret=_flag_check(
            getattr(scan, "tls_extended_master_secret", None), "supports_ems_extension", insecure_when=False
        ),
        tls_1_3_early_data=_optional_bool(getattr(scan, "tls_1_3_early_data", None), "supports_early_data"),
        session_resumption=_session_resumption_summary(getattr(scan, "session_resumption", None)),
        elliptic_curves=_elliptic_curves_summary(getattr(scan, "supported_groups", None)),
        http_headers=_http_headers_summary(getattr(scan, "http_headers", None)),
        heartbleed=_flag_check(getattr(scan, "heartbleed", None), "is_vulnerable_to_heartbleed", insecure_when=True),
        ccs_injection=_flag_check(
            getattr(scan, "openssl_ccs_injection", None), "is_vulnerable_to_ccs_injection", insecure_when=True
        ),
        robot=_robot_check(getattr(scan, "robot", None)),
        secure_renegotiation=_flag_check(
            getattr(scan, "session_renegotiation", None), "supports_secure_renegotiation", insecure_when=False
        ),
        compression=_flag_check(getattr(scan, "tls_compression", None), "supports_compression", insecure_when=True),
        command_errors=errors,
    )


def _run_sslyze(host: str, port: int, ip: str, sni: str | None, timeout: int) -> TlsScanResult:
    location = ServerNetworkLocation(hostname=host, port=port, ip_address=ip)
    net_cfg = ServerNetworkConfiguration(tls_server_name_indication=sni or host, network_timeout=timeout)
    request = ServerScanRequest(
        server_location=location, network_configuration=net_cfg, scan_commands=set(_SCAN_COMMANDS)
    )
    scanner = Scanner(per_server_concurrent_connections_limit=3, concurrent_server_scans_limit=1)
    scanner.queue_scans([request])
    results = list(scanner.get_results())
    if not results:
        return _failed_result(host, port, "scanner returned no result", ip)
    result = results[0]
    if getattr(result.scan_status, "value", None) != "COMPLETED":
        return _failed_result(host, port, "connection to server failed", ip)
    return normalize_scan_result(result, host, port, ip, datetime.now(UTC))


MAX_ADDRESS_ATTEMPTS = 4


def _scan_candidates(resolved, timeout: int, deadline_at: float | None = None) -> TlsScanResult:
    """Scan the validated addresses in resolver order; only a failed connection moves to the next one.

    No DNS lookup happens here. Each attempt keeps the per-connection ``timeout`` but is clamped to the
    time left until ``deadline_at`` (monotonic), and no attempt starts once that time is used up.
    """
    host, port = resolved.hostname, resolved.port
    result: TlsScanResult | None = None
    for ip in resolved.addresses[:MAX_ADDRESS_ATTEMPTS]:
        attempt_timeout = timeout
        if deadline_at is not None:
            remaining = deadline_at - time.monotonic()
            if remaining <= 0:
                break
            attempt_timeout = max(1, min(timeout, int(remaining)))
        result = _run_sslyze(host, port, str(ip), host, attempt_timeout)
        if result.status is not ScanStatus.FAILED:
            return result
    return result or _failed_result(host, port, "scan deadline exhausted before a connection was attempted")


def _resolve_and_scan(target: str, label: str, timeout: int, deadline_at: float | None = None) -> TlsScanResult:
    """Worker body: resolve and SSRF-check once, then scan the pinned, validated addresses."""
    try:
        resolved = resolve_target(target)
    except TlsTargetError as exc:
        _log.warning("TLS scan refused for %s: %s", label, exc)
        return _failed_result(label, 0, str(exc))
    return _scan_candidates(resolved, timeout, deadline_at)


def scan_tls(target: str, timeout: int = 10, deadline: float = DEFAULT_DEADLINE_SECONDS) -> TlsScanResult:
    """Scan ``target`` (blocking) and return a normalized result; never raises, never returns None.

    ``timeout`` bounds each connection; ``deadline`` bounds the whole scan including queueing.
    """
    label = redact_url(target if "://" in target else f"//{target}").removeprefix("://")
    # Admission comes first so a blocking DNS lookup can neither pile up unbounded nor escape the deadline.
    if not _admission.acquire(blocking=False):
        _log.warning("TLS scan of %s rejected: %d scans already pending", label, MAX_PENDING_SCANS)
        return _failed_result(label, 0, "scanner busy: too many scans pending, try again later")
    try:
        future: Future[TlsScanResult] = _executor().submit(
            _resolve_and_scan, target, label, timeout, time.monotonic() + deadline
        )
    except BaseException:
        _admission.release()
        raise
    # The slot is held until the scan really ended (also after a deadline), so abandoned scans still count.
    future.add_done_callback(lambda _f: _admission.release())
    try:
        result = future.result(timeout=deadline)
    except FutureTimeout:
        future.cancel()  # effective only if still queued; a running scan ends by its own connection timeouts
        _log.warning("TLS scan of %s exceeded %.0fs deadline", label, deadline)
        return _failed_result(label, 0, f"scan exceeded {deadline:.0f}s deadline")
    except Exception as exc:  # noqa: BLE001 - scan boundary: any scanner failure becomes a FAILED result
        _log.warning("TLS scan of %s failed: %s", label, type(exc).__name__)
        return _failed_result(label, 0, f"scan error: {type(exc).__name__}")
    host, port = result.host, result.port
    _log.info("TLS scan of %s:%d finished: %s", host, port, result.status.value)
    return result


async def scan_tls_async(target: str, timeout: int = 10, deadline: float = DEFAULT_DEADLINE_SECONDS) -> TlsScanResult:
    """Event-loop-safe wrapper: the blocking scan runs in a worker thread."""
    return await asyncio.to_thread(scan_tls, target, timeout, deadline)


__all__ = [
    "MAX_CONCURRENT_SCANS",
    "normalize_scan_result",
    "scan_tls",
    "scan_tls_async",
    "shutdown_tls_scanner",
]
