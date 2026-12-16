import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { request } from "../../api/request";
import { CanonicalConversations } from "./CanonicalConversations";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("../../api/request", () => ({
  request: vi.fn(),
  getAuthToken: () => undefined,
}));

afterEach(() => vi.unstubAllGlobals());

it("switches authorized Agents and loads each original conversation in its own socket", async () => {
  vi.mocked(request).mockResolvedValue([
    {
      agent_id: "local",
      agent_name: "Local expert",
      thread_id: "local-thread",
      title: "Local conversation",
    },
    {
      agent_id: "managed:node",
      agent_name: "SG04",
      thread_id: "managed-thread",
      title: "Nexus conversation",
    },
  ]);
  const sockets: Socket[] = [];
  class Socket {
    onopen?: () => void;
    readonly send = vi.fn();
    readonly close = vi.fn();
    constructor(readonly url: string) {
      sockets.push(this);
    }
  }
  vi.stubGlobal("WebSocket", Socket);

  render(<CanonicalConversations />);
  fireEvent.click(
    await screen.findByRole("button", { name: "Local conversation" }),
  );
  await waitFor(() => expect(sockets).toHaveLength(1));
  act(() => sockets[0].onopen?.());
  expect(sockets[0].url).toContain("/api/agents/local/chat/ws");
  expect(JSON.parse(sockets[0].send.mock.calls[0][0])).toMatchObject({
    type: "history",
    thread_id: "local-thread",
  });

  fireEvent.mouseDown(
    screen.getByRole("combobox", { name: "agentSelector.label" }),
  );
  fireEvent.click(await screen.findByText("SG04"));
  fireEvent.click(
    await screen.findByRole("button", { name: "Nexus conversation" }),
  );
  await waitFor(() => expect(sockets).toHaveLength(2));
  act(() => sockets[1].onopen?.());
  expect(sockets[0].close).toHaveBeenCalled();
  expect(sockets[1].url).toContain("/api/agents/managed%3Anode/chat/ws");
  expect(JSON.parse(sockets[1].send.mock.calls[0][0])).toMatchObject({
    type: "history",
    thread_id: "managed-thread",
  });
});
