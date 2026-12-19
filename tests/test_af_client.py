import json

import httpx
import pytest

from app.af_budget import BudgetExceeded, RequestBudget
from app.af_client import AFError, AFNotConfigured, ApiFootballClient
from tests.test_af_budget import FakeStore


def make_client(handler, key="secret-key", daily=5, minute=100):
    budget = RequestBudget(daily, minute, 100, store=FakeStore())
    return ApiFootballClient(budget, key, "https://example.test", transport=httpx.MockTransport(handler)), budget


def ok_body(response=None, errors=None):
    return {"get": "fixtures", "parameters": {}, "errors": errors if errors is not None else [], "results": len(response or []),
            "paging": {"current": 1, "total": 1}, "response": response or []}


@pytest.mark.asyncio
async def test_sends_the_key_header_and_records_the_request():
    seen = {}

    def handler(request):
        seen["key"] = request.headers["x-apisports-key"]
        seen["url"] = str(request.url)
        return httpx.Response(200, json=ok_body([{"x": 1}]), headers={"x-ratelimit-requests-remaining": "96", "x-ratelimit-requests-limit": "100"})

    client, budget = make_client(handler)
    rows = await client.fixtures_by_date("2026-12-19")
    assert rows == [{"x": 1}]
    assert seen["key"] == "secret-key" and "date=2026-12-19" in seen["url"] and "timezone=UTC" in seen["url"]
    assert budget.used_today == 1 and budget.api_remaining == 96
    assert budget.store.logged[0][2] == 200


@pytest.mark.asyncio
async def test_ids_are_joined_with_dashes_and_limited_to_20():
    seen = []

    def handler(request):
        seen.append(request.url.params["ids"])
        return httpx.Response(200, json=ok_body())

    client, _ = make_client(handler)
    await client.fixtures_by_ids([1, 2, 3])
    assert seen == ["1-2-3"]
    with pytest.raises(ValueError):
        await client.fixtures_by_ids(list(range(21)))
    with pytest.raises(ValueError):
        await client.fixtures_by_ids([])


@pytest.mark.asyncio
async def test_no_http_call_when_the_budget_is_spent():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json=ok_body())

    client, _ = make_client(handler, daily=1)
    await client.get("status")
    with pytest.raises(BudgetExceeded):
        await client.get("status")
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_not_configured_makes_no_request():
    client, budget = make_client(lambda r: httpx.Response(200, json=ok_body()), key="")
    with pytest.raises(AFNotConfigured):
        await client.get("status")
    assert budget.used_today == 0


@pytest.mark.asyncio
async def test_api_errors_in_a_200_body_raise_and_are_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json=ok_body(errors={"plan": "Free plans do not have access to this date."}))

    client, budget = make_client(handler)
    with pytest.raises(AFError, match="Free plans"):
        await client.fixtures_by_date("2020-01-01")
    assert len(calls) == 1 and budget.used_today == 1       # the request still counts as spent
    assert "Free plans" in budget.store.logged[0][4]


@pytest.mark.asyncio
async def test_daily_limit_error_pauses_everything_for_the_day():
    client, budget = make_client(lambda r: httpx.Response(200, json=ok_body(errors={"requests": "You have reached the request limit for the day"})))
    with pytest.raises(AFError):
        await client.get("fixtures", {"date": "2026-12-19"})
    assert budget.remaining() == 0


@pytest.mark.asyncio
async def test_http_and_network_failures_are_recorded_and_raised():
    client, budget = make_client(lambda r: httpx.Response(500, json={}))
    with pytest.raises(AFError, match="HTTP 500"):
        await client.get("status")

    def boom(request):
        raise httpx.ConnectError("no route")

    client2, budget2 = make_client(boom)
    with pytest.raises(AFError, match="network error"):
        await client2.get("status")
    assert budget2.used_today == 1 and budget2.store.logged[0][2] is None


@pytest.mark.asyncio
async def test_mock_mode_needs_no_key_and_serves_fixtures():
    budget = RequestBudget(50, 100, 100, store=FakeStore())
    client = ApiFootballClient(budget, "", "", mock=True)
    assert client.configured
    day = await client.fixtures_by_date("2026-01-01")
    assert len(day) == 3 and day[0]["fixture"]["status"]["short"] in ("FT", "NS")
    ids = [d["fixture"]["id"] for d in day]
    assert [d["fixture"]["id"] for d in await client.fixtures_by_ids(ids)] == ids


@pytest.mark.asyncio
async def test_after_a_suspension_error_no_further_request_is_sent():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json=ok_body(errors={"access": "Your account is suspended, check on https://dashboard.api-football.com."}))

    client, budget = make_client(handler)
    with pytest.raises(AFError, match="suspended"):
        await client.fixtures_by_date("2026-12-19")
    with pytest.raises(BudgetExceeded, match="suspended"):
        await client.fixtures_by_date("2026-12-19")
    assert len(calls) == 1
