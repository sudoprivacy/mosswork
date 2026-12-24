"""Check bounded dashboard reads on SQLite and PostgreSQL."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from tests.unit.credits.test_pr2_operations import ops_db as ops_db

from octop.api.app import _install_exception_handlers
from octop.api.deps import current_user, get_server
from octop.api.routers import billing_admin, event_credits
from octop.config import MossworkConfig
from octop.infra.credits import billing
from octop.infra.credits.recharge import RechargeService
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.providers import ProviderRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.users.identity import User


@pytest.fixture
def panel(ops_db: Any) -> Any:
    db, admin, reviewer = ops_db
    users = UserRepo(db)
    uid = users.create(username="payer", role="external_event_user")
    other = users.create(username="second", role="external_event_user")
    services = SimpleNamespace(
        db=db, config=MossworkConfig(), secret_repo=None, provider_repo=ProviderRepo(db)
    )
    app = FastAPI()
    app.include_router(billing_admin.router, prefix="/admin")
    app.include_router(event_credits.admin_router, prefix="/admin")
    app.include_router(event_credits.router, prefix="/credits")
    _install_exception_handlers(app)
    app.dependency_overrides[get_server] = lambda: SimpleNamespace(services=services)

    def actor(request: Request) -> User:
        if request.url.path.startswith("/credits") or "as-event" in request.headers:
            return User(uid, "payer", "external_event_user", None)
        return User(admin, "admin", "admin", None)

    app.dependency_overrides[current_user] = actor
    with TestClient(app) as c:
        yield c, db, uid, other, admin, reviewer


def test_order_and_ledger_pages(panel: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, db, uid, other, admin, reviewer = panel
    service = RechargeService(db)
    orders = []
    for i in range(24):
        order = service.create_offline(
            user_id=uid if i < 23 else other,
            principal_micro=1_000_000,
            paid_micro=1_000_000,
            method="bank_transfer",
            payment_ref=f"pay{i}",
            payer_name="Payer",
            proof_file_ids=["private"],
            idempotency_key=f"qa-{i}",
            actor_id=admin,
        )
        service.confirm_paid(order["id"], actor_id=reviewer)
        orders.append(order["order_no"])
    url = f"/admin/wallets/{uid}"
    summary = client.get(url, params={"section": "overview"}).json()
    assert not {"usage", "refunds", "history", "limits"}.intersection(summary)
    assert "active_grants" not in summary["summary"]
    assert summary["order_total"] == 23
    assert len(summary["ledger"]["items"]) == 10
    assert len(summary["recharge_orders"]) == 10
    legacy = client.get(url).json()
    assert len(legacy["recharge_orders"]) == 23
    assert len(legacy["history"]) > 10
    for page in (1, 2, 3, 4):
        data = client.get(url, params={"section": "orders", "page": page}).json()
        assert data == client.get("/credits/recharge-orders", params={"page": page}).json()
        assert data["total"] == 23
        assert [o["order_no"] for o in data["items"]] == orders[:23][::-1][
            (page - 1) * 10 : page * 10
        ]
        assert all("proof_file_ids" not in o for o in data["items"])
    assert client.get(url + "?section=orders", headers={"as-event": "yes"}).status_code == 403
    assert client.get(url + "?section=other").status_code == 422
    assert client.get(url + "?section=history&page=0").status_code == 422
    assert client.get(url + "?section=history&page=2").json()["items"]
    grants = client.get(url + "?section=grants&page=3").json()
    assert grants["total"] == 23 and len(grants["items"]) == 3
    assert "limits" in client.get(url + "?section=limits").json()
    assert client.get(url + "?section=usage&month=2026-13").status_code == 422
    badge = client.get("/credits/summary?view=badge").json()
    full = client.get("/credits/summary").json()
    assert len(badge["active_grants"]) == 1 and len(full["active_grants"]) == 23
    assert badge["available_micro_cny"] == summary["summary"]["available_micro_cny"] == 23_000_000
    assert all(full[k] == v for k, v in summary["summary"].items())

    def unrelated(*args: Any, **kwargs: Any) -> None:
        pytest.fail("ledger paging must not reload the profile or all orders")

    monkeypatch.setattr(billing_admin.admin_views, "wallet_profile", unrelated)
    monkeypatch.setattr(RechargeService, "list_orders", unrelated)
    page2 = client.get(url + "?section=ledger&kind=topup&bucket=paid&page=2").json()
    assert page2["total"] == 23 and len(page2["items"]) == 10
    assert all(r["meta"]["method"] == "bank_transfer" for r in page2["items"])
    assert client.get("/credits/ledger?page=2&page_size=10").json() == page2


def test_compact_pricing_and_finance_tables(panel: Any) -> None:
    client, db, uid, _, admin, _ = panel
    now = now_ts()
    for ref in ("a/same", "b/same", "plugin:image"):
        for i in range(12):
            billing.upsert_pricing(
                db,
                model_ref=ref,
                input_micro=1_000_000 + i,
                output_micro=0,
                cache_read_micro=0,
                cache_write_micro=0,
                effective_from=now + (i - 9) * 3600,
                enabled=True,
                actor_id=admin,
            )
    compact = client.get("/admin/pricing?view=summary").json()["items"]
    assert len(compact) == 6 and sum(v["active"] for v in compact) == 3
    assert client.get("/admin/pricing?view=catalog").json()["items"] == []
    previous = client.get("/admin/pricing/a%2Fsame/versions?page=2").json()
    assert previous["total"] == 12 and len(previous["items"]) == 2
    assert all(v["model_ref"] == "a/same" for v in previous["items"])
    assert previous["current_id"] == next(
        v["id"] for v in compact if v["model_ref"] == "a/same" and v["active"]
    )
    updated = client.put(
        "/admin/pricing",
        json={"model_ref": "a/same", "input_cny_per_1m": "3", "effective_from": now + 1},
    ).json()
    assert {v["model_ref"] for v in updated["items"]} == {"a/same"}
    for i in range(11):
        client.post(
            "/admin/channel-partners", json={"name": f"partner{i}", "discount_ppm": 900000}
        ).raise_for_status()
    last = client.get("/admin/channel-partners?page=2").json()
    assert last["total"] == 11 and len(last["items"]) == 1
    for panel_path in (
        "invoices",
        "payments/events",
        "billing/alerts",
        "billing/alert-rules",
        "billing/model-budgets",
        "finance/unsettled-usage",
        "cards",
        "refunds",
        "approvals",
    ):
        path = "/admin/" + panel_path + "?page=1"
        assert client.get(path).json()["items"] == []
        assert client.get(path, headers={"as-event": "yes"}).status_code == 403
