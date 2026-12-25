"""How Pinnacle spreads its 1X2 margin, and how the margin moves with the odds.   (report: backtest/results/margin_spread.md)

    python -m backtest.margin_spread download --fd DIR                 football-data.co.uk CSVs (about 350 small files, 6 minutes)
    python -m backtest.margin_spread analyse  --fd DIR --exports DIR   needs numpy, scipy, pandas (and matplotlib with --chart FILE.png)

Two sources, answering different questions:
  results  football-data.co.uk: Pinnacle's pre-match (Friday / Tuesday) and closing 1X2 prices with the final result, 2012 to 22 Jul 2025.
           The site says its Pinnacle feed is unreliable from 23 Jul 2025, so later matches are dropped. The margin on a pick is measured as
           price-implied probability minus how often it really happened: no de-vig formula is involved.
  timing   this tool's own CSV exports: snapshots about every 30 minutes from days out to kickoff (price, limit, time).
"Fair" movement uses the equal-points rule (implied minus a third of the margin), which the results part supports. Read-only on the data; the
football-data files are not stored in the repository.
"""
from __future__ import annotations

import argparse
import glob
import os
import time
import urllib.request

FEED_CUTOFF = "2025-07-23"
LEAGUES = "E0 E1 E2 E3 EC SC0 SC1 SC2 SC3 D1 D2 I1 I2 SP1 SP2 F1 F2 N1 B1 P1 T1 G1".split()
EXTRA = "ARG AUT BRA CHN DNK FIN IRL JPN MEX NOR POL ROU RUS SWE SWZ USA".split()
EARLY, CLOSE = ["PSH", "PSD", "PSA"], ["PSCH", "PSCD", "PSCA"]


def download(out: str) -> None:
    os.makedirs(out, exist_ok=True)
    jobs = [(f"mmz4281/{y % 100:02d}{(y + 1) % 100:02d}/{lg}.csv", f"{y % 100:02d}{(y + 1) % 100:02d}_{lg}.csv") for y in range(2012, 2025) for lg in LEAGUES]
    jobs += [(f"new/{n}.csv", f"new_{n}.csv") for n in EXTRA]
    for url, name in jobs:
        path = os.path.join(out, name)
        if os.path.exists(path):
            continue
        try:
            req = urllib.request.Request("https://www.football-data.co.uk/" + url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as resp, open(path, "wb") as fh:
                fh.write(resp.read())
        except OSError as exc:
            print(url, exc)
        time.sleep(0.25)


def load_results(folder: str):
    import pandas as pd
    parts = []
    for f in sorted(glob.glob(os.path.join(folder, "*.csv"))):
        d = pd.read_csv(f, encoding="latin-1", on_bad_lines="skip", low_memory=False)
        d.columns = [str(c).replace("\ufeff", "").replace("ï»¿", "").strip() for c in d.columns]
        d = d.rename(columns={"Res": "FTR"})
        if "Date" not in d or "FTR" not in d:
            continue
        r = pd.DataFrame({"date": pd.to_datetime(d["Date"], dayfirst=True, errors="coerce", format="mixed"), "FTR": d["FTR"]})
        r["league"] = os.path.basename(f)[:-4].split("_")[1]
        for c in EARLY + CLOSE:
            r[c] = pd.to_numeric(d[c], errors="coerce") if c in d else float("nan")
        parts.append(r)
    a = pd.concat(parts, ignore_index=True)
    return a[a.FTR.isin(list("HDA")) & (a.date < FEED_CUTOFF)]


def _priced(a, cols):
    """Rows with a usable price set: (frame, implied probabilities, margin). Margins outside 0.5-12% are data errors."""
    v = a[(a[cols] > 1).all(axis=1)]
    r = 1 / v[cols].to_numpy()
    m = r.sum(1) - 1
    ok = (m > 0.005) & (m < 0.12)
    return v[ok], r[ok], m[ok]


def _bisect(f, lo, hi, n):
    import numpy as np
    a, b = np.full(n, lo, float), np.full(n, hi, float)
    for _ in range(60):
        mid = (a + b) / 2
        low = f(mid) < 0                       # f is decreasing: negative means the root is below
        b, a = np.where(low, mid, b), np.where(low, a, mid)
    return (a + b) / 2


def fair_by_method(r, m) -> dict:
    import numpy as np
    n, b = len(r), r.sum(1, keepdims=True)
    k = _bisect(lambda x: (r ** x[:, None]).sum(1) - 1, 1, 3, n)
    shin_p = lambda z: (np.sqrt(z[:, None] ** 2 + 4 * (1 - z[:, None]) * r * r / b) - z[:, None]) / (2 * (1 - z[:, None]))
    z = _bisect(lambda x: shin_p(x).sum(1) - 1, 0, 0.3, n)
    return {"equal points (each pick a third)": r - m[:, None] / 3, "power (this tool)": r ** k[:, None], "Shin": shin_p(z), "equal percentage": r / b}


def analyse_results(a) -> dict:
    import numpy as np
    import pandas as pd
    from scipy.optimize import minimize_scalar
    v, r, m = _priced(a, CLOSE)
    n, y, yr = len(v), np.array(["HDA".index(x) for x in v.FTR]), v.date.dt.year.to_numpy()
    won, idx = np.eye(3)[y], np.arange(len(v))
    print(f"## 1. Where the margin sits, measured on results\n\n{n:,} matches, closing prices, mean margin {m.mean() * 100:.3f}%\n")
    fair = fair_by_method(r, m)
    loss = {k: -np.log(np.clip(p[idx, y], 1e-6, 1)) for k, p in fair.items()}
    ref = loss["equal points (each pick a third)"]
    print("| rule | log loss | worse than equal points by (x1000) | z |\n|---|---|---|---|")
    for k, l in loss.items():
        d = l - ref
        print(f"| {k} | {l.mean():.6f} | {d.mean() * 1e3:+.4f} | {d.mean() / (d.std() / n ** 0.5) if d.std() else 0:+.2f} |")
    q = r / r.sum(1, keepdims=True)

    def nll(x, s=slice(None)):
        w = q[s] ** x
        p = np.clip(r[s] - m[s][:, None] * w / w.sum(1, keepdims=True), 1e-4, 1)
        return -np.log(p[np.arange(len(p)), y[s]]).sum()
    for name, s in (("all", yr > 0), ("2012-17", yr < 2018), ("2018-25", yr >= 2018)):
        f = minimize_scalar(lambda x: nll(x, s), bounds=(-3, 4), method="bounded")
        se = ((nll(f.x + 0.05, s) - 2 * f.fun + nll(f.x - 0.05, s)) / 0.0025) ** -0.5
        print(f"\nspread exponent, {name}: {f.x:.3f} (se {se:.3f}); 0 = equal points, 1 = equal percentage")
    odds = 1 / r
    pick = pd.DataFrame({"o": odds.ravel(), "r": r.ravel(), "y": won.ravel()})
    pick["band"] = pd.cut(pick.o, [1, 1.5, 2, 2.5, 3, 4, 5, 7, 10, 100])
    g = pick.assign(pp=(pick.r - pick.y) * 100, loss=(1 - pick.y * pick.o) * 100).groupby("band", observed=True)
    bands = pd.DataFrame({"n": g.size(), "pp": g.pp.mean(), "pp_se": g.pp.std() / g.size() ** 0.5, "loss": g.loss.mean(), "loss_se": g.loss.std() / g.size() ** 0.5})
    print("\n| odds | picks | margin (points) | se | cost per stake (%) | se |\n|---|---|---|---|---|---|")
    for b, t in bands.iterrows():
        print(f"| {b.left:g}-{b.right:g} | {int(t.n):,} | {t.pp:.3f} | {t.pp_se:.3f} | {t.loss:.3f} | {t.loss_se:.3f} |")
    gap = (r - won) * 100
    print("\nby outcome (points): " + ", ".join(f"{nm} {gap[:, i].mean():.3f}" for i, nm in enumerate(("home", "draw", "away"))))

    print("\n## 2. The draw and how balanced the match is\n")
    fav, extra = np.maximum(r[:, 0], r[:, 2]) - m / 3, (won[:, 1] - (r[:, 1] - m / 3)) * 100
    print("| sample | matches | slope per +10 points of favourite | z | balanced matches (favourite < 45%) | priced draw % | actual draw % | return on the draw % | se |\n|---|---|---|---|---|---|---|---|---|")
    top5 = v.league.isin(["E0", "D1", "I1", "SP1", "F1"]).to_numpy()
    for name, s in (("all", yr > 0), ("2012-17", yr < 2018), ("2018-25", yr >= 2018), ("top five leagues", top5), ("other leagues", ~top5)):
        x, e = fav[s] - fav[s].mean(), extra[s]
        b = (x @ e) / (x @ x)
        se = ((x * (e - e.mean() - b * x)) ** 2).sum() ** 0.5 / (x @ x)
        t = s & (fav < 0.45)
        print(f"| {name} | {s.sum():,} | {b / 10:+.3f} | {b / se:+.2f} | {t.sum():,} | {(r[t, 1] - m[t] / 3).mean() * 100:.3f} | {won[t, 1].mean() * 100:.3f} | {((won[t, 1] * odds[t, 1]) - 1).mean() * 100:+.3f} | {(won[t, 1] * odds[t, 1]).std() / t.sum() ** 0.5 * 100:.3f} |")

    print("\n## 3. How the margin moves with the odds (pre-match price to close)\n")
    w, c, mc = _priced(a, CLOSE)
    w2, e0, me = _priced(w, EARLY)
    keep = w.index.isin(w2.index)
    c, mc = c[keep], mc[keep]
    yy, won = w2.date.dt.year.to_numpy(), np.eye(3)[np.array(["HDA".index(x) for x in w2.FTR])]
    mv = ((c - mc[:, None] / 3) - (e0 - me[:, None] / 3)) * 100
    big, d = np.abs(mv).max(1), (mc - me) * 100
    late = yy >= 2018
    print(f"{len(w2):,} matches; since 2018 the margin narrowed in {(d[late] < 0).mean() * 100:.1f}% and widened in {(d[late] > 0).mean() * 100:.1f}%\n")
    t = pd.DataFrame({"b": pd.cut(big, [-1, 0.5, 1, 2, 3, 5, 50], labels=["<0.5", "0.5-1", "1-2", "2-3", "3-5", ">5"]), "d": d, "e": me * 100, "c": mc * 100, "k": w2.league.values, "yr": yy})
    t["net"] = t.d - t.groupby(["yr", "k"]).d.transform("mean")
    print("| biggest move (points) | matches | early margin % | closing margin % | change | change vs same league and year |\n|---|---|---|---|---|---|")
    for b, x in t[late].groupby("b", observed=True):
        print(f"| {b} | {len(x):,} | {x.e.mean():.3f} | {x.c.mean():.3f} | {x.d.mean():+.3f} | {x.net.mean():+.3f} |")
    side = np.where(mv[:, 0] > mv[:, 2], 0, 2)
    i = np.where(mv[np.arange(len(mv)), side] >= 2)[0]
    s_, up = side[i], mv[i, side[i]]
    f_side = e0[i, s_] >= e0[i, 2 - s_]            # favourite before the move
    for nm, z in (("all", up > 0), ("the favourite shortens", f_side), ("the underdog shortens", ~f_side)):
        print(f"\nwhen a team shortens by 2+ points ({nm}, n={z.sum():,}): of each point gained the opponent gives {(-mv[i, 2 - s_] / up)[z].mean():.3f} and the draw {(-mv[i, 1] / up)[z].mean():+.3f}")
    L = pd.DataFrame({"mv": mv.ravel(), "gap": ((c - won) * 100).ravel(), "third": np.repeat(mc / 3 * 100, 3), "match": np.repeat(np.arange(len(c)), 3)})
    L["b"] = pd.cut(L.mv, [-50, -3, -1.5, -0.5, 0.5, 1.5, 3, 50], labels=["drifted >3", "drifted 1.5-3", "drifted 0.5-1.5", "steady", "shortened 0.5-1.5", "shortened 1.5-3", "shortened >3"])
    print("\n| pick's move | picks | margin in the closing price, from results (points) | se | equal-points rule expects |\n|---|---|---|---|---|")
    dirs = L.groupby("b", observed=True).agg(n=("gap", "size"), gap=("gap", "mean"), sd=("gap", "std"), third=("third", "mean"))
    for b, x in dirs.iterrows():
        print(f"| {b} | {int(x.n):,} | {x.gap:.3f} | {x.sd / x.n ** 0.5:.3f} | {x.third:.3f} |")
    for nm, base, mm in (("closing", c, mc), ("pre-match", e0, me)):
        x, res = mv.ravel() / 100, (won - (base - mm[:, None] / 3)).ravel()
        b = (x @ res) / (x @ x)
        g_ = pd.Series(x * (res - b * x)).groupby(L.match.values).sum().to_numpy()
        print(f"\nslope of (result minus fair {nm} probability) on the move: {b:+.3f} (se {(g_ @ g_) ** 0.5 / (x @ x):.3f})")

    print("\n## 4. What sets the size of the closing margin (2018 on)\n")
    k = pd.DataFrame({"M": m * 100, "yr": yr, "lg": v.league.values, "fav": pd.cut(fav, [0, .4, .45, .5, .55, .6, .65, .7, .75, .8, 1]).astype(str)})[yr >= 2018]

    def r2(cols):
        X = np.column_stack([np.ones(len(k))] + [pd.get_dummies(k[c_], drop_first=True).to_numpy(float) for c_ in cols])
        p = X @ np.linalg.lstsq(X, k.M, rcond=None)[0]
        return 1 - ((k.M - p) ** 2).sum() / ((k.M - k.M.mean()) ** 2).sum()
    for cols, nm in ((["lg"], "league"), (["yr"], "year"), (["fav"], "favourite strength"), (["lg", "yr"], "league + year"), (["lg", "yr", "fav"], "league + year + favourite strength")):
        print(f"- {nm}: explains {r2(cols) * 100:.1f}%")
    k["net"] = k.M - k.groupby(["lg", "yr"]).M.transform("mean")
    print("\nclosing margin versus the same league and year, by favourite's fair probability: " + ", ".join(f"{b} {x:+.3f}" for b, x in k.groupby("fav").net.mean().items()))
    print("\nmedian closing margin: " + ", ".join(f"{b} {x:.3f}" for b, x in k.groupby("lg").M.median().sort_values().items()))
    every = pd.DataFrame({"M": m * 100, "yr": yr, "lg": v.league.values})
    pl = every[every.lg == "E0"].groupby("yr").M.median()
    print("\nEngland Premier League median closing margin by year: " + ", ".join(f"{y_} {x:.3f}" for y_, x in pl.items()))
    return {"bands": bands, "dirs": dirs, "moves": t[late].groupby("b", observed=True)[["e", "c"]].mean()}


def handicap_check(d, lines) -> None:
    """A second route to the split: 'home -0.5' and 'home win' are the same bet, likewise the away side, so the two-way
    handicap lines price home and away on their own and the draw is what is left. Needs a rule for the two-way margin (half each here)."""
    import pandas as pd
    key = ["matchup_id", "slot"]
    ml = d.assign(slot=d.t.dt.floor("30s")).drop_duplicates(key)
    for pts, cols in ((-0.5, ["hw", "hx"]), (0.5, ["ax", "aw"])):
        x = lines[lines.home_points == pts].assign(slot=lines.t.dt.floor("30s")).drop_duplicates(key)
        ml = ml.merge(x[key + ["home_price", "away_price"]].set_axis(key + cols, axis=1), on=key)
    h, a, dr = 100 / ml.home_price, 100 / ml.away_price, 100 / ml.draw_price
    hw, aw = 100 / ml.hw, 100 / ml.aw
    fair_h, fair_a = hw - (hw + 100 / ml.hx - 100) / 2, aw - (aw + 100 / ml.ax - 100) / 2
    mg = pd.DataFrame({"home": h - fair_h, "draw": dr - (100 - fair_h - fair_a), "away": a - fair_a, "fav": pd.concat([h, a], axis=1).max(axis=1), "id": ml.matchup_id})
    print(f"\nHandicap check, {len(ml):,} snapshots of {ml.matchup_id.nunique()} matches with both 0.5 lines: 1X2 price minus the same bet's handicap price: home {(h - hw).mean():+.3f}, away {(a - aw).mean():+.3f} points. "
          f"Handicap-implied 1X2 margin: home {mg.home.mean():.3f}, draw {mg['draw'].mean():.3f}, away {mg.away.mean():.3f}")


def analyse_exports(folder: str) -> dict:
    import numpy as np
    import pandas as pd
    d = pd.concat([pd.read_csv(f, low_memory=False) for f in glob.glob(os.path.join(folder, "*.csv"))], ignore_index=True).drop_duplicates("snapshot_id")
    d = d[(d.period == 0) & (d.status == "open")].copy()
    d["t"], d["k"] = pd.to_datetime(d.captured_at, format="ISO8601"), pd.to_datetime(d.kickoff, format="ISO8601")
    d = d[d.t < d.k].sort_values(["matchup_id", "t"])
    lines = d[d.market_type == "spread"]
    d = d[d.market_type == "moneyline"].copy()
    r = 1 / d[["home_price", "draw_price", "away_price"]].to_numpy()
    d["M"] = (r.sum(1) - 1) * 100
    F = (r - (r.sum(1, keepdims=True) - 1) / 3) * 100
    d["f0"], d["f1"], d["f2"] = F.T
    d["hrs"] = (d.k - d.t).dt.total_seconds() / 3600
    g = d.groupby("matchup_id")
    first, last = g.first(), g.last()
    print(f"\n## 5. Minute by minute, this tool's own exports\n\n{g.ngroups} matches, {len(d):,} snapshots. Margin {first.M.mean():.3f}% at the first snapshot, {last.M.mean():.3f}% at the last; "
          f"narrowed in {(last.M < first.M).sum()} of {g.ngroups}, widened in {(last.M > first.M).sum()}\n")
    d["dM"], d["dl"] = g.M.diff(), np.log(d.limit_amount) - np.log(g.limit_amount.shift())
    d["mv"] = g[["f0", "f1", "f2"]].diff().abs().max(axis=1)
    s = d.dropna(subset=["dM"])
    s = s[(s.dM.abs() > 1e-9) | (s.mv > 1e-9) | (s.dl.abs() > 1e-9)]
    only = s.mv < 0.1
    print(f"{len(s):,} changes between snapshots. Margin cuts with the odds unmoved (under 0.1 points): {s.dM[only].sum():.3f} of a total {s.dM.sum():.3f} points ({s.dM[only].sum() / s.dM.sum() * 100:.1f}%). "
          f"At limit increases: {s.dM[s.dl > 1e-9].sum():.3f} ({s.dM[s.dl > 1e-9].sum() / s.dM.sum() * 100:.1f}%)\n")
    print("| size of one move (points) | changes | mean margin change | widened >0.03 | narrowed >0.03 | limit cut | limit raised |\n|---|---|---|---|---|---|---|")
    for b, x in s.groupby(pd.cut(s.mv, [-1, .1, .3, .6, 1, 2, 30], labels=["<0.1", "0.1-0.3", "0.3-0.6", "0.6-1", "1-2", ">2"]), observed=True):
        print(f"| {b} | {len(x)} | {x.dM.mean():+.3f} | {(x.dM > .03).mean() * 100:.1f}% | {(x.dM < -.03).mean() * 100:.1f}% | {(x.dl < -1e-9).mean() * 100:.1f}% | {(x.dl > 1e-9).mean() * 100:.1f}% |")
    lim, hrs = np.log(d.limit_amount), np.log(d.hrs.clip(lower=.05))

    def r2(cols, within):
        X, y_ = pd.concat(cols, axis=1), d.M
        X, y_ = (X - X.groupby(d.matchup_id).transform("mean"), y_ - y_.groupby(d.matchup_id).transform("mean")) if within else (X - X.mean(), y_ - y_.mean())
        p = X.to_numpy() @ np.linalg.lstsq(X.to_numpy(), y_.to_numpy(), rcond=None)[0]
        return (1 - ((y_ - p) ** 2).sum() / (y_ ** 2).sum()) * 100
    print("\n| explains the margin | across matches | within a match |\n|---|---|---|")
    for nm, c in (("limit", [lim]), ("time to kickoff (log hours)", [hrs]), ("both", [lim, hrs])):
        print(f"| {nm} | {r2(c, False):.1f}% | {r2(c, True):.1f}% |")
    if "margin_home_share_pct" in d:
        sh = pd.DataFrame({"p": np.concatenate([d.f0, d.f1, d.f2]), "s": np.concatenate([d[f"margin_{x}_share_pct"] for x in ("home", "draw", "away")])})
        z = sh.groupby(pd.cut(sh.p, [0, 15, 25, 35, 50, 60, 90]), observed=True).s.agg(["min", "mean", "max"])
        print("\nthe dashboard's share-of-margin figure (power formula) by the pick's fair probability: " + "; ".join(f"{b.left:g}-{b.right:g}%: {x['min']:.3f} / {x['mean']:.3f} / {x['max']:.3f}" for b, x in z.iterrows()) + " (min / mean / max)")
    handicap_check(d, lines)
    band = pd.cut(d.hrs, [0, 1, 3, 6, 12, 24, 48, 72, 200], labels=["<1", "1-3", "3-6", "6-12", "12-24", "24-48", "48-72", ">72"])
    return {"time": d.groupby(band, observed=True).M.mean()}


def chart(res: dict, exp: dict | None, path: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    blue, orange, ink, soft, bg = "#257de0", "#f47230", "#191919", "#666666", "#ffffff"
    plt.rcParams.update({"font.size": 10, "text.color": ink, "axes.labelcolor": soft, "xtick.color": soft, "ytick.color": soft, "axes.edgecolor": "#c3c2b7", "font.family": "DejaVu Sans"})
    fig, ax = plt.subplots(2, 2, figsize=(13, 9), facecolor=bg)
    b = res["bands"]
    lab = [f"{i.left:g}-{i.right:g}" if i.right < 100 else "10+" for i in b.index]

    def bars(a, x, h, e, title, unit):
        a.bar(x, h, color=blue, width=.62)
        if e is not None:
            a.errorbar(x, h, yerr=1.96 * e, fmt="none", ecolor=soft, elinewidth=1)
        a.set_title(title, loc="left", fontsize=11.5, fontweight="bold", color=ink)
        a.set_ylabel(unit)
    bars(ax[0, 0], lab, b.pp, b.pp_se, "In points, every pick above 1.50 carries about the same margin", "margin, percentage points")
    ax[0, 0].set_xlabel("closing odds")
    bars(ax[0, 1], lab, b.loss, b.loss_se, "So the cost of a bet climbs with the odds", "average loss, % of stake")
    ax[0, 1].set_xlabel("closing odds")
    t = res["dirs"]
    a = ax[1, 0]
    x = list(range(len(t)))
    a.errorbar(x, t.gap, yerr=1.96 * t.sd / t.n ** .5, fmt="o", color=blue, ms=8, elinewidth=1.5, label="measured on results")
    a.plot(x, t.third, color=orange, lw=2, label="equal split (a third each)")
    a.set_xticks(x, [i.replace(" ", "\n", 1) for i in t.index], fontsize=8.5)
    a.set_ylim(0, 2.4)
    a.set_ylabel("margin in the closing price, points")
    a.set_title("A pick's closing margin barely depends on how it moved", loc="left", fontsize=11.5, fontweight="bold", color=ink)
    a.legend(frameon=False, loc="upper right")
    a = ax[1, 1]
    if exp:
        z = exp["time"][::-1]
        a.plot(list(z.index.astype(str)), z.values, color=blue, lw=2, marker="o", ms=7)
        for i, val in ((0, z.values[0]), (len(z) - 1, z.values[-1])):
            a.annotate(f"{val:.3f}%", (i, val), textcoords="offset points", xytext=(0, 10), ha="center", color=ink)
        a.set_ylim(0, 5)
        a.set_xlabel("hours to kickoff")
        a.set_ylabel("total 1X2 margin, %")
    a.set_title("The total shrinks as kickoff nears", loc="left", fontsize=11.5, fontweight="bold", color=ink)
    for a in ax.ravel():
        a.set_facecolor(bg)
        a.spines[["top", "right"]].set_visible(False)
        a.grid(axis="y", color="#e1e0d9", lw=.8)
        a.set_axisbelow(True)
    fig.text(.01, .008, "Bars and dots: football-data.co.uk, Pinnacle closing prices and results, 2012 to July 2025; lines show 95% intervals. Bottom right: this tool's own snapshots, autumn 2026.", color=soft, fontsize=8.5)
    fig.tight_layout(rect=(0, .025, 1, 1), h_pad=2.5, w_pad=2.5)
    fig.savefig(path, dpi=130, facecolor=bg)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["download", "analyse"])
    ap.add_argument("--fd", required=True)
    ap.add_argument("--exports")
    ap.add_argument("--chart")
    o = ap.parse_args()
    if o.step == "download":
        return download(o.fd)
    res = analyse_results(load_results(o.fd))
    exp = analyse_exports(o.exports) if o.exports else None
    if o.chart:
        chart(res, exp, o.chart)


if __name__ == "__main__":
    main()
