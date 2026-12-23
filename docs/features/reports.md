# Reports (PDF)
An administrator can switch PDF reports off with **Enable PDF Export** (Settings > General > PDF).
While it is off, the report button is not shown and the report API refuses every request with
`403`; see [Settings](../configuration/settings.md).

justUp! creates a print-friendly PDF report per target (A4 or Letter; set under
Settings > General). On the target page, select the **Range** first (custom dates
work), then start the report.

Reports are created as a background job; the report button shows a spinner meanwhile.
When it finishes, a **PDF ready** (or **PDF failed**) notification appears in the
Notification Center, only for you. In the tab that started the report, the download starts
automatically (once per report). Other tabs and reloads only show the notification; tap its row to
download the file at any time until the report expires.
On iOS Safari the download sheet is offered. If the page is in the background when the report
finishes, the download waits until the page is visible again. If the browser blocks the
automatic download, use the notification row. Reports expire one hour after you request them;
the row then shows **Report expired**. The Compose file keeps the files in a volatile `tmpfs`.

## Content

| No. | Chapter | Content |
| --- | --- | --- |
| 1 | Cover | Target, period with time zone, status, availability, average and maximum response, estimated downtime, SLA attainment |
| 2 | Technical summary | Checks, IP, ASN, provider, location, certificate, TLS and security results |
| 3 | Network path | Route map, route diagram and hop table |
| 4 | Availability & performance | Availability timeline, response time, HTTP status codes, ping and TCP latency |
| 5 | Downtime log | Outage events, or a note that there were none |

The chapter opens with a **route map**, followed by the route diagram and the hop table.
The map needs no network access and no tile server. Its outlines are the Natural Earth
country shapes (public domain), the same data the web map uses.

- **Hops:** the map plots the same points as the web route map, so "Geolocated route for N of M hops"
  matches the web card. Hops without a usable location (private, no reply) are never drawn.
  Consecutive hops at one place share a marker labelled like `6–8`.
- **Markers:** circle = hop, square `S` = first observed hop (only if it is on the map),
  diamond `D` = destination at its own resolved location. Dashed outline = approximate position,
  with a dashed circle for the accuracy radius when it is known and at most 250 km.
- **Lines:** solid between located hops, dashed where hops were interpolated.
- **Limit:** routes crossing the date line (antimeridian) are not handled.
- **No located hop:** the map is replaced by one line, "No hop could be placed on a map."

Country flags are loaded from flagcdn.com when reachable; the country code always stays as text.
The interactive map is described in [Traceroute & maps](traceroute.md).

## Reading the report

- Missing data appears as `n/a` or as a gap in charts, never as `0`. Without an
  availability measurement the status is **No data**.
- The status depends on availability. Without an availability SLA it is **Operational** from
  99 %, **Degraded** from 95 % and **Critical** below 95 %. With an SLA enabled, the SLA goal
  decides: **Operational** at or above it, **Below SLA** under it.
- The cover shows the start page title of the website as a subheadline under the
  name, only if the page has one. It comes from the report's WhatWeb scan of the
  configured HTTP check URL; nothing is stored. An `https://` URL with a host name is not
  scanned, so such a report has no subheadline and no technology data; an `http://` URL or an
  IP address works.
- The cover shows how much of the period the availability checks cover. Below 80 % coverage
  a result that would be **Operational** shows **Insufficient data** instead. Other results
  keep their status and note the low coverage.
- Downtime and the downtime log use the same recorded downtime periods as the dashboard. Time
  without measurements is never counted as downtime. Only if the periods cannot be read does the
  report fall back to the sampled data (failed checks x interval), which is an estimate.
- The SLA table shows only configured targets. Charts without a latency SLA draw a
  default reference line (500 ms response, 100 ms ping), labelled as not an SLA.
- The traceroute (Nmap, the same measurement as the web view) queries at most 30 hops and
  shows one round-trip time per hop, without loss or average columns. If the destination was
  not reached, the report says so; a destination that did not answer is marked **NO REPLY**.
- TLS checks show text labels (PASS / FAIL), **NOT TESTED**, or **INCOMPLETE**, not
  only colors.
- The HTTP status chart counts stored samples; older data may be aggregated.
- Timestamps use the time zone named in the report.
- Text and charts are vector graphics with embedded IBM Plex Sans fonts, so they stay sharp
  at any zoom and are searchable.
- Numbers, dates and times use the format of your browser's locale.
