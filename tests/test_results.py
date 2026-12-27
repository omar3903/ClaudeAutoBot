"""The Results page: each account's closed trades session by session - before commissions, the commissions
(an estimate, marked, where a broker's were never recorded), after them, as a share of the account, in R,
and the running total - with the simulator's trades and a broker's never added together."""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

import pytest

from autotradebot.core.enums import Side, StrategyKind, Timeframe
from autotradebot.core.models import Account, Play
from autotradebot.persistence.repository import Repository
from autotradebot.research.results import (FeeRate, build_results, costed, dollars_at_risk, estimated_fees, session_of,
                                           session_open, session_rows, totals)
from autotradebot.util import clock

RATE = FeeRate()                                   # $0.005 a share, $1 minimum, 1% of the order's value at most
MON, TUE = dt.date(2026, 9, 14), dt.date(2026, 9, 15)
WEB = Path(__file__).resolve().parents[1] / "autotradebot" / "web" / "js"


def _trade(tid, day, pl, *, venue="ibkr-paper", fees=0.0, qty=1000, entry=50.0, stop=49.0, r=None, strategy="setup_a",
           excluded=False, fills=True, at="19:00"):
    """A closed long of ``qty`` shares entered at ``entry`` that made ``pl`` after the fees on record."""
    exit_price = entry + (pl + fees) / qty
    return {"id": tid, "symbol": "AAA", "strategy": strategy, "broker": venue, "timeframe": "INTRADAY",
            "status": "CLOSED", "side": "LONG", "entry_price": entry, "exit_price": exit_price,
            "initial_stop_price": stop, "quantity": qty, "initial_quantity": qty, "realized_pl": pl, "fees": fees,
            "r_multiple": pl / (abs(entry - stop) * qty) if r is None else r, "exit_time": f"{day}T{at}:00",
            "excluded": excluded,
            "fills": [{"leg": "ENTRY", "quantity": qty, "price": entry, "commission": fees / 2},
                      {"leg": "EXIT", "quantity": qty, "price": exit_price, "commission": fees / 2}] if fills else []}


# ---------------------------------------------------------------- the commission estimate
def test_the_fixed_rate_is_per_share_with_a_minimum_and_a_cap_that_wins_over_it():
    assert RATE.order(1000, 50.0) == 5.0                        # $0.005 a share
    assert RATE.order(100, 50.0) == 1.0                         # ...at least $1 an order
    assert RATE.order(1000, 0.30) == pytest.approx(3.0)         # ...at most 1% of the order's value
    assert RATE.order(10, 2.0) == pytest.approx(0.20)           # the cap wins even over the minimum
    assert RATE.order(0, 50.0) == RATE.order(100, 0.0) == 0.0
    assert RATE.order(-1000, 50.0) == 5.0                       # a short's shares count the same
    assert FeeRate(0.01, 2.0, 0.0).order(100, 1.0) == 2.0       # no cap set: the minimum stands


def test_an_estimate_charges_each_order_on_record():
    whole = _trade("t1", MON, 500.0)
    assert estimated_fees(whole, RATE) == 10.0                  # the entry and one exit, $5 each
    parts = {**whole, "fills": [{"leg": "ENTRY", "quantity": 1000, "price": 50.0},
                                {"leg": "EXIT", "quantity": 100, "price": 51.0},      # a part: the $1 minimum
                                {"leg": "EXIT", "quantity": 900, "price": 50.5}]}
    assert estimated_fees(parts, RATE) == pytest.approx(5.0 + 1.0 + 4.5)
    assert estimated_fees(_trade("t2", MON, 500.0, fills=False), RATE) == 10.0     # no fills on file: an entry, an exit


def test_a_broker_trade_with_no_fee_on_record_gets_an_estimate_and_a_recorded_fee_is_used_as_it_is():
    before = costed(_trade("t1", MON, 500.0), RATE)             # at a broker, booked before commissions
    assert before == {"gross": 500.0, "fees": 0.0, "fees_est": 10.0, "net": 490.0, "risk": 1000.0, "r": 0.49}
    recorded = costed(_trade("t2", MON, 490.0, fees=10.0), RATE)   # its P/L is already after its $10
    assert recorded == {"gross": 500.0, "fees": 10.0, "fees_est": 0.0, "net": 490.0, "risk": 1000.0, "r": 0.49}
    simulated = costed(_trade("t3", MON, 500.0, venue="paper"), RATE)
    assert (simulated["fees_est"], simulated["net"]) == (0.0, 500.0)    # the simulator charged what it charges: nothing
    leg = costed({**_trade("t4", MON, 500.0), "initial_stop_price": None, "stop_price": None, "r_multiple": None}, RATE)
    assert (leg["risk"], leg["r"], leg["net"]) == (0.0, None, 490.0)    # no stop of its own: money, and no R
    assert dollars_at_risk(_trade("t5", MON, 0.0, qty=200, entry=20.0, stop=19.5)) == 100.0


def test_an_order_with_no_fee_on_record_is_estimated_beside_the_one_that_has_its_fee():
    # the entry's $5 is on record, the exit's never came in: the shares were found gone on a later session
    whole = _trade("t1", MON, 995.0, fees=5.0)
    whole["fills"] = [{"leg": "ENTRY", "quantity": 1000, "price": 50.0, "commission": 5.0},
                      {"leg": "EXIT", "quantity": 1000, "price": 51.0, "commission": 0.0}]
    assert costed(whole, RATE) == {"gross": 1000.0, "fees": 5.0, "fees_est": 5.0, "net": 990.0, "risk": 1000.0, "r": 0.99}
    total = build_results([whole], RATE)["venues"][0]["total"]
    assert (total["fees"], total["fees_est"], total["net"], total["estimated"]) == (5.0, 5.0, 990.0, 1)

    parts = {**whole, "fills": [whole["fills"][0], {"leg": "EXIT", "quantity": 100, "price": 51.0, "commission": 0.0},
                                {"leg": "EXIT", "quantity": 900, "price": 51.0, "commission": 0.0}]}
    assert costed(parts, RATE)["fees_est"] == pytest.approx(1.0 + 4.5)          # each part without a fee, by itself
    assert costed({**whole, "broker": "paper"}, RATE)["fees_est"] == 0.0        # the simulator's own fills: nothing
    # a fee kept on the trade and on none of its fills can't be told apart, so it counts as the whole of them
    assert costed({**parts, "fees": 10.0, "fills": [{**f, "commission": 0.0} for f in parts["fills"]]}, RATE)["fees_est"] == 0.0
    assert costed({**whole, "fills": []}, RATE)["fees_est"] == 0.0


# ---------------------------------------------------------------- one row per session
def test_a_session_row_adds_up_its_trades_and_keeps_the_running_total():
    trades = [_trade("t1", MON, 500.0), _trade("t2", MON, -300.0), _trade("t3", TUE, -200.0, fees=10.0)]
    rows = session_rows(trades, RATE, equity_at={MON: 100_000.0, TUE: 50_000.0}.get)
    mon, tue = rows
    assert mon == {"session": "2026-09-14", "trades": 2, "winners": 1, "gross": 200.0, "fees": 0.0, "fees_est": 20.0,
                   "net": 180.0, "r": 0.18, "r_trades": 2, "estimated": 2, "left_out": 0, "left_out_net": 0.0,
                   "equity": 100_000.0, "pct": 0.18, "running": 180.0}
    assert (tue["gross"], tue["fees"], tue["fees_est"], tue["net"], tue["estimated"]) == (-190.0, 10.0, 0.0, -200.0, 0)
    assert (tue["pct"], tue["running"]) == (-0.4, -20.0)

    total = totals(rows)
    assert (total["trades"], total["winners"], total["sessions"], total["up"], total["down"]) == (3, 1, 2, 1, 1)
    assert (total["gross"], total["fees"], total["fees_est"], total["net"], total["estimated"]) == (10.0, 10.0, 20.0, -20.0, 2)
    assert (total["first"], total["last"], total["start_equity"]) == ("2026-09-14", "2026-09-15", 100_000.0)
    assert total["pct"] == -0.02                                # of what the account was worth at the first open
    assert total["pct_a_session"] == pytest.approx(-0.11)       # (+0.18 - 0.40) / 2
    assert total["r_a_trade"] == pytest.approx((0.18 - 0.2) / 3, abs=1e-3)


def test_a_row_has_no_percentage_without_a_reading_of_the_account():
    rows = session_rows([_trade("t1", MON, 500.0)], RATE)
    assert rows[0]["equity"] is None and rows[0]["pct"] is None and totals(rows)["pct"] is None
    assert session_rows([_trade("t1", MON, 500.0)], RATE, equity_at=lambda day: 0.0)[0]["pct"] is None


def test_a_close_booked_on_a_weekend_belongs_to_the_session_before():
    friday = dt.date(2026, 9, 11)
    assert session_of(_trade("t1", dt.date(2026, 9, 12), 1.0)) == friday            # booked on the Saturday
    assert session_of(_trade("t2", friday, 1.0, at="23:30")) == friday              # 19:30 in New York
    assert session_of(_trade("t3", MON, 1.0, at="03:00")) == friday                 # Sunday night in New York
    assert session_of({"exit_time": None}) is None
    assert session_open(MON) == dt.datetime(2026, 9, 14, 13, 30)                    # 09:30 New York, in UTC


def test_the_records_left_out_of_statistics_are_counted_apart_unless_asked_for():
    trades = [_trade("t1", MON, 5000.0, excluded=True), _trade("t2", MON, -300.0), _trade("t3", TUE, 900.0, excluded=True)]
    mon, tue = session_rows(trades, RATE)
    assert (mon["trades"], mon["net"], mon["left_out"], mon["left_out_net"]) == (1, -310.0, 1, 4990.0)
    # a session with nothing but records left out keeps its row, so it is seen to be left out, not missing
    assert (tue["trades"], tue["net"], tue["left_out"], tue["left_out_net"], tue["running"]) == (0, 0.0, 1, 890.0, -310.0)
    total = totals([mon, tue])
    assert (total["trades"], total["sessions"], total["net"], total["left_out"], total["left_out_net"]) == (
        1, 1, -310.0, 2, 5880.0)

    mon, tue = session_rows(trades, RATE, include_left_out=True)
    assert (mon["trades"], mon["net"], mon["left_out"], tue["trades"], tue["running"]) == (2, 4680.0, 0, 1, 5570.0)


# ---------------------------------------------------------------- one account at a time
def test_each_account_is_reported_by_itself_with_the_one_orders_go_to_first():
    trades = [_trade("s1", MON, 100.0, venue="paper"), _trade("s2", MON, 100.0, venue="paper"),
              _trade("s3", TUE, 100.0, venue="paper"), _trade("b1", MON, -400.0), _trade("b2", TUE, 50.0, fees=2.0)]
    equity = {"ibkr-paper": 200_000.0, "paper": 100_000.0}
    out = build_results(trades, RATE, equity_at=lambda venue, day: equity[venue], current="ibkr-paper",
                        labels={"ibkr-paper": "IBKR paper", "paper": "the simulator"}.get,
                        fees_since=dt.date(2026, 9, 15))
    broker, simulator = out["venues"]
    assert (broker["venue"], broker["label"], broker["current"], broker["simulator"]) == (
        "ibkr-paper", "IBKR paper", True, False)
    assert (broker["total"]["trades"], broker["total"]["gross"], broker["total"]["net"]) == (2, -348.0, -360.0)
    assert (broker["total"]["fees"], broker["total"]["fees_est"], broker["total"]["estimated"]) == (2.0, 10.0, 1)
    assert [row["running"] for row in broker["rows"]] == [-410.0, -360.0]
    assert (simulator["venue"], simulator["current"], simulator["simulator"]) == ("paper", False, True)
    assert (simulator["total"]["trades"], simulator["total"]["net"], simulator["total"]["fees_est"]) == (3, 300.0, 0.0)
    assert out["rate"] == {"per_share": 0.005, "minimum": 1.0, "max_pct": 1.0}
    assert (out["fees_since"], out["include_left_out"]) == ("2026-09-15", False)
    # with no account named, the one with the most trades comes first
    assert [v["venue"] for v in build_results(trades, RATE)["venues"]] == ["paper", "ibkr-paper"]
    assert build_results([], RATE)["venues"] == []


# ---------------------------------------------------------------- what the page reads from the database
@pytest.fixture
def own_db(tmp_path):
    from autotradebot.persistence.db import DB

    DB.init(url=f"sqlite:///{(tmp_path / 'results.sqlite').as_posix()}")
    DB.create_all()
    yield Repository()
    DB.engine.dispose()
    DB.init(url=os.environ["DATABASE_URL"])


def _closed(repo, symbol, exit_price, venue, commission=0.0, parts=False):
    play = Play(symbol=symbol, side=Side.LONG, strategy="setup_a", kind=StrategyKind.TECHNICAL,
                timeframe=Timeframe.INTRADAY, entry=100.0, stop=98.0, targets=[104.0, 108.0])
    play.suggested_qty = 400
    repo.record_play(play)
    tid = repo.open_trade(play, 100.0, 400, venue, commission=commission)
    at = dt.datetime.combine(clock.session_date(), dt.time(15, 0), tzinfo=clock.NY)
    if parts:
        repo.reduce_trade(tid, 100, exit_price, commission=commission)
    repo.close_trade(tid, exit_price=exit_price, exit_reason="target", commission=commission, exit_time=at)
    return tid


def test_the_page_is_made_from_the_closed_trades_their_fills_and_the_accounts_value(own_db):
    repo = own_db
    whole = _closed(repo, "AAA", 104.0, "ibkr-paper")
    parted = _closed(repo, "BBB", 99.0, "ibkr-paper", commission=2.0, parts=True)
    _closed(repo, "CCC", 101.0, "paper")
    rows = {t["id"]: t for t in repo.closed_trades_with_fills()}
    # (the exits here are stamped on the latest session, so on a day off they sort before the entry made now)
    assert sorted(f["leg"] for f in rows[whole]["fills"]) == ["ENTRY", "EXIT"]
    assert sorted((f["leg"], f["quantity"], f["commission"]) for f in rows[parted]["fills"]) == [
        ("ENTRY", 400.0, 2.0), ("EXIT", 100.0, 2.0), ("EXIT", 300.0, 2.0)]
    assert rows[parted]["fees"] == 6.0 and rows[parted]["realized_pl"] == -406.0

    day = clock.session_date()
    opened = session_open(day)
    assert repo.equity_at("ibkr-paper", opened) is None                         # no reading of that account at all
    repo.snapshot_account(Account(account_id="DU0000001", equity=200_000.0, cash=200_000.0, buying_power=1.0), "ibkr-paper")
    repo.snapshot_account(Account(account_id="SIM", equity=90_000.0, cash=90_000.0, buying_power=1.0), "paper")
    late = dt.datetime.utcnow() + dt.timedelta(hours=1)
    assert repo.equity_at("ibkr-paper", late) == 200_000.0 and repo.equity_at("paper", late) == 90_000.0
    # none before the moment asked for: the first within the day after stands in
    assert repo.equity_at("ibkr-paper", dt.datetime.utcnow() - dt.timedelta(hours=12)) == 200_000.0
    assert repo.equity_at("ibkr-paper", dt.datetime.utcnow() - dt.timedelta(days=3)) is None

    out = build_results(repo.closed_trades_with_fills(), RATE, current="ibkr-paper",
                        equity_at=lambda venue, d: repo.equity_at(venue, late), fees_since=repo.first_fee_day())
    broker, simulator = out["venues"]
    row = broker["rows"][0]
    # AAA: +1,600 with no fee on record, so an estimate of two $2 orders; BBB: -400 before its $6 on record
    assert (row["session"], row["trades"], row["gross"], row["fees"], row["fees_est"], row["net"]) == (
        day.isoformat(), 2, 1200.0, 6.0, 4.0, 1190.0)
    assert (row["estimated"], row["pct"], row["equity"]) == (1, 0.595, 200_000.0)
    assert (simulator["rows"][0]["net"], simulator["rows"][0]["fees_est"], simulator["rows"][0]["pct"]) == (400.0, 0.0, 0.444)
    assert out["fees_since"] == day.isoformat()                                 # the first fee on record: that session's


def test_two_accounts_at_one_broker_are_never_added_together():
    trades = [{**_trade("t1", MON, -50.0, fees=2.0), "account": "…0001"},
              {**_trade("t2", MON, 7.0, fees=2.0), "account": ""},              # from before the account was kept
              {**_trade("t3", TUE, 5.0, fees=2.0), "account": "…0002"}, _trade("t4", TUE, 1.0, venue="paper")]

    def blocks(**kw):
        out = build_results(trades, RATE, current="ibkr-paper", labels=lambda venue: f"the {venue}", **kw)
        return [(v["label"], v["account"], v["current"], v["total"]["trades"], v["total"]["net"]) for v in out["venues"]]

    # the connected one first, with the record that names none; the simulator's label says no account
    simulator = ("the paper", "", False, 1, 1.0)
    assert blocks(accounts={"ibkr-paper": "…0002"}) == [
        ("the ibkr-paper …0002", "…0002", True, 2, 12.0), ("the ibkr-paper …0001", "…0001", False, 1, -50.0), simulator]
    assert blocks(accounts={"ibkr-paper": "…0001"})[0] == ("the ibkr-paper …0001", "…0001", True, 2, -43.0)
    # none connected since the start: the latest trade's stands in for it
    assert blocks()[0] == ("the ibkr-paper …0002", "…0002", True, 2, 12.0)
    # with one account at the broker its label is as it was
    trades = trades[1:]
    assert blocks() == [("the ibkr-paper", "", True, 2, 12.0), simulator]


def test_the_pl_summary_gives_each_account_its_own_figures(own_db):
    repo = own_db
    _closed(repo, "AAA", 104.0, "ibkr-paper")
    _closed(repo, "BBB", 99.0, "ibkr-paper")
    _closed(repo, "CCC", 101.0, "paper")
    s = repo.pnl_summary(venue="paper")
    assert list(s["by_venue"]) == ["paper", "ibkr-paper"]                       # the account asked for first
    assert s["by_venue"]["paper"] == {"n_closed": 1, "realized_total": 400.0, "win_rate": 100.0, "avg_win": 400.0,
                                      "avg_loss": 0.0, "profit_factor": None, "expectancy": 400.0, "best": 400.0,
                                      "worst": 400.0}
    broker = s["by_venue"]["ibkr-paper"]
    assert (broker["n_closed"], broker["realized_total"], broker["win_rate"], broker["profit_factor"]) == (2, 1200.0, 50.0, 4.0)
    assert (s["n_closed"], s["realized_total"]) == (3, 1600.0)                  # every account's, as before


# ---------------------------------------------------------------- beside a setup's average R
def test_r_per_dollar_risked_can_point_the_other_way_from_the_average_r():
    from autotradebot.research.results import money_record

    # a small trade that won and a big one that lost: +0.2R on average, and money lost
    small = _trade("t1", MON, 90.0, qty=100, entry=50.0, stop=49.0)        # $100 at risk, +0.9R
    big = _trade("t2", TUE, -150.0, qty=300, entry=50.0, stop=49.0)        # $300 at risk, -0.5R
    assert (small["r_multiple"] + big["r_multiple"]) / 2 == pytest.approx(0.2)
    rows = [{"pl": t["realized_pl"], "risk": dollars_at_risk(t), "session": session_of(t)} for t in (small, big)]
    assert money_record(rows) == {"pl": -60.0, "risk": 400.0, "sessions": 2, "r_per_dollar": -0.15, "pl_a_session": -30.0}
    # a record with no stop of its own has money and no risk: in the dollars, not in the R per dollar
    with_leg = money_record([*rows, {"pl": 40.0, "risk": 0.0, "session": TUE}])
    assert (with_leg["pl"], with_leg["r_per_dollar"], with_leg["sessions"], with_leg["pl_a_session"]) == (-20.0, -0.15, 2, -10.0)
    assert money_record([]) == {"pl": 0.0, "risk": 0.0, "sessions": 0, "r_per_dollar": None, "pl_a_session": None}
    assert money_record([{"pl": None, "risk": 0.0, "session": None}])["sessions"] == 0     # a row with no money in it


def test_each_setups_real_trades_carry_their_dollars_a_session_and_r_per_dollar_risked():
    from autotradebot.research.journal import live_records, strategy_table

    trades = [_trade("t1", MON, 90.0, qty=100), _trade("t2", TUE, -150.0, qty=300), _trade("t3", TUE, -30.0, qty=100),
              {"strategy": "pairs", "r_multiple": 0.5}]                    # a pair trade's row: an R and no money
    live = live_records(trades)
    record = live["setup_a"]
    assert (record["trades"], record["expectancy_r"]) == (3, round((0.9 - 0.5 - 0.3) / 3, 3))
    assert (record["pl"], record["risk"], record["sessions"]) == (-90.0, 500.0, 2)
    assert (record["r_per_dollar"], record["pl_a_session"]) == (-0.18, -45.0)          # -90 / 500, -90 / 2 sessions
    assert (live["pairs"]["trades"], live["pairs"]["r_per_dollar"], live["pairs"]["pl_a_session"]) == (1, None, None)

    [row] = [r for r in strategy_table(live, {}, {}, {"setup_a": "Setup A"}) if r["strategy"] == "setup_a"]
    assert (row["live_trades"], row["live_r"], row["live_r_per_dollar"], row["live_pl_a_session"], row["live_sessions"],
            row["live_pl"]) == (3, record["expectancy_r"], -0.18, -45.0, 2, -90.0)


def test_a_replayed_setups_dollars_a_session_are_counted_like_the_real_trades():
    from autotradebot.research.replay import SimTrade, strategy_records
    from autotradebot.research.results import money_record

    # ten trades, two in each of five sessions, in a replay of many more
    days = [dt.date(2026, 8, 3) + dt.timedelta(days=n) for n in range(5)]
    trades = [SimTrade(strategy="setup_a", symbol="AAA", side="LONG", timeframe="INTRADAY",
                       entered_at=f"{day}T10:00:00-04:00", exited_at=f"{day}T{hour}:00:00-04:00", entry=50.0, exit=51.0,
                       r=r, exit_reason="target") for day in days for hour, r in ((11, 3.0), (15, -1.0))]
    record, risk = strategy_records(trades)["setup_a"], 1000.0
    assert (record["trades"], record["total_r"], record["sessions"]) == (10, 10.0, 5)
    real = money_record([{"pl": t.r * risk, "risk": risk, "session": t.exited_at[:10]} for t in trades])
    assert record["total_r"] * risk / record["sessions"] == real["pl_a_session"] == 2000.0
    # the panel's line is worked out from that count, not from every session replayed, traded or not
    line = (WEB / "strategies.js").read_text(encoding="utf-8").split("function dollarsLine(")[1].split("\n}")[0]
    assert "rec.total_r * risk / rec.sessions" in line and 'data-term="pl_a_session"' in line


def test_the_results_page_lists_each_setup_at_an_account_after_commissions():
    trades = [_trade("t1", MON, 90.0, qty=100), _trade("t2", TUE, -150.0, qty=300),
              _trade("t3", TUE, 400.0, strategy="setup_b", fees=4.0), _trade("t4", TUE, 999.0, strategy="setup_b", excluded=True)]
    out = build_results(trades, RATE)["venues"][0]["setups"]
    assert [row["strategy"] for row in out] == ["setup_a", "setup_b"]                 # the most traded first
    a, b = out
    # setup_a: no fee on record, so each order's $1.00 or $1.50 is estimated and comes off: 90-2 and -150-3
    assert (a["trades"], a["winners"], a["estimated"], a["pl"], a["risk"], a["sessions"]) == (2, 1, 2, -65.0, 400.0, 2)
    assert (a["r_per_dollar"], a["pl_a_session"]) == (-0.163, -32.5)                  # -65 / 400, -65 / 2
    assert a["r_a_trade"] == pytest.approx((0.88 - 0.51) / 2, abs=1e-3)
    assert (b["trades"], b["estimated"], b["pl"], b["r_per_dollar"], b["pl_a_session"]) == (1, 0, 400.0, 0.4, 400.0)
    counted_in = build_results(trades, RATE, include_left_out=True)["venues"][0]["setups"]
    assert [(row["strategy"], row["trades"]) for row in counted_in] == [("setup_a", 2), ("setup_b", 2)]


def test_a_review_from_before_the_money_columns_gets_them_only_where_the_trades_still_match():
    from autotradebot.research.journal import with_money

    trades = [_trade("t1", MON, 90.0, qty=100), _trade("t2", TUE, -150.0, qty=300)]
    old = {"strategies": [{"strategy": "setup_a", "live_trades": 2, "live_r": 0.2, "replay_trades": 40},
                          {"strategy": "setup_b", "live_trades": 3, "live_r": 0.1, "replay_trades": 10},
                          {"strategy": "setup_c", "live_trades": 0, "live_r": None, "replay_trades": 5}]}
    a, b, c = with_money(old, trades)["strategies"]
    assert (a["live_trades"], a["live_r"], a["live_r_per_dollar"], a["live_pl_a_session"]) == (2, 0.2, -0.15, -30.0)
    assert "live_pl_a_session" not in b and "live_pl_a_session" not in c      # its trades aren't the ones on record now
    new = {"strategies": [{**a}]}
    assert with_money(new, []) == new                                          # already has them: left as it is


# ---------------------------------------------------------------- the two market yardsticks
def _fund(*candles, start="2026-09-10"):
    """Daily candles of a made-up fund: (open, close) a session, from ``start``."""
    import pandas as pd

    days = pd.bdate_range(start, periods=len(candles), tz="America/New_York")
    return pd.DataFrame({"open": [c[0] for c in candles], "close": [c[1] for c in candles]}, index=days)


def test_the_yardsticks_are_holding_the_fund_and_the_fund_from_each_open_to_its_close():
    from autotradebot.research.results import yardsticks

    # Thu 10th closes at 100; Fri 11th gaps up to 102 and closes at 101; Mon 14th opens at 103 and closes at 105.06
    fund = _fund((99.0, 100.0), (102.0, 101.0), (103.0, 105.06))
    y = yardsticks(fund, dt.date(2026, 9, 11), MON, capital=200_000.0, symbol="FUND")
    assert (y["symbol"], y["first"], y["last"], y["sessions"], y["from_close"]) == ("FUND", "2026-09-11", "2026-09-14", 2, True)
    # holding: from the close before the first session (100) to the last close (105.06)
    assert (y["held_pct"], y["held_pl"]) == (5.06, 10_120.0)
    # each open to its close, the money carried over: 101/102 x 105.06/103 - the gaps up belong to the holder alone
    assert y["day_pct"] == pytest.approx(100 * (101 / 102 * 105.06 / 103 - 1), abs=1e-3)
    assert y["day_pl"] == pytest.approx(200_000 * (101 / 102 * 105.06 / 103 - 1), abs=0.01)
    assert y["capital"] == 200_000.0

    one = yardsticks(fund, MON, MON)                                           # one session, and no capital given
    assert (one["sessions"], one["held_pct"], one["day_pct"]) == (1, round(100 * (105.06 / 101 - 1), 3), 2.0)
    assert one["capital"] is None and one["held_pl"] is None and one["day_pl"] is None
    # the candles start with the first session: holding counts from its open, and says so
    first = yardsticks(fund, dt.date(2026, 9, 10), dt.date(2026, 9, 11))
    assert (first["from_close"], first["held_pct"]) == (False, round(100 * (101 / 99 - 1), 3))
    # the dates are the ones the candles cover; none of them covered is no yardstick
    wide = yardsticks(fund, dt.date(2026, 9, 1), dt.date(2026, 9, 30))
    assert (wide["first"], wide["last"], wide["sessions"]) == ("2026-09-10", "2026-09-14", 3)
    assert yardsticks(fund, dt.date(2026, 10, 1), dt.date(2026, 10, 5)) is None
    assert yardsticks(None, MON, MON) is None and yardsticks(fund, TUE, MON) is None
    gap = _fund((99.0, 100.0), (float("nan"), float("nan")), (103.0, 105.06))   # a candle with no price is skipped
    assert yardsticks(gap, dt.date(2026, 9, 11), MON)["sessions"] == 1


def test_each_account_is_set_beside_the_yardsticks_over_its_own_sessions_and_starting_capital():
    asked = []

    def yardstick(first, last, capital):
        asked.append((first, last, capital))
        return {"held_pct": 1.0, "day_pct": -0.5}

    trades = [_trade("b1", MON, -400.0), _trade("b2", TUE, 50.0), _trade("s1", TUE, 10.0, venue="paper")]
    equity = {("ibkr-paper", MON): 200_000.0, ("ibkr-paper", TUE): 199_000.0, ("paper", TUE): 90_000.0}
    out = build_results(trades, RATE, equity_at=lambda venue, day: equity[venue, day], yardstick=yardstick,
                        current="ibkr-paper")
    assert asked == [(MON, TUE, 200_000.0), (TUE, TUE, 90_000.0)]              # its sessions, and its first open's value
    assert [v["yardstick"] for v in out["venues"]] == [{"held_pct": 1.0, "day_pct": -0.5}] * 2
    assert build_results(trades, RATE)["venues"][0]["yardstick"] is None       # no yardstick asked for
    only_left_out = build_results([_trade("x1", MON, 5.0, excluded=True)], RATE, yardstick=yardstick)
    assert only_left_out["venues"][0]["yardstick"] is None and len(asked) == 2  # no session counted: nothing to compare


def test_the_table_against_the_market_says_that_it_covers_every_session_in_between():
    # the fund's two lines run over every session from the first closed trade to the last, traded in or not
    table = (WEB / "results.js").read_text(encoding="utf-8").split("function marketHTML(")[1].split("\n}")[0]
    assert "from the first closed trade to the last" in table and "same sessions" not in table
    assert "closed a trade in ${traded} of" in table                           # and it says in how many the account did


@pytest.fixture
def engine(tmp_path, own_db):
    import fakes
    from autotradebot.engine import TradingEngine
    from autotradebot.scanner.scanner import BENCHMARK

    (tmp_path / "runtime.json").write_text('{"paper_platform": "simulator"}', encoding="utf-8")
    gateway = fakes.FakeGateway(fakes.SYMBOLS + [BENCHMARK])
    e = TradingEngine(data_dir=tmp_path / "data", runtime_path=tmp_path / "runtime.json",
                      broker_factory=fakes.broker_factory(gateway), port_check=lambda host, p: False,
                      listings=fakes.FakeListings(fakes.SYMBOLS), fundamentals=fakes.NoFundamentals(),
                      init_database=False)
    e._bind()
    yield e
    e.stop()


def test_the_results_the_session_report_and_the_replay_report_all_carry_the_yardsticks(engine, monkeypatch):
    from test_journal import _review

    day = clock.session_date()
    before = clock.prev_trading_day(day)
    import pandas as pd
    fund = pd.DataFrame({"open": [99.0, 102.0], "close": [100.0, 104.04]},
                        index=pd.DatetimeIndex([pd.Timestamp(before), pd.Timestamp(day)]).tz_localize("America/New_York"))
    asked = []
    monkeypatch.setattr(engine.md, "deep_frame", lambda symbol: asked.append(symbol) or fund)

    assert engine.yardstick(day, day, 50_000.0) == {
        "symbol": "SPY", "first": day.isoformat(), "last": day.isoformat(), "sessions": 1, "from_close": True,
        "capital": 50_000.0, "held_pct": 4.04, "held_pl": 2020.0, "day_pct": 2.0, "day_pl": 1000.0}
    assert asked == ["SPY"]
    monkeypatch.setattr(engine.md, "deep_frame", lambda symbol: 1 / 0)          # the candles can't be read
    assert engine.yardstick(day, day) is None                                   # a report goes without, and stands
    monkeypatch.setattr(engine.md, "deep_frame", lambda symbol: fund)

    # the Results page: over the account's own sessions, on what it was worth when the first one opened
    _closed(engine.repo, "AAA", 104.0, "paper")
    from autotradebot.persistence.db import session_scope
    from autotradebot.persistence.models_orm import AccountSnapshot
    with session_scope() as s:                       # what the account was worth an hour before that session opened
        s.add(AccountSnapshot(ts=session_open(day) - dt.timedelta(hours=1), broker="paper", equity=80_000.0))
    [venue] = engine.results()["venues"]
    assert (venue["yardstick"]["first"], venue["yardstick"]["sessions"], venue["yardstick"]["day_pct"]) == (
        day.isoformat(), 1, 2.0)
    assert venue["yardstick"]["capital"] == venue["total"]["start_equity"] == 80_000.0

    # a session's report: worked out as it is read, so a report written before the yardstick has it too
    review = _review(trades=engine.repo.closed_trades_between(day, day), plays=[], bars={}, rolling=[])
    review["session"] = day.isoformat()
    engine.journal.save(review)
    assert "yardstick" not in engine.journal.get(day)
    read = engine.journal_review(day)["yardstick"]
    assert (read["held_pct"], read["day_pct"], read["capital"]) == (4.04, 2.0, 80_000.0)

    # the replay's report: over the sessions it covered, each kind of setup's own window
    assert engine.replay_state()["yardstick"] is None                           # no replay yet
    engine.replay._results = {"ran_at": "2026-01-02T12:00:00+00:00", "last_session": day.isoformat(),
                              "sessions": 1, "swing_sessions": 2}
    market = engine.replay_state()["yardstick"]
    assert (market["INTRADAY"]["sessions"], market["INTRADAY"]["day_pct"]) == (1, 2.0)
    assert (market["SWING"]["sessions"], market["SWING"]["from_close"]) == (2, False)
    assert market["SWING"]["held_pct"] == round(100 * (104.04 / 99.0 - 1), 3)
    # a replay saved before it kept its last session: the session before the day it ran
    engine.replay._results = {"ran_at": dt.datetime.combine(clock.next_trading_day(day), dt.time(12, 0),
                                                            tzinfo=clock.NY).isoformat(), "sessions": 1}
    assert engine.replay_state()["yardstick"]["INTRADAY"]["first"] == day.isoformat()


def test_a_close_booked_on_a_weekend_is_in_the_report_of_the_session_before_it_and_in_no_other(engine):
    repo = engine.repo
    friday = clock.prev_trading_day(clock.session_date() - dt.timedelta(days=7))     # well before the entry made now
    while friday.weekday() != 4:
        friday = clock.prev_trading_day(friday)
    monday = clock.next_trading_day(friday)
    saturday = dt.datetime.combine(friday + dt.timedelta(days=1), dt.time(10, 0), tzinfo=clock.NY)
    play = Play(symbol="AAA", side=Side.LONG, strategy="setup_a", kind=StrategyKind.TECHNICAL, timeframe=Timeframe.SWING,
                entry=100.0, stop=98.0, targets=[104.0])
    repo.record_play(play)
    tid = repo.open_trade(play, 100.0, 10, "paper")
    repo.close_trade(tid, exit_price=104.0, exit_reason="closed-outside", exit_time=saturday)     # found gone, booked late
    stamp = saturday.astimezone(dt.timezone.utc).replace(tzinfo=None)
    repo.create_pair_trade({"id": "pair_1", "pair": "PXA/PXB", "first": "PXA", "second": "PXB", "side": "LONG_SPREAD",
                            "status": "CLOSED", "realized_pl": 50.0, "r_multiple": 0.5, "closed_at": stamp,
                            "created_at": stamp})

    [row] = engine.results()["venues"][0]["rows"]
    assert (row["session"], row["trades"]) == (friday.isoformat(), 1)           # the Results page has it on the Friday
    assert [t["id"] for t in repo.closed_trades_between(friday, friday)] == [tid]       # ...and so have the reports
    assert [t["id"] for t in repo.trades_on(friday)] == [tid]
    assert [r["id"] for r in repo.pair_trades_closed_between(friday, friday)] == ["pair_1"]
    assert not (repo.closed_trades_between(monday, monday) or repo.trades_on(monday)
                or repo.pair_trades_closed_between(monday, monday))
    review = engine.review_session(friday)["review"]
    assert (review["day"]["trades"], review["day"]["realized_pl"], len(review["pairs"])) == (1, 40.0, 1)
    assert engine.review_session(monday)["ok"] is False                         # nothing was traded on the Monday

    # the mark of such a record reaches the same session's row in the Reports list
    engine.set_trade_excluded(tid, True)
    [listed] = engine.journal_state()["days"]
    assert (listed["session"], listed["trades"], listed["left_out"]) == (friday.isoformat(), 0, 1)
