import { useEffect, useMemo, useState } from "react";
import { Alert, Button, Drawer, Form, Input, Select } from "antd";
import { useTranslation } from "react-i18next";
import configStyles from "../../../../components/ConfigurationDrawer.module.less";
import { communicationApi } from "../../../../api/modules/communication";
import {
  credentialAdminApi,
  credentialApi,
  type CredentialRow,
  type CredentialTemplate,
} from "../../../../api/modules/credentials";

export type DrawerMode =
  | {
      kind: "create";
      scope: "user" | "department" | "company";
      template: CredentialTemplate;
    }
  | {
      kind: "rotate";
      scope: "user" | "department" | "company";
      template: CredentialTemplate;
      credential: CredentialRow;
    };

interface Props {
  mode: DrawerMode | null;
  onClose: () => void;
  onSaved: (id?: string) => void;
}

/** Secret fields are never pre-filled — rotate shows blank inputs only. */
export function NewCredentialDrawer({ mode, onClose, onSaved }: Props) {
  const { t, i18n } = useTranslation();
  const [form] = Form.useForm();
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [testInfo, setTestInfo] = useState<string | null>(null);
  const [departments, setDepartments] = useState<
    { department_id: string; name: string }[]
  >([]);

  const locale = i18n.language?.startsWith("zh") ? "zh" : "en";
  const needDepartments = mode?.scope === "department";

  useEffect(() => {
    setError(null);
    setTestInfo(null);
    form.resetFields();
    if (!mode) return;
    const address = mode.template.fields.find(f=>f.input_type==="url");
    if (address) {
      form.setFieldValue(
        `f_${address.key}`,
        mode.kind === "rotate" ? mode.credential.base_url : address.default_value,
      );
    }
    if (mode.kind === "create" && mode.scope === "department") {
      communicationApi.organization
        .departments()
        .then((r) =>
          setDepartments(
            (r.items ?? []).map((d) => ({
              department_id: d.department_id,
              name: d.name,
            })),
          ),
        )
        .catch(() => setDepartments([]));
    }
  }, [mode, form]);

  const fieldDescriptors = useMemo(
    () => (mode ? mode.template.fields : []),
    [mode],
  );

  const handleSave = async () => {
    if (!mode) return;
    try {
      const values = await form.validateFields();
      setSaving(true);
      setError(null);
      const fieldValues: Record<string, string> = {};
      for (const f of fieldDescriptors) {
        const v = values[`f_${f.key}`];
        if (typeof v === "string" && v.length > 0) fieldValues[f.key] = v;
      }
      let created: CredentialRow | undefined;
      if (mode.kind === "create") {
        if (mode.scope === "user") {
          created = await credentialApi.createCredential({
            template_id: mode.template.template_id,
            display_name: values.display_name,
            field_values: fieldValues,
          });
        } else {
          created = await credentialAdminApi.createCredential({
            template_id: mode.template.template_id,
            display_name: values.display_name,
            field_values: fieldValues,
            department_ids:
              mode.scope === "department" ? values.department_ids ?? [] : [],
          });
        }
      } else {
        // Org credentials rotate through the admin path (P10): the user-side
        // endpoint is gated on list_visible and would 404 for non-members.
        if (mode.scope === "user") {
          await credentialApi.rotateCredential(
            mode.credential.credential_id,
            fieldValues,
          );
        } else {
          await credentialAdminApi.rotateCredential(
            mode.credential.credential_id,
            fieldValues,
          );
        }
      }
      onSaved(created?.credential_id);
      onClose();
    } catch (exc) {
      const server = (exc as Error & { serverMessage?: string }).serverMessage;
      setError(server ?? (exc instanceof Error ? exc.message : String(exc)));
    } finally {
      setSaving(false);
    }
  };

  /** Rotate mode only: try the form values against the test operation without saving. */
  const handleTest = async () => {
    if (!mode || mode.kind !== "rotate") return;
    try {
      const values = await form.validateFields();
      setTesting(true);
      setError(null);
      setTestInfo(null);
      const fieldValues: Record<string, string> = {};
      for (const f of fieldDescriptors) {
        const v = values[`f_${f.key}`];
        if (typeof v === "string" && v.length > 0) fieldValues[f.key] = v;
      }
      const call =
        mode.scope === "user"
          ? credentialApi.testCredential
          : credentialAdminApi.testCredential;
      const res = await call(mode.credential.credential_id, fieldValues);
      setTestInfo(
        `${t("credentials.testResultLabel", "测试结果")}：HTTP ${res.status}\n${
          res.result
        }`,
      );
    } catch (exc) {
      const server = (exc as Error & { serverMessage?: string }).serverMessage;
      setError(server ?? (exc instanceof Error ? exc.message : String(exc)));
    } finally {
      setTesting(false);
    }
  };

  if (!mode) return null;

  return (
    <Drawer
      rootClassName={configStyles.drawer}
      title={
        mode.kind === "create"
          ? t("credentials.newTitle", { name: mode.template.name })
          : t("credentials.rotateTitle", { name: mode.credential.display_name })
      }
      open
      width={480}
      onClose={onClose}
      destroyOnHidden
      footer={
        <div className={configStyles.footer}>
          <Button onClick={onClose}>{t("common.cancel")}</Button>
          {mode.kind === "rotate" && mode.template.test_operation ? (
            <Button loading={testing} onClick={handleTest}>
              {t("credentials.testConnection", "测试连接")}
            </Button>
          ) : null}
          <Button type="primary" loading={saving} onClick={handleSave}>
            {mode.kind === "create"
              ? t("common.save")
              : t("credentials.rotate")}
          </Button>
        </div>
      }
    >
      {mode.template.description ? (
        <Alert
          type="info"
          showIcon
          message={mode.template.description}
          style={{ marginBottom: 16 }}
        />
      ) : null}
      {mode.kind === "rotate" ? (
        <Alert
          type="warning"
          showIcon
          message={t("credentials.rotateHint")}
          style={{ marginBottom: 16 }}
        />
      ) : null}
      <section className={configStyles.section}>
        <h3 className={configStyles.sectionTitle}>{t("credentials.title")}</h3>
        <Form form={form} layout="vertical">
          {mode.kind === "create" ? (
            <Form.Item
              name="display_name"
              label={t("credentials.displayName")}
              rules={[{ required: true }]}
            >
              <Input placeholder={t("credentials.displayNamePlaceholder")} />
            </Form.Item>
          ) : null}
          {needDepartments && mode.kind === "create" ? (
            <Form.Item
              name="department_ids"
              label={t("credentials.departmentIds")}
              rules={[{ required: true }]}
            >
              <Select
                mode="multiple"
                options={departments.map((d) => ({
                  value: d.department_id,
                  label: d.name,
                }))}
                placeholder={t("credentials.departmentIdsPlaceholder")}
              />
            </Form.Item>
          ) : null}
          {fieldDescriptors.map((f) => (
            <Form.Item
              key={f.key}
              name={`f_${f.key}`}
              label={`${f.label[locale] || f.label.zh || f.key}${
                f.required ? " *" : ""
              }`}
              extra={
                f.input_type==="url" && mode.kind==="rotate" ? t("credentials.changeUrl") : f.help ? f.help[locale] || f.help.zh || undefined : undefined
              }
              rules={f.required ? [{ required: true }] : undefined}
            >
              {f.input_type === "password" ? (
                <Input.Password
                  autoComplete="new-password"
                  placeholder={t("credentials.secretPlaceholder")}
                />
              ) : (
                <Input type={f.input_type} autoComplete="off" />
              )}
            </Form.Item>
          ))}
        </Form>
      </section>
      {error ? (
        <Alert
          type="error"
          showIcon
          message={error}
          style={{ marginTop: 12 }}
        />
      ) : null}
      {testInfo ? (
        <Alert
          type="info"
          showIcon
          message={t("credentials.testResultLabel", "测试结果")}
          description={
            <pre
              style={{
                margin: 0,
                maxHeight: 240,
                overflow: "auto",
                whiteSpace: "pre-wrap",
                wordBreak: "break-all",
              }}
            >
              {testInfo}
            </pre>
          }
          style={{ marginTop: 12 }}
        />
      ) : null}
    </Drawer>
  );
}
