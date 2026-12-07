import { useState } from "react";
import { createRoot } from "react-dom/client";
import { Select } from "antd";
import { SkillAssociation } from "./enterpriseSkillAssociation";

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
  const missing = selected.filter(
    (ref) => !items.some((item) => item.ref === ref),
  );
  return (
    <>
      {(Object.keys(titles) as Kind[]).map((kind) => {
        const choices = items.filter((item) => item.kind === kind);
        const keys = new Set(choices.map((item) => item.ref));
        if (kind === "skill")
          return (
            <SkillAssociation
              key={kind}
              items={choices}
              selected={selected.filter((ref) => keys.has(ref))}
              onApply={(refs) => {
                setSelected((previous) => [
                  ...previous.filter((ref) => !keys.has(ref)),
                  ...refs,
                ]);
              }}
            />
          );
        if (kind === "tool" && !choices.length) return null;
        const id = "choose-" + kind;
        return (
          <div key={kind}>
            <label htmlFor={id}>{titles[kind]}</label>
            <Select
              id={id}
              mode="multiple"
              showSearch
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
              onChange={(values) =>
                setSelected((previous) => [
                  ...previous.filter((ref) => !keys.has(ref)),
                  ...values,
                ])
              }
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
          来源已失效 · {ref}（取消勾选以移除）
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
