#!/usr/bin/env python3
#
# app/utils/backup_encryption.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Password-encrypted backup boundary using the shared auth-toolkit file format."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from types import ModuleType

from .backup import MAX_BACKUP_UPLOAD_BYTES, BackupError

BACKUP_PURPOSE = "justup-backup"
BACKUP_SUFFIX = ".jupbackup"
_HEADER_AND_TAG_BYTES = 57
MAX_ARCHIVE_BYTES = MAX_BACKUP_UPLOAD_BYTES - _HEADER_AND_TAG_BYTES
_operation_lock = threading.Lock()


class BackupEncryptionUnavailableError(BackupError):
    """A required encryption capability or bounded worker is unavailable."""


def validate_password(password: str, *, creating: bool = False) -> None:
    """Validate exact UTF-8 input without changing the password's bytes."""
    try:
        size = len(password.encode("utf-8"))
    except UnicodeError as exc:
        raise BackupError("Backup password must be valid UTF-8.") from exc
    if not 1 <= size <= 1024 or (creating and len(password) < 12):
        raise BackupError("Backup password must have at least 12 characters and at most 1024 UTF-8 bytes.")


def encryption_backend() -> ModuleType:
    """Require the released encryption extra; never substitute a local implementation."""
    try:
        return import_module("gillbates_auth_toolkit.password_encryption")
    except ImportError as exc:
        raise BackupEncryptionUnavailableError(
            "Backup encryption is unavailable. Install the auth-toolkit release with its encryption extra."
        ) from exc


@contextmanager
def _operation() -> Iterator[ModuleType]:
    backend = encryption_backend()
    if not _operation_lock.acquire(blocking=False):
        raise BackupEncryptionUnavailableError("Backup encryption is busy. Please try again later.")
    try:
        yield backend
    finally:
        _operation_lock.release()


def encrypt_archive(source: Path, destination: Path, password: str) -> None:
    """Encrypt a private completed archive without replacing an existing output."""
    with _operation() as backend:
        try:
            backend.encrypt_file(
                source, destination, password=password, purpose=BACKUP_PURPOSE, max_bytes=MAX_ARCHIVE_BYTES
            )
        except backend.PasswordEncryptionError as exc:
            raise BackupError("Backup encryption failed or the archive exceeds the size limit.") from exc


def decrypt_archive(source: Path, destination: Path, password: str) -> None:
    """Release an authenticated archive before any validation or live-state mutation."""
    with _operation() as backend:
        try:
            backend.decrypt_file(
                source, destination, password=password, purpose=BACKUP_PURPOSE, max_bytes=MAX_ARCHIVE_BYTES
            )
        except backend.PasswordEncryptionError as exc:
            raise BackupError("Backup password is incorrect or the encrypted backup is invalid.") from exc
