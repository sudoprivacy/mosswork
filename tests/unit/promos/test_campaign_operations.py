from pathlib import Path

from octop.infra.credits.reconcile import reconciliation_overview
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.users import UserRepo
from octop.infra.promos.service import PromoService


def test_voucher_support_across_pages_and_campaign_conversion(tmp_path: Path) -> None:
    db = SqlitePool(tmp_path / "ops.sqlite3")
    run_migrations(db)
    admin = UserRepo(db).create(username="ops", password_hash="unused", role="admin")
    service = PromoService(db)
    body = {
        "name": "Graduation",
        "slug": "graduation",
        "amount_micro_cny": 1_000_000_000,
        "status": "active",
        "auto_redeem_on_claim": False,
    }
    campaign = service.create_campaign(admin, body)["id"]
    other = service.create_campaign(admin, {**body, "slug": "other"})["id"]
    service.issue_batch(other, count=1, batch_no="other", code_prefix="", actor_id=admin)
    empty = reconciliation_overview(db, campaign_id=campaign, start=None, end=None)
    assert empty["claim_rate"] is None and empty["redemption_rate"] is None
    service.issue_batch(campaign, count=201, batch_no="first", code_prefix="V", actor_id=admin)
    first, second, *_ = service.export_rows(campaign)
    page, total = service.voucher_page(campaign, page=11, page_size=20)
    assert total == 201 and len(page) == 1
    oldest = page[0]
    assert oldest not in service.list_vouchers(campaign)
    assert oldest["id"] == service.lookup_voucher(first["qr_token"])["id"]
    assert oldest["id"] == service.lookup_voucher(first["voucher_code"])["id"]
    assert service.voucher_png(oldest["id"]).startswith(b"\x89PNG")
    assert service.voucher_page(campaign, page=12, page_size=20) == ([], 201)
    service.claim(qr_token=first["qr_token"], phone="13800000011", display_name=None)
    service.revoke(oldest["id"], actor_id=admin, note="lost card")
    assert service.lookup_voucher(first["qr_token"])["status"] == "revoked"
    user_id = service.claim(qr_token=second["qr_token"], phone="13800000012", display_name=None)[
        "user_id"
    ]
    service.redeem(user_id=user_id, voucher_code=second["voucher_code"], phone="13800000012")
    service.issue_batch(campaign, count=1, batch_no="replacement", code_prefix="R", actor_id=admin)
    report = reconciliation_overview(db, campaign_id=campaign, start=1, end=2)
    assert (report["issued_count"], report["claimed_count"], report["redeemed_count"]) == (
        202,
        2,
        1,
    )
    assert report["claim_rate"] == 2 / 202
    assert report["redemption_rate"] == 1 / 2
