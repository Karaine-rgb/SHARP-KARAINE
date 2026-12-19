"""What does Pinnacle's 1X2 price follow: team strength, overall form or home/away form?
    python -m backtest.price_vs_strength calib_rows.json

Each row (from price_vs_strength_collect.py): dR = BSD global rating difference (home - away), E = Pinnacle's
fair expected score for the home side (P(home) + 0.5 P(draw)), ov / ven = points-per-match difference over the
last 10 matches (overall, and home team at home vs away team away), gd_ov / gd_ven = goal-difference per match
differences. The response is logit(E); ordinary least squares, t-values are plain OLS (no multiple-testing
correction, no clustering) - treat them as a rough guide with this few matches.
"""
import json, math, statistics as st
import sys
rows = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "calib_rows.json"))
n = len(rows)
def ols(X, y):
    # X: list of rows (with intercept col), normal equations via gaussian elimination
    k = len(X[0]); A = [[sum(X[r][i]*X[r][j] for r in range(n)) for j in range(k)] for i in range(k)]
    b = [sum(X[r][i]*y[r] for r in range(n)) for i in range(k)]
    M = [A[i]+[b[i]] for i in range(k)]
    for i in range(k):
        p = max(range(i, k), key=lambda r: abs(M[r][i])); M[i], M[p] = M[p], M[i]
        for r in range(k):
            if r != i:
                f = M[r][i]/M[i][i]; M[r] = [a-f*c for a, c in zip(M[r], M[i])]
    beta = [M[i][k]/M[i][i] for i in range(k)]
    res = [y[r]-sum(beta[i]*X[r][i] for i in range(k)) for r in range(n)]
    s2 = sum(e*e for e in res)/(n-k)
    # inverse of A for se
    I = [[1.0 if i == j else 0.0 for j in range(k)] for i in range(k)]
    M = [A[i]+I[i] for i in range(k)]
    for i in range(k):
        p = max(range(i, k), key=lambda r: abs(M[r][i])); M[i], M[p] = M[p], M[i]
        piv = M[i][i]; M[i] = [a/piv for a in M[i]]
        for r in range(k):
            if r != i:
                f = M[r][i]; M[r] = [a-f*c for a, c in zip(M[r], M[i])]
    se = [math.sqrt(s2*M[i][k+i]) for i in range(k)]
    ss_tot = sum((v-st.mean(y))**2 for v in y); r2 = 1-sum(e*e for e in res)/ss_tot
    return beta, se, r2, res
y = [math.log(r["E"]/(1-r["E"])) for r in rows]
def run(label, cols):
    X = [[1.0]+[r[c] for c in cols] for r in rows]
    beta, se, r2, res = ols(X, y)
    print(f"{label:38s} R2={r2:.3f} | " + "  ".join(f"{c}: {b:+.4f} (t={b/s:+.1f})" for c, b, s in zip(["const"]+cols, beta, se)))
    return res
print("n =", n)
run("rating only", ["dR"])
run("overall form only", ["ov"])
run("venue form only", ["ven"])
run("rating + overall form", ["dR", "ov"])
run("rating + venue form", ["dR", "ven"])
run("rating + overall + venue", ["dR", "ov", "ven"])
run("rating + GD overall + GD venue", ["dR", "gd_ov", "gd_ven"])
print("corr(ven,ov) =", round(st.correlation([r["ven"] for r in rows],[r["ov"] for r in rows]),3), " corr(dR,ov) =", round(st.correlation([r["dR"] for r in rows],[r["ov"] for r in rows]),3), " corr(dR,ven) =", round(st.correlation([r["dR"] for r in rows],[r["ven"] for r in rows]),3))
# examples: poor overall form but good venue (user's example): home team ov<0 vs opp but ven>0
ex = [r for r in rows if r["ov"] < -0.3 and r["ven"] > 0.3]
print("overall says away, venue says home:", len(ex), [(r["name"], round(r["E"],2), round(r["dR"])) for r in ex][:8])
