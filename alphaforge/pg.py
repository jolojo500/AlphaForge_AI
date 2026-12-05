"""Postgres backend for the free-tier deployment (Supabase): pool, schema and the four stores.

Selected with AF_TRACE_BACKEND / AF_USERS_BACKEND / AF_SUITABILITY_BACKEND / AF_DOSSIER_BACKEND
= postgres and AF_CHECKPOINTER=postgres. The connection string comes from AF_DATABASE_URL
(use the Supabase *pooler* string: the direct host is IPv6-only).

Security: every table lives in the `alphaforge` schema, which Supabase's public REST API does
not expose, and row level security is enabled with no policy, so only the database owner (this
service) can read or write. Nothing here is reachable with the publishable key.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import threading
import time
from typing import Any

from alphaforge.state import GraphState
from alphaforge.suitability import RecordExistsError, SuitabilityStore
from alphaforge.trace_store import (
    TraceStore,
    _golden_first,
    _prepare_item,
    get_golden_run,
    load_golden_runs,
)
from alphaforge.user_dossier import UserDossierStore, sanitize_username
from alphaforge.users import UserStore, _versioned_item

logger = logging.getLogger(__name__)

SCHEMA = "alphaforge"
KEEP_ALIVE_EVERY_S = 6 * 3600

DDL = f"""
create schema if not exists {SCHEMA};
create table if not exists {SCHEMA}.runs (
    run_id text primary key,
    owner text,
    persona text,
    as_of_date text,
    request_text text,
    created_at timestamptz not null default now(),
    status text,
    verification_passed boolean,
    record jsonb not null
);
create index if not exists runs_owner_created on {SCHEMA}.runs (owner, created_at desc);
create table if not exists {SCHEMA}.users (
    user_id text primary key,
    data jsonb not null,
    updated_at timestamptz not null default now()
);
create table if not exists {SCHEMA}.suitability (
    run_id text primary key,
    record jsonb not null,
    created_at timestamptz not null default now()
);
create table if not exists {SCHEMA}.dossiers (
    username text primary key,
    content text not null,
    updated_at timestamptz not null default now()
);
alter table {SCHEMA}.runs enable row level security;
alter table {SCHEMA}.users enable row level security;
alter table {SCHEMA}.suitability enable row level security;
alter table {SCHEMA}.dossiers enable row level security;
"""

_pool: Any = None
_extra_pools: list[Any] = []
_pool_lock = threading.Lock()
_schema_ready = False
_last_keep_alive = 0.0


def database_url() -> str | None:
    return os.getenv("AF_DATABASE_URL") or None


def _configure(conn: Any) -> None:
    conn.execute(f"set search_path to {SCHEMA}, public")


def get_pool() -> Any:
    """One small shared pool (the free Supabase pooler allows few connections)."""
    global _pool
    if _pool is not None:
        return _pool
    with _pool_lock:
        if _pool is None:
            url = database_url()
            if not url:
                raise RuntimeError("AF_DATABASE_URL is not set")
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool

            pool = ConnectionPool(
                url,
                min_size=0,
                max_size=int(os.getenv("AF_DB_POOL_MAX", "4")),
                open=False,
                # prepared statements off: safe behind any pooler mode
                kwargs={"autocommit": True, "prepare_threshold": None, "row_factory": dict_row},
                configure=None,
                check=ConnectionPool.check_connection,
            )
            pool.open(wait=False)
            _pool = pool
    return _pool


def close_pool() -> None:
    global _pool, _schema_ready
    with _pool_lock:
        if _pool is not None:
            _pool.close()
        for extra in _extra_pools:
            extra.close()
        _extra_pools.clear()
        _pool = None
        _schema_ready = False


def ensure_schema() -> None:
    """Create the schema and tables once per process (idempotent)."""
    global _schema_ready
    if _schema_ready:
        return
    with get_pool().connection() as conn:
        conn.execute(DDL)
    _schema_ready = True


def keep_alive() -> bool:
    """A cheap query at most every few hours: free Supabase projects pause after a week
    without database activity. Called from /health, which the uptime monitor pings."""
    global _last_keep_alive
    if not database_url() or time.time() - _last_keep_alive < KEEP_ALIVE_EVERY_S:
        return False
    try:
        with get_pool().connection() as conn:
            conn.execute("select 1")
        _last_keep_alive = time.time()
        return True
    except Exception:  # noqa: BLE001
        logger.warning("database keep-alive failed", exc_info=True)
        return False


def _jsonb(obj: Any) -> Any:
    """A JSONB parameter. NaN and Infinity are not valid JSON for Postgres: stored as null."""
    from psycopg.types.json import Jsonb

    clean = json.loads(json.dumps(obj, ensure_ascii=False, default=str), parse_constant=lambda _c: None)
    return Jsonb(clean)


# --------------------------------------------------------------------------------- runs


class PostgresTraceStore(TraceStore):
    """Finished runs: one row each, the full record (trace, cost, final state) in JSONB."""

    def save_run(
        self,
        run_id: str,
        state: GraphState | dict[str, Any],
        trace: list[dict[str, Any]] | None = None,
        verification: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        item = _prepare_item(run_id, state, trace, verification)
        ensure_schema()
        with get_pool().connection() as conn:
            conn.execute(
                f"""
                insert into {SCHEMA}.runs
                    (run_id, owner, persona, as_of_date, request_text, created_at, status, verification_passed, record)
                values (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                on conflict (run_id) do update set
                    owner = excluded.owner, persona = excluded.persona, as_of_date = excluded.as_of_date,
                    request_text = excluded.request_text, status = excluded.status,
                    verification_passed = excluded.verification_passed, record = excluded.record
                """,
                (
                    item["run_id"], item.get("owner"), item["persona"], item["as_of_date"], item["request_text"],
                    item["created_at"], item["status"], bool((item.get("verification") or {}).get("passed", False)),
                    _jsonb(item),
                ),
            )
        return item

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        try:
            ensure_schema()
            with get_pool().connection() as conn:
                row = conn.execute(f"select record from {SCHEMA}.runs where run_id = %s", (run_id,)).fetchone()
        except Exception:  # noqa: BLE001
            logger.exception("Failed to read run %s from Postgres", run_id)
            row = None
        if not row:
            return get_golden_run(run_id)
        rec = dict(row["record"])
        rec.pop("owner", None)
        if rec.get("cost") is None:
            from alphaforge.tracing import calculate_run_cost

            rec["cost"] = calculate_run_cost(rec.get("trace"))
        return rec

    def list_runs(
        self,
        limit: int = 50,
        persona: str | None = None,
        include_golden: bool = False,
        owner: str | None = None,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        try:
            ensure_schema()
            where, params = [], []
            if persona:
                where.append("persona = %s")
                params.append(persona)
            if owner:
                where.append("owner = %s")  # never other people's requests (#111)
                params.append(owner)
            sql = f"""select run_id, persona, as_of_date, request_text, created_at, status, verification_passed
                      from {SCHEMA}.runs {"where " + " and ".join(where) if where else ""}
                      order by created_at desc limit %s"""
            with get_pool().connection() as conn:
                rows = conn.execute(sql, (*params, limit)).fetchall()
            for r in rows:
                seen.add(r["run_id"])
                created = r["created_at"]
                items.append({
                    "run_id": r["run_id"],
                    "persona": r["persona"] or "",
                    "as_of_date": r["as_of_date"] or "",
                    "request_text": r["request_text"] or "",
                    "created_at": created.isoformat() if isinstance(created, dt.datetime) else str(created or ""),
                    "status": r["status"] or "completed",
                    "verification_passed": bool(r["verification_passed"]),
                    "is_golden": r["run_id"].startswith("golden_"),
                })
        except Exception:  # noqa: BLE001
            logger.exception("Failed to list runs from Postgres")
        if include_golden:
            for golden in load_golden_runs():
                rid, p = golden.get("run_id"), golden.get("persona", "")
                if (persona and p != persona) or not rid or rid in seen:
                    continue
                seen.add(rid)
                v = golden.get("verification") or {}
                items.append({
                    "run_id": rid,
                    "persona": p,
                    "as_of_date": golden.get("as_of_date", ""),
                    "request_text": golden.get("request_text", ""),
                    "created_at": golden.get("created_at", ""),
                    "status": golden.get("status", "completed"),
                    "verification_passed": v.get("passed", False) if isinstance(v, dict) else bool(v),
                    "is_golden": True,
                })
        return _golden_first(items, limit)


# -------------------------------------------------------------------------------- users


class PostgresUserStore(UserStore):
    """Versioned profiles (#170): one row per user id, the record in JSONB."""

    def get_user_profile(self, user_id: str) -> dict[str, Any] | None:
        try:
            ensure_schema()
            with get_pool().connection() as conn:
                row = conn.execute(f"select data from {SCHEMA}.users where user_id = %s", (user_id,)).fetchone()
            if row:
                return dict(row["data"])
        except Exception:  # noqa: BLE001
            logger.exception("Failed to get user %s from Postgres", user_id)
        from alphaforge.personas import PERSONAS

        if user_id in PERSONAS:  # demo accounts start from their persona
            return {
                "user_id": user_id,
                "username": user_id,
                "email": f"{user_id}@alphaforge.demo",
                "profile": dict(PERSONAS[user_id]),
                "account_type": None,
                "current_holdings": None,
                "is_advisor": False,
                "updated_at": dt.datetime.now(dt.UTC).isoformat(),
            }
        return None

    def save_user_profile(
        self,
        user_id: str,
        profile: dict[str, Any],
        current_holdings: Any = None,
        account_type: str | None = None,
        username: str | None = None,
        email: str | None = None,
        is_advisor: bool = False,
    ) -> dict[str, Any]:
        existing = self.get_user_profile(user_id) or {}
        item = _versioned_item(
            existing, user_id=user_id, profile=profile, current_holdings=current_holdings,
            account_type=account_type, username=username, email=email, is_advisor=is_advisor,
        )
        ensure_schema()
        keys = {user_id} | ({username} if username else set())
        with get_pool().connection() as conn:
            for key in keys:
                conn.execute(
                    f"""insert into {SCHEMA}.users (user_id, data, updated_at) values (%s, %s, now())
                        on conflict (user_id) do update set data = excluded.data, updated_at = now()""",
                    (key, _jsonb(dict(item, user_id=key))),
                )
        return item


# -------------------------------------------------------------------------- suitability


class PostgresSuitabilityStore(SuitabilityStore):
    """Write-once suitability records. The PDF is rebuilt from the record on demand, so no
    file storage is needed (the generator is deterministic)."""

    def save_record(self, run_id: str, record: dict[str, Any]) -> dict[str, Any]:
        record_to_save = dict(record, run_id=run_id)
        ensure_schema()
        with get_pool().connection() as conn:
            cur = conn.execute(
                f"""insert into {SCHEMA}.suitability (run_id, record) values (%s, %s)
                    on conflict (run_id) do nothing""",
                (run_id, _jsonb(record_to_save)),
            )
            if cur.rowcount == 0:
                raise RecordExistsError(run_id)  # a reviewed run's record can never be replaced
        return record_to_save

    def get_record(self, run_id: str) -> dict[str, Any] | None:
        try:
            ensure_schema()
            with get_pool().connection() as conn:
                row = conn.execute(f"select record from {SCHEMA}.suitability where run_id = %s", (run_id,)).fetchone()
            return dict(row["record"]) if row else None
        except Exception:  # noqa: BLE001
            logger.exception("Failed to get suitability record for %s from Postgres", run_id)
            return None

    def get_pdf(self, run_id: str) -> bytes | None:
        from alphaforge.suitability_pdf import generate_suitability_pdf

        record = self.get_record(run_id)
        return generate_suitability_pdf(record) if record else None


# ----------------------------------------------------------------------------- dossiers


class PostgresUserDossierStore(UserDossierStore):
    """Per-user Markdown dossier (C-16)."""

    def dossier_exists(self, username: str) -> bool:
        return self.read_dossier(username) is not None

    def read_dossier(self, username: str) -> str | None:
        ensure_schema()
        with get_pool().connection() as conn:
            row = conn.execute(
                f"select content from {SCHEMA}.dossiers where username = %s", (sanitize_username(username),)
            ).fetchone()
        return row["content"] if row else None

    def write_dossier(self, username: str, content: str) -> None:
        ensure_schema()
        with get_pool().connection() as conn:
            conn.execute(
                f"""insert into {SCHEMA}.dossiers (username, content, updated_at) values (%s, %s, now())
                    on conflict (username) do update set content = excluded.content, updated_at = now()""",
                (sanitize_username(username), content),
            )


# -------------------------------------------------------------------------- checkpoints


def make_checkpointer(serde: Any = None) -> Any:
    """LangGraph's Postgres checkpointer on its own small pool (its tables go to the
    `alphaforge` schema through search_path, with row level security enabled)."""
    from langgraph.checkpoint.postgres import PostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    url = database_url()
    if not url:
        raise RuntimeError("AF_DATABASE_URL is not set")
    ensure_schema()
    pool = ConnectionPool(
        url,
        min_size=0,
        max_size=int(os.getenv("AF_DB_POOL_MAX", "4")),
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": None, "row_factory": dict_row},
        configure=_configure,
        check=ConnectionPool.check_connection,
    )
    pool.open(wait=False)
    _extra_pools.append(pool)
    saver = PostgresSaver(pool, serde=serde)
    saver.setup()
    with pool.connection() as conn:
        for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations"):
            conn.execute(f"alter table if exists {SCHEMA}.{table} enable row level security")
    return saver
