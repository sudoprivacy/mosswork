import { isEnterpriseAgentId } from "./enterpriseAgents";
import type { HitlPendingPayload, HitlSessionPolicy } from "../types/hitl";
import { createRuntimeTaskId, isCompanyDesktop } from "../desktopRuntime";
import {
  withReadyDesktopDevice,
  type DesktopDeviceWait,
} from "../desktopDeviceReady";
import { getAuthToken, request } from "../request";
import { tokenSessionIdentity } from "../../utils/authSession";

const unconfirmedCreations = new Map<
  string,
  { intent: string; requestId: string }
>();

/** Workspace file produced in a thread; ``agent_id`` is the producer. */
export type ThreadArtifact = {
  path: string;
  agent_id?: string;
};

/**
 * Prefer ``artifact_refs``; fall back to legacy ``artifacts`` (strings or
 * objects) so older servers / clients keep working.
 */
export function normalizeThreadArtifacts(
  raw: unknown,
  fallbackAgentId?: string | null,
  refs?: unknown,
): ThreadArtifact[] {
  const source = Array.isArray(refs) && refs.length > 0 ? refs : raw;
  if (!Array.isArray(source)) return [];
  const out: ThreadArtifact[] = [];
  const seen = new Set<string>();
  const fallback = (fallbackAgentId || "").trim();
  for (const item of source) {
    let path = "";
    let agentId = fallback;
    if (typeof item === "string") {
      path = item.trim();
    } else if (item && typeof item === "object") {
      const row = item as { path?: unknown; agent_id?: unknown };
      if (typeof row.path === "string") path = row.path.trim();
      if (typeof row.agent_id === "string" && row.agent_id.trim()) {
        agentId = row.agent_id.trim();
      }
    }
    if (!path) continue;
    const key = `${agentId}\0${path}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(agentId ? { path, agent_id: agentId } : { path });
  }
  return out;
}

export interface MossworkThread {
  thread_id: string;
  title: string | null;
  channel_type: string;
  session_key: string;
  last_active: number;
  created_at: number;
  is_active?: boolean;
  has_messages?: boolean;
  execution_location?: "desktop" | "server";
  cloud_task?: boolean;
  local_device_id?: string | null;
  local_task_status?: string | null;
  pinned?: boolean;
  unread_count?: number;
  model_ref?: string | null;
  reasoning_mode?: "auto" | "enabled" | "disabled" | null;
  reasoning_effort?: string | null;
  conversation_mode?: "ask" | "plan" | "craft" | null;
  pending_plan_path?: string | null;
  hitl_policy?: HitlSessionPolicy | null;
  /** Legacy path list (compat). Prefer ``artifact_refs`` when present. */
  artifacts?: Array<string | ThreadArtifact>;
  /** Structured refs with producer ``agent_id``. */
  artifact_refs?: ThreadArtifact[];
  /** True while a turn is still streaming server-side for this thread. */
  turn_active?: boolean;
  /** True when this thread is paused on a HITL approval or question. */
  awaiting_user?: boolean;
}

export interface MossworkThreadHistory {
  local_artifact_turns?: import("../desktopRuntime").LocalArtifactTurn[];
  local_artifacts?: import("../desktopRuntime").LocalArtifact[];
  execution_location?: "desktop" | "server";
  cloud_task?: boolean;
  active_execution?: { id: string; state: string; event_seq: number } | null;
  local_device_id?: string | null;
  local_task_status?: string | null;
  thread_id: string;
  messages: Array<{
    role: string;
    content: unknown;
    id?: string;
    usage?: unknown;
    timestamp?: number;
    status?: string;
    error_code?: string;
    error_retryable?: boolean;
    request_id?: string;
    agent_id?: string;
    team_wrapup?: boolean;
  }>;
  pinned?: boolean;
  model_ref?: string | null;
  reasoning_mode?: "auto" | "enabled" | "disabled" | null;
  reasoning_effort?: string | null;
  conversation_mode?: "ask" | "plan" | "craft" | null;
  pending_plan_path?: string | null;
  hitl_policy?: HitlSessionPolicy | null;
  has_more?: boolean;
  limit?: number;
  offset?: number;
  next_cursor?: string | null;
  /** Legacy checkpoint is being projected by the bounded background worker. */
  history_loading?: boolean;
  history_status?: "pending" | "queued" | "running" | "ready" | "failed";
  history_retry_after_ms?: number;
  /** True while a turn is still streaming server-side for this thread. */
  turn_active?: boolean;
  /** Pending tool approval for this thread (survives page reload). */
  hitl_pending?: HitlPendingPayload | null;
  /** Legacy path list (compat). Prefer ``artifact_refs`` when present. */
  artifacts?: Array<string | ThreadArtifact>;
  /** Structured refs with producer ``agent_id``. */
  artifact_refs?: ThreadArtifact[];
}

export interface MossworkThreadPatch {
  title?: string;
  pinned?: boolean;
  model_ref?: string | null;
  reasoning_mode?: "auto" | "enabled" | "disabled" | null;
  reasoning_effort?: string | null;
  conversation_mode?: "ask" | "plan" | "craft" | null;
  hitl_policy?: HitlSessionPolicy | null;
}

export type ContextUsageSegmentKey =
  | "system_prompt"
  | "tool_definitions"
  | "rules"
  | "skills"
  | "mcp"
  | "subagent_definitions"
  | "conversation"
  | "unclassified";

export interface ContextUsageSegment {
  key: ContextUsageSegmentKey;
  tokens: number;
}

export interface ContextUsageBreakdown {
  max_tokens: number;
  used_tokens: number;
  segments: ContextUsageSegment[];
}

export interface HistoryMigrationStatus {
  remaining: number;
  pending: number;
  queued: number;
  running: number;
  failed: number;
  processing: boolean;
  agent_busy: boolean;
  can_start: boolean;
  accepted?: number;
}

export const CHAT_HISTORY_PAGE_SIZE = 25;

export interface ThreadDirectoryEntry {
  name: string;
  is_dir: boolean;
}

export interface ThreadWorkspace {
  location: "server" | "desktop";
  root: string;
  display_root?: string;
  entries: ThreadDirectoryEntry[];
  legacy_files: ThreadArtifact[];
  has_messages: boolean;
}

export const mossworkThreadsApi = {
  workspace: (agentId: string, threadId: string, path: string) =>
    request<ThreadWorkspace>(
      `/agents/${encodeURIComponent(agentId)}/threads/${encodeURIComponent(
        threadId,
      )}/workspace?path=${encodeURIComponent(path)}`,
    ),
  list: (agentId: string, limit = 50) =>
    request<MossworkThread[]>(
      `/agents/${encodeURIComponent(agentId)}/threads?limit=${limit}`,
    ),

  create: async (
    agentId: string,
    cloudTask = false,
    wait?: DesktopDeviceWait,
    retryIntent?: string,
    operationId = createRuntimeTaskId(),
    projectId?: string,
  ) => {
    if (isEnterpriseAgentId(agentId)) cloudTask = true;
    const runtime = window.__mossworkRuntime;
    if (
      projectId &&
      (cloudTask ||
        !isCompanyDesktop() ||
        !runtime?.projectFolder ||
        !runtime.createThread)
    )
      throw new Error("project_binding_required");
    if (!cloudTask && isCompanyDesktop() && runtime?.createThread) {
      const create = runtime.createThread;
      const scope = JSON.stringify([
        tokenSessionIdentity(getAuthToken()),
        agentId,
      ]);
      const previous = unconfirmedCreations.get(scope);
      const requestId =
        previous && previous.intent === retryIntent
          ? previous.requestId
          : operationId;
      return withReadyDesktopDevice(async () => {
        try {
          const result = await create({
            agent_id: agentId,
            request_id: requestId,
            ...(projectId && { project_id: projectId }),
          });
          if (unconfirmedCreations.get(scope)?.requestId === requestId)
            unconfirmedCreations.delete(scope);
          return result;
        } catch (error) {
          if (
            retryIntent !== undefined &&
            (error as { errorCode?: string })?.errorCode ===
              "thread_create_unconfirmed"
          )
            unconfirmedCreations.set(scope, { intent: retryIntent, requestId });
          throw error;
        }
      }, wait).then((result) => ({
        ...result,
        execution_location: "desktop" as const,
        cloud_task: false,
      }));
    }
    const result = await request<{
      thread_id: string;
      session_key: string;
      execution_location?: "server";
      cloud_task?: boolean;
    }>(`/agents/${encodeURIComponent(agentId)}/threads`, {
      method: "POST",
      headers: { "X-mosswork-Request-Id": operationId },
      ...(cloudTask && { body: JSON.stringify({ execution_mode: "server" }) }),
    });
    if (cloudTask && !result.cloud_task)
      throw new Error("Cloud task unavailable");
    return result;
  },

  cancel: (agentId: string, threadId: string, signal?: AbortSignal) =>
    request<{ thread_id: string; requested: boolean }>(
      `/agents/${encodeURIComponent(agentId)}/threads/${encodeURIComponent(
        threadId,
      )}/cancel`,
      { method: "POST", signal },
    ),

  historyMigrationStatus: (agentId: string) =>
    request<HistoryMigrationStatus>(
      `/agents/${encodeURIComponent(agentId)}/history-migration/status`,
    ),

  startHistoryMigration: (agentId: string) =>
    request<HistoryMigrationStatus>(
      `/agents/${encodeURIComponent(agentId)}/history-migration/start`,
      { method: "POST" },
    ),

  history: (
    agentId: string,
    threadId: string,
    params: { limit?: number; offset?: number; cursor?: string | null } = {},
  ) => {
    const limit = params.limit ?? CHAT_HISTORY_PAGE_SIZE;
    const offset = params.offset ?? 0;
    return request<MossworkThreadHistory>(
      `/agents/${encodeURIComponent(agentId)}/threads/${encodeURIComponent(
        threadId,
      )}/history?limit=${limit}&offset=${offset}${
        params.cursor ? `&cursor=${encodeURIComponent(params.cursor)}` : ""
      }`,
    );
  },

  contextUsage: (
    agentId: string,
    threadId: string,
    params: {
      maxTokens?: number;
      inputTokens?: number;
      mcpServers?: string[];
      skills?: string[];
    } = {},
  ) => {
    const search = new URLSearchParams();
    if (params.maxTokens != null) {
      search.set("max_tokens", String(params.maxTokens));
    }
    if (params.inputTokens != null && params.inputTokens > 0) {
      search.set("input_tokens", String(params.inputTokens));
    }
    if (params.mcpServers != null && params.mcpServers.length > 0) {
      search.set("mcp_servers", params.mcpServers.join(","));
    }
    if (params.skills != null && params.skills.length > 0) {
      search.set("skills", params.skills.join(","));
    }
    const qs = search.toString();
    return request<ContextUsageBreakdown>(
      `/agents/${encodeURIComponent(agentId)}/threads/${encodeURIComponent(
        threadId,
      )}/context-usage${qs ? `?${qs}` : ""}`,
    );
  },

  rename: (
    agentId: string,
    threadId: string,
    title: string,
    requestId?: string,
  ) => mossworkThreadsApi.patch(agentId, threadId, { title }, requestId),

  patch: (
    agentId: string,
    threadId: string,
    body: MossworkThreadPatch,
    requestId?: string,
  ) =>
    request<{
      thread_id: string;
      title: string | null;
      pinned?: boolean;
      model_ref?: string | null;
      reasoning_mode?: "auto" | "enabled" | "disabled" | null;
      reasoning_effort?: string | null;
      conversation_mode?: "ask" | "plan" | "craft" | null;
      pending_plan_path?: string | null;
      hitl_policy?: HitlSessionPolicy | null;
    }>(
      `/agents/${encodeURIComponent(agentId)}/threads/${encodeURIComponent(
        threadId,
      )}`,
      {
        method: "PATCH",
        ...(requestId && { headers: { "X-mosswork-Request-Id": requestId } }),
        body: JSON.stringify(body),
      },
    ),

  delete: (agentId: string, threadId: string) =>
    request<void>(
      `/agents/${encodeURIComponent(agentId)}/threads/${encodeURIComponent(
        threadId,
      )}`,
      { method: "DELETE" },
    ),

  fork: (
    agentId: string,
    threadId: string,
    body: {
      message_id?: string;
      content?: string;
      assistant_turns_from_end?: number;
    },
  ) =>
    request<{
      thread_id: string;
      session_key: string;
      source_thread_id: string;
      copied_messages: number;
      title: string | null;
      last_active: number;
      created_at: number;
    }>(
      `/agents/${encodeURIComponent(agentId)}/threads/${encodeURIComponent(
        threadId,
      )}/fork`,
      { method: "POST", body: JSON.stringify(body) },
    ),

  markRead: (agentId: string, threadId: string) =>
    request<void>(
      `/agents/${encodeURIComponent(agentId)}/threads/${encodeURIComponent(
        threadId,
      )}/read`,
      { method: "POST" },
    ),

  rebind: (agentId: string, threadId: string) =>
    request<{ session_key: string; thread_id: string }>(
      `/agents/${encodeURIComponent(agentId)}/session`,
      { method: "PATCH", body: JSON.stringify({ thread_id: threadId }) },
    ),
};
