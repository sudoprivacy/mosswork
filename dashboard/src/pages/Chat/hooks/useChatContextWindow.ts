import { useMemo } from "react";
import type { ResolvedModel, TokenUsage } from "../../../api/types";
import { modelOptionValue, modelRef } from "../../../utils/modelOptions";
import type { ChatMessage } from "./useChat";
import { readContextBreakdown } from "../utils/contextUsage";

function readPositiveNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value) && value > 0) {
    return value;
  }
  if (typeof value === "string" && value.trim()) {
    const n = Number(value);
    if (Number.isFinite(n) && n > 0) return n;
  }
  return null;
}

/** Ring label: never round a real occupancy down to 0% against a large window. */
export function contextUsedPercent(used: number, max: number): number {
  if (max <= 0 || used <= 0) return 0;
  const pct = Math.round(Math.min(used / max, 1) * 100);
  return pct === 0 ? 1 : pct;
}

function usageContextInput(
  usage: TokenUsage | null | undefined,
): number | null {
  if (!usage) return null;
  // Prefer last model-call size (context fullness), not turn-summed billing.
  const last = usage.last_input_tokens;
  if (typeof last === "number" && last > 0) return last;
  const input = readPositiveNumber(usage.input_tokens);
  if (input != null) return input;
  return readPositiveNumber(usage.prompt_tokens);
}

function modelContextWindow(m: ResolvedModel | undefined): number | null {
  if (!m) return null;
  return (
    readPositiveNumber(m.context_window) ??
    readPositiveNumber(m.contextWindow) ??
    readPositiveNumber(m.max_input_tokens)
  );
}

export function useChatContextWindow(
  messages: ChatMessage[],
  contextUsage: TokenUsage | null | undefined,
  selectedModel: string | null,
  availableModels: ResolvedModel[],
  agentDefaultModel?: string | null,
  /** Global preferred model (settings active-model) used when composer is Auto. */
  activeModelRef?: string | null,
) {
  const contextMaxTokens = useMemo(() => {
    const find = (ref: string | null | undefined) =>
      availableModels.find((model) => modelOptionValue(model) === ref?.trim());
    const model = selectedModel
      ? find(selectedModel)
      : find(agentDefaultModel) ?? find(activeModelRef) ?? availableModels[0];
    return modelContextWindow(model) ?? 0;
  }, [selectedModel, availableModels, agentDefaultModel, activeModelRef]);

  const contextUsedTokens = useMemo(() => {
    const fromStream = usageContextInput(contextUsage);
    if (fromStream != null) return fromStream;
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      const fromMsg = usageContextInput(messages[i].usage);
      if (fromMsg != null) return fromMsg;
    }
    return null;
  }, [contextUsage, messages]);

  const contextBreakdown = useMemo(
    () => readContextBreakdown(contextUsage?.context_usage, contextMaxTokens),
    [contextUsage, contextMaxTokens],
  );

  return { contextMaxTokens, contextUsedTokens, contextBreakdown };
}

/** Build ``provider/model`` ref from an active-model API payload. */
export function activeModelToRef(
  active: { provider_name?: string; model?: string } | null | undefined,
): string | null {
  const provider = (active?.provider_name || "").trim();
  const model = (active?.model || "").trim();
  if (!provider || !model) return null;
  return modelRef(provider, model);
}
