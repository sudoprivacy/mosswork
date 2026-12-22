import { useState } from "react";
import {
  Alert,
  Card,
  Col,
  Descriptions,
  Empty,
  Progress,
  Row,
  Segmented,
  Space,
  Spin,
  Tag,
  Typography,
} from "antd";
import { ArrowRight } from "lucide-react";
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
const measurements = [
  ...hostMeasurements,
  "sandbox_cpu",
  "sandbox_memory",
  "running_sandboxes",
  "loaded_experts",
  "running_tasks",
  "acquires",
  "duration",
];
const rejectionReasons = ["shared_memory_full", "node_slots_full", "both"];
const colors = ["#4f7bd9", "#c07024", "#be5870"];
const windows: MonitoringWindow[] = ["1h", "6h", "24h"];
const workerOverviewId = "resource-monitoring-workers";

function workerSectionId(nodeId: string) {
  return `resource-monitoring-worker-${nodeId}`;
}

function display(metric: string, value?: number) {
  if (value == null) return "—";
  switch (metric) {
    case "host_memory":
    case "host_disk":
    case "sandbox_memory":
      return `${(value / 1024 ** 3).toFixed(2)} GiB`;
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
            tickFormatter={(time: number) =>
              formatServerHourMinute(time * 1000, timezone)
            }
          />
          <YAxis
            tickFormatter={(value: number) => display(metrics[0], value)}
            width={68}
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
            {t("resourceMonitoring.noRejections")}
          </Typography.Text>
        ))}
    </>
  );
}

function Telemetry({
  node,
  trackCapacity,
  window,
}: {
  node: string;
  trackCapacity: boolean;
  window: MonitoringWindow;
}) {
  const { t } = useTranslation();
  const timezone = useServerTimezone();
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
      refreshDeps: [window],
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
  const visibleMeasurements = local
    ? hostMeasurements
    : measurements.filter((key) => trackCapacity || key !== "running_tasks");
  const trendMetrics =
    trackCapacity && !local
      ? [...visibleMeasurements, "rejections"]
      : visibleMeasurements;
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
      <Row gutter={[16, 16]}>
        {trendMetrics.map((metric) => {
          const series = snapshot.series[metric];
          const stale = series?.state === "stale" || !!retained;
          const latest = series?.points.at(-1)?.[1];
          return (
            <Col key={metric} xs={24} md={12} xxl={8}>
              <Card
                size="small"
                style={{ height: "100%" }}
                title={t(`resourceMonitoring.${metric}`)}
                extra={
                  latest != null && (
                    <Typography.Text strong>
                      {display(metric, latest)}
                    </Typography.Text>
                  )
                }
              >
                {series?.sampled_at && (
                  <Typography.Text type={stale ? "warning" : "secondary"}>
                    {formatServerDateTime(series.sampled_at, timezone)}
                    {stale && ` · ${t("resourceMonitoring.stale")}`}
                  </Typography.Text>
                )}
                <Trends data={snapshot} metric={metric} />
              </Card>
            </Col>
          );
        })}
      </Row>
    </Space>
  );
}

function usagePercent(used: number, total: number) {
  return Math.min(100, Math.max(0, (used / total) * 100));
}

function WorkerOverview({ capacity }: { capacity: Capacity }) {
  const { t } = useTranslation();
  const timezone = useServerTimezone();
  const { nodes, shared_budget: budget } = capacity;
  const ready = nodes.filter((node) => node.state === "ready").length;
  const totalSlots = nodes.every((node) => node.sandbox_slots != null)
    ? nodes.reduce((total, node) => total + (node.sandbox_slots ?? 0), 0)
    : null;
  const reserved = nodes.reduce(
    (total, node) => total + node.reserved_slots,
    0,
  );
  const title = t("resourceMonitoring.workerOverview");

  return (
    <nav
      id={workerOverviewId}
      className={styles.overview}
      aria-label={title}
      tabIndex={-1}
    >
      <div className={styles.overviewHeader}>
        <Typography.Title level={2} className={styles.overviewTitle}>
          {title}
        </Typography.Title>
        <Typography.Text type="secondary">
          {t("resourceMonitoring.asOf", {
            time: formatServerDateTime(capacity.as_of, timezone),
          })}
        </Typography.Text>
      </div>
      <div className={styles.summary}>
        <div className={styles.stat}>
          <Typography.Text type="secondary">
            {t("resourceMonitoring.workersReady")}
          </Typography.Text>
          <div className={styles.statValue}>
            {ready} <span>/ {nodes.length}</span>
          </div>
        </div>
        <div className={styles.stat}>
          <Typography.Text type="secondary">
            {t("resourceMonitoring.reservations")}
          </Typography.Text>
          <div className={styles.statValue}>
            {reserved}
            {totalSlots != null && <span> / {totalSlots}</span>}
          </div>
          {totalSlots != null && totalSlots > 0 && (
            <Progress
              aria-label={t("resourceMonitoring.reservations")}
              percent={usagePercent(reserved, totalSlots)}
              showInfo={false}
              size="small"
            />
          )}
        </div>
        <div className={styles.stat}>
          <Typography.Text type="secondary">
            {t("resourceMonitoring.budget")}
          </Typography.Text>
          {budget ? (
            <>
              <div className={styles.statValue}>
                {display("host_memory", budget.reserved_bytes)}
                <span> / {display("host_memory", budget.limit_bytes)}</span>
              </div>
              <Progress
                aria-label={t("resourceMonitoring.budget")}
                percent={usagePercent(
                  budget.reserved_bytes,
                  budget.limit_bytes,
                )}
                showInfo={false}
                size="small"
              />
              <Typography.Text type="secondary">
                {t("resourceMonitoring.remainingMemory", {
                  memory: display("host_memory", budget.remaining_bytes),
                })}
              </Typography.Text>
            </>
          ) : (
            <Typography.Text>
              {t(`resourceMonitoring.${capacity.tracking_state}`)}
            </Typography.Text>
          )}
        </div>
      </div>
      {nodes.length === 0 && (
        <Typography.Text type="secondary">
          {t("resourceMonitoring.noWorkers")}
        </Typography.Text>
      )}
      {nodes.length > 0 && (
        <ul className={styles.workerLinks}>
          {nodes.map((node) => (
            <li key={node.node_id}>
              <a
                className={styles.workerLink}
                href={`#${encodeURIComponent(workerSectionId(node.node_id))}`}
                aria-label={node.node_id}
              >
                <div className={styles.workerLinkHeading}>
                  <strong>{node.node_id}</strong>
                  <ArrowRight size={16} aria-hidden="true" />
                </div>
                <div className={styles.workerLinkDetails}>
                  <Tag color={node.state === "ready" ? "success" : undefined}>
                    {t(`executionNodes.states.${node.state}`, {
                      defaultValue: node.state,
                    })}
                  </Tag>
                  <span>
                    {node.sandbox_slots == null
                      ? t("resourceMonitoring.reservedSlotsTotal", {
                          reserved: node.reserved_slots,
                        })
                      : t("resourceMonitoring.workerSlotsTotal", {
                          reserved: node.reserved_slots,
                          total: node.sandbox_slots,
                        })}
                  </span>
                </div>
              </a>
            </li>
          ))}
        </ul>
      )}
    </nav>
  );
}

function WorkerGroup({
  node,
  window,
}: {
  node: WorkerCapacity;
  window: MonitoringWindow;
}) {
  const { t } = useTranslation();
  return (
    <section
      id={workerSectionId(node.node_id)}
      aria-label={node.node_id}
      tabIndex={-1}
      className={styles.workerSection}
    >
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <Space wrap size="middle">
          <Typography.Title level={2} style={{ margin: 0, fontSize: 18 }}>
            {node.node_id}
          </Typography.Title>
          <Typography.Link href={`#${workerOverviewId}`}>
            {t("resourceMonitoring.backToWorkerOverview")}
          </Typography.Link>
        </Space>
        <Card size="small" title={t("resourceMonitoring.slots")}>
          {node.sandbox_slots != null && node.sandbox_slots > 0 && (
            <Progress
              aria-label={t("resourceMonitoring.reservations")}
              percent={usagePercent(node.reserved_slots, node.sandbox_slots)}
              format={(percent) => `${Math.round(percent ?? 0)}%`}
            />
          )}
          <Descriptions size="small" column={{ xs: 1, sm: 2, xl: 4 }}>
            <Descriptions.Item label={t("resourceMonitoring.workerState")}>
              {t(`executionNodes.states.${node.state}`, {
                defaultValue: node.state,
              })}
            </Descriptions.Item>
            <Descriptions.Item label={t("resourceMonitoring.reservations")}>
              {node.reserved_slots} /{" "}
              {node.sandbox_slots ?? t("resourceMonitoring.noSlotLimit")}
            </Descriptions.Item>
            <Descriptions.Item label={t("resourceMonitoring.perSandbox")}>
              {display("sandbox_memory", node.per_sandbox_bytes ?? undefined)}
            </Descriptions.Item>
            <Descriptions.Item label={t("resourceMonitoring.estimate")}>
              {node.new_sandbox_estimate ?? "—"}
              {node.limit_reason && (
                <Typography.Text type="secondary">
                  {" · "}
                  {t(`resourceMonitoring.${node.limit_reason}`)}
                </Typography.Text>
              )}
            </Descriptions.Item>
          </Descriptions>
        </Card>
        <Telemetry node={node.node_id} trackCapacity window={window} />
      </Space>
    </section>
  );
}

export default function ResourceMonitoring() {
  const { t } = useTranslation();
  const [window, setWindow] = useState<MonitoringWindow>("1h");
  const { data, loading, error } = useRequest(
    resourceMonitoringApi.capacity,
    polling,
  );

  return (
    <PageShell title={t("resourceMonitoring.title")}>
      <Space direction="vertical" size="large" style={{ width: "100%" }}>
        <Segmented<MonitoringWindow>
          aria-label={t("resourceMonitoring.window")}
          value={window}
          onChange={setWindow}
          options={windows.map((value) => ({
            value,
            label: t(`resourceMonitoring.window_${value}`),
          }))}
        />
        {error && (
          <Alert
            type="error"
            showIcon
            message={t("resourceMonitoring.capacityError")}
          />
        )}
        {loading && !data && <Spin />}
        {data?.tracking_state === "untracked" && (
          <>
            <Typography.Text type="secondary">
              {t("resourceMonitoring.untracked")}
            </Typography.Text>
            <Telemetry
              key="local"
              node="local"
              trackCapacity={false}
              window={window}
            />
          </>
        )}
        {data && data.tracking_state !== "untracked" && (
          <>
            <WorkerOverview capacity={data} />
            {data.nodes.map((node) => (
              <WorkerGroup key={node.node_id} node={node} window={window} />
            ))}
          </>
        )}
      </Space>
    </PageShell>
  );
}
