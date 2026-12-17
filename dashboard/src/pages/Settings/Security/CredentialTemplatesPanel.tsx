import { useCallback, useEffect, useState } from "react";
import {
  Alert,
  Button,
  Drawer,
  Tooltip,
  Form,
  Input,
  InputNumber,
  Popconfirm,
  Select,
  Table,
  Tag,
  type FormInstance,
} from "antd";
import { useTranslation } from "react-i18next";
import { useServerTimezone } from "@/hooks/useServerTimezone";
import { formatServerDateTime } from "@/utils/formatMessageTime";
import { copyText } from "@/utils/copyText";
import {
  ShieldCheck,
  Trash2,
  Copy,
  KeyRound,
  Pencil,
  Plus,
  ShieldBan,
} from "lucide-react";
import { message } from "@/utils/antdMessage";
import configStyles from "@/components/ConfigurationDrawer.module.less";
import styles from "./CredentialTemplatesPanel.module.less";
import {
  credentialAdminApi,
  DEFAULT_FIELDS_BY_KIND,
  defaultTestMethod,
  KIND_OPTIONS,
  missingAuthRoles,
  OWNER_TYPE_OPTIONS,
  validateHttpsUrl,
  validateTemplateFields,
  type CredentialKind,
  type CredentialTemplate,
  type OwnerType,
  type TemplateField,
} from "../../../api/modules/credentials";

const roleLabels = new Map(
  Object.values(DEFAULT_FIELDS_BY_KIND)
    .flat()
    .map((field) => [field.auth_role, field.label]),
);

const consumerLabels = new Map([
  ["agent_skill", "nav.skills"],
  ["cron_job", "nav.cronJobs"],
  ["connector_instance", "nav.connectors"],
]);

interface TemplateFormValues {
  template_id: string;
  owner_type: OwnerType;
  templateName: string;
  description?: string;
  kind: CredentialKind;
  fields: TemplateField[];
  base_url?: string;
  network_scope?: string;
  allowed_path_prefixes?: string;
  allowed_methods?: string[];
  header_name?: string;
  authorization_url?: string;
  token_url?: string;
  test_method?: string;
  test_path?: string;
  remind_after_days?: number | null;
  expires_after_days?: number | null;
}

function templateToValues(tpl: CredentialTemplate): TemplateFormValues {
  return {
    template_id: tpl.template_id,
    owner_type: tpl.owner_type,
    templateName: tpl.name ?? "",
    description: tpl.description ?? "",
    kind: tpl.kind,
    fields: tpl.fields ?? [],
    base_url: tpl.target_policy?.base_url ?? "",
    network_scope: tpl.target_policy?.network_scope ?? "public_https",
    allowed_path_prefixes: (
      tpl.target_policy?.allowed_path_prefixes ?? []
    ).join("\n"),
    allowed_methods: tpl.target_policy?.allowed_methods ?? ["GET"],
    header_name: tpl.target_policy?.header_name ?? undefined,
    authorization_url: tpl.target_policy?.authorization_url ?? undefined,
    token_url: tpl.target_policy?.token_url ?? undefined,
    test_method:
      tpl.test_operation?.method ??
      defaultTestMethod(tpl.target_policy?.allowed_methods ?? ["GET"]),
    test_path: tpl.test_operation?.path,
    remind_after_days: tpl.rotation_policy?.remind_after_days ?? undefined,
    expires_after_days: tpl.rotation_policy?.expires_after_days ?? undefined,
  };
}

/** moss-style editor: switching the kind replaces the field set wholesale. */
function applyKindDefaults(kind: CredentialKind, form: FormInstance): void {
  form.setFieldValue(
    "fields",
    DEFAULT_FIELDS_BY_KIND[kind].map((f) => ({ ...f })),
  );
  if (kind === "api_key_header" && !form.getFieldValue("header_name")) {
    form.setFieldValue("header_name", "X-API-Key");
  }
}

export default function CredentialTemplatesPanel() {
  const { t, i18n } = useTranslation();
  const zone = useServerTimezone();
  const statusText = (status: string) =>
    t(
      status === "active"
        ? "credentials.templateActive"
        : "credentials.status_" + status,
    );
  const locale = i18n.language.startsWith("zh") ? "zh" : "en";
  const [form] = Form.useForm();
  const [templates, setTemplates] = useState<CredentialTemplate[]>([]);
  const [auditRows, setAuditRows] = useState<
    {
      ts: number;
      actor: string | null;
      action: string;
      target: string | null;
    }[]
  >([]);
  const [loading, setLoading] = useState(false);
  const [detail, setDetail] = useState<CredentialTemplate | null>(null);
  const [editing, setEditing] = useState<CredentialTemplate | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const kind = Form.useWatch("kind", form) as CredentialKind | undefined;
  const methods =
    (Form.useWatch("allowed_methods", form) as string[] | undefined) ?? [];
  const networkScope =
    (Form.useWatch("network_scope", form) as string | undefined) ??
    "public_https";

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      const [tpls, audit] = await Promise.all([
        credentialAdminApi.listTemplates(),
        credentialAdminApi.audit(),
      ]);
      setTemplates(tpls);
      setAuditRows(audit);
    } catch {
      message.error(t("credentials.loadFailed", "凭证加载失败"));
    } finally {
      setLoading(false);
    }
  }, [t]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const openCreate = () => {
    setEditing(null);
    form.resetFields();
    form.setFieldsValue({
      owner_type: "user",
      kind: "http_basic",
      fields: DEFAULT_FIELDS_BY_KIND.http_basic.map((f) => ({ ...f })),
      network_scope: "public_https",
      allowed_methods: ["GET"],
      test_method: "GET",
    });
    setDrawerOpen(true);
  };

  const reason = (tpl: CredentialTemplate) =>
    Object.entries(tpl.dependencies ?? {})
      .map(
        ([key, n]) =>
          t("credentials.dep_" + key) +
          (key === "unknown" || key === "system" ? "" : " × " + n),
      )
      .join(" · ");
  const locked = Object.keys(editing?.dependencies ?? {}).length > 0;
  const show = async (row: CredentialTemplate, edit = false) => {
    try {
      const tpl = await credentialAdminApi.getTemplate(row.template_id);
      if (edit) openEdit(tpl);
      else setDetail(tpl);
    } catch {
      message.error(t("credentials.loadFailed"));
    }
  };
  const openEdit = (tpl: CredentialTemplate) => {
    setEditing(tpl);
    form.resetFields();
    form.setFieldsValue(templateToValues(tpl));
    setDrawerOpen(true);
  };

  const handleSave = async () => {
    let values: TemplateFormValues;
    try {
      values = locked
        ? await form.validateFields(["templateName", "description"])
        : await form.validateFields();
    } catch {
      return;
    }
    const fieldError =
      !locked && validateTemplateFields(values.kind, values.fields ?? []);
    if (fieldError) {
      message.error(fieldError);
      return;
    }
    const missing = locked
      ? []
      : missingAuthRoles(values.kind, values.fields ?? []);
    if (!locked && editing?.status !== "disabled" && missing.length) {
      message.error(
        t("credentials.missingRequired") + " · " + missing.join(", "),
      );
      return;
    }
    const prefixes = (values.allowed_path_prefixes ?? "")
      .split("\n")
      .map((line) => line.trim())
      .filter(Boolean);
    const path = values.test_path?.trim();
    const body: Record<string, unknown> = {
      name: editing
        ? values.templateName === editing.name
          ? undefined
          : { [locale]: values.templateName }
        : { zh: values.templateName, en: values.templateName },
      description:
        editing && (values.description ?? "") === (editing.description ?? "")
          ? undefined
          : { [locale]: values.description ?? "" },
      fields: values.fields,
      target_policy: {
        base_url: values.base_url ?? "",
        network_scope: values.network_scope ?? "public_https",
        allowed_path_prefixes: prefixes.length ? prefixes : ["/"],
        allowed_methods: values.allowed_methods ?? ["GET"],
        header_name: values.header_name ?? null,
        authorization_url: values.authorization_url ?? null,
        token_url: values.token_url ?? null,
      },
      test_operation: path ? { method: values.test_method, path } : null,
      rotation_policy: {
        remind_after_days: values.remind_after_days ?? null,
        expires_after_days: values.expires_after_days ?? null,
      },
    };
    setSaving(true);
    try {
      if (editing) {
        const original = templateToValues(editing);
        const changed = (...keys: (keyof TemplateFormValues)[]) =>
          keys.some(
            (k) => JSON.stringify(values[k]) !== JSON.stringify(original[k]),
          );
        const patch: Record<string, unknown> = {
          name: body.name,
          description: body.description,
          revision: editing.revision,
        };
        if (!locked) {
          if (changed("fields")) patch.fields = body.fields;
          if (
            changed(
              "base_url",
              "network_scope",
              "allowed_methods",
              "allowed_path_prefixes",
              "header_name",
              "authorization_url",
              "token_url",
            )
          )
            patch.target_policy = body.target_policy;
          if (changed("test_method", "test_path"))
            patch.test_operation = body.test_operation;
          if (changed("remind_after_days", "expires_after_days"))
            patch.rotation_policy = body.rotation_policy;
        }
        await credentialAdminApi.patchTemplate(editing.template_id, patch);
      } else {
        await credentialAdminApi.createTemplate({
          ...body,
          template_id: values.template_id.trim(),
          owner_type: values.owner_type,
          kind: values.kind,
        });
      }
      message.success(t("credentials.templateSaved", "模板已保存"));
      setDrawerOpen(false);
      void reload();
    } catch (exc) {
      const server = (exc as Error & { serverMessage?: string }).serverMessage;
      const detail =
        server ?? (exc instanceof Error ? exc.message : String(exc));
      message.error(
        t("credentials.templateSaveFailed", "保存失败") +
          (detail ? `：${detail}` : ""),
      );
    } finally {
      setSaving(false);
    }
  };

  const changeStatus = async (
    tpl: CredentialTemplate,
    action: "disable" | "enable" | "delete",
  ) => {
    try {
      if (action === "delete") await credentialAdminApi.deleteTemplate(tpl);
      else if (action === "enable")
        await credentialAdminApi.patchTemplate(tpl.template_id, {
          status: "active",
          revision: tpl.revision,
        });
      else
        await credentialAdminApi.disableTemplate(tpl.template_id, tpl.revision);
      message.success(
        t(
          action === "delete"
            ? "credentials.deleted"
            : "credentials.templateSaved",
        ),
      );
      setDetail(null);
    } catch (error) {
      message.error(
        error instanceof Error
          ? error.message
          : t("credentials.templateSaveFailed"),
      );
      void show(tpl);
    } finally {
      void reload();
    }
  };

  const templateId = (tpl: CredentialTemplate) => (
    <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
      <span style={{ overflowWrap: "anywhere" }}>{tpl.template_id}</span>
      <Tooltip trigger={["hover", "focus"]} title={t("credentials.copyId")}>
        <Button
          type="text"
          size="small"
          aria-label={t("credentials.copyId")}
          icon={<Copy size={15} />}
          onClick={async () => {
            if (await copyText(tpl.template_id))
              message.success(t("common.copied"));
            else message.error(t("common.copyFailed"));
          }}
        />
      </Tooltip>
    </div>
  );
  const detailScope = detail?.target_policy.network_scope;
  const info = (key: string, value: React.ReactNode, className?: string) => (
    <div className={className}>
      <dt>{t("credentials." + key)}</dt>
      <dd>{value || "—"}</dd>
    </div>
  );

  return (
    <div>
      <Drawer
        rootClassName={configStyles.drawer}
        styles={{ body: { background: "var(--fn-bg-primary)" } }}
        title={t("credentials.templateDetails")}
        open={!!detail}
        onClose={() => setDetail(null)}
        width={520}
      >
        {detail && (
          <div className={styles.detail}>
            <dl className={styles.summary}>
              {info("templateName", detail.name, styles.identity)}
              {info(
                "colStatus",
                <span
                  className={
                    detail.status === "active" ? styles.active : undefined
                  }
                >
                  {statusText(detail.status)}
                </span>,
                styles.status,
              )}
              {info("templateId", templateId(detail), styles.id)}
              {info("templateDesc", detail.description, styles.description)}
            </dl>
            <dl className={styles.meta}>
              {info("colVersion", detail.version)}
              {info(
                "colOwnerType",
                t("credentials.scope_" + detail.owner_type),
              )}
              {info(
                "colKind",
                locale === "en" && detail.kind === "http_basic"
                  ? "HTTP Basic"
                  : KIND_OPTIONS.find((option) => option.value === detail.kind)
                      ?.label ?? detail.kind,
              )}
            </dl>
            <section>
              <h3>{t("credentials.userFields")}</h3>
              {detail.fields.length > 0 && (
                <table className={styles.fields}>
                  <thead>
                    <tr>
                      <th scope="col">{t("credentials.fieldLabel")}</th>
                      <th scope="col">{t("credentials.colFieldKey")}</th>
                      <th scope="col">{t("credentials.colFieldType")}</th>
                      <th scope="col">{t("credentials.authRole")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {detail.fields.map((f) => (
                      <tr key={f.key}>
                        <th scope="row">
                          <strong>{f.label?.[locale] || f.label?.zh || f.key}</strong>
                          <span>
                            {t(
                              f.required
                                ? "credentials.fieldRequired"
                                : "credentials.fieldOptional",
                            )}
                          </span>
                          {f.secret && <span>{t("credentials.secretField")}</span>}
                        </th>
                        <td>
                          <code>{f.key}</code>
                        </td>
                        <td>
                          {f.input_type === "text"
                            ? t("credentials.inputText")
                            : f.input_type === "password"
                            ? t("credentials.inputPassword")
                            : f.input_type}
                        </td>
                        <td>
                          {f.auth_role &&
                            (roleLabels.get(f.auth_role)?.[locale] ?? f.auth_role)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </section>
            <dl className={styles.policy}>
              {info("baseUrl", detail.target_policy.base_url, styles.endpoint)}
              {info(
                "pathPrefixes",
                detail.target_policy.allowed_path_prefixes?.join(", "),
                styles.code,
              )}
              {info(
                "allowedMethods",
                detail.target_policy.allowed_methods?.join(", "),
                styles.code,
              )}
              {info(
                "networkScope",
                detailScope === "public_https"
                  ? t("credentials.scopePublicHttps")
                  : detailScope === "loopback_test"
                  ? t("credentials.scopeLoopbackTest")
                  : detailScope,
              )}
              {info(
                "consumers",
                detail.consumer_types
                  .map((type) => {
                    const key = consumerLabels.get(type);
                    return key ? t(key) : type;
                  })
                  .join(locale === "zh" ? "、" : ", "),
              )}
              {detail.target_policy.header_name &&
                info("headerName", detail.target_policy.header_name, styles.code)}
              {detail.target_policy.authorization_url &&
                info(
                  "authorizationUrl",
                  detail.target_policy.authorization_url,
                  styles.code,
                )}
              {detail.target_policy.token_url &&
                info("tokenUrl", detail.target_policy.token_url, styles.code)}
            </dl>
            <dl className={styles.lifecycle}>
              {info(
                "testPath",
                detail.test_operation &&
                  detail.test_operation.method + " " + detail.test_operation.path,
                styles.endpoint,
              )}
              {info(
                "remindAfterDays",
                detail.rotation_policy.remind_after_days,
              )}
              {info(
                "expiresAfterDays",
                detail.rotation_policy.expires_after_days,
              )}
              {info(
                "dependencies",
                reason(detail) || t("credentials.usageNone"),
              )}
            </dl>
          </div>
        )}
      </Drawer>
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          marginBottom: 12,
        }}
      >
        <h3 style={{ margin: 0, fontSize: 15 }}>
          {t("credentials.templatesTitle", "凭证模板")}
        </h3>
        <Button
          size="small"
          type="primary"
          icon={<Plus size={14} />}
          onClick={openCreate}
        >
          {t("credentials.newTemplate", "新建模板")}
        </Button>
      </div>
      <Table<CredentialTemplate>
        rowKey="template_id"
        size="small"
        loading={loading}
        dataSource={templates}
        pagination={false}
        columns={[
          {
            title: t("credentials.templateName"),
            dataIndex: "name",
            render: (name: string, tpl: CredentialTemplate) => (
              <Button
                type="link"
                style={{ padding: 0, maxWidth: "100%" }}
                onClick={() => void show(tpl)}
              >
                {name || tpl.template_id}
              </Button>
            ),
            ellipsis: true,
          },
          {
            title: t("credentials.colOwnerType", "归属类型"),
            dataIndex: "owner_type",
            width: 100,
            render: (v: OwnerType) => <Tag>{t(`credentials.scope_${v}`)}</Tag>,
          },
          {
            title: t("credentials.colKind", "认证类型"),
            dataIndex: "kind",
            width: 150,
            render: (v: CredentialKind) =>
              KIND_OPTIONS.find((o) => o.value === v)?.label ?? v,
          },
          {
            title: t("credentials.colTargetService"),
            ellipsis: true,
            render: (_: unknown, tpl: CredentialTemplate) => {
              const url = tpl.target_policy?.base_url;
              if (!url) return "—";
              try {
                return new URL(url).host;
              } catch {
                return url;
              }
            },
          },
          {
            title: t("credentials.colVersion", "版本"),
            dataIndex: "version",
            width: 70,
          },
          {
            title: t("credentials.colStatus", "状态"),
            dataIndex: "status",
            width: 90,
            render: (v: string) => (
              <Tag color={v === "active" ? "green" : "default"}>
                {statusText(v)}
              </Tag>
            ),
          },
          {
            title: t("credentials.colActions", "操作"),
            width: 130,
            render: (_: unknown, tpl: CredentialTemplate) => {
              const system = tpl.template_id === "connector-legacy";
              const active = tpl.status === "active";
              const action = active ? "disable" : "enable";
              const label = t("credentials." + action);
              const hint = system ? t("credentials.dep_system") : "";
              return (
                <div style={{ display: "flex", gap: 4 }}>
                  <Tooltip
                    trigger={["hover", "focus"]}
                    title={hint || t("credentials.editTemplate")}
                  >
                    <span tabIndex={system ? 0 : undefined}>
                      <Button
                        size="small"
                        type="text"
                        disabled={system}
                        aria-label={t("credentials.editTemplate")}
                        icon={<Pencil size={14} />}
                        onClick={() => void show(tpl, true)}
                      />
                    </span>
                  </Tooltip>
                  <Tooltip trigger={["hover", "focus"]} title={hint || label}>
                    <span tabIndex={system ? 0 : undefined}>
                      <Popconfirm
                        disabled={system}
                        title={active ? t("credentials.stopConfirm") : label}
                        onConfirm={() => changeStatus(tpl, action)}
                      >
                        <Button
                          type="text"
                          size="small"
                          danger={active}
                          disabled={system}
                          aria-label={label}
                          icon={
                            active ? (
                              <ShieldBan size={14} />
                            ) : (
                              <ShieldCheck size={14} />
                            )
                          }
                        />
                      </Popconfirm>
                    </span>
                  </Tooltip>
                  {tpl.status === "disabled" && (
                    <Tooltip
                      trigger={["hover", "focus"]}
                      title={hint || t("credentials.deleteTemplate")}
                    >
                      <span tabIndex={system ? 0 : undefined}>
                        <Popconfirm
                          disabled={system}
                          title={t("credentials.deleteTemplateConfirm")}
                          onConfirm={() => changeStatus(tpl, "delete")}
                        >
                          <Button
                            type="text"
                            size="small"
                            danger
                            disabled={system}
                            aria-label={t("credentials.deleteTemplate")}
                            icon={<Trash2 size={14} />}
                          />
                        </Popconfirm>
                      </span>
                    </Tooltip>
                  )}
                </div>
              );
            },
          },
        ]}
      />

      <h3 style={{ margin: "24px 0 12px", fontSize: 15 }}>
        {t("credentials.auditTitle", "凭证审计")}
      </h3>
      <Table
        rowKey={(r) => `${r.ts}-${r.action}-${r.target ?? ""}`}
        size="small"
        dataSource={auditRows}
        pagination={{ pageSize: 10, hideOnSinglePage: true }}
        columns={[
          {
            title: t("credentials.colTime", "时间"),
            dataIndex: "ts",
            width: 180,
            render: (v: number) => formatServerDateTime(v, zone),
          },
          {
            title: t("credentials.colActor", "操作者"),
            dataIndex: "actor",
            width: 120,
          },
          { title: t("credentials.colAction", "事件"), dataIndex: "action" },
          {
            title: t("credentials.colTarget", "对象"),
            dataIndex: "target",
            ellipsis: true,
          },
        ]}
      />

      <Drawer
        title={
          editing
            ? t("credentials.editTemplate", "编辑模板")
            : t("credentials.newTemplate", "新建模板")
        }
        open={drawerOpen}
        width={640}
        onClose={() => setDrawerOpen(false)}
        destroyOnHidden
        footer={
          <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
            <Button onClick={() => setDrawerOpen(false)}>
              {t("common.cancel")}
            </Button>
            <Button type="primary" loading={saving} onClick={handleSave}>
              {t("common.save")}
            </Button>
          </div>
        }
      >
        <Form form={form} layout="vertical">
          {editing ? (
            <Form.Item label={t("credentials.templateId")}>
              {templateId(editing)}
            </Form.Item>
          ) : (
            <Form.Item
              name="template_id"
              label={t("credentials.templateId")}
              rules={[{ required: true, whitespace: true }]}
              extra={t("credentials.templateIdHelp")}
            >
              <Input placeholder="orders-readonly-v1" />
            </Form.Item>
          )}
          <Form.Item
            name="templateName"
            label={t("credentials.templateName", "模板名称")}
            rules={[{ required: true }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="owner_type"
            label={t("credentials.ownerType", "归属类型")}
            rules={[{ required: true }]}
            extra={t(
              "credentials.ownerTypeHelp",
              "用户类型由用户自己配置；部门/公司类型仅管理员配置",
            )}
          >
            <Select disabled={Boolean(editing)} options={OWNER_TYPE_OPTIONS} />
          </Form.Item>
          <Form.Item
            name="kind"
            label={t("credentials.kind", "认证类型")}
            rules={[{ required: true }]}
            extra={t(
              "credentials.kindHelp",
              "切换认证类型将重置用户字段为该类型的默认集合",
            )}
          >
            <Select
              disabled={Boolean(editing)}
              options={KIND_OPTIONS}
              onChange={(v: CredentialKind) => applyKindDefaults(v, form)}
            />
          </Form.Item>
          <Form.Item
            name="description"
            label={t("credentials.templateDesc", "说明")}
          >
            <Input.TextArea rows={2} />
          </Form.Item>

          {locked && editing && (
            <Alert
              type="warning"
              showIcon
              message={t("credentials.locked")}
              description={reason(editing)}
            />
          )}
          <fieldset
            disabled={locked}
            style={{
              border: 0,
              margin: 0,
              padding: 0,
              minWidth: 0,
              pointerEvents: locked ? "none" : undefined,
              opacity: locked ? 0.65 : 1,
            }}
          >
          <Form.Item
            name="fields"
            label={t("credentials.userFields", "用户字段")}
            required
          >
            <FieldsEditor />
          </Form.Item>

          <Form.Item
            name="network_scope"
            label={t("credentials.networkScope", "网络范围")}
            initialValue="public_https"
          >
            <Select
              options={[
                {
                  value: "public_https",
                  label: t("credentials.scopePublicHttps", "公网服务（https）"),
                },
                {
                  value: "loopback_test",
                  label: t(
                    "credentials.scopeLoopbackTest",
                    "本机回环测试（http 限 127.0.0.1）",
                  ),
                },
              ]}
            />
          </Form.Item>
          <Form.Item
            name="base_url"
            label={t("credentials.baseUrl", "目标服务（https）")}
            rules={[
              { required: true },
              {
                validator: (_: unknown, value: string) => {
                  const err = validateHttpsUrl(
                    value ?? "",
                    networkScope === "loopback_test",
                  );
                  return err
                    ? Promise.reject(new Error(err))
                    : Promise.resolve();
                },
              },
            ]}
          >
            <Input placeholder="https://orders.example.com" />
          </Form.Item>
          <Form.Item
            name="allowed_path_prefixes"
            label={t("credentials.pathPrefixes", "可访问路径前缀（每行一个）")}
            extra={t("credentials.pathPrefixesHelp")}
          >
            <Input.TextArea rows={2} placeholder={"/api/v1/orders/"} />
          </Form.Item>
          <Form.Item
            name="allowed_methods"
            label={t("credentials.allowedMethods", "允许的 HTTP 方法")}
            rules={[{ required: true }]}
          >
            <Select
              mode="multiple"
              onChange={(selected: string[]) => {
                if (!selected.includes(form.getFieldValue("test_method"))) {
                  form.setFieldValue("test_method", defaultTestMethod(selected));
                }
              }}
              options={["GET", "POST", "PUT", "PATCH", "DELETE"].map((m) => ({
                value: m,
                label: m,
              }))}
            />
          </Form.Item>
          {kind === "api_key_header" ? (
            <Form.Item
              name="header_name"
              label={t("credentials.headerName", "Header 名称")}
              rules={[{ required: true }]}
            >
              <Input placeholder="X-API-Key" />
            </Form.Item>
          ) : null}
          {kind === "oauth2" || kind === "client_credentials" ? (
            <>
              {kind === "oauth2" ? (
                <Form.Item
                  name="authorization_url"
                  label={t("credentials.authorizationUrl", "授权地址（https）")}
                  rules={[
                    { required: true },
                    {
                      validator: (_: unknown, value: string) => {
                        const err = validateHttpsUrl(
                          value ?? "",
                          networkScope === "loopback_test",
                        );
                        return err
                          ? Promise.reject(new Error(err))
                          : Promise.resolve();
                      },
                    },
                  ]}
                >
                  <Input placeholder="https://idp.example.com/authorize" />
                </Form.Item>
              ) : null}
              <Form.Item
                name="token_url"
                label={t("credentials.tokenUrl", "Token 地址（https）")}
                rules={[
                  { required: true },
                  {
                    validator: (_: unknown, value: string) => {
                      const err = validateHttpsUrl(
                        value ?? "",
                        networkScope === "loopback_test",
                      );
                      return err
                        ? Promise.reject(new Error(err))
                        : Promise.resolve();
                    },
                  },
                ]}
              >
                <Input placeholder="https://idp.example.com/token" />
              </Form.Item>
            </>
          ) : null}
          <div style={{ display: "flex", gap: 12 }}>
            <Form.Item name="test_method" label={t("credentials.testMethod")} style={{ width: 120 }}>
              <Select options={methods.map((value) => ({ value, label: value }))} />
            </Form.Item>
            <Form.Item name="test_path" label={t("credentials.testPath")} style={{ flex: 1 }}>
              <Input placeholder="/api/v1/me" />
            </Form.Item>
          </div>
          <div style={{ display: "flex", gap: 12 }}>
            <Form.Item
              name="remind_after_days"
              label={t("credentials.remindAfterDays", "轮换提醒（天）")}
              style={{ flex: 1 }}
            >
              <InputNumber min={1} style={{ width: "100%" }} />
            </Form.Item>
            <Form.Item
              name="expires_after_days"
              label={t("credentials.expiresAfterDays", "有效期（天）")}
              style={{ flex: 1 }}
            >
              <InputNumber min={1} style={{ width: "100%" }} />
            </Form.Item>
          </div>
          </fieldset>
        </Form>
      </Drawer>
    </div>
  );
}

const fieldRowStyle = {
  display: "grid",
  gridTemplateColumns: "minmax(100px, 1.2fr) minmax(84px, 1fr) 104px 100px 70px",
  gap: 8,
  alignItems: "center",
};

function FieldsEditor({
  value,
  onChange,
}: {
  value?: TemplateField[];
  onChange?: (v: TemplateField[]) => void;
}) {
  const { t, i18n } = useTranslation();
  const locale = i18n.language?.startsWith("zh") ? "zh" : "en";
  const fields = value ?? [];
  const update = (next: TemplateField[]) => onChange?.(next);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 8, overflowX: "auto" }}>
      <div style={fieldRowStyle}>
        <span>{t("credentials.colFieldKey")}</span>
        <span>{t("credentials.fieldLabel")}</span>
        <span>{t("credentials.colFieldType")}</span>
        <span>{t("credentials.fieldRequired")}</span>
        <span>{t("credentials.colActions")}</span>
      </div>
      {fields.map((f, idx) => (
        <div key={idx} style={fieldRowStyle}>
          <Input
            value={f.key}
            placeholder="key"
            onChange={(e) => {
              const next = [...fields];
              next[idx] = { ...f, key: e.target.value };
              update(next);
            }}
          />
          <Input
            value={f.label?.[locale] ?? f.label?.zh ?? ""}
            placeholder={t("credentials.fieldLabel", "显示名")}
            onChange={(e) => {
              const next = [...fields];
              next[idx] = {
                ...f,
                label: { ...f.label, [locale]: e.target.value },
              };
              update(next);
            }}
          />
          <Select
            value={f.input_type}
            options={[
              { value: "text", label: t("credentials.inputText", "文本") },
              {
                value: "password",
                label: t("credentials.inputPassword", "密码"),
              },
            ]}
            onChange={(v: TemplateField["input_type"]) => {
              const next = [...fields];
              next[idx] = {
                ...f,
                input_type: v,
                secret: v === "password",
              };
              update(next);
            }}
          />
          <Select
            value={f.required ? "req" : "opt"}
            style={{ width: 96 }}
            options={[
              { value: "req", label: t("credentials.fieldRequired", "必填") },
              { value: "opt", label: t("credentials.fieldOptional", "可选") },
            ]}
            onChange={(v: string) => {
              const next = [...fields];
              next[idx] = { ...f, required: v === "req" };
              update(next);
            }}
          />
          <Button
            type="text"
            size="small"
            danger
            icon={<KeyRound size={13} style={{ display: "inline" }} />}
            onClick={() => {
              if (f.auth_role) {
                // Non-blocking heads-up: removing the only field carrying this
                // role means brokered calls fail until a field takes it back.
                message.warning(
                  t("credentials.removeRoleWarn", {
                    defaultValue:
                      "已删除承担“{role}”用途的字段；该模板的凭证在重新补上前将无法调用",
                    role: f.auth_role,
                  }),
                );
              }
              update(fields.filter((_, i) => i !== idx));
            }}
          >
            {t("common.delete", "删除")}
          </Button>
        </div>
      ))}
      <Button
        size="small"
        icon={<Plus size={13} />}
        onClick={() =>
          update([
            ...fields,
            {
              key: "",
              label: { zh: "", en: "" },
              input_type: "text",
              required: false,
              secret: false,
            },
          ])
        }
      >
        {t("credentials.addField", "添加字段")}
      </Button>
    </div>
  );
}
