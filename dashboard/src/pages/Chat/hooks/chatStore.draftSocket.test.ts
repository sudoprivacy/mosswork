import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  prepareDraftConnection,
  discardDraftConnection,
  takeDraftConnection,
} from "../../../api/modules/wsChat";
import { removeSession, sendTurn } from "./chatStore";

const thread = "test-draft-socket";

class Socket {
  static OPEN = 1;
  static sockets: Socket[] = [];
  readyState = 0;
  sent: string[] = [];
  onopen?: () => void;
  onmessage?: (event: { data: string }) => void;
  onclose?: () => void;
  constructor(readonly url: string) {
    Socket.sockets.push(this);
  }
  open() {
    this.readyState = Socket.OPEN;
    this.onopen?.();
  }
  send(data: string) {
    this.sent.push(data);
  }
  close() {
    this.readyState = 3;
    this.onclose?.();
  }
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", Socket);
  Socket.sockets = [];
  sessionStorage.setItem("auth_token", "test-session");
});

afterEach(() => {
  discardDraftConnection(thread);
  removeSession(thread);
  sessionStorage.removeItem("auth_token");
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it.each([true, false])(
  "sends exactly one turn on the original socket (already open: %s)",
  async (alreadyOpen) => {
    prepareDraftConnection("agent", thread);
    prepareDraftConnection("agent", thread);
    const [socket] = Socket.sockets;
    if (alreadyOpen) socket.open();
    expect(socket.sent).toEqual([]);
    const turn = sendTurn(
      thread,
      "test message",
      "agent",
      "",
      undefined,
      undefined,
      null,
      thread,
    );
    await Promise.resolve();
    if (!alreadyOpen) socket.open();
    expect(Socket.sockets).toHaveLength(1);
    expect(socket.sent.map((frame) => JSON.parse(frame).type)).toEqual([
      "user_turn",
    ]);
    socket.onmessage?.({ data: JSON.stringify({ type: "done" }) });
    await turn;
  },
);

it("discards abandoned drafts, changed credentials and mismatched thread or agent", () => {
  for (const [agent, target, token] of [
    ["agent", "another-thread", "test-session"],
    ["another-agent", thread, "test-session"],
    ["agent", thread, "different-session"],
  ]) {
    sessionStorage.setItem("auth_token", "test-session");
    prepareDraftConnection("agent", thread);
    const socket = Socket.sockets.at(-1)!;
    sessionStorage.setItem("auth_token", token);
    expect(takeDraftConnection(agent, target)).toBeNull();
    expect(socket.readyState).toBe(3);
    expect(socket.sent).toEqual([]);
  }
  prepareDraftConnection("agent", thread);
  vi.advanceTimersByTime(31_000);
  expect(takeDraftConnection("agent", thread)).toBeNull();
  expect(Socket.sockets.at(-1)!.sent).toEqual([]);
});

it("keeps a slowly opened unused socket for 30 seconds after the handshake", () => {
  prepareDraftConnection("agent", thread);
  const socket = Socket.sockets[0];
  vi.advanceTimersByTime(28_000);
  socket.open();
  vi.advanceTimersByTime(29_000);
  expect(socket.readyState).toBe(Socket.OPEN);
  vi.advanceTimersByTime(1_001);
  expect(socket.readyState).toBe(3);
  expect(socket.sent).toEqual([]);
});
