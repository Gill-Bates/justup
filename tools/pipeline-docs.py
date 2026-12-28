#!/usr/bin/env python3
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0

"""Validate release-triggered docs refreshes, generated output and frozen scan coverage."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath

AUTHOR = "Gill-Bates"
HELP_URL = "https://github.com/Gill-Bates/justup/blob/main/.github/workflows/docs-build.yml"
RELEASE_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?")


def safe_text(value: object) -> str:
    return " ".join(str(value).split()).replace("::", ": :").replace("##[", "## [").replace("##vso[", "## vso[")


def report(message: str) -> None:
    text = safe_text(message)
    sys.stdout.write(text + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write(text.replace("<", "&lt;").replace(">", "&gt;") + "\n\n")


def header() -> None:
    script = Path(__file__).resolve()
    try:
        result = subprocess.run(
            ["git", "-C", str(script.parent), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        version = result.stdout.strip()
    except OSError, subprocess.SubprocessError:
        version = os.environ.get("GITHUB_SHA", "unknown")
    for key, value in (
        ("Script", script.name),
        ("Description", __doc__),
        ("Version", version),
        ("Source", f"tools/{script.name}"),
        ("Author", AUTHOR),
        ("Help", HELP_URL),
    ):
        sys.stdout.write(f"{key}: {safe_text(value)}\n")


def release_trigger() -> None:
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    run = event["workflow_run"]
    repository = os.environ["GITHUB_REPOSITORY"]
    if not (
        run["conclusion"] == "success"
        and run["event"] == "push"
        and run["repository"]["full_name"] == repository
        and run["head_repository"]["full_name"] == repository
        and RELEASE_TAG.fullmatch(run["head_branch"])
        and run["path"] == ".github/workflows/docker-build.yml"
    ):
        raise ValueError("Docs refresh requires a successful same-repository version-tag release push")
    report("Verified version-tag release trigger; build uses current main, not the release revision")


def pages(node: object):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for child in node.values():
            yield from pages(child)
    elif isinstance(node, list):
        for child in node:
            yield from pages(child)
    else:
        raise ValueError("Invalid navigation node")


def output() -> None:
    config = tomllib.loads(Path("zensical.toml").read_text(encoding="utf-8"))["project"]
    docs_dir, site_dir = Path(config["docs_dir"]), Path(config["site_dir"])
    nav = set(pages(config["nav"]))
    docs = {
        page.relative_to(docs_dir).as_posix()
        for page in docs_dir.rglob("*.md")
        if page.name != "AGENTS.md"
        and page.relative_to(docs_dir).parts[0] != "spec"
        and page.relative_to(docs_dir).as_posix() != "development/architecture.md"
    }
    if nav != docs:
        raise ValueError(f"not in nav: {sorted(docs - nav)}; nav without page: {sorted(nav - docs)}")
    expected = {"index.html", *config.get("extra_css", []), *config.get("extra_javascript", [])}
    expected.update(config["theme"][name] for name in ("logo", "favicon") if name in config["theme"])
    for page in nav:
        path = PurePosixPath(page)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"Navigation target escapes docs directory: {page}")
        if config.get("use_directory_urls", True) and path.stem != "index":
            generated = path.with_suffix("") / "index.html"
        else:
            generated = path.with_suffix(".html")
        expected.add(str(generated))
    missing = sorted(name for name in expected if not (site_dir / name).is_file())
    if missing:
        raise ValueError(f"Generated navigation pages/assets missing: {missing}")
    report(f"Verified {len(nav)} navigation pages and {len(expected)} generated pages/assets")


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def accepted_findings() -> set[str]:
    accepted = set()
    today = datetime.now(UTC).date()
    for line in Path(".trivyignore").read_text(encoding="utf-8").splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        match = re.fullmatch(r"(\S+)\s+exp:(\d{4}-\d{2}-\d{2})", entry)
        if not match:
            raise ValueError("Every accepted Trivy finding requires an explicit expiry")
        if date.fromisoformat(match[2]) > today:
            accepted.add(match[1])
    return accepted


def scan(frozen: Path, evidence: Path) -> None:
    expected = set()
    for line in frozen.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([^\s]+)", line)
        if not match:
            report(f"Not scanned: unsupported frozen requirement {line}")
            raise ValueError("Frozen dependency coverage cannot be established")
        expected.add((normalized(match[1]), match[2]))
    if not expected:
        raise ValueError("Frozen docs dependency list is empty")
    data = json.loads(evidence.read_text(encoding="utf-8"))
    results = data.get("Results")
    if not isinstance(results, list) or not all(isinstance(result, dict) for result in results):
        raise ValueError("Scanner failure: invalid Results")
    targets = [
        result
        for result in results
        if result.get("Type") == "pip" and Path(result.get("Target", "")).name == frozen.name
    ]
    if not targets:
        raise ValueError("Scanner failure: frozen requirements target not scanned")
    actual = set()
    for result in targets:
        packages = result.get("Packages")
        if not isinstance(packages, list) or not packages:
            raise ValueError("Scanner failure: expected all-packages evidence is missing")
        for package in packages:
            actual.add((normalized(package["Name"]), package["Version"]))
        vulnerabilities = result.get("Vulnerabilities", [])
        if not isinstance(vulnerabilities, list) or not all(isinstance(item, dict) for item in vulnerabilities):
            raise ValueError("Scanner failure: malformed vulnerability evidence")
    if expected - actual:
        raise ValueError(f"Scanner coverage failure: missing frozen packages {sorted(expected - actual)}")
    accepted = accepted_findings()
    findings = [
        finding
        for result in targets
        for finding in result.get("Vulnerabilities", [])
        if finding.get("Severity") in {"HIGH", "CRITICAL"}
    ]
    blocking = [
        finding for finding in findings if finding.get("FixedVersion") and finding["VulnerabilityID"] not in accepted
    ]
    unfixed = sum(not finding.get("FixedVersion") for finding in findings)
    report(
        f"Docs scan: {len(expected)} exact packages covered; {len(blocking)} blocking, {unfixed} unfixed HIGH/CRITICAL"
    )
    for finding in blocking[:20]:
        report(
            f"{finding['VulnerabilityID']} {finding['Severity']} {finding['PkgName']}: "
            f"installed {finding['InstalledVersion']}; fixed {finding['FixedVersion']}"
        )
    if blocking:
        raise ValueError("Fixable HIGH/CRITICAL docs vulnerabilities; full evidence: docs-security-report artifact")


def main() -> int:
    header()
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("release-trigger")
    commands.add_parser("output")
    scan_parser = commands.add_parser("scan")
    scan_parser.add_argument("frozen", type=Path)
    scan_parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "release-trigger":
            release_trigger()
        elif args.command == "output":
            output()
        else:
            scan(args.frozen, args.evidence)
    except (OSError, ValueError, KeyError, TypeError) as error:
        report(f"Documentation gate failed: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
