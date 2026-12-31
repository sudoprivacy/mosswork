import { useEffect, useRef, useState } from "react";
import { useMemoizedFn } from "ahooks";
import { useSearchParams } from "react-router-dom";
import CampaignReconciliation from "./CampaignReconciliation";
import { useTranslation } from "react-i18next";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Descriptions,
  Form,
  Grid,
  Input,
  Modal,
  Popconfirm,
  Segmented,
  Select,
  Space,
  Table,
  Typography,
} from "antd";
import { CreditCard, Receipt, Scale, Wallet } from "lucide-react";
import PageShell from "../../../layouts/PageShell";
import RefundStatus, {
  RefundReview,
  type RefundInfo,
} from "../../../components/RefundStatus";
import TabBar, { type TabBarItem } from "../../../components/TabLabel/TabBar";
import { saveDownload } from "../../../api/nativeFileSave";
import { request, requestBlob } from "../../../api/request";
import { formatMicroCny } from "../../../utils/formatMicroCny";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import { userCan } from "../../../utils/permissions";
import BillingTermLabel from "../../../components/BillingTermLabel";

import {
  Action,
  CardActions,
  type FailedHold,
  FinanceReference,
  HoldWriteoff,
  OrderActions,
  OrderSearch,
} from "./BillingActions";
import { WalletTools, type Profile } from "./BillingTools";
import CardIssueModal from "./CardIssueModal";
import FinanceOperations from "./FinanceOperations";

type BillingTab = "finance" | "wallets" | "orders" | "cards" | "reconcile";

const TABS: TabBarItem<BillingTab>[] = [
  { key: "wallets", labelKey: "billingAdmin.tabs.wallets", icon: Wallet },
  { key: "orders", labelKey: "billingAdmin.tabs.orders", icon: Receipt },
  { key: "cards", labelKey: "billingAdmin.tabs.cards", icon: CreditCard },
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
  order_total?: number;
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

function accountStatusLabel(status: string | undefined): string {
  if (status === "active") return "正常";
  if (status === "frozen") return "已冻结";
  if (status === "closed") return "已关闭";
  if (!status) return "—";
  return "未知";
}

function useBillingList<T extends Record<string, unknown>>(
  path: string,
  size: number,
) {
  const { t } = useTranslation();
  const [data, setData] = useState<{
    items: T[];
    page: number;
    total: number;
    query: string;
  }>({ items: [], page: 1, total: 0, query: "" });
  const [loading, setLoading] = useState(false);
  const current = useRef<AbortController>();
  useEffect(() => () => current.current?.abort(), []);
  async function load(page = 1, query = data.query) {
    current.current?.abort();
    const controller = new AbortController();
    current.current = controller;
    setLoading(true);
    try {
      const result = await request<{
        items: T[];
        total?: number;
        has_more?: boolean;
      }>("/admin/" + path + "?page=" + page + (query ? "&" + query : ""), {
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (page > 1 && !result.items.length) {
        void load(page - 1, query);
        return;
      }
      setData({
        page,
        query,
        items: result.items,
        total:
          result.total ??
          (page - 1) * size + result.items.length + (result.has_more ? 1 : 0),
      });
    } catch (e) {
      if (controller.signal.aborted) return;
      setData({ items: [], page: 1, total: 0, query });
      message.error(apiErrorMessage(e, t("billingOps.error"), t));
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }
  return {
    load,
    props: {
      loading,
      dataSource: data.items,
      pagination: {
        current: data.page,
        total: data.total,
        pageSize: size,
        showSizeChanger: false,
        hideOnSinglePage: true,
        simple: true,
        onChange: (p: number) => void load(p),
      },
    },
  };
}

export default function AdminBillingPage() {
  const { t } = useTranslation();
  const compact = Grid.useBreakpoint().xs;
  const user = useCurrentUser();
  const finance = userCan(user, "billing.finance");
  const [params, setParams] = useSearchParams();
  const [currentTab, setTab] = useState<BillingTab>("wallets");
  const tab = params.get("tab") === "reconcile" ? "reconcile" : currentTab;
  const campaigns = params.get("scope") === "campaigns";
  const campaignId = Number(params.get("campaign_id"));
  const [wallets, setWallets] = useState<WalletHit[]>([]);
  const walletRequest = useRef(0);
  const [selectedUser, setSelectedUser] = useState<number | null>(null);
  const [walletDetail, setWalletDetail] = useState<WalletDetail | null>(null);
  const [walletOrderPage, setWalletOrderPage] = useState(1);
  const detailRequest = useRef<AbortController>();
  const orderRequest = useRef<AbortController>();
  useEffect(
    () => () => {
      detailRequest.current?.abort();
      orderRequest.current?.abort();
    },
    [],
  );
  const [orders, setOrders] = useState<
    (Record<string, unknown> & { refund?: RefundInfo })[]
  >([]);
  const cards = useBillingList<Record<string, unknown>>("cards", 20);
  const holds = useBillingList<FailedHold>("finance/unsettled-usage", 20);
  const refunds = useBillingList<Record<string, unknown> & RefundInfo>(
    "refunds",
    10,
  );
  const approvals = useBillingList<Record<string, unknown>>("approvals", 10);
  const [reconcile, setReconcile] = useState<ReconcileReport | null>(null);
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
  const [priorRefund, setPriorRefund] = useState<RefundInfo>();
  const refundLookup = useRef(0);
  const [refundPolicy, setRefundPolicy] = useState<Record<
    string,
    unknown
  > | null>(null);
  function resetRefundLookup() {
    refundLookup.current++;
    setPriorRefund(undefined);
    setRefundPolicy(null);
  }
  function closeRefund() {
    setRefundOpen(false);
    resetRefundLookup();
  }
  const [reverseOpen, setReverseOpen] = useState(false);
  const [issueOpen, setIssueOpen] = useState(false);
  const [stockOpen, setStockOpen] = useState(false);
  const [returnOpen, setReturnOpen] = useState(false);
  const [stockCard, setStockCard] = useState<Record<string, unknown> | null>(
    null,
  );
  const [returnCard, setReturnCard] = useState<string | null>(null);

  function loadWallet(id: number) {
    const seq = ++walletRequest.current;
    detailRequest.current?.abort();
    orderRequest.current?.abort();
    const controller = new AbortController();
    detailRequest.current = controller;
    if (id !== selectedUser) {
      setSelectedUser(null);
      setWalletDetail(null);
    }
    void request<WalletDetail>(`/admin/wallets/${id}?section=overview`, {
      signal: controller.signal,
    })
      .then((detail) => {
        if (seq !== walletRequest.current || controller.signal.aborted) return;
        setWalletOrderPage(1);
        setWalletDetail(detail);
        setSelectedUser(id);
      })
      .catch((exc: unknown) => {
        if (!controller.signal.aborted)
          message.error(apiErrorMessage(exc, t("billingOps.error"), t));
      });
  }

  async function changeWalletOrders(p: number) {
    if (!selectedUser) return;
    orderRequest.current?.abort();
    const controller = new AbortController();
    orderRequest.current = controller;
    try {
      const r = await request<{
        items: WalletDetail["recharge_orders"];
        total: number;
      }>(`/admin/wallets/${selectedUser}?section=orders&page=${p}`, {
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      setWalletOrderPage(p);
      setWalletDetail(
        (old) =>
          old && { ...old, recharge_orders: r.items, order_total: r.total },
      );
    } catch (e) {
      if (!controller.signal.aborted)
        message.error(apiErrorMessage(e, t("billingOps.error"), t));
    }
  }

  const [page, setPage] = useState(1);
  const [more, setMore] = useState(false);
  const [filter, setFilter] = useState("");
  const [cardQuery, setCardQuery] = useState("");
  const latestOrders = useRef(0);
  function loadOrders(next = page, query = filter) {
    queryOrders(next, query);
    void refunds.load();
    if (userCan(user, "billing.approve")) void approvals.load();
  }
  function queryOrders(next: number, query = filter) {
    const seq = ++latestOrders.current;
    setFilter(query);
    setPage(next);
    void request<{ items: typeof orders; has_more: boolean }>(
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
  }
  function loadCards(q = cardQuery) {
    void cards.load(1, "q=" + encodeURIComponent(q.trim()));
  }
  const loadReconcile = useMemoizedFn(() => {
    if (finance) void holds.load(holds.props.pagination.current);
    void request<ReconcileReport>("/admin/finance/reconciliation")
      .then((payload) => setReconcile(payload))
      .catch((exc: unknown) => message.error(apiErrorMessage(exc, "对账失败")));
  });

  useEffect(() => {
    if (tab === "reconcile" && !campaigns) loadReconcile();
  }, [tab, campaigns, finance, loadReconcile]);

  function selectTab(key: BillingTab) {
    if (key === "reconcile") {
      setParams({ tab: key }, { replace: true });
      return;
    }
    if (tab === "reconcile") setParams({}, { replace: true });
    setTab(key);
    if (key === "orders") loadOrders(1, "");
    if (key === "cards") loadCards();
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
              detailRequest.current?.abort();
              orderRequest.current?.abort();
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
                <Descriptions.Item
                  label={
                    <BillingTermLabel
                      label="可用余额"
                      tip={t("billingOps.termTips.available")}
                    />
                  }
                >
                  ¥{walletDetail?.summary?.available_cny ?? "--"}
                </Descriptions.Item>
                <Descriptions.Item label="账户状态">
                  {accountStatusLabel(walletDetail?.summary?.account_status)}
                </Descriptions.Item>
                <Descriptions.Item
                  label={
                    <BillingTermLabel
                      label="预占"
                      tip={t("billingOps.termTips.reserved")}
                    />
                  }
                >
                  {formatMicroCny(walletDetail?.summary?.reserved_micro_cny)}
                </Descriptions.Item>
                <Descriptions.Item
                  label={
                    <BillingTermLabel
                      label="欠款"
                      tip={t("billingOps.termTips.debt")}
                    />
                  }
                >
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
                pagination={{
                  current: walletOrderPage,
                  total: walletDetail?.order_total,
                  pageSize: 10,
                  showSizeChanger: false,
                  hideOnSinglePage: true,
                  onChange: changeWalletOrders,
                }}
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
          <OrderSearch page={page} more={more} load={queryOrders} />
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
              {
                ...statusColumn,
                render: (status: string, row) => (
                  <RefundStatus status={status} refund={row.refund} />
                ),
              },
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
            {...refunds.props}
            scroll={{ x: 1240 }}
            columns={[
              { title: "退款", dataIndex: "refund_no" },
              { title: t("walletUi.orderNo"), dataIndex: "order_no" },
              {
                ...statusColumn,
                render: (status: string, row) => (
                  <RefundStatus status={status} refund={row} />
                ),
              },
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
                    {row.status === "requested" &&
                      !row.exceeds_principal &&
                      user?.id === row.requested_by && (
                        <Typography.Text type="secondary">
                          {t("billingOps.otherReviewer")}
                        </Typography.Text>
                      )}
                    {row.status === "requested" &&
                      !row.exceeds_principal &&
                      finance &&
                      user?.id !== row.requested_by && (
                        <Popconfirm
                          title={t("billingOps.confirmRefund", {
                            order: row.order_no,
                            amount: row.amount_cny,
                            method: t("billingOps.payout." + row.payout_method),
                          })}
                          description={
                            row.payout_method === "original" &&
                            String(row.payment_provider).startsWith(
                              "fuiou_",
                            ) ? (
                              <div style={{ maxWidth: 320 }}>
                                {t("billingOps.fuiouTiming")}
                              </div>
                            ) : undefined
                          }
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
                    {finance &&
                      row.status === "processing" &&
                      row.review_reason &&
                      row.payout_method === "original" && (
                        <Action
                          path={
                            "refunds/" +
                            row.id +
                            "/pay-original?query_only=true"
                          }
                          done={() => loadOrders()}
                          title={t("billingOps.checkRefund")}
                          confirm={t("billingOps.checkRefundConfirm")}
                        />
                      )}
                    {finance &&
                      row.status === "approved" &&
                      row.payout_method === "original" && (
                        <Action
                          path={"refunds/" + row.id + "/pay-original"}
                          done={() => loadOrders()}
                          title={t("opsUI.original")}
                        />
                      )}
                    {finance &&
                      row.status === "approved" &&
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
                    {finance && row.status === "requested" && (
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
            {...approvals.props}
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
            {...cards.props}
            scroll={{ x: 1100 }}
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
                      {t("billingOps.stockOut")}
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
      key: "reconcile",
      label: "对账",
      children: (
        <Card>
          <Segmented
            style={{ marginBottom: 16 }}
            options={[
              { label: t("billingAdmin.walletReconcile"), value: "wallet" },
              {
                label: t("billingAdmin.campaignReconcile"),
                value: "campaigns",
              },
            ]}
            value={campaigns ? "campaigns" : "wallet"}
            onChange={(scope) =>
              setParams(
                { tab: "reconcile", scope: String(scope) },
                { replace: true },
              )
            }
          />
          {campaigns ? (
            <CampaignReconciliation
              campaignId={
                Number.isSafeInteger(campaignId) && campaignId > 0
                  ? campaignId
                  : undefined
              }
            />
          ) : (
            <>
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
                      message.error(
                        apiErrorMessage(error, t("billingOps.error")),
                      ),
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
                      message.error(
                        apiErrorMessage(error, t("billingOps.error")),
                      ),
                    );
                }}
              >
                下载 CSV
              </Button>
              {finance && holds.props.dataSource.length > 0 && (
                <>
                  <Typography.Title level={5} style={{ marginTop: 20 }}>
                    {t("billingAdmin.settlementIssues")}
                  </Typography.Title>
                  <Table<FailedHold>
                    rowKey="id"
                    size="small"
                    scroll={compact ? undefined : { x: 920 }}
                    {...holds.props}
                    columns={[
                      {
                        title: t("walletUi.walletUser"),
                        hidden: !compact,
                        render: (_, row) => (
                          <div style={{ overflowWrap: "anywhere" }}>
                            <strong>
                              {row.username || "—"} · ¥{row.amount_cny}
                            </strong>
                            <div>
                              #{row.id} · {row.model_ref}
                            </div>
                            <Typography.Text type="secondary">
                              {t("opsUI.attempts")} {row.retry_count} ·{" "}
                              {row.last_error}
                            </Typography.Text>
                          </div>
                        ),
                      },
                      {
                        title: t("billingAdmin.holdNumber"),
                        dataIndex: "id",
                        hidden: compact,
                      },
                      { ...usernameColumn, hidden: compact },
                      {
                        title: t("opsUI.model"),
                        dataIndex: "model_ref",
                        hidden: compact,
                      },
                      {
                        title: t("billingAdmin.heldAmount"),
                        dataIndex: "amount_cny",
                        hidden: compact,
                      },
                      {
                        title: t("opsUI.attempts"),
                        dataIndex: "retry_count",
                        hidden: compact,
                      },
                      {
                        title: t("billingAdmin.holdError"),
                        dataIndex: "last_error",
                        hidden: compact,
                      },
                      {
                        title: t("common.actions"),
                        fixed: compact ? undefined : "right",
                        width: compact ? 105 : 200,
                        render: (_, row) => (
                          <Space wrap>
                            <Action
                              path="finance/unsettled-usage/retry"
                              body={{ hold_ids: [row.id] }}
                              done={loadReconcile}
                              title={t("opsUI.retry")}
                            />
                            <HoldWriteoff hold={row} done={loadReconcile} />
                          </Space>
                        ),
                      },
                    ]}
                  />
                </>
              )}
              <Descriptions style={{ marginTop: 16 }} size="small" column={2}>
                <Descriptions.Item label="守恒">
                  {reconcile
                    ? reconcile.conservation_ok
                      ? "通过"
                      : "有差异"
                    : "加载中"}
                </Descriptions.Item>
                <Descriptions.Item
                  label={
                    <BillingTermLabel
                      label="全局账本"
                      tip={t("billingOps.termTips.globalLedger")}
                    />
                  }
                >
                  {formatMicroCny(reconcile?.ledger_delta_micro_cny)}
                </Descriptions.Item>
                <Descriptions.Item label="全局余额">
                  {formatMicroCny(reconcile?.active_remaining_micro_cny)}
                </Descriptions.Item>
                <Descriptions.Item label="全局误差">
                  {formatMicroCny(
                    reconcile?.global_conservation_error_micro_cny,
                  )}
                </Descriptions.Item>
                <Descriptions.Item
                  label={
                    <BillingTermLabel
                      label="欠款侧流水"
                      tip={t("billingOps.termTips.debtLedger")}
                    />
                  }
                >
                  {formatMicroCny(reconcile?.debt_side_delta_micro_cny)}
                </Descriptions.Item>
                <Descriptions.Item
                  label={
                    <BillingTermLabel
                      label="欠款账户"
                      tip={t("billingOps.termTips.debtAccounts")}
                    />
                  }
                >
                  {formatMicroCny(reconcile?.debt_accounts_micro_cny)}
                </Descriptions.Item>
                <Descriptions.Item
                  label={
                    <BillingTermLabel
                      label="欠款侧误差"
                      tip={t("billingOps.termTips.debtError")}
                    />
                  }
                >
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
                    title: (
                      <BillingTermLabel
                        label="账本汇总"
                        tip={t("billingOps.termTips.bucketLedger")}
                      />
                    ),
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
                <Descriptions.Item
                  label={
                    <BillingTermLabel
                      label="已确认收入"
                      tip={t("billingOps.termTips.recognizedSale")}
                    />
                  }
                >
                  {formatMicroCny(
                    reconcile?.card_revenue?.recognized_sale_micro_cny,
                  )}
                </Descriptions.Item>
                <Descriptions.Item
                  label={
                    <BillingTermLabel
                      label="未兑递延"
                      tip={t("billingOps.termTips.deferredSale")}
                    />
                  }
                >
                  {formatMicroCny(
                    reconcile?.card_revenue?.deferred_sale_micro_cny,
                  )}
                </Descriptions.Item>
                <Descriptions.Item
                  label={
                    <BillingTermLabel
                      label="未兑面值"
                      tip={t("billingOps.termTips.unredeemedFace")}
                    />
                  }
                >
                  {formatMicroCny(
                    reconcile?.card_revenue?.unredeemed_face_micro_cny,
                  )}
                </Descriptions.Item>
                <Descriptions.Item
                  label={
                    <BillingTermLabel
                      label="销售折扣"
                      tip={t("billingOps.termTips.discount")}
                    />
                  }
                >
                  {formatMicroCny(reconcile?.card_revenue?.discount_micro_cny)}
                </Descriptions.Item>
                <Descriptions.Item
                  label={
                    <BillingTermLabel
                      label="作废冲回"
                      tip={t("billingOps.termTips.reversal")}
                    />
                  }
                >
                  {formatMicroCny(
                    reconcile?.card_revenue?.reversal_sale_micro_cny,
                  )}
                </Descriptions.Item>
                <Descriptions.Item label="未兑张数">
                  {reconcile?.card_revenue?.unredeemed_count ?? "—"}
                </Descriptions.Item>
                <Descriptions.Item label="已兑张数">
                  {reconcile?.card_revenue?.redeemed_count ?? "—"}
                </Descriptions.Item>
              </Descriptions>
            </>
          )}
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
        onCancel={closeRefund}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          onFinish={async (values: {
            order_id: string;
            payout_method: string;
            amount_cny: string;
            reason: string;
            payee_name: string;
            identity_verified?: boolean;
          }) => {
            try {
              const result = await request<{
                payout_method: string;
                refund_no: string;
              }>(
                `/admin/recharge-orders/${encodeURIComponent(
                  values.order_id.trim(),
                )}/refunds`,
                {
                  method: "POST",
                  body: JSON.stringify({
                    amount_cny: values.amount_cny,
                    reason: values.reason,
                    idempotency_key: `rf-${Date.now()}`,
                    payout_method: values.payout_method,
                    identity_verified: Boolean(values.identity_verified),
                    payee_name: values.payee_name,
                  }),
                },
              );
              message.success(
                t("billingOps.refundSubmitted", {
                  refund: result.refund_no,
                  method: t("billingOps.payout." + result.payout_method),
                }),
              );
              closeRefund();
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
            <Input
              onChange={resetRefundLookup}
              onBlur={async (event) => {
                const seq = ++refundLookup.current;
                const reference = event.target.value.trim();
                if (!reference) {
                  setRefundPolicy(null);
                  return;
                }
                try {
                  const result = await request<{
                    items: Array<{
                      order_no: string;
                      id: number;
                      refund?: RefundInfo;
                      refund_policy?: Record<string, unknown>;
                    }>;
                  }>(
                    "/admin/recharge-orders?q=" + encodeURIComponent(reference),
                  );
                  if (seq !== refundLookup.current) return;
                  const match = result.items.find(
                    (order) =>
                      order.order_no === reference ||
                      String(order.id) === reference,
                  );
                  setPriorRefund(match?.refund);
                  setRefundPolicy(match?.refund_policy ?? null);
                } catch {
                  if (seq !== refundLookup.current) return;
                  setRefundPolicy(null);
                }
              }}
            />
          </Form.Item>
          {priorRefund?.review_reason ? (
            <Alert
              type="warning"
              showIcon
              message={t(
                "billingOps.refundReview." + priorRefund.review_reason,
              )}
              description={<RefundReview refund={priorRefund} />}
            />
          ) : refundPolicy?.reason ===
            "refund_channel" ? null : refundPolicy?.original_available ===
            false ? (
            <Alert
              type="warning"
              showIcon
              message={t("billingOps.refundWindowExpired", {
                days: refundPolicy.refund_window_days,
              })}
              description={t("billingOps.refundWindowUseOffline")}
            />
          ) : (
            <Alert showIcon type="info" message={t("billingOps.fuiouTiming")} />
          )}
          <Form.Item
            name="amount_cny"
            label="退款金额"
            rules={[
              { required: true, message: "请填写金额" },
              {
                validator: (_, value) =>
                  Number.isFinite(Number(value)) && Number(value) > 0
                    ? Promise.resolve()
                    : Promise.reject(new Error(t("billingOps.positiveRefund"))),
              },
            ]}
            validateFirst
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
            dependencies={["payout_method"]}
            rules={[
              ({ getFieldValue }) => ({
                required: getFieldValue("payout_method") === "offline",
                whitespace: true,
                message: "线下退款请填写收款人",
              }),
            ]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="payout_method"
            label={t("opsUI.method")}
            initialValue="offline"
            extra={t("billingOps.refundApprovalHint")}
          >
            <Select
              options={[
                { value: "offline", label: t("opsUI.offlineRefund") },
                {
                  value: "original",
                  label: t("opsUI.original"),
                  disabled: refundPolicy?.original_available === false,
                },
              ]}
            />
          </Form.Item>
          <Form.Item noStyle dependencies={["payout_method"]}>
            {({ getFieldValue }) =>
              getFieldValue("payout_method") === "offline" ? (
                <Form.Item
                  name="identity_verified"
                  valuePropName="checked"
                  rules={[
                    {
                      validator: (_, value) =>
                        value
                          ? Promise.resolve()
                          : Promise.reject(
                              new Error(
                                t("billingOps.identityVerificationRequired"),
                              ),
                            ),
                    },
                  ]}
                  extra={t("billingOps.identityVerificationHint")}
                >
                  <Checkbox>已核验身份</Checkbox>
                </Form.Item>
              ) : (
                <Alert
                  type="info"
                  showIcon
                  message={t("billingOps.originalRefundIdentityHint")}
                />
              )
            }
          </Form.Item>
          <Button onClick={closeRefund}>取消</Button>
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
      {issueOpen && (
        <CardIssueModal
          onClose={() => setIssueOpen(false)}
          onIssued={() => loadCards()}
        />
      )}
      <Modal
        title={t("billingOps.stockOut")}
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
                    receiver: values.receiver.trim(),
                    amount_received_cny: values.amount_received_cny || "0",
                  }),
                },
              );
              message.success(t("billingOps.stockOutSuccess"));
              setStockOpen(false);
              loadCards();
            } catch (exc) {
              message.error(
                apiErrorMessage(exc, t("billingOps.stockOutFailed"), t),
              );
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
            label={t("billingOps.stockReceiver")}
            extra={t("billingOps.stockReceiverHint")}
            rules={[
              {
                required: true,
                whitespace: true,
                message: t("billingOps.stockReceiverRequired"),
              },
            ]}
          >
            <Input placeholder={t("billingOps.stockReceiverPlaceholder")} />
          </Form.Item>
          <Form.Item
            name="amount_received_cny"
            label="实收金额"
            extra={t("billingOps.stockPaymentHint")}
          >
            <Input />
          </Form.Item>
          <Button onClick={() => setStockOpen(false)}>
            {t("common.cancel")}
          </Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            {t("billingOps.stockOut")}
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
                    payout_method: "offline",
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
            extra={t("billingOps.returnPayout")}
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
    </PageShell.Tabbed>
  );
}
