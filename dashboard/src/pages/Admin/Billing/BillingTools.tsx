import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  Alert,
  Button,
  Checkbox,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Table,
  Tabs,
  Typography,
} from "antd";
import { RefreshCw } from "lucide-react";
import { request } from "../../../api/request";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../../utils/formatMessageTime";
import { Action, Events, yuan } from "./BillingActions";

type Item = Record<string, unknown>;
const paged = { pageSize: 10, hideOnSinglePage: true };
const micro = (amount?: number | null) =>
  amount == null ? null : Math.round(amount * 1000000);
const asYuan = (value: unknown) =>
  value == null ? undefined : Number(value) / 1000000;
const percent = (v: unknown) =>
  v == null ? "—" : (Number(v) / 10000).toFixed(2) + "%";

export function FinanceTools() {
  const { t } = useTranslation();
  const zone = useServerTimezone();
  const [view, setView] = useState("margin");
  const [rows, setRows] = useState<Item[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [review, setReview] = useState<{ id: number; status: string }>();
  const [group, setGroup] = useState("model");
  const [period, setPeriod] = useState("");
  const labels = (k: string) => t("opsUI." + k);
  const routes: Record<string, string> = {
    events: "payments/events",
    provider: "payments/channels",
    alerts: "billing/alerts",
    invoice: "invoices",
    partner: "channel-partners",
    budget: "billing/model-budgets",
    rules: "billing/alert-rules",
  };
  async function refresh(key = view) {
    setError("");
    setBusy(true);
    setRows([]);
    try {
      const path =
        key === "margin"
          ? "finance/margin?month=" +
            encodeURIComponent(period) +
            "&group_by=" +
            group
          : routes[key];
      setRows((await request<{ items: Item[] }>("/admin/" + path)).items);
    } catch (e) {
      setError(apiErrorMessage(e, t("billingOps.error"), t));
    } finally {
      setBusy(false);
    }
  }
  async function send(path: string, body: Item, method = "POST") {
    try {
      await request("/admin/" + path, { method, body: JSON.stringify(body) });
      setReview(undefined);
      message.success(labels("recovered"));
      await refresh();
    } catch (e) {
      message.error(apiErrorMessage(e, t("billingOps.error"), t));
    }
  }
  const money = (key: string, title: string) => ({
    title,
    dataIndex: key,
    render: yuan,
  });
  const userCol = { title: t("walletUi.walletUser"), dataIndex: "username" };
  const columns = {
    margin: [
      { title: labels(group), dataIndex: "group" },
      money("revenue_micro_cny", t("billingOps.revenue")),
      money("marketing_micro_cny", labels("marketing")),
      money("cost_micro_cny", t("billingOps.cost")),
      money("shadow_cost_micro_cny", labels("shadow")),
      {
        title: t("billingOps.gross_profit"),
        render: (_: unknown, r: Item) =>
          r.missing_cost_count ? (
            <Typography.Text type="warning">
              {labels("missingCosts")}
            </Typography.Text>
          ) : (
            <Typography.Text
              type={Number(r.margin_micro_cny) < 0 ? "danger" : undefined}
            >
              {yuan(r.margin_micro_cny)}
            </Typography.Text>
          ),
      },
      { title: labels("ratio"), dataIndex: "margin_ppm", render: percent },
      { title: labels("hit"), dataIndex: "cache_hit_ppm", render: percent },
    ],
    alerts: [
      {
        title: labels("time"),
        dataIndex: "created_at",
        render: (v: number) => formatServerDateTime(v, zone),
      },
      {
        title: t("walletUi.type"),
        dataIndex: "kind",
        render: (k: string) => t("opsUI." + k, { defaultValue: k }),
      },
      userCol,
      { title: labels("model"), dataIndex: "model_ref" },
      money("amount_micro_cny", t("walletUi.amountLabel")),
      {
        title: t("billingOps.status"),
        render: (_: unknown, r: Item) =>
          r.resolved_at ? (
            labels("resolved")
          ) : (
            <Action
              title={labels("resolve")}
              path={"billing/alerts/" + r.id + "/resolve"}
              done={() => void refresh()}
            />
          ),
      },
    ],
    invoice: [
      userCol,
      { title: t("walletUi.invoiceTitle"), dataIndex: "title" },
      { title: t("billingOps.invoiceMode"), dataIndex: "mode" },
      money("amount_micro_cny", t("walletUi.amountLabel")),
      {
        title: t("billingOps.status"),
        dataIndex: "status",
        render: (v: string) => t("walletUi.status." + v, { defaultValue: v }),
      },
      { title: labels("reference"), dataIndex: "reference" },
      {
        title: labels("invoice"),
        render: (_: unknown, r: Item) => (
          <Space>
            {(r.status === "requested"
              ? ["issued", "rejected"]
              : r.status === "issued"
              ? ["mailed"]
              : []
            ).map((status) => (
              <Button
                key={status}
                size="small"
                onClick={() => setReview({ id: Number(r.id), status })}
              >
                {labels(status)}
              </Button>
            ))}
          </Space>
        ),
      },
    ],
    partner: [
      { title: labels("partner"), dataIndex: "id" },
      { title: labels("name"), dataIndex: "name" },
      {
        title: labels("discountRate"),
        dataIndex: "discount_ppm",
        render: percent,
      },
      {
        title: labels("payTerms"),
        dataIndex: "settlement",
        render: (v: string) => labels(v),
      },
      money("credit_limit_micro_cny", labels("creditLimit")),
    ],
    budget: [
      { title: labels("model"), dataIndex: "model_ref" },
      money("daily_micro_cny", labels("budget")),
    ],
    rules: [
      userCol,
      money("hourly_micro_cny", labels("risk")),
      {
        title: labels("autoFreeze"),
        dataIndex: "freeze_on_spike",
        render: (v: number) => (v ? "✓" : "—"),
      },
    ],
    provider: [
      {
        title: labels("provider"),
        dataIndex: "method",
        render: (v: string) => t("merchantPayment." + v),
      },
      {
        title: t("billingOps.status"),
        dataIndex: "configured",
        render: (v: boolean) => labels(v ? "configured" : "unconfigured"),
      },
    ],
  };
  return (
    <>
      <Tabs
        activeKey={view}
        onChange={(key) => {
          setView(key);
          setRows([]);
          setError("");
          if (key !== "margin") void refresh(key);
        }}
        items={[
          "margin",
          "alerts",
          "invoice",
          "events",
          "provider",
          "partner",
          "budget",
          "rules",
        ].map((key) => ({ key, label: labels(key), disabled: busy }))}
      />
      {view && (
        <>
          <Space wrap style={{ marginBottom: 12 }}>
            {view === "margin" && (
              <>
                <Input
                  type="month"
                  aria-label={t("billingOps.month")}
                  value={period}
                  onChange={(e) => {
                    setPeriod(e.target.value);
                    setRows([]);
                  }}
                />
                <Select
                  style={{ minWidth: 140 }}
                  value={group}
                  options={["model", "campaign", "day"].map((value) => ({
                    value,
                    label: labels(value),
                  }))}
                  onChange={(v) => {
                    setGroup(v);
                    setRows([]);
                  }}
                />
              </>
            )}
            <Button
              icon={<RefreshCw size={14} />}
              disabled={view === "margin" && !period}
              loading={busy}
              onClick={() => void refresh()}
            >
              {t("billingOps.preview")}
            </Button>
          </Space>
          {view === "partner" && (
            <Form
              layout="inline"
              style={{ gap: 8, marginBottom: 16 }}
              initialValues={{ rate: 100, settlement: "prepaid" }}
              onFinish={(v) =>
                send(routes.partner, {
                  name: v.name,
                  discount_ppm: Math.round(v.rate * 10000),
                  settlement: v.settlement,
                  credit_limit_micro_cny: micro(v.limit) || 0,
                })
              }
            >
              <Form.Item
                name="name"
                rules={[{ required: true, whitespace: true }]}
              >
                <Input placeholder={labels("name")} />
              </Form.Item>
              <Form.Item
                name="rate"
                label={labels("discountRate")}
                rules={[{ required: true }]}
              >
                <InputNumber min={0.01} max={100} precision={2} />
              </Form.Item>
              <Form.Item name="settlement">
                <Select
                  options={["prepaid", "net_terms"].map((value) => ({
                    value,
                    label: labels(value),
                  }))}
                />
              </Form.Item>
              <Form.Item name="limit" label={labels("creditLimit")}>
                <InputNumber min={0} precision={2} prefix="¥" />
              </Form.Item>
              <Button htmlType="submit">{labels("newPartner")}</Button>
            </Form>
          )}
          {view === "budget" && (
            <Form
              layout="inline"
              style={{ gap: 8, marginBottom: 16 }}
              onFinish={(v) =>
                send(
                  routes.budget,
                  {
                    model_ref: v.model_ref.trim(),
                    daily_micro_cny: micro(v.limit),
                  },
                  "PUT",
                )
              }
            >
              <Form.Item
                name="model_ref"
                rules={[{ required: true, whitespace: true }]}
              >
                <Input placeholder={labels("model")} />
              </Form.Item>
              <Form.Item
                name="limit"
                label={labels("budget")}
                rules={[{ required: true }]}
              >
                <InputNumber min={0.01} precision={2} prefix="¥" />
              </Form.Item>
              <Button htmlType="submit">{labels("edit")}</Button>
            </Form>
          )}
          {error && <Alert type="error" message={error} />}
          {view === "events" ? (
            <Events items={rows} />
          ) : (
            <Table<Item>
              loading={busy}
              size="small"
              scroll={{ x: "max-content" }}
              pagination={paged}
              rowKey={(r) =>
                String(r.id ?? r.group ?? r.method ?? r.model_ref ?? r.user_id)
              }
              dataSource={rows}
              columns={columns[view as keyof typeof columns]}
            />
          )}
        </>
      )}
      <Modal
        open={!!review}
        destroyOnClose
        title={review && labels(review.status)}
        footer={null}
        onCancel={() => setReview(undefined)}
      >
        <Form
          onFinish={(v) =>
            review &&
            send("invoices/" + review.id + "/review", {
              ...v,
              status: review.status,
            })
          }
        >
          <Form.Item
            name="reference"
            rules={[{ required: true, whitespace: true }]}
          >
            <Input placeholder={labels("reference")} />
          </Form.Item>
          <Button type="primary" htmlType="submit">
            {labels("confirm")}
          </Button>
        </Form>
      </Modal>
    </>
  );
}

export type Profile = {
  ledger?: { items: Item[]; total: number };
  summary?: { active_grants?: Item[] };
  usage?: Item[];
  history?: Item[];
  refunds?: Item[];
  limits?: Item;
};
export function WalletTools({
  uid,
  profile,
  reload,
}: {
  uid: number;
  profile: Profile;
  reload: () => void;
}) {
  const { t } = useTranslation();
  const zone = useServerTimezone();
  const [tab, setTab] = useState("ledger");
  const [page, setPage] = useState(1);
  const [kind, setKind] = useState("all");
  const [bucket, setBucket] = useState("");
  const [ledger, setLedger] = useState<Profile["ledger"]>();
  const labels = (k: string) => t("opsUI." + k);
  const limits = profile.limits || {};
  const data = ledger ?? profile.ledger;
  async function query(p: number, k: string, b: string) {
    try {
      const updated = await request<Profile>(
        "/admin/wallets/" +
          uid +
          "?" +
          new URLSearchParams({ page: String(p), kind: k, bucket: b }),
      );
      setPage(p);
      setKind(k);
      setBucket(b);
      setLedger(updated.ledger);
    } catch (e) {
      message.error(apiErrorMessage(e, t("billingOps.error"), t));
    }
  }
  async function save(path: string, v: Item, method: string) {
    try {
      const r = await request<{ error?: { code: string } }>("/admin/" + path, {
        method,
        body: JSON.stringify(v),
      });
      if (r.error?.code === "APPROVAL_REQUIRED")
        message.info(t("apiErrors.APPROVAL_REQUIRED"));
      else message.success(labels("recovered"));
      setLedger(undefined);
      setPage(1);
      setKind("all");
      setBucket("");
      reload();
    } catch (e) {
      message.error(apiErrorMessage(e, t("billingOps.error"), t));
    }
  }
  const timing = (v: number) => formatServerDateTime(v, zone);
  const bucketCol = {
    title: labels("bucket"),
    dataIndex: "bucket",
    render: (v: string) => (v ? t("walletBuckets." + v) : "—"),
  };
  const dateCol = {
    title: labels("time"),
    dataIndex: "created_at",
    render: timing,
  };
  const amountCol = {
    title: t("walletUi.amountLabel"),
    dataIndex: "amount_micro_cny",
    render: yuan,
  };
  const modelCol = { title: labels("model"), dataIndex: "model_ref" };
  return (
    <div style={{ marginTop: 16 }}>
      <Tabs
        activeKey={tab}
        onChange={setTab}
        items={[
          "ledger",
          "grants",
          "usage",
          "refunds",
          "history",
          "limits",
          "writeoff",
        ].map((key) => ({
          key,
          label: key === "ledger" ? t("walletUi.ledger") : labels(key),
        }))}
      />
      {tab === "ledger" && (
        <>
          <Space wrap style={{ marginBottom: 8 }}>
            <Select
              value={kind}
              style={{ width: 150 }}
              options={[
                "all",
                "consume",
                "redeem",
                "bonus",
                "topup",
                "expire",
                "adjust",
                "debt",
                "debt_repay",
                "refund",
                "reversal",
                "writeoff",
              ].map((value) => ({
                value,
                label:
                  value === "all"
                    ? labels("ledgerFilter")
                    : t("walletUi.kind." + value),
              }))}
              onChange={(v) => void query(1, v, bucket)}
            />
            <Select
              value={bucket}
              style={{ width: 180 }}
              options={["", "paid", "bonus", "promo", "comp"].map((value) => ({
                value,
                label: value
                  ? t("walletBuckets." + value)
                  : labels("bucketFilter"),
              }))}
              onChange={(v) => void query(1, kind, v)}
            />
          </Space>
          <Table<Item>
            size="small"
            rowKey="id"
            dataSource={data?.items}
            scroll={{ x: 600 }}
            pagination={{
              current: page,
              total: data?.total,
              pageSize: 10,
              showSizeChanger: false,
              hideOnSinglePage: true,
              onChange: (p) => void query(p, kind, bucket),
            }}
            columns={[
              dateCol,
              {
                title: t("walletUi.type"),
                dataIndex: "kind",
                render: (v: string) =>
                  t("walletUi.kind." + v, { defaultValue: v }),
              },
              bucketCol,
              modelCol,
              { ...amountCol, dataIndex: "delta_micro_cny" },
            ]}
          />
        </>
      )}
      {tab === "grants" && (
        <Table<Item>
          rowKey="id"
          size="small"
          pagination={paged}
          dataSource={profile.summary?.active_grants}
          columns={[
            bucketCol,
            {
              title: t("billingOps.available"),
              dataIndex: "remaining_micro_cny",
              render: yuan,
            },
            {
              title: labels("expires"),
              dataIndex: "expires_at",
              render: (v: number, row) =>
                row.bucket === "paid" ? labels("permanent") : timing(v),
            },
          ]}
        />
      )}
      {tab === "usage" && (
        <Table<Item>
          rowKey="model_ref"
          size="small"
          pagination={paged}
          dataSource={profile.usage}
          columns={[modelCol, amountCol]}
        />
      )}
      {tab === "refunds" && (
        <Table<Item>
          rowKey="refund_no"
          size="small"
          pagination={paged}
          dataSource={profile.refunds}
          columns={[
            { title: labels("refunds"), dataIndex: "refund_no" },
            amountCol,
            {
              title: t("billingOps.status"),
              dataIndex: "status",
              render: (v: string) => t("walletUi.status." + v),
            },
          ]}
        />
      )}
      {tab === "history" && (
        <Table<Item>
          rowKey="id"
          size="small"
          pagination={paged}
          dataSource={profile.history}
          columns={[
            { ...dateCol, dataIndex: "ts" },
            { title: labels("operator"), dataIndex: "operator" },
            { title: labels("history"), dataIndex: "action" },
          ]}
        />
      )}
      {tab === "limits" && (
        <>
          <Form
            layout="inline"
            style={{ gap: 12 }}
            initialValues={{
              daily: asYuan(limits.daily_cap_micro_cny),
              monthly: asYuan(limits.monthly_cap_micro_cny),
              freeze: !!limits.auto_freeze_on_debt,
            }}
            onFinish={(v) =>
              save(
                "wallets/" + uid + "/limits",
                {
                  daily_cap_micro_cny: micro(v.daily),
                  monthly_cap_micro_cny: micro(v.monthly),
                  auto_freeze_on_debt: v.freeze,
                },
                "PATCH",
              )
            }
          >
            {["daily", "monthly"].map((name) => (
              <Form.Item name={name} key={name} label={labels(name)}>
                <InputNumber min={0} precision={2} prefix="¥" />
              </Form.Item>
            ))}
            <Form.Item valuePropName="checked" name="freeze">
              <Checkbox>{labels("autoDebt")}</Checkbox>
            </Form.Item>
            <Button htmlType="submit">{labels("edit")}</Button>
          </Form>
          <Form
            style={{ marginTop: 16, gap: 12 }}
            layout="inline"
            onFinish={(v) =>
              save(
                "billing/alert-rules",
                {
                  user_id: uid,
                  hourly_micro_cny: micro(v.hourly),
                  freeze_on_spike: !!v.freeze,
                },
                "PUT",
              )
            }
          >
            <Form.Item
              name="hourly"
              label={labels("risk")}
              rules={[{ required: true }]}
            >
              <InputNumber min={0.01} prefix="¥" />
            </Form.Item>
            <Form.Item name="freeze" valuePropName="checked">
              <Checkbox>{labels("autoFreeze")}</Checkbox>
            </Form.Item>
            <Button htmlType="submit">{labels("edit")}</Button>
          </Form>
        </>
      )}
      {tab === "writeoff" && (
        <Form
          layout="inline"
          style={{ gap: 12 }}
          onFinish={(v) => {
            Modal.confirm({
              title: labels("confirm"),
              content: "¥" + v.amount,
              onOk: () =>
                save(
                  "wallets/" + uid + "/debt/writeoff",
                  { amount_cny: String(v.amount), reason: v.reason },
                  "POST",
                ),
            });
          }}
        >
          <Form.Item name="amount" rules={[{ required: true }]}>
            <InputNumber min={0.01} precision={2} prefix="¥" />
          </Form.Item>
          <Form.Item
            name="reason"
            rules={[{ required: true, min: 5, whitespace: true }]}
          >
            <Input placeholder={labels("reason")} />
          </Form.Item>
          <Button htmlType="submit" danger>
            {labels("writeoff")}
          </Button>
        </Form>
      )}
    </div>
  );
}
