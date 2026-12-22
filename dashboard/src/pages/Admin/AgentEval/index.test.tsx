import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import AgentEvalPage from "./index";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string) => key,
    i18n: { resolvedLanguage: "en" },
  }),
}));

vi.mock("../../../layouts/PageShell", () => ({
  default: ({ children }: { children: ReactNode }) => <main>{children}</main>,
}));
vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "UTC",
}));
vi.mock("./RunPanel", () => ({ default: () => null }));
vi.mock("./useOnlineRun", () => ({
  useOnlineRun: () => ({ unavailable: true }),
}));
vi.mock("../../../api/modules/agentEval", () => ({
  agentEvalApi: {
    latest: vi.fn().mockRejectedValue(new Error("Offline")),
    history: vi.fn(),
    start: vi.fn(),
  },
}));

function fixtureFile(
  name: string,
  content: string,
  relativePath?: string,
): File {
  const file = new File([content], name);
  Object.defineProperty(file, "text", { value: async () => content });
  Object.defineProperty(file, "webkitRelativePath", {
    value: relativePath ?? "",
  });
  if (name.endsWith(".csv")) {
    Object.defineProperty(file, "slice", {
      value: () => ({ text: async () => content }),
    });
  }
  return file;
}

describe("Agent evaluation preview", () => {
  it("opens the built-in cases without the online service, then shows the sample report", async () => {
    render(<AgentEvalPage />);
    fireEvent.click(
      screen.getByRole("button", { name: "agentEval.openExample" }),
    );
    const dialog = await screen.findByRole("dialog");
    await waitFor(() =>
      expect(within(dialog).getByText("sales-summary-v1")).toBeVisible(),
    );
    expect(within(dialog).getByText(/读取工作区中的 orders.csv/)).toBeVisible();
    expect(within(dialog).getByText("orders.csv")).toBeVisible();
    expect(
      within(dialog).getAllByText("agentEval.check.csv_number"),
    ).toHaveLength(2);
    expect(
      within(dialog).getByRole("button", { name: "agentEval.previewFile" }),
    ).toBeEnabled();

    fireEvent.click(
      within(dialog).getByRole("button", { name: "agentEval.exampleReport" }),
    );
    expect(
      await screen.findByText("missing columns: total_amount"),
    ).toBeVisible();
  });

  it("opens a dataset-only folder and previews its relative fixture", async () => {
    render(<AgentEvalPage />);
    const dataset = {
      version: "my-suite",
      cases: [
        {
          case_id: "case-01",
          version: "v1",
          prompt: "Read and sum our fixture",
          fixtures: { "orders.csv": "inputs/sales.csv" },
          assertions: [{ kind: "file_exists", path: "summary.csv" }],
        },
      ],
    };
    const files = [
      fixtureFile(
        "dataset.json",
        JSON.stringify(dataset),
        "my-suite/dataset.json",
      ),
      fixtureFile("sales.csv", "id,amount\n1,10", "my-suite/inputs/sales.csv"),
    ];
    fireEvent.change(screen.getByLabelText("agentEval.openFolder"), {
      target: { files },
    });
    const dialog = await screen.findByRole("dialog");
    await waitFor(() =>
      expect(
        within(dialog).getByText("Read and sum our fixture"),
      ).toBeVisible(),
    );
    fireEvent.click(
      within(dialog).getByRole("button", { name: "agentEval.previewFile" }),
    );
    expect(
      await within(dialog).findByLabelText("inputs/sales.csv"),
    ).toHaveTextContent("id,amount");
  });
});
