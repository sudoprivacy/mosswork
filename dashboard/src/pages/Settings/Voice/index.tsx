import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Button,
  Card,
  Divider,
  Drawer,
  Form,
  Input,
  Popconfirm,
  Select,
  Switch,
  Typography,
} from "antd";
import { message } from "@/utils/antdMessage";

import {
  Activity,
  Mic2,
  Check,
  Settings2,
  Plus,
  RefreshCw,
  Volume2,
  Trash2,
} from "lucide-react";
import { useTranslation } from "react-i18next";
import {
  voiceApi,
  type VoicePreset,
  type VoiceProviderInput,
  type ActiveVoice,
  type VoiceProviderRow,
} from "../../../api/modules/voice";
import { customProviderLogo, getProviderLogo } from "../../../assets/providers";
import { invalidateVoiceConfigCache } from "../../../hooks/useVoiceConfig";
import routeStyles from "../MediaGeneration/index.module.less";
import styles from "./index.module.less";
import configStyles from "../../../components/ConfigurationDrawer.module.less";

const { Text } = Typography;

function voiceLogoForKind(kind: string): string {
  return getProviderLogo(kind) ?? customProviderLogo;
}

interface ConfigureState {
  preset: VoicePreset;
  existing?: VoiceProviderRow;
  creating?: boolean;
}

type Routes = Required<Pick<ActiveVoice, "stt" | "tts" | "enabled">>;

const initialRoutes: Routes = { stt: "browser", tts: "browser", enabled: true };

function modelName(row: VoiceProviderRow, kind: "stt" | "tts") {
  const extra = row.extra ?? {};
  if (row.kind === "openai") {
    if (kind === "stt")
      return String(extra.stt_model || extra.model || "whisper-1");
    return String(
      extra.tts_model ||
        (extra.model !== "whisper-1" && extra.model) ||
        "tts-1",
    );
  }
  if (row.kind === "mimo")
    return kind === "stt" ? "mimo-v2.5-asr" : "mimo-v2.5-tts";
  return "";
}

/** Voice provider settings panel — embeddable in the Models page tab. */
export function VoiceSettingsPanel() {
  const { t } = useTranslation();
  const [builtins, setPresets] = useState<VoicePreset[]>([]);
  const [providers, setProviders] = useState<VoiceProviderRow[]>([]);
  const [active, setActive] = useState<Routes>(initialRoutes);
  const [draft, setDraft] = useState<Routes>(initialRoutes);
  const [savingRoutes, setSavingRoutes] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [loading, setLoading] = useState(true);
  const [configure, setConfigure] = useState<ConfigureState | null>(null);
  const [newName, setNewName] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [openaiUrl, setOpenaiUrl] = useState("");
  const [sttModel, setSttModel] = useState("");
  const [ttsModel, setTtsModel] = useState("");
  const [secretId, setSecretId] = useState("");
  const [secretKey, setSecretKey] = useState("");
  const [mimoEndpoint, setMimoEndpoint] = useState<"payg" | "tokenplan">(
    "payg",
  );
  const [mimoVoiceId, setMimoVoiceId] = useState("冰糖");
  const [saving, setSaving] = useState(false);
  const [probing, setProbing] = useState(false);

  const fetchAll = useCallback(async () => {
    setLoading(true);
    try {
      const [presetList, rows, activeVoice] = await Promise.all([
        voiceApi.getPresets(),
        voiceApi.getProviders(),
        voiceApi.getActive(),
      ]);
      setPresets(presetList);
      setProviders(rows);
      const routes = {
        stt: activeVoice.stt,
        tts: activeVoice.tts,
        enabled: activeVoice.enabled ?? true,
      };
      setActive(routes);
      setDraft(routes);
      setLoadFailed(false);
    } catch {
      setLoadFailed(true);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchAll();
  }, [fetchAll]);

  const presets = useMemo(() => {
    const custom = providers.filter(
      (row) =>
        row.kind === "openai" &&
        !builtins.some((preset) => [preset.id, preset.name].includes(row.name)),
    );
    return [
      ...builtins,
      ...custom.map((row) => ({
        id: row.name,
        name: row.name,
        kind: row.kind,
        capability: row.capability,
        requires_key: true,
        free: false,
        description: String(row.extra?.model ?? row.note ?? row.base_url ?? ""),
      })),
    ];
  }, [builtins, providers]);
  const sttPresets = useMemo(
    () =>
      presets.filter((p) => p.capability === "stt" || p.capability === "both"),
    [presets],
  );
  const ttsPresets = useMemo(
    () =>
      presets.filter((p) => p.capability === "tts" || p.capability === "both"),
    [presets],
  );

  const findConfigured = (preset: VoicePreset) =>
    providers.find((p) => p.name === preset.id || p.name === preset.name);

  const routeName = (preset: VoicePreset) =>
    preset.requires_key ? findConfigured(preset)?.name ?? preset.id : preset.id;
  const routeOptions = (kind: "stt" | "tts", choices: VoicePreset[]) =>
    choices.flatMap((preset) => {
      const row = findConfigured(preset);
      if (
        preset.requires_key &&
        (!row?.enabled ||
          (row.capability !== "both" && row.capability !== kind) ||
          (!row.api_key &&
            !(
              row.kind === "tencent" &&
              row.extra?.secret_id &&
              row.extra?.secret_key
            )))
      )
        return [];
      const model = row && modelName(row, kind);
      return [
        {
          value: routeName(preset),
          label:
            preset.kind === "browser"
              ? preset.name + " · " + t("voice.free")
              : model
              ? preset.name + " · " + model
              : preset.name,
        },
      ];
    });
  const routes = [
    {
      kind: "stt",
      label: t("voice.defaultStt"),
      icon: <Mic2 size={14} />,
      options: routeOptions("stt", sttPresets),
    },
    {
      kind: "tts",
      label: t("voice.defaultTts"),
      icon: <Volume2 size={14} />,
      options: routeOptions("tts", ttsPresets),
    },
  ] as const;
  const valid = routes.every(({ kind, options }) =>
    options.some((option) => option.value === draft[kind]),
  );
  const dirty =
    draft.stt !== active.stt ||
    draft.tts !== active.tts ||
    draft.enabled !== active.enabled;

  const saveRoutes = async (update: Partial<Routes>) => {
    setSavingRoutes(true);
    try {
      const next = await voiceApi.setActive(update);
      const saved = {
        stt: next.stt,
        tts: next.tts,
        enabled: next.enabled ?? true,
      };
      setActive(saved);
      setDraft(saved);
      invalidateVoiceConfigCache();
      message.success(t("voice.activeUpdated"));
    } catch {
      message.error(t("voice.activeUpdateFailed"));
    } finally {
      setSavingRoutes(false);
    }
  };

  const openConfigure = (preset: VoicePreset, creating = false) => {
    const existing = creating ? undefined : findConfigured(preset);
    setConfigure({ preset, existing, creating });
    setNewName("");
    setApiKey(existing?.api_key ?? "");
    const extra = existing?.extra ?? {};
    setOpenaiUrl(
      creating ? "" : existing?.base_url || "https://api.openai.com/v1",
    );
    setSttModel(
      existing ? modelName(existing, "stt") : creating ? "" : "whisper-1",
    );
    setTtsModel(
      existing ? modelName(existing, "tts") : creating ? "" : "tts-1",
    );
    setSecretId(String(extra.secret_id ?? ""));
    setSecretKey(String(extra.secret_key ?? ""));
    setMimoEndpoint(extra.endpoint_type === "tokenplan" ? "tokenplan" : "payg");
    setMimoVoiceId(String(extra.voice_id ?? "冰糖"));
  };

  const buildProviderPayload = (): VoiceProviderInput | null => {
    if (!configure) return null;
    const { preset } = configure;
    const name = configure.creating
      ? newName.trim()
      : configure.existing?.name ?? preset.id;
    if (
      configure.creating &&
      (!name ||
        [
          "mimo",
          ...builtins.flatMap((p) => [p.id, p.name]),
          ...providers.map((p) => p.name),
        ].some((reserved) => reserved.toLowerCase() === name.toLowerCase()))
    ) {
      message.warning(t("voice.invalidName"));
      return null;
    }
    let extra: Record<string, unknown>;
    let baseUrl: string | null = null;
    if (preset.kind === "tencent") {
      extra = {
        secret_id: secretId,
        secret_key: secretKey,
        region: "ap-guangzhou",
      };
    } else if (preset.kind === "edge") {
      extra = { voice_id: "zh-CN-XiaoxiaoNeural" };
    } else if (preset.kind === "mimo") {
      baseUrl =
        mimoEndpoint === "tokenplan"
          ? "https://token-plan-cn.xiaomimimo.com/v1"
          : "https://api.xiaomimimo.com/v1";
      extra = {
        endpoint_type: mimoEndpoint,
        voice_id: preset.capability === "tts" ? mimoVoiceId : undefined,
      };
    } else if (preset.kind === "openai") {
      baseUrl = openaiUrl.trim().replace(/\/+$/, "");
      let endpoint: URL;
      try {
        endpoint = new URL(baseUrl);
      } catch {
        message.warning(t("voice.invalidEndpointOrModel"));
        return null;
      }
      if (
        endpoint.protocol !== "https:" ||
        endpoint.username ||
        endpoint.password ||
        endpoint.search ||
        endpoint.hash ||
        (preset.capability !== "tts" && !sttModel.trim()) ||
        (preset.capability !== "stt" && !ttsModel.trim())
      ) {
        message.warning(t("voice.invalidEndpointOrModel"));
        return null;
      }
      extra = { ...configure.existing?.extra };
      if (preset.capability === "both") {
        extra.stt_model = sttModel.trim();
        extra.tts_model = ttsModel.trim();
      } else {
        delete extra[preset.capability + "_model"];
        extra.model = (
          preset.capability === "stt" ? sttModel : ttsModel
        ).trim();
      }
    } else {
      extra = {};
    }
    return {
      name,
      kind: preset.kind,
      capability: preset.capability,
      base_url: baseUrl,
      api_key:
        preset.kind === "tencent"
          ? secretId && secretKey
            ? `${secretId}:${secretKey}`
            : null
          : apiKey.trim() || null,
      extra_json: JSON.stringify(extra),
    };
  };

  const validateCredentials = () => {
    if (!configure?.preset.requires_key) return true;
    const complete =
      configure.preset.kind === "tencent"
        ? Boolean(secretId.trim() && secretKey.trim())
        : Boolean(apiKey.trim());
    if (!complete) message.warning(t("voice.credentialsRequired"));
    return complete;
  };

  const handleProbe = async () => {
    const payload = buildProviderPayload();
    if (!payload || !validateCredentials() || !configure) return;
    const modes: ("stt" | "tts")[] =
      configure.preset.capability === "both"
        ? ["stt", "tts"]
        : [configure.preset.capability];
    setProbing(true);
    try {
      for (const mode of modes) {
        const result = await voiceApi.testConfiguration({ ...payload, mode });
        if (!result.ok) {
          message.error(result.error || t("voice.probeFailed"));
          return;
        }
      }
      message.success(t("voice.probeSuccess"));
    } catch (err) {
      message.error(
        err instanceof Error ? err.message : t("voice.probeFailed"),
      );
    } finally {
      setProbing(false);
    }
  };

  const handleSaveProvider = async () => {
    const payload = buildProviderPayload();
    if (!configure || !payload || !validateCredentials()) return;
    setSaving(true);
    try {
      const { existing } = configure;
      const row = existing
        ? await voiceApi.patchProvider(existing.id, payload)
        : await voiceApi.createProvider(payload);
      setProviders((previous) => [
        ...previous.filter((p) => p.id !== row.id),
        row,
      ]);
      message.success(t("voice.saved"));
      setConfigure(null);
    } catch {
      message.error(t("common.saveFailed"));
    } finally {
      setSaving(false);
    }
  };

  const removeProvider = async (row: VoiceProviderRow) => {
    try {
      await voiceApi.deleteProvider(row.id);
      setProviders((previous) => previous.filter((p) => p.id !== row.id));
      message.success(t("voice.removed"));
    } catch {
      message.error(t("voice.removeFailed"));
    }
  };

  const renderPresetCard = (preset: VoicePreset, kind: "stt" | "tts") => {
    const configured = findConfigured(preset);
    const name = routeName(preset);
    const isActive = active.enabled && active[kind] === name;
    const canUse = routes
      .find((r) => r.kind === kind)
      ?.options.some((o) => o.value === name);
    const custom = !builtins.includes(preset);
    const inUse = [active.stt, active.tts, draft.stt, draft.tts].includes(name);
    const needsSetup =
      preset.requires_key && !configured && preset.kind !== "browser";
    const logo = voiceLogoForKind(preset.kind);

    const cardClass = [
      styles.card,
      isActive ? styles.cardActive : "",
      needsSetup ? styles.cardSetup : "",
    ]
      .filter(Boolean)
      .join(" ");

    return (
      <div
        key={`${kind}-${preset.id}`}
        className={cardClass}
        role={needsSetup ? "button" : undefined}
        tabIndex={needsSetup ? 0 : undefined}
        onClick={needsSetup ? () => openConfigure(preset) : undefined}
        onKeyDown={
          needsSetup
            ? (e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  openConfigure(preset);
                }
              }
            : undefined
        }
      >
        <div className={styles.cardHeader}>
          <div className={styles.logoTile}>
            <img
              src={logo}
              alt={preset.name}
              className={styles.logo}
              draggable={false}
            />
          </div>
          <div className={styles.titleBlock}>
            <div className={styles.nameRow}>
              <span className={styles.name}>{preset.name}</span>
            </div>
            <div className={styles.kind}>{preset.kind}</div>
          </div>
          <div className={styles.badges}>
            {isActive && (
              <span className={`${styles.badge} ${styles.badgeActive}`}>
                <Check size={11} />
                {t("voice.active")}
              </span>
            )}
            {preset.kind === "browser" && (
              <span className={`${styles.badge} ${styles.badgeFree}`}>
                {t("voice.free")}
              </span>
            )}
            {configured && !configured.enabled && (
              <span className={`${styles.badge} ${styles.badgeSetup}`}>
                {t("common.disabled")}
              </span>
            )}
            {needsSetup && (
              <span className={`${styles.badge} ${styles.badgeSetup}`}>
                {t("voice.notConfigured")}
              </span>
            )}
          </div>
        </div>

        <p className={styles.description}>
          {(configured && modelName(configured, kind)) || preset.description}
        </p>

        <div className={styles.actions}>
          {needsSetup ? (
            <Button
              size="small"
              type="primary"
              icon={<Settings2 size={14} />}
              onClick={(e) => {
                e.stopPropagation();
                openConfigure(preset);
              }}
            >
              {t("voice.configure")}
            </Button>
          ) : (
            <>
              <Button
                size="small"
                type={isActive ? "default" : "primary"}
                disabled={
                  isActive ||
                  !canUse ||
                  !active.enabled ||
                  dirty ||
                  savingRoutes
                }
                onClick={(e) => {
                  e.stopPropagation();
                  void saveRoutes({ [kind]: name });
                }}
              >
                {isActive ? t("voice.current") : t("voice.setActive")}
              </Button>
              {preset.requires_key && configured ? (
                <Button
                  size="small"
                  icon={<Settings2 size={14} />}
                  onClick={(e) => {
                    e.stopPropagation();
                    openConfigure(preset);
                  }}
                >
                  {t("common.edit")}
                </Button>
              ) : null}
              {custom && configured && !inUse && (
                <Popconfirm
                  title={t("voice.confirmRemove", { name })}
                  onConfirm={() => removeProvider(configured)}
                >
                  <Button
                    size="small"
                    disabled={savingRoutes}
                    danger
                    icon={<Trash2 size={14} />}
                    title={t("common.delete")}
                    aria-label={t("common.delete")}
                  />
                </Popconfirm>
              )}
            </>
          )}
        </div>
      </div>
    );
  };

  return (
    <>
      {loading ? (
        <Text type="secondary">{t("voice.loading")}</Text>
      ) : loadFailed ? (
        <div className={routeStyles.providerSectionHeader}>
          <Text type="danger">{t("voice.loadError")}</Text>
          <Button
            icon={<RefreshCw size={14} />}
            onClick={() => void fetchAll()}
          >
            {t("common.refresh")}
          </Button>
        </div>
      ) : (
        <>
          <Card className={routeStyles.routePanel}>
            <div className={routeStyles.routeHeader}>
              <div className={routeStyles.routeHeading}>
                <span className={routeStyles.routeIcon}>
                  <Mic2 size={19} />
                </span>
                <div>
                  <h2 className={routeStyles.routeTitle}>
                    {t("voice.routingTitle")}
                  </h2>
                  <p className={routeStyles.routeDescription}>
                    {t("voice.billingHint")}
                  </p>
                </div>
              </div>
              <label className={routeStyles.globalToggle}>
                <Switch
                  size="small"
                  aria-label={t("voice.enable")}
                  checked={draft.enabled}
                  disabled={savingRoutes}
                  onChange={(enabled) => setDraft({ ...draft, enabled })}
                />
                <span>{t("voice.enable")}</span>
              </label>
            </div>
            <div className={routeStyles.routeGrid}>
              {routes.map(({ kind, label, icon, options }) => (
                <div key={kind} className={routeStyles.routeField}>
                  <div className={routeStyles.routeFieldLabel}>
                    {icon}
                    <span>{label}</span>
                  </div>
                  <Select
                    aria-label={label}
                    style={{ width: "100%" }}
                    value={draft[kind]}
                    options={options}
                    disabled={!draft.enabled || savingRoutes}
                    status={
                      draft.enabled &&
                      !options.some((o) => o.value === draft[kind])
                        ? "error"
                        : undefined
                    }
                    onChange={(value) => setDraft({ ...draft, [kind]: value })}
                  />
                </div>
              ))}
            </div>
            {draft.enabled && !valid && (
              <Text type="danger">{t("voice.routeUnavailable")}</Text>
            )}
            <div className={routeStyles.routeFooter}>
              <Button
                icon={<RefreshCw size={14} />}
                disabled={savingRoutes}
                onClick={() => void fetchAll()}
              >
                {t("common.refresh")}
              </Button>
              <Button
                type="primary"
                loading={savingRoutes}
                disabled={!dirty || (draft.enabled && !valid)}
                onClick={() =>
                  void saveRoutes(valid ? draft : { enabled: false })
                }
              >
                {t("mediaGeneration.saveRouting")}
              </Button>
            </div>
          </Card>
          <div className={routeStyles.providerSectionHeader}>
            <h2 className={routeStyles.providerSectionTitle}>
              {t("voice.providers")}
            </h2>
            <Button
              icon={<Plus size={14} />}
              disabled={savingRoutes}
              onClick={() =>
                openConfigure(
                  {
                    id: "",
                    name: "",
                    kind: "openai",
                    capability: "both",
                    requires_key: true,
                    free: false,
                    description: "",
                  },
                  true,
                )
              }
            >
              {t("mediaGeneration.addProvider")}
            </Button>
          </div>
          <section className={styles.section}>
            <h3 className={styles.sectionTitle}>{t("voice.sttSection")}</h3>
            <div className={styles.grid}>
              {sttPresets.map((p) => renderPresetCard(p, "stt"))}
            </div>
          </section>

          <Divider className={styles.divider} />

          <section className={styles.section}>
            <h3 className={styles.sectionTitle}>{t("voice.ttsSection")}</h3>
            <div className={styles.grid}>
              {ttsPresets.map((p) => renderPresetCard(p, "tts"))}
            </div>
          </section>
        </>
      )}

      <Drawer
        rootClassName={configStyles.drawer}
        title={
          configure?.creating
            ? t("voice.addCompatible")
            : t("voice.configureTitle", {
                name: configure?.preset.name ?? "",
              })
        }
        open={!!configure}
        onClose={() => setConfigure(null)}
        closable={!saving && !probing}
        maskClosable={!saving && !probing}
        keyboard={!saving && !probing}
        width={440}
        placement="right"
        destroyOnHidden
        footer={
          <div className={configStyles.footer}>
            <Button
              disabled={saving || probing}
              onClick={() => setConfigure(null)}
            >
              {t("common.cancel")}
            </Button>
            <Button
              icon={<Activity size={14} />}
              loading={probing}
              disabled={saving}
              onClick={() => void handleProbe()}
            >
              {t("voice.probe")}
            </Button>
            <Button
              type="primary"
              loading={saving}
              disabled={probing}
              onClick={() => void handleSaveProvider()}
            >
              {t("common.save")}
            </Button>
          </div>
        }
      >
        <section className={configStyles.section}>
          <h3 className={configStyles.sectionTitle}>
            {t("experts.basicInfo")}
          </h3>
          <Form layout="vertical" disabled={saving || probing}>
            {configure?.creating && (
              <>
                <Form.Item label={t("voice.providerName")} required>
                  <Input
                    aria-label={t("voice.providerName")}
                    maxLength={80}
                    value={newName}
                    onChange={(e) => setNewName(e.target.value)}
                  />
                </Form.Item>
                <Form.Item label={t("voice.capability")} required>
                  <Select
                    aria-label={t("voice.capability")}
                    value={configure.preset.capability}
                    onChange={(capability) =>
                      setConfigure({
                        ...configure,
                        preset: { ...configure.preset, capability },
                      })
                    }
                    options={[
                      { value: "both", label: t("voice.both") },
                      { value: "stt", label: t("voice.sttSection") },
                      { value: "tts", label: t("voice.ttsSection") },
                    ]}
                  />
                </Form.Item>
              </>
            )}
            {configure?.preset.kind === "tencent" && (
              <>
                <div className={configStyles.intro}>
                  {t("voice.tencentHint")}
                </div>
                <Form.Item label="SecretId" required>
                  <Input
                    placeholder="SecretId"
                    value={secretId}
                    onChange={(e) => setSecretId(e.target.value)}
                  />
                </Form.Item>
                <Form.Item label="SecretKey" required>
                  <Input.Password
                    placeholder="SecretKey"
                    value={secretKey}
                    onChange={(e) => setSecretKey(e.target.value)}
                  />
                </Form.Item>
              </>
            )}
            {configure?.preset.kind === "openai" && (
              <>
                <div className={configStyles.intro}>
                  {t("voice.openaiHint")}
                </div>
                <Form.Item label="API Key" required>
                  <Input.Password
                    placeholder="API Key"
                    value={apiKey}
                    onChange={(e) => setApiKey(e.target.value)}
                  />
                </Form.Item>
                <Form.Item label={t("voice.mimoEndpoint")} required>
                  <Input
                    aria-label={t("voice.mimoEndpoint")}
                    value={openaiUrl}
                    onChange={(e) => setOpenaiUrl(e.target.value)}
                  />
                </Form.Item>
                {configure.preset.capability !== "tts" && (
                  <Form.Item label={t("voice.sttModel")} required>
                    <Input
                      aria-label={t("voice.sttModel")}
                      value={sttModel}
                      onChange={(e) => setSttModel(e.target.value)}
                    />
                  </Form.Item>
                )}
                {configure.preset.capability !== "stt" && (
                  <Form.Item label={t("voice.ttsModel")} required>
                    <Input
                      aria-label={t("voice.ttsModel")}
                      value={ttsModel}
                      onChange={(e) => setTtsModel(e.target.value)}
                    />
                  </Form.Item>
                )}
              </>
            )}
            {configure?.preset.kind === "mimo" && (
              <>
                <div className={configStyles.intro}>{t("voice.mimoHint")}</div>
                <Form.Item label={t("voice.mimoEndpoint")} required>
                  <Select
                    value={mimoEndpoint}
                    onChange={(v) => setMimoEndpoint(v)}
                    options={[
                      {
                        value: "payg",
                        label: t("voice.mimoEndpointPayg"),
                      },
                      {
                        value: "tokenplan",
                        label: t("voice.mimoEndpointTokenplan"),
                      },
                    ]}
                  />
                </Form.Item>
                <Form.Item label="API Key" required>
                  <Input.Password
                    placeholder="API Key (sk-... / tp-...)"
                    value={apiKey}
                    onChange={(e) => setApiKey(e.target.value)}
                  />
                </Form.Item>
                {configure.preset.capability === "tts" && (
                  <Form.Item label={t("voice.mimoVoice")}>
                    <Select
                      value={mimoVoiceId}
                      onChange={(v) => setMimoVoiceId(v)}
                      options={[
                        { value: "冰糖", label: "冰糖 (中文·女)" },
                        { value: "茉莉", label: "茉莉 (中文·女)" },
                        { value: "苏打", label: "苏打 (中文·男)" },
                        { value: "白桦", label: "白桦 (中文·男)" },
                        { value: "Mia", label: "Mia (EN·Female)" },
                        { value: "Chloe", label: "Chloe (EN·Female)" },
                        { value: "Milo", label: "Milo (EN·Male)" },
                        { value: "Dean", label: "Dean (EN·Male)" },
                      ]}
                    />
                  </Form.Item>
                )}
              </>
            )}
          </Form>
        </section>
      </Drawer>
    </>
  );
}

export default VoiceSettingsPanel;
