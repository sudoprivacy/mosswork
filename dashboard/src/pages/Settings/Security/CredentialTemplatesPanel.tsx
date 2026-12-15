import { useCallback, useEffect, useState } from "react";
import {
  Alert,
  Button,
  Drawer,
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
import { copyText } from "@/utils/copyText";
import { Copy, KeyRound, Pencil, Plus, ShieldBan } from "lucide-react";
import { message } from "@/utils/antdMessage";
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

interface TemplateFormValues {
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
      tpl.test_operation?.method ?? defaultTestMethod(tpl.target_policy?.allowed_methods ?? ["GET"]),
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
  const [editing, setEditing] = useState<CredentialTemplate | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const kind = Form.useWatch("kind", form) as CredentialKind | undefined;
  const methods = (Form.useWatch("allowed_methods", form) as string[] | undefined) ?? [];
  const networkScope = (Form.useWatch("network_scope", form) as string | undefined) ?? "public_https";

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

  const openEdit = (tpl: CredentialTemplate) => {
    setEditing(tpl);
    form.resetFields();
    form.setFieldsValue(templateToValues(tpl));
    setDrawerOpen(true);
  };

  const handleSave = async () => {
    let values: TemplateFormValues;
    try {
      values = await form.validateFields();
    } catch {
      return;
    }
    const fieldError = validateTemplateFields(values.kind, values.fields ?? []);
    if (fieldError) {
      message.error(fieldError);
      return;
    }
    // Presets are convenience only — removing all fields for a role is the
    // admin's call; warn (non-blocking) that calls will fail until re-added.
    const missingRoles = missingAuthRoles(values.kind, values.fields ?? []);
    if (missingRoles.length) {
      message.warning(
        t("credentials.missingRolesWarn", {
          defaultValue:
            "注意：该模板缺少认证用途字段（{roles}），凭证调用时会失败",
          roles: missingRoles.join("、"),
        }),
      );
    }
    const prefixes = (values.allowed_path_prefixes ?? "")
      .split("\n")
      .map((line) => line.trim())
      .filter(Boolean);
    const path = values.test_path?.trim();
    const body: Record<string, unknown> = {
      name: editing
        ? values.templateName === editing.name ? undefined : { [locale]: values.templateName }
        : { zh: values.templateName, en: values.templateName },
      description: editing && (values.description ?? "") === (editing.description ?? "")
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
        await credentialAdminApi.patchTemplate(editing.template_id, body);
      } else {
        await credentialAdminApi.createTemplate({
          ...body,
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

  const handleDisable = async (tpl: CredentialTemplate) => {
    try {
      await credentialAdminApi.disableTemplate(tpl.template_id);
      message.success(t("credentials.templateDisabled", "模板已停用"));
      void reload();
    } catch {
      message.error(t("credentials.templateDisableFailed", "停用失败"));
    }
  };

  return (
    <div>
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
              <Tag color={v === "active" ? "green" : "default"}>{v}</Tag>
            ),
          },
          {
            title: t("credentials.colActions", "操作"),
            width: 110,
            render: (_: unknown, tpl: CredentialTemplate) => (
              <div style={{ display: "flex", gap: 4 }}>
                <Button
                  type="text"
                  size="small"
                  icon={<Pencil size={13} />}
                  onClick={() => openEdit(tpl)}
                />
                <Popconfirm
                  title={t(
                    "credentials.disableConfirm",
                    "停用后不可新建凭证与绑定，已有使用不受影响",
                  )}
                  onConfirm={() => handleDisable(tpl)}
                  disabled={tpl.status !== "active"}
                >
                  <Button
                    type="text"
                    size="small"
                    danger
                    icon={<ShieldBan size={13} />}
                    disabled={tpl.status !== "active"}
                  />
                </Popconfirm>
              </div>
            ),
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
            render: (v: number) => new Date(v * 1000).toLocaleString(),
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
          {editing && (
            <Form.Item label={t("credentials.templateId")}>
              <div style={{ display: "flex", gap: 8 }}>
                <Input readOnly value={editing.template_id} />
                <Button
                  title={t("common.copy")}
                  icon={<Copy size={16} />}
                  onClick={async () => {
                    if (await copyText(editing.template_id)) message.success(t("common.copied"));
                    else message.error(t("common.copyFailed"));
                  }}
                />
              </div>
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
          <Form.Item name="description" label={t("credentials.templateDesc", "说明")}>
            <Input.TextArea rows={2} />
          </Form.Item>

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
        </Form>
        <Alert
          type="info"
          showIcon
          message={t(
            "credentials.policyChangeHint",
            "修改目标策略后，基于该模板的现有绑定需要用户重新确认",
          )}
          style={{ marginTop: 8 }}
        />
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
