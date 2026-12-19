# Sharp Karaine — Megajackpot Sharp Money Tracker

Tracks Pinnacle's Arcadia guest API (1X2 + Asian Handicap odds and limits)
for the matches that make up a SportPesa Megajackpot round, stores every
price snapshot, and serves a live dashboard that shows how each match has
moved: which sides have had a steam move (ranked by size), the opening-line
favorite, and charts of the raw series.

## Before you trust any of this

- **The discovery endpoint (`/leagues/{id}/matchups`) has now been verified
  against a live response** and fixed to match reality: it returns a flat
  list mixing real fixtures with their "special" sub-markets (Draw No Bet,
  team props, etc.), all repeating the same `parent` object for a given
  fixture. `frontend/app.js` resolves through `.parent` and dedupes by that
  id - see the comment there and in `app/pinnacle_client.py`.
- **The markets endpoint (`/matchups/{id}/markets/related/straight`,
  i.e. actual odds/limits) is still unverified live** - it follows the
  schema you supplied from a prior working build, but that could not be
  checked from the environment that built it (no network egress). Once you
  add a match to monitoring and it polls for real, report back any field
  name or shape mismatch in `app/ingest.py`'s normalization.
- **The tier / score engine has been removed.** The original build scored
  each match 0-10 into tiers (Strong Sharp, Sharp, Watch, No Signal) and sent
  Telegram alerts on tier changes; backtesting showed it did not predict
  results (see `RESEARCH_FINDINGS.md`), so it, the limit-movement signal and
  the Telegram tier alerts are gone. The dashboard now lists, per match, each
  side that has had a **steam move** at any moment, ranked by the size of its
  biggest steam swing. Each swing is labelled **early** (finished more than 3 hours before
  kickoff) or **late** (within the last 3 hours; `late_steam_hours` in `CONFIG`), and each side
  shows its biggest early and late swing so the ranked number can be traced to the swing it
  came from. Steam is a shape label from `velocity_shape()`, and it
  is still unproven as a predictor - treat it as a description of what the
  market did, not a pick. The remaining thresholds live in `CONFIG` at the
  top of `app/signals.py`.
- **Signal scorecard.** Above the match table, per round (and for all rounds), the dashboard
  counts how many matches with a final score the engine's favourite, the steam signal and the
  two together got right (`app/scorecard.py`, `GET /api/matches/scorecard`). Steam counts as right
  when the side that won was any of the steaming sides (size not used), so it also shows how
  many sides it covers and what blind picks of that many sides would get. Computed on request
  from the snapshots and the scores you enter; nothing is stored.
- **No backtesting is built in**, but every raw snapshot is persisted
  (`market_snapshots` is insert-only) and the CSV export carries them with
  the final scores, so you can check anything you like against real results.
  The movement readings are computed on demand from those snapshots, so
  nothing derived is stored.

## API-Football (optional): linking fixtures and automatic scores

Set `API_FOOTBALL_KEY` (Railway variable) to switch it on. It gives each match a link to its
API-Football fixture and fills in final scores for you. One key only: their terms forbid several
accounts to raise the free-plan limit, so there is deliberately no key pool.

- **Budget.** The free plan allows 100 requests a day and 10 a minute. The tool stops at
  `AF_DAILY_CAP` (default 90) and spaces requests under `AF_MINUTE_CAP` (default 8). Every request is
  recorded in the `af_request_log` table, so a restart does not forget what was spent; the counter
  resets at 00:00 UTC, as their quota does. It never retries on its own. The **AF n/90** pill in the
  top bar shows the spend; nothing but the buttons below and the hourly score job spends requests.
- **Link fixtures** (round bar): one request per match day finds every fixture of that day (one
  response holds the whole day); matches are paired by team names and kickoff time. Only clear matches
  are linked automatically; the rest are left for you: open the match and use **Find fixture**. **On the
  free plan, fixtures can only be looked up by date from yesterday to tomorrow (UTC)**, so link a match
  on the day before it is played (or the day itself); the dialog says which matches are still too far
  away. On a paid plan raise `AF_DATE_WINDOW_DAYS`. Name matching: all 34 real Pinnacle matches of one
  weekend in the top five leagues linked correctly; smaller leagues have not been tried.
- **Fetch scores** (round bar, and automatically about once an hour for linked matches that should have
  finished and were not checked in the last 50 minutes): **on the free plan this is one request per
  match**, because the `ids` parameter is refused there (looking a fixture up by `id` works for any date).
  With a paid plan set `AF_USE_IDS=true` for one request per 20 matches. The 90-minute score is used
  (extra time and penalties are ignored). A score you typed is never overwritten; a different API score
  is reported as a conflict. Postponed and cancelled matches are reported, not scored. Their data can
  lag up to 48 hours in some competitions.
- **Other bookmakers' odds** (match drill-down, and a **Fetch odds** button in the round bar). One request per
  match fetches every bookmaker's "Match Winner" (1X2) prices (`/odds?fixture=…&bet=1`). Each bookmaker is shown
  with its margin and fair probabilities next to Pinnacle's snapshot as it stood at the time of API-Football's
  own update (it refreshes only about every 3 hours, so comparing with Pinnacle's latest price would mostly
  measure staleness), plus the edge (its price × Pinnacle's fair probability − 1), the best price per outcome and
  an off-market flag (3 points or more from Pinnacle on some outcome). Snapshots are stored only when a
  bookmaker's prices change. A background job (`AF_AUTO_ODDS`, default on) refreshes monitored matches, nearest
  kickoff first and more often as kickoff nears, within `AF_ODDS_DAILY_BUDGET` requests a day (default 45), always
  leaving 15 of the day's cap for linking and scores. **Not checked against the live API**: the response shape is
  taken from their documentation, and whether the free plan allows `/odds` with `fixture` and `bet` is unknown
  (an error is shown if not). The two accounts used for testing were both suspended before that check could run.
- `AF_MOCK=1` serves built-in sample responses so the dashboard can be tried without spending a request.
- Checked against the live API (free plan): the base URL and the `x-apisports-key` header, the quota
  headers (`x-ratelimit-requests-remaining/-limit` daily, `x-ratelimit-remaining/-limit` per minute, 10 a
  minute), the date window and the missing `ids` parameter above, and a whole day of fixtures in one
  response (766 fixtures for one day). `/status` also counts as a request. A full link-and-fetch run on
  real fixtures also worked (finished matches scored, a penalty shoot-out stored its 90-minute score, a
  postponed match reported and not scored).
- Their terms forbid reselling the data and may require licences for betting platforms. This tool is for
  your own analysis; keep the dashboard private.

## Setup

1. **Database.** Create a Supabase project, open the SQL editor, and run
   `schema.sql` once. Copy the direct Postgres connection string into
   `DATABASE_URL`.
2. **Env vars.** Copy `.env.example` to `.env` and fill in `DATABASE_URL`
   at minimum. `ARCADIA_API_KEY` has a fallback default (the guest key you
   supplied) but guest keys are known to rotate/expire — if requests start
   401ing, grab a fresh one from your browser's network tab on
   pinnacle.com and either set the env var or update it from the
   dashboard's Settings panel (which takes effect immediately, no
   redeploy). The Telegram fields are currently unused (tier alerts were
   removed).
3. **Install.**
   ```
   pip install -r requirements.txt
   ```
4. **Run locally.**
   ```
   uvicorn main:app --reload
   ```
   Open http://localhost:8000.
5. **Deploy to Railway.** Push this repo, point a Railway service at it,
   set the same env vars there. `Procfile` starts `uvicorn` on Railway's
   `$PORT`. The poller runs in-process on startup — no separate worker
   service needed.

## Smoke test (do this before trusting it)

1. Start the app, open the dashboard, click **Discovery**, enter a known
   Pinnacle soccer league ID, and confirm real matches come back. If this
   fails or the fields look wrong, the discovery endpoint's field mapping
   in `app/pinnacle_client.py::get_league_matchups` and
   `frontend/app.js`'s discovery handler need correcting against what you
   actually get back.
2. Select one match, add it to monitoring, and confirm a row appears in
   the summary table within one poll cycle (~30s).
3. Click the row to open the drill-down and confirm the raw-data charts
   populate as snapshots accumulate — this is the one place you can
   verify the tool is reading real data correctly independent of the
   scoring logic.
4. Run `pytest` — this covers the odds math, de-vig, ingest normalization,
   and the movement readings without needing network or a database.

## Architecture

```
Pinnacle Arcadia API
        |  (poller, adaptive interval)
        v
 fetcher -> devig -> Postgres (Supabase)
        |                 |
        +-- WebSocket ----+
                          v
              FastAPI REST + static frontend
              (movement readings computed on demand)
```

See `app/signals.py` for the movement readings (steam moves, move shapes,
favorite) and
`app/ingest.py` for how raw Arcadia payloads are normalized and
version-diffed before being persisted.
