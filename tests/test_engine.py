"""The engine: where orders go, dashboard changes applying live, scans on
schedule, quitting with positions open, trading capital, and the check that
removes open-trade records the broker no longer holds."""

from __future__ import annotations

import dataclasses
import datetime as dt
import os
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import fakes
from test_native_stop import _StopBroker
from autotradebot.core.enums import Side, StrategyKind, Timeframe
from autotradebot.core.models import Account, Fill, OrderResult, Play, Position
from autotradebot.engine import TradingEngine
from autotradebot.execution.executor import Executor
from autotradebot.engine.research_ops import PRACTICE_LABEL
from autotradebot.engine.reconcile import PositionCheck
from autotradebot.engine.runtime import load_filters
from autotradebot.risk.position_sizing import size_play
from autotradebot.scanner.filters import TradeFilters
from autotradebot.scanner.scanner import BENCHMARK, ScanResult
from autotradebot.util import clock


@pytest.fixture
def gateway():
    return fakes.FakeGateway(fakes.SYMBOLS + [BENCHMARK])


@pytest.fixture
def port():
    """Whether IB Gateway answers on its port."""
    return {"open": False}


def _new_engine(tmp_path, gateway, port) -> TradingEngine:
    return TradingEngine(data_dir=tmp_path / "data", runtime_path=tmp_path / "runtime.json",
                         broker_factory=fakes.broker_factory(gateway), port_check=lambda host, p: port["open"],
                         listings=fakes.FakeListings(fakes.SYMBOLS), fundamentals=fakes.NoFundamentals(),
                         init_database=False)


@pytest.fixture
def engine(tmp_path, gateway, port, monkeypatch):
    """An engine whose paper orders go to the built-in simulator, with IB Gateway down until a test connects it
    (_connect: prices only). A test of orders going to the IBKR paper account switches to it (_on_ibkr). No
    strategy is proven here, and the sizing tests below are about the usual limits: the smaller position cap of a
    setup at practice size is switched off (100) - the tests of that cap switch it on themselves."""
    from autotradebot.config import get_settings
    from autotradebot.persistence.db import DB

    monkeypatch.setattr(get_settings().config.risk, "practice_position_pct", 100.0)

    # a database of its own, so open trades left by other tests can't leak in
    DB.init(url=f"sqlite:///{(tmp_path / 'engine.sqlite').as_posix()}")
    DB.create_all()
    (tmp_path / "runtime.json").write_text('{"paper_platform": "simulator"}', encoding="utf-8")
    e = _new_engine(tmp_path, gateway, port)
    e._bind()
    yield e
    e.stop()
    DB.engine.dispose()
    DB.init(url=os.environ["DATABASE_URL"])


def _play(symbol="AAPL", side=Side.LONG, strategy="vwap_reclaim"):
    return Play(symbol=symbol, side=side, strategy=strategy, kind=StrategyKind.TECHNICAL,
                timeframe=Timeframe.SWING, entry=100.0, stop=95.0, targets=[110.0])


def _open(engine, symbol="AAPL", venue="paper", side=Side.LONG, qty=5):
    p = _play(symbol, side)
    p.suggested_qty = qty
    engine.repo.record_play(p)
    return engine.repo.open_trade(p, 100.0, qty, venue)


def _closes_fill(engine):
    """Stand-in for the broker: every close fills at 101."""
    closed = []

    def close(tid, reason="manual"):
        closed.append(engine.repo.get_trade(tid)["symbol"])
        return {"ok": True, "status": "FILLED",
                "trade": engine.repo.close_trade(tid, exit_price=101.0, exit_reason=reason)}

    engine.executor.close_trade = close
    return closed


def _connect(engine, port):
    port["open"] = True
    assert engine._retry_connection(force=True)


def _on_ibkr(engine):
    """Paper orders to the IBKR paper account, as the dashboard's switch sends them."""
    assert engine.set_paper_platform("ibkr")["ok"]


# ---------------------------------------------------------------- where orders go
def _refused_entry(engine):
    """An entry sent the way an approval sends it: what came back, and whether anything was booked."""
    from autotradebot.execution.order_builder import plan_order

    p = _play("AAPL")
    p.suggested_qty = 5
    engine.repo.record_play(p)
    out = engine.executor.execute_play(p, Account(account_id="X", equity=50_000.0, cash=50_000.0),
                                       plan=plan_order(p, clock.Session.REGULAR, engine.settings.config.execution))
    return out, engine.repo.open_trades()


def test_a_gateway_that_is_down_never_sends_the_orders_to_the_simulator(engine, tmp_path, gateway, port):
    _on_ibkr(engine)                                                      # IB Gateway is down
    snap = engine.snapshot()
    assert engine.paper_platform == "ibkr" and snap["venue"]["trading_on"] == "ibkr-paper"
    assert engine.broker.name == "ibkr" and not engine.broker.is_connected and not snap["data"]["connected"]
    assert snap["connection"]["cls"] == "bad" and snap["connection"]["action"] == "connections"
    assert "none go to the simulator" in snap["connection"]["detail"]
    assert any("IB Gateway" in b for b in engine.connections.blockers)
    out, booked = _refused_entry(engine)
    assert not out["ok"] and "isn't connected" in out["reason"] and booked == []     # refused, not filled elsewhere
    assert engine.exit_manager.venue == engine.executor.venue == "ibkr-paper"

    r = engine.reconnect()                                                # still down: the button says so
    assert not r["ok"] and "no order goes out until it's back" in r["reason"] and engine._venue == "ibkr-paper"
    refresh = engine.refresh_account_now()
    assert not refresh["ok"] and "isn't reachable yet" in refresh["reason"]

    engine.stop()                                                         # a start with the Gateway down: the same
    again = _started_again(tmp_path, gateway, port)
    try:
        assert again._venue == "ibkr-paper" and again.broker.name == "ibkr" and not again.broker.is_connected
    finally:
        again.stop()


def test_orders_held_for_the_gateway_go_to_it_once_it_answers(engine, port, gateway, monkeypatch):
    _on_ibkr(engine)
    heard = []
    monkeypatch.setattr(engine, "_publish", lambda topic, **p: heard.append(topic))
    engine.quit_state = {"mode": "paper"}                                 # even while quitting: nothing moves
    _connect(engine, port)
    assert engine._venue == "ibkr-paper" and engine.broker is gateway and engine.executor.broker is gateway
    assert engine._account is not None and "broker.connected" in heard


def test_live_stays_on_the_live_account_while_its_gateway_is_down_and_reconnects_by_itself(
        engine, tmp_path, gateway, port, monkeypatch):
    import json

    engine.stop()
    _allow_live(engine, monkeypatch)                                      # config.yaml allows Live
    (tmp_path / "runtime.json").write_text(json.dumps({"mode": "live", "paper_platform": "simulator"}))
    live = _started_again(tmp_path, gateway, port)                        # the app restarts with the Gateway down
    try:
        assert live.mode == "live" and live._venue == "ibkr-live" and not live.broker.is_connected
        assert live._live_blockers and _refused_entry(live)[0]["reason"].startswith("Your IBKR live account")
        _connect(live, port)
        assert live.mode == "live" and live._venue == "ibkr-live" and live.broker is gateway
        assert gateway.kw["mode"] == "live" and gateway.kw["readonly"] is False
    finally:
        live.stop()


def test_the_chosen_account_connects_once_the_gateway_answers(engine, port, gateway):
    _on_ibkr(engine)
    assert not engine._retry_connection(force=True)                   # still down
    _connect(engine, port)
    snap = engine.snapshot()
    assert engine._venue == "ibkr-paper" and engine.broker is gateway and gateway.kw["readonly"] is False
    assert snap["data"] == {"source": "ibkr", "connected": True, "delayed": False, "reason": ""}
    assert snap["account"]["equity"] == 50_000 and snap["connection"]["cls"] == "good"
    assert not engine._retry_connection(force=True)                   # already connected
    assert engine.exit_manager.quote_fn("T01").last > 0               # exits are priced off the Gateway


def test_the_snapshot_shows_only_the_end_of_the_account_id(engine, port, gateway, monkeypatch):
    # every open tab gets the snapshot: the account id is masked there as on the Connections panel
    status = gateway.session_status
    monkeypatch.setattr(gateway, "session_status", lambda: {**status(), "account": "DU1234567"})
    _connect(engine, port)
    session = engine.snapshot()["venue"]["ibkr_session"]
    assert session["account"] == "…4567" and session["market_data"] == "live"
    assert gateway.session_status()["account"] == "DU1234567"          # the connection's own copy is untouched
    monkeypatch.setattr(gateway, "session_status", status)
    assert engine.snapshot()["venue"]["ibkr_session"]["account"] is None   # not known yet: nothing to show


def test_the_simulator_takes_only_prices_from_the_gateway(engine, port, gateway):
    assert engine.set_paper_platform("simulator")["ok"]
    _connect(engine, port)
    assert engine._venue == "paper" and engine.broker.name == "paper"
    assert gateway.kw["readonly"] is True and engine.md.attached
    assert engine.snapshot()["connection"]["label"] == "Simulator"


def test_the_day_trades_and_todays_pl_shown_are_the_account_orders_go_to(engine):
    for symbol, venue, exit_price in (("T01", "ibkr-paper", 104.0), ("T02", "ibkr-paper", 101.0),
                                      ("T03", "paper", 98.0)):
        engine.repo.close_trade(_open(engine, symbol, venue), exit_price=exit_price, exit_reason="target")
    held = SimpleNamespace(round_trips=0)

    def shown():
        snap = engine.snapshot()
        return (snap["day_trades_5d"], snap["pnl"]["realized_today"], engine.pnl_summary()["realized_today"],
                engine.pdt.day_trades_last_5_sessions(held))

    assert shown() == (1, -10.0, -10.0, 1)                               # on the simulator: its trade only
    _on_ibkr(engine)
    assert shown() == (2, 25.0, 25.0, 2)                                 # the IBKR paper account's two
    assert engine.pnl_summary()["realized_total"] == 15.0                # the history keeps every venue's


def test_auto_connect_never_moves_orders_away_from_open_positions(engine, port):
    tid = _open(engine, "AAPL")                                          # on the simulator
    engine.paper_platform = "ibkr"                                       # the switch says IBKR, the orders don't
    port["open"] = True
    assert not engine._retry_connection(force=True)
    assert engine._venue == "paper" and "AAPL" in engine.connections.blockers[0]
    engine.repo.delete_trade(tid)
    engine.quit_state = {"mode": "paper"}
    assert not engine._retry_connection(force=True)                   # never while quitting


def _allow_live(engine, monkeypatch):
    """config.yaml's account.allow_live_mode: true - the switch Live needs."""
    monkeypatch.setattr(engine.settings.config.account, "allow_live_mode", True)


def test_live_needs_the_switch_in_config_yaml(engine, port, monkeypatch):
    port["open"] = True                                                   # the live Gateway answers
    r = engine.set_mode("live")
    assert not r["ok"] and "allow_live_mode" in r["reason"] and "dashboard" in r["reason"]
    assert engine.mode == "paper" and engine._venue != "ibkr-live"
    assert engine.runtime.read().get("mode", "paper") == "paper"
    _allow_live(engine, monkeypatch)
    r = engine.set_mode("live")
    assert r["ok"] and engine.mode == "live" and engine._venue == "ibkr-live"


def test_a_saved_live_choice_starts_in_paper_without_the_switch(tmp_path, gateway, port, monkeypatch, caplog):
    import json
    import logging

    runtime = tmp_path / "runtime.json"
    runtime.write_text(json.dumps({"mode": "live", "paper_platform": "ibkr"}), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="autotradebot.engine.engine"):
        e = _new_engine(tmp_path, gateway, port)
    assert e.mode == "paper" and "allow_live_mode" in caplog.text
    # saved as paper at once: turning the switch on later doesn't reopen Live by itself
    assert e.runtime.read() == {"mode": "paper", "paper_platform": "ibkr"}

    runtime.write_text(json.dumps({"mode": "live"}), encoding="utf-8")
    _allow_live(e, monkeypatch)
    assert _new_engine(tmp_path, gateway, port).mode == "live"            # with the switch on, Live is restored


def test_a_quit_of_the_live_account_isnt_resumed_on_paper_without_the_switch(tmp_path, gateway, port, caplog):
    import json
    import logging
    from autotradebot.persistence.db import DB
    from autotradebot.persistence.repository import Repository

    DB.init(url=f"sqlite:///{(tmp_path / 'engine.sqlite').as_posix()}")
    DB.create_all()
    e = None
    try:
        held = SimpleNamespace(repo=Repository())
        paper, live = _open(held, "T01", venue="ibkr-paper"), _open(held, "T02", venue="ibkr-live")
        port["open"] = True                                               # both Gateways answer
        (tmp_path / "runtime.json").write_text(json.dumps({"mode": "live", "paper_platform": "ibkr", "quit": {
            "started_at": "2026-10-01T15:00:00+00:00", "mode": "live", "venue": "ibkr-live", "by": "operator",
            "reset_sim": False, "keeping": []}}), encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="autotradebot.engine.engine"):
            e = _new_engine(tmp_path, gateway, port)
        assert e.mode == "paper" and e.quit_state is None and "quit" not in e.runtime.read()
        assert "1 live position(s) stay open" in caplog.text and "T02" in caplog.text
        e._bind()
        closed = _closes_fill(e)
        e._quit_retry_at = 0
        e._check_quit_progress()
        # the paper account's positions aren't closed in its place, and nothing shuts down
        assert closed == [] and e.quit_state is None and e._venue == "ibkr-paper"
        assert {e.repo.get_trade(t)["status"] for t in (paper, live)} == {"OPEN"}
    finally:
        if e is not None:
            e.stop()
        DB.engine.dispose()
        DB.init(url=os.environ["DATABASE_URL"])


def test_live_is_refused_when_the_live_gateway_is_unreachable(engine, monkeypatch):
    _allow_live(engine, monkeypatch)
    r = engine.set_mode("live")
    assert not r["ok"] and r["blockers"] and engine.mode == "paper"


def test_switching_is_blocked_while_positions_are_open_here(engine, monkeypatch):
    _allow_live(engine, monkeypatch)
    monkeypatch.setattr(engine.repo, "open_trades", lambda: [{"id": "trd_1", "symbol": "AAPL", "broker": "paper"}])
    r = engine.set_mode("live")
    assert not r["ok"] and "AAPL" in r["reason"] and engine.mode == "paper"
    assert engine.set_paper_platform("simulator")["ok"]                # orders stay on the simulator


def test_switching_is_blocked_while_an_entry_order_is_working_here(engine, monkeypatch):
    broker, _, _ = _entry_working(engine, monkeypatch)
    engine.paper_platform = "ibkr"
    _allow_live(engine, monkeypatch)
    for refused in (engine.set_paper_platform("simulator"), engine.set_mode("live")):
        assert not refused["ok"] and "entry order for AAA is still working" in refused["reason"]
    assert (engine._venue, engine.mode, engine.paper_platform) == ("ibkr-paper", "paper", "ibkr")
    assert [w["symbol"] for w in engine.working_entries()] == ["AAA"]        # still followed

    assert engine.cancel_working_orders()["ok"] and broker.cancelled == ["1"]    # the way out the reason names
    assert not engine.set_paper_platform("simulator")["ok"]                 # asked for, not confirmed yet
    _ends(broker, "CANCELED", 0)
    engine._sync_orders()
    assert engine.set_paper_platform("simulator")["ok"] and engine._venue == "paper"


def test_unknown_platforms_and_bad_settings_are_rejected(engine):
    assert not engine.set_paper_platform("elsewhere")["ok"]
    r = engine.save_secrets({"IBKR_PAPER_PORT": "nope"})
    assert not r["ok"] and "whole number" in r["reason"]


# ---------------------------------------------------------------- filters and strategies
def test_trade_filters_normalise_and_explain_refusals():
    f = TradeFilters.build(["long"], ["swing"], ["energy"])
    assert (f.sides, f.timeframes, f.sectors) == (("LONG",), ("SWING",), ("Energy",))
    assert f.refusal("LONG", "SWING", "Energy") is None
    assert "short" in f.refusal("SHORT", "SWING", "Energy")
    assert "intraday" in f.refusal("LONG", "INTRADAY", "Energy")
    assert "Technology" in f.refusal("LONG", "SWING", "Technology")
    assert TradeFilters.build() == TradeFilters()
    with pytest.raises(ValueError):
        TradeFilters.build(sides=[])
    with pytest.raises(ValueError):
        TradeFilters.build(timeframes=["weekly"])


def test_filter_changes_apply_to_the_board_the_scanner_and_the_next_run(engine):
    engine.board.replace([_play("AAPL"), _play("TSLA", side=Side.SHORT)])
    r = engine.set_filters(sides=["LONG"])
    assert r["ok"] and r["removed_plays"] == 1 and not r["rescanning"]     # narrowing just trims
    assert engine.scanner.filters is engine.filters and engine.filters.sides == ("LONG",)
    assert load_filters(engine.runtime.read()["filters"], []) == engine.filters   # remembered
    assert engine._scan_request is None

    r = engine.set_filters(sides=["LONG", "SHORT"])
    assert r["ok"] and r["rescanning"] and engine._scan_request == "full"   # widening rescans
    assert not engine.set_filters(timeframes=[])["ok"]


def test_sector_filter_is_normalised_and_remembered(engine):
    r = engine.set_filters(sectors=["Energy", "Consumer Cyclical"])
    assert r["ok"] and r["filters"]["sectors"] == ["Consumer Discretionary", "Energy"]
    assert engine.runtime.read()["filters"]["sectors"] == ["Consumer Discretionary", "Energy"]
    assert engine.set_filters(sectors=[])["filters"]["sectors"] == []


def test_strategy_panel_switches_setups_live_and_remembers_only_changes(engine):
    key = next(r["key"] for r in engine.strategy_state() if r["enabled"] and r["timeframe"] == "INTRADAY")
    engine.board.replace([_play(strategy=key)])

    r = engine.set_strategy(key, enabled=False)
    assert r["ok"] and key not in {s.key for s in engine.scanner.strategies}
    assert engine.board.plays == {} and engine._scan_request is None       # its plays leave the board
    assert engine.runtime.read()["strategies"] == {key: {"enabled": False}}

    r = engine.set_strategy(key, weight=2.5)
    assert r["ok"] and next(x for x in r["strategies"] if x["key"] == key)["weight"] == 2.5
    assert engine._scan_request == "full"                                 # no watchlist yet
    assert not engine.set_strategy(key, weight=9)["ok"]
    assert not engine.set_strategy(key, weight="heavy")["ok"]
    assert not engine.set_strategy("no_such_setup", enabled=True)["ok"]

    engine.set_strategy(key, enabled=True)                                # back to the config default
    assert engine.strategy_overrides == {key: {"weight": 2.5}}
    assert key in {s.key for s in engine.scanner.strategies}
    assert engine.reset_strategies()["ok"] and engine.strategy_overrides == {}


def test_autopilot_is_part_of_the_snapshot_and_remembered(engine):
    snap = engine.snapshot()
    assert "trade_types" in snap["autopilot"] and snap["scan"]["fast"] is False
    # the status strip: what it is doing now and why, and today's closed trades by setup
    assert snap["autopilot"]["headline"]["state"] == "off" and snap["autopilot"]["today"] == []
    out = engine.set_autopilot(enabled=True, trade_types=["INTRADAY", "SWING"])
    assert out["ok"] and out["autopilot"]["enabled"] is True
    assert set(out["autopilot"]["trade_types"]) == {"INTRADAY", "SWING"}
    assert out["autopilot"]["headline"]["state"] != "off" and out["autopilot"]["headline"]["text"]
    assert engine.runtime.read()["autopilot"]["enabled"] is True


# ---------------------------------------------------------------- scans
def test_scan_settings_are_checked_saved_and_used(engine, tmp_path, gateway, port):
    r = engine.set_scan_settings(cycle_minutes=4, premarket_time="07:45")
    assert r["ok"] and "07:45" in r["note"] and "4 minutes" in r["note"]
    assert r["scan"]["settings"]["premarket_time"] == "07:45"
    assert engine.runtime.read()["scan"]["cycle_minutes"] == 4
    assert "04:00 to 09:00" in engine.set_scan_settings(premarket_time="09:45")["reason"]
    assert "between 3 and 5" in engine.set_scan_settings(cycle_minutes=2)["reason"]
    assert engine.set_scan_settings(cycle_minutes=4)["note"] == "No change."
    assert _new_engine(tmp_path, gateway, port).scan_settings.cycle_minutes == 4      # after a restart


def test_scan_requests_queue_and_never_downgrade_a_full_scan(engine):
    r = engine.request_scan("cycle")
    assert r["ok"] and r["kind"] == "full"                                # no watchlist yet
    assert engine.request_scan("cycle")["ok"] and engine._scan_request == "full"
    assert not engine.request_scan("weekly")["ok"]


def test_without_the_gateway_a_scan_backs_off_quietly(engine):
    engine._run_scan("full")
    assert engine._scan_running is None and len(engine.board) == 0
    assert engine._scan_retry_at > time.monotonic() and engine._due_scan() is None


def test_scans_follow_the_schedule(engine, port, monkeypatch):
    assert engine._due_scan() == "full"                                   # nothing built yet
    _connect(engine, port)
    engine._run_scan("full")
    assert engine.scanner.watchlist.hot_symbols() and engine.watchlist_state()["watchlist"]["hot"]

    engine._gappers_session = engine.scanner.watchlist.session           # the gap check is covered below
    monkeypatch.setattr(clock, "is_market_open", lambda *a, **k: False)
    assert engine._due_scan() is None                                     # built for this session; market shut
    monkeypatch.setattr(clock, "is_market_open", lambda *a, **k: True)
    assert engine._due_scan() == "cycle"
    engine._run_scan("cycle")
    engine._last_plays_at = time.monotonic()                              # the quick re-check has just run too
    assert engine._due_scan() is None                                     # the next cycle is minutes away
    engine.board.replace([_play("AAPL")], None)
    engine._last_plays_at -= engine.settings.config.scanner.plays_refresh_seconds + 1
    assert engine._due_scan() == "plays"                                  # plays on the board are re-checked
    engine._run_scan("plays")
    assert engine._due_scan() is None and engine.scan_status()["running"] is None

    engine._last_wide_at -= engine.scan_settings.wide_minutes * 60 + 1     # half an hour on: every stock
    assert engine._due_scan() == "wide"
    engine._run_scan("wide")
    assert engine.scan_status()["last_wide"]["kind"] == "wide" and engine._due_scan() is None
    engine._last_wide_at -= engine.scan_settings.wide_minutes * 60 + 1
    assert engine.set_scan_settings(wide_minutes=0)["note"] == "The wide scan is off."
    assert engine._due_scan() is None                                     # switched off: never due
    assert engine.request_scan("wide")["ok"]                              # but it can still be asked for...
    assert engine._due_scan() == "wide" and engine._due_scan() is None    # ...and the request is honoured once

    engine.set_autopilot(enabled=True, trade_types=["INTRADAY"])
    engine._last_fast_at -= engine.settings.config.scanner.fast_cycle_seconds + 1
    assert engine._due_scan() == "fast"
    status = engine.scan_status()
    assert status["last_full"]["kind"] == "full" and status["last_cycle"]["kind"] == "cycle"

    # the gap check: due once between its time and the open, on today's watchlist; it moves no plays
    session = engine.scanner.watchlist.session
    engine._gappers_session = None
    at = dt.datetime.combine(session, dt.time(9, 20), tzinfo=clock.NY)
    monkeypatch.setattr(clock, "now_ny", lambda: at)
    assert engine._due_scan() == "gappers"
    before = set(engine.board.plays)
    engine._run_scan("gappers")
    assert engine._gappers_session == session and set(engine.board.plays) == before
    assert engine.scan_status()["last_gappers"]["kind"] == "gappers" and engine._due_scan() != "gappers"
    assert engine.request_scan("gappers")["ok"] and engine._scan_request == "gappers"


def test_the_days_replay_starts_itself_after_the_morning_scan_and_only_once(engine, port, monkeypatch):
    _connect(engine, port)
    started = []
    monkeypatch.setattr(engine, "start_replay", lambda *a, **k: started.append(1) or {"ok": True, "note": "n"})
    engine.settings.config.replay.daily = True

    monkeypatch.setattr(clock, "is_market_open", lambda *a, **k: True)
    engine._run_scan("full")
    assert started == []                                                    # not while the session is open
    monkeypatch.setattr(clock, "is_market_open", lambda *a, **k: False)
    engine._run_scan("full")
    assert started == [1] and engine._replay_session == clock.session_date()
    engine._run_scan("full")
    assert started == [1]                                                   # once a session, however often it scans
    engine._run_scan("cycle")
    assert started == [1]                                                   # and only after the full scan

    engine._replay_session = None
    engine.replay._thread = None
    monkeypatch.setattr(type(engine.replay), "running", property(lambda self: True))
    engine._run_scan("full")
    assert started == [1]                                                   # not while one is already running
    monkeypatch.setattr(type(engine.replay), "running", property(lambda self: False))
    engine._replay_session, engine.quit_state = None, {"by": "operator"}
    engine._run_scan("full")
    assert started == [1]                                                   # nor while the app is quitting
    engine.quit_state = None
    engine.settings.config.replay.daily = False
    engine._replay_session = None
    engine._run_scan("full")
    assert started == [1]                                                   # switched off in config.yaml


def test_a_replay_that_couldnt_start_is_tried_again_and_never_stops_the_scans(engine, port, monkeypatch):
    _connect(engine, port)
    monkeypatch.setattr(clock, "is_market_open", lambda *a, **k: False)
    engine.settings.config.replay.daily = True
    monkeypatch.setattr(engine, "start_replay", lambda *a, **k: {"ok": False, "reason": "not connected"})
    engine._run_scan("full")
    assert engine._replay_session is None                                   # refused: not done for the day

    def gateway_dropped(*a, **k):
        raise RuntimeError("IB Gateway isn't connected")

    monkeypatch.setattr(engine, "start_replay", gateway_dropped)
    engine._run_scan("full")                                                # raises inside - the scan still completes
    assert engine.scan_status()["last_full"]["kind"] == "full"

    # the scan loop itself keeps going whatever one pass throws
    passes = []

    def one_bad_pass():
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("boom")
        engine._stop.set()

    monkeypatch.setattr(engine, "_due_scan", one_bad_pass)
    monkeypatch.setattr(engine._stop, "wait", lambda *a, **k: None)
    monkeypatch.setattr(engine._scan_wake, "wait", lambda *a, **k: None)
    engine._scan_loop()
    assert passes == [1, 1]


def test_the_session_the_daily_replay_ran_for_survives_a_restart(engine, tmp_path, gateway, port):
    engine._replay_session = clock.session_date()
    engine.stop()
    again = _started_again(tmp_path, gateway, port)
    try:
        assert again._replay_session == clock.session_date()
    finally:
        again.stop()


def test_the_replays_earnings_history_reads_sec_times_the_way_the_news_does(engine, tmp_path):
    assert engine.earnings._times is engine.signals.accepted        # one reader, so a filing's page is asked once
    assert engine.signals.accepted.path == tmp_path / "data" / "signals" / "sec_accepted.json"


def test_a_replay_a_restart_interrupted_is_resumed_once_and_an_older_one_is_dropped(engine, port, monkeypatch):
    last = clock.prev_trading_day(clock.session_date())
    checkpoint = engine.replay.checkpoint
    checkpoint.begin({"fingerprint": "f", "last": last.isoformat(), "sessions": 7, "swing_sessions": 30, "jobs": 5},
                     resume=False)
    checkpoint.add(("swing", "T01"), [])
    started, events = [], []
    monkeypatch.setattr(engine.replay, "start", lambda **kw: started.append(kw) or {"ok": True, "note": "n"})
    monkeypatch.setattr(engine, "_publish", lambda topic, **p: events.append((topic, p)))

    engine._resume_replay()                                                  # no Gateway yet
    _connect(engine, port)
    engine._resume_replay()                                                  # no watchlist yet
    engine.settings.config.replay.daily = False
    engine._run_scan("full")
    engine.quit_state = {"by": "operator"}
    engine._resume_replay()                                                  # quitting
    engine.quit_state = None
    monkeypatch.setattr(type(engine.replay), "running", property(lambda self: True))
    engine._resume_replay()                                                  # another replay running
    monkeypatch.setattr(type(engine.replay), "running", property(lambda self: False))
    assert started == [] and checkpoint.path.exists()

    engine._resume_replay()
    engine._resume_replay()
    assert len(started) == 1 and started[0]["resume"]                        # once, as a resumed run...
    assert (started[0]["sessions"], started[0]["swing_sessions"]) == (7, 30)  # ...of the interrupted run's sessions
    assert [p for topic, p in events if topic == "replay.started"][-1]["resumed"]

    engine._replay_resumed = False                                           # a later start, with an older run's file
    checkpoint.begin({"fingerprint": "f", "last": clock.prev_trading_day(last).isoformat(), "sessions": 7,
                      "swing_sessions": 30, "jobs": 5}, resume=False)
    engine._resume_replay()
    assert len(started) == 1 and not checkpoint.path.exists()                # deleted, nothing started


# ---------------------------------------------------------------- the position size factor
def test_the_size_factor_resizes_the_plays_is_remembered_and_refuses_what_is_out_of_range(engine, port):
    _on_ibkr(engine)                                                            # sized on the IBKR account
    _connect(engine, port)
    assert engine.size_factor == 1.0 and engine.capital_state()["size_factor"] == 1.0
    p = _play()                                                                 # entry 100, stop 95
    engine.board.replace([p])
    engine._size_plays([p])
    usual = p.suggested_qty
    out = engine.set_size_factor(2)
    assert out["ok"] and out["capital"]["size_factor"] == 2.0 and "2 times the usual risk" in out["note"]
    assert p.suggested_qty > usual                                              # the board is sized again at once
    assert engine.runtime.read()["sizing"] == {"factor": 2.0}                   # remembered
    for bad in (-0.1, 5.5, "lots", None, float("nan")):
        assert not engine.set_size_factor(bad)["ok"] and engine.size_factor == 2.0
    zero = engine.set_size_factor(0)
    assert zero["ok"] and "sized at nothing" in zero["note"] and p.suggested_qty == 0
    assert any("size factor is 0" in r for r in engine.assess_play(p.id)["reasons"])


def test_the_size_factor_on_disk_is_read_back_and_a_bad_one_is_the_usual_size():
    from autotradebot.engine.runtime import load_size_factor
    assert load_size_factor({"factor": 3.5}) == 3.5
    assert load_size_factor(None) == 1.0 and load_size_factor({"factor": 9}) == 1.0
    assert load_size_factor({"factor": True}) == 1.0 and load_size_factor({"factor": "2"}) == 1.0


# ---------------------------------------------------------------- the most one position may hold
def test_the_most_one_position_may_hold_resizes_the_plays_is_remembered_and_refuses_what_is_out_of_range(
        engine, port, monkeypatch):
    risk = engine.settings.config.risk
    monkeypatch.setattr(risk, "max_position_pct_of_equity", risk.max_position_pct_of_equity)  # put back afterwards
    _on_ibkr(engine)                                                            # sized on the IBKR account
    _connect(engine, port)
    assert engine.position_pct is None
    assert engine.capital_state()["max_position_pct"] == risk.max_position_pct_of_equity    # config.yaml's, unset
    p = _play()                                                                 # entry 100, stop 95
    engine.board.replace([p])
    engine._size_plays([p])
    usual = p.suggested_qty
    out = engine.set_max_position_pct(2)
    assert out["ok"] and out["capital"]["max_position_pct"] == 2.0 and "up to 2%" in out["note"]
    assert risk.max_position_pct_of_equity == 2.0 and 0 < p.suggested_qty < usual  # the cap binds, sized again
    assert engine.runtime.read()["sizing"] == {"factor": 1.0, "max_position_pct": 2.0}   # remembered
    for bad in (0, 0.5, 101, "lots", None, float("nan"), float("inf")):
        assert not engine.set_max_position_pct(bad)["ok"] and engine.position_pct == 2.0
    assert engine.set_max_position_pct("100")["ok"] and p.suggested_qty == usual      # a cap that doesn't bind


def test_the_most_one_position_may_hold_on_disk_stands_in_for_the_config_and_absent_leaves_it(
        tmp_path, gateway, port, monkeypatch):
    import json
    from autotradebot.engine.runtime import load_position_pct
    assert load_position_pct({"max_position_pct": 25}) == 25.0 and load_position_pct({"factor": 2}) is None
    assert load_position_pct(None) is None and load_position_pct({"max_position_pct": 0}) is None
    assert load_position_pct({"max_position_pct": True}) is None
    assert load_position_pct({"max_position_pct": "9"}) is None
    risk = _new_engine(tmp_path / "a", gateway, port).settings.config.risk
    before = risk.max_position_pct_of_equity
    monkeypatch.setattr(risk, "max_position_pct_of_equity", before)
    assert _new_engine(tmp_path / "a", gateway, port).position_pct is None and risk.max_position_pct_of_equity == before
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "runtime.json").write_text(json.dumps({"sizing": {"factor": 1.5, "max_position_pct": 25}}))
    e = _new_engine(tmp_path / "b", gateway, port)
    assert e.position_pct == 25.0 and risk.max_position_pct_of_equity == 25.0 and e.size_factor == 1.5


# ---------------------------------------------------------------- the split, and changes made while it runs
def test_entries_still_working_count_in_their_kinds_share_of_the_capital(engine, port):
    _on_ibkr(engine)                                                            # sized on the IBKR account
    _connect(engine, port)
    engine.set_capital(None, mode="cash")          # the account's own value: the fake's buying power never moves
    engine.set_filters(timeframes=["INTRADAY", "SWING"])
    engine.set_capital_split(50)
    room = lambda kind: engine.sizing_account(kind).raw["capital_room"]          # noqa: E731
    before = {k: room(k) for k in ("INTRADAY", "SWING")}
    engine.executor.working_entries = lambda: [{"symbol": "AAPL", "timeframe": "SWING", "notional": 7_000.0,
                                                "play_id": "p", "strategy": "s", "qty": 70, "risk": 100.0}]
    assert room("SWING") == pytest.approx(before["SWING"] - 7_000.0)             # sent a moment ago: it has its room
    assert room("INTRADAY") == pytest.approx(before["INTRADAY"])                 # the day trades' share is untouched
    split = engine.capital_state()["split"]
    assert split["swing"]["invested"] > 0 and split["swing"]["over"] == 0 and split["day"]["invested"] == 0


def test_a_kind_over_its_share_says_so_and_takes_nothing_new(engine, port):
    _on_ibkr(engine)                                                            # sized on the IBKR account
    _connect(engine, port)
    engine.set_filters(timeframes=["INTRADAY", "SWING"])
    engine.set_capital_split(50)
    half = engine.capital_state()["split"]["swing"]["limit"]
    engine.executor.working_entries = lambda: [{"symbol": "AAPL", "timeframe": "SWING", "notional": half * 0.8,
                                                "play_id": "p", "strategy": "s", "qty": 1, "risk": 1.0}]
    out = engine.set_capital_split(90)                                           # swing's share shrinks under what it holds
    swing = out["capital"]["split"]["swing"]
    assert swing["over"] > 0 and swing["available"] == 0 and "more than that share" in out["note"]
    play = _play("MSFT")                                                         # a swing play
    engine.board.replace([play], None)
    pre = engine.assess_play(play.id)
    assert not pre["can_execute"] and any("swing trades already hold their 10% share" in r for r in pre["reasons"])


def test_pairs_are_held_to_the_swing_share_only_while_the_split_is_on(engine, port, monkeypatch):
    _connect(engine, port)
    sent = []
    monkeypatch.setattr(engine.pairs, "model", lambda pid: SimpleNamespace(first="AAPL", second="MSFT"))
    monkeypatch.setattr(engine.pairs, "enter", lambda pid, **k: sent.append(k["buying_power"]) or {"ok": True})
    monkeypatch.setattr(engine, "_quotes", lambda symbols: {s: 100.0 for s in symbols})

    engine.set_filters(timeframes=["INTRADAY"])                             # Swing box off: the split is off
    engine.set_capital_split(70)
    assert engine.effective_day_pct() == 100.0
    assert engine.enter_pair("AAPL/MSFT")["ok"] and sent[-1] > 0            # sized on the whole capital, not refused

    engine.set_filters(timeframes=["INTRADAY", "SWING"])                    # the split is on: swing gets 30%
    whole = sent[-1]
    assert engine.enter_pair("AAPL/MSFT")["ok"] and 0 < sent[-1] <= whole * 0.3 + 1
    engine.set_capital_split(100)                                           # ...and none at 100% day
    out = engine.enter_pair("AAPL/MSFT")
    assert not out["ok"] and "share of it" in out["reason"] and len(sent) == 2


def test_a_pair_follows_the_size_factor_the_open_risk_ceiling_and_practice_size(engine, port, monkeypatch):
    _connect(engine, port)
    risk, sent = engine.settings.config.risk, []
    monkeypatch.setattr(engine.pairs, "model", lambda pid: SimpleNamespace(first="AAA", second="BBB"))
    monkeypatch.setattr(engine.pairs, "enter", lambda pid, **k: sent.append(k) or {"ok": True})
    monkeypatch.setattr(engine, "_quotes", lambda symbols: {s: 100.0 for s in symbols})
    monkeypatch.setattr(engine, "open_risk_usd", lambda: at_work)
    monkeypatch.setattr(engine.autopilot, "proof_missing", lambda key: missing)
    at_work, missing = 0.0, None
    engine._refresh_account()
    equity = engine._account.equity

    def entered():
        out = engine.enter_pair("AAA/BBB")
        return (sent[-1]["risk_dollars"], sent[-1]["max_leg_value"]) if out["ok"] else out["reason"]

    usual, leg = entered()                                                       # proven, nothing at work yet
    assert usual == pytest.approx(equity * risk.max_risk_per_trade_pct / 100.0)
    assert leg == pytest.approx(equity * risk.max_position_pct_of_equity / 100.0)
    engine.set_size_factor(2)
    assert entered() == pytest.approx((2 * usual, leg))                     # the factor scales the risk, not the cap
    at_work = equity * risk.max_open_risk_pct / 100.0 - 0.5 * usual
    assert entered() == pytest.approx((0.5 * usual, leg))                        # only what the ceiling leaves
    refused = len(sent)
    at_work = equity * risk.max_open_risk_pct / 100.0
    assert "the open-risk ceiling allows" in entered()
    at_work = None
    assert "couldn't be read" in entered()
    at_work = 0.0
    engine.set_size_factor(0)
    assert "position size factor is 0" in entered() and len(sent) == refused    # no order went out for any of the three

    engine.set_size_factor(1)
    engine._risk_pct_for, missing = None, "no replay yet"                   # unproven: practice size, on both counts
    assert entered() == pytest.approx((0.25 * usual, leg * risk.practice_position_pct / 100.0))


def test_autopilot_enters_no_pair_while_the_size_factor_is_0(engine, monkeypatch):
    ap = engine.autopilot
    ap.enabled, ap.trade_types, ap.require_proven = True, ["PAIRS"], False
    engine._refresh_account()
    row = {"id": "P1", "signal": True, "live": True, "z": 2.4, "entry_z": 2.0, "side": "LONG"}
    monkeypatch.setattr(engine.pairs, "watch", lambda frame, prices: [row])
    entered = []
    monkeypatch.setattr(engine, "enter_pair", lambda pid, operator="operator": entered.append(pid) or {"ok": True})
    engine.set_size_factor(0)
    engine._autopilot_pairs({})
    assert entered == []
    engine.set_size_factor(1)
    engine._autopilot_pairs({})
    assert entered == ["P1"]


def test_every_change_made_while_it_runs_reaches_autopilot_at_once(engine, port, monkeypatch):
    _connect(engine, port)
    heard = []
    monkeypatch.setattr(engine, "_publish", lambda topic, **payload: heard.append(topic))
    refused = _play("AAPL")
    engine.board.replace([refused], None)

    def changed_by(change):
        engine.autopilot._acted.add(refused.id)
        engine.autopilot._refused.add(refused.id)
        engine.autopilot._last_reason[refused.id] = "no room"
        engine._last_plays_at = time.monotonic()
        heard.clear()
        assert change()["ok"]
        assert refused.id not in engine.autopilot._acted and not engine.autopilot._last_reason, change
        assert "plays.updated" in heard and engine._last_plays_at == float("-inf"), change   # judged again at once
        return heard

    changed_by(lambda: engine.set_capital_split(40))
    changed_by(lambda: engine.set_capital(5_000))
    changed_by(lambda: engine.set_filters(timeframes=["SWING"]))
    changed_by(lambda: engine.set_filters(timeframes=["INTRADAY", "SWING"]))
    changed_by(lambda: engine.set_autopilot(max_auto_positions=4))
    changed_by(lambda: engine.set_strategy("vwap_reclaim", enabled=False))
    # Autopilot's state goes to the dashboard with each of them
    published = []
    engine.autopilot.bus = SimpleNamespace(publish=lambda topic, **payload: published.append((topic, payload)))
    engine.set_capital_split(70)
    [(topic, state)] = [x for x in published if x[0] == "autopilot.config"]
    assert state["slots"]["day_pct"] == 70.0 and state["slots"]["SWING"]["max"] + state["slots"]["INTRADAY"]["max"] == 4
    assert engine._entry_context(refused, "autopilot")["settings"]["day_trade_pct"] == 70.0


# ---------------------------------------------------------------- practice size
def test_a_strategy_the_replay_hasnt_proven_trades_at_a_quarter_of_the_risk(engine, monkeypatch):
    cap = engine.settings.config.risk.max_risk_per_trade_pct
    strong = [1.0, 1.0, -0.5] * 20                                              # half-Kelly would take the full risk
    monkeypatch.setattr(engine.replay, "r_multiples", lambda key, *terms: strong)
    assert engine.autopilot.proof_missing("vwap_reclaim")                       # never replayed: not proven
    assert engine.strategy_risk_pct("vwap_reclaim") == 0.25 * cap
    assert engine._entry_context(_play(), "autopilot")["settings"]["proof_required"] == engine.autopilot.proof_required
    # the order card names practice size - not the record's half-Kelly, which would have taken the full risk
    engine._refresh_account()
    engine.board.replace([_play()], None)
    [p] = engine.board.plays.values()
    caps = engine.assess_play(p.id)["order_preview"]["caps"]
    assert PRACTICE_LABEL in caps and "half-Kelly from the strategy's record" not in caps

    monkeypatch.setattr(engine.autopilot, "proof_missing", lambda key: None)    # once it is proven...
    engine._risk_pct_for = None
    assert engine.strategy_risk_pct("vwap_reclaim") == cap                      # ...its record sizes it
    assert engine.strategy_risk_why("vwap_reclaim") is None


def test_an_unproven_setups_position_holds_a_share_of_the_position_cap_until_it_is_proven(engine, monkeypatch):
    from autotradebot.risk.position_sizing import PRACTICE_POSITION_LABEL

    risk = engine.settings.config.risk
    monkeypatch.setattr(risk, "max_position_pct_of_equity", 12.0)
    monkeypatch.setattr(risk, "practice_position_pct", 25.0)
    assert engine.autopilot.proof_missing("vwap_reclaim") and engine.practice_position("vwap_reclaim") == 0.25
    engine._refresh_account()
    engine.board.replace([_play("T04")], None)                                  # entry 100, stop 95
    [p] = engine.board.plays.values()
    equity = engine._account.equity
    preview = engine.assess_play(p.id)["order_preview"]
    cap = preview["sizing"]["limits"]["per_position"]
    assert (cap["pct"], cap["practice"], cap["usual_pct"]) == (3.0, True, 12.0)  # a quarter of the 12% cap
    # a quarter of the 1% risk would buy 5% of the account at this stop: the smaller cap is what sizes it
    assert preview["sizing"]["decided_by"] == "per_position" and PRACTICE_POSITION_LABEL in preview["caps"]
    assert preview["est_cost"] <= equity * 0.03 < preview["est_cost"] + 100.0
    engine._size_plays([p])                                                     # the board's own sizes say the same
    assert p.notional == preview["est_cost"]
    assert "3% of it at most in one position" in engine.practice_note()
    assert "0.25% of the account at risk a trade" in engine.autopilot.status()["practice_note"]

    monkeypatch.setattr(risk, "practice_position_pct", 100.0)                   # the setting off: the usual cap
    assert engine.practice_position("vwap_reclaim") is None
    off = engine.assess_play(p.id)["order_preview"]["sizing"]
    assert off["limits"]["per_position"]["pct"] == 12.0 and off["decided_by"] == "risk_budget"
    assert engine.practice_note() == "0.25% of the account at risk a trade"

    monkeypatch.setattr(risk, "practice_position_pct", 25.0)
    monkeypatch.setattr(engine.autopilot, "proof_missing", lambda key, record=None: None)   # once it is proven: the usual cap
    engine._risk_pct_for = None
    assert engine.practice_position("vwap_reclaim") is None
    assert "practice" not in engine.assess_play(p.id)["order_preview"]["sizing"]["limits"]["per_position"]


def test_the_practice_risk_the_strip_states_is_the_one_a_trade_is_sized_on_at_any_size_factor(engine, monkeypatch):
    risk = engine.settings.config.risk
    monkeypatch.setattr(risk, "max_position_pct_of_equity", 12.0)
    monkeypatch.setattr(risk, "practice_position_pct", 25.0)
    engine.autopilot.configure(enabled=True, require_proven=False)
    engine._refresh_account()
    engine.board.replace([_play("T04")], None)
    [p] = engine.board.plays.values()
    for factor, budget in ((1.0, 0.25), (3.0, 0.75), (0.5, 0.125)):
        assert engine.set_size_factor(factor)["ok"]
        limits = engine.assess_play(p.id)["order_preview"]["sizing"]["limits"]
        assert (limits["risk_budget"]["pct"], limits["per_position"]["pct"]) == (budget, 3.0)
        note = engine.practice_note()
        assert f"{budget:g}% of the account at risk a trade, 3% of it at most in one position" in note
        assert ("size factor" in note) == (factor != 1.0) and engine.autopilot.status()["practice_note"] == note
    assert note.startswith("at position size factor 0.5x, ")


def test_a_play_the_practice_cap_sizes_to_nothing_says_so(engine, monkeypatch):
    risk = engine.settings.config.risk
    monkeypatch.setattr(risk, "max_position_pct_of_equity", 12.0)
    monkeypatch.setattr(risk, "practice_position_pct", 25.0)
    dear = Play(symbol="T06", side=Side.LONG, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                timeframe=Timeframe.SWING, entry=4000.0, stop=3990.0, targets=[4040.0])
    engine._refresh_account()                                                   # the $100,000 simulator account
    engine.board.replace([dear], None)
    [p] = engine.board.plays.values()
    reasons = engine.assess_play(p.id)["reasons"]
    assert any("one T06 share costs more than the $3,000 a position of an unproven setup may hold" in r
               and "risk.practice_position_pct" in r for r in reasons)


def test_a_play_no_buying_power_is_left_for_says_so_whatever_other_cap_cut_it_first(engine, monkeypatch):
    risk = engine.settings.config.risk
    engine._refresh_account()                                                   # the $100,000 simulator account
    engine.board.replace([_play("T04")], None)                                  # entry 100, stop 95: risk for 50 shares
    [p] = engine.board.plays.values()
    real = engine.sizing_account
    monkeypatch.setattr(engine, "sizing_account",
                        lambda timeframe=None: dataclasses.replace(real(timeframe), buying_power=40.0))
    # each cap leaves room for some shares: 30, 40 and 30
    for position, practice, in_one_stock, cut_first in ((12.0, 25.0, 25.0, "practice size: a smaller position"),
                                                        (4.0, 100.0, 25.0, "max position % of equity"),
                                                        (12.0, 100.0, 3.0, "max exposure per stock")):
        monkeypatch.setattr(risk, "max_position_pct_of_equity", position)
        monkeypatch.setattr(risk, "practice_position_pct", practice)
        monkeypatch.setattr(risk, "max_symbol_pct_of_equity", in_one_stock)
        pre = engine.assess_play(p.id)
        assert pre["order_preview"]["qty"] == 0 and not pre["can_execute"]
        assert any(c.startswith(cut_first) for c in pre["order_preview"]["caps"])
        assert "the buying power left ($40) doesn't cover one T04 share at $100.00" in pre["reasons"]
        assert not any("may hold" in r or "allowed in one stock" in r or "rounds to zero" in r for r in pre["reasons"])


def test_nothing_is_entered_on_a_buying_power_of_0(engine, monkeypatch):
    engine.set_filters(timeframes=["SWING"])                                    # one kind of trade: no split on
    engine._refresh_account()
    read = engine._account
    spent = [0.0]

    def refresh():
        engine._account = dataclasses.replace(read, buying_power=spent[0])
        return True
    monkeypatch.setattr(engine, "_refresh_account", refresh)
    refresh()
    engine.board.replace([_play("T04")], None)
    [p] = engine.board.plays.values()
    pre = engine.assess_play(p.id)
    assert pre["order_preview"]["qty"] == 0 and engine.capital_state()["available"] == 0.0
    assert "the buying power left ($0) doesn't cover one T04 share at $100.00" in pre["reasons"]

    sent = []
    monkeypatch.setattr(engine.pairs, "model", lambda pid: SimpleNamespace(first="AAA", second="BBB"))
    monkeypatch.setattr(engine.pairs, "enter", lambda pid, **k: sent.append(k["buying_power"]) or {"ok": True})
    monkeypatch.setattr(engine, "_quotes", lambda symbols: {})
    out = engine.enter_pair("AAA/BBB")
    assert not out["ok"] and "no buying power left" in out["reason"] and not sent
    spent[0] = None                                                             # the broker reported none
    assert engine.assess_play(p.id)["order_preview"]["qty"] > 0
    assert engine.enter_pair("AAA/BBB")["ok"] and sent == [read.equity]
    assert engine.snapshot()["account"]["buying_power"] is None                 # shown as unknown, not as 0


def test_the_practice_position_share_is_held_to_its_range():
    from autotradebot.config import RiskCfg

    assert RiskCfg().practice_position_pct == 25.0
    assert RiskCfg(practice_position_pct=0).practice_position_pct == 1.0
    assert RiskCfg(practice_position_pct=400).practice_position_pct == 100.0


def test_before_the_open_on_ibkr_a_swing_play_can_be_clicked_and_autopilot_waits(engine, port, monkeypatch):
    session = {"now": clock.Session.PRE}
    monkeypatch.setattr(clock, "current_session", lambda ts=None: session["now"])
    _on_ibkr(engine)
    _connect(engine, port)
    engine.set_filters(timeframes=["INTRADAY", "SWING"])
    engine.autopilot.configure(enabled=True, trade_types=["SWING"], require_proven=False)
    p = _play("T05")
    p.extended_hours_ok, p.confidence = True, 0.9                               # what every swing setup gets
    engine.board.replace([p], None)
    pre = engine.assess_play(p.id)
    assert pre["can_execute"] and "No stop can act before 09:30" in pre["order_preview"]["note"]
    sent = []
    monkeypatch.setattr(engine, "approve_play", lambda pid, operator="operator": sent.append(pid) or {"ok": True})
    assert engine.autopilot.consider(engine.board.plays) == [] and sent == []
    session["now"] = clock.Session.REGULAR
    assert engine.assess_play(p.id)["order_preview"]["note"] == ""
    assert [a["symbol"] for a in engine.autopilot.consider(engine.board.plays)] == ["T05"] and sent == [p.id]


def test_the_max_position_note_names_the_caps_that_still_hold_it_down(engine, port, monkeypatch):
    _on_ibkr(engine)
    _connect(engine, port)
    risk = engine.settings.config.risk
    monkeypatch.setattr(risk, "max_position_pct_of_equity", risk.max_position_pct_of_equity)  # put back afterwards
    monkeypatch.setattr(risk, "max_symbol_pct_of_equity", 15.0)
    monkeypatch.setattr(risk, "practice_position_pct", 25.0)
    note = engine.set_max_position_pct(40)["note"]
    assert "up to 40% of the account's value" in note
    engine.capital[engine._venue] = 25_000.0                                    # a set amount: measured on that
    assert "up to 40% of the trading capital" in engine.set_max_position_pct(40)["note"]
    engine.capital.pop(engine._venue)
    assert "never more than the 15% allowed in one stock (risk.max_symbol_pct_of_equity in config.yaml)" in note
    assert "a setup the replay hasn't proven holds 10% at most" in note
    monkeypatch.setattr(risk, "practice_position_pct", 100.0)
    note = engine.set_max_position_pct(10)["note"]
    assert "allowed in one stock" not in note and "hasn't proven" not in note


def test_the_open_losses_are_each_records_own_at_the_brokers_mark_with_a_pairs_legs_together(engine, monkeypatch):
    from autotradebot.core.models import Account, Position

    def trade(tid, symbol, side, entry, qty, pair=None, venue="paper"):
        return {"id": tid, "symbol": symbol, "side": side, "entry_price": entry, "quantity": qty, "pair_id": pair,
                "broker": venue}

    opens = [trade("t1", "AAA", "LONG", 100.0, 10),                             # marked 97: down 30
             trade("t2", "BBB", "LONG", 50.0, 20),                              # marked 53: up 60 - offsets nothing
             trade("t3", "CCC", "SHORT", 40.0, 5),                              # marked 42: a short, down 10
             trade("t4", "DDD", "LONG", 20.0, 10, pair="p1"),                   # a pair: down 25 on one leg...
             trade("t5", "EEE", "SHORT", 30.0, 10, pair="p1"),                  # ...up 15 on the other: down 10 together
             trade("t6", "FFF", "LONG", 10.0, 100),                             # no mark at the broker: left out
             trade("t7", "AAA", "LONG", 99.0, 4, venue="ibkr-paper")]           # another account's record
    monkeypatch.setattr(engine.repo, "open_trades", lambda: opens)
    marks = {"AAA": 97.0, "BBB": 53.0, "CCC": 42.0, "DDD": 17.5, "EEE": 28.5}
    engine._account = Account(account_id="SIM", equity=100_000.0, positions=[
        Position(symbol=sym, quantity=1, avg_price=1.0, market_price=mark) for sym, mark in marks.items()])
    assert engine.open_losses_usd() == pytest.approx(50.0)                     # 30 + 10 + the pair's 10
    # the broker's mark is what counts - not the app's last-seen price, which may be a thin print before the open
    monkeypatch.setattr(engine, "_marks", lambda: {"AAA": (60.0, "2026-03-02T08:00:00-05:00")})
    assert engine.open_losses_usd() == pytest.approx(50.0)
    # half a pair is no reading of the pair: with one leg's mark missing the pair is left out whole
    engine._account.positions = [p for p in engine._account.positions if p.symbol != "EEE"]
    assert engine.open_losses_usd() == pytest.approx(40.0)

    def locked():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(engine.repo, "open_trades", locked)
    assert engine.open_losses_usd() is None


def _carried(engine, monkeypatch, rows, marks, closes, bars=None):
    """Open records ``rows`` - (symbol, side, entry price, shares, when it was entered, its pair) - at the broker's
    ``marks``, with the daily candles in ``closes`` ({symbol: {session: close}}) and the 5-minute ones in ``bars``."""
    import pandas as pd

    def candles(by_day):
        index = pd.DatetimeIndex([pd.Timestamp(day).tz_localize(clock.NY) for day in by_day])
        return pd.DataFrame({k: [float(c) for c in by_day.values()] for k in ("open", "high", "low", "close")}
                            | {"volume": 1e6}, index=index)

    monkeypatch.setattr(engine.repo, "open_trades", lambda: [
        {"id": f"t{i}", "symbol": sym, "side": side, "entry_price": entry, "quantity": qty, "pair_id": pair,
         "broker": "paper", "entry_time": at.astimezone(dt.timezone.utc).replace(tzinfo=None).isoformat()}
        for i, (sym, side, entry, qty, at, pair) in enumerate(rows)])
    monkeypatch.setattr(engine.md, "daily_frame", lambda sym: candles(closes[sym]) if sym in closes else None)
    monkeypatch.setattr(engine.md, "cached_intraday", lambda sym: (bars or {}).get(sym))
    engine._account = Account(account_id="SIM", equity=100_000.0, positions=[
        Position(symbol=sym, quantity=1, avg_price=1.0, market_price=mark) for sym, mark in marks.items()])


def _at(day, hour, minute=0):
    return dt.datetime.combine(day, dt.time(hour, minute), tzinfo=clock.NY)


def test_a_loss_carried_over_from_earlier_sessions_does_not_stop_every_day_it_is_held(engine, monkeypatch):
    monkeypatch.setattr(clock, "is_market_open", lambda ts=None: True)
    ap, day = engine.autopilot, clock.session_date()
    ap.configure(enabled=True, max_daily_loss_pct=2.0)
    entered = _at(clock.last_n_sessions(day, 6)[0], 11)
    for _ in range(3):                                     # bought at 100 days ago, and flat at 79 ever since
        _carried(engine, monkeypatch, [("AAA", "LONG", 100.0, 100, entered, None)], {"AAA": 79.0},
                 {"AAA": {clock.prev_trading_day(day): 79.0}})
        assert engine.open_losses_usd() == 0.0 and ap.daily_loss_reason(100_000.0) is None
        assert engine.open_losses_note == ""
        engine._account.positions[0].market_price = 60.0  # 19 a share since the close: 1,900
        assert ap.daily_loss_reason(100_000.0) is None
        engine._account.positions[0].market_price = 58.5  # 2,050 within the day: past 2% of 100,000
        reason = ap.daily_loss_reason(100_000.0)
        assert "the open positions are down 2,050 today - together past the daily limit" in reason
        day = clock.next_trading_day(day)
        monkeypatch.setattr(clock, "session_date", lambda ts=None, d=day: d)


def test_a_position_is_measured_from_the_later_of_the_last_close_and_its_entry(engine, monkeypatch):
    day = clock.session_date()
    before = clock.prev_trading_day(day)
    closes = {s: {before: 50.0} for s in ("AAA", "BBB", "CCC", "DDD", "EEE")}
    _carried(engine, monkeypatch, [
        ("AAA", "LONG", 30.0, 10, _at(before, 11), None),                       # 20 ahead, but down 2 a share today
        ("BBB", "SHORT", 60.0, 10, _at(before, 11), None),                      # a short, ahead, and down 1 today
        ("CCC", "LONG", 52.0, 10, _at(day, 9, 45), None),                       # bought today: down 4 since its entry
        ("DDD", "LONG", 47.0, 10, _at(before, 17), None),                       # bought after the last close: up 1
        ("EEE", "LONG", 90.0, 10, _at(before, 11), None),                       # far behind, and up 3 today
    ], {"AAA": 48.0, "BBB": 51.0, "CCC": 48.0, "DDD": 48.0, "EEE": 53.0}, closes)
    assert engine.open_losses_usd() == pytest.approx(20.0 + 10.0 + 40.0)
    assert engine.open_losses_note == ""


def test_a_carried_position_whose_previous_close_is_not_known_counts_from_its_entry_and_says_so(
        engine, monkeypatch, caplog):
    import pandas as pd

    monkeypatch.setattr(clock, "is_market_open", lambda ts=None: True)
    ap, day = engine.autopilot, clock.session_date()
    ap.configure(enabled=True, max_daily_loss_pct=2.0)
    ap.OPEN_LOSS_NOTE_S = 0.0                                                     # logged at the first reading
    before = clock.prev_trading_day(day)
    older, entered = clock.prev_trading_day(before), _at(clock.last_n_sessions(day, 6)[0], 11)
    row = ("AAA", "LONG", 100.0, 100, entered, None)
    _carried(engine, monkeypatch, [row], {"AAA": 79.0}, {"AAA": {older: 80.0}})   # the store misses the last session
    assert engine.open_losses_usd() == pytest.approx(2_100.0)                     # not 100 from the older close
    with caplog.at_level("WARNING"):
        reason = ap.daily_loss_reason(100_000.0)
        ap.daily_loss_reason(100_000.0)
    assert "the open positions are down 2,100 - together" in reason               # not "today": it may not all be
    assert "AAA was carried over from an earlier session and its previous close isn't known" in reason
    assert ap.status()["open_losses_note"] == engine.open_losses_note != ""
    assert sum("previous close isn't known" in r.message for r in caplog.records) == 1     # said once, not every pass

    # the last session's close is in the 5-minute candles: known
    bars = pd.DataFrame({k: [79.5, 78.0] for k in ("open", "high", "low", "close")} | {"volume": 1e4},
                        index=pd.DatetimeIndex([_at(before, 15, 55), _at(day, 9, 30)]))
    _carried(engine, monkeypatch, [row], {"AAA": 79.0}, {"AAA": {older: 80.0}}, bars={"AAA": bars})
    assert engine.open_losses_usd() == pytest.approx(50.0) and engine.open_losses_note == ""

    # one leg of a pair without a close: both legs from their entries - half a pair's day is no reading of the pair
    legs = [("PXA", "LONG", 20.0, 100, entered, "p1"), ("PXB", "SHORT", 30.0, 100, entered, "p1")]
    _carried(engine, monkeypatch, legs, {"PXA": 17.0, "PXB": 29.0}, {"PXA": {before: 17.5}})
    assert engine.open_losses_usd() == pytest.approx(200.0) and "PXB" in engine.open_losses_note
    assert "PXA" not in engine.open_losses_note
    _carried(engine, monkeypatch, legs, {"PXA": 17.0, "PXB": 29.0}, {"PXA": {before: 17.5}, "PXB": {before: 29.2}})
    assert engine.open_losses_usd() == pytest.approx(30.0)                        # down 50 on one leg, up 20


def test_a_position_the_account_shows_no_price_for_is_named_not_left_out_in_silence(engine, monkeypatch):
    day = clock.session_date()
    rows = [("AAA", "LONG", 10.0, 100, _at(day, 9, 45), None), ("BBB", "LONG", 10.0, 100, _at(day, 9, 45), None)]
    _carried(engine, monkeypatch, rows, {"AAA": 9.0}, {})
    assert engine.open_losses_usd() == pytest.approx(100.0)
    assert engine.open_losses_note == "the account shows no price for BBB, so what it is losing isn't counted"


def test_a_price_missing_for_a_moment_isnt_logged_as_a_loss_not_counted(engine, monkeypatch, caplog):
    """The account has sold the shares a second or two before their record closes: nothing goes uncounted then."""
    from autotradebot.execution import autopilot as autopilot_module

    ap, now = engine.autopilot, [1000.0]
    monkeypatch.setattr(autopilot_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(clock, "is_market_open", lambda *a: True)
    _carried(engine, monkeypatch, [("AAA", "LONG", 10.0, 100, _at(clock.session_date(), 9, 45), None)], {}, {})

    def logged():
        ap._open_losses(fresh=True)
        return sum("shows no price for AAA" in r.message for r in caplog.records)

    with caplog.at_level("WARNING"):
        assert logged() == 0 and "AAA" in ap._open_loss_note                      # the strip shows it at once
        now[0] += ap.OPEN_LOSS_NOTE_S
        assert logged() == 1
        now[0] += ap.OPEN_LOSS_NOTE_S
        assert logged() == 1                                                      # said once


def test_a_carried_loss_counts_once_in_the_several_session_stop_whole_when_it_closes(engine):
    from autotradebot.persistence.db import session_scope
    from autotradebot.persistence.models_orm import Trade

    ap = engine.autopilot
    ap.rolling_loss_pct, ap.rolling_loss_sessions, ap.ROLLING_CACHE_S = 1.5, 5, 0.0
    tid = _open(engine, "T07", qty=100)                                          # at 100
    with session_scope() as s:
        s.get(Trade, tid).entry_time = dt.datetime.utcnow() - dt.timedelta(days=12)
    engine._account = Account(account_id="SIM", equity=100_000.0,
                              positions=[Position(symbol="T07", quantity=100, avg_price=100.0, market_price=80.0)])
    assert engine.open_losses_usd() > 0 and ap.rolling_loss_reason(100_000.0) is None    # open: the daily stop's
    engine.repo.close_trade(tid, exit_price=80.0, exit_reason="stop")
    with session_scope() as s:                                                   # (whatever day this test runs on)
        s.get(Trade, tid).exit_time = _at(clock.session_date(), 10).astimezone(dt.timezone.utc).replace(tzinfo=None)
    assert engine.open_losses_usd() == 0.0
    assert "have lost 2,000 - past the limit" in ap.rolling_loss_reason(100_000.0)


def test_autopilots_limits_are_range_checked_through_the_engine_and_the_api(engine, monkeypatch):
    from fastapi.testclient import TestClient

    from autotradebot.server import security
    from autotradebot.server.app import create_app

    monkeypatch.setattr(security, "ALLOWED_CLIENTS", security.ALLOWED_CLIENTS | {"testclient"})
    monkeypatch.setattr(security, "ALLOWED_HOSTS", security.ALLOWED_HOSTS | {"testserver"})
    app = create_app(lambda settings: None)
    app.state.engine = engine
    client = TestClient(app, headers={"X-ATB-Request": "1"})
    ceilings = engine.settings.config.autopilot.ceilings
    out = client.post("/api/autopilot", json={"max_auto_positions": 4000, "max_auto_trades_per_day": -3,
                                              "max_daily_loss_pct": 0}).json()
    st = out["autopilot"]
    most = max(ceilings.max_auto_positions, engine.settings.config.autopilot.max_auto_positions)
    assert out["ok"] and st["max_auto_positions"] == most and st["max_auto_trades_per_day"] == 0
    assert st["max_daily_loss_pct"] > 0                                         # not switched off from the dashboard
    assert "open positions of 4000 is outside" in out["note"] and "can't be switched off" in out["note"]
    saved = engine.runtime.read()["autopilot"]                                  # what is saved is what is in force
    assert saved["max_auto_positions"] == most and saved["max_daily_loss_pct"] == st["max_daily_loss_pct"]

    # limits brought down at the start stay on the dashboard, and aren't repeated as the answer to every other save
    engine.autopilot.load_runtime({"max_auto_positions": 4000})
    out = client.post("/api/autopilot", json={"enabled": False}).json()
    assert "4000" not in out["note"] and any("4000" in n for n in out["autopilot"]["limit_notes"])

    answer = client.post("/api/autopilot", content=b'{"min_reward_risk": 1e999, "min_confidence": NaN}',
                         headers={"Content-Type": "application/json"})          # only a script can send these
    assert answer.status_code == 200 and "minimum reward:risk (inf) isn't a number" in answer.json()["note"]
    saved = engine.runtime.read()["autopilot"]
    assert saved["min_reward_risk"] == engine.autopilot.min_reward_risk == st["min_reward_risk"]
    assert saved["min_confidence"] == st["min_confidence"] and client.get("/api/state").status_code == 200

    answer = client.post("/api/autopilot", json={"enabled": True, "trade_types": []})      # no kind left to take
    assert answer.status_code == 400 and "at least one kind of trade" in answer.json()["reason"]
    assert not engine.autopilot.enabled and engine.autopilot.trade_types

    out = client.post("/api/autopilot/rearm").json()                            # nothing stopped: nothing to re-arm
    assert not out["ok"] and "nothing to re-arm" in out["reason"]
    engine.autopilot.enabled = True
    engine.autopilot._rolling_stop_day = engine.autopilot._day = clock.session_date().isoformat()
    engine.autopilot._rolling_stop_reason = "the trades closed over the last 5 sessions have lost 1,600"
    assert engine.snapshot()["autopilot"]["headline"]["state"] == "rolling-stop"
    out = client.post("/api/autopilot/rearm").json()
    assert out["ok"] and "next session" in out["note"] and not out["autopilot"]["rolling_stop"]
    assert out["autopilot"]["rearm_wait"] and engine.runtime.read()["autopilot"]["rolling_from"] > clock.session_date().isoformat()


def test_a_loss_stop_holds_autopilots_pair_entries_back_too(engine, monkeypatch):
    ap = engine.autopilot
    ap.enabled, ap.trade_types, ap.require_proven = True, ["INTRADAY", "PAIRS"], False
    engine._refresh_account()
    row = {"id": "P1", "signal": True, "live": True, "z": 2.4, "entry_z": 2.0, "side": "LONG"}
    monkeypatch.setattr(engine.pairs, "watch", lambda frame, prices: [row])
    entered = []
    monkeypatch.setattr(engine, "enter_pair", lambda pid, operator="operator": entered.append(pid) or {"ok": True})
    engine._autopilot_pairs({})
    assert entered == ["P1"]                                                    # nothing stops it: the pair is entered
    assert engine.pairs_state(prices={})["autopilot"] == {"on": True, "proof": None}    # and the Pairs tab says so
    ap.require_proven = True
    assert "proven" in engine.pairs_state(prices={})["autopilot"]["proof"]
    ap.require_proven = False
    ap._roll_day()
    ap._loss_stop_day, ap._loss_stop_reason = ap._day, "today's closed trades have lost 2,500"
    engine._autopilot_pairs({})
    assert entered == ["P1"]                                                    # stopped for the day: no pair entry
    ap._loss_stop_day = ""
    ap._rolling_stop_day = ap._day                                              # stopped until re-armed: none either
    engine._autopilot_pairs({})
    assert entered == ["P1"]
    assert ap.rearm()["ok"]                                                     # re-armed today: from the next session
    engine._autopilot_pairs({})
    assert entered == ["P1"]


def _made(engine, venue, price, day_trade=False):
    """A trade of 100 shares entered at 100 on ``venue`` today and closed at ``price``."""
    from autotradebot.persistence.db import session_scope
    from autotradebot.persistence.models_orm import Trade

    tid = _open(engine, "AAA", venue=venue, qty=100)
    if day_trade:
        with session_scope() as s:
            s.get(Trade, tid).timeframe = "INTRADAY"
    engine.repo.close_trade(tid, price)


def _later_pass(engine):
    """Autopilot's pass over a minute after the last one, when the closed trades are due to be read again."""
    ap = engine.autopilot
    ap.enabled = True
    ap._realized, ap._rolling = (float("-inf"), ap._realized[1]), (float("-inf"), ap._rolling[1])
    engine._refresh_account()
    ap.consider({})
    return ap


def test_after_a_switch_the_loss_stops_are_judged_on_the_new_accounts_own_trades(engine, port):
    _connect(engine, port)                                         # the IBKR paper account holds 50,000
    _made(engine, "paper", 85.5)                                   # 1,450 lost of the simulator's 100,000: under 1.5%
    ap = _later_pass(engine)
    assert not ap.rolling_stopped and ap.status()["realized_today"] == -1_450.0
    _on_ibkr(engine)                                               # ...but over it of this account, which lost none
    ap.consider({})
    assert not ap.rolling_stopped and not ap.stopped_for_the_day and ap.status()["realized_today"] == 0.0


def test_a_loss_the_new_account_made_today_stops_autopilot_right_after_the_switch(engine, port):
    _connect(engine, port)
    _made(engine, "ibkr-paper", 60.0)                              # 4,000 of 50,000, past both limits
    ap = _later_pass(engine)
    assert not ap.rolling_stopped                                  # orders go to the simulator, which lost nothing
    _on_ibkr(engine)
    ap.consider({})
    assert ap.rolling_stopped and "have lost 4,000" in ap._rolling_stop_reason


def test_the_give_back_rule_measures_each_account_against_its_own_best_of_the_day(engine, port):
    _connect(engine, port)
    _made(engine, "paper", 130.0, day_trade=True)                  # 3,000 made on the simulator
    ap = _later_pass(engine)
    assert ap.status()["peak_realized"] == 3_000.0
    _on_ibkr(engine)
    ap.consider({})
    assert not ap.stopped_for_the_day and ap.status()["peak_realized"] == 0.0      # none of it was made, or lost, here
    assert engine.runtime.read()["autopilot"]["day_peaks"] == {"paper": 3_000.0}   # saved as the simulator's alone
    assert engine.set_paper_platform("simulator")["ok"]
    _made(engine, "paper", 80.0, day_trade=True)                   # 2,000 of it given back
    _later_pass(engine)
    assert ap.stopped_for_the_day and "fallen from 3,000 to 1,000" in ap._loss_stop_reason


def test_a_first_refusal_reaches_the_play_log_through_the_real_repository(engine):
    engine.autopilot.configure(enabled=True, require_proven=True)               # nothing is proven: every play is refused
    p = _play("T05")
    engine.board.replace([p], None)
    [held] = engine.board.plays.values()
    engine.repo.record_play(held)                                               # a scan has logged it
    engine._refresh_account()
    assert engine.autopilot.consider(engine.board.plays) == []
    note = engine.repo.get_play(held.id)["evidence"]["autopilot_first_refusal"]
    assert note["gate"] in ("unproven", "trade_type_off") and note["session"] == clock.session_date().isoformat()
    assert note["reason"] and engine.repo.get_play(held.id)["status"] == "PROPOSED"


def test_a_trade_keeps_the_setups_skipped_as_losers_when_it_was_taken(engine, monkeypatch):
    engine.autopilot.configure(require_proven=False)
    losing = {"trades": 40, "expectancy_r": -0.10, "out_of_sample": {"trades": 12, "expectancy_r": -0.08}}
    monkeypatch.setattr(engine.replay, "records", lambda *terms: {"vwap_reclaim": losing})
    settings = engine._entry_context(_play(), "autopilot")["settings"]
    assert "vwap_reclaim" in settings["replay_losers"] and settings["skip_replay_losers"] == "day"


def test_with_proof_asked_for_a_trade_keeps_no_setups_skipped_as_losers(engine, monkeypatch):
    engine.autopilot.configure(require_proven=True)                          # the proof gate governs, not the loser skip
    losing = {"trades": 40, "expectancy_r": -0.10, "out_of_sample": {"trades": 12, "expectancy_r": -0.08}}
    monkeypatch.setattr(engine.replay, "records", lambda *terms: {"vwap_reclaim": losing})
    settings = engine._entry_context(_play(), "autopilot")["settings"]
    assert settings["replay_losers"] == [] and settings["require_proven"] is True


# ---------------------------------------------------------------- a restart
def _started_again(tmp_path, gateway, port, before=None):
    again = _new_engine(tmp_path, gateway, port)
    again._bind()
    if before:
        before(again)
    again._restore_day()
    return again


def test_a_restart_picks_the_day_up_where_it_left_off(engine, tmp_path, gateway, port):
    offered, dismissed = _play("AAPL"), _play("MSFT")
    engine.board.replace([offered, dismissed], None)
    engine.board.replace([_play("AAPL"), _play("MSFT")], None)                 # both confirmed by a second scan
    assert engine.reject_play(dismissed.id)["ok"]                              # a decision is saved at once
    assert engine._day_file.read()["plays"]
    today = clock.now_ny().date()
    engine._gappers_session, engine.scanner.premarket = today, {"AAPL": {"high": 101.0, "low": 99.0}}
    engine._last_wide_done = clock.now_ny() - dt.timedelta(minutes=10)
    engine._last_scans["wide"] = {"kind": "wide", "started_at": clock.now_ny().isoformat(), "n_plays": 2}
    engine.stop()                                                              # and the rest when the app stops

    again = _started_again(tmp_path, gateway, port)
    try:
        back = again.board.plays
        assert set(back) == {offered.id, dismissed.id} and back[offered.id].confirmations == 2
        assert back[dismissed.id].status.value == "REJECTED"
        again.board.replace([_play("AAPL"), _play("MSFT")], {"AAPL", "MSFT"})
        assert [p.id for p in again.board.plays.values() if p.symbol == "MSFT"] == [dismissed.id]   # not offered again
        assert again.board.plays[offered.id].confirmations == 3

        assert again._gappers_session == today and again.scanner.premarket["AAPL"]["high"] == 101.0
        assert again.scan_status()["last_wide"]["n_plays"] == 2
        since_wide = time.monotonic() - again._last_wide_at                    # a spacing after the last one,
        assert 595 <= since_wide <= 660                                        # not after this start
    finally:
        again.stop()


def test_a_saved_day_from_another_session_or_one_that_cant_be_read_is_ignored(engine, tmp_path, gateway, port):
    engine._day_file.write({"session": "2020-01-02", "plays": [_play("AAPL")], "settled": [],
                            "last_wide_done": "2020-01-02T10:00:00-05:00", "last_scans": {"wide": {"kind": "wide"}}})
    again = _started_again(tmp_path, gateway, port)
    started = again._last_wide_at
    assert not again.board.plays and again._last_scans == {} and again._last_wide_at == started
    again.stop()

    engine._day_file.path.write_bytes(b"not a saved day")
    again = _started_again(tmp_path, gateway, port)
    assert not again.board.plays
    again.stop()


def test_plays_the_filters_stopped_allowing_while_the_app_was_off_stay_off(engine, tmp_path, gateway, port):
    engine.board.replace([_play("AAPL", Side.LONG), _play("MSFT", Side.SHORT)], None)
    engine.stop()

    def longs_only(e):
        e.filters = e.scanner.filters = TradeFilters.build(["LONG"], None, None)

    again = _started_again(tmp_path, gateway, port, before=longs_only)
    assert [p.symbol for p in again.board.plays.values()] == ["AAPL"]
    again.stop()


# ---------------------------------------------------------------- quitting
def test_paper_quit_closes_everything_resets_and_shuts_down(engine):
    _open(engine, "AAPL")
    _open(engine, "MSFT")
    closed = _closes_fill(engine)
    done = threading.Event()
    engine.on_shutdown = done.set

    r = engine.begin_quit(close_all=True)
    assert r["ok"] and sorted(closed) == ["AAPL", "MSFT"]
    assert engine.quit_state is None and engine.repo.open_trades() == []
    assert engine._account.cash == pytest.approx(engine.settings.config.account.paper_start_cash)
    assert "quit" not in engine.runtime.read()
    assert done.wait(3)


def test_once_a_quit_is_done_nothing_is_entered_while_the_app_is_still_ending(engine, monkeypatch):
    """The process takes a moment to end, and the quit has just freed Autopilot's slots."""
    _open(engine, "T08")
    _closes_fill(engine)
    waiting = _play("T09")
    engine.board.replace([waiting], ["T09"])
    sent, looked = [], []
    monkeypatch.setattr(engine.executor, "submit", lambda *a, **k: sent.append(a), raising=False)
    monkeypatch.setattr(engine.autopilot, "consider", lambda plays: looked.append(plays))
    monkeypatch.setattr(engine.scanner, "run_cycle",
                        lambda *a, **k: ScanResult(kind="cycle", symbols=["T09"], plays=[waiting]))
    engine._run_scan("cycle")
    assert len(looked) == 1                                                # the scan does reach Autopilot
    engine.on_shutdown = lambda: None
    assert engine.begin_quit(close_all=True)["ok"] and engine.quit_state is None
    refused = engine.approve_play(waiting.id, operator="autopilot")
    assert not refused["ok"] and "shut down" in refused["reason"]
    assert "shut down" in engine.enter_pair("AAA/BBB")["reason"]
    engine._run_scan("cycle")                                              # one that was already on its way
    assert len(looked) == 1 and sent == []


def test_a_quit_can_keep_the_swing_positions_that_have_a_stop_at_the_broker(engine):
    engine._venue = "ibkr-paper"
    kept, closed_one = _open(engine, "AAPL", venue="ibkr-paper"), _open(engine, "MSFT", venue="ibkr-paper")
    engine.executor.native_stops_on = lambda: True
    engine.executor.protective_stops = lambda: [{"trade_id": kept, "symbol": "AAPL"}]      # MSFT has no stop resting
    closed = _closes_fill(engine)
    done = threading.Event()
    engine.on_shutdown = done.set

    preview = engine.quit_preview()
    assert [b["id"] for b in preview["keepable"]] == [kept] and preview["left"] == 2
    r = engine.begin_quit(close_all=True, keep=True)
    assert r["ok"] and closed == ["MSFT"]                                  # only the unprotected one is closed
    assert [t["id"] for t in engine.repo.open_trades()] == [kept] and engine.quit_state is None
    assert done.wait(3)
    assert closed_one not in [t["id"] for t in engine.repo.open_trades()]


def test_right_after_a_start_the_stops_an_earlier_run_left_at_the_broker_let_a_quit_keep_the_positions(engine):
    engine._venue = "ibkr-paper"
    whole, short_of_shares, untagged = (_open(engine, s, venue="ibkr-paper", qty=100) for s in ("AAA", "BBB", "CCC"))
    engine.executor.native_stops_on = lambda: True
    engine.executor.protective_stops = lambda: []                          # the first pass hasn't taken them over yet

    def resting(tid, qty, filled=0.0, tag=None):
        return OrderResult(order_id=f"o-{tid}", status="SUBMITTED", symbol="", submitted_qty=qty, filled_qty=filled,
                           side=Side.SHORT, tag=tag if tag is not None else f"stop:{tid}", order_type="STOP")

    working = [resting(whole, 100), resting(short_of_shares, 100, filled=40), resting(untagged, 100, tag="")]
    engine.executor.broker.list_orders = lambda status=None: working
    assert [b["id"] for b in engine.quit_preview()["keepable"]] == [whole]  # all its shares, under its own tag

    def unreadable(status=None):
        raise RuntimeError("no answer")

    engine.executor.broker.list_orders = unreadable                        # nothing known: nothing kept on its word
    assert engine.quit_preview()["keepable"] == []
    engine.executor.protective_stops = lambda: [{"trade_id": short_of_shares, "symbol": "BBB"}]
    assert [b["id"] for b in engine.quit_preview()["keepable"]] == [short_of_shares]   # followed ones still count


def test_without_stops_at_the_broker_nothing_can_be_kept(engine):
    _open(engine, "AAPL")
    closed = _closes_fill(engine)
    assert engine.quit_preview()["keepable"] == []                          # the simulator rests no stops
    engine.begin_quit(close_all=True, keep=True)
    assert closed == ["AAPL"] and engine.repo.open_trades() == []


def test_after_hours_a_quit_keeps_the_positions_or_is_refused_and_a_stuck_quit_can_be_stopped(engine):
    engine._venue = "ibkr-paper"
    a, b = _open(engine, "AAPL", venue="ibkr-paper"), _open(engine, "MSFT", venue="ibkr-paper")
    closed = _closes_fill(engine)
    engine.executor._exchange_closed = lambda: "The market is closed, so an exit can't fill now."
    refused = engine.begin_quit(close_all=True)
    assert not refused["ok"] and refused["market_closed"] and "Keep them open" in refused["reason"]
    assert engine.quit_state is None and closed == []                       # nothing locked, nothing sent
    done = threading.Event()
    engine.on_shutdown = done.set
    assert engine.begin_quit(close_all=True, keep=True)["ok"] and done.wait(3)
    assert closed == [] and {t["id"] for t in engine.repo.open_trades()} == {a, b}   # every position kept

    engine.executor._exchange_closed = lambda: None
    engine.executor.close_trade = lambda tid, reason="manual": {"ok": False, "reason": "rejected"}   # a quit that can't finish
    engine.on_shutdown = None
    assert engine.begin_quit(close_all=True)["ok"] and engine.quit_state
    out = engine.cancel_quit()
    assert out["ok"] and engine.quit_state is None and "quit" not in engine.runtime.read()
    assert not engine.cancel_quit()["ok"]


def test_while_quitting_nothing_but_exits_can_change(engine):
    tid = _open(engine, "AAPL")
    engine.executor.close_trade = lambda tid, reason="manual": {"ok": True, "status": "WORKING", "order_id": "o1"}
    key = engine.strategy_state()[0]["key"]

    assert engine.begin_quit()["ok"] and engine.quit_state
    assert engine.snapshot()["quit"]["left"] == 1
    for refused in (engine.set_mode("live"), engine.set_filters(sides=["LONG"]), engine.request_scan(),
                    engine.reset_paper(), engine.set_strategy(key, enabled=False),
                    engine.set_autopilot(enabled=True), engine.set_paper_platform("simulator"),
                    engine.approve_play("any"), engine.set_scan_settings(cycle_minutes=4),
                    engine.set_capital(1_000)):
        assert not refused["ok"] and refused["reason"].startswith("Quitting")
    assert engine.close_position(tid)["ok"]                                 # exits still go through
    assert engine.runtime.read()["quit"]["mode"] == "paper"                 # survives a restart
    assert engine._due_scan() is None


def test_a_paper_quit_never_gets_stuck_on_a_close_that_wont_fill(engine):
    tid = _open(engine, "AAPL")
    engine.executor.close_trade = lambda tid, reason="manual": {"ok": False, "reason": "no quote"}
    done = threading.Event()
    engine.on_shutdown = done.set

    engine.begin_quit()
    for _ in range(2):                                                      # two retry rounds
        assert engine.quit_state is not None
        engine._quit_retry_at = 0.0
        engine._check_quit_progress()
    # the simulator reset wipes the position, and with it the record
    assert engine.quit_state is None and engine.repo.get_trade(tid) is None
    assert done.wait(3)


def test_a_quit_sends_one_round_of_closes_while_the_sync_loop_checks_on_it(engine):
    tid = _open(engine, "AAPL")
    sent = []

    def close(trade_id, reason="manual"):
        sent.append(trade_id)
        if len(sent) == 1:
            engine._check_quit_progress()                                    # the sync loop's pass, meanwhile
        return {"ok": True, "status": "WORKING", "order_id": f"o{len(sent)}"}

    engine.executor.close_trade = close
    assert engine.begin_quit()["ok"] and engine.quit_state
    assert sent == [tid]                                                    # no second round beside the first


def test_a_quit_check_while_the_working_entries_are_cancelled_sends_no_round_of_its_own(engine):
    tid = _open(engine, "BBB")
    sent, working = [], set()

    def close(trade_id, reason="manual"):
        sent.append(trade_id)
        if trade_id in working:                                             # what the executor says of a second one
            return {"ok": False, "reason": "An exit order for this BBB position is already working."}
        working.add(trade_id)
        return {"ok": True, "status": "WORKING", "order_id": f"o{len(sent)}"}

    def cancel_pending_entries():                   # waiting on the executor's lock behind the loop's sync pass...
        engine._check_quit_progress()               # ...whose quit check runs meanwhile
        return 0

    engine.executor.close_trade = close
    engine.executor.cancel_pending_entries = cancel_pending_entries
    out = engine.begin_quit()
    assert sent == [tid] and engine._quit_rounds == 1                       # one round, the quit's own
    assert out["note"].startswith("Exit sent for 1 position")


def test_a_quit_waits_for_the_record_of_an_entry_whose_fill_waits_to_be_saved_and_closes_it(engine):
    from autotradebot.execution.executor import _Pending

    engine._venue = "ibkr-paper"
    play = _play("AAA")
    engine.executor._pending["9"] = _Pending("9", play, "entry", qty=10)    # filled at the broker...
    engine.executor._unbooked[f"entry:{play.id}"] = 2                       # ...and the database refuses to book it
    closed = _closes_fill(engine)
    done = threading.Event()
    engine.on_shutdown = done.set

    out = engine.begin_quit()
    assert out["ok"] and "AAA entry fill couldn't be saved yet" in out["note"]
    # its shares are held: the quit neither cancels it nor shuts down without them
    assert "9" in engine.executor._pending and engine.quit_state is not None
    status = engine.snapshot()["quit"]
    assert (status["left"], status["symbols"]) == (1, ["AAA"]) and "couldn't be saved" in status["waiting"]
    engine._quit_retry_at = 0.0
    engine._check_quit_progress()
    assert engine.quit_state is not None and not done.is_set() and closed == []

    del engine.executor._pending["9"], engine.executor._unbooked[f"entry:{play.id}"]   # the booking takes...
    _open(engine, "AAA", venue="ibkr-paper", qty=10)
    engine._quit_retry_at = 0.0
    engine._check_quit_progress()
    assert closed == ["AAA"] and engine.quit_state is None and done.wait(3)   # ...and the quit closes it


class _EntryAccount(_StopBroker):
    """An IBKR account an entry works at: it keeps taking cancels, and a test says how the entry ends (_ends). It rests
    no stops, so an exit has nothing to stand down first."""

    is_connected, supports_native_stop = True, False

    def __init__(self, positions=None, working=None, fills=()):
        super().__init__(positions, working)
        self.fills = list(fills)

    def get_fills(self, symbol=None, timeout=15.0):
        return [f for f in self.fills if symbol in (None, f.symbol)]


def test_a_quit_that_keeps_a_swing_whose_stop_is_being_cancelled_asks_to_try_again(engine):
    """Quit, Stop quitting, then Quit again: the first one's cancel may land once the app is off."""
    engine._venue = "ibkr-paper"
    kept = _open(engine, "AAPL", venue="ibkr-paper")
    engine.executor.native_stops_on = lambda: True
    engine.executor.protective_stops = lambda: [{"trade_id": kept, "symbol": "AAPL"}]
    asked = {kept}
    engine.executor._cancel_asked = lambda tid: tid in asked
    closed = _closes_fill(engine)
    assert engine.quit_preview()["keepable"] == []
    r = engine.begin_quit(close_all=True, keep=True)
    assert not r["ok"] and "AAPL" in r["reason"] and "try again" in r["reason"]
    assert engine.quit_state is None and closed == []
    asked.clear()                                                           # it is placed again, and rests
    assert engine.begin_quit(close_all=True, keep=True)["ok"] and closed == []


def _entry_working(engine, monkeypatch, broker=None):
    """An entry for 10 AAA sent to the IBKR paper account and working there, its shutdown watched. Returns the
    account, the event the shutdown sets, and what the dashboard hears."""
    broker = broker or _EntryAccount()
    engine._broker, engine._venue = broker, "ibkr-paper"
    engine.executor.rebind(broker, venue="ibkr-paper")
    engine.executor._exchange_closed = lambda: None                         # the regular session, whenever this runs
    engine.executor.STAND_DOWN_S = engine.executor.STAND_DOWN_POLL_S = 0.0
    play = _play("AAA")
    play.suggested_qty = 10
    engine.repo.record_play(play)
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.0, "order_session": "REGULAR"}
    engine.executor.execute_play(play, Account(account_id="DU"), plan=plan)
    assert [w["symbol"] for w in engine.working_entries()] == ["AAA"]
    done, heard = threading.Event(), []
    engine.on_shutdown = done.set
    monkeypatch.setattr(engine, "_publish", lambda topic, **p: heard.append((topic, p)))
    return broker, done, heard


def _ends(broker, status, filled, order_id="1"):
    """What the account says of the entry from now on, with ``filled`` of its shares bought."""
    broker.reports[order_id] = OrderResult(order_id=order_id, status=status, symbol="AAA", submitted_qty=10,
                                           filled_qty=filled, avg_fill_price=100.02 if filled else 0.0)
    if filled:
        broker.positions["AAA"] = filled


def _sync_pass(engine):
    engine._sync_orders()
    engine._check_quit_progress()


def test_a_quit_books_the_part_an_entry_bought_before_its_cancel_and_closes_it_before_shutting_down(engine,
                                                                                                    monkeypatch):
    broker, done, heard = _entry_working(engine, monkeypatch)
    _ends(broker, "WORKING", 4)                                             # 4 of the 10 bought, the rest working
    engine._sync_orders()
    out = engine.begin_quit()
    assert broker.cancelled == ["1"] and "AAA entry order is cancelled" in out["note"]
    assert "No open positions" not in out["note"] and engine.quit_state is not None
    status = engine.snapshot()["quit"]
    assert (status["left"], status["entries"]) == (0, ["AAA"]) and "AAA" in status["waiting"]
    assert engine.set_filters(sides=["LONG"])["reason"].startswith("Quitting") and not done.is_set()

    _ends(broker, "CANCELED", 4)                                            # the broker confirms the cancel
    _sync_pass(engine)
    [t] = engine.repo.open_trades()                                         # the 4 have a record...
    [sent] = [o for o in broker.orders if o.client_tag == f"exit:{t['id']}"]
    assert (t["quantity"], sent.quantity) == (4, 4)                         # ...and an exit, in the same pass
    assert engine.quit_state is not None and engine.snapshot()["quit"]["left"] == 1

    exit_id = str(broker.orders.index(sent) + 1)
    broker.reports[exit_id] = OrderResult(order_id=exit_id, status="FILLED", symbol="AAA", submitted_qty=4,
                                          filled_qty=4, avg_fill_price=100.5)
    broker.positions.clear()
    _sync_pass(engine)
    assert engine.quit_state is None and engine.repo.open_trades() == [] and done.wait(3)
    assert [p["note"] for topic, p in heard if topic == "quit.done"] == ["All positions are closed."]


def test_a_quit_whose_entry_bought_nothing_shuts_down_once_the_broker_confirms_the_cancel(engine, monkeypatch):
    broker, done, heard = _entry_working(engine, monkeypatch)
    engine.begin_quit()
    _sync_pass(engine)
    assert engine.quit_state is not None                                    # asked for, not confirmed yet
    _ends(broker, "CANCELED", 0)
    _sync_pass(engine)
    assert engine.quit_state is None and engine.repo.open_trades() == [] and done.wait(3)


def test_a_quit_whose_entry_cancel_never_goes_through_ends_with_a_warning_that_names_it(engine, monkeypatch):
    from autotradebot.brokers.base import AuthError
    from autotradebot.engine import quit_ops

    now = [1000.0]
    monkeypatch.setattr(quit_ops.time, "monotonic", lambda: now[0])         # (the time module: every clock in the app)
    broker, done, heard = _entry_working(engine, monkeypatch)
    _ends(broker, "WORKING", 4)
    engine._sync_orders()

    def down(order_id):
        raise AuthError("IBKR not connected")

    broker.cancel_order = broker.get_order = down                           # IB Gateway drops as the quit begins
    engine.begin_quit()
    assert engine.quit_state is not None and [topic for topic, _ in heard if topic == "quit.done"] == []
    now[0] += engine.QUIT_ENTRY_WAIT_S - 1
    _sync_pass(engine)
    assert engine.quit_state is not None and not done.is_set()              # waited for...
    now[0] += 2
    _sync_pass(engine)
    [end] = [p for topic, p in heard if topic == "quit.done"]               # ...but not for ever
    assert engine.quit_state is None and end["warn"] and "All positions are closed" not in end["note"]
    assert "AAA entry order was cancelled: it may still be live" in end["note"]
    assert "4 of 10 AAA" in end["note"] and "no stop" in end["note"]
    assert done.wait(3)


def test_the_wait_for_an_entrys_end_starts_once_the_positions_are_out(engine, monkeypatch):
    from autotradebot.engine import quit_ops

    now = [1000.0]
    monkeypatch.setattr(quit_ops.time, "monotonic", lambda: now[0])
    broker, done, heard = _entry_working(engine, monkeypatch)
    tid = _open(engine, "BBB", venue="ibkr-paper")
    engine.executor.close_trade = lambda tid, reason="manual": {"ok": True, "status": "WORKING", "order_id": "x"}
    out = engine.begin_quit()
    assert out["note"].startswith("Exit sent for 1 position") and "AAA entry order is cancelled" in out["note"]
    now[0] += engine.QUIT_ENTRY_WAIT_S + 1                                  # the exit takes its time
    _sync_pass(engine)
    engine.repo.close_trade(tid, exit_price=101.0, exit_reason="quit")
    _sync_pass(engine)
    assert engine.quit_state is not None and engine.snapshot()["quit"]["entries"] == ["AAA"]
    _ends(broker, "CANCELED", 0)
    _sync_pass(engine)
    assert engine.quit_state is None and done.wait(3)


def test_a_quit_waits_for_an_entry_the_broker_didnt_answer_and_cancels_it_when_it_is_found(engine, monkeypatch):
    from autotradebot.brokers.base import OrderOutcomeUnknown

    broker = _EntryAccount()
    placed = broker.place_order

    def unanswered(req):
        res = placed(req)                                                   # it reached the broker; its answer didn't
        broker.working.append(res)
        broker.place_order = placed
        raise OrderOutcomeUnknown("IBKR didn't answer the order within 10 s", order_ref=req.client_tag)

    broker.place_order = unanswered
    _, done, _ = _entry_working(engine, monkeypatch, broker)
    engine.begin_quit()
    assert engine.quit_state is not None and broker.cancelled == []
    _sync_pass(engine)
    assert broker.cancelled == ["1"] and engine.quit_state is not None      # found by its tag, and called off
    _ends(broker, "CANCELED", 0)
    _sync_pass(engine)
    assert engine.quit_state is None and done.wait(3)


def _quit_resumed(engine, broker):
    """The quit that called AAA's entry off before the app stopped, resumed by its next start on ``broker``."""
    engine.quit_state = {"started_at": dt.datetime.now(dt.timezone.utc).isoformat(), "mode": "paper",
                         "venue": "ibkr-paper", "by": "operator", "reset_sim": False, "keeping": [], "entries": ["AAA"]}
    time.sleep(0.02)                                                        # (the clock moves in steps of a few ms)
    engine._broker, engine._venue = broker, "ibkr-paper"
    engine.executor.rebind(broker, venue="ibkr-paper")
    engine.executor._exchange_closed = lambda: None
    engine._quit_entries_until = time.monotonic() + engine.QUIT_ENTRY_WAIT_S
    engine.executor.adopt_working_orders()


def _play_sent(engine, side=Side.LONG):
    play = _play("AAA", side)
    play.suggested_qty = 10
    engine.repo.record_play(play)
    engine.repo.set_play_status(play.id, "SUBMITTED", "autopilot")
    return play


def _unreadable_trades(engine, monkeypatch):
    """The database refuses to read the open trades while the returned dict's "busy" is on."""
    real, state = engine.repo.open_trades, {"busy": True}

    def open_trades(*args, **kwargs):
        if state["busy"]:
            raise RuntimeError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(engine.repo, "open_trades", open_trades)
    return state


def test_open_positions_that_cant_be_read_are_never_taken_for_none_by_a_quit_or_exit_all(engine, monkeypatch):
    _open(engine, "AAPL")
    closed, asked = _closes_fill(engine), threading.Event()
    engine.on_shutdown = asked.set
    database = _unreadable_trades(engine, monkeypatch)
    for refused in (engine.begin_quit(), engine.begin_quit(keep=True), engine.close_all_positions()):
        assert not refused["ok"] and "Couldn't read the open positions" in refused["reason"]
    assert engine.quit_state is None and closed == [] and not asked.is_set()
    assert engine.quit_preview()["unread"]                                  # and the dialog, and Ctrl+C, are told

    database["busy"] = False
    assert not engine.quit_preview()["unread"] and engine.begin_quit()["ok"]
    assert closed == ["AAPL"] and asked.wait(3)


def test_a_quit_in_progress_looks_again_when_the_open_positions_cant_be_read(engine, monkeypatch):
    engine._venue = "ibkr-paper"
    tid = _open(engine, "AAPL", venue="ibkr-paper")
    engine.executor._exchange_closed = lambda: None
    engine.executor.close_trade = lambda tid, reason="manual": {"ok": True, "status": "WORKING", "order_id": "o1"}
    heard = []
    monkeypatch.setattr(engine, "_publish", lambda topic, **p: heard.append((topic, p)))
    assert engine.begin_quit()["ok"] and engine.quit_state
    database = _unreadable_trades(engine, monkeypatch)
    engine._check_quit_progress()                                           # the exit still works at the broker
    assert engine.quit_state is not None and "quit.done" not in [topic for topic, _ in heard]
    assert "can't be read right now" in engine._quit_status()["waiting"]
    database["busy"] = False
    engine._check_quit_progress()
    assert engine.quit_state is not None and engine._quit_status()["left"] == 1
    engine.repo.close_trade(tid, exit_price=101.0, exit_reason="quit")
    engine._check_quit_progress()
    assert [p["note"] for topic, p in heard if topic == "quit.done"] == ["All positions are closed."]


def test_a_quit_resumed_by_the_next_start_calls_off_the_entry_it_finds_working(engine):
    play = _play_sent(engine)
    working = OrderResult(order_id="1", status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.LONG, tag=play.id)
    broker = _EntryAccount(working=[working])
    _quit_resumed(engine, broker)
    engine._check_quit_progress()
    assert broker.cancelled == ["1"] and engine.quit_state is not None
    _ends(broker, "CANCELED", 0)
    _sync_pass(engine)
    assert engine.quit_state is None


def test_a_quit_resumed_by_the_next_start_waits_for_what_its_entry_bought_while_the_app_was_off(engine):
    play = _play_sent(engine)
    now = dt.datetime.now(dt.timezone.utc)
    broker = _EntryAccount({"AAA": 4}, fills=[Fill(order_id="1", symbol="AAA", side=Side.LONG, quantity=4, price=100.0,
                                                   ts=now, tag=play.id)])
    broker.connected_since = time.monotonic() - 1                           # its lists take a minute to reload
    _quit_resumed(engine, broker)
    _sync_pass(engine)
    assert engine.quit_state is not None and engine.snapshot()["quit"]["entries"] == ["AAA"]
    broker.connected_since = 0.0                                            # reloaded: its executions are read
    _sync_pass(engine)
    [t] = engine.repo.open_trades()
    assert t["quantity"] == 4 and [o.client_tag for o in broker.orders] == [f"exit:{t['id']}"]


def _bought(play, qty=4, side=Side.LONG):
    """The broker's execution of an entry sent for ``play``."""
    return Fill(order_id="1", symbol=play.symbol, side=side, quantity=qty, price=100.0,
                ts=dt.datetime.now(dt.timezone.utc), tag=play.id)


def _just_connected(engine, monkeypatch, broker):
    """The app started a moment ago on ``broker`` - or Reconnect was pressed - whose lists take a minute to reload: what
    earlier entries bought isn't looked for before that. Returns the event the shutdown sets, and what the dashboard
    hears."""
    time.sleep(0.02)                                                        # (the clock moves in steps of a few ms)
    broker.connected_since = time.monotonic() - 1
    engine._broker, engine._venue = broker, "ibkr-paper"
    engine.executor.rebind(broker, venue="ibkr-paper")
    engine.executor._exchange_closed = lambda: None                         # the regular session, whenever this runs
    engine.executor.STAND_DOWN_S = engine.executor.STAND_DOWN_POLL_S = 0.0
    engine.executor.adopt_working_orders()
    done, heard = threading.Event(), []
    engine.on_shutdown = done.set
    monkeypatch.setattr(engine, "_publish", lambda topic, **p: heard.append((topic, p)))
    return done, heard


def _quit_notes(heard):
    return [p["note"] for topic, p in heard if topic == "quit.done"]


@pytest.mark.parametrize("side", [Side.LONG, Side.SHORT])
def test_a_quit_right_after_a_start_waits_for_what_an_earlier_entry_bought_and_closes_it(engine, monkeypatch, side):
    play = _play_sent(engine, side)                                         # sent by an earlier run, and it filled
    broker = _EntryAccount({"AAA": 4 if side is Side.LONG else -4}, fills=[_bought(play, side=side)])
    done, heard = _just_connected(engine, monkeypatch, broker)              # while the app was off
    preview = engine.quit_preview()
    assert (preview["left"], preview["entries"], preview["looking"]) == (0, [], ["AAA"])     # the dialog says so
    out = engine.begin_quit()
    assert out["ok"] and "Looking" in out["note"] and "AAA" in out["note"] and "No open positions" not in out["note"]
    _sync_pass(engine)
    status = engine.snapshot()["quit"]
    assert (status["left"], status["looking"]) == (0, ["AAA"]) and "AAA" in status["waiting"]
    assert "AAA" in engine.set_filters(sides=["LONG"])["reason"] and _quit_notes(heard) == []

    broker.connected_since = 0.0                                            # reloaded: its executions are read
    _sync_pass(engine)
    [t] = engine.repo.open_trades()                                         # the 4 have a record...
    assert t["quantity"] == 4 and [o.client_tag for o in broker.orders] == [f"exit:{t['id']}"]     # ...and an exit
    assert engine.quit_state is not None
    broker.reports["1"] = OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=4, filled_qty=4,
                                      avg_fill_price=100.5)
    broker.positions.clear()
    _sync_pass(engine)
    _sync_pass(engine)
    assert _quit_notes(heard) == ["All positions are closed."] and engine.repo.open_trades() == [] and done.wait(3)


def test_a_quit_right_after_a_start_doesnt_wait_when_every_entry_is_accounted_for(engine, monkeypatch):
    ended, traded = _play_sent(engine), _play("BBB")
    engine.repo.settle_play(ended.id, "CANCELED")                           # called off, and heard of
    traded.suggested_qty = 5
    engine.repo.close_trade(engine.repo.open_trade(traded, 100.0, 5, "ibkr-paper"), 101.0)
    done, heard = _just_connected(engine, monkeypatch, _EntryAccount())
    assert engine.quit_preview()["looking"] == []
    assert "No open positions" in engine.begin_quit()["note"]
    assert _quit_notes(heard) == ["All positions are closed."] and done.wait(3)


def test_the_platform_isnt_switched_while_an_entry_sent_before_the_start_is_looked_for(engine, monkeypatch):
    play = _play_sent(engine)
    broker = _EntryAccount({"AAA": 4}, fills=[_bought(play)])               # it filled while the app was off
    _just_connected(engine, monkeypatch, broker)
    refused = engine._switch_blocked("paper")
    assert "AAA" in refused and "looked for" in refused
    with monkeypatch.context() as m:
        m.setattr(engine.repo, "submitted_plays", _unread)
        assert "Couldn't read" in engine._switch_blocked("paper")
        m.setattr(broker, "is_connected", False)                            # nothing can be looked for there
        assert engine._switch_blocked("paper") is None
    broker.connected_since = 0.0
    engine._sync_orders()
    assert "1 open position" in engine._switch_blocked("paper")             # on record now
    engine.repo.close_trade(engine.repo.open_trades()[0]["id"], 101.0)
    assert engine._switch_blocked("paper") is None


def _unread(*args):
    raise RuntimeError("database is locked")


def test_a_quit_of_the_simulator_never_waits_for_an_entry_sent_before(engine):
    _play_sent(engine)
    time.sleep(0.02)
    engine.executor.rebind(engine._broker, venue="paper")
    done = threading.Event()
    engine.on_shutdown = done.set
    assert engine.quit_preview()["looking"] == []
    assert engine.begin_quit()["ok"] and engine.quit_state is None and done.wait(3)


def test_a_quit_whose_broker_never_says_what_an_earlier_entry_bought_ends_with_a_warning(engine, monkeypatch):
    from autotradebot.brokers.base import AuthError
    from autotradebot.engine import quit_ops

    _play_sent(engine)
    broker = _EntryAccount()

    def down(*_a, **_k):
        raise AuthError("IBKR not connected")

    broker.list_orders = broker.get_fills = down                            # IB Gateway answers nothing
    done, heard = _just_connected(engine, monkeypatch, broker)
    now = [time.monotonic()]
    monkeypatch.setattr(quit_ops.time, "monotonic", lambda: now[0])         # (the time module: every clock in the app)
    engine.begin_quit()
    now[0] += engine.QUIT_ENTRY_WAIT_S - 1
    _sync_pass(engine)
    assert _quit_notes(heard) == [] and not done.is_set()                   # waited for...
    now[0] += 2
    _sync_pass(engine)
    [note] = _quit_notes(heard)                                             # ...but not for ever
    assert "never said what became of the AAA entry order" in note and "no stop" in note
    assert "All positions are closed" not in note and done.wait(3)


def test_a_quit_is_refused_while_the_entries_sent_before_cant_be_read(engine, monkeypatch):
    _play_sent(engine)
    done, _ = _just_connected(engine, monkeypatch, _EntryAccount())
    real, busy = engine.repo.submitted_plays, [True]

    def submitted_plays(*args):
        if busy[0]:
            raise RuntimeError("database is locked")
        return real(*args)

    monkeypatch.setattr(engine.repo, "submitted_plays", submitted_plays)
    assert engine.quit_preview()["unread"]                                  # not known is not "none"
    refused = engine.begin_quit()
    assert not refused["ok"] and "try again" in refused["reason"] and engine.quit_state is None
    busy[0] = False
    assert engine.begin_quit()["ok"] and engine.quit_state is not None
    busy[0] = True                                                          # and a quit in progress looks again
    _sync_pass(engine)
    assert engine.quit_state is not None and "can't be read right now" in engine._quit_status()["waiting"]
    assert not done.is_set()


def test_a_quit_doesnt_end_while_the_order_sync_is_saving_what_an_earlier_entry_bought(engine, monkeypatch):
    play = _play_sent(engine)
    broker = _EntryAccount({"AAA": 4}, fills=[_bought(play)])
    done, heard = _just_connected(engine, monkeypatch, broker)
    broker.connected_since = 0.0
    saving, go_on, save = threading.Event(), threading.Event(), engine.repo.open_trade
    sync, close_all = threading.Thread(target=engine._sync_orders), engine._close_all

    def open_trade(*args, **kwargs):                                        # the database takes its time
        saving.set()
        assert go_on.wait(5)
        return save(*args, **kwargs)

    def the_sync_comes_in_between(trades, reason):                          # after the entries working were called off,
        sync.start()                                                        # before the quit looks at what is left
        assert saving.wait(5)
        return close_all(trades, reason)

    monkeypatch.setattr(engine.repo, "open_trade", open_trade)
    monkeypatch.setattr(engine, "_close_all", the_sync_comes_in_between)
    click = threading.Thread(target=engine.begin_quit)
    click.start()
    assert saving.wait(5)
    click.join(0.5)
    go_on.set()
    click.join(5)
    sync.join(5)
    assert _quit_notes(heard) == [] and not done.is_set()
    assert [t["quantity"] for t in engine.repo.open_trades()] == [4] and engine._quit_status()["symbols"] == ["AAA"]


def test_a_quit_calls_off_an_earlier_entry_the_brokers_list_left_out_while_it_reloaded(engine, monkeypatch):
    play = _play_sent(engine)
    broker = _EntryAccount()
    done, heard = _just_connected(engine, monkeypatch, broker)              # its list comes back empty
    engine.begin_quit()
    broker.working = [OrderResult(order_id="1", status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.LONG,
                                  tag=play.id)]
    broker.connected_since = 0.0
    for _ in range(3):
        _sync_pass(engine)
    assert broker.cancelled == ["1"] and _quit_notes(heard) == []           # found working after all: called off
    _ends(broker, "CANCELED", 0)
    for _ in range(2):                                                      # (the broker's orders are read once more)
        _sync_pass(engine)
    assert _quit_notes(heard) == ["All positions are closed."] and done.wait(3)


def _sent_by_autopilot(engine, monkeypatch):
    """An entry Autopilot sent in an earlier run, through the engine's own approval, on its way when the app stopped.
    Returns the play and the context its trade was to have."""
    p, told, now = _play("AAA"), {}, clock.now_ny()
    p.suggested_qty, p.noise, p.confirmations = 10, ["thin"], 3
    engine.board.replace([p])
    with monkeypatch.context() as m:
        m.setattr(clock, "now_ny", lambda: now)
        m.setattr(engine, "assess_play",
                  lambda pid: {"ok": True, "can_execute": True, "reasons": [], "order_plan": {},
                               "order_preview": {"sizing": {"qty": 10, "est_risk": 50.0, "decided_by": "per_position"}}})
        m.setattr(engine, "_chase_check", lambda p, plan, seen, **kw: None)
        m.setattr(engine.executor, "execute_play",
                  lambda play, account, **kw: told.update(kw["context"]) or {"ok": True, "status": "SUBMITTED"})
        assert engine.approve_play(p.id, operator="autopilot")["ok"]
    engine.repo.set_play_status(p.id, "SUBMITTED", "autopilot")
    return p, told


def _next_start(engine, broker):
    """The app started again on ``broker``: nothing remembered but what is on record."""
    from autotradebot.execution.autopilot import AutoPilot

    engine._broker, engine._venue = broker, "ibkr-paper"
    engine.executor.rebind(broker, venue="ibkr-paper")
    again = AutoPilot(engine, engine.settings.config.autopilot)
    again.load_runtime(engine.autopilot.to_runtime())
    engine.autopilot = again
    engine.executor.on_entries_adopted = again.recognise_entries
    return again


def test_an_autopilot_entry_that_filled_while_the_app_was_off_is_still_counted_as_its_own(engine, monkeypatch):
    play, told = _sent_by_autopilot(engine, monkeypatch)
    broker = _EntryAccount({"AAA": 10}, fills=[Fill(order_id="1", symbol="AAA", side=Side.LONG, quantity=10,
                                                    price=100.0, tag=play.id)])
    autopilot = _next_start(engine, broker)
    engine.executor.sync_open_orders()
    [t] = engine.repo.open_trades()
    assert t["entry_context"] == told and told["by"] == "autopilot"         # as the approval made it: a model learns it
    assert told["sizing"]["qty"] == 10 and (told["noise"], told["confirmations"]) == (["thin"], 3)
    assert t["submitted_at"] == engine.repo.get_play(play.id)["decided_at"]  # when it was really sent
    assert [x["id"] for x in autopilot._open_auto_trades()] == [t["id"]]


def test_an_autopilot_entry_taken_over_at_a_restart_is_still_its_own_after_the_next_one(engine, monkeypatch):
    play, told = _sent_by_autopilot(engine, monkeypatch)
    broker = _EntryAccount(working=[OrderResult(order_id="1", status="SUBMITTED", symbol="AAA", submitted_qty=10,
                                                side=Side.LONG, tag=play.id)])
    autopilot = _next_start(engine, broker)
    engine.executor.adopt_working_orders()
    assert [w["play_id"] for w in autopilot._working_auto_entries()] == [play.id]
    _ends(broker, "CANCELED", 4)                                            # it ends with 4 of the 10 bought
    engine.executor.sync_open_orders()
    [t] = engine.repo.open_trades()
    assert (t["quantity"], t["entry_context"]) == (4, told)
    assert t["submitted_at"] == engine.repo.get_play(play.id)["decided_at"]  # not when it was taken over
    broker.working = []
    assert [x["id"] for x in _next_start(engine, broker)._open_auto_trades()] == [t["id"]]


def _server_in_live(monkeypatch, **preview):
    """run.py's server in Live with nothing open, whose quit preview says ``preview`` beside that. Returns it, its
    engine, and what it did: "asked" in the dashboard, or "gone" for good."""
    import importlib.util

    import uvicorn

    path = Path(__file__).resolve().parents[1] / "run.py"
    spec = importlib.util.spec_from_file_location("atb_run_quit", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    did = []
    monkeypatch.setattr(uvicorn.Server, "handle_exit", lambda self, sig, frame: did.append("gone"))
    shown = {"paper": False, "positions": [], "left": 0, "entries": [], "keepable": [], "unread": False, **preview}
    engine = SimpleNamespace(quit_state=None, quit_preview=lambda: shown,
                             request_quit_dialog=lambda: did.append("asked"))
    server = module.GuardedServer(uvicorn.Config(None), SimpleNamespace(state=SimpleNamespace(engine=engine)))
    return server, engine, did


def test_ctrl_c_in_live_with_an_entry_working_asks_in_the_dashboard_instead_of_walking_away(monkeypatch, capsys):
    server, engine, did = _server_in_live(monkeypatch, entries=["AAA"])
    server.handle_exit(2, None)
    assert did == ["asked"] and "AAA" in capsys.readouterr().out
    engine.quit_state, server._last_signal = {"by": "operator"}, 0.0        # the quit waits for the broker's word
    server.handle_exit(2, None)
    assert did == ["asked"] and "no entry order is left working (AAA)" in capsys.readouterr().out
    server.handle_exit(2, None)                                             # pressed again at once: a force quit
    assert did == ["asked", "gone"]


def test_ctrl_c_in_live_asks_first_while_an_entry_sent_before_the_start_is_looked_for(monkeypatch, capsys):
    server, engine, did = _server_in_live(monkeypatch, looking=["AAA"])
    server.handle_exit(2, None)
    assert did == ["asked"] and "AAA" in capsys.readouterr().out
    engine.quit_state, server._last_signal = {"by": "operator"}, 0.0
    server.handle_exit(2, None)
    said = capsys.readouterr().out
    assert did == ["asked"] and "looking for the entry orders" in said and "AAA" in said and "closing 0" not in said


def test_ctrl_c_in_live_doesnt_walk_away_when_the_open_positions_cant_be_read(monkeypatch, capsys):
    server, _, did = _server_in_live(monkeypatch, unread=True)
    server.handle_exit(2, None)
    assert did == [] and "couldn't be read" in capsys.readouterr().out
    server, _, did = _server_in_live(monkeypatch)                           # nothing open, for certain
    server.handle_exit(2, None)
    assert did == ["gone"]


def test_live_quit_can_be_cancelled_and_leaves_positions_alone(engine):
    _open(engine, "AAPL")
    closed = _closes_fill(engine)
    engine.mode = "live"

    preview = engine.quit_preview()
    assert not preview["paper"] and preview["left"] == 1
    r = engine.begin_quit(close_all=False)
    assert not r["ok"] and engine.quit_state is None and closed == []
    assert len(engine.repo.open_trades()) == 1


def test_close_all_sends_every_exit(engine):
    for s in ("AAPL", "MSFT", "NVDA"):
        _open(engine, s)
    parked = _open(engine, "XOM", venue="ibkr-paper")
    closed = _closes_fill(engine)
    r = engine.close_all_positions()
    assert r["ok"] and sorted(closed) == ["AAPL", "MSFT", "NVDA"]
    assert [t["id"] for t in engine.repo.open_trades()] == [parked]         # other platforms untouched


def test_an_exit_asked_for_on_the_page_is_sent_once_the_stops_cancel_is_confirmed(engine, monkeypatch):
    """IBKR took longer than the three seconds an exit waits for it: the click was dropped, the stop went all the same,
    and nothing sent the exit."""
    first, second = _open(engine, "AAA"), _open(engine, "BBB")
    engine.EXIT_AGAIN_S, asked = 0.0, []
    waits = {"ok": False, "wait": True, "reason": "Waiting for the broker to confirm the cancel."}

    def close(tid, reason="manual"):
        asked.append(tid)
        return {"ok": True, "status": "SUBMITTED"} if asked.count(tid) >= needed else waits

    monkeypatch.setattr(engine.executor, "close_trade", close)
    needed = 3
    assert engine.close_position(first)["ok"] and asked == [first] * 3
    asked.clear()
    assert engine.close_all_positions()["ok"] and sorted(asked) == sorted([first, second] * 3)

    asked.clear()
    needed = 99                                                             # it never comes: said, not left hanging
    out = engine.close_position(first)
    assert not out["ok"] and len(asked) == engine.EXIT_AGAIN_TRIES + 1
    assert out["reason"] == "Waiting for the broker to confirm the cancel - no exit was sent: ask for it again in a moment."
    for answer in ({**waits, "sent_unknown": True}, {"ok": False, "reason": "no quote"}):
        asked.clear()                                                       # one that may be working, or was refused
        monkeypatch.setattr(engine.executor, "close_trade", lambda tid, reason="manual": asked.append(tid) or answer)
        assert engine.close_position(first) == answer and asked == [first]


def test_an_exit_all_that_couldnt_close_everything_says_what_was_sent_and_why_the_rest_wasnt(engine, monkeypatch):
    """The page reads why something was refused in ``reason``: without one it said only that the app had answered with
    an error - as if nothing had been sent."""
    client = _client(engine, monkeypatch)
    for s in ("AAA", "BBB", "CCC"):
        _open(engine, s)
    refused = {"BBB": "An exit order for this BBB position is already working."}

    def close(tid, reason="manual"):
        why = refused.get(engine.repo.get_trade(tid)["symbol"])
        return {"ok": False, "reason": why} if why else {"ok": True, "status": "SUBMITTED"}

    monkeypatch.setattr(engine.executor, "close_trade", close)
    out = client.post("/api/trades/close-all", json={})
    assert out.status_code == 400 and out.json()["reason"] == (
        "Exit sent for 2 of 3 position(s). BBB: An exit order for this BBB position is already working.")

    refused = dict.fromkeys(("AAA", "BBB", "CCC"), "The market is closed until Monday 09:30 ET.")
    why = client.post("/api/trades/close-all", json={}).json()["reason"]
    assert why.startswith("Exit sent for 0 of 3 position(s). ") and all(s in why for s in ("AAA", "BBB", "CCC"))
    assert why.count("The market is closed until Monday 09:30 ET.") == 1       # one reason for all of them: said once


# ---------------------------------------------------------------- broker vs database
def test_a_record_goes_only_after_repeated_misses_on_a_settled_connection(engine):
    tid = _open(engine, "AAPL")
    engine.position_check.GRACE_S = 0.0
    engine._refresh_account()
    assert engine._reconcile_open_trades() == []                            # connection just came up
    engine._broker_since -= PositionCheck.SETTLE_S + 1
    assert engine._reconcile_open_trades() == [] and engine.repo.get_trade(tid)   # first miss
    removed = engine._reconcile_open_trades()                               # second miss in a row
    assert [r["id"] for r in removed] == [tid] and engine.repo.get_trade(tid) is None


def test_nothing_is_removed_on_an_answer_that_cant_be_trusted(engine, monkeypatch):
    tid = _open(engine, "AAPL")
    engine.position_check.GRACE_S = engine.position_check.SETTLE_S = 0.0

    engine._refresh_account()
    engine._account_at -= 10                                                # stale account
    assert all(engine._reconcile_open_trades() == [] for _ in range(3))

    engine._refresh_account()
    engine.executor.pending_exit_trade_ids = lambda: {tid}                  # its exit is going through
    assert all(engine._reconcile_open_trades() == [] for _ in range(3))
    del engine.executor.pending_exit_trade_ids

    monkeypatch.setattr(type(engine.broker), "is_connected", property(lambda self: False))
    assert all(engine._reconcile_open_trades() == [] for _ in range(3))     # disconnected
    assert engine.repo.get_trade(tid)


def test_young_trades_and_held_positions_are_kept(engine):
    young = _open(engine, "AAPL")
    held = _open(engine, "MSFT")
    engine.position_check.SETTLE_S = 0.0
    engine._refresh_account()
    engine._account.positions = [Position(symbol="MSFT", quantity=5, avg_price=100.0)]

    assert all(engine._reconcile_open_trades() == [] for _ in range(3))     # AAPL is inside the grace period
    engine.position_check.GRACE_S = 0.0
    engine._reconcile_open_trades()
    assert [r["id"] for r in engine._reconcile_open_trades()] == [young]
    assert engine.repo.get_trade(held)


def test_a_position_of_another_size_than_its_records_is_reported_and_left_alone(engine):
    tid = _open(engine, "AAPL", qty=5)
    engine.position_check.SETTLE_S = 0.0
    engine._refresh_account()
    engine._account.positions = [Position(symbol="AAPL", quantity=20, avg_price=100.0)]

    engine._reconcile_open_trades()
    assert engine.snapshot()["mismatches"] == []                            # confirmed on the next check
    engine._reconcile_open_trades()
    [m] = engine.snapshot()["mismatches"]
    assert (m["symbol"], m["recorded"], m["held"]) == ("AAPL", 5.0, 20.0) and "20 shares long" in m["note"]
    assert engine.repo.get_trade(tid)["quantity"] == 5                      # nothing traded or deleted

    engine._account.positions[0].quantity = 5                               # back in agreement
    engine._reconcile_open_trades()
    assert engine.snapshot()["mismatches"] == []


def test_what_a_resting_target_has_sold_so_far_is_no_difference_from_the_account(engine, monkeypatch):
    """It comes off the record when the order is done: the page told the owner to check the position meanwhile."""
    tid = _open(engine, "AAA", qty=200)
    engine.position_check.SETTLE_S = 0.0
    engine._refresh_account()
    engine._account.positions = [Position(symbol="AAA", quantity=160, avg_price=100.0)]
    monkeypatch.setattr(engine.executor, "resting_filled", lambda trade_id: 40.0 if trade_id == tid else None)
    for _ in range(3):
        engine._reconcile_open_trades()
    assert engine.snapshot()["mismatches"] == [] and engine.repo.get_trade(tid)["quantity"] == 200
    engine._account.positions[0].quantity = 130                             # thirty more that nothing here sold
    for _ in range(2):
        engine._reconcile_open_trades()
    [m] = engine.snapshot()["mismatches"]
    assert (m["recorded"], m["held"]) == (160.0, 130.0)


def test_an_account_that_cant_be_read_keeps_the_last_snapshot_and_touches_nothing(engine, monkeypatch):
    from autotradebot.brokers.base import BrokerError

    tid = _open(engine, "AAPL")
    engine.position_check.GRACE_S = engine.position_check.SETTLE_S = 0.0
    engine._refresh_account()
    engine._account.positions = [Position(symbol="AAPL", quantity=5, avg_price=100.0),
                                 Position(symbol="MSFT", quantity=3, avg_price=50.0)]
    read_at = engine._account_at

    def slow(self):
        raise BrokerError("IBKR didn't answer for the positions in time (TimeoutError)")

    monkeypatch.setattr(type(engine._broker), "get_account", slow)
    assert engine._refresh_account() is False
    assert [p.symbol for p in engine._account.positions] == ["AAPL", "MSFT"] and engine._account_at == read_at
    engine._account_at -= 10                                                 # the snapshot is stale now...
    assert all(engine._reconcile_open_trades() == [] for _ in range(3))     # ...so nothing is deleted or closed
    assert engine.repo.get_trade(tid)["status"] == "OPEN"
    assert [r["symbol"] for r in engine.untracked_positions()] == ["MSFT"]  # the last known strays still show


def test_a_position_closed_outside_the_app_is_booked_from_the_brokers_fills(engine):
    import datetime as dt

    from autotradebot.core.models import Fill

    tid = _open(engine, "AAPL", qty=5)
    engine.position_check.GRACE_S = engine.position_check.SETTLE_S = 0.0
    engine._refresh_account()
    now = dt.datetime.now(dt.timezone.utc)
    engine._broker.get_fills = lambda symbol=None: [
        Fill(order_id="tws-1", symbol="AAPL", side=Side.SHORT, quantity=2, price=102.0, ts=now, commission=0.5),
        Fill(order_id="tws-2", symbol="AAPL", side=Side.SHORT, quantity=3, price=104.0, ts=now, commission=0.5),
        Fill(order_id="old", symbol="AAPL", side=Side.LONG, quantity=5, price=100.0, ts=now),       # the entry
    ]
    assert engine._reconcile_open_trades() == []                            # first miss
    settled = engine._reconcile_open_trades()                               # second miss: it's gone
    assert [s["id"] for s in settled] == [tid] and settled[0]["fills"] == 2
    t = engine.repo.get_trade(tid)
    assert t["status"] == "CLOSED" and t["exit_reason"] == "closed-outside" and t["exit_price"] == 103.2
    assert t["realized_pl"] == pytest.approx(5 * 3.2 - 1.0) and engine.repo.open_trades() == []
    assert engine.snapshot()["mismatches"] == []


def test_a_gone_position_whose_fills_cant_be_read_keeps_its_record_until_a_read_finds_no_exit(engine, caplog):
    import logging

    from autotradebot.brokers.base import BrokerError

    tid = _open(engine, "AAA", qty=5)
    engine.position_check.GRACE_S = engine.position_check.SETTLE_S = 0.0
    engine._refresh_account()
    readable = []

    def fills(symbol=None):
        if not readable:
            raise BrokerError("IBKR's executions for AAA couldn't be read: no answer in time")
        return []                                                           # read fine: nothing since the entry

    engine._broker.get_fills = fills
    with caplog.at_level(logging.INFO, logger="autotradebot.engine.engine"):
        assert all(engine._reconcile_open_trades() == [] for _ in range(4))     # gone, check after check
    assert engine.repo.get_trade(tid)["status"] == "OPEN"                   # "not known" is no "none": kept
    assert "its fills couldn't be read" in caplog.text and "TRADE RECORD DELETED" not in caplog.text
    readable.append(True)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="autotradebot.engine.engine"):
        removed = [r for _ in range(2) for r in engine._reconcile_open_trades()]
    assert [r["id"] for r in removed] == [tid] and engine.repo.get_trade(tid) is None   # the last resort, said
    assert f"TRADE RECORD DELETED  AAA ({tid})" in caplog.text


def test_an_exit_called_off_part_filled_is_booked_once_its_fills_can_be_read(engine):
    from autotradebot.brokers.base import BrokerError

    tid = _open(engine, "AAA", qty=10)                                      # entered at 100
    engine.position_check.GRACE_S = engine.position_check.SETTLE_S = 0.0
    engine._refresh_account()
    engine._account.positions = [Position(symbol="AAA", quantity=6, avg_price=100.0, market_price=101.0)]
    now, readable = dt.datetime.now(dt.timezone.utc), []

    def fills(symbol=None):
        if not readable:
            raise BrokerError("IBKR's executions for AAA couldn't be read: no answer in time")
        return [Fill(order_id="e1", symbol="AAA", side=Side.SHORT, quantity=4, price=104.0, ts=now, tag=f"exit:{tid}")]

    engine._broker.get_fills = fills
    engine._reconcile_open_trades()
    assert engine.repo.get_trade(tid)["quantity"] == 10                     # not known: nothing booked...
    readable.append(True)
    engine._reconcile_open_trades()
    t = engine.repo.get_trade(tid)                                          # ...and not taken as looked at already
    assert (t["quantity"], t["banked_pl"]) == (6, pytest.approx(4 * 4.0))


def test_an_exit_called_off_after_filling_in_part_is_booked_from_its_tagged_fills(engine):
    import datetime as dt

    from autotradebot.core.models import Fill

    tid = _open(engine, "AAPL", qty=10)                                     # entered at 100
    engine.position_check.GRACE_S = engine.position_check.SETTLE_S = 0.0
    engine._refresh_account()
    engine._account.positions = [Position(symbol="AAPL", quantity=6, avg_price=100.0, market_price=101.0)]
    now, asked = dt.datetime.now(dt.timezone.utc), []

    def fills(symbol=None):
        asked.append(symbol)
        return [Fill(order_id="e1", symbol="AAPL", side=Side.SHORT, quantity=3, price=104.0, ts=now, tag=f"exit:{tid}"),
                Fill(order_id="e1", symbol="AAPL", side=Side.SHORT, quantity=1, price=106.0, ts=now, tag=f"exit:{tid}"),
                Fill(order_id="tws", symbol="AAPL", side=Side.SHORT, quantity=5, price=90.0, ts=now),       # not the app's
                Fill(order_id="x9", symbol="AAPL", side=Side.SHORT, quantity=2, price=80.0, ts=now, tag="exit:trd_other"),
                Fill(order_id="in", symbol="AAPL", side=Side.LONG, quantity=10, price=100.0, ts=now, tag=f"play_{tid}")]

    engine._broker.get_fills = fills
    engine._reconcile_open_trades()
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["quantity"], t["initial_quantity"]) == ("OPEN", 6, 10)
    assert t["banked_pl"] == pytest.approx(3 * 4.0 + 1 * 6.0)                # its own exit's four shares, at their prices
    engine._reconcile_open_trades()
    assert engine.repo.get_trade(tid)["quantity"] == 6                      # booked once: the counts agree now


@pytest.mark.parametrize("order_id", ["g1", ""])                            # the part booked with its order's id, or not
def test_a_position_closed_outside_is_booked_at_its_own_fills_past_the_parts_already_booked(engine, order_id):
    tid = _open(engine, "AAA", qty=10)                                      # entered at 100
    engine.repo.reduce_trade(tid, 4, 110.0, exit_reason="target-1", broker_order_id=order_id)   # its target part
    engine.position_check.GRACE_S = engine.position_check.SETTLE_S = 0.0
    engine._refresh_account()
    now = dt.datetime.now(dt.timezone.utc)
    engine._broker.get_fills = lambda symbol=None: [
        Fill(order_id="g1", symbol="AAA", side=Side.SHORT, quantity=4, price=110.0, ts=now, tag=f"tgt:{tid}"),
        Fill(order_id="s1", symbol="AAA", side=Side.SHORT, quantity=6, price=95.0, ts=now + dt.timedelta(seconds=1),
             commission=0.6, tag=f"stop:{tid}"),
        Fill(order_id="x9", symbol="AAA", side=Side.SHORT, quantity=3, price=80.0, ts=now + dt.timedelta(seconds=2),
             tag="exit:trd_other"),                                         # another trade's exit
        Fill(order_id="tws", symbol="AAA", side=Side.SHORT, quantity=5, price=90.0, ts=now + dt.timedelta(seconds=3))]
    engine._reconcile_open_trades()
    [settled] = engine._reconcile_open_trades()
    t = engine.repo.get_trade(tid)                                          # the 6 it held, at the stop's own fill
    assert (t["status"], t["exit_reason"], t["exit_price"], settled["fills"]) == ("CLOSED", "stop", 95.0, 1)
    assert t["realized_pl"] == pytest.approx(4 * 10.0 + 6 * -5.0 - 0.6)
    exits = [f for f in engine.repo.trade_record(tid)["fills"] if f["leg"] == "EXIT"]
    assert [(f["quantity"], f["broker_order_id"], f["commission"]) for f in exits][-1] == (6, "s1", 0.6)


def _gone(engine, symbol="AAA", qty=5):
    """An open record whose position the account no longer holds (the simulator was never given its shares)."""
    tid = _open(engine, symbol, qty=qty)                                    # entered at 100, stop 95
    engine.position_check.GRACE_S = engine.position_check.SETTLE_S = 0.0
    engine._refresh_account()
    return tid


def _exit_sent(engine, tid, at, reason="", order_id="", qty=5):
    """The order audit's row for an exit the app sent (Executor._send_exit): its tag and why it was sent - before the
    audit kept why, no reason - and the broker's id for it (none when the send got no answer in time)."""
    request = {"symbol": "AAA", "side": "SHORT", "qty": qty, "type": "MARKET", "tag": f"exit:{tid}",
               **({"reason": reason} if reason else {})}
    answer = {"order_id": order_id, "status": "SUBMITTED"} if order_id else {"error": "no answer", "outcome": "unknown"}
    engine.repo.record_order_audit("PLACE", request, answer, bool(order_id), "paper", trade_id=tid, ts=at)


@pytest.mark.parametrize("reason, quitting, booked", [
    ("quit", False, "quit"),                # the audit kept why the exit was sent
    ("", True, "quit"),                     # sent before it kept why, while a quit closing the trade is under way
    ("", False, "exit"),                    # ...and with none under way: an exit of the app's own, all the same
])
def test_a_gone_position_its_own_exit_sold_is_closed_as_what_the_exit_was_sent_for(engine, reason, quitting, booked):
    tid = _gone(engine)
    now = dt.datetime.now(dt.timezone.utc)
    _exit_sent(engine, tid, now, reason="time-stop", order_id="e1")         # an earlier exit, called off unfilled
    _exit_sent(engine, tid, now + dt.timedelta(minutes=1), reason=reason, order_id="q1")
    engine.quit_state = {"keeping": []} if quitting else None
    engine._broker.get_fills = lambda symbol=None: [                        # it filled as the app stopped: unheard
        Fill(order_id="q1", symbol="AAA", side=Side.SHORT, quantity=5, price=101.0, ts=now + dt.timedelta(minutes=2),
             tag=f"exit:{tid}")]
    engine._reconcile_open_trades()
    [settled] = engine._reconcile_open_trades()
    engine.quit_state = None
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["exit_reason"], t["exit_price"], settled["reason"]) == ("CLOSED", booked, 101.0, booked)


def test_an_exit_whose_send_got_no_answer_is_known_by_the_last_exit_sent_before_it_filled(engine):
    tid = _gone(engine)
    now = dt.datetime.now(dt.timezone.utc)
    _exit_sent(engine, tid, now, reason="time-stop", order_id="e1")         # called off unfilled
    _exit_sent(engine, tid, now + dt.timedelta(minutes=1), reason="quit")   # no answer, so no order id on record
    _exit_sent(engine, tid, now + dt.timedelta(minutes=5), reason="manual", order_id="m1")   # after it had filled
    engine._broker.get_fills = lambda symbol=None: [
        Fill(order_id="77", symbol="AAA", side=Side.SHORT, quantity=5, price=101.0, ts=now + dt.timedelta(minutes=2),
             tag=f"exit:{tid}")]
    engine._reconcile_open_trades()
    engine._reconcile_open_trades()
    assert engine.repo.get_trade(tid)["exit_reason"] == "quit"


def test_only_a_gone_position_an_order_from_outside_the_app_sold_some_of_is_closed_outside(engine):
    mixed, whole = _gone(engine, "AAA"), _gone(engine, "BBB")
    now = dt.datetime.now(dt.timezone.utc)
    _exit_sent(engine, mixed, now, reason="quit", order_id="q1")
    _exit_sent(engine, whole, now, reason="quit", order_id="q2")
    later = now + dt.timedelta(minutes=2)
    fills = [Fill(order_id="tws", symbol="AAA", side=Side.SHORT, quantity=2, price=99.0, ts=later),     # sold in TWS
             Fill(order_id="q1", symbol="AAA", side=Side.SHORT, quantity=3, price=101.0, ts=later, tag=f"exit:{mixed}"),
             Fill(order_id="q2", symbol="BBB", side=Side.SHORT, quantity=5, price=102.0, ts=later, tag=f"exit:{whole}")]
    engine._broker.get_fills = lambda symbol=None: [f for f in fills if f.symbol == symbol]
    engine._reconcile_open_trades()
    engine._reconcile_open_trades()
    t, w = engine.repo.get_trade(mixed), engine.repo.get_trade(whole)
    assert (t["exit_reason"], t["exit_price"]) == ("closed-outside", pytest.approx((2 * 99.0 + 3 * 101.0) / 5))
    assert (w["exit_reason"], w["exit_price"]) == ("quit", 102.0)           # its quit's exit sold every share


def test_a_record_over_the_account_books_its_own_stop_that_filled_unseen_never_past_what_it_is_over_by(engine):
    tid = _open(engine, "AAA", qty=10)                                      # entered at 100, stop 95
    engine.repo.reduce_trade(tid, 2, 110.0, exit_reason="target-1", broker_order_id="g1")   # booked when it filled
    engine.position_check.GRACE_S = engine.position_check.SETTLE_S = 0.0
    engine._refresh_account()
    engine._account.positions = [Position(symbol="AAA", quantity=3, avg_price=100.0, market_price=96.0)]
    now = dt.datetime.now(dt.timezone.utc)
    engine._broker.get_fills = lambda symbol=None: [
        Fill(order_id="g1", symbol="AAA", side=Side.SHORT, quantity=2, price=110.0, ts=now, tag=f"tgt:{tid}"),
        Fill(order_id="s1", symbol="AAA", side=Side.SHORT, quantity=6, price=95.0, ts=now + dt.timedelta(seconds=1),
             commission=0.6, tag=f"stop:{tid}"),
        Fill(order_id="e1", symbol="AAA", side=Side.SHORT, quantity=4, price=90.0, ts=now + dt.timedelta(seconds=2),
             tag=f"exit:{tid}")]
    booked = engine._settle_short(engine.repo.open_trades(), {"AAA": 3.0})
    assert [(b["qty"], b["price"], b["reason"]) for b in booked] == [(5, 95.0, "stop")]   # over by 5, oldest first
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["quantity"]) == ("OPEN", 3) and "took 5 off at 95.00 (stop)" in t["notes"]
    assert t["banked_pl"] == pytest.approx(2 * 10.0 + 5 * -5.0 - 0.5)       # its own share of the stop's fee
    engine._short_checked.clear()
    assert engine._settle_short(engine.repo.open_trades(), {"AAA": 3.0}) == []   # booked once: the counts agree


def test_a_record_over_the_account_books_its_target_that_filled_unseen_as_the_first_target(engine):
    tid = _open(engine, "AAA", qty=10)
    now = dt.datetime.now(dt.timezone.utc)
    engine._broker.get_fills = lambda symbol=None: [
        Fill(order_id="g1", symbol="AAA", side=Side.SHORT, quantity=4, price=110.0, ts=now, tag=f"tgt:{tid}")]
    [b] = engine._settle_short(engine.repo.open_trades(), {"AAA": 6.0})
    t = engine.repo.get_trade(tid)
    assert (b["reason"], t["quantity"], t["banked_pl"]) == ("target-1", 6, pytest.approx(40.0))


def test_a_stop_or_target_the_order_sync_follows_is_left_to_it_and_its_fills_are_no_room_for_others(engine):
    from autotradebot.execution.protective_stops import _Stop

    tid = _open(engine, "AAA", qty=10)
    now = dt.datetime.now(dt.timezone.utc)
    engine._broker.get_fills = lambda symbol=None: [
        Fill(order_id="s1", symbol="AAA", side=Side.SHORT, quantity=6, price=95.0, ts=now, tag=f"stop:{tid}"),
        Fill(order_id="e1", symbol="AAA", side=Side.SHORT, quantity=4, price=90.0, ts=now + dt.timedelta(seconds=1),
             tag=f"exit:{tid}")]
    engine.executor._stops[tid] = _Stop("s1", tid, "AAA", 10, 95.0)         # still working: it books its fills itself
    assert engine._settle_short(engine.repo.open_trades(), {"AAA": 4.0}) == []
    assert engine.repo.get_trade(tid)["quantity"] == 10


def test_a_part_a_target_still_being_looked_for_has_sold_is_left_to_the_order_sync(engine):
    """The target got no answer as it was placed: once found it is followed, and books what it sold itself."""
    from autotradebot.execution.protective_stops import _Stop

    tid = _open(engine, "AAA", qty=10)
    engine._broker.get_fills = lambda symbol=None: [
        Fill(order_id="g1", symbol="AAA", side=Side.SHORT, quantity=3, price=110.0, tag=f"tgt:{tid}",
             ts=dt.datetime.now(dt.timezone.utc))]
    engine.executor._targets_unknown[tid] = _Stop("", tid, "AAA", 5, 110.0)
    assert engine._settle_short(engine.repo.open_trades(), {"AAA": 7.0}) == []
    del engine.executor._targets_unknown[tid]                               # never found: booked here after all
    assert [b["qty"] for b in engine._settle_short(engine.repo.open_trades(), {"AAA": 7.0})] == [3]


def test_a_part_the_database_refuses_to_book_off_a_record_over_the_account_is_booked_on_the_next_check(engine,
                                                                                                         monkeypatch):
    import sqlite3

    from sqlalchemy.exc import OperationalError

    tid = _open(engine, "AAA", qty=10)                                      # entered at 100
    engine.position_check.GRACE_S = engine.position_check.SETTLE_S = 0.0
    engine._refresh_account()
    engine._account.positions = [Position(symbol="AAA", quantity=6, avg_price=100.0, market_price=96.0)]
    now = dt.datetime.now(dt.timezone.utc)
    engine._broker.get_fills = lambda symbol=None: [                        # its stop filled while the app restarted
        Fill(order_id="s1", symbol="AAA", side=Side.SHORT, quantity=4, price=95.0, ts=now, tag=f"stop:{tid}")]
    real, refused, heard = engine.repo.reduce_trade, [], []

    def reduce_trade(*a, **kw):
        if not refused:                                                     # busy past its wait and its retries
            refused.append(True)
            raise OperationalError("UPDATE", {}, sqlite3.OperationalError("database is locked"))
        return real(*a, **kw)

    monkeypatch.setattr(engine.repo, "reduce_trade", reduce_trade)
    monkeypatch.setattr(engine, "_publish", lambda topic, **p: heard.append((topic, p)))
    engine._reconcile_open_trades()                                         # the rest of the check still runs...
    assert engine.repo.get_trade(tid)["quantity"] == 10
    [said] = [p for topic, p in heard if topic == "order.unbooked"]
    assert "database is locked" in said["msg"]
    engine._reconcile_open_trades()                                         # ...and it isn't taken as looked at
    t = engine.repo.get_trade(tid)
    assert (t["quantity"], t["banked_pl"]) == (6, pytest.approx(4 * -5.0))


def test_a_gone_position_with_a_part_booked_off_already_is_closed_on_an_estimate_never_deleted(engine):
    tid = _gone(engine, qty=10)                                             # entered at 100
    # an exit capped at the 6 shares the account held sold them, and was booked; the other 4 left on an earlier
    # session, which the broker's executions no longer cover
    engine.repo.reduce_trade(tid, 6, 104.0, exit_reason="exit", broker_order_id="q1")
    now = dt.datetime.now(dt.timezone.utc)
    engine._broker.get_fills = lambda symbol=None: [
        Fill(order_id="q1", symbol="AAA", side=Side.SHORT, quantity=6, price=104.0, ts=now, tag=f"exit:{tid}")]
    engine._reconcile_open_trades()
    [settled] = engine._reconcile_open_trades()
    t = engine.repo.get_trade(tid)
    assert t is not None and (t["status"], t["exit_reason"], t["exit_price"]) == ("CLOSED", "closed-outside", 104.0)
    assert settled["estimated"] and "4 of the shares closed have no execution at the broker" in t["notes"]
    assert t["realized_pl"] == pytest.approx(6 * 4.0 + 4 * 4.0) and t["is_day_trade"]   # the part's outcome kept


def test_a_fill_the_order_sync_books_while_a_gone_position_is_settled_waits_for_it_and_counts_once(engine,
                                                                                                    monkeypatch):
    tid = _gone(engine, qty=10)                                             # entered at 100
    now = dt.datetime.now(dt.timezone.utc)
    engine._broker.get_fills = lambda symbol=None: [
        Fill(order_id="g1", symbol="AAA", side=Side.SHORT, quantity=4, price=110.0, ts=now, tag=f"tgt:{tid}"),
        Fill(order_id="s1", symbol="AAA", side=Side.SHORT, quantity=6, price=95.0, ts=now + dt.timedelta(seconds=1),
             tag=f"stop:{tid}")]

    def sync_books_the_target():                                            # the order sync, under the executor's lock
        with engine.executor.lock:
            engine.repo.reduce_trade(tid, 4, 110.0, exit_reason="target-1", broker_order_id="g1")

    real, runs = engine.repo.trade_record, []

    def trade_record(trade_id):                     # the sync's booking comes just after the position check's read
        found = real(trade_id)
        if not runs:
            runs.append(threading.Thread(target=sync_books_the_target, daemon=True))
            runs[0].start()
            runs[0].join(timeout=1.0)
        return found

    engine._reconcile_open_trades()
    monkeypatch.setattr(engine.repo, "trade_record", trade_record)
    engine._reconcile_open_trades()
    runs[0].join(timeout=30)
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["realized_pl"]) == ("CLOSED", pytest.approx(4 * 10.0 + 6 * -5.0))   # each share once


def test_a_gone_position_whose_stop_the_order_sync_books_is_left_to_it(engine):
    from autotradebot.execution.protective_stops import _Stop

    tid = _gone(engine, qty=10)
    now = dt.datetime.now(dt.timezone.utc)
    engine._broker.get_fills = lambda symbol=None: [
        Fill(order_id="s1", symbol="AAA", side=Side.SHORT, quantity=10, price=95.0, ts=now, tag=f"stop:{tid}")]
    stop = engine.executor._stops[tid] = _Stop("s1", tid, "AAA", 10, 95.0, unbooked=True)
    for why in ("its fill waits to be saved", "followed: booked when the sync sees it done"):
        engine._reconcile_open_trades()
        assert engine._reconcile_open_trades() == [] and engine.repo.get_trade(tid)["status"] == "OPEN", why
        stop.unbooked = False
    del engine.executor._stops[tid]                                         # not followed: the position check books it
    engine._reconcile_open_trades()
    [settled] = engine._reconcile_open_trades()
    assert (settled["reason"], engine.repo.get_trade(tid)["status"]) == ("stop", "CLOSED")


def test_a_record_over_the_broker_for_a_reason_its_own_fills_dont_explain_is_left_alone(engine):
    import datetime as dt

    from autotradebot.core.models import Fill

    tid = _open(engine, "AAPL", qty=10)
    engine.position_check.GRACE_S = engine.position_check.SETTLE_S = 0.0
    engine._refresh_account()
    engine._account.positions = [Position(symbol="AAPL", quantity=6, avg_price=100.0, market_price=101.0)]
    now, asked = dt.datetime.now(dt.timezone.utc), []
    engine._broker.get_fills = lambda symbol=None: asked.append(symbol) or [
        Fill(order_id="tws", symbol="AAPL", side=Side.SHORT, quantity=4, price=90.0, ts=now)]    # sold by hand in TWS
    engine._reconcile_open_trades()
    engine._reconcile_open_trades()
    assert engine.repo.get_trade(tid)["quantity"] == 10 and len(asked) == 1  # untouched, and the broker asked once
    assert engine.snapshot()["mismatches"]                                  # still reported for the owner to look at

    other = _open(engine, "MSFT", qty=10)                                   # an exit for it still working: its own booking
    engine._account.positions.append(Position(symbol="MSFT", quantity=6, avg_price=100.0, market_price=101.0))
    engine.executor.pending_exit_trade_ids = lambda: {other}
    engine._broker.get_fills = lambda symbol=None: [
        Fill(order_id="e2", symbol="MSFT", side=Side.SHORT, quantity=4, price=104.0, ts=now, tag=f"exit:{other}")]
    engine._refresh_account = lambda *a, **k: True
    engine._reconcile_open_trades()
    assert engine.repo.get_trade(other)["quantity"] == 10


def test_shares_without_a_record_are_listed_and_can_be_exited(engine):
    _open(engine, "MSFT", qty=5)
    engine._refresh_account()
    engine._account.positions = [Position(symbol="MSFT", quantity=20, avg_price=100.0, market_price=101.0),
                                 Position(symbol="AAPL", quantity=-7, avg_price=50.0, market_price=49.0),
                                 Position(symbol="NVDA", quantity=0, avg_price=10.0)]
    rows = {r["symbol"]: r for r in engine.untracked_positions()}
    assert set(rows) == {"MSFT", "AAPL"}
    assert (rows["MSFT"]["side"], rows["MSFT"]["qty"], rows["MSFT"]["recorded"], rows["MSFT"]["held"]) == ("LONG", 15, 5, 20)
    assert (rows["AAPL"]["side"], rows["AAPL"]["qty"], rows["AAPL"]["unrealized_pl"]) == ("SHORT", 7, 7.0)
    assert engine.snapshot()["untracked"] == list(rows.values())

    sent = []
    engine.executor.close_untracked = lambda symbol, side, qty: sent.append((symbol, side, qty)) or {"ok": True, "status": "FILLED"}
    r = engine.close_untracked("AAPL")
    assert r["ok"] and "7 AAPL shares" in r["note"] and sent == [("AAPL", "SHORT", 7.0)]
    assert not engine.close_untracked("NVDA")["ok"]

    engine._account.positions = [Position(symbol="MSFT", quantity=3, avg_price=100.0)]
    assert engine.untracked_positions() == []                               # fewer than recorded: a mismatch, not untracked


def test_shares_no_record_explains_are_said_once_after_two_minutes_of_the_regular_session():
    check = PositionCheck()
    trades = [{"symbol": "AAA", "side": "LONG", "quantity": 10}, {"symbol": "BBB", "side": "LONG", "quantity": 5},
              {"symbol": "FFF", "side": "LONG", "quantity": 8}]
    held = {"AAA": 10.0, "BBB": -5.0, "CCC": 20.0, "DDD": -3.0, "EEE": 7.0, "FFF": 4.0}

    def check_at(t, regular=True, account_age_s=0.0):
        return {d["symbol"]: d for d in check.drift("ibkr-paper", "your IBKR paper account", trades, held,
                                                    in_flight={"EEE"}, regular=regular, account_age_s=account_age_s,
                                                    connection_age_s=1e9, now=t)}

    assert check_at(0.0) == {} and check_at(119.0) == {}                     # seen, but not two minutes yet
    said = check_at(120.0)
    # AAA agrees, EEE has an order working, FFF holds fewer the same way round (the share-count warning's)
    assert set(said) == {"BBB", "CCC", "DDD"}
    assert said["BBB"]["urgent"] and "the other way round" in said["BBB"]["note"]       # short where the record is long
    assert said["DDD"]["urgent"] and said["DDD"]["note"].startswith("URGENT")           # short with no record
    assert not said["CCC"]["urgent"] and "20 shares long for 2 min with no open record" in said["CCC"]["note"]
    assert check_at(500.0) == {}                                             # said once
    held["CCC"] = 25.0                                                       # more of them: timed and said afresh
    assert check_at(510.0) == {} and set(check_at(630.0)) == {"CCC"}
    assert check_at(700.0, account_age_s=60.0) == {}                         # a stale account changes nothing

    assert check_at(800.0, regular=False) == {} and check_at(5000.0, regular=False) == {}   # after hours: not timed
    assert check_at(6000.0) == {} and set(check_at(6120.0)) == {"BBB", "CCC", "DDD"}      # the next session's own


def test_shares_the_records_dont_explain_are_logged_and_sent_to_the_dashboard_never_unwound(engine, monkeypatch,
                                                                                            caplog):
    import logging

    _open(engine, "BBB", qty=5)
    engine.position_check.SETTLE_S = engine.position_check.DRIFT_ALERT_S = 0.0
    monkeypatch.setattr(clock, "current_session", lambda ts=None: clock.Session.REGULAR)
    engine._refresh_account()
    engine._account.positions = [Position(symbol="BBB", quantity=5, avg_price=100.0),
                                 Position(symbol="AAPL", quantity=-7, avg_price=50.0)]
    heard, unwound = [], []
    monkeypatch.setattr(engine, "_publish", lambda topic, **p: heard.append((topic, p)))
    monkeypatch.setattr(engine.executor, "close_untracked", lambda *a, **k: unwound.append(a))
    with caplog.at_level(logging.WARNING, logger="autotradebot.engine.engine"):
        engine._reconcile_open_trades()
        engine._reconcile_open_trades()
    [alert] = [p for topic, p in heard if topic == "positions.drift"]        # once
    assert alert["urgent"] and [a["symbol"] for a in alert["alerts"]] == ["AAPL"]
    assert "URGENT - AAPL" in caplog.text and unwound == []


def test_shares_of_an_entry_whose_booking_keeps_failing_are_listed_and_said_not_hidden_as_in_flight(engine,
                                                                                                    monkeypatch):
    from autotradebot.execution.executor import _Pending

    play = _play("AAA")
    engine.executor._pending["9"] = _Pending("9", play, "entry", qty=10)    # filled at the broker...
    engine.executor._unbooked[f"entry:{play.id}"] = 3                       # ...and the database refused it three times
    engine.position_check.SETTLE_S = engine.position_check.DRIFT_ALERT_S = 0.0
    monkeypatch.setattr(clock, "current_session", lambda ts=None: clock.Session.REGULAR)
    engine._refresh_account()
    engine._account.positions = [Position(symbol="AAA", quantity=10, avg_price=100.0, market_price=101.0)]
    heard = []
    monkeypatch.setattr(engine, "_publish", lambda topic, **p: heard.append((topic, p)))
    assert [w["symbol"] for w in engine.working_entries()] == ["AAA"]       # Autopilot's caps still count it
    [row] = engine.untracked_positions()                                    # listed, with its own Exit
    assert (row["symbol"], row["side"], row["qty"]) == ("AAA", "LONG", 10)
    engine._reconcile_open_trades()
    engine._reconcile_open_trades()
    [alert] = [p for topic, p in heard if topic == "positions.drift"]
    assert [a["symbol"] for a in alert["alerts"]] == ["AAA"]

    del engine.executor._unbooked[f"entry:{play.id}"]                       # an entry still working: left alone
    assert engine.untracked_positions() == []


# ---------------------------------------------------------------- fixing a share count from its warning
class _FixAccount(_StopBroker):
    """An IBKR account for the share-count fix: what it holds and marks, the executions it reports, and
    stop orders that rest until a test fills them (test_native_stop)."""

    is_connected = True

    def __init__(self, held, mark=0.0):
        super().__init__({"AAA": held})
        self.fills, self.mark = [], mark

    def get_account(self):
        return Account(account_id="DU1", equity=50_000.0, cash=50_000.0, buying_power=100_000.0,
                       positions=[Position(symbol=s, quantity=q, avg_price=100.0, market_price=self.mark)
                                  for s, q in self.positions.items()])

    def get_fills(self, symbol=None):
        return [f for f in self.fills if not symbol or f.symbol == symbol]


def _mismatched(engine, held=40, mark=0.0):
    """A 100-share AAA record (entered at 100, stop 95, target 110) on an IBKR paper account holding ``held``."""
    broker = _FixAccount(held, mark)
    engine._broker, engine._venue = broker, "ibkr-paper"
    engine.executor.rebind(broker, venue="ibkr-paper")
    return broker, _open(engine, "AAA", venue="ibkr-paper", qty=100)


def _sold(tid, *parts, tag="stop"):
    """Executions of the record's own order (``tag``: stop / tgt / exit): (shares, price) each, a second apart."""
    now = dt.datetime.now(dt.timezone.utc)
    return [Fill(order_id="8", symbol="AAA", side=Side.SHORT, quantity=q, price=p, commission=0.5,
                 ts=now + dt.timedelta(seconds=i), tag=f"{tag}:{tid}") for i, (q, p) in enumerate(parts)]


def test_a_record_over_the_account_is_previewed_with_the_brokers_executions_of_the_missing_shares(engine):
    broker, tid = _mismatched(engine, held=40)
    now = dt.datetime.now(dt.timezone.utc)
    broker.fills = _sold(tid, (30, 96.0), (30, 95.0)) + [
        Fill(order_id="7", symbol="AAA", side=Side.LONG, quantity=100, price=100.0, ts=now, tag="play_x"),   # the entry
        Fill(order_id="9", symbol="AAA", side=Side.SHORT, quantity=5, price=90.0, ts=now, tag="exit:trd_other")]
    m = engine.mismatch_preview("AAA")
    assert (m["kind"], m["side"], m["recorded"], m["held"], m["missing"]) == ("fewer", "LONG", 100, 40, 60)
    assert [(r["qty"], r["price"], r["source"]) for r in m["executions"]] == [(30, 96.0, "stop"), (30, 95.0, "stop")]
    b = m["booking"]
    assert (b["qty"], b["price"], b["reason"], b["estimated"], b["commission"]) == (60, 95.5, "stop", False, 1.0)
    assert "its stop order" in b["basis"]
    assert m["actions"]["match"]["ok"] and m["actions"]["close"]["ok"]
    assert engine.repo.get_trade(tid)["quantity"] == 100                    # a preview changes nothing


def test_missing_shares_without_executions_are_estimated_at_the_last_price_and_it_says_so(engine):
    broker, tid = _mismatched(engine, held=40, mark=97.0)
    b = engine.mismatch_preview("AAA")["booking"]
    assert (b["price"], b["reason"], b["estimated"]) == (97.0, "closed-outside", True)
    assert "estimated at the last price" in b["basis"]
    broker.fills = _sold(tid, (20, 95.0))                                   # some are reported: those at their price
    b = engine.mismatch_preview("AAA")["booking"]
    assert b["price"] == pytest.approx((20 * 95.0 + 40 * 97.0) / 60, abs=1e-4) and b["reason"] == "closed-outside"
    broker.mark = 0.0                                                       # and nothing to estimate the rest at
    m = engine.mismatch_preview("AAA")
    assert m["booking"] is None and not m["actions"]["match"]["ok"] and "no price" in m["actions"]["match"]["reason"]


def test_shares_the_record_already_booked_off_today_arent_counted_again(engine):
    broker, tid = _mismatched(engine, held=50)
    engine.repo.reduce_trade(tid, 20, 110.0, exit_reason="target-1")        # the scale-out, booked when it filled
    broker.fills = _sold(tid, (20, 110.0), tag="tgt") + _sold(tid, (30, 94.0))
    broker.fills[-1].ts += dt.timedelta(seconds=5)                          # the stop filled after the target
    m = engine.mismatch_preview("AAA")
    assert m["missing"] == 30 and [(r["qty"], r["source"]) for r in m["executions"]] == [(30, "stop")]
    assert (m["booking"]["price"], m["booking"]["reason"]) == (94.0, "stop")


def test_a_fix_is_refused_with_its_reason_when_it_isnt_safe_or_isnt_the_fix(engine, monkeypatch):
    broker, tid = _mismatched(engine, held=40, mark=97.0)
    assert engine.mismatch_preview("AAA")["actions"]["match"]["ok"]
    engine.executor.pending_exit_trade_ids = lambda: {tid}                  # an exit for it is working
    assert "still working" in engine.mismatch_preview("AAA")["actions"]["match"]["reason"]
    del engine.executor.pending_exit_trade_ids
    broker.is_connected = False
    assert "isn't connected" in engine.mismatch_preview("AAA")["actions"]["close"]["reason"]
    broker.is_connected = True
    broker.positions["AAA"] = 100
    assert engine.mismatch_preview("AAA")["kind"] == "agree"
    broker.positions["AAA"] = 150                                           # more than the record: shares without one
    m = engine.mismatch_preview("AAA")
    assert m["kind"] == "more" and "Shares without a record" in m["actions"]["match"]["reason"]
    assert not engine.fix_mismatch("AAA", "match")["ok"] and engine.repo.get_trade(tid)["quantity"] == 100
    broker.positions["AAA"] = 40
    monkeypatch.setattr(Executor, "_session_now", staticmethod(lambda: clock.Session.CLOSED))
    actions = engine.mismatch_preview("AAA")["actions"]                     # after the close: the record can still match
    assert actions["match"]["ok"] and not actions["close"]["ok"] and "market is closed" in actions["close"]["reason"]
    assert broker.orders == []


def test_no_fix_books_shares_a_resting_stop_has_filled_while_it_still_works(engine):
    broker, tid = _mismatched(engine, held=100)
    engine.executor.sync_open_orders()                                      # the stop goes on for the 100
    oid = engine.executor.protective_stops()[0]["order_id"]
    broker.live[oid].filled_qty = 60                                        # it has sold 60 and still works
    broker.positions["AAA"] = 40
    reason = engine.mismatch_preview("AAA")["actions"]["match"]["reason"]
    assert "filled 60 shares" in reason and "still working" in reason       # it books them itself when it finishes


def test_match_books_the_missing_shares_off_the_record_and_the_stop_follows_the_record(engine):
    broker, tid = _mismatched(engine, held=40)
    broker.fills = _sold(tid, (30, 96.0), (30, 95.0))
    engine.position_check.mismatches = [{"symbol": "AAA", "recorded": 100.0, "held": 40.0, "records": 1, "note": "AAA"}]
    m = engine.mismatch_preview("AAA")
    r = engine.fix_mismatch("AAA", "match", expect={"recorded": m["recorded"], "held": m["held"]})
    assert r["ok"] and "Booked 60 AAA shares" in r["note"] and r["booked"]["reason"] == "stop"
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["quantity"], t["initial_quantity"]) == ("OPEN", 40, 100)
    assert t["banked_pl"] == pytest.approx(60 * (95.5 - 100.0) - 1.0)
    assert engine.snapshot()["mismatches"] == []                            # the warning goes with it
    engine.executor.sync_open_orders()                                      # the next pass: a stop for what the record holds
    assert [(s.quantity, s.stop_price) for s in broker.stops()] == [(40, 95.0)]
    assert engine.mismatch_preview("AAA")["kind"] == "agree"                # booked once


def test_close_matches_the_record_then_sells_the_rest_and_the_record_closes_when_it_fills(engine):
    broker, tid = _mismatched(engine, held=40, mark=97.0)
    r = engine.fix_mismatch("AAA", "close", expect={"recorded": 100, "held": 40})
    assert r["ok"] and "Exit sent for the rest" in r["note"]
    [out] = broker.exits()
    assert (out.side, out.quantity, out.client_tag) == (Side.SHORT, 40, f"exit:{tid}")
    assert engine.repo.get_trade(tid)["quantity"] == 40                     # the missing shares were booked first
    oid = r["exit"]["order_id"]
    broker.reports[oid] = OrderResult(order_id=oid, status="FILLED", symbol="AAA", submitted_qty=40, filled_qty=40,
                                      avg_fill_price=96.0)
    broker.positions.pop("AAA")
    engine.executor.sync_open_orders()
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["exit_price"], t["exit_reason"]) == ("CLOSED", 96.0, "manual")


def test_a_fix_is_refused_when_the_counts_changed_since_the_preview(engine):
    broker, tid = _mismatched(engine, held=40, mark=97.0)
    m = engine.mismatch_preview("AAA")
    broker.positions["AAA"] = 30                                            # more went while the preview was open
    r = engine.fix_mismatch("AAA", "close", expect={"recorded": m["recorded"], "held": m["held"]})
    assert not r["ok"] and r["changed"] and "30" in r["reason"]
    assert engine.repo.get_trade(tid)["quantity"] == 100 and broker.orders == []


def test_resetting_paper_deletes_the_simulators_open_records_only(engine):
    sim = _open(engine, "AAPL")
    other = _open(engine, "MSFT", venue="ibkr-paper")
    r = engine.reset_paper(50_000)
    assert r["ok"] and [x["id"] for x in r["removed"]] == [sim]
    assert engine.repo.get_trade(sim) is None and engine.repo.get_trade(other)
    assert engine._account.cash == pytest.approx(50_000)


def test_a_reset_to_no_real_balance_is_refused_before_anything_is_wiped(engine, monkeypatch):
    """The dialog's own minimum isn't enforced by the browser, and a balance that is no number left the account - and
    every push of it - unreadable until another reset."""
    tid = _open(engine, "AAPL")
    client, before = _client(engine, monkeypatch), engine.connections.simulator()._cash
    for cash in ("-5000", "0", "999.99", "100000001", "1e999", "NaN", '"x"', "[1]"):
        r = client.post("/api/paper/reset", content=f'{{"cash": {cash}}}', headers={"Content-Type": "application/json"})
        assert r.status_code == 400 and not r.json()["ok"] and "nothing was reset" in r.json()["reason"], cash
        assert engine.connections.simulator()._cash == before and engine.repo.get_trade(tid), cash
    assert client.get("/api/state").status_code == 200


def test_a_reset_takes_any_balance_from_a_thousand_dollars_or_the_one_in_the_config(engine, monkeypatch):
    client = _client(engine, monkeypatch)
    assert client.post("/api/paper/reset", json={"cash": 1000}).json()["cash"] == 1000
    assert client.post("/api/paper/reset", json={"cash": "250000"}).json()["cash"] == 250000
    monkeypatch.setattr(engine.settings.config.account, "paper_start_cash", 500.0)      # the owner's own choice
    assert client.post("/api/paper/reset", json={}).json()["cash"] == 500


def test_a_value_of_the_wrong_kind_is_refused_and_changes_nothing(engine, monkeypatch):
    client = _client(engine, monkeypatch)
    before = (engine.mode, engine.paper_platform, engine.filters, engine.scan_settings)
    for route, body in (
            ("/api/mode", '{"mode": 5}'), ("/api/mode", '{"mode": {"a": 1}}'),
            ("/api/filters", '{"sides": 5}'), ("/api/filters", '{"timeframes": true}'),
            ("/api/filters", '{"sectors": [1]}'),
            ("/api/settings", '{"cycle_minutes": 1e999}'), ("/api/settings", '{"movers": -Infinity}'),
            ("/api/journal/review", '{"session": 5}'), ("/api/journal/review", '{"session": [1]}'),
            ("/api/setup/secrets", '{"values": 5}'), ("/api/setup/secrets", '{"values": "x"}'),
            ("/api/setup/paper-platform", '{"paper_platform": [1]}')):
        r = client.post(route, content=body, headers={"Content-Type": "application/json"})
        assert r.status_code == 400 and (r.json().get("reason") or r.json()["detail"]), (route, body)
        assert (engine.mode, engine.paper_platform, engine.filters, engine.scan_settings) == before, (route, body)


def test_asking_for_more_trades_than_a_number_can_hold_is_answered(engine, monkeypatch):
    _open(engine, "AAPL")
    client = _client(engine, monkeypatch)
    assert len(client.get("/api/trades", params={"limit": "9" * 21}).json()["trades"]) == 1


def test_a_position_the_broker_gives_no_price_for_isnt_shown_as_a_total_loss(engine, monkeypatch):
    """IBKR sends a mark of 0, or none, for a stock it has no price for: nothing is known of the position's gain."""
    from autotradebot.engine import views

    held = [Position("AAA", 1000, 50.0, market_price=0.0), Position("T07", 10, 50.0, market_price=float("nan")),
            Position("T08", 10, 50.0, market_price=51.0)]
    account = Account(account_id="SIM", equity=100_000.0, cash=50_000.0, positions=held)
    rows = [(p["market_price"], p["unrealized_pl"]) for p in views.positions(account)]
    assert rows == [(None, None), (None, None), (51.0, 10.0)]
    [aaa, *_] = views.positions(account, {"AAA": (49.0, "2026-01-05T15:00:00+00:00")})
    assert (aaa["market_price"], aaa["unrealized_pl"]) == (49.0, -1000.0)   # the app's own price does

    tid = _open(engine, "AAA", qty=1000)
    monkeypatch.setattr(engine, "_account", account)
    at_broker = engine.trade_record(tid)["broker_position"]
    assert at_broker == {"quantity": 1000, "market_price": None, "unrealized_pl": None}


def test_the_automatic_exit_switch_says_when_there_is_no_open_trade_to_manage(engine):
    """A record can go, or close, while its row is still on the screen: nothing would be managed, so it isn't a yes."""
    tid = _open(engine, "AAPL")
    assert engine.set_trade_managed(tid, False)["ok"] and not engine.repo.get_trade(tid)["managed_exit"]
    assert engine.set_trade_managed(tid, True)["ok"] and engine.repo.get_trade(tid)["managed_exit"]
    engine.repo.close_trade(tid, exit_price=101.0, exit_reason="stop")
    closed = engine.set_trade_managed(tid, False)
    assert not closed["ok"] and "closed" in closed["reason"] and engine.repo.get_trade(tid)["managed_exit"]
    engine.repo.delete_trade(tid)
    gone = engine.set_trade_managed(tid, True)
    assert not gone["ok"] and "isn't in the records any more" in gone["reason"]


def test_a_trade_record_can_be_pulled_up_and_deleted(engine):
    tid = _open(engine, "AAPL")
    rec = engine.trade_record(tid)
    assert rec["trade"]["id"] == tid and rec["play"]["symbol"] == "AAPL"
    assert rec["on_current_venue"] and rec["venue_label"]
    assert isinstance(rec["fills"], list) and isinstance(rec["orders"], list)
    assert engine.repo.delete_trade(tid) and not engine.repo.delete_trade(tid)
    assert engine.trade_record(tid) is None


def test_the_history_and_a_record_show_a_position_taken_off_in_parts_whole(engine, monkeypatch):
    from fastapi.testclient import TestClient
    from autotradebot.server import security
    from autotradebot.server.app import create_app

    parted = _open(engine, "T01", qty=10)
    engine.repo.reduce_trade(parted, 4, 102.0)                              # 4 of the 10 off at the first target
    engine.repo.close_trade(parted, exit_price=101.0, exit_reason="stop")   # the other 6 at the stop
    whole = _open(engine, "T02", qty=5)
    engine.repo.close_trade(whole, exit_price=104.0, exit_reason="target")
    still = _open(engine, "T03", qty=8)

    monkeypatch.setattr(security, "ALLOWED_CLIENTS", security.ALLOWED_CLIENTS | {"testclient"})
    monkeypatch.setattr(security, "ALLOWED_HOSTS", security.ALLOWED_HOSTS | {"testserver"})
    app = create_app(lambda settings: None)
    app.state.engine = engine
    client = TestClient(app, headers={"X-ATB-Request": "1"})
    rows = {t["id"]: t for t in client.get("/api/trades?limit=10").json()["trades"]}
    shown = lambda t: (t["initial_quantity"], t["exit_avg_price"], t["exit_parts"], t["exit_price"])  # noqa: E731
    assert shown(rows[parted]) == (10, 101.4, 2, 101.0)          # the shares entered, the average, the last part's price
    assert shown(rows[whole]) == (5, 104.0, 1, 104.0)
    assert shown(rows[still]) == (8, None, 0, None)
    record = client.get(f"/api/trades/{parted}/record").json()["trade"]
    assert shown(record) == (10, 101.4, 2, 101.0)
    assert shown(client.get(f"/api/trades/{still}/record").json()["trade"]) == (8, None, 0, None)


# ---------------------------------------------------------------- trading capital
def _tight_play(symbol="NVDA"):
    # 0.50 of risk per share, so the position limits bind rather than the risk budget
    return Play(symbol=symbol, side=Side.LONG, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                timeframe=Timeframe.SWING, entry=100.0, stop=99.5, targets=[102.0])


def test_trading_capital_shrinks_what_the_bot_uses_not_the_account(engine):
    engine._refresh_account()
    value, risk = engine._account.equity, engine.settings.config.risk
    assert not engine.set_capital(value * 2)["ok"]                        # more than the account holds
    assert not engine.set_capital(-5)["ok"] and not engine.set_capital("lots")["ok"]

    r = engine.set_capital(20_000)
    assert r["ok"] and r["capital"]["limit"] == 20_000 and r["capital"]["effective"] == 20_000
    assert engine.runtime.read()["capital"] == {"paper": 20000.0}
    sizing = engine.sizing_account()
    assert sizing.equity == 20_000 and engine._account.equity == value     # the real account is untouched
    whole = size_play(_tight_play(), engine._account, risk)
    capped = size_play(_tight_play(), sizing, risk)
    assert capped.notional <= 20_000 * risk.max_position_pct_of_equity / 100 < whole.notional

    _open(engine, "MSFT", qty=190)                                         # 19,000 of it now invested
    left = size_play(_tight_play(), engine.sizing_account(), risk)
    assert left.notional <= 1_000 and "trading capital" in left.caps_hit
    assert engine.capital_state()["available"] == pytest.approx(1_000)

    assert engine.set_capital(None)["ok"] and engine.sizing_account() is engine._account
    assert engine.runtime.read()["capital"] == {}


def test_a_set_amount_and_cash_only_count_shares_the_account_holds_without_a_record(engine, monkeypatch):
    engine._refresh_account()
    assert engine.set_filters(timeframes=["SWING"])["ok"]                  # one kind: no day / swing split here
    held = [Position("AAA", 100, 95.0, market_price=100.0)]               # 10,000 the app has no record of
    engine._account = dataclasses.replace(engine._account, positions=held)
    monkeypatch.setattr(engine, "_refresh_account", lambda: True)          # keep this account
    assert engine.set_capital(20_000)["ok"]
    assert engine.sizing_account().raw["capital_room"] == pytest.approx(10_000)
    state = engine.capital_state()
    assert (state["invested"], state["available"], state["untracked"]) == (10_000, 10_000, 10_000)

    _open(engine, "AAA", qty=100)                                          # now it has a record: counted once
    _open(engine, "EEE", qty=50)                                           # booked before the next account read
    assert engine.sizing_account().raw["capital_room"] == pytest.approx(5_000)
    assert engine.capital_state()["untracked"] == 0

    held.append(Position("BBB", -50, 100.0, market_price=100.0))          # a 5,000 short with no record fills it
    play = _tight_play()
    engine.board.replace([play], None)
    pre = engine.assess_play(play.id)
    assert not pre["can_execute"] and "trading capital" in pre["order_preview"]["caps"]
    assert ("the trading capital is fully invested - no room for another position (that counts $5,000 in shares "
            "the account holds without a trade record)") in pre["reasons"]

    assert engine.set_capital(None, mode="cash")["ok"]                     # cash only: the account's value, less all of it
    assert engine.sizing_account().raw["capital_room"] == pytest.approx(engine._account.equity - 20_000)
    assert engine.set_capital(None, mode="margin")["ok"] and engine.sizing_account() is engine._account


def test_an_order_is_capped_at_a_slice_of_the_stocks_usual_volume_and_a_too_thin_stock_is_refused(engine, monkeypatch):
    engine._refresh_account()
    monkeypatch.setattr(engine.settings.config.risk, "max_adv_pct", 1.0)
    play = _tight_play("AAA")
    play.evidence["adv_shares"] = 2_000                                    # 1% of it: 20 shares
    thin = _tight_play("BBB")
    thin.evidence["adv_shares"] = 50                                       # 1% of it: half a share
    engine.board.replace([play, thin], None)
    pre = engine.assess_play(play.id)
    assert pre["order_preview"]["qty"] == 20
    assert "liquidity: 1% of its usual daily volume" in pre["order_preview"]["caps"]
    pre = engine.assess_play(thin.id)
    assert not pre["can_execute"] and pre["order_preview"]["qty"] == 0
    assert any(r.startswith("BBB is too thin to trade: it usually trades 50 shares a day") for r in pre["reasons"])
    assert "risk budget too small for one share" not in pre["order_preview"]["caps"]   # the cap did it, not the budget


# ---------------------------------------------------------------- the risk already open
def _wide_play(symbol, stop=80.0, timeframe=Timeframe.SWING):
    return Play(symbol=symbol, side=Side.LONG, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                timeframe=timeframe, entry=100.0, stop=stop, targets=[140.0])


def _hold(engine, play, qty, venue="paper"):
    engine.repo.record_play(play)
    return engine.repo.open_trade(play, 100.0, qty, venue)


def test_the_open_risk_counts_this_venues_trades_at_their_opening_stop_and_the_entries_still_working(
        engine, monkeypatch):
    moved = _hold(engine, _wide_play("AAA", stop=95.0), 10)                    # $50 at risk when it opened
    engine.repo.update_trade_risk(moved, stop_price=100.0)                     # trailed to break-even since
    _hold(engine, _wide_play("BBB", stop=90.0), 4)                             # $40
    _hold(engine, _wide_play("CCC", stop=90.0), 50, venue="ibkr-paper")        # parked on another venue
    leg = _wide_play("DDD", stop=50.0)
    leg.pair_id = "pair1"                                                      # a pair leg: no stop of its own
    _hold(engine, leg, 30)
    monkeypatch.setattr(engine, "working_entries", lambda: [
        {"symbol": "EEE", "timeframe": "INTRADAY", "qty": 5, "notional": 500.0, "risk": 15.0, "pair_leg": False},
        {"symbol": "FFF", "timeframe": "SWING", "qty": 9, "notional": 900.0, "risk": 450.0, "pair_leg": True}])
    assert engine.open_risk_usd() == pytest.approx(50.0 + 40.0 + 15.0)


def _pair_record(engine, pid, risk, status="OPEN", venue="paper", legs=()):
    """A pair trade on record, sized to risk ``risk``, with the ``legs`` of it that are held."""
    engine.repo.create_pair_trade({"id": pid, "pair": "AAA/BBB", "first": "AAA", "second": "BBB", "side": "LONG_SPREAD",
                                   "status": status, "venue": venue, "dollar_risk": risk})
    for symbol in legs:
        leg = _wide_play(symbol, stop=50.0)                                 # a placeholder: $1,500 on 30 shares
        leg.pair_id = pid
        _hold(engine, leg, 30, venue=venue)


def test_a_pair_counts_toward_the_open_risk_once_for_what_it_was_sized_to_risk(engine):
    _pair_record(engine, "entering", 300.0, status="ENTERING")                  # its legs' orders are working
    _pair_record(engine, "on", 200.0, legs=("AAA", "BBB"))
    _pair_record(engine, "half_off", 70.0, status="CLOSING", legs=("BBB",))
    _pair_record(engine, "unwinding", 5.0, status="FAILED", legs=("AAA",))      # its one leg is still to be closed
    _pair_record(engine, "gone", 4_000.0)                                       # both legs closed: nothing at risk
    _pair_record(engine, "elsewhere", 4_000.0, venue="ibkr-paper", legs=("AAA", "BBB"))
    _pair_record(engine, "failed", 4_000.0, status="FAILED")
    assert engine.open_risk_usd() == pytest.approx(300.0 + 200.0 + 70.0 + 5.0)


def test_a_pair_left_being_entered_is_settled_with_the_pairs_switched_off_too(engine, monkeypatch):
    """The app stopped between sending the legs and their fills, and pairs were switched off before the next start."""
    monkeypatch.setattr(engine.settings.config.pairs, "enabled", False)
    monkeypatch.setattr(engine.pairs, "refresh", lambda *a, **k: pytest.fail("the pairs desk is off"))
    monkeypatch.setattr(engine.pairs, "_exit_reason", lambda rec, prices, *a: (None, None, 0.0) if not prices else
                        pytest.fail("no pair is judged with the pairs off"))
    _pair_record(engine, "never_filled", 3_900.0, status="ENTERING")
    _pair_record(engine, "both_on", 200.0, status="ENTERING", legs=("AAA", "BBB"))
    assert engine.open_risk_usd() == pytest.approx(3_900.0 + 200.0)
    engine._pairs_pass()
    assert {p["id"]: p["status"] for p in engine.repo.pair_trades()} == {"never_filled": "FAILED", "both_on": "OPEN"}
    assert engine.open_risk_usd() == pytest.approx(200.0)


def test_a_half_entered_pairs_leg_is_closed_with_the_pairs_switched_off_however_often_that_is_refused(
        engine, monkeypatch):
    """One leg filled before the app stopped, and it starts before the open: IBKR takes no exit until then."""
    monkeypatch.setattr(engine.settings.config.pairs, "enabled", False)
    _pair_record(engine, "half_on", 300.0, status="ENTERING", legs=("AAA",))
    asked, later = [], [time.monotonic()]
    monkeypatch.setattr("autotradebot.pairs.desk.time", SimpleNamespace(monotonic=lambda: later[0]))
    monkeypatch.setattr(engine.executor, "close_trade", lambda tid, reason: asked.append((tid, reason)) or {
        "ok": False, "market_closed": True, "reason": "The market is closed."})
    [leg] = engine.repo.trades_for_pair("half_on")
    for _ in range(4):
        engine._pairs_pass()
        later[0] += engine.PAIRS_POLL_S
    assert asked == [(leg["id"], "pair-unwind")] * 4
    assert engine.repo.get_pair_trade("half_on")["status"] == "FAILED"
    assert engine.open_risk_usd() == pytest.approx(300.0)                       # still held: its risk still counts


def test_a_pair_being_closed_or_with_a_leg_gone_is_finished_with_the_pairs_switched_off(engine, monkeypatch):
    monkeypatch.setattr(engine.settings.config.pairs, "enabled", False)
    _pair_record(engine, "exiting", 200.0, status="CLOSING", legs=("AAA",))      # Exit pair: this leg's was refused
    _pair_record(engine, "broken", 200.0, legs=("BBB",))                         # the other leg was closed by hand
    _pair_record(engine, "whole", 200.0, legs=("AAA", "BBB"))
    legs = {t["id"]: t["pair_id"] for t in engine.repo.open_trades()}
    asked = []
    monkeypatch.setattr(engine.executor, "close_trade", lambda tid, reason: asked.append(legs[tid]) or {"ok": True})
    engine._pairs_pass()
    assert sorted(asked) == ["broken", "exiting"] and engine.repo.get_pair_trade("whole")["status"] == "OPEN"


def test_pairs_and_other_trades_together_stay_under_the_open_risk_ceiling(engine, monkeypatch):
    """Three pairs entered on the simulator with the risk of each turned up: each is given what the ones before it
    leave under the ceiling, and so is the next trade that isn't a pair."""
    from autotradebot.data.market_data import quote_from_price
    from autotradebot.pairs import desk
    from test_pair_desk import _closes, _model

    pairs, prices, frames = [("AAA", "AAB"), ("BBA", "BBB"), ("CCA", "CCB")], {}, {}
    for first, second in pairs:
        frames.update(_closes(first, second))
        frames[first]["close"] = 100.0 * (frames[first]["close"] / 100.0) ** 8     # a wide spread: 4% either side
        prices.update({first: 89.0, second: 50.0})                              # it has dropped: long it
    monkeypatch.setattr(desk.clock, "current_session", lambda *a: clock.Session.REGULAR)
    monkeypatch.setattr(engine.md, "daily_frame", frames.get)
    monkeypatch.setattr(engine, "_quotes", lambda symbols: {s: prices[s] for s in symbols})
    engine._broker._quote = lambda s: quote_from_price(s, prices[s])
    monkeypatch.setattr(engine.autopilot, "proof_missing", lambda *a: None)
    monkeypatch.setattr(engine.settings.config.risk, "max_position_pct_of_equity", 25.0)
    engine.pairs.models = [_model(first, second) for first, second in pairs]
    engine.set_filters(timeframes=["SWING"])
    assert engine.set_size_factor(3)["ok"]
    engine._refresh_account()
    ceiling = engine._account.equity * engine.settings.config.risk.max_open_risk_pct / 100.0

    out = [engine.enter_pair(f"{first}/{second}") for first, second in pairs]
    second, first = [p["dollar_risk"] for p in engine.repo.pair_trades(statuses=["OPEN"])]    # (newest first)
    assert first > 0.5 * ceiling and 0.0 < second <= ceiling - first
    assert [o["ok"] for o in out] == [True, True, False]                        # nothing left for the third
    assert engine.open_risk_usd() == pytest.approx(first + second)
    p = _wide_play("T04", stop=95.0)
    engine.board.replace([p])
    assert first + second + engine.assess_play(p.id)["order_preview"]["est_risk"] <= ceiling


def test_an_entry_booked_while_the_open_risk_is_read_counts_twice_never_not_at_all(engine, monkeypatch):
    play, booked = _wide_play("AAA", stop=95.0), []                          # 10 shares, $50 at its stop
    working = {"symbol": "AAA", "timeframe": "SWING", "qty": 10, "notional": 1000.0, "risk": 50.0, "pair_leg": False}
    real = engine.repo.open_trades

    def book():                                 # the order sync saves its record the moment after the first read
        if not booked:
            booked.append(_hold(engine, play, 10))

    def trades():
        out = real()
        book()
        return out

    def entries():
        out = [] if booked else [dict(working)]
        book()
        return out

    monkeypatch.setattr(engine.repo, "open_trades", trades)
    monkeypatch.setattr(engine, "working_entries", entries)
    assert engine.open_risk_usd() == pytest.approx(100.0)                     # working, then in the records


def test_a_new_play_is_sized_down_then_refused_as_the_open_risk_nears_its_ceiling(engine, monkeypatch):
    engine._refresh_account()
    risk = engine.settings.config.risk
    for name, value in (("max_risk_per_trade_pct", 1.0), ("max_open_risk_pct", 4.0),
                        ("max_position_pct_of_equity", 12.0)):
        monkeypatch.setattr(risk, name, value)
    monkeypatch.setattr(engine, "_play_risk_pct", lambda p: None)              # the configured 1%, not practice size
    assert engine.set_capital(20_000)["ok"]                                    # $200 a trade, $800 open at most
    play = _wide_play("AAA")                                                   # $20 a share at risk
    engine.board.replace([play], None)
    assert engine.assess_play(play.id)["order_preview"]["qty"] == 10           # nothing open: the risk budget decides

    _hold(engine, _wide_play("BBB", stop=50.0), 15)                            # $750 at risk: $50 left
    pre = engine.assess_play(play.id)
    assert pre["order_preview"]["qty"] == 2 and pre["order_preview"]["est_risk"] == 40.0
    assert "portfolio open-risk ceiling" in pre["order_preview"]["caps"]
    engine._size_plays([play])
    assert play.suggested_qty == 2                                             # the board's suggested size too

    monkeypatch.setattr(engine, "working_entries", lambda: [                   # an entry sent a moment ago: $10 left
        {"symbol": "CCC", "timeframe": "SWING", "qty": 2, "notional": 200.0, "risk": 40.0, "pair_leg": False}])
    pre = engine.assess_play(play.id)
    assert not pre["can_execute"] and pre["order_preview"]["qty"] == 0
    assert any(r.startswith("the open trades and working entries already risk $790 of the $800") for r in pre["reasons"])


def test_trading_capital_is_split_between_day_trades_and_swing_trades(engine):
    engine._refresh_account()
    risk = engine.settings.config.risk
    assert engine.day_trade_pct == 75.0                                    # the default: 75% day, 25% swing
    assert not engine.set_capital_split(120)["ok"] and not engine.set_capital_split("half")["ok"]
    assert engine.set_capital(40_000)["ok"]
    assert engine.sizing_account(Timeframe.INTRADAY).raw["capital_room"] == 30_000
    assert engine.sizing_account("SWING").raw["capital_room"] == 10_000
    assert engine.sizing_account().raw["capital_room"] == 40_000           # the whole trading capital, as before

    _open(engine, "MSFT", qty=90)                                          # a 9,000 swing position
    assert engine.sizing_account("SWING").raw["capital_room"] == 1_000
    assert engine.sizing_account("INTRADAY").raw["capital_room"] == 30_000
    capped = size_play(_tight_play(), engine.sizing_account("SWING"), risk)
    assert capped.notional <= 1_000 and "trading capital" in capped.caps_hit
    split = engine.capital_state()["split"]
    assert (split["day"]["limit"], split["swing"]["invested"], split["swing"]["available"]) == (30_000, 9_000, 1_000)

    r = engine.set_capital_split(50)
    assert r["ok"] and engine.runtime.read()["capital_split"] == {"day_pct": 50.0}
    assert engine.sizing_account("SWING").raw["capital_room"] == 11_000
    assert engine.set_capital(None, mode="cash")["ok"]                     # the whole account, cash only, still split
    whole = engine._account.equity
    assert engine.sizing_account("INTRADAY").raw["capital_room"] == pytest.approx(min(whole - 9_000, whole / 2))

    assert engine.set_capital(None, mode="margin")["ok"]                   # with margin: the buying power is split
    power = engine._account.buying_power
    assert engine.sizing_account("INTRADAY").raw["capital_room"] == pytest.approx(min(power, (9_000 + power) / 2))
    assert engine.set_filters(timeframes=["SWING"])["ok"]                  # swing trades only: they get all of it
    assert engine.sizing_account("SWING") is engine._account                # no limit and no split: the whole account
    split = engine.capital_state()["split"]
    assert (split["on"], split["day_pct"], split["set_pct"]) == (False, 0.0, 50.0)
    assert "both switched on" in engine.set_capital_split(60)["note"]
    assert engine.set_filters(timeframes=["INTRADAY", "SWING"])["ok"]      # both again: the split is back
    assert engine.capital_state()["split"]["on"] and engine.effective_day_pct() == 60.0


def test_capital_is_checked_and_shown_in_the_accounts_own_currency(engine, monkeypatch):
    cad = Account(account_id="DU1", equity=720_000.0, cash=720_000.0, buying_power=2_400_000.0,
                  base_currency="CAD", usd_per_base=0.72,
                  raw={"base": {"equity": 1_000_000.0, "cash": 1_000_000.0, "buying_power": 3_333_333.33}})
    engine._account = cad
    monkeypatch.setattr(engine, "_refresh_account", lambda: True)          # keep this account
    r = engine.set_capital(1_200_000)
    assert not r["ok"] and "CA$1,000,000" in r["reason"]
    r = engine.set_capital(500_000)
    assert r["ok"] and r["capital"]["currency"] == "CAD" and r["capital"]["account_value"] == 1_000_000
    assert engine.sizing_account().equity == pytest.approx(360_000)        # CA$500k in US dollars
    assert engine.snapshot()["account"]["base"]["equity"] == 1_000_000

    engine._account = dataclasses.replace(cad, equity=0.0, usd_per_base=0.0)
    assert not engine.set_capital(400_000)["ok"]                            # no rate, nothing to size with


def test_the_dashboard_lists_the_orders_working_at_the_broker(engine, monkeypatch):
    working = []
    monkeypatch.setattr(engine.executor.broker, "list_orders", lambda status=None: list(working))
    assert engine.active_orders(max_age_s=0)["orders"] == []

    working.append(OrderResult(order_id="1", status="WORKING", symbol="AAPL", submitted_qty=5, side=Side.LONG,
                               tag="play_waiting", order_type="LIMIT", limit_price=1.0))
    assert engine.active_orders()["orders"] == []       # the last answer is still fresh
    listed = engine.active_orders(max_age_s=0)
    assert listed["ok"]
    assert [(o["symbol"], o["purpose"], o["play_id"], o["limit_price"]) for o in listed["orders"]] == [
        ("AAPL", "entry", "play_waiting", 1.0)]


def test_a_working_entrys_countdowns_are_sent_with_it_but_never_pushed_on_their_own(engine, monkeypatch):
    """The browser counts down from the times sent with the order. The part-fill cut is worked out again at
    each look; that alone isn't a change to push."""
    from autotradebot.execution.executor import _Pending

    play = Play(symbol="AAA", side=Side.LONG, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                timeframe=Timeframe.INTRADAY, entry=100.0, stop=95.0, targets=[110.0])
    engine.executor._pending["1"] = _Pending("1", play, "entry", qty=5, submitted_at=dt.datetime.now(dt.timezone.utc),
                                             first_fill_at=time.monotonic())
    working = [OrderResult(order_id="1", status="WORKING", symbol="AAA", submitted_qty=5, filled_qty=2,
                           side=Side.LONG, tag=play.id, order_type="LIMIT", limit_price=100.0)]
    monkeypatch.setattr(engine.executor.broker, "list_orders", lambda status=None: list(working))
    heard = []
    monkeypatch.setattr(engine, "_publish", lambda topic, **payload: heard.append(topic))
    engine._refresh_orders()
    engine._refresh_orders()                                                # nothing the broker says has changed
    (order,) = engine.active_orders()["orders"]
    assert order["expires_at"] and order["cut_at"] and order["filled"] == 2
    assert heard.count("orders.updated") == 1


def test_a_countdown_that_starts_after_its_order_was_sent_is_pushed(engine, monkeypatch):
    """The orders loop can list a part-fill before the order sync notes its first fill, and an entry left
    working by an earlier run is listed before it is taken over. The cut, or the time-out, that follows
    changes nothing else about the order - it is still told to the browser, once."""
    from autotradebot.execution.executor import _Pending

    play = Play(symbol="AAA", side=Side.LONG, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                timeframe=Timeframe.INTRADAY, entry=100.0, stop=95.0, targets=[110.0])
    working = [OrderResult(order_id="1", status="WORKING", symbol="AAA", submitted_qty=5, filled_qty=0,
                           side=Side.LONG, tag=play.id, order_type="LIMIT", limit_price=100.0)]
    monkeypatch.setattr(engine.executor.broker, "list_orders", lambda status=None: list(working))
    sent = []
    monkeypatch.setattr(engine, "_publish", lambda topic, **payload: sent.append((topic, payload)))
    pushed = lambda: [p["orders"][0] for t, p in sent if t == "orders.updated"]   # noqa: E731

    engine._refresh_orders()                                                # not yet followed: no clock
    assert [(o["purpose"], o["expires_at"]) for o in pushed()] == [("entry", None)]
    engine.executor._pending["1"] = _Pending("1", play, "entry", qty=5, adopted=True,
                                             submitted_at=dt.datetime.now(dt.timezone.utc))
    engine._refresh_orders()                                                # taken over: its time-out starts
    assert len(pushed()) == 2 and pushed()[-1]["expires_at"] and pushed()[-1]["cut_at"] is None

    working[0] = dataclasses.replace(working[0], filled_qty=2)
    engine._refresh_orders()                                                # the fill, before the sync has noted it
    assert len(pushed()) == 3 and pushed()[-1]["filled"] == 2 and pushed()[-1]["cut_at"] is None
    engine.executor._pending["1"].first_fill_at = time.monotonic()          # the order sync notes it
    engine._refresh_orders()
    engine._refresh_orders()
    assert len(pushed()) == 4 and pushed()[-1]["cut_at"]


def test_the_session_review_keeps_each_trade_with_what_it_was_taken_on(engine):
    from autotradebot.util import clock

    today = clock.now_ny().date()
    assert not engine.review_session(today)["ok"]                          # nothing offered or traded yet
    tid = _open(engine, "AAPL")
    engine.repo.close_trade(tid, exit_price=103.0, exit_reason="target")
    out = engine.review_session(today)
    review = out["review"]
    assert out["ok"] and review["day"]["trades"] == 1 and abs(review["trades"][0]["r"] - 0.6) < 1e-9
    # the note says how many setups not taken were followed, and apart from them how many would have filled
    assert "0 of 0 day setups not taken followed on the candles (0 would have filled)" in out["note"]
    assert engine.journal_review(today)["session"] == today.isoformat()
    assert engine.journal_state()["days"][0]["session"] == today.isoformat()


def test_a_rebuild_without_ib_gateway_keeps_the_plays_not_taken_followed_before(engine):
    today = clock.now_ny().date()
    p = _play("AAA")
    p.timeframe = Timeframe.INTRADAY
    engine.repo.record_play(p)                                              # a day setup offered and not taken
    engine.repo.save_shadow_trades(today, [{"play_id": p.id, "symbol": "AAA", "side": "LONG", "strategy": p.strategy,
                                            "filled": True, "r": 1.5, "features": {}}])
    out = engine.review_session(today)                                      # IB Gateway is away: nothing is followed
    assert out["ok"] and out["review"]["shadows"]["note"]
    assert [(r["play_id"], r["r"]) for r in engine.repo.shadow_trades(today)] == [(p.id, 1.5)]


def test_the_session_review_covers_positions_opened_and_still_open(engine, monkeypatch):
    from autotradebot.core.models import Quote

    today = clock.now_ny().date()
    monkeypatch.setattr(clock, "session_date", lambda *a, **k: today)       # on a weekend too, today is the session reviewed
    _open(engine, "AAPL")                                                   # entered at 100 with its stop at 95, still open
    assert engine._review_marks(today, engine.repo.trades_opened_between(today, today)) == {}   # no price source: no mark
    engine.md.attach(fakes.FakeGateway(["AAPL"]))
    monkeypatch.setattr(engine.md, "quote", lambda s: Quote(symbol=s, bid=102.4, ask=102.6, last=102.5))
    out = engine.review_session(today)
    day, [row] = out["review"]["day"], out["review"]["opened"]
    assert out["ok"] and (day["trades"], day["opened"], day["still_open"], day["open_r"]) == (0, 1, 1, 0.5)
    assert (row["symbol"], row["mark"], row["open_r"], row["open_pl"]) == ("AAPL", 102.5, 0.5, 12.5)
    listed = engine.journal_state()["days"][0]
    assert (listed["trades"], listed["opened"], listed["open_r"]) == (0, 1, 0.5) and "1 positions opened" in out["note"]


def test_an_entry_never_chases_the_price_past_the_play(engine, monkeypatch):
    from autotradebot.core.models import Quote

    p = _play("AAPL")                                                       # entry 100, stop 95: 1R is 5
    p.suggested_qty = 10                                                    # as the order preview sized it
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    assert engine._chase_check(p, plan) is None                             # no price source: nothing to check
    engine._refresh_account()                                               # read first, as approve_play does
    from types import SimpleNamespace

    engine.md.attach(SimpleNamespace(quotes_from_bars=False, name="fake"))   # a live quote source
    tape = {"px": 100.5}
    monkeypatch.setattr(engine.md, "quote",
                        lambda s: Quote(symbol=s, bid=tape["px"] - 0.01, ask=tape["px"] + 0.01, last=tape["px"]))
    seen = {}
    # 0.1R past: priced off the quote - the ask (100.51), and 5 bps through it rounded up to the cent
    assert engine._chase_check(p, plan, seen) is None and plan["limit_price"] == 100.57
    assert seen["mid"] == 100.5 and seen["live"] and abs(seen["spread_bps"] - 1.99) < 0.01  # kept for the shortfall
    wide = Quote(symbol="AAPL", bid=100.0, ask=100.8, last=100.4)             # a spread of 0.16R of the risk
    monkeypatch.setattr(engine.md, "quote", lambda s: wide)
    assert "spread" in engine._chase_check(p, plan)
    monkeypatch.setattr(engine.md, "quote",
                        lambda s: Quote(symbol=s, bid=tape["px"] - 0.01, ask=tape["px"] + 0.01, last=tape["px"]))
    def dead(symbol):
        raise RuntimeError("no price")

    live_quote, seen = engine.md.quote, {}
    monkeypatch.setattr(engine.md, "quote", dead)                           # a price source that answers nothing
    assert "not entering blind" in engine._chase_check(p, plan, seen) and seen["unread"]
    monkeypatch.setattr(engine.md, "quote", lambda s: Quote(symbol=s, bid=100.4, ask=0.0, last=100.5))
    assert "no live ask" in engine._chase_check(p, plan, seen) and seen["unread"]     # what a buy pays isn't known
    monkeypatch.setattr(engine.md, "quote", lambda s: wide)
    assert "spread" in engine._chase_check(p, plan, seen) and not seen["unread"]      # read, and too wide: an answer
    monkeypatch.setattr(engine.md, "quote", live_quote)
    tape["px"] = 102.0                                                      # 0.4R past the entry: the R:R is gone
    assert "not chasing" in engine._chase_check(p, plan, seen) and not seen["unread"]
    assert engine._chase_check(p, plan)                                     # (without a record of the quote too)
    tape["px"], plan["limit_price"] = 99.0, 100.05                          # a pullback under the entry is no chase
    assert engine._chase_check(p, plan) is None and plan["limit_price"] == 100.05
    short = Play(symbol="MSFT", side=Side.SHORT, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                 timeframe=Timeframe.INTRADAY, entry=100.0, stop=105.0, targets=[90.0], suggested_qty=10)
    tape["px"] = 98.5                                                       # 0.3R below a short's entry
    assert "not chasing" in engine._chase_check(short, plan)
    tape["px"] = 99.5                                                       # a short crosses at the bid, 99.49
    assert engine._chase_check(short, plan) is None and plan["limit_price"] == 99.44


def _quoted(engine, monkeypatch, bid, ask, last):
    """A live quote source that answers one quote."""
    from types import SimpleNamespace

    from autotradebot.core.models import Quote

    engine.md.attach(SimpleNamespace(quotes_from_bars=False, name="fake"))
    monkeypatch.setattr(engine.md, "quote", lambda s: Quote(symbol=s, bid=bid, ask=ask, last=last))


def _limit_plan():
    return {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}


def test_a_crossing_entry_is_priced_off_the_ask_not_the_last_trade(engine, monkeypatch):
    engine._refresh_account()
    p = _play("T07")                                                        # entry 100, stop 95: 1R is 5
    p.suggested_qty = 10
    # the last trade printed near the bid: a limit 5 bps over it (100.46) would rest inside the spread and wait
    _quoted(engine, monkeypatch, bid=100.40, ask=100.60, last=100.41)
    plan, seen = _limit_plan(), {}
    assert engine._chase_check(p, plan, seen) is None
    assert plan["limit_price"] == 100.66 and plan["limit_price"] >= 100.60    # through the ask: it fills now
    assert seen["mid"] == 100.5                                             # the fill is still measured against the mid

    # the last trade under the entry while the ask is over it: the play's own limit (100.05) would rest under the ask
    _quoted(engine, monkeypatch, bid=99.98, ask=100.20, last=99.99)
    plan = _limit_plan()
    assert engine._chase_check(p, plan) is None and plan["limit_price"] == 100.26

    # a pullback - the ask at or under the entry: the play's own limit already crosses, and stays
    _quoted(engine, monkeypatch, bid=99.80, ask=99.90, last=99.85)
    plan = _limit_plan()
    assert engine._chase_check(p, plan) is None and plan["limit_price"] == 100.05


def test_a_locked_quote_has_both_sides_and_is_priced_off_them(engine, monkeypatch):
    engine._refresh_account()
    p = _play("T07")
    p.suggested_qty = 10
    _quoted(engine, monkeypatch, bid=100.50, ask=100.50, last=100.41)       # the bid meets the ask: a spread of zero
    plan, seen = _limit_plan(), {}
    assert engine._chase_check(p, plan, seen) is None
    assert plan["limit_price"] == 100.56                                    # 5 bps over the last trade would rest
    assert (seen["mid"], seen["spread_bps"]) == (100.5, 0.0)
    _quoted(engine, monkeypatch, bid=101.30, ask=101.30, last=101.20)       # and the run is the ask's: 0.26R, not 0.24
    assert "the ask (101.30) has run 0.26R past the entry" in engine._chase_check(p, _limit_plan())


def test_a_short_entry_is_priced_off_the_bid(engine, monkeypatch):
    engine._refresh_account()
    short = Play(symbol="T08", side=Side.SHORT, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                 timeframe=Timeframe.INTRADAY, entry=100.0, stop=105.0, targets=[90.0], suggested_qty=10)
    # the last trade printed at the ask: a limit 5 bps under it (99.65) would rest above the bid
    _quoted(engine, monkeypatch, bid=99.50, ask=99.70, last=99.70)
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 99.95, "order_session": "REGULAR"}
    assert engine._chase_check(short, plan) is None
    assert plan["limit_price"] == 99.45 and plan["limit_price"] <= 99.50      # through the bid


def test_the_chase_is_measured_where_the_entry_pays_and_the_limit_never_goes_beyond_it(engine, monkeypatch):
    engine._refresh_account()
    p = _play("T07")                                                        # entry 100, stop 95; the chase cap, 0.25R, is 101.25
    p.suggested_qty, p.targets = 10, [115.0]                                # (a target far enough to be worth 101.25)
    # the last trade is inside the cap, the ask is past it: crossing would pay 0.26R over the entry
    _quoted(engine, monkeypatch, bid=100.95, ask=101.30, last=101.00)
    plan = _limit_plan()
    why = engine._chase_check(p, plan)
    assert why == ("the ask (101.30) has run 0.26R past the entry 100.00 - not chasing (execution.max_chase_r 0.25)")
    assert plan["limit_price"] == 100.05                                    # a refusal re-prices nothing
    # the ask just inside the cap: 5 bps through it would be 101.30 - the limit stops at the cap, 101.25
    _quoted(engine, monkeypatch, bid=101.20, ask=101.24, last=101.22)
    plan = _limit_plan()
    assert engine._chase_check(p, plan) is None and plan["limit_price"] == 101.25
    short = Play(symbol="T08", side=Side.SHORT, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                 timeframe=Timeframe.INTRADAY, entry=100.0, stop=105.0, targets=[85.0], suggested_qty=10)
    _quoted(engine, monkeypatch, bid=98.70, ask=99.00, last=98.95)          # a short: the bid is 0.26R under its entry
    assert "the bid (98.70) has run 0.26R past the entry 100.00 - not chasing" in engine._chase_check(short, _limit_plan())
    _quoted(engine, monkeypatch, bid=98.76, ask=98.80, last=98.78)          # just inside: 98.71 would pass the cap, 98.75
    plan = _limit_plan()
    assert engine._chase_check(short, plan) is None and plan["limit_price"] == 98.75


@pytest.mark.parametrize("side, stop, target, last, limit", [
    (Side.LONG, 99.6, 105.0, 100.08, 100.10), (Side.SHORT, 100.4, 95.0, 99.92, 99.90),      # 5 bps on: 100.13, 99.87
    (Side.LONG, 95.0, 115.0, 100.50, 100.55)])                              # a stop wide enough: 5 bps, as before
def test_a_limit_priced_off_the_last_trade_goes_no_further_past_the_entry_either(
        engine, monkeypatch, side, stop, target, last, limit):
    """On delayed quotes. With a tight stop 5 bps are a good part of the risk, which would come on top of the cap."""
    engine._refresh_account()
    p = Play(symbol="T07", side=side, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
             timeframe=Timeframe.INTRADAY, entry=100.0, stop=stop, targets=[target], suggested_qty=10)
    _quoted(engine, monkeypatch, bid=last - 0.01, ask=last + 0.01, last=last)
    engine.md.attach(SimpleNamespace(quotes_from_bars=True, name="fake"))
    plan = _limit_plan()
    assert engine._chase_check(p, plan) is None and plan["limit_price"] == limit


def test_a_quote_missing_the_side_the_entry_doesnt_pay_is_priced_off_its_last_trade_as_before(engine, monkeypatch):
    engine._refresh_account()
    p = _play("T07")
    p.suggested_qty = 10
    _quoted(engine, monkeypatch, bid=0.0, ask=100.52, last=100.5)           # nobody bids: no spread to judge
    plan, seen = _limit_plan(), {}
    assert engine._chase_check(p, plan, seen) is None and plan["limit_price"] == 100.55
    assert seen["spread_bps"] is None and seen["bid"] is None and seen["ask"] == 100.52
    _quoted(engine, monkeypatch, bid=0.0, ask=102.1, last=102.0)            # ...and the run is the last trade's
    assert "the price (102.00) has run 0.40R past the entry" in engine._chase_check(p, _limit_plan())


def test_an_entry_whose_own_side_nobody_quotes_is_refused_on_live_data_and_no_made_up_price_kept(engine, monkeypatch):
    from autotradebot.brokers.ibkr_adapter import _quote_from_ticker

    def ibkr(bid, ask):                                                     # as IBKR sends it: NaN for no price
        tk = SimpleNamespace(bid=bid, ask=ask, last=100.5, close=99.0, volume=1000.0,
                             time=dt.datetime.now(dt.timezone.utc))
        monkeypatch.setattr(engine.md, "quote", lambda s: _quote_from_ticker(s, tk, "snapshot"))

    engine._refresh_account()
    engine.md.attach(SimpleNamespace(quotes_from_bars=False, name="fake"))
    p, nan = _play("T07"), float("nan")
    p.suggested_qty = 10
    short = Play(symbol="T08", side=Side.SHORT, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                 timeframe=Timeframe.INTRADAY, entry=101.0, stop=106.0, targets=[90.0], suggested_qty=10)

    ibkr(bid=100.40, ask=nan)                                               # limit-up, say: the offers are gone
    plan, seen = _limit_plan(), {}
    assert engine._chase_check(p, plan, seen) == (
        "there is no live ask for T07 right now (its last price is 100.50), so what this buy would pay isn't known - "
        "not entering blind")
    assert plan["limit_price"] == 100.05                                    # a refusal re-prices nothing
    assert (seen["bid"], seen["ask"], seen["spread_bps"], seen["mid"]) == (100.4, None, None, 100.5)
    assert engine._chase_check(short, {**_limit_plan(), "limit_price": 100.95}) is None   # a short sells to the bid

    ibkr(bid=nan, ask=100.60)
    why = engine._chase_check(short, {**_limit_plan(), "limit_price": 100.95})
    assert "there is no live bid for T08" in why and "what this short sale would get isn't known" in why

    ibkr(bid=100.40, ask=100.60)                                            # both sides quoted: priced off the ask
    plan = _limit_plan()
    assert engine._chase_check(p, plan) is None and plan["limit_price"] == 100.66


def test_an_entry_is_refused_on_live_data_when_only_a_candles_price_is_left(engine, monkeypatch):
    import pandas as pd

    def refused(symbol):
        raise RuntimeError("IBKR has no price for T07 (real-time data)")

    frame = pd.DataFrame({"open": [100.4], "high": [100.6], "low": [100.3], "close": [100.5], "volume": [1000.0]},
                         index=pd.DatetimeIndex([dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)]))
    source = SimpleNamespace(quotes_from_bars=False, name="fake", get_quote=refused,
                             history_many=lambda requests, con_ids=None, **kw: {s: frame for s in requests})
    engine._refresh_account()
    engine.md.attach(source)
    p = _play("T07")
    p.suggested_qty = 10
    seen = {}
    assert "there is no live ask for T07 right now" in engine._chase_check(p, _limit_plan(), seen)
    assert (seen["quote_source"], seen["bid"], seen["ask"], seen["spread_bps"]) == ("candle", None, None, None)
    source.quotes_from_bars = True                                          # delayed data has only candles, as before
    plan = _limit_plan()
    assert engine._chase_check(p, plan) is None and plan["limit_price"] == 100.55


def test_on_delayed_data_an_entry_is_priced_off_the_last_trade_as_before(engine, monkeypatch):
    from types import SimpleNamespace

    from autotradebot.core.models import Quote

    engine._refresh_account()
    p = _play("T07")
    p.suggested_qty = 10
    engine.md.attach(SimpleNamespace(quotes_from_bars=True, name="fake"))     # delayed: its bid and ask are as old
    monkeypatch.setattr(engine.md, "quote", lambda s: Quote(symbol=s, bid=100.40, ask=101.60, last=100.50))
    plan, seen = _limit_plan(), {}
    assert engine._chase_check(p, plan, seen) is None and not seen["live"]
    assert plan["limit_price"] == 100.55                                    # 5 bps over the last trade, not the ask


def test_with_the_chase_check_off_nothing_is_re_priced(engine, monkeypatch):
    engine._refresh_account()
    p = _play("T07")
    p.suggested_qty = 10
    monkeypatch.setattr(engine.settings.config.execution, "max_chase_r", 0.0)
    _quoted(engine, monkeypatch, bid=100.40, ask=100.60, last=100.41)
    plan = _limit_plan()
    assert engine._chase_check(p, plan) is None and plan["limit_price"] == 100.05   # no cap to price within


def _live_tape(engine, monkeypatch, px):
    """A live quote source whose price a test sets in ``tape["px"]``, a cent either side for the bid and ask. A
    re-priced limit comes off the side the entry crosses: a buy at 100.98 meets the ask at 100.99 and is limited
    5 bps through it, rounded up to the cent - 101.05; a short at 99.01 meets the bid at 99.00 - 98.95."""
    from autotradebot.core.models import Quote

    engine.md.attach(SimpleNamespace(quotes_from_bars=False, name="fake"))
    tape = {"px": px}
    monkeypatch.setattr(engine.md, "quote",
                        lambda s: Quote(symbol=s, bid=tape["px"] - 0.01, ask=tape["px"] + 0.01, last=tape["px"]))
    return tape


def _plain_sizing(engine, monkeypatch):
    """Sizing at the configured 1% risk on the $100,000 simulator account, with no strategy record to lower it."""
    engine._refresh_account()
    monkeypatch.setattr(engine, "_play_risk_pct", lambda p: None)
    monkeypatch.setattr(engine, "strategy_risk_why", lambda key: None)


def test_the_last_look_refuses_a_setup_already_through_its_stop(engine, monkeypatch):
    p = _play("T07")                                                        # long: entry 100, stop 95
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    tape, seen = _live_tape(engine, monkeypatch, 94.5), {}
    assert "the setup is void" in engine._chase_check(p, plan, seen)       # a pullback this deep is the move failing
    assert seen["mid"] == 94.5 and plan["limit_price"] == 100.05            # the quote is still kept; nothing re-priced
    tape["px"] = 95.0
    assert "already through the stop 95.00" in engine._chase_check(p, plan)   # at the stop is through it
    tape["px"] = 95.5
    assert engine._chase_check(p, plan) is None                             # above it: a pullback, still a setup
    short = _play("T08", side=Side.SHORT)
    short.stop = 105.0
    tape["px"] = 105.2
    assert "the setup is void" in engine._chase_check(short, plan)


def test_a_re_priced_entry_is_sized_again_at_its_limit(engine, monkeypatch):
    _plain_sizing(engine, monkeypatch)
    p = _play("T07")
    p.targets = [112.0]                                                     # entry 100, stop 95, target 112
    engine.board.replace([p])
    assert engine.assess_play(p.id)["order_preview"]["qty"] == 120          # the 12% per-position cap at 100
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    _live_tape(engine, monkeypatch, 100.98)                                  # 0.2R past the entry
    assert engine._chase_check(p, plan) is None and plan["limit_price"] == 101.05
    # at 101.05 the stop is 6.05 away and the cap buys fewer shares: 118, risking 713.90 for 11,923.90
    assert (p.suggested_qty, p.dollar_risk, p.notional, p.risk_per_share) == (118, 713.9, 11923.9, 6.05)
    assert p.entry == 100.0                                                 # the play's own levels stay


def test_a_re_priced_entry_that_sizes_to_nothing_is_refused(engine, monkeypatch):
    _plain_sizing(engine, monkeypatch)
    monkeypatch.setattr(engine.settings.config.risk, "max_position_pct_of_equity", 0.1005)   # $100.50 a position
    p = _play("T07")
    p.targets = [112.0]
    engine.board.replace([p])
    assert engine.assess_play(p.id)["order_preview"]["qty"] == 1            # one share at 100
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    _live_tape(engine, monkeypatch, 100.98)
    why = engine._chase_check(p, plan)
    assert "re-priced to 101.05, the position sizes to nothing" in why and "max position % of equity" in why
    assert p.suggested_qty == 1 and plan["limit_price"] == 100.05           # a refusal leaves the play and the plan


def test_a_re_priced_entry_is_held_to_the_reward_risk_floor_it_was_judged_by(engine, monkeypatch):
    _plain_sizing(engine, monkeypatch)
    assert (engine.autopilot.min_reward_risk, engine.settings.config.risk.min_reward_risk) == (2.0, 1.5)
    p = _play("T07")
    p.targets = [112.0]                                                     # 2.4 from the entry
    engine.board.replace([p])
    engine.assess_play(p.id)
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    _live_tape(engine, monkeypatch, 100.98)                                 # it pays 100.99: 11.01 / 5.99 = 1.84
    why = engine._chase_check(p, plan, operator="autopilot")
    assert why == ("at the ask of 100.99, the entry's reward:risk to the first target 112.00 is only 1.84 - below "
                   "Autopilot's minimum of 2 (autopilot.min_reward_risk)")
    assert p.suggested_qty == 120 and plan["limit_price"] == 100.05         # refused before anything changed
    assert engine._chase_check(p, plan) is None                             # a click: risk.min_reward_risk, 1.5
    p.targets = [109.9]                                                     # (109.9 - 100.99) / 5.99 = 1.49
    plan["limit_price"] = 100.05
    assert "below the minimum of 1.5 (risk.min_reward_risk)" in engine._chase_check(p, plan)


@pytest.mark.parametrize("side, stop, target, sent", [("LONG", 99.0, 101.60, True), ("LONG", 99.0, 101.55, False),
                                                      ("SHORT", 101.0, 98.40, True), ("SHORT", 101.0, 98.45, False)])
def test_a_re_priced_entrys_reward_risk_is_judged_at_the_price_it_pays_and_its_size_at_its_limit(
        engine, monkeypatch, side, stop, target, sent):
    _plain_sizing(engine, monkeypatch)
    p = Play(symbol="T07", side=Side[side], strategy="gap_and_go", kind=StrategyKind.TECHNICAL,
             timeframe=Timeframe.INTRADAY, entry=100.0, stop=stop, targets=[target])
    engine.board.replace([p])
    engine.assess_play(p.id)
    previewed = p.suggested_qty
    # 0.04R past the entry on the side it pays: 1.60R there is exactly the floor of 1.5, 1.55R is 1.45
    if side == "LONG":
        _quoted(engine, monkeypatch, bid=100.02, ask=100.04, last=100.03)
        limit, pays = 100.10, "at the ask of 100.04"                        # at the limit the first would be 1.36
    else:
        _quoted(engine, monkeypatch, bid=99.96, ask=99.98, last=99.97)
        limit, pays = 99.91, "at the bid of 99.96"
    plan = {**_limit_plan(), "limit_price": 100.05 if side == "LONG" else 99.95}
    why = engine._chase_check(p, plan)
    if sent:
        assert why is None and plan["limit_price"] == limit
        assert p.risk_per_share == pytest.approx(abs(limit - stop)) and 0 < p.suggested_qty <= previewed
    else:
        assert f"{pays}, the entry's reward:risk to the first target {target:.2f} is only 1.45 - below" in why


def test_on_delayed_data_a_re_priced_entrys_reward_risk_is_judged_at_its_limit_as_before(engine, monkeypatch):
    from autotradebot.core.models import Quote

    _plain_sizing(engine, monkeypatch)
    p = Play(symbol="T07", side=Side.LONG, strategy="gap_and_go", kind=StrategyKind.TECHNICAL,
             timeframe=Timeframe.INTRADAY, entry=100.0, stop=99.0, targets=[101.60])
    engine.board.replace([p])
    engine.assess_play(p.id)
    engine.md.attach(SimpleNamespace(quotes_from_bars=True, name="fake"))
    monkeypatch.setattr(engine.md, "quote", lambda s: Quote(symbol=s, bid=100.02, ask=100.04, last=100.04))
    # what it will pay isn't known: 100.09 is all that is sure, and 1.51 / 1.09 is under the floor
    why = engine._chase_check(p, _limit_plan())
    assert "re-priced to 100.09, the entry's reward:risk to the first target 101.60 is only 1.39" in why


def test_an_approval_sends_the_size_re_priced_at_the_last_look_and_says_so(engine, monkeypatch):
    _plain_sizing(engine, monkeypatch)
    p, auto = _play("T07"), _play("T08")
    p.targets = auto.targets = [112.0]
    p.suggested_qty = auto.suggested_qty = 120                              # as the order preview sized them
    engine.board.replace([p, auto])
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    monkeypatch.setattr(engine, "assess_play", lambda pid: {"ok": True, "can_execute": True, "reasons": [],
                                                            "order_plan": dict(plan)})
    sent = []

    def execute(play, account, **kw):
        sent.append((play.symbol, play.suggested_qty, kw["plan"]["limit_price"]))
        return {"ok": True, "status": "SUBMITTED"}

    monkeypatch.setattr(engine.executor, "execute_play", execute)
    _live_tape(engine, monkeypatch, 100.98)
    out = engine.approve_play(p.id)
    assert out["ok"] and (out["qty"], out["est_risk"]) == (118, 713.9)
    assert sent == [("T07", 118, 101.05)]
    refused = engine.approve_play(auto.id, operator="autopilot")           # Autopilot's floor is 2: 1.81 is short of it
    assert not refused["ok"] and "Autopilot's minimum of 2" in refused["reason"] and len(sent) == 1


def test_a_last_look_with_the_broker_gone_is_no_answer_about_the_play(engine, monkeypatch):
    _plain_sizing(engine, monkeypatch)
    p = _play("T07")
    p.targets, p.suggested_qty = [112.0], 120
    engine.board.replace([p])
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    monkeypatch.setattr(engine, "assess_play", lambda pid: {"ok": True, "can_execute": True, "reasons": [],
                                                            "order_plan": dict(plan)})
    _live_tape(engine, monkeypatch, 104.0)
    out = engine.approve_play(p.id, operator="autopilot")
    assert not out["ok"] and "not chasing" in out["reason"] and not out.get("transient")

    def gone(symbol):
        raise RuntimeError("IBKR not connected")

    monkeypatch.setattr(engine.md, "quote", gone)
    out = engine.approve_play(p.id, operator="autopilot")                    # connected, and no price: that is final
    assert not out["ok"] and "not entering blind" in out["reason"] and not out.get("transient")
    monkeypatch.setattr(type(engine._broker), "is_connected", property(lambda self: False))
    out = engine.approve_play(p.id, operator="autopilot")
    assert not out["ok"] and "not entering blind" in out["reason"] and out["transient"]


def _drawn(engine, p):
    """The order as the detail panel draws it from an assessment - what its Execute sends along."""
    a = engine.assess_play(p.id)
    return {"entry": a["play"]["entry"], "stop": a["play"]["stop"], "target": a["play"]["targets"][0],
            "qty": a["order_preview"]["qty"]}


def _entries_go_out(engine, monkeypatch):
    """The real assessment and sizing whatever the clock says, and the entries sent as (symbol, shares, stop)."""
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    assess, sent = engine.assess_play, []
    monkeypatch.setattr(engine, "assess_play", lambda pid: {**assess(pid), "can_execute": True, "reasons": [],
                                                            "order_plan": dict(plan)})
    monkeypatch.setattr(engine.executor, "execute_play", lambda play, account, **kw: sent.append(
        (play.symbol, play.suggested_qty, play.stop)) or {"ok": True, "status": "SUBMITTED"})
    return sent


@pytest.mark.parametrize("stop, targets, said", [(90.0, [120.0], "the stop is now 90.00, not the 95.00 shown"),
                                                 (95.0, [108.0], "the target is now 108.00, not the 110.00 shown")])
def test_a_click_on_an_order_a_scan_has_changed_since_is_refused(engine, monkeypatch, stop, targets, said):
    """A scan that finds the setup again keeps the play's id and writes its new prices: the panel may still show the
    old ones, and what it shows is what the click agreed to."""
    _plain_sizing(engine, monkeypatch)
    sent = _entries_go_out(engine, monkeypatch)
    p = _play("T07")                                                        # entry 100, stop 95, target 110
    engine.board.replace([p])
    shown = _drawn(engine, p)
    again = _play("T07")
    again.stop, again.targets = stop, targets
    engine.board.replace([again])
    assert again.id == p.id                                                 # the same play to the screen
    out = engine.approve_play(p.id, shown=shown)
    assert not out["ok"] and out["changed"] and said in out["reason"] and "Look again" in out["reason"]
    assert sent == [] and engine.board.get(p.id).status.value == "PROPOSED"   # still on offer
    assert engine.approve_play(p.id, shown=_drawn(engine, p))["ok"]         # looked at again: it goes
    assert [(s, at) for s, _, at in sent] == [("T07", stop)]


def test_a_click_is_refused_when_the_order_now_risks_much_more_than_was_shown(engine, monkeypatch):
    _plain_sizing(engine, monkeypatch)
    sent = _entries_go_out(engine, monkeypatch)
    p = _play("T07")
    engine.board.replace([p])
    shown = _drawn(engine, p)
    assert shown["qty"] == 120                                              # $600 of risk at $5 a share
    out = engine.approve_play(p.id, shown={**shown, "qty": 100})            # $500 shown: a fifth more now
    assert not out["ok"] and out["changed"] and sent == []
    assert "it now risks $600, not the $500 shown" in out["reason"] and "Look again" in out["reason"]
    # $550 shown and a stop that moved by less than the screen can show: the account and the candles moved a little
    assert engine.approve_play(p.id, shown={**shown, "qty": 110, "stop": 95.0004})["ok"]
    assert sent == [("T07", 120, 95.0)]


def test_a_price_that_is_no_number_never_passes_for_the_one_shown(engine, monkeypatch):
    _plain_sizing(engine, monkeypatch)
    sent = _entries_go_out(engine, monkeypatch)
    p = _play("T07")
    engine.board.replace([p])
    shown, nan = _drawn(engine, p), float("nan")
    for wrong in ({"stop": nan}, {"target": None}, {"entry": nan}, {"qty": nan}, {"qty": 0}):
        assert engine.approve_play(p.id, shown={**shown, **wrong})["changed"], wrong
    assert sent == []


def _client(engine, monkeypatch):
    """The dashboard's requests to this engine: an error in a handler comes back as a 500, as the page would see it."""
    from fastapi.testclient import TestClient
    from autotradebot.server import security
    from autotradebot.server.app import create_app

    monkeypatch.setattr(security, "ALLOWED_CLIENTS", security.ALLOWED_CLIENTS | {"testclient"})
    monkeypatch.setattr(security, "ALLOWED_HOSTS", security.ALLOWED_HOSTS | {"testserver"})
    app = create_app(lambda settings: None)
    app.state.engine = engine
    return TestClient(app, headers={"X-ATB-Request": "1"}, raise_server_exceptions=False)


def test_a_click_that_would_buy_many_more_shares_than_shown_is_refused(engine, monkeypatch):
    """A scan that moves the entry alone, nearer the stop, leaves no more at risk - with far more shares."""
    _plain_sizing(engine, monkeypatch)
    monkeypatch.setattr(engine.settings.config.risk, "max_position_pct_of_equity", 40.0)
    sent = _entries_go_out(engine, monkeypatch)
    p, again = _play("T07"), _play("T07")
    p.stop, p.targets = 90.0, [130.0]                                       # 100 shares, $1,000 at the stop
    again.entry, again.stop, again.targets = 97.0, 90.0, [130.0]
    engine.board.replace([p])
    shown = _drawn(engine, p)
    engine.board.replace([again])
    out = engine.approve_play(p.id, shown=shown)
    assert out["changed"] and not sent and "it is now for 142 shares, not the 100 shown" in out["reason"]
    assert engine.approve_play(p.id, shown=_drawn(engine, p))["ok"] and sent[-1][1] == 142       # looked at again


def test_the_approve_route_hands_the_engine_the_order_the_page_drew(engine, monkeypatch):
    _plain_sizing(engine, monkeypatch)
    sent = _entries_go_out(engine, monkeypatch)
    client = _client(engine, monkeypatch)
    p, bare = _play("T07"), _play("T08")
    engine.board.replace([p, bare])
    shown = _drawn(engine, p)
    refused = client.post(f"/api/plays/{p.id}/approve", json={**shown, "stop": 96.0})
    assert refused.status_code == 400 and refused.json()["changed"] and sent == []
    unread = client.post(f"/api/plays/{p.id}/approve", json={**shown, "stop": "low"})
    assert unread.status_code == 400 and unread.json()["detail"] == "stop must be a number" and sent == []
    assert client.post(f"/api/plays/{p.id}/approve", json=shown).json()["ok"]
    assert client.post(f"/api/plays/{bare.id}/approve").json()["ok"]        # a script that sends no body
    assert [s for s, _, _ in sent] == ["T07", "T08"]


def test_an_approval_that_says_nothing_of_what_it_was_shown_goes_out_as_before(engine, monkeypatch):
    _plain_sizing(engine, monkeypatch)
    sent = _entries_go_out(engine, monkeypatch)
    p, auto = _play("T07"), _play("T08")
    engine.board.replace([p, auto])
    assert engine.approve_play(p.id)["ok"] and engine.approve_play(auto.id, operator="autopilot")["ok"]
    assert [s for s, _, _ in sent] == ["T07", "T08"]


def test_an_entry_keeps_how_it_was_sized_and_which_limit_decided_it(engine, monkeypatch):
    _plain_sizing(engine, monkeypatch)
    assert engine.set_size_factor(1.5)["ok"]
    p, repriced = _play("T07"), _play("T08")
    p.targets = repriced.targets = [112.0]                                  # entry 100, stop 95, target 112
    engine.board.replace([p, repriced])
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    assess = engine.assess_play                                             # its real sizing, whatever the clock says
    monkeypatch.setattr(engine, "assess_play", lambda pid: {**assess(pid), "can_execute": True, "reasons": [],
                                                            "order_plan": dict(plan)})
    sent = {}

    def execute(play, account, **kw):
        sent[play.symbol] = kw["context"]
        return {"ok": True, "status": "SUBMITTED"}

    monkeypatch.setattr(engine.executor, "execute_play", execute)
    assert engine.approve_play(p.id)["ok"]                                  # no price source: sent as previewed
    sizing = p.evidence["at_entry"]["sizing"]
    # 1.5% of $100,000 is $1,500 of risk, 300 shares at $5 a share; the 12% per-position cap allows 120 at 100
    assert (sizing["qty"], sizing["est_risk"], sizing["size_factor"], sizing["decided_by"]) == (120, 600.0, 1.5,
                                                                                               "per_position")
    assert sizing["limits"]["risk_budget"] == {"pct": 1.5, "size_factor": 1.5, "usd": 1500.0, "shares": 300}
    assert sizing["limits"]["per_position"] == {"pct": 12.0, "usd": 12000.0, "shares": 120}
    assert "max position % of equity" in sizing["caps"] and "repriced_to" not in sizing
    assert sent["T07"]["sizing"] == sizing                                  # the trade's own record
    assert engine.repo.get_play(p.id)["evidence"]["at_entry"]["sizing"] == sizing

    _live_tape(engine, monkeypatch, 100.98)                                  # re-priced to 101.05 and sized again there
    assert engine.approve_play(repriced.id)["ok"]
    again = repriced.evidence["at_entry"]["sizing"]
    assert (again["qty"], again["est_risk"], again["repriced_to"], again["decided_by"]) == (118, 713.9, 101.05,
                                                                                          "per_position")
    assert again["limits"]["per_position"]["shares"] == 118 and sent["T08"]["sizing"] == again


def test_a_re_priced_entry_never_sends_more_shares_than_the_preview_sized(engine, monkeypatch):
    """A short re-priced under its entry: every dollar cap buys more at the lower price, but the order carries no
    more shares than the preview showed - what a click confirmed and Autopilot's checks were made on."""
    _plain_sizing(engine, monkeypatch)
    short = _play("T09", side=Side.SHORT)
    short.stop, short.targets = 105.0, [88.0]                               # entry 100, stop 105, target 88
    engine.board.replace([short])
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 99.95, "order_session": "REGULAR"}
    assess = engine.assess_play                                             # its real sizing, whatever the clock says
    monkeypatch.setattr(engine, "assess_play", lambda pid: {**assess(pid), "can_execute": True, "reasons": [],
                                                            "order_plan": dict(plan)})
    sent = {}

    def execute(play, account, **kw):
        sent.update(qty=play.suggested_qty, limit=kw["plan"]["limit_price"], sizing=kw["context"]["sizing"])
        return {"ok": True, "status": "SUBMITTED"}

    monkeypatch.setattr(engine.executor, "execute_play", execute)
    assert assess(short.id)["order_preview"]["qty"] == 120                  # the 12% per-position cap at 100
    _live_tape(engine, monkeypatch, 99.01)                                  # 0.2R in the short's favour: 98.95
    out = engine.approve_play(short.id)
    # at 98.95 the cap would buy 121; the preview's 120 go, each risking the 6.05 to the stop
    assert out["ok"] and (out["qty"], out["est_risk"]) == (120, 726.0)
    assert (sent["qty"], sent["limit"]) == (120, 98.95) and (short.dollar_risk, short.notional) == (726.0, 11874.0)
    sizing = sent["sizing"]
    assert (sizing["qty"], sizing["est_risk"], sizing["est_cost"], sizing["decided_by"], sizing["repriced_to"]) == (
        120, 726.0, 11874.0, "preview", 98.95)
    assert sizing["limits"]["preview"] == {"shares": 120} and sizing["limits"]["per_position"]["shares"] == 121


def test_a_re_priced_autopilot_entry_is_held_to_the_engines_floor_when_its_own_is_lower(engine, monkeypatch):
    _plain_sizing(engine, monkeypatch)
    monkeypatch.setattr(engine.autopilot, "min_reward_risk", 1.0)          # under risk.min_reward_risk, 1.5
    p = _play("T07")                                                        # entry 100, stop 95
    p.targets = [109.9]                                                     # 1.98 from the entry
    engine.board.replace([p])
    engine.assess_play(p.id)
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    _live_tape(engine, monkeypatch, 100.98)                                 # it pays 100.99: 8.91 / 5.99 = 1.49
    assert engine._chase_check(p, plan, operator="autopilot") == (
        "at the ask of 100.99, the entry's reward:risk to the first target 109.90 is only 1.49 - below the minimum "
        "of 1.5 (risk.min_reward_risk)")                                    # the floor assess_play held it to too
    assert p.suggested_qty == 120 and plan["limit_price"] == 100.05


def test_a_re_priced_entry_still_working_counts_its_risk_and_cost_at_its_limit(engine, monkeypatch):
    from autotradebot.execution.executor import _Pending

    _plain_sizing(engine, monkeypatch)
    p = _play("T07")
    p.targets = [112.0]
    engine.board.replace([p])
    engine.assess_play(p.id)
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    _live_tape(engine, monkeypatch, 100.98)
    assert engine._chase_check(p, plan) is None and (p.suggested_qty, p.dollar_risk) == (118, 713.9)
    engine.executor._pending["o1"] = _Pending("o1", p, "entry", qty=p.suggested_qty)   # sent, and working
    working = engine.working_entries()[0]
    # 118 shares from 101.05 to the stop at 95 - not from the play's entry at 100, which would read 590
    assert working["risk"] == pytest.approx(713.9) and working["notional"] == pytest.approx(11923.9)
    assert engine.open_risk_usd() == pytest.approx(p.dollar_risk)
    assert engine.exposure_by_symbol()["T07"] == pytest.approx(11923.9)


def test_assessing_a_sent_play_again_leaves_the_size_it_went_out_at(engine, monkeypatch):
    """The dashboard assesses the play it shows again after an approval: a play already sent keeps its size - for
    one the last look re-priced, the size at its limit, which its working entry's risk and cost are read off."""
    from autotradebot.core.enums import PlayStatus
    from autotradebot.execution.executor import _Pending

    _plain_sizing(engine, monkeypatch)
    p = _play("T07")
    p.targets = [112.0]
    engine.board.replace([p])
    engine.assess_play(p.id)
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    _live_tape(engine, monkeypatch, 100.98)
    assert engine._chase_check(p, plan) is None
    p.status = PlayStatus.SUBMITTED
    engine.executor._pending["o1"] = _Pending("o1", p, "entry", qty=p.suggested_qty)   # sent, and working
    pre = engine.assess_play(p.id)
    assert pre["already_executed"] and not pre["can_execute"]
    assert (p.suggested_qty, p.dollar_risk, p.notional, p.risk_per_share) == (118, 713.9, 11923.9, 6.05)
    assert (pre["order_preview"]["qty"], pre["order_preview"]["est_risk"]) == (118, 713.9)   # what went out
    assert engine.working_entries()[0]["risk"] == pytest.approx(713.9)       # not 590, from the play's entry
    assert engine.open_risk_usd() == pytest.approx(713.9)


def test_open_trades_that_cant_be_read_size_nothing_rather_than_everything(engine, monkeypatch):
    _plain_sizing(engine, monkeypatch)
    p = _play("T07")
    p.targets = [112.0]
    engine.board.replace([p])
    assert engine.assess_play(p.id)["order_preview"]["qty"] == 120

    def locked():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(engine.repo, "open_trades", locked)
    assert engine.open_risk_usd() is None                                   # unknown, not nothing
    pre = engine.assess_play(p.id)
    assert not pre["can_execute"] and pre["order_preview"]["qty"] == 0
    assert any(r.startswith("the open trades couldn't be read, so the risk already open is unknown")
               for r in pre["reasons"])
    engine._size_plays([p])
    assert p.suggested_qty == 0                                             # the board suggests nothing either
    p.suggested_qty = 120                                                   # as previewed before the reads failed
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    _live_tape(engine, monkeypatch, 100.98)
    assert "can't be sized again: the open trades couldn't be read" in engine._chase_check(p, plan)
    assert p.suggested_qty == 120 and plan["limit_price"] == 100.05


def test_a_play_refused_only_for_want_of_room_under_the_open_risk_ceiling_is_transient(engine, monkeypatch):
    """Room frees as trades close and a failed read is tried again: such a refusal, alone, says so - Autopilot
    asks again on its next pass instead of dropping the play for the day. Any other reason beside it doesn't."""
    engine._refresh_account()
    engine._check_arm()                                                     # paper: armed, as the snapshot loop does
    monkeypatch.setattr(clock, "current_session", lambda ts=None: clock.Session.REGULAR)   # a session to price in
    risk = engine.settings.config.risk
    for name, value in (("max_risk_per_trade_pct", 1.0), ("max_open_risk_pct", 4.0),
                        ("max_position_pct_of_equity", 12.0)):
        monkeypatch.setattr(risk, name, value)
    monkeypatch.setattr(engine, "_play_risk_pct", lambda p: None)
    assert engine.set_capital(20_000)["ok"]                                 # $200 a trade, $800 open at most
    play = _wide_play("AAA")
    engine.board.replace([play], None)
    pre = engine.assess_play(play.id)
    assert pre["can_execute"] and not pre["transient"]

    _hold(engine, _wide_play("BBB", stop=50.0), 16)                         # $800 at risk: the ceiling is full
    pre = engine.assess_play(play.id)
    assert not pre["can_execute"] and pre["transient"] and len(pre["reasons"]) == 1
    play.targets = [110.0]                                                  # and a reward:risk of 0.5 besides
    pre = engine.assess_play(play.id)
    assert not pre["can_execute"] and not pre["transient"]
    play.targets = [140.0]

    def locked():
        raise RuntimeError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(engine.repo, "open_trades", locked)
        pre = engine.assess_play(play.id)
    assert not pre["can_execute"] and pre["transient"]
    monkeypatch.setattr(engine, "_refresh_account", lambda *a, **k: True)    # keep this account
    engine._account = dataclasses.replace(engine._account, base_currency="CAD", usd_per_base=0.0)
    pre = engine.assess_play(play.id)                                       # the exchange rate is on its way
    assert not pre["can_execute"] and pre["transient"] and "exchange rate" in pre["reasons"][0]


def test_autopilot_takes_only_what_the_filters_and_its_own_boxes_both_allow(engine):
    ap = engine.autopilot
    ap.enabled, ap.trade_types = True, ["INTRADAY", "SWING"]              # its own boxes: day and swing
    assert engine.set_filters(timeframes=["SWING"])["ok"]                  # the filters: swing plays only
    day = Play(symbol="MSFT", side=Side.LONG, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
               timeframe=Timeframe.INTRADAY, entry=100.0, stop=95.0, targets=[110.0])
    assert ap.play_types() == ["SWING"] and ap.status()["trade_types"] == ["SWING"]
    assert "switched off" not in (ap._pre_gate(_play("AAPL"), 50_000) or "")
    assert "day trades are switched off" in ap._pre_gate(day, 50_000)
    assert not ap.day_mode_active(market_open=True)
    assert engine.set_filters(timeframes=["INTRADAY", "SWING"])["ok"]      # day plays on the board too...
    assert ap.play_types() == ["INTRADAY", "SWING"] and ap.day_mode_active(market_open=True)
    ap.trade_types = ["SWING"]                                             # ...but its own box says no day trades
    assert ap.play_types() == ["SWING"] and not ap.day_mode_active(market_open=True)
    assert "day trades are switched off" in ap._pre_gate(day, 50_000) and ap.status()["own_trade_types"] == ["SWING"]


def test_the_review_judges_a_play_on_autopilots_checks_not_on_its_type_boxes(engine):
    ap = engine.autopilot
    ap.trade_types, ap.skip_noise = ["SWING"], ["against_gap"]              # day trades unticked in its own boxes...
    ap.min_confidence, ap.min_reward_risk, ap.min_confirmations = 0.5, 2.0, 1
    assert engine.set_filters(timeframes=["INTRADAY", "SWING"])["ok"]      # ...while the filters put day plays on the board
    row = {"timeframe": "INTRADAY", "confidence": 0.6, "reward_risk": 2.5, "noise": [], "confirmations": 1}
    assert engine._passes_checks(row)                                      # judged on its merits, not on the box
    assert not engine._passes_checks({**row, "confidence": 0.4})
    assert not engine._passes_checks({**row, "reward_risk": 1.8})
    assert not engine._passes_checks({**row, "noise": ["against_gap", "conflict"]})
    assert engine._passes_checks({**row, "noise": ["conflict"]})            # a flag not skipped is only a flag
    ap.min_confirmations = 2
    assert not engine._passes_checks(row) and engine._passes_checks({**row, "confirmations": 2})
    swing = {**row, "timeframe": "SWING", "confidence": ap.min_swing_confidence}
    assert engine._passes_checks(swing) and not engine._passes_checks({**swing, "confidence": ap.min_swing_confidence - 0.01})


def _entered(at, skipped, by="autopilot", **settings):
    gates = {"min_confidence": 0.5, "min_swing_confidence": 0.5, "min_reward_risk": 2.0, "min_confirmations": 1,
             **settings}
    return {"play": {"evidence": {"at_entry": {"at": at, "by": by, "skipped_noise": skipped, "settings": gates}}}}


def test_the_review_judges_the_checks_with_the_gates_in_force_that_session(engine):
    ap = engine.autopilot
    ap.skip_noise, ap.min_confidence, ap.min_reward_risk, ap.min_confirmations = ["late_flag"], 0.5, 2.0, 1
    opened = [_entered("2026-01-05T10:00:00-05:00", ["old_flag"], min_reward_risk=3.0),
              _entered("2026-01-05T11:00:00-05:00", ["against_gap"]),       # the latest entry's gates win
              _entered("2026-01-05T12:00:00-05:00", ["other"], by="operator")]
    gates = engine._session_gates(opened, None)
    assert gates["skip_noise"] == ["against_gap"] and gates["min_reward_risk"] == 2.0
    assert gates["source"] == "at the last entry" and "replay_losers" not in gates
    row = {"timeframe": "INTRADAY", "confidence": 0.6, "reward_risk": 2.5, "noise": ["late_flag"],
           "confirmations": 1, "strategy": "s1"}
    assert engine._passes_checks(row, gates)                  # a flag learned after the session doesn't count
    assert not engine._passes_checks(row)                     # ...as it would on today's settings
    assert not engine._passes_checks({**row, "noise": ["against_gap"]}, gates)
    # the replay losers the session turned away, only when recorded
    losers = engine._session_gates([_entered("2026-01-05T10:00:00-05:00", [], replay_losers=["s1"])], None)
    assert not engine._passes_checks(row, losers) and engine._passes_checks({**row, "strategy": "s2"}, losers)
    # no entry: the earlier build's gates, else today's settings, labelled
    earlier = {**gates, "source": "at the last entry", "rolling_sessions": 20}
    assert engine._session_gates([], earlier) == {k: v for k, v in earlier.items() if k != "rolling_sessions"}
    now = engine._session_gates([], {"skip_noise": ["x"], "min_confirmations": 2})   # an old review lacks the floors
    assert now["source"] == "at the rebuild" and "late_flag" in now["skip_noise"] and now["min_confidence"] == 0.5


def test_a_rebuilt_review_follows_the_plays_not_taken_on_the_gates_in_force_that_session(engine, monkeypatch):
    import pandas as pd

    today = clock.now_ny().date()
    ap = engine.autopilot
    ap.skip_noise, ap.min_confidence, ap.min_reward_risk, ap.min_confirmations = ["late_flag"], 0.5, 2.0, 1
    missed = Play(symbol="AAA", side=Side.LONG, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                  timeframe=Timeframe.INTRADAY, entry=100.0, stop=99.0, targets=[102.0], confidence=0.6)
    missed.noise = ["late_flag"]                      # flagged only with a flag learned after the session
    engine.repo.record_play(missed)
    session = pd.date_range(pd.Timestamp(f"{today} 09:30", tz="America/New_York"), periods=78, freq="5min")
    candles = pd.DataFrame({"open": 100.0, "high": 100.05, "low": 99.95, "close": 100.0, "volume": 5e5}, index=session)
    monkeypatch.setattr(engine, "_session_bars", lambda day, plays, booked=(): {"AAA": candles})

    def review():
        out = engine.review_session(today)
        [row] = [r for r in out["review"]["shadows"]["plays"] if r["play_id"] == missed.id]
        return out["review"], row

    # no entry and no earlier build: today's settings, and the review says so
    built, row = review()
    assert built["settings"]["source"] == "at the rebuild" and not row["passed_checks"]
    assert ("No Autopilot entry recorded the checks in force this session, so its plays were judged on the settings "
            "at the rebuild.") in built["lessons"]

    # an Autopilot entry recorded the session's checks: the play is judged on them, not on today's
    taken = _play("BBB")
    taken.evidence["at_entry"] = _entered(f"{today}T10:30:00-04:00", ["old_flag"])["play"]["evidence"]["at_entry"]
    taken.suggested_qty = 5
    engine.repo.record_play(taken)
    engine.repo.open_trade(taken, 100.0, 5, "paper")
    built, row = review()
    assert built["settings"]["source"] == "at the last entry" and built["settings"]["skip_noise"] == ["old_flag"]
    assert row["passed_checks"] and not any("judged on the settings at the rebuild" in s for s in built["lessons"])

    # rebuilt with no entry on record: the gates the earlier build kept
    monkeypatch.setattr(engine.repo, "trades_opened_between", lambda first, last: [])
    built, row = review()
    assert built["settings"]["source"] == "at the last entry" and built["settings"]["skip_noise"] == ["old_flag"]
    assert row["passed_checks"]


# ---------------------------------------------------------------- market prices on the dashboard
def test_a_plays_line_states_its_setups_measured_record_and_the_ranking_is_left_as_it_was(engine):
    from autotradebot.research.replay import SimTrade

    def sim(strategy, r, rule="first"):
        return SimTrade(strategy=strategy, symbol="AAA", side="LONG", timeframe="INTRADAY",
                        entered_at="2026-09-10T10:00:00-04:00", exited_at="2026-09-10T11:00:00-04:00",
                        entry=50.0, exit=50.0 + r, r=r, exit_reason="stop", entry_rule=rule)

    good, bad = _play("AAA", strategy="setup_a"), _play("BBB", strategy="setup_b")
    for p, expected, score in ((good, 0.9, 1.2), (bad, 0.6, 0.8)):
        p.evidence["expected_r"], p.score = expected, score
    engine.board.replace([good, bad])
    before = [(r["symbol"], r["score"], r["evidence"]["expected_r"]) for r in engine.current_plays()]
    assert all(r["record"]["all_trades"] == 0 and r["record"]["all_r"] is None for r in engine.current_plays())

    # every replayed trade of the setup counts, entered on sight - not the same setups again after two candles
    engine.replay._trades = ([sim("setup_a", r) for r in (-1.0, -1.0, -1.0, 0.5, 0.5, -1.0)]
                             + [sim("setup_a", 3.0, rule="second")] + [sim("setup_b", 1.0), sim("setup_b", 2.0)])
    engine.replay._results = {"ran_at": "2026-09-10T20:00:00+00:00"}
    rows = {r["symbol"]: r for r in engine.current_plays()}
    assert (rows["AAA"]["record"]["all_trades"], rows["AAA"]["record"]["all_r"]) == (6, -0.5)
    assert (rows["BBB"]["record"]["all_trades"], rows["BBB"]["record"]["all_r"]) == (2, 1.5)
    # shown only: the expected R each play carries, its score and the board's order are what they were
    assert [(r["symbol"], r["score"], r["evidence"]["expected_r"]) for r in engine.current_plays()] == before
    assert [p.symbol for p in engine.board.ranked()] == ["AAA", "BBB"]


def test_each_play_carries_the_latest_price_the_app_holds_and_when_its_from(engine):
    p = _play("AAPL")
    engine.md.attach(fakes.FakeGateway(["AAPL"], delayed=True))
    row = engine._decorate(p)
    assert row["last_price"] is None and row["last_at"] is None                 # nothing fetched yet
    engine.md.quote("AAPL")
    row = engine._decorate(p)
    assert row["last_price"] == engine.md.last_seen("AAPL")[0] and row["last_at"].startswith("20")


def test_each_play_carries_its_setups_replay_record_read_once_for_the_board(engine, monkeypatch):
    losing = {"trades": 40, "expectancy_r": -0.09, "win_rate": 0.4, "avg_win_r": 0.45,
              "out_of_sample": {"trades": 12, "expectancy_r": -0.1}}
    proven = {"trades": 36, "expectancy_r": 0.2, "win_rate": 0.5, "avg_win_r": 1.1,
              "out_of_sample": {"trades": 12, "expectancy_r": 0.15}}
    reads = []
    monkeypatch.setattr(engine, "strategy_record",
                        lambda key: reads.append(key) or {"setup_a": losing, "setup_b": proven}.get(key))
    sent = []
    monkeypatch.setattr(engine, "_publish", lambda topic, **payload: sent.append(payload["plays"])
                        if topic == "plays.updated" else None)
    engine.board.replace([_play("AAA", strategy="setup_a"), _play("BBB", strategy="setup_a"),
                          _play("CCC", strategy="setup_b"), _play("DDD", strategy="setup_c")])
    assert not engine.autopilot.enabled            # Autopilot reads no records itself: the reads are the rows'

    engine._publish_plays()
    rows = {r["symbol"]: r["record"] for r in sent[-1]}
    assert rows["AAA"] == rows["BBB"] == {
        "trades": 40, "expectancy_r": -0.09, "win_rate": 0.4, "avg_win_r": 0.45, "held_out_trades": 12,
        "held_out_r": -0.1, "proven": False, "why": engine.autopilot.proof_missing("setup_a", losing),
        "all_trades": 0, "all_r": None}                   # nothing replayed here: no measured record to state
    assert rows["CCC"]["proven"] is True and rows["CCC"]["why"] is None and rows["CCC"]["avg_win_r"] == 1.1
    none = rows["DDD"]                             # a setup the replay has no trades from
    assert (none["trades"], none["expectancy_r"], none["held_out_trades"], none["proven"]) == (0, None, 0, False)
    assert "has 0 of the" in none["why"]
    assert sorted(reads) == ["setup_a", "setup_b", "setup_c"]          # once a setup, not once a play
    reads.clear()
    engine._publish_plays()                        # read afresh each time: a new replay shows at once
    assert sorted(reads) == ["setup_a", "setup_b", "setup_c"]
    reads.clear()
    assert len(engine.current_plays()) == 4 and sorted(reads) == ["setup_a", "setup_b", "setup_c"]


#: what the dashboard reads of a play from the board's push: the plays table (plays.js), the notes, the orders,
#: the chart, the Autopilot strip and the event handlers
DASHBOARD_READS = {"id", "symbol", "sector", "side", "strategy", "timeframe", "entry", "stop", "targets", "reward_risk",
                   "suggested_qty", "dollar_risk", "score", "status", "trade_id", "noise", "extended_hours_ok",
                   "confirmations", "rationale", "last_price", "last_at", "autopilot", "record", "evidence"}


def _explained_play(symbol, strategy="setup_a"):
    p = _play(symbol, strategy=strategy)
    p.rationale, p.explanation, p.invalidation = "one line", "THE EDGE ... " * 200, "a close below 95.00"
    p.evidence = {"spark": [100.0 + i / 10 for i in range(60)], "signal_nudge": 0.02, "signal_reasons": "a filing",
                  "expected_r": 0.6, "bar_at": "2026-01-05T15:30:00+00:00", "vol_forecast": {"vol": 0.02},
                  "social": {"x": {"mentions": 120}}, "social_note": "X: attention 71 so far"}
    return p


def test_the_board_push_sends_only_what_the_dashboard_reads_of_a_play(engine, monkeypatch):
    sent = []
    monkeypatch.setattr(engine, "_publish", lambda topic, **payload: sent.append(payload["plays"])
                        if topic == "plays.updated" else None)
    engine.board.replace([_explained_play("AAA"), _explained_play("BBB", strategy="setup_b")])
    engine._publish_plays()
    rows = sent[-1]
    assert len(rows) == 2
    for row in rows:
        assert DASHBOARD_READS <= set(row)
        assert not {"explanation", "invalidation", "tags", "probability", "notional"} & set(row)
        assert row["evidence"] == {"signal_nudge": 0.02, "signal_reasons": "a filing", "expected_r": 0.6,
                                   "social_note": "X: attention 71 so far"}
        # Autopilot's verdict and the replay record go whole
        assert set(row["autopilot"]) == {"eligible", "why_not", "waiting", "acted", "skipped", "reason"}
        assert row["autopilot"]["why_not"] == "Autopilot is off" and row["record"]["why"]
    assert engine.current_plays() == rows                            # /api/plays and the socket's hello: the same rows
    whole = engine.current_plays(full=True)                          # ?full=1
    assert whole[0]["explanation"].startswith("THE EDGE") and len(whole[0]["evidence"]["spark"]) == 60
    assert len(str(rows)) * 4 < len(str(whole))


def test_one_play_is_served_whole_for_its_hover_until_it_leaves_the_board(engine):
    p = _explained_play("AAA")
    engine.board.replace([p])
    row = engine.play_row(p.id)                                      # GET /api/plays/{id}
    assert row["explanation"].startswith("THE EDGE") and row["evidence"]["spark"] and row["invalidation"]
    assert row["autopilot"]["why_not"] and row["record"]["trades"] == 0
    assert engine.play_row("play_gone") is None
    engine.board.clear()
    assert engine.play_row(p.id) is None                             # the route answers 404


def test_autopilots_badge_is_handed_the_play_itself_not_only_its_rounded_row(engine, monkeypatch):
    p, handed = _play("AAA"), []
    monkeypatch.setattr(engine.autopilot, "decorate_play", lambda row, play=None: handed.append(play) or row)
    engine._decorate(p)
    assert handed == [p]


def test_refresh_prices_the_plays_and_the_positions_and_sends_the_plays_out_again(engine, monkeypatch):
    p = _play("MSFT")
    engine.board.replace([p])
    engine.md.attach(fakes.FakeGateway(["AAPL", "MSFT"], delayed=True))
    engine._refresh_account()
    engine._account.positions = [Position(symbol="AAPL", quantity=10, avg_price=100.0, market_price=100.0)]
    asked, sent = [], []
    real = engine.md.refresh_prices
    monkeypatch.setattr(engine.md, "refresh_prices", lambda symbols, con_ids=None: asked.append(list(symbols))
                        or real(symbols, con_ids))
    monkeypatch.setattr(engine, "_publish_plays", lambda: sent.append(True))
    assert engine.refresh_prices() == 2
    assert asked == [["AAPL", "MSFT"]] and sent == [True]                      # the position first, one batch
    price, at, _ = engine.md.last_seen("AAPL")
    [pos] = engine.snapshot()["positions"]
    assert pos["market_price"] == round(price, 4) and pos["price_at"] == at.isoformat()   # the app's fresher mark
    assert pos["unrealized_pl"] == round((price - 100.0) * 10, 2)

    engine.APP_MARK_S = -1.0                                                    # a price that has aged: the broker's mark
    [pos] = engine.snapshot()["positions"]
    assert (pos["market_price"], pos["price_at"], pos["unrealized_pl"]) == (100.0, None, 0.0)


class _AfterTheClose(fakes.FakeGateway):
    """A Gateway after the close: its extended-hours candles are the session's, then a trade at 16:30
    a dollar above the last regular-hours price."""

    def history_many(self, requests, con_ids=None, end=None, rth=True):
        import pandas as pd

        out = super().history_many(requests, con_ids, end)
        if not rth:
            for symbol, frame in out.items():
                late = frame.iloc[[-1]].copy()
                late.index = late.index + dt.timedelta(minutes=35)
                late["close"] += 1.0
                out[symbol] = pd.concat([frame, late])
        return out


def test_a_refresh_after_the_close_moves_a_positions_price_but_not_the_price_the_exits_read(engine, monkeypatch):
    engine.md.attach(_AfterTheClose(["AAA"], delayed=True))
    engine._refresh_account()
    engine._account.positions = [Position(symbol="AAA", quantity=10, avg_price=100.0, market_price=100.0)]
    regular = engine.md.quote("AAA")                                            # what the exit manager acts on
    [before] = engine.snapshot()["positions"]
    assert before["market_price"] == pytest.approx(regular.last, abs=1e-4)
    monkeypatch.setattr(engine, "_publish_plays", lambda: None)
    assert engine.refresh_prices() == 1
    [after] = engine.snapshot()["positions"]
    assert after["market_price"] == pytest.approx(regular.last + 1.0, abs=1e-3)
    assert dt.datetime.fromisoformat(after["price_at"]) - dt.datetime.fromisoformat(before["price_at"]) \
        == dt.timedelta(minutes=35)
    assert engine.md.quote("AAA").last == regular.last                          # the exits never see it
    assert engine.price_of("AAA")["session"] == "after-hours"


def test_a_stocks_price_says_when_its_from_and_the_session_it_traded_in(engine, monkeypatch):
    assert engine.price_of("AAA") == {"ok": False, "symbol": "AAA",
                                      "reason": "IB Gateway isn't connected, so there's no price."}
    engine.md.attach(fakes.FakeGateway(["AAA"], delayed=True))
    held, asked = {}, []
    monkeypatch.setattr(engine.md, "price_now", lambda symbol, con_id=None: asked.append(con_id) or held.get(symbol))
    day = dt.date(2026, 9, 16)
    for hhmm, session in (("04:00", "pre-market"), ("09:29", "pre-market"), ("09:30", "regular"),
                          ("15:59", "regular"), ("16:00", "after-hours"), ("19:59", "after-hours")):
        at = dt.datetime.combine(day, dt.time.fromisoformat(hhmm), clock.NY)
        held["AAA"] = (12.3456, at, 3.04)
        assert engine.price_of("AAA") == {"ok": True, "symbol": "AAA", "price": 12.3456, "at": at.isoformat(),
                                          "age_s": 3.0, "session": session}
    held["AAA"] = (12.3456, dt.datetime(2026, 9, 19, 12, 0, tzinfo=clock.NY), 1.0)    # a Saturday
    assert engine.price_of("AAA")["session"] == "closed"
    held.clear()
    assert engine.price_of("AAA") == {"ok": False, "symbol": "AAA", "reason": "No recent price for AAA."}
    engine.scanner.con_ids = lambda symbols: {"AAA": 1234}
    engine.price_of("AAA")
    assert asked[-1] == 1234                                                    # the stock's contract when it's known


def test_the_streams_go_to_the_positions_first_then_the_plays_still_on_offer(engine, monkeypatch):
    from autotradebot.core.enums import PlayStatus

    gateway = fakes.StreamingGateway(fakes.SYMBOLS)
    gateway.connect()
    engine.md.attach(gateway)
    _open(engine, "T01")                                                        # a trade on this venue
    working = {"order_id": "o1", "play_id": "p1", "symbol": "T05", "strategy": "vwap_reclaim",
               "timeframe": "SWING", "qty": 1, "notional": 100.0, "risk": 5.0}
    monkeypatch.setattr(engine, "working_entries", lambda: [working])         # an entry not filled yet
    engine._refresh_account()
    engine._account.positions = [Position(symbol="T02", quantity=10, avg_price=50.0, market_price=50.0)]
    offered, taken, held = _play("T03"), _play("T04"), _play("T01")
    offered.score, taken.score, held.score = 0.5, 0.9, 0.4
    engine.board.replace([offered, taken, held], None)
    taken.status = PlayStatus.ACCEPTED
    assert engine._stream_wanted() == (["T01", "T05", "T02"], ["T03", "T01"])

    execution = engine.settings.config.execution
    monkeypatch.setattr(execution, "stream_lines", 3)
    assert engine._resync_streams() == ["T01", "T05", "T02"]                   # the positions take every line
    monkeypatch.setattr(execution, "stream_lines", 5)
    assert engine._resync_streams() == ["T01", "T05", "T02", "T03"]            # T01 counts once

    gateway.tick("T02", 55.0)
    assert engine._marks()["T02"][0] == 55.0                                    # the position's mark is the stream's
    [pos] = engine.snapshot()["positions"]
    assert pos["unrealized_pl"] == round((55.0 - 50.0) * 10, 2)

    monkeypatch.setattr(execution, "stream_lines", 0)
    monkeypatch.setattr(engine, "_stream_wanted", lambda: pytest.fail("nothing is looked up with the streams off"))
    assert engine._resync_streams() == [] and gateway.streams == []


def test_an_approval_the_broker_didnt_answer_in_time_stays_sent_and_is_never_sent_again(engine, monkeypatch):
    from autotradebot.core.enums import PlayStatus

    p = _play("T06")
    engine.board.replace([p])
    monkeypatch.setattr(engine, "assess_play",
                        lambda pid: {"ok": True, "can_execute": True, "reasons": [], "order_plan": {}})
    monkeypatch.setattr(engine, "_chase_check", lambda p, plan, seen, **kw: None)

    def unanswered(play, account, **kw):                                    # as the executor answers it
        engine.executor._note(play, PlayStatus.SUBMITTED)
        return {"ok": False, "sent_unknown": True, "reason": "IBKR didn't answer the order in time"}

    monkeypatch.setattr(engine.executor, "execute_play", unanswered)
    out = engine.approve_play(p.id)
    assert not out["ok"] and out["sent_unknown"]
    assert p.status is PlayStatus.SUBMITTED and engine.repo.get_play(p.id)["status"] == "SUBMITTED"   # not offered again
    again = engine.approve_play(p.id)
    assert not again["ok"] and again["already_executed"]


def _approvable(engine, monkeypatch, answers=()):
    """A play the checks let through, whose orders are answered with ``answers`` in turn, then as sent. Returns it and
    the orders that went to the broker."""
    p, orders, answers = _play("AAA"), [], list(answers)
    p.suggested_qty = 5
    engine.board.replace([p])
    monkeypatch.setattr(engine, "assess_play",
                        lambda pid: {"ok": True, "can_execute": True, "reasons": [], "order_plan": {}})
    monkeypatch.setattr(engine, "_chase_check", lambda p, plan, seen, **kw: None)

    def execute(play, account, **kw):
        out = answers.pop(0) if answers else {"ok": True, "status": "SUBMITTED"}
        orders.append(out["ok"])
        return out

    monkeypatch.setattr(engine.executor, "execute_play", execute)
    return p, orders


def _busy(engine, monkeypatch, name, let_through=0):
    """The database refuses the repository's ``name`` after ``let_through`` more writes, while the returned dict's
    "busy" is on."""
    real, state = getattr(engine.repo, name), {"busy": True, "left": let_through}

    def write(*args, **kwargs):
        if state["busy"] and state["left"] <= 0:
            raise RuntimeError("database is locked")
        state["left"] -= 1
        return real(*args, **kwargs)

    monkeypatch.setattr(engine.repo, name, write)
    return state


@pytest.mark.parametrize("operator", ["operator", "autopilot"])
@pytest.mark.parametrize("write", ["record_play", "set_play_status"])
def test_a_play_that_couldnt_be_saved_before_its_order_is_back_on_offer_and_says_why(engine, monkeypatch, write,
                                                                                    operator):
    from autotradebot.core.enums import PlayStatus

    p, orders = _approvable(engine, monkeypatch)
    database = _busy(engine, monkeypatch, write)
    out = engine.approve_play(p.id, operator=operator)
    assert not out["ok"] and "no order was sent" in out["reason"] and "database is locked" in out["reason"]
    assert orders == [] and engine.board.get(p.id).status is PlayStatus.PROPOSED
    assert (engine.repo.get_play(p.id) or {}).get("status") in (None, "PROPOSED")           # nor after a restart
    database["busy"] = False
    assert engine.approve_play(p.id, operator=operator)["ok"] and orders == [True]          # nothing went out: it can
    assert engine.repo.get_play(p.id)["status"] == "ACCEPTED"
    assert engine.approve_play(p.id, operator=operator)["already_executed"] and orders == [True]   # ...once


def test_a_play_whose_order_was_refused_stays_on_offer_though_its_status_cant_be_saved(engine, monkeypatch):
    p, orders = _approvable(engine, monkeypatch, [{"ok": False, "reason": "the broker refused the order"}])
    database = _busy(engine, monkeypatch, "set_play_status", let_through=1)      # accepted is saved, its undoing isn't
    out = engine.approve_play(p.id)
    assert not out["ok"] and out["reason"] == "the broker refused the order"
    database["busy"] = False
    assert engine.repo.get_play(p.id)["status"] == "ACCEPTED"                    # what the row still says
    assert engine.approve_play(p.id)["ok"] and orders == [False, True]
    assert engine.approve_play(p.id)["already_executed"] and not engine.reject_play(p.id)["ok"]


def test_a_play_that_never_went_out_can_be_dismissed_though_its_row_couldnt_be_put_back(engine, monkeypatch):
    p, orders = _approvable(engine, monkeypatch, [{"ok": False, "reason": "the broker refused the order"}])
    database = _busy(engine, monkeypatch, "set_play_status", let_through=1)
    assert not engine.approve_play(p.id)["ok"]
    database["busy"] = False
    assert engine.reject_play(p.id)["ok"] and engine.repo.get_play(p.id)["status"] == "REJECTED" and orders == [False]


def test_a_play_with_a_trade_record_is_never_sent_again_whatever_couldnt_be_saved(engine, monkeypatch):
    p, orders = _approvable(engine, monkeypatch)
    engine.repo.open_trade(p, 100.0, 5, "ibkr-paper", "1")
    engine._not_sent.add(p.id)
    assert engine.approve_play(p.id)["already_executed"] and orders == []


def _rescan(engine, symbol, targets=None):
    """The quick re-check finds the setup on ``symbol`` again: a scan always makes a new play for it."""
    again = _play(symbol)
    again.targets = targets or again.targets
    engine._size_plays([again])
    engine.board.replace([again], [symbol], confirm=False)


def test_a_click_that_overlaps_a_re_check_leaves_the_setup_sent_and_never_sends_it_twice(engine, monkeypatch):
    from autotradebot.core.enums import PlayStatus
    from autotradebot.core.models import Quote

    _plain_sizing(engine, monkeypatch)
    broker = _EntryAccount()                                                # leaves its orders working
    engine.executor.rebind(broker, venue="ibkr-paper")
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    assess = engine.assess_play                                             # its real sizing, whatever the clock says
    monkeypatch.setattr(engine, "assess_play", lambda pid: {**assess(pid), "can_execute": True, "reasons": [],
                                                            "order_plan": dict(plan)})
    p = _play("T07")
    p.targets = [112.0]
    engine.board.replace([p])
    engine.md.attach(SimpleNamespace(quotes_from_bars=False, name="fake"))

    def quote(symbol):                                                      # the re-check lands while the last look
        _rescan(engine, "T07", [112.0])                                     # waits for its price
        return Quote(symbol=symbol, bid=99.99, ask=100.01, last=100.0)

    monkeypatch.setattr(engine.md, "quote", quote)
    assert engine.approve_play(p.id)["ok"]
    assert engine.board.get(p.id).status is PlayStatus.SUBMITTED            # the board knows it went out...
    _rescan(engine, "T07", [112.0])
    assert [r["status"] for r in engine.current_plays()] == ["SUBMITTED"]   # ...and goes on knowing it
    again = engine.approve_play(p.id)
    assert not again["ok"] and again["already_executed"] and len(broker.orders) == 1


def test_a_dismissal_that_overlaps_a_re_check_stays_dismissed(engine, monkeypatch):
    from autotradebot.core.enums import PlayStatus

    p = _play("T08")
    engine.board.replace([p])
    engine.repo.record_play(p)
    get_play = engine.repo.get_play

    def slow_read(play_id):                                                 # the re-check lands during the dismissal's
        _rescan(engine, "T08")                                              # read of the play log
        return get_play(play_id)

    monkeypatch.setattr(engine.repo, "get_play", slow_read)
    assert engine.reject_play(p.id)["ok"]
    assert engine.board.get(p.id).status is PlayStatus.REJECTED
    _rescan(engine, "T08")
    assert [q.status for q in engine.board.plays.values()] == [PlayStatus.REJECTED]
    out = engine.approve_play(p.id, operator="autopilot")                   # Autopilot's pass had it from before
    assert not out["ok"] and "dismissed" in out["reason"] and p.status is PlayStatus.REJECTED


def test_a_play_being_entered_this_moment_cant_be_dismissed_beside_it(engine, monkeypatch):
    p = _play("T09")
    engine.board.replace([p])
    engine.repo.record_play(p)
    answers = []
    monkeypatch.setattr(engine, "assess_play",
                        lambda pid: {"ok": True, "can_execute": True, "reasons": [], "order_plan": {}})
    # the dismissal comes in while the approval looks at the price
    monkeypatch.setattr(engine, "_chase_check", lambda *a, **kw: answers.append(engine.reject_play(p.id)))
    monkeypatch.setattr(engine.executor, "execute_play", lambda p, account, **kw: {"ok": True, "status": "SUBMITTED"})
    assert engine.approve_play(p.id)["ok"]
    assert not answers[0]["ok"] and "this moment" in answers[0]["reason"]
    assert engine.repo.get_play(p.id)["status"] == "ACCEPTED"               # as the approval left it, not REJECTED


def test_a_play_sent_before_is_never_sent_again_whatever_the_board_says(engine, monkeypatch):
    """The board can offer a play that went out already - it was saved before the send, say, and the app stopped
    before it was saved again. A second order under the play's id would buy shares that get no record, no stop and no
    exit: the id makes one trade record."""
    from autotradebot.core.enums import PlayStatus

    monkeypatch.setattr(engine, "assess_play",
                        lambda pid: {"ok": True, "can_execute": True, "reasons": [], "order_plan": {}})
    monkeypatch.setattr(engine, "_chase_check", lambda p, plan, seen, **kw: None)
    sent = []
    monkeypatch.setattr(engine.executor, "execute_play",
                        lambda p, account, **kw: sent.append(p.symbol) or {"ok": True, "status": "SUBMITTED"})
    traded, working = _play("AAA"), _play("BBB")
    for p in (traded, working):
        p.suggested_qty = 5
        engine.repo.record_play(p)
    tid = engine.repo.open_trade(traded, 100.0, 5, "ibkr-paper")
    engine.repo.close_trade(tid, 105.0, exit_reason="target")               # its trade is over...
    engine.repo.set_play_status(working.id, "SUBMITTED", "autopilot")       # ...the other's entry not heard of yet
    engine.board.replace([traded, working])

    out = engine.approve_play(traded.id, operator="autopilot")
    assert not out["ok"] and out["already_executed"] and out["trade_id"] == tid
    out = engine.approve_play(working.id)
    assert not out["ok"] and out["already_executed"] and "submitted" in out["reason"]
    assert sent == []
    assert (traded.status, working.status) == (PlayStatus.FILLED, PlayStatus.SUBMITTED)    # no longer on offer


def test_new_plays_and_an_approval_wake_the_stream_loop_and_stopping_ends_it(engine, monkeypatch):
    engine._stream_wake.clear()
    engine._publish_plays()
    assert engine._stream_wake.is_set()

    p = _play("T06")
    engine.board.replace([p])
    monkeypatch.setattr(engine, "assess_play",
                        lambda pid: {"ok": True, "can_execute": True, "reasons": [], "order_plan": {}})
    monkeypatch.setattr(engine, "_chase_check", lambda p, plan, seen, **kw: None)
    monkeypatch.setattr(engine.executor, "execute_play", lambda p, account, **kw: {"ok": True, "status": "SUBMITTED"})
    engine._stream_wake.clear()
    assert engine.approve_play(p.id)["ok"] and engine._stream_wake.is_set()   # its stock streams from the next pass

    loop = threading.Thread(target=engine._stream_loop, daemon=True)
    loop.start()
    engine.stop()
    loop.join(2.0)
    assert not loop.is_alive()


def test_an_entry_is_priced_off_a_fresh_stream_else_a_snapshot_and_the_log_says_which(engine, monkeypatch, caplog):
    import logging

    gateway = fakes.StreamingGateway(fakes.SYMBOLS, delayed=True)
    gateway.connect()
    engine.md.attach(gateway)
    engine._refresh_account()                                               # a re-priced entry is sized again on it
    p = _play("T01")                                                        # entry 100, stop 95: 1R is 5
    p.suggested_qty = 10                                                    # as the order preview sized it
    plan = {"executable": True, "order_type": "LIMIT", "limit_price": 100.05, "order_session": "REGULAR"}
    seen = {}
    engine._chase_check(p, plan, seen)                                      # delayed data: a candle, as before
    assert (seen["quote_source"], seen["live"], gateway.snapshots) == ("candle", False, 0)

    gateway.delayed = False
    assert engine.md.streams.sync(["T01"], [], 5) == ["T01"]
    gateway.tick("T01", 100.5, age_s=0.5)
    seen = {}
    with caplog.at_level(logging.INFO, logger="autotradebot.engine.engine"):
        assert engine._chase_check(p, plan, seen) is None
    assert plan["limit_price"] == 100.57 and gateway.snapshots == 0         # priced off the stream's ask: no round trip
    assert seen["quote_source"] == "stream" and seen["live"] and 500 <= seen["quote_age_ms"] < 2000
    assert "entry check for T01 on a stream quote" in caplog.text

    # the order goes out on it: the limit, and the quote the fill is measured against, are the stream's
    engine.board.replace([p])
    monkeypatch.setattr(engine, "assess_play", lambda pid: {"ok": True, "can_execute": True, "reasons": [],
                                                            "order_plan": {**plan, "limit_price": 100.05}})
    sent = {}
    monkeypatch.setattr(engine.executor, "execute_play",
                        lambda play, account, **kw: sent.update(kw) or {"ok": True, "status": "SUBMITTED"})
    gateway.tick("T01", 100.5)
    assert engine.approve_play(p.id)["ok"]
    assert sent["plan"]["limit_price"] == 100.57 and sent["decision"]["quote_source"] == "stream"
    assert gateway.snapshots == 0

    gateway.tick("T01", 100.5, age_s=2.5)                                   # quiet for over 2 s: never waited on
    seen = {}
    engine._chase_check(p, plan, seen)
    assert seen["quote_source"] == "snapshot" and gateway.snapshots == 1


def test_the_play_opened_on_the_dashboard_streams_first_but_one_autopilot_assesses_doesnt(engine, monkeypatch):
    from fastapi.testclient import TestClient
    from autotradebot.core.enums import PlayStatus
    from autotradebot.server import security
    from autotradebot.server.app import create_app

    gateway = fakes.StreamingGateway(fakes.SYMBOLS)
    gateway.connect()
    engine.md.attach(gateway)
    monkeypatch.setattr(engine.settings.config.execution, "stream_lines", 2)
    best, next_, last, taken = _play("T03"), _play("T04"), _play("T05"), _play("T06")
    best.score, next_.score, last.score, taken.score = 0.9, 0.5, 0.3, 0.1
    engine.board.replace([best, next_, last, taken], None)
    taken.status = PlayStatus.ACCEPTED
    assert engine._resync_streams() == ["T03", "T04"]

    engine._stream_wake.clear()
    engine.assess_play(last.id)                                             # how Autopilot looks at a play
    engine.watch_play(taken.id)                                             # a play already sent isn't on offer
    assert engine.md.streams.preferred() == [] and not engine._stream_wake.is_set()
    assert engine._resync_streams() == ["T03", "T04"]

    monkeypatch.setattr(security, "ALLOWED_CLIENTS", security.ALLOWED_CLIENTS | {"testclient"})
    monkeypatch.setattr(security, "ALLOWED_HOSTS", security.ALLOWED_HOSTS | {"testserver"})
    app = create_app(lambda settings: None)
    app.state.engine = engine
    client = TestClient(app, headers={"X-ATB-Request": "1"})
    assert client.post(f"/api/plays/{last.id}/assess").status_code == 200   # the operator opens it
    assert engine.md.streams.preferred() == ["T05"] and engine._stream_wake.is_set()
    assert engine._resync_streams() == ["T05", "T03"]                       # ahead of plays streaming under a minute


def test_the_plays_autopilot_would_take_stream_ahead_of_the_rest_while_on_offer(engine, monkeypatch):
    from autotradebot.core.enums import PlayStatus

    gateway = fakes.StreamingGateway(fakes.SYMBOLS)
    gateway.connect()
    engine.md.attach(gateway)
    monkeypatch.setattr(engine.settings.config.execution, "stream_lines", 2)
    plays = [_play(s) for s in ("T03", "T04", "T05", "T06")]
    for p, score in zip(plays, (0.9, 0.7, 0.5, 0.3)):
        p.score = score
    engine.board.replace(plays, None)
    verdicts = {"T05": {"eligible": True, "acted": False},                  # Autopilot would take T05...
                "T06": {"eligible": True, "acted": True}}                   # ...and has tried T06 already
    monkeypatch.setattr(engine.autopilot, "decorate_play",
                        lambda row, play=None: {**row, "autopilot": verdicts.get(row["symbol"], {"eligible": False})})
    engine._publish_plays()
    assert engine._ap_candidates == ("T05",)
    assert engine._resync_streams() == ["T05", "T03"]

    plays[2].status = PlayStatus.ACCEPTED                                   # sent since: no longer a play on offer
    assert engine._resync_streams() == ["T03", "T04"]


def test_social_media_is_asked_about_the_stocks_held_and_the_plays_autopilot_may_take(engine, monkeypatch):
    from autotradebot.core.enums import PlayStatus

    plays = [_play("T03"), _play("T04", strategy="abcd_pattern"), _play("T05"), _play("T06", strategy="abcd_pattern"), _play("T07")]
    for p, score in zip(plays, (0.9, 0.7, 0.5, 0.3, 0.95)):
        p.score = score
    engine.board.replace(plays, None)
    plays[-1].status = PlayStatus.ACCEPTED                                  # sent since: no longer a play on offer
    monkeypatch.setattr(engine, "_open_trades", lambda: [{"symbol": "T09"}])
    engine._ap_candidates = ("T05",)                                        # what Autopilot would take this moment
    asks = engine.signals.social._plays
    assert asks() == (["T09", "T05"], ["T03", "T04", "T05", "T06"])
    monkeypatch.setattr(engine.autopilot, "strategies", ["abcd_pattern"])   # and the setups it is set to take
    assert asks() == (["T09", "T05", "T04", "T06"], ["T03", "T04", "T05", "T06"])


def test_the_watch_tier_streams_after_the_positions_and_plays(engine, monkeypatch):
    from autotradebot.scanner.watchlist import Candidate, DayWatchlist

    day = dt.date(2026, 9, 24)
    monkeypatch.setattr(clock, "now_ny", lambda: dt.datetime.combine(day, dt.time(10, 0), clock.NY))
    gateway = fakes.StreamingGateway(fakes.SYMBOLS)
    gateway.connect()
    engine.md.attach(gateway)
    _open(engine, "T01")                                                        # a trade on this venue
    best, next_ = _play("T02"), _play("T03")
    best.score, next_.score = 0.9, 0.5
    engine.board.replace([best, next_], None)
    engine.scanner.watchlist = DayWatchlist(
        session=day, bars_through=day - dt.timedelta(days=1), built_at="", universe=40, liquid=40,
        hot=[Candidate("T04", "Technology", 1.0, heat=3.0), Candidate("T03", "Technology", 1.0, heat=2.0),
             Candidate("T05", "Energy", 1.0, heat=1.0)],
        queues={}, kept={"Energy": [Candidate("T06", "Energy", 1.0, heat=0.5)]})
    execution = engine.settings.config.execution
    monkeypatch.setattr(execution, "stream_lines", 6)
    monkeypatch.setattr(execution, "stream_watch", 3)
    # the position, the plays, then the tier's first three - T03 once, as a play; T06 is past stream_watch
    assert engine._resync_streams() == ["T01", "T02", "T03", "T04", "T05"]
    assert gateway.stream_calls[-1] == (["T01", "T02", "T03", "T04", "T05"], 6) and gateway.protect == 1

    monkeypatch.setattr(execution, "stream_watch", 0)
    monkeypatch.setattr(engine.scanner, "watch_symbols", lambda *a, **k: pytest.fail("no watch tier when it's off"))
    assert engine._resync_streams() == ["T01", "T02", "T03"]
    assert gateway.stream_calls[-1] == (["T01", "T02", "T03"], 6)            # as before the watch tier


def test_the_candle_loop_closes_each_minute_just_after_it_ends_and_stops_promptly(engine, monkeypatch):
    from autotradebot.engine import engine as module

    ten = dt.datetime(2026, 9, 24, 10, 0, tzinfo=clock.NY).timestamp()
    engine.md.candles.add("T01", 10.0, 1000, ten + 5)
    engine.md.candles.add("T01", 10.2, 1200, ten + 40)
    got = engine._on_minute(ten + 60)
    assert list(got) == ["T01"] and (got["T01"].close, got["T01"].volume) == (10.2, 200.0)
    assert engine.md.candles.latest("T01") is got["T01"] and engine.md.candles.forming("T01") is None

    rolled, now = [], {"t": ten + 119.9}                                       # a tenth of a second before 10:02

    def roll(minute):
        rolled.append((minute, now["t"]))
        now["t"] = ten + 120.3                                                  # the next minute is a minute away
        return {}

    monkeypatch.setattr(engine, "_on_minute", roll)
    monkeypatch.setattr(module.time, "time", lambda: now["t"])
    loop = threading.Thread(target=engine._candle_loop, daemon=True)
    loop.start()
    assert _until(lambda: rolled) and rolled[0] == (ten + 120, ten + 119.9)    # 10:02's roll, once 10:01 is over
    engine.stop()
    loop.join(2.0)                                                              # not the minute to the next roll
    assert not loop.is_alive() and len(rolled) == 1


def _streaming_position(engine, symbol="T01"):
    """A position here whose stock streams, next to a play's stock (T03) that streams too."""
    gateway = fakes.StreamingGateway(fakes.SYMBOLS)
    gateway.connect()
    engine.md.attach(gateway)
    tid = _open(engine, symbol)
    assert engine.md.streams.sync([symbol], ["T03"], 5) == [symbol, "T03"]
    return gateway, tid


def test_a_tick_wakes_the_exits_only_for_a_stock_held_and_only_in_regular_hours(engine):
    gateway, _ = _streaming_position(engine)
    engine.exit_manager.watched = frozenset({"T01"})                  # what the last full pass managed
    engine._tick_exits_on = True
    gateway.tick("T03", 50.0)                                           # a play's stock: not the exits' business
    assert not engine._exit_wake.is_set() and engine._take_ticked() == frozenset()
    gateway.tick("T01", 101.0)
    assert engine._exit_wake.is_set() and engine._take_ticked() == frozenset({"T01"})
    engine._exit_wake.clear()
    engine._tick_exits_on = False                                       # outside regular hours
    gateway.tick("T01", 101.5)
    assert not engine._exit_wake.is_set() and engine._take_ticked() == frozenset()


def test_a_tick_pass_comes_a_second_after_the_last_exits_at_the_soonest_and_asks_for_no_snapshot(engine):
    from autotradebot.engine.engine import tick_exit_wait

    wait, go = tick_exit_wait(now=10.3, last_exit=10.0, deadline=14.0, gap=1.0)
    assert go and abs(wait - 0.7) < 1e-9                                # 0.3 s after the last pass: 0.7 s more
    assert tick_exit_wait(now=11.5, last_exit=10.0, deadline=14.0, gap=1.0) == (0.0, True)
    wait, go = tick_exit_wait(now=13.2, last_exit=13.0, deadline=14.0, gap=1.0)
    assert not go and abs(wait - 0.8) < 1e-9                            # the full pass is due first: wait for it

    gateway, tid = _streaming_position(engine)
    gateway.tick("T01", 107.0)                                          # +1.4R: the stop goes to break-even and a bit
    engine._run_exits(only=frozenset({"T01"}))
    t = engine.repo.get_trade(tid)
    assert t["stop_price"] == 101.55 and "stop->" not in (t["notes"] or "")
    assert gateway.snapshots == 0                                       # priced off the stream


def test_the_sync_loop_runs_the_exits_on_a_tick_between_its_full_passes_and_stops_promptly(engine, monkeypatch):
    from autotradebot.engine import engine as module

    passes, session = [], {"now": clock.Session.REGULAR}
    monkeypatch.setattr(engine, "_sync_orders", lambda: None)
    monkeypatch.setattr(engine, "_check_quit_progress", lambda: None)
    monkeypatch.setattr(engine, "_run_exits", lambda only=None: passes.append((only, time.monotonic())))
    monkeypatch.setattr(module.clock, "current_session", lambda ts=None: session["now"])
    monkeypatch.setattr(engine, "SYNC_S", 0.6)
    monkeypatch.setattr(engine, "EXIT_TICK_GAP_S", 0.2)
    engine.exit_manager.watched = frozenset({"T01"})
    loop = threading.Thread(target=engine._sync_loop, daemon=True)
    loop.start()
    assert _until(lambda: len(passes) == 1) and engine._tick_exits_on   # a full pass, in regular hours
    engine._on_stream_ticks(frozenset({"T01", "T03"}))
    assert _until(lambda: len(passes) == 2)
    (full, t0), (only, t1) = passes
    assert full is None and only == frozenset({"T01"}) and t1 - t0 >= 0.2 - 0.02
    assert _until(lambda: len(passes) == 3)
    assert passes[2][0] is None and passes[2][1] - t0 >= 0.6 - 0.02      # the full pass keeps its turn
    session["now"] = clock.Session.POST
    monkeypatch.setattr(engine, "SYNC_S", 30.0)
    assert _until(lambda: len(passes) == 4) and not engine._tick_exits_on
    engine._on_stream_ticks(frozenset({"T01"}))                         # after hours the full pass reads it
    engine.stop()
    loop.join(2.0)                                                      # not the 30 s to the next full pass
    assert not loop.is_alive() and [only for only, _ in passes[3:]] == [None]


def test_a_tick_pass_comes_a_second_after_the_last_tick_pass_too_not_just_the_last_full_pass(engine, monkeypatch):
    from autotradebot.engine import engine as module

    passes = []
    monkeypatch.setattr(engine, "_sync_orders", lambda: None)
    monkeypatch.setattr(engine, "_check_quit_progress", lambda: None)
    monkeypatch.setattr(engine, "_run_exits", lambda only=None: passes.append((only, time.monotonic())))
    monkeypatch.setattr(module.clock, "current_session", lambda ts=None: clock.Session.REGULAR)
    monkeypatch.setattr(engine, "SYNC_S", 5.0)                          # room for two tick passes before a full one
    monkeypatch.setattr(engine, "EXIT_TICK_GAP_S", 0.4)
    engine.exit_manager.watched = frozenset({"T01"})
    loop = threading.Thread(target=engine._sync_loop, daemon=True)
    loop.start()
    assert _until(lambda: len(passes) == 1)                             # the full pass
    engine._on_stream_ticks(frozenset({"T01"}))
    assert _until(lambda: len(passes) == 2)                             # a tick pass, the gap after the full pass
    engine._on_stream_ticks(frozenset({"T01"}))                         # a busy tape: another tick straight away
    assert _until(lambda: len(passes) == 3)
    engine.stop()
    loop.join(2.0)
    (full, _), (first, t1), (second, t2) = passes
    assert full is None and first == second == frozenset({"T01"})
    assert t2 - t1 >= 0.4 - 0.05                                        # the gap counts from the tick pass as well


def test_the_streamed_prices_that_moved_go_to_the_dashboard_at_most_once_a_second(engine, monkeypatch):
    from autotradebot.engine.engine import SESSION_WORDS

    gateway, _ = _streaming_position(engine)
    sent = []
    monkeypatch.setattr(engine, "_publish", lambda topic, **payload: sent.append((topic, payload, time.monotonic())))
    monkeypatch.setattr(engine, "PRICE_PUSH_S", 0.5)
    loop = threading.Thread(target=engine._price_push_loop, daemon=True)
    loop.start()
    time.sleep(0.1)
    assert sent == []                                                   # nothing streamed: nothing sent
    q = gateway.tick("T01", 101.0)
    assert _until(lambda: len(sent) == 1)
    topic, payload, t0 = sent[0]
    assert topic == "prices.tick" and payload == {"prices": {"T01": {
        "price": 101.0, "at": q.ts.isoformat(), "session": SESSION_WORDS[clock.current_session(q.ts)]}}}
    gateway.tick("T01", 101.5)
    gateway.tick("T03", 50.0)
    gateway.tick("T01", 102.0)
    assert _until(lambda: len(sent) == 2)
    prices, t1 = sent[1][1]["prices"], sent[1][2]
    assert t1 - t0 >= 0.5 - 0.02                                        # one message a second at the most...
    assert {s: p["price"] for s, p in prices.items()} == {"T01": 102.0, "T03": 50.0}   # ...with each stock's latest
    engine.stop()
    loop.join(2.0)
    assert not loop.is_alive() and len(sent) == 2


# ---------------------------------------------------------------- open positions on the dashboard
def test_each_open_position_says_what_rests_at_the_broker_to_close_it(engine):
    """The Open positions tab's protection chip reads the orders the executor placed and follows
    (protective_stops / resting_targets), and its R now and time-stop cells read the record's own fields."""
    engine._venue = "ibkr-paper"
    both, stop_only = _open(engine, "AAA", venue="ibkr-paper"), _open(engine, "BBB", venue="ibkr-paper")
    bare, parked = _open(engine, "CCC", venue="ibkr-paper"), _open(engine, "DDD", venue="paper")
    stop = {"trade_id": both, "symbol": "AAA", "order_id": "11", "qty": 5.0, "stop_price": 95.0}
    target = {"trade_id": both, "symbol": "AAA", "order_id": "12", "qty": 3.0, "limit_price": 110.0}
    engine.executor.native_stops_on = lambda: True
    engine.executor.protective_stops = lambda: [stop, {**stop, "trade_id": stop_only, "symbol": "BBB", "order_id": "21"}]
    engine.executor.resting_targets = lambda: [target]

    rows = {t["id"]: t for t in engine.open_positions()}
    assert rows[both]["protection"] == {"native": True, "stop": stop, "target": target}           # green
    assert rows[stop_only]["protection"]["stop"]["order_id"] == "21" and rows[stop_only]["protection"]["target"] is None
    assert rows[bare]["protection"] == {"native": True, "stop": None, "target": None}              # red: none yet
    assert rows[parked]["protection"] is None                  # another venue's: nothing is placed while it's parked
    read = {"entry_price", "initial_stop_price", "stop_price", "side", "timeframe", "overwatch_at", "managed_exit",
            "pair_id", "broker"}
    assert all(read <= set(t) for t in rows.values())

    engine.executor.native_stops_on = lambda: False            # a venue that rests none: the app watches the price
    engine.executor.protective_stops = lambda: []
    engine.executor.resting_targets = lambda: []
    rows = {t["id"]: t for t in engine.open_positions()}
    assert rows[both]["protection"] == {"native": False, "stop": None, "target": None}
    assert engine.snapshot()["exit_manager"]["intraday_time_stop"] is True     # the countdown shows only while it's on


def test_a_swing_position_says_when_its_time_stop_closes_it_in_trading_days(engine, monkeypatch):
    # the dashboard has no holiday calendar: the server counts the sessions, as the exit manager does - ten from a
    # Thursday entry with Labor Day in between end on the second Thursday after, at the day trades' flatten
    rules = engine.settings.config.exit_manager
    monkeypatch.setattr(rules, "max_swing_hold_days", 10)
    monkeypatch.setattr(rules, "flatten_intraday_before_close_min", 10)
    held, by_hand = _open(engine, "AAA"), _open(engine, "BBB")
    engine.repo.update_trade_risk(by_hand, managed_exit=False)
    stored = engine.repo.open_trades
    monkeypatch.setattr(engine.repo, "open_trades",
                        lambda: [{**t, "entry_time": "2026-09-03T13:40:00"} for t in stored()])
    rows = {t["id"]: t for t in engine.open_positions()}
    assert dt.datetime.fromisoformat(rows[held]["time_stop_at"]) == dt.datetime(2026, 9, 17, 15, 50, tzinfo=clock.NY)
    assert rows[by_hand]["time_stop_at"] is None                    # exits by hand: no time stop closes it
    monkeypatch.setattr(rules, "enabled", False)                    # automatic exits off
    assert {t["time_stop_at"] for t in engine.open_positions()} == {None}


# ---------------------------------------------------------------- what became of a play, in the play log
def test_the_executor_tells_autopilot_about_an_entry_that_bought_nothing_even_after_a_switch(engine):
    assert engine.executor.on_entry_unfilled == engine.autopilot.entry_unfilled
    engine.executor.rebind(engine._broker, venue=engine._venue)
    assert engine.executor.on_entry_unfilled == engine.autopilot.entry_unfilled


def test_autopilot_hears_of_the_entries_taken_over_after_a_restart_even_after_a_switch(engine):
    # they may be taken over by a later order sync, when the broker couldn't list them at the start
    assert engine.executor.on_entries_adopted == engine.autopilot.recognise_entries
    engine.executor.rebind(engine._broker, venue=engine._venue)
    assert engine.executor.on_entries_adopted == engine.autopilot.recognise_entries


def test_what_became_of_a_sent_play_is_saved_without_losing_who_sent_it(engine):
    from autotradebot.scanner.scanner import ScanResult

    p = _play("AAPL")
    engine.repo.record_play(p)
    engine.repo.set_play_status(p.id, "SUBMITTED", "autopilot")
    assert engine.repo.settle_play(p.id, "CANCELED", {"status": "CANCELED", "reason": "not filled within 10 minutes"})
    row = engine.repo.get_play(p.id)
    assert (row["status"], row["decided_by"]) == ("CANCELED", "autopilot")
    assert row["evidence"]["entry_outcome"]["reason"] == "not filled within 10 minutes"

    copy = _play("AAPL")                                                    # a scan's stale copy of the same play
    copy.id = p.id
    engine.repo.record_scan(ScanResult(kind="cycle", plays=[copy]), plays=[copy])
    assert engine.repo.get_play(p.id)["status"] == "CANCELED"              # doesn't undo what happened

    q = _play("MSFT")
    q.suggested_qty = 5
    engine.repo.record_play(q)
    engine.repo.open_trade(q, 100.0, 5, "paper")
    assert not engine.repo.settle_play(q.id, "CANCELED") and engine.repo.get_play(q.id)["status"] == "FILLED"
    assert not engine.repo.settle_play("play_nothing", "CANCELED")


def test_a_setup_already_acted_on_isnt_logged_again_when_a_scan_sees_it(engine, monkeypatch):
    from autotradebot.core.enums import PlayStatus
    from autotradebot.scanner.scanner import ScanResult

    engine.autopilot.enabled = False
    found = []

    def cycle(fast=False):
        found.append(_play("AAPL"))
        return ScanResult(kind="cycle", symbols=["AAPL"], plays=[found[-1]])

    monkeypatch.setattr(engine.scanner, "run_cycle", cycle)
    engine._run_scan("cycle")
    engine._run_scan("cycle")                                               # the same setup again: one play, confirmed
    pid = found[0].id
    assert found[1].id == pid and engine.repo.get_play(pid)["confirmations"] == 2
    engine.board.get(pid).status = PlayStatus.SUBMITTED                     # sent...
    engine.repo.set_play_status(pid, "SUBMITTED", "autopilot")
    engine._run_scan("cycle")                                               # ...and seen again: not offered, not logged
    assert found[2].id != pid and engine.repo.get_play(found[2].id) is None
    assert engine.repo.get_play(pid)["status"] == "SUBMITTED"


def test_a_play_already_sent_cant_be_dismissed_and_one_never_logged_is_logged_when_it_is(engine):
    from autotradebot.core.enums import PlayStatus

    p = _play("AAPL")
    engine.board.replace([p])                                               # found by a quick re-check: no row yet
    assert engine.repo.get_play(p.id) is None
    assert engine.reject_play(p.id)["ok"] and engine.repo.get_play(p.id)["status"] == "REJECTED"

    q = _play("MSFT")
    engine.board.replace([q])
    q.status = PlayStatus.SUBMITTED
    out = engine.reject_play(q.id)
    assert not out["ok"] and "already gone out" in out["reason"] and q.status is PlayStatus.SUBMITTED

    gone = _play("TSLA")                                                    # off the board, its row says it was sent
    engine.repo.record_play(gone)
    engine.repo.set_play_status(gone.id, "SUBMITTED", "autopilot")
    assert not engine.reject_play(gone.id)["ok"]
    assert (engine.repo.get_play(gone.id)["status"], engine.repo.get_play(gone.id)["decided_by"]) == ("SUBMITTED",
                                                                                                    "autopilot")


def test_a_click_is_answered_once_the_order_is_out_and_autopilot_still_reads_the_account_first(engine, monkeypatch):
    """The dashboard's Yes doesn't wait for an account read: the snapshot loop is woken to read and send it.
    Autopilot's approval, on the scan thread, still reads it before it goes on - its next play is sized on it."""
    web, auto = _play("AAA"), _play("BBB")
    engine.board.replace([web, auto])
    monkeypatch.setattr(engine, "assess_play",
                        lambda pid: {"ok": True, "can_execute": True, "reasons": [], "order_plan": {}})
    monkeypatch.setattr(engine, "_chase_check", lambda p, plan, seen, **kw: None)
    monkeypatch.setattr(engine.executor, "execute_play", lambda p, account, **kw: {"ok": True, "status": "SUBMITTED"})
    reads, read_now = [], threading.Event()

    def read():                                                             # a slow account read, as IBKR's can be
        reads.append(threading.current_thread().name)
        read_now.wait(10)
        return False

    monkeypatch.setattr(engine, "_refresh_account", read)
    loop = threading.Thread(target=engine._snapshot_loop, name="snapshot-loop", daemon=True)
    loop.start()
    assert _until(lambda: reads == ["snapshot-loop"])                       # its own first pass, held up
    started = time.monotonic()
    assert engine.approve_play(web.id)["ok"]
    assert time.monotonic() - started < 5 and reads == ["snapshot-loop"]    # answered without a read of its own
    read_now.set()                                                          # the first pass finishes...
    assert _until(lambda: reads == ["snapshot-loop"] * 2)                   # ...and the loop, woken, reads again at once

    assert engine.approve_play(auto.id, operator="autopilot")["ok"]
    assert reads[-1] == threading.current_thread().name != "snapshot-loop"   # read before it returned
    engine._stop.set()
    engine._snapshot_wake.set()
    loop.join(5)
    assert not loop.is_alive()


def _until(check, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return False


# ---------------------------------------------------------------- confirmations counted on candles
def test_any_scan_on_a_newer_candle_confirms_a_day_play_and_the_setting_turns_it_off(engine, monkeypatch):
    import pandas as pd
    from autotradebot.scanner.scanner import ScanResult

    engine.autopilot.enabled = False
    opened = pd.Timestamp("2026-03-02 10:00", tz="America/New_York")

    def seen(kind, minutes):
        p = _play("AAA")
        p.timeframe = Timeframe.INTRADAY
        p.evidence["bar_at"] = (opened + pd.Timedelta(minutes=minutes)).isoformat()
        return ScanResult(kind=kind, symbols=["AAA"], plays=[p])

    candle = {"at": 0}
    monkeypatch.setattr(engine.scanner, "run_cycle", lambda fast=False: seen("cycle", candle["at"]))
    monkeypatch.setattr(engine.scanner, "run_plays", lambda symbols: seen("plays", candle["at"]))

    def count():
        [p] = engine.board.plays.values()
        return p.confirmations

    engine._run_scan("cycle")
    engine._run_scan("cycle")                                  # the same candle read again
    assert count() == 1
    candle["at"] = 5
    engine._run_scan("plays")                                  # a newer one, found by the quick re-check
    assert count() == 2
    engine._run_scan("cycle")
    assert count() == 2

    engine.set_autopilot(confirm_on_new_candle=False)          # counting scans, as before
    candle["at"] = 10
    engine._run_scan("plays")
    assert count() == 2                                        # a quick re-check isn't a scan confirming it
    engine._run_scan("cycle")
    engine._run_scan("cycle")
    assert count() == 4


def test_a_day_play_reaching_autopilots_confirmations_is_stamped_and_logged_with_it(engine, monkeypatch):
    """The scans stamp the moment a day play's confirmations reach Autopilot's minimum - when Autopilot would
    take it - and the play-log row carries it, so the review follows a play not taken from then."""
    import pandas as pd
    from autotradebot.scanner.scanner import ScanResult

    engine.autopilot.enabled, engine.autopilot.min_confirmations = False, 3
    opened = pd.Timestamp("2026-03-02 10:00", tz="America/New_York")
    candle = {"at": 0}

    def seen(fast=False):
        p = _play("AAA")
        p.timeframe = Timeframe.INTRADAY
        p.evidence["bar_at"] = (opened + pd.Timedelta(minutes=candle["at"])).isoformat()
        return ScanResult(kind="cycle", symbols=["AAA"], plays=[p])

    monkeypatch.setattr(engine.scanner, "run_cycle", seen)
    for at in (0, 5):
        candle["at"] = at
        engine._run_scan("cycle")
    [p] = engine.board.plays.values()
    assert p.confirmations == 2 and "confirmed_at" not in p.evidence       # Autopilot asks for three
    candle["at"] = 10
    engine._run_scan("cycle")
    [p] = engine.board.plays.values()
    stamped = p.evidence["confirmed_at"]
    assert p.confirmations == 3 and p.evidence["as_confirmed"]["confirmations"] == 3
    assert engine.repo.get_play(p.id)["evidence"]["confirmed_at"] == stamped
    candle["at"] = 15
    engine._run_scan("cycle")
    assert engine.repo.get_play(p.id)["evidence"]["confirmed_at"] == stamped   # the first time it got there


def test_a_last_look_that_refuses_an_entry_is_kept_with_its_play(engine, monkeypatch):
    """The quote a refusing last look read is logged with the play - the review charges the spread it saw -
    and the first refusal is the one kept."""
    p = _play("T07")
    engine.board.replace([p])
    monkeypatch.setattr(engine, "assess_play",
                        lambda pid: {"ok": True, "can_execute": True, "reasons": [], "order_plan": {}})
    quotes = iter([(99.9, 100.1), (99.0, 101.0)])

    def refuse(play, plan, seen, **_):
        bid, ask = next(quotes)
        seen.update(mid=(bid + ask) / 2, bid=bid, ask=ask, spread_bps=round((ask - bid) / 100.0 * 1e4, 2))
        return "the spread is too dear to cross"

    monkeypatch.setattr(engine, "_chase_check", refuse)
    monkeypatch.setattr(engine.executor, "execute_play", lambda *a, **k: pytest.fail("a refused entry never goes out"))
    out = engine.approve_play(p.id, operator="autopilot")
    assert not out["ok"] and out["reason"] == "the spread is too dear to cross" and not out["unread"]
    look = engine.repo.get_play(p.id)["evidence"]["last_look"]
    assert (look["by"], look["why"], look["bid"], look["ask"], look["spread_bps"]) == (
        "autopilot", "the spread is too dear to cross", 99.9, 100.1, 20.0)
    assert not engine.approve_play(p.id)["ok"]                              # a second refusal...
    assert engine.repo.get_play(p.id)["evidence"]["last_look"] == look      # ...leaves the first
    assert engine.repo.get_play(p.id)["status"] == "PROPOSED"


def test_the_strategies_panel_says_when_a_day_setup_fires_on_one_candle(engine, monkeypatch):
    key = next(s.key for s in engine.scanner.strategies if s.timeframe is Timeframe.INTRADAY)
    monkeypatch.setattr(engine.replay, "one_candle_setups", lambda: [key])
    engine.autopilot.min_confirmations, engine.autopilot.confirm_on_new_candle = 2, True
    assert "fires on one candle" in engine.replay_state()["proof"][key]
    engine.autopilot.confirm_on_new_candle = False                        # counting scans: the usual proof text
    assert "fires on one candle" not in engine.replay_state()["proof"][key]
    engine.autopilot.confirm_on_new_candle, engine.autopilot.min_confirmations = True, 1
    assert "fires on one candle" not in engine.replay_state()["proof"][key]


def test_every_topic_the_app_publishes_has_a_handler_in_the_dashboard():
    """A topic the dashboard ignores is news nobody sees - a stop for the day, a disarmed engine, a skipped play."""
    app = Path(__file__).resolve().parents[1] / "autotradebot"
    published = {m.group(1) for f in app.rglob("*.py")
                 for m in re.finditer(r'(?:_publish|\.publish)\(\s*"([\w.]+)"', f.read_text(encoding="utf-8"))}
    handled = set(re.findall(r'case "([\w.]+)"', (app / "web" / "js" / "events.js").read_text(encoding="utf-8")))
    assert len(published) > 50                                    # the search found the app's topics
    assert sorted(published - handled) == []


#: every panel, popup or drawer about a stock: the script that draws it and the functions that open it
PRICE_PANELS = {"plays.js": ["drawDetail"], "chart.js": ["openChart"], "movers.js": ["openMoverChart"],
                "signals.js": ["openStock"], "blotter.js": ["renderRecord", "confirmExit", "confirmUntrackedExit"],
                "pairs.js": ["openChart"]}


def test_every_panel_about_a_stock_keeps_its_market_price_fresh():
    """A play's panel and chart, its stock on the Signals page, an open trade's record, an exit's confirmation,
    a mover's chart and a pair's chart each show the stock's price through the one shared helper, which asks
    the route the server has for it."""
    web = Path(__file__).resolve().parents[1] / "autotradebot" / "web" / "js"
    helper = (web / "price.js").read_text(encoding="utf-8")
    assert "/api/price/${" in helper and "export function watchPrice" in helper
    assert '@app.get("/api/price/{symbol}")' in (web.parents[1] / "server" / "app.py").read_text(encoding="utf-8")
    for script, openers in PRICE_PANELS.items():
        source = (web / script).read_text(encoding="utf-8")
        assert 'import { watchPrice } from "./price.js";' in source, script
        for name in openers:
            # the function's body, up to its closing brace at the start of a line
            body = re.search(rf"^(?:export )?(?:async )?function {name}\(.*?^\}}", source, re.S | re.M)
            assert body and "watchPrice(" in body.group(0), f"{script} {name}"


def test_every_name_a_dashboard_script_imports_is_one_the_script_it_names_exports():
    """The scripts load as ES modules: one missing export and the whole dashboard fails to start."""
    web = Path(__file__).resolve().parents[1] / "autotradebot" / "web" / "js"
    scripts = {f.name: f.read_text(encoding="utf-8") for f in web.glob("*.js")}
    exports = {name: set(re.findall(r"^export (?:async )?(?:function|const) ([\w$]+)", src, re.M))
               for name, src in scripts.items()}
    imports = [(name, target, {n.strip() for n in names.split(",") if n.strip()}) for name, src in scripts.items()
               for names, target in re.findall(r'^import \{([^}]*)\} from "\./([\w.]+)";', src, re.M)]
    assert len(imports) > 80                                           # the search found the scripts' imports
    assert [(name, target, sorted(wanted - exports[target])) for name, target, wanted in imports
            if wanted - exports[target]] == []


def test_a_click_that_wakes_the_snapshot_loop_leaves_the_position_check_to_its_usual_turn(engine, monkeypatch):
    from autotradebot.engine import engine as module

    checks, now = [], {"t": 1_000.0}
    monkeypatch.setattr(engine, "_reconcile_open_trades", lambda force=False: checks.append(now["t"]) or [])
    monkeypatch.setattr(module.time, "monotonic", lambda: now["t"])
    engine._reconcile_if_due()                                     # a scheduled pass
    now["t"] += 1.0
    engine._reconcile_if_due()                                     # a pass a click woke a second later
    assert checks == [1_000.0]
    now["t"] += engine.RECONCILE_MIN_GAP_S
    engine._reconcile_if_due()                                     # the next scheduled pass checks again
    assert checks == [1_000.0, 1_000.0 + 1.0 + engine.RECONCILE_MIN_GAP_S]
