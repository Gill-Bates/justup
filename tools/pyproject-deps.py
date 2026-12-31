#!/usr/bin/env python3
#
# tools/pyproject-deps.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Print dependencies declared in pyproject.toml, one per line.

pyproject.toml is the single dependency manifest. CI pipelines call this to
materialise a requirements file for a given dependency set without adding a
second source of truth.

Usage:
    pyproject-deps.py                             # print [project.dependencies]
    pyproject-deps.py <extra>                     # print [project.optional-dependencies.<extra>]
    pyproject-deps.py [extra] --locked            # verify gillbates-* pins against uv.lock
    pyproject-deps.py [extra] --gillbates-hashes <arch>  # print SHA-256-locked gillbates-* wheels

The output is requirements.txt-formatted (one requirement specifier per line)
and is written to stdout, so callers redirect it into a file.
"""

from __future__ import annotations

import re
import sys
import tomllib
from contextlib import redirect_stdout
from pathlib import Path

AUTHOR = "Gill-Bates"
HELP_URL = "https://github.com/Gill-Bates/justup/tree/main/.github/workflows"
GILLBATES_INDEX_URL = "https://gill-bates.github.io/python-wheels/simple/"
WHEEL_ARCHES = ("x86_64", "aarch64")
_PINNED_DEP = re.compile(r"^([A-Za-z0-9._-]+)==([^;\s]+)(?:\s*;.*)?$")


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _load_pyproject() -> dict:
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    if not pyproject.is_file():
        sys.exit(f"error: {pyproject} not found")
    with pyproject.open("rb") as fh:
        return tomllib.load(fh)


def _gillbates_lock_entries(lock: Path) -> dict[str, dict]:
    with lock.open("rb") as handle:
        packages = tomllib.load(handle)["package"]
    entries: dict[str, dict] = {}
    for package in packages:
        name = _normalize(package["name"])
        if not name.startswith("gillbates-"):
            continue
        source = package.get("source", {})
        if source != {"registry": GILLBATES_INDEX_URL}:
            raise ValueError(f"{name} must come from {GILLBATES_INDEX_URL}, got {source!r}")
        if name in entries:
            raise ValueError(f"Multiple locked entries for {name}")
        entries[name] = package
    return entries


def _parse_gillbates_pin(dep: str) -> tuple[str, str]:
    match = _PINNED_DEP.fullmatch(dep)
    if not match:
        raise ValueError(f"Expected exact version pin for gillbates package, got {dep!r}")
    return _normalize(match.group(1)), match.group(2)


def locked_dependencies(deps: list[str], lock: Path) -> list[str]:
    entries = _gillbates_lock_entries(lock)
    for dep in deps:
        if " @ " in dep:
            raise ValueError(f"Direct URL requirement is not allowed: {dep}")
        if not _normalize(dep.split("==", 1)[0]).startswith("gillbates-"):
            continue
        name, version = _parse_gillbates_pin(dep)
        package = entries.get(name)
        if package is None:
            raise ValueError(f"No locked entry for {name}")
        if package.get("version") != version:
            raise ValueError(f"Locked version mismatch for {name}: manifest {version}, lock {package.get('version')}")
    return deps


def gillbates_hash_requirements(deps: list[str], lock: Path, arch: str) -> list[str]:
    if arch not in WHEEL_ARCHES:
        raise ValueError(f"Unsupported wheel architecture {arch!r}; expected one of {', '.join(WHEEL_ARCHES)}")
    entries = _gillbates_lock_entries(lock)
    marker = f"-cp314-cp314-manylinux_2_28_{arch}.whl"
    resolved = []
    for dep in deps:
        if " @ " in dep:
            raise ValueError(f"Direct URL requirement is not allowed: {dep}")
        if not _normalize(dep.split("==", 1)[0]).startswith("gillbates-"):
            continue
        name, version = _parse_gillbates_pin(dep)
        package = entries.get(name)
        if package is None or package.get("version") != version:
            raise ValueError(f"Locked gillbates entry missing or version mismatch for {name}=={version}")
        matches = [
            wheel
            for wheel in package.get("wheels", [])
            if wheel.get("url", "").endswith(marker) and re.fullmatch(r"sha256:[0-9a-f]{64}", wheel.get("hash", ""))
        ]
        if len(matches) != 1:
            raise ValueError(f"Expected exactly one SHA-256 wheel for {name}=={version} ({arch}), got {len(matches)}")
        resolved.append(f"{name}=={version} --hash={matches[0]['hash']}")
    return resolved


def main(argv: list[str]) -> int:
    from pipeline_common import log, print_header

    with redirect_stdout(sys.stderr):
        print_header(Path(__file__), __doc__ or "", AUTHOR, HELP_URL)
    usage = "Usage: pyproject-deps.py [extra] [--locked | --gillbates-hashes <x86_64|aarch64>]"
    locked = False
    wheel_arch: str | None = None
    extras: list[str] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--locked" and not locked and wheel_arch is None:
            locked = True
        elif arg == "--gillbates-hashes" and wheel_arch is None and not locked and index + 1 < len(argv):
            index += 1
            wheel_arch = argv[index]
        elif arg.startswith("-"):
            with redirect_stdout(sys.stderr):
                log("error", usage)
            return 2
        else:
            extras.append(arg)
        index += 1
    if len(extras) > 1:
        with redirect_stdout(sys.stderr):
            log("error", usage)
        return 2

    data = _load_pyproject()
    project = data.get("project", {})

    if not extras:
        deps = project.get("dependencies", [])
    else:
        extra = extras[0]
        optional = project.get("optional-dependencies", {})
        if extra not in optional:
            available = ", ".join(sorted(optional)) or "(none)"
            sys.exit(f"error: no optional-dependencies group '{extra}'. available: {available}")
        deps = optional[extra]

    lock = Path(__file__).resolve().parent.parent / "uv.lock"
    if locked or wheel_arch is not None:
        try:
            if wheel_arch is not None:
                deps = gillbates_hash_requirements(deps, lock, wheel_arch)
            else:
                deps = locked_dependencies(deps, lock)
        except (OSError, ValueError, KeyError) as error:
            with redirect_stdout(sys.stderr):
                log("error", str(error))
            return 2
    for dep in deps:
        print(dep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
