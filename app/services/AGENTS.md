# Services rules
Repository and `app/` rules also apply.
- Nmap: `nmap_client.py` talks to `nmap_worker.py` over the Unix socket named by `JUSTUP_NMAP_SOCKET`;
  `nmap_local.py` supervises a worker only outside the container image. Keep the privileged part in the
  worker, validate targets before they reach it, and report an unavailable worker as unavailable.
- Outbound requests to user-supplied hosts go through `app/utils/ssrf.py`; resolve once and connect to the
  validated address.
- `event_bus.py` publishes invalidation hints with ids only. Publishing must never block or raise,
  because the scheduler and request threads call it.
- `notifications/`: every message is queued by `spooler.py` before delivery and retried with
  exponential backoff. Retry budget and validity live in `delivery_policy.py`; do not add a second
  policy.
- `service_alerts.py` writes with its own short-lived connection so a failing service cannot block on
  the request path.
- PDF generation (`pdf_*.py`) runs in `pdf_worker.py`, not in the request. Colors come from
  `app/utils/status_palette.py`, not from CSS.
- `pop_refresh.py` replaces the IXP prefix snapshot in one transaction after a plausibility check; keep
  that all-or-nothing behavior.
- Run the module's own tests (`tests/test_nmap_*.py`, `tests/test_spooler_*.py`, `tests/test_pdf_*.py`,
  `tests/test_pop_*.py`, `tests/test_notifications.py`, `tests/test_live_events.py`) through
  `tools/run-limited.sh`.
