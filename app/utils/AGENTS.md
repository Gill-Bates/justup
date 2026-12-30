# Utilities rules
Repository and `app/` rules also apply. Several modules here are security controls with consumers in
`api/`, `monitor/`, `services/` and `main.py`; trace imports before changing behavior.
- `ssrf.py`: block loopback, link-local, instance-metadata and non-global addresses for outbound scanners; return the
  validated address so the caller does not resolve again.
- `rate_limit.py`: each `rate_limit(...)` call owns its window; counters are process-wide and in memory.
  Tests reset them through `reset_all`.
- `auth_helpers.py`: one place that resolves the current user (Bearer header, cookie only when the caller
  allows it). Do not add a second token parser.
- `crypto.py`: internally managed, domain-separated keys. Never log key material or write it into
  projections, backups or error messages.
- `backup*.py`, `scheduled_backup.py`: backup creation and restore are blocking and
  run via `asyncio.to_thread`. A restore swaps data with a journal, rollback and crash recovery; trace a
  failure through restart before changing it. Do not touch a live data directory from a check.
- `runtime_settings.py` is the connection-free read path for settings that the UI manages (cached a few
  seconds, dropped on every settings write). Use it from code without a request connection instead of
  adding environment variables; `config.py` holds only start-time defaults.
- `maintenance.py`: components that write the data directory run inside `work_section()`, so a restore
  never swaps files under a live writer.
- `status_palette.py` serves PDF and e-mail only and never reads CSS (`DESIGN.md`, DC-TOK-7).
- Run the module's own tests (`tests/test_ssrf_guard.py`, `tests/test_rate_limit.py`,
  `tests/test_backup_restore.py`, `tests/test_config_env_fallback.py`, `tests/test_maintenance.py`)
  through `tools/run-limited.sh`.
