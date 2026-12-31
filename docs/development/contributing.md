# Contributing

## Before a pull request

Run the gates locally (see [Setup](setup.md)):

```bash
ruff check .
ruff format --check .
tools/run-limited.sh pytest -n auto   # parallel; plain `pytest` runs serially
npm run lint
tools/run-limited.sh npm test
docker build --check -f docker/Dockerfile .
```

On a shared machine run the heavy ones (`pytest -n auto`, `npm test`, `node tests/layout/run.mjs ...`) as `tools/run-limited.sh <command>`; it limits concurrent suites and sizes workers from the machine. Locally Playwright takes its worker count from the same budget (`JUSTUP_LAYOUT_WORKERS` overrides it, CI uses 2); without the wrapper it only warns that no test slot was acquired. See [Setup](setup.md).

## Conventions

- Ruff for lint and format (`line-length = 120`, Python 3.14).
- Routes contain no SQL; they call repositories in `app/db/`.
- Prefer module-level imports; use function-local imports only to avoid circular imports.
- Keep modules and functions small and focused; some large modules exist.
- Never swallow exceptions silently.

## Layout contract
The page shell lives in `app/static/css/gentelella-layout.css`; page grids live in `ui.css`. New pages inherit the contract and need no per-page width or height fixes.
- Shell: every page extending `base.html` fills the visible viewport. The top bar and footer are non-shrinking flex rows; `<main>` takes the remaining height and owns vertical document-content scrolling. The footer stays visible in normal flex flow without covering content. No page opts into a fit mode. The root never scrolls horizontally or vertically, and `html`/`body` must not use `overflow-x: hidden` to hide width errors.
- Grids: `.ui-page` is the `ju-page` inline-size container. Column switches use `@container ju-page` with two thresholds, `40rem` (two columns) and `60rem` (wide), so they follow the content width and the sidebar state, not the viewport. Do not add viewport media queries for page grids or fixed pixel sizes per resolution.
- Allowed local overflow: tabs, data tables in `.ju-table-viewport`, `.table-responsive`, `pre`, and map containers may scroll or clip on their own. The list is `CFG` in `tests/layout/harness.mjs`; adding an entry needs a reason.
- Check: `tools/run-limited.sh node tests/layout/run.mjs --profile full --browsers chromium,webkit,firefox` starts the app on a free port with a throw-away data directory. Playwright Test reports each page/viewport as an independent test and audits the top and bottom of `<main>` across viewport, zoom, sidebar and theme states; axe runs on each page at the profile's first viewport. The quick profile covers 320x640, 390x844 and 1280x720@200%; the full profile adds the broader device and desktop matrix. Use `--matrix` for the page/viewport cases and audit self-test, `--gridstack` for dashboard interaction and persistence, `--self-test` for injected-defect checks, `--page` or `--pages` and `--viewports` to narrow a run. Traces and screenshots are retained on failure; set `JUSTUP_LAYOUT_OUTPUT` to place them in a chosen directory. `tools/run-limited.sh npm run test:layout -- --profile quick --browsers chromium,webkit` runs the quick profile locally with the repository's Playwright version. Do not install Playwright or browsers for the committed layout suite; follow project setup for browser availability. The static CSS contract remains in `tools/run-limited.sh pytest -q tests/test_ui_layout_contract.py`. The suite starts the app through `tests/layout/app_stub.py`, which fixes traceroute offline, so the map and hop table render without network access. CI runs the quick page/viewport matrix and audit self-test in Chromium and WebKit (two shards), plus the focused UI regressions as four parallel shards (`chart` 1/2 and 2/2 via `--shard`, `tabs`, `shell`, including GridStack in strict Chromium mode) behind the single required check `Chromium + WebKit UI regressions`. Reproduce a shard locally with its `--grep` from `ci.yml`, for example `JUSTUP_LAYOUT_BROWSERS=chromium,webkit tools/run-limited.sh npx playwright test --config tests/layout/playwright.config.mjs --shard=1/2 --grep '<chart tags>'`. Playwright WebKit is not iOS Safari; check iOS on a real device.
- Traceroute at 1366x1024 (iPad Pro 12.9 landscape): the target detail page may be taller than the viewport and scrolls in `<main>`. That extra page height is accepted as long as nothing is cut off or covered. `tests/layout/network-diagnostics-layout.spec.mjs` (`@network-diagnostics-layout`) asserts that the hop table and the map card are not clipped by an ancestor and that the page does not scroll sideways.
- SMTP settings browser cases run independently in Chromium: `JUSTUP_PYTHON=.venv/bin/python JUSTUP_LAYOUT_BROWSERS=chromium tools/run-limited.sh npx playwright test --config tests/layout/playwright.config.mjs --grep @smtp-ui`. CI runs the same tagged suite in strict Chromium mode.
## Table contract
Every data table follows one contract in `ui.css` ("Responsive data tables"); a table needs no page-specific width, ellipsis or column-hiding rules.
- Markup: wrap the table in `<div class="ju-table-viewport" role="region" tabindex="0" aria-label="...">` and give it `ju-data-table`. Add `rtable` and `data-label` on every `td` when the table may become cards. Helpers: `ju-cell-text` (free text, wraps anywhere, minimum width), `ju-cell-icon` (icon-only column), `actions-cell`.
- Table mode: content-sized columns, headers never wrap or clip, long values wrap. If the columns do not fit, the viewport scrolls horizontally; it is a focusable region, so keyboard and touch can reach it.
- Card mode: an `rtable` switches to label/value cards when its viewport is narrower than `40rem` (`@container ju-table`). The decision follows the available width, so an open sidebar, a dashboard widget or browser zoom are handled alike. No column is hidden; `ellipsis` and `table-layout: fixed` are not used.
- Bespoke card layouts (Targets, Users) are allowed only when the data needs them and live inside the same container query.
- Check: `tests/layout/audit.js` fails on `table-ellipsis`, `table-cell-clipped`, `table-cell-hidden`, `table-scroll-not-operable`, `table-viewport-unlabelled` and `table-mode-mismatch`; the runner seeds long names, many TCP ports and long e-mail addresses.

## PDF typography

- ReportLab report text uses the embedded IBM Plex Sans fonts (Regular, Bold, Italic, Bold Italic)
  and must be shaped with HarfBuzz (`uharfbuzz`). Generation fails if a font cannot be shaped or
  lacks a glyph. Material Icons are symbols and stay unshaped.
- In `app/services/pdf_report.py`, use `_paragraph_style()`, `_draw_text()` and `_text_width()`.
  Do not use `pdfmetrics.stringWidth()` for report layout.
- A typography change must keep the shaping contract tests and the full-report rendering checks
  passing (`tests/test_pdf_report_contracts.py`): searchable text, embedded fonts and layout on A4
  and Letter.

## Versioning and release

- The version lives only in `pyproject.toml`.
- Direct runtime dependencies are in `pyproject.toml`. Prebuilt `gillbates-*` wheels are
  bound explicitly to `https://gill-bates.github.io/python-wheels/simple/` with SHA-256 hashes
  recorded in `uv.lock`; `tools/pyproject-deps.py --gillbates-hashes <arch>` exports them.
  The `ci` extra contains the CI toolkit and is installed separately from runtime wheels.
  SSLyze is pinned to the official `7.1.0` wheel, whose metadata and SHA-256 are checked
  before installation. Public runtime dependencies still resolve at install time.
- Release: set the version, update `CHANGELOG.md`, push the tag `vX.Y.Z`.
- Version format: three numeric parts `X.Y.Z`, optionally with a prerelease suffix
  (`X.Y.Z-rc.1`). `docker-build.yml` and `ci.yml` both check `pyproject.toml` with
  `^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$`. A suffixed version is a
  prerelease and never moves `latest`. Build metadata (`+...`) and other formats are rejected.
- Release notes: the GitHub release takes the whole `## [X.Y.Z] - date` section of
  `CHANGELOG.md` (all categories: `New`, `Changed`, `Fix`, `Security`). The heading needs
  the ` - date` part to be found.

justUp! is released under the Mozilla Public License 2.0; contributions are accepted under it.

## Resource cleanup contracts

| Owner | Cleanup boundary | Focused checks |
| --- | --- | --- |
| Uvicorn signal adapter | Close SSE streams once; preserve framework signal escalation and restore handlers | `tests/test_main_entrypoint.py`, `tests/test_live_events.py` |
| Application lifespan | Stop service restart admission before awaiting tasks; close GeoIP readers and SQLite connections after background users stop | `tests/test_bootstrap_admin.py`, `tests/test_geoip_asn_update.py` |
| Service supervisor | Cancel maintenance timers at shutdown; maintenance waiting is not recovery or heartbeat uptime | `tests/test_supervisor.py`, `tests/test_service_alerts.py` |
| TSDB adapter | Drain active operations before deleting a target store; a timed-out drain leaves the store intact for retry | `tests/test_group_target_atomicity.py`, `tests/test_tsdb_query.py` |
| Backup response | Snapshot native SQLite stores; remove temporary archives on errors, stream completion or an unstarted response | `tests/test_backup_restore.py` |
| Internal encryption | Keep the service-owned key directory and identity persistent; reject missing, changed or unsafe keys before secret use | `tests/test_utils_hardening.py`, `tests/test_smtp_scheduler_send.py` |

Keep test output, compiler caches, screenshots and disposable environments in a task-specific
temporary directory. Remove only that directory after verification; never delete another
session's artifacts or stop its test processes. A failed cleanup is a verification gap, not a
successful resource-release result.

### Integration verification

Run the focused tests for each changed owner through `tools/run-limited.sh`. Test the compiled
private wheels, not only catalog source imports. Use the producer's wheel, installed-tree and
native-module checkers; keep each tested wheel's source commit, filename and SHA-256 together.
The browser checks for local flags use Chromium and WebKit; WebKit is not evidence for real iOS
Safari. PDF flag rendering still uses the separate PNG loader.

The Auth Toolkit's mail-code and passkey modules require their optional extras. justUp! uses the
base honeypot API; missing extras are not a failed base import, but the full optional-module
import check must remain reported as incomplete rather than suppressed.

Complete release acceptance requires native amd64 and arm64 CI image checks, identical tested
and shipped artifact hashes, and scanner reports for the actual built image. A local source test
or Docker build-check does not establish those results. Cleanup simplification coverage belongs
to its scoped report; it is separate from functional integration tests.
