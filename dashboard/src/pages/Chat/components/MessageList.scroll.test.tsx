import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ChatMessage } from "../hooks/useChat";
import MessageList from "./MessageList";
import styles from "../index.module.less";

vi.mock("../../../context/AgentContext", () => ({
  useAgent: () => ({ agents: [], activeAgent: null }),
}));
vi.mock("./AssistantTurnView", () => ({ default: () => null }));
vi.mock("./MessageBubble", () => ({ default: () => null }));
vi.mock("./TurnTimelineRail", () => ({ default: () => null }));
vi.mock("../hooks/chatStore", () => ({ hasLiveSocket: () => false }));

describe("MessageList scroll button", () => {
  it("labels only reply content that arrived since the user saw the bottom", async () => {
    const user: ChatMessage = {
      id: "question",
      role: "user",
      content: "Question",
      timestamp: 1,
    };
    const reply: ChatMessage = {
      id: "reply",
      role: "assistant",
      content: "First",
      timestamp: 2,
    };
    const { container, rerender } = render(
      <MessageList messages={[user, reply]} isStreaming />,
    );
    const scroller = container.querySelector<HTMLDivElement>(
      `.${styles.messageList}`,
    )!;
    Object.defineProperties(scroller, {
      scrollHeight: { value: 1000 },
      clientHeight: { value: 200 },
    });
    const end = scroller.querySelector<HTMLDivElement>(
      'div[aria-hidden="true"]',
    )!;
    end.scrollIntoView = vi.fn();
    const scrollTo = (top: number) => {
      scroller.scrollTop = top;
      fireEvent.scroll(scroller);
    };
    const scrollUp = () => {
      fireEvent.wheel(scroller, { deltaY: -80 });
      scrollTo(560);
    };

    scrollTo(800);
    scrollUp();
    expect(
      screen.getByRole("button", { name: "chat.scrollToBottom" }),
    ).toBeVisible();

    const updated = { ...reply, content: "Later" };
    rerender(<MessageList messages={[user, updated]} isStreaming />);
    expect(screen.getByRole("button", { name: "有新回复" })).toBeVisible();

    scrollTo(800);
    expect(screen.queryByRole("button")).toBeNull();
    scrollUp();
    expect(
      screen.getByRole("button", { name: "chat.scrollToBottom" }),
    ).toBeVisible();

    rerender(
      <MessageList
        messages={[user, { ...updated, content: "Final", status: "done" }]}
        isStreaming={false}
      />,
    );
    expect(screen.getByRole("button", { name: "有新回复" })).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "有新回复" }));
    expect(screen.queryByRole("button")).toBeNull();
    await waitFor(() => expect(end.scrollIntoView).toHaveBeenCalled());
  });
});
