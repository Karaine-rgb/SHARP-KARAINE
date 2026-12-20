"""Thin asyncpg pool wrapper.

Plain asyncpg rather than an ORM: the workload here is mostly
insert-heavy time-series writes plus a handful of hand-shaped read
queries, and JSONB columns are easier to work with via raw SQL than
through an ORM layer.
"""
import json
from typing import Any, Iterable

import asyncpg

from app.config import settings

_pool: asyncpg.Pool | None = None


async def init_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        if not settings.database_url:
            raise RuntimeError(
                "DATABASE_URL is not set - point it at your Supabase Postgres "
                "connection string before starting the app."
            )
        _pool = await asyncpg.create_pool(
            settings.database_url,
            min_size=1,
            max_size=10,
            # Supabase's pooled connection strings already negotiate SSL;
            # if you're connecting directly to the DB host instead of the
            # pooler, add ?sslmode=require to DATABASE_URL.
        )
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("DB pool not initialized - call init_pool() first")
    return _pool


async def fetch(query: str, *args: Any) -> list[asyncpg.Record]:
    async with get_pool().acquire() as conn:
        return await conn.fetch(query, *args)


async def fetchrow(query: str, *args: Any) -> asyncpg.Record | None:
    async with get_pool().acquire() as conn:
        return await conn.fetchrow(query, *args)


async def fetchval(query: str, *args: Any) -> Any:
    async with get_pool().acquire() as conn:
        return await conn.fetchval(query, *args)


async def execute(query: str, *args: Any) -> str:
    async with get_pool().acquire() as conn:
        return await conn.execute(query, *args)


async def executemany(query: str, args_list: Iterable[Iterable[Any]]) -> None:
    async with get_pool().acquire() as conn:
        await conn.executemany(query, args_list)


def to_jsonb(obj: Any) -> str:
    """asyncpg needs jsonb params passed as text; Postgres casts on insert."""
    return json.dumps(obj)


def from_jsonb(value: Any) -> Any:
    """asyncpg returns jsonb columns as raw JSON text (no codec is
    registered on this pool), so anything read back that went through
    to_jsonb()/`::jsonb` needs this on the way out.
    """
    if value is None or not isinstance(value, str):
        return value
    return json.loads(value)


# Which rounds have been downloaded as CSV (and how many snapshots that file
# held), so deleting a round that was never downloaded needs an explicit
# extra confirmation. Created on startup so no manual migration is needed.
ROUND_DOWNLOADS_DDL = """
create table if not exists round_downloads (
    round_label    text primary key,
    downloaded_at  timestamptz not null default now(),
    snapshot_count bigint not null default 0,
    download_count integer not null default 1
)
"""


# BSD sports data integration: a ledger of every request (so the daily budget survives restarts), the link
# between a Pinnacle match and a BSD event, players who are out (with when each absence was first seen),
# the latest lineups, and consensus-odds snapshots. Created on startup. matchups.score_source records where
# a stored score came from. (Tables from an earlier, abandoned integration may still exist; they are unused.)
BSD_DDL = [
    """
    create table if not exists bsd_request_log (
        id            bigserial primary key,
        requested_at  timestamptz not null default now(),
        endpoint      text not null,
        params        text,
        http_status   integer,
        errors        text,
        remaining_day integer
    )
    """,
    "create index if not exists idx_bsd_request_log_time on bsd_request_log (requested_at)",
    """
    create table if not exists bsd_event_links (
        matchup_id        bigint primary key references matchups(id) on delete cascade,
        event_id          bigint not null,
        home_team_id      integer,
        away_team_id      integer,
        bsd_home          text,
        bsd_away          text,
        bsd_kickoff       timestamptz,
        match_score       real,
        source            text not null default 'auto',
        linked_at         timestamptz not null default now(),
        status            text,
        status_checked_at timestamptz,
        news_checked_at   timestamptz,
        odds_checked_at   timestamptz,
        odds_next_at      timestamptz
    )
    """,
    "alter table matchups add column if not exists score_source text",
    """
    create table if not exists bsd_absences (
        id              bigserial primary key,
        matchup_id      bigint not null references matchups(id) on delete cascade,
        side            text not null,
        player_id       integer not null,
        name            text not null,
        position        text,
        availability    text not null,
        injury_type     text,
        expected_return date,
        first_seen      timestamptz not null default now(),
        last_seen       timestamptz not null default now(),
        gone_at         timestamptz,
        unique (matchup_id, player_id)
    )
    """,
    """
    create table if not exists bsd_lineups (
        matchup_id  bigint primary key references matchups(id) on delete cascade,
        fetched_at  timestamptz not null default now(),
        status      text not null,
        updated_at  timestamptz,
        data        text not null
    )
    """,
    """
    create table if not exists bsd_odds_snapshots (
        id              bigserial primary key,
        matchup_id      bigint not null references matchups(id) on delete cascade,
        event_id        bigint not null,
        captured_at     timestamptz not null default now(),
        last_change_at  timestamptz,
        last_update_at  timestamptz,
        next_update_at  timestamptz,
        home_odd        double precision not null,
        draw_odd        double precision not null,
        away_odd        double precision not null,
        over25_odd      double precision,
        under25_odd     double precision,
        fair_home       double precision not null,
        fair_draw       double precision not null,
        fair_away       double precision not null,
        margin_pct      double precision not null
    )
    """,
    "create index if not exists idx_bsd_odds_match on bsd_odds_snapshots (matchup_id, captured_at)",
    "alter table bsd_event_links add column if not exists news_first_checked_at timestamptz",
    "alter table bsd_event_links add column if not exists forecast_checked_at timestamptz",
    "alter table bsd_event_links add column if not exists schedule_checked_at timestamptz",
    "alter table bsd_event_links add column if not exists context_checked_at timestamptz",
    """
    create table if not exists bsd_forecasts (
        id          bigserial primary key,
        matchup_id  bigint not null references matchups(id) on delete cascade,
        event_id    bigint not null,
        source      text not null,
        captured_at timestamptz not null default now(),
        p_home      double precision not null,
        p_draw      double precision not null,
        p_away      double precision not null,
        xg_home     double precision,
        xg_away     double precision,
        over25      double precision,
        btts        double precision,
        detail      jsonb
    )
    """,
    "create index if not exists idx_bsd_forecasts_match on bsd_forecasts (matchup_id, source, captured_at)",
    """
    create table if not exists bsd_alerts (
        id          bigserial primary key,
        matchup_id  bigint not null references matchups(id) on delete cascade,
        kind        text not null,
        old_value   text not null default '',
        new_value   text not null default '',
        text        text not null,
        created_at  timestamptz not null default now(),
        unique (matchup_id, kind, old_value, new_value)
    )
    """,
    """
    create table if not exists bsd_context (
        matchup_id  bigint primary key references matchups(id) on delete cascade,
        fetched_at  timestamptz not null default now(),
        h2h         jsonb,
        form_home   jsonb,
        form_away   jsonb
    )
    """,
    """
    create table if not exists ai_usage_log (
        id       bigserial primary key,
        provider text not null,
        used_at  timestamptz not null default now(),
        units    integer not null default 1,
        ok       boolean not null default true,
        note     text
    )
    """,
    "alter table bsd_context add column if not exists situation jsonb",
    "alter table bsd_context add column if not exists research jsonb",
    """
    create table if not exists bsd_incidents (
        event_id   bigint primary key,
        fetched_at timestamptz not null default now(),
        data       jsonb not null
    )
    """,
    "alter table ai_briefs add column if not exists notes text",
    "create index if not exists idx_ai_usage on ai_usage_log (provider, used_at)",
    """
    create table if not exists ai_briefs (
        id         bigserial primary key,
        matchup_id bigint not null references matchups(id) on delete cascade,
        created_at timestamptz not null default now(),
        model      text,
        answer     text not null,
        sources    jsonb,
        queries    jsonb,
        usage      jsonb
    )
    """,
    "create index if not exists idx_ai_briefs_match on ai_briefs (matchup_id, created_at)",
    # one saved answer per match: drop older ones left from before this rule (idempotent)
    "delete from ai_briefs a using ai_briefs b where a.matchup_id = b.matchup_id and a.id < b.id",
]


async def ensure_schema() -> None:
    await execute(ROUND_DOWNLOADS_DDL)
    for ddl in BSD_DDL:
        await execute(ddl)
