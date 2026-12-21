# Configuration, updates and diagnostics

## Refresh company configuration

When the client shows a company configuration notice, finish active tasks, approvals and attachment operations before applying the update. You stay signed in and saved drafts are retained. The server checks subsequent requests against current permissions.

Administrators can publish a note in the employee configuration update section of **Admin → App settings** to tell employees when saved configuration is available.

## Update the desktop client

On a release client with updater support, open **About mosswork / Client updates** from the account or system tray menu. Check the current version and update source, then check for and download updates. Once local tasks, approvals and synchronization have completed, restart to install. A client package updates the bundled interface and matching execution tools together.

See [Updates](https://github.com/sudoprivacy/mosswork/blob/main/docs/updates_EN.md) for compatibility and offline installation.

![The About mosswork and client updates entry in the account menu](/guides/client-update-zh.jpg)

## Diagnose errors

| Symptom | Where to look |
| --- | --- |
| Sending a message stalls | Check the conversation status. Use **Check tools** under **Settings → Local working folder** and verify connectivity to company services. |
| The model fails or the picker is empty | Note the time and conversation error. Ask an administrator to check access, provider availability and quota. |
| A file exists while the conversation is still syncing | Check the working folder and stay connected so the client can retry synchronization. Confirm existing outputs before repeating the task. |
| You need the local error details | Open the error log from **About mosswork / Client updates** and find the corresponding time and task. |
| You need to investigate a server error | An administrator can use observability or error diagnostics in app settings and search by request, conversation or task ID. Check service logs for errors in other processes or before a restart. |

## Server upgrades, backups and storage

Before an upgrade, schedule a maintenance window, back up databases, messaging data, keys, files and isolated workspaces, and verify that the backup can be restored. After the upgrade, check readiness, sign-in, model requests, company messages, attachments and desktop local tasks. Server storage and backups cover deployment-side data. Project folders on employee computers follow their own file backup process.

[Enterprise deployment and recovery](/en/deployment/docker) · [Error diagnostics reference in Chinese](https://github.com/sudoprivacy/mosswork/blob/main/docs/error-diagnostics.md)
