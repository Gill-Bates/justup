#!/usr/bin/env python3
#
# Source file tests/test_models_and_settings.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

# ruff: noqa: S106

"""Input normalisation of user/group models and the settings API round-trip."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api import settings as settings_api
from app.api.auth import require_admin
from app.db import sqlite as sqlite_db
from app.models.groups import Group, GroupCreate, GroupUpdate
from app.models.settings import SettingsUpdate
from app.models.users import LoginRequest, UserCreate, UserUpdate
from app.utils.deps import get_conn
from app.utils.runtime_fields import load_runtime_fields
from tests import _support  # noqa: F401 - imported for its sys.path side effect


@pytest.mark.parametrize("model", [UserCreate, UserUpdate])
@pytest.mark.parametrize("blank", ["   ", "\t\n", "  "])
def test_blank_username_is_rejected(model, blank):
    extra = {"password": "longenough1"} if model is UserCreate else {}
    with pytest.raises(ValidationError):
        model(username=blank, **extra)


def test_username_is_trimmed_and_lowercased():
    assert UserCreate(username="  AlIcE ", password="longenough1").username == "alice"
    assert UserUpdate(username=" BOB").username == "bob"
    assert LoginRequest(username=" X ", password="p").username == "x"


def test_group_name_is_trimmed_and_blank_rejected():
    assert GroupCreate(name="  core  ").name == "core"
    assert GroupUpdate(name=" a ").name == "a"
    assert GroupUpdate().name is None
    for bad in ("   ", " "):
        with pytest.raises(ValidationError):
            GroupCreate(name=bad)
        with pytest.raises(ValidationError):
            GroupUpdate(name=bad)


@pytest.fixture
def client(tmp_path: Path):
    conn = sqlite_db.connect(tmp_path / "db" / "justup.db")
    sqlite_db.init_schema(conn)
    app = FastAPI()
    app.include_router(settings_api.router)
    app.dependency_overrides[get_conn] = lambda: conn
    app.dependency_overrides[require_admin] = lambda: {"id": 1, "is_admin": True}
    yield TestClient(app)
    sqlite_db.close_connection(conn)


def test_settings_default_and_patch_roundtrip(client):
    body = client.get("/settings").json()
    assert body["geoip_auto_update"] is True
    r = client.patch("/settings", json={"geoip_auto_update": False})
    assert r.status_code == 200
    assert r.json()["geoip_auto_update"] is False
    again = client.get("/settings").json()
    assert again["geoip_auto_update"] is False


def test_online_geo_fallback_switch_defaults_off_and_roundtrips(client):
    assert client.get("/settings").json()["online_geo_fallback_enabled"] is False
    assert client.patch("/settings", json={"online_geo_fallback_enabled": True}).status_code == 200
    assert client.get("/settings").json()["online_geo_fallback_enabled"] is True
    assert client.patch("/settings", json={"online_geo_fallback_enabled": None}).status_code == 422
    off = client.patch("/settings", json={"online_geo_fallback_enabled": False})
    assert off.json()["online_geo_fallback_enabled"] is False


def test_legacy_online_geo_name_stays_invalid_for_patch(client):
    assert "online_geo_enabled" not in client.get("/settings").json()
    assert client.patch("/settings", json={"online_geo_enabled": False}).status_code == 422


def test_fresh_install_has_no_stored_value_so_the_default_off_applies(tmp_path):
    conn = sqlite_db.connect(tmp_path / "fresh" / "justup.db")
    try:
        sqlite_db.init_schema(conn)
        assert sqlite_db.get_setting(conn, "online_geo_fallback_enabled", None) is None
        assert load_runtime_fields(conn)["online_geo_fallback_enabled"] is False
    finally:
        sqlite_db.close_connection(conn)


def test_downsample_switch_is_gone(client):
    """Rollups always run: the setting is not part of the API."""
    assert "downsample_enabled" not in client.get("/settings").json()
    assert client.patch("/settings", json={"downsample_enabled": False}).status_code == 422


def test_session_max_days_default_save_and_validation(client):
    assert client.get("/settings").json()["session_max_days"] == 1
    for ok in (1, 7, 3):
        r = client.patch("/settings", json={"session_max_days": ok})
        assert r.status_code == 200 and r.json()["session_max_days"] == ok
    assert client.get("/settings").json()["session_max_days"] == 3
    for bad in (0, 8, -1, "abc", 1.5, None):
        assert client.patch("/settings", json={"session_max_days": bad}).status_code == 422
    assert client.get("/settings").json()["session_max_days"] == 3


def test_session_max_days_requires_admin(tmp_path: Path):
    from fastapi import HTTPException

    conn = sqlite_db.connect(tmp_path / "db" / "justup.db")
    sqlite_db.init_schema(conn)
    app = FastAPI()
    app.include_router(settings_api.router)
    app.dependency_overrides[get_conn] = lambda: conn

    def _deny():
        raise HTTPException(status_code=403, detail="Admin required")

    app.dependency_overrides[require_admin] = _deny
    c = TestClient(app)
    assert c.patch("/settings", json={"session_max_days": 3}).status_code == 403
    assert sqlite_db.get_session_max_days(conn) == 1
    sqlite_db.close_connection(conn)


def test_settings_template_has_labelled_session_slider():
    html = (Path(__file__).resolve().parent.parent / "app/templates/settings/general.html").read_text(encoding="utf-8")
    assert 'for="session_max_days"' in html
    assert 'type="range" class="form-range" name="session_max_days"' in html
    assert "aria-valuetext=" in html and 'aria-describedby="session_max_days_hint"' in html


def test_general_settings_have_unique_form_ids_and_keep_all_fields():
    root = Path(__file__).resolve().parent.parent / "app/templates"
    fragments = [
        (root / f"settings/{n}.html").read_text(encoding="utf-8") for n in ("general", "network", "storage", "users")
    ]
    html = (root / "settings.html").read_text(encoding="utf-8") + "".join(fragments)

    class IdCollector(HTMLParser):
        def __init__(self):
            super().__init__()
            self.ids = []

        def handle_starttag(self, _tag, attrs):
            self.ids.extend(value for name, value in attrs if name == "id")

    parser = IdCollector()
    parser.feed(html)
    assert len(parser.ids) == len(set(parser.ids))
    assert 'id="settings-form"' in html
    assert 'id="general-settings-form"' in html

    expected_fields = {
        "show_utc_times",
        "use_utc_dashboard",
        "use_utc_email",
        "use_utc_signal",
        "use_utc_pdf",
        "pdf_page_size",
        "pdf_export_enabled",
        "geoip_auto_update",
        "auth_required",
        "rate_limit_auth",
        "session_max_days",
        "quality_targets",
        "quality_min_score",
        "quality_rtt_threshold_ms",
        "provider_lookup_enabled",
        "provider_lookup_cache_ttl_seconds",
    }
    assert all(f'name="{field}"' in html for field in expected_fields)
    assert "metrics_timeout_minutes" not in html  # the down alert delay is a per-target setting now
    assert 'name="purge_enabled"' not in html
    assert "Allow Metric Purge" not in html
    assert "Permits permanent deletion of all metrics." not in html
    assert 'id="purge-btn"' in html
    # The ip-api key is a write-only secret field rendered by the shared macro.
    assert 'secret_field("ip_api_key", "ip_api_key"' in html
    # The online geolocation fallback switch lives in the Geolocation card next to the privacy line.
    assert 'name="online_geo_fallback_enabled"' in html
    assert 'name="online_geo_enabled"' not in html
    assert "online_geo_privacy_hint" in html and "Enhanced Accuracy" in html
    assert "agree to have public IP addresses shared with third parties" in html
    # The removed POP refresh settings must not reappear in any settings template.
    assert 'name="pop_refresh_interval_seconds"' not in html
    assert 'name="pop_refresh_initial_delay_seconds"' not in html
    # Downsampling is automatic: no switch and no help text may come back.
    assert 'name="downsample_enabled"' not in html
    assert "Metric Downsampling" not in html
    assert "System Status" not in html

    class ContainerParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack = []

        def handle_starttag(self, tag, _attrs):
            if tag in {"div", "form", "section"}:
                self.stack.append(tag)

        def handle_endtag(self, tag):
            if tag in {"div", "form", "section"}:
                assert self.stack and self.stack.pop() == tag

    for fragment in fragments:
        structure = ContainerParser()
        structure.feed(fragment)
        assert structure.stack == []

    # Every setting field must live in a form that auto-saves (delegated or data-settings-autosave).
    class FormOwnership(HTMLParser):
        def __init__(self):
            super().__init__()
            self.form_stack = []
            self.orphans = []

        def handle_starttag(self, tag, attrs):
            attr = dict(attrs)
            if tag == "form":
                autosave = "data-settings-autosave" in attr or attr.get("id") == "general-settings-form"
                self.form_stack.append(autosave)
            elif (
                tag in {"input", "select"}
                and attr.get("name") in expected_fields
                and not (self.form_stack and self.form_stack[-1])
            ):
                self.orphans.append(attr["name"])

        def handle_endtag(self, tag):
            if tag == "form":
                self.form_stack.pop()

    for fragment in fragments:
        ownership = FormOwnership()
        ownership.feed(fragment)
        assert ownership.orphans == []


def test_access_sessions_card_lives_on_general_and_users_keeps_only_the_list():
    root = Path(__file__).resolve().parent.parent / "app/templates/settings"
    general = (root / "general.html").read_text(encoding="utf-8")
    users = (root / "users.html").read_text(encoding="utf-8")
    assert "Access &amp; Sessions" in general and "Require Authentication" in general
    assert "Your instance is publicly accessible!" in general
    assert 'aria-describedby="auth_required_hint"' in general and 'role="status"' in general
    assert "<form" not in users and "Access" not in users and "auth_" not in users
    assert "session_max_days" not in users and "rate_limit_auth" not in users


def test_settings_tabs_are_one_strip_for_all_viewports_and_match_panes():
    # Mobile uses the same scrollable tab strip; a second <select> would drift from it.
    html = (Path(__file__).resolve().parent.parent / "app/templates/settings.html").read_text(encoding="utf-8")
    strip = re.findall(r'id="settingsTabs".*?</ul>', html, re.DOTALL)[0]
    targets = re.findall(r'data-bs-target="(#[a-z]+-pane)"', strip)
    panes = re.findall(r'<div class="tab-pane[^"]*" id="([a-z]+-pane)"', html)
    assert targets and targets == [f"#{pane}" for pane in panes]
    assert "settingsMobileNav" not in html and "<option" not in html


def test_ip_api_key_clear_action_is_explicit_and_untouched_field_stays_empty():
    html = (Path(__file__).resolve().parent.parent / "app/templates/settings/network.html").read_text(encoding="utf-8")
    assert '"clear-ip-api-key", "Remove stored key"' in html
    assert "Enter a new key to replace it." in html


def test_about_page_hides_third_party_design_and_uses_theme_text_color():
    root = Path(__file__).resolve().parent.parent
    html = (root / "app/templates/about.html").read_text(encoding="utf-8")
    # The About rules live in ui.css (N36), not in an inline <style> block of the template.
    css = (root / "app/static/css/ui.css").read_text(encoding="utf-8")
    assert "Third-party design" not in html
    assert ".about-meta-value" in css
    assert "color: var(--bs-body-color);" in css
    assert ".dependencies-table code" in css


def test_about_static_files_are_cached_together(tmp_path, monkeypatch):
    from app.api import frontend

    api_dir = tmp_path / "app" / "api"
    api_dir.mkdir(parents=True)
    (tmp_path / "LICENSE").write_text("Example License\n", encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text("First release\n", encoding="utf-8")
    monkeypatch.setattr(frontend, "__file__", str(api_dir / "frontend.py"))
    about_static_text = frontend._about_static_text  # noqa: SLF001 - cache under test
    about_static_text.cache_clear()
    try:
        initial = about_static_text()
        (tmp_path / "LICENSE").write_text("Changed License\n", encoding="utf-8")
        (tmp_path / "CHANGELOG.md").write_text("Second release\n", encoding="utf-8")
        assert about_static_text() == initial
        about_static_text.cache_clear()
        assert about_static_text() == ("Changed License\n", "Changed License", "Second release\n")
    finally:
        about_static_text.cache_clear()


def test_auth_toggle_bindings_are_idempotent_across_htmx_swaps():
    source = (Path(__file__).resolve().parent.parent / "app/static/js/settings.storage.js").read_text(encoding="utf-8")
    assert "checkbox.dataset.authToggleBound === '1'" in source
    assert "form.dataset.authToggleBound !== '1'" in source
    assert "modal.dataset.authToggleHiddenBound !== '1'" in source
    assert "const checkbox = DOM.authRequired();" in source


def test_group_response_model_accepts_legacy_blank_name() -> None:
    now = datetime.now(UTC)
    legacy = Group(id=1, name="   ", description=None, created_at=now, updated_at=now)
    assert legacy.name == "   "
    with pytest.raises(ValueError):
        GroupCreate(name="   ")


@pytest.mark.parametrize("field", ["interval_seconds", "max_retries", "retention_days"])
def test_monitoring_limits_match_target_models(field: str) -> None:
    from app.models.targets import TargetCreate, TargetUpdate
    from app.utils.constants import MONITORING_LIMITS

    low, high = MONITORING_LIMITS[field]["min"], MONITORING_LIMITS[field]["max"]
    for model, extra in ((TargetCreate, {"name": "t", "host": "example.com"}), (TargetUpdate, {})):
        assert getattr(model(**extra, **{field: low}), field) == low
        assert getattr(model(**extra, **{field: high}), field) == high
        for bad in (low - 1, high + 1):
            with pytest.raises(ValidationError):
                model(**extra, **{field: bad})


def test_target_forms_take_monitoring_limits_from_template_context() -> None:
    templates = Path(__file__).resolve().parents[1] / "app" / "templates"
    for name in ("target_form.html", "target_wizard.html"):
        source = (templates / name).read_text(encoding="utf-8")
        for field in ("interval_seconds", "max_retries", "retention_days"):
            assert f"limits.{field}.min" in source
            assert f"limits.{field}.max" in source
        assert 'max="86400"' not in source
        assert 'max="3650"' not in source


def test_network_settings_template_matches_tag_input_js_contract():
    root = Path(__file__).resolve().parent.parent
    html = (root / "app/templates/settings/network.html").read_text(encoding="utf-8")
    js = (root / "app/static/js/utils/tag-input.js").read_text(encoding="utf-8")
    for hook in (
        "data-tag-input-field",
        "data-tag-input-list",
        "data-tag-input-entry",
        "data-tag-input-value",
        "data-tag-input-status",
        "data-tag-input-reset",
    ):
        assert hook in html
        assert hook in js
    # Label, hint and error are bound to the entry for assistive technology.
    assert 'for="quality_targets_entry"' in html
    assert 'aria-describedby="quality_targets_hint"' in html
    assert "data-tag-input-error" not in html
    assert 'role="status" aria-live="polite" data-tag-input-status' in html


@pytest.mark.parametrize("value", ["1/second", "10/minute", "999999/day", "5/hour"])
def test_rate_limit_auth_accepts_valid_units(value):
    assert SettingsUpdate(rate_limit_auth=value).rate_limit_auth == value


@pytest.mark.parametrize(
    "value", ["0/minute", "05/minute", "1000000/day", "5/week", "5/minutes", "5 / minute", "", "5", "5/minute\n"]
)
def test_rate_limit_auth_rejects_invalid_values(value):
    with pytest.raises(ValidationError):
        SettingsUpdate(rate_limit_auth=value)


def test_rate_limit_pattern_is_shared_with_parser():
    from app.utils.rate_limit import parse_limit

    for value in ("1/second", "999999/day", "0/minute", "05/minute", "1000000/day"):
        try:
            parse_limit(value)
            parser_ok = True
        except ValueError:
            parser_ok = False
        try:
            SettingsUpdate(rate_limit_auth=value)
            model_ok = True
        except ValidationError:
            model_ok = False
        assert parser_ok == model_ok, value


def test_login_request_length_limits():
    assert LoginRequest(username="u" * 64, password="p" * 256)
    assert LoginRequest(username="u", password="p")
    with pytest.raises(ValidationError):
        LoginRequest(username="u" * 65, password="p")
    with pytest.raises(ValidationError):
        LoginRequest(username="u", password="p" * 257)
