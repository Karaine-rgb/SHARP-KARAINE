"""Request budget for API-Football (free plan: 100 requests/day, 10/minute).

Their terms: the daily quota resets at 00:00 UTC, unused requests are lost, and
reaching the limit suspends the account for the rest of the day; breaking the
per-minute limit is a breach that can get the account suspended. So this budget
(a) counts every request attempt, persisted in a ledger table so a restart does
not forget what was spent, (b) stops at a cap BELOW the plan limit, keeping a
reserve, (c) spaces requests under a per-minute cap, and (d) trusts the API's own
remaining-quota header when it is lower than our count (another tool may share
the key). It never retries a request on its own.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("af_budget")


class BudgetExceeded(Exception):
    """Raised instead of making a request the budget does not allow."""


class DbStore:
    """Ledger in Postgres (app.db), used in production."""

    async def count_since(self, since: datetime) -> int:
        from app import db

        return int(await db.fetchval("select count(*) from af_request_log where requested_at >= $1", since) or 0)

    async def log(self, endpoint, params, http_status, results, errors, remaining_day, limit_day) -> None:
        from app import db

        await db.execute(
            "insert into af_request_log (endpoint, params, http_status, results, errors, remaining_day, limit_day)"
            " values ($1,$2,$3,$4,$5,$6,$7)",
            endpoint, params, http_status, results, errors, remaining_day, limit_day,
        )

    async def prune(self, older_than: datetime) -> None:
        from app import db

        await db.execute("delete from af_request_log where requested_at < $1", older_than)


def quota_from_headers(headers) -> tuple[int | None, int | None]:
    """(remaining today, daily limit) from the response headers, if present."""
    lower = {k.lower(): v for k, v in headers.items()}

    def num(name):
        try:
            return int(lower[name])
        except (KeyError, ValueError, TypeError):
            return None

    return num("x-ratelimit-requests-remaining"), num("x-ratelimit-requests-limit")


class RequestBudget:
    def __init__(self, daily_cap: int, minute_cap: int, plan_limit: int = 100, store=None, now_fn=None, sleep_fn=None):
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
        self._blocked_until: datetime | None = None   # per-minute cool-off after an API rate-limit error
        self._exhausted_day = None                     # the API told us the daily quota is gone
        self.suspended: str | None = None              # the API told us the account is suspended: stop everything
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
        """Re-read today's spend from the ledger (call at startup)."""
        now = self._now()
        self._roll(now)
        midnight = datetime.combine(now.date(), datetime.min.time(), tzinfo=timezone.utc)
        self.used_today = await self.store.count_since(midnight)
        try:
            await self.store.prune(now - timedelta(days=45))
        except Exception:
            logger.exception("could not prune the request ledger")

    async def acquire(self) -> None:
        """Reserve one request, waiting if the per-minute cap needs it; raises BudgetExceeded
        when the daily budget is spent."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            while True:
                now = self._now()
                if self.suspended:
                    raise BudgetExceeded(f"API-Football says the account is suspended ({self.suspended}); no requests are sent until you resume")
                if self.remaining(now) <= 0:
                    raise BudgetExceeded(
                        f"API-Football daily budget used up ({self.used_today}/{self.daily_cap}); resets at 00:00 UTC"
                    )
                wait = self.minute_wait(now)
                if wait > 0:
                    await self._sleep(wait + 0.05)
                    continue
                self._recent.append(now)
                self.used_today += 1
                return

    async def record(self, endpoint: str, params, http_status, results, errors, remaining_day, limit_day) -> None:
        self._roll(self._now())
        if remaining_day is not None:
            self.api_remaining = remaining_day
        if limit_day:
            self.plan_limit = limit_day
        try:
            await self.store.log(
                endpoint, json.dumps(params, sort_keys=True, default=str) if params else None,
                http_status, results, errors, remaining_day, limit_day,
            )
        except Exception:
            logger.exception("could not write the request ledger")

    def note_api_error(self, errors) -> None:
        """The API itself said we are over a limit: stop for the day (quota) or a minute (rate)."""
        text = json.dumps(errors).lower() if errors else ""
        now = self._now()
        if "suspend" in text:
            self.suspended = (json.dumps(errors) if not isinstance(errors, str) else errors)[:200]
        elif "ratelimit" in text or "too many" in text:
            self._blocked_until = now + timedelta(seconds=65)
        elif "request" in text and ("limit" in text or "quota" in text or "reached" in text):
            self._roll(now)
            self._exhausted_day = self._day

    def resume(self) -> None:
        """Clear the suspension flag (after the account has been reinstated on their dashboard)."""
        self.suspended = None
