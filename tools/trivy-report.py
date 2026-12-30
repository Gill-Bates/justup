#!/usr/bin/env python3
#
# tools/trivy-report.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Evaluate a Trivy JSON image report; one place for the release gate and the summary.

A report counts only when it proves that something was scanned: a JSON object with a non-empty
``Results`` list that includes an OS-package result (an image without one was not recognized) and,
with ``--expect-ref``, whose artifact is the image that was meant to be scanned. "0 findings" is
printed only after this succeeds. A scanner failure (no or invalid report, exit 1) and real
findings (valid report, counts > 0, exit 0) are reported separately; the Trivy step itself owns the
blocking exit code for findings.

  status  <report> [--expect-ref REF]            one line, e.g. "✅ No HIGH/CRITICAL vulnerabilities found"
  summary <report> <label> [--expect-ref REF]    Markdown for $GITHUB_STEP_SUMMARY

Standard library only.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

GATED = ("CRITICAL", "HIGH")
MAX_ROWS = 20


class ReportError(Exception):
    """The report is missing, malformed or does not describe the expected scan."""


def load(
    path: Path,
    expect_ref: str | None = None,
    expect_type: str | None = None,
    expect_class: str | None = None,
    expect_inventory: tuple[str, ...] = (),
) -> dict:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ReportError(f"{path}: cannot read report ({error})") from error
    if not isinstance(report, dict):
        raise ReportError(f"{path}: report is not a JSON object")
    results = report.get("Results")
    if not isinstance(results, list) or not results:
        raise ReportError(f"{path}: no scan results; the scan did not process any target")
    if not all(isinstance(result, dict) for result in results):
        raise ReportError(f"{path}: malformed Results entry")
    if expect_type and not any(result.get("Type") == expect_type for result in results):
        raise ReportError(f"{path}: no {expect_type} result; the expected target was not scanned")
    if expect_class and not any(result.get("Class") == expect_class for result in results):
        raise ReportError(f"{path}: no {expect_class} result; the expected scanner did not run")
    if expect_class == "config":
        configs = [result for result in results if result.get("Class") == "config"]
        for result in configs:
            counts = result.get("MisconfSummary")
            if not isinstance(counts, dict) or any(
                type(counts.get(key)) is not int or counts[key] < 0 for key in ("Successes", "Failures")
            ):
                raise ReportError(f"{path}: missing or invalid misconfiguration coverage summary")
    if not expect_type and not expect_class and not any(result.get("Class") == "os-pkgs" for result in results):
        raise ReportError(f"{path}: no OS package result; the image was not recognized")
    if expect_inventory:
        inventories = [[result for result in results if result.get("Class") == "os-pkgs"]]
        inventories.extend([result for result in results if result.get("Type") == kind] for kind in expect_inventory)
        for kind, inventory in zip(("os-pkgs", *expect_inventory), inventories, strict=True):
            if not inventory or not all(
                isinstance(result.get("Packages"), list)
                and result["Packages"]
                and all(
                    isinstance(package, dict) and package.get("Name") and package.get("Version")
                    for package in result["Packages"]
                )
                for result in inventory
            ):
                raise ReportError(f"{path}: missing or invalid {kind} package inventory")
    for result in results:
        for field in ("Misconfigurations", "Secrets", "Vulnerabilities"):
            source = result.get(field, [])
            if source is None:
                result[field] = []
                continue
            if not isinstance(source, list) or not all(isinstance(finding, dict) for finding in source):
                raise ReportError(f"{path}: malformed {field} in target {result.get('Target')!r}")
    if expect_ref:
        metadata = report.get("Metadata")
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, dict):
            raise ReportError(f"{path}: malformed Metadata")
        names = [report.get("ArtifactName")]
        for field in ("RepoTags", "RepoDigests"):
            refs = metadata.get(field)
            if refs is not None:
                if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs):
                    raise ReportError(f"{path}: malformed Metadata.{field}")
                names.extend(refs)
        if expect_ref not in names:
            raise ReportError(f"{path}: report describes {report.get('ArtifactName')!r}, expected {expect_ref!r}")
    return report


def findings(report: dict) -> list[dict]:
    return [v for r in report["Results"] for v in r.get("Vulnerabilities", []) if v.get("Severity") in GATED]


def source_findings(report: dict) -> list[dict]:
    return [
        finding
        for result in report["Results"]
        for field in ("Misconfigurations", "Secrets")
        for finding in result.get(field, [])
        if finding.get("Severity") in GATED
    ]


def status_line(report: dict) -> str:
    rows = findings(report)
    source = source_findings(report)
    has_source = any(result.get("Class") == "config" for result in report["Results"]) or bool(source)
    critical = sum(v["Severity"] == "CRITICAL" for v in rows)
    high = len(rows) - critical
    vulnerability_status = (
        f"⚠️ {critical} CRITICAL, {high} HIGH vulnerabilities" if rows else "✅ No HIGH/CRITICAL vulnerabilities found"
    )
    if not has_source:
        return vulnerability_status
    source_status = f"Source security: {len(source)} HIGH/CRITICAL secret or misconfiguration findings"
    return f"{source_status}; {vulnerability_status}" if rows else source_status


def summary(report: dict, label: str) -> str:
    lines = [f"### Trivy Scan Results ({label})"]
    rows = findings(report)
    source = source_findings(report)
    lines.append(status_line(report))
    if rows:
        lines += ["```"]
        lines += [
            f"{v['Severity']}\t{v.get('VulnerabilityID')}\t{v.get('PkgName')}\t{v.get('InstalledVersion')}"
            for v in rows[:MAX_ROWS]
        ]
        lines += ["```"]
    if source:
        lines += ["```"]
        lines += [f"{v['Severity']}\t{v.get('ID') or v.get('RuleID') or 'unknown'}" for v in source[:MAX_ROWS]]
        lines += ["```"]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    args = argv[1:]
    expectations = {}
    for option in ("--expect-ref", "--expect-type", "--expect-class", "--expect-inventory"):
        if option in args:
            position = args.index(option)
            expectations[option] = args[position + 1] if position + 1 < len(args) else None
            if expectations[option] is None:
                print(__doc__, file=sys.stderr)
                return 2
            del args[position : position + 2]
    expect_ref = expectations.get("--expect-ref")
    expect_type = expectations.get("--expect-type")
    expect_class = expectations.get("--expect-class")
    inventory = expectations.get("--expect-inventory")
    expect_inventory = tuple(inventory.split(",")) if inventory else ()
    if not args:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        if len(args) == 2 and args[0] == "status":
            print(status_line(load(Path(args[1]), expect_ref, expect_type, expect_class, expect_inventory)))
            return 0
        if len(args) == 3 and args[0] == "summary":
            print(summary(load(Path(args[1]), expect_ref, expect_type, expect_class, expect_inventory), args[2]))
            return 0
    except ReportError as error:
        print(f"ERROR: Trivy scanner failure, not a clean result: {error}", file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
