import { useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  Alert,
  Button,
  DatePicker,
  Empty,
  Select,
  Table,
  Tag,
  Typography,
} from "antd";
import dayjs, { type Dayjs } from "dayjs";
import utc from "dayjs/plugin/utc";
import timezone from "dayjs/plugin/timezone";
import { Download, RefreshCw } from "lucide-react";
import { request, requestBlob } from "../../../api/request";
import { saveDownload } from "../../../api/nativeFileSave";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../../utils/formatMessageTime";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";
import styles from "../Promos/index.module.less";

dayjs.extend(utc);
dayjs.extend(timezone);
const { RangePicker } = DatePicker;
type PromoUser = { user_name?: string | null; user_phone?: string | null };
function userLabel(_: unknown, row: PromoUser) {
  return [row.user_name, row.user_phone].filter(Boolean).join(" · ") || "—";
}

type Overview = {
  as_of: number;
  conservation_ok: boolean;
  conservation_error_micro_cny: number;
  issued_count: number;
  claimed_count: number;
  redeemed_count: number;
  claim_rate: number | null;
  redemption_rate: number | null;
  consumed_cny: string;
  remaining_cny: string;
  expired_count: number;
  revoked_count: number;
  sms_ok?: number;
  sms_failed?: number;
  sms_success_rate?: number | null;
  unsettled_count: number;
  settlement_anomaly_count: number;
  settlement_issues: { usage_log_id: number; status: string }[];
  ledger: (PromoUser & {
    id: number;
    user_id: number;
    kind: string;
    delta_cny: string;
    model_ref?: string | null;
    created_at: number;
  })[];
};

function reconciliationFilename(slug: string | null, timeZone: string) {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(new Date());
  const year = parts.find((part) => part.type === "year")?.value ?? "0000";
  const month = parts.find((part) => part.type === "month")?.value ?? "00";
  const day = parts.find((part) => part.type === "day")?.value ?? "00";
  const stamp = `${year}${month}${day}`;
  const safe = (slug ?? "").replace(/[^A-Za-z0-9_-]/g, "");
  return safe
    ? `reconciliation_${safe}_${stamp}.xlsx`
    : `reconciliation_all_${stamp}.xlsx`;
}

export default function CampaignReconciliation({
  campaignId,
}: {
  campaignId?: number;
}) {
  const { t } = useTranslation();
  const isAdmin = useCurrentUser()?.role === "admin";
  const timeZone = useServerTimezone();
  const [campaigns, setCampaigns] = useState<
    { id: number; name: string; slug: string }[]
  >([]);
  const [selected, setSelected] = useState<number | null>(campaignId ?? null);
  const [busy, setBusy] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [campaignError, setCampaignError] = useState("");
  const fail = (e: unknown, hint: string) =>
    message.error(apiErrorMessage(e, hint, t));
  const [overview, setOverview] = useState<Overview | null>(null);
  const [overviewTick, setOverviewTick] = useState(0);
  const [range, setRange] = useState<[Dayjs, Dayjs] | null>(null);

  const rangeQuery = useMemo(() => {
    if (!range) return "";
    const start = dayjs
      .tz(range[0].format("YYYY-MM-DD"), timeZone)
      .startOf("day")
      .unix();
    const end = dayjs
      .tz(range[1].format("YYYY-MM-DD"), timeZone)
      .endOf("day")
      .unix();
    return `&start=${start}&end=${end}`;
  }, [range, timeZone]);

  useEffect(() => {
    const controller = new AbortController();
    void request<{ items: typeof campaigns }>(
      "/admin/promos/reconciliation/campaigns",
      { signal: controller.signal },
    )
      .then((data) => {
        if (!controller.signal.aborted) setCampaigns(data.items);
      })
      .catch((error) => {
        if (!controller.signal.aborted)
          setCampaignError(apiErrorMessage(error, t("promos.loadFailed"), t));
      });
    return () => controller.abort();
  }, [t]);
  useEffect(() => {
    const path =
      selected == null
        ? "/admin/promos/reconciliation"
        : `/admin/promos/campaigns/${selected}/reconciliation`;
    const controller = new AbortController();
    let pending = false;
    async function refresh() {
      if (pending) return;
      pending = true;
      try {
        const payload = await request<Overview>(
          path + rangeQuery.replace(/^&/, "?"),
          { signal: controller.signal },
        );
        if (!controller.signal.aborted) {
          setOverview(payload);
          setLoadError("");
        }
      } catch (exc) {
        if (!controller.signal.aborted)
          setLoadError(apiErrorMessage(exc, t("promos.loadFailed"), t));
      } finally {
        pending = false;
      }
    }
    setOverview(null);
    void refresh();
    const timer = window.setInterval(() => {
      if (!document.hidden) void refresh();
    }, 30_000);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [overviewTick, rangeQuery, selected, t]);

  async function exportCampaign() {
    setBusy(true);
    try {
      const query =
        selected == null
          ? rangeQuery.replace(/^&/, "?")
          : "?campaign_id=" + selected + rangeQuery;
      const slug = campaigns.find((row) => row.id === selected)?.slug ?? null;
      const blob = await requestBlob(
        "/admin/promos/reconciliation/export.xlsx" + query,
      );
      if (await saveDownload(blob, reconciliationFilename(slug, timeZone)))
        message.success(t("common.savedToDownloads"));
    } catch (e) {
      fail(e, t("promos.downloadFailed"));
    } finally {
      setBusy(false);
    }
  }
  const rateKpi = (label: string, rate: number | null | undefined) => ({
    label,
    value: rate == null ? "—" : (rate * 100).toFixed(1),
    unit: rate == null ? "" : t("promos.kpiUnitPercent"),
  });
  const kpis = overview
    ? [
        {
          label: t("promos.kpiIssued"),
          value: String(overview.issued_count),
          unit: t("promos.kpiUnitCount"),
        },
        {
          label: t("promos.kpiClaimed"),
          value: String(overview.claimed_count),
          unit: t("promos.kpiUnitCount"),
        },
        rateKpi(t("promos.kpiClaimRate"), overview.claim_rate),
        {
          label: t("promos.kpiRedeemed"),
          value: String(overview.redeemed_count),
          unit: t("promos.kpiUnitCount"),
        },
        rateKpi(t("promos.kpiRedemptionRate"), overview.redemption_rate),
        {
          label: t("promos.kpiConsumed"),
          value: overview.consumed_cny,
          unit: t("promos.kpiUnitMoney"),
        },
        {
          label: t("promos.kpiRemaining"),
          value: overview.remaining_cny,
          unit: t("promos.kpiUnitMoney"),
        },
        {
          label: t("promos.kpiExpired"),
          value: String(overview.expired_count),
          unit: t("promos.kpiUnitCount"),
        },
        {
          label: t("promos.kpiRevoked"),
          value: String(overview.revoked_count),
          unit: t("promos.kpiUnitCount"),
        },
        rateKpi(t("promos.kpiSmsRate"), overview.sms_success_rate),
      ]
    : [];

  return (
    <div className={styles.stack}>
      <Typography.Text type="secondary">
        {t("promos.conservationHint")}
      </Typography.Text>
      {campaignError && <Alert type="error" showIcon message={campaignError} />}
      {loadError && <Alert type="error" showIcon message={loadError} />}
      <div className={styles.filters}>
        <Select
          aria-label={t("promos.allCampaigns")}
          showSearch
          optionFilterProp="label"
          style={{ width: 240, maxWidth: "100%" }}
          value={selected ?? "all"}
          options={[
            { value: "all", label: t("promos.allCampaigns") },
            ...campaigns.map((row) => ({ value: row.id, label: row.name })),
          ]}
          onChange={(value) =>
            setSelected(value === "all" ? null : Number(value))
          }
        />
        <RangePicker
          inputReadOnly
          style={{ maxWidth: "100%" }}
          value={range}
          onChange={(value) => {
            if (value && value[0] && value[1]) setRange([value[0], value[1]]);
            else setRange(null);
          }}
        />
        <Button
          icon={<RefreshCw size={14} />}
          onClick={() => setOverviewTick((n) => n + 1)}
        >
          {t("common.refresh")}
        </Button>
        {overview ? (
          <Tag color={overview.conservation_ok ? "success" : "error"}>
            {overview.conservation_ok
              ? t("promos.conservationOk")
              : t("promos.conservationBad", {
                  amount: overview.conservation_error_micro_cny,
                })}
          </Tag>
        ) : null}
        <Button
          icon={<Download size={14} />}
          loading={busy}
          disabled={!overview}
          onClick={() => void exportCampaign()}
        >
          {t("promos.exportExcel")}
        </Button>
      </div>
      {overview && (
        <Typography.Text type="secondary">
          {t("promos.kpiLastUpdated", {
            time: formatServerDateTime(overview.as_of, timeZone),
          })}
        </Typography.Text>
      )}
      <div className={styles.kpiGrid}>
        {kpis.map((item) => (
          <div key={item.label} className={styles.kpi}>
            <p className={styles.kpiLabel}>{item.label}</p>
            <p className={styles.kpiValue}>
              {item.value}
              <span className={styles.kpiUnit}>{item.unit}</span>
            </p>
          </div>
        ))}
      </div>
      {overview &&
      (overview.unsettled_count > 0 ||
        overview.settlement_anomaly_count > 0) ? (
        <Alert
          type="warning"
          showIcon
          message={t("promos.settlementIssues", {
            unsettled: overview.unsettled_count,
            anomalies: overview.settlement_anomaly_count,
          })}
          description={overview.settlement_issues?.map((issue) => (
            <div key={issue.usage_log_id}>
              #{issue.usage_log_id} ·{" "}
              {t(`promos.settlementStatus.${issue.status}`, {
                defaultValue: issue.status,
              })}
              {isAdmin && issue.status !== "settled" && (
                <Button
                  type="link"
                  disabled={busy}
                  onClick={async () => {
                    setBusy(true);
                    try {
                      await request(
                        `/admin/promos/reconciliation/settlements/${issue.usage_log_id}/retry`,
                        { method: "POST" },
                      );
                      setOverviewTick((value) => value + 1);
                    } catch (exc) {
                      fail(exc, t("promos.retryFailed"));
                    } finally {
                      setBusy(false);
                    }
                  }}
                >
                  {t("promos.retrySettlement")}
                </Button>
              )}
            </div>
          ))}
        />
      ) : null}
      <Table
        scroll={{ x: 660 }}
        rowKey="id"
        dataSource={overview?.ledger ?? []}
        pagination={{ pageSize: 20, hideOnSinglePage: true }}
        locale={{ emptyText: <Empty description={t("promos.ledgerEmpty")} /> }}
        columns={[
          {
            title: t("promos.colTime"),
            dataIndex: "created_at",
            render: (value: number) => formatServerDateTime(value, timeZone),
          },
          {
            title: t("promos.colKind"),
            dataIndex: "kind",
            render: (kind: string) => (
              <Tag>{t("walletUi.kind." + kind, { defaultValue: kind })}</Tag>
            ),
          },
          {
            title: t("promos.colDelta"),
            dataIndex: "delta_cny",
            render: (value: string) => (
              <span
                className={
                  value.startsWith("-") ? styles.amountNeg : styles.amountPos
                }
              >
                {value.startsWith("-") ? value : `+${value}`}
              </span>
            ),
          },
          { title: t("promos.colUser"), render: userLabel },
          {
            title: t("promos.colModel"),
            dataIndex: "model_ref",
            render: (value: string | null | undefined) => value || "—",
          },
        ]}
      />
    </div>
  );
}
