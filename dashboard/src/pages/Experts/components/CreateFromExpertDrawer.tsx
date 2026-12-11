// dashboard/src/pages/Experts/components/CreateFromExpertDrawer.tsx
import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  Alert,
  Button,
  Collapse,
  Drawer,
  Form,
  Input,
  Select,
  Spin,
  Typography,
} from "antd";
import { message } from "@/utils/antdMessage";
import { useAgentThreadChat } from "../../../hooks/useAgentThreadChat";
import { extractText } from "../../Chat/hooks/useChat";

import { request } from "../../../api/request";
import {
  localExpertMarketApi,
  type LocalMarketExpert,
} from "../../../api/modules/localExpertMarket";
import { mossworkAgentsApi } from "../../../api/modules/mossworkAgents";
import {
  expertMarketApi,
  type MarketExpert,
} from "../../../api/modules/expertMarket";
import {
  publishedExpertsApi,
  type PublishedExpert,
} from "../../../api/modules/publishedExperts";
import { skillPackagesApi } from "../../../api/modules/skillPackages";
import type { SkillPackage } from "../../../api/types/skillPackage";
import { AgentAdvancedConfigFields } from "../../../components/AgentAdvancedConfigFields";
import ExpertColorPicker from "../../../components/ExpertColorPicker";
import AgentTrajectoryField from "./AgentTrajectoryField";
import { apiErrorMessage } from "../../../utils/apiError";
import {
  expertPaletteColor,
  parseStoredColor,
} from "../../../utils/expertColor";
import {
  DEFAULT_PALETTE,
  isCuratedPalette,
} from "../../../styles/themePalettes";
import {
  buildAgentRuntimeRequest,
  type AgentRuntimeFormValues,
} from "../../../utils/agentRuntimeConfig";
import { useAgentFormResources } from "../../../hooks/useAgentFormResources";
import { pickLocale } from "../../../utils/localizedText";
import {
  buildModelSelectOptions,
  defaultModelFromForm,
  MODEL_AUTO_VALUE,
} from "../../../utils/modelOptions";
import {
  CONVERSATION_MODES,
  DEFAULT_CONVERSATION_MODE,
  type ConversationMode,
} from "../../Chat/utils/conversationMode";
import type { ExpertSummary } from "./ExpertCard";
import {
  groupExpertFiles,
  type NamedFileContent,
  type SkillFileGroup,
  type SubagentFilePreview,
} from "./expertFileGroups";
import { metaForFile } from "./iconForName";
import {
  buildBackendSpec,
  DEFAULT_BACKEND,
  ensureBubblewrapAfterProbe,
  ensureBwrapMessage,
  ensureBwrapToastKind,
  probeRootDir,
  rootDirProbeMessage,
  shouldProbeRootDir,
  supportsHostSkillPackages,
  validatePathMappings,
  type PathMapping,
} from "./agentBackendForm";
import AgentBackendFields from "./AgentBackendFields";
import ExpertAvatarPicker from "./ExpertAvatarPicker";
import ExpertComposerDefaultsFields from "./ExpertComposerDefaultsFields";
import WelcomeConfig, { type WelcomeConfigRef } from "./WelcomeConfig";
import {
  normalizeQuickPrompts,
  serializeQuickPrompts,
  shouldWriteWelcomeManifest,
  type QuickPrompt,
} from "./welcomeManifest";
import FileEditModal from "./FileEditModal";
import SkillSourcePickerModal, {
  type PickedAgentSkill,
  type PickedHubSkill,
} from "./SkillSourcePickerModal";
import SubagentSourcePickerModal, {
  type PickedCatalogSubagent,
} from "./SubagentSourcePickerModal";
import {
  diffComposerFiles,
  ensurePromptFiles,
  removeComposerSkill,
  removeComposerSubagent,
  upsertComposerFile,
} from "./composerFiles";
import styles from "../index.module.less";
import configStyles from "../../../components/ConfigurationDrawer.module.less";

type FileContent = NamedFileContent;

interface ExpertDetail {
  file_contents?: FileContent[];
  welcome_message?: { zh?: string; en?: string };
  quick_prompts?: QuickPrompt[];
}

interface LocalReleasePreviewProps {
  configFiles: NamedFileContent[];
  skillGroups: SkillFileGroup[];
  subagentFiles: SubagentFilePreview[];
}

function LocalReleasePreview({
  configFiles,
  skillGroups,
  subagentFiles,
}: LocalReleasePreviewProps) {
  const { t } = useTranslation();
  const renderContent = (content: string) => (
    <pre className={styles.localReleaseContent}>{content}</pre>
  );

  return (
    <div className={styles.localReleasePreview}>
      <section className={styles.localReleaseSection}>
        <div className={styles.localReleaseSectionTitle}>
          {t("experts.mdFilesTitle")} ({configFiles.length})
        </div>
        <p className={styles.localReleaseHint}>
          {t("experts.localMarket.previewPromptHint")}
        </p>
        {configFiles.length === 0 ? (
          <div className={styles.localReleaseEmpty}>
            {t("experts.noWorkspaceFiles")}
          </div>
        ) : (
          <Collapse
            className={styles.localReleaseCards}
            items={configFiles.map((file) => {
              const meta = metaForFile(file.name, t);
              return {
                key: file.name,
                label: (
                  <div className={styles.localReleaseCardLabel}>
                    <div
                      className={styles.fileIcon}
                      style={{
                        color: meta.color,
                        background: `${meta.color}1a`,
                      }}
                    >
                      {meta.icon}
                    </div>
                    <div className={styles.fileMeta}>
                      <div className={styles.fileLabel}>{meta.label}</div>
                      <div className={styles.filePath}>{file.name}</div>
                    </div>
                  </div>
                ),
                children: renderContent(file.content),
              };
            })}
          />
        )}
      </section>
      <section className={styles.localReleaseSection}>
        <div className={styles.localReleaseSectionTitle}>
          {t("experts.skillFilesTitle", { count: skillGroups.length })}
        </div>
        <p className={styles.localReleaseHint}>
          {t("experts.localMarket.previewSkillHint")}
        </p>
        {skillGroups.length === 0 ? (
          <div className={styles.localReleaseEmpty}>
            {t("experts.noSkillFiles")}
          </div>
        ) : (
          <Collapse
            className={styles.localReleaseCards}
            items={skillGroups.map((group) => ({
              key: group.name,
              label: (
                <div className={styles.localReleaseCardLabel}>
                  <div className={styles.localReleaseEmoji} aria-hidden="true">
                    {group.emoji}
                  </div>
                  <div className={styles.fileMeta}>
                    <div className={styles.fileLabel}>{group.displayName}</div>
                    <div className={styles.filePath}>skills/{group.name}/</div>
                  </div>
                </div>
              ),
              children: (
                <div className={styles.localReleaseSkillDetail}>
                  {group.description ? (
                    <p className={styles.localReleaseDescription}>
                      {group.description}
                    </p>
                  ) : null}
                  <div className={styles.localReleaseFilesTitle}>
                    {t("experts.localMarket.previewFilesCount", {
                      count: group.files.length,
                    })}
                  </div>
                  <div className={styles.localReleaseFiles}>
                    {group.files.map((file) => (
                      <div key={file.name} className={styles.localReleaseFile}>
                        {file.name.replace(`skills/${group.name}/`, "")}
                      </div>
                    ))}
                  </div>
                </div>
              ),
            }))}
          />
        )}
      </section>
      <section className={styles.localReleaseSection}>
        <div className={styles.localReleaseSectionTitle}>
          {t("experts.subagentFilesTitle", { count: subagentFiles.length })}
        </div>
        <p className={styles.localReleaseHint}>
          {t("experts.localMarket.previewSubagentHint")}
        </p>
        {subagentFiles.length === 0 ? (
          <div className={styles.localReleaseEmpty}>
            {t("experts.localMarket.noBundledSubagents")}
          </div>
        ) : (
          <Collapse
            className={styles.localReleaseCards}
            items={subagentFiles.map((subagent) => ({
              key: subagent.slug,
              label: (
                <div className={styles.localReleaseCardLabel}>
                  <div className={styles.localReleaseEmoji} aria-hidden="true">
                    {subagent.emoji}
                  </div>
                  <div className={styles.fileMeta}>
                    <div className={styles.fileLabel}>{subagent.name}</div>
                    <div className={styles.filePath}>
                      agents/{subagent.slug}.md
                    </div>
                  </div>
                </div>
              ),
              children: (
                <>
                  {subagent.description ? (
                    <p className={styles.localReleaseDescription}>
                      {subagent.description}
                    </p>
                  ) : null}
                  {renderContent(subagent.file.content)}
                </>
              ),
            }))}
          />
        )}
      </section>
    </div>
  );
}

export type CreateFromTemplateSource =
  | { kind: "builtin"; expert: ExpertSummary }
  | { kind: "published"; expert: PublishedExpert }
  | { kind: "market"; expert: MarketExpert }
  | { kind: "local-market"; expert: LocalMarketExpert };

interface CreateFromExpertDrawerProps {
  open: boolean;
  source: CreateFromTemplateSource | null;
  lang: "zh" | "en";
  onClose: () => void;
  onCreated: (agentId: string, agentName: string) => void;
}

function sourceTitle(
  source: CreateFromTemplateSource,
  lang: "zh" | "en",
): string {
  if (source.kind === "builtin") {
    return pickLocale(source.expert.label, lang) || source.expert.id;
  }
  if (source.kind === "local-market")
    return `${source.expert.name} · v${source.expert.version}`;
  if (source.kind === "published") {
    return source.expert.name;
  }
  return pickLocale(source.expert.label, lang) || source.expert.slug;
}

function sourceDefaults(
  source: CreateFromTemplateSource,
  lang: "zh" | "en",
): {
  name: string;
  description: string;
  color: string | null;
  welcome_message: string;
} {
  if (source.kind === "local-market")
    return {
      name: source.expert.name,
      description: source.expert.description,
      color: null,
      welcome_message: "",
    };
  if (source.kind === "builtin") {
    return {
      name: pickLocale(source.expert.label, lang) || source.expert.id,
      description: pickLocale(source.expert.description, lang),
      color: source.expert.color ?? null,
      welcome_message: pickLocale(source.expert.welcome_message, lang),
    };
  }
  if (source.kind === "published") {
    return {
      name: source.expert.name,
      description: source.expert.description,
      color: source.expert.color ?? null,
      welcome_message: pickLocale(source.expert.welcome_message, lang),
    };
  }
  return {
    name: pickLocale(source.expert.label, lang) || source.expert.slug,
    description: pickLocale(source.expert.description, lang),
    color: source.expert.color ?? null,
    welcome_message: "",
  };
}

function warnComposerPartial(
  body: { hub_skill_errors?: string[]; copy_skill_errors?: string[] },
  t: (key: string, opts?: Record<string, string>) => string,
) {
  if (body.hub_skill_errors?.length) {
    message.warning(
      t("experts.hubSkillsPartial", {
        names: body.hub_skill_errors.join(", "),
      }),
    );
  }
  if (body.copy_skill_errors?.length) {
    message.warning(
      t("experts.copySkillsPartial", {
        names: body.copy_skill_errors.join(", "),
      }),
    );
  }
}

function sourceQuickPrompts(source: CreateFromTemplateSource): QuickPrompt[] {
  return source.kind === "local-market"
    ? []
    : normalizeQuickPrompts(source.expert.quick_prompts);
}

function sourceIcon(source: CreateFromTemplateSource | null): {
  iconUrl: string | null;
  iconName: string | null;
} {
  if (!source) return { iconUrl: null, iconName: null };
  if (source.kind === "local-market") {
    return {
      iconUrl: source.expert.icon_url ?? null,
      iconName: null,
    };
  }
  if (source.kind === "builtin") {
    return {
      iconUrl: source.expert.icon_url ?? null,
      iconName: source.expert.icon_name ?? null,
    };
  }
  if (source.kind === "published") {
    return {
      iconUrl: source.expert.icon_url ?? null,
      iconName: source.expert.icon_name,
    };
  }
  return {
    iconUrl: source.expert.icon_url ?? null,
    iconName: source.expert.icon_name ?? null,
  };
}

export default function CreateFromExpertDrawer({
  open,
  source,
  lang,
  onClose,
  onCreated,
}: CreateFromExpertDrawerProps) {
  const { t } = useTranslation();
  const [form] = Form.useForm<
    {
      name: string;
      description: string;
      agent_id?: string;
      welcome_message?: string;
      default_model: string;
      conversation_mode: ConversationMode;
      backend_choice: string;
      composite_default: string;
      root_dir?: string;
      skill_package_ids?: string[];
      knowledge_base_ids?: string[];
      mcp_servers?: string[];
      enable_trajectory?: boolean;
    } & AgentRuntimeFormValues
  >();
  const [submitting, setSubmitting] = useState(false);
  const [testAgentId, setTestAgentId] = useState<string | null>(null);
  const [testInput, setTestInput] = useState("");
  const [testResetKey, setTestResetKey] = useState(0);
  const testPanelRef = useRef<HTMLDivElement>(null);
  const testChat = useAgentThreadChat(testAgentId, testResetKey || false);

  useEffect(() => {
    if (open) return;
    setTestAgentId(null);
    setTestInput("");
    setTestResetKey(0);
  }, [open]);

  useEffect(() => {
    if (!testAgentId) return;
    requestAnimationFrame(
      () =>
        testPanelRef.current?.scrollIntoView({
          behavior: "smooth",
          block: "start",
        }),
    );
  }, [testAgentId]);

  const { models, modelsLoading, backends, backendsLoading } =
    useAgentFormResources(open && !!source);

  const [pathMappings, setPathMappings] = useState<PathMapping[]>([]);

  const [fileContents, setFileContents] = useState<FileContent[]>([]);
  const [originalFileContents, setOriginalFileContents] = useState<
    FileContent[]
  >([]);
  const [pendingHubSkills, setPendingHubSkills] = useState<PickedHubSkill[]>(
    [],
  );
  const [pendingCopySkills, setPendingCopySkills] = useState<
    { agent_id: string; slug: string }[]
  >([]);
  const [skillPickerOpen, setSkillPickerOpen] = useState(false);
  const [subagentPickerOpen, setSubagentPickerOpen] = useState(false);
  const [localEditPath, setLocalEditPath] = useState<string | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState(false);
  const fixedRelease = source?.kind === "local-market";
  const [skillPackages, setSkillPackages] = useState<SkillPackage[]>([]);
  const [skillPackagesLoading, setSkillPackagesLoading] = useState(false);
  const [colorPalette, setColorPalette] = useState<string>("rose");
  const [avatarFile, setAvatarFile] = useState<File | null>(null);
  const [avatarPreview, setAvatarPreview] = useState<string | null>(null);
  const [detailPrompts, setDetailPrompts] = useState<QuickPrompt[] | null>(
    null,
  );
  const [promptsSourceKey, setPromptsSourceKey] = useState("");
  const welcomeConfigRef = useRef<WelcomeConfigRef>(null);

  const backendChoice =
    Form.useWatch("backend_choice", form) ?? DEFAULT_BACKEND;
  const watchedRootDir = Form.useWatch("root_dir", form);
  const skillPackagesSupported = supportsHostSkillPackages({
    backendChoice,
    rootDir: watchedRootDir,
  });

  useEffect(() => {
    if (skillPackagesSupported) return;
    form.setFieldsValue({ skill_package_ids: [] });
  }, [skillPackagesSupported, form]);

  const sourceKey = useMemo(() => {
    if (!source) return "";
    if (source.kind === "local-market")
      return `local:${source.expert.version_id}`;
    if (source.kind === "builtin") return `builtin:${source.expert.id}`;
    if (source.kind === "published") return `published:${source.expert.id}`;
    return `market:${source.expert.slug}`;
  }, [source]);
  const listPrompts = useMemo(
    () => (source ? sourceQuickPrompts(source) : []),
    [source],
  );
  if (promptsSourceKey !== sourceKey) {
    setPromptsSourceKey(sourceKey);
    setDetailPrompts(null);
  }
  const templatePrompts = detailPrompts ?? listPrompts;

  useEffect(() => {
    if (!open || !source) return;
    let cancelled = false;

    setDetailError(false);
    setPathMappings([]);
    const defaults = sourceDefaults(source, lang);
    setColorPalette(parseStoredColor(defaults.color) ?? DEFAULT_PALETTE);
    setAvatarFile(null);
    setAvatarPreview((prev) => {
      if (prev) URL.revokeObjectURL(prev);
      return null;
    });
    form.setFieldsValue({
      name: defaults.name,
      description: defaults.description,
      agent_id: undefined,
      welcome_message: defaults.welcome_message,
      default_model: MODEL_AUTO_VALUE,
      conversation_mode: DEFAULT_CONVERSATION_MODE,
      backend_choice: DEFAULT_BACKEND,
      composite_default: DEFAULT_BACKEND,
      skill_package_ids: [],
      knowledge_base_ids: [],
      mcp_servers: [],
      enable_trajectory: true,
    });

    setPendingHubSkills([]);
    setPendingCopySkills([]);
    setLocalEditPath(null);
    setSubagentPickerOpen(false);
    setDetailPrompts(null);
    if (source.kind === "market") {
      setFileContents(ensurePromptFiles([]));
      setOriginalFileContents([]);
      setDetailLoading(false);
      return;
    }

    setDetailLoading(true);
    const detailRequest =
      source.kind === "local-market"
        ? localExpertMarketApi.detail(source.expert.version_id)
        : request<ExpertDetail>(
            source.kind === "builtin"
              ? `/experts/${encodeURIComponent(source.expert.id)}`
              : `/experts/published/${encodeURIComponent(source.expert.id)}`,
          );
    detailRequest
      .then((data) => {
        if (cancelled) return;
        const files = data.file_contents ?? [];
        setFileContents(
          source.kind === "local-market" ? files : ensurePromptFiles(files),
        );
        setOriginalFileContents(files);
        setDetailPrompts(normalizeQuickPrompts(data.quick_prompts));
        const welcome = data.welcome_message;
        const welcomeText =
          typeof welcome === "string"
            ? welcome
            : pickLocale(welcome ?? undefined, lang);
        if (welcomeText) {
          form.setFieldsValue({
            welcome_message: welcomeText,
          });
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setDetailError(true);
          message.error(
            apiErrorMessage(err, t("experts.localMarket.loadFailed"), t),
          );
          setFileContents([]);
          setOriginalFileContents([]);
        }
      })
      .finally(() => {
        if (!cancelled) setDetailLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [open, source, sourceKey, lang, form, t]);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setSkillPackagesLoading(true);
    skillPackagesApi
      .list()
      .then((packages) => {
        if (!cancelled) setSkillPackages(packages);
      })
      .catch(() => {
        if (!cancelled) setSkillPackages([]);
      })
      .finally(() => {
        if (!cancelled) setSkillPackagesLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open]);

  const handleCreate = async (forTesting = false) => {
    if (!source) return;
    const values = await form.validateFields();
    const stored = form.getFieldsValue(true) as {
      welcome_message?: string;
    };
    if (values.backend_choice === "composite") {
      const pathError = validatePathMappings(pathMappings, t);
      if (pathError) {
        message.error(pathError);
        return;
      }
    }
    if (shouldProbeRootDir(values.backend_choice, values.root_dir)) {
      const probe = await probeRootDir(values.root_dir ?? "/");
      if (!probe.ok) {
        message.error(
          `${rootDirProbeMessage(probe, t)}\n${t(
            "experts.rootDirProbe.guidance",
          )}`,
        );
        return;
      }
    }
    setSubmitting(true);
    let bwrapToast: { kind: "success" | "warning"; text: string } | null = null;
    try {
      if (shouldProbeRootDir(values.backend_choice, values.root_dir)) {
        const bwrap = await ensureBubblewrapAfterProbe();
        const kind = ensureBwrapToastKind(bwrap.status);
        if (kind !== "none") {
          bwrapToast = { kind, text: ensureBwrapMessage(bwrap, t) };
        }
      }

      const backendSpec = buildBackendSpec(
        values.backend_choice,
        values.composite_default ?? DEFAULT_BACKEND,
        pathMappings,
        values.root_dir,
      );

      const welcomeText = (stored.welcome_message ?? "").trim();
      const composerPatch = diffComposerFiles(
        originalFileContents,
        fileContents,
      );
      const welcomeSnap = welcomeConfigRef.current?.getSnapshot();
      const pageConfigPrompts =
        welcomeSnap &&
        shouldWriteWelcomeManifest(welcomeSnap.status, welcomeSnap.dirty)
          ? serializeQuickPrompts(welcomeSnap.data.quick_prompts)
          : undefined;
      const payload = {
        name: values.name,
        description: values.description || undefined,
        agent_id: values.agent_id?.trim() || undefined,
        default_model: defaultModelFromForm(values.default_model) ?? undefined,
        backend: backendSpec,
        skill_package_ids: skillPackagesSupported
          ? values.skill_package_ids ?? []
          : [],
        knowledge_base_ids: values.knowledge_base_ids ?? [],
        mcp_servers: values.mcp_servers ?? [],
        color: isCuratedPalette(colorPalette)
          ? expertPaletteColor(colorPalette)
          : colorPalette,
        ...(welcomeText ? { welcome_message: welcomeText } : {}),
        ...buildAgentRuntimeRequest(values),
        enable_trajectory: values.enable_trajectory === true,
        conversation_mode: values.conversation_mode,
        ...(composerPatch.file_overrides.length
          ? { file_overrides: composerPatch.file_overrides }
          : {}),
        ...(composerPatch.omit_files.length
          ? { omit_files: composerPatch.omit_files }
          : {}),
        ...(pendingHubSkills.length ? { hub_skills: pendingHubSkills } : {}),
        ...(pendingCopySkills.length ? { copy_skills: pendingCopySkills } : {}),
        ...(pageConfigPrompts !== undefined
          ? { quick_prompts: pageConfigPrompts }
          : {}),
      };

      let body: {
        agent_id: string;
        name: string;
        hub_skill_errors?: string[];
        copy_skill_errors?: string[];
      };
      if (testAgentId) {
        await request(`/agents/${encodeURIComponent(testAgentId)}`, {
          method: "PATCH",
          body: JSON.stringify({
            name: payload.name,
            description: payload.description ?? null,
            default_model: payload.default_model ?? null,
            color: payload.color ?? null,
            welcome_message: payload.welcome_message ?? "",
            skill_package_ids: payload.skill_package_ids,
            knowledge_base_ids: payload.knowledge_base_ids,
            mcp_servers: payload.mcp_servers,
            config: {
              backend: payload.backend,
              enable_trajectory: payload.enable_trajectory,
              conversation_mode: payload.conversation_mode,
              ...buildAgentRuntimeRequest(values),
            },
          }),
        });
        body = { agent_id: testAgentId, name: payload.name };
      } else if (source.kind === "builtin") {
        body = await request<{ agent_id: string; name: string }>(
          `/agents/from-expert/${encodeURIComponent(source.expert.id)}`,
          {
            method: "POST",
            body: JSON.stringify(payload),
          },
        );
      } else if (source.kind === "published") {
        body = await publishedExpertsApi.install(source.expert.id, payload);
      } else if (source.kind === "local-market") {
        body = await localExpertMarketApi.install(
          source.expert.version_id,
          payload,
        );
      } else {
        const created = await expertMarketApi.install(
          source.expert.slug,
          payload,
        );
        body = {
          agent_id: created.agent_id,
          name: created.name,
          hub_skill_errors: created.hub_skill_errors,
          copy_skill_errors: created.copy_skill_errors,
        };
        const enrichment = created.market?.welcome_enrichment;
        if (enrichment === "pending") {
          message.success(
            t("experts.marketCreateSuccessEnriching", { name: body.name }),
          );
        } else {
          message.success(
            t("experts.marketCreateSuccess", { name: body.name }),
          );
        }
      }

      if (source.kind !== "market") {
        message.success(t("experts.agentCreated", { name: body.name }));
      }
      warnComposerPartial(body, t);
      if (avatarFile) {
        try {
          await mossworkAgentsApi.uploadAvatar(body.agent_id, avatarFile);
        } catch {
          message.warning(t("experts.avatarUploadLater"));
        }
      }
      if (bwrapToast?.kind === "success") {
        message.success(bwrapToast.text);
      } else if (bwrapToast?.kind === "warning") {
        message.warning(bwrapToast.text);
      }
      if (forTesting) {
        setTestAgentId(body.agent_id);
        if (testAgentId) {
          await request(`/agents/${encodeURIComponent(testAgentId)}/reload`, {
            method: "POST",
          });
        }
        setTestResetKey((key) => key + 1);
        message.success(
          t("experts.savedReadyToTest", "配置已保存，可以开始测试"),
        );
      } else {
        setTestAgentId(null);
        setTestInput("");
        form.resetFields();
        onCreated(body.agent_id, body.name);
      }
    } catch (err) {
      message.error(apiErrorMessage(err, t("experts.createFailed"), t));
    } finally {
      setSubmitting(false);
    }
  };

  const addPathMapping = () =>
    setPathMappings((prev) => [...prev, { path: "", backend: "" }]);
  const removePathMapping = (index: number) =>
    setPathMappings((prev) => prev.filter((_, i) => i !== index));
  const updatePathMapping = (
    index: number,
    field: keyof PathMapping,
    value: string,
  ) =>
    setPathMappings((prev) =>
      prev.map((m, i) => (i === index ? { ...m, [field]: value } : m)),
    );

  const hasNoModels = !modelsLoading && models.length === 0;
  const modelOptions = buildModelSelectOptions(
    models,
    t("experts.defaultModelAuto"),
  );
  const createBlocked =
    submitting ||
    hasNoModels ||
    (fixedRelease && (detailLoading || detailError));

  const { configFiles, skillGroups, subagentFiles } =
    groupExpertFiles(fileContents);
  // Local market releases use the same grouped preview as built-in experts.
  // Their files remain read-only because the install API preserves the exact
  // published snapshot and rejects composer overrides.
  const showFilePreview = true;
  const selectedSkillSlugs = useMemo(() => {
    const slugs = new Set(skillGroups.map((group) => group.name));
    for (const skill of pendingHubSkills) slugs.add(skill.skill_name);
    for (const skill of pendingCopySkills) slugs.add(skill.slug);
    return slugs;
  }, [pendingCopySkills, pendingHubSkills, skillGroups]);

  const localEditFile = localEditPath
    ? fileContents.find((file) => file.name === localEditPath) ?? null
    : null;

  const handlePickHubSkill = (skill: PickedHubSkill) => {
    setPendingHubSkills((prev) =>
      prev.some((item) => item.skill_name === skill.skill_name)
        ? prev
        : [...prev, skill],
    );
  };

  const handlePickAgentSkill = (skill: PickedAgentSkill) => {
    setPendingCopySkills((prev) =>
      prev.some((item) => item.slug === skill.slug)
        ? prev
        : [...prev, { agent_id: skill.agent_id, slug: skill.slug }],
    );
    setFileContents((prev) =>
      upsertComposerFile(prev, {
        name: `skills/${skill.slug}/SKILL.md`,
        content: skill.content,
      }),
    );
  };

  const handlePickCatalogSubagent = (subagent: PickedCatalogSubagent) => {
    setFileContents((prev) =>
      upsertComposerFile(prev, {
        name: `agents/${subagent.slug}.md`,
        content: subagent.content,
      }),
    );
  };

  const selectedSubagentSlugs = useMemo(
    () => new Set(subagentFiles.map((item) => item.slug)),
    [subagentFiles],
  );

  const title = source
    ? t("experts.createDrawerTitle", {
        name: sourceTitle(source, lang),
      })
    : "";
  const handleClose = () => {
    setTestAgentId(null);
    setTestInput("");
    onClose();
  };

  return (
    <Drawer
      rootClassName={`${styles.expertConfigDrawer} ${configStyles.drawer}`}
      open={open}
      title={title}
      width="min(1280px, calc(100vw - 32px))"
      onClose={handleClose}
      destroyOnHidden
      footer={
        <div className={styles.drawerFooter}>
          <button className={styles.drawerCancelBtn} onClick={handleClose}>
            {t("common.cancel")}
          </button>
          <button
            className={styles.drawerTestBtn}
            onClick={() => void handleCreate(true)}
            disabled={createBlocked || submitting}
          >
            {t("experts.saveAndTest", "保存配置并测试")}
          </button>
          <button
            className={styles.drawerSaveBtn}
            onClick={() => void handleCreate()}
            disabled={createBlocked}
            title={hasNoModels ? t("experts.noModelsWarning") : undefined}
          >
            {submitting ? t("experts.creating") : t("common.create")}
          </button>
        </div>
      }
    >
      {hasNoModels && (
        <Alert
          type="warning"
          showIcon
          message={t("experts.noModelsWarning")}
          action={
            <a href="/admin/models" style={{ whiteSpace: "nowrap" }}>
              {t("experts.goToAdmin")}
            </a>
          }
          style={{ marginBottom: 16 }}
        />
      )}

      {fixedRelease && (
        <Alert
          type="info"
          showIcon
          message={t("experts.localMarket.locked")}
          style={{ marginBottom: 16 }}
        />
      )}
      <div
        className={
          testAgentId
            ? styles.createExpertLayoutActive
            : styles.createExpertLayout
        }
      >
        <div className={styles.createExpertConfigPane}>
          <section className={configStyles.section}>
            <h3 className={configStyles.sectionTitle}>
              {t("experts.basicInfo")}
            </h3>
            <Form form={form} layout="vertical" size="middle">
              <Form.Item
                name="name"
                label={t("experts.agentName")}
                rules={[
                  { required: true, message: t("experts.pleaseEnterName") },
                ]}
              >
                <Input />
              </Form.Item>

              <Form.Item
                name="agent_id"
                label={t("experts.customIdLabel")}
                extra={t("experts.customIdHint")}
                rules={[
                  {
                    validator: (_: unknown, value: string | undefined) => {
                      const v = value?.trim() ?? "";
                      if (!v) return Promise.resolve();
                      if (
                        !/^[a-zA-Z0-9][a-zA-Z0-9_-]{1,62}[a-zA-Z0-9]$/.test(v)
                      ) {
                        return Promise.reject(
                          new Error(t("experts.customIdInvalid")),
                        );
                      }
                      if (
                        ["api", "admin", "agents", "experts"].includes(
                          v.toLowerCase(),
                        )
                      ) {
                        return Promise.reject(
                          new Error(t("experts.customIdReserved", { id: v })),
                        );
                      }
                      return Promise.resolve();
                    },
                  },
                ]}
              >
                <Input
                  placeholder={t("experts.customIdPlaceholder")}
                  allowClear
                />
              </Form.Item>

              <Form.Item
                name="description"
                label={t("experts.agentDescription")}
              >
                <Input.TextArea rows={2} />
              </Form.Item>

              <Form.Item
                name="welcome_message"
                label={t("experts.welcomeMessageTitle")}
                extra={t("experts.createWelcomeHint")}
              >
                <Input.TextArea
                  rows={2}
                  placeholder={t("experts.welcomeMessagePlaceholder")}
                />
              </Form.Item>

              <Collapse
                ghost
                items={[
                  {
                    key: "pageConfig",
                    label: t("experts.pageConfigTitle"),
                    children:
                      detailLoading && templatePrompts.length === 0 ? (
                        <div className={styles.welcomeConfigLoading}>
                          {t("common.loading")}
                        </div>
                      ) : (
                        <WelcomeConfig
                          key={sourceKey}
                          ref={welcomeConfigRef}
                          initialPrompts={templatePrompts}
                          disabled={detailLoading || submitting}
                        />
                      ),
                  },
                ]}
              />

              <Form.Item label={t("experts.avatar")}>
                <ExpertAvatarPicker
                  iconUrl={avatarPreview ?? sourceIcon(source).iconUrl}
                  iconName={sourceIcon(source).iconName}
                  color={
                    isCuratedPalette(colorPalette)
                      ? expertPaletteColor(colorPalette)
                      : colorPalette
                  }
                  disabled={submitting}
                  onPick={(file) => {
                    setAvatarFile(file);
                    setAvatarPreview((prev) => {
                      if (prev) URL.revokeObjectURL(prev);
                      return URL.createObjectURL(file);
                    });
                  }}
                  onRemove={
                    avatarPreview
                      ? () => {
                          setAvatarFile(null);
                          setAvatarPreview((prev) => {
                            if (prev) URL.revokeObjectURL(prev);
                            return null;
                          });
                        }
                      : undefined
                  }
                />
              </Form.Item>

              <Form.Item
                label={t("experts.color")}
                extra={t("experts.colorHint")}
              >
                <ExpertColorPicker
                  value={colorPalette}
                  onChange={setColorPalette}
                />
              </Form.Item>

              <Form.Item
                name="conversation_mode"
                label={t("experts.defaultModeLabel")}
                tooltip={t("experts.defaultModeHint")}
                initialValue={DEFAULT_CONVERSATION_MODE}
              >
                <Select
                  options={CONVERSATION_MODES.map((mode) => ({
                    value: mode,
                    label: t(`chat.conversationMode.${mode}`),
                  }))}
                />
              </Form.Item>

              <Form.Item
                name="default_model"
                label={t("experts.defaultModelLabel")}
                initialValue={MODEL_AUTO_VALUE}
              >
                <Select
                  loading={modelsLoading}
                  options={modelOptions}
                  placeholder={t("experts.defaultModelPlaceholder")}
                  showSearch
                  filterOption={(input, opt) =>
                    ((opt?.label as string) ?? "")
                      .toLowerCase()
                      .includes(input.toLowerCase())
                  }
                />
              </Form.Item>

              <AgentBackendFields
                backends={backends}
                backendsLoading={backendsLoading}
                backendChoice={backendChoice}
                pathMappings={pathMappings}
                rootDirMode="create"
                onAddPathMapping={addPathMapping}
                onRemovePathMapping={removePathMapping}
                onUpdatePathMapping={updatePathMapping}
              />
              <AgentTrajectoryField />

              <Form.Item
                name="skill_package_ids"
                label={t("experts.skillPackagesLabel")}
                extra={
                  fixedRelease
                    ? t("experts.localMarket.locked")
                    : skillPackagesSupported
                    ? t("experts.skillPackagesHint")
                    : t("experts.skillPackagesUnsupportedHint")
                }
              >
                <Select
                  mode="multiple"
                  allowClear
                  disabled={fixedRelease || !skillPackagesSupported}
                  loading={skillPackagesLoading}
                  options={skillPackages.map((pack) => ({
                    value: pack.id,
                    label: pack.name,
                  }))}
                  placeholder={t("experts.skillPackagesPlaceholder")}
                />
              </Form.Item>
              <ExpertComposerDefaultsFields />

              <Collapse
                ghost
                items={[
                  {
                    key: "advanced",
                    label: t("experts.advancedOptions"),
                    children: <AgentAdvancedConfigFields />,
                  },
                ]}
              />
            </Form>
          </section>

          {showFilePreview &&
            (detailLoading ? (
              <div style={{ textAlign: "center", padding: "16px 0" }}>
                <Spin size="small" />
              </div>
            ) : fixedRelease ? (
              <LocalReleasePreview
                configFiles={configFiles}
                skillGroups={skillGroups}
                subagentFiles={subagentFiles}
              />
            ) : (
              <Collapse
                ghost
                className={styles.drawerCollapse}
                defaultActiveKey={["configFiles", "skills", "subagents"]}
                style={{ marginTop: 8, width: "100%" }}
                items={[
                  {
                    key: "configFiles",
                    label: t("experts.mdFilesTitle"),
                    children: (
                      <>
                        <p
                          style={{
                            fontSize: 12,
                            color: "var(--fn-text-tertiary)",
                            margin: "0 0 8px",
                          }}
                        >
                          {fixedRelease
                            ? t("experts.localMarket.locked")
                            : t("experts.mdFilesEditHint")}
                        </p>
                        {configFiles.length === 0 ? (
                          <div
                            style={{
                              fontSize: 13,
                              color: "var(--fn-text-tertiary)",
                              padding: "4px 0",
                            }}
                          >
                            {t("experts.noWorkspaceFiles")}
                          </div>
                        ) : (
                          <Collapse
                            size="small"
                            items={configFiles.map((f) => {
                              const meta = metaForFile(f.name, t);
                              return {
                                key: f.name,
                                label: (
                                  <span
                                    style={{
                                      display: "inline-flex",
                                      alignItems: "baseline",
                                      gap: 8,
                                    }}
                                  >
                                    <span style={{ fontWeight: 500 }}>
                                      {meta.label}
                                    </span>
                                    <span
                                      style={{
                                        fontSize: 11,
                                        color:
                                          "var(--fn-text-quaternary, var(--fn-text-tertiary))",
                                      }}
                                    >
                                      {f.name}
                                    </span>
                                  </span>
                                ),
                                extra: fixedRelease ? undefined : (
                                  <Button
                                    type="link"
                                    size="small"
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      setLocalEditPath(f.name);
                                    }}
                                  >
                                    {t("experts.editFile")}
                                  </Button>
                                ),
                                children: (
                                  <pre
                                    style={{
                                      fontSize: 12,
                                      maxHeight: 200,
                                      overflowY: "auto",
                                      background:
                                        "var(--fn-bg-secondary, #f5f5f5)",
                                      padding: 8,
                                      borderRadius: 4,
                                      margin: 0,
                                      whiteSpace: "pre-wrap",
                                      wordBreak: "break-word",
                                    }}
                                  >
                                    {f.content}
                                  </pre>
                                ),
                              };
                            })}
                          />
                        )}
                      </>
                    ),
                  },
                  {
                    key: "skills",
                    label: (
                      <div
                        style={{
                          display: "flex",
                          justifyContent: "space-between",
                          alignItems: "center",
                          width: "100%",
                        }}
                      >
                        <span>
                          {t("experts.skillFilesTitle", {
                            count: skillGroups.length + pendingHubSkills.length,
                          })}
                        </span>
                        {!fixedRelease && (
                          <Button
                            type="link"
                            size="small"
                            style={{ padding: 0, height: "auto" }}
                            onClick={(e) => {
                              e.stopPropagation();
                              setSkillPickerOpen(true);
                            }}
                          >
                            {t("experts.addSkill")}
                          </Button>
                        )}
                      </div>
                    ),
                    children: (
                      <>
                        <p
                          style={{
                            fontSize: 12,
                            color: "var(--fn-text-tertiary)",
                            margin: "0 0 8px",
                          }}
                        >
                          {fixedRelease
                            ? t("experts.localMarket.locked")
                            : t("experts.skillFilesEditHint")}
                        </p>
                        {skillGroups.length === 0 &&
                        pendingHubSkills.length === 0 ? (
                          <div
                            style={{
                              fontSize: 13,
                              color: "var(--fn-text-tertiary)",
                              padding: "4px 0",
                            }}
                          >
                            {t("experts.noSkillFiles")}
                          </div>
                        ) : (
                          <Collapse
                            size="small"
                            items={skillGroups.map((group) => ({
                              key: group.name,
                              label: (
                                <span
                                  style={{
                                    display: "inline-flex",
                                    alignItems: "baseline",
                                    gap: 8,
                                  }}
                                >
                                  <span style={{ fontWeight: 500 }}>
                                    {group.emoji} {group.displayName}
                                  </span>
                                  <span
                                    style={{
                                      fontSize: 11,
                                      color:
                                        "var(--fn-text-quaternary, var(--fn-text-tertiary))",
                                    }}
                                  >
                                    skills/{group.name}/
                                  </span>
                                </span>
                              ),
                              extra: fixedRelease ? undefined : (
                                <Button
                                  type="link"
                                  size="small"
                                  danger
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    setFileContents((prev) =>
                                      removeComposerSkill(prev, group.name),
                                    );
                                    setPendingCopySkills((prev) =>
                                      prev.filter(
                                        (item) => item.slug !== group.name,
                                      ),
                                    );
                                  }}
                                >
                                  {t("common.delete")}
                                </Button>
                              ),
                              children: (
                                <>
                                  {group.description ? (
                                    <p
                                      style={{
                                        fontSize: 12,
                                        color: "var(--fn-text-secondary)",
                                        margin: "0 0 8px",
                                      }}
                                    >
                                      {group.description}
                                    </p>
                                  ) : null}
                                  <Collapse
                                    size="small"
                                    items={group.files.map((f) => {
                                      const skillBasename = f.name.replace(
                                        `skills/${group.name}/`,
                                        "",
                                      );
                                      const skillMeta = metaForFile(
                                        skillBasename,
                                        t,
                                      );
                                      return {
                                        key: f.name,
                                        label: (
                                          <span
                                            style={{
                                              display: "inline-flex",
                                              alignItems: "baseline",
                                              gap: 8,
                                            }}
                                          >
                                            <span style={{ fontWeight: 500 }}>
                                              {skillMeta.label}
                                            </span>
                                            <span
                                              style={{
                                                fontSize: 11,
                                                color:
                                                  "var(--fn-text-quaternary, var(--fn-text-tertiary))",
                                              }}
                                            >
                                              {skillBasename}
                                            </span>
                                          </span>
                                        ),
                                        extra: fixedRelease ? undefined : (
                                          <Button
                                            type="link"
                                            size="small"
                                            onClick={(e) => {
                                              e.stopPropagation();
                                              setLocalEditPath(f.name);
                                            }}
                                          >
                                            {t("experts.editFile")}
                                          </Button>
                                        ),
                                        children: (
                                          <pre
                                            style={{
                                              fontSize: 12,
                                              maxHeight: 200,
                                              overflowY: "auto",
                                              background:
                                                "var(--fn-bg-secondary, #f5f5f5)",
                                              padding: 8,
                                              borderRadius: 4,
                                              margin: 0,
                                              whiteSpace: "pre-wrap",
                                              wordBreak: "break-word",
                                            }}
                                          >
                                            {f.content}
                                          </pre>
                                        ),
                                      };
                                    })}
                                  />
                                </>
                              ),
                            }))}
                          />
                        )}
                        {pendingHubSkills.length > 0 ? (
                          <div
                            className={styles.fileList}
                            style={{ marginTop: 8 }}
                          >
                            {pendingHubSkills.map((skill) => (
                              <div
                                key={skill.skill_name}
                                className={styles.fileItem}
                              >
                                <div className={styles.fileItemMain}>
                                  <div className={styles.fileMeta}>
                                    <div className={styles.fileLabel}>
                                      {skill.display_name || skill.skill_name}
                                    </div>
                                    <div className={styles.filePath}>
                                      {t("experts.hubSkillPending")}
                                    </div>
                                  </div>
                                </div>
                                <Button
                                  type="link"
                                  size="small"
                                  danger
                                  onClick={() =>
                                    setPendingHubSkills((prev) =>
                                      prev.filter(
                                        (item) =>
                                          item.skill_name !== skill.skill_name,
                                      ),
                                    )
                                  }
                                >
                                  {t("common.delete")}
                                </Button>
                              </div>
                            ))}
                          </div>
                        ) : null}
                      </>
                    ),
                  },
                  {
                    key: "subagents",
                    label: (
                      <div
                        style={{
                          display: "flex",
                          justifyContent: "space-between",
                          alignItems: "center",
                          width: "100%",
                        }}
                      >
                        <span>
                          {t("experts.subagentFilesTitle", {
                            count: subagentFiles.length,
                          })}
                        </span>
                        {!fixedRelease && (
                          <Button
                            type="link"
                            size="small"
                            style={{ padding: 0, height: "auto" }}
                            onClick={(e) => {
                              e.stopPropagation();
                              setSubagentPickerOpen(true);
                            }}
                          >
                            {t("experts.addSubagent")}
                          </Button>
                        )}
                      </div>
                    ),
                    children: (
                      <>
                        <p
                          style={{
                            fontSize: 12,
                            color: "var(--fn-text-tertiary)",
                            margin: "0 0 8px",
                          }}
                        >
                          {fixedRelease
                            ? t("experts.localMarket.locked")
                            : t("experts.subagentFilesEditHint")}
                        </p>
                        {subagentFiles.length === 0 ? (
                          <div
                            style={{
                              fontSize: 13,
                              color: "var(--fn-text-tertiary)",
                              padding: "4px 0",
                            }}
                          >
                            {t("experts.noSubagentFiles")}
                          </div>
                        ) : (
                          <Collapse
                            size="small"
                            items={subagentFiles.map((subagent) => ({
                              key: subagent.slug,
                              label: (
                                <span
                                  style={{
                                    display: "inline-flex",
                                    alignItems: "baseline",
                                    gap: 8,
                                  }}
                                >
                                  <span style={{ fontWeight: 500 }}>
                                    {subagent.emoji} {subagent.name}
                                  </span>
                                  <span
                                    style={{
                                      fontSize: 11,
                                      color:
                                        "var(--fn-text-quaternary, var(--fn-text-tertiary))",
                                    }}
                                  >
                                    agents/{subagent.slug}.md
                                  </span>
                                </span>
                              ),
                              extra: fixedRelease ? undefined : (
                                <span
                                  style={{ display: "inline-flex", gap: 4 }}
                                >
                                  <Button
                                    type="link"
                                    size="small"
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      setLocalEditPath(subagent.file.name);
                                    }}
                                  >
                                    {t("experts.editFile")}
                                  </Button>
                                  <Button
                                    type="link"
                                    size="small"
                                    danger
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      setFileContents((prev) =>
                                        removeComposerSubagent(
                                          prev,
                                          subagent.slug,
                                        ),
                                      );
                                    }}
                                  >
                                    {t("common.delete")}
                                  </Button>
                                </span>
                              ),
                              children: (
                                <>
                                  {subagent.description ? (
                                    <p
                                      style={{
                                        fontSize: 12,
                                        color: "var(--fn-text-secondary)",
                                        margin: "0 0 8px",
                                      }}
                                    >
                                      {subagent.description}
                                    </p>
                                  ) : null}
                                  <pre
                                    style={{
                                      fontSize: 12,
                                      maxHeight: 200,
                                      overflowY: "auto",
                                      background:
                                        "var(--fn-bg-secondary, #f5f5f5)",
                                      padding: 8,
                                      borderRadius: 4,
                                      margin: 0,
                                      whiteSpace: "pre-wrap",
                                      wordBreak: "break-word",
                                    }}
                                  >
                                    {subagent.file.content}
                                  </pre>
                                </>
                              ),
                            }))}
                          />
                        )}
                      </>
                    ),
                  },
                ]}
              />
            ))}
        </div>
        {testAgentId ? (
          <div className={styles.createExpertTestPanel} ref={testPanelRef}>
            <div className={styles.createExpertTestHeader}>
              <Typography.Title level={5} style={{ marginTop: 0 }}>
                {t("experts.effectTest", "效果测试")}
              </Typography.Title>
              <Button
                type="link"
                size="small"
                onClick={() => setTestResetKey((key) => key + 1)}
              >
                {t("experts.clearTestConversation", "清空对话")}
              </Button>
            </div>
            <div className={styles.createExpertTestMessages}>
              {testChat.bootError ? (
                <Alert type="error" showIcon message={testChat.bootError} />
              ) : null}
              {testChat.messages.map((item) => {
                const text = extractText(item.content).trim();
                if (!text) return null;
                return (
                  <div
                    key={item.id}
                    style={{
                      marginBottom: 8,
                      textAlign: item.role === "user" ? "right" : "left",
                    }}
                  >
                    <span
                      style={{
                        display: "inline-block",
                        padding: "6px 10px",
                        borderRadius: 8,
                        background:
                          item.role === "user"
                            ? isCuratedPalette(colorPalette)
                              ? expertPaletteColor(colorPalette)
                              : colorPalette
                            : "transparent",
                      }}
                    >
                      {text}
                    </span>
                  </div>
                );
              })}
              {testChat.booting ? <Spin size="small" /> : null}
            </div>
            <Input.Search
              disabled={
                !testChat.threadId || submitting || !!testChat.bootError
              }
              value={testInput}
              onChange={(event) => setTestInput(event.target.value)}
              placeholder={t(
                "experts.testPlaceholder",
                "输入消息测试 Agent 回复",
              )}
              enterButton={t("common.send", "发送")}
              loading={testChat.isStreaming}
              onSearch={(value) => {
                if (
                  !value.trim() ||
                  !testChat.threadId ||
                  submitting ||
                  testChat.isStreaming
                )
                  return;
                testChat.send(value);
                setTestInput("");
              }}
            />
          </div>
        ) : null}
      </div>
      <SkillSourcePickerModal
        open={skillPickerOpen}
        excludeSlugs={selectedSkillSlugs}
        onClose={() => setSkillPickerOpen(false)}
        onPickHub={handlePickHubSkill}
        onPickAgentSkill={handlePickAgentSkill}
      />
      <SubagentSourcePickerModal
        open={subagentPickerOpen}
        excludeSlugs={selectedSubagentSlugs}
        onClose={() => setSubagentPickerOpen(false)}
        onPick={handlePickCatalogSubagent}
      />
      <FileEditModal
        open={!!localEditPath}
        filePath={localEditPath}
        localValue={localEditFile?.content ?? ""}
        onClose={() => setLocalEditPath(null)}
        onSaved={() => undefined}
        onLocalSave={(content) => {
          if (!localEditPath) return;
          setFileContents((prev) =>
            upsertComposerFile(prev, { name: localEditPath, content }),
          );
        }}
      />
    </Drawer>
  );
}
