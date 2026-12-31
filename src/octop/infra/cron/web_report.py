"""Validate the current scheduled turn's dashboard and Feishu Base evidence."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from octop.infra.browser.public_dashboard import Dashboard
from octop.infra.utils.llm_text import llm_text_content
from octop.infra.utils.turn_failure import iter_failed_tool_results


def _record_dates(content: Any, now: datetime) -> set[date]:
    """Only accept records from the CLI's JSON matrix, never the field list alone."""
    try:
        obj = json.loads(llm_text_content(content))
    except (ValueError, RecursionError):
        return set()
    if not isinstance(obj, dict) or obj.get("ok") is False:
        return set()
    data = obj if "record_id_list" in obj else obj.get("data")
    if not isinstance(data, dict):
        return set()
    fields = data.get("fields")
    ids = data.get("record_id_list")
    rows = data.get("data")
    if not isinstance(rows, list) or not isinstance(fields, list) or not isinstance(ids, list):
        return set()
    if len(ids) != len(rows) or not ids or not all(ids):
        return set()
    columns = [
        index
        for index, name in enumerate(fields)
        if re.search(r"日期|统计日|数据时间|截止时间|\bdate\b|\bas of\b", str(name), re.I)
    ]
    dates: set[date] = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != len(fields):
            continue
        for index in columns:
            value = row[index]
            try:
                if isinstance(value, str) and not value.isdecimal():
                    stamp = datetime.fromisoformat(value)
                    if stamp.tzinfo:
                        stamp = stamp.astimezone(now.tzinfo)
                else:
                    stamp = datetime.fromtimestamp(int(value) / 1000, now.tzinfo)
                dates.add(stamp.date())
            except (TypeError, ValueError, OverflowError, OSError):
                continue
    return dates


@dataclass
class WebReport:
    reads: dict[str, Dashboard | str | None] = field(default_factory=dict)
    call_ids: set[str] = field(default_factory=set)
    base_results: list[Any] = field(default_factory=list)
    tool_error: bool = False

    @staticmethod
    def days(prompt: str) -> int:
        if not re.search(r"今日|今天|日报|同期|\btoday\b|\bdaily\b", prompt, re.I):
            return 0
        return 2 if re.search(r"同期|昨天|昨日|\byesterday\b", prompt, re.I) else 1

    def observe(self, chunk: dict[str, Any]) -> None:
        if chunk.get("type") == "tool_call_chunk" and chunk.get("id"):
            self.call_ids.add(str(chunk["id"]))
        elif chunk.get("type") == "tool_result":
            # Full-history overwrites can replay old results. Only use calls
            # actually emitted during this run.
            for msg in chunk.get("messages") or ():

                def attr(key: str, message: Any = msg) -> Any:
                    return (
                        message.get(key)
                        if isinstance(message, dict)
                        else getattr(message, key, None)
                    )

                if attr("tool_call_id") not in self.call_ids:
                    continue
                name = str(attr("name") or "")
                if name.startswith(("feishu-cli__", "feishu_cli__")) and name.endswith("_base"):
                    self.base_results.append(attr("content"))
                if attr("status") == "error":
                    self.tool_error = True
            if not chunk.get("messages") and chunk.get("id") in self.call_ids:
                self.tool_error |= bool(iter_failed_tool_results(chunk))

    def failure(self, prompt: str) -> str:
        dashboards = {url: item for url, item in self.reads.items() if isinstance(item, Dashboard)}
        for result in self.reads.values():
            if isinstance(result, str):
                return result
        if not dashboards:
            return "incomplete" if "/public-dashboards/" in prompt else ""
        if any(not item.complete for item in dashboards.values()) or self.tool_error:
            return "incomplete"
        days = self.days(prompt)
        if not days:
            return ""
        by_board: dict[str, dict[int, datetime]] = {}
        for url, item in dashboards.items():
            window = item.daily_window()
            if window is None:
                return "stale"
            day, cutoff = window
            board = urlsplit(url)._replace(query="", fragment="").geturl()
            by_board.setdefault(board, {})[day] = cutoff
        for dates in by_board.values():
            if 0 not in dates:
                return "stale"
            if days == 2 and (
                1 not in dates
                or abs(dates[0] - timedelta(days=1) - dates[1]) > timedelta(minutes=1)
            ):
                return "stale"
        if re.search(
            r"多维表格|飞书表格|feishu\.cn/base/|larksuite\.com/base/|(?:Feishu|Lark) Base",
            prompt,
            re.I,
        ):
            now = next(iter(by_board.values()))[0]
            if not any(now.date() in _record_dates(content, now) for content in self.base_results):
                return "base_incomplete"
        return ""
