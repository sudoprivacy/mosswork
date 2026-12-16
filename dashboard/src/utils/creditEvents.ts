/** Fired when a chat turn finishes so the wallet badge can reload. */
export const CREDITS_CHANGED_EVENT = "mosswork:credits-changed";

export function notifyCreditsChanged(): void {
  window.dispatchEvent(new Event(CREDITS_CHANGED_EVENT));
}

export const CREDIT_REQUIRED_EVENT = "mosswork:credit-required";
export function notifyCreditFailure(text: string) {
  if (!/CREDIT_(HOLD_INSUFFICIENT|EXHAUSTED)/i.test(text)) return;
  let details = {};
  try {
    details = JSON.parse(text)?.error?.details ?? {};
  } catch {
    /* Streams can report only the error code. */
  }
  window.dispatchEvent(
    new CustomEvent(CREDIT_REQUIRED_EVENT, { detail: details }),
  );
}
