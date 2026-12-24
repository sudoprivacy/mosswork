"""Real Nexus node, controller, local model fixture and primary chat."""

import asyncio
import json
import os
import re
import shutil

import pytest

from octop.infra.agents.acp_chat import register_acp_agent
from tests.support.app import mosswork_client, write_mosswork_config
from tests.support.auth import auth_header, bootstrap_admin
from tests.support.http import chat_ws_path, serve_http, ws_chat_turn, ws_connect
from tests.support.managed_acp import managed_node, provider


@pytest.mark.skipif(
    not os.environ.get("MOSSWORK_TEST_NEXUS_DAEMON"), reason="Requires Nexus release artifacts"
)
@pytest.mark.parametrize(
    ("engine", "cohost"),
    [
        ("deepagent", False),
        ("sudocode", False),
        pytest.param(
            "sudocode",
            True,
            id="cohost",
            marks=pytest.mark.skipif(
                not os.environ.get("MOSSWORK_TEST_COHOST_PATH"), reason="Requires nexusd-cohost"
            ),
        ),
    ],
)
async def test_managed_primary_chat(tmp_mosswork_home, tmp_path, engine, cohost):
    requests = []
    home = tmp_mosswork_home
    write_mosswork_config(home)
    async with serve_http(provider(requests)) as url:
        native = engine == "sudocode" and os.environ.get("MOSSWORK_NATIVE_MEMORY") == "1"
        with managed_node(
            tmp_path / "runtime",
            engine=engine,
            cohost=cohost,
            url=url,
            memory=b"remote-observation" if native else None,
        ) as live:
            profile = live.profile
            async with mosswork_client(home, patch_llm=False) as (client, setup):
                await bootstrap_admin(client, home)
                owner = setup.services.user_repo.get_by_username("admin").id
                aid = register_acp_agent(
                    setup.services.repos,
                    owner,
                    "Remote",
                    profile,
                    engine=engine,
                    transport="nexus",
                    template="sudoapi-ops" if engine == "sudocode" else None,
                )
            previous = None
            for turn in (1, 2):
                async with mosswork_client(home, patch_llm=False) as (client, server):
                    auth = await auth_header(client)
                    if turn == 1:
                        tid = (
                            await client.post(f"/api/agents/{aid}/threads", headers=auth)
                        ).json()["thread_id"]
                    async with asyncio.timeout(80):
                        async with ws_connect(client._mosswork_app, chat_ws_path(aid, auth)) as ws:
                            await ws.send_json(
                                {"type": "user_turn", "thread_id": tid, "text": f"question-{turn}"}
                            )
                            frames = await ws.drain_turn(timeout=65)
                    actual = "".join(f["content"] for f in frames if f["type"] == "token")
                    assert actual == f"isolated-result-{turn}", (frames, len(requests))
                    sid = server.services.repos.acp_repo.resolve(aid, tid, owner).session_id
                    assert sid and (previous is None or sid == previous)
                    previous = sid
                    if native and turn == 2:

                        async def memory(op, *, auth=auth, **data):
                            result = await client.post(
                                f"/api/agents/{aid}/memory/documents",
                                headers=auth,
                                json=dict(op=op, **data),
                            )
                            assert result.status_code == 200, result.status_code
                            return result.json()

                        assert "login.md" in (await memory("list")).get("ids", [])
                        doc = await memory("read", id="login.md")
                        assert doc["content"] == "remote-observation"
                        changed = await memory(
                            "replace",
                            id="login.md",
                            revision=doc["revision"],
                            content="edited-on-node",
                        )
                        assert changed.get("content") == "edited-on-node", changed.get("kind")
                        assert (await memory("delete", id="login.md", revision=doc["revision"]))[
                            "kind"
                        ] == "conflict"
                        assert (
                            await memory("delete", id="login.md", revision=changed["revision"])
                        )["kind"] == "deleted"
                        assert "login.md" not in (await memory("list"))["ids"]
                        assert (
                            server.services.repos.acp_repo.resolve(aid, tid, owner).session_id
                            == sid
                        )
            assert len(requests) == 2
            context = json.dumps(requests[-1]["messages"])
            assert "question-1" in context and "isolated-result-1" in context

            if engine == "sudocode":
                assert context.count("MerlionToken") == 1
                assert "/admin/accounts" in context
                assert requests[0]["messages"][0] == requests[1]["messages"][0]
                if cohost:
                    system = requests[0]["messages"][0]["content"]
                    assert not re.search(r"/proc/\d+(?:\.\d+)?/workspace\b", system)
                    assert f"/agents/operator-acp/workspaces/{tid}" in system
                assert requests[0].get("tools") == requests[1].get("tools")
            else:
                assert "MerlionToken" not in context


@pytest.mark.skipif(
    not os.environ.get("MOSSWORK_TEST_COHOST_PATH"), reason="Requires nexusd-cohost"
)
async def test_cohost_two_agents_share_one_owner_runtime(tmp_mosswork_home, tmp_path):
    """Two dashboard agents share one real daemon, including after a host restart."""
    home, requests = tmp_mosswork_home, []
    write_mosswork_config(home)
    async with serve_http(provider(requests)) as url:
        with managed_node(tmp_path / "runtime", engine="sudocode", url=url, cohost=True) as live:
            primary = live.profile
            secondary = primary.with_name("secondary")
            shutil.copytree(primary, secondary)
            manifest = secondary / "nexus.json"
            config = json.loads(manifest.read_bytes())
            config["agent_id"] = "operator-secondary"
            manifest.write_text(json.dumps(config))
            async with mosswork_client(home, patch_llm=False) as (client, app):
                await bootstrap_admin(client, home)
                owner = app.services.user_repo.get_by_username("admin").id
                a, b = [
                    register_acp_agent(
                        app.services.repos, owner, profile.name, profile, transport="nexus"
                    )
                    for profile in (primary, secondary)
                ]

            agents = (a, b, a)
            threads, ids = [], {}
            for iteration in range(2):
                async with mosswork_client(home, patch_llm=False) as (client, app):
                    auth = await auth_header(client)
                    repo = app.services.repos.acp_repo
                    for slot, agent in enumerate(agents):
                        if not iteration:
                            result = await client.post(f"/api/agents/{agent}/threads", headers=auth)
                            threads.append(result.json()["thread_id"])
                        tid = threads[slot]
                        text = f"private-{slot}-{iteration}"
                        async with ws_connect(
                            client._mosswork_app, chat_ws_path(agent, auth)
                        ) as ws:
                            await ws.send_json(
                                {"type": "user_turn", "thread_id": tid, "text": text}
                            )
                            frames = await ws.drain_turn(timeout=65)
                        assert any(f["type"] == "token" for f in frames), frames
                        sid = repo.resolve(agent, tid, owner).session_id
                        assert sid and ids.setdefault(tid, sid) == sid
                        history = json.dumps(requests[-1]["messages"])
                        assert text in history and f"private-{slot}-0" in history
                        assert f"/workspaces/{tid}" in history
                        for other in range(len(agents)):
                            if slot != other:
                                assert f"private-{other}-" not in history
                    assert len(set(ids.values())) == len(agents)
                    with pytest.raises(PermissionError):
                        repo.resolve(b, threads[0], owner)
            assert len(requests) == 2 * len(agents)


@pytest.mark.skipif(
    not os.environ.get("MOSSWORK_TEST_NEXUS_DAEMON")
    or os.environ.get("MOSSWORK_NATIVE_MEMORY") != "1",
    reason="Requires managed Nexus and SudoCode with native memory and host skills",
)
async def test_remote_observation_to_existing_local_session(tmp_mosswork_home, tmp_path):
    """Share the reviewed procedure only. Rollback and withdrawal need no new chat."""
    from tests.support.sudocode_loopback import model_app, reviewed_skill_turn, write_profile

    remote_requests, local_requests, calls = [], [], []
    home = tmp_mosswork_home
    write_mosswork_config(home)
    template = "sudoapi-ops"

    def tool(_):
        return calls.pop() if calls else None

    async with (
        serve_http(provider(remote_requests)) as node_url,
        serve_http(model_app(local_requests, tool=tool)) as local_url,
    ):
        with managed_node(
            tmp_path / "ops", engine="sudocode", url=node_url, memory=b"private-remote-observation"
        ) as live:
            profile = live.profile
            local_profile = home / "local-operator"
            write_profile(local_profile, local_url)
            async with mosswork_client(home, patch_llm=False) as (client, setup):
                await bootstrap_admin(client, home)
                owner = setup.services.user_repo.get_by_username("admin").id
                remote = register_acp_agent(
                    setup.services.repos,
                    owner,
                    "Remote",
                    profile,
                    transport="nexus",
                    template=template,
                )
                local = register_acp_agent(
                    setup.services.repos, owner, "Local", local_profile, template=template
                )
            async with mosswork_client(home, patch_llm=False) as (client, server):
                auth = await auth_header(client)
                repo = server.services.repos.acp_repo

                async def start(aid):
                    tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()[
                        "thread_id"
                    ]
                    await ws_chat_turn(client, aid, auth, thread_id=tid, text="initial turn")
                    sid = repo.resolve(aid, tid, owner).session_id
                    assert sid
                    return tid, sid

                rid, remote_session = await start(remote)
                tid, session = await start(local)
                assert remote_session != session

                async def memory(aid):
                    return (
                        await client.post(
                            f"/api/agents/{aid}/memory/documents",
                            headers=auth,
                            json={"op": "read", "id": "login.md"},
                        )
                    ).json()

                observed = await memory(remote)
                assert observed["content"] == "private-remote-observation"
                assert (await memory(local))["kind"] == "missing"

                async def publish(version, procedure):
                    data = {
                        "template": template,
                        "id": "login.md",
                        "revision": observed["revision"],
                        "slug": "inspect-health",
                        "version": version,
                        "description": "Read service health",
                        "procedure": procedure,
                        "verification": "Confirm the local result.",
                    }
                    proposal = await client.post(
                        f"/api/market/agents/{remote}/skill-proposals", headers=auth, json=data
                    )
                    assert proposal.status_code == 200, proposal.text
                    draft = proposal.json()
                    path = "/api/market/drafts/" + draft["draft_id"]
                    diff = (await client.get(path + "/skill-diff", headers=auth)).json()
                    assert procedure in diff["diff"] and observed["content"] not in str(diff)
                    reviewed = await client.post(
                        path + "/review",
                        headers=auth,
                        json={
                            "expected_sha256": diff["object_sha256"],
                            "reviewed_template": template,
                            "expected_version": diff["expected_version"],
                            "action": "publish",
                        },
                    )
                    assert reviewed.status_code == 200, reviewed.text
                    resource = draft["resource_id"]
                    return resource, server.services.resource_market_repo.resource(resource)[
                        "recommended_version_id"
                    ]

                async def use(version, expected):
                    key = "host:inspect-health@" + version
                    calls.append(key)
                    before = len(local_requests)
                    approved = await reviewed_skill_turn(
                        client, local, auth, tid, "read the current procedure", key
                    )
                    if expected:
                        assert approved
                    assert len(local_requests) == before + 2
                    assert local_requests[-1]["system"] == local_requests[0]["system"]
                    assert local_requests[-1]["tools"] == local_requests[0]["tools"]
                    result = str(local_requests[-1]["messages"][-1])
                    if expected:
                        assert expected in result
                    else:
                        assert "Step Alpha" not in result and "Step Bravo" not in result
                    assert repo.resolve(local, tid, owner).session_id == session

                resource, first = await publish("1.0.0", "Step Alpha")
                await use(first, "Step Alpha")
                _, second = await publish("1.1.0", "Step Bravo")
                await use(first, None)
                await use(second, "Step Bravo")
                base = "/api/market/resources/" + resource
                assert (
                    await client.put(
                        base + "/recommendation",
                        headers=auth,
                        json={"version_id": first, "expected_version_id": second},
                    )
                ).status_code == 204
                await use(first, "Step Alpha")
                assert (
                    await client.put(base + "/listing", headers=auth, json={"listed": False})
                ).status_code == 204
                await use(first, None)
                assert observed["content"] not in str(local_requests)
                assert (
                    repo.resolve(remote, rid, owner).session_id == remote_session
                    and len(remote_requests) == 1
                )
