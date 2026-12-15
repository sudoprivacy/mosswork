import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import AgentNotReadyScreen from "./AgentNotReadyScreen";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

it("shows preparation before the reserved assistant appears in the directory", () => {
  render(
    <MemoryRouter>
      <AgentNotReadyScreen agent={null} noAgents preparing />
    </MemoryRouter>,
  );
  expect(screen.getByText("chat.agentStarting")).toBeTruthy();
  expect(screen.queryByText("chat.createExpert")).toBeNull();
});
