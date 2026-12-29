# Environment Variables

Environment variables hold bootstrap values. Everything else is a runtime
setting in the web UI; see [Settings](settings.md). Changing a variable needs a
container restart.

## Encryption key

justUp! creates an installation key in `crypto/encryption-key` on first start
and records its identity in `crypto/key-state.db`. These paths are relative
to `JUSTUP_DATA_DIR`. The key encrypts stored secrets and derives separate keys
for session-token hashes, form proofs and backup signatures.

Keep the entire `crypto/` directory private and with the installation's data:
the directory must be service-owned with mode `0700`, and its key and identity
files with mode `0600`. Startup refuses a missing, changed, unsafe or inaccessible
key for an existing installation. Do not delete or replace it to fix a startup
error. `SECRET_KEY` and `SECRET_KEYS` are not configuration options.

Application backups exclude `crypto/`. Preserve it separately; a restore requires
the same installation key. See [Backup & restore](../features/backup.md).

## Backup key

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `JUSTUP_BACKUP_HMAC_SECRET` | no | derived from the installation key | Dedicated backup signing key; `NEW,OLD` for rotation |

`JUSTUP_BACKUP_HMAC_SECRET` entries need at least 32 characters with at least 8
distinct characters (for example `openssl rand -hex 32`). Weak, empty, or duplicate
entries make backup and restore fail with a configuration error. New backups are
signed with the first entry; all entries verify. Keep an old entry until no backup
signed with it is needed. See [Backup & restore](../features/backup.md).
To use this override with Docker, pass it explicitly to the container; the supplied
Compose file does not forward it. A separate signing key does not replace the
installation key needed to decrypt stored secrets.

## Server and network

| Variable | Default | Purpose |
| --- | --- | --- |
| `JUSTUP_HOST` | `0.0.0.0` | Bind address in the container |
| `JUSTUP_PORT` | `8000` | Bind port in the container; non-numeric input falls back with a warning; values outside 1-65535 abort startup |
| `TRUSTED_PROXIES` | empty | Proxy addresses trusted for `X-Forwarded-For`, `X-Real-IP`, and `X-Forwarded-Proto` |
| `LOG_LEVEL` | `INFO` | Log level (`CRITICAL`, `ERROR`, `WARNING`, `INFO`, `DEBUG`); access lines appear only at `DEBUG`. An invalid value falls back to `INFO` with a warning |

The default `0.0.0.0` serves IPv4 only. `JUSTUP_HOST=::` makes the listener IPv6-only. Neither
value serves both address families. See [Docker](../getting-started/docker.md#ipv4-and-ipv6).

justUp! supports exactly one app process per data directory. There is no
`WORKERS` variable.

The supplied Compose file publishes no port. Add `ports: ["8000:8000"]` or use a
reverse proxy; adjust the mapping if you change `JUSTUP_PORT`.

## Data and user mapping

| Variable | Default | Purpose |
| --- | --- | --- |
| `JUSTUP_DATA_DIR` | `/app/data` in the container | Data directory |
| `PUID`, `PGID` | `1000` | Owner of the data directory and the app process |

## signal-cli

| Variable | Default | Purpose |
| --- | --- | --- |
| `SIGNAL_CLI_PATH` | image default | Path to the signal-cli binary |
| `SIGNAL_DATA_DIR` | `/app/data/signal` | signal-cli data directory |
| `JAVA_XMS`, `JAVA_XMX` | `64m`, `256m` | Java heap for signal-cli |

See [Notifications](../features/notifications.md).

## Runtime settings

These are not variables. Admins change them in the UI without a restart:

| Setting | Default |
| --- | --- |
| `purge_enabled` | on |
| `pdf_page_size` | `a4` |
| `pdf_export_enabled` | on |
| `session_max_days` | 1 (1-7) |
| `geoip_auto_update` | on |
| `rate_limit_auth` | `10/minute` |
| `quality_targets` | built-in list (min. 3) |
| `quality_min_score` | 70 (0-100) |
| `quality_rtt_threshold_ms` | 500 (1-10000) |
| `provider_lookup_enabled` | on |
| `online_geo_fallback_enabled` | off until you switch it on; your choice is stored and kept |
| `provider_lookup_cache_ttl_seconds` | 1800 (60-86400) |
| `ip_api_key` (encrypted) | empty |
| `signal_api_sender_number` | empty |
