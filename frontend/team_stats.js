// Team stats panel: averages split by venue and opponent strength, league table with xG, ratings, season player totals,
// and one match's full statistics with a shot map. Everything is read from BSD through /api/bsd/stats/* when a tab is opened.
// Loaded before app.js; uses its helpers (bsdCall, escapeHtml, loadBsdStatus) only once the page is running.

const ST_SPLITS = [["overall", "Overall"], ["home", "Home"], ["away", "Away"], ["vs_stronger", "vs stronger"], ["vs_weaker", "vs weaker"]];
const ST_KEY_STATS = ["expected_goals", "total_shots", "shots_on_target", "big_chances", "touches_in_penalty_area", "ball_possession", "pass_accuracy_pct", "corner_kicks", "goalkeeper_saves", "fouls", "yellow_cards"];
const ST_COLOR = { home: "#00794a", away: "#c42e08" }; // same as the charts

// what the user picked last stays while they move between matches; the match-specific part is reset on opening one
const stState = { id: null, tab: "team", last: 10, league: true, group: "Key stats", side: "home", view: "Summary", sort: "minutes", desc: true, eventId: null, period: "match", run: 0 };
let stObserver = null;

const stNum = (v, d = 2) => (v === null || v === undefined ? "—" : Number(v).toFixed(d));
const stInt = (v) => (v === null || v === undefined ? "—" : String(v));
const stSigned = (v, d) => (v === null || v === undefined ? "—" : `${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v).toFixed(d)}`);
const stDot = (side) => `<span class="dot" style="background:${ST_COLOR[side]}"></span>`;
const stDay = (iso) => (iso ? new Date(iso).toLocaleDateString([], { day: "numeric", month: "short", year: "numeric" }) : "");
// three-letter names for narrow screens (the full ones are in the legend), e.g. FUL and ARS; told apart if they would be the same
const stShort = (home, away) => {
  const cut = (n) => n.replace(/^(fc|afc|sc|ac|as|cf|cd|1\.|sv|vfl|vfb|rb|real)\s+/i, "").replace(/[^\p{L}\p{N}]/gu, "").slice(0, 3).toUpperCase();
  const [h, a] = [cut(home), cut(away)];
  return h === a ? { home: `${h} H`, away: `${a} A` } : { home: h, away: a };
};
const stSeg = (name, items, current, label) =>
  `<div class="seg" role="group" aria-label="${label}">${items.map(([v, t]) => `<button class="btn btn-sm" data-${name}="${escapeHtml(v)}" aria-pressed="${v === current}">${escapeHtml(t)}</button>`).join("")}</div>`;

function renderStatsPanel(matchupId) {
  const sec = document.getElementById("dd-stats");
  const body = document.getElementById("stats-body");
  if (stObserver) stObserver.disconnect();
  stState.run++; // answers still on their way belong to the previous match
  if (!bsdStatus || !bsdStatus.configured) {
    sec.classList.add("hidden");
    return;
  }
  stState.id = matchupId;
  stState.eventId = null;
  stState.period = "match";
  sec.classList.remove("hidden");
  stMarkTab();
  body.innerHTML = `<p class="dim small">Loading when you scroll here…</p>`;
  // read only when the panel comes into view, so opening a match for its charts costs no requests
  stObserver = new IntersectionObserver((entries) => {
    if (!entries.some((e) => e.isIntersecting)) return;
    stObserver.disconnect();
    stLoad();
  }, { rootMargin: "150px" });
  stObserver.observe(body);
}

function stMarkTab() {
  document.querySelectorAll("#stats-tabs [data-tab]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.tab === stState.tab)));
}

document.getElementById("stats-tabs").addEventListener("click", (e) => {
  const b = e.target.closest("[data-tab]");
  if (!b || !stState.id) return;
  if (stObserver) stObserver.disconnect();
  stState.tab = b.dataset.tab;
  stMarkTab();
  stLoad();
});

const ST_LOADERS = {
  team: () => bsdCall(`/bsd/stats/team?matchup_id=${stState.id}&last=${stState.last}&league_only=${stState.league}`),
  table: () => bsdCall(`/bsd/stats/table?matchup_id=${stState.id}`),
  ratings: () => bsdCall(`/bsd/stats/ratings?matchup_id=${stState.id}`),
  players: () => bsdCall(`/bsd/stats/players?matchup_id=${stState.id}&side=${stState.side}`),
  match: async () => {
    const list = await bsdCall(`/bsd/stats/matches?matchup_id=${stState.id}`);
    const games = [list.this_match, ...list.teams.home.games, ...list.teams.away.games].filter(Boolean);
    const pick = games.find((g) => g.event_id === stState.eventId) || games[0];
    if (!pick) return { list, data: null };
    stState.eventId = pick.event_id;
    return { list, data: await bsdCall(`/bsd/stats/match?matchup_id=${stState.id}&event_id=${pick.event_id}`) };
  },
};

async function stLoad() {
  const body = document.getElementById("stats-body");
  const run = ++stState.run;
  const tab = stState.tab;
  // keep the old content in place (dimmed) while a changed setting loads, so the page does not jump
  if (body.dataset.tab === `${stState.id}:${tab}`) body.classList.add("is-loading");
  else body.innerHTML = `<p class="dim small">Reading from BSD…</p>`;
  try {
    const d = await ST_LOADERS[tab]();
    if (run !== stState.run) return;
    ST_RENDER[tab](body, d);
    body.dataset.tab = `${stState.id}:${tab}`;
  } catch (err) {
    if (run !== stState.run) return;
    delete body.dataset.tab;
    const unlinked = /link the match/i.test(err.message);
    body.innerHTML = unlinked
      ? `<p class="dim small">Link this match to a BSD event first (see the BSD line under the title).</p>`
      : `<p class="small">Could not read this from BSD: ${escapeHtml(err.message)}</p><button class="btn btn-sm" id="stats-retry">Try again</button>`;
    const retry = document.getElementById("stats-retry");
    if (retry) retry.onclick = stLoad;
  } finally {
    if (run === stState.run) body.classList.remove("is-loading");
  }
  loadBsdStatus();
}

// ------------------------------------------------------------------------------------------ averages
function stTeamRows(d) {
  const per = (k) => (s) => (s.matches ? stNum(s[k] / s.matches) : "—");
  const results = {
    games: ["Games in the window", (s) => stInt(s.matches)],
    wdl: ["Won-drawn-lost", (s) => (s.matches ? `${s.won}-${s.drawn}-${s.lost}` : "—")],
    form: ["Results, latest first", (s) => (s.form ? `<span class="st-form">${escapeHtml(s.form)}</span>` : "—")],
    ppm: ["Points per game", (s) => stNum(s.points_per_match)],
    gf: ["Goals scored per game", per("goals_for")],
    ga: ["Goals conceded per game", per("goals_against")],
  };
  const res = (k) => ({ label: results[k][0], cell: results[k][1] });
  const isPct = (x) => x.kind === "pct" || x.kind === "ratio";
  const stat = (x) => ({
    label: x.label + (isPct(x) ? " (%)" : "") + (x.key === "expected_goals" && (d.teams.home.xg_estimated || d.teams.away.xg_estimated) ? " (estimated by BSD)" : ""),
    cell: (s) => {
      const v = s.stats[x.key];
      if (!v) return "—";
      return `${stNum(v[0])}${v[1] < s.matches ? `<span class="st-n">${v[1]} of ${s.matches}</span>` : ""}`;
    },
  });
  const all = d.groups.flatMap((g) => g.stats);
  const groups = { "Key stats": [res("games"), res("wdl"), res("ppm"), res("gf"), res("ga"), ...ST_KEY_STATS.map((k) => all.find((x) => x.key === k)).filter(Boolean).map(stat)], Results: Object.keys(results).map(res) };
  d.groups.forEach((g) => (groups[g.title] = g.stats.map(stat)));
  return groups;
}

function stRenderTeam(body, d) {
  const groups = stTeamRows(d);
  if (!groups[stState.group]) stState.group = "Key stats";
  const line = (side) => {
    const t = d.teams[side];
    const n = t.splits.overall.matches;
    return `<span class="swatch">${stDot(side)}<strong>${escapeHtml(t.name)}</strong> ${n ? `last ${n} ${d.league_only ? "league " : ""}game${n === 1 ? "" : "s"}, ${stDay(t.from)} to ${stDay(t.to)}` : "no finished games found"}</span>`;
  };
  const venue = { home: "home", away: "away" }; // the split that matches this fixture, per side
  const short = stShort(d.teams.home.name, d.teams.away.name);
  const rows = groups[stState.group]
    .map((r) => {
      const team = (side, first) =>
        `<tr class="st-${side}">${first ? `<th rowspan="2" scope="rowgroup" class="st-stat">${r.label}</th>` : ""}<td class="st-team">${stDot(side)}<span class="st-full">${escapeHtml(d.teams[side].name)}</span><abbr title="${escapeHtml(d.teams[side].name)}">${escapeHtml(short[side])}</abbr></td>` +
        ST_SPLITS.map(([k]) => `<td class="odds-num${venue[side] === k ? " st-venue" : ""}">${r.cell(d.teams[side].splits[k])}</td>`).join("") + "</tr>";
      return `<tbody><tr class="st-label"><th colspan="6">${r.label}</th></tr>${team("home", true)}${team("away", false)}</tbody>`;
    })
    .join("");
  const notes = [
    "Each number is the average per game in that column; the shaded column is the one that fits this match (the home side at home, the visitors away).",
    "“vs stronger” and “vs weaker” are BSD's split: opponents placed above or below the team in today's table. A team at the very top has no stronger opponents and one at the bottom no weaker ones, so that column stays empty.",
    "A small “8 of 10” means BSD had that statistic for only 8 of the 10 games, and the average covers those. Rare events such as errors or big saves may be reported only in games where they happened, which makes their average look high.",
  ];
  if (d.groups.some((g) => g.stats.some((s) => s.kind === "ratio"))) notes.push("Crosses, long balls, dribbles, ground and aerial duels and final-third passes are success rates, not counts.");
  if (d.before_kickoff) notes.push("This match has kicked off, so only games before it are counted.");
  body.innerHTML = `
    <div class="st-controls">
      <label>Games <select id="st-last">${[5, 10, 20, 40].map((n) => `<option value="${n}"${n === stState.last ? " selected" : ""}>last ${n}</option>`).join("")}</select></label>
      <label>Competitions <select id="st-league"><option value="1"${stState.league ? " selected" : ""}>League only</option><option value=""${stState.league ? "" : " selected"}>All competitions</option></select></label>
    </div>
    <div class="chart-legend">${line("home")}${line("away")}</div>
    ${stSeg("group", Object.keys(groups).map((g) => [g, g]), stState.group, "Statistics")}
    <div class="st-wrap"><table class="st-table st-team-table"><thead><tr><th class="st-stat">Statistic</th><th>Team</th>${ST_SPLITS.map(([, t]) => `<th class="odds-num">${t}</th>`).join("")}</tr></thead>${rows}</table></div>
    <details class="st-notes small"><summary>How to read these numbers</summary><ul>${notes.map((n) => `<li>${n}</li>`).join("")}</ul></details>`;
  body.querySelector("#st-last").onchange = (e) => { stState.last = Number(e.target.value); stLoad(); };
  body.querySelector("#st-league").onchange = (e) => { stState.league = Boolean(e.target.value); stLoad(); };
  body.querySelectorAll("[data-group]").forEach((b) => (b.onclick = () => { stState.group = b.dataset.group; stRenderTeam(body, d); body.querySelector(`[data-group="${CSS.escape(stState.group)}"]`).focus({ preventScroll: true }); }));
}

// ------------------------------------------------------------------------------------------ league table
const stNarrow = () => window.matchMedia("(max-width: 760px)").matches;
const stSwipe = `<p class="st-swipe dim">Swipe the table sideways for more columns.</p>`;
const stSide = (ids, teamId) => (teamId === ids.home ? "home" : teamId === ids.away ? "away" : null);

function stRenderTable(body, d) {
  if (!d.tables.length) {
    body.innerHTML = `<p class="dim small">BSD has no league table for this match.</p>`;
    return;
  }
  const phone = stNarrow(); // points and xG come first there, so they show without scrolling
  body.innerHTML = d.tables
    .map((t) => {
      const partial = t.rows.some((r) => r.xg_games !== null && r.xg_games !== undefined && r.xg_games < r.played);
      let group = null;
      const rows = t.rows
        .map((r) => {
          const side = stSide(d.team_ids, r.team_id);
          const head = r.group && r.group !== group ? `<tr class="st-group"><th colspan="15">${escapeHtml(r.group)}</th></tr>` : "";
          group = r.group;
          const num = (v) => `<td class="odds-num">${v}</td>`;
          const pts = num(`<strong>${stInt(r.points)}</strong>`);
          const wdl = [r.won, r.drawn, r.lost].map((v) => num(stInt(v))).join("");
          const goals = num(stInt(r.gf)) + num(stInt(r.ga)) + num(stSigned(r.gd, 0));
          const xg = `<td class="odds-num st-xg">${stNum(r.xgf, 1)}</td><td class="odds-num st-xg">${stNum(r.xga, 1)}${partial && r.xg_games !== null && r.xg_games < r.played ? `<span class="st-n">${r.xg_games} games</span>` : ""}</td><td class="odds-num st-xg">${stSigned(r.xgd, 1)}</td>`;
          return `${head}<tr class="${side ? "st-ours" : ""}"><td class="st-pos">${stInt(r.position)}</td><td class="st-name">${side ? stDot(side) : ""}${escapeHtml(r.team)}</td>${num(stInt(r.played))}` +
            (phone ? pts + xg + goals + wdl : wdl + goals + pts + xg) +
            `<td><span class="st-form">${escapeHtml(r.form || "")}</span></td><td class="st-zone">${escapeHtml(r.zone || "")}</td></tr>`;
        })
        .join("");
      const h = (txt, title) => `<th class="odds-num" title="${title}">${txt}</th>`;
      const hWdl = h("W", "Won") + h("D", "Drawn") + h("L", "Lost");
      const hGoals = h("GF", "Goals for") + h("GA", "Goals against") + h("GD", "Goal difference");
      const hPts = h("Pts", "Points");
      const hXg = h("xG for", "Expected goals for, whole season") + h("xG against", "Expected goals against, whole season") + h("xG diff", "xG for minus xG against");
      return `<h4>${escapeHtml(t.season && t.league && t.season.includes(t.league) ? t.season : [t.league, t.season].filter(Boolean).join(" · "))}</h4>${stSwipe}<div class="st-wrap"><table class="st-table st-league"><thead><tr><th class="st-pos">#</th><th class="st-name">Team</th>` +
        h("P", "Played") + (phone ? hPts + hXg + hGoals + hWdl : hWdl + hGoals + hPts + hXg) + `<th>Form</th><th>Zone</th></tr></thead><tbody>${rows}</tbody></table></div>`;
    })
    .join("") + `<p class="dim small">xG columns are season totals. A team whose goals are far above its xG has finished better than its chances suggest, and the other way round. In some leagues BSD estimates xG itself instead of using a measured value.</p>`;
}

// ------------------------------------------------------------------------------------------ ratings
function stRenderRatings(body, d) {
  const { home, away } = d.teams;
  if (!home && !away) {
    body.innerHTML = `<p class="dim small">BSD does not rate these teams.</p>`;
    return;
  }
  const name = (s) => escapeHtml((d.teams[s] && d.teams[s].name) || (s === "home" ? "Home team" : "Away team"));
  const row = (label, help, fn) => `<tr><th scope="row">${label}<span class="st-help">${help}</span></th>${[home, away].map((t) => `<td class="odds-num"><strong>${t ? fn(t) : "—"}</strong></td>`).join("")}</tr>`;
  const list = (l) =>
    `<h4>${escapeHtml(l.league || "League")}</h4><div class="st-wrap"><table class="st-table"><thead><tr><th class="st-pos">#</th><th class="st-name">Team</th><th class="odds-num">Attack</th><th class="odds-num">Defence</th><th class="odds-num">Overall</th><th class="odds-num">Global</th></tr></thead><tbody>` +
    l.rows.map((r) => { const s = stSide(d.team_ids, r.team_id); return `<tr class="${s ? "st-ours" : ""}"><td class="st-pos">${stInt(r.rank)}</td><td class="st-name">${s ? stDot(s) : ""}${escapeHtml(r.team)}</td><td class="odds-num">${stNum(r.attack, 3)}</td><td class="odds-num">${stNum(r.defence, 3)}</td><td class="odds-num">${stSigned(r.rating, 3)}</td><td class="odds-num">${stNum(r.global_rating, 0)}</td></tr>`; }).join("") +
    `</tbody></table></div>`;
  body.innerHTML = `
    <table class="st-table st-compare"><thead><tr><th>Rating</th><th class="odds-num">${stDot("home")}${name("home")}</th><th class="odds-num">${stDot("away")}${name("away")}</th></tr></thead><tbody>
      ${row("Attack", "1.000 is the league average; higher is better", (t) => stNum(t.attack, 3))}
      ${row("Defence", "1.000 is the league average; <strong>lower</strong> is better", (t) => stNum(t.defence, 3))}
      ${row("Overall strength", "goals scored minus conceded, expected against an average team in its league on neutral ground", (t) => stSigned(t.rating, 3))}
      ${row("Expected to score", "per game against that average opponent", (t) => stNum(t.goals_for, 3))}
      ${row("Expected to concede", "per game against that average opponent", (t) => stNum(t.goals_against, 3))}
      ${row("Rank in league", "", (t) => (t.rank ? `${t.rank} of ${stInt(t.of)}${home && away && home.league !== away.league && t.league ? `<span class="st-n">${escapeHtml(t.league)}</span>` : ""}` : "—"))}
      ${row("Global rating", "one scale for all clubs; 1500 is an average club", (t) => stNum(t.global_rating, 0))}
      ${row("Global rank", "", (t) => (t.global_rank ? stInt(t.global_rank) : "—"))}
      ${row("Games behind the rating", "recent games weigh more, so this is not a whole number", (t) => stNum(t.matches, 1))}
    </tbody></table>
    <p class="dim small">From the model behind BSD's forecasts. Attack, defence and overall compare a team with its own league, so they are only comparable between teams of the same league; the global rating is comparable across leagues.</p>
    ${d.leagues.length ? `<details class="st-notes"><summary class="small">Ratings of every team in the league</summary>${d.leagues.map(list).join("")}</details>` : ""}`;
}

// ------------------------------------------------------------------------------------------ players
const ST_PLAYER_VIEWS = {
  Summary: ["matches", "minutes", "avg_rating", "goals", "goal_assist", "expected_goals", "expected_assists", "total_shots", "key_pass", "yellow_card", "red_card"],
  Shooting: ["goals", "expected_goals", "expected_goals_on_target", "total_shots", "shots_on_target", "blocked_scoring_attempt", "hit_woodwork", "big_chance_missed", "penalty_won", "penalty_miss", "total_offside"],
  Passing: ["goal_assist", "expected_assists", "key_pass", "big_chance_created", "total_pass", "accurate_pass", "total_long_balls", "accurate_long_balls", "total_cross", "accurate_cross", "total_opposition_half_passes", "accurate_opposition_half_passes", "total_own_half_passes", "accurate_own_half_passes"],
  "On the ball": ["touches", "total_contest", "won_contest", "was_fouled", "possession_lost", "dispossessed", "unsuccessful_touch", "ball_carries_count", "progressive_ball_carries_count", "total_progression", "total_ball_carries_distance", "total_progressive_ball_carries_distance"],
  Defending: ["total_tackle", "won_tackle", "interception", "total_clearance", "ball_recovery", "outfielder_block", "duel_won", "duel_lost", "aerial_won", "aerial_lost", "challenge_lost", "last_man_tackle", "clearance_off_line", "error_lead_to_a_shot", "error_lead_to_a_goal", "penalty_conceded", "fouls"],
  Goalkeeping: ["matches", "minutes", "saves", "saved_shots_from_inside_the_box", "goals_conceded", "goals_prevented", "keeper_save_value", "high_claims", "good_high_claim", "punches", "total_keeper_sweeper", "accurate_keeper_sweeper", "penalty_faced", "penalty_save"],
};
const ST_PLAYER_LABELS = {
  matches: "In squad", minutes: "Minutes", avg_rating: "Rating", goals: "Goals", goal_assist: "Assists", expected_goals: "xG", expected_assists: "xA", total_shots: "Shots", key_pass: "Key passes",
  yellow_card: "Yellow cards", red_card: "Red cards", expected_goals_on_target: "xG on target", shots_on_target: "On target", blocked_scoring_attempt: "Blocked", hit_woodwork: "Woodwork", big_chance_missed: "Big chances missed",
  penalty_won: "Penalties won", penalty_miss: "Penalties missed", total_offside: "Offsides", big_chance_created: "Big chances created", total_pass: "Passes", accurate_pass: "Accurate passes", total_long_balls: "Long balls",
  accurate_long_balls: "Accurate long balls", total_cross: "Crosses", accurate_cross: "Accurate crosses", total_opposition_half_passes: "Passes, opponent half", accurate_opposition_half_passes: "Accurate, opponent half",
  total_own_half_passes: "Passes, own half", accurate_own_half_passes: "Accurate, own half", total_contest: "Dribbles tried", won_contest: "Dribbles won", was_fouled: "Fouled", unsuccessful_touch: "Bad touches",
  ball_carries_count: "Carries", progressive_ball_carries_count: "Progressive carries", total_progression: "Progression", total_ball_carries_distance: "Carry distance", total_progressive_ball_carries_distance: "Progressive distance",
  total_tackle: "Tackles", won_tackle: "Tackles won", interception: "Interceptions", total_clearance: "Clearances", ball_recovery: "Recoveries", outfielder_block: "Blocks", duel_won: "Duels won", duel_lost: "Duels lost",
  aerial_won: "Aerials won", aerial_lost: "Aerials lost", challenge_lost: "Dribbled past", last_man_tackle: "Last-man tackles", clearance_off_line: "Off the line", error_lead_to_a_shot: "Errors to shot",
  error_lead_to_a_goal: "Errors to goal", penalty_conceded: "Penalties given", saves: "Saves", saved_shots_from_inside_the_box: "Saves inside box", goals_conceded: "Goals conceded", goals_prevented: "Goals prevented",
  keeper_save_value: "Save value", high_claims: "High claims", good_high_claim: "Good claims", punches: "Punches", total_keeper_sweeper: "Sweeper actions", accurate_keeper_sweeper: "Good sweeper actions", penalty_faced: "Penalties faced", penalty_save: "Penalties saved",
};
const ST_PLAYER_DECIMALS = new Set(["avg_rating", "expected_goals", "expected_assists", "expected_goals_on_target", "goals_prevented", "keeper_save_value", "total_ball_carries_distance", "total_progressive_ball_carries_distance"]);
const stPlayerLabel = (k) => ST_PLAYER_LABELS[k] || k.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());

function stRenderPlayers(body, d) {
  const present = new Set(d.players.flatMap((p) => Object.keys(p)));
  present.delete("id");
  present.delete("name");
  const views = {};
  for (const [name, keys] of Object.entries(ST_PLAYER_VIEWS)) {
    const have = keys.filter((k) => present.has(k));
    if (have.length) views[name] = have;
  }
  const placed = new Set(Object.values(ST_PLAYER_VIEWS).flat());
  const extra = [...present].filter((k) => !placed.has(k)).sort(); // anything BSD adds later still shows up
  if (extra.length) views.More = extra;
  if (!views[stState.view]) stState.view = "Summary";
  const cols = views[stState.view] || [];
  // the chosen column if this view has it, else most minutes first
  const known = cols.includes(stState.sort) || stState.sort === "name";
  const sort = known ? stState.sort : "minutes";
  const desc = known ? stState.desc : true;
  let players = [...d.players];
  if (stState.view === "Goalkeeping") players = players.filter((p) => p.saves || p.high_claims || p.punches || p.total_keeper_sweeper || p.penalty_faced);
  players.sort((a, b) => (sort === "name" ? a.name.localeCompare(b.name) : (b[sort] ?? -1e9) - (a[sort] ?? -1e9)) * (desc ? 1 : -1));
  const head = (k, label, cls) => `<th class="${cls}" aria-sort="${k === sort ? (desc !== (k === "name") ? "descending" : "ascending") : "none"}"><button class="st-sort" data-sort="${k}">${escapeHtml(label)}${k === sort ? (desc ? " ▾" : " ▴") : ""}</button></th>`;
  body.innerHTML = `
    <div class="st-controls">${stSeg("squad", [["home", d.names.home], ["away", d.names.away]], stState.side, "Team")}</div>
    ${d.players.length ? "" : `<p class="dim small">BSD has no season statistics for this squad.</p>`}
    ${d.players.length ? `${stSeg("view", Object.keys(views).map((v) => [v, v]), stState.view, "Player statistics")}
    ${stSwipe}<div class="st-wrap"><table class="st-table st-players"><thead><tr>${head("name", "Player", "st-name")}${cols.map((k) => head(k, stPlayerLabel(k), "odds-num")).join("")}</tr></thead><tbody>${players
      .map((p) => `<tr><td class="st-name">${escapeHtml(p.name)}</td>${cols.map((k) => `<td class="odds-num">${p[k] === undefined || p[k] === null ? "—" : ST_PLAYER_DECIMALS.has(k) ? stNum(p[k]) : Number(p[k]).toLocaleString()}</td>`).join("")}</tr>`)
      .join("")}</tbody></table></div>
    <p class="dim small">Season totals in the team's league; the rating is an average. “In squad” is BSD's match count, which also includes games spent on the bench (that is why a player can have games but 0 minutes). Press a column title to sort by it.</p>` : ""}`;
  body.querySelectorAll("[data-squad]").forEach((b) => (b.onclick = () => { stState.side = b.dataset.squad; stLoad(); }));
  body.querySelectorAll("[data-view]").forEach((b) => (b.onclick = () => { stState.view = b.dataset.view; stRenderPlayers(body, d); }));
  body.querySelectorAll("[data-sort]").forEach((b) => (b.onclick = () => {
    const k = b.dataset.sort;
    stState.desc = sort === k ? !desc : true;
    stState.sort = k;
    const left = body.querySelector(".st-wrap").scrollLeft;
    stRenderPlayers(body, d);
    body.querySelector(".st-wrap").scrollLeft = left;
  }));
}

// ------------------------------------------------------------------------------------------ one match
const ST_OUTCOME = { goal: "Goal", save: "Saved", miss: "Off target", block: "Blocked", "blocked-off-line": "Blocked on the line", post: "Hit the woodwork" };
const stWords = (v) => (v ? String(v).replace(/-/g, " ") : "");
const stMinute = (s) => (s.minute === null || s.minute === undefined ? "?" : `${s.minute}${s.added ? `+${s.added}` : ""}'`);

function stShotText(s, game) {
  return `${stMinute(s)} ${s.player || "Unknown player"} (${s.home ? game.home : game.away}): ${s.own_goal ? "Own goal" : ST_OUTCOME[s.outcome] || stWords(s.outcome)}${s.xg !== null ? `, xG ${s.xg.toFixed(3)}${s.estimated ? " (estimated)" : ""}` : ""}${s.body ? `, ${stWords(s.body)}` : ""}${s.situation ? `, ${stWords(s.situation)}` : ""}`;
}

// half a pitch in metres (68 wide, 52.5 deep), goal at the top, as the attacking side sees it: its left wing is on the left
function stShotMap(shots, side, game) {
  const mine = shots.map((s, i) => ({ ...s, i })).filter((s) => s.home === (side === "home") && s.x !== null && s.y !== null);
  const color = ST_COLOR[side];
  const dots = mine
    .sort((a, b) => (b.xg || 0) - (a.xg || 0)) // small ones on top, so none is hidden
    .map((s) => {
      const cx = (s.y / 100) * 68, cy = Math.min((s.x / 100) * 105, 51.5), r = 0.75 + 2.6 * Math.sqrt(s.xg || 0);
      const fill = s.outcome === "goal" ? `fill="${color}"` : s.outcome === "save" ? `fill="${color}" fill-opacity="0.28"` : `fill="#ffffff" fill-opacity="0.75"`;
      // a white edge keeps two overlapping goals apart
      return `<circle class="st-shot" data-shot="${s.i}" cx="${cx.toFixed(2)}" cy="${cy.toFixed(2)}" r="${r.toFixed(2)}" ${fill} stroke="${s.outcome === "goal" ? "#ffffff" : color}" stroke-width="0.4"><title>${escapeHtml(stShotText(s, game))}</title></circle>`;
    })
    .join("");
  const goals = mine.filter((s) => s.outcome === "goal").length;
  const xg = mine.reduce((t, s) => t + (s.xg || 0), 0);
  return `<figure class="st-map"><figcaption>${stDot(side)}<strong>${escapeHtml(game[side])}</strong> ${mine.length} shot${mine.length === 1 ? "" : "s"}, ${goals} goal${goals === 1 ? "" : "s"}, xG of these shots ${xg.toFixed(2)}</figcaption>
    <svg viewBox="-1.5 -3.4 71 57.4" role="img" aria-label="${escapeHtml(`Shot map of ${game[side]}: ${mine.length} shots. Every shot is listed in the table below.`)}">
      <g fill="none" stroke="#9db0a6" stroke-width="0.3"><rect x="0" y="0" width="68" height="52.5" fill="#f4f7f5" /><rect x="13.84" y="0" width="40.32" height="16.5" /><rect x="24.84" y="0" width="18.32" height="5.5" />
      <path d="M26.7 16.5 A9.15 9.15 0 0 0 41.3 16.5" /><path d="M24.85 52.5 A9.15 9.15 0 0 1 43.15 52.5" /></g>
      <rect x="30.34" y="-2.2" width="7.32" height="2.2" fill="none" stroke="#14231b" stroke-width="0.45" /><circle cx="34" cy="11" r="0.35" fill="#9db0a6" />${dots}</svg></figure>`;
}

function stMatchValue(v, kind) {
  if (v === null || v === undefined) return "—";
  if (typeof v === "string") return escapeHtml(v);
  if (typeof v === "object") return `${v.won}/${v.total}${v.pct !== null ? ` <span class="dim">(${v.pct}%)</span>` : ""}`;
  return kind === "dec" ? v.toFixed(2) : `${Number.isInteger(v) ? v : v.toFixed(1)}${kind === "pct" || kind === "ratio" ? "%" : ""}`;
}

function stRenderMatch(body, { list, data }) {
  const opt = (g) => `<option value="${g.event_id}"${g.event_id === stState.eventId ? " selected" : ""}>${escapeHtml(`${stDay(g.date)}: ${g.home} ${g.home_score}-${g.away_score} ${g.away}`)}</option>`;
  const groupOf = (t) => (t.games.length ? `<optgroup label="${escapeHtml(t.name)}, latest games">${t.games.map(opt).join("")}</optgroup>` : "");
  if (!data) {
    body.innerHTML = `<p class="dim small">BSD has no finished games for these teams in the last 130 days.</p>`;
    return;
  }
  const game = data.game;
  const periods = [["match", "Whole match"], ["first_half", "First half"], ["second_half", "Second half"]].filter(([k]) => data.periods[k]);
  if (!data.periods[stState.period]) stState.period = "match";
  const P = data.periods[stState.period];
  const rows = P
    ? data.groups
        .map((g) => {
          const r = g.stats
            .filter((s) => P.home[s.key] !== undefined || P.away[s.key] !== undefined)
            .map((s) => `<tr><th scope="row">${escapeHtml(s.label)}</th><td class="odds-num">${stMatchValue(P.home[s.key], s.kind)}</td><td class="odds-num">${stMatchValue(P.away[s.key], s.kind)}</td></tr>`)
            .join("");
          return r ? `<tr class="st-group"><th colspan="3">${escapeHtml(g.title)}</th></tr>${r}` : "";
        })
        .join("")
    : "";
  const shotRows = data.shots
    .map((s) => `<tr><td>${stMinute(s)}</td><td class="st-name">${stDot(s.home ? "home" : "away")}${escapeHtml(s.player || "Unknown player")}</td><td>${s.own_goal ? "Own goal" : escapeHtml(ST_OUTCOME[s.outcome] || stWords(s.outcome))}</td><td class="odds-num">${s.xg !== null ? s.xg.toFixed(3) : "—"}${s.estimated ? "*" : ""}</td><td class="odds-num">${s.xgot !== null ? s.xgot.toFixed(3) : "—"}</td><td>${escapeHtml(stWords(s.situation))}</td><td>${escapeHtml(stWords(s.body))}</td></tr>`)
    .join("");
  const keyDot = (attrs) => `<svg class="st-key" viewBox="0 0 14 14" aria-hidden="true"><circle cx="7" cy="7" r="5.5" stroke="#43544b" stroke-width="1.5" ${attrs} /></svg>`;
  body.innerHTML = `
    <div class="st-controls"><label>Match <select id="st-event">${list.this_match ? `<optgroup label="This match">${opt(list.this_match)}</optgroup>` : ""}${groupOf(list.teams.home)}${groupOf(list.teams.away)}</select></label></div>
    <h4 class="st-score">${stDot("home")}${escapeHtml(game.home)} ${game.home_score}-${game.away_score}&ensp;${stDot("away")}${escapeHtml(game.away)}</h4>
    ${data.shots.length
      ? `<div class="chart-legend"><span class="swatch">${keyDot('fill="#43544b"')}Goal</span><span class="swatch">${keyDot('fill="#43544b" fill-opacity="0.28"')}Saved</span><span class="swatch">${keyDot('fill="#ffffff"')}Off target, blocked or woodwork</span><span class="swatch">Bigger circle = higher xG</span></div>
    <div class="st-maps">${stShotMap(data.shots, "home", game)}${stShotMap(data.shots, "away", game)}</div>
    <p id="st-shot-text" class="small st-shot-text">Press or point at a shot to see who took it.</p>
    <details class="st-notes"><summary class="small">List of all ${data.shots.length} shots</summary>${stSwipe}<div class="st-wrap"><table class="st-table st-shots"><thead><tr><th>Minute</th><th class="st-name">Player</th><th>Outcome</th><th class="odds-num">xG</th><th class="odds-num">xG on target</th><th>Situation</th><th>With</th></tr></thead><tbody>${shotRows}</tbody></table></div></details>
    ${data.xg_estimated ? `<p class="dim small">${data.shots.some((s) => s.estimated) ? "* xG marked with a star is" : "Some xG here is"} BSD's own estimate, not a measured value.</p>` : ""}`
      : `<p class="dim small">BSD has no shot map for this match.</p>`}
    ${rows
      ? `${periods.length > 1 ? stSeg("period", periods, stState.period, "Part of the match") : ""}
    <table class="st-table st-compare"><thead><tr><th>Statistic</th><th class="odds-num">${stDot("home")}${escapeHtml(game.home)}</th><th class="odds-num">${stDot("away")}${escapeHtml(game.away)}</th></tr></thead><tbody>${rows}</tbody></table>
    ${data.groups.some((g) => g.stats.some((s) => s.key === "ball_possession")) ? "" : `<p class="dim small">BSD has only basic counters for this match, so there is no possession, shots or xG.</p>`}`
      : `<p class="dim small">BSD has no statistics for this match.</p>`}`;
  body.querySelector("#st-event").onchange = (e) => { stState.eventId = Number(e.target.value); stState.period = "match"; stLoad(); };
  body.querySelectorAll("[data-period]").forEach((b) => (b.onclick = () => { stState.period = b.dataset.period; stRenderMatch(body, { list, data }); }));
  const maps = body.querySelector(".st-maps");
  if (maps) {
    const say = (e) => {
      let c = e.target.closest("[data-shot]");
      if (!c && e.type === "click") {
        // the circles are small under a finger: take the nearest one within reach
        let best = 26;
        maps.querySelectorAll("[data-shot]").forEach((x) => {
          const b = x.getBoundingClientRect();
          const far = Math.hypot(b.left + b.width / 2 - e.clientX, b.top + b.height / 2 - e.clientY);
          if (far < best) [best, c] = [far, x];
        });
      }
      if (!c) return;
      maps.querySelectorAll(".is-picked").forEach((x) => x.classList.remove("is-picked"));
      c.classList.add("is-picked");
      document.getElementById("st-shot-text").textContent = stShotText(data.shots[Number(c.dataset.shot)], game);
    };
    maps.addEventListener("pointerover", say);
    maps.addEventListener("click", say);
  }
}

const ST_RENDER = { team: stRenderTeam, table: stRenderTable, ratings: stRenderRatings, players: stRenderPlayers, match: stRenderMatch };
