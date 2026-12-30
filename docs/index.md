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

Use justUp! to monitor websites, hosts and network services, investigate outages and notify your
team by email or Signal. This handbook covers everyday use and instance administration.

If your instance is already installed, start with [First steps](getting-started/first-steps.md).
To set up a new instance, follow [Quick start](getting-started/quick-start.md).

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

    Pause checks when the monitoring host's connectivity is poor.

    [Quality gate](features/quality-gate.md)

-   **Users & roles**

    Viewer, alert handler, admin.

    [Users & roles](features/users.md)

-   **Backup & restore**

    Download an encrypted backup and restore your installation.

    [Backup & restore](features/backup.md)

</div>

## Common tasks

- [Create and configure a target](features/monitoring.md).
- [Set up notification recipients and channels](features/notifications.md).
- [Manage users and permissions](features/users.md).
- [Change instance settings](configuration/settings.md).
- [Download a backup before deleting history](features/backup.md).
- [Investigate a failed check or delivery](troubleshooting.md).

## Links

[GitHub](https://github.com/Gill-Bates/justup){ .md-button }
[Docker Hub](https://hub.docker.com/r/giiibates/justup){ .md-button }
[Report a bug](https://github.com/Gill-Bates/justup/issues){ .md-button }

justUp! is released under the Mozilla Public License 2.0 (see the `LICENSE` file in the [repository](https://github.com/Gill-Bates/justup)).
