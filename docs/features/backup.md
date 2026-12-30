# Backup & restore

Download a backup or restore your installation under **Settings > Backup**. You need an
administrator account and, for a restore, your administrator password.

## Backup

1. Open **Settings > Backup**.
2. Choose **Backup content**:
   - **Backup Settings only**: configuration, users, targets, alerts and notifications (no metrics or PDF reports).
   - **Backup Settings + Metrics last 7 Days**: configuration plus measurement history from the last 7 days (no PDF reports).
   - **Backup Everything** (default): configuration, complete measurement history and generated PDF reports.
3. Enter a **Backup password** of at least 12 characters and confirm it.
4. Select **Download Backup** and wait for the download to finish.
5. Store the encrypted `.jupbackup` file in an access-protected location and save its password separately.

Monitoring continues while the backup is created. Each included database is copied consistently,
but the databases are not all captured at exactly the same instant.

!!! warning "Keep your backup password safe"
    The password is not stored and cannot be recovered. Changing or resetting your administrator
    password does not change the password needed for an existing backup.

### Confidentiality

Backups use password-based authenticated encryption. It protects their contents and detects
modification. A separate signing secret is not needed, and the filename does not carry a signature.
Keep the file and password protected; anyone with both can read the backup.

!!! warning "Keep the installation key separately"
    The backup does not contain the installation's `crypto/` directory, Signal account state or
    GeoLite2 databases. Preserve the original [installation key](../configuration/environment.md#encryption-key)
    separately. It is needed to decrypt the credentials already stored inside the backup.
    The backup password protects the archive, not the installation's stored-secret key.

### Format and validation

Use the downloaded archive unchanged. justUp! checks its encryption, contents, application version
and database compatibility before replacing live data. An archive that fails these checks is rejected.
See [Compatibility](#compatibility) before choosing a backup to restore.

## Restore

!!! danger "Restoring replaces current data"
    Save a fresh backup first. The selected archive replaces its corresponding settings,
    measurement history and reports. Choose a maintenance window and keep the installation key safe.

1. Check that the installed version matches the backup's version.
2. Open **Settings > Backup** and select **Restore Backup**.
3. Choose the encrypted `.jupbackup` file.
4. Enter its **Backup password** and your **Current administrator password** to confirm replacement.
5. Wait for validation and restoration. The application pauses background work while replacing data.
6. After the application restarts, reopen it, sign in and check your targets and history.

Only data contained in the archive is replaced: restoring a **Backup Settings only** file keeps the
metrics and PDF report files already on the server.

The supplied container configuration restarts the application after a successful restore.
For an installation without automatic restart, ask the instance administrator to start it again.
If an upload times out, check the [reverse proxy](../configuration/reverse-proxy.md) upload and timeout limits.

### Compatibility

| Backup | Result |
| --- | --- |
| Same application version and current supported database structure | Can be restored after validation. |
| Different application version or unsupported database structure | Rejected without replacing live data. |
| Wrong backup password, modified or damaged encrypted file | Rejected before live data is changed. |
| Older unencrypted `.tar.bz2` backup | Not supported by this restore flow. |

A development-build backup also needs a matching, verifiable build identity. Restore does not
convert older data formats. Signal linking and geolocation databases are not restored by this archive.
Renaming an encrypted file does not change its integrity; retain the `.jupbackup` extension so the
file chooser can select it. If stored credentials cannot be decrypted with the installation key,
the restore is rejected before replacement.

### Limits

If another restore is running, wait and try again. A validation failure leaves live data unchanged.
If replacement fails, justUp! attempts to restore the original data. When that recovery also fails,
the instance stays in maintenance mode and reports the retained recovery directory. Stop retrying
and ask the instance administrator to recover it from the saved data.

## Storage and purge

To delete history without restoring a backup, see [Storage & retention](../configuration/storage.md).
