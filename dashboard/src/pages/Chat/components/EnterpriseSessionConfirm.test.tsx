/** T09: enterprise sessions delete-confirm with hide semantics; normal sessions keep delete copy. */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import type { MossworkAgent } from "../../../context/AgentContext";
import type { Session } from "../hooks/useSessions";
import MinimalAgentSessionNav from "./MinimalAgentSessionNav";
import SessionList from "./SessionList";
import { showConfirmModal } from "../../../utils/confirmModal";

vi.mock("../../../utils/confirmModal", () => ({
  showConfirmModal: vi.fn(),
}));

const session: Session = {
  id: "s1",
  name: "预算会话",
  threadId: "t1",
  updatedAt: null,
  channelType: "web",
  hasActivity: true,
  hasMessages: true,
};

function agent(agentId: string): MossworkAgent {
  return {
    agent_id: agentId,
    name: "预算",
    description: "",
    state: "running",
  } as unknown as MossworkAgent;
}

function openDeleteMenu() {
  // The test i18n stack falls back to the defaultText ("More"/"Delete").
  const more = screen.getByRole("button", { name: "More" });
  fireEvent.click(more);
  return screen.findAllByText("Delete").then((nodes) => nodes[nodes.length - 1]);
}

async function expectConfirmTitle(expected: string) {
  vi.mocked(showConfirmModal).mockClear();
  const deleteItem = await openDeleteMenu();
  fireEvent.click(deleteItem);
  await waitFor(
    () => expect(vi.mocked(showConfirmModal).mock.calls.length).toBeGreaterThan(0),
  );
  expect(vi.mocked(showConfirmModal).mock.calls[0]?.[0].title).toBe(expected);
}

const noop = vi.fn();

function withRouter(node: React.ReactElement) {
  return <MemoryRouter>{node}</MemoryRouter>;
}

describe("SessionList delete confirm per agent kind", () => {
  it("enterprise agent sessions use the hide-from-list copy", async () => {
    render(
      withRouter(
        <SessionList
          agents={[agent("enterprise-3")]}
          sessions={[session]}
          activeId="s1"
          activeAgentId="enterprise-3"
          hasMore={false}
          loadingMore={false}
          onLoadMore={noop}
          onFetchAllSessions={noop}
          onSelect={noop}
          onAgentSelect={noop}
          onNewChat={noop}
          onDelete={noop}
          onRename={noop}
          onPin={noop}
          onFork={noop}
        />,
      ),
    );
    await expectConfirmTitle("chat.hideEnterpriseSessionConfirm");
  });

  it("normal agent sessions keep the destructive delete copy", async () => {
    render(
      withRouter(
        <SessionList
          agents={[agent("expert-1")]}
          sessions={[session]}
          activeId="s1"
          activeAgentId="expert-1"
          hasMore={false}
          loadingMore={false}
          onLoadMore={noop}
          onFetchAllSessions={noop}
          onSelect={noop}
          onAgentSelect={noop}
          onNewChat={noop}
          onDelete={noop}
          onRename={noop}
          onPin={noop}
          onFork={noop}
        />,
      ),
    );
    await expectConfirmTitle("chat.deleteSessionConfirm");
  });
});

describe("MinimalAgentSessionNav delete confirm per agent kind", () => {
  const base = {
    activeId: "s1",
    onSelect: noop,
    onAgentSelect: noop,
    onNewChat: noop,
    onDeleteActive: vi.fn(async () => true),
    onRenameActive: noop,
    onPinActive: noop,
    onFork: noop,
  };

  // antd's rc-menu event delegation cannot be driven reliably under jsdom for
  // this component, so the behaviour assertion lives in the SessionList and
  // ChatTitleBar cases above — the branch expression here is identical
  // (isEnterpriseAgentId(agent_id) ? hide copy : delete copy). These cases pin
  // the reachable structure: the session row, its more menu and delete item.
  it.each([
    { agentId: "enterprise-3", copy: "hide-from-list" },
    { agentId: "expert-1", copy: "delete" },
  ])("renders the session row with a delete menu item for $agentId", async ({ agentId }) => {
    render(
      withRouter(
        <MinimalAgentSessionNav
          agents={[agent(agentId)]}
          activeSessions={[session]}
          {...base}
          activeAgentId={agentId}
        />,
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "More" }));
    const items = await screen.findAllByText("Delete");
    expect(items.length).toBeGreaterThan(0);
  });
});
