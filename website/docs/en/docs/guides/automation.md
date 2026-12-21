# Automation, channels and connectors

Use **Automation** to schedule jobs. **Channels** under **Settings** bring external messages to an expert. **Connectors** let supported server experts call external applications. Availability depends on account permissions and company deployment.

## Schedule a job

1. Open **Automation**, create a job and choose a job type. If the job needs an expert to generate a response, select the expert and enter the instructions.
2. Set the frequency. Check the server time zone shown in the interface and review the next run. If results should be delivered, select a destination supported by your deployment and account.
3. Save and run the job once on demand. Check the result and delivery in the job details before relying on the schedule.

Scheduled jobs run on the server. Use inputs the server can access, such as authorized company documents. Files in an employee's local working folder are accessible through desktop local tasks.

![Example schedules and the Create scheduled task button on the Automation page](/guides/automation-schedule-zh.jpg)

## Use an external messaging app

1. Open **Settings → Channels**, select the expert and choose a platform enabled by the company.
2. Follow the setup instructions. If the platform requires app or bot credentials, have someone with the relevant access configure them.
3. Send a test message from the external app. Check that the expected expert answers and confirm how the channel handles conversations and attachments.

For internal direct messages, groups and forwarding, use [Company messaging](/en/docs/guides/collaboration).

![External messaging platforms in the current expert's channel settings](/guides/channels-zh.jpg)

## Authorize connectors and credentials

Open **Settings → Connectors** to see available applications. Choose an application, complete its authorization flow and try a simple lookup in a server conversation that supports connectors. The desktop local runtime does not load external connectors.

Some tools and skills require account credentials. Use a company-approved credential type from the credential vault under **Settings** and bind it according to company policy. Check that the conversation supports the tool and that the external app grants the required access.

![The list of built-in connectors on the Connectors page](/guides/connectors-zh.jpg)
