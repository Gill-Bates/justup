#!/usr/bin/env python3
#
# tests/test_dummy_dbs.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Publication and failure handling for disposable database generation."""

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location("make_dummy_dbs", Path(__file__).parents[1] / "tools/make-dummy-dbs.py")
tool = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tool)


def test_failed_generation_keeps_existing_files_and_publishes_no_database(tmp_path, monkeypatch):
    sqlite_dir = tmp_path / "sqlite"
    sqlite_dir.mkdir()
    sentinel = sqlite_dir / "existing.txt"
    sentinel.write_text("keep")

    def fail(stage):
        (stage / "partial").write_text("unfinished")
        raise sqlite3.OperationalError("injected failure")

    monkeypatch.setattr(tool, "_make_baseline", fail)
    monkeypatch.setattr(sys, "argv", ["make-dummy-dbs.py", "baseline", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        tool.main()
    assert exc.value.code == 1
    assert sentinel.read_text() == "keep"
    assert list(sqlite_dir.iterdir()) == [sentinel]


def test_publication_never_overwrites_a_database_created_during_generation(tmp_path, monkeypatch):
    target = tmp_path / "sqlite" / "justup.db"

    def concurrent_create(stage):
        staged = stage / "generated.db"
        staged.write_text("generated")
        target.write_text("existing")
        return staged

    monkeypatch.setattr(tool, "_make_baseline", concurrent_create)
    monkeypatch.setattr(sys, "argv", ["make-dummy-dbs.py", "baseline", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        tool.main()
    assert exc.value.code == 1
    assert target.read_text() == "existing"
