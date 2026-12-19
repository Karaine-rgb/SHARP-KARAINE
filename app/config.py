"""Environment configuration.

Everything here is a bootstrap default. Arcadia key and Telegram credentials
can be overridden at runtime via the Settings panel (see app/settings_store.py),
which persists them to the `app_settings` table so they survive redeploys
without needing to touch Railway env vars again.
"""
import os

from dotenv import load_dotenv

load_dotenv()


def _env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name, default)


class Settings:
    # Supabase Postgres connection string, e.g.
    # postgresql://user:pass@host:5432/postgres
    database_url: str = _env("DATABASE_URL", "")

    # Guest key used by Pinnacle's own frontend. Guest tokens are known to
    # rotate/expire without notice - if requests start 401ing, grab a fresh
    # one from the network tab on pinnacle.com and set ARCADIA_API_KEY.
    arcadia_api_key: str = _env(
        "ARCADIA_API_KEY", "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R"
    )
    arcadia_base_url: str = _env(
        "ARCADIA_BASE_URL", "https://guest.api.arcadia.pinnacle.com/0.1"
    )

    telegram_bot_token: str = _env("TELEGRAM_BOT_TOKEN", "")
    telegram_chat_id: str = _env("TELEGRAM_CHAT_ID", "")

    # Polling tuning (seconds unless noted).
    poll_base_interval: float = float(_env("POLL_BASE_INTERVAL", "30"))
    poll_backoff_step: float = float(_env("POLL_BACKOFF_STEP", "15"))
    poll_max_interval: float = float(_env("POLL_MAX_INTERVAL", "120"))
    poll_jitter_min: float = float(_env("POLL_JITTER_MIN", "1.0"))
    poll_jitter_max: float = float(_env("POLL_JITTER_MAX", "3.5"))

    # Supabase free tier: the project goes read-only above 500 MB, which stops
    # all new data. Decimal MB (the smaller reading of "500 MB") on purpose -
    # the guard errs on the side of stopping early. Thresholds are percent of
    # the limit: warn / critical are display levels, pause stops the poller
    # writing new snapshots until space is freed.
    db_limit_mb: float = float(_env("DB_LIMIT_MB", "500"))
    db_warn_pct: float = float(_env("DB_WARN_PCT", "80"))
    db_critical_pct: float = float(_env("DB_CRITICAL_PCT", "90"))
    db_pause_pct: float = float(_env("DB_PAUSE_PCT", "95"))

    # API-Football (https://www.api-football.com). One key only: their terms forbid
    # several accounts to raise the free-plan limit, so there is deliberately no
    # key pool. The free plan allows 100 requests/day and 10/minute; the caps below
    # keep a reserve so a stray call can never push the account over (going over
    # suspends it for the rest of the day).
    af_api_key: str = _env("API_FOOTBALL_KEY", "")
    af_base_url: str = _env("API_FOOTBALL_BASE_URL", "https://v3.football.api-sports.io")
    af_plan_limit: int = int(_env("AF_PLAN_LIMIT", "100"))
    af_daily_cap: int = int(_env("AF_DAILY_CAP", "90"))
    af_minute_cap: int = int(_env("AF_MINUTE_CAP", "8"))
    # Verified against the live API on the free plan: fixtures can only be looked up BY DATE from
    # yesterday to tomorrow (UTC), and the `ids` parameter is not available (a fixture is fetched one
    # `id` at a time, which works for any date). On a paid plan set AF_USE_IDS=true and a larger window.
    af_use_ids: bool = _env("AF_USE_IDS", "").lower() in ("1", "true", "yes")
    af_date_window_days: int = int(_env("AF_DATE_WINDOW_DAYS", "1"))
    # Odds from other bookmakers (the "Match Winner" 1X2 bet). One request per match per refresh. The job
    # spreads at most AF_ODDS_DAILY_BUDGET requests a day over the monitored matches, nearest kickoff first,
    # and always leaves 15 requests of the day's cap for linking and scores. The API itself only refreshes
    # its odds every 3 hours.
    af_auto_odds: bool = _env("AF_AUTO_ODDS", "true").lower() in ("1", "true", "yes")
    af_odds_daily_budget: int = int(_env("AF_ODDS_DAILY_BUDGET", "45"))
    af_odds_job_interval_min: float = float(_env("AF_ODDS_JOB_INTERVAL_MIN", "20"))
    af_mock: bool = _env("AF_MOCK", "").lower() in ("1", "true", "yes")
    af_auto_results: bool = _env("AF_AUTO_RESULTS", "true").lower() in ("1", "true", "yes")
    af_results_interval_min: float = float(_env("AF_RESULTS_INTERVAL_MIN", "60"))

    port: int = int(_env("PORT", "8000"))


settings = Settings()
