# Traceroute & Maps

The **Network diagnostics** tab of a target shows the route to the host: a route
timeline, metrics, a hop table, and an interactive map. The data loads when you
open the tab.

Traceroute runs through the Nmap worker (`nmap --traceroute`) only on demand, from the tab or as part of a PDF report.
Three layers decide whether a new measurement happens:

| Layer | Lifetime | Purpose |
| --- | --- | --- |
| Browser cache | 24 hours | Reload, new navigation and browser restart show the stored result without any request to the traceroute endpoint |
| Server cache | 5 minutes | Protects against repeated traces for the same target and host |
| New scan | on demand | The refresh icon (**Run new scan**) always measures again |

- **Automatic scan.** A stored result is reused for 24 hours after the actual
  measurement, not after the last display. Once it has expired, the next visit
  starts exactly one new scan. An open page does the same when it becomes
  visible again; a hidden tab never scans, and switching between Dashboard and
  Network diagnostics never reloads. Several browser tabs coalesce into one scan
  where the browser supports it.
- **Run new scan.** The refresh icon starts a scan at any time and bypasses both
  caches. The server still allows one scan per target and host at a time and
  rejects a repeat within 15 seconds (HTTP 429, honoured by the page).
- **Failures.** A failed or rejected scan keeps the previous result and its time.
  After a failed automatic scan the page shows *Outdated – new scan failed* and
  does not retry on its own for five minutes.
- **Time shown.** *Last scanned* is the measurement time reported by the server
  (`X-Measured-At`, epoch milliseconds, also on a server-cache hit). It follows the
  *Show dashboard times in UTC* setting. A stamp more than five minutes ahead of
  the browser clock is replaced by the browser time, so a wrong client clock
  shifts the 24 hours by that offset at most.

Only successful measurements are stored. The browser cache is separated by user
and target; editing the host or re-creating a target starts a new entry. It keeps at most
12 routes, and expired ones are removed after 7 days. Without usable browser storage the
page keeps the result in memory only.

- **Changed IXP data.** After the IXP data changes, the next view updates the stored route's
  locations without a new scan. After a server restart, it measures once.

!!! note "Privacy"
    A stored route can contain internal IP addresses and host names. It stays in
    the local browser profile only, holds no tokens or credentials, and is
    removed on logout and when another user opens a target on the same browser.
    Entries of deleted targets are removed by the size and age limits.

## Method and limits

- **Probe order.** The first attempt is Nmap host discovery with its default probes. Only if
  it finds no route (no trace or time-out) does one fallback with a single TCP port 443 probe
  follow. There is never a third attempt.
- **Privileges.** Nmap runs with `--privileged` and needs `NET_RAW`. The worker
  receives only that capability; without it the page reports a permission error.
- **Limits.** At most 30 hops. One shared deadline covers name resolution and all
  attempts. Two traces run at a time; a further request is refused as busy.
  Traces and port scans share three Nmap process slots (at most two scans, at most two
  traces), so monitoring scans can never take the last slot from an interactive trace, and
  traces never block a scan for longer than one trace takes.
- **Values.** Each hop has a single round-trip time as reported by Nmap. There are no
  loss, average, best or worst statistics. Hops that do not answer are shown as
  *No reply*. IPv4 and IPv6 are supported; a host name is resolved once and that
  address is traced.
- **Without Docker.** A local worker started by the application has the same limits.
  It needs an `nmap` binary and raw-socket rights (root or `cap_net_raw`); otherwise
  traceroute is unavailable.

## Measured behaviour
Lab measurements with Nmap (a clean, low-latency network; internet times differ):

- A trace of a healthy path usually takes under a second.
- A target that does not answer takes longer: up to about 11 s when the fallback probe runs.
- A target that is down often yields no route at all.
- A hop has a single round-trip time. It says nothing about packet loss or stability.

## Route timeline

First hop, intermediate hops, and destination appear once each, in hop order. The
first displayed hop is called **First hop**; it is not necessarily the machine that
ran the measurement. Unknown values show `—`, never invented zeros.

- On narrow containers the timeline is vertical; on wide ones it is a single
  horizontal track that scrolls.
- Three or more consecutive hops without reply, or consecutive hops without map
  location, collapse into one node such as `2–4` ("3 hops without reply").
  Activate the node to expand it. The hop count comes from the measured hop
  numbers, not from an estimate.
- Select a hop (click, tap, Enter, Space) to highlight its table row and map
  marker and show its details.

| State | Meaning |
| --- | --- |
| Measured | The hop replied |
| No reply | The hop did not answer. This includes silent hops between measured hops (for example ICMP blocked). No address, host name, latency or location is shown, and nothing is estimated for it |
| Not reached | Synthetic destination, because the target never answered |

A hop without map location is not a failed hop. It is marked "Location unknown"
and has no map marker.

## Hop table

The table lists every hop with its address, location and result. It scrolls inside its
own frame (at most 40 rem or 75 % of the viewport high), and the header row stays on top
while it scrolls vertically. From a panel width of 30 rem the table fits without sideways
scrolling: host and location wrap between words, while an IPv4 address, hop number, round-trip
time and result never break. Below that the table scrolls sideways and the last column (the
result) stays pinned at the end, so the status is always visible.

## Map

The map is drawn in the browser with Leaflet and a base map served by justUp!. No
external tile service is used. Country flags are bundled and served locally; if an image cannot load,
the table shows the two-letter country code.

The map shows one continuous chain from the first mappable hop to the destination,
in hop order. Every located hop is a node, including approximately located hops
(hollow marker with "~"). A link between two reliably located hops is a solid line.
A link is dashed when at least one end is estimated or approximate, or when hops in
between did not answer or have no location; the hop numbers it skips are named in
its tooltip. Nothing is estimated for a skipped hop: it gets no marker and no
coordinates. A real geographic back-jump stays visible, and a back-jump caused by an
approximate position is recognizable by its dashed link.

The browser map draws each link as a schematic curve with a direction arrow; long
curves repeat the arrow. An arrow shows hop order on solid and dashed links alike, and a
curve is never a cable route. Links that share a corridor are drawn in separate lanes.
Routes that cross the date line take the shorter way round.

When markers lie too close together to tell apart, the map places them in an ordered marker
lane. A dense region becomes one marker whose popup lists the hops of that region in
order. Selecting a hop highlights it in the timeline, the table and the map. The
map card has no scroll area of its own. On viewports of at least 1200x800 px the panel is
height-bound and the row of table and map keeps a floor of 36 rem, so iPad sizes need no inner
scrolling; a lower main area scrolls as a whole.

The PDF report draws the same chain from the same data, with its own layout: straight
links, and arrows only on long solid links.

## Location sources

justUp! picks one location per hop. Local sources come first; online services are
only a fallback (see [Enhanced Accuracy](#enhanced-accuracy-online-geolocation)). Sources:

- **POP detection** from curated hostname-code mappings and explicitly reviewed
  learned aliases. A PeeringDB facility alone never creates a hostname alias.
  Administrators can read the refresh status at `GET /api/admin/pop/status`.
- **GeoLite2-City** (offline; the GeoLite2-ASN file is updated together with it and
  supplies the ASN of an address). Without the database, traceroute still works, but
  such hops stay off the map. A GeoLite2 point is plotted only when its accuracy
  radius is at most 25 km; otherwise the location stays approximate.
- **PeeringDB IXP prefixes** (offline, refreshed with the PeeringDB data). A hop
  inside the peering LAN of an internet exchange is recognized by its prefix and
  never asks online services. A verified POP still gives the router position. Without
  one, the exchange region from its facilities is shown as an estimate (city and
  country, marked "PeeringDB IXP prefix", never a router position). When the
  facilities do not agree on one area, the hop names the exchange but shows no city,
  and a country only when all facilities lie in one country; the administrative
  country of the exchange record is never used. A refresh whose facility data is
  incomplete does not replace the last complete snapshot.
  After an update that adds the IXP data, the first import starts a few minutes after
  start. A failed attempt, including HTTP 429, keeps the existing data and retries with a
  growing delay (15 minutes, doubling, at most 24 hours).
- **Latency check.** A GeoIP or online position that the measured round-trip times rule
  out is dropped, with or without IXP data. Light in fibre covers about 200 km per
  millisecond, and a probe to a later hop passes the earlier ones, so two hops cannot be
  farther apart than the later round trip allows. The hop that breaks this against more
  hops than each of its partners shows no location and is not drawn; a POP, hostname or
  IXP position is never dropped. Hops without a latency are left as they are.
- **ipwho.is** and, with a key, **ip-api Pro** (Enhanced Accuracy only). Their
  coordinates have no published accuracy and are never plotted as precise points.

### Enhanced Accuracy (online geolocation)

GeoLite2 is queried first. Its result counts as high quality when it has valid
coordinates, a real city (not only a region), a country code and an accuracy radius
of at most 25 km. The 25 km limit is set by justUp!, not by MaxMind: MaxMind's radius
only means that the true location lies inside it with roughly 67 % confidence.

| GeoLite2 result | Quality | Online call |
| --- | --- | --- |
| City + country, radius up to 25 km (25.0 included) | high | no |
| City + country, radius above 25 km | limited | yes |
| City + country, no radius | not evidenced | yes |
| Region/state only | coarse | yes |
| Country only | very coarse | yes |
| No valid coordinates | unusable | yes |

A POP/CLLI location with verified confidence counts as high-quality local evidence
and also avoids the online call. A city only guessed from a hostname does not.

Unknown codes seen on on-demand traceroutes are stored as review candidates, not
used for location lookup. The local GeoLite2 city/country suggestion is coarse
evidence, not an exact router position. Reprocessing the same route does not add
another observation, and addresses in one provider/network context do not count
as independent confirmations. Candidate capture adds no external geolocation
request. See [PoP candidate review](../development/database-maintenance.md#pop-candidate-review)
for the explicit review workflow.

Only public IPs are ever sent to ipwho.is / ip-api Pro (HTTPS), subject to cache and
backoff; private and non-global addresses never are. **Enhanced Accuracy**
(`online_geo_fallback_enabled`, Settings > Network > Geolocation) is off by default
on new installations; while it is off, only the offline sources are used. It is read on every lookup, so a change applies at once
and needs no restart.

An online result has no evidenced accuracy, so it never replaces a local position.
For a coarse local result (region or country only) it may supply the place name
when it agrees on the country and lies near the local position; coordinates, source
and accuracy class stay local. Without any local position, the online position is used and stays
approximate. Contradicting sources are reported and the hop stays approximate.

The online lookups of one route have a 10 s time budget. Hops not answered in time keep
their local result. Provider lookup (ASN/ISP) is
independent of this fallback.

Without a usable source the location stays unknown; justUp! does not guess. If two
well-evidenced sources are more than 250 km apart, the hop is shown as
approximate. Provider lookup (ASN/ISP) is separate and does not change the location.
A provider that rate-limits or fails is skipped for a while; GeoLite2 remains the
local fallback.

!!! warning "GeoLite2 license"
    The automatic update downloads `GeoLite2-City.mmdb` and `GeoLite2-ASN.mmdb` from the P3TERX GitHub
    mirror (`P3TERX/GeoLite.mmdb`), not from MaxMind. This product includes GeoLite2 Data
    created by MaxMind, available from <https://www.maxmind.com>. Make sure your use complies with the
    MaxMind GeoLite2 license. See [Settings](../configuration/settings.md).
