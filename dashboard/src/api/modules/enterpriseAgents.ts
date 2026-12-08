import { request } from "../request";

export function isEnterpriseAgentId(id: string | null | undefined): boolean {
  return /^enterprise-\d+$/.test(id ?? "");
}

export interface EnterpriseAgent {
  id: number;
  name: string;
  description: string;
  version: number;
  can_run: boolean;
}
export interface EnterpriseTurn {
  id: string;
  session: string;
  question: string;
  answer: string;
  status: string;
  version: number;
}

export const enterpriseAgentsApi = {
  list: () => request<{ agents: EnterpriseAgent[] }>("/enterprise-agents"),
  history: (id: number) =>
    request<{ turns: EnterpriseTurn[] }>(`/enterprise-agents/${id}/history`),
  send: (id: number, key: string, question: string, session?: string) =>
    request<{ session: string }>(`/enterprise-agents/${id}/turn`, {
      method: "POST",
      body: JSON.stringify({ key, question, session }),
    }),
};
