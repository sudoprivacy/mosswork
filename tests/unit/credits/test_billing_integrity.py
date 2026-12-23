import pytest
from tests.unit.credits.test_billing_ops import _db, _enable, _price, _user, grant_credit

from octop.infra.credits.billing import (
    retry_pending_usage,
    settle_usage,
    upsert_pricing,
    wallet_summary,
)
from octop.infra.credits.guards import begin_billed_stream
from octop.infra.credits.holds import retry_failed_holds, settle_hold
from octop.infra.db.repos.usage import UsageRepo
from octop.infra.errors import MossworkError
from octop.infra.gateway.process.usage_record import record_turn_usage


def seeded(tmp_path, enabled=True, amount=1000000):
    db, admin = _db(tmp_path)
    u = _user(db, "audit")
    if enabled:
        _enable(db, u)
    with db.transaction() as c:
        c.execute(
            "INSERT INTO agents(agent_id,user_id,name,enabled,created_at,updated_at) VALUES('probe',?,'x',1,1,1)",
            (u,),
        )
        grant_credit(
            c,
            user_id=u,
            amount=amount,
            expires_at=2200000000,
            source="topup",
            kind="topup",
            now=10,
            bucket="paid",
            dialect="sqlite",
        )
    return db, u, admin


def row(db, sql):
    with db.connect() as c:
        return tuple(c.execute(sql).fetchone())


def debit(db):
    return row(
        db,
        "select count(*),coalesce(-sum(delta_micro_cny),0) from credit_ledger where kind='consume'",
    )


def usage(db, u, h=None, model="demo/m", n=100000):
    return UsageRepo(db).record(
        user_id=u,
        agent_id="probe",
        thread_id="t",
        model=model,
        input_tokens=0,
        output_tokens=n,
        credit_hold_id=h,
    )


def test_eight_calls(tmp_path):
    db, u, a = seeded(tmp_path, amount=800000)
    _price(db, a)
    for _i in range(8):
        h = begin_billed_stream(db, u, "demo/m", "turn", max_output_tokens=100000)
        k = usage(db, u, h)
        for _replay in range(2):
            settle_hold(db, h, {"output_tokens": 100000}, k)
    try:
        begin_billed_stream(db, u, "demo/m", "turn", max_output_tokens=100000)
    except MossworkError as e:
        assert str(e.code) == "CREDIT_EXHAUSTED"
    else:
        raise AssertionError("ninth admitted")
    assert debit(db) == (8, 800000)
    record_turn_usage(
        UsageRepo(db),
        agent_id="probe",
        thread_id="t",
        user_id=u,
        calls=[{"model": "demo/m", "output_tokens": 100000}] * 8,
        turn_key="turn",
    )
    assert debit(db) == (8, 800000)


def test_policy(tmp_path):
    db, u, a = seeded(tmp_path, False)
    _price(db, a)
    h = begin_billed_stream(db, u, "demo/m", max_output_tokens=100000)
    k = usage(db, u, h)
    settle_usage(db, usage_log_id=k)
    assert h is None and debit(db) == (0, 0)
    assert row(db, "select pricing_id,sell_micro_cny,cost_micro_cny from usage_log") == (
        None,
        None,
        None,
    )


def test_open_price(tmp_path):
    db, u, a = seeded(tmp_path)
    _price(db, a)
    h = begin_billed_stream(db, u, "demo/m", max_output_tokens=100000)
    with pytest.raises(MossworkError) as locked:
        _price(db, a, output_micro=3000000)
    assert str(locked.value.code) == "PRICING_VERSION_LOCKED"
    _price(db, a, output_micro=3000000, effective_from=2)
    settle_hold(db, h, {"output_tokens": 100000}, usage(db, u, h))
    assert debit(db) == (1, 100000)
    new = begin_billed_stream(db, u, "demo/m", max_output_tokens=100000)
    settle_hold(db, new, {"output_tokens": 100000}, usage(db, u, new))
    assert debit(db) == (2, 400000)


def test_repair(tmp_path):
    db, u, a = seeded(tmp_path)
    try:
        record_turn_usage(
            UsageRepo(db),
            agent_id="probe",
            thread_id="t",
            user_id=u,
            calls=[{"model": "demo/m", "output_tokens": 100000, "input_tokens": 0}],
        )
    except MossworkError as e:
        assert str(e.code) == "MODEL_PRICING_MISSING"
    _price(db, a)
    assert retry_pending_usage(db) == 0
    assert retry_failed_holds(db) == 1
    assert retry_failed_holds(db) == 0
    assert row(db, "select status from credit_usage_settlements") == ("settled",)
    assert debit(db) == (1, 100000)


def test_cost(tmp_path):
    db, u, a = seeded(tmp_path)
    upsert_pricing(
        db,
        model_ref="demo/m",
        input_micro=1000000,
        output_micro=1000000,
        cache_read_micro=5000,
        cache_write_micro=5000,
        cost_input_micro=500000,
        cost_output_micro=500000,
        enabled=True,
        effective_from=1,
        actor_id=a,
    )
    h = begin_billed_stream(db, u, "demo/m", max_output_tokens=100000)
    settle_hold(db, h, {"output_tokens": 100000}, usage(db, u, h))
    v = row(db, "select sell_micro_cny,cost_micro_cny from usage_log")
    assert v == (100000, 50000)


def test_legacy_cost(tmp_path):
    db, u, a = seeded(tmp_path)
    upsert_pricing(
        db,
        model_ref="demo/m",
        input_micro=1000000,
        output_micro=1000000,
        cache_read_micro=5000,
        cache_write_micro=5000,
        cost_input_micro=500000,
        cost_output_micro=500000,
        cost_cache_read_micro=1000,
        cost_cache_write_micro=1000,
        enabled=True,
        effective_from=1,
        actor_id=a,
    )
    k = usage(db, u)
    settle_usage(db, usage_log_id=k)
    v = row(db, "select sell_micro_cny,cost_micro_cny from usage_log")
    assert v == (100000, 50000)


def test_append_version(tmp_path):
    db, u, a = seeded(tmp_path)
    _price(db, a)
    h = begin_billed_stream(db, u, "demo/m", max_output_tokens=100000)
    _price(db, a, output_micro=3000000, effective_from=2)
    settle_hold(db, h, {"output_tokens": 100000}, usage(db, u, h))
    assert debit(db) == (1, 100000)
    h2 = begin_billed_stream(db, u, "demo/m", max_output_tokens=100000)
    settle_hold(db, h2, {"output_tokens": 100000}, usage(db, u, h2))
    assert debit(db) == (2, 400000)


def test_manual_retry_uses_stored_usage_once_and_skips_non_failures(tmp_path):
    from octop.infra.credits.holds import mark_settlement_failed

    db, uid, admin = seeded(tmp_path)
    _price(db, admin)
    failed = begin_billed_stream(db, uid, "demo/m")
    active = begin_billed_stream(db, uid, "demo/m")
    assert failed and active
    for _ in range(4):
        mark_settlement_failed(db, failed, usage={"output_tokens": 100}, error="test")
    assert retry_failed_holds(db) == 0
    targets = [failed, failed, active, 99999]
    assert retry_failed_holds(db, hold_ids=targets, fallback_usage={"output_tokens": 500}) == 1
    assert retry_failed_holds(db, hold_ids=targets) == 0
    assert debit(db) == (1, 100)
    assert wallet_summary(db, uid)["reserved_micro_cny"] == 50000


def test_retry(tmp_path):
    from octop.infra.credits.holds import mark_settlement_failed

    db, u, a = seeded(tmp_path, amount=2000000)
    _price(db, a)
    for i in range(10):
        h = begin_billed_stream(db, u, "demo/m", "turn", max_output_tokens=100000)
        k = usage(db, u, h)
        if i == 7:
            mark_settlement_failed(db, h, usage={"output_tokens": 100000}, error="qa")
        else:
            settle_hold(db, h, {"output_tokens": 100000}, k)
    assert debit(db) == (9, 900000)
    assert wallet_summary(db, u)["reserved_micro_cny"] == 100000
    assert retry_failed_holds(db) == 1
    assert retry_failed_holds(db) == 0
    assert debit(db) == (10, 1000000)
    assert wallet_summary(db, u)["reserved_micro_cny"] == 0


def test_budget(tmp_path):
    db, u, a = seeded(tmp_path)
    upsert_pricing(
        db,
        model_ref="demo/m",
        input_micro=1000000,
        output_micro=1000000,
        cache_read_micro=5000,
        cache_write_micro=5000,
        cost_input_micro=100000,
        cost_output_micro=100000,
        cost_cache_read_micro=1000,
        cost_cache_write_micro=1000,
        enabled=True,
        effective_from=1,
        actor_id=a,
    )
    with db.transaction() as c:
        c.execute(
            "INSERT INTO model_budgets(model_ref,daily_micro_cny,updated_at,updated_by) VALUES('demo/m',150000,1,?)",
            (a,),
        )
    h = begin_billed_stream(db, u, "demo/m", max_output_tokens=100000)
    settle_hold(db, h, {"output_tokens": 100000}, usage(db, u, h))
    h = begin_billed_stream(db, u, "demo/m", max_output_tokens=100000)
    assert h is not None


def test_agent(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from octop.infra.agents.middleware import token_quota as tq
    from octop.infra.db.repos.user_policies import UserPolicyRepo

    db, u, a = seeded(tmp_path, amount=800000)
    _price(db, a)
    cfg = {
        "configurable": {
            "turn_key": "loop",
            "model": "demo/m",
            "agent_id": "probe",
            "thread_id": "t",
            "user": u,
        }
    }
    monkeypatch.setattr(tq, "get_config", lambda: cfg)
    monkeypatch.setattr(tq, "runtime_config", lambda r: cfg)
    m = tq.TokenQuotaMiddleware(policy_repo=UserPolicyRepo(db), usage_repo=UsageRepo(db))
    req = SimpleNamespace(messages=[], model=None, model_settings={"max_tokens": 90000})
    calls = []

    async def handler(request):
        cid = "msg-" + str(len(calls))
        calls.append({"gateway_call_id": cid, "model": "demo/m", "output_tokens": 100000})
        return SimpleNamespace(
            result=[
                {
                    "id": cid,
                    "usage_metadata": {
                        "input_tokens": 0,
                        "output_tokens": 100000,
                        "total_tokens": 100000,
                    },
                }
            ]
        )

    async def loop():
        for _i in range(8):
            await m.awrap_model_call(req, handler)
        with pytest.raises(MossworkError) as ex:
            await m.awrap_model_call(req, handler)

        assert str(ex.value.code) == "CREDIT_EXHAUSTED"
        assert len(calls) == 8

    asyncio.run(loop())
    for _i in range(2):
        record_turn_usage(
            UsageRepo(db), agent_id="probe", thread_id="t", user_id=u, calls=calls, turn_key="loop"
        )
    assert debit(db) == (8, 800000)


def test_desktop_entry(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from octop.infra.company_runtime.service import CompanyRuntimeService

    db, u, a = seeded(tmp_path)
    _price(db, a)
    svc = SimpleNamespace(services=SimpleNamespace(db=db), owner=u)

    async def loop():
        body = {"model": "demo/m", "messages": [], "max_tokens": 150000}
        for state, cap, n, err in [
            ("frozen", None, 150000, "CREDIT_ACCOUNT_FROZEN"),
            ("active", 50000, 150000, "CREDIT_DAILY_CAP_REACHED"),
            ("active", None, 2000000, "CREDIT_HOLD_INSUFFICIENT"),
        ]:
            with db.transaction() as c:
                c.execute(
                    "UPDATE credit_accounts SET status=?,daily_cap_micro_cny=? WHERE user_id=?",
                    (state, cap, u),
                )
            with pytest.raises(MossworkError) as ex:
                async with CompanyRuntimeService.reserve_model(svc, dict(body, max_tokens=n)):
                    pytest.fail("model admitted unexpectedly")
            assert str(ex.value.code) == err
        with pytest.raises(RuntimeError):
            async with CompanyRuntimeService.reserve_model(svc, body):
                raise RuntimeError("simulated upstream disconnect")
        assert wallet_summary(db, u)["reserved_micro_cny"] == 0 and debit(db) == (0, 0)
        async with CompanyRuntimeService.reserve_model(svc, body) as h:
            settle_hold(db, h, {"output_tokens": 100000}, usage(db, u, h))
        assert debit(db) == (1, 100000)

    asyncio.run(loop())
