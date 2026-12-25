import { request } from "../request";

export type MonitoringWindow = "1h" | "6h" | "24h";
export type WorkerCapacity = {
  node_id: string;
  state: string;
  updated_at: number;
  lease_until: number;
  sandbox_slots: number | null;
  reserved_slots: number;
  remaining_slots: number | null;
  per_sandbox_bytes: number | null;
  new_sandbox_estimate: number | null;
  limit_reason: string | null;
  occupants:
    | {
        agent_id: string;
        container_name: string;
        name: string | null;
        memory_bytes: number;
      }[]
    | null;
};

export type Capacity = {
  as_of: number;
  additional_sandbox_limit: number | null;
  tracking_state: "active" | "untracked" | "uninitialized";
  shared_budget: {
    limit_bytes: number;
    reserved_bytes: number;
    default_per_sandbox_bytes: number;
    remaining_bytes: number;
  } | null;
  nodes: WorkerCapacity[];
};

export type ResourceSeries = {
  state: "available" | "unconfigured" | "unavailable";
  source?: "prometheus" | "local";
  end: number;
  step: number;
  series: Record<
    string,
    {
      points: [number, number][];
      sampled_at: number | null;
      state: "fresh" | "stale" | "missing" | "unavailable";
    }
  >;
};

export const resourceMonitoringApi = {
  capacity: () => request<Capacity>("/monitoring/capacity"),
  series: (nodeId: string, window: MonitoringWindow) => {
    const params = new URLSearchParams({ node_id: nodeId, window });
    return request<ResourceSeries>(`/monitoring/timeseries?${params}`);
  },
};
