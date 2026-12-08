import { useState } from "react";
import { createRoot } from "react-dom/client";
import { ResourceIcon } from "./enterpriseSkillCatalog";
import { Bot, Cable } from "lucide-react";
import { getConnectorLogo } from "./assets/connectors";
import zh from "./locales/zh.json";

type Item = {
  ref: string;
  name: string;
  description?: string;
  icon_url?: string;
  group: string;
  version?: string;
  tools?: string[];
  connector_kind?: string;
  configure?: string;
};
type ConnectorType = {
  kind: string;
  name: string;
  description: string;
  category: keyof typeof zh.connectors.category;
};
type Catalog = {
  category: "expert" | "connector";
  items: Item[];
  types?: ConnectorType[];
  unavailable?: string[];
};

function ResourceCards({ data }: { data: Catalog }) {
  const connector = data.category === "connector";
  const [section, setSection] = useState(connector ? "内置连接器" : "全部专家");
  const [query, setQuery] = useState("");
  const [group, setGroup] = useState("");
  const [limit, setLimit] = useState(18);
  const catalog: Item[] = (data.types || []).map((t) => ({
    ref: t.kind,
    connector_kind: t.kind,
    name: t.name,
    description: t.description,
    group: zh.connectors.category[t.category],
    configure: t.kind,
  }));
  const groups = Array.from(new Set(data.items.map((i) => i.group)));
  const tabs = connector
    ? ["内置连接器", "已配置实例"]
    : ["全部专家", ...groups];
  const source = section === "内置连接器" ? catalog : data.items;
  const rows = source.filter(
    (i) =>
      (!connector && section !== "全部专家" ? i.group === section : true) &&
      (!group || i.group === group) &&
      [i.name, i.group, i.description, ...(i.tools || [])]
        .join(" ")
        .toLowerCase()
        .includes(query.trim().toLowerCase()),
  );
  return (
    <>
      <div
        className="skill-filters"
        aria-label={connector ? "连接器分类" : "专家来源"}
      >
        {tabs.map((tab) => (
          <button
            type="button"
            key={tab}
            aria-pressed={tab === section}
            onClick={() => {
              setSection(tab);
              setGroup("");
              setQuery("");
              setLimit(18);
            }}
          >
            {tab}
          </button>
        ))}
      </div>
      <div className="skill-tools">
        <input
          type="search"
          className="field"
          aria-label={connector ? "搜索连接器" : "搜索专家"}
          placeholder={connector ? "搜索连接器或工具" : "搜索专家名称或说明"}
          value={query}
          onChange={(e) => {
            setQuery(e.target.value);
            setLimit(18);
          }}
        />
        {section === "内置连接器" && (
          <select
            className="field resource-category"
            aria-label="业务分类"
            value={group}
            onChange={(e) => {
              setGroup(e.target.value);
              setLimit(18);
            }}
          >
            <option value="">全部分类</option>
            {Array.from(new Set(catalog.map((i) => i.group))).map((g) => (
              <option key={g}>{g}</option>
            ))}
          </select>
        )}
        <span className="skill-count">共 {rows.length} 项</span>
      </div>
      <div className="skill-grid">
        {rows.slice(0, limit).map((i) => {
          const logo = i.connector_kind && getConnectorLogo(i.connector_kind);
          return (
            <article className="skill-card" key={i.ref}>
              <div className="resource-head">
                <ResourceIcon src={logo || i.icon_url} kind={data.category}>
                  {connector ? <Cable size={22} /> : <Bot size={22} />}
                </ResourceIcon>
                <h3 title={i.name}>{i.name}</h3>
              </div>
              {i.description && (
                <p className="resource-desc" title={i.description}>
                  {i.description}
                </p>
              )}
              <div className="resource-footer">
                <span className="skill-source">{i.group}</span>
                {i.version && (
                  <span className="resource-version">v{i.version}</span>
                )}
                {i.configure && (
                  <a
                    className="btn small"
                    href={
                      "/console/credentials?kind=" +
                      encodeURIComponent(i.configure)
                    }
                  >
                    配置凭证
                  </a>
                )}
              </div>
              {i.tools?.length ? (
                <details className="resource-capabilities">
                  <summary>可用工具 · {i.tools.length}</summary>
                  <ul>
                    {i.tools.map((t) => (
                      <li key={t}>{t}</li>
                    ))}
                  </ul>
                </details>
              ) : null}
            </article>
          );
        })}
      </div>
      {!rows.length && (
        <p className="blank">{query ? "暂无匹配资源" : "暂无资源"}</p>
      )}
      {limit < rows.length && (
        <button
          className="btn skill-pager"
          onClick={() => setLimit(limit + 18)}
        >
          加载更多
        </button>
      )}
      {section === "已配置实例" && !!data.unavailable?.length && (
        <p className="notice">
          暂时无法读取工具 · {data.unavailable.join("、")}
        </p>
      )}
    </>
  );
}
const data = JSON.parse(
  document.getElementById("resource-card-data")!.textContent!,
);
createRoot(document.getElementById("resource-cards")!).render(
  <ResourceCards data={data} />,
);
