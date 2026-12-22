import { request } from "../request";

export interface ExecutionNode {
  node_id: string;
  incarnation: string;
  role: string;
  state: string;
  origin: string | null;
  address: string | null;
  lease_until: number;
  updated_at: number;
  running_slots: number;
  sandbox_slots: number;
  tasks_per_sandbox: number;
  sandbox_memory_bytes: number;
  sandbox_memory_used_bytes: number;
  sandbox_memory_limit_bytes: number;
  running_count: number;
  executing_count: number;
  awaiting_approval_count: number;
  cancel_requested_count: number;
  unknown_held_count: number;
  unknown_released_count: number;
  saturated_agent_count: number;
  cluster_running_limit: number;
  cluster_running_count: number;
  cluster_memory_limit_bytes: number;
  configured_running_slots?: number;
  configured_memory_bytes?: number;
  sandbox_nano_cpus?: number;
  sandbox_pids_limit?: number;
  sandbox_usage_bytes?: number;
  sandbox_sampled_at?: number;
  sandbox_count: number;
  employee_count: number;
  workspace_count: number;
  queued_count: number;
  oldest_queued_at: number | null;
}

export interface NodeWorkspace {
  agent_id: string;
  user_id: number;
  instance_id: number;
  node_id: string;
  version: number;
  state: string;
  volume_name: string | null;
}

export interface NodeRun {
  run_id: string;
  user_id: number;
  agent_id: string;
  state: string;
  updated_at: number;
}

interface RunReview {
  run: NodeRun & {
    thread_id: string;
    node_id: string | null;
    incarnation: string | null;
  };
  models: { reservation_id: string; provider: string; state: string }[];
  tools: { operation_id: string; device_id: string; state: string }[];
  last_checkpoint: string | null;
}

const prefix = "/admin/execution-nodes";
const reviewPath = (node: string) =>
  `${prefix}/${encodeURIComponent(node)}/review`;

export const executionNodesApi = {
  list: () => request<{ nodes: ExecutionNode[] }>(prefix),
  review: (node: string) =>
    request<{ workspaces: NodeWorkspace[]; runs: NodeRun[] }>(reviewPath(node)),
  run: (node: string, runId: string) =>
    request<RunReview>(`${reviewPath(node)}/${encodeURIComponent(runId)}`),
};
