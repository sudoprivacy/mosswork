"""Use two empty, dedicated test databases for the offline signer's binding contract."""

import os
from pathlib import Path

import psycopg
import pytest


@pytest.mark.postgresql
def test_customer_pg_binding(monkeypatch):
    urls = {
        "business": os.getenv("MOSSWORK_TEST_CUSTOMER_BUSINESS_URL"),
        "communication": os.getenv("MOSSWORK_TEST_CUSTOMER_COMMUNICATION_URL"),
    }
    if not all(urls.values()):
        pytest.skip("Provide both dedicated customer PG test URLs")
    scripts = Path(__file__).resolve().parents[2] / "docker/enterprise/offline"
    monkeypatch.syspath_prepend(str(scripts))
    from check_customer_pg import DatabaseCheckError, check_databases

    def run(*, bind=False, bound=False, targets=urls, fingerprint="fixture-site"):
        check_databases(targets, fingerprint, bind=bind, bound=bound)

    # Only use databases that passed the empty-schema preflight.
    for url in urls.values():
        with psycopg.connect(url) as conn:
            assert conn.execute(
                "SELECT to_regclass('public.mosswork_offline_binding')"
            ).fetchone() == (None,)
    run()
    with pytest.raises(DatabaseCheckError, match="same database"):
        run(bind=True, targets={**urls, "communication": urls["business"]})
    with pytest.raises(DatabaseCheckError, match="missing binding"):
        run(bound=True)
    with psycopg.connect(urls["communication"], autocommit=True) as im:
        im.execute("CREATE TABLE public.customer_binding_test (id int)")
        try:
            with pytest.raises(DatabaseCheckError, match="communication: expected an empty"):
                run(bind=True)
            with psycopg.connect(urls["business"]) as app:
                assert app.execute(
                    "SELECT to_regclass('public.mosswork_offline_binding')"
                ).fetchone() == (None,)
        finally:
            im.execute("DROP TABLE public.customer_binding_test")
    try:
        run(bind=True)
        run(bind=True, bound=True)
        with pytest.raises(DatabaseCheckError, match="another site"):
            run(bind=True, fingerprint="other")
        with pytest.raises(DatabaseCheckError, match="another site"):
            run(targets={"business": urls["communication"], "communication": urls["business"]})
    finally:
        for url in urls.values():
            with psycopg.connect(url) as conn:
                conn.execute("DROP TABLE IF EXISTS public.mosswork_offline_binding")
