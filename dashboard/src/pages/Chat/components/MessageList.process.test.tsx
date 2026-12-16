import { render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { ChatMessage } from "../hooks/useChat";
import MessageList from "./MessageList";

vi.mock("../../../context/AgentContext", () => ({
  useAgent: () => ({ agents: [], activeAgent: null }),
}));
vi.mock("./MessageBubble", () => ({
  default: () => null,
  ToolDetailsInline: () => null,
}));
vi.mock("./TurnTimelineRail", () => ({ default: () => null }));

it("keeps earlier tool summaries completed while the same speaker generates", () => {
  const messages: ChatMessage[] = [1, 2].flatMap((round) => [
    {
      id: `user-${round}`,
      role: "user" as const,
      content: "Question",
      timestamp: round * 2,
    },
    {
      id: `tool-${round}`,
      role: "assistant" as const,
      content: "",
      timestamp: round * 2 + 1,
      status: "done" as const,
      speakerAgentId: "speaker",
      toolData: { name: "execute", arguments: "{}", output: "Done" },
    },
  ]);

  const { rerender } = render(
    <MessageList messages={messages} liveSpeakers={["speaker"]} />,
  );

  expect(screen.getByText("已调用 1 次工具")).toBeVisible();
  expect(screen.getByText("整理结果中")).toBeVisible();

  rerender(<MessageList messages={messages} />);

  expect(screen.queryByText("整理结果中")).toBeNull();
  expect(screen.getAllByText("已调用 1 次工具")).toHaveLength(2);
});
