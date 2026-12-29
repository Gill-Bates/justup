# Traceroute & Maps

Inspect the network path from the justUp! server to a target, with a route
timeline, hop table and map.

1. Open a target and select **Network diagnostics**.
2. Wait for the route to load. A recent stored result may appear instead of a new scan.
3. Check **Last scanned** before using the result to investigate a current problem.
4. Choose **Run new scan** to request fresh measurements.
5. Select a hop to connect its timeline entry, table row and map marker.

Successful browser results are reused for 24 hours from the measurement time.
After expiry, the next visit or return to a visible page requests a new scan.
**Run new scan** bypasses cached measurements; repeated requests may be refused
as busy. A failed scan keeps the previous result and its timestamp, so an outdated
route is not evidence of current connectivity.

Stored browser routes can contain internal addresses and hostnames. They belong
to the local browser profile and are cleared on logout. Changing the target host
starts a new route entry. Traceroute also runs on demand for [PDF reports](reports.md).

## Method and limits

Nmap traces one resolved IPv4 or IPv6 address, up to 30 hops. Each responding hop
has one round-trip time; this is not a packet-loss or average-latency measurement.
Silent routers may still forward traffic, so **No reply** does not by itself prove
an outage. A destination that was not reached is identified separately.

Traceroute needs the Nmap worker and raw-packet permissions. See
[Linux capabilities](network-monitoring.md#linux-capabilities). At most two traces
run concurrently; wait before retrying a busy request.

## Route timeline

**Network route** lists the first hop, intermediate hops and destination in order.
**First hop** is the first displayed router, not necessarily the justUp! server.
Expand grouped entries such as `2–4` to inspect individual hops. Select an entry
with a click, tap, Enter or Space to show its details.

**Measured** means a hop replied; **No reply** means it did not answer the probes;
**Not reached** identifies an unanswered destination. **Location unknown** is a
separate condition and does not make a responding hop a failure.

## Hop table

**Traceroute hops** shows hop number, IP address, hostname, location, RTT and status.
Missing values appear as a dash. Scroll the table if it does not fit your screen;
use the status text rather than color alone to interpret the result.

## Map

**Route map** places hops with usable locations in hop order. The subtitle tells
you how many hops are located and whether the destination is on the map. Private
addresses, silent hops and unknown locations may be absent.

Solid links connect reliable locations without a gap. Dashed links indicate
approximate positions or skipped unlocated hops; their tooltip names the gap.
Approximate markers are visually distinct. Arrows show hop order, not the physical
route of a cable. Open a grouped marker to inspect nearby hops.

The base map and country flags are served by justUp!, without an external tile
service. A country code remains available when a flag image cannot load.

## Location sources

Local GeoLite2 data, recognized router hostnames and PeeringDB internet-exchange
data provide location hints. A city or exchange region is not an exact router
position. Missing, conflicting or coarse information stays unknown or approximate.
Traceroute still works when location databases are unavailable, but fewer hops
can be mapped.

For database updates, see [Settings](../configuration/settings.md). Online fallback
is controlled by [Enhanced Accuracy](#enhanced-accuracy-online-geolocation).

### Enhanced Accuracy (online geolocation)

Administrators can enable **Settings > Network > Geolocation > Enhanced Accuracy**.
It is off by default. When enabled, justUp! may send public hop addresses to
ipwho.is or, with a configured key, ip-api Pro when local information is insufficient.
Private and other non-public addresses are not sent to these services.

Online results do not replace a local position. They can add a compatible place
name or provide an approximate location when no local position exists. A failed
online lookup leaves the local result available. Enabling the option does not
guarantee that every hop can be placed on the map.

**Provider Lookup** controls ASN/ISP information separately; it does not make a
location more precise. Configuration and GeoLite2 licensing are described in
[Settings](../configuration/settings.md).

## If diagnostics fail

**Worker unavailable or permission error:** ask the administrator to check Nmap
and [raw-packet permissions](network-monitoring.md#linux-capabilities).

**Busy or rate-limited:** wait before selecting **Run new scan** again. Do not
repeatedly reload to force a scan.

**No route or No reply:** compare the target's normal checks. Routers or the
destination may block traceroute probes while the monitored service remains up.

**No map location:** inspect the hop table instead. Missing geolocation is not a
connectivity failure.
