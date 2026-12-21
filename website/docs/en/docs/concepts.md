# Core concepts

Suppose you want to turn raw notes into a meeting summary. Put the notes in your local working directory, choose an expert and start a conversation. Specify the source material and output format. The expert uses a company-approved model and can call tools, apply skills or search a selected knowledge base as needed. Open the result on your computer or forward it to a colleague.

## Experts, models, skills and knowledge bases

| Concept | What it does | When to use it |
| --- | --- | --- |
| Expert | An AI assistant with a defined role, instructions and available skills | Choose an expert for the job, such as a general assistant for meeting notes |
| Model | The inference service that processes inputs and generates replies | Select a company-approved model in the conversation |
| Skill | A reusable procedure, such as producing a weekly report in a standard format | Use an available skill when the job calls for an established process |
| Knowledge base | A searchable collection of company-managed material, such as policies, handbooks and templates | Select the relevant knowledge base in the conversation when you need company material |

Your company manages access to each resource separately. To use a model or knowledge base, you need access to that resource even if you already have an expert or skill assigned. The resource marketplace offers expert templates and skill packages. Company configuration determines which resources employees can use.

## Tasks, conversations and the local working directory

- A **task** is a piece of work you give an expert, such as writing a meeting summary. The expert may call the model and tools several times to complete it.
- A **conversation** keeps related tasks, follow-up requests and replies together. Reopen it to revise the same work, or start a new one for a different project or topic. Older server-run conversations are read-only in the enterprise client.
- The **local working directory** is the folder selected for local tasks in the desktop client. Project inputs and generated files stay on the current computer, and conversation records can sync to the company server. To use the project files on another computer, transfer them separately.

## Local execution and company services

Local tools run with your operating-system account permissions. The company server manages accounts, resources and permissions, and the configured model service handles inference. File names, excerpts and tool outputs needed for a task may be sent to the company server or model service. Attachments uploaded or forwarded through chat go to the company server.

Scheduled tasks and external messaging channels run on the server. Their availability depends on deployment and account permissions.

## Choose a capability

| If you need to | Use |
| --- | --- |
| Revise an earlier result | Reopen the conversation and describe the change. [Desktop tasks and files](/en/docs/guides/local-tasks) |
| Reuse an explicitly saved preference across conversations | Use the same expert under the same account. The server manages enterprise-client memory per employee expert instance. [Experts and memory](/en/docs/guides/experts#personalization-and-memory) |
| Find evidence in a collection of company documents | Select the knowledge base in the conversation and check the document titles or sections cited. [Knowledge bases and citations](/en/docs/guides/knowledge) |
| Message an expert from an external messaging app | Configure a channel. [Automation, channels and connectors](/en/docs/guides/automation) |
| Let a supported server expert call an external application | Use an authorized connector. [Automation, channels and connectors](/en/docs/guides/automation) |

[Browse the user guide](/en/docs/enterprise)
