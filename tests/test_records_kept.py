"""A trade record is never lost: another IBKR account behind the same route settles nothing of the first one's.

The real adapter runs on a synthetic Gateway whose login holds two paper accounts; only the first holds the position."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
from types import SimpleNamespace

import pytest

import fakes
import autotradebot.brokers.ibkr_adapter as adapter
from autotradebot import secrets_store
from autotradebot.brokers import get_broker
from autotradebot.config import Secrets
from autotradebot.core.enums import Side
from autotradebot.core.models import OrderResult
from autotradebot.engine import TradingEngine
from autotradebot.persistence.db import session_scope
from autotradebot.persistence.models_orm import Trade
from test_engine import _open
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
