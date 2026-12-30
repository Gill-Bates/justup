# Security Overview

Protect the monitoring instance, its accounts and the credentials it stores.
Before giving others access, enable HTTPS, change the initial administrator
password and check the data mount's permissions.

## Sessions

Keep **Settings > General > Require Authentication** enabled. Disabling it gives
visitors administrator access without signing in; it is not a read-only public
dashboard setting. Limit administrator accounts and give each person their own
account. See [Users & roles](../features/users.md).

Sessions and sign-in recovery are described in [Authentication](authentication.md).
Repeated requests and failed sign-ins have separate protections; see
[Rate limiting](rate-limiting.md).

## Secrets and passwords

Stored service credentials are encrypted using the automatically managed
[installation key](../configuration/environment.md#encryption-key). Protect the
whole data directory and preserve that key separately from application backups.
Downloaded backups are encrypted with a separate password. Preserve that password and the
original installation key for restoration.

The initial administrator password appears in container output until changed.
Complete the required password change immediately and restrict access to logs.

## Network

Use an [HTTPS reverse proxy](../configuration/reverse-proxy.md) and keep the
backend HTTP port restricted to that proxy. Configure trusted proxy addresses
so sign-in protection and logs identify the original client.

Monitoring can reach private networks. Only configure targets and port scans you
are authorized to test. Loopback, link-local and known cloud metadata destinations
are blocked, but these safeguards do not replace outbound network restrictions.
Check [External services](best-practices.md#external-services) before enabling
online lookup options.

## Container

Keep the supplied stack's privilege restrictions and persistent data mount.
The application runs as a non-root service user after startup prepares the mount.
See [Docker](../getting-started/docker.md#container-hardening).

Use [Best practices](best-practices.md) as the instance-administration checklist.
