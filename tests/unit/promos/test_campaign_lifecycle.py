from __future__ import annotations

import io
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from octop.infra.auth.phone_sms import PhoneSmsService
from octop.infra.auth.sms_delivery import (
    MockSmsSender,
    SmsConfig,
    TencentSmsSender,
    load_sms_config,
    public_sms_config,
    save_sms_config,
)
from octop.infra.credits.billing import expire_lapsed_claimed_vouchers
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.db.repos.settings import SettingsRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.promos.service import PromoService


@pytest.fixture
def db(tmp_path: Path) -> SqlitePool:
    pool = SqlitePool(tmp_path / "campaigns.sqlite3")
    run_migrations(pool)
    return pool


def test_active_campaign_requires_current_exact_model_price(db: SqlitePool) -> None:
    operator = UserRepo(db).create(username="operator", password_hash="x", role="admin")
    service = PromoService(db)
    body = {
        "name": "Conference",
        "slug": "conference",
        "amount_micro_cny": 1,
        "status": "active",
        "grant_model_refs": ["chosen/model"],
    }
    with db.transaction() as conn:
        for ref, stamp, enabled in [
            ("other/model", 0, 1),
            ("chosen/model", 50, 1),
            ("chosen/model", 70, 0),
        ]:
            conn.execute(
                "INSERT INTO model_pricing(model_ref, effective_from, enabled, "
                "input_micro_cny_per_1m, output_micro_cny_per_1m, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, 2, 0, 0)",
                (ref, stamp, enabled),
            )
    for ts in (49, 70):
        with pytest.raises(MossworkError) as missing:
            service.create_campaign(operator, body, now=ts)
        assert missing.value.code == ErrorCode.MODEL_PRICING_MISSING
    campaign = service.create_campaign(operator, body, now=50)
    with pytest.raises(MossworkError) as invalid:
        service.update_campaign(campaign["id"], {"starts_at": 80, "ends_at": 80}, actor_id=operator)
    assert invalid.value.status == 422


@pytest.mark.parametrize("manual_end", [True, False], ids=["operator", "deadline"])
def test_end_expires_only_unused_cards_and_preserves_recovery(
    db: SqlitePool, monkeypatch: pytest.MonkeyPatch, manual_end: bool
) -> None:
    clock = [100]
    monkeypatch.setattr("octop.infra.promos.service.now_ts", lambda: clock[0])
    operator = UserRepo(db).create(username="operator", password_hash="x", role="admin")
    service = PromoService(db, base_url="https://event.example")
    campaign = service.create_campaign(
        operator,
        {
            "name": "Seminar",
            "slug": "seminar",
            "amount_micro_cny": 100_000,
            "status": "active",
            "starts_at": 101,
            "ends_at": 110,
            "auto_redeem_on_claim": False,
        },
    )
    cid = campaign["id"]
    service.issue_batch(cid, count=3, batch_no="March", code_prefix="A", actor_id=operator)
    cards = service.export_rows(cid)
    assert service.public_view(cards[0]["qr_token"])["campaign"]["status"] == "scheduled"
    clock[0] = 101
    pending = service.claim(qr_token=cards[1]["qr_token"], phone="13800138001", display_name=None)
    person = service.claim(qr_token=cards[2]["qr_token"], phone="13800138002", display_name=None)
    assert service.pending_count(pending["user_id"]) == 1
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT value FROM user_policies WHERE user_id = ? AND name = 'credit_billing'",
                (pending["user_id"],),
            ).fetchone()["value"]
            == "1"
        )
    service.redeem(user_id=person["user_id"], voucher_code=person["voucher_code"], phone=None)
    service.update_campaign(cid, {"status": "paused"}, actor_id=operator)
    assert not service.public_view(cards[1]["qr_token"])["voucher"]["can_recover"]
    assert service.public_view(cards[2]["qr_token"])["voucher"]["can_recover"]
    if manual_end:
        service.update_campaign(cid, {"status": "ended"}, actor_id=operator)
    else:
        clock[0] = 110
    assert service.campaign_detail(cid)["counts"]["expired"] == 2
    assert service.pending_count(pending["user_id"]) == 0
    assert service.public_view(cards[0]["qr_token"])["voucher"]["status"] == "expired"
    with pytest.raises(MossworkError) as expired:
        service.redeem(user_id=pending["user_id"], voucher_code=pending["voucher_code"], phone=None)
    assert expired.value.code == ErrorCode.VOUCHER_EXPIRED
    recovered = service.claim(qr_token=cards[2]["qr_token"], phone="13800138002", display_name=None)
    token = recovered["web_login_url"].split("handoff_token=")[1]
    assert service.consume_handoff(token)["voucher_status"] == "redeemed"
    assert service.lookup_voucher(cards[0]["voucher_code"])["status"] == "expired"
    expire_lapsed_claimed_vouchers(db, clock[0])
    with db.connect() as conn:
        assert [
            r["status"] for r in conn.execute("SELECT status FROM promo_vouchers ORDER BY id")
        ] == ["expired", "expired", "redeemed"]
        assert conn.execute("SELECT COUNT(*) AS n FROM credit_grants").fetchone()["n"] == 1
    archive = zipfile.ZipFile(io.BytesIO(service.export_zip(cid)))
    png_files = [n for n in archive.namelist() if n.endswith(".png")]
    assert len(png_files) == 3
    images = {archive.read(name) for name in png_files}
    assert len(images) == 3
    assert service.voucher_png(service.list_vouchers(cid)[0]["id"]) in images
    assert archive.namelist() == png_files
    assert cards[0]["voucher_code"].encode() in service.export_csv(cid)


def test_sms_credentials_upgrade_and_keep_blank_fields(db: SqlitePool) -> None:
    settings, secrets = SettingsRepo(db), SecretRepo(db)
    secrets.put("sms.secret_id", b"old-id")
    secrets.put("sms.secret_key", b"original-key")
    assert load_sms_config(settings, secrets).secret_key == "original-key"
    upgraded = secrets.get("sms.secret_key")
    assert upgraded and b"original-key" not in upgraded
    config = save_sms_config(
        settings,
        secrets,
        provider="tencent",
        sdk_app_id="app",
        sign_name="sign",
        template_id="template",
        region="ap-guangzhou",
        secret_id="updated",
        secret_key=None,
    )
    assert (
        config.configured and config.secret_key == "original-key" and config.secret_id == "updated"
    )
    assert secrets.get("sms.secret_key") == upgraded
    assert secrets.get("sms.secret_id") != b"updated"
    assert "secret_key" not in public_sms_config(config)


@pytest.mark.parametrize(
    "response",
    [
        {
            "Response": {
                "RequestId": "r",
                "SendStatusSet": [{"Code": "FailedOperation.SignatureIncorrectOrUnapproved"}],
            }
        },
        {"Response": {"Error": {"Code": "AuthFailure"}}},
        {"Response": {"SendStatusSet": []}},
        {"Response": {"SendStatusSet": [{}]}},
    ],
)
def test_tencent_rejected_recipient_is_a_failed_send(db: SqlitePool, response: dict) -> None:
    config = SmsConfig("tencent", "app", "sign", "template", "ap-guangzhou", "id", "key")
    sender = TencentSmsSender(config, transport=lambda *_: response)
    service = PhoneSmsService(db, secret="test", sender=sender)
    with pytest.raises(MossworkError) as failure:
        service.send_code("13800138003", "login", client_ip="local")
    assert failure.value.code == ErrorCode.SMS_DELIVERY_FAILED
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM phone_sms_sends").fetchone()["status"] == "failed"
        assert conn.execute("SELECT COUNT(*) AS n FROM phone_sms_codes").fetchone()["n"] == 0


def test_verified_sms_is_consumed_once_and_resend_still_has_cooldown(db: SqlitePool) -> None:
    sms = PhoneSmsService(db, secret="test", sender=MockSmsSender())
    sms.send_code("13800138004", "login", client_ip="local", now=100, code_factory=lambda: "123456")
    barrier = Barrier(5)

    def login(_: int) -> bool:
        barrier.wait()
        try:
            sms.verify("13800138004", "login", "123456", now=101)
            return True
        except MossworkError as exc:
            assert exc.code == ErrorCode.PHONE_AUTH_FAILED
            return False

    with ThreadPoolExecutor(max_workers=5) as executor:
        assert sum(executor.map(login, range(5))) == 1
    with pytest.raises(MossworkError) as cooldown:
        sms.send_code("13800138004", "login", client_ip="local", now=101)
    assert cooldown.value.code == ErrorCode.SMS_RATE_LIMITED


def test_tencent_accepts_success_for_the_requested_number(db: SqlitePool) -> None:
    config = SmsConfig("tencent", "app", "sign", "template", "ap-guangzhou", "id", "key")
    response = {
        "Response": {
            "RequestId": "request",
            "SendStatusSet": [
                {"Code": "Ok", "PhoneNumber": "+8613800138005", "SerialNo": "message"}
            ],
        }
    }
    service = PhoneSmsService(
        db, secret="test", sender=TencentSmsSender(config, transport=lambda *_: response)
    )
    service.send_code(
        "13800138005", "event_claim", client_ip="local", code_factory=lambda: "765432"
    )
    assert service.verify("13800138005", "event_claim", "765432") == "13800138005"
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM phone_sms_sends").fetchone()["status"] == "ok"
