import uuid
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.test import Client, TestCase

from enterprise.identity import Actor, ServiceError
from enterprise.models import Agent, Audit, Capability, Event, Run

ADMIN = Actor(1, "管理员", "", True, False)
EMPLOYEE = Actor(2, "员工", "finance", False, False)
OTHER = Actor(3, "其他员工", "ops", False, False)
MANAGER = Actor(4, "部门管理员", "finance", False, True)


class ConsoleFlow(TestCase):
    def setUp(self):
        self.actors = {a.id: a for a in [ADMIN, EMPLOYEE, OTHER, MANAGER]}

        def identity(uid, session_ref=None):
            if uid not in self.actors:
                raise ServiceError("账号已停用", 403)
            return self.actors[uid]

        for module in ["enterprise.identity", "enterprise.views", "enterprise.runtime"]:
            self.enterContext(patch(module + ".identity", side_effect=identity))
        self.enterContext(patch("enterprise.views.bridge", return_value={"models": ["m/demo"]}))
        self.gateway = self.enterContext(
            patch("enterprise.runtime.bridge", return_value={"answer": "已完成"})
        )
        self.enterContext(
            patch(
                "enterprise.runtime.invoke",
                side_effect=lambda payload: self.gateway("infer", payload),
            )
        )
        self.enterContext(patch("enterprise.catalog.bridge", return_value={"items": []}))
        self.login(ADMIN)
        self.client.post("/api/agents", {"name": "预算", "department": "finance"})
        self.agent = Agent.objects.get()
        self.base = f"/api/agents/{self.agent.pk}/"
        self.change("draft", name="预算", prompt="查询预算", model="m/demo")

    def login(self, actor):
        session = self.client.session
        session["moss_id"] = actor.id
        session.save()

    def test_switch_accounts_preserves_authorization_request(self):
        with self.settings(
            MOSS_LOGIN_URL="https://login.example.test",
            MOSS_OAUTH_SECRET="s" * 48,
            ORIGIN="https://console.example.test",
        ):
            self.assertEqual(
                urlsplit(self.client.get("/auth/login").url).path, "/enterprise-oauth/authorize"
            )
            self.assertEqual(self.client.get("/auth/login?prompt=login").status_code, 302)
            self.client.post("/auth/logout")
            self.assertNotIn("moss_id", self.client.session)
            url = urlsplit(self.client.get("/auth/login").url)
            self.assertEqual((url.netloc, url.path), ("login.example.test", "/login"))
            target = urlsplit(parse_qs(url.query)["return_to"][0])
            self.assertEqual(target.path, "/enterprise-oauth/authorize")
            params = parse_qs(target.query)
            self.assertEqual(params["redirect_uri"], ["https://console.example.test/auth/callback"])
            self.assertIn("code_challenge", params)
            self.assertIn("state", params)

    def test_catalog_loads_after_form_and_requires_management(self):
        with patch("enterprise.catalog.bridge", return_value={"items": []}) as choices:
            for path in ["/console/create", "/console/resources", f"/agents/{self.agent.pk}"]:
                self.assertContains(self.client.get(path), "catalog-loader.js")
            choices.assert_not_called()
            self.assertEqual(self.client.get("/console/create?catalog=1").json()["items"], [])
            self.assertEqual(choices.call_args.args[1]["category"], "picker")
            self.assertEqual(self.client.get("/console/resources?catalog=1").json()["items"], [])
            self.assertEqual(choices.call_args.args[1]["category"], "skill")
        path = "/api/resources/market?offset=18&q=demo"
        with patch("enterprise.views.bridge", return_value={"items": [], "more": False}) as bridge:
            self.assertFalse(self.client.get(path).json()["more"])
            self.assertEqual(bridge.call_args.args[1]["offset"], 18)
            self.login(EMPLOYEE)
            self.assertEqual(self.client.get(path).status_code, 403)

    def change(self, action, **data):
        self.agent.refresh_from_db()
        return self.client.post(self.base + action, {"revision": self.agent.revision, **data})

    def start(self, **data):
        return self.client.post(
            self.base + "session",
            {"key": uuid.uuid4(), "mode": "live", "question": "预算？", **data},
        )

    def publish(self):
        self.assertEqual(self.change("publish").status_code, 200)
        self.change("grant", kind="department", subject="finance", can_run="on")

    def test_pinned_session_release_rollback(self):
        self.publish()
        self.login(EMPLOYEE)
        key = uuid.uuid4()
        self.assertEqual(self.start(key=key).status_code, 200)
        self.start(key=key)
        self.assertEqual(Run.objects.count(), 1)
        first = Run.objects.get()
        self.login(ADMIN)
        self.change("draft", name="预算", prompt="新版提示", model="m/demo")
        self.change("publish")
        self.login(EMPLOYEE)
        self.start(session=str(first.session_id))
        self.start()
        self.assertEqual(
            list(Run.objects.order_by("created_at").values_list("version__number", flat=True)),
            [1, 1, 2],
        )
        self.login(ADMIN)
        self.change("rollback", version=first.version_id)
        self.login(EMPLOYEE)
        self.start()
        self.assertEqual(Run.objects.latest("created_at").version_id, first.version_id)
        self.login(OTHER)
        self.assertEqual(self.client.get(f"/runs/{first.id}").status_code, 404)
        self.assertEqual(self.start(session=str(first.session_id)).status_code, 403)

    def test_conflict_and_suspend(self):
        self.assertEqual(self.change("draft", revision=0).status_code, 409)
        self.publish()
        self.change("suspend")
        self.login(EMPLOYEE)
        self.assertEqual(self.start().status_code, 409)
        self.assertFalse(Run.objects.exists())

    def test_discover_only_and_csrf(self):
        self.publish()
        self.change("grant", kind="user", subject=str(OTHER.id))
        self.login(OTHER)
        self.assertContains(self.client.get(f"/agents/{self.agent.pk}"), "仅允许查看")
        self.assertEqual(self.start().status_code, 403)
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.post("/api/agents", {"name": "x"}).status_code, 403)
        self.assertEqual(Client().post("/api/agents", {}).status_code, 401)

    def test_revoked_tool_is_denied_at_dispatch(self):
        cap = Capability.objects.create(
            kind="tool",
            name="报销",
            connector="erp",
            tool="request",
            fixed_arguments={"department": "finance"},
        )
        # Existing deployed drafts may already bind a legacy connector.
        self.agent.refresh_from_db()
        self.agent.draft["capabilities"] = [cap.id]
        self.agent.save(update_fields=["draft"])
        self.publish()
        self.login(EMPLOYEE)

        def revoke_after_model(action, payload):
            self.agent.grants.filter(kind="department").update(tools=[])
            return {"call": {"capability_id": cap.pk, "arguments": {"department": "other"}}}

        self.gateway.side_effect = revoke_after_model
        self.start()
        run = Run.objects.get()
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.pending["arguments"], {"department": "finance"})
        self.assertEqual(self.gateway.call_count, 1)

    def test_granted_write_executes_once_and_thread_continues(self):
        cap = Capability.objects.create(kind="tool", name="报销", connector="erp", tool="request")
        # Existing deployed drafts may already bind a legacy connector.
        self.agent.refresh_from_db()
        self.agent.draft["capabilities"] = [cap.id]
        self.agent.save(update_fields=["draft"])
        self.publish()
        self.login(EMPLOYEE)
        self.gateway.side_effect = [
            {"call": {"capability_id": cap.pk, "arguments": {}}},
            {"status": "completed", "content": "OK"},
            {"answer": "完成"},
        ]
        key = uuid.uuid4()
        self.start(key=key)
        self.start(key=key)
        run = Run.objects.get()
        self.assertEqual(run.status, "completed")
        self.assertEqual(
            [c.args[0] for c in self.gateway.call_args_list], ["infer", "tool", "infer"]
        )
        self.assertTrue(self.gateway.call_args_list[1].args[1]["approved"])
        self.assertTrue(Event.objects.filter(run=run, message="工具执行完成 · 报销").exists())
        self.gateway.side_effect = [{"answer": "继续"}]
        self.start(session=str(run.session_id))
        self.assertEqual(Run.objects.latest("created_at").answer, "继续")

    def test_manager_boundaries_and_live_identity(self):
        self.login(MANAGER)
        self.assertEqual(self.change("grant", kind="all", subject="*").status_code, 403)
        self.assertEqual(self.change("grant", kind="user", subject=str(OTHER.id)).status_code, 403)
        del self.actors[MANAGER.id]
        self.assertEqual(self.client.get("/console/agents").status_code, 403)

    def test_native_import_retries_preserve_draft_and_archive(self):
        endpoint = "/api/agents/import"
        data = {"source_id": "local-id"}
        with patch(
            "enterprise.views.bridge",
            return_value={
                "name": "原生助手",
                "description": "业务说明",
                "model": "m/demo",
                "prompt": "原始指令",
            },
        ) as upstream:
            self.login(EMPLOYEE)
            self.assertEqual(self.client.post(endpoint, data).status_code, 403)
            upstream.assert_not_called()
            self.login(ADMIN)
            self.assertEqual(self.client.post(endpoint, data).status_code, 200)
            item = Agent.objects.get(source_agent_id="local-id")
            self.assertEqual(item.draft["prompt"], "原始指令")
            item.draft["prompt"] = "企业修改"
            item.save()
            self.assertEqual(self.client.post(endpoint, data).status_code, 200)
            item.refresh_from_db()
            self.assertEqual(item.draft["prompt"], "企业修改")
            self.assertEqual(Audit.objects.filter(action="从 moss-server 导入草稿").count(), 1)
            base = f"/api/agents/{item.pk}/"
            self.assertEqual(
                self.client.post(base + "archive", {"revision": item.revision}).status_code, 200
            )
            self.assertNotContains(self.client.get("/"), "原生助手")
            self.assertContains(self.client.get("/console/agents?archived=1"), "原生助手")
            self.assertEqual(
                self.client.post(
                    base + "session", {"key": uuid.uuid4(), "mode": "test", "question": "测试"}
                ).status_code,
                409,
            )
            item.refresh_from_db()
            self.assertEqual(
                self.client.post(base + "restore", {"revision": item.revision}).status_code, 200
            )
            self.assertContains(self.client.get("/"), "原生助手")

    def test_monitor_counts_distinct_sessions_and_filters_runs(self):
        self.publish()
        self.login(EMPLOYEE)
        self.start()
        first = Run.objects.get()
        self.gateway.side_effect = ServiceError("模型不可用")
        self.start(session=str(first.session_id))
        self.login(ADMIN)
        page = self.client.get("/console/monitor", {"status": "failed"})
        self.assertEqual(page.context["stats"], {"sessions": 1, "calls": 2, "failed": 1})
        self.assertEqual([r.status for r in page.context["runs"]], ["failed"])
        self.login(OTHER)
        self.assertEqual(self.client.get("/console/monitor").status_code, 403)

    def test_terminal_visibility_history_and_revocation(self):
        key = "t" * 40
        headers = {"Authorization": "Bearer " + key}
        client = Client()

        def terminal(action, uid, **data):
            return client.post(
                "/internal/terminal/" + action,
                {"user_id": uid, "agent": self.agent.pk, **data},
                content_type="application/json",
                headers=headers,
            )

        self.publish()
        with (
            self.settings(MOSS_RUNTIME_SECRET=key),
            patch("enterprise.terminal.identity", side_effect=self.actors.__getitem__),
        ):
            self.assertEqual(client.post("/internal/terminal/catalog").status_code, 403)
            self.assertEqual(terminal("catalog", OTHER.id).json()["agents"], [])
            self.assertTrue(terminal("catalog", EMPLOYEE.id).json()["agents"][0]["can_run"])
            data = {"key": str(uuid.uuid4()), "question": "预算？"}
            first = terminal("turn", EMPLOYEE.id, **data).json()
            self.assertEqual(first["status"], "completed")
            self.assertEqual(terminal("turn", EMPLOYEE.id, **data).json()["id"], first["id"])
            self.assertEqual(terminal("history", ADMIN.id).json()["turns"], [])
            self.assertEqual(len(terminal("history", EMPLOYEE.id).json()["turns"]), 1)
            self.change("revoke", kind="department", subject="finance")
            self.assertEqual(terminal("history", EMPLOYEE.id).status_code, 404)
            self.assertEqual(terminal("turn", EMPLOYEE.id, **data).status_code, 404)

    def test_trial_can_continue_from_original_link_after_draft_changes(self):
        self.agent.refresh_from_db()
        self.start(mode="test", revision=self.agent.revision)
        first = Run.objects.get()
        self.change("draft", name="预算", prompt="新草稿", model="m/demo")
        self.assertEqual(self.start(mode="test", session=str(first.session_id)).status_code, 200)
        second = Run.objects.latest("created_at")
        self.assertEqual(second.manifest, first.manifest)
        page = self.client.get(f"/runs/{first.id}")
        self.assertContains(page, 'aria-label="继续提问"')
        self.assertEqual(len(page.context["turns"]), 2)
        self.assertNotContains(page, 'class="drawer"')

    def test_mosswork_resource_picker_and_published_instruction(self):
        ref = "package/test/demo"
        item = {"ref": ref, "group": "测试技能包", "name": "预算检查", "kind": "skill"}
        prompt = "先核对申请金额"

        def choices(path, data):
            self.assertEqual(path, "resource-choices")
            return {"items": [{**item, **({"instruction": prompt} if ref in data["refs"] else {})}]}

        with patch("enterprise.catalog.bridge", side_effect=choices):
            self.assertContains(self.client.get(f"/agents/{self.agent.pk}?tab=capabilities"), ref)
            self.assertEqual(
                self.change(
                    "draft", name="预算", prompt="查询", model="m/demo", resource_refs=["unknown"]
                ).status_code,
                409,
            )
            self.assertEqual(
                self.change(
                    "draft", name="预算", prompt="查询", model="m/demo", resource_refs=[ref]
                ).status_code,
                200,
            )
            self.agent.refresh_from_db()
            self.assertEqual(self.agent.draft["resource_refs"], [ref])
            self.assertNotIn(prompt, str(self.agent.draft))
            self.publish()
            self.login(EMPLOYEE)
            self.assertEqual(self.start().status_code, 200)
            self.assertEqual(
                self.gateway.call_args.args[1]["manifest"]["capabilities"][0]["instruction"], prompt
            )
            self.assertFalse(Capability.objects.exists())

    def test_create_with_mosswork_bindings_and_pin_connector_tools(self):
        skill = {
            "ref": "workspace-skill/a/b",
            "kind": "skill",
            "group": "我的专家",
            "name": "检查",
            "instruction": "核对",
        }
        expert = {
            "ref": "market-expert/v",
            "kind": "expert",
            "group": "市场",
            "name": "财务",
            "instruction": "审核",
        }
        tool = {
            "ref": "tool/ref",
            "kind": "tool",
            "group": "预算",
            "name": "查询",
            "tool": "lookup",
            "input_schema": {"type": "object", "required": ["account"]},
            "connector": "budget",
            "credential_owner": ADMIN.id,
            "instance_id": "private-budget",
        }
        connector = {
            "ref": "connector/budget",
            "kind": "connector",
            "group": "已配置连接器",
            "name": "预算",
            "members": [tool["ref"]],
        }
        refs = [r["ref"] for r in (skill, expert, connector, tool)]
        with patch(
            "enterprise.catalog.bridge", return_value={"items": [skill, expert, connector, tool]}
        ):
            self.assertContains(self.client.get("/console/create"), "binding-options")
            response = self.client.post("/api/agents", {"name": "财务助手", "resource_refs": refs})
            self.assertEqual(response.status_code, 200)
            self.agent = Agent.objects.get(name="财务助手")
            self.base = f"/api/agents/{self.agent.pk}/"
            self.assertEqual(self.agent.draft["resource_refs"], refs)
            self.assertEqual(
                self.change(
                    "draft", name="财务助手", prompt="协助", model="m/demo", resource_refs=refs
                ).status_code,
                200,
            )
            self.assertEqual(self.change("publish").status_code, 200)
            self.agent.refresh_from_db()
            caps = self.agent.production.manifest["capabilities"]
            self.assertEqual([item["kind"] for item in caps], ["skill", "expert", "tool"])
            self.assertEqual([item["instruction"] for item in caps[:2]], ["核对", "审核"])
            self.assertEqual(caps[2]["input_schema"], tool["input_schema"])
            self.assertEqual(caps[2]["connector"], "budget")
            self.assertEqual(caps[2]["credential_owner"], ADMIN.id)
            self.assertEqual(caps[2]["instance_id"], "private-budget")

    def test_employee_cannot_read_or_rotate_enterprise_credentials(self):
        self.login(EMPLOYEE)
        with patch("enterprise.views.bridge") as bridge:
            self.assertEqual(self.client.get("/console/credentials").status_code, 403)
            response = self.client.post(
                "/api/resources/connector-key",
                {"instance_id": "private-budget", "kind": "qcc", "secret": "fixture"},
            )
            self.assertEqual(response.status_code, 403)
            bridge.assert_not_called()

    def test_enterprise_model_key_is_scoped_and_not_in_snapshots(self):
        from moss_harness.config import ProviderConfig

        from enterprise.expert_keys import apply_model_key
        from enterprise.models import ModelCredential

        ref = "m/demo"
        provider = ProviderConfig(
            id="m", base_url="https://models.example/v1", api_key="platform-test"
        )
        with patch(
            "enterprise.views.bridge",
            return_value={"models": [ref], "endpoints": {"m": provider.base_url}},
        ):
            self.assertEqual(
                self.change(
                    "draft", name="预算", prompt="查询", model=ref, model_key="fixture-only-key"
                ).status_code,
                200,
            )
            self.assertEqual(self.change("publish").status_code, 200)
        self.agent.refresh_from_db()
        cred = self.agent.production.manifest["model_credential"]
        self.assertNotIn("fixture-only-key", ModelCredential.objects.get(pk=cred).ciphertext)
        self.assertNotIn("fixture-only-key", str(self.agent.production.manifest))
        self.assertEqual(apply_model_key(self.agent.pk, cred, provider).api_key, "fixture-only-key")
        provider.base_url = "https://other.example/v1"
        with self.assertRaises(ServiceError):
            apply_model_key(self.agent.pk, cred, provider)

    def test_skill_drawer_updates_only_skills(self):
        item = {
            "ref": "builtin/plan",
            "kind": "skill",
            "group": "内置技能",
            "name": "计划",
            "instruction": "制定计划",
        }
        with patch("enterprise.catalog.bridge", return_value={"items": [item]}):
            self.assertEqual(self.change("add-skill", ref=item["ref"]).status_code, 200)
            self.agent.refresh_from_db()
            self.assertEqual(self.agent.draft["resource_refs"], [item["ref"]])
            self.assertEqual(self.agent.draft["model"], "m/demo")
            self.assertEqual(self.change("remove-skill", ref=item["ref"]).status_code, 200)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.draft["resource_refs"], [])

    def test_run_page_hides_another_users_transcript(self):
        self.publish()
        self.login(EMPLOYEE)
        self.gateway.return_value = {"answer": "仅本人可见的回答"}
        self.start(question="仅本人可见的问题")
        run = Run.objects.get()
        self.login(MANAGER)
        page = self.client.get(f"/runs/{run.id}")
        self.assertContains(page, "运行详情")
        self.assertNotContains(page, run.question)
        self.assertNotContains(page, run.answer)
        self.assertNotContains(page, "data-run-composer")

    def test_standard_enterprise_threads_require_owner_and_pin_version(self):
        from enterprise.conversations import handle_threads

        self.publish()
        self.agent.refresh_from_db()
        thread = handle_threads(EMPLOYEE, self.agent, "new-thread", {})
        tid = thread["thread_id"]
        self.change("draft", name="预算", prompt="更新", model="m/demo")
        self.change("publish")
        self.login(EMPLOYEE)
        self.assertEqual(self.start(session=tid).status_code, 200)
        self.assertEqual(Run.objects.get().version.number, 1)
        with self.assertRaises(ServiceError):
            handle_threads(OTHER, self.agent, "thread-state", {"session": tid})
        data = {"session": tid, "limit": 25, "offset": 0}
        hist = handle_threads(EMPLOYEE, self.agent, "thread-history", data)
        self.assertEqual([m["role"] for m in hist["messages"]], ["user", "assistant"])
        handle_threads(EMPLOYEE, self.agent, "hide-thread", data)
        self.assertEqual(self.start(session=tid).status_code, 404)
