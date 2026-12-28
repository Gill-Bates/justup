#!/usr/bin/env python3
#
# app/utils/deps.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""FastAPI dependency helpers."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

from fastapi import Request

from ..db import sqlite as sqlite_db


def get_conn(request: Request) -> Generator:
    """Yield a per-request SQLite connection."""
    conn = sqlite_db.connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        sqlite_db.close_connection(conn)


def get_tsdb_dir(request: Request) -> Path:
    """Central helper to get TSDB directory from app state."""
    return request.app.state.tsdb_dir
