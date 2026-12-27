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
  each pick's odds, points, % of stake and share, latest and open. "How to read this chart" explains every line with a worked example from the match. A last block compares the total margin of the three markets in one chart and one table. Descriptive only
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

## "Why is this game hard to bet on?": copy prompt and Ask AI

Open a match: the **Why this game is hard to bet on** panel gathers everything the tool knows about it (Pinnacle's
fair probabilities and their moves, the Asian handicap, steam moves, the favourite reading, the BSD consensus /
goals model / Polymarket views with their gaps to Pinnacle, schedule alerts, form, head-to-head, team news and
lineups) into one text. The "retrieval" is plain database queries; there is no index or vector store.

- **Copy Gemini prompt** (and **Copy round prompt** in the round bar, one prompt for every match of the round):
  puts the data plus the question on your clipboard, to paste into Gemini or any chat that can search the web.
  Nothing is sent from the server and no key is needed. This is the route that gets live web context for free:
  Google's own pages (checked Dec 2026) say Search grounding is not available on the Gemini API's free tier.
- **Ask AI** (optional) is a research run, started by a click and followed on the page (1-2 minutes, because Groq's free limit is 8,000 tokens a
  minute and the second model call has to wait for the window):
  1. 6 web searches with Tavily: an English match preview; for each club a search in **its country's language with Tavily's country and language boost**
     and a search limited to **that country's national outlets** (`app/local_media.py`: 21 countries, with local-language words for injuries, suspensions, probable
     lineups and press conference; the league name gives the country; an unknown country falls back to English and the generic `AI_PREFERRED_DOMAINS`); and one on stakes / rotation;
  2. the 6 most useful pages (preferred / national outlets first, both teams named, recent, no video, at most 2 a site) are read in full through Tavily's extract;
  3. a first model call takes team-tagged notes (full XIs when an article has one; foreign-language articles are read in their language and noted in English) and names up
     to 3 follow-up searches;
  4. the follow-up searches run (up to 3 credits);
  5. a second model call writes a **short verdict** (at most about 380 words, so it is not cut off by the model's length limit; if it is cut off it is written once more with
     lighter reasoning, and a visible warning appears if it still is): **Verdict**; **Why it is hard to bet on** (3-5 ranked reasons, each with its evidence and the outcome it keeps
     live: home / draw / away); **What the price says** (what Pinnacle's fair prices and the other views imply and why a jackpot compiler would want such a match: the tool does not know
     how the bookmaker chooses jackpot matches, so this is labelled inference from the price shape, the market disagreement and the news uncertainty); **Team news that matters**;
     **Check before kickoff**. The tool also computes **uncertainty signals** itself and puts them in the data both prompts carry: price shape (favourite probability, gap, draw price,
     a 0-1 outcome-uncertainty figure), a level or tight opening handicap (39% of the 115 matches in this tool's history opened level), movement, market views disagreeing, key absences
     (regulars with at least half the team's minutes), lineups only predicted, and rest / cup congestion. These are descriptive labels, not validated predictors. The longer per-team
     research file is what the copy-able Gemini prompt asks for (Gemini has no such length limit), now ending with the same verdict.
  Cost: about 12 Tavily credits (of 1,000 a month), 2 Groq requests and 10-12K tokens (of 200,000 a day). The team news is refreshed first if older than 3 hours.
  The answer, its notes and sources are stored per match, **one answer per match**: saving a new one deletes the older ones for that match (and the server deletes any extra
  ones left over at startup), so storage stays at one small row per match however often you click.
  Needs `TAVILY_API_KEY` and `GROQ_API_KEY`; caps (`TAVILY_MONTHLY_CAP` 900, `GROQ_DAILY_CAP` 80, `GROQ_DAILY_TOKENS` 170,000) sit under the free allowances, every call is recorded
  in `ai_usage_log`, nothing is retried except one automatic retry with lighter reasoning if the model returns an empty reply, the run paces itself under Groq's per-minute token limit
  instead of failing, and a rejected key (401/403) switches that provider off until the server restarts. A click is refused before any credit is spent if either allowance is short.
- **The per-game form and absentee numbers come from BSD, not from a model** (so both the copy-able prompts and Ask AI start from exact figures):
  for each team the last five games in all competitions and the last five at the relevant venue (home games for the home side, away games for the visitors), each with the
  opponent's rank and a stronger / similar / weaker label (BSD's team rating **today**, history is a paid add-on, so a proxy), the goals with minutes (90+5'), penalties and own goals,
  who scored first, red cards for either side, penalties scored or missed, and VAR decisions (penalty given / refused, goal disallowed, card upgraded; BSD marks the player's side, not who
  benefited, so they are stated neutrally); and for every absent player his share of the team's minutes this season, goals + assists, average rating and its rank among regulars
  (the whole squad's season stats come from one request). First read about 30 BSD requests a match (the finished games' incident lists are kept for good, so later reads are cheap);
  refreshed daily. Whether a refereeing decision was right is not in the data: Gemini / Ask AI are asked to check match reports for controversy.
- **What a live run found and the guards added**: BSD lists incidents newest first (the first version read a 0-3 defeat as two goals scored; fixed by sorting into playing order, with
  a test); with no absence list the model invented minutes and ratings for absentees ("season data from FACTS") and added positions and first names, so the model is told when there
  are no absentee stats, season numbers may only be copied from the tool's lines, positions / first names / "derby" must come from the data or a source, and an answer that quotes
  minutes or ratings found nowhere in the tool's data gets a visible warning. The outlet lists in `local_media.py` are from general knowledge and have not been checked against each site.
- **Stakes, schedule and conditions from BSD** (also in the copy-able prompts): round, derby flag, travel distance, forecast
  weather, pitch, both coaches' style, the league table (position, points, goal difference, form, zone), each team's last
  results and next fixtures with the rest days and any other competition (a cup tie or European game), and the referee's
  card and goal averages. About 7 BSD requests a match once a day (the table is shared by the league for 6 hours); Ask AI
  refreshes it first if it is older than 3 hours.
- Checked live (Dec 2026, one real Liverpool v Tottenham run with synthetic tool data): 4 searches, 1 model request,
  about 3,600 tokens, Groq accepted `reasoning_effort: low`. Findings that shaped the code: Tavily returned its own
  company-profile pages and social posts as noise (now excluded), dates arrived in RFC 2822 form (now shown as
  YYYY-MM-DD), results that name neither team are dropped, the model wrote citations as 【5】 (now normalised to [5]),
  and it once attributed a claim to the wrong source number, so the numbered source list is there to be checked.
  The single-pass version was shallow (about 700 characters a source, one search pass, and it restated the data); the research
  run above was added after that. Live runs of it found, and the prompts now guard against: notes cut off (the follow-up list
  now comes first), a player attributed to the wrong team (notes are team-tagged), placeholder lineups, unsupported tactical
  commentary, and medium reasoning using the whole token allowance on reasoning in the notes step (it uses low there).
  A small model still adds some unsupported colour and mixes up dates between runs, so treat the brief as a lead sheet and
  check the sources for anything that matters.
- What it does and does not do: it explains the situation and the uncertainty (what the price reflects, form,
  injuries and likely lineup, stakes, rotation, venue, where sources disagree). It makes no pick and nothing here
  has been shown to predict results. The model can misread a snippet; search snippets can be old (dates are shown,
  and the prompt tells the model to flag items older than a week). Check the sources.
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
