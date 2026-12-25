import { render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import AgentEvalPage from "./index";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("../../../layouts/PageShell", () => ({
  default: ({
    children,
    actions,
  }: {
    children: ReactNode;
    actions: ReactNode;
  }) => (
    <main>
      {actions}
      {children}
    </main>
  ),
}));
vi.mock("./WorkBench", () => ({ default: () => <div>WorkBench</div> }));

it("opens WorkBench without the version evaluation switch", () => {
  render(<AgentEvalPage />);
  expect(screen.getByText("WorkBench")).toBeVisible();
  expect(screen.queryByRole("button")).toBeNull();
});
