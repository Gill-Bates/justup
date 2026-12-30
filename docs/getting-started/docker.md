# Docker

Operate the supplied Compose installation without losing its data or exposing
the HTTP listener unintentionally. For initial sign-in, use [Quick start](quick-start.md).

## Image

The published image is `giiibates/justup` on
[Docker Hub](https://hub.docker.com/r/giiibates/justup). Check the selected tag's
supported architecture before deploying. The supplied stack uses `latest` unless
you set `JUSTUP_IMAGE` to a published tag or digest in `.env`.

## Docker Compose

Run these commands from the repository directory with `.env` present:

```bash
docker compose --env-file .env -f docker/docker-compose.yml up -d
docker compose --env-file .env -f docker/docker-compose.yml ps
```

The supplied file has these operational defaults:

- The container is named `justup` and restarts unless you stop it.
- `./data:/app/data` stores data in a `data/` directory next to the Compose file
  (`docker/data/` in the repository). If your stack still mounts `./`, stop it and move
  only the justUp! data into `data/` before switching the mount.
- `PUID` and `PGID` default to `1000`; set them in `.env` to change them.
- PDF reports use a 256 MiB temporary filesystem and are lost when the container
  is stopped or replaced. Download reports you need to keep.
- No port is published. For host-local access, add
  `ports: ["127.0.0.1:8000:8000"]` under `services.justup`. For remote access,
  connect an [HTTPS reverse proxy](../configuration/reverse-proxy.md).
- Container logs rotate at 50 MB with five files retained.

To choose a different data location, change only the source of the `/app/data`
mount before the first start. When moving an existing instance, stop it and move
the whole data directory, including its
[encryption key](../configuration/environment.md#encryption-key). An empty or
mistyped mount looks like a new installation. Never run two instances on one mount.

!!! warning "Behind a reverse proxy, set TRUSTED_PROXIES"
    Set `UPMON_TRUSTED_PROXIES` (the Compose file passes it on as `TRUSTED_PROXIES`)
    to the proxy address as the container sees it. Without it, the login rate limit and audit log record the proxy IP for every
    client. See [Reverse proxy](../configuration/reverse-proxy.md).

## Shutdown

Stop the Compose service normally:

```bash
docker compose --env-file .env -f docker/docker-compose.yml stop
```

The stack allows 60 seconds for shutdown. Avoid force-killing the container during
backup, restore or other data operations. Updating the image does not require
deleting the data directory.

## Ping and traceroute

Keep the supplied `NET_RAW` capability for ping and traceroute. Because the stack
sets `no-new-privileges`, the `ping` file capability has no effect: ping uses
unprivileged ICMP sockets, which the kernel setting `net.ipv4.ping_group_range`
must allow for `PGID`. Docker Engine normally allows all groups. If it does not on
your host, add `sysctls: ["net.ipv4.ping_group_range=0 2147483647"]` under
`services.justup`. If these checks
fail while HTTP works, check the container's network permissions and outbound
filtering. Remote routers may also ignore probes.

## UDP checks and port discovery {#udp-scans-and-the-nmap-worker}

Nmap is included for UDP checks and port discovery. Only administrators can start
port scans. Scan only hosts you are authorized to test; see
[Network monitoring](../features/network-monitoring.md#security-and-operations).

## Container hardening

The supplied stack drops unnecessary capabilities and enables
`no-new-privileges`. Keep these controls; do not add privileged mode or mount the
Docker socket to fix a monitoring problem. Startup prepares the data mount, then
the application runs as the non-root user selected by `PUID` and `PGID`.

The health check calls `/healthz`. A healthy container does not prove that every
target or notification channel works. Check those in the interface. Docker does
not automatically restart a container solely because its health status is unhealthy.

## signal-cli

The image includes the software needed for Signal notifications. Configure the
account in **Settings > Signal**. Memory options are listed under
[Environment variables](../configuration/environment.md#signal-cli); account
setup belongs to [Notifications](../features/notifications.md).

## Logs

```bash
docker logs -f justup
```

Request access lines appear only at `LOG_LEVEL=DEBUG`. The initial admin password
is printed to container output until changed, so restrict access to the logs.
Use [Installation > Updating](installation.md#updating) for image updates.

## IPv4 and IPv6

Incoming connections depend on the [bind address](../configuration/environment.md#server-and-network),
published ports and proxy network. Outgoing checks need a working route for the
target's address family. The supplied Compose network does not enable IPv6;
an IPv6 target may fail even when IPv4 checks work.

The Docker bridge address is not necessarily the address remote services see.
Check **Settings > Network > Public outbound IPs** before configuring an external
allowlist. See [Public outbound IPs](../features/network-monitoring.md#public-outbound-ips).
