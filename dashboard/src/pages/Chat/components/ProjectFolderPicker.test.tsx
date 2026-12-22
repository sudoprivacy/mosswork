import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import ProjectFolderPicker from "./ProjectFolderPicker";

const folder = { id: "folder_a", name: "reports", path: "projects/reports" };
afterEach(() => vi.unstubAllGlobals());

it("selects a recent folder without asking for another native grant", async () => {
  const projectFolder = vi.fn().mockResolvedValue([folder]);
  vi.stubGlobal("__mossworkRuntime", { projectFolder });
  const change = vi.fn();
  render(
    <ProjectFolderPicker agentId="expert" threadId={null} onChange={change} />,
  );
  fireEvent.click(screen.getByRole("button"));
  fireEvent.click(await screen.findByTitle(folder.path));
  expect(change).toHaveBeenCalledWith(folder);
  expect(projectFolder).toHaveBeenCalledWith({});
});

it("keeps the selection when the native picker is cancelled", async () => {
  const projectFolder = vi.fn().mockResolvedValue(null);
  vi.stubGlobal("__mossworkRuntime", { projectFolder });
  const change = vi.fn();
  render(
    <ProjectFolderPicker
      agentId="expert"
      threadId={null}
      selected={folder}
      onChange={change}
    />,
  );
  fireEvent.click(screen.getByRole("button"));
  fireEvent.click(await screen.findByText("chat.projectFolder.choose"));
  await waitFor(() =>
    expect(projectFolder).toHaveBeenCalledWith({
      choose: true,
      agent_id: "expert",
    }),
  );
  expect(change).not.toHaveBeenCalled();
});

it("restores a bound folder and prevents switching", async () => {
  const projectFolder = vi.fn().mockResolvedValue(folder);
  vi.stubGlobal("__mossworkRuntime", { projectFolder });
  render(
    <ProjectFolderPicker
      agentId="expert"
      threadId="thr_a"
      onChange={vi.fn()}
    />,
  );
  fireEvent.click(await screen.findByText("reports"));
  expect(projectFolder).toHaveBeenCalledWith({
    thread_id: "thr_a",
    agent_id: "expert",
  });
  expect(screen.queryByRole("menu")).toBeNull();
});
