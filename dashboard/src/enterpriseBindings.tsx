import { useState } from "react";
import { createRoot } from "react-dom/client";
import {
  ResourceAssociation,
  type Choice,
  type Kind,
} from "./enterpriseSkillAssociation";

const root = document.getElementById("enterprise-bindings");
function read(id: string) {
  return JSON.parse(document.getElementById(id)!.textContent!);
}

function ResourcePicker({
  items,
  initial,
}: {
  items: Choice[];
  initial: string[];
}) {
  const [selected, setSelected] = useState<Choice[]>(() =>
    initial.map((ref) => {
      const item = items.find((i) => i.ref === ref);
      if (item) return item;
      const source = ref.split("/")[0];
      const kind: Kind =
        source === "tool" || source === "connector"
          ? source
          : source.endsWith("expert")
          ? "expert"
          : "skill";
      return { ref, kind, name: ref, group: "待核对" };
    }),
  );
  return (
    <>
      {(["skill", "connector", "expert", "tool"] as const).map((kind) => (
        <ResourceAssociation
          key={kind}
          kind={kind}
          items={items.filter((i) => i.kind === kind)}
          selected={selected.filter((i) => i.kind === kind)}
          onApply={(next) =>
            setSelected((prev) => [
              ...prev.filter((i) => i.kind !== kind),
              ...next,
            ])
          }
        />
      ))}
      {selected.map((item) => (
        <input
          type="hidden"
          key={item.ref}
          name="resource_refs"
          value={item.ref}
        />
      ))}
    </>
  );
}
if (root)
  createRoot(root).render(
    <ResourcePicker
      items={read("binding-options")}
      initial={read("binding-selected") || []}
    />,
  );
