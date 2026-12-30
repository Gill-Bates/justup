# Backup & restore

Download a backup or restore your installation under **Settings > Backup**. You need an
administrator account and, for a restore, your administrator password.

## Backup

1. Open **Settings > Backup**.
2. Choose **Backup content**:
   - **Backup Settings only** (default): configuration, users, targets, alerts and notifications.
   - **Backup Settings + Metrics last 7 Days**: the same plus measurement history from the last 7 days.

   A backup never contains older history or PDF reports.
3. Enter a **Backup password** of at least 12 characters and confirm it.
4. Select **Download Backup** and wait for the download to finish.
5. Store the encrypted `.jupbackup` file in an access-protected location and save its password separately.

A manual backup and a restore need free space in the data directory (a backup about three times the size
of the included database files, at least 100 MiB) and are refused otherwise.

Monitoring continues while the backup is created. Each included database is copied consistently,
but the databases are not all captured at exactly the same instant.

The copy is checked, cleaned up, compressed, signed and encrypted. Your running installation is not
changed. The copy omits what must not return with a restore: login sessions and login lockouts,
scheduler locks, notifications that are not yet delivered, and unfinished PDF report jobs.

A damaged database produces no backup. If a target's metrics are damaged, the message names the
target; **Backup Settings only** still works.

!!! warning "Keep your backup password safe"
    The password is not stored and cannot be recovered. Changing or resetting your administrator
    password does not change the password needed for an existing backup.

### Confidentiality

Backups use password-based authenticated encryption and are signed with a key derived from the
installation key. You can rename the file. Keep the file and password protected; anyone with both
can read the backup.

!!! warning "Keep the installation key separately"
    The backup does not contain the installation's `crypto/` directory, Signal account state or
    GeoLite2 databases. Preserve the original [installation key](../configuration/environment.md#encryption-key)
    separately. A restore needs it to verify the signature and to decrypt the credentials stored inside
    the backup.

### Format and validation

Use the downloaded archive unchanged. justUp! checks its encryption, signature, contents, application
version and database compatibility before replacing live data. An archive that fails is rejected.
See [Compatibility](#compatibility) before choosing a backup to restore.

### Scheduled backups

Under **Settings > Backup**, you can enable **Daily Backups (03:00 UTC)** (off by default). Choose
**Backup content** (**Backup Settings only** or **Backup Settings + Metrics last 7 Days**) and a
**Retention period** (`1`, `7`, `14`, `21`, or `30` days; default `30`).

Scheduled backups are encrypted with a key derived from the installation key and written to
`data/backup/` on the same host. They are never included in backups and survive a restore.
After each successful scheduled backup (and when lowering the retention period), expired files
are removed while always keeping the newest good backup.

- A scheduled backup needs free space for its work copies: three times the size of the database (plus,
  with metrics, of all target metrics files), and at least 100 MiB. Otherwise it does not start.
- Every failed run, for whatever reason, adds an inbox notification for administrators, once until a
  scheduled backup succeeds again.
- Monitoring continues while a scheduled backup runs. Files that an interrupted backup left in
  `data/backup/` are removed at the next start and before each scheduled run.
- Manual backups and restores also work on disk, in the private directory `data/.work/`, not in the
  system temporary directory, which is often a RAM-backed `/tmp` (tmpfs) with little space. The
  directory is removed after each operation (also when the download is interrupted) and, after a
  killed process, at the next start. It needs the same free space as a scheduled backup, otherwise the
  request is refused with HTTP 507. The storage statistics do not count it.
- **Last backup** in the scheduled card is the newest stored scheduled backup; manual downloads do not
  change it. The **Stored Backups** list shows date, content and size.
- You can restore or delete stored backups directly from the **Stored Backups** list (restoring
  requires your current administrator password; host backups are not offered for download).

!!! warning "Scheduled backups stay on the same host"
    Host-local backups in `data/backup/` do not protect against loss of the server or disk. Copy
    manual backups and the `crypto/` installation key to a separate, secure location.

## Restore

!!! danger "Restoring replaces current data"
    Save a fresh backup first. The restore replaces settings, users, targets and alerts, and in some
    cases measurement history. Choose a maintenance window and keep the installation key safe.

1. Check that the installed version matches the backup's version.
2. Open **Settings > Backup** and select **Restore Backup**.
3. Choose the encrypted `.jupbackup` file.
4. Enter its **Backup password** and your **Current administrator password** to confirm replacement.
5. Wait for validation and restoration. The application pauses background work while replacing data.
6. After the application restarts, reopen it, sign in and check your targets and history.

### Metrics

Existing metrics win. For each target in the backup:

| Metrics on the server | Result |
| --- | --- |
| Belong to this target and contain data from the 7 days before the backup was created | Kept unchanged, including older history. |
| Missing, unreadable, or without data in those 7 days | Replaced with the backup's metrics (if it has samples; newer samples are lost). A replaced readable file is moved to `data/tsdb-retired/`. If the backup also has no samples, the live file stays unchanged. |
| Belong to a different target with the same number | Moved to `data/tsdb-retired/`, then replaced with the backup's metrics if it has any. |

Measurements are never merged. A **Backup Settings only** file replaces no metrics. If the current
database cannot be read, ownership cannot be established and existing metrics files are moved to
`data/tsdb-retired/`. PDF report files stay on the server. The result message states how many targets
kept their metrics and how many were filled from the backup.

If the application stops during a restore, the next start puts the previous data back. Run the
restore again.

The supplied container configuration restarts the application after a successful restore.
For an installation without automatic restart, ask the instance administrator to start it again.
If an upload times out, check the [reverse proxy](../configuration/reverse-proxy.md) upload and timeout limits.

### Compatibility

| Backup | Result |
| --- | --- |
| Same application version and current supported database structure | Can be restored after validation. |
| Different application version or unsupported database structure | Rejected without replacing live data. |
| Wrong backup password, modified or damaged encrypted file | Rejected before live data is changed. |
| Different installation key or invalid signature | Rejected before live data is changed. |
| Unencrypted `.tar.bz2` file | Rejected before live data is changed. |

A development-build backup also needs a matching, verifiable build identity. Restore does not
convert older data formats. Signal linking and geolocation databases are not restored by this archive.
Renaming an encrypted file does not change its integrity; retain the `.jupbackup` extension so the
file chooser can select it. If stored credentials cannot be decrypted with the installation key,
the restore is rejected before replacement.

### Limits

If another restore is running, wait and try again. A validation failure leaves live data unchanged.
If replacement fails, justUp! attempts to restore the original data. When that recovery also fails,
the instance stays in maintenance mode and reports the retained recovery directory. Restart the
application to retry the recovery. It does not start while the recovery fails; keep that directory.

## Storage and purge

To delete history without restoring a backup, see [Storage & retention](../configuration/storage.md).
