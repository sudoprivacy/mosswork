import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createInstance } from "i18next";
import { initReactI18next } from "react-i18next";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import en from "@/locales/en.json";
import zh from "@/locales/zh.json";
import ProjectFolderPicker from "./ProjectFolderPicker";

vi.unmock("react-i18next");

const folder = { id: "folder_a", name: "reports", path: "projects/reports" };
let i18n: ReturnType<typeof createInstance>;
beforeEach(async () => {
  i18n = createInstance();
  await i18n.use(initReactI18next).init({
    lng: "zh",
    fallbackLng: false,
    resources: { zh: { translation: zh }, en: { translation: en } },
  });
});
afterEach(() => vi.unstubAllGlobals());

it.each([
  ["zh", "自动", "自动（每个会话使用随机目录）", "关联文件夹"],
  ["en", "Auto", "Auto (a random folder per conversation)", "Link folder"],
])(
  "shows the default folder and actions in %s",
  async (lng, auto, option, choose) => {
    await i18n.changeLanguage(lng);
    vi.stubGlobal("__mossworkRuntime", {
      projectFolder: vi.fn().mockResolvedValue([]),
    });
    render(
      <ProjectFolderPicker
        agentId="expert"
        threadId={null}
        onChange={vi.fn()}
      />,
    );
    const button = screen.getByRole("button");
    expect(button).toHaveTextContent(auto);
    fireEvent.click(button);
    await waitFor(() => expect(screen.getByText(option)).toBeVisible());
    expect(screen.getByText(choose)).toBeVisible();
  },
);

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
  fireEvent.click(await screen.findByText("关联文件夹"));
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
