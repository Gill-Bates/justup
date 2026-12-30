# Storage & retention

Review disk usage under **Settings > Storage**. You need an administrator account to delete history.

## Data locations

| Path | Content |
| --- | --- |
| `sqlite/` | Settings, users, targets, alerts and notifications |
| `tsdb/` | Measurement history for each target |
| `tsdb-retired/` | Replaced or reassigned readable metrics files preserved on restore |
| `backup/` | Scheduled daily backups stored on the host (never included in backups) |
| `crypto/` | Installation key and identity; see [Encryption key](environment.md#encryption-key) |
| `pdf_reports/` | Generated PDF reports |
| `signal/` | signal-cli account and state |
| `geoip/` | GeoLite2 City and ASN databases |

## Retention

Older measurements are summarized automatically to reduce storage use. Configure the maximum
history for each target with its **Retention** setting.

| Resolution | Kept for |
| --- | --- |
| Raw | up to 30 days |
| 5 minutes | up to 180 days |
| 1 hour | up to 3650 days |

The per-target **Retention** (1-3650 days) is the upper bound for every
resolution. A 45-day target keeps raw data for 30 days and rollups for 45 days.
Charts and reports choose the resolution by range: up to 30 days raw, up to 180
days 5-minute, longer ranges hourly.

Availability summaries retain an outage within each time bucket. Individual HTTP status codes
are kept only in the raw history. Automatic housekeeping removes measurements that exceed retention.

## Deleting a target

Deleting a target also deletes its measurements. Back up history you still need before confirming.
If a deletion reports a storage error, some history may already be gone. Ask the instance
administrator to resolve the error before retrying; a backup is needed to recover removed history.

## Freeing storage

The **Storage Statistics** card shows **SQL Database**, **TSDB Storage** and **Data Points**.
Use its **Refresh** control to request current figures.

| Action | Effect |
| --- | --- |
| **Delete all Metrics** | Permanently removes measurement history for all targets. |
| **Clear Alert History** | Permanently removes monitoring alerts. |
| Reset a target's measurements | Removes that target's history while keeping the target configured. |

The two global deletion actions require your administrator password. There is no separate
**Allow Metric Purge** switch. New monitoring cycles can produce measurements after a reset or purge.

!!! warning "Deletion cannot be undone"
    Export reports or create a backup before deleting history you may need later.

For regular storage control, shorten target retention instead of repeatedly deleting all history.
See [Backup & restore](../features/backup.md).
