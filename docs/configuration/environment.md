# Environment Variables

Environment variables configure container startup. Change monitoring, email,
Signal and display options in [Settings](settings.md).

For Docker Compose, `.env` supplies values for substitution into the Compose
file; it does not automatically pass every variable into the container. The
supplied stack reads `JUSTUP_IMAGE` and `UPMON_TRUSTED_PROXIES`, but sets
`PUID`, `PGID` and `LOG_LEVEL` directly under `services.justup.environment`.
To change another option, add or edit it there. Recreate the container with
`docker compose --env-file .env -f docker/docker-compose.yml up -d` to apply
environment changes; a plain restart keeps the old container environment.

## Encryption key

justUp! creates its encryption key on first start. It protects stored credentials
and belongs to the installation's persistent data. No environment secret is needed
for first-time setup.

Keep the entire `crypto/` directory within the data mount. It must be owned by
the service user with mode `0700`; its key and identity files need mode `0600`.
The application prepares these files automatically. If an existing installation
reports a missing, changed or inaccessible key, check the mount and permissions.
Do not delete or replace the key to fix startup.

Application backups exclude `crypto/`. Preserve it separately; a restore requires
the same installation key. See [Backup & restore](../features/backup.md).

## Backup key

`JUSTUP_BACKUP_HMAC_SECRET` is an optional dedicated backup signing secret.
Leave it unset to use the installation key for signing. It does not encrypt
backups or replace the key needed to decrypt stored credentials.

If you use this override, pass it explicitly into the container and preserve it
securely. Generate a random value with `openssl rand -hex 32`. Each value must
have at least 32 characters and eight distinct characters.

For rotation, use a comma-separated list with the new secret first and earlier
secrets after it. The first signs new backups; all can verify existing backups.
Empty entries, duplicate entries and weak values cause backup or restore errors.
Keep each earlier secret as long as you retain backups signed with it. See
[Backup & restore](../features/backup.md).

## Server and network

| Container variable | Default | Meaning |
| --- | --- | --- |
| `JUSTUP_HOST` | `0.0.0.0` | Bind address in the container |
| `JUSTUP_PORT` | `8000` | Listening port, 1–65535. Non-numeric input falls back to 8000 with a warning; out-of-range numbers stop startup. |
| `TRUSTED_PROXIES` | empty | Comma-separated proxy IP addresses or CIDR networks. See [Reverse proxy](reverse-proxy.md#trusted-proxies). |
| `LOG_LEVEL` | `INFO` | `CRITICAL`, `ERROR`, `WARNING`, `INFO` or `DEBUG`. Invalid values fall back to `INFO` with a warning. Request access lines require `DEBUG`. |

The default bind address accepts IPv4 connections within the container. Use `::`
for an IPv6 listener and verify the container network, port mapping and health
check for that deployment. See [Docker](../getting-started/docker.md#ipv4-and-ipv6).

Run only one justUp! instance per data directory.

The supplied Compose file publishes no port. Add
`ports: ["127.0.0.1:8000:8000"]` for access from the Docker host, or use a
reverse proxy; adjust the mapping if you change `JUSTUP_PORT`.

## Data and user mapping

| Container variable | Default | Meaning |
| --- | --- | --- |
| `JUSTUP_DATA_DIR` | `/app/data` | Application data directory. Keep this image default and mount your storage there. |
| `PUID`, `PGID` | `1000` | Numeric user and group IDs for the service and data ownership. Zero and the reserved Nmap worker ID `10001` are rejected. |

Choose IDs that can write to your dedicated data mount. If you change them,
update the PDF temporary filesystem's `uid` and `gid` in Compose too. Startup may
change ownership recursively within the data mount when its owner differs.

## signal-cli

| Container variable | Image default | Meaning |
| --- | --- | --- |
| `SIGNAL_CLI_PATH` | `/usr/local/bin/signal-cli` | Signal executable. Keep the bundled default for the published image. |
| `SIGNAL_DATA_DIR` | `/app/data/signal` | signal-cli data directory |
| `JAVA_XMS`, `JAVA_XMX` | `64m`, `256m` | Java heap for signal-cli |

See [Notifications](../features/notifications.md).

## Runtime settings

Administrators change these in the interface, not through environment variables.
See [Settings](settings.md) for the available controls and
[Authentication](../security/authentication.md#session) for session behavior.
