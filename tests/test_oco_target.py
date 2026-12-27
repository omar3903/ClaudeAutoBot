"""The target order resting at the broker in one one-cancels-all group with the stop (execution/protective_stops.py)."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from test_native_stop import _StopBroker
from test_order_follow_up import CFG, _AuditedRepo, _executor, _Repo, _trade
from autotradebot.brokers.base import BrokerError, OrderOutcomeUnknown
from autotradebot.core.enums import OrderType, Side, TimeInForce
from autotradebot.core.models import Fill, OrderResult
from autotradebot.execution.exit_manager import ExitManager, scale_out_plan

EXITS = SimpleNamespace(scale_out_pct=50.0, scale_out_lock_r=0.0, breakeven_buffer_bps=5.0)


class _OcaBroker(_StopBroker):
    """Rests stops and targets, and treats a fill the way IBKR's reducing one-cancels-all group does:
    the other orders of the group shrink by the shares filled, and one shrunk to nothing is cancelled."""

    def __init__(self, *a, refuse_groups=False, **kw):
        super().__init__(*a, **kw)
        self.groups, self.refuse_groups = {}, refuse_groups

    def place_order(self, req):
        if req.oca_group and self.refuse_groups:
            raise BrokerError("OCA groups are not allowed on this account")
        res = super().place_order(req)
        res.limit_price = req.limit_price
        if req.client_tag.startswith(("stop:", "tgt:")):
            self.live[res.order_id] = res
            if req.oca_group:
                self.groups[res.order_id] = (req.oca_group, req.oca_type)
        return res

    def fill(self, order_id, qty, price, working=False):
        """The order has filled ``qty`` shares in all - with ``working`` only part of it, and it works on."""
        o = self.live[order_id]
        new = qty - float(o.filled_qty or 0.0)
        o.filled_qty, o.avg_fill_price = qty, price
        if not working:
            o.status = "FILLED"
        group = self.groups.get(order_id, ("", 0))[0]
        for other_id, (g, _) in self.groups.items():
            other = self.live[other_id]
            if g and g == group and other_id != order_id and other.status not in ("FILLED", "CANCELED"):
                other.submitted_qty -= new
                if other.submitted_qty <= 0:
                    other.status = "CANCELED"

    def targets(self):
        return [r for r in self.orders if r.client_tag.startswith("tgt:")]

    def exits(self):
        return [r for r in self.orders if r.client_tag.startswith("exit:")]


def _setup(trade=None, held=10, **kw):
    trade = trade or _trade(target_price=104.0, target2_price=110.0, initial_quantity=10)
    broker = _OcaBroker({"AAA": held}, **kw)
    repo, heard = _Repo([trade]), []
    ex = _executor(broker, repo, bus=SimpleNamespace(publish=lambda topic, **p: heard.append(topic)))
    ex.exit_cfg = EXITS
    ex.STAND_DOWN_S = ex.STAND_DOWN_POLL_S = ex.STOP_MOVE_S = ex.SHORTFALL_S = 0.0
    return broker, repo, ex, heard


def test_the_stop_and_the_first_targets_part_rest_together_in_one_reducing_group():
    broker, _, ex, heard = _setup()
    ex.sync_open_orders()
    (stop,), (target,) = broker.stops(), broker.targets()
    assert (stop.quantity, stop.stop_price) == (10, 98.0)
    assert (target.side, target.quantity, target.order_type, target.limit_price) == (Side.SHORT, 5, OrderType.LIMIT, 104.0)
    assert target.tif is TimeInForce.GTC and not target.is_entry and target.client_tag == "tgt:t1"
    assert stop.oca_group == target.oca_group != "" and stop.oca_type == target.oca_type == 3
    assert ex.target_resting("t1") and heard == ["stop.placed", "target.placed"]
    assert ex.resting_targets() == [{"trade_id": "t1", "symbol": "AAA", "order_id": "2", "qty": 5.0, "limit_price": 104.0}]
    ex.sync_open_orders()
    assert len(broker.orders) == 2                                             # once is enough


def test_a_target_the_broker_didnt_answer_in_time_is_taken_over_when_found_never_placed_twice():
    broker, _, ex, _ = _setup()
    place = broker.place_order

    def unanswered_target(req):                                                # the target reaches the broker all the same
        res = place(req)
        if req.client_tag.startswith("tgt:"):
            raise OrderOutcomeUnknown("IBKR didn't answer the order within 10 s", order_ref=req.client_tag)
        return res

    broker.place_order = unanswered_target
    ex.sync_open_orders()
    assert len(broker.stops()) == len(broker.targets()) == 1 and not ex.target_resting("t1")
    broker.place_order = place
    ex._target_retry.clear()
    ex.sync_open_orders()
    assert ex.target_resting("t1") and ex.resting_targets()[0]["order_id"] == "2"
    ex.sync_open_orders()
    assert len(broker.orders) == 2 and broker.cancelled == [] and "t1" not in ex._plain   # nothing stood down or doubled


def _unanswered_target(listed=True, **kw):
    """The pair has just been placed, and the target (order 2) got no answer in time, though the broker has it. Its list
    shows the order - or, not ``listed``, doesn't yet: ``broker.hidden`` holds the ids it leaves out."""
    broker, repo, ex, heard = _setup(**kw)
    place, listing, broker.hidden = broker.place_order, broker.list_orders, set()

    def unanswered(req):
        res = place(req)
        if not req.client_tag.startswith("tgt:"):
            return res
        broker.place_order = place
        broker.hidden = set() if listed else {res.order_id}
        raise OrderOutcomeUnknown("IBKR didn't answer the order within 10 s", order_ref=req.client_tag)

    broker.place_order = unanswered
    broker.list_orders = lambda status=None: [o for o in listing(status) if o.order_id not in broker.hidden]
    broker.get_fills = lambda symbol=None, timeout=15.0: []
    ex.sync_open_orders()
    assert not ex.target_resting("t1") and [o.quantity for o in broker.targets()] == [5]
    return broker, repo, ex, heard


@pytest.mark.parametrize("reason", ["manual", "quit", "target", "stop"])
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_an_exit_stands_down_a_target_that_got_no_answer_but_rests_at_the_broker(side, reason):
    sign = 1 if side == "LONG" else -1
    trade = _trade(side=side, stop_price=100 - 2 * sign, initial_stop_price=100 - 2 * sign, initial_quantity=10,
                   target_price=100 + 4 * sign, target2_price=100 + 10 * sign)
    broker, _, ex, _ = _unanswered_target(trade=trade, held=10 * sign)
    out = ex.close_trade("t1", reason=reason)
    assert out["ok"], out["reason"]
    assert sorted(broker.cancelled) == ["1", "2"] and _resting(broker) == []   # both, before the exit went
    assert [o.quantity for o in broker.exits()] == [10]


@pytest.mark.parametrize("list_reads", [True, False])
def test_an_exit_waits_for_an_unanswered_target_the_broker_doesnt_show_yet_but_not_one_at_the_stop(list_reads):
    broker, repo, ex, _ = _unanswered_target(listed=False)
    listing = broker.list_orders
    if not list_reads:
        broker.list_orders = _unreadable
    out = ex.close_trade("t1", reason="eod-flatten")
    assert out["wait"] and "target" in out["reason"] and broker.exits() == [] and broker.cancelled == []
    assert ex.close_trade("t1", reason="target-1", qty=5)["wait"] and broker.exits() == []
    assert ex.close_trade("t1", reason="stop")["ok"]                           # a missed stop is worse
    assert [o.quantity for o in broker.exits()] == [10] and broker.cancelled == ["1"]

    broker.list_orders, broker.hidden = listing, set()                         # it shows now, the exit still working
    ex.sync_open_orders()
    assert broker.cancelled == ["1", "2"] and _resting(broker) == []           # so it goes, and isn't left to fill


def test_an_unanswered_target_that_shows_after_the_exit_closed_the_record_is_cancelled_on_the_next_pass():
    broker, repo, ex, _ = _unanswered_target(listed=False)
    ex.sync_open_orders()                                                      # (the minute's sweep has just been)
    assert ex.close_trade("t1", reason="stop")["ok"]
    broker.reports["3"] = OrderResult(order_id="3", status="FILLED", symbol="AAA", submitted_qty=10, filled_qty=10,
                                      avg_fill_price=97.9)
    broker.positions["AAA"] = 0
    ex.sync_open_orders()
    assert repo.get_trade("t1")["status"] == "CLOSED" and broker.cancelled == ["1"]
    broker.hidden, cancel, broker.cancel_order = set(), broker.cancel_order, _unreadable
    ex.sync_open_orders()                                                      # it shows, and the cancel is lost
    broker.cancel_order = cancel
    ex.sync_open_orders()
    assert broker.cancelled == ["1", "2"] and _resting(broker) == []
    ex.sync_open_orders()
    assert len(broker.cancelled) == 2 and not ex._targets_unknown              # gone: nothing more to look for


def test_no_second_pair_is_placed_while_an_unanswered_target_may_still_show_and_the_stop_is_kept_up():
    broker, repo, ex, _ = _unanswered_target(listed=False)
    ex._target_retry.clear()
    repo.update_trade_risk("t1", stop_price=99.0)
    for _ in range(3):
        ex.sync_open_orders()
    assert len(broker.orders) == 2 and broker.cancelled == []
    assert [(s["order_id"], s["stop_price"]) for s in ex.protective_stops()] == [("1", 99.0)]
    broker.hidden = set()
    ex.sync_open_orders()
    assert [t["order_id"] for t in ex.resting_targets()] == ["2"] and len(broker.orders) == 2
    assert ex.close_trade("t1", reason="manual")["ok"] and _resting(broker) == []


def test_an_unanswered_target_never_shown_is_taken_as_not_sent_and_the_pair_is_placed_afresh():
    broker, _, ex, _ = _unanswered_target(listed=False)
    del broker.live["2"]                                                       # it never reached the broker
    ex.UNKNOWN_GIVE_UP_S = 0.0
    ex._target_retry.clear()
    ex.sync_open_orders()
    assert broker.cancelled == ["1"] and _resting(broker) == [("stop:t1", 10.0), ("tgt:t1", 5.0)]
    assert ex.close_trade("t1", reason="manual")["ok"] and [o.quantity for o in broker.exits()] == [10]


def test_an_unanswered_target_filling_before_the_broker_lists_it_is_booked_once_when_it_is_done():
    broker, repo, ex, _ = _unanswered_target(listed=False)
    fills = [_sold(2, order_id="2")]
    broker.get_fills = lambda symbol=None, timeout=15.0: list(fills)
    broker.fill("2", 2, 104.0, working=True)                                   # part of it: it may work on
    broker.positions["AAA"] = 8
    ex.sync_open_orders()
    assert repo.paid == [] and [s["qty"] for s in ex.protective_stops()] == [8]
    fills.append(_sold(3, order_id="2"))
    broker.fill("2", 5, 104.0)                                                 # all of it, still never listed
    broker.positions["AAA"] = 5
    assert ex.close_trade("t1", reason="manual")["ok"]                         # nothing left to wait for
    assert repo.paid == [("t1", "EXIT", "2", 1.0)] and [o.quantity for o in broker.exits()] == [5]


@pytest.mark.parametrize("reason", ["manual", "quit", "stop"])
def test_no_exit_goes_beside_a_stop_that_got_no_answer_until_the_brokers_orders_can_be_read(reason):
    broker, _, ex, _ = _setup()
    place, listing = broker.place_order, broker.list_orders

    def unanswered_stop(req):                                                  # it reaches the broker all the same
        place(req)
        broker.place_order, broker.list_orders = place, _unreadable
        raise OrderOutcomeUnknown("IBKR didn't answer the order within 10 s", order_ref=req.client_tag)

    broker.place_order = unanswered_stop
    ex.sync_open_orders()
    assert len(broker.stops()) == 1 and ex.protective_stops() == []
    out = ex.close_trade("t1", reason=reason)
    assert out["wait"] and broker.exits() == []                                # both could sell the shares
    broker.list_orders = listing
    assert ex.close_trade("t1", reason=reason)["ok"]
    assert "1" in broker.cancelled and _resting(broker) == [] and [o.quantity for o in broker.exits()] == [10]


def test_a_position_that_exits_whole_gets_a_target_for_all_of_it():
    broker, _, ex, _ = _setup(_trade(target_price=104.0))                      # no second target: no scale-out
    ex.sync_open_orders()
    assert broker.targets()[0].quantity == 10


def test_without_the_engines_exit_settings_or_with_targets_off_only_the_stop_rests():
    broker, _, ex, _ = _setup()
    ex.exit_cfg = None
    ex.sync_open_orders()
    assert len(broker.stops()) == 1 and broker.targets() == [] and broker.stops()[0].oca_group == ""


def test_the_target_taking_half_off_is_booked_and_the_rest_gets_a_pair_of_its_own():
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()
    broker.fill("2", 5, 104.02)                                                # the broker shrinks the stop to 5 itself
    ex.sync_open_orders()
    t = repo.get_trade("t1")
    assert t["status"] == "OPEN" and t["quantity"] == 5 and t["target_price"] == 110.0
    assert abs(t["stop_price"] - 100.05) < 1e-9                                # break-even plus the buffer
    assert "stop.lost" not in heard
    # the old stop is stood down and a fresh pair rests for the five shares left: break-even stop, second target
    assert "1" in broker.cancelled
    stop, target = broker.stops()[-1], broker.targets()[-1]
    assert (stop.quantity, stop.stop_price, target.quantity, target.limit_price) == (5, 100.05, 5, 110.0)
    assert stop.oca_group == target.oca_group and stop.oca_group != broker.stops()[0].oca_group
    assert broker.exits() == []                                                # the app never sent an exit of its own

    broker.fill("4", 5, 110.0)                                                 # the second target: the position is out
    ex.sync_open_orders()
    closed = repo.get_trade("t1")
    assert closed["status"] == "CLOSED" and closed["exit_reason"] == "target" and closed["exit_price"] == 110.0
    assert ex.protective_stops() == [] and ex.resting_targets() == [] and "stop.lost" not in heard
    assert broker.exits() == []


def test_the_stop_filling_first_closes_the_trade_and_the_target_goes_quietly():
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()
    broker.fill("1", 10, 97.9)                                                 # the group cancels the target
    ex.sync_open_orders()
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_reason"], closed["exit_price"]) == ("CLOSED", "stop", 97.9)
    assert ex.resting_targets() == [] and ex.protective_stops() == [] and broker.exits() == []
    assert "stop.lost" not in heard and "stop.failed" not in heard


def test_the_apps_own_exit_stands_both_orders_down_first():
    broker, _, ex, _ = _setup()
    ex.sync_open_orders()
    out = ex.close_trade("t1", reason="eod-flatten")
    assert out["ok"] and sorted(broker.cancelled) == ["1", "2"] and not ex.target_resting("t1")
    (exit_order,) = broker.exits()
    assert exit_order.quantity == 10
    broker.slow_cancel = True


def test_an_exit_after_the_target_took_its_part_covers_only_what_is_left():
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    broker.fill("2", 5, 104.0)                                                 # filled a moment before the app's exit
    out = ex.close_trade("t1", reason="manual")
    assert out["ok"] and repo.get_trade("t1")["quantity"] == 5                 # the target's part was booked first
    assert broker.exits()[0].quantity == 5 and ex.protective_stops() == []


def test_moving_the_stop_while_the_target_fills_in_part_keeps_the_size_the_group_cut_it_to():
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    broker.fill("2", 3, 104.0, working=True)                                   # three of the target's five...
    assert broker.live["1"].submitted_qty == 7                                 # ...and the group cuts the stop to seven
    repo.update_trade_risk("t1", stop_price=100.35)                           # the record's stop moves meanwhile
    ex.sync_open_orders()
    assert broker.modified == [("1", 100.35, None)]                           # the price alone
    assert broker.live["1"].submitted_qty == 7 and ex.protective_stops()[0]["qty"] == 7.0   # seven, not ten
    assert repo.get_trade("t1")["quantity"] == 10                              # booked when the target finishes
    ex.sync_open_orders()
    assert len(broker.modified) == 1 and broker.exits() == []                  # nothing resent
    broker.fill("2", 5, 104.0)                                                 # the target's last two
    ex.sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 5 and "1" in broker.cancelled
    stop, target = broker.stops()[-1], broker.targets()[-1]
    assert (stop.quantity, stop.stop_price, target.quantity, target.limit_price) == (5, 100.05, 5, 110.0)


@pytest.mark.parametrize("left_by_an_earlier_run", [False, True])
def test_a_part_the_app_would_take_off_beside_a_resting_target_is_left_to_the_target(left_by_an_earlier_run):
    broker, repo, ex, _ = _setup()
    if left_by_an_earlier_run:
        # the minute after a start: the earlier run's pair rests, not taken over yet - the exit manager, seeing no
        # target resting, takes the first target's part itself
        broker.live.update({o.order_id: o for o in (
            OrderResult(order_id="70", status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.SHORT,
                        tag="stop:t1", order_type="STOP", stop_price=98.0),
            OrderResult(order_id="71", status="SUBMITTED", symbol="AAA", submitted_qty=5, side=Side.SHORT,
                        tag="tgt:t1", order_type="LIMIT", limit_price=104.0))})
        broker.connected_since = time.monotonic()
        assert not ex.target_resting("t1")
    else:
        ex.sync_open_orders()
        broker.fill("2", 3, 104.0, working=True)                               # this run's, three of its five filled
        broker.positions["AAA"] = 7
    cancelled = list(broker.cancelled)
    out = ex.close_trade("t1", reason="target-1", qty=5, after_fill={"stop_price": 100.05, "target_price": 110.0})
    assert not out["ok"] and out["wait"] and "left to the target" in out["reason"]
    assert broker.exits() == [] and broker.modified == [] and broker.cancelled == cancelled
    assert ex.target_resting("t1") and repo.get_trade("t1")["quantity"] == 10  # the exit manager leaves it be now


def test_while_a_target_rests_at_the_broker_the_exit_manager_leaves_the_target_to_it():
    sent = []
    repo = _Repo([_trade(target_price=104.0, target2_price=110.0, initial_quantity=10)])
    executor = SimpleNamespace(pending_exit_trade_ids=lambda: set(), target_resting=lambda tid: True,
                               close_trade=lambda tid, **kw: sent.append((tid, kw)) or {"ok": True, "trade": {}})
    manager = ExitManager(repo, executor, quote_fn=lambda s: SimpleNamespace(last=104.5, mid=104.5), cfg=CFG,
                          bus=SimpleNamespace(publish=lambda *a, **k: None), venue="ibkr-paper")
    manager.run_once()
    assert sent == []                                                          # at the target, and nothing sent
    executor.target_resting = lambda tid: False                                # no resting target: the app's job again
    manager.run_once()
    assert [tid for tid, _ in sent] == ["t1"]


def test_a_broker_that_refuses_the_pair_gets_a_stop_alone():
    broker, _, ex, heard = _setup(refuse_groups=True)
    ex.sync_open_orders()
    assert broker.orders == [] and heard == ["stop.failed"]
    ex._stop_retry.clear()
    ex.sync_open_orders()
    assert len(broker.stops()) == 1 and broker.targets() == [] and broker.stops()[0].oca_group == ""
    ex.sync_open_orders()
    assert len(broker.orders) == 1 and not ex.target_resting("t1")             # and it isn't tried again for this trade


def test_a_pair_the_broker_rejects_a_moment_after_taking_it_is_replaced_by_a_stop_alone():
    broker, _, ex, _ = _setup()
    ex.sync_open_orders()
    broker.live["1"].status, broker.live["1"].message = "REJECTED", "OCA group revision is not allowed"
    ex.sync_open_orders()
    assert "2" in broker.cancelled and ex.protective_stops() == []              # the target goes with it
    ex._stop_retry.clear()
    ex.sync_open_orders()
    assert broker.stops()[-1].oca_group == "" and len(broker.targets()) == 1


def test_orders_an_earlier_run_left_are_followed_and_a_stray_target_is_cancelled():
    left = [OrderResult(order_id="70", status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.SHORT,
                        tag="stop:t1", order_type="STOP", stop_price=98.0),
            OrderResult(order_id="71", status="SUBMITTED", symbol="AAA", submitted_qty=5, side=Side.SHORT,
                        tag="tgt:t1", order_type="LIMIT", limit_price=104.0),
            OrderResult(order_id="90", status="SUBMITTED", symbol="ZZZ", submitted_qty=4, side=Side.SHORT,
                        tag="tgt:gone", order_type="LIMIT", limit_price=9.0)]
    broker, _, ex, _ = _setup(working=left)
    ex.sync_open_orders()
    assert broker.orders == [] and ex.protective_stops()[0]["order_id"] == "70"
    assert ex.resting_targets()[0]["order_id"] == "71" and broker.cancelled == ["90"]
    described = {o["order_id"]: (o["purpose"], o["trade_id"]) for o in ex.active_orders()}
    assert described["71"] == ("target", "t1")
    assert ex.cancel_working_orders()["stops_kept"] == 2 and broker.cancelled == ["90"]   # neither is touched


@pytest.mark.parametrize("with_stop", [True, False])
def test_an_exit_right_after_a_start_stands_down_the_target_an_earlier_run_left_with_or_without_its_stop(with_stop):
    broker, _, ex, _ = _setup()
    left = [OrderResult(order_id="71", status="SUBMITTED", symbol="AAA", submitted_qty=5, side=Side.SHORT,
                        tag="tgt:t1", order_type="LIMIT", limit_price=104.0)]
    if with_stop:
        left.append(OrderResult(order_id="70", status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.SHORT,
                                tag="stop:t1", order_type="STOP", stop_price=98.0))
    broker.live.update({o.order_id: o for o in left})                          # still working from an earlier run
    broker.connected_since = time.monotonic()                                  # just connected: none taken over yet
    out = ex.close_trade("t1", reason="manual")
    assert out["ok"] and sorted(broker.cancelled) == sorted(o.order_id for o in left)
    assert [o.quantity for o in broker.exits()] == [10] and not ex.target_resting("t1")


def test_a_target_that_filled_in_part_while_the_app_was_off_is_booked_as_the_first_target():
    left = [OrderResult(order_id="70", status="SUBMITTED", symbol="AAA", submitted_qty=7, side=Side.SHORT,
                        tag="stop:t1", order_type="STOP", stop_price=98.0),              # the group shrank it by 3
            OrderResult(order_id="71", status="SUBMITTED", symbol="AAA", submitted_qty=5, side=Side.SHORT,
                        tag="tgt:t1", order_type="LIMIT", limit_price=104.0)]
    broker, repo, ex, _ = _setup(working=left)
    broker.positions["AAA"] = 7
    broker.get_fills = lambda symbol=None: [Fill(order_id="71", symbol="AAA", side=Side.SHORT, quantity=3,
                                                 price=104.05, tag="tgt:t1")]
    got = []
    ex.bus = SimpleNamespace(publish=lambda topic, **p: got.append((topic, p)))
    ex.sync_open_orders()
    [reduced] = [p for topic, p in got if topic == "trade.reduced"]
    assert (reduced["qty"], reduced["price"], reduced["reason"]) == (3, 104.05, "target-1")
    t = repo.get_trade("t1")
    assert (t["quantity"], t["stop_price"], t["target_price"]) == (7, 100.05, 110.0)   # what the rest now has to do
    assert sorted(broker.cancelled) == ["70", "71"] and ex.protective_stops() == []
    ex._stop_retry.clear()
    ex.sync_open_orders()
    (stop,), (target,) = broker.stops(), broker.targets()
    assert (stop.quantity, stop.stop_price, target.quantity, target.limit_price) == (7, 100.05, 7, 110.0)
    ex.sync_open_orders()
    assert [topic for topic, _ in got].count("trade.reduced") == 1 and len(broker.orders) == 2


def test_the_part_a_target_covers_is_the_part_the_exit_manager_would_take():
    t = _trade(target_price=104.0, target2_price=110.0, initial_quantity=10)
    part, after = scale_out_plan(t, EXITS)
    assert part == 5 and after == {"stop_price": 100.05, "target_price": 110.0}
    assert scale_out_plan({**t, "quantity": 5}, EXITS) is None                 # already taken
    assert scale_out_plan({**t, "managed_exit": False}, EXITS) is None and scale_out_plan(t, None) is None


def test_a_plain_stop_from_before_the_update_is_replaced_by_the_pair():
    plain = [OrderResult(order_id="70", status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.SHORT,
                         tag="stop:t1", order_type="STOP", stop_price=98.0)]
    broker, _, ex, _ = _setup()
    broker.live["70"] = plain[0]                                               # resting at the broker since the last run
    ex.sync_open_orders()                                                       # found and followed...
    ex.sync_open_orders()                                                       # ...then stood down for the pair
    assert "70" in broker.cancelled
    (stop,), (target,) = broker.stops(), broker.targets()
    assert (stop.quantity, stop.stop_price, target.quantity, target.limit_price) == (10, 98.0, 5, 104.0)
    assert stop.oca_group == target.oca_group != "" and ex.protective_stops()[0]["order_id"] != "70"
    ex.sync_open_orders()
    assert len(broker.orders) == 2                                             # settled: nothing more is sent


def _slow_to_cancel(broker, *order_ids):
    """The broker's word on the cancels asked for comes only now."""
    for oid in order_ids:
        broker.live[oid].status, broker.live[oid].raw = "CANCELED", {"cancel_confirmed": True}


def test_a_stop_the_app_cancels_itself_is_not_lost_when_the_brokers_word_on_it_comes_late():
    """The rest of the position waited half a minute for its next stop, under a red "the stop is gone"."""
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()
    broker.slow_cancel = True
    broker.fill("2", 5, 104.02)                                                # the first target: a pair for the rest is due
    ex.sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 5 and "1" in broker.cancelled and len(broker.stops()) == 1
    _slow_to_cancel(broker, "1")
    broker.slow_cancel = False
    ex.sync_open_orders()                                                      # confirmed: placed on this very pass
    assert (broker.stops()[-1].quantity, broker.targets()[-1].quantity) == (5, 5) and len(broker.stops()) == 2
    assert "stop.lost" not in heard and "stop.failed" not in heard and "t1" not in ex._plain
    broker.live[ex.protective_stops()[0]["order_id"]].status = "CANCELED"      # one that does go: still told
    ex._stops["t1"].moved_at -= ex.REFUSED_WITHIN_S
    ex.sync_open_orders()
    assert "stop.lost" in heard


def test_a_stop_cancelled_for_an_exit_isnt_placed_again_before_the_exit_is():
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    broker.slow_cancel = True
    broker.fill("2", 5, 104.02)
    ex.sync_open_orders()                                                      # stood down for a new pair, not confirmed
    assert ex.close_trade("t1", reason="manual")["wait"]                       # an exit meanwhile waits for the same cancel
    _slow_to_cancel(broker, "1")
    ex.sync_open_orders()
    assert len(broker.stops()) == 1                                            # no new stop in its way
    assert ex.close_trade("t1", reason="manual")["ok"] and broker.exits()[0].quantity == 5


def test_a_rebuild_leaves_the_pair_alone_while_an_exit_is_standing_it_down():
    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()
    repo.update_trade_risk("t1", target_price=106.0)                          # the pair has the wrong shape now
    assert ex._claim_resting("t1")                                             # a close on another thread holds it
    assert ex._rebuild(repo.get_trade("t1"), ex._orders_for_certain()) is False
    assert broker.cancelled == [] and len(broker.orders) == 2                  # nothing stood down, nothing placed
    ex._release_resting("t1")
    assert ex._rebuild(repo.get_trade("t1"), ex._orders_for_certain()) is True
    assert sorted(broker.cancelled) == ["1", "2"]


def test_a_pair_is_never_stood_down_to_be_placed_afresh_while_the_order_list_cant_be_read():
    from test_order_follow_up import _unanswered

    broker, repo, ex, _ = _setup()
    ex.sync_open_orders()                                                      # stop 1 and target 2 rest together
    broker.live["2"].status, broker.live["2"].raw = "CANCELED", {"cancel_confirmed": True}   # the target is gone
    ex.sync_open_orders()
    assert ex.resting_targets() == [] and ex.protective_stops()[0]["order_id"] == "1"
    ex._target_retry.clear()                                                   # a fresh pair is due...
    listed, broker.list_orders = broker.list_orders, _unanswered               # ...but the broker's orders can't be read
    ex.sync_open_orders()
    assert broker.cancelled == [] and ex.protective_stops()[0]["order_id"] == "1"   # the stop rests on
    broker.list_orders = listed
    ex.sync_open_orders()                                                      # read: stood down and placed afresh
    assert broker.cancelled == ["1"] and ex.protective_stops()[0]["order_id"] == "3"
    assert broker.stops()[-1].oca_group == broker.targets()[-1].oca_group != broker.stops()[0].oca_group


# ---------------------------------------------------------------- shares that left the account without the app
def _resting(broker):
    return sorted((o.tag, float(o.submitted_qty)) for o in broker.live.values()
                  if o.status not in ("CANCELED", "FILLED"))


def test_a_pair_for_more_shares_than_are_held_gives_way_to_a_stop_alone_and_comes_back_with_the_shares():
    broker, _, ex, heard = _setup()
    ex.sync_open_orders()
    assert _resting(broker) == [("stop:t1", 10.0), ("tgt:t1", 5.0)]
    broker.positions["AAA"] = 4                                                # six sold in the broker's own window
    ex.sync_open_orders()
    assert _resting(broker) == [("stop:t1", 10.0), ("tgt:t1", 5.0)]            # a fill may still be landing
    for _ in range(3):
        ex.sync_open_orders()
    assert _resting(broker) == [("stop:t1", 4.0)] and heard.count("stop.cut") == 1   # the target could oversell too
    assert not ex.target_resting("t1") and len(broker.orders) == 3             # the app works the target itself
    broker.positions["AAA"] = 10
    ex.sync_open_orders()
    assert _resting(broker) == [("stop:t1", 10.0)]
    ex.sync_open_orders()
    assert _resting(broker) == [("stop:t1", 10.0), ("tgt:t1", 5.0)]


def test_what_a_target_still_working_has_sold_is_no_shortfall():
    broker, repo, ex, heard = _setup()
    ex.sync_open_orders()
    broker.fill("2", 3, 104.0, working=True)
    broker.positions["AAA"] = 7                                                # the record hears once it is done
    for _ in range(4):
        ex.sync_open_orders()
    assert _resting(broker) == [("stop:t1", 7.0), ("tgt:t1", 5.0)] and broker.modified == [] and "stop.cut" not in heard
    broker.positions["AAA"] = 5                                                # and two more sold by hand
    for _ in range(3):
        ex.sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 7                               # the target's three are booked
    assert _resting(broker) == [("stop:t1", 5.0)]


def test_a_pair_that_could_not_be_placed_again_is_not_stood_down():
    broker, repo, ex, heard = _setup()
    repo.t["t2"] = _trade(id="t2", target_price=104.0, target2_price=110.0, initial_quantity=10,
                          entry_time="2026-09-03T09:50:00")
    broker.positions["AAA"] = 20
    ex.sync_open_orders()
    broker.positions["AAA"] = 15                                               # five sold outside, and on that pass...
    repo.update_trade_risk("t1", target_price=105.0, stop_price=98.5)          # ...t1's target and stop move
    ex.sync_open_orders()
    assert broker.cancelled == [] and {s["trade_id"] for s in ex.protective_stops()} == {"t1", "t2"}
    assert [s["stop_price"] for s in ex.protective_stops() if s["trade_id"] == "t1"] == [98.5]   # still kept up
    for _ in range(3):
        ex.sync_open_orders()
    assert _resting(broker) == [("stop:t1", 10.0), ("stop:t2", 5.0), ("tgt:t1", 5.0)]
    assert [t["limit_price"] for t in ex.resting_targets()] == [105.0]
    assert ex.unprotected() == []


# ------------------------------------------------------------ a target that filled, and is done, while the app was off
def _back_on(side="LONG", held=5, fills=None, repo_type=_Repo, **left):
    """The app starting again, IBKR connected a moment ago. While it was off the first target sold its five of the ten
    shares: it is done, so IBKR's working orders no longer show it, and its group cut the stop to the five that are
    left. Only the day's executions (``fills``: others, where a test wants them) say so. ``left``: the stop's order."""
    sign, out = (1, Side.SHORT) if side == "LONG" else (-1, Side.LONG)
    broker, _, _, _ = _setup()
    repo = repo_type([_trade(side=side, stop_price=100 - 2 * sign, initial_stop_price=100 - 2 * sign,
                             initial_quantity=10, target_price=100 + 4 * sign, target2_price=100 + 10 * sign)])
    broker.positions["AAA"] = held * sign
    stop = dict(order_id="70", status="SUBMITTED", symbol="AAA", submitted_qty=5, side=out, tag="stop:t1",
                order_type="STOP", stop_price=100 - 2 * sign)
    broker.live["70"] = OrderResult(**{**stop, **left})
    executions = fills if fills is not None else [_sold(5, side=out, price=100 + 4 * sign)]
    broker.get_fills = lambda symbol=None, timeout=15.0: [f for f in executions if symbol in (None, f.symbol)]
    broker.connected_since = time.monotonic()
    return broker, repo, _started(broker, repo), executions


def _started(broker, repo):
    """Another run of the app, over the same broker and records."""
    ex = _executor(broker, repo)
    ex.exit_cfg = EXITS
    ex.STAND_DOWN_S = ex.STAND_DOWN_POLL_S = ex.STOP_MOVE_S = ex.SHORTFALL_S = ex.UNSEEN_RETRY_S = 0.0
    return ex


def _sold(qty, order_id="71", side=Side.SHORT, price=104.0, tag="tgt:t1", **kw):
    return Fill(order_id=order_id, symbol="AAA", side=side, quantity=qty, price=price, tag=tag, commission=0.5, **kw)


def _reloaded(broker, ex):
    """The minute after the connect is over: IBKR's orders, executions and shares are all in."""
    broker.connected_since -= ex.RESYNC_GRACE_S + 1


def _unreadable(symbol=None, timeout=15.0):
    raise BrokerError("the executions didn't arrive")


def _exit_manager(repo, ex, price):
    """The exit manager with the scale-out on, every quote at ``price``."""
    return ExitManager(repo, ex, quote_fn=lambda s: SimpleNamespace(last=price, mid=price),
                       cfg=SimpleNamespace(**{**vars(CFG), **vars(EXITS)}),
                       bus=SimpleNamespace(publish=lambda *a, **k: None), venue="ibkr-paper")


@pytest.mark.parametrize("side, sign", [("LONG", 1), ("SHORT", -1)])
def test_a_first_target_that_filled_while_the_app_was_off_is_booked_and_never_sold_again(side, sign):
    broker, repo, ex, _ = _back_on(side)
    ex.sync_open_orders()
    _exit_manager(repo, ex, price=100 + 5 * sign).run_once()                   # still past the first target
    assert broker.exits() == [] and broker.modified == []                      # nothing sold again, the stop as it was
    t = repo.get_trade("t1")
    assert (t["status"], t["quantity"], t["target_price"]) == ("OPEN", 5, 100 + 10 * sign)
    assert t["stop_price"] == pytest.approx(100 + 0.05 * sign)                 # break-even plus the buffer
    assert repo.paid == [("t1", "EXIT", "71", 0.5)]

    _reloaded(broker, ex)
    for _ in range(4):
        ex.sync_open_orders()
        _exit_manager(repo, ex, price=100 + 5 * sign).run_once()
    assert broker.exits() == [] and len(repo.paid) == 1                        # the rest runs to the second target
    assert _resting(broker) == [("stop:t1", 5.0), ("tgt:t1", 5.0)]


def test_the_order_sync_books_it_once_the_brokers_lists_are_in_and_no_later_run_books_it_again():
    broker, repo, ex, _ = _back_on()
    ex.sync_open_orders()
    assert repo.paid == [] and ex.protective_stops() == []                     # an empty list now would mean nothing
    _reloaded(broker, ex)
    ex.sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 5 and repo.paid == [("t1", "EXIT", "71", 0.5)]
    assert ex.protective_stops()[0]["order_id"] == "70" and ex.protective_stops()[0]["qty"] == 5
    for _ in range(3):                                                         # the executions are listed all day
        ex = _started(broker, repo)
        ex.sync_open_orders()
        assert repo.get_trade("t1")["quantity"] == 5 and len(repo.paid) == 1


def test_a_stop_exit_in_the_first_minute_books_it_and_sells_the_rest_in_the_same_call():
    broker, repo, ex, _ = _back_on()
    _exit_manager(repo, ex, price=97.0).run_once()                             # under the 98 stop
    assert broker.cancelled == ["70"]                                          # the stop at the broker stood down first
    assert [o.quantity for o in broker.exits()] == [5] and repo.get_trade("t1")["quantity"] == 5


@pytest.mark.parametrize("reason", ["stop", "eod-flatten"])
def test_while_the_executions_cant_be_read_the_part_waits_and_a_whole_exit_goes_for_the_shares_held(reason):
    broker, repo, ex, fills = _back_on()
    broker.get_fills = _unreadable
    assert ex.close_trade("t1", reason="target-1", qty=5)["wait"]
    assert broker.exits() == [] and broker.cancelled == [] and repo.paid == []  # the stop rests on meanwhile
    assert ex.close_trade("t1", reason=reason)["ok"]                           # all that is left goes, whatever sold
    assert [o.quantity for o in broker.exits()] == [5]
    broker.live["1"] = OrderResult(order_id="1", status="FILLED", symbol="AAA", submitted_qty=5, filled_qty=5,
                                   avg_fill_price=97.0)
    broker.positions["AAA"] = 0
    fills.append(_sold(5, order_id="1", price=97.0, tag="exit:t1"))
    ex.sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 5                               # what it sold, and no more
    broker.get_fills = lambda symbol=None, timeout=15.0: fills
    _reloaded(broker, ex)
    ex.sync_open_orders()
    assert repo.get_trade("t1")["status"] == "CLOSED"
    assert [(f["broker_order_id"], f["quantity"], f["price"]) for f in repo.fills] == [("1", 5, 97.0), ("71", 5, 104.0)]


def test_with_two_records_in_the_stock_only_an_exit_at_the_stop_goes_before_it_is_known_whose_shares_went():
    broker, repo, ex, _ = _back_on(held=15)
    repo.t["t2"] = _trade(id="t2")                                             # five of twenty are gone: t1's, or t2's?
    broker.get_fills = _unreadable
    out = ex.close_trade("t1", reason="eod-flatten")
    assert out["wait"] and "waiting to be sure" in out["reason"] and broker.exits() == [] and broker.cancelled == []
    assert ex.close_trade("t1", reason="stop")["ok"]                           # a missed stop is worse
    _reloaded(broker, ex)
    assert ex.close_trade("t2", reason="eod-flatten")["ok"]                    # nor does the other wait past the minute
    assert [(o.client_tag, o.quantity) for o in broker.exits()] == [("exit:t1", 10), ("exit:t2", 5)]


def test_with_no_executions_to_read_the_first_targets_part_goes_only_when_every_share_on_record_is_there():
    broker, repo, ex, _ = _back_on()
    broker.get_fills = _unreadable
    _reloaded(broker, ex)
    ex.sync_open_orders()
    out = ex.close_trade("t1", reason="target-1", qty=5)
    assert out["wait"] and "fewer shares than are on record" in out["reason"] and broker.exits() == []
    broker.positions["AAA"] = 10                                               # all ten are held: nothing has sold
    assert ex.close_trade("t1", reason="target-1", qty=5)["ok"]
    assert [o.quantity for o in broker.exits()] == [5]


def test_only_the_shares_of_an_order_that_arent_booked_yet_are_booked():
    broker, repo, ex, _ = _back_on(held=5, fills=[_sold(2), _sold(3)])         # one order, in two executions
    repo.reduce_trade("t1", 2, 104.0, "target-1", broker_order_id="71")        # an earlier run booked the first
    _reloaded(broker, ex)
    ex.sync_open_orders()
    assert [(f["broker_order_id"], f["quantity"]) for f in repo.fills] == [("71", 2), ("71", 3)]
    assert repo.get_trade("t1")["quantity"] == 5 and repo.fills[-1]["commission"] == pytest.approx(0.5)


def test_a_target_that_filled_in_part_before_it_was_cancelled_is_booked_for_that_part():
    broker, repo, ex, _ = _back_on(held=7, fills=[_sold(3)], submitted_qty=7)
    assert ex.close_trade("t1", reason="target-1", qty=5)["wait"]              # its size was worked out from ten
    assert repo.get_trade("t1")["quantity"] == 7 and broker.exits() == []


def test_two_records_in_one_stock_each_get_what_their_own_orders_filled():
    broker, repo, ex, fills = _back_on(held=9)
    repo.t["t2"] = _trade(id="t2", quantity=8, initial_quantity=8, target_price=104.0, target2_price=110.0)
    fills.append(_sold(4, order_id="81", tag="tgt:t2"))
    broker.live["80"] = OrderResult(order_id="80", status="SUBMITTED", symbol="AAA", submitted_qty=4, side=Side.SHORT,
                                    tag="stop:t2", order_type="STOP", stop_price=98.0)
    _reloaded(broker, ex)
    ex.sync_open_orders()
    assert [(t["id"], t["quantity"]) for t in repo.open_trades()] == [("t1", 5), ("t2", 4)]
    assert sorted((s["trade_id"], s["order_id"], s["qty"]) for s in ex.protective_stops()) == [
        ("t1", "70", 5), ("t2", "80", 4)]


def test_an_exit_in_the_first_minute_doesnt_wait_for_shares_another_records_target_is_seen_to_have_sold():
    broker, repo, ex, fills = _back_on(held=10, fills=[])                      # t1: ten shares, five of them sold...
    repo.t["t1"]["quantity"] = 5                                               # ...and booked, before the app closed
    repo.t["t2"] = _trade(id="t2", target_price=104.0, target2_price=110.0, initial_quantity=10)
    broker.live["80"] = OrderResult(order_id="80", status="SUBMITTED", symbol="AAA", submitted_qty=5, side=Side.SHORT,
                                    tag="stop:t2", order_type="STOP", stop_price=98.0)
    fills.append(_sold(5, order_id="81", tag="tgt:t2"))                        # t2's sold five of its ten since
    assert ex.close_trade("t1", reason="manual")["ok"]
    assert [(o.client_tag, o.quantity) for o in broker.exits()] == [("exit:t1", 5)]
    assert [(t["id"], t["quantity"]) for t in repo.open_trades()] == [("t1", 5), ("t2", 5)]


def test_nothing_is_booked_from_an_order_that_may_still_work_before_the_brokers_list_shows_the_trades_orders():
    broker, repo, ex, fills = _back_on(held=8, fills=[_sold(2)], submitted_qty=8)
    target = OrderResult(order_id="71", status="SUBMITTED", symbol="AAA", submitted_qty=5, filled_qty=2,
                         side=Side.SHORT, avg_fill_price=104.0, tag="tgt:t1", order_type="LIMIT", limit_price=104.0)
    listed, broker.list_orders = broker.list_orders, lambda status=None: []    # the orders haven't loaded yet
    assert ex.close_trade("t1", reason="target-1", qty=5)["wait"] and repo.paid == []
    broker.live["71"], broker.list_orders = target, listed                     # now they have, two of its five sold
    assert ex.close_trade("t1", reason="stop")["ok"]
    assert sorted(broker.cancelled) == ["70", "71"] and [o.quantity for o in broker.exits()] == [8]
    assert [(f["broker_order_id"], f["quantity"]) for f in repo.fills] == [("71", 2)]   # once, as it was stood down


def test_a_partly_filled_target_booked_before_its_cancel_landed_isnt_booked_again_by_the_next_run():
    broker, repo, ex, _ = _back_on(held=8, fills=[_sold(2)], submitted_qty=8)
    broker.live["71"] = OrderResult(order_id="71", status="SUBMITTED", symbol="AAA", submitted_qty=5, filled_qty=2,
                                    side=Side.SHORT, avg_fill_price=104.0, tag="tgt:t1", order_type="LIMIT",
                                    limit_price=104.0)
    broker.cancel_order = lambda order_id: broker.cancelled.append(order_id)   # asked for, but it never arrives
    _reloaded(broker, ex)
    ex.sync_open_orders()
    assert [(f["broker_order_id"], f["quantity"]) for f in repo.fills] == [("71", 2)]
    broker.connected_since = time.monotonic()
    ex = _started(broker, repo)
    ex.close_trade("t1", reason="stop")                                        # in the first minute...
    broker.live["71"].status = "CANCELED"
    broker.live["70"].status = "CANCELED"
    _reloaded(broker, ex)
    for _ in range(3):
        ex.sync_open_orders()                                                  # ...and after it
    assert len(repo.fills) == 1 and repo.get_trade("t1")["quantity"] == 8


def test_an_exit_of_the_apps_that_filled_while_it_was_off_is_booked_with_the_reason_it_was_sent_for():
    broker, repo, ex, fills = _back_on(held=10, fills=[], repo_type=_AuditedRepo, submitted_qty=10)
    _reloaded(broker, ex)
    assert ex.close_trade("t1", reason="time-stop")["ok"]                      # and the app is closed at once
    broker.positions["AAA"] = 0
    fills.append(_sold(10, order_id="1", price=101.0, tag="exit:t1"))
    _started(broker, repo).sync_open_orders()
    closed = repo.get_trade("t1")
    assert (closed["status"], closed["exit_reason"], closed["exit_price"]) == ("CLOSED", "time-stop", 101.0)
    assert repo.paid == [("t1", "EXIT", "1", 0.5)]


def test_what_a_stop_sold_while_the_app_was_off_is_booked_before_an_entry_that_filled_meanwhile():
    from test_native_stop import _sent

    broker, repo, ex, _ = _back_on(held=10, status="FILLED", filled_qty=10, submitted_qty=10, fills=[
        _sold(10, order_id="70", price=97.9, tag="stop:t1"),
        Fill(order_id="75", symbol="AAA", side=Side.LONG, quantity=10, price=99.0, tag="play_off")])
    repo.submitted_plays = lambda since, until: [_sent("play_off", "AAA")]
    _reloaded(broker, ex)
    ex.sync_open_orders()
    assert (repo.get_trade("t1")["status"], repo.get_trade("t1")["exit_reason"]) == ("CLOSED", "stop")
    assert [(t["entry_price"], t["quantity"]) for t in repo.open_trades()] == [(99.0, 10)]   # its ten are the entry's


def _first_time(f, error):
    """``f``, but its first call raises."""
    calls = []

    def g(*a, **kw):
        calls.append(a)
        if len(calls) == 1:
            raise error
        return f(*a, **kw)

    return g


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
@pytest.mark.parametrize("why", ["executions unread", "booking refused", "exit unanswered"])
def test_an_entry_that_filled_while_the_app_was_off_is_booked_beside_a_record_whose_sale_isnt_booked_yet(why, side):
    from test_native_stop import _sent

    sign, out, into = (1, Side.SHORT, Side.LONG) if side == "LONG" else (-1, Side.LONG, Side.SHORT)
    entry = Fill(order_id="75", symbol="AAA", side=into, quantity=4, price=99.0, tag="play_off")
    broker, repo, ex, fills = _back_on(side, held=14, fills=[entry], submitted_qty=10)
    repo.submitted_plays = lambda since, until: [{**_sent("play_off", "AAA"), "side": side, "stop": 100 - 2 * sign}]
    opened = repo.open_trade
    repo.open_trade = lambda play, *a, **kw: (tid := opened(play, *a, **kw), repo.t[tid].update(
        side=side, stop_price=100 - 2 * sign, initial_stop_price=100 - 2 * sign, target_price=None))[0]
    if why == "exit unanswered":
        broker.place_order = _first_time(broker.place_order, OrderOutcomeUnknown("no answer in time"))
        assert ex.close_trade("t1", reason="stop")["sent_unknown"]             # in the first minute: it went, and fills
        fills.append(_sold(10, order_id="76", side=out, price=97.9, tag="exit:t1"))
    else:
        broker.live["70"].status, broker.live["70"].filled_qty = "FILLED", 10
        fills.append(_sold(10, order_id="70", side=out, price=97.9, tag="stop:t1"))
        if why == "executions unread":
            broker.get_fills = _first_time(broker.get_fills, BrokerError("no answer in time"))
        else:
            repo.close_trade = _first_time(repo.close_trade, RuntimeError("database is locked"))
    broker.positions["AAA"] = 4 * sign                                         # the entry's four are all that is left
    _reloaded(broker, ex)
    ex.sync_open_orders()
    assert [(t["entry_price"], t["quantity"]) for t in repo.open_trades() if t["id"] != "t1"] == [(99.0, 4)]
    for _ in range(3):
        ex.sync_open_orders()
    assert repo.get_trade("t1")["status"] == "CLOSED" and repo.paid[-1][2] in ("70", "76")
    [t] = repo.open_trades()                                                   # booked once, and protected
    assert t["quantity"] == 4 and _resting(broker) == [(f"stop:{t['id']}", 4.0)]


def test_an_entry_that_filled_while_the_app_was_off_gets_its_shares_beside_a_stop_that_has_filled_in_part():
    from test_native_stop import _sent

    fills = [_sold(3, order_id="70", price=97.9, tag="stop:t1"),               # seven to go, still working
             Fill(order_id="75", symbol="AAA", side=Side.LONG, quantity=4, price=99.0, tag="play_off")]
    broker, repo, ex, _ = _back_on(held=11, filled_qty=3, submitted_qty=10, fills=fills)
    broker.get_fills = lambda symbol=None: list(fills)                         # (a venue whose read takes no timeout)
    repo.submitted_plays = lambda since, until: [_sent("play_off", "AAA")]
    _reloaded(broker, ex)
    ex.sync_open_orders()
    assert repo.open_trades()[-1]["quantity"] == 4 and ("stop:t2", 4.0) in _resting(broker)


@pytest.mark.parametrize("sold", [True, False])
def test_an_entry_short_of_shares_waits_for_another_records_unanswered_exit_to_be_settled_and_no_longer(sold):
    from test_native_stop import _sent

    entry = Fill(order_id="75", symbol="AAA", side=Side.LONG, quantity=4, price=99.0, tag="play_off")
    broker, repo, ex, fills = _back_on(held=14, fills=[entry], submitted_qty=10)
    repo.submitted_plays = lambda since, until: [_sent("play_off", "AAA")]
    broker.place_order = _first_time(broker.place_order, OrderOutcomeUnknown("no answer in time"))
    assert ex.close_trade("t1", reason="stop")["sent_unknown"]
    broker.positions["AAA"] = 4 if sold else 12                                # sold, or two sold by hand meanwhile
    _reloaded(broker, ex)
    ex.sync_open_orders()                                                      # the executions don't show the exit
    assert [(t["id"], t["quantity"]) for t in repo.open_trades()] == [("t1", 10)] and ex._entries_due
    if sold:
        fills.append(_sold(10, order_id="76", price=97.9, tag="exit:t1"))
    else:
        ex.UNKNOWN_GIVE_UP_S = 0.0                                             # half a minute on: it never went out
        ex.sync_open_orders()
    ex._entries_retry_at = 0.0
    ex.sync_open_orders()
    assert [(t["id"], t["quantity"]) for t in repo.open_trades()] == ([("t2", 4)] if sold else [("t1", 10), ("t2", 2)])
    assert not ex._entries_due


def test_a_booking_the_database_refuses_holds_the_exit_back_until_it_is_saved():
    broker, repo, ex, _ = _back_on()
    saved, tries = repo.reduce_trade, []

    def reduce_trade(*a, **kw):
        tries.append(a)
        if len(tries) == 1:
            raise RuntimeError("database is locked")
        return saved(*a, **kw)

    repo.reduce_trade = reduce_trade
    em = _exit_manager(repo, ex, price=97.0)                                   # under the stop
    assert ex.close_trade("t1", reason="stop")["wait"] and broker.exits() == [] and broker.cancelled == []
    em.run_once()
    assert [o.quantity for o in broker.exits()] == [5] and len(repo.paid) == 1


def _two_records_one_short():
    """Two records of ten in one stock, and ten shares held: the second's stop rests at the broker for all ten, and
    the first's own shares are gone - which, the executions being out of reach, nothing says."""
    broker, repo, ex, _ = _back_on(held=10, status="CANCELED")
    repo.t["t2"] = _trade(id="t2", stop_price=95.0, initial_stop_price=95.0, target_price=None)
    broker.live["80"] = OrderResult(order_id="80", status="SUBMITTED", symbol="AAA", submitted_qty=10, side=Side.SHORT,
                                    tag="stop:t2", order_type="STOP", stop_price=95.0)
    broker.get_fills = _unreadable
    _reloaded(broker, ex)
    return broker, repo, ex


def test_an_exit_leaves_the_shares_that_another_records_resting_stop_covers():
    broker, repo, ex = _two_records_one_short()
    out = ex.close_trade("t1", reason="stop")
    assert out["wait"] and "another record" in out["reason"] and broker.exits() == []
    ex.sync_open_orders()                                                      # the other's stop followed by now
    assert ex.close_trade("t1", reason="stop")["wait"] and broker.exits() == []
    broker.positions["AAA"] = 14                                               # four of its own are there after all
    assert ex.close_trade("t1", reason="stop")["ok"]
    assert [(o.client_tag, o.quantity) for o in broker.exits()] == [("exit:t1", 4)]


def test_an_exit_leaves_the_shares_a_stop_rests_for_though_its_record_has_just_been_closed():
    broker, repo, ex = _two_records_one_short()
    ex.sync_open_orders()                                                      # t2's stop rests for the ten held...
    broker.get_fills = lambda symbol=None, timeout=15.0: [_sold(10, order_id="79", price=99.0, tag="exit:t2")]
    ex._look_again("t2")
    assert ex.close_trade("t1", reason="stop")["wait"]                         # ...t1's: an exit had sold the other's
    assert [t["id"] for t in repo.open_trades()] == ["t1"] and broker.exits() == []
    ex.sync_open_orders()                                                      # the stop with no record is cancelled
    assert "80" in broker.cancelled and ex.close_trade("t1", reason="stop")["ok"]
    assert [o.quantity for o in broker.exits()] == [10]


def test_what_another_records_stop_has_sold_already_takes_nothing_off_an_exit():
    broker, repo, ex = _two_records_one_short()
    broker.positions["AAA"] = 20
    ex.sync_open_orders()                                                      # both stops rest, ten each...
    broker.live["80"].filled_qty, broker.positions["AAA"] = 6, 14              # ...and the second's is filling
    assert ex.close_trade("t1", reason="stop")["ok"]
    assert [o.quantity for o in broker.exits()] == [10]


def test_a_stop_isnt_grown_for_shares_another_records_stop_is_just_selling():
    broker, _, ex = _two_records_one_short()
    ex.STOP_RETRY_S = ex.SHARES_RETRY_S = 0.0
    broker.positions["AAA"] = 15
    for _ in range(3):
        ex.sync_open_orders()
    assert _resting(broker) == [("stop:t1", 5.0), ("stop:t2", 10.0)]
    broker.live["80"].filled_qty = 6                                           # the account hears of it a moment later
    ex.sync_open_orders()
    assert _resting(broker) == [("stop:t1", 5.0), ("stop:t2", 10.0)] and broker.modified == []


def test_a_target_given_up_while_the_executions_couldnt_be_read_is_booked_once_they_can_be():
    broker, repo, ex, _ = _setup()
    ex.UNSEEN_RETRY_S = 0.0
    ex.sync_open_orders()                                                      # the stop is order 1, the target 2
    broker.fill("2", 5, 104.0)                                                 # it filled with the connection down:
    broker.positions["AAA"] = 5                                                # nothing here heard of it
    broker.reports["2"] = OrderResult(order_id="2", status="UNKNOWN", symbol="?", submitted_qty=0)
    broker.get_fills = _unreadable
    for _ in range(ex.LOST_AFTER_POLLS):
        ex.sync_open_orders()
    assert not ex.target_resting("t1")
    em = _exit_manager(repo, ex, price=105.0)                                  # still past the target
    em.run_once()
    assert broker.exits() == [] and repo.paid == []
    broker.get_fills = lambda symbol=None, timeout=15.0: [_sold(5, order_id="2")]
    ex.sync_open_orders()
    em.run_once()
    assert broker.exits() == [] and repo.get_trade("t1")["quantity"] == 5 and repo.paid == [("t1", "EXIT", "2", 0.5)]


@pytest.mark.parametrize("more, qty", [((), 5), ((_trade(id="t2"),), None)])
def test_an_exit_the_broker_no_longer_knows_is_looked_for_among_the_executions_before_another_goes(more, qty):
    # it filled with the connection down, and the finished order is not on the broker's list any more
    broker, repo = _OcaBroker({"AAA": 10 + 10 * len(more)}), _AuditedRepo([
        _trade(target_price=104.0, target2_price=110.0, initial_quantity=10), *more])
    broker.get_fills = lambda symbol=None, timeout=15.0: []
    ex = _started(broker, repo)
    ex.cfg = SimpleNamespace(**{**vars(ex.cfg), "native_target": False})       # the app takes the targets itself
    ex.sync_open_orders()
    sent = ex.close_trade("t1", reason="target-1" if qty else "manual", qty=qty)
    assert sent["ok"]
    (exit_,) = broker.exits()
    broker.positions["AAA"] -= exit_.quantity
    broker.reports[sent["order_id"]] = OrderResult(order_id=sent["order_id"], status="UNKNOWN", symbol="?",
                                                   submitted_qty=0)
    broker.get_fills = lambda symbol=None, timeout=15.0: [
        _sold(exit_.quantity, order_id=sent["order_id"], price=105.0, tag="exit:t1")]
    for _ in range(ex.LOST_AFTER_POLLS + 2):
        ex.sync_open_orders()
        _exit_manager(repo, ex, price=105.0 if qty else 103.0).run_once()      # still past the first target, or not
    assert len(broker.exits()) == 1
    assert [(f["trade_id"], f["broker_order_id"], f["quantity"], f["price"]) for f in repo.fills] \
        == [("t1", sent["order_id"], exit_.quantity, 105.0)]
    if qty:                                                                    # the rest runs on, to the second target
        assert (repo.get_trade("t1")["quantity"], repo.get_trade("t1")["target_price"]) == (5, 110.0)


def test_a_target_that_got_no_answer_as_it_was_placed_and_filled_is_booked_before_an_exit():
    broker, repo, ex, _ = _setup()
    placed, fills = broker.place_order, []

    def place_order(req):
        res = placed(req)
        if req.client_tag == "tgt:t1":
            broker.fill(res.order_id, 5, 104.0)                                # it reached the broker, and filled there
            broker.positions["AAA"] = 5
            fills.append(_sold(5, order_id=res.order_id))
            raise OrderOutcomeUnknown("no answer in time")
        return res

    broker.place_order = place_order
    broker.get_fills = lambda symbol=None, timeout=15.0: list(fills)
    ex.sync_open_orders()
    em = _exit_manager(repo, ex, price=105.0)
    em.run_once()
    assert broker.exits() == [] and repo.get_trade("t1")["quantity"] == 5


def test_what_a_stop_filled_before_the_cancel_that_dropped_it_landed_is_booked_before_an_exit():
    broker, repo, ex, _ = _setup(_trade(target_price=106.0))

    def refused(order_id, stop_price=None, quantity=None):
        raise BrokerError("not allowed")

    ex.sync_open_orders()
    broker.modify_stop = refused
    repo.update_trade_risk("t1", stop_price=99.0)
    ex.sync_open_orders()                                                      # its move refused, the stop is dropped
    assert broker.cancelled == ["1", "2"] or broker.cancelled == ["2", "1"]
    broker.positions["AAA"] = 6                                                # four had sold before the cancel landed
    broker.get_fills = lambda symbol=None, timeout=15.0: [_sold(4, order_id="1", price=98.0, tag="stop:t1")]
    assert ex.close_trade("t1", reason="manual")["ok"]
    assert [o.quantity for o in broker.exits()] == [6]
    assert repo.get_trade("t1")["quantity"] == 6 and repo.paid == [("t1", "EXIT", "1", 0.5)]


# ---------------------------------------------------------------- a target that filled on an earlier day
def _target_sold_on_an_earlier_day(side="LONG", more=()):
    """The app rested its pair, was closed, and the first target sold its five of ten: the group cut the stop to the
    other five. It starts again on a later day - IBKR no longer lists the execution."""
    sign = 1 if side == "LONG" else -1
    trade = _trade(side=side, stop_price=100 - 2 * sign, initial_stop_price=100 - 2 * sign, initial_quantity=10,
                   target_price=100 + 4 * sign, target2_price=100 + 10 * sign)
    broker, repo = _OcaBroker({"AAA": 10 * sign}), _AuditedRepo([trade, *more])
    broker.positions["AAA"] += sum(t["quantity"] for t in more) * sign
    broker.get_fills = lambda symbol=None, timeout=15.0: []
    _started(broker, repo).sync_open_orders()                                  # the stop is order 1, the target 2
    broker.fill("2", 5, 100 + 4 * sign)
    broker.positions["AAA"] -= 5 * sign
    return broker, repo


@pytest.mark.parametrize("side, sign", [("LONG", 1), ("SHORT", -1)])
def test_a_first_target_that_filled_on_an_earlier_day_is_booked_from_the_stop_it_cut(side, sign):
    broker, repo = _target_sold_on_an_earlier_day(side)
    for _ in range(3):                                                         # and no later run books it again
        ex = _started(broker, repo)
        ex.sync_open_orders()
        _exit_manager(repo, ex, price=100 + 5 * sign).run_once()               # still past the first target
        t = repo.get_trade("t1")
        assert (t["quantity"], t["target_price"], broker.exits()) == (5, 100 + 10 * sign, [])
        assert [(f["broker_order_id"], f["quantity"], f["price"]) for f in repo.fills] == [("2", 5, 100 + 4 * sign)]
    assert "sold by the target on an earlier day" in t["note_append"]          # the record says the price is its limit
    ex.sync_open_orders()
    assert _resting(broker) == [("stop:t1", 5.0), ("tgt:t1", 5.0)]


@pytest.mark.parametrize("side, sign", [("LONG", 1), ("SHORT", -1)])
def test_a_first_target_that_filled_with_the_gateway_down_over_a_change_of_day_is_booked_too(side, sign):
    trade = _trade(side=side, stop_price=100 - 2 * sign, initial_stop_price=100 - 2 * sign, initial_quantity=10,
                   target_price=100 + 4 * sign, target2_price=100 + 10 * sign)
    broker, repo = _OcaBroker({"AAA": 10 * sign}), _AuditedRepo([trade])
    broker.get_fills = lambda symbol=None, timeout=15.0: []                    # IBKR lists only today's
    ex = _started(broker, repo)
    ex.sync_open_orders()                                                      # the stop is order 1, the target 2
    broker.fill("2", 5, 100 + 4 * sign)
    broker.positions["AAA"] -= 5 * sign
    broker.reports["2"] = OrderResult(order_id="2", status="UNKNOWN", symbol="?", submitted_qty=0)
    for _ in range(ex.LOST_AFTER_POLLS + 1):
        ex.sync_open_orders()
    _exit_manager(repo, ex, price=100 + 5 * sign).run_once()                   # still past the first target
    assert broker.exits() == [] and repo.get_trade("t1")["quantity"] == 5
    assert [(f["broker_order_id"], f["quantity"], f["price"]) for f in repo.fills] == [("2", 5, 100 + 4 * sign)]


@pytest.mark.parametrize("side, sign", [("LONG", 1), ("SHORT", -1)])
def test_what_sells_the_rest_later_that_day_keeps_its_own_price_after_an_earlier_days_target_was_booked(side, sign):
    broker, repo = _target_sold_on_an_earlier_day(side)
    ex = _started(broker, repo)
    ex.sync_open_orders()                                                      # the earlier day's five booked, now
    ex.sync_open_orders()
    (target,) = [o for o in broker.live.values() if o.tag == "tgt:t1" and o.status == "SUBMITTED"]
    broker.fill(target.order_id, 5, 100 + 10 * sign)                           # the app is off as the second one fills
    broker.positions["AAA"] = 0
    sold = _sold(5, order_id=target.order_id, side=target.side, price=100 + 10 * sign)
    broker.get_fills = lambda symbol=None, timeout=15.0: [sold]
    _started(broker, repo).sync_open_orders()
    assert repo.get_trade("t1")["status"] == "CLOSED"
    assert [(f["quantity"], f["price"]) for f in repo.fills] == [(5, 100 + 4 * sign), (5, 100 + 10 * sign)]


def test_a_first_target_that_filled_on_an_earlier_day_is_put_down_to_its_own_of_two_records():
    broker, repo = _target_sold_on_an_earlier_day(more=[_trade(id="t2", quantity=8, initial_quantity=8)])
    _started(broker, repo).sync_open_orders()
    assert [(t["id"], t["quantity"]) for t in repo.open_trades()] == [("t1", 5), ("t2", 8)]


@pytest.mark.parametrize("side, sign", [("LONG", 1), ("SHORT", -1)])
@pytest.mark.parametrize("exits", [False, True])
def test_a_target_filling_before_the_second_look_after_a_start_is_booked_once(exits, side, sign):
    broker, repo = _OcaBroker({"AAA": 10 * sign}), _AuditedRepo([_trade(
        side=side, stop_price=100 - 2 * sign, initial_stop_price=100 - 2 * sign, initial_quantity=10,
        target_price=100 + 4 * sign, target2_price=100 + 10 * sign)])
    executions = []
    broker.get_fills = lambda symbol=None, timeout=15.0: list(executions)
    _started(broker, repo).sync_open_orders()                                  # the stop is order 1, the target 2
    ex = _started(broker, repo)
    ex.sync_open_orders()                                                      # the first look, and the pair followed
    assert ex.target_resting("t1") and "t1" not in ex._fills_looked
    broker.fill("2", 5, 100 + 4 * sign)                                        # today, before the second look
    broker.positions["AAA"] -= 5 * sign
    executions.append(_sold(5, order_id="2", side=Side.SHORT if sign > 0 else Side.LONG, price=100 + 4 * sign))
    if exits:
        assert ex.close_trade("t1", reason="manual")["ok"]
    else:
        ex.sync_open_orders()
    t = repo.get_trade("t1")
    assert (t["status"], t["quantity"], t.get("note_append")) == ("OPEN", 5, None)
    assert [(f["broker_order_id"], f["quantity"]) for f in repo.fills] == [("2", 5)]
    if exits:
        assert [o.quantity for o in broker.exits()] == [5] and _resting(broker) == []     # the other half goes
    else:
        ex.sync_open_orders()
        assert _resting(broker) == [("stop:t1", 5.0), ("tgt:t1", 5.0)]         # ...or runs on, with a pair of its own


def test_a_stop_the_app_cut_itself_is_no_sign_that_the_target_sold():
    broker, repo = _target_sold_on_an_earlier_day()
    ex = _started(broker, repo)
    ex.sync_open_orders()                                                      # five booked, a fresh pair for five
    broker.positions["AAA"] = 3                                                # two sold outside the app
    for _ in range(4):
        ex.sync_open_orders()
    assert _resting(broker) == [("stop:t1", 3.0)]                              # so the app rests a stop for three
    _started(broker, repo).sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 5 and len(repo.fills) == 1      # left to the share-count warning


def test_shares_sold_outside_the_app_are_not_put_down_to_a_target_whose_stop_is_whole():
    broker, repo = _target_sold_on_an_earlier_day()
    broker.live["1"].submitted_qty = 10                                        # the group took nothing off the stop
    _started(broker, repo).sync_open_orders()
    assert repo.get_trade("t1")["quantity"] == 10 and repo.fills == []
