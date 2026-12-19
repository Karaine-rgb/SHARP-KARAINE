"""Usage ledger for the optional "Ask AI" providers (web search and the language model).

Both have small free allowances, so every call is checked against a cap that sits under the allowance, recorded in
`ai_usage_log` (so a restart does not forget it), and never retried. A rejected key (401/403) blocks the provider
until the server restarts, so a bad or revoked key is not hammered."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from app import db


class AiError(Exception):
    """A provider call that failed or was refused; the message is meant to be shown to the user."""


class AiBudgetExceeded(AiError):
    pass


class DbStore:
    async def sum_since(self, provider: str, since: datetime) -> int:
        return int(await db.fetchval("select coalesce(sum(units), 0) from ai_usage_log where provider = $1 and used_at >= $2", provider, since) or 0)

    async def log(self, provider: str, units: int, ok: bool, note: str | None) -> None:
        await db.execute("insert into ai_usage_log (provider, units, ok, note) values ($1, $2, $3, $4)", provider, units, ok, (note or "")[:200])


def _month_start(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _day_start(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


class UsageLedger:
    def __init__(self, provider: str, unit: str, *, monthly_cap: int | None = None, daily_cap: int | None = None,
                 min_gap_s: float = 0.0, store=None, now_fn=None, clock=None):
        self.provider, self.unit = provider, unit
        self.monthly_cap, self.daily_cap, self.min_gap_s = monthly_cap, daily_cap, min_gap_s
        self.store = store or DbStore()
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._clock = clock or time.monotonic
        self._last = None
        self.blocked: str | None = None

    async def snapshot(self) -> dict:
        now = self._now()
        out = {"unit": self.unit, "blocked": self.blocked}
        if self.monthly_cap is not None:
            used = await self.store.sum_since(self.provider, _month_start(now))
            out.update(period="month", used=used, cap=self.monthly_cap, remaining=max(0, self.monthly_cap - used))
        elif self.daily_cap is not None:
            used = await self.store.sum_since(self.provider, _day_start(now))
            out.update(period="day", used=used, cap=self.daily_cap, remaining=max(0, self.daily_cap - used))
        return out

    async def check(self, units: int) -> None:
        """Raise AiError if `units` could not be spent right now (nothing is recorded)."""
        if self.blocked:
            raise AiError(self.blocked)
        if self._last is not None and self._clock() - self._last < self.min_gap_s:
            raise AiError(f"{self.provider}: wait {self.min_gap_s - (self._clock() - self._last):.0f} s between requests (its per-minute limit)")
        snap = await self.snapshot()
        if "remaining" in snap and snap["remaining"] < units:
            raise AiBudgetExceeded(f"{self.provider}: this {snap['period']}'s cap of {snap['cap']} {self.unit} is used up")

    async def reserve(self, units: int, note: str = "") -> None:
        """Check, then record the spend. Raises AiError if the call must not be made."""
        await self.check(units)
        self._last = self._clock()
        await self.store.log(self.provider, units, True, note)

    async def record(self, units: int, note: str = "") -> None:
        """Record spend that is only known afterwards (for example the tokens a reply actually used)."""
        await self.store.log(self.provider, units, True, note)

    def block(self, reason: str) -> None:
        self.blocked = reason
