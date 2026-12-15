"""Aggregate the runs visible to the signed-in console manager."""

from collections import Counter
from datetime import timedelta

from django.db.models import Avg, Count, F, Max, Q
from django.db.models.functions import TruncDay, TruncHour
from django.utils import timezone

from .models import Event

METRICS = {"traffic": "用户流量", "cost": "成本消耗", "time": "性能耗时", "quality": "质量状态"}


def overview(window, days, metric):
    metric = metric if metric in METRICS else "traffic"
    bucket = TruncHour if days == 1 else TruncDay
    duration = F("updated_at") - F("created_at")
    completed = Q(status="completed")
    rows = list(
        window.annotate(period=bucket("created_at"))
        .values("period")
        .annotate(
            sessions=Count("session_id", distinct=True),
            calls=Count("pk"),
            people=Count("actor", distinct=True),
            failed=Count("pk", filter=Q(status="failed")),
            done=Count("pk", filter=completed),
            rejected=Count("pk", filter=Q(status="rejected")),
            unknown=Count("pk", filter=Q(status="unknown")),
            average=Avg(duration, filter=completed),
            longest=Max(duration, filter=completed),
        )
        .order_by("period")
    )
    events = Event.objects.filter(run_id__in=window.values("pk"))
    tools = list(
        events.filter(message__startswith="工具执行完成 · ")
        .values("message")
        .annotate(total=Count("pk"))
        .order_by("-total", "message")[:10]
    )
    tokens = Counter()
    models = Counter()
    for period, message in (
        events.filter(message__startswith="模型调用 · ")
        .annotate(period=bucket("run__created_at"))
        .values_list("period", "message")
        .iterator()
    ):
        model, _, count = message.removeprefix("模型调用 · ").rpartition(" · ")
        number = count.removesuffix(" tokens")
        if number.isdecimal():
            tokens[period] += int(number)
            models[model] += int(number)

    def chart(title, pairs):
        maximum = max((value for _, value in pairs), default=0) or 1
        return {
            "title": title,
            "bars": [(label, value, round(100 * value / maximum)) for label, value in pairs],
        }

    def trend(title, key):
        pairs = []
        for row in rows:
            time = row["period"]
            value = tokens.get(time) if key == "tokens" else row[key]
            if value is None:
                continue
            if key in {"average", "longest"}:
                value = round(value.total_seconds(), 2)
            pairs.append((time.strftime("%m-%d %H:00" if days == 1 else "%m-%d"), value))
        return chart(title, pairs)

    if metric == "traffic":
        charts = [
            trend("会话量趋势（Session）", "sessions"),
            trend("对话量趋势（Trace）", "calls"),
            trend("活跃用户趋势", "people"),
            chart(
                "工具调用次数分布（Top 10）",
                [(t["message"].removeprefix("工具执行完成 · "), t["total"]) for t in tools],
            ),
        ]
    elif metric == "cost":
        charts = [
            trend("Token 消耗趋势", "tokens"),
            chart("模型 Token 消耗（Top 10）", models.most_common(10)),
        ]
    elif metric == "time":
        charts = [trend("平均运行耗时（秒）", "average"), trend("最长运行耗时（秒）", "longest")]
    else:
        charts = [
            trend("完成次数", "done"),
            trend("失败次数", "failed"),
            trend("拒绝次数", "rejected"),
            trend("结果待核实", "unknown"),
        ]

    now = timezone.localtime()
    yesterday = now.date() - timedelta(days=1)
    mean = window.filter(status="completed").aggregate(value=Avg(duration))["value"]
    return {
        "metric": metric,
        "metrics": METRICS,
        "section": METRICS[metric],
        "days": days,
        "charts": charts,
        "tokens": sum(tokens.values()) if tokens else None,
        "yesterday": yesterday,
        "duration": round(mean.total_seconds(), 2) if mean is not None else None,
    }
