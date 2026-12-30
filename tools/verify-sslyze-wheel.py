#!/usr/bin/env python3
#
# tools/verify-sslyze-wheel.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Fetch or verify the official SSLyze wheel before any runtime dependencies are installed.

Uses only the standard library; fetching requires this interpreter's pip.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path

from pipeline_common import log, print_header

AUTHOR = "Gill-Bates"
HELP_URL = "https://pypi.org/project/sslyze/7.1.0/"
VERSION = "7.1.0"
FILENAME = f"sslyze-{VERSION}-py3-none-any.whl"
# Published by https://pypi.org/pypi/sslyze/7.1.0/json; this is not the vendored rebuild.
SHA256 = "9cc41a5fbd7a215a3b5432b9f676c784d767ea028c7706b55636514dcd6091de"
WHEEL_URL = (
    "https://files.pythonhosted.org/packages/57/e9/"
    "07733888dca017bfd242371953799c1c3266a7826ef973fb6cac2fde34a3/" + FILENAME
)


def verify(wheel: Path, manifest: Path) -> None:
    dependencies = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]["dependencies"]
    pins = [dependency for dependency in dependencies if re.match(r"sslyze\b", dependency, re.IGNORECASE)]
    if pins != [f"sslyze=={VERSION}"]:
        raise ValueError(f"manifest pin must be sslyze=={VERSION}, found {pins}")
    if wheel.name != FILENAME or wheel.is_symlink() or not wheel.is_file():
        raise ValueError(f"expected regular wheel {FILENAME}: {wheel}")
    with wheel.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != SHA256:
            raise ValueError(f"SHA-256 mismatch for {wheel}")
    with zipfile.ZipFile(wheel) as archive:
        prefix = f"sslyze-{VERSION}.dist-info/"
        metadata_names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if metadata_names != [prefix + "METADATA"]:
            raise ValueError("wheel must contain exactly the expected SSLyze metadata")
        metadata = BytesParser().parsebytes(archive.read(metadata_names[0]))
        if metadata.get_all("Name") != ["sslyze"] or metadata.get_all("Version") != [VERSION]:
            raise ValueError(f"wheel metadata must declare sslyze {VERSION}")
        crypto = [value for value in metadata.get_all("Requires-Dist", []) if value.startswith("cryptography")]
        if crypto != ["cryptography<52,>=43"]:
            raise ValueError("wheel metadata must retain cryptography>=43,<52 (including patched 50.x)")
        if "LICENSE.txt" not in metadata.get_all("License-File", []):
            raise ValueError("wheel metadata must declare LICENSE.txt")
        wheel_metadata = BytesParser().parsebytes(archive.read(prefix + "WHEEL"))
        if wheel_metadata.get_all("Tag") != ["py3-none-any"]:
            raise ValueError("SSLyze wheel must be platform-independent")


def fetch(directory: Path, manifest: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    wheel = directory / FILENAME
    if wheel.exists():
        raise ValueError(f"refusing to replace an existing wheel: {wheel}")
    with tempfile.TemporaryDirectory(dir=directory) as temporary:
        candidate = Path(temporary) / FILENAME
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "download",
                "--no-deps",
                "--only-binary=:all:",
                "--no-cache-dir",
                "--dest",
                temporary,
                f"{WHEEL_URL}#sha256={SHA256}",
            ],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if result.returncode:
            raise ValueError(f"official SSLyze wheel download failed: {result.stdout} {result.stderr}")
        verify(candidate, manifest)
        os.link(candidate, wheel)
    return wheel


def main() -> int:
    print_header(Path(__file__), __doc__ or "", AUTHOR, HELP_URL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("fetch", "verify"))
    parser.add_argument("path", type=Path, help="output directory for fetch, wheel path for verify")
    parser.add_argument("--manifest", type=Path, default=Path("pyproject.toml"))
    args = parser.parse_args()
    try:
        if args.operation == "fetch":
            wheel = fetch(args.path, args.manifest)
        else:
            wheel = args.path
            verify(wheel, args.manifest)
        log("info", f"Verified {FILENAME} (SHA-256 {SHA256})")
        return 0
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        log("error", str(error))
        return 1


if __name__ == "__main__":
    sys.exit(main())
