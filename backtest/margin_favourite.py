"""Idea: a side that is the 1X2 favourite (highest fair probability) but does NOT hold the
highest share of the total margin is "not being hammered by sharps".   python -m backtest.margin_favourite --data DIR

What is tested (all definitions fixed before looking at results):
  favourite   = the 1X2 side with the highest fair probability at the reference time.
  group A     = the favourite also has the highest margin share of the three picks.
  group B     = it does not (the idea says: sharps are not hammering it).
  reference   = the last snapshot at or before 6 h before kickoff (primary), 24 h (secondary), the open and the close,
                only if that snapshot is at most 3 h older than the target time. Nothing after the reference
                time is used to form the groups.
The margin share is the tool's own column (margin_<pick>_share_pct), checked against app.odds.margin_columns.
Outcomes: (1) did the favourite win, against its CLOSING fair probability; (2) how far the favourite's fair
probability moved from the reference time to the close (percentage points, + = shortened further).
Intervals resample whole matches. Read-only on the data.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import glob
import math
import os
import random
from datetime import datetime

from app.odds import fair_probs_from_decimal_odds, margin_columns
from backtest.stats import Boot

SIDES = ("home", "draw", "away")
B, SEED = 3000, 20261219


def load(data_dir):
    seen, raw, bad = set(), {}, 0
    for fn in sorted(glob.glob(os.path.join(data_dir, "*match_snapshots*.csv"))):
        with open(fn, newline="", encoding="utf-8-sig") as fh:
            for r in csv.DictReader(fh):
                if r["snapshot_id"] in seen:
                    continue
                seen.add(r["snapshot_id"])
                if r["market_type"] != "moneyline" or r["period"] != "0" or r["is_alternate"] != "False" or r["status"] == "suspended":
                    continue
                ko = datetime.fromisoformat(r["kickoff"]).timestamp()
                t = datetime.fromisoformat(r["captured_at"]).timestamp()
                if t > ko or not r["draw_price"] or not r["margin_home_share_pct"]:
                    continue
                prices = [float(r["home_price"]), float(r["draw_price"]), float(r["away_price"])]
                fair = [float(r["fair_home_prob"]), float(r["fair_draw_prob"]), float(r["fair_away_prob"])]
                share = [float(r["margin_home_share_pct"]), float(r["margin_draw_share_pct"]), float(r["margin_away_share_pct"])]
                chk = margin_columns(*prices, *fair)
                if max(abs(chk[f"margin_{s}_share_pct"] - sh) for s, sh in zip(SIDES, share)) > 1e-3:
                    bad += 1
                m = raw.setdefault(r["pinnacle_matchup_id"], {"ko": ko, "hs": int(r["home_score"]), "as": int(r["away_score"]),
                                                              "league": r["league_name"], "round": r["mjp_round_label"], "snaps": []})
                m["snaps"].append({"t": t, "fair": fair, "share": share, "margin": float(r["margin_total_pct"])})
    for m in raw.values():
        m["snaps"].sort(key=lambda s: s["t"])
    return raw, bad


def asof(snaps, times, when, max_age_h=3.0):
    i = bisect.bisect_right(times, when) - 1
    if i < 0 or when - snaps[i]["t"] > max_age_h * 3600:
        return None
    return snaps[i]


def build(raw, refs):
    rows = []
    for key, m in raw.items():
        sn = m["snaps"]
        if len(sn) < 4:
            continue
        times = [s["t"] for s in sn]
        res = "home" if m["hs"] > m["as"] else "away" if m["as"] > m["hs"] else "draw"
        close = sn[-1]
        if m["ko"] - close["t"] > 1800:
            continue
        for label, hours in refs:
            s = sn[0] if hours == "open" else close if hours == "close" else asof(sn, times, m["ko"] - hours * 3600)
            if s is None or (s is close and label != "close" and False):
                continue
            fav = max(range(3), key=lambda i: s["fair"][i])
            top = max(range(3), key=lambda i: s["share"][i])
            order = sorted(range(3), key=lambda i: -s["share"][i])
            prev = asof(sn, times, s["t"] - 3 * 3600, 2.0)
            rows.append({
                "match": key, "ref": label, "fav": SIDES[fav], "A": 1 if fav == top else 0, "rank": order.index(fav) + 1,
                "p_ref": s["fair"][fav], "p_close": close["fair"][fav], "win": 1.0 if res == SIDES[fav] else 0.0,
                "move_to_close": (close["fair"][fav] - s["fair"][fav]) * 100.0,
                "prev3h": None if prev is None or s is prev else (s["fair"][fav] - prev["fair"][fav]) * 100.0,
                "share_fav": s["share"][fav], "share_top": s["share"][top],
                "share_chg_to_close": close["share"][fav] - s["share"][fav],
                "margin": s["margin"],
            })
    return rows


def band(p):
    return 0 if p < 0.45 else 1 if p < 0.60 else 2


BAND = ("fav < 45%", "fav 45-60%", "fav >= 60%")


def cell(boot, rows, f, scale=1.0, nd=1):
    r = boot.mean(rows, f) if rows else None
    if not r:
        return "-"
    return f"{r['mean']*scale:+.{nd}f} [{r['lo']*scale:+.{nd}f}, {r['hi']*scale:+.{nd}f}]"


def adj_diff(boot, rows, f, nd=1, scale=1.0):
    """A minus B inside each favourite-strength band, pooled with weights nA*nB/(nA+nB); match-level bootstrap."""
    def est(rs):
        tot = w = 0.0
        for b in range(3):
            a = [f(r) for r in rs if band(r["p_ref"]) == b and r["A"]]
            c = [f(r) for r in rs if band(r["p_ref"]) == b and not r["A"]]
            if a and c:
                wt = len(a) * len(c) / (len(a) + len(c))
                tot += wt * (sum(a) / len(a) - sum(c) / len(c)); w += wt
        return tot / w if w else None
    pt = est(rows)
    by = {}
    for r in rows:
        by.setdefault(r["match"], []).append(r)
    vals = []
    for d in boot.draws[:2000]:
        v = est([r for i in d for r in by.get(boot.keys[i], [])])
        if v is not None:
            vals.append(v)
    vals.sort()
    if pt is None or not vals:
        return "-"
    return f"{pt*scale:+.{nd}f} [{vals[int(.025*(len(vals)-1))]*scale:+.{nd}f}, {vals[int(.975*(len(vals)-1))]*scale:+.{nd}f}]"


def run(data_dir):
    raw, bad = load(data_dir)
    refs = [("6h", 6.0), ("24h", 24.0), ("open", "open"), ("close", "close")]
    rows = build(raw, refs)
    boot = Boot([r["match"] for r in rows], B, SEED)
    out = []; P = out.append
    nm = len({r["match"] for r in rows})
    P(f"## Favourite without the top margin share ({nm} matches with a usable close; margin share columns re-derived from prices: {bad} mismatches)\n")
    leagues = len({m['league'] for m in raw.values()})
    P(f"Files carry {len(raw)} matches from {leagues} leagues. Group A = favourite also has the highest margin share; B = it does not.\n")

    P("### 1. How the groups come about (structure, not a signal)\n")
    P("| reference time | matches | B (fav lacks top share) | B share by favourite strength: <45% / 45-60% / >=60% |\n|---|---|---|---|")
    for lab, _ in refs:
        rs = [r for r in rows if r["ref"] == lab]
        fr = lambda b: (lambda g: f"{sum(1 for r in g if not r['A'])}/{len(g)}" if g else "-")([r for r in rs if band(r['p_ref']) == b])
        P(f"| {lab} | {len(rs)} | {sum(1 for r in rs if not r['A'])/len(rs):.0%} | {fr(0)} / {fr(1)} / {fr(2)} |")
    P("\nThe margin share of a pick is an exact function of the prices, so which side holds the top share follows from how strong the favourite is (a strong favourite almost never holds it).\n")

    P("### 2. Does the favourite win more or less than its closing fair probability says?\n")
    P("Edge = won minus the favourite's CLOSING fair probability, in percentage points. 'Adjusted' compares A with B inside favourite-strength bands.\n")
    P("| reference | group | matches | won | expected | edge, pp [95% CI] |\n|---|---|---|---|---|---|")
    for lab, _ in refs:
        for g, nm_ in ((1, "A: has top share"), (0, "B: lacks top share")):
            rs = [r for r in rows if r["ref"] == lab and r["A"] == g]
            if rs:
                P(f"| {lab} | {nm_} | {len(rs)} | {sum(r['win'] for r in rs)/len(rs):.1%} | {sum(r['p_close'] for r in rs)/len(rs):.1%} | {cell(boot, rs, lambda r: r['win']-r['p_close'], 100)} |")
    P("\nA minus B, edge difference (pp):\n")
    for lab, _ in refs:
        rs = [r for r in rows if r["ref"] == lab]
        a = [r for r in rs if r["A"]]; b = [r for r in rs if not r["A"]]
        if a and b:
            d = boot.diff(a, b, lambda r: r["win"] - r["p_close"])
            P(f"- {lab}: raw {d['diff']*100:+.1f} [{d['lo']*100:+.1f}, {d['hi']*100:+.1f}]; adjusted for favourite strength {adj_diff(boot, rs, lambda r: r['win']-r['p_close'], 1, 100)}")

    P("\n### 3. Does the line keep moving differently? (favourite's fair probability, reference time to close)\n")
    P("Positive = the favourite shortened further. If B meant 'not being hammered', B should shorten less or drift.\n")
    P("| reference | group | matches | move to close, pp [95% CI] |\n|---|---|---|---|")
    for lab in ("6h", "24h", "open"):
        for g, nm_ in ((1, "A"), (0, "B")):
            rs = [r for r in rows if r["ref"] == lab and r["A"] == g]
            if rs:
                P(f"| {lab} | {nm_} | {len(rs)} | {cell(boot, rs, lambda r: r['move_to_close'], 1, 2)} |")
    for lab in ("6h", "24h", "open"):
        rs = [r for r in rows if r["ref"] == lab]
        P(f"\n- {lab}: A minus B adjusted for favourite strength {adj_diff(boot, rs, lambda r: r['move_to_close'], 2)} pp")

    P("\n### 4. Does 'has the top share' actually track sharp buying? (favourite's move over the previous 3 h)\n")
    P("| reference | favourite had been | matches | share in group A (top share) |\n|---|---|---|---|")
    for lab in ("6h", "24h"):
        rs = [r for r in rows if r["ref"] == lab and r["prev3h"] is not None]
        for nm_, cond in (("shortening by 1pp or more", lambda r: r["prev3h"] >= 1.0), ("flat (within 1pp)", lambda r: abs(r["prev3h"]) < 1.0), ("lengthening by 1pp or more", lambda r: r["prev3h"] <= -1.0)):
            g = [r for r in rs if cond(r)]
            if g:
                P(f"| {lab} | {nm_} | {len(g)} | {sum(r['A'] for r in g)/len(g):.0%} |")
    P("\nIf sharp buying on the favourite raised its margin share, group A should be MORE common among shortening favourites. The Shin/PDF mechanism predicts the reverse: a favourite that shortens carries a smaller share.\n")

    P("### 5. Open to close: favourite's share of the margin against its price move\n")
    rs = [r for r in rows if r["ref"] == "open"]
    xs = [r["move_to_close"] for r in rs]; ys = [r["share_chg_to_close"] for r in rs]
    n = len(xs); mx, my = sum(xs) / n, sum(ys) / n
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs)); sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    corr = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)
    rnd = random.Random(SEED); by = {}
    for r in rs:
        by.setdefault(r["match"], []).append(r)
    keys = sorted(by); cs = []
    for _ in range(2000):
        g = [r for k in (rnd.choice(keys) for _ in keys) for r in by[k]]
        gx = [r["move_to_close"] for r in g]; gy = [r["share_chg_to_close"] for r in g]
        a, b = sum(gx) / len(gx), sum(gy) / len(gy)
        da = math.sqrt(sum((x - a) ** 2 for x in gx)); db = math.sqrt(sum((y - b) ** 2 for y in gy))
        if da and db:
            cs.append(sum((x - a) * (y - b) for x, y in zip(gx, gy)) / (da * db))
    cs.sort()
    P(f"Correlation between the favourite's fair-probability move (open to close, pp) and the change in its margin share (pp), {n} matches: {corr:+.2f} [{cs[50]:+.2f}, {cs[1949]:+.2f}]. Negative means a favourite that shortened lost margin share.")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    text = run(a.data)
    print(text)
    if a.out:
        with open(a.out, "w") as fh:
            fh.write(text + "\n")


if __name__ == "__main__":
    main()
