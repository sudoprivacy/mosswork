import { useEffect, useState, type ReactNode } from "react";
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

export const pageSize = 18;

export function useExtraResources<T extends Skill>(
  category: "workspace" | "connectors",
) {
  const [items, setItems] = useState<T[]>([]);
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState("");
  async function load() {
    setLoading(true);
    try {
      const response = await fetch("/api/resources/" + category);
      if (!response.ok) throw new Error();
      const data = await response.json();
      setItems(data.items);
      const unavailable = [...data.unavailable, ...data.unavailable_experts];
      setMessage(
        unavailable.length
          ? "暂不可用 · " + unavailable.join("、")
          : data.items.length
          ? ""
          : "暂无可用资源",
      );
    } catch {
      setMessage("资源加载失败，请重试。");
    } finally {
      setLoading(false);
    }
  }
  return {
    items,
    button: (
      <>
        <button
          type="button"
          className="btn small"
          disabled={loading}
          onClick={load}
        >
          {loading
            ? "加载中…"
            : category === "workspace"
            ? "读取工作区技能"
            : "读取连接器和工具"}
        </button>
        {message && <p role="status">{message}</p>}
      </>
    ),
  };
}

export function useMarketPage(
  enabled: boolean,
  page: number,
  query: string,
  kind: "skill" | "expert" = "skill",
) {
  const [result, setResult] = useState<{
    url: string;
    items: Skill[];
    more: boolean;
    error?: string;
  }>();
  const url = enabled
    ? "/api/resources/market?" +
      new URLSearchParams({
        kind,
        offset: String((page - 1) * pageSize),
        q: query.trim(),
      })
    : "";
  useEffect(() => {
    if (!url) return;
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const response = await fetch(url, { signal: controller.signal });
        if (response.status === 401) {
          location.assign("/auth/login");
          return;
        }
        if (!response.ok) throw new Error();
        const { items, more } = await response.json();
        if (!controller.signal.aborted) setResult({ url, items, more });
      } catch {
        if (!controller.signal.aborted)
          setResult({
            url,
            items: [],
            more: false,
            error: "资源市场加载失败，请刷新重试。",
          });
      }
    }, 200);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [url]);
  return result?.url === url ? result : undefined;
}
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
