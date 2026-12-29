#!/usr/bin/env python3
#
# app/models/settings.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Pydantic models for application settings stored in the database."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from ..utils.constants import (
    DEFAULT_ONLINE_GEO_FALLBACK_ENABLED,
    DEFAULT_PDF_EXPORT_ENABLED,
    DEFAULT_SMTP_USE_TLS,
    PROVIDER_LOOKUP_CACHE_TTL_DEFAULT,
    PROVIDER_LOOKUP_CACHE_TTL_MAX,
    PROVIDER_LOOKUP_CACHE_TTL_MIN,
    QUALITY_MIN_SCORE_DEFAULT,
    QUALITY_RTT_THRESHOLD_MS_DEFAULT,
    RATE_LIMIT_AUTH_DEFAULT,
    RATE_LIMIT_PATTERN,
    SESSION_MAX_DAYS_DEFAULT,
    SESSION_MAX_DAYS_MAX,
    SESSION_MAX_DAYS_MIN,
    VALID_PDF_PAGE_SIZES,
)
from .recipients import E164_PATTERN

# Shared by the read model and the patch model so both accept the same values.
_THEME_PATTERN = "^(system|light|dark)$"
_PDF_PAGE_SIZE_PATTERN = "^(" + "|".join(sorted(VALID_PDF_PAGE_SIZES)) + ")$"


class Settings(BaseModel):
    """Full settings payload returned by the settings API."""

    signal_enabled: bool = Field(default=False, description="Global on/off switch for Signal alerting")
    show_utc_times: bool = False
    use_utc_dashboard: bool = False
    use_utc_email: bool = False
    use_utc_signal: bool = False
    use_utc_pdf: bool = False
    geoip_auto_update: bool = Field(default=True, description="Auto-update GeoLite2 database on startup")
    theme: str = Field(default="system", pattern=_THEME_PATTERN, description="UI theme")
    last_backup_at: str | None = Field(default=None, description="ISO timestamp of last backup")
    public_hostname: str = Field(default="", description="Bare hostname or IP used for https links in notifications")
    auth_disabled: bool = Field(
        default=False, description="True when 'Require Authentication' is OFF (public access); inverse of that switch"
    )
    pdf_page_size: str = Field(default="a4", pattern=_PDF_PAGE_SIZE_PATTERN, description="PDF report paper size")
    pdf_export_enabled: bool = Field(
        default=DEFAULT_PDF_EXPORT_ENABLED, description="PDF export available; when off, every PDF endpoint refuses"
    )
    session_max_days: int = Field(
        default=SESSION_MAX_DAYS_DEFAULT,
        ge=SESSION_MAX_DAYS_MIN,
        le=SESSION_MAX_DAYS_MAX,
        description="Absolute session lifetime in days, counted from login",
    )
    rate_limit_auth: str = Field(default=RATE_LIMIT_AUTH_DEFAULT, description="Login/auth rate limit, e.g. 10/minute")
    quality_targets: str = Field(default="", description="Comma-separated quality probe targets; empty = defaults")
    quality_min_score: int = Field(default=QUALITY_MIN_SCORE_DEFAULT, ge=0, le=100)
    quality_rtt_threshold_ms: int = Field(default=QUALITY_RTT_THRESHOLD_MS_DEFAULT, ge=1, le=10000)
    provider_lookup_enabled: bool = True
    online_geo_fallback_enabled: bool = Field(
        default=DEFAULT_ONLINE_GEO_FALLBACK_ENABLED,
        description="Allow online geolocation (ip-api / ipwho.is) when GeoLite2 is not precise enough",
    )
    provider_lookup_cache_ttl_seconds: int = Field(
        default=PROVIDER_LOOKUP_CACHE_TTL_DEFAULT,
        ge=PROVIDER_LOOKUP_CACHE_TTL_MIN,
        le=PROVIDER_LOOKUP_CACHE_TTL_MAX,
    )
    ip_api_key_set: bool = Field(default=False, description="Whether an ip-api key is stored (value is never returned)")
    # SMTP: non-secret values only (admin-only endpoint). The password is reduced to a flag.
    smtp_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int | None = None
    smtp_from: str = ""
    smtp_user: str = ""
    smtp_use_tls: bool = Field(
        default=DEFAULT_SMTP_USE_TLS, description="Effective STARTTLS requirement; true unless explicitly stored false"
    )
    smtp_password_set: bool = Field(default=False, description="Whether an SMTP password is stored (never returned)")


class SettingsUpdate(BaseModel):
    """Patch payload for updating settings.

    Unknown fields are rejected (``extra="forbid"``) so a stale client that still sends the
    removed POP refresh fields gets a 422 instead of having them silently accepted.
    """

    model_config = ConfigDict(extra="forbid")

    signal_enabled: bool | None = None
    signal_api_sender_number: str | None = Field(
        default=None,
        max_length=32,
        pattern=E164_PATTERN,
        description="Signal sender phone number (E.164 format)",
    )
    show_utc_times: bool | None = None
    use_utc_dashboard: bool | None = None
    use_utc_email: bool | None = None
    use_utc_signal: bool | None = None
    use_utc_pdf: bool | None = None
    geoip_auto_update: bool | None = None
    theme: str | None = Field(default=None, pattern=_THEME_PATTERN)
    public_hostname: str | None = Field(default=None, max_length=300)  # validated in the PATCH handler
    pdf_page_size: str | None = Field(default=None, pattern=_PDF_PAGE_SIZE_PATTERN)
    pdf_export_enabled: bool | None = None
    session_max_days: int | None = Field(default=None, ge=SESSION_MAX_DAYS_MIN, le=SESSION_MAX_DAYS_MAX)
    rate_limit_auth: str | None = Field(default=None, pattern=RATE_LIMIT_PATTERN)
    quality_targets: str | None = Field(default=None, max_length=2000)
    quality_min_score: int | None = Field(default=None, ge=0, le=100)
    quality_rtt_threshold_ms: int | None = Field(default=None, ge=1, le=10000)
    provider_lookup_enabled: bool | None = None
    online_geo_fallback_enabled: bool | None = None  # the legacy name online_geo_enabled stays rejected (422)
    provider_lookup_cache_ttl_seconds: int | None = Field(
        default=None, ge=PROVIDER_LOOKUP_CACHE_TTL_MIN, le=PROVIDER_LOOKUP_CACHE_TTL_MAX
    )
    ip_api_key: str | None = Field(default=None, max_length=256)  # write-only; empty string clears
    # auth_disabled is intentionally omitted and requires a dedicated endpoint.
    # downsample_enabled was removed: rollups and compression always run (stale clients get a 422).
    # metrics_timeout_minutes was removed: set down_alert_delay_minutes per target (stale clients get a 422).
    # pop_refresh_interval_seconds / pop_refresh_initial_delay_seconds were removed: POP refresh is
    # self-managed from the pop_import_runs history (stale clients get a 422).

    # SMTP Email settings
    smtp_enabled: bool | None = None
    smtp_host: str | None = Field(default=None, max_length=255)
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_user: str | None = Field(default=None, max_length=255)
    smtp_password: str | None = Field(default=None, max_length=512)
    smtp_use_tls: StrictBool | None = None  # only a JSON boolean; "off"/0/"no" must not switch encryption off
    smtp_from: str | None = Field(default=None, max_length=320)

    @field_validator("signal_api_sender_number", mode="before")
    @classmethod
    def _blank_sender_is_none(cls, v):
        return None if isinstance(v, str) and not v.strip() else v
