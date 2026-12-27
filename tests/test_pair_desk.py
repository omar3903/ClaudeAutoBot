"""The pair desk on the simulator: both legs go on together, come off together, and a pair is
never left half on."""

from __future__ import annotations

import dataclasses
import os
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from autotradebot.brokers.base import BrokerError, OrderOutcomeUnknown, OrderRejected
from autotradebot.brokers.paper_adapter import PaperBroker
from autotradebot.config import PairsCfg
from autotradebot.core.enums import Side
from autotradebot.core.models import Position
from autotradebot.data.market_data import quote_from_price
from autotradebot.execution.executor import Executor
from autotradebot.execution.exit_manager import ExitManager
from autotradebot.pairs import desk as desk_module
from autotradebot.pairs.desk import PairDesk
from autotradebot.pairs.model import LONG_SPREAD, PairModel
from autotradebot.util import clock

SILENT = SimpleNamespace(publish=lambda *a, **k: None)
VENUE = "pairdesk-test"
EXECUTION = SimpleNamespace(limit_offset_bps=5.0, default_order_type="LIMIT", time_in_force="DAY", bracket_orders=True)


class _Broker(PaperBroker):
    """The simulator, except that some stocks can't be shorted."""

    def __init__(self, prices, no_short=()):
        super().__init__(quote=lambda s: quote_from_price(s, prices[s]), starting_cash=1_000_000.0, slippage_bps=0.0)
        self.no_short = set(no_short)

    def place_order(self, req):
        if req.is_entry and req.side is Side.SHORT and req.symbol in self.no_short:
            raise OrderRejected(f"{req.symbol} can't be borrowed")
        return super().place_order(req)


def _closes(first, second, n=40):
    """Daily closes whose spread wobbles around zero: the first stock 0.5% either side of 100,
    the second steady at 50."""
    idx = pd.DatetimeIndex([pd.Timestamp(d, tz="America/New_York")
                            for d in sorted(clock.last_n_sessions(clock.prev_trading_day(clock.session_date()), n))])
    a = 100 * np.exp(0.005 * (-1) ** np.arange(n))
    return {first: pd.DataFrame({"close": a, "volume": 1e6}, index=idx),
            second: pd.DataFrame({"close": np.full(n, 50.0), "volume": 1e6}, index=idx)}


def _model(first, second):
    return PairModel(first=first, second=second, hedge=1.0, half_life=5.0, lookback=10, entry_z=1.5, exit_z=0.0,
                     stop_z=3.5, time_stop_days=10, adf_stat=-4.0, correlation=0.9, crossings=12, group="Test")


@pytest.fixture
def setup(repo, tmp_path, monkeypatch):
    from autotradebot.persistence.db import DB

    # a database of its own - these trades would otherwise count in other tests' P/L
    DB.init(url=f"sqlite:///{(tmp_path / 'pairs.sqlite').as_posix()}")
    DB.create_all()
    DB.engine.dispose()                   # fresh connections, so SQLite enforces foreign keys as the app's do
    monkeypatch.setattr(desk_module.clock, "current_session", lambda *a: clock.Session.REGULAR)

    def build(first, second, no_short=()):
        prices = {first: 100.0 * np.exp(-0.03), second: 50.0}          # the spread has dropped: long it
        broker = _Broker(prices, no_short)
        broker.connect()
        executor = Executor(broker, repo, EXECUTION, bus=SILENT, venue=VENUE)
        desk = PairDesk(repo, PairsCfg(), tmp_path / f"{first}.json", bus=SILENT)
        desk.models = [_model(first, second)]
        frames = _closes(first, second)

        def enter():
            return desk.enter(f"{first}/{second}", executor=executor, account=broker.get_account(), prices=prices,
                              closes=frames.get, risk_dollars=1_000.0, max_leg_value=200_000.0,
                              buying_power=2_000_000.0, holding=[], venue=VENUE)
        return SimpleNamespace(desk=desk, executor=executor, broker=broker, prices=prices, frames=frames, enter=enter)
    yield build
    DB.engine.dispose()
    DB.init(url=os.environ["DATABASE_URL"])


def _record(repo, pid):
    return repo.get_pair_trade(pid)


def test_both_legs_go_on_together_and_the_exit_manager_leaves_them_to_the_desk(setup, repo):
    s = setup("PDA", "PDB")
    out = s.enter()
    rec = _record(repo, out["pair_trade_id"])
    assert out["ok"] and rec["status"] == "OPEN" and rec["side"] == LONG_SPREAD
    legs = {t["symbol"]: t for t in repo.trades_for_pair(rec["id"])}
    assert legs["PDA"]["side"] == "LONG" and legs["PDB"]["side"] == "SHORT"
    assert all(t["stop_price"] is None and t["target_price"] is None and not t["managed_exit"] for t in legs.values())
    assert all(repo.get_play(t["play_id"])["status"] == "FILLED" for t in legs.values())      # each leg's play is on record
    exits = ExitManager(repo, s.executor, quote_fn=s.broker.get_quote,
                        cfg=SimpleNamespace(enabled=True), bus=SILENT, venue=VENUE)
    assert exits.run_once() == [] and all(t["status"] == "OPEN" for t in repo.trades_for_pair(rec["id"]))
    assert not s.enter()["ok"]                                                   # already on
    s.desk.close(rec["id"], s.executor)
    s.desk.manage(s.executor, s.prices, s.frames.get, in_window=False)


def test_a_check_between_the_two_orders_leaves_the_pair_to_go_on(setup, repo, monkeypatch):
    # the desk's own pass runs on another thread than a click on Enter, so it can come in between the two sends
    s = setup("PEA", "PEB")
    send, sent = s.desk._send, []

    def send_with_a_pass_after_the_first(executor, leg, account):
        out = send(executor, leg, account)
        sent.append(leg.symbol)
        if len(sent) == 1:
            s.desk.sync(executor)
        return out

    monkeypatch.setattr(s.desk, "_send", send_with_a_pass_after_the_first)
    out = s.enter()
    rec = _record(repo, out["pair_trade_id"])
    assert sent == ["PEA", "PEB"] and rec["status"] == "OPEN", rec["notes"]
    assert [t["status"] for t in repo.trades_for_pair(rec["id"])] == ["OPEN", "OPEN"]


def test_back_at_the_mean_both_legs_come_off_and_the_pair_books_its_result_in_r(setup, repo):
    s = setup("PDC", "PDD")
    pid = s.enter()["pair_trade_id"]
    s.prices["PDC"] = 100.0                                                      # the spread is back
    assert s.desk.manage(s.executor, s.prices, s.frames.get, in_window=False) == []   # decided near the close only
    acted = s.desk.manage(s.executor, s.prices, s.frames.get, in_window=True)
    assert [a["reason"] for a in acted] == ["mean"]
    s.desk.manage(s.executor, s.prices, s.frames.get, in_window=True)
    rec = _record(repo, pid)
    assert rec["status"] == "CLOSED" and rec["exit_reason"] == "mean" and rec["realized_pl"] > 0 and rec["r_multiple"] > 0
    assert all(t["status"] == "CLOSED" for t in repo.trades_for_pair(pid))


def test_a_pair_losing_twice_its_planned_risk_is_closed_at_once(setup, repo):
    s = setup("PDE", "PDF")
    pid = s.enter()["pair_trade_id"]
    s.prices["PDE"] = s.prices["PDE"] * 0.85                                     # the spread keeps falling, hard
    acted = s.desk.manage(s.executor, s.prices, s.frames.get, in_window=False)
    assert [a["reason"] for a in acted] == ["emergency-stop"]
    s.desk.manage(s.executor, s.prices, s.frames.get, in_window=False)
    assert _record(repo, pid)["status"] == "CLOSED"


def test_a_pair_opened_in_another_account_waits_for_it_and_takes_no_place_here(setup, repo, monkeypatch):
    s = setup("PYA", "PYB")
    s.desk.cfg.max_open_pairs = 1
    monkeypatch.setitem(repo.accounts, VENUE, "DU1110001")
    pid = s.enter()["pair_trade_id"]
    monkeypatch.setitem(repo.accounts, VENUE, "DU2220002")
    s.prices["PYA"] = 100.0                                                      # the spread is back: due to be closed
    assert s.desk.manage(s.executor, s.prices, s.frames.get, in_window=True) == []
    out = s.desk.close(pid, s.executor)
    assert not out["ok"] and "another IBKR account" in out["reason"]
    assert _record(repo, pid)["status"] == "OPEN"                                # as it was, for when the account is back
    s.prices["PYA"] = 100.0 * np.exp(-0.03)
    second = s.enter()                                                           # one place, and it is free here
    assert second["ok"] and not s.enter()["ok"]
    s.desk.close(second["pair_trade_id"], s.executor)
    s.desk.manage(s.executor, s.prices, s.frames.get, in_window=False)

    monkeypatch.setitem(repo.accounts, VENUE, "DU1110001")
    s.prices["PYA"] = 100.0
    acted = s.desk.manage(s.executor, s.prices, s.frames.get, in_window=True)
    assert [(a["pair_trade_id"], a["reason"]) for a in acted] == [(pid, "mean")]


def test_a_leg_that_cant_be_sent_unwinds_the_other(setup, repo):
    s = setup("PDG", "PDH", no_short=["PDH"])
    out = s.enter()
    assert not out["ok"] and "PDH" in out["reason"]
    [rec] = [r for r in repo.pair_trades(limit=20) if r["pair"] == "PDG/PDH"]
    assert rec["status"] == "FAILED" and all(t["status"] == "CLOSED" for t in repo.trades_for_pair(rec["id"]))
    position = s.broker.get_account().position("PDG")
    assert position is None or abs(position.quantity) < 1e-9


class _SlowBroker(_Broker):
    """The simulator answering as IBKR does: a send comes back SUBMITTED, though a market order fills at once - the app
    hears of the fill when it next asks about the order. ``fails``: what sending a stock's order raises."""

    def __init__(self, prices, fails):
        super().__init__(prices)
        self.fails = dict(fails)

    def place_order(self, req):
        if req.is_entry and req.symbol in self.fails:
            raise self.fails[req.symbol]
        return dataclasses.replace(super().place_order(req), status="SUBMITTED", filled_qty=0.0, fills=[])


@pytest.mark.parametrize("why", [OrderRejected("PXB can't be borrowed"), OrderOutcomeUnknown("no answer within 10 s")])
def test_a_leg_the_app_hasnt_heard_filled_is_booked_and_closed_when_the_other_leg_cant_be_sent(setup, repo, why):
    s = setup("PXA", "PXB")
    broker = _SlowBroker(s.prices, {"PXB": why})
    broker.connect()
    s.executor.broker = s.broker = broker
    out = s.enter()
    assert not out["ok"]
    assert _held(s, "PXA") > 0 and [w["symbol"] for w in s.executor.working_entries()][:1] == ["PXA"]   # still followed
    for _ in range(3):                                                           # the app runs on
        s.executor.sync_open_orders()
        s.desk.sync(s.executor)
        s.desk.manage(s.executor, s.prices, s.frames.get, in_window=False)
    assert abs(_held(s, "PXA")) < 1e-9
    [rec] = [r for r in repo.pair_trades(limit=20) if r["pair"] == "PXA/PXB"]
    [leg] = repo.trades_for_pair(rec["id"])
    assert rec["status"] == "FAILED" and (leg["status"], leg["exit_reason"]) == ("CLOSED", "pair-unwind")
    said = "PXB order got no answer (" if isinstance(why, OrderOutcomeUnknown) else "PXB order wasn't sent ("
    assert said in rec["notes"] and rec["notes"].endswith("so the PXA leg is being closed again.")


def test_a_leg_that_filled_in_part_is_booked_and_closed_when_the_legs_dont_both_fill_in_time(setup, repo, monkeypatch):
    s = setup("PXC", "PXD")
    broker = _SlowBroker(s.prices, {})
    broker.connect()
    s.executor.broker = s.broker = broker
    ended, asked, told = set(), broker.get_order, broker.cancel_order
    broker.cancel_order = lambda oid: (told(oid), ended.add(oid))

    def part(oid):                                                               # both legs stop at 100 shares
        res = asked(oid)
        if res.submitted_qty <= 100:
            return res                                                           # (the exits fill whole)
        return dataclasses.replace(res, status="CANCELED" if oid in ended else "WORKING", filled_qty=100, fills=[])

    broker.get_order = part
    out = s.enter()
    s.executor.sync_open_orders()
    assert out["status"] == "ENTERING" and [w["filled"] for w in s.executor.working_entries()] == [100, 100]
    monkeypatch.setattr(desk_module, "ENTRY_TIMEOUT_S", -1.0)                    # their time is up
    s.desk.sync(s.executor)
    s.executor.sync_open_orders()                                                # what filled is booked...
    legs = repo.trades_for_pair(out["pair_trade_id"])
    assert {t["symbol"]: t["quantity"] for t in legs} == {"PXC": 100, "PXD": 100}
    s.desk.manage(s.executor, s.prices, s.frames.get, in_window=False)           # ...and closed: the pair is over
    s.executor.sync_open_orders()
    assert {t["status"] for t in repo.trades_for_pair(out["pair_trade_id"])} == {"CLOSED"}


class _WaitingBroker(_Broker):
    """The simulator holding on to orders as IBKR may: the ones of a stock in ``waiting`` work until ``let`` fills them,
    whether or not the app runs. Its executions carry the order's tag, by which the app knows them again."""

    def __init__(self, prices):
        super().__init__(prices)
        self.waiting = set()

    def _try_fill(self, order):
        if order.req.symbol not in self.waiting:
            super()._try_fill(order)

    def let(self, *symbols):
        self.waiting -= set(symbols)
        self.poll()

    def get_fills(self, symbol=None, timeout=15.0):
        return [dataclasses.replace(f, tag=o.req.client_tag) for o in self._orders.values() for f in o.fills
                if symbol in (None, f.symbol)]

    def exits(self):
        return [o.req.symbol for o in self._orders.values() if not o.req.is_entry]


def _left_entering(setup, first, second):
    """A pair whose legs' orders are both working at the broker, its fills not heard yet."""
    s = setup(first, second)
    s.broker = _WaitingBroker(s.prices)
    s.broker.waiting = {first, second}
    s.broker.connect()
    s.executor.broker = s.broker
    out = s.enter()
    assert out["ok"] and out["status"] == "ENTERING"
    s.pid = out["pair_trade_id"]
    return s


def _restart(s, repo, tmp_path):
    """The app starts again: an executor and a desk that know only what is on record and what the broker tells."""
    s.executor = Executor(s.broker, repo, EXECUTION, bus=SILENT, venue=VENUE)
    s.executor.adopt_working_orders()
    s.desk = PairDesk(repo, PairsCfg(), tmp_path / "none.json", bus=SILENT)


def _legs(repo, pid):
    return {t["symbol"]: t for t in repo.trades_for_pair(pid)}


def test_legs_that_filled_while_the_app_was_off_are_booked_as_legs_of_their_pair(setup, repo, tmp_path):
    s = _left_entering(setup, "PRA", "PRB")
    s.broker.let("PRA", "PRB")                                                   # the app is off
    _restart(s, repo, tmp_path)
    s.executor.sync_open_orders()
    legs = _legs(repo, s.pid)
    assert {k: (t["side"], t["quantity"]) for k, t in legs.items()} == {
        "PRA": ("LONG", _held(s, "PRA")), "PRB": ("SHORT", -_held(s, "PRB"))}
    assert all(t["stop_price"] is None and t["target_price"] is None and not t["managed_exit"] for t in legs.values())
    assert [t for t in repo.open_trades() if t["symbol"] in ("PRA", "PRB") and not t["pair_id"]] == []


def test_legs_taken_over_still_working_are_booked_as_legs_of_their_pair_when_they_fill(setup, repo, tmp_path):
    s = _left_entering(setup, "PRC", "PRD")
    _restart(s, repo, tmp_path)
    assert {(w["symbol"], w["pair_id"]) for w in s.executor.working_entries()} == {("PRC", s.pid), ("PRD", s.pid)}
    s.executor.sync_open_orders()
    assert _legs(repo, s.pid) == {}
    s.broker.let("PRC", "PRD")
    s.executor.sync_open_orders()
    legs = _legs(repo, s.pid)
    assert sorted(legs) == ["PRC", "PRD"] and all(t["stop_price"] is None for t in legs.values())


def _passes(s, n=3):
    """The app's own passes: the order sync, then the desk's."""
    for _ in range(n):
        s.executor.sync_open_orders()
        s.desk.sync(s.executor)
        s.desk.manage(s.executor, s.prices, s.frames.get, in_window=False)


@pytest.mark.parametrize("booked", [(), ("PSA",)])
def test_a_pair_whose_legs_filled_while_the_app_was_off_is_on_once_they_are_booked(setup, repo, tmp_path, booked):
    s = _left_entering(setup, "PSA", "PSB")
    s.broker.let(*booked)
    s.executor.sync_open_orders()                                                # what the app heard before it stopped
    s.broker.let("PSA", "PSB")
    _restart(s, repo, tmp_path)
    for _ in range(3):                                                           # the desk's pass comes round first
        s.desk.sync(s.executor)
    assert _record(repo, s.pid)["status"] == "ENTERING" and s.broker.exits() == []
    _passes(s)
    rec, legs = _record(repo, s.pid), _legs(repo, s.pid)
    assert rec["status"] == "OPEN" and s.broker.exits() == []
    assert (rec["trade_first_id"], rec["trade_second_id"]) == (legs["PSA"]["id"], legs["PSB"]["id"])
    assert (rec["qty_first"], rec["qty_second"]) == (_held(s, "PSA"), -_held(s, "PSB"))


def test_a_leg_whose_row_never_heard_that_it_was_sent_is_looked_for_at_the_start_too(
        setup, repo, tmp_path, monkeypatch):
    settle = repo.settle_play

    def refused(play_id, status, outcome=None):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(repo, "settle_play", refused)                            # as the orders go out
    s = _left_entering(setup, "PST", "PSU")
    monkeypatch.setattr(repo, "settle_play", settle)
    s.broker.let("PST", "PSU")
    _restart(s, repo, tmp_path)
    _passes(s)
    assert _record(repo, s.pid)["status"] == "OPEN" and sorted(_legs(repo, s.pid)) == ["PST", "PSU"]


def test_a_pair_waits_for_as_long_as_what_filled_while_the_app_was_off_cant_be_read(setup, repo, tmp_path, monkeypatch):
    s = _left_entering(setup, "PSC", "PSD")
    s.broker.let("PSC")
    s.executor.sync_open_orders()
    s.broker.let("PSD")
    _restart(s, repo, tmp_path)
    read = s.broker.get_fills

    def unread(*args, **kwargs):
        raise BrokerError("no answer in time")

    monkeypatch.setattr(s.broker, "get_fills", unread)
    monkeypatch.setattr(s.executor, "ENTRY_LOOK_RETRY_S", 0.0)
    _passes(s)
    assert _record(repo, s.pid)["status"] == "ENTERING" and _held(s, "PSC") > 0 and s.broker.exits() == []
    monkeypatch.setattr(s.broker, "get_fills", read)
    _passes(s)
    assert _record(repo, s.pid)["status"] == "OPEN" and s.broker.exits() == []


def test_a_leg_isnt_sold_while_the_account_holds_the_others_shares_with_no_record_of_them(
        setup, repo, tmp_path, monkeypatch):
    s = _left_entering(setup, "PSV", "PSW")
    s.broker.let("PSV")
    s.executor.sync_open_orders()                                                # one leg booked, then the app stops
    s.broker.let("PSW")
    monkeypatch.setattr(s.broker, "get_fills", lambda *a, **k: [])               # started a day later: none listed
    _restart(s, repo, tmp_path)
    account = s.broker.get_account

    def unread():
        raise BrokerError("no answer in time")

    for read in (account, unread, account):                                      # (not known isn't "none held")
        monkeypatch.setattr(s.broker, "get_account", read)
        _passes(s)
        assert _record(repo, s.pid)["status"] == "ENTERING" and s.broker.exits() == []
    assert s.executor.flatten_untracked("PSW", "SHORT", -_held(s, "PSW"))        # its own Exit on the dashboard
    _passes(s)
    assert _record(repo, s.pid)["status"] == "FAILED" and _held(s, "PSV") == _held(s, "PSW") == 0


@pytest.mark.parametrize("gone, held", [("PSE", "PSF"), ("PSF", "PSE")])
def test_what_filled_is_closed_when_the_other_leg_ended_while_the_app_was_off(setup, repo, tmp_path, gone, held):
    s = _left_entering(setup, "PSE", "PSF")
    s.broker.let(held)
    for o in s.broker.list_orders("WORKING"):
        s.broker.cancel_order(o.order_id)
    _restart(s, repo, tmp_path)
    assert abs(_held(s, held)) > 0
    _passes(s)
    [leg] = repo.trades_for_pair(s.pid)
    assert (leg["symbol"], leg["status"], leg["exit_reason"]) == (held, "CLOSED", "pair-unwind")
    assert _record(repo, s.pid)["status"] == "FAILED" and _held(s, held) == _held(s, gone) == 0


def test_a_leg_still_working_at_the_start_gets_its_time_to_fill(setup, repo, tmp_path):
    s = _left_entering(setup, "PSG", "PSH")
    s.broker.let("PSG")
    _restart(s, repo, tmp_path)
    _passes(s)
    assert _record(repo, s.pid)["status"] == "ENTERING" and s.broker.exits() == [] and _held(s, "PSG") > 0
    s.broker.let("PSH")
    _passes(s)
    assert _record(repo, s.pid)["status"] == "OPEN" and s.broker.exits() == []


@pytest.mark.parametrize("ending, first, second", [("CANCELED", "PTA", "PTB"), ("REJECTED", "PTC", "PTD")])
def test_a_leg_the_broker_ended_unfilled_has_the_other_closed_whatever_else_is_held_of_its_stock(
        setup, repo, ending, first, second):
    s = _left_entering(setup, first, second)
    s.broker._positions[first] = Position(symbol=first, quantity=100.0, avg_price=90.0)     # bought outside the app
    ordered = next(o for o in s.broker._orders.values() if o.req.symbol == first)
    s.broker.cancel_order(ordered.id)
    ordered.status = ending
    s.broker.let(second)
    _passes(s)
    assert _record(repo, s.pid)["status"] == "FAILED" and s.broker.exits() == [second]
    assert _held(s, first) == 100 and _held(s, second) == 0


def test_a_leg_the_first_list_of_orders_left_out_is_taken_over_once_it_shows(setup, repo, tmp_path, monkeypatch):
    s = _left_entering(setup, "PSX", "PSY")
    s.broker.let("PSX")
    listed = s.broker.list_orders
    monkeypatch.setattr(s.broker, "list_orders", lambda status=None: [])         # just connected: still reloading
    _restart(s, repo, tmp_path)
    monkeypatch.setattr(s.broker, "list_orders", listed)
    _passes(s, 1)
    assert _record(repo, s.pid)["status"] == "ENTERING" and s.broker.exits() == []
    _passes(s)
    assert [w["symbol"] for w in s.executor.working_entries()] == ["PSY"] and s.broker.exits() == []
    s.broker.let("PSY")
    _passes(s)
    assert _record(repo, s.pid)["status"] == "OPEN" and s.broker.exits() == []


def test_a_leg_still_working_after_that_time_is_called_off_and_the_other_closed(setup, repo, tmp_path, monkeypatch):
    s = _left_entering(setup, "PSI", "PSJ")
    s.broker.let("PSJ")
    _restart(s, repo, tmp_path)
    _passes(s)
    monkeypatch.setattr(desk_module, "ENTRY_TIMEOUT_S", -1.0)
    _passes(s)
    assert _record(repo, s.pid)["status"] == "FAILED" and _held(s, "PSI") == _held(s, "PSJ") == 0
    assert s.broker.list_orders("WORKING") == [] and s.executor.working_entries() == []


def test_a_pair_being_entered_as_the_connection_is_made_again_waits_for_its_legs_too(setup, repo, monkeypatch):
    s = _left_entering(setup, "PSK", "PSL")
    s.broker.let("PSK", "PSL")                                                   # filled as the connection was lost
    s.executor.rebind(s.broker, venue=VENUE)                                     # what was followed is let go
    monkeypatch.setattr(desk_module, "ENTRY_TIMEOUT_S", -1.0)                    # its time is up meanwhile
    s.desk.sync(s.executor)
    assert _record(repo, s.pid)["status"] == "ENTERING"
    _passes(s)
    assert _record(repo, s.pid)["status"] == "OPEN" and s.broker.exits() == []


def test_a_legs_exit_waits_while_the_account_cant_be_read(setup, repo, monkeypatch):
    """The exit may have been sent before a restart, and have filled: a second one would open the other side."""
    s = setup("PSV", "PSW")
    pid = s.enter()["pair_trade_id"]
    read = s.broker.get_account

    def unread(*a, **k):
        raise BrokerError("the account couldn't be read")

    monkeypatch.setattr(s.broker, "get_account", unread)
    monkeypatch.setattr(s.executor, "_held_quantity", lambda symbol: None)
    out = s.desk.close(pid, s.executor)
    assert not out["ok"] and "account" in out["reason"]
    assert [t["status"] for t in repo.trades_for_pair(pid)] == ["OPEN", "OPEN"]
    monkeypatch.undo()
    monkeypatch.setattr(desk_module.clock, "current_session", lambda *a: clock.Session.REGULAR)
    monkeypatch.setattr(desk_module, "EXIT_RETRY_S", -1.0)
    assert s.broker.get_account == read
    s.desk.manage(s.executor, s.prices, s.frames.get, in_window=False)
    assert [t["status"] for t in repo.trades_for_pair(pid)] == ["CLOSED", "CLOSED"]


@pytest.mark.parametrize("refused", ["PSX", "PSY"])
def test_a_leg_that_never_went_out_isnt_looked_for_as_one_that_may_have_filled(setup, repo, monkeypatch, refused):
    import datetime as dt

    s = setup("PSX", "PSY")
    place = s.broker.place_order

    def one_refused(req):
        if req.is_entry and req.symbol == refused:
            raise OrderRejected(f"{req.symbol} can't be traded")
        return place(req)

    monkeypatch.setattr(s.broker, "place_order", one_refused)
    assert not s.enter()["ok"]
    now = dt.datetime.now(dt.timezone.utc)
    unheard = repo.submitted_plays(now - dt.timedelta(hours=1), now + dt.timedelta(seconds=5))
    assert [r["symbol"] for r in unheard if r["symbol"] in ("PSX", "PSY")] == []


def test_a_pair_still_being_entered_on_another_venue_takes_no_place_here(setup, repo):
    s = setup("PSZ", "PTA")
    repo.create_pair_trade({"id": "pair_elsewhere", "pair": "PSZ/PTA", "first": "PSZ", "second": "PTA",
                            "side": LONG_SPREAD, "status": "ENTERING", "venue": "another-venue", "dollar_risk": 1.0})
    s.desk.cfg.max_open_pairs = 1
    assert s.enter()["ok"]


def test_a_pair_left_half_entered_elsewhere_waits_for_its_venue_and_its_account(setup, repo, tmp_path, monkeypatch):
    monkeypatch.setitem(repo.accounts, VENUE, "DU1110001")
    s = _left_entering(setup, "PSM", "PSN")
    s.broker.let("PSM")
    s.executor.sync_open_orders()                                                # one leg booked, in that account
    other = _WaitingBroker(s.prices)
    other.connect()
    desk = PairDesk(repo, PairsCfg(), tmp_path / "none.json", bus=SILENT)
    for venue, account in (("another-venue", "DU1110001"), (VENUE, "DU2220002")):
        monkeypatch.setitem(repo.accounts, VENUE, account)
        executor = Executor(other, repo, EXECUTION, bus=SILENT, venue=venue)
        executor.sync_open_orders()
        desk.sync(executor)
        assert _record(repo, s.pid)["status"] == "ENTERING" and other.exits() == []
    monkeypatch.setitem(repo.accounts, VENUE, "DU1110001")
    s.broker.let("PSN")
    _restart(s, repo, tmp_path)
    _passes(s)
    assert _record(repo, s.pid)["status"] == "OPEN" and s.broker.exits() == []


@pytest.mark.parametrize("refusals", [1, 3])
def test_a_leg_whose_close_is_refused_is_closed_by_a_later_check(setup, repo, tmp_path, monkeypatch, refusals):
    s = _left_entering(setup, "PSO", "PSP")
    s.broker.let("PSP")                                                          # a short leg, and nothing beside it
    for o in s.broker.list_orders("WORKING"):
        s.broker.cancel_order(o.order_id)
    _restart(s, repo, tmp_path)
    shut = ["The market is closed."] * refusals
    monkeypatch.setattr(s.executor, "_exchange_closed", lambda: shut.pop() if shut else None)

    def check():                                                                 # manage isn't run with pairs off
        s.executor.sync_open_orders()
        s.desk.sync(s.executor)

    check()
    assert _record(repo, s.pid)["status"] == "FAILED" and _held(s, "PSP") < 0 and s.broker.exits() == []
    check()
    assert len(shut) == refusals - 1 and _held(s, "PSP") < 0                     # not asked again at once
    monkeypatch.setattr(desk_module, "EXIT_RETRY_S", -1.0)
    for _ in range(refusals):
        check()
    assert s.broker.exits() == ["PSP"] and _held(s, "PSP") == 0
    check()
    assert s.broker.exits() == ["PSP"] and _legs(repo, s.pid)["PSP"]["exit_reason"] == "pair-unwind"


def test_only_legs_whose_pair_is_over_are_closed_by_the_check_that_always_runs(setup, repo, monkeypatch):
    s = setup("PSQ", "PSR")
    pid = s.enter()["pair_trade_id"]
    monkeypatch.setattr(desk_module, "EXIT_RETRY_S", -1.0)
    for status in ("OPEN", "CLOSING", "ENTERING"):
        repo.update_pair_trade(pid, status=status)
        s.desk.sync(s.executor)
        assert [t["status"] for t in repo.trades_for_pair(pid)] == ["OPEN", "OPEN"], status
    repo.update_pair_trade(pid, status="FAILED")
    s.desk.sync(Executor(s.broker, repo, EXECUTION, bus=SILENT, venue="another-venue"))
    assert [t["status"] for t in repo.trades_for_pair(pid)] == ["OPEN", "OPEN"]  # they aren't held there
    s.desk.sync(s.executor)
    assert [t["status"] for t in repo.trades_for_pair(pid)] == ["CLOSED", "CLOSED"]


def test_an_error_after_a_leg_filled_leaves_no_shares_behind(setup, repo, monkeypatch):
    s = setup("PDN", "PDO")
    book = s.executor._open_trade

    def broken(play, *args, **kwargs):
        if play.symbol == "PDN":
            raise RuntimeError("the database went away")
        return book(play, *args, **kwargs)

    monkeypatch.setattr(s.executor, "_open_trade", broken)
    out = s.enter()
    assert not out["ok"] and "the database went away" in out["reason"]
    position = s.broker.get_account().position("PDN")
    assert position is None or abs(position.quantity) < 1e-9                    # the filled shares were sold again
    assert s.broker.get_account().position("PDO") is None                        # the second leg was never sent
    assert [r["status"] for r in repo.pair_trades(limit=20) if r["pair"] == "PDN/PDO"] == ["FAILED"]


def _refuse_bookings(repo, monkeypatch, symbol):
    """The database refuses to book ``symbol``'s fills (another program holds it, say) while the returned set holds it."""
    real, refusing = repo.open_trade, {symbol}

    def open_trade(play, *args, **kwargs):
        if play.symbol in refusing:
            raise RuntimeError("database is locked")
        return real(play, *args, **kwargs)

    monkeypatch.setattr(repo, "open_trade", open_trade)
    return refusing


def _held(s, symbol):
    position = s.broker.get_account().position(symbol)
    return 0.0 if position is None else position.quantity


def test_a_filled_leg_the_database_wont_book_is_closed_once_it_does_when_the_other_leg_cant_be_sent(
        setup, repo, monkeypatch):
    s = setup("PDP", "PDQ", no_short=["PDQ"])
    refusing = _refuse_bookings(repo, monkeypatch, "PDP")
    out = s.enter()
    assert not out["ok"] and "PDQ" in out["reason"]
    assert _held(s, "PDP") > 0 and [w["unbooked"] for w in s.executor.working_entries()] == [True]   # still followed
    refusing.clear()                                                             # the database takes bookings again
    s.executor.sync_open_orders()                                                # the leg is booked...
    s.desk.manage(s.executor, s.prices, s.frames.get, in_window=False)           # ...and closed: its pair is over
    s.executor.sync_open_orders()
    assert abs(_held(s, "PDP")) < 1e-9
    [rec] = [r for r in repo.pair_trades(limit=20) if r["pair"] == "PDP/PDQ"]
    [leg] = repo.trades_for_pair(rec["id"])
    assert rec["status"] == "FAILED" and (leg["status"], leg["exit_reason"]) == ("CLOSED", "pair-unwind")


def test_legs_that_dont_both_book_in_time_are_closed_one_whose_booking_waited_on_the_database_too(
        setup, repo, monkeypatch):
    s = setup("PDR", "PDS")
    refusing = _refuse_bookings(repo, monkeypatch, "PDR")
    out = s.enter()
    assert out["ok"] and out["status"] == "ENTERING" and _held(s, "PDR") > 0 and _held(s, "PDS") < 0
    monkeypatch.setattr(desk_module, "ENTRY_TIMEOUT_S", -1.0)                    # their time is up
    s.desk.sync(s.executor)
    assert _record(repo, out["pair_trade_id"])["status"] == "FAILED" and abs(_held(s, "PDS")) < 1e-9
    refusing.clear()
    s.executor.sync_open_orders()
    s.desk.manage(s.executor, s.prices, s.frames.get, in_window=False)
    s.executor.sync_open_orders()
    assert abs(_held(s, "PDR")) < 1e-9
    assert all(t["status"] == "CLOSED" for t in repo.trades_for_pair(out["pair_trade_id"]))


def test_a_leg_closed_outside_the_desk_takes_the_other_with_it(setup, repo):
    s = setup("PDJ", "PDK")
    pid = s.enter()["pair_trade_id"]
    first = next(t for t in repo.trades_for_pair(pid) if t["symbol"] == "PDJ")
    assert s.executor.close_trade(first["id"], reason="manual")["ok"]
    s.desk.manage(s.executor, s.prices, s.frames.get, in_window=False)
    assert _record(repo, pid)["exit_reason"] == "leg-closed"
    s.desk.manage(s.executor, s.prices, s.frames.get, in_window=False)
    assert _record(repo, pid)["status"] == "CLOSED" and all(t["status"] == "CLOSED" for t in repo.trades_for_pair(pid))


def test_a_pair_whose_leg_cant_be_closed_says_which_and_why(setup, repo, monkeypatch):
    s = setup("PDU", "PDV")
    pid = s.enter()["pair_trade_id"]
    close, trades = s.executor.close_trade, {t["id"]: t["symbol"] for t in repo.trades_for_pair(pid)}
    monkeypatch.setattr(s.executor, "close_trade", lambda tid, reason="manual": (
        {"ok": False, "reason": "no answer from the broker in time"} if trades[tid] == "PDV"
        else close(tid, reason=reason)))
    out = s.desk.close(pid, s.executor)
    assert not out["ok"] and "PDV: no answer from the broker in time" in out["reason"]      # what the page shows
    assert "the desk keeps trying" in out["reason"]


def test_nothing_is_entered_inside_the_band_or_outside_the_regular_session(setup, repo, monkeypatch):
    s = setup("PDL", "PDM")
    s.prices["PDL"] = 100.0
    out = s.enter()
    assert not out["ok"] and "inside" in out["reason"]
    monkeypatch.setattr(desk_module.clock, "current_session", lambda *a: clock.Session.PRE)
    s.prices["PDL"] = 100.0 * np.exp(-0.03)
    assert "regular session" in s.enter()["reason"]
