from __future__ import annotations

from types import SimpleNamespace

from autotradebot.core.enums import Side, StrategyKind, Timeframe
from autotradebot.core.models import Play
from autotradebot.execution.order_builder import build_exit_order, crossing_limit, plan_order
from autotradebot.util.clock import Session

CFG = SimpleNamespace(default_order_type="LIMIT", limit_offset_bps=5, time_in_force="DAY",
                      bracket_orders=True, allow_extended_hours=True)


def _play(ext=False, tf=Timeframe.SWING):
    return Play(symbol="AAA", side=Side.LONG, strategy="x", kind=StrategyKind.TECHNICAL,
                timeframe=tf, entry=100.0, stop=98.0, targets=[104.0], extended_hours_ok=ext)


def test_regular_session_limit_with_native_bracket():
    p = plan_order(_play(), Session.REGULAR, CFG)
    assert p["executable"] and p["order_type"] == "LIMIT"
    assert p["bracket_mode"] == "native"
    assert p["limit_price"] > 100.0                      # marketable-limit crosses up for a long


def test_closed_market_blocks():
    p = plan_order(_play(ext=True), Session.CLOSED, CFG)
    assert not p["executable"] and "closed" in p["reason"].lower()


def test_premarket_requires_extended_flag():
    blocked = plan_order(_play(ext=False), Session.PRE, CFG)
    assert not blocked["executable"] and "regular-hours" in blocked["reason"]

    ok = plan_order(_play(ext=True), Session.PRE, CFG)
    assert ok["executable"] and ok["order_type"] == "LIMIT"
    assert ok["order_session"] == "EXTENDED"
    assert ok["bracket_mode"] == "managed"               # no native stop in ext hours
    assert "pre-market" in ok["session_label"]


def test_an_extended_order_on_ibkr_says_that_no_stop_acts_until_the_open():
    for session, which in ((Session.PRE, "Pre-market"), (Session.POST, "After-hours")):
        for venue in ("ibkr-paper", "ibkr-live"):
            p = plan_order(_play(ext=True), session, CFG, venue=venue)
            assert p["executable"] and p["order_session"] == "EXTENDED"     # a click may still send it
            assert p["note"].startswith(which) and "No stop can act before 09:30" in p["note"]
            assert "98.00" in p["note"] and "exit manager holds" not in p["note"]
            assert p["bracket_mode"] == "at_open"
        on_simulator = plan_order(_play(ext=True), session, CFG, venue="paper")
        assert "exit manager holds the stop (98.00)" in on_simulator["note"]    # it works its stops in any session
        assert on_simulator["bracket_mode"] == "managed"
    regular = plan_order(_play(ext=True), Session.REGULAR, CFG, venue="ibkr-paper")
    assert (regular["note"], regular["bracket_mode"]) == ("", "native")


def test_market_order_type_regular():
    cfg = SimpleNamespace(**{**CFG.__dict__, "default_order_type": "MARKET"})
    p = plan_order(_play(), Session.REGULAR, cfg)
    assert p["order_type"] == "MARKET" and p["limit_price"] is None
    assert "market" in p["session_label"]


# ---------------------------------------------------------------- a limit that crosses the spread
def test_a_crossing_limit_goes_through_the_touch_never_inside_it():
    assert crossing_limit(100.00, Side.LONG, 5) == 100.05                   # a buy: 5 bps over the ask
    assert crossing_limit(9.13, Side.LONG, 5) == 9.14                       # half a cent rounds up to the next cent
    assert crossing_limit(9.12, Side.SHORT, 5) == 9.11                      # a short sale: under the bid, rounded down
    assert crossing_limit(100.00, Side.SHORT, 5) == 99.95
    assert crossing_limit(25.37, Side.LONG, 0) == 25.37 and crossing_limit(25.37, Side.SHORT, 0) == 25.37
    assert crossing_limit(0.8512, Side.LONG, 5) == 0.8517                   # under a dollar: hundredths of a cent
    assert crossing_limit(0.0, Side.LONG, 5) is None and crossing_limit(-1.0, Side.SHORT, 5) is None
    for touch in (3.01, 17.99, 250.5, 1234.56):
        assert crossing_limit(touch, Side.LONG, 5) > touch > crossing_limit(touch, Side.SHORT, 5)


def test_a_crossing_limit_never_goes_beyond_its_cap_and_says_when_it_cannot_cross():
    assert crossing_limit(100.51, Side.LONG, 5, cap=101.25) == 100.57       # the cap is far: 5 bps through the ask
    assert crossing_limit(101.24, Side.LONG, 5, cap=101.25) == 101.25       # held at the cap, still at or over the ask
    assert crossing_limit(101.25, Side.LONG, 5, cap=101.25) == 101.25
    assert crossing_limit(101.26, Side.LONG, 5, cap=101.25) is None         # the ask is past the cap: no cross
    assert crossing_limit(101.24, Side.LONG, 5, cap=101.259) == 101.25      # a cap off the cent is rounded inward
    assert crossing_limit(98.76, Side.SHORT, 5, cap=98.75) == 98.75
    assert crossing_limit(98.74, Side.SHORT, 5, cap=98.75) is None
    assert crossing_limit(98.76, Side.SHORT, 5, cap=98.741) == 98.75


def test_exits_stay_day_orders_whatever_an_entry_does():
    cfg = SimpleNamespace(time_in_force="DAY")
    out = build_exit_order("AAA", "LONG", 10, cfg=cfg, tag="exit:t1")
    assert out.tif.value == "DAY" and out.side is Side.SHORT and not out.is_entry
