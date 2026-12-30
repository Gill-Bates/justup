#!/usr/bin/env python3
#
# tools/pipeline-release-image.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Transfer a checked local image to publication without rebuilding or executing it.

Commands: export, verify, push. Inputs come from IMAGE_ARCH, TEST_IMAGE,
IMAGE_HANDOFF, IMAGE_ID_FILE, IMAGE_NAME, VERSION, GITHUB_RUN_ID and GITHUB_RUN_ATTEMPT in the environment.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from pipeline_common import log, print_header

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
TRANSFER_ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)


class HandoffError(ValueError):
    """A validation failure with a safe, fixed diagnostic."""


def docker(*args: str) -> str:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, check=True, timeout=1200)
    return result.stdout.strip()


def checked_id(value: str) -> str:
    if not DIGEST.fullmatch(value):
        raise HandoffError("Expected one SHA-256 image identity")
    return value


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inspect_identity(reference: str, expected: str) -> None:
    actual = docker("image", "inspect", reference, "--format", "{{.Id}}")
    if actual != expected:
        raise HandoffError("Local image reference no longer names the checked image ID")


def export_image(directory: Path, arch: str, reference: str) -> None:
    identity = checked_id(Path(os.environ["IMAGE_ID_FILE"]).read_text(encoding="utf-8").strip())
    inspect_identity(reference, identity)
    directory.mkdir(parents=True, exist_ok=True)
    archive = directory / "image.tar"
    docker("image", "save", reference, "--output", str(archive))
    inspect_identity(reference, identity)
    record = {"arch": arch, "source": os.environ["GITHUB_SHA"], "image_id": identity, "sha256": file_digest(archive)}
    (directory / "identity.json").write_text(json.dumps(record) + "\n", encoding="utf-8")


def verify_image(directory: Path, arch: str, reference: str) -> str:
    record = json.loads((directory / "identity.json").read_text(encoding="utf-8"))
    if record["arch"] != arch or record["source"] != os.environ["GITHUB_SHA"]:
        raise HandoffError("Image handoff belongs to another architecture or source revision")
    identity = checked_id(record["image_id"])
    archive = directory / "image.tar"
    if file_digest(archive) != record["sha256"]:
        raise HandoffError("Image archive hash differs from the checked handoff")
    docker("image", "load", "--input", str(archive))
    inspect_identity(reference, identity)
    return identity


def push_image(directory: Path, arch: str, reference: str) -> None:
    record = json.loads((directory / "identity.json").read_text(encoding="utf-8"))
    if record["arch"] != arch or record["source"] != os.environ["GITHUB_SHA"]:
        raise HandoffError("Image handoff belongs to another architecture or source revision")
    identity = checked_id(record["image_id"])
    inspect_identity(reference, identity)
    namespace = os.environ["IMAGE_NAME"]
    version = os.environ["VERSION"]
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{2,}/justup", namespace):
        raise HandoffError("Invalid publication image name")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?", version):
        raise HandoffError("Invalid publication version")
    run_id, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    if not re.fullmatch(r"[0-9]+", run_id) or not re.fullmatch(r"[0-9]+", attempt):
        raise HandoffError("Invalid release run identity")
    fragment = f"fragment-{version}-{run_id}-{attempt}-{arch}"
    if len(fragment) > 128:
        raise HandoffError("Temporary image tag exceeds the registry tag length limit")
    target = f"{namespace}:{fragment}"
    docker("image", "tag", identity, target)
    inspect_identity(target, identity)
    output = docker("image", "push", target)
    # The push response binds the digest to this write; a later tag lookup can race.
    matches = re.findall(r"^\S+: digest: (sha256:[0-9a-f]{64}) size: [0-9]+$", output, re.MULTILINE)
    if len(matches) != 1:
        raise HandoffError("Push did not return exactly one platform manifest digest")
    destination = Path(os.environ["DIGESTS_DIR"])
    destination.mkdir(parents=True, exist_ok=True)
    (destination / arch).write_text(matches[0], encoding="utf-8")


def main(args: list[str]) -> int:
    print_header(
        Path(__file__),
        __doc__,
        "Gill-Bates",
        "https://github.com/Gill-Bates/justup/blob/main/.github/workflows/docker-build.yml",
    )
    try:
        arch = os.environ["IMAGE_ARCH"]
        if not re.fullmatch(r"[a-z0-9]+", arch):
            raise HandoffError("Invalid image architecture")
        directory = Path(os.environ["IMAGE_HANDOFF"])
        reference = os.environ["TEST_IMAGE"]
        if args == ["export"]:
            export_image(directory, arch, reference)
        elif args == ["verify"]:
            verify_image(directory, arch, reference)
        elif args == ["push"]:
            push_image(directory, arch, reference)
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except HandoffError as error:
        log("error", f"Checked-image transfer failed: {error}; no successful digest was recorded")
        return 1
    except KeyError as error:
        known = {
            "IMAGE_ARCH",
            "IMAGE_HANDOFF",
            "TEST_IMAGE",
            "IMAGE_ID_FILE",
            "GITHUB_SHA",
            "GITHUB_RUN_ID",
            "GITHUB_RUN_ATTEMPT",
            "IMAGE_NAME",
            "VERSION",
            "DIGESTS_DIR",
            "arch",
            "source",
            "image_id",
            "sha256",
        }
        if len(error.args) == 1 and error.args[0] in known:
            log("error", f"Checked-image transfer failed: missing {error.args[0]}; no successful digest was recorded")
        else:
            log("error", "Checked-image transfer failed; no successful digest was recorded")
        return 1
    except TRANSFER_ERRORS:
        # Tool output can include registry-controlled text; do not echo it as workflow commands.
        log("error", "Checked-image transfer failed; no successful digest was recorded")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
