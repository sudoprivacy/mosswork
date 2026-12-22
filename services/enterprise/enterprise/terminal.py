"""Private adapter for authenticated moss-server terminals."""

import json
import secrets

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .access import subjects, visible_agents
from .conversations import handle_threads
from .identity import ServiceError, identity
from .models import Run
from .review import review_notice_data
from .views import run_turn


@csrf_exempt
@require_POST
def terminal(request, action):
    key = settings.MOSS_RUNTIME_SECRET
    if len(key) < 32 or not secrets.compare_digest(
        request.headers.get("Authorization", "").encode(), ("Bearer " + key).encode()
    ):
        return JsonResponse({"error": "Forbidden"}, status=403)
    data = json.loads(request.body)
    try:
        actor = identity(data["user_id"])
        agents = visible_agents(actor).filter(
            production__isnull=False, suspended=False, archived=False
        )
        if action == "catalog":
            return JsonResponse(
                {
                    "agents": [
                        {
                            "id": a.pk,
                            "name": a.name,
                            "description": a.description,
                            "version": a.production.number,
                            "model": a.production.manifest["model"],
                            "can_run": a.grants.filter(subjects(actor), can_run=True).exists(),
                        }
                        for a in agents.select_related("production").order_by("name")
                    ]
                }
            )
        if action == "review-notice":
            return JsonResponse(review_notice_data())
        agent = agents.filter(pk=data["agent"]).first()
        if not agent:
            return JsonResponse({"error": "智能体不可用"}, status=404)
        if action in {
            "threads",
            "new-thread",
            "edit-thread",
            "hide-thread",
            "thread-history",
            "thread-state",
        }:
            return JsonResponse(handle_threads(actor, agent, action, data))
        if action == "turn":
            run = run_turn(actor, agent.pk, {**data, "mode": "live"})
            return JsonResponse(
                {
                    "session": str(run.session_id),
                    "id": str(run.id),
                    "status": run.status,
                    "answer": run.answer,
                    "status_label": run.get_status_display(),
                }
            )
        if action == "history":
            rows = Run.objects.filter(agent=agent, actor=actor.id, mode="live").order_by(
                "-created_at"
            )[:100]
            return JsonResponse(
                {
                    "turns": [
                        {
                            "id": str(r.id),
                            "session": str(r.session_id),
                            "question": r.question,
                            "answer": r.answer,
                            "status": r.status,
                            "version": r.version.number,
                        }
                        for r in reversed(rows)
                    ]
                }
            )
        return JsonResponse({"error": "Unknown operation"}, status=404)
    except ServiceError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
