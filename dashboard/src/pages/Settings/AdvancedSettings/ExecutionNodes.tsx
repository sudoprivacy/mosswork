import { useState, type ReactNode } from "react";
import {
  Alert,
  Button,
  Descriptions,
  Drawer,
  Space,
  Spin,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import useRequest from "ahooks/es/useRequest";
import { RefreshCw, Server } from "lucide-react";
import { useTranslation } from "react-i18next";
import {
  executionNodesApi,
  type ExecutionNode,
} from "../../../api/modules/executionNodes";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { apiErrorMessage } from "../../../utils/apiError";
import { formatDuration } from "../../../utils/embeddingDownload";
import { formatServerDateTime } from "../../../utils/formatMessageTime";
import { TabPanelHeader } from "./TabPanelHeader";

const page = { pageSize: 10, hideOnSinglePage: true, showSizeChanger: false };
const scroll = { x: "max-content" };
const stateColors: Record<string, string> = {
  ready: "success",
  suspect: "error",
  unknown: "error",
  draining: "warning",
  queued: "processing",
};

function StateTag({ value }: { value: string }) {
  const { t } = useTranslation();
  return (
    <Tag color={stateColors[value]}>
      {t(`executionNodes.states.${value}`, { defaultValue: value })}
    </Tag>
  );
}

const stateTag = (value: string) => <StateTag value={value} />;

function Snapshot<T>({
  load,
  children,
}: {
  load: () => Promise<T>;
  children: (data: T, asOf: number, timezone: string) => ReactNode;
}) {
  const { t } = useTranslation();
  const timezone = useServerTimezone();
  const { data, loading, error, refresh } = useRequest(async () => ({
    result: await load(),
    asOf: Math.floor(Date.now() / 1000),
  }));
  return (
    <>
      <Space wrap style={{ marginBottom: 12 }}>
        <Button
          icon={<RefreshCw size={14} />}
          onClick={refresh}
          loading={loading}
        >
          {t("common.refresh")}
        </Button>
        {data && !error && (
          <Typography.Text type="secondary">
            {t("executionNodes.asOf", {
              time: formatServerDateTime(data.asOf, timezone),
              timezone,
            })}
          </Typography.Text>
        )}
      </Space>
      {error ? (
        <Alert
          type="error"
          showIcon
          message={t("executionNodes.loadError")}
          description={apiErrorMessage(error, t("common.unknownError"), t)}
        />
      ) : data ? (
        children(data.result, data.asOf, timezone)
      ) : (
        <Spin />
      )}
    </>
  );
}

function RunDrawer({
  node,
  runId,
  close,
}: {
  node: string;
  runId: string;
  close: () => void;
}) {
  const { t } = useTranslation();
  return (
    <Drawer
      open
      onClose={close}
      width="min(760px, 100vw)"
      title={t("executionNodes.runReview", { id: runId })}
    >
      <Snapshot load={() => executionNodesApi.run(node, runId)}>
        {({ run, models, tools, last_checkpoint }, _asOf, timezone) => (
          <>
            <Descriptions
              bordered
              size="small"
              column={1}
              items={[
                {
                  key: "state",
                  label: t("executionNodes.state"),
                  children: stateTag(run.state),
                },
                {
                  key: "user",
                  label: t("executionNodes.user"),
                  children: run.user_id,
                },
                {
                  key: "agent",
                  label: t("executionNodes.agent"),
                  children: run.agent_id,
                },
                {
                  key: "thread",
                  label: t("executionNodes.thread"),
                  children: run.thread_id,
                },
                {
                  key: "node",
                  label: t("executionNodes.node"),
                  children: run.node_id ?? "—",
                },
                {
                  key: "incarnation",
                  label: t("executionNodes.incarnation"),
                  children: run.incarnation ?? "—",
                },
                {
                  key: "updated",
                  label: t("executionNodes.updated"),
                  children: formatServerDateTime(run.updated_at, timezone),
                },
                {
                  key: "checkpoint",
                  label: t("executionNodes.checkpoint"),
                  children: last_checkpoint ?? t("executionNodes.noCheckpoint"),
                },
              ]}
            />
            <h4>{t("executionNodes.models")}</h4>
            <Table
              size="small"
              rowKey="reservation_id"
              dataSource={models}
              pagination={page}
              scroll={scroll}
              locale={{ emptyText: t("executionNodes.noModels") }}
              columns={[
                {
                  title: t("executionNodes.reservation"),
                  dataIndex: "reservation_id",
                },
                { title: t("executionNodes.provider"), dataIndex: "provider" },
                {
                  title: t("executionNodes.state"),
                  dataIndex: "state",
                  render: stateTag,
                },
              ]}
            />
            <h4>{t("executionNodes.tools")}</h4>
            <Table
              size="small"
              rowKey="operation_id"
              dataSource={tools}
              pagination={page}
              scroll={scroll}
              locale={{ emptyText: t("executionNodes.noTools") }}
              columns={[
                {
                  title: t("executionNodes.operation"),
                  dataIndex: "operation_id",
                },
                { title: t("executionNodes.device"), dataIndex: "device_id" },
                {
                  title: t("executionNodes.state"),
                  dataIndex: "state",
                  render: stateTag,
                },
              ]}
            />
          </>
        )}
      </Snapshot>
    </Drawer>
  );
}

function NodeDrawer({ node, close }: { node: string; close: () => void }) {
  const { t } = useTranslation();
  const [runId, setRunId] = useState<string | null>(null);
  return (
    <Drawer
      open
      onClose={close}
      width="min(900px, 100vw)"
      title={t("executionNodes.nodeReview", { id: node })}
    >
      <Typography.Paragraph>
        {t("executionNodes.reviewLimit")}
      </Typography.Paragraph>
      <Snapshot load={() => executionNodesApi.review(node)}>
        {({ runs, workspaces }, asOf, timezone) => (
          <>
            <h4>{t("executionNodes.runs")}</h4>
            <Table
              size="small"
              dataSource={runs}
              rowKey="run_id"
              pagination={page}
              scroll={scroll}
              locale={{ emptyText: t("executionNodes.noRuns") }}
              columns={[
                {
                  title: t("executionNodes.run"),
                  dataIndex: "run_id",
                  render: (id: string) => (
                    <Button type="link" onClick={() => setRunId(id)}>
                      {id}
                    </Button>
                  ),
                },
                {
                  title: t("executionNodes.state"),
                  dataIndex: "state",
                  render: stateTag,
                },
                {
                  title: t("executionNodes.elapsed"),
                  dataIndex: "updated_at",
                  render: (updated: number) => formatDuration(asOf - updated),
                },
                {
                  title: t("executionNodes.updated"),
                  dataIndex: "updated_at",
                  key: "updated",
                  render: (updated: number) =>
                    formatServerDateTime(updated, timezone),
                },
                { title: t("executionNodes.user"), dataIndex: "user_id" },
                { title: t("executionNodes.agent"), dataIndex: "agent_id" },
              ]}
            />
            <h4>{t("executionNodes.workspaces")}</h4>
            <Table
              size="small"
              rowKey="agent_id"
              dataSource={workspaces}
              pagination={page}
              scroll={scroll}
              locale={{ emptyText: t("executionNodes.noWorkspaces") }}
              columns={[
                { title: t("executionNodes.agent"), dataIndex: "agent_id" },
                { title: t("executionNodes.user"), dataIndex: "user_id" },
                {
                  title: t("executionNodes.instance"),
                  dataIndex: "instance_id",
                },
                {
                  title: t("executionNodes.state"),
                  dataIndex: "state",
                  render: stateTag,
                },
                { title: t("executionNodes.version"), dataIndex: "version" },
                {
                  title: t("executionNodes.volume"),
                  dataIndex: "volume_name",
                  render: (name: string | null) => name ?? "—",
                },
              ]}
            />
          </>
        )}
      </Snapshot>
      {runId !== null && (
        <RunDrawer
          key={runId}
          node={node}
          runId={runId}
          close={() => setRunId(null)}
        />
      )}
    </Drawer>
  );
}

const loadWorkers = async () =>
  (await executionNodesApi.list()).nodes.filter(
    (node) => node.role === "worker",
  );
const slots = (used: number, total: number) =>
  `${used} / ${Math.max(0, total)}`;

const memory = (bytes: number) => {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(1)} GiB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(0)} MiB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(0)} KiB`;
  return `${bytes} B`;
};

function ClusterSummary({
  workers,
  asOf,
}: {
  workers: ExecutionNode[];
  asOf: number;
}) {
  const { t } = useTranslation();
  const first = workers[0];
  if (first?.cluster_running_limit == null) return null;
  const online = workers.filter(
    (node) => node.state === "ready" && node.lease_until > asOf,
  );
  const sum = (
    field: keyof Pick<
      ExecutionNode,
      | "running_slots"
      | "sandbox_memory_limit_bytes"
      | "sandbox_memory_used_bytes"
    >,
  ) => workers.reduce((total, node) => total + node[field], 0);
  const configured = first.configured_running_slots ?? sum("running_slots");
  const budget =
    first.configured_memory_bytes ?? sum("sandbox_memory_limit_bytes");
  return (
    <Space direction="vertical" style={{ display: "flex", marginBottom: 12 }}>
      <Typography.Text strong>
        {t("executionNodes.cluster", {
          runs: slots(first.cluster_running_count, first.cluster_running_limit),
          memory: `${memory(sum("sandbox_memory_used_bytes"))} / ${memory(
            first.cluster_memory_limit_bytes,
          )}`,
          online: slots(online.length, workers.length),
        })}
      </Typography.Text>
      {(configured !== first.cluster_running_limit ||
        budget !== first.cluster_memory_limit_bytes) && (
        <Alert
          showIcon
          type="warning"
          message={t("executionNodes.mismatch", {
            runs: configured,
            memory: memory(budget),
          })}
        />
      )}
      {workers.map((node) => {
        const offline =
          node.state === "suspect" ||
          node.state === "stopped" ||
          (node.state === "ready" && node.lease_until <= asOf);
        if (!offline && !node.saturated_agent_count) return null;
        return (
          <Alert
            key={node.node_id}
            showIcon
            type={offline ? "error" : "warning"}
            message={`${node.node_id} · ${
              offline
                ? t("executionNodes.offline")
                : t("executionNodes.saturated", {
                    total: node.saturated_agent_count,
                  })
            }`}
          />
        );
      })}
    </Space>
  );
}

export default function ExecutionNodes() {
  const { t } = useTranslation();
  const [selected, setSelected] = useState<string | null>(null);
  return (
    <section>
      <TabPanelHeader
        icon={<Server size={18} />}
        title={t("executionNodes.workers")}
        description={t("executionNodes.slotsHelp")}
      />
      <Snapshot load={loadWorkers}>
        {(workers, asOf, timezone) => (
          <>
            <ClusterSummary workers={workers} asOf={asOf} />
            <Table<ExecutionNode>
              size="small"
              dataSource={workers}
              rowKey="node_id"
              pagination={page}
              scroll={scroll}
              locale={{ emptyText: t("executionNodes.noWorkers") }}
              columns={[
                { title: t("executionNodes.node"), dataIndex: "node_id" },
                {
                  title: t("executionNodes.address"),
                  dataIndex: "address",
                  render: (address: string | null, node) =>
                    address ? (
                      <Tooltip title={node.origin ?? undefined}>
                        <Typography.Text>{address}</Typography.Text>
                      </Tooltip>
                    ) : (
                      "—"
                    ),
                },
                {
                  title: t("executionNodes.state"),
                  dataIndex: "state",
                  render: stateTag,
                },
                {
                  title: t("executionNodes.review"),
                  dataIndex: "node_id",
                  key: "review",
                  render: (node: string) => (
                    <Button size="small" onClick={() => setSelected(node)}>
                      {t("executionNodes.review")}
                    </Button>
                  ),
                },
                {
                  title: t("executionNodes.runningSlots"),
                  render: (_, node) => (
                    <>
                      <div>{slots(node.running_count, node.running_slots)}</div>
                      {node.executing_count != null && (
                        <Typography.Text type="secondary">
                          {t("executionNodes.executionDetail", {
                            active: node.executing_count,
                            approval: node.awaiting_approval_count,
                            cancelling: node.cancel_requested_count,
                          })}
                        </Typography.Text>
                      )}
                    </>
                  ),
                },
                {
                  title: t("executionNodes.queued"),
                  dataIndex: "queued_count",
                },
                {
                  title: t("executionNodes.pendingReview"),
                  render: (_, node) =>
                    node.unknown_held_count != null &&
                    t("executionNodes.reviewSummary", {
                      held: node.unknown_held_count,
                      released: node.unknown_released_count,
                    }),
                },
                {
                  title: t("executionNodes.sandboxSlots"),
                  render: (_, node) =>
                    slots(node.sandbox_count, node.sandbox_slots),
                },
                {
                  title: t("executionNodes.tasksPerSandbox"),
                  dataIndex: "tasks_per_sandbox",
                },
                {
                  title: t("executionNodes.sandboxMemory"),
                  render: (_, node) =>
                    `${memory(node.sandbox_memory_used_bytes)} / ${memory(
                      node.sandbox_memory_limit_bytes,
                    )}`,
                },
                {
                  title: t("executionNodes.usage"),
                  render: (_, node) =>
                    node.sandbox_usage_bytes != null &&
                    node.sandbox_sampled_at != null ? (
                      <>
                        <div>{memory(node.sandbox_usage_bytes)}</div>
                        <Typography.Text type="secondary">
                          {t("executionNodes.sample", {
                            time: formatServerDateTime(
                              node.sandbox_sampled_at,
                              timezone,
                            ),
                          })}
                        </Typography.Text>
                      </>
                    ) : (
                      "—"
                    ),
                },
                {
                  title: t("executionNodes.limits"),
                  render: (_, node) =>
                    node.sandbox_nano_cpus && node.sandbox_pids_limit
                      ? `${node.sandbox_nano_cpus / 1e9} / ${
                          node.sandbox_pids_limit
                        }`
                      : "—",
                },
                {
                  title: t("executionNodes.employees"),
                  dataIndex: "employee_count",
                },
                {
                  title: t("executionNodes.workspaces"),
                  dataIndex: "workspace_count",
                },
                {
                  title: t("executionNodes.updated"),
                  dataIndex: "updated_at",
                  render: (updated: number) =>
                    formatServerDateTime(updated, timezone),
                },
                {
                  title: t("executionNodes.lease"),
                  dataIndex: "lease_until",
                  render: (lease: number) =>
                    formatServerDateTime(lease, timezone),
                },
                {
                  title: t("executionNodes.oldestWait"),
                  dataIndex: "oldest_queued_at",
                  render: (oldest: number | null) =>
                    oldest === null ? "—" : formatDuration(asOf - oldest),
                },
                {
                  title: t("executionNodes.incarnation"),
                  dataIndex: "incarnation",
                },
              ]}
            />
          </>
        )}
      </Snapshot>
      {selected !== null && (
        <NodeDrawer
          key={selected}
          node={selected}
          close={() => setSelected(null)}
        />
      )}
    </section>
  );
}
