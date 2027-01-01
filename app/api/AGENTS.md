# API rules
Repository and `app/` rules also apply. This directory holds the routers that `main.py` registers.
- Authenticate every route through `auth.py`: `get_current_user` for reads, `require_admin` (or
  `require_can_close_alerts`) for changes. Cookie tokens are accepted only on UI routes; API routes use
  Bearer tokens (see `app/utils/auth_helpers.py`). An unauthenticated route needs a stated reason
  (`health.py`, `csp_report.py`, the login page).
- Put a `rate_limit(...)` dependency on routes that mutate state or are reachable without a session.
  The limiter counts before authentication and body validation; keep it in the route `dependencies`.
- Use `utils/deps.get_conn` for the per-request connection. SQL belongs in `app/db/`; routes call
  repositories and do not open their own connections.
- `frontend.py` serves server-rendered pages and HTMX fragments: full pages redirect to login, fragments
  answer with `HX-Redirect`. Keep that split when adding a page; template and script hooks are owned by
  `../templates/` and `../static/js/`.
- Validate input with the models in `../models/` and keep error bodies free of paths, SQL, secrets and
  stack traces. Never return password hashes, token values or encryption keys.
- Publish a change that browsers should see through `app/services/event_bus.py`; events carry ids only.
- Run the affected `tests/test_api_*.py`, `tests/test_*_api.py` and the module's own tests through
  `tools/run-limited.sh`.
