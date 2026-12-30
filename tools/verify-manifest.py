#!/usr/bin/env python3
#
# tools/verify-manifest.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Check a multi-arch image index against the platforms and digests the build jobs pushed.

``imagetools create`` only proves the registry accepted an index; this proves it lists exactly
the expected platforms and, for ``verify``, the digests that were scanned and pushed.

  verify <manifest.json> <digest-dir>   <digest-dir> holds one file per architecture, named
                                        after it, containing that image's sha256 digest.

``manifest.json`` is the output of ``docker buildx imagetools inspect --raw``. Standard library only.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path


class ManifestError(Exception):
    """The index does not match the expectation."""


def platform_digests(index: dict) -> dict[str, str]:
    """Return ``os/architecture -> child digest``; duplicates, variants of one architecture and non-indexes raise."""
    manifests = index.get("manifests") if isinstance(index, dict) else None
    if not isinstance(manifests, list):
        raise ManifestError("not a manifest index")
    identities = []
    digests = {}
    for entry in manifests:
        if not isinstance(entry, dict) or not isinstance(entry.get("platform"), dict):
            raise ManifestError("invalid manifest entry")
        platform = entry["platform"]
        architecture = platform.get("architecture")
        # Attestations ride along as unknown/unknown entries.
        if architecture == "unknown" and platform.get("os") == "unknown":
            continue
        if (
            not isinstance(architecture, str)
            or not architecture
            or not isinstance(platform.get("os"), str)
            or not platform["os"]
        ):
            raise ManifestError("manifest platform has no OS or architecture")
        if not isinstance(entry.get("digest"), str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", entry["digest"]):
            raise ManifestError("manifest has an invalid digest")
        if "variant" in platform and not isinstance(platform["variant"], str):
            raise ManifestError("manifest has an invalid platform variant")
        # Identity includes the variant; the compared set is os/architecture.
        identities.append((platform.get("os"), architecture, platform.get("variant") or ""))
        digests[f"{platform.get('os')}/{architecture}"] = entry.get("digest")
    duplicates = sorted({"/".join(part for part in i if part) for i in identities if identities.count(i) > 1})
    if duplicates:
        raise ManifestError(f"index lists duplicate platforms: {', '.join(duplicates)}")
    # Variants are not part of the platform contract: one child per os/architecture.
    counts = Counter(f"{i[0]}/{i[1]}" for i in identities)
    multiple = sorted(key for key, count in counts.items() if count > 1)
    if multiple:
        raise ManifestError(f"index has more than one entry for: {', '.join(multiple)}")
    if not digests:
        raise ManifestError("index has no runnable platforms")
    return digests


def check_platforms(found: dict[str, str], expected: list[str]) -> None:
    if sorted(found) != sorted(expected):
        raise ManifestError(f"index describes {sorted(found)}, expected {sorted(expected)}")


def pushed_digests(digest_dir: Path) -> dict[str, str]:
    """``linux/<arch> -> digest`` from the per-architecture digest files."""
    paths = list(digest_dir.iterdir())
    if not paths:
        raise ManifestError("no pushed digests")
    digests = {}
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise ManifestError(f"not a regular digest file: {path}")
        digest = path.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ManifestError(f"invalid pushed digest: {path}")
        digests[f"linux/{path.name}"] = digest
    return digests


def verify(index: dict, pushed: dict[str, str]) -> dict[str, str]:
    if not pushed:
        raise ManifestError("no pushed digests")
    found = platform_digests(index)
    check_platforms(found, list(pushed))
    if found != pushed:
        raise ManifestError(f"index digests {found} differ from the pushed {pushed}")
    return found


def main(argv: list[str]) -> int:
    try:
        if len(argv) == 4 and argv[1] == "verify":
            index = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
            found = verify(index, pushed_digests(Path(argv[3])))
            print(f"OK: {argv[2]} describes {', '.join(sorted(found))} with the pushed digests")
            return 0
    except (ManifestError, ValueError, OSError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
