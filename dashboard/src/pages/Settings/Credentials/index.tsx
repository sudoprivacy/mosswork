import { useCallback, useEffect, useMemo, useState } from "react";
import { Button, Popconfirm, Select, Table, Tag } from "antd";
import { useTranslation } from "react-i18next";
import { KeyRound, RefreshCw, ShieldOff, Trash2 } from "lucide-react";
import { message } from "@/utils/antdMessage";
import PageShell from "../../../layouts/PageShell";
import { MossworkEmptyMascot } from "../../../components/EmptyState/MossworkEmptyMascot";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import { userCan } from "../../../utils/permissions";
import {
  credentialAdminApi,
  credentialApi,
  type CredentialRow,
  type CredentialTemplate,
  type OwnerType,
} from "../../../api/modules/credentials";
import { NewCredentialDrawer, type DrawerMode } from "./components/NewCredentialDrawer";

const DAY = 86400_000;

function formatTime(unix: number | null | undefined): string {
  if (!unix) return "-";
  return new Date(unix * 1000).toLocaleString();
}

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

const SCOPE_TAG_COLOR: Record<OwnerType, string> = {
  company: "purple",
  department: "blue",
  user: "default",
};

export default function CredentialsPage() {
  const { t } = useTranslation();
  const user = useCurrentUser();
  const manageOrg = userCan(user, "credential_templates");

  const [loading, setLoading] = useState(true);
  const [mine, setMine] = useState<CredentialRow[]>([]);
  const [orgCreds, setOrgCreds] = useState<CredentialRow[]>([]);
  const [templates, setTemplates] = useState<CredentialTemplate[]>([]);
  const [drawer, setDrawer] = useState<DrawerMode | null>(null);
  const [selectedTemplate, setSelectedTemplate] = useState<
    Record<OwnerType, string | undefined>
  >({ user: undefined, department: undefined, company: undefined });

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
  }, [reload]);

  const templatesFor = useCallback(
    (scope: OwnerType): CredentialTemplate[] =>
      templates.filter((tpl) => tpl.owner_type === scope && tpl.status === "active"),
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

  const openCreate = (scope: OwnerType) => {
    const tplId = selectedTemplate[scope] ?? templatesFor(scope)[0]?.template_id;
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
          t("credentials.deleteBlocked", "凭证仍被使用中，请先解除绑定或强制删除"),
        );
      } else {
        message.error(t("credentials.deleteFailed", "删除失败"));
      }
    }
  };

  const renderSection = (
    scope: OwnerType,
    rows: CredentialRow[],
    showTag: boolean,
  ) => {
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
            <span style={{ marginLeft: 8, color: "var(--ant-color-text-tertiary)", fontSize: 13 }}>
              {rows.length}
            </span>
          </h3>
          <div style={{ display: "flex", gap: 8 }}>
            {scopeTemplates.length > 1 ? (
              <Select
                size="small"
                style={{ minWidth: 200 }}
                value={selectedTemplate[scope] ?? scopeTemplates[0]?.template_id}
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
            emptyText: (
              <div style={{ padding: "18px 0" }}>
                <MossworkEmptyMascot size={96} />
                <div style={{ color: "var(--ant-color-text-tertiary)", marginTop: 8 }}>
                  {t("credentials.emptySection", "暂无凭证")}
                </div>
              </div>
            ),
          }}
          columns={[
            {
              title: t("credentials.colName", "名称"),
              dataIndex: "display_name",
              ellipsis: true,
              render: (v: string, row) => (
                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <span>{v}</span>
                  {showTag ? (
                    <Tag color={SCOPE_TAG_COLOR[row.scope_type]}>
                      {t(`credentials.scope_${row.scope_type}`)}
                    </Tag>
                  ) : null}
                </div>
              ),
            },
            {
              title: t("credentials.colTemplate", "凭证类型"),
              dataIndex: "template_name",
              ellipsis: true,
              width: 200,
            },
            {
              title: t("credentials.colStatus", "状态"),
              width: 110,
              render: (_: unknown, row: CredentialRow) => {
                const s = statusOf(row);
                return <Tag color={s.color}>{t(`credentials.status_${s.key}`)}</Tag>;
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
              width: 150,
              render: (_: unknown, row: CredentialRow) => {
                const template = templates.find(
                  (tpl) => tpl.template_id === row.template_id,
                );
                const mayManage =
                  row.scope_type === "user" ||
                  (manageOrg && row.owner_user_id === user?.id);
                const mayRotate =
                  row.status === "active" && template && mayManage;
                return (
                  <div style={{ display: "flex", gap: 4 }}>
                    <Button
                      type="text"
                      size="small"
                      disabled={!mayRotate}
                      icon={<RefreshCw size={13} />}
                      onClick={() =>
                        template &&
                        setDrawer({
                          kind: "rotate",
                          scope: row.scope_type,
                          template,
                          credential: row,
                        })
                      }
                    />
                    <Popconfirm
                      title={t("credentials.revokeConfirm", "撤销后使用该凭证的调用将立即失败")}
                      onConfirm={() => handleRevoke(row)}
                      disabled={row.status !== "active"}
                    >
                      <Button
                        type="text"
                        size="small"
                        danger
                        disabled={row.status !== "active" || !mayManage}
                        icon={<ShieldOff size={13} />}
                      />
                    </Popconfirm>
                    <Popconfirm
                      title={
                        row.binding_count > 0
                          ? t(
                              "credentials.deleteForceConfirm",
                              "该凭证仍在使用中，删除将级联撤销所有绑定",
                            )
                          : t("credentials.deleteConfirm", "确认删除该凭证？")
                      }
                      onConfirm={() => handleDelete(row, row.binding_count > 0)}
                    >
                      <Button
                        type="text"
                        size="small"
                        danger
                        disabled={!mayManage}
                        icon={<Trash2 size={13} />}
                      />
                    </Popconfirm>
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
      {manageOrg ? (
        <>
          {renderSection("company", companyRows, true)}
          {renderSection("department", departmentRows, true)}
        </>
      ) : null}
      {renderSection("user", userRows, manageOrg)}
      <NewCredentialDrawer
        mode={drawer}
        onClose={() => setDrawer(null)}
        onSaved={() => void reload()}
      />
    </PageShell>
  );
}
