#!/usr/bin/env python3
#
# app/models/users.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""User-related Pydantic models and authentication helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from app.utils.crypto import get_primary_key

from .recipients import _E164_PATTERN

# Single source for the password length limits; templates render them as minlength/maxlength.
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 256


def normalize_username(v: str) -> str:
    """Canonical username form: trimmed and lower-cased."""
    return v.strip().lower()


def _normalize_nonblank_username(v: str) -> str:
    out = normalize_username(v)
    if not out:
        raise ValueError("username must not be blank")
    return out


class UserRecipientConfig(BaseModel):
    """Notification channels of a user's recipient, saved together with the user.

    ``None`` switches a channel off. A recipient without channel is stored disabled.
    """

    phone: str | None = Field(default=None, max_length=32, pattern=_E164_PATTERN, description="Signal number (E.164)")
    email: EmailStr | None = Field(default=None, description="Email address")
    is_enabled: bool | None = Field(
        default=None, description="Unset: enabled when a channel exists. True without a channel is rejected."
    )
    enable_for_all_targets: bool = False

    @field_validator("phone", "email", mode="before")
    @classmethod
    def _blank_is_off(cls, v):
        return None if isinstance(v, str) and not v.strip() else v

    @model_validator(mode="after")
    def _enabled_needs_a_channel(self):
        if self.is_enabled and not (self.phone or self.email):
            raise ValueError("A recipient without phone number and email address cannot be enabled")
        return self


class UserRecipientPublic(BaseModel):
    """The recipient bound to a user, as shown in the user list."""

    id: int
    phone: str | None = None
    email: str | None = None
    is_enabled: bool = False
    enable_for_all_targets: bool = False


class UserCreate(BaseModel):
    """Request model for creating a user."""

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=PASSWORD_MIN_LENGTH, max_length=PASSWORD_MAX_LENGTH)
    is_admin: bool = False
    can_close_alerts: bool = False
    recipient: UserRecipientConfig | None = None

    @field_validator("username", mode="after")
    @classmethod
    def _username_nonblank(cls, v: str) -> str:
        return _normalize_nonblank_username(v)


class UserPublic(BaseModel):
    """Public user representation returned by the API."""

    id: int
    username: str
    is_admin: bool
    can_close_alerts: bool = False
    is_active: bool = True
    must_change_password: bool = False
    created_at: datetime
    last_login_at: datetime | None = None
    last_login_ip: str | None = None
    recipient: UserRecipientPublic | None = None


class UserUpdate(BaseModel):
    """Request model for updating a user (admin-only).

    Note: username is required for PUT semantics. For partial updates,
    a PATCH endpoint with optional fields would be more appropriate.
    """

    username: str = Field(min_length=1, max_length=64)
    is_admin: bool = False
    can_close_alerts: bool = False
    new_password: str | None = Field(default=None, min_length=PASSWORD_MIN_LENGTH, max_length=PASSWORD_MAX_LENGTH)
    # Omitted: the recipient stays as it is. Present: saved in the same transaction as the user.
    recipient: UserRecipientConfig | None = None

    @field_validator("username", mode="after")
    @classmethod
    def _username_nonblank(cls, v: str) -> str:
        return _normalize_nonblank_username(v)


class LoginRequest(BaseModel):
    """Request body for user login."""

    # Same caps as UserCreate; no minimum, so legacy short credentials still log in.
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=PASSWORD_MAX_LENGTH)
    # Honeypot: hidden in the login form; humans never fill it (see api/users.py).
    contact_reference: str = Field(default="", max_length=1024, repr=False)
    form_proof: str = Field(default="", max_length=128, repr=False)

    @field_validator("username")
    @classmethod
    def _username_normalized(cls, v: str) -> str:
        return normalize_username(v)


class PasswordChangeRequest(BaseModel):
    """Request body for changing a user's password."""

    current_password: str = Field(min_length=PASSWORD_MIN_LENGTH, max_length=PASSWORD_MAX_LENGTH)
    new_password: str = Field(min_length=PASSWORD_MIN_LENGTH, max_length=PASSWORD_MAX_LENGTH)


class RequiredPasswordChangeRequest(BaseModel):
    """Mandatory password change after a bootstrap or admin-reset login.

    The session already authenticates the user, so the temporary password is
    not re-entered; only the new password is required.
    """

    new_password: str = Field(min_length=PASSWORD_MIN_LENGTH, max_length=PASSWORD_MAX_LENGTH)


class TokenResponse(BaseModel):
    """Token response returned after successful authentication."""

    access_token: str
    token_type: str = "bearer"  # noqa: S105 - OAuth token-type label, not a secret
    expires_at: datetime
    must_change_password: bool = False


@dataclass(frozen=True)
class PasswordHash:
    """Parsed representation of a stored password hash."""

    algo: str
    iterations: int
    salt_b64: str
    hash_b64: str

    def to_storage(self) -> str:
        return f"{self.algo}${self.iterations}${self.salt_b64}${self.hash_b64}"

    @classmethod
    def from_storage(cls, value: str) -> PasswordHash:
        try:
            algo, iter_s, salt_b64, hash_b64 = value.split("$", 3)
            return cls(algo=algo, iterations=int(iter_s), salt_b64=salt_b64, hash_b64=hash_b64)
        except ValueError, AttributeError:
            raise ValueError("Invalid password hash format") from None


def _b64(data: bytes) -> str:
    """Encode bytes to URL-safe base64 without padding."""
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(value: str) -> bytes:
    """Decode URL-safe base64, returning b"" on invalid input."""
    try:
        pad = "=" * ((4 - (len(value) % 4)) % 4)
        return base64.urlsafe_b64decode((value + pad).encode("ascii"))
    except Exception:  # noqa: BLE001 - fail-closed security check: malformed input returns a safe negative, never raises
        return b""


def hash_password(password: str, *, iterations: int = 300_000) -> str:
    """Hash a plaintext password using PBKDF2-HMAC-SHA256.

    Args:
            password: Plaintext password to hash
            iterations: Number of PBKDF2 iterations (default: 300,000)

    Returns:
            Stored hash in format: algo$iterations$salt_b64$hash_b64
    """
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    ph = PasswordHash(algo="pbkdf2_sha256", iterations=iterations, salt_b64=_b64(salt), hash_b64=_b64(dk))
    return ph.to_storage()


def verify_password(password: str, stored: str) -> bool:
    """Verify a plaintext password against a stored hash.

    Args:
            password: Plaintext password to verify
            stored: Stored hash in format algo$iterations$salt_b64$hash_b64

    Returns:
            True if password matches, False otherwise
    """
    try:
        ph = PasswordHash.from_storage(stored)
    except ValueError:
        return False

    # Timing-safe algorithm comparison
    if not hmac.compare_digest(ph.algo, "pbkdf2_sha256"):
        return False

    salt = _unb64(ph.salt_b64)
    if not salt:
        return False

    try:
        expected = _unb64(ph.hash_b64)
        if not expected:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ph.iterations)
        return hmac.compare_digest(expected, actual)
    except Exception:  # noqa: BLE001 - fail-closed security check: malformed input returns a safe negative, never raises
        return False


def new_token(
    *, sliding_expiry_minutes: int = 60 * 6, max_expiry_minutes: int = 60 * 24
) -> tuple[str, datetime, datetime]:
    """Generate a new opaque token with sliding and maximum expiry timestamps.

    Args:
            sliding_expiry_minutes: Minutes until token expires (renewable on each use)
            max_expiry_minutes: Absolute maximum lifetime from creation

    Returns:
            Tuple of (token, sliding_expires_at, max_expires_at)
    """
    token = secrets.token_urlsafe(32)
    now = datetime.now(tz=UTC)
    sliding_expires_at = now + timedelta(minutes=sliding_expiry_minutes)
    max_expires_at = now + timedelta(minutes=max_expiry_minutes)
    return token, sliding_expires_at, max_expires_at


def hash_token(token: str) -> str:
    """Hash a token using HMAC-SHA256 with an HKDF-derived pepper.

    The pepper is derived from the primary key using HKDF, providing
    additional security beyond standard hashing. Tokens are never stored
    in plaintext, only their HMAC hashes.

    Args:
            token: Plaintext token to hash

    Returns:
            Hex-encoded HMAC-SHA256 hash
    """
    return hmac.new(get_primary_key(), token.encode("utf-8"), hashlib.sha256).hexdigest()
