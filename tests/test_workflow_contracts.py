#!/usr/bin/env python3
#
# tests/test_workflow_contracts.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Cross-file contracts of the release workflows that no single tool test covers."""

from __future__ import annotations

import os
import re
import subprocess
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
RELEASE = (WORKFLOWS / "docker-build.yml").read_text(encoding="utf-8")


def test_purity_gate_runs_before_the_registry_push():
    build = RELEASE.split("\n  build:", 1)[1].split("\n  publish:", 1)[0]
    purity = build.index("< tools/verify-runtime-image.py")
    assert (
        purity < build.index("tools/verify-runtime-image.py layers") < build.index("pipeline-release-image.py export")
    )
    assert "secrets.DOCKERHUB_" not in build
    assert "docker/login-action@" not in build
    assert "pipeline-release-image.py push" not in build


def test_private_package_checks_gate_the_wheels_and_the_image():
    ci = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    wheels = ci.split("\n  wheels:", 1)[1].split("\n  python:", 1)[0]
    build = RELEASE.split("\n  build:", 1)[1].split("\n  publish:", 1)[0]
    for job in (wheels, build):
        fetch = job.split("- name: Fetch the pinned package checker", 1)[1].split("\n      #", 1)[0]
        assert "PRIVATE_CHECKER_TOKEN: ${{ secrets.RELEASE_TOKEN }}" in fetch
        assert "private-package-check.py prepare" in fetch
        assert "pyproject-deps.py --locked" in fetch
        assert "continue-on-error" not in job
    check = wheels.split("- name: Check that the wheels hold no private source", 1)[1].split("\n      - name:", 1)[0]
    assert '"$checker/check_private_packages.py" wheels "$WHEELS_DIR"' in check
    assert 'private-package-check.py selftest "$checker" "$WHEELS_DIR"' in check
    assert "RELEASE_TOKEN" not in check and "||" not in check and "if:" not in check
    assert wheels.index("Download verified gillbates wheels") < wheels.index("check_private_packages.py")
    assert wheels.index("check_private_packages.py") < wheels.index("- name: Upload wheels")
    download = wheels.split("- name: Download verified gillbates wheels", 1)[1].split("\n      - name:", 1)[0]
    assert "RELEASE_TOKEN" not in download and "--require-hashes" in download
    assert "https://gill-bates.github.io/python-wheels/simple/" in download
    tree = build.index("-I /checker/check_private_packages.py")
    assert build.index("Fetch the pinned package checker") < tree < build.index("pipeline-release-image.py export")
    assert "--local-wheel-prefix file:///tmp/libs-wheels/\n" in build
    manifest = RELEASE.split("\n  create-manifest:", 1)[1].split("\n  cleanup-arch-tags:", 1)[0]
    assert "RELEASE_TOKEN" not in manifest and "Dockerfile.wheels" not in manifest


def test_publish_verifies_checked_handoff_before_credentials_without_rebuilding():
    publish = RELEASE.split("\n  publish:", 1)[1].split("\n  create-manifest:", 1)[0]
    assert "needs: [meta, build]" in publish
    assert "environment: release" in publish
    assert (
        publish.index("Download checked image")
        < publish.index("pipeline-release-image.py verify")
        < publish.index("Validate publication credentials")
        < publish.index("Log in to Docker Hub (push)")
        < publish.index("pipeline-release-image.py push")
        < publish.index("Upload image digest")
    )
    assert not re.search(r"docker[ \t]+(?:build|run)\b|docker/build-push-action@", publish)
    digest_upload = publish.split("- name: Upload image digest", 1)[1]
    assert "if: always()" not in digest_upload
    assert "if-no-files-found: error" in digest_upload


def test_manifest_consumes_only_successful_publish_digests_and_cleanup_tracks_publish():
    manifest = RELEASE.split("\n  create-manifest:", 1)[1].split("\n  cleanup-arch-tags:", 1)[0]
    assert "needs: [meta, publish]" in manifest
    assert "if: needs.publish.result == 'success'" in manifest
    assert "pattern: image-digest-*" in manifest
    assert manifest.index("Download image digests") < manifest.index("Create candidate index")
    cleanup = RELEASE.split("\n  cleanup-arch-tags:", 1)[1].split("\n  cleanup-dockerhub-tags:", 1)[0]
    assert "needs: [meta, build, publish, create-manifest]" in cleanup
    assert "always()" in cleanup


def test_version_tag_is_published_only_from_the_verified_candidate():
    candidate = RELEASE.index("Create candidate index")
    verified = RELEASE.index('tools/verify-manifest.py verify "$RUNNER_TEMP/manifest-candidate.json"')
    version = RELEASE.index('imagetools create --tag "${IMAGE_NAME}:${VERSION}"')
    assert candidate < verified < version
    assert RELEASE.count('imagetools create --tag "${IMAGE_NAME}:${VERSION}"') == 1
    assert "@${INDEX_DIGEST}" in RELEASE


def test_temporary_tag_cleanup_does_not_depend_on_artifacts():
    cleanup = RELEASE.split("  cleanup-arch-tags:", 1)[1].split("  cleanup-dockerhub-tags:", 1)[0]
    assert "download-artifact" not in cleanup
    assert "needs.meta.outputs.archs" in cleanup and "CANDIDATE_TAG" in cleanup
    assert "fragment-${VERSION}-${GITHUB_RUN_ID}-${attempt}-${arch}" in cleanup


def test_temporary_tag_cleanup_covers_every_attempt_of_a_rerun(tmp_path):
    step = RELEASE.split("      - name: Delete temporary tags", 1)[1].split("  # DESTRUCTIVE", 1)[0]
    script = textwrap.dedent(step.split("        run: |\n", 1)[1])
    python = tmp_path / "python3"
    python.write_text('#!/bin/sh\nshift 2\nprintf "%s\\n" "$@"\n')
    python.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "VERSION": "1.1.0-rc.1",
        # meta was not re-run, so the candidate still carries attempt 1.
        "CANDIDATE_TAG": "candidate-1.1.0-rc.1-77-1",
        "ARCHS": "amd64 arm64",
        "GITHUB_RUN_ID": "77",
        "GITHUB_RUN_ATTEMPT": "2",
    }
    output = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True).stdout
    assert sorted(output.splitlines()[1:]) == sorted(
        ["candidate-1.1.0-rc.1-77-1", "candidate-1.1.0-rc.1-77-2"]
        + [f"fragment-1.1.0-rc.1-77-{attempt}-{arch}" for attempt in (1, 2) for arch in ("amd64", "arm64")]
    )


def test_no_trivy_result_is_defaulted_to_zero():
    assert not re.search(r"\|\|\s*echo 0", RELEASE)


def test_published_version_tag_is_checked_before_it_is_written():
    publish = RELEASE.index("      - name: Publish version tag")
    assert (
        publish
        < RELEASE.index('dockerhub.py exists "$VERSION"')
        < RELEASE.index('imagetools create --tag "${IMAGE_NAME}:${VERSION}"')
    )


def test_registry_is_rechecked_right_before_latest_moves_and_before_tags_are_deleted():
    promote = RELEASE.split("      - name: Promote latest", 1)[1].split("  cleanup-arch-tags:", 1)[0]
    assert promote.index("release-newest.py") < promote.index('imagetools create --tag "${IMAGE_NAME}:latest"')
    cleanup = RELEASE.split("  cleanup-dockerhub-tags:", 1)[1].split("  create-release:", 1)[0]
    assert cleanup.index("release-newest.py") < cleanup.index("dockerhub.py delete")


def test_nvd_gate_and_prepared_source_archive_run_before_the_registry_push():
    push = RELEASE.index("Log in to Docker Hub (push)")
    assert RELEASE.index("tools/nvd-gate.py check") < push
    assert RELEASE.index("tools/release-publish.py source") < push
    # The gate must not swallow its exit status: a CRITICAL CVE (1) or an NVD failure (3) fails the job.
    assert 'exit "$status"' in RELEASE


def test_release_is_a_verified_draft_before_it_is_published():
    release = RELEASE.split("\n  create-release:", 1)[1]
    steps = [
        release.index("tools/release-publish.py plan"),
        release.index("-F draft=true"),
        release.index("releases/${RELEASE_ID}/assets?name="),
        release.index('tools/release-publish.py verify "$RUNNER_TEMP/release-draft.json"'),
        release.index("-F draft=false"),
        release.index('tools/release-publish.py verify "$RUNNER_TEMP/release-published.json"'),
    ]
    assert steps == sorted(steps)
    # Every --downloads path must be absolute: a relative one resolves outside RUNNER_TEMP.
    assert re.findall(r"--downloads (\S+)", release) == ['"$release_downloads"', '"$RUNNER_TEMP/release-downloads"']
    # A published tag is never edited, replaced or deleted by the workflow.
    assert "createRelease" not in release and "updateRelease" not in release
    # The only delete is the removal of stale assets the plan listed for an unpublished draft.
    assert release.count("-X DELETE") == 1
    assert release.index("jq -r '.delete[] | .id' \"$RUNNER_TEMP/release-plan.json\"") < release.index("-X DELETE")


def test_contents_write_is_confined_to_the_release_job():
    for job in re.split(r"\n  (?=[a-z][a-z-]*:\n)", RELEASE.split("\njobs:\n", 1)[1]):
        name = job.split(":", 1)[0]
        assert ("contents: write" in job) == (name == "create-release"), name


def test_every_directory_the_release_job_collects_is_filled_by_an_earlier_step():
    # A directory read by "Collect release assets" but never downloaded only fails at release time.
    release = RELEASE.split("\n  create-release:", 1)[1]
    before, collect = release.split("- name: Collect release assets", 1)
    collect = collect.split("python3 tools/release-publish.py manifest", 1)[0]
    directories = set(re.findall(r"(?<![\w/-])([a-z][a-z-]*)/(?=[\w$])", collect)) - {"release-files"}
    assert {"nmap-nvd", "nmap-provenance", "trivy-reports", "toolchain", "nmap-release-assets"} <= directories
    for directory in directories:
        assert f"path: {directory}/" in before or f" {directory} " in before, directory


def test_docs_release_refresh_dispatches_main_after_successful_tag_release():
    refresh = RELEASE.split("\n  refresh-docs:", 1)[1]
    assert "needs: create-release" in refresh
    assert "if: github.event_name == 'push' && github.ref_type == 'tag'" in refresh
    assert 'workflows/docs-build.yml/dispatches" -f ref=main' in refresh
    assert "actions: write" in refresh
    assert "pages: write" not in refresh
    assert "always()" not in refresh
    docs = (WORKFLOWS / "docs-build.yml").read_text(encoding="utf-8")
    assert "workflow_run:" not in docs
    assert "workflow_dispatch:" in docs
    assert "github.ref == 'refs/heads/main'" in docs
    assert "inputs.release-refresh" not in docs
    assert "persist-credentials: false" in docs
