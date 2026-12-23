import { request } from "../request";
import type { LocalizedText } from "../../utils/localizedText";

/** Enterprise review notice served alongside the welcome message. */
export interface ReviewNotice {
  enabled: boolean;
  notice?: LocalizedText;
  effective_at?: string;
  earliest_from?: string;
  effective_display?: string;
  earliest_display?: string;
  tz_name?: string;
  contact?: string;
  policy_version?: number;
}

export interface ChatWelcomeResponse {
  welcome_message?: LocalizedText;
  quick_prompts?: Array<{
    title: LocalizedText;
    description: LocalizedText;
    prompt: LocalizedText;
    color?: string;
    icon_name?: string | null;
    expert?: string;
    agent_id?: string;
  }>;
  task_examples?: { zh?: string[]; en?: string[] } | null;
  review_notice?: ReviewNotice;
}

export const agentChatApi = {
  welcome: (agentId: string) =>
    request<ChatWelcomeResponse>(
      `/agents/${encodeURIComponent(agentId)}/chat/welcome`,
    ),

  polish: (agentId: string, text: string, defaultModel?: string | null) =>
    request<{ text: string }>(
      `/agents/${encodeURIComponent(agentId)}/chat/polish`,
      {
        method: "POST",
        body: JSON.stringify({
          text,
          ...(defaultModel ? { default_model: defaultModel } : {}),
        }),
      },
    ),
};
