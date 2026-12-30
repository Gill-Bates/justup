# Alerts

Use **Notifications** to inspect monitoring alerts, open the affected target and
acknowledge the ones you are handling. Alerts are **Open** or **Resolved**.
Acknowledging records who did it and when; it does not close the alert or repair
the target.

## When an alert is created

- A **DOWN alert** is created when a confirmed service failure lasts for the
  target's **Down Alert Delay**. Set it in the wizard's **Advanced settings** or
  the editor. The delay is independent of retries; the alert fires at the first
  check after it has passed. The wizard defaults and limits are described in
  [Monitoring & Checks](monitoring.md#creating-targets).
- **Unknown** results do not create DOWN alerts, including checks paused by the
  [quality gate](quality-gate.md). An existing open alert is not proof of a new
  failure during such a pause.
- New DOWN notifications have a 5-minute cooldown. With automatic alert closing
  enabled, full recovery resolves the alert and queues a recovery notification
  without that cooldown. With it disabled, a recovered alert stays open for review
  until someone acknowledges it, and no recovery notification is sent.
- Certificate alerts begin at 7 or fewer remaining days. They resolve when a later
  certificate check finds more than 7 days remaining.

Administrators assign recipients in the target's settings. For channel setup and
delivery troubleshooting, see [Notifications](notifications.md).

## Fields

| Field | Meaning |
| --- | --- |
| Target | Link to the affected target |
| Service | The failing check or port |
| Started / Duration | When the alert began and how long it lasted; ongoing alerts show Ongoing, recovered ones awaiting review show **Recovered** |
| Acknowledged by | Who acknowledged the alert, and when |
| Notified | Number of recipients recorded as notified |

Filter the list by **Target**, **Status** or **Date range**. Filters apply when you
change them; **Reset** clears them.

## Acknowledging

1. Find the alert and open its target if you need to investigate the failure.
2. Choose **Acknowledge** on the alert row. An ongoing alert stays open; a
   recovered one is resolved.
3. To acknowledge every open alert, choose **Acknowledge all** and confirm.
   This affects all open alerts, not just the filtered rows.

An acknowledged alert continues through a restart of justUp!: no second alert or
DOWN notification is created for the same outage. Recovery resolves it, also with
automatic closing disabled, and keeps who acknowledged it and when. A later outage creates a new, unacknowledged alert.

Only administrators and users with the **Can acknowledge alerts** permission can acknowledge
them. A disabled action may mean you lack permission or the alert was already
acknowledged. See [Users & roles](users.md).
