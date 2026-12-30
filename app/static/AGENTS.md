# Static asset rules
Repository, `app/` and `DESIGN.md` rules also apply. Everything here is served as is; there is no build step.
- Layout: `css/` stylesheets, `js/` scripts, `fonts/`, `img/`, `vendor/` for third-party data and bundles.
  Ownership per topic (palette, shell, modals, tabs, charts, widgets) is the owner table in `DESIGN.md` 4.2;
  edit the owner, not a copy.
- Everything is local: no CDN, no remote fonts or map tiles. A template's literal `/static/...` URL must
  resolve to a file here (`tests/test_template_static_urls.py`).
- Keep vendored and minified files (`*.min.js`, `leaflet.js`, `bootstrap.min.css`, `gridstack*.css`,
  fonts, `vendor/`) byte for byte; they keep their own notices and are excluded from lint
  (`tools/eslint.config.mjs`). Do not reformat them as cleanup.
- Run `npm run lint` for JavaScript and the listed stylesheets. Layout and interaction checks follow
  the root policy: `tests/layout/` runs only at the end, through `tools/run-limited.sh`.
