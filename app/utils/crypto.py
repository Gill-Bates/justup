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
import os
import sqlite3
import stat
from contextlib import closing, contextmanager, suppress
from pathlib import Path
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


@contextmanager
def _key_directory(data_dir: Path):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory = os.open("/", flags)
    try:
        for part in (*data_dir.absolute().parts[1:], "crypto"):
            info = os.fstat(directory)
            root_sticky = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
            if info.st_uid not in (0, os.geteuid()) or (info.st_mode & 0o022 and not root_sticky):
                raise MissingEncryptionKeyError("Encryption directory has an untrusted parent")
            with suppress(FileExistsError):
                os.mkdir(part, mode=0o700, dir_fd=directory)
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise MissingEncryptionKeyError("Encryption directory must be private and service-owned")
        yield directory
    finally:
        os.close(directory)


def _get_encryption_keys() -> list[bytes]:
    try:
        cfg = load_config(create_directories=False)
        with _key_directory(cfg.data_dir) as directory:
            descriptor = os.open(
                "key-state.db",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                0o600,
                dir_fd=directory,
            )
            try:
                info = os.fstat(descriptor)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_nlink != 1
                ):
                    raise MissingEncryptionKeyError("Encryption identity file is unsafe")
            finally:
                os.close(descriptor)
            # The pinned private directory owns SQLite's reopen and side-file creation.
            with closing(connect(f"/proc/self/fd/{directory}/key-state.db", path_policy="off")) as conn:
                key = _load_key(conn, directory, cfg.db_path)
    except (SqliteToolkitError, OSError, sqlite3.Error) as exc:
        raise MissingEncryptionKeyError("Persistent encryption key is missing, unsafe or inaccessible") from exc
    return [base64.urlsafe_b64encode(key)]


def _load_key(conn: sqlite3.Connection, directory: int, db_path: Path) -> bytes:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS key_state "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), fingerprint TEXT NOT NULL) STRICT"
        )
        row = conn.execute("SELECT fingerprint FROM key_state WHERE id = 1").fetchone()
        if row is None:
            if db_path.exists():
                raise MissingEncryptionKeyError("Encryption identity is missing for an existing installation")
            key = create_key(KEY_FILENAME, dir_fd=directory)
            conn.execute("INSERT INTO key_state VALUES (1, ?)", (key_id(key),))
        else:
            key = read_key(KEY_FILENAME, dir_fd=directory)
            if not hmac.compare_digest(key_id(key), row[0]):
                raise MissingEncryptionKeyError("Encryption key does not match the installation identity")
        conn.commit()
        return key
    except BaseException:
        conn.rollback()
        raise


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
