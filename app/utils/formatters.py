#!/usr/bin/env python3
#
# app/utils/formatters.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Formatting and normalization helpers for UI/API payloads."""

import json
import sqlite3
from datetime import datetime
from typing import Any


def normalize_datetime(val: Any) -> datetime | None:
    """Normalize datetime from DB (may be str or datetime)."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return val
    if isinstance(val, str):
        if not val:
            return None
        try:
            return datetime.fromisoformat(val)
        except ValueError:
            return None
    return None


def format_duration(seconds: int | None) -> str | None:
    """Format a duration (in seconds) into a short human-readable string."""
    if seconds is None:
        return None
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    hours = seconds // 3600
    mins = (seconds % 3600) // 60
    return f"{hours}h {mins}m"


def row_to_alert_dict(row: sqlite3.Row) -> dict[str, Any]:
    """
    Convert alert row to standardized dict.
    Handles type normalization and JSON parsing for recipients.
    Includes both raw datetimes and formatted strings for UI.
    """
    recipients: list[str] = []
    if row["recipients_notified"]:
        try:
            recipients = json.loads(row["recipients_notified"])
        except json.JSONDecodeError, TypeError:
            recipients = []

    started_at = normalize_datetime(row["started_at"])
    ended_at = normalize_datetime(row["ended_at"])
    acknowledged_at = normalize_datetime(row["acknowledged_at"])

    duration_seconds = int(row["duration_seconds"]) if row["duration_seconds"] is not None else None

    return {
        "id": str(row["id"]),
        "target_id": int(row["target_id"]),
        "target_name": str(row["target_name"]),
        "failed_service": str(row["failed_service"]),
        "status": row["status"],
        "active_incident": bool(row["active_incident"]),
        "started_at": started_at,
        "started_at_iso": started_at.isoformat() if started_at else None,
        "started_at_formatted": started_at.strftime("%Y-%m-%d %H:%M") if started_at else "",
        "ended_at": ended_at,
        "ended_at_iso": ended_at.isoformat() if ended_at else None,
        "duration_seconds": duration_seconds,
        "duration_formatted": format_duration(duration_seconds),
        "recipients_notified": recipients,
        "is_acknowledged": bool(row["is_acknowledged"]),
        "acknowledged_by": row["acknowledged_by"],
        "acknowledged_at": acknowledged_at,
        "acknowledged_at_iso": acknowledged_at.isoformat() if acknowledged_at else None,
    }


def format_percent(value: float | None) -> str:
    """Format a generic percentage value cleanly (not for availability, see ``format_availability``).

    100.0 or >= 99.95 -> "100%" (rounds up visually)
    >= 10             -> "xx.x%" (1 decimal place)
    < 10              -> "x.xx%" (2 decimal places)
    None              -> "–"
    """
    if value is None:
        return "–"
    if value >= 99.95:
        return "100%"
    if value >= 10:
        return f"{value:.1f}%"
    return f"{value:.2f}%"


# Highest availability shown for a measurement series that had at least one failed or missing check.
AVAILABILITY_IMPERFECT_CEILING_PCT = 99.99


def format_availability(value: float | None) -> str:
    """Format an availability percentage; anything below a perfect 100.0 never displays as "100%".

    Like ``format_percent`` otherwise, but a value in [99.95, 100) is capped at "99.99%" because the
    series contained a failed or incomplete check. Exactly 100.0 stays "100%"; None gives "–".
    """
    if value is None:
        return "–"
    if value >= 100:
        return "100%"
    if value >= 99.95:  # would round to "100%" in format_percent
        return f"{AVAILABILITY_IMPERFECT_CEILING_PCT:.2f}%"
    return format_percent(value)


def format_compact_count(value: int) -> str:
    """Format dashboard counts with short K/M suffixes."""
    if value < 1000:
        return str(value)
    for divisor, suffix in ((1_000_000, "M"), (1_000, "K")):
        if value >= divisor:
            tenths = (value * 10 + divisor // 2) // divisor
            if tenths >= 10_000 and suffix == "K":
                return "1M"
            return f"{tenths / 10:g}{suffix}"
    return str(value)
