const API = "/api";
let currentDrilldownId = null;
let currentRound = null; // null = "live" (is_monitored=true), else a round_label
let charts = [];

// ---------------------------------------------------------------------------
// Rounds
// ---------------------------------------------------------------------------

async function loadRounds(preferredLabel) {
  const rounds = await api("/rounds");
  const select = document.getElementById("round-select");
  const previous = preferredLabel !== undefined ? preferredLabel : select.value;

  select.innerHTML = rounds
    .map((r) => {
      const range = r.earliest_kickoff
        ? new Date(r.earliest_kickoff).toLocaleDateString()
        : "";
      return `<option value="${r.round_label}">${r.round_label} — ${r.match_count} matches (${range})${r.is_active ? " ● live" : ""}</option>`;
    })
    .join("");

  let target = previous;
  if (!target || !rounds.some((r) => r.round_label === target)) {
    const active = rounds.find((r) => r.is_active);
    target = active ? active.round_label : rounds[0] ? rounds[0].round_label : null;
  }
  if (target) select.value = target;
  currentRound = target;
  updateRoundStatus(rounds);
}

function updateRoundStatus(rounds) {
  const status = document.getElementById("round-status");
  const r = rounds.find((x) => x.round_label === currentRound);
  if (!r) {
    status.textContent = "";
    return;
  }
  status.textContent = r.is_active ? "● live — actively polling" : "○ archived — no longer polled";
  status.className = r.is_active ? "pill pill-ok" : "pill pill-dim";
}

document.getElementById("round-select").onchange = async (e) => {
  currentRound = e.target.value;
  const rounds = await api("/rounds");
  updateRoundStatus(rounds);
  loadSummary();
};

document.getElementById("btn-rename-round").onclick = async () => {
  if (!currentRound) {
    alert("Select a round first.");
    return;
  }
  // Renaming (unlabeled) only relabels the matches sitting in it right
  // now - any match removed from a round afterwards still lands back in
  // a fresh (unlabeled) bucket, so pre-filling with that literal text
  // would be misleading rather than helpful.
  const promptDefault = currentRound === "(unlabeled)" ? "" : currentRound;
  const newName = prompt("New name for this round:", promptDefault);
  if (!newName || !newName.trim() || newName.trim() === currentRound) return;
  await api("/rounds/rename", {
    method: "PATCH",
    body: JSON.stringify({ old_label: currentRound, new_label: newName.trim() }),
  });
  await loadRounds(newName.trim());
  loadSummary();
  loadScorecard();
};

// ---------------------------------------------------------------------------
// Download (one CSV per round, or everything, for backtesting elsewhere)
// ---------------------------------------------------------------------------

async function loadDownloadRounds() {
  const rounds = await api("/rounds");
  const select = document.getElementById("download-round-select");
  select.innerHTML =
    `<option value="">All rounds (one big file)</option>` +
    rounds.map((r) => `<option value="${r.round_label}">${r.round_label} — ${r.match_count} matches</option>`).join("");
  updateDownloadHref();
}

function updateDownloadHref() {
  const select = document.getElementById("download-round-select");
  const link = document.getElementById("btn-download-data");
  const roundLabel = select.value;
  link.href = roundLabel
    ? `/api/export/match-snapshots.csv?round_label=${encodeURIComponent(roundLabel)}`
    : "/api/export/match-snapshots.csv";
}

document.getElementById("download-round-select").onchange = updateDownloadHref;

// ---------------------------------------------------------------------------
// Utilities
// ---------------------------------------------------------------------------

function fmtPct(v) {
  return v === null || v === undefined ? "—" : `${v.toFixed(2)}%`;
}
function fmtPp(v) {
  return v === null || v === undefined ? "—" : `${v >= 0 ? "+" : ""}${v.toFixed(2)}pp`;
}
function fmtNum(v, d = 2) {
  return v === null || v === undefined ? "—" : Number(v).toFixed(d);
}
function renderHistoryDropdown(transitions) {
  const entries = (transitions || []).filter((t) => t.label);
  if (entries.length === 0) return "";
  const rows = entries
    .map((t) => {
      const when = new Date(t.at).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
      const side = t.side ? ` (${t.side})` : "";
      const pp = t.change_pp != null ? `, ${fmtPp(t.change_pp)}` : "";
      return `<li>${when} — ${t.label}${side}${pp}</li>`;
    })
    .join("");
  return `<details class="history-dropdown"><summary>History (${entries.length})</summary><ol>${rows}</ol></details>`;
}
function toUnixSeconds(iso) {
  return Math.floor(new Date(iso).getTime() / 1000);
}
function toSeriesData(rows, valueField, timeField = "captured_at") {
  const out = [];
  let lastTime = null;
  for (const r of rows) {
    const v = r[valueField];
    if (v === null || v === undefined) continue;
    const t = toUnixSeconds(r[timeField]);
    if (t === lastTime) {
      out[out.length - 1].value = v; // last-write-wins for same-second dupes
      continue;
    }
    out.push({ time: t, value: v });
    lastTime = t;
  }
  return out;
}

// ---------------------------------------------------------------------------
// Betslip cutoff markers - rounds span Saturday and Sunday, so each match's
// own "latest" reading keeps moving at a different pace. These mark what a
// match's series actually read 10 minutes before the round's two real
// decision points (earliest kickoff overall = Saturday betslip lock-in;
// earliest Sunday kickoff = the separate Sunday-only jackpot's lock-in),
// so post-match review compares what was actually known at those moments,
// not each match's own end-of-history point.
// ---------------------------------------------------------------------------
const CUTOFF_COLOR = { saturday: "#14231b", sunday: "#0a5a9c" };
const CUTOFF_LABEL = { saturday: "Sat", sunday: "Sun" };

function valueAtOrBefore(rows, cutoffIso, field, timeField = "captured_at") {
  if (!cutoffIso) return null;
  const cutoffMs = new Date(cutoffIso).getTime();
  let best = null;
  for (const r of rows) {
    if (r[field] === null || r[field] === undefined) continue;
    const t = new Date(r[timeField]).getTime();
    if (t <= cutoffMs && (!best || t > new Date(best[timeField]).getTime())) best = r;
  }
  return best ? best[field] : null;
}

function cutoffMarkers(rows, field, cutoffs, valueFmt, timeField = "captured_at") {
  if (!cutoffs) return [];
  const markers = [];
  for (const key of ["saturday", "sunday"]) {
    const iso = cutoffs[key];
    if (!iso) continue;
    const val = valueAtOrBefore(rows, iso, field, timeField);
    if (val === null) continue;
    markers.push({
      time: toUnixSeconds(iso),
      position: "aboveBar",
      color: CUTOFF_COLOR[key],
      shape: "circle",
      text: `${CUTOFF_LABEL[key]} ${valueFmt ? valueFmt(val) : val}`,
    });
  }
  markers.sort((a, b) => a.time - b.time);
  return markers;
}

function renderCutoffNote(cutoffs) {
  const el = document.getElementById("cutoff-note");
  if (!el) return;
  if (!cutoffs || (!cutoffs.saturday && !cutoffs.sunday)) {
    el.innerHTML = "";
    return;
  }
  const fmt = (iso) => (iso ? new Date(iso).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : null);
  const parts = [];
  if (cutoffs.saturday) parts.push(`<span class="swatch"><span class="dot" style="background:${CUTOFF_COLOR.saturday}"></span>Sat betslip cutoff — ${fmt(cutoffs.saturday)}</span>`);
  if (cutoffs.sunday) parts.push(`<span class="swatch"><span class="dot" style="background:${CUTOFF_COLOR.sunday}"></span>Sun betslip cutoff — ${fmt(cutoffs.sunday)}</span>`);
  el.innerHTML = parts.join("");
}

async function api(path, options) {
  const res = await fetch(`${API}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`${res.status}: ${text}`);
  }
  const ct = res.headers.get("content-type") || "";
  return ct.includes("application/json") ? res.json() : null;
}

// ---------------------------------------------------------------------------
// Summary table
// ---------------------------------------------------------------------------

function formatCountdown(startIso) {
  const diffMs = new Date(startIso).getTime() - Date.now();
  if (diffMs <= 0) return { text: "Kicked off", cls: "countdown-live" };
  const totalSec = Math.floor(diffMs / 1000);
  const days = Math.floor(totalSec / 86400);
  const hours = Math.floor((totalSec % 86400) / 3600);
  const mins = Math.floor((totalSec % 3600) / 60);
  const secs = totalSec % 60;
  let text;
  if (days > 0) text = `${days}d ${hours}h ${mins}m`;
  else if (hours > 0) text = `${hours}h ${mins}m`;
  else if (mins > 0) text = `${mins}m ${secs}s`;
  else text = `${secs}s`;
  const cls = totalSec <= 7200 ? "countdown-urgent" : "";
  return { text, cls };
}

function tickCountdowns() {
  document.querySelectorAll(".countdown[data-start]").forEach((el) => {
    const { text, cls } = formatCountdown(el.dataset.start);
    el.textContent = text;
    el.className = `countdown ${cls}`;
  });
}

// The summary table is refreshed by a 30s timer and after every poll. Rebuilding
// it each time made the whole table flash and wiped any scores being typed, so:
// nothing is touched when the data is unchanged, changed rows are patched cell
// by cell, and score inputs that are focused or hold unsaved edits are left alone.
let lastSummarySig = null;
let summaryTimer = null;

const STEAM_COLOR = "#e0218a";
const SIDE_LABEL = { home: "Home", draw: "Draw", away: "Away" };

// Early / late steam: a steam swing is "late" if it finished within 3 hours of
// kickoff, "early" if it finished before that (see CONFIG["late_steam_hours"]).
const TIMING_NAME = { early: "early", late: "late" };

function fmtHoursBefore(h) {
  if (h == null) return "";
  return h < 1 ? `${Math.max(1, Math.round(h * 60))} min` : `${h.toFixed(1)} h`;
}

function timingTag(timing) {
  return `<span class="steam-tag steam-${timing} is-ranked">${TIMING_NAME[timing]}</span>`;
}

// the ranked swing's tag shows only its timing (its size is the bold number);
// the other period's tag also carries that period's biggest swing
function steamTag(timing, pp, ranked) {
  return ranked ? timingTag(timing) : `<span class="steam-tag steam-${timing}">${TIMING_NAME[timing]} +${pp.toFixed(2)}pp</span>`;
}

// Sides that have had a steam move, biggest first (server-ranked), as chips.
// The bold number is the side's biggest steam swing (what it is ranked on); the
// tag next to it says whether that swing was early or late, and a second tag
// shows the biggest swing of the other period if the side had one.
function steamChips(moves) {
  if (!moves || !moves.length) return `<span class="dim">—</span>`;
  return moves
    .map((m) => {
      const other = m.timing === "late" ? ["early", m.early_pp] : m.timing === "early" ? ["late", m.late_pp] : null;
      const tags = m.timing
        ? steamTag(m.timing, m.magnitude_pp, true) + (other && other[1] != null ? steamTag(other[0], other[1], false) : "")
        : "";
      const title =
        `Biggest steam move on ${SIDE_LABEL[m.side]}: +${m.magnitude_pp.toFixed(2)}pp` +
        (m.timing ? `, ${TIMING_NAME[m.timing]} (finished ${fmtHoursBefore(m.hours_before_kickoff)} before kickoff; late = within the last 3 h)` : "") +
        (other && other[1] != null ? `. Also ${other[0]} steam +${other[1].toFixed(2)}pp` : "") +
        (m.count > 1 ? `. ${m.count} steam moves in total` : "");
      return `<span class="steam-chip" title="${title}"><span class="steam-dot"></span>${SIDE_LABEL[m.side]} <strong>+${m.magnitude_pp.toFixed(2)}pp</strong>${tags}</span>`;
    })
    .join("");
}

// Small tag on a match row: linked to a BSD event (and how), or not yet linked.
function bsdTag(r) {
  if (r.bsd_event_id) {
    const how = r.bsd_link_source === "manual" ? "linked by hand" : "linked automatically";
    return ` <span class="bsd-tag bsd-linked" title="BSD event ${r.bsd_event_id} (${how})${r.bsd_status ? `, status ${r.bsd_status}` : ""}">BSD</span>`;
  }
  return bsdStatus && bsdStatus.configured ? ` <span class="bsd-tag bsd-unlinked" title="Not linked to a BSD event yet">BSD?</span>` : "";
}

function bsdAlertTag(r) {
  return r.bsd_alerts > 0
    ? ` <span class="bsd-tag bsd-off-market" title="BSD reported a kickoff change or a postponement for this match - open it for details">schedule</span>`
    : "";
}

function scoreTitle(r) {
  return r.score_source === "api" ? "Score filled in from BSD (type a new one to override)" : "";
}

function summaryCells(r) {
  const ah = r.ah_detail || {};
  const x2 = r.x2_detail || {};
  return [
    new Date(r.start_time).toLocaleString(),
    null, // countdown cell is updated by tickCountdowns()
    `${escapeHtml(r.home_team)} vs ${escapeHtml(r.away_team)}${bsdTag(r)}${bsdAlertTag(r)}`,
    escapeHtml(r.league_name || ""),
    steamChips(r.steam_moves),
    fmtPp(x2.home_pp !== undefined ? (Math.abs(x2.home_pp) >= Math.abs(x2.away_pp) ? x2.home_pp : x2.away_pp) : null),
    ah.opening !== undefined && ah.opening !== null ? `${fmtNum(ah.opening)} → ${fmtNum(ah.current)}` : "—",
    ah.magnitude !== undefined ? fmtNum(ah.shift, 2) : "—",
  ];
}

function scoreValue(v) {
  return v !== null && v !== undefined ? String(v) : "";
}

function buildSummaryRow(r) {
  const cells = summaryCells(r);
  const tds = cells
    .map((html, i) =>
      i === 1
        ? `<td class="countdown" data-start="${r.start_time}">—</td>`
        : `<td${i === 3 ? ' class="dim"' : ""}>${html}</td>`
    )
    .join("");
  return `<tr data-id="${r.id}">${tds}
    <td class="result-cell">
      <input type="number" class="result-input" data-side="home" value="${scoreValue(r.home_score)}" placeholder="H" min="0" title="${scoreTitle(r)}">
      <span class="dim">-</span>
      <input type="number" class="result-input" data-side="away" value="${scoreValue(r.away_score)}" placeholder="A" min="0" title="${scoreTitle(r)}">
      <button type="button" class="btn btn-ghost result-save" title="Save result">✓</button>
    </td>
  </tr>`;
}

function patchSummaryRow(tr, r) {
  summaryCells(r).forEach((html, i) => {
    const td = tr.children[i];
    if (i === 1) {
      if (td.dataset.start !== r.start_time) td.dataset.start = r.start_time;
    } else if (td.dataset.h !== html) {
      td.innerHTML = html;
      td.dataset.h = html;
    }
  });
  [["home", r.home_score], ["away", r.away_score]].forEach(([side, v]) => {
    const input = tr.querySelector(`.result-input[data-side="${side}"]`);
    if (input.title !== scoreTitle(r)) input.title = scoreTitle(r);
    if (input.dataset.dirty === "1" || document.activeElement === input) return;
    const value = scoreValue(v);
    if (input.value !== value) input.value = value;
  });
}

function renderSummary(rows) {
  const body = document.getElementById("summary-body");
  if (!rows.length) {
    body.innerHTML = `<tr><td colspan="9" class="dim">No matches in this round yet — use Discovery to add the Megajackpot fixtures.</td></tr>`;
    return;
  }
  const existing = Array.from(body.querySelectorAll("tr[data-id]"));
  const sameRows = existing.length === rows.length && existing.every((tr, i) => Number(tr.dataset.id) === rows[i].id);
  if (sameRows) {
    rows.forEach((r, i) => patchSummaryRow(existing[i], r));
    return;
  }
  // Row set changed (new round, match added/removed): rebuild, carrying over unsaved scores.
  const unsaved = {};
  existing.forEach((tr) => {
    const inputs = tr.querySelectorAll('.result-input[data-dirty="1"]');
    if (inputs.length) {
      unsaved[tr.dataset.id] = {};
      inputs.forEach((inp) => (unsaved[tr.dataset.id][inp.dataset.side] = inp.value));
    }
  });
  body.innerHTML = rows.map(buildSummaryRow).join("");
  rows.forEach((r, i) => {
    const tr = body.children[i];
    summaryCells(r).forEach((html, c) => {
      if (c !== 1) tr.children[c].dataset.h = html;
    });
  });
  Object.entries(unsaved).forEach(([id, sides]) => {
    const tr = body.querySelector(`tr[data-id="${id}"]`);
    if (!tr) return;
    Object.entries(sides).forEach(([side, value]) => {
      const inp = tr.querySelector(`.result-input[data-side="${side}"]`);
      inp.value = value;
      inp.dataset.dirty = "1";
    });
  });
}

// ---------------------------------------------------------------------------
// Signal scorecard: how often the engine, the steam signal and both together were right
// ---------------------------------------------------------------------------

let scorecardData = null;
let lastResultSig = null;
let scMissLabel = null;
let scHtml = { cells: null, table: null };

function scPct(right, n) {
  return n ? `${Math.round((100 * right) / n)}%` : "-";
}

function scFrac(right, n) {
  return n ? `${right} / ${n} <span class="sc-pct">${scPct(right, n)}</span>` : `<span class="dim">no matches</span>`;
}

function renderScorecard() {
  const cells = document.getElementById("sc-cells");
  const noteEl = document.getElementById("sc-note");
  const roundEl = document.getElementById("sc-round");
  if (!scorecardData) {
    cells.innerHTML = `<div class="sc-empty dim">Scorecard unavailable.</div>`;
    return;
  }
  const r = scorecardData.rounds.find((x) => x.round_label === currentRound);
  if (!r && currentRound && scMissLabel !== currentRound) {
    scMissLabel = currentRound; // round renamed/created since the last fetch: refresh once
    loadScorecard();
  }
  roundEl.textContent = r ? `${currentRound} — ${r.settled} of ${r.matches} results in` : "";
  let cellsHtml;
  if (!r || r.settled === 0) {
    cellsHtml = `<div class="sc-empty dim">No results entered for this round yet. Enter the final scores in the table below and the tally appears here.</div>`;
    noteEl.textContent = "";
  } else {
    const e = r.engine, st = r.steam, c = r.converged;
    cellsHtml = `
      <div class="sc-cell sc-engine">
        <h4>Engine (favourite)</h4>
        <div class="sc-value">${scFrac(e.right, e.picks)}</div>
        <div class="sc-sub">${e.no_pick} pick'em with no favourite not counted</div>
      </div>
      <div class="sc-cell sc-steam">
        <h4>Steam (any steaming side)</h4>
        <div class="sc-value">${scFrac(st.right, st.flagged)}</div>
        <div class="sc-sub">${st.avg_sides != null ? `covers ${st.avg_sides} of 3 sides on average, so blind picks of that many sides would get about ${st.chance_right} right` : ""}${st.no_steam ? ` · ${st.no_steam} with no steam` : ""}</div>
      </div>
      <div class="sc-cell sc-conv">
        <h4>Steam + engine</h4>
        <div class="sc-value">${scFrac(c.right, c.count)}</div>
        <div class="sc-sub">engine's favourite also had steam</div>
      </div>`;
    noteEl.textContent =
      "Engine and Steam + engine are right when the favourite won (a draw is a miss). Steam is right when the side that won was any of the steaming sides; move size is not used, so it covers several sides at once and is an easier test than a single pick.";
  }
  const row = (label, x, cls) =>
    `<tr class="${cls || ""}"><td>${escapeHtml(label)}</td>` +
    `<td>${x.settled}${x.matches != null ? ` / ${x.matches}` : ""}</td>` +
    `<td>${x.engine.picks ? `${x.engine.right} / ${x.engine.picks} (${scPct(x.engine.right, x.engine.picks)})` : "-"}</td>` +
    `<td>${x.steam.flagged ? `${x.steam.right} / ${x.steam.flagged} (${scPct(x.steam.right, x.steam.flagged)})` : "-"}</td>` +
    `<td>${x.converged.count ? `${x.converged.right} / ${x.converged.count} (${scPct(x.converged.right, x.converged.count)})` : "-"}</td></tr>`;
  if (scHtml.cells !== cellsHtml) {
    cells.innerHTML = cellsHtml;
    scHtml.cells = cellsHtml;
  }
  const tableHtml =
    scorecardData.rounds.map((x) => row(x.round_label, x, x.round_label === currentRound ? "sc-current" : "")).join("") +
    row("All rounds", { ...scorecardData.total, matches: null }, "sc-total");
  if (scHtml.table !== tableHtml) {
    document.getElementById("sc-body").innerHTML = tableHtml;
    scHtml.table = tableHtml;
  }
}

async function loadScorecard() {
  try {
    const data = await api("/matches/scorecard");
    scorecardData = data && Array.isArray(data.rounds) && data.total ? data : null;
  } catch (err) {
    scorecardData = null;
    return;
  }
  renderScorecard();
}

async function loadSummary(force = false) {
  const qs = currentRound ? `?round_label=${encodeURIComponent(currentRound)}` : "";
  const rows = await api(`/matches/summary${qs}`);
  const sig = `${currentRound}|${JSON.stringify(rows)}`;
  const resultSig = rows.map((r) => `${r.id}:${r.home_score}:${r.away_score}`).join(",");
  if (resultSig !== lastResultSig) {
    lastResultSig = resultSig;
    loadScorecard(); // only when a score or the match set changed, not on every price update
  } else {
    renderScorecard();
  }
  if (!force && sig === lastSummarySig) return;
  lastSummarySig = sig;
  renderSummary(rows);
  tickCountdowns();
}

// Poll results arrive in bursts (one per match); fold them into one refresh.
function scheduleSummaryRefresh() {
  if (summaryTimer) return;
  summaryTimer = setTimeout(() => {
    summaryTimer = null;
    loadSummary().catch(() => {});
  }, 1000);
}

// One set of listeners on the table body (rows are patched, not recreated).
(function bindSummaryTable() {
  const body = document.getElementById("summary-body");
  body.addEventListener("input", (e) => {
    if (e.target.matches(".result-input")) e.target.dataset.dirty = "1";
  });
  body.addEventListener("click", async (e) => {
    const tr = e.target.closest("tr[data-id]");
    if (!tr) return;
    const btn = e.target.closest(".result-save");
    if (btn) {
      const homeInput = tr.querySelector('.result-input[data-side="home"]');
      const awayInput = tr.querySelector('.result-input[data-side="away"]');
      const home_score = homeInput.value === "" ? null : Number(homeInput.value);
      const away_score = awayInput.value === "" ? null : Number(awayInput.value);
      btn.disabled = true;
      try {
        await api(`/matches/${tr.dataset.id}/result`, { method: "PATCH", body: JSON.stringify({ home_score, away_score }) });
        delete homeInput.dataset.dirty;
        delete awayInput.dataset.dirty;
        await loadSummary();
      } finally {
        btn.disabled = false;
      }
      return;
    }
    if (e.target.closest(".result-cell")) return;
    openDrilldown(Number(tr.dataset.id));
  });
})();

// ---------------------------------------------------------------------------
// Settings
// ---------------------------------------------------------------------------

async function loadSettingsPanel() {
  const s = await api("/settings");
  document.getElementById("settings-current").textContent =
    `Current: arcadia=${s.arcadia_api_key || "(unset)"}  telegram_token=${s.telegram_bot_token || "(unset)"}  chat_id=${s.telegram_chat_id || "(unset)"}`;
}

document.getElementById("btn-settings").onclick = () => {
  document.getElementById("modal-settings").classList.remove("hidden");
  loadSettingsPanel();
};
document.getElementById("btn-settings-close").onclick = () =>
  document.getElementById("modal-settings").classList.add("hidden");

document.getElementById("btn-settings-save").onclick = async () => {
  const body = {};
  const key = document.getElementById("in-arcadia-key").value.trim();
  const tok = document.getElementById("in-tg-token").value.trim();
  const chat = document.getElementById("in-tg-chat").value.trim();
  if (key) body.arcadia_api_key = key;
  if (tok) body.telegram_bot_token = tok;
  if (chat) body.telegram_chat_id = chat;
  await api("/settings", { method: "POST", body: JSON.stringify(body) });
  document.getElementById("modal-settings").classList.add("hidden");
};

// ---------------------------------------------------------------------------
// BSD sports data: request budget, linking matches to events, automatic scores, team news, consensus odds
// ---------------------------------------------------------------------------

let bsdStatus = null;

async function loadBsdStatus() {
  try {
    bsdStatus = await api("/bsd/status");
  } catch (err) {
    bsdStatus = null;
  }
  renderBsdStatus();
}

function renderBsdStatus() {
  const pill = document.getElementById("bsd-pill");
  const tools = document.getElementById("bsd-tools");
  if (!bsdStatus) {
    pill.classList.add("hidden");
    tools.classList.add("hidden");
    return;
  }
  pill.classList.remove("hidden");
  tools.classList.remove("hidden");
  const s = bsdStatus;
  let cls = "bsd-ok", text = `BSD ${s.used_today.toLocaleString()}/${s.daily_cap.toLocaleString()}`;
  if (!s.configured) {
    cls = "bsd-off";
    text = "BSD off";
  } else if (s.suspended) {
    cls = "bsd-paused";
    text = "BSD suspended";
  } else if (s.paused) {
    cls = "bsd-paused";
    text += " · paused";
  } else if (s.remaining <= s.daily_cap * 0.1) {
    cls = "bsd-low";
  }
  pill.className = `pill bsd-pill ${cls}`;
  pill.textContent = text + (s.mock ? " · mock" : "");
  pill.title = s.configured
    ? `BSD: ${s.used_today} of ${s.daily_cap} requests used today (the free plan allows ${s.plan_limit}; the rest is a reserve). ${s.remaining} left. Resets at 00:00 UTC.`
    : "BSD is off: set BSD_API_TOKEN on the server.";
  const off = !s.configured || s.paused;
  ["btn-bsd-link", "btn-bsd-scores", "btn-bsd-refresh"].forEach((id) => (document.getElementById(id).disabled = off));
}

document.getElementById("bsd-pill").onclick = async () => {
  if (!bsdStatus) return;
  if (bsdStatus.suspended) {
    const resume = await askYesNo(
      "BSD account suspended",
      `BSD refused a request: ${bsdStatus.suspended_message}\nNo requests are sent while this is set.\nSort it out with BSD (sports@bzzoiro.com) first. Press Resume only after the account is reinstated; the next request shows whether it is.`,
      "Resume",
      "Close"
    );
    if (resume) {
      await bsdCall("/bsd/resume", { method: "POST" });
      await loadBsdStatus();
    }
    return;
  }
  askYesNo(
    "BSD requests",
    bsdStatus.configured
      ? `Used today: ${bsdStatus.used_today} of ${bsdStatus.daily_cap} (the free plan allows ${bsdStatus.plan_limit}; the difference is a reserve).\nLeft today: ${bsdStatus.remaining}. Resets at 00:00 UTC.\nAutomatic: scores ${bsdStatus.auto_results ? "on" : "off"}, team news ${bsdStatus.auto_news ? "on" : "off"}, consensus odds ${bsdStatus.auto_odds ? "on" : "off"} (about every 20 minutes, only for linked matches).`
      : "No BSD_API_TOKEN is set on the server, so BSD is switched off.",
    "OK",
    null
  );
};

async function bsdCall(path, options) {
  const res = await fetch(`${API}${path}`, options && { headers: { "Content-Type": "application/json" }, ...options });
  let body = null;
  try {
    body = await res.json();
  } catch (err) {
    /* not json */
  }
  if (!res.ok) throw new Error((body && body.detail) || `HTTP ${res.status}`);
  return body;
}

document.getElementById("btn-bsd-link").onclick = async () => {
  if (!currentRound) return;
  try {
    const plan = await bsdCall(`/bsd/link/plan?round_label=${encodeURIComponent(currentRound)}`);
    if (!plan.unlinked) {
      await askYesNo("Link matches", "Every match in this round is already linked to a BSD event.", "OK", null);
      return;
    }
    if (!plan.affordable) {
      await askYesNo("Link matches", `This needs about ${plan.requests_needed} requests but only ${plan.budget_remaining} are left today. Try again after 00:00 UTC.`, "OK", null);
      return;
    }
    const ok = await askYesNo(
      "Link matches",
      `Match ${plan.unlinked} unlinked match${plan.unlinked === 1 ? "" : "es"} to BSD events by team names and kickoff.\nThis reads ${plan.dates.length} match day${plan.dates.length === 1 ? "" : "s"} (about ${plan.requests_needed} requests; ${plan.budget_remaining} left today).`,
      "Link"
    );
    if (!ok) return;
    const rep = await bsdCall("/bsd/link/auto", { method: "POST", body: JSON.stringify({ round_label: currentRound }) });
    const lines = [`Linked ${rep.linked.length}. Used ${rep.requests_used} request${rep.requests_used === 1 ? "" : "s"}.`];
    if (rep.needs_manual.length) {
      lines.push("", `${rep.needs_manual.length} need a manual choice (open the match and use "Find event"):`);
      rep.needs_manual.forEach((m) => lines.push(`• ${m.home} v ${m.away} - ${m.why}`));
    }
    if (rep.errors.length) lines.push("", ...rep.errors.map((e) => `Problem: ${e}`));
    await askYesNo("Link matches", lines.join("\n"), "OK", null);
  } catch (err) {
    await askYesNo("Link matches", `Could not link: ${err.message}`, "OK", null);
  }
  await loadBsdStatus();
  loadSummary(true);
};

document.getElementById("btn-bsd-scores").onclick = async () => {
  if (!currentRound) return;
  try {
    const plan = await bsdCall(`/bsd/results/plan?round_label=${encodeURIComponent(currentRound)}`);
    if (!plan.due) {
      await askYesNo("Fetch scores", "Nothing to fetch: every linked match that should have finished already has a score (or none are linked yet).", "OK", null);
      return;
    }
    const ok = await askYesNo(
      "Fetch scores",
      `${plan.due} linked match${plan.due === 1 ? "" : "es"} should have finished.\nThis uses ${plan.requests_needed} request${plan.requests_needed === 1 ? "" : "s"} (1 per match; ${plan.budget_remaining} left today).\nScores you typed yourself are never overwritten.`,
      "Fetch"
    );
    if (!ok) return;
    const rep = await bsdCall("/bsd/results/fetch", { method: "POST", body: JSON.stringify({ round_label: currentRound }) });
    const lines = [`Checked ${rep.checked}. Used ${rep.requests_used} request${rep.requests_used === 1 ? "" : "s"}.`];
    if (rep.updated.length) lines.push("", `Filled in ${rep.updated.length}:`, ...rep.updated.map((u) => `• ${u.match}  ${u.score}`));
    if (rep.conflicts.length) lines.push("", "Differs from what you typed (yours kept):", ...rep.conflicts.map((c) => `• ${c.match}  you ${c.typed}, BSD ${c.api}`));
    if (rep.extra_time.length) lines.push("", "Went to extra time - type the 90-minute score yourself:", ...rep.extra_time.map((x) => `• ${x.match} [${x.status}]`));
    if (rep.not_finished.length) lines.push("", `Not finished yet (${rep.not_finished.length}): ` + rep.not_finished.map((n) => `${n.match} [${n.status}]`).join(", "));
    if (rep.void.length) lines.push("", "Postponed or cancelled: " + rep.void.map((n) => `${n.match} [${n.status}]`).join(", "));
    if (rep.left_for_later) lines.push("", `${rep.left_for_later} not checked this time - press Fetch scores again.`);
    if (rep.errors.length) lines.push("", ...rep.errors.map((e) => `Problem: ${e}`));
    await askYesNo("Fetch scores", lines.join("\n"), "OK", null);
  } catch (err) {
    await askYesNo("Fetch scores", `Could not fetch scores: ${err.message}`, "OK", null);
  }
  await loadBsdStatus();
  loadSummary(true);
};

document.getElementById("btn-bsd-refresh").onclick = async () => {
  if (!currentRound) return;
  try {
    const rep = await bsdCall("/bsd/refresh-round", { method: "POST", body: JSON.stringify({ round_label: currentRound }) });
    const lines = [
      `Team news refreshed for ${rep.news.refreshed.length} match${rep.news.refreshed.length === 1 ? "" : "es"}, consensus odds for ${rep.odds.fetched.length}.`,
      `Used ${rep.requests_used} request${rep.requests_used === 1 ? "" : "s"}. Matches refreshed recently, or already kicked off, are skipped.`,
    ];
    const errs = [...rep.news.errors, ...rep.odds.errors];
    if (errs.length) lines.push("", ...errs.map((e) => `Problem: ${e}`));
    await askYesNo("Refresh news & odds", lines.join("\n"), "OK", null);
  } catch (err) {
    await askYesNo("Refresh news & odds", `Could not refresh: ${err.message}`, "OK", null);
  }
  await loadBsdStatus();
  if (currentDrilldownId) {
    renderNewsPanel(currentDrilldownId);
    renderOddsPanel(currentDrilldownId);
    renderViewsPanel(currentDrilldownId);
    renderStatsPanel(currentDrilldownId);
  }
};

const fmtShort = (iso) => new Date(iso).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

// ---- Team news in the match drill-down: who is out, and the lineups
function absenceItem(a) {
  const when = a.expected_return ? `back about ${new Date(a.expected_return).toLocaleDateString([], { month: "short", day: "numeric" })}` : "no return date";
  return `<li class="news-item"><strong>${escapeHtml(a.name)}</strong> <span class="dim small">${escapeHtml(a.position || "")}</span>
    <span class="news-status news-${a.availability}">${a.availability}</span>
    <span class="small">${escapeHtml(a.injury_type || "no reason given")} · ${when}</span>
    <span class="small dim">first seen ${fmtShort(a.first_seen)}</span>${a.new_since_first_check ? ' <span class="bsd-tag bsd-new" title="Not on the list when this match was first checked">new</span>' : ""}</li>`;
}

function lineupSide(label, side) {
  if (!side) return `<div class="news-col"><h4>${escapeHtml(label)}</h4><p class="dim small">No lineup yet.</p></div>`;
  const first = side.starters.map((p) => `${p.number != null ? p.number + " " : ""}${escapeHtml(p.name)}`).join(", ");
  return `<div class="news-col"><h4>${escapeHtml(label)} <span class="dim small">${escapeHtml(side.formation || "")}</span></h4><p class="small">${first || "-"}</p></div>`;
}

async function renderNewsPanel(matchupId) {
  const sec = document.getElementById("dd-news");
  if (!bsdStatus || !bsdStatus.configured) {
    sec.classList.add("hidden");
    return;
  }
  let d;
  try {
    d = await api(`/bsd/news?matchup_id=${matchupId}`);
  } catch (err) {
    sec.classList.add("hidden");
    return;
  }
  if (currentDrilldownId !== matchupId) return;
  sec.classList.remove("hidden");
  const status = document.getElementById("news-status");
  const body = document.getElementById("news-body");
  const btn = document.getElementById("news-refresh");
  btn.disabled = !d.linked || bsdStatus.paused;
  if (!d.linked) {
    status.textContent = "";
    body.innerHTML = `<p class="dim small">Link this match to a BSD event first (see the BSD line under the title).</p>`;
  } else if (!d.checked_at) {
    status.textContent = "";
    body.innerHTML = `<p class="dim small">Not read yet. Team news is fetched automatically for monitored matches, or press the button (3 requests).</p>`;
  } else {
    status.textContent = `Checked ${fmtShort(d.checked_at)}`;
    const side = (label, list, back) =>
      `<div class="news-col"><h4>${escapeHtml(label)} <span class="dim small">${list.length} out${back ? ` · ${back} back since first check` : ""}</span></h4>` +
      (list.length ? `<ul class="news-list">${list.map(absenceItem).join("")}</ul>` : `<p class="dim small">Nobody listed as out.</p>`) + `</div>`;
    const lu = d.lineups;
    const luHtml = lu
      ? `<div class="news-lineups"><h4>Lineups <span class="bsd-tag ${lu.status === "confirmed" ? "bsd-linked" : "bsd-unlinked"}">${lu.status}</span>${lu.updated_at ? ` <span class="dim small">${fmtShort(lu.updated_at)}</span>` : ""}</h4>` +
        (lu.status === "unavailable" ? `<p class="dim small">No lineup published or predicted yet.</p>` : `<div class="news-cols">${lineupSide(d.home, lu.home)}${lineupSide(d.away, lu.away)}</div>`) +
        (lu.status === "predicted" ? `<p class="dim small">Predicted by BSD's model, not official.</p>` : "") + `</div>`
      : "";
    body.innerHTML = `<div class="news-cols">${side(d.home, d.absences.home, d.returned_since.home)}${side(d.away, d.absences.away, d.returned_since.away)}</div>${luHtml}
      <p class="dim small">"First seen" is when this tool first noticed the absence, not when it happened. Absences already listed at the first check are not marked new.</p>`;
  }
  btn.onclick = async () => {
    btn.disabled = true;
    status.textContent = "Fetching…";
    try {
      await bsdCall("/bsd/news/refresh", { method: "POST", body: JSON.stringify({ matchup_id: matchupId }) });
      await loadBsdStatus();
      await renderNewsPanel(matchupId);
    } catch (err) {
      status.textContent = `Could not fetch team news: ${err.message}`;
      btn.disabled = false;
    }
  };
}

// ---- Consensus odds vs Pinnacle in the match drill-down
function renderOddsTable(d) {
  const labels = ["Home", "Draw", "Away"];
  const pin = d.pinnacle;
  const cell = (label, odd, sub) => `<td data-label="${label}" class="odds-num"><strong>${odd.toFixed(2)}</strong><span class="odds-edge dim">${sub}</span></td>`;
  const pinRow = pin
    ? `<tr class="odds-ref"><td data-label="Source" class="odds-book">Pinnacle ${d.pinnacle_is_same_time ? "(when the consensus last changed)" : "(latest; none earlier)"}</td>
        ${pin.odds.map((o, i) => cell(labels[i], o, `fair ${(pin.fair[i] * 100).toFixed(1)}%`)).join("")}
        <td data-label="Margin" class="odds-num">${pin.margin_pct.toFixed(1)}%</td></tr>`
    : `<tr class="odds-ref"><td colspan="5" class="dim">No Pinnacle snapshot for this match to compare with.</td></tr>`;
  const edge = (i) => (d.value_pct && d.value_pct[i] !== null ? `<span class="odds-edge ${d.value_pct[i] >= 0 ? "pos" : "neg"}">${d.value_pct[i] >= 0 ? "+" : ""}${d.value_pct[i].toFixed(1)}%</span>` : "");
  const consRow = `<tr class="${d.off_market ? "odds-off" : ""}"><td data-label="Source" class="odds-book">BSD consensus${d.off_market ? ' <span class="bsd-tag bsd-off-market" title="Its fair probability is 3 points or more away from Pinnacle\'s on some outcome">off-market</span>' : ""}</td>
      ${d.odds.map((o, i) => `<td data-label="${labels[i]}" class="odds-num"><strong>${o.toFixed(2)}</strong><span class="odds-edge dim">fair ${(d.fair[i] * 100).toFixed(1)}%</span>${edge(i)}</td>`).join("")}
      <td data-label="Margin" class="odds-num">${d.margin_pct.toFixed(1)}%</td></tr>`;
  const deltaRow = d.delta_pp && d.delta_pp[0] !== null
    ? `<tr><td data-label="Source" class="odds-book dim">Consensus minus Pinnacle (fair, points)</td>${d.delta_pp.map((v, i) => `<td data-label="${labels[i]}" class="odds-num">${v >= 0 ? "+" : "−"}${Math.abs(v).toFixed(1)}</td>`).join("")}<td></td></tr>`
    : "";
  const moveRow = d.move_pp ? `<tr><td data-label="Source" class="odds-book dim">Consensus fair move since first snapshot (points)</td>${d.move_pp.map((v, i) => `<td data-label="${labels[i]}" class="odds-num">${v >= 0 ? "+" : "−"}${Math.abs(v).toFixed(1)}</td>`).join("")}<td></td></tr>` : "";
  return `<table class="odds-table"><thead><tr><th>Source</th><th>Home</th><th>Draw</th><th>Away</th><th>Margin</th></tr></thead><tbody>${pinRow}${consRow}${deltaRow}${moveRow}</tbody></table>`;
}

async function renderOddsPanel(matchupId) {
  const sec = document.getElementById("dd-odds");
  if (!bsdStatus || !bsdStatus.configured) {
    sec.classList.add("hidden");
    return;
  }
  let d;
  try {
    d = await api(`/bsd/odds?matchup_id=${matchupId}`);
  } catch (err) {
    sec.classList.add("hidden");
    return;
  }
  if (currentDrilldownId !== matchupId) return;
  const status = document.getElementById("odds-status");
  const body = document.getElementById("odds-body");
  const btn = document.getElementById("odds-fetch");
  sec.classList.remove("hidden");
  btn.disabled = !d.linked || bsdStatus.paused;
  if (!d.linked) {
    status.textContent = "";
    body.innerHTML = `<p class="dim small">Link this match to a BSD event first (see the BSD line under the title).</p>`;
  } else if (!d.priced) {
    status.textContent = "";
    body.innerHTML = `<p class="dim small">No consensus odds stored yet (BSD may not price this match yet). They are read automatically for monitored matches, or press the button (1 request).</p>`;
  } else {
    status.textContent = `Prices last changed ${fmtShort(d.last_change_at)} (${d.age_hours.toFixed(1)} h ago)${d.next_update_at ? `, next refresh due ${fmtShort(d.next_update_at)}` : ""} · ${d.snapshots} snapshot${d.snapshots === 1 ? "" : "s"}` +
      (d.over25 && d.under25 ? ` · over/under 2.5: ${d.over25.toFixed(2)} / ${d.under25.toFixed(2)}` : "");
    body.innerHTML = renderOddsTable(d);
  }
  btn.onclick = async () => {
    btn.disabled = true;
    status.textContent = "Fetching…";
    try {
      const out = await bsdCall("/bsd/odds/fetch", { method: "POST", body: JSON.stringify({ matchup_id: matchupId }) });
      await loadBsdStatus();
      await renderOddsPanel(matchupId);
      if (!out.priced) status.textContent = "BSD has no 1X2 consensus for this match yet.";
    } catch (err) {
      status.textContent = `Could not fetch odds: ${err.message}`;
      btn.disabled = false;
    }
  };
}

// ---- Match brief: the copy-able Gemini prompt and the optional "Ask AI" (web search + a free-tier model)
let briefStatus = null;

async function loadBriefStatus() {
  try {
    briefStatus = await api("/brief/status");
  } catch (err) {
    briefStatus = null;
  }
}

function showTextDialog(title, note, text) {
  document.getElementById("text-title").textContent = title;
  document.getElementById("text-note").textContent = note;
  const area = document.getElementById("text-area");
  area.value = text;
  document.getElementById("modal-text").classList.remove("hidden");
  area.focus();
  area.select();
}

document.getElementById("text-close").onclick = () => document.getElementById("modal-text").classList.add("hidden");
document.getElementById("text-copy").onclick = async () => {
  const area = document.getElementById("text-area");
  area.select();
  const ok = await copyText(area.value);
  document.getElementById("text-copy").textContent = ok ? "Copied" : "Press Ctrl+C";
};

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (err) {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      ta.remove();
      return ok;
    } catch (err2) {
      return false;
    }
  }
}

// Copies the text, or (if the browser refuses) shows it in a box to copy by hand. Returns true if copied.
async function copyOrShow(title, text, note) {
  if (await copyText(text)) return true;
  document.getElementById("text-copy").textContent = "Copy";
  showTextDialog(title, note || "The browser would not copy automatically; select all and copy.", text);
  return false;
}

// Small, safe renderer for the model's answer: escapes everything first, then bold, headings, bullets and [n] source links.
function renderAnswer(text, sources) {
  const urls = Object.fromEntries((sources || []).map((s) => [s.n, s.url]));
  const inline = (line) =>
    escapeHtml(line)
      .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
      .replace(/\[(\d{1,2})\]/g, (m, n) => (/^https?:\/\//.test(urls[n] || "") ? `<a href="${escapeHtml(urls[n])}" target="_blank" rel="noopener noreferrer" title="Source ${n}">[${n}]</a>` : m));
  const out = [];
  let list = false;
  for (const raw of String(text).split("\n")) {
    const line = raw.trimEnd();
    const bullet = line.match(/^\s*[-*•]\s+(.*)$/);
    if (bullet) {
      if (!list) out.push("<ul>");
      list = true;
      out.push(`<li>${inline(bullet[1])}</li>`);
      continue;
    }
    if (list) out.push("</ul>");
    list = false;
    const head = line.match(/^(#{1,4})\s+(.*)$/);
    if (head) out.push(head[1].length === 3 ? `<h4 class="brief-part">${inline(head[2])}</h4>` : `<h4>${inline(head[2])}</h4>`);
    else if (line.trim()) out.push(`<p>${inline(line)}</p>`);
  }
  if (list) out.push("</ul>");
  return out.join("");
}

function sourceItem(s) {
  return `<li>[${s.n}] <a href="${escapeHtml(s.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(s.title)}</a> <span class="dim">${s.published ? escapeHtml(String(s.published).slice(0, 10)) : "date unknown"}${s.read_in_full ? " · read in full" : ""}</span></li>`;
}

function renderBriefAnswer(b) {
  const el = document.getElementById("brief-answer");
  if (!b) {
    el.innerHTML = "";
    return;
  }
  if (b.outdated) {
    el.innerHTML = `<p class="small dim">The answer saved on ${fmtShort(b.created_at)} was written when prices were still part of the question, so it is not shown. Press Ask AI for a new one.</p>`;
    return;
  }
  const all = (b.sources || []).filter((s) => /^https?:\/\//.test(s.url));
  const cited = all.filter((s) => s.cited);
  const other = all.filter((s) => !s.cited);
  const stats = b.searches_used != null ? ` Used ${b.searches_used} search credits, read ${b.pages_read || 0} articles in full${b.followups && b.followups.length ? `, followed up on: ${b.followups.map(escapeHtml).join("; ")}` : ""}${b.skipped && b.skipped.length ? `, left out ${b.skipped.length} that named almost none of the club's current players (old or off topic)` : ""}.` : "";
  el.innerHTML = `<div class="brief-card"><div class="small dim">AI answer from ${escapeHtml(b.model || "the model")}, ${fmtShort(b.created_at)}.${stats} The verdict uses the match data and the sources below; check them before relying on it.</div>
    <div class="brief-text">${renderAnswer(b.answer, b.sources)}</div>
    ${cited.length ? `<details open><summary class="small">Sources cited (${cited.length})</summary><ol class="brief-sources">${cited.map(sourceItem).join("")}</ol></details>` : ""}
    ${other.length ? `<details><summary class="small">Also searched, not cited (${other.length})</summary><ol class="brief-sources">${other.map(sourceItem).join("")}</ol></details>` : ""}
    ${b.notes ? `<details><summary class="small">What the model took from the articles (its notes)</summary><div class="brief-text">${renderAnswer(b.notes, b.sources)}</div></details>` : ""}</div>`;
}

let briefPoll = null;

function stopBriefPoll() {
  if (briefPoll) clearInterval(briefPoll);
  briefPoll = null;
}

// The run is a background job on the server; this follows it. Safe to call again (for example when the match is reopened mid-run).
function followAsk(matchupId) {
  const askBtn = document.getElementById("brief-ask");
  const status = document.getElementById("brief-status");
  stopBriefPoll();
  askBtn.disabled = true;
  const started = Date.now();
  const tick = async () => {
    if (currentDrilldownId !== matchupId) {
      stopBriefPoll();
      return;
    }
    let st;
    try {
      st = await api(`/brief/ask/status?matchup_id=${matchupId}`);
    } catch (err) {
      return;
    }
    if (st.state === "running") {
      status.textContent = `${st.step}${st.detail ? " (" + st.detail + ")" : ""}… ${Math.round((Date.now() - started) / 1000)} s`;
      return;
    }
    stopBriefPoll();
    await loadBriefStatus();
    askBtn.disabled = !(briefStatus && briefStatus.ai_ready);
    if (st.state === "done") {
      renderBriefAnswer(st.result);
      status.textContent = (st.result.stored === false ? "Done (the answer could not be saved, so it will not be here next time)." : "Done.") + ((st.result.warnings || []).length ? ` Note: ${st.result.warnings.join("; ")}.` : "");
    } else if (st.state === "error") {
      status.textContent = `Could not finish: ${st.error}`;
    }
    if (briefStatus && briefStatus.ai_ready && st.state !== "error") status.textContent += ` Search credits left this month: ${briefStatus.tavily.remaining} · AI requests left today: ${briefStatus.groq.remaining}`;
  };
  briefPoll = setInterval(tick, 2000);
  tick();
}

async function renderBriefPanel(matchupId) {
  stopBriefPoll();
  const copyBtn = document.getElementById("brief-copy");
  const askBtn = document.getElementById("brief-ask");
  const status = document.getElementById("brief-status");
  document.getElementById("brief-answer").innerHTML = "";
  const data = document.getElementById("brief-data");
  data.open = false;
  document.getElementById("brief-facts").textContent = "Loading…";
  data.ontoggle = async () => {
    if (!data.open) return;
    try {
      document.getElementById("brief-facts").textContent = (await api(`/brief/prompt?matchup_id=${matchupId}`)).facts;
    } catch (err) {
      document.getElementById("brief-facts").textContent = `Could not load: ${err.message}`;
    }
  };
  const ready = briefStatus && briefStatus.ai_ready;
  askBtn.disabled = !ready;
  askBtn.title = ready ? "A research run: up to 13 search credits, 3-4 AI requests, 2-4 minutes" : "Set TAVILY_API_KEY and GROQ_API_KEY on the server to switch this on";
  const left = briefStatus && ready ? `Search credits left this month: ${briefStatus.tavily.remaining} · AI requests left today: ${briefStatus.groq.remaining}` : briefStatus ? "Ask AI is off: TAVILY_API_KEY and GROQ_API_KEY are not both set on the server." : "";
  status.textContent = left;
  copyBtn.onclick = async () => {
    copyBtn.disabled = true;
    status.textContent = "Bringing the form and team news up to date (up to a minute the first time)…";
    try {
      const out = await api(`/brief/prompt?matchup_id=${matchupId}&refresh=true`);
      if (currentDrilldownId !== matchupId) return;
      const copied = await copyOrShow("Prompt for Gemini", out.prompt, "Paste this into Gemini (or any chat that can search the web).");
      status.textContent = copied ? `Copied ${out.chars.toLocaleString()} characters. Paste it into Gemini.` : "";
    } catch (err) {
      status.textContent = `Could not build the prompt: ${err.message}`;
    } finally {
      copyBtn.disabled = false;
    }
  };
  askBtn.onclick = async () => {
    askBtn.disabled = true;
    status.textContent = "Starting…";
    try {
      await bsdCall("/brief/ask", { method: "POST", body: JSON.stringify({ matchup_id: matchupId }) });
      followAsk(matchupId);
    } catch (err) {
      status.textContent = `Could not start: ${err.message}`;
      askBtn.disabled = !(briefStatus && briefStatus.ai_ready);
    }
  };
  try {
    const st = await api(`/brief/ask/status?matchup_id=${matchupId}`);
    if (currentDrilldownId === matchupId && st.state === "running") {
      followAsk(matchupId);
      return;
    }
    const last = await api(`/brief/latest?matchup_id=${matchupId}`);
    if (currentDrilldownId === matchupId && last && last.brief) renderBriefAnswer(last.brief);
  } catch (err) {
    /* no stored answer */
  }
}

document.getElementById("btn-round-prompt").onclick = async () => {
  if (!currentRound) return;
  const btn = document.getElementById("btn-round-prompt");
  btn.disabled = true;
  try {
    const out = await api(`/brief/round-prompt?round_label=${encodeURIComponent(currentRound)}`);
    const copied = await copyOrShow("Round prompt for Gemini", out.prompt, `All ${out.matches} matches in one prompt. Paste it into Gemini (or any chat that can search the web).`);
    if (copied) alert(`Copied the prompt for ${out.matches} matches (${out.chars.toLocaleString()} characters). Paste it into Gemini.`);
  } catch (err) {
    alert(`Could not build the round prompt: ${err.message}`);
  }
  btn.disabled = false;
};

// ---- Market views: Pinnacle, BSD consensus, BSD model and Polymarket side by side
const VIEW_NAMES = { pinnacle: "Pinnacle (reference)", consensus: "BSD bookmaker consensus", model: "BSD goals model", polymarket: "Polymarket" };

function pp(v) {
  return v === null || v === undefined ? "" : `${v >= 0 ? "+" : "−"}${Math.abs(v).toFixed(1)}`;
}

function renderViewsTable(d) {
  const labels = ["Home", "Draw", "Away"];
  const rows = d.sources
    .map((s) => {
      const isRef = s.name === "pinnacle";
      const e = s.extra || {};
      const bits = [];
      if (e.margin_pct !== undefined && e.margin_pct !== null) bits.push(`margin ${e.margin_pct.toFixed(1)}%`);
      if (e.xg_home != null && e.xg_away != null) bits.push(`xG ${e.xg_home.toFixed(2)}-${e.xg_away.toFixed(2)}`);
      if (e.over25 != null) bits.push(`over 2.5: ${(e.over25 * 100).toFixed(0)}%`);
      if (e.btts != null) bits.push(`BTTS ${(e.btts * 100).toFixed(0)}%`);
      if (e.likely_score) bits.push(`likeliest ${escapeHtml(e.likely_score)}`);
      if (e.liquidity != null) bits.push(`liquidity $${Math.round(e.liquidity).toLocaleString()}`);
      if (e.volume_24h != null) bits.push(`24 h volume $${Math.round(e.volume_24h).toLocaleString()}`);
      const off = s.off_market ? ' <span class="bsd-tag bsd-off-market" title="3 points or more away from Pinnacle on some outcome">off Pinnacle</span>' : "";
      return `<tr class="${isRef ? "odds-ref" : s.off_market ? "odds-off" : ""}">
        <td data-label="Source" class="odds-book">${VIEW_NAMES[s.name] || escapeHtml(s.name)}${off}<span class="odds-edge dim">${escapeHtml(bits.join(" · "))}</span></td>
        ${s.probs.map((p, i) => `<td data-label="${labels[i]}" class="odds-num"><strong>${(p * 100).toFixed(1)}%</strong>${isRef ? "" : `<span class="odds-edge dim">${pp(s.delta_pp[i])} pts</span>`}</td>`).join("")}
      </tr>`;
    })
    .join("");
  return `<table class="odds-table"><thead><tr><th>View</th><th>Home</th><th>Draw</th><th>Away</th></tr></thead><tbody>${rows}</tbody></table>`;
}

function renderFormLine(name, f) {
  return f
    ? `<li><strong>${escapeHtml(name)}</strong>: ${escapeHtml(f.form || "")} · ${f.won}W ${f.drawn}D ${f.lost}L · goals ${f.goals_for}-${f.goals_against} · ${f.points_per_match} pts/match <span class="dim">(last ${f.matches}, to ${escapeHtml(f.to)})</span></li>`
    : "";
}

function renderContext(d, home, away) {
  const c = d.context;
  if (!c) return "";
  const h = c.h2h;
  const h2h = h
    ? `<li><strong>Head-to-head</strong>: ${h.meetings} meetings, ${home} won ${h.home_wins}, drawn ${h.draws}, ${away} won ${h.away_wins}${h.avg_goals ? `, ${h.avg_goals.toFixed(1)} goals a match` : ""}
        <span class="dim">(${h.recent.map((m) => `${escapeHtml(m.date)} ${escapeHtml(m.home || "")} ${escapeHtml(m.score || "")}`).join("; ")})</span></li>`
    : "";
  return `<ul class="views-context small">${renderFormLine(home, c.form_home)}${renderFormLine(away, c.form_away)}${h2h}</ul>`;
}

async function renderViewsPanel(matchupId) {
  const sec = document.getElementById("dd-views");
  if (!bsdStatus || !bsdStatus.configured) {
    sec.classList.add("hidden");
    return;
  }
  let d;
  try {
    d = await api(`/bsd/views?matchup_id=${matchupId}`);
  } catch (err) {
    sec.classList.add("hidden");
    return;
  }
  if (currentDrilldownId !== matchupId) return;
  const status = document.getElementById("views-status");
  const body = document.getElementById("views-body");
  const alertsEl = document.getElementById("views-alerts");
  const btn = document.getElementById("views-refresh");
  sec.classList.remove("hidden");
  btn.disabled = !d.linked || bsdStatus.paused;
  if (!d.linked) {
    status.textContent = "";
    alertsEl.innerHTML = "";
    body.innerHTML = `<p class="dim small">Link this match to a BSD event first (see the BSD line under the title).</p>`;
  } else {
    const alerts = (d.alerts || []).filter((a) => a.kind !== "mismatch" || !(d.alerts || []).some((x) => x.kind === "kickoff"));
    alertsEl.innerHTML = alerts
      .map((a) => {
        const detail = a.kind === "kickoff" ? ` (${fmtShort(a.old)} → ${fmtShort(a.new)})` : a.kind === "mismatch" ? ` (Pinnacle ${fmtShort(a.old)}, BSD ${fmtShort(a.new)})` : "";
        return `<p class="views-alert small">⚠ ${escapeHtml(a.text)}${detail} <span class="dim">· noticed ${fmtShort(a.at)}</span></p>`;
      })
      .join("");
    const info = d.sources.length > 1 ? "" : "Nothing from BSD stored yet beyond Pinnacle: they are read automatically for monitored matches, or press the button. ";
    status.textContent = d.agreement && d.agreement.same_favourite !== null
      ? d.agreement.same_favourite ? "All views name the same favourite." : "The views do not name the same favourite."
      : "";
    body.innerHTML = (info ? `<p class="dim small">${info}</p>` : "") + (d.sources.length ? renderViewsTable(d) : `<p class="dim small">No Pinnacle snapshot for this match yet.</p>`) +
      renderContext(d, escapeHtml(d.home), escapeHtml(d.away));
  }
  btn.onclick = async () => {
    btn.disabled = true;
    status.textContent = "Fetching…";
    try {
      await bsdCall("/bsd/views/refresh", { method: "POST", body: JSON.stringify({ matchup_id: matchupId }) });
      await loadBsdStatus();
      await renderViewsPanel(matchupId);
    } catch (err) {
      status.textContent = `Could not refresh: ${err.message}`;
      btn.disabled = false;
    }
  };
}

// ---- Per-source scorecard: how Pinnacle, the BSD consensus, the BSD model and Polymarket did on settled matches
async function loadSourcesScorecard() {
  const body = document.getElementById("sc-sources-body");
  let d;
  try {
    d = await api("/bsd/sources/scorecard");
  } catch (err) {
    body.innerHTML = `<p class="dim small">Not available (BSD not set up).</p>`;
    return;
  }
  const cov = d.coverage;
  const table = (c, title) =>
    c.matches
      ? `<p class="small"><strong>${title}</strong> · ${c.matches} settled match${c.matches === 1 ? "" : "es"}</p>
         <table class="odds-table"><thead><tr><th>Source</th><th>Favourite right</th><th>Brier</th><th>Log-loss</th></tr></thead><tbody>${c.sources
           .map((s) => `<tr><td data-label="Source" class="odds-book">${VIEW_NAMES[s.name] || escapeHtml(s.name)}</td>
              <td data-label="Favourite right" class="odds-num">${s.favourite_right} / ${c.matches} (${Math.round(s.favourite_rate * 100)}%)</td>
              <td data-label="Brier" class="odds-num">${s.brier.toFixed(3)}</td><td data-label="Log-loss" class="odds-num">${s.logloss.toFixed(3)}</td></tr>`)
           .join("")}</tbody></table>`
      : `<p class="dim small">${title}: no settled match is covered by all of these yet.</p>`;
  body.innerHTML =
    `<p class="small dim">${d.settled_linked} settled matches linked to BSD · with a stored pre-kickoff view: Pinnacle ${cov.pinnacle}, consensus ${cov.consensus}, model ${cov.model}, Polymarket ${cov.polymarket}</p>` +
    table(d.compare.pinnacle_vs_bsd, "Pinnacle vs BSD consensus vs BSD model") +
    table(d.compare.with_polymarket, "Same, only matches Polymarket also covers");
}

document.getElementById("sc-sources").addEventListener("toggle", (e) => {
  if (e.target.open) loadSourcesScorecard();
});

// ---- Link panel in the match drill-down: shows the link and lets you pick or remove one by hand
async function renderDdLink(matchupId) {
  const el = document.getElementById("dd-link");
  if (!bsdStatus || !bsdStatus.configured) {
    el.innerHTML = "";
    return;
  }
  let link;
  try {
    link = await api(`/bsd/link?matchup_id=${matchupId}`);
  } catch (err) {
    el.innerHTML = "";
    return;
  }
  if (currentDrilldownId !== matchupId) return;
  if (link.linked) {
    el.innerHTML = `<span class="bsd-tag bsd-linked">BSD</span> <span class="small">${escapeHtml(link.home)} v ${escapeHtml(link.away)}${link.status ? ` · ${escapeHtml(link.status)}` : ""} · event ${link.event_id} (${link.source === "manual" ? "by hand" : "automatic"})</span> <button class="btn btn-ghost btn-sm" id="bsd-unlink">Unlink</button>`;
    document.getElementById("bsd-unlink").onclick = async () => {
      await bsdCall(`/bsd/link?matchup_id=${matchupId}`, { method: "DELETE" });
      await renderDdLink(matchupId);
      renderNewsPanel(matchupId);
      renderOddsPanel(matchupId);
      renderViewsPanel(matchupId);
      renderStatsPanel(matchupId);
      loadSummary(true);
    };
  } else {
    el.innerHTML = `<span class="bsd-tag bsd-unlinked">BSD?</span> <span class="small dim">Not linked to a BSD event.</span> <button class="btn btn-ghost btn-sm" id="bsd-find">Find event</button><div id="bsd-cands" class="bsd-cands"></div>`;
    document.getElementById("bsd-find").onclick = async () => {
      const box = document.getElementById("bsd-cands");
      box.textContent = "Looking up events…";
      try {
        const out = await bsdCall(`/bsd/link/candidates?matchup_id=${matchupId}`);
        if (!out.candidates.length) {
          box.textContent = "No event found within a day of this kickoff.";
        } else {
          box.innerHTML = out.candidates
            .map(
              (c, i) =>
                `<div class="bsd-cand"><span>${escapeHtml(c.home)} v ${escapeHtml(c.away)} <span class="dim">· ${new Date(c.kickoff).toLocaleString()}${c.swapped ? " · home/away reversed" : ""}</span></span> <button class="btn btn-ghost btn-sm" data-bsd-pick="${i}">Link</button></div>`
            )
            .join("");
          box.querySelectorAll("[data-bsd-pick]").forEach((b) => {
            b.onclick = async () => {
              b.disabled = true;
              await bsdCall("/bsd/link", { method: "PUT", body: JSON.stringify({ matchup_id: matchupId, event_id: out.candidates[Number(b.dataset.bsdPick)].event_id }) });
              await renderDdLink(matchupId);
              renderNewsPanel(matchupId);
              renderOddsPanel(matchupId);
              renderViewsPanel(matchupId);
              renderStatsPanel(matchupId);
              loadSummary(true);
            };
          });
        }
      } catch (err) {
        box.textContent = `Could not look up events: ${err.message}`;
      }
      loadBsdStatus();
    };
  }
}

// ---------------------------------------------------------------------------
// Storage: database size and deleting old rounds
// ---------------------------------------------------------------------------

function escapeHtml(v) {
  return String(v).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function fmtBytes(n) {
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)} GB`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(n / 1e3))} KB`;
}

let lastStorageSig = null;

function renderStorageUsage(u) {
  const sig = JSON.stringify(u);
  if (sig === lastStorageSig) return;
  lastStorageSig = sig;
  const banner = document.getElementById("storage-banner");
  banner.className = `pill storage-pill storage-${u.level}`;
  banner.textContent = `DB ${fmtBytes(u.used_bytes)} / ${fmtBytes(u.limit_bytes)}`;
  banner.title = `${fmtBytes(u.free_bytes)} free of the ${fmtBytes(u.limit_bytes)} free-tier limit - click for details`;
  const alertEl = document.getElementById("storage-alert");
  const pct = u.used_pct.toFixed(1);
  const messages = {
    warning: `Database is ${pct}% full (${fmtBytes(u.free_bytes)} left of the free tier). Delete old rounds you have downloaded before it fills up.`,
    critical: `Database is ${pct}% full (${fmtBytes(u.free_bytes)} left). Collection pauses automatically at ${(u.pause_bytes / u.limit_bytes * 100).toFixed(0)}% to avoid the read-only lock - free space now.`,
    paused: `DATA COLLECTION IS PAUSED - database is ${pct}% full. Delete downloaded rounds, then "Reclaim disk space" in Storage. It resumes by itself once there is room.`,
  };
  if (messages[u.level]) {
    alertEl.className = `storage-alert storage-${u.level}`;
    alertEl.textContent = messages[u.level];
  } else {
    alertEl.className = "storage-alert hidden";
    alertEl.textContent = "";
  }
}

async function refreshStorageBanner() {
  try {
    renderStorageUsage(await api("/storage/status"));
  } catch (e) {
    /* banner just keeps its last state */
  }
}
document.getElementById("storage-banner").onclick = () => document.getElementById("btn-storage").click();

function askYesNo(title, text, yesLabel = "Yes", noLabel = "No") {
  return new Promise((resolve) => {
    const modal = document.getElementById("modal-confirm");
    const yes = document.getElementById("confirm-yes");
    const no = document.getElementById("confirm-no");
    document.getElementById("confirm-title").textContent = title;
    document.getElementById("confirm-text").textContent = text;
    yes.textContent = yesLabel;
    no.textContent = noLabel || "No";
    no.style.display = noLabel === null ? "none" : "";
    const done = (answer) => {
      modal.classList.add("hidden");
      yes.onclick = no.onclick = null;
      no.style.display = "";
      resolve(answer);
    };
    yes.onclick = () => done(true);
    no.onclick = () => done(false);
    modal.classList.remove("hidden");
  });
}

let storageRounds = [];
let pendingPoll = null;

async function loadStorage() {
  const msg = document.getElementById("storage-message");
  const data = await api("/storage");
  storageRounds = data.rounds;
  const u = data.usage;
  renderStorageUsage(u);
  const fill = document.getElementById("storage-bar-fill");
  fill.style.width = `${Math.min(100, u.used_pct)}%`;
  fill.className = `storage-bar-fill storage-${u.level}`;
  const top = data.tables.slice(0, 3).map((t) => `${t.name} ${fmtBytes(t.bytes)}`).join(" · ");
  document.getElementById("storage-summary").textContent =
    `Used ${fmtBytes(u.used_bytes)} of ${fmtBytes(u.limit_bytes)} (${u.used_pct.toFixed(1)}%) · ${fmtBytes(u.free_bytes)} free · ` +
    `${fmtBytes(u.usable_bytes)} before collection pauses at ${(u.pause_bytes / u.limit_bytes * 100).toFixed(0)}% (${top})`;
  const h = data.headroom;
  const bits = [];
  if (h.rounds_left != null) bits.push(`room for about ${h.rounds_left} more round${h.rounds_left === 1 ? "" : "s"} at the average size (${fmtBytes(h.avg_round_bytes)})`);
  if (h.days_left != null) bits.push(`at the last 24 hours' collection rate (~${fmtBytes(h.bytes_per_day)}/day) it pauses in about ${h.days_left} day${h.days_left === 1 ? "" : "s"}`);
  document.getElementById("storage-headroom").textContent = bits.length ? bits.join(" · ") : "";
  document.getElementById("storage-table-body").innerHTML = data.rounds
    .map((r, i) => {
      const csv = `/api/export/match-snapshots.csv?round_label=${encodeURIComponent(r.round_label)}`;
      let dl = `<span class="never-downloaded">never</span>`;
      if (r.downloaded_at) {
        const when = new Date(r.downloaded_at).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
        const grown = r.downloaded_snapshots != null ? r.snapshot_count - r.downloaded_snapshots : 0;
        dl = `${when}${grown > 0 ? ` <span class="never-downloaded" title="Snapshots collected after that download">(+${grown.toLocaleString()} since)</span>` : ""}`;
      }
      const del = r.is_active
        ? `<span class="dim" title="Stop tracking this round first (Start New Round)">live - cannot delete</span>`
        : `<button class="btn btn-danger" data-delete-round="${i}">Delete</button>`;
      return `<tr>
        <td>${escapeHtml(r.round_label)}</td>
        <td>${r.match_count}</td>
        <td>${r.snapshot_count.toLocaleString()}</td>
        <td>${fmtBytes(r.est_bytes)}</td>
        <td>${dl}</td>
        <td><a class="btn btn-ghost" data-csv href="${csv}" download>CSV</a> ${del}</td>
      </tr>`;
    })
    .join("");
  const pending = data.pending_delete_matches || 0;
  document.getElementById("btn-reclaim").disabled = pending > 0;
  if (pending > 0) {
    msg.textContent = `Removing ${pending} deleted match${pending === 1 ? "" : "es"} in the background...`;
    if (!pendingPoll) pendingPoll = setTimeout(pollPending, 2000);
  } else {
    msg.textContent = "";
  }
  return data;
}

async function pollPending() {
  pendingPoll = null;
  try {
    const data = await loadStorage();
    if (data && !data.pending_delete_matches) {
      document.getElementById("storage-message").textContent =
        "Deleted data cleared. Run \"Reclaim disk space\" to lower the size meter.";
    }
  } catch (e) {
    /* modal may be closed or the server restarting; stop polling */
  }
}

document.getElementById("btn-storage").onclick = () => {
  document.getElementById("modal-storage").classList.remove("hidden");
  loadStorage().catch((e) => (document.getElementById("storage-message").textContent = `Could not load storage: ${e.message}`));
};
document.getElementById("btn-storage-close").onclick = () =>
  document.getElementById("modal-storage").classList.add("hidden");

document.getElementById("storage-table-body").onclick = async (ev) => {
  if (ev.target.closest("[data-csv]")) {
    // the server records the download when it serves the file; refresh the "Downloaded" column afterwards
    setTimeout(() => loadStorage().catch(() => {}), 2500);
    return;
  }
  const btn = ev.target.closest("[data-delete-round]");
  if (!btn) return;
  const r = storageRounds[Number(btn.dataset.deleteRound)];
  const msg = document.getElementById("storage-message");
  const sure = await askYesNo(
    "Are you sure you want to delete this round?",
    `${r.round_label}\n${r.match_count} matches, ${r.snapshot_count.toLocaleString()} snapshots (~${fmtBytes(r.est_bytes)}). This cannot be undone.`,
    "Yes, delete"
  );
  if (!sure) return;
  const neverDownloaded = !r.downloaded_at;
  if (neverDownloaded) {
    const ok = await askYesNo(
      "This round has never been downloaded",
      `If you delete "${r.round_label}", this data is gone for good - there is no copy anywhere else.\n\nIs it really okay to delete it without a download?`,
      "Yes, delete anyway"
    );
    if (!ok) {
      msg.textContent = "Not deleted - download the CSV first if you want to keep this round.";
      return;
    }
  }
  btn.disabled = true;
  try {
    const out = await api(
      `/rounds?round_label=${encodeURIComponent(r.round_label)}` + (neverDownloaded ? "&allow_undownloaded=true" : ""),
      { method: "DELETE" }
    );
    const data = await loadStorage();
    if (!data.pending_delete_matches) {
      msg.textContent = `Deleted ${out.deleted_matches} matches. Run "Reclaim disk space" to lower the size meter.`;
    }
    await loadRounds();
    await loadSummary();
    loadScorecard();
    await loadDownloadRounds();
  } catch (e) {
    btn.disabled = false;
    msg.textContent = `Delete failed: ${e.message}`;
  }
};

document.getElementById("btn-reclaim").onclick = async () => {
  const msg = document.getElementById("storage-message");
  const go = await askYesNo(
    "Reclaim disk space?",
    "This briefly locks the data tables while they are rewritten (live polling pauses until it finishes) and can take a minute on a large database.",
    "Yes, reclaim"
  );
  if (!go) return;
  const btn = document.getElementById("btn-reclaim");
  btn.disabled = true;
  msg.textContent = "Reclaiming...";
  try {
    const out = await api("/storage/reclaim", { method: "POST" });
    await loadStorage();
    let text = `Database size ${fmtBytes(out.before_bytes)} -> ${fmtBytes(out.after_bytes)}.`;
    if (out.skipped && out.skipped.length) {
      text += " Not rewritten (a compact copy needs free space the database does not have): " +
        out.skipped.map((t) => `${t.table} needs ~${fmtBytes(t.needs_bytes)}, ${fmtBytes(t.free_bytes)} available`).join("; ") +
        ". Delete more downloaded rounds first.";
    }
    msg.textContent = text;
  } catch (e) {
    msg.textContent = `Reclaim failed: ${e.message}`;
  } finally {
    btn.disabled = false;
  }
};

// ---------------------------------------------------------------------------
// Discovery
// ---------------------------------------------------------------------------

let discoveredMatches = [];

document.getElementById("btn-discovery").onclick = () => {
  document.getElementById("modal-discovery").classList.remove("hidden");
  loadSavedLeagues();
};
document.getElementById("btn-discovery-close").onclick = () =>
  document.getElementById("modal-discovery").classList.add("hidden");

async function loadSavedLeagues(checkIds) {
  const leagues = await api("/saved-leagues");
  const list = document.getElementById("saved-leagues-list");
  if (!leagues.length) {
    list.innerHTML = `<div class="league-row dim">No leagues saved yet - use "+ Add league" below.</div>`;
    return;
  }
  const toCheck = new Set(checkIds || []);
  list.innerHTML = leagues
    .map(
      (l) => `
      <div class="league-row">
        <label>
          <input type="checkbox" value="${l.league_id}" ${toCheck.has(l.league_id) ? "checked" : ""} />
          ${l.league_name} <span class="dim">#${l.league_id}</span>
        </label>
        <button class="league-remove" data-id="${l.league_id}" title="Remove from saved list">✕</button>
      </div>`
    )
    .join("");

  list.querySelectorAll(".league-remove").forEach((btn) => {
    btn.onclick = async () => {
      await api(`/saved-leagues/${btn.dataset.id}`, { method: "DELETE" });
      loadSavedLeagues();
    };
  });
}

document.getElementById("btn-import-leagues").onclick = async () => {
  const btn = document.getElementById("btn-import-leagues");
  const status = document.getElementById("import-leagues-status");
  btn.disabled = true;
  status.textContent = "Reading Pinnacle's league list…";
  try {
    const out = await api("/saved-leagues/import-pinnacle", { method: "POST" });
    status.textContent = `Pinnacle lists ${out.fetched} soccer leagues with matches now: ${out.added.length} added, ${out.already_saved} were already saved${out.skipped_special ? `, ${out.skipped_special} special-market entries skipped` : ""}.`;
    await loadSavedLeagues();
  } catch (err) {
    status.textContent = `Could not import: ${err.message}`;
  }
  btn.disabled = false;
};

document.getElementById("btn-toggle-add-league").onclick = () => {
  document.getElementById("add-league-form").classList.toggle("hidden");
};

document.getElementById("btn-save-league").onclick = async () => {
  const idInput = document.getElementById("in-new-league-id");
  const nameInput = document.getElementById("in-new-league-name");
  const league_id = Number(idInput.value.trim());
  const league_name = nameInput.value.trim();
  if (!league_id || !league_name) {
    alert("Both a numeric league ID and a name are required.");
    return;
  }
  await api("/saved-leagues", { method: "POST", body: JSON.stringify({ league_id, league_name }) });
  idInput.value = "";
  nameInput.value = "";
  document.getElementById("add-league-form").classList.add("hidden");
  await loadSavedLeagues([league_id]);
};

document.getElementById("btn-fetch-leagues").onclick = async () => {
  const ids = Array.from(document.querySelectorAll("#saved-leagues-list input[type=checkbox]:checked")).map(
    (el) => el.value
  );
  if (!ids.length) {
    document.getElementById("discovery-results").innerHTML = `<div class="dim">Tick at least one league above first.</div>`;
    return;
  }
  discoveredMatches = [];
  const container = document.getElementById("discovery-results");
  container.innerHTML = "Fetching…";
  try {
    for (const leagueId of ids) {
      const matches = await api(`/leagues/${leagueId}/matchups`);
      // The Arcadia /matchups list mixes real fixtures with their "special"
      // sub-markets (Draw No Bet, team props, etc.) - every special repeats
      // the same `parent` object holding the actual match. Resolve through
      // `.parent` (falling back to the entry itself when there's no parent,
      // i.e. this entry already IS the main fixture) and dedupe by that
      // resolved id, since many specials otherwise repeat the same match.
      const seen = new Map();
      for (const m of matches) {
        const main = m.parent || m;
        const participants = main.participants || [];
        const home = participants.find((p) => p.alignment === "home");
        const away = participants.find((p) => p.alignment === "away");
        if (!home || !away || seen.has(main.id)) continue;
        seen.set(main.id, {
          pinnacle_matchup_id: main.id,
          home_team: home.name,
          away_team: away.name,
          start_time: main.startTime,
          league_id: m.league?.id ?? Number(leagueId),
          league_name: m.league?.name ?? "",
        });
      }
      discoveredMatches.push(...seen.values());
    }
    container.innerHTML = discoveredMatches
      .map(
        (m, i) => `
        <label>
          <input type="checkbox" data-idx="${i}" />
          ${new Date(m.start_time).toLocaleString()} — ${m.home_team} vs ${m.away_team}
          <span class="dim">(${m.league_name})</span>
        </label>`
      )
      .join("");
  } catch (e) {
    container.innerHTML = `<div class="dim">Fetch failed: ${e.message}</div>`;
  }
};

document.getElementById("btn-add-selected").onclick = async () => {
  const checked = Array.from(document.querySelectorAll("#discovery-results input:checked")).map(
    (el) => discoveredMatches[Number(el.dataset.idx)]
  );
  if (!checked.length) return;
  const mjp_round_label = document.getElementById("in-round-label").value.trim() || null;
  await api("/monitored-matches", {
    method: "POST",
    body: JSON.stringify({ matches: checked, mjp_round_label }),
  });
  document.getElementById("modal-discovery").classList.add("hidden");
  await loadRounds(mjp_round_label || "(unlabeled)");
  loadSummary();
};

// ---------------------------------------------------------------------------
// Drill-down
// ---------------------------------------------------------------------------

function destroyCharts() {
  charts.forEach((c) => c.remove());
  charts = [];
}

function makeChart(elId, store = charts) {
  const el = document.getElementById(elId);
  el.innerHTML = "";
  const chart = LightweightCharts.createChart(el, {
    width: el.clientWidth,
    height: el.clientHeight,
    layout: { background: { color: "#ffffff" }, textColor: "#2b3c33", fontSize: 14, fontFamily: '"IBM Plex Sans", "Segoe UI", system-ui, sans-serif' },
    grid: { vertLines: { color: "#e6ece8" }, horzLines: { color: "#e6ece8" } },
    rightPriceScale: { borderColor: "#c8d4cd" },
    leftPriceScale: { visible: false, borderColor: "#c8d4cd" },
    timeScale: { borderColor: "#c8d4cd", timeVisible: true },
  });
  store.push(chart);
  return chart;
}

function lineOn(chart, data, color, opts = {}) {
  const series = chart.addLineSeries({ color, lineWidth: 2, ...opts });
  series.setData(data);
  return series;
}

function setLegend(elId, entries) {
  // entries: [{ color, label }, ...] - lightweight-charts has no built-in
  // legend, so this just renders colored dots next to labels above the
  // chart, in the same order/colors the series were plotted in.
  const el = document.getElementById(elId);
  if (!el) return;
  el.innerHTML = entries
    .map((e) => `<span class="swatch">${e.dashed ? `<span class="dash" style="border-top-color:${e.color}"></span>` : `<span class="dot" style="background:${e.color}"></span>`}${e.label}</span>`)
    .join("");
}

function renderCards(detail) {
  const sig = detail.latest_signals || {};
  const cardsEl = document.getElementById("dd-cards");
  const ah = sig.ah_line_shift?.detail_json || {};
  const x2 = sig.x2_displacement?.detail_json || {};
  const fav = sig.favorite_strength?.detail_json || {};
  const favTeamName = fav.favorite === "home" ? detail.matchup.home_team
    : fav.favorite === "away" ? detail.matchup.away_team : null;
  const x2HistoryDropdown = renderHistoryDropdown(detail.x2_transitions);
  const fmtWhen = (iso) => new Date(iso).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const teamFor = { home: detail.matchup.home_team, draw: "Draw", away: detail.matchup.away_team };
  const steam = detail.steam_moves || [];
  const swingLine = (sw, ranked) =>
    `<li class="steam-swing${ranked ? " is-ranked" : ""}">` +
    (sw.timing ? timingTag(sw.timing) : "") +
    ` <span class="steam-mag-sm">${sw.change_pp < 0 ? "−" : "+"}${sw.magnitude_pp.toFixed(2)}pp</span>` +
    `<span class="sub"> ${fmtWhen(sw.from)} → ${fmtWhen(sw.to)}${sw.hours_before_kickoff != null ? ` · finished ${fmtHoursBefore(sw.hours_before_kickoff)} before kickoff` : ""}${ranked ? " · ranked on this one" : ""}</span></li>`;
  const steamRows = steam.length
    ? `<ol class="steam-list">${steam
        .map(
          (m) =>
            `<li><div class="steam-head"><span class="steam-dot"></span><strong>${escapeHtml(teamFor[m.side])}</strong> <span class="steam-mag">+${m.magnitude_pp.toFixed(2)}pp</span>${m.timing ? steamTag(m.timing, m.magnitude_pp, true) : ""}</div>` +
            `<ul class="steam-swings">${(m.swings || []).map((sw, i) => swingLine(sw, i === 0)).join("")}</ul></li>`
        )
        .join("")}</ol>
       <div class="sub steam-explain">Each side is ranked on its biggest steam swing (the number in bold); the list under it shows every steam swing it had. <strong>Early</strong> = the swing finished more than 3 h before kickoff, <strong>late</strong> = within the last 3 h.</div>`
    : `<div class="value dim">No steam move yet</div><div class="sub">A steam move is a fast swing of 0.8pp or more on a 1X2 line, seen in the 1X2 chart below.</div>`;

  cardsEl.innerHTML = `
    <div class="card card-wide card-steam">
      <h4>Steam moves <span class="pill-experimental">ranked by size</span></h4>
      ${steamRows}
    </div>
    <div class="card card-experimental">
      <h4>Favorite <span class="pill-experimental">${fav.lead_change ? "hard rule: flipped" : "early read"}</span></h4>
      <div class="value">${favTeamName ? `${favTeamName} (${fav.favorite})` : "Pick'em — no favorite"}</div>
      <div class="sub">${fav.opening_line != null ? `opening AH line ${fmtNum(fav.opening_line)}` : "—"}${fav.favorite_prob != null ? ` · ${fmtPct(fav.favorite_prob)} win prob (1X2, at ${fav.lead_change ? "current" : "open"})` : ""}</div>
      ${fav.lead_change && fav.lead_change_gap_pp != null
        ? `<div class="sub">⚠ 1X2 lead changed from ${fav.opening_favorite || "pick'em"} by ${fav.lead_change_gap_pp.toFixed(2)}pp - overriding the opening line per the hard rule in RESEARCH_FINDINGS.md section 10</div>`
        : `<div class="sub">Backtested on 115 real matches: right 68.1% of non-draw matches, improving with a bigger line - see RESEARCH_FINDINGS.md</div>`}
      ${fav.confidence && fav.confidence !== "none" && fav.confirming_move_pp != null
        ? `<div class="sub">✓ confidence: <strong>${fav.confidence}</strong> - a ${fav.confirming_move_pp.toFixed(2)}pp 1X2 swing confirmed this favorite (backtested 73-80% right at this size, section 12)</div>`
        : `<div class="sub">confidence: none - no sizeable confirming 1X2 swing seen yet</div>`}
    </div>
    <div class="card">
      <h4>AH line shift</h4>
      <div class="value">${ah.opening !== undefined ? `${fmtNum(ah.opening)} → ${fmtNum(ah.current)}` : "—"}</div>
      <div class="sub">shift ${fmtNum(ah.shift)} / direction ${ah.direction || "—"}</div>
      ${ah.prob_fallback_used
        ? `<div class="sub">ℹ line hasn't moved, but the price at that line has: ${ah.prob_fallback?.direction
            ? `${fmtPp(ah.prob_fallback.magnitude)} toward ${ah.prob_fallback.direction} — this is what's driving the score`
            : "not enough movement there either"}</div>`
        : ""}
    </div>
    <div class="card">
      <h4>1X2 displacement</h4>
      <div class="value">${fmtPp(x2.home_pp)} H / ${fmtPp(x2.draw_pp)} D / ${fmtPp(x2.away_pp)} A</div>
      <div class="sub">from true opening line</div>
      ${x2.swung_back ? `<div class="sub">⚠ swung back: peaked at ${fmtPp(x2.peak_pp)} ${x2.peak_side} earlier, since retraced — not scored, shown for context only</div>` : ""}
      ${x2HistoryDropdown}
    </div>
  `;
}

function renderRawTable(rows) {
  const body = document.getElementById("raw-table-body");
  body.innerHTML = rows
    .map(
      (r) => `
      <tr>
        <td>${new Date(r.captured_at).toLocaleString()}</td>
        <td class="dim">${r.market_key || ""}</td>
        <td>${r.market_type}</td>
        <td>${r.period}</td>
        <td>${r.is_alternate ? "alt" : "main"}</td>
        <td>${r.status || ""}</td>
        <td>${fmtNum(r.home_price)}</td>
        <td>${fmtNum(r.draw_price)}</td>
        <td>${fmtNum(r.away_price)}</td>
        <td>${fmtNum(r.home_points)}</td>
        <td>${fmtNum(r.limit_amount, 0)}</td>
        <td>${r.fair_home_prob != null ? fmtPct(r.fair_home_prob * 100) : "—"}</td>
        <td>${r.fair_draw_prob != null ? fmtPct(r.fair_draw_prob * 100) : "—"}</td>
        <td>${r.fair_away_prob != null ? fmtPct(r.fair_away_prob * 100) : "—"}</td>
      </tr>`
    )
    .join("");
}

const MARGIN_MARKETS = {
  moneyline_main: {
    hasLine: false,
    picks: [
      { price: "home_price", fair: "fair_home_prob", color: "#00794a", label: (h) => `${h} (Home)` },
      { price: "draw_price", fair: "fair_draw_prob", color: "#b88a00", label: () => "Draw" },
      { price: "away_price", fair: "fair_away_prob", color: "#c42e08", label: (h, a) => `${a} (Away)` },
    ],
  },
  spread_main: {
    hasLine: true,
    picks: [
      { price: "home_price", fair: "fair_home_prob", color: "#00794a", label: (h) => `${h} (Home)` },
      { price: "away_price", fair: "fair_away_prob", color: "#c42e08", label: (h, a) => `${a} (Away)` },
    ],
  },
  total_main: {
    hasLine: true,
    picks: [
      { price: "home_price", fair: "fair_home_prob", color: "#00794a", label: () => "Over" },
      { price: "away_price", fair: "fair_away_prob", color: "#c42e08", label: () => "Under" },
    ],
  },
};


// One row per usable snapshot: total margin (sum of 1/price - 1) and, per pick,
// its margin (price-implied minus de-vigged fair probability, in pp), its
// share of the total, and its margin as a % of stake: the average loss per 100
// staked at that price if the fair probability is right (1 - fair x odds).
function computeMarginRows(series, market) {
  const cfg = MARGIN_MARKETS[market];
  const rows = [];
  for (const s of series || []) {
    if (s.status === "suspended") continue;
    if (cfg.picks.some((p) => s[p.price] == null || s[p.fair] == null)) continue;
    const prices = cfg.picks.map((p) => Number(s[p.price]));
    const fairs = cfg.picks.map((p) => Number(s[p.fair]));
    if (prices.some((v) => !(v > 1)) || fairs.some((v) => !Number.isFinite(v))) continue;
    const imp = prices.map((v) => 1 / v);
    const total = imp.reduce((a, b) => a + b, 0) - 1;
    const row = { captured_at: s.captured_at, total: total * 100 };
    imp.forEach((v, i) => {
      row[`pp_${i}`] = (v - fairs[i]) * 100;
      row[`odds_${i}`] = prices[i];
      row[`fair_${i}`] = fairs[i] * 100;
      row[`cost_${i}`] = (1 - fairs[i] / v) * 100;
      row[`share_${i}`] = total > 1e-9 ? ((v - fairs[i]) / total) * 100 : null;
    });
    rows.push(row);
  }
  return rows;
}

const MARGIN_VIEWS = [
  { market: "moneyline_main", id: "1x2", name: "1X2", color: "#7a3fd0" },
  { market: "spread_main", id: "ah", name: "Asian handicap", color: "#0a7cba" },
  { market: "total_main", id: "tot", name: "Total goals", color: "#b88a00" },
];

// The AH and goal-total lines can move, which changes what is being priced; one marker per change on the margin chart.
function lineChangeMarkers(series, market) {
  if (!MARGIN_MARKETS[market].hasLine) return [];
  const out = [];
  let prev = null;
  for (const s of series || []) {
    if (s.status === "suspended" || s.home_points == null) continue;
    const v = Number(s.home_points);
    if (prev !== null && v !== prev) {
      out.push({ time: toUnixSeconds(s.captured_at), position: "belowBar", color: "#566a60", shape: "square", text: `${prev > 0 && market === "spread_main" ? "+" : ""}${prev} → ${v > 0 && market === "spread_main" ? "+" : ""}${v}` });
    }
    prev = v;
  }
  return out;
}

function lineSummary(series) {
  const pts = (series || []).filter((s) => s.status !== "suspended" && s.home_points != null).map((s) => Number(s.home_points));
  if (!pts.length) return null;
  let changes = 0;
  for (let i = 1; i < pts.length; i++) if (pts[i] !== pts[i - 1]) changes++;
  return { first: pts[0], last: pts[pts.length - 1], changes };
}

const LINE_DASHED = 2; // LightweightCharts.LineStyle.Dashed

// Margin figures are shown to three decimals everywhere (axes, hover line, summary, comparison table): nothing is rounded to a whole number.
const fmtMargin = (v) => Number(v).toFixed(3);

// The "How to read this chart" text under each margin chart, with a worked example from the pick with the longest odds in the latest snapshot.
function marginHowTo(cfg, name, last) {
  const two = cfg.picks.length === 2;
  const i = cfg.picks.map((p, k) => k).sort((a, b) => last[`odds_${b}`] - last[`odds_${a}`])[0];
  const implied = 100 / last[`odds_${i}`];
  const sum = (key) => cfg.picks.reduce((t, p, k) => t + last[`${key}_${k}`], 0);
  const row = (label, bet, worth, extra) => `<tr><td data-label="Pick" class="odds-book">${label}</td><td data-label="You bet" class="odds-num">${fmtMargin(bet)}</td><td data-label="Really worth" class="odds-num">${fmtMargin(worth)}</td><td data-label="Extra" class="odds-num">${fmtMargin(extra)}</td></tr>`;
  return `<p><strong>In simple words:</strong> the bookie sells every bet for a bit more than it is worth. That extra is the <strong>margin</strong>.</p>
    <p><strong>Think of a coin toss.</strong> Fair odds are 2.00, but the bookie gives 1.90. One person bets 100 on heads, another bets 100 on tails. The bookie collects 200, pays the winner 190 and keeps 10. That is 5 out of every 100 staked.</p>
    <p><strong>Now this match, at the latest odds.</strong> This is what you would bet on each pick to get 100 back if it wins:</p>
    <table class="odds-table margin-simple-table"><thead><tr><th>Pick</th><th>You bet</th><th>Really worth</th><th>Extra</th></tr></thead><tbody>${cfg.picks.map((p, k) => row(`<span class="dot" style="background:${p.color}"></span> ${name(k)}`, 100 / last[`odds_${k}`], last[`fair_${k}`], last[`pp_${k}`])).join("")}${row(two ? "Both together" : "All three together", 100 + last.total, sum("fair"), last.total)}</tbody></table>
    <p>Every margin number comes from that table:</p><ul>
    <li><strong>Total margin</strong> (thick dashed line, left axis) is the extra on ${two ? "both picks" : "all three picks"} together: ${fmtMargin(last.total)}%. It tells you how expensive the whole match is.</li>
    <li><strong>Points</strong> (thin dashed lines, left axis) is the extra on one pick when you bet just enough to get 100 back. The points add up to the total margin.</li>
    <li><strong>Share</strong> (solid lines, right axis) is that pick's slice of the total margin. The shares add up to 100%.</li>
    <li><strong>% of stake</strong> (solid lines, lower chart) is the extra when you bet a full 100 on one pick: what you lose on average per 100, over many bets. It does not add up to anything, so read each pick on its own.</li></ul>
    <p><strong>Points and % of stake are the same extra, for two bet sizes.</strong> Take ${name(i)} at ${fmtMargin(last[`odds_${i}`])}. You bet only ${fmtMargin(implied)} to get 100 back, and ${fmtMargin(last[`pp_${i}`])} of that is extra. A full 100 is ${fmtMargin(last[`odds_${i}`])} times bigger, so the extra is too: ${fmtMargin(last[`pp_${i}`])} × ${fmtMargin(last[`odds_${i}`])} = ${fmtMargin(last[`cost_${i}`])}% of stake (worked out before rounding). That is why long odds can look ordinary in points but expensive in % of stake.</p>
    <p><strong>Which one to read:</strong></p><ul>
    <li>How expensive is the whole match? <strong>Total margin.</strong></li>
    <li>How is it split between the picks? <strong>Points</strong> or <strong>Share.</strong></li>
    <li>What does a bet on this pick cost me? <strong>% of stake.</strong></li></ul>
    <p>They only tell you what a bet costs. None of them tells you who will win.</p>
    <p><strong>What is normal:</strong></p><ul>
    <li>The total usually falls as kickoff gets closer.</li>
    <li>Points and share sit near ${two ? "half" : "a third"} each${two ? "" : ", less evenly when there is a heavy favourite"}.</li>
    <li>The longest odds always have the highest % of stake here, because of how the split is calculated. A low share on a longshot is not a sign of value.</li>
    <li>When the odds move, the split moves too, because it is calculated from the same odds. It is not a separate signal.</li>
    ${cfg.hasLine ? "<li>Grey squares mark each change of the line, which changes what is being priced.</li>" : ""}</ul>
    <p><strong>Keep in mind:</strong> "Really worth" is this tool's fair probability, an estimate. Pinnacle does not publish how it splits its margin; the split comes from this tool's formula.${two ? "" : " On 156,201 past matches that formula fitted real results as well as an even split."} No predictive value was found in the split (RESEARCH_FINDINGS.md sections 14 and 17).</p>
    <p>Move over or tap either chart to read every value at that moment in the line under them.</p>`;
}

// Latest value of every margin figure per pick, with the opening value under it.
function marginPickTable(cfg, name, first, last) {
  const cell = (label, key, unit) => `<td data-label="${label}" class="odds-num"><strong>${last[key] == null ? "—" : fmtMargin(last[key]) + unit}</strong><span class="dim small">open ${first[key] == null ? "—" : fmtMargin(first[key]) + unit}</span></td>`;
  const body = cfg.picks.map((p, i) => `<tr><td data-label="Pick" class="odds-book"><span class="dot" style="background:${p.color}"></span> ${name(i)}</td>` +
    cell("Odds", `odds_${i}`, "") + cell("Points", `pp_${i}`, "") + cell("% of stake", `cost_${i}`, "%") + cell("Share", `share_${i}`, "%") + `</tr>`).join("");
  return `<table class="odds-table margin-pick-table"><thead><tr><th>Pick</th><th>Odds</th><th>Points</th><th>% of stake</th><th>Share</th></tr></thead><tbody>${body}</tbody></table>`;
}

// Two charts with the same time axis: they scroll, zoom and show the crosshair together.
// valueOf(series, time) gives the height at which the other chart's crosshair is drawn.
function linkCharts(a, aSeries, b, bSeries, valueOf, onTime) {
  let busy = false;
  const follow = (from, to) => from.timeScale().subscribeVisibleLogicalRangeChange((r) => {
    if (busy || !r) return;
    busy = true;
    to.timeScale().setVisibleLogicalRange(r);
    busy = false;
  });
  follow(a, b);
  follow(b, a);
  const cross = (from, to, toSeries) => from.subscribeCrosshairMove((param) => {
    if (busy) return;
    const none = !param || param.time === undefined || param.time === null;
    const at = none ? null : valueOf(toSeries, Number(param.time));
    busy = true;
    if (none || at === null) to.clearCrosshairPosition();
    else to.setCrosshairPosition(at, param.time, toSeries);
    busy = false;
    onTime(none ? null : Number(param.time));
  });
  cross(a, b, bSeries);
  cross(b, a, aSeries);
}

const MARGIN_AXIS_WIDTH = 88; // same on both margin charts, so a moment sits at the same place in each

// Per market, two linked charts. Upper: LEFT axis, dashed lines: the total margin (%) and each pick's margin (pp); RIGHT axis, solid lines: each pick's
// share of the total margin (%). Lower, solid lines: each pick's margin as % of stake, on its own axis because a longshot can reach 30% and would
// flatten the rest. Hovering either fills the line under them with every value at that moment.
function drawMarginChart(detail, market, id, color) {
  const cfg = MARGIN_MARKETS[market];
  const series = (detail.series || {})[market];
  const rows = computeMarginRows(series, market);
  const home = detail.matchup.home_team;
  const away = detail.matchup.away_team;
  const cutoffs = detail.betslip_cutoffs;
  const ls = lineSummary(series);
  const lineText = ls ? ` · line ${ls.first} → ${ls.last} (${ls.changes} change${ls.changes === 1 ? "" : "s"})` : "";
  const sh = (r, i) => (r[`share_${i}`] == null ? "—" : `${fmtMargin(r[`share_${i}`])}%`);
  const name = (i) => escapeHtml(cfg.picks[i].label(home, away));
  const note = document.getElementById(`note-margin-${id}`);
  const table = document.getElementById(`table-margin-${id}`);
  const summary = document.getElementById(`summary-margin-${id}`);
  const readout = document.getElementById(`readout-margin-${id}`);
  if (rows.length === 0) {
    summary.textContent = "No usable snapshots for this market yet.";
    readout.textContent = "";
    document.getElementById(`legend-margin-${id}`).innerHTML = "";
    document.getElementById(`chart-margin-${id}`).innerHTML = "";
    document.getElementById(`chart-cost-${id}`).innerHTML = "";
    document.getElementById(`legend-cost-${id}`).innerHTML = "";
    note.innerHTML = "";
    table.innerHTML = "";
    return { rows, line: ls };
  }
  const first = rows[0];
  const last = rows[rows.length - 1];
  summary.textContent = `Total margin ${fmtMargin(first.total)}% at open → ${fmtMargin(last.total)}% latest${cfg.hasLine ? lineText : ""}`;
  note.innerHTML = marginHowTo(cfg, name, last);
  table.innerHTML = marginPickTable(cfg, name, first, last);

  const c = makeChart(`chart-margin-${id}`);
  const leftFmt = { type: "custom", minMove: 0.001, formatter: (v) => fmtMargin(v) };
  const rightFmt = { type: "custom", minMove: 0.001, formatter: (v) => `${fmtMargin(v)}%` };
  const noGuide = { priceLineVisible: false }; // the library's dotted "latest value" guides would look like the dashed margin lines; the value labels stay
  const sTotal = lineOn(c, toSeriesData(rows, "total"), color || COLOR_LINE, { priceScaleId: "left", lineWidth: 3, lineStyle: LINE_DASHED, priceFormat: leftFmt, ...noGuide });
  cfg.picks.forEach((p, i) => lineOn(c, toSeriesData(rows, `pp_${i}`), p.color, { priceScaleId: "left", lineStyle: LINE_DASHED, priceFormat: leftFmt, ...noGuide }));
  cfg.picks.forEach((p, i) => lineOn(c, toSeriesData(rows, `share_${i}`), p.color, { priceFormat: rightFmt, ...noGuide }));
  const costChart = makeChart(`chart-cost-${id}`);
  const costSeries = cfg.picks.map((p, i) => lineOn(costChart, toSeriesData(rows, `cost_${i}`), p.color, { priceFormat: rightFmt, ...noGuide }));
  c.priceScale("left").applyOptions({ scaleMargins: { top: 0.1, bottom: 0.18 } }); // room for the stacked value labels at the bottom
  for (const ch of [c, costChart]) {
    ch.priceScale("left").applyOptions({ visible: true, minimumWidth: MARGIN_AXIS_WIDTH });
    ch.priceScale("right").applyOptions({ minimumWidth: MARGIN_AXIS_WIDTH });
  }
  const markers = [...cutoffMarkers(rows, "total", cutoffs, (v) => `${fmtMargin(v)}%`), ...lineChangeMarkers(series, market)].sort((a, b) => a.time - b.time);
  try {
    sTotal.setMarkers(markers);
  } catch (err) {
    /* a marker outside the plotted range is simply not drawn */
  }
  const solid = (clr) => `<span class="dash dash-solid" style="border-top-color:${clr}"></span>`;
  const dash = (clr) => `<span class="dash" style="border-top-color:${clr}"></span>`;
  document.getElementById(`legend-margin-${id}`).innerHTML =
    `<div class="legend-row"><span class="legend-group">Left axis, dashed:</span><span class="swatch">${dash(color || COLOR_LINE)}Total margin (%)</span>` +
    cfg.picks.map((p, i) => `<span class="swatch">${dash(p.color)}${name(i)} margin (points)</span>`).join("") + `</div>` +
    `<div class="legend-row"><span class="legend-group">Right axis, solid:</span>` +
    cfg.picks.map((p, i) => `<span class="swatch">${solid(p.color)}${name(i)} share of the margin (%)</span>`).join("") + `</div>`;
  document.getElementById(`legend-cost-${id}`).innerHTML =
    `<div class="legend-row"><span class="legend-group">Margin as % of stake, solid:</span>` + cfg.picks.map((p, i) => `<span class="swatch">${solid(p.color)}${name(i)}</span>`).join("") + `</div>`;

  const times = rows.map((r) => toUnixSeconds(r.captured_at));
  const rowAt = (t) => {
    let lo = 0;
    let hi = times.length - 1;
    let ans = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (times[mid] <= t) {
        ans = mid;
        lo = mid + 1;
      } else hi = mid - 1;
    }
    return ans >= 0 ? rows[ans] : null;
  };
  const show = (row, label) => {
    readout.innerHTML = row
      ? `<span class="dim">${label}</span> · Total margin <strong>${fmtMargin(row.total)}%</strong> · ` +
        cfg.picks.map((p, i) => `<span class="pick"><span class="dot" style="background:${p.color}"></span><strong>${escapeHtml(p.label(home, away))}</strong></span> ${fmtMargin(row[`pp_${i}`])} points, ${fmtMargin(row[`cost_${i}`])}% of stake, share ${sh(row, i)}`).join(" · ")
      : "";
  };
  show(last, "latest");
  const heightAt = (series_, t) => rowAt(t)?.[series_ === sTotal ? "total" : "cost_0"] ?? null;
  linkCharts(c, sTotal, costChart, costSeries[0], heightAt, (t) => (t === null ? show(last, "latest") : show(rowAt(t), fmtShort(new Date(t * 1000).toISOString()))));
  return { rows, line: ls };
}

// One chart with the total margin of all three markets, and a small table of how each moved.
function drawMarginCompare(results) {
  const c = makeChart("chart-margin-compare");
  const entries = [];
  for (const v of MARGIN_VIEWS) {
    const r = results[v.market];
    if (r && r.rows.length) {
      lineOn(c, toSeriesData(r.rows, "total"), v.color);
      entries.push({ color: v.color, label: `${v.name} total margin (%)` });
    }
  }
  setLegend("legend-margin-compare", entries);
  const body = MARGIN_VIEWS.map((v) => {
    const r = results[v.market];
    if (!r || !r.rows.length) return `<tr><td data-label="Market" class="odds-book">${v.name}</td><td colspan="4" class="dim">No usable snapshots yet</td></tr>`;
    const t = r.rows.map((x) => x.total);
    const first = t[0];
    const last = t[t.length - 1];
    const line = r.line ? `${r.line.first} → ${r.line.last} (${r.line.changes})` : "—";
    return `<tr><td data-label="Market" class="odds-book"><span class="dot" style="background:${v.color}"></span> ${v.name}</td>
      <td data-label="Open" class="odds-num">${fmtMargin(first)}%</td><td data-label="Latest" class="odds-num">${fmtMargin(last)}% <span class="odds-edge dim">${last - first >= 0 ? "+" : "−"}${fmtMargin(Math.abs(last - first))}</span></td>
      <td data-label="Range" class="odds-num">${fmtMargin(Math.min(...t))}–${fmtMargin(Math.max(...t))}%</td><td data-label="Line (changes)" class="odds-num">${line}</td></tr>`;
  }).join("");
  document.getElementById("margin-compare-table").innerHTML =
    `<table class="odds-table margin-compare-table"><thead><tr><th>Market</th><th>Open</th><th>Latest</th><th>Range</th><th>Line (changes)</th></tr></thead><tbody>${body}</tbody></table>`;
}

// Each market's margin chart sits in that market's group beside its fair-probability chart; the comparison across markets sits last.
function renderMarginSection(detail) {
  const results = {};
  for (const v of MARGIN_VIEWS) results[v.market] = drawMarginChart(detail, v.market, v.id, v.color);
  drawMarginCompare(results);
}

const COLOR_HOME = "#00794a";
const COLOR_DRAW = "#b88a00";
const COLOR_AWAY = "#c42e08";
const COLOR_LINE = "#7a3fd0";

// Move shapes (see velocity_shape() in app/signals.py) and the line colour each
// one gets on the 1X2 fair-probability chart while it applies.
const MOVE_SHAPES = {
  steam: { color: "#e0218a", label: "Steam", desc: "fast move, mostly within the last few hours" },
  building: { color: "#0a8fd0", label: "Building", desc: "move still in progress" },
  drift: { color: "#6a30cc", label: "Drift", desc: "older move that has gone quiet" },
  reversal: { color: "#6b2a10", label: "Reversal", desc: "recently backing off the move" },
  swung_back: { color: "#14231b", label: "Swung back", desc: "swung away from the opening line and came back" },
};

// Points inside a move's time span get that shape's colour; the segment ending
// at a point takes the point's colour, so a span (from, to] colours exactly the
// stretch from the moment the shape appeared until it stopped. Everything else
// keeps the line's normal colour.
function moveColoredData(rows, field, side, timeline) {
  const data = toSeriesData(rows, field).map((d) => ({ ...d, value: d.value * 100 }));
  const spans = (timeline || [])
    .filter((g) => g.side === side && MOVE_SHAPES[g.label])
    .map((g) => ({ from: toUnixSeconds(g.from), to: toUnixSeconds(g.to), color: MOVE_SHAPES[g.label].color }));
  if (!spans.length) return data;
  for (const d of data) {
    const span = spans.find((g) => d.time > g.from && d.time <= g.to);
    if (span) d.color = span.color;
  }
  return data;
}

// A line with its move colours. The chart library gives the value label on the axis, the dotted guide and the hover dot the colour of the line's last point,
// so with a move in progress they no longer say whose value it is. A second, undrawn line with the same values carries those three in the side's own colour.
function moveLineOn(chart, data, color) {
  const series = lineOn(chart, data, color, { lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false });
  lineOn(chart, data.map(({ time, value }) => ({ time, value })), color, { lineVisible: false });
  return series;
}

function renderMoveKey(timeline, detail) {
  const key = document.getElementById("key-1x2-moves");
  const notes = document.getElementById("notes-1x2-moves");
  if (!key) return;
  const present = new Set((timeline || []).map((g) => g.label));
  key.innerHTML =
    Object.entries(MOVE_SHAPES)
      .map(
        ([name, m]) =>
          `<div class="move-key-item${present.has(name) ? " seen" : ""}"><span class="move-key-line" style="background:${m.color}"></span><span><strong>${m.label}</strong> <span class="dim">${m.desc}</span></span></div>`
      )
      .join("") +
    `<div class="move-key-item"><span class="move-key-line move-key-default"></span><span><strong>Normal colour</strong> <span class="dim">no move in progress. The value on the axis always keeps the colour of its side: home, draw or away</span></span></div>`;
  const sideName = { home: detail.matchup.home_team, draw: "Draw", away: detail.matchup.away_team };
  const fmt = (iso) => new Date(iso).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const spans = timeline || [];
  notes.innerHTML = spans.length
    ? `<details><summary>${spans.length} move${spans.length === 1 ? "" : "s"} in this match (shape when each stopped)</summary><ul class="move-list">` +
      spans
        .map(
          (g) =>
            `<li><span class="move-key-line" style="background:${MOVE_SHAPES[g.label].color}"></span><strong>${MOVE_SHAPES[g.label].label}</strong> on ${escapeHtml(sideName[g.side])} <span class="dim">${fmtPp(g.change_pp)} · ${fmt(g.from)} → ${fmt(g.to)}</span></li>`
        )
        .join("") +
      "</ul></details>"
    : `<span class="dim">No move of 0.8pp or more detected on any line yet.</span>`;
}

// ---- Injury markers on the 1X2 fair-probability chart (from the team news this tool has stored)
// A marker sits on the team's own line at the time THIS TOOL noticed the change; news is read every few hours near
// kickoff, so the real change can be earlier. Descriptive only: a marker next to a price move does not show a cause.
const INJURY_COLOR = { baseline: "#566a60", out: "#c8201e", back: "#00794a" };

function injuryMarkerText(e) {
  const n = e.players.length;
  return e.kind === "baseline" ? `${n} out` : e.kind === "out" ? `−${n}` : `+${n} back`;
}

function injuryMarkers(events, side, range) {
  // the library pins a marker outside the plotted history to the nearest end, which would misplace it
  return events
    .filter((e) => e.side === side && range && toUnixSeconds(e.time) >= range[0] && toUnixSeconds(e.time) <= range[1])
    .map((e) => ({
      time: toUnixSeconds(e.time),
      position: e.side === "home" ? "belowBar" : "aboveBar",
      color: INJURY_COLOR[e.kind],
      shape: e.kind === "back" ? "arrowUp" : e.kind === "out" ? "arrowDown" : "square",
      text: injuryMarkerText(e),
    }));
}

function renderInjuryList(events, detail) {
  const el = document.getElementById("notes-1x2-injuries");
  if (!el) return;
  if (!events.length) {
    el.innerHTML = "";
    return;
  }
  const team = (side) => (side === "home" ? detail.home : detail.away);
  const kindText = { baseline: "already out at the first check", out: "newly listed as out", back: "no longer listed" };
  const fmt = (iso) => new Date(iso).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  el.innerHTML =
    `<details><summary>${events.length} team-news marker${events.length === 1 ? "" : "s"} on this chart (${Object.entries({ baseline: "grey square", out: "red arrow down", back: "green arrow up" }).map(([k, v]) => `${v} = ${kindText[k]}`).join("; ")})</summary><ul class="move-list">` +
    events
      .map(
        (e) =>
          `<li><span class="move-key-line" style="background:${INJURY_COLOR[e.kind]}"></span><strong>${escapeHtml(team(e.side))}</strong>: ${kindText[e.kind]} <span class="dim">${fmt(e.time)}</span><br>${e.players
            .map((p) => `${escapeHtml(p.name)} <span class="dim">(${escapeHtml(p.availability)}${p.injury_type ? ", " + escapeHtml(p.injury_type) : ""})</span>`)
            .join(", ")}</li>`
      )
      .join("") +
    `</ul><p class="dim small">Times are when the tool noticed the change, not when it happened. Markers outside the plotted price history are listed here but not drawn.</p></details>`;
}

async function loadInjuryMarkers(matchupId, chart, homeSeries, awaySeries, cutoffM, range) {
  const el = document.getElementById("notes-1x2-injuries");
  if (el) el.innerHTML = "";
  if (!bsdStatus || !bsdStatus.configured) return;
  let out;
  try {
    out = await api(`/bsd/news/events?matchup_id=${matchupId}`);
  } catch (err) {
    return;
  }
  if (currentDrilldownId !== matchupId || !charts.includes(chart) || !out.events || !out.events.length) return;
  const merge = (a, b) => [...a, ...b].sort((x, y) => x.time - y.time);
  try {
    homeSeries.setMarkers(merge(cutoffM, injuryMarkers(out.events, "home", range)));
    awaySeries.setMarkers(injuryMarkers(out.events, "away", range));
  } catch (err) {
    /* a marker the library cannot place is simply not drawn; the list below still has it */
  }
  renderInjuryList(out.events, out);
}

function renderCharts(detail) {
  const warningEl = document.getElementById("chart-lib-warning");
  if (typeof LightweightCharts === "undefined") {
    warningEl.textContent =
      "Chart library failed to load from unpkg.com (CDN blocked or unreachable) - charts can't render, but the raw snapshot table below still has all the data.";
    warningEl.classList.remove("hidden");
    return;
  }
  warningEl.classList.add("hidden");
  destroyCharts();
  const ml = detail.series.moneyline_main;
  const sp = detail.series.spread_main;
  const tot = detail.series.total_main;
  const home = detail.matchup.home_team;
  const away = detail.matchup.away_team;
  const cutoffs = detail.betslip_cutoffs;
  renderCutoffNote(cutoffs);
  const pctFmt = (v) => `${(v * 100).toFixed(1)}%`;
  const numFmt = (v) => Number(v).toFixed(2);

  const timeline = detail.move_spans || [];
  const c1 = makeChart("chart-1x2-prob");
  const s1h = moveLineOn(c1, moveColoredData(ml, "fair_home_prob", "home", timeline), COLOR_HOME);
  moveLineOn(c1, moveColoredData(ml, "fair_draw_prob", "draw", timeline), COLOR_DRAW);
  const s1a = moveLineOn(c1, moveColoredData(ml, "fair_away_prob", "away", timeline), COLOR_AWAY);
  renderMoveKey(timeline, detail);
  const cutoffM = cutoffMarkers(ml, "fair_home_prob", cutoffs, pctFmt);
  s1h.setMarkers(cutoffM);
  loadInjuryMarkers(detail.matchup.id, c1, s1h, s1a, cutoffM, ml.length ? [toUnixSeconds(ml[0].captured_at), toUnixSeconds(ml[ml.length - 1].captured_at)] : null);
  setLegend("legend-1x2-prob", [
    { color: COLOR_HOME, label: `${home} (Home)` },
    { color: COLOR_DRAW, label: "Draw" },
    { color: COLOR_AWAY, label: `${away} (Away)` },
  ]);

  const c2 = makeChart("chart-1x2-odds");
  const s2h = lineOn(c2, toSeriesData(ml, "home_price"), COLOR_HOME);
  lineOn(c2, toSeriesData(ml, "draw_price"), COLOR_DRAW);
  lineOn(c2, toSeriesData(ml, "away_price"), COLOR_AWAY);
  s2h.setMarkers(cutoffMarkers(ml, "home_price", cutoffs, numFmt));
  setLegend("legend-1x2-odds", [
    { color: COLOR_HOME, label: `${home} (Home)` },
    { color: COLOR_DRAW, label: "Draw" },
    { color: COLOR_AWAY, label: `${away} (Away)` },
  ]);

  const c3 = makeChart("chart-1x2-limit");
  const s3 = lineOn(c3, toSeriesData(ml, "limit_amount"), COLOR_HOME);
  s3.setMarkers(cutoffMarkers(ml, "limit_amount", cutoffs, (v) => Math.round(v)));
  setLegend("legend-1x2-limit", [{ color: COLOR_HOME, label: "1X2 market limit ($)" }]);

  const c4 = makeChart("chart-ah-line");
  const s4 = lineOn(c4, toSeriesData(sp, "home_points"), COLOR_LINE);
  s4.setMarkers(cutoffMarkers(sp, "home_points", cutoffs, numFmt));
  setLegend("legend-ah-line", [{ color: COLOR_LINE, label: `${home} handicap (points)` }]);

  const c5 = makeChart("chart-ah-prob");
  const s5h = lineOn(c5, toSeriesData(sp, "fair_home_prob").map((d) => ({ ...d, value: d.value * 100 })), COLOR_HOME);
  lineOn(c5, toSeriesData(sp, "fair_away_prob").map((d) => ({ ...d, value: d.value * 100 })), COLOR_AWAY);
  s5h.setMarkers(cutoffMarkers(sp, "fair_home_prob", cutoffs, pctFmt));
  setLegend("legend-ah-prob", [
    { color: COLOR_HOME, label: `${home} (Home)` },
    { color: COLOR_AWAY, label: `${away} (Away)` },
  ]);

  const c6 = makeChart("chart-ah-limit");
  const s6 = lineOn(c6, toSeriesData(sp, "limit_amount"), COLOR_LINE);
  s6.setMarkers(cutoffMarkers(sp, "limit_amount", cutoffs, (v) => Math.round(v)));
  setLegend("legend-ah-limit", [{ color: COLOR_LINE, label: "AH market limit ($)" }]);

  const c7 = makeChart("chart-total");
  const s7line = lineOn(c7, toSeriesData(tot, "home_points"), COLOR_LINE, { priceScaleId: "left" });
  c7.priceScale("left").applyOptions({ visible: true });
  lineOn(c7, toSeriesData(tot, "home_price"), COLOR_HOME); // "home" slot = Over, see ingest.py normalize_market
  lineOn(c7, toSeriesData(tot, "away_price"), COLOR_AWAY); // "away" slot = Under
  s7line.setMarkers(cutoffMarkers(tot, "home_points", cutoffs, numFmt));
  setLegend("legend-total", [
    { color: COLOR_LINE, label: "Goal total line (left axis)" },
    { color: COLOR_HOME, label: "Over odds (right axis)" },
    { color: COLOR_AWAY, label: "Under odds (right axis)" },
  ]);

  const c7b = makeChart("chart-total-prob");
  const s7bh = lineOn(c7b, toSeriesData(tot, "fair_home_prob").map((d) => ({ ...d, value: d.value * 100 })), COLOR_HOME);
  lineOn(c7b, toSeriesData(tot, "fair_away_prob").map((d) => ({ ...d, value: d.value * 100 })), COLOR_AWAY);
  s7bh.setMarkers(cutoffMarkers(tot, "fair_home_prob", cutoffs, pctFmt));
  setLegend("legend-total-prob", [
    { color: COLOR_HOME, label: "Over (de-vigged %)" },
    { color: COLOR_AWAY, label: "Under (de-vigged %)" },
  ]);

  renderMarginSection(detail);
}

async function openDrilldown(matchupId) {
  currentDrilldownId = matchupId;
  const detail = await api(`/matches/${matchupId}/detail`);
  const { home_score, away_score } = detail.matchup;
  const resultSuffix = home_score !== null && away_score !== null ? ` (${home_score}-${away_score})` : "";
  document.getElementById("dd-title").textContent = `${detail.matchup.home_team} vs ${detail.matchup.away_team}${resultSuffix}`;
  renderDdLink(matchupId);
  renderNewsPanel(matchupId);
  renderOddsPanel(matchupId);
  renderViewsPanel(matchupId);
  renderStatsPanel(matchupId);
  renderBriefPanel(matchupId);
  const ddCountdown = document.getElementById("dd-countdown");
  ddCountdown.dataset.start = detail.matchup.start_time;
  tickCountdowns();
  try {
    renderCards(detail);
    renderRawTable(detail.raw_snapshots);
  } catch (err) {
    console.error("Failed to render match cards/table", err);
  }
  document.getElementById("drilldown").classList.remove("hidden");
  // charts need the container to be visible/sized before createChart
  requestAnimationFrame(() => renderCharts(detail));
}

document.getElementById("dd-close").onclick = () => {
  currentDrilldownId = null;
  destroyCharts();
  document.getElementById("drilldown").classList.add("hidden");
};
document.getElementById("dd-force-poll").onclick = async () => {
  if (currentDrilldownId) await api(`/poll/force/${currentDrilldownId}`, { method: "POST" });
};
document.getElementById("dd-unmonitor").onclick = async () => {
  if (!currentDrilldownId) return;
  await api(`/matches/${currentDrilldownId}?is_monitored=false`, { method: "PATCH" });
  document.getElementById("dd-close").click();
  await loadRounds(currentRound);
  loadSummary();
};
document.getElementById("dd-remove-from-round").onclick = async () => {
  if (!currentDrilldownId) return;
  if (!confirm("Remove this match from its round? It stays monitored and keeps all its data - it just moves to the (unlabeled) bucket.")) return;
  await api(`/matches/${currentDrilldownId}/remove-from-round`, { method: "PATCH" });
  document.getElementById("dd-close").click();
  await loadRounds(currentRound);
  loadSummary();
};

// ---------------------------------------------------------------------------
// Force poll all / websocket
// ---------------------------------------------------------------------------

document.getElementById("btn-force-all").onclick = async () => {
  const rows = await api("/matches/summary");
  await Promise.all(rows.map((r) => api(`/poll/force/${r.id}`, { method: "POST" })));
};

document.getElementById("btn-start-new-round").onclick = async () => {
  const rows = await api("/matches/summary"); // always the live set, regardless of viewed round
  if (!rows.length) return;
  if (!confirm(`Stop tracking all ${rows.length} currently live matches? This round stays available in the Round dropdown to review - use Discovery to add the new round.`)) {
    return;
  }
  const endedRound = currentRound;
  await Promise.all(rows.map((r) => api(`/matches/${r.id}?is_monitored=false`, { method: "PATCH" })));
  await loadRounds(endedRound); // keep viewing the round just ended, now shown as archived
  loadSummary();
};

function connectWs() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}${API}/ws`);
  const status = document.getElementById("ws-status");
  let ping = null;
  let notice = null;
  ws.onopen = () => {
    clearTimeout(notice);
    status.textContent = "live";
    status.className = "pill pill-ok";
    // Idle sockets get dropped by proxies, which made the status flip to
    // "reconnecting" over and over; a small ping keeps the connection open.
    ping = setInterval(() => ws.readyState === WebSocket.OPEN && ws.send("ping"), 25000);
  };
  ws.onclose = () => {
    clearInterval(ping);
    // Reconnect quietly; only show "reconnecting" if it takes more than a few seconds.
    notice = setTimeout(() => {
      status.textContent = "reconnecting…";
      status.className = "pill pill-err";
    }, 4000);
    setTimeout(connectWs, 1500);
  };
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "storage_paused" || msg.type === "storage_resumed") {
      refreshStorageBanner();
    } else if (msg.type === "match_update" || msg.type === "error") {
      scheduleSummaryRefresh();
      // Rebuilding the drill-down redraws every chart, so only do it when new prices arrived.
      if (msg.type === "match_update" && msg.changed && currentDrilldownId === msg.matchup_id) {
        openDrilldown(msg.matchup_id);
      }
    } else if (msg.type === "auto_unmonitored") {
      loadRounds(currentRound).then(loadSummary);
      if (currentDrilldownId === msg.matchup_id) {
        document.getElementById("dd-countdown").textContent = `Auto-removed from monitoring: ${msg.reason}`;
      }
    }
  };
}

// ---------------------------------------------------------------------------
// Click ripple on buttons
// ---------------------------------------------------------------------------

document.addEventListener("pointerdown", (e) => {
  const btn = e.target.closest(".btn");
  if (!btn || btn.disabled) return;
  const rect = btn.getBoundingClientRect();
  const ripple = document.createElement("span");
  ripple.className = "ripple";
  ripple.style.left = `${e.clientX - rect.left}px`;
  ripple.style.top = `${e.clientY - rect.top}px`;
  btn.appendChild(ripple);
  ripple.addEventListener("animationend", () => ripple.remove());
});

async function init() {
  for (;;) {
    try {
      await loadRounds();
      await loadBsdStatus();
      await loadBriefStatus();
      await loadSummary();
      await loadDownloadRounds();
      break;
    } catch (err) {
      console.warn("could not load yet, trying again:", err); // opened without a connection, or the server is restarting
      await new Promise((resolve) => setTimeout(resolve, 5000));
    }
  }
  connectWs();
  refreshStorageBanner();
  setInterval(refreshStorageBanner, 60000);
  setInterval(loadBsdStatus, 60000); // local numbers only: this never calls BSD
  setInterval(loadBriefStatus, 300000); // local ledger only: no provider is called
  setInterval(() => {
    if (!document.hidden) loadSummary().catch(() => {});
  }, 30000);
  setInterval(tickCountdowns, 1000);
  // A phone stops timers in the background: show current numbers as soon as the app is looked at again.
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) loadSummary().catch(() => {});
  });
}
init();
