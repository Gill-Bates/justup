# Network monitoring with Nmap

justUp! monitors network services without agents and without any change on the target.
You enter a host, let [Nmap](https://nmap.org/) discover its ports, pick the ones to watch
or type them in, and justUp! checks exactly those endpoints from then on.

Nmap does the generic network work. justUp! does configuration, scheduling, status
evaluation, history, alerts and the UI. There are no service-specific health checks for
SMTP, FTP, SSH, DNS, Redis and so on.

## What is checked

| Check | How | Needs |
| --- | --- | --- |
| ICMP | The existing ping check (system `ping`), not Nmap. | `NET_RAW` (already required for ping) |
| TCP | A plain connect to each configured port, no Nmap and no extra rights. | nothing |
| UDP | A targeted Nmap UDP scan of exactly the configured ports. | The Nmap worker with `CAP_NET_RAW` |

ICMP, TCP and UDP can be combined on one target and are independent of the HTTP and
certificate checks. A port is identified by protocol **and** number: `TCP:53` and `UDP:53`
are two endpoints with separate status and history.

UDP is off for every target by default, including targets created before UDP support
existed. Existing TCP ports and ping settings are unchanged by the upgrade.

## Setting up ports

There are two ways, and you can mix them. A scan is never required to create a target.

### Automatic discovery

In the target wizard and the target editor, **Discover ports with Nmap** (collapsed by
default) opens the scan options. **Scan ports** starts an Nmap scan of the target host with TCP, UDP or both and one of two scopes:

| Scope | TCP ports | UDP ports |
| --- | --- | --- |
| Quick | 16 common ports (21, 22, 25, 53, 80, 110, 143, 443, 465, 587, 993, 995, 3306, 5432, 8080, 8443) | 9 common ports (53, 67, 68, 123, 161, 162, 500, 514, 1900) |
| Extended | Quick plus 23, 111, 135, 139, 389, 445, 636, 1521, 2375, 27017 | Quick plus 69, 137, 138, 389, 4500, 5353 |

There is no full 65,535-port scan, no NSE script, no OS fingerprinting and no traceroute.
Discovery uses service detection (`-sV --version-light`) so a result can show the
service Nmap recognised.

The scan runs as a background job. The page stays usable and shows an activity indicator,
not a progress percentage, because Nmap gives no reliable progress. A scan can be
cancelled; a cancelled or expired job never delivers late results.

After a scan a summary counts the results (for example "16 ports found: 1 confirmed open,
2 closed, 13 unclear") and the results fall into two groups:

- **Confirmed open** lists the ports Nmap found open (`open`). They are selected for you,
  but not added yet. Change the selection if you like and choose **Add selected ports (N)**.
- **Other results** (for example "15 other results – not confirmed open") stay collapsed.
  They hold ports Nmap found closed and ports whose state it could not determine
  (`filtered`, `open|filtered`, `closed|filtered`, `unfiltered`). Each result shows its Nmap
  state in words. These ports are never selected automatically; you can tick them yourself.
- A service marked "(table hint)" is the usual service of that port number, not a detection.
- **Add selected ports** merges the choice into the port list without duplicates and keeps
  ports you typed by hand. Nothing is stored until you save the form.
- If no port is confirmed open, the page says so and does not claim that the other ports
  are closed.

Which service Nmap named (and whether it was identified by a probe or only guessed from the
port table) is stored with the port when you save.

### Manual configuration

In the wizard and the editor, one input takes single ports and lists in the range 1-65535,
separated by commas or spaces. A port is TCP unless you write `udp:53` or `53/udp`. The
ports appear as removable chips (`TCP 22`, `UDP 53`) below the input. A manually entered port has no service name and is monitored like any other.

## Public outbound IPs

Settings > Network > **Public outbound IPs** shows the IPv4 and IPv6 address that external
services observe when justUp! connects out. It answers "which address do my monitors and
the services I probe see?", for example to allow-list the server elsewhere.

This is not the address you use to reach justUp!. The incoming server address depends on
`JUSTUP_HOST`, published ports and your reverse proxy. The outgoing address is chosen by the
routing of the container and its host.

### How it is determined

For IPv4 and IPv6 separately, justUp! asks two independent services over HTTPS which address
they see. The list is fixed; no URL is configurable.

| Family | Services | Operator |
| --- | --- | --- |
| IPv4 | `ipv4.icanhazip.com`, `api4.ipify.org` | Cloudflare, ipify |
| IPv6 | `ipv6.icanhazip.com`, `api6.ipify.org` | Cloudflare, ipify |

- A failed IPv6 lookup never shows an IPv4 address.
- Only public addresses of the requested family are accepted. A private, CGNAT or link-local
  answer is discarded, so a Docker bridge address is never shown as public.
- The lookup takes up to about 8 seconds.
- The lookup is direct. `HTTPS_PROXY`, `HTTP_PROXY` and `ALL_PROXY` are not used; if one is set,
  the card says so, because HTTP monitors that use it may leave via another address.
- The last confirmed address of each family is stored with its flag, ASN and location, so it
  survives a restart. It never expires and is replaced only when a lookup confirms a different
  address. A failed lookup keeps showing it as *Available*.
- A result is reused for 5 minutes. **Refresh** measures again, but within 10 seconds of the
  last measurement it returns that result, labelled "Cached".

### States

| State | Meaning | Address shown | Copy |
| --- | --- | --- | --- |
| Available | Both services agree, only one answered, or the stored address because the lookup failed | yes | yes |
| Inconsistent | The services report different addresses (for example multi-WAN or policy routing) | all observed values as text | no |
| Unavailable | No route for this family (for example no IPv6) | no | no |
| Lookup failed | Name lookup, connection, timeout, TLS or answer error, or earlier lookups still running | no | no |
| Checking | A lookup is running; a previous address stays visible | previous, if any | no |

IPv4 and IPv6 are independent: an IPv6 failure does not hide the IPv4 address. If the
request to justUp! itself fails (HTTP error, timeout), the last address shown is kept.
A first lookup that fails with nothing cached shows *Lookup failed*; an IPv6 that was never
available shows *Unavailable* with `No IPv6 connectivity.`
Messages in the card are one short line (for example `No answer in time.`). Longer lines are cut with an ellipsis; hover or focus the
text for the full explanation. A *Lookup failed* row without a known reason shows only the
state word.

### Flag, ASN and location

Below an address, the card can show a small muted line with the country flag, the ASN with its
operator and the location, for example `AS3320 Deutsche Telekom AG · Bonn, Germany`. Each part
appears only if it can be determined; if none can, there is no line. The copy button always
copies the address only. The line is also shown for the cached address.

The data comes from the same sources as the traceroute and the report provider info:

| Part | Source | Needs |
| --- | --- | --- |
| Flag, country, place | Local GeoLite2 City database (country only when the record has no position) | nothing |
| Flag, country, place (improved) | The online sources of **Enhanced Accuracy** | Enhanced Accuracy on |
| ASN and operator | Local GeoLite2 ASN database | nothing |
| ASN and operator (only if missing locally) | ipwho.is, or ip-api Pro with a key (the Provider Lookup sources) | Enhanced Accuracy **and** Provider Lookup on |

An online source never replaces a local value; it only fills a missing part. Without the
GeoLite2 City or ASN database the matching part can be absent. The flag image is loaded from
the same pinned `flag-icons` CDN URL as in the traceroute; if it does not load, the country code
is shown instead.

The line is refreshed with each new measurement, so a change of Enhanced Accuracy does not
apply to a "Cached" result.

### Privacy

To find the addresses, icanhazip.com and ipify.org see the public egress address of the
server; justUp! sends them no host name, user data or target. The check runs when the Network
tab opens and on **Refresh**; there is no polling. Only the last confirmed address of each family
is stored, with its flag, ASN and location. The card is available to administrators only and is
[rate limited](../security/rate-limiting.md).

With **Enhanced Accuracy** off (the default), the address is not sent to any third party for the
flag, ASN and location line. With it on, the server's public address is sent to the online
geolocation services described in [Traceroute & maps](traceroute.md).

### Limits of the result

The card shows what these providers observe now. NAT, Docker bridge networking, IPv6
routing, policy routing, multiple WAN links, VPNs and proxies can give other destinations a
different address. IPv6 may be missing on a Docker network by default (see
[Docker](../getting-started/docker.md#ipv4-and-ipv6)).

## Status values

Each endpoint has a status:

| Status | Meaning |
| --- | --- |
| Up | The port was reached (TCP connect succeeded, UDP state `open`). |
| Down | The port was confirmed unreachable (TCP refused or timed out after the retries, UDP state `closed` in two consecutive scans). |
| Unknown | No reliable result: an uncertain UDP state, a failed scan engine, a stale or missing result. |

Each status has its own icon shape, so colour is never the only cue.

The **service identity** is separate and never changes the status. A service counts as
identified only when an Nmap probe recognised it; a name that only comes from the port table is
a hint. Manual ports have no identified service. A changed service never turns a port down and
never raises a DOWN alert.

### Service re-detection

An administrator can run a fresh service detection for a target with **Detect services** in the
target editor.

1. **Detect services** scans the configured ports and lists what would change, grouped as
   **Service changed** (new or changed service name or product) and **Version only**. Nothing is
   stored. Only one detection per target runs at a time.
2. **Apply changes** asks for confirmation; Cancel and Escape keep the preview. Confirming stores
   the previewed result.

A preview is valid for 5 minutes and can be applied once. If the target or a stored service
changed since the preview, or the preview expired, applying fails; run **Detect services** again.
A preview is limited to 5 per minute per IP and 2 per minute per user, applying to 10 per minute
per IP and 5 per minute per user.

UDP ports are scanned only against the target host, never against a separate **TCP host**.

### Host change

When you change a host, the stored port results no longer describe it. TCP results are reset
when the **TCP host** (or the target host, if **TCP host** is empty) changes; UDP results are
reset when the target host changes, which also resets the target status.

### Overall target status

A target is `down` if at least one enabled endpoint is confirmed down. Otherwise it is
`unknown` if at least one endpoint is unknown, otherwise `up`. Unknown endpoints do not
cause DOWN alerts and do not send recovery messages. Endpoints that were measured keep
their own status on the target page even when the target as a whole is `unknown`.
The UDP ports together follow the same rule. A check cycle with an unknown UDP result leaves a gap
in history and reports, not downtime.

## Uncertain UDP results

UDP has no handshake. Silence can mean an open port that does not answer, a filtering
firewall or a lost packet. Nmap reports this honestly, and justUp! maps the Nmap state
like this (the Nmap state is kept next to the status):

| Nmap state | Status | Downtime |
| --- | --- | --- |
| `open` | `up` | no |
| `closed` | `down`, once confirmed by two consecutive scans | yes, after confirmation |
| `open\|filtered` | `unknown` | never |
| `filtered` | `unknown` | never |
| `closed\|filtered`, `unfiltered`, unknown state, port missing in the result | `unknown` | never |

`open|filtered` is **never** treated as up and never as down. Typical open UDP ports of
services that ignore Nmap's empty probe, such as many DNS or NTP servers, therefore often
stay `unknown`. A single `closed` scan keeps the previous status (or `unknown`) until the
next scan confirms it.

A failure of the scan engine (worker not running, missing privileges, crash, invalid
result, timeout) says nothing about the target. All UDP ports of that run become
`unknown`, never `down`, and the scheduler carries on.

## Downtime, gaps and unknown

- **Downtime** counts only from confirmed `down` measurements. An outage ends at the next
  `up` measurement; when measurements are missing in between, it ends at its last `down`
  measurement. A gap is never downtime and never uptime.
- A **gap** is a distance of more than three expected check intervals between two
  measurements of the same endpoint (for example after a restart or a long pause).
  UDP series are spaced by the UDP interval.
- **Unknown** phases are neither downtime nor uptime. The downtime history of the target
  page shows three kinds, told apart by text and icon: *Downtime*, *No measurements* and
  *Unknown*. Only *Downtime* counts.
- The uptime percentage is based on the measurements that exist. Gaps and unknown phases
  carry no samples and are excluded from numerator and denominator.
- Outages shorter than 60 s are treated as transient and not listed as downtime.
- Endpoint history is kept per protocol and port. Disabled checks and removed ports create
  no downtime.
- Alerts follow the existing rules (cooldown, confirmation window). UDP needs two
  consecutive `closed` scans before it can alert, and an unknown result resets the pending
  confirmation, so single UDP timeouts do not flood your recipients. The alert text names
  the failing endpoint (for example `udp:123, tcp:25`).

## Intervals and limits

| Item | Value |
| --- | --- |
| TCP check | Every target interval (5 s to 24 h), plain connect. |
| UDP scan | Every `max(target interval, 300 s)`. A scan never overlaps the previous one of the same target; a skipped cycle is logged. |
| UDP result age | A result older than two UDP intervals counts as `unknown`. |
| UDP scan timeout | 60 s. |
| Parallel UDP scans | 2 across all targets. A slow scan never delays the other checks of its target. |
| Monitoring scan | Only the configured ports, no service detection, no extra ports. |
| Discovery scan | At most 128 ports; 90 s (Quick) or 180 s (Extended) timeout; 2 Nmap runs at once; 1 active scan per address; 4 active jobs per administrator and 16 in total. |
| Scan job lifetime | 15 min, then `expired` for 5 more minutes, then removed. |
| Rate limit | 10 scan starts per minute per IP and 3 per minute per user. |

Service detection runs during discovery and on explicit administrator re-detection, never in a monitoring cycle.

## Limits compared with application health checks

An open port proves **transport reachability** and nothing more.

- *Port up* means the operating system accepted the connection (TCP) or Nmap saw an
  `open` answer (UDP). The application behind it can still be hung, misconfigured or
  returning errors.
- *Service identity* from Nmap is additional evidence of what answered when the port was
  scanned. It is not a function test.
- justUp! does not log in, send mail, resolve names or run queries. If you need that, use
  the HTTP check or a dedicated probe next to this feature.
- A middlebox, proxy or load balancer can accept connections on behalf of a dead service.
- UDP results are inherently weaker than TCP results (see above).

## IPv4 and IPv6 in checks

- IPv6 addresses can be entered directly. Without IPv6 connectivity the checks report a failure:
  TCP and certificate checks `network unreachable`, ping `unreachable`, HTTP
  `All connection attempts failed`. Nmap and traceroute use IPv6 for an IPv6 target.
- IPv4-mapped IPv6 addresses (`::ffff:a.b.c.d`) are judged like their IPv4 address when justUp!
  blocks forbidden targets.
- For a host name, IPv4 is preferred: justUp! looks up A before AAAA on the public resolvers
  1.1.1.1 and 9.9.9.9 and then adds the system resolver's addresses. Ping and TCP try up to four
  addresses (the other IP family comes second) within the check timeout; HTTP tries its addresses
  in order. The certificate check uses the first address. The TLS scan tries up to four addresses
  and moves on only when a connection fails.
- `No route to host` is reported as `[Errno 113] No route to host` and, unlike
  `network unreachable`, is not retried.

## Docker image and Nmap version

- The image contains the latest stable Nmap release at the time the image was built, compiled
  from the PGP-verified upstream source. Nmap is not updated inside a running container; a new
  Nmap release arrives with a new justUp! image.
- There is no Zenmap, Ncat, Nping or NSE.
- Each image records its Nmap version and source in `/usr/share/doc/nmap/PROVENANCE.txt`:

  ```bash
  docker run --rm --entrypoint cat giiibates/justup:<version> /usr/share/doc/nmap/PROVENANCE.txt
  ```

  Replace `<version>` with the justUp! image tag.

!!! warning "Vulnerability scans"
    Scanners such as Trivy do not see the Nmap binary, because it has no package database entry.
    A clean scan says nothing about Nmap. See
    [Release image](../development/release-image.md#what-the-vulnerability-scan-sees-of-nmap).

## Linux capabilities

- UDP scans send raw packets and need `CAP_NET_RAW`. The web process does not get that
  capability and never starts Nmap.
- In the Docker image, a separate **Nmap worker** runs under its own user (`justup-nmap`,
  UID/GID 10001) with only `CAP_NET_RAW`. If it dies, it is restarted with growing delays and
  given up after 8 consecutive failures; the web server keeps running.
- The Compose file keeps `cap_drop: ALL` and adds only `CHOWN`, `FOWNER`, `SETUID`,
  `SETGID` and `NET_RAW`. `NET_RAW` is also needed for ping and traceroute.
  `no-new-privileges` stays on and there is no `privileged: true`.
- Without `NET_RAW` in the container, UDP scans fail with `permission_denied` and the UDP
  ports show `unknown`. TCP needs no extra rights.
- Outside Docker (`python run.py`) justUp! starts its own unprivileged worker. TCP
  discovery works there; UDP needs raw-socket rights that the process does not have.

## Security and operations

- **Only administrators** can start scans. Jobs belong to the administrator who started
  them; other users get `404`.
- **Authorized hosts only.** Scan only hosts you are allowed to scan. Port scans can
  look like an attack to the target's owner and to intrusion detection.
- The host passes the same validation as a check target (loopback, link-local and cloud
  metadata addresses are blocked; private RFC 1918 ranges are allowed). The name is
  resolved once and Nmap receives only the validated IP address, so DNS rebinding between
  validation and scan is not possible.
- **No free Nmap arguments.** A scan accepts only a host, the protocols and the scope; ports,
  options, ranges, CIDR blocks and host lists are rejected.
- Nmap's raw output and error text are not written to normal logs or API errors.
- A scan-engine failure never crashes the application and never marks a port down.

## Troubleshooting

??? failure "Scan ports is disabled: the Nmap scan worker is unavailable"
    The form shows the reason. Common causes: `nmap` is not installed (outside Docker:
    `apt install nmap`), the worker is restarting, or it gave up after repeated failures.
    Check the container log for the supervisor messages and restart the container. Ports can
    still be entered by hand. The form re-checks when the page regains focus.

??? failure "UDP scans report permission_denied"
    The worker lacks `CAP_NET_RAW`. Keep `NET_RAW` in `cap_add` and do not remove it with
    a stricter `cap_drop` or a custom security profile. Outside Docker, the process cannot
    send raw packets.

??? question "A UDP port shows Unknown"
    Nmap saw `open|filtered`, `filtered` or no answer. This is expected for many UDP
    services and is never treated as downtime. The target page shows the Nmap state next to
    the status. If you need a definite answer, check the service with a protocol-aware tool
    or add an HTTP check.

??? question "A scan says busy (429)"
    A scan for this host is already running, or the limits above are reached. Wait a
    moment or cancel the running scan.

??? question "The scan timed out or produced too much output"
    Use the Quick scope, scan only TCP or only UDP, or enter the ports manually. UDP
    scans are slow by design.

??? question "The scan result expired"
    Results are kept for 15 minutes. Scan again, then adopt the ports before saving.

??? question "The downtime list shows 'No measurements' or 'Unknown'"
    The scheduler was paused or restarted, a scan could not run, or the result was
    uncertain. These periods are neither downtime nor uptime.

??? question "Image check: which Nmap version is inside?"
    Run the `docker run ... cat /usr/share/doc/nmap/PROVENANCE.txt` command above, or
    `docker exec <container> nmap --version`.

## Nmap licence

Nmap is distributed under the [Nmap Public Source License (NPSL)](https://nmap.org/npsl/)
and is a registered trademark of Nmap Software LLC. Nmap is **not** covered by justUp!'s MPL-2.0
licence.

The justUp! image redistributes the unmodified upstream Nmap build described above. The
licence text and a notice are included in the image in `/usr/share/doc/nmap/LICENSE` and
`/usr/share/doc/nmap/NOTICE.txt`. The notice names the exact release and its upstream
source archive, for example `https://nmap.org/dist/nmap-<version>.tar.bz2`; the
`source_url` and `source_sha256` in `PROVENANCE.txt` identify the same archive.
The build applies no patches, so the source offered by Nmap is the corresponding source.

Each GitHub release also carries the verified source archive, its signature and a manifest (see
[Release image](../development/release-image.md#nmap-source-archive-as-a-release-asset)).
