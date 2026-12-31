<!-- Generated: 2026-09-21 | Updated: 2026-12-30 -->
# .github

## Purpose
GitHub repository automation and assets: CI/CD workflows (PR gate with Ruff and dependency-free tests, container, frontend, manifest, workflow-lint, and source-scan jobs, plus full pytest and browser jobs for releases; multi-arch Docker release; documentation deployment).

## Key Files
| File | Description |
|------|-------------|
| `actionlint.yaml` | actionlint config declaring the `ubuntu-26.04-arm` runner label that older actionlint releases do not know |
| `../tools/verify-libsignal-native.py` | Read-only verifier run inside each release image; checks the libsignal JNI library packaged in the jar (name, ELF header) and dlopen()s it, not a JVM load or Signal delivery |
| `../tools/verify-runtime-image.py` | Runtime image purity check (no build tools, caches, source trees or object files; filesystem and layers), run before the push |
| `../tools/private-package-check.py` | Compiled-only gate for the `gillbates-*` packages: fetches the owner's checker at a pinned commit and SHA-256 (`prepare`) and requires it to reject injected source, C files, unstripped modules and a missing package (`selftest`) |
| `../tools/verify-nmap-worker.py`, `../tools/nmap-release.py` | Nmap release gate: `nmap-release.py` resolves and PGP-verifies the stable source release in `meta`; its `release-assets` command prepares the verified archive, signature and manifest as release assets; `verify-nmap-worker.py` runs inside each image (binary, capabilities, scan and trace through the worker socket) |
| `../tools/nvd-gate.py`, `../tools/release-publish.py` | Release gates: `nvd-gate.py` builds the Nmap SBOM and blocks on CRITICAL NVD CVEs for Nmap and libpcap (exceptions in `.nvdignore`); `release-publish.py` plans and verifies the draft-first GitHub release (assets by size, digest and SHA-256) |
| `../tools/verify-manifest.py`, `../tools/toolchain-parity.py`, `../tools/trivy-report.py`, `../tools/release-newest.py`, `../tools/dockerhub.py` | Tested release helpers: index and digest check, architecture parity with required fields, Trivy report validation and summary, newest-release decision, Docker Hub access (details in `workflows/AGENTS.md`) |
| `../tools/pipeline_common.py`, `../tools/pipeline-install.py`, `../tools/pipeline-docs.py`, `../tools/pipeline-release-image.py` | Job bootstrap (diagnostics, temp directory), checksum-verified Trivy/actionlint install, docs scan and navigation checks, checked-image export/verify/push |
| `../tools/pyproject-deps.py`, `../tools/verify-sslyze-wheel.py`, `../tools/image-dependency-versions.py` | Dependency lists from `pyproject.toml`, fetch and SHA-256 check of the official SSLyze wheel, installed versions of an image |

## Subdirectories
| Directory | Purpose |
|-----------|---------|
| `docker/` | Dockerfile for the private wheel builder |
| `img/` | Repository image assets |
| `workflows/` | GitHub Actions pipelines: `ci.yml` (PR gate), `docker-build.yml` (tagged release), `docs-build.yml` (Pages). See `workflows/AGENTS.md` |

## For AI Agents

### Working In This Directory
- Every third-party workflow action is pinned to a full commit SHA with a version comment; keep pins when editing.
- Do not commit secrets; workflows read Docker Hub credentials from repository secrets.
- Agents neither push nor publish (the user pushes); no weakening of gates and no skipped tests to get a workflow green.
- `ci.yml` runs on branch pushes and PRs targeting `main`. Those runs use lightweight checks; native wheels, full pytest and Chromium/WebKit browser jobs run when the release workflow calls CI or on manual dispatch with `run-full=true`. `docker-build.yml` starts from version tags or a manual tag dispatch. Keep the focused browser shards and shell viewport matrix in full CI; the full profile and Firefox remain local.

### Testing Requirements
- Workflow structure and release helpers have local tests; a GitHub Actions run is still needed to verify hosted job execution.
- The steps inside them are reproducible locally; job contents and commands are listed once in `workflows/AGENTS.md`. Run `actionlint .github/workflows/*.yml` after workflow edits; CI also runs zizmor (see `workflows/AGENTS.md`).
- Local reproduction of the Playwright, pytest and Node steps goes through `tools/run-limited.sh` (see root `AGENTS.md`); the workflows themselves call the tools directly.
- Never run the arm64 image build locally (no emulation); `linux/arm64` is built and verified only on the native runner in Actions.
- The release workflow checks each built image's Nmap worker (privilege separation, scan, traceroute, no `mtr`), libsignal native library (packaging plus dlopen) and runtime-image purity, publishes only a verified candidate index, and compares installed toolchain versions across architectures; it does not prove that Signal starts or sends a message.

### Common Patterns
- Least-privilege `permissions:` blocks per workflow/job, `concurrency` groups, explicit `timeout-minutes`, named `ubuntu-26.04` for x64 jobs and `ubuntu-26.04-arm` for arm64, which has no moving label.

## Dependencies

### Internal
- `docker/Dockerfile`, `docker/entrypoint.sh`, `docker/nmap-worker.sh`, `docker/libsignal-pins.txt`, `zensical.toml`, `pyproject.toml`, `uv.lock`, `package.json`, `CHANGELOG.md`, `LICENSE`, `.trivyignore`, `.trivyignore.yaml`, `.nvdignore`, `app/static/` (lint targets), `tests/`, `tools/`.

### External
- GitHub Actions, Docker Hub, GitHub Pages, Trivy, Node.js/npm (ESLint, Stylelint).

<!-- MANUAL: Any manually added notes below this line are preserved on regeneration -->
