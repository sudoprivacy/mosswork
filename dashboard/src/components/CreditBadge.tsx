import { Link } from "react-router-dom";
import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Alert, Button, Drawer, Input, Modal, Table, Tag } from "antd";
import { useLocation } from "react-router-dom";
import { useCurrentUser } from "../hooks/useCurrentUser";
import { isExternalEventUser } from "../utils/permissions";
import { Wallet } from "lucide-react";
import { request } from "../api/request";
import { apiErrorMessage } from "../utils/apiError";
import { message } from "../utils/antdMessage";
import { useServerTimezone } from "../hooks/useServerTimezone";
import {
  CREDIT_REQUIRED_EVENT,
  CREDITS_CHANGED_EVENT,
} from "../utils/creditEvents";
import { formatServerDateTime } from "../utils/formatMessageTime";
import styles from "./CreditBadge.module.less";

type Grant = {
  id: number;
  remaining_cny: string;
  expires_at: number;
};

type Summary = {
  billing_enabled: boolean;
  debt_micro_cny?: number;
  reserved_micro_cny?: number;
  account_status?: string;
  low_balance_alert?: boolean;
  buckets?: { bucket: string; remaining_cny: string; expires_label?: string }[];
  available_cny: string;
  available_micro_cny: number;
  pending_vouchers: {
    voucher_code: string;
    amount_cny: string;
    campaign_name: string;
  }[];
  active_grants: Grant[];
};

type LedgerItem = {
  id: number;
  kind: string;
  delta_cny: string;
  created_at: number;
  model_ref?: string | null;
};

type Ledger = {
  items: LedgerItem[];
  total: number;
  page: number;
  page_size: number;
};

const WEEK_SECONDS = 7 * 24 * 60 * 60;

function kindColor(kind: string): string {
  if (kind === "redeem") return "success";
  if (kind === "consume") return "processing";
  if (kind === "adjust") return "warning";
  if (kind === "expire") return "error";
  return "default";
}

export default function CreditBadge() {
  const user = useCurrentUser();
  return user && isExternalEventUser(user) ? (
    <WalletBadge key={user.id} userId={user.id} />
  ) : null;
}

function WalletBadge({ userId }: { userId: number }) {
  const { t } = useTranslation();
  const timeZone = useServerTimezone();
  const location = useLocation();
  const handoffCode: unknown = location.state?.voucherCode;
  const [summary, setSummary] = useState<Summary | null>(null);
  const [open, setOpen] = useState(false);
  const [ledger, setLedger] = useState<LedgerItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [code, setCode] = useState("");
  const [redeeming, setRedeeming] = useState(false);
  const [pending, setPending] = useState<
    Summary["pending_vouchers"][number] | null
  >(null);
  const sequence = useRef(0);
  const active = Boolean(
    summary?.billing_enabled || summary?.pending_vouchers.length,
  );

  const refresh = useCallback(() => {
    const revision = ++sequence.current;
    void request<Summary>("/credits/summary")
      .then((data) => {
        if (revision === sequence.current) setSummary(data);
      })
      .catch(() => {});
    if (open) {
      void request<Ledger>(`/credits/ledger?page=${page}&page_size=20`)
        .then((data) => {
          if (revision !== sequence.current) return;
          setLedger(data.items);
          setTotal(data.total);
        })
        .catch(() => {});
    }
  }, [open, page]);

  useEffect(() => {
    refresh();
    const visible = () => {
      if (!document.hidden) refresh();
    };
    const interval = active ? window.setInterval(visible, 5000) : undefined;
    document.addEventListener("visibilitychange", visible);
    window.addEventListener("focus", visible);
    window.addEventListener(CREDITS_CHANGED_EVENT, refresh);
    return () => {
      sequence.current++;
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", visible);
      window.removeEventListener("focus", visible);
      window.removeEventListener(CREDITS_CHANGED_EVENT, refresh);
    };
  }, [active, refresh]);

  useEffect(() => {
    if (!summary) return;
    const vouchers = summary.pending_vouchers;
    const seenKey = (voucher: string) =>
      `mosswork:credit-activate:${userId}:${voucher}`;
    if (pending) {
      if (!vouchers.some((v) => v.voucher_code === pending.voucher_code))
        setPending(null);
      return;
    }
    const preferred = vouchers.find((v) => v.voucher_code === handoffCode);
    const candidate = [preferred, ...vouchers].find(
      (v) => v && !sessionStorage.getItem(seenKey(v.voucher_code)),
    );
    if (candidate) {
      sessionStorage.setItem(seenKey(candidate.voucher_code), "1");
      setCode(candidate.voucher_code);
      setPending(candidate);
    }
  }, [summary, handoffCode, pending, userId]);

  async function redeem(voucher: string) {
    if (!voucher || redeeming) return;
    setRedeeming(true);
    try {
      await request("/credits/redeem", {
        method: "POST",
        body: JSON.stringify({ voucher_code: voucher }),
      });
      setCode("");
      setPending(null);
      setPage(1);
      message.success(t("credits.redeemOk"));
      refresh();
    } catch (exc) {
      message.error(apiErrorMessage(exc, t("credits.redeemFailed"), t));
    } finally {
      setRedeeming(false);
    }
  }

  const [insufficient, setInsufficient] = useState<{
    required_micro_cny?: number;
    minimum_micro_cny?: number;
  } | null>(null);
  useEffect(() => {
    const handle = (e: Event) =>
      setInsufficient((e as CustomEvent).detail || {});
    window.addEventListener(CREDIT_REQUIRED_EVENT, handle);
    return () => window.removeEventListener(CREDIT_REQUIRED_EVENT, handle);
  }, []);
  if (!summary || !active) return null;
  const required =
    insufficient?.required_micro_cny ?? insufficient?.minimum_micro_cny;
  const breakdown = [
    ...(summary.buckets || []).map(
      (b) =>
        t("walletBuckets." + b.bucket) +
        " ¥" +
        b.remaining_cny +
        " " +
        (b.expires_label || ""),
    ),
    t("billingOps.reserved") +
      " ¥" +
      ((summary.reserved_micro_cny || 0) / 1e6).toFixed(2),
    t("billingOps.debt") +
      " ¥" +
      ((summary.debt_micro_cny || 0) / 1e6).toFixed(2),
  ];
  if (summary.account_status === "frozen")
    breakdown.unshift(t("walletUi.frozen"));

  const soon = summary.active_grants.find(
    (grant) =>
      grant.expires_at > 0 &&
      grant.expires_at - Math.floor(Date.now() / 1000) < WEEK_SECONDS,
  );
  const kindLabel = (kind: string) => {
    if (kind === "redeem") return t("credits.kindRedeem");
    if (kind === "consume") return t("credits.kindConsume");
    if (kind === "adjust") return t("credits.kindAdjust");
    if (kind === "expire") return t("credits.kindExpire");
    return t("walletUi.kind." + kind, { defaultValue: kind });
  };

  return (
    <div className={styles.wrap}>
      <button
        type="button"
        className={styles.badge}
        title={breakdown.join("\n")}
        style={
          summary.low_balance_alert
            ? { color: "var(--fn-color-warning,#b36308)" }
            : undefined
        }
        aria-label={t("credits.badgeLabel", { amount: summary.available_cny })}
        onClick={() => {
          setOpen(true);
          setPage(1);
        }}
      >
        <Wallet size={15} />
        <span className={styles.amount}>¥{summary.available_cny}</span>
      </button>
      <Modal
        open={!!insufficient}
        title={t("opsUI.quota")}
        footer={null}
        onCancel={() => setInsufficient(null)}
      >
        <p>
          {t("billingOps.available")} ¥{summary.available_cny}
        </p>
        {required != null && (
          <p>
            {t("opsUI.need")} ¥{(required / 1e6).toFixed(6)}
          </p>
        )}
        <Link to="/wallet" onClick={() => setInsufficient(null)}>
          {t("opsUI.goto")}
        </Link>
      </Modal>
      <Modal
        open={Boolean(pending)}
        centered
        title={t("credits.activateTitle", { amount: pending?.amount_cny })}
        okText={t("credits.activateOk")}
        cancelText={t("common.cancel")}
        confirmLoading={redeeming}
        onCancel={() => setPending(null)}
        onOk={() => pending && void redeem(pending.voucher_code)}
      >
        {pending?.campaign_name}
      </Modal>
      <Drawer
        title={t("credits.ledger")}
        open={open}
        onClose={() => setOpen(false)}
        width={420}
        destroyOnClose
      >
        <div className={styles.section}>
          <p className={styles.balance}>
            <span className={styles.balanceUnit}>¥</span>
            {summary.available_cny}
          </p>
          <Link to="/wallet">{t("credits.openWallet", "钱包")}</Link>
          {summary.available_micro_cny <= 0 ? (
            <Alert
              type="warning"
              showIcon
              message={t("credits.exhausted")}
              description={t("credits.exhaustedHint")}
            />
          ) : null}
          {soon ? (
            <Alert
              type="info"
              showIcon
              message={t("credits.expiring")}
              description={t("credits.expiringHint", {
                amount: soon.remaining_cny,
                date: formatServerDateTime(soon.expires_at, timeZone),
              })}
            />
          ) : null}
          <form
            className={styles.redeemRow}
            onSubmit={(event) => {
              event.preventDefault();
              void redeem(code.trim());
            }}
          >
            <Input
              value={code}
              placeholder={t("credits.redeemPlaceholder")}
              onChange={(event) => setCode(event.target.value)}
            />
            <Button htmlType="submit" type="primary" loading={redeeming}>
              {t("credits.redeem")}
            </Button>
          </form>
          <Table
            size="small"
            rowKey="id"
            dataSource={ledger}
            pagination={{
              current: page,
              pageSize: 20,
              total,
              showSizeChanger: false,
              onChange: setPage,
            }}
            locale={{ emptyText: t("credits.emptyLedger") }}
            columns={[
              {
                title: t("promos.colKind"),
                dataIndex: "kind",
                render: (kind: string) => (
                  <Tag color={kindColor(kind)}>{kindLabel(kind)}</Tag>
                ),
              },
              {
                title: t("promos.colDelta"),
                dataIndex: "delta_cny",
                render: (value: string) => (
                  <span className={styles.ledgerAmount}>
                    {value.startsWith("-") ? value : `+${value}`}
                  </span>
                ),
              },
              {
                title: t("promos.colTime"),
                dataIndex: "created_at",
                render: (value: number) =>
                  formatServerDateTime(value, timeZone),
              },
            ]}
          />
        </div>
      </Drawer>
    </div>
  );
}
