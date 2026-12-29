# First Steps

Use an administrator account to create your first target and check that it is
being monitored. Sign in to the instance started in [Quick start](quick-start.md).

## 1. Change the admin password

Sign in as `admin` with the initial password from `docker logs justup`. The
password is printed on every start until it is changed. Change it at once;
earlier output stays in the container log until the log is rotated.

If you lose access, follow [Reset a password](../features/users.md#reset-a-password).
The CLI command that uses `admin` resets **all administrator accounts**, not just
the account named `admin`.

## 2. Create a target

1. Open **Targets** and select **New Target**.
2. Choose **Website**, **API / health endpoint**, **Server / host**,
   **TCP/UDP service**, or **Custom**.
3. Enter a host you are authorized to monitor. For a website, use its full URL;
   enter `http://` explicitly if it does not use HTTPS.
4. Review the suggested checks. For a TCP or UDP service, choose the ports you need.
5. Choose alert recipients if they are already configured, then review the summary
   and select **Start monitoring**.

Open the new target and wait for its first measurement. Check the status and
response-time or ping chart. If it stays down or unknown, inspect the check's
error and confirm that the container can reach the target. **Edit** opens the
full editor; an exact duplicate cannot be saved as a second target.

See [Monitoring & checks](../features/monitoring.md).

## 3. Set up notifications

Follow [Notifications](../features/notifications.md) to configure email or Signal,
create recipients, assign them to the target, and send a test notification.
Creating a target alone does not configure a delivery channel.

## 4. Know the quality gate

If justUp! detects that its own connectivity is poor, it pauses checks and sets
targets to `unknown` instead of alerting. See [Quality gate](../features/quality-gate.md).

## 5. Create a report

On the target's **Dashboard**, select **Time range** and select **Export PDF report**.
Wait for measurements before generating a useful report. If export is
unavailable, ask the administrator to check **Enable PDF Export** under
**Settings > General**. See [Reports](../features/reports.md).
