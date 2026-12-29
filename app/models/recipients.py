#!/usr/bin/env python3
#
# app/models/recipients.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Pydantic models for alert recipients."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

# Create and update must accept exactly the same numbers.
E164_PATTERN = r"^\+[1-9]\d{7,14}$"
_E164_PATTERN = E164_PATTERN


class RecipientFields(BaseModel):
    """Fields every recipient shape shares; a user-bound recipient may have no channel at all."""

    name: str = Field(min_length=1, max_length=100, description="Display name for the recipient")
    phone: str | None = Field(
        default=None, max_length=32, pattern=_E164_PATTERN, description="Phone number in E.164 format"
    )
    email: EmailStr | None = Field(default=None, description="Email address")
    is_enabled: bool = Field(default=True, description="Whether alerts are sent to this recipient")
    enable_for_all_targets: bool = Field(
        default=False,
        description="Assigned to every existing target and automatically to every future target",
    )


class RecipientBase(RecipientFields):
    """Standalone recipient: at least one contact channel is required."""

    @model_validator(mode="after")
    def at_least_one_channel(self):
        """Ensure at least one contact method is provided."""
        if not self.phone and not self.email:
            raise ValueError("At least one of phone or email must be set")
        return self


class RecipientCreate(RecipientBase):
    """Request model for creating a recipient."""


class RecipientUpdate(BaseModel):
    """Request model for partially updating a recipient.

    Note: Setting both phone and email to empty/null is prevented by the API layer,
    which checks the final state after applying the update to the existing recipient.
    """

    name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=32, pattern=E164_PATTERN)
    email: EmailStr | None = Field(default=None)
    is_enabled: bool | None = None
    enable_for_all_targets: bool | None = None

    @field_validator("phone", "email", mode="before")
    @classmethod
    def _blank_is_none(cls, v):
        return None if isinstance(v, str) and not v.strip() else v

    @model_validator(mode="after")
    def _reject_null_required_fields(self):
        nulls = [
            f
            for f in ("name", "is_enabled", "enable_for_all_targets")
            if f in self.model_fields_set and getattr(self, f) is None
        ]
        if nulls:
            raise ValueError(f"null is not allowed for: {', '.join(nulls)}")
        return self


class TargetBrief(BaseModel):
    """Minimal target info for recipient badges."""

    id: int
    name: str


class RecipientPublic(RecipientFields):
    """Public recipient model including assigned targets.

    A recipient of an application user may have no channel, so the channel rule of RecipientBase does not apply.
    ``is_user_linked`` neither names nor identifies the user: the list is readable by every signed-in user.
    """

    id: int
    is_user_linked: bool = Field(default=False, description="Bound to an application user; cannot be deleted alone")
    created_at: datetime
    updated_at: datetime
    targets: list[TargetBrief] = Field(default_factory=list, description="Targets assigned to this recipient")


class RecipientResponse(BaseModel):
    """Response model for recipient operations with optional warnings."""

    recipient: RecipientPublic
    warnings: list[str] = Field(
        default_factory=list, description="Non-fatal warnings (e.g., phone not registered with Signal)"
    )


class RecipientTestRequest(BaseModel):
    """Request body for sending a test message to a recipient's saved channels."""

    channel: Literal["signal", "email", "all"] = "all"


class RecipientTestChannelResult(BaseModel):
    """Outcome of queueing one test message (``state`` is ``queued`` or ``error``)."""

    channel: Literal["signal", "email"]
    state: Literal["queued", "error"]
    message: str
    queue_id: int | None = None
    status_code: int | None = Field(default=None, description="HTTP-like code explaining an error state")


class RecipientTestResponse(BaseModel):
    """Per-channel results of a test request."""

    results: list[RecipientTestChannelResult]


class RecipientTestStatus(BaseModel):
    """Delivery state of one queued test message."""

    channel: Literal["signal", "email"]
    state: Literal["pending", "sent", "failed"]
    message: str
