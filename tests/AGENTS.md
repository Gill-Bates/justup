# Test rules
Repository rules apply; the root `AGENTS.md` owns how heavy runs are started and sized.
- Layout: `tests/test_*.py` pytest modules for the whole application, one module per contract
  (`conftest.py` holds shared fixtures); `js/` pure frontend logic with `node:test`; `layout/` Playwright
  specs and their launcher; `fixtures/` data files; `integration_net/` checks that need real network access.
- Extend the module that owns the contract before adding a new file. Name a test after the behavior,
  not after a review finding.
- `conftest.py` isolates each test: private data directory, reset rate-limit counters, no local Nmap
  worker. Do not undo that isolation in a test; opt in explicitly where a supervisor test needs a worker.
- Never point a test at a live data directory. Use `tmp_path` and synthetic hosts, accounts and keys.
- A failing check is not fixed by a skip, a longer timeout, a retry or a regenerated snapshot
  (global rule on check exceptions).
- Tests of repository tooling (`test_release_tools.py`, `test_workflow_contracts.py`,
  `test_run_limited.py`, `test_container_contract.py`, `js/workflow-contracts.test.mjs`) read `tools/`,
  `.github/` and `docker/` as inputs. A change there needs the matching test run.
- `integration_net/check_public_egress_live.py` needs real network access and is not collected by pytest;
  run it only on request.
