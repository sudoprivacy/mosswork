import { useEffect, useState, type FormEvent } from "react";
import { Package as PackageIcon } from "lucide-react";
import { createRoot } from "react-dom/client";
import {
  Categories,
  ResourceIcon,
  matchesCategory,
  pageSize,
  useMarketPage,
  useExtraResources,
  skillTabs,
  SkillSourceBadge,
  sourceLabel,
  type Skill,
  type SkillTab,
} from "./enterpriseSkillCatalog";
type Package = { id: string; name: string };
type Preview = {
  token: string;
  changes: { slug: string; version: string; operation: string }[];
  modified_slugs: string[];
};
const root = document.querySelector<HTMLElement>("#enterprise-skills")!;
const csrf = root.querySelector<HTMLInputElement>("input")!.value;
const data: {
  items: Skill[];
  selected: string[];
  agent?: number;
  revision?: number;
} = JSON.parse(document.getElementById("skill-catalog-data")!.textContent!);
const api = data.agent ? "/api/agents/" + data.agent + "/" : "/api/resources/";
const selected = new Set(data.selected);
const params = new URLSearchParams(location.search);
async function post<T>(
  path: string,
  fields: Record<string, string>,
): Promise<T> {
  const response = await fetch(path, {
    method: "POST",
    headers: { "X-CSRFToken": csrf },
    body: new URLSearchParams(fields),
  });
  if (response.status === 401) {
    location.assign("/auth/login");
    throw new Error("请先登录");
  }
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "操作失败，请刷新后重试。");
  return result;
}
function InstallSkill({
  skill,
  packages,
  onDone,
  cancel,
}: {
  skill: Skill;
  packages: Package[];
  onDone: (message: string) => void;
  cancel: () => void;
}) {
  const [target, setTarget] = useState(packages[0]?.id || "");
  const [name, setName] = useState(skill.name);
  const [preview, setPreview] = useState<Preview>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const version_id = skill.ref.slice("market-skill/".length);
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      if (target && !preview) {
        setPreview(
          await post<Preview>("/api/resources/preview-skill", {
            version_id,
            package_id: target,
          }),
        );
      } else {
        const fields: Record<string, string> = { version_id };
        if (target && preview) {
          fields.package_id = target;
          fields.token = preview.token;
        } else fields.name = name.trim();
        const result = await post<{
          package: Package;
          refresh_failed?: boolean;
        }>("/api/resources/install-skill", fields);
        onDone(
          "已安装到技能包「" +
            result.package.name +
            "」" +
            (result.refresh_failed ? "，运行中的专家需刷新。" : "。"),
        );
      }
    } catch (e) {
      setPreview(undefined);
      setError(e instanceof Error ? e.message : "安装失败");
    } finally {
      setBusy(false);
    }
  }
  return (
    <form className="skill-editor" onSubmit={submit}>
      <h3>
        安装 {skill.name} · {skill.version}
      </h3>
      <label>
        目标技能包
        <select
          className="field"
          disabled={busy}
          value={target}
          onChange={(e) => {
            setTarget(e.target.value);
            setPreview(undefined);
            setError("");
          }}
        >
          {packages.map((p) => (
            <option key={p.id} value={p.id}>
              {p.name}
            </option>
          ))}
          <option value="">新建技能包</option>
        </select>
      </label>
      {!target && (
        <label>
          新技能包名称
          <input
            className="field"
            required
            maxLength={200}
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </label>
      )}
      {preview && (
        <div>
          <h3>安装变更</h3>
          {preview.changes.map((c) => (
            <p key={c.slug}>
              {
                (
                  { replace: "替换", reuse: "复用", install: "安装" } as Record<
                    string,
                    string
                  >
                )[c.operation]
              }{" "}
              · {c.slug} · {c.version}
            </p>
          ))}
          {preview.modified_slugs.length > 0 && (
            <p className="notice">
              将覆盖包内修改 · {preview.modified_slugs.join("、")}
            </p>
          )}
        </div>
      )}
      {error && (
        <p role="alert" className="skill-error">
          {error}
        </p>
      )}
      <div className="skill-actions">
        <button className="btn primary" disabled={busy}>
          {busy ? "处理中…" : target && !preview ? "预览安装" : "确认安装"}
        </button>
        <button type="button" className="btn" disabled={busy} onClick={cancel}>
          取消
        </button>
      </div>
    </form>
  );
}
function Skills() {
  const workspace = useExtraResources<Skill>("workspace");
  const local = Array.from(
    new Map(
      [
        ...data.items,
        ...workspace.items.filter((i) => i.ref.startsWith("workspace-skill/")),
      ].map((i) => [i.ref, i]),
    ).values(),
  );
  if (!data.agent) workspace.items.forEach((i) => selected.add(i.ref));
  const [tab, setTab] = useState<SkillTab>(
    skillTabs.find((t) => t.key === params.get("section"))?.key || "installed",
  );
  const [view, setView] = useState(
    params.get("view") === "table" ? "table" : "card",
  );
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const [editor, setEditor] = useState<"create" | "import" | Skill | null>(
    null,
  );
  const [packages, setPackages] = useState<Package[]>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice] = useState(
    () => sessionStorage.getItem("enterprise-skill-notice") || "",
  );
  useEffect(() => {
    sessionStorage.removeItem("enterprise-skill-notice");
  }, []);
  useEffect(() => {
    if (!editor || editor === "import") return;
    const controller = new AbortController();
    fetch(api + "skill-library", { signal: controller.signal })
      .then(async (r) => {
        if (!r.ok) throw new Error("无法读取可写技能包，请检查账号权限。");
        const result = await r.json();
        setPackages(result.packages);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(e.message);
      });
    return () => controller.abort();
  }, [editor]);
  function navigate(t: SkillTab) {
    setTab(t);
    setQuery("");
    setPage(1);
    setEditor(null);
    setError("");
    params.set("section", t);
    history.replaceState(null, "", "?" + params);
  }
  function success(message: string, t: SkillTab) {
    sessionStorage.setItem("enterprise-skill-notice", message);
    params.set("section", t);
    location.replace("?" + params);
  }
  async function change(action: string, fields: Record<string, string>) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      if (data.revision !== undefined) fields.revision = String(data.revision);
      await post(api + action, fields);
      success(
        action === "create-skill" ? "技能已创建。" : "草稿技能已更新。",
        action === "create-skill" || editor === "import" ? "installed" : tab,
      );
    } catch (e) {
      setError(e instanceof Error ? e.message : "保存失败");
      setBusy(false);
    }
  }
  const market = useMarketPage(tab === "market", page, query);
  const rows =
    tab === "market"
      ? market?.items ?? []
      : local.filter(
          (s) =>
            (editor === "import"
              ? !s.missing &&
                !selected.has(s.ref) &&
                /^(workspace-skill|expert-skill|package)\//.test(s.ref)
              : matchesCategory(s, tab, selected)) &&
            [s.name, s.description, s.slug, sourceLabel(s)]
              .join(" ")
              .toLowerCase()
              .includes(query.trim().toLowerCase()),
        );
  const visible =
    tab === "market"
      ? rows
      : rows.slice((page - 1) * pageSize, page * pageSize);
  function actions(s: Skill) {
    return (
      <div className="skill-actions">
        {s.ref.startsWith("market-skill/") && (
          <button
            className="btn small"
            onClick={() => {
              setEditor(s);
              setError("");
              window.scrollTo({ top: 0 });
              root.scrollIntoView({ block: "start" });
            }}
          >
            安装到技能包
          </button>
        )}
        {data.agent && (
          <button
            className="btn small"
            disabled={busy}
            onClick={() =>
              change(selected.has(s.ref) ? "remove-skill" : "add-skill", {
                ref: s.ref,
              })
            }
          >
            {selected.has(s.ref) ? "移除" : "关联"}
          </button>
        )}
      </div>
    );
  }
  return (
    <>
      <Categories tab={tab} change={navigate} />
      {tab === "installed" && workspace.button}
      {notice && (
        <p role="status" className="skill-notice">
          {notice}
        </p>
      )}
      {error && (
        <p role="alert" className="skill-error">
          {error}
        </p>
      )}
      {editor &&
        typeof editor === "object" &&
        (packages ? (
          <InstallSkill
            key={editor.ref}
            skill={editor}
            packages={packages}
            cancel={() => setEditor(null)}
            onDone={(m) => success(m, "packages")}
          />
        ) : (
          !error && <p>正在读取技能包…</p>
        ))}
      {editor === "create" && (
        <form
          className="skill-editor"
          onSubmit={(e) => {
            e.preventDefault();
            const f = new FormData(e.currentTarget);
            void change("create-skill", {
              package_id: String(f.get("package_id")),
              slug: String(f.get("slug")),
              content: String(f.get("content")),
            });
          }}
        >
          <h3>创建技能</h3>
          <label>
            技能包
            <select className="field" name="package_id" required>
              {packages?.map((p) => (
                <option value={p.id} key={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
          </label>
          {packages && !packages.length && (
            <p className="notice">可在资源市场安装技能时新建技能包。</p>
          )}
          <label>
            技能名称
            <input className="field" name="slug" required maxLength={100} />
          </label>
          <label>
            技能指令
            <textarea
              className="field"
              rows={4}
              name="content"
              required
              maxLength={64000}
            />
          </label>
          <div className="skill-actions">
            <button
              className="btn primary"
              disabled={busy || !packages?.length}
            >
              创建
            </button>
            <button
              type="button"
              className="btn"
              onClick={() => setEditor(null)}
            >
              取消
            </button>
          </div>
        </form>
      )}
      <div className="skill-tools">
        <input
          type="search"
          className="field"
          aria-label="搜索技能"
          value={query}
          placeholder="搜索技能或来源"
          maxLength={200}
          onChange={(e) => {
            setQuery(e.target.value);
            setPage(1);
          }}
        />
        <div className="skill-actions">
          {["card", "table"].map((v) => (
            <button
              className="btn small"
              aria-pressed={view === v}
              key={v}
              onClick={() => {
                setView(v);
                params.set("view", v);
                history.replaceState(null, "", "?" + params);
              }}
            >
              {v === "card" ? "卡片" : "表格"}
            </button>
          ))}
          <button className="btn small" onClick={() => location.reload()}>
            刷新
          </button>
          {tab === "installed" && (
            <>
              <button
                className="btn small"
                onClick={() => {
                  setQuery("");
                  setPage(1);
                  if (data.agent)
                    setEditor(editor === "import" ? null : "import");
                  else navigate("market");
                }}
              >
                {editor === "import" ? "返回已安装" : "导入技能"}
              </button>
              <button
                className="btn primary"
                onClick={() => {
                  setError("");
                  setEditor("create");
                }}
              >
                创建技能
              </button>
            </>
          )}
        </div>
      </div>
      <p className="skill-count">
        {tab === "market" ? "本页" : editor === "import" ? "可关联" : "共"}{" "}
        {rows.length} 个技能
      </p>
      {tab === "market" && (!market || market.error) ? (
        <p role="status">{market?.error || "正在加载资源市场…"}</p>
      ) : !rows.length ? (
        <p className="blank">{query ? "暂无匹配技能" : "暂无技能"}</p>
      ) : view === "table" ? (
        <table className="skill-record">
          <thead>
            <tr>
              <th>技能</th>
              <th>来源</th>
              {(data.agent || tab === "market") && <th>操作</th>}
            </tr>
          </thead>
          <tbody>
            {visible.map((s) => (
              <tr key={s.ref}>
                <td>
                  {s.name}{" "}
                  {s.version && (
                    <span className="resource-version">v{s.version}</span>
                  )}
                </td>
                <td>
                  <SkillSourceBadge skill={s} />
                </td>
                {(data.agent || tab === "market") && <td>{actions(s)}</td>}
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <div className="skill-grid">
          {visible.map((s) => (
            <article className="skill-card" key={s.ref}>
              <div className="resource-head">
                <ResourceIcon src={s.icon_url}>
                  <PackageIcon size={21} />
                </ResourceIcon>
                <h3 title={s.name}>{s.name}</h3>
              </div>
              {s.description && (
                <p className="resource-desc" title={s.description}>
                  {s.description}
                </p>
              )}
              <div className="resource-footer">
                <div className="resource-meta">
                  {tab !== "market" && <SkillSourceBadge skill={s} />}
                  {s.version && (
                    <span className="resource-version">v{s.version}</span>
                  )}
                </div>
                {(data.agent || tab === "market") && actions(s)}
              </div>
            </article>
          ))}
        </div>
      )}
      {(tab === "market"
        ? page > 1 || market?.more
        : rows.length > pageSize) && (
        <nav className="resource-pages" aria-label="技能列表分页">
          <button
            className="btn small"
            disabled={page === 1}
            onClick={() => {
              setPage(page - 1);
              root.scrollIntoView();
            }}
          >
            上一页
          </button>
          <span>
            {tab === "market"
              ? `第 ${page} 页`
              : `${page} / ${Math.ceil(rows.length / pageSize)}`}
          </span>
          <button
            className="btn small"
            disabled={
              tab === "market" ? !market?.more : page * pageSize >= rows.length
            }
            onClick={() => {
              setPage(page + 1);
              root.scrollIntoView();
            }}
          >
            下一页
          </button>
        </nav>
      )}
    </>
  );
}
createRoot(root).render(<Skills />);
