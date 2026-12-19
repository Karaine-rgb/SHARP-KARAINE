"""Offline stand-in for API-Football (AF_MOCK=1): lets the dashboard be developed and
tested without spending a request. Responses follow the shapes in their documentation.

By default a few generic fixtures per date are served. Point AF_MOCK_FIXTURES_FILE at a
JSON list of API-Football fixture objects to serve your own instead.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import httpx


def _fixture(fid: int, date: str, hour: int, home: str, away: str, status: str, hg: int | None, ag: int | None) -> dict:
    ko = datetime.fromisoformat(f"{date}T{hour:02d}:00:00+00:00")
    done = status in ("FT", "AET", "PEN")
    return {
        "fixture": {"id": fid, "timezone": "UTC", "date": ko.isoformat(), "timestamp": int(ko.timestamp()),
                    "status": {"long": "Match Finished" if done else "Not Started", "short": status, "elapsed": 90 if done else None}},
        "league": {"id": 1, "name": "Mock League", "country": "Mockland", "season": ko.year, "round": "Regular Season - 1"},
        "teams": {"home": {"id": fid * 10 + 1, "name": home, "winner": None}, "away": {"id": fid * 10 + 2, "name": away, "winner": None}},
        "goals": {"home": hg, "away": ag},
        "score": {"halftime": {"home": None, "away": None}, "fulltime": {"home": hg if done else None, "away": ag if done else None},
                  "extratime": {"home": None, "away": None}, "penalty": {"home": None, "away": None}},
    }


def _all_fixtures(date: str | None) -> list[dict]:
    path = os.environ.get("AF_MOCK_FIXTURES_FILE")
    if path:
        with open(path, encoding="utf-8") as fh:
            rows = json.load(fh)
        return [r for r in rows if date is None or r["fixture"]["date"].startswith(date)]
    d = date or "2026-01-01"
    now = datetime.now(timezone.utc)
    out = []
    for i, (h, home, away) in enumerate([(12, "Mock Home FC", "Mock Away"), (15, "Sample United", "Demo City"), (17, "Example Town", "Test Rovers")]):
        past = datetime.fromisoformat(f"{d}T{h:02d}:00:00+00:00") < now
        out.append(_fixture(900000 + int(d.replace("-", "")) % 1000 * 10 + i, d, h, home, away, "FT" if past else "NS", 1 if past else None, 0 if past else None))
    return out


_SEEN: dict[int, dict] = {}   # fixtures already served by date, so an ids lookup can find them


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path.rstrip("/").split("/")[-1]
    params = dict(request.url.params)
    headers = {"x-ratelimit-requests-limit": "100", "x-ratelimit-requests-remaining": "99"}

    def body(response, results=None):
        return httpx.Response(200, headers=headers, json={"get": path, "parameters": params, "errors": [],
                                                          "results": len(response) if results is None else results,
                                                          "paging": {"current": 1, "total": 1}, "response": response})

    if path == "status":
        return body({"account": {"firstname": "Mock"}, "subscription": {"plan": "Free", "active": True},
                     "requests": {"current": 1, "limit_day": 100}}, results=0)
    if path == "odds":
        fid = int(params.get("fixture", 0))
        base = 1.8 + (fid % 7) / 10
        books = []
        for i, (bid, name) in enumerate([(1, "MockBook A"), (2, "MockBook B"), (3, "MockBook C")]):
            h, d, a = round(base + i * 0.03, 2), round(3.4 - i * 0.05, 2), round(4.2 + i * 0.1, 2)
            books.append({"id": bid, "name": name, "bets": [{"id": 1, "name": "Match Winner", "values": [
                {"value": "Home", "odd": f"{h:.2f}"}, {"value": "Draw", "odd": f"{d:.2f}"}, {"value": "Away", "odd": f"{a:.2f}"}]}]})
        item = {"league": {"id": 1, "name": "Mock League", "country": "Mockland", "season": 2026},
                "fixture": {"id": fid, "timezone": "UTC", "date": datetime.now(timezone.utc).isoformat()},
                "update": datetime.now(timezone.utc).isoformat(), "bookmakers": books}
        return body([item])
    if path == "fixtures":
        if "ids" in params or "id" in params:
            wanted = {int(x) for x in (params.get("ids") or params["id"]).split("-")}
            return body([_SEEN[i] for i in wanted if i in _SEEN])
        rows = _all_fixtures(params.get("date"))
        for f in rows:
            _SEEN[f["fixture"]["id"]] = f
        return body(rows)
    return httpx.Response(404, json={"errors": {"endpoint": "unknown in mock"}})
