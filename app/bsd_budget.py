"""Request budget for the BSD sports data API (https://sports.bzzoiro.com).

Free football access allows 7,500 requests per account per day (counted from 00:00 UTC) and, separately,
a per-address burst limit of about 25 requests a second. The budget (a) counts every request in a ledger
table so a restart does not forget what was spent, (b) stops at a cap below the daily quota, (c) spaces
requests (default 300 a minute, far under the burst limit), (d) trusts BSD's own `RateLimit` response
header when it reports fewer requests left than we counted, and (e) stops completely if the service says
the account is suspended. It never retries a request on its own.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import deque
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("bsd_budget")


class BudgetExceeded(Exception):
    """Raised instead of making a request the budget does not allow."""


class DbStore:
    """Ledger in Postgres (app.db), used in production."""

    async def count_since(self, since: datetime) -> int:
        from app import db

        return int(await db.fetchval("select count(*) from bsd_request_log where requested_at >= $1", since) or 0)

    async def log(self, endpoint, params, http_status, errors, remaining) -> None:
        from app import db

        await db.execute(
            "insert into bsd_request_log (endpoint, params, http_status, errors, remaining_day) values ($1,$2,$3,$4,$5)",
            endpoint, params, http_status, errors, remaining,
        )

    async def count_endpoint_since(self, like: str, since: datetime) -> int:
        from app import db

        return int(await db.fetchval("select count(*) from bsd_request_log where endpoint like $1 and requested_at >= $2", like, since) or 0)

    async def prune(self, older_than: datetime) -> None:
        from app import db

        await db.execute("delete from bsd_request_log where requested_at < $1", older_than)


_FIELD = re.compile(r'(?:^|;)\s*([a-z]+)=(\d+)')


def quota_from_headers(headers) -> tuple[int | None, int | None]:
    """(remaining today, daily quota) from `RateLimit: "football";r=7213;t=52800` and
    `RateLimit-Policy: "football";q=7500;w=86400`. Paid accounts get neither header (no quota)."""
    lower = {k.lower(): v for k, v in headers.items()}

    def field(header, name):
        m = {k: int(v) for k, v in _FIELD.findall(lower.get(header, ""))}
        return m.get(name)

    return field("ratelimit", "r"), field("ratelimit-policy", "q")


class RequestBudget:
    def __init__(self, daily_cap: int, minute_cap: int, plan_limit: int = 7500, store=None, now_fn=None, sleep_fn=None):
        self.daily_cap = daily_cap
        self.minute_cap = minute_cap
        self.plan_limit = plan_limit
        self.store = store if store is not None else DbStore()
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._sleep = sleep_fn or asyncio.sleep
        self._day = None
        self.used_today = 0
        self.api_remaining: int | None = None
        self._recent: deque[datetime] = deque()
        self._blocked_until: datetime | None = None
        self._exhausted_day = None
        self.suspended: str | None = None
        self._lock: asyncio.Lock | None = None

    # ------------------------------------------------------------ state
    def _roll(self, now: datetime) -> None:
        if self._day != now.date():
            self._day = now.date()
            self.used_today = 0
            self.api_remaining = None
            self._exhausted_day = None

    def _reserve(self) -> int:
        return max(0, self.plan_limit - self.daily_cap)

    def remaining(self, now: datetime | None = None) -> int:
        now = now or self._now()
        self._roll(now)
        if self.suspended or self._exhausted_day == self._day:
            return 0
        left = self.daily_cap - self.used_today
        if self.api_remaining is not None:
            left = min(left, self.api_remaining - self._reserve())
        return max(0, left)

    def minute_wait(self, now: datetime) -> float:
        while self._recent and (now - self._recent[0]).total_seconds() >= 60:
            self._recent.popleft()
        wait = 0.0
        if len(self._recent) >= self.minute_cap:
            wait = 60 - (now - self._recent[0]).total_seconds()
        if self._blocked_until and now < self._blocked_until:
            wait = max(wait, (self._blocked_until - now).total_seconds())
        return max(0.0, wait)

    def snapshot(self) -> dict:
        now = self._now()
        rem = self.remaining(now)
        tomorrow = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
        return {
            "used_today": self.used_today, "daily_cap": self.daily_cap, "plan_limit": self.plan_limit,
            "api_remaining": self.api_remaining, "remaining": rem, "minute_cap": self.minute_cap,
            "paused": rem <= 0, "resets_at": tomorrow.isoformat(),
            "suspended": bool(self.suspended), "suspended_message": self.suspended,
        }

    # ------------------------------------------------------------ lifecycle
    async def load_today(self) -> None:
        now = self._now()
        self._roll(now)
        midnight = datetime.combine(now.date(), datetime.min.time(), tzinfo=timezone.utc)
        self.used_today = await self.store.count_since(midnight)
        try:
            await self.store.prune(now - timedelta(days=45))
        except Exception:
            logger.exception("could not prune the request ledger")

    async def acquire(self) -> None:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            while True:
                now = self._now()
                if self.suspended:
                    raise BudgetExceeded(f"BSD says the account is suspended ({self.suspended}); no requests are sent until you resume")
                if self.remaining(now) <= 0:
                    raise BudgetExceeded(f"BSD daily budget used up ({self.used_today}/{self.daily_cap}); resets at 00:00 UTC")
                wait = self.minute_wait(now)
                if wait > 0:
                    await self._sleep(wait + 0.05)
                    continue
                self._recent.append(now)
                self.used_today += 1
                return

    async def record(self, endpoint: str, params, http_status, errors, remaining) -> None:
        self._roll(self._now())
        if remaining is not None:
            self.api_remaining = remaining
        try:
            await self.store.log(endpoint, json.dumps(params, sort_keys=True, default=str) if params else None, http_status, errors, remaining)
        except Exception:
            logger.exception("could not write the request ledger")

    def note_error(self, http_status: int | None, body_text: str, retry_after: float | None = None) -> None:
        """React to the service refusing a request: daily quota gone (429 taster_exhausted), burst limit
        (429 rate_limited), or a suspension."""
        text = (body_text or "").lower()
        now = self._now()
        if "suspend" in text:
            self.suspended = (body_text or "")[:200]
        elif http_status == 429 and "taster_exhausted" in text:
            self._roll(now)
            self._exhausted_day = self._day
        elif http_status == 429:
            self._blocked_until = now + timedelta(seconds=max(1.0, retry_after or 1.0))

    def resume(self) -> None:
        self.suspended = None
