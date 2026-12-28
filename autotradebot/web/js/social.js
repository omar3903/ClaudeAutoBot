/* What is said about stocks on social media (signals/social.py on the server): the table of the Signals page, and the
   lines in a play's panel and a stock's story. None of it moves a score or an order. */
import { count, escapeHtml, fmtEt } from "./util.js";

const TITLES = { x: "X", reddit: "Reddit", apewisdom: "Reddit mentions" };
const LEAN = 15;                 // as on the server: points from the list's typical stock that earn a word
const UNUSUAL = `<span class="badge warn" title="Far more talk than this stock usually has">unusual</span>`;

const amount = (n, one, many) => `${count(n)} ${n === 1 ? one : many}`;
const when = r => `<span class="muted small">${escapeHtml(fmtEt(r.read_at))}</span>`;
const before = r => r.usual == null ? "" : `${count(r.usual)} the day before`;
const posts = (source, r) => source === "apewisdom" ? [`${amount(r.mentions, "mention", "mentions")} in 24 hours`, before(r)].filter(Boolean).join(", ")
  : !r.mentions ? "no posts since the evening before"
  : amount(r.mentions, "post", "posts") + (r.spread == null ? "" : source === "x" ? ` by ${amount(r.spread, "person", "people")}` : ` in ${amount(r.spread, "thread", "threads")}`);
const tone = r => r.bull == null || r.bear == null ? "" : `${count(r.bull)}% bullish, ${count(r.bear)}% bearish`;
const against = r => r.lean == null ? "too few posts to tell" : r.lean >= LEAN ? "more bullish than most stocks"
  : r.lean <= -LEAN ? "less bullish than most stocks" : "about like most stocks";
const attention = r => r.attention == null ? "" : `attention ${Math.round(r.attention)} so far${r.usual == null ? "" : `, usually ${Math.round(r.usual)} in a whole day`}`;

/** A stock's readings, a line for each source that names it. */
export function socialLines(readings) {
  return `<div class="kv">${Object.entries(readings).map(([source, r]) => `<span>${escapeHtml(TITLES[source] || source)}</span>
    <span>${[posts(source, r), tone(r) && `${tone(r)} (${against(r)})`, attention(r)].filter(Boolean).join(" · ")}
      ${r.unusual ? UNUSUAL : ""} ${when(r)}</span>`).join("")}</div>`;
}

/** The stocks on the lists read last, the row of ``open`` marked. */
export function socialTable(d, open) {
  const read = d.sources.filter(s => s.read_at);
  if (!d.rows.length) return `<p class="muted">${d.sources.some(s => s.error) ? "Nothing could be read yet - the cards above say why."
    : "Nothing read yet - the first lists come within a minute of the app's start."}</p>`;
  const typical = read.filter(s => s.typical != null).map((s, i) => `${Math.round(s.typical)}${i ? "" : " points"} on ${escapeHtml(s.title)}`).join(" and ");
  const none = `<td><span class="muted">–</span></td>`;
  const cells = (s, r) => !r ? (s.keyed ? none + none : none)
    : !s.keyed ? `<td><b>${count(r.mentions)}</b> <span class="muted small">${before(r)}</span> ${r.unusual ? UNUSUAL : ""}</td>`
      : `<td><b>${r.attention == null ? "–" : Math.round(r.attention)}</b> <span class="muted small">${r.usual == null ? "" : `usually ${Math.round(r.usual)}`}</span> ${r.unusual ? UNUSUAL : ""}
          <div class="small">${posts(s.key, r)} ${r.asked ? when(r) : ""}</div></td>
        <td>${tone(r) ? `${tone(r)}<div class="muted small">${against(r)}</div>` : `<span class="muted">–</span>`}</td>`;
  const head = (s, name) => `<th>${name}<div class="muted small">${escapeHtml(fmtEt(s.read_at))}</div></th>`;
  return `<p class="muted small">Shown, and kept with each play, to see whether it goes with better or worse trades: it moves no score and no order.
      Attention, from 0 to 100, is the day's so far, counted from the evening before; what is usual is a whole day's.
      <b>Unusual</b> means at least 10 posts and attention 20 points over the stock's own usual (a third of what is left to 100 where that is less), or three times the mentions of the day before.
      ${typical ? `For the typical stock the bullish posts less the bearish ones come to ${typical}; each tone is set against that of its own list.` : ""}
      ${d.stocks > d.rows.length ? `These are ${d.rows.length} of ${count(d.stocks)} stocks: unusual talk first, then those the bot follows, then the most talked about.` : ""}</p>
    <div class="table-scroll"><table class="ev-table signals-table">
      <thead><tr><th>Stock</th>${read.map(s => s.keyed ? head(s, `Attention on ${escapeHtml(s.title)}`) + `<th>Tone on ${escapeHtml(s.title)}</th>` : head(s, "Reddit mentions, 24 hours")).join("")}</tr></thead>
      <tbody>${d.rows.map(r => `<tr class="${open === r.symbol ? "open" : ""}">
        <td><b>${escapeHtml(r.symbol)}</b>${r.followed ? ` <span class="badge faint" title="Held, on the day's hot list, or with a play the bot asked about">followed</span>` : ""}</td>
        ${read.map(s => cells(s, r.readings[s.key])).join("")}</tr>`).join("")}</tbody></table></div>`;
}
