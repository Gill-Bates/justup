# Backup & Restore

Admins back up application state into one signed archive (Settings > Backup) and
restore it on the same installation and application version.

## Backup

The archive `justup_backup_<date>_<time>_<64 hex>.tar.bz2` contains the SQLite
databases, the measurements, PDF reports, and `data/backup-manifest.json`. The
64 hex characters are the HMAC-SHA256 signature over the complete archive,
including the manifest.

- Databases are consistent snapshots. Monitoring keeps running during a backup.
- Each target's measurement database is copied with the native backup API. These
  snapshots are not captured at a single common point in time; recent points can
  be in one target's snapshot but not another's.
- A backup cannot run during a restore (HTTP 503 with `Retry-After`).

The signing key is derived from the installation key or set with
`JUSTUP_BACKUP_HMAC_SECRET`; see [Environment variables](../configuration/environment.md).
It is not stored in the archive.

!!! warning "Keep the key separate"
    The archive excludes `crypto/`, Signal account state and GeoLite2 databases.
    Preserve the installation's [crypto directory](../configuration/environment.md#encryption-key)
    separately. Restore keeps that directory in place; encrypted settings need its original key.

### Format and validation

The manifest records format version `1`, the application version and build ID,
the SQLite `user_version` read from the archived snapshot, a schema fingerprint,
and the UTC creation time. Its table, index, view, and trigger metadata is read
from that same snapshot; it contains object names and definition hashes, not
database rows. The fingerprint verifies the archived structure. The normal
SQLite layout check also requires the current application schema.

The required versions are listed under [Compatibility](#compatibility).

Missing, invalid, duplicate, inconsistent, or unsupported manifest metadata is
rejected. The application database `data/sqlite/justup.db` is required.

### Confidentiality

!!! warning "Backups are signed, not encrypted"
    The HMAC only proves integrity and origin. The archive holds user data, hashed
    passwords, encrypted settings, measurements, and reports in readable form.
    Restrict access to it, and encrypt it (for example with `age`, GPG, or an
    encrypted volume) before storing it outside the server. The server writes its
    temporary archive with mode `0600` and deletes it after the download.

### Separate signing keys

If you set `JUSTUP_BACKUP_HMAC_SECRET`, new backups use its first key and all
listed keys verify signatures. Keep an earlier signing key while its backups
are needed. This changes backup signing only, not encryption or session hashes.

## Restore

1. Upload the archive and enter the admin password.
2. justUp! verifies the signature, then the archive paths and the manifest, and compares the
   versions (see below) before it extracts anything.
3. It extracts into a staging directory and checks the archived application SQLite
   snapshots: the schema must match the manifest, `sqlite/justup.db` must contain
   no foreign triggers or views, and each database in `sqlite/` must pass the integrity check.
4. The staged application database must pass `integrity_check` and `foreign_key_check`, match schema version 2,
   and leave no `-wal`/`-shm` file behind.
5. It enters maintenance mode: new checks, jobs, and backups stop, and running work
   gets up to 30 s to finish, followed by up to 30 s for active database users.
   New database connections are refused.
6. It swaps in the restored data.

A backup that fails step 2 to 4 is rejected with HTTP 400 and nothing is changed: the live data
stays in place, no restart is triggered, and the message names the cause. A busy
system returns HTTP 503 with `Retry-After`. If the swap fails and rollback succeeds,
operation resumes. If rollback fails, maintenance remains active and the response
names the retained rollback directory; manual recovery is required.

After a successful restore, the instance stays in maintenance mode and sends
itself `SIGTERM` after the response. A process manager must restart it; without
one, start it manually. Restore never migrates the data.

Set the proxy timeout so that the upload and the restore fit.

### Compatibility

The application version and database schema must both match exactly.

| Backup release | Backup schema | Result |
|---|---|---|
| exactly the installed version | 2 (current), matching layout | Restored |
| any different version | any | Rejected without changing live data |
| any | any other schema version or differing layout | Rejected without changing live data |

A development build (`dev`) requires an identical, verifiable build ID. Archives
without the supported versioned manifest are rejected.

### Limits

- A backup whose database has foreign key violations, or contains views or triggers other than
  the exact user/recipient triggers of the schema, is rejected. A database that already violates its own constraints
  cannot be restored.
- Measurements are restored as archived with their target IDs.

## Storage and purge

Admins can purge alerts and measurements and reset a single target. See
[Storage & retention](../configuration/storage.md).
