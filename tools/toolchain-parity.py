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
  * a field differs between architectures,
  * a direct dependency is recorded as "not-applicable" where its pyproject.toml marker is true, or
    with a version where it is false, or applies to no architecture, or cannot be evaluated.

Markers are evaluated against the ``marker_environment`` recorded inside each image; a dependency
is compared only across the architectures it applies to.

Usage: toolchain-parity.py <dir> [--pyproject pyproject.toml]
Requires the compiled gillbates-ci-toolkit wheel from the ci extra, and packaging.
"""

from __future__ import annotations

import json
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
ARCH_SPECIFIC_FIELDS = {"temurin_package_version", "debian_packages", "marker_environment"}

# platform_machine each release architecture must report; any other architecture cannot be judged.
MACHINES = {"amd64": "x86_64", "arm64": "aarch64"}
NOT_APPLICABLE = "not-applicable"


def read(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            name, _, value = line.strip().partition("=")
            out[name] = value
    return out


def direct_dependencies(pyproject: Path) -> dict[str, list]:
    """Markers per normalized name of [project].dependencies; None marks an unconditional entry."""
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    with pyproject.open("rb") as handle:
        expressions = tomllib.load(handle)["project"]["dependencies"]
    dependencies: dict[str, list] = {}
    for expression in expressions:
        requirement = Requirement(expression)
        dependencies.setdefault(canonicalize_name(requirement.name), []).append(requirement.marker)
    return dependencies


def marker_environment(arch: str, versions: dict[str, str]) -> dict[str, str]:
    """The environment recorded inside the image; raise ValueError unless it can be trusted for ``arch``."""
    from packaging.markers import default_environment

    if arch not in MACHINES:
        raise ValueError("unknown architecture")
    environment = json.loads(versions.get("marker_environment") or "null")
    # A missing variable would be filled in from the runner's own environment.
    if not isinstance(environment, dict) or not set(default_environment()) <= set(environment):
        raise ValueError("marker_environment is missing or incomplete")
    if environment["platform_machine"] != MACHINES[arch]:
        raise ValueError(f"marker_environment reports platform_machine {environment['platform_machine']!r}")
    if environment["python_full_version"] != versions.get("python"):
        raise ValueError("marker_environment and the python field name different versions")
    return environment


def applicability(recorded: dict[str, dict[str, str]], markers: dict[str, list]) -> tuple[dict, list[str]]:
    """Architectures each conditional dependency applies to, plus findings against the recorded values."""
    found: list[str] = []
    applies: dict[str, list[str]] = {}
    conditional = {name: entries for name, entries in markers.items() if None not in entries}
    if not conditional:
        return applies, found
    environments = {}
    for arch, versions in sorted(recorded.items()):
        try:
            environments[arch] = marker_environment(arch, versions)
        except ValueError as error:
            found.append(f"{arch}: cannot evaluate markers of {', '.join(sorted(conditional))}: {error}")
    for name, entries in sorted(conditional.items()):
        applies[name] = []
        for arch, environment in environments.items():
            try:
                results = [marker is None or marker.evaluate(environment) for marker in entries]
            except (ValueError, KeyError) as error:
                found.append(f"{arch}: cannot evaluate the marker of '{name}': {error}")
                continue
            active = any(results)
            value = recorded[arch].get(name)
            if active:
                applies[name].append(arch)
                if not value or value == NOT_APPLICABLE:
                    found.append(f"{arch}: required field '{name}' applies here but has no version")
            elif value != NOT_APPLICABLE:
                found.append(f"{arch}: '{name}' does not apply here but is recorded as {value!r}")
        if len(environments) == len(recorded) and not applies[name]:
            found.append(f"{name}: applies to no release architecture")
    return applies, found


def problems(
    recorded: dict[str, dict[str, str]], required: list[str], markers: dict[str, list] | None = None
) -> list[str]:
    from gillbates_ci_toolkit import GateError, compare_toolchains

    applies, found = applicability(recorded, markers or {})
    if len(recorded) < 2:
        found.append("parity needs at least two architectures, got " + ", ".join(sorted(recorded)))
    for arch, versions in sorted(recorded.items()):
        unconditional = [name for name in required if name not in applies]
        found.extend(
            f"{arch}: required field '{name}' is missing or empty" for name in unconditional if not versions.get(name)
        )
        found.extend(
            f"{arch}: required field '{name}' is not applicable but has no environment marker"
            for name in unconditional
            if versions.get(name) == NOT_APPLICABLE
        )
    names = sorted({name for versions in recorded.values() for name in versions})
    for name in names:
        if name in ARCH_SPECIFIC_FIELDS:
            continue
        architectures = sorted(applies.get(name, recorded))
        if not architectures:
            continue
        seen = {arch: recorded[arch].get(name, "<missing>") for arch in architectures}
        # The toolkit requires non-empty observations, but empty extra fields are valid here.
        observations = {arch: {name: repr(value)} for arch, value in seen.items()}
        try:
            compare_toolchains(observations, architectures=architectures, fields=[name])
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
        markers = direct_dependencies(pyproject) if pyproject else {}
        required = list(REQUIRED_FIELDS) + list(markers)
        found = problems(recorded, required, markers)
    except ImportError:
        log(
            "error",
            "Install packaging and the compiled gillbates-ci-toolkit wheel from the ci extra before running parity",
        )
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
