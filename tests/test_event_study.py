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


def test_the_commission_is_worked_out_on_the_price_people_saw_when_the_candles_are_on_a_later_splits_scale():
    """A stock that was 60 cents and has since put thirty shares into one: its candle says 18 dollars."""
    settings = es.Settings()
    split = _candles(DAYS, [18.0] * 12, [18.0] * 12)
    events = _events(("AAA", _at(DAYS[1], "16:00"), 1, "x"), ("AAA", _at(DAYS[1], "16:00"), 1, "x"))
    events["price_then"] = [0.60, None]                                  # blank: the candle's own price
    table, _ = es.outcomes(events, {"AAA": split}, FLAT, settings)
    seen, blank = table.iloc[0], table.iloc[1]
    assert seen["entry"] == blank["entry"] == 18.0                       # what the trade made is the same on either scale
    assert seen["cost"] == pytest.approx(2 * (0.0007 + (10_000 / 0.60) * 0.005 / 10_000))       # 1.8% there and back
    assert blank["cost"] == es.round_trip_cost(18.0, settings) < 0.0021
    assert seen["edge_5"] == pytest.approx(-seen["cost"])
    events["price_then"] = [0.60, 0.0]
    with pytest.raises(ValueError, match="price_then"):
        es.outcomes(events, {"AAA": split}, FLAT, settings)


def test_an_event_that_cannot_be_entered_is_left_out_and_counted_by_group_and_reason():
    gappy = AAA.drop(AAA.index[[3]])                                     # no candle on session 3
    events = _events(("AAA", _at(DAYS[1], "16:00"), 1, "fine"),
                     ("AAA", _at(DAYS[7], "16:00"), 1, "runs out"),      # its fifth close is past the last candle
                     ("AAA", _at(DAYS[11], "16:00"), 1, "too late"),     # public after the last open
                     ("BBB", _at(DAYS[2], "16:00"), 1, "no entry"),      # enters on session 3: no candle
                     ("DDD", _at(DAYS[1], "16:00"), 1, "no entry"),      # no candles at all
                     ("DDD", _at(DAYS[1], "16:00"), 1, "fine"))
    table, dropped = es.outcomes(events, {"AAA": AAA, "BBB": gappy}, FLAT, NO_COSTS)
    assert list(table["tag"]) == ["fine"] and list(table["exit_moved"]) == [""]
    assert dropped == {"runs out": {"the last exit is after the last session": 1},
                       "too late": {"public after the last session's open": 1},
                       "no entry": {"no candle on the entry session": 2}, "fine": {"no candle on the entry session": 1}}
    assert not table.filter(like="edge_").isna().any().any()


def test_news_older_than_the_markets_candles_is_not_entered_on_the_first_of_them():
    events = _events(("AAA", _at(dt.date(2019, 5, 6), "16:05"), 1, "old"),            # two years before the candles begin
                     ("AAA", _at(DAYS[0], "08:00"), 1, "old"),                        # how old can't be told either
                     ("AAA", _at(DAYS[0], "16:05"), 1, "fresh"))
    table, dropped = es.outcomes(events, {"AAA": AAA}, FLAT, NO_COSTS)
    assert list(table["tag"]) == ["fresh"] and table.iloc[0]["entry_day"] == DAYS[1]
    assert dropped == {"old": {"public before the first session on file": 2}}


def test_a_hole_in_the_markets_candles_does_not_enter_a_trade_a_week_late():
    days = [d for d in _sessions(dt.date(2021, 3, 1), 33) if d != dt.date(2021, 4, 2)]     # Good Friday is no session
    market, stock = _candles(days, [400.0] * 32, [400.0] * 32), _candles(days, [50.0] * 32, [51.0] * 32)
    events = _events(("AAA", _at(days[3], "16:05"), 1, "in the hole"),    # a Thursday, and the next four are missing
                     ("AAA", _at(dt.date(2021, 4, 1), "10:00"), 1, "a long weekend"))      # from Thursday to Monday
    table, dropped = es.outcomes(events, {"AAA": stock}, market.drop(market.index[4:8]), NO_COSTS)
    assert list(table["entry_day"]) == [dt.date(2021, 4, 5)]
    assert dropped == {"in the hole": {"no session on file within five days of it": 1}}


def test_a_trade_that_was_entered_is_kept_whatever_happens_to_the_stock_afterwards():
    rising = _candles(DAYS, np.linspace(400, 411, 12), np.linspace(401, 412, 12))
    taken_over = AAA.iloc[:4]                                            # its candles end on session 3
    halted = AAA.drop(AAA.index[[8]])                                    # no candle on session 8, and trading again on 9
    events = _events(("BBB", _at(DAYS[1], "16:00"), 1, "taken over"),    # enters on 2: exits due on 2, 4 and 6
                     ("CCC", _at(DAYS[5], "16:00"), 1, "halted"),        # enters on 6: exits due on 6, 8 and 10
                     ("BBB", _at(DAYS[2], "16:00"), 1, "last day"))      # enters on 3, the last day it trades
    table, dropped = es.outcomes(events, {"BBB": taken_over, "CCC": halted}, rising, NO_COSTS)
    gone, back, last = (row for _, row in table.iterrows())
    assert dropped == {} and list(table["exit_moved"]) == ["ended early", "left late", "ended early"]
    assert gone["raw_1"] == pytest.approx(52.5 / 52.0 - 1)
    assert gone["raw_3"] == gone["raw_5"] == pytest.approx(54.0 / 52.0 - 1)              # left at its last close
    assert gone["exit_day_3"] == gone["exit_day_5"] == DAYS[3]
    assert gone["market_5"] == pytest.approx(rising["close"].iloc[3] / rising["open"].iloc[2] - 1)  # SPY to that day
    assert back["raw_3"] == pytest.approx(60.0 / 56.0 - 1) and back["exit_day_3"] == DAYS[9]    # the first chance to leave
    assert back["raw_5"] == pytest.approx(61.0 / 56.0 - 1) and back["exit_day_5"] == DAYS[10]
    assert last["raw_5"] == pytest.approx(54.0 / 53.0 - 1)


def test_the_information_can_be_required_some_minutes_before_the_open():
    events = _events(("AAA", _at(DAYS[2], "09:28"), 1, "x"))
    now, _ = es.outcomes(events, {"AAA": AAA}, FLAT, NO_COSTS)
    later, _ = es.outcomes(events, {"AAA": AAA}, FLAT, dataclasses.replace(NO_COSTS, lead_minutes=5))
    assert now.iloc[0]["entry_day"] == DAYS[2] and later.iloc[0]["entry_day"] == DAYS[3]


def test_a_time_that_may_be_hours_early_is_kept_out_by_the_lead_and_the_lead_cannot_be_negative():
    listed = _events(("AAA", _at(DAYS[2], "08:00"), 1, "x"))             # really public at 13:00, listed five hours early
    believed, _ = es.outcomes(listed, {"AAA": AAA}, FLAT, NO_COSTS)
    assert believed.iloc[0]["entry_day"] == DAYS[2]                      # before the news: the bench can't know
    careful, _ = es.outcomes(listed, {"AAA": AAA}, FLAT, dataclasses.replace(NO_COSTS, lead_minutes=300))
    assert careful.iloc[0]["entry_day"] == DAYS[3]
    after_the_close = _events(("AAA", _at(DAYS[2], "16:05"), 1, "x"))
    with pytest.raises(ValueError, match="lead_minutes"):                # it would enter at 09:30 on news from 16:05
        es.outcomes(after_the_close, {"AAA": AAA}, FLAT, dataclasses.replace(NO_COSTS, lead_minutes=-600))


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


def _held_five_sessions(rng, weeks, count, shared):
    """Made-up trades with no edge, entered on any day of ``weeks`` weeks and held five sessions. Part of what they
    make (``shared``, as a share of its variance) is the group's own daily swing, so a trade that is still open on
    Monday has days in common with the ones entered that week. Returns each trade's week and what it made."""
    swing = rng.normal(0.0, 0.09 * np.sqrt(shared / 5), weeks * 5 + 4)
    held = np.convolve(swing, np.ones(5), mode="valid")                   # the five sessions from each entry day on
    day = rng.integers(0, weeks * 5, count)
    return day // 5, held[day] + rng.normal(0.0, 0.09 * np.sqrt(1 - shared), count)


@pytest.mark.parametrize("weeks, shared", [(139, 0.25), (139, 0.0), (40, 0.05), (40, 0.0)])
def test_trades_that_are_still_open_the_next_week_do_not_make_the_range_too_narrow(weeks, shared):
    """Weeks drawn one by one, as if they had nothing in common, gave about 0.84 of the true spread in the first of
    these, and runs of weeks without the widening for a short calendar about 0.91 in the third."""
    rng, count = np.random.default_rng(40), 25 * weeks
    true = np.std([_held_five_sessions(rng, weeks, count, shared)[1].mean() for _ in range(3000)])
    settings = dataclasses.replace(FAST, draws=500)
    names = [(dt.date(2021, 1, 4) + dt.timedelta(weeks=w)).isoformat() for w in range(weeks)]
    seen = []
    for _ in range(80):
        week, made = _held_five_sessions(rng, weeks, count, shared)
        table = pd.DataFrame({"symbol": "S00", "week": np.array(names)[week], "edge_5": made})
        low, high = es.describe(table, "edge_5", settings)["range"]
        seen.append((high - low) / (2 * 1.96))
    assert 0.93 * true <= np.mean(seen) <= 1.07 * true


def test_weeks_without_an_event_stay_in_the_calendar():
    """Two bunches of events a year apart are not neighbours, and a run of weeks may well hold no event at all."""
    early = _outcomes(23, weeks=6, per_week=10, edge=0.05, noise=0.001)
    late = _outcomes(24, weeks=6, per_week=10, edge=0.0, noise=0.001)
    late["week"] = [(dt.date.fromisoformat(w) + dt.timedelta(weeks=52)).isoformat() for w in late["week"]]
    draws = es._resampled([pd.concat([early, late]), early], "edge_5", FAST)
    assert np.isnan(draws[:, 1]).any()                                   # some draws met no week of the early bunch
    low, high = es._range(draws[:, 0])
    assert low < 0.005 and high > 0.045                                  # one bunch alone is a likely draw
    one_week = es.describe(early[early["week"] == "2021-01-04"], "edge_5", FAST)
    assert np.isnan(one_week["range"]).all() and one_week["chance_of_luck"] == 1.0     # one week has no spread


def test_too_few_weeks_is_cannot_say_however_many_events_they_hold():
    crowded = pd.concat([_outcomes(25, weeks=30, per_week=40, edge=0.03), _outcomes(26, weeks=60, tag="control")])
    result = es.verdict(crowded, es.Decides("news", "control"), FAST)
    assert result["verdict"] == es.CANNOT_SAY and result["group"]["weeks"] == 30 and result["enough_events"]
    assert "30 weeks" in result["note"] and all(result["marks"].values())
    assert es.verdict(crowded, es.Decides("news", "control", min_weeks=30), FAST)["verdict"] == es.PASS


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
    table = pd.concat([_outcomes(19, edge=0.006), control])
    first = es.verdict(table, es.Decides("news", "control"), FAST, tests=1)
    fortieth = es.verdict(table, es.Decides("news", "control"), FAST, tests=40)
    assert 0.05 / 40 < first["chance_of_luck"] <= 0.05                   # good enough once, not after 40 tries
    assert first["marks"]["1 more than luck"] and not fortieth["marks"]["1 more than luck"]
    assert fortieth["verdict"] == es.FAIL                                # the same luck, from more resamples
    assert fortieth["chance_of_luck"] == pytest.approx(first["chance_of_luck"], abs=0.01)
    assert fortieth["bar"] == pytest.approx(0.05 / 40) and fortieth["tests_on_these_sessions"] == 40


@pytest.mark.parametrize("tests", [1, 501, 1201])
def test_a_plain_edge_can_pass_however_many_tests_came_before(tests):
    """2,000 resamples can't report a chance of luck under 1 in 2,001, which is above the bar from the 101st test on."""
    table = pd.concat([_outcomes(27, edge=0.05), _outcomes(28, edge=0.0, tag="control")])
    result = es.verdict(table, es.Decides("news", "control"), FAST, tests=tests)
    assert result["verdict"] == es.PASS and result["chance_of_luck"] <= result["bar"] == 0.05 / tests
    assert result["resamples"] >= 20 / result["bar"] and result["resamples"] >= FAST.draws
    alone = es.verdict(table[table["tag"] == "news"], es.Decides("news"), FAST, tests=tests)
    assert alone["verdict"] == es.PASS and alone["chance_of_luck"] <= alone["bar"]


def test_a_test_no_result_could_pass_is_cannot_say_and_not_a_fail():
    control = _outcomes(28, edge=0.0, tag="control")
    table = pd.concat([_outcomes(27, edge=0.05), control])
    hopeless = es.verdict(table, es.Decides("news", "control"), FAST, tests=1_000_000)
    assert hopeless["verdict"] == es.CANNOT_SAY and "no result could pass" in hopeless["note"]
    table["size"] = np.where(table["tag"] == "news", "big", "small")     # no control event is like any news event
    apart = es.verdict(table, es.Decides("news", "control", strata=("size",)), FAST)
    assert apart["verdict"] == es.CANNOT_SAY and "share" in apart["note"]
    one_name = pd.concat([_outcomes(27, stocks=1, edge=0.05), control])  # nothing is left without its best stock
    single = es.verdict(one_name, es.Decides("news", "control"), FAST)
    assert single["verdict"] == es.CANNOT_SAY and "best stock" in single["note"]


def test_the_chance_of_luck_is_compared_as_it_came_out_and_not_rounded():
    assert es._chance(np.r_[np.full(13, -1.0), np.ones(99_987)]) == 14 / 100_001        # 0.00014, not 0.0001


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
                decides=es.Decides("news", "control", min_events=100, min_weeks=20), settings=FAST)
    return es.EventTest(**{**base, **changes})


def test_a_rule_that_is_not_in_the_ledger_is_refused_and_one_that_is_runs_once(tmp_path):
    events, candles, market = _made_up_market()
    ledger, test = lg.Ledger(tmp_path / "ledger.jsonl"), _test(tmp_path)
    with pytest.raises(es.NotRegistered):
        es.run(test, ledger, events, candles, market)
    assert ledger.lines() == []                                          # and nothing was computed or written

    def alone(table):
        return {"longs alone": es.describe(table[(table.side == 1) & (table.tag == "news")], "edge_5", FAST)}

    written = es.register(test, ledger, events, candles, market, alone, files={"candles": "abc123"}, note="made-up")
    assert written["rule"] == test.rule() and set(written["code"]) == {"made_up_rule.py", "event_study.py"}
    assert written["settings"]["decides"]["horizon"] == 5 and written["first_session"] == LONG[0].isoformat()
    assert written["stocks"]["count"] == 30 and written["files"] == {"candles": "abc123"}
    line, table = es.run(test, ledger, events, candles, market, alone)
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
    es.register(test, ledger, events, candles, market)
    cheaper = dataclasses.replace(FAST, half_spread_bps=1.0)
    for changed in (_test(tmp_path, settings=cheaper),                                   # kinder costs
                    _test(tmp_path, decides=es.Decides("news", "control", horizon=3, min_events=100, min_weeks=20)),   # another exit
                    _test(tmp_path, last_session=LONG[-20]),                              # other sessions
                    _test(tmp_path, stocks=STOCKS[:20])):                                 # fewer stocks
        with pytest.raises(es.NotRegistered):
            es.run(changed, ledger, events, candles, market)
    _rule_file(tmp_path, "MOVE_IN_ATRS = 2.5\n")                                          # the rule's own code edited
    with pytest.raises(es.NotRegistered):
        es.run(test, ledger, events, candles, market)
    _rule_file(tmp_path)                                                                  # put back: it runs
    assert es.run(test, ledger, events, candles, market)[0]["kind"] == "result"
    second = es.register(_test(tmp_path, settings=cheaper), ledger, events, candles, market)
    assert second["tests_on_these_sessions"] == 2                                         # the retry is counted


def test_a_run_on_other_events_or_other_prices_than_the_ones_registered_is_refused(tmp_path):
    events, candles, market = _made_up_market()
    ledger, test = lg.Ledger(tmp_path / "ledger.jsonl"), _test(tmp_path)
    written = es.register(test, ledger, events, candles, market)
    assert set(written["inputs"]) == {"events", "candles", "SPY"}

    def with_one(frames, symbol, **changes):
        changed = frames[symbol].copy()
        for column, value in changes.items():
            changed.iloc[40, changed.columns.get_loc(column)] = value
        return {**frames, symbol: changed}

    swapped, later = events.copy(), events.copy()
    swapped.loc[7, "tag"] = "control" if events.loc[7, "tag"] == "news" else "news"
    later.loc[7, "known_at"] += pd.Timedelta(minutes=1)
    other_spy = with_one({"SPY": market}, "SPY", open=399.0)["SPY"]
    other_close = with_one(candles, "S07", close=41.0)
    for what, inputs in {"events": (swapped, candles, market), "candles": (events, other_close, market),
                         "SPY": (events, candles, other_spy)}.items():
        with pytest.raises(lg.LedgerError, match=what):
            es.run(test, ledger, *inputs)
    for inputs in ((later, candles, market), (events.iloc[:-1], candles, market),
                   (events, {s: f for s, f in candles.items() if s != "S07"}, market)):
        with pytest.raises(lg.LedgerError):
            es.run(test, ledger, *inputs)
    assert [x["kind"] for x in ledger.lines()] == ["rule"]                                # refusals write nothing
    same = events.assign(known_at=events["known_at"].dt.tz_convert("UTC"))                # the same moments
    line, _ = es.run(test, ledger, same, with_one(candles, "S07", volume=5.0), market)    # a volume is never read
    assert line["result"]["inputs"] == written["inputs"]


def test_a_rule_that_can_never_run_is_refused_before_it_is_counted(tmp_path):
    events, candles, market = _made_up_market()
    ledger = lg.Ledger(tmp_path / "ledger.jsonl")
    events["size"] = "big"
    blank = events.copy()
    blank.loc[3, "size"] = None
    decides = es.Decides("news", "control", min_events=100, min_weeks=20)
    sized = dataclasses.replace(decides, strata=("size",))
    misspelt = lambda t: {"earnings alone": t[t["itmes"] == "2.02"]["edge_5"].mean()}      # noqa: E731
    unwritable = lambda t: {("a", "pair"): 1}                                              # noqa: E731
    for changes, table, side_lines in (
            (dict(decides=dataclasses.replace(decides, horizon=10)), events, None),        # an exit it doesn't make
            (dict(first_session=pd.Timestamp(LONG[0])), events, None),                     # a time, not a date
            (dict(first_session=LONG[-1], last_session=LONG[0]), events, None),
            (dict(stocks=()), events, None),
            (dict(settings=dataclasses.replace(FAST, horizons=(1, 5, 20))), events, None),  # longer than a run of weeks
            (dict(decides=sized), blank, None),                                            # an event of no size
            (dict(decides=dataclasses.replace(decides, strata=("sector",))), events, None),
            (dict(decides=dataclasses.replace(decides, tag="nwes")), events, None),        # a group that has no events
            (dict(decides=dataclasses.replace(decides, min_events=9999)), events, None),   # it can only "cannot say"
            (dict(first_session=LONG[40]), events, None),                                  # events entered before it
            ({}, events, misspelt), ({}, events, unwritable)):
        with pytest.raises(lg.LedgerError):
            es.register(_test(tmp_path, **changes), ledger, table, candles, market, side_lines)
    assert ledger.lines() == []
    written = es.register(_test(tmp_path, decides=sized), ledger, events, candles, market)
    assert written["tests_on_these_sessions"] == 1                       # none of the slips cost it anything


def test_registering_tries_the_rule_on_made_up_prices_and_never_on_the_real_ones(tmp_path, monkeypatch):
    events, candles, market = _made_up_market()
    really, tried = es.outcomes, []

    def watched(some_events, some_candles, some_market, settings):
        tried.append((some_candles, some_market))
        return really(some_events, some_candles, some_market, settings)

    monkeypatch.setattr(es, "outcomes", watched)
    es.register(_test(tmp_path), lg.Ledger(tmp_path / "ledger.jsonl"), events, candles, market)
    (made_up, made_up_market), = tried
    assert set(made_up) == set(candles) and len(made_up_market) == len(market)
    pairs = [(made_up[s], candles[s]) for s in candles] + [(made_up_market, market)]
    for mine, real in pairs:
        assert list(mine.index) == list(real.index)
        assert abs(np.corrcoef(mine["close"].pct_change()[1:], real["close"].pct_change()[1:])[0, 1]) < 0.4


def test_a_side_line_that_fails_leaves_the_result_and_its_verdict_written(tmp_path):
    events, candles, market = _made_up_market()
    ledger, test = lg.Ledger(tmp_path / "ledger.jsonl"), _test(tmp_path)
    es.register(test, ledger, events, candles, market)

    def broken(table):
        raise KeyError("items")

    line, table = es.run(test, ledger, events, candles, market, side_lines=broken)
    assert line["result"]["verdict"] == es.PASS and len(table) == line["result"]["events_traded"]
    assert line["result"]["reported, deciding nothing"] == {"could not be worked out": "KeyError: 'items'"}
    assert [x["kind"] for x in ledger.lines()] == ["rule", "result"]


def test_no_price_after_the_last_session_is_read_and_no_stock_outside_the_test(tmp_path):
    events, candles, market = _made_up_market()
    cut = LONG[80]
    short = es.Decides("news", "control", min_events=100, min_weeks=15)
    ledger, test = lg.Ledger(tmp_path / "ledger.jsonl"), _test(tmp_path, last_session=cut, decides=short)
    es.register(test, ledger, events, candles, market)
    spoiled = {s: f.copy() for s, f in candles.items()}
    for frame in spoiled.values():
        frame.loc[frame.index > pd.Timestamp(cut, tz=NY), ["open", "close"]] = 1e9        # the future, made absurd
    line, table = es.run(test, ledger, events, spoiled, market)
    assert max(table["exit_day_5"]) <= cut and table["edge_5"].abs().max() < 1.0
    assert set(line["result"]["left_out"]) == {"news", "control"}                         # by group, then by reason
    assert line["result"]["left_out"]["news"]["the last exit is after the last session"] > 0
    assert line["result"]["moved_exits"] == {}

    other = lg.Ledger(tmp_path / "other.jsonl")
    stranger = pd.concat([events, _events(("ZZZ", _at(LONG[5], "16:00"), 1, "news"))])
    for refuse in (lambda: es.register(test, other, stranger, candles, market),
                   lambda: es.run(test, ledger, stranger, candles, market)):
        with pytest.raises(lg.LedgerError):
            refuse()
    assert other.lines() == [] and len(ledger.lines()) == 2              # refusals write nothing


def test_daily_candles_are_read_from_disk_by_symbol(tmp_path):
    AAA.to_pickle(tmp_path / "AAA.pkl")
    frames = es.daily_candles(tmp_path, ["AAA", "BBB"])
    assert list(frames) == ["AAA"] and frames["AAA"]["close"].iloc[-1] == 62.0
