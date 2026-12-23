import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import {
  resourceMonitoringApi,
  type Capacity,
  type ResourceSeries,
} from "../../../api/modules/resourceMonitoring";
import ResourceMonitoring from ".";

vi.mock("../../../api/modules/resourceMonitoring", () => ({
  resourceMonitoringApi: { capacity: vi.fn(), series: vi.fn() },
}));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, number>) =>
      key.startsWith("resourceMonitoring.") && values && "total" in values
        ? `${key} ${values.ready ?? values.reserved}/${values.total}`
        : key,
  }),
}));
vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "UTC",
}));
vi.mock("../../../layouts/PageShell", () => ({
  default: ({ children }: { children: ReactNode }) => children,
}));
vi.mock("recharts", async (importOriginal) => ({
  ...(await importOriginal<typeof import("recharts")>()),
  ResponsiveContainer: () => null,
}));

afterEach(cleanup);

const now = 1_800_000_000;
const sample = (value: number): ResourceSeries["series"][string] => ({
  points: [[now, value]],
  sampled_at: now,
  state: "fresh",
});
const telemetry: ResourceSeries = {
  state: "available",
  source: "prometheus",
  step: 15,
  end: now,
  series: {
    host_cpu: sample(12),
    running_sandboxes: sample(3),
    shared_memory_full: sample(0),
    node_slots_full: sample(0),
    both: sample(0),
  },
};

it("shows local telemetry and hides Worker capacity in a monolithic deployment", async () => {
  vi.mocked(resourceMonitoringApi.capacity).mockResolvedValue({
    as_of: now,
    tracking_state: "untracked",
    shared_budget: null,
    nodes: [],
  });
  vi.mocked(resourceMonitoringApi.series).mockResolvedValue(telemetry);

  render(<ResourceMonitoring />);

  expect(await screen.findByText("resourceMonitoring.host_cpu")).toBeVisible();
  expect(screen.getByText("resourceMonitoring.host_memory")).toBeVisible();
  expect(
    screen.getByText("resourceMonitoring.running_sandboxes"),
  ).toBeVisible();
  expect(screen.getByText("resourceMonitoring.untracked")).toBeVisible();
  expect(screen.queryByRole("progressbar")).toBeNull();
  expect(screen.queryByRole("navigation")).toBeNull();
  expect(screen.queryByText("resourceMonitoring.rejections")).toBeNull();
  expect(screen.queryByRole("combobox")).toBeNull();
});

it("shows each Worker with capacity and trends in the same time range", async () => {
  const worker: Capacity["nodes"][number] = {
    node_id: "worker-a",
    state: "ready",
    updated_at: now,
    lease_until: now + 60,
    sandbox_slots: 2,
    reserved_slots: 1,
    remaining_slots: 1,
    per_sandbox_bytes: 256 * 1024 ** 2,
    new_sandbox_estimate: 1,
    limit_reason: null,
  };
  vi.mocked(resourceMonitoringApi.capacity).mockResolvedValue({
    as_of: now,
    tracking_state: "active",
    shared_budget: {
      limit_bytes: 512 * 1024 ** 2,
      reserved_bytes: 256 * 1024 ** 2,
      default_per_sandbox_bytes: 256 * 1024 ** 2,
      remaining_bytes: 256 * 1024 ** 2,
    },
    nodes: [
      worker,
      { ...worker, node_id: "worker-b", reserved_slots: 0, remaining_slots: 2 },
    ],
  });
  vi.mocked(resourceMonitoringApi.series).mockImplementation(async (node) =>
    node === "worker-b"
      ? {
          ...telemetry,
          series: { ...telemetry.series, shared_memory_full: sample(1) },
        }
      : telemetry,
  );

  render(<ResourceMonitoring />);

  const overview = within(
    await screen.findByRole("navigation", {
      name: "resourceMonitoring.workerOverview",
    }),
  );
  expect(overview.getByText("resourceMonitoring.workersReady")).toBeVisible();
  expect(overview.getByText("/ 2")).toBeVisible();
  expect(
    overview.getByRole("progressbar", {
      name: "resourceMonitoring.reservations",
    }),
  ).toHaveAttribute("aria-valuenow", "25");
  for (const nodeId of ["worker-a", "worker-b"]) {
    const target = screen.getByRole("region", { name: nodeId });
    const id = target.getAttribute("id");
    expect(id).toBeTruthy();
    expect(overview.getByRole("link", { name: nodeId })).toHaveAttribute(
      "href",
      `#${id}`,
    );
    expect(
      within(target).getByRole("link", {
        name: "resourceMonitoring.backToWorkerOverview",
      }),
    ).toHaveAttribute("href", "#resource-monitoring-workers");
  }

  const workerA = within(
    await screen.findByRole("region", { name: "worker-a" }),
  );
  const workerB = within(
    await screen.findByRole("region", { name: "worker-b" }),
  );
  expect(
    screen.getByRole("progressbar", { name: "resourceMonitoring.budget" }),
  ).toHaveAttribute("aria-valuenow", "50");
  expect(workerA.getByRole("progressbar")).toHaveAttribute(
    "aria-valuenow",
    "50",
  );
  expect(workerB.getByRole("progressbar")).toHaveAttribute(
    "aria-valuenow",
    "0",
  );

  for (const group of [workerA, workerB]) {
    expect(await group.findByText("resourceMonitoring.host_cpu")).toBeVisible();
    expect(group.getByText("resourceMonitoring.sandbox_memory")).toBeVisible();
    expect(group.getByText("resourceMonitoring.rejections")).toBeVisible();
  }
  expect(workerA.getByText("resourceMonitoring.noRejections")).toBeVisible();
  expect(
    workerB.getByText("resourceMonitoring.shared_memory_full"),
  ).toBeVisible();
  expect(screen.queryByRole("combobox")).toBeNull();

  fireEvent.click(
    screen.getByRole("radio", { name: "resourceMonitoring.window_6h" }),
  );
  await waitFor(() => {
    expect(resourceMonitoringApi.series).toHaveBeenCalledWith("worker-a", "6h");
    expect(resourceMonitoringApi.series).toHaveBeenCalledWith("worker-b", "6h");
  });
});
