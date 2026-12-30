#!/usr/bin/env python3
#
# tests/test_batch5_contracts.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

# ruff: noqa: SLF001
"""Contract tests: auth_disabled freshness, restore atomicity, client IP, CSRF cookie, GeoIP, dotenv."""

from __future__ import annotations

import io
import os
import sqlite3
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.db import sqlite as sqlite_db
from app.middleware.csrf import CSRFMiddleware
from app.utils import auth_helpers, backup_restore, bootstrap, settings_cache
from app.utils import backup as backup_mod
from app.utils import config as config_mod
from app.utils.client_ip import TRUSTED_PROXIES_ENV, resolve_trusted_client_ip
from app.utils.constants import SESSION_MAX_DAYS_MAX, AlertStatus, SettingKeys
from app.utils.rate_limit import rate_limit_key
from tests import _support  # noqa: F401 - imported for its sys.path side effect


def _request(peer: str | None, headers: list[tuple[str, str]] | None = None) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or [])]
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": raw,
            "scheme": "http",
            "query_string": b"",
            "server": ("testserver", 80),
            "client": (peer, 1234) if peer else None,
        }
    )


# --- CR-01: auth_disabled is always read from the database ------------------------------------


@pytest.fixture
def two_conns(tmp_path: Path):
    path = tmp_path / "auth.db"
    a = sqlite_db.connect(path)
    sqlite_db.init_schema(a)
    sqlite_db.create_user(a, username="root", password_hash="x", is_admin=True)  # noqa: S106
    b = sqlite_db.connect(path)
    settings_cache.invalidate_settings_cache()
    yield a, b
    sqlite_db.close_connection(a)
    sqlite_db.close_connection(b)
    settings_cache.invalidate_settings_cache()


def test_auth_disabled_change_in_other_worker_applies_immediately(two_conns):
    a, b = two_conns
    sqlite_db.set_setting(a, SettingKeys.AUTH_DISABLED, True)
    # Warm the (per-process) cache the way the old implementation did
    assert settings_cache.get_setting_cached(b, "auth_disabled", False, ttl=5)
    assert auth_helpers.resolve_user_optional(_request("203.0.113.1"), b) is not None  # public mode
    # Another worker flips the flag; this process's cache is not invalidated
    a.execute("UPDATE settings SET value='false' WHERE key='auth_disabled'")
    a.commit()
    assert settings_cache.is_auth_disabled(b) is False
    assert auth_helpers.resolve_user_optional(_request("203.0.113.1"), b) is None


def test_auth_disabled_default_is_false(two_conns):
    _, b = two_conns
    assert settings_cache.is_auth_disabled(b) is False
    assert auth_helpers.resolve_user_optional(_request("203.0.113.1"), b) is None


# --- CR-08: bearer scheme is case-insensitive -------------------------------------------------


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
def test_bearer_scheme_case_insensitive(scheme):
    req = _request("1.2.3.4", [("Authorization", f"{scheme} abc")])
    assert auth_helpers._extract_bearer_token(req) == "abc"


def test_bearer_rejects_other_schemes_missing_and_oversized():
    assert auth_helpers._extract_bearer_token(_request("1.2.3.4", [("Authorization", "Basic abc")])) is None
    assert auth_helpers._extract_bearer_token(_request("1.2.3.4")) is None
    assert auth_helpers._extract_bearer_token(_request("1.2.3.4", [("Authorization", "Bearer ")])) is None
    long_value = "Bearer " + "a" * (auth_helpers.MAX_TOKEN_LENGTH + 1)
    assert auth_helpers._extract_bearer_token(_request("1.2.3.4", [("Authorization", long_value)])) is None


# --- CR-02 / CR-07: restore atomicity and structure -------------------------------------------


def _tree(data: Path, tag: str, ids: tuple[int, ...] = (1,)) -> None:
    """A data directory layout: the application database and one metrics file per target id."""
    (data / "sqlite").mkdir(parents=True)
    conn = sqlite3.connect(data / "sqlite" / "justup.db")
    conn.executescript(
        "CREATE TABLE targets(id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT);"
        "CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);"
        f"CREATE TABLE tag AS SELECT '{tag}' AS tag;"
    )
    conn.executemany("INSERT INTO targets VALUES (?, ?)", [(i, f"created-{tag}") for i in ids])
    conn.commit()
    conn.close()
    (data / "tsdb").mkdir()
    for i in ids:
        (data / "tsdb" / f"target-{i}.db").write_bytes(f"{tag}-{i}".encode())


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _apply(data: Path, workspace: Path):
    return backup_restore.apply_restore(workspace / "new" / "data", data, created_at=datetime(2026, 1, 1, tzinfo=UTC))


@pytest.mark.parametrize("fail_at", [1, 2, 3, 4, 5, 6])
def test_restore_failure_preserves_originals_bytewise(tmp_path, monkeypatch, fail_at):
    data = tmp_path / "data"
    _tree(data, "old", (1, 2))
    (data / "keep.txt").write_text("keep")
    real, calls = backup_restore._rename, {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] == fail_at:
            raise OSError("injected")
        return real(src, dst)

    with backup_restore.restore_workspace(data) as workspace:
        _tree(workspace / "new" / "data", "new", (1, 2))
        before = _snapshot(data / "sqlite"), _snapshot(data / "tsdb")
        monkeypatch.setattr(backup_restore, "_rename", flaky)
        with pytest.raises(backup_restore.RestoreFailedError) as exc:
            _apply(data, workspace)
    assert exc.value.rolled_back is True
    assert (_snapshot(data / "sqlite"), _snapshot(data / "tsdb")) == before
    assert _snapshot(data / "tsdb-retired") == {}
    assert (data / "keep.txt").read_text() == "keep"
    assert not list(data.glob(".restore-*"))


@pytest.mark.parametrize("fail_at", [2, 4, 6])
def test_restore_rollback_failure_keeps_the_originals_for_the_next_start(tmp_path, monkeypatch, fail_at):
    data = tmp_path / "data"
    _tree(data, "old", (1, 2))
    real, calls = backup_restore._rename, {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] >= fail_at:  # this rename and every rollback rename fail
            raise OSError("injected")
        return real(src, dst)

    before = _snapshot(data / "sqlite"), _snapshot(data / "tsdb")
    with backup_restore.restore_workspace(data) as workspace:
        _tree(workspace / "new" / "data", "new", (1, 2))
        monkeypatch.setattr(backup_restore, "_rename", flaky)
        with pytest.raises(backup_restore.RestoreFailedError) as exc:
            _apply(data, workspace)
    assert exc.value.rolled_back is False
    assert exc.value.rollback_dir is not None and exc.value.rollback_dir.exists()
    monkeypatch.setattr(backup_restore, "_rename", real)
    backup_restore.recover_interrupted_restore(data)
    assert (_snapshot(data / "sqlite"), _snapshot(data / "tsdb")) == before
    assert not list(data.glob(".restore-*"))


@pytest.mark.parametrize("killed_after", [0, 1, 2, 3, 4, 5, 6])
def test_killed_restore_is_undone_at_startup_and_can_be_repeated(tmp_path, monkeypatch, killed_after):
    class Killed(BaseException):
        pass

    data = tmp_path / "data"
    _tree(data, "old", (1, 2))
    before = _snapshot(data / "sqlite"), _snapshot(data / "tsdb")
    real, calls = backup_restore._rename, {"n": 0}

    def dying(src, dst):
        if calls["n"] == killed_after:
            raise Killed
        calls["n"] += 1
        return real(src, dst)

    workspace = data / ".restore-killed"  # no context manager: a killed process runs no cleanup
    _tree(workspace / "new" / "data", "new", (1, 2))
    monkeypatch.setattr(backup_restore, "_rename", dying)
    if killed_after < 6:
        with pytest.raises(Killed):
            _apply(data, workspace)
        monkeypatch.setattr(backup_restore, "_rename", real)
        for name in ("sqlite", "tsdb"):  # load_config() does this on the next start, before the recovery
            (data / name).mkdir(exist_ok=True)
        backup_restore.recover_interrupted_restore(data)
        assert (_snapshot(data / "sqlite"), _snapshot(data / "tsdb")) == before
    monkeypatch.setattr(backup_restore, "_rename", real)
    with backup_restore.restore_workspace(data) as again:
        _tree(again / "new" / "data", "new", (1, 2))
        _apply(data, again)
    backup_restore.recover_interrupted_restore(data)
    assert (data / "tsdb" / "target-1.db").read_bytes() == b"new-1"
    assert not list(data.glob(".restore-*"))


def test_recovery_keeps_the_originals_when_their_place_is_taken(tmp_path, monkeypatch):
    data = tmp_path / "data"
    _tree(data, "old")
    real = backup_restore._rename
    workspace = data / ".restore-killed"
    _tree(workspace / "new" / "data", "new")

    def dying(src, dst):
        if src == workspace / "new" / "data" / "sqlite":  # the live database is already moved away
            raise KeyboardInterrupt
        return real(src, dst)

    monkeypatch.setattr(backup_restore, "_rename", dying)
    with pytest.raises(KeyboardInterrupt):
        _apply(data, workspace)
    monkeypatch.setattr(backup_restore, "_rename", real)
    (data / "sqlite").mkdir()
    (data / "sqlite" / "justup.db").write_bytes(b"something else")
    with pytest.raises(OSError, match="kept at"):
        backup_restore.recover_interrupted_restore(data)
    assert (workspace / "old" / "sqlite" / "justup.db").is_file()


def _members(entries: list[tuple[str, bytes | None]]) -> list[tarfile.TarInfo]:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, content in entries:
            info = tarfile.TarInfo(name)
            if content is None:
                info.type = tarfile.DIRTYPE
            else:
                info.size = len(content)
            tar.addfile(info, io.BytesIO(content or b""))
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tar:
        return tar.getmembers()


@pytest.mark.parametrize("name", ["data", "data/sqlite", "data/tsdb", "data/pdf_reports"])
def test_validate_members_rejects_files_for_directory_entries(name):
    with pytest.raises(backup_mod.BackupError):
        backup_mod.validate_members(_members([(name, b"x")]))


def test_validate_members_accepts_exactly_the_backup_files():
    names = [backup_mod.APP_DB_MEMBER, backup_mod.MANIFEST_PATH, backup_mod.SIGNATURE_PATH, "data/tsdb/target-7.db"]
    backup_mod.validate_members(_members([(name, b"x") for name in names]))
    for extra in (("data", None), ("data/pdf_reports/a.pdf", b"x"), ("data/tsdb/target-07.db", b"x")):
        with pytest.raises(backup_mod.BackupError):
            backup_mod.validate_members(_members([*[(name, b"x") for name in names], extra]))


# --- CR-03: X-Forwarded-For is evaluated right to left ----------------------------------------


@pytest.fixture
def proxies(monkeypatch):
    monkeypatch.setenv(TRUSTED_PROXIES_ENV, "10.0.0.0/8,fd00::/8")


@pytest.mark.usefixtures("proxies")
def test_xff_from_untrusted_peer_is_ignored():
    req = _request("203.0.113.9", [("X-Forwarded-For", "1.2.3.4")])
    assert resolve_trusted_client_ip(req) == "203.0.113.9"


@pytest.mark.usefixtures("proxies")
def test_xff_appending_proxy_cannot_be_spoofed():
    req = _request("10.0.0.1", [("X-Forwarded-For", "6.6.6.6, 198.51.100.7")])
    assert resolve_trusted_client_ip(req) == "198.51.100.7"


@pytest.mark.usefixtures("proxies")
def test_xff_overwriting_proxy_and_multiple_trusted_hops():
    assert resolve_trusted_client_ip(_request("10.0.0.1", [("X-Forwarded-For", "198.51.100.7")])) == "198.51.100.7"
    req = _request("10.0.0.1", [("X-Forwarded-For", "6.6.6.6, 198.51.100.7, 10.0.0.2, 10.0.0.3")])
    assert resolve_trusted_client_ip(req) == "198.51.100.7"


@pytest.mark.usefixtures("proxies")
def test_xff_multiple_header_lines_and_ipv6():
    req = _request("fd00::1", [("X-Forwarded-For", "6.6.6.6"), ("X-Forwarded-For", "2001:db8::5, fd00::2")])
    assert resolve_trusted_client_ip(req) == "2001:db8::5"


@pytest.mark.usefixtures("proxies")
def test_xff_invalid_entries_fall_back_to_peer():
    assert resolve_trusted_client_ip(_request("10.0.0.1", [("X-Forwarded-For", "198.51.100.7, junk")])) == "10.0.0.1"
    assert resolve_trusted_client_ip(_request("10.0.0.1", [("X-Forwarded-For", "junk, 10.0.0.2")])) == "10.0.0.1"


@pytest.mark.usefixtures("proxies")
def test_xff_all_hops_trusted_uses_leftmost():
    assert resolve_trusted_client_ip(_request("10.0.0.1", [("X-Forwarded-For", "10.9.9.9, 10.0.0.2")])) == "10.9.9.9"


@pytest.mark.usefixtures("proxies")
def test_rate_limit_key_matches_resolved_client_ip():
    req = _request("10.0.0.1", [("X-Forwarded-For", "6.6.6.6, 198.51.100.7")])
    assert rate_limit_key(req) == resolve_trusted_client_ip(req) == "198.51.100.7"
    spoof = _request("203.0.113.9", [("X-Forwarded-For", "1.2.3.4")])
    assert rate_limit_key(spoof) == "203.0.113.9"


@pytest.mark.usefixtures("proxies")
def test_forwarded_appending_proxy_cannot_be_spoofed():
    req = _request("10.0.0.1", [("Forwarded", "for=6.6.6.6, for=198.51.100.7;proto=https")])
    assert resolve_trusted_client_ip(req) == "198.51.100.7"


@pytest.mark.usefixtures("proxies")
def test_forwarded_multiple_trusted_hops_and_header_lines():
    req = _request("10.0.0.1", [("Forwarded", "for=6.6.6.6"), ("Forwarded", "for=198.51.100.7, for=10.0.0.2")])
    assert resolve_trusted_client_ip(req) == "198.51.100.7"
    assert resolve_trusted_client_ip(_request("10.0.0.1", [("Forwarded", "for=10.9.9.9, for=10.0.0.2")])) == "10.9.9.9"


@pytest.mark.usefixtures("proxies")
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('for="[2001:db8::1]:4711"', "2001:db8::1"),
        ('for="[2001:db8::1]"', "2001:db8::1"),
        ('for="192.0.2.60:4711";proto=https', "192.0.2.60"),
        ("FOR=192.0.2.60;by=10.0.0.1", "192.0.2.60"),
        ('by="a,b;c=d";for=192.0.2.61', "192.0.2.61"),
    ],
)
def test_forwarded_rfc7239_node_forms(value, expected):
    assert resolve_trusted_client_ip(_request("10.0.0.1", [("Forwarded", value)])) == expected


@pytest.mark.usefixtures("proxies")
@pytest.mark.parametrize(
    "value",
    [
        "for=unknown",
        "for=_hidden",
        "for=6.6.6.6, for=unknown",
        "for=6.6.6.6, proto=https",
        'for="[2001:db8::1"',
        "for=192.0.2.60:port",
        "for=999.1.1.1",
        "garbage",
    ],
)
def test_forwarded_invalid_entries_fall_back_to_peer(value):
    assert resolve_trusted_client_ip(_request("10.0.0.1", [("Forwarded", value)])) == "10.0.0.1"


@pytest.mark.usefixtures("proxies")
def test_forwarded_from_untrusted_peer_is_ignored():
    req = _request("203.0.113.9", [("Forwarded", "for=1.2.3.4")])
    assert resolve_trusted_client_ip(req) == "203.0.113.9"


# --- CR-04: CSRF cookie Secure flag follows the trusted-proxy aware scheme --------------------


def _csrf_cookie(peer: str, headers: dict[str, str], base_url: str = "http://testserver") -> str:
    async def home(_request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/", home)])
    app.add_middleware(CSRFMiddleware)
    client = TestClient(app, base_url=base_url, client=(peer, 5000))
    return client.get("/", headers=headers).headers["set-cookie"].lower()


@pytest.mark.usefixtures("proxies")
def test_csrf_cookie_secure_only_with_trusted_forwarded_proto():
    assert "secure" in _csrf_cookie("10.0.0.1", {"X-Forwarded-Proto": "https"})
    assert "secure" not in _csrf_cookie("203.0.113.9", {"X-Forwarded-Proto": "https"})
    assert "secure" not in _csrf_cookie("10.0.0.1", {"X-Forwarded-Proto": "http"}, "https://testserver")
    assert "secure" in _csrf_cookie("203.0.113.9", {"X-Forwarded-Proto": "http"}, "https://testserver")
    cookie = _csrf_cookie("fd00::1", {"X-Forwarded-Proto": "https"})
    assert "secure" in cookie and "samesite=lax" in cookie and "httponly" not in cookie
    # Not shorter than the longest configurable session.
    assert f"max-age={SESSION_MAX_DAYS_MAX * 24 * 3600}" in cookie


# --- CR-09: dotenv parsing --------------------------------------------------------------------


def _load(tmp_path: Path, monkeypatch, text: str, keys: list[str]) -> dict[str, str | None]:
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    env = tmp_path / ".env"
    env.write_text(text, encoding="utf-8")
    config_mod.load_dotenv(env)
    result = {key: os.environ.get(key) for key in keys}
    for key in keys:
        os.environ.pop(key, None)
    return result


def test_dotenv_comments_quotes_and_empty_values(tmp_path, monkeypatch):
    text = (
        'B5_A=plain # comment\nB5_B="/srv/data #2"\nB5_C=\'x #y\' # c\nB5_D="say \\"hi\\" #1"\n'
        'B5_E=\nB5_F=http://h/p#frag\nB5_G=""\n'
    )
    keys = ["B5_A", "B5_B", "B5_C", "B5_D", "B5_E", "B5_F", "B5_G"]
    got = _load(tmp_path, monkeypatch, text, keys)
    assert got == {
        "B5_A": "plain",
        "B5_B": "/srv/data #2",
        "B5_C": "x #y",
        "B5_D": 'say "hi" #1',
        "B5_E": "",
        "B5_F": "http://h/p#frag",
        "B5_G": "",
    }


def test_dotenv_does_not_override_existing_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("B5_X", "from-env")
    env = tmp_path / ".env"
    env.write_text('B5_X="from-file #1"\n', encoding="utf-8")
    config_mod.load_dotenv(env)
    assert os.environ["B5_X"] == "from-env"


# --- DRY-02 / DRY-03 --------------------------------------------------------------------------


def test_alert_status_constants_match_stored_values():
    assert {s.value for s in AlertStatus} == {"open", "resolved"}


def test_bootstrap_keeps_existing_geoip_setting_and_seeds_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap, "refresh_geoip", lambda *_a, **_k: None)
    db = tmp_path / "sqlite" / "justup.db"
    db.parent.mkdir()
    conn = sqlite_db.connect(db)
    sqlite_db.init_schema(conn)
    sqlite_db.set_setting(conn, "geoip_auto_update", False)
    sqlite_db.close_connection(conn)
    bootstrap.bootstrap(db, tmp_path / "tsdb", tmp_path)
    conn = sqlite_db.connect(db)
    assert sqlite_db.get_setting(conn, SettingKeys.GEOIP_AUTO_UPDATE, None) is False
    conn.execute("DELETE FROM settings WHERE key='geoip_auto_update'")
    conn.commit()
    sqlite_db.close_connection(conn)
    bootstrap.bootstrap(db, tmp_path / "tsdb", tmp_path)
    conn = sqlite_db.connect(db)
    assert sqlite_db.get_setting(conn, "geoip_auto_update", None) is True
    sqlite_db.close_connection(conn)


# --- validate_runtime_config performs the encryption key check ---------------------------------


def test_validate_runtime_config_rejects_missing_key(tmp_path, caplog):
    from app.utils.crypto import MissingEncryptionKeyError

    config_mod.validate_runtime_config()
    (tmp_path / "installation" / "crypto" / "encryption-key").unlink()
    caplog.clear()
    with caplog.at_level("INFO"), pytest.raises(MissingEncryptionKeyError):
        config_mod.validate_runtime_config()
    assert "Runtime configuration validated" not in caplog.text


def test_validate_runtime_config_rejects_invalid_key_without_leaking_it(tmp_path, caplog):
    from app.utils.crypto import MissingEncryptionKeyError

    config_mod.validate_runtime_config()
    (tmp_path / "installation" / "crypto" / "encryption-key").write_bytes(b"not-a-fernet-key-SENTINEL")
    with caplog.at_level("INFO"), pytest.raises(MissingEncryptionKeyError) as exc:
        config_mod.validate_runtime_config()
    assert "SENTINEL" not in str(exc.value)
    assert "SENTINEL" not in caplog.text


def test_validate_runtime_config_accepts_valid_key(monkeypatch, caplog):
    from cryptography.fernet import Fernet

    monkeypatch.delenv("SECRET_KEYS", raising=False)
    monkeypatch.setenv("SECRET_KEY", Fernet.generate_key().decode())
    with caplog.at_level("INFO"):
        config_mod.validate_runtime_config()
    assert "Runtime configuration validated" in caplog.text


# --- GeoIP build info follows the configured data directory ------------------------------------


def test_geoip_build_info_defaults_to_configured_data_dir(tmp_path, monkeypatch):
    import types

    seen: list[tuple[object, str]] = []

    def fake_databases(city_path):
        return types.SimpleNamespace(build_info=lambda kind: seen.append((city_path, kind)) or ("GeoLite2-City", 123))

    monkeypatch.setattr(bootstrap, "geoip_databases", fake_databases)
    monkeypatch.setattr(bootstrap, "DATA_DIR", tmp_path)
    assert bootstrap.get_geoip_build_info() == ("GeoLite2-City", 123)
    assert seen == [(tmp_path / bootstrap.GEOIP_DB_RELPATH, "city")]


def test_bootstrap_data_dir_is_the_config_data_dir_with_justup_data_dir(tmp_path):
    import subprocess
    import sys

    code = (
        "from app.utils import bootstrap, config; assert bootstrap.DATA_DIR is config.DATA_DIR; "
        "assert config.DB_PATH == config.load_config().db_path; print(config.DATA_DIR)"
    )
    env = {**os.environ, "JUSTUP_DATA_DIR": str(tmp_path), "PYTHONPATH": os.pathsep.join(sys.path)}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env)
    assert out.stdout.strip() == str(tmp_path)


# --- Settings defaults have a single definition ------------------------------------------------


def _default_setting_values():
    from app.utils import constants

    return {
        SettingKeys.GEOIP_AUTO_UPDATE: constants.DEFAULT_GEOIP_AUTO_UPDATE,
        SettingKeys.PDF_PAGE_SIZE: constants.DEFAULT_PDF_PAGE_SIZE,
    }


def test_fresh_db_is_seeded_with_defaults_and_settings_fallback_agrees(tmp_path, monkeypatch):
    from app.api.settings import _load

    monkeypatch.setattr(bootstrap, "refresh_geoip", lambda *_a, **_k: None)
    db = tmp_path / "sqlite" / "justup.db"
    db.parent.mkdir()
    bootstrap.bootstrap(db, tmp_path / "tsdb", tmp_path)
    conn = sqlite_db.connect(db)
    expected = _default_setting_values()
    for key, value in expected.items():
        assert sqlite_db.get_setting(conn, key, "<missing>") == value
    assert "downsample_enabled" not in {row[0] for row in conn.execute("SELECT key FROM settings")}
    conn.executemany("DELETE FROM settings WHERE key=?", [(key,) for key in expected])
    conn.commit()
    loaded = _load(conn)
    assert loaded.geoip_auto_update is expected[SettingKeys.GEOIP_AUTO_UPDATE]
    assert loaded.pdf_page_size == expected[SettingKeys.PDF_PAGE_SIZE]
    sqlite_db.close_connection(conn)


def test_bootstrap_seeds_only_missing_settings_and_keeps_custom_values(tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap, "refresh_geoip", lambda *_a, **_k: None)
    db = tmp_path / "sqlite" / "justup.db"
    db.parent.mkdir()
    bootstrap.bootstrap(db, tmp_path / "tsdb", tmp_path)
    conn = sqlite_db.connect(db)
    sqlite_db.set_setting(conn, SettingKeys.PDF_PAGE_SIZE, "letter")
    sqlite_db.set_setting(conn, SettingKeys.USE_UTC_DASHBOARD, True)
    conn.execute("DELETE FROM settings WHERE key=?", (SettingKeys.GEOIP_AUTO_UPDATE,))
    conn.commit()
    sqlite_db.close_connection(conn)
    bootstrap.bootstrap(db, tmp_path / "tsdb", tmp_path)
    conn = sqlite_db.connect(db)
    assert sqlite_db.get_setting(conn, SettingKeys.PDF_PAGE_SIZE, None) == "letter"
    assert sqlite_db.get_setting(conn, SettingKeys.USE_UTC_DASHBOARD, None) is True
    assert sqlite_db.get_setting(conn, SettingKeys.GEOIP_AUTO_UPDATE, None) is True
    assert sqlite_db.get_setting(conn, "purge_enabled", None) is None
    sqlite_db.close_connection(conn)
