# Troubleshooting

Start with the visible status and error message. Users can inspect target history and their
notification inbox; administrators can also inspect **Settings > Delivery Queue**. Installation
and storage problems need an instance administrator with access to the container logs.

## The container does not start

??? failure "Persistent encryption key is missing or unsafe"
    Check that the container mounts the original data directory and that its
    `crypto/` directory has the [required ownership and permissions](configuration/environment.md#encryption-key).
    Restore the installation's original key and identity files if they are missing.
    Do not generate a replacement: it cannot decrypt stored secrets, including
    those inside backups. A data directory from 1.0.x has no installation key and
    cannot be used; see [Updating](getting-started/installation.md#updating).

??? failure "Database schema is unsupported"
    The database must be empty or match the current schema. justUp! does not
    convert unsupported databases. Keep the refused data intact. Check that the installed
    version matches the data or backup you intend to use. For a fresh installation, use a
    separate empty data directory. See [Backup compatibility](features/backup.md#compatibility).

??? failure "Entrypoint aborts"
    Check that the configured user and group can write the data directory and that the
    container uses the supplied image. See [Docker](getting-started/docker.md).

??? failure "Measurement storage is rejected"
    justUp! refuses a `tsdb/` directory in the data mount that is group-writable,
    for example after copying data with other permissions. Run `chmod go-w` on
    that directory and restart.

## Wrong client IP in rate limits or audit log

??? question "The proxy IP appears instead of the client IP"
    Set `UPMON_TRUSTED_PROXIES` (Compose passes it on as `TRUSTED_PROXIES`) to the proxy
    address as the container sees it.
    See [Reverse proxy](configuration/reverse-proxy.md).

## Sign-in fails

??? question "Invalid credentials"
    Check your username and password. Reload the sign-in page before retrying if it has been
    open for a long time. Ask an administrator to check whether your account is active.

??? question "Admin password unknown"
    An instance administrator with container access can reset all administrator passwords:

    ```bash
    docker exec -it justup justup-cli reset password admin
    ```

    The command prints new passwords and revokes the affected sessions. Keep the output private.

??? question "Too many failed attempts"
    Failed sign-ins lock out your client IP address with a growing delay (up to one
    hour). The account itself is not locked. Wait it out. See [Authentication](security/authentication.md).

## No notifications

??? question "Email does not arrive"
    Check the SMTP settings and send a test email. The delivery queue retries temporary
    failures for up to 24 hours. Errors that waiting cannot fix are retried 5 times.
    Settings > Delivery Queue shows the log.

??? question "Signal does not send"
    Check that the signal-cli account is registered or linked and send a test
    message. See [Notifications](features/notifications.md).

## Everything shows `unknown`

??? info "The quality gate paused checks"
    Poor connectivity of the justUp! host pauses checks. Check the dashboard
    widget and the probe targets (Settings > Network). See [Quality gate](features/quality-gate.md).

## Ping or traceroute does not work

??? failure "Missing capability"
    `ping` and the Nmap-based traceroute need `cap_net_raw`. Keep `NET_RAW` in the container's
    capabilities. See [Docker](getting-started/docker.md).

## Port scan or UDP check does not work

??? failure "Nmap worker unavailable or permission_denied"
    The scan worker is down, or `NET_RAW` is missing. UDP results that are not clear stay
    `unknown` and are never downtime. See
    [Network monitoring with Nmap](features/network-monitoring.md#troubleshooting).

## Status does not update live

??? question "Live updates are delayed"
    Reload the page and check your connection to the instance. Ask the instance administrator
    to check the proxy's event-stream buffering and timeouts. See
    [Reverse proxy](configuration/reverse-proxy.md).

??? question "Delivery Queue Log looks out of date"
    Queue statistics and recent log entries update live over the event stream while connected.
    If the status line says live updates are interrupted or unavailable, reload the page and ask
    the instance administrator to check the proxy's event-stream buffering and timeouts. Check
    **Status** and **Channel** filters if an expected entry is missing.

??? question "Server offline overlay or redirect to sign-in"
    Check your connection and whether the instance is running. The offline overlay closes
    automatically when connectivity returns. A redirect to sign-in can mean your session
    expired or was revoked, or that your account was deactivated.

## No geo data on the traceroute map

??? info "GeoLite2 database missing"
    Traceroute still works, but hops without another location source stay off the
    map. See [Traceroute & maps](features/traceroute.md).

??? info "ASN missing in the Public outbound IPs card"
    Ask the instance administrator to check the GeoIP ASN database on the About page and its
    download status in the logs. The next application start downloads a missing database.
    See [Public outbound IPs](features/network-monitoring.md#public-outbound-ips).

## A background service keeps crashing

??? question "Service is `degraded`"
    The application restarts crashed services automatically. Repeated failures need an
    instance administrator to inspect the logs and correct the reported cause. Administrators
    receive [background service alerts](features/notifications.md#background-service-alerts)
    and a recovery message when the service runs successfully again.

## Backup cannot be restored

Check the backup password and that you are restoring to the same application version.
Use an encrypted `.jupbackup` file and keep the original installation key. A validation failure does
not replace live data; the error message identifies the problem. If recovery after replacement also
failed, restart the application to retry it, and keep the reported directory. See
[Backup & restore](features/backup.md).

## Backup cannot be created

A failed check means that a database is damaged, and no file is produced. If the message names a
target's metrics, use **Backup Settings only** until they are repaired or
[reset](configuration/storage.md#freeing-storage). For scheduled backups, keep free space in
`data/backup/` of three times the size of the database (plus, with metrics, of the metrics files), at
least 100 MiB. Administrators receive a single inbox notification for failed runs until a scheduled
backup succeeds again; the container log has the details.

## Gathering logs

An instance administrator can read container logs with:

```bash
docker logs justup
```

Before sharing logs, remove passwords, tokens, account numbers and private target information.
Include the visible error, affected action and approximate time so the administrator can find the incident.
