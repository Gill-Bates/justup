#!/usr/bin/env python3
#
# app/utils/version.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Version and build information for justUp!.

pyproject.toml is the single source of truth for the version: the release
workflow checks the git tag against it, and the image bundles it.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from gillbates_github_release_checker import project_version

APP_NAME = "justUp!"
_PROJECT_ROOT = Path(__file__).absolute().parent.parent.parent
_DIST_NAME = "justup"  # pyproject distribution name, for the installed fallback


@lru_cache(maxsize=1)
def get_version() -> str:
    """Version from pyproject.toml, then installed distribution metadata, then 'dev'."""
    return project_version(_PROJECT_ROOT / "pyproject.toml", distribution=_DIST_NAME) or "dev"


@lru_cache(maxsize=1)
def get_build_info() -> str:
    """Build info (git commit) from the optional BUILD_INFO file, or 'dev'."""
    try:
        return (_PROJECT_ROOT / "BUILD_INFO").read_text(encoding="utf-8").strip() or "dev"
    except OSError, UnicodeDecodeError:
        return "dev"


VERSION = get_version()
BUILD_INFO = get_build_info()
