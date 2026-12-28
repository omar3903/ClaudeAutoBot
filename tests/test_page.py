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


# ---- social media --------------------------------------------------------------------------------- #
#: the Signals page's answer with a list from each source, at 10:40 of a Monday; what the scenario changes in it goes in
#: before the page opens
SIGNALS = """
Date.now = () => Date.parse("2026-12-28T15:40:00Z");
const { S } = await load("state.js"), { openSignals } = await load("signals.js");
const at = "2026-12-28T14:05:00+00:00", source = (key, title, keyed, more) => ({ key, title, keyed, read_at: at, stocks: 200, asked: 0,
  asked_at: null, typical: null, error: "", ...more });
const loud = { mentions: 1204, spread: 840, bull: 62, bear: 8, lean: 15, attention: 71.2, usual: 35, unusual: true, read_at: at };
const quiet = { mentions: 0, asked: true, read_at: "2026-12-28T15:10:00+00:00" };
const social = { key: true, own_error: "", poll_minutes: 30, requests_left: 231, stocks: 312,
  sources: [source("x", "X", true, { asked: 24, asked_at: quiet.read_at, typical: 36 }), source("reddit", "Reddit", true, { stocks: 100, typical: 11.5 }),
            source("apewisdom", "Reddit mentions", false, { stocks: 57 })],
  rows: [{ symbol: "SOCA", note: "X: attention 71", followed: true, readings: { x: loud, apewisdom: { mentions: 41, usual: 6, unusual: true, read_at: at } } },
         { symbol: "SOCQ", note: "", followed: true, readings: { x: quiet, reddit: { mentions: 40, bull: 10, bear: 30, lean: -15, read_at: at } } },
         { symbol: "SOCN", note: "", followed: false, readings: { x: { mentions: 30, bull: 40, bear: 10, lean: 14, read_at: at }, reddit: { mentions: 30, bull: 40, bear: 10, lean: -14, read_at: at } } },
         { symbol: "<b>", note: "", followed: false, readings: { reddit: { mentions: 1, spread: 1, attention: 12, usual: 11, bull: 100, bear: 0, read_at: at }, apewisdom: { mentions: 5, read_at: at } } }] };
const page = { enabled: true, checking: false, report: {}, sentiment: {}, settings: {}, signals: [], filings: [], headlines: [],
  calendar: { reports: 0 }, boosts: {}, strategies: {}, days: 30, social };
const plain = html => html.replace(/<[^>]+>/g, " ").replace(/\\s+/g, " ").trim(), text = () => plain(el("#signals-body").innerHTML);
const cells = () => [...el("#signals-body").innerHTML.matchAll(/<tr.*?<\\/tr>/gs)].map(([row]) => [...row.matchAll(/<t[hd].*?<\\/t[hd]>/gs)].map(([c]) => plain(c)));
answers["/api/signals"] = () => page;
answers["/api/signals/stock/SOCA"] = () => ({ symbol: "SOCA", filings: [], headlines: [], social: { x: loud, apewisdom: { mentions: 5, read_at: at } } });
"""


def test_the_signals_page_shows_the_talk_against_each_stocks_usual(page):
    out = page(SIGNALS + """
        openSignals("SOCA", "social"); await settle();
        return { html: el("#signals-body").innerHTML, shown: text(), table: cells() };
    """)
    assert "Social media · 312" in out["shown"]
    assert "Posts on X 30 min ago 200 stocks read Mon 09:05 AM ET · asked about 24 more the bot has plays in · 231 requests left this month · Adanos" in out["shown"]
    assert "Posts on Reddit 2 h ago 100 stocks read Mon 09:05 AM ET · Adanos" in out["shown"]
    assert "Reddit mentions 2 h ago 57 stocks · every 30 min from 4 AM to 8 PM on trading days · ApeWisdom" in out["shown"]
    assert "For the typical stock the bullish posts less the bearish ones come to 36 points on X and 12 on Reddit;" in out["shown"]
    head, *rows = out["table"]
    assert head == ["Stock", "Attention on X Mon 09:05 AM ET", "Tone on X", "Attention on Reddit Mon 09:05 AM ET", "Tone on Reddit",
                    "Reddit mentions, 24 hours Mon 09:05 AM ET"]
    assert rows == [
        ["SOCA followed", "71 usually 35 unusual 1,204 posts by 840 people", "62% bullish, 8% bearish more bullish than most stocks",
         "–", "–", "41 6 the day before unusual"],
        ["SOCQ followed", "– no posts since the evening before Mon 10:10 AM ET", "–",      # asked at its own time
         "– 40 posts", "10% bullish, 30% bearish less bullish than most stocks", "–"],
        ["SOCN", *["– 30 posts", "40% bullish, 10% bearish about like most stocks"] * 2, "–"],
        ["&lt;b&gt;", "–", "–", "12 usually 11 1 post in 1 thread", "100% bullish, 0% bearish too few posts to tell", "5"]]      # a name is only text
    assert out["html"].count('<tr class="open">') == 1 and "<td><b><b>" not in out["html"]


def test_the_signals_page_says_what_social_media_still_needs(page):
    out = page(SIGNALS + """
        const seen = {}, show = async name => { openSignals("SOCA", "social"); await settle(); seen[name] = text(); };
        Object.assign(social, { key: false, rows: [], stocks: 0 });
        await show("without");
        for (const s of social.sources) s.read_at = s.asked_at = null;
        social.key = true; await show("added");
        social.sources[0].error = "the key wasn't accepted - check it in Connections"; await show("refused");
        return seen;
    """)
    assert "Posts on X and Reddit No key Free from adanos.com: add it in Connections" in out["without"]
    assert "stocks read" not in out["without"] and "57 stocks" in out["without"]
    assert "Posts on X not yet the first reading comes within a minute" in out["added"] and "No key Free" not in out["added"]
    assert "Nothing read yet - the first lists come within a minute of the app's start." in out["added"]
    assert "Posts on X Couldn't be read the key wasn&#39;t accepted" in out["refused"]
    assert "Nothing could be read yet - the cards above say why." in out["refused"] and "Nothing read yet" not in out["refused"]


def test_a_source_that_fails_is_named_with_its_own_time_and_an_old_one_with_its_date(page):
    out = page(SIGNALS + """
        const reddit = social.sources[1];
        reddit.error = "it answered 503"; reddit.read_at = "2026-12-25T14:05:00+00:00";
        openSignals("SOCA", "social"); await settle(); const days = text();
        reddit.read_at = "2026-12-16T14:05:00+00:00";
        openSignals("SOCA", "social"); await settle(); const weeks = text();
        reddit.read_at = null;
        openSignals("SOCA", "social"); await settle();
        return { days, weeks, never: text(), columns: cells()[0] };
    """)
    assert "Posts on X 30 min ago 200 stocks" in out["days"]
    assert "Posts on Reddit Couldn't be read it answered 503 · last read Fri 09:05 AM ET" in out["days"]
    assert "it answered 503 · last read Wed, Dec 16, 09:05 AM ET" in out["weeks"]
    assert "it answered 503 Reddit mentions" in out["never"]
    assert [c.split(" Mon")[0] for c in out["columns"]] == ["Stock", "Attention on X", "Tone on X", "Reddit mentions, 24 hours"]


def test_the_card_of_x_tells_its_list_from_the_stocks_asked_about(page):
    out = page(SIGNALS + """
        const x = social.sources[0], seen = {}, show = async name => {
          openSignals("SOCA", "social"); await settle(); seen[name] = text().match(/Posts on X (.*?) Posts on Reddit/)[1]; };
        x.read_at = "2026-12-28T15:31:00+00:00"; await show("later");              // the list was read again after asking
        x.error = "it answered 503"; x.asked_at = "2026-12-28T15:36:00+00:00"; await show("failed");
        x.error = ""; social.own_error = "<i>no answer in time"; await show("own");
        return { ...seen, told: text().split("plays failed").length - 1 };
    """)
    assert out["later"].startswith("9 min ago 200 stocks read Mon 10:31 AM ET · asked about 24 more the bot has plays in ·")
    assert out["failed"] == "Couldn't be read it answered 503 · last read 9 min ago"
    assert out["own"] == ("4 min ago 200 stocks read Mon 10:31 AM ET · asked about 24 more the bot has plays in · the last request"
                          " about the bot's plays failed: &lt;i&gt;no answer in time · 231 requests left this month · Adanos")
    assert out["told"] == 1                                   # it is X that is asked


def test_a_stocks_story_has_what_is_said_about_it_and_switched_off_its_tab_is_gone(page):
    out = page(SIGNALS + """
        page.signals = [{ symbol: "SOCA", filings: [], effect: { LONG: { delta: 0, why: [] }, SHORT: { delta: 0, why: [] } } }];
        const tab = () => (el("#signals-body").innerHTML.match(/class="seg mini active" data-view="(\\w+)"/) || [])[1];
        const said = () => el("#signals-sub").textContent + el("#signals-tools").innerHTML;
        openSignals("SOCA", "social"); await settle(); const on = [tab(), said()];
        page.social = null;                                   // switched off in the settings: the stocks show, and the open one's story
        openSignals("SOCA", "social"); await settle();
        return { on, off: [tab(), said()], shown: text(), story: plain(el('[data-story="SOCA"] td').innerHTML) };
    """)
    assert out["on"][0] == "social" and out["off"][0] == "stocks" and "Social media" not in out["shown"]
    assert out["on"][1].count("social media") == 2 and "The lists of X and Reddit stay as read" in out["on"][1]
    assert "social media" not in out["off"][1] and "latest filings and the news now" in out["off"][1]
    assert ("On social media X 1,204 posts by 840 people · 62% bullish, 8% bearish (more bullish than most stocks)"
            " · attention 71 so far, usually 35 in a whole day unusual Mon 09:05 AM ET") in out["story"]
    assert "Reddit mentions 5 mentions in 24 hours Mon 09:05 AM ET" in out["story"]


def test_a_play_shows_what_is_said_about_its_stock_and_a_badge_only_when_it_is_unusual(page):
    out = page(OPENED + """
        const rows = [], create = document.createElement;
        document.createElement = tag => { const e = create(tag); rows.push(e); return e; };        // the row as it is drawn
        const row = p => { rows.length = 0; push(p); return rows.map(r => r.innerHTML).join(""); };
        const social = { x: { mentions: 120, spread: 96, bull: 90, bear: 1, lean: 40, attention: 71, usual: 35, unusual: true,
          read_at: "2026-12-28T14:05:00+00:00" } };
        const usual = row({ ...play, evidence: { social } });
        assessed = { ...play, evidence: { social, social_note: 'X: attention 71 so far"' } };
        const loud = row(assessed);
        selectPlay("ply_1"); await settle();
        return { usual, loud, panel: el("#detail-body").innerHTML.replace(/<[^>]+>/g, " ").replace(/\\s+/g, " ") };
    """)
    assert out["usual"] == ""                                 # usual talk changes nothing in the row: it isn't drawn again
    assert "talk-mark" in out["loud"] and "attention 71 so far&quot;. The score doesn't count it." in out["loud"]
    assert ("Social media X 120 posts by 96 people · 90% bullish, 1% bearish (more bullish than most stocks)"
            " · attention 71 so far, usually 35 in a whole day") in out["panel"]
    assert "social_note" not in out["panel"] and "The score and the order don't count it." in out["panel"]


def test_the_talk_badge_opens_the_social_media_tab(page):
    out = page(SIGNALS + """
        const { initPlays } = await load("plays.js"), heard = {}, seen = {};
        el("#plays-body").addEventListener = (type, act) => { heard[type] = act; };
        S.plays = [{ id: "ply_1", symbol: "SOCA" }];
        initPlays();
        for (const badges of [[".sig-mark", ".talk-mark"], [".sig-mark"]]) {
          heard.click({ target: { closest: s => badges.includes(s) ? {} : s.startsWith("tr") ? { dataset: { id: "ply_1" } } : null } });
          await settle(); seen[badges.at(-1)] = (el("#signals-body").innerHTML.match(/class="seg mini active" data-view="(\\w+)"/) || [])[1];
        }
        return seen;
    """)
    assert out == {".talk-mark": "social", ".sig-mark": "stocks"}
