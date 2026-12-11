import type { TFunction } from "i18next";
import { isRequestErrorInCurrentView } from "../api/diagnosticRequest";
import { apiErrorMessage } from "./apiError";
import {
  isUiContextCurrent,
  onUiContextLeave,
  type UiContext,
} from "./uiContext";

import { message } from "@/utils/antdMessage";

const apiErrorToast = "api-request-error";
let visibleError: { content: string; unsubscribe?: () => void } | undefined;

export function clearApiErrorToast(): void {
  visibleError?.unsubscribe?.();
  visibleError = undefined;
  message.destroy(apiErrorToast);
}

/** Show an API error toast with optional i18n fallback and code translation. */
export function showApiError(
  error: unknown,
  fallback: string,
  t?: TFunction,
  context?: UiContext,
): void {
  if (
    (context && !isUiContextCurrent(context)) ||
    !isRequestErrorInCurrentView(error) ||
    (error instanceof Error && error.name === "AbortError")
  )
    return;
  const content = apiErrorMessage(error, fallback, t);
  if (visibleError?.content === content) return;
  visibleError?.unsubscribe?.();
  const toast = {
    content,
    unsubscribe: context && onUiContextLeave(context, clearApiErrorToast),
  };
  visibleError = toast;
  void message.error({
    key: apiErrorToast,
    content,
    onClose: () => {
      toast.unsubscribe?.();
      if (visibleError === toast) visibleError = undefined;
    },
  });
}
