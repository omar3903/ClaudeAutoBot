"""The strategy replay on synthetic candles: fills, stops, targets, the flatten,
and what the records and the noise report say."""

from __future__ import annotations

import datetime as dt
import inspect

import numpy as np
import pandas as pd
import pytest

from autotradebot.core.enums import Side, StrategyKind, Timeframe
from autotradebot.research.replay import (ReplaySettings, SimTrade, noise_report, replay_intraday, strategy_records,
                                     summarize)
from autotradebot.scanner.noise import NoiseSettings
from autotradebot.data.market_data import quote_from_price
from autotradebot.strategies.base import Strategy, StrategyContext

NY = "America/New_York"
DAY = dt.date(2026, 9, 10)                     # an ordinary full session
EXACT = ReplaySettings(slippage_bps=0.0, commission_bps=0.0, commission_per_share=0.0, breakeven_at_r=0.0,
                       trail_start_r=0.0)
QUIET = NoiseSettings(min_expected_r=-99.0)


def _closed_today(ctx):
    """Today's closed candles: the newest one is still forming, as at the live candle-close check."""
    today = ctx.today_intraday()
    return None if today is None else today.iloc[:-1]


class _LongAtBar(Strategy):
    """Buys at the close of one chosen bar of the session: stop 1 below, target 2 above."""

    key, kind, timeframe, title, thesis = "long_at_bar", StrategyKind.TECHNICAL, Timeframe.INTRADAY, "Test", "t"

    def __init__(self, at_bar: int = 5) -> None:
        super().__init__()
        self.at_bar = at_bar

    def generate(self, ctx):
        closed = _closed_today(ctx)
        if closed is None or len(closed) != self.at_bar + 1:
            return []
        entry = float(closed["close"].iloc[-1])
        play = self._mk_play(ctx, Side.LONG, entry, entry - 1.0, [entry + 2.0], 0.7, "r", "d", {}, tags=["intraday"])
        return [play] if play else []


class _LongTwoTargets(_LongAtBar):
    """The same, with a second target 4 above."""

    key = "long_two_targets"

    def generate(self, ctx):
        closed = _closed_today(ctx)
        if closed is None or len(closed) != self.at_bar + 1:
            return []
        entry = float(closed["close"].iloc[-1])
        play = self._mk_play(ctx, Side.LONG, entry, entry - 1.0, [entry + 2.0, entry + 4.0], 0.7, "r", "d", {},
                             tags=["intraday"])
        return [play] if play else []


def _session(bars):
    """A full session of (open, high, low, close) bars; after the given ones it goes quiet at the last close."""
    bars = list(bars)
    last = bars[-1][3]
    bars += [(last, last + 0.05, last - 0.05, last)] * (78 - len(bars))
    idx = pd.date_range(pd.Timestamp(f"{DAY} 09:30", tz=NY), periods=78, freq="5min")
    frame = pd.DataFrame(bars, columns=["open", "high", "low", "close"], index=idx)
    frame["volume"] = 5e5
    return frame


def _daily():
    idx = pd.bdate_range(end=pd.Timestamp(DAY - dt.timedelta(days=1)), periods=30, tz=NY)
    c = np.full(len(idx), 100.0)
    return pd.DataFrame({"open": c, "high": c + 0.5, "low": c - 0.5, "close": c, "volume": np.full(len(idx), 3e6)},
                        index=idx)


FLAT = [(100.0, 100.05, 99.95, 100.0)] * 6                 # the signal comes at the close of bar 5, at 100


def _replay(after_signal):
    return replay_intraday([_LongAtBar()], "RPL", _session(FLAT + after_signal), _daily(), EXACT, QUIET)


def test_a_target_hit_books_the_planned_reward():
    [t] = _replay([(100.0, 100.1, 99.9, 100.0), (100.2, 102.1, 100.1, 101.9)])
    assert (t.exit_reason, t.entry, t.exit, t.r) == ("target", 100.0, 102.0, 2.0)


def test_half_comes_off_at_the_first_target_and_the_rest_runs_on():
    bars = _session(FLAT + [(100.0, 100.1, 99.9, 100.0), (100.2, 102.1, 100.1, 101.9), (102.0, 104.2, 101.9, 104.0)])
    [t] = replay_intraday([_LongTwoTargets()], "RPL", bars, _daily(), EXACT, QUIET)
    assert (t.exit_reason, t.scaled, t.r) == ("target", True, 3.0)          # half at +2R, half at +4R
    # after the first target the stop sits at the entry: a fall back costs nothing on the rest
    bars = _session(FLAT + [(100.0, 100.1, 99.9, 100.0), (100.2, 102.1, 100.1, 101.9), (101.5, 101.6, 99.5, 99.6)])
    [t] = replay_intraday([_LongTwoTargets()], "RPL", bars, _daily(), EXACT, QUIET)
    assert (t.exit_reason, t.scaled, t.r) == ("trailing-stop", True, 1.0)
    # switched off, the position exits whole at the first target
    whole = ReplaySettings(slippage_bps=0.0, commission_bps=0.0, commission_per_share=0.0, breakeven_at_r=0.0,
                           trail_start_r=0.0, scale_out_pct=0.0)
    bars = _session(FLAT + [(100.0, 100.1, 99.9, 100.0), (100.2, 102.1, 100.1, 101.9), (102.0, 104.2, 101.9, 104.0)])
    [t] = replay_intraday([_LongTwoTargets()], "RPL", bars, _daily(), whole, QUIET)
    assert (t.exit_reason, t.scaled, t.r) == ("target", False, 2.0)


def test_a_stop_hit_books_minus_one_r_and_a_bar_touching_both_counts_as_the_stop():
    [stopped] = _replay([(100.0, 100.1, 99.9, 100.0), (99.8, 99.9, 98.9, 99.0)])
    assert (stopped.exit_reason, stopped.r) == ("stop", -1.0)
    [both] = _replay([(100.0, 100.1, 99.9, 100.0), (100.0, 102.5, 98.5, 101.0)])
    assert (both.exit_reason, both.r) == ("stop", -1.0)


def test_an_open_day_trade_is_flattened_before_the_close():
    import dataclasses

    no_time_stop = dataclasses.replace(EXACT, intraday_time_stop=False)      # the flatten alone
    [t] = replay_intraday([_LongAtBar()], "RPL", _session(FLAT + [(100.0, 100.1, 99.9, 100.0)]
                                                          + [(100.5, 100.6, 100.4, 100.5)] * 3),
                          _daily(), no_time_stop, QUIET)
    assert t.exit_reason == "eod-flatten" and t.r == 0.5 and t.exited_at.startswith(f"{DAY}T15:50")


class _LongHeld(_LongAtBar):
    """The same play, stated to take up to half an hour: six 5-minute bars."""

    key = "long_held"
    expected_hold = (15.0, 30.0)


def test_a_day_trade_that_isnt_working_is_closed_once_its_window_has_passed():
    # the signal at 100 (bar 5), filled at bar 6's open; then it drifts sideways, never near its target
    drift = [(100.0, 100.3, 99.6, 100.1)] * 12
    [t] = replay_intraday([_LongHeld()], "RPL", _session(FLAT + drift), _daily(), EXACT, QUIET)
    assert t.exit_reason == "time-stop"
    held = (pd.Timestamp(t.exited_at) - pd.Timestamp(t.entered_at)).total_seconds() / 60.0
    assert held == 30.0 and t.r == pytest.approx(0.1)                        # its half hour, at the bar's close


def test_a_day_trade_that_is_working_keeps_its_trail_past_its_window():
    import dataclasses

    # +1.5R early moves its stop past the entry (break-even at 1R); then it idles well past its half hour
    working = [(100.0, 101.5, 100.0, 101.2)] + [(101.2, 101.4, 101.1, 101.2)] * 20
    settings = dataclasses.replace(EXACT, breakeven_at_r=1.0, breakeven_lock_r=0.2)
    [t] = replay_intraday([_LongHeld()], "RPL", _session(FLAT + working), _daily(), settings, QUIET)
    assert t.exit_reason == "eod-flatten"                                     # held on: it can't lose any more
    off = dataclasses.replace(EXACT, intraday_time_stop=False)
    [idle] = replay_intraday([_LongHeld()], "RPL", _session(FLAT + [(100.0, 100.3, 99.6, 100.1)] * 12), _daily(),
                             off, QUIET)
    assert idle.exit_reason == "eod-flatten"                                  # switched off: the flatten as before


def _spy(day_prices):
    """The S&P 500 ETF: daily closes with a little noise, and a flat session of 5-minute candles."""
    rng = np.random.default_rng(3)
    idx = pd.bdate_range(end=pd.Timestamp(DAY - dt.timedelta(days=1)), periods=45, tz=NY)
    c = 500 * np.exp(np.cumsum(rng.normal(0.0, 0.006, len(idx))))
    daily = pd.DataFrame({"open": c, "high": c + 1, "low": c - 1, "close": c, "volume": np.full(len(idx), 5e7)}, index=idx)
    bars = _session([(day_prices, day_prices + 0.1, day_prices - 0.1, day_prices)] * 6)
    return daily, bars


def _noisy_daily():
    rng = np.random.default_rng(5)
    idx = pd.bdate_range(end=pd.Timestamp(DAY - dt.timedelta(days=1)), periods=45, tz=NY)
    c = 100 * np.exp(np.cumsum(rng.normal(0.0, 0.004, len(idx))))
    return pd.DataFrame({"open": c, "high": c + 0.5, "low": c - 0.5, "close": c, "volume": np.full(len(idx), 3e6)},
                        index=idx)


def test_the_news_checks_see_the_stories_out_by_each_bar_and_the_market_model():
    daily = _noisy_daily()
    prev = float(daily["close"].iloc[-1])
    jump = round(prev * 1.06, 2)                                            # today the stock is up 6% on its own
    spy_daily, spy_bars = _spy(500.0)
    session = _session([(jump, jump + 0.05, jump - 0.05, jump)] * 6 + [(jump, jump + 0.1, jump - 0.1, jump),
                                                                        (jump, jump + 2.5, jump - 0.1, jump + 2.2)])
    kw = dict(settings=EXACT, noise=NoiseSettings(min_expected_r=-99.0, abnormal_z=2.0), benchmark_bars=spy_bars,
              benchmark_daily=spy_daily)
    # no stories out: a momentum long chasing the move is flagged as a move without news
    weeks_ago = {"at": f"{DAY - dt.timedelta(days=21)}T18:00:00+00:00"}          # its news was being read by then
    [quiet] = replay_intraday([_LongAtBar()], "NWS", session, daily,
                              news=[weeks_ago, {"at": f"{DAY}T18:00:00+00:00"}], **kw)
    assert "move_without_news" in quiet.noise
    # the stock's first kept story came after the bar: nobody was reading its news yet, so the check stays silent
    [before] = replay_intraday([_LongAtBar()], "NWS", session, daily, news=[{"at": f"{DAY}T18:00:00+00:00"}], **kw)
    assert "move_without_news" not in before.noise
    # a story published before the bar: the move came with news, so the flag is off
    [told] = replay_intraday([_LongAtBar()], "NWS", session, daily, news=[{"at": f"{DAY}T12:00:00+00:00"}], **kw)
    assert "move_without_news" not in told.noise
    # no stories given at all: as live, the check stays silent
    [unknown] = replay_intraday([_LongAtBar()], "NWS", session, daily, **kw)
    assert "move_without_news" not in unknown.noise
    # and without the benchmark there is no market model to read the move against
    [blind] = replay_intraday([_LongAtBar()], "NWS", session, daily, settings=EXACT, noise=QUIET,
                              news=[{"at": f"{DAY}T18:00:00+00:00"}])
    assert "move_without_news" not in blind.noise


def test_session_chunks_carry_the_lookback_and_replay_only_their_own_sessions():
    import fakes
    from autotradebot.research.runner import LOOKBACK_SESSIONS, session_chunks

    bars = fakes.intraday_bars("CHK")                            # five sessions
    days = sorted(set(bars.index.date))
    chunks = session_chunks(bars, sessions=4, size=3)
    assert [n for _, n in chunks] == [3, 1]
    first, last = chunks[0][0], chunks[1][0]
    assert sorted(set(first.index.date)) == days[max(0, 1 - LOOKBACK_SESSIONS):4]   # its 3 sessions and the ones before
    assert sorted(set(last.index.date))[-1] == days[-1] and len(set(last.index.date)) == 5
    # the chunks replay exactly what one job over the same sessions does
    whole = replay_intraday([_LongAtBar()], "CHK", bars, fakes.daily_bars("CHK"), EXACT, QUIET, sessions=4)
    parts = [t for frame, n in chunks
             for t in replay_intraday([_LongAtBar()], "CHK", frame, fakes.daily_bars("CHK"), EXACT, QUIET, sessions=n)]
    assert [(t.entered_at, t.r) for t in parts] == [(t.entered_at, t.r) for t in whole]


def test_series_shared_for_a_session_equal_the_ones_computed_per_bar():
    import fakes
    from autotradebot.indicators import ta
    from autotradebot.research.replay import session_series
    from autotradebot.strategies.technical import OpeningRangeBreakout

    history = fakes.intraday_bars("SHR")
    shared = session_series(history, [OpeningRangeBreakout()])
    assert set(shared) == {"session_vwap", "opening_range_5"}
    window = history.iloc[-200:-40]                                  # starts mid-session, like a rolling window
    ctx = StrategyContext(symbol="SHR", intraday=window, daily=fakes.daily_bars("SHR"),
                          quote=quote_from_price("SHR", float(window["close"].iloc[-1])), shared=shared)
    today = window.index.date == window.index[-1].date()             # the session the setups read: complete
    pd.testing.assert_series_equal(ctx.vwap_series[today], ta.session_vwap(window)[today], check_names=False)
    pd.testing.assert_frame_equal(ctx.opening_range(5)[today], ta.opening_range(window, 5)[today])
    # the window's first session is cut off at the front, and there the shared series is the true one
    first = window.index.date == window.index[0].date()
    assert not ctx.vwap_series[first].equals(ta.session_vwap(window)[first])
    plain = StrategyContext(symbol="SHR", intraday=window, daily=fakes.daily_bars("SHR"),
                            quote=quote_from_price("SHR", float(window["close"].iloc[-1])))
    pd.testing.assert_series_equal(plain.vwap_series[today], ctx.vwap_series[today], check_names=False)


class _ClosedBreakout(Strategy):
    """Confirms on the last closed candle, the way the day setups do (technical._last_closed): the first
    close above 100.5 makes a long at the price now. It notes the closed candle it fired on."""

    key, kind, timeframe, title, thesis = "closed_breakout", StrategyKind.TECHNICAL, Timeframe.INTRADAY, "Test", "t"

    def __init__(self) -> None:
        super().__init__()
        self.fired_on: list = []

    def generate(self, ctx):
        from autotradebot.strategies.technical import _last_closed

        today = ctx.today_intraday()
        last = _last_closed(today)
        if last is None or len(today) < 3 or float(last["close"]) <= 100.5 or float(today["close"].iloc[-3]) > 100.5:
            return []
        self.fired_on.append(last.name)
        entry = ctx.price
        play = self._mk_play(ctx, Side.LONG, entry, entry - 1.0, [entry + 2.0], 0.7, "r", "d", {}, tags=["intraday"])
        return [play] if play else []


def test_a_setup_confirming_on_the_closed_bar_fires_on_the_same_bar_in_the_replay_as_live():
    from autotradebot.scanner.evaluator import with_today

    # the 10:00 candle is the first to close above 100.5; the next one opens at 100.95
    session = _session(FLAT + [(100.0, 101.0, 99.95, 100.9), (100.95, 101.1, 100.8, 101.0)])
    replayed = _ClosedBreakout()
    [t] = replay_intraday([replayed], "RPL", session, _daily(), EXACT, QUIET)
    # live, seconds after the 10:05 close, IBKR's bars end in the candle that has just begun
    begun = pd.DataFrame({"open": [100.95], "high": [100.97], "low": [100.94], "close": [100.96], "volume": [2e3]},
                         index=session.index[7:8])
    window = pd.concat([session.iloc[:7], begun])
    live = _ClosedBreakout()
    ctx = StrategyContext(symbol="RPL", intraday=window, daily=with_today(_daily(), window),
                          quote=quote_from_price("RPL", 100.96),
                          now=(session.index[7] + pd.Timedelta(seconds=2)).to_pydatetime())
    assert live.generate(ctx)
    assert replayed.fired_on == live.fired_on == [session.index[6]]                # the same closed candle
    # ...and the replay fills at the open of the candle live saw begin, not a bar later
    assert pd.Timestamp(t.entered_at) == session.index[7] and t.entry == pytest.approx(100.95)


def test_the_candle_just_begun_shows_its_open_and_nothing_of_how_it_went_on(monkeypatch):
    import fakes
    from autotradebot.indicators import ta
    from autotradebot.util import clock

    # a full session: the latest one may have been a half day, which the replay ends at 13:00
    monkeypatch.setattr(clock, "now_ny", lambda: dt.datetime(2026, 9, 10, 17, 0, tzinfo=clock.NY))

    class _Reader(Strategy):
        key, kind, timeframe, title, thesis = "reader", StrategyKind.TECHNICAL, Timeframe.INTRADAY, "Test", "t"
        seen: list = []

        def generate(self, ctx):
            self.seen.append((ctx.intraday, ctx.price, ctx.vwap))
            return []

    bars = fakes.intraday_bars("BGN")
    replay_intraday([_Reader()], "BGN", bars, fakes.daily_bars("BGN"), EXACT, QUIET, sessions=1)
    assert len(_Reader.seen) > 50
    for window, price, vwap in _Reader.seen:
        begun, real = window.iloc[-1], bars.loc[window.index[-1]]
        assert price == pytest.approx(real["open"], abs=1e-4) and begun["volume"] == 0.0     # the quote: 4 decimals
        assert (begun["open"], begun["high"], begun["low"], begun["close"]) == (real["open"],) * 4
        # the session VWAP stands where the closed candles left it: the real candle's volume isn't in it
        assert vwap == pytest.approx(float(ta.session_vwap(window.iloc[:-1]).iloc[-1]))


def test_the_replay_leaves_out_the_plays_the_board_would_never_show():
    import fakes

    bars, daily = fakes.intraday_bars("FLR"), fakes.daily_bars("FLR")
    shown = replay_intraday([_LongAtBar()], "FLR", bars, daily, EXACT, QUIET, sessions=2)      # 2:1 plays
    assert shown
    floor = ReplaySettings(slippage_bps=0.0, commission_bps=0.0, breakeven_at_r=0.0, trail_start_r=0.0,
                           min_reward_risk=3.0)
    assert replay_intraday([_LongAtBar()], "FLR", bars, daily, floor, QUIET, sessions=2) == []
    from autotradebot.config import get_settings
    assert ReplaySettings.from_exit_rules(get_settings().config.exit_manager, None, 1.5).min_reward_risk == 1.5


def test_the_records_count_only_what_autopilot_would_take():
    from autotradebot.research.replay import taken

    def sim(rr, conf, tf="INTRADAY", noise=(), confirmed=True):
        return SimTrade(strategy="s", symbol="TKN", side="LONG", timeframe=tf, entered_at="2026-09-10T14:00:00",
                        exited_at="2026-09-10T15:00:00", entry=100.0, exit=101.0, r=1.0, exit_reason="target",
                        noise=list(noise), confirmed=confirmed, features={"reward_risk": rr, "confidence": conf})

    trades = [sim(2.5, 0.7), sim(1.2, 0.7), sim(2.5, 0.4), sim(2.5, 0.55, tf="SWING"), sim(2.5, 0.7, noise=["against_gap"]),
              SimTrade(strategy="s", symbol="OLD", side="LONG", timeframe="INTRADAY", entered_at="2026-09-10T14:00:00",
                       exited_at="2026-09-10T15:00:00", entry=100.0, exit=101.0, r=1.0, exit_reason="target")]
    assert len(taken(trades)) == 6                                                     # no floors: everything
    kept = taken(trades, skip_noise=["against_gap"], min_reward_risk=2.0,
                 confidence_floors={"INTRADAY": 0.6, "SWING": 0.5})
    assert [(t.symbol, t.features.get("reward_risk")) for t in kept] == [("TKN", 2.5), ("TKN", 2.5), ("OLD", None)]
    assert kept[1].timeframe == "SWING"                                                # 0.55 clears the swing floor


def test_a_replayed_play_states_the_setups_own_odds():
    """Never the record's: it is made from the last replay of these very sessions, so it would judge a trade by
    what came after it - and a record that had every play flagged as low value would leave the next one empty."""
    import fakes

    from autotradebot.research.runner import ReplayRunner

    class _Reader(_LongAtBar):
        handed: list = []

        def generate(self, ctx):
            self.handed.append(dict(ctx.records))
            return super().generate(ctx)

    trades = replay_intraday([_Reader()], "ODD", fakes.intraday_bars("ODD"), fakes.daily_bars("ODD"), EXACT, QUIET,
                             sessions=2)
    assert trades and _Reader.handed and not any(_Reader.handed)
    assert "records" not in inspect.signature(ReplayRunner.start).parameters


def test_no_fill_when_the_next_open_has_already_run_away():
    assert _replay([(101.0, 101.1, 100.9, 101.0)]) == []


def _t(r, noise=(), confirmed=True, strategy="s", entry_rule="first"):
    return SimTrade(strategy=strategy, symbol="X", side="LONG", timeframe="INTRADAY", entered_at="",
                    exited_at="", entry=1.0, exit=1.0, r=r, exit_reason="x", noise=list(noise), confirmed=confirmed,
                    entry_rule=entry_rule)


def test_a_record_shows_win_rate_expectancy_profit_factor_and_the_worst_drawdown():
    record = summarize([_t(2.0), _t(-1.0), _t(-1.0), _t(2.0)])
    assert (record["trades"], record["win_rate"], record["expectancy_r"], record["profit_factor"],
            record["worst_drawdown_r"]) == (4, 0.5, 0.5, 2.0, -2.0)


def test_the_noise_report_tells_a_check_that_removes_losers_from_one_that_removes_winners():
    useful = [_t(-1.0, ["against_trend"]) for _ in range(12)] + [_t(0.8) for _ in range(20)]
    report = noise_report(useful)
    assert report["against_trend"]["removes"] == 12 and report["against_trend"]["verdict"].startswith("helps")
    assert report["volume_against"]["verdict"] == "too few trades to tell"
    harmful = [_t(1.5, ["conflict"]) for _ in range(12)] + [_t(-0.2) for _ in range(20)]
    assert noise_report(harmful)["conflict"]["verdict"].startswith("hurts")


def test_a_strategy_record_counts_only_the_trades_autopilot_would_have_taken():
    on_sight = [_t(-1.0, ["against_trend"]), _t(1.0), _t(-1.0, confirmed=False), _t(2.0, strategy="other")]
    its_way = [_t(0.5, entry_rule="second"), _t(-0.5, ["against_trend"], entry_rule="second")]
    trades = on_sight + its_way
    # asking for two scans in a row, Autopilot's record is the entries made after two bars - not the ones on sight
    records = strategy_records(trades, skip_noise=["against_trend"], min_confirmations=2)
    assert records["s"]["trades"] == 1 and records["s"]["expectancy_r"] == 0.5 and "other" not in records
    # taking plays on sight, it is the entries on sight; and the record of every trade counts each setup once
    assert strategy_records(trades, skip_noise=["against_trend"])["s"]["expectancy_r"] == 0.0
    assert strategy_records(trades)["s"]["trades"] == 3 and strategy_records(trades)["other"]["trades"] == 1
    swing = SimTrade(strategy="w", symbol="X", side="LONG", timeframe="SWING", entered_at="", exited_at="", entry=1.0,
                     exit=1.0, r=1.0, exit_reason="x")
    assert strategy_records([swing], min_confirmations=2)["w"]["trades"] == 1        # a swing trade has one way in
    assert noise_report(trades)["against_trend"]["removes"] == 1                      # measured on the entries on sight


class _LongWhileQuiet(Strategy):
    """Shows on every bar from the fifth on: stop 1 below the close, target 2 above."""

    key, kind, timeframe, title, thesis = "long_while_quiet", StrategyKind.TECHNICAL, Timeframe.INTRADAY, "Test", "t"

    def generate(self, ctx):
        closed = _closed_today(ctx)
        if closed is None or len(closed) < 6:
            return []
        entry = float(closed["close"].iloc[-1])
        play = self._mk_play(ctx, Side.LONG, entry, entry - 1.0, [entry + 2.0], 0.7, "r", "d", {}, tags=["intraday"])
        return [play] if play else []


def test_a_day_setup_is_also_entered_the_way_autopilot_enters_it_after_two_bars_running():
    # the setup shows at the close of bars 5, 6, 7...: on sight it fills at bar 6's open, Autopilot's way at bar 7's
    bars = FLAT + [(100.0, 100.3, 99.9, 100.2), (100.4, 100.6, 100.3, 100.5), (100.5, 103.0, 100.4, 102.8)]
    trades = replay_intraday([_LongWhileQuiet()], "RPL", _session(bars), _daily(), EXACT, QUIET)
    first = [t for t in trades if t.entry_rule == "first"]
    second = [t for t in trades if t.entry_rule == "second"]
    assert first[0].entry == pytest.approx(100.0) and first[0].features["confirmations"] == 1
    assert len(second) == 1                                                   # once a session, like a settled setup
    assert second[0].entry == pytest.approx(100.4) and second[0].features["confirmations"] == 2 and second[0].confirmed
    assert pd.Timestamp(second[0].entered_at) > pd.Timestamp(first[0].entered_at)
    # a setup that shows on one bar only is never entered Autopilot's way
    once = replay_intraday([_LongAtBar()], "RPL", _session(bars), _daily(), EXACT, QUIET)
    assert [t.entry_rule for t in once] == ["first"]


def test_a_day_setup_is_entered_on_sight_once_a_session_the_way_the_board_settles_it():
    # the setup shows on every bar from the fifth on; its trade on sight hits the target at once and the setup
    # goes on showing at the new price - the board wouldn't offer it again today, so it isn't a new trade
    bars = FLAT + [(100.0, 100.1, 99.9, 100.0), (100.2, 102.1, 100.1, 101.9)]
    today = _session(bars)
    trades = replay_intraday([_LongWhileQuiet()], "RPL", today, _daily(), EXACT, QUIET)
    first = [t for t in trades if t.entry_rule == "first"]
    assert [(t.exit_reason, t.r) for t in first] == [("target", 2.0)]
    # the next session it is a setup of its own again
    tomorrow = today.copy()
    tomorrow.index = tomorrow.index + pd.Timedelta(days=1)
    trades = replay_intraday([_LongWhileQuiet()], "RPL", pd.concat([today, tomorrow]), _daily(), EXACT, QUIET)
    days = [t.entered_at[:10] for t in trades if t.entry_rule == "first"]
    assert days == [str(DAY), str(DAY + dt.timedelta(days=1))]


def test_the_replay_runs_in_the_background_downloads_each_session_once_and_keeps_its_results(tmp_path):
    from types import SimpleNamespace

    import fakes
    from autotradebot.research.history import IntradayHistory
    from autotradebot.research.runner import ReplayRunner

    silent = SimpleNamespace(publish=lambda *a, **k: None)
    gateway = fakes.FakeGateway(["RPA", "RPB"])
    history = IntradayHistory(tmp_path / "intraday")
    runner = ReplayRunner(tmp_path / "replay.json", history, bus=silent, workers=1)
    started = runner.start(strategies=[_LongAtBar()], source=gateway, daily_frame=fakes.daily_bars,
                           intraday_symbols=["RPA", "RPB"], swing_symbols=["RPA"], sessions=3, swing_sessions=30,
                           settings=EXACT, noise=QUIET)
    runner.wait(60)
    state = runner.state([], 1)
    assert started["ok"] and state["ran_at"] and not state["running"] and "noise" in state
    # the costs the records are net of, the per-share commission and the nominal risk it is charged on too
    assert state["costs"] == {"slippage_bps": 0.0, "commission_bps": 0.0, "commission_per_share": 0.0,
                              "commission_min": 1.0, "commission_max_pct": 1.0, "nominal_risk_usd": 1000.0}

    asked = len(gateway.requests)
    history.load(gateway, ["RPA", "RPB"], 3)
    assert len(gateway.requests) == asked                                       # every session was on disk
    assert ReplayRunner(tmp_path / "replay.json", history, bus=silent, workers=1).state([], 1)["ran_at"] == state["ran_at"]


@pytest.mark.slow
def test_worker_processes_replay_exactly_what_one_process_does(tmp_path):
    from types import SimpleNamespace

    import fakes
    from autotradebot.research.history import IntradayHistory
    from autotradebot.research.runner import ReplayRunner
    from autotradebot.strategies import REGISTRY

    silent = SimpleNamespace(publish=lambda *a, **k: None)
    strategies = [REGISTRY[k]() for k in ("abcd_pattern", "vwap_reclaim", "rsi2_mean_reversion")]
    results = []
    for workers in (1, 2):
        runner = ReplayRunner(tmp_path / f"replay{workers}.json", IntradayHistory(tmp_path / f"bars{workers}"),
                              bus=silent, workers=workers)
        runner.start(strategies=strategies, source=fakes.FakeGateway(["WPA", "WPB"]), daily_frame=fakes.daily_bars,
                     intraday_symbols=["WPA", "WPB"], swing_symbols=["WPA", "WPB"], sessions=3, swing_sessions=40,
                     settings=ReplaySettings(), noise=NoiseSettings())
        runner.wait(300)
        results.append(runner.state([], 1))
    assert results[0]["ran_at"] and results[1]["ran_at"]
    assert results[0]["records"] == results[1]["records"] and results[0]["noise"] == results[1]["noise"]


def test_however_long_the_history_a_replayed_swing_setup_sees_what_it_would_see_live():
    import fakes
    from autotradebot.research.replay import LIVE_DAILY_BARS, replay_swing

    class _Watcher(Strategy):
        key, kind, timeframe, title, thesis = "watcher", StrategyKind.TECHNICAL, Timeframe.SWING, "Test", "t"
        seen: list = []

        def generate(self, ctx):
            self.seen.append(len(ctx.daily))
            return []

    watcher = _Watcher()
    replay_swing([watcher], "LNG", fakes.daily_bars("LNG", 756), EXACT, QUIET, sessions=700)
    assert len(watcher.seen) == 756 - 60 - 1                                    # three years of sessions replayed...
    assert max(watcher.seen) == LIVE_DAILY_BARS and watcher.seen[0] == 61       # ...each on the window the scans have


def test_the_replay_prepares_its_long_history_first_and_runs_on_without_it_if_that_fails(tmp_path):
    from types import SimpleNamespace

    import fakes
    from autotradebot.research.history import IntradayHistory
    from autotradebot.research.runner import ReplayRunner

    silent = SimpleNamespace(publish=lambda *a, **k: None)
    calls = []

    def prepare(progress):
        progress(1, 1)
        calls.append("prepared")

    def broken(progress):
        raise RuntimeError("no connection")

    for n, step in enumerate((prepare, broken)):
        runner = ReplayRunner(tmp_path / f"replay{n}.json", IntradayHistory(tmp_path / f"intraday{n}"), bus=silent,
                              workers=1)
        runner.start(strategies=[_LongAtBar()], source=fakes.FakeGateway(["PRP"]), daily_frame=fakes.daily_bars,
                     intraday_symbols=["PRP"], swing_symbols=["PRP"], sessions=3, swing_sessions=30,
                     settings=EXACT, noise=QUIET, prepare=step)
        runner.wait(60)
        assert runner.state([], 1)["ran_at"]
    assert calls == ["prepared"]


def test_the_replay_times_out_on_the_hold_live_gives_the_play(monkeypatch):
    """Live, a reversal setup's hold comes from its price's half-life (scanner/evaluator.py); the replay
    applies the same helper, so its time stop runs on the same window."""
    from autotradebot.research import replay as replay_module

    def ten_minutes(play, ctx, style):
        play.expected_hold_typical, play.expected_hold_max = 5.0, 10.0

    monkeypatch.setattr(replay_module, "hold_from_half_life", ten_minutes)
    [t] = replay_intraday([_LongHeld()], "RPL", _session(FLAT + [(100.0, 100.3, 99.6, 100.1)] * 12), _daily(), EXACT, QUIET)
    held = (pd.Timestamp(t.exited_at) - pd.Timestamp(t.entered_at)).total_seconds() / 60.0
    assert t.exit_reason == "time-stop" and held == 10.0                      # not the class's half hour


def test_a_play_not_taken_is_followed_with_the_time_stop_too():
    from autotradebot.core.models import Play
    from autotradebot.research.replay import shadow_trade

    play = Play(symbol="RPL", side=Side.LONG, strategy="s", kind=StrategyKind.TECHNICAL, timeframe=Timeframe.INTRADAY,
                entry=100.0, stop=99.0, targets=[102.0], expected_hold_typical=15.0, expected_hold_max=30.0)
    session = _session(FLAT + [(100.0, 100.3, 99.6, 100.1)] * 12)
    t = shadow_trade(play, session, session.index[5], EXACT)
    assert t is not None and t.exit_reason == "time-stop"


def test_the_replay_names_the_day_setups_it_only_ever_saw_on_one_candle(tmp_path):
    from types import SimpleNamespace

    from autotradebot.research.history import IntradayHistory
    from autotradebot.research.runner import ReplayRunner

    runner = ReplayRunner(tmp_path / "replay.json", IntradayHistory(tmp_path / "intraday"),
                          bus=SimpleNamespace(publish=lambda *a, **k: None), workers=1)
    swing = SimTrade(strategy="w", symbol="X", side="LONG", timeframe="SWING", entered_at="", exited_at="", entry=1.0,
                     exit=1.0, r=1.0, exit_reason="x")
    runner._trades = [_t(1.0, strategy="once"), _t(-1.0, strategy="once"),
                      _t(1.0, strategy="twice"), _t(0.5, strategy="twice", entry_rule="second"), swing]
    assert runner.one_candle_setups() == ["once"]           # a swing trade has one way in, and isn't a day setup


def _checkpointed_run(tmp_path, name, monkeypatch, *, fail_on=None, settings=EXACT, **kw):
    """A replay of two stocks cut into eight jobs (three day-trade sessions each, a swing job each) on one
    process; ``fail_on``: the job that raises, as a restart would cut it short. Returns the runner and
    the jobs it replayed."""
    from types import SimpleNamespace

    import fakes
    from autotradebot.research import runner as runner_module
    from autotradebot.research.history import IntradayHistory

    real, replayed = runner_module.replay_job, []

    def counted(job):
        replayed.append(runner_module.job_key(job))
        if len(replayed) == fail_on:
            raise RuntimeError("the app stopped")
        return real(job)

    monkeypatch.setattr(runner_module, "replay_job", counted)
    runner = runner_module.ReplayRunner(tmp_path / name / "replay.json", IntradayHistory(tmp_path / "intraday"),
                                        bus=SimpleNamespace(publish=lambda *a, **k: None), workers=1)
    runner.sessions_per_job = 1
    runner.start(strategies=[_LongAtBar()], source=fakes.FakeGateway(["RPA", "RPB"]), daily_frame=fakes.daily_bars,
                 intraday_symbols=["RPA", "RPB"], swing_symbols=["RPA", "RPB"], sessions=3, swing_sessions=30,
                 settings=settings, noise=QUIET, **kw)
    runner.wait(60)
    monkeypatch.setattr(runner_module, "replay_job", real)
    return runner, replayed


def test_a_replay_cut_short_picks_up_where_it_stopped_and_ends_where_a_clean_run_does(tmp_path, monkeypatch):
    import dataclasses
    import json

    clean, jobs = _checkpointed_run(tmp_path, "clean", monkeypatch)
    assert len(jobs) == 8 and clean._trades and not clean.checkpoint.path.exists()     # dropped once saved

    cut, _ = _checkpointed_run(tmp_path, "cut", monkeypatch, fail_on=4)
    lines = cut.checkpoint.path.read_text(encoding="utf-8").splitlines()
    header = json.loads(lines[0])
    assert cut.ran_at is None and len(lines) == 1 + 3                                   # the three finished jobs
    assert (header["sessions"], header["swing_sessions"], header["jobs"]) == (3, 30, 8)
    assert cut.checkpoint.header() == header and len(cut.checkpoint.read()[1]) == 3

    with cut.checkpoint.path.open("a", encoding="utf-8") as f:
        f.write('{"key": ["intraday", "RP')                                             # a line the crash cut short
    resumed, replayed = _checkpointed_run(tmp_path, "cut", monkeypatch, resume=True)
    assert replayed == jobs[3:]                                                         # only the jobs still to do
    assert [dataclasses.asdict(t) for t in resumed._trades] == [dataclasses.asdict(t) for t in clean._trades]
    assert not resumed.checkpoint.path.exists()


def test_a_checkpoint_from_other_settings_or_code_is_replayed_afresh(tmp_path, monkeypatch):
    import dataclasses

    from autotradebot.research import runner as runner_module

    dearer = dataclasses.replace(EXACT, slippage_bps=9.0)
    _checkpointed_run(tmp_path, "cut", monkeypatch, fail_on=4)
    _, replayed = _checkpointed_run(tmp_path, "cut", monkeypatch, settings=dearer, resume=True)
    assert len(replayed) == 8                                                           # other costs: replayed afresh

    _checkpointed_run(tmp_path, "cut", monkeypatch, fail_on=4)
    _, replayed = _checkpointed_run(tmp_path, "cut", monkeypatch)
    assert len(replayed) == 8                                                           # a run not resumed: afresh

    _checkpointed_run(tmp_path, "cut", monkeypatch, fail_on=4)
    monkeypatch.setattr(runner_module, "code_hash", lambda: "other code")
    _, replayed = _checkpointed_run(tmp_path, "cut", monkeypatch, resume=True)
    assert len(replayed) == 8                                                           # other replay code: afresh
