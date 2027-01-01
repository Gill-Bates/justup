# Monitor rules
Repository and `app/` rules also apply. `scheduler.py` is the single in-process scheduler; `checks.py` and
`quality_probe.py` are the network probes it calls.
- `checks.py`: every outbound probe (ping, HTTP, TCP, UDP, certificate) validates its target through
  `app/utils/ssrf.py` and connects to the validated address. Do not resolve a host a second time or add a
  probe that skips that guard; `skip_ssrf_check` is for explicitly trusted callers only.
- Error text that reaches storage, logs or notifications goes through `_sanitize_error` and `redact_url`.
- `quality_probe.py` measures the monitor's own connectivity. While its state is `down` or `degraded`, target
  checks are suspended so the host's outage raises no alerts; keep that gate in front of any new check path.
- `scheduler.py` owns check cadence, retry and alert state, and writes results through `app/db`. It publishes
  through `app/services/event_bus.py` and `app/services/notifications`; the dependency never points back from them.
- Settings that the UI manages (quality score, thresholds) are read through `app/utils/runtime_settings.py`,
  not environment variables.
- Checks: `tests/test_check_*.py`, `tests/test_scheduler_*.py`, `tests/test_quality_gate.py`,
  `tests/test_monitor_round4.py`, run through `tools/run-limited.sh`.
