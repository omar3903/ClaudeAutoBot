"""The dashboard's settings, run in node on a stand-in for the browser (page_stand_in.mjs): what a save in Autopilot's
settings dialog posts, and when it posts nothing, and what the sliders over the plays say. Skipped where node isn't
installed."""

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


# ---- Autopilot's settings dialog ---------------------------------------------------------------- #
#: Autopilot held to swing trades and one setup, its settings opened. ``tick`` sets the three boxes for the kinds of
#: trade, ``drawn`` lists the setups the dialog drew a box for (ticked or not) and ``save`` clicks Save
OPENED = """
const { S } = await load("state.js"), { initAutopilot } = await load("autopilot.js");
initAutopilot();
const abcd = { key: "abcd_pattern", title: "ABCD", kind: "TECHNICAL" };
const base = { enabled: true, effective: true, trade_types: ["SWING"], own_trade_types: ["SWING"],
  strategies: ["abcd_pattern"], noise_labels: {}, max_auto_positions: 2 };
const drawn = () => [...el("#modal-body").innerHTML.matchAll(/class="ap-strat-check" value="([^"]+)" (checked)?/g)]
  .map(m => ({ value: m[1], checked: !!m[2] }));
const everyElement = document.querySelectorAll;
document.querySelectorAll = s => s === ".ap-strat-check" ? drawn() : everyElement(s);      // the boxes as drawn
const open = async (autopilot = {}) => {
  S.state = { mode: "paper", autopilot: { ...base, ...autopilot } };
  await el("#ap-cfg").onclick(); await settle();
};
const tick = (day, swing, pairs) => {
  el("#ap-type-day").checked = day; el("#ap-type-swing").checked = swing; el("#ap-type-pairs").checked = pairs;
};
const save = async () => { await el("#modal-ok").onclick(); await settle(); };
const isOpen = () => !el("#modal").classList.contains("hidden");
S.strategies = { abcd_pattern: abcd };
"""


def test_unticking_the_last_kind_of_trade_saves_nothing_and_says_what_to_do(page):
    out = page(OPENED + """
        await open();
        tick(false, false, false); await save();
        const none = { posted: posted.length, open: isOpen(), toasts: [...toasts] };
        tick(false, false, true); await save();                              // the dialog is still there to correct
        return { none, then: posted.map(([url, body]) => [url, body.trade_types]), open: isOpen() };
    """)
    assert out["none"]["posted"] == 0 and out["none"]["open"]
    assert "at least one kind of trade" in out["none"]["toasts"][0] and "turn Autopilot off" in out["none"]["toasts"][0]
    assert out["then"] == [["/api/autopilot", ["PAIRS"]]] and not out["open"]


def test_a_strategy_list_that_did_not_load_leaves_the_allowed_setups_as_they_are(page):
    out = page(OPENED + """
        S.strategies = {};                                                    // the one request at page load failed
        answers["/api/strategies"] = () => { throw new Error("the app is restarting"); };
        await open(); const shown = el("#modal-body").innerHTML;
        tick(false, true, false); await save();
        const failed = posted.at(-1)[1];
        const other = { key: "failure_test", title: "Failure test", kind: "TECHNICAL" };
        answers["/api/strategies"] = { strategies: [abcd, other] };
        await open(); const boxes = drawn();                                  // asked for again when the dialog opens
        tick(false, true, false); await save();
        return { shown, failed, boxes, then: posted.at(-1)[1].strategies };
    """)
    assert "strategies" not in out["failed"]                                 # the app keeps the setups it has
    assert out["failed"]["trade_types"] == ["SWING"]                         # everything else is saved
    assert "couldn't be loaded" in out["shown"] and "<b>abcd pattern</b>" in out["shown"]
    assert out["boxes"] == [{"value": "abcd_pattern", "checked": True}, {"value": "failure_test", "checked": False}]
    assert out["then"] == ["abcd_pattern"]


def test_an_allowed_setup_missing_from_the_strategy_list_is_shown_and_kept(page):
    out = page(OPENED + """
        await open({ strategies: ["old_setup"] }); const boxes = drawn();
        tick(false, true, false); await save();
        return { boxes, posted: posted.at(-1)[1].strategies };
    """)
    assert out["boxes"] == [{"value": "abcd_pattern", "checked": False}, {"value": "old_setup", "checked": True}]
    assert out["posted"] == ["old_setup"]                                    # an empty list would mean every setup


# ---- the sliders over the plays ----------------------------------------------------------------- #
def test_the_position_slider_counts_its_dollars_on_what_the_cap_is_measured_on(page):
    out = page("""
        const { S, emit } = await load("state.js"), { initFilters } = await load("filters.js");
        initFilters();
        const said = capital => {
          S.state.capital = { max_position_pct: 12, practice_position_pct: 25, currency: "USD", ...capital };
          emit("capital", S.state.capital);
          return el("#pos-range").title;
        };
        return { whole: said({ account_value: 100000, limit: null }),
          part: said({ account_value: 100000, limit: 25000 }), over: said({ account_value: 20000, limit: 25000 }) };
    """)
    assert "12% of the account's value - about $12,000" in out["whole"]
    assert "3% of the account's value, about $3,000" in out["whole"]
    assert "12% of the trading capital - about $3,000" in out["part"]             # a set amount: sizing goes by it
    assert "3% of the trading capital, about $750" in out["part"]
    assert "about $2,400" in out["over"]                                          # the account is worth less than that
