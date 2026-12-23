import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import ChatTitleBar, { WorkspaceToggle } from "./ChatTitleBar";
import type { Session } from "../hooks/useSessions";
import { showConfirmModal } from "../../../utils/confirmModal";

vi.mock("../../../utils/confirmModal", () => ({
  showConfirmModal: vi.fn(),
}));

const session: Session = {
  id: "s1",
  name: "Weekly recap",
  threadId: "t1",
  updatedAt: null,
  channelType: "web",
};

const noop = vi.fn();

describe("ChatTitleBar", () => {
  it("shows the workspace action that matches the current panel state", () => {
    const toggle = vi.fn();
    const { rerender } = render(
      <WorkspaceToggle expanded={false} onClick={toggle} />,
    );
    const button = screen.getByRole("button", {
      name: "chat.threadDirectory.expand",
    });
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(
      button.querySelector(".lucide-panel-right-open"),
    ).toBeInTheDocument();
    fireEvent.click(button);
    expect(toggle).toHaveBeenCalledOnce();
    rerender(<WorkspaceToggle expanded onClick={toggle} />);
    expect(button).toHaveAccessibleName("chat.threadDirectory.collapse");
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(
      button.querySelector(".lucide-panel-right-close"),
    ).toBeInTheDocument();
  });

  it("keeps the more menu beside the title edit control", () => {
    render(
      <ChatTitleBar
        session={session}
        title="Weekly recap"
        onRename={noop}
        onPin={noop}
        onFork={noop}
        onDelete={noop}
      />,
    );

    const heading = screen.getByRole("heading", { name: "Weekly recap" });
    const edit = screen.getByRole("button", { name: "common.edit" });
    const more = screen.getByRole("button", { name: "更多" });

    expect(heading.parentElement).toContainElement(edit);
    expect(heading.parentElement).toContainElement(more);
  });

  it("keeps workbench actions and workspace toggle in the title row", () => {
    const browser = vi.fn();
    const workspace = vi.fn();
    render(
      <ChatTitleBar
        session={session}
        title="Weekly recap"
        onRename={noop}
        onPin={noop}
        onFork={noop}
        onDelete={noop}
        actions={<button onClick={browser}>Open browser</button>}
        onToggleWorkspace={workspace}
      />,
    );

    const heading = screen.getByRole("heading", { name: "Weekly recap" });
    const titleRow = heading.closest(".mosswork-desktop-drag");
    const browserButton = screen.getByRole("button", { name: "Open browser" });
    const workspaceButton = screen.getByRole("button", {
      name: "chat.threadDirectory.expand",
    });
    expect(titleRow).toContainElement(browserButton);
    expect(titleRow).toContainElement(workspaceButton);
    fireEvent.click(browserButton);
    fireEvent.click(workspaceButton);
    expect(browser).toHaveBeenCalledOnce();
    expect(workspace).toHaveBeenCalledOnce();
  });

  it("marks the title bar as a Wails drag region", () => {
    const { container } = render(
      <ChatTitleBar
        session={session}
        title="Weekly recap"
        onRename={noop}
        onPin={noop}
        onFork={noop}
        onDelete={noop}
      />,
    );

    expect(container.querySelector(".mosswork-desktop-drag")).not.toBeNull();
  });

  it("shows a team badge next to the title for group chats", () => {
    render(
      <ChatTitleBar
        session={session}
        title="Weekly recap"
        onRename={noop}
        onPin={noop}
        onFork={noop}
        onDelete={noop}
        isTeam
      />,
    );

    expect(screen.getByLabelText("chat.teamBadge")).toBeInTheDocument();
  });

  it("waits for the IME to finish before committing a rename", () => {
    const onRename = vi.fn();
    render(
      <ChatTitleBar
        session={session}
        title="Weekly recap"
        onRename={onRename}
        onPin={noop}
        onFork={noop}
        onDelete={noop}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "common.edit" }));
    const input = screen.getByDisplayValue("Weekly recap");
    fireEvent.change(input, { target: { value: "周报 zhou" } });

    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
    expect(onRename).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Enter", keyCode: 13 });
    expect(onRename).toHaveBeenCalledWith("s1", "周报 zhou");
  });

  it.each([
    { enterpriseConfirm: true, expected: "chat.hideEnterpriseSessionConfirm" },
    { enterpriseConfirm: false, expected: "chat.deleteSessionConfirm" },
  ])(
    "asks the right confirm copy for enterprise ($enterpriseConfirm) sessions",
    async ({ enterpriseConfirm, expected }) => {
      render(
        <ChatTitleBar
          session={session}
          title="Weekly recap"
          onRename={noop}
          onPin={noop}
          onFork={noop}
          onDelete={noop}
          enterpriseConfirm={enterpriseConfirm}
        />,
      );
      fireEvent.click(screen.getByRole("button", { name: "更多" }));
      const deleteItem = await screen.findAllByText("common.delete").then(
        (nodes) => nodes[nodes.length - 1],
      );
      fireEvent.click(deleteItem);
      await waitFor(() => expect(showConfirmModal).toHaveBeenCalled());
      expect(vi.mocked(showConfirmModal).mock.calls.at(-1)?.[0].title).toBe(expected);
    },
  );
});
