# Browser layout suite rules
Repository and `tests/` rules also apply. Playwright specs, the runner (`run.mjs`) and the offline app
launcher (`app_stub.py`, fixed traceroute, throw-away data directory).
- Run only at the final stage and only through `tools/run-limited.sh`, with `--config
  tests/layout/playwright.config.mjs`. Check a selection with `--list --grep '@tag'` first.
  Use the repository's Playwright install; do not install packages or browsers for it.
- Tags in the `--grep` strings of `.github/workflows/ci.yml` select the CI shards. A new spec that CI
  should run needs a tag and a CI entry. Spec titles saying "200 % zoom" must also say "effective"
  (`tests/test_ui_layout_contract.py`).
- Replace a fixed wait with `expect.poll` or `waitForFunction` on a state signal when you touch a spec.
  Do not raise timeouts to turn a run green.
- Allowed local overflow regions are the `CFG` list in `harness.mjs`; adding an entry needs a reason.
  `audit.js` defines the layout and table defects the runner reports.
- Playwright WebKit is not iOS Safari; do not claim iOS evidence from it.
