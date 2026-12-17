import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import {
  Alert,
  Button,
  DatePicker,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
} from "antd";
import dayjs, { type Dayjs } from "dayjs";
import utc from "dayjs/plugin/utc";
import timezone from "dayjs/plugin/timezone";
import { Coins, Download, MessageSquare, Scale, Ticket } from "lucide-react";
import PageShell from "../../../layouts/PageShell";
import TabBar, { type TabBarItem } from "../../../components/TabLabel/TabBar";
import { TabPanelHeader } from "../../Settings/AdvancedSettings/TabPanelHeader";
import { request, requestBlob } from "../../../api/request";
import { apiErrorMessage, parseApiError } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../../utils/formatMessageTime";
import styles from "./index.module.less";
import { adjustAmountError } from "./adjustAmount";

const { RangePicker } = DatePicker;
dayjs.extend(utc);
dayjs.extend(timezone);
const WALL_TIME = "YYYY-MM-DDTHH:mm:ss";

type TabKey = "campaigns" | "reconcile" | "pricing" | "sms";

const SELECTED_CAMPAIGN_KEY = "mosswork.promos.campaign";
const VOUCHERS_PER_PAGE = 20;

function readStoredCampaign(): number | "all" | null {
  try {
    const raw = sessionStorage.getItem(SELECTED_CAMPAIGN_KEY);
    if (raw == null) return null;
    if (raw === "all") return "all";
    const id = Number(raw);
    return Number.isFinite(id) ? id : null;
  } catch {
    return null;
  }
}

function storeCampaign(id: number | null) {
  try {
    sessionStorage.setItem(
      SELECTED_CAMPAIGN_KEY,
      id == null ? "all" : String(id),
    );
  } catch {
    /* private browsing */
  }
}

type PromoUser = { user_name?: string | null; user_phone?: string | null };
function userLabel(_: unknown, row: PromoUser) {
  return [row.user_name, row.user_phone].filter(Boolean).join(" · ") || "—";
}

type Campaign = {
  grant_role_id?: string;
  id: number;
  slug: string;
  name: string;
  subtitle?: string | null;
  status: string;
  starts_at: number | null;
  ends_at: number | null;
  amount_cny: string;
  auto_redeem_on_claim: boolean;
  grant_model_refs?: string[];
  max_claims_per_user?: number;
  consumed_cny?: string;
  counts?: Record<string, number>;
};

type CatalogItem = {
  ref: string;
  model?: string;
  provider_name?: string;
  priced?: boolean;
};

type PricingRow = {
  model_ref: string;
  input_cny_per_1m: string;
  output_cny_per_1m: string;
  cache_read_cny_per_1m: string;
  cache_write_cny_per_1m: string;
  enabled: boolean;
  active: boolean;
};

type Voucher = PromoUser & {
  id: number;
  batch_no: string;
  voucher_code: string;
  status: string;
  claimed_by_user_id: number | null;
  claimed_at: number | null;
  redeemed_at: number | null;
};

type PricingPayload = { items: PricingRow[]; catalog: CatalogItem[] };

type SmsVerificationSettings = {
  template_parameters: "code" | "code_and_minutes";
  validity_minutes: number;
  cooldown_seconds: number;
  phone_hourly_limit: number;
  ip_hourly_limit: number;
  max_attempts: number;
};

const smsLimitFields = [
  ["cooldown_seconds", "promos.smsCooldownSeconds"],
  ["phone_hourly_limit", "promos.smsPhoneHourlyLimit"],
  ["ip_hourly_limit", "promos.smsIpHourlyLimit"],
  ["validity_minutes", "promos.smsValidityMinutes"],
  ["max_attempts", "promos.smsMaxAttempts"],
] as const;

type SmsConfig = {
  provider: string;
  configured: boolean;
  sdk_app_id: string;
  sign_name: string;
  template_id: string;
  region: string;
  secret_id_set: boolean;
  secret_key_set: boolean;
  verification: SmsVerificationSettings;
};

type SmsFormValues = Omit<
  SmsConfig,
  "configured" | "secret_id_set" | "secret_key_set"
> & {
  secret_id?: string;
  secret_key?: string;
};

type LookupHit = {
  id: number;
  campaign_id: number;
  voucher_code: string;
  campaign_name: string;
  campaign_slug: string;
  status: string;
  claimed_phone_masked: string | null;
  claimed_at: number | null;
  redeemed_at: number | null;
};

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

const TABS: TabBarItem<TabKey>[] = [
  { key: "campaigns", labelKey: "promos.tabs.campaigns", icon: Ticket },
  { key: "reconcile", labelKey: "promos.tabs.reconcile", icon: Scale },
  { key: "pricing", labelKey: "promos.tabs.pricing", icon: Coins },
  { key: "sms", labelKey: "promos.tabs.sms", icon: MessageSquare },
];

function parseTab(raw: string | null): TabKey {
  if (raw === "reconcile" || raw === "pricing" || raw === "sms") return raw;
  return "campaigns";
}

function statusColor(status: string): string {
  if (status === "active") return "success";
  if (status === "paused") return "warning";
  if (status === "ended") return "error";
  return "default";
}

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

function adjustTarget(account: string): { user_id?: number; phone?: string } {
  const raw = account.trim();
  if (/^1\d{10}$/.test(raw)) return { phone: raw };
  if (/^\d+$/.test(raw)) return { user_id: Number(raw) };
  return { phone: raw };
}

async function download(path: string, filename: string) {
  const blob = await requestBlob(path);
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

export default function AdminPromosPage() {
  const isAdmin = useCurrentUser()?.role === "admin";
  const [roles, setRoles] = useState<{ value: string; label: string }[]>([]);
  const { t } = useTranslation();
  const timeZone = useServerTimezone();
  const [searchParams, setSearchParams] = useSearchParams();
  const [activeTab, setActiveTab] = useState<TabKey>(() =>
    isAdmin ? parseTab(searchParams.get("tab")) : "campaigns",
  );
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [voucherPage, setVoucherPage] = useState(1);
  const [selected, setSelectedState] = useState<number | null>(() => {
    const stored = readStoredCampaign();
    return typeof stored === "number" ? stored : null;
  });
  const setSelected = useCallback((id: number | null) => {
    setVoucherPage(1);
    setSelectedState(id);
    storeCampaign(id);
  }, []);
  const [catalog, setCatalog] = useState<CatalogItem[]>([]);
  const [prices, setPrices] = useState<PricingRow[]>([]);
  const [sms, setSms] = useState<SmsConfig | null>(null);
  const [smsForm] = Form.useForm();
  const [overview, setOverview] = useState<Overview | null>(null);
  const [overviewTick, setOverviewTick] = useState(0);
  const [range, setRange] = useState<[Dayjs, Dayjs] | null>(null);
  const [loadError, setLoadError] = useState("");
  const [createOpen, setCreateOpen] = useState(false);
  const [batchMode, setBatchMode] = useState<"batch" | "replacement" | null>(
    null,
  );
  const [revokeOpen, setRevokeOpen] = useState(false);
  const [priceOpen, setPriceOpen] = useState(false);
  const [priceTarget, setPriceTarget] = useState<CatalogItem | null>(null);
  const [busy, setBusy] = useState(false);
  const [testResult, setTestResult] = useState("");
  const [vouchers, setVouchers] = useState<Voucher[]>([]);
  const [voucherTotal, setVoucherTotal] = useState(0);
  const [voucherTick, setVoucherTick] = useState(0);
  const [revokeTarget, setRevokeTarget] = useState<Pick<
    Voucher,
    "id" | "voucher_code"
  > | null>(null);
  const [editTarget, setEditTarget] = useState<Campaign | null>(null);
  const [lookup, setLookup] = useState<LookupHit | null>(null);
  const [lookupHint, setLookupHint] = useState("");
  const [adjustOpen, setAdjustOpen] = useState(false);
  const [adjustError, setAdjustError] = useState("");
  const pickedCampaign = useRef(false);
  const lookupSequence = useRef(0);

  const fail = useCallback(
    (exc: unknown, fallback: string) => {
      const text = apiErrorMessage(exc, fallback, t);
      setLoadError(text);
      message.error(text);
    },
    [t],
  );

  const reload = useCallback(async () => {
    const payload = await request<{ items: Campaign[] }>(
      "/admin/promos/campaigns",
    );
    setCampaigns(payload.items);
    setLoadError("");
  }, []);

  const loadPricing = useCallback(async () => {
    const payload = await request<PricingPayload>("/admin/pricing");
    setCatalog(payload.catalog ?? []);
    setPrices(payload.items ?? []);
  }, []);

  useEffect(() => {
    void reload().catch((exc: unknown) => fail(exc, t("promos.loadFailed")));
    void loadPricing().catch(() => {
      setCatalog([]);
      setPrices([]);
    });
    void request<typeof roles>("/admin/promos/grant-roles")
      .then(setRoles)
      .catch((exc: unknown) => fail(exc, t("promos.loadFailed")));
    if (isAdmin)
      void request<SmsConfig>("/admin/sms-config")
        .then(setSms)
        .catch(() => setSms(null));
  }, [isAdmin, fail, loadPricing, reload, t]);

  useEffect(() => {
    setActiveTab(isAdmin ? parseTab(searchParams.get("tab")) : "campaigns");
  }, [searchParams, isAdmin]);

  const selectTab = (key: TabKey) => {
    setLoadError("");
    setLookupHint("");
    setActiveTab(key);
    if (key === "campaigns") {
      searchParams.delete("tab");
      setSearchParams(searchParams, { replace: true });
    } else {
      setSearchParams({ tab: key }, { replace: true });
    }
  };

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
    setVouchers([]);
    if (selected == null) {
      setVoucherTotal(0);
      return;
    }
    if (activeTab !== "campaigns") return;
    const controller = new AbortController();
    void request<{ items: Voucher[]; total: number }>(
      `/admin/promos/campaigns/${selected}/vouchers?page=${voucherPage}&page_size=${VOUCHERS_PER_PAGE}`,
      { signal: controller.signal },
    )
      .then((payload) => {
        if (!controller.signal.aborted) {
          setVouchers(payload.items);
          setVoucherTotal(payload.total);
        }
      })
      .catch((exc: unknown) => {
        if (!controller.signal.aborted) fail(exc, t("promos.loadFailed"));
      });
    return () => controller.abort();
  }, [activeTab, fail, selected, t, voucherPage, voucherTick]);

  useEffect(() => {
    if (activeTab !== "reconcile") return;
    const path =
      selected == null
        ? "/admin/promos/reconciliation"
        : `/admin/promos/campaigns/${selected}/reconciliation`;
    const controller = new AbortController();
    let pending = false;
    async function refresh() {
      if (pending || document.hidden) return;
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
    const timer = window.setInterval(refresh, 30_000);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [activeTab, overviewTick, rangeQuery, selected, t]);

  useEffect(() => {
    if (pickedCampaign.current || campaigns.length === 0) return;
    const stored = readStoredCampaign();
    if (stored === "all") {
      pickedCampaign.current = true;
      setSelectedState(null);
      return;
    }
    if (
      typeof stored === "number" &&
      campaigns.some((row) => row.id === stored)
    ) {
      pickedCampaign.current = true;
      setSelectedState(stored);
      return;
    }
    pickedCampaign.current = true;
    const running = campaigns.find((row) => row.status === "active");
    const next = (running ?? campaigns[0]).id;
    storeCampaign(next);
    setSelectedState(next);
  }, [campaigns]);

  const selectedCampaign = campaigns.find((row) => row.id === selected) ?? null;
  const priceByRef = useMemo(() => {
    const map = new Map<string, PricingRow>();
    for (const row of prices) if (row.active) map.set(row.model_ref, row);
    return map;
  }, [prices]);
  const grantOptions = catalog.map((item) => ({
    value: item.ref,
    disabled: !item.priced,
    label: item.priced
      ? item.ref
      : `${item.ref} (${t("promos.pricingUnpriced")})`,
  }));
  const scheduleFields = (
    <>
      <Form.Item
        name="starts_at"
        label={t("promos.startsAt", { zone: timeZone })}
      >
        <Input type="datetime-local" step={1} />
      </Form.Item>
      <Form.Item
        name="ends_at"
        label={t("promos.endsAt", { zone: timeZone })}
        dependencies={["starts_at"]}
        rules={[
          ({ getFieldValue }) => ({
            validator: (_, end?: string) => {
              const start = getFieldValue("starts_at") as string | undefined;
              return !start ||
                !end ||
                dayjs.tz(start, timeZone).isBefore(dayjs.tz(end, timeZone))
                ? Promise.resolve()
                : Promise.reject(new Error(t("promos.invalidWindow")));
            },
          }),
        ]}
      >
        <Input type="datetime-local" step={1} />
      </Form.Item>
    </>
  );
  const schedulePayload = (values: {
    starts_at?: string;
    ends_at?: string;
  }) => ({
    starts_at: values.starts_at
      ? dayjs.tz(values.starts_at, timeZone).unix()
      : null,
    ends_at: values.ends_at ? dayjs.tz(values.ends_at, timeZone).unix() : null,
  });

  const statusOptions = [
    { value: "draft", label: t("promos.statusDraft") },
    { value: "active", label: t("promos.statusActive") },
    { value: "paused", label: t("promos.statusPaused") },
    { value: "ended", label: t("promos.statusEnded") },
  ];

  const patchCampaign = async (id: number, body: Record<string, unknown>) => {
    await request(`/admin/promos/campaigns/${id}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    });
    message.success(t("promos.updated"));
    setVoucherTick((value) => value + 1);
    await reload();
  };

  const confirmStatus = (
    campaign: Campaign,
    status: "active" | "paused" | "ended",
  ) => {
    const title =
      status === "ended"
        ? t("promos.endTitle")
        : status === "paused"
        ? t("promos.pauseTitle")
        : t("promos.resumeTitle");
    const content =
      status === "ended"
        ? t("promos.endConfirm", { name: campaign.name })
        : status === "paused"
        ? t("promos.pauseConfirm", { name: campaign.name })
        : t("promos.resumeConfirm", { name: campaign.name });
    const okText =
      status === "ended"
        ? t("promos.end")
        : status === "paused"
        ? t("promos.pause")
        : t("promos.resume");
    Modal.confirm({
      title,
      content,
      okText,
      cancelText: t("common.cancel"),
      okButtonProps: status === "ended" ? { danger: true } : undefined,
      onOk: async () => {
        try {
          await patchCampaign(campaign.id, { status });
        } catch (exc) {
          fail(exc, t("promos.updateFailed"));
          throw exc;
        }
      },
    });
  };

  const statusLabel = (status: string) => {
    if (status === "active") return t("promos.statusActive");
    if (status === "paused") return t("promos.statusPaused");
    if (status === "ended") return t("promos.statusEnded");
    if (status === "draft") return t("promos.statusDraft");
    return status;
  };

  const voucherLabel = (status: string) => {
    if (status === "unclaimed") return t("promos.voucherUnclaimed");
    if (status === "claimed") return t("promos.voucherClaimed");
    if (status === "redeemed") return t("promos.voucherRedeemed");
    if (status === "expired") return t("promos.voucherExpired");
    if (status === "revoked") return t("promos.voucherRevoked");
    return status;
  };

  const voucherColor = (status: string) => {
    if (status === "unclaimed") return "processing";
    if (status === "claimed" || status === "redeemed") return "success";
    if (status === "expired" || status === "revoked") return "error";
    return "default";
  };

  const kindLabel = (kind: string) => {
    if (kind === "redeem") return t("credits.kindRedeem");
    if (kind === "consume") return t("credits.kindConsume");
    if (kind === "adjust") return t("credits.kindAdjust");
    if (kind === "expire") return t("credits.kindExpire");
    return kind;
  };

  async function runLookup(raw: string) {
    const sequence = ++lookupSequence.current;
    const q = raw.trim();
    setLoadError("");
    setLookup(null);
    if (!q) {
      setLookupHint(t("promos.lookupRequired"));
      return;
    }
    setLookupHint("");
    try {
      const hit = await request<LookupHit>(
        `/admin/promos/vouchers/lookup?q=${encodeURIComponent(q)}`,
      );
      if (sequence !== lookupSequence.current) return;
      setLookup(hit);
      setSelected(hit.campaign_id);
      setLoadError("");
    } catch (exc: unknown) {
      if (sequence === lookupSequence.current)
        fail(exc, t("promos.lookupFailed"));
    }
  }

  function confirmAdjust(values: {
    account: string;
    delta_cny: string | number;
    reason: string;
    valid_days?: number;
    campaign_id?: number;
  }) {
    const account = values.account.trim();
    const amount = String(values.delta_cny).trim();
    const errorKey = adjustAmountError(amount);
    if (errorKey) {
      setAdjustError(t(errorKey));
      return;
    }
    const delta = Number(amount);
    if (
      delta > 0 &&
      !(Number.isInteger(values.valid_days) && (values.valid_days ?? 0) >= 1)
    ) {
      setAdjustError(t("promos.adjustDaysInvalid"));
      return;
    }
    setLoadError("");
    setAdjustError("");
    Modal.confirm({
      title: t("promos.adjustConfirmTitle"),
      content: [
        t("promos.adjustConfirm", { account, amount, reason: values.reason }),
        delta > 0 &&
          values.campaign_id &&
          campaigns.find((row) => row.id === values.campaign_id)?.name,
      ]
        .filter(Boolean)
        .join(" · "),
      okText: t("common.confirm"),
      cancelText: t("common.cancel"),
      onOk: async () => {
        try {
          await request("/admin/credits/adjust", {
            method: "POST",
            body: JSON.stringify({
              ...adjustTarget(account),
              delta_cny: amount,
              reason: values.reason,
              valid_days: values.valid_days ?? 365,
              campaign_id: delta > 0 ? values.campaign_id : undefined,
            }),
          });
        } catch (exc: unknown) {
          setAdjustError(
            parseApiError(exc)?.details?.reason === "campaign_id_required"
              ? t("promos.pickCampaign")
              : apiErrorMessage(exc, t("promos.adjustFailed"), t),
          );
          return;
        }
        setAdjustOpen(false);
        message.success(t("promos.adjustOk"));
        if (activeTab === "reconcile") setOverviewTick((value) => value + 1);
      },
    });
  }

  async function exportFile(format: "csv" | "zip" | "xlsx") {
    if (format !== "xlsx" && selected == null) return;
    setLoadError("");
    setBusy(true);
    try {
      if (format === "xlsx") {
        const slug =
          selected == null
            ? null
            : campaigns.find((row) => row.id === selected)?.slug ?? null;
        const query =
          selected == null
            ? rangeQuery.replace(/^&/, "?")
            : `?campaign_id=${selected}${rangeQuery}`;
        await download(
          `/admin/promos/reconciliation/export.xlsx${
            query === "?" ? "" : query
          }`,
          reconciliationFilename(slug, timeZone),
        );
      } else {
        await download(
          `/admin/promos/campaigns/${selected}/vouchers/export?format=${format}`,
          format === "csv" ? "vouchers.csv" : "vouchers.zip",
        );
      }
      message.success(t("common.savedToDownloads"));
    } catch (exc: unknown) {
      fail(exc, t("promos.downloadFailed"));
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

  const voucherActions = (
    row: Pick<Voucher, "id" | "voucher_code" | "status">,
  ) => (
    <Space>
      <Button
        type="link"
        onClick={() =>
          void download(
            `/admin/promos/vouchers/${row.id}/qr.png`,
            `voucher-${row.id}.png`,
          ).catch((exc: unknown) => fail(exc, t("promos.downloadFailed")))
        }
      >
        {t("promos.downloadQr")}
      </Button>
      {(row.status === "unclaimed" || row.status === "claimed") && (
        <Button
          type="link"
          danger
          onClick={() => {
            setRevokeTarget(row);
            setRevokeOpen(true);
          }}
        >
          {t("promos.revoke")}
        </Button>
      )}
    </Space>
  );

  const campaignsPanel = (
    <div className={styles.stack}>
      <TabPanelHeader
        icon={<Ticket size={22} />}
        title={t("promos.tabs.campaigns")}
        description={t("promos.campaignsHint")}
        actions={
          <Space>
            {isAdmin && (
              <Button
                onClick={() => {
                  setAdjustError("");
                  setLoadError("");
                  setAdjustOpen(true);
                }}
              >
                {t("promos.adjust")}
              </Button>
            )}
            <Button type="primary" onClick={() => setCreateOpen(true)}>
              {t("promos.create")}
            </Button>
          </Space>
        }
      />
      <div className={styles.toolbar}>
        <Input.Search
          allowClear
          placeholder={t("promos.lookupPlaceholder")}
          enterButton={t("promos.lookup")}
          onSearch={(value) => void runLookup(value)}
          style={{ maxWidth: 420 }}
        />
        {lookupHint ? (
          <Typography.Text type="danger">{lookupHint}</Typography.Text>
        ) : null}
      </div>
      {lookup ? (
        <div className={styles.lookup}>
          <Typography.Text strong>{lookup.voucher_code}</Typography.Text>
          <Typography.Paragraph type="secondary" style={{ marginBottom: 8 }}>
            {t("promos.lookupCampaign")}: {lookup.campaign_name} (
            {lookup.campaign_slug})
          </Typography.Paragraph>
          <Space wrap>
            <Tag color={voucherColor(lookup.status)}>
              {voucherLabel(lookup.status)}
            </Tag>
            <span>
              {t("promos.lookupPhone")}:{" "}
              {lookup.claimed_phone_masked || t("promos.lookupNone")}
            </span>
            <span>
              {t("promos.lookupClaimedAt")}:{" "}
              {lookup.claimed_at
                ? formatServerDateTime(lookup.claimed_at, timeZone)
                : t("promos.lookupNone")}
            </span>
            <span>
              {t("promos.lookupRedeemedAt")}:{" "}
              {lookup.redeemed_at
                ? formatServerDateTime(lookup.redeemed_at, timeZone)
                : t("promos.lookupNone")}
            </span>
            {voucherActions(lookup)}
            {lookup.status === "revoked" &&
              campaigns.some(
                (c) => c.id === lookup.campaign_id && c.status !== "ended",
              ) && (
                <Button
                  onClick={() => {
                    setSelected(lookup.campaign_id);
                    setBatchMode("replacement");
                  }}
                >
                  {t("promos.replaceVoucher")}
                </Button>
              )}
          </Space>
        </div>
      ) : null}
      {loadError && activeTab === "campaigns" ? (
        <Alert type="error" showIcon message={loadError} />
      ) : null}
      <Table
        rowKey="id"
        dataSource={campaigns}
        pagination={false}
        locale={{ emptyText: <Empty description={t("promos.empty")} /> }}
        rowSelection={{
          type: "radio",
          selectedRowKeys: selected == null ? [] : [selected],
          onChange: (keys) => setSelected(Number(keys[0])),
        }}
        columns={[
          { title: t("promos.colSlug"), dataIndex: "slug" },
          { title: t("promos.colName"), dataIndex: "name" },
          {
            title: t("promos.colStatus"),
            dataIndex: "status",
            render: (status: string) => (
              <Tag color={statusColor(status)}>{statusLabel(status)}</Tag>
            ),
          },
          { title: t("promos.colAmount"), dataIndex: "amount_cny" },
          {
            title: t("promos.colConsumed"),
            dataIndex: "consumed_cny",
            render: (value: string | undefined) => value || "0.00",
          },
          {
            title: t("promos.colIssued"),
            render: (_value, row: Campaign) =>
              Object.values(row.counts ?? {}).reduce(
                (sum, count) => sum + count,
                0,
              ),
          },
        ]}
      />
      {selectedCampaign ? (
        <div className={styles.toolbar}>
          <Typography.Text type="secondary">
            {t("promos.selectedHint", { name: selectedCampaign.name })}
          </Typography.Text>
          <div className={styles.actions}>
            <Button onClick={() => setEditTarget(selectedCampaign)}>
              {t("promos.edit")}
            </Button>
            {selectedCampaign.status === "active" ? (
              <Button onClick={() => confirmStatus(selectedCampaign, "paused")}>
                {t("promos.pause")}
              </Button>
            ) : selectedCampaign.status === "ended" ? null : (
              <Button onClick={() => confirmStatus(selectedCampaign, "active")}>
                {t("promos.resume")}
              </Button>
            )}
            {selectedCampaign.status !== "ended" ? (
              <Button
                danger
                onClick={() => confirmStatus(selectedCampaign, "ended")}
              >
                {t("promos.end")}
              </Button>
            ) : null}
            <Button
              disabled={selectedCampaign.status === "ended"}
              onClick={() => {
                setLoadError("");
                setBatchMode("batch");
              }}
            >
              {t("promos.batch")}
            </Button>
            <Button
              icon={<Download size={14} />}
              loading={busy}
              onClick={() => void exportFile("csv")}
            >
              {t("promos.exportCsv")}
            </Button>
            <Button
              icon={<Download size={14} />}
              loading={busy}
              onClick={() => void exportFile("zip")}
            >
              {t("promos.exportZip")}
            </Button>
            <Button
              icon={<Download size={14} />}
              loading={busy}
              onClick={() => void exportFile("xlsx")}
            >
              {t("promos.exportExcel")}
            </Button>
          </div>
        </div>
      ) : null}
      {selectedCampaign ? (
        <Table
          rowKey="id"
          dataSource={vouchers}
          pagination={{
            current: voucherPage,
            pageSize: VOUCHERS_PER_PAGE,
            total: voucherTotal,
            onChange: setVoucherPage,
            showSizeChanger: false,
            showQuickJumper: true,
            hideOnSinglePage: true,
          }}
          locale={{
            emptyText: <Empty description={t("promos.vouchersEmpty")} />,
          }}
          columns={[
            { title: t("promos.colCode"), dataIndex: "voucher_code" },
            { title: t("promos.batchNo"), dataIndex: "batch_no" },
            {
              title: t("promos.colStatus"),
              dataIndex: "status",
              render: (status: string) => (
                <Tag color={voucherColor(status)}>{voucherLabel(status)}</Tag>
              ),
            },
            {
              title: t("promos.colUser"),
              render: userLabel,
            },
            {
              title: t("common.actions"),
              render: (_value, row: Voucher) => voucherActions(row),
            },
          ]}
        />
      ) : null}
    </div>
  );

  const reconcilePanel = (
    <div className={styles.stack}>
      <TabPanelHeader
        icon={<Scale size={22} />}
        title={t("promos.tabs.reconcile")}
        description={t("promos.conservationHint")}
      />
      {loadError && <Alert type="error" showIcon message={loadError} />}
      <div className={styles.filters}>
        <Select
          style={{ minWidth: 220 }}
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
          value={range}
          onChange={(value) => {
            if (value && value[0] && value[1]) setRange([value[0], value[1]]);
            else setRange(null);
          }}
        />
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
          onClick={() => void exportFile("xlsx")}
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
              {issue.status !== "settled" && (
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
            render: (kind: string) => <Tag>{kindLabel(kind)}</Tag>,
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

  const pricingPanel = (
    <div className={styles.stack}>
      <TabPanelHeader
        icon={<Coins size={22} />}
        title={t("promos.tabs.pricing")}
        description={t("promos.pricingHint")}
      />
      <Table
        rowKey="ref"
        dataSource={catalog}
        rowClassName={(row) => (row.priced ? "" : styles.unpriced)}
        pagination={{ pageSize: 20, hideOnSinglePage: true }}
        locale={{ emptyText: <Empty description={t("promos.pricingEmpty")} /> }}
        columns={[
          { title: t("promos.pricingRef"), dataIndex: "ref" },
          {
            title: t("promos.colName"),
            render: (_value, row: CatalogItem) =>
              [row.provider_name, row.model].filter(Boolean).join(" · ") || "—",
          },
          {
            title: t("promos.pricingColInput"),
            render: (_value, row: CatalogItem) =>
              priceByRef.get(row.ref)?.input_cny_per_1m || "—",
          },
          {
            title: t("promos.pricingColCacheRead"),
            render: (_value, row: CatalogItem) =>
              priceByRef.get(row.ref)?.cache_read_cny_per_1m || "—",
          },
          {
            title: t("promos.pricingColCacheWrite"),
            render: (_value, row: CatalogItem) =>
              priceByRef.get(row.ref)?.cache_write_cny_per_1m || "—",
          },
          {
            title: t("promos.pricingColOutput"),
            render: (_value, row: CatalogItem) =>
              priceByRef.get(row.ref)?.output_cny_per_1m || "—",
          },
          {
            title: t("promos.colStatus"),
            dataIndex: "priced",
            render: (priced: boolean | undefined) =>
              priced ? (
                <Tag color="success">{t("promos.pricingPriced")}</Tag>
              ) : (
                <Tag color="warning">{t("promos.pricingUnpriced")}</Tag>
              ),
          },
          {
            title: t("common.actions"),
            render: (_value, row: CatalogItem) => (
              <Button
                type="link"
                onClick={() => {
                  setPriceTarget(row);
                  setPriceOpen(true);
                }}
              >
                {t("promos.pricingEdit")}
              </Button>
            ),
          },
        ]}
      />
    </div>
  );

  const smsPanel = (
    <div className={styles.stack}>
      <TabPanelHeader
        icon={<MessageSquare size={22} />}
        title={t("promos.tabs.sms")}
        description={t("promos.smsProviderHint")}
      />
      {sms == null ? (
        <Empty description={t("promos.smsLoading")} />
      ) : (
        <Form
          key={sms.provider}
          form={smsForm}
          layout="vertical"
          initialValues={{
            provider:
              sms.provider === "mock" || sms.provider === "tencent"
                ? sms.provider
                : undefined,
            sdk_app_id: sms.sdk_app_id ?? "",
            sign_name: sms.sign_name ?? "",
            template_id: sms.template_id ?? "",
            region: sms.region || "ap-guangzhou",
            verification: sms.verification,
          }}
          onFinish={(values: SmsFormValues) => {
            const body = {
              ...values,
              secret_id: values.secret_id || null,
              secret_key: values.secret_key || null,
            };
            void request<SmsConfig>("/admin/sms-config", {
              method: "PUT",
              body: JSON.stringify(body),
            })
              .then((saved) => {
                setSms(saved);
                smsForm.resetFields(["secret_id", "secret_key"]);
                message.success(t("promos.smsSaved"));
              })
              .catch((exc: unknown) => fail(exc, t("common.saveFailed")));
          }}
        >
          <Typography.Title level={5}>
            {t("promos.smsGroupDelivery")}
          </Typography.Title>
          <Form.Item name="provider" label={t("promos.smsProvider")}>
            <Select
              options={[
                { value: "tencent", label: "Tencent Cloud SMS" },
                { value: "mock", label: "Mock" },
              ]}
            />
          </Form.Item>
          <Form.Item name="sdk_app_id" label={t("promos.smsAppId")}>
            <Input />
          </Form.Item>
          <Form.Item name="sign_name" label={t("promos.smsSign")}>
            <Input />
          </Form.Item>
          <Form.Item name="template_id" label={t("promos.smsTemplate")}>
            <Input />
          </Form.Item>
          <Form.Item
            name={["verification", "template_parameters"]}
            label={t("promos.smsTemplateParameters")}
            rules={[{ required: true }]}
          >
            <Select
              options={[
                { value: "code", label: t("promos.smsCodeOnly") },
                {
                  value: "code_and_minutes",
                  label: t("promos.smsCodeAndMinutes"),
                },
              ]}
            />
          </Form.Item>
          <Form.Item name="region" label={t("promos.smsRegion")}>
            <Input />
          </Form.Item>
          <Typography.Title level={5}>
            {t("promos.smsGroupSecrets")}
          </Typography.Title>
          <p className={styles.secretNote}>{t("promos.smsHint")}</p>
          <Form.Item name="secret_id" label={t("promos.smsSecretId")}>
            <Input.Password
              autoComplete="new-password"
              placeholder={sms?.secret_id_set ? t("promos.smsSecretKept") : ""}
            />
          </Form.Item>
          {sms?.secret_id_set ? (
            <p className={styles.secretNote}>{t("promos.smsSecretKept")}</p>
          ) : null}
          <Form.Item name="secret_key" label={t("promos.smsSecretKey")}>
            <Input.Password
              autoComplete="new-password"
              placeholder={sms?.secret_key_set ? t("promos.smsSecretKept") : ""}
            />
          </Form.Item>
          {sms?.secret_key_set ? (
            <p className={styles.secretNote}>{t("promos.smsSecretKept")}</p>
          ) : null}
          <Typography.Title level={5}>
            {t("promos.smsVerificationLimits")}
          </Typography.Title>
          {smsLimitFields.map(([name, label]) => (
            <Form.Item
              key={name}
              name={["verification", name]}
              label={t(label)}
              rules={[
                { required: true, type: "integer", min: 1, max: 2147483647 },
              ]}
            >
              <InputNumber min={1} max={2147483647} precision={0} />
            </Form.Item>
          ))}
          <Button htmlType="submit" type="primary">
            {t("promos.smsSave")}
          </Button>
        </Form>
      )}
      <Form
        layout="vertical"
        onFinish={(values: { phone: string }) => {
          setTestResult("");
          void request("/admin/sms-config/test", {
            method: "POST",
            body: JSON.stringify({ phone: values.phone }),
          })
            .then(() => {
              setTestResult(t("promos.smsTestOk"));
              message.success(t("promos.smsTestOk"));
            })
            .catch((exc: unknown) => {
              const providerCode = parseApiError(exc)?.details?.provider_code;
              const text = [
                apiErrorMessage(exc, t("promos.smsTestFailed"), t),
                typeof providerCode === "string" && providerCode,
              ]
                .filter(Boolean)
                .join(" · ");
              setTestResult(text);
              message.error(text);
            });
        }}
      >
        <Typography.Title level={5}>
          {t("promos.smsGroupTest")}
        </Typography.Title>
        <Form.Item
          name="phone"
          label={t("promos.smsTestPhone")}
          rules={[{ required: true, message: t("promos.smsTestPhone") }]}
        >
          <Input inputMode="tel" />
        </Form.Item>
        <Button htmlType="submit">{t("promos.smsTest")}</Button>
        {testResult ? (
          <Alert
            style={{ marginTop: 12 }}
            type="info"
            showIcon
            message={testResult}
          />
        ) : null}
      </Form>
    </div>
  );

  const body =
    activeTab === "reconcile"
      ? reconcilePanel
      : activeTab === "pricing"
      ? pricingPanel
      : activeTab === "sms"
      ? smsPanel
      : campaignsPanel;

  const existingPrice = priceTarget
    ? priceByRef.get(priceTarget.ref)
    : undefined;

  return (
    <PageShell.Tabbed
      title={t("pageShell.adminPromos.title")}
      subtitle={t("pageShell.adminPromos.subtitle")}
      tabBar={
        <TabBar
          tabs={isAdmin ? TABS : TABS.filter((tab) => tab.key === "campaigns")}
          activeKey={activeTab}
          onChange={selectTab}
        />
      }
    >
      {body}
      <Modal
        title={t("promos.adjustTitle")}
        open={adjustOpen}
        onCancel={() => {
          setAdjustError("");
          setAdjustOpen(false);
        }}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          initialValues={{
            valid_days: 365,
          }}
          onFinish={(values: {
            account: string;
            delta_cny: string | number;
            reason: string;
            valid_days?: number;
          }) => confirmAdjust(values)}
        >
          {adjustError ? (
            <Alert
              type="error"
              showIcon
              message={adjustError}
              style={{ marginBottom: 16 }}
            />
          ) : null}
          <Form.Item
            name="account"
            label={t("promos.adjustAccount")}
            rules={[{ required: true }]}
          >
            <Input placeholder={t("promos.adjustAccountHint")} />
          </Form.Item>
          <Form.Item
            name="delta_cny"
            label={t("promos.adjustAmount")}
            rules={[
              {
                validator: (_, value: string | number | null) => {
                  const errorKey = adjustAmountError(value);
                  return errorKey
                    ? Promise.reject(new Error(t(errorKey)))
                    : Promise.resolve();
                },
              },
            ]}
          >
            <Input inputMode="decimal" />
          </Form.Item>
          <Form.Item
            name="valid_days"
            label={t("promos.adjustDays")}
            dependencies={["delta_cny"]}
            rules={[
              ({ getFieldValue }) => ({
                validator: (_, value: number | null) => {
                  const amount = Number(getFieldValue("delta_cny"));
                  if (!(amount > 0)) return Promise.resolve();
                  if (
                    typeof value === "number" &&
                    Number.isInteger(value) &&
                    value >= 1
                  ) {
                    return Promise.resolve();
                  }
                  return Promise.reject(
                    new Error(t("promos.adjustDaysInvalid")),
                  );
                },
              }),
            ]}
          >
            <InputNumber min={1} precision={0} style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item
            noStyle
            shouldUpdate={(a, b) => a.delta_cny !== b.delta_cny}
          >
            {({ getFieldValue }) =>
              Number(getFieldValue("delta_cny")) > 0 && (
                <Form.Item
                  name="campaign_id"
                  label={t("promos.adjustCampaign")}
                >
                  <Select
                    allowClear
                    placeholder={t("promos.inferCampaign")}
                    options={campaigns.map((campaign) => ({
                      value: campaign.id,
                      label: campaign.name,
                    }))}
                  />
                </Form.Item>
              )
            }
          </Form.Item>
          <Form.Item
            name="reason"
            label={t("promos.adjustReason")}
            rules={[{ required: true }]}
          >
            <Input.TextArea rows={3} maxLength={500} />
          </Form.Item>
          <Space>
            <Button onClick={() => setAdjustOpen(false)}>
              {t("common.cancel")}
            </Button>
            <Button htmlType="submit" type="primary">
              {t("promos.adjust")}
            </Button>
          </Space>
        </Form>
      </Modal>
      <Modal
        title={t("promos.createTitle")}
        open={createOpen}
        onCancel={() => setCreateOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          initialValues={{
            amount_cny: "1000.00",
            valid_days: 365,
            auto_redeem_on_claim: true,
            status: "active",
            max_claims_per_user: 1,
            grant_model_refs: [],
            grant_role_id: "external_event_user",
          }}
          onFinish={(
            values: Record<string, unknown> & {
              starts_at?: string;
              ends_at?: string;
            },
          ) => {
            void request<Campaign>("/admin/promos/campaigns", {
              method: "POST",
              body: JSON.stringify({ ...values, ...schedulePayload(values) }),
            })
              .then(async (created) => {
                setSelected(created.id);
                setCreateOpen(false);
                message.success(t("promos.created"));
                await reload();
              })
              .catch((exc: unknown) => fail(exc, t("promos.createFailed")));
          }}
        >
          <Form.Item
            name="slug"
            label={t("promos.slug")}
            rules={[{ required: true }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="name"
            label={t("promos.name")}
            rules={[{ required: true }]}
          >
            <Input />
          </Form.Item>
          <Form.Item name="subtitle" label={t("promos.subtitle")}>
            <Input />
          </Form.Item>
          <Form.Item name="amount_cny" label={t("promos.amount")}>
            <Input />
          </Form.Item>
          <Form.Item name="valid_days" label={t("promos.validDays")}>
            <InputNumber min={1} style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item
            name="max_claims_per_user"
            label={t("promos.maxClaims")}
            rules={[{ required: true }]}
          >
            <InputNumber min={1} style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item
            name="grant_role_id"
            label={t("promos.claimRole")}
            extra={t("promos.claimRoleHint")}
            rules={[{ required: true }]}
          >
            <Select options={roles} />
          </Form.Item>
          <Form.Item name="grant_model_refs" label={t("promos.grantModels")}>
            <Select mode="multiple" options={grantOptions} />
          </Form.Item>
          <Form.Item name="status" label={t("promos.status")}>
            <Select options={statusOptions} />
          </Form.Item>
          {scheduleFields}
          <Form.Item
            name="auto_redeem_on_claim"
            label={t("promos.autoRedeem")}
            valuePropName="checked"
          >
            <Switch />
          </Form.Item>
          <Space>
            <Button onClick={() => setCreateOpen(false)}>
              {t("common.cancel")}
            </Button>
            <Button htmlType="submit" type="primary">
              {t("promos.create")}
            </Button>
          </Space>
        </Form>
      </Modal>
      <Modal
        title={t("promos.editTitle")}
        open={editTarget != null}
        onCancel={() => setEditTarget(null)}
        footer={null}
        destroyOnClose
      >
        {editTarget ? (
          <Form
            layout="vertical"
            initialValues={{
              name: editTarget.name,
              subtitle: editTarget.subtitle ?? "",
              starts_at:
                editTarget.starts_at == null
                  ? ""
                  : dayjs
                      .unix(editTarget.starts_at)
                      .tz(timeZone)
                      .format(WALL_TIME),
              ends_at:
                editTarget.ends_at == null
                  ? ""
                  : dayjs
                      .unix(editTarget.ends_at)
                      .tz(timeZone)
                      .format(WALL_TIME),
              auto_redeem_on_claim: editTarget.auto_redeem_on_claim,
              status: editTarget.status,
              grant_role_id: editTarget.grant_role_id || "external_event_user",
              grant_model_refs: editTarget.grant_model_refs ?? [],
              max_claims_per_user: editTarget.max_claims_per_user ?? 1,
            }}
            onFinish={(values: {
              name: string;
              subtitle?: string;
              status: string;
              grant_role_id: string;
              grant_model_refs?: string[];
              max_claims_per_user: number;
              starts_at?: string;
              ends_at?: string;
              auto_redeem_on_claim: boolean;
            }) => {
              const id = editTarget.id;
              void patchCampaign(id, {
                name: values.name,
                subtitle: values.subtitle ?? "",
                status: values.status,
                grant_role_id: values.grant_role_id,
                grant_model_refs: values.grant_model_refs ?? [],
                max_claims_per_user: values.max_claims_per_user,
                ...schedulePayload(values),
                auto_redeem_on_claim: values.auto_redeem_on_claim,
              })
                .then(() => setEditTarget(null))
                .catch((exc: unknown) => fail(exc, t("promos.updateFailed")));
            }}
          >
            <Form.Item
              name="name"
              label={t("promos.name")}
              rules={[{ required: true }]}
            >
              <Input />
            </Form.Item>
            <Form.Item name="subtitle" label={t("promos.subtitle")}>
              <Input />
            </Form.Item>
            <Form.Item name="status" label={t("promos.status")}>
              <Select
                disabled={editTarget.status === "ended"}
                options={statusOptions}
              />
            </Form.Item>
            {scheduleFields}
            <Form.Item
              name="auto_redeem_on_claim"
              label={t("promos.autoRedeem")}
              valuePropName="checked"
            >
              <Switch />
            </Form.Item>
            <Form.Item
              name="max_claims_per_user"
              label={t("promos.maxClaims")}
              rules={[{ required: true }]}
            >
              <InputNumber min={1} style={{ width: "100%" }} />
            </Form.Item>
            <Form.Item
              name="grant_role_id"
              label={t("promos.claimRole")}
              extra={t("promos.claimRoleHint")}
              rules={[{ required: true }]}
            >
              <Select options={roles} />
            </Form.Item>
            <Form.Item name="grant_model_refs" label={t("promos.grantModels")}>
              <Select
                mode="multiple"
                options={grantOptions.filter(
                  (option) =>
                    !option.disabled ||
                    !editTarget.grant_model_refs?.includes(option.value),
                )}
              />
            </Form.Item>
            <Space>
              <Button onClick={() => setEditTarget(null)}>
                {t("common.cancel")}
              </Button>
              <Button htmlType="submit" type="primary">
                {t("promos.edit")}
              </Button>
            </Space>
          </Form>
        ) : null}
      </Modal>
      <Modal
        title={t(
          batchMode === "replacement"
            ? "promos.replaceVoucher"
            : "promos.batchTitle",
        )}
        open={batchMode !== null}
        onCancel={() => setBatchMode(null)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          initialValues={{
            count: batchMode === "replacement" ? 1 : 10,
            batch_no: "BATCH-A",
            code_prefix: "",
          }}
          onFinish={(values: {
            count: number;
            batch_no: string;
            code_prefix: string;
          }) => {
            if (selected == null || busy) return;
            setBusy(true);
            void request<{ voucher_codes: string[] }>(
              `/admin/promos/campaigns/${selected}/vouchers/batch`,
              {
                method: "POST",
                body: JSON.stringify(values),
              },
            )
              .then(async (batch) => {
                setBatchMode(null);
                setVoucherPage(1);
                setVoucherTick((value) => value + 1);
                message.success(t("promos.batchOk", { count: values.count }));
                if (batchMode === "replacement")
                  await runLookup(batch.voucher_codes[0]);
                await reload();
              })
              .catch((exc: unknown) => fail(exc, t("promos.loadFailed")))
              .finally(() => setBusy(false));
          }}
        >
          <Form.Item
            name="count"
            label={t("promos.batchCount")}
            rules={[{ required: true }]}
          >
            <InputNumber
              min={1}
              max={5000}
              disabled={batchMode === "replacement"}
              style={{ width: "100%" }}
            />
          </Form.Item>
          <Form.Item
            name="batch_no"
            label={t("promos.batchNo")}
            rules={[{ required: true }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="code_prefix"
            label={t("promos.batchPrefix")}
            rules={[{ required: true, message: t("promos.batchPrefix") }]}
          >
            <Input placeholder={t("promos.batchPrefixHint")} />
          </Form.Item>
          <Space>
            <Button onClick={() => setBatchMode(null)}>
              {t("common.cancel")}
            </Button>
            <Button htmlType="submit" type="primary" loading={busy}>
              {t(
                batchMode === "replacement"
                  ? "promos.replaceVoucher"
                  : "promos.batch",
              )}
            </Button>
          </Space>
        </Form>
      </Modal>
      <Modal
        title={t("promos.revokeTitle")}
        open={revokeOpen}
        onCancel={() => setRevokeOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Alert
          type="warning"
          showIcon
          message={t("promos.revokeConfirm", {
            code: revokeTarget?.voucher_code ?? "",
          })}
          style={{ marginBottom: 16 }}
        />
        <Form
          layout="vertical"
          onFinish={(values: { note?: string }) => {
            if (revokeTarget == null) return;
            void request(`/admin/promos/vouchers/${revokeTarget.id}/revoke`, {
              method: "POST",
              body: JSON.stringify({
                note: values.note || "operator revoke",
              }),
            })
              .then(async () => {
                setRevokeOpen(false);
                setLookup((hit) =>
                  hit?.id === revokeTarget.id
                    ? { ...hit, status: "revoked" }
                    : hit,
                );
                setRevokeTarget(null);
                setVoucherTick((value) => value + 1);
                message.success(t("promos.revokeOk"));
                await reload();
              })
              .catch((exc: unknown) => fail(exc, t("promos.loadFailed")));
          }}
        >
          <Form.Item name="note" label={t("promos.revokeNote")}>
            <Input.TextArea rows={3} />
          </Form.Item>
          <Space>
            <Button onClick={() => setRevokeOpen(false)}>
              {t("common.cancel")}
            </Button>
            <Button htmlType="submit" danger type="primary">
              {t("promos.revoke")}
            </Button>
          </Space>
        </Form>
      </Modal>
      <Modal
        title={t("promos.pricingEdit")}
        open={priceOpen}
        onCancel={() => setPriceOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          initialValues={{
            model_ref: priceTarget?.ref ?? "",
            input_cny_per_1m: existingPrice?.input_cny_per_1m ?? "",
            output_cny_per_1m: existingPrice?.output_cny_per_1m ?? "",
            cache_read_cny_per_1m: existingPrice?.cache_read_cny_per_1m ?? "0",
            cache_write_cny_per_1m:
              existingPrice?.cache_write_cny_per_1m ?? "0",
          }}
          onFinish={(values: {
            model_ref: string;
            input_cny_per_1m: string;
            output_cny_per_1m: string;
            cache_read_cny_per_1m: string;
            cache_write_cny_per_1m: string;
          }) => {
            void request("/admin/pricing", {
              method: "PUT",
              body: JSON.stringify(values),
            })
              .then(async () => {
                setPriceOpen(false);
                message.success(t("common.saveSuccess"));
                await loadPricing();
              })
              .catch((exc: unknown) => fail(exc, t("common.saveFailed")));
          }}
        >
          <Form.Item
            name="model_ref"
            label={t("promos.pricingRef")}
            rules={[{ required: true }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="input_cny_per_1m"
            label={t("promos.pricingInput")}
            rules={[{ required: true }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="output_cny_per_1m"
            label={t("promos.pricingOutput")}
            rules={[{ required: true }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="cache_read_cny_per_1m"
            label={t("promos.pricingCacheRead")}
            rules={[{ required: true }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="cache_write_cny_per_1m"
            label={t("promos.pricingCacheWrite")}
            rules={[{ required: true }]}
          >
            <Input />
          </Form.Item>
          <Space>
            <Button onClick={() => setPriceOpen(false)}>
              {t("common.cancel")}
            </Button>
            <Button htmlType="submit" type="primary">
              {t("promos.pricingSave")}
            </Button>
          </Space>
        </Form>
      </Modal>
    </PageShell.Tabbed>
  );
}
