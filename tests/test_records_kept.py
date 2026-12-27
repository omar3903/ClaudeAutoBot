"""A trade record is never lost: another IBKR account behind the same route settles nothing of the first one's, and a
position whose stop or target filled on a day the app was off is closed on an estimate, not deleted.

The real adapter runs on a synthetic Gateway whose login holds two paper accounts; only the first holds the position."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
from types import SimpleNamespace

import pandas as pd
import pytest

import fakes
import autotradebot.brokers.ibkr_adapter as adapter
from autotradebot import secrets_store
from autotradebot.brokers import get_broker
from autotradebot.brokers.base import BrokerError
from autotradebot.config import Secrets
from autotradebot.core.enums import Side
from autotradebot.core.models import Fill, OrderResult
from autotradebot.engine import TradingEngine
from autotradebot.persistence.db import session_scope
from autotradebot.persistence.models_orm import Trade
from autotradebot.util import clock
from test_engine import _open, _play
from test_ibkr_adapter import FakeIB, FakeSession

FIRST, SECOND = "DU1110001", "DU2220002"


class TwoAccounts(FakeIB):
    """A Gateway login with two paper accounts. The executions list is empty: what happened was on an earlier day."""

    logged_in = [FIRST, SECOND]
    holdings = {}                                   # account -> [(symbol, shares)]

    def managedAccounts(self):
        return list(type(self).logged_in)

    def accountValues(self, acct=""):
        return [SimpleNamespace(tag=t, currency=c, value=v, account=acct) for t, c, v in self.account_values]

    def portfolio(self, acct=""):
        return [SimpleNamespace(contract=SimpleNamespace(symbol=s), position=q, averageCost=100.0, marketPrice=100.0)
                for s, q in type(self).holdings.get(acct, [])]

    def trades(self):
        return []

    async def reqExecutionsAsync(self, wanted):
        return []


class Session(FakeSession):
    def __init__(self):
        self.ib = TwoAccounts()


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """An engine whose paper orders go to the first of the login's two accounts."""
    from autotradebot.persistence.db import DB

    async def at_once(*_a):
        return None

    monkeypatch.setattr(adapter, "port_is_open", lambda *a, **k: True)
    monkeypatch.setattr(adapter, "_sleep", at_once)
    monkeypatch.setattr(TwoAccounts, "logged_in", [FIRST, SECOND])
    monkeypatch.setattr(TwoAccounts, "holdings", {FIRST: [("AAA", 5.0)], SECOND: []})
    env = secrets_store.ENV_PATH.read_bytes() if secrets_store.ENV_PATH.exists() else None
    for key in ("IBKR_ACCOUNT_ID", "IBKR_HOST", "IBKR_PAPER_PORT", "IBKR_LIVE_PORT"):
        # a save writes them to the environment too: put back afterwards, unset again when they weren't there
        monkeypatch.setenv(key, os.environ.get(key, ""))
        monkeypatch.delenv(key)
    DB.init(url=f"sqlite:///{(tmp_path / 'engine.sqlite').as_posix()}")
    DB.create_all()
    (tmp_path / "runtime.json").write_text('{"paper_platform": "ibkr"}', encoding="utf-8")

    def factory(name, **kw):
        return adapter.IbkrBroker(session_factory=Session, **kw) if name == "ibkr" else get_broker(name, **kw)

    e = TradingEngine(data_dir=tmp_path / "data", runtime_path=tmp_path / "runtime.json", broker_factory=factory,
                      port_check=lambda host, p: True, listings=fakes.FakeListings(fakes.SYMBOLS),
                      fundamentals=fakes.NoFundamentals(), init_database=False)
    secrets = e.settings.secrets
    e.settings.secrets = Secrets()
    e._bind()
    assert e._broker.account_id == FIRST
    yield e
    e.stop()
    e.settings.secrets = secrets
    if env is None:
        secrets_store.ENV_PATH.unlink(missing_ok=True)
    else:
        secrets_store.ENV_PATH.write_bytes(env)
    DB.engine.dispose()
    DB.init(url=os.environ["DATABASE_URL"])


def _minutes_pass(engine, checks=3):
    """The snapshot loop's position checks over the next minutes, without the wait."""
    out = []
    for _ in range(checks):
        engine._broker_since -= 120
        engine._broker.connected_since -= 120
        engine._candles_unread = {tid: at - 120 for tid, at in engine._candles_unread.items()}
        engine._refresh_account()
        out += engine._reconcile_open_trades()
    return out


def _opened(engine, symbol="AAA", days_ago=2, account=True, **kw):
    """An open trade on the IBKR paper account, entered days ago - with ``account`` False, by a version of the app
    that kept no account with a trade."""
    tid = _open(engine, symbol, venue="ibkr-paper", **kw)
    with session_scope() as s:
        t = s.get(Trade, tid)
        t.entry_time = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(days=days_ago)
        if not account:
            t.account = None
    return tid


def _account_of(tid):
    with session_scope() as s:
        return s.get(Trade, tid).account


def _log_in(engine, monkeypatch, *accounts):
    """IB Gateway logged in to another paper login, then Reconnect clicked (a restart of the app binds the same)."""
    monkeypatch.setattr(TwoAccounts, "logged_in", list(accounts))
    assert engine.reconnect()["ok"]


@pytest.mark.parametrize("values", [{"IBKR_ACCOUNT_ID": SECOND}, {"IBKR_PAPER_PORT": "4012"},
                                    {"IBKR_HOST": "127.0.0.2"}])
def test_another_account_host_or_port_isnt_saved_while_positions_are_open_in_the_one_connected(engine, values):
    tid = _opened(engine)
    before = secrets_store.read_env()
    r = engine.save_secrets(values)
    assert not r["ok"] and r["reason"] == engine.set_paper_platform("simulator")["reason"]     # a switch's own words
    assert "1 open position(s)" in r["reason"] and "AAA" in r["reason"]
    assert secrets_store.read_env() == before and engine._broker.account_id == FIRST and engine._broker.is_connected
    engine.repo.close_trade(tid, 101.0)
    assert engine.save_secrets(values)["ok"]                               # nothing open: saved


def test_what_leaves_the_account_where_it_is_can_be_saved_while_positions_are_open(engine):
    _opened(engine)
    assert engine.save_secrets({"IBKR_ACCOUNT_ID": FIRST})["ok"]            # the one connected, named now
    assert engine._broker.account_id == FIRST
    assert engine.save_secrets({"IBKR_LIVE_PORT": "4011"})["ok"]            # the other route's port
    assert engine.save_secrets({"IBKR_CLIENT_ID": "23", "IBKR_ACCOUNT_ID": FIRST})["ok"]
    r = engine.save_secrets({"IBKR_ACCOUNT_ID": ""})                        # whichever the login lists first: unknown
    assert not r["ok"] and "AAA" in r["reason"]


def test_the_port_can_be_put_right_while_ibkr_isnt_connected(engine):
    tid = _opened(engine)
    engine.connections.close()                                              # the Gateway moved to another port, say
    assert not engine._broker.is_connected
    with session_scope() as s:
        s.get(Trade, tid).account = None
    r = engine.save_secrets({"IBKR_PAPER_PORT": "4012"})                    # no telling whose position it is
    assert not r["ok"] and "AAA" in r["reason"]
    engine.repo.note_account([tid], "ibkr-paper")
    assert engine.save_secrets({"IBKR_PAPER_PORT": "4012"})["ok"]           # its account is on record: kept for it
    assert engine._broker.is_connected and engine._broker.port == 4012


def test_a_position_opened_in_another_account_than_the_one_connected_keeps_its_record(engine, monkeypatch, caplog):
    tid = _opened(engine)
    assert _account_of(tid) == FIRST and _minutes_pass(engine) == []
    assert engine.snapshot()["other_account"] == ""

    with caplog.at_level(logging.INFO):
        _log_in(engine, monkeypatch, SECOND)
        assert engine._broker.account_id == SECOND
        assert _minutes_pass(engine) == []                                  # its shares aren't here: no sign they're gone
    t = engine.repo.get_trade(tid)
    assert t["status"] == "OPEN" and t["quantity"] == 5 and t["other_account"]
    note = engine.snapshot()["other_account"]
    assert "AAA" in note and "…0001" in note and "…0002" in note and "Log IB Gateway back in" in note
    said = [r.getMessage() for r in caplog.records if note in r.getMessage()]
    assert len(said) == 1                                                   # logged once, not at every check
    assert engine.snapshot()["mismatches"] == []

    _log_in(engine, monkeypatch, FIRST)                                     # the first account again: as it was
    assert _minutes_pass(engine) == [] and engine.snapshot()["other_account"] == ""
    assert engine.repo.get_trade(tid)["other_account"] is False
    monkeypatch.setattr(TwoAccounts, "holdings", {FIRST: []})
    assert [r["id"] for r in _minutes_pass(engine)] == [tid]                # gone from its own account: settled


def test_nothing_is_sent_for_a_position_of_another_account(engine, monkeypatch):
    tid = _opened(engine)
    monkeypatch.setattr(TwoAccounts, "holdings", {FIRST: [("AAA", 5.0)], SECOND: [("AAA", 5.0)]})
    _log_in(engine, monkeypatch, SECOND)                                    # which holds the same stock, as it happens
    placed, cancelled = [], []
    engine._broker.place_order = lambda req: placed.append(req)
    engine._broker.cancel_order = cancelled.append
    # IBKR lists the orders of every account of the login: the stop protecting the position in its own is among them
    engine._broker.list_orders = lambda status=None: [
        OrderResult(order_id="7", status="SUBMITTED", symbol="AAA", side=Side.SHORT, submitted_qty=5, stop_price=95.0,
                    tag=f"stop:{tid}")]
    engine._broker.connected_since -= 120
    engine.exit_manager.quote_fn = lambda s: SimpleNamespace(last=90.0, mid=90.0, ts=None)      # under its stop
    for _ in range(2):
        engine.executor._protect_positions()
        engine.executor._swept_at = 0.0
        assert engine.exit_manager.run_once() == []
    r = engine.executor.close_trade(tid)
    assert not r["ok"] and "…0001" in r["reason"] and FIRST not in r["reason"]
    assert placed == [] and cancelled == []
    [row] = engine.open_positions()
    assert row["other_account"] and row["protection"] is None
    assert engine.open_risk_usd() == 0.0


# ---------------------------------------------------------------- the same stock held in the account connected now
class Orders:
    """The orders working at IBKR, of every account of the login, and what is sent and called off."""

    def __init__(self, engine, *working):
        self.working, self.sent, self.cancelled = list(working), [], []
        engine._broker.place_order, engine._broker.cancel_order = self.place, self.cancelled.append
        engine._broker.list_orders = lambda status=None: list(self.working)

    def place(self, req):
        order = _order(f"new{len(self.sent) + 1}", req.client_tag, req.quantity, stop_price=req.stop_price)
        self.sent.append(order)
        self.working.append(order)
        return order


def _order(order_id, tag, qty, **kw):
    return OrderResult(order_id=order_id, status="SUBMITTED", symbol="AAA", side=Side.SHORT, submitted_qty=qty,
                       tag=tag, **kw)


def _in_both(engine, monkeypatch, here=5.0):
    """5 AAA open in the first account, then the second one connected, which holds ``here`` AAA of its own."""
    away = _opened(engine)
    monkeypatch.setattr(TwoAccounts, "holdings", {FIRST: [("AAA", 5.0)], SECOND: [("AAA", here)]})
    _log_in(engine, monkeypatch, SECOND)
    engine._broker.connected_since -= 120
    engine._refresh_account()
    return away


def test_the_stop_of_another_account_covers_none_of_the_shares_held_here(engine, monkeypatch):
    away = _in_both(engine, monkeypatch)
    mine = _opened(engine)
    orders = Orders(engine, _order("7", f"stop:{away}", 5, stop_price=95.0))
    engine.executor._protect_positions()
    assert [(o.tag, o.submitted_qty) for o in orders.sent if o.tag.startswith("stop:")] == [(f"stop:{mine}", 5)]
    assert orders.cancelled == [] and engine.executor.unprotected() == []


def test_shares_without_a_record_here_can_be_exited_beside_another_accounts_record(engine, monkeypatch):
    away = _in_both(engine, monkeypatch)
    [row] = engine.untracked_positions()
    assert (row["symbol"], row["qty"], row["recorded"]) == ("AAA", 5.0, 0.0)
    # the other account's own exit is waiting for the open too: it sells the shares held there
    orders = Orders(engine, _order("7", f"exit:{away}", 5))
    r = engine.close_untracked("AAA")
    assert r["ok"], r["reason"]
    assert [(o.tag, o.submitted_qty) for o in orders.sent] == [("unwind:AAA", 5)] and orders.cancelled == []


def test_an_entry_filled_while_the_app_was_off_is_booked_beside_another_accounts_record(engine, monkeypatch):
    _in_both(engine, monkeypatch)
    play = _play("AAA", Side.LONG)
    engine.repo.record_play(play)
    tid = engine.executor._book_entry_filled_while_off(engine.repo.get_play(play.id), Side.LONG, 5.0, 100.0, "77")
    t = engine.repo.get_trade(tid)
    assert (t["quantity"], t["account"]) == (5.0, "…0002")


def test_a_part_filled_stop_is_booked_once_beside_another_accounts_record(engine, monkeypatch):
    _in_both(engine, monkeypatch, here=7.0)
    tid = _opened(engine, qty=7)                        # what is left of 10: the stop sold 3 of them, booked since
    stop = _order("50", f"stop:{tid}", 10, filled_qty=3, avg_fill_price=95.0, stop_price=95.0)
    engine.executor._book_filled_while_off(engine.repo.get_trade(tid), stop, None)
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["quantity"]) == ("OPEN", 7.0)


def test_exits_an_earlier_run_left_are_told_apart_by_account(engine, monkeypatch):
    away = _in_both(engine, monkeypatch)
    mine = _opened(engine)
    left = [_order("7", f"exit:{away}", 5), _order("8", f"exit:{mine}", 5), _order("9", f"exit:{mine}", 5)]
    orders = Orders(engine, *left)
    adopted = engine.executor.adopt_working_orders()
    assert [(a["order_id"], a["trade_id"]) for a in adopted] == [("8", mine)]
    assert orders.cancelled == ["9"]                    # a second copy of this account's; the other's own is left alone


def test_a_position_is_exited_beside_the_exit_of_another_account(engine, monkeypatch):
    away = _in_both(engine, monkeypatch)
    mine = _opened(engine)
    orders = Orders(engine, _order("7", f"exit:{away}", 5))
    monkeypatch.setattr(engine.executor, "_exchange_closed", lambda: None)
    r = engine.executor.close_trade(mine)
    assert r["ok"], r["reason"]
    assert [(o.tag, o.submitted_qty) for o in orders.sent] == [(f"exit:{mine}", 5)] and orders.cancelled == []


def test_positions_of_another_account_take_none_of_autopilots_places(engine, monkeypatch):
    ap = engine.autopilot
    ap.enabled, ap.max_auto_positions = True, 3
    ap._auto_trade_ids.update(_opened(engine, symbol, days_ago=0) for symbol in ("AAA", "BBB", "CCC"))
    monkeypatch.setattr(clock, "is_market_open", lambda *a, **k: True)
    assert ap.status()["headline"]["state"] == "full"
    _log_in(engine, monkeypatch, SECOND)
    status = ap.status()
    assert status["open_auto_positions"] == 0 and "0 of 3 positions" in status["headline"]["text"]
    assert ap._open_risk_dollars(ap._open_auto_trades(), []) == 0.0
    assert engine.repo.get_open_trade_for_symbol("AAA") is None             # free to be entered in this account
    _log_in(engine, monkeypatch, FIRST)
    assert ap.status()["headline"]["state"] == "full" and engine.repo.get_open_trade_for_symbol("AAA")


def test_a_quit_doesnt_wait_for_a_position_of_another_account(engine, monkeypatch):
    tid = _opened(engine)
    _log_in(engine, monkeypatch, SECOND)
    pv = engine.quit_preview()
    assert pv["left"] == 0 and [p["id"] for p in pv["parked"]] == [tid]
    assert engine.begin_quit()["ok"] and engine.quit_state is None          # nothing here to close: done at once
    assert engine.repo.get_trade(tid)["status"] == "OPEN"


def test_a_record_from_before_the_account_was_kept_gets_it_once_its_shares_are_seen(engine, monkeypatch):
    held, elsewhere = _opened(engine, account=False), _opened(engine, "BBB", account=False)
    assert engine.repo.get_trade(held)["account"] == ""
    engine._broker_since -= 120
    engine._refresh_account()
    engine._account.account_id = SECOND                                     # a snapshot of the account before this one
    engine._reconcile_open_trades()
    assert _account_of(held) is None
    engine._refresh_account()
    engine._reconcile_open_trades()
    assert _account_of(held) == FIRST and _account_of(elsewhere) is None    # only the one the account holds
    monkeypatch.setattr(TwoAccounts, "holdings", {FIRST: [("AAA", 5.0)]})
    _log_in(engine, monkeypatch, SECOND)
    assert _minutes_pass(engine) == []                                      # with the first one's records about, the
    assert engine.repo.get_trade(elsewhere)["status"] == "OPEN"             # other may be there too: left as it is


def test_a_record_with_no_account_is_this_accounts_when_nothing_says_otherwise(engine):
    tid = _opened(engine, "BBB", account=False)
    assert [r["id"] for r in _minutes_pass(engine)] == [tid]


def test_the_account_id_leaves_the_records_only_masked(engine, monkeypatch, caplog):
    heard = []
    monkeypatch.setattr(engine, "_publish", lambda topic, **p: heard.append((topic, p)))
    with caplog.at_level(logging.DEBUG):
        tid = _opened(engine)
        engine.repo.reduce_trade(tid, 1, 101.0)
        _minutes_pass(engine)
        _log_in(engine, monkeypatch, SECOND)
        _minutes_pass(engine)
        engine.executor.close_trade(tid)
        rows = [engine.open_positions(), engine.repo.recent_trades(), engine.repo.trade_record(tid), engine.snapshot(),
                engine.quit_preview(), heard]
    assert rows[0][0]["account"] == "…0001"
    for text in (json.dumps(rows, default=str), caplog.text):
        assert FIRST not in text and SECOND not in text


def test_a_stock_held_only_in_another_account_doesnt_keep_a_pair_out_of_the_connected_one(engine, monkeypatch):
    _opened(engine)                                                         # AAA, in the first account
    monkeypatch.setattr(engine.pairs, "model", lambda pid: SimpleNamespace(first="AAA", second="BBB"))
    monkeypatch.setattr(engine, "_quotes", lambda symbols: {})
    taken = []
    monkeypatch.setattr(engine.pairs, "enter", lambda pid, **kw: taken.append(kw["holding"]) or {"ok": True})
    assert engine.enter_pair("AAA/BBB")["ok"] and "AAA" in taken.pop()
    _log_in(engine, monkeypatch, SECOND)
    assert engine.enter_pair("AAA/BBB")["ok"] and "AAA" not in taken.pop()


def test_the_record_of_another_accounts_trade_shows_nothing_of_the_connected_ones_holding(engine, monkeypatch):
    tid = _opened(engine)                                                   # 5 of AAA in the first account
    monkeypatch.setattr(TwoAccounts, "holdings", {FIRST: [("AAA", 5.0)], SECOND: [("AAA", 500.0)]})
    engine._refresh_account()
    rec = engine.trade_record(tid)
    assert rec["on_current_venue"] and not rec["other_account"] and rec["broker_position"]["quantity"] == 5.0
    _log_in(engine, monkeypatch, SECOND)
    engine._refresh_account()
    rec = engine.trade_record(tid)
    assert rec["other_account"] and not rec["on_current_venue"] and rec["broker_position"] is None
    assert rec["trade"]["account"] == "…0001"


# ---------------------------------------------------------------- what each account's closed trades made
def _made_in_both(engine, monkeypatch, first=90.0, second=101.0):
    """A day trade of 5 closed today in the first account (50 lost) and one in the second (5 made), connected now."""
    for symbol, price, account in (("AAA", first, FIRST), ("BBB", second, SECOND)):
        if engine._broker.account_id != account:
            _log_in(engine, monkeypatch, account)
        tid = _opened(engine, symbol, days_ago=0)
        with session_scope() as s:
            s.get(Trade, tid).timeframe = "INTRADAY"
        engine.repo.close_trade(tid, price)


def test_the_loss_stops_and_pl_today_count_only_the_connected_accounts_trades(engine, monkeypatch):
    _made_in_both(engine, monkeypatch)
    ap, pl = engine.autopilot, engine.pnl_summary()
    ap._realized = ap._rolling = (float("-inf"), 0.0)                       # due to be read afresh
    assert (ap._realized_today(), ap._realized_day, ap._realized_rolling()) == (5.0, 5.0, 5.0)
    assert [(row["closed"], row["pl"]) for row in ap.status()["today"]] == [(1, 5.0)]
    assert (pl["realized_today"], pl["realized_week"], pl["by_type"]["INTRADAY"]["closed"]) == (5.0, 5.0, 1)
    # the other account's stand beside it, by themselves
    assert {k: v["realized_total"] for k, v in pl["by_venue"].items()} == {"ibkr-paper": 5.0, "ibkr-paper …0001": -50.0}

    _log_in(engine, monkeypatch, FIRST)
    pl = engine.pnl_summary()
    assert (ap._realized_today(), pl["realized_today"], ap._realized_rolling()) == (-50.0, -50.0, -50.0)


def test_the_results_page_has_a_block_for_each_account(engine, monkeypatch):
    _made_in_both(engine, monkeypatch)
    out = engine.results()["venues"]
    assert [(v["label"], v["current"], v["total"]["gross"]) for v in out] == [
        ("your IBKR paper account …0002", True, 5.0), ("your IBKR paper account …0001", False, -50.0)]
    assert FIRST not in json.dumps(out) and SECOND not in json.dumps(out)


def test_a_closed_trade_with_no_account_on_record_counts_as_the_connected_ones(engine, monkeypatch):
    _made_in_both(engine, monkeypatch)
    with session_scope() as s:
        s.query(Trade).filter(Trade.symbol == "AAA").one().account = None
    pl = engine.pnl_summary()
    assert pl["realized_today"] == -45.0 and list(pl["by_venue"]) == ["ibkr-paper"]


def test_the_day_trade_count_is_the_connected_accounts(engine, monkeypatch):
    _made_in_both(engine, monkeypatch)
    assert engine.repo.count_day_trades(5, venue="ibkr-paper") == 1         # the rule is counted per account
    held = _opened(engine, "CCC", days_ago=0)                               # a day trade once today's session ends
    with session_scope() as s:
        s.get(Trade, held).timeframe = "INTRADAY"
    assert engine.repo.count_day_trades(5, venue="ibkr-paper") == 2
    _log_in(engine, monkeypatch, FIRST)
    assert engine.repo.count_day_trades(5, venue="ibkr-paper") == 1


# ---------------------------------------------------------------- a position that went while the app was off
def _ago(days, minutes=0):
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days) + dt.timedelta(minutes=minutes)


def _rested(engine, tid, kind, price, days_ago=4, action="PLACE", order_id=None, qty=None):
    """The audit's row of the trade's stop or target taken by IBKR - or, with ``action`` CANCEL, called off. ``qty``:
    the shares it was for (a stop moved to another price names none)."""
    tag, order_id = f"{'stop' if kind == 'stop' else 'tgt'}:{tid}", order_id or kind
    request = ({"order_id": order_id, "symbol": "AAA", "why": "an exit goes first"} if action == "CANCEL" else
               {"symbol": "AAA", "qty": qty, "stop": price if kind == "stop" else None,
                "limit": price if kind == "target" else None, "tag": tag})
    engine.repo.record_order_audit(action, request, {"order_id": order_id, "status": "SUBMITTED"}, True, "ibkr",
                                   trade_id=tid, ts=_ago(days_ago, 5))


def _candles(engine, monkeypatch, *bars):
    """What the price did: (days ago, low, high) each. No answer at all without any."""
    asked = []

    def history_many(requests, con_ids=None, rth=True, **_):
        asked.append(requests)
        if not bars:
            raise BrokerError("no candles")
        index = pd.DatetimeIndex([pd.Timestamp(_ago(d)) for d, _, _ in bars]).tz_convert("America/New_York")
        frame = pd.DataFrame({"open": [(lo + hi) / 2 for _, lo, hi in bars], "low": [lo for _, lo, _ in bars],
                              "high": [hi for _, _, hi in bars], "close": [(lo + hi) / 2 for _, lo, hi in bars],
                              "volume": 1000.0}, index=index)
        return {symbol: frame for symbol in requests}

    monkeypatch.setattr(engine.md, "_source", SimpleNamespace(history_many=history_many, is_connected=True, name="ibkr",
                                                              quotes_from_bars=False))
    return asked


def _went(engine, monkeypatch, days_ago=4, **kw):
    """A 5-share position entered at 100 (stop 95, target 110) that the account doesn't hold any more."""
    monkeypatch.setattr(TwoAccounts, "holdings", {FIRST: []})
    return _opened(engine, days_ago=days_ago, **kw)


def test_a_position_whose_stop_filled_on_a_day_the_app_was_off_is_closed_at_its_stop(engine, monkeypatch):
    tid = _went(engine, monkeypatch)
    _rested(engine, tid, "stop", 95.0)
    _rested(engine, tid, "target", 110.0)
    _candles(engine, monkeypatch, (5, 90.0, 99.0), (3, 97.0, 104.0), (2, 94.5, 98.0), (1, 99.0, 112.0))
    before, heard = engine.repo.pnl_summary("ibkr-paper"), []
    monkeypatch.setattr(engine, "_publish", lambda topic, **p: heard.append((topic, p)))
    [settled] = _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["exit_reason"], t["exit_price"]) == ("CLOSED", "stop", 95.0)
    assert t["realized_pl"] == pytest.approx(5 * -5.0) and settled["estimated"]
    assert t["exit_time"][:16] == _ago(2).strftime("%Y-%m-%dT%H:%M")        # the candle that reached it
    assert ("5 of the shares closed have no execution at the broker (IBKR keeps only today's) - estimated at 95.00, "
            "the price its stop rested at") in t["notes"]
    after = engine.repo.pnl_summary("ibkr-paper")                           # its loss is in the results
    assert after["realized_total"] - before["realized_total"] == pytest.approx(-25.0)
    [closed] = [p for topic, p in heard if topic == "trade.closed"]
    assert closed["trade"]["id"] == tid and "estimated at 95.00" in closed["reason"]
    assert not [topic for topic, _ in heard if topic == "trades.removed"]


@pytest.mark.parametrize("bars, days_ago", [
    (((3, 97.0, 104.0), (2, 108.0, 110.5), (1, 90.0, 95.0)), 4),            # up to the target, then under the stop
    (((13, 97.0, 104.0), (12, 108.0, 110.5), (11, 90.0, 95.0)), 30)])       # held too long for 5-minute candles
def test_a_target_reached_before_the_stop_is_what_closed_it(engine, monkeypatch, bars, days_ago):
    tid = _went(engine, monkeypatch, days_ago=days_ago)
    _rested(engine, tid, "stop", 95.0, days_ago)
    _rested(engine, tid, "target", 110.0, days_ago)
    asked = _candles(engine, monkeypatch, *bars)
    [settled] = _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["exit_reason"], t["exit_price"]) == ("CLOSED", "target", 110.0) and settled["estimated"]
    assert "the price its target rested at" in t["notes"]
    assert [bar for request in asked for bar, _ in request.values()] == ["5 mins" if days_ago == 4 else "1 day"]


@pytest.mark.parametrize("bars, sold_on", [
    (((3, 97.0, 104.0), (2, 108.0, 110.5), (1, 90.0, 95.0)), 1),            # the first target, then the stop
    (((3, 97.0, 104.0), (2, 108.0, 110.5), (1, 99.0, 106.0)), 0)])          # the stop isn't seen reached: gone, though
def test_a_target_for_half_the_shares_leaves_the_rest_to_the_stop(engine, monkeypatch, bars, sold_on):
    """With a second target the app rests the first for only the part it takes off there."""
    tid = _went(engine, monkeypatch, qty=10)
    with session_scope() as s:
        s.get(Trade, tid).target2_price = 120.0
    part, price = engine.executor._target_plan(engine.repo.get_trade(tid))
    assert (part, price) == (5, 110.0)
    _rested(engine, tid, "stop", 95.0, qty=10)
    _rested(engine, tid, "target", price, qty=part)
    _candles(engine, monkeypatch, *bars)
    [settled] = _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["exit_reason"], t["exit_price"]) == ("CLOSED", "stop", 102.5) and settled["estimated"]
    assert t["realized_pl"] == pytest.approx(5 * 10.0 - 5 * 5.0)
    assert t["exit_time"][:10] == _ago(sold_on).strftime("%Y-%m-%d")        # when the last of them went
    assert ("estimated at 102.50: 5 at 110.00, the price its target rested at for that many, and 5 at 95.00, the price "
            "its stop rested at") in t["notes"]


def _sold_today(engine, monkeypatch, tid, price, qty=5, kind="stop", side=Side.SHORT):
    """IBKR lists one execution of today's: the trade's stop (or target) sold ``qty``."""
    fill = Fill(order_id=kind, symbol="AAA", side=side, quantity=qty, price=price, ts=_ago(0, -5), commission=0.5,
                tag=f"{'stop' if kind == 'stop' else 'tgt'}:{tid}")
    monkeypatch.setattr(engine._broker, "get_fills", lambda symbol=None, **_: [fill])


@pytest.mark.parametrize("side, stop, target, bars", [
    (Side.LONG, 95.0, 110.0, ((2, 108.0, 110.5), (1, 97.0, 106.0))),
    (Side.SHORT, 105.0, 90.0, ((2, 89.5, 92.0), (1, 94.0, 103.0)))])
def test_half_sold_at_the_target_on_an_earlier_day_isnt_priced_at_the_stop_that_sold_the_rest_today(
        engine, monkeypatch, side, stop, target, bars):
    tid = _went(engine, monkeypatch, side=side, qty=10)
    _rested(engine, tid, "stop", stop, qty=10)
    _rested(engine, tid, "target", target, qty=5)
    _candles(engine, monkeypatch, *bars)
    _sold_today(engine, monkeypatch, tid, stop, side=Side.SHORT if side is Side.LONG else Side.LONG)
    [settled] = _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["exit_reason"], t["exit_price"]) == ("CLOSED", "stop", (stop + target) / 2)
    assert t["realized_pl"] == pytest.approx(5 * 10.0 - 5 * 5.0 - 0.5) and settled["exit_price"] == t["exit_price"]
    assert t["exit_time"][:10] == _ago(0, -5).strftime("%Y-%m-%d")          # when the last of them went
    assert (f"5 of the shares closed have no execution at the broker (IBKR keeps only today's) - estimated at "
            f"{target:.2f}, the price its target rested at") in t["notes"]


@pytest.mark.parametrize("case", ["not reached", "reached today", "still working", "called off", "it sold today"])
def test_shares_no_execution_explains_are_priced_as_the_others_unless_a_target_sold_them(engine, monkeypatch, case):
    tid = _went(engine, monkeypatch, qty=10)
    _rested(engine, tid, "stop", 95.0, qty=10)
    _rested(engine, tid, "target", 110.0, qty=5)
    _candles(engine, monkeypatch, {"not reached": (2, 97.0, 109.9), "reached today": (0, 108.0, 110.5)}.get(
        case, (2, 108.0, 110.5)))
    if case == "still working":
        monkeypatch.setattr(engine._broker, "list_orders", lambda status=None: [
            OrderResult(order_id="target", status="SUBMITTED", symbol="AAA", side=Side.SHORT, submitted_qty=5,
                        limit_price=110.0, tag=f"tgt:{tid}")])
    if case == "called off":
        _rested(engine, tid, "target", 110.0, 3, action="CANCEL")
    price, kind = (110.0, "target") if case == "it sold today" else (95.0, "stop")
    _sold_today(engine, monkeypatch, tid, price, kind=kind)
    _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["exit_reason"], t["exit_price"]) == ("CLOSED", kind, price)
    assert f"estimated at {price:.2f}, the price of its fills found" in t["notes"]


def test_a_target_for_fewer_shares_than_are_missing_leaves_the_others_at_the_price_of_the_fills(engine, monkeypatch):
    tid = _went(engine, monkeypatch, qty=10)
    _rested(engine, tid, "stop", 95.0, qty=10)
    _rested(engine, tid, "target", 110.0, qty=5)
    _candles(engine, monkeypatch, (2, 108.0, 110.5))
    _sold_today(engine, monkeypatch, tid, 95.0, qty=2)
    _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["exit_reason"], t["exit_price"]) == ("stop", 102.5)
    assert ("8 of the shares closed have no execution at the broker (IBKR keeps only today's) - estimated at 104.38: 5 "
            "at 110.00, the price its target rested at for that many, and 3 at 95.00, the price of its fills "
            "found") in t["notes"]


def test_the_candles_that_say_whether_a_target_sold_the_missing_shares_are_waited_for_too(engine, monkeypatch):
    tid = _went(engine, monkeypatch, qty=10)
    _rested(engine, tid, "stop", 95.0, qty=10)
    _rested(engine, tid, "target", 110.0, qty=5)
    _sold_today(engine, monkeypatch, tid, 95.0)
    _candles(engine, monkeypatch)                                           # no answer
    assert _minutes_pass(engine, checks=4) == [] and engine.repo.get_trade(tid)["status"] == "OPEN"
    [settled] = _minutes_pass(engine, checks=8)
    assert settled["exit_price"] == 95.0
    assert ("the price of its fills found - the candles that would say whether its target was reached first couldn't be "
            "read") in engine.repo.get_trade(tid)["notes"]


def test_half_sold_at_the_target_while_off_counts_when_the_app_books_the_stops_fill_itself(engine, monkeypatch):
    """Started again before the stop filled: the app moved it, followed it and booked its fill."""
    tid = _went(engine, monkeypatch, qty=10)
    _rested(engine, tid, "stop", 95.0, qty=10)
    _rested(engine, tid, "target", 110.0, qty=5)
    _rested(engine, tid, "stop", 98.0, 0, action="MODIFY")
    engine.repo.reduce_trade(tid, 5, 98.0, "trailing-stop", broker_order_id="stop")
    _candles(engine, monkeypatch, (2, 108.0, 110.5), (1, 97.0, 106.0))
    _sold_today(engine, monkeypatch, tid, 98.0)
    _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["exit_reason"]) == ("CLOSED", "target")
    assert t["realized_pl"] == pytest.approx(5 * 10.0 - 5 * 2.0)


def test_a_target_for_half_the_shares_with_the_stop_still_working_says_nothing_shows_what_sold_the_rest(
        engine, monkeypatch):
    tid = _went(engine, monkeypatch, qty=10)
    _rested(engine, tid, "stop", 95.0, order_id="s1", qty=10)
    _rested(engine, tid, "target", 110.0, qty=5)
    _candles(engine, monkeypatch, (2, 108.0, 110.5), (1, 90.0, 95.0))
    monkeypatch.setattr(engine._broker, "list_orders", lambda status=None: [
        OrderResult(order_id="s1", status="SUBMITTED", symbol="AAA", side=Side.SHORT, submitted_qty=5, stop_price=95.0,
                    tag=f"stop:{tid}")])
    _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["exit_reason"], t["exit_price"]) == ("closed-outside", 110.0)
    assert "the price its target rested at for 5 of them - nothing shows what sold the rest" in t["notes"]


def test_a_moved_stop_counts_from_where_it_rested_last(engine, monkeypatch):
    tid = _went(engine, monkeypatch, days_ago=5)
    _rested(engine, tid, "stop", 95.0, 5)
    _rested(engine, tid, "stop", 103.0, 3, action="MODIFY")
    # under 103 before the stop was moved there, too
    _candles(engine, monkeypatch, (4, 101.0, 106.0), (1, 102.5, 105.0))
    _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["exit_reason"], t["exit_price"]) == ("trailing-stop", 103.0)
    assert t["exit_time"][:10] == _ago(1).strftime("%Y-%m-%d") and t["realized_pl"] == pytest.approx(15.0)


def test_a_price_reached_today_isnt_what_closed_it(engine, monkeypatch):
    tid = _went(engine, monkeypatch)
    _rested(engine, tid, "stop", 95.0)
    _rested(engine, tid, "target", 110.0)
    _candles(engine, monkeypatch, (2, 97.0, 104.0), (0, 108.0, 111.0))      # IBKR would list a fill of today's
    _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["exit_reason"], t["exit_price"]) == ("stop", 95.0)


def test_a_short_position_is_closed_at_its_stop_above_the_entry(engine, monkeypatch):
    tid = _went(engine, monkeypatch, side=Side.SHORT)
    _rested(engine, tid, "stop", 105.0)
    _rested(engine, tid, "target", 90.0)
    _candles(engine, monkeypatch, (3, 96.0, 104.0), (2, 101.0, 105.5), (1, 89.0, 95.0))
    _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["exit_price"], t["realized_pl"]) == (105.0, pytest.approx(-25.0))


@pytest.mark.parametrize("failure", ["timed out", "login in use elsewhere", "no price source"])
def test_candles_that_cant_be_read_for_a_moment_dont_decide_what_closed_it(engine, monkeypatch, caplog, failure):
    """Whether it won at its target or lost at its stop is for the candles to say: not read is not "neither"."""
    tid = _went(engine, monkeypatch)
    _rested(engine, tid, "stop", 95.0)
    _rested(engine, tid, "target", 110.0)
    _candles(engine, monkeypatch, (3, 97.0, 104.0), (2, 108.0, 110.5))
    source = engine.md._source
    refusing = {"timed out": SimpleNamespace(history_many=lambda wanted, *a, **k: adapter.Candles(failed=wanted)),
                "login in use elsewhere": SimpleNamespace(history_many=lambda *a, **k: adapter.Candles(),
                                                          candles_refused="the login is active somewhere else"),
                "no price source": None}[failure]
    monkeypatch.setattr(engine.md, "_source", refusing)
    with caplog.at_level(logging.INFO, logger="autotradebot.engine.engine"):
        assert _minutes_pass(engine) == []
    assert engine.repo.get_trade(tid)["status"] == "OPEN" and "its candles couldn't be read" in caplog.text
    monkeypatch.setattr(engine.md, "_source", source)
    [settled] = _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (settled["id"], t["exit_reason"], t["exit_price"]) == (tid, "target", 110.0)
    assert "couldn't be read" not in t["notes"]


def test_an_error_for_the_candles_isnt_ibkrs_word_that_it_has_none(engine, monkeypatch):
    """The real adapter: IBKR refuses the first request for going too fast, and answers the next."""
    from ib_async import BarDataList

    tid, asked = _went(engine, monkeypatch), []
    _rested(engine, tid, "stop", 95.0)
    _rested(engine, tid, "target", 110.0)

    async def candles(ib, contract, **kw):
        bars = BarDataList()
        bars.reqId = 40 + len(asked)
        asked.append(contract)
        if len(asked) == 1:
            ib.errorEvent.emit(bars.reqId, 162, "Historical Market Data Service error message:Historical data request "
                                                "pacing violation", contract)
        else:
            bars.append(SimpleNamespace(date=_ago(2), open=109.0, high=110.5, low=108.0, close=109.0, volume=1000.0))
        return bars

    monkeypatch.setattr(TwoAccounts, "reqHistoricalDataAsync", candles)
    assert _minutes_pass(engine) == [] and engine.repo.get_trade(tid)["status"] == "OPEN"
    _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["exit_reason"], t["exit_price"], len(asked)) == ("target", 110.0, 2)


def test_the_candles_of_all_the_positions_gone_are_asked_for_in_one_request(engine, monkeypatch):
    """One request IBKR doesn't answer holds the check up until it times out: never one after another for each."""
    held = {s: _went(engine, monkeypatch, symbol=s, days_ago=d) for s, d in (("AAA", 4), ("BBB", 4), ("CCC", 30))}
    older = _opened(engine, "BBB", days_ago=6)                              # two records of one stock
    for tid, days_ago in ((held["AAA"], 4), (held["BBB"], 4), (held["CCC"], 30), (older, 6)):
        _rested(engine, tid, "stop", 95.0, days_ago)
        _rested(engine, tid, "target", 110.0, days_ago)
    _candles(engine, monkeypatch, (3, 97.0, 104.0), (2, 108.0, 110.5))
    source, asked = engine.md._source.history_many, []

    def no_answer_for_ccc(requests, con_ids=None, **kw):
        asked.append(requests)
        got = source(requests, con_ids, **kw)
        return adapter.Candles({s: f for s, f in got.items() if s != "CCC"}, failed=set(requests) & {"CCC"})

    monkeypatch.setattr(engine.md._source, "history_many", no_answer_for_ccc)
    settled = _minutes_pass(engine, checks=2)
    assert {r["id"]: r["exit_price"] for r in settled} == {held["AAA"]: 110.0, held["BBB"]: 110.0, older: 110.0}
    [requests] = asked
    assert {s: bar for s, (bar, _) in requests.items()} == {"AAA": "5 mins", "BBB": "5 mins", "CCC": "1 day"}
    assert int(requests["BBB"][1].split()[0]) > int(requests["AAA"][1].split()[0])      # as far back as its older one
    assert engine.repo.get_trade(held["CCC"])["status"] == "OPEN"
    _minutes_pass(engine, checks=2)
    assert [sorted(r) for r in asked[1:]] == [["CCC"]]                      # it alone is asked for again


def test_two_records_of_a_stock_are_each_judged_on_the_candles_that_reach_back_to_it(engine, monkeypatch):
    young, old = _went(engine, monkeypatch), _opened(engine, days_ago=30)
    for tid, days_ago in ((young, 4), (old, 30)):
        _rested(engine, tid, "stop", 95.0, days_ago)
        _rested(engine, tid, "target", 110.0, days_ago)
    asked = _candles(engine, monkeypatch, (3, 97.0, 104.0), (2, 108.0, 110.5))
    settled = _minutes_pass(engine, checks=4)                               # (a request brings a stock's candles once)
    assert {r["id"]: r["exit_price"] for r in settled} == {young: 110.0, old: 110.0}
    assert sorted(bar for requests in asked for bar, _ in requests.values()) == ["1 day", "5 mins"]


def test_candles_that_stay_unreadable_leave_it_to_the_stop_after_a_while(engine, monkeypatch):
    tid = _went(engine, monkeypatch)
    _rested(engine, tid, "stop", 95.0)
    _rested(engine, tid, "target", 110.0)
    asked = _candles(engine, monkeypatch)
    assert _minutes_pass(engine, checks=4) == [] and len(asked) == 2        # 4 minutes since the first try
    [settled] = _minutes_pass(engine, checks=8)
    t = engine.repo.get_trade(tid)
    assert (t["exit_reason"], t["exit_price"]) == ("stop", 95.0) and settled["estimated"]
    assert ("the price its stop rested at - the candles that would say whether its target was reached first couldn't "
            "be read") in t["notes"]


def test_a_stock_with_no_candles_is_taken_to_have_gone_at_its_stop_at_once(engine, monkeypatch):
    tid = _went(engine, monkeypatch)
    _rested(engine, tid, "stop", 95.0)
    _rested(engine, tid, "target", 110.0)
    monkeypatch.setattr(engine.md, "_source", SimpleNamespace(history_many=lambda *a, **k: adapter.Candles()))
    [settled] = _minutes_pass(engine)                                       # IBKR answered: it has none for it
    assert settled["exit_price"] == 95.0 and "couldn't be read" not in engine.repo.get_trade(tid)["notes"]


def test_a_position_only_its_stop_can_have_closed_doesnt_wait_for_candles(engine, monkeypatch):
    tid = _went(engine, monkeypatch)
    _rested(engine, tid, "stop", 95.0)
    _candles(engine, monkeypatch)
    [settled] = _minutes_pass(engine)
    assert settled["exit_price"] == 95.0 and "couldn't be read" not in engine.repo.get_trade(tid)["notes"]


def test_a_position_neither_its_stop_nor_its_target_closed_is_estimated_at_its_entry(engine, monkeypatch):
    working, called_off = _went(engine, monkeypatch), _went(engine, monkeypatch, symbol="BBB")
    _rested(engine, working, "stop", 95.0)
    _rested(engine, called_off, "stop", 95.0, order_id="s2")
    _rested(engine, called_off, "stop", 95.0, 3, action="CANCEL", order_id="s2")
    _candles(engine, monkeypatch, (2, 94.0, 98.0))
    monkeypatch.setattr(engine._broker, "list_orders", lambda status=None: [      # sold in TWS, its stop left there
        OrderResult(order_id="s1", status="SUBMITTED", symbol="AAA", side=Side.SHORT, submitted_qty=5, stop_price=95.0,
                    tag=f"stop:{working}")])
    assert {r["id"] for r in _minutes_pass(engine)} == {working, called_off}
    for tid in (working, called_off):
        t = engine.repo.get_trade(tid)
        assert (t["status"], t["exit_reason"], t["exit_price"]) == ("CLOSED", "closed-outside", 100.0)
        assert "estimated at 100.00, the price it was entered at" in t["notes"]


def test_the_rest_of_a_position_with_a_part_off_is_closed_at_its_stop_too(engine, monkeypatch):
    tid = _went(engine, monkeypatch)
    engine.repo.reduce_trade(tid, 2, 110.0, stop_price=100.05, target_price=120.0)
    _rested(engine, tid, "stop", 95.0)
    _rested(engine, tid, "stop", 100.05, 3, action="MODIFY")
    _candles(engine, monkeypatch, (2, 99.0, 108.0))
    _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["status"], t["exit_reason"], t["exit_price"]) == ("CLOSED", "trailing-stop", 100.05)
    assert "3 of the shares closed have no execution" in t["notes"]


def test_a_target_the_record_has_booked_already_isnt_what_sold_the_rest(engine, monkeypatch):
    """Half off at the first target, booked; the app worked the second one itself, so no other target rested."""
    tid = _went(engine, monkeypatch, qty=10)
    _rested(engine, tid, "stop", 95.0, qty=10)
    _rested(engine, tid, "target", 110.0, order_id="t1", qty=5)
    engine.repo.reduce_trade(tid, 5, 110.0, stop_price=100.05, target_price=120.0, broker_order_id="t1")
    _rested(engine, tid, "stop", 100.05, 3, action="MODIFY")
    _candles(engine, monkeypatch, (2, 104.0, 111.0), (1, 99.0, 108.0))      # over 110 again, then back to the stop
    _minutes_pass(engine)
    t = engine.repo.get_trade(tid)
    assert (t["exit_reason"], t["realized_pl"]) == ("trailing-stop", pytest.approx(5 * 10.0 + 5 * 0.05))
    assert "estimated at 100.05, the price its stop rested at" in t["notes"]


def test_a_gone_position_is_kept_while_ibkr_cant_say_which_orders_work(engine, monkeypatch, caplog):
    tid, answers = _went(engine, monkeypatch), []
    _rested(engine, tid, "stop", 95.0)
    _candles(engine, monkeypatch, (2, 94.0, 98.0))

    def list_orders(status=None):
        if not answers:
            raise BrokerError("no answer in time")
        return []

    monkeypatch.setattr(engine._broker, "list_orders", list_orders)
    with caplog.at_level(logging.INFO, logger="autotradebot.engine.engine"):
        assert _minutes_pass(engine) == []
    assert engine.repo.get_trade(tid)["status"] == "OPEN" and "its orders couldn't be read" in caplog.text
    answers.append(True)
    [settled] = _minutes_pass(engine)
    assert settled["id"] == tid and settled["exit_price"] == 95.0


def test_a_record_nothing_shows_was_ever_a_position_is_still_deleted(engine, monkeypatch):
    today, no_order = _went(engine, monkeypatch, days_ago=0), _went(engine, monkeypatch, symbol="BBB")
    with session_scope() as s:                                              # past the check's grace, still today's -
        s.get(Trade, today).entry_time -= dt.timedelta(minutes=3)           # also when this runs just after midnight
    monkeypatch.setattr("autotradebot.util.clock.now_ny", lambda: _ago(0, -3).astimezone(clock.NY))
    _rested(engine, today, "stop", 95.0, 0)
    _candles(engine, monkeypatch, (2, 94.0, 98.0))
    assert {r["id"] for r in _minutes_pass(engine)} == {today, no_order}
    assert engine.repo.get_trade(today) is None                             # IBKR lists today's executions: none
    assert engine.repo.get_trade(no_order) is None                          # nothing says IBKR ever had an order


def test_a_simulator_reset_still_removes_the_records_it_wiped(engine):
    assert engine.set_paper_platform("simulator")["ok"]
    tid = _open(engine, "AAA")
    with session_scope() as s:
        s.get(Trade, tid).entry_time -= dt.timedelta(days=3)
    engine.repo.record_order_audit("PLACE", {"tag": "play", "is_entry": True}, {"order_id": "1"}, True, "paper",
                                   trade_id=tid)
    assert [r["id"] for r in engine.reset_paper()["removed"]] == [tid]
    assert engine.repo.get_trade(tid) is None
