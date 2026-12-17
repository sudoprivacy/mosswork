"""Public product names; package and protocol identifiers are separate."""

import json
from functools import lru_cache
from pathlib import Path

CLIENT_NAME = "mosswork"
SERVER_NAME = "moss-server"


@lru_cache(maxsize=1)
def build_brand() -> str:
    """The dashboard and server are shipped in the same wheel or image."""
    marker = Path(__file__).with_name("dashboard") / "brand.json"
    if not marker.exists():
        return "mosswork"
    value = json.loads(marker.read_text(encoding="utf-8"))["brand"]
    if value not in ("mosswork", "shubao"):
        raise ValueError("Invalid packaged brand")
    return str(value)
