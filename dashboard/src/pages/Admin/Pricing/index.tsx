import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  Button,
  Drawer,
  Form,
  Input,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import {
  Coins,
  History,
  Pencil,
  Puzzle,
  RefreshCw,
  Search,
} from "lucide-react";
import dayjs from "dayjs";
import utc from "dayjs/plugin/utc";
import timezone from "dayjs/plugin/timezone";
import { request } from "../../../api/request";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { useIsMobile } from "../../../hooks/useIsMobile";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import { userCan } from "../../../utils/permissions";
import PageShell from "../../../layouts/PageShell";
import TabBar from "../../../components/TabLabel/TabBar";
import { formatServerDateTime } from "../../../utils/formatMessageTime";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";
import styles from "./index.module.less";

dayjs.extend(utc);
dayjs.extend(timezone);

const tiers = ["input", "cache_read", "cache_write", "output"];
const plugins = ["image", "video", "web_search", "asr", "tts"];
const tabs = [
  { key: "models", labelKey: "pricingAdmin.models", icon: Coins },
  { key: "plugins", labelKey: "pricingAdmin.plugins", icon: Puzzle },
];
type CatalogItem = {
  ref: string;
  name?: string;
  provider_name?: string;
  model?: string;
};
type Version = {
  model_ref: string;
  id: number;
  enabled: boolean;
  active: boolean;
  effective_from: number;
  effective_to: number | null;
  locked_at?: number;
  version_note?: string;
  currency_note?: string;
  hold_cap_cny?: string;
} & Record<string, unknown>;
type Pricing = { items: Version[]; catalog: CatalogItem[] };
type Entry = CatalogItem & {
  current?: Version;
  versions: Version[];
  state: string;
};
type Fields = Record<string, string | undefined> & { enabled?: boolean };
const rateKey = (tier: string, cost = false) =>
  (cost ? "cost_" : "") +
  tier +
  (tier === "unit_price" ? "_cny" : "_cny_per_1m");

function catalogRows(data: Pricing, plugin: boolean): Entry[] {
  const refs = new Map<string, CatalogItem>();
  if (plugin)
    for (const name of plugins)
      refs.set("plugin:" + name, { ref: "plugin:" + name });
  else for (const item of data.catalog) refs.set(item.ref, item);
  const versions = new Map<string, Version[]>();
  for (const row of data.items) {
    if (
      row.model_ref.startsWith("plugin:") !== plugin ||
      row.model_ref === "plugin:voice"
    )
      continue;
    if (!refs.has(row.model_ref))
      refs.set(row.model_ref, { ref: row.model_ref });
    const list = versions.get(row.model_ref) ?? [];
    list.push(row);
    versions.set(row.model_ref, list);
  }
  return Array.from(refs.values(), (item) => {
    const list = versions.get(item.ref) ?? [];
    const current = list.find((r) => r.active);
    const state = current
      ? "priced"
      : !list.length
      ? "missing"
      : list[0].effective_from > Date.now() / 1000
      ? "pending"
      : plugin &&
        Number(list[0].unit_price_cny ?? list[0].input_cny_per_1m) === 0
      ? "disabled"
      : list[0].enabled
      ? "expired"
      : "disabled";
    return { ...item, current, state, versions: list };
  });
}

export default function PricingPage() {
  const { t } = useTranslation();
  const tz = useServerTimezone();
  const compact = useIsMobile();
  const finance = userCan(useCurrentUser(), "billing.finance");
  const label = (key: string) => t("pricingAdmin." + key);
  const [tab, setTab] = useState("models");
  const plugin = tab === "plugins";
  const keys = plugin ? ["unit_price"] : tiers;
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState("all");
  const [data, setData] = useState<Pricing>({ catalog: [], items: [] });
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [editing, edit] = useState<Entry>();
  const [history, inspect] = useState<Entry>();
  const [historyPage, setHistoryPage] = useState(1);
  const [versions, setVersions] = useState<{
    items: Version[];
    total: number;
  }>();
  const currentLoad = useRef<AbortController>();
  const loadError = t("billingOps.error");
  const load = useCallback(async () => {
    currentLoad.current?.abort();
    const controller = new AbortController();
    currentLoad.current = controller;
    setLoading(true);
    try {
      const result = await request<Pricing>("/admin/pricing?view=summary", {
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      setData({ catalog: result.catalog ?? [], items: result.items ?? [] });
    } catch (e) {
      if (controller.signal.aborted) return;
      message.error(apiErrorMessage(e, loadError));
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, [loadError]);
  useEffect(() => {
    void load();
    return () => currentLoad.current?.abort();
  }, [load]);
  useEffect(() => {
    if (!history) return;
    const controller = new AbortController();
    setVersions(undefined);
    void request<{ items: Version[]; total: number }>(
      "/admin/pricing/" +
        encodeURIComponent(history.ref) +
        "/versions?page=" +
        historyPage,
      { signal: controller.signal },
    )
      .then((result) => {
        if (!controller.signal.aborted) setVersions(result);
      })
      .catch((e) => {
        if (controller.signal.aborted) return;
        inspect(undefined);
        message.error(apiErrorMessage(e, loadError));
      });
    return () => controller.abort();
  }, [history, historyPage, loadError]);
  const name = (item: Entry) =>
    plugin
      ? t("pricingAdmin." + item.ref.slice(7), {
          defaultValue: item.ref.slice(7),
        })
      : item.name ||
        item.model ||
        item.ref.split("/").slice(1).join("/") ||
        item.ref;
  const rows = catalogRows(data, plugin).filter(
    (r) =>
      (status === "all" || status === r.state) &&
      (r.ref + " " + name(r))
        .toLowerCase()
        .includes(query.toLowerCase().trim()),
  );
  const moneyRule = { pattern: /^\d+(\.\d{1,6})?$/, message: label("invalid") };
  const unit = (ref: string) =>
    label(!plugin ? "tokens" : ref === "plugin:video" ? "second" : "call");
  function pricePair(version: Version | undefined, key: string) {
    if (!version) return "—";
    const price =
      version[rateKey(key)] ?? (plugin ? version.input_cny_per_1m : null);
    const cost = version[rateKey(key, true)];
    const low = cost != null && Number(cost) > Number(price);
    return (
      <div className={styles.pair}>
        <Typography.Text strong type={low ? "danger" : undefined}>
          {String(price ?? "—")}
        </Typography.Text>
        <Typography.Text type={low ? "danger" : "secondary"}>
          {cost == null ? label("unknown") : String(cost)}
        </Typography.Text>
      </div>
    );
  }
  const fields = editing?.current ?? editing?.versions[0];
  async function save(values: Fields) {
    if (!editing || saving) return;
    const start = values.start ? dayjs.tz(values.start, tz).unix() : null;
    const end = values.end ? dayjs.tz(values.end, tz).unix() : null;
    if (end !== null && end <= (start ?? Date.now() / 1000)) {
      message.error(label("range"));
      return;
    }
    const payload: Record<string, unknown> = {
      model_ref: editing.ref,
      enabled: values.enabled,
      effective_from: start,
      effective_to: end,
      currency_note: values.currency_note || null,
      version_note: values.version_note || null,
      override_reason: values.override_reason?.trim() || null,
      hold_cap_cny: values.hold_cap_cny || null,
    };
    for (const key of keys) {
      const sale = rateKey(key),
        basis = rateKey(key, true);
      payload[sale] = values[sale];
      if (finance) payload[basis] = values[basis] || null;
      if (
        Number(values[sale]) < Number(values[basis]) &&
        !payload.override_reason
      ) {
        message.error(label("required"));
        return;
      }
    }
    if (plugin) payload.input_cny_per_1m = values.unit_price_cny;
    setSaving(true);
    try {
      const updated = await request<Pick<Pricing, "items">>("/admin/pricing", {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      currentLoad.current?.abort();
      setLoading(false);
      setData((previous) => ({
        ...previous,
        items: [
          ...updated.items.filter((r) => r.model_ref === editing.ref),
          ...previous.items.filter((r) => r.model_ref !== editing.ref),
        ],
      }));
      edit(undefined);
      message.success(label("saved"));
    } catch (e) {
      message.error(apiErrorMessage(e, t("billingOps.error"), t));
    } finally {
      setSaving(false);
    }
  }
  const actions = (r: Entry) => (
    <Space size="small">
      <Button type="link" icon={<Pencil size={14} />} onClick={() => edit(r)}>
        {label("edit")}
      </Button>
      <Tooltip title={label("history")}>
        <Button
          type="text"
          disabled={!r.versions.length}
          aria-label={label("history")}
          icon={<History size={17} />}
          onClick={() => {
            setVersions(undefined);
            setHistoryPage(1);
            inspect(r);
          }}
        />
      </Tooltip>
    </Space>
  );
  const stateTag = (r: Entry) => (
    <Tag
      color={
        r.current ? "success" : r.state === "missing" ? "warning" : "default"
      }
    >
      {label(r.state)}
    </Tag>
  );
  const refLabel = (r: Entry) => (
    <div className={styles.pair}>
      <strong>{name(r)}</strong>
      <Typography.Text type="secondary">
        {r.ref}
        {plugin && " · " + unit(r.ref)}
      </Typography.Text>
    </div>
  );
  return (
    <PageShell.Tabbed
      title={label("title")}
      subtitle={label("subtitle")}
      tabBar={
        <TabBar
          tabs={tabs}
          activeKey={tab}
          onChange={(key) => {
            setTab(key);
            setStatus("all");
            setQuery("");
          }}
        />
      }
    >
      <div className={styles.toolbar}>
        <Input
          allowClear
          prefix={<Search size={16} />}
          value={query}
          placeholder={label(plugin ? "pluginFilter" : "filter")}
          onChange={(e) => setQuery(e.target.value)}
        />
        <Select
          value={status}
          onChange={setStatus}
          aria-label={label("all")}
          options={[
            "all",
            "priced",
            "missing",
            "disabled",
            "pending",
            "expired",
          ].map((value) => ({ value, label: label(value) }))}
        />
        <Tooltip title={t("common.refresh")}>
          <Button
            aria-label={t("common.refresh")}
            icon={<RefreshCw size={15} />}
            onClick={() => void load()}
          />
        </Tooltip>
        <span className={styles.legend}>
          {label("rate")} / {label("basis")}
          {!plugin && " · " + label("tokens")}
        </span>
      </div>
      <Table<Entry>
        rowKey="ref"
        size="middle"
        loading={loading}
        dataSource={rows}
        scroll={compact ? undefined : { x: plugin ? 720 : 1000 }}
        showHeader={!compact}
        pagination={{
          pageSize: 20,
          hideOnSinglePage: true,
          showSizeChanger: false,
        }}
        columns={
          compact
            ? [
                {
                  key: "entry",
                  render: (_, r) => (
                    <div className={styles.mobileRow}>
                      <div>
                        {refLabel(r)}
                        {stateTag(r)}
                      </div>
                      {r.current && (
                        <section>
                          {keys.map((k) => (
                            <div key={k}>
                              <small>{label(k)}</small>
                              {pricePair(r.current, k)}
                            </div>
                          ))}
                        </section>
                      )}
                      <div>
                        <span>
                          {r.current?.hold_cap_cny &&
                            label("capCol") + " ¥" + r.current.hold_cap_cny}
                        </span>
                        {actions(r)}
                      </div>
                    </div>
                  ),
                },
              ]
            : [
                {
                  title: label(plugin ? "plugin" : "model"),
                  width: 235,
                  render: (_, r) => refLabel(r),
                },
                ...keys.map((k) => ({
                  title: label(k),
                  key: k,
                  render: (_: unknown, row: Entry) => pricePair(row.current, k),
                })),
                ...(!plugin
                  ? [
                      {
                        title: label("capCol"),
                        render: (_: unknown, r: Entry) =>
                          r.current?.hold_cap_cny
                            ? "¥" + r.current.hold_cap_cny
                            : "—",
                      },
                    ]
                  : []),
                {
                  title: t("billingOps.status"),
                  render: (_, r) => stateTag(r),
                },
                {
                  title: label("action"),
                  width: 168,
                  render: (_, r) => actions(r),
                },
              ]
        }
      />
      <Drawer
        open={!!editing}
        title={label("edit")}
        width={compact ? "100%" : 620}
        onClose={() => edit(undefined)}
        destroyOnClose
      >
        {editing && (
          <Form
            layout="vertical"
            key={editing.ref}
            onFinish={save}
            initialValues={{
              ...fields,
              enabled: fields?.enabled ?? true,
              unit_price_cny:
                fields?.unit_price_cny ?? fields?.input_cny_per_1m,
              cache_read_cny_per_1m: fields?.cache_read_cny_per_1m ?? "0",
              cache_write_cny_per_1m: fields?.cache_write_cny_per_1m ?? "0",
              version_note: "",
              override_reason: "",
            }}
          >
            <div className={styles.head}>
              <strong>{editing.ref}</strong>
              <Form.Item noStyle name="enabled" valuePropName="checked">
                <Switch
                  aria-label={label("enabled")}
                  checkedChildren={label("enabled")}
                  unCheckedChildren={label("disabled")}
                />
              </Form.Item>
            </div>
            <div className={styles.matrix}>
              <span>{unit(editing.ref)}</span>
              <span>{label("rate")}</span>
              <span>{label("basis")}</span>
              {keys.map((k) => (
                <div className={styles.line} key={k}>
                  <strong>{label(k)}</strong>
                  {[false, true].map((cost) => (
                    <Form.Item
                      key={rateKey(k, cost)}
                      name={rateKey(k, cost)}
                      dependencies={plugin && !cost ? ["enabled"] : undefined}
                      rules={[
                        { ...moneyRule, required: !cost },
                        ({ getFieldValue }) =>
                          plugin && !cost && getFieldValue("enabled")
                            ? {
                                pattern: /[1-9]/,
                                message: label("positiveRate"),
                              }
                            : {},
                      ]}
                    >
                      <Input
                        aria-label={
                          label(k) + " " + label(cost ? "basis" : "rate")
                        }
                        disabled={cost && !finance}
                        inputMode="decimal"
                        placeholder={cost ? label("unknown") : "0.000000"}
                      />
                    </Form.Item>
                  ))}
                </div>
              ))}
            </div>
            <div className={styles.options}>
              {!plugin && (
                <Form.Item
                  name="hold_cap_cny"
                  label={label("cap")}
                  rules={[moneyRule]}
                >
                  <Input prefix="¥" inputMode="decimal" />
                </Form.Item>
              )}
              <Form.Item name="currency_note" label={label("currency")}>
                <Input maxLength={180} />
              </Form.Item>
              {[
                ["start", "now"],
                ["end", "open"],
              ].map(([key, hint]) => (
                <Form.Item
                  key={key}
                  name={key}
                  label={label(key) + " · " + tz}
                  extra={label(hint)}
                >
                  <Input type="datetime-local" step={1} />
                </Form.Item>
              ))}
            </div>
            <Form.Item name="version_note" label={label("note")}>
              <Input maxLength={500} />
            </Form.Item>
            <Form.Item name="override_reason" label={label("reason")}>
              <Input maxLength={500} />
            </Form.Item>
            <Space>
              <Button type="primary" htmlType="submit" loading={saving}>
                {t("promos.pricingSave")}
              </Button>
              <Button onClick={() => edit(undefined)}>
                {t("common.cancel")}
              </Button>
            </Space>
          </Form>
        )}
      </Drawer>
      <Drawer
        title={label("history") + " · " + (history?.ref ?? "")}
        width={compact ? "100%" : 820}
        open={!!history}
        onClose={() => inspect(undefined)}
      >
        <Table<Version>
          rowKey="id"
          size="small"
          scroll={{ x: 680 }}
          loading={!versions}
          pagination={{
            current: historyPage,
            total: versions?.total,
            pageSize: 10,
            hideOnSinglePage: true,
            showSizeChanger: false,
            onChange: setHistoryPage,
          }}
          dataSource={versions?.items}
          columns={[
            {
              title: label("duration"),
              render: (_, r) => (
                <div className={styles.pair}>
                  {formatServerDateTime(r.effective_from, tz)}
                  <span>
                    {r.effective_to
                      ? formatServerDateTime(r.effective_to, tz)
                      : label("open")}
                  </span>
                </div>
              ),
            },
            ...keys.map((k) => ({
              title: plugin && history ? unit(history.ref) : label(k),
              key: k,
              render: (_: unknown, r: Version) => pricePair(r, k),
            })),
            {
              title: label("note"),
              render: (_, r) => (
                <>
                  {!r.enabled && <Tag>{label("disabled")}</Tag>}
                  {r.locked_at && <Tag>{t("opsUI.locked")}</Tag>}
                  {r.version_note || r.currency_note || "—"}
                </>
              ),
            },
          ]}
        />
      </Drawer>
    </PageShell.Tabbed>
  );
}
