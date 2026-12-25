import { request } from "../request";

export interface Task {
  task_id: string;
  task: string;
  domain: string;
  domains: string[];
  chosen_template: string;
  base_template: string;
  task_hash: string;
}
export interface Expert {
  agent_id: string;
  name: string;
  model: string | null;
  available: boolean;
}
export type Assignment = { task_id: string; agent_ids: string[] };
export type DailyVisit = { date: string } & Record<string, string | number>;
export type SessionDisplay = {
  task_hash: string;
  revision: string;
  response_zh?: string;
  steps: Step[];
};
type Dataset = {
  revision: string;
  categories: { category: string; count: number }[];
};
type State = "running" | "completed" | "failed" | "interrupted" | "cancelled";
type Run = {
  run_id: string;
  state: State;
  created_at: number;
  experts: string[];
  planned: number;
};
export type ToolSpec = {
  name: string;
  model_name: string;
  description: string;
  writes: boolean;
  parameters: {
    properties: Record<string, { type: string }>;
    required?: string[];
  };
};
export type Step = {
  tool: string;
  args: Record<string, string>;
  model_name?: string;
  writes?: boolean;
  rejected?: boolean;
  elapsed_ms?: number;
  output_preview?: string;
  truncated?: boolean;
  deleted?: boolean;
  addresses?: string[];
  matches?: { id: string; address: string; time: string; inbox: boolean }[];
};
export type Attempt = {
  thread_id?: string;
  history_failed?: boolean;
  model_replies?: { message_id?: string; model?: string; tokens?: number }[];
  steps?: Step[];
  verify_seconds?: number;
  attempt_id: string;
  agent_id: string;
  task_id: string;
  repetition: number;
  status?:
    | "running"
    | "verifying"
    | "pass"
    | "fail"
    | "infra_error"
    | "agent_error"
    | "cancelled";
  actions?: string[];
  response?: string;
  response_zh?: string;
  error?: string;
  unwanted_side_effects?: boolean;
  exact_match?: boolean;
  agent_seconds?: number;
  elapsed_seconds?: number;
  tokens?: number;
};
export type Report = {
  state: State;
  dataset: Dataset;
  tasks: Task[];
  experts: Expert[];
  planned: Attempt[];
};

const base = "/admin/agent-eval/workbench";
const runs = base + "/runs";
export const workbenchEvalApi = {
  session: (id: string) =>
    request<SessionDisplay>(base + "/sessions/" + encodeURIComponent(id)),
  analytics: (revision: string) =>
    request<DailyVisit[]>(
      base + "/datasets/" + encodeURIComponent(revision) + "/analytics",
    ),
  dataset: () => request<Dataset>(base + "/datasets"),
  tools: (revision: string) =>
    request<ToolSpec[]>(
      base + "/datasets/" + encodeURIComponent(revision) + "/tools",
    ),
  experts: () => request<Expert[]>(base + "/experts"),
  history: () => request<Run[]>(runs, { cache: "no-store" }),
  tasks: async (revision: string) => {
    const items: Task[] = [];
    for (let page = 1; ; page++) {
      const result = await request<{ items: Task[]; total: number }>(
        `${base}/datasets/${encodeURIComponent(
          revision,
        )}/tasks?page=${page}&page_size=200`,
      );
      items.push(...result.items);
      if (items.length >= result.total) return items;
      if (!result.items.length) throw new Error("Incomplete task list");
    }
  },
  start: (
    revision: string,
    assignments: Assignment[],
    repeat: number,
    concurrency: number,
    timeout: number,
  ) =>
    request<{ run_id: string }>(runs, {
      method: "POST",
      body: JSON.stringify({
        dataset_revision: revision,
        assignments,
        task_ids: assignments.map((item) => item.task_id),
        repeat,
        concurrency,
        timeout_seconds: timeout,
      }),
    }),
  cancel: (id: string) =>
    request<void>(`${runs}/${id}/cancel`, { method: "POST" }),
  report: async (id: string, signal: AbortSignal): Promise<Report> => {
    const snapshot = await request<{
      state: State;
      manifest: string;
      journal: string;
    }>(`${runs}/${id}`, { signal, cache: "no-store" });
    const manifest: Report = JSON.parse(snapshot.manifest);
    const attempts = new Map(
      manifest.planned.map((item) => [item.attempt_id, item]),
    );
    for (const line of snapshot.journal.split("\n")) {
      if (!line) continue;
      const event: Attempt & { step?: Step } = JSON.parse(line);
      const attempt = attempts.get(event.attempt_id)!;
      if (event.step) (attempt.steps ??= []).push(event.step);
      else Object.assign(attempt, event);
    }
    return { ...manifest, state: snapshot.state };
  },
};
