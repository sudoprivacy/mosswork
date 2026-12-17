import hashlib
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from octop.api.app import _install_exception_handlers
from octop.api.middleware.error_context import ErrorContextMiddleware
from octop.api.middleware.jwt_auth import install
from octop.api.routers.company_runtime import router
from octop.config import MossworkConfig
from octop.infra.company_runtime.client import CompanyClient
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import build_shared_services
from octop.infra.utils.paths import PathLayout
from tests.support.http import serve_http


@pytest.fixture
def company(tmp_path, request):
    db = SqlitePool(tmp_path / "company.db")
    run_migrations(db)
    services = build_shared_services(
        paths=PathLayout(tmp_path), config=MossworkConfig(company_runtime_enabled=True), db=db
    )
    if getattr(request, "param", None) == "qr-created":
        from octop.infra.promos.service import PromoService
        from tests.unit.promos.test_event_credits import _campaign, _token

        admin = services.user_repo.create(username="issuer", role="admin")
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO model_pricing(model_ref,input_micro_cny_per_1m,output_micro_cny_per_1m,effective_from,enabled,created_at,updated_at) VALUES ('test/model',1000000,2000000,-1,1,0,0)"
            )
        campaign = _campaign(db, admin, grant_role_id="user", grant_model_refs=["test/model"])
        promo = PromoService(db)
        promo.issue_batch(
            int(campaign["id"]), count=1, batch_no="native", code_prefix="NAT", actor_id=admin
        )
        claimed = promo.claim(
            qr_token=_token(db), phone="13800138012", display_name="employee", now=int(time.time())
        )
        assert claimed["auto_redeemed"]
        owner = int(claimed["user_id"])
    else:
        owner = services.user_repo.create(
            username="employee",
            role="user",
            permissions=["skill_packages", "knowledge_bases", "connectors", "terminal"],
        )
    services.user_policy_repo.set(
        owner, "model_access", json.dumps({"model_refs": ["test/model"], "revision": "fixture"})
    )
    services.agent_repo.create(agent_id="expert", user_id=owner, name="Test Expert")
    for thread in ("thread1", "thread2", "thread3"):
        services.thread_repo.insert(
            thread_id=thread,
            agent_id="expert",
            user_id=owner,
            channel_type="dashboard",
            session_key=thread,
            last_active=0,
        )
    credentials = ["mosswork-device.test1", "mosswork-device.test2"]
    for i, credential in enumerate(credentials):
        now = int(time.time())
        services.device_repo.issue_code(f"code{i}", owner, f"session{i}", now + 100, now + 3600)
        services.device_repo.pair(
            f"code{i}",
            f"device{i}",
            hashlib.sha256(credential.encode()).hexdigest(),
            "Test",
            "darwin",
            2,
            now,
        )
    server = SimpleNamespace(_started=True, services=services)
    app = FastAPI()
    app.add_middleware(ErrorContextMiddleware)
    app.state.mosswork_server = server
    app.include_router(router, prefix="/api")
    _install_exception_handlers(app)
    install(app, server)
    client = CompanyClient(
        "http://company.test", credentials[0], transport=httpx.ASGITransport(app=app)
    )
    yield server, client, credentials, owner
    db.close()


@pytest.fixture
async def streaming_company(company):
    server, client, credentials, owner = company
    async with serve_http(client.http._transport.app) as origin:
        streaming_client = CompanyClient(origin, credentials[0])
        try:
            yield server, streaming_client, credentials, owner
        finally:
            await streaming_client.close()
