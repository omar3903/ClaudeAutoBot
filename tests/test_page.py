"""The dashboard's own scripts, run in node on a stand-in for the browser (page_stand_in.mjs): what the page posts
for a click, and what its panels show after a push. Skipped where node isn't installed."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import autotradebot

NODE = shutil.which("node")
SCRIPTS = Path(autotradebot.__file__).resolve().parent / "web" / "js"
pytestmark = pytest.mark.skipif(NODE is None, reason="node isn't installed")


@pytest.fixture
def page(tmp_path):
    """Runs a scenario - the body of an async script, with the stand-in's names and ``load`` for a page script - and
    returns what it returns."""
    shutil.copytree(SCRIPTS, tmp_path / "js")
    shutil.copy(Path(__file__).with_name("page_stand_in.mjs"), tmp_path)
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")

    def run(scenario: str):
        (tmp_path / "scenario.js").write_text(
            'import { answers, el, posted, settle, toasts } from "./page_stand_in.mjs";\n'
            "const load = name => import(`./js/${name}`);\n"
            f"const result = await (async () => {{\n{scenario}\n}})();\n"
            "process.stdout.write(JSON.stringify(result), () => process.exit(0));\n", encoding="utf-8")
        done = subprocess.run([NODE, "scenario.js"], cwd=tmp_path, capture_output=True, text=True, encoding="utf-8",
                              timeout=60)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    return run


# ---- the detail panel and Execute --------------------------------------------------------------- #
#: a play on the board, its panel opened: ``assessed`` is the play as the app has it, ``order()`` what the panel shows
OPENED = """
const { S } = await load("state.js"), { renderPlays, selectPlay } = await load("plays.js");
const play = { id: "ply_1", symbol: "AAA", side: "LONG", strategy: "abcd_pattern", timeframe: "INTRADAY", entry: 50,
  stop: 48, targets: [56, 60], status: "PROPOSED", suggested_qty: 100, dollar_risk: 200, evidence: {} };
let assessed = play;
const push = p => { S.plays = [{ ...p }]; renderPlays(); };                      // what plays.updated does
answers["/api/plays/ply_1/assess"] = () => ({ ok: true, can_execute: true, play: assessed, reasons: [],
  session: "REGULAR", order_preview: { side: "BUY", qty: assessed.suggested_qty, order_type: "LIMIT",
    limit_price: assessed.entry, est_cost: assessed.suggested_qty * assessed.entry, est_risk: assessed.dollar_risk,
    stop_loss: assessed.stop, take_profit: assessed.targets[0], routes_to: "SIM" } });
const order = () => {
  const html = el("#detail-body").innerHTML, find = re => (html.match(re) || [])[1];
  return { shares: find(/BUY (\\d+) AAA/), stop: find(/>Stop<\\/span><span>([\\d.]+)/), risk: find(/Est\\. risk<\\/span><span>([^<]+)/) };
};
const asked = path => posted.filter(([url]) => url.endsWith(path)).length;
S.state = { mode: "paper", autopilot: {}, exit_manager: { enabled: false } };
push(play);
await selectPlay("ply_1"); await settle();
const moved = { ...play, stop: 46, targets: [62, 70], suggested_qty: 120, dollar_risk: 480 };
"""


def test_the_open_panel_shows_the_new_order_when_a_scan_changes_the_play(page):
    out = page(OPENED + """
        const first = order();
        assessed = moved; push(moved); await settle();
        const second = order(), times = asked("/assess");
        push(moved); push({ ...moved, last_price: 51, stop: 46.001 }); await settle();
        return { first, second, times, later: asked("/assess"), toasts };
    """)
    assert out["first"] == {"shares": "100", "stop": "48.00", "risk": "$200"}
    assert out["second"] == {"shares": "120", "stop": "46.00", "risk": "$480"} and out["times"] == 2
    assert out["toasts"] == ["A scan changed the AAA setup - the panel now shows the new order"]
    assert out["later"] == 2                        # a push that moves nothing the panel shows asks nothing


def test_a_push_that_lags_the_assessment_doesnt_ask_again_and_again(page):
    out = page(OPENED + """
        assessed = moved; await selectPlay("ply_1"); await settle();       // the app is ahead of the table's row
        push(play); push({ ...play, last_price: 51 }); await settle();
        const ahead = asked("/assess");
        push(moved); await settle();                                       // the row catches up: already on screen
        return { ahead, after: asked("/assess"), order: order(), toasts };
    """)
    assert out == {"ahead": 2, "after": 2, "order": {"shares": "120", "stop": "46.00", "risk": "$480"}, "toasts": []}


def test_a_push_during_the_assessment_is_not_missed(page):
    out = page(OPENED + """
        const old = answers["/api/plays/ply_1/assess"]();
        let answer;
        const now = answers["/api/plays/ply_1/assess"];
        answers["/api/plays/ply_1/assess"] = () => new Promise(done => { answer = done; });
        const opening = selectPlay("ply_1"); await settle();
        assessed = moved; push(moved);                                     // the scan's push overtakes the answer
        answers["/api/plays/ply_1/assess"] = now;
        answer(old); await opening; await settle();
        return order();
    """)
    assert out == {"shares": "120", "stop": "46.00", "risk": "$480"}


def test_execute_sends_the_order_the_panel_drew(page):
    out = page(OPENED + """
        answers["/api/plays/ply_1/approve"] = { ok: true, status: "SUBMITTED", qty: 100 };
        await el("#btn-approve").onclick(); await settle();
        return posted.filter(([url]) => url.endsWith("/approve"));
    """)
    assert out == [["/api/plays/ply_1/approve", {"entry": 50, "stop": 48, "target": 56, "qty": 100}]]


def test_execute_says_what_the_order_that_went_out_risks(page):
    """The last look prices an entry off the quote: at a price that has run it sends fewer shares, and risks more."""
    out = page(OPENED + """
        answers["/api/plays/ply_1/approve"] = { ok: true, status: "SUBMITTED", order_type: "LIMIT", qty: 98, est_risk: 245 };
        await el("#btn-approve").onclick(); await settle();
        return toasts;
    """)
    assert out == ["Order sent for AAA: 98 shares risking $245, LIMIT SUBMITTED"]


def test_execute_refused_because_the_order_changed_shows_the_new_one(page):
    out = page(OPENED + """
        answers["/api/plays/ply_1/approve"] = () => {
          assessed = moved;                                                // the board has moved; no push came yet
          return { ok: false, changed: true, reason: "the setup changed since you opened it" };
        };
        await el("#btn-approve").onclick(); await settle();
        const refused = order();
        answers["/api/plays/ply_1/approve"] = { ok: true, status: "SUBMITTED", qty: 120 };
        await el("#btn-approve").onclick(); await settle();
        return { refused, toasts, sent: posted.filter(([url]) => url.endsWith("/approve")).at(-1)[1] };
    """)
    assert out["refused"] == {"shares": "120", "stop": "46.00", "risk": "$480"}
    assert out["toasts"][0] == "Not sent: the setup changed since you opened it"
    assert out["sent"] == {"entry": 50, "stop": 46, "target": 62, "qty": 120}


# ---- the header --------------------------------------------------------------------------------- #
def test_the_headers_unrealized_leaves_out_a_position_with_no_price_and_says_so(page):
    out = page("""
        const { S } = await load("state.js"), { renderOpenPL } = await load("topbar.js");
        const shown = positions => {
          S.state = { positions };
          renderOpenPL();
          return [el("#a-pnl-open").textContent, el("#a-pnl-open").title];
        };
        const priced = { symbol: "AAA", qty: 10, market_price: 51, unrealized_pl: 10 };
        const blank = { symbol: "T07", qty: 1000, market_price: null, unrealized_pl: null };
        return { both: shown([priced, blank]), none: shown([blank, blank]), all: shown([priced]) };
    """)
    text, title = out["both"]
    assert text == "$10" and title.endswith("1 of them has no price right now and isn't counted")
    text, title = out["none"]
    assert text == "–" and title.endswith("2 of them have no price right now and aren't counted")
    assert out["all"][0] == "$10" and "no price" not in out["all"][1]


# ---- trading capital ---------------------------------------------------------------------------- #
def test_the_amount_the_capital_dialog_suggests_can_be_saved(page):
    """The box is filled in with the account's value in whole dollars: rounded up, it was more than the account holds."""
    out = page("""
        const { initTopbar } = await load("topbar.js");
        initTopbar();
        const suggested = [];
        for (const account_value of [1234567.89, 1234567.12]) {
          answers["/api/capital"] = { ok: true, capital: { account_value, buying_power: 4e6, currency: "CAD", limit: null,
            mode: "margin", effective: account_value, available: account_value, venue_label: "the account" } };
          await el("#btn-capital").onclick();
          const box = el("#modal-body").innerHTML.match(/id="cap-amt"[^>]*value="([^"]+)"/)[1];
          el("input[name=cap-mode]:checked").value = "amount";
          el("#cap-amt").value = box;
          suggested.push(box);
          await el("#modal-ok").onclick(); await settle();
        }
        return { suggested, sent: posted.filter(([url]) => url === "/api/capital").map(([, body]) => body.amount), toasts };
    """)
    assert out["suggested"] == ["1234567", "1234567"]
    assert out["sent"] == [1234567, 1234567] and not any("more than the account" in t for t in out["toasts"])


# ---- another IBKR account than the one connected ------------------------------------------------- #
OPEN_TRADES = """
    const { S } = await load("state.js"), B = await load("blotter.js");
    B.initBlotter();
    S.state = { mode: "paper", venue: { trading_on: "ibkr-paper", trading_on_label: "IBKR paper" }, positions: [], untracked: [] };
    const trade = (id, symbol, account) => ({ id, symbol, side: "LONG", status: "OPEN", quantity: 10, entry_price: 50, stop_price: 48,
      initial_stop_price: 48, target_price: 56, broker: "ibkr-paper", timeframe: "SWING", managed_exit: true, account,
      other_account: account !== "…0002" });
"""


def test_exit_all_counts_and_names_only_the_positions_of_the_connected_account(page):
    out = page(OPEN_TRADES + """
        const open = trades => { answers["/api/trades?status=OPEN"] = { trades }; return B.loadOpen(); };
        const shown = () => !el("#btn-exit-all").classList.contains("hidden");
        await open([trade("t1", "AAA", "…0001"), trade("t2", "BBB", "…0002")]);
        const both = shown();
        await el("#btn-exit-all").onclick(); await settle();
        const title = el("#modal-title").textContent, body = el("#modal-body").innerHTML;
        await open([trade("t1", "AAA", "…0001")]);
        el("#modal-title").textContent = "";
        await el("#btn-exit-all").onclick(); await settle();
        return { both, title, named: ["AAA", "BBB"].filter(s => body.includes(s)), away: shown(), asked: el("#modal-title").textContent, toasts };
    """)
    assert out["both"] and (out["title"], out["named"]) == ("Exit all 1 position?", ["BBB"])
    assert not out["away"] and out["asked"] == "" and out["toasts"][-1] == "No open positions to exit"


def test_a_streamed_price_leaves_the_row_of_another_accounts_position_alone(page):
    out = page(OPEN_TRADES + """
        S.state.positions = [{ symbol: "AAA", qty: 500, market_price: 61, unrealized_pl: 1 }];
        const cell = id => el(`#tab-open tr[data-record="${id}"] td[data-live="mark"]`);
        answers["/api/trades?status=OPEN"] = { trades: [trade("t1", "AAA", "…0001"), trade("t2", "AAA", "…0002")] };
        await B.loadOpen();
        ["t1", "t2"].forEach(id => { cell(id).outerHTML = "as drawn"; });
        B.tickOpen(["AAA"]);
        return { away: cell("t1").outerHTML, here: cell("t2").outerHTML };
    """)
    assert out["away"] == "as drawn" and "61.00" in out["here"]


def test_the_record_of_another_accounts_position_names_its_account_and_offers_no_exit(page):
    out = page(OPEN_TRADES + """
        const usual = globalThis.fetch;
        const record = async (id, account, server) => {
          answers[`/api/trades/${id}/chart`] = { ok: false, reason: "none" };
          globalThis.fetch = async (url, o) => url.endsWith("/record") ? { ok: true, status: 200, json: async () => ({ play: null, fills: [], orders: [],
            trade: trade(id, "AAA", account), venue_label: "IBKR paper", broker_position: null, ...server }) } : usual(url, o);
          await B.openRecord(id); await settle();
          const html = el("#drawer-body .rec-side").innerHTML;
          return [html.match(/At the broker<\\/span><span>([^<]*)/)[1], /id="rec-exit"\\s+disabled/.test(html)];
        };
        return { away: await record("t1", "…0001", { on_current_venue: false, other_account: true }),
                 here: await record("t2", "…0002", { on_current_venue: true, other_account: false }),
                 platform: await record("t3", "…0002", { on_current_venue: false, other_account: false }) };
    """)
    assert out["away"] == ["held in your IBKR account …0001 — log IB Gateway back in to it to manage", True]
    assert out["here"] == ["not reported yet", False]
    assert out["platform"] == ["held on IBKR paper — switch to it to manage", True]


def test_the_pl_summary_names_the_other_ibkr_accounts_row_by_its_last_characters(page):
    out = page("""
        const { S } = await load("state.js"), { loadStats } = await load("blotter.js");
        S.state = { mode: "paper", venue: { trading_on: "ibkr-paper" } };
        const made = total => ({ n_closed: 1, realized_total: total, win_rate: 0, expectancy: total });
        answers["/api/pnl"] = { realized_today: 5, realized_week: 5,
          by_venue: { "ibkr-paper": made(5), "ibkr-paper …0001": made(-50), "paper": made(1) } };
        await loadStats();
        return [...el("#tab-stats").innerHTML.matchAll(/<tr><td>(.*?)<\/td>/g)].map(m => m[1].replace(/<[^>]*>/g, ""));
    """)
    assert out[:3] == ["IBKR paper · orders go here now", "IBKR paper …0001", "simulator"]


def test_each_of_two_accounts_at_one_broker_opens_its_own_results(page):
    out = page("""
        const { openResults } = await load("results.js");
        const block = (account, net) => ({ venue: "ibkr-paper", account, label: `your IBKR paper account ${account}`, current: false,
          rows: [], setups: [], yardstick: null, total: { trades: 1, sessions: 0, net, gross: net, up: 0, down: 0, winners: 0 } });
        answers["/api/results"] = { venues: [block("…0002", 5), block("…0001", -50)], rate: {} };
        const buttons = ["ibkr-paper …0002", "ibkr-paper …0001"].map(key => ({ dataset: { venue: key } }));
        const all = document.querySelectorAll;
        document.querySelectorAll = s => s === "#results-side [data-venue]" ? buttons : all(s);
        openResults(); await settle();
        const shown = () => el("#results-body").innerHTML.match(/IBKR paper account \\S+/)[0];
        const first = shown();
        buttons[1].onclick(); await settle();
        const side = el("#results-side").innerHTML;
        return { first, second: shown(), keys: [...side.matchAll(/journal-day (active)?.*?data-venue="([^"]+)"/g)].map(m => [m[2], !!m[1]]) };
    """)
    assert (out["first"], out["second"]) == ("IBKR paper account …0002", "IBKR paper account …0001")
    assert out["keys"] == [["ibkr-paper …0002", False], ["ibkr-paper …0001", True]]


# ---- quitting ------------------------------------------------------------------------------------ #
@pytest.mark.parametrize("paper", [True, False])
def test_the_quit_dialog_and_banner_say_an_entry_sent_before_the_start_is_looked_for(page, paper):
    out = page("""
        const { S } = await load("state.js"), { openQuitDialog, renderLock } = await load("quit.js");
        const text = s => el(s).innerHTML.replace(/<[^>]*>/g, " ").replace(/\\s+/g, " ");
        const pv = { paper: %s, positions: [], left: 0, entries: [], looking: ["AAA"], keepable: [], parked: [],
          venue_label: "IBKR paper" };
        openQuitDialog(pv);
        const dialog = text("#modal-body");
        openQuitDialog({ ...pv, looking: [] });
        S.state = { quit: { left: 0, symbols: [], entries: ["AAA", "BBB"], looking: ["AAA"], waiting: "Looking." } };
        renderLock();
        return { dialog, plain: text("#modal-body"), banner: text("#quit-banner") };
    """ % json.dumps(paper))
    assert "still looking at the broker for the entry order sent before it last connected (AAA)" in out["dialog"]
    assert "looking" not in out["plain"]
    assert "cancelling an entry order (BBB) and looking for an entry order (AAA)" in out["banner"]


# ---- the Strategies panel ------------------------------------------------------------------------ #
def test_a_replay_in_progress_leaves_a_weight_being_typed_alone(page):
    out = page("""
        const { S } = await load("state.js"), { onReplayEvent } = await load("strategies.js");
        const { openDrawer } = await load("ui.js");
        S.state = { autopilot: {} }; S.strategies = [];
        openDrawer("strategies", "Strategies", "");
        await onReplayEvent("replay.started", { ok: true });
        const body = el("#drawer-body"), drawn = body.innerHTML;
        body.innerHTML = "a weight is being typed";
        await onReplayEvent("replay.progress", { stage: "day trades", done: 3, total: 40 });
        return { drawn, kept: body.innerHTML, progress: el("#replay-progress").textContent };
    """)
    assert 'id="replay-progress"' in out["drawn"]
    assert out["kept"] == "a weight is being typed" and out["progress"] == "day trades 3/40…"
