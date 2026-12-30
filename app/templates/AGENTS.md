# Template rules
Repository, `app/` and `DESIGN.md` rules also apply. These are Jinja templates rendered by `../api/frontend.py`.
- Reuse `base.html` for the shell. Settings tabs live in `settings/`, reusable parts in `fragments/`
  (HTMX responses and includes). Keep business decisions and privileged operations in services, not
  in template expressions.
- Preserve autoescaping. Do not mark untrusted content safe, and never render password hashes, tokens
  or encryption keys into markup, attributes or embedded data.
- Use native semantic controls, explicit button types, field labels and stable accessible names. Keep
  state dots and warnings on the shared fragments (`_state_dot.html`, `_warning.html`).
- Static URLs must resolve to files under `../static/` (`tests/test_template_static_urls.py`).
- Coordinate IDs, `data-*` hooks and template context with `frontend.py` and `../static/js/`.
  A hook renamed on one side breaks the other without an error at render time.
- Represent empty, pending, failed and unavailable states explicitly; do not render a missing
  observation as a success.
- Run the affected HTML-rendering tests (`tests/test_ui_accessibility.py`, `tests/test_gui_decisions_103.py`,
  `tests/test_email_template.py` for mail) through `tools/run-limited.sh`. Interaction and layout changes also
  reach `tests/layout/` at the final stage only.
