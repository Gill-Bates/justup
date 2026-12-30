# Quick Start

Start justUp! with Docker Compose, sign in, and prepare your first monitor.

## Prerequisites

- Docker with the Compose plugin, and Git
- Outbound network access to the hosts you want to monitor
- A private, writable location for persistent data

## 1. Get the repository

```bash
git clone https://github.com/Gill-Bates/justup.git
cd justup
touch .env  # optional settings such as PUID, PGID or JUSTUP_IMAGE
```

## 2. Start

The supplied Compose file publishes no port. For access from the Docker host,
add this under `services.justup` in `docker/docker-compose.yml`:

```yaml
ports:
  - "127.0.0.1:8000:8000"
```

```bash
docker compose --env-file .env -f docker/docker-compose.yml up -d
```

The supplied data mount uses the repository's `docker/data/` directory. Keep it across
updates and restarts; see [Docker Compose](docker.md#docker-compose) before choosing
a different location. Do not run two instances against the same data directory.

For access from other computers, configure an [HTTPS reverse proxy](../configuration/reverse-proxy.md)
rather than exposing this HTTP port publicly.

## 3. Sign in

Open `http://localhost:8000` and sign in as `admin`. The one-time password is
printed to the container output:

```bash
docker logs justup
```

Complete the required password change, then sign in again with your new password.
You should now see the monitoring interface. If the page does not open, check the
container state and startup output:

```bash
docker compose --env-file .env -f docker/docker-compose.yml ps
docker logs --tail 100 justup
```

Restrict access to the logs: the initial password remains in earlier output.

Next: [Create a target and verify monitoring](first-steps.md).
