import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import SkillPickerPopover from "./SkillPickerPopover";

it("finds a market skill by its Chinese title or slug and selects its stable slug", () => {
  const select = vi.fn();
  render(
    <MemoryRouter>
      <SkillPickerPopover
        skills={[
          {
            slug: "chinese-writing",
            name: "chinese-writing",
            displayName: "中文写作润色",
            description: "润色文章",
            enabled: true,
            kind: "package",
          },
        ]}
        onSelectSkill={select}
      />
    </MemoryRouter>,
  );
  const search = screen.getByRole("searchbox");
  fireEvent.change(search, { target: { value: "无关技能" } });
  expect(screen.queryByText("中文写作润色")).not.toBeInTheDocument();
  for (const value of ["中文写作润色", "chinese-writing"]) {
    fireEvent.change(search, { target: { value } });
    expect(screen.getByText("中文写作润色")).toBeVisible();
  }
  fireEvent.click(screen.getByRole("button", { name: /中文写作润色/ }));
  expect(select).toHaveBeenCalledWith("chinese-writing");
});
