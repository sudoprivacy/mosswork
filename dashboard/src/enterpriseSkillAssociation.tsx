import { useState } from "react";
import {
  Categories,
  matchesCategory,
  SkillSourceBadge,
  sourceLabel,
  type Skill,
  type SkillTab,
} from "./enterpriseSkillCatalog";

export function SkillAssociation({
  items,
  selected,
  onApply,
}: {
  items: Skill[];
  selected: string[];
  onApply: (refs: string[]) => void;
}) {
  const [tab, setTab] = useState<SkillTab>("installed");
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState(24);
  const chosen = new Set(selected);
  const rows = items.filter(
    (s) =>
      (matchesCategory(s, tab, chosen) ||
        (tab === "installed" &&
          /^(workspace-skill|expert-skill)\//.test(s.ref))) &&
      (s.name + " " + sourceLabel(s))
        .toLowerCase()
        .includes(query.trim().toLowerCase()),
  );
  return (
    <section className="skill-picker" aria-label="关联技能">
      <div className="skill-header">
        <h3>关联技能</h3>
        <span>已选 {selected.length} 项</span>
      </div>
      <Categories
        tab={tab}
        change={(t) => {
          setTab(t);
          setQuery("");
          setLimit(24);
        }}
      />
      <input
        type="search"
        className="field"
        aria-label="搜索关联技能"
        placeholder="搜索技能或来源"
        value={query}
        onChange={(e) => {
          setQuery(e.target.value);
          setLimit(24);
        }}
        onKeyDown={(e) => {
          if (e.key === "Enter") e.preventDefault();
        }}
      />
      <div className="skill-picks">
        {rows.slice(0, limit).map((s) => (
          <label key={s.ref} className="skill-pick">
            <input
              type="checkbox"
              checked={chosen.has(s.ref)}
              onChange={(e) =>
                onApply(
                  e.target.checked
                    ? [...selected, s.ref]
                    : selected.filter((ref) => ref !== s.ref),
                )
              }
            />
            <span>{s.name}</span>
            <SkillSourceBadge skill={s} />
          </label>
        ))}
        {!rows.length && (
          <p className="blank">
            {query
              ? "暂无匹配技能"
              : tab === "installed"
              ? "暂无已选或专家工作区技能"
              : "此分类暂无技能"}
          </p>
        )}
        {rows.length > limit && (
          <button
            className="btn small"
            type="button"
            onClick={() => setLimit(limit + 24)}
          >
            加载更多
          </button>
        )}
      </div>
    </section>
  );
}
