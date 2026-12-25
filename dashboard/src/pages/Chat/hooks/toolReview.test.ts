import { beforeEach, describe, expect, it, vi } from "vitest";
import { toolReviewForSocket } from "./toolReview";
import { modal } from "../../../utils/antdModal";

vi.mock("../../../utils/antdModal", () => ({
  modal: { confirm: vi.fn(() => ({ destroy: vi.fn() })) },
}));

const request = {
  type: "tool_review",
  thread_id: "one",
  review_id: "review",
  agent: "Remote",
  tool: "Shell",
  input: "uname -m",
};
const show = vi.mocked(modal.confirm);
beforeEach(() => show.mockClear());

function setup() {
  const send = vi.fn();
  const ws = { send, readyState: WebSocket.OPEN } as unknown as WebSocket;
  return { send, review: toolReviewForSocket(ws, "one") };
}

describe("live tool review", () => {
  it("ignores other threads and will not answer a withdrawn review", () => {
    const { send, review } = setup();
    review.receive({ ...request, thread_id: "other" });
    expect(show).not.toHaveBeenCalled();
    review.receive(request);
    const dialog = show.mock.results[0].value;
    review.receive({ ...request, type: "tool_review_closed" });
    expect(dialog.destroy).toHaveBeenCalledOnce();
    show.mock.calls[0][0].onOk?.();
    expect(send).not.toHaveBeenCalled();
  });
  it.each([true, false])("sends one explicit decision (%s)", (approved) => {
    const { send, review } = setup();
    review.receive(request);
    const dialog = show.mock.calls[0][0];
    expect(dialog.autoFocusButton).toBe("cancel");
    if (approved) dialog.onOk?.();
    else dialog.onCancel?.();
    dialog.onOk?.();
    expect(send).toHaveBeenCalledOnce();
    expect(JSON.parse(send.mock.calls[0][0])).toEqual({
      type: "tool_review_decision",
      thread_id: "one",
      review_id: "review",
      approved,
    });
  });
  it("drops the decision when its socket closes", () => {
    const { send, review } = setup();
    review.receive(request);
    review.close();
    show.mock.calls[0][0].onOk?.();
    expect(send).not.toHaveBeenCalled();
  });
});

describe("ACP choices from the active engine", () => {
  it.each([
    [
      "SudoCode",
      ["allow_once", "allow_always", "reject_once", "reject_always"],
      true,
    ],
    ["moss-harness", ["allow_once", "reject_once"], false],
  ] as const)(
    "matches %s without importing a broader chat policy",
    async (_, choices, persistent) => {
      const { createElement } = await import("react");
      const { render, cleanup, fireEvent } = await import(
        "@testing-library/react"
      );
      const { send, review } = setup();
      review.receive({ ...request, choices });
      const dialog = show.mock.calls[0][0];
      if (typeof dialog.footer !== "function")
        throw Error("missing review controls");
      const footer = dialog.footer(null, {
        OkBtn: () =>
          createElement("button", { onClick: () => dialog.onOk?.() }, "once"),
        CancelBtn: () =>
          createElement(
            "button",
            { onClick: () => dialog.onCancel?.() },
            "deny",
          ),
      });
      const view = render(createElement("div", {}, footer));
      const buttons = view.getAllByRole("button");
      expect(buttons).toHaveLength(choices.length);
      fireEvent.click(buttons.at(persistent ? -2 : -1)!);
      expect(JSON.parse(send.mock.calls[0][0]).choice).toBe(
        persistent ? "allow_always" : "allow_once",
      );
      cleanup();
    },
  );
});
