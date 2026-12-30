# Browser JavaScript rules
Repository, `app/` and static-asset rules also apply. Plain scripts, no bundler.
- Extend the owning module before adding another controller: `app.js` shared behavior and modal
  defaults, `base-init.js` and `theme-init.js` startup, `dashboard*.js` dashboard, `target-detail*.js` and
  `target-detail/` target page, `charts/` chart code, `settings.*.js` one Settings tab each,
  `live-events.js` the SSE channel, `utils/` small shared helpers (field errors, modals, tabs, escaping).
  Widget and topic owners are listed in `DESIGN.md` 4.2.
- Treat API, DOM and browser-storage values as untrusted. Use text-safe DOM APIs for user data
  (`utils/escape.js`); keep CSRF (`utils/csrf.js`) and typed error handling (`utils/api-error.js`) on requests.
- Server-side permissions stay authoritative; never infer them from a visible control.
- Handle pending, failed and expired-session states. Prevent duplicate submission and stale responses
  overwriting newer UI state. Reload on `system.resync` instead of assuming events were delivered.
- A value that CSS and JavaScript both need has one source (`DESIGN.md` DC-TOK-3); read it from CSS.
- Pure logic is tested with `node:test` in `tests/js/` by loading the script into a `vm` context
  (`tests/js/shared-globals.test.mjs`). A new global name needs a reason.
- Run `npm run lint` and the affected `tests/js/*.test.mjs` through `tools/run-limited.sh npm test`.
  Browser verification belongs to the matching `tests/layout/*.spec.mjs` at the final stage.
