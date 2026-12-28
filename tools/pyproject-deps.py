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
    pyproject-deps.py                 # print [project.dependencies]
    pyproject-deps.py <extra>         # print [project.optional-dependencies.<extra>]
    pyproject-deps.py [extra] --locked # replace VCS release references with uv.lock commits

The output is requirements.txt-formatted (one requirement specifier per line)
and is written to stdout, so callers redirect it into a file.
"""

from __future__ import annotations

import re
import sys
import tomllib
from contextlib import redirect_stdout
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

AUTHOR = "Gill-Bates"
HELP_URL = "https://github.com/Gill-Bates/justup/tree/main/.github/workflows"


def _load_pyproject() -> dict:
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    if not pyproject.is_file():
        sys.exit(f"error: {pyproject} not found")
    with pyproject.open("rb") as fh:
        return tomllib.load(fh)


def locked_dependencies(deps: list[str], lock: Path) -> list[str]:
    with lock.open("rb") as handle:
        packages = tomllib.load(handle)["package"]
    locked = {}
    for package in packages:
        source = package.get("source", {}).get("git")
        if source:
            name = re.sub(r"[-_.]+", "-", package["name"]).lower()
            if name in locked:
                raise ValueError(f"Multiple locked VCS sources for {name}")
            locked[name] = urlsplit(source)
    resolved = []
    for dep in deps:
        if " @ git+" not in dep:
            resolved.append(dep)
            continue
        match = re.fullmatch(r"([A-Za-z0-9._-]+) @ git\+(https://[^@?#]+)@([^?#]+)#subdirectory=([^&#]+)", dep)
        if not match:
            raise ValueError("Unsupported VCS requirement; expected a named HTTPS repository and subdirectory")
        name, repository, revision, directory = match.groups()
        name = re.sub(r"[-_.]+", "-", name).lower()
        source = locked.get(name)
        if source is None:
            raise ValueError(f"No locked VCS source for {name}")
        query = parse_qs(source.query)
        if (
            source.scheme != "https"
            or f"{source.scheme}://{source.netloc}{source.path}" != repository
            or query.get("subdirectory") != [directory]
            or query.get("rev") != [revision]
            or not re.fullmatch(r"[0-9a-f]{40}", source.fragment)
        ):
            raise ValueError(f"Locked VCS source does not match the declared requirement for {name}")
        resolved.append(f"{name} @ git+{repository}@{source.fragment}#subdirectory={directory}")
    return resolved


def main(argv: list[str]) -> int:
    from pipeline_common import log, print_header

    with redirect_stdout(sys.stderr):
        print_header(Path(__file__), __doc__ or "", AUTHOR, HELP_URL)
    locked = "--locked" in argv
    args = [arg for arg in argv if arg != "--locked"]
    if argv.count("--locked") > 1 or len(args) > 1 or any(arg.startswith("-") for arg in args):
        with redirect_stdout(sys.stderr):
            log("error", "Usage: pyproject-deps.py [extra] [--locked]")
        return 2

    data = _load_pyproject()
    project = data.get("project", {})

    if not args:
        deps = project.get("dependencies", [])
    else:
        extra = args[0]
        optional = project.get("optional-dependencies", {})
        if extra not in optional:
            available = ", ".join(sorted(optional)) or "(none)"
            sys.exit(f"error: no optional-dependencies group '{extra}'. available: {available}")
        deps = optional[extra]

    if locked:
        try:
            deps = locked_dependencies(deps, Path(__file__).resolve().parent.parent / "uv.lock")
        except (OSError, ValueError, KeyError) as error:
            with redirect_stdout(sys.stderr):
                log("error", str(error))
            return 2
    for dep in deps:
        print(dep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
