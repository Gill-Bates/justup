#!/usr/bin/env python3
#
# tests/test_container_contract.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Container contract: entrypoint drops privileges without a root fallback; Dockerfile wiring."""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath

import pytest

from tests import _support

ROOT = _support.ROOT
ENTRYPOINT = ROOT / "docker" / "entrypoint.sh"


def test_entrypoint_exists_and_parses():
    assert ENTRYPOINT.is_file()
    assert not (ROOT / "docker" / "docker-entrypoint.sh").exists()
    subprocess.run(["bash", "-n", str(ENTRYPOINT)], check=True)


def test_entrypoint_requires_gosu_and_drops_application_privileges():
    text = ENTRYPOINT.read_text()
    assert "command -v gosu" in text
    assert 'gosu justup "$@" &' in text
    # No branch may exec the application as root.
    assert [line for line in text.splitlines() if line.strip().startswith("exec ") and "gosu" not in line] == []


@pytest.mark.parametrize("terminate", [False, True])
def test_entrypoint_stops_worker_and_preserves_web_exit_status(tmp_path, terminate):
    gosu = tmp_path / "gosu"
    gosu.write_text('#!/bin/sh\nshift\nexec "$@"\n')
    gosu.chmod(0o755)
    child = tmp_path / "child.py"
    child.write_text(
        "import pathlib, signal, sys, time\n"
        "path = pathlib.Path(sys.argv[1])\n"
        "signal.signal(signal.SIGTERM, lambda *_: (path.write_text('stopped'), sys.exit(42)))\n"
        "path.write_text('ready')\n"
        "time.sleep(float(sys.argv[2]))\n"
        "sys.exit(23)\n"
    )
    worker, web = tmp_path / "worker", tmp_path / "web"
    tail = ENTRYPOINT.read_text().split('gosu justup "$@" &', 1)[1]
    script = '"$PYTHON" "$CHILD" "$WORKER" 30 &\nworker_supervisor_pid=$!\ngosu justup "$@" &' + tail
    process = subprocess.Popen(
        ["bash", "-c", script, "entrypoint-test", sys.executable, str(child), str(web), "30" if terminate else "1"],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "PYTHON": sys.executable,
            "CHILD": str(child),
            "WORKER": str(worker),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (worker.exists() and web.exists()):
            time.sleep(0.01)
        assert worker.read_text() == web.read_text() == "ready"
        if terminate:
            process.send_signal(signal.SIGTERM)
        process.communicate(timeout=10)
        assert process.returncode == (42 if terminate else 23)
        assert worker.read_text() == "stopped"
        if terminate:
            assert web.read_text() == "stopped"
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


def test_entrypoint_honors_a_stop_during_setup(tmp_path):
    """A trapped TERM exits 143; an untrapped one is ignored when bash is PID 1."""
    ready = tmp_path / "ready"
    stubs = {
        "gosu": 'shift; exec "$@"',
        "id": 'case "$*" in *nmap) echo 10001 ;; -u) echo 0 ;; *) echo 1000 ;; esac',
        "python": f'touch "{ready}"; sleep 1',
    }
    for name, body in stubs.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    process = subprocess.Popen(
        ["bash", str(ENTRYPOINT), "true"],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "PUID": "1000", "PGID": "1000"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not ready.exists():
            time.sleep(0.01)
        assert ready.exists()
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 143
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_entrypoint_applies_a_stop_that_arrives_while_the_children_start(tmp_path):
    gosu = tmp_path / "gosu"
    gosu.write_text('#!/bin/sh\nshift\nexec "$@"\n')
    gosu.chmod(0o755)
    text = ENTRYPOINT.read_text()
    launch = text[text.index('pending_stop=""') :].replace("/usr/local/bin/nmap-worker.sh &", "sleep 30 &")
    launch = launch.replace('gosu justup "$@" &', 'kill -s TERM $$\ngosu justup "$@" &')
    process = subprocess.Popen(
        ["bash", "-c", launch, "entrypoint-test", "sleep", "30"],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        assert process.wait(timeout=10) == 143
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


@pytest.mark.parametrize(
    ("puid", "pgid", "accepted"),
    [
        ("1000", "1000", True),
        ("010001", "1000", False),
        ("1000", "010001", False),
        ("0", "1000", False),
        ("10001", "1000", False),
        ("1000", "10001", False),
    ],
)
def test_entrypoint_rejects_ids_that_usermod_would_map_onto_root_or_the_worker(puid, pgid, accepted):
    text = ENTRYPOINT.read_text()
    check = text[text.index("PUID=${PUID:-1000}") : text.index("if ! command -v gosu")]
    script = f"set -e\nid() {{ echo 10001; }}\n{check}"
    result = subprocess.run(
        ["bash", "-c", script], env={**os.environ, "PUID": puid, "PGID": pgid}, capture_output=True, check=False
    )
    assert (result.returncode == 0) is accepted


def test_dockerfile_uses_renamed_entrypoint_and_pyproject_is_single_manifest():
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text()
    assert "docker/entrypoint.sh" in dockerfile
    assert "docker-entrypoint.sh" not in dockerfile
    for forbidden in ("VERSION", "requirements.txt"):
        assert not (Path(ROOT) / forbidden).exists()


def test_dockerfile_writes_build_info_from_vcs_ref():
    """.dockerignore blocks the host BUILD_INFO, so the image must create it itself."""
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text()
    ignore = (ROOT / ".dockerignore").read_text()
    assert "BUILD_INFO" not in ignore
    assert "> /src/BUILD_INFO" in dockerfile
    assert dockerfile.index("ARG VCS_REF") < dockerfile.index("> /src/BUILD_INFO")


def test_wheel_builder_runs_unprivileged_and_can_read_only_its_build_secret():
    dockerfile = (ROOT / ".github" / "docker" / "Dockerfile.wheels").read_text()
    build, export = dockerfile.split("FROM scratch AS export")
    assert build.index("chown 10001:10001 /wheels") < build.index("USER 10001:10001") < build.index("pip wheel")
    assert "required=true,uid=10001,gid=10001,mode=0400" in build
    assert "USER 10001:10001" in export


def test_every_dockerfile_context_source_is_admitted_by_dockerignore():
    """.dockerignore is a whitelist, so a COPY source without an allow rule breaks the image build."""
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text()
    rules = [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]

    def admitted(path: str) -> bool:
        # Last matching rule wins; a rule also covers everything below a directory it names.
        parts = path.split("/")
        candidates = ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]
        included = True
        for rule in rules:
            pattern = PurePosixPath(rule.removeprefix("!").rstrip("/"))
            if any(PurePosixPath(candidate).full_match(pattern) for candidate in candidates):
                included = rule.startswith("!")
        return included

    sources = [
        source.rstrip("/")
        for line in re.findall(r"^COPY[ \t]+(.+)$", dockerfile, re.MULTILINE)
        if "--from=" not in line
        for source in [token for token in line.split() if not token.startswith("--")][:-1]
    ]
    assert "tools/pyproject-deps.py" in sources
    # A directory source is admitted through its files, not by its own name.
    probes = [f"{source}/__init__.py" if (ROOT / source).is_dir() else source for source in sources]
    assert [probe for probe in probes if not admitted(probe)] == []
