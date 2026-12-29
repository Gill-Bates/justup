# Storage & Retention

All state is in one data directory (`JUSTUP_DATA_DIR`).

## Data locations

| Path | Content |
| --- | --- |
| `sqlite/` | Configuration, users, targets, alerts, notifications (SQLite, WAL mode) |
| `tsdb/target-<id>.db` | One native SQLite measurement database per target, containing its metric series |
| `crypto/` | Installation key and identity; see [Encryption key](environment.md#encryption-key) |
| `pdf_reports/` | Generated PDF reports |
| `signal/` | signal-cli account and state |
| `geoip/` | GeoLite2 City and ASN databases |

## Retention

Measurements are rolled up automatically. There is no setting.

| Resolution | Kept for |
| --- | --- |
| Raw | up to 30 days |
| 5 minutes | up to 180 days |
| 1 hour | up to 3650 days |

The per-target **Retention** (1-3650 days) is the upper bound for every
resolution. A 45-day target keeps raw data for 30 days and rollups for 45 days.
Charts and reports choose the resolution by range: up to 30 days raw, up to 180
days 5-minute, longer ranges hourly.

Availability metrics keep the minimum per bucket, so an outage never disappears.
`http_status` is not rolled up; its history is the raw 30 days.

Daily housekeeping flushes and compresses native chunks, builds rollups, applies
retention and checkpoints each target database. The store does not read or import
JSONL history. Details: [Database maintenance](../development/database-maintenance.md#measurements-tsdb).

## Deleting a target

Deleting a target drains active measurement operations before removing its files
and committing the database row deletion. A drain timeout leaves the files and row
intact for retry. If file removal fails, the row is kept and the request fails with
`500`; some files may already have been removed. Fix the storage error before retrying.

Resetting measurements uses the same admission fence. A measurement cycle that began
before the reset cannot recreate metrics, cached status or alerts afterwards; a fresh
cycle is required. This fence coordinates this application process, not external
programs opening the target database files.

!!! warning "Known limitation (1.0)"
    If the database commit fails after file removal, the target remains with an
    empty history. The request returns `500` and logs `delete failed at commit`;
    only a backup can restore the history. Repeating the delete removes the row.

## Freeing storage

Admins can view storage statistics (Settings > Storage) and:

- purge monitoring alerts,
- purge all measurements (needs **Allow Metric Purge** and the admin password),
- reset the measurements of one target.

Use shorter retention for rarely used targets. For backups, see
[Backup & restore](../features/backup.md).
