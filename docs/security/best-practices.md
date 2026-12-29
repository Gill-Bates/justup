# Best Practices

Use this checklist before exposing an instance and during routine administration.

## Secrets

- Protect the [installation key](../configuration/environment.md#encryption-key)
  and preserve its `crypto/` directory separately from application backups.
- Backups are HMAC-signed but not encrypted. Keep them access-protected and encrypt
  them (`age`, GPG, disk encryption) before external storage; see
  [Backup & Restore](../features/backup.md#confidentiality).

!!! danger "Leaked credentials"
    Change exposed account passwords and service credentials, revoke affected
    sessions, and remove leaked copies from shared files or logs. Do not replace the
    installation key: stored secrets and existing backups depend on it.

## HTTPS

Use a valid certificate at a reverse proxy and restrict the backend HTTP port to
that proxy. Set trusted proxy addresses for secure cookies and correct client
identification. See [Reverse proxy](../configuration/reverse-proxy.md).

## Users

- Give admin rights sparingly.
- Change the initial admin password at once.
- Keep **Require Authentication** on. Turning it off gives visitors administrator
  access, not read-only access.
- Use a separate account for each person and disable accounts no longer needed.

Account management: [Users & roles](../features/users.md).

## External services

Outbound monitoring contacts your configured targets. These additional services
may receive requests from the instance:

| Service | Data or purpose | Control |
| --- | --- | --- |
| ipwho.is, ip-api Pro when a key is configured | Public target IPs for ASN/ISP lookup | **Settings > Network > Provider Lookup** |
| ipwho.is, ip-api Pro when a key is configured | Public hop or outbound IPs for additional geolocation | **Settings > Network > Enhanced Accuracy**, off by default |
| icanhazip.com, ipify.org | Detect the instance's direct public outbound IP addresses | Requested by **Public outbound IPs** in the Network tab; no dedicated off switch |
| GitHub, P3TERX GeoLite.mmdb mirror | Download local GeoLite2 City and ASN databases | **GeoLite DB auto-update on start** |
| api.github.com | Check for newer justUp! releases | No dedicated off switch |
| flagcdn.com | Country flag images for PDF reports | No dedicated off switch; country codes remain if fetching fails |

Flag-image requests disclose the instance's public address and requested country
codes, not target or hop addresses. The web interface's country flags are bundled
locally. Online provider lookups disclose public IPs being looked up; read the
**Enhanced Accuracy** privacy warning before enabling it.

Use outbound network restrictions if a service is unacceptable and has no off
switch. Blocking it can remove metadata or notifications without making the
monitoring target itself unreachable. Review the
[GeoLite2 license terms](https://dev.maxmind.com/geoip/geolite2-free-geolocation-data/)
for your use. This product includes GeoLite2 Data created by MaxMind.

## Port scans

Only administrators can start Nmap scans. Scan hosts you are authorized to scan; scans can
trigger alerts at the target. See
[Network monitoring with Nmap](../features/network-monitoring.md#security-and-operations).

## Updates

Back up before updating and read the
[release notes](https://github.com/Gill-Bates/justup/releases). Follow
[Installation > Updating](../getting-started/installation.md#updating), preserving
the data mount and encryption key.

## Content Security Policy

justUp! blocks embedding in frames on another origin. The remaining Content
Security Policy is report-only: it records violations but does not block them.
Do not treat report-only policy as full script protection. Avoid conflicting
security headers at the proxy, and test the interface before enforcing a stricter
policy there. See
[Response security headers](../configuration/reverse-proxy.md#response-security-headers).
