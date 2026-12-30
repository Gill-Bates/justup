# Tools rules
Repository rules apply. Scripts here are repository tooling, not shipped application code.
- Release and CI helpers (`pipeline-*.py`, `verify-*.py`, `nmap-release.py`, `nvd-gate.py`,
  `release-*.py`, `trivy-report.py`, `toolchain-parity.py`, `dockerhub.py`) are described in
  `.github/AGENTS.md` and `.github/workflows/AGENTS.md`; keep that description there and their tests
  in `tests/` in step with a change.
- `nmap-release.py`, `pipeline_common.py` and `pyproject-deps.py` are inputs of `docker/Dockerfile`;
  `.dockerignore` whitelists them. A new build input needs an entry there.
- `run-limited.sh`, `test-budget.mjs` and `run-node-tests.mjs` implement the heavy-run limiter whose rules
  live in the root `AGENTS.md`. Behavior changes need `tests/test_run_limited.py` and
  `tests/js/test-budget.test.mjs`.
- Scripts print English output and exit non-zero on failure. `purge-secret-history.sh` is a dry run
  without `--execute`; the rewrite of Git history runs only on the user's explicit request.
- `db-bench.py`, `tsdb-bench.py`, `make-dummy-dbs.py` and `viewport-matrix.mjs` are local aids, not CI
  gates. Write their output to a temporary directory, not into the repository.
- Lint configs `eslint.config.mjs` and `stylelint.config.mjs` define the frontend lint scope; change a
  scope only together with `package.json`.
