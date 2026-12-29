# Quick Start

Run justUp! as a container in a few minutes. Details: [Installation](installation.md)
and [Docker](docker.md).

## Prerequisites

- Docker with the Compose plugin
- Outbound network access to the hosts you want to monitor

## 1. Get the repository

```bash
git clone https://github.com/Gill-Bates/justup.git
cd justup
cp .env.example .env
```

## 2. Start

The supplied Compose file publishes no port. Add this under `services.justup` in
`docker/docker-compose.yml`:

```yaml
ports:
  - "8000:8000"
```

```bash
docker compose --env-file .env -f docker/docker-compose.yml up -d
```

justUp! creates its encryption key on first start in the persistent data directory.
Keep that directory private and mounted across restarts; see
[Encryption key](../configuration/environment.md#encryption-key).

## 3. Sign in

Open `http://localhost:8000` and sign in as `admin`. The one-time password is
printed to the container output until you change it:

```bash
docker logs justup
```

justUp! forces a password change at first sign-in. Until then, browser pages
redirect to `/ui/change-password` and API calls answer HTTP 428 (`Password change required`).

Next: [First steps](first-steps.md).
