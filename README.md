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

## BSD sports data (optional): linking, automatic scores, team news, odds, forecasts, schedule alerts

Set `BSD_API_TOKEN` (a Railway variable) to switch it on. Get a free token by registering at
https://sports.bzzoiro.com (no card). The free football plan allows **7,500 requests a day** per account;
the tool stops at `BSD_DAILY_CAP` (default 5,000), spaces requests (`BSD_MINUTE_CAP`, default 300 a minute,
far under their per-address burst limit), reads BSD's own `RateLimit` header, and every request is recorded in
the `bsd_request_log` table so a restart does not forget what was spent. It never retries on its own, and it
stops completely if BSD ever reports the account suspended (a **Resume** button appears after you sort it out).
The **BSD n/5,000** pill in the top bar shows the spend.

**Their terms, as I read them** (BSD terms of service v1.0 and data license v4.0, 1 Oct 2026; not legal advice):
one account per person, one token (never share it or use several accounts to get around limits); you may store
the data, archive snapshots, backtest, and show it in your own dashboards; you may not resell or redistribute
the raw data as a dataset, feed or API; the token is the only credential checked (no address restrictions are
mentioned); gambling use is acknowledged and its legality is your responsibility. Keep the dashboard private.
Per-bookmaker odds are a paid add-on and are **not** used.

- **Link matches** (round bar): reads each match day's events (a day is usually one request) and pairs them with your
  Pinnacle matches by team names and kickoff time. Only clear matches are linked automatically; the rest are left
  for you: open the match and use **Find event**. Checked live on a weekend of real Pinnacle matches from the top five
  leagues: 33 of 34 linked automatically and correctly; the one left for a person was "Racing Santander" against BSD's
  "Real Racing Club". Smaller leagues have not been tried.
- **Fetch scores** (round bar, and automatically for linked matches that should have finished): one request per
  match. A score you typed is never overwritten (a different BSD score is reported as a conflict). Matches that went
  to **extra time are not filled in**: BSD documents `home_score` as "goals at full time" next to a separate
  extra-time score and does not say whether it includes extra time, and the jackpot is settled on 90 minutes, so you
  type those. Postponed or cancelled matches are reported.
- **Team news** (match panel): who is out at each club (injured / doubtful / suspended, reason, expected return),
  combining BSD's full squad list (which has return dates) with the per-match unavailable list from its lineups
  endpoint (3 requests per refresh), and the lineups themselves (confirmed or BSD's prediction). Each absence shows when this tool first saw it; absences already
  listed at the first check are not marked "new". The squad list is the club's current state, not specific to the match.
- **Margin charts sit with their market**: the raw-data section is grouped as **1X2**, **Asian handicap** and **Total goals**, and each group has one margin chart
  right beside that market's fair-probability chart. The upper chart has two axes: **left axis, dashed lines**: the total
  margin (%) and each pick's margin in percentage points; **right axis, solid lines**: each pick's share of the total margin (%). The lower chart (solid lines, same time axis, linked
  scrolling and crosshair) shows each pick's **margin as % of stake**: (price-implied - fair) / price-implied, the average loss per 100 staked if the fair probability is right. It has its
  own axis because a longshot can pass 25% and would flatten the other lines. Hovering either chart fills the line under them with every value at that moment (the latest values
  otherwise). A short summary gives the total open → latest and, for the handicap and total, the line and how often it changed (grey squares on the chart mark each change); a table gives
  each pick's odds, points, % of stake and share, latest and open. "How to read this chart" explains every number in plain words, starting from a coin toss and then the match's own latest odds. A last block compares the total margin of the three markets in one chart and one table. Descriptive only
  (RESEARCH_FINDINGS.md section 14 found no predictive value in the margin split).
- **Team-news markers on the 1X2 fair-probability chart**: on each team's own line, a grey square for the
  absences already listed at the first check, a red arrow for newly listed absences and a green arrow for players
  who left the list, with the names under the chart. The time is when this tool *noticed* the change (news is read
  every few hours near kickoff), not when it happened, so a marker next to a price move does not show a cause.
  A player who leaves the list and returns is not shown going out a second time. Markers outside the plotted price
  history are listed but not drawn.
- **Consensus odds vs Pinnacle** (match panel): BSD's free tier gives one consensus price (it does not name the
  bookmakers). It is compared with Pinnacle's fair price as it stood when the consensus last changed, with the edge
  (consensus price x Pinnacle's fair probability - 1), the consensus's movement since the first snapshot, and an
  off-market flag (3 points or more from Pinnacle). Snapshots are stored only when prices change.
- **Market views vs Pinnacle** (match panel): Pinnacle's fair probabilities next to BSD's bookmaker consensus, BSD's
  own goals-model forecast (expected goals, over 2.5, both-teams-to-score, likeliest score; BSD says it is a
  Dixon-Coles model blended with the de-vigged market, so it is **not independent of the odds**) and Polymarket
  (a prediction market, rescaled to sum to 100%; BSD has none for most matches outside the big leagues, which is
  normal and not an error). Each is compared with Pinnacle as it stood when that view was captured, with an
  "off Pinnacle" flag at 3 points. Snapshots are kept (only when the numbers move) so they can be studied later.
  The same panel shows each team's last-5 form and the head-to-head record.
- **Team stats** (match panel; `app/bsd_stats.py`, `frontend/team_stats.js`): nothing is stored in the database; answers stay in the server's memory for 2 to 24 hours (10 minutes to an
  hour for a match that has just ended) and a tab is read only when it is opened or scrolled to.
  - *Averages*: every statistic BSD has, for both teams over the last 5/10/20/40 games, split by overall, home, away, against stronger and against weaker opponents (BSD's split, by
    today's table). Once the match has kicked off only earlier games count. Duels, crosses, dribbles, long balls and final-third passes are success rates in BSD's averages. BSD has no
    "conceded" averages (shots or corners allowed).
  - *League table* with season xG for, against and difference; *Ratings* (attack, defence, overall, global); *Players* (season totals of everyone in the squad, sortable);
    *Match stats & shot map* for this match once finished and each team's last ten games, whole match and halves.
  - Cost when nothing is in memory: 4 requests for averages, then about 1 for the table, 0 for ratings, 1 per squad, 2-3 for the list of games and 2 per game; a few more for cup ties between leagues.
  - Limits: some smaller leagues have only basic counters for some games, and BSD estimates xG in some. Descriptive only: not tested against Pinnacle's prices.
- **Schedule alerts**: each linked match's BSD event is re-read (hourly inside six hours of kickoff, every three
  hours before that) and a **schedule** tag appears on the row, with the detail in the match panel, if BSD moves
  the kickoff, postpones/cancels the match, drops the event, or lists a kickoff more than 30 minutes from
  Pinnacle's. (BSD's global change feed is not used: it is capped at 100 rows across every league.)
- **BSD sources vs Pinnacle** (under the signal scorecard): for settled linked matches, each source's last
  probabilities stored before kickoff are scored with favourite hit rate, Brier score and log-loss, only on the
  matches every listed source covers. This is the honest test of whether any BSD view adds information beyond
  Pinnacle; with a few dozen matches the gaps are inside the noise, so read it only once it covers many rounds.
  BSD's own historical predictions are deliberately not used: they may be computed after the fact, which would
  leak the result into the test; only forecasts this tool stored before kickoff count.
  Request cost per linked match: forecasts 2, schedule about 1 per check, form/head-to-head 3 once a day.
- Background jobs (`BSD_AUTO_RESULTS`, `BSD_AUTO_NEWS`, `BSD_AUTO_ODDS`, default on) run about every 20 minutes
  for the monitored round's linked matches: news and odds more often as kickoff nears, odds on BSD's own refresh
  schedule.
- `BSD_MOCK=1` serves built-in sample responses so the dashboard can be tried without spending a request.
- All of this is descriptive. Nothing here has been shown to predict results.

## "Why is this game hard to call?": Ask AI and the copy prompt

Open a match: the **Why this game is hard to call** panel answers from three things only: **team news, performances and form**. No market figure
goes in (no Pinnacle price, handicap, steam move, favourite reading, consensus or Polymarket: they are on the dashboard already). `build_pack` does not
read those tables, sentences about odds or betting are cut from the articles before the model reads them, and from its answer (`strip_market`).

- **Ask AI** (needs `TAVILY_API_KEY` and `GROQ_API_KEY`) is a background run of 2-4 minutes; most of that is waiting for Groq's free limit of 8,000 tokens a minute:
  1. BSD data is brought up to date: table, schedule and absence list if older than 3 hours; the last-five detail if missing or older than 12 (about 40 requests the first time);
  2. 7 searches: one match preview and three **per club** (its team news in its country's language, the same on that country's national outlets, and recent match reports).
     Each club has its own quota of articles, so one cannot crowd out the other. The outlets and local words are in `app/local_media.py` (from general knowledge, not checked against each site). Tips sites and bookmaker blogs are excluded;
  3. up to 4 articles **per club** are read in full;
  4. one model call **per club** takes notes, checks BSD's absence list against the articles (confirmed / reported / sources disagree) and names up to 2 follow-up searches;
  5. a last call writes the verdict: how hard the match is to call, 2-4 reasons with the result each keeps alive, team news for each side, how they are playing, what is still unknown.
     When one side is ahead on every record it is told to say "fairly clear" and not to force doubt.
  Cost: up to 13 Tavily credits (of 1,000 a month), 3-4 Groq requests and about 14,000-20,000 tokens (of 200,000 a day).
- **More negatively affected** (right under the verdict): which team has more against it going into the match, or that it is about equal, and why. The tool first compares five things (`burdens`): season minutes lost to
  absentees (with and without the doubtful ones), rest, points from the last five, the home side's home run against the visitors' away run, and xG created minus allowed; small differences count as level. BSD's
  absence list is corrected with what the articles confirm (`article_changes`: a squad player out, or a listed one back, cited and without doubt). The AI follows that balance and explains it. It may name the
  other team only for cited news that the comparison does not have; otherwise the answer is sent back once and then carries a warning. A close balance is marked **(slightly)**. If the AI names no team, the tool's
  own line takes its place. The comparison is printed under the verdict (**What weighs on each team**). It describes what hurts a team and has not been tested as a prediction.
- **Why the bookie may see a tough bet** (under the line about the affected team): the one factor the bookie is probably relying on, what most people will see in the match at first sight and what they are likely to
  miss. The tool finds the factors first (`tough_factors`, strongest first): evenly matched teams, absences in the stronger team, doubt over key players, results that mislead (goals against xG), home advantage
  against the better team or strong visitors, teams that draw often, tight games, rotation risk. The AI must use the strongest, or cite news for another one; when only weak ones exist it says "no clear factor". The
  list is printed as **What makes it a tough bet**. Nobody outside knows why a bookie chooses a match, so this is a reading of the data, and the strengths are the tool's own judgement, not checked against past
  rounds. This is the only part that may name the bookie or the jackpot; sentences with odds or prices are still removed from it (`strip_answer`).
- **Team stats in the question** (`add_performance`): season xG created and allowed with the place in the league, recent averages at home (home side) or away (visitors), points against teams above and below it in the
  table, and the xG of every game in the form lists. The small model misread a table of numbers in live runs (a per-game figure against a five-game total, the wrong side ahead on xG), so the code does the reading: it gets
  sentences such as "18 goals from chances worth 24.6 xG, fewer than its chances were worth" and ready-made points that already name the result each keeps alive (`performance_points`). The same sentences are printed
  under the verdict (**Results against chances**). **Copy Gemini prompt** gets the numbers as well. Up to about 25 BSD requests the first time, then from memory for hours; no new table, only the answer's text grows a little.
  **Copy round prompt** is unchanged (a full round would cost hundreds of requests). Without xG for a league the run goes on as before.
- **Written by code, not by the model**, and shown under the verdict: the full list of absentees (status, position, share of the team's minutes, goals + assists, rating, and which articles name
  them), and each side's **last five overall and last five at home (home side) or away (visitors)**, game by game: opponent and strength, who scored first, when the winner came, margin, penalties, red cards and VAR.
  How a game was decided is left out when BSD's goal list does not add up to the final score.
- **Checks on the model's answer**, each added because a live run got it wrong: bullets about a player of the other club are removed (squads come from BSD); an absence of someone who is not in the club's
  current squad data, or that is neither on BSD's list nor cited, is taken out and named in a note; an absence only the press reports says so; old articles that a site re-dated are dropped when they name fewer than
  two current players and not the current coach; season statistics, scores, shares, decimals or added-up totals found in no source, 'all / both / three of the last five by one goal' claims that the game list contradicts, the wrong side said to lead on xG, 'more / fewer goals than its chances' the wrong way round, 'the highest of any team' found in no source, and reasons the wrong way round (a side's own absentee "keeping its win alive"), cause one rewrite, and a visible warning if they remain.
- **Copy Gemini prompt** (and **Copy round prompt** for every match of the round) puts the same data and question on your clipboard for Gemini or any chat that can search the web. No key is needed and nothing is sent from the server.
- One answer is stored per match; a new one replaces it. Answers from the earlier, price-based version are not shown.
- Caps (`TAVILY_MONTHLY_CAP` 900, `GROQ_DAILY_CAP` 80, `GROQ_DAILY_TOKENS` 170,000) sit under the free allowances, a click is refused before anything is spent if either is short, and a rejected key switches that provider off until the server restarts.
- Limits: BSD's absence list can be incomplete or late; opponent strength is today's rating and position, not the one on the day; the model can still misread an article, so check the linked source. A match that is not linked to BSD has no
  game-by-game form and the panel says so. It makes no pick and nothing here has been shown to predict results.
- Data terms: Tavily receives search queries made of team names and the competition; Groq receives the facts
  and snippets. Groq's data page says inference requests are not retained by default (it may log inputs and outputs
  for up to 30 days to troubleshoot or investigate abuse, which can be turned off in its data settings). Tavily's
  terms have not been read. The BSD data in the prompt stays within BSD's license (own use, not redistributed).

## Pinnacle league ids

The Discovery panel's league list is the `saved_leagues` table. The 73 soccer leagues Pinnacle's guest API listed with matches posted on 2026-12-22 (`app/pinnacle_leagues.py`) are saved
once, at the first start after this was added (a flag in `app_settings` stops them being re-added, so leagues you remove stay removed; names you gave to existing ones are kept).
**Add all Pinnacle leagues** in the Discovery panel reads Pinnacle's current list and saves every league that is missing (only leagues with matches posted; Pinnacle's thousands of
empty and special-market entries such as "Corners" and "Bookings" are not added). Saving a league only makes it tickable in Discovery; it does not start polling anything.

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

## Password and app

**Password.** Set `APP_PASSWORD` as a Railway variable (10 characters or more). From then on every page, API call, download and the
live connection needs a signed-in device (`app/auth.py`); only the sign-in page, `/healthz`, the manifest, the icons and the font are
open, and a route added later is closed by default. Without the variable the tool is open to anyone with the link, and a red bar says so.

- A device stays signed in for 90 days, renewed while it is in use. Nothing is stored in the database: the device holds a signed cookie.
- **Changing `APP_PASSWORD` signs every device out.** Use that for a lost phone; *Settings > Sign out* only signs out the device in hand.
- Eight wrong passwords from one address within 15 minutes (60 in total) make the sign-in page wait. Signed-in devices are not affected.
- If Railway has a health check path, it must be `/healthz`: `/` answers with a redirect to the sign-in page.

**App.** Chrome on Android: *Install app* (top bar or Settings) or ⋮ > *Install app*. Chrome or Edge on a computer: the install icon in the
address bar. iPhone: Safari > Share > *Add to Home Screen* (it asks for the password once more there). Updates arrive with each Railway deploy.

- `frontend/sw.js` keeps the screens (page, styles, scripts, font) on the device. It never keeps odds or any other data: without a connection
  the app opens, says so, and loads by itself when the server is back. Numbers already on screen stay, with the time they are from.
- `main.py` derives the version from the files themselves, so there is no `?v=` to raise by hand.
- The chart library (Apache-2.0) and the font (OFL) are served from `frontend/`; the page contacts no other website.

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
