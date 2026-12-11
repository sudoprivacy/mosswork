import { createOperationId } from "../utils/operationId";
import {
  captureUiContext,
  isUiContextCurrent,
  type UiContext,
} from "../utils/uiContext";

/** Preserve the caller stack even when page code catches an API failure. */
const callers = new WeakMap<Response, Error>();
export const REQUEST_ID_HEADER = "X-mosswork-Request-Id";
const requestIds = new WeakMap<Error, string>();
const requestViews = new WeakMap<object, UiContext>();

export function captureRequestCaller(
  message: string,
  requestId: string,
): Error {
  const caller = new Error(message);
  requestIds.set(caller, requestId);
  requestViews.set(caller, captureUiContext());
  return caller;
}

export function inheritRequestView(
  error: unknown,
  caller: Error | undefined,
): void {
  const view = caller && requestViews.get(caller);
  if (view && error && typeof error === "object") requestViews.set(error, view);
}

export function inheritResponseView<T extends Error>(
  error: T,
  response: Response,
  caller?: Error,
): T {
  inheritRequestView(error, caller ?? callers.get(response));
  return error;
}

export function isRequestErrorInCurrentView(error: unknown): boolean {
  if (!error || typeof error !== "object" || typeof window === "undefined")
    return true;
  const view = requestViews.get(error);
  return !view || isUiContextCurrent(view);
}

interface DiagnosticHttpFailure extends Error {
  serverMessage?: string;
  errorCode?: string;
  requestId?: string;
}

export async function diagnosticFetch(
  url: string,
  options: RequestInit,
): Promise<Response> {
  const headers = new Headers(options.headers);
  const inherited = headers.get(REQUEST_ID_HEADER);
  const requestId = inherited || createOperationId();
  if (!inherited) {
    headers.set(REQUEST_ID_HEADER, requestId);
    const original = options.headers;
    options = {
      ...options,
      headers:
        original instanceof Headers || Array.isArray(original)
          ? headers
          : { ...original, [REQUEST_ID_HEADER]: requestId },
    };
  }
  const caller = captureRequestCaller(
    `API request initiated here: ${options.method ?? "GET"} ${
      url.split("?")[0]
    }`,
    requestId,
  );
  try {
    const response = await fetch(url, options);
    callers.set(response, caller);
    return response;
  } catch (cause) {
    inheritRequestView(cause, caller);
    // User cancellation is expected; a TimeoutError is still a diagnostic failure.
    if (
      cause instanceof DOMException &&
      cause.name === "AbortError" &&
      options.signal?.aborted
    )
      throw cause;
    console.error(
      `[API transport failure] request_id=${requestId}`,
      caller,
      cause,
    );
    throw cause;
  }
}

export async function diagnosticBody<T>(
  response: Response,
  read: () => Promise<T>,
): Promise<T> {
  try {
    return await read();
  } catch (cause) {
    inheritRequestView(cause, callers.get(response));
    const source = callers.get(response);
    const requestId =
      response.headers.get(REQUEST_ID_HEADER) ||
      (source && requestIds.get(source));
    console.error(
      `[API response body failure] request_id=${requestId ?? ""}`,
      source,
      cause,
    );
    throw cause;
  }
}

export function diagnosticHttpError(
  response: Response,
  text: string,
  caller?: Error,
): DiagnosticHttpFailure {
  const error: DiagnosticHttpFailure = new Error(
    `Request failed: ${response.status} ${response.statusText}${
      text ? ` - ${text}` : ""
    }`,
  );
  // Surface the server's localized message (error envelope) without changing
  // the legacy message format; consumers opt in via serverMessage.
  try {
    const payload = JSON.parse(text)?.error;
    if (typeof payload?.message === "string")
      error.serverMessage = payload.message;
    if (typeof payload?.code === "string") error.errorCode = payload.code;
  } catch {
    /* non-JSON body — nothing to surface */
  }
  const source = caller ?? callers.get(response);
  if (source) Object.defineProperty(error, "cause", { value: source });
  inheritRequestView(error, source);
  error.requestId =
    response.headers.get(REQUEST_ID_HEADER) ||
    response.headers.get("X-Request-Id") ||
    (source && requestIds.get(source)) ||
    "";
  console.error(`[API HTTP failure] request_id=${error.requestId}`, error);
  return error;
}
