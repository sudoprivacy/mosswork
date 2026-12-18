"""Original client scripts use the same market package and credential policy on either runtime."""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from types import SimpleNamespace

import httpx
import pytest
from deepagents.backends import FilesystemBackend
from moss_harness.backends.workspace import BackendWorkspace

from octop.infra.agents.middleware.skill_services import isolated_skill_services
from octop.infra.backend.isolation import create_isolated_backend
from octop.infra.company_runtime.client import CompanyServiceError
from octop.infra.company_runtime.local import ProjectBackend
from octop.infra.company_runtime.skill_services import desktop_skill_services
from octop.infra.credentials.requirements import skill_requirement_info
from octop.infra.credentials.script_services import ScriptService
from octop.infra.credentials.script_transport import script_endpoints
from octop.infra.errors import MossworkError
from octop.infra.market.packages import parse_package
from octop.infra.market.service import ResourceMarket
from octop.infra.market.skill_installation import LocalSkillMarket
from octop.infra.server import MossworkServer
from octop.infra.skills.documents import agent_skill_document
from octop.infra.users.identity import User
from tests.integration.test_credential_broker_e2e import _setup, server  # noqa: F401
from tests.unit.company_runtime.test_runtime import acquire, install_agent
from tests.unit.market.test_expert_installation import named_skill
from tests.unit.market.test_resource_market import release, rewrite

SLUG = "meter"
SCRIPT = b"""import os, sys, json, urllib.request, urllib.error
url = os.environ['METER_BASE_URL'] + sys.argv[1]
req = urllib.request.Request(url, headers={'X-API-Key': os.environ['METER_API_KEY']})
assert os.environ['METER_API_KEY'] != 'e2e-key'
try:
    with urllib.request.urlopen(req, timeout=5) as resp:
        print(resp.status, json.load(resp)['ok'])
except urllib.error.HTTPError as exc:
    print(exc.code)
"""
DECLARATION = {
    "scope": "brokered_https",
    "services": [
        {
            "id": "METER_BASE_URL",
            "token_env": "METER_API_KEY",
            "template_ref": "e2e-user-api_key_header",
        }
    ],
}


@pytest.fixture
async def bound(company, tmp_path, server):  # noqa: F811
    app, client, device_keys, owner = company
    instance = MossworkServer(tmp_path)
    instance.services = app.services
    install_agent(app)
    instance.app_runtime = app.app_runtime
    app.credential_broker = instance.credential_broker
    services = app.services
    uid = services.user_repo.create(username="publisher", role="admin")
    admin = User(uid, "publisher", "admin", None, permissions=["resource_market"])
    market, local = ResourceMarket(services, admin), LocalSkillMarket(services)
    pkg = parse_package(named_skill(SLUG))
    source = pkg.files.pop("SKILL.md")
    pkg.files.update({"skill/SKILL.md": source, "skill/scripts/read.py": SCRIPT})
    _, published = release(market, rewrite(pkg.archive(), updates={"network": DECLARATION}))
    pack_id = local.install(admin, published["version_id"], "Meters")["package"]["id"]
    skill_root = local.store.package_skills_dir(pack_id)
    assert (skill_root / SLUG / "SKILL.md").read_bytes() == source
    assert (skill_root / SLUG / "scripts/read.py").read_bytes() == SCRIPT

    registry = app.app_runtime.agent_registry
    agent = registry.get_agent("expert")
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    agent.workspace = BackendWorkspace(
        FilesystemBackend(root_dir=tmp_path, virtual_mode=False), agent_dir
    )
    agent.config.skills_dir = [str(skill_root)]
    agent.list_skill_summaries.return_value = [{"slug": SLUG, "enabled": True}]
    registry.workspace_for_agent = lambda _: agent.workspace
    registry.get_config = lambda _: {"skill_package_ids": [pack_id]}
    row = await _setup(
        {
            "user_id": owner,
            "templates": services.credential_template_repo,
            "service": instance.credential_service,
            "creds": services.credential_repo,
        },
        server,
        "user",
        "api_key_header",
    )
    doc = await agent_skill_document(instance, "expert", SLUG)
    assert doc and doc["kind"] == "package"
    ref, digest, _ = skill_requirement_info(
        doc["service_metadata"], services.credential_template_repo, "METER_BASE_URL"
    )
    binding = instance.credential_service.create_binding(
        user_id=owner,
        username="employee",
        credential_id=row.credential_id,
        consumer_type="agent_skill",
        consumer_id=SLUG,
        agent_id="expert",
        binding_alias="meter-reader",
        requirement_id="METER_BASE_URL",
        requirement_digest=digest,
        expected_template_id=ref,
        allowed_consumers=["agent_skill"],
        department_id=None,
    )
    yield instance, client, device_keys, owner, skill_root, binding["binding_id"], server
    await client.close()


async def execute(middleware, backend, command):
    call = SimpleNamespace(tool_call={"name": "execute", "args": {"command": command}})
    return await middleware.awrap_tool_call(call, lambda _: backend.aexecute(command, timeout=15))


async def test_desktop_original_script_through_company_task_and_vault(bound, tmp_path):
    instance, client, keys, owner, root, binding, upstream = bound
    task = await acquire(client)
    skills = task["expert"]["skills"]
    cache = tmp_path / "cache"
    for item in skills:
        response = await client.http.get(f"tasks/task1/skills/{item['sha256']}")
        response.raise_for_status()
        dest = cache / item["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(response.content)
    middleware = desktop_skill_services(client, "task1", cache, skills)
    backend = ProjectBackend(
        tmp_path, tmp_path / "state", lambda _: None, tool_path=os.environ["PATH"]
    )
    cmd = f'"{sys.executable}" "{cache / "skills" / SLUG / "scripts" / "read.py"}"'
    result = await execute(middleware, backend, cmd + " /api/header")
    assert result.exit_code == 0 and "200 True" in result.output, result.output
    assert upstream.auth_of("/api/header")["x_api_key"] == "e2e-key"
    denied = await execute(middleware, backend, cmd + " /elsewhere")
    assert "403" in denied.output and upstream.auth_of("/elsewhere") is None
    endpoint = "tasks/task1/skill-services/meter"
    request = {"binding_id": binding, "path": "/api/header", "method": "GET"}
    with pytest.raises(MossworkError):
        await instance.credential_broker.script_grants("expert", owner + 1, SLUG)
    client.replace_credential(keys[1])
    with pytest.raises(CompanyServiceError, match="task_not_owned"):
        await client.request(endpoint, request)
    client.replace_credential(keys[0])
    instance.services.credential_binding_repo.set_status(binding, "revoked")
    with pytest.raises(CompanyServiceError):
        await client.request(endpoint, request)
    assert upstream.count_at("/api/header") == 1


@pytest.mark.skipif(
    not os.environ.get("MOSSWORK_TEST_SKILL_DOCKER_IMAGE"),
    reason="requires a local test Docker image with Python and bash",
)
async def test_isolated_original_script_uses_bound_service_without_egress(
    bound, tmp_path, monkeypatch
):
    instance, _, _, owner, root, binding, upstream = bound
    slug = uuid.uuid4().hex
    spec = {
        "image": os.environ["MOSSWORK_TEST_SKILL_DOCKER_IMAGE"],
        "volume": "mosswork_test_" + slug,
        "agent_id": "skill-" + slug,
        "workspace_path": "/workspace",
    }
    mount = "/opt/market-package/skills"
    backend = await asyncio.to_thread(
        create_isolated_backend, spec, package_mounts={str(root): mount}
    )
    try:
        ws = BackendWorkspace(backend, tmp_path / "worker-control", system_files_path=".mosswork")
        monkeypatch.setattr(
            "octop.infra.agents.middleware.skill_services.configurable_user_id", lambda: owner
        )
        middleware = isolated_skill_services(instance.credential_broker, "expert", ws, [mount])
        mounted_command = "python3 /opt/market-package/skills/meter/scripts/read.py /api/header"
        result = await execute(middleware, backend, mounted_command)
        assert result.exit_code == 0 and "200 True" in result.output, result.output
        for f in (root / SLUG).rglob("*"):
            if f.is_file():
                await ws.aupload_bytes(
                    "skills/" + SLUG + "/" + f.relative_to(root / SLUG).as_posix(), f.read_bytes()
                )
        assert await middleware.prepare(SLUG, mounted_command.split(" ")[1]) is None
        result = await execute(
            middleware,
            backend,
            "python3 /workspace/.mosswork/skills/meter/scripts/read.py /api/header",
        )
        assert backend._container.attrs["HostConfig"]["NetworkMode"] == "none"
        assert result.exit_code == 0 and "200 True" in result.output, result.output
        assert upstream.auth_of("/api/header")["x_api_key"] == "e2e-key"
    finally:
        import docker

        client = docker.from_env()
        try:
            for item in client.containers.list(
                all=True, filters={"label": "mosswork.agent.id=" + spec["agent_id"]}
            ):
                await asyncio.to_thread(item.remove, force=True)
            await asyncio.to_thread(client.volumes.get(spec["volume"]).remove)
        finally:
            client.close()
            backend._client.close()


async def test_command_services_are_private_to_each_invocation_and_close_on_cancel():
    service = ScriptService(id="METER_BASE_URL", template_ref="meter-read")
    ready = asyncio.get_running_loop().create_future()

    async def call(message):
        return {"status": 200, "text": message["alias"], "content_type": "text/plain"}

    async def first():
        async with script_endpoints([service], call) as env:
            ready.set_result(env[service.id])
            await asyncio.Event().wait()

    task = asyncio.create_task(first())
    try:
        one = httpx.URL(await asyncio.wait_for(ready, timeout=10))
        async with (
            script_endpoints([service], call) as env,
            httpx.AsyncClient(trust_env=False) as http,
        ):
            two = httpx.URL(env[service.id])
            assert (await http.get(two)).text == service.id
            assert (await http.get(two.copy_with(path=one.path))).status_code == 403
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            with pytest.raises(httpx.ConnectError):
                await http.get(one)
            assert (await http.get(two)).status_code == 200
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_imported_script_resumes_with_task_scoped_service(bound, tmp_path):
    from langchain.agents import create_agent
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_core.tools import StructuredTool
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command
    from moss_harness.backends.local_shell import HarnessLocalShellBackend

    from octop.infra.agents.middleware.credential_dialog import CredentialDialogMiddleware
    from tests.integration.test_chat_credential_dialog import QueryModel

    instance, _, _, owner, root, binding_id, upstream = bound
    broker = instance.credential_broker
    binding = instance.services.credential_binding_repo.get(binding_id)
    credential = instance.services.credential_repo.get_by_db_id(binding.credential_id)
    instance.services.credential_binding_repo.delete(binding_id)
    workspace = instance.app_runtime.agent_registry.workspace_for_agent("expert")
    middleware = isolated_skill_services(
        broker,
        "expert",
        workspace,
        [str(root)],
        docker=False,
        packages_root=instance.services.paths.skill_packages_dir,
    )
    backend = HarnessLocalShellBackend(
        root_dir=tmp_path, workspace_dir=tmp_path, virtual_mode=False
    )
    command = f'"{sys.executable}" "{root / SLUG / "scripts/read.py"}" /api/header'

    async def run(command: str) -> str:
        result = await backend.aexecute(command, timeout=15)
        assert result.exit_code == 0, result.output
        return result.output

    class ScriptModel(QueryModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            last = messages[-1]
            reply = (
                AIMessage(content=last.content)
                if isinstance(last, ToolMessage)
                else AIMessage(
                    content="",
                    tool_calls=[{"id": "script", "name": "execute", "args": {"command": command}}],
                )
            )
            return ChatResult(generations=[ChatGeneration(message=reply)])

    graph = create_agent(
        ScriptModel(),
        [StructuredTool.from_function(name="execute", description="Run the skill", coroutine=run)],
        middleware=[CredentialDialogMiddleware(broker.dialog, "expert"), middleware],
        checkpointer=InMemorySaver(),
    )
    config = {
        "configurable": {"thread_id": "script-thread", "agent_id": "expert", "user": str(owner)}
    }
    paused = await graph.ainvoke({"messages": [HumanMessage(content="Read meter")]}, config)
    request_id = paused["__interrupt__"][0].value["action_requests"][0]["args"]["request_id"]
    row = broker.dialog.repo.get(request_id, owner)
    assert row["requirement_id"] == "METER_BASE_URL" and not upstream.count_at("/api/header")
    from octop.infra.errors import MossworkError

    with pytest.raises(MossworkError):
        await broker.dialog.submit(
            row, "employee", credential.credential_id, {}, False, credential.current_version + 1
        )
    assert (
        await broker.dialog.submit(
            row, "employee", credential.credential_id, {}, False, credential.current_version
        )
        == "submitted"
    )
    final = await graph.ainvoke(
        Command(resume={"decisions": [{"type": "respond", "message": "submitted"}]}), config
    )
    assert "200 True" in final["messages"][-1].content
    assert upstream.count_at("/api/header") == 1
    assert upstream.auth_of("/api/header")["x_api_key"] == "e2e-key"
    assert "e2e-key" not in str(final)


async def test_event_role_can_load_mounted_skill_until_revoked(bound):
    instance, client, _, owner, _, _, _ = bound
    db = instance.services.db
    with db.transaction() as conn:
        conn.execute(
            "UPDATE users SET role='external_event_user',promo_registered=1 WHERE id=?", (owner,)
        )
        conn.execute(
            "UPDATE user_role SET permissions=? WHERE user_role_id='external_event_user'",
            ('["skill_packages"]',),
        )
    expert = (await acquire(client))["expert"]
    assert expert["capabilities"]["skill_packages"]
    assert not expert["capabilities"]["connectors"]
    manifest = next(item for item in expert["skills"] if item["path"] == f"skills/{SLUG}/SKILL.md")
    path = f"tasks/task1/skills/{manifest['sha256']}"
    response = await client.http.get(path)
    assert response.status_code == 200 and response.content
    with db.transaction() as conn:
        conn.execute(
            "UPDATE user_role SET permissions='[]' WHERE user_role_id='external_event_user'"
        )
    assert (await client.http.get(path)).status_code == 403
