import { getAuthToken } from "../request";

export function buildDashboardChatWsUrl(agentId: string): string {
  const token = getAuthToken();
  const protocol = window.location.protocol === "https:" ? "wss" : "ws";
  const encoded = encodeURIComponent(agentId);
  const base = `${protocol}://${window.location.host}/api/agents/${encoded}/chat/ws`;
  const params = new URLSearchParams({ state_view: "usage" });
  if (token) params.set("token", token);
  return `${base}?${params.toString()}`;
}

// An unsubmitted draft may pay for the handshake, but it never sends a frame.
// Keep at most one unused socket per tab and claim it only for its original
// thread and authenticated URL. A closed or expired socket uses normal dialing.
let draftConnection: {
  socket: WebSocket;
  thread: string;
  timer: ReturnType<typeof setTimeout>;
} | null = null;

export function discardDraftConnection(thread: string): void {
  if (!draftConnection || draftConnection.thread !== thread) return;
  const { socket, timer } = draftConnection;
  draftConnection = null;
  clearTimeout(timer);
  socket.close();
}

export function prepareDraftConnection(agentId: string, thread: string): void {
  if (!getAuthToken()) return;
  const url = buildDashboardChatWsUrl(agentId);
  if (draftConnection) {
    if (
      draftConnection.thread === thread &&
      draftConnection.socket.url === url &&
      draftConnection.socket.readyState <= WebSocket.OPEN
    )
      return;
    discardDraftConnection(draftConnection.thread);
  }
  try {
    const socket = new WebSocket(url);
    const timer = setTimeout(() => discardDraftConnection(thread), 30_000);
    draftConnection = { socket, thread, timer };
    socket.onopen = () => {
      if (draftConnection?.socket !== socket) return;
      // A slow handshake should not consume the time available to use the connection.
      clearTimeout(draftConnection.timer);
      draftConnection.timer = setTimeout(() => discardDraftConnection(thread), 30_000);
    };
  } catch {
    // Sending the turn still uses the existing WebSocket connection flow.
  }
}

export function takeDraftConnection(
  agentId: string,
  thread: string,
): WebSocket | null {
  if (!draftConnection) return null;
  const { socket, timer } = draftConnection;
  if (
    draftConnection.thread !== thread ||
    socket.url !== buildDashboardChatWsUrl(agentId) ||
    socket.readyState > WebSocket.OPEN
  ) {
    discardDraftConnection(draftConnection.thread);
    return null;
  }
  clearTimeout(timer);
  draftConnection = null;
  return socket;
}
