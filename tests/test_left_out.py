"""A trade record marked as left out of statistics: it stays on file and in the lists, and counts toward no
record and no average - the P/L summary, a setup's real-trade record, the evidence weight and the odds made
from it, the session's review, the training set. Today's P/L and the day-trade count still count it."""

from __future__ import annotations

import datetime as dt
import os

import pytest

import fakes
from test_journal import DAY, _review, _trade
from autotradebot.core.enums import Side, StrategyKind, Timeframe
from autotradebot.core.models import Play
from autotradebot.engine import TradingEngine
from autotradebot.persistence.repository import Repository
from autotradebot.research.dataset import live_rows
from autotradebot.research.journal import closed_stats, counted, live_records, without_left_out
from autotradebot.research.weights import evidence_multiplier, pooled_odds
from autotradebot.scanner.scanner import BENCHMARK
from autotradebot.util import clock


@pytest.fixture
def own_db(tmp_path):
    """A database of its own, so the figures counted are this test's trades and no other's."""
    from autotradebot.persistence.db import DB

    DB.init(url=f"sqlite:///{(tmp_path / 'left-out.sqlite').as_posix()}")
    DB.create_all()
    yield Repository()
    DB.engine.dispose()
    DB.init(url=os.environ["DATABASE_URL"])


def _closed(repo, symbol, exit_price, strategy="setup_a", venue="paper", qty=10):
    play = Play(symbol=symbol, side=Side.LONG, strategy=strategy, kind=StrategyKind.TECHNICAL,
                timeframe=Timeframe.INTRADAY, entry=100.0, stop=98.0, targets=[104.0])
    play.suggested_qty = qty
    repo.record_play(play)
    tid = repo.open_trade(play, 100.0, qty, venue, entry_context={"schema": 1})
    # closed during the latest session, whatever day the tests run on (a weekend, a holiday)
    repo.close_trade(tid, exit_price=exit_price, exit_reason="target",
                     exit_time=dt.datetime.combine(clock.session_date(), dt.time(15, 0), tzinfo=clock.NY))
    return tid


# ---------------------------------------------------------------- the mark itself
def test_a_record_is_marked_by_its_switch_only_and_keeps_everything_else(own_db):
    repo = own_db
    tid = _closed(repo, "AAA", 104.0)
    before = repo.get_trade(tid)
    assert before["excluded"] is False and before["excluded_note"] == ""       # nothing marks a record by itself
    assert repo.excluded_trades() == []

    marked = repo.set_trade_excluded(tid, True, "  a fault in the order handling  ")
    assert marked["excluded"] is True and marked["excluded_note"] == "a fault in the order handling"
    kept = ("realized_pl", "r_multiple", "exit_price", "entry_price", "quantity", "status", "exit_reason")
    assert {k: marked[k] for k in kept} == {k: before[k] for k in kept}
    assert len(repo.trade_record(tid)["fills"]) == 2                           # its fills stay on file
    assert [t["id"] for t in repo.excluded_trades()] == [tid]

    again = repo.set_trade_excluded(tid, False, "ignored once it counts again")
    assert again["excluded"] is False and again["excluded_note"] == ""
    assert repo.set_trade_excluded("trd_missing", True) is None


def test_the_pl_summary_leaves_the_marked_records_out_of_its_statistics_and_says_how_many(own_db):
    repo = own_db
    won = _closed(repo, "AAA", 104.0)            # +40
    _closed(repo, "BBB", 99.0)                   # -10
    whole = repo.pnl_summary()
    assert (whole["n_closed"], whole["realized_total"], whole["win_rate"]) == (2, 30.0, 50.0)
    assert whole["left_out"] == {"trades": 0, "realized_pl": 0.0}

    repo.set_trade_excluded(won, True)
    s = repo.pnl_summary()
    assert (s["n_closed"], s["realized_total"], s["win_rate"], s["best"]) == (1, -10.0, 0.0, -10.0)
    assert s["by_type"]["INTRADAY"] == {"closed": 1, "profit": 0, "loss": 1, "even": 0}
    assert s["left_out"] == {"trades": 1, "realized_pl": 40.0}
    # the account's money today is every record's: a mark doesn't hide a trade from today's P/L
    assert s["realized_today"] == whole["realized_today"] == 30.0
    assert repo.count_day_trades(5) == 2                                       # nor from the day-trade count

    repo.set_trade_excluded(won, False)
    assert repo.pnl_summary() == whole


def test_the_trades_by_type_and_the_records_left_out_are_the_accounts_own(own_db):
    repo = own_db
    for i in range(3):
        _closed(repo, f"BRK{i}", 104.0, venue="ibkr-paper")
    simulated = [_closed(repo, f"SIM{i}", 99.0) for i in range(5)]
    s = repo.pnl_summary(venue="ibkr-paper")
    assert s["by_venue"]["ibkr-paper"]["n_closed"] == 3
    assert s["by_type"]["INTRADAY"] == {"closed": 3, "profit": 3, "loss": 0, "even": 0}      # not the simulator's five

    repo.set_trade_excluded(simulated[0], True)
    assert repo.pnl_summary(venue="ibkr-paper")["left_out"] == {"trades": 0, "realized_pl": 0.0}
    here = repo.pnl_summary(venue="paper")
    assert here["left_out"] == {"trades": 1, "realized_pl": -10.0}
    assert here["by_type"]["INTRADAY"]["closed"] == here["by_venue"]["paper"]["n_closed"] == 4
    every = repo.pnl_summary()                                                  # no account asked for: all of them
    assert (every["by_type"]["INTRADAY"]["closed"], every["left_out"]["trades"]) == (7, 1)


# ---------------------------------------------------------------- the records made from the trades
def test_a_marked_trade_is_in_no_real_trade_record_weight_or_odds():
    trades = [_trade("a1", 3.0), _trade("a2", 3.0), _trade("a3", -1.0), _trade("a4", -1.0)]
    replay = {"trades": 20, "expectancy_r": 0.0, "win_rate": 0.4}
    whole = live_records(trades)["s"]
    assert (whole["trades"], whole["expectancy_r"], whole["win_rate"]) == (4, 1.0, 0.5)

    marked = [{**t, "excluded": t["id"] in ("a1", "a2")} for t in trades]
    assert [t["id"] for t in counted(marked)] == ["a3", "a4"]
    left = live_records(marked)["s"]
    assert (left["trades"], left["expectancy_r"], left["win_rate"], left["r"]) == (2, -1.0, 0.0, [-1.0, -1.0])
    # what is made from the record follows: the evidence weight and the odds the plays state
    assert evidence_multiplier(replay, whole).multiplier > 1.0 > evidence_multiplier(replay, left).multiplier
    assert pooled_odds(replay, whole)["win_rate"] > pooled_odds(replay, left)["win_rate"]
    assert live_records([{**t, "excluded": True} for t in trades]) == {}        # none left: no record at all


def test_the_training_set_leaves_the_marked_trades_out():
    row = {"id": "t1", "status": "CLOSED", "entry_context": {"schema": 1}, "r_multiple": 1.0, "symbol": "AAA",
           "strategy": "s", "timeframe": "INTRADAY", "side": "LONG"}
    assert [r["id"] for r in live_rows([row, {**row, "id": "t2", "excluded": True}])] == ["t1"]


# ---------------------------------------------------------------- the session's review
def test_a_review_lists_a_marked_trade_and_counts_it_in_none_of_its_figures():
    plain = _review()
    assert plain["day"]["left_out"] == 0 and plain["left_out"] == {"day": 0, "window": 0}
    assert not any(t["excluded"] for t in plain["trades"])

    trades = [{**t, "excluded": t["id"] == "t3"} for t in _review.__globals__["TRADES"]]      # t3 made +2R
    review = _review(trades=trades, rolling=trades)
    assert [t["id"] for t in review["trades"] if t["excluded"]] == ["t3"]       # still listed, with its mark
    day = review["day"]
    assert (day["trades"], day["total_r"], day["realized_pl"], day["left_out"]) == (3, -3.0, -30.0, 1)
    assert review["strategies"][0]["live_trades"] == 3 and review["strategies"][0]["live_r"] == -1.0
    assert review["left_out"] == {"day": 1, "window": 1}
    assert any("left out of statistics" in line for line in review["lessons"])
    assert closed_stats(review["trades"])["trades"] == 3


def test_a_review_written_before_a_mark_reads_without_the_marked_record_and_with_it_again_once_lifted():
    trades = list(_review.__globals__["TRADES"])
    written = _review()                                              # nothing was marked when it was written
    assert without_left_out(written, [], trades) == written          # and nothing is now: it reads as written

    marked = [{**t, "excluded": t["id"] == "t3"} for t in trades]
    read = without_left_out(written, ["t3"], marked)
    assert (read["day"]["trades"], read["day"]["total_r"], read["day"]["left_out"]) == (3, -3.0, 1)
    assert read["day"]["opened"] == written["day"]["opened"]         # what isn't made from the closed trades stays
    assert [t["id"] for t in read["trades"] if t["excluded"]] == ["t3"]
    row = read["strategies"][0]
    assert (row["live_trades"], row["live_r"], row["replay_trades"], row["evidence_weight"]) == (3, -1.0, 40, 0.9)
    assert read["left_out"] == {"day": 1, "window": 1, "recounted": True}
    # the sentence made from the closed trades is written again; the others stand as they were written
    assert "1 closed trade of this session is marked as left out" in read["lessons"][0] and "counted again" in read["lessons"][0]
    assert read["lessons"][1].startswith("3 trades closed: -3.00R in all") and written["lessons"][0].startswith("4 trades closed")
    assert read["lessons"][2:] == written["lessons"][1:]
    assert written["day"]["trades"] == 4 and "excluded" in written["trades"][0]       # the stored review is untouched

    # written with the mark, read with the same mark: as written, with no word of a recount
    built = _review(trades=marked, rolling=marked)
    assert without_left_out(built, ["t3"], marked) == built
    # ...and read after the mark was lifted: it counts again
    lifted = without_left_out(built, [], trades)
    assert (lifted["day"]["trades"], lifted["day"]["total_r"], lifted["day"]["left_out"]) == (4, -1.0, 0)
    assert lifted["strategies"][0]["live_trades"] == 4 and not any(t["excluded"] for t in lifted["trades"])
    assert lifted["lessons"][1].startswith("4 trades closed: -1.00R in all")
    assert sum("left out of statistics" in line for line in lifted["lessons"]) == 1     # only the note that they changed


def test_a_mark_on_another_sessions_trade_recounts_only_the_setups_table():
    trades = list(_review.__globals__["TRADES"])
    earlier = {**_trade("t0", 5.0), "exit_time": "2026-09-08T14:30:00", "excluded": True}     # in the rolling sessions
    written = _review(rolling=[_trade("t0", 5.0), *trades])
    assert written["strategies"][0]["live_trades"] == 5
    read = without_left_out(written, ["t0"], [earlier, *trades])
    assert read["day"] == {**written["day"]} and read["strategies"][0]["live_trades"] == 4
    assert read["left_out"] == {"day": 0, "window": 1, "recounted": True}


# ---------------------------------------------------------------- the engine's switch
@pytest.fixture
def engine(tmp_path, own_db):
    (tmp_path / "runtime.json").write_text('{"paper_platform": "simulator"}', encoding="utf-8")
    gateway = fakes.FakeGateway(fakes.SYMBOLS + [BENCHMARK])
    e = TradingEngine(data_dir=tmp_path / "data", runtime_path=tmp_path / "runtime.json",
                      broker_factory=fakes.broker_factory(gateway), port_check=lambda host, p: False,
                      listings=fakes.FakeListings(fakes.SYMBOLS), fundamentals=fakes.NoFundamentals(),
                      init_database=False)
    e._bind()
    yield e
    e.stop()


def test_the_switch_takes_a_record_out_of_its_setups_real_trades_at_once(engine):
    won, lost = _closed(engine.repo, "AAA", 104.0), _closed(engine.repo, "BBB", 99.0)
    assert engine.live_stats()["setup_a"]["trades"] == 2

    out = engine.set_trade_excluded(won, True, "a test order")
    assert out["ok"] and out["excluded"] is True and "left out of statistics" in out["note"]
    stats = engine.live_stats()["setup_a"]                                      # read again, not from the 5-minute copy
    assert (stats["trades"], stats["expectancy_r"]) == (1, -0.5)
    assert engine.pnl_summary()["left_out"]["trades"] == 1
    assert engine.trade_record(won)["trade"]["excluded_note"] == "a test order"

    assert engine.set_trade_excluded(won, False)["ok"]
    assert engine.live_stats()["setup_a"]["trades"] == 2
    assert engine.set_trade_excluded("trd_missing", True) == {
        "ok": False, "reason": "trade record not found (it may have been removed)"}
    engine.quit_state = {"closing": True}                                        # quitting: nothing but exits may change
    engine._positions_here = lambda: []
    assert engine.set_trade_excluded(lost, True)["ok"] is False
    assert engine.repo.get_trade(lost)["excluded"] is False


def test_the_reports_page_reads_a_stored_review_with_the_marks_as_they_stand(engine):
    won, lost = _closed(engine.repo, "AAA", 104.0), _closed(engine.repo, "BBB", 99.0)
    day = clock.session_date()                                                  # the session the exits were booked on
    review = _review(trades=engine.repo.closed_trades_between(day, day), plays=[], bars={},
                     rolling=engine.repo.closed_trades_between(day, day))
    review["session"] = day.isoformat()
    engine.journal.save(review)
    listed = engine.journal_state()["days"][0]
    assert (listed["trades"], listed["total_r"], listed["realized_pl"]) == (2, 1.5, 30.0) and "left_out" not in listed
    assert engine.journal_review(day)["lessons"] == review["lessons"]           # as written: nothing is marked

    engine.set_trade_excluded(won, True)
    listed = engine.journal_state()["days"][0]
    assert (listed["trades"], listed["total_r"], listed["realized_pl"], listed["left_out"]) == (1, -0.5, -10.0, 1)
    read = engine.journal_review(day)
    assert (read["day"]["trades"], read["day"]["realized_pl"], read["day"]["left_out"]) == (1, -10.0, 1)
    assert [t["id"] for t in read["trades"] if t["excluded"]] == [won]
    assert [(r["strategy"], r["live_trades"], r["live_r"]) for r in read["strategies"]
            if r["strategy"] == "setup_a"] == [("setup_a", 1, -0.5)]
    assert engine.journal.get(day)["day"]["trades"] == 2                         # the stored review is as it was written

    engine.set_trade_excluded(won, False)
    assert engine.journal_state()["days"][0]["trades"] == 2
    assert engine.journal_review(day)["day"]["trades"] == 2
