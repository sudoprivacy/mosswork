"""Drafts reference mosswork resources. A release pins their resolved instructions."""

from hashlib import sha256

from .identity import ServiceError, bridge


def catalog(actor, refs=()):
    result = bridge("resource-choices", {"user_id": actor.id, "refs": list(refs)})
    result["items"] = sorted(
        result["items"],
        key=lambda item: (item["group"], "" if item["ref"].startswith("market-") else item["name"]),
    )
    result["sections"] = [
        {
            "title": title,
            "kind": kind,
            "items": [item for item in result["items"] if item["kind"] == kind],
        }
        for title, kind in [
            ("技能", "skill"),
            ("专家", "expert"),
            ("连接器", "connector"),
            ("连接器工具", "tool"),
        ]
    ]
    return result


def resolve_choices(actor, refs, *, for_runtime=False):
    if not refs:
        return []
    response = catalog(actor, refs)
    available = {c["ref"]: c for c in response["items"]}
    choices = {}
    for ref in dict.fromkeys(refs):
        if ref not in available:
            raise ServiceError("所选 mosswork 资源已不可用，请刷新配置后重新选择。", 409)
        row = available[ref]
        rows = [row]
        if for_runtime and row["kind"] == "connector":
            rows = [available[r] for r in row["members"]]
            if not rows:
                raise ServiceError("所选连接器没有可用工具。", 409)
        for item in rows:
            key = item["ref"]
            choices[key] = {
                **item,
                "id": sha256(key.encode()).hexdigest()[:32],
                "fixed_arguments": {},
            }
    return list(choices.values())


def draft_bindings(actor, refs):
    rows = resolve_choices(actor, refs)
    return {"resource_refs": [r["ref"] for r in rows], "resource_labels": [r["name"] for r in rows]}


def skill_ref(ref):
    return ref.startswith(
        ("package/", "expert-skill/", "builtin/", "workspace-skill/", "market-skill/")
    )
