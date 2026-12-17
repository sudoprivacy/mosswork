import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Button, Input, Modal } from "antd";
import { AlipayCircleFilled, WechatFilled } from "@ant-design/icons";
import { Check, Info, Pencil, QrCode, WalletCards } from "lucide-react";
import { QRCodeSVG } from "qrcode.react";
import { request } from "../../api/request";
import { parseApiError } from "../../utils/apiError";
import { message } from "../../utils/antdMessage";
import styles from "./index.module.less";

const plans = ["10", "50", "100", "200", "500", "custom"];
const methods = ["fuiou_wechat", "fuiou_alipay"];
type Options = {
  providers: string[];
  configured: boolean;
  packages?: {
    paid_micro_cny: number;
    bonus_micro_cny: number;
    bonus_valid_days: number;
  }[];
};
type Payment = {
  orderNo: string;
  url: string;
  amount: string;
  provider: string;
};

export default function RechargePanel({
  reload,
}: {
  reload: () => Promise<void>;
}) {
  const { t } = useTranslation();
  const [options, setOptions] = useState<Options>();
  const [plan, setPlan] = useState("100");
  const [custom, setCustom] = useState("");
  const [provider, setProvider] = useState("");
  const [creating, setCreating] = useState(false);
  const [pendingOrder, setPendingOrder] = useState<Payment | null>(null);
  const [showQr, setShowQr] = useState(false);

  const amount = plan === "custom" ? custom.trim() : plan;
  const error = !amount
    ? t("walletPayment.enterAmount")
    : !/^\d+(\.\d{1,2})?$/.test(amount) || Number(amount) > 9223372036854.77
    ? t("walletUi.amount")
    : Number(amount) === 0
    ? t("walletUi.positive")
    : "";
  const payable = error ? "" : Number(amount).toFixed(2);
  const bonus = options?.packages?.find(
    (item) => item.paid_micro_cny === Math.round(Number(payable) * 1_000_000),
  );

  useEffect(() => {
    void request<Options>("/credits/recharge-options")
      .then((data) => {
        setOptions(data);
        setProvider(
          methods.find((method) => data.providers?.includes(method)) ?? "",
        );
      })
      .catch(() => setOptions({ configured: false, providers: [] }));
  }, []);

  useEffect(() => {
    if (!pendingOrder) return;
    let ticks = 0;
    let disposed = false;
    let querying = false;
    const queryOrder = () => {
      if (disposed || querying) return;
      querying = true;
      ticks += 1;
      void request<{ status: string }>(
        `/credits/recharge-orders/${pendingOrder.orderNo}`,
      )
        .then(async (order) => {
          if (disposed) return;
          if (order.status === "credited") {
            window.clearInterval(timer);
            message.success(t("walletPayment.credited"));
            setPendingOrder(null);
            setShowQr(false);
            await reload();
          } else if (order.status === "closed") {
            window.clearInterval(timer);
            setPendingOrder(null);
            setShowQr(false);
            message.info(t("walletPayment.closed"));
            await reload();
          } else if (ticks === 20) {
            window.clearInterval(timer);
            message.warning(t("walletPayment.pending"));
          }
        })
        .catch(() => undefined)
        .finally(() => {
          querying = false;
        });
    };
    const timer = window.setInterval(queryOrder, 3000);
    const resume = () => {
      if (!document.hidden) queryOrder();
    };
    window.addEventListener("focus", resume);
    document.addEventListener("visibilitychange", resume);
    return () => {
      disposed = true;
      window.clearInterval(timer);
      window.removeEventListener("focus", resume);
      document.removeEventListener("visibilitychange", resume);
    };
  }, [pendingOrder, reload, t]);

  async function createOrder() {
    if (creating || !provider || !payable) return;
    setCreating(true);
    try {
      const created = await request<{
        order_no: string;
        payment?: { code_url?: string };
      }>("/credits/recharge-orders", {
        method: "POST",
        headers: { "Idempotency-Key": "wallet-" + Date.now() },
        body: JSON.stringify({ amount_cny: payable, provider }),
      });
      if (!created.payment?.code_url) {
        message.error(t("walletPayment.failed"));
        return;
      }
      setPendingOrder({
        orderNo: created.order_no,
        url: created.payment.code_url,
        amount: payable,
        provider,
      });
      setShowQr(true);
    } catch (exc) {
      const code = parseApiError(exc)?.code;
      message.error(
        code === "RECHARGE_LIMIT_EXCEEDED" || code === "CREDIT_ACCOUNT_FROZEN"
          ? t("apiErrors." + code)
          : t("walletPayment.failed"),
      );
      return;
    } finally {
      setCreating(false);
    }
    await reload();
  }

  return (
    <section className={styles.panel}>
      <h2>
        <WalletCards size={19} />
        {t("walletPayment.online")}
      </h2>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void createOrder();
        }}
      >
        <fieldset className={styles.choices} disabled={creating}>
          <legend>{t("walletPayment.amountLabel")}</legend>
          <div className={styles.plans}>
            {plans.map((value) => (
              <label key={value} className={styles.choice}>
                <input
                  type="radio"
                  name="plan"
                  value={value}
                  checked={plan === value}
                  onChange={() => setPlan(value)}
                />
                {value === "custom" ? (
                  <span className={styles.custom}>
                    <Pencil size={15} />
                    {t("walletPayment.custom")}
                  </span>
                ) : (
                  <span>
                    <small>¥</small>
                    {value}
                  </span>
                )}
                {value === "100" && (
                  <span className={styles.recommended}>
                    {t("walletPayment.recommended")}
                  </span>
                )}
                {plan === value && (
                  <span className={styles.tick}>
                    <Check size={12} strokeWidth={3} />
                  </span>
                )}
              </label>
            ))}
          </div>
          {plan === "custom" && (
            <div className={styles.customInput}>
              <Input
                autoFocus
                size="large"
                prefix="¥"
                suffix={t("walletPayment.yuan")}
                aria-label={t("walletPayment.amountLabel")}
                inputMode="decimal"
                placeholder={t("walletPayment.enterAmount")}
                value={custom}
                onChange={(event) => setCustom(event.target.value)}
                status={custom && error ? "error" : undefined}
                aria-invalid={!!custom && !!error}
              />
              {custom && error && (
                <div role="alert" className={styles.invalid}>
                  {error}
                </div>
              )}
            </div>
          )}
        </fieldset>
        <fieldset className={styles.choices} disabled={creating}>
          <legend>{t("walletPayment.channel")}</legend>
          <div className={styles.providers}>
            {methods
              .filter((value) => options?.providers?.includes(value))
              .map((value) => (
                <label key={value} className={styles.choice}>
                  <input
                    type="radio"
                    name="provider"
                    value={value}
                    checked={value === provider}
                    onChange={() => setProvider(value)}
                  />
                  {value === "fuiou_wechat" ? (
                    <WechatFilled style={{ color: "#09b765", fontSize: 22 }} />
                  ) : (
                    <AlipayCircleFilled
                      style={{ color: "#1677ff", fontSize: 21 }}
                    />
                  )}
                  {t("merchantPayment." + value)}
                  {provider === value && (
                    <span className={styles.tick}>
                      <Check size={12} strokeWidth={3} />
                    </span>
                  )}
                </label>
              ))}
          </div>
        </fieldset>
        {bonus && bonus.bonus_micro_cny > 0 && (
          <div className={styles.bonus}>
            {t("walletPayment.bonus", {
              amount: (bonus.bonus_micro_cny / 1_000_000).toFixed(2),
              days: bonus.bonus_valid_days,
            })}
          </div>
        )}
        <div className={styles.checkout}>
          <div aria-live="polite">
            {t("walletPayment.payable")}{" "}
            <strong>{payable ? "¥" + payable : "—"}</strong>
          </div>
          <Button
            htmlType="submit"
            type="primary"
            size="large"
            loading={creating}
            disabled={!provider || !payable}
          >
            {t("walletPayment.pay")}
          </Button>
        </div>
        {options && !provider && (
          <div className={styles.hint}>
            <Info size={15} />
            {t("walletPayment.unavailable")}
          </div>
        )}
      </form>
      {pendingOrder && (
        <>
          <Button
            type="link"
            icon={<QrCode size={16} />}
            onClick={() => setShowQr(true)}
          >
            {t("walletPayment.pendingCode")} ¥{pendingOrder.amount}
          </Button>
          <Modal
            open={showQr}
            width={380}
            footer={null}
            onCancel={() => setShowQr(false)}
            title={t("merchantPayment." + pendingOrder.provider)}
          >
            <div className={styles.qr}>
              <strong>¥{pendingOrder.amount}</strong>
              <QRCodeSVG value={pendingOrder.url} size={208} marginSize={4} />
              {pendingOrder.orderNo}
              {pendingOrder.url.startsWith("https://") && (
                <Button
                  href={pendingOrder.url}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {t("billingOps.checkout")}
                </Button>
              )}
            </div>
          </Modal>
        </>
      )}
    </section>
  );
}
