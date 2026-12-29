# Rate Limiting

justUp! limits repeated sign-ins and expensive actions. When a limit is reached,
the action is rejected with HTTP `429` and a `Retry-After` delay. Wait before
retrying rather than refreshing or clicking repeatedly.

## How it works

Limits use a rolling time window. An action becomes available again when enough
earlier requests leave that window. Different actions have separate budgets;
an error from one action does not mean every feature is blocked.

## Client identity

Most limits apply to the client IP address. Users sharing an outbound address can
share a budget. IPv6 addresses in the same `/64` share one budget too.

Behind a proxy, configure [Trusted proxies](../configuration/reverse-proxy.md#trusted-proxies)
so every browser is not counted as the proxy's IP. Client-supplied forwarding
headers are ignored unless sent by a trusted proxy.

## Limits

| Action | Budget | Shared by |
| --- | --- | --- |
| Sign in or change a password | Configurable Login Rate Limit | Client IP |
| Generate a PDF report | 5 per minute | Client IP |
| Create a backup, restore, or purge data | 10 per minute for each action | Client IP |
| Send a test email or target test alert | 5 per minute for each action | Client IP |
| Refresh Public outbound IPs | 12 per minute | Client IP |
| Start a network scan | 10 per minute per IP and 3 per minute per administrator | IP and account |

These limits apply to the action, even if it later fails validation. They are not
a quota on scheduled monitoring checks or automatic notification delivery.

## Login limit and lockout

Administrators change **Login Rate Limit** under **Settings > General > Access &
Sessions**. The default is `10/minute`. Enter a positive count of up to six digits,
followed by `/second`, `/minute`, `/hour` or `/day`, for example `10/minute`.
The change takes effect without restarting and does not clear recent request history.

The same setting controls sign-in and password-change requests, each with its own
budget. Failed-password lockout is separate and is described in
[Sign-in protection](authentication.md#sign-in-protection).

## Signal budgets

Signal registration and linking have tighter per-account budgets:

| Action | Budget per account |
| --- | --- |
| Request a linking QR code | 3 per hour |
| Confirm linking | 5 per hour |
| Cancel linking | 10 per hour |
| Register a number | 3 per hour |
| Submit a verification code | 10 per hour |

Signing in again does not create a new budget. Check the number and linking steps
before retrying; see [Notifications](../features/notifications.md).

## HTTP 429

The login page shows a countdown. Wait for it to finish, then retry once.
For other actions, wait for the delay named by `Retry-After`; its value is in
seconds. Avoid repeatedly opening new tabs or retrying failed actions.

If ordinary use keeps reaching limits, check proxy trust first and look for
automated clients or several users sharing an address. Increase the login limit
only when it fits your access policy.

## Persistent rate-limit errors {#memory-bound-and-failure-behaviour}

A `429` can also indicate that the request limiter cannot safely admit work.
If the delay persists without repeated requests, ask the administrator to inspect
the container logs. Do not disable authentication or restart repeatedly to
circumvent protection.

## Restarting the instance {#limits-of-the-single-process-model}

Run one justUp! instance per data directory. Request-rate counters reset when the
application restarts; failed-sign-in lockout is stored separately. Neither is a
replacement for HTTPS, restricted network access and unique account passwords.
