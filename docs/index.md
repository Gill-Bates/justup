---
hide:
  - navigation
---
# justUp! { .hero-title }

<div class="hero" markdown>

<img class="justup-docs-logo" src="assets/justup-logo.svg" width="320" alt="justUp! Logo">

<p class="hero__tagline">Uptime monitoring – done right!</p>

[Get started](getting-started/quick-start.md){ .md-button .md-button--primary }
[View on GitHub](https://github.com/Gill-Bates/justup){ .md-button }

<p>
  <a href="https://hub.docker.com/r/giiibates/justup"><img src="https://img.shields.io/docker/pulls/giiibates/justup?logo=docker&logoColor=white" alt="Docker Pulls"></a>
  <a href="https://hub.docker.com/r/giiibates/justup"><img src="https://img.shields.io/badge/Platform-linux%2Famd64%20%7C%20linux%2Farm64-lightgrey?logo=linux&logoColor=white" alt="Platform"></a>
  <a href="https://github.com/Gill-Bates/justup"><img src="https://img.shields.io/badge/License-MPL%202.0-green.svg" alt="License"></a>
</p>

</div>

## What is justUp!?

justUp! is a self-hosted uptime monitor for small teams. It checks hosts with
ping, HTTP(S), TCP, UDP, and certificate checks, alerts by email and Signal, and
creates PDF reports. It runs as a single container with an embedded SQLite
database. No external database or agent is needed.

## Features

<div class="grid cards" markdown>

-   **Monitoring & checks**

    Setup wizard, check types, dashboard.

    [Monitoring & checks](features/monitoring.md)

-   **Alerts**

    DOWN, recovery, and certificate alerts.

    [Alerts](features/alerts.md)

-   **Notifications**

    Email, Signal, and the in-app inbox.

    [Notifications](features/notifications.md)

-   **PDF reports**

    Availability, SLA, TLS summary, route.

    [PDF reports](features/reports.md)

-   **Traceroute & maps**

    Route timeline and map.

    [Traceroute & maps](features/traceroute.md)

-   **Quality gate**

    No false alerts when your own network fails.

    [Quality gate](features/quality-gate.md)

-   **Users & roles**

    Viewer, alert handler, admin.

    [Users & roles](features/users.md)

-   **Backup & restore**

    Signed archive.

    [Backup & restore](features/backup.md)

</div>

## Quick start

```bash
git clone https://github.com/Gill-Bates/justup.git
cd justup
cp .env.example .env
# Set SECRET_KEY in .env (see Quick start).
docker compose --env-file .env -f docker/docker-compose.yml up -d
```

!!! warning "SECRET_KEY is required"
    justUp! does not start without `SECRET_KEY`.

The supplied Compose file publishes no port. Add `ports: ["8000:8000"]` under
`services.justup`, open `http://localhost:8000`, and sign in as `admin`. The
initial password is in `docker logs justup`; you must change it at first sign-in.

[Installation](getting-started/installation.md){ .md-button .md-button--primary }
[Quick start](getting-started/quick-start.md){ .md-button }

## Links

[GitHub](https://github.com/Gill-Bates/justup){ .md-button }
[Docker Hub](https://hub.docker.com/r/giiibates/justup){ .md-button }
[Report a bug](https://github.com/Gill-Bates/justup/issues){ .md-button }

justUp! is released under the Mozilla Public License 2.0 (see the `LICENSE` file in the [repository](https://github.com/Gill-Bates/justup)).
