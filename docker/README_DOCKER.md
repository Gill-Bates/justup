# justUp!

**Self-hosted uptime monitoring with network diagnostics built in.**
Fewer false alarms. Clearer diagnostics. Reports you can share. All in one container.

[![Docker Pulls](https://img.shields.io/docker/pulls/giiibates/justup?logo=docker&logoColor=white)](https://hub.docker.com/r/giiibates/justup)
![Platforms](https://img.shields.io/badge/Platform-linux%2Famd64%20%7C%20linux%2Farm64-lightgrey?logo=linux&logoColor=white)

justUp! brings availability monitoring, network diagnostics, and PDF reporting
together. Check hosts over ping, HTTP(S), TCP, and UDP, discover open ports with Nmap, and track certificate expiry.
When something goes wrong, inspect the network route and share the findings
without switching tools.

Application state and measurement history stay local. No agents to install on
monitored hosts, no separate Grafana instance, and no external database to maintain.

## Screenshots

![Dashboard with target counts, monitor quality, delivery queue, alerts and the 24-hour downtime overview](https://raw.githubusercontent.com/Gill-Bates/justup/main/.github/img/screenshot_01.png)

![Target view with uptime, certificate expiry, response time chart, HTTP status codes and availability](https://raw.githubusercontent.com/Gill-Bates/justup/main/.github/img/screenshot_02.png)

![Network diagnostics with traceroute hops, hop table and route map](https://raw.githubusercontent.com/Gill-Bates/justup/main/.github/img/screenshot_03.png)

![SMTP settings with email template editor and alert preview](https://raw.githubusercontent.com/Gill-Bates/justup/main/.github/img/screenshot_04.png)

## Why justUp!

| Why it matters | What you get |
| --- | --- |
| 🛡️ Fewer false alarms | Monitor Quality checks justUp!'s own connectivity. When it is poor, due checks pause and affected targets show `unknown` rather than triggering misleading DOWN alerts. Checks resume when connectivity recovers. |
| 🧭 Diagnose beyond up or down | Run traceroute on demand, inspect hop details, and explore the route on a map without leaving the target view. |
| 📄 Reports ready to share | Generate print-ready PDFs per target with availability, SLA attainment, performance, TLS results, and network route details. |
| 📡 One container, no monitoring stack | Guided setup, checks, dashboard, and alerting together. SQLite and the built-in time-series database keep state and measurements local. |
| 📈 History beyond the latest check | Explore measurement charts and long-term rollups without running a separate metrics database. |
| 🔔 Alerts that keep trying | Receive email and Signal alerts, with queued delivery and retries when delivery fails. |
| 💾 Encrypted backups | Download signed, password-encrypted backups of the settings, optionally with the last 7 days of metrics, or schedule daily backups on the host. |

## Getting started

Requires Docker.

> **No upgrade from 1.0.x:** justUp! 1.1.0 does not start on a 1.0.x data directory and cannot restore its
> backups. Start it with a new, empty volume and set up the instance again.

Start justUp!:

```bash
docker run -d \
  --name justup \
  --init \
  --restart unless-stopped \
  --stop-timeout 60 \
  -p 127.0.0.1:8000:8000 \
  -v justup-data:/app/data \
  giiibates/justup:latest
```

Open <http://127.0.0.1:8000>, then get the initial `admin` password with
`docker logs justup`. The first sign-in requires a password change.

justUp! creates its encryption key in the data volume on first start. Keep that
volume when recreating the container and preserve its `crypto/` directory
separately from backups, so stored secrets remain readable.

See the [justUp! documentation](https://gill-bates.github.io/justup/) for
Compose, reverse proxies, configuration, backups, and operations.

Licensed under the [Mozilla Public License 2.0](https://github.com/Gill-Bates/justup/blob/main/LICENSE). The Docker image also contains proprietary
`gillbates-*` libraries as compiled modules: personal, non-commercial use as part of the image is allowed,
any commercial use needs prior written permission from the copyright holder.

<p align="center">
  <a href="https://www.buymeacoffee.com/tnsteinerx">
    <img src="https://img.buymeacoffee.com/button-api/?text=Buy%20me%20a%20beer&amp;emoji=%F0%9F%8D%BA&amp;slug=tnsteinerx&amp;button_colour=FFDD00&amp;font_colour=000000&amp;font_family=Cookie&amp;outline_colour=000000&amp;coffee_colour=ffffff" alt="Buy me a beer">
  </a>
</p>
