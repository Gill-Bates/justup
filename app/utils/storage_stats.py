#!/usr/bin/env python3
#
# app/utils/storage_stats.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Storage statistics for the application database and package-owned metric stores."""

from __future__ import annotations

import re
import stat
from contextlib import suppress
from pathlib import Path

from gillbates_tsdb_sqlite import TS_MAX, Reducer, open_store

from ..db.tsdb import file_user


def compute_storage_stats(db_path: Path, tsdb_dir: Path) -> dict[str, int]:
    """Return file sizes and retained raw-point counts through the package API.

    Compression savings are unavailable in the package API and remain zero, not an estimate.
    This performs blocking I/O and must run in a worker thread.
    """
    sql_size_bytes = 0
    # In WAL mode recent writes live in the -wal file until checkpointed; -shm is the shared index.
    for suffix in ("", "-wal", "-shm"):
        with suppress(OSError):
            sql_size_bytes += Path(f"{db_path}{suffix}").stat().st_size
    tsdb_size_bytes = 0
    total_points = 0
    try:
        stores = sorted(tsdb_dir.iterdir())
    except FileNotFoundError:
        stores = []
    for path in stores:
        if re.fullmatch(r"target-[1-9][0-9]*\.db", path.name) is not None:
            if not stat.S_ISREG(path.lstat().st_mode):
                continue
            with file_user(tsdb_dir), open_store(path, read_only=True, create=False) as store:
                for series in store.list_series():
                    total_points += sum(
                        bucket.count
                        for bucket in store.aggregate(
                            series.series_id, 0, TS_MAX, bucket_us=3_600_000_000, reducer=Reducer.COUNT
                        )
                    )
            for suffix in ("", "-wal", "-shm"):
                with suppress(FileNotFoundError):
                    tsdb_size_bytes += Path(f"{path}{suffix}").stat().st_size

    return {
        "sql_size_bytes": sql_size_bytes,
        "tsdb_size_bytes": tsdb_size_bytes,
        "total_points": total_points,
        "tsdb_saved_bytes": 0,
    }
