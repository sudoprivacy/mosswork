import { useState, useRef } from "react";
import { File, Plus, X, Search, Trash2, Files } from "lucide-react";
import {
  pageSize,
  useMarketPage,
  type Skill,
  sourceLabel,
} from "./enterpriseSkillCatalog";

export type Kind = "skill" | "expert" | "connector" | "tool";
export type Choice = Skill & { kind: Kind };
const names = {
  skill: "技能",
  expert: "专家",
  connector: "连接器",
  tool: "工具",
};
function Selected({
  items,
  remove,
}: {
  items: Choice[];
  remove: (ref: string) => void;
}) {
  return (
    <table>
      <thead>
        <tr>
          <th>名称/ID</th>
          <th>描述</th>
          <th>类型</th>
          <th>操作</th>
        </tr>
      </thead>
      <tbody>
        {items.map((item) => (
          <tr key={item.ref}>
            <td>
              {item.name}
              <small title={item.ref}>{item.ref}</small>
            </td>
            <td title={item.description}>{item.description || "—"}</td>
            <td>{sourceLabel(item)}</td>
            <td>
              <button
                type="button"
                title={"移除 " + item.name}
                aria-label={"移除 " + item.name}
                onClick={() => remove(item.ref)}
              >
                <Trash2 size={15} />
              </button>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
export function ResourceAssociation({
  kind,
  items,
  selected,
  onApply,
}: {
  kind: Kind;
  items: Choice[];
  selected: Choice[];
  onApply: (items: Choice[]) => void;
}) {
  const name = names[kind];
  const dialog = useRef<HTMLDialogElement>(null);
  const [draft, setDraft] = useState<Choice[]>([]);
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const [source, setSource] = useState("local");
  const [extra, setExtra] = useState<Choice[]>([]);
  const [message, setMessage] = useState("");
  const [open, setOpen] = useState(false);
  const isMarket = source === "market";
  const remote = useMarketPage(
    open && isMarket,
    page,
    query,
    kind === "expert" ? "expert" : "skill",
  );
  const local = Array.from(
    new Map([...items, ...extra].map((i) => [i.ref, i])).values(),
  ).filter(
    (i) =>
      i.kind === kind &&
      !i.ref.startsWith("market-") &&
      (source === "workspace"
        ? i.ref.startsWith("workspace-skill/")
        : source === "package"
        ? i.ref.startsWith("package/")
        : true) &&
      [i.name, i.ref, i.description, i.group]
        .join(" ")
        .toLowerCase()
        .includes(query.trim().toLowerCase()),
  );
  const visible: Choice[] = isMarket
    ? (remote?.items || []).map((i) => ({ ...i, kind }))
    : local.slice((page - 1) * pageSize, page * pageSize);
  const chosen = new Set(draft.map((i) => i.ref));
  const more = isMarket ? remote?.more : local.length > page * pageSize;
  const status = isMarket ? (remote ? remote.error : "加载中…") : message;
  const all = visible.length > 0 && visible.every((i) => chosen.has(i.ref));
  async function load(category: string) {
    setMessage("加载中…");
    try {
      const response = await fetch("/api/resources/" + category, {
        cache: "no-store",
      });
      if (!response.ok) throw new Error();
      const data = await response.json();
      setExtra(data.items);
      setMessage(
        [...data.unavailable, ...data.unavailable_experts].join("、")
          ? "部分资源暂不可用"
          : "",
      );
    } catch {
      setMessage("加载失败，请重试");
    }
  }
  function show() {
    setDraft(selected);
    setQuery("");
    setPage(1);
    setSource("local");
    setOpen(true);
    if (kind === "connector" || kind === "tool") void load("connectors");
    dialog.current?.showModal();
  }
  return (
    <section className="association">
      <h3>{name}</h3>
      <div className="bound-list">
        <Selected
          items={selected}
          remove={(ref) => onApply(selected.filter((i) => i.ref !== ref))}
        />
        {!selected.length && (
          <div className="bind-empty">
            <Files size={42} strokeWidth={1.2} />
            暂未绑定{name}
          </div>
        )}
        <button
          type="button"
          className="bind-add"
          aria-label={"添加" + name}
          onClick={show}
        >
          <Plus size={14} />
          添加
        </button>
      </div>
      <dialog
        ref={dialog}
        aria-label={"配置" + name}
        onClose={() => setOpen(false)}
        className="binding-panel"
      >
        <header>
          配置{name}
          <button
            type="button"
            aria-label="关闭"
            onClick={() => dialog.current?.close()}
          >
            <X size={17} />
          </button>
        </header>
        <div className="binding-columns">
          <section>
            <h3>全部{name}</h3>
            <div className="bind-search">
              {(kind === "skill" || kind === "expert") && (
                <select
                  aria-label="来源"
                  value={source}
                  onChange={(e) => {
                    const value = e.target.value;
                    setSource(value);
                    setQuery("");
                    setPage(1);
                    setMessage("");
                    if (value === "workspace") void load("workspace");
                  }}
                >
                  <option value="local">本地{name}</option>
                  {kind === "skill" && (
                    <>
                      <option value="package">技能包</option>
                      <option value="workspace">工作区</option>
                    </>
                  )}
                  <option value="market">资源市场</option>
                </select>
              )}
              <div>
                <Search size={15} />
                <input
                  type="search"
                  aria-label={"搜索" + name}
                  maxLength={200}
                  value={query}
                  placeholder={"输入" + name + "名称或 ID 进行搜索"}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") e.preventDefault();
                  }}
                  onChange={(e) => {
                    setQuery(e.target.value);
                    setPage(1);
                  }}
                />
              </div>
            </div>
            <div className="binding-scroll" key={source + page + query}>
              <table className="bind-choices">
                <thead>
                  <tr>
                    <th>
                      <input
                        type="checkbox"
                        aria-label="全选本页"
                        disabled={!visible.length}
                        checked={all}
                        onChange={() =>
                          setDraft(
                            all
                              ? draft.filter(
                                  (i) => !visible.some((v) => v.ref === i.ref),
                                )
                              : [
                                  ...draft,
                                  ...visible.filter((i) => !chosen.has(i.ref)),
                                ],
                          )
                        }
                      />
                    </th>
                    <th>名称/ID</th>
                    <th>描述</th>
                  </tr>
                </thead>
                <tbody>
                  {visible.map((item) => (
                    <tr key={item.ref}>
                      <td>
                        <input
                          aria-label={item.name}
                          type="checkbox"
                          checked={chosen.has(item.ref)}
                          onChange={(e) =>
                            setDraft(
                              e.target.checked
                                ? [...draft, item]
                                : draft.filter((i) => i.ref !== item.ref),
                            )
                          }
                        />
                      </td>
                      <td>
                        {item.name}
                        <small title={item.ref}>{item.ref}</small>
                      </td>
                      <td title={item.description}>
                        {item.description || "—"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {(status || !visible.length) && (
                <div className="bind-empty" role="status">
                  <File size={15} />
                  {status || "暂无" + name}
                </div>
              )}
            </div>
            {(page > 1 || more) && (
              <nav aria-label={name + "分页"}>
                <button
                  type="button"
                  disabled={page === 1}
                  onClick={() => setPage(page - 1)}
                >
                  上一页
                </button>
                第 {page} 页
                <button
                  type="button"
                  disabled={!more}
                  onClick={() => setPage(page + 1)}
                >
                  下一页
                </button>
              </nav>
            )}
          </section>
          <section>
            <h3>
              已选{name} ({draft.length})
            </h3>
            <div className="binding-scroll">
              <Selected
                items={draft}
                remove={(ref) => setDraft(draft.filter((i) => i.ref !== ref))}
              />
              {!draft.length && (
                <div className="bind-empty">
                  <File size={15} />
                  尚未选择{name}
                </div>
              )}
            </div>
          </section>
        </div>
        <footer>
          <button
            type="button"
            className="btn"
            onClick={() => dialog.current?.close()}
          >
            取消
          </button>
          <button
            type="button"
            className="btn primary"
            onClick={() => {
              onApply(draft);
              dialog.current?.close();
            }}
          >
            确定
          </button>
        </footer>
      </dialog>
    </section>
  );
}
