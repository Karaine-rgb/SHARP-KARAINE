from datetime import datetime, timedelta, timezone

import pytest

from app.af_budget import BudgetExceeded, RequestBudget, quota_from_headers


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


def make(daily=3, minute=2, plan=100, clock=None, store=None):
    clock = clock or Clock(T0)
    return RequestBudget(daily, minute, plan, store=store or FakeStore(), now_fn=clock, sleep_fn=clock.sleep), clock


@pytest.mark.asyncio
async def test_daily_cap_stops_requests_before_the_plan_limit():
    b, clock = make(daily=3, minute=10)
    for _ in range(3):
        await b.acquire()
        clock.now += timedelta(seconds=1)
    assert b.remaining() == 0
    with pytest.raises(BudgetExceeded):
        await b.acquire()
    assert b.snapshot()["paused"] is True


@pytest.mark.asyncio
async def test_minute_cap_makes_the_next_request_wait_instead_of_failing():
    b, clock = make(daily=50, minute=2)
    await b.acquire()
    await b.acquire()
    start = clock.now
    await b.acquire()                       # third inside one minute: must sleep until the first has aged out
    assert (clock.now - start).total_seconds() >= 59


@pytest.mark.asyncio
async def test_quota_resets_at_utc_midnight():
    b, clock = make(daily=2, minute=10)
    await b.acquire(); await b.acquire()
    assert b.remaining() == 0
    clock.now = datetime(2026, 12, 20, 0, 0, 1, tzinfo=timezone.utc)
    assert b.remaining() == 2
    assert b.snapshot()["resets_at"].startswith("2026-12-21T00:00:00")


@pytest.mark.asyncio
async def test_api_remaining_header_wins_when_another_tool_uses_the_same_key():
    b, _ = make(daily=90, minute=10, plan=100)
    await b.record("fixtures", {"date": "x"}, 200, 5, None, remaining_day=12, limit_day=100)
    assert b.remaining() == 2               # 12 left at the API minus the 10-request reserve
    await b.record("fixtures", {}, 200, 5, None, remaining_day=8, limit_day=100)
    assert b.remaining() == 0


@pytest.mark.asyncio
async def test_api_error_text_pauses_for_the_day_or_a_minute():
    b, clock = make(daily=90, minute=10)
    b.note_api_error({"requests": "You have reached the request limit for the day"})
    assert b.remaining() == 0
    clock.now = datetime(2026, 12, 20, 0, 0, 1, tzinfo=timezone.utc)
    assert b.remaining() == 90
    b.note_api_error({"rateLimit": "Too many requests. Your rate limit is 10 requests per minute."})
    assert b.minute_wait(clock.now) > 60


@pytest.mark.asyncio
async def test_load_today_restores_spend_from_the_ledger():
    store = FakeStore(today=41)
    b, _ = make(daily=90, store=store)
    await b.load_today()
    assert b.used_today == 41 and b.remaining() == 49
    assert store.pruned is not None


@pytest.mark.asyncio
async def test_record_writes_the_ledger_and_survives_a_ledger_failure():
    store = FakeStore()
    b, _ = make(store=store)
    await b.record("fixtures", {"date": "2026-12-19"}, 200, 3, None, 97, 100)
    assert store.logged[0][0] == "fixtures" and '"date"' in store.logged[0][1]

    async def boom(*a):
        raise RuntimeError("db down")

    store.log = boom
    await b.record("fixtures", None, 200, 0, None, None, None)     # must not raise


def test_quota_headers_are_read_case_insensitively():
    assert quota_from_headers({"X-RateLimit-Requests-Remaining": "73", "x-ratelimit-requests-limit": "100"}) == (73, 100)
    assert quota_from_headers({}) == (None, None)
    assert quota_from_headers({"x-ratelimit-requests-remaining": "n/a"}) == (None, None)


@pytest.mark.asyncio
async def test_a_suspended_account_stops_every_request_until_resumed():
    b, _ = make(daily=90, minute=10)
    b.note_api_error({"access": "Your account is suspended, check on https://dashboard.api-football.com."})
    assert b.remaining() == 0 and b.snapshot()["suspended"] is True and "suspended" in b.snapshot()["suspended_message"]
    with pytest.raises(BudgetExceeded, match="suspended"):
        await b.acquire()
    b.resume()
    assert b.remaining() == 90
    await b.acquire()
