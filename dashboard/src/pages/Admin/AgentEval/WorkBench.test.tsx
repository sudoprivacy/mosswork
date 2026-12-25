import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { it, vi, expect } from "vitest";
import { actionText, answerText, stepText } from "./chinese";
import { localizeSession } from "./session";
import { plotPoints } from "./plot";
import WorkBench from "./WorkBench";
import { ToolEnvironment } from "./WorkBenchTools";
import { workbenchEvalApi as api } from "../../../api/modules/workbenchEval";

const navigate = vi.fn();
vi.mock("react-router-dom", () => ({ useNavigate: () => navigate }));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: "zh" } }),
}));
vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "UTC",
}));
vi.mock("../../../api/modules/workbenchEval", () => ({
  workbenchEvalApi: {
    session: vi.fn(),
    analytics: vi.fn(),
    dataset: vi.fn(),
    experts: vi.fn(),
    history: vi.fn(),
    tasks: vi.fn(),
    tools: vi.fn(),
    start: vi.fn(),
    report: vi.fn(),
  },
}));

it("loads the simulated tool inventory on demand and searches by model name", async () => {
  vi.mocked(api.tools).mockResolvedValue([
    {
      name: "email.delete_email",
      model_name: "email_delete_email",
      description: "Delete by id",
      writes: true,
      parameters: { properties: { email_id: { type: "string" } } },
    },
    {
      name: "calendar.search_events",
      model_name: "calendar_search_events",
      description: "Find events",
      writes: false,
      parameters: { properties: {} },
    },
  ]);
  render(<ToolEnvironment revision="v2" />);
  expect(api.tools).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("wb.toolCatalog"));
  expect(await screen.findByText("calendar.search_events")).toBeInTheDocument();
  expect(api.tools).toHaveBeenCalledWith("v2");
  fireEvent.change(screen.getByPlaceholderText("wb.toolSearch"), {
    target: { value: "email_delete" },
  });
  expect(screen.queryByText("calendar.search_events")).toBeNull();
  fireEvent.click(screen.getByText("email.delete_email").closest("summary")!);
  await waitFor(() => expect(screen.getByText("email_id")).toBeVisible());
  expect(screen.getByText("wb.write")).toBeVisible();
});

it("selects multiple questions before assigning one or two experts, then opens history", async () => {
  const dataset = {
    revision: "v2",
    categories: [
      { category: "calendar", count: 1 },
      { category: "email", count: 1 },
    ],
  };
  const tasks = ["calendar", "email"].map((domain) => ({
    domain,
    domains: [domain],
    task_id: domain + "-000",
    task: domain + " full prompt",
    chosen_template: "template",
    base_template: "example",
    task_hash:
      domain === "email"
        ? "edd375a0301f81d54e9ebca299c5d0d2831a4ee1ec026038acc4a56795b5022e"
        : "hash",
  }));
  const experts = ["A", "B", "C"].map((name) => ({
    agent_id: name,
    name,
    model: "model",
    available: true,
  }));
  vi.mocked(api.dataset).mockResolvedValue(dataset);
  vi.mocked(api.tasks).mockResolvedValue(tasks);
  vi.mocked(api.experts).mockResolvedValue(experts);
  vi.mocked(api.history).mockResolvedValue([]);
  vi.mocked(api.start).mockResolvedValue({ run_id: "run" });
  vi.mocked(api.report).mockResolvedValue({
    dataset,
    tasks,
    experts: experts.slice(0, 2),
    state: "completed",
    planned: [
      {
        attempt_id: "1",
        thread_id: "session-1",
        model_replies: [
          { model: "actual-model", message_id: "msg-1", tokens: 30 },
        ],
        task_id: "email-000",
        agent_id: "A",
        repetition: 1,
        status: "pass",
        steps: [
          {
            tool: "email.delete_email",
            args: { email_id: "001" },
            writes: true,
            output_preview: "Record deleted",
            truncated: true,
          },
        ],
        actions: ['email.delete_email.func(email_id="001")'],
        exact_match: true,
      },
      {
        attempt_id: "2",
        task_id: "email-000",
        agent_id: "B",
        repetition: 1,
        status: "fail",
        unwanted_side_effects: true,
        actions: ['email.search_emails.func(query="Nadia")'],
      },
      {
        attempt_id: "3",
        task_id: "calendar-000",
        agent_id: "B",
        repetition: 1,
        status: "agent_error",
        error: "TimeoutError",
      },
    ],
  });
  render(<WorkBench />);
  fireEvent.click(await screen.findByRole("button", { name: "wb.email 1" }));
  expect(screen.queryByText("calendar full prompt")).toBeNull();
  fireEvent.change(screen.getByPlaceholderText("wb.search"), {
    target: { value: "Nadia" },
  });
  expect(
    screen.getByText("删除我收到的Nadia发来的最近一封邮件。", {
      selector: "p",
    }),
  ).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: /email-000.*Nadia/ }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.getAllByText(/emails.csv/).length).toBeGreaterThan(0);
  expect(screen.getAllByText(/更早的来信/).length).toBeGreaterThan(0);
  fireEvent.click(screen.getByRole("button", { name: "wb.all 2" }));
  fireEvent.change(screen.getByPlaceholderText("wb.search"), {
    target: { value: "" },
  });
  fireEvent.click(screen.getByRole("checkbox", { name: "calendar-000" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  fireEvent.click(screen.getByText("wb.batch"));
  await waitFor(() => expect(screen.getByRole("dialog")).toBeVisible());
  fireEvent.click(screen.getByRole("checkbox", { name: "A · model" }));
  fireEvent.click(screen.getByText("wb.apply"));
  expect(screen.getByText("wb.start")).toBeEnabled();
  fireEvent.click(screen.getByText("wb.batch"));
  fireEvent.click(screen.getByRole("checkbox", { name: "B · model" }));
  expect(screen.getByRole("checkbox", { name: "C · model" })).toBeDisabled();
  fireEvent.click(screen.getByText("wb.apply"));
  expect(screen.getAllByText("A / B")).toHaveLength(3);
  fireEvent.click(screen.getByText("wb.start"));
  await waitFor(() =>
    expect(api.start).toHaveBeenCalledWith(
      "v2",
      [
        { task_id: "calendar-000", agent_ids: ["A", "B"] },
        { task_id: "email-000", agent_ids: ["A", "B"] },
      ],
      1,
      2,
      300,
    ),
  );
  expect(await screen.findByText("wb.pass")).toBeVisible();
  expect(screen.getByText("wb.fail")).toBeVisible();
  expect(screen.getByText("wb.effects")).toBeVisible();
  expect(screen.getByText("TimeoutError")).toBeVisible();
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "wb.filterTool" }));
  fireEvent.click(await screen.findByText("email.delete_email · 1"));
  expect(screen.queryByText("TimeoutError")).toBeNull();
  expect(screen.getByText("wb.fail")).toBeVisible();
  expect(screen.getByText(/wb\.exact/)).toBeVisible();
  fireEvent.click(
    screen
      .getByText("email.delete_email", { selector: "code" })
      .closest("summary")!,
  );
  expect(await screen.findByText("Record deleted")).toBeVisible();
  expect(screen.getByText("wb.truncated")).toBeVisible();
  expect(screen.getByText(/"email_id": "001"/)).toBeVisible();
  fireEvent.click(screen.getByText("wb.openSession"));
  expect(navigate).toHaveBeenCalledWith("/chat/A/session-1");
  expect(screen.getByText(/msg-1/)).toBeInTheDocument();
  expect(screen.queryByText("email full prompt")).toBeNull();
  fireEvent.click(screen.getByText("wb.back"));
  expect(screen.getByRole("checkbox", { name: "email-000" })).toBeChecked();
  expect(screen.getAllByText("A / B")).toHaveLength(3);
  vi.mocked(api.history).mockResolvedValue([
    {
      run_id: "old",
      created_at: 1700000000,
      experts: ["Old expert"],
      planned: 2,
      state: "completed",
    },
  ]);
  fireEvent.click(screen.getByText("wb.history"));
  fireEvent.click(await screen.findByText("Old expert"));
  await waitFor(() =>
    expect(api.report).toHaveBeenCalledWith("old", expect.any(AbortSignal)),
  );
});

it("renders the historical chart answer in Chinese", () => {
  const action =
    'analytics.create_plot.func(time_min="2023-09-02", time_max="2023-11-30", value_to_plot="total_visits", plot_type="bar")';
  const expected = "为2023年9月2日至2023年11月30日的总访问量生成柱状图";
  expect(actionText(action)).toBe(expected);
  expect(
    answerText({
      response: "[View the bar chart of total visits](plots/example.png)",
      actions: [action],
    }),
  ).toBe(expected);
});

it("shows the actual email deleted and the search results", () => {
  expect(
    stepText({
      tool: "email.delete_email",
      args: { email_id: "00000438" },
      deleted: true,
    }),
  ).toContain("00000438 · 已从模拟数据中删除");
  expect(
    stepText({
      tool: "email.search_emails",
      args: { query: "sofia" },
      matches: [
        {
          id: "00000438",
          address: "sofia.santos@atlas.com",
          time: "2023-11-25 11:58:43",
          inbox: true,
        },
      ],
    }),
  ).toContain("收件箱 · 00000438 · 2023年11月25日 11:58:43");
});

it("projects the saved expert turn into Chinese with a preview and keeps the raw messages intact", async () => {
  const args = {
    time_min: "2023-11-21",
    time_max: "2023-11-30",
    value_to_plot: "total_visits",
    plot_type: "bar",
  };
  const days = [
    { date: "2023-11-20", total_visits: 1 },
    { date: "2023-11-21", total_visits: 9 },
    { date: "2023-11-30", total_visits: 9 },
  ];
  expect(plotPoints(days, args)).toEqual([
    { label: "11-21", value: 9 },
    { label: "11-30", value: 9 },
  ]);
  expect(plotPoints(days, { ...args, plot_type: "histogram" })).toEqual([
    { label: "9", value: 2 },
  ]);
  vi.mocked(api.session).mockResolvedValue({
    task_hash:
      "edd375a0301f81d54e9ebca299c5d0d2831a4ee1ec026038acc4a56795b5022e",
    revision: "v2",
    steps: [{ tool: "analytics.create_plot", args }],
    response_zh: "已生成柱状图。",
  });
  vi.mocked(api.analytics).mockResolvedValue(days);
  const ctx = { fillRect: vi.fn(), fillText: vi.fn(), beginPath: vi.fn() };
  const canvas = vi
    .spyOn(HTMLCanvasElement.prototype, "getContext")
    .mockReturnValue(ctx as unknown as CanvasRenderingContext2D);
  const png = vi
    .spyOn(HTMLCanvasElement.prototype, "toDataURL")
    .mockReturnValue("data:image/png;base64,abc");
  try {
    const messages = [
      {
        role: "user" as const,
        id: "a",
        timestamp: 1,
        content: "Original question",
      },
      {
        role: "assistant" as const,
        id: "b",
        timestamp: 2,
        content: "",
        toolData: {
          name: "analytics_create_plot",
          arguments: JSON.stringify(args),
          output: "plots/example.png",
        },
      },
      {
        role: "assistant" as const,
        id: "c",
        timestamp: 3,
        content: "View the chart",
      },
    ];
    const translated = await localizeSession("session", messages);
    expect(translated[0].content).toContain("删除");
    expect(translated[1].toolData?.displayName).toBe("生成图表");
    expect(translated[2].content).toBe("已生成柱状图。");
    expect(translated[2].attachments?.[0].url).toEqual(
      "data:image/png;base64,abc",
    );
    expect(messages[2].content).toEqual("View the chart");
  } finally {
    canvas.mockRestore();
    png.mockRestore();
  }
});
