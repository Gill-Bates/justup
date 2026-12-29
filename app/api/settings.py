#!/usr/bin/env python3
#
# app/api/settings.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Settings and maintenance API routes (admin-only)."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import signal
import tarfile
import tempfile
import threading
from pathlib import Path
from typing import Literal

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, EmailStr
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from ..db import sqlite as sqlite_db
from ..db import tsdb as tsdb_db
from ..models.settings import Settings, SettingsUpdate
from ..models.users import verify_password
from ..services.notifications.email_template import (
    DEFAULT_HTML_TEMPLATE,
    DEFAULT_SUBJECT,
    EMAIL_TEMPLATE_HTML_KEY,
    EMAIL_TEMPLATE_SUBJECT_KEY,
)
from ..services.notifications.smtp_settings import load_public_smtp_settings
from ..utils import maintenance
from ..utils.backup import (
    BACKUP_DIRECTORIES,
    MAX_BACKUP_UPLOAD_BYTES,
    BackupError,
    RestoreFailedError,
    apply_restore,
    compute_backup_hmac,
    extract_backup,
    inspect_backup_archive,
    parse_backup_filename,
    serialize_backup_manifest,
    snapshot_pdf_reports,
    snapshot_sqlite_dir,
    validate_staged_database,
    verify_backup_hmac,
)
from ..utils.client_ip import audit_client_ip
from ..utils.constants import (
    DEFAULT_GEOIP_AUTO_UPDATE,
    DEFAULT_PDF_PAGE_SIZE,
    VALID_PDF_PAGE_SIZES,
    SettingKeys,
)
from ..utils.deps import get_conn, get_tsdb_dir
from ..utils.phone import mask_phone
from ..utils.public_url import get_public_base_url, get_public_hostname, normalize_public_hostname, target_url
from ..utils.rate_limit import RATE_LIMIT_HEAVY, rate_limit
from ..utils.runtime_fields import NON_NULL_RUNTIME_KEYS, load_runtime_fields, validate_quality_targets
from ..utils.settings_cache import invalidate_settings_cache, is_pdf_export_enabled
from ..utils.smtp_readiness import SmtpReadiness, smtp_readiness
from ..utils.storage_stats import compute_storage_stats
from ..utils.time import utcnow
from .auth import require_admin

_get_client_ip = audit_client_ip


def _verify_admin_password(conn, admin: dict, password: str) -> None:
    """
    Verify admin user's password for destructive operations.

    Raises HTTPException(401) if password is invalid.
    Centralized to ensure consistent security checks.
    """
    user = sqlite_db.get_user_by_id(conn, admin["id"])
    if not user or not verify_password(password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid password")


router = APIRouter(prefix="/settings", tags=["settings"])
_log = logging.getLogger(__name__)


def _load(conn) -> Settings:
    """Load settings from the database into the Settings model."""
    return Settings(
        signal_enabled=bool(sqlite_db.get_setting(conn, SettingKeys.SIGNAL_CHANNEL_ENABLED, False)),
        geoip_auto_update=bool(sqlite_db.get_setting(conn, SettingKeys.GEOIP_AUTO_UPDATE, DEFAULT_GEOIP_AUTO_UPDATE)),
        show_utc_times=bool(sqlite_db.get_setting(conn, SettingKeys.SHOW_UTC_TIMES, False)),
        use_utc_dashboard=bool(sqlite_db.get_setting(conn, SettingKeys.USE_UTC_DASHBOARD, False)),
        use_utc_email=bool(sqlite_db.get_setting(conn, SettingKeys.USE_UTC_EMAIL, False)),
        use_utc_signal=bool(sqlite_db.get_setting(conn, SettingKeys.USE_UTC_SIGNAL, False)),
        use_utc_pdf=bool(sqlite_db.get_setting(conn, SettingKeys.USE_UTC_PDF, False)),
        last_backup_at=sqlite_db.get_setting(conn, SettingKeys.LAST_BACKUP_AT, None),
        public_hostname=get_public_hostname(conn),
        auth_disabled=bool(sqlite_db.get_setting(conn, SettingKeys.AUTH_DISABLED, False)),
        pdf_page_size=str(
            sqlite_db.get_setting(conn, SettingKeys.PDF_PAGE_SIZE, DEFAULT_PDF_PAGE_SIZE) or DEFAULT_PDF_PAGE_SIZE
        ).lower(),
        pdf_export_enabled=is_pdf_export_enabled(conn),
        theme=sqlite_db.get_setting(conn, SettingKeys.THEME, "system") or "system",
        session_max_days=sqlite_db.get_session_max_days(conn),
        **load_runtime_fields(conn),
        **load_public_smtp_settings(conn),
    )


def _encrypt_ip_api_key(value: str | None, encrypt):
    """Encrypt a submitted ip-api key; empty/None clears it."""
    if not value or not value.strip():
        return None
    try:
        return encrypt(value.strip())
    except Exception as e:
        _log.error("Failed to encrypt ip-api key: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to encrypt key") from e


def _request_spooler(request: Request):
    """Spooler singleton with a fresh-connection factory; a request-scoped conn would be closed under it."""
    from ..services.notifications.spooler import get_spooler

    db_path = request.app.state.db_path
    return get_spooler(lambda: sqlite_db.connect(db_path))


@router.get("", response_model=Settings)
def get_settings(conn=Depends(get_conn), _admin=Depends(require_admin)):
    """Return current settings."""
    return _load(conn)


@router.patch("", response_model=Settings)
def update_settings(payload: SettingsUpdate, conn=Depends(get_conn), _admin=Depends(require_admin)):
    """Patch settings and return the updated settings payload."""
    from ..db.sqlite import transaction
    from ..utils.crypto import encrypt_secret

    patch = payload.model_dump(exclude_unset=True)

    transformed = {}
    for k, v in patch.items():
        value = v
        if k == "pdf_page_size" and value is not None:
            value = str(value).lower()
            if value not in VALID_PDF_PAGE_SIZES:
                raise HTTPException(
                    status_code=400, detail=f"pdf_page_size must be one of: {', '.join(sorted(VALID_PDF_PAGE_SIZES))}"
                )
        if (
            k
            in {
                SettingKeys.THEME,
                SettingKeys.PDF_PAGE_SIZE,
                SettingKeys.PDF_EXPORT_ENABLED,
                SettingKeys.SIGNAL_CHANNEL_ENABLED,
                SettingKeys.SHOW_UTC_TIMES,
                SettingKeys.USE_UTC_DASHBOARD,
                SettingKeys.USE_UTC_EMAIL,
                SettingKeys.USE_UTC_SIGNAL,
                SettingKeys.USE_UTC_PDF,
                SettingKeys.GEOIP_AUTO_UPDATE,
            }
            and value is None
        ):
            raise HTTPException(status_code=422, detail=f"{k} must not be null")
        if k in {
            SettingKeys.THEME,
            SettingKeys.PDF_PAGE_SIZE,
            SettingKeys.PDF_EXPORT_ENABLED,
            SettingKeys.SIGNAL_CHANNEL_ENABLED,
            SettingKeys.USE_UTC_DASHBOARD,
            SettingKeys.GEOIP_AUTO_UPDATE,
        } and value is None:
            raise HTTPException(status_code=422, detail=f"{k} must not be null")
        if k in NON_NULL_RUNTIME_KEYS and value is None:
            raise HTTPException(status_code=422, detail=f"{k} must not be null")
        if k == SettingKeys.QUALITY_TARGETS and value is not None:
            value = validate_quality_targets(value)
        if k == SettingKeys.PUBLIC_HOSTNAME:
            if value is None:
                raise HTTPException(status_code=422, detail="public_hostname must not be null")
            try:
                value = normalize_public_hostname(value)
            except ValueError as e:
                raise HTTPException(status_code=422, detail=f"public_hostname: {e}") from e
        if k == SettingKeys.IP_API_KEY:
            value = _encrypt_ip_api_key(value, encrypt_secret)
        if k == SettingKeys.SESSION_MAX_DAYS and value is None:
            raise HTTPException(status_code=422, detail="session_max_days must not be null")
        if k == SettingKeys.SMTP_USE_TLS and value is None:
            # null must never read as "encryption off"; only an explicit false is a decision
            raise HTTPException(status_code=422, detail="smtp_use_tls must be true or false, not null")
        if k == SettingKeys.SMTP_PASSWORD and value:
            try:
                value = encrypt_secret(value)
            except Exception as e:
                _log.error("Failed to encrypt SMTP password: %s", type(e).__name__)
                raise HTTPException(status_code=500, detail="Failed to encrypt password") from e
        transformed[k] = value

    try:
        with transaction(conn):
            for k, v in transformed.items():
                sqlite_db.set_setting(conn, k, v, auto_commit=False)
    finally:
        # Invalidate only after commit/rollback; a rollback invalidation is harmless
        for k in transformed:
            invalidate_settings_cache(str(getattr(k, "value", k)))
    return _load(conn)


class PurgeRequest(BaseModel):
    """Password confirmation payload for destructive operations."""

    password: str


@router.post("/tsdb/purge", dependencies=[Depends(rate_limit(RATE_LIMIT_HEAVY))])
def purge_tsdb(request: Request, body: PurgeRequest, conn=Depends(get_conn), admin=Depends(require_admin)):
    """Purge all TSDB data (irreversible)."""
    _verify_admin_password(conn, admin, body.password)

    _log.warning(
        "TSDB purge initiated",
        extra={
            "event": "tsdb_purge",
            "user": admin.get("username"),
            "client_ip": _get_client_ip(request),
        },
    )
    if not tsdb_db.purge_tsdb(get_tsdb_dir(request)):
        raise HTTPException(
            status_code=500,
            detail="Some metric data could not be removed and remains; the purge can be repeated",
        )
    return {"ok": True}


@router.post("/alerts/purge", dependencies=[Depends(rate_limit(RATE_LIMIT_HEAVY))])
def purge_alerts(request: Request, body: PurgeRequest, conn=Depends(get_conn), admin=Depends(require_admin)):
    """Delete all alerts from the database."""
    _verify_admin_password(conn, admin, body.password)

    _log.warning(
        "Alerts purge initiated",
        extra={
            "event": "alerts_purge",
            "user": admin.get("username"),
            "client_ip": _get_client_ip(request),
        },
    )
    deleted_count = sqlite_db.delete_all_alerts(conn)
    return {"ok": True, "deleted": deleted_count}


class AuthToggleRequest(BaseModel):
    """Payload for enabling/disabling authentication."""

    password: str
    disable: bool


# Strict rate limit for security-critical action
@router.post("/auth/toggle", dependencies=[Depends(rate_limit("5/minute"))])
def toggle_auth(request: Request, body: AuthToggleRequest, conn=Depends(get_conn), admin=Depends(require_admin)):
    """Switch "Require Authentication" (requires password confirmation).

    The wire contract is unchanged: `disable=true` turns Require Authentication OFF,
    `disable=false` turns it ON. The stored key stays `auth_disabled`.
    """
    _verify_admin_password(conn, admin, body.password)
    if body.disable:
        _log.critical(
            "AUTHENTICATION DISABLED by %s from %s — all endpoints are now public",
            admin.get("username"),
            _get_client_ip(request),
        )

    sqlite_db.set_setting(conn, SettingKeys.AUTH_DISABLED, body.disable)
    _log.warning(
        "Authentication %s",
        "disabled" if body.disable else "enabled",
        extra={
            "event": "auth_toggle",
            "auth_disabled": body.disable,
            "user": admin.get("username"),
            "client_ip": _get_client_ip(request),
        },
    )
    return {"ok": True, "auth_disabled": body.disable}


@router.post("/signal/test", dependencies=[Depends(rate_limit("5/minute"))])
async def send_signal_test(request: Request, conn=Depends(get_conn), _admin=Depends(require_admin)):
    """
    Queue a test message via Signal API to verify configuration.

    Sends the test message to the sender's own number (self-test).
    Uses signal-cli as the authority for which account to use.
    All notifications go through the spooler for consistent visibility.
    """
    from ..services.notifications.signal_backend import get_signal_backend
    from ..services.notifications.signal_errors import SignalNotRegistered
    from ..services.notifications.spooler import (
        ChannelType,
        NotificationType,
        SignalQueueLimitError,
    )

    backend = get_signal_backend()

    # Get valid sender from signal-cli (THE authority), not from DB
    configured_sender = await run_in_threadpool(sqlite_db.get_setting, conn, SettingKeys.SIGNAL_API_SENDER_NUMBER)
    try:
        sender_number = await run_in_threadpool(backend.get_valid_sender, configured_sender)
    except SignalNotRegistered as exc:
        raise HTTPException(
            status_code=400,
            detail=f"{exc}. Link a Signal device or correct the sender number in Settings.",
        ) from None

    # Store the sender on first setup (no silent switch away from a configured sender)
    if not configured_sender:
        await run_in_threadpool(sqlite_db.set_setting, conn, SettingKeys.SIGNAL_API_SENDER_NUMBER, sender_number)

    test_message = "🔔 justUp Signal Test\n\nIf you receive this message, your Signal integration is working correctly!"

    # Enqueue to spooler (all notifications go through spooler)
    spooler = await run_in_threadpool(_request_spooler, request)

    try:
        queue_id = await run_in_threadpool(
            spooler.enqueue,
            notification_type=NotificationType.TEST,
            channel_type=ChannelType.SIGNAL,
            recipient_id=0,  # 0 = system/test message
            recipient_name="Self (Test)",
            recipient_address=sender_number,
            payload={"message": test_message, "sender": sender_number},
            error=None,
            immediate=True,
        )
    except SignalQueueLimitError as e:
        raise HTTPException(status_code=429, detail=str(e)) from e

    _log.info("Signal test message queued (queue_id=%d)", queue_id)
    return {"ok": True, "message": "Test message queued"}


# Signal Template Management


class SignalTemplateResponse(BaseModel):
    """Signal message templates (DOWN/UP)."""

    down: str
    up: str


class SignalTemplateUpdate(BaseModel):
    """Update payload for Signal message templates."""

    down: str | None = None
    up: str | None = None


@router.get("/signal/template", response_model=SignalTemplateResponse)
def get_signal_template(conn=Depends(get_conn), _admin=Depends(require_admin)):
    """Get current Signal templates or defaults if not configured."""
    from ..services.notifications.signal_template import load_signal_templates

    return SignalTemplateResponse(**load_signal_templates(conn))


@router.post("/signal/template")
def update_signal_template(payload: SignalTemplateUpdate, conn=Depends(get_conn), _admin=Depends(require_admin)):
    """Update Signal templates (DOWN and/or UP)."""
    if payload.down is not None and not payload.down.strip():
        raise HTTPException(status_code=400, detail="DOWN template must not be empty")
    if payload.up is not None and not payload.up.strip():
        raise HTTPException(status_code=400, detail="UP template must not be empty")

    # Validate everything first, then save both fields in one transaction (no partial update).
    with sqlite_db.transaction(conn):
        if payload.down is not None:
            sqlite_db.set_setting(conn, SettingKeys.SIGNAL_MESSAGE_TEMPLATE_DOWN, payload.down, auto_commit=False)
        if payload.up is not None:
            sqlite_db.set_setting(conn, SettingKeys.SIGNAL_MESSAGE_TEMPLATE_UP, payload.up, auto_commit=False)

    return {"ok": True}


@router.post("/signal/template/reset", response_model=SignalTemplateResponse)
def reset_signal_template(conn=Depends(get_conn), _admin=Depends(require_admin)):
    """Reset Signal templates to defaults by clearing custom values."""
    from ..services.notifications.signal_template import (
        DEFAULT_SIGNAL_TEMPLATE_DOWN,
        DEFAULT_SIGNAL_TEMPLATE_UP,
    )

    with sqlite_db.transaction(conn):
        sqlite_db.set_setting(conn, SettingKeys.SIGNAL_MESSAGE_TEMPLATE_DOWN, None, auto_commit=False)
        sqlite_db.set_setting(conn, SettingKeys.SIGNAL_MESSAGE_TEMPLATE_UP, None, auto_commit=False)

    return SignalTemplateResponse(down=DEFAULT_SIGNAL_TEMPLATE_DOWN, up=DEFAULT_SIGNAL_TEMPLATE_UP)


@router.get("/signal/status", dependencies=[Depends(rate_limit("30/minute"))])
async def get_signal_status(
    refresh: bool = False,
    _admin=Depends(require_admin),
):
    """
    Get Signal API status including health and registered accounts.

    Args:
            refresh: If True, bypass cache and fetch fresh status from signal-cli

    Returns:
            - healthy: bool - True if signal-cli is working and registered
            - reachable: bool - True if signal-cli is available
            - registered_accounts: list[str] - List of phone numbers registered
            - error: str | null - Error message if status check failed
    """
    from ..services.notifications.signal_backend import get_signal_backend
    from ..services.notifications.signal_errors import SignalTimeout, SignalUnavailable

    backend = get_signal_backend()

    try:
        status = await run_in_threadpool(lambda: backend.status(force_refresh=refresh))
        return {
            "healthy": status.registered and status.reachable,
            "reachable": status.reachable,
            "registered_accounts": status.accounts,
            "error": status.error,
        }
    except SignalTimeout as e:
        _log.warning("Signal-cli status timed out: %s", e)
        return {
            "healthy": False,
            "reachable": False,
            "registered_accounts": [],
            "error": "Signal-cli timed out",
        }
    except SignalUnavailable as e:
        _log.warning("Signal-cli status unavailable: %s", e)
        return {
            "healthy": False,
            "reachable": False,
            "registered_accounts": [],
            "error": "Signal-cli is unavailable",
        }


async def _resolve_signal_sender(conn, admin: dict, password: str, backend) -> str | None:
    """Verify the admin password and return the configured local Signal account.

    Returns None (and clears the stored sender) when no account exists locally.
    """
    from ..services.notifications.signal_errors import SignalTimeout, SignalUnavailable

    await run_in_threadpool(_verify_admin_password, conn, admin, password)
    configured_sender = await run_in_threadpool(sqlite_db.get_setting, conn, SettingKeys.SIGNAL_API_SENDER_NUMBER)
    try:
        accounts = await run_in_threadpool(backend.list_accounts)
    except (SignalUnavailable, SignalTimeout) as e:
        raise HTTPException(status_code=503, detail="Unable to inspect Signal accounts") from e
    if not accounts:
        await run_in_threadpool(sqlite_db.set_setting, conn, SettingKeys.SIGNAL_API_SENDER_NUMBER, None)
        return None
    if not configured_sender or configured_sender not in accounts:
        raise HTTPException(status_code=409, detail="Configured Signal sender does not match a local account")
    return configured_sender


class UnregisterPhoneRequest(BaseModel):
    """Payload for unregistering a Signal account."""

    password: str


# Strict rate limit for destructive action
@router.post("/signal/unregister", dependencies=[Depends(rate_limit("3/minute"))])
async def unregister_phone(
    request: Request, body: UnregisterPhoneRequest, conn=Depends(get_conn), admin=Depends(require_admin)
):
    """
    Unregister the configured phone number from signal-cli.

    This is a destructive action that requires password confirmation.
    Uses the new subprocess-based backend.
    """
    from ..services.notifications.signal_backend import get_signal_backend
    from ..services.notifications.signal_errors import (
        SignalNotRegistered,
        SignalSendFailed,
        SignalTimeout,
        SignalUnavailable,
    )

    backend = get_signal_backend()
    sender_number = await _resolve_signal_sender(conn, admin, body.password, backend)
    if sender_number is None:
        return {"ok": True, "message": "No Signal account was registered"}

    _log.warning(
        "Signal unregister initiated",
        extra={
            "event": "signal_unregister",
            "user": admin.get("username"),
            "client_ip": _get_client_ip(request),
            "phone_masked": mask_phone(sender_number),
        },
    )

    try:
        await run_in_threadpool(lambda: backend.unregister(sender_number=sender_number))

        # Clear the sender number from database after successful unregister
        await run_in_threadpool(sqlite_db.set_setting, conn, SettingKeys.SIGNAL_API_SENDER_NUMBER, None)

        _log.info("Phone number %s successfully unregistered from signal-cli", mask_phone(sender_number))
        return {"ok": True, "message": "Phone number successfully unregistered"}

    except SignalNotRegistered:
        # Account already not registered - still clear sender number and return success
        # (the desired end state is achieved)
        await run_in_threadpool(sqlite_db.set_setting, conn, SettingKeys.SIGNAL_API_SENDER_NUMBER, None)
        _log.info("Phone number %s was already unregistered", mask_phone(sender_number))
        return {"ok": True, "message": "Account was already unregistered"}

    except (SignalUnavailable, SignalTimeout, SignalSendFailed) as e:
        _log.error("signal-cli unregister failed: %s", e)
        raise HTTPException(status_code=503, detail="Signal account removal failed") from e


class UnlinkDeviceRequest(BaseModel):
    """Payload for unlinking a Signal device (local data only)."""

    password: str


@router.post("/signal/unlink", dependencies=[Depends(rate_limit("5/minute"))])
async def unlink_device(
    request: Request, body: UnlinkDeviceRequest, conn=Depends(get_conn), admin=Depends(require_admin)
):
    """
    Unlink Signal device - deletes local data only, keeps Signal account.

    This is a less destructive action than unregister. The Signal account
    remains active and can be re-linked from the Signal app.
    """
    from ..services.notifications.signal_backend import get_signal_backend
    from ..services.notifications.signal_errors import (
        SignalNotRegistered,
        SignalSendFailed,
        SignalTimeout,
        SignalUnavailable,
    )

    backend = get_signal_backend()
    sender_number = await _resolve_signal_sender(conn, admin, body.password, backend)
    if sender_number is None:
        return {"ok": True, "message": "No Signal device was linked"}

    _log.warning(
        "Signal unlink initiated",
        extra={
            "event": "signal_unlink",
            "user": admin.get("username"),
            "client_ip": _get_client_ip(request),
            "phone_masked": mask_phone(sender_number),
        },
    )

    try:
        await run_in_threadpool(lambda: backend.unlink_device(sender_number=sender_number, delete_cache=True))

        # Clear the sender number from database
        await run_in_threadpool(sqlite_db.set_setting, conn, SettingKeys.SIGNAL_API_SENDER_NUMBER, None)

        _log.info("Device unlinked: %s", mask_phone(sender_number))
        return {"ok": True, "message": "Local Signal data removed; revoke the device in Signal on your primary phone"}

    except SignalNotRegistered:
        # Already unlinked - still clear sender and return success
        await run_in_threadpool(sqlite_db.set_setting, conn, SettingKeys.SIGNAL_API_SENDER_NUMBER, None)
        return {"ok": True, "message": "Device was already unlinked"}

    except (SignalUnavailable, SignalTimeout, SignalSendFailed) as e:
        _log.error("signal-cli unlink failed: %s", e)
        raise HTTPException(status_code=503, detail="Local Signal data removal failed") from e


@router.get("/storage")
async def get_storage_stats(request: Request, _admin=Depends(require_admin)):
    """Get database sizes and retained raw-point counts from the native TSDB package.

    Compression savings are unavailable through its public API and are reported as zero.
    """

    stats = await run_in_threadpool(compute_storage_stats, request.app.state.db_path, get_tsdb_dir(request))

    return {
        "sql_size_bytes": stats["sql_size_bytes"],
        "tsdb_size_bytes": stats["tsdb_size_bytes"],
        "total_points": stats["total_points"],
        "tsdb_saved_bytes": stats["tsdb_saved_bytes"],
    }


@router.get("/network/public-egress", dependencies=[Depends(rate_limit("12/minute"))])
async def get_public_egress(refresh: bool = False, _admin=Depends(require_admin)):
    """Observed public IPv4/IPv6 egress address of this server (read-only, never stored).

    The addresses come from external HTTPS echo endpoints queried by the server itself, one connection per
    address family. ``refresh`` skips a fresh cache but stays inside the rate limit and a minimum interval.
    """
    from ..services.public_egress import get_public_egress as lookup

    result = await run_in_threadpool(lookup, refresh=refresh)
    return JSONResponse(result, headers={"Cache-Control": "private, no-store"})


@router.get("/db-health", dependencies=[Depends(rate_limit(RATE_LIMIT_HEAVY))])
async def get_db_health(request: Request, quick_check: bool = False, _admin=Depends(require_admin)):
    """SQLite health: file/WAL size, free pages, queue backlog, connections.

    ``quick_check=true`` additionally runs PRAGMA quick_check, which reads the whole file.
    """
    from ..db import retention

    def _collect() -> dict:
        conn = sqlite_db.connect(request.app.state.db_path)
        try:
            return retention.collect_db_stats(conn, quick_check=quick_check)
        finally:
            sqlite_db.close_connection(conn)

    return await run_in_threadpool(_collect)


@router.post("/backup", dependencies=[Depends(rate_limit(RATE_LIMIT_HEAVY))])
def create_backup(
    request: Request,
    scope: Literal["settings", "settings_metrics_7d", "all"] = Query(default="all"),
    conn=Depends(get_conn),
    _admin=Depends(require_admin),
):
    """
    Create a backup of the data/ directory.

    Uses POST because this operation has side effects (snapshot and file creation).

    Returns a bzip2 tarball with HMAC-SHA256 checksum in filename:
    justup_backup_YYYYMMDD_HHMMSS_<HMAC-SHA256 hex>.tar.bz2

    Uses a temporary file to avoid OOM on large datasets.
    SQLite databases enter the archive as online-backup snapshots (consistent while writers are active),
    never as a raw copy of the live file.
    """
    data_dir = request.app.state.data_dir

    if not data_dir.exists():
        raise HTTPException(status_code=404, detail="Data directory not found")

    _log.info("Creating backup of %s (scope=%s)", data_dir, scope)
    if scope == "settings":
        selected_dirs = ("sqlite",)
        tsdb_max_age_days = None
    elif scope == "settings_metrics_7d":
        selected_dirs = ("sqlite", "tsdb")
        tsdb_max_age_days = 7
    else:
        selected_dirs = BACKUP_DIRECTORIES
        tsdb_max_age_days = None

    # Create tarball in a temp file (avoids OOM on large backups).
    # mkstemp only reserves a unique path here; the file is written below via
    # tarfile.open, so no file handle is kept open outside a context manager.
    tmp_fd, tmp_name = tempfile.mkstemp(suffix=".tar.bz2")
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)

    try:
        # A work section keeps a restore from swapping the directories while they are being read
        with (
            maintenance.work_section(),
            tempfile.TemporaryDirectory(prefix="justup-backup-snapshot-") as snapshot_root,
            tarfile.open(tmp_path, mode="w:bz2") as tar,
        ):
            sqlite_snapshot: Path | None = None
            # Only backup selected directories (sqlite, optional tsdb/pdf_reports)
            # Other files like GeoLite2-City.mmdb are excluded
            for subdir in selected_dirs:
                subdir_path = data_dir / subdir
                if not subdir_path.exists():
                    if subdir == "sqlite":
                        raise BackupError("Backup failed: application database directory is missing")
                    continue
                if subdir == "sqlite":
                    snapshot = Path(snapshot_root) / "sqlite"
                    snapshot_sqlite_dir(subdir_path, snapshot)
                    subdir_path = snapshot
                    sqlite_snapshot = snapshot / "justup.db"
                elif subdir == "tsdb":
                    snapshot = Path(snapshot_root) / "tsdb"
                    tsdb_db.snapshot_tsdb(subdir_path, snapshot, max_age_days=tsdb_max_age_days)
                    subdir_path = snapshot
                elif subdir == "pdf_reports":
                    snapshot = Path(snapshot_root) / "pdf_reports"
                    snapshot_pdf_reports(subdir_path, snapshot)
                    subdir_path = snapshot
                tar.add(subdir_path, arcname=f"data/{subdir}")
                _log.debug("Added %s to backup", subdir)
            if sqlite_snapshot is None or not sqlite_snapshot.is_file():
                raise BackupError("Backup failed: application database data/sqlite/justup.db is missing")
            manifest_bytes = serialize_backup_manifest(sqlite_snapshot)
            manifest = tarfile.TarInfo("data/backup-manifest.json")
            manifest.size = len(manifest_bytes)
            tar.addfile(manifest, io.BytesIO(manifest_bytes))

        hmac_signature = compute_backup_hmac(tmp_path)

        file_size = tmp_path.stat().st_size

        now = utcnow()
        timestamp = now.strftime("%Y%m%d_%H%M%S")
        filename = f"justup_backup_{timestamp}_{hmac_signature}.tar.bz2"

        sqlite_db.set_setting(conn, SettingKeys.LAST_BACKUP_AT, now.isoformat())

        _log.info("Backup created: %s (%d bytes)", filename, file_size)

        def iter_file():
            try:
                with Path(tmp_path).open("rb") as f:
                    yield from iter(lambda: f.read(1024 * 1024), b"")
            finally:
                tmp_path.unlink(missing_ok=True)

        return StreamingResponse(
            iter_file(),
            media_type="application/x-bzip2",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
            # Also runs when the generator never started (client left before the first chunk)
            background=BackgroundTask(tmp_path.unlink, missing_ok=True),
        )
    except maintenance.MaintenanceActiveError as exc:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=503,
            detail="Backup postponed: a restore is in progress. Try again shortly.",
            headers={"Retry-After": "30"},
        ) from exc
    except BackupError as exc:
        tmp_path.unlink(missing_ok=True)
        _log.error("Backup failed: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


RESTORE_QUIESCE_TIMEOUT_SECONDS = 30.0

# Process-wide guard so a second restore fails fast (503) before any extraction begins.
_RESTORE_GUARD = threading.Lock()


class RestoreBusyError(Exception):
    """Other database users did not finish in time, so the restore was not started."""


def _quiesced_swap(extracted: Path, data_dir: Path, conn) -> list[str]:
    """Drain background work and database users (each bounded), then swap the directories.

    Both refusals are lifted again on every failure that leaves the original data in place. After a
    successful swap (or a failed rollback) they stay active until the process restarts.
    """
    if not maintenance.begin_maintenance(timeout=RESTORE_QUIESCE_TIMEOUT_SECONDS):
        raise RestoreBusyError(f"background work did not finish within {RESTORE_QUIESCE_TIMEOUT_SECONDS}s")
    keep_blocked = False
    try:
        # Refuse new connections and let running users finish; foreign handles are never closed
        if not sqlite_db.begin_quiesce(keep=[conn], timeout=RESTORE_QUIESCE_TIMEOUT_SECONDS):
            raise RestoreBusyError(f"database users did not finish within {RESTORE_QUIESCE_TIMEOUT_SECONDS}s")
        try:
            sqlite_db.close_connection(conn)  # this request's own handle; the swap replaces its files
            restored = apply_restore(extracted, data_dir)
            # Data is now replaced: advance the generation so pre-restore in-flight work is stale.
            maintenance.confirm_data_replaced()
            keep_blocked = True
            return restored
        except RestoreFailedError as exc:
            keep_blocked = not exc.rolled_back
            if exc.rolled_back:
                sqlite_db.end_quiesce()
            raise
        except BaseException:
            sqlite_db.end_quiesce()
            raise
    finally:
        if not keep_blocked:
            maintenance.end_maintenance()


@router.post("/restore", dependencies=[Depends(rate_limit(RATE_LIMIT_HEAVY))])
async def restore_backup(
    request: Request,
    background_tasks: BackgroundTasks,
    password: str = Form(...),
    file: UploadFile = File(...),
    conn=Depends(get_conn),
    admin=Depends(require_admin),
):
    """
    Restore a backup from an uploaded tarball.

    CRITICAL: Requires password confirmation (most destructive operation).
    Validates HMAC signature from filename before restoring.
    The body is capped earlier by RestoreBodyLimitMiddleware; Starlette spools the multipart
    part before this handler runs, so the copy below only bounds the file size.
    """

    await run_in_threadpool(_verify_admin_password, conn, admin, password)
    filename = file.filename or ""

    try:
        expected_hmac = parse_backup_filename(filename)
    except BackupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Copy the spooled upload in chunks (bounded memory); file I/O runs in worker threads
    fd, tmp_upload_str = tempfile.mkstemp(suffix=".tar.bz2")
    os.close(fd)
    tmp_upload_path = Path(tmp_upload_str)

    try:
        chunk_size = 1024 * 1024
        first_chunk = True
        total_written = 0

        tmp_upload = await asyncio.to_thread(tmp_upload_path.open, "wb")
        try:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                total_written += len(chunk)
                if total_written > MAX_BACKUP_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Backup file too large")
                if first_chunk:
                    if len(chunk) < 3 or chunk[:3] != b"BZh":
                        _log.warning("Invalid bzip2 magic bytes in uploaded file")
                        raise HTTPException(
                            status_code=400,
                            detail="Backup corrupt! Cannot be imported. (Invalid file format - not a bzip2 archive)",
                        )
                    first_chunk = False
                await asyncio.to_thread(tmp_upload.write, chunk)
        finally:
            await asyncio.to_thread(tmp_upload.close)

        try:
            hmac_ok = await asyncio.to_thread(verify_backup_hmac, tmp_upload_path, expected_hmac)
        except BackupError as exc:  # unusable signing configuration, not a bad upload
            _log.error("Backup verification impossible: %s", exc)
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        if not hmac_ok:
            _log.warning("Backup HMAC mismatch for %s", filename)
            raise HTTPException(
                status_code=400,
                detail="Backup corrupt! Cannot be imported. (HMAC mismatch - wrong instance or tampered file)",
            )

        try:
            manifest = await asyncio.to_thread(inspect_backup_archive, tmp_upload_path)
        except BackupError as exc:
            _log.error("Rejected backup metadata: %s", exc)
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        data_dir = request.app.state.data_dir

        _log.warning(
            "Backup restore initiated",
            extra={
                "event": "backup_restore",
                "user": admin.get("username"),
                "client_ip": _get_client_ip(request),
                "backup_filename": filename,
            },
        )
        _log.info("Restoring backup %s to %s", filename, data_dir)

        def _extract_and_swap() -> tuple[list[str], int]:
            # Reject a second concurrent restore before any extraction begins.
            if not _RESTORE_GUARD.acquire(blocking=False):
                raise RestoreBusyError("another restore is already in progress")
            try:
                # Stage inside data_dir so the final swap is a same-filesystem rename
                data_dir.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix=".restore_staging_", dir=data_dir) as tmpdir:
                    # Validates structure and the integrity of every contained database before anything is touched
                    extracted = extract_backup(tmp_upload_path, Path(tmpdir), manifest=manifest)
                    schema_version = validate_staged_database(extracted)
                    restored = _quiesced_swap(extracted, data_dir, conn)
                    return restored, schema_version
            finally:
                _RESTORE_GUARD.release()

        try:
            restored_dirs, schema_version = await asyncio.to_thread(_extract_and_swap)
        except RestoreBusyError as exc:
            _log.warning("Restore aborted: %s", exc)
            raise HTTPException(
                status_code=503,
                detail="Restore postponed: the system is busy. Nothing was changed; try again shortly.",
                headers={"Retry-After": "30"},
            ) from exc
        except BackupError as exc:
            _log.error("Rejected backup archive: %s", exc)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RestoreFailedError as exc:
            if exc.rolled_back:
                raise HTTPException(
                    status_code=500, detail="Restore failed, rollback successful. Original data restored."
                ) from exc
            raise HTTPException(
                status_code=500,
                detail=f"Restore AND rollback failed! Manual intervention required. Backup at: {exc.rollback_dir}",
            ) from exc
        _log.info(
            "Restored %d directories: %s (schema %d)",
            len(restored_dirs),
            ", ".join(restored_dirs),
            schema_version,
        )
    finally:
        await file.close()
        await asyncio.to_thread(tmp_upload_path.unlink, missing_ok=True)

    _log.warning(
        "Backup restored successfully, initiating restart",
        extra={"event": "backup_restored", "backup_filename": filename},
    )

    # Schedule application restart after response is sent
    # Note: Requires process manager (systemd, Docker, supervisor) to auto-restart on SIGTERM.
    # Without process manager, app will stop and require manual restart.
    async def restart_app():
        await asyncio.sleep(1)
        _log.critical("Intentional process termination for restart after backup restore")
        os.kill(os.getpid(), signal.SIGTERM)

    background_tasks.add_task(restart_app)

    return {
        "ok": True,
        "message": "Backup compatible. Restore successful. Application is restarting...",
        "backup_schema_version": schema_version,
        "current_schema_version": schema_version,
    }


# Email Template Management


class EmailTemplateResponse(BaseModel):
    """Email template data."""

    subject: str
    html: str


class EmailTemplateUpdate(BaseModel):
    """Email template update payload."""

    subject: str | None = None
    html: str | None = None


@router.get("/smtp/template", response_model=EmailTemplateResponse)
def get_email_template(conn=Depends(get_conn), _admin=Depends(require_admin)):
    """Get current email template (subject + HTML) or defaults if not configured.

    Note: {{logo_url}} placeholder is replaced with preview URL for TinyMCE.
    """
    from ..services.notifications.email_template import load_template_preview

    return EmailTemplateResponse(**load_template_preview(conn))


@router.post("/smtp/template")
def update_email_template(payload: EmailTemplateUpdate, conn=Depends(get_conn), _admin=Depends(require_admin)):
    """Update email template (subject and/or HTML).

    Note: Preview URL is replaced back with {{logo_url}} placeholder.
    """
    from ..services.notifications.email_template import LOGO_URL_PREVIEW

    # Validate everything first, then save both fields in one transaction (no partial update).
    if payload.subject is not None and not payload.subject.strip():
        raise HTTPException(status_code=400, detail="Subject must not be empty")
    if payload.html is not None and not payload.html.strip():
        raise HTTPException(status_code=400, detail="HTML body must not be empty")

    with sqlite_db.transaction(conn):
        if payload.subject is not None:
            subject_save = payload.subject.replace(LOGO_URL_PREVIEW, "{{logo_url}}")
            sqlite_db.set_setting(conn, EMAIL_TEMPLATE_SUBJECT_KEY, subject_save, auto_commit=False)
        if payload.html is not None:
            html_save = payload.html.replace(LOGO_URL_PREVIEW, "{{logo_url}}")
            sqlite_db.set_setting(conn, EMAIL_TEMPLATE_HTML_KEY, html_save, auto_commit=False)

    return {"ok": True}


@router.post("/smtp/template/reset", response_model=EmailTemplateResponse)
def reset_email_template(conn=Depends(get_conn), _admin=Depends(require_admin)):
    """Reset email template to defaults by clearing custom values.

    Sets template values to NULL so defaults are used on read. A reset template reads like one that was
    never changed: the NULL does not record whether the user once accepted the default.
    """
    from ..services.notifications.email_template import load_template_preview

    with sqlite_db.transaction(conn):
        sqlite_db.set_setting(conn, EMAIL_TEMPLATE_SUBJECT_KEY, None, auto_commit=False)
        sqlite_db.set_setting(conn, EMAIL_TEMPLATE_HTML_KEY, None, auto_commit=False)

    return EmailTemplateResponse(**load_template_preview(conn))


class EmailTemplatePreviewRequest(BaseModel):
    """Preview-render payload: the current (possibly unsaved) editor template."""

    subject: str | None = None
    html: str | None = None
    variant: Literal["down", "resolved"] = "down"


class EmailTemplatePreviewResponse(BaseModel):
    """Fully rendered preview with sample data (no unreplaced placeholders)."""

    subject: str
    html: str


@router.post("/smtp/template/preview", response_model=EmailTemplatePreviewResponse)
def preview_email_template(payload: EmailTemplatePreviewRequest, _admin=Depends(require_admin)):
    """Render the given template with deterministic sample data for the editor preview.

    Rendering runs through the same whitelist renderer as the real send path, so the
    preview cannot show anything the send path would not (no code execution, values
    escaped). The logo reference is rewritten to the local preview URL so the browser
    iframe shows the logo without a mail client. DOWN and RESOLVED samples are available.
    """
    from ..services.notifications.email_template import (
        build_alert_context,
        build_test_alert_sample,
        render_subject,
        render_template,
        template_to_preview,
    )

    alert_data, target_data = build_test_alert_sample()
    if payload.variant == "resolved":
        # A resolved sample: 15-minute outage that just ended, so Resolved/Duration read cleanly.
        from datetime import datetime as _dt
        from datetime import timedelta as _td

        started = _dt.fromisoformat(alert_data["started_at"])
        alert_data = {
            **alert_data,
            "status": "RESOLVED",
            "resolved_at": (started + _td(minutes=15)).isoformat(),
            "reason": "Recovered: HTTP 200 OK (justUp! test notification)",
        }

    context = build_alert_context(alert_data, target_data)
    subject_template = payload.subject if payload.subject is not None else DEFAULT_SUBJECT
    html_template = payload.html if payload.html is not None else DEFAULT_HTML_TEMPLATE

    subject = render_subject(subject_template, context)
    html = template_to_preview(render_template(html_template, context))
    return EmailTemplatePreviewResponse(subject=subject, html=html)


class TestEmailRequest(BaseModel):
    """Test email request payload."""

    recipient: EmailStr


@router.post("/smtp/test-mail", dependencies=[Depends(rate_limit("5/minute"))])
async def send_test_email(
    request: Request, payload: TestEmailRequest, conn=Depends(get_conn), _admin=Depends(require_admin)
):
    """Queue the SMTP setup test email (a welcome message, not an alert).

    The message is rendered by a dedicated renderer and ignores the saved alert template.
    All notifications go through the spooler for consistent visibility and automatic
    retry handling; a queued message is a handoff, not a delivery guarantee.
    """
    from ..services.notifications.smtp_test_email import build_smtp_test_email
    from ..services.notifications.spooler import (
        ChannelType,
        NotificationType,
    )

    readiness = await run_in_threadpool(smtp_readiness, conn)
    if readiness is SmtpReadiness.DISABLED:
        raise HTTPException(status_code=400, detail="SMTP is not enabled")
    if readiness is SmtpReadiness.INCOMPLETE:
        raise HTTPException(status_code=400, detail="SMTP not configured (missing host or from address)")

    # The button must lead to this instance; without a public hostname it is omitted.
    message = build_smtp_test_email(
        str(payload.recipient),
        system_url=target_url(await run_in_threadpool(get_public_base_url, conn), None),
    )
    subject, html_body, text_body = message.subject, message.html_body, message.text_body

    # Enqueue to spooler (all notifications go through spooler)
    spooler = await run_in_threadpool(_request_spooler, request)

    queue_id = await run_in_threadpool(
        spooler.enqueue,
        notification_type=NotificationType.TEST,
        channel_type=ChannelType.EMAIL,
        recipient_id=0,  # 0 = system/test message
        recipient_name=f"Test ({payload.recipient})",
        recipient_address=payload.recipient,
        payload={
            "subject": subject,
            "text_body": text_body,
            "html_body": html_body,
        },
        error=None,
        immediate=True,
    )

    _log.info("Test email queued (queue_id=%d)", queue_id)
    return {
        "ok": True,
        "message": "Test email queued.",
    }


# ─── Notification Spooler ────────────────────────────────────────────────────────


@router.get("/notification-queue/stats")
async def get_notification_queue_stats(
    request: Request,
    _admin=Depends(require_admin),
):
    """
    Get notification queue statistics.

    Shows the current state of the notification spooler (retry queue).
    Includes time dimension for debugging: oldest entry, max retry count, etc.
    """
    spooler = await run_in_threadpool(_request_spooler, request)
    detailed = await run_in_threadpool(spooler.get_queue_stats_detailed)

    return {
        "pending": detailed["by_status"].get("pending", 0),
        "processing": detailed["by_status"].get("processing", 0),
        "sent": detailed["by_status"].get("sent", 0),
        "failed": detailed["by_status"].get("failed", 0),
        "failed_recent": detailed["failed_recent"],
        "by_status": detailed["by_status"],
        "channels": detailed["channels"],
        "cooldowns": detailed["cooldowns"],
        "oldest_pending": detailed["oldest_pending"],
        "max_retry_count": detailed["max_retry_count"],
        "next_retry_at": detailed["next_retry_at"],
        "stuck_processing": detailed["stuck_processing"],
        "processing_timeout_seconds": detailed["processing_timeout_seconds"],
        "services": getattr(getattr(request.app.state, "supervisor", None), "snapshot", dict)(),
    }


@router.get("/notification-queue/log")
async def get_notification_queue_log(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0, le=100000),
    status: str | None = Query(default=None),
    channel: str | None = Query(default=None),
    _admin=Depends(require_admin),
):
    """
    Get notification log entries for the spooler UI.

    Supports pagination and optional filtering by status/channel.
    """
    spooler = await run_in_threadpool(_request_spooler, request)
    return await run_in_threadpool(
        spooler.get_log,
        limit=limit,
        offset=offset,
        status_filter=status,
        channel_filter=channel,
    )


@router.delete("/notification-queue/flush")
async def flush_notification_queue(
    request: Request,
    _admin=Depends(require_admin),
):
    """
    Flush (delete) all pending/failed notifications from the queue.

    This is useful when Signal is rate-limited or broken and you want
    to clear the backlog instead of waiting for retries.
    """
    spooler = await run_in_threadpool(_request_spooler, request)
    deleted = await run_in_threadpool(spooler.flush_queue)
    _log.info("Flushed %d notifications from queue", deleted)
    return {"deleted": deleted, "message": f"Flushed {deleted} notifications"}


@router.delete("/notification-queue/clear-log")
async def clear_notification_log(
    request: Request,
    _admin=Depends(require_admin),
):
    """Clear sent notifications from the log.

    Keeps pending, processing and failed entries intact.
    """
    spooler = await run_in_threadpool(_request_spooler, request)
    deleted = await run_in_threadpool(spooler.clear_log)
    _log.info("Cleared %d sent notifications from log", deleted)
    return {"deleted": deleted, "message": f"Cleared {deleted} log entries"}
