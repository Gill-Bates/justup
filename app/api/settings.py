#!/usr/bin/env python3
#
# app/api/settings.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Settings and maintenance API routes (admin-only)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import tempfile
import threading
from datetime import datetime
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
    MAX_BACKUP_UPLOAD_BYTES,
    SCOPE_METRICS,
    SCOPE_SETTINGS,
    BackupError,
    extract_backup,
    inspect_backup_archive,
    validate_staged_database,
)
from ..utils.backup_encryption import (
    BACKUP_SUFFIX,
    BackupEncryptionUnavailableError,
    decrypt_archive,
    encryption_backend,
    validate_password,
)
from ..utils.backup_pipeline import create_backup_file
from ..utils.backup_restore import RestoreFailedError, RestoreResult, apply_restore, restore_workspace
from ..utils.client_ip import audit_client_ip
from ..utils.constants import (
    DEFAULT_GEOIP_AUTO_UPDATE,
    DEFAULT_PDF_PAGE_SIZE,
    SettingKeys,
)
from ..utils.deps import get_conn, get_tsdb_dir
from ..utils.phone import mask_phone
from ..utils.public_url import get_public_base_url, get_public_hostname, normalize_public_hostname, target_url
from ..utils.rate_limit import RATE_LIMIT_HEAVY, rate_limit
from ..utils.runtime_fields import NON_NULL_RUNTIME_KEYS, load_runtime_fields, validate_quality_targets
from ..utils.scheduled_backup import (
    BACKUP_RETENTION_OPTIONS,
    backup_dir_for,
    cleanup_expired_backups,
    compute_backup_status,
    derive_scheduled_backup_password,
    free_space_shortage,
    open_work_dir,
    release_backup_lock,
    required_free_bytes,
    try_acquire_backup_lock,
    validate_scheduled_filename,
)
from ..utils.settings_cache import invalidate_settings_cache, is_pdf_export_enabled
from ..utils.smtp_readiness import SmtpReadiness, smtp_readiness
from ..utils.storage_stats import compute_storage_stats
from ..utils.time import utcnow
from .auth import require_admin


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
        if (
            k
            in {
                SettingKeys.THEME,
                SettingKeys.PDF_PAGE_SIZE,
                SettingKeys.PDF_EXPORT_ENABLED,
                SettingKeys.SIGNAL_CHANNEL_ENABLED,
                SettingKeys.USE_UTC_DASHBOARD,
                SettingKeys.USE_UTC_EMAIL,
                SettingKeys.USE_UTC_SIGNAL,
                SettingKeys.USE_UTC_PDF,
                SettingKeys.GEOIP_AUTO_UPDATE,
            }
            and value is None
        ):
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
            "client_ip": audit_client_ip(request),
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
            "client_ip": audit_client_ip(request),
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
            audit_client_ip(request),
        )

    sqlite_db.set_setting(conn, SettingKeys.AUTH_DISABLED, body.disable)
    _log.warning(
        "Authentication %s",
        "disabled" if body.disable else "enabled",
        extra={
            "event": "auth_toggle",
            "auth_disabled": body.disable,
            "user": admin.get("username"),
            "client_ip": audit_client_ip(request),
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
            "client_ip": audit_client_ip(request),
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
            "client_ip": audit_client_ip(request),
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


class WorkDirResponse(StreamingResponse):
    """Remove the work directory however sending ends; a disconnect would skip a background task."""

    def __init__(self, content, *, work: tempfile.TemporaryDirectory, **kwargs) -> None:
        super().__init__(content, **kwargs)
        self._work = work

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._work.cleanup()


def _require_free_space(data_dir: Path, needed: int, consequence: str) -> None:
    """Refuse early (507) rather than fill the volume the database lives on."""
    shortage = free_space_shortage(data_dir, needed)
    if shortage is not None:
        _log.error("%s. %s", shortage, consequence)
        raise HTTPException(status_code=507, detail=f"{shortage}. {consequence}")


@router.post("/backup", dependencies=[Depends(rate_limit(RATE_LIMIT_HEAVY))])
def create_backup(
    request: Request,
    scope: Literal["settings", "settings_metrics_7d"] = Query(default=SCOPE_SETTINGS),
    conn=Depends(get_conn),
    _admin=Depends(require_admin),
    backup_password: str = Form(...),
):
    """
    Create a signed, password-encrypted backup of the settings, optionally with 7 days of metrics.

    Uses POST because this operation has side effects. The password is not stored.
    The archive is built in a temporary directory to avoid OOM on large datasets.
    """
    data_dir = request.app.state.data_dir
    try:
        validate_password(backup_password, creating=True)
        encryption_backend()
    except BackupEncryptionUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except BackupError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    if not data_dir.exists():
        raise HTTPException(status_code=404, detail="Data directory not found")

    if not try_acquire_backup_lock():
        raise HTTPException(
            status_code=503,
            detail="Backup postponed: another backup is already in progress. Try again shortly.",
            headers={"Retry-After": "30"},
        )

    _log.info("Creating backup of %s (scope=%s)", data_dir, scope)
    try:
        needed = required_free_bytes(request.app.state.db_path, data_dir, include_metrics=scope == SCOPE_METRICS)
        _require_free_space(data_dir, needed, "No backup was created.")
        temporary = open_work_dir(data_dir, "backup")
    except BaseException:
        release_backup_lock()
        raise
    encrypted_path = Path(temporary.name) / f"archive{BACKUP_SUFFIX}"

    try:
        create_backup_file(
            db_path=request.app.state.db_path,
            data_dir=data_dir,
            destination=encrypted_path,
            include_metrics=scope == SCOPE_METRICS,
            password=backup_password,
        )
        file_size = encrypted_path.stat().st_size

        now = utcnow()
        timestamp = now.strftime("%Y%m%d_%H%M%S")
        filename = f"justup_backup_{timestamp}{BACKUP_SUFFIX}"

        sqlite_db.set_setting(conn, SettingKeys.LAST_BACKUP_AT, now.isoformat())

        _log.info("Backup created: %s (%d bytes)", filename, file_size)

        def iter_file():
            with encrypted_path.open("rb") as f:
                yield from iter(lambda: f.read(1024 * 1024), b"")

        return WorkDirResponse(
            iter_file(),
            work=temporary,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )
    except maintenance.MaintenanceActiveError as exc:
        temporary.cleanup()
        raise HTTPException(
            status_code=503,
            detail="Backup postponed: a restore is in progress. Try again shortly.",
            headers={"Retry-After": "30"},
        ) from exc
    except BackupEncryptionUnavailableError as exc:
        temporary.cleanup()
        raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": "5"}) from None
    except BackupError as exc:
        temporary.cleanup()
        _log.error("Backup failed: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception:
        temporary.cleanup()
        raise
    finally:
        release_backup_lock()


RESTORE_QUIESCE_TIMEOUT_SECONDS = 30.0

# Process-wide guard so a second restore fails fast (503) before any extraction begins.
_RESTORE_GUARD = threading.Lock()


class RestoreBusyError(Exception):
    """Other database users did not finish in time, so the restore was not started."""


def _quiesced_swap(extracted: Path, data_dir: Path, conn, *, created_at: datetime) -> RestoreResult:
    """Drain background work, database and TSDB users (each bounded), then swap in the backup.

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
            with tsdb_db.drain_tsdb(data_dir / "tsdb", timeout=RESTORE_QUIESCE_TIMEOUT_SECONDS) as drained:
                if not drained:
                    raise RestoreBusyError(f"metrics users did not finish within {RESTORE_QUIESCE_TIMEOUT_SECONDS}s")
                sqlite_db.close_connection(conn)  # this request's own handle; the swap replaces its files
                restored = apply_restore(extracted, data_dir, created_at=created_at)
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


async def _execute_restore(
    request: Request,
    background_tasks: BackgroundTasks,
    conn,
    admin: dict,
    archive_path: Path,
    filename: str,
) -> dict:
    """Validate an unencrypted backup tarball, swap it into live state, and schedule restart."""
    try:
        manifest = await asyncio.to_thread(inspect_backup_archive, archive_path)
    except BackupError as exc:
        _log.error("Rejected backup metadata: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    data_dir = request.app.state.data_dir
    unpacked = sum(member["size"] for member in manifest["members"])
    await asyncio.to_thread(_require_free_space, data_dir, unpacked, "Nothing was changed.")

    _log.warning(
        "Backup restore initiated",
        extra={
            "event": "backup_restore",
            "user": admin.get("username"),
            "client_ip": audit_client_ip(request),
            "backup_filename": filename,
        },
    )
    _log.info("Restoring backup %s to %s", filename, data_dir)

    def _extract_and_swap() -> tuple[RestoreResult, int]:
        # Reject a second concurrent restore before any extraction begins.
        if not _RESTORE_GUARD.acquire(blocking=False):
            raise RestoreBusyError("another restore is already in progress")
        try:
            # Staged inside data_dir so the final swap is a same-filesystem rename
            with restore_workspace(data_dir) as workspace:
                # Validates structure, hashes and the database before anything is touched
                extracted = extract_backup(archive_path, workspace / "new", manifest=manifest)
                schema_version = validate_staged_database(extracted)
                created_at = datetime.fromisoformat(manifest["created_at"])
                return _quiesced_swap(extracted, data_dir, conn, created_at=created_at), schema_version
        finally:
            _RESTORE_GUARD.release()

    try:
        result, schema_version = await asyncio.to_thread(_extract_and_swap)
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
            detail=(
                "Restore AND rollback failed! Restart the application to retry the recovery. "
                f"The data is kept at: {exc.rollback_dir}"
            ),
        ) from exc

    metrics_summary = (
        f"Metrics kept for {result.metrics_kept} target(s), filled from the backup for {result.metrics_filled}."
    )
    _log.info("Backup restored (schema %d). %s", schema_version, metrics_summary)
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
        "message": f"Restore successful. {metrics_summary} Application is restarting...",
        "metrics_kept": result.metrics_kept,
        "metrics_filled": result.metrics_filled,
        "backup_schema_version": schema_version,
        "current_schema_version": schema_version,
    }


@router.post("/restore", dependencies=[Depends(rate_limit(RATE_LIMIT_HEAVY))])
async def restore_backup(
    request: Request,
    background_tasks: BackgroundTasks,
    password: str = Form(...),
    backup_password: str = Form(...),
    file: UploadFile = File(...),
    conn=Depends(get_conn),
    admin=Depends(require_admin),
):
    """
    Restore a backup from an authenticated password-encrypted archive.

    CRITICAL: Requires password confirmation (most destructive operation).
    Authenticates the complete archive before extraction or live-state replacement.
    The body is capped earlier by RestoreBodyLimitMiddleware; Starlette spools the multipart
    part before this handler runs, so the copy below only bounds the file size.
    """

    await run_in_threadpool(_verify_admin_password, conn, admin, password)
    filename = file.filename or ""

    try:
        validate_password(backup_password)
        encryption_backend()
    except BackupEncryptionUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except BackupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Copy the spooled upload in chunks (bounded memory); file I/O runs in worker threads
    data_dir = request.app.state.data_dir
    # The encrypted copy and the decrypted archive exist side by side.
    await asyncio.to_thread(_require_free_space, data_dir, 2 * (file.size or 0), "Nothing was changed.")
    temporary = await asyncio.to_thread(open_work_dir, data_dir, "restore")
    tmp_upload_path = Path(temporary.name) / "backup.encrypted"
    archive_path = Path(temporary.name) / "backup.tar.bz2"

    try:
        chunk_size = 1024 * 1024
        total_written = 0

        tmp_upload = await asyncio.to_thread(tmp_upload_path.open, "xb")
        try:
            await asyncio.to_thread(os.chmod, tmp_upload_path, 0o600)
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                total_written += len(chunk)
                if total_written > MAX_BACKUP_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Backup file too large")
                await asyncio.to_thread(tmp_upload.write, chunk)
        finally:
            await asyncio.to_thread(tmp_upload.close)

        try:
            await run_in_threadpool(decrypt_archive, tmp_upload_path, archive_path, backup_password)
        except BackupEncryptionUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": "5"}) from None
        except BackupError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        return await _execute_restore(request, background_tasks, conn, admin, archive_path, filename)
    finally:
        await file.close()
        await asyncio.to_thread(temporary.cleanup)


class ScheduledBackupSettingsUpdate(BaseModel):
    """Update payload for scheduled backup settings."""

    scheduled_enabled: bool | None = None
    scheduled_scope: Literal["settings", "settings_metrics_7d"] | None = None
    retention_days: int | None = None


@router.get("/backup/status")
def get_backup_status(
    request: Request,
    conn=Depends(get_conn),
    _admin=Depends(require_admin),
):
    """Return scheduled backup configuration, disk status, and stored host backups."""
    return compute_backup_status(conn, request.app.state.data_dir)


@router.patch("/backup/settings")
def update_backup_settings(
    request: Request,
    payload: ScheduledBackupSettingsUpdate,
    conn=Depends(get_conn),
    admin=Depends(require_admin),
):
    """Update scheduled backup settings and immediately prune expired backups on retention change."""
    if payload.retention_days is not None and payload.retention_days not in BACKUP_RETENTION_OPTIONS:
        raise HTTPException(status_code=422, detail="Invalid retention_days value")

    if payload.scheduled_enabled is not None:
        sqlite_db.set_setting(
            conn,
            SettingKeys.BACKUP_SCHEDULED_ENABLED,
            "true" if payload.scheduled_enabled else "false",
        )
        _log.info(
            "Scheduled backup %s by %s",
            "enabled" if payload.scheduled_enabled else "disabled",
            admin.get("username"),
        )

    if payload.scheduled_scope is not None:
        sqlite_db.set_setting(conn, SettingKeys.BACKUP_SCHEDULED_SCOPE, payload.scheduled_scope)
        _log.info("Scheduled backup scope set to %s by %s", payload.scheduled_scope, admin.get("username"))

    deleted = 0
    if payload.retention_days is not None:
        sqlite_db.set_setting(conn, SettingKeys.BACKUP_RETENTION_DAYS, str(payload.retention_days))
        _log.info("Scheduled backup retention set to %d days by %s", payload.retention_days, admin.get("username"))
        deleted = cleanup_expired_backups(backup_dir_for(request.app.state.data_dir), payload.retention_days)

    status = compute_backup_status(conn, request.app.state.data_dir)
    status["deleted_backups"] = deleted
    return status


@router.post("/backup/scheduled/{filename}/restore", dependencies=[Depends(rate_limit(RATE_LIMIT_HEAVY))])
async def restore_scheduled_backup(
    filename: str,
    request: Request,
    background_tasks: BackgroundTasks,
    password: str = Form(...),
    conn=Depends(get_conn),
    admin=Depends(require_admin),
):
    """Restore a host-stored scheduled backup using the current administrator password."""
    try:
        safe_name = validate_scheduled_filename(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await run_in_threadpool(_verify_admin_password, conn, admin, password)

    backup_dir = backup_dir_for(request.app.state.data_dir)
    backup_path = backup_dir / safe_name
    if backup_path.is_symlink() or not backup_path.is_file():
        raise HTTPException(status_code=404, detail="Backup not found")

    try:
        encryption_backend()
    except BackupEncryptionUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": "5"}) from None

    data_dir = request.app.state.data_dir
    await asyncio.to_thread(_require_free_space, data_dir, backup_path.stat().st_size, "Nothing was changed.")
    temporary = await asyncio.to_thread(open_work_dir, data_dir, "restore")
    archive_path = Path(temporary.name) / "backup.tar.bz2"
    try:
        try:
            backup_password = derive_scheduled_backup_password()
            await run_in_threadpool(decrypt_archive, backup_path, archive_path, backup_password)
        except BackupEncryptionUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": "5"}) from None
        except BackupError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError:
            # Deleted by retention or another administrator after the check above.
            raise HTTPException(status_code=404, detail="Backup not found") from None

        return await _execute_restore(request, background_tasks, conn, admin, archive_path, safe_name)
    finally:
        await asyncio.to_thread(temporary.cleanup)


@router.delete("/backup/scheduled/{filename}", dependencies=[Depends(rate_limit(RATE_LIMIT_HEAVY))])
def delete_scheduled_backup(
    filename: str,
    request: Request,
    admin=Depends(require_admin),
):
    """Delete a host-stored scheduled backup file."""
    try:
        safe_name = validate_scheduled_filename(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    backup_path = backup_dir_for(request.app.state.data_dir) / safe_name
    if backup_path.is_symlink() or not backup_path.is_file():
        raise HTTPException(status_code=404, detail="Backup not found")

    try:
        backup_path.unlink()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Backup not found") from None
    _log.info("Deleted scheduled backup %s by %s", safe_name, admin.get("username"))
    return {"ok": True, "message": "Backup deleted"}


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
