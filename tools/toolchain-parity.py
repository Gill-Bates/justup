#!/usr/bin/env python3
#
# tools/toolchain-parity.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Compare the per-architecture toolchain manifests recorded by the release build.

Each ``<dir>/<arch>.txt`` holds ``key=value`` lines (see docker-build.yml, step "Record toolchain
versions"). The gate fails when

  * fewer than two architectures were recorded,
  * a required field is missing or empty in any architecture (a field missing everywhere is a
    gap, not parity), including every direct dependency of ``--pyproject`` when given,
  * a field differs between architectures.

Usage: toolchain-parity.py <dir> [--pyproject pyproject.toml]
Requires the compiled gillbates-ci-toolkit wheel from the ci extra.
"""

from __future__ import annotations

import re
import sys
import tomllib
from contextlib import redirect_stdout
from pathlib import Path

AUTHOR = "Gill-Bates"
HELP_URL = "https://github.com/Gill-Bates/justup/tree/main/.github/workflows"

REQUIRED_FIELDS = (
    "python",
    "app_version",
    "java_version",
    "libsignal_client",
    "signal_cli",
    "nmap",
    "nmap_source_sha256",
    "nmap_bundled_libraries",
    "temurin_package_version",
    "debian_packages",
)

# These are archived per architecture; Debian revisions can legitimately differ across architectures.
ARCH_SPECIFIC_FIELDS = {"temurin_package_version", "debian_packages"}


def read(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            name, _, value = line.strip().partition("=")
            out[name] = value
    return out


def direct_dependencies(pyproject: Path) -> list[str]:
    """Normalized distribution names of [project].dependencies (PEP 503 normalization)."""
    with pyproject.open("rb") as handle:
        expressions = tomllib.load(handle)["project"]["dependencies"]
    names = []
    for expression in expressions:
        match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", expression)
        if not match:
            raise ValueError(f"unparseable requirement: {expression!r}")
        names.append(re.sub(r"[-_.]+", "-", match.group(1)).lower())
    return names


def problems(recorded: dict[str, dict[str, str]], required: list[str]) -> list[str]:
    from gillbates_ci_toolkit import GateError, compare_toolchains

    found = []
    if len(recorded) < 2:
        found.append("parity needs at least two architectures, got " + ", ".join(sorted(recorded)))
    for arch, versions in sorted(recorded.items()):
        found.extend(
            f"{arch}: required field '{name}' is missing or empty" for name in required if not versions.get(name)
        )
        found.extend(
            f"{arch}: required field '{name}' is not applicable; marker-aware parity is unavailable"
            for name in required
            if versions.get(name) == "not-applicable"
        )
    names = sorted({name for versions in recorded.values() for name in versions})
    for name in names:
        if name in ARCH_SPECIFIC_FIELDS:
            continue
        seen = {arch: versions.get(name, "<missing>") for arch, versions in recorded.items()}
        # The toolkit requires non-empty observations, but empty extra fields are valid here.
        observations = {arch: {name: repr(value)} for arch, value in seen.items()}
        try:
            compare_toolchains(observations, architectures=sorted(recorded), fields=[name])
        except GateError:
            detail = ", ".join(f"{arch}={value}" for arch, value in sorted(seen.items()))
            found.append(f"{name}: {detail}")
    return found


def main(argv: list[str]) -> int:
    from pipeline_common import log, print_header

    print_header(Path(__file__), __doc__ or "", AUTHOR, HELP_URL)
    args = argv[1:]
    pyproject = None
    if len(args) == 3 and args[1] == "--pyproject":
        pyproject = Path(args[2])
    elif len(args) != 1:
        log("error", "Usage: toolchain-parity.py <dir> [--pyproject pyproject.toml]")
        return 2
    try:
        recorded = {path.stem: read(path) for path in sorted(Path(args[0]).glob("*.txt"))}
        required = list(REQUIRED_FIELDS) + (direct_dependencies(pyproject) if pyproject else [])
        found = problems(recorded, required)
    except ImportError:
        log("error", "Install the compiled gillbates-ci-toolkit wheel from the ci extra before running parity")
        return 2
    except (OSError, ValueError, KeyError) as error:
        log("error", str(error))
        return 2
    for arch, versions in recorded.items():
        log("info", f"--- {arch} ---")
        for name, value in sorted(versions.items()):
            log("info", f"  {name}={value}")
    if found:
        with redirect_stdout(sys.stderr):
            log("error", "The architecture manifests are incomplete or differ:")
            for problem in found:
                log("error", problem)
            log("error", "Check build arguments and cached layers against the versions resolved in the meta job")
        return 1
    log(
        "info", f"OK: {', '.join(sorted(recorded))} carry identical versions of all {len(required)} required components"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
