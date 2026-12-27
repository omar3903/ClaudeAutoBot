/* What the terms mean: hover or focus anything with a data-term attribute. */
import { $, escapeHtml, plural, pretty } from "./util.js";
import { S } from "./state.js";
import { orderLine, ordersFor } from "./orders.js";

const GLOSSARY = {
  long: ["Long", "Buy first, sell later. You profit when the price rises above your entry; the stop sits below it and caps the loss."],
  short: ["Short", "Sell borrowed shares first, buy them back later. You profit when the price falls; the stop sits above the entry. Losses grow if the price keeps rising, and it needs a margin account."],
  intraday: ["Intraday (day trade)", "Opened and closed in the same session - held minutes to hours and flattened before the close. Under $25k, a live margin account gets 3 day trades per 5 sessions (the PDT rule)."],
  swing: ["Swing", "Held for days to a few weeks to catch a bigger move. It carries overnight gap risk, but doesn't use up day trades."],
  ext: ["Extended hours", "Can also be entered pre-market (4:00-9:30) or after hours (16:00-20:00), with limit orders only. Thinner trading means wider spreads, and on IBKR no stop can act before 9:30, so Autopilot waits for the open there."],
  autopilot: ["Autopilot", "A green bar at the left of a play and a bright robot: Autopilot would take it on its next pass - it passes every check and a cap has room for it. An amber bar: it passes the checks but a cap is full (the day's entries, the open positions, the day / swing slots, the setup's own), or it waits for the regular session on IBKR - hover the robot for which. A faded grey robot, while Autopilot is on: it won't take the play - hover it for the first check the play fails, in the words Autopilot's own gate uses - or, when it tried the play and the engine or the broker refused it, why; it isn't tried again today unless a setting changes. A dim robot: it has already acted on it - on a play still on offer, hover it for why it wasn't sent. The play's detail panel says the same in one line. Exits are automatic either way."],
  last: ["Price", "The latest price the app holds for the stock - its last quote, or the close of its latest 5-minute candle - and how far that is past the entry in R (risk units). An entry is refused once the price has run more than 0.25R past it (execution.max_chase_r): the reward:risk the play was judged on is gone, so beyond that it's amber. The scans keep it current in the session; Refresh fetches it now for every play and position. While the stock streams (the positions first, then the best plays, up to execution.stream_lines), it follows each move in place, at most once a second. On delayed data it's about 15 minutes old."],
  executed: ["Executed", "An order has gone out for this play. It won't be sent twice - the position is under Open positions."],
  hide_done: ["Hide executed", "Only changes this view: plays you've already sent drop out of the table. What the bot scans for isn't affected."],
  symbol: ["Symbol", "The ticker and its sector. Hover a row for the reasoning; click it for the numbers and the order."],
  side: ["Side", "LONG profits when the price rises, SHORT when it falls. Hover a badge for more."],
  strategy_col: ["Strategy", "The setup that found the play. Hover a name for how it works; switch setups on or off under Strategies."],
  record: ["Replay record", "The setup's record in the strategy replay, over the trades Autopilot would have taken of it: its average R a trade × how many trades. Green: proven by Autopilot's own test, the one the Strategies panel shows (enough trades, and an edge that clears its bar and holds up in the held-out sessions). Amber: not proven yet. Red: it loses on average. Grey: the replay has no trades from it yet. Click the play for what its replayed wins average against the R the play expects, and to switch the setup off."],
  noise: ["Noise flags", "Signs this is a bad moment for the setup: against the daily trend, the wrong side of VWAP, against today's gap, heavier volume against it, another setup pointing the other way, or too little expected value. Autopilot skips flagged plays; you can still take one. The strategy replay shows whether each check removes worse trades than it keeps."],
  hide_noisy: ["Hide noise", "Hide plays with noise flags from the list. They are still scanned, recorded and measured."],
  tf: ["Timeframe", "day = intraday, closed the same session.\nswing = held for days to weeks."],
  entry: ["Entry", "The price the order aims to get in at."],
  stop: ["Stop", "Where the idea is proven wrong. Hitting it exits the trade, capping the loss near the $ risk shown."],
  target: ["Target", "The first profit objective. The exit manager may trail the stop past it instead of selling right at it."],
  rr: ["Reward : Risk", "Distance to the target divided by distance to the stop. 2.0 means a win pays twice what a stop-out costs."],
  qty: ["Quantity", "Shares sized so a stop-out loses about your per-trade risk budget, capped by buying power."],
  risk: ["$ Risk", "What you lose if the stop is hit: quantity × |entry − stop|, before slippage."],
  score: ["Score", "The rank: what the play should make per dollar risked (its odds times the reward, less the odds it fails), times the setup's weight and the evidence weight from its record, plus a small bump for unusual volume, a gap (day trades) and enough range. Weights only reorder plays; they don't change a play."],
  mark: ["Mark", "The current price for the position: the app's own latest price - the exit manager's (it fetches one about every 20 seconds), or one Refresh or a panel about the stock fetched, pre-market and after-hours included - or the broker's own mark when it has none. Refresh fetches it now. While the stock streams (the positions first, then the best plays, up to execution.stream_lines), the Mark, Unrealized and R now follow each move in place, at most once a second."],
  unrealized: ["Unrealized", "This record's open profit or loss at the current mark: (mark − entry) × its shares. The broker's figure for all the shares it holds of the stock is in the trade record."],
  r_now: ["R now", "Where the trade stands at its Mark in R, the risk it was opened with: (mark − entry) ÷ (entry − the original stop). +1.00R is a gain the size of the loss the plan allowed. The exit manager measures it the same way: the stop moves to lock a small profit at +1.3R and trails from +2.0R (exit_manager.breakeven_at_r, trail_start_r). Not shown for a pair leg - the pair desk exits both legs on the spread."],
  protection: ["Protection", "What stands ready to close the position. Green: its stop order - and, beside it, a limit order at the target - rests at the broker (IBKR): the orders the app placed and follows, worked on the broker's prices even while the app is closed. Amber: the app watches the price and sends the exit itself, only while it's running (the simulator). Red: no stop at the broker yet - the app places one as soon as the broker shows the shares; the log says why it hasn't. A day trade adds its time stop: once its setup's window has passed it is closed unless it's working - its stop at break-even or better (exit_manager.intraday_time_stop) - amber in its last 5 minutes; every day trade is flat before the close."],
  order_for: ["For", "entry: opens a position for a play.\nexit: closes an open position.\nbracket stop / target: attached to an entry.\nplaced outside the app: by hand or by another program - listed, but the app never changes or cancels it."],
  order_time_left: ["Time left", "A working entry's countdown. A day-trade entry not filled within 10 minutes (execution.entry_timeout_min) is cancelled rather than left to chase the price - amber in its last 2 minutes. Once part of an entry (day or swing) has filled, the rest is cancelled 30 seconds later (execution.partial_entry_wait_s) if it hasn't completed, so the shares bought get their stop at the broker: 'cut in 18 s'. cancelling: the app has asked the broker to cancel it and is waiting for the answer; what did fill is booked. Swing entries otherwise work for the day. The play's ⏳ shows the same, after the shares filled of the order."],
  order_status: ["Status", "accepted, not live yet: the broker holds it but hasn't sent it to the exchange - a regular-hours order placed before the open waits for 9:30, a stop waits for its price.\nworking: live at the exchange, waiting to fill.\npart filled: some shares are done, the rest are still working."],
  age: ["Age / Expected", "How long it's been held against how long this setup usually takes, and the day (the time, for a day trade) it is expected out by. Past the review time a swing trade is flagged for a look - the stop isn't touched; a day trade that isn't working is closed (its countdown is under Protection). Hover a row for the review time and the day the time stop closes a swing trade."],
  mfe: ["MFE / MAE", "The best and worst open P/L seen while holding (max favourable / adverse excursion)."],
  auto_exit: ["Auto exit", "On: the exit manager handles the stop, target, break-even and trailing moves, and flattens day trades before the close. Off: you manage the exit."],
  pairs: ["Pairs", "Pair trades: two related stocks that usually move together - when their prices drift unusually far apart, buy the one that fell behind and short the one that ran ahead, and close both when the gap closes. Ticked, Autopilot may enter them, at most pairs.max_new_per_day a day: only once the replay has proven the pair rules or, with 'Only trade strategies the replay has proven' unticked, at practice size until then. The pairs being watched are always listed in the Pairs tab. They need shorting, so they don't work in a live cash account."],
  split: ["Day / swing split", "How much of the trading capital day trades and swing trades may each hold at once - pair trades count as swing trades. A trade that doesn't fit what's left of its share is made smaller; risk per trade is still measured against the whole trading capital. It shows while Intraday and Swing are both on; with only one on, that kind gets all of it."],
  position_pct: ["Max % per position", "The most one position may hold, as a share of the account's value - or of the trading capital, when you set an amount (risk.max_position_pct_of_equity). A day trade's stop is usually tight - under 2% of the price - so its risk budget would buy far more than this, and this cap is what decides its size; raising it makes those positions bigger. The cost is concentration: a stock that gaps or halts through its stop hurts in proportion. The open-risk ceiling, 1% of the stock's daily volume and the buying power still hold."],
  size_factor: ["Position size factor", "The risk every new position takes times this: 1.0 is the usual risk, 5.0 five times it, 0 sizes new positions at nothing (no entries). It counts for Autopilot and your own clicks alike, and the caps still hold: the Max % per position, open risk across positions, the most in one stock, the share of a stock's daily volume, buying power and the trading capital. A day trade's stop is tight, so the Max % per position usually decides its size and this changes little: move that one to make day trades bigger or smaller. Positions already open keep their size."],
  capital: ["Trading capital", "How much of the account the bot may use: the whole account with margin (new positions may use the buying power IBKR allows), cash only (longs and shorts together never hold more than the account is worth, so nothing is borrowed), or a set amount of its money. Risk per trade and position-size limits are measured against the account's value or the set amount, never margin, and new positions only use what's left. Click it to change."],
  fees_estimate: ["Estimated commission", "No commission is on record for some or all of the orders of these trades: the app didn't get the broker's when they filled, and a broker keeps a fill's commission report for the day only. The figure is what IBKR's fixed rate would have charged for each of those orders: $0.005 a share, at least $1 an order and at most 1% of its value. It is an estimate, not what the account paid."],
  measured: ["The setup's measured record", "What this setup has averaged a trade, in R, over every trade of it in the strategy replay, entered the moment it showed and after costs. It is a measurement of the setup, not a forecast for this play. The chip beside the strategy's name in the table is the same replay counted over only the trades Autopilot would take."],
  r_per_dollar: ["R per dollar risked", "The total profit of the trades divided by the total dollars they put at risk (shares × the distance from the entry to the original stop). The average R counts every trade alike. When trades risk different amounts - a tight stop hits the position cap and risks less - the two can point opposite ways: a setup can average above zero in R and still have lost money. This is the one the account felt."],
  pl_a_session: ["Dollars a session", "The total profit of the trades divided by the number of sessions that had one of them closing. It turns an average per trade into what a day of trading the setup came to."],
  left_out: ["Left out of statistics", "Your own mark on a trade record that shouldn't count: one made by a fault in the order handling, say, or a test. The record stays, with its fills and orders. It no longer counts toward the P/L summary, the Results page, its setup's real-trade record, or the odds and the evidence weight made from that record. Set it, or lift it, on the trade's own record; a pair trade's two legs carry it together. Today's P/L, the daily loss limit and the day-trade count still count every trade."],
  untracked: ["Shares without a record", "The broker holds these shares, but no open-trade record in the app covers them: they were bought or sold outside the app, or an order filled and the app couldn't book it. Their exits aren't managed - no stop, no target. Exit closes them at the market; a record that later covers them makes the row go away."],
  hot: ["Hot list", "The day's most in-play stocks from the full scan, no more than a third of them from one sector. They're rescanned every cycle."],
  buffer: ["Sector buffers", "The next best candidates in each sector. Each cycle looks at a couple per sector: a hotter one is adopted into the hot list, a promising one is kept waiting for a slot, the rest are dropped.\nKept = waiting for a slot · Looked at = buffer names scanned today · Queued = not looked at yet."],
  heat: ["Heat", "How in play a stock is, 0 to 1.\nDaily heat (full scan): relative volume, yesterday's move against its ATR, a close near the day's high or low, volatility and dollar volume, ranked against every liquid stock.\nIntraday heat (each cycle): today's relative volume, the move so far against the ATR and the day's range - plus a bump when a setup fires."],
  decision: ["Buffer decisions", "What each cycle did with the buffer names it looked at: adopted into the hot list (replacing its coolest name), kept for later, or dropped. The pre-open gap check adopts the stocks gapping on pre-market volume the same way, and says what it saw."],
  best_worst: ["Best / worst", "The best and the worst the trade has been so far, in R against the risk it was opened with: its biggest open gain and its deepest open loss (max favourable / adverse excursion). The best point is marked on the chart."],
  held: ["Held", "How long the trade has been open - the time within a session, or the sessions it has spanned. For a closed trade, how long it was held."],
  at_stop: ["At the stop", "What this position loses - or keeps, once the stop has moved past the entry - if the stop is hit now: (stop − entry) × its shares, before slippage."],
  at_target: ["At the target", "What this position makes if the price reaches the target: (target − entry) × its shares. The exit manager may trail the stop past the target instead of selling right at it."],
  gap: ["Pre-market gap", "How far the stock traded before the open from yesterday's close, from the gap check's one read of its pre-market candles (Settings → Gap check). A gap of 2% or more on 50,000+ pre-market shares makes it a gapper - Aziz's stocks in play - and it takes a hot-list slot from the coolest name that isn't gapping. Its pre-market high and low become the day's first levels."],
};

function termContent(el) {
  const k = el.dataset.term;
  if (k === "sector") {
    const s = el.dataset.sector || "Unknown";
    const sel = (S.state.filters || {}).sectors || [];
    return [s, `This play's sector. ${sel.length ? `Only scanning and trading: ${sel.join(", ")}.` : "Every sector is being scanned."} Change it with the Sectors button.`];
  }
  if (k === "active_order") {
    const list = ordersFor(el.dataset.symbol);
    return [`${plural(list.length, "order")} working on ${el.dataset.symbol}`,
      `${list.map(orderLine).join("\n") || "None any more."}\n\nClick to open Active orders.`];
  }
  if (k === "strategy") {
    const s = S.strategies[el.dataset.key];
    if (!s) return [pretty(el.dataset.key), "A trading setup. Open Strategies for the full playbook."];
    const how = `${s.timeframe === "INTRADAY" ? "Day trade" : "Swing"} · ${s.kind.toLowerCase()} · ${s.enabled ? `on, weight ${s.weight}` : "switched off"}`;
    return [s.title, `${s.thesis}\n\n${how}`];
  }
  if ((k === "autopilot" || k === "record") && el.dataset.why) {
    const [title, text] = GLOSSARY[k];
    return [title, `${el.dataset.why}.

${text}`];
  }
  return GLOSSARY[k] || null;
}

let tipFor = null;

export function showTipAt(x, y, title, text) {
  const tip = $("#tooltip");
  tip.innerHTML = `<div class="tt-title">${escapeHtml(title)}</div>${escapeHtml(text).replace(/\n/g, "<br>")}`;
  tip.classList.remove("hidden");
  placeTip(x, y);
}
function placeTip(x, y) {
  const tip = $("#tooltip"), pad = 14, w = tip.offsetWidth, h = tip.offsetHeight;
  let left = x + pad, top = y + pad;
  if (left + w > innerWidth) left = Math.max(4, x - w - pad);
  if (top + h > innerHeight) top = Math.max(4, y - h - pad);
  tip.style.left = left + "px"; tip.style.top = top + "px";
}
export function hideTip() { $("#tooltip").classList.add("hidden"); }

export function initTooltips() {
  document.addEventListener("mouseover", e => {
    const el = e.target.closest ? e.target.closest("[data-term]") : null;
    if (el === tipFor) return;
    tipFor = el;
    if (!el) return;                                 // a row's own tooltip takes over
    const c = termContent(el);
    if (c) showTipAt(e.clientX, e.clientY, c[0], c[1]); else hideTip();
  });
  document.addEventListener("mousemove", e => {
    if (tipFor && !$("#tooltip").classList.contains("hidden")) placeTip(e.clientX, e.clientY);
  });
  document.addEventListener("mouseout", e => {
    if (tipFor && !(e.relatedTarget && tipFor.contains(e.relatedTarget))) { tipFor = null; hideTip(); }
  });
  document.addEventListener("focusin", e => {
    const el = e.target.closest ? e.target.closest("[data-term]") : null;
    if (!el) return;
    const c = termContent(el), r = el.getBoundingClientRect();
    if (c) showTipAt(r.left, r.bottom, c[0], c[1]);
  });
  document.addEventListener("focusout", () => { if (!tipFor) hideTip(); });
}
