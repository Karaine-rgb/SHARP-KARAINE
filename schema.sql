-- Run once against the Supabase Postgres database before first startup.
-- Supabase SQL editor: paste and run. Idempotent (safe to re-run).

create table if not exists matchups (
    id                   bigserial primary key,
    pinnacle_matchup_id  bigint unique not null,
    league_id            bigint not null,
    league_name          text,
    home_team            text not null,
    away_team            text not null,
    start_time           timestamptz not null,
    is_monitored         boolean not null default false,
    mjp_round_label       text,
    added_at             timestamptz not null default now(),
    home_score           integer,   -- filled in manually after the match finishes, for
    away_score           integer    -- backtesting against real signals - null until then
);

-- Adds the two score columns above to a matchups table that already existed
-- before they were introduced - a plain create-table-if-not-exists above
-- would silently skip them on a database that already has the table.
alter table matchups add column if not exists home_score integer;
alter table matchups add column if not exists away_score integer;

create table if not exists market_snapshots (
    id               bigserial primary key,
    matchup_id       bigint not null references matchups(id) on delete cascade,
    market_key       text not null,       -- Pinnacle's own per-line id, e.g. "s;0;s;1.25" -
                                           -- the real unique identity for a specific line;
                                           -- (market_type, period, is_alternate) alone
                                           -- collides across simultaneous alternate lines.
    market_type      text not null,       -- moneyline | spread | total | team_total
    period           int not null,        -- 0 = full match, 1 = first half
    is_alternate     boolean not null,
    version          bigint,              -- nullable: not every market carries one live
    status           text,                -- open | suspended
    cutoff_at        timestamptz,
    captured_at      timestamptz not null default now(),
    raw_json         jsonb not null,
    home_price       double precision,    -- decimal odds
    draw_price       double precision,
    away_price       double precision,
    home_points      double precision,    -- AH/total line value
    limit_amount     double precision,    -- maxRiskStake at market level
    fair_home_prob   double precision,    -- post power-devig
    fair_draw_prob   double precision,
    fair_away_prob   double precision
);

create index if not exists idx_snapshots_matchup_market
    on market_snapshots (matchup_id, market_type, period, is_alternate, captured_at);

-- Fast "last known version per market line" lookup for change detection -
-- market_key is the real per-line identity (see column comment above).
create index if not exists idx_snapshots_matchup_key_version
    on market_snapshots (matchup_id, market_key, captured_at desc);

-- signals, match_scores and alerts_sent are no longer written (the tier/score
-- engine was removed; movement readings are computed on demand). The tables and
-- their old rows stay so existing data is untouched.
create table if not exists signals (
    id            bigserial primary key,
    matchup_id    bigint not null references matchups(id) on delete cascade,
    computed_at   timestamptz not null default now(),
    signal_type   text not null,   -- ah_line_shift | x2_displacement | velocity_shape | favorite_strength (limit_movement was removed)
    direction     text,            -- home | away | draw | null
    magnitude     double precision,
    detail_json   jsonb
);

create index if not exists idx_signals_matchup on signals (matchup_id, computed_at desc);

create table if not exists match_scores (
    matchup_id    bigint not null references matchups(id) on delete cascade,
    computed_at   timestamptz not null default now(),
    ah_score      double precision not null,
    x2_score      double precision not null,
    limit_bonus   double precision not null,   -- unused (limit movement removed); always written as 0
    convergence_bonus double precision not null default 0,
    total_score   double precision not null,
    tier          text not null,   -- strong_sharp | sharp | watch | no_signal | insufficient_data
    sharp_side    text,            -- home | draw | away | contested | null
    contested     boolean not null default false,
    primary key (matchup_id, computed_at)
);

create table if not exists alerts_sent (
    id            bigserial primary key,
    matchup_id    bigint not null references matchups(id) on delete cascade,
    tier          text not null,
    sent_at       timestamptz not null default now(),
    telegram_message_id bigint
);

create table if not exists app_settings (
    key    text primary key,
    value  text
);

create table if not exists saved_leagues (
    league_id    bigint primary key,
    league_name  text not null,
    added_at     timestamptz not null default now()
);

-- Seed with the one league already confirmed working during development.
-- Add more via the Discovery panel's "+ Add league" form - the Pinnacle
-- league id isn't visible anywhere in the UI, only in the network tab on
-- pinnacle.com (inspect a league's odds request URL).
insert into saved_leagues (league_id, league_name) values
    (1980, 'England - Premier League')
on conflict (league_id) do nothing;

-- Rounds that have been downloaded as CSV; the app also creates this on startup.
create table if not exists round_downloads (
    round_label    text primary key,
    downloaded_at  timestamptz not null default now(),
    snapshot_count bigint not null default 0,
    download_count integer not null default 1
);

-- One flat, download-ready table for backtesting: every raw market
-- snapshot ever collected, with the match it belongs to and the real
-- final score already attached to each row - no joining three separate
-- CSV exports by hand anymore. Shows up in Supabase's Table Editor next
-- to the real tables; "Export CSV" on it gives one complete file.
-- raw_json is left out on purpose (it's the large original API payload,
-- not needed for signal work - every field actually used is already its
-- own column below).
create or replace view match_snapshots_export as
select
    m.id              as matchup_id,
    m.pinnacle_matchup_id,
    m.home_team,
    m.away_team,
    m.league_name,
    m.mjp_round_label,
    m.start_time      as kickoff,
    m.home_score,
    m.away_score,
    ms.id             as snapshot_id,
    ms.market_key,
    ms.market_type,
    ms.period,
    ms.is_alternate,
    ms.version,
    ms.status,
    ms.cutoff_at,
    ms.captured_at,
    ms.home_price,
    ms.draw_price,
    ms.away_price,
    ms.home_points,
    ms.limit_amount,
    ms.fair_home_prob,
    ms.fair_draw_prob,
    ms.fair_away_prob
from market_snapshots ms
join matchups m on m.id = ms.matchup_id
order by m.id, ms.captured_at;

-- BSD sports data integration (also created automatically at startup).
create table if not exists bsd_request_log (
    id            bigserial primary key,
    requested_at  timestamptz not null default now(),
    endpoint      text not null,
    params        text,
    http_status   integer,
    errors        text,
    remaining_day integer
);
create index if not exists idx_bsd_request_log_time on bsd_request_log (requested_at);

create table if not exists bsd_event_links (
    matchup_id        bigint primary key references matchups(id) on delete cascade,
    event_id          bigint not null,
    home_team_id      integer,
    away_team_id      integer,
    bsd_home          text,
    bsd_away          text,
    bsd_kickoff       timestamptz,
    match_score       real,
    source            text not null default 'auto',   -- auto | manual
    linked_at         timestamptz not null default now(),
    status            text,
    status_checked_at timestamptz,
    news_checked_at   timestamptz,
    odds_checked_at   timestamptz,
    odds_next_at      timestamptz
);

alter table matchups add column if not exists score_source text;   -- manual | api | null (null with a score = treated as manual)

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
);

create table if not exists bsd_lineups (
    matchup_id  bigint primary key references matchups(id) on delete cascade,
    fetched_at  timestamptz not null default now(),
    status      text not null,
    updated_at  timestamptz,
    data        text not null
);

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
);
create index if not exists idx_bsd_odds_match on bsd_odds_snapshots (matchup_id, captured_at);

alter table bsd_event_links add column if not exists news_first_checked_at timestamptz;
alter table bsd_event_links add column if not exists forecast_checked_at timestamptz;
alter table bsd_event_links add column if not exists schedule_checked_at timestamptz;
alter table bsd_event_links add column if not exists context_checked_at timestamptz;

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
);
create index if not exists idx_bsd_forecasts_match on bsd_forecasts (matchup_id, source, captured_at);

create table if not exists bsd_alerts (
    id          bigserial primary key,
    matchup_id  bigint not null references matchups(id) on delete cascade,
    kind        text not null,
    old_value   text not null default '',
    new_value   text not null default '',
    text        text not null,
    created_at  timestamptz not null default now(),
    unique (matchup_id, kind, old_value, new_value)
);

create table if not exists bsd_context (
    matchup_id  bigint primary key references matchups(id) on delete cascade,
    fetched_at  timestamptz not null default now(),
    h2h         jsonb,
    form_home   jsonb,
    form_away   jsonb
);

create table if not exists ai_usage_log (
    id       bigserial primary key,
    provider text not null,
    used_at  timestamptz not null default now(),
    units    integer not null default 1,
    ok       boolean not null default true,
    note     text
);
create index if not exists idx_ai_usage on ai_usage_log (provider, used_at);

create table if not exists ai_briefs (
    id         bigserial primary key,
    matchup_id bigint not null references matchups(id) on delete cascade,
    created_at timestamptz not null default now(),
    model      text,
    answer     text not null,
    sources    jsonb,
    queries    jsonb,
    usage      jsonb
);
create index if not exists idx_ai_briefs_match on ai_briefs (matchup_id, created_at);

alter table bsd_context add column if not exists situation jsonb;
alter table ai_briefs add column if not exists notes text;

alter table bsd_context add column if not exists research jsonb;

create table if not exists bsd_incidents (
    event_id   bigint primary key,
    fetched_at timestamptz not null default now(),
    data       jsonb not null
);
