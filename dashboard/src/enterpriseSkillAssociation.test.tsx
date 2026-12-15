import { render, screen, fireEvent } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ResourceAssociation } from "./enterpriseSkillAssociation";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});
it("keeps selections across pages and only applies confirmed changes", async () => {
  const fetchPage = vi.fn(async (url: string) => {
    const params = new URL(url, "https://console.test").searchParams;
    const name = params.get("q") || params.get("offset");
    return Response.json({
      items: [{ ref: "market-skill/" + name, group: "资源市场", name }],
      more: name === "0",
    });
  });
  vi.stubGlobal("fetch", fetchPage);
  const apply = vi.fn();
  const { container } = render(
    <ResourceAssociation
      kind="skill"
      items={[]}
      selected={[]}
      onApply={apply}
    />,
  );
  const dialog = container.querySelector("dialog")!;
  dialog.showModal = () => {
    dialog.open = true;
  };
  dialog.close = () => {
    dialog.open = false;
    dialog.dispatchEvent(new Event("close"));
  };
  fireEvent.click(screen.getByLabelText("添加技能"));
  fireEvent.click(screen.getByText("取消"));
  expect(apply).not.toHaveBeenCalled();
  fireEvent.click(screen.getByLabelText("添加技能"));
  fireEvent.change(screen.getByLabelText("来源"), {
    target: { value: "market" },
  });
  await screen.findByText("0");
  fireEvent.click(screen.getByLabelText("全选本页"));
  fireEvent.click(screen.getByText("下一页"));
  fireEvent.click(await screen.findByLabelText("18"));
  expect(screen.getByText("已选技能 (2)")).toBeTruthy();
  fireEvent.change(screen.getByRole("searchbox"), {
    target: { value: "demo" },
  });
  await screen.findByText("demo");
  expect(fetchPage.mock.calls.at(-1)?.[0]).toContain("offset=0&q=demo");
  fireEvent.click(screen.getByText("确定"));
  expect(apply.mock.calls[0][0].map((i: { ref: string }) => i.ref)).toEqual([
    "market-skill/0",
    "market-skill/18",
  ]);
});
