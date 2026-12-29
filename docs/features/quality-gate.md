# Quality Gate

Use the **Monitor Quality** dashboard widget to check whether justUp! itself has a
working network connection. Poor connectivity pauses due target checks instead
of creating false DOWN alerts.

## How it works

- Every 30 seconds, justUp! probes the configured reference targets. HTTP/HTTPS
  URLs are checked with HEAD requests; hostnames and IP addresses use ICMP ping.
- The score combines how many probes succeed with their median latency.
- Checks pause if fewer than two-thirds of the reference targets are reachable,
  if the score is below **Minimum Score**, or if the quality probe fails.
- Affected targets show **Unknown**, which does not create DOWN alerts. Checks
  resume when the connection quality recovers.

The widget shows **OK**, **Degraded**, **Down** or **Unknown**. **Unknown** means
there is no usable score yet; it is not a confirmed target outage. Enable
**Quality trend (24h)** under **Edit widgets** to inspect recent quality history.

## Settings

Administrators can adjust **Settings > Network > Connection Quality**. Changes
save automatically and apply without a restart.

| Setting | Purpose |
| --- | --- |
| Probe Targets | Enter 3–20 reachable hosts or URLs. Separate entries with comma, Tab or Enter. |
| Minimum Score (0–100) | Minimum score required to run checks; the two-thirds reachability rule still applies. |
| RTT Threshold (ms) | Round-trip time at which the latency contribution to the score reaches zero. |

Use **Reset to defaults** to restore the built-in probe targets. See
[Connection Quality settings](../configuration/settings.md#connection-quality)
for the default thresholds.

## If checks stay paused

Check the justUp! server's DNS, routing and access to the reference targets. In a
restricted network, replace blocked public probes with independent hosts or URLs
that the server can reach. Do not lower the score threshold to hide a broken
connection: it cannot override the reachability rule.

After connectivity returns, watch for **OK** and new target measurements. See
[Monitoring & Checks](monitoring.md#status-and-sla) to interpret target status.
