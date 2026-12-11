"""Check Shanghai local time using the delivery image's installed timezone data."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

instant = datetime(2026, 12, 4, tzinfo=UTC)
local = instant.astimezone(ZoneInfo("Asia/Shanghai"))
if local.utcoffset() != timedelta(hours=8):
    raise SystemExit(f"Asia/Shanghai offset mismatch at {instant.isoformat()}: {local.isoformat()}")
print(f"Asia/Shanghai {local.isoformat()}")
