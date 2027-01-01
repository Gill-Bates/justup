# Development Setup

## Prerequisites

- Python ≥ 3.14
- Node.js 24 (for JS/CSS lint and `node:test`; the major CI pins in `ci.yml`, keep it in step)
- The system tools `ping` (for checks) and `nmap` (for traceroute and port scans)
- A platform with prebuilt shared-package wheels (see [Shared packages](#shared-packages))

On Debian/Ubuntu:

```bash
sudo apt-get install iputils-ping nmap
```

## Python environment

```bash
python -m venv .venv
source .venv/bin/activate
deps_dir="$(mktemp -d "${TMPDIR:-/tmp}/justup-deps-XXXXXX")"
python tools/pyproject-deps.py --locked > "$deps_dir/all.txt"
grep -v '^gillbates-' "$deps_dir/all.txt" > "$deps_dir/runtime.txt"
python tools/pyproject-deps.py --gillbates-hashes x86_64 > "$deps_dir/gillbates.txt"
pip install --only-binary=:all: \
  -r "$deps_dir/runtime.txt"
pip install --only-binary=:all: --no-deps --no-compile --require-hashes \
  --index-url https://gill-bates.github.io/python-wheels/simple/ \
  -r "$deps_dir/gillbates.txt"
python tools/pyproject-deps.py dev > "$deps_dir/dev.txt"
pip install --only-binary=:all: -r "$deps_dir/dev.txt"
python tools/pyproject-deps.py docs > "$deps_dir/docs.txt"
pip install --only-binary=:all: -r "$deps_dir/docs.txt"
pip check
rm -r "$deps_dir"
```

The direct runtime dependencies are in `pyproject.toml`; each install resolves the
newest compatible public wheels available at that time. SSLyze is pinned to the
official `7.1.0` wheel. CI fetches and verifies it once with
`tools/verify-sslyze-wheel.py`; the test and image jobs reuse that artifact.
Dev tools remain pinned in the `dev` extra; Zensical is in the
`docs` extra. `tools/pyproject-deps.py` prints the respective direct dependencies.

### Shared packages

Eleven runtime packages ship as prebuilt compiled wheels on the explicit PEP 503 index
`https://gill-bates.github.io/python-wheels/simple/` (cp314, `manylinux_2_28_x86_64`
and `manylinux_2_28_aarch64`). `pyproject.toml` pins their exact versions and binds
every `gillbates-*` package to the `gillbates` index in `[tool.uv.sources]`;
`uv.lock` records their SHA-256 hashes. `tools/pyproject-deps.py --gillbates-hashes <arch>`
exports those hash-locked requirements without changing the public dependency ranges.

| Package | Integration in justUp! |
| --- | --- |
| `gillbates-auth-toolkit` | Signed login proofs, honeypot validation and backup encryption (`encryption` extra) |
| `gillbates-country-flags` | Bundled flag assets |
| `gillbates-github-release-checker` | Release version comparison |
| `gillbates-geoip` | GeoLite2 City and ASN download and lookup |
| `gillbates-hardware-governor` | CPU and memory detection for PDF worker pool sizes |
| `gillbates-logging` | Log formatting and startup banner |
| `gillbates-public-ip` | Public egress detection |
| `gillbates-shutdown-handler` | Signal-handler chaining for orderly shutdown |
| `gillbates-sqlite-toolkit` (`0.6.6`) | Application connections and persistent crypto key handling |
| `gillbates-tsdb-sqlite` | Native measurement storage; the adapter retains monitoring rules |
| `gillbates-watchdog` | Background-service supervision; the adapter retains maintenance and status policy |

`gillbates-ci-toolkit` is separate optional tooling in the `ci` extra, not a
runtime dependency.

CI's `wheels` job downloads and SHA-256 verifies the prebuilt wheels once per
architecture (no Git, compiler or token needed for the wheel download). Tests and
the image build consume the same artifact; the image receives it as
`--build-context wheels=<directory>`, without Git credentials.
Private implementation modules ship compiled, not as editable source installs.

## Frontend tools

```bash
npm install
```

For one-off interactive UX checks, the "Full browsers" block in `setup.conf`
installs Playwright (1.64.1, the repository's version) and axe-core's Playwright integration (pinned in that block) under
`/opt/ux-test-tools`. The committed layout suite uses this repository's
`node_modules` and `package-lock.json` instead. The block's `playwright install
--with-deps chromium webkit firefox` also installs operating-system packages;
it can request elevated privileges and changes the host, in addition to
downloading browser binaries.

## Run locally

```bash
python run.py
```

Local startup creates the [installation key](../configuration/environment.md#encryption-key)
and a new database in `data/`. For isolated startup and cleanup checks,
use a task-specific temporary data directory; see
[Contributing](contributing.md#resource-cleanup-contracts).

## Quality gates

The same checks as in CI:

| Gate | Command |
| --- | --- |
| Python lint | `ruff check .` |
| Format | `ruff format --check .` |
| Python tests | `tools/run-limited.sh pytest -n auto` (parallel via pytest-xdist; omit `-n` for a single test or a debugger) |
| JS/CSS lint | `npm run lint` |
| JS tests | `TZ=Europe/Berlin tools/run-limited.sh npm test` |
| Container check | `docker build --check -f docker/Dockerfile .` |

### Heavy local runs

Several sessions can share one machine, so run heavy suites through the wrapper. It takes a free slot from a lock directory outside the repository (`${TMPDIR:-/tmp}/justup-test-slots-<uid>`) and sizes slots, cores and workers from this machine (affinity, cgroup limit, free RAM, load):

```bash
node tools/test-budget.mjs                      # show the computed budget
tools/run-limited.sh pytest -n auto             # -n is capped to the budget
tools/run-limited.sh npm test                   # runs npm run test:local
tools/run-limited.sh node tests/layout/run.mjs --profile quick --browsers chromium
```

A local `npx playwright test` outside the wrapper only prints a warning that no shared test slot was acquired; it is not blocked. `npm run test:local` runs the Node tests with the budgeted concurrency. Overrides (environment only): `JUSTUP_TEST_SLOTS`, `JUSTUP_TEST_CPU_SHARE`, `JUSTUP_TEST_CORES_PER_RUN`, `JUSTUP_TEST_RAM_PER_WORKER_MB`, `JUSTUP_LAYOUT_WORKERS`; formula and full list in `AGENTS.md`. A CPU quota is applied only if `systemd-run --scope` works for your user; otherwise only worker caps are active and only one heavy run at a time is allowed (unless `JUSTUP_TEST_SLOTS` is set). CI does not use the wrapper.

## Build the documentation locally

```bash
.venv/bin/zensical serve -f zensical.toml      # live preview
.venv/bin/zensical build -f zensical.toml --strict --clean
```

!!! note "strict build"
    `--strict` aborts on warnings, including broken links and anchors. CI separately
    checks navigation targets with `tools/pipeline-docs.py output`. Fix the page or
    link rather than lowering the `validation` settings.
