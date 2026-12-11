// dashboard/src/pages/Experts/components/ExpertCard.tsx
import { memo } from "react";
import { useTranslation } from "react-i18next";
import { ArrowUpRight, CheckCircle } from "lucide-react";
import { pickLocale } from "../../../utils/localizedText";
import { ExpertIcon, resolveExpertAvatarUrl } from "./iconForName";
import type { QuickPrompt } from "./welcomeManifest";
import styles from "../index.module.less";

export interface ExpertSummary {
  id: string;
  label: { zh?: string; en?: string };
  description: { zh?: string; en?: string };
  welcome_message?: { zh?: string; en?: string };
  quick_prompts?: QuickPrompt[];
  icon_name?: string | null;
  icon_url?: string | null;
  color?: string | null;
  files?: string[];
  task_examples?: { zh?: string[]; en?: string[] } | null;
}

interface ExpertCardProps {
  expert: ExpertSummary;
  lang: "zh" | "en";
  isInstalled: boolean;
  onCreate: (expert: ExpertSummary) => void;
}

export const ExpertCard = memo(function ExpertCard({
  expert,
  lang,
  isInstalled,
  onCreate,
}: ExpertCardProps) {
  const { t } = useTranslation();
  const label = pickLocale(expert.label, lang) || expert.id;
  const desc = pickLocale(expert.description, lang);
  const accent = expert.color || "var(--fn-color-brand)";
  const portraitUrl = resolveExpertAvatarUrl(expert.icon_url);
  const hasPortrait = Boolean(portraitUrl);

  return (
    <button
      type="button"
      className={styles.expertLibraryEntry}
      onClick={() => onCreate(expert)}
      style={
        {
          "--expert-accent": accent,
        } as React.CSSProperties
      }
    >
      <div
        className={`${styles.agentCardIcon} ${
          hasPortrait ? styles.agentCardPortrait : ""
        }`}
        style={
          hasPortrait
            ? undefined
            : {
                color: accent,
                background: `${accent}18`,
              }
        }
      >
        <ExpertIcon
          iconUrl={portraitUrl}
          iconName={expert.icon_name}
          size={hasPortrait ? 44 : 28}
        />
      </div>
      <div className={styles.expertLibraryBody}>
        <div className={styles.agentCardName}>{label}</div>
        <div className={styles.expertLibraryDescription}>
          {desc || "\u00a0"}
        </div>
      </div>
      <div className={styles.expertLibraryAction}>
        {isInstalled && (
          <div className={styles.expertInstalledLabel}>
            <CheckCircle size={12} />
            {t("experts.installedBadge")}
          </div>
        )}
        <span className={styles.expertLibraryCreate}>
          {t("experts.createFromTemplate")}
          <ArrowUpRight size={16} aria-hidden />
        </span>
      </div>
    </button>
  );
});
