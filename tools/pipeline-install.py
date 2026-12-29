#!/usr/bin/env python3
#
# tools/pipeline-install.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Install a pinned, checksum-verified Linux pipeline tool outside the checkout.

Requires Python 3.11 or newer, curl, and a Linux GitHub Actions runner.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from pipeline_common import configure_temp, environment_path, log, print_header

AUTHOR = "Gill-Bates"
HELP_URL = "https://github.com/Gill-Bates/justup/tree/main/.github/workflows"
TOOLS = {
    "trivy": ("aquasecurity/trivy", "0.77.0"),
    "actionlint": ("rhysd/actionlint", "1.7.12"),
}
ARCHIVES = {
    ("trivy", "amd64"): (
        "trivy_0.77.0_Linux-64bit.tar.gz",
        "c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6",
    ),
    ("trivy", "arm64"): (
        "trivy_0.77.0_Linux-ARM64.tar.gz",
        "fd74c0251b136a68532f1cdbe38c3a52c2da1b4f11b0b81f643babfbc36ca595",
    ),
    ("actionlint", "amd64"): (
        "actionlint_1.7.12_linux_amd64.tar.gz",
        "8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8",
    ),
    ("actionlint", "arm64"): (
        "actionlint_1.7.12_linux_arm64.tar.gz",
        "325e971b6ba9bfa504672e29be93c24981eeb1c07576d730e9f7c8805afff0c6",
    ),
}


def extract_binary(archive: Path, destination: Path, name: str, checksum: str) -> None:
    """Verify the archive before reading its exact regular binary member; never extract paths."""
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != checksum:
        raise ValueError("Downloaded tool checksum mismatch")
    with tarfile.open(archive, "r:gz") as package:
        members = [member for member in package.getmembers() if member.name == name]
        if len(members) != 1 or not members[0].isfile():
            raise ValueError("Tool archive must contain exactly one regular binary at its expected path")
        if not 0 < members[0].size <= 256 * 1024 * 1024:
            raise ValueError("Tool archive binary exceeds the allowed size")
        source = package.extractfile(members[0])
        if source is None:
            raise ValueError("Tool archive binary cannot be read")
        with source, destination.open("xb") as target:
            shutil.copyfileobj(source, target, length=1024 * 1024)
    destination.chmod(0o755)


def install(name: str) -> Path:
    if platform.system() != "Linux":
        raise ValueError("Pipeline tool installation requires Linux")
    machine = platform.machine().lower()
    architecture = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(machine)
    if (name, architecture) not in ARCHIVES:
        raise ValueError("Pipeline tool has no verified release for this architecture")
    runner = configure_temp()
    github = os.environ.get("GITHUB_ACTIONS") == "true"
    if not github:
        raise ValueError("Installation requires a GitHub Actions runner; local checks must use isolated test fixtures")
    command_file = environment_path("GITHUB_PATH")
    curl = shutil.which("curl")
    if curl is None:
        raise ValueError("Required tool 'curl' is not installed on this agent")
    directory = runner / "pipeline-bin"
    if directory.is_symlink():
        raise ValueError("Pipeline binary directory must not be a symlink")
    directory.mkdir(mode=0o700, exist_ok=True)
    filename, checksum = ARCHIVES[name, architecture]
    repository, version = TOOLS[name]
    work = None
    try:
        work = Path(tempfile.mkdtemp(prefix="pipeline-install-"))
        archive = work / filename
        with archive.open("xb") as stream:
            result = subprocess.run(
                [
                    curl,
                    "--disable",
                    "--fail",
                    "--silent",
                    "--show-error",
                    "--location",
                    "--proto",
                    "=https",
                    "--proto-redir",
                    "=https",
                    "--connect-timeout",
                    "30",
                    "--max-time",
                    "120",
                    f"https://github.com/{repository}/releases/download/v{version}/{filename}",
                ],
                stdout=stream,
                stderr=subprocess.PIPE,
                timeout=130,
                check=False,
            )
        if result.returncode:
            raise ValueError(f"Official tool download failed: {result.stderr.decode(errors='replace')}")
        binary = work / name
        extract_binary(archive, binary, name, checksum)
        flag = "--version" if name == "trivy" else "-version"
        result = subprocess.run([str(binary), flag], capture_output=True, text=True, timeout=30, check=True)
        if not re.search(rf"(?<![0-9.]){re.escape(version)}(?![0-9.])", result.stdout + result.stderr):
            raise ValueError("Verified binary did not report the pinned version")
        destination = directory / name
        binary.replace(destination)
        with command_file.open("a", encoding="utf-8") as stream:
            stream.write(f"{directory}\n")
        log("info", f"Installed {name} {version} ({architecture}); archive SHA-256 {checksum}")
        return destination
    finally:
        if work is not None:
            try:
                shutil.rmtree(work)
            except OSError as error:
                log("warning", f"Temporary tool download cleanup failed: {error}")


def main() -> int:
    print_header(Path(__file__), __doc__ or "", AUTHOR, HELP_URL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tool", choices=TOOLS)
    args = parser.parse_args()
    try:
        install(args.tool)
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as error:
        log("error", str(error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
