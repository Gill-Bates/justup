# Users & roles

Manage access to your instance under **Settings > Users**. You need an administrator account.

## Roles

| Role | Permissions |
| --- | --- |
| **User** | Read dashboards, targets, measurements, alerts and reports; change their own password and theme. |
| **User** with **Can acknowledge alerts** permission | User permissions plus acknowledging alerts. |
| **Admin** | Manage targets, groups, recipients, users, settings, backups and Signal. |

Keep **Require Authentication** enabled so these permissions apply. See
[Access & Sessions](../configuration/settings.md#access-sessions).

## User management

1. Open **Settings > Users** and select **New User**.
2. Enter the account details and choose its permissions.
3. Configure **Notification Channels** if the user should receive email or Signal messages.
4. Save the user. The account appears in the list.

Each user also has a linked notification recipient. Manage its channels in the user dialog or
under **Settings > Recipients**. With no channel configured, the recipient remains disabled.
See [Recipients](notifications.md#recipients) for target assignments and test messages.

Use **Search users** to filter by username, email address or role while you type. The search
ignores case and accents. Use the clear button, press Escape, or select **Show all users** to
reset it. The search stays active when the list reloads; it is not saved for a new page visit.

Edit, deactivate or delete an account using its row actions. Deactivating an account prevents
access without deleting it. Administrator accounts cannot be deleted, and you cannot deactivate
an administrator account. Deleting a user also deletes its linked recipient.

Revoke another user's sessions to require them to sign in again. Each user can choose a light,
dark or system theme.

## Sign-in

Use the credentials supplied by your administrator. A new administrator account on the first
installation must change its initial password before using the application. An administrator's
password reset through the web interface also requires a password change at the next sign-in.

For forgotten passwords and blocked sign-ins, see
[Authentication](../security/authentication.md) and [Troubleshooting](../troubleshooting.md#sign-in-fails).

## Reset a password

An instance administrator with container access can reset a password. Replace `<username>` with
the account name:

```bash
docker exec -it justup justup-cli reset password <username>
```

The command prints a new password and revokes that user's sessions. Unlike a web-interface reset,
it does not force another password change at sign-in. Store the password securely and change it
after recovery. For the administrator-wide recovery command, see
[Troubleshooting](../troubleshooting.md#sign-in-fails).
