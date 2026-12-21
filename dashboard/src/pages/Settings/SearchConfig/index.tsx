import { useEffect, useState, useCallback } from "react";
import { App, Button, Drawer, Form, Input, Typography, Spin } from "antd";

import {
  Activity,
  Check,
  CheckCircle,
  Search,
  Settings2,
  Trash2,
} from "lucide-react";
import { useTranslation } from "react-i18next";
import { envsApi } from "../../../api/modules/env";
import api from "../../../api";
import { customProviderLogo, getProviderLogo } from "../../../assets/providers";
import { apiErrorMessage } from "../../../utils/apiError";
import { TabPanelHeader } from "../AdvancedSettings/TabPanelHeader";
import styles from "./index.module.less";
import configStyles from "../../../components/ConfigurationDrawer.module.less";

const { Text } = Typography;

interface SearchProvider {
  id: string;
  name: string;
  descriptionKey: string;
  docs_url?: string;
  keys: string[];
  optionalKey?: boolean;
  configured: boolean;
}

const SEARCH_PROVIDERS: SearchProvider[] = [
  {
    id: "tavily",
    name: "Tavily",
    descriptionKey: "setupWizard.search.providers.tavily.desc",
    docs_url: "https://app.tavily.com/",
    keys: ["TAVILY_API_KEY"],
    configured: false,
  },
  {
    id: "brave",
    name: "Brave Search",
    descriptionKey: "setupWizard.search.providers.brave.desc",
    docs_url: "https://api.search.brave.com/",
    keys: ["BRAVE_API_KEY"],
    configured: false,
  },
  {
    id: "google",
    name: "Google Search",
    descriptionKey: "setupWizard.search.providers.google.desc",
    docs_url: "https://programmablesearchengine.google.com/",
    keys: ["GOOGLE_API_KEY", "GOOGLE_CSE_ID"],
    configured: false,
  },
  {
    id: "kimi",
    name: "Kimi (Moonshot)",
    descriptionKey: "setupWizard.search.providers.kimi.desc",
    docs_url: "https://platform.moonshot.cn/",
    keys: ["MOONSHOT_API_KEY"],
    configured: false,
  },
  {
    id: "parallel",
    name: "Parallel Search",
    descriptionKey: "setupWizard.search.providers.parallel.desc",
    docs_url: "https://parallel.ai/mcp",
    keys: ["PARALLEL_API_KEY"],
    optionalKey: true,
    configured: false,
  },
];

function searchProviderLogo(providerId: string): string {
  return getProviderLogo(providerId) ?? customProviderLogo;
}

interface ConfigureDrawerProps {
  provider: SearchProvider;
  envVars: Record<string, string>;
  open: boolean;
  onClose: () => void;
  onSaved: () => void;
}

function ConfigureDrawer({
  provider,
  envVars,
  open,
  onClose,
  onSaved,
}: ConfigureDrawerProps) {
  const { t } = useTranslation();
  const { modal, message } = App.useApp();
  const [form] = Form.useForm();
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [revoking, setRevoking] = useState(false);

  useEffect(() => {
    if (!open) return;
    const initialValues: Record<string, string> = {};
    provider.keys.forEach((key) => {
      if (envVars[key]) initialValues[key] = envVars[key];
    });
    form.setFieldsValue(initialValues);
  }, [envVars, provider.keys, form, open]);

  const handleSave = async () => {
    try {
      setSaving(true);
      const values = (await form.validateFields()) as Record<string, string>;
      const allEnvs = { ...envVars };
      provider.keys.forEach((key) => {
        const value = values[key]?.trim();
        if (value) allEnvs[key] = value;
        else delete allEnvs[key];
      });
      await envsApi.batchSaveEnvs(allEnvs);
      message.success(
        t("setupWizard.search.saveSuccess", { name: provider.name }),
      );
      onSaved();
      onClose();
    } catch (err) {
      if (err && typeof err === "object" && "errorFields" in err) return;
      message.error(apiErrorMessage(err, t("setupWizard.search.saveFailed")));
    } finally {
      setSaving(false);
    }
  };

  const handleProbe = async () => {
    try {
      setTesting(true);
      const values = (await form.validateFields()) as Record<string, string>;
      const testEnvs = Object.fromEntries(
        provider.keys.map((key) => [key, values[key]?.trim() ?? ""]),
      );
      const result = await api.testSearch(provider.id, testEnvs);
      if (result.success) {
        message.success(
          t("setupWizard.search.testSuccess", { name: provider.name }),
        );
      } else {
        message.error(
          t("setupWizard.search.testFailed", {
            name: provider.name,
            error: result.error || result.error_type || "Unknown error",
          }),
        );
      }
    } catch (err) {
      if (err && typeof err === "object" && "errorFields" in err) return;
      message.error(
        t("setupWizard.search.testFailed", {
          name: provider.name,
          error: apiErrorMessage(err, String(err)),
        }),
      );
    } finally {
      setTesting(false);
    }
  };

  const handleRevoke = () => {
    modal.confirm({
      title: t("setupWizard.search.revokeTitle", { name: provider.name }),
      content: t("setupWizard.search.revokeConfirm", { name: provider.name }),
      okText: t("setupWizard.search.revoke"),
      okButtonProps: { danger: true },
      cancelText: t("common.cancel"),
      onOk: async () => {
        try {
          setRevoking(true);
          for (const key of provider.keys) {
            await envsApi.deleteEnv(key);
          }
          message.success(
            t("setupWizard.search.revokeSuccess", { name: provider.name }),
          );
          onSaved();
          onClose();
        } catch (err) {
          message.error(
            apiErrorMessage(err, t("setupWizard.search.revokeFailed")),
          );
        } finally {
          setRevoking(false);
        }
      },
    });
  };

  return (
    <Drawer
      rootClassName={configStyles.drawer}
      title={t("advancedSettings.search.configureTitle", {
        name: provider.name,
      })}
      open={open}
      onClose={onClose}
      width={440}
      placement="right"
      destroyOnHidden
      footer={
        <div className={configStyles.footer}>
          <Button onClick={onClose}>{t("common.cancel")}</Button>
          <Button
            icon={<Activity size={14} />}
            loading={testing}
            onClick={() => void handleProbe()}
          >
            {t("advancedSettings.search.probe")}
          </Button>
          <Button
            type="primary"
            loading={saving}
            onClick={() => void handleSave()}
          >
            {t("common.save")}
          </Button>
        </div>
      }
    >
      <div className={configStyles.intro}>{t(provider.descriptionKey)}</div>
      <section className={configStyles.section}>
        <h3 className={configStyles.sectionTitle}>{t("models.apiKey")}</h3>
        <Form form={form} layout="vertical" requiredMark={false}>
          {provider.keys.map((key) => (
            <Form.Item
              key={key}
              name={key}
              label={key}
              rules={[
                {
                  required: !provider.optionalKey,
                  whitespace: true,
                  message: t("setupWizard.search.required", { key }),
                },
              ]}
              extra={
                key === "GOOGLE_CSE_ID" ? (
                  <span>
                    {t("setupWizard.search.googleCseIdHint")}
                    {provider.docs_url ? (
                      <>
                        {" · "}
                        <a
                          href={provider.docs_url}
                          target="_blank"
                          rel="noopener noreferrer"
                        >
                          {t("setupWizard.search.getApiKey")}
                        </a>
                      </>
                    ) : null}
                  </span>
                ) : provider.docs_url && key === provider.keys[0] ? (
                  <a
                    href={provider.docs_url}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    {t("setupWizard.search.getApiKey")}
                  </a>
                ) : undefined
              }
            >
              <Input.Password
                placeholder={t(
                  provider.optionalKey
                    ? "setupWizard.search.optionalKey"
                    : "setupWizard.search.required",
                  { key },
                )}
                autoComplete="off"
              />
            </Form.Item>
          ))}
        </Form>
      </section>
      {provider.configured ? (
        <Button
          danger
          icon={<Trash2 size={14} />}
          loading={revoking}
          onClick={handleRevoke}
        >
          {t("setupWizard.search.revoke")}
        </Button>
      ) : null}
    </Drawer>
  );
}

export default function SearchConfigPage() {
  const { t } = useTranslation();
  const [providers, setProviders] =
    useState<SearchProvider[]>(SEARCH_PROVIDERS);
  const [loading, setLoading] = useState(true);
  const [envVars, setEnvVars] = useState<Record<string, string>>({});
  const [editing, setEditing] = useState<SearchProvider | null>(null);

  const fetchEnvVars = useCallback(async () => {
    try {
      setLoading(true);
      const envs = await envsApi.listEnvs();
      const envMap: Record<string, string> = {};
      envs.forEach((env) => {
        envMap[env.key] = env.value;
      });
      setEnvVars(envMap);
      setProviders(
        SEARCH_PROVIDERS.map((p) => ({
          ...p,
          configured: p.keys.every((key) => !!envMap[key]?.trim()),
        })),
      );
    } catch (err) {
      console.error("Failed to load env vars:", err);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchEnvVars();
  }, [fetchEnvVars]);

  const configuredProviders = providers.filter((p) => p.configured);
  const configuredCount = configuredProviders.length;
  const usesAnonymous = configuredCount === 0;
  const isActive = (provider: SearchProvider) =>
    provider.configured || (usesAnonymous && provider.id === "parallel");
  const sortedProviders = [...providers].sort(
    (a, b) => Number(isActive(b)) - Number(isActive(a)),
  );

  if (loading) {
    return (
      <div className={styles.loading}>
        <Spin />
      </div>
    );
  }

  return (
    <>
      <TabPanelHeader
        icon={<Search size={22} />}
        title={t("models.searchModelsTab")}
        description={t("advancedSettings.search.desc")}
      />

      <div className={`${styles.status} ${styles.statusOk}`}>
        <span className={styles.statusIcon} aria-hidden="true">
          <CheckCircle size={18} />
        </span>
        <div className={styles.statusBody}>
          <p className={styles.statusTitle}>
            {usesAnonymous
              ? t(
                  "advancedSettings.search.sourceBuiltinTitle",
                  "当前搜索源：Parallel Search（无需 API Key）",
                )
              : t(
                  "advancedSettings.search.sourceConfiguredTitle",
                  "当前搜索源：{{name}}",
                  {
                    name: configuredProviders
                      .map((provider) => provider.name)
                      .join(", "),
                  },
                )}
          </p>
          <p className={styles.statusDesc}>
            {t(
              usesAnonymous
                ? "advancedSettings.search.sourceBuiltinDesc"
                : "advancedSettings.search.sourceConfiguredDesc",
            )}
          </p>
        </div>
      </div>

      <div className={styles.grid}>
        {sortedProviders.map((provider) => {
          const active = isActive(provider);
          const needsSetup = !active;
          const logo = searchProviderLogo(provider.id);
          const cardClass = [
            styles.card,
            active ? styles.cardActive : "",
            needsSetup ? styles.cardSetup : "",
          ]
            .filter(Boolean)
            .join(" ");

          return (
            <div
              key={provider.id}
              className={cardClass}
              role={needsSetup ? "button" : undefined}
              tabIndex={needsSetup ? 0 : undefined}
              onClick={needsSetup ? () => setEditing(provider) : undefined}
              onKeyDown={
                needsSetup
                  ? (e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        setEditing(provider);
                      }
                    }
                  : undefined
              }
            >
              <div className={styles.cardHeader}>
                <div className={styles.logoTile}>
                  <img
                    src={logo}
                    alt={provider.name}
                    className={styles.logo}
                    draggable={false}
                  />
                </div>
                <div className={styles.titleBlock}>
                  <div className={styles.nameRow}>
                    <span className={styles.name}>{provider.name}</span>
                  </div>
                </div>
                <div className={styles.badges}>
                  {active ? (
                    <span className={`${styles.badge} ${styles.badgeActive}`}>
                      <Check size={11} />
                      {t(
                        usesAnonymous
                          ? "setupWizard.search.noKey"
                          : "setupWizard.search.configured",
                      )}
                    </span>
                  ) : (
                    <span className={`${styles.badge} ${styles.badgeSetup}`}>
                      {t("setupWizard.search.unconfigured")}
                    </span>
                  )}
                </div>
              </div>

              <p className={styles.description}>{t(provider.descriptionKey)}</p>

              <div className={styles.actions}>
                <Button
                  size="small"
                  type={needsSetup ? "primary" : "default"}
                  icon={<Settings2 size={14} />}
                  onClick={(e) => {
                    e.stopPropagation();
                    setEditing(provider);
                  }}
                >
                  {needsSetup
                    ? t("advancedSettings.search.configure")
                    : t("common.edit")}
                </Button>
              </div>
            </div>
          );
        })}
      </div>

      <Text className={styles.footer}>
        {t("setupWizard.search.configuredCount", {
          count: configuredCount,
          total: providers.length,
        })}
      </Text>

      {editing ? (
        <ConfigureDrawer
          provider={editing}
          envVars={envVars}
          open
          onClose={() => setEditing(null)}
          onSaved={() => void fetchEnvVars()}
        />
      ) : null}
    </>
  );
}

export { SearchConfigPage as SearchSettingsPanel };
