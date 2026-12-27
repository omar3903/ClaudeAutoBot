/* Quitting: the dialog, the lock while positions close, the shut-down screen. */
import { $, VENUE_SHORT, escapeHtml, getLocal, plural, positionList, post } from "./util.js";
import { S, on, refreshState } from "./state.js";
import { closeDrawer, closeModal, openModal, toast, toastResult } from "./ui.js";
import { hideTip } from "./tooltips.js";

export function renderLock() {
  const q = S.state.quit;
  document.body.classList.toggle("locked", !!q);
  $("#btn-quit").disabled = !!q;
  const b = $("#quit-banner");
  if (!q) { b.classList.add("hidden"); return; }
  const symbols = (q.symbols || []).map(escapeHtml).join(", ");
  const looking = q.reset_sim ? [] : q.looking || [];         // sent before the app connected, not found out about yet
  const entries = q.reset_sim ? [] : (q.entries || []).filter(s => !looking.includes(s));   // called off, not heard of yet
  const orders = names => `${names.length === 1 ? "an entry order" : `${names.length} entry orders`} (${names.map(escapeHtml).join(", ")})`;
  const doing = [q.left ? `closing ${plural(q.left, "open position")}${symbols ? ` (${symbols})` : ""}` : "",
    entries.length ? `cancelling ${orders(entries)}` : "", looking.length ? `looking for ${orders(looking)}` : ""]
    .filter(Boolean).join(" and ");
  b.innerHTML = doing || q.waiting
    ? `<span>⏻ Quitting — ${doing || "checking what is still open"}. Nothing else can change until
       ${!q.left ? "that's done" : q.left === 1 ? "it's out" : "they're all out"}; then the app ${q.reset_sim ? "resets the simulator and " : ""}shuts down.
       You can still exit positions yourself.${q.waiting ? ` <b>${escapeHtml(q.waiting)}</b>` : ""}</span>
       <button class="mini" id="quit-cancel" title="Stop quitting: the positions still open stay open and managed, and the app unlocks">Stop quitting</button>`
    : `<span>⏻ Quitting — all positions are closed, finishing up…</span>`;
  b.classList.remove("hidden");
  const stop = $("#quit-cancel");
  if (stop) stop.onclick = async () => { toastResult(await post("/api/quit/cancel", {})); refreshState(); };
}

export function openQuitDialog(pv) {
  if (pv.quitting) { refreshState(); toast("Already closing positions before quitting", "warn"); return; }
  if (pv.unread) { toast("Couldn't read the open positions - try again", "bad"); return; }
  const n = pv.left || 0;
  const parked = (pv.parked || []).length
    ? `<p class="muted">Not touched — held on another platform or in another IBKR account: ${pv.parked.map(t =>
      `${escapeHtml(t.symbol)} (${VENUE_SHORT[t.venue] || escapeHtml(t.venue)})`).join(", ")}.</p>` : "";
  const looking = pv.looking || [];
  const entries = ((pv.entries || []).length
    ? `<p>The entry order${pv.entries.length === 1 ? "" : "s"} still working (${pv.entries.map(escapeHtml).join(", ")})
        ${pv.entries.length === 1 ? "is" : "are"} cancelled first, and any shares bought are closed too.</p>` : "")
    + (looking.length
      ? `<p>The app is still looking at the broker for the entry order${looking.length === 1 ? "" : "s"} sent before it last
        connected (${looking.map(escapeHtml).join(", ")}). Quitting waits for that, a minute or so, and any shares bought are
        closed too.</p>` : "");
  const keep = pv.keepable || [];
  if (keep.length) {
    const rest = n - keep.length;
    openModal({
      title: "Quit AutoTradeBot?",
      bodyHTML: `<p><b>${plural(keep.length, "swing position")}</b> on ${escapeHtml(pv.venue_label)} ${keep.length === 1 ? "has" : "have"} a stop order
        resting at the broker, so ${keep.length === 1 ? "it" : "they"} can stay open while the app is off:</p>${positionList(keep)}
        <p><button class="long" id="quit-keep">Keep ${keep.length === 1 ? "it" : "them"} open &amp; quit</button></p>
        <p class="muted">The broker's stops protect them until the app is back; it picks them up again when it starts. Targets and
        trailing are not worked while it is off.${rest > 0 ? ` The other ${plural(rest, "position")} (day trades, pair legs, or without a stop at the broker) ${rest === 1 ? "is" : "are"} closed first.` : ""}</p>${entries}
        <p><b>Close all &amp; quit</b> sends a market order for every position instead${pv.resets_simulator ? " and resets the simulator" : ""}.</p>${parked}`,
      okText: "Close all & quit", okClass: "danger", cancelText: "Cancel",
      onOk: () => sendQuit(true),
    });
    $("#quit-keep").onclick = () => { closeModal(); sendQuit(true, true); };
  } else if (pv.paper) {
    openModal({
      title: "Quit AutoTradeBot?",
      bodyHTML: `${n ? `<p>Every open paper position on ${escapeHtml(pv.venue_label)} is closed first:</p>${positionList(pv.positions)}` : "<p>No open paper positions.</p>"}${entries}
        <p>${pv.resets_simulator ? `Then the simulator is reset to $${Number(pv.reset_cash || 0).toLocaleString()} and the app shuts down.` : "Then the app shuts down."}</p>
        ${n ? '<p class="muted">Until the last position is out, nothing else can be changed.</p>' : ""}${parked}`,
      okText: n ? "Close all & quit" : "Quit", okClass: "danger",
      onOk: () => sendQuit(true),
    });
  } else if (n) {
    openModal({
      title: "Quit with LIVE positions open?",
      bodyHTML: `<div class="warn-box">${plural(n, "live position")} open on <b>${escapeHtml(pv.venue_label)}</b>.</div>${positionList(pv.positions)}${entries}
        <p><b>Exit all &amp; quit</b> sends a market order for each and shuts down once they've all closed. Nothing else can change meanwhile.</p>
        <p><b>Cancel</b> keeps them open and the app running, so their stops and targets stay managed.</p>${parked}`,
      okText: "Exit all & quit", okClass: "danger", cancelText: "Cancel",
      onOk: () => sendQuit(true),
    });
  } else {
    openModal({
      title: "Quit AutoTradeBot?",
      bodyHTML: `<p>No open live positions — the app shuts down.</p>${entries}${parked}`,
      okText: "Quit", okClass: "danger",
      onOk: () => sendQuit(true),
    });
  }
}

async function sendQuit(closeAll, keep = false) {
  const r = await post("/api/quit", { close_all: closeAll, keep });
  toastResult(r);
  if (r.quit) { S.state.quit = r.quit; renderLock(); }
}

export function showShutdown(note, warn = false) {
  if (S.stopped) return;
  S.stopped = true;
  closeModal(); closeDrawer(); hideTip();
  const d = document.createElement("div");
  d.className = "shutdown";
  d.innerHTML = `<div class="card"><h2>AutoTradeBot has shut down</h2>
    <p${warn ? ' class="warn-box"' : ""}>${escapeHtml(note || "")}</p>
    <p class="muted">You can close this tab. Start it again with <code>scripts\\start.bat</code>, or <code>python run.py</code>.</p></div>`;
  document.body.appendChild(d);
}

export function initQuit() {
  on("state", renderLock);
  $("#btn-quit").onclick = async () => {
    let pv;
    try { pv = await getLocal("/api/quit"); } catch (e) { toast(`Couldn't start quitting - ${e.message}`, "bad"); return; }
    openQuitDialog(pv);
  };
}
