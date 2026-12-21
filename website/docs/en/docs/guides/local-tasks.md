# Desktop tasks and files

## Prepare a project folder

Open **Settings → Local working folder**. On first sign-in, the client prepares a default folder for the company account. Use **Change folder** to authorize an existing project folder. **Remove folder** revokes access and keeps the files. Check the selected folder after switching computers, companies or accounts.

![Local working folder in the desktop client](/guides/desktop-working-directory-zh.png)

Put the inputs in that folder and refer to them by relative path, such as `notes/weekly.md`. Local tools run with your operating-system account permissions. Folder selection does not create an OS sandbox.

## Run the task and review the result

1. Open **Tasks**, choose an expert and start a local conversation. Older server conversations remain available for reference. If marked read-only, use the option to start a new local conversation.
2. Check the model and mode beneath the message box. Use **Ask** for information, **Plan** to review a proposed approach, and **Craft** to change files. Plan mode can only write plan files.
3. Specify the input paths, what can change and where to put the output. Compatible clients can import files already uploaded to that expert or attachments forwarded from company chat. During an active task, inserting content supports text only.
4. When an operation such as moving or deleting files requires approval, review the action and paths in the card before approving, rejecting or cancelling.
5. Open the file location from the result card, verify the output and either request changes in the same conversation or forward the result.

### When to choose a cloud task

If the new conversation menu offers cloud and local tasks, choose local to work on files on this computer. A cloud task uses resources available to the company server and can keep running there after you close the client.

![The expert menu on the Tasks page with new cloud and local task options](/guides/local-task-composer-zh.jpg)

## Follow task status and find files

| Status | What you can do |
| --- | --- |
| Waiting for company services | Wait for reconnection or cancel the pending send. |
| Waiting to sync | The local output may already exist. Check the working folder. The client sends the remaining records after reconnecting. |
| Interrupted or outcome unknown | Check the original conversation and output files before deciding which steps to retry. |
| Viewing history on another computer | History is available according to permissions. Transfer project files separately from the original computer. |

See [Contacts, groups and forwarding](/en/docs/guides/collaboration) and [Configuration, updates and diagnostics](/en/docs/guides/maintenance).
