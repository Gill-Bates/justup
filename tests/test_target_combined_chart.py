#!/usr/bin/env python3
#
# tests/test_target_combined_chart.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Contracts of the combined response-time / status-code chart on the target detail page."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.api.metrics import _is_allowed_metric
from app.utils.uptime_metric import AVAILABILITY_CHECKS

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "app" / "templates" / "fragments" / "target_detail" / "charts_and_downtime.html"
PAGE = ROOT / "app" / "templates" / "target_detail.html"
DATA_JS = ROOT / "app" / "static" / "js" / "charts" / "combined-chart-data.js"
PALETTE_JS = ROOT / "app" / "static" / "js" / "charts" / "combined-chart.js"


@pytest.mark.parametrize(
    "metric",
    ["http_ms", "http_up", "http_status", "ping_ms", "ping_up", "tcp_ms", "tcp_up"],
)
def test_metrics_used_by_the_combined_chart_are_served(metric: str) -> None:
    assert _is_allowed_metric(metric)


def test_latency_source_priority_matches_uptime_metric_selection() -> None:
    js = DATA_JS.read_text(encoding="utf-8")
    js_up = re.findall(r"""upMetric: ['"]([a-z_]+)['"]""", js)
    assert js_up == [metric for _svc, _flag, metric in AVAILABILITY_CHECKS[:3]]


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_redirect_status_codes_use_success_color(theme: str) -> None:
    js = PALETTE_JS.read_text(encoding="utf-8")
    palette = re.search(rf"{theme}: \{{(.*?)\n  \}}", js, re.DOTALL)
    assert palette
    colors = dict(re.findall(r'"([^\"]+)":\s*"(#[0-9a-fA-F]{6})"', palette.group(1)))
    assert colors["3xx"] == colors["2xx"]


def test_canvas_has_image_role_accessible_name_and_text_alternatives() -> None:
    html = TEMPLATE.read_text(encoding="utf-8")
    canvas = re.search(r'<canvas\b[^>]*id="chart-combined"[^>]*>', html)
    assert canvas, "combined chart canvas missing"
    assert 'role="img"' in canvas.group(0) and "aria-label=" in canvas.group(0)
    assert 'id="combined-summary"' in html
    assert "combined-data-details" not in html
    assert "combined-table-body" not in html
    assert 'role="group"' in html and 'id="combined-legend"' in html
    assert html.count('id="combined-peaks-toggle"') == 1 and 'role="switch"' in html


def test_empty_states_are_rendered_for_targets_without_checks() -> None:
    from types import SimpleNamespace

    from app.api.frontend import templates

    html = TEMPLATE.read_text(encoding="utf-8")
    assert 'id="combined-empty"' in html
    assert "/ui/targets/{{ target.id }}/edit" in html
    assert "{% else %}" in html and "No checks are enabled" in html

    tpl = templates.env.get_template("fragments/target_detail/charts_and_downtime.html")
    base = {
        "id": 1,
        "enable_http_check": False,
        "enable_ping": False,
        "enable_tcp_connect": False,
        "enable_udp_scan": False,
        "enable_cert_expiration": False,
    }
    non_admin = tpl.render(target=SimpleNamespace(**base), user={"is_admin": False})
    admin = tpl.render(target=SimpleNamespace(**base), user={"is_admin": True})
    cert_target = SimpleNamespace(**(base | {"enable_cert_expiration": True}))
    cert_only = tpl.render(target=cert_target, user={"is_admin": False})
    assert "No checks are enabled" in non_admin and "/ui/targets/1/edit" not in non_admin
    assert "/ui/targets/1/edit" in admin
    assert "Only certificate expiration checks are enabled" in cert_only and "No checks are enabled" not in cert_only


def test_page_loads_combined_chart_scripts_after_the_chart_builder() -> None:
    page = PAGE.read_text(encoding="utf-8")
    names = ("chart-builder.js", "combined-chart-data.js", "combined-chart.js", "chart-theme.js")
    order = [page.index(name) for name in names]
    assert order == sorted(order)


def test_donut_sits_next_to_the_chart() -> None:
    html = TEMPLATE.read_text(encoding="utf-8")
    canvas = re.search(r'<canvas\b[^>]*id="chart-status-code"[^>]*>', html)
    assert canvas and 'role="img"' in canvas.group(0) and "aria-label=" in canvas.group(0)
    assert re.search(r"enable_http_check %\}\s*<section", html)
    assert 'id="status-donut-empty"' in html and "combined-layout--donut" in html
