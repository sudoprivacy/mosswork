from django.db.models import Q

from .identity import ServiceError
from .models import Agent, Grant, Run


def manages(actor, agent):
    return actor.admin or (
        actor.manager and bool(actor.department) and actor.department == agent.department
    )


def subjects(actor):
    q = Q(kind="all") | Q(kind="user", subject=str(actor.id))
    if actor.department:
        q |= Q(kind="department", subject=actor.department)
    return q


def visible_agents(actor):
    if actor.admin:
        return Agent.objects.all()
    assigned = Grant.objects.filter(subjects(actor)).values("agent_id")
    scope = Q(archived=False, pk__in=assigned, production__isnull=False, suspended=False)
    if actor.manager and actor.department:
        scope |= Q(department=actor.department)
    return Agent.objects.filter(scope)


def runnable(actor, agent, mode):
    if agent.archived:
        raise ServiceError("智能体已归档。", 409)
    if agent.suspended:
        raise ServiceError("智能体已停用。", 409)
    if mode == "test":
        if not manages(actor, agent):
            raise ServiceError("需要智能体管理权限。", 403)
    elif not agent.production_id or not agent.grants.filter(subjects(actor), can_run=True).exists():
        raise ServiceError("当前账号没有运行授权。", 403)


def visible_runs(actor):
    if actor.admin:
        return Run.objects.all()
    q = Q(actor=actor.id)
    if actor.manager and actor.department:
        q |= Q(agent__department=actor.department)
    return Run.objects.filter(q)


def allowed_caps(actor, run):
    caps = run.manifest["capabilities"]
    if run.mode == "test":
        return caps
    scopes = list(
        run.agent.grants.filter(subjects(actor), can_run=True).values_list("tools", flat=True)
    )
    if None in scopes:
        return caps
    allowed = {cap for scope in scopes for cap in scope}
    return [c for c in caps if c["kind"] != "tool" or c["id"] in allowed]
