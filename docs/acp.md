# ACP (Agent Client Protocol)

mosswork integrates [ACP](https://agentclientprotocol.com/) for these workflows.

| Direction | ACP server | ACP client | Typical use |
|-----------|------------|------------|-------------|
| **Inbound** | mosswork (`mosswork acp`) | Zed, OpenCode, … | External IDE drives your mosswork agent |
| **Outbound** | OpenCode, CodeBuddy, … | mosswork (`acp_runner` tool) | mosswork agent delegates coding tasks |
| **Primary chat** | Deep Agent or SudoCode | mosswork dashboard backend | Use a local or remote engine for the selected agent |

## Dashboard conversations

The dashboard selects an agent and a thread. The server checks access, forwards the turn over ACP, projects events into history and routes approvals and cancellation. The execution process owns its model, tools, checkpoints and any access to credential services. A browser cannot supply a new engine, command, workspace, endpoint or credential.

On a standalone server, existing Deep Agent conversations use a private local worker. The server starts the worker on first use. It shares a single ACP connection across threads and loads the original dashboard thread ID from the checkpoint store. The private dashboard extension carries structured input, usage and tool events, and approval decisions. Each turn has a fresh correlation ID. A connection failure ends that turn. A later user action can reopen the saved thread.

### Enterprise workstation

The Go service authenticates a human and forwards only the selected Agent and dashboard thread, the requested action and its parameters. The private listener runs in the existing MossWork process. It maps the tenant and user to one owner and an explicit Agent allowlist. The same placement registry, native session binding, history projection, review callback and cancellation path serve both dashboards. The public app does not expose this listener. See the [deployment procedure](https://github.com/sudoprivacy/mosswork-enterprise/blob/main/deploy/sudocode/README.md).

Local and Nexus conversations use the same ACP client. A local engine can use stdio or the private sandbox socket. A remote engine uses the authenticated SudoStack controller and a Nexus mailbox. The server resolves transport from the original registration on every attachment. A missing socket, a changed binding or a revoked grant stops the action. The workstation cannot reroute it to another process.

On a connection advertising `agentCapabilities.sessionCapabilities.close`, the client awaits `session/close` on the verified native session before releasing its transport. This releases the writer while preserving the durable transcript for `session/load`. A transport disconnect alone can leave the prior writer active during a rapid reconnect. If an acknowledgement is lost, the client detaches without replaying a prompt or memory edit.

SudoCode memory access requires the engine to advertise `memoryManagement` v1 on the current ACP connection. An unsupported engine returns `kind=unavailable` with `reason=unsupported_capability`. This leaves chat available. An empty directory requires a successful engine response with an empty list. No dashboard memory store is substituted.

### Register a private agent

Select the engine and the deployment separately.

| Engine | Local transport | Remote transport |
| --- | --- | --- |
| Deep Agent | Private worker with a dedicated profile | Managed Deep Agent on Nexus |
| SudoCode | `scode acp` | `scode acp managed` on Nexus |

Stop the standalone server for offline registration. Use the server account and the same MossWork home as the service. Assign each agent an existing trusted owner and a separate operator-controlled profile directory. Restrict profile access to the server account. The registration is immutable. Changing engines requires a separate registration.

### Run on the MossWork server

With Docker isolation enabled, give each agent a private sandbox. Bind its socket directory read-only into the server at the profile path. The sandbox must accept one ACP byte stream per connection to `acp.sock`, run one selected engine process per stream, and keep its configuration, conversation history and `/workspace` across connections. Restrict socket access to the server account. Keep `sudocode.json` inside the sandbox. If the socket disappears, local chat stops until the sandbox returns.

With isolation disabled, install `scode` on the server's PATH. Prepare a dedicated profile containing `sudocode.json` with the model configuration. The dedicated SudoCode child starts in read-only mode. Before forwarding input, MossWork requires explicit confirmation of the native prompt policy on both new and loaded sessions. An incompatible engine fails closed. For an operator-enforced read-only agent use a separately restricted sandbox or host identity. The child runs with the server account's privileges. A separate home and workspace under `native/<agent-id>/` do not provide an OS sandbox. Only register users you trust with those privileges.

```sh
mosswork agent add-acp --engine sudocode "Local SudoCode" --user alice --profile /etc/mosswork/local
```

For a private local Deep Agent, prepare `deepagent.json` with the provider list, default model and optional system prompt. Use the same provider format as moss-harness. Store the profile outside the tool workspace. The sandbox command is `python -I -m octop.infra.native_host.deep_agent /profile`. Retain the dedicated home so the worker can reload its checkpoints. For a direct local process the operator supplies the profile and the server creates the private home.

```sh
mosswork agent add-acp --engine deepagent "Local Deep Agent" --user alice --profile /etc/mosswork/deep
```

### Run on a remote Nexus host

Choose the launch mode in the private deployment profile. Both modes use
the same authenticated Nexus mailbox and ACP. The agent selector cannot
choose a different host or change an existing thread's runtime.

| Deployment | Profile | Workspace |
| --- | --- | --- |
| Node-managed process on a Mac or server | `runtime` omitted or `managed_child` | Required absolute `workspace` matching the launch profile |
| SudoCode inside a user runtime | `runtime` set to `cohost` | Omit `workspace`. The host derives it from the registered Agent and the authenticated dashboard thread. |

For cohost, provision the owner's environment through the user-runtime controller
and use its private service endpoint and delegated owner identity. The owner can
have multiple environments. Register a distinct Agent ID for each Agent within
an environment. Browser profiles and controller credentials stay outside the
project. An existing user volume or transcript needs an explicit ownership and
project mapping before cutover. Registering a new Agent does not migrate them.

The cohost start call binds the `workspace` repository to
`/agents/<agent_id>/workspaces/<thread_id>`. The ACP working directory is the
same path. The live process ID changes across connections. On new and resumed
connections the native session allocated at start must match the ACP result
and the live registry. A managed child publishes its session ID after opening
ACP. Any mismatch stops admission before model dispatch.

#### Managed child example

Provision the remote daemon's managed child profile for the selected engine, a persistent workspace and a model served through a Nexus mount. On the MossWork server install a verified Node executable and the official SudoStack controller package. Prepare a private directory containing the controller's `ca.pem`, `agent.pem`, `agent-key.pem`, the deployment's current `egress-policy.json`, and a `nexus.json` like this example.

```json
{
  "owner_id": "alice",
  "agent_id": "remote-ops",
  "issuer_endpoint": "nexus.example.org:443",
  "server_name": "nexus.example.org",
  "model": "operator-model",
  "model_mount": "/model",
  "workspace": "/srv/ops/workspace",
  "node_executable": "/usr/bin/node",
  "controller_entry": "/opt/session-runtime/bin/controller-rpc.mjs"
}
```

For a private socket relay, set `issuer_endpoint` to the socket URI (for example `unix:///run/mosswork-nexus/ops.sock`) and keep `server_name` set to the Nexus certificate name. Mount only the dedicated socket directory and controller profile in the server. Do not share either with agent sandboxes.

The owner, agent, model and workspace must match the daemon's deployment. The authorized controller identity needs session minting permission. Use the model mount in the child's provider URL, for example `nexus:///model`. The server checks the applied egress policy before sending a prompt. Keep the controller installation and profiles outside user-writable workspaces. Registration pins the deployment description and CA certificate. The client certificate and key can be renewed in place. A changed deployment binding requires explicit operator review.

```sh
mosswork agent add-acp --engine sudocode "Remote SudoCode" --user alice --transport nexus --profile /etc/mosswork/remote
```

On a dedicated managed-child node, shell commands start in the deployment's native working directory. File tools use the agent's durable Nexus directory `/agents/<agent>/workspace`. The node derives this directory from its authorized profile. Different threads of this Agent share those files and have separate transcripts. Cloud cohost workspaces remain scoped to the registered project. Check a new installation by approving a disposable write, reading it back after reattachment, and confirming that a rejected write creates no file.

For a managed Deep Agent, install the `nexus-agent` extra on the worker host. Use the Python executable from that environment with `-I -m octop.infra.native_host.deep_agent /profile --managed`. Put the node's `managed-child.json` and the descriptor set generated from the matching Nexus VFS proto in `/profile`. Name the descriptor set `vfs.pb`. Configure an OpenAI-compatible model through the node's `/model` mount. The worker checks the private launch handshake and workspace before accepting ACP and uses the local daemon's authenticated VFS for model requests.

```sh
mosswork agent add-acp --engine deepagent "Remote Deep Agent" --user alice --transport nexus --profile /etc/mosswork/remote-deep
```

### Use a private agent

Restart the server. Sign in as the owner, open **Chat** and select the agent. Each dashboard thread owns one native conversation. On later turns MossWork opens a fresh connection and loads that conversation. **Stop** requests cancellation of the current turn. If recovery fails, check the original profile and workspace. MossWork will never automatically resubmit an uncertain prompt or switch engines.

Private agents accept text. When the engine asks to run a tool, the original chat window shows the tool, its inputs and the choices that the engine offered for that call.

| ACP engine | Choices offered |
| --- | --- |
| SudoCode 0.2.45 | Allow once, Allow always, Reject, Reject always |
| Moss Harness Deep Agent | Allow once, Reject |

MossWork returns the engine's exact option ID. “Always” remembers a choice in server memory for the same owner, agent, chat thread, native session, tool, inputs and reviewed target. A different browser login or control requires its own decision even when the button label is identical. The remembered choice only applies while the engine still offers it. Rebinding, eviction or a service restart clears it. Existing approval cards for other chat modes have their own rules.

Closing the connection or waiting two minutes declines a pending request. Other tabs, restored history and clients without live review cannot grant permission. Model selection belongs to the operator's profile. Dashboard ACP runner settings control delegated tools separately.

### Credential services

Choosing the engine or its location grants no credential access. The hosted Deep Agent worker resolves its existing skill bindings through CredentialBroker, which checks the current user, agent, operation, scope and template policy when the skill runs. Private agents have only the services connected by their operator in the execution environment. A SudoCode installation with a functioning Vault integration can use its own authorized operations. A missing integration leaves the operation unavailable. Chat does not copy credential values, grant a different service or infer access from a model or agent name.

### SudoCode roles, memory and reviewed skills

The bundled expert `sudoapi-ops` owns the common operating instructions. Register an instance for a specific owner and profile, or attach the role to an existing SudoCode agent.

```sh
mosswork agent add-acp --engine sudocode --transport nexus --template sudoapi-ops --user "$OWNER" --profile "$PROFILE" -- "$AGENT_NAME"
mosswork agent bind-acp-template "$AGENT_ID" --user "$OWNER" --template sudoapi-ops
```

Each agent keeps its own workspace, deployment identity, permission policy and native conversations. The same role can serve local and managed agents. Replace the bundled role in the server release to change common instructions. On the next turn, including in an existing conversation, MossWork checks ownership and the original session and resolves the role and approved skill directory through `hostContext` v1. SudoCode appends a changed snapshot to its internal conversation. The static provider system prompt and tool definitions stay stable. An unavailable required capability stops the turn before model execution.

Open **Personalization → Memory** after the first conversation. An owner can list, read, replace or delete existing primary Markdown documents through `memoryManagement` v1. A changed revision requires a fresh read. Management uses an existing native session without a model turn. The engine owns the documents. The dashboard stores no shadow copy. Editors outside the shared locking protocol can race on filesystems without conditional writes.

Use the proposal form to write a general procedure and verification steps. The form starts blank. MossWork checks the source revision and screens common identifiers. Review the content manually for sensitive details. In the resource market an administrator checks the template, diff and version before publishing or rejecting. Package versions are immutable. Only listed, recommended documents for the bound template enter the directory. SudoCode fetches the selected version on demand through `hostSkills` v1. A new recommendation, rollback or withdrawal invalidates stale handles on the next fetch. Content already read can remain in conversation history. Skill documents cannot grant permission.

### Approving operations with a local Vault

The execution host runs a separate Nexus Vault authority. Set `SCODE_VAULT_SOCKET` in the isolated engine's launch environment. Use a different OS account for the executor, with a protected socket directory and an explicit engine UID. Keep the product credential, executor signing key and action policy outside the workspace. Only the executor authenticates to the local service. No direct network connection from that service to the dashboard is required.

Set `MOSSWORK_VAULT_REVIEW_KEYS` to an absolute directory on the dashboard backend. For each agent ID, provision a private subdirectory with the pinned executor certificate `server.pem` and the approval signing key `client-key.pem` (mode 0600). Pin the corresponding `client.pem` on the executor. Use distinct P-256 keys per agent. Local agents also require execution isolation. Provisioning these keys does not authorize an action.

`vault_list` describes the allowed operations. For `vault_use`, the original ACP connection carries a signed preview in `session/request_permission`. MossWork verifies the owner, agent, placement, native session and validity before displaying it. Only **Allow once** or **Reject** is available. Approval signs the exact challenge for up to 15 seconds. The local authority validates the receipt on the original connection and the adapter checks current policy before using the credential. A missing proof, expired preview or rejection cannot authorize a write. For an uncertain result, inspect the target before retrying.

A browser adapter can expose page text and control references to the model. Restrict pages and effects to the owner's intended scope. Credentials, cookies and access tokens stay on the execution host.

---

## Dashboard: outbound runners

Open **ACP** in the sidebar (`/acp`).

### What is global vs per-agent

| Setting | Scope | Stored in |
|---------|--------|-----------|
| Runner cards (command, args, enabled, …) | **Per user** — shared by all your agents | `settings` table (`acp_runners:user:{id}`) |
| **Enable acp_runner tool** toggle | **Per agent** | Agent `config_json.acp.tool_enabled` |

Legacy per-agent `config_json.acp.runners` is migrated to the user-global store on first load.

### Built-in runners

| ID | Command | Args |
|----|---------|------|
| `opencode` | `opencode` | `acp` |
| `codebuddy` | `codebuddy` | `--acp` |
| `claude_code` | `npx` | `-y`, `@zed-industries/claude-agent-acp` |
| `codex` | `npx` | `-y`, `@zed-industries/codex-acp` |
| `sudocode` | `scode` | `acp` |
| `kimi_code` | `kimi` | `acp` |
| `cursor_cli` | `agent` | `acp` |
| `pi` | `npx` | `-y`, `pi-acp` |

Install the CLI on the host where `mosswork run` executes, ensure it is on `PATH` (or set an absolute `command` in the runner drawer). Built-in runners cannot be deleted; custom runners can be added from **Add runner**.

The SudoCode runner starts a delegated session with `session/new`. Further messages
continue on that open connection. Opening an existing SudoCode conversation from
another host requires its authenticated original binding and `session/load`, as
described in [native host integration](native-host-integration.md).

### Enable delegation in chat

1. Configure and enable at least one runner on `/acp`.
2. Switch agent in the top bar and turn on **Enable acp_runner tool** for that agent.
3. In chat, ask the agent to use `acp_runner`, or let it delegate when appropriate.

### `acp_runner` tool workflow

```text
action=list              → enabled runners and session state
action=start             → new session: runner + message (+ optional cwd)
action=message           → continue session
action=respond           → answer [permission_required] with exact option id
action=status            → session open / waiting for permission
action=close             → end session
```

Example user message:

```text
Use acp_runner: action=start, runner=opencode, message=find the README in the workspace and summarize it.
```

Permission prompts from the external agent appear in chat; pick an option or instruct the agent to call `action=respond` with the option id.

After changing global runners, mosswork reloads your agents automatically. Changing only `tool_enabled` reloads that agent.

### Runtime observations

`action=list` and `action=status` also read runtime facts when an existing
connection advertises SudoCode's runtime-status extension v1. They preserve
`idle`, `running`, or `awaiting_input` foreground state, the input reason
(`permission` or `question`), and the engine's separate background task counts.
Reading status starts no session or model turn and remains available while the
agent is working.

After an incoming peer notification, `action=status` shows `last_peer_arrival`
on that connection. It reports the sender and verification flag supplied by the
engine, plus the physical delivery ID and send ID when available. Reopening the
connection clears the observation. A delivery records arrival. Interpreting a
reply and deciding whether the work is complete remain with the participant.

Each observation identifies its ACP connection instance and session. Reopening a
connection creates a new instance identity. The scope is
`moss-owned-acp-connections`, with `is_complete=false`: it describes this MossWork
agent's connections, rather than an inventory of all machines or agents.
`unsupported`, `unavailable`, and `disconnected` observations have no snapshot.
An open connection or old conversation history cannot supply an idle state.
Lists share a two-second query budget, with at most four concurrent reads.
Timing out a status read does not cancel the agent's turn.
Each connection has at most one outstanding status request. Once a slow request
drains, the next read asks the engine again; late results are not cached as fresh
facts.

---

## CLI: inbound — expose mosswork as an ACP server

Let external clients (e.g. Zed) use an mosswork agent as their coding agent:

```bash
mosswork acp --agent main
```

| Option | Description |
|--------|-------------|
| `--agent ID` | Agent to expose (default: CLI `default_agent` or first agent) |
| `--debug` | Log to stderr |

This starts a **standalone** `MossworkServer` (reads `~/.mosswork`), boots the agent, and speaks ACP on stdin/stdout. It does **not** require `mosswork run` to be running; it is a separate process.

Pin the default agent for convenience:

```bash
mosswork user login --username you
# set default_agent in ~/.mosswork/cli_state.json, or:
mosswork --agent main acp
```

### Zed example

`~/.config/zed/settings.json`:

```json
{
  "agent_servers": {
    "mosswork": {
      "command": "mosswork",
      "args": ["acp", "--agent", "main"],
      "env": {}
    }
  }
}
```

From a dev checkout:

```json
{
  "agent_servers": {
    "mosswork": {
      "command": "uv",
      "args": ["run", "mosswork", "acp", "--agent", "main"],
      "env": {}
    }
  }
}
```

Create an agent thread in Zed and prompt as usual. Sessions map to `thread_id`; the agent workspace remains under `~/.mosswork/agents/<agent_id>/`.

---

## HTTP API

Interactive docs: `/api/docs` (tag **agents**).

### Global runners (current user)

| Method | Path | Body |
|--------|------|------|
| `GET` | `/api/acp` | — |
| `PUT` | `/api/acp` | `{ "runners": { "<id>": { … } } }` |
| `GET` | `/api/acp/{runner_name}` | — |
| `PUT` | `/api/acp/{runner_name}` | runner object |
| `DELETE` | `/api/acp/{runner_name}` | custom runners only |

### Per-agent tool toggle

| Method | Path | Body |
|--------|------|------|
| `GET` | `/api/agents/{agent_id}/acp` | returns global `runners` + agent `tool_enabled` |
| `PUT` | `/api/agents/{agent_id}/acp` | `{ "tool_enabled": bool, "runners": …? }` — `runners` optional, updates global |
| `PUT` | `/api/agents/{agent_id}/acp/tool` | `{ "tool_enabled": bool }` only |

Runner shape:

```json
{
  "enabled": true,
  "command": "opencode",
  "args": ["acp"],
  "env": {},
  "trusted": true,
  "tool_parse_mode": "update_detail",
  "stdio_buffer_limit_bytes": 52428800
}
```

---

## Prerequisites

- **moss-harness `[acp]` extra** — pulls in `agent-client-protocol` (included in the mosswork wheel dependency on moss-harness).
- **Outbound:** install external CLIs (`opencode`, `codebuddy`, …) on the machine running `mosswork run`.
- **Inbound:** agent must start successfully (provider + model configured).

---

## Troubleshooting

| Symptom | Likely cause |
|---------|----------------|
| Runner missing on some agents | Upgrade to user-global runners; open `/acp` once or `GET /api/acp` to trigger migration |
| `acp_runner` lists runner but start fails with “Unknown runner” | Restart `mosswork run` after adding a custom runner (ACP service cache is process-wide) |
| External runner returns no text | Check CLI auth/quota (e.g. `codebuddy auth status`) |
| `mosswork acp` fails immediately | Agent not running or invalid `--agent`; create/start agent in dashboard first |
| Command not found | Use absolute path in runner `command` if `PATH` for the server process differs from your shell |
| Kimi Code fails to start | Install [kimi-code](https://github.com/MoonshotAI/kimi-code) and run `kimi` login on the host |
| Cursor CLI fails to start | Install Cursor CLI; run `agent login` or set `CURSOR_API_KEY` |
| Pi runner fails to start | Requires Node.js for `npx -y pi-acp`; ensure network access for first npm fetch |

---

## Related

- Dashboard: `/acp`
- CLI: `mosswork acp --help`
- OpenAPI: `/api/docs`
- Harness implementation: `moss-harness` → `moss_harness.acp` (server + `acp_runner` tool)

## Engine attention

SudoCode's optional `attention.version = 1` capability exposes the actual
outstanding permission/question requests through `_sudocode/session/attention`
and `_sudocode/session/attention_update`. The shared ACP adapter validates request
IDs, revisions, phases (`queued`/`presented`) and runtime-provided child identity.
It never infers attention from a spinner, an output gap or generated text.

Runtime status and attention have independent availability. An unsupported,
replaced or disconnected connection is not an empty request list. Runner status
and list tools read both under one bounded deadline, without starting a model
turn. The original native-host adapter forwards ordered, session-bound attention
updates through its existing update sink; it does not gain approval or cleanup
authority. In particular, the existing fail-closed native permission handler
stays fail-closed until its authenticated product HITL adapter is installed.

These facts are a read model. Responding still requires the original live
permission/question request and the existing authenticated answer path. A peer
advertising "awaiting input" does not imply that the current viewer can answer
its request. Normal completion of a parent turn does not end its background
child's pending approval; SudoCode owns that lifecycle.
The delegated runner can answer an existing permission request after its parent
prompt has finished. It reports that the response was submitted, without claiming
the child completed or starting another model turn. Engine request removal clears
the corresponding pending reply; it never selects an approval option implicitly.

Native compatibility acceptance uses the engine pinned in
`tests/support/acp_runtime_engine.json`, including its unsupported-attention path.
To require the new attention capability from a candidate engine, run
`tests/unit/acp/test_runtime_status_connected.py` with
`MOSSWORK_ACP_RUNTIME_E2E=1 MOSSWORK_ACP_ATTENTION_E2E=1` and set `SCODE_BIN`
to that engine's built executable. This additionally refuses an engine that
does not advertise attention v1.
