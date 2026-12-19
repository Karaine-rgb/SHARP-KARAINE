# What does Pinnacle's 1X2 price follow: team strength, overall form, or home/away form?

Idea (from the user): a team with poor overall form may be hard to beat at home, so Pinnacle may price it higher
than its general form suggests. If so, the *home/away* form should explain Pinnacle's price better than overall form.

## Data (one sample, 19 Dec 2026)
- 58 upcoming matches from the five top-flight leagues the tool tracks that day, each priced by Pinnacle (fair
  1X2 from the power de-vig) and linked automatically to a BSD event.
- Strength: BSD's team rating (`global_rating`, an Elo-like number; the history endpoint is paid, so only today's
  value exists). Form: BSD `teams/{id}/form`, last 10 matches, overall and venue-specific (home team's home
  matches, away team's away matches). 246 BSD requests in total. No result data is involved: this is about what
  the price follows, not whether it is right.
- Response: logit of Pinnacle's expected score for the home side, E = P(home) + 0.5 P(draw).

## Results (ordinary least squares, n = 58)
| model | R² | notes |
|---|---|---|
| rating difference only | 0.908 | slope 0.0044 per rating point (pure Elo-400 would be 0.0058); implied home advantage about 80 rating points; correlation of rating difference with E = 0.95 |
| overall form (points/match difference) only | 0.432 | |
| home/away form only | 0.497 | |
| rating + overall form | 0.912 | form coefficient negative, t = -1.5 |
| rating + home/away form | 0.909 | form coefficient about zero, t = -0.6 |
| rating + overall + home/away | 0.912 | overall t = -1.3, home/away t = -0.1 |
| rating + goal difference (overall, home/away) | 0.911 | both t < 1 |

Form on its own looks informative (R² 0.43-0.50) only because it is correlated with strength (0.73 overall, 0.76
home/away with the rating difference). Once strength is in the model, neither kind of form adds anything
detectable. Home/away form is not a better explanation than overall form here.

## What this does and does not show
- In this sample, Pinnacle's 1X2 price is almost entirely a function of team strength plus home advantage. The
  "hard to beat at home, so priced higher" idea is **not supported**, but it is not ruled out either.
- One weekend, 58 matches, the most heavily traded leagues. A small effect, or one in smaller leagues, would not
  show up. Ten-match venue samples are small (5 home matches would be noisier still).
- The BSD rating may already contain recent form and venue information (BSD describes it as exponentially
  weighted over about 55 effective matches), so form could be "in" the rating. That would make the test
  weaker for form, not stronger.
- Pinnacle's price also reflects lineups, injuries and money, which this check does not model; the unexplained
  part (R² 0.09) is where those would be.
- Rows are not stored in the repository (BSD data terms: store for own use, do not redistribute data sets).
  Re-run `backtest/price_vs_strength_collect.py` then `python -m backtest.price_vs_strength calib_rows.json`.
