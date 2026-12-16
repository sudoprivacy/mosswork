import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Descriptions,
  Drawer,
  Tooltip,
  Alert,
  Button,
  Modal,
  Popconfirm,
  Select,
  Table,
  Tag,
} from "antd";
import { useTranslation } from "react-i18next";
import {
  KeyRound,
  LogIn,
  RefreshCw,
  ShieldOff,
  Trash2,
  Zap,
} from "lucide-react";
import { message } from "@/utils/antdMessage";
import { useServerTimezone } from "@/hooks/useServerTimezone";
import { formatServerDateTime } from "@/utils/formatMessageTime";
import PageShell from "../../../layouts/PageShell";
import { MossworkEmptyMascot } from "../../../components/EmptyState/MossworkEmptyMascot";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import { CREDENTIAL_REMINDER_EVENT } from "../../../utils/dashboardPushToast";
import { userCan } from "../../../utils/permissions";
import {
  credentialAdminApi,
  credentialApi,
  type CredentialDetail,
  type CredentialRow,
  type CredentialTemplate,
  type OwnerType,
} from "../../../api/modules/credentials";
import {
  NewCredentialDrawer,
  type DrawerMode,
} from "./components/NewCredentialDrawer";

const DAY = 86400_000;

/** Status label + tag colour; expiry is computed live, never stored. */
function statusOf(row: CredentialRow): { key: string; color: string } {
  if (row.status === "revoked") return { key: "revoked", color: "red" };
  if (row.status === "expired") return { key: "expired", color: "red" };
  if (row.expires_at && row.expires_at * 1000 < Date.now())
    return { key: "expired", color: "red" };
  if (row.expires_at && row.expires_at * 1000 - Date.now() < 7 * DAY)
    return { key: "expiring", color: "orange" };
  return { key: "active", color: "green" };
}

export default function CredentialsPage() {
  const { t } = useTranslation();
  const user = useCurrentUser();
  const zone = useServerTimezone();
  const formatTime = (v: number | null) =>
    v ? formatServerDateTime(v, zone) : "—";
  const [detail, setDetail] = useState<CredentialDetail | null>(null);
  const showDetail = async (row: CredentialRow) => {
    try {
      const api =
        row.scope_type === "user" || !manageOrg
          ? credentialApi
          : credentialAdminApi;
      setDetail(await api.getCredential(row.credential_id));
    } catch {
      message.error(t("credentials.loadFailed"));
    }
  };
  const info = (key: string, value: React.ReactNode) => (
    <Descriptions.Item key={key} label={t("credentials." + key)}>
      {value || "—"}
    </Descriptions.Item>
  );
  const manageOrg = userCan(user, "credential_templates");

  const [loading, setLoading] = useState(true);
  const [mine, setMine] = useState<CredentialRow[]>([]);
  const [orgCreds, setOrgCreds] = useState<CredentialRow[]>([]);
  const [templates, setTemplates] = useState<CredentialTemplate[]>([]);
  const [drawer, setDrawer] = useState<DrawerMode | null>(null);
  const [selectedTemplate, setSelectedTemplate] = useState<
    Record<OwnerType, string | undefined>
  >({ user: undefined, department: undefined, company: undefined });
  const [testResult, setTestResult] = useState<{
    name: string;
    status: number;
    result: string;
  } | null>(null);

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      const [creds, tpls] = await Promise.all([
        credentialApi.listCredentials(),
        credentialApi.listTemplates(),
      ]);
      setMine(creds);
      setTemplates(tpls);
      if (manageOrg) {
        setOrgCreds(await credentialAdminApi.listCredentials());
      } else {
        setOrgCreds([]);
      }
    } catch {
      message.error(t("credentials.loadFailed", "凭证加载失败"));
    } finally {
      setLoading(false);
    }
  }, [manageOrg, t]);

  useEffect(() => {
    void reload();
    const refresh = () => void reload();
    window.addEventListener(CREDENTIAL_REMINDER_EVENT, refresh);
    return () => window.removeEventListener(CREDENTIAL_REMINDER_EVENT, refresh);
  }, [reload]);

  const templatesFor = useCallback(
    (scope: OwnerType): CredentialTemplate[] =>
      templates.filter(
        (tpl) => tpl.owner_type === scope && tpl.status === "active",
      ),
    [templates],
  );

  const companyRows = useMemo(
    () => orgCreds.filter((c) => c.scope_type === "company"),
    [orgCreds],
  );
  const departmentRows = useMemo(
    () => orgCreds.filter((c) => c.scope_type === "department"),
    [orgCreds],
  );
  const userRows = useMemo(
    () => mine.filter((c) => c.scope_type === "user"),
    [mine],
  );

  const needsRotation = (row: CredentialRow) =>
    row.owner_user_id === user?.id && row.rotation_due;
  const dueCount =
    userRows.filter(needsRotation).length +
    (manageOrg
      ? companyRows.filter(needsRotation).length +
        departmentRows.filter(needsRotation).length
      : 0);

  const openCreate = (scope: OwnerType) => {
    const tplId =
      selectedTemplate[scope] ?? templatesFor(scope)[0]?.template_id;
    const tpl = templatesFor(scope).find((x) => x.template_id === tplId);
    if (!tpl) {
      message.warning(
        t("credentials.noTemplate", "该类型暂无可用模板，请联系管理员创建"),
      );
      return;
    }
    setDrawer({ kind: "create", scope, template: tpl });
  };

  const handleRevoke = async (row: CredentialRow) => {
    try {
      if (manageOrg && row.scope_type !== "user") {
        await credentialAdminApi.revokeCredential(row.credential_id);
      } else {
        await credentialApi.revokeCredential(row.credential_id);
      }
      message.success(t("credentials.revoked", "已撤销"));
      void reload();
    } catch {
      message.error(t("credentials.revokeFailed", "撤销失败"));
    }
  };

  const handleDelete = async (row: CredentialRow, force: boolean) => {
    try {
      if (manageOrg && row.scope_type !== "user") {
        await credentialAdminApi.deleteCredential(row.credential_id, force);
      } else {
        await credentialApi.deleteCredential(row.credential_id, force);
      }
      message.success(t("credentials.deleted", "已删除"));
      void reload();
    } catch (exc) {
      const text = exc instanceof Error ? exc.message : "";
      if (text.includes("active bindings")) {
        message.error(
          t(
            "credentials.deleteBlocked",
            "凭证仍被使用中，请先解除绑定或强制删除",
          ),
        );
      } else {
        message.error(t("credentials.deleteFailed", "删除失败"));
      }
    }
  };

  const handleTest = async (row: CredentialRow) => {
    try {
      const call =
        manageOrg && row.scope_type !== "user"
          ? credentialAdminApi.testCredential
          : credentialApi.testCredential;
      const res = await call(row.credential_id);
      setTestResult({
        name: row.display_name,
        status: res.status,
        result: res.result,
      });
    } catch (exc) {
      const server = (exc as Error & { serverMessage?: string }).serverMessage;
      message.error(
        server ??
          (exc instanceof Error
            ? exc.message
            : t("credentials.testFailed", "测试失败")),
      );
    }
  };

  const handleAuthorize = async (row: CredentialRow) => {
    try {
      const call =
        manageOrg && row.scope_type !== "user"
          ? credentialAdminApi.oauth2Authorize
          : credentialApi.oauth2Authorize;
      const { authorize_url: url } = await call(row.credential_id);
      window.location.href = url;
    } catch (exc) {
      const server = (exc as Error & { serverMessage?: string }).serverMessage;
      message.error(
        server ??
          (exc instanceof Error
            ? exc.message
            : t("credentials.authorizeFailed", "发起授权失败")),
      );
    }
  };

  const renderSection = (scope: OwnerType, rows: CredentialRow[]) => {
    const scopeTemplates = templatesFor(scope);
    const titleKey: Record<OwnerType, string> = {
      company: "credentials.sectionCompany",
      department: "credentials.sectionDepartment",
      user: "credentials.sectionUser",
    };
    return (
      <section style={{ marginBottom: 28 }}>
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            marginBottom: 12,
          }}
        >
          <h3 style={{ margin: 0, fontSize: 15 }}>
            {t(titleKey[scope])}
            <span
              style={{
                marginLeft: 8,
                color: "var(--ant-color-text-tertiary)",
                fontSize: 13,
              }}
            >
              {rows.length}
            </span>
          </h3>
          <div style={{ display: "flex", gap: 8 }}>
            {scopeTemplates.length > 1 ? (
              <Select
                size="small"
                style={{ minWidth: 200 }}
                value={
                  selectedTemplate[scope] ?? scopeTemplates[0]?.template_id
                }
                onChange={(v) =>
                  setSelectedTemplate((prev) => ({ ...prev, [scope]: v }))
                }
                options={scopeTemplates.map((tpl) => ({
                  value: tpl.template_id,
                  label: tpl.name,
                }))}
              />
            ) : null}
            {scopeTemplates.length > 0 ? (
              <Button
                size="small"
                icon={<KeyRound size={14} />}
                onClick={() => openCreate(scope)}
              >
                {t("credentials.newButton", "新建凭证")}
              </Button>
            ) : null}
          </div>
        </div>
        <Table<CredentialRow>
          rowKey="credential_id"
          size="small"
          loading={loading}
          dataSource={rows}
          pagination={false}
          locale={{
            emptyText:
              scopeTemplates.length > 0 ? (
                <div style={{ padding: "18px 0" }}>
                  <MossworkEmptyMascot size={96} />
                  <div
                    style={{
                      color: "var(--ant-color-text-tertiary)",
                      marginTop: 8,
                    }}
                  >
                    {t("credentials.pendingTemplates", {
                      defaultValue: "已有 {count} 个可用模板待配置",
                      count: scopeTemplates.length,
                    })}
                  </div>
                  <Button
                    type="primary"
                    style={{ marginTop: 12 }}
                    icon={<KeyRound size={14} />}
                    onClick={() => openCreate(scope)}
                  >
                    {t("credentials.newButton", "新建凭证")}
                  </Button>
                </div>
              ) : (
                <div style={{ padding: "18px 0" }}>
                  <MossworkEmptyMascot size={96} />
                  <div
                    style={{
                      color: "var(--ant-color-text-tertiary)",
                      marginTop: 8,
                    }}
                  >
                    {t("credentials.emptySection", "暂无凭证")}
                  </div>
                </div>
              ),
          }}
          columns={[
            {
              title: t("credentials.colName", "名称"),
              dataIndex: "display_name",
              render: (name: string, row: CredentialRow) => (
                <Button
                  type="link"
                  style={{ padding: 0, maxWidth: "100%" }}
                  onClick={() => void showDetail(row)}
                >
                  {name || row.credential_id}
                </Button>
              ),
              ellipsis: true,
            },
            {
              title: t("credentials.colTemplate", "凭证类型"),
              dataIndex: "template_name",
              ellipsis: true,
              width: 200,
            },
            {
              title: t("credentials.colStatus", "状态"),
              width: 160,
              render: (_: unknown, row: CredentialRow) => {
                const s = statusOf(row);
                return (
                  <span
                    style={{
                      display: "inline-flex",
                      flexWrap: "wrap",
                      gap: 4,
                      alignItems: "center",
                    }}
                  >
                    <Tag color={s.color}>
                      {t(`credentials.status_${s.key}`)}
                    </Tag>
                    {row.template_status === "disabled" && (
                      <Tag color="orange">
                        {t("credentials.disabledTemplate")}
                      </Tag>
                    )}
                    {needsRotation(row) && (
                      <Tag color="orange">{t("credentials.rotationDue")}</Tag>
                    )}
                    {row.kind === "oauth2" ? (
                      <Tag color={row.oauth2_authorized ? "green" : "orange"}>
                        {row.oauth2_authorized
                          ? t("credentials.oauth2Authorized", "已授权")
                          : t("credentials.oauth2Unauthorized", "未授权")}
                      </Tag>
                    ) : null}
                  </span>
                );
              },
            },
            {
              title: t("credentials.colUsage", "使用位置"),
              width: 100,
              render: (_: unknown, row: CredentialRow) =>
                row.binding_count > 0
                  ? t("credentials.usageCount", { count: row.binding_count })
                  : t("credentials.usageNone", "未使用"),
            },
            {
              title: t("credentials.colCreated", "创建时间"),
              dataIndex: "created_at",
              width: 170,
              render: (v: number) => formatTime(v),
            },
            {
              title: t("credentials.colActions", "操作"),
              width: 190,
              render: (_: unknown, row: CredentialRow) => {
                const template = templates.find(
                  (tpl) => tpl.template_id === row.template_id,
                );
                const mayManage =
                  row.scope_type === "user" ||
                  (manageOrg && row.owner_user_id === user?.id);
                const denied = !mayManage ? t("credentials.noManage") : "";
                const inactive =
                  denied ||
                  (row.status !== "active" ? t("credentials.inactive") : "");
                const blocked =
                  inactive ||
                  (row.template_status && row.template_status !== "active"
                    ? t(
                        row.template_status === "disabled"
                          ? "credentials.disabledTemplate"
                          : "credentials.status_deprecated",
                      )
                    : "");
                const action = (
                  key: string,
                  icon: React.ReactNode,
                  reason: string,
                  run: () => void,
                  confirm?: string,
                ) => {
                  const label = t("credentials." + key);
                  const button = (
                    <Button
                      type="text"
                      size="small"
                      aria-label={label}
                      icon={icon}
                      disabled={!!reason}
                      danger={!!confirm}
                      onClick={confirm ? undefined : run}
                    />
                  );
                  return (
                    <Tooltip
                      trigger={["hover", "focus"]}
                      title={reason || label}
                    >
                      <span tabIndex={reason ? 0 : undefined}>
                        {confirm ? (
                          <Popconfirm
                            title={confirm}
                            disabled={!!reason}
                            onConfirm={run}
                          >
                            {button}
                          </Popconfirm>
                        ) : (
                          button
                        )}
                      </span>
                    </Tooltip>
                  );
                };
                return (
                  <div style={{ display: "flex", gap: 4 }}>
                    {row.status === "active" &&
                      row.testable &&
                      action(
                        "testAction",
                        <Zap size={13} />,
                        blocked,
                        () => void handleTest(row),
                      )}
                    {row.kind === "oauth2" &&
                      row.status === "active" &&
                      !row.oauth2_authorized &&
                      action(
                        "authorizeAction",
                        <LogIn size={13} />,
                        blocked,
                        () => void handleAuthorize(row),
                      )}
                    {action(
                      "rotateAction",
                      <RefreshCw size={13} />,
                      blocked ||
                        (!template ? t("credentials.noTemplateAccess") : ""),
                      () =>
                        template &&
                        setDrawer({
                          kind: "rotate",
                          scope: row.scope_type,
                          template,
                          credential: row,
                        }),
                    )}
                    {action(
                      "revokeAction",
                      <ShieldOff size={13} />,
                      inactive,
                      () => void handleRevoke(row),
                      t("credentials.revokeConfirm"),
                    )}
                    {action(
                      "deleteAction",
                      <Trash2 size={13} />,
                      denied,
                      () => void handleDelete(row, row.binding_count > 0),
                      t(
                        row.binding_count > 0
                          ? "credentials.deleteForceConfirm"
                          : "credentials.deleteConfirm",
                      ),
                    )}
                  </div>
                );
              },
            },
          ]}
        />
      </section>
    );
  };

  return (
    <PageShell
      title={t("credentials.title", "凭证库")}
      subtitle={t(
        "credentials.subtitle",
        "安全保存账号、密码和访问密钥，并授权给指定的技能与自动化任务使用。",
      )}
    >
      {dueCount > 0 && (
        <Alert
          type="warning"
          showIcon
          message={t("credentials.rotationBanner", { count: dueCount })}
        />
      )}
      {manageOrg ? (
        <>
          {renderSection("company", companyRows)}
          {renderSection("department", departmentRows)}
        </>
      ) : null}
      {renderSection("user", userRows)}
      <Drawer
        open={!!detail}
        width={480}
        title={t("credentials.credentialDetails")}
        onClose={() => setDetail(null)}
      >
        {detail && (
          <Descriptions
            column={1}
            size="small"
            contentStyle={{ overflowWrap: "anywhere" }}
          >
            {info("colName", detail.display_name)}
            {info("colTemplate", detail.template_name)}
            {info("colOwnerType", t("credentials.scope_" + detail.scope_type))}
            {info("colKind", detail.kind)}
            {info("colStatus", t("credentials.status_" + statusOf(detail).key))}
            {info(
              "templateStatus",
              t(
                detail.template_status === "active"
                  ? "credentials.templateActive"
                  : "credentials.status_" + detail.template_status,
              ),
            )}
            {detail.department_ids?.length
              ? info("departmentIds", detail.department_ids.join(", "))
              : null}
            {info("colCreated", formatTime(detail.created_at))}
            {info("rotatedAt", formatTime(detail.rotated_at))}
            {info("expiresAt", formatTime(detail.expires_at))}
            {info(
              "userFields",
              detail.fields.length ? (
                <div>
                  {detail.fields.map((f) => (
                    <div key={f.key}>
                      {f.label} ·{" "}
                      {t(
                        f.configured == null
                          ? "credentials.unknown"
                          : f.configured
                          ? "credentials.configured"
                          : "credentials.unset",
                      )}
                    </div>
                  ))}
                </div>
              ) : null,
            )}
            {info(
              "colUsage",
              detail.bindings.length ? (
                <div>
                  {detail.bindings.map((b) => (
                    <div key={b.binding_id}>
                      {b.consumer_type} · {b.consumer_id} · {b.binding_alias} ·{" "}
                      {t("credentials.status_" + b.status)}
                    </div>
                  ))}
                </div>
              ) : (
                t("credentials.usageNone")
              ),
            )}
          </Descriptions>
        )}
      </Drawer>
      <NewCredentialDrawer
        mode={drawer}
        onClose={() => setDrawer(null)}
        onSaved={() => void reload()}
      />
      <Modal
        open={testResult !== null}
        title={t("credentials.testResultTitle", {
          defaultValue: "测试连接：{name}",
          name: testResult?.name ?? "",
        })}
        footer={null}
        onCancel={() => setTestResult(null)}
      >
        <div style={{ marginBottom: 8 }}>
          <Tag
            color={
              testResult && testResult.status >= 200 && testResult.status < 300
                ? "green"
                : "red"
            }
          >
            HTTP {testResult?.status ?? "-"}
          </Tag>
        </div>
        <pre
          style={{
            margin: 0,
            maxHeight: 320,
            overflow: "auto",
            whiteSpace: "pre-wrap",
            wordBreak: "break-all",
          }}
        >
          {testResult?.result ?? ""}
        </pre>
      </Modal>
    </PageShell>
  );
}
