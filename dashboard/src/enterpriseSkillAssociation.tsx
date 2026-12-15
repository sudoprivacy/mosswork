import { useState } from "react";
import {
  Categories,
  matchesCategory,
  useMarketPage,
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
  onApply: (refs: string[], added?: Skill) => void;
}) {
  const [tab, setTab] = useState<SkillTab>("installed");
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState(24);
  const [page, setPage] = useState(1);
  const market = useMarketPage(tab === "market", page, query);
  const chosen = new Set(selected);
  const rows =
    tab === "market"
      ? market?.items ?? []
      : items.filter(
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
          setPage(1);
          setQuery("");
          setLimit(24);
        }}
      />
      <input
        type="search"
        className="field"
        aria-label="搜索关联技能"
        placeholder="搜索技能或来源"
        maxLength={200}
        value={query}
        onChange={(e) => {
          setQuery(e.target.value);
          setPage(1);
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
                  e.target.checked ? s : undefined,
                )
              }
            />
            <span>{s.name}</span>
            <SkillSourceBadge skill={s} />
          </label>
        ))}
        {tab === "market" && (!market || market.error) ? (
          <p role="status">{market?.error || "正在加载资源市场…"}</p>
        ) : (
          !rows.length && (
            <p className="blank">
              {query
                ? "暂无匹配技能"
                : tab === "installed"
                ? "暂无已选或专家工作区技能"
                : "此分类暂无技能"}
            </p>
          )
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
      {tab === "market" && (page > 1 || market?.more) && (
        <nav className="resource-pages" aria-label="关联技能分页">
          <button
            type="button"
            className="btn small"
            disabled={page === 1}
            onClick={() => setPage(page - 1)}
          >
            上一页
          </button>
          <span>第 {page} 页</span>
          <button
            type="button"
            className="btn small"
            disabled={!market?.more}
            onClick={() => setPage(page + 1)}
          >
            下一页
          </button>
        </nav>
      )}
    </section>
  );
}
