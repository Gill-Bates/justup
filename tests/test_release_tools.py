#!/usr/bin/env python3
#
# tests/test_release_tools.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Release and pipeline helpers in tools/, and the Dockerfile and docker-build.yml contracts they rely on."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import types
from datetime import datetime
from pathlib import Path

import pytest
from packaging.markers import default_environment

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _toolkit_stand_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the optional ``ci`` extra, toolchain-parity runs against a minimal stand-in."""
    if importlib.util.find_spec("gillbates_ci_toolkit") is not None:
        return

    class GateError(Exception):
        pass

    def compare_toolchains(observations, *, architectures, fields):
        for field in fields:
            if len({observations[arch][field] for arch in architectures}) > 1:
                raise GateError(f"mismatch on {field}")

    stub = types.ModuleType("gillbates_ci_toolkit")
    stub.GateError = GateError
    stub.compare_toolchains = compare_toolchains
    monkeypatch.setitem(sys.modules, "gillbates_ci_toolkit", stub)


def load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


manifest_tool = load("verify-manifest")
parity = load("toolchain-parity")
trivy = load("trivy-report")
pipeline_common = load("pipeline_common")
release_image = load("pipeline-release-image")
docs_pipeline = load("pipeline-docs")

AMD64 = "sha256:" + "a" * 64
ARM64 = "sha256:" + "b" * 64


def index(*entries):
    return {"manifests": [{"digest": d, "platform": p} for d, p in entries]}


def platform(arch, variant=None, os_name="linux"):
    return {"os": os_name, "architecture": arch, **({"variant": variant} if variant else {})}


GOOD = index(
    (AMD64, platform("amd64")),
    (ARM64, platform("arm64")),
    ("sha256:" + "c" * 64, platform("unknown", os_name="unknown")),
)
PUSHED = {"linux/amd64": AMD64, "linux/arm64": ARM64}


def test_manifest_matches_pushed_digests_and_ignores_attestations():
    assert manifest_tool.verify(GOOD, PUSHED) == PUSHED


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({"mediaType": "x"}, "not a manifest index"),
        (index((AMD64, platform("amd64"))), "expected"),
        (index((AMD64, platform("amd64")), (ARM64, platform("arm64")), (ARM64, platform("arm64"))), "duplicate"),
        (index((AMD64, platform("amd64")), ("sha256:" + "d" * 64, platform("arm64"))), "differ"),
    ],
)
def test_manifest_mismatch_fails(bad, message):
    with pytest.raises(manifest_tool.ManifestError, match=message):
        manifest_tool.verify(bad, PUSHED)


def test_manifest_rejects_two_entries_for_one_architecture_even_with_different_variants():
    other = "sha256:" + "e" * 64
    # The last entry matches the pushed digest, so a collapsing os/architecture map would pass.
    bad = index((other, platform("arm64", "v7")), (ARM64, platform("arm64", "v8")), (AMD64, platform("amd64")))
    with pytest.raises(manifest_tool.ManifestError, match=r"more than one entry for: linux/arm64"):
        manifest_tool.verify(bad, PUSHED)
    with pytest.raises(manifest_tool.ManifestError, match="more than one entry"):
        manifest_tool.platform_digests(bad)


def test_manifest_cli_verify(tmp_path):
    (tmp_path / "digests").mkdir()
    (tmp_path / "digests" / "amd64").write_text(AMD64)
    (tmp_path / "digests" / "arm64").write_text(ARM64)
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps(GOOD))
    assert manifest_tool.main(["x", "verify", str(manifest), str(tmp_path / "digests")]) == 0
    assert manifest_tool.main(["x", "verify"]) == 2


def test_manifest_cli_rejects_empty_or_malformed_inputs(tmp_path):
    directory = tmp_path / "digests"
    directory.mkdir()
    path = tmp_path / "index.json"
    path.write_text('{"manifests": []}')
    assert manifest_tool.main(["x", "verify", str(path), str(directory)]) == 1
    (directory / "amd64").write_text("")
    assert manifest_tool.main(["x", "verify", str(path), str(directory)]) == 1
    (directory / "amd64").write_text(AMD64)
    path.write_text("[]")
    assert manifest_tool.main(["x", "verify", str(path), str(directory)]) == 1
    path.write_text(json.dumps(index(("sha256:" + "c" * 64, platform("unknown", os_name="unknown")))))
    assert manifest_tool.main(["x", "verify", str(path), str(directory)]) == 1


FIELDS = {
    "python": "3.13.1",
    "app_version": "1.0.1",
    "java_version": "25",
    "libsignal_client": "0.1",
    "signal_cli": "0.14",
    "nmap": "7.993",
    "nmap_source_sha256": "a" * 64,
    "nmap_bundled_libraries": "libdnet=1.18.2,liblinear=2.50,libpcap=1.10.7",
    "temurin_package_version": "25.0.1+8",
    "debian_packages": "zlib1g=1.3.1",
    "fastapi": "1",
}


def test_parity_passes_identical_complete_manifests():
    assert parity.problems({"amd64": dict(FIELDS), "arm64": dict(FIELDS)}, list(parity.REQUIRED_FIELDS)) == []


def test_parity_flags_difference_and_single_architecture():
    other = {**FIELDS, "java_version": "24"}
    assert any("java_version" in p for p in parity.problems({"amd64": FIELDS, "arm64": other}, []))
    assert any("at least two" in p for p in parity.problems({"amd64": FIELDS}, []))


@pytest.mark.parametrize(
    "field",
    [
        "java_version",
        "libsignal_client",
        "signal_cli",
        "nmap",
        "nmap_source_sha256",
        "nmap_bundled_libraries",
        "temurin_package_version",
        "debian_packages",
        "python",
    ],
)
def test_parity_requires_fields_even_when_missing_everywhere(field):
    gap = {k: v for k, v in FIELDS.items() if k != field}
    found = parity.problems({"amd64": gap, "arm64": dict(gap)}, list(parity.REQUIRED_FIELDS))
    assert any(f"'{field}' is missing" in p for p in found)
    empty = {**FIELDS, field: ""}
    assert parity.problems({"amd64": empty, "arm64": dict(empty)}, [field])


def test_parity_preserves_architecture_specific_package_inventory():
    arm = {**FIELDS, "temurin_package_version": "25.0.1+9", "debian_packages": "zlib1g=1.3.2"}
    assert parity.problems({"amd64": FIELDS, "arm64": arm}, list(parity.REQUIRED_FIELDS)) == []


def test_parity_requires_every_direct_dependency(tmp_path, capsys):
    pyproject = tmp_path / "pyproject.toml"
    deps = '["FastAPI>=1", "pydantic_settings[extra]>=2; python_version>\'3\'"]'
    pyproject.write_text(f'[project]\nname="x"\nversion="1"\ndependencies={deps}\n')
    assert list(parity.direct_dependencies(pyproject)) == ["fastapi", "pydantic-settings"]
    for arch in ("amd64", "arm64"):
        (tmp_path / "t").mkdir(exist_ok=True)
        (tmp_path / "t" / f"{arch}.txt").write_text("\n".join(f"{k}={v}" for k, v in FIELDS.items()))
    assert parity.main(["x", str(tmp_path / "t"), "--pyproject", str(pyproject)]) == 1
    assert "pydantic-settings" in capsys.readouterr().err
    assert parity.main(["x", str(tmp_path / "t")]) == 0


def marker_records(amd64: str, arm64: str, python: str = "3.14.0") -> dict[str, dict[str, str]]:
    records = {}
    for arch, machine, value in (("amd64", "x86_64", amd64), ("arm64", "aarch64", arm64)):
        environment = {**default_environment(), "platform_machine": machine, "python_full_version": python}
        records[arch] = {"python": python, "marker_environment": json.dumps(environment), "dep": value}
    return records


def marker_problems(tmp_path, recorded, *markers):
    pyproject = tmp_path / "pyproject.toml"
    dependencies = json.dumps([f"dep; {marker}" if marker else "dep" for marker in markers])
    pyproject.write_text(f"[project]\ndependencies={dependencies}\n")
    return parity.problems(recorded, ["dep"], parity.direct_dependencies(pyproject))


X86 = "platform_machine == 'x86_64'"
ARM = "platform_machine == 'aarch64'"


def test_parity_accepts_not_applicable_exactly_where_the_marker_is_false(tmp_path):
    assert marker_problems(tmp_path, marker_records("1", "not-applicable"), X86) == []
    assert marker_problems(tmp_path, marker_records("1", "1"), X86, ARM) == []


@pytest.mark.parametrize(
    ("values", "markers", "message"),
    [
        (("1", "1"), (X86,), "does not apply here"),
        (("not-applicable", "not-applicable"), (X86,), "applies here but has no version"),
        (("", "not-applicable"), (X86,), "applies here but has no version"),
        (("1", "2"), (X86, ARM), "dep: amd64=1, arm64=2"),
        (("not-applicable", "not-applicable"), ("python_version < '3'",), "applies to no release architecture"),
        (("not-applicable", "not-applicable"), ("",), "has no environment marker"),
    ],
)
def test_parity_rejects_values_that_contradict_the_marker(tmp_path, values, markers, message):
    found = marker_problems(tmp_path, marker_records(*values), *markers)
    assert any(message in problem for problem in found), found


@pytest.mark.parametrize("fault", ["unknown-arch", "no-environment", "partial-environment", "wrong-machine", "python"])
def test_parity_fails_closed_when_markers_cannot_be_evaluated(tmp_path, fault):
    recorded = marker_records("1", "not-applicable")
    if fault == "unknown-arch":
        recorded["riscv64"] = recorded.pop("arm64")
    elif fault == "no-environment":
        del recorded["arm64"]["marker_environment"]
    elif fault == "partial-environment":
        recorded["arm64"]["marker_environment"] = '{"platform_machine": "aarch64"}'
    elif fault == "wrong-machine":
        recorded["arm64"]["marker_environment"] = recorded["amd64"]["marker_environment"]
    else:
        recorded["arm64"]["python"] = "3.13.0"
    found = marker_problems(tmp_path, recorded, X86)
    assert any("cannot evaluate markers of dep" in problem for problem in found), found


def report(vulns=(), classes=("os-pkgs",), types=(), name="justup:test-amd64", **extra):
    results = [{"Target": f"t{i}", "Class": c} for i, c in enumerate(classes)]
    for result in results:
        if result["Class"] == "config":
            result["MisconfSummary"] = {"Successes": 1, "Failures": 0}
    if types:
        for result, result_type in zip(results, types, strict=True):
            result["Type"] = result_type
    if vulns and results:
        results[0]["Vulnerabilities"] = [
            {"Severity": s, "VulnerabilityID": f"CVE-{i}", "PkgName": "p", "InstalledVersion": "1"}
            for i, s in enumerate(vulns)
        ]
    return {"ArtifactName": name, "Results": results, **extra}


def write(tmp_path, content) -> Path:
    path = tmp_path / "r.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


def test_clean_valid_report_reports_zero_findings(tmp_path):
    assert trivy.status_line(trivy.load(write(tmp_path, report()), "justup:test-amd64")).startswith("✅")


@pytest.mark.parametrize("missing", [None, "os-pkgs", "python-pkg", "jar"])
def test_image_scan_requires_every_shipped_package_inventory(tmp_path, missing):
    content = report(classes=("os-pkgs", "lang-pkgs", "lang-pkgs"), types=("debian", "python-pkg", "jar"))
    for result in content["Results"]:
        result["Packages"] = [{"Name": "package", "Version": "1.0"}]
        if missing in (result["Class"], result["Type"]):
            result["Packages"] = []
    path = write(tmp_path, content)
    if missing is None:
        assert trivy.load(path, expect_inventory=("python-pkg", "jar"))
        assert trivy.main(["x", "status", str(path), "--expect-inventory", "python-pkg,jar"]) == 0
    else:
        with pytest.raises(trivy.ReportError, match="package inventory"):
            trivy.load(path, expect_inventory=("python-pkg", "jar"))
        assert trivy.main(["x", "status", str(path), "--expect-inventory", "python-pkg,jar"]) == 1


def test_findings_are_counted_separately_from_scanner_errors(tmp_path):
    loaded = trivy.load(write(tmp_path, report(["CRITICAL", "HIGH", "HIGH", "LOW"])))
    assert trivy.status_line(loaded) == "⚠️ 1 CRITICAL, 2 HIGH vulnerabilities"
    assert "CVE-0" in trivy.summary(loaded, "amd64")


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        {"ArtifactName": "x"},
        {"ArtifactName": "x", "Results": []},
        {"ArtifactName": "x", "Results": [{"Class": "lang-pkgs"}]},
        {"ArtifactName": "x", "Results": [{"Class": "os-pkgs", "Vulnerabilities": "oops"}]},
        {"ArtifactName": "x", "Results": ["str"]},
    ],
)
def test_invalid_or_empty_report_is_never_zero_findings(tmp_path, content):
    with pytest.raises(trivy.ReportError):
        trivy.load(write(tmp_path, content))


def test_missing_report_and_wrong_target_fail(tmp_path):
    with pytest.raises(trivy.ReportError):
        trivy.load(tmp_path / "absent.json")
    with pytest.raises(trivy.ReportError, match="expected"):
        trivy.load(write(tmp_path, report(name="other:image")), "justup:test-amd64")
    tagged = report(name="abc", Metadata={"RepoTags": ["justup:test-amd64"]})
    assert trivy.load(write(tmp_path, tagged), "justup:test-amd64")


@pytest.mark.parametrize("metadata", [[], "bad", {"RepoTags": "justup:1.2"}, {"RepoDigests": [1]}])
def test_image_reference_rejects_malformed_metadata(tmp_path, metadata, capsys):
    path = write(tmp_path, report(name="justup:1.2", Metadata=metadata))
    assert trivy.main(["x", "status", str(path), "--expect-ref", "justup:1.2"]) == 1
    assert "scanner failure" in capsys.readouterr().err


def test_image_reference_requires_exact_match(tmp_path):
    path = write(tmp_path, report(name="justup:1.2.3", Metadata={"RepoTags": ["other/justup:1.20"]}))
    with pytest.raises(trivy.ReportError, match="expected"):
        trivy.load(path, "justup:1.2")


def test_trivy_report_can_prove_non_image_scan_coverage(tmp_path):
    docs = report(classes=("lang-pkgs",), types=("pip",))
    assert trivy.load(write(tmp_path, docs), expect_type="pip")
    config = report(classes=("config",))
    assert trivy.load(write(tmp_path, config), expect_class="config")
    with pytest.raises(trivy.ReportError, match="pip result"):
        trivy.load(write(tmp_path, config), expect_type="pip")


def test_trivy_cli_exit_codes(tmp_path, capsys):
    good = write(tmp_path, report(["HIGH"]))
    assert trivy.main(["x", "status", str(good)]) == 0
    assert trivy.main(["x", "summary", str(good), "amd64", "--expect-ref", "justup:test-amd64"]) == 0
    assert "HIGH" in capsys.readouterr().out
    docs = write(tmp_path, report(classes=("lang-pkgs",), types=("pip",)))
    assert trivy.main(["x", "status", str(docs), "--expect-type", "pip"]) == 0
    config = write(tmp_path, report(classes=("config",)))
    assert trivy.main(["x", "status", str(config), "--expect-class", "config"]) == 0
    assert trivy.main(["x", "status", str(tmp_path / "absent.json")]) == 1
    assert "scanner failure" in capsys.readouterr().err
    assert trivy.main(["x", "status"]) == 2


@pytest.mark.parametrize(
    "counts",
    [
        None,
        {},
        "invalid",
        {"Successes": True, "Failures": 0, "Exceptions": 0},
        {"Successes": 1, "Failures": -1, "Exceptions": 0},
    ],
)
def test_source_scan_requires_valid_misconfiguration_coverage(tmp_path, counts, capsys):
    content = report(classes=("config",))
    if counts is None:
        del content["Results"][0]["MisconfSummary"]
    else:
        content["Results"][0]["MisconfSummary"] = counts
    path = write(tmp_path, content)
    with pytest.raises(trivy.ReportError, match="misconfiguration coverage"):
        trivy.load(path, expect_class="config")
    assert trivy.main(["x", "status", str(path), "--expect-class", "config"]) == 1
    assert capsys.readouterr().out == ""


def test_source_scan_summary_counts_real_secret_and_misconfiguration_findings(tmp_path):
    content = report(classes=("config", "secret"))
    content["Results"][0]["MisconfSummary"] = {"Successes": 1, "Failures": 1}
    content["Results"][0]["Misconfigurations"] = [{"ID": "DS-0002", "Severity": "HIGH"}]
    content["Results"][1]["Secrets"] = [{"RuleID": "api-key", "Severity": "CRITICAL"}, {"Severity": "LOW"}]
    loaded = trivy.load(write(tmp_path, content), expect_class="config")
    assert trivy.status_line(loaded) == "Source security: 2 HIGH/CRITICAL secret or misconfiguration findings"
    assert "2 HIGH/CRITICAL secret or misconfiguration findings" in trivy.summary(loaded, "source")
    assert "No HIGH/CRITICAL vulnerabilities found" not in trivy.summary(loaded, "source")


def test_mixed_report_includes_all_scanner_findings_and_accepts_null_lists(tmp_path):
    content = report(["HIGH"], classes=("os-pkgs", "config", "secret"))
    content["Results"][0]["Secrets"] = None
    content["Results"][1]["Vulnerabilities"] = None
    content["Results"][1]["Misconfigurations"] = [{"ID": "DS-0002", "Severity": "HIGH"}]
    content["Results"][2]["Secrets"] = [{"RuleID": "api-key", "Severity": "CRITICAL", "Match": "secret"}]
    loaded = trivy.load(write(tmp_path, content))
    status = trivy.status_line(loaded)
    summary = trivy.summary(loaded, "mixed")
    assert "1 HIGH vulnerabilities" in status
    assert "2 HIGH/CRITICAL secret or misconfiguration findings" in status
    assert all(identifier in summary for identifier in ("CVE-0", "DS-0002", "api-key"))
    assert "\tsecret" not in summary


@pytest.fixture
def image_handoff(monkeypatch, tmp_path):
    directory = tmp_path / "handoff"
    directory.mkdir()
    archive = directory / "image.tar"
    archive.write_bytes(b"checked image archive")
    record = {
        "arch": "amd64",
        "source": "c" * 40,
        "image_id": AMD64,
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
    }
    (directory / "identity.json").write_text(json.dumps(record))
    identity_file = tmp_path / "image-id"
    identity_file.write_text(AMD64 + "\n")
    for name, value in {
        "GITHUB_SHA": record["source"],
        "GITHUB_RUN_ID": "12345",
        "GITHUB_RUN_ATTEMPT": "2",
        "IMAGE_ARCH": "amd64",
        "IMAGE_HANDOFF": str(directory),
        "IMAGE_ID_FILE": str(identity_file),
        "TEST_IMAGE": "justup:test-amd64",
        "IMAGE_NAME": "justup/justup",
        "VERSION": "1.2.3",
        "DIGESTS_DIR": str(tmp_path / "digests"),
    }.items():
        monkeypatch.setenv(name, value)
    calls = []
    state = {"identity": AMD64, "push_output": f"1.2.3-amd64: digest: {ARM64} size: 1234"}

    def docker_run(command, **_kwargs):
        if command[0] == "git":
            output = str(ROOT) if command[-1] == "--show-toplevel" else "c" * 40
            return subprocess.CompletedProcess(command, 0, stdout=output + "\n", stderr="")
        calls.append(command)
        assert command[0] == "docker"
        if command[1:3] == ["image", "inspect"]:
            output = state["identity"]
        elif command[1:3] == ["image", "save"]:
            Path(command[-1]).write_bytes(b"checked image archive")
            output = ""
        elif command[1:3] == ["image", "push"]:
            if state.get("push_failure"):
                raise subprocess.CalledProcessError(1, command, output=state["push_output"])
            output = state["push_output"]
        else:
            assert command[1:3] in (["image", "load"], ["image", "tag"])
            output = ""
        return subprocess.CompletedProcess(command, 0, stdout=output + "\n", stderr="")

    monkeypatch.setattr(release_image.subprocess, "run", docker_run)
    return directory, record, calls, state


def test_checked_image_export_verify_and_push_preserve_identity(image_handoff, tmp_path):
    directory, record, calls, _state = image_handoff
    (directory / "identity.json").unlink()
    assert release_image.main(["export"]) == 0
    assert json.loads((directory / "identity.json").read_text()) == record
    assert release_image.verify_image(directory, "amd64", "justup:test-amd64") == AMD64
    assert release_image.main(["push"]) == 0
    assert (tmp_path / "digests" / "amd64").read_text() == ARM64
    operations = [command[2] for command in calls]
    assert operations == ["inspect", "save", "inspect", "load", "inspect", "inspect", "tag", "inspect", "push"]
    assert ["docker", "image", "tag", AMD64, "justup/justup:fragment-1.2.3-12345-2-amd64"] in calls


@pytest.mark.parametrize(
    ("field", "value"),
    [("source", "d" * 40), ("arch", "arm64"), ("sha256", "0" * 64), ("image_id", "sha256:invalid")],
)
def test_checked_image_rejects_invalid_handoff_before_loading(image_handoff, tmp_path, field, value, capfd):
    directory, record, calls, _state = image_handoff
    record[field] = value
    (directory / "identity.json").write_text(json.dumps(record))
    assert release_image.main(["verify"]) == 1
    assert calls == []
    assert not (tmp_path / "digests").exists()
    assert "no successful digest was recorded" in capfd.readouterr().out


def test_checked_image_rejects_changed_archive_before_loading(image_handoff):
    directory, _record, calls, _state = image_handoff
    (directory / "image.tar").write_bytes(b"substituted image")
    assert release_image.main(["verify"]) == 1
    assert calls == []


def test_checked_image_exposes_safe_failure_reasons(image_handoff, monkeypatch, capfd):
    directory, _record, _calls, _state = image_handoff
    (directory / "image.tar").write_bytes(b"changed")
    assert release_image.main(["verify"]) == 1
    assert "Image archive hash differs" in capfd.readouterr().out
    monkeypatch.delenv("IMAGE_ARCH")
    assert release_image.main(["verify"]) == 1
    assert "missing IMAGE_ARCH" in capfd.readouterr().out


def test_checked_image_rejects_loaded_or_retagged_identity_before_push(image_handoff, tmp_path):
    _directory, _record, calls, state = image_handoff
    state["identity"] = ARM64
    assert release_image.main(["verify"]) == 1
    assert [command[2] for command in calls] == ["load", "inspect"]
    calls.clear()
    assert release_image.main(["push"]) == 1
    assert [command[2] for command in calls] == ["inspect"]
    assert not (tmp_path / "digests").exists()


def test_checked_image_does_not_export_a_replaced_reference(image_handoff):
    directory, _record, calls, state = image_handoff
    (directory / "identity.json").unlink()
    state["identity"] = ARM64
    assert release_image.main(["export"]) == 1
    assert [command[2] for command in calls] == ["inspect"]
    assert not (directory / "identity.json").exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [("source", "d" * 40), ("arch", "arm64"), ("image_id", "sha256:invalid")],
)
def test_checked_image_rejects_invalid_push_handoff_before_docker(image_handoff, field, value):
    directory, record, calls, _state = image_handoff
    record[field] = value
    (directory / "identity.json").write_text(json.dumps(record))
    assert release_image.main(["push"]) == 1
    assert calls == []


@pytest.mark.parametrize(
    "response",
    [
        "",
        "layer: pushed",
        "1.2.3-amd64: digest: sha256:invalid size: 1234",
        f"1.2.3-amd64: digest: {ARM64} size: invalid",
        f"1.2.3-amd64: digest: {ARM64} size: 1234\n1.2.3-amd64: digest: {ARM64} size: 1234",
    ],
)
def test_checked_image_malformed_push_never_records_a_digest(image_handoff, tmp_path, response, capfd):
    _directory, _record, calls, state = image_handoff
    state["push_output"] = response
    assert release_image.main(["push"]) == 1
    assert calls[-1] == ["docker", "image", "push", "justup/justup:fragment-1.2.3-12345-2-amd64"]
    assert not (tmp_path / "digests").exists()
    captured = capfd.readouterr()
    assert ARM64 not in captured.out
    assert "no successful digest was recorded" in captured.out


def test_checked_image_failed_push_does_not_accept_a_digest_in_error_output(image_handoff, tmp_path, capfd):
    _directory, _record, _calls, state = image_handoff
    state["push_failure"] = True
    state["push_output"] = "secret-registry-token"
    assert release_image.main(["push"]) == 1
    assert not (tmp_path / "digests").exists()
    assert "secret-registry-token" not in capfd.readouterr().out


@pytest.fixture
def docs_scan_inputs(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    (tmp_path / ".trivyignore").write_text("")
    frozen = tmp_path / "requirements.txt"
    frozen.write_text("Zensical==0.1.8\npymdown_extensions==14.1\n")
    result = {
        "Target": str(frozen),
        "Type": "pip",
        "Packages": [{"Name": "zensical", "Version": "0.1.8"}, {"Name": "pymdown-extensions", "Version": "14.1"}],
        "Vulnerabilities": [],
    }
    evidence = tmp_path / "docs-trivy.json"
    evidence.write_text(json.dumps({"Results": [result]}))
    return frozen, evidence, result


def test_docs_scan_proves_exact_normalized_package_versions(docs_scan_inputs, capsys):
    frozen, evidence, _result = docs_scan_inputs
    docs_pipeline.scan(frozen, evidence)
    assert "2 exact packages covered; 0 blocking, 0 unfixed HIGH/CRITICAL" in capsys.readouterr().out


def test_docs_scan_accepts_null_vulnerabilities(docs_scan_inputs, capsys):
    frozen, evidence, result = docs_scan_inputs
    result["Vulnerabilities"] = None
    evidence.write_text(json.dumps({"Results": [result]}))
    docs_pipeline.scan(frozen, evidence)
    assert "0 blocking, 0 unfixed" in capsys.readouterr().out


def test_docs_scan_requires_versioned_ignore_file(docs_scan_inputs):
    frozen, evidence, _result = docs_scan_inputs
    (frozen.parent / ".trivyignore").unlink()
    with pytest.raises(FileNotFoundError):
        docs_pipeline.scan(frozen, evidence)


@pytest.mark.parametrize("mismatch", ["missing", "wrong-version", "wrong-package", "wrong-target", "wrong-type"])
def test_docs_scan_rejects_missing_exact_package_coverage(docs_scan_inputs, mismatch, capsys):
    frozen, evidence, result = docs_scan_inputs
    if mismatch == "missing":
        result["Packages"].pop()
    elif mismatch == "wrong-version":
        result["Packages"][0]["Version"] = "0.1.7"
    elif mismatch == "wrong-package":
        result["Packages"][0]["Name"] = "other-package"
    elif mismatch == "wrong-target":
        result["Target"] = "other-requirements.txt"
    else:
        result["Type"] = "npm"
    evidence.write_text(json.dumps({"Results": [result]}))
    with pytest.raises(ValueError, match=r"coverage failure|target not scanned"):
        docs_pipeline.scan(frozen, evidence)
    assert "exact packages covered" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "content",
    ["{invalid", {}, {"Results": "invalid"}, {"Results": ["invalid"]}, {"Results": []}],
)
def test_docs_scan_rejects_malformed_report_without_success(docs_scan_inputs, content, capsys):
    frozen, evidence, _result = docs_scan_inputs
    evidence.write_text(content if isinstance(content, str) else json.dumps(content))
    with pytest.raises(ValueError):
        docs_pipeline.scan(frozen, evidence)
    assert "exact packages covered" not in capsys.readouterr().out


@pytest.mark.parametrize("field", ["Packages", "Vulnerabilities"])
def test_docs_scan_rejects_malformed_target_evidence(docs_scan_inputs, field):
    frozen, evidence, result = docs_scan_inputs
    result[field] = "invalid"
    evidence.write_text(json.dumps({"Results": [result]}))
    with pytest.raises(ValueError, match="evidence"):
        docs_pipeline.scan(frozen, evidence)


@pytest.mark.parametrize(
    ("severity", "fixed", "blocking"),
    [("HIGH", "1", True), ("CRITICAL", "1", True), ("HIGH", "", False), ("LOW", "1", False)],
)
def test_docs_scan_blocks_fixable_high_critical_but_reports_unfixed(
    docs_scan_inputs, severity, fixed, blocking, capsys
):
    frozen, evidence, result = docs_scan_inputs
    result["Vulnerabilities"] = [
        {
            "VulnerabilityID": "CVE-2026-1234",
            "Severity": severity,
            "PkgName": "zensical",
            "InstalledVersion": "0.1.8",
            "FixedVersion": fixed,
        }
    ]
    evidence.write_text(json.dumps({"Results": [result]}))
    if blocking:
        with pytest.raises(ValueError, match="Fixable HIGH/CRITICAL"):
            docs_pipeline.scan(frozen, evidence)
    else:
        docs_pipeline.scan(frozen, evidence)
    output = capsys.readouterr().out
    assert f"{int(blocking)} blocking" in output
    if severity == "HIGH" and not fixed:
        assert "1 unfixed HIGH/CRITICAL" in output


@pytest.mark.parametrize(("expiry", "blocking"), [("2026-06-02", False), ("2026-06-01", True), ("2026-05-31", True)])
def test_docs_scan_expired_ignore_cannot_hide_a_fixable_finding(docs_scan_inputs, monkeypatch, expiry, blocking):
    frozen, evidence, result = docs_scan_inputs

    class FixedDateTime:
        @staticmethod
        def now(zone):
            return datetime(2026, 6, 1, tzinfo=zone)

    monkeypatch.setattr(docs_pipeline, "datetime", FixedDateTime)
    (frozen.parent / ".trivyignore").write_text(f"CVE-2026-1234 exp:{expiry}\n")
    result["Vulnerabilities"] = [
        {
            "VulnerabilityID": "CVE-2026-1234",
            "Severity": "CRITICAL",
            "PkgName": "zensical",
            "InstalledVersion": "0.1.8",
            "FixedVersion": "1",
        }
    ]
    evidence.write_text(json.dumps({"Results": [result]}))
    if blocking:
        with pytest.raises(ValueError, match="Fixable HIGH/CRITICAL"):
            docs_pipeline.scan(frozen, evidence)
    else:
        docs_pipeline.scan(frozen, evidence)


@pytest.fixture
def docs_output_inputs(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    (tmp_path / "zensical.toml").write_text(
        '[project]\ndocs_dir = "docs"\nsite_dir = "site"\nnav = ["index.md", "guide.md"]\n'
        'extra_css = ["styles.css"]\n[project.theme]\nlogo = "logo.svg"\n'
    )
    docs = tmp_path / "docs"
    docs.mkdir()
    for name in ("index.md", "guide.md"):
        (docs / name).write_text("# Page\n")
    site = tmp_path / "site"
    (site / "guide").mkdir(parents=True)
    for name in ("index.html", "guide/index.html", "styles.css", "logo.svg"):
        (site / name).write_text("generated output")
    return docs, site


def test_docs_output_verifies_navigation_and_generated_assets(docs_output_inputs, capsys):
    assert docs_output_inputs[1].is_dir()
    docs_pipeline.output()
    assert "Verified 2 navigation pages and 4 generated pages/assets" in capsys.readouterr().out


@pytest.mark.parametrize("missing", ["index.html", "guide/index.html", "styles.css", "logo.svg"])
def test_docs_output_rejects_missing_navigation_page_or_asset(docs_output_inputs, missing):
    _docs, site = docs_output_inputs
    (site / missing).unlink()
    with pytest.raises(ValueError, match="Generated navigation pages/assets missing"):
        docs_pipeline.output()


def test_docs_output_rejects_unlisted_source_page(docs_output_inputs):
    docs, _site = docs_output_inputs
    (docs / "unlisted.md").write_text("# Unlisted\n")
    with pytest.raises(ValueError, match="not in nav"):
        docs_pipeline.output()


@pytest.mark.parametrize("excluded", ["AGENTS.md", "development/guide.md", "api/endpoints.md"])
def test_docs_output_respects_explicit_source_exclusions(docs_output_inputs, excluded):
    docs, _site = docs_output_inputs
    path = docs / excluded
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Internal documentation\n")
    config = Path("zensical.toml")
    config.write_text(
        config.read_text().replace("[project]\n", '[project]\nexclude_docs = "AGENTS.md\\ndevelopment/\\napi/"\n')
    )
    docs_pipeline.output()


# --- nmap-release.py: stable-release resolution and signature policy ---------------------

nmap_release = load("nmap-release")
DIST = nmap_release.DIST
STABLE_PAGE = (
    "<b>Latest stable Nmap release tarball: "
    f'<a href="{DIST}/nmap-7.993.tar.bz2">nmap-7.993.tar.bz2</a></b>'
    f'<a href="{DIST}/nmap-7.992.tar.bz2">older</a>'
    f'<b>Latest development: <a href="{DIST}/nmap-7.999BETA1.tar.bz2">beta</a></b>'
)


def test_nmap_latest_takes_only_the_stable_tarball():
    assert nmap_release.latest_release(STABLE_PAGE) == "7.993"


@pytest.mark.parametrize(
    "page",
    [
        "<p>nothing</p>",
        STABLE_PAGE + STABLE_PAGE,
        STABLE_PAGE.replace("nmap-7.993.tar.bz2", "nmap-7.993BETA1.tar.bz2"),
        STABLE_PAGE.replace(DIST, "https://evil.example/dist"),
    ],
)
def test_nmap_latest_requires_exactly_one_official_stable_source(page):
    with pytest.raises(ValueError, match="exactly one"):
        nmap_release.latest_release(page)


class FakeGpg:
    def __init__(self, status: str, returncode: int = 0):
        self.status, self.returncode = status, returncode

    def __call__(self, command, **_kwargs):
        if "--import" in command:
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return type("R", (), {"returncode": self.returncode, "stdout": self.status, "stderr": ""})()


def validsig(signing: str, primary: str) -> str:
    return f"[GNUPG:] VALIDSIG {signing} 2026-01-01 1 0 4 0 1 10 00 {primary}\n"


def run_verify(monkeypatch, tmp_path, status: str, returncode: int = 0) -> None:
    monkeypatch.setattr(nmap_release.subprocess, "run", FakeGpg(status, returncode))
    nmap_release.verify_signature(tmp_path / "a.tar.bz2", tmp_path / "a.asc", tmp_path / "keys", tmp_path / "gnupg")


def test_nmap_signature_accepts_the_pinned_key_also_for_a_subkey(monkeypatch, tmp_path):
    run_verify(monkeypatch, tmp_path, validsig("A" * 40, nmap_release.PROJECT_KEY))


@pytest.mark.parametrize(
    ("status", "returncode"),
    [
        (validsig("B" * 40, "B" * 40), 0),
        (validsig(nmap_release.PROJECT_KEY, nmap_release.PROJECT_KEY) * 2, 0),
        (validsig(nmap_release.PROJECT_KEY, nmap_release.PROJECT_KEY), 1),
        ("[GNUPG:] EXPKEYSIG X\n" + validsig(nmap_release.PROJECT_KEY, nmap_release.PROJECT_KEY), 0),
        ("[GNUPG:] REVKEYSIG X\n" + validsig(nmap_release.PROJECT_KEY, nmap_release.PROJECT_KEY), 0),
        ("[GNUPG:] BADSIG X\n", 1),
        ("", 0),
    ],
)
def test_nmap_signature_rejects_untrusted_bad_or_ambiguous_results(monkeypatch, tmp_path, status, returncode):
    with pytest.raises(ValueError, match="invalid or was made by an untrusted key"):
        run_verify(monkeypatch, tmp_path, status, returncode)


def stub_downloads(monkeypatch, content: bytes = b"archive"):
    def fake_download(_url, path, **_kwargs):
        path.write_bytes(content)
        return hashlib.sha256(content).hexdigest()

    monkeypatch.setattr(nmap_release, "download", fake_download)
    return hashlib.sha256(content).hexdigest()


def test_nmap_fetch_records_provenance_only_after_signature_and_hash_match(monkeypatch, tmp_path):
    digest = stub_downloads(monkeypatch)
    monkeypatch.setattr(nmap_release, "verify_signature", lambda *_a: None)
    nmap_release.fetch("7.993", tmp_path / "out", digest)
    lines = (tmp_path / "out" / "provenance.txt").read_text().splitlines()
    assert lines == [
        "nmap_version=7.993",
        f"source_url={DIST}/nmap-7.993.tar.bz2",
        f"source_sha256={digest}",
        f"signing_key_fingerprint={nmap_release.PROJECT_KEY}",
    ]


def test_nmap_fetch_rejects_a_source_hash_that_differs_from_the_resolved_one(monkeypatch, tmp_path):
    stub_downloads(monkeypatch)
    monkeypatch.setattr(nmap_release, "verify_signature", lambda *_a: None)
    with pytest.raises(ValueError, match="differs from the resolved"):
        nmap_release.fetch("7.993", tmp_path / "out", "0" * 64)
    assert not (tmp_path / "out" / "provenance.txt").exists()


def test_nmap_fetch_aborts_on_a_failed_signature_without_provenance(monkeypatch, tmp_path):
    stub_downloads(monkeypatch)

    def reject(*_args):
        raise ValueError("Nmap signature is invalid or was made by an untrusted key: x")

    monkeypatch.setattr(nmap_release, "verify_signature", reject)
    with pytest.raises(ValueError, match="untrusted key"):
        nmap_release.fetch("7.993", tmp_path / "out")
    assert not (tmp_path / "out" / "provenance.txt").exists()


@pytest.mark.parametrize(("version", "digest"), [("7.993;rm", None), ("", None), ("7.993", "XYZ")])
def test_nmap_fetch_rejects_malformed_inputs_before_any_download(tmp_path, version, digest):
    with pytest.raises(ValueError):
        nmap_release.fetch(version, tmp_path / "out", digest)
    assert not (tmp_path / "out").exists()


# --- nmap-release.py release-assets: source archive as a release asset ------------------
IMAGE_REF = "justup/justup@sha256:" + "b" * 64


def release_inputs(tmp_path, *, version="7.993", archs=("amd64", "arm64"), content=b"nmap source"):
    """Create the `meta` artifact directory and one image provenance file per architecture."""
    source = tmp_path / "src"
    source.mkdir()
    (source / f"nmap-{version}.tar.bz2").write_bytes(content)
    (source / f"nmap-{version}.tar.bz2.asc").write_bytes(b"signature")
    (source / "nmap_gpgkeys.txt").write_bytes(b"keys")
    digest = hashlib.sha256(content).hexdigest()
    files = []
    for arch in archs:
        path = tmp_path / f"prov-{arch}.txt"
        path.write_text(
            "\n".join(
                [
                    f"nmap_version={version}",
                    f"source_url={DIST}/nmap-{version}.tar.bz2",
                    f"source_sha256={digest}",
                    f"signing_key_fingerprint={nmap_release.PROJECT_KEY}",
                    f"architecture={arch}",
                ]
            )
            + "\n"
        )
        files.append(path)
    return source, digest, files


def run_release_assets(monkeypatch, tmp_path, *, version="7.993", expected=None, **kwargs):
    monkeypatch.setattr(nmap_release, "verify_signature", lambda *_a: None)
    source, digest, files = release_inputs(tmp_path, **kwargs)
    out = tmp_path / "out"
    nmap_release.release_assets(version, source, out, expected or digest, IMAGE_REF, files)
    return out, digest


def test_nmap_release_assets_write_archive_signature_and_manifest(monkeypatch, tmp_path):
    out, digest = run_release_assets(monkeypatch, tmp_path)
    assert (out / "nmap-7.993.tar.bz2").read_bytes() == b"nmap source"
    assert (out / "nmap-7.993.tar.bz2.asc").read_bytes() == b"signature"
    fields = nmap_release.read_fields(out / "nmap-source-manifest.txt")
    assert fields["nmap_version"] == "7.993"
    assert fields["source_url"] == f"{DIST}/nmap-7.993.tar.bz2"
    assert fields["source_sha256"] == digest
    assert fields["source_size_bytes"] == str(len(b"nmap source"))
    assert fields["signing_key_fingerprint"] == nmap_release.PROJECT_KEY
    assert fields["license"].endswith("(NPSL)")
    assert fields["image"] == IMAGE_REF
    assert fields["image_architectures"] == "amd64,arm64"


def test_nmap_release_assets_reject_a_hash_that_differs_from_the_build(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="differs from the hash the images were built with"):
        run_release_assets(monkeypatch, tmp_path, expected="0" * 64)
    assert not (tmp_path / "out").exists()


def test_nmap_release_assets_reject_a_provenance_hash_that_differs(monkeypatch, tmp_path):
    source, digest, files = release_inputs(tmp_path)
    files[1].write_text(files[1].read_text().replace(digest, "0" * 64))
    monkeypatch.setattr(nmap_release, "verify_signature", lambda *_a: None)
    with pytest.raises(ValueError, match="source_sha256"):
        nmap_release.release_assets("7.993", source, tmp_path / "out", digest, IMAGE_REF, files)
    assert not (tmp_path / "out").exists()


def test_nmap_release_assets_reject_a_provenance_of_another_version(monkeypatch, tmp_path):
    source, digest, files = release_inputs(tmp_path)
    files[0].write_text(files[0].read_text().replace("nmap_version=7.993", "nmap_version=7.992"))
    monkeypatch.setattr(nmap_release, "verify_signature", lambda *_a: None)
    with pytest.raises(ValueError, match="nmap_version"):
        nmap_release.release_assets("7.993", source, tmp_path / "out", digest, IMAGE_REF, files)


@pytest.mark.parametrize("missing", ["nmap-7.993.tar.bz2", "nmap-7.993.tar.bz2.asc", "nmap_gpgkeys.txt"])
def test_nmap_release_assets_reject_a_missing_source_file(monkeypatch, tmp_path, missing):
    source, digest, files = release_inputs(tmp_path)
    (source / missing).unlink()
    monkeypatch.setattr(nmap_release, "verify_signature", lambda *_a: None)
    with pytest.raises(ValueError, match="missing file"):
        nmap_release.release_assets("7.993", source, tmp_path / "out", digest, IMAGE_REF, files)


def test_nmap_release_assets_reject_a_missing_provenance_file(monkeypatch, tmp_path):
    source, digest, files = release_inputs(tmp_path)
    monkeypatch.setattr(nmap_release, "verify_signature", lambda *_a: None)
    with pytest.raises(ValueError, match="missing file"):
        nmap_release.release_assets(
            "7.993", source, tmp_path / "out", digest, IMAGE_REF, [*files, tmp_path / "gone.txt"]
        )


def test_nmap_release_assets_reject_a_wrong_version_for_the_archive(monkeypatch, tmp_path):
    source, digest, files = release_inputs(tmp_path)
    monkeypatch.setattr(nmap_release, "verify_signature", lambda *_a: None)
    with pytest.raises(ValueError, match="missing file"):
        nmap_release.release_assets("7.994", source, tmp_path / "out", digest, IMAGE_REF, files)


def test_nmap_release_assets_reject_a_repeated_architecture(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="architecture"):
        run_release_assets(monkeypatch, tmp_path, archs=("amd64", "amd64"))


def test_nmap_release_assets_abort_on_a_failed_signature(monkeypatch, tmp_path):
    source, digest, files = release_inputs(tmp_path)
    homes = []

    def reject(_archive, _signature, _keyfile, homedir):
        assert homedir.is_dir()
        homes.append(homedir)
        raise ValueError("Nmap signature is invalid or was made by an untrusted key: x")

    monkeypatch.setattr(nmap_release, "verify_signature", reject)
    with pytest.raises(ValueError, match="untrusted key"):
        nmap_release.release_assets("7.993", source, tmp_path / "out", digest, IMAGE_REF, files)
    assert not (tmp_path / "out").exists()
    assert homes and not homes[0].exists()


@pytest.mark.parametrize("image_ref", ["justup/justup:latest", "justup@sha256:abc", ""])
def test_nmap_release_assets_require_an_image_digest_reference(tmp_path, image_ref):
    source, digest, files = release_inputs(tmp_path)
    with pytest.raises(ValueError, match="image reference"):
        nmap_release.release_assets("7.993", source, tmp_path / "out", digest, image_ref, files)


def test_nmap_download_refuses_non_https_urls(tmp_path):
    with pytest.raises(ValueError, match="non-HTTPS"):
        nmap_release.download("http://nmap.org/dist/x", tmp_path / "x", limit=10)


def test_nmap_download_refuses_https_downgrade_redirect():
    request = nmap_release.urllib.request.Request("https://nmap.org/dist/file")
    with pytest.raises(ValueError, match="non-HTTPS"):
        nmap_release.HttpsRedirect().redirect_request(request, None, 302, "Found", {}, "http://nmap.org/dist/file")


def test_nmap_cli_reports_usage_and_errors(capsys):
    assert nmap_release.main(["bogus"]) == 2
    assert nmap_release.main(["fetch", "bad version", "/nonexistent-out"]) == 1
    assert "invalid Nmap version" in capsys.readouterr().err


def test_dockerfile_nmap_stage_builds_the_pinned_source_without_fixed_version_package_or_default():
    text = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    stage = text[text.index("AS nmap-builder") : text.index("AS signal-cli-src")]
    for arg in ("NMAP_VERSION", "NMAP_SOURCE_SHA256"):
        assert f"\nARG {arg}\n" in stage  # mandatory, no default value
    assert 'fetch "$version" /tmp/nmap "$source_sha256"' in stage  # hash is enforced in the builder
    assert not re.search(r"nmap[-= ]\d+\.\d+", stage.replace("nmap-${version}", ""))
    assert not re.search(r"apt-get install[^\n]*\bnmap\b", text)
    assert "rpm2cpio" not in stage and "NMAP_RPM" not in stage
    assert "nmap-release.py latest" not in stage.split("RUN <<'EOF'", 1)[1]  # no resolution cached in a RUN


def test_dockerfile_runtime_copies_only_explicit_nmap_paths():
    text = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    copies = re.findall(r"^COPY --from=nmap-builder (\S+) (\S+)$", text, re.MULTILINE)
    assert copies == [
        ("/out/usr/bin/nmap", "/usr/bin/nmap"),
        ("/out/usr/share/nmap", "/usr/share/nmap"),
        ("/out/usr/share/doc/nmap", "/usr/share/doc/nmap"),
    ]
    runtime = text[text.index("AS runtime") :]
    assert not re.search(r"\b(build-essential|gcc|make|configure)\b", runtime)


def nmap_workflow_problems(workflow: str, builder_fields: set[str]) -> list[str]:
    """Contract between docker-build.yml, nmap-release.py and the fields the Dockerfile builder writes."""
    problems = []
    if re.search(r"nmap_rpm|NMAP_RPM|artifact_sha256|nmap-release\.py fetch[^\n]*\$nmap_rpm", workflow):
        problems.append("workflow still uses the RPM contract (nmap_rpm / NMAP_RPM / artifact_sha256)")
    if 'tools/nmap-release.py latest)"' not in workflow:
        problems.append("meta does not resolve the version with `nmap-release.py latest`")
    if not re.search(r'nmap-release\.py fetch "\$nmap_version" "\$verify_dir"', workflow):
        problems.append("meta does not call `fetch VERSION DIR` with the new signature")
    build = workflow[workflow.index("- name: Build image for smoke tests") :]
    build = build[: build.index("- name: Confirm built image identity")]
    for arg, source in (("NMAP_VERSION", "nmap_version"), ("NMAP_SOURCE_SHA256", "nmap_source_sha256")):
        if build.count(f"{arg}: ${{{{ needs.meta.outputs.{source} }}}}") != 1:
            problems.append(f"{arg} is not mapped once from meta into the build step environment")
        if build.count(f'--build-arg "{arg}=${arg}"') != 1:
            problems.append(f"build-arg {arg} does not read the quoted step environment value")
    gate = workflow[workflow.index("Verify Nmap TCP and UDP in the runtime image") :]
    gate = gate[: gate.index("- name: Upload Nmap provenance")]
    problems.extend(
        f"provenance gate does not check '{field}' written by the builder"
        for field in sorted(builder_fields)
        if f"{field}=" not in gate
    )
    if not re.search(r"--entrypoint sha256sum [^\n]*/usr/bin/nmap", gate) or "binary_sha256=${shipped}" not in gate:
        problems.append("gate does not compare the shipped /usr/bin/nmap hash with binary_sha256")
    if "- binary " not in gate or "verify-nmap-worker.py" not in workflow:
        problems.append("gate lacks the ELF/library check or the -sV worker scan")
    if "build_method=verified-source" not in gate:
        problems.append("gate does not require build_method=verified-source on every architecture")
    return problems


def dockerfile_builder_fields() -> set[str]:
    text = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    stage = text[text.index("AS nmap-builder") : text.index("AS signal-cli-src")]
    block = stage[stage.index("cat /tmp/nmap/provenance.txt") : stage.index("> /out/usr/share/doc/nmap/PROVENANCE.txt")]
    # provenance.txt (nmap_version, source_*, signing_key_fingerprint) is copied; the builder appends the rest.
    return {"nmap_version", "source_sha256", "signing_key_fingerprint"} | set(
        re.findall(r"(?:'|\\n)([a-z][a-z0-9_]*)=", block)
    )


def test_builder_writes_the_provenance_fields_the_release_contract_names():
    assert dockerfile_builder_fields() >= {
        "architecture",
        "build_method",
        "binary_sha256",
        "runtime_dependencies",
        "bundled_libraries",
        "nmap_version",
        "source_sha256",
        "signing_key_fingerprint",
    }


def nmap_builder_stage() -> str:
    text = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    return text[text.index("AS nmap-builder") : text.index("AS signal-cli-src")]


def test_nmap_links_pcre2_and_zlib_from_debian_and_drops_the_unused_ssh2():
    # Trivy only sees dpkg-owned libraries: every library that can come from Debian must.
    stage = nmap_builder_stage()
    assert "libpcre2-dev" in stage
    assert "--with-libpcre=included" not in stage and "--with-libz=included" not in stage
    assert "--without-libssh2" in stage  # libssh2 serves NSE only, and NSE is not built
    # An autodetect fallback to the bundled copy must fail the build, not ship silently.
    assert "libpcre2-8.so.0" in stage and "nmap-libz" in stage and "nmap-libpcre2" in stage
    # zlib is no direct NEEDED entry of the binary, so the banner must name the Debian copy positively.
    assert "libz-[0-9]" in stage and "libpcre2-[0-9]" in stage
    # "! cmd" is ignored by "set -e": a negative check must be an explicit if.
    # This guard covers the builder stage only.
    assert not re.search(r"^!\s", stage, re.MULTILINE)


def test_runtime_stage_compares_the_builder_library_list_with_its_own_ldd_result():
    text = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    pipeline = r"awk '/=>/ \{print \$1\}' [^|]+ \| sort \| paste -sd, -"
    # Both stages derive the list with the same pipeline, so the comparison is like for like.
    assert re.search(r"runtime_dependencies=%s\\n' \"\$\(" + pipeline, nmap_builder_stage())
    runtime = text[text.index("AS runtime") :]
    assert re.search(r'runtime_dependencies="\$\(' + pipeline, runtime)
    # A mismatch must exit non-zero and must not be swallowed.
    match = re.search(
        r'test "\$builder_dependencies" = "\$runtime_dependencies"\s*\\?\s*\|\|\s*\{[^\n]*exit 1', runtime
    )
    assert match, "the library comparison must exit 1 on a mismatch"
    assert "|| true" not in runtime[match.start() : match.end() + 200]


def test_adoptium_key_is_pinned_by_its_exact_fingerprint():
    text = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    stage = text[text.index("AS jre-builder") : text.index("AS runtime")]
    assert "--show-keys --with-colons" in stage
    assert re.search(r'test "\$fingerprints" = "[0-9A-F]{40}"', stage)


def test_nmap_composition_is_recorded_for_bundled_and_system_libraries():
    text = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    stage = nmap_builder_stage()
    assert "bundled_libraries=" in stage
    for lib in ("libpcap", "libdnet", "liblinear"):
        assert lib in stage[stage.index("bundled_libraries=") :]
    runtime = text[text.index("AS runtime") :]
    assert "system_libraries=" in runtime and "dpkg-query" in runtime
    assert re.search(r"^\s+libpcre2-8-0 \\$", runtime, re.MULTILINE)  # explicit, not only inherited from the base


def test_release_workflow_matches_the_nmap_release_tool_and_the_builder_contract():
    workflow = (ROOT / ".github" / "workflows" / "docker-build.yml").read_text(encoding="utf-8")
    assert nmap_workflow_problems(workflow, dockerfile_builder_fields()) == []


def test_contract_check_rejects_the_rpm_era_workflow():
    workflow = (ROOT / ".github" / "workflows" / "docker-build.yml").read_text(encoding="utf-8")
    old = workflow.replace('--build-arg "NMAP_SOURCE_SHA256=', '--build-arg "NMAP_RPM=').replace(
        "binary_sha256=${shipped}", "artifact_sha256"
    )
    problems = nmap_workflow_problems(old, dockerfile_builder_fields())
    assert any("RPM contract" in p for p in problems)
    assert any("NMAP_SOURCE_SHA256" in p for p in problems)
    assert any("binary_sha256" in p for p in problems)


@pytest.mark.skipif(sys.platform != "linux", reason="needs a Linux ELF binary")
def test_nmap_worker_check_reads_the_dynamic_section_of_an_elf():
    check = load("verify-nmap-worker")
    tags = check.dynamic_tags(Path(sys.executable).resolve().read_bytes())
    assert 1 in tags  # DT_NEEDED
    assert 5 in tags  # DT_STRTAB


def test_nmap_worker_elf_interpreter_and_truncation_checks():
    check = load("verify-nmap-worker")
    image = bytearray(256)
    check.struct.pack_into("<Q", image, 32, 64)
    check.struct.pack_into("<HH", image, 54, 56, 1)
    check.struct.pack_into("<IIQQQQQQ", image, 64, check.PT_INTERP, 0, 120, 0, 0, 8, 8, 1)
    image[120:128] = b"/bin/sh\0"
    assert check.elf_interpreter(bytes(image)) == "/bin/sh"
    with pytest.raises(check.CheckError):
        check.elf_interpreter(image[:40])
    damaged = bytearray(image)
    for kind, offset, _size in check.program_headers(image):
        if kind == check.PT_INTERP:
            damaged[offset] = 0
            break
    with pytest.raises(check.CheckError, match="interpreter"):
        check.elf_interpreter(bytes(damaged))


def test_nmap_worker_capabilities_require_all_ids_and_inheritable_caps(monkeypatch):
    check = load("verify-nmap-worker")
    worker = {
        "Uid": "10001 10001 10001 10001",
        "Gid": "10001 10001 10001 10001",
        "NoNewPrivs": "1",
        **dict.fromkeys(("CapEff", "CapPrm", "CapInh", "CapAmb"), f"{check.NET_RAW:x}"),
    }
    web = {
        "Uid": "1000 1000 1000 1000",
        "Gid": "1000 1000 1000 1000",
        "NoNewPrivs": "1",
        **dict.fromkeys(("CapEff", "CapPrm", "CapInh", "CapAmb"), "0"),
    }
    monkeypatch.setattr(check, "processes", lambda: {"worker": worker, "web": web})
    check.check_capabilities()
    for key, bad in (("Uid", "10001 0 10001 10001"), ("Gid", "10001 10001 0 10001"), ("CapInh", "0")):
        original = worker[key]
        worker[key] = bad
        with pytest.raises(check.CheckError):
            check.check_capabilities()
        worker[key] = original


def test_nmap_worker_rejects_duplicate_processes(tmp_path, monkeypatch):
    check = load("verify-nmap-worker")
    for pid in ("10", "11"):
        process = tmp_path / pid
        process.mkdir()
        (process / "cmdline").write_bytes(b"python\0-m\0app.services.nmap_worker\0")
    monkeypatch.setattr(check, "Path", lambda path: tmp_path if path == "/proc" else Path(path))
    monkeypatch.setattr(check, "_status", lambda _pid: {})
    with pytest.raises(check.CheckError, match="multiple worker"):
        check.processes()
