# Middleware rules
Repository and `app/` rules also apply. `main.py` registers these classes and owns their order; Starlette
runs the last added first, so check the order there before adding or moving one.
- `csrf.py`: double-submit token for UI routes. The token rotates only on the paths in `_CSRF_ROTATION_PATHS`;
  a new exempt or rotating path needs a test in `tests/test_api_hardening.py`.
- `maintenance.py`: answers every state-changing request with 503 while a restore runs. It shares the
  response with `app/utils/maintenance.py`; do not build a second maintenance reply.
- `body_limit.py`: pure ASGI middleware that caps the restore upload while the body streams in, before
  multipart parsing and authentication. Keep it free of `BaseHTTPMiddleware`, which buffers the body.
- `security_headers.py`: only the framing control is enforced; the CSP stays report-only until the reported
  violations are gone. `CSP_REPORT_PATH` is shared with `csrf.py`.
- Middleware imports from `utils` only, never from `api`, `db` or `services`.
- Checks: `tests/test_maintenance.py`, `tests/test_api_hardening.py`, `tests/test_security_headers.py`,
  run through `tools/run-limited.sh`.
