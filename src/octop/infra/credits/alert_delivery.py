"""Send a bounded digest to a server-configured group bot."""

from __future__ import annotations

import os
from urllib.parse import urlsplit

import httpx

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts


def deliver_alerts(db: DatabasePool, *, transport: httpx.BaseTransport | None = None) -> int:
    url = os.getenv("MOSSWORK_BILLING_ALERT_WEBHOOK", "").strip()
    if not url:
        return 0
    try:
        target = urlsplit(url)
    except ValueError:
        return 0
    feishu = target.netloc == "open.feishu.cn" and target.path.startswith("/open-apis/bot/v2/hook/")
    wecom = target.netloc == "qyapi.weixin.qq.com" and target.path == "/cgi-bin/webhook/send"
    if target.scheme != "https" or not (feishu or wecom):
        return 0
    with db.transaction() as conn:
        rows = conn.execute("""SELECT id,kind,amount_micro_cny FROM billing_alerts
            WHERE notified_at IS NULL AND resolved_at IS NULL AND notification_attempts<3
            ORDER BY id LIMIT 12""").fetchall()
        if not rows:
            return 0
        ids = [int(row["id"]) for row in rows]
        slots = ",".join("?" for _ in ids)
        conn.execute(
            f"UPDATE billing_alerts SET notification_attempts=notification_attempts+1 WHERE id IN ({slots})",
            ids,
        )
    content = "\n".join(
        f"mosswork #{row['id']} {row['kind']} CNY {int(row['amount_micro_cny']) / 1_000_000:.6f}"
        for row in rows
    )
    body = (
        {"msg_type": "text", "content": {"text": content}}
        if feishu
        else {"msgtype": "text", "text": {"content": content}}
    )
    try:
        with httpx.Client(
            transport=transport, timeout=5, trust_env=False, follow_redirects=False
        ) as client:
            res = client.post(url, json=body)
            res.raise_for_status()
            data = res.json()
            if not isinstance(data, dict) or data.get("code" if feishu else "errcode") != 0:
                return 0
    except (ValueError, httpx.HTTPError):
        return 0
    with db.transaction() as conn:
        conn.execute(
            f"UPDATE billing_alerts SET notified_at=? WHERE id IN ({slots})", (now_ts(), *ids)
        )
    return len(ids)
