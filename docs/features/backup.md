# Backup & restore

Download a backup or restore your installation under **Settings > Backup**. You need an
administrator account and, for a restore, your administrator password.

## Backup

1. Open **Settings > Backup**.
2. Choose **Backup content**:
   - **Backup Settings only**: configuration, users, targets, alerts and notifications (no metrics or PDF reports).
   - **Backup Settings + Metrics last 7 Days**: configuration plus measurement history from the last 7 days (no PDF reports).
   - **Backup Everything** (default): configuration, complete measurement history and generated PDF reports.
3. Select **Download Backup** and wait for the download to finish.
4. Store the archive in an access-protected location without changing its filename.

Monitoring continues while the backup is created. Each included database is copied consistently,
but the databases are not all captured at exactly the same instant.

!!! warning "Do not rename the backup file"
    The name `justup_backup_<date>_<time>_<signature>.tar.bz2` contains the signature used
    during restoration. Renaming the file or modifying its contents prevents verification.

### Confidentiality

!!! warning "Backups are signed, not encrypted"
    A signature detects changes; it does not hide the archive's contents. Backups contain
    sensitive account and monitoring data. Restrict access and encrypt them before external storage.

!!! warning "Keep the installation key separately"
    The backup does not contain the installation's `crypto/` directory, Signal account state or
    GeoLite2 databases. Preserve the original [installation key](../configuration/environment.md#encryption-key)
    separately. It is needed to decrypt stored secrets and, by default, verify backups.

### Format and validation

Use the downloaded archive unchanged. justUp! checks its signature, contents, application version
and database compatibility before replacing live data. An archive that fails these checks is rejected.
See [Compatibility](#compatibility) before choosing a backup to restore.

### Separate signing keys

Instances using a separate backup signing key must retain that key for their saved backups.
Changing the signing key does not replace the installation key needed for encrypted settings.
See [Environment variables](../configuration/environment.md) for administrator configuration.

## Restore

!!! danger "Restoring replaces current data"
    Save a fresh backup first. The selected archive replaces its corresponding settings,
    measurement history and reports. Choose a maintenance window and keep the installation key safe.

1. Check that the installed version matches the backup's version.
2. Open **Settings > Backup** and select **Restore Backup**.
3. Choose the original `.tar.bz2` archive.
4. Review the confirmation and enter your administrator password.
5. Wait for validation and restoration. The application pauses background work while replacing data.
6. After the application restarts, reopen it, sign in and check your targets and history.

The supplied container configuration restarts the application after a successful restore.
For an installation without automatic restart, ask the instance administrator to start it again.
If an upload times out, check the [reverse proxy](../configuration/reverse-proxy.md) upload and timeout limits.

### Compatibility

| Backup | Result |
| --- | --- |
| Same application version and current supported database structure | Can be restored after validation. |
| Different application version or unsupported database structure | Rejected without replacing live data. |
| Damaged archive, changed filename or invalid signature | Rejected. |

A development-build backup also needs a matching, verifiable build identity. Restore does not
convert older data formats. Signal linking and geolocation databases are not restored by this archive.

### Limits

If another restore is running, wait and try again. A validation failure leaves live data unchanged.
If replacement fails, justUp! attempts to restore the original data. When that recovery also fails,
the instance stays in maintenance mode and reports the retained recovery directory. Stop retrying
and ask the instance administrator to recover it from the saved data.

## Storage and purge

To delete history without restoring a backup, see [Storage & retention](../configuration/storage.md).
