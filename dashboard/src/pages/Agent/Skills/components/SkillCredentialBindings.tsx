import { useCallback, useEffect, useMemo, useState, useRef } from "react";
import { Button, Select, Tag } from "antd";
import { useTranslation } from "react-i18next";
import { useCurrentUser } from "../../../../hooks/useCurrentUser";
import { userCan } from "../../../../utils/permissions";
import { NewCredentialDrawer } from "../../../Settings/Credentials/components/NewCredentialDrawer";
import { Link2Off, Plus, RefreshCw } from "lucide-react";
import { message } from "@/utils/antdMessage";
import {
  credentialApi,
  type CredentialTemplate,
  type CredentialBinding,
  type CredentialRow,
} from "../../../../api/modules/credentials";
import type { SkillCredentialRequirement } from "../useSkills";

/**
 * Credential requirement → binding panel for a workspace skill. All APIs the
 * panel uses already exist server-side (bindings list / options / create /
 * delete); this is the missing consumer surface (plan §3.6).
 */

interface Props {
  agentId: string;
  slug: string;
  requirements: SkillCredentialRequirement[];
  /** Hidden while editing — the frontmatter source of truth is the editor. */
  visible?: boolean;
}

type OptionsPayload = {
  template_id: string;
  options: {
    mine: CredentialRow[];
    department: CredentialRow[];
    company: CredentialRow[];
  };
};

export function SkillCredentialBindings({
  agentId,
  slug,
  requirements,
}: Props) {
  const { t } = useTranslation();
  const translate = useRef(t);
  translate.current = t;
  const user = useCurrentUser();
  const [templates, setTemplates] = useState<CredentialTemplate[]>([]);
  const [creating, setCreating] = useState<SkillCredentialRequirement | null>(
    null,
  );
  const [pending, setPending] = useState<Record<string, string>>({});
  const selected = templates.find(
    (tpl) => tpl.template_id === creating?.template_ref,
  );
  const [bindings, setBindings] = useState<CredentialBinding[]>([]);
  const [loading, setLoading] = useState(false);
  /** requirement id → grouped candidate credentials */
  const [candidates, setCandidates] = useState<Record<string, OptionsPayload>>(
    {},
  );
  const [savingReq, setSavingReq] = useState<string | null>(null);

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      const rows = await credentialApi.listBindings(agentId);
      setBindings(
        (rows ?? []).filter(
          (b) => b.consumer_type === "agent_skill" && b.consumer_id === slug,
        ),
      );
    } catch {
      message.error(
        translate.current(
          "skills.credentialLoadFailed",
          "凭证绑定信息加载失败",
        ),
      );
    } finally {
      setLoading(false);
    }
  }, [agentId, slug]);

  useEffect(() => {
    void reload();
    let live = true;
    setCreating(null);
    setPending({});
    setCandidates({});
    void credentialApi
      .listTemplates()
      .then((rows) => {
        if (live) setTemplates(rows);
      })
      .catch(() => {
        if (live) setTemplates([]);
      });
    return () => {
      live = false;
    };
  }, [reload]);

  const bindingFor = useCallback(
    (reqId: string): CredentialBinding | undefined => {
      const mine = bindings.filter(
        (b) => (b.requirement_id ?? b.binding_alias) === reqId,
      );
      return (
        mine.find((b) => b.status === "active") ??
        mine.find((b) => b.status === "needs_review") ??
        mine.find((b) => b.status === "revoked")
      );
    },
    [bindings],
  );

  const loadCandidates = useCallback(
    async (req: SkillCredentialRequirement) => {
      try {
        const payload = await credentialApi.bindingOptions(req.template_ref);
        setCandidates((prev) => ({ ...prev, [req.id]: payload }));
      } catch {
        message.error(t("skills.credentialOptionsFailed", "候选凭证加载失败"));
      }
    },
    [t],
  );

  const bind = async (
    req: SkillCredentialRequirement,
    credentialId: string,
  ) => {
    setSavingReq(req.id);
    try {
      const existing = bindingFor(req.id);
      await credentialApi.createBinding({
        credential_id: credentialId,
        consumer_type: "agent_skill",
        consumer_id: slug,
        agent_id: agentId,
        binding_alias:
          existing?.binding_alias ??
          (req.script_service ? `${slug}:${req.id}` : req.id),
        requirement_id: req.id,
      });
      setPending((prev) => ({ ...prev, [req.id]: "" }));
      message.success(t("skills.credentialBound", "凭证已绑定"));
      await reload();
    } catch (exc) {
      const server = (exc as Error & { serverMessage?: string }).serverMessage;
      message.error(
        server ??
          (exc instanceof Error
            ? exc.message
            : t("skills.credentialBindFailed", "绑定失败")),
      );
      await reload();
    } finally {
      setSavingReq(null);
    }
  };

  const unbind = async (b: CredentialBinding) => {
    try {
      await credentialApi.deleteBinding(b.binding_id);
      message.success(t("skills.credentialUnboundToast", "已解除绑定"));
      await reload();
    } catch {
      message.error(t("skills.credentialUnbindFailed", "解除绑定失败"));
    }
  };

  const statusTag = (b: CredentialBinding | undefined) => {
    if (!b) return <Tag>{t("skills.credentialUnbound", "未绑定")}</Tag>;
    if (b.status === "active")
      return (
        <Tag color="green">{t("skills.credentialBoundTag", "已绑定")}</Tag>
      );
    if (b.status === "needs_review")
      return (
        <Tag color="orange">
          {t("skills.credentialNeedsReview", "需要重新确认")}
        </Tag>
      );
    return <Tag color="red">{t("skills.credentialRevoked", "已撤销")}</Tag>;
  };

  const groupOptions = useMemo(
    () => (payload: OptionsPayload | undefined) => {
      if (!payload) return [];
      const toOpts = (rows: CredentialRow[], label: string) =>
        rows.map((r) => ({
          value: r.credential_id,
          label: `${label} · ${r.display_name}`,
        }));
      return [
        ...toOpts(
          payload.options.mine,
          t("skills.credentialGroupMine", "我的"),
        ),
        ...toOpts(
          payload.options.department,
          t("skills.credentialGroupDepartment", "部门"),
        ),
        ...toOpts(
          payload.options.company,
          t("skills.credentialGroupCompany", "公司"),
        ),
      ];
    },
    [t],
  );

  if (!requirements.length) return null;

  return (
    <section style={{ marginTop: 16 }}>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 8,
          marginBottom: 8,
        }}
      >
        <h4 style={{ margin: 0 }}>{t("skills.credentialSection", "凭证")}</h4>
        <Button
          type="text"
          size="small"
          icon={
            <RefreshCw size={13} className={loading ? "spinning" : undefined} />
          }
          onClick={() => void reload()}
        />
      </div>
      {requirements.map((req) => {
        const binding = bindingFor(req.id);
        const payload = candidates[req.id];
        const tpl = templates.find(
          (row) => row.template_id === req.template_ref,
        );
        const canCreate =
          tpl?.status === "active" &&
          tpl.consumer_types.includes("agent_skill") &&
          userCan(user, "credentials") &&
          (tpl.owner_type === "user" || userCan(user, "credential_templates"));
        return (
          <div
            key={req.id}
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              flexWrap: "wrap",
              padding: "6px 0",
            }}
          >
            <span style={{ minWidth: 120 }}>
              {tpl?.name || req.id}
              {req.required ? " *" : ""}
            </span>
            <span
              style={{ color: "var(--ant-color-text-tertiary)", fontSize: 12 }}
            >
              {tpl?.description || req.template_ref}
            </span>
            {statusTag(binding)}
            <Select
              size="small"
              style={{ minWidth: 220 }}
              placeholder={
                binding?.status === "active"
                  ? t("skills.credentialReplace", "选择其他凭证更换")
                  : t("skills.credentialPick", "选择凭证")
              }
              value={pending[req.id] || undefined}
              onOpenChange={(open) => {
                if (open) void loadCandidates(req);
              }}
              options={groupOptions(payload)}
              onChange={(v: string) =>
                setPending((prev) => ({ ...prev, [req.id]: v }))
              }
              disabled={savingReq === req.id}
            />
            {canCreate && (
              <Button
                size="small"
                icon={<Plus size={13} />}
                onClick={() => setCreating(req)}
              >
                {t("skills.createCredential")}
              </Button>
            )}
            {pending[req.id] && (
              <>
                <Button
                  type="primary"
                  size="small"
                  loading={savingReq === req.id}
                  onClick={() => void bind(req, pending[req.id])}
                >
                  {t("skills.confirmBinding")}
                </Button>
                <Button
                  size="small"
                  disabled={savingReq === req.id}
                  onClick={() =>
                    setPending((prev) => ({ ...prev, [req.id]: "" }))
                  }
                >
                  {t("common.cancel")}
                </Button>
              </>
            )}
            {binding && binding.status !== "revoked" ? (
              <Button
                type="text"
                size="small"
                danger
                icon={<Link2Off size={13} />}
                onClick={() => void unbind(binding)}
              >
                {t("skills.credentialUnbind", "解绑")}
              </Button>
            ) : null}
          </div>
        );
      })}
      {creating && selected && (
        <NewCredentialDrawer
          mode={{
            kind: "create",
            scope: selected.owner_type,
            template: selected,
          }}
          onClose={() => setCreating(null)}
          onSaved={(id) => {
            if (!id) return;
            void loadCandidates(creating);
            setPending((prev) => ({ ...prev, [creating.id]: id }));
          }}
        />
      )}
    </section>
  );
}
