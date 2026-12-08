"""Translate employee conversations into the mosswork thread and history formats."""

from django.db.models import Exists, OuterRef

from .access import runnable
from .identity import ServiceError
from .models import Conversation, Run


def thread_data(thread):
    return {
        "thread_id": str(thread.pk),
        "session_key": str(thread.pk),
        "title": thread.title or "New Chat",
        "created_at": int(thread.created_at.timestamp()),
        "last_active": int(thread.last_active.timestamp()),
        "pinned": thread.pinned,
        "model_ref": thread.version.manifest["model"],
        "has_messages": getattr(thread, "has_messages", False),
        "channel_type": "dashboard",
        "execution_location": "server",
        "cloud_task": True,
    }


def handle_threads(actor, agent, action, data):
    runnable(actor, agent, "live")
    turns = Run.objects.filter(agent=agent, actor=actor.id, mode="live")
    threads = Conversation.objects.filter(agent=agent, actor=actor.id, hidden=False).select_related(
        "version"
    )
    if action == "threads":
        rows = threads.annotate(has_messages=Exists(turns.filter(session_id=OuterRef("pk"))))
        return {
            "threads": [
                thread_data(t) for t in rows.order_by("-pinned", "-last_active")[: data["limit"]]
            ]
        }
    if action == "new-thread":
        return thread_data(
            Conversation.objects.create(agent=agent, actor=actor.id, version=agent.production)
        )
    thread = threads.filter(pk=data["session"]).first()
    if not thread:
        raise ServiceError("会话不存在。", 404)
    if action == "hide-thread":
        threads.filter(pk=thread.pk).update(hidden=True)
        return {}
    if action == "edit-thread":
        keys = []
        for key in ("title", "pinned"):
            if key in data:
                setattr(thread, key, data[key])
                keys.append(key)
        if keys:
            thread.save(update_fields=keys)
    result = thread_data(thread)
    if action in {"thread-history", "thread-state"}:
        rows = turns.filter(session_id=thread.pk).order_by("-created_at")
        latest = rows.first()
        result["turn_active"] = bool(latest and latest.status in ("running", "dispatching"))
        if action == "thread-history":
            limit, offset = data["limit"], data["offset"]
            selected = rows[offset // 2 : (offset + limit + 1) // 2 + 1]
            messages = []
            for row in selected:
                common = {"timestamp": int(row.created_at.timestamp() * 1000)}
                messages.extend(
                    [
                        dict(
                            common,
                            id=f"{row.id}-a",
                            role="assistant",
                            content=row.answer or row.get_status_display(),
                        ),
                        dict(common, id=f"{row.id}-u", role="user", content=row.question),
                    ]
                )
            page = messages[offset % 2 : offset % 2 + limit + 1]
            result.update(
                messages=list(reversed(page[:limit])),
                has_more=len(page) > limit,
                offset=offset,
                limit=limit,
            )
    return result
