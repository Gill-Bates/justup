# Database rules
Repository and `app/` rules also apply. State lives in SQLite (`sqlite/`); measurements live in the
TSDB (`tsdb.py`). Their retention is separate (`retention.py`, see `docs/development/database-maintenance.md`).
- Keep the `sqlite/` layering described in `sqlite/__init__.py`: domain modules never import
  `migrations`; imports point downwards. A new public name is re-exported there, because callers use
  `from app.db import sqlite as sqlite_db`.
- The schema is initialized directly (`migrations.init_schema`); an incompatible non-empty database is
  rejected, not converted. Do not add a migration or compatibility path. A schema change updates the
  DDL in `schema.py`/`schema_notifications.py` and the layout check in `layout.py` together.
- Open connections only through `sqlite/connection.py` (registry, pragmas, quiesce for backup and
  restore, `transaction`). Use parameterized queries; build SQL text only from fixed identifiers.
- Keep writes short and bounded: one small transaction per batch. Pruning goes through `retention.py`.
  Functions that commit themselves (for example `ixp_prefixes.replace_snapshot`) say so in their docstring.
- Notification inbox, `alerts` and `notification_queue` are separate concepts; do not merge their states.
- `pop_locations.py` is the public facade for PoP data; `pop_lookup.py` holds only the hot-path lookups.
- Never delete WAL or SHM files, and never open a live data directory from a check.
- Run the affected `tests/test_db_*.py`, `tests/test_sqlite_*.py`, `tests/test_tsdb_*.py` and
  `tests/test_pop_*.py` through `tools/run-limited.sh`.
