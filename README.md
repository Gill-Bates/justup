<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="app/static/img/justup_1c_white.svg">
    <img src="app/static/img/justup_1c.svg" width="320" alt="justUp! Logo">
  </picture>
</p>

<p align="center">
  <strong>Self-hosted uptime monitoring with network diagnostics built in.</strong><br>
  Fewer false alarms. Clearer diagnostics. Reports you can share. All in one container.
</p>

<p align="center">
  <a href="https://github.com/Gill-Bates/justup/releases"><img src="https://img.shields.io/github/v/release/Gill-Bates/justup?logo=github&logoColor=white" alt="GitHub Release"></a>
  <a href="https://hub.docker.com/r/giiibates/justup"><img src="https://img.shields.io/docker/pulls/giiibates/justup?logo=docker&logoColor=white" alt="Docker Pulls"></a>
  <a href="https://hub.docker.com/r/giiibates/justup"><img src="https://img.shields.io/badge/Platform-linux%2Famd64%20%7C%20linux%2Farm64-lightgrey?logo=linux&logoColor=white" alt="Supported Platforms"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MPL%202.0-green.svg" alt="License"></a>
</p>

<p align="center">
  <a href="#getting-started"><img src="https://img.shields.io/badge/Quick%20Start-168B75?style=for-the-badge&logo=docker&logoColor=white" alt="Quick Start"></a>
  <a href="https://gill-bates.github.io/justup/"><img src="https://img.shields.io/badge/Documentation-34495E?style=for-the-badge&logo=readthedocs&logoColor=white" alt="Documentation"></a>
</p>

---

justUp! brings availability monitoring, network diagnostics, and PDF reporting
together. Check hosts over ping, HTTP(S), TCP, and UDP, discover open ports with Nmap, and track certificate expiry.
When something goes wrong, inspect the network route and share the findings
without switching tools.

Everything runs in **one container**, with application state and measurement
history stored locally. No agents to install on monitored hosts, no separate
Grafana instance, and no external database to maintain.

<p align="center">
  <img src=".github/img/screenshot_01.png" width="900" alt="justUp! dashboard with online, offline, disabled and total target counts, monitor quality, delivery queue, alerts and a 24-hour downtime overview">
</p>

<details>
<summary>See more ...</summary>

<p align="center">
  <img src=".github/img/screenshot_02.png" width="900" alt="Target view with uptime, certificate expiry, response time chart, HTTP status codes and availability">
</p>
<p align="center">
  <img src=".github/img/screenshot_03.png" width="900" alt="Network diagnostics with traceroute hops, hop table and route map">
</p>
<p align="center">
  <img src=".github/img/screenshot_04.png" width="900" alt="SMTP settings with email template editor and alert preview">
</p>

</details>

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

Open <http://127.0.0.1:8000> and sign in as `admin`. Find the initial password
with `docker logs justup`; justUp! requires you to change it at first sign-in.
justUp! creates its encryption key in the data volume on first start. Keep that
volume when recreating the container and preserve its `crypto/` directory
separately from backups, so stored secrets remain readable.

For Compose, reverse proxies, configuration, backups, and operations, see the
[justUp! documentation](https://gill-bates.github.io/justup/).

Licensed under the [Mozilla Public License 2.0](LICENSE). The Docker image also contains proprietary
`gillbates-*` libraries as compiled modules: personal, non-commercial use as part of the image is allowed,
any commercial use needs prior written permission from the copyright holder.

<p align="center">
  <a href="https://www.buymeacoffee.com/tnsteinerx">
    <img src="https://img.buymeacoffee.com/button-api/?text=Buy%20me%20a%20beer&amp;emoji=%F0%9F%8D%BA&amp;slug=tnsteinerx&amp;button_colour=FFDD00&amp;font_colour=000000&amp;font_family=Cookie&amp;outline_colour=000000&amp;coffee_colour=ffffff" alt="Buy me a beer">
  </a>
</p>
