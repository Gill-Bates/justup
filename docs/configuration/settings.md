# Settings

Configure your instance under **Settings** with an administrator account. Most fields save
automatically; wait for the save confirmation before leaving the page. Actions such as template
saving, tests, backups and deletion have their own buttons.

## Tabs

| Tab | Content |
| --- | --- |
| **General** | Display times, public hostname, PDF export and access settings. |
| **Network** | Connection quality, provider lookup, geolocation and public outbound IPs. |
| **Storage** | Statistics and history deletion; see [Storage & retention](storage.md). |
| **Backup** | Backup and restore; see [Backup & restore](../features/backup.md). |
| **SMTP** | Email delivery and message templates; see [Notifications](../features/notifications.md#email-smtp). |
| **Users** | User management only; see [Users & roles](../features/users.md). |
| **Recipients** | Contacts, channels and target assignments; see [Recipients](../features/notifications.md#recipients). |
| **Delivery Queue** | Outbound delivery queue, statistics, and log. The in-app inbox is a separate page (`Manage > Notifications`). |
| **Signal** | Account linking and message templates; see [Signal](../features/notifications.md#signal). |

## General

### Display

**Show UTC times** is the master switch (off by default) that enables UTC timestamp overrides for
individual outputs. While it is off, the four subordinate switches are disabled and cannot be
changed:

| Switch | Output | Default |
| --- | --- | --- |
| **Show dashboard times in UTC** | Dashboard and target detail views | Off |
| **E-Mails: Show Timestamps in UTC** | Outgoing alert emails | Off |
| **Signal: Show Timestamps in UTC** | Outgoing Signal alerts | Off |
| **PDF: Show Timestamps in UTC** | Generated PDF reports | Off |

Stored timestamps remain unchanged. When **Show UTC times** is off, outputs use the browser or
server local time zone.

### Instance

Set **Public hostname** to the hostname or IP address users use to reach justUp!. Enter only the
hostname or IP: no scheme, port, path or user information. It is empty by default.
The wand button fills the hostname from your current browser address.

The hostname enables HTTPS [links in notifications](../features/notifications.md#links-in-notifications).
Check that recipients can reach that address before sending a test message.

### PDF

**Enable PDF Export** is on by default. Switching it off hides target report creation and blocks
report generation and downloads without deleting existing reports. Switching it on restores access.
Choose **PDF Paper Size** as **A4** or **US Letter**; you can change it while export is off.
See [PDF reports](../features/reports.md).

### Access & Sessions

Keep **Require Authentication** enabled. Changing it requires your administrator password.
When it is off, anyone who can reach the instance has administrator access and the application
shows **Your instance is publicly accessible!**

**Login Rate Limit** defaults to `10/minute` per client IP. Enter a positive count followed by
`/second`, `/minute`, `/hour` or `/day`. **Session Lifetime** defaults to one day and can be set
from one to seven days. It starts at sign-in, regardless of activity, and changes apply to new sign-ins.
See [Authentication](../security/authentication.md).

## Network

### Connection Quality

Configure **Probe Targets** to check the justUp! host's own connectivity. Enter between three and
twenty distinct hosts, IP addresses or HTTP(S) URLs, separated with comma, Tab or Enter.
A bare host or IP is pinged; a URL is checked with an HTTP HEAD request. Include a scheme when
using a port or path. **Reset to defaults** restores the built-in probe list.

**Minimum Score (0–100)** defaults to 70. **RTT Threshold (ms)** defaults to 500.
See [Quality gate](../features/quality-gate.md) before changing these thresholds.

### Provider Lookup

**Provider Lookup** adds ASN and ISP information for public target IPs. **Lookup Cache TTL (seconds)**
controls how long a result is reused. An optional **ip-api Pro Key** selects that provider;
without a key, lookups use ipwho.is. Follow [Stored credentials](#stored-credentials) when changing it.

### Geolocation

**Enhanced Accuracy** is off by default. It allows third-party HTTPS lookups for public hop
addresses when local location data is insufficient. Enable it only if you consent to sharing
those public IP addresses. Private addresses are not sent. This choice is independent of
**Provider Lookup**. See [Traceroute & maps](../features/traceroute.md#enhanced-accuracy-online-geolocation).

**GeoLite DB auto-update on start** checks for newer City and ASN databases when the application
starts. A missing database is downloaded even with auto-update off. A failed update keeps the
previous database. There is no separate scheduled update or update button.

### Public outbound IPs

The read-only **Public outbound IPs** card shows the server's public IPv4 and IPv6 addresses.
Use its copy buttons or **Refresh** control when checking firewall allowlists.
See [Public outbound IPs](../features/network-monitoring.md#public-outbound-ips) for status meanings.

## Delivery Queue

Open **Settings > Delivery Queue** to inspect outbound email and Signal handoffs. Queue
statistics, the **Flush queue** availability and recent log entries update live over the
authenticated Server-Sent Events stream while connected; if the stream is interrupted, the status
line notes that displayed data may be stale. Filter the **Delivery Queue Log** by **Status** and
**Channel**, and use pagination for older entries.

**Flush queue** deletes pending and failed entries after confirmation. It stays disabled while
the queue state is unknown, when there are no entries to flush, and while a flush is running.
**Clear log** removes sent entries. Neither action acknowledges a monitoring alert.
See [Delivery states](../features/notifications.md#delivery-states-what-sent-means).

## Stored credentials

SMTP passwords and provider keys are encrypted with the
[installation key](environment.md#encryption-key). A fixed mask indicates a stored secret;
it does not show the secret or its length. Leave the field untouched to keep it, enter a replacement,
or select **Remove stored password** / **Remove stored key** to delete it.
