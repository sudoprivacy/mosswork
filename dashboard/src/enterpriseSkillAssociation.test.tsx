import { render, screen, fireEvent } from "@testing-library/react";
import { useState } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { SkillAssociation } from "./enterpriseSkillAssociation";

afterEach(() => vi.unstubAllGlobals());

it("keeps market selections across pages and searches from the first page", async () => {
  const fetchPage = vi.fn(async (url: string) => {
    const params = new URL(url, "https://console.test").searchParams;
    const name = params.get("q") || params.get("offset");
    return Response.json({
      items: [{ ref: "market-skill/" + name, group: "资源市场", name }],
      more: name === "0",
    });
  });
  vi.stubGlobal("fetch", fetchPage);
  function Picker() {
    const [refs, setRefs] = useState<string[]>([]);
    return <SkillAssociation items={[]} selected={refs} onApply={setRefs} />;
  }
  render(<Picker />);
  fireEvent.click(screen.getByRole("button", { name: "资源市场" }));
  fireEvent.click(await screen.findByText("0"));
  fireEvent.click(screen.getByText("下一页"));
  fireEvent.click(await screen.findByText("18"));
  expect(screen.getByText("已选 2 项")).toBeTruthy();
  fireEvent.change(screen.getByRole("searchbox"), {
    target: { value: "demo" },
  });
  await screen.findByText("demo");
  expect(fetchPage.mock.calls.at(-1)?.[0]).toContain("offset=0&q=demo");
  expect(screen.getByText("已选 2 项")).toBeTruthy();
});
