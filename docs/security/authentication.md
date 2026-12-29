# Authentication

Sign in with your justUp! username and password. Keep **Require Authentication**
enabled under **Settings > General > Access & Sessions**; switching it off gives
visitors administrator access.

Passwords must contain 8–256 characters when created or changed. Use a unique
password stored in a password manager. See [Users & roles](../features/users.md)
for administrator-managed accounts.

## Session

The browser keeps the session in a protected cookie. Use HTTPS and correctly
configure [trusted proxies](../configuration/reverse-proxy.md#trusted-proxies)
so the cookie is marked secure.

Administrators set **Session Lifetime** under **Settings > General**. It defaults
to one day and accepts one to seven days. The lifetime starts at sign-in and
does not extend beyond that period as you use the interface. Changing the setting
applies to new sign-ins, not sessions already issued.

Select **Logout** when you finish on a shared computer. A password change
invalidates the account's existing sessions; sign in again afterward. A disabled
account cannot continue using the interface.

## CSRF

The interface includes protection against requests forged by another website.
Keep cookies and JavaScript enabled. If sign-in reports that the session expired,
reload the login page before retrying. If it keeps happening, use one consistent
HTTPS hostname and check that the proxy preserves the original host and scheme.
Do not remove the protection to resolve a proxy error.

## Sign-in protection

Failed sign-ins temporarily block the client IP address, with a delay that doubles
from two seconds up to one hour. This is separate from the configurable
[Login Rate Limit](rate-limiting.md#login-limit-and-lockout). A successful sign-in
clears the failure count.

When a countdown appears, wait for it to finish before retrying. Check the username
and password rather than submitting repeatedly. People behind the same proxy or
public address can share a limit; configure trusted proxies correctly to avoid
treating every user as the proxy itself.

If a proxy adds its own basic-auth credentials, follow
[Authentication at the proxy](../configuration/reverse-proxy.md#authentication-at-the-proxy)
to avoid repeated sign-in redirects.

## First admin account

On first start, justUp! creates the `admin` account and prints its temporary
password to container output:

```bash
docker logs justup
```

Sign in, complete the required password change, then sign in with the new
password. Until it changes, the initial password may appear again on later starts;
earlier output remains in the container log until rotation.

If you lose the password, use [Reset a password](../features/users.md#reset-a-password).
The CLI command with `admin` resets **all administrator accounts**. Protect access
to Docker and the data directory because it allows account recovery.
