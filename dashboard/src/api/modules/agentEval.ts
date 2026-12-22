import { request, requestBlob } from "../request";

export type EvaluationSuite = "quick" | "full";
type RunReference = { run_id: string };
export type RunSnapshot = RunReference & {
  state: "running" | "completed" | "failed" | "interrupted";
  manifest: string | null;
  journal: string | null;
};

const runs = "/admin/agent-eval/runs";

export const agentEvalApi = {
  latest: () =>
    request<RunReference | null>(runs + "/latest", { cache: "no-store" }),
  start: (model: string, suite: EvaluationSuite) =>
    request<RunReference>(runs, {
      method: "POST",
      body: JSON.stringify({ model, suite }),
    }),
  status: (id: string, signal: AbortSignal) =>
    request<RunSnapshot>(`${runs}/${encodeURIComponent(id)}`, {
      signal,
      cache: "no-store",
    }),
  file: async (id: string, path: string) => {
    const name = path.split("/").at(-1) ?? "artifact";
    const route = path.split("/").map(encodeURIComponent).join("/");
    const blob = await requestBlob(
      `${runs}/${encodeURIComponent(id)}/files/${route}`,
    );
    return new File([blob], name, { type: blob.type });
  },
};
