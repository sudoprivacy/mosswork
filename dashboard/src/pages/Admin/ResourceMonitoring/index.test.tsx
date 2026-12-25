import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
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
  default: ({
    children,
    actions,
  }: {
    children: ReactNode;
    actions: ReactNode;
  }) => (
    <>
      {actions}
      {children}
    </>
  ),
}));
vi.mock("recharts", async (importOriginal) => ({
  ...(await importOriginal<typeof import("recharts")>()),
  ResponsiveContainer: () => null,
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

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
    additional_sandbox_limit: null,
    shared_budget: null,
    nodes: [],
  });
  vi.mocked(resourceMonitoringApi.series).mockResolvedValue(telemetry);

  render(<ResourceMonitoring />);

  expect(await screen.findByText("resourceMonitoring.host_cpu")).toBeVisible();
  expect(screen.getByText("resourceMonitoring.host_memory")).toBeVisible();
  fireEvent.click(
    screen.getByRole("radio", { name: "resourceMonitoring.runtime" }),
  );
  expect(
    screen.getByText("resourceMonitoring.running_sandboxes"),
  ).toBeVisible();
  expect(screen.getByText("resourceMonitoring.untracked")).toBeVisible();
  expect(screen.queryByRole("progressbar")).toBeNull();
  expect(screen.queryByRole("navigation")).toBeNull();
  expect(screen.queryByText("resourceMonitoring.rejections")).toBeNull();
  expect(screen.queryByRole("combobox")).toBeNull();
});

it("loads only the selected worker and keeps the time range", async () => {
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
    occupants: [
      {
        agent_id: "one",
        name: "Analyst",
        container_name: "mosswork_private_one",
        memory_bytes: 256 * 1024 ** 2,
      },
    ],
  };
  vi.mocked(resourceMonitoringApi.capacity).mockResolvedValue({
    as_of: now,
    tracking_state: "active",
    additional_sandbox_limit: 1,
    shared_budget: {
      limit_bytes: 512 * 1024 ** 2,
      reserved_bytes: 256 * 1024 ** 2,
      default_per_sandbox_bytes: 256 * 1024 ** 2,
      remaining_bytes: 256 * 1024 ** 2,
    },
    nodes: [
      worker,
      {
        ...worker,
        node_id: "worker-b",
        occupants: [],
        reserved_slots: 0,
        remaining_slots: 2,
      },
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

  expect(await screen.findByText("Analyst")).toBeVisible();
  expect(screen.getByText("mosswork_private_one")).toBeVisible();
  expect(screen.getByText("resourceMonitoring.count")).toBeVisible();
  expect(screen.getByText("resourceMonitoring.memoryLimited")).toBeVisible();
  expect(
    screen.getByRole("progressbar", {
      name: "resourceMonitoring.reservations",
      value: { now: 25 },
    }),
  ).toBeVisible();
  expect(
    await screen.findByText("resourceMonitoring.running_sandboxes"),
  ).toBeVisible();
  expect(resourceMonitoringApi.series).toHaveBeenCalledTimes(1);
  fireEvent.click(
    screen.getByRole("radio", { name: "resourceMonitoring.requests" }),
  );
  expect(screen.getByText("resourceMonitoring.noRejections")).toBeVisible();
  fireEvent.click(
    screen.getByRole("radio", { name: "resourceMonitoring.window_6h" }),
  );
  await waitFor(() =>
    expect(resourceMonitoringApi.series).toHaveBeenCalledWith("worker-a", "6h"),
  );
  fireEvent.click(screen.getByRole("button", { name: /worker-b/ }));
  expect(screen.queryByText("Analyst")).toBeNull();
  await waitFor(() =>
    expect(resourceMonitoringApi.series).toHaveBeenCalledWith("worker-b", "6h"),
  );
  fireEvent.click(
    await screen.findByRole("radio", { name: "resourceMonitoring.requests" }),
  );
  expect(
    screen.getByText("resourceMonitoring.shared_memory_full"),
  ).toBeVisible();
  fireEvent.click(
    screen.getByRole("button", { name: "resourceMonitoring.refresh" }),
  );
  await waitFor(() =>
    expect(resourceMonitoringApi.series).toHaveBeenCalledTimes(4),
  );
  expect(resourceMonitoringApi.capacity).toHaveBeenCalledTimes(2);
  vi.mocked(resourceMonitoringApi.capacity).mockRejectedValueOnce(
    new Error("offline"),
  );
  fireEvent.click(
    screen.getByRole("button", { name: "resourceMonitoring.refresh" }),
  );
  expect(
    await screen.findByText("resourceMonitoring.capacityError"),
  ).toBeVisible();
  expect(screen.queryByRole("button", { name: /worker-b/ })).toBeNull();
});

it.each([
  ["ready", 0, "slotsBlocked"],
  ["ready", 1, "memoryBlocked"],
  ["suspect", 1, "noReady"],
] as const)(
  "explains capacity when %s with %i slots left",
  async (state, remaining, reason) => {
    const memory = 256 * 1024 ** 2;
    vi.mocked(resourceMonitoringApi.capacity).mockResolvedValue({
      as_of: now,
      tracking_state: "active",
      additional_sandbox_limit: 0,
      shared_budget: {
        limit_bytes: memory,
        reserved_bytes: memory,
        remaining_bytes: 0,
        default_per_sandbox_bytes: memory,
      },
      nodes: [
        {
          node_id: "worker",
          state,
          updated_at: now,
          lease_until: now + 60,
          sandbox_slots: 1 + remaining,
          reserved_slots: 1,
          remaining_slots: remaining,
          per_sandbox_bytes: memory,
          new_sandbox_estimate: state === "ready" ? 0 : null,
          occupants: null,
          limit_reason: null,
        },
      ],
    });
    vi.mocked(resourceMonitoringApi.series).mockResolvedValue({
      ...telemetry,
      series: { both: sample(0) },
    });
    render(<ResourceMonitoring />);
    expect(
      await screen.findByText(`resourceMonitoring.${reason}`),
    ).toBeVisible();
    fireEvent.click(
      await screen.findByRole("radio", { name: "resourceMonitoring.requests" }),
    );
    expect(screen.getByText("resourceMonitoring.partial")).toBeVisible();
    expect(screen.queryByText("resourceMonitoring.noRejections")).toBeNull();
  },
);
