# Reports (PDF)

Export a target's availability, performance and diagnostics as a print-friendly PDF.
Signed-in users can request reports when PDF export is enabled.

1. Open the target and choose **Time range**.
2. For a custom period, open **Dates**, set **From** and **To**, and choose **Load**.
3. Select **Export PDF report**. The button shows a spinner while the report is prepared.
4. Wait for **PDF ready** in **Notifications**. The initiating tab starts the download
   automatically; if it is hidden, return to it first.
5. If no download starts, select the report notification to download it manually.

You can leave the target page while the report is prepared. Other tabs and reloads
show the notification without starting another automatic download. Reports expire
one hour after the request; if the row says **Report expired**, request a new report.

Administrators control **Enable PDF Export** and **PDF Paper Size** (A4 or US Letter)
under **Settings > General > PDF**. When export is disabled, the button is hidden
and existing reports cannot be downloaded. See [Settings](../configuration/settings.md).

## Content

| Chapter | What to look for |
| --- | --- |
| Cover | Reporting period, time zone, availability, status and headline performance figures |
| Technical summary | Configured checks, address and available provider, certificate and security information |
| Network path | Route map, diagram and hop results from on-demand diagnostics |
| Availability & performance | Availability timeline, response times and recorded HTTP, ping and TCP results |
| Downtime log | Recorded outages during the selected period |

The route map uses local country outlines and can be read offline. Hops without
usable locations are omitted; if none can be placed, the report says so. Dashed
links or markers indicate gaps or approximate locations, not a measured cable
route. See [Traceroute & Maps](traceroute.md#map).

Historical charts describe the selected period. On-demand network and security
diagnostics describe the result collected for the report, not a historical route
or security scan for every point in that period.

## Reading the report

- Missing data appears as `n/a` or a chart gap. **No data** means there are no
  availability measurements in the selected period.
- The status depends on availability. Without an availability SLA it is **Operational** from
  99 %, **Degraded** from 95 % and **Critical** below 95 %. With an SLA enabled, the SLA goal
  decides: **Operational** at or above it, **Below SLA** under it.
- The cover shows how much of the period the availability checks cover. Below 80 % coverage
  a result that would be **Operational** shows **Insufficient data** instead. Other results
  keep their status and note the low coverage.
- Downtime uses recorded outage periods. Time without measurements is not downtime.
  If recorded periods are unavailable, sampled failures provide an estimate.
- The SLA table shows only configured targets. Charts without a latency SLA draw a
  default reference line (500 ms response, 100 ms ping), labelled as not an SLA.
- Traceroute shows up to 30 hops and one round-trip time per responding hop. It does
  not measure packet loss or average latency. An unanswered destination is marked
  **NO REPLY**.
- TLS checks show text labels (PASS / FAIL), **NOT TESTED**, or **INCOMPLETE**, not
  only colors.
- The HTTP status chart counts stored samples; older data may be aggregated.
- Timestamps use the time zone named in the report.
- Numbers, dates and times use the format of your browser's locale.

## If a report fails

Check the error beside the report button or the **PDF failed** notification.
Use a valid period with **From** before **To**, no longer than 730 days, then retry.
If PDF generation is reported as busy, wait about 30 seconds and retry.
If the report is expired or no longer available, create a new one. If failures
continue, ask the administrator to check the PDF worker and server logs.
