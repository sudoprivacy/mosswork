/** Preserve the caller stack even when page code catches an API failure. */
const callers = new WeakMap<Response, Error>();

export async function diagnosticFetch(
  url: string,
  options: RequestInit,
): Promise<Response> {
  const caller = new Error(
    `API request initiated here: ${options.method ?? "GET"} ${
      url.split("?")[0]
    }`,
  );
  try {
    const response = await fetch(url, options);
    callers.set(response, caller);
    return response;
  } catch (cause) {
    // User cancellation is expected; a TimeoutError is still a diagnostic failure.
    if (
      cause instanceof DOMException &&
      cause.name === "AbortError" &&
      options.signal?.aborted
    )
      throw cause;
    console.error("[API transport failure]", caller, cause);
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
    console.error("[API response body failure]", callers.get(response), cause);
    throw cause;
  }
}

export function diagnosticHttpError(
  response: Response,
  text: string,
  caller?: Error,
): Error {
  const error = new Error(
    `Request failed: ${response.status} ${response.statusText}${
      text ? ` - ${text}` : ""
    }`,
  );
  // Surface the server's localized message (error envelope) without changing
  // the legacy message format; consumers opt in via serverMessage.
  try {
    const parsed = JSON.parse(text) as { error?: { message?: string } };
    if (parsed?.error?.message) {
      (error as Error & { serverMessage?: string }).serverMessage =
        parsed.error.message;
    }
  } catch {
    /* non-JSON body — nothing to surface */
  }
  const source = caller ?? callers.get(response);
  if (source) Object.defineProperty(error, "cause", { value: source });
  const requestId =
    response.headers.get("X-mosswork-Request-Id") ||
    response.headers.get("X-Request-Id") ||
    "";
  console.error(`[API HTTP failure] request_id=${requestId}`, error);
  return error;
}
