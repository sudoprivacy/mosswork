import { useState, type ReactNode } from "react";
import { Blocks, Package, Sparkles, Store } from "lucide-react";
export type SkillTab = "installed" | "builtin" | "market" | "packages";
export const skillTabs = [
  { key: "installed", labelKey: "已安装技能", icon: Sparkles },
  { key: "builtin", labelKey: "内置技能", icon: Blocks },
  { key: "market", labelKey: "资源市场", icon: Store },
  { key: "packages", labelKey: "技能包", icon: Package },
] as const;
export function ResourceIcon({
  src,
  kind,
  children,
}: {
  src?: string;
  kind?: string;
  children: ReactNode;
}) {
  const [failed, setFailed] = useState("");
  return (
    <span className="resource-icon" data-kind={kind}>
      {src && failed !== src ? (
        <img src={src} alt="" loading="lazy" onError={() => setFailed(src)} />
      ) : (
        children
      )}
    </span>
  );
}
export type SkillSource = { ref: string; group: string };
export function sourceLabel(skill: SkillSource) {
  if (skill.ref.startsWith("builtin/")) return "内置技能";
  if (skill.ref.startsWith("package/")) return "技能包 · " + skill.group;
  if (skill.ref.startsWith("market-skill/")) return "资源市场";
  if (skill.ref.startsWith("expert-skill/")) return "专家模板 · " + skill.group;
  return skill.group;
}
export function SkillSourceBadge({ skill }: { skill: SkillSource }) {
  const kind = skill.ref.split("/", 1)[0];
  const Icon =
    kind === "package"
      ? Package
      : kind === "builtin"
      ? Blocks
      : kind === "market-skill"
      ? Store
      : Sparkles;
  return (
    <span className="skill-source" data-source={kind}>
      <Icon size={12} aria-hidden="true" />
      {sourceLabel(skill)}
    </span>
  );
}

export function Categories({
  tab,
  change,
}: {
  tab: SkillTab;
  change: (tab: SkillTab) => void;
}) {
  return (
    <div className="skill-filters" role="group" aria-label="技能分类">
      {skillTabs.map(({ key, labelKey, icon: Icon }) => (
        <button
          key={key}
          type="button"
          aria-pressed={tab === key}
          onClick={() => change(key)}
        >
          <Icon size={14} />
          {labelKey}
        </button>
      ))}
    </div>
  );
}
export type Skill = SkillSource & {
  name: string;
  version?: string;
  missing?: boolean;
  icon_url?: string;
  slug?: string;
  description?: string;
};
export function matchesCategory(
  skill: Skill,
  tab: SkillTab,
  selected: Set<string>,
) {
  if (tab === "builtin") return skill.ref.startsWith("builtin/");
  if (tab === "market") return skill.ref.startsWith("market-skill/");
  if (tab === "packages") return skill.ref.startsWith("package/");
  return selected.has(skill.ref);
}
