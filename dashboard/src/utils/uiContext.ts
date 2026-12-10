export interface UiContext {
  readonly page: AbortSignal;
  readonly component?: AbortSignal;
  readonly href?: string;
  readonly key?: unknown;
}

let page = new AbortController();

export function leaveUiContext(): void {
  const previous = page;
  page = new AbortController();
  previous.abort();
}

export function captureUiContext(component?: AbortSignal): UiContext {
  return {
    page: page.signal,
    component,
    href: typeof window === "undefined" ? undefined : window.location.href,
    key: typeof window === "undefined" ? undefined : window.history.state?.key,
  };
}

export function isUiContextCurrent(context: UiContext): boolean {
  return (
    !context.page.aborted &&
    !context.component?.aborted &&
    (typeof window === "undefined" ||
      (context.href === window.location.href &&
        context.key === window.history.state?.key))
  );
}

export function onUiContextLeave(context: UiContext, callback: () => void) {
  context.page.addEventListener("abort", callback);
  context.component?.addEventListener("abort", callback);
  return () => {
    context.page.removeEventListener("abort", callback);
    context.component?.removeEventListener("abort", callback);
  };
}
