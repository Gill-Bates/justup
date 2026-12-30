# Installation

Install justUp! as a single container. You need Docker, network access to your
monitoring targets, and persistent storage for the instance's data.

## Deployment

=== "Docker Compose (recommended)"

    Follow [Quick start](quick-start.md) for the first installation.
    Read [Docker](docker.md) for the supplied stack's mounts, networking and updates.

=== "docker run"

    This example publishes HTTP only on the Docker host and keeps data in a named volume:

    ```bash
    docker run -d \
      --name justup \
      --init \
      --restart unless-stopped \
      --stop-timeout 60 \
      -p 127.0.0.1:8000:8000 \
      -e PUID=1000 -e PGID=1000 \
      -v justup-data:/app/data \
      giiibates/justup:latest
    ```

    Open `http://localhost:8000`, retrieve the initial password with
    `docker logs justup`, and complete the required password change. See
    [First steps](first-steps.md).

## Data directory

The container stores instance data in `/app/data`. Mount it as a volume or bind
mount, and keep that mount when replacing the container.

| Content | Directory within the data mount |
| --- | --- |
| Database | `sqlite/` |
| Installation encryption key and identity | `crypto/` |
| Measurements | `tsdb/` |
| PDF reports | `pdf_reports/` |
| Signal account | `signal/` |
| GeoLite2 City and ASN databases | `geoip/` |

The container prepares the data directory using `PUID` and `PGID`, then runs the
application as that non-root user. Use a dedicated data directory: changing these
IDs can change ownership throughout the mount. The supplied Compose stack keeps
PDF reports in temporary memory; see [Docker](docker.md#docker-compose).

For HTTPS, use a [reverse proxy](../configuration/reverse-proxy.md).
Keep the installation's [encryption key](../configuration/environment.md#encryption-key)
with its data and preserve it separately from application backups.
Container options: [Environment variables](../configuration/environment.md).

## Updating

!!! danger "No upgrade from 1.0.x"
    Version 1.1.0 does not start on a 1.0.x data directory and cannot restore its
    backups. Start 1.1.0 with a new, empty data directory and set up the instance again.
    Keep the old data directory if you may return to the old version.

For a Compose installation, first download a [backup](../features/backup.md) and
read the [release notes](https://github.com/Gill-Bates/justup/releases). From the
repository directory, run:

```bash
docker compose --env-file .env -f docker/docker-compose.yml pull
docker compose --env-file .env -f docker/docker-compose.yml up -d
```

Check `docker compose --env-file .env -f docker/docker-compose.yml ps` and sign in
after the update. Keep the existing data mount. If you pin the image with
`JUSTUP_IMAGE`, change it to the intended published tag before pulling.

!!! warning "Do not assume a downgrade is safe"
    justUp! rejects unsupported database versions. If an update cannot start,
    preserve the data and inspect the startup error. Do not delete the database
    or encryption key to bypass it. Use a compatible release and the
    [backup and restore procedure](../features/backup.md).
