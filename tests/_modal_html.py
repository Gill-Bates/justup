#!/usr/bin/env python3
#
# tests/_modal_html.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""HTML helpers that locate Bootstrap modals in the Jinja templates."""

from html.parser import HTMLParser
from pathlib import Path

_TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "templates"


def divs_with_class(source: str, token: str) -> list[tuple[int, str, frozenset[str]]]:
    lines = source.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))

    class Collector(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=False)
            self.tags: list[tuple[int, str, frozenset[str]]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.lower() != "div":
                return
            classes = frozenset(dict(attrs).get("class", "").split())
            if token not in classes:
                return
            line, column = self.getpos()
            self.tags.append((offsets[line - 1] + column, self.get_starttag_text(), classes))

    parser = Collector()
    parser.feed(source)
    parser.close()
    return parser.tags


def modal_templates() -> list[Path]:
    return [p for p in _TEMPLATES.rglob("*.html") if divs_with_class(p.read_text(encoding="utf-8"), "modal")]


def modal_chunks(text: str) -> list[tuple[str, str]]:
    """Split a template into one (opening tag, chunk) pair per modal root element."""
    modals = divs_with_class(text, "modal")
    starts = [offset for offset, _, _ in modals]
    return [(tag, text[s:e]) for (s, tag, _), e in zip(modals, [*starts[1:], len(text)], strict=True)]
