# Database maintenance

SQLite stores application state; the time-series store (TSDB) stores measurements.
Retention for each is separate. Both are maintained automatically.

## Process model

Maintenance coordination (backup, restore, housekeeping) is per process. justUp! is
supported as a single process; do not use `--workers` or several instances on one
data directory.

## SQLite

SQLite runs in WAL mode with `synchronous=FULL`, so committed data survives a
system crash. Never delete WAL or SHM files by hand.

The scheduler runs SQLite cleanup about hourly:

| Data | Kept |
| --- | --- |
| Expired authentication tokens | removed |
| Login attempts | 24 hours (active lockouts stay) |
| Quality samples | 30 days |
| Resolved monitoring alerts | 730 days (open alerts stay) |
| Delivery queue | sent/failed 7 days (pending stay) |
| POP import runs | 90 days (at least the latest 20) |
| Unreviewed PoP candidates and observations | 365 days, deleted together |
| Reviewed PoP candidates and review audit | retained; no automatic deletion |
| Inbox notifications | 180 days, read or unread |

### PoP candidate review

PeeringDB facilities are grouped by known city **and country**. A group whose
coordinates disagree by more than 50 km, or disagree with a curated city anchor,
is skipped. A curated seed/manual position wins; otherwise the deterministic
facility centroid is stored in `pop_city_evidence` with its source and facility
count. This table is not read by hostname lookups. The importer neither creates
nor refreshes productive router aliases, and it does not retire existing aliases.
Seed, manual and historical learned rows are not overwritten. Repeated identical
snapshots leave city evidence unchanged.
Import status counts accepted facilities as `processed` and city-evidence rows
as `inserted` or `updated`; productive alias counts are unchanged.

Traceroute candidates are stored separately in `pop_alias_candidates` and
`pop_candidate_observations`. Route fingerprints deduplicate repeats; an IPv4
`/24` or IPv6 `/48` identifies an independent network context. Provider/parser
context is recorded separately and cannot make the same network independent. At most
5,000 candidates and 20 observations per candidate are retained. Quality score
is 0 without a local GeoLite2 proposal, 40 with one, and 70 only with at least
two independent, non-conflicting contexts. A country conflict or positions more
than 250 km apart blocks approval. These scores do not change production lookup
confidence. A matching city/country may suggest a curated canonical code, marked
`geolite2-city+curated-code`; the suggestion never confirms the alias. There is
**no automatic promotion**.

Inspect candidates and historical `source='learned'` rows read-only:

```bash
python tools/pop_candidate_review.py /path/to/justup.db inspect
```

After reviewing independent route evidence and confirming a city-level position,
an operator may explicitly approve or reject a code. Approval requires two
independent contexts, no recorded conflict, and a reviewed country agreeing with
the GeoLite2 proposal. A reviewed alias has source `learned`, confidence 70 and
priority 10; it never replaces an existing active alias. `--canonical` may
attach the alias to the inspected suggestion only when a nearby curated
seed/manual anchor exists; without it, the candidate code is its own canonical.
The actor, evidence,
action and UTC time are retained in `pop_candidate_reviews`.

```bash
python tools/pop_candidate_review.py /path/to/justup.db approve abc \
  --actor operator --evidence 'ticket and independent route review' \
  --canonical fra --city Frankfurt --country DE --lat 50.1 --lon 8.6
python tools/pop_candidate_review.py /path/to/justup.db reject abc \
  --actor operator --evidence 'country conflict'
python tools/pop_candidate_review.py /path/to/justup.db revoke abc \
  --actor operator --evidence 'new contradictory evidence'
```

Approval and revocation write to the specified database; take a verified backup
and review the `inspect` output before using them on an installation. Revocation
retires only the row linked to that approval, without deleting it. Historical
learned rows without a matching review remain in their previous active/retired
state and are shown with no review status; cleanup of those rows
requires a separate authorised operation.

Imports never overwrite manual or seed rows or an active reviewed `learned` row; after a
revocation the import may reclaim the alias. An import record with invalid coordinates
(NaN, infinite or outside latitude -90..90 / longitude -180..180) is skipped, not clamped:
clamping would store a position that no source reported.

Inbox notifications are removed automatically after 180 days, unread ones included;
their read and hidden marks go with them.

The WAL is checkpointed regularly and truncated when it exceeds 64 MiB. Databases created by
this release use `auto_vacuum=INCREMENTAL`: the scheduler returns free pages in small
steps after the cleanup. A full `VACUUM` is never run automatically. To shrink the file
further, compare `freelist_bytes` with `db_bytes`
in the database health view, make sure free disk space for a second copy exists,
take and verify a backup, stop writers, and run `VACUUM` once.

### Schema baseline and versioning

The application database is `data/sqlite/justup.db`. Its layout is versioned with
`PRAGMA user_version`; the current schema is version 2. `SCHEMA_VERSION` and
`_create_baseline_schema()` live in `app/db/sqlite/schema.py`. Validation and
initialization live in `migrations.py`, and layout comparison in `layout.py`.
The migration registry is empty: this release creates a Greenfield database or
opens the current schema, without converting older data.

Users have one linked recipient (`recipients.user_id`, `UNIQUE`, `ON DELETE CASCADE`).
Triggers create a disabled, channel-less recipient for a new user, prevent deleting
it independently, and prevent changing its `user_id`. Initialization repairs
missing recipient triggers and missing user recipients. A standalone recipient
needs a phone or email; an enabled recipient must have a channel.

`targets.down_alert_delay_minutes` defaults to 5; the API accepts 1-10 minutes.
The stored `targets.ping_timeout_minutes` column is not used by monitoring.

#### Startup behaviour

| State of the file | Result |
| --- | --- |
| No schema objects, `user_version` 0 | Create the complete baseline and stamp version 2 |
| Version 2, matching layout and valid data | Open; repair missing user recipients and their triggers |
| Version 1 | Refuse without writes (`missing_migration_path`) |
| Version above 2 | Refuse without writes (`future_schema`) |
| Schema objects but `user_version` 0 | Refuse without writes (`unversioned_database`) |
| Version 2 with layout drift or foreign key violations | Refuse without writes (`schema_drift`) |
| Corrupt SQLite file | Refuse without writes (`corrupt_database`) |

Validation reads version, layout, integrity and foreign keys in one read-only
snapshot. Creation and the version stamp share one `BEGIN IMMEDIATE` transaction;
the check repeats under the write lock. Failure rolls back creation and stamping
together. Changing `user_version` by hand does not make an unsupported layout valid.

#### Layout validation

The check compares columns, declared types, `NOT NULL`, defaults, primary keys,
foreign keys, unique constraints, normalized `CHECK` expressions and required
indexes. Column order is ignored. Existing triggers must match the current schema;
unknown tables or indexes cannot replace required objects. Drift errors contain
schema details, not row values.

#### Backup and recovery

Use the Backup UI or SQLite Backup API for a consistent live snapshot; a file copy
can miss committed WAL transactions. Keep the matching `data/tsdb/` measurements
and preserve `data/crypto/` separately. [Backup & restore](../features/backup.md)
requires the exact application version, current schema and original installation key.

Keep refused databases intact. To start fresh, stop the app and use a separate,
empty data directory. Do not mix a new application database with old measurement
files: target IDs are assigned again and could refer to different targets.

## Measurements (TSDB)

Each target has one native SQLite store at `data/tsdb/target-<id>.db`, containing
its metric series. `gillbates-tsdb-sqlite` owns chunk storage, compression,
downsampling, retention and verified snapshots. Daily housekeeping flushes closed
hourly chunks, builds 5-minute and hourly rollups, applies retention and checkpoints
the database. See
[Storage & retention](../configuration/storage.md) for the retention table.

Housekeeping uses cooperative budgets between native calls. Busy, stopped,
budget-exhausted or failed work is reported as incomplete and can resume later;
it is not recorded as a successful run. Store context managers close native
handles, and file-user registration covers their full open-to-close lifetime.
There is no JSONL reader or import path.
The `tsdb/` directories are created with mode `0700`; a group-writable directory is rejected.

Deleting a target drains active TSDB operations and removes its database and side
files before the application SQLite commit, inside the same request. A timed-out
drain answers 503 and leaves data intact for retry. If files remain, the request fails with 500 and
the row is rolled back. If the commit fails after file removal, the target stays
with an empty history and the failure is logged. Fix the error before retrying the
delete; retention needs no sweep for deleted targets.

Group deletes check emptiness and delete in one immediate write transaction. A group that
still has targets is refused with 409; group names are unique (exact match), and a clash
that appears at write time also returns 409.
