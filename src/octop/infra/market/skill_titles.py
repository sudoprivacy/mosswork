"""Chinese display titles for immutable, bundled market releases."""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path

from octop.infra.utils.locale import Locale


@cache
def _chinese_titles() -> dict[str, str]:
    path = Path(__file__).with_name("skill_titles.zh.json")
    titles: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
    return titles


def chinese_skill_title(version_id: str) -> str | None:
    return _chinese_titles().get(version_id)


def market_skill_title(version_id: str, original: str, locale: Locale) -> str:
    if locale == "zh":
        return chinese_skill_title(version_id) or original
    return original
