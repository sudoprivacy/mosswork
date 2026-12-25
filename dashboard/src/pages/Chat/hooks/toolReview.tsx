import { Button, Flex } from "antd";
import i18n from "../../../i18n";
import { modal } from "../../../utils/antdModal";

// Never treat a tool's input as Markdown, terminal escapes, or markup.
function literal(text: string) {
  return text.replace(/[\p{Cf}\p{Cc}]/gu, (value) =>
    value === "\n"
      ? value
      : "\\u" + value.charCodeAt(0).toString(16).padStart(4, "0"),
  );
}

export function toolReviewForSocket(ws: WebSocket, thread: string) {
  let active: { id: string; destroy: () => void } | undefined;
  const close = () => {
    active?.destroy();
    active = undefined;
  };

  function receive(frame: Record<string, unknown>) {
    const id = frame.review_id;
    if (frame.type === "tool_review_closed") {
      if (active && active.id === id && frame.thread_id === thread) close();
      return true;
    }
    if (frame.type !== "tool_review") return false;
    const { agent, tool, input } = frame;
    if (
      active ||
      frame.thread_id !== thread ||
      typeof id !== "string" ||
      typeof agent !== "string" ||
      typeof tool !== "string" ||
      typeof input !== "string"
    )
      return true;
    const choices = Array.isArray(frame.choices) ? frame.choices : null;
    const offered = (choice: string) =>
      choices
        ? choices.includes(choice)
        : ["allow_once", "reject_once"].includes(choice);
    function decide(choice: string | null) {
      if (!active || active.id !== id || ws.readyState !== WebSocket.OPEN)
        return;
      active = undefined;
      ws.send(
        JSON.stringify({
          type: "tool_review_decision",
          thread_id: thread,
          review_id: id,
          ...(choices ? { choice } : { approved: choice === "allow_once" }),
        }),
      );
    }
    const dialog = modal.confirm({
      width: 640,
      title: i18n.t("chat.reviewTool"),
      content: (
        <>
          <p>
            {literal(agent)} · {literal(tool)}
          </p>
          <pre
            style={{
              whiteSpace: "pre-wrap",
              overflowWrap: "anywhere",
              maxHeight: "45vh",
              overflow: "auto",
            }}
          >
            {literal(input)}
          </pre>
          <p>{i18n.t("chat.reviewToolScope")}</p>
          {(offered("allow_always") || offered("reject_always")) && (
            <p>{i18n.t("chat.reviewAlwaysScope")}</p>
          )}
        </>
      ),
      footer: (_, { OkBtn, CancelBtn }) => (
        <Flex wrap gap="small" justify="end">
          {offered("reject_always") && (
            <Button
              danger
              onClick={() => {
                decide("reject_always");
                dialog.destroy();
              }}
            >
              {i18n.t("chat.rejectToolAlways")}
            </Button>
          )}
          <CancelBtn />
          {offered("allow_always") && (
            <Button
              onClick={() => {
                decide("allow_always");
                dialog.destroy();
              }}
            >
              {i18n.t("chat.allowToolAlways")}
            </Button>
          )}
          {offered("allow_once") && <OkBtn />}
        </Flex>
      ),
      okText: i18n.t("chat.allowToolOnce"),
      cancelText: i18n.t("chat.rejectTool"),
      autoFocusButton: "cancel",
      maskClosable: false,
      onOk: () => decide("allow_once"),
      onCancel: () => decide(offered("reject_once") ? "reject_once" : null),
    });
    active = { id, destroy: dialog.destroy };
    return true;
  }
  return { receive, close };
}
