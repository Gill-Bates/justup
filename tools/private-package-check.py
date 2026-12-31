#!/usr/bin/env python3
#
# tools/private-package-check.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Fetch the pinned gillbates-* package checker and prove that it rejects shipped source.

Usage:
    private-package-check.py prepare DIR --requirements FILE [--lock uv.lock]
    private-package-check.py selftest DIR WHEELS_DIR    # needs Python 3.14

FILE is the output of `pyproject-deps.py --locked`. `prepare` reads PRIVATE_CHECKER_TOKEN.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
import zipfile
from pathlib import Path

from pipeline_common import log, print_header

AUTHOR = "Gill-Bates"
HELP_URL = "https://github.com/Gill-Bates/justup/tree/main/.github/workflows"
CHECKER = "check_private_packages.py"
REVISION = "fa27e96fb840d605b7c5f7b5681a3c15c71020bf"
# SHA-256 of each file at REVISION; update both together with it.
FILES = {
    CHECKER: "3a82827994904459a75a0e442ba6f67011439ee6d95057f42f668f3a67002ccd",
    "cython_packages.py": "e2e5e94ff90be5189e0bb6f4fc3ea0e169248bc254c24682f0cc5fb71ede9198",
}
CONTENTS_PATH = "repos/Gill-Bates/python-libraries/contents/.github/scripts"
EXPECTED = "expected.txt"
# The path the Dockerfile mounts the wheels context at, so the self-test tree looks like the image.
WHEEL_PREFIX = "file:///tmp/libs-wheels/"
ELF_MACHINES = {"x86_64": 62, "aarch64": 183}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would forward the token to another URL."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def download(name: str, token: str) -> bytes:
    request = urllib.request.Request(
        f"https://api.github.com/{CONTENTS_PATH}/{name}?ref={REVISION}",
        headers={"Accept": "application/vnd.github.raw+json", "Authorization": f"Bearer {token}"},
    )
    with urllib.request.build_opener(NoRedirect).open(request, timeout=60) as response:
        return response.read()


def expected_lines(requirements: Path, lock: Path) -> list[str]:
    with lock.open("rb") as handle:
        versions = {package["name"]: package.get("version") for package in tomllib.load(handle)["package"]}
    names = [
        line.split("==", 1)[0].strip()
        for line in requirements.read_text(encoding="utf-8").splitlines()
        if line.startswith("gillbates-") and "==" in line
    ]
    if not names:
        raise ValueError(f"no locked gillbates requirement in {requirements}")
    missing = [name for name in names if not versions.get(name)]
    if missing:
        raise ValueError(f"no locked version for {', '.join(missing)}")
    return [f"{name}=={versions[name]}" for name in names]


def prepare(directory: Path, requirements: Path, lock: Path, token: str) -> None:
    if not token:
        raise ValueError("PRIVATE_CHECKER_TOKEN is empty")
    lines = expected_lines(requirements, lock)
    contents = {}
    for name, digest in FILES.items():
        contents[name] = download(name, token)
        if hashlib.sha256(contents[name]).hexdigest() != digest:
            raise ValueError(f"SHA-256 mismatch for {name} at {REVISION}")
    contents[EXPECTED] = "".join(f"{line}\n" for line in lines).encode()
    directory.mkdir()
    # The image check mounts this directory and reads it as the image user.
    directory.chmod(0o755)
    for name, data in contents.items():
        (directory / name).write_bytes(data)
        (directory / name).chmod(0o644)


def unstripped_elf(architecture: str) -> bytes:
    """A minimal ELF64 shared object that still carries a symbol table."""
    names = b"\0.symtab\0.shstrtab\0"
    section = struct.Struct("<IIQQQQIIQQ")
    offset = 64 + len(names)
    header = struct.pack(
        "<4sBBB9xHHIQQQIHHHHHH",
        *(b"\x7fELF", 2, 1, 1, 3, ELF_MACHINES[architecture], 1, 0, 0, offset, 0, 64, 0, 0, section.size, 3, 2),
    )
    sections = (
        section.pack(*[0] * 10)
        + section.pack(1, 2, 0, 0, 64, 0, 0, 0, 0, 0)
        + section.pack(9, 3, 0, 0, 64, len(names), 0, 0, 1, 0)
    )
    return header + names + sections


def defects(wheel: Path) -> dict[str, tuple[str, bytes, str]]:
    """Map each injected defect to (member, content, finding the checker must report)."""
    with zipfile.ZipFile(wheel) as archive:
        native = sorted(name for name in archive.namelist() if name.endswith(".so"))
    if not native:
        raise ValueError(f"{wheel.name} holds no native module")
    module = native[0]
    stem = module.split(".", 1)[0]
    architecture = module.removesuffix("-linux-gnu.so").rsplit("-", 1)[-1]
    return {
        "source beside module": (f"{stem}.py", b"x = 1\n", f"{stem}.py: not on the allowlist"),
        "generated C file": (f"{stem}.c", b"int x;\n", f"{stem}.c: not on the allowlist"),
        "unstripped module": (module, unstripped_elf(architecture), f"{module}: not stripped"),
    }


def rewrite_wheel(source: Path, target: Path, member: str, content: bytes) -> None:
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "w") as new:
        for info in old.infolist():
            if info.filename != member:
                new.writestr(info, old.read(info))
        new.writestr(member, content)


def install_tree(wheels: list[Path], site_packages: Path) -> None:
    for wheel in wheels:
        with zipfile.ZipFile(wheel) as archive:
            archive.extractall(site_packages)
            directory = next(n.split("/", 1)[0] for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        document = {"url": WHEEL_PREFIX + wheel.name, "archive_info": {}}
        (site_packages / directory / "direct_url.json").write_text(json.dumps(document), encoding="utf-8")


def require(directory: Path, label: str, mode: str, path: Path, finding: str | None) -> None:
    command = [sys.executable, "-I", str(directory / CHECKER), mode, str(path)]
    command += ["--expected", str(directory / EXPECTED)]
    if mode == "tree":
        command += ["--local-wheel-prefix", WHEEL_PREFIX]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
    wanted = 0 if finding is None else 1
    if result.returncode != wanted or (finding is not None and finding not in result.stderr):
        raise ValueError(
            f"{mode} self-test '{label}': expected exit {wanted}{f' with {finding!r}' if finding else ''}, "
            f"got {result.returncode}: {result.stdout} {result.stderr}"
        )


def selftest(directory: Path, wheels_dir: Path) -> None:
    wheels = sorted(wheels_dir.glob("gillbates_*.whl"))
    if len(wheels) < 2:
        raise ValueError(f"need at least two gillbates wheels in {wheels_dir}")
    target = wheels[0]
    cases = defects(target)
    name, version = target.name.split("-")[:2]
    missing = f"{name.replace('_', '-')}: expected {version} but it is missing"
    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)
        clean, tree = work / "clean", work / "tree"
        shutil.copytree(wheels_dir, clean)
        require(directory, "unchanged", "wheels", clean, None)
        install_tree(wheels, tree)
        require(directory, "unchanged", "tree", tree, None)
        for number, (label, (member, content, finding)) in enumerate(cases.items()):
            mutated = work / f"wheels-{number}"
            shutil.copytree(clean, mutated)
            rewrite_wheel(target, mutated / target.name, member, content)
            require(directory, label, "wheels", mutated, finding)
            mutated_tree = work / f"tree-{number}"
            shutil.copytree(tree, mutated_tree)
            (mutated_tree / member).write_bytes(content)
            require(directory, label, "tree", mutated_tree, finding)
        (clean / target.name).unlink()
        require(directory, "missing package", "wheels", clean, missing)
        install_tree(wheels[1:], work / "partial")
        require(directory, "missing package", "tree", work / "partial", missing)


def main(argv: list[str] | None = None) -> int:
    print_header(Path(__file__), __doc__ or "", AUTHOR, HELP_URL)
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    modes = parser.add_subparsers(dest="mode", required=True)
    child = modes.add_parser("prepare")
    child.add_argument("directory", type=Path)
    child.add_argument("--requirements", type=Path, required=True)
    child.add_argument("--lock", type=Path, default=Path("uv.lock"))
    child = modes.add_parser("selftest")
    child.add_argument("directory", type=Path)
    child.add_argument("wheels", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.mode == "prepare":
            prepare(args.directory, args.requirements, args.lock, os.environ.get("PRIVATE_CHECKER_TOKEN", ""))
            log("info", f"Fetched and verified the package checker at {REVISION}")
        else:
            selftest(args.directory, args.wheels)
            log("info", "The package checker accepted the built wheels and rejected every injected defect")
    except (OSError, ValueError, KeyError, StopIteration, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        log("error", str(error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
