# Application rules
These rules supplement the repository-root `AGENTS.md` and apply throughout `app/`.
Read the nearest directory rules before editing; shared repository policy stays at the root.
## Responsibilities
| Directory | Responsibility | Owning checks |
| --- | --- | --- |
| `api/` | FastAPI routers (JSON API, HTML frontend, HTMX fragments, SSE) | `tests/test_api_*.py`, `tests/test_browser_auth_contract.py` |
| `db/` | SQLite repositories, schema, time-series store (TSDB), retention | `tests/test_db_*.py`, `tests/test_sqlite_*.py`, `tests/test_tsdb_*.py` |
| `services/` | Domain services: Nmap, PDF, notifications, PoP data, event bus | per module under `tests/` |
| `utils/` | Configuration, authentication helpers, crypto, SSRF guard, rate limit, backup and restore | per module under `tests/` |
| `monitor/` | Scheduler and network checks (ping, HTTP, TCP, certificate) | `tests/test_check_*.py`, `tests/test_scheduler_*.py`, `tests/test_monitor_round4.py` |
| `middleware/` | CSRF, maintenance write block, request size limit, security headers | `tests/test_maintenance.py`, `tests/test_api_hardening.py` |
| `models/` | Pydantic request/response models and password/token hashing | `tests/test_models_and_settings.py` |
| `static/`, `templates/` | Hand-written frontend without a build step | see their own rules |
## Boundaries
- `main.py` builds the app and owns startup, shutdown and middleware order. justUp! runs as one
  process; scheduler, rate limiter, maintenance mode and queues live in it. Do not add worker
  processes or code that assumes several app processes on one data directory.
- Dependencies point downwards: `api` calls `services`, `db` and `utils`; `db` never imports `api`.
  A new router is registered in `main.py`.
- Only the Nmap worker (`services/nmap_worker.py`, started by `docker/nmap-worker.sh`) holds
  `CAP_NET_RAW`. The web process reaches it through its Unix socket and never runs privileged scans itself.
- `justup-cli` and `run.py` import these modules directly; trace them before renaming a public name.
- Before editing, inspect both callers and checks that read or package the changed source itself.
  `docker/Dockerfile` copies all of `app/` into the image.
- Run tests through the root's limiter and the narrowest selection; instructions-only changes need
  content and reference checks, not application or browser execution.
