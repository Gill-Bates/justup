#!/usr/bin/env python3
#
# app/api/signal.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Signal API routes using local signal-cli subprocess.

Design principles:
- Internal API (UI-only, no public contract)
- Read-heavy, short-lived
- Defensive: signal-cli is "best effort", never critical for app start
- No business logic in API layer

HTTP Status Codes:
- 200: Success with content
- 204: Success, no content
- 400: Bad request (invalid input)
- 403: Admin privileges required
- 409: Conflict (not registered, QR not available)
- 429: Rate limit exceeded
- 500: Unexpected signal-cli failure
- 503: Service unavailable (signal-cli not working)
- 504: signal-cli timed out
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import AfterValidator, BaseModel, Field

from ..db import sqlite as sqlite_db
from ..services.notifications.signal_backend import get_signal_backend
from ..services.notifications.signal_errors import (
    SignalNotRegistered,
    SignalRateLimited,
    SignalRecipientInvalid,
    SignalSendFailed,
    SignalTimeout,
    SignalUnavailable,
)
from ..utils.constants import SettingKeys
from ..utils.deps import get_conn
from ..utils.phone import normalize_phone
from ..utils.rate_limit import RATE_LIMIT_DEFAULT, rate_limit, rate_limit_user
from .auth import get_current_user, require_admin

router = APIRouter(prefix="/signal", tags=["signal"])
_log = logging.getLogger(__name__)

# Generic client-facing text; backend details (paths, stderr) go to the log only.
_UNAVAILABLE_DETAIL = "Signal service unavailable"


# Unauthenticated floods hit this per-IP guard first; the per-user budgets below are only
# charged after authentication, so a flood can never exhaust a user's budget.
_PREAUTH_GUARD = rate_limit(RATE_LIMIT_DEFAULT)


def _signal_limits(limit: str) -> list[Any]:
    """Pre-auth IP guard plus a per-user budget (all tokens of a user share it)."""
    return [Depends(_PREAUTH_GUARD), Depends(rate_limit_user(limit, require_admin))]


def _normalize_e164(v: str) -> str:
    try:
        return normalize_phone(v, strict=True)
    except ValueError as e:
        raise ValueError(f"Invalid E.164 phone number: {e}") from e


E164Number = Annotated[
    str,
    Field(min_length=5, max_length=20, description="Phone number in E.164 format"),
    AfterValidator(_normalize_e164),
]


class SendMessageRequest(BaseModel):
    """Request to send a Signal message."""

    recipient: E164Number
    message: str = Field(..., min_length=1, max_length=4000, description="Message text")


class RegisterRequest(BaseModel):
    """Request to start Signal registration."""

    number: E164Number
    use_voice: bool = Field(False, description="Use voice call instead of SMS")
    captcha: str | None = Field(None, description="Captcha token if required")


class VerifyRequest(BaseModel):
    """Request to verify Signal registration."""

    number: E164Number
    code: str = Field(..., pattern=r"^[0-9]{6}$", description="6-digit verification code")


@router.get("/status", dependencies=[Depends(rate_limit("30/minute"))])
def signal_status(refresh: bool = False, _user=Depends(get_current_user)):
    """Get Signal status; admin-only ``refresh=true`` bypasses the 60 s status cache.

    Returns status information for UI badges.
    Always returns 200 with status object - never fails hard.
    """
    backend = get_signal_backend()
    is_admin = bool(_user and _user.get("is_admin"))
    try:
        status_obj = backend.status(force_refresh=refresh and is_admin)
        data = status_obj.to_dict()
        if not is_admin:
            data["accounts"] = []  # account metadata is admin-only
        return data

    except (SignalUnavailable, SignalTimeout) as e:
        # Return degraded status with error in payload (always 200 for UI badges)
        _log.warning("Signal unavailable: %s", e)
        return {
            "reachable": False,
            "registered": False,
            "linked": False,
            "accounts": [],
            "error": _UNAVAILABLE_DETAIL,
        }


@router.post("/send", status_code=status.HTTP_204_NO_CONTENT, dependencies=_signal_limits("5/minute"))
def signal_send(
    body: SendMessageRequest,
    request: Request,
    conn=Depends(get_conn),
    _admin=Depends(require_admin),
):
    """Send a Signal message via spooler (admin only)."""
    from ..services.notifications.spooler import (
        ChannelType,
        NotificationType,
        SignalQueueLimitError,
        get_spooler,
    )

    signal_sender_number = sqlite_db.get_setting(conn, SettingKeys.SIGNAL_API_SENDER_NUMBER, None)
    if not signal_sender_number:
        raise HTTPException(status_code=409, detail="Signal sender not configured")

    try:
        db_path = request.app.state.db_path
        spooler = get_spooler(lambda: sqlite_db.connect(db_path))
        spooler.enqueue(
            notification_type=NotificationType.TEST,
            channel_type=ChannelType.SIGNAL,
            recipient_id=0,
            recipient_name="Admin",
            recipient_address=body.recipient,
            payload={
                "message": body.message,
                "sender": signal_sender_number,
            },
            immediate=True,
        )
        return Response(status_code=204)
    except SignalQueueLimitError as e:
        raise HTTPException(status_code=429, detail=str(e)) from e
    except Exception as e:
        _log.error("Failed to enqueue Signal message: %s", e)
        raise HTTPException(status_code=500, detail="Unable to queue Signal message") from e


@router.get("/qr", dependencies=_signal_limits("3/hour"))
def signal_qr(_admin=Depends(require_admin)):
    """Get QR code for device linking (admin only).

    Returns PNG image or 409 if QR not available.
    """
    backend = get_signal_backend()

    try:
        png, session_id = backend.get_link_qr(device_name="justUp")
        if not png:
            _log.warning("QR code generation failed: session_id=%s", session_id or "none")
            raise HTTPException(status_code=409, detail="QR code not available")

        return Response(content=png, media_type="image/png", headers={"Cache-Control": "private, no-store"})

    except (SignalUnavailable, SignalTimeout) as e:
        _log.warning("Signal unavailable for QR generation: %s", e)
        raise HTTPException(status_code=503, detail=_UNAVAILABLE_DETAIL) from e


@router.post("/link/confirm", dependencies=_signal_limits("5/hour"))
def signal_link_confirm(_admin=Depends(require_admin)):
    """Wait for link process to complete after QR scan (admin only).

    Call this after the user has scanned the QR code on their phone.
    Waits up to 60 seconds for signal-cli to confirm the link.

    Returns:
        200: Link successful, with account list
        409: No active link session
        504: Timeout waiting for link confirmation
        503: Signal unavailable
    """
    backend = get_signal_backend()

    try:
        session_id = backend.get_link_session_id()
        if not session_id:
            _log.warning("No active link session found")
            raise HTTPException(
                status_code=409,
                detail="No link process active. Please generate a QR code first.",
            )

        success = backend.wait_for_link(session_id=session_id, timeout=60)

        if not success:
            _log.warning("Signal link timeout after 60 seconds")
            raise HTTPException(
                status_code=504,
                detail="Timeout waiting for link confirmation. Please try again.",
            )

        accounts = backend.list_accounts()

        return {"success": True, "accounts": accounts}

    except (SignalUnavailable, SignalTimeout) as e:
        _log.warning("Signal unavailable: %s", e)
        raise HTTPException(status_code=503, detail=_UNAVAILABLE_DETAIL) from e


@router.post("/link/cancel", status_code=status.HTTP_204_NO_CONTENT, dependencies=_signal_limits("10/hour"))
def signal_link_cancel(_admin=Depends(require_admin)):
    """Cancel any running link process (admin only)."""
    backend = get_signal_backend()
    backend.cancel_link()
    return Response(status_code=204)


@router.get("/accounts")
def signal_accounts(_admin=Depends(require_admin)):
    """List registered Signal accounts (admin only)."""
    backend = get_signal_backend()

    try:
        accounts = backend.list_accounts()
        return {"accounts": accounts}

    except (SignalUnavailable, SignalTimeout) as e:
        _log.warning("Signal unavailable: %s", e)
        raise HTTPException(status_code=503, detail=_UNAVAILABLE_DETAIL) from e


@router.post("/register", status_code=status.HTTP_204_NO_CONTENT, dependencies=_signal_limits("3/hour"))
def signal_register(body: RegisterRequest, _admin=Depends(require_admin)):
    """Start Signal registration for a phone number (admin only).

    Sends a verification code via SMS (default) or voice call.
    After calling this, use /signal/verify to complete registration.
    """
    backend = get_signal_backend()

    try:
        backend.register(
            number=body.number,
            use_voice=body.use_voice,
            captcha=body.captcha,
        )
        return Response(status_code=204)

    except SignalRecipientInvalid as e:
        _log.warning("Invalid phone number for registration: %s", e)
        raise HTTPException(status_code=400, detail=str(e)) from e

    except SignalRateLimited as e:
        raise HTTPException(
            status_code=429,
            detail="Signal registration rate limited; retry later",
            headers={"Retry-After": str(e.retry_after_seconds)},
        ) from e

    except SignalSendFailed as e:
        if e.code == "captcha_required":
            raise HTTPException(
                status_code=400,
                detail={"code": e.code, "message": "Signal requires a captcha to continue registration"},
            ) from e
        if e.code == "already_registered":
            raise HTTPException(
                status_code=400,
                detail={"code": e.code, "message": "This number is already registered"},
            ) from e
        raise HTTPException(status_code=400, detail="Signal registration failed; check the number and try again") from e

    except (SignalUnavailable, SignalTimeout) as e:
        _log.warning("Signal unavailable for registration: %s", e)
        raise HTTPException(status_code=503, detail=_UNAVAILABLE_DETAIL) from e


@router.post("/verify", status_code=status.HTTP_204_NO_CONTENT, dependencies=_signal_limits("10/hour"))
def signal_verify(body: VerifyRequest, _admin=Depends(require_admin)):
    """Verify Signal registration with code (admin only).

    Complete the registration started with /signal/register.
    """
    backend = get_signal_backend()

    try:
        backend.verify(number=body.number, code=body.code)
        return Response(status_code=204)

    except SignalRecipientInvalid as e:
        _log.warning("Invalid phone number for verification: %s", e)
        raise HTTPException(status_code=400, detail=str(e)) from e

    except SignalRateLimited as e:
        raise HTTPException(
            status_code=429,
            detail="Signal verification rate limited; retry later",
            headers={"Retry-After": str(e.retry_after_seconds)},
        ) from e

    except SignalSendFailed as e:
        raise HTTPException(status_code=400, detail="Signal verification failed; check the code and try again") from e

    except (SignalUnavailable, SignalTimeout) as e:
        _log.warning("Signal unavailable for verification: %s", e)
        raise HTTPException(status_code=503, detail=_UNAVAILABLE_DETAIL) from e


class ProfileRequest(BaseModel):
    """Request to update Signal profile."""

    name: str = Field(..., min_length=1, max_length=50, description="Profile display name")


@router.post("/profile-name", status_code=status.HTTP_204_NO_CONTENT)
def signal_update_profile(request: ProfileRequest, _admin=Depends(require_admin), conn=Depends(get_conn)):
    """Update Signal profile name and avatar (admin only).

    Sets the display name shown in Signal chats and the justUp avatar.
    Avatar path resolution is handled by the backend.
    """
    backend = get_signal_backend()
    configured = sqlite_db.get_setting(conn, SettingKeys.SIGNAL_API_SENDER_NUMBER, None)

    try:
        # Backend handles avatar path resolution
        backend.update_profile(name=request.name, sender=configured or None)
        return Response(status_code=204)

    except SignalSendFailed as e:
        raise HTTPException(status_code=400, detail="Signal profile update failed; try again later") from e

    except SignalNotRegistered as e:
        detail = "Configured Signal sender is not registered" if configured else "No Signal account is linked"
        raise HTTPException(status_code=409, detail=detail) from e

    except (SignalUnavailable, SignalTimeout) as e:
        _log.warning("Signal unavailable for profile update: %s", e)
        raise HTTPException(status_code=503, detail=_UNAVAILABLE_DETAIL) from e
