import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import WelcomeScreen, { type WelcomeQuickCard } from "./WelcomeScreen";
vi.mock("../../Experts/components/iconForName", () => ({
  ExpertIcon: () => null,
}));
const cards: WelcomeQuickCard[] = Array.from({ length: 6 }, (_, i) => ({
  title: `Task ${i + 1}`,
  description: "Suggested task",
  prompt: `Prompt ${i + 1}`,
  color: "orange",
}));

it("shows at most three suggestions and lets the user expand and select the rest", () => {
  const onPromptClick = vi.fn();
  render(<WelcomeScreen quickCards={cards} onPromptClick={onPromptClick} />);
  expect(screen.queryByRole("button", { name: /Task 4/ })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "chatWelcome.showMore" }));
  fireEvent.click(screen.getByRole("button", { name: /Task 6/ }));
  expect(onPromptClick).toHaveBeenCalledWith("Prompt 6", { prefill: false });
  fireEvent.click(screen.getByRole("button", { name: "chatWelcome.showLess" }));
  expect(screen.queryByRole("button", { name: /Task 6/ })).toBeNull();
});
