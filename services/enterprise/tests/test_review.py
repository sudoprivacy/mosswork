import re
import threading
import uuid
from datetime import datetime, time as dtime, timedelta, timezone as dt_timezone
from io import StringIO
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import quote

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from enterprise.identity import Actor, ServiceError
from enterprise.models import (
    Agent,
    Audit,
    Conversation,
    ReviewAccess,
    ReviewAudit,
    ReviewPolicy,
    Run,
)

ADMIN = Actor(1, "管理员", "", True, False)
EMPLOYEE = Actor(2, "员工甲", "finance", False, False)
OTHER = Actor(3, "员工乙", "ops", False, False)
MANAGER = Actor(4, "部门管理员", "finance", False, True)


class ReviewFlow(TestCase):
    """T01–T09 acceptance coverage for cross-employee transcript review."""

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
            patch("enterprise.runtime.bridge", return_value={"answer": "标准答复"})
        )
        self.enterContext(
            patch(
                "enterprise.runtime.invoke",
                side_effect=lambda payload: self.gateway("infer", payload),
            )
        )
        self.enterContext(patch("enterprise.catalog.bridge", return_value={"items": []}))
        self.user_search_items = []

        def review_bridge(path, data):
            if path == "user-search":
                return {"items": self.user_search_items}
            wanted = data.get("user_ids", [])
            return {
                "items": [
                    {"id": uid, "name": self.actors[uid].name} for uid in wanted if uid in self.actors
                ]
            }

        self.identities = self.enterContext(
            patch("enterprise.review.bridge", side_effect=review_bridge)
        )
        self.login(ADMIN)
        self.client.post("/api/agents", {"name": "预算", "department": "finance"})
        self.agent = Agent.objects.get()
        self.base = f"/api/agents/{self.agent.pk}/"
        self.change("draft", name="预算", prompt="查询预算", model="m/demo")
        self.change("publish")
        self.change("grant", kind="department", subject="finance", can_run="on")
        self.policy = ReviewPolicy.objects.create(
            enabled_at=timezone.now() - timedelta(days=365),
            earliest_from=timezone.now() - timedelta(days=365),
            notice_zh="这是企业 Agent 对话。经企业授权的管理员可在规定范围内查阅提问和回复，查阅会留痕。",
            notice_en="notice",
            contact="合规部",
        )

    def login(self, actor):
        session = self.client.session
        session["moss_id"] = actor.id
        session.save()

    def change(self, action, **data):
        self.agent.refresh_from_db()
        return self.client.post(self.base + action, {"revision": self.agent.revision, **data})

    def start(self, actor=EMPLOYEE, session="", question="预算？"):
        self.login(actor)
        response = self.client.post(
            self.base + "session",
            {"key": uuid.uuid4(), "mode": "live", "question": question, "session": session},
        )
        self.login(ADMIN)
        return response

    def grant_admin(self, admin=ADMIN):
        ReviewAccess.objects.create(admin_id=admin.id, granted_by=9, ticket_ref="T-1")

    def make_turns(self, count, actor=EMPLOYEE, first_question="问题一"):
        session = ""
        for index in range(count):
            self.start(actor=actor, session=session, question=f"{first_question}{index}")
            session = Run.objects.filter(actor=actor.id).order_by("-created_at").first().session_id
        return session

    def date_params(self, days_back=2):
        today = timezone.localtime().date()
        return {"from": str(today - timedelta(days=days_back)), "to": str(today)}


class TestT01MainFlow(ReviewFlow):
    def test_list_confirm_read_and_audit(self):
        session = self.make_turns(3)
        self.grant_admin()
        params = self.date_params()
        page = self.client.get("/review/conversations", params)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, f"#{EMPLOYEE.id}")
        self.assertContains(page, str(session)[:8])
        confirm = self.client.get(
            "/review/conversations/confirm",
            {"employee": EMPLOYEE.id, "agent": self.agent.pk, "session": session, **params},
        )
        self.assertEqual(confirm.status_code, 200)
        self.assertContains(confirm, params["from"])
        self.assertNotContains(confirm, "Asia/Shanghai")
        body = self.client.post(
            "/review/conversations/read",
            {
                "employee": EMPLOYEE.id,
                "agent": self.agent.pk,
                "session": session,
                "reason": "troubleshoot",
                **params,
            },
        )
        self.assertEqual(body.status_code, 200)
        self.assertEqual(body["Cache-Control"], "private, no-store")
        self.assertContains(body, "正在查阅他人对话")
        self.assertNotContains(body, "Asia/Shanghai")
        self.assertContains(body, f'<div class="rv-sender rv-senderUser">{EMPLOYEE.name}</div>')
        self.assertContains(body, f'<div class="rv-sender">{self.agent.name}</div>')
        self.assertNotContains(body, "<span>问</span>")
        self.assertNotContains(body, "<span>答</span>")
        for index in range(3):
            self.assertContains(body, f"问题一{index}")
        event = ReviewAudit.objects.get(kind="read")
        self.assertEqual(event.operator_id, ADMIN.id)
        self.assertEqual(event.target_actor_id, EMPLOYEE.id)
        self.assertEqual(event.session_id, session)
        self.assertEqual(event.reason, "troubleshoot")
        self.assertEqual(event.result, "ok")


class TestT02DefaultRoles(ReviewFlow):
    def test_unauthorized_roles_receive_403(self):
        session = self.make_turns(1)
        params = self.date_params()
        for actor in (EMPLOYEE, MANAGER, ADMIN):
            self.login(actor)
            denied = self.client.get("/review/conversations", params)
            self.assertEqual(denied.status_code, 403)
            self.assertNotContains(denied, "预算", status_code=403)
            response = self.client.post(
                "/review/conversations/read",
                {
                    "employee": EMPLOYEE.id,
                    "agent": self.agent.pk,
                    "session": session,
                    "reason": "troubleshoot",
                    **params,
                },
            )
            self.assertEqual(response.status_code, 403)
            self.assertContains(response, "查阅权限已失效。", status_code=403)
        self.assertFalse(ReviewAudit.objects.filter(kind="read").exists())

    def test_future_policy_not_yet_enforced_blocks_admin(self):
        self.make_turns(1)
        self.grant_admin()
        self.policy.enabled_at = timezone.now() + timedelta(days=1)
        self.policy.save()
        params = self.date_params()
        self.assertEqual(self.client.get("/review/conversations", params).status_code, 403)
        self.policy.enabled_at = timezone.now() - timedelta(days=1)
        self.policy.save()
        self.assertEqual(self.client.get("/review/conversations", params).status_code, 200)

    def test_runs_page_has_no_employee_dialog_tab_without_grant(self):
        self.login(ADMIN)
        page = self.client.get("/console/runs")
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "员工对话")


class TestT03ReadOnly(ReviewFlow):
    def test_review_credential_cannot_drive_or_rename_or_delete(self):
        session = self.make_turns(1)
        self.grant_admin()
        body = self.client.post(
            "/review/conversations/read",
            {
                "employee": EMPLOYEE.id,
                "agent": self.agent.pk,
                "session": session,
                "reason": "compliance",
                **self.date_params(),
            },
        )
        self.assertEqual(body.status_code, 200)
        self.assertNotContains(body, "data-run-composer")
        self.assertNotContains(body, "运行详情")
        # An admin without run grants cannot hijack the employee thread.
        self.assertEqual(
            self.start(actor=ADMIN, session=session, question="冒充提问").status_code, 403
        )
        # Employee's own chat keeps working.
        self.assertEqual(self.start(question="正常提问").status_code, 200)


class TestT04HistoryScope(ReviewFlow):
    def test_policy_bounds_and_edge_targets(self):
        session = self.make_turns(2)
        run_ids = list(
            Run.objects.filter(actor=EMPLOYEE.id)
            .order_by("created_at")
            .values_list("id", flat=True)
        )
        Run.objects.filter(pk=run_ids[0]).update(created_at=timezone.now() - timedelta(days=10))
        self.policy.earliest_from = timezone.now() - timedelta(days=5)
        self.policy.policy_version += 1
        self.policy.save()
        self.grant_admin()
        params = self.date_params(days_back=30)
        # Turn before the earliest readable time stays hidden.
        body = self.client.post(
            "/review/conversations/read",
            {
                "employee": EMPLOYEE.id,
                "agent": self.agent.pk,
                "session": session,
                "reason": "support",
                **params,
            },
        )
        self.assertContains(body, "问题一1")
        self.assertNotContains(body, "问题一0")
        # Archived agent remains listed.
        self.change("archive")
        self.login(ADMIN)
        page = self.client.get("/review/conversations", params)
        self.assertContains(page, str(session)[:8])
        # Legacy runs without a Conversation row stay reachable.
        Conversation.objects.all().delete()
        self.assertEqual(self.client.get("/review/conversations", params).status_code, 200)
        body = self.client.post(
            "/review/conversations/read",
            {
                "employee": EMPLOYEE.id,
                "agent": self.agent.pk,
                "session": session,
                "reason": "support",
                **params,
            },
        )
        self.assertContains(body, "问题一1")
        # Hidden conversations are excluded by default (covered in TestT04Hidden).
        self.change("restore")


class TestT04Hidden(ReviewFlow):
    def test_hidden_conversation_hidden_by_default_and_included_via_policy(self):
        session = self.make_turns(1)
        self.login(EMPLOYEE)
        Conversation.objects.filter(pk=session).update(hidden=True)
        self.login(ADMIN)
        self.grant_admin()
        params = self.date_params()
        page = self.client.get("/review/conversations", params)
        self.assertNotContains(page, str(session)[:8])
        self.policy.include_hidden = True
        self.policy.save()
        page = self.client.get("/review/conversations", params)
        self.assertContains(page, str(session)[:8])


class TestT05RevocationAndKeyMismatch(ReviewFlow):
    def test_next_request_denied_after_revoke(self):
        session = self.make_turns(1)
        self.grant_admin()
        payload = {
            "employee": EMPLOYEE.id,
            "agent": self.agent.pk,
            "session": session,
            "reason": "troubleshoot",
            **self.date_params(),
        }
        self.assertEqual(self.client.post("/review/conversations/read", payload).status_code, 200)
        ReviewAccess.objects.update(revoked_at=timezone.now())
        response = self.client.post("/review/conversations/read", payload)
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "查阅权限已失效。", status_code=403)
        # A mismatched composite key never leaks another session.
        payload["session"] = uuid.uuid4()
        ReviewAccess.objects.update(revoked_at=None)
        self.assertEqual(self.client.post("/review/conversations/read", payload).status_code, 404)


class TestT06ContentLeak(ReviewFlow):
    def test_list_and_confirm_never_expose_content(self):
        self.make_turns(1)
        Run.objects.update(answer="机密回答内容")
        self.grant_admin()
        params = self.date_params()
        session = Run.objects.get().session_id
        page = self.client.get("/review/conversations", params)
        self.assertNotContains(page, "机密回答内容")
        self.assertNotContains(page, "预算？")
        confirm = self.client.get(
            "/review/conversations/confirm",
            {"employee": EMPLOYEE.id, "agent": self.agent.pk, "session": session, **params},
        )
        self.assertNotContains(confirm, "机密回答内容")
        self.assertNotContains(confirm, "预算？")


class TestT07AuditFailure(ReviewFlow):
    def test_503_without_content_when_audit_write_fails(self):
        session = self.make_turns(1)
        self.grant_admin()
        payload = {
            "employee": EMPLOYEE.id,
            "agent": self.agent.pk,
            "session": session,
            "reason": "troubleshoot",
            **self.date_params(),
        }
        with patch(
            "enterprise.review.ReviewAudit.objects.create",
            side_effect=RuntimeError("audit store down"),
        ):
            response = self.client.post("/review/conversations/read", payload)
        self.assertEqual(response.status_code, 503)
        self.assertNotContains(response, "预算？", status_code=503)
        # A prior successful audit trail stays intact.
        self.client.post("/review/conversations/read", payload)
        self.assertTrue(ReviewAudit.objects.filter(kind="read").exists())


class TestT08PaginationAndRendering(ReviewFlow):
    def test_long_session_pages_without_overlap_and_escapes_html(self):
        session = self.make_turns(3)
        Run.objects.all().update(question="<script>alert(1)</script>")
        self.grant_admin()
        payload = {
            "employee": EMPLOYEE.id,
            "agent": self.agent.pk,
            "session": session,
            "reason": "troubleshoot",
            **self.date_params(),
        }
        body = self.client.post("/review/conversations/read", payload)
        self.assertEqual(body.status_code, 200)
        self.assertNotContains(body, "<script>alert(1)</script>")
        self.assertContains(body, "&lt;script&gt;")
        payload["cursor"] = "not-a-cursor"
        self.assertEqual(self.client.post("/review/conversations/read", payload).status_code, 400)
        payload["cursor"] = ""
        payload["from"] = "2026/01/01"
        self.assertEqual(self.client.post("/review/conversations/read", payload).status_code, 400)

    def test_span_boundary_allows_exactly_90_days(self):
        self.make_turns(1)
        self.grant_admin()
        today = timezone.localtime().date()
        allowed = self.client.get(
            "/review/conversations",
            {"from": str(today - timedelta(days=89)), "to": str(today)},
        )
        self.assertEqual(allowed.status_code, 200)
        rejected = self.client.get(
            "/review/conversations",
            {"from": str(today - timedelta(days=90)), "to": str(today)},
        )
        self.assertEqual(rejected.status_code, 400)

    def test_default_window_is_pinned_in_confirm_form(self):
        session = self.make_turns(1)
        self.grant_admin()
        confirm = self.client.get(
            "/review/conversations/confirm",
            {"employee": EMPLOYEE.id, "agent": self.agent.pk, "session": session},
        )
        self.assertEqual(confirm.status_code, 200)
        m_from = re.search(rb'name="from" value="(\d{4}-\d{2}-\d{2})"', confirm.content)
        m_to = re.search(rb'name="to" value="(\d{4}-\d{2}-\d{2})"', confirm.content)
        self.assertTrue(m_from)
        self.assertTrue(m_to)
        m_ts_from = re.search(rb'name="from_ts" value="([^"]+)"', confirm.content)
        m_ts_to = re.search(rb'name="to_ts" value="([^"]+)"', confirm.content)
        self.assertTrue(m_ts_from)
        self.assertTrue(m_ts_to)
        body = self.client.post(
            "/review/conversations/read",
            {
                "employee": EMPLOYEE.id,
                "agent": self.agent.pk,
                "session": session,
                "reason": "troubleshoot",
                "from": m_from.group(1).decode(),
                "to": m_to.group(1).decode(),
                "from_ts": m_ts_from.group(1).decode(),
                "to_ts": m_ts_to.group(1).decode(),
            },
        )
        self.assertEqual(body.status_code, 200)
        self.assertContains(body, "问题一0")

    def test_read_window_pinned_at_confirmation_excludes_later_turns(self):
        session = self.make_turns(1)
        self.grant_admin()
        confirm = self.client.get(
            "/review/conversations/confirm",
            {"employee": EMPLOYEE.id, "agent": self.agent.pk, "session": session},
        )
        m_ts_from = re.search(rb'name="from_ts" value="([^"]+)"', confirm.content)
        m_ts_to = re.search(rb'name="to_ts" value="([^"]+)"', confirm.content)
        self.assertTrue(m_ts_from and m_ts_to)
        self.start(actor=EMPLOYEE, session=session, question="确认后新增")
        body = self.client.post(
            "/review/conversations/read",
            {
                "employee": EMPLOYEE.id,
                "agent": self.agent.pk,
                "session": session,
                "reason": "troubleshoot",
                "from_ts": m_ts_from.group(1).decode(),
                "to_ts": m_ts_to.group(1).decode(),
            },
        )
        self.assertEqual(body.status_code, 200)
        self.assertContains(body, "问题一0")
        self.assertNotContains(body, "确认后新增")
        event = ReviewAudit.objects.filter(kind="read").latest("id")
        later_run = Run.objects.get(question="确认后新增")
        self.assertLess(event.date_to, later_run.created_at)

    def test_read_without_any_window_is_rejected(self):
        session = self.make_turns(1)
        self.grant_admin()
        response = self.client.post(
            "/review/conversations/read",
            {
                "employee": EMPLOYEE.id,
                "agent": self.agent.pk,
                "session": session,
                "reason": "troubleshoot",
            },
        )
        self.assertContains(response, "查阅需通过确认页携带明确的时间范围。", status_code=400)

    @patch("enterprise.review.PAGE_SIZE", 2)
    def test_second_page_via_server_cursor_no_overlap_no_gap(self):
        session = self.make_turns(3)
        self.grant_admin()
        payload = {
            "employee": EMPLOYEE.id,
            "agent": self.agent.pk,
            "session": session,
            "reason": "troubleshoot",
            **self.date_params(),
        }
        first = self.client.post("/review/conversations/read", payload)
        self.assertEqual(first.status_code, 200)
        self.assertContains(first, "问题一0")
        self.assertContains(first, "问题一1")
        self.assertNotContains(first, "问题一2")
        match = re.search(rb'name="cursor" value="([^"]+)"', first.content)
        self.assertTrue(match)
        m_ts_from = re.search(rb'name="from_ts" value="([^"]+)"', first.content)
        m_ts_to = re.search(rb'name="to_ts" value="([^"]+)"', first.content)
        self.assertTrue(m_ts_from and m_ts_to)
        # 翻页按首读响应表单的真实提交方式：时间戳随游标一并回传。
        second = self.client.post(
            "/review/conversations/read",
            {
                **payload,
                "from_ts": m_ts_from.group(1).decode(),
                "to_ts": m_ts_to.group(1).decode(),
                "cursor": match.group(1).decode(),
            },
        )
        self.assertEqual(second.status_code, 200)
        self.assertContains(second, "问题一2")
        self.assertNotContains(second, "问题一0")
        self.assertNotContains(second, "问题一1")
        events = ReviewAudit.objects.filter(kind="read").order_by("id")
        self.assertEqual(events.count(), 2)
        self.assertNotEqual(events[0].page_desc, events[1].page_desc)

    @patch("enterprise.review.PAGE_SIZE", 2)
    def test_second_page_via_pinned_window_cursor(self):
        session = self.make_turns(3)
        self.grant_admin()
        confirm = self.client.get(
            "/review/conversations/confirm",
            {"employee": EMPLOYEE.id, "agent": self.agent.pk, "session": session},
        )
        m_ts_from = re.search(rb'name="from_ts" value="([^"]+)"', confirm.content)
        m_ts_to = re.search(rb'name="to_ts" value="([^"]+)"', confirm.content)
        m_from = re.search(rb'name="from" value="([^"]*)"', confirm.content)
        m_to = re.search(rb'name="to" value="([^"]*)"', confirm.content)
        self.assertTrue(m_ts_from and m_ts_to and m_from and m_to)
        payload = {
            "employee": EMPLOYEE.id,
            "agent": self.agent.pk,
            "session": session,
            "reason": "troubleshoot",
            "from": m_from.group(1).decode(),
            "to": m_to.group(1).decode(),
            "from_ts": m_ts_from.group(1).decode(),
            "to_ts": m_ts_to.group(1).decode(),
        }
        first = self.client.post("/review/conversations/read", payload)
        self.assertEqual(first.status_code, 200)
        self.assertContains(first, "问题一0")
        self.assertContains(first, "问题一1")
        self.assertNotContains(first, "问题一2")
        match = re.search(rb'name="cursor" value="([^"]+)"', first.content)
        self.assertTrue(match)
        second = self.client.post(
            "/review/conversations/read", {**payload, "cursor": match.group(1).decode()}
        )
        self.assertEqual(second.status_code, 200)
        self.assertContains(second, "问题一2")
        self.assertNotContains(second, "问题一0")
        self.assertNotContains(second, "问题一1")

    @patch("enterprise.review.PAGE_SIZE", 1)
    def test_list_hides_load_more_when_page_exactly_full(self):
        self.make_turns(1)
        self.grant_admin()
        page = self.client.get("/review/conversations", self.date_params())
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "加载更多")
        self.make_turns(1)
        page = self.client.get("/review/conversations", self.date_params())
        self.assertContains(page, "加载更多")

    def test_span_over_90_days_rejected_and_default_window(self):
        session = self.make_turns(1)
        self.grant_admin()
        today = timezone.localtime().date()
        response = self.client.get(
            "/review/conversations",
            {"from": str(today - timedelta(days=120)), "to": str(today)},
        )
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "单次查询跨度不能超过 90 天", status_code=400)
        page = self.client.get("/review/conversations")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, str(session)[:8])


class TestSpanUnification(ReviewFlow):
    def test_timestamp_path_rejects_91_calendar_days(self):
        session = self.make_turns(1)
        self.grant_admin()
        mid = datetime(2026, 3, 15, 12, 0, tzinfo=dt_timezone.utc)
        Run.objects.update(created_at=mid, updated_at=mid)
        response = self.client.post(
            "/review/conversations/read",
            {
                "employee": EMPLOYEE.id,
                "agent": self.agent.pk,
                "session": session,
                "reason": "troubleshoot",
                "from": "2026-04-01",
                "to": "2026-04-01",
                "from_ts": "2026-01-01T12:00:00+08:00",
                "to_ts": "2026-04-01T12:00:00+08:00",
            },
        )
        self.assertContains(response, "单次查询跨度不能超过 90 天", status_code=400)

    @override_settings(TIME_ZONE="America/New_York")
    def test_dst_confirm_form_round_trips_within_90_calendar_days(self):
        session = self.make_turns(1)
        self.grant_admin()
        mid = datetime(2026, 9, 15, 12, 0, tzinfo=dt_timezone.utc)
        Run.objects.update(created_at=mid, updated_at=mid)
        confirm = self.client.get(
            "/review/conversations/confirm",
            {
                "employee": EMPLOYEE.id,
                "agent": self.agent.pk,
                "session": session,
                "from": "2026-09-01",
                "to": "2026-11-29",
            },
        )
        self.assertEqual(confirm.status_code, 200)
        fields = {
            name: re.search(
                rb'name="%s" value="([^"]*)"' % name.encode(), confirm.content
            )
            for name in ("from", "to", "from_ts", "to_ts")
        }
        self.assertTrue(all(fields.values()))
        body = self.client.post(
            "/review/conversations/read",
            {
                "employee": EMPLOYEE.id,
                "agent": self.agent.pk,
                "session": session,
                "reason": "troubleshoot",
                **{k: m.group(1).decode() for k, m in fields.items()},
            },
        )
        self.assertEqual(body.status_code, 200)

    def test_mismatched_dates_render_and_audit_the_real_window(self):
        session = self.make_turns(1)
        self.grant_admin()
        mid = datetime(2026, 3, 25, 12, 0, tzinfo=dt_timezone.utc)
        Run.objects.update(created_at=mid, updated_at=mid)
        body = self.client.post(
            "/review/conversations/read",
            {
                "employee": EMPLOYEE.id,
                "agent": self.agent.pk,
                "session": session,
                "reason": "troubleshoot",
                "from": "2026-03-01",
                "to": "2026-03-02",
                "from_ts": "2026-03-15T00:00:00+08:00",
                "to_ts": "2026-04-10T00:00:00+08:00",
            },
        )
        self.assertEqual(body.status_code, 200)
        self.assertContains(body, "范围 2026-03-15 ~ 2026-04-09")
        event = ReviewAudit.objects.filter(kind="read").latest("id")
        self.assertEqual(timezone.localtime(event.date_from).date().isoformat(), "2026-03-15")
        # 半开区间右端为 04-10 00:00；横幅的 04-09 是最后覆盖日，两者同源于同一窗口。
        self.assertEqual(timezone.localtime(event.date_to).date().isoformat(), "2026-04-10")


class TestPinnedWindowChain(ReviewFlow):
    def test_default_window_confirm_link_pins_first_query(self):
        self.grant_admin()
        session = self.make_turns(1)
        t0 = timezone.now()
        Run.objects.update(created_at=t0 - timedelta(days=7) + timedelta(seconds=10))
        with patch("enterprise.review.timezone.now", return_value=t0):
            page = self.client.get("/review/conversations")
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, str(session)[:8])
            link = re.search(rb'href="(/review/conversations/confirm\?[^"]+)"', page.content)
            self.assertTrue(link)
            self.assertIn(b"from_ts=", link.group(1))
        with patch("enterprise.review.timezone.now", return_value=t0 + timedelta(seconds=15)):
            confirm = self.client.get(link.group(1).decode())
            self.assertEqual(confirm.status_code, 200)
            self.assertContains(confirm, "区间内轮数")

    def test_explicit_today_window_clamps_to_first_query(self):
        self.grant_admin()
        session = self.make_turns(1)
        # 企业时区当天 12:00 固定时钟；两个轮次时刻显式设定，测试不依赖
        # 真实运行时辰（凌晨运行同样成立）。
        tz = timezone.get_current_timezone()
        t0 = timezone.make_aware(datetime.combine(timezone.localdate(), dtime(12, 0)), tz)
        Run.objects.update(created_at=t0 - timedelta(hours=2))
        today = timezone.localdate(t0).isoformat()
        with patch("enterprise.review.timezone.now", return_value=t0):
            page = self.client.get("/review/conversations", {"from": today, "to": today})
            self.assertEqual(page.status_code, 200)
            link = re.search(rb'href="(/review/conversations/confirm\?[^"]+)"', page.content)
            self.assertTrue(link)
            # Explicit dates clamp to the first-query moment, not next midnight.
            self.assertIn(("to_ts=" + quote(t0.isoformat())).encode(), link.group(1))
            confirm = self.client.get(link.group(1).decode())
            self.assertEqual(confirm.status_code, 200)
            fields = {
                name: re.search(
                    rb'name="%s" value="([^"]*)"' % name.encode(), confirm.content
                )
                for name in ("employee", "agent", "session", "from", "to", "from_ts", "to_ts")
            }
            self.assertTrue(all(fields.values()))
            # 确认时刻之后新增的轮次不进入正文。
            self.start(actor=EMPLOYEE, session=session, question="钳制后新增轮")
            new_run = Run.objects.filter(question="钳制后新增轮").latest("created_at")
            Run.objects.filter(pk=new_run.pk).update(
                created_at=t0 + timedelta(minutes=2)
            )
            body = self.client.post(
                "/review/conversations/read",
                {
                    **{k: m.group(1).decode() for k, m in fields.items()},
                    "reason": "troubleshoot",
                },
            )
        self.assertEqual(body.status_code, 200)
        self.assertNotContains(body, "钳制后新增轮")

    @patch("enterprise.review.PAGE_SIZE", 2)
    def test_date_only_read_pagination_pinned_to_first_query(self):
        session = self.make_turns(3)
        self.grant_admin()
        payload = {
            "employee": EMPLOYEE.id,
            "agent": self.agent.pk,
            "session": session,
            "reason": "troubleshoot",
            **self.date_params(),
        }
        first = self.client.post("/review/conversations/read", payload)
        self.assertEqual(first.status_code, 200)
        # 纯日期首读的翻页表单与游标必须携带实际生效时刻，而非回显空值。
        fields = {
            name: re.search(rb'name="%s" value="([^"]+)"' % name.encode(), first.content)
            for name in ("from_ts", "to_ts", "cursor")
        }
        self.assertTrue(all(fields.values()))
        values = {k: m.group(1).decode() for k, m in fields.items()}
        # 首读后新增一轮（晚于首读窗口上界），翻页不应包含它。
        self.start(actor=EMPLOYEE, session=session, question="首读后新增轮")
        first_hi = ReviewAudit.objects.filter(kind="read").latest("id").date_to
        new_run = Run.objects.filter(question="首读后新增轮").latest("created_at")
        Run.objects.filter(pk=new_run.pk).update(
            created_at=first_hi + timedelta(minutes=2)
        )
        second = self.client.post("/review/conversations/read", {**payload, **values})
        self.assertEqual(second.status_code, 200)
        self.assertNotContains(second, "首读后新增轮")
        read_dates = list(
            ReviewAudit.objects.filter(kind="read")
            .order_by("id")
            .values_list("date_to", flat=True)
        )
        self.assertEqual(read_dates[0], read_dates[1])

    def test_list_pagination_keeps_pinned_window(self):
        self.grant_admin()
        newer = self.make_turns(1, first_question="较新会话")
        older = self.make_turns(1, first_question="较早会话")
        t0 = timezone.now()
        Run.objects.filter(question="较早会话0").update(
            created_at=t0 - timedelta(days=7) + timedelta(seconds=10)
        )
        Run.objects.filter(question="较新会话0").update(created_at=t0 - timedelta(days=1))
        with patch("enterprise.review.timezone.now", return_value=t0):
            with patch("enterprise.review.PAGE_SIZE", 1):
                first = self.client.get("/review/conversations")
                self.assertEqual(first.status_code, 200)
                self.assertContains(first, str(newer)[:8])
                self.assertNotContains(first, str(older)[:8])
                more = re.search(rb'href="(/review/conversations\?[^"]*cursor=[^"]+)"', first.content)
                self.assertTrue(more)
                self.assertIn(b"from_ts=", more.group(1))
        with patch("enterprise.review.timezone.now", return_value=t0 + timedelta(seconds=15)):
            second = self.client.get(more.group(1).decode())
            self.assertEqual(second.status_code, 200)
            self.assertContains(second, str(older)[:8])


class TestReadDenialAudit(ReviewFlow):
    def test_param_errors_are_audited_without_raw_input(self):
        session = self.make_turns(1)
        self.grant_admin()
        today = timezone.localdate().isoformat()
        base = {
            "employee": EMPLOYEE.id,
            "agent": self.agent.pk,
            "reason": "troubleshoot",
            "from": today,
            "to": today,
        }
        no_reason = self.client.post(
            "/review/conversations/read", {**base, "session": session, "reason": ""}
        )
        bad_session = self.client.post(
            "/review/conversations/read", {**base, "session": "not-a-uuid"}
        )
        bad_window = self.client.post(
            "/review/conversations/read",
            {**base, "session": session, "from_ts": "2026/01/01", "to_ts": "2026/01/02"},
        )
        self.assertEqual(
            (no_reason.status_code, bad_session.status_code, bad_window.status_code),
            (400, 400, 400),
        )
        denials = list(ReviewAudit.objects.filter(kind="denied", result="400").order_by("id"))
        self.assertEqual(len(denials), 3)
        with_target = [d for d in denials if d.target_actor_id == EMPLOYEE.id]
        self.assertEqual(len(with_target), 2)
        without_target = [d for d in denials if d.target_actor_id is None]
        self.assertEqual(len(without_target), 1)
        self.assertIsNone(without_target[0].session_id)
        missing = self.client.post(
            "/review/conversations/read", {**base, "session": uuid.uuid4()}
        )
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(
            ReviewAudit.objects.filter(kind="denied", result="404").count(), 1
        )

    def test_out_of_range_employee_ids_are_rejected_and_audited(self):
        session = self.make_turns(1)
        self.grant_admin()
        today = timezone.localdate().isoformat()
        base = {
            "agent": self.agent.pk,
            "reason": "troubleshoot",
            "from": today,
            "to": today,
            "session": session,
        }
        negative = self.client.post(
            "/review/conversations/read", {**base, "employee": "-2"}
        )
        overflow = self.client.post(
            "/review/conversations/read", {**base, "employee": "9" * 20}
        )
        self.assertEqual((negative.status_code, overflow.status_code), (400, 400))
        denials = list(
            ReviewAudit.objects.filter(kind="denied", result="400").order_by("id")
        )
        self.assertEqual(len(denials), 2)
        self.assertTrue(all(d.target_actor_id is None for d in denials))


class TestErrorPageCatalog(ReviewFlow):
    def test_authorized_filter_error_keeps_agent_options(self):
        self.grant_admin()
        pk = self.agent.pk
        page = self.client.get("/review/conversations", {"agent": pk, "from": "2026-01-01"})
        self.assertEqual(page.status_code, 400)
        self.assertIn(f'<option value="{pk}"'.encode(), page.content)
        self.assertIn(f'value="{pk}" selected'.encode(), page.content)

    def test_unauthorized_error_page_has_no_catalog(self):
        self.make_turns(1)
        page = self.client.get("/review/conversations", {"agent": self.agent.pk})
        self.assertEqual(page.status_code, 403)
        self.assertNotIn(b'<option value="1"', page.content)
        self.assertNotContains(page, self.agent.name, status_code=403)


class TestAuditRunBounds(ReviewFlow):
    @patch("enterprise.review.PAGE_SIZE", 2)
    def test_page_bounds_recorded_as_full_uuids(self):
        session = self.make_turns(3)
        self.grant_admin()
        payload = {
            "employee": EMPLOYEE.id,
            "agent": self.agent.pk,
            "session": session,
            "reason": "troubleshoot",
            **self.date_params(),
        }
        first = self.client.post("/review/conversations/read", payload)
        self.assertEqual(first.status_code, 200)
        cursor = re.search(rb'name="cursor" value="([^"]+)"', first.content)
        self.assertTrue(cursor)
        m_ts_from = re.search(rb'name="from_ts" value="([^"]+)"', first.content)
        m_ts_to = re.search(rb'name="to_ts" value="([^"]+)"', first.content)
        self.assertTrue(m_ts_from and m_ts_to)
        second = self.client.post(
            "/review/conversations/read",
            {
                **payload,
                "from_ts": m_ts_from.group(1).decode(),
                "to_ts": m_ts_to.group(1).decode(),
                "cursor": cursor.group(1).decode(),
            },
        )
        self.assertEqual(second.status_code, 200)
        ordered = list(Run.objects.order_by("created_at", "id").values_list("id", flat=True))
        events = list(ReviewAudit.objects.filter(kind="read").order_by("id"))
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].first_run_id, ordered[0])
        self.assertEqual(events[0].last_run_id, ordered[1])
        self.assertEqual(events[1].first_run_id, ordered[2])
        self.assertEqual(events[1].last_run_id, ordered[2])

    @patch("enterprise.review.PAGE_SIZE", 2)
    def test_audit_page_lists_full_run_bounds(self):
        session = self.make_turns(3)
        self.grant_admin()
        payload = {
            "employee": EMPLOYEE.id,
            "agent": self.agent.pk,
            "session": session,
            "reason": "troubleshoot",
            **self.date_params(),
        }
        first = self.client.post("/review/conversations/read", payload)
        self.assertEqual(first.status_code, 200)
        cursor = re.search(rb'name="cursor" value="([^"]+)"', first.content)
        self.assertTrue(cursor)
        m_ts_from = re.search(rb'name="from_ts" value="([^"]+)"', first.content)
        m_ts_to = re.search(rb'name="to_ts" value="([^"]+)"', first.content)
        self.assertTrue(m_ts_from and m_ts_to)
        second = self.client.post(
            "/review/conversations/read",
            {
                **payload,
                "from_ts": m_ts_from.group(1).decode(),
                "to_ts": m_ts_to.group(1).decode(),
                "cursor": cursor.group(1).decode(),
            },
        )
        self.assertEqual(second.status_code, 200)
        page = self.client.get("/console/audit", {"kind": "review"})
        for run_id in Run.objects.order_by("created_at", "id").values_list("id", flat=True):
            self.assertContains(page, str(run_id))


class TestEmptyState(ReviewFlow):
    def test_no_turns_shows_policy_empty_copy(self):
        self.grant_admin()
        page = self.client.get("/review/conversations")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "此条件下没有可查阅的企业 Agent 对话")


class TestT09Notice(ReviewFlow):
    def test_notice_data_and_name_fallback(self):
        from enterprise.review import review_notice_data

        self.make_turns(1)
        self.policy.delete()
        self.assertEqual(review_notice_data(), {"enabled": False})
        ReviewPolicy.objects.create(
            enabled_at=timezone.now(),
            earliest_from=timezone.now() - timedelta(days=30),
            notice_zh="告知",
            notice_en="notice",
            contact="联系人",
        )
        data = review_notice_data()
        self.assertTrue(data["enabled"])
        self.assertEqual(data["contact"], "联系人")
        # Directory outage degrades to employee IDs, never fails the list.
        self.identities.side_effect = ServiceError("目录不可用", 503)
        self.grant_admin()
        page = self.client.get("/review/conversations", self.date_params())
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, f"#{EMPLOYEE.id}")


class TestNoticeDisplay(ReviewFlow):
    def test_notice_dates_render_in_enterprise_timezone(self):
        from enterprise.review import review_notice_data

        midnight_shanghai = datetime(2026, 12, 22, 16, 0, tzinfo=dt_timezone.utc)
        self.policy.enabled_at = midnight_shanghai
        self.policy.earliest_from = midnight_shanghai
        self.policy.save()
        data = review_notice_data()
        self.assertEqual(data["tz_name"], "Asia/Shanghai")
        self.assertTrue(data["effective_display"].startswith("2026-12-23"))
        self.assertEqual(data["earliest_display"], "2026-12-23")
        self.assertTrue(data["effective_at"].startswith("2026-12-22T16:00"))


class TestT10FilterErrors(ReviewFlow):
    def test_list_filter_errors_render_inline_with_preserved_values(self):
        self.make_turns(1)
        self.grant_admin()
        today = timezone.localtime().date()
        yesterday = today - timedelta(days=1)
        response = self.client.get(
            "/review/conversations",
            {"from": str(today), "to": str(yesterday)},
        )
        self.assertContains(response, "结束日期不能早于开始日期。", status_code=400)
        self.assertContains(response, f'value="{today}"', status_code=400)
        self.assertContains(response, f'value="{yesterday}"', status_code=400)
        half = self.client.get("/review/conversations", {"from": str(today)})
        self.assertContains(half, "请同时填写开始与结束日期。", status_code=400)
        bad_id = self.client.get("/review/conversations", {"employee": "abc"})
        self.assertContains(bad_id, "未找到员工", status_code=400)

    def test_list_filter_accepts_employee_name(self):
        session = self.make_turns(1)
        self.grant_admin()
        self.user_search_items = [{"id": EMPLOYEE.id, "name": EMPLOYEE.name}]
        found = self.client.get("/review/conversations", {"employee": EMPLOYEE.name})
        self.assertEqual(found.status_code, 200)
        self.assertContains(found, str(session)[:8])
        self.user_search_items = [
            {"id": EMPLOYEE.id, "name": EMPLOYEE.name},
            {"id": OTHER.id, "name": EMPLOYEE.name},
        ]
        ambiguous = self.client.get("/review/conversations", {"employee": EMPLOYEE.name})
        self.assertContains(ambiguous, "匹配到多人", status_code=400)

    def test_confirm_and_read_errors_render_inline(self):
        session = self.make_turns(1)
        self.grant_admin()
        params = self.date_params()
        missing = self.client.get(
            "/review/conversations/confirm",
            {"employee": EMPLOYEE.id, "agent": self.agent.pk, "session": uuid.uuid4(), **params},
        )
        self.assertContains(missing, "该记录不可查阅。", status_code=404)
        no_reason = self.client.post(
            "/review/conversations/read",
            {"employee": EMPLOYEE.id, "agent": self.agent.pk, "session": session, **params},
        )
        self.assertContains(no_reason, "请选择查阅理由。", status_code=400)


class TestAuditPage(ReviewFlow):
    def test_review_category_lists_events_and_filters(self):
        session = self.make_turns(1)
        self.grant_admin()
        payload = {
            "employee": EMPLOYEE.id,
            "agent": self.agent.pk,
            "session": session,
            "reason": "troubleshoot",
            **self.date_params(),
        }
        self.client.post("/review/conversations/read", payload)
        page = self.client.get("/console/audit", {"kind": "review"})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "对话查阅")
        self.assertContains(page, str(session)[:8])
        self.assertContains(page, "技术问题排查")
        self.assertContains(page, f'{ADMIN.name} <span class="mono">#{ADMIN.id}</span>')
        self.assertContains(page, f'{EMPLOYEE.name} <span class="mono">#{EMPLOYEE.id}</span>')
        filtered = self.client.get(
            "/console/audit", {"kind": "review", "operator": ADMIN.id, "target": EMPLOYEE.id}
        )
        self.assertContains(filtered, str(session)[:8])
        empty = self.client.get("/console/audit", {"kind": "review", "operator": 777})
        self.assertContains(empty, "暂无对话查阅记录")
        invalid = self.client.get("/console/audit", {"kind": "review", "operator": "abc"})
        self.assertEqual(invalid.status_code, 400)
        self.assertContains(invalid, "未找到查阅人", status_code=400)
        self.assertContains(invalid, 'value="abc"', status_code=400)
        # The default management-operations tab keeps rendering untouched.
        self.assertContains(self.client.get("/console/audit"), "创建智能体")


class TestManagementCommands(ReviewFlow):
    def test_grant_list_revoke_and_policy(self):
        call_command(
            "grant_review_access",
            user_id=ADMIN.id,
            granted_by=9,
            ticket="T-9",
            stdout=StringIO(),
        )
        self.assertTrue(
            ReviewAccess.objects.filter(admin_id=ADMIN.id, revoked_at__isnull=True).exists()
        )
        # Re-granting supersedes the previous row instead of stacking.
        call_command("grant_review_access", user_id=ADMIN.id, granted_by=9, stdout=StringIO())
        self.assertEqual(
            ReviewAccess.objects.filter(admin_id=ADMIN.id, revoked_at__isnull=True).count(), 1
        )
        out = StringIO()
        call_command("list_review_access", stdout=out)
        self.assertIn("有效", out.getvalue())

    def test_list_shows_enterprise_timezone(self):
        call_command(
            "grant_review_access",
            user_id=ADMIN.id,
            granted_by=9,
            ticket="T-TZ",
            expires="2027-01-31T00:00:00",
            stdout=StringIO(),
        )
        access = ReviewAccess.objects.get(admin_id=ADMIN.id, revoked_at__isnull=True)
        out = StringIO()
        call_command("list_review_access", stdout=out)
        expected = timezone.localtime(access.expires_at).strftime("%Y-%m-%d %H:%M")
        self.assertIn(expected, out.getvalue())
        self.assertIn(f"（{timezone.get_current_timezone_name()}）", out.getvalue())
        call_command("revoke_review_access", user_id=ADMIN.id, by=9, stdout=StringIO())
        self.assertFalse(
            ReviewAccess.objects.filter(admin_id=ADMIN.id, revoked_at__isnull=True).exists()
        )
        call_command(
            "set_review_policy",
            enabled_at="2027-01-01T00:00:00",
            earliest_from="2026-12-01T00:00:00",
            notice_zh="新告知",
            contact="新联系人",
            by=9,
            stdout=StringIO(),
        )
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.notice_zh, "新告知")
        self.assertEqual(self.policy.policy_version, 2)
        self.assertTrue(ReviewAudit.objects.filter(kind="policy").exists())
        self.assertTrue(Audit.objects.filter(action="更新对话查阅策略").exists())

    def test_grant_rolls_back_when_audit_write_fails(self):
        with self.assertRaises(RuntimeError):
            with patch(
                "enterprise.management.commands.grant_review_access.ReviewAudit.objects.create",
                side_effect=RuntimeError("audit store down"),
            ):
                call_command(
                    "grant_review_access", user_id=ADMIN.id, granted_by=9, stdout=StringIO()
                )
        self.assertFalse(ReviewAccess.objects.filter(admin_id=ADMIN.id).exists())

    def test_revoke_rolls_back_when_audit_write_fails(self):
        call_command("grant_review_access", user_id=ADMIN.id, granted_by=9, stdout=StringIO())
        with self.assertRaises(RuntimeError):
            with patch(
                "enterprise.management.commands.revoke_review_access.ReviewAudit.objects.create",
                side_effect=RuntimeError("audit store down"),
            ):
                call_command("revoke_review_access", user_id=ADMIN.id, by=9, stdout=StringIO())
        self.assertTrue(
            ReviewAccess.objects.filter(admin_id=ADMIN.id, revoked_at__isnull=True).exists()
        )

    def test_policy_update_rolls_back_when_audit_write_fails(self):
        version = self.policy.policy_version
        with self.assertRaises(RuntimeError):
            with patch(
                "enterprise.management.commands.set_review_policy.ReviewAudit.objects.create",
                side_effect=RuntimeError("audit store down"),
            ):
                call_command(
                    "set_review_policy",
                    enabled_at="2027-02-01T00:00:00",
                    earliest_from="2026-12-15T00:00:00",
                    notice_zh="应回滚的告知",
                    contact="应回滚的联系人",
                    by=9,
                    stdout=StringIO(),
                )
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.policy_version, version)
        self.assertNotEqual(self.policy.notice_zh, "应回滚的告知")

    def test_policy_singleton_rejects_a_second_row(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReviewPolicy.objects.create(
                    enabled_at=timezone.now(),
                    earliest_from=timezone.now() - timedelta(days=30),
                    notice_zh="第二条策略",
                    notice_en="dup",
                    contact="联系人",
                )


class MigrationDedupTest(TransactionTestCase):
    """0009 must collapse duplicate policies before adding the unique index."""

    def test_0009_collapses_duplicates_before_unique_index(self):
        self.addCleanup(call_command, "migrate", "enterprise", verbosity=0)
        call_command("migrate", "enterprise", "0008", verbosity=0)
        now = timezone.now()
        with connection.cursor() as cursor:
            for _ in range(2):
                cursor.execute(
                    "INSERT INTO enterprise_reviewpolicy"
                    " (earliest_from, enabled_at, policy_version, notice_zh,"
                    " notice_en, contact, include_hidden, updated_at)"
                    " VALUES (%s, %s, 1, '告知', '', '合规部', false, %s)",
                    [now - timedelta(days=30), now - timedelta(days=30), now],
                )
        call_command("migrate", "enterprise", "0009", verbosity=0)
        kept = list(
            ReviewPolicy.objects.order_by("pk").values_list("policy_version", flat=True)
        )
        self.assertEqual(kept, [1])
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReviewPolicy.objects.create(
                    enabled_at=timezone.now(),
                    earliest_from=timezone.now() - timedelta(days=30),
                    notice_zh="第二条策略",
                    contact="联系人",
                )

    def test_singleton_false_rejected_by_check_constraint(self):
        call_command("migrate", "enterprise", verbosity=0)
        # 唯一索引只挡两条 True；显式写入 False 由 CheckConstraint 拒绝。
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReviewPolicy.objects.create(
                    enabled_at=timezone.now(),
                    earliest_from=timezone.now() - timedelta(days=30),
                    notice_zh="假值策略",
                    contact="联系人",
                    singleton=False,
                )


class MigrationDedupSelectionTest(TransactionTestCase):
    """0009 collapses identical rows and aborts on real conflicts until ruled."""

    def setUp(self):
        self.addCleanup(call_command, "migrate", "enterprise", verbosity=0)
        call_command("migrate", "enterprise", "0008", verbosity=0)

    def insert_policy(self, now, earliest, hidden, version=1, enabled=None):
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO enterprise_reviewpolicy"
                " (earliest_from, enabled_at, policy_version, notice_zh,"
                " notice_en, contact, include_hidden, updated_at)"
                " VALUES (%s, %s, %s, '告知', '', '合规部', %s, %s)",
                [earliest, enabled if enabled is not None else now - timedelta(days=30),
                 version, hidden, now],
            )

    def policies(self):
        # The database sits at migration 0008 here, so the singleton column
        # and the 0010 audit columns must stay out of the SQL.
        return ReviewPolicy.objects.defer("singleton")

    def policy_audits(self):
        return ReviewAudit.objects.defer("first_run_id", "last_run_id").filter(kind="policy")

    def clear_policies(self):
        # Aborted cases must empty the table before addCleanup re-runs the
        # full migrate, or the cleanup itself aborts on the same conflict.
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM enterprise_reviewpolicy")

    def test_same_version_conflict_aborts_and_keeps_both_rows(self):
        now = timezone.now()
        self.insert_policy(now, now - timedelta(days=1), False)
        self.insert_policy(now, now - timedelta(days=365), True)
        with self.assertRaises(RuntimeError):
            call_command("migrate", "enterprise", "0011", verbosity=0)
        self.assertEqual(self.policies().count(), 2)
        self.assertFalse(self.policy_audits().exists())
        self.clear_policies()

    def test_pending_first_row_same_version_aborts(self):
        now = timezone.now()
        self.insert_policy(
            now, now - timedelta(days=1), False, enabled=now + timedelta(days=2)
        )
        self.insert_policy(now, now - timedelta(days=365), True)
        with self.assertRaises(RuntimeError):
            call_command("migrate", "enterprise", "0011", verbosity=0)
        self.assertEqual(self.policies().count(), 2)
        self.clear_policies()

    def test_identical_duplicates_collapse_silently(self):
        now = timezone.now()
        self.insert_policy(now, now - timedelta(days=30), False)
        self.insert_policy(now, now - timedelta(days=30), False)
        call_command("migrate", "enterprise", "0011", verbosity=0)
        self.assertEqual(ReviewPolicy.objects.count(), 1)
        self.assertFalse(ReviewAudit.objects.filter(kind="policy").exists())

    def test_cross_version_conflict_aborts(self):
        now = timezone.now()
        self.insert_policy(now, now - timedelta(days=30), False, version=1)
        self.insert_policy(now, now - timedelta(days=30), False, version=3)
        with self.assertRaises(RuntimeError):
            call_command("migrate", "enterprise", "0011", verbosity=0)
        self.assertEqual(self.policies().count(), 2)
        self.clear_policies()

    def test_manual_selection_then_migrate_completes(self):
        now = timezone.now()
        self.insert_policy(now, now - timedelta(days=1), False)
        self.insert_policy(now, now - timedelta(days=365), True)
        with self.assertRaises(RuntimeError):
            call_command("migrate", "enterprise", "0011", verbosity=0)
        keep = self.policies().get(include_hidden=True)
        call_command("select_review_policy", pk=keep.pk, by=9, stdout=StringIO())
        kept = self.policies().get()
        self.assertEqual(kept.pk, keep.pk)
        # Both rows are v1, so the always-on bump lands on v2.
        self.assertEqual(kept.policy_version, 2)
        results = list(self.policy_audits().order_by("id").values_list("result", flat=True))
        self.assertEqual(results, ["manual-dropped", "manual-selected"])
        self.assertTrue(Audit.objects.filter(action="核定对话查阅策略").exists())
        call_command("migrate", "enterprise", "0011", verbosity=0)
        self.assertEqual(ReviewPolicy.objects.count(), 1)

    def test_manual_selection_bumps_past_every_candidate_version(self):
        # 首行 v2（限制）、次行 v1（宽）：保留低版本的宽行时，新版本必须越过
        # 被删的 v2，否则读过 v2 告知的员工不会再收到新范围的弹窗。
        now = timezone.now()
        self.insert_policy(now, now - timedelta(days=1), False, version=2)
        self.insert_policy(now, now - timedelta(days=365), True, version=1)
        with self.assertRaises(RuntimeError):
            call_command("migrate", "enterprise", "0011", verbosity=0)
        keep = self.policies().get(include_hidden=True)
        call_command("select_review_policy", pk=keep.pk, by=9, stdout=StringIO())
        kept = self.policies().get()
        self.assertEqual(kept.policy_version, 3)
        audited = list(
            self.policy_audits().order_by("id").values_list("result", "policy_version")
        )
        self.assertEqual(audited, [("manual-dropped", 2), ("manual-selected", 3)])

    def test_stale_selection_aborts_without_writes(self):
        now = timezone.now()
        self.insert_policy(now, now - timedelta(days=1), False)
        self.insert_policy(now, now - timedelta(days=365), True)
        with self.assertRaises(RuntimeError):
            call_command("migrate", "enterprise", "0011", verbosity=0)
        with self.assertRaises(CommandError):
            call_command("select_review_policy", pk=999, by=9, stdout=StringIO())
        self.assertEqual(self.policies().count(), 2)
        self.assertFalse(self.policy_audits().exists())
        self.assertFalse(Audit.objects.exists())
        self.clear_policies()

    @skipUnless(connection.vendor == "postgresql", "requires FOR UPDATE row locks")
    def test_concurrent_opposite_selections_keep_exactly_one_row(self):
        now = timezone.now()
        self.insert_policy(now, now - timedelta(days=1), False)
        self.insert_policy(now, now - timedelta(days=365), True)
        with self.assertRaises(RuntimeError):
            call_command("migrate", "enterprise", "0011", verbosity=0)
        first_pk, second_pk = [row.pk for row in self.policies()]
        barrier = threading.Barrier(2)
        outcomes = []

        def ruling(pk, by):
            barrier.wait()
            try:
                out = StringIO()
                call_command("select_review_policy", pk=pk, by=by, stdout=out)
                outcomes.append(("ok", out.getvalue()))
            except Exception as exc:  # CommandError 或数据库异常（如死锁牺牲者）
                outcomes.append(("err", f"{type(exc).__name__}: {exc}"))
            finally:
                connection.close()

        threads = [
            threading.Thread(target=ruling, args=(first_pk, 9)),
            threading.Thread(target=ruling, args=(second_pk, 10)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        # 不变量与交错顺序无关（含 PG 死锁检测牺牲其一）：恒剩 1 行、
        # 恰好一条成功管理审计、恰好一个命令成功完成。
        self.assertEqual(self.policies().count(), 1)
        self.assertEqual(Audit.objects.count(), 1)
        self.assertEqual(sum(1 for status, _ in outcomes if status == "ok"), 1)
