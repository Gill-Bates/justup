# Network monitoring with Nmap

Monitor TCP and UDP ports without installing an agent on the target. Enter the
ports yourself or use Nmap discovery to find candidates, then save the ports you
want justUp! to check.

## What is checked

| Check | Result |
| --- | --- |
| ICMP ping | Host reachability and latency |
| TCP connection | Connection status and latency for each selected port |
| UDP ports | Nmap result for each selected UDP port |

Combine these checks with HTTP and certificate monitoring. TCP 53 and UDP 53 are
separate endpoints with separate results. Enable **UDP ports** explicitly when you
want UDP monitoring.

## Setting up ports

Administrators can configure ports in the target wizard or editor. Manual entry
and discovery can be mixed; a scan is never required to save a target.

### Automatic discovery

1. Open **Discover ports with Nmap**.
2. Choose TCP, UDP or both under **Protocols to scan**.
3. Choose **Quick scan** for common ports or **Extended scan** for a larger preset.
   Neither scans every possible port.
4. Select **Scan ports** and wait for the results, or use **Cancel scan**.
5. Review **Confirmed open**. These ports are preselected, but not yet added.
   Expand the other results only if you want to monitor an unconfirmed port.
6. Select **Add selected ports** and save the target.

Previously entered ports are kept and duplicates are removed. A service marked
**(table hint)** is the usual service for that port number, not a confirmed
identification. Discovery results expire after 15 minutes.

### Manual configuration

Under **Add ports manually**, enter numbers from 1 to 65535 separated by commas or
spaces, then choose **Add ports**. A number means TCP; write `udp:53` or `53/udp`
for UDP. Review the removable chips and save the target. Manually entered ports
have no detected service name.

## Public outbound IPs

Administrators can open **Settings > Network > Public outbound IPs** to see the
IPv4 and IPv6 addresses observed by external services. Use the copy button to copy
an available address, for example when preparing an allow-list.

This is the server's outgoing address, not the address you use to open justUp!.
Other destinations may observe a different address when VPNs, proxies, policy
routing or multiple WAN connections are involved.

### How it is determined

The card asks icanhazip.com and ipify.org over HTTPS, separately for IPv4 and IPv6.
It accepts only public addresses of the requested family. Lookups connect directly,
without the server's HTTP proxy settings; a warning appears if a proxy is configured.

Opening the Network tab checks the addresses. **Refresh** requests another check.
Results are reused for five minutes; a refresh within ten seconds also reuses the
last result and shows **Cached**. The last confirmed address survives restarts and
remains available if a later lookup fails. Check **Last checked** and refresh before
relying on it after a network change.

### States

| State | Meaning |
| --- | --- |
| Available | The providers agree, one provider answered, or the last confirmed address is retained. Copy is available. |
| Inconsistent | Providers reported different addresses. Review the observed values; copying is disabled. |
| Unavailable | No route is available for this IP family. |
| Lookup failed | No confirmed address is available because the lookup failed. |
| Checking | A check is running; a previous address may remain visible. |

IPv4 and IPv6 are independent. Missing IPv6 does not hide IPv4. Hover over or focus
a shortened error message to read the explanation.

### Flag, ASN and location

The card may show country, location, ASN and operator below an address. Missing
information is omitted; the copy button copies only the address. Flags are served
locally, with a country-code fallback.

Local GeoLite2 databases supply this information. **Enhanced Accuracy** permits
online location lookup; online ASN/operator lookup additionally requires **Provider
Lookup**. See [Traceroute & Maps](traceroute.md#enhanced-accuracy-online-geolocation)
for the privacy implications.

### Privacy

The echo providers see the server's public outgoing address. justUp! sends them
no target details or user data. There is no periodic polling of the card.
With **Enhanced Accuracy** off, enrichment uses local databases only. With it on,
the public address may also be sent to online geolocation services.

### Limits of the result

An outgoing address does not prove that every monitored host sees that address.
IPv6 also depends on the container network; see
[Docker IPv4 and IPv6](../getting-started/docker.md#ipv4-and-ipv6).

## Status values

| Status | Meaning |
| --- | --- |
| Up | TCP connected successfully, or Nmap confirmed the UDP port open. |
| Down | TCP failed after retries, or two consecutive UDP scans confirmed the port closed. |
| Unknown | The result is inconclusive, missing, stale or unavailable. |

A detected service name is separate from status. A changed service or version
does not itself create a DOWN alert.

### Service re-detection

1. In the target editor, choose **Detect services** to scan the configured ports.
2. Review **Service changed** and **Version only**. The preview has not been saved.
3. Choose **Apply changes** and confirm, or cancel to keep the preview unchanged.

A preview lasts five minutes. If it expires or the target changes, run detection
again before applying it. UDP uses the target host; a separate **TCP host** applies
only to TCP.

### Host change

Changing the effective TCP host resets its TCP results. Changing the target host
resets its UDP results and target status. Wait for fresh measurements before
interpreting the new host's status.

### Overall target status

See [overall target status](monitoring.md#status-and-sla). A confirmed failure
takes precedence over an unknown endpoint; unknown results do not create DOWN
alerts or prove recovery.

## Uncertain UDP results

UDP silence can mean an open service, a firewall or a lost packet. Use the Nmap
state shown beside the status to interpret the result.

| Nmap state | Interpretation |
| --- | --- |
| `open` | Up |
| `closed` | Down after two consecutive closed scans; one scan keeps the previous status or Unknown |
| `open\|filtered`, `filtered`, `closed\|filtered`, `unfiltered` | Unknown, not downtime |
| Missing result or scan failure | Unknown, not downtime |

Many DNS and NTP services do not answer the probe and may remain **Unknown** even
when working. Use a protocol-aware diagnostic tool if you need to confirm the
application's behavior. A scan-worker failure is not evidence that the port is down.

## Downtime, gaps and unknown

Only confirmed failures count as downtime. Missing or unknown measurements are
excluded from uptime calculations. See [downtimes and data gaps](monitoring.md#downtimes-and-data-gaps)
and [alert timing](alerts.md#when-an-alert-is-created).

## Intervals and limits

TCP follows the target's check interval. UDP scans run no more often than every
five minutes, and use the target interval when it is longer. A UDP result older
than two UDP intervals becomes **Unknown**.

Discovery allows two concurrent scans. **Quick scan** can take up to 90 seconds;
**Extended scan** up to 180 seconds. If the server is busy, wait or cancel your
previous scan before starting another.

## Limits compared with application health checks

An open port proves transport reachability, not application health. A mail server
can accept a connection without delivering mail; a load balancer can accept it
while its backend is down. Use an HTTP health endpoint or a dedicated
protocol-aware probe when you need that stronger check.

## IPv4 and IPv6 in checks

Enter an IPv4 or IPv6 address directly, or use a hostname. The justUp! server must
have connectivity for the chosen family. For IPv6 failures, check the server and
container routing rather than relying on your browser's connection.

## Docker image and Nmap version

The standard justUp! image includes Nmap. Use a new justUp! image to update the
bundled version; see [Docker](../getting-started/docker.md). For source and release
details, see [Release image](../development/release-image.md).

## Linux capabilities

UDP scanning and traceroute need raw-packet permissions (`NET_RAW`). Keep the
permissions in the supplied [Docker configuration](../getting-started/docker.md).
Removing them can make UDP results **Unknown** or traceroute unavailable. Ordinary
TCP monitoring does not need raw-packet permissions.

## Security and operations

Only administrators can start discovery and service-detection scans. Scan only
hosts you are authorized to scan: network owners and intrusion-detection systems
may treat scanning as suspicious activity. Enter one host, not a range or host list.
[Host rules](monitoring.md#host-rules) also apply to scans.

## Troubleshooting

**Scan ports is disabled:** read the reason beside the form and choose **Check
again**. You can still enter ports manually. If the worker remains unavailable,
ask the administrator to check the installation and container logs.

**UDP reports permission_denied:** ask the administrator to check the raw-packet
permissions described under [Linux capabilities](#linux-capabilities).

**A scan is busy or times out:** wait for the current scan, cancel your scan, or
try **Quick scan** with one protocol. Manual entry remains available.

**The result expired:** scan again and add the selected ports before saving.

**A UDP port stays Unknown:** inspect its Nmap state and use a protocol-aware tool
to distinguish a silent service from a firewall. See [uncertain UDP results](#uncertain-udp-results).

## Nmap licence

Nmap uses the [Nmap Public Source License (NPSL)](https://nmap.org/npsl/), separate
from justUp!'s MPL-2.0 license. The image includes Nmap's license and notices;
redistribution details are described in [Release image](../development/release-image.md).
