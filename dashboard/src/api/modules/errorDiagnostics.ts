import { request } from "../request";

export interface ServerDiagnostic {
  cursor: number;
  request_id?: string | null;
  thread_id?: string | null;
  task_id?: string | null;
  run_id?: string | null;
  timestamp: number;
  logger: string;
  level: string;
  text: string;
  truncated: boolean;
}

export const ERROR_DIAGNOSTICS_PAGE_SIZE = 20;

export function getErrorDiagnostics(before?: number, identifier = "") {
  const query = new URLSearchParams({
    limit: String(ERROR_DIAGNOSTICS_PAGE_SIZE),
  });
  if (before) query.set("before", String(before));
  if (identifier) query.set("identifier", identifier);
  return request<ServerDiagnostic[]>(`/health/errors?${query}`);
}
