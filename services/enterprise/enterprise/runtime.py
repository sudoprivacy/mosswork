import logging

from django.db import transaction

from .access import allowed_caps, runnable
from .catalog import resolve_choices
from .identity import ServiceError, bridge, identity
from .models import Audit, Capability, Event, Run


def snapshot(draft, actor):
    if not draft.get("prompt") or not draft.get("model"):
        raise ServiceError("请先保存提示词和模型。", 422)
    ids = draft.get("capabilities", [])
    records = list(
        Capability.objects.filter(pk__in=ids, active=True)
        .order_by("pk")
        .values(
            "id",
            "name",
            "kind",
            "instruction",
            "connector",
            "tool",
            "fixed_arguments",
            "credential_owner",
        )
    )
    if len(records) != len(ids):
        raise ServiceError("资源已停用，请更新草稿。", 409)
    records.extend(resolve_choices(actor, draft.get("resource_refs", []), for_runtime=True))
    return {
        "prompt": draft["prompt"],
        "model": draft["model"],
        "capabilities": records,
        **(
            {"model_credential": draft["model_credential"]} if draft.get("model_credential") else {}
        ),
    }


def authority(run):
    actor = identity(run.actor)
    run.agent.refresh_from_db()
    runnable(actor, run.agent, run.mode)
    caps = allowed_caps(actor, run)
    ids = [c["id"] for c in caps if "ref" not in c]
    if Capability.objects.filter(pk__in=ids, active=True).count() != len(ids):
        raise ServiceError("绑定资源已停用。", 403)
    return caps


def finish(run, status, message, **fields):
    with transaction.atomic():
        for key, value in fields.items():
            setattr(run, key, value)
        run.status = status
        run.save(update_fields=["status", "updated_at", *fields])
        Event.objects.create(run=run, message=message)


def invoke(payload):
    from .harness import enterprise_turn

    try:
        return enterprise_turn(bridge, payload)
    except ServiceError:
        raise
    except Exception as exc:
        logging.getLogger(__name__).warning("Enterprise runtime failure (%s)", type(exc).__name__)
        raise ServiceError("模型执行失败，请检查模型配置及运行服务。") from exc


def infer(run, tool_result=None):
    try:
        caps = authority(run)
        history = list(
            Run.objects.filter(session_id=run.session_id, actor=run.actor, status="completed")
            .exclude(pk=run.pk)
            .order_by("-created_at")
            .values("question", "answer")[:6]
        )
        payload = {
            "user_id": run.actor,
            "run_id": str(run.id),
            "agent_id": str(run.agent_id),
            "session_id": str(run.session_id),
            "mode": run.mode,
            "manifest": {**run.manifest, "capabilities": caps},
            "history": [
                {"question": h["question"][:4000], "answer": h["answer"][:4000]}
                for h in reversed(history)
            ],
            "question": run.question,
            "tool_result": tool_result,
        }
        result = invoke(payload)
        if "tokens" in result:
            Event.objects.create(
                run=run, message=f"模型调用 · {run.manifest['model']} · {result['tokens']} tokens"
            )
        if result.get("call") and tool_result is None:
            call = result["call"]
            allowed = {c["id"]: c for c in caps if c["kind"] == "tool"}
            cap = allowed.get(call.get("capability_id"))
            if not cap or not isinstance(call.get("arguments"), dict):
                raise ServiceError("模型返回了未授权的工具。", 403)
            call = {
                "capability_id": cap["id"],
                "arguments": {**call["arguments"], **cap["fixed_arguments"]},
            }
            if result.get("decision") == "allow":
                finish(run, "dispatching", "只读工具已获授权 · " + cap["name"], pending=call)
                dispatch(run, approved=False)
            else:
                finish(run, "approval", "工具调用等待审批 · " + cap["name"], pending=call)
        elif isinstance(result.get("answer"), str) and result["answer"]:
            finish(run, "completed", "模型已返回结果", answer=result["answer"])
        else:
            raise ServiceError("模型未返回可显示的结果。")
    except ServiceError as exc:
        finish(run, "failed", str(exc), answer=str(exc))


def decide(actor, run_id, approve):
    from .access import manages

    with transaction.atomic():
        run = Run.objects.select_for_update().get(pk=run_id)
        if not manages(actor, run.agent) or actor.id == run.actor:
            raise ServiceError("需要其他有权限的管理员审批。", 403)
        if run.status != "approval":
            raise ServiceError("该审批已经处理。", 409)
        action = "批准工具调用" if approve else "拒绝工具调用"
        finish(run, "dispatching" if approve else "rejected", action)
        Audit.objects.create(actor=actor.id, action=action, target=str(run.id))
    if approve:
        dispatch(run, approved=True)


def dispatch(run, approved):
    try:
        caps = authority(run)
        cap = next((c for c in caps if c["id"] == run.pending["capability_id"]), None)
        if not cap:
            raise ServiceError("工具授权已撤销。", 403)
        result = bridge(
            "tool",
            {
                "user_id": run.actor,
                "run_id": str(run.id),
                "approved": approved,
                "connector": cap["connector"],
                "connector_kind": cap.get("connector_kind"),
                "credential_owner": cap.get("credential_owner"),
                "instance_id": cap.get("instance_id"),
                "tool": cap["tool"],
                "arguments": {**run.pending["arguments"], **cap["fixed_arguments"]},
            },
        )
        if result.get("status") != "completed":
            finish(run, "unknown", "工具执行结果待核实")
            return
        Event.objects.create(run=run, message="工具执行完成 · " + cap["name"])
        infer(run, str(result.get("content", ""))[:30000])
    except ServiceError as exc:
        finish(run, "failed" if exc.status == 403 else "unknown", str(exc))
