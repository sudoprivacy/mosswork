"""Rebuild an evaluation report from its manifest and append-only results."""

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any


def read_results(output: Path) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    with (output / "results.jsonl").open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break
            item = json.loads(line)
            rows.setdefault(item["attempt_id"], {}).update(item)
    return rows


def _cell(value: object) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("|", "&#124;")
        .replace("\n", " ")
        .replace("\r", " ")
        .replace("`", "&#96;")
        .replace("[", "&#91;")
        .replace("]", "&#93;")
    )


def write_report(output: Path) -> Path:
    meta = json.loads((output / "run.json").read_text(encoding="utf-8"))
    results = read_results(output)
    planned = meta["planned"]
    lines = [
        "# Agent 评测对比",
        "",
        f"运行 `{meta['run_id']}` · 用例集 `{meta['dataset_version']}`",
        "",
        "| 版本 | 计划 | 已开始 | 通过 | 失败 | 基础设施故障 | 待人工复核 | 未完成 | 可判定通过率 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    grouped: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for plan in planned:
        row = results.get(plan["attempt_id"], {})
        grouped[plan["case_id"]][plan["side"]].append(row.get("status", "incomplete"))
    for side, version in meta["versions"].items():
        keys = [item["attempt_id"] for item in planned if item["side"] == side]
        counts = Counter(results.get(key, {}).get("status", "incomplete") for key in keys)
        determined = counts["pass"] + counts["fail"]
        rate = f"{counts['pass'] / determined:.1%}" if determined else "无可判定结果"
        lines.append(
            f"| {_cell(side)} · {_cell(version['version'])} | {len(keys)} | "
            f"{sum(key in results for key in keys)} | {counts['pass']} | {counts['fail']} | "
            f"{counts['infra_error']} | {counts['needs_review']} | {counts['incomplete']} | {rate} |"
        )
    changed = [
        field
        for field, value in meta["versions"]["baseline"].items()
        if field not in {"version", "config_sha256"}
        and meta["versions"]["candidate"].get(field) != value
    ]
    lines.extend(["", "## 版本配置", "", "变化项 " + (", ".join(changed) or "无"), ""])
    for side, version in meta["versions"].items():
        lines.append(
            f"- **{side}** · {_cell(version['code_revision'])} · {_cell(version['model'])} · "
            f"技能 {_cell(version['skills_revision'])} · 配置摘要 `{version['config_sha256']}`"
        )
    lines.extend(
        ["", "## 逐例比较", "", "| 用例 | 基线 | 候选 | 差异 |", "| --- | --- | --- | --- |"]
    )
    for case, sides in grouped.items():
        base, candidate = sides["baseline"], sides["candidate"]
        if len(set(base) & {"pass", "fail"}) > 1 or len(set(candidate) & {"pass", "fail"}) > 1:
            change = "结果波动"
        elif set(base) == {"pass"} and set(candidate) == {"fail"}:
            change = "回归"
        elif set(base) == {"fail"} and set(candidate) == {"pass"}:
            change = "改善"
        else:
            change = "—"
        lines.append(f"| {case} | {', '.join(base)} | {', '.join(candidate)} | {change} |")

    lines.extend(["", "## 执行明细", ""])
    for plan in planned:
        row = results.get(plan["attempt_id"], {})
        lines.append(
            f"### {plan['case_id']} ({plan['case_version']}) · "
            f"{plan['side']} · 第 {plan['repetition']} 次"
        )
        lines.append("")
        lines.append(f"- 状态 `{row.get('status', 'incomplete')}`")
        for key in (
            "error",
            "review",
            "elapsed_seconds",
            "tokens",
            "execution_id",
            "thread_id",
            "agent_id",
            "trace_sync",
            "cleanup",
        ):
            if row.get(key) is not None:
                lines.append(f"- {key} {_cell(row[key])}")
        if trace := row.get("trace"):
            url = row.get("trace_url")
            lines.append(
                f"- [Langfuse trace `{_cell(trace)}`](<{url}>)"
                if url
                else f"- Langfuse trace `{_cell(trace)}`"
            )
        for artifact in row.get("artifacts", []):
            lines.append(f"- [产物]({artifact})")
        for assertion in row.get("assertions", []):
            verdict = "通过" if assertion["passed"] else "失败"
            lines.append(
                f"- {verdict} · {_cell(assertion['assertion'])} · "
                f"预期 {_cell(assertion['expected'])} · 实际 {_cell(assertion['actual'])}"
            )
        lines.append("")
    path = output / "report.md"
    staged = output / "report.md.tmp"
    staged.write_text("\n".join(lines), encoding="utf-8")
    staged.replace(path)
    return path
