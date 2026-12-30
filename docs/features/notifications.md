# Notifications

Configure **email** and **Signal** notifications, assign recipients to targets and check
delivery under **Settings > Delivery Queue**. You need an administrator account to configure channels.

1. Configure [SMTP](#email-smtp) or link a [Signal account](#signal).
2. Add a [recipient](#recipients) with at least one channel.
3. Assign the recipient to the targets they should monitor.
4. Send a test message and check both the delivery log and the receiving mailbox or Signal app.

## Recipients

A recipient has a name, an email address or Signal number, an enabled state and target assignments.
Open **Settings > Recipients** to add or edit one.

Every application user has a linked recipient. Edit it in the user dialog or recipients list.
Delete the user to remove this recipient; it cannot be deleted separately. A recipient without
an email address or Signal number stays disabled.
See [Users & roles](users.md).

**Enable for all Targets:** this switch (create and edit dialog) assigns the recipient to every
existing target when saved on, and removes it from every target when saved off after it was on.
New targets automatically get all recipients with the switch on. It only drives these bulk
actions: single targets can still be changed manually, and bulk assignments send no welcome message.
When switching it off for a recipient with assigned targets, saving asks for confirmation because
all assignments, including manual ones, will be removed. Cancel keeps the edits open without saving.

**Channels in the dialog:** Signal and Email each have a switch. A switched-off channel shows only its
switch; phone number, hint and Send test appear when it is on. Values you typed stay while the dialog
is open. On save, a switched-off channel is cleared (the recipient keeps only the channels that are on),
and at least one channel must be on.
Without a configured Signal account (**Settings > Signal**), the Signal switch stays locked and links to
that page; an already active switch can still be switched off. In the Edit Recipient dialog, **Save** closes the dialog at once and
finishes in the background; if it fails, the dialog reopens with the error and your input.
**Search:** the field above the recipients list filters while you type, like the Targets search. It matches
name, email address and Signal number (case-insensitive, ignoring accents and extra spaces) and runs only in
the browser; the text is not stored or sent anywhere. Escape or the clear button resets it. Without a hit the
list shows "No recipients match ..." with a *Show all recipients* button. The query stays active after
saving, pausing or deleting; creating a new recipient clears it so the new entry is visible.

**Test messages:** the paper-plane button in the recipients list tests all saved
channels; the Edit Recipient dialog tests Signal and email separately. Tests use the
saved values, work for disabled recipients, and are not retried on failure.

**Signal status:** the Signal column shows whether the number is registered with Signal. A failed
lookup is retried; saving a recipient warns "Could not verify" when no answer arrives, which is not
the same as "not registered". A negative answer is cached only after all lookups agree. The
answer is cached for 24 hours. The *Re-check Signal* button (circular arrows, in the row actions)
checks that recipient again and updates the result. Very recent checks may still use a cached
answer. The action is limited to five checks per minute, so wait before repeating it.

## Delivery

- **Restarts:** the queue is stored in the database. After a restart or container restart, pending
  messages are sent as soon as they are due. A message that was being sent when the process died is
  picked up again after 10 minutes.
- **Temporary failures** such as network interruptions or an unavailable Signal client are retried
  with increasing delays, up to about 15 minutes between attempts.
- **Validity:** an undelivered message expires after 24 hours and is shown as *failed* with
  `[EXPIRED]` in the log. A day-old alert is no longer current.
- **Errors a retry cannot fix** (invalid SMTP settings, TLS or certificate problem, rejected
  credentials, unknown errors): 5 further attempts over about 30 minutes, which leaves time to correct
  the setting, then *failed*. A TLS error never leads to an unencrypted send. An invalid recipient or a
  rejected message fails at once.
- **Pacing and provider limits:** sends are spaced out. A provider rate limit pauses the affected
  channel while other channels can continue. Check **Channel status** for a cooldown or next attempt.
- **Order:** a *resolved* message waits until the older *open* message of the same alert, recipient and
  channel is delivered or finished, so "back online" never arrives before "offline".
- **Duplicates:** a connection failure during handoff can leave acceptance unknown. The message
  is retried and marked `[UNCERTAIN]`; the recipient may receive a duplicate.
- Throttling lowers the risk of being rated as spam but does not ensure delivery; SPF, DKIM, DMARC and
  sender reputation are configured outside justUp!.
- Sent and failed items are cleaned up after 7 days.
### Delivery states: what "sent" means

| Status | Meaning |
| --- | --- |
| **Waiting for handoff** | Queued; waiting for its turn or a scheduled retry. |
| **Retrying handoff** | A handoff failed and another attempt is scheduled. |
| **Handing over** | The message is being sent. |
| **Sent** | Accepted by the SMTP server or local Signal client; receipt by the recipient is not verified. |
| **Handoff failed** | Rejected, retry budget exhausted or expired. |

**Sent** does not prove that a message reached a mailbox or device. Later email bounces are not
detected. If the log says **Sent** but no message arrives, check the mailbox's spam folder and
ask your mail administrator to inspect the relay's delivery logs.

### Alerts in the Notification Center
Administrators receive in-app entries for delivery failures and explicit test-message results.
Regular successful sends do not add an inbox entry. These entries remain visible when email is
down and do not send another email.

**Email handoff failing** reports a sustained delivery problem. **Email handoff failed** reports
a final failure. **Email handoff recovered** means a subsequent SMTP handoff succeeded, not that
the recipient received it. Open the delivery log for individual message details.

On the dashboard and in Settings, failed handoffs of the last 24 hours mark the queue
as failed even when nothing is waiting; older failures only appear in the log. Flush removes failed
entries.

Settings > Delivery Queue shows statistics, each channel's waiting and failed counts, and the log.
Next attempt, oldest message and active cooldown appear for a channel when available. See
[Delivery Queue controls](../configuration/settings.md#delivery-queue) before flushing or clearing entries.

### Background service alerts

Administrators also receive in-app warnings when a background service crashes or repeatedly fails.
The application attempts to restart it automatically.

| Entry | When | Severity |
| --- | --- | --- |
| **Service crashed** | The service stopped unexpectedly and is being restarted. | Warning |
| **Service degraded** | Repeated failures need administrator attention. | Error |
| **Service recovered** | The service is running successfully again. | Success |

Repeated failures update the existing entry instead of filling the inbox with duplicates.
A failed individual PDF report is reported to the requesting user. The inbox cannot report a
complete host or container outage; monitor the instance from another system as well.

## Email (SMTP)

1. Open **Settings > SMTP** and enable email delivery.
2. Enter the server, port, sender address and any required credentials.
3. Keep **Use STARTTLS** enabled unless your mail administrator provides a trusted anonymous relay.
4. Send a test email, then check its queue status and receiving mailbox.

Subject and HTML templates use the **Available Placeholders** shown in the editor. Save template
changes with the template's save button. **Send Test Email** queues a welcome-style message marked
TEST, without incident data; it does not use the alert template. **Queued** is not **Sent**.

Transport security (encrypted by default):

- **STARTTLS is on by default.** With no stored choice the effective value is on, on a new
  installation and on an existing one that never saved it. `smtp_enabled` is a separate
  setting and is never switched on by this default.
- **Port 465 always uses implicit TLS** (SMTPS). The STARTTLS switch has no effect there; the UI
  shows it locked on and labelled "Implicit TLS (SMTPS)".
- **Fail closed.** If the server does not offer STARTTLS, the handshake fails or the certificate
  or host name check fails, nothing is sent and the queue entry fails. There is no fallback to
  cleartext, and the username and password are only sent after TLS is established.
- **Trusted relay.** Unencrypted sending needs an administrator to switch **Use
  STARTTLS** off on purpose *and* neither username nor
  password to be set. Use it only for a trusted relay. With a username or password, sending is
  refused while TLS is off.
- **Incomplete or unreadable credentials are an error.** A username without a password (or the
  reverse), or a stored password that cannot be decrypted (for example after a key change), stops
  the send with a configuration error. It never turns into an anonymous send. Re-enter the
  password to fix it.

## Links in notifications

Links need the **Public hostname** (Settings > General, see [Settings](../configuration/settings.md)).
With it set, notifications link to `https://<hostname>/ui/targets/<id>`; without it they
carry no link.

- **Email:** the green **Open in justUp!** button only renders when the instance URL is a
  valid `http(s)` URL, so a missing public hostname means no button. The plain-text part
  shows the URL as text. The default template contains the button; a saved custom template
  keeps its own markup and needs the `{{#if cta}}` block around the button to show it.
- **Signal:** the default DOWN and UP templates contain no link. Add
  `{{#if cta}}{{system.url}}{{/if cta}}` to a saved custom template to include the link.
- **Welcome messages** link to the start page.

## Signal

1. Open **Settings > Signal** and enable **Signal Messenger Integration**.
2. Open **Device Actions** and select **Use your existing Signal app**.
3. Select **Generate QR**. On your phone, open Signal's **Settings > Linked Devices** and scan it.
4. Select **I've scanned the QR code** and wait for **Linked** in the local client status.
5. Use **Send Test Message** to check sending before assigning Signal recipients.

If the registration option is available, you can instead register a new number by SMS or voice
call and enter its verification code. Complete a captcha when requested.
**Signal Message Templates** contains separate **DOWN** and **UP** editors, previews and
**Available Placeholders**. Use **Save Templates** to apply changes or **Reset to Default** to restore defaults.

The status shown under Settings > Signal is cached for 60 seconds, or 10 seconds after
an error or when signal-cli is unreachable. Concurrent requests share one lookup. Linking,
unlinking, removing an account, and verifying a registration discard the cache, and the
page keeps the last status visible while it refreshes. A fresh page visit reuses that cache;
it does not necessarily run a new device check. Account details are masked.

## Notification center

The bell in the top bar and `Manage > Notifications` show a per-user inbox. Reading
a notification never acknowledges an alert.

Acknowledging a [monitoring alert](alerts.md) records who did it and when:

| Target setting | Alert state | Result |
| --- | --- | --- |
| Automatic closing on or off | Ongoing, acknowledged | Stays open; no second DOWN notification, also after a restart. |
| Automatic closing on | Recovers | Resolved; recovery notification sent. |
| Automatic closing off | Recovers unacknowledged | Stays open for review; no recovery notification. |
| Automatic closing off | Recovers acknowledged, or is acknowledged after recovery | Resolved with the recovery time; no recovery notification. |

- **Delete** a notification by swiping left or with the delete control on the row.
  It is hidden for you only.

| Event | Audience |
| --- | --- |
| Alert opened or resolved, certificate warning | admins and users assigned to the target, directly or through their linked recipient |
| PDF report completed or failed | the requesting user |
| Admin password changed or reset, user created, target created | admins |
| New release available | admins |
| Email or Signal delivery failed; result (success or failure) of an explicit test send | admins |

The application checks daily for a newer stable release and adds an administrator notice when one
is available. Successful sign-ins do not add inbox entries. Read and unread notifications are
deleted automatically after 180 days.
