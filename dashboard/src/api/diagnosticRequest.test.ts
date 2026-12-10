import { afterEach, describe, expect, it, vi } from "vitest";
import { diagnosticFetch, diagnosticHttpError } from "./diagnosticRequest";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("API diagnostics", () => {
  it("logs caught HTTP failures with the request id and initiating stack", async () => {
    const output = vi.spyOn(console, "error").mockImplementation(() => {});
    const response = new Response('{"error":{"code":"INTERNAL_ERROR"}}', {
      status: 500,
      headers: { "X-mosswork-Request-Id": "request-1" },
    });
    const fetch = vi.fn().mockResolvedValue(response);
    vi.stubGlobal("fetch", fetch);
    const result = await diagnosticFetch("/api/test", {
      headers: { "X-mosswork-Request-Id": "request-1" },
    });
    expect(
      new Headers(fetch.mock.calls[0][1].headers).get("X-mosswork-Request-Id"),
    ).toBe("request-1");
    const error = diagnosticHttpError(result, await result.text());
    expect(error.message).toContain("INTERNAL_ERROR");
    expect(error).toMatchObject({
      errorCode: "INTERNAL_ERROR",
      requestId: "request-1",
    });
    expect((error as Error & { cause: Error }).cause.stack).toContain(
      "API request initiated here",
    );
    expect(output).toHaveBeenCalledWith(
      expect.stringContaining("request-1"),
      error,
    );
  });

  it("logs transport timeouts but preserves the original exception", async () => {
    const output = vi.spyOn(console, "error").mockImplementation(() => {});
    const timeout = new DOMException("read timed out", "TimeoutError");
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(timeout));
    await expect(diagnosticFetch("/api/test", {})).rejects.toBe(timeout);
    expect(output).toHaveBeenCalledWith(
      expect.stringMatching(/^\[API transport failure\] request_id=[\w-]+$/),
      expect.any(Error),
      timeout,
    );
  });

  it("does not report caller cancellation as a timeout", async () => {
    const output = vi.spyOn(console, "error").mockImplementation(() => {});
    const controller = new AbortController();
    controller.abort();
    const cancelled = new DOMException("cancelled", "AbortError");
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(cancelled));
    await expect(
      diagnosticFetch("/api/test", { signal: controller.signal }),
    ).rejects.toBe(cancelled);
    expect(output).not.toHaveBeenCalled();
  });
});
