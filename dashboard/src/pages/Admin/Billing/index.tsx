import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Descriptions,
  Form,
  Input,
  Modal,
  Popconfirm,
  Select,
  Table,
  Typography,
} from "antd";
import { Clock, Coins, CreditCard, Receipt, Scale, Wallet } from "lucide-react";
import PageShell from "../../../layouts/PageShell";
import TabBar, { type TabBarItem } from "../../../components/TabLabel/TabBar";
import { saveDownload } from "../../../api/nativeFileSave";
import { request, requestBlob } from "../../../api/request";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../../utils/formatMessageTime";

import {
  Action,
  CardActions,
  FinanceReference,
  OrderActions,
  OrderSearch,
} from "./BillingActions";
import { WalletTools, type Profile } from "./BillingTools";
import FinanceOperations from "./FinanceOperations";

type BillingTab =
  | "finance"
  | "wallets"
  | "orders"
  | "cards"
  | "holds"
  | "pricing"
  | "reconcile";

const TABS: TabBarItem<BillingTab>[] = [
  { key: "wallets", labelKey: "billingAdmin.tabs.wallets", icon: Wallet },
  { key: "orders", labelKey: "billingAdmin.tabs.orders", icon: Receipt },
  { key: "cards", labelKey: "billingAdmin.tabs.cards", icon: CreditCard },
  { key: "holds", labelKey: "billingAdmin.tabs.holds", icon: Clock },
  { key: "pricing", labelKey: "billingAdmin.tabs.pricing", icon: Coins },
  { key: "finance", labelKey: "billingOps.title", icon: Receipt },
  { key: "reconcile", labelKey: "billingAdmin.tabs.reconcile", icon: Scale },
];

const OFFLINE_METHODS = [
  { value: "bank_transfer", label: "银行转账" },
  { value: "wechat_offline", label: "微信线下" },
  { value: "alipay_offline", label: "支付宝线下" },
  { value: "cash", label: "现金" },
  { value: "agent_on_behalf", label: "代充" },
];

type WalletHit = {
  user_id: number;
  username: string;
  phone_masked: string | null;
};

async function findWallets(query: string) {
  const q = query.trim();
  if (!q) return [];
  const result = await request<{ items: WalletHit[] }>(
    `/admin/wallets?q=${encodeURIComponent(q)}`,
  );
  return result.items;
}

function WalletSelect({
  value,
  onChange,
  id,
}: {
  value?: number;
  onChange?: (id?: number) => void;
  id?: string;
}) {
  const { t } = useTranslation();
  const [matches, setMatches] = useState<WalletHit[]>([]);
  const [loading, setLoading] = useState(false);
  const latest = useRef(0);
  async function search(query: string) {
    const seq = ++latest.current;
    if (value !== undefined) onChange?.();
    setMatches([]);
    setLoading(true);
    try {
      const items = await findWallets(query);
      if (seq === latest.current) setMatches(items);
    } catch (exc) {
      if (seq === latest.current)
        message.error(apiErrorMessage(exc, t("billingOps.error"), t));
    } finally {
      if (seq === latest.current) setLoading(false);
    }
  }
  return (
    <Select
      id={id}
      value={value}
      allowClear
      showSearch
      filterOption={false}
      loading={loading}
      placeholder={t("billingOps.chooseWallet")}
      onSearch={search}
      onChange={onChange}
      options={matches.map((item) => ({
        value: item.user_id,
        label: [item.username, item.phone_masked].filter(Boolean).join(" · "),
      }))}
    />
  );
}

type WalletDetail = Profile & {
  summary?: {
    available_cny?: string;
    reserved_micro_cny?: number;
    debt_micro_cny?: number;
    account_status?: string;
    low_balance_alert?: boolean;
    buckets?: { bucket: string; remaining_cny: string }[];
  };
  recharge_orders?: {
    order_no: string;
    status: string;
    principal_cny: string;
  }[];
};

type PriceRow = {
  id: number;
  model_ref: string;
  input_cny_per_1m: string;
  output_cny_per_1m: string;
  cost_cache_read_cny_per_1m?: string | null;
  cost_cache_write_cny_per_1m?: string | null;
  active?: boolean;
  locked_at?: number;
  version_note?: string;
  cost_input_cny_per_1m?: string;
  cost_output_cny_per_1m?: string;
  cache_read_cny_per_1m?: string;
  cache_write_cny_per_1m?: string;
  hold_cap_cny?: string | null;
  unit_price_cny?: string | null;
  cost_unit_price_cny?: string | null;
  enabled: boolean;
  effective_from: number;
};

type ReconcileBucket = {
  ledger_micro_cny: number;
  remaining_micro_cny: number;
  error_micro_cny: number;
};

type CardRevenue = {
  recognized_sale_micro_cny?: number;
  deferred_sale_micro_cny?: number;
  unredeemed_face_micro_cny?: number;
  discount_micro_cny?: number;
  reversal_sale_micro_cny?: number;
  unredeemed_count?: number;
  redeemed_count?: number;
};

type ReconcileReport = {
  conservation_ok?: boolean;
  conservation_error_micro_cny?: number;
  ledger_delta_micro_cny?: number;
  active_remaining_micro_cny?: number;
  debt_side_delta_micro_cny?: number;
  debt_accounts_micro_cny?: number;
  debt_side_error_micro_cny?: number;
  global_conservation_error_micro_cny?: number;
  buckets?: Record<string, ReconcileBucket>;
  card_revenue?: CardRevenue;
};

function formatMicroCny(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return `¥${(value / 1_000_000).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 6,
  })}`;
}

function accountStatusLabel(status: string | undefined): string {
  if (status === "active") return "正常";
  if (status === "frozen") return "已冻结";
  if (status === "closed") return "已关闭";
  if (!status) return "—";
  return "未知";
}

const nowrap = { whiteSpace: "nowrap" as const };

export default function AdminBillingPage() {
  const { t } = useTranslation();
  const [tab, setTab] = useState<BillingTab>("wallets");
  const [wallets, setWallets] = useState<WalletHit[]>([]);
  const walletRequest = useRef(0);
  const [selectedUser, setSelectedUser] = useState<number | null>(null);
  const [walletDetail, setWalletDetail] = useState<WalletDetail | null>(null);
  const [orders, setOrders] = useState<Record<string, unknown>[]>([]);
  const [cards, setCards] = useState<Record<string, unknown>[]>([]);
  const [holds, setHolds] = useState<Record<string, unknown>[]>([]);
  const [cardExport, setCardExport] = useState<{
    blob: Blob;
    name: string;
    password: string;
  } | null>(null);
  const [reconcile, setReconcile] = useState<ReconcileReport | null>(null);
  const [refunds, setRefunds] = useState<Record<string, unknown>[]>([]);
  const [approvals, setApprovals] = useState<Record<string, unknown>[]>([]);
  const [prices, setPrices] = useState<PriceRow[]>([]);
  const [pricingForm] = Form.useForm();
  const [payoutTarget, setPayoutTarget] = useState<string | null>(null);
  const [payoutRef, setPayoutRef] = useState("");
  const [rejectTarget, setRejectTarget] = useState<string | null>(null);
  const [rejectReason, setRejectReason] = useState("");
  const [freezeOpen, setFreezeOpen] = useState<"freeze" | "unfreeze" | null>(
    null,
  );
  const [freezeReason, setFreezeReason] = useState("");
  const [adjustOpen, setAdjustOpen] = useState(false);
  const [orderOpen, setOrderOpen] = useState(false);
  const [refundOpen, setRefundOpen] = useState(false);
  const [reverseOpen, setReverseOpen] = useState(false);
  const [issueOpen, setIssueOpen] = useState(false);
  const [stockOpen, setStockOpen] = useState(false);
  const [returnOpen, setReturnOpen] = useState(false);
  const [stockCard, setStockCard] = useState<Record<string, unknown> | null>(
    null,
  );
  const [returnCard, setReturnCard] = useState<string | null>(null);
  const [writeoffOpen, setWriteoffOpen] = useState(false);
  const timeZone = useServerTimezone();

  function loadWallet(id: number) {
    const seq = ++walletRequest.current;
    void request<WalletDetail>(`/admin/wallets/${id}`)
      .then((detail) => {
        if (seq !== walletRequest.current) return;
        setWalletDetail(detail);
        setSelectedUser(id);
      })
      .catch((exc: unknown) =>
        message.error(apiErrorMessage(exc, t("billingOps.error"), t)),
      );
  }

  const [page, setPage] = useState(1);
  const [more, setMore] = useState(false);
  const [filter, setFilter] = useState("");
  const [cardQuery, setCardQuery] = useState("");
  const latestOrders = useRef(0);
  function loadOrders(next = page, query = filter) {
    const seq = ++latestOrders.current;
    setFilter(query);
    setPage(next);
    void request<{ items: Record<string, unknown>[]; has_more: boolean }>(
      "/admin/recharge-orders?page=" + next + "&" + query,
    )
      .then((data) => {
        if (seq === latestOrders.current) {
          setOrders(data.items);
          setMore(data.has_more);
        }
      })
      .catch((e) =>
        message.error(apiErrorMessage(e, t("billingOps.error"), t)),
      );
    void request<{ items: Record<string, unknown>[] }>("/admin/refunds")
      .then((data) => setRefunds(data.items))
      .catch(() => setRefunds([]));
    void request<{ items: Record<string, unknown>[] }>("/admin/approvals")
      .then((data) => setApprovals(data.items))
      .catch(() => setApprovals([]));
  }
  function loadCards(q = cardQuery) {
    void request<{ items: Record<string, unknown>[] }>(
      "/admin/cards?q=" + encodeURIComponent(q.trim()),
    )
      .then((data) => setCards(data.items))
      .catch((e) =>
        message.error(apiErrorMessage(e, t("billingOps.error"), t)),
      );
  }
  function loadHolds() {
    void request<{ items: Record<string, unknown>[] }>(
      "/admin/finance/unsettled-usage",
    )
      .then((payload) => setHolds(payload.items))
      .catch(() => setHolds([]));
  }

  function loadPrices() {
    void request<{ items: PriceRow[] }>("/admin/pricing")
      .then((payload) => setPrices(payload.items))
      .catch(() => setPrices([]));
  }

  function loadReconcile() {
    void request<ReconcileReport>("/admin/finance/reconciliation")
      .then((payload) => setReconcile(payload))
      .catch((exc: unknown) => message.error(apiErrorMessage(exc, "对账失败")));
  }

  function selectTab(key: BillingTab) {
    setTab(key);
    if (key === "orders") loadOrders(1, "");
    if (key === "cards") loadCards();
    if (key === "holds") loadHolds();
    if (key === "pricing") loadPrices();
    if (key === "reconcile") loadReconcile();
  }

  const statusColumn = {
    title: t("billingOps.status"),
    dataIndex: "status",
    render: (status: string) =>
      t("walletUi.status." + status, { defaultValue: status }),
  };
  const usernameColumn = {
    title: t("walletUi.walletUser"),
    dataIndex: "username",
    render: (name?: string) => name || "—",
  };
  const requesterColumn = {
    title: t("billingOps.requester"),
    dataIndex: "requester_name",
    render: (name?: string) => name || "—",
  };
  const bucketColumn = {
    title: "分桶",
    dataIndex: "bucket",
    render: (bucket: string) =>
      t("walletBuckets." + bucket, { defaultValue: bucket }),
  };

  const panels = [
    {
      key: "finance",
      label: t("billingOps.title"),
      children: <FinanceOperations />,
    },
    {
      key: "wallets",
      label: "钱包",
      children: (
        <Card>
          <Form
            layout="inline"
            onFinish={async (values: { q: string }) => {
              const seq = ++walletRequest.current;
              setSelectedUser(null);
              setWalletDetail(null);
              setWallets([]);
              try {
                const items = await findWallets(values.q);
                if (seq === walletRequest.current) setWallets(items);
              } catch (exc) {
                if (seq === walletRequest.current)
                  message.error(apiErrorMessage(exc, t("billingOps.error"), t));
              }
            }}
          >
            <Form.Item
              name="q"
              rules={[
                {
                  required: true,
                  whitespace: true,
                  message: t("billingOps.searchWallet"),
                },
              ]}
            >
              <Input
                allowClear
                placeholder={t("billingOps.searchWallet")}
                style={{ width: "min(300px, 68vw)" }}
              />
            </Form.Item>
            <Button htmlType="submit" type="primary">
              查询
            </Button>
          </Form>
          <Table
            style={{ marginTop: 16 }}
            rowKey="user_id"
            dataSource={wallets}
            pagination={false}
            columns={[
              usernameColumn,
              { title: "手机", dataIndex: "phone_masked" },
              {
                title: "操作",
                render: (_value, row) => (
                  <Button onClick={() => loadWallet(row.user_id)}>详情</Button>
                ),
              },
            ]}
          />
          {selectedUser ? (
            <Card
              title={
                wallets.find((item) => item.user_id === selectedUser)?.username
              }
              style={{ marginTop: 16 }}
            >
              <Descriptions size="small" column={2}>
                <Descriptions.Item label="可用余额">
                  ¥{walletDetail?.summary?.available_cny ?? "--"}
                </Descriptions.Item>
                <Descriptions.Item label="账户状态">
                  {accountStatusLabel(walletDetail?.summary?.account_status)}
                </Descriptions.Item>
                <Descriptions.Item label="预占">
                  {formatMicroCny(walletDetail?.summary?.reserved_micro_cny)}
                </Descriptions.Item>
                <Descriptions.Item label="欠款">
                  {formatMicroCny(walletDetail?.summary?.debt_micro_cny)}
                </Descriptions.Item>
              </Descriptions>
              <Table
                style={{ marginTop: 12 }}
                size="small"
                pagination={false}
                rowKey="bucket"
                dataSource={walletDetail?.summary?.buckets ?? []}
                columns={[
                  bucketColumn,
                  { title: "余额", dataIndex: "remaining_cny" },
                ]}
              />
              <Table
                style={{ marginTop: 12 }}
                size="small"
                pagination={false}
                rowKey="order_no"
                dataSource={walletDetail?.recharge_orders ?? []}
                columns={[
                  { title: "充值单", dataIndex: "order_no" },
                  statusColumn,
                  { title: "本金", dataIndex: "principal_cny" },
                ]}
              />
              <Button
                style={{ marginTop: 12 }}
                onClick={() => {
                  setFreezeReason("");
                  setFreezeOpen("freeze");
                }}
              >
                冻结
              </Button>
              <Button
                style={{ marginLeft: 8 }}
                onClick={() => {
                  setFreezeReason("");
                  setFreezeOpen("unfreeze");
                }}
              >
                解冻
              </Button>
              <Button
                style={{ marginLeft: 8 }}
                onClick={() => setAdjustOpen(true)}
              >
                调账
              </Button>
              {walletDetail && (
                <WalletTools
                  key={selectedUser}
                  uid={selectedUser}
                  profile={walletDetail}
                  reload={() => loadWallet(selectedUser)}
                />
              )}
            </Card>
          ) : null}
        </Card>
      ),
    },
    {
      key: "orders",
      label: "充值单",
      children: (
        <Card>
          <Button type="primary" onClick={() => setOrderOpen(true)}>
            新建充值
          </Button>
          <Button style={{ marginLeft: 8 }} onClick={() => setRefundOpen(true)}>
            申请退款
          </Button>
          <Button
            style={{ marginLeft: 8 }}
            onClick={() => setReverseOpen(true)}
          >
            冲红
          </Button>
          <OrderSearch page={page} more={more} load={loadOrders} />
          <Table
            scroll={{ x: 950 }}
            style={{ marginTop: 16 }}
            rowKey={(row) => String(row.order_no)}
            dataSource={orders}
            pagination={false}
            columns={[
              { title: "单号", dataIndex: "order_no" },
              usernameColumn,
              { title: "本金", dataIndex: "principal_cny" },
              statusColumn,
              {
                title: t("walletUi.source.title"),
                dataIndex: "method",
                render: (v: string, row) =>
                  t("merchantPayment." + v, {
                    defaultValue: t("walletUi.source." + v, {
                      defaultValue: t("opsUI." + row.channel),
                    }),
                  }),
              },
              {
                title: "操作",
                render: (_value, row) => (
                  <>
                    <OrderActions row={row} reload={() => loadOrders()} />
                    {row.status === "pending" && row.channel === "offline" ? (
                      <Popconfirm
                        title="确认这笔充值已到账？"
                        onConfirm={() => {
                          void request<{ error?: { code: string } }>(
                            `/admin/recharge-orders/${String(
                              row.id,
                            )}/confirm-paid`,
                            { method: "POST" },
                          )
                            .then((result) => {
                              if (result.error?.code === "APPROVAL_REQUIRED")
                                message.info(t("apiErrors.APPROVAL_REQUIRED"));
                              else message.success("已确认到账");
                              loadOrders();
                            })
                            .catch((exc: unknown) =>
                              message.error(apiErrorMessage(exc, "确认失败")),
                            );
                        }}
                      >
                        <Button>确认到账</Button>
                      </Popconfirm>
                    ) : null}
                  </>
                ),
              },
            ]}
          />
          <Button style={{ marginTop: 16 }} onClick={() => loadOrders()}>
            刷新订单、退款与复核
          </Button>
          <Table
            style={{ marginTop: 16 }}
            rowKey={(row) => String(row.id)}
            dataSource={refunds}
            pagination={false}
            columns={[
              { title: "退款", dataIndex: "refund_no" },
              statusColumn,
              { title: "金额", dataIndex: "amount_cny" },
              usernameColumn,
              requesterColumn,
              {
                title: "操作",
                render: (_value, row) => (
                  <>
                    {Boolean(row.invoice_reversal) &&
                      ["approved", "paid"].includes(String(row.status)) &&
                      (row.red_reference ? (
                        <span>{String(row.red_reference)}</span>
                      ) : (
                        <FinanceReference
                          path={"refunds/" + row.id + "/red-invoice"}
                          done={() => loadOrders()}
                        />
                      ))}
                    {row.status === "requested" && (
                      <Popconfirm
                        title="确认批准这笔退款？"
                        onConfirm={() => {
                          void request(
                            `/admin/refunds/${String(row.id)}/approve`,
                            { method: "POST" },
                          )
                            .then(() => {
                              message.success("已批准");
                              loadOrders();
                            })
                            .catch((exc: unknown) =>
                              message.error(apiErrorMessage(exc, "批准失败")),
                            );
                        }}
                      >
                        <Button>批准</Button>
                      </Popconfirm>
                    )}
                    {row.status === "approved" &&
                      row.payout_method === "original" && (
                        <Action
                          path={"refunds/" + row.id + "/pay-original"}
                          done={() => loadOrders()}
                          title={t("opsUI.original")}
                        />
                      )}
                    {row.status === "approved" &&
                      row.payout_method !== "original" &&
                      row.payout_method !== "reversal" && (
                        <Button
                          style={{ marginLeft: 8 }}
                          onClick={() => {
                            setPayoutRef("");
                            setPayoutTarget(String(row.id));
                          }}
                        >
                          登记打款
                        </Button>
                      )}
                    {row.status === "requested" && (
                      <Button
                        style={{ marginLeft: 8 }}
                        onClick={() => {
                          void request(
                            `/admin/refunds/${String(row.id)}/reject`,
                            {
                              method: "POST",
                            },
                          )
                            .then(() => {
                              message.success("已拒绝");
                              loadOrders();
                            })
                            .catch((exc) =>
                              message.error(
                                apiErrorMessage(exc, "拒绝失败", t),
                              ),
                            );
                        }}
                      >
                        拒绝
                      </Button>
                    )}
                  </>
                ),
              },
            ]}
          />
          <Typography.Title level={5}>大额复核</Typography.Title>
          <Table
            rowKey={(row) => String(row.id)}
            dataSource={approvals}
            pagination={false}
            columns={[
              { title: "复核", dataIndex: "id" },
              {
                title: "类型",
                dataIndex: "kind",
                render: (kind: string) =>
                  t("walletUi.kind." + kind, { defaultValue: kind }),
              },
              usernameColumn,
              requesterColumn,
              {
                title: t("billingOps.orderOrBatch"),
                render: (_, row) =>
                  String(
                    row.order_no ||
                      (row.kind === "batch_recharge" ? row.target_id : "—"),
                  ),
              },
              statusColumn,
              {
                title: "操作",
                render: (_value, row) => (
                  <>
                    <Popconfirm
                      title="确认批准这笔复核？"
                      onConfirm={() => {
                        void request(
                          `/admin/approvals/${String(row.id)}/approve`,
                          { method: "POST" },
                        )
                          .then(() => {
                            message.success("已批准复核");
                            loadOrders();
                          })
                          .catch((exc: unknown) =>
                            message.error(apiErrorMessage(exc, "批准失败")),
                          );
                      }}
                    >
                      <Button>批准</Button>
                    </Popconfirm>
                    <Button
                      style={{ marginLeft: 8 }}
                      onClick={() => {
                        setRejectReason("");
                        setRejectTarget(String(row.id));
                      }}
                    >
                      驳回
                    </Button>
                  </>
                ),
              },
            ]}
          />
        </Card>
      ),
    },
    {
      key: "cards",
      label: "充值卡",
      children: (
        <Card>
          <Button type="primary" onClick={() => setIssueOpen(true)}>
            制卡
          </Button>
          {cardExport ? (
            <>
              <Typography.Paragraph copyable style={{ marginTop: 12 }}>
                {t("billingOps.archivePassword")} {cardExport.password}
              </Typography.Paragraph>
              <Button
                onClick={() => {
                  void saveDownload(cardExport.blob, cardExport.name).catch(
                    (error) =>
                      message.error(
                        apiErrorMessage(error, t("billingOps.error")),
                      ),
                  );
                }}
              >
                {t("billingOps.saveCardArchive")}
              </Button>
            </>
          ) : null}
          <Input.Search
            style={{ width: "min(320px,100%)", margin: "12px 8px" }}
            placeholder={t("opsUI.cardQuery")}
            allowClear
            value={cardQuery}
            onChange={(e) => setCardQuery(e.target.value)}
            onSearch={(q) => loadCards(q)}
          />
          <Button onClick={() => loadCards()}>刷新</Button>
          <Table
            style={{ marginTop: 16 }}
            rowKey={(row) => String(row.card_no)}
            dataSource={cards}
            scroll={{ x: 1100 }}
            pagination={{ hideOnSinglePage: true, pageSize: 20 }}
            columns={[
              { title: "卡号", dataIndex: "card_no" },
              statusColumn,
              { title: "批次", dataIndex: "batch_id" },
              {
                title: t("billingOps.redeemer"),
                dataIndex: "redeemed_by_username",
                render: (name?: string) => name || "—",
              },
              {
                title: "操作",
                render: (_value, row) => (
                  <>
                    <Button
                      onClick={() => {
                        setStockCard(row);
                        setStockOpen(true);
                      }}
                    >
                      出库
                    </Button>
                    <Popconfirm
                      title="确认作废这张卡？"
                      onConfirm={() => {
                        void request(
                          `/admin/cards/${String(row.card_no)}/void`,
                          {
                            method: "POST",
                          },
                        )
                          .then(() => {
                            message.success("已作废");
                            loadCards();
                          })
                          .catch((exc: unknown) =>
                            message.error(apiErrorMessage(exc, "作废失败")),
                          );
                      }}
                    >
                      <Button style={{ marginLeft: 8 }}>作废</Button>
                    </Popconfirm>
                    <Popconfirm
                      title="确认挂失这张卡？"
                      onConfirm={() => {
                        void request(
                          `/admin/cards/${String(row.card_no)}/loss`,
                          {
                            method: "POST",
                          },
                        )
                          .then(() => {
                            message.success("已挂失");
                            loadCards();
                          })
                          .catch((exc: unknown) =>
                            message.error(apiErrorMessage(exc, "挂失失败")),
                          );
                      }}
                    >
                      <Button style={{ marginLeft: 8 }}>挂失</Button>
                    </Popconfirm>
                    <Button
                      style={{ marginLeft: 8 }}
                      onClick={() => {
                        setReturnCard(String(row.card_no));
                        setReturnOpen(true);
                      }}
                    >
                      退卡
                    </Button>
                    <CardActions row={row} reload={() => loadCards()} />
                  </>
                ),
              },
            ]}
          />
        </Card>
      ),
    },
    {
      key: "holds",
      label: "未结算",
      children: (
        <Card>
          <Button type="primary" onClick={() => setWriteoffOpen(true)}>
            人工核销
          </Button>
          <Table
            style={{ marginTop: 16 }}
            rowKey={(row) => String(row.id)}
            dataSource={holds}
            pagination={false}
            columns={[
              { title: "Hold", dataIndex: "id" },
              usernameColumn,
              { title: "模型", dataIndex: "model_ref" },
              { title: t("walletUi.amountLabel"), dataIndex: "amount_cny" },
              { title: t("opsUI.attempts"), dataIndex: "retry_count" },
              { title: "错误", dataIndex: "last_error" },
              {
                title: t("opsUI.retry"),
                render: (_, row) => (
                  <Action
                    path="finance/unsettled-usage/retry"
                    body={{ hold_ids: [row.id] }}
                    done={() => loadHolds()}
                    title={t("opsUI.retry")}
                  />
                ),
              },
            ]}
          />
        </Card>
      ),
    },
    {
      key: "pricing",
      label: "计价",
      children: (
        <Card>
          <Alert
            type="info"
            showIcon
            style={{ marginBottom: 16 }}
            message={t("billingAdmin.pricingHint")}
          />
          <Table
            style={{ marginBottom: 16 }}
            rowKey="id"
            dataSource={prices}
            pagination={false}
            scroll={{ x: "max-content" }}
            onRow={(row) => ({
              onClick: () => {
                pricingForm.setFieldsValue({
                  model_ref: row.model_ref,
                  input_cny_per_1m: row.input_cny_per_1m,
                  output_cny_per_1m: row.output_cny_per_1m,
                  cost_cache_read_cny_per_1m: row.cost_cache_read_cny_per_1m,
                  cost_cache_write_cny_per_1m: row.cost_cache_write_cny_per_1m,
                  cost_unit_price_cny: row.cost_unit_price_cny,
                  version_note: row.version_note,
                  effective_from: undefined,
                  override_reason: undefined,
                  cost_input_cny_per_1m: row.cost_input_cny_per_1m,
                  cost_output_cny_per_1m: row.cost_output_cny_per_1m,
                  unit_price_cny: row.unit_price_cny ?? "",
                  hold_cap_cny: row.hold_cap_cny ?? "",
                  cache_read_cny_per_1m: row.cache_read_cny_per_1m ?? "",
                  cache_write_cny_per_1m: row.cache_write_cny_per_1m ?? "",
                });
              },
              style: { cursor: "pointer" },
            })}
            columns={[
              {
                title: <span style={nowrap}>类型</span>,
                dataIndex: "model_ref",
                onCell: () => ({ style: nowrap }),
                render: (value: string) =>
                  value.startsWith("plugin:") ? "插件" : "模型",
              },
              {
                title: <span style={nowrap}>模型 / 插件</span>,
                dataIndex: "model_ref",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>输入售价</span>,
                dataIndex: "input_cny_per_1m",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>输出售价</span>,
                dataIndex: "output_cny_per_1m",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>输入成本</span>,
                dataIndex: "cost_input_cny_per_1m",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>输出成本</span>,
                dataIndex: "cost_output_cny_per_1m",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>缓存读售价</span>,
                dataIndex: "cache_read_cny_per_1m",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>缓存写售价</span>,
                dataIndex: "cache_write_cny_per_1m",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>插件单价</span>,
                dataIndex: "unit_price_cny",
                onCell: () => ({ style: nowrap }),
                render: (value: string | null) => value || "—",
              },
              {
                title: <span style={nowrap}>插件成本</span>,
                dataIndex: "cost_unit_price_cny",
                onCell: () => ({ style: nowrap }),
                render: (value: string | null) => value || "—",
              },
              {
                title: <span style={nowrap}>预占上限</span>,
                dataIndex: "hold_cap_cny",
                onCell: () => ({ style: nowrap }),
                render: (value: string | null) => value || "—",
              },
              {
                title: t("opsUI.versions"),
                render: (_, r: PriceRow) => {
                  const below =
                    Number(r.input_cny_per_1m) <
                      Number(r.cost_input_cny_per_1m) ||
                    Number(r.output_cny_per_1m) <
                      Number(r.cost_output_cny_per_1m) ||
                    Number(r.unit_price_cny) < Number(r.cost_unit_price_cny);
                  return (
                    <Typography.Text type={below ? "danger" : undefined}>
                      {[
                        below ? t("opsUI.below") : "",
                        r.locked_at ? t("opsUI.locked") : "",
                        r.version_note,
                      ]
                        .filter(Boolean)
                        .join(" · ") || "—"}
                    </Typography.Text>
                  );
                },
              },
              {
                title: <span style={nowrap}>状态</span>,
                dataIndex: "active",
                onCell: () => ({ style: nowrap }),
                render: (value: boolean) => (value ? "生效" : "停用"),
              },
              {
                title: <span style={nowrap}>生效时间</span>,
                dataIndex: "effective_from",
                onCell: () => ({ style: nowrap }),
                render: (value: number) =>
                  formatServerDateTime(value, timeZone),
              },
            ]}
          />
          <Form
            form={pricingForm}
            layout="vertical"
            onFinish={async (values: Record<string, string>) => {
              try {
                await request("/admin/pricing", {
                  method: "PUT",
                  body: JSON.stringify({
                    model_ref: values.model_ref,
                    cost_cache_read_cny_per_1m:
                      values.cost_cache_read_cny_per_1m || null,
                    cost_cache_write_cny_per_1m:
                      values.cost_cache_write_cny_per_1m || null,
                    cost_unit_price_cny: values.cost_unit_price_cny || null,
                    effective_from: values.effective_from
                      ? Number(values.effective_from)
                      : null,
                    version_note: values.version_note || null,
                    input_cny_per_1m: values.input_cny_per_1m,
                    output_cny_per_1m: values.output_cny_per_1m,
                    cost_input_cny_per_1m: values.cost_input_cny_per_1m || null,
                    cost_output_cny_per_1m:
                      values.cost_output_cny_per_1m || null,
                    unit_price_cny: values.unit_price_cny || null,
                    hold_cap_cny: values.hold_cap_cny || null,
                    cache_read_cny_per_1m: values.cache_read_cny_per_1m || null,
                    cache_write_cny_per_1m:
                      values.cache_write_cny_per_1m || null,
                    effective_to: values.effective_to
                      ? Number(values.effective_to)
                      : null,
                    currency_note: values.currency_note || null,
                    override_reason: values.override_reason || null,
                  }),
                });
                message.success("已保存计价");
                loadPrices();
              } catch (exc) {
                message.error(apiErrorMessage(exc, "保存失败"));
              }
            }}
          >
            <Form.Item
              name="model_ref"
              label="模型"
              rules={[{ required: true }]}
            >
              <Input />
            </Form.Item>
            <Form.Item
              name="input_cny_per_1m"
              label="输入单价 / 百万"
              rules={[{ required: true }]}
            >
              <Input />
            </Form.Item>
            <Form.Item
              name="output_cny_per_1m"
              label="输出单价 / 百万"
              rules={[{ required: true }]}
            >
              <Input />
            </Form.Item>
            <Form.Item name="cost_input_cny_per_1m" label="输入成本">
              <Input />
            </Form.Item>
            <Form.Item name="cost_output_cny_per_1m" label="输出成本">
              <Input />
            </Form.Item>
            {[
              ["cost_cache_read_cny_per_1m", "cacheRead"],
              ["cost_cache_write_cny_per_1m", "cacheWrite"],
              ["cost_unit_price_cny", "unitCost"],
              ["effective_from", "start"],
              ["version_note", "versionNote"],
            ].map(([name, key]) => (
              <Form.Item key={name} name={name} label={t("opsUI." + key)}>
                <Input />
              </Form.Item>
            ))}
            <Form.Item name="unit_price_cny" label="插件单价">
              <Input />
            </Form.Item>
            <Form.Item name="hold_cap_cny" label="预占上限">
              <Input />
            </Form.Item>
            <Form.Item name="cache_read_cny_per_1m" label="缓存读售价 / 百万">
              <Input />
            </Form.Item>
            <Form.Item name="cache_write_cny_per_1m" label="缓存写售价 / 百万">
              <Input />
            </Form.Item>
            <Form.Item name="effective_to" label="失效时间（unix）">
              <Input />
            </Form.Item>
            <Form.Item name="currency_note" label="币种说明">
              <Input />
            </Form.Item>
            <Form.Item name="override_reason" label="改价原因">
              <Input />
            </Form.Item>
            <Button htmlType="submit" type="primary">
              保存计价
            </Button>
          </Form>
        </Card>
      ),
    },
    {
      key: "reconcile",
      label: "对账",
      children: (
        <Card>
          <Alert
            type="info"
            showIcon
            style={{ marginBottom: 16 }}
            message={t("billingAdmin.reconcileHint")}
          />
          <Button
            onClick={() => {
              loadReconcile();
            }}
          >
            刷新三口径对账
          </Button>
          <Button
            style={{ marginLeft: 8 }}
            onClick={() => {
              void requestBlob("/admin/finance/reconciliation.xlsx")
                .then((blob) => saveDownload(blob, "reconciliation.xlsx"))
                .catch((error) =>
                  message.error(apiErrorMessage(error, t("billingOps.error"))),
                );
            }}
          >
            下载 Excel
          </Button>
          <Button
            style={{ marginLeft: 8 }}
            onClick={() => {
              void requestBlob("/admin/finance/reconciliation.csv")
                .then((blob) => saveDownload(blob, "reconciliation.csv"))
                .catch((error) =>
                  message.error(apiErrorMessage(error, t("billingOps.error"))),
                );
            }}
          >
            下载 CSV
          </Button>
          <Descriptions style={{ marginTop: 16 }} size="small" column={2}>
            <Descriptions.Item label="守恒">
              {reconcile
                ? reconcile.conservation_ok
                  ? "通过"
                  : "有差异"
                : "加载中"}
            </Descriptions.Item>
            <Descriptions.Item label="全局账本">
              {formatMicroCny(reconcile?.ledger_delta_micro_cny)}
            </Descriptions.Item>
            <Descriptions.Item label="全局余额">
              {formatMicroCny(reconcile?.active_remaining_micro_cny)}
            </Descriptions.Item>
            <Descriptions.Item label="全局误差">
              {formatMicroCny(reconcile?.global_conservation_error_micro_cny)}
            </Descriptions.Item>
            <Descriptions.Item label="欠款侧流水">
              {formatMicroCny(reconcile?.debt_side_delta_micro_cny)}
            </Descriptions.Item>
            <Descriptions.Item label="欠款账户">
              {formatMicroCny(reconcile?.debt_accounts_micro_cny)}
            </Descriptions.Item>
            <Descriptions.Item label="欠款侧误差">
              {formatMicroCny(reconcile?.debt_side_error_micro_cny)}
            </Descriptions.Item>
          </Descriptions>
          <Table
            style={{ marginTop: 16 }}
            size="small"
            pagination={false}
            rowKey="bucket"
            dataSource={Object.entries(reconcile?.buckets ?? {}).map(
              ([bucket, row]) => ({ bucket, ...row }),
            )}
            columns={[
              bucketColumn,
              {
                title: "账本汇总",
                dataIndex: "ledger_micro_cny",
                align: "right",
                render: formatMicroCny,
              },
              {
                title: "余额",
                dataIndex: "remaining_micro_cny",
                align: "right",
                render: formatMicroCny,
              },
              {
                title: "误差",
                dataIndex: "error_micro_cny",
                align: "right",
                render: formatMicroCny,
              },
            ]}
          />
          <Typography.Title level={5} style={{ marginTop: 24 }}>
            充值卡收入确认与递延
          </Typography.Title>
          <Descriptions size="small" column={2}>
            <Descriptions.Item label="已确认收入">
              {formatMicroCny(
                reconcile?.card_revenue?.recognized_sale_micro_cny,
              )}
            </Descriptions.Item>
            <Descriptions.Item label="未兑递延">
              {formatMicroCny(reconcile?.card_revenue?.deferred_sale_micro_cny)}
            </Descriptions.Item>
            <Descriptions.Item label="未兑面值">
              {formatMicroCny(
                reconcile?.card_revenue?.unredeemed_face_micro_cny,
              )}
            </Descriptions.Item>
            <Descriptions.Item label="销售折扣">
              {formatMicroCny(reconcile?.card_revenue?.discount_micro_cny)}
            </Descriptions.Item>
            <Descriptions.Item label="作废冲回">
              {formatMicroCny(reconcile?.card_revenue?.reversal_sale_micro_cny)}
            </Descriptions.Item>
            <Descriptions.Item label="未兑张数">
              {reconcile?.card_revenue?.unredeemed_count ?? "—"}
            </Descriptions.Item>
            <Descriptions.Item label="已兑张数">
              {reconcile?.card_revenue?.redeemed_count ?? "—"}
            </Descriptions.Item>
          </Descriptions>
        </Card>
      ),
    },
  ];

  return (
    <PageShell.Tabbed
      title={t("pageShell.adminBilling.title")}
      subtitle={t("pageShell.adminBilling.subtitle")}
      tabBar={<TabBar tabs={TABS} activeKey={tab} onChange={selectTab} />}
    >
      {panels.find((panel) => panel.key === tab)?.children}
      <Modal
        title="新建充值"
        open={orderOpen}
        onCancel={() => setOrderOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          initialValues={{ method: "bank_transfer" }}
          onFinish={async (values: Record<string, string>) => {
            try {
              await request<Record<string, unknown>>("/admin/recharge-orders", {
                method: "POST",
                body: JSON.stringify({
                  ...values,
                  proof_file_ids: String(values.proof_ids || "")
                    .split(/[,，\s]+/)
                    .map((item) => item.trim())
                    .filter(Boolean),
                  idempotency_key: `ops-${Date.now()}`,
                }),
              });
              loadOrders(1, "");
              message.success("已建单");
              setOrderOpen(false);
            } catch (exc) {
              message.error(apiErrorMessage(exc, "建单失败"));
            }
          }}
        >
          <Form.Item
            name="user_id"
            label={t("walletUi.walletUser")}
            rules={[{ required: true, message: t("billingOps.chooseWallet") }]}
          >
            <WalletSelect />
          </Form.Item>
          <Form.Item
            name="principal_cny"
            label="本金"
            rules={[{ required: true, message: "请填写本金" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="paid_cny"
            label="实收"
            rules={[{ required: true, message: "请填写实收" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="method"
            label="方式"
            rules={[{ required: true, message: "请选择方式" }]}
          >
            <Select options={OFFLINE_METHODS} />
          </Form.Item>
          <Form.Item
            name="payment_ref"
            label="流水号"
            rules={[{ required: true, message: "请填写流水号" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="payer_name"
            label="付款方"
            rules={[{ required: true, message: "请填写付款方" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="proof_ids"
            label="凭证 ID 或说明"
            rules={[{ required: true, message: "请填写凭证" }]}
          >
            <Input placeholder="多个凭证用逗号分隔" />
          </Form.Item>
          <Button onClick={() => setOrderOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
      <Modal
        title="申请退款"
        open={refundOpen}
        onCancel={() => setRefundOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          onFinish={async (values: {
            order_id: string;
            payout_method?: string;
            amount_cny: string;
            reason: string;
            payee_name: string;
            identity_verified?: boolean;
          }) => {
            try {
              await request(
                `/admin/recharge-orders/${encodeURIComponent(
                  values.order_id.trim(),
                )}/refunds`,
                {
                  method: "POST",
                  body: JSON.stringify({
                    amount_cny: values.amount_cny,
                    reason: values.reason,
                    idempotency_key: `rf-${Date.now()}`,
                    payout_method: values.payout_method || "offline",
                    identity_verified: Boolean(values.identity_verified),
                    payee_name: values.payee_name,
                  }),
                },
              );
              message.success("已提交退款申请");
              setRefundOpen(false);
              loadOrders();
            } catch (exc) {
              message.error(apiErrorMessage(exc, "申请失败"));
            }
          }}
        >
          <Form.Item
            name="order_id"
            label={t("billingOps.orderReference")}
            rules={[
              { required: true, message: t("billingOps.enterOrderReference") },
            ]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="amount_cny"
            label="退款金额"
            rules={[{ required: true, message: "请填写金额" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="reason"
            label="原因"
            rules={[
              { required: true, min: 5, message: "请填写至少 5 个字的原因" },
            ]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="payee_name"
            label="收款人"
            rules={[{ required: true, message: "请填写收款人" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="payout_method"
            label={t("opsUI.method")}
            initialValue="offline"
          >
            <Select
              options={[
                { value: "offline", label: t("opsUI.offlineRefund") },
                { value: "original", label: t("opsUI.original") },
              ]}
            />
          </Form.Item>
          <Form.Item name="identity_verified" valuePropName="checked">
            <Checkbox>已核验身份</Checkbox>
          </Form.Item>
          <Button onClick={() => setRefundOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
      <Modal
        title="冲红"
        open={reverseOpen}
        onCancel={() => setReverseOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          onFinish={async (values: { order_id: string; reason: string }) => {
            try {
              await request(
                `/admin/recharge-orders/${encodeURIComponent(
                  values.order_id.trim(),
                )}/reverse`,
                {
                  method: "POST",
                  body: JSON.stringify({ reason: values.reason }),
                },
              );
              message.success("已提交冲红，等待另一人审批");
              setReverseOpen(false);
              loadOrders();
            } catch (exc) {
              message.error(apiErrorMessage(exc, "冲红失败"));
            }
          }}
        >
          <Form.Item
            name="order_id"
            label={t("billingOps.orderReference")}
            rules={[
              { required: true, message: t("billingOps.enterOrderReference") },
            ]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="reason"
            label="冲红原因"
            rules={[
              { required: true, min: 5, message: "请填写至少 5 个字的原因" },
            ]}
          >
            <Input />
          </Form.Item>
          <Button onClick={() => setReverseOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
      <Modal
        title="制卡"
        open={issueOpen}
        onCancel={() => setIssueOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          initialValues={{ sales_channel: "direct", redeem_window_days: 1095 }}
          onFinish={async (values: Record<string, string>) => {
            try {
              const created = await request<{ id: number }>(
                "/admin/card-batches",
                {
                  method: "POST",
                  body: JSON.stringify(values),
                },
              );
              const exported = await request<{
                package_b64: string;
                password: string;
              }>(`/admin/card-batches/${created.id}/export`, {
                method: "POST",
              });
              const bytes = Uint8Array.from(
                atob(exported.package_b64),
                (char) => char.charCodeAt(0),
              );
              const archive = {
                blob: new Blob([bytes], { type: "application/zip" }),
                name: `prepaid-cards-${created.id}.zip`,
                password: exported.password,
              };
              setCardExport(archive);
              setIssueOpen(false);
              loadCards();
              const saved = await saveDownload(archive.blob, archive.name);
              if (saved) message.success("已制卡并一次性导出卡密");
            } catch (exc) {
              message.error(apiErrorMessage(exc, "制卡失败"));
            }
          }}
        >
          <Alert type="info" showIcon message={t("opsUI.separate")} />
          <Form.Item name="sales_channel" label={t("opsUI.saleChannel")}>
            <Select
              options={["direct", "partner", "gift"].map((value) => ({
                value,
                label: t("opsUI." + value),
              }))}
            />
          </Form.Item>
          <Form.Item
            noStyle
            shouldUpdate={(a, b) => a.sales_channel !== b.sales_channel}
          >
            {({ getFieldValue }) =>
              getFieldValue("sales_channel") === "partner" && (
                <Form.Item
                  name="partner_id"
                  preserve={false}
                  rules={[{ required: true }]}
                  label={t("opsUI.partner")}
                >
                  <Input inputMode="numeric" />
                </Form.Item>
              )
            }
          </Form.Item>
          <Form.Item
            name="redeem_window_days"
            label={t("opsUI.window")}
            rules={[{ required: true }]}
          >
            <Input type="number" min={1095} />
          </Form.Item>
          <Form.Item name="bonus_cny" label={t("opsUI.bonus")}>
            <Input prefix="¥" inputMode="decimal" />
          </Form.Item>
          <Form.Item
            name="face_value_cny"
            label="面值"
            rules={[{ required: true, message: "请填写面值" }]}
          >
            <Input placeholder="例如 10.00" />
          </Form.Item>
          <Form.Item
            name="sale_price_cny"
            label="售价"
            rules={[{ required: true, message: "请填写售价" }]}
          >
            <Input placeholder="例如 10.00" />
          </Form.Item>
          <Form.Item
            name="quantity"
            label="数量"
            rules={[{ required: true, message: "请填写数量" }]}
          >
            <Input placeholder="例如 1" />
          </Form.Item>
          <Form.Item
            name="brand_code"
            label="品牌码"
            rules={[
              {
                required: true,
                pattern: /^[0-9]{4}$/,
                message: t("billingOps.numericBrand"),
              },
            ]}
          >
            <Input placeholder="例如 1234" />
          </Form.Item>
          <Button onClick={() => setIssueOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
      <Modal
        title="出库"
        open={stockOpen}
        onCancel={() => setStockOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          initialValues={{
            batch_id: stockCard ? String(stockCard.batch_id ?? "") : "",
            card_no_from: stockCard ? String(stockCard.card_no ?? "") : "",
            card_no_to: stockCard ? String(stockCard.card_no ?? "") : "",
          }}
          onFinish={async (values: Record<string, string>) => {
            try {
              await request(
                `/admin/card-batches/${values.batch_id}/stock-out`,
                {
                  method: "POST",
                  body: JSON.stringify({
                    card_no_from: values.card_no_from,
                    card_no_to: values.card_no_to,
                    receiver: values.receiver,
                    amount_received_cny: values.amount_received_cny || "0",
                  }),
                },
              );
              message.success("已出库");
              setStockOpen(false);
              loadCards();
            } catch (exc) {
              message.error(apiErrorMessage(exc, "出库失败"));
            }
          }}
        >
          <Form.Item
            name="batch_id"
            label="批次 ID"
            rules={[{ required: true, message: "请填写批次" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="card_no_from"
            label="起始卡号"
            rules={[{ required: true, message: "请填写起始卡号" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="card_no_to"
            label="结束卡号"
            rules={[{ required: true, message: "请填写结束卡号" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="receiver"
            label="领取人"
            rules={[{ required: true, message: "请填写领取人" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item name="amount_received_cny" label="实收金额">
            <Input />
          </Form.Item>
          <Button onClick={() => setStockOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
      <Modal
        title="退卡"
        open={returnOpen}
        onCancel={() => setReturnOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          onFinish={(values: { payee_name: string }) => {
            if (!returnCard) return;
            Modal.confirm({
              title: "确认登记退卡？",
              content: `卡号 ${returnCard} 将退回给 ${values.payee_name}`,
              onOk: () =>
                request(`/admin/cards/${returnCard}/return`, {
                  method: "POST",
                  body: JSON.stringify({
                    identity_verified: true,
                    payee_name: values.payee_name,
                    payout_method: "original",
                  }),
                }).then(() => {
                  message.success("已登记退卡");
                  setReturnOpen(false);
                  loadCards();
                }),
            });
          }}
        >
          <Form.Item label="卡号">
            <Input value={returnCard ?? ""} disabled />
          </Form.Item>
          <Form.Item
            name="payee_name"
            label="同名收款人"
            rules={[{ required: true, message: "请填写与账户同名的收款人" }]}
          >
            <Input />
          </Form.Item>
          <Button onClick={() => setReturnOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
      <Modal
        title="登记打款"
        open={payoutTarget !== null}
        onCancel={() => setPayoutTarget(null)}
        onOk={() => {
          if (!payoutTarget || !payoutRef.trim()) {
            message.error("请填写打款流水号");
            return;
          }
          void request(`/admin/refunds/${payoutTarget}/mark-paid`, {
            method: "POST",
            body: JSON.stringify({ payout_ref: payoutRef.trim() }),
          })
            .then(() => {
              message.success("已登记打款");
              setPayoutTarget(null);
              loadOrders();
            })
            .catch((exc: unknown) =>
              message.error(apiErrorMessage(exc, "登记失败")),
            );
        }}
      >
        <Input
          value={payoutRef}
          placeholder="实际打款流水号"
          onChange={(event) => setPayoutRef(event.target.value)}
        />
      </Modal>
      <Modal
        title="驳回复核"
        open={rejectTarget !== null}
        onCancel={() => setRejectTarget(null)}
        onOk={() => {
          if (!rejectTarget || rejectReason.trim().length < 5) {
            message.error("请填写至少 5 个字的驳回原因");
            return;
          }
          void request(`/admin/approvals/${rejectTarget}/reject`, {
            method: "POST",
            body: JSON.stringify({ reason: rejectReason.trim() }),
          })
            .then(() => {
              message.success("已驳回");
              setRejectTarget(null);
              loadOrders();
            })
            .catch((exc: unknown) =>
              message.error(apiErrorMessage(exc, "驳回失败")),
            );
        }}
      >
        <Input
          value={rejectReason}
          placeholder="驳回原因"
          onChange={(event) => setRejectReason(event.target.value)}
        />
      </Modal>
      <Modal
        title={freezeOpen === "unfreeze" ? "解冻钱包" : "冻结钱包"}
        open={freezeOpen !== null}
        onCancel={() => setFreezeOpen(null)}
        onOk={() => {
          if (!selectedUser || freezeReason.trim().length < 5) {
            message.error("请填写至少 5 个字的原因");
            return;
          }
          const action = freezeOpen === "unfreeze" ? "unfreeze" : "freeze";
          void request(`/admin/wallets/${selectedUser}/${action}`, {
            method: "POST",
            body: JSON.stringify({ reason: freezeReason.trim() }),
          })
            .then(() => {
              message.success(action === "freeze" ? "已冻结" : "已解冻");
              setFreezeOpen(null);
              setFreezeReason("");
              loadWallet(selectedUser);
            })
            .catch((exc: unknown) =>
              message.error(apiErrorMessage(exc, "操作失败")),
            );
        }}
      >
        <Form layout="vertical">
          <Form.Item label="原因" required>
            <Input
              value={freezeReason}
              onChange={(event) => setFreezeReason(event.target.value)}
            />
          </Form.Item>
        </Form>
      </Modal>
      <Modal
        title="调账"
        open={adjustOpen}
        onCancel={() => setAdjustOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          onFinish={(values: {
            amount_cny: string;
            direction: string;
            reason: string;
          }) => {
            const amount =
              values.direction === "debit"
                ? `-${values.amount_cny}`
                : values.amount_cny;
            Modal.confirm({
              title: "确认调账？",
              content: `${values.direction === "debit" ? "扣减" : "增加"} ${
                values.amount_cny
              }`,
              onOk: () =>
                request<{ error?: { code: string } }>("/admin/credits/adjust", {
                  method: "POST",
                  body: JSON.stringify({
                    user_id: selectedUser,
                    delta_cny: amount,
                    reason: values.reason,
                    bucket: "comp",
                    idempotency_key: `adj-${Date.now()}`,
                  }),
                }).then((result) => {
                  if (result.error?.code === "APPROVAL_REQUIRED")
                    message.info(t("apiErrors.APPROVAL_REQUIRED"));
                  else message.success("已调账");
                  setAdjustOpen(false);
                  if (selectedUser) loadWallet(selectedUser);
                }),
            });
          }}
        >
          <Form.Item
            name="amount_cny"
            label="金额"
            rules={[{ required: true, message: "请填写金额" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="direction"
            label="方向"
            rules={[{ required: true, message: "请选择方向" }]}
          >
            <Select
              options={[
                { value: "credit", label: "增加" },
                { value: "debit", label: "扣减" },
              ]}
            />
          </Form.Item>
          <Form.Item
            name="reason"
            label="原因"
            rules={[
              { required: true, min: 5, message: "请填写至少 5 个字的原因" },
            ]}
          >
            <Input />
          </Form.Item>
          <Button onClick={() => setAdjustOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
      <Modal
        title="人工核销"
        open={writeoffOpen}
        onCancel={() => setWriteoffOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          onFinish={(values: { hold_id: string; reason: string }) => {
            Modal.confirm({
              title: "确认核销这笔预占？",
              content: `Hold ${values.hold_id}`,
              onOk: () =>
                request(`/admin/finance/holds/${values.hold_id}/writeoff`, {
                  method: "POST",
                  body: JSON.stringify({ reason: values.reason }),
                }).then(() => {
                  message.success("已核销");
                  setWriteoffOpen(false);
                  loadHolds();
                }),
            });
          }}
        >
          <Form.Item
            name="hold_id"
            label="Hold ID"
            rules={[{ required: true, message: "请填写 Hold ID" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="reason"
            label="核销原因"
            rules={[
              { required: true, min: 5, message: "请填写至少 5 个字的原因" },
            ]}
          >
            <Input />
          </Form.Item>
          <Button onClick={() => setWriteoffOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
    </PageShell.Tabbed>
  );
}
