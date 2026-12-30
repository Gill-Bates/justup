#!/usr/bin/env python3
#
# tests/test_runtime_dependencies.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Runtime dependencies resolve from pyproject.toml; official SSLyze artifacts stay verified."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from email.parser import Parser
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

ROOT = Path(__file__).resolve().parent.parent
WHEEL_DIR = ROOT / "docker" / "vendor" / "wheels"
PROVENANCE = ROOT / "docker" / "vendor" / "PROVENANCE.json"
DOCKERFILE = ROOT / "docker" / "Dockerfile"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_WORKFLOW = ROOT / ".github" / "workflows" / "docker-build.yml"
SSLYZE_BUILD_SCRIPT = ROOT / "docker" / "vendor" / "sslyze" / "build-wheel.sh"


def _load_tool(filename: str):
    if "pipeline_common" not in sys.modules:
        common_spec = importlib.util.spec_from_file_location("pipeline_common", ROOT / "tools" / "pipeline_common.py")
        common = importlib.util.module_from_spec(common_spec)
        sys.modules[common_spec.name] = common
        common_spec.loader.exec_module(common)
    spec = importlib.util.spec_from_file_location(
        filename.replace("-", "_").removesuffix(".py"), ROOT / "tools" / filename
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _direct_dependencies() -> list[Requirement]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return [Requirement(d) for d in data["project"]["dependencies"]]


def _runtime_requirements() -> list[str]:
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "pyproject-deps.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.splitlines()


def _provenance() -> dict:
    return json.loads(PROVENANCE.read_text(encoding="utf-8"))


def _sslyze_wheel() -> Path:
    wheels = sorted(WHEEL_DIR.glob("*.whl"))
    assert [w.name for w in wheels if w.name.startswith("sslyze-")] == [w.name for w in wheels], (
        "only the SSLyze wheel is vendored"
    )
    assert len(wheels) == 1, f"expected exactly one vendored wheel, found {[w.name for w in wheels]}"
    return wheels[0]


def _wheel_metadata(wheel: Path):
    with zipfile.ZipFile(wheel) as archive:
        meta_name = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        return Parser().parsestr(archive.read(meta_name).decode("utf-8"))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- pyproject runtime manifest --------------------------------------------------------


def test_runtime_requirements_are_exported_from_pyproject():
    assert _runtime_requirements() == [str(dep) for dep in _direct_dependencies()]


def test_runtime_dependencies_are_exact_pins():
    for dep in _direct_dependencies():
        if dep.url is not None:
            continue
        specs = list(dep.specifier)
        assert len(specs) == 1 and specs[0].operator == "==", f"{dep.name} must be exactly pinned, got {dep}"


# The only URL requirements: the shared gillbates-* packages, pinned by release tag in the private
# python-libraries repository (installed in their own step, see the Dockerfile and ci.yml).
_SHARED_PACKAGE_URL = re.compile(
    r"git\+https://github\.com/Gill-Bates/python-libraries\.git@(gillbates-[a-z-]+)-v\d+\.\d+\.\d+"
    r"#subdirectory=packages/[a-z-]+"
)


def _optional_dependencies() -> dict[str, list[Requirement]]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return {
        extra: [Requirement(d) for d in deps]
        for extra, deps in data["project"].get("optional-dependencies", {}).items()
    }


def test_no_direct_dependency_is_a_url_or_vcs_requirement():
    for dep in [*_direct_dependencies(), *(d for deps in _optional_dependencies().values() for d in deps)]:
        if dep.url is None:
            continue
        match = _SHARED_PACKAGE_URL.fullmatch(dep.url)
        assert match and match.group(1) == dep.name, (
            f"{dep.name} is installed from a URL ({dep.url}); only tag-pinned gillbates-* packages may be"
        )


def test_public_dependencies_of_shared_packages_are_declared_directly():
    """The gillbates wheels are installed with --no-deps, so the manifest must provide what they require."""
    packages = {p["name"]: p for p in tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))["package"]}
    declared = {canonicalize_name(dep.name) for dep in _direct_dependencies()}
    required = {
        entry["name"]
        for name in declared
        if name.startswith("gillbates-")
        for entry in packages[name].get("dependencies", [])
    }
    assert required - declared == set()


def test_runtime_installers_do_not_reference_github_sslyze_sources():
    for rel in ("pyproject.toml", "docker/Dockerfile", ".github/workflows/ci.yml"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        if rel == "pyproject.toml":
            manifest = tomllib.loads(text)
            text = "\n".join(manifest["project"]["dependencies"])
        text = _SHARED_PACKAGE_URL.sub("", text)
        assert not re.search(r"github\.com/nabla-c0d3/sslyze/(archive|tarball|zipball)|git\+https?://", text), rel


def test_runtime_lock_is_removed():
    assert not (ROOT / "docker" / "requirements.lock").exists()


def test_cryptography_is_patched_release():
    requirement = next(dep for dep in _direct_dependencies() if canonicalize_name(dep.name) == "cryptography")
    specs = list(requirement.specifier)
    assert len(specs) == 1 and specs[0].operator == "==", f"cryptography must be exactly pinned, got {requirement}"
    assert Version(specs[0].version) >= Version("50.0.2"), f"cryptography pin must be >=50.0.2, got {requirement}"


def test_vulnerability_ignore_entries_are_documented_and_expire():
    # No open-ended ignores: every entry needs an `exp:` date and a comment line directly above it.
    lines = (ROOT / ".trivyignore").read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        assert re.fullmatch(r"(CVE-\d{4}-\d{4,}|GHSA(-[0-9a-z]{4}){3}) exp:\d{4}-\d{2}-\d{2}", line), line
        assert i > 0 and lines[i - 1].lstrip().startswith("#"), f"{line}: missing justification comment"


# --- official SSLyze and retained rebuild tooling ------------------------------------------


def test_sslyze_pin_matches_official_wheel_version_in_manifest():
    tool = _load_tool("verify-sslyze-wheel.py")
    name, version, _, tags = parse_wheel_filename(tool.FILENAME)
    assert name == "sslyze" and str(version) == "7.1.0" and not version.local
    assert next(d for d in _direct_dependencies() if d.name == "sslyze").specifier == f"=={version}"
    assert {str(t) for t in tags} == {"py3-none-any"}, "a platform-specific wheel needs per-arch handling"


def _official_wheel_fixture(tmp_path: Path, *, version: str = "7.1.0", crypto: str = "cryptography<52,>=43"):
    tool = _load_tool("verify-sslyze-wheel.py")
    wheel = tmp_path / tool.FILENAME
    prefix = "sslyze-7.1.0.dist-info/"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(
            prefix + "METADATA",
            f"Metadata-Version: 2.4\nName: sslyze\nVersion: {version}\n"
            f"License-File: LICENSE.txt\nRequires-Dist: {crypto}\n",
        )
        archive.writestr(prefix + "WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(prefix + "RECORD", "")
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text('[project]\ndependencies = ["sslyze==7.1.0"]\n', encoding="utf-8")
    return tool, wheel, manifest


def test_official_wheel_checks_manifest_hash_and_metadata(tmp_path, monkeypatch):
    tool, wheel, manifest = _official_wheel_fixture(tmp_path)
    monkeypatch.setattr(tool, "SHA256", _sha256(wheel))
    tool.verify(wheel, manifest)
    manifest.write_text('[project]\ndependencies = ["sslyze==6.3.1+justup.1"]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="manifest pin"):
        tool.verify(wheel, manifest)


@pytest.mark.parametrize("failure", ["hash", "missing", "version", "crypto", "symlink"])
def test_official_wheel_rejects_invalid_artifacts(tmp_path, monkeypatch, failure):
    tool, wheel, manifest = _official_wheel_fixture(
        tmp_path,
        version="6.3.1" if failure == "version" else "7.1.0",
        crypto="cryptography<47,>=43" if failure == "crypto" else "cryptography<52,>=43",
    )
    monkeypatch.setattr(tool, "SHA256", _sha256(wheel))
    if failure == "hash":
        wheel.write_bytes(wheel.read_bytes() + b"\0")
    elif failure == "missing":
        wheel.unlink()
    elif failure == "symlink":
        other = tmp_path / "other.whl"
        wheel.rename(other)
        wheel.symlink_to(other)
    with pytest.raises(ValueError, match=r"SHA-256|regular wheel|metadata|cryptography"):
        tool.verify(wheel, manifest)


def test_official_wheel_fetch_is_pinned_and_fails_closed(tmp_path, monkeypatch):
    tool, wheel, manifest = _official_wheel_fixture(tmp_path)
    data = wheel.read_bytes()
    wheel.unlink()
    monkeypatch.setattr(tool, "SHA256", hashlib.sha256(data).hexdigest())
    calls = []

    def download(command, **kwargs):
        assert kwargs["check"] is False
        calls.append(command)
        wheel.write_bytes(data)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(tool.subprocess, "run", download)
    assert tool.fetch(tmp_path, manifest) == wheel
    assert len(calls) == 1
    assert "--only-binary=:all:" in calls[0] and "--no-deps" in calls[0]
    assert calls[0][-1] == f"{tool.WHEEL_URL}#sha256={tool.SHA256}"
    with pytest.raises(ValueError, match="existing wheel"):
        tool.fetch(tmp_path, manifest)
    wheel.unlink()
    monkeypatch.setattr(
        tool.subprocess, "run", lambda *args, **_kwargs: subprocess.CompletedProcess(args[0], 1, "", "fail")
    )
    with pytest.raises(ValueError, match="download failed"):
        tool.fetch(tmp_path, manifest)
    assert not wheel.exists()


def test_wheel_hash_equals_provenance():
    wheel = _sslyze_wheel()
    actual = _sha256(wheel)
    provenance = _provenance()
    assert provenance["sha256"] == actual
    assert provenance["size_bytes"] == wheel.stat().st_size
    assert provenance["version"] == str(parse_wheel_filename(wheel.name)[1])
    assert re.fullmatch(r"[0-9a-f]{40}", provenance["upstream"]["commit"])
    build_script = (ROOT / "docker" / "vendor" / "sslyze" / "build-wheel.sh").read_text(encoding="utf-8")
    assert f'UPSTREAM_COMMIT="{provenance["upstream"]["commit"]}"' in build_script


def test_vendored_wheel_is_tracked_by_git_and_not_ignored():
    # A gitignored wheel passes locally but is missing from a fresh CI/release checkout.
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    rel = _sslyze_wheel().relative_to(ROOT).as_posix()
    tracked = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", rel], cwd=ROOT, capture_output=True, text=True, check=False
    )
    if tracked.returncode != 0:
        # Before the first commit the wheel may only be staged-to-be; it must at least not be ignored.
        ignored = subprocess.run(["git", "check-ignore", "-q", "--", rel], cwd=ROOT, check=False)
        assert ignored.returncode == 1, f"{rel} is gitignored and cannot be committed"
        pytest.fail(f"{rel} is not tracked by git; run: git add {rel}")


def test_wheel_metadata_license_and_cryptography_range():
    meta = _wheel_metadata(_sslyze_wheel())
    assert meta["Name"] == "sslyze" and meta["Version"] == str(parse_wheel_filename(_sslyze_wheel().name)[1])
    assert "LICENSE.txt" in meta.get_all("License-File", [])
    requires = {canonicalize_name(r.name): r for r in map(Requirement, meta.get_all("Requires-Dist", []))}
    crypto = requires["cryptography"].specifier
    assert crypto.contains("50.0.2"), "wheel must accept the patched cryptography"
    assert not crypto.contains("51.0.0"), "upper bound must stay below the untested 51 line"
    manifest = {canonicalize_name(req.name): req for req in _direct_dependencies()}
    specs = list(manifest["cryptography"].specifier)
    assert len(specs) == 1 and specs[0].operator == "=="
    pinned = Version(specs[0].version)
    assert pinned >= Version("50.0.2"), f"cryptography pin must be >=50.0.2, got {pinned}"
    assert Version("43") <= pinned < Version("52"), f"cryptography pin {pinned} falls outside sslyze 7.1.0 range"


def test_wheel_contents_match_record_and_carry_no_junk():
    with zipfile.ZipFile(_sslyze_wheel()) as archive:
        names = archive.namelist()
        record = next(n for n in names if n.endswith(".dist-info/RECORD"))
        for line in archive.read(record).decode("utf-8").splitlines():
            path, digest, size = line.rsplit(",", 2)
            if not digest:
                continue
            algo, _, value = digest.partition("=")
            data = archive.read(path)
            assert hashlib.new(algo, data).digest() == base64.urlsafe_b64decode(value + "=="), path
            assert int(size) == len(data), path
        assert any(n.endswith(".dist-info/WHEEL") for n in names)
        assert "Tag: py3-none-any" in archive.read(next(n for n in names if n.endswith(".dist-info/WHEEL"))).decode()
        junk = [n for n in names if re.search(r"\.pyc$|(^|/)(tests?|__pycache__|\.git[^/]*)(/|$)", n)]
        assert junk == []
        assert all(n.startswith("sslyze/") or ".dist-info/" in n for n in names)


def test_build_wheel_help_and_unknown_arguments_have_documented_exit_codes():
    help_result = subprocess.run(
        [str(SSLYZE_BUILD_SCRIPT), "--help"], capture_output=True, text=True, timeout=5, check=False
    )
    unknown_result = subprocess.run(
        [str(SSLYZE_BUILD_SCRIPT), "--not-a-valid-option"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert help_result.returncode == 0 and "Usage:" in help_result.stdout
    assert unknown_result.returncode == 2 and "Unknown option" in unknown_result.stderr


def test_build_wheel_selects_exactly_one_expected_filename(tmp_path: Path):
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    expected = output_dir / _sslyze_wheel().name
    expected.touch()
    selected = subprocess.run(
        ["bash", "-c", 'source "$1"; select_wheel "$2"', "bash", str(SSLYZE_BUILD_SCRIPT), str(output_dir)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert selected.returncode == 0 and selected.stdout == str(expected)

    extra = output_dir / "sslyze-9.9.9-py3-none-any.whl"
    extra.touch()
    multiple = subprocess.run(
        ["bash", "-c", 'source "$1"; select_wheel "$2"', "bash", str(SSLYZE_BUILD_SCRIPT), str(output_dir)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert multiple.returncode == 1 and "exactly one" in multiple.stderr


def _provenance_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    wheel = tmp_path / _sslyze_wheel().name
    wheel.write_bytes(_sslyze_wheel().read_bytes())
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(
        f'[project]\ndependencies = ["sslyze=={parse_wheel_filename(wheel.name)[1]}"]\n',
        encoding="utf-8",
    )
    provenance = tmp_path / "PROVENANCE.json"
    provenance.write_text(PROVENANCE.read_text(encoding="utf-8"), encoding="utf-8")
    return wheel, manifest, provenance


def _verify_provenance(wheel: Path, manifest: Path, provenance: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; verify_wheel_provenance "$2" "$3" "$4" "$5"',
            "bash",
            str(SSLYZE_BUILD_SCRIPT),
            str(wheel),
            str(manifest),
            str(provenance),
            sys.executable,
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def test_build_wheel_checks_the_manifest_and_provenance(tmp_path: Path):
    wheel, manifest, provenance = _provenance_fixture(tmp_path)
    good = _verify_provenance(wheel, manifest, provenance)
    assert good.returncode == 0, good.stderr

    manifest.write_text('[project]\ndependencies = ["sslyze==6.3.1"]\n', encoding="utf-8")
    bad_manifest = _verify_provenance(wheel, manifest, provenance)
    assert bad_manifest.returncode == 1 and "manifest pin" in bad_manifest.stderr

    manifest.write_text(
        f'[project]\ndependencies = ["sslyze=={parse_wheel_filename(wheel.name)[1]}"]\n',
        encoding="utf-8",
    )
    data = json.loads(provenance.read_text(encoding="utf-8"))
    data["sha256"] = "0" * 64
    provenance.write_text(json.dumps(data), encoding="utf-8")
    bad_provenance = _verify_provenance(wheel, manifest, provenance)
    assert bad_provenance.returncode == 1 and "SHA-256" in bad_provenance.stderr


def test_build_wheel_hardening_contract_is_enforced_in_ci_tests():
    text = SSLYZE_BUILD_SCRIPT.read_text(encoding="utf-8")
    assert 'BUILD_PYTHON_VERSION="3.13.5"' in text
    assert "umask 0002" in text
    assert "unshare --net --" in text
    assert 'flock -x "$BUILD_LOCK_FD"' in text
    assert 'mv -f -- "$temp_wheel" "$final_wheel"' in text
    assert 'sha256sum -- "$path"' in text
    assert 'find "$out"' not in text and "head -n 1" not in text


# --- installers: Dockerfile and CI ----------------------------------------------------------


def test_dockerfile_resolves_manifest_wheels_and_checks_official_sslyze():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "COPY pyproject.toml /build/pyproject.toml" in text
    assert "COPY tools/pyproject-deps.py /build/tools/pyproject-deps.py" in text
    assert "docker/vendor" not in _dockerfile_stage(text, "deps-builder")
    assert "docker/requirements.lock" not in text
    stage = _dockerfile_stage(text, "deps-builder")
    export = stage.index("python /build/tools/pyproject-deps.py")
    start = stage.rfind("RUN ", 0, export)
    assert start >= 0, "runtime manifest export must be part of a Docker RUN step"
    end = stage.index("pip check", export) + len("pip check")
    command = stage[start:end].replace("\\\n", " ")
    mount = re.search(r"--mount=type=bind,from=wheels,target=(\S+)", command)
    assert mount, "dependency artifacts must come from the named wheels context"
    wheel_path = str(Path(mount.group(1)) / _load_tool("verify-sslyze-wheel.py").FILENAME)
    for flag in ("--only-binary=:all:", wheel_path, "-r /tmp/requirements-runtime.txt"):
        assert flag in command, f"Dockerfile install step lacks {flag}"
    assert "--require-hashes" not in command, "runtime versions resolve from the manifest at build time"
    assert _load_tool("verify-sslyze-wheel.py").SHA256 in stage
    assert "metadata.get_all('Version') != ['7.1.0']" in stage
    assert "crypto != ['cryptography<52,>=43']" in stage
    assert "--mount=type=bind,from=wheels,target=/tmp/libs-wheels" in stage
    assert not re.search(r"pip install[^\n]*(--upgrade|setuptools|wheel)", text), (
        "no unpinned build tooling at install time"
    )
    assert not re.search(r"apt-get install[^&]*\b(gcc|g\+\+)\b", _dockerfile_stage(text, "deps-builder")), (
        "no compiler in the Python dependency stage"
    )
    assert "pip" in text.split("AS clean-deps")[1].split("AS app-source")[0], (
        "pip must still be stripped after pip check"
    )


def test_release_build_date_refreshes_floating_runtime_dependencies():
    stage = _dockerfile_stage(DOCKERFILE.read_text(encoding="utf-8"), "deps-builder")
    assert "ARG BUILD_DATE=local" in stage
    assert 'test -n "$BUILD_DATE"' in stage
    release = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    build_step = release.split("- name: Build image for smoke tests", 1)[1]
    build_step = build_step.split("- name: Confirm built image identity", 1)[0]
    assert "BUILD_DATE: ${{ needs.meta.outputs.build_date }}" in build_step
    assert '--build-arg "BUILD_DATE=$BUILD_DATE"' in build_step


def _dockerfile_stage(text: str, name: str) -> str:
    """Body of the named build stage, up to the next FROM."""
    match = re.search(rf"^FROM [^\n]* AS {re.escape(name)}\n(.*?)(?=^FROM |\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, f"stage {name} not found in the Dockerfile"
    return match.group(1)


def test_libsignal_build_stage_is_isolated_with_a_pinned_rust_image():
    text = DOCKERFILE.read_text(encoding="utf-8")
    first_from = text.index("\nFROM ")
    default = re.search(r"^ARG RUST_IMAGE=(\S+)$", text[:first_from], re.MULTILINE)
    assert default, "RUST_IMAGE must be a global ARG with a default, declared before the first FROM"
    assert re.fullmatch(r"rust:\d+\.\d+\.\d+[\w.-]*@sha256:[0-9a-f]{64}", default.group(1)), (
        "RUST_IMAGE must name an exact Rust release and a digest"
    )
    assert re.search(r"^FROM --platform=\$BUILDPLATFORM \$\{RUST_IMAGE\} AS libsignal-build$", text, re.MULTILINE)
    # The compiler lives only in this stage; neither the Python dependency nor the runtime stage has one.
    build = _dockerfile_stage(text, "libsignal-build")
    for cross in ("gcc-aarch64-linux-gnu", "gcc-x86-64-linux-gnu"):
        assert cross in build, f"libsignal-build must be able to cross-compile with {cross}"
    assert "libsignal_jni_aarch64.so" in build and "libsignal_jni_amd64.so" in build, (
        "libsignal is built from source for both architectures"
    )
    for stage in ("deps-builder", "runtime"):
        body = _dockerfile_stage(text, stage)
        assert "libsignal-build" not in body and not re.search(r"apt-get install[^&]*\b(gcc|g\+\+|clang)", body)
    # Only the built library crosses into the final image, via the scratch stage.
    assert "COPY --from=libsignal-native / " in _dockerfile_stage(text, "signal-cli-dist")
    assert "COPY --from=libsignal-build" in _dockerfile_stage(text, "libsignal-native")
    # The upstream prebuilt libraries are replaced by the built one, never kept.
    assert "/libsignal-native/" in _dockerfile_stage(text, "signal-cli-dist")


def test_ci_resolves_runtime_manifest_and_checks_all_wheels():
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "docker/requirements.lock" not in text
    assert "verify_wheel_provenance" not in text
    assert 'python tools/pyproject-deps.py > "$RUNNER_TEMP/requirements-all.txt"' in text
    assert "grep -v ' @ git+'" in text, "the wheel-only step must exclude the git-pinned shared packages"
    assert "pip install --only-binary=:all:" in text
    assert "pip check" in text
    assert "--find-links docker/vendor/wheels" not in text
    assert text.count('python tools/verify-sslyze-wheel.py fetch "$WHEELS_DIR"') == 1
    assert text.count('python tools/verify-sslyze-wheel.py verify "$WHEELS_DIR/sslyze-7.1.0-py3-none-any.whl"') == 3
    assert text.count('"$WHEELS_DIR/sslyze-7.1.0-py3-none-any.whl" -r "$RUNNER_TEMP/requirements-runtime.txt"') == 4
    assert "name: sslyze-wheel" in text and "needs: [workflows, manifest, container, frontend, source-scan]" in text
    assert "pip install --require-hashes" not in text
    assert 'pip download --quiet --dest "$RUNNER_TEMP/wheels-${arch}"' in text
    assert "--no-deps --require-hashes" not in text


# --- install failure modes (offline, no dependencies) --------------------------------------------


def _pip_install(requirements: Path, find_links: Path) -> subprocess.CompletedProcess:
    # Exercise local wheel discovery without resolving unrelated dependencies or using the network.
    if importlib.util.find_spec("pip") is None:
        message = "pip is not installed in this interpreter (e.g. a bare uv venv)"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    with tempfile.TemporaryDirectory(dir=requirements.parent) as target:
        command = [sys.executable, "-m", "pip", "install", "--target", target, "--no-deps", "--no-index"]
        command += ["--no-cache-dir", "--only-binary=:all:"]
        command += ["--find-links", str(find_links), "-r", str(requirements)]
        return subprocess.run(command, capture_output=True, text=True, timeout=180, check=False)


def _sslyze_requirement(tmp_path: Path) -> Path:
    version = str(parse_wheel_filename(_sslyze_wheel().name)[1])
    path = tmp_path / "req.txt"
    path.write_text(f"sslyze=={version}\n", encoding="utf-8")
    return path


def test_install_finds_vendored_sslyze_wheel_without_network(tmp_path):
    requirements = _sslyze_requirement(tmp_path)
    assert _pip_install(requirements, WHEEL_DIR).returncode == 0, "the vendored wheel must install"

    empty = tmp_path / "empty"
    empty.mkdir()
    assert _pip_install(requirements, empty).returncode != 0, "a missing wheel must abort the install"


def test_tampered_wheel_bytes_are_rejected_by_provenance_check(tmp_path):
    wheel = _sslyze_wheel()
    forged = tmp_path / wheel.name
    forged.write_bytes(wheel.read_bytes() + b"\0")
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(
        f'[project]\ndependencies = ["sslyze=={parse_wheel_filename(wheel.name)[1]}"]\n',
        encoding="utf-8",
    )
    provenance = tmp_path / "PROVENANCE.json"
    provenance.write_text(PROVENANCE.read_text(encoding="utf-8"), encoding="utf-8")
    result = _verify_provenance(forged, manifest, provenance)
    assert result.returncode == 1 and "SHA-256" in result.stderr


# --- release workflow: installed-version capture -------------------------------------------------


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("cryptography>=50.0.2", "cryptography"),
        ("Pillow", "pillow"),
        ("python_multipart", "python-multipart"),
        ("sslyze==6.3.1+justup.1", "sslyze"),
        ("uvicorn[standard]>=0.30; python_version >= '3.13'", "uvicorn"),
        ("sslyze @ https://example.invalid/pkg/sslyze-1.0.tar.gz", "sslyze"),
    ],
)
def test_distribution_name_is_parsed_from_requirement_expression(expression, expected):
    assert _load_tool("image-dependency-versions.py").distribution_name(expression) == expected


def test_installed_versions_are_read_for_expression_and_url_requirements(tmp_path):
    tool = _load_tool("image-dependency-versions.py")
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "x"\nversion = "9.9.9"\n'
        'dependencies = ["packaging>=24", "Pytest ; python_version >= \'3.13\'", "pluggy @ https://example.invalid/pluggy.tar.gz"]\n',
        encoding="utf-8",
    )
    lines = tool.collect(pyproject)
    values = dict(line.split("=", 1) for line in lines)
    assert values["app_version"] == "9.9.9"
    for name in ("packaging", "pytest", "pluggy"):
        assert re.fullmatch(r"\d+(\.\d+)*\S*", values[name]), values
    assert "packaging>=24" not in "".join(lines), "requirement expressions must not be used as keys"


def test_release_workflow_uses_the_name_parsing_script():
    text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    assert "tools/image-dependency-versions.py" in text
    assert "metadata.version(dependency)" not in text


# --- release version shape: PR gate and release workflow must agree ---------------------------------

_VERSION_RE = re.compile(r"grep -qE '(\^\[0-9\]\+\\\.\[0-9\]\+\\\.\[0-9\]\+\(-[^']*\)\?\$)'")


def _workflow_version_patterns(path: Path) -> list[str]:
    return _VERSION_RE.findall(path.read_text(encoding="utf-8"))


def test_release_version_pattern_is_identical_in_pr_gate_and_release_workflow():
    ci = _workflow_version_patterns(CI_WORKFLOW)
    release = _workflow_version_patterns(RELEASE_WORKFLOW)
    assert len(ci) == 1 and len(release) == 1
    assert ci == release


@pytest.mark.parametrize(
    ("version", "valid"),
    [
        ("1.0.0", True),
        ("1.0.0-rc.1", True),
        ("1.0.0-beta", True),
        ("1.0", False),
        ("1", False),
        ("v1.0.0", False),
        ("1.0.0-", False),
        ("1.0.0-rc..1", False),
        ("1.0.0+build", False),
        ("1.0.0 ", False),
        ("", False),
    ],
)
def test_release_version_pattern_accepts_only_release_shaped_versions(version, valid):
    (pattern,) = _workflow_version_patterns(RELEASE_WORKFLOW)
    assert bool(re.search(pattern, version)) is valid


def test_release_never_moves_latest_for_prerelease():
    text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    start = text.index('if [[ "$VERSION" == *-* ]]; then')
    prerelease_branch = text[start : text.index("\n          fi\n", start)]
    assert ":latest" not in prerelease_branch
    assert text.index('"${IMAGE_NAME}:latest"', start) > start
