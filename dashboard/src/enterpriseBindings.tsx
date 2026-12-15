import { useState } from "react";
import { createRoot } from "react-dom/client";
import { Select } from "antd";
import { SkillAssociation } from "./enterpriseSkillAssociation";
import { useExtraResources, useMarketPage } from "./enterpriseSkillCatalog";

type Kind = "skill" | "expert" | "connector" | "tool";
type Choice = {
  ref: string;
  kind: Kind;
  name: string;
  group: string;
  version?: string;
};
const titles: Record<Kind, string> = {
  skill: "关联技能",
  expert: "关联专家",
  connector: "关联连接器",
  tool: "单独授权工具",
};

function ResourcePicker({
  items,
  initial,
}: {
  items: Choice[];
  initial: string[];
}) {
  const [selected, setSelected] = useState(initial);
  const [added, setAdded] = useState<Choice[]>([]);
  const workspace = useExtraResources<Choice>("workspace");
  const connectors = useExtraResources<Choice>("connectors");
  const [expertQuery, setExpertQuery] = useState("");
  const [expertPage, setExpertPage] = useState(1);
  const [open, setOpen] = useState(false);
  const experts = useMarketPage(open, expertPage, expertQuery, "expert");
  const available = Array.from(
    new Map(
      [...items, ...added, ...workspace.items, ...connectors.items].map((i) => [
        i.ref,
        i,
      ]),
    ).values(),
  );
  const missing = selected.filter(
    (ref) => !available.some((item) => item.ref === ref),
  );
  return (
    <>
      {(Object.keys(titles) as Kind[]).map((kind) => {
        const choices = available.filter((item) => item.kind === kind);
        if (kind === "expert") {
          for (const item of experts?.items ?? []) {
            if (!choices.some((v) => v.ref === item.ref))
              choices.push({ ...item, kind });
          }
        }
        const keys = new Set(choices.map((item) => item.ref));
        if (kind === "skill")
          return (
            <div key={kind}>
              <SkillAssociation
                items={choices}
                selected={selected.filter((ref) => keys.has(ref))}
                onApply={(refs, item) => {
                  if (item && !keys.has(item.ref))
                    setAdded((prev) => [...prev, { ...item, kind: "skill" }]);
                  setSelected((previous) => [
                    ...previous.filter((ref) => !keys.has(ref)),
                    ...refs,
                  ]);
                }}
              />
              {workspace.button}
            </div>
          );
        if (kind === "tool" && !choices.length) return null;
        const id = "choose-" + kind;
        return (
          <div key={kind}>
            {kind === "connector" && connectors.button}
            <label htmlFor={id}>{titles[kind]}</label>
            <Select
              id={id}
              mode="multiple"
              showSearch
              onOpenChange={kind === "expert" ? setOpen : undefined}
              onSearch={
                kind === "expert"
                  ? (text) => {
                      setExpertQuery(text);
                      setExpertPage(1);
                    }
                  : undefined
              }
              filterOption={
                kind === "expert"
                  ? (text, option) =>
                      Boolean(
                        experts?.items.some((i) => i.ref === option?.value),
                      ) ||
                      String(option?.label)
                        .toLowerCase()
                        .includes(text.toLowerCase())
                  : true
              }
              popupRender={
                kind === "expert"
                  ? (menu) => (
                      <>
                        {menu}
                        <div
                          className="resource-pages"
                          onMouseDown={(e) => e.preventDefault()}
                        >
                          <button
                            className="btn small"
                            type="button"
                            disabled={expertPage === 1}
                            onClick={() => setExpertPage(expertPage - 1)}
                          >
                            上一页
                          </button>
                          <span>
                            {experts?.error ||
                              (experts
                                ? "市场第 " + expertPage + " 页"
                                : "加载中…")}
                          </span>
                          <button
                            className="btn small"
                            type="button"
                            disabled={!experts?.more}
                            onClick={() => setExpertPage(expertPage + 1)}
                          >
                            下一页
                          </button>
                        </div>
                      </>
                    )
                  : undefined
              }
              allowClear
              style={{ width: "100%" }}
              optionFilterProp="label"
              placeholder={
                "从 mosswork 选择" +
                titles[kind].replace(/^(关联|单独授权)/, "")
              }
              notFoundContent="暂无匹配的可用资源"
              options={choices.map((item) => ({
                value: item.ref,
                label:
                  item.name +
                  " · " +
                  item.group +
                  (item.version ? " · v" + item.version : ""),
              }))}
              value={selected.filter((ref) => keys.has(ref))}
              onChange={(values: string[]) => {
                if (kind === "expert")
                  setAdded((prev) => [
                    ...prev.filter((i) => i.kind !== "expert"),
                    ...choices.filter(
                      (i) =>
                        values.includes(i.ref) &&
                        i.ref.startsWith("market-expert/"),
                    ),
                  ]);
                setSelected((previous) => [
                  ...previous.filter((ref) => !keys.has(ref)),
                  ...values,
                ]);
              }}
            />
          </div>
        );
      })}
      {missing.map((ref) => (
        <label key={ref}>
          <input
            type="checkbox"
            checked
            onChange={() => setSelected((v) => v.filter((r) => r !== ref))}
          />
          尚未加载或来源已失效 · {ref}（取消勾选以移除）
        </label>
      ))}
      {selected.map((ref) => (
        <input type="hidden" key={ref} name="resource_refs" value={ref} />
      ))}
    </>
  );
}

const root = document.getElementById("enterprise-bindings");
if (root) {
  const read = (id: string) =>
    JSON.parse(document.getElementById(id)!.textContent!);
  createRoot(root).render(
    <ResourcePicker
      items={read("binding-options")}
      initial={read("binding-selected") || []}
    />,
  );
}
