/* The Results page, opened from the top bar: what the trading has really made, one account at a time and
   session by session - before commissions, the commissions, after them, as a share of the account, in R,
   and the running total (GET /api/results, research/results.py). The simulator's trades and a broker's are
   never added together. A commission the broker charged and the app never recorded is an estimate, and is
   marked "≈" and "est." wherever it is part of a figure. */
import { $, $$, api, count, escapeHtml, num, plural, store } from "./util.js";
import { sheet, sheetOpen } from "./sheet.js";
import { stratLabel } from "./strategies.js";
import { YARDSTICK_NOTE, yardstickRows, yardstickSpan } from "./yardstick.js";

const VENUE = "results.venue", LEFT_OUT = "results.left_out";
let data = null, selected = store.get(VENUE);
// two IBKR accounts of one kind share a venue: the account tells them apart
const keyOf = v => [v.venue, v.account].filter(Boolean).join(" ");

export const resultsOpen = () => sheetOpen("results");

export function initResults() {
  $("#btn-results").onclick = openResults;
}

export function openResults() {
  sheet("results", "Results", { side: true }).classList.remove("hidden");
  $("#results-sub").textContent = "Closed trades by session, each account by itself, after commissions";
  loadResults();
}

/** Called when a trade closes or a record's "left out of statistics" mark changes. */
export function resultsChanged() {
  if (resultsOpen()) loadResults();
}

async function loadResults() {
  const withLeftOut = store.get(LEFT_OUT) === "1";
  try { data = await api(`/api/results${withLeftOut ? "?left_out=1" : ""}`); }
  catch (e) { $("#results-body").innerHTML = `<div class="empty">Couldn't load the results (${escapeHtml(e.message)}).</div>`; return; }
  if (!resultsOpen()) return;
  const venues = data.venues || [];
  if (!venues.some(v => keyOf(v) === selected)) selected = venues.length ? keyOf(venues[0]) : null;
  $("#results-side").innerHTML = venues.length ? venues.map(v => `
    <button class="journal-day ${keyOf(v) === selected ? "active" : ""}" data-venue="${escapeHtml(keyOf(v))}">
      <b>${escapeHtml(titled(v.label))}</b>
      <span class="${tone(v.total.net)}">${approx(v.total)}${usd(v.total.net)} after commissions</span>
      <span class="muted">${plural(v.total.trades, "trade")} · ${plural(v.total.sessions, "session")}</span>
      ${v.current ? `<span class="badge good" title="Orders go to this account now">orders go here</span>` : ""}
    </button>`).join("") : "";
  $$("#results-side [data-venue]").forEach(b => {
    b.onclick = () => { selected = b.dataset.venue; store.set(VENUE, selected); loadResults(); };
  });
  const v = venues.find(x => keyOf(x) === selected);
  $("#results-body").innerHTML = v ? venueHTML(v) : `<div class="empty">No closed trades yet. Each session with a closed trade gets a row here.</div>`;
  const box = $("#results-left-out");
  if (box) box.onchange = () => { store.set(LEFT_OUT, box.checked ? "1" : "0"); loadResults(); };
}

/* money to the cent, so a column of it lines up */
const usd = v => v == null || isNaN(v) ? "–"
  : (v < 0 ? "-$" : "$") + Math.abs(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const titled = s => s ? s[0].toUpperCase() + s.slice(1) : s;
const tone = v => v == null ? "" : v > 0 ? "gain" : v < 0 ? "loss" : "";
const inR = v => v == null ? "–" : `${v >= 0 ? "+" : ""}${num(v, 2)}R`;
const inPct = (v, d = 2) => v == null ? "–" : `${v >= 0 ? "+" : ""}${num(v, d)}%`;
/* "≈ " before a figure that has an estimated commission in it */
const approx = row => row.fees_est ? "≈ " : "";
const card = (label, value, cls = "", title = "") =>
  `<div${title ? ` title="${escapeHtml(title)}"` : ""}><label>${label}</label><b class="${cls}">${value}</b></div>`;

/* The commissions of a row or a total: what is on record, and what is an estimate, said apart. */
function commissions(row) {
  if (!row.fees && !row.fees_est) return usd(0);
  const parts = [];
  if (row.fees) parts.push(usd(row.fees));
  if (row.fees_est) parts.push(`≈ ${usd(row.fees_est)} <span class="badge warn" data-term="fees_estimate">est.</span>`);
  return parts.join(" + ");
}

function rateText(rate) {
  return `$${num(rate.per_share, 3)} a share, at least ${usd(rate.minimum)} an order${rate.max_pct ? ` and at most ${num(rate.max_pct, 0)}% of its value` : ""}`;
}

/* What the page can't know, said once above the table: which commissions are estimates and why. */
function feesNote(v, t) {
  if (v.simulator) return `<p class="muted">The built-in simulator fills every order itself: these trades paid what it charges, and none of it is an estimate.</p>`;
  if (!t.estimated) return `<p class="muted">Every commission here is the one the broker reported for the fill.</p>`;
  const since = data.fees_since
    ? `The app has recorded the broker's commissions since ${escapeHtml(data.fees_since)}`
    : "No commission from a broker is on record yet";
  return `<p class="muted"><b>${plural(t.estimated, "trade")} here ${t.estimated === 1 ? "has" : "have"} an order with no commission on record.</b>
    ${since}; a broker keeps a fill's commission report for the day only, so one the app didn't get that day
    can't be fetched afterwards. For those orders the page shows an <b>estimate</b> at IBKR's fixed rate
    (${rateText(data.rate)}), marked <span class="badge warn" data-term="fees_estimate">est.</span>, and every figure with an estimate in it starts with ≈.</p>`;
}

function leftOutNote(t) {
  const on = data.include_left_out;
  if (!t.left_out && !on) return "";
  return `<p class="muted">${on
    ? "The records marked as left out of statistics are counted here."
    : `${plural(t.left_out, "record")} marked as <span data-term="left_out">left out of statistics</span> ${t.left_out === 1 ? "is" : "are"} not counted
       (${usd(t.left_out_net)} after commissions${t.left_out === 1 ? "" : " between them"}).`}
    <label class="inline"><input type="checkbox" id="results-left-out" ${on ? "checked" : ""}> Count them</label></p>`;
}

function venueHTML(v) {
  const t = v.total;
  let estimated = false;                                     // a running total keeps every estimate before it
  v.rows.forEach(r => { estimated = estimated || !!r.fees_est; r.running_est = estimated; });
  const rows = [...v.rows].reverse();                        // the latest session first
  return `<h4 class="report-title">${escapeHtml(titled(v.label))}
      ${v.current ? `<span class="badge good">orders go here now</span>` : ""}</h4>
    <div class="journal-cards">
      ${card("After commissions", `${approx(t)}${usd(t.net)}`, tone(t.net), "What the closed trades made once every commission is taken off")}
      ${card("Before commissions", usd(t.gross), tone(t.gross))}
      ${card("Commissions", commissions(t))}
      ${card("Sessions", `${count(t.sessions)} <span class="muted">${t.up} up · ${t.down} down</span>`, "", "Sessions with at least one closed trade, and how many of them ended up or down after commissions")}
      ${card("Of the account", `${approx(t)}${inPct(t.pct)}`, tone(t.pct), `After commissions, against what the account was worth when the first of these sessions opened${t.start_equity ? ` (${usd(t.start_equity)})` : ""}`)}
      ${card("A session, on average", `${approx(t)}${inPct(t.pct_a_session, 3)}`, tone(t.pct_a_session), "The average of each session's result as a share of the account that morning - over the sessions with a closed trade")}
      ${card("In R", `${approx(t)}${inR(t.r)} <span class="muted">${inR(t.r_a_trade)} a trade</span>`, tone(t.r), "R is the risk a trade was opened with: +1R is a gain the size of the loss its stop allowed")}
      ${card("Trades", `${count(t.trades)} <span class="muted">${t.winners} won</span>`)}
    </div>
    ${feesNote(v, t)}${leftOutNote(t)}
    ${marketHTML(v)}
    ${rows.length ? `<h4>Session by session</h4><table class="ev-table results-table">
      <tr><th>Session</th><th class="num">Trades</th><th class="num" title="What the trades made before any commission">Gross</th>
        <th class="num">Commissions</th><th class="num" title="Gross less the commissions">Net</th>
        <th class="num" title="Net, as a share of what the account was worth when the session opened">% of account</th>
        <th class="num" title="The trades' result in R, after the same commissions">R</th>
        <th class="num" title="Net, added up from the first session to this one">Running total</th></tr>
      ${rows.map(sessionRow).join("")}
      <tr class="total"><td>All ${plural(t.sessions, "session")}</td><td class="num">${count(t.trades)}</td>
        <td class="num ${tone(t.gross)}">${usd(t.gross)}</td><td class="num">${commissions(t)}</td>
        <td class="num ${tone(t.net)}">${approx(t)}${usd(t.net)}</td><td class="num ${tone(t.pct)}">${approx(t)}${inPct(t.pct)}</td>
        <td class="num ${tone(t.r)}">${approx(t)}${inR(t.r)}</td><td></td></tr>
    </table>` : `<div class="empty">No closed trades at this account${t.left_out ? " besides the ones left out of statistics" : ""}.</div>`}
    ${setupsHTML(v.setups || [])}`;
}

/* The account's result set beside the two market yardsticks, on the same starting capital (yardstick.js): what
   the same money would have made just holding the S&P 500 fund, and in the fund from each open to its close. They
   run over every session from the first with a closed trade to the last, so the table also says in how many of
   those the account closed one. */
function marketHTML(v) {
  const y = v.yardstick, t = v.total;
  if (!t.sessions) return "";
  if (!y) return `<p class="muted">No market yardstick here yet: the app holds no daily candles of the S&P 500 fund (SPY) for these sessions.</p>`;
  const line = (label, share, pl, mark = "") => `<tr><td>${label}</td>
    <td class="num ${tone(pl ?? share)}">${pl == null ? "–" : mark + usd(pl)}</td><td class="num ${tone(share)}">${share == null ? "–" : mark + inPct(share)}</td></tr>`;
  const traded = v.rows.filter(r => r.trades && r.session >= y.first && r.session <= y.last).length;
  return `<h4>Against the market, from the first closed trade to the last, on the same starting capital</h4>
    <table class="ev-table results-table">
      <tr><th>${escapeHtml(yardstickSpan(y))}${y.capital ? ` · starting with ${usd(y.capital)}` : ""}</th><th class="num">Result</th><th class="num">Of the capital</th></tr>
      ${line("This account's closed trades, after commissions", t.pct, t.net, approx(t))}
      ${yardstickRows(y).map(([label, share, pl]) => line(label, share, pl)).join("")}
    </table>
    <p class="muted small">${traded < y.sessions ? `The account closed a trade in ${traded} of these ${y.sessions} sessions; the fund's two lines count them all. ` : ""
      }${escapeHtml(y.symbol)} is the S&amp;P 500 fund. ${YARDSTICK_NOTE}${y.capital ? "" : " The account's value at the first session isn't on record, so only the percentages are shown."}</p>`;
}

/* The account's trades by setup. Beside the average R, the two figures it leaves out: what the trades made per
   dollar they risked - an average R counts a small trade like a big one - and what they made a session. */
function setupsHTML(rows) {
  if (!rows.length) return "";
  const est = s => s.estimated ? "≈ " : "";
  return `<h4>By setup</h4>
    <p class="muted">After commissions, like the sessions above. The average R counts every trade alike; the R per dollar risked is the
      total made over the total put at risk, so a trade that risked more counts for more - when the two disagree, it is the one the account felt.</p>
    <table class="ev-table results-table">
      <tr><th>Setup</th><th class="num">Trades</th><th class="num" title="The trades' R, averaged">Average R</th>
        <th class="num" data-term="r_per_dollar">R per $ risked</th><th class="num" data-term="pl_a_session">$ a session</th>
        <th class="num" title="Sessions with one of the setup's trades closing">Sessions</th><th class="num">Net</th></tr>
      ${rows.map(s => `<tr><td>${stratLabel(s.strategy)}</td><td class="num">${count(s.trades)} <span class="muted">${s.winners} won</span></td>
        <td class="num ${tone(s.r_a_trade)}">${s.r_a_trade == null ? "–" : est(s) + inR(s.r_a_trade)}</td>
        <td class="num ${tone(s.r_per_dollar)}">${s.r_per_dollar == null ? "–" : est(s) + inR(s.r_per_dollar)}</td>
        <td class="num ${tone(s.pl_a_session)}">${s.pl_a_session == null ? "–" : est(s) + usd(s.pl_a_session)}</td>
        <td class="num">${count(s.sessions)}</td><td class="num ${tone(s.pl)}">${est(s)}${usd(s.pl)}</td></tr>`).join("")}
    </table>`;
}

function sessionRow(r) {
  const notes = [
    r.estimated ? `<span class="badge warn" title="${escapeHtml(`${plural(r.estimated, "trade")} of this session ${r.estimated === 1 ? "has" : "have"} an order with no commission on record: an estimate stands in for it`)}">commission missing</span>` : "",
    r.left_out ? `<span class="badge warn" data-term="left_out" title="${escapeHtml(`Not counted in this row: ${usd(r.left_out_net)} after commissions`)}">${r.left_out} left out</span>` : "",
  ].filter(Boolean).join(" ");
  return `<tr><td>${escapeHtml(longDate(r.session))} ${notes}</td><td class="num">${count(r.trades)}</td>
    <td class="num ${tone(r.gross)}">${usd(r.gross)}</td><td class="num">${commissions(r)}</td>
    <td class="num ${tone(r.net)}">${approx(r)}${usd(r.net)}</td>
    <td class="num ${tone(r.pct)}"${r.equity ? ` title="${escapeHtml(`The account was worth ${usd(r.equity)} when the session opened`)}"` : ""}>${r.pct == null ? "–" : approx(r) + inPct(r.pct)}</td>
    <td class="num ${tone(r.r)}">${r.r_trades ? approx(r) + inR(r.r) : "–"}</td>
    <td class="num ${tone(r.running)}">${r.running_est ? "≈ " : ""}${usd(r.running)}</td></tr>`;
}

function longDate(iso) {
  const d = new Date(`${iso}T12:00:00`);
  return isNaN(d) ? iso : d.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric", year: "numeric" });
}
