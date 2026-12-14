from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from octop.api.app import _install_exception_handlers
from octop.api.deps import current_user, get_server
from octop.api.routers import auth_phone, event_credits
from octop.infra.auth.phone_sms import PhoneSmsService
from octop.infra.auth.sms_delivery import MockSmsSender, SmsVerificationSettings
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import DatabasePool, PostgresPool, SqlitePool
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.db.repos.settings import SettingsRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.promos.service import PromoService
from octop.infra.users.identity import User


@pytest.fixture(params=["sqlite", "postgresql"])
def db(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[DatabasePool]:
    pool: DatabasePool
    if request.param == "postgresql":
        url = os.environ.get("MOSSWORK_TEST_DATABASE_URL")
        if not url:
            pytest.skip("dedicated PostgreSQL required")
        from tests.integration.test_postgresql_control_plane import _reset_public_schema

        pool = PostgresPool(url)
        _reset_public_schema(pool)
    else:
        pool = SqlitePool(tmp_path / "sms.db")
    try:
        run_migrations(pool)
        yield pool
    finally:
        pool.close()


def test_admin_settings_control_tencent_payload_and_expiry(
    db: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "PROVIDER",
        "SDK_APP_ID",
        "SIGN_NAME",
        "TEMPLATE_ID",
        "REGION",
        "SECRET_ID",
        "SECRET_KEY",
    ):
        monkeypatch.delenv(f"MOSSWORK_SMS_{name}", raising=False)
    monkeypatch.setenv("MOSSWORK_SMS_COOLDOWN_SECONDS", "25")
    monkeypatch.setenv("MOSSWORK_SMS_HOURLY_LIMIT", "invalid")
    monkeypatch.setenv("TURNSTILE_MOCK", "1")
    monkeypatch.setenv("TURNSTILE_MOCK_TOKEN", "test-captcha")
    monkeypatch.setattr("octop.infra.auth.phone_sms.now_ts", lambda: 1000)
    monkeypatch.setattr("octop.infra.auth.phone_sms.secrets.randbelow", lambda _: 12345)
    deliveries = []

    def capture(url: str, body: str, headers: dict[str, str]) -> dict[str, Any]:
        assert url == "https://sms.tencentcloudapi.com"
        assert headers["X-TC-Region"] == "ap-beijing"
        deliveries.append(json.loads(body))
        return {"Response": {"SendStatusSet": [{"Code": "Ok"}]}}

    monkeypatch.setattr("octop.infra.auth.sms_delivery._post_json", capture)
    services = SimpleNamespace(
        db=db,
        settings_repo=SettingsRepo(db),
        secret_repo=SecretRepo(db),
        config=SimpleNamespace(company_url="https://event.example"),
    )
    app = FastAPI()
    app.include_router(event_credits.admin_router, prefix="/api/admin")
    app.include_router(auth_phone.router, prefix="/api/auth")
    _install_exception_handlers(app)
    app.dependency_overrides[get_server] = lambda: SimpleNamespace(services=services)
    app.dependency_overrides[current_user] = lambda: User(1, "operator", "user", None)
    path = "/api/admin/sms-config"
    delivery = {
        "provider": "tencent",
        "sdk_app_id": "test-app",
        "sign_name": "测试签名",
        "template_id": "test-template",
        "region": "ap-beijing",
    }
    policy = {
        "template_parameters": "code_and_minutes",
        "validity_minutes": 7,
        "cooldown_seconds": 12,
        "phone_hourly_limit": 2,
        "ip_hourly_limit": 3,
        "max_attempts": 2,
    }
    with TestClient(app) as client:
        assert client.put(path, json=delivery).status_code == 403
        app.dependency_overrides[current_user] = lambda: User(1, "operator", "admin", None)
        legacy = client.put(
            path, json={**delivery, "secret_id": "fixture-id", "secret_key": "fixture-key"}
        ).json()
        assert legacy["verification"] == {
            "template_parameters": "code",
            "validity_minutes": 5,
            "cooldown_seconds": 25,
            "phone_hourly_limit": 5,
            "ip_hourly_limit": 30,
            "max_attempts": 5,
        }
        assert (
            client.post(path + "/test", json={"phone": "13800138001"}).json()["expires_in"] == 300
        )
        assert deliveries[0]["TemplateParamSet"] == ["012345"]

        saved = client.put(path, json={**delivery, "verification": policy}).json()
        assert saved["verification"] == policy and saved["secret_key_set"]
        assert "secret_key" not in saved and "secret_id" not in saved
        assert client.put(path, json=delivery).json() == saved
        assert (
            client.put(path, json={**delivery, "verification": {"validity_minutes": 7}}).json()
            == saved
        )
        for field, value in [
            ("cooldown_seconds", 0),
            ("phone_hourly_limit", -1),
            ("ip_hourly_limit", True),
            ("max_attempts", 2**31),
            ("validity_minutes", 1.5),
            ("template_parameters", "unknown"),
        ]:
            assert (
                client.put(path, json={**delivery, "verification": {field: value}}).status_code
                == 422
            )
        assert client.get(path).json() == saved
        operator = UserRepo(db).create(username="operator", password_hash="x", role="admin")
        promos = PromoService(db, base_url=services.config.company_url)
        campaign = promos.create_campaign(
            operator,
            {
                "slug": "test",
                "name": "test",
                "amount_micro_cny": 100,
                "status": "active",
            },
        )
        promos.issue_batch(
            campaign["id"], count=1, batch_no="test", code_prefix="S", actor_id=operator
        )
        qr_token = promos.export_rows(campaign["id"])[0]["qr_token"]
        payload = {
            "purpose": "event_claim",
            "phone": "13800138002",
            "captcha_token": "test-captcha",
            "qr_token": qr_token,
        }
        assert client.post("/api/auth/phone/send-code", json=payload).json() == {
            "expires_in": 420,
            "next_send_in": 12,
        }
        assert deliveries[1] == {
            "TemplateParamSet": ["012345", "7"],
            "SignName": delivery["sign_name"],
            "SmsSdkAppId": "test-app",
            "TemplateId": "test-template",
            "PhoneNumberSet": ["+8613800138002"],
        }
        limited = client.post("/api/auth/phone/send-code", json={**payload, "purpose": "login"})
        assert limited.status_code == 429 and len(deliveries) == 2
        assert limited.json()["error"]["details"]["retry_after_seconds"] == 12
        claim = promos.claim(qr_token=qr_token, phone=payload["phone"], display_name=None, now=1002)
        handoff = claim["web_login_url"].split("handoff_token=", 1)[1]
        monkeypatch.setattr("octop.infra.promos.service.now_ts", lambda: 1003)
        assert (
            client.get("/api/auth/phone/handoff", params={"handoff_token": handoff}).json()[
                "next_send_in"
            ]
            == 9
        )

    service = PhoneSmsService.from_services(services)
    with pytest.raises(MossworkError) as expired:
        service.verify("13800138001", "login", "012345", now=1300)
    assert expired.value.code == ErrorCode.PHONE_AUTH_FAILED
    assert service.verify("13800138002", "event_claim", "012345", now=1419) == "13800138002"


def test_configured_hourly_limits_and_verification_attempts(db: DatabasePool) -> None:
    settings = SmsVerificationSettings(
        cooldown_seconds=10, phone_hourly_limit=1, ip_hourly_limit=2, max_attempts=2
    )
    sender = MockSmsSender()
    sms = PhoneSmsService(db, secret="test", sender=sender, verification=settings)
    first, second, third = "13800138001", "13800138002", "13800138003"
    sms.send_code(first, "login", client_ip="ip-a", now=100)
    with pytest.raises(MossworkError) as phone_limit:
        sms.send_code(first, "event_claim", client_ip="ip-b", now=110)
    assert phone_limit.value.code == ErrorCode.SMS_RATE_LIMITED
    sms.send_code(second, "event_claim", client_ip="ip-a", now=111, code_factory=lambda: "111111")
    with pytest.raises(MossworkError) as ip_limit:
        sms.send_code(third, "login", client_ip="ip-a", now=112)
    assert ip_limit.value.code == ErrorCode.SMS_RATE_LIMITED
    for expected in (ErrorCode.PHONE_AUTH_FAILED, ErrorCode.SMS_RATE_LIMITED):
        with pytest.raises(MossworkError) as wrong:
            sms.verify(second, "event_claim", "222222", now=113)
        assert wrong.value.code == expected
    with pytest.raises(MossworkError) as consumed:
        sms.verify(second, "event_claim", "111111", now=114)
    assert consumed.value.code == ErrorCode.PHONE_AUTH_FAILED
    sms.send_code(first, "login", client_ip="ip-a", now=3701)
    assert len(sender.sent) == 3
