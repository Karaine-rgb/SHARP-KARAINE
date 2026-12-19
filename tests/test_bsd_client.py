import httpx
import pytest

from app.bsd_budget import BudgetExceeded, RequestBudget
from app.bsd_client import BsdClient, BsdError, BsdNotConfigured, BsdPlanError
from tests.test_bsd_budget import FakeStore


def make_client(handler, token="tok", daily=100):
    budget = RequestBudget(daily, 1000, 7500, store=FakeStore())
    return BsdClient(budget, token, "https://bsd.test/api/v2", transport=httpx.MockTransport(handler)), budget


@pytest.mark.asyncio
async def test_token_header_path_and_ledger():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"id": 5}, headers={"RateLimit": '"football";r=7000;t=10'})

    client, budget = make_client(handler)
    assert await client.event(5) == {"id": 5}
    assert seen["auth"] == "Token tok" and seen["url"] == "https://bsd.test/api/v2/events/5/"
    assert budget.used_today == 1 and budget.api_remaining == 7000
    assert budget.store.logged[0][0] == "events/{id}" and budget.store.logged[0][2] == 200


@pytest.mark.asyncio
async def test_events_on_pages_until_everything_is_read():
    pages = []

    def handler(request):
        offset = int(request.url.params["offset"])
        pages.append((offset, request.url.params["date_from"], request.url.params["date_to"], request.url.params["limit"]))
        results = [{"id": i} for i in range(offset, min(offset + 200, 450))]
        return httpx.Response(200, json={"count": 450, "next": "x" if offset + 200 < 450 else None, "results": results})

    client, budget = make_client(handler)
    rows = await client.events_on("2026-12-19")
    assert len(rows) == 450 and [p[0] for p in pages] == [0, 200, 400]
    assert pages[0][1:] == ("2026-12-19T00:00:00Z", "2026-12-19T23:59:59Z", "200") and budget.used_today == 3


@pytest.mark.asyncio
async def test_status_codes_map_to_errors():
    def make(status, body):
        return make_client(lambda r: httpx.Response(status, json=body))

    c, _ = make(401, {"detail": "Invalid token."})
    with pytest.raises(BsdError, match="401"):
        await c.event(1)
    c, _ = make(402, {"detail": "This endpoint needs the Football Unlimited add-on."})
    with pytest.raises(BsdPlanError, match="add-on"):
        await c.event_odds(1)
    c, _ = make(403, {"detail": "no"})
    with pytest.raises(BsdPlanError):
        await c.event_odds(1)
    c, _ = make(404, {"detail": "Not found."})
    assert await c.event(1) is None                      # a missing event is "None", not an error
    c, _ = make(500, {"detail": "boom"})
    with pytest.raises(BsdError, match="HTTP 500"):
        await c.event(1)


@pytest.mark.asyncio
async def test_quota_exhausted_429_stops_further_requests_without_retrying():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, json={"detail": "quota", "code": "taster_exhausted"}, headers={"Retry-After": "40000"})

    client, budget = make_client(handler)
    with pytest.raises(BsdError, match="429"):
        await client.event(1)
    with pytest.raises(BudgetExceeded):
        await client.event(2)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_no_request_without_a_token_or_budget():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json={})

    client, budget = make_client(handler, token="")
    with pytest.raises(BsdNotConfigured):
        await client.event(1)
    client2, _ = make_client(handler, daily=1)
    await client2.event(1)
    with pytest.raises(BudgetExceeded):
        await client2.event(1)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_network_failure_is_recorded_and_raised():
    def boom(request):
        raise httpx.ConnectError("no route")

    client, budget = make_client(boom)
    with pytest.raises(BsdError, match="network error"):
        await client.event(1)
    assert budget.used_today == 1 and budget.store.logged[0][2] is None


@pytest.mark.asyncio
async def test_mock_mode_serves_every_endpoint_the_tool_uses():
    budget = RequestBudget(5000, 1000, 7500, store=FakeStore())
    client = BsdClient(budget, "", "", mock=True)
    assert client.configured
    events = await client.events_on("2026-01-01")
    assert len(events) == 3
    assert (await client.event(events[0]["id"]))["id"] == events[0]["id"]
    assert (await client.event_odds(events[0]["id"]))["odds"]["home_win"] > 1
    assert (await client.event_lineups(events[0]["id"]))["lineup_status"] == "predicted"
    assert (await client.team_squad(5))["players"][0]["availability"] == "injured"
