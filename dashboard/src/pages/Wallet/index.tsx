import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Alert, Button, Modal, Form, Input, Select, Table, Tabs } from "antd";
import { Bell, CreditCard, ShieldCheck, Wallet } from "lucide-react";
import RechargePanel from "./RechargePanel";
import RefundStatus, { type RefundInfo } from "../../components/RefundStatus";
import styles from "./index.module.less";
import PageShell from "../../layouts/PageShell";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../utils/formatMessageTime";
import { request } from "../../api/request";
import { apiErrorMessage } from "../../utils/apiError";
import { message } from "../../utils/antdMessage";
import { formatMicroCny } from "../../utils/formatMicroCny";
import BillingTermLabel from "../../components/BillingTermLabel";

type Summary = {
  billing_enabled?: boolean;
  available_cny: string;
  display_cny?: string;
  account_status?: string;
  reserved_micro_cny?: number;
  debt_micro_cny?: number;
  buckets?: {
    bucket: string;
    remaining_cny: string;
    expires_label?: string | null;
  }[];
};

type LedgerItem = {
  id: number;
  kind: string;
  delta_cny: string;
  created_at: number;
  model_ref?: string;
  meta?: {
    order_no?: string;
    method?: string;
    channel?: string;
    usage?: { units?: number };
    rates?: { unit_price_micro_cny?: number; input_micro_cny_per_1m?: number };
  };
};
type OrderItem = {
  refund?: RefundInfo;
  order_no: string;
  status: string;
  principal_cny: string;
  channel: string;
  method: string;
};
type CaptchaConfig = { provider: string; site_key?: string; mock?: boolean };

export default function WalletPage() {
  const { t } = useTranslation();
  const timeZone = useServerTimezone();
  const [notices, setNotices] = useState<
    { id: number; kind: string; amount_micro_cny: number; created_at: number }[]
  >([]);
  const [cardForm] = Form.useForm();
  const [showReminder, setShowReminder] = useState(false);
  const [orders, setOrders] = useState<OrderItem[]>([]);
  const [recordTab, setRecordTab] = useState("ledger");
  const [orderPage, setOrderPage] = useState(1);
  const [orderTotal, setOrderTotal] = useState(0);
  const [orderRefresh, refreshOrders] = useState(0);
  const [loadingOrders, setLoadingOrders] = useState(false);
  const ledgerSeq = useRef(0);
  const statementSeq = useRef(0);
  const loadError = t("billingOps.error");
  useEffect(() => {
    if (recordTab !== "orders") return;
    const controller = new AbortController();
    setLoadingOrders(true);
    void request<{ items: OrderItem[]; total: number }>(
      "/credits/recharge-orders?page=" + orderPage,
      { signal: controller.signal },
    )
      .then((r) => {
        if (controller.signal.aborted) return;
        setOrders(r.items);
        setOrderTotal(r.total);
      })
      .catch((e) => {
        if (controller.signal.aborted) return;
        setOrders([]);
        message.error(apiErrorMessage(e, loadError));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingOrders(false);
      });
    return () => controller.abort();
  }, [recordTab, orderPage, orderRefresh, loadError]);

  function rechargeSource(channel?: string, method = "") {
    if (channel === "card") return t("walletUi.card");
    if (channel === "corporate_batch") return t("billingOps.batch");
    if (channel === "offline") {
      return t("walletUi.source." + method, {
        defaultValue: t("walletUi.source.offline"),
      });
    }
    if (channel !== "online") return "";
    const simulated = method.startsWith("mock:");
    const provider = simulated ? method.slice(5) : method;
    let label = "";
    switch (provider) {
      case "fuiou_wechat":
      case "wechat_native":
      case "wechat_h5":
        label = t("merchantPayment.fuiou_wechat");
        break;
      case "fuiou_alipay":
      case "alipay_page":
      case "alipay_wap":
        label = t("merchantPayment.fuiou_alipay");
        break;
      default:
        return simulated || provider === "mock"
          ? t("walletUi.source.mock")
          : t("walletPayment.online");
    }
    return simulated ? t("walletUi.source.simulated", { label }) : label;
  }

  const amountRules = [
    { required: true, message: t("walletPayment.enterAmount") },
    { pattern: /^\d+(\.\d{1,2})?$/, message: t("walletUi.amount") },
  ];
  const positiveRules = [
    ...amountRules,
    { pattern: /[1-9]/, message: t("walletUi.positive") },
  ];
  const ledgerColumns = [
    {
      title: t("walletUi.time"),
      dataIndex: "created_at",
      render: (value: number) => formatServerDateTime(value, timeZone),
    },
    {
      title: t("walletUi.type"),
      dataIndex: "kind",
      render: (kind: string, row: LedgerItem) => {
        if (kind === "consume" && row.model_ref?.startsWith("plugin:")) {
          const name = row.model_ref.slice(7);
          const rates = row.meta?.rates;
          const price =
            rates?.unit_price_micro_cny ?? rates?.input_micro_cny_per_1m;
          const units = row.meta?.usage?.units;
          const title = t("pricingAdmin." + name, { defaultValue: name });
          if (!units || price == null) return title;
          return (
            title +
            " · " +
            t(name === "video" ? "walletUi.perSecond" : "walletUi.perCall", {
              units,
              price: formatMicroCny(price),
            })
          );
        }
        if (kind !== "topup")
          return t("walletUi.kind." + kind, { defaultValue: kind });
        return (
          rechargeSource(row.meta?.channel, row.meta?.method) ||
          t("walletUi.source.recharge")
        );
      },
    },
    {
      title: t("walletUi.amountLabel"),
      dataIndex: "delta_cny",
      align: "right" as const,
      render: (value: string) => "¥" + value,
    },
  ];
  const [summary, setSummary] = useState<Summary | null>(null);
  const [ledgerPage, setLedgerPage] = useState(1);
  const [ledgerTotal, setLedgerTotal] = useState(0);
  const [monthly, setMonthly] = useState<{
    month: string;
    total: number;
    opening_micro_cny: number;
    closing_micro_cny: number;
    models: Record<string, number>;
  }>();
  const [statementPage, setStatementPage] = useState(1);
  async function changePage(p: number) {
    const seq = ++ledgerSeq.current;
    try {
      const data = await request<{ items: LedgerItem[]; total: number }>(
        "/credits/ledger?page=" + p + "&page_size=10",
      );
      if (seq !== ledgerSeq.current) return;
      setLedger(data.items);
      setLedgerTotal(data.total);
      setLedgerPage(p);
    } catch (e) {
      message.error(apiErrorMessage(e, t("billingOps.error"), t));
    }
  }
  async function viewMonth(month: string, p = 1) {
    const seq = ++statementSeq.current;
    const pageOnly = monthly?.month === month && p !== statementPage;
    try {
      const data = await request<{
        items: LedgerItem[];
        month: string;
        total: number;
        opening_micro_cny: number;
        closing_micro_cny: number;
        models: Record<string, number>;
      }>(
        "/credits/statements?month=" +
          encodeURIComponent(month) +
          "&page_number=" +
          p +
          (pageOnly ? "&ledger_only=true" : ""),
      );
      if (seq !== statementSeq.current) return;
      setStatement(data.items);
      setMonthly(
        pageOnly && monthly ? { ...monthly, total: data.total } : data,
      );
      setStatementPage(p);
    } catch (e) {
      message.error(apiErrorMessage(e, t("walletUi.statementFailed"), t));
    }
  }
  const [ledger, setLedger] = useState<LedgerItem[]>([]);
  const [statement, setStatement] = useState<LedgerItem[]>([]);
  const [captcha, setCaptcha] = useState<CaptchaConfig>({
    provider: "unconfigured",
  });
  const [captchaToken, setCaptchaToken] = useState("");

  const reload = useCallback(async () => {
    const seq = ++ledgerSeq.current;
    const [wallet, page] = await Promise.all([
      request<Summary>("/credits/summary?view=balance"),
      request<{ items: LedgerItem[]; total: number }>(
        "/credits/ledger?page=1&page_size=10",
      ),
    ]);
    setSummary(wallet);
    setOrderPage(1);
    refreshOrders((n) => n + 1);
    if (seq !== ledgerSeq.current) return;
    setLedger(page.items);
    setLedgerPage(1);
    setLedgerTotal(page.total ?? page.items.length);
  }, []);

  useEffect(() => {
    void request<{ items: typeof notices }>("/credits/notifications")
      .then((r) => setNotices(r.items ?? []))
      .catch(() => setNotices([]));
    void reload().catch(() => setSummary(null));
    void request<CaptchaConfig>("/auth/phone/captcha")
      .then(setCaptcha)
      .catch(() => setCaptcha({ provider: "unconfigured" }));
  }, [reload]);

  useEffect(() => {
    if (captcha.provider !== "turnstile" || !captcha.site_key) return;
    const script = document.createElement("script");
    script.src =
      "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
    script.async = true;
    script.onload = () => {
      const host = document.getElementById("wallet-turnstile");
      const api = (
        window as unknown as {
          turnstile?: {
            render: (
              el: HTMLElement,
              options: { sitekey: string; callback: (token: string) => void },
            ) => void;
          };
        }
      ).turnstile;
      if (host && api && captcha.site_key) {
        api.render(host, {
          sitekey: captcha.site_key,
          callback: (token) => setCaptchaToken(token),
        });
      }
    };
    document.body.appendChild(script);
  }, [captcha]);

  return (
    <PageShell
      title={t("pageShell.wallet.title")}
      subtitle={t("pageShell.wallet.subtitle")}
      actions={
        <Button icon={<Bell size={16} />} onClick={() => setShowReminder(true)}>
          {t("walletUi.reminder")}
        </Button>
      }
    >
      <div className={styles.wallet}>
        {summary?.billing_enabled === false && (
          <Alert showIcon type="info" message={t("opsUI.freeMode")} />
        )}
        {summary?.account_status === "frozen" && (
          <Alert type="warning" showIcon message={t("walletUi.frozen")} />
        )}
        <section className={styles.summary}>
          <div className={styles.figures}>
            <div className={styles.balance}>
              <span>
                <Wallet size={17} />
                {t("walletUi.balance")}
              </span>
              <strong>
                ¥{summary?.display_cny ?? summary?.available_cny ?? "--"}
              </strong>
            </div>
            <div>
              <BillingTermLabel
                label={t("billingOps.available")}
                tip={t("billingOps.termTips.available")}
              />
              <strong>¥{summary?.available_cny ?? "--"}</strong>
            </div>
            <div>
              <BillingTermLabel
                label={t("billingOps.reserved")}
                tip={t("billingOps.termTips.reserved")}
              />
              <strong>
                {formatMicroCny(summary?.reserved_micro_cny ?? 0)}
              </strong>
            </div>
            <div>
              <BillingTermLabel
                label={t("billingOps.debt")}
                tip={t("billingOps.termTips.debt")}
              />
              <strong>{formatMicroCny(summary?.debt_micro_cny ?? 0)}</strong>
            </div>
          </div>
          {!!summary?.buckets?.length && (
            <div className={styles.buckets}>
              {summary.buckets.map((bucket) => (
                <div key={bucket.bucket}>
                  {t("walletBuckets." + bucket.bucket, {
                    defaultValue: bucket.bucket,
                  })}
                  <b>¥{bucket.remaining_cny}</b>
                  {bucket.expires_label && <span>{bucket.expires_label}</span>}
                </div>
              ))}
            </div>
          )}
        </section>
        <div className={styles.funding}>
          <RechargePanel reload={reload} />
          <section className={styles.panel}>
            <h2>
              <CreditCard size={19} />
              {t("walletUi.card")}
            </h2>
            <Form
              form={cardForm}
              className={styles.redeem}
              layout="vertical"
              requiredMark={false}
              size="large"
              onFinish={async (values: {
                card_no: string;
                pin: string;
                captcha_token?: string;
              }) => {
                const token =
                  captcha.provider === "turnstile" || captcha.mock
                    ? captchaToken
                    : values.captcha_token || captchaToken;
                if (!token) {
                  message.error(t("walletUi.needCaptcha"));
                  return;
                }
                try {
                  await request("/credits/cards/redeem", {
                    method: "POST",
                    body: JSON.stringify({ ...values, captcha_token: token }),
                  });
                  message.success(t("walletUi.redeemed"));
                  cardForm.resetFields();
                  if (captcha.mock || captcha.provider === "mock")
                    setCaptchaToken("");
                  await reload();
                } catch (exc) {
                  message.error(
                    apiErrorMessage(exc, t("walletUi.redeemFailed")),
                  );
                }
              }}
            >
              <Form.Item
                name="card_no"
                label={t("walletUi.number")}
                rules={[
                  {
                    required: true,
                    pattern: /^[0-9]{16}$/,
                    message: t("walletUi.cardNo"),
                  },
                ]}
              >
                <Input inputMode="numeric" placeholder={t("walletUi.cardNo")} />
              </Form.Item>
              <Form.Item
                name="pin"
                label={t("walletUi.password")}
                rules={[
                  { required: true, len: 16, message: t("walletUi.pin") },
                ]}
              >
                <Input.Password
                  autoComplete="off"
                  placeholder={t("walletUi.pin")}
                />
              </Form.Item>
              {captcha.provider === "turnstile" && captcha.site_key ? (
                <div id="wallet-turnstile" className={styles.challenge} />
              ) : captcha.mock || captcha.provider === "mock" ? (
                <Button
                  block
                  icon={<ShieldCheck size={17} />}
                  disabled={!!captchaToken}
                  onClick={() => setCaptchaToken("mock-ok")}
                >
                  {captchaToken ? t("walletUi.verified") : t("walletUi.verify")}
                </Button>
              ) : (
                <Form.Item name="captcha_token" rules={[{ required: true }]}>
                  <Input placeholder={t("walletUi.captcha")} />
                </Form.Item>
              )}
              <Button className={styles.redeemSubmit} block htmlType="submit">
                {t("walletUi.redeem")}
              </Button>
            </Form>
          </section>
        </div>
        <Tabs
          className={styles.records}
          activeKey={recordTab}
          onChange={setRecordTab}
          items={[
            {
              key: "ledger",
              label: t("walletUi.ledger"),
              children: (
                <Table
                  className={styles.ledger}
                  rowKey="id"
                  dataSource={ledger}
                  pagination={{
                    pageSize: 10,
                    current: ledgerPage,
                    total: ledgerTotal,
                    hideOnSinglePage: true,
                    showSizeChanger: false,
                    onChange: (p) => void changePage(p),
                  }}
                  columns={ledgerColumns}
                />
              ),
            },
            {
              key: "orders",
              label: t("walletUi.orders"),
              children: (
                <Table
                  rowKey="order_no"
                  dataSource={orders}
                  loading={loadingOrders}
                  scroll={{ x: 540 }}
                  pagination={{
                    current: orderPage,
                    total: orderTotal,
                    pageSize: 10,
                    showSizeChanger: false,
                    hideOnSinglePage: true,
                    onChange: setOrderPage,
                  }}
                  columns={[
                    { title: t("walletUi.orderNo"), dataIndex: "order_no" },
                    {
                      title: t("walletUi.source.title"),
                      dataIndex: "channel",
                      render: (channel: string, order: OrderItem) =>
                        rechargeSource(channel, order.method) || "—",
                    },
                    {
                      title: t("billingOps.status"),
                      dataIndex: "status",
                      render: (status: string, order: OrderItem) => (
                        <RefundStatus status={status} refund={order.refund} />
                      ),
                    },
                    {
                      title: t("walletUi.principal"),
                      dataIndex: "principal_cny",
                      align: "right",
                      render: (value: string) => "¥" + value,
                    },
                  ]}
                />
              ),
            },
            {
              key: "statement",
              label: t("walletUi.statement"),
              children: (
                <>
                  {" "}
                  <Form
                    layout="inline"
                    className={styles.query}
                    onFinish={(values: { month: string }) =>
                      viewMonth(values.month)
                    }
                  >
                    <Form.Item
                      name="month"
                      rules={[{ required: true, message: t("walletUi.month") }]}
                    >
                      <Input type="month" aria-label={t("billingOps.month")} />
                    </Form.Item>
                    <Button htmlType="submit">{t("billingOps.preview")}</Button>
                  </Form>
                  {monthly && (
                    <div style={{ marginTop: 12 }}>
                      {monthly.month} · {t("billingOps.opening")}{" "}
                      {formatMicroCny(monthly.opening_micro_cny)} ·{" "}
                      {t("billingOps.closing")}{" "}
                      {formatMicroCny(monthly.closing_micro_cny)}
                      {Object.entries(monthly.models || {}).map(
                        ([model, amount]) => (
                          <div key={model}>
                            {model} · {formatMicroCny(amount)}
                          </div>
                        ),
                      )}
                    </div>
                  )}
                  <Table
                    style={{ marginTop: 16 }}
                    rowKey="id"
                    className={styles.ledger}
                    dataSource={statement}
                    pagination={{
                      pageSize: 50,
                      current: statementPage,
                      total: monthly?.total,
                      hideOnSinglePage: true,
                      showSizeChanger: false,
                      onChange: (p) => {
                        if (monthly) void viewMonth(monthly.month, p);
                      },
                    }}
                    columns={ledgerColumns}
                  />
                </>
              ),
            },
            {
              key: "invoice",
              label: t("walletUi.invoice"),
              children: (
                <Form
                  className={styles.invoice}
                  layout="vertical"
                  onFinish={async (values: {
                    title: string;
                    amount_cny: string;
                    order_no?: string;
                  }) => {
                    try {
                      await request("/credits/invoices", {
                        method: "POST",
                        body: JSON.stringify(values),
                      });
                      message.success(t("walletUi.submitted"));
                    } catch (exc) {
                      message.error(
                        apiErrorMessage(exc, t("billingOps.error")),
                      );
                    }
                  }}
                >
                  <Form.Item
                    name="title"
                    label={t("walletUi.invoiceTitle")}
                    rules={[
                      {
                        required: true,
                        whitespace: true,
                        message: t("walletUi.title"),
                      },
                    ]}
                  >
                    <Input placeholder={t("walletUi.title")} />
                  </Form.Item>
                  <Form.Item
                    name="mode"
                    initialValue="A"
                    label={t("billingOps.invoiceMode")}
                  >
                    <Select
                      options={[
                        { value: "A", label: t("billingOps.byRecharge") },
                        { value: "B", label: t("billingOps.byConsumption") },
                      ]}
                    />
                  </Form.Item>
                  <Form.Item
                    noStyle
                    shouldUpdate={(prev, next) => prev.mode !== next.mode}
                  >
                    {({ getFieldValue }) =>
                      getFieldValue("mode") === "B" && (
                        <Form.Item
                          name="month"
                          preserve={false}
                          label={t("billingOps.month")}
                          rules={[{ required: true }]}
                        >
                          <Input type="month" />
                        </Form.Item>
                      )
                    }
                  </Form.Item>
                  <Form.Item name="tax_id" label={t("billingOps.taxId")}>
                    <Input />
                  </Form.Item>
                  <Form.Item
                    name="amount_cny"
                    label={t("walletUi.amountLabel")}
                    rules={positiveRules}
                  >
                    <Input inputMode="decimal" prefix="¥" />
                  </Form.Item>
                  <Form.Item
                    name="order_no"
                    label={t("walletUi.orderNo")}
                    rules={[
                      {
                        required: true,
                        whitespace: true,
                        message: t("walletUi.order"),
                      },
                    ]}
                  >
                    <Input placeholder={t("walletUi.order")} />
                  </Form.Item>
                  <Button htmlType="submit" type="primary">
                    {t("walletUi.apply")}
                  </Button>
                </Form>
              ),
            },
          ]}
        />
        <Modal
          open={showReminder}
          onCancel={() => setShowReminder(false)}
          footer={null}
          width={400}
          title={t("walletUi.reminder")}
        >
          {notices.length > 0 && (
            <>
              <h4>{t("opsUI.notice")}</h4>
              {notices.slice(0, 5).map((n) => (
                <p key={n.id}>
                  {formatServerDateTime(n.created_at, timeZone)} ·{" "}
                  {t(
                    n.kind === "debt" ? "billingOps.debt" : "opsUI." + n.kind,
                    { defaultValue: n.kind },
                  )}{" "}
                  {formatMicroCny(n.amount_micro_cny)}
                </p>
              ))}
            </>
          )}
          <Form
            layout="vertical"
            requiredMark={false}
            onFinish={async (values: { low_balance_cny: string }) => {
              try {
                await request("/credits/preferences", {
                  method: "PUT",
                  body: JSON.stringify(values),
                });
                message.success(t("walletUi.saved"));
                setShowReminder(false);
              } catch (exc) {
                message.error(apiErrorMessage(exc, t("billingOps.error")));
              }
            }}
          >
            <Form.Item
              name="low_balance_cny"
              label={t("walletUi.threshold")}
              rules={amountRules}
            >
              <Input
                inputMode="decimal"
                prefix="¥"
                suffix={t("walletPayment.yuan")}
              />
            </Form.Item>
            <Button htmlType="submit" type="primary">
              {t("walletUi.save")}
            </Button>
          </Form>
        </Modal>
      </div>
    </PageShell>
  );
}
