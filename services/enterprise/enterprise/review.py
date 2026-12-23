"""Cross-employee transcript review: grant checks, queries, write-ahead audit, views."""

import json
import logging
import uuid
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import datetime, time, timedelta

from django.core.paginator import Paginator
from django.db.models import Count, Exists, Max, OuterRef, Q, Subquery
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .identity import ServiceError, bridge, protected
from .models import Agent, Conversation, ReviewAccess, ReviewAudit, ReviewPolicy, Run

logger = logging.getLogger(__name__)

PAGE_SIZE = 50
MAX_SPAN_DAYS = 90
DEFAULT_SPAN_DAYS = 7


def review_grant(actor):
    """Return (access, policy) when this admin holds a live grant under a live policy."""
    if not actor.admin:
        return None
    access = (
        ReviewAccess.objects.filter(admin_id=actor.id, revoked_at__isnull=True)
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .first()
    )
    policy = ReviewPolicy.objects.filter(enabled_at__lte=timezone.now()).first()
    if not access or not policy:
        return None
    return access, policy


def review_notice_data():
    """Employee-facing notice derived from the current policy (single source of truth)."""
    policy = ReviewPolicy.objects.first()
    if not policy:
        return {"enabled": False}
    return {
        "enabled": True,
        "notice": {"zh": policy.notice_zh, "en": policy.notice_en},
        "effective_at": policy.enabled_at.isoformat(),
        "earliest_from": policy.earliest_from.isoformat(),
        # Rendered in the enterprise timezone so every surface shows the same dates.
        "effective_display": timezone.localtime(policy.enabled_at).strftime("%Y-%m-%d %H:%M"),
        "earliest_display": timezone.localtime(policy.earliest_from).strftime("%Y-%m-%d"),
        "tz_name": timezone.get_current_timezone_name(),
        "contact": policy.contact,
        "policy_version": policy.policy_version,
    }


def encode_cursor(payload):
    return urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()


def decode_cursor(raw):
    try:
        data = json.loads(urlsafe_b64decode(raw.encode()))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def parse_id(raw, message):
    raw = (raw or "").strip()
    if not raw:
        return None
    if not raw.isdecimal():
        raise ServiceError(message, 400)
    value = int(raw)
    if value > 9223372036854775807:  # PositiveBigIntegerField upper bound
        raise ServiceError(message, 400)
    return value


def resolve_user_ref(raw, label):
    """Pure digits resolve by id; anything else exact-matches username/display_name."""
    text = (raw or "").strip()
    if not text:
        return None
    if text.isdecimal():
        return int(text)
    try:
        items = bridge("user-search", {"query": text}).get("items", [])
        ids = [int(item["id"]) for item in items]
    except (ServiceError, KeyError, TypeError, ValueError):
        raise ServiceError(f"按名称解析{label}失败，请稍后重试或改用 ID。", 503) from None
    if not ids:
        raise ServiceError(f"未找到{label}“{text}”。", 400)
    if len(ids) > 1:
        raise ServiceError(f"{label}名称“{text}”匹配到多人，请改用员工 ID 筛选。", 400)
    return ids[0]


def validate_span(lo, hi):
    """Reject windows spanning more than MAX_SPAN_DAYS calendar days in the enterprise timezone."""
    days = (timezone.localdate(hi - timedelta(microseconds=1))
            - timezone.localdate(lo)).days + 1
    if days > MAX_SPAN_DAYS:
        raise ServiceError("单次查询跨度不能超过 90 天，请分段查询。", 400)


def parse_range(params):
    """Parse from/to dates into a UTC [lo, hi) window in the enterprise timezone."""
    raw_from = (params.get("from") or "").strip()
    raw_to = (params.get("to") or "").strip()
    if not raw_from and not raw_to:
        hi = timezone.now()
        return hi - timedelta(days=DEFAULT_SPAN_DAYS), hi
    if not raw_from or not raw_to:
        raise ServiceError("请同时填写开始与结束日期。", 400)
    try:
        d_from = datetime.strptime(raw_from, "%Y-%m-%d")
        d_to = datetime.strptime(raw_to, "%Y-%m-%d")
    except ValueError:
        raise ServiceError("日期格式无效，应为 YYYY-MM-DD。", 400) from None
    if d_to < d_from:
        raise ServiceError("结束日期不能早于开始日期。", 400)
    tz = timezone.get_current_timezone()
    lo = timezone.make_aware(datetime.combine(d_from, time.min), tz)
    hi = timezone.make_aware(datetime.combine(d_to + timedelta(days=1), time.min), tz)
    validate_span(lo, hi)
    return lo, hi


def parse_window(params, allow_default=False):
    """Resolve the read window: pinned confirm timestamps first, then date strings.

    Windows never reach past the current moment — explicit dates clamp to the
    first-query time so turns added after the query stay out of the read. The
    clamp sits after the span checks so over-wide future windows are still
    rejected on their original bounds.
    """
    ts_from = (params.get("from_ts") or "").strip()
    ts_to = (params.get("to_ts") or "").strip()
    if not ts_from and not ts_to:
        if not (params.get("from") or "").strip() and not (params.get("to") or "").strip():
            if allow_default:
                lo, hi = parse_range(params)
                return lo, min(hi, timezone.now())
            raise ServiceError("查阅需通过确认页携带明确的时间范围。", 400)
        lo, hi = parse_range(params)
        return lo, min(hi, timezone.now())
    if not ts_from or not ts_to:
        raise ServiceError("查阅时间范围不完整。", 400)
    try:
        lo = datetime.fromisoformat(ts_from)
        hi = datetime.fromisoformat(ts_to)
    except ValueError:
        raise ServiceError("查阅时间范围格式无效。", 400) from None
    if timezone.is_naive(lo) or timezone.is_naive(hi):
        raise ServiceError("查阅时间范围格式无效。", 400)
    if hi <= lo:
        raise ServiceError("结束时间不能早于开始时间。", 400)
    validate_span(lo, hi)
    return lo, min(hi, timezone.now())


def policy_window(policy, lo, hi):
    """Clamp the query window to the approved earliest readable time."""
    return max(lo, policy.earliest_from), hi


def range_labels(lo, hi):
    """Round-trip the effective window into the date strings forms carry."""
    return (
        timezone.localdate(lo).isoformat(),
        timezone.localdate(hi - timedelta(microseconds=1)).isoformat(),
    )


def parse_key(params):
    try:
        # parse_id rejects negatives and out-of-range ids so denial audits can
        # always persist the parsed target fields.
        actor = parse_id(params.get("employee"), "会话定位参数无效。")
        agent_id = parse_id(params.get("agent"), "会话定位参数无效。")
        if actor is None or agent_id is None:
            raise ValueError
        return {
            "actor": actor,
            "agent_id": agent_id,
            "session_id": uuid.UUID(params.get("session", "")),
        }
    except (TypeError, ValueError):
        raise ServiceError("会话定位参数无效。", 400) from None


def visible_runs(policy, lo, hi):
    runs = Run.objects.filter(mode="live", created_at__gte=lo, created_at__lt=hi)
    if not policy.include_hidden:
        runs = runs.exclude(
            Exists(Conversation.objects.filter(pk=OuterRef("session_id"), hidden=True))
        )
    return runs


def log_review(operator_id, kind, result, **fields):
    return ReviewAudit.objects.create(
        operator_id=operator_id,
        kind=kind,
        result=result,
        page_desc=(fields.get("page_desc") or "")[:100],
        **{k: v for k, v in fields.items() if k != "page_desc"},
    )


def log_denied(operator_id, result, **fields):
    """Best-effort denial trail; failure to persist never unlocks access."""
    try:
        log_review(operator_id, "denied", result, **fields)
    except Exception:
        logger.error("查阅拒绝审计写入失败 operator=%s result=%s", operator_id, result)


def require_grant(request):
    grant = review_grant(request.actor)
    if not grant:
        log_denied(request.actor.id, "403")
        raise ServiceError("查阅权限已失效。", 403)
    return grant


def resolve_names(actor_ids):
    if not actor_ids:
        return {}
    try:
        data = bridge("identities", {"user_ids": [int(i) for i in actor_ids]})
        return {int(item["id"]): item["name"] for item in data.get("items", [])}
    except (ServiceError, KeyError, TypeError, ValueError):
        return {}


def session_rows(policy, employee_id, agent_id, lo, hi, after):
    runs = visible_runs(policy, lo, hi)
    if employee_id is not None:
        runs = runs.filter(actor=employee_id)
    if agent_id is not None:
        runs = runs.filter(agent_id=agent_id)
    latest = (
        Run.objects.filter(
            actor=OuterRef("actor"),
            agent_id=OuterRef("agent_id"),
            session_id=OuterRef("session_id"),
            mode="live",
            created_at__gte=lo,
            created_at__lt=hi,
        )
        .order_by("-created_at", "-id")
        .values("status")[:1]
    )
    rows = runs.values(
        "actor", "agent_id", "session_id", "agent__name", "agent__archived"
    ).annotate(turns=Count("id"), last_at=Max("created_at"), last_status=Subquery(latest))
    if after:
        cursor_at, cursor_actor, cursor_session = after
        rows = rows.filter(
            Q(last_at__lt=cursor_at)
            | (
                Q(last_at=cursor_at)
                & (Q(actor__gt=cursor_actor) | Q(actor=cursor_actor, session_id__gt=cursor_session))
            )
        )
    ordered = rows.order_by("-last_at", "actor", "session_id")
    page = list(ordered[:PAGE_SIZE])
    has_more = len(page) == PAGE_SIZE and ordered.count() > PAGE_SIZE
    return page, has_more


def list_cursor_payload(request_get, employee_id, agent_id):
    return {
        "v": 1,
        "fb": employee_id,
        "fa": agent_id,
        "ff": (request_get.get("from") or "").strip(),
        "ft": (request_get.get("to") or "").strip(),
        "fts": (request_get.get("from_ts") or "").strip(),
        "tts": (request_get.get("to_ts") or "").strip(),
    }


def decode_list_cursor(request_get, employee_id, agent_id):
    raw = (request_get.get("cursor") or "").strip()
    if not raw:
        return None
    data = decode_cursor(raw)
    expected = list_cursor_payload(request_get, employee_id, agent_id)
    if not data or {k: data.get(k) for k in expected} != expected:
        raise ServiceError("查询条件与游标不一致。", 400)
    try:
        after = (datetime.fromisoformat(data["ck"]), int(data["ce"]), uuid.UUID(data["cs"]))
    except (KeyError, TypeError, ValueError):
        raise ServiceError("分页游标无效。", 400) from None
    return after


def list_error_response(request, params, exc, authorized=False):
    """Re-render the conversation list with an inline error banner and preserved filters."""
    return render(
        request,
        "review_list.html",
        {
            "area": "runs",
            "title": "员工对话",
            "actor": request.actor,
            "error": str(exc),
            "rows": [],
            "agents": Agent.objects.order_by("name") if authorized else [],
            "filters": {
                k: (params.get(k) or "").strip() for k in ("employee", "agent", "from", "to")
            },
            "next_cursor": "",
            "tz_name": timezone.get_current_timezone_name(),
        },
        status=exc.status,
    )


@protected
@never_cache
@require_GET
def review_list(request):
    grant = None
    try:
        grant = require_grant(request)
        _, policy = grant
        lo, hi = parse_window(request.GET, allow_default=True)
        lo, hi = policy_window(policy, lo, hi)
        employee_id = resolve_user_ref(request.GET.get("employee"), "员工")
        agent_id = parse_id(request.GET.get("agent"), "Agent ID 无效。")
        after = decode_list_cursor(request.GET, employee_id, agent_id)
    except ServiceError as exc:
        return list_error_response(
            request, request.GET, exc, authorized=grant is not None
        )
    rows, has_more = session_rows(policy, employee_id, agent_id, lo, hi, after)
    names = resolve_names({row["actor"] for row in rows})
    status_labels = dict(Run._meta.get_field("status").choices)
    for row in rows:
        row["actor_name"] = names.get(row["actor"], "")
        row["status_display"] = status_labels.get(row["last_status"], row["last_status"] or "")
    next_cursor = ""
    if has_more:
        last = rows[-1]
        next_cursor = encode_cursor(
            {
                **list_cursor_payload(request.GET, employee_id, agent_id),
                # Pin the resolved window so pagination compares against the
                # timestamps the page itself carries, not the raw query params.
                "fts": lo.isoformat(),
                "tts": hi.isoformat(),
                "ck": last["last_at"].isoformat(),
                "ce": last["actor"],
                "cs": str(last["session_id"]),
            }
        )
    return render(
        request,
        "review_list.html",
        {
            "area": "runs",
            "title": "员工对话",
            "actor": request.actor,
            "rows": rows,
            "agents": Agent.objects.order_by("name"),
            "filters": {
                "employee": (request.GET.get("employee") or "").strip(),
                "agent": (request.GET.get("agent") or "").strip(),
                "from": (request.GET.get("from") or "").strip(),
                "to": (request.GET.get("to") or "").strip(),
            },
            "next_cursor": next_cursor,
            "ts_from": lo.isoformat(),
            "ts_to": hi.isoformat(),
            "tz_name": timezone.get_current_timezone_name(),
        },
    )


@protected
@never_cache
@require_GET
def review_confirm(request):
    grant = None
    try:
        grant = require_grant(request)
        _, policy = grant
        key = parse_key(request.GET)
        lo, hi = parse_window(request.GET, allow_default=True)
        lo, hi = policy_window(policy, lo, hi)
        base = visible_runs(policy, lo, hi).filter(
            actor=key["actor"], agent_id=key["agent_id"], session_id=key["session_id"]
        )
        if not base.exists():
            log_denied(
                request.actor.id,
                "404",
                target_actor_id=key["actor"],
                agent_id=key["agent_id"],
                session_id=key["session_id"],
                date_from=lo,
                date_to=hi,
            )
            raise ServiceError("该记录不可查阅。", 404)
    except ServiceError as exc:
        return list_error_response(
            request, request.GET, exc, authorized=grant is not None
        )
    agent = Agent.objects.filter(pk=key["agent_id"]).values("name", "archived").first() or {
        "name": f"Agent #{key['agent_id']}",
        "archived": True,
    }
    return render(
        request,
        "review_confirm.html",
        {
            "area": "runs",
            "title": "查阅确认",
            "actor": request.actor,
            "key": key,
            "employee_name": resolve_names({key["actor"]}).get(key["actor"]),
            "agent_name": agent["name"],
            "agent_archived": agent["archived"],
            "turns": base.count(),
            "reasons": ReviewAudit.REASONS,
            "date_from": range_labels(lo, hi)[0],
            "date_to": range_labels(lo, hi)[1],
            "ts_from": lo.isoformat(),
            "ts_to": hi.isoformat(),
            "tz_name": timezone.get_current_timezone_name(),
        },
    )


def decode_turn_cursor(request_post, key, reason):
    raw = (request_post.get("cursor") or "").strip()
    if not raw:
        return None
    data = decode_cursor(raw)
    expected = {
        "v": 2,
        "e": key["actor"],
        "a": key["agent_id"],
        "s": str(key["session_id"]),
        "f": (request_post.get("from") or "").strip(),
        "t": (request_post.get("to") or "").strip(),
        "fts": (request_post.get("from_ts") or "").strip(),
        "tts": (request_post.get("to_ts") or "").strip(),
        "r": reason,
    }
    if not data or {k: data.get(k) for k in expected} != expected:
        raise ServiceError("查询条件与游标不一致。", 400)
    try:
        after = (datetime.fromisoformat(data["ck"]), uuid.UUID(data["ci"]))
    except (KeyError, TypeError, ValueError):
        raise ServiceError("分页游标无效。", 400) from None
    return after


@protected
@require_POST
def review_read(request):
    grant = None
    key = None
    try:
        grant = require_grant(request)
        _, policy = grant
        key = parse_key(request.POST)
        reason = request.POST.get("reason", "")
        if reason not in dict(ReviewAudit.REASONS):
            raise ServiceError("请选择查阅理由。", 400)
        lo, hi = parse_window(request.POST)
        lo, hi = policy_window(policy, lo, hi)
        base = visible_runs(policy, lo, hi).filter(
            actor=key["actor"], agent_id=key["agent_id"], session_id=key["session_id"]
        )
        if not base.exists():
            log_denied(
                request.actor.id,
                "404",
                target_actor_id=key["actor"],
                agent_id=key["agent_id"],
                session_id=key["session_id"],
                date_from=lo,
                date_to=hi,
            )
            raise ServiceError("该记录不可查阅。", 404)
        after = decode_turn_cursor(request.POST, key, reason)
        rows = base.order_by("created_at", "id")
        if after:
            cursor_at, cursor_id = after
            rows = rows.filter(
                Q(created_at__gt=cursor_at) | Q(created_at=cursor_at, id__gt=cursor_id)
            )
        page = list(rows[:PAGE_SIZE])
        total = base.count()
        page_desc = f"本页 {len(page)} 轮 / 区间内共 {total} 轮"
        if page:
            page_desc += f" / 轮次 #{page[0].id}–{page[-1].id}"
        try:
            log_review(
                request.actor.id,
                "read",
                "ok",
                policy_version=policy.policy_version,
                target_actor_id=key["actor"],
                agent_id=key["agent_id"],
                session_id=key["session_id"],
                date_from=lo,
                date_to=hi,
                page_desc=page_desc,
                first_run_id=page[0].id if page else None,
                last_run_id=page[-1].id if page else None,
                reason=reason,
            )
        except Exception:
            logger.error(
                "查阅审计写入失败 operator=%s session=%s", request.actor.id, key["session_id"]
            )
            raise ServiceError("暂时无法登记本次查阅，请稍后重试。", 503) from None
    except ServiceError as exc:
        # 403 and 404 are already logged at their raise sites; 400s are recorded here
        # so every read attempt leaves a trail. Only fields parsed as typed values
        # are stored — raw POST input is never persisted.
        if exc.status == 400:
            log_denied(
                request.actor.id,
                "400",
                **(
                    {
                        "target_actor_id": key["actor"],
                        "agent_id": key["agent_id"],
                        "session_id": key["session_id"],
                    }
                    if key
                    else {}
                ),
            )
        return list_error_response(
            request, request.POST, exc, authorized=grant is not None
        )
    label_from, label_to = range_labels(lo, hi)
    next_cursor = ""
    if len(page) == PAGE_SIZE and rows.count() > PAGE_SIZE:
        last = page[-1]
        next_cursor = encode_cursor(
            {
                "v": 2,
                "e": key["actor"],
                "a": key["agent_id"],
                "s": str(key["session_id"]),
                "f": label_from,
                "t": label_to,
                # Pin the effective window, not the raw request values: a
                # date-only first read must paginate against the timestamps it
                # was actually served under, so later turns stay out.
                "fts": lo.isoformat(),
                "tts": hi.isoformat(),
                "r": reason,
                "ck": last.created_at.isoformat(),
                "ci": str(last.id),
            }
        )
    response = render(
        request,
        "review_read.html",
        {
            "area": "runs",
            "title": "只读查阅",
            "actor": request.actor,
            "key": key,
            "employee_name": resolve_names({key["actor"]}).get(key["actor"]),
            "agent": Agent.objects.filter(pk=key["agent_id"]).first(),
            "turns": page,
            "total": total,
            "page_desc": page_desc,
            "next_cursor": next_cursor,
            "date_from": label_from,
            "date_to": label_to,
            "ts_from": lo.isoformat(),
            "ts_to": hi.isoformat(),
            "reason_code": reason,
            "reason_label": dict(ReviewAudit.REASONS)[reason],
            "tz_name": timezone.get_current_timezone_name(),
        },
    )
    response["Cache-Control"] = "private, no-store"
    return response


def review_events(params):
    """Filtered, paginated review-audit listing for the console audit page."""
    rows = ReviewAudit.objects.order_by("-id")
    operator = resolve_user_ref(params.get("operator"), "查阅人")
    target = resolve_user_ref(params.get("target"), "目标员工")
    if operator is not None:
        rows = rows.filter(operator_id=operator)
    if target is not None:
        rows = rows.filter(target_actor_id=target)
    session = (params.get("session") or "").strip()
    if session:
        try:
            rows = rows.filter(session_id=uuid.UUID(session))
        except ValueError:
            raise ServiceError("会话编号无效。", 400) from None
    date_from = (params.get("from") or "").strip()
    date_to = (params.get("to") or "").strip()
    if date_from or date_to:
        if not (date_from and date_to):
            raise ServiceError("请同时填写开始与结束日期。", 400)
        window = parse_range(params)
        rows = rows.filter(created_at__gte=window[0], created_at__lt=window[1])
    try:
        page = max(1, int(params.get("page", "1")))
    except ValueError:
        raise ServiceError("页码无效。", 400) from None
    paginator = Paginator(rows, PAGE_SIZE)
    page_obj = paginator.page(min(page, paginator.num_pages or 1))
    return page_obj
