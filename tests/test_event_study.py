"""The event-study bench on made-up stocks: entries after the information, fixed exits, the market
taken out, costs, ranges from whole weeks, and a rule that must be in the ledger before it runs."""

from __future__ import annotations

import dataclasses
import datetime as dt

import numpy as np
import pandas as pd
import pytest

from autotradebot.research import event_study as es
from autotradebot.research import ledger as lg
from autotradebot.util import clock

NY = "America/New_York"
FAST = es.Settings(draws=2000, shuffles=300)
NO_COSTS = dataclasses.replace(FAST, half_spread_bps=0.0, commission_per_share=0.0, commission_min=0.0)


def _sessions(first: dt.date, count: int):
    days, day = [], first
    while len(days) < count:
        if clock.is_trading_day(day):
            days.append(day)
        day += dt.timedelta(days=1)
    return days


def _candles(days, opens, closes):
    opens, closes = np.asarray(opens, float), np.asarray(closes, float)
    index = pd.DatetimeIndex([pd.Timestamp(d, tz=NY) for d in days], name="date")
    return pd.DataFrame({"open": opens, "high": np.maximum(opens, closes), "low": np.minimum(opens, closes),
                         "close": closes, "volume": 1e6}, index=index)


def _at(day: dt.date, clock_time: str) -> pd.Timestamp:
    return pd.Timestamp(f"{day} {clock_time}", tz=NY)


DAYS = _sessions(dt.date(2021, 3, 1), 12)                              # a Monday; no holiday in the twelve
FLAT = _candles(DAYS, [400.0] * 12, [400.0] * 12)
#          session:  0     1     2     3     4     5     6     7     8     9    10    11
AAA = _candles(DAYS, [50, 50.0, 52.0, 53, 54, 55, 56.0, 57, 58, 59, 60, 61],
               [50, 51.0, 52.5, 54, 55, 56, 57.2, 58, 59, 60, 61, 62])


def _events(*rows):
    return pd.DataFrame(rows, columns=["symbol", "known_at", "side", "tag"])


# ---- entries, exits, the market and costs ---------------------------------- #
def test_an_event_is_entered_at_the_next_open_and_never_before_it_was_known():
    events = _events(("AAA", _at(DAYS[1], "16:00"), "long", "at the close"),      # known at D's close: D+1's open
                     ("AAA", _at(DAYS[1], "10:15"), "long", "mid-session"),        # known in the session: not that session
                     ("AAA", _at(DAYS[2], "07:00"), "long", "before the open"),    # known pre-market: that day's open
                     ("AAA", _at(DAYS[1], "09:30"), "long", "at the open"),        # known as it opens: too late for it
                     ("AAA", _at(DAYS[1], "20:00").tz_convert("UTC"), "long", "in the evening"))
    table, dropped = es.outcomes(events, {"AAA": AAA}, FLAT, NO_COSTS)
    assert dropped == {}
    assert set(table["entry_day"]) == {DAYS[2]} and set(table["entry"]) == {52.0}
    opens = [pd.Timestamp(dt.datetime.combine(d, clock.OPEN), tz=NY) for d in table["entry_day"]]
    assert all(known < opened for known, opened in zip(table["known_at"], opens))


def test_exits_are_the_first_third_and_fifth_close_counting_the_entry_session():
    table, _ = es.outcomes(_events(("AAA", _at(DAYS[1], "16:00"), 1, "x")), {"AAA": AAA}, FLAT, NO_COSTS)
    row = table.iloc[0]
    assert (row["exit_day_1"], row["exit_day_3"], row["exit_day_5"]) == (DAYS[2], DAYS[4], DAYS[6])
    assert row["raw_1"] == pytest.approx(52.5 / 52.0 - 1)
    assert row["raw_3"] == pytest.approx(55.0 / 52.0 - 1)
    assert row["raw_5"] == pytest.approx(57.2 / 52.0 - 1)
    assert row["week"] == "2021-03-01" and es.week_of(DAYS[5]) == "2021-03-08"
    short, _ = es.outcomes(_events(("AAA", _at(DAYS[1], "16:00"), "short", "x")), {"AAA": AAA}, FLAT, NO_COSTS)
    assert short.iloc[0]["raw_5"] == pytest.approx(-(57.2 / 52.0 - 1))    # a short makes what the long loses


def test_the_markets_own_move_is_taken_out_on_either_side():
    rising = _candles(DAYS, np.linspace(400, 411, 12), np.linspace(401, 412, 12))
    spy_move = rising["close"].iloc[6] / rising["open"].iloc[2] - 1
    events = _events(("AAA", _at(DAYS[1], "16:00"), 1, "x"), ("AAA", _at(DAYS[1], "16:00"), -1, "x"))
    table, _ = es.outcomes(events, {"AAA": AAA}, rising, NO_COSTS)
    long, short = table.iloc[0], table.iloc[1]
    stock_move = 57.2 / 52.0 - 1
    assert long["market_5"] == pytest.approx(spy_move) and short["market_5"] == pytest.approx(-spy_move)
    assert long["edge_5"] == pytest.approx(stock_move - spy_move)        # a long earns nothing for the market rising
    assert short["edge_5"] == pytest.approx(spy_move - stock_move)       # and a short is not charged for it
    assert long["net_5"] == pytest.approx(stock_move)                    # the market left in, for comparison
    tracker = _candles(DAYS, rising["open"] / 8, rising["close"] / 8)    # a stock that only follows the market
    same, _ = es.outcomes(_events(("BBB", _at(DAYS[1], "16:00"), 1, "x")), {"BBB": tracker}, rising, NO_COSTS)
    assert same.iloc[0]["edge_1"] == pytest.approx(0) and same.iloc[0]["edge_5"] == pytest.approx(0)


def test_costs_are_half_a_spread_and_the_commission_each_way():
    settings = dataclasses.replace(FAST, half_spread_bps=7.0, commission_per_share=0.005, commission_min=1.0,
                                   commission_max_pct=1.0, position_usd=10_000.0)
    assert es.round_trip_cost(100.0, settings) == pytest.approx(2 * (0.0007 + 1.0 / 10_000))     # 100 shares: the $1 floor
    assert es.round_trip_cost(5.0, settings) == pytest.approx(2 * (0.0007 + 10.0 / 10_000))      # 2,000 shares at half a cent
    assert es.round_trip_cost(0.25, settings) == pytest.approx(2 * (0.0007 + 0.01))              # capped at 1% of the order
    table, _ = es.outcomes(_events(("AAA", _at(DAYS[1], "16:00"), 1, "x")), {"AAA": AAA}, FLAT, settings)
    row = table.iloc[0]
    assert row["cost"] == pytest.approx(es.round_trip_cost(52.0, settings))
    assert row["net_5"] == pytest.approx(row["raw_5"] - row["cost"])
    assert row["edge_3"] == pytest.approx(row["raw_3"] - row["market_3"] - row["cost"])


def test_an_event_that_cannot_be_traded_at_every_exit_is_left_out_and_counted():
    gappy = AAA.drop(AAA.index[[3]])                                     # no candle on session 3
    halted = AAA.drop(AAA.index[[8]])                                    # nor on session 8
    events = _events(("AAA", _at(DAYS[1], "16:00"), 1, "fine"),
                     ("AAA", _at(DAYS[7], "16:00"), 1, "runs out"),      # its fifth close is past the last candle
                     ("AAA", _at(DAYS[11], "16:00"), 1, "too late"),     # public after the last open
                     ("BBB", _at(DAYS[2], "16:00"), 1, "no entry"),      # enters on session 3: no candle
                     ("CCC", _at(DAYS[5], "16:00"), 1, "no exit"),       # enters on 6, third close on 8: no candle
                     ("DDD", _at(DAYS[1], "16:00"), 1, "unknown stock"))
    table, dropped = es.outcomes(events, {"AAA": AAA, "BBB": gappy, "CCC": halted}, FLAT, NO_COSTS)
    assert list(table["tag"]) == ["fine"]
    assert dropped == {"the last exit is after the last session": 1, "public after the last session's open": 1,
                       "no candle on the entry session": 2, "no candle on an exit session": 1}
    assert not table.filter(like="edge_").isna().any().any()


def test_the_information_can_be_required_some_minutes_before_the_open():
    events = _events(("AAA", _at(DAYS[2], "09:28"), 1, "x"))
    now, _ = es.outcomes(events, {"AAA": AAA}, FLAT, NO_COSTS)
    later, _ = es.outcomes(events, {"AAA": AAA}, FLAT, dataclasses.replace(NO_COSTS, lead_minutes=5))
    assert now.iloc[0]["entry_day"] == DAYS[2] and later.iloc[0]["entry_day"] == DAYS[3]


def test_events_without_a_time_zone_or_a_side_are_refused():
    with pytest.raises(ValueError):
        es.outcomes(_events(("AAA", pd.Timestamp("2021-03-02 16:00"), 1, "x")), {"AAA": AAA}, FLAT)
    with pytest.raises(ValueError):
        es.outcomes(_events(("AAA", _at(DAYS[1], "16:00"), "up", "x")), {"AAA": AAA}, FLAT)
    with pytest.raises(ValueError):
        es.outcomes(pd.DataFrame({"symbol": ["AAA"]}), {"AAA": AAA}, FLAT)


# ---- averages, ranges and the marks ---------------------------------------- #
def _outcomes(seed, weeks=60, per_week=20, stocks=40, edge=0.0, week_swing=0.0, noise=0.05, tag="news"):
    """A made-up outcomes table: ``edge`` is the true average, ``week_swing`` moves a whole week together."""
    rng = np.random.default_rng(seed)
    monday = dt.date(2021, 1, 4)
    week = np.repeat([(monday + dt.timedelta(weeks=w)).isoformat() for w in range(weeks)], per_week)
    shared = np.repeat(rng.normal(0.0, week_swing, weeks), per_week) if week_swing else 0.0
    value = edge + shared + rng.normal(0.0, noise, weeks * per_week)
    return pd.DataFrame({"symbol": [f"S{n:02d}" for n in rng.integers(0, stocks, weeks * per_week)], "week": week,
                         "tag": tag, "edge_5": value, "net_5": value, "cost": 0.0016})


def test_a_range_comes_from_whole_weeks_so_events_that_move_together_count_for_less():
    apart = es.describe(_outcomes(1, week_swing=0.0), "edge_5", FAST)
    together = es.describe(_outcomes(1, week_swing=0.05), "edge_5", FAST)
    width = lambda d: d["range"][1] - d["range"][0]                      # noqa: E731
    by_trade = 2 * 1.96 * 0.05 / np.sqrt(1200)                           # what 1,200 separate trades would give
    assert width(apart) == pytest.approx(by_trade, rel=0.25)
    assert width(together) > 3 * by_trade                                # 60 weeks, not 1,200 trades
    assert apart["events"] == 1200 and apart["weeks"] == 60
    assert apart["range"][0] < apart["average"] < apart["range"][1]
    assert es.describe(_outcomes(1), "edge_5", FAST) == apart            # seeded: the same answer every time
    assert es.describe(apart and _outcomes(1).iloc[:0], "edge_5", FAST) == {"events": 0}


def test_a_real_gap_is_told_from_luck():
    control = _outcomes(2, edge=0.0, tag="control")
    real = es.compare(_outcomes(3, edge=0.012), control, "edge_5", FAST)
    none = es.compare(_outcomes(4, edge=0.0), control, "edge_5", FAST)
    assert real["gap"] == pytest.approx(0.012, abs=0.005) and real["chance_of_luck"] < 0.01 and real["range"][0] > 0
    assert none["chance_of_luck"] > 0.05 and none["range"][0] < 0 < none["range"][1]
    assert es.compare(control.iloc[:0], control, "edge_5", FAST) == {}


def test_a_broad_edge_passes_every_mark_and_no_edge_fails():
    control = _outcomes(5, edge=-0.0016, tag="control")
    good = es.verdict(pd.concat([_outcomes(6, edge=0.012), control]), es.Decides("news", "control"), FAST)
    assert good["verdict"] == es.PASS and all(good["marks"].values()) and len(good["marks"]) == 4
    assert good["decided_on"] == "edge_5" and good["bar"] == 0.05 and good["gap"]["range"][0] > 0
    flat = es.verdict(pd.concat([_outcomes(7, edge=-0.0016), control]), es.Decides("news", "control"), FAST)
    assert flat["verdict"] == es.FAIL and not flat["marks"]["2 makes money after costs"]


def test_a_group_that_only_beats_a_losing_control_does_not_pass():
    table = pd.concat([_outcomes(8, edge=-0.002), _outcomes(9, edge=-0.014, tag="control")])
    result = es.verdict(table, es.Decides("news", "control"), FAST)
    assert result["marks"]["1 more than luck"] and not result["marks"]["2 makes money after costs"]
    assert result["verdict"] == es.FAIL


def test_an_edge_that_is_one_stock_or_one_week_does_not_pass():
    news = _outcomes(10, edge=-0.002, noise=0.02)
    control = _outcomes(11, edge=-0.004, noise=0.02, tag="control")
    one_stock = news.copy()
    one_stock.loc[one_stock["symbol"] == "S07", "edge_5"] += 0.2         # everything comes from one name
    result = es.verdict(pd.concat([one_stock, control]), es.Decides("news", "control"), FAST)
    assert result["group"]["average"] > 0 and result["without_the_best"]["best_stock"] == "S07"
    assert not result["marks"]["4 not one stock or week"] and result["verdict"] == es.FAIL
    one_week = news.copy()
    one_week.loc[one_week["week"] == "2021-02-01", "edge_5"] += 0.5      # or from one week
    result = es.verdict(pd.concat([one_week, control]), es.Decides("news", "control"), FAST)
    assert result["group"]["average"] > 0 and result["without_the_best"]["best_week"] == "2021-02-01"
    assert not result["marks"]["4 not one stock or week"]


def test_a_tag_that_only_stands_in_for_something_else_fails_the_reshuffle():
    """Big moves keep going here whether or not they carry the tag, and the tag is mostly on big moves."""
    rng = np.random.default_rng(12)
    table = pd.concat([_outcomes(13, per_week=30), _outcomes(14, per_week=30, tag="control")], ignore_index=True)
    big = rng.random(len(table)) < np.where(table["tag"] == "news", 0.8, 0.2)
    table["size"] = np.where(big, "big", "small")
    table["edge_5"] += np.where(big, 0.02, 0.0)
    plain = es.verdict(table, es.Decides("news", "control"), FAST)
    assert plain["verdict"] == es.PASS                                   # without the stratum it looks like an edge
    matched = es.verdict(table, es.Decides("news", "control", strata=("size",)), FAST)
    assert not matched["marks"]["3 not something else"] and matched["verdict"] == es.FAIL
    assert matched["shuffled"]["average"] == pytest.approx(0.012, abs=0.004)     # the gap size alone explains
    table.loc[3, "size"] = None
    with pytest.raises(ValueError):
        es.verdict(table, es.Decides("news", "control", strata=("size",)), FAST)


def test_reshuffling_keeps_each_weeks_count_of_tags():
    news, control = _outcomes(15, weeks=8, per_week=5), _outcomes(16, weeks=8, per_week=9, tag="control")
    news["edge_5"], control["edge_5"] = 1.0, 0.0                         # the gap is then the share dealt to real news
    gaps = es.shuffled_gaps(news, control, "edge_5", (), dataclasses.replace(FAST, shuffles=50))
    assert len(gaps) == 50 and gaps.max() < 1.0 and abs(gaps.mean()) < 0.1
    alone = es.shuffled_gaps(news[news["week"] == "2021-01-04"], control[control["week"] == "2021-01-11"],
                             "edge_5", (), dataclasses.replace(FAST, shuffles=5))
    assert list(alone) == [1.0] * 5                                      # nothing to swap with inside a week


def test_too_few_events_is_cannot_say_and_every_earlier_test_lowers_the_bar():
    control = _outcomes(17, edge=0.0, tag="control")
    small = es.verdict(pd.concat([_outcomes(18, weeks=10, per_week=10, edge=0.03), control]),
                       es.Decides("news", "control"), FAST)
    assert small["verdict"] == es.CANNOT_SAY and not small["enough_events"]
    empty = es.verdict(control, es.Decides("news", "control"), FAST)
    assert empty["verdict"] == es.CANNOT_SAY and empty["note"] == "a group is empty"
    table = pd.concat([_outcomes(19, edge=0.0052), control])
    first = es.verdict(table, es.Decides("news", "control"), FAST, tests=1)
    fortieth = es.verdict(table, es.Decides("news", "control"), FAST, tests=40)
    assert 0.05 / 40 < first["chance_of_luck"] <= 0.05                   # good enough once, not after 40 tries
    assert first["marks"]["1 more than luck"] and not fortieth["marks"]["1 more than luck"]
    assert fortieth["verdict"] == es.FAIL and first["chance_of_luck"] == fortieth["chance_of_luck"]
    assert fortieth["bar"] == pytest.approx(0.05 / 40) and fortieth["tests_on_these_sessions"] == 40


def test_without_a_control_the_group_has_to_beat_zero():
    good = es.verdict(_outcomes(20, edge=0.01), es.Decides("news"), FAST)
    assert good["verdict"] == es.PASS and set(good["marks"]) == {"1 more than luck", "2 makes money after costs",
                                                                 "4 not one stock or week"}
    assert es.verdict(_outcomes(21, edge=0.0), es.Decides("news"), FAST)["verdict"] == es.FAIL
    with pytest.raises(ValueError):
        es.verdict(_outcomes(22), es.Decides("news", horizon=3), FAST)   # no such exit in these outcomes


# ---- the ledger's door ----------------------------------------------------- #
LONG = _sessions(dt.date(2021, 1, 4), 130)
STOCKS = tuple(f"S{n:02d}" for n in range(30))


def _made_up_market(seed=30):
    """Thirty stocks on a random walk; ``news`` events are followed by a rise, ``control`` ones are not."""
    rng = np.random.default_rng(seed)
    spy_close = 400 * np.exp(np.cumsum(rng.normal(0.0003, 0.008, len(LONG))))
    market = _candles(LONG, np.r_[400.0, spy_close[:-1]], spy_close)
    candles, rows = {}, []
    for symbol in STOCKS:
        drift = np.zeros(len(LONG))
        for n in range(3, len(LONG) - 6, 3):
            tag = "news" if rng.random() < 0.5 else "control"
            rows.append((symbol, _at(LONG[n], "16:00"), 1 if rng.random() < 0.5 else -1, tag))
            if tag == "news":
                drift[n + 1:n + 6] += 0.004 * rows[-1][2]
        close = 40 * np.exp(np.cumsum(rng.normal(0.0, 0.01, len(LONG)) + drift))
        candles[symbol] = _candles(LONG, np.r_[40.0, close[:-1]], close)
    return _events(*rows), candles, market


def _rule_file(tmp_path, text="MOVE_IN_ATRS = 2.0\n"):
    path = tmp_path / "made_up_rule.py"
    path.write_text(text, encoding="utf-8")
    return path


def _test(tmp_path, **changes):
    base = dict(question="Do made-up stocks keep going after made-up news?", sources=(_rule_file(tmp_path),),
                first_session=LONG[0], last_session=LONG[-1], stocks=STOCKS,
                decides=es.Decides("news", "control", min_events=100), settings=FAST)
    return es.EventTest(**{**base, **changes})


def test_a_rule_that_is_not_in_the_ledger_is_refused_and_one_that_is_runs_once(tmp_path):
    events, candles, market = _made_up_market()
    ledger, test = lg.Ledger(tmp_path / "ledger.jsonl"), _test(tmp_path)
    with pytest.raises(es.NotRegistered):
        es.run(test, ledger, events, candles, market)
    assert ledger.lines() == []                                          # and nothing was computed or written
    written = es.register(test, ledger, files={"candles": "abc123"}, note="made-up data")
    assert written["rule"] == test.rule() and set(written["code"]) == {"made_up_rule.py", "event_study.py"}
    assert written["settings"]["decides"]["horizon"] == 5 and written["first_session"] == LONG[0].isoformat()
    assert written["stocks"]["count"] == 30 and written["files"] == {"candles": "abc123"}
    line, table = es.run(test, ledger, events, candles, market,
                         side_lines=lambda t: {"longs alone": es.describe(t[(t.side == 1) & (t.tag == "news")], "edge_5", FAST)})
    result = line["result"]
    assert line["kind"] == "result" and line["tests_on_these_sessions"] == 1
    assert result["verdict"] == es.PASS and result["gap"]["gap"] > 0.01 and result["gap"]["range"][0] > 0
    assert result["events_given"] == len(events) and result["events_traded"] == len(table)
    assert set(result["every_exit"]["news"]) == {"1 sessions", "3 sessions", "5 sessions"}
    assert result["every_exit"]["news"]["5 sessions"]["before_costs"] > result["every_exit"]["news"]["5 sessions"]["average"]
    assert result["reported, deciding nothing"]["longs alone"]["events"] > 0
    assert ledger.tests()[0]["result"]["verdict"] == es.PASS
    with pytest.raises(es.AlreadyRun):
        es.run(test, ledger, events, candles, market)
    assert len(ledger.lines()) == 2


def test_a_rule_changed_after_it_was_written_down_is_a_rule_the_ledger_has_not_seen(tmp_path):
    events, candles, market = _made_up_market()
    ledger, test = lg.Ledger(tmp_path / "ledger.jsonl"), _test(tmp_path)
    es.register(test, ledger)
    cheaper = dataclasses.replace(FAST, half_spread_bps=1.0)
    for changed in (_test(tmp_path, settings=cheaper),                                   # kinder costs
                    _test(tmp_path, decides=es.Decides("news", "control", horizon=3, min_events=100)),   # another exit
                    _test(tmp_path, last_session=LONG[-20]),                              # other sessions
                    _test(tmp_path, stocks=STOCKS[:20])):                                 # fewer stocks
        with pytest.raises(es.NotRegistered):
            es.run(changed, ledger, events, candles, market)
    _rule_file(tmp_path, "MOVE_IN_ATRS = 2.5\n")                                          # the rule's own code edited
    with pytest.raises(es.NotRegistered):
        es.run(test, ledger, events, candles, market)
    _rule_file(tmp_path)                                                                  # put back: it runs
    assert es.run(test, ledger, events, candles, market)[0]["kind"] == "result"
    second = es.register(_test(tmp_path, settings=cheaper), ledger)
    assert second["tests_on_these_sessions"] == 2                                         # the retry is counted


def test_no_price_after_the_last_session_is_read_and_no_stock_outside_the_test(tmp_path):
    events, candles, market = _made_up_market()
    cut = LONG[80]
    ledger, test = lg.Ledger(tmp_path / "ledger.jsonl"), _test(tmp_path, last_session=cut)
    es.register(test, ledger)
    spoiled = {s: f.copy() for s, f in candles.items()}
    for frame in spoiled.values():
        frame.loc[frame.index > pd.Timestamp(cut, tz=NY), ["open", "close"]] = 1e9        # the future, made absurd
    line, table = es.run(test, ledger, events, spoiled, market)
    assert max(table["exit_day_5"]) <= cut and table["edge_5"].abs().max() < 1.0
    assert line["result"]["left_out"]["the last exit is after the last session"] > 0

    other = lg.Ledger(tmp_path / "other.jsonl")
    es.register(test, other)
    stranger = pd.concat([events, _events(("ZZZ", _at(LONG[5], "16:00"), 1, "news"))])
    with pytest.raises(lg.LedgerError):
        es.run(test, other, stranger, candles, market)
    late = _test(tmp_path, first_session=LONG[40], last_session=cut)
    es.register(late, other)
    with pytest.raises(lg.LedgerError):
        es.run(late, other, events, candles, market)                     # events entered before its first session
    with pytest.raises(lg.LedgerError):
        es.run(test, other, events[events["tag"] == "control"], candles, market)          # a group with no events
    assert [x["kind"] for x in other.lines()] == ["rule", "rule"]        # refusals write nothing


def test_daily_candles_are_read_from_disk_by_symbol(tmp_path):
    AAA.to_pickle(tmp_path / "AAA.pkl")
    frames = es.daily_candles(tmp_path, ["AAA", "BBB"])
    assert list(frames) == ["AAA"] and frames["AAA"]["close"].iloc[-1] == 62.0
