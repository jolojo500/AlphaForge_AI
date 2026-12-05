"""Free-tier deployment: Postgres stores. Offline tests cover selection and encoding; the
round-trip against a real database is marked live (needs AF_DATABASE_URL)."""

import math
import os
import uuid

import pytest

from alphaforge import pg
from alphaforge.suitability import (
    RecordExistsError,
    get_suitability_store,
    set_suitability_store_override,
)
from alphaforge.trace_store import get_trace_store
from alphaforge.user_dossier import get_dossier_store, set_dossier_store_override
from alphaforge.users import get_user_store, set_user_store_override


def test_backends_select_the_postgres_stores_without_connecting(monkeypatch):
    for var in ("AF_TRACE_BACKEND", "AF_USERS_BACKEND", "AF_SUITABILITY_BACKEND", "AF_DOSSIER_BACKEND"):
        monkeypatch.setenv(var, "postgres")
    set_user_store_override(None)
    set_suitability_store_override(None)
    set_dossier_store_override(None)
    try:
        assert isinstance(get_trace_store(), pg.PostgresTraceStore)
        assert isinstance(get_user_store(), pg.PostgresUserStore)
        assert isinstance(get_suitability_store(), pg.PostgresSuitabilityStore)
        assert isinstance(get_dossier_store(), pg.PostgresUserDossierStore)
    finally:
        set_user_store_override(None)
        set_suitability_store_override(None)
        set_dossier_store_override(None)


def test_jsonb_parameter_never_carries_nan_or_infinity():
    obj = pg._jsonb({"a": float("nan"), "b": [math.inf, 1.5], "c": "é ≤"}).obj
    assert obj == {"a": None, "b": [None, 1.5], "c": "é ≤"}


def test_schema_is_private_and_row_level_security_is_on_every_table():
    assert pg.SCHEMA != "public"  # the public schema is what Supabase exposes over REST
    for table in ("runs", "users", "suitability", "dossiers"):
        assert f"alter table {pg.SCHEMA}.{table} enable row level security" in pg.DDL


def test_keep_alive_without_a_database_is_a_no_op(monkeypatch):
    monkeypatch.delenv("AF_DATABASE_URL", raising=False)
    assert pg.keep_alive() is False


@pytest.mark.live
def test_live_round_trip_of_the_four_stores():
    if not os.getenv("AF_DATABASE_URL"):
        pytest.skip("AF_DATABASE_URL not set")
    rid, uid = "pytest_" + uuid.uuid4().hex[:8], "pytest_" + uuid.uuid4().hex[:8]
    try:
        runs = pg.PostgresTraceStore()
        runs.save_run(rid, {"persona": "robert", "owner": "u:" + uid, "request_text": "é ≤", "trace": [],
                            "verification": {"passed": True, "errors": []}, "x": float("nan")})
        got = runs.get_run(rid)
        assert got["request_text"] == "é ≤" and got["final_state"]["x"] is None and "owner" not in got
        assert [r["run_id"] for r in runs.list_runs(owner="u:" + uid)] == [rid]
        assert not [r for r in runs.list_runs(owner="u:someone-else") if not r["is_golden"]]

        users = pg.PostgresUserStore()
        users.save_user_profile(uid, {"horizon_years": 10}, username=uid)
        assert users.save_user_profile(uid, {"horizon_years": 12}, username=uid)["profile_version"] == 2
        assert users.get_user_profile(uid)["profile"]["horizon_years"] == 12

        records = pg.PostgresSuitabilityStore()
        records.save_record(rid, {"reviewer_id": "advisor", "chosen_scenario": "capped", "rationale": "r",
                                  "scenarios": [], "kyc_snapshot": {}})
        with pytest.raises(RecordExistsError):
            records.save_record(rid, {"reviewer_id": "other"})
        assert records.get_pdf(rid).startswith(b"%PDF")

        dossiers = pg.PostgresUserDossierStore()
        dossiers.write_dossier(uid, "# Dossier é")
        assert dossiers.read_dossier(uid) == "# Dossier é" and dossiers.read_dossier("nobody-" + uid) is None
    finally:
        with pg.get_pool().connection() as conn:
            conn.execute(f"delete from {pg.SCHEMA}.runs where run_id = %s", (rid,))
            conn.execute(f"delete from {pg.SCHEMA}.suitability where run_id = %s", (rid,))
            conn.execute(f"delete from {pg.SCHEMA}.users where user_id = %s", (uid,))
            conn.execute(f"delete from {pg.SCHEMA}.dossiers where username = %s", (uid,))
        pg.close_pool()
