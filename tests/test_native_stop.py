"""The stop order the executor keeps at the broker for every open position (execution/protective_stops.py)."""

from __future__ import annotations

import datetime as dt
import threading
import time
from types import SimpleNamespace

import pytest

from test_order_follow_up import VENUE, _AuditedRepo, _Broker, _executor, _refuses_once, _Repo, _trade
from autotradebot.brokers.base import BrokerError, OrderOutcomeUnknown, OrderRejected
from autotradebot.core.enums import OrderType, PlayStatus, Side, TimeInForce
from autotradebot.core.models import Fill, OrderResult


class _StopBroker(_Broker):
    """An account that can rest a stop order: it stays working until a test fills or loses it."""

    supports_native_stop = True

    def __init__(self, positions=None, working=None, can_modify=True):
        super().__init__(positions, working)
        self.live, self.modified, self.can_modify = {}, [], can_modify
        self.slow_cancel = False                 # the broker hasn't confirmed the cancel yet
        self.unconfirmed = False                 # the stop reads cancelled, but the broker never said it cancelled it

    def place_order(self, req):
        res = super().place_order(req)
        res.side, res.tag, res.order_type, res.stop_price = req.side, req.client_tag, req.order_type.value, req.stop_price
        if req.order_type is OrderType.STOP:
            self.live[res.order_id] = res
        return res

    def get_order(self, order_id):
        return self.reports.get(order_id) or self.live.get(order_id) or super().get_order(order_id)

    def cancel_order(self, order_id):
        super().cancel_order(order_id)
        if order_id in self.live and not self.slow_cancel:
            self.live[order_id].status = "CANCELED"
            self.live[order_id].raw = {"cancel_confirmed": not self.unconfirmed}

    def modify_stop(self, order_id, stop_price=None, quantity=None):
        if not self.can_modify:
            raise NotImplementedError("no modify here")
        o = self.live[order_id]
        o.stop_price = stop_price
        if quantity is not None:                 # None leaves the size as the broker holds it
            o.submitted_qty = quantity
        self.modified.append((order_id, stop_price, quantity))
        return o

    def list_orders(self, status=None):
        resting = [o for o in self.live.values() if o.status not in ("CANCELED", "FILLED", "REJECTED")]
        return super().list_orders(status) + (resting if status == "WORKING" else [])

    def stops(self):
        return [r for r in self.orders if r.order_type is OrderType.STOP]

    def exits(self):
        return [r for r in self.orders if r.order_type is not OrderType.STOP]


def _setup(trade=None, positions=None, **kw):
    broker = _StopBroker(positions if positions is not None else {"AAA": 10}, **kw)
    repo = _Repo([trade or _trade()])
    heard = []
    ex = _executor(broker, repo, bus=SimpleNamespace(publish=lambda topic, **p: heard.append((topic, p))))
    ex.STAND_DOWN_S = ex.STAND_DOWN_POLL_S = ex.SHORTFALL_S = 0.0
    return broker, repo, ex, heard


def test_every_open_position_gets_a_stop_at_the_broker_for_its_shares():
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()
    (stop,) = broker.stops()
    assert (stop.symbol, stop.side, stop.quantity, stop.stop_price) == ("AAA", Side.SHORT, 10, 98.0)
    assert stop.tif is TimeInForce.GTC and stop.client_tag == "stop:t1" and not stop.is_entry
    assert ex.protective_stops() == [{"trade_id": "t1", "symbol": "AAA", "order_id": "1", "qty": 10.0, "stop_price": 98.0}]
    assert [t for t, _ in heard] == ["stop.placed"]
    ex.sync_open_orders()
    assert len(broker.stops()) == 1                                            # once is enough
    assert ex.pending_exit_trade_ids() == set()                                # it is no exit: the exit manager keeps managing


def test_a_short_is_protected_by_a_buy_stop_above_it():
    broker, _, ex, _ = _setup(_trade(side="SHORT", stop_price=103.0, initial_stop_price=103.0), positions={"AAA": -10})
    ex.sync_open_orders()
    (stop,) = broker.stops()
    assert stop.side is Side.LONG and stop.stop_price == 103.0


def test_no_stop_is_rested_that_the_account_could_not_cover():
    broker, _, ex, heard = _setup(positions={})                                 # closed outside the app
    ex.SHARES_RETRY_S = 0.0                                                    # past the moment a fill may take
    ex.sync_open_orders()
    assert broker.stops() == [] and heard[-1][0] == "stop.failed" and "no stop placed" in heard[-1][1]["reason"]
    broker.positions["AAA"] = -10                                              # or the account is the other way round
    ex._stop_retry.clear()
    ex.sync_open_orders()
    assert broker.stops() == []


def test_a_fill_still_arriving_in_pieces_is_looked_at_again_within_seconds():
    broker, _, ex, _ = _setup(positions={"AAA": 6})                           # six of the ten shares have landed
    ex.SHARES_RETRY_S, ex.STOP_RETRY_S = 0.0, 3600.0
    ex.sync_open_orders()
    assert broker.stops() == []
    broker.positions["AAA"] = 10
    ex.sync_open_orders()                                                      # no half-minute wait for the rest
    assert len(broker.stops()) == 1 and broker.stops()[0].quantity == 10


def test_shares_the_account_shows_only_a_few_seconds_after_the_fill_dont_wait_half_a_minute_for_their_stop(monkeypatch):
    from autotradebot.execution import protective_stops as ps

    broker, _, ex, heard = _setup(positions={})                               # booked, and the account not told yet
    now = [1000.0]
    monkeypatch.setattr(ps.time, "monotonic", lambda: now[0])
    ex.sync_open_orders()
    assert broker.stops() == [] and heard == []                               # nothing to warn of yet...
    now[0] += 4.0
    broker.positions["AAA"] = 10
    ex.sync_open_orders()                                                      # ...and the very next pass places it
    assert [s.quantity for s in broker.stops()] == [10] and [topic for topic, _ in heard] == ["stop.placed"]

    broker, _, ex, heard = _setup(positions={})                               # still none long after: no fill landing
    ex.sync_open_orders()
    now[0] += ex.SHARES_RETRY_S
    ex.sync_open_orders()
    assert [topic for topic, _ in heard] == ["stop.failed"]
    now[0] += ex.SHARES_LAND_S
    ex.sync_open_orders()
    broker.positions["AAA"] = 10
    now[0] += ex.SHARES_RETRY_S
    ex.sync_open_orders()
    assert broker.stops() == []
    now[0] += ex.STOP_RETRY_S
    ex.sync_open_orders()
    assert [s.quantity for s in broker.stops()] == [10]


def test_a_venue_that_cannot_hold_a_stop_is_left_alone():
    broker, repo = _Broker({"AAA": 10}), _Repo([_trade()])
    ex = _executor(broker, repo)
    ex.sync_open_orders()
    assert broker.orders == [] and not ex.native_stops_on()


def test_the_stop_follows_the_record_as_the_exit_manager_ratchets_it_but_not_every_tick():
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()
    repo.update_trade_risk("t1", stop_price=100.35)                           # break-even
    ex.sync_open_orders()
    assert broker.modified == []                                               # moved a moment ago: wait
    ex.STOP_MOVE_S = 0.0
    ex.sync_open_orders()
    assert broker.modified == [("1", 100.35, None)] and ex.protective_stops()[0]["stop_price"] == 100.35   # the price alone
    assert broker.live["1"].submitted_qty == 10 and ex.protective_stops()[0]["qty"] == 10.0
    assert heard[-1][0] == "stop.moved" and len(broker.stops()) == 1


def test_a_venue_that_cannot_modify_has_the_stop_replaced():
    broker, repo, ex, _ = _setup(can_modify=False)
    ex.STOP_MOVE_S = 0.0
    ex.sync_open_orders()
    repo.update_trade_risk("t1", stop_price=100.35)
    ex.sync_open_orders()
    assert broker.cancelled == ["1"] and ex.protective_stops() == []
    ex._stop_retry.clear()
    ex.sync_open_orders()
    assert [s.stop_price for s in broker.stops()] == [98.0, 100.35]


def test_a_stop_the_broker_didnt_answer_in_time_is_no_refusal_and_is_taken_over_never_doubled():
    from autotradebot.brokers.base import OrderOutcomeUnknown

    broker, repo, ex, heard = _setup()
    place = broker.place_order

    def unanswered(req):                                                       # it reaches the broker; the answer doesn't
        place(req)
        raise OrderOutcomeUnknown("IBKR didn't answer the order within 10 s", order_ref=req.client_tag)

    broker.place_order = unanswered
    ex.sync_open_orders()
    assert len(broker.stops()) == 1 and ex.protective_stops() == [] and "stop.failed" not in [t for t, _ in heard]
    broker.place_order = place
    ex.sync_open_orders()                                                      # a few seconds' wait first
    assert len(broker.stops()) == 1
    ex._stop_retry.clear()
    ex.sync_open_orders()
    assert len(broker.stops()) == 1 and ex.protective_stops()[0]["order_id"] == "1"   # taken over, not placed again


def test_a_stop_move_the_broker_didnt_answer_in_time_leaves_the_stop_resting_never_replaced():
    from autotradebot.brokers.base import OrderOutcomeUnknown

    broker, repo, ex, _ = _setup()
    ex.STOP_MOVE_S = 0.0
    ex.sync_open_orders()

    def unanswered(order_id, stop_price=None, quantity=None):
        raise OrderOutcomeUnknown("IBKR didn't answer the order within 10 s", order_ref="stop:t1")

    broker.modify_stop = unanswered
    repo.update_trade_risk("t1", stop_price=100.35)
    ex.sync_open_orders()
    assert broker.cancelled == [] and len(broker.stops()) == 1 and ex.protective_stops()[0]["order_id"] == "1"


def test_every_stop_move_is_audited_and_one_refused_or_unanswered_as_failed():
    from autotradebot.brokers.base import OrderOutcomeUnknown

    broker, repo = _StopBroker({"AAA": 10}), _AuditedRepo([_trade()])
    ex = _executor(broker, repo)
    ex.STAND_DOWN_S = ex.STAND_DOWN_POLL_S = ex.STOP_MOVE_S = 0.0
    ex.sync_open_orders()
    [placed] = repo.rows("PLACE")
    assert (placed["trade_id"], placed["response"]["order_id"], placed["response"]["stop"]) == ("t1", "1", 98.0)
    repo.update_trade_risk("t1", stop_price=99.0)
    ex.sync_open_orders()                                                      # moved in place

    def unanswered(order_id, stop_price=None, quantity=None):
        raise OrderOutcomeUnknown("IBKR didn't answer the order within 10 s", order_ref="stop:t1")

    broker.modify_stop = unanswered
    repo.update_trade_risk("t1", stop_price=99.5)
    ex.sync_open_orders()                                                      # rests where it was
    del broker.modify_stop
    broker.can_modify = False
    ex.sync_open_orders()                                                      # refused: placed afresh
    moved, unknown, refused = repo.rows("MODIFY")
    assert [r["trade_id"] for r in (moved, unknown, refused)] == ["t1"] * 3
    assert (moved["ok"], moved["request"]["stop"], moved["request"]["from_stop"], moved["response"]["stop"]) ==         (True, 99.0, 98.0, 99.0)
    assert (unknown["ok"], unknown["request"]["stop"], unknown["response"]["outcome"]) == (False, 99.5, "unknown")
    assert (refused["ok"], refused["response"]["outcome"]) == (False, "refused") and "no modify" in refused["message"]
    [dropped] = repo.rows("CANCEL")
    assert (dropped["request"]["order_id"], dropped["trade_id"], dropped["message"]) ==         ("1", "t1", "its move was refused - placed afresh")


def test_the_stop_stands_down_before_the_apps_own_exit_goes_out():
    broker, _, ex, _ = _setup()
    ex.sync_open_orders()
    out = ex.close_trade("t1", reason="target")
    assert out["ok"] and broker.cancelled == ["1"] and ex.protective_stops() == []
    (exit_order,) = broker.exits()
    assert exit_order.quantity == 10 and exit_order.client_tag == "exit:t1"
    ex.sync_open_orders()
    assert len(broker.stops()) == 1                                            # no new stop while the exit is working


def test_a_stop_counts_as_resting_only_while_followed_kept_at_the_broker_and_the_broker_connected():
    broker, _, ex, _ = _setup()
    assert not ex.stop_resting("t1")                                           # none placed yet
    ex.sync_open_orders()
    assert ex.stop_resting("t1") and not ex.stop_resting("t2")
    broker.is_connected = False                                                # nobody there to fill it
    assert not ex.stop_resting("t1")
    broker.is_connected = True
    broker.supports_native_stop = False
    assert not ex.stop_resting("t1")


@pytest.mark.parametrize("side, held, reached, short_of", [("LONG", 10, (98.0, 97.5), 98.01),
                                                            ("SHORT", -10, (103.0, 103.5), 102.99)])
def test_a_stop_rests_for_a_cross_only_where_the_price_reaches_it_and_till_an_exit_asks_for_its_cancel(side, held,
                                                                                                    reached, short_of):
    stop = 98.0 if side == "LONG" else 103.0
    broker, _, ex, _ = _setup(_trade(side=side, stop_price=stop, initial_stop_price=stop), positions={"AAA": held})
    ex.sync_open_orders()                                                      # the stop rests at the broker
    assert all(ex.stop_resting("t1", price=px, side=side) for px in reached)
    assert not ex.stop_resting("t1", price=short_of, side=side)                # it can't fill at this price
    broker.slow_cancel = True
    assert not ex.close_trade("t1", reason="stop")["ok"]                       # an exit asked for its cancel...
    assert ex.protective_stops() and not ex.stop_resting("t1", price=reached[0], side=side)   # ...unconfirmed


def test_a_cross_of_a_stop_ratcheted_past_where_it_rests_at_the_broker_exits_at_once(monkeypatch):
    from test_order_follow_up import CFG, SILENT
    from autotradebot.core.models import Quote
    from autotradebot.execution import exit_manager as module
    from autotradebot.execution.exit_manager import ExitManager

    monkeypatch.setattr(module.time, "monotonic", lambda: 1000.0)
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()                                                      # the stop rests at the broker at 98
    repo.update_trade_risk("t1", stop_price=99.5)                              # the ratchet moved the record's stop...
    ex.sync_open_orders()
    assert ex.protective_stops()[0]["stop_price"] == 98.0                      # ...the broker's moves after STOP_MOVE_S
    em = ExitManager(repo, ex, quote_fn=lambda s: Quote(symbol=s, bid=99, ask=99, last=99),
                     cfg=SimpleNamespace(**vars(CFG), broker_stop_grace_s=10), bus=SILENT, venue=VENUE)
    em.run_once()                                                              # 99: under 99.5, over the broker's 98
    assert broker.cancelled == ["1"]                                           # no grace for a stop that can't fill
    assert [(o.quantity, o.client_tag) for o in broker.exits()] == [(10, "exit:t1")]


def test_a_stop_crossed_before_the_open_gets_its_whole_grace_at_the_open(monkeypatch):
    from test_order_follow_up import CFG, SILENT
    from autotradebot.core.models import Quote
    from autotradebot.execution import exit_manager as module
    from autotradebot.execution.executor import Executor
    from autotradebot.execution.exit_manager import ExitManager
    from autotradebot.util import clock as clk

    now, session = [1000.0], [clk.Session.PRE]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(Executor, "_session_now", staticmethod(lambda: session[0]))
    monkeypatch.setattr(ExitManager, "_session_now", staticmethod(lambda: session[0]))
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()                                                      # the stop rests at the broker at 98
    em = ExitManager(repo, ex, quote_fn=lambda s: Quote(symbol=s, bid=95, ask=95, last=95),
                     cfg=SimpleNamespace(**vars(CFG), broker_stop_grace_s=10), bus=SILENT, venue=VENUE)
    em.run_once()                                       # a pre-market print under the stop: the broker's can't fill
    now[0] += 3600.0
    em.run_once()
    assert broker.exits() == [] and broker.cancelled == []                     # nor can an exit: it waits for the open
    session[0] = clk.Session.REGULAR                                           # the open, where IBKR's stop triggers
    for _ in range(10):
        em.run_once()
        now[0] += 1.0
    assert broker.exits() == [] and broker.cancelled == []                     # its whole grace to fill
    em.run_once()
    assert broker.cancelled == ["1"] and len(broker.exits()) == 1              # then the app's own exit


def _crossing_stop(monkeypatch):
    """The exit manager over a trade whose stop rests at the broker, the price under that 98 stop, on a clock of its
    own: (broker, repo, executor, exit manager, clock)."""
    from test_order_follow_up import CFG, SILENT
    from autotradebot.core.models import Quote
    from autotradebot.execution import exit_manager as module
    from autotradebot.execution.exit_manager import ExitManager

    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    em = ExitManager(repo, ex, quote_fn=lambda s: Quote(symbol=s, bid=97, ask=97, last=97),
                     cfg=SimpleNamespace(**vars(CFG), broker_stop_grace_s=10), bus=SILENT, venue=VENUE)
    return broker, repo, ex, em, clock


def test_a_stop_crossed_while_it_rests_is_left_to_fill_and_the_apps_exit_goes_only_after_the_grace(monkeypatch):
    broker, _, _, em, clock = _crossing_stop(monkeypatch)
    for _ in range(10):                                                        # a pass a second, 0 to 9 s after the cross
        em.run_once()
        clock[0] += 1.0
    assert broker.exits() == [] and broker.cancelled == []                     # the broker's stop left to fill
    em.run_once()                                                              # 10 s after the first cross
    assert broker.cancelled == ["1"]                                           # stood down, then the app's own exit
    assert [(o.quantity, o.client_tag) for o in broker.exits()] == [(10, "exit:t1")]


def test_a_stop_that_fills_within_its_grace_is_booked_and_the_app_sends_no_exit(monkeypatch):
    broker, repo, ex, em, clock = _crossing_stop(monkeypatch)
    em.run_once()
    clock[0] += 2.0
    broker.live["1"] = OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                                   avg_fill_price=97.9)
    ex.sync_open_orders()                                                      # the order sync books the stop's fill
    clock[0] += 20.0
    em.run_once()
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_price"], closed["exit_reason"]) == ("CLOSED", 97.9, "stop")
    assert broker.exits() == [] and broker.cancelled == []


def test_no_exit_goes_out_until_the_broker_confirms_the_stop_is_cancelled():
    broker, _, ex, _ = _setup()
    ex.sync_open_orders()
    broker.slow_cancel = True
    out = ex.close_trade("t1", reason="target")
    assert not out["ok"] and "confirm" in out["reason"] and broker.exits() == []
    broker.slow_cancel = False
    broker.live["1"].status = "CANCELED"
    assert ex.close_trade("t1", reason="target")["ok"] and len(broker.exits()) == 1


def test_a_cancel_the_broker_never_confirmed_holds_the_exit_back_and_the_stop_that_then_fills_is_booked():
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    broker.unconfirmed = True                                                  # it reads cancelled: an error, no 202
    out = ex.close_trade("t1", reason="stop")
    assert not out["ok"] and "confirm" in out["reason"] and broker.exits() == []
    assert ex.protective_stops()[0]["order_id"] == "1"                         # still followed
    broker.live["1"] = OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                                   avg_fill_price=97.9)
    out = ex.close_trade("t1", reason="stop")
    assert out["ok"] and out["by"] == "broker-stop" and broker.exits() == []
    assert repo.get_trade("t1")["status"] == "CLOSED"


def test_a_stop_found_cancelled_is_read_once_more_and_a_fill_landing_behind_the_cancel_is_booked():
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    looks, read = [], broker.get_order

    def get_order(order_id):
        res = read(order_id)
        looks.append(res.status)
        if looks.count("CANCELED") > 1:                                        # the last look: the fill has landed
            return OrderResult(order_id=order_id, status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                               avg_fill_price=97.9)
        return res

    broker.get_order = get_order
    out = ex.close_trade("t1", reason="stop")
    assert out["ok"] and out["by"] == "broker-stop" and broker.exits() == []
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_price"], closed["exit_reason"]) == ("CLOSED", 97.9, "stop")


def test_a_cancel_the_broker_never_confirmed_holds_back_every_exit_until_a_fill_would_have_been_heard():
    broker, _, ex, _ = _setup()
    ex.sync_open_orders()
    broker.unconfirmed = True                                                  # it reads cancelled: an error, no 202
    for _ in range(3):                                                         # the exit manager's next tries too
        out = ex.close_trade("t1", reason="stop")
        assert not out["ok"] and out["wait"] and broker.exits() == []
    ex._cancels_sent["1"] -= ex.CANCEL_UNCONFIRMED_S                           # half a minute on, and no fill came
    assert ex.close_trade("t1", reason="stop")["ok"] and [o.quantity for o in broker.exits()] == [10]


def test_a_cancel_the_broker_never_confirmed_is_left_to_the_exit_by_the_order_sync_between_its_tries():
    broker, repo, ex, heard = _setup()
    ex.STOP_MOVE_S = 0.0
    ex.sync_open_orders()
    broker.unconfirmed = True                                                  # it reads cancelled: an error, no 202
    assert ex.close_trade("t1", reason="stop")["wait"]
    repo.update_trade_risk("t1", stop_price=99.0)                              # the ratchet moves the record meanwhile
    for _ in range(3):                                                         # the sync loop between the exit's tries
        ex.sync_open_orders()
        out = ex.close_trade("t1", reason="stop")
        assert not out["ok"] and out["wait"] and broker.exits() == []
    assert ex.protective_stops()[0]["order_id"] == "1" and broker.modified == [] and len(broker.stops()) == 1
    assert "stop.lost" not in [t for t, _ in heard]
    broker.live["1"] = OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                                   avg_fill_price=97.9)
    ex.sync_open_orders()                                                      # the fill racing the cancel is booked
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_price"]) == ("CLOSED", 97.9) and broker.exits() == []


def test_a_stop_dropped_from_the_books_while_an_exit_stands_it_down_is_still_waited_for(monkeypatch):
    from autotradebot.execution import protective_stops as module

    broker, _, ex, _ = _setup()
    ex.sync_open_orders()                                                      # stop 1 rests for the 10 shares
    broker.slow_cancel = True                                                  # IBKR hasn't confirmed the cancel
    ex.STAND_DOWN_POLL_S = 0.25

    def refused(order_id, stop_price=None, quantity=None):
        raise BrokerError("IBKR refused to change the order")

    def meanwhile(seconds):                                                    # another thread, while it waits:
        st = ex._stops.get("t1")
        if st is not None:
            ex._move_stop(st, 98.5)                                            # a move refused drops the stop
    broker.modify_stop = refused
    monkeypatch.setattr(module.time, "sleep", meanwhile)
    out = ex.close_trade("t1", reason="stop")
    assert not out["ok"] and out["wait"] and broker.exits() == []
    assert ex.protective_stops()[0]["order_id"] == "1"                         # still working: followed again


def test_the_order_sync_leaves_a_trades_orders_alone_while_an_exit_stands_them_down(monkeypatch):
    from autotradebot.execution import protective_stops as module

    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    broker.slow_cancel = True
    ex.STAND_DOWN_POLL_S, ex.STOP_MOVE_S = 0.25, 0.0
    repo.update_trade_risk("t1", stop_price=99.0)                              # the ratchet moved the record's stop
    monkeypatch.setattr(module.time, "sleep", lambda seconds: ex.sync_open_orders())   # a pass on the sync thread
    out = ex.close_trade("t1", reason="stop")
    assert not out["ok"] and out["wait"] and broker.exits() == [] and broker.modified == []
    ex.sync_open_orders()                                                      # the exit has let go, but its cancel
    assert broker.modified == []                                               # awaits IBKR's word: left to its next try
    ex._cancels_sent["1"] -= ex.CANCEL_UNCONFIRMED_S                           # half a minute on, still working
    ex.sync_open_orders()
    assert broker.modified == [("1", 99.0, None)]


def test_the_order_sync_books_nothing_of_a_stop_an_exit_is_standing_down():
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()
    broker.live["1"].status, broker.live["1"].filled_qty, broker.live["1"].avg_fill_price = "CANCELED", 4, 97.9
    assert ex._claim_resting("t1")                                             # an exit on another thread holds it
    ex.sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 10 and "trade.reduced" not in [t for t, _ in heard]   # the exit's to book
    assert ex.protective_stops()[0]["order_id"] == "1"
    ex._release_resting("t1")
    ex.sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 6 and [t for t, _ in heard].count("trade.reduced") == 1


def test_a_stop_placed_by_the_order_sync_never_lands_beside_a_close_clicked_meanwhile():
    broker, repo, ex, _ = _setup()
    read, closes = broker.get_account, []

    def get_account():                                                         # the pass is placing the stop when
        if not closes and ex._claimed():                                       # the Close button is clicked
            closes.append(ex.close_trade("t1", reason="manual"))
        return read()

    broker.get_account = get_account
    ex.sync_open_orders()
    assert closes[0]["wait"] and broker.exits() == [] and len(broker.stops()) == 1   # it waits a moment...
    broker.get_account = read
    assert ex.close_trade("t1", reason="manual")["ok"]                         # ...and then stands the stop down
    assert broker.cancelled == ["1"] and [o.quantity for o in broker.exits()] == [10]


def test_a_close_clicked_while_the_order_sync_holds_the_trades_orders_waits_a_moment_for_them():
    import threading

    broker, _, ex, _ = _setup()
    ex.sync_open_orders()
    ex.STAND_DOWN_S, ex.STAND_DOWN_POLL_S = 2.0, 0.02
    assert ex._claim_resting("t1")                                             # the pass is booking or moving its stop
    threading.Timer(0.2, ex._release_resting, args=("t1",)).start()
    assert ex.close_trade("t1", reason="manual")["ok"]                         # not bounced back to the user
    assert broker.cancelled == ["1"] and [o.quantity for o in broker.exits()] == [10]


def test_a_close_sent_after_the_order_sync_began_gets_no_stop_beside_it():
    broker, repo, ex, _ = _setup()
    claimed, sent = ex._claimed, []

    def claimed_then_a_close():                                                # the pass has looked at what is claimed;
        out = claimed()                                                        # the Close button is clicked just after
        sent.append(ex.close_trade("t1", reason="manual"))
        return out

    ex._claimed = claimed_then_a_close
    ex.sync_open_orders()
    assert sent[0]["ok"] and [o.quantity for o in broker.exits()] == [10] and broker.stops() == []


def _account_unanswered():
    raise BrokerError("IBKR didn't answer for the account values in time")    # nothing caps an exit's size then


def test_a_close_that_waited_for_another_closes_hold_on_the_trades_orders_sends_no_second_exit(monkeypatch):
    from autotradebot.execution import protective_stops as module

    broker, _, ex, _ = _setup()
    ex.sync_open_orders()                                                      # stop 1 rests
    ex.STAND_DOWN_S, ex.STAND_DOWN_POLL_S = 2.0, 0.01
    broker.get_account = _account_unanswered
    assert ex._claim_resting("t1")                                             # a close on another thread holds them
    first, began = [], []

    def meanwhile(seconds):                                                    # ...stands the stop down, sends its exit
        if not began:
            began.append(1)
            ex._release_resting("t1")
            first.append(ex.close_trade("t1", reason="stop"))

    monkeypatch.setattr(module.time, "sleep", meanwhile)
    second = ex.close_trade("t1", reason="manual")                             # the Close button, waiting for them
    assert first[0]["ok"] and not second["ok"] and "already working" in second["reason"]
    assert [o.quantity for o in broker.exits()] == [10]


def test_a_close_that_waited_while_the_order_sync_booked_the_stops_fill_sends_nothing(monkeypatch):
    from autotradebot.execution import protective_stops as module

    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()                                                      # stop 1 rests
    ex.STAND_DOWN_S, ex.STAND_DOWN_POLL_S = 2.0, 0.01
    broker.get_account = _account_unanswered
    stop = broker.live["1"]
    stop.status, stop.filled_qty, stop.avg_fill_price = "FILLED", 10, 97.9
    assert ex._claim_resting("t1")                                             # the order sync is booking its fill...

    def meanwhile(seconds):                                                    # ...and is done while the close waits
        if "t1" in ex._stops:
            ex._book_stop_fill(ex._stops["t1"], stop)
        ex._release_resting("t1")

    monkeypatch.setattr(module.time, "sleep", meanwhile)
    out = ex.close_trade("t1", reason="manual")
    closed = repo.get_trade("t1")
    assert out["ok"] and out["status"] == "FILLED" and broker.exits() == []
    assert (closed["status"], closed["exit_reason"], closed["exit_price"]) == ("CLOSED", "stop", 97.9)


def _ibkr_broker(monkeypatch):
    """The real IBKR adapter around the adapter tests' fake ib_async, its orders kept as ib_async keeps them,
    and past the re-sync after connecting."""
    from test_ibkr_adapter import FakeSession, IbOrders
    from autotradebot.brokers import ibkr_adapter

    async def _fast(*_a):
        return None

    monkeypatch.setattr(ibkr_adapter, "port_is_open", lambda *a, **k: True)
    monkeypatch.setattr(ibkr_adapter, "_sleep", _fast)
    broker = ibkr_adapter.IbkrBroker(port=4002, mode="paper", session_factory=FakeSession)
    broker.connect()
    broker.connected_since -= 3600.0
    held = SimpleNamespace(contract=SimpleNamespace(symbol="AAA"), position=10.0, averageCost=100.0, marketPrice=100.0)
    broker._session.ib.portfolio = lambda acct="": [held]
    return broker, IbOrders(broker._session.ib)


@pytest.mark.parametrize("state", ["PendingCancel", "Filled"])
def test_a_stop_whose_cancel_ibkr_refuses_is_never_taken_for_cancelled_and_no_exit_goes_out(monkeypatch, state):
    broker, orders = _ibkr_broker(monkeypatch)                                 # the account holds the 10 shares
    repo = _Repo([_trade()])
    ex = _executor(broker, repo)
    ex.STAND_DOWN_S = ex.STAND_DOWN_POLL_S = 0.0
    ex.sync_open_orders()
    assert ex.protective_stops()[0]["order_id"] == "1"
    # the stop is triggering as the app's own exit comes: IBKR refuses the cancel, and ib_async calls it cancelled
    orders.answer_cancel = (10148, f"OrderId 1 that needs to be cancelled cannot be cancelled, state: {state}.")
    out = ex.close_trade("t1", reason="stop")
    assert not out["ok"] and "confirm" in out["reason"]
    assert orders.book[1].orderStatus.status == "Cancelled"
    orders.fill(1, 10.0, 97.9)
    orders.status(1, "Filled", filled=10.0, avg=97.9)
    out = ex.close_trade("t1", reason="stop")
    assert out["ok"] and out["by"] == "broker-stop"
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_price"], closed["exit_reason"]) == ("CLOSED", 97.9, "stop")
    assert [t.order.orderType for t in orders.book.values()] == ["STP"]       # no market exit ever went out


def test_a_cancel_ibkr_answers_with_some_other_error_holds_the_exit_back_on_the_next_pass_too(monkeypatch):
    broker, orders = _ibkr_broker(monkeypatch)
    repo = _Repo([_trade()])
    ex = _executor(broker, repo)
    ex.STAND_DOWN_S = ex.STAND_DOWN_POLL_S = 0.0
    ex.sync_open_orders()
    orders.answer_cancel = (10147, "OrderId 1 that needs to be cancelled is not found.")   # no 202: may still fill
    for _ in range(2):
        out = ex.close_trade("t1", reason="stop")
        assert not out["ok"] and out["wait"]
        ex.sync_open_orders()                                                  # the order sync runs between the tries
    assert [t.order.orderType for t in orders.book.values()] == ["STP"]       # no market exit beside it
    assert ex.protective_stops()[0]["order_id"] == "1"                         # still followed...
    orders.fill(1, 10.0, 97.9)
    orders.status(1, "Filled", filled=10.0, avg=97.9)
    ex.sync_open_orders()                                                      # ...so its fill is booked
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_price"], closed["exit_reason"]) == ("CLOSED", 97.9, "stop")
    assert [t.order.orderType for t in orders.book.values()] == ["STP"]


def test_ibkrs_refusal_of_a_cancel_is_audited_failed_with_the_orders_state_under_its_trade_when_it_came(monkeypatch):
    from sqlalchemy import select

    from autotradebot.persistence.db import session_scope
    from autotradebot.persistence.models_orm import OrderAudit
    from autotradebot.persistence.repository import Repository

    broker, orders = _ibkr_broker(monkeypatch)
    repo = _Repo([_trade(id="t_aud")])
    repo.record_order_audit = Repository().record_order_audit                 # the real table
    ex = _executor(broker, repo)
    ex.STAND_DOWN_S = ex.STAND_DOWN_POLL_S = 0.0
    ex.sync_open_orders()                                                      # the stop rests: order 1
    orders.answer_cancel = (10148, "OrderId 1 that needs to be cancelled cannot be cancelled, state: Filled.")
    assert ex.close_trade("t_aud", reason="stop")["wait"]                      # the stop is filling
    refused_by = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    ex.sync_open_orders()                                                      # IBKR's words go into the audit

    def rows():
        with session_scope() as s:
            return [(r.action, r.ok, r.request, r.response, r.message, r.ts) for r in s.execute(
                select(OrderAudit).where(OrderAudit.trade_id == "t_aud").order_by(OrderAudit.ts)).scalars()]

    assert [(action, ok) for action, ok, *_ in rows()] == [("PLACE", True), ("CANCEL", True), ("ERROR", False)]
    placed, asked, refused = rows()
    assert (placed[3]["order_id"], placed[3]["status"], placed[2]["tag"]) == ("1", "WORKING", "stop:t_aud")
    assert (asked[2]["order_id"], asked[4]) == ("1", "stood down for the app's own exit")
    assert (refused[2]["order_id"], refused[3]["code"], refused[3]["state"]) == ("1", 10148, "Filled")
    assert refused[4].startswith("cancel refused (10148): OrderId 1") and refused[5] <= refused_by
    ex.sync_open_orders()
    assert len(rows()) == 3                                                    # written once


def _moved_silently_at_ibkr(monkeypatch):
    """The real IBKR adapter: a stop IBKR holds until its trigger (PreSubmitted) rests at 98, and the record's stop
    moves to 99 - IBKR says nothing to the move."""
    broker, orders = _ibkr_broker(monkeypatch)
    broker.MODIFY_ANSWER_S = 0.05
    repo = _Repo([_trade()])
    ex = _executor(broker, repo)
    ex.STAND_DOWN_S = ex.STAND_DOWN_POLL_S = ex.STOP_MOVE_S = 0.0
    ex.sync_open_orders()
    orders.book[1].orderStatus.status = "PreSubmitted"
    repo.update_trade_risk("t1", stop_price=99.0)
    ex.sync_open_orders()
    assert ex.protective_stops()[0]["stop_price"] == 99.0
    return broker, orders, repo, ex


def test_a_stop_move_ibkr_refuses_after_the_app_took_it_for_done_is_seen_and_sent_again(monkeypatch):
    broker, orders, repo, ex = _moved_silently_at_ibkr(monkeypatch)
    orders.error(1, 201, "Order rejected - reason: the order can't be changed")   # IBKR's no, a moment late
    ex.STOP_MOVE_S = 3600.0
    ex.sync_open_orders()
    assert ex.protective_stops()[0]["stop_price"] == 98.0                     # where IBKR still holds it
    orders.book[1].orderStatus.status = "PreSubmitted"                         # IBKR's own status, read again
    ex.STOP_MOVE_S = 0.0
    ex.sync_open_orders()                                                      # the move goes again
    assert orders.book[1].order.auxPrice == 99.0 and ex.protective_stops()[0]["stop_price"] == 99.0


def test_a_stop_ibkr_ended_soon_after_a_move_it_took_silently_never_holds_the_exit_back_for_good(monkeypatch):
    broker, orders, repo, ex = _moved_silently_at_ibkr(monkeypatch)
    orders.error(1, 201, "Order rejected - reason: the stop could not be routed")   # IBKR ends the stop
    orders.closed.add(1)                                                       # and no longer lists it
    orders.answer_cancel = (161, "Cancel attempted when order is not in a cancellable state. Order permId =77")
    out = ex.close_trade("t1", reason="stop")                                  # its list says the stop is gone
    assert out["ok"] and [t.order.orderType for t in orders.book.values()] == ["STP", "MKT"]


def test_a_stop_whose_move_ibkr_refused_late_rests_on_and_the_move_goes_again_once_ibkr_has_listed_it(monkeypatch):
    broker, orders, repo, ex = _moved_silently_at_ibkr(monkeypatch)
    orders.error(1, 201, "Order rejected - reason: the order can't be changed")   # IBKR's no, a moment late
    orders.listed_as[1] = "PreSubmitted"                                       # still working, IBKR's list will say
    ex.sync_open_orders()                                                      # back at 98; ib_async has it cancelled
    assert ex.protective_stops()[0]["order_id"] == "1"                         # so it is left resting - not cancelled
    assert [t.order.orderType for t in orders.book.values()] == ["STP"]        # for a move, nor replaced
    assert "PendingCancel" not in [entry.status for entry in orders.book[1].log]
    ex.sync_open_orders()                                                      # the list read put ib_async right
    assert orders.book[1].order.auxPrice == 99.0 and ex.protective_stops()[0]["stop_price"] == 99.0


def test_a_stop_that_filled_first_is_booked_and_no_second_exit_is_sent():
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    broker.live["1"] = OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                                   avg_fill_price=97.9)
    out = ex.close_trade("t1", reason="stop")                                  # the exit manager saw the same price
    assert out["ok"] and out["by"] == "broker-stop" and broker.exits() == []
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_price"], closed["exit_reason"]) == ("CLOSED", 97.9, "stop")
    assert closed["exit_decision_price"] == 98.0                               # the slippage is measured from the stop


def test_a_stop_the_broker_filled_is_booked_on_the_next_pass_with_its_reason():
    broker, repo, ex, heard = _setup()
    ex.STOP_MOVE_S = 0.0
    ex.sync_open_orders()
    repo.update_trade_risk("t1", stop_price=101.0)                            # trailed above the first stop
    ex.sync_open_orders()
    broker.live["1"] = OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                                   avg_fill_price=100.9)
    ex.sync_open_orders()
    closed = repo.get_trade("t1")
    assert closed["status"] == "CLOSED" and closed["exit_reason"] == "trailing-stop" and ex.protective_stops() == []
    assert "trade.closed" in [t for t, _ in heard] and len(broker.orders) == 1


def test_a_stop_that_never_moved_is_booked_as_a_stop_though_it_rests_at_the_rounded_price():
    broker, repo, ex, _ = _setup(_trade(stop_price=97.9968, initial_stop_price=97.9968))
    ex.sync_open_orders()
    assert broker.stops()[0].stop_price == 98.0                                # rounded to the cent to be placed
    broker.live["1"] = OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                                   avg_fill_price=97.95)
    ex.sync_open_orders()
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_reason"]) == ("CLOSED", "stop")    # the rounding is no move


def test_a_stop_an_earlier_run_left_at_the_rounded_first_stop_is_booked_as_a_stop():
    left = [OrderResult(order_id="77", status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.SHORT,
                        tag="stop:t1", order_type="STOP", stop_price=98.0)]
    broker, repo, ex, _ = _setup(_trade(stop_price=97.9968, initial_stop_price=97.9968), working=left)
    ex.sync_open_orders()
    assert ex.protective_stops()[0]["order_id"] == "77" and broker.modified == []   # followed, not moved
    broker.reports["77"] = OrderResult(order_id="77", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                                       avg_fill_price=97.95)
    ex.sync_open_orders()
    assert repo.get_trade("t1")["exit_reason"] == "stop"


def test_a_stop_counts_as_moved_only_by_half_a_tick_or_more():
    from autotradebot.execution.protective_stops import stop_exit_reason

    assert stop_exit_reason(97.9968, 98.0) == "stop"                           # cents from a dollar up
    assert stop_exit_reason(97.9968, 98.01) == "trailing-stop"
    assert stop_exit_reason(0.51234, 0.5123) == "stop"                         # hundredths of a cent below
    assert stop_exit_reason(0.51234, 0.5124) == "trailing-stop"
    assert stop_exit_reason(None, 98.0) == "stop"                              # no first stop on the record


def test_the_part_coming_off_shrinks_the_stop_first():
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    out = ex.close_trade("t1", reason="target-1", qty=5, after_fill={"stop_price": 100.05, "target_price": 106.0})
    assert out["ok"] and broker.modified == [("1", 98.0, 5.0)]                # five shares protected, five being sold
    assert broker.exits()[0].quantity == 5 and broker.cancelled == []
    broker.reports["2"] = OrderResult(order_id="2", status="FILLED", symbol="AAA", submitted_qty=5, filled_qty=5,
                                      avg_fill_price=104.0)
    ex.STOP_MOVE_S = 0.0
    ex.sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 5 and broker.modified[-1] == ("1", 100.05, None)  # ...then to break-even
    assert broker.live["1"].submitted_qty == 5 and len(broker.modified) == 2


def test_a_stop_cut_for_a_part_exit_that_never_went_grows_back_only_for_shares_the_account_shows():
    broker, _, ex, _ = _setup()
    ex.sync_open_orders()
    ex.close_trade("t1", reason="target-1", qty=5, after_fill={"stop_price": 100.05, "target_price": 106.0})
    assert broker.modified == [("1", 98.0, 5.0)]
    broker.reports["2"] = OrderResult(order_id="2", status="REJECTED", symbol="AAA", submitted_qty=5)   # it never went
    broker.positions["AAA"] = 5                                                # and the account shows five
    ex.sync_open_orders()
    assert len(broker.modified) == 1 and broker.live["1"].submitted_qty == 5  # never an order it can't cover
    broker.positions["AAA"] = 10
    ex.sync_open_orders()
    assert broker.modified[-1] == ("1", 98.0, 10.0) and ex.protective_stops()[0]["qty"] == 10.0


def test_a_stop_an_earlier_run_left_is_followed_and_strays_are_cancelled():
    left = [OrderResult(order_id="77", status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.SHORT,
                        tag="stop:t1", order_type="STOP", stop_price=98.0),
            OrderResult(order_id="78", status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.SHORT,
                        tag="stop:t1", order_type="STOP", stop_price=98.0),
            OrderResult(order_id="90", status="SUBMITTED", symbol="ZZZ", submitted_qty=4, side=Side.SHORT,
                        tag="stop:gone", order_type="STOP", stop_price=9.0)]
    broker, _, ex, _ = _setup(working=left)
    ex.sync_open_orders()
    assert broker.stops() == [] and ex.protective_stops()[0]["order_id"] == "77"   # followed, never doubled
    assert sorted(broker.cancelled) == ["78", "90"]                            # the double, and the one without a trade
    described = {o["order_id"]: (o["purpose"], o["trade_id"]) for o in ex.active_orders()}
    assert described["77"] == ("stop", "t1")


def _left_stop(qty=100, filled=0.0, avg=0.0):
    """The stop an earlier run left working at the broker, for a 100-share record."""
    return OrderResult(order_id="77", status="SUBMITTED", symbol="AAA", submitted_qty=qty, filled_qty=filled,
                       avg_fill_price=avg, side=Side.SHORT, tag="stop:t1", order_type="STOP", stop_price=98.0)


def test_a_stop_that_filled_in_part_while_the_app_was_off_is_booked_and_the_rest_gets_a_stop_from_the_record():
    broker, repo, ex, heard = _setup(_trade(quantity=100), positions={"AAA": 40}, working=[_left_stop()])
    # the order's own count says nothing filled; IBKR's executions of it say 60 shares did
    broker.get_fills = lambda symbol=None: [
        Fill(order_id="77", symbol="AAA", side=Side.SHORT, quantity=60, price=97.9, tag="stop:t1"),
        Fill(order_id="12", symbol="AAA", side=Side.SHORT, quantity=5, price=99.0, tag="exit:t9")]   # another order's
    ex.sync_open_orders()
    t = repo.get_trade("t1")
    assert (t["status"], t["quantity"]) == ("OPEN", 40)
    [reduced] = [p for topic, p in heard if topic == "trade.reduced"]
    assert (reduced["qty"], reduced["price"], reduced["reason"]) == (60, 97.9, "stop")
    assert broker.cancelled == ["77"] and ex.protective_stops() == []          # not followed: it would count them again
    ex._stop_retry.clear()
    ex.sync_open_orders()
    [stop] = broker.stops()
    assert (stop.quantity, stop.stop_price, stop.client_tag) == (40, 98.0, "stop:t1")   # sized from the record
    ex.sync_open_orders()
    restarted = _executor(broker, repo, bus=SimpleNamespace(publish=lambda topic, **p: heard.append((topic, p))))
    restarted.sync_open_orders()                                               # the same executions, another run
    assert restarted.protective_stops()[0]["order_id"] == "1" and len(broker.stops()) == 1   # the fresh stop, followed
    assert repo.get_trade("t1")["quantity"] == 40 and [t for t, _ in heard].count("trade.reduced") == 1


def test_a_stop_the_broker_filled_is_booked_with_its_fees_and_its_order():
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    broker.live["1"] = OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                                   avg_fill_price=97.9, commission=1.05)
    ex.sync_open_orders()
    assert repo.get_trade("t1")["status"] == "CLOSED" and repo.paid == [("t1", "EXIT", "1", 1.05)]


def test_a_stop_that_filled_while_the_app_was_off_is_booked_with_the_fees_of_the_shares_booked():
    broker, repo, ex, _ = _setup(_trade(quantity=100), positions={"AAA": 70}, working=[_left_stop()])
    # its executions show 60 shares sold, but the account is only 30 short of the record: 30 are booked
    broker.get_fills = lambda symbol=None: [
        Fill(order_id="77", symbol="AAA", side=Side.SHORT, quantity=30, price=97.9, tag="stop:t1", commission=0.3),
        Fill(order_id="77", symbol="AAA", side=Side.SHORT, quantity=30, price=97.9, tag="stop:t1", commission=0.3)]
    ex.sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 70
    assert repo.paid == [("t1", "EXIT", "77", pytest.approx(0.3))]


def test_a_stop_found_filled_for_the_whole_record_closes_it_once():
    broker, repo, ex, heard = _setup(_trade(quantity=100), positions={}, working=[_left_stop(filled=100, avg=97.8)])
    ex.sync_open_orders()                                                      # no executions here: the order's own count
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_reason"], closed["exit_price"]) == ("CLOSED", "stop", 97.8)
    ex._stop_retry.clear()
    ex.sync_open_orders()
    assert [t for t, _ in heard].count("trade.closed") == 1 and broker.stops() == [] and broker.cancelled == ["77"]


def test_executions_that_cannot_be_read_change_nothing():
    broker, repo, ex, heard = _setup(_trade(quantity=100), positions={"AAA": 40}, working=[_left_stop()])

    def unreadable(symbol=None):
        raise BrokerError("the executions didn't arrive")

    broker.get_fills = unreadable
    ex.sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 100 and broker.cancelled == []  # left to the share-count warning
    assert ex.protective_stops()[0]["order_id"] == "77" and "trade.reduced" not in [t for t, _ in heard]


def test_an_exit_right_after_a_start_stands_down_the_stop_an_earlier_run_left_and_only_one_exit_goes_out():
    from test_order_follow_up import CFG, SILENT
    from autotradebot.core.models import Quote
    from autotradebot.execution.exit_manager import ExitManager

    broker, repo, ex, _ = _setup()
    broker.live["77"] = _left_stop(qty=10)                                     # an earlier run's stop, still working
    broker.connected_since = time.monotonic()                                  # just connected: none taken over yet
    ex.sync_open_orders()
    assert ex.protective_stops() == [] and broker.cancelled == []
    em = ExitManager(repo, ex, quote_fn=lambda s: Quote(symbol=s, bid=97, ask=97, last=97), cfg=CFG,
                     bus=SILENT, venue=VENUE)
    em.run_once()                                                              # under the 98 stop: the app's own exit
    assert broker.cancelled == ["77"]                                          # the old stop stood down first
    (exit_order,) = broker.exits()
    assert (exit_order.quantity, exit_order.client_tag) == (10, "exit:t1")
    em.run_once()
    ex.sync_open_orders()
    assert len(broker.exits()) == 1 and broker.stops() == [] and ex.protective_stops() == []


def test_no_exit_goes_out_while_the_order_list_is_reloading_or_unreadable_and_no_stop_is_followed():
    from test_order_follow_up import _unanswered

    broker = _StopBroker({"AAA": 10, "BBB": 10})
    repo = _Repo([_trade(), _trade(id="p1", symbol="BBB", pair_id="pair_1")])
    ex = _executor(broker, repo)
    ex.STAND_DOWN_S = ex.STAND_DOWN_POLL_S = 0.0
    broker.connected_since = time.monotonic()                                  # an earlier run's stop may not be listed yet
    out = ex.close_trade("t1", reason="stop")
    assert not out["ok"] and "reloading" in out["reason"] and broker.orders == []
    assert ex.close_trade("p1", reason="pair-unwind")["ok"]                    # a pair leg has no stop to wait for
    broker.connected_since -= ex.RESYNC_GRACE_S + 1
    listed, broker.list_orders = broker.list_orders, _unanswered
    out = ex.close_trade("t1", reason="stop")
    assert not out["ok"] and "couldn't be read" in out["reason"] and len(broker.exits()) == 1
    broker.list_orders = listed
    assert ex.close_trade("t1", reason="stop")["ok"]                           # read, and nothing rests: it goes
    assert [(o.symbol, o.quantity) for o in broker.exits()] == [("BBB", 10), ("AAA", 10)]


def test_an_exit_held_back_while_the_order_list_reloads_goes_out_within_seconds_of_the_reload(monkeypatch):
    from test_order_follow_up import CFG
    from autotradebot.core.models import Quote
    from autotradebot.execution import exit_manager as module
    from autotradebot.execution.exit_manager import ExitManager

    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    events = []
    broker, repo, ex, _ = _setup()
    broker.connected_since = clock[0]                                          # just connected: nothing listed yet
    em = ExitManager(repo, ex, quote_fn=lambda s: Quote(symbol=s, bid=97, ask=97, last=97), cfg=CFG,
                     bus=SimpleNamespace(publish=lambda topic, **p: events.append(topic)), venue=VENUE)
    while not broker.exits() and clock[0] < 1000.0 + 3 * ex.RESYNC_GRACE_S:
        em.run_once()                                                          # under the 98 stop, pass after pass
        clock[0] += 1.0
    assert [o.quantity for o in broker.exits()] == [10]
    assert clock[0] <= 1000.0 + ex.RESYNC_GRACE_S + em.WAIT_RETRY_S + 1.0      # not a stretched back-off later
    assert "exit.failed" not in events                                         # a wait is no failed exit


def test_an_exit_that_keeps_waiting_on_the_broker_is_reported_and_reported_again(monkeypatch):
    from test_order_follow_up import CFG, _unanswered
    from autotradebot.core.models import Quote
    from autotradebot.execution import exit_manager as module
    from autotradebot.execution.exit_manager import ExitManager

    clock = [5000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    events = []
    broker, repo, ex, _ = _setup()
    broker.list_orders = _unanswered                                           # never read since the start
    em = ExitManager(repo, ex, quote_fn=lambda s: Quote(symbol=s, bid=97, ask=97, last=97), cfg=CFG,
                     bus=SimpleNamespace(publish=lambda topic, **p: events.append((topic, p))), venue=VENUE)

    def run(seconds):                                                          # exit-manager passes a second apart,
        end = clock[0] + seconds                                               # the price under the 98 stop
        while clock[0] < end:
            em.run_once()
            clock[0] += 1.0
        return [p for topic, p in events if topic == "exit.failed"]

    assert run(em.WAIT_WARN_S - 5) == [] and broker.exits() == []              # a wait is no failed exit...
    [failed] = run(10)                                                         # ...but one that goes on is told
    assert "waiting on the broker" in failed["reason"] and "couldn't be read" in failed["reason"]
    assert len(run(em.WAIT_REPEAT_S - 20)) == 1                                # not on every try
    assert len(run(30)) == 2 and broker.exits() == []                          # but again a few minutes on


def _waiting_exit(monkeypatch, price):
    """The exit manager over a trade whose order list never answers, on a clock of its own; ``price``: [the last]."""
    from test_order_follow_up import CFG, _unanswered
    from autotradebot.core.models import Quote
    from autotradebot.execution import exit_manager as module
    from autotradebot.execution.exit_manager import ExitManager

    clock, failed = [5000.0], []
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    broker, repo, ex, _ = _setup()
    broker.list_orders = _unanswered
    em = ExitManager(repo, ex, quote_fn=lambda s: Quote(symbol=s, bid=price[0], ask=price[0], last=price[0]), cfg=CFG,
                     bus=SimpleNamespace(publish=lambda topic, **p: failed.append(p) if topic == "exit.failed" else None),
                     venue=VENUE)

    def run(seconds, apart=1.0):                                               # passes ``apart`` seconds apart
        end = clock[0] + seconds
        while clock[0] < end:
            em.run_once()
            clock[0] += apart
        return failed

    return broker, em, run


def test_an_exit_held_back_by_order_list_reads_that_time_out_is_reported_though_its_tries_come_far_apart(monkeypatch):
    broker, em, run = _waiting_exit(monkeypatch, price=[97.0])                 # under the 98 stop
    # each read of the list waits out its timeout - the exit's, and the order sync's own - so tries come ~20 s apart
    [failed] = run(em.WAIT_WARN_S + 20.0, apart=20.0)
    assert "waiting on the broker" in failed["reason"] and broker.exits() == []


def test_an_exit_wait_ends_when_the_price_comes_back_and_one_wanted_again_starts_afresh(monkeypatch):
    price = [97.0]
    broker, em, run = _waiting_exit(monkeypatch, price)
    assert run(em.WAIT_WARN_S - 10) == []                                      # under the stop, waiting 80 s
    price[0] = 99.0                                                            # back over it: no exit wanted
    run(5)
    price[0] = 97.0                                                            # under it again: a fresh wait
    assert run(em.WAIT_WARN_S - 10) == []
    assert len(run(20)) == 1 and broker.exits() == []


def test_an_unreadable_order_list_no_longer_holds_back_the_exit_of_a_trade_already_looked_for():
    from test_order_follow_up import _unanswered

    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()                                                      # a full list: nothing left for t1
    broker.live["1"].status = "CANCELED"                                       # the broker drops the stop
    ex.sync_open_orders()
    assert ex.protective_stops() == []
    broker.list_orders = _unanswered                                           # and its orders can't be read now
    broker.positions["AAA"] = 6
    out = ex.close_trade("t1", reason="stop")
    assert out["ok"] and [o.quantity for o in broker.exits()] == [6]           # capped by the shares held, as before


def test_an_unreadable_order_list_no_longer_holds_back_the_exit_of_a_trade_this_run_opened():
    from test_order_follow_up import _unanswered

    broker, repo = _StopBroker({"AAA": 10}), _Repo([])
    ex = _executor(broker, repo)
    ex.STAND_DOWN_S = ex.STAND_DOWN_POLL_S = 0.0
    _day_entry(ex)
    broker.list_orders = _unanswered
    broker.reports["1"] = OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                                      avg_fill_price=100.0)
    ex.sync_open_orders()                                                      # booked; no stop placed blind
    [t] = repo.open_trades()
    assert broker.stops() == [] and ex.close_trade(t["id"], reason="stop")["ok"]
    assert [o.quantity for o in broker.orders if o.client_tag.startswith("exit:")] == [10]


def test_a_stop_dropped_after_a_refused_move_holds_the_exit_back_again_while_the_list_cant_be_read():
    from test_order_follow_up import _unanswered

    broker, repo, ex, _ = _setup(can_modify=False)
    ex.STOP_MOVE_S = 0.0
    ex.sync_open_orders()
    repo.update_trade_risk("t1", stop_price=99.0)
    ex.sync_open_orders()                                                      # cancelled to be replaced - not yet seen gone
    assert broker.cancelled == ["1"] and ex.protective_stops() == []
    listed, broker.list_orders = broker.list_orders, _unanswered
    out = ex.close_trade("t1", reason="stop")
    assert not out["ok"] and out["wait"] and broker.exits() == []
    broker.list_orders = listed                                                # a full list shows it gone: the exit goes
    assert ex.close_trade("t1", reason="stop")["ok"] and [o.quantity for o in broker.exits()] == [10]


def test_the_empty_list_ibkr_answers_while_disconnected_is_no_look_for_an_earlier_runs_stop(monkeypatch):
    from test_order_follow_up import _unanswered
    from autotradebot.core.models import OrderRequest

    broker, orders = _ibkr_broker(monkeypatch)                                 # the account holds the 10 shares
    broker.place_order(OrderRequest(symbol="AAA", side=Side.SHORT, quantity=10, order_type=OrderType.STOP,
                                    stop_price=98.0, tif=TimeInForce.GTC, is_entry=False, client_tag="stop:t1"))
    ex = _executor(broker, _Repo([_trade()]))                                  # a fresh run: an earlier run's stop rests
    ex.STAND_DOWN_S = ex.STAND_DOWN_POLL_S = 0.0
    broker._connected = False                                                  # IBKR's servers lost: it lists nothing
    out = ex.close_trade("t1", reason="manual")
    assert not out["ok"] and out.get("wait")
    broker._connected, broker.connected_since = True, time.monotonic()        # back, its orders reloading -
    broker.list_orders = _unanswered                                           # and not answering yet
    out = ex.close_trade("t1", reason="stop")
    assert not out["ok"] and out["wait"]
    assert [t.order.orderType for t in orders.book.values()] == ["STP"]       # no market exit beside the stop


def test_a_position_left_without_a_stop_because_the_order_list_cant_be_read_is_reported():
    from test_order_follow_up import _unanswered

    broker, _, ex, heard = _setup()
    broker.list_orders = _unanswered
    ex.sync_open_orders()
    assert broker.stops() == [] and ex.unprotected() == ["t1"]
    ex._bare_since["t1"] -= ex.UNPROTECTED_WARN_S
    ex.sync_open_orders()
    [missing] = [p for topic, p in heard if topic == "stop.missing"]
    assert "couldn't be read" in missing["reason"] and broker.orders == []
    assert missing["exit_held"] is True                                        # its exit waits too: no "exits it itself"


def test_an_exit_beside_an_earlier_runs_stop_that_filled_in_part_while_the_app_was_off_books_it_and_waits():
    broker, repo, ex, heard = _setup(_trade(quantity=100), positions={"AAA": 40})
    broker.live["77"] = _left_stop(filled=60, avg=97.9)                        # 60 of its 100 shares sold while off
    out = ex.close_trade("t1", reason="manual")
    assert not out["ok"] and "filled while the app was off" in out["reason"] and broker.exits() == []
    assert repo.get_trade("t1")["quantity"] == 40 and broker.cancelled == ["77"]
    out = ex.close_trade("t1", reason="manual")                                # the cancel has landed: the rest goes
    assert out["ok"] and [o.quantity for o in broker.exits()] == [40]
    assert [t for t, _ in heard].count("trade.reduced") == 1


def test_an_exit_beside_an_earlier_runs_stop_that_filled_whole_while_the_app_was_off_books_it_and_sends_nothing():
    broker, repo, ex, _ = _setup(_trade(quantity=100), positions={})
    broker.live["77"] = _left_stop(filled=100, avg=97.8)                       # its shares all sold while off
    out = ex.close_trade("t1", reason="manual")
    assert out["ok"] and out["by"] == "broker-stop" and broker.exits() == []
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_reason"], closed["exit_price"]) == ("CLOSED", "stop", 97.8)


def test_a_record_closed_some_other_way_takes_its_stop_with_it():
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    repo.close_trade("t1", 99.0, "closed in TWS")
    ex.sync_open_orders()
    assert broker.cancelled == ["1"] and ex.protective_stops() == []


def test_a_stop_the_broker_drops_is_placed_again():
    broker, _, ex, heard = _setup()
    ex.STOP_RETRY_S = 0.0
    ex.sync_open_orders()
    broker.live["1"].status, broker.live["1"].message = "CANCELED", "cancelled by the exchange"
    ex.sync_open_orders()
    assert [t for t, _ in heard if t.startswith("stop.")] == ["stop.placed", "stop.lost", "stop.placed"]
    assert len(broker.stops()) == 2 and ex.protective_stops()[0]["order_id"] == "2"


def test_pair_legs_and_other_venues_get_no_stop():
    broker = _StopBroker({"AAA": 10, "BBB": 10})
    repo = _Repo([_trade(id="p1", pair_id="pair_1"), _trade(id="o1", symbol="BBB", broker="paper")])
    ex = _executor(broker, repo)
    ex.sync_open_orders()
    assert broker.stops() == [] and VENUE == "ibkr-paper"


def test_switching_venue_forgets_the_stops_without_touching_them():
    broker, _, ex, _ = _setup()
    ex.sync_open_orders()
    ex.rebind(_Broker(), venue="paper")
    assert ex.protective_stops() == [] and broker.cancelled == []


def test_an_exit_the_exchange_cannot_fill_never_touches_the_stop(monkeypatch):
    from autotradebot.execution.executor import Executor
    from autotradebot.util import clock

    broker, _, ex, _ = _setup()
    ex.sync_open_orders()
    monkeypatch.setattr(Executor, "_session_now", staticmethod(lambda: clock.Session.POST))     # after the close
    out = ex.close_trade("t1", reason="quit")
    assert not out["ok"] and out["market_closed"] and "market is closed" in out["reason"]
    assert broker.cancelled == [] and broker.exits() == [] and len(ex.protective_stops()) == 1   # nothing was touched
    monkeypatch.setattr(Executor, "_session_now", staticmethod(lambda: clock.Session.REGULAR))
    assert ex.close_trade("t1", reason="quit")["ok"] and broker.cancelled == ["1"]


def test_cancelling_the_working_orders_keeps_the_stops_that_protect_positions():
    from autotradebot.core.enums import StrategyKind, Timeframe
    from autotradebot.core.models import Account, Play
    from test_order_follow_up import PLAN

    stray = OrderResult(order_id="90", status="SUBMITTED", symbol="ZZZ", submitted_qty=4, side=Side.LONG, tag="")
    broker, _, ex, _ = _setup(working=[stray])
    ex.sync_open_orders()                                                       # the stop for t1: order 1
    entry = Play(symbol="BBB", side=Side.LONG, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                 timeframe=Timeframe.SWING, entry=50.0, stop=48.0, targets=[56.0])
    entry.suggested_qty = 10
    ex.execute_play(entry, Account(account_id="DU"), plan=PLAN)                # a working entry: order 2
    counts = ex.cancel_working_orders()
    assert counts == {"entries": 1, "exits": 0, "others": 1, "stops_kept": 1}
    assert sorted(broker.cancelled) == ["2", "90"] and len(ex.protective_stops()) == 1


def test_stopping_a_quit_calls_off_the_exits_it_sent_and_the_stops_go_back():
    broker, _, ex, _ = _setup()
    ex.sync_open_orders()                                                       # stop: order 1
    assert ex.close_trade("t1", reason="quit")["ok"]                           # the quit's exit: order 2, left working
    assert ex.cancel_exits() == 1 and broker.cancelled == ["1", "2"]
    broker.reports["2"] = OrderResult(order_id="2", status="CANCELED", symbol="AAA", submitted_qty=10)
    ex.sync_open_orders()                                                       # the exit is gone...
    assert ex.pending_exit_trade_ids() == set() and len(ex.protective_stops()) == 1   # ...and a stop rests again
    assert [s.quantity for s in broker.stops()] == [10, 10]


def test_a_position_without_a_stop_at_the_broker_is_reported_and_reported_again():
    broker, _, ex, heard = _setup(positions={})                                 # the broker shows no shares
    ex.STOP_RETRY_S = 0.0
    ex.sync_open_orders()
    assert broker.stops() == [] and ex.unprotected() == ["t1"]
    assert "stop.missing" not in [t for t, _ in heard]                         # not straight away
    ex._bare_since["t1"] -= ex.UNPROTECTED_WARN_S
    ex.sync_open_orders()
    missing = [p for t, p in heard if t == "stop.missing"]
    assert len(missing) == 1 and missing[0]["symbol"] == "AAA" and "no stop placed" in missing[0]["reason"]
    assert missing[0]["exit_held"] is False                                    # the app exits it itself meanwhile
    ex.sync_open_orders()
    assert len([t for t, _ in heard if t == "stop.missing"]) == 1                # not on every pass
    ex._bare_warned["t1"] -= ex.UNPROTECTED_REPEAT_S
    ex.sync_open_orders()
    assert len([t for t, _ in heard if t == "stop.missing"]) == 2                # but again a few minutes on
    assert broker.orders == []                                                 # and it never places anything itself

    broker.positions["AAA"] = 10                                               # the shares show up
    ex._stop_retry.clear()
    ex.sync_open_orders()
    assert len(broker.stops()) == 1 and ex.unprotected() == []


def test_the_shares_of_a_part_filled_entry_get_their_stop_once_the_stalled_rest_is_cancelled():
    from test_order_follow_up import PLAN
    from autotradebot.core.enums import StrategyKind, Timeframe
    from autotradebot.core.models import Account, Play

    broker, repo = _StopBroker({"AAA": 4}), _Repo([])
    ex = _executor(broker, repo)
    ex.STAND_DOWN_S = ex.STAND_DOWN_POLL_S = 0.0
    play = Play(symbol="AAA", side=Side.LONG, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                timeframe=Timeframe.INTRADAY, entry=100.0, stop=98.0, targets=[104.0])
    play.suggested_qty = 10
    ex.execute_play(play, Account(account_id="DU"), plan=PLAN)
    broker.reports["1"] = OrderResult(order_id="1", status="WORKING", symbol="AAA", submitted_qty=10,
                                      filled_qty=4, avg_fill_price=100.0)
    ex.sync_open_orders()
    assert broker.stops() == []                                           # four shares bought, no record yet
    assert ex.expire_entries(mono=ex._pending["1"].first_fill_at + ex.cfg.partial_entry_wait_s) == ["1"]
    broker.reports["1"] = OrderResult(order_id="1", status="CANCELED", symbol="AAA", submitted_qty=10,
                                      filled_qty=4, avg_fill_price=100.0)
    ex.sync_open_orders()                                                 # booked, and protected in the same pass
    [stop] = broker.stops()
    assert (stop.quantity, stop.stop_price, stop.side) == (4.0, 98.0, Side.SHORT)


# ---------------------------------------------------------------- orders that finished while the app wasn't following them
def _day_entry(ex, symbol="AAA"):
    from test_order_follow_up import PLAN
    from autotradebot.core.enums import StrategyKind, Timeframe
    from autotradebot.core.models import Account, Play

    play = Play(symbol=symbol, side=Side.LONG, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                timeframe=Timeframe.INTRADAY, entry=100.0, stop=98.0, targets=[104.0])
    play.suggested_qty = 10
    ex.execute_play(play, Account(account_id="DU"), plan=PLAN)
    return play


def test_an_entry_the_broker_no_longer_knows_is_booked_from_its_executions_and_gets_its_stop():
    broker, repo, heard = _StopBroker({"AAA": 10}), _Repo([]), []
    ex = _executor(broker, repo, bus=SimpleNamespace(publish=lambda topic, **p: heard.append((topic, p))))
    play = _day_entry(ex)
    # it filled while the connection was down: the broker no longer knows the order, its executions show the fill
    broker.reports["1"] = OrderResult(order_id="1", status="UNKNOWN", symbol="?", submitted_qty=0)
    broker.get_fills = lambda symbol=None: [
        Fill(order_id="1", symbol="AAA", side=Side.LONG, quantity=10, price=99.97, tag=play.id),
        Fill(order_id="5", symbol="AAA", side=Side.SHORT, quantity=3, price=101.0, tag="exit:t9")]   # another order's
    for _ in range(ex.LOST_AFTER_POLLS):
        ex.sync_open_orders()
    [t] = repo.open_trades()
    assert (t["symbol"], t["quantity"], t["entry_price"]) == ("AAA", 10, 99.97)
    [stop] = broker.stops()
    assert (stop.quantity, stop.stop_price, stop.side, stop.client_tag) == (10, 98.0, Side.SHORT, f"stop:{t['id']}")
    assert "order.failed" not in [topic for topic, _ in heard] and ex.working_entries() == []


def test_an_entry_found_filled_after_a_reconnect_is_booked_and_protected(monkeypatch):
    from test_ibkr_adapter import _execution, _rebuilt

    broker, orders = _ibkr_broker(monkeypatch)                                 # the account holds the 10 shares
    repo = _Repo([])
    ex = _executor(broker, repo)
    play = _day_entry(ex)
    contract = orders.book[1].contract
    orders.book.clear()                                                        # the connection drops as it fills
    _rebuilt(orders, contract, 9001, "Filled", [_execution(1, 10.0, 99.96, broker.client_id)], action="BUY",
             totalQuantity=10, orderType="LMT", lmtPrice=100.0, orderRef=play.id)
    ex.sync_open_orders()
    [t] = repo.open_trades()
    assert (t["quantity"], t["entry_price"]) == (10.0, 99.96)
    stop = ex.protective_stops()[0]
    assert (stop["trade_id"], stop["qty"], stop["stop_price"]) == (t["id"], 10.0, 98.0)


def _sent(play_id, symbol, tags=()):
    """A play-log row an earlier run sent and never heard the end of."""
    return {"id": play_id, "symbol": symbol, "side": "LONG", "strategy": "vwap_reclaim", "kind": "TECHNICAL",
            "timeframe": "INTRADAY", "entry": 100.0, "stop": 98.0, "targets": [104.0], "confidence": 0.7,
            "sector": "", "tags": list(tags), "evidence": {}, "status": "SUBMITTED"}


def test_an_entry_an_earlier_run_sent_that_filled_while_the_app_was_off_is_booked_at_the_start_and_protected():
    from test_order_follow_up import _working

    broker = _StopBroker({"AAA": 10, "BBB": 2, "CCC": 5, "FFF": 3},
                         working=[_working("31", side=Side.LONG, tag="play_rest")])
    repo, asked = _Repo([]), []
    rows = [_sent("play_off", "AAA"), _sent("play_rest", "BBB"), _sent("play_leg", "CCC", tags=["pair-leg"]),
            _sent("play_none", "DDD"), _sent("play_sold", "EEE"), _sent("play_part", "FFF")]
    repo.submitted_plays = lambda since, until: asked.append((since, until)) or rows
    broker.get_fills = lambda symbol=None: [
        Fill(order_id="11", symbol="AAA", side=Side.LONG, quantity=6, price=100.0, tag="play_off"),
        Fill(order_id="11", symbol="AAA", side=Side.LONG, quantity=4, price=100.05, tag="play_off"),
        Fill(order_id="31", symbol="BBB", side=Side.LONG, quantity=2, price=50.0, tag="play_rest"),   # still working
        Fill(order_id="41", symbol="CCC", side=Side.LONG, quantity=5, price=20.0, tag="play_leg"),    # of no known pair
        Fill(order_id="51", symbol="EEE", side=Side.LONG, quantity=5, price=30.0, tag="play_sold"),   # sold by hand
        Fill(order_id="61", symbol="FFF", side=Side.LONG, quantity=8, price=40.0, tag="play_part")]   # 3 still held
    ex = _executor(broker, repo)
    broker.is_connected = False
    ex.sync_open_orders()
    assert repo.open_trades() == [] and asked == []                            # looked for once it is connected
    broker.is_connected = True
    ex.sync_open_orders()
    t, part = repo.open_trades()
    assert (t["symbol"], t["quantity"]) == ("AAA", 10) and t["entry_price"] == pytest.approx(100.02)
    assert (part["symbol"], part["quantity"], part["entry_price"]) == ("FFF", 3, 40.0)   # what the account holds
    assert [(s.symbol, s.quantity, s.stop_price, s.client_tag) for s in broker.stops()] == [
        ("AAA", 10, 98.0, f"stop:{t['id']}"), ("FFF", 3, 98.0, f"stop:{part['id']}")]
    ex.sync_open_orders()
    ex.sync_open_orders()
    assert len(repo.open_trades()) == 2 and len(asked) == 2                    # once more, for the one taken over since
    since, until = asked[0]
    assert until - since == dt.timedelta(hours=ex.ENTRY_LOOKBACK_H)


def test_an_entry_that_fills_between_the_look_for_it_and_its_take_over_is_booked_too():
    from test_order_follow_up import _working

    working = _working("31", side=Side.LONG, tag="play_late")
    broker, repo = _StopBroker(working=[working]), _Repo([])
    repo.submitted_plays = lambda since, until: [_sent("play_late", working.symbol)]
    broker.get_fills = lambda symbol=None: list(fills)
    fills, listing = [], broker.list_orders
    ex = _executor(broker, repo)
    broker.list_orders = lambda status=None: []
    ex.adopt_working_orders()                                                  # the list is still incomplete
    broker.list_orders = listing
    ex.sync_open_orders()                                                      # seen working: to be taken over next
    broker.list_orders = lambda status=None: []                                # ...but it fills first
    fills.append(Fill(order_id="31", symbol=working.symbol, side=Side.LONG, quantity=10, price=100.0, tag="play_late"))
    broker.positions[working.symbol] = 10
    ex.sync_open_orders()
    [t] = repo.open_trades()
    assert (t["quantity"], t["entry_price"]) == (10, 100.0) and [s.quantity for s in broker.stops()] == [10]


def _day_trade_sent(repo, symbol):
    """A day trade's play in the play log, sent by an earlier run. Its setup holds 90 minutes at most."""
    from autotradebot.core.enums import StrategyKind, Timeframe
    from autotradebot.core.models import Play

    play = Play(symbol=symbol, side=Side.LONG, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                timeframe=Timeframe.INTRADAY, entry=100.0, stop=98.0, targets=[104.0, 108.0])
    play.expected_hold_typical, play.expected_hold_max = 30.0, 90.0
    repo.record_play(play)
    repo.set_play_status(play.id, "SUBMITTED", "autopilot")
    return play


def _stamped(at):
    """``at`` as a record keeps it: naive UTC."""
    return at.replace(tzinfo=None).isoformat()


def test_an_entry_that_filled_while_the_app_was_off_is_booked_at_its_own_time_and_its_time_stop_counts_from_it(repo):
    from autotradebot.execution.exit_manager import ExitManager
    from autotradebot.util import clock

    play, day = _day_trade_sent(repo, "T07"), clock.prev_trading_day(clock.session_date())
    first, last = (dt.datetime.combine(day, dt.time(10, minute), tzinfo=clock.NY).astimezone(dt.timezone.utc)
                   for minute in (0, 1))
    broker = _StopBroker({"T07": 10})
    broker.get_fills = lambda symbol=None: [
        Fill(order_id="11", symbol="T07", side=Side.LONG, quantity=6, price=100.0, tag=play.id, ts=first),
        Fill(order_id="11", symbol="T07", side=Side.LONG, quantity=4, price=100.0, tag=play.id, ts=last)]
    ex = _executor(broker, repo)
    ex.sync_open_orders()
    [t] = [t for t in repo.open_trades() if t["symbol"] == "T07"]
    try:
        assert (t["entry_time"], t["session_date"]) == (_stamped(last), day.isoformat())
        assert [f["ts"] for f in repo.trade_record(t["id"])["fills"]] == [_stamped(last)]
        assert t["time_status"] == "overdue"                                # its 90 minutes are long over
        em = ExitManager(repo, ex, lambda s: None, SimpleNamespace(enabled=True, intraday_time_stop=True))
        assert em._time_exit(t) == "time-stop"
    finally:
        repo.delete_trade(t["id"])


def test_a_target_and_a_stop_that_filled_while_the_app_was_off_are_booked_at_their_own_times(repo):
    play, now = _day_trade_sent(repo, "T08"), dt.datetime.now(dt.timezone.utc)
    tid = repo.open_trade(play, 100.0, 100, VENUE, "11", entry_time=now - dt.timedelta(hours=5))
    part, rest = now - dt.timedelta(hours=4), now - dt.timedelta(hours=3)
    working = [OrderResult(order_id=oid, status="SUBMITTED", symbol="T08", submitted_qty=qty, side=Side.SHORT,
                           tag=f"{tag}:{tid}", order_type=kind, stop_price=98.0, limit_price=104.0)
               for oid, tag, kind, qty in (("76", "tgt", "LIMIT", 40), ("77", "stop", "STOP", 100))]
    broker = _StopBroker({}, working=working)
    broker.get_fills = lambda symbol=None: [
        Fill(order_id="76", symbol="T08", side=Side.SHORT, quantity=40, price=104.0, tag=f"tgt:{tid}", ts=part),
        Fill(order_id="77", symbol="T08", side=Side.SHORT, quantity=60, price=97.8, tag=f"stop:{tid}", ts=rest)]
    try:
        _executor(broker, repo).sync_open_orders()
        record = repo.trade_record(tid)
        assert [(f["quantity"], f["ts"]) for f in record["fills"] if f["leg"] == "EXIT"] == [
            (40, _stamped(part)), (60, _stamped(rest))]
        assert (record["trade"]["status"], record["trade"]["exit_time"]) == ("CLOSED", _stamped(rest))
    finally:
        repo.delete_trade(tid)


def test_a_stop_booked_from_its_executions_or_the_brokers_report_carries_the_time_it_filled():
    at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=25)
    fill = Fill(order_id="1", symbol="AAA", side=Side.SHORT, quantity=10, price=97.95, tag="stop:t1", ts=at)
    for report in (OrderResult(order_id="1", status="UNKNOWN", symbol="?", submitted_qty=0),
                   OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                               avg_fill_price=97.95, fills=[fill])):
        broker, repo, ex, _ = _setup()
        ex.sync_open_orders()                                                  # the stop rests: order 1
        broker.reports["1"], broker.get_fills = report, lambda symbol=None: [fill]
        for _ in range(ex.LOST_AFTER_POLLS):
            ex.sync_open_orders()
        assert repo.filled == [("t1", "EXIT", at)], report.status


def test_an_executions_read_that_fails_at_the_start_is_tried_again_and_the_entry_still_booked():
    broker = _StopBroker({"AAA": 10})
    repo, asked = _Repo([]), []
    repo.submitted_plays = lambda since, until: [_sent("play_off", "AAA")]

    def get_fills(symbol=None):                                                # IBKR's: raises when it can't say
        asked.append(symbol)
        if len(asked) == 1:
            raise BrokerError("IBKR's executions for the account couldn't be read: no answer in time")
        return [Fill(order_id="11", symbol="AAA", side=Side.LONG, quantity=10, price=100.0, tag="play_off")]

    broker.get_fills = get_fills
    broker.connected_since = time.monotonic()                                  # just connected: its lists reload
    ex = _executor(broker, repo)
    ex.sync_open_orders()
    assert asked == []                                                         # not looked for until they have
    broker.connected_since -= ex.RESYNC_GRACE_S + 1
    ex.sync_open_orders()
    ex.sync_open_orders()
    assert repo.open_trades() == [] and asked == [None]                        # failed - tried again in a while
    ex._entries_retry_at -= ex.ENTRY_LOOK_RETRY_S
    ex.sync_open_orders()
    [t] = repo.open_trades()
    assert (t["symbol"], t["quantity"], asked) == ("AAA", 10, [None, None])
    assert [(s.symbol, s.quantity) for s in broker.stops()] == [("AAA", 10)]


def test_an_entry_whose_booking_fails_at_the_start_is_looked_for_again_and_the_others_still_booked():
    broker, repo = _StopBroker({"AAA": 10, "BBB": 5}), _Repo([])
    repo.submitted_plays = lambda since, until: [_sent("play_a", "AAA"), _sent("play_b", "BBB")]
    broker.get_fills = lambda symbol=None: [
        Fill(order_id="11", symbol="AAA", side=Side.LONG, quantity=10, price=100.0, tag="play_a"),
        Fill(order_id="12", symbol="BBB", side=Side.LONG, quantity=5, price=50.0, tag="play_b")]
    opened, tries = repo.open_trade, []

    def open_trade(play, *a, **k):
        tries.append(play.id)
        if len(tries) == 1:
            raise RuntimeError("database is locked")                          # another thread is writing
        return opened(play, *a, **k)

    repo.open_trade = open_trade
    ex = _executor(broker, repo)
    ex.sync_open_orders()
    assert [t["symbol"] for t in repo.open_trades()] == ["BBB"]                # the other one is booked all the same
    ex.sync_open_orders()
    assert len(repo.open_trades()) == 1                                        # tried again in a while...
    ex._entries_retry_at -= ex.ENTRY_LOOK_RETRY_S
    ex.sync_open_orders()
    assert sorted((t["symbol"], t["quantity"]) for t in repo.open_trades()) == [("AAA", 10), ("BBB", 5)]   # ...once


def test_a_stop_the_broker_no_longer_knows_is_booked_from_its_executions_before_it_is_given_up():
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()                                                      # the stop rests: order 1
    broker.reports["1"] = OrderResult(order_id="1", status="UNKNOWN", symbol="?", submitted_qty=0)
    broker.get_fills = lambda symbol=None: [
        Fill(order_id="1", symbol="AAA", side=Side.SHORT, quantity=10, price=97.95, tag="stop:t1"),
        Fill(order_id="9", symbol="AAA", side=Side.SHORT, quantity=10, price=97.0, tag="stop:t1")]  # another stop's
    for _ in range(ex.LOST_AFTER_POLLS):
        ex.sync_open_orders()
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_reason"], closed["exit_price"]) == ("CLOSED", "stop", 97.95)
    assert "stop.lost" not in [topic for topic, _ in heard] and broker.stops()[1:] == []


def _unreadable_executions(symbol=None):
    raise BrokerError("IBKR's executions didn't arrive in time")


@pytest.mark.parametrize("executions", ["filled", "none", "unreadable"])
def test_an_exit_looks_in_the_executions_of_a_stop_the_broker_no_longer_knows_before_it_goes(executions):
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()                                                      # the stop rests: order 1
    broker.reports["1"] = OrderResult(order_id="1", status="UNKNOWN", symbol="?", submitted_qty=0)
    broker.get_fills = {                                                       # the link was down as it finished
        "filled": lambda symbol=None: [Fill(order_id="1", symbol="AAA", side=Side.SHORT, quantity=10, price=97.95,
                                            tag="stop:t1")],
        "none": lambda symbol=None: [],
        "unreadable": _unreadable_executions,
    }[executions]
    out = ex.close_trade("t1", reason="manual")
    t = repo.get_trade("t1")
    if executions == "filled":                                                 # booked - and nothing more sent
        assert out["ok"] and out["by"] == "broker-stop" and broker.exits() == []
        assert (t["status"], t["exit_reason"], t["exit_price"]) == ("CLOSED", "stop", 97.95)
    elif executions == "none":                                                 # gone, unfilled: the exit goes
        assert out["ok"] and [o.quantity for o in broker.exits()] == [10]
    else:                                                                      # not known whether it filled: it waits
        assert not out["ok"] and out["wait"] and broker.exits() == [] and t["status"] == "OPEN"
        assert ex.protective_stops()[0]["order_id"] == "1"


def test_an_unanswered_exit_whose_stop_stood_down_is_said_at_once_and_every_few_minutes_while_it_cant_be_found(
        monkeypatch):
    from autotradebot.brokers.base import OrderOutcomeUnknown
    from autotradebot.execution import executor as executor_module, protective_stops as stops_module

    now = [1000.0]
    for module in (executor_module, stops_module):
        monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()                                                      # the stop rests: order 1
    resting = broker.place_order

    def unanswered(req):
        if req.order_type is OrderType.STOP:
            return resting(req)
        broker.orders.append(req)                                              # it may have reached the broker
        raise OrderOutcomeUnknown("IBKR didn't answer the order within 10 s", order_ref=req.client_tag)

    broker.place_order = unanswered
    out = ex.close_trade("t1", reason="stop")
    assert out["wait"] and out["sent_unknown"] and broker.cancelled == ["1"]  # the stop stood down for it
    [first] = [p for topic, p in heard if topic == "order.unconfirmed"]        # said at once
    assert first["trade_id"] == "t1" and first["bare"] and "no stop there" in first["msg"]

    def unreadable(status=None):                                               # the open orders keep timing out
        raise BrokerError("IBKR's open orders didn't arrive within 10 s")

    broker.list_orders, said = unreadable, []
    for _ in range(int(ex.UNPROTECTED_WARN_S + ex.UNPROTECTED_REPEAT_S) // 4 + 1):     # passes 4 s apart
        now[0] += 4.0
        heard.clear()
        ex.sync_open_orders()
        said += [(now[0] - 1000.0, p) for topic, p in heard if topic == "order.unconfirmed"]
    # the look for it settles nothing meanwhile, so it is said a minute and a half on, and again five minutes later
    assert [round(at) for at, _ in said] == [92, 392]
    assert all(p["bare"] and "no stop at the broker" in p["msg"] for _, p in said)
    assert len(broker.exits()) == 1 and len(broker.stops()) == 1 and ex.pending_exit_trade_ids() == {"t1"}

    broker.list_orders = lambda status=None: []                                # readable again: it never went out
    heard.clear()
    ex.sync_open_orders()
    assert ex.pending_exit_trade_ids() == set() and "order.failed" in [topic for topic, _ in heard]
    assert ex._unknown_said == {}


# ---------------------------------------------------------------- shares closed without a record
def test_closing_an_unbooked_entrys_shares_without_a_record_settles_it_so_no_record_stop_or_exit_follows():
    from test_order_follow_up import _unbooked_entry

    broker, repo = _StopBroker({"AAA": 10}), _Repo([])
    ex, play, allow = _unbooked_entry(broker, repo)
    out = ex.close_untracked("AAA", "LONG", 10)                                # the Exit under Shares without a record
    unwind = broker.orders[-1]
    assert out["ok"] and (unwind.client_tag, unwind.side, unwind.quantity) == ("unwind:AAA", Side.SHORT, 10)
    # the entry is off the books in the same step: its play is never sent again, nor booked after a restart
    assert ex.working_entries() == [] and ex._unbooked == {} and play.status is PlayStatus.ERROR
    assert repo.settled[-1][:2] == (play.id, "ERROR") and repo.settled[-1][2]["status"] == "UNWOUND"
    # the close works at the broker (held for the open, say) when the database takes bookings again
    broker.working.append(OrderResult(order_id=out["order_id"], status="SUBMITTED", symbol="AAA", submitted_qty=10,
                                      side=Side.SHORT, tag="unwind:AAA", raw={"mine": True}))
    allow()
    ex.sync_open_orders()
    # no record for shares being sold - so no stop beside the close, and no exit of the record's own after it
    assert repo.open_trades() == [] and broker.stops() == [] and len(broker.orders) == 2


def _answer_closes_with(broker, error):
    """The broker answers every order closing shares without a record with ``error``. Returns the ones it was sent."""
    sent, place = [], broker.place_order

    def place_order(req):
        if req.client_tag.startswith("unwind:"):
            sent.append(req)
            raise error
        return place(req)

    broker.place_order = place_order
    return sent


def test_a_refused_close_of_shares_without_a_record_says_why_and_their_entry_is_still_booked():
    from test_order_follow_up import _unbooked_entry

    broker, repo = _StopBroker({"AAA": 10}), _AuditedRepo([])
    ex, play, allow = _unbooked_entry(broker, repo)
    sent = _answer_closes_with(broker, OrderRejected("AAA can't be sold right now"))
    assert ex.close_untracked("AAA", "LONG", 10) == {"ok": False, "reason": "AAA can't be sold right now"}
    row = repo.rows("PLACE")[-1]
    assert (row["ok"], row["request"]["tag"], row["message"]) == (False, "unwind:AAA", "AAA can't be sold right now")
    assert not ex.flatten_untracked("AAA", "LONG", 10) and len(sent) == 2      # refused, so it may be tried again
    # nothing was sold, so the entry stays followed: with the database back its shares get their record and their stop
    assert [w["unbooked"] for w in ex.working_entries()] == [True] and play.status is not PlayStatus.ERROR
    allow()
    ex.sync_open_orders()
    [t] = repo.open_trades()
    assert (t["symbol"], t["quantity"], play.status) == ("AAA", 10, PlayStatus.FILLED)
    assert [s.quantity for s in broker.stops()] == [10]


@pytest.mark.parametrize("error, why", [(OrderOutcomeUnknown("no answer within 10 s"), "no answer within 10 s"),
                                        (TimeoutError(), "no answer from the broker in time")])
def test_an_unanswered_close_of_shares_without_a_record_may_have_sold_them_so_their_entry_is_let_go(error, why):
    from test_order_follow_up import _unbooked_entry

    broker, repo = _StopBroker({"AAA": 10}), _AuditedRepo([])
    ex, play, allow = _unbooked_entry(broker, repo)
    sent = _answer_closes_with(broker, error)
    out = ex.close_untracked("AAA", "LONG", 10)
    assert out == {"ok": False, "sent_unknown": True,
                   "reason": f"{why}. Check the AAA position before closing it again."}
    row = repo.rows("PLACE")[-1]
    assert (row["ok"], row["message"], row["response"]["outcome"]) == (False, why, "unknown")
    # it may have reached the broker: a record opened now would get a stop and an exit that sell those shares again
    assert ex.working_entries() == [] and ex._unbooked == {} and play.status is PlayStatus.ERROR
    allow()
    ex.sync_open_orders()
    assert repo.open_trades() == [] and broker.stops() == [] and len(sent) == 1    # nor is it sent again by itself
    broker.positions["AAA"] = 0                                                # it had gone through
    out = ex.close_untracked("AAA", "LONG", 10)                                # an Exit on a list not refreshed yet
    assert not out["ok"] and "nothing sent" in out["reason"] and len(sent) == 1


def test_shares_booked_since_they_were_listed_without_a_record_are_not_closed_again_by_that_exit():
    from test_order_follow_up import _unbooked_entry

    broker, repo = _StopBroker({"AAA": 10}), _Repo([])
    ex, _, allow = _unbooked_entry(broker, repo)                               # listed under Shares without a record...
    allow()
    ex.sync_open_orders()                                                      # ...booked, with its stop, just before
    [t] = repo.open_trades()                                                   # the Exit reaches the executor
    out = ex.close_untracked("AAA", "LONG", 10)
    assert not out["ok"] and "no AAA shares beyond the trade records" in out["reason"]
    assert [o.client_tag for o in broker.orders if o.client_tag.startswith("unwind:")] == []
    broker.positions["AAA"] = 15                                               # five more bought outside the app
    out = ex.close_untracked("AAA", "LONG", 15)
    assert out["ok"] and out["qty"] == 5 and broker.orders[-1].quantity == 5   # only those
    assert repo.get_trade(t["id"])["status"] == "OPEN"


def test_shares_without_a_record_already_being_closed_are_not_closed_a_second_time():
    def closing(qty, tag):
        return OrderResult(order_id="c1", status="SUBMITTED", symbol="AAA", submitted_qty=qty, side=Side.SHORT, tag=tag,
                           raw={"mine": True})

    # ten without a record, their close waiting for the open: another Exit would leave the account ten short
    broker, _, ex, _ = _setup(positions={"AAA": 20}, working=[closing(10, "unwind:AAA")])
    out = ex.close_untracked("AAA", "LONG", 10)
    assert not out["ok"] and "already working" in out["reason"] and broker.orders == []
    broker.working[:] = [closing(4, "unwind:AAA")]                             # four of them on their way: the other six
    out = ex.close_untracked("AAA", "LONG", 10)
    assert out["ok"] and (out["qty"], broker.orders[-1].quantity) == (6, 6)

    # one placed by hand may be selling any of the shares held: never more than are left beside it
    broker, _, ex, _ = _setup(positions={"AAA": 20}, working=[closing(15, "")])
    out = ex.close_untracked("AAA", "LONG", 10)
    assert out["ok"] and broker.orders[-1].quantity == 5
    # the record's own exit sells the record's shares, not these
    broker, _, ex, _ = _setup(positions={"AAA": 20}, working=[closing(10, "exit:t1")])
    out = ex.close_untracked("AAA", "LONG", 10)
    assert out["ok"] and broker.orders[-1].quantity == 10


def test_a_closing_order_working_at_the_broker_is_no_cover_for_a_stop_nor_room_for_an_exit():
    # a close of shares without a record still working when a record for those shares appears
    unwind = OrderResult(order_id="u1", status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.SHORT,
                         tag="unwind:AAA", raw={"mine": True})
    broker, repo, ex, heard = _setup(working=[unwind])
    ex.SHARES_RETRY_S = 0.0
    ex.sync_open_orders()
    assert broker.stops() == []                                                # it would sell the same shares twice
    [why] = [p["reason"] for topic, p in heard if topic == "stop.failed"]
    assert "10 of them being sold by orders working there" in why
    out = ex.close_trade("t1", reason="stop")
    assert not out["ok"] and "already working cover all" in out["reason"] and broker.exits() == []

    broker.working.clear()                                                     # it went (or was called off)
    ex._stop_retry.clear()
    ex.sync_open_orders()
    assert [(s.client_tag, s.quantity) for s in broker.stops()] == [("stop:t1", 10)]


def _two_records():
    """Two records of 10 AAA each (t1, t2), both stops resting on the 20 shares held. Returns what _setup does, and
    t2's stop's order id."""
    broker, repo, ex, heard = _setup(positions={"AAA": 20})
    repo.t["t2"] = _trade(id="t2", entry_time="2026-09-03T09:50:00")
    ex.STOP_RETRY_S = ex.SHARES_RETRY_S = 0.0
    ex.sync_open_orders()
    [stop_t2] = [s.order_id for s in broker.live.values() if s.tag == "stop:t2"]
    return broker, repo, ex, heard, stop_t2


def _resting(broker, tag):
    return [s for s in broker.live.values() if s.tag == tag and s.status not in ("CANCELED", "FILLED")]


@pytest.mark.parametrize("held, at_once, then", [(20, [("stop:t1", 10), ("stop:t2", 10)], []),
                                                  (15, [("stop:t1", 10)], [("stop:t2", 5)]),
                                                  (10, [("stop:t1", 10)], []), (9, [], [("stop:t1", 9)])])
def test_two_records_in_one_stock_never_rest_stops_for_more_shares_than_the_account_holds(held, at_once, then):
    broker, repo, ex, heard = _setup(positions={"AAA": held})                  # two records of 10 each
    repo.t["t2"] = _trade(id="t2", entry_time="2026-09-03T09:50:00")
    ex.STOP_RETRY_S = ex.SHARES_RETRY_S = 0.0
    ex.sync_open_orders()
    assert [(s.client_tag, s.quantity) for s in broker.stops()] == at_once
    for _ in range(3):                                                         # seen again: the shares left get theirs
        ex.sync_open_orders()
    stops = [(s.client_tag, s.quantity) for s in broker.stops()]
    assert stops == at_once + then
    assert sum(qty for _, qty in stops) == held                                # both triggering can't leave it short
    said = [p["reason"] for topic, p in heard if topic == "stop.failed"]
    if held == 15:                                                             # the shares are there, and spoken for
        assert said == ["AAA: no stop placed - the broker shows 15 shares, 10 of them covered by the orders resting "
                        "for the stock's other record(s), the record 10"]


def test_the_second_record_gets_its_stop_once_the_account_holds_the_shares_for_both():
    broker, repo, ex, heard = _setup(positions={"AAA": 15})
    repo.t["t2"] = _trade(id="t2", entry_time="2026-09-03T09:50:00")
    ex.STOP_RETRY_S = ex.SHARES_RETRY_S = 0.0
    ex.sync_open_orders()
    assert [s.client_tag for s in broker.stops()] == ["stop:t1"]
    broker.positions["AAA"] = 20                                               # the rest of a fill lands
    ex.sync_open_orders()
    assert [(s.client_tag, s.quantity) for s in broker.stops()] == [("stop:t1", 10), ("stop:t2", 10)]


def test_a_stop_an_earlier_run_left_for_another_record_counts_before_this_run_follows_it():
    left = [OrderResult(order_id="77", status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.SHORT,
                        tag="stop:t2", order_type="STOP", stop_price=98.0)]
    broker, repo, ex, heard = _setup(positions={"AAA": 15}, working=left)
    repo.t["t2"] = _trade(id="t2", entry_time="2026-09-03T09:50:00")
    ex.STOP_RETRY_S = ex.SHARES_RETRY_S = 0.0
    ex.sync_open_orders()                                                      # t1 is looked at first: t2's stop rests
    assert broker.stops() == []                                                # no second whole stop on 15 shares
    assert [(s["trade_id"], s["order_id"], s["qty"]) for s in ex.protective_stops()] == [("t2", "77", 10.0)]
    ex.sync_open_orders()
    assert [(s.client_tag, s.quantity) for s in broker.stops()] == [("stop:t1", 5)]   # the five it leaves


def test_a_record_on_the_other_side_of_the_stock_is_no_claim_on_the_shares():
    broker, repo, ex, heard = _setup(positions={"AAA": 10})
    ex.sync_open_orders()                                                      # the long record's stop rests
    repo.t["t9"] = _trade(id="t9", side="SHORT", stop_price=103.0, initial_stop_price=103.0)
    assert ex._covered_for_others("t9", "AAA", "SHORT", Side.LONG, []) == 0.0  # a long's sell stop covers no short
    assert ex._covered_for_others("t9", "AAA", "LONG", Side.SHORT, []) == 10.0
    assert ex._covered_for_others("t1", "AAA", "LONG", Side.SHORT, []) == 0.0  # a record's own stop is not another's
    assert ex._covered_for_others("t9", "BBB", "LONG", Side.SHORT, []) == 0.0  # nor is another stock's
    del repo.t["t1"]                                                           # a record that can't be read: counted
    assert ex._covered_for_others("t9", "AAA", "SHORT", Side.LONG, []) == 10.0


def test_another_records_cover_is_what_its_stop_still_holds_not_its_targets_first_size():
    from autotradebot.execution.protective_stops import _Stop

    broker, repo, ex, heard = _setup(positions={"AAA": 16})
    repo.t["t2"] = _trade(id="t2", entry_time="2026-09-03T09:50:00")
    # t1's target for 10 has filled 4: the broker's group has cut its stop to the 6 left
    ex._stops["t1"] = _Stop("51", "t1", "AAA", 6.0, 98.0, group="g")
    ex._targets["t1"] = _Stop("52", "t1", "AAA", 10.0, 110.0, group="g")
    assert ex._covered_for_others("t2", "AAA", "LONG", Side.SHORT, []) == 6.0   # the stop's, not the target's 10
    # the broker's list, read before the stop was cut in this pass, still shows it at 10: what this run holds wins
    stale = [OrderResult(order_id="51", status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.SHORT,
                         tag="stop:t1", order_type="STOP", stop_price=98.0)]
    assert ex._covered_for_others("t2", "AAA", "LONG", Side.SHORT, stale) == 6.0
    del ex._stops["t1"]                                                         # a target alone: what it has left
    broker.reports["52"] = OrderResult(order_id="52", status="SUBMITTED", symbol="AAA", submitted_qty=10, filled_qty=4)
    assert ex._covered_for_others("t2", "AAA", "LONG", Side.SHORT, []) == 6.0

    def silent(order_id):
        raise BrokerError("no answer")

    broker.get_order = silent                                                   # the broker can't say: all of it
    assert ex._covered_for_others("t2", "AAA", "LONG", Side.SHORT, []) == 10.0


def test_a_second_records_fill_still_landing_is_looked_at_again_within_seconds():
    broker, repo, ex, heard = _setup(positions={"AAA": 14})                    # t1's 10, and 4 of t2's 10 so far
    repo.t["t2"] = _trade(id="t2", entry_time="2026-09-03T09:50:00")
    ex.SHARES_RETRY_S, ex.STOP_RETRY_S = 0.0, 3600.0
    ex.sync_open_orders()
    assert [s.client_tag for s in broker.stops()] == ["stop:t1"]
    broker.positions["AAA"] = 20                                               # the rest lands
    ex.sync_open_orders()                                                      # no half-minute wait for it
    assert [(s.client_tag, s.quantity) for s in broker.stops()] == [("stop:t1", 10), ("stop:t2", 10)]


def test_a_stop_grows_back_only_for_shares_the_stocks_other_records_leave():
    broker, repo, ex, heard, stop_t2 = _two_records()                          # 10 + 10 on the 20 held, both stops resting
    [stop_t1] = [s.order_id for s in broker.live.values() if s.tag == "stop:t1"]
    out = ex.close_trade("t1", reason="target-1", qty=5, after_fill={"stop_price": 100.05, "target_price": 106.0})
    assert broker.modified == [(stop_t1, 98.0, 5.0)]                           # cut for the part coming off
    broker.reports[out["order_id"]] = OrderResult(order_id=out["order_id"], status="REJECTED", symbol="AAA",
                                                  submitted_qty=5)             # the part exit never went
    broker.positions["AAA"] = 15                                               # and five were sold outside the app
    ex.sync_open_orders()
    assert broker.live[stop_t1].submitted_qty == 5                             # 15 less the other record's 10: no more
    assert broker.live[stop_t2].submitted_qty == 10
    broker.positions["AAA"] = 20
    ex.sync_open_orders()
    assert broker.live[stop_t1].submitted_qty == 10                            # the shares are back: grown again


# ---------------------------------------------------------------- shares that left the account without the app
def _sizes(ex):
    """The shares each record's stop covers at the broker, by trade id."""
    return {s["trade_id"]: s["qty"] for s in ex.protective_stops()}


def _cuts(heard):
    return [(p["trade_id"], p["qty"], p["held"]) for topic, p in heard if topic == "stop.cut"]


@pytest.mark.parametrize("side, stop, sign", [("LONG", 98.0, 1), ("SHORT", 103.0, -1)])
def test_a_stop_resting_for_more_shares_than_are_held_is_cut_to_them_and_grows_back_with_them(side, stop, sign):
    broker, _, ex, heard = _setup(_trade(side=side, stop_price=stop, initial_stop_price=stop),
                                  positions={"AAA": 10 * sign})
    ex.sync_open_orders()
    broker.positions["AAA"] = 4 * sign                                         # six closed in the broker's own window
    ex.sync_open_orders()
    assert broker.modified == [] and _cuts(heard) == []                        # a fill may still be landing
    for _ in range(3):
        ex.sync_open_orders()
    assert broker.modified == [("1", stop, 4.0)] and _sizes(ex) == {"t1": 4.0}
    assert broker.cancelled == [] and len(broker.stops()) == 1                 # in place: never without a stop
    assert _cuts(heard) == [("t1", 4.0, 4.0)]                                  # and said once
    [said] = [p["reason"] for topic, p in heard if topic == "stop.cut"]
    assert "holds only 4 of the shares on record" in said and "covers 4 of the 10" in said
    broker.positions["AAA"] = 7 * sign                                         # some of them come back, then all
    ex.sync_open_orders()
    assert _sizes(ex) == {"t1": 7.0}
    broker.positions["AAA"] = 15 * sign
    for _ in range(3):
        ex.sync_open_orders()
    assert _sizes(ex) == {"t1": 10.0} and len(broker.modified) == 3            # the record's shares, never more
    assert broker.cancelled == [] and len(broker.stops()) == 1


def test_shares_sold_outside_the_app_take_the_newest_records_stop_down_first():
    broker, repo, ex, heard, stop_t2 = _two_records()                          # 10 + 10 on 20, both stops resting
    for held, sizes in ((15, {"t1": 10.0, "t2": 5.0}), (10, {"t1": 10.0}), (6, {"t1": 6.0})):
        broker.positions["AAA"] = held
        for _ in range(4):
            ex.sync_open_orders()
        assert _sizes(ex) == sizes
        assert sum(float(s.submitted_qty) for tag in ("stop:t1", "stop:t2") for s in _resting(broker, tag)) == held
    assert broker.cancelled == [stop_t2] and len(broker.stops()) == 2          # t1's never went, nor was any doubled
    assert _cuts(heard) == [("t2", 5.0, 15.0), ("t2", 0.0, 10.0), ("t1", 6.0, 6.0)]
    assert "stop.failed" not in [topic for topic, _ in heard]                  # not said a second time in other words
    broker.positions["AAA"] = 20                                               # the shares are back
    for _ in range(3):
        ex.sync_open_orders()
    assert _sizes(ex) == {"t1": 10.0, "t2": 10.0}


def test_stops_an_earlier_run_left_are_cut_to_the_shares_held_now():
    left = [OrderResult(order_id=oid, status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.SHORT, tag=tag,
                        order_type="STOP", stop_price=98.0) for oid, tag in (("77", "stop:t1"), ("78", "stop:t2"))]
    broker, repo, ex, heard = _setup(positions={"AAA": 15})
    broker.live.update({o.order_id: o for o in left})
    repo.t["t2"] = _trade(id="t2", entry_time="2026-09-03T09:50:00")
    ex.sync_open_orders()                                                      # both taken over
    assert _sizes(ex) == {"t1": 10.0, "t2": 10.0}
    ex.sync_open_orders()
    assert _sizes(ex) == {"t1": 10.0, "t2": 5.0} and broker.stops() == [] and broker.cancelled == []


def test_the_shares_left_of_a_record_get_a_stop_when_none_rests():
    broker, _, ex, heard = _setup(positions={"AAA": 4})                        # its stop was lost, six sold by hand
    ex.STOP_RETRY_S = ex.SHARES_RETRY_S = 0.0
    ex.sync_open_orders()
    assert broker.stops() == []                                                # a fill may still be landing
    ex.sync_open_orders()
    assert [(s.quantity, s.stop_price) for s in broker.stops()] == [(4, 98.0)] and ex.unprotected() == []
    assert _cuts(heard) == [("t1", 4.0, 4.0)]
    broker.positions["AAA"] = 10
    ex.sync_open_orders()
    assert _sizes(ex) == {"t1": 10.0} and len(broker.stops()) == 1


@pytest.mark.parametrize("held, sent, resting", [(7, 5, {"t1": 2.0}), (4, 4, {})])
def test_a_part_exit_beside_a_stop_cut_to_the_shares_held_never_adds_up_to_more_than_them(held, sent, resting):
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    broker.positions["AAA"] = held
    ex.sync_open_orders()
    ex.sync_open_orders()
    assert _sizes(ex) == {"t1": float(held)}
    out = ex.close_trade("t1", reason="target-1", qty=5, after_fill={"stop_price": 100.05, "target_price": 106.0})
    assert out["ok"] and [o.quantity for o in broker.exits()] == [sent] and _sizes(ex) == resting
    broker.reports[out["order_id"]] = OrderResult(order_id=out["order_id"], status="FILLED", symbol="AAA",
                                                  submitted_qty=sent, filled_qty=sent, avg_fill_price=104.0)
    broker.positions["AAA"] = held - sent
    for _ in range(3):
        ex.sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 10 - sent and _sizes(ex) == resting


@pytest.mark.parametrize("held, sent, resting", [(7, 5, {"t1": 2.0}), (4, 4, {})])
def test_a_part_exit_beside_a_stop_an_earlier_run_cut_never_adds_up_to_more_than_the_shares_held(held, sent, resting):
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    broker.positions["AAA"] = held
    ex.sync_open_orders()
    ex.sync_open_orders()
    assert _sizes(ex) == {"t1": float(held)}                                   # cut - and the app starts again
    ex = _executor(broker, repo)
    ex.STAND_DOWN_S = ex.STAND_DOWN_POLL_S = 0.0
    ex.sync_open_orders()
    assert _sizes(ex) == {"t1": float(held)}
    assert ex.close_trade("t1", reason="target-1", qty=5)["ok"]
    assert [o.quantity for o in broker.exits()] == [sent] and _sizes(ex) == resting


def test_a_part_exit_beside_a_stop_not_cut_yet_leaves_it_the_shares_that_will_be_there():
    broker, _, ex, _ = _setup()
    ex.sync_open_orders()
    broker.positions["AAA"] = 7                                                # three sold outside the app just now
    assert ex.close_trade("t1", reason="target-1", qty=5)["ok"]
    assert [o.quantity for o in broker.exits()] == [5] and _sizes(ex) == {"t1": 2.0}


def test_a_part_exit_tried_again_leaves_the_stop_cut_for_the_first_try_resting():
    broker, _, ex, _ = _setup()
    ex.sync_open_orders()
    out = ex.close_trade("t1", reason="target-1", qty=5)
    broker.reports[out["order_id"]] = OrderResult(order_id=out["order_id"], status="REJECTED", symbol="AAA",
                                                  submitted_qty=5)
    ex._on_order_update(broker.reports[out["order_id"]])                       # refused, and tried again at once
    assert ex.close_trade("t1", reason="target-1", qty=5)["ok"]
    assert _sizes(ex) == {"t1": 5.0} and "1" not in broker.cancelled          # (order 1 is the stop)


def test_a_stop_goes_when_the_account_holds_none_of_its_shares_and_comes_back_with_them():
    broker, _, ex, heard = _setup()
    ex.STOP_RETRY_S = ex.SHARES_RETRY_S = 0.0
    ex.sync_open_orders()
    broker.positions["AAA"] = -3                                               # sold outside, and more than there were
    for _ in range(4):
        ex.sync_open_orders()
    assert broker.cancelled == ["1"] and _sizes(ex) == {} and len(broker.stops()) == 1
    assert _cuts(heard) == [("t1", 0.0, 0.0)] and "holds none of the shares" in heard[-1][1]["reason"]
    broker.positions["AAA"] = 10
    ex.sync_open_orders()
    assert _sizes(ex) == {"t1": 10.0}


def test_a_stop_found_filled_as_it_is_let_go_is_booked():
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()
    broker.positions["AAA"] = 0                                                # the stop filled: the account says so...
    ex.sync_open_orders()

    def cancel(order_id):                                                      # ...before the order does
        broker.live["1"].status, broker.live["1"].filled_qty, broker.live["1"].avg_fill_price = "FILLED", 10, 97.9

    broker.cancel_order = cancel
    ex.STAND_DOWN_S = 1.0
    ex.sync_open_orders()
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_reason"], closed["exit_price"]) == ("CLOSED", "stop", 97.9)
    assert _cuts(heard) == []


def test_a_cut_the_broker_refuses_has_the_stop_placed_afresh_for_the_shares_held():
    broker, _, ex, _ = _setup(can_modify=False)
    ex.sync_open_orders()
    broker.positions["AAA"] = 4
    ex.sync_open_orders()
    ex.sync_open_orders()
    assert broker.cancelled == ["1"] and ex.protective_stops() == []
    ex._stop_retry.clear()
    ex.sync_open_orders()
    assert _sizes(ex) == {"t1": 4.0} and [s.quantity for s in broker.stops()] == [10, 4]


def _unread_account(broker, repo, ex):
    broker.get_account = _account_unanswered


def _reloading(broker, repo, ex):
    broker.connected_since = time.monotonic()


def _entry_working(broker, repo, ex):
    ex._pending["9"] = SimpleNamespace(order_id="9", kind="entry", trade_id=None, qty=5.0, left_seen=None,
                                       play=SimpleNamespace(id="p9", symbol="AAA"))
    broker.reports["9"] = OrderResult(order_id="9", status="SUBMITTED", symbol="AAA", submitted_qty=5)
    ex.expire_entries = ex._on_order_update = lambda *a: []


def _stop_filling(broker, repo, ex):
    broker.live["1"].filled_qty = 2                                            # two sold, the account ahead of it


def _records_both_ways(broker, repo, ex):
    repo.t["p1"] = _trade(id="p1", side="SHORT", pair_id="pair1", quantity=6)   # a pair's leg: the account nets them


@pytest.mark.parametrize("unsure", [_unread_account, _reloading, _entry_working, _stop_filling, _records_both_ways])
def test_a_stop_is_left_at_its_size_while_the_shares_held_are_not_known_for_sure(unsure):
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()
    broker.positions["AAA"] = 4
    unsure(broker, repo, ex)
    for _ in range(4):
        ex.sync_open_orders()
    assert broker.modified == [] and broker.cancelled == [] and _sizes(ex) == {"t1": 10.0} and _cuts(heard) == []


def test_a_shortfall_counts_only_once_two_passes_a_few_seconds_apart_have_seen_it(monkeypatch):
    from autotradebot.execution import protective_stops as module

    now = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    broker, _, ex, _ = _setup()
    ex.SHORTFALL_S = type(ex).SHORTFALL_S
    ex.sync_open_orders()
    broker.positions["AAA"] = 4
    ex.sync_open_orders()
    now[0] += 0.5
    ex.sync_open_orders()                                                      # a Refresh right behind: no second look
    broker.positions["AAA"] = 6
    now[0] += 4.0
    ex.sync_open_orders()                                                      # shares arriving: looked at afresh
    assert broker.modified == []
    now[0] += 4.0
    ex.sync_open_orders()
    assert broker.modified == [("1", 98.0, 6.0)]


def test_an_exit_filled_whose_booking_waits_sells_nothing_more_so_another_record_keeps_a_stop_and_its_exit():
    broker, repo, ex, heard, stop_t2 = _two_records()
    real_close = repo.close_trade

    def refuse_t1(tid, *a, **k):                                               # the database won't take t1's close
        if tid == "t1":
            raise RuntimeError("database is locked")
        return real_close(tid, *a, **k)

    repo.close_trade = refuse_t1
    out = ex.close_trade("t1", reason="stop")
    broker.reports[out["order_id"]] = OrderResult(order_id=out["order_id"], status="FILLED", symbol="AAA",
                                                  submitted_qty=10, filled_qty=10, avg_fill_price=97.8)
    broker.positions["AAA"] = 10                                               # t1's ten are gone: t2's are left
    ex.sync_open_orders()
    assert ex.pending_exit_trade_ids() == {"t1"} and repo.get_trade("t1")["status"] == "OPEN"   # booked later
    broker.live[stop_t2].status = "CANCELED"                                   # t2's stop dropped by the broker...
    ex.sync_open_orders()
    assert len(_resting(broker, "stop:t2")) == 1                               # ...is placed again on its 10 shares
    assert "stop.failed" not in [topic for topic, _ in heard]
    out = ex.close_trade("t2", reason="eod-flatten")                           # and t2's own exit goes out
    assert out["ok"] and [(o.client_tag, o.quantity) for o in broker.exits()] == [("exit:t1", 10), ("exit:t2", 10)]


def test_the_part_a_working_exit_has_sold_is_not_counted_again_against_the_shares_held():
    broker, repo, ex, heard, stop_t2 = _two_records()
    out = ex.close_trade("t1", reason="stop")
    broker.reports[out["order_id"]] = OrderResult(order_id=out["order_id"], status="SUBMITTED", symbol="AAA",
                                                  submitted_qty=10, filled_qty=4, avg_fill_price=97.8)
    broker.positions["AAA"] = 16                                               # 4 sold, 6 still to sell
    broker.live[stop_t2].status = "CANCELED"
    ex.sync_open_orders()
    assert len(_resting(broker, "stop:t2")) == 1 and "stop.failed" not in [topic for topic, _ in heard]
    broker.positions["AAA"] = 15                                               # one more sold, not reported yet
    broker.live[_resting(broker, "stop:t2")[0].order_id].status = "CANCELED"
    ex.sync_open_orders()
    assert _resting(broker, "stop:t2") == []                                   # 15 held less 6 to sell can't cover it


# ---------------------------------------------------------------- one caller at a time: threads side by side
def test_two_closes_sent_together_send_one_exit_and_the_second_hears_at_once():
    broker, _, ex, _ = _setup()
    ex.sync_open_orders()                                                      # stop 1 rests
    ex.STAND_DOWN_S, ex.STAND_DOWN_POLL_S = 2.0, 0.01
    sending, place = threading.Event(), broker.place_order

    def place_order(req):                                                      # the first close's exit is on its way
        sending.set()
        time.sleep(0.5)
        return place(req)

    broker.place_order = place_order
    first = []
    closing = threading.Thread(target=lambda: first.append(ex.close_trade("t1", reason="stop")))
    closing.start()
    assert sending.wait(2)
    began = time.monotonic()
    second = ex.close_trade("t1", reason="manual")                             # the Close button, meanwhile
    waited = time.monotonic() - began
    closing.join(5)
    assert first[0]["ok"] and [o.quantity for o in broker.exits()] == [10]
    assert not second["ok"] and second["wait"] and second["reason"] == "An exit for this position is already being sent"
    assert waited < 0.3                                                        # not queued behind the first


def test_two_order_syncs_side_by_side_book_an_entry_filled_while_the_app_was_off_once_and_rest_one_stop():
    broker, repo = _StopBroker({"AAA": 10}), _Repo([])
    repo.submitted_plays = lambda since, until: [_sent("play_off", "AAA")]
    filled = [Fill(order_id="11", symbol="AAA", side=Side.LONG, quantity=10, price=100.0, tag="play_off")]
    broker.get_fills = lambda symbol=None: time.sleep(0.1) or list(filled)    # IBKR takes a moment to answer...
    opened = repo.open_trade
    repo.open_trade = lambda *a, **k: time.sleep(0.1) or opened(*a, **k)       # ...and so does the database
    ex = _executor(broker, repo)
    together = threading.Barrier(2)

    def sync():                                                                # the sync loop, and the Refresh button
        together.wait(2)
        ex.sync_open_orders()

    passes = [threading.Thread(target=sync) for _ in range(2)]
    for p in passes:
        p.start()
    for p in passes:
        p.join(10)
    [t] = repo.open_trades()
    assert (t["symbol"], t["quantity"]) == ("AAA", 10)
    assert [(s.quantity, s.client_tag) for s in broker.stops()] == [(10, f"stop:{t['id']}")]


def test_the_order_sync_books_nothing_of_a_stop_fill_an_exit_took_and_booked_first():
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()                                                      # stop 1 rests
    stop = broker.live["1"]
    stop.status, stop.filled_qty, stop.avg_fill_price = "CANCELED", 4, 97.9   # four filled, then it was cancelled
    read, inside = broker.get_order, []

    def get_order(order_id):                                                   # an exit's stand-down finds it done
        if order_id == "1" and not inside:                                     # just as the pass reads it, and books
            inside.append(1)                                                   # its fill first
            ex._stand_down("t1")
        return read(order_id)

    broker.get_order = get_order
    ex.sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 6 and [t for t, _ in heard].count("trade.reduced") == 1


def test_an_exit_books_nothing_of_a_stop_fill_the_order_sync_took_and_booked_first():
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()                                                      # stop 1 rests
    stop = broker.live["1"]
    stop.status, stop.filled_qty, stop.avg_fill_price = "CANCELED", 4, 97.9   # four filled, then it was cancelled
    read, inside = broker.get_order, []

    def get_order(order_id):                                                   # the order sync's watch finds it done
        if order_id == "1" and not inside:                                     # just as the stand-down reads it, and
            inside.append(1)                                                   # books its fill first
            ex._watch_one(ex._stops, ex._book_stop_fill, ex._stops["t1"])
        return read(order_id)

    broker.get_order = get_order
    out = ex.close_trade("t1", reason="manual")
    assert repo.get_trade("t1")["quantity"] == 6 and [t for t, _ in heard].count("trade.reduced") == 1
    assert not out["ok"] and out["wait"] and broker.exits() == []              # the rest goes on its next try
    assert ex.close_trade("t1", reason="manual")["ok"] and [o.quantity for o in broker.exits()] == [6]



def test_a_stop_fill_whose_booking_fails_is_booked_on_the_next_pass_and_nothing_else_is_done_meanwhile():
    broker, repo, ex, heard = _setup()
    ex.STOP_MOVE_S = 0.0
    ex.sync_open_orders()                                                      # the stop rests: order 1
    calls = _refuses_once(repo, "close_trade")
    broker.live["1"] = OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                                   avg_fill_price=97.9)
    repo.update_trade_risk("t1", stop_price=99.0)                              # the exit manager ratchets the record
    ex.sync_open_orders()
    assert repo.get_trade("t1")["status"] == "OPEN" and ex.fill_unbooked("t1")
    assert len(broker.stops()) == 1 and broker.modified == []                  # never moved, nor placed afresh
    out = ex.close_trade("t1", reason="stop")                                  # the exit manager sees the cross
    assert not out["ok"] and out["wait"] and broker.exits() == []              # no exit of the app's own beside it
    assert [t for t, _ in heard].count("order.unbooked") == 1

    ex.sync_open_orders()
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_price"], closed["exit_reason"]) == ("CLOSED", 97.9, "stop")
    assert not ex.fill_unbooked("t1") and ex.protective_stops() == [] and len(calls) == 2
    assert len(broker.orders) == 1 and broker.modified == []


def test_a_stop_fill_an_exit_finds_whose_booking_fails_holds_the_exit_back_until_the_next_pass_books_it():
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()                                                      # the stop rests: order 1
    calls = _refuses_once(repo, "close_trade")
    broker.live["1"] = OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                                   avg_fill_price=97.9)
    out = ex.close_trade("t1", reason="stop")                                  # its stand-down finds the stop filled
    assert not out["ok"] and out["wait"] and broker.exits() == [] and ex.fill_unbooked("t1")
    ex.sync_open_orders()
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_price"], closed["exit_reason"]) == ("CLOSED", 97.9, "stop")
    assert ex.close_trade("t1", reason="stop")["reason"] == "trade not open" and broker.exits() == []
    assert len(calls) == 2


@pytest.mark.parametrize("found_by", ["the order sync", "an exit's stand-down"])
def test_a_stop_fill_whose_record_the_database_wont_read_is_kept_and_booked_on_the_next_pass(found_by):
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()                                                      # the stop rests: order 1
    broker.live["1"] = OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                                   avg_fill_price=97.9)
    read, refused = repo.get_trade, []

    def busy_while_booking(tid):                     # the database busy as the stop, out of its book, is booked
        if not refused and "t1" not in ex._stops:
            refused.append(tid)
            raise RuntimeError("database is locked")
        return read(tid)

    repo.get_trade = busy_while_booking
    if found_by == "the order sync":
        ex.sync_open_orders()
    else:
        out = ex.close_trade("t1", reason="stop")
        assert not out["ok"] and out["wait"]                                   # no exit of the app's own beside it
    assert refused and repo.get_trade("t1")["status"] == "OPEN" and ex.fill_unbooked("t1")
    assert [t for t, _ in heard].count("order.unbooked") == 1
    ex.sync_open_orders()
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_price"], closed["exit_reason"]) == ("CLOSED", 97.9, "stop")
    assert ex.protective_stops() == [] and broker.exits() == []

def test_syncs_exits_entries_take_overs_and_cancels_from_many_threads_never_deadlock():
    from test_order_follow_up import PLAN
    from autotradebot.core.enums import StrategyKind, Timeframe
    from autotradebot.core.models import Account, Play

    broker = _StopBroker({"AAA": 10, "BBB": 10, "CCC": 5, "EEE": 5})
    repo = _Repo([_trade(id="t1"), _trade(id="t2", symbol="BBB")])
    repo.submitted_plays = lambda since, until: [_sent("play_off", "EEE")]
    ex = _executor(broker, repo)
    ex.STAND_DOWN_S, ex.STAND_DOWN_POLL_S = 1.0, 0.01
    ex._entries_due = False
    ex.sync_open_orders()                                                      # both positions' stops rest
    ex._entries_due = True                                                     # an entry filled while the app was off
    filled = [Fill(order_id="11", symbol="EEE", side=Side.LONG, quantity=5, price=30.0, tag="play_off")]
    broker.get_fills = lambda symbol=None: time.sleep(0.05) or [f for f in filled if symbol in (None, f.symbol)]
    opened = repo.open_trade
    repo.open_trade = lambda *a, **k: time.sleep(0.05) or opened(*a, **k)

    def slow(fn):                                                              # every broker call takes a moment
        return lambda *a, **k: time.sleep(0.005) or fn(*a, **k)

    for name in ("place_order", "get_order", "cancel_order", "list_orders", "get_account", "modify_stop"):
        setattr(broker, name, slow(getattr(broker, name)))
    entry = Play(symbol="DDD", side=Side.LONG, strategy="vwap_reclaim", kind=StrategyKind.TECHNICAL,
                 timeframe=Timeframe.SWING, entry=50.0, stop=48.0, targets=[56.0])
    entry.suggested_qty = 10
    jobs = [lambda: [ex.sync_open_orders() for _ in range(5)],                 # the sync loop...
            lambda: [ex.sync_open_orders() for _ in range(5)],                 # ...a second one beside it...
            lambda: [ex.sync_open_orders(wait=False) for _ in range(5)],       # ...and the Refresh button
            lambda: ex.close_trade("t1", reason="manual"),                     # a click, and a quit, on one position
            lambda: ex.close_trade("t1", reason="quit"),
            lambda: ex.close_trade("t2", reason="quit"),
            lambda: ex.close_untracked("CCC", "LONG", 5),
            lambda: ex.execute_play(entry, Account(account_id="DU"), plan=PLAN),   # Autopilot
            ex.adopt_working_orders,
            lambda: ex.cancel_exits(reasons=("none",)),
            lambda: ex.cancel_entries_for("play_none")]
    together = threading.Barrier(len(jobs))
    threads = [threading.Thread(target=lambda job=job: (together.wait(5), job()), daemon=True) for job in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not any(t.is_alive() for t in threads)                              # every one of them finished
    assert sorted(o.client_tag for o in broker.exits() if o.client_tag.startswith("exit:")) == ["exit:t1", "exit:t2"]
    [booked] = [t for t in repo.open_trades() if t["symbol"] == "EEE"]          # booked once, with one stop
    assert [s.quantity for s in broker.stops() if s.client_tag == f"stop:{booked['id']}"] == [5]
