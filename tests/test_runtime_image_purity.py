#!/usr/bin/env python3
#
# tests/test_runtime_image_purity.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""tools/verify-runtime-image.py and tools/private-package-check.py against synthetic inputs."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("verify_runtime_image", ROOT / "tools" / "verify-runtime-image.py")
tool = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = tool
SPEC.loader.exec_module(tool)

# private-package-check.py imports its sibling pipeline_common.
sys.path.insert(0, str(ROOT / "tools"))
PACKAGE_SPEC = importlib.util.spec_from_file_location("private_package_check", ROOT / "tools/private-package-check.py")
package_check = importlib.util.module_from_spec(PACKAGE_SPEC)
PACKAGE_SPEC.loader.exec_module(package_check)


def touch(root: Path, relative: str, content: bytes = b"x") -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)


def make_image_root(root: Path) -> Path:
    """A minimal clean runtime tree with the required scanner and native tools."""
    touch(root, "opt/signal-cli/bin/signal-cli")
    touch(root, "opt/java/bin/java")
    for path in (
        "usr/bin/nmap",
        "usr/share/nmap/nmap-services",
        "usr/share/nmap/nmap-service-probes",
        "usr/share/doc/nmap/LICENSE",
        "usr/share/doc/nmap/PROVENANCE.txt",
        "usr/share/doc/nmap/NOTICE.txt",
    ):
        touch(root, path)
    touch(root, "usr/local/bin/python3")
    touch(root, "usr/lib/x86_64-linux-gnu/libz.so.1")
    touch(root, "usr/local/lib/python3.13/config-3.13-x86_64-linux-gnu/python.o")
    (root / "tmp").mkdir()
    (root / "usr/src").mkdir(parents=True)
    jar = root / "opt/signal-cli/lib/libsignal-client-0.1.0.jar"
    jar.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(jar, "w") as archive:
        archive.writestr("libsignal_jni_amd64.so", b"\x7fELF")
        archive.writestr("org/signal/Example.class", b"class")
    return root


def problems(root: Path, arch: str = "amd64") -> list[str]:
    return tool.missing_required(root, arch) + tool.tree_violations(root)


def test_clean_image_passes_and_required_native_libraries_are_not_flagged(tmp_path):
    assert problems(make_image_root(tmp_path)) == []


@pytest.mark.parametrize(
    "relative",
    [
        "usr/bin/gcc",
        "usr/bin/g++",
        "usr/bin/cc",
        "usr/bin/x86_64-linux-gnu-gcc-14",
        "usr/bin/clang-19",
        "usr/bin/cmake",
        "usr/bin/make",
        "usr/local/bin/cargo",
        "usr/local/cargo/bin/rustc",
        "opt/java/bin/javac",
        "opt/java/bin/jlink",
        "root/.cargo/registry/index",
        "root/.rustup/settings.toml",
        "root/.cache/pip/http/a",
        "home/justup/.cache/pip/a",
        "src/.git/HEAD",
        "app/.pytest_cache/v/cache",
        "usr/lib/jvm/temurin-25/bin/java",
        "build/pyproject.toml",
        "src/libsignal/Cargo.lock",
        "usr/lib/foo.o",
        "opt/target/release/deps/libx.rlib",
        "usr/lib/libfoo.a",
        "usr/local/lib/python3.13/site-packages/matplotlib/__init__.py",
        "usr/local/lib/python3.13/site-packages/numpy/__init__.py",
        "usr/local/lib/python3.13/site-packages/contourpy/__init__.py",
        "usr/local/lib/python3.13/site-packages/numpy-2.5.4.dist-info/METADATA",
        "usr/local/lib/python3.13/site-packages/numpy.libs/libopenblas.so",
        "usr/local/lib/python3.13/site-packages/other/libunused.a",
        "root/.docker/config.json",
        "root/.netrc",
        "usr/bin/autoconf",
        "usr/bin/automake",
        "usr/bin/libtoolize",
        "usr/bin/rpm2cpio",
        "usr/bin/gpg",
        "usr/lib/libpcap.la",
        "opt/nmap-7.993.tar.bz2",
        "var/lib/nmap-7.993-1.x86_64.rpm",
        "usr/share/nmap/nmap-7.993.tar.bz2.asc",
        "opt/nmap_gpgkeys.txt",
        "opt/provenance.txt",
        "opt/nmap-7.993/configure/config.log.o",
        "home/justup/.gnupg/pubring.kbx",
    ],
)
def test_build_tool_cache_source_and_object_artifacts_fail(tmp_path, relative):
    root = make_image_root(tmp_path)
    touch(root, relative)
    found = problems(root)
    assert found and any("/" + relative.split("/")[0] in entry or relative in entry for entry in found), found


@pytest.mark.parametrize("directory", ["tmp", "var/tmp", "usr/src"])
def test_leftovers_in_scratch_directories_fail(tmp_path, directory):
    root = make_image_root(tmp_path)
    touch(root, f"{directory}/hsperfdata_root/12")
    assert any("leftovers" in entry for entry in problems(root))


def test_tool_names_outside_bin_directories_are_not_flagged(tmp_path):
    root = make_image_root(tmp_path)
    touch(root, "usr/share/doc/make")
    touch(root, "usr/lib/python3/dist-packages/jar")
    assert problems(root) == []


@pytest.mark.parametrize(
    "missing",
    ["opt/signal-cli/bin/signal-cli", "opt/java/bin/java", "usr/bin/nmap", "usr/share/nmap/nmap-service-probes"],
)
def test_missing_required_file_fails(tmp_path, missing):
    root = make_image_root(tmp_path)
    (root / missing).unlink()
    assert any("required file is missing" in entry for entry in problems(root))


def test_libsignal_jar_without_native_library_fails(tmp_path):
    root = make_image_root(tmp_path)
    with zipfile.ZipFile(root / "opt/signal-cli/lib/libsignal-client-0.1.0.jar", "w") as archive:
        archive.writestr("org/signal/Example.class", b"class")
    assert any("libsignal_jni" in entry for entry in problems(root))


def test_unsupported_architecture_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="unsupported"):
        tool.missing_required(make_image_root(tmp_path), "riscv64")


def build_image_archive(path: Path, layers: list[dict[str, bytes | None]]) -> None:
    """A docker-save-shaped archive; a value of None marks a whiteout (deletion)."""
    names = []
    with tarfile.open(path, "w") as image:
        for number, files in enumerate(layers):
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w") as layer:
                for name, content in files.items():
                    directory, _, base = name.rpartition("/")
                    data_ = b"" if content is None else content
                    info = tarfile.TarInfo(name if content is not None else f"{directory}/.wh.{base}")
                    info.size = len(data_)
                    layer.addfile(info, io.BytesIO(data_))
            data = buffer.getvalue()
            layer_name = f"blobs/layer{number}.tar"
            info = tarfile.TarInfo(layer_name)
            info.size = len(data)
            image.addfile(info, io.BytesIO(data))
            names.append(layer_name)
        manifest = json.dumps([{"Layers": names}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(manifest)
        image.addfile(info, io.BytesIO(manifest))


@pytest.mark.parametrize(
    "relative",
    [
        "usr/local/lib/python3.13/site-packages/pip/__init__.py",
        "usr/local/lib/python3.13/site-packages/setuptools/__init__.py",
        "usr/local/lib/python3.13/site-packages/wheel/__init__.py",
        "usr/local/lib/python3.13/site-packages/pkg_resources/__init__.py",
        "usr/local/lib/python3.13/site-packages/pip-25.0.dist-info/METADATA",
        "usr/local/bin/pip3.13",
        "usr/local/bin/wheel",
    ],
)
def test_visible_python_package_tooling_fails_the_file_system_check(tmp_path, relative):
    root = make_image_root(tmp_path)
    touch(root, relative)
    assert any("package tooling" in line for line in problems(root))


def test_bundled_ensurepip_wheel_is_not_allowed_in_the_runtime(tmp_path):
    root = make_image_root(tmp_path)
    touch(root, "usr/local/lib/python3.14/ensurepip/_bundled/pip.whl")
    assert any("bundled Python package installer" in line for line in problems(root))


def test_layer_scan_rejects_non_file_manifest(tmp_path):
    archive = tmp_path / "image.tar"
    with tarfile.open(archive, "w") as image:
        info = tarfile.TarInfo("manifest.json")
        info.type = tarfile.DIRTYPE
        image.addfile(info)
    with pytest.raises(ValueError, match="manifest is not a regular file"):
        tool.layer_violations(archive)


def test_package_tooling_in_a_base_layer_is_not_a_layer_violation(tmp_path):
    archive = tmp_path / "image.tar"
    build_image_archive(archive, [{"usr/local/lib/python3.13/site-packages/pip/__init__.py": b"x"}, {}])
    assert tool.layer_violations(archive) == []


def test_layer_scan_finds_artifact_that_a_later_layer_deleted(tmp_path):
    archive = tmp_path / "image.tar"
    build_image_archive(
        archive,
        [{"usr/lib/libz.so.1": b"x"}, {"usr/bin/gcc": b"x", "root/.cargo/env": b"x"}, {"usr/bin/gcc": None}],
    )
    found = tool.layer_violations(archive)
    assert any(entry.startswith("layer 2: /usr/bin/gcc") for entry in found), found
    assert any("/root/.cargo" in entry for entry in found), found


def test_layer_scan_passes_clean_layers(tmp_path):
    archive = tmp_path / "image.tar"
    build_image_archive(archive, [{"usr/lib/libz.so.1": b"x"}])
    assert tool.layer_violations(archive) == []


def test_layer_scan_finds_scratch_artifact_even_when_a_later_layer_deletes_it(tmp_path):
    archive = tmp_path / "image.tar"
    build_image_archive(archive, [{"tmp/build-output.tar.gz": b"artifact"}, {"tmp/build-output.tar.gz": None}])
    found = tool.layer_violations(archive)
    assert any(entry == "layer 1: /tmp/build-output.tar.gz: scratch-directory artifact" for entry in found), found


def test_main_exit_codes(tmp_path, capsys):
    root = make_image_root(tmp_path)
    assert tool.main(["x", "fs", "amd64", str(root)]) == 0
    assert "OK:" in capsys.readouterr().out
    touch(root, "usr/bin/gcc")
    assert tool.main(["x", "fs", "amd64", str(root)]) == 1
    assert "/usr/bin/gcc" in capsys.readouterr().err
    assert tool.main(["x", "layers", str(tmp_path / "missing.tar")]) == 2
    assert tool.main(["x"]) == 2


def test_layer_scan_finds_nmap_build_leftovers_that_a_later_layer_deleted(tmp_path):
    archive = tmp_path / "image.tar"
    build_image_archive(
        archive,
        [
            {"opt/nmap-7.993.tar.bz2": b"x", "opt/nmap-7.993.tar.bz2.asc": b"x", "usr/lib/libssh2.la": b"x"},
            {"opt/nmap-7.993/main.o": b"x", "usr/bin/gcc": b"x"},
            {"opt/nmap-7.993.tar.bz2": None, "opt/nmap-7.993/main.o": None, "usr/bin/gcc": None},
        ],
    )
    found = " ".join(tool.layer_violations(archive))
    for expected in ("nmap-7.993.tar.bz2", ".asc", "libssh2.la", "main.o", "/usr/bin/gcc"):
        assert expected in found, found


@pytest.mark.parametrize(
    "relative", ["usr/bin/mtr", "usr/bin/mtr-packet", "usr/sbin/mtr", "usr/sbin/mtr-packet", "bin/mtr"]
)
def test_mtr_binaries_fail_the_file_system_check(tmp_path, relative):
    root = make_image_root(tmp_path)
    touch(root, relative)
    assert any("mtr" in line for line in problems(root))


@pytest.mark.parametrize(
    ("relative", "content"),
    [
        ("var/lib/dpkg/status", b"Package: mtr-tiny\nStatus: install ok installed\n"),
        ("var/lib/dpkg/info/mtr-tiny.list", b"/usr/bin/mtr\n"),
    ],
)
def test_mtr_tiny_package_entry_fails_the_file_system_check(tmp_path, relative, content):
    root = make_image_root(tmp_path)
    touch(root, relative, content)
    assert any("mtr-tiny" in line for line in problems(root))


def test_dpkg_status_without_mtr_passes(tmp_path):
    root = make_image_root(tmp_path)
    touch(root, "var/lib/dpkg/status", b"Package: iputils-ping\nStatus: install ok installed\n")
    assert problems(root) == []


MODULE = "gillbates_alpha/core.cpython-314-x86_64-linux-gnu.so"


def locked_inputs(tmp_path: Path) -> tuple[Path, Path]:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("httpx==1.0.0\ngillbates-alpha @ git+https://example.invalid/r.git@abc\n")
    lock = tmp_path / "uv.lock"
    lock.write_text('[[package]]\nname = "gillbates-alpha"\nversion = "1.2.3"\n')
    return requirements, lock


def test_prepare_writes_the_verified_checker_and_the_locked_versions(tmp_path, monkeypatch):
    requirements, lock = locked_inputs(tmp_path)
    monkeypatch.setattr(package_check, "download", lambda name, _token: name.encode())
    monkeypatch.setattr(
        package_check, "FILES", {name: hashlib.sha256(name.encode()).hexdigest() for name in package_check.FILES}
    )
    package_check.prepare(tmp_path / "checker", requirements, lock, "token")
    assert (tmp_path / "checker" / "expected.txt").read_text() == "gillbates-alpha==1.2.3\n"
    for name in package_check.FILES:
        assert (tmp_path / "checker" / name).read_bytes() == name.encode()


@pytest.mark.parametrize("failure", ["token", "download", "hash", "requirements", "version"])
def test_prepare_fails_closed(tmp_path, monkeypatch, failure):
    requirements, lock = locked_inputs(tmp_path)

    def download(_name, _token):
        if failure == "download":
            raise OSError("HTTP Error 404")
        return b"tampered"

    monkeypatch.setattr(package_check, "download", download)
    if failure == "requirements":
        requirements.write_text("httpx==1.0.0\n")
    if failure == "version":
        lock.write_text("package = []\n")
    monkeypatch.setenv("PRIVATE_CHECKER_TOKEN", "" if failure == "token" else "token")
    argv = ["prepare", str(tmp_path / "checker"), "--requirements", str(requirements), "--lock", str(lock)]
    assert package_check.main(argv) == 1
    assert not (tmp_path / "checker").exists()


def test_checker_download_never_forwards_the_token_through_a_redirect():
    assert package_check.NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://x.invalid") is None


def synthetic_wheels(directory: Path) -> Path:
    directory.mkdir()
    for name in ("alpha", "beta"):
        with zipfile.ZipFile(directory / f"gillbates_{name}-1.2.3-cp314-cp314-linux_x86_64.whl", "w") as archive:
            archive.writestr(MODULE.replace("alpha", name), b"\x7fELF")
            archive.writestr(f"gillbates_{name}-1.2.3.dist-info/METADATA", "")
    return directory


def test_injected_defects_are_source_c_file_and_symbol_table(tmp_path):
    wheel = min(synthetic_wheels(tmp_path / "wheels").iterdir())
    cases = package_check.defects(wheel)
    assert [member for member, _, _ in cases.values()] == [
        "gillbates_alpha/core.py",
        "gillbates_alpha/core.c",
        MODULE,
    ]
    elf = cases["unstripped module"][1]
    assert elf.startswith(b"\x7fELF") and b".symtab" in elf


@pytest.mark.parametrize(
    ("checker", "failed_case"),
    [
        ("raise SystemExit(0)", "source beside module"),
        ("raise SystemExit(2)", "unchanged"),
        # Rejects every mutation, but never for the injected reason.
        (
            (
                "import sys, pathlib\n"
                "root = pathlib.Path(sys.argv[2])\n"
                "raise SystemExit(root.name not in ('clean', 'tree'))"
            ),
            "source beside module",
        ),
    ],
)
def test_selftest_fails_when_the_checker_does_not_discriminate(tmp_path, capsys, checker, failed_case):
    directory = tmp_path / "checker"
    directory.mkdir()
    (directory / package_check.CHECKER).write_text(checker)
    assert package_check.main(["selftest", str(directory), str(synthetic_wheels(tmp_path / "wheels"))]) == 1
    assert f"self-test '{failed_case}'" in capsys.readouterr().out
