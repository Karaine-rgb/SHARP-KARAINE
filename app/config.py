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
    # One password for the whole tool (app/auth.py). Empty = no sign-in, as before.
    app_password: str = _env("APP_PASSWORD", "")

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

    # BSD sports data (https://sports.bzzoiro.com): scores, team news (injuries), lineups and consensus odds.
    # Free football access: 7,500 requests a day per account (reset 00:00 UTC) and a per-address burst limit.
    # One account, one token (their terms forbid sharing a token or using several accounts to get around limits).
    # Per-bookmaker odds are a paid add-on and are not used.
    bsd_token: str = _env("BSD_API_TOKEN", "")
    bsd_base_url: str = _env("BSD_BASE_URL", "https://sports.bzzoiro.com/api/v2")
    bsd_plan_limit: int = int(_env("BSD_PLAN_LIMIT", "7500"))
    bsd_daily_cap: int = int(_env("BSD_DAILY_CAP", "5000"))
    bsd_minute_cap: int = int(_env("BSD_MINUTE_CAP", "300"))
    bsd_mock: bool = _env("BSD_MOCK", "").lower() in ("1", "true", "yes")
    bsd_auto_results: bool = _env("BSD_AUTO_RESULTS", "true").lower() in ("1", "true", "yes")
    bsd_auto_news: bool = _env("BSD_AUTO_NEWS", "true").lower() in ("1", "true", "yes")
    bsd_auto_odds: bool = _env("BSD_AUTO_ODDS", "true").lower() in ("1", "true", "yes")
    bsd_job_interval_min: float = float(_env("BSD_JOB_INTERVAL_MIN", "20"))

    # "Ask AI" on a match: free web search (Tavily) + a free-tier model (Groq). Both are optional; the copy-prompt
    # button needs neither. Caps sit under the free allowances (Tavily 1,000 credits a month; Groq's published
    # free limits for the default model are 100 requests a day, 10 a minute, 8K tokens a minute).
    tavily_api_key: str = _env("TAVILY_API_KEY", "")
    tavily_base_url: str = _env("TAVILY_BASE_URL", "https://api.tavily.com")
    tavily_monthly_cap: int = int(_env("TAVILY_MONTHLY_CAP", "900"))
    groq_api_key: str = _env("GROQ_API_KEY", "")
    groq_base_url: str = _env("GROQ_BASE_URL", "https://api.groq.com/openai/v1")
    groq_model: str = _env("GROQ_MODEL", "openai/gpt-oss-120b")
    groq_daily_cap: int = int(_env("GROQ_DAILY_CAP", "80"))
    groq_reasoning: str = _env("GROQ_REASONING", "low")         # low | medium | high for the verdict; medium used up its length limit on reasoning in live runs and had to be written twice
    ai_max_prompt_chars: int = int(_env("AI_MAX_PROMPT_CHARS", "16000"))
    # Groq free limits for the default model: 8K tokens a minute, 200K a day. The pipeline paces itself under these.
    groq_tpm: int = int(_env("GROQ_TPM", "7600"))
    groq_daily_tokens: int = int(_env("GROQ_DAILY_TOKENS", "170000"))
    # Sites tried first (as one extra search, and to rank which pages are read in full). Not a filter: a search limited to
    # a list of sites returned few results in a live test and would miss most leagues. Comma-separated domains.
    ai_preferred_domains: str = _env("AI_PREFERRED_DOMAINS", "sportsmole.co.uk,bbc.co.uk,bbc.com,skysports.com,theguardian.com,premierleague.com,premierinjuries.com,"
                                     "transfermarkt.com,fotmob.com,whoscored.com,espn.com,goal.com,football.london,rotowire.com,sofascore.com,fbref.com,uefa.com")

    port: int = int(_env("PORT", "8000"))


settings = Settings()
