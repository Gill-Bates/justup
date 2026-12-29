#!/usr/bin/env python3
#
# tools/pipeline_common.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Print safe pipeline diagnostics and configure the runner's temporary directory.

Requires the job's Python interpreter and a Linux runner for the bootstrap CLI.
"""

from __future__ import annotations

import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

AUTHOR = "Gill-Bates"
HELP_URL = "https://github.com/Gill-Bates/justup/tree/main/.github/workflows"
RFC1918 = tuple(ipaddress.ip_network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
MASKED = "masked (not an RFC 1918 address)"
PROCESS_ERRORS = (OSError, subprocess.SubprocessError)
PATH_ERRORS = (OSError, ValueError)


def neutralize(message: str) -> str:
    text = " ".join(str(message).splitlines()).replace("##vso[", "## vso[").replace("##[", "## [")
    text = re.sub(r"^(\s*)::", r"\1: :", text)
    return "".join(
        json.dumps(character, ensure_ascii=True)[1:-1]
        if unicodedata.category(character) in {"Cc", "Cf", "Cs"}
        else character
        for character in text
    )


def log(level: str, message: str) -> None:
    """Emit one safe line; warnings and errors become CI annotations where supported."""
    if level not in {"info", "warning", "error"}:
        raise ValueError("Log level must be info, warning or error")
    text = neutralize(message)
    if level != "info":
        if os.environ.get("GITHUB_ACTIONS") == "true":
            text = f"::{level}::{text.replace('%', '%25')}"
        elif os.environ.get("TF_BUILD", "").lower() == "true":
            text = f"##vso[task.logissue type={level}]{text.replace('%', '%AZP25')}"
        else:
            text = f"{level.upper()}: {text}"
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def git(script: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(script.parent), *args], capture_output=True, text=True, timeout=10, check=False
        )
    except PROCESS_ERRORS:
        return None
    return result.stdout.strip() or None if result.returncode == 0 else None


def print_header(script: Path, description: str, author: str, help_url: str) -> None:
    """Attribute a script to its checkout; unavailable revision metadata never stops execution."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    script = script.absolute()
    version = git(script, "rev-parse", "HEAD")
    root = git(script, "rev-parse", "--show-toplevel")
    source = script.relative_to(root).as_posix() if root and script.is_relative_to(root) else "unknown"
    workspace = os.environ.get("GITHUB_WORKSPACE")
    revision = os.environ.get("GITHUB_SHA", "")
    if (
        not version
        and workspace
        and Path(workspace).is_absolute()
        and script.is_relative_to(Path(workspace))
        and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision)
        and os.environ.get("GITHUB_REPOSITORY")
        and os.environ.get("CI_SCRIPT_REPOSITORY", os.environ["GITHUB_REPOSITORY"]) == os.environ["GITHUB_REPOSITORY"]
    ):
        version = f"{revision} (from GITHUB_SHA)"
        source = script.relative_to(workspace).as_posix()
    summary = (description or "").strip().splitlines()
    for field, value in (
        ("Script", script.name),
        ("Description", summary[0] if summary else ""),
        ("Version", version or "unknown"),
        ("Source", source),
        ("Author", author),
        ("Help", help_url),
    ):
        log("info", f"{field}: {value}")


def environment_path(name: str) -> Path:
    """Reject relative and multi-line paths before writing workflow command files."""
    value = os.environ.get(name, "")
    if not value or any(unicodedata.category(character) in {"Cc", "Cf", "Cs"} for character in value):
        raise ValueError(f"{name} must name an absolute single-line path")
    path = Path(value)
    if not path.is_absolute() or path.is_symlink():
        raise ValueError(f"{name} must name an absolute non-symlink path")
    return path


def configure_temp() -> Path:
    """Align this process and later GitHub steps with the externally owned job temp directory."""
    directory = environment_path("RUNNER_TEMP")
    if not directory.is_dir():
        raise ValueError("RUNNER_TEMP must name an existing job directory")
    checkout = Path(__file__).resolve().parents[1]
    resolved = directory.resolve()
    if resolved == Path(resolved.anchor) or resolved.is_relative_to(checkout):
        raise ValueError("RUNNER_TEMP must be outside the checkout and cannot be the filesystem root")
    command_file = environment_path("GITHUB_ENV") if os.environ.get("GITHUB_ACTIONS") == "true" else None
    if command_file is not None:
        with command_file.open("a", encoding="utf-8") as stream:
            for name in ("TMPDIR", "TMP", "TEMP"):
                stream.write(f"{name}={directory}\n")
    for name in ("TMPDIR", "TMP", "TEMP"):
        os.environ[name] = str(directory)
    tempfile.tempdir = None
    return directory


def masked_address(value: str) -> str:
    address = ipaddress.ip_address(value)
    return value if any(address in network for network in RFC1918) else MASKED


def banner() -> None:
    log("info", "========== Agent Network Information ==========")
    log("info", f"Hostname: {socket.gethostname()}")
    log("info", f"OS: {platform.platform()}")
    log("info", f"Python: {platform.python_version()} ({platform.python_implementation()})")
    pwsh = shutil.which("pwsh")
    if pwsh:
        try:
            result = subprocess.run(
                [
                    pwsh,
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    '$PSVersionTable.PSVersion.ToString() + " (" + $PSVersionTable.PSEdition + ")"',
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            log("info", f"PowerShell: {result.stdout.strip()}")
        except PROCESS_ERRORS:
            log("info", "PowerShell: not available")
    try:
        import psutil
    except ImportError:
        log("info", "Agent Private IP: not available (psutil is not installed)")
    else:
        try:
            addresses = {
                item.address
                for interface in psutil.net_if_addrs().values()
                for item in interface
                if item.family in {socket.AF_INET, socket.AF_INET6}
            }
            for address in sorted(addresses):
                log("info", f"Agent Private IP: {masked_address(address)}")
            if not addresses:
                log("info", "Agent Private IP: none")
        except PATH_ERRORS:
            log("info", "Agent Private IP: not available")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            outbound = probe.getsockname()[0]
        outbound = "not available" if ipaddress.ip_address(outbound).is_unspecified else masked_address(outbound)
    except PATH_ERRORS:
        outbound = "not available"
    log("info", f"Agent Outbound IP: {outbound}")


def main() -> int:
    print_header(Path(__file__), __doc__ or "", AUTHOR, HELP_URL)
    banner()
    try:
        if platform.system() != "Linux":
            raise ValueError("This CI bootstrap requires Linux")
        configure_temp()
        required = os.environ.get("CI_REQUIRED_TOOLS", "git").split()
        missing = [tool for tool in required if not shutil.which(tool)]
        for tool in missing:
            log("error", f"Required tool '{tool}' is not installed on this agent")
        return int(bool(missing))
    except PATH_ERRORS as error:
        log("error", str(error))
        return 1


if __name__ == "__main__":
    sys.exit(main())
