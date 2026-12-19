"""Collection step of the "what does Pinnacle's price follow?" check (research/price_vs_strength.md).

Run by hand once, against the live Pinnacle guest API and BSD (about 250 BSD requests for ~60 matches):
    BSD_API_TOKEN=... python backtest/price_vs_strength_collect.py     (this is the script that produced the
    numbers in the report; it needs the token through the environment's proxy or BSD_API_TOKEN)
It writes calib_rows.json in the current directory: per match, BSD's rating difference, Pinnacle's expected
score and the form differences. Analyse with: python -m backtest.price_vs_strength calib_rows.json
"""
import asyncio, sys, json, math, statistics as st
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from datetime import datetime, timezone
from app.bsd_budget import RequestBudget
from app.bsd_client import BsdClient
from app.pinnacle_client import ArcadiaClient
from app import bsd_events, name_match
from app.odds import american_to_decimal, fair_probs_from_decimal_odds
class Mem:
    async def count_since(self, s): return 0
    async def log(self, *r): pass
    async def prune(self, o): pass
async def main():
    pc = ArcadiaClient(); matches = {}
    for lid in (1980, 2196, 1842, 2436, 2036):
        for r in await pc.get_league_matchups(lid):
            p = r.get("parent")
            if not p or p["id"] in matches: continue
            parts = {x["alignment"]: x["name"] for x in p.get("participants", [])}
            if "home" in parts and "away" in parts and p.get("startTime"):
                matches[p["id"]] = {"home": parts["home"], "away": parts["away"], "ko": datetime.fromisoformat(p["startTime"].replace("Z", "+00:00"))}
    ids = list(matches)[:60]
    for mid in ids:
        try:
            mk = await pc.get_matchup_markets(mid)
        except Exception as e: continue
        for m in mk:
            if m.get("matchupId") == mid and m.get("type") == "moneyline" and m.get("period") == 0 and not m.get("isAlternate"):
                pr = {x["designation"]: american_to_decimal(float(x["price"])) for x in m.get("prices", []) if x.get("price") is not None}
                if {"home", "draw", "away"} <= set(pr):
                    matches[mid]["fair"] = fair_probs_from_decimal_odds([pr["home"], pr["draw"], pr["away"]]); break
    await pc.aclose()
    priced = {k: v for k, v in matches.items() if "fair" in v}
    print("priced pinnacle matches:", len(priced))
    b = RequestBudget(5000, 300, 7500, store=Mem())
    c = BsdClient(b, __import__("os").environ.get("BSD_API_TOKEN", "proxy-injected"), "https://sports.bzzoiro.com/api/v2")
    evs = []
    for d in sorted({v["ko"].date().isoformat() for v in priced.values()}):
        evs += bsd_events.parse_many(await c.events_on(d))
    rows = []
    leagues = set()
    for k, v in priced.items():
        cands = name_match.rank_candidates(v["home"], v["away"], v["ko"], None, [{**e, "country": None} for e in evs])
        verdict, best = name_match.decide(cands)
        if verdict == "auto":
            v["ev"] = best["fixture"]; leagues.add(best["fixture"]["league_id"])
    print("linked:", sum(1 for v in priced.values() if "ev" in v), "leagues:", leagues)
    rating = {}
    for lid in leagues:
        r = await c.get("ratings/", {"league_id": lid, "limit": 100})
        for x in r["results"]: rating[x["team"]["id"]] = x
        print("league", lid, "ratings", len(r["results"]), "next", r.get("next"))
    import statistics as st
    rowsd = []
    for v in priced.values():
        ev = v.get("ev")
        if not ev: continue
        rh, ra = rating.get(ev["home_team_id"]), rating.get(ev["away_team_id"])
        if not rh or not ra: continue
        async def form(tid, venue=None):
            p = {"last": 10}
            if venue: p["venue"] = venue
            r = await c.get(f"teams/{tid}/form/", p)
            o = r["overall"]
            return (o["points_per_match"], o["matches"], (o["goals_for"] - o["goals_against"]) / o["matches"]) if o["matches"] else (None, 0, None)
        fh, fa = await form(ev["home_team_id"]), await form(ev["away_team_id"])
        fhv, fav = await form(ev["home_team_id"], "home"), await form(ev["away_team_id"], "away")
        if None in (fh[0], fa[0], fhv[0], fav[0]) or min(fhv[1], fav[1]) < 5: continue
        rowsd.append({"name": f"{v['home']} v {v['away']}", "dR": rh["global_rating"] - ra["global_rating"], "E": v["fair"][0] + 0.5 * v["fair"][1],
                      "ov": fh[0] - fa[0], "ven": fhv[0] - fav[0], "gd_ov": fh[2] - fa[2], "gd_ven": fhv[2] - fav[2]})
    json.dump(rowsd, open("calib_rows.json", "w"))
    print("rows", len(rowsd), "requests used", b.snapshot()["used_today"])
asyncio.run(main())
