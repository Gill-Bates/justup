# JavaScript test rules
Repository and `tests/` rules also apply. These are `node:test` modules (`*.test.mjs`) for the frontend in
`app/static/js` and for repository tooling; browser behavior belongs in `tests/layout/`.
- Load the shipped file and test its logic; do not copy code into the test. A new `*.test.mjs` is picked up
  by `npm test` and `tools/run-node-tests.mjs` without registration.
- Keep a test free of network, browser and shared state. Use `node:` built-ins and fakes.
- `workflow-contracts.test.mjs`, `test-budget.test.mjs` and `layout-workers.test.mjs` read `.github/` and
  `tools/` as inputs; a change there needs the matching test run.
- Do not use fixed sleeps or longer timeouts to make a test pass; wait on an observable state.
- Run one file with `tools/run-limited.sh node --test tests/js/<name>.test.mjs`. A complete run is
  `tools/run-limited.sh npm test`.
