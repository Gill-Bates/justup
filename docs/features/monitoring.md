# Monitoring & Checks

A **target** is a host or service that justUp! checks regularly. Create a target,
choose its checks and recipients, then use its detail page to inspect availability
and response times. Only administrators can create, edit or delete targets.

## Creating targets

1. Open **Targets** and choose **New Target**.
2. Choose a monitoring profile.
3. Enter the address, a recognizable name and an optional group. For a website or
   API, a domain without a scheme suggests HTTPS; enter `http://` to keep HTTP.
4. Review the suggested checks. Open **Advanced settings** to adjust the interval,
   retries, alert delay, retention or automatic alert closing.
5. Choose **Alert recipients**, review the summary and select **Start monitoring**.
6. Open the target and wait for its first measurements. **Unknown** before a result
   is available does not mean the target is down.

| Profile | Suggested checks |
| --- | --- |
| Website | HTTP GET, success codes 200-399; TLS expiry for HTTPS |
| API / health endpoint | HTTP GET, success codes 200-299; TLS expiry for HTTPS |
| Server / host | ICMP ping |
| TCP/UDP service | TCP or UDP to the ports you enter |
| Custom | Any combination and advanced settings |

The wizard starts with a 60-second interval, two retries, a 5-minute down alert
delay, 365 days of retention and automatic alert closing. You can change these
before saving. Reviewing the summary does not probe the target.

The interval accepts 5–86,400 seconds, retries 0–10, down alert delay 1–10
minutes and retention 1–3650 days.

For **TCP/UDP service**, enter at least one port under **Ports to monitor**. Use
`22, 443` for TCP and `udp:53` or `53/udp` for UDP. Remove unwanted port chips before
saving. [Port discovery](network-monitoring.md#automatic-discovery) is optional.

Exact duplicates are blocked; overlapping checks show a warning. Different
services on the same host are allowed. To change an existing target, choose
**Edit target**, adjust the settings and select **Save Target**. Expand **Request**,
**Authentication** or **TLS / Certificate** for HTTP-specific settings.

Reassign or delete a group's targets before deleting the group.

## Check types

=== "Ping"
    Tests whether the host answers ICMP ping and records its latency.

=== "HTTP(S)"
    Sends GET or HEAD and records the status code and response time. Set **Success
    codes** to the responses you expect. Redirects are not followed; a redirect
    counts as successful only if its status code is accepted. HTTP Basic Auth and
    a port override are available in the editor.

=== "TCP"
    Tests connections to the configured ports, with status and latency per port.
    An open port does not prove that the application behind it works correctly.

=== "UDP"
    Scans the configured UDP ports. Silence is inconclusive and stays **Unknown**.
    See [UDP results](network-monitoring.md#uncertain-udp-results).

=== "Certificate"
    Records the remaining days of the TLS certificate. Enable the HTTP check
    with an HTTPS URL first. Use **TLS / Certificate** in the editor to set a
    different certificate host or port when needed.

Keep **Ignore TLS certificate errors** off unless you deliberately want to accept
an invalid certificate. Enabling it disables certificate validation for the HTTP
request and certificate check.

## Port discovery

Open **Discover ports with Nmap** in the wizard or editor, choose the protocols and
scan scope, then select **Scan ports**. Review the results and choose **Add selected
ports**. Nothing is stored until you save the target. If scanning is unavailable,
enter the ports manually. See [Network monitoring with Nmap](network-monitoring.md).

## Host rules

Enter a hostname or an IPv4/IPv6 address, not a network range or a list of hosts.
Private network addresses are allowed. Loopback, link-local and cloud metadata
addresses are blocked. The justUp! server needs a route to the target; reachability
from your browser is not enough.

## Scheduling

Checks run at the target's interval; retries happen within a check cycle. Changes
apply without a restart. When the justUp! server has poor connectivity, the
[quality gate](quality-gate.md) pauses due checks instead of reporting false outages.

## Searching targets

Type in the search field on **Targets** to match a name, host, HTTP URL, port or
group. Matching ignores case and accents. Groups with matches open, and the badge
shows matches against the total. Use the clear button or `Esc` to restore the list.

## Status and SLA

The detail page shows each service's result, overall status and uptime. A confirmed
failure makes the target **Down**. If no service is down but a result is inconclusive,
the target is **Unknown**. It is **Up** only when every enabled availability check
is up. Certificate expiry is reported separately.

Set availability, HTTP response-time and ping-latency goals under **Alerts & SLA**
in the editor. SLA goals affect charts and [PDF reports](reports.md), not alerts.

Administrators can send a test alert after assigning recipients. **Reset metrics**
permanently removes the target's measurements but keeps its configuration.
**Delete target** removes the target and its measurements; both actions ask for
confirmation.

## Downtimes and data gaps

The downtime card distinguishes confirmed **Downtime** from **No measurements**
and **Unknown** periods. Gaps and inconclusive results count as neither downtime
nor uptime. A running outage is marked **Ongoing**. Hover over a compact timestamp
or duration to see the exact value.

## Response-time chart

Choose a time range, then hover or tap a chart point to see its value. Toggle legend
entries to compare HTTP, ping and individual TCP ports. **Show peaks** highlights
notable peaks; **Reset zoom** or a double-click restores the full range.

With the chart focused, use Left/Right to move between points and Home/End to jump
to the first or last point.

## Dashboard

Use **Downtime overview (24h)** to open an affected target with the last 24 hours
selected. **Monitor Quality** helps distinguish target failures from problems with
the monitoring server's own connection.

**Edit widgets** chooses the widgets shown for your account, including alerts,
uptime, certificate expiry, slow checks and quality history. The delivery queue
widget is administrator-only. On desktop, **Edit dashboard** lets you move and
resize widgets. Select **Done** to save or **Reset layout** to restore the default.
Arrow keys move a focused widget handle; Shift+arrow keys resize it.

## Live updates

Status displays update while the page is open. **Server offline** means the browser
cannot confirm that justUp! is reachable; it does not mean every target is down.
If live updates fail behind a proxy, check the [reverse proxy configuration](../configuration/reverse-proxy.md).

Retention and rollups: [Storage & retention](../configuration/storage.md).
