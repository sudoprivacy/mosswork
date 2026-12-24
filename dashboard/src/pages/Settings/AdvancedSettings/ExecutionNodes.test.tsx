import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { request } from "../../../api/request";
import { CurrentUserProvider } from "../../../hooks/useCurrentUser";
import { formatServerDateTime } from "../../../utils/formatMessageTime";
import AdvancedSettingsPage from "./index";

vi.mock("../../../api/request", async (original) => ({
  ...(await original<typeof import("../../../api/request")>()),
  request: vi.fn(),
}));
vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));
vi.mock("react-i18next", async (original) => {
  const { createInstance } = await import("i18next");
  const { default: en } = await import("../../../locales/en.json");
  const instance = createInstance();
  await instance.init({
    interpolation: { escapeValue: false },
    lng: "en",
    resources: { en: { translation: en } },
  });
  return {
    ...(await original<typeof import("react-i18next")>()),
    useTranslation: () => ({ t: instance.t, i18n: instance }),
  };
});

const now = 1_800_000_000;
const worker = {
  node_id: "worker #2",
  incarnation: "generation-4",
  role: "worker",
  state: "suspect",
  origin: "http://10.0.1.5:8090",
  address: "10.0.1.5:8090",
  updated_at: now - 31,
  lease_until: now - 60,
  running_slots: 8,
  running_count: 3,
  sandbox_slots: 2,
  sandbox_count: 3,
  tasks_per_sandbox: 4,
  sandbox_memory_bytes: 512 * 1024 * 1024,
  sandbox_memory_used_bytes: 3 * 512 * 1024 * 1024,
  sandbox_memory_limit_bytes: 2 * 512 * 1024 * 1024,
  employee_count: 14,
  workspace_count: 19,
  queued_count: 12,
  oldest_queued_at: now - 125,
};

function openTab(role = "admin") {
  return render(
    <MemoryRouter initialEntries={["/admin/advanced?tab=execution-nodes"]}>
      <CurrentUserProvider
        user={{
          role,
          id: 1,
          username: "operator",
          display_name: null,
          locale: "en",
          permissions: ["observability", "admin"],
        }}
        setUser={vi.fn()}
      >
        <AdvancedSettingsPage />
      </CurrentUserProvider>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.mocked(request).mockReset();
  vi.spyOn(Date, "now").mockReturnValue(now * 1000);
});
afterEach(() => vi.restoreAllMocks());

it("drills down from the admin tab using three scoped reads", async () => {
  const run = {
    run_id: "run +8",
    state: "unknown",
    agent_id: "agent-A",
    user_id: 7,
    updated_at: now - 67,
  };
  vi.mocked(request)
    .mockResolvedValueOnce({
      nodes: [worker, { ...worker, node_id: "ignored", role: "control" }],
    })
    .mockResolvedValueOnce({
      runs: [run],
      workspaces: [
        {
          agent_id: "agent-A",
          user_id: 7,
          instance_id: 15,
          node_id: worker.node_id,
          version: 3,
          state: "frozen",
          volume_name: "employee-volume",
        },
      ],
    })
    .mockResolvedValueOnce({
      run: {
        ...run,
        thread_id: "thread-A",
        node_id: worker.node_id,
        incarnation: worker.incarnation,
      },
      models: [
        {
          reservation_id: "model-hold",
          provider: "provider-A",
          state: "reserved",
        },
      ],
      tools: [
        { operation_id: "operation-A", device_id: "device-A", state: "sent" },
      ],
      last_checkpoint: "checkpoint-A",
    });
  openTab();
  expect(screen.getByRole("tab", { name: "Execution nodes" })).toHaveAttribute(
    "aria-selected",
    "true",
  );
  const row = within(await screen.findByRole("row", { name: /worker #2/ }));
  for (const value of [
    "10.0.1.5:8090",
    "Suspect",
    "3 / 8",
    "3 / 2",
    "4",
    "1.5 GiB / 1.0 GiB",
    "14",
    "19",
    "12",
    "2m 5s",
    formatServerDateTime(worker.updated_at, "Asia/Shanghai"),
    formatServerDateTime(worker.lease_until, "Asia/Shanghai"),
  ]) {
    expect(row.getByText(value)).toBeVisible();
  }
  expect(screen.queryByText("ignored")).not.toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(1);
  fireEvent.click(row.getByRole("button", { name: "Read-only review" }));
  expect(await screen.findByText("employee-volume")).toBeVisible();
  expect(screen.getByText("1m 7s")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: run.run_id }));
  expect(await screen.findByText("checkpoint-A")).toBeVisible();
  for (const value of [
    "thread-A",
    "model-hold",
    "provider-A",
    "operation-A",
    "device-A",
  ])
    expect(screen.getByText(value)).toBeVisible();
  expect(vi.mocked(request).mock.calls).toEqual([
    ["/admin/execution-nodes"],
    ["/admin/execution-nodes/worker%20%232/review"],
    ["/admin/execution-nodes/worker%20%232/review/run%20%2B8"],
  ]);
});

it("distinguishes an unavailable API from an empty worker list and supports refresh", async () => {
  vi.mocked(request)
    .mockRejectedValueOnce(new Error("Service unavailable"))
    .mockResolvedValueOnce({ nodes: [] });
  openTab();
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Service unavailable",
  );
  expect(
    screen.queryByText("No worker nodes registered."),
  ).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  expect(await screen.findByText("No worker nodes registered.")).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("shows a nullable oldest queue time and empty node review without fetching a run", async () => {
  vi.mocked(request)
    .mockResolvedValueOnce({
      nodes: [
        {
          ...worker,
          queued_count: 0,
          oldest_queued_at: null,
          origin: null,
          address: null,
        },
      ],
    })
    .mockResolvedValueOnce({ runs: [], workspaces: [] });
  openTab();
  const row = within(await screen.findByRole("row", { name: /worker #2/ }));
  expect(row.getAllByText("—")).toHaveLength(4);
  fireEvent.click(row.getByRole("button", { name: "Read-only review" }));
  expect(await screen.findByText("No unresolved runs.")).toBeVisible();
  expect(
    screen.getByText("No workspaces assigned to this node."),
  ).toBeVisible();
  expect(request).toHaveBeenCalledTimes(2);
});

it("separates occupied slots, stopped runs, sampled usage and site limits", async () => {
  vi.mocked(request).mockResolvedValueOnce({
    nodes: [
      {
        ...worker,
        state: "ready",
        lease_until: now + 30,
        executing_count: 1,
        awaiting_approval_count: 1,
        cancel_requested_count: 0,
        unknown_held_count: 1,
        unknown_released_count: 2,
        cluster_running_count: 3,
        cluster_running_limit: 4,
        cluster_memory_limit_bytes: 1024 ** 3,
        sandbox_nano_cpus: 1500000000,
        sandbox_pids_limit: 128,
        sandbox_usage_bytes: 6 * 1024 ** 2,
        sandbox_sampled_at: now - 10,
      },
    ],
  });
  openTab();
  expect(
    await screen.findByText(/Cluster task slots 3 \/ 4/),
  ).toHaveTextContent("Available workers 1 / 1");
  expect(screen.getByRole("alert")).toHaveTextContent("8 task slots");
  for (const value of [
    "Running 1 · Awaiting approval 1 · Cancelling 0",
    "Held 1 · Released 2",
    "6 MiB",
    "1.5 / 128",
    `Sampled at ${formatServerDateTime(now - 10, "Asia/Shanghai")}`,
  ])
    expect(screen.getByText(value)).toBeVisible();
});

it("rejects a direct link for delegated settings users before fetching node data", () => {
  openTab("user");
  expect(screen.getByText("Permission denied")).toBeVisible();
  expect(request).not.toHaveBeenCalled();
});
