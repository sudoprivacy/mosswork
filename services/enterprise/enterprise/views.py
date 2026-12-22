import base64
import uuid
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryFile

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST

from . import catalog, review, runtime
from .access import manages, runnable, visible_agents, visible_runs
from .expert_keys import bind_model_key
from .forms import AgentForm, DraftForm
from .identity import ServiceError, bridge, identity, protected
from .models import Agent, Audit, Capability, Conversation, Event, Grant, Run, Version
from .monitor import overview


def checked(form):
    if not form.is_valid():
        raise ServiceError(
            "；".join(str(m) for errors in form.errors.values() for m in errors), 422
        )
    return form.cleaned_data


def go(url):
    return JsonResponse({"location": url})


def management(actor):
    if not (actor.admin or actor.manager and actor.department):
        raise ServiceError("需要管理权限。", 403)


def audit(actor, action, target):
    Audit.objects.create(actor=actor.id, action=action, target=str(target))


@require_GET
def ready(request):
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM enterprise_agent LIMIT 1")
    root = Path(settings.ENTERPRISE_WORKSPACE_ROOT)
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryFile(dir=root) as probe:
            probe.write(b"1")
            probe.flush()
    except OSError:
        return JsonResponse({"ok": False, "workspace": "unwritable"}, status=503)
    return JsonResponse({"ok": True})


@never_cache
@require_GET
def home(request):
    if not request.session.get("moss_id"):
        return render(request, "login.html", {"moss_login": settings.MOSS_LOGIN_URL})
    return page(request, "overview")


@protected
@require_GET
def page(request, area):
    actor = request.actor
    agents = visible_agents(actor).select_related("production").order_by("-updated_at")
    archived = area == "agents" and request.GET.get("archived") == "1"
    agents = agents.filter(archived=archived)
    runs = (
        visible_runs(actor)
        .filter(agent__archived=False)
        .select_related("agent", "version")
        .order_by("-created_at")
    )
    needle = request.GET.get("q", "").strip()
    run_agent = request.GET.get("agent", "")
    if run_agent.isdecimal():
        runs = runs.filter(agent_id=run_agent)
    titles = {
        "overview": "概览",
        "native": "从 moss-server 导入",
        "monitor": "运行监控",
        "agents": "企业 Agent",
        "resources": "资源库",
        "create": "创建企业智能体",
        "grants": "分发与授权",
        "runs": "Session / Trace",
        "audit": "管理审计",
        "models": "模型与额度",
        "credentials": "连接器凭证",
    }
    if area not in titles:
        raise ServiceError("页面不存在。", 404)
    if area in (
        "native",
        "monitor",
        "resources",
        "create",
        "grants",
        "audit",
        "models",
        "credentials",
    ):
        management(actor)
    if area == "audit" and not actor.admin:
        raise ServiceError("需要企业管理员权限。", 403)
    ctx = {
        "title": titles[area],
        "area": area,
        "actor": actor,
        "server_url": settings.MOSS_LOGIN_URL,
        "q": needle,
        "archived": archived,
        "count": agents.count(),
        "published": agents.filter(production__isnull=False, suspended=False).count(),
        "run_count": runs.values("session_id").distinct().count(),
        "agent_filter": run_agent,
    }
    if area == "grants" and not actor.admin:
        agents = agents.filter(department=actor.department)
    ctx["agents"] = agents.filter(name__icontains=needle)[:150]
    ctx["runs"] = runs[:100]
    if area == "runs":
        ctx["review_granted"] = review.review_grant(actor) is not None
    if area == "native":
        rows = bridge("native-agents", {"user_id": actor.id})["items"]
        imported = dict(
            visible_agents(actor)
            .filter(source_agent_id__isnull=False)
            .values_list("source_agent_id", "pk")
        )
        ctx["native"] = [
            {**r, "enterprise_id": imported.get(r["id"])}
            for r in rows
            if needle.casefold() in r["name"].casefold()
        ]
    elif area == "monitor":
        days = {"1": 1, "7": 7, "30": 30}.get(request.GET.get("days"), 1)
        window = runs.filter(created_at__gte=timezone.now() - timedelta(days=days))
        ctx.update(overview(window, days, request.GET.get("metric")))
        ctx["dau"] = (
            runs.filter(created_at__date=ctx["yesterday"])
            .values("actor")
            .distinct()
            .order_by()
            .count()
        )
        ctx["refresh"] = request.GET.get("refresh") == "1"
        ctx["stats"] = window.aggregate(
            calls=Count("pk"),
            sessions=Count("session_id", distinct=True),
            failed=Count("pk", filter=Q(status="failed")),
        )
        status = request.GET.get("status", "")
        ctx["statuses"] = Run._meta.get_field("status").choices
        ctx["status"] = status
        if status:
            window = window.filter(status=status)
        ctx["runs"] = window[:100]
    elif area in {"resources", "create"}:
        section = request.GET.get("category", "skill")
        ctx["category"] = section if section in {"skill", "expert", "connector"} else "skill"
        if request.GET.get("catalog") != "1":
            return render(request, "console.html", ctx)
        if area == "create":
            return picker_data(actor)
        ctx["source_catalog"] = catalog.catalog(actor, category=ctx["category"])
        if area == "resources":
            items = ctx["source_catalog"]["items"]
            if ctx["category"] == "skill":
                skills = [c for c in items if c["kind"] == "skill"]
                ctx["skill_catalog"] = {
                    "items": skills,
                    "selected": [
                        c["ref"]
                        for c in skills
                        if c["ref"].startswith(("package/", "workspace-skill/"))
                    ],
                }
                return JsonResponse(ctx["skill_catalog"], json_dumps_params={"ensure_ascii": False})
            else:
                entries = [c for c in items if c["kind"] == ctx["category"]]
                source = {"category": ctx["category"], "items": entries}
                if ctx["category"] == "connector":
                    types = bridge("credentials", {"user_id": actor.id})
                    source["types"] = types["types"]
                    tools = {c["ref"]: c["name"] for c in items if c["kind"] == "tool"}
                    for entry in entries:
                        entry["tools"] = [tools[r] for r in entry.get("members", []) if r in tools]
                    source["unavailable"] = ctx["source_catalog"].get("unavailable", [])
                return JsonResponse(source, json_dumps_params={"ensure_ascii": False})
    elif area == "credentials":
        ctx["credential_catalog"] = bridge("credentials", {"user_id": actor.id})
    elif area == "models":
        ctx["catalog"] = bridge("models", {"user_id": actor.id})
    elif area == "audit":
        if request.GET.get("kind") == "review":
            ctx["audit_kind"] = "review"
            ctx["audit_filters"] = {
                k: request.GET.get(k, "") for k in ("operator", "target", "session", "from", "to")
            }
            try:
                ctx["review_page"] = review.review_events(request.GET)
            except ServiceError as exc:
                ctx["error"] = str(exc)
                return render(request, "console.html", ctx, status=exc.status)
            ids = {a.operator_id for a in ctx["review_page"].object_list}
            ids.update(a.target_actor_id for a in ctx["review_page"].object_list if a.target_actor_id)
            names = review.resolve_names(ids)
            for a in ctx["review_page"].object_list:
                a.operator_name = names.get(a.operator_id, "")
                a.target_name = names.get(a.target_actor_id, "") if a.target_actor_id else ""
        else:
            ctx["audits"] = Audit.objects.order_by("-id")[:150]
    return render(request, "console.html", ctx)


def picker_data(actor, refs=()):
    source = catalog.catalog(
        actor,
        [r for r in refs if r.startswith(("market-", "connector/", "tool/"))],
        category="picker",
    )
    return JsonResponse(
        {key: source.get(key, []) for key in ("items", "unavailable", "unavailable_experts")},
        json_dumps_params={"ensure_ascii": False},
    )


@protected
@require_GET
def extra_resources(request, category):
    management(request.actor)
    result = catalog.catalog(request.actor, category=category)
    return JsonResponse(
        {key: result.get(key, []) for key in ("items", "unavailable", "unavailable_experts")},
        json_dumps_params={"ensure_ascii": False},
    )


@protected
@require_GET
def market_page(request):
    management(request.actor)
    offset = request.GET.get("offset", "0")
    query = request.GET.get("q", "")
    kind = request.GET.get("kind", "skill")
    if (
        kind not in {"skill", "expert"}
        or not offset.isdecimal()
        or len(offset) > 8
        or len(query) > 200
    ):
        raise ServiceError("分页参数或搜索词无效。", 400)
    result = bridge(
        "resource-choices",
        {
            "user_id": request.actor.id,
            "category": "market",
            "kind": kind,
            "offset": int(offset),
            "query": query,
        },
    )
    return JsonResponse(result, json_dumps_params={"ensure_ascii": False})


@protected
@require_GET
def detail(request, pk):
    actor = request.actor
    agent = get_object_or_404(visible_agents(actor).select_related("production"), pk=pk)
    manager = manages(actor, agent)
    tab = request.GET.get("tab", "config")
    if tab not in {"config", "versions", "capabilities", "access", "runtime"}:
        raise ServiceError("标签不存在。", 404)
    if not manager and tab != "config":
        raise ServiceError("需要管理权限。", 403)
    ctx = {
        "title": agent.name,
        "area": "agents",
        "actor": actor,
        "agent": agent,
        "manager": manager,
        "tab": tab,
        "run_key": uuid.uuid4(),
        "test_key": uuid.uuid4(),
    }
    try:
        runnable(actor, agent, "live")
        ctx["can_run"] = True
    except ServiceError:
        pass
    if manager:
        if tab == "config" and not agent.archived and request.GET.get("catalog") == "1":
            return picker_data(actor, agent.draft.get("resource_refs", []))
        if tab == "capabilities" and not agent.archived:
            refs = agent.draft.get("resource_refs", [])
            ctx["source_catalog"] = catalog.catalog(
                actor, [r for r in refs if r.startswith("market-skill/")], category="skill"
            )
            available = {c["ref"] for c in ctx["source_catalog"]["items"]}
            ctx["missing_refs"] = [
                r for r in agent.draft.get("resource_refs", []) if r not in available
            ]
            choices = ctx["source_catalog"]["items"]
            skills = [c for c in choices if c["kind"] == "skill"]
            labels = dict(zip(refs, agent.draft.get("resource_labels", [])))
            skills.extend(
                {"ref": ref, "name": labels.get(ref, ref), "group": "来源已失效", "missing": True}
                for ref in ctx["missing_refs"]
                if catalog.skill_ref(ref)
            )
            for c in Capability.objects.filter(
                pk__in=agent.draft.get("capabilities", []), kind="skill"
            ):
                skills.append({"ref": f"legacy/{c.pk}", "name": c.name, "group": "已有版本绑定"})
            ctx["skill_catalog"] = {
                "items": skills,
                "selected": [*refs, *(s["ref"] for s in skills if s["ref"].startswith("legacy/"))],
                "agent": agent.pk,
                "revision": agent.revision,
                "server": settings.MOSS_LOGIN_URL,
            }
        ctx["server_url"] = settings.MOSS_LOGIN_URL
        ctx.update(
            models=bridge("models", {"user_id": actor.id})["models"],
            resources=Capability.objects.filter(
                active=True, pk__in=agent.draft.get("capabilities", [])
            ).order_by("name"),
            versions=agent.versions.order_by("-number"),
            grants=agent.grants.order_by("kind", "subject"),
            runs=visible_runs(actor).filter(agent=agent).order_by("-created_at")[:50],
        )
    return render(request, "detail.html", ctx)


@protected
@require_GET
def market_icon(request, kind, version):
    management(request.actor)
    icon = bridge("market-icon", {"user_id": request.actor.id, "kind": kind, "version_id": version})
    return HttpResponse(
        base64.b64decode(icon["content"]),
        content_type=icon["mime"],
        headers={
            "Cache-Control": "private, max-age=3600",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Content-Type-Options": "nosniff",
        },
    )


@protected
@require_GET
def skill_library(request, pk=None):
    if pk is None:
        management(request.actor)
    else:
        agent = get_object_or_404(visible_agents(request.actor), pk=pk)
        if not manages(request.actor, agent):
            raise ServiceError("需要管理权限。", 403)
    offset = request.GET.get("offset", "0")
    if not offset.isdecimal() or len(offset) > 9:
        raise ServiceError("分页参数无效。", 422)
    return JsonResponse(
        bridge("skill-library", {"user_id": request.actor.id, "offset": int(offset)})
    )


@protected
@require_POST
@sensitive_post_parameters()
def connector_key(request):
    management(request.actor)
    values = {
        name: request.POST.get(name, "")
        for name in ("instance_id", "kind", "display_name", "secret", "client_id")
    }
    credentials = {
        name.removeprefix("credential."): value
        for name, value in request.POST.items()
        if name.startswith("credential.") and value.strip()
    }
    if credentials:
        values.pop("secret")
        values.pop("client_id")
        values["credentials"] = credentials
    result = bridge("connector-key", {**values, "user_id": request.actor.id})
    audit(request.actor, "配置企业连接器凭证", result["instance_id"])
    return go("/console/credentials")


@protected
@require_POST
def market_install(request, operation):
    management(request.actor)
    payload = {
        k: request.POST[k]
        for k in ("version_id", "package_id", "name", "token")
        if request.POST.get(k)
    }
    return JsonResponse(bridge(operation, {**payload, "user_id": request.actor.id}))


def create_package_skill(request, actor):
    slug = request.POST.get("slug", "").strip()
    content = request.POST.get("content", "").strip()
    if not slug or not content:
        raise ServiceError("请填写技能名称和指令。", 422)
    return bridge(
        "create-shared-skill",
        {
            "user_id": actor.id,
            "package_id": request.POST.get("package_id", ""),
            "slug": slug,
            "content": content,
        },
    )


@protected
@require_POST
def library_create_skill(request):
    management(request.actor)
    return JsonResponse(create_package_skill(request, request.actor))


@protected
@require_POST
@transaction.atomic
def create(request):
    actor = request.actor
    management(actor)
    data = checked(AgentForm(request.POST))
    department = (
        request.POST.get("department", "").strip()[:128] if actor.admin else actor.department
    )
    bindings = catalog.draft_bindings(actor, request.POST.getlist("resource_refs"))
    agent = Agent.objects.create(**data, owner=actor.id, department=department, draft=bindings)
    audit(actor, "创建智能体", agent.pk)
    return go(f"/agents/{agent.pk}")


@protected
@require_POST
def import_agent(request):
    actor = request.actor
    management(actor)
    source = request.POST.get("source_id", "")
    if not 0 < len(source) <= 255:
        raise ServiceError("请选择 moss-server 智能体。", 422)
    data = bridge("native-agent", {"user_id": actor.id, "source_id": source})
    with transaction.atomic():
        agent, created = Agent.objects.get_or_create(
            source_agent_id=source,
            defaults={
                "owner": actor.id,
                "department": actor.department,
                "name": data["name"][:100],
                "description": data["description"][:500],
                "draft": {"prompt": data["prompt"], "model": data["model"], "capabilities": []},
            },
        )
        if not manages(actor, agent):
            raise ServiceError("该智能体已由其他部门管理。", 403)
        if created:
            audit(actor, "从 moss-server 导入草稿", agent.pk)
    return go(f"/agents/{agent.pk}")


@protected
@require_POST
@transaction.atomic
@sensitive_post_parameters("model_key")
def change(request, pk, action):
    actor = request.actor
    agent = get_object_or_404(Agent.objects.select_for_update(), pk=pk)
    if not manages(actor, agent):
        raise ServiceError("需要智能体管理权限。", 403)
    if str(agent.revision) != request.POST.get("revision"):
        raise ServiceError("页面内容已更新，请刷新后重新操作。", 409)
    if action in ("archive", "restore"):
        if (
            action == "archive"
            and agent.run_set.filter(status__in=("running", "dispatching")).exists()
        ):
            raise ServiceError("请先完成当前运行。", 409)
        agent.archived = action == "archive"
        agent.revision += 1
        agent.save(update_fields=["archived", "revision", "updated_at"])
        audit(actor, "归档智能体" if agent.archived else "恢复归档", pk)
        return go("/console/agents?archived=1" if agent.archived else f"/agents/{pk}")
    if agent.archived:
        raise ServiceError("请先恢复已归档的智能体。", 409)
    tab = "config"
    if action == "draft":
        form = DraftForm(request.POST)
        form.fields["capabilities"].queryset = Capability.objects.filter(
            active=True, pk__in=agent.draft.get("capabilities", [])
        )
        data = checked(form)
        refs = request.POST.getlist("resource_refs")
        bindings = catalog.draft_bindings(actor, refs)
        provider = data["model"].split("/", 1)[0]
        credential = (
            agent.draft.get("model_credential")
            if agent.draft.get("model", "").split("/", 1)[0] == provider
            else None
        )
        key = request.POST.get("model_key", "").strip()
        if key:
            model_catalog = bridge("models", {"user_id": actor.id})
            endpoint = model_catalog.get("endpoints", {}).get(provider)
            if data["model"] not in model_catalog["models"] or not endpoint or len(key) > 8192:
                raise ServiceError("请选择可用模型并填写有效的模型 Key。", 422)
            credential = bind_model_key(agent, data["model"], key, endpoint)
        elif request.POST.get("use_shared_key"):
            credential = None
        agent.name = data["name"]
        agent.description = data["description"]
        agent.draft = {
            "prompt": data["prompt"],
            "model": data["model"],
            "capabilities": [c.pk for c in data["capabilities"]],
            **bindings,
            **({"model_credential": credential} if credential else {}),
        }
    elif action in {"add-skill", "remove-skill", "create-skill"}:
        ref = request.POST.get("ref", "")
        refs = list(agent.draft.get("resource_refs", []))
        labels = dict(zip(refs, agent.draft.get("resource_labels", [])))
        if action == "create-skill":
            item = create_package_skill(request, actor)
            ref = item["ref"]
            labels[ref] = item["name"]
            refs.append(ref)
        elif action == "add-skill":
            if not catalog.skill_ref(ref):
                raise ServiceError("请选择有效的技能。", 422)
            choices = catalog.resolve_choices(actor, [ref])
            labels[ref] = choices[0]["name"]
            refs.append(ref)
        elif ref.startswith("legacy/"):
            legacy = Capability.objects.filter(
                pk__in=agent.draft.get("capabilities", []), kind="skill"
            )
            agent.draft["capabilities"] = [
                c
                for c in agent.draft.get("capabilities", [])
                if f"legacy/{c}" != ref or not legacy.filter(pk=c).exists()
            ]
        elif catalog.skill_ref(ref):
            refs = [r for r in refs if r != ref]
        else:
            raise ServiceError("请选择有效的技能。", 422)
        agent.draft["resource_refs"] = list(dict.fromkeys(refs))
        agent.draft["resource_labels"] = [labels.get(r, r) for r in agent.draft["resource_refs"]]
        tab = "capabilities"
    elif action == "publish":
        manifest = runtime.snapshot(agent.draft, actor)
        if agent.production and agent.production.manifest == manifest:
            raise ServiceError("草稿与生产版本相同。", 409)
        models = bridge("models", {"user_id": actor.id})["models"]
        if manifest["model"] not in models:
            raise ServiceError("当前模型不可用。", 422)
        latest = agent.versions.order_by("-number").first()
        agent.production = Version.objects.create(
            agent=agent,
            number=latest.number + 1 if latest else 1,
            manifest=manifest,
            author=actor.id,
        )
        tab = "versions"
    elif action == "rollback":
        version = request.POST.get("version", "")
        if not version.isdecimal():
            raise ServiceError("请选择版本。", 422)
        agent.production = get_object_or_404(Version, agent=agent, pk=version)
        tab = "versions"
    elif action in ("suspend", "resume"):
        agent.suspended = action == "suspend"
    elif action in ("grant", "revoke"):
        kind = request.POST.get("kind")
        subject = request.POST.get("subject", "").strip()
        if kind == "all":
            if not actor.admin:
                raise ServiceError("全员分发需要企业管理员权限。", 403)
            subject = "*"
        elif kind == "user" and subject.isdecimal() and 0 < int(subject) < 2**63:
            if action == "grant" or not actor.admin:
                target = identity(int(subject))
                if not actor.admin and target.department != actor.department:
                    raise ServiceError("员工超出部门管理范围。", 403)
            subject = str(int(subject))
        elif kind == "department" and 0 < len(subject) <= 128:
            if not actor.admin and subject != actor.department:
                raise ServiceError("部门超出管理范围。", 403)
        else:
            raise ServiceError("请填写有效的授权对象。", 422)
        grants = Grant.objects.filter(agent=agent, kind=kind, subject=subject)
        if action == "grant":
            bound_tools = [
                c["id"]
                for c in (agent.production.manifest["capabilities"] if agent.production else [])
                if c["kind"] == "tool" and str(c["id"]) in request.POST.getlist("tools")
            ]
            grants.update_or_create(
                agent=agent,
                kind=kind,
                subject=subject,
                defaults={
                    "can_run": request.POST.get("can_run") == "on",
                    "tools": bound_tools if request.POST.get("restrict_tools") else None,
                },
            )
        else:
            grants.delete()
        tab = "access"
    else:
        raise ServiceError("操作不存在。", 404)
    agent.revision += 1
    agent.save()
    target = f"Agent {pk}"
    if tab == "access":
        target += f" · {kind} {subject}"
    if tab == "versions":
        target += f" · v{agent.production.number}"
    audit(actor, action, target)
    return go(f"/agents/{pk}?tab={tab}")


@protected
@require_POST
def start(request, pk):
    run = run_turn(request.actor, pk, request.POST)
    return go(f"/runs/{run.id}")


def run_turn(actor, pk, data):
    mode = data.get("mode")
    question = data.get("question", "").strip()
    try:
        key = uuid.UUID(data.get("key", ""))
    except ValueError:
        raise ServiceError("请求标识无效，请刷新。", 422)
    if mode not in ("live", "test") or not 0 < len(question) <= 16000:
        raise ServiceError("请填写问题（最多 16000 字）。", 422)
    resume = data.get("session", "")
    try:
        session_id = uuid.UUID(resume) if resume else uuid.uuid4()
    except ValueError:
        raise ServiceError("会话标识无效。", 422)
    with transaction.atomic():
        agent = get_object_or_404(Agent.objects.select_for_update(), pk=pk)
        runnable(actor, agent, mode)
        old = Run.objects.filter(actor=actor.id, request_key=key).first()
        if old:
            if (
                old.agent_id != pk
                or old.mode != mode
                or old.question != question
                or (resume and old.session_id != session_id)
            ):
                raise ServiceError("请求标识已被使用。", 409)
            return old
        if mode == "test" and not resume and data.get("revision") != str(agent.revision):
            raise ServiceError("草稿已更新，请刷新。", 409)
        version = agent.production if mode == "live" else None
        if mode == "live":
            if resume:
                conversation = (
                    Conversation.objects.select_for_update()
                    .filter(pk=session_id, agent=agent, actor=actor.id, hidden=False)
                    .first()
                )
                if conversation is None:
                    raise ServiceError("会话不存在。", 404)
                version = conversation.version
            else:
                conversation = Conversation.objects.create(
                    pk=session_id, agent=agent, actor=actor.id, version=version
                )
            conversation.last_active = timezone.now()
            if not conversation.title:
                conversation.title = question[:100]
            conversation.save(update_fields=["title", "last_active"])
        if resume:
            previous = (
                Run.objects.filter(agent=agent, actor=actor.id, mode=mode, session_id=session_id)
                .order_by("-created_at")
                .first()
            )
            if previous and previous.status in {"running", "dispatching"}:
                raise ServiceError("上一次请求尚未结束。", 409)
            if mode == "test" and not previous:
                raise ServiceError("会话不存在。", 404)
        manifest = (
            version.manifest
            if version
            else (previous.manifest if resume else runtime.snapshot(agent.draft, actor))
        )
        run = Run.objects.create(
            agent=agent,
            version=version,
            session_id=session_id,
            manifest=manifest,
            actor=actor.id,
            request_key=key,
            mode=mode,
            question=question,
        )
        Event.objects.create(run=run, message="接收试跑请求" if mode == "test" else "接收员工请求")
    runtime.infer(run)
    run.refresh_from_db()
    return run


@protected
@require_GET
def trace(request, pk):
    run = get_object_or_404(visible_runs(request.actor).select_related("agent", "version"), pk=pk)
    own = run.actor == request.actor.id
    turns = list(
        visible_runs(request.actor)
        .filter(session_id=run.session_id, agent=run.agent, actor=run.actor, mode=run.mode)
        .prefetch_related("events")
        .order_by("created_at")
    )
    can_reply = own and turns[-1].status not in {"running", "dispatching"}
    if can_reply:
        try:
            runnable(request.actor, run.agent, run.mode)
        except ServiceError:
            can_reply = False
    return render(
        request,
        "trace.html",
        {
            "area": "runs",
            "title": run.agent.name,
            "actor": request.actor,
            "run": run,
            "show_content": own,
            "next_key": uuid.uuid4(),
            "turns": turns,
            "can_reply": can_reply,
            "review_notice": review.review_notice_data() if run.mode == "live" else None,
        },
    )
