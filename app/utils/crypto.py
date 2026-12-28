#!/usr/bin/env python3
#
# app/utils/crypto.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Internally managed encryption and domain-separated keys for stored secrets."""

from __future__ import annotations

import base64
import hmac
import logging
import sqlite3
from contextlib import closing
from threading import Lock

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from gillbates_sqlite_toolkit import SqliteToolkitError, connect, create_key, key_id, read_key

from .config import load_config

_log = logging.getLogger(__name__)
_fernet_lock = Lock()
_primary_lock = Lock()
_fernet_instance: Fernet | None = None
_primary_key: bytes | None = None
_cached_key: bytes | None = None
KEY_FILENAME = "encryption-key"


class MissingEncryptionKeyError(ValueError):
    """The persistent encryption key is unavailable or differs from its stored identity."""


def _get_encryption_keys() -> list[bytes]:
    cfg = load_config()
    directory = cfg.data_dir / "crypto"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(connect(directory / "key-state.db")) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS key_state "
                    "(id INTEGER PRIMARY KEY CHECK (id = 1), fingerprint TEXT NOT NULL) STRICT"
                )
                row = conn.execute("SELECT fingerprint FROM key_state WHERE id = 1").fetchone()
                path = directory / KEY_FILENAME
                if row is None:
                    if cfg.db_path.exists():
                        raise MissingEncryptionKeyError("Encryption identity is missing for an existing installation")
                    key = create_key(path)
                    conn.execute("INSERT INTO key_state VALUES (1, ?)", (key_id(key),))
                else:
                    key = read_key(path)
                    if not hmac.compare_digest(key_id(key), row[0]):
                        raise MissingEncryptionKeyError("Encryption key does not match the installation identity")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
    except (SqliteToolkitError, OSError, sqlite3.Error) as exc:
        raise MissingEncryptionKeyError("Persistent encryption key is missing, unsafe or inaccessible") from exc
    return [base64.urlsafe_b64encode(key)]


def validate_encryption_key() -> None:
    """Create the key on first boot or verify the installation's existing key."""
    _get_encryption_keys()
    _log.debug("Persistent encryption key validated")


def get_primary_key() -> bytes:
    """Return the installation's domain-separated token-hashing key."""
    global _primary_key
    base_key = _get_encryption_keys()[0]
    with _primary_lock:
        _primary_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"upmon-hmac-pepper").derive(base_key)
        return _primary_key


def derive_domain_keys(info: bytes) -> list[bytes]:
    """Return the installation key derived for the specified purpose."""
    return [HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(_get_encryption_keys()[0])]


def _get_fernet() -> Fernet:
    global _fernet_instance, _cached_key
    key = _get_encryption_keys()[0]
    with _fernet_lock:
        if _fernet_instance is None or _cached_key != key:
            _fernet_instance = Fernet(key)
            _cached_key = key
        return _fernet_instance


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a stored secret using the installation's persistent key."""
    if not plaintext:
        return ""
    ciphertext = _get_fernet().encrypt(plaintext.encode("utf-8"))
    return f"enc${ciphertext.decode('ascii')}"


def decrypt_secret(stored: str) -> str:
    """Decrypt an authenticated secret; reject unsupported or corrupted input."""
    if not stored:
        return ""
    if not stored.startswith("enc$"):
        raise ValueError("Secret uses an unsupported format")
    try:
        return _get_fernet().decrypt(stored[4:].encode("utf-8")).decode("utf-8")
    except InvalidToken:
        raise ValueError("Failed to decrypt secret: wrong key or corrupted data") from None


def reset_fernet_cache() -> None:
    """Discard derived values; the next operation still verifies the persistent key."""
    global _fernet_instance, _primary_key, _cached_key
    with _fernet_lock:
        _fernet_instance = None
        _cached_key = None
    with _primary_lock:
        _primary_key = None
