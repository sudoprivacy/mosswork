import { useState } from "react";
import {
  Alert,
  Button,
  Empty,
  Progress,
  Segmented,
  Space,
  Spin,
  Tag,
  Typography,
} from "antd";
import { Bot, ChevronRight, Info, RefreshCw, Server } from "lucide-react";
import styles from "./index.module.less";
import useRequest from "ahooks/es/useRequest";
import {
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { useTranslation } from "react-i18next";
import {
  resourceMonitoringApi,
  type Capacity,
  type MonitoringWindow,
  type ResourceSeries,
  type WorkerCapacity,
} from "../../../api/modules/resourceMonitoring";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import PageShell from "../../../layouts/PageShell";
import {
  formatServerDateTime,
  formatServerHourMinute,
} from "../../../utils/formatMessageTime";

const polling = { pollingInterval: 15000, pollingWhenHidden: false };
const hostMeasurements = ["host_cpu", "host_memory", "host_disk"];
const groups = {
  runtime: [
    "running_sandboxes",
    "loaded_experts",
    "running_tasks",
    "sandbox_cpu",
    "sandbox_memory",
  ],
  host: hostMeasurements,
  requests: ["acquires", "duration", "rejections"],
};
const rejectionReasons = ["shared_memory_full", "node_slots_full", "both"];
const colors = ["#4f7bd9", "#c07024", "#be5870"];
const windows: MonitoringWindow[] = ["1h", "6h", "24h"];
function display(metric: string, value?: number) {
  if (value == null) return "—";
  switch (metric) {
    case "host_memory":
    case "host_disk":
    case "sandbox_memory":
      return value < 1024 ** 3
        ? `${Math.round(value / 1024 ** 2)} MiB`
        : `${Number((value / 1024 ** 3).toFixed(2))} GiB`;
    case "host_cpu":
      return `${value.toFixed(1)}%`;
    case "sandbox_cpu":
      return value.toFixed(2);
    case "duration":
      return `${value.toFixed(2)} s`;
    case "acquires":
    case "shared_memory_full":
    case "node_slots_full":
    case "both":
      return String(Math.round(value));
    default:
      return String(value);
  }
}

function Trends({ data, metric }: { data: ResourceSeries; metric: string }) {
  const { t } = useTranslation();
  const timezone = useServerTimezone();
  const isRejectionChart = metric === "rejections";
  const metrics = isRejectionChart ? rejectionReasons : [metric];
  const values = metrics.map((metric) => new Map(data.series[metric]?.points));
  const times = values.flatMap((series) => [...series.keys()]);
  if (!times.length)
    return (
      <Empty
        image={Empty.PRESENTED_IMAGE_SIMPLE}
        description={t(
          `resourceMonitoring.${data.series[metric]?.state ?? "missing"}`,
        )}
      />
    );
  const hasRejections =
    isRejectionChart &&
    values.some((series) => [...series.values()].some((value) => value > 0));
  const incomplete =
    isRejectionChart &&
    metrics.some((key) => data.series[key]?.state !== "fresh");
  const first = Math.min(...times);
  const chart = Array.from(
    { length: Math.floor((data.end - first) / data.step) + 1 },
    (_, i) => {
      const time = first + i * data.step;
      return Object.assign(
        { time },
        Object.fromEntries(
          metrics.map((metric, index) => [
            metric,
            values[index].get(time) ?? null,
          ]),
        ),
      );
    },
  );
  return (
    <>
      <ResponsiveContainer width="100%" height={180} minWidth={0}>
        <LineChart data={chart} margin={{ right: 12 }}>
          <CartesianGrid strokeDasharray="3 3" vertical={false} />
          <XAxis
            dataKey="time"
            minTickGap={28}
            tick={{ fontSize: 11 }}
            tickFormatter={(time: number) =>
              formatServerHourMinute(time * 1000, timezone)
            }
          />
          <YAxis
            tickFormatter={(value: number) => display(metrics[0], value)}
            allowDecimals={
              ![
                "running_sandboxes",
                "loaded_experts",
                "running_tasks",
                "acquires",
                "rejections",
              ].includes(metric)
            }
            width={74}
            tick={{ fontSize: 11 }}
          />
          <Tooltip
            labelFormatter={(time) =>
              formatServerDateTime(Number(time), timezone)
            }
            formatter={(value, key) => [
              display(String(key), Number(value)),
              t(`resourceMonitoring.${key}`),
            ]}
          />
          {metrics.map((metric, index) => (
            <Line
              key={metric}
              type="linear"
              dataKey={metric}
              dot={values[index].size === 1}
              stroke={colors[index]}
              isAnimationActive={false}
            />
          ))}
        </LineChart>
      </ResponsiveContainer>
      {isRejectionChart &&
        (hasRejections ? (
          <Space wrap>
            {metrics.map((metric, index) => (
              <Typography.Text key={metric} style={{ color: colors[index] }}>
                {t(`resourceMonitoring.${metric}`)}
              </Typography.Text>
            ))}
          </Space>
        ) : (
          <Typography.Text type="secondary">
            {t(
              incomplete
                ? "resourceMonitoring.partial"
                : "resourceMonitoring.noRejections",
            )}
          </Typography.Text>
        ))}
    </>
  );
}

function Telemetry({
  node,
  trackCapacity,
  window,
  revision,
}: {
  revision: number;
  node: string;
  trackCapacity: boolean;
  window: MonitoringWindow;
}) {
  const { t } = useTranslation();
  const timezone = useServerTimezone();
  const [group, setGroup] = useState<keyof typeof groups>(
    trackCapacity ? "runtime" : "host",
  );
  const [lastSnapshot, setLastSnapshot] = useState<{
    window: MonitoringWindow;
    data: ResourceSeries;
  }>();
  const {
    data: response,
    loading,
    error,
  } = useRequest(
    async () => ({
      window,
      data: await resourceMonitoringApi.series(node, window),
    }),
    {
      ...polling,
      refreshDeps: [window, revision],
      onSuccess(result) {
        if (result.data.state === "available") setLastSnapshot(result);
      },
    },
  );
  const data = response?.window === window ? response.data : undefined;
  if (!data && loading) return <Spin />;
  const retained =
    data?.state === "unavailable" && lastSnapshot?.window === window
      ? lastSnapshot.data
      : undefined;
  const snapshot = data?.state === "available" ? data : retained;
  if (error || !snapshot) {
    return (
      <Alert
        showIcon
        type="info"
        message={t(
          `resourceMonitoring.${
            error ? "unavailable" : data?.state ?? "missing"
          }`,
        )}
      />
    );
  }
  const local = snapshot.source === "local";
  const trendMetrics = local
    ? hostMeasurements
    : groups[group].filter((key) =>
        trackCapacity
          ? key !== "loaded_experts"
          : !["running_tasks", "rejections"].includes(key),
      );
  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      {retained && (
        <Alert
          showIcon
          type="warning"
          message={t("resourceMonitoring.unavailable")}
        />
      )}
      {local && (
        <Typography.Text type="secondary">
          {t("resourceMonitoring.localHistory")}
        </Typography.Text>
      )}
      {!local && (
        <Segmented<keyof typeof groups>
          value={group}
          onChange={setGroup}
          aria-label={t("resourceMonitoring.groups")}
          options={(["runtime", "host", "requests"] as const).map((value) => ({
            value,
            label: t(`resourceMonitoring.${value}`),
          }))}
        />
      )}
      <div className={styles.charts}>
        {trendMetrics.map((metric) => {
          const series = snapshot.series[metric];
          const stale = series?.state === "stale" || !!retained;
          const latest = series?.points.at(-1)?.[1];
          return (
            <div key={metric} className={styles.chart}>
              <div className={styles.heading}>
                <b>{t(`resourceMonitoring.${metric}`)}</b>
                {latest != null && <strong>{display(metric, latest)}</strong>}
              </div>
              <Typography.Text type={stale ? "warning" : "secondary"}>
                {series?.sampled_at &&
                  formatServerDateTime(series.sampled_at, timezone)}
                {stale && ` · ${t("resourceMonitoring.stale")}`}
              </Typography.Text>
              <Trends data={snapshot} metric={metric} />
            </div>
          );
        })}
      </div>
    </Space>
  );
}

function usagePercent(used: number, total: number) {
  return Math.min(100, Math.max(0, (used / total) * 100));
}

function Meter({
  used,
  total,
  label,
}: {
  used: number;
  total: number | null;
  label: string;
}) {
  if (!total) return null;
  return (
    <Progress
      aria-label={label}
      percent={usagePercent(used, total)}
      strokeColor={used >= total ? "#c07024" : "var(--fn-text-brand)"}
      showInfo={false}
      size="small"
    />
  );
}

function CapacityOverview({ capacity }: { capacity: Capacity }) {
  const { t } = useTranslation();
  const timezone = useServerTimezone();
  const {
    nodes,
    shared_budget: budget,
    additional_sandbox_limit: limit,
  } = capacity;
  const ready = nodes.filter((node) => node.state === "ready");
  const total =
    nodes.length && nodes.every((node) => node.sandbox_slots != null)
      ? nodes.reduce((sum, node) => sum + (node.sandbox_slots ?? 0), 0)
      : null;
  const used = nodes.reduce((sum, node) => sum + node.reserved_slots, 0);
  const blocked = !budget
    ? "uninitialized"
    : !nodes.length
    ? "noWorkers"
    : !ready.length
    ? "noReady"
    : limit === 0
    ? ready.every((node) => node.limit_reason === "both")
      ? "both"
      : ready.every((node) => node.remaining_slots === 0)
      ? "slotsBlocked"
      : "memoryBlocked"
    : null;
  return (
    <section>
      <div className={styles.heading}>
        <h2>{t("resourceMonitoring.overview")}</h2>
        <span>
          {t("resourceMonitoring.asOf", {
            time: formatServerDateTime(capacity.as_of, timezone),
          })}
        </span>
      </div>
      <div className={styles.summary}>
        <div>
          {t("resourceMonitoring.limit")}
          <strong className={styles.limit}>{limit ?? "—"}</strong>
          <small>
            {ready.length &&
            ready.every((node) => node.remaining_slots != null) &&
            limit != null &&
            limit > 0 &&
            ready.reduce((sum, node) => sum + (node.remaining_slots ?? 0), 0) >
              limit
              ? t("resourceMonitoring.memoryLimited")
              : t("resourceMonitoring.placement")}
          </small>
        </div>
        <div>
          {t("resourceMonitoring.reservations")}
          <strong>
            {used}{" "}
            <small>
              {total == null
                ? t("resourceMonitoring.noSlotLimit")
                : `/ ${total}`}
            </small>
          </strong>
          <Meter
            used={used}
            total={total}
            label={t("resourceMonitoring.reservations")}
          />
        </div>
        <div>
          {t("resourceMonitoring.budget")}
          <strong>
            {budget ? display("sandbox_memory", budget.remaining_bytes) : "—"}
          </strong>
          {budget && (
            <small>
              {t("resourceMonitoring.reservedMemory", {
                used: display("sandbox_memory", budget.reserved_bytes),
                total: display("sandbox_memory", budget.limit_bytes),
              })}
            </small>
          )}
        </div>
        <div>
          {t("resourceMonitoring.workersReady")}
          <strong>
            {ready.length} <small>/ {nodes.length}</small>
          </strong>
          <small>
            {nodes.length > 0 && nodes.length === ready.length
              ? t("resourceMonitoring.allReady")
              : t("resourceMonitoring.notReady", {
                  count: nodes.length - ready.length,
                })}
          </small>
        </div>
      </div>
      {blocked && (
        <Alert
          showIcon
          type="warning"
          message={t(`resourceMonitoring.${blocked}`)}
        />
      )}
      <div className={styles.note}>
        <Info size={15} />
        {t("resourceMonitoring.slotRule")}
      </div>
    </section>
  );
}

function Workers({
  nodes,
  current,
  onSelect,
}: {
  nodes: WorkerCapacity[];
  current: WorkerCapacity;
  onSelect: (id: string) => void;
}) {
  const { t } = useTranslation();
  const byExpert = new Map<string, NonNullable<WorkerCapacity["occupants"]>>();
  for (const entry of current.occupants ?? []) {
    const containers = byExpert.get(entry.agent_id) ?? [];
    containers.push(entry);
    byExpert.set(entry.agent_id, containers);
  }
  return (
    <section>
      <div className={styles.heading}>
        <h2>{t("resourceMonitoring.workerOverview")}</h2>
        <span>{t("resourceMonitoring.shared")}</span>
      </div>
      <div className={styles.workers}>
        <div className={styles.labels} aria-hidden>
          {["node", "reservations", "perSandbox", "estimate"].map((key) => (
            <span key={key}>{t(`resourceMonitoring.${key}`)}</span>
          ))}
        </div>
        {nodes.map((node) => (
          <button
            key={node.node_id}
            className={styles.row}
            type="button"
            aria-pressed={node === current}
            onClick={() => onSelect(node.node_id)}
          >
            <span className={styles.name}>
              <Server size={16} />
              <b>{node.node_id}</b>
              <Tag color={node.state === "ready" ? "success" : "warning"}>
                {t(`executionNodes.states.${node.state}`, {
                  defaultValue: node.state,
                })}
              </Tag>
            </span>
            <span className={styles.usage}>
              <span>
                <small>{t("resourceMonitoring.reservations")} </small>
                {node.reserved_slots} /{" "}
                {node.sandbox_slots ?? t("resourceMonitoring.noSlotLimit")}
              </span>
              <Meter
                used={node.reserved_slots}
                total={node.sandbox_slots}
                label={t("resourceMonitoring.reservations")}
              />
            </span>
            <span>
              <small>{t("resourceMonitoring.perSandbox")} </small>
              {display("sandbox_memory", node.per_sandbox_bytes ?? undefined)}
            </span>
            <span>
              <small>{t("resourceMonitoring.estimate")} </small>
              <b>{node.new_sandbox_estimate ?? "—"}</b>
              {node.limit_reason && (
                <Typography.Text type="warning">
                  {" "}
                  · {t(`resourceMonitoring.${node.limit_reason}`)}
                </Typography.Text>
              )}
            </span>
            <ChevronRight size={16} />
          </button>
        ))}
      </div>
      {current.occupants && current.occupants.length > 0 && (
        <div className={styles.occupants}>
          <b>{t("resourceMonitoring.occupants", { node: current.node_id })}</b>
          <ul>
            {Array.from(byExpert, ([id, containers]) => (
              <li key={id}>
                <div>
                  <Bot size={16} />
                  <b>{containers[0].name || t("resourceMonitoring.unknown")}</b>
                  <small>{id}</small>
                  <span>
                    {t("resourceMonitoring.count", {
                      count: containers.length,
                    })}
                  </span>
                </div>
                {containers.map((entry) => (
                  <div key={entry.container_name}>
                    <small>{entry.container_name}</small>
                    <span>{display("sandbox_memory", entry.memory_bytes)}</span>
                  </div>
                ))}
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}

export default function ResourceMonitoring() {
  const { t } = useTranslation();
  const [window, setWindow] = useState<MonitoringWindow>("1h");
  const [selected, setSelected] = useState<string>();
  const [revision, setRevision] = useState(0);
  const {
    data: snapshot,
    loading,
    error,
    refresh,
  } = useRequest(resourceMonitoringApi.capacity, polling);
  const data = error ? undefined : snapshot;
  const local = data?.tracking_state === "untracked";
  const current =
    data?.nodes.find((node) => node.node_id === selected) ?? data?.nodes[0];
  const nodeId = local ? "local" : current?.node_id;
  return (
    <PageShell
      title={t("resourceMonitoring.title")}
      actions={
        <Button
          icon={<RefreshCw size={15} />}
          onClick={() => {
            refresh();
            setRevision((n) => n + 1);
          }}
        >
          {t("resourceMonitoring.refresh")}
        </Button>
      }
    >
      <div className={styles.page}>
        {error && (
          <Alert
            type="error"
            showIcon
            message={t("resourceMonitoring.capacityError")}
          />
        )}
        {loading && !data && <Spin />}
        {data && !local && <CapacityOverview capacity={data} />}
        {current && data && (
          <Workers
            nodes={data.nodes}
            current={current}
            onSelect={setSelected}
          />
        )}
        {nodeId && (
          <section>
            <div className={styles.heading}>
              <h2>
                {local
                  ? t("resourceMonitoring.local")
                  : t("resourceMonitoring.trends", { node: nodeId })}
              </h2>
              <Segmented<MonitoringWindow>
                aria-label={t("resourceMonitoring.window")}
                value={window}
                onChange={setWindow}
                options={windows.map((value) => ({
                  value,
                  label: t(`resourceMonitoring.window_${value}`),
                }))}
              />
            </div>
            {local && (
              <div className={styles.note}>
                {t("resourceMonitoring.untracked")}
              </div>
            )}
            <Telemetry
              key={nodeId}
              node={nodeId}
              trackCapacity={!local}
              window={window}
              revision={revision}
            />
          </section>
        )}
      </div>
    </PageShell>
  );
}
