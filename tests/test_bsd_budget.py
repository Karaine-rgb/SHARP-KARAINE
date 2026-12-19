from datetime import datetime, timedelta, timezone

import pytest

from app.bsd_budget import BudgetExceeded, RequestBudget, quota_from_headers


class FakeStore:
    def __init__(self, today=0):
        self.today = today
        self.logged = []
        self.pruned = None

    async def count_since(self, since):
        return self.today

    async def log(self, *row):
        self.logged.append(row)

    async def prune(self, older_than):
        self.pruned = older_than


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)


T0 = datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc)


def make(daily=3, minute=2, plan=7500, clock=None, store=None):
    clock = clock or Clock(T0)
    return RequestBudget(daily, minute, plan, store=store or FakeStore(), now_fn=clock, sleep_fn=clock.sleep), clock


@pytest.mark.asyncio
async def test_daily_cap_stops_requests_before_the_quota():
    b, clock = make(daily=3, minute=10)
    for _ in range(3):
        await b.acquire()
        clock.now += timedelta(seconds=1)
    assert b.remaining() == 0 and b.snapshot()["paused"] is True
    with pytest.raises(BudgetExceeded):
        await b.acquire()


@pytest.mark.asyncio
async def test_minute_cap_makes_the_next_request_wait_instead_of_failing():
    b, clock = make(daily=50, minute=2)
    await b.acquire(); await b.acquire()
    start = clock.now
    await b.acquire()
    assert (clock.now - start).total_seconds() >= 59


@pytest.mark.asyncio
async def test_quota_resets_at_utc_midnight():
    b, clock = make(daily=2, minute=10)
    await b.acquire(); await b.acquire()
    assert b.remaining() == 0
    clock.now = datetime(2026, 12, 20, 0, 0, 1, tzinfo=timezone.utc)
    assert b.remaining() == 2 and b.snapshot()["resets_at"].startswith("2026-12-21T00:00:00")


@pytest.mark.asyncio
async def test_the_services_own_remaining_count_wins_when_it_is_lower():
    b, _ = make(daily=5000, minute=300, plan=7500)
    await b.record("events", {}, 200, None, remaining=2600)
    assert b.remaining() == 100                 # 2600 left at BSD minus the 2500 kept in reserve
    await b.record("events", {}, 200, None, remaining=2400)
    assert b.remaining() == 0


@pytest.mark.asyncio
async def test_quota_exhausted_stops_for_the_day_and_burst_limit_only_waits():
    b, clock = make(daily=5000, minute=300)
    b.note_error(429, '{"detail": "x", "code": "rate_limited"}', retry_after=1)
    assert b.remaining() == 5000 and b.minute_wait(clock.now) >= 1
    b.note_error(429, '{"detail": "x", "code": "taster_exhausted"}', retry_after=40000)
    assert b.remaining() == 0
    clock.now = datetime(2026, 12, 20, 0, 0, 1, tzinfo=timezone.utc)
    assert b.remaining() == 5000


@pytest.mark.asyncio
async def test_a_suspension_stops_everything_until_resumed():
    b, _ = make()
    b.note_error(403, '{"detail": "Your account has been suspended."}')
    assert b.snapshot()["suspended"] is True
    with pytest.raises(BudgetExceeded, match="suspended"):
        await b.acquire()
    b.resume()
    await b.acquire()


@pytest.mark.asyncio
async def test_a_plan_error_does_not_stop_anything():
    b, _ = make()
    b.note_error(402, '{"detail": "needs a paid add-on"}')
    b.note_error(404, '{"detail": "Not found."}')
    assert b.remaining() == 3 and not b.suspended


@pytest.mark.asyncio
async def test_load_today_restores_spend_and_record_writes_the_ledger():
    store = FakeStore(today=41)
    b, _ = make(daily=5000, store=store)
    await b.load_today()
    assert b.used_today == 41 and store.pruned is not None
    await b.record("events/{id}", {"limit": 50}, 200, None, 7000)
    assert store.logged[0][0] == "events/{id}" and '"limit"' in store.logged[0][1]

    async def boom(*a):
        raise RuntimeError("db down")

    store.log = boom
    await b.record("events", None, 200, None, None)           # a ledger failure must not break a request


def test_ratelimit_headers_are_read_as_structured_fields():
    assert quota_from_headers({"RateLimit": '"football";r=7213;t=52800', "RateLimit-Policy": '"football";q=7500;w=86400'}) == (7213, 7500)
    assert quota_from_headers({"ratelimit": '"football";r=0;t=100'}) == (0, None)
    assert quota_from_headers({}) == (None, None)               # a paid account sends neither: no quota, not zero
