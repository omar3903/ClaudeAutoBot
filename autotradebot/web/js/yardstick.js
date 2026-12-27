/* The two market yardsticks a result is held against (research/results.py yardsticks), over the same sessions
   and on the same starting capital: holding the S&P 500 fund, and the fund bought at each open and sold at each
   close - the only part of the market's move a bot that is flat by every close could have had. Shown on the
   Results page, on each session's report and on the replay's. Price only: no dividends, no commissions. */
import { escapeHtml, num } from "./util.js";

const tone = v => v == null ? "" : v > 0 ? "pl-pos" : v < 0 ? "pl-neg" : "";
const pct = v => v == null ? "–" : `${v >= 0 ? "+" : ""}${num(v, 2)}%`;
const money = v => v == null ? "" : `${v < 0 ? "-$" : "+$"}${Math.abs(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const day = iso => {
  const d = new Date(`${iso}T12:00:00`);
  return isNaN(d) ? iso : d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
};

export const YARDSTICK_NOTE = "Price only: no dividends, no commissions, no spread. Holding is counted from the close before the first session to the last close.";

/** "Dec 11, 2026 to Dec 23, 2026 (9 sessions)" - the sessions the fund's candles really cover. */
export const yardstickSpan = y => y.sessions === 1 ? day(y.first)
  : `${day(y.first)} to ${day(y.last)} (${y.sessions} sessions)`;

const figure = (share, pl) => `<b class="${tone(share)}">${pct(share)}</b>${pl == null ? "" : ` <span class="muted">(${money(pl)})</span>`}`;

/** The two lines as rows of [label, html, percentage, dollars] - for a table that sets a result beside them. */
export function yardstickRows(y) {
  const each = y.sessions === 1 ? "the open and sold at the close" : "each open and sold at each close";
  return [[`Holding ${escapeHtml(y.symbol)}`, y.held_pct, y.held_pl],
          [`${escapeHtml(y.symbol)} bought at ${each}`, y.day_pct, y.day_pl]];
}

/** The two lines as one sentence's worth of HTML: "holding SPY +1.24% (+$3,100.00) · SPY bought at … −0.32% (…)". */
export function yardstickHTML(y) {
  return yardstickRows(y).map(([label, share, pl]) => `${label.replace(/^H/, "h")} ${figure(share, pl)}`).join(" · ");
}
