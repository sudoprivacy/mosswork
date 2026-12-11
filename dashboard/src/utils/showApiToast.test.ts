import { afterEach, expect, it, vi } from "vitest";
import { diagnosticFetch, diagnosticHttpError } from "../api/diagnosticRequest";
import { clearApiErrorToast, showApiError } from "./showApiToast";
import { captureUiContext, leaveUiContext } from "./uiContext";

const { toast } = vi.hoisted(() => ({
  toast: { destroy: vi.fn(), error: vi.fn() },
}));
vi.mock("@/utils/antdMessage", () => ({ message: toast }));

afterEach(() => {
  clearApiErrorToast();
  vi.clearAllMocks();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("keeps a failed request in the page that started it and coalesces repeats", async () => {
  const original = { url: window.location.href, state: window.history.state };
  vi.spyOn(console, "error").mockImplementation(() => {});
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json(
        {
          error: { code: "FORBIDDEN", message: "Access expired." },
        },
        { status: 403 },
      ),
    ),
  );
  try {
    window.history.replaceState({ key: "source" }, "", "/settings/workspace");
    const pending = diagnosticFetch("/api/probe", { method: "POST" });
    window.history.replaceState({ key: "destination" }, "", "/chat");
    leaveUiContext();
    window.history.replaceState({ key: "source" }, "", "/settings/workspace");
    leaveUiContext();
    const late = await pending;
    showApiError(
      diagnosticHttpError(late, await late.text()),
      "Request failed",
    );
    expect(toast.error).not.toHaveBeenCalled();

    const response = await diagnosticFetch("/api/probe", { method: "POST" });
    const error = diagnosticHttpError(response, await response.text());
    showApiError(error, "Request failed");
    showApiError(error, "Request failed");
    expect(toast.error).toHaveBeenCalledOnce();
    expect(toast.error).toHaveBeenCalledWith(
      expect.objectContaining({ content: "Access expired." }),
    );
  } finally {
    window.history.replaceState(original.state, "", original.url);
  }
});

it("drops pending errors and dismisses visible errors when their panel closes", () => {
  const panel = new AbortController();
  const context = captureUiContext(panel.signal);
  showApiError(undefined, "Visible error", undefined, context);
  expect(toast.error).toHaveBeenCalledOnce();
  panel.abort();
  expect(toast.destroy).toHaveBeenCalledWith("api-request-error");
  showApiError(undefined, "Late error", undefined, context);
  expect(toast.error).toHaveBeenCalledOnce();
});
