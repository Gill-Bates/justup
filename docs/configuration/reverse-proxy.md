# Reverse Proxy

Serve justUp! over HTTPS through an existing reverse proxy. You need a hostname,
a valid TLS certificate, and a network path from the proxy to the container's
HTTP port. Publish the instance at the hostname's root path.

## Trusted proxies

Set `TRUSTED_PROXIES` to the proxy's IP address **as the justUp! container sees
it**. This lets justUp! identify the original client and HTTPS connection for
sign-in protection, logs and secure session cookies.

!!! danger "List only your proxy"
    Trust only proxy addresses you control, not every client or the whole
    internet. Use comma-separated IP addresses or narrowly scoped CIDR networks.
    Invalid entries and `*` are ignored.

    For the supplied Compose stack, add a line like this to `.env`, replacing
    the example address with the actual proxy peer:

    ```dotenv
    UPMON_TRUSTED_PROXIES=10.0.0.2
    ```

The shipped `docker/docker-compose.yml` reads `UPMON_TRUSTED_PROXIES` from
your shell or `.env` file and passes it to the container as `TRUSTED_PROXIES`.
Recreate the container after changing it. For a different deployment, set
`TRUSTED_PROXIES` directly in the container environment. No proxy is trusted by default.

If the address does not match, forwarded headers are ignored and all users may
appear as the proxy's IP. HTTPS may also be detected as HTTP. Do not assume the
proxy address is `127.0.0.1`: traffic from a host proxy to a Docker bridge often
arrives with a bridge or gateway address.

!!! warning "Overwrite client-supplied headers"
    Configure the proxy to set `X-Forwarded-Proto` itself and to replace or
    correctly append `X-Forwarded-For`. Keep the backend HTTP port accessible
    only to the proxy; direct connections bypass the proxy's access controls.

## Authentication at the proxy

Proxy authentication does not sign a user in to justUp!. Keep **Require
Authentication** enabled in justUp!. If the proxy uses HTTP basic authentication,
strip that `Authorization` header before forwarding browser requests. Otherwise
it overrides the justUp! session cookie and can cause repeated sign-in redirects.
In Nginx, use `proxy_set_header Authorization "";` on that browser route.
This also prevents bearer-token clients from using the same route.

## Response security headers

justUp! supplies its own frame-embedding protection and Content Security Policy
headers. Avoid adding conflicting copies at the proxy. Embedding the interface
in a page on another origin is blocked. Keep `/csp-report` reachable for browser
policy reports. See [Content Security Policy](../security/best-practices.md#content-security-policy).

## Request body limit

A restore upload can be much larger than an ordinary page request. justUp!
accepts a compressed backup of up to 10 GiB. Allow the archive size plus upload
framing at the proxy, and set a timeout long enough to upload and restore it.
Keep a smaller limit for ordinary requests. A `413` response
usually means an upload size limit was reached; a gateway timeout may mean the
proxy stopped waiting. See [Backup & restore](../features/backup.md) for application
limits and restore requirements.

## Examples

=== "Nginx"

    This template assumes Nginx runs on the Docker host and the container publishes
    `127.0.0.1:8000:8000`. Replace the hostname and certificate paths with your own:

    ```nginx
    server {
        listen 443 ssl;
        server_name justup.example.com;
        ssl_certificate /path/to/your/fullchain.pem;
        ssl_certificate_key /path/to/your/privkey.pem;

        location / {
            proxy_pass http://127.0.0.1:8000;
            proxy_http_version 1.1;
            proxy_set_header Host              $host;
            proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_buffering off;
            proxy_read_timeout 60s;
        }
    }
    ```

    Set the trusted proxy to the actual peer address seen by the container,
    then check sign-in and live updates. The loopback address in `proxy_pass`
    is the host-side destination, not necessarily that peer address.

=== "Traefik (labels)"

    Add these labels under `services.justup` only when an existing Traefik instance
    shares the service's Docker network. Replace the hostname and use your configured
    `websecure` entrypoint and `le` certificate resolver:

    ```yaml
    labels:
      - traefik.enable=true
      - traefik.http.routers.justup.rule=Host(`justup.example.com`)
      - traefik.http.routers.justup.entrypoints=websecure
      - traefik.http.routers.justup.tls.certresolver=le
      - traefik.http.services.justup.loadbalancer.server.port=8000
    ```

## Live updates (SSE)

Allow long-lived HTTP responses at `/ui/events` and disable response buffering.
The stream sends a heartbeat every 15 seconds; a 60-second read timeout covers
normal heartbeat gaps. Do not cache this route or authenticated pages.

After configuring the proxy, open the HTTPS hostname, sign in, and check that
dashboard status updates arrive without a page reload. In the browser's Network
panel, `/ui/events` should remain open with `text/event-stream` responses. If
updates arrive in batches, check buffering; if the connection repeatedly closes,
check proxy timeouts. See [Troubleshooting](../troubleshooting.md).
