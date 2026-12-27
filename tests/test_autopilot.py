"""AutoPilot - hands-off entry gate.

Exits are already automatic (ExitManager); these tests pin down when the pilot
will and will not take the *entry*: trade-type filter, confidence / RR floors,
position + per-day caps, the paper-only-in-live hard gate, and dry-run.
"""

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace

import pytest

from autotradebot.core.enums import AssetClass, PlayStatus, Side, StrategyKind, Timeframe
from autotradebot.core.models import Account, Play, Position
from autotradebot.execution.autopilot import AutoPilot

SILENT = SimpleNamespace(publish=lambda *a, **k: None)


# --------------------------------------------------------------------------- #
#  test doubles
# --------------------------------------------------------------------------- #
class FakeRepo:
    def __init__(self):
        self._open = []
        self.held = set()
        self._closed = []                       # for cooldown_after_loss

    def open_trades(self):
        return list(self._open)

    def recent_trades(self, limit=100):
        return list(self._closed)[:limit]

    def trades_on(self, day):
        return list(self._closed)

    def get_open_trade_for_symbol(self, sym):
        return {"symbol": sym} if sym in self.held else None


class FailingRepo(FakeRepo):
    """A repository whose named reads raise, the way a locked or vanished database does."""

    def __init__(self, *failing):
        super().__init__()
        self.failing = set(failing)

    def _read(self, name):
        if name in self.failing:
            raise RuntimeError("database is locked")

    def open_trades(self):
        self._read("open_trades")
        return super().open_trades()

    def trades_on(self, day):
        self._read("trades_on")
        return super().trades_on(day)

    def get_open_trade_for_symbol(self, sym):
        self._read("get_open_trade_for_symbol")
        return super().get_open_trade_for_symbol(sym)


class FakeEngine:
    def __init__(self, mode="paper", equity=100_000.0):
        self.mode = mode
        self.repo = FakeRepo()
        self._account = Account(account_id="SIM", equity=equity)
        self.working = []                       # entry orders sent but not filled
        self.fill_later = False                 # approve_play leaves the entry working
        self.assess_calls = []
        self.approved = []
        self.can_execute = True
        self.est_risk = 200.0
        self.gross = 0.0                        # dollars already in positions
        self.records = {}                       # replayed strategy records
        self.live = {}                          # closed real trades by strategy (live_stats)
        self._plays = {}                        # pid -> Play, populated by _run

    def assess_play(self, pid):
        self.assess_calls.append(pid)
        return {
            "ok": True,
            "can_execute": self.can_execute,
            "reasons": [] if self.can_execute else ["not executable in this session"],
            "order_preview": {"qty": 10, "est_risk": self.est_risk, "est_cost": 1_000.0},
        }

    def gross_exposure(self):
        return self.gross

    def strategy_record(self, key):
        return self.records.get(key)

    def live_stats(self):
        return self.live

    def approve_play(self, pid, operator="operator"):
        self.approved.append((pid, operator))
        tid = f"trade_{pid}"
        pl = self._plays.get(pid)
        if self.fill_later:
            self.working.append({"order_id": f"o_{pid}", "play_id": pid, "symbol": pl.symbol,
                                 "strategy": pl.strategy, "timeframe": pl.timeframe.value, "qty": 10,
                                 "risk": self.est_risk})
            return {"ok": True, "status": "WORKING"}
        # an open position whose $-risk equals est_risk (entry 100, stop 80, x10)
        self.repo._open.append({
            "id": tid, "symbol": getattr(pl, "symbol", "X"),
            "strategy": getattr(pl, "strategy", "opening_range_breakout"),
            "timeframe": getattr(getattr(pl, "timeframe", None), "value", "INTRADAY"),
            "entry_price": 100.0,
            "initial_stop_price": 100.0 - self.est_risk / 10.0, "quantity": 10,
        })
        return {"ok": True, "trade_id": tid}

    def working_entries(self):
        return list(self.working)

    def approved_ids(self):
        return [pid for pid, _ in self.approved]


def _cfg(**over):
    base = dict(
        enabled=True, allow_live=False, trade_types=["INTRADAY"],
        min_confidence=0.6, min_reward_risk=2.0, max_auto_positions=2,
        max_auto_trades_per_day=3, max_open_risk_pct=4.0,
        require_catalyst=False, dry_run=False,
        # cap tests below isolate one cap at a time; keep these wide open
        max_per_strategy=99, max_new_per_cycle=99, cooldown_after_loss=False,
        min_confirmations=1, skip_noise=[], require_proven=False,
        min_minutes_to_close=0,             # the clock-of-day rule has a test of its own
    )
    base.update(over)
    return SimpleNamespace(**base)


def mkplay(sym="AAA", *, tf=Timeframe.INTRADAY, conf=0.75, entry=100.0, stop=98.0,
           target=106.0, kind=StrategyKind.TECHNICAL, sector="Technology", tags=None):
    return Play(
        symbol=sym, side=Side.LONG, strategy="opening_range_breakout", kind=kind,
        timeframe=tf, entry=entry, stop=stop, targets=[target], confidence=conf,
        rationale="x", explanation="x", evidence={}, tags=tags or ["intraday"],
        asset_class=AssetClass.EQUITY, sector=sector,
    )


def _run(ap, *plays):
    d = {p.id: p for p in plays}
    eng = getattr(ap, "engine", None)
    if eng is not None and hasattr(eng, "_plays"):
        eng._plays.update(d)
    return ap.consider(d)


# --------------------------------------------------------------------------- #
def test_happy_path_enters_via_approve():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(), bus=SILENT)
    p = mkplay()
    acts = _run(ap, p)
    assert eng.approved == [(p.id, "autopilot")]
    assert acts and acts[0]["action"] == "entered"
    assert ap.status()["auto_trades_today"] == 1


def test_an_entry_is_reported_at_the_size_the_engine_sent_not_the_preview():
    published = []
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(), bus=SimpleNamespace(publish=lambda topic, **k: published.append((topic, k))))
    # the preview said 10 shares risking 200; the engine's last look re-priced the limit and re-sized it
    eng.approve_play = lambda pid, operator="operator": {"ok": True, "status": "WORKING", "qty": 8, "est_risk": 190.0}
    acts = _run(ap, mkplay())
    assert (acts[0]["action"], acts[0]["qty"], acts[0]["risk"]) == ("entered", 8, 190.0)
    assert [(k["qty"], k["est_risk"]) for t, k in published if t == "autopilot.entered"] == [(8, 190.0)]


def test_disabled_is_a_noop():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(enabled=False), bus=SILENT)
    assert _run(ap, mkplay()) == []
    assert eng.approved == []


def test_trade_type_filter_blocks_swing_when_only_intraday():
    eng = FakeEngine()
    _run(AutoPilot(eng, _cfg(trade_types=["INTRADAY"]), bus=SILENT), mkplay(tf=Timeframe.SWING))
    assert eng.approved == []

    eng2 = FakeEngine()
    p = mkplay(tf=Timeframe.SWING)
    _run(AutoPilot(eng2, _cfg(trade_types=["INTRADAY", "SWING"]), bus=SILENT), p)
    assert eng2.approved_ids() == [p.id]


def test_confidence_and_rr_floors():
    eng = FakeEngine()
    _run(AutoPilot(eng, _cfg(min_confidence=0.8), bus=SILENT), mkplay(conf=0.7))
    assert eng.approved == []
    # RR = (106-100)/(100-98) = 3.0 ; require 4:1 -> skip
    _run(AutoPilot(eng, _cfg(min_reward_risk=4.0), bus=SILENT), mkplay())
    assert eng.approved == []


def test_autopilots_own_boxes_cap_what_the_filters_put_on_the_board():
    from types import SimpleNamespace

    eng = FakeEngine()
    eng.filters = SimpleNamespace(timeframes=["INTRADAY", "SWING"])          # day plays are scanned and shown...
    ap = AutoPilot(eng, _cfg(trade_types=["SWING", "PAIRS"], min_confidence=0.5, min_swing_confidence=0.5),
                   bus=SILENT)
    day, swing = mkplay(sym="DAY", conf=0.7), mkplay(sym="SWG", tf=Timeframe.SWING, conf=0.6)
    assert ap.play_types() == ["SWING"] and ap.effective_trade_types() == ["SWING", "PAIRS"]
    _run(ap, day, swing)
    assert eng.approved_ids() == [swing.id]                                  # ...but only the swing is taken
    assert "switched off" in ap.verdict(day) and "own boxes" in ap.verdict(day)
    assert ap.status()["own_trade_types"] == ["SWING", "PAIRS"] and ap.status()["trade_types"] == ["SWING", "PAIRS"]

    ap.configure(trade_types=["INTRADAY", "SWING", "PAIRS"])
    assert ap.play_types() == ["INTRADAY", "SWING"]
    eng.filters = SimpleNamespace(timeframes=["SWING"])                     # the filter bar still caps it too
    assert ap.play_types() == ["SWING"]


def test_no_new_day_trades_in_the_last_minutes_before_the_close(monkeypatch):
    from autotradebot.execution import autopilot as module

    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(trade_types=["INTRADAY", "SWING"], min_minutes_to_close=30), bus=SILENT)
    monkeypatch.setattr(module.clock, "minutes_to_close", lambda ts=None: 20.0)
    day, swing = mkplay(sym="DAY"), mkplay(sym="SWG", tf=Timeframe.SWING, conf=0.7)
    _run(ap, day, swing)
    assert eng.approved_ids() == [swing.id]                                  # the swing trade has all week
    assert "minutes to the close" in ap.verdict(day) and ap.status()["min_minutes_to_close"] == 30
    ap.configure(min_minutes_to_close=0)                                     # off: the day trade goes
    _run(ap, day)
    assert eng.approved_ids() == [swing.id, day.id]


def test_swing_plays_have_a_confidence_floor_of_their_own():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(trade_types=["INTRADAY", "SWING"], min_confidence=0.62, min_swing_confidence=0.5),
                   bus=SILENT)
    swing = mkplay(sym="SWG", tf=Timeframe.SWING, conf=0.55)      # a Bollinger fade's flat confidence
    day = mkplay(sym="DAY", conf=0.55)
    _run(ap, swing, day)
    assert eng.approved_ids() == [swing.id]                        # the day trade misses 0.62, the swing clears 0.5
    assert "swing floor" not in ap.verdict(day) and "0.62" in ap.verdict(day)
    strict = AutoPilot(FakeEngine(), _cfg(trade_types=["SWING"], min_swing_confidence=0.6), bus=SILENT)
    p = mkplay(sym="SWG", tf=Timeframe.SWING, conf=0.55)
    assert _run(strict, p) == [] and "swing floor" in strict.verdict(p)
    strict.configure(min_swing_confidence=0.5)
    assert strict.to_runtime()["min_swing_confidence"] == 0.5 and strict.status()["min_swing_confidence"] == 0.5


def test_fundamental_plays_are_never_auto_traded():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(trade_types=["INTRADAY", "SWING"]), bus=SILENT)
    _run(ap, mkplay(kind=StrategyKind.FUNDAMENTAL, tf=Timeframe.SWING))
    assert eng.approved == []


def test_already_holding_symbol_is_skipped():
    eng = FakeEngine()
    eng.repo.held.add("AAA")
    _run(AutoPilot(eng, _cfg(), bus=SILENT), mkplay(sym="AAA"))
    assert eng.approved == []


def test_position_cap():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(max_auto_positions=1), bus=SILENT)
    _run(ap, mkplay(sym="AAA"), mkplay(sym="BBB"))
    assert len(eng.approved) == 1


def test_per_day_cap():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(max_auto_trades_per_day=2, max_auto_positions=9), bus=SILENT)
    _run(ap, *[mkplay(sym=f"S{i}") for i in range(5)])
    assert len(eng.approved) == 2
    assert ap.status()["auto_trades_today"] == 2


def test_open_risk_cap():
    eng = FakeEngine(equity=10_000.0)          # 4% => $400 budget, est_risk 200 each
    ap = AutoPilot(eng, _cfg(max_open_risk_pct=4.0, max_auto_positions=9), bus=SILENT)
    _run(ap, *[mkplay(sym=f"S{i}") for i in range(4)])
    assert len(eng.approved) == 2              # 200 + 200 == 400 ok; 3rd would be 600 > 400


def test_an_entry_booked_while_a_play_is_assessed_still_counts_against_the_open_risk_cap():
    """The order sync books one of Autopilot's working entries while the engine assesses the next play: the
    entries are read before the trades, so it counts - working, or in the records - and never as neither."""
    eng = FakeEngine(equity=10_000.0)          # 4% => $400 of open auto-risk; the new play risks $200
    ap = AutoPilot(eng, _cfg(max_open_risk_pct=4.0, max_auto_positions=9), bus=SILENT)
    eng.working = [{"order_id": "o1", "play_id": "play_w", "symbol": "T09", "strategy": "opening_range_breakout",
                    "timeframe": "INTRADAY", "qty": 10, "risk": 300.0}]
    ap._auto_play_ids.add("play_w")
    assess = eng.assess_play

    def booked_meanwhile(pid):
        if eng.working:                        # its fill is booked as the play is assessed: $300 at its stop
            eng.working = []
            eng.repo._open.append({"id": "t_w", "play_id": "play_w", "symbol": "T09",
                                   "strategy": "opening_range_breakout", "timeframe": "INTRADAY",
                                   "entry_price": 100.0, "initial_stop_price": 70.0, "quantity": 10})
        return assess(pid)

    eng.assess_play = booked_meanwhile
    p = mkplay(sym="AAA")
    _run(ap, p)
    assert eng.approved == [] and "aggregate open auto-risk" in ap._last_reason[p.id]   # 300 + 200 > 400


def test_max_new_per_cycle_prevents_bursts():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(max_new_per_cycle=1, max_auto_positions=9,
                             max_auto_trades_per_day=9), bus=SILENT)
    _run(ap, *[mkplay(sym=f"S{i}") for i in range(5)])
    assert len(eng.approved) == 1             # only one entry this cycle
    _run(ap, *[mkplay(sym=f"T{i}") for i in range(5)])
    assert len(eng.approved) == 2             # one more next cycle


def test_max_per_strategy_cap():
    eng = FakeEngine()
    # already holding two 'sr_bounce' auto trades
    eng.repo._open += [
        {"id": "t1", "symbol": "AA", "strategy": "sr_bounce", "entry_price": 100.0,
         "initial_stop_price": 98.0, "quantity": 10},
        {"id": "t2", "symbol": "BB", "strategy": "sr_bounce", "entry_price": 100.0,
         "initial_stop_price": 98.0, "quantity": 10},
    ]
    ap = AutoPilot(eng, _cfg(max_per_strategy=2, max_auto_positions=9), bus=SILENT)
    ap._auto_trade_ids |= {"t1", "t2"}
    p = mkplay(sym="CC")
    p.strategy = "sr_bounce"
    _run(ap, p)
    assert eng.approved == []                 # 3rd sr_bounce blocked
    q = mkplay(sym="DD"); q.strategy = "vwap_reclaim"
    _run(ap, q)
    assert eng.approved_ids() == [q.id]       # a different strategy still goes


def test_cooldown_after_loss_skips_a_stopped_name():
    eng = FakeEngine()
    from autotradebot.util import clock
    eng.repo._closed = [{
        "symbol": "AAA", "status": "CLOSED",
        "session_date": clock.session_date().isoformat(),
        "realized_pl": -100.0,
    }]
    ap = AutoPilot(eng, _cfg(cooldown_after_loss=True), bus=SILENT)
    _run(ap, mkplay(sym="AAA"))
    assert eng.approved == []
    # a winner earlier today does NOT trigger the cooldown
    eng.repo._closed[0]["realized_pl"] = 50.0
    _run(ap, mkplay(sym="AAA"))
    assert eng.approved_ids() and eng.approved_ids()[0].startswith("play_")


def test_the_cooldown_counts_a_position_opened_yesterday_and_stopped_out_today(repo):
    """The cooldown goes by the session a trade closed in: a position held overnight and stopped out
    this morning cools the ticker off, one stopped out yesterday doesn't. The repository's own read of
    the session's trades is used, so the test holds for how it really lists them."""
    import datetime as dt
    from autotradebot.persistence.db import session_scope
    from autotradebot.persistence.models_orm import Trade
    from autotradebot.util import clock

    today = clock.session_date()
    yesterday = clock.prev_trading_day(today)

    def ny(day, hour):
        return dt.datetime.combine(day, dt.time(hour, 0), tzinfo=clock.NY)

    def stopped_out(sym, opened, closed):
        tid = repo.open_trade(mkplay(sym=sym, tf=Timeframe.SWING), 100.0, 10, "paper")
        with session_scope() as s:                       # entered on an earlier session
            t = s.get(Trade, tid)
            t.entry_time = ny(opened, 15).astimezone(dt.timezone.utc).replace(tzinfo=None)
            t.session_date = opened
        repo.close_trade(tid, 98.0, "stop", exit_time=ny(closed, 10))
        return tid

    tids = [stopped_out("OVA", yesterday, today), stopped_out("OVB", clock.prev_trading_day(yesterday), yesterday)]
    try:
        eng = FakeEngine()
        eng.repo.trades_on = repo.trades_on              # trades opened or closed in a session
        ap = AutoPilot(eng, _cfg(cooldown_after_loss=True, max_daily_loss_pct=0.0, max_giveback_pct=0.0),
                       bus=SILENT)
        held = mkplay(sym="OVA")
        _run(ap, held)
        assert eng.approved == []
        assert "already stopped out today - cooling off" in ap.verdict(held)
        earlier = mkplay(sym="OVB")
        _run(ap, earlier)
        assert eng.approved_ids() == [earlier.id]
    finally:                                             # the test database is shared by the whole run
        for tid in tids:
            repo.delete_trade(tid)


def test_live_mode_paper_only_gate():
    eng = FakeEngine(mode="live")
    published = []
    bus = SimpleNamespace(publish=lambda topic, **k: published.append((topic, k)))
    ap = AutoPilot(eng, _cfg(allow_live=False), bus=bus)
    assert _run(ap, mkplay()) == []
    assert eng.approved == []
    assert any(t == "autopilot.blocked" for t, _ in published)
    assert ap.status()["effective"] is False

    eng2 = FakeEngine(mode="live")
    eng2.records["opening_range_breakout"] = {"trades": 40, "expectancy_r": 0.20}   # real money wants proof
    p = mkplay()
    _run(AutoPilot(eng2, _cfg(allow_live=True), bus=SILENT), p)
    assert eng2.approved_ids() == [p.id]


def test_a_live_venue_needs_allow_live_whatever_the_mode_says(session_open):
    # the gate follows where orders actually go: the live account is held to allow_live even if the mode says paper
    eng = FakeEngine()
    eng._venue = "ibkr-live"
    ap = AutoPilot(eng, _cfg(allow_live=False), bus=SILENT)
    p = mkplay()
    assert _run(ap, p) == [] and eng.approved == []
    status = ap.status()
    assert status["effective"] is False and "allow_live" in status["blocked_note"]
    assert ap.day_mode_active(market_open=True) is False

    eng._venue = "ibkr-paper"                                                   # the paper account: taken
    _run(ap, p)
    assert eng.approved_ids() == [p.id]


def test_with_real_money_proof_is_asked_for_whatever_the_setting_says():
    paper, live = FakeEngine(), FakeEngine(mode="live")
    terms = dict(allow_live=True, require_proven=False, min_replay_trades=30, min_replay_expectancy_r=0.05)
    on_paper, with_money = AutoPilot(paper, _cfg(**terms), bus=SILENT), AutoPilot(live, _cfg(**terms), bus=SILENT)
    p, q = mkplay(), mkplay()
    _run(on_paper, p)
    _run(with_money, q)
    assert paper.approved_ids() == [p.id] and live.approved == []              # practice on paper; never with money
    assert "replay" in with_money.verdict(q)
    status = with_money.status()
    assert status["proof_required"] and status["proof_forced"] and status["require_proven"] is False
    assert not on_paper.status()["proof_required"] and not on_paper.status()["proof_forced"]

    live.records["opening_range_breakout"] = {"trades": 40, "expectancy_r": 0.20}
    _run(with_money, q)
    assert live.approved_ids() == [q.id]                                        # proven: taken
    live.mode = "paper"
    assert not with_money.proof_required                                        # back on paper the choice applies again


def test_dry_run_places_nothing():
    eng = FakeEngine()
    acts = _run(AutoPilot(eng, _cfg(dry_run=True), bus=SILENT), mkplay())
    assert eng.approved == []
    assert acts and acts[0]["action"] == "would_enter"


def test_not_executable_from_engine_is_skipped():
    eng = FakeEngine()
    eng.can_execute = False
    ap = AutoPilot(eng, _cfg(), bus=SILENT)
    _run(ap, mkplay())
    assert eng.approved == []
    assert eng.assess_calls, "it should have asked the engine"


def test_a_play_it_tried_and_was_refused_says_so_on_its_row():
    heard = []
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(), bus=SimpleNamespace(publish=lambda topic, **kw: heard.append((topic, kw))))
    unassessed, unsent, entered, untried = mkplay(sym="AAA"), mkplay(sym="BBB"), mkplay(sym="CCC"), mkplay(sym="DDD")
    eng.can_execute = False
    _run(ap, unassessed)                                                        # the engine's assessment refuses it
    eng.can_execute = True
    eng.approve_play = lambda pid, operator="operator": {"ok": False, "reason": "the broker refused the order"}
    _run(ap, unsent)                                                            # the order is refused
    del eng.approve_play
    _run(ap, entered)

    bars = {p.symbol: ap.decorate_play(p.to_row())["autopilot"] for p in (unassessed, unsent, entered, untried)}
    assert bars["AAA"]["skipped"] and bars["AAA"]["reason"] == "not executable in this session"
    assert bars["BBB"]["skipped"] and bars["BBB"]["reason"] == "the broker refused the order"
    assert [kw["play_id"] for topic, kw in heard if topic == "autopilot.skipped"] == [unassessed.id, unsent.id]
    assert bars["CCC"]["acted"] and not bars["CCC"]["skipped"]                 # taken, not skipped
    assert not bars["DDD"]["acted"] and not bars["DDD"]["skipped"]             # never looked at
    ap.settings_changed()                                                       # judged again on the next pass
    assert not ap.decorate_play(unassessed.to_row())["autopilot"]["skipped"]


def test_a_refusal_at_the_assessment_or_the_last_look_is_logged_and_kept_with_how_the_play_stood(caplog):
    """A play the engine's assessment refuses, or the last look before the order, isn't looked at again until a
    setting changes: the reason goes in the log, and on the play's row with the play as it was then."""
    import logging

    eng = FakeEngine()
    noted = []
    eng.repo.note_refusal = lambda play, note: noted.append((play.id, note))
    ap = AutoPilot(eng, _cfg(), bus=SILENT)
    unassessed, unsent = mkplay(sym="AAA", conf=0.81), mkplay(sym="BBB", target=105.0)
    unassessed.confirmations, unsent.confirmations, unsent.noise = 3, 2, ["conflict"]
    eng.can_execute = False
    with caplog.at_level(logging.INFO, logger="autotradebot.execution.autopilot"):
        _run(ap, unassessed)
        eng.can_execute = True
        eng.approve_play = lambda pid, operator="operator": {"ok": False, "reason": "the spread is too dear to cross"}
        _run(ap, unsent)
    said = [r.getMessage() for r in caplog.records if r.levelname == "INFO"]
    assert ("autopilot refused LONG AAA (opening_range_breakout) at the assessment: not executable in this session"
            in said)
    assert ("autopilot refused LONG BBB (opening_range_breakout) at the last look: the spread is too dear to cross"
            in said)
    assert [pid for pid, _ in noted] == [unassessed.id, unsent.id]
    (_, first), (_, second) = noted
    assert first.pop("at") and second.pop("at")
    assert first == {"stage": "assessment", "reason": "not executable in this session", "confidence": 0.81,
                     "reward_risk": 3.0, "confirmations": 3, "noise": []}
    assert second == {"stage": "last look", "reason": "the spread is too dear to cross", "confidence": 0.75,
                      "reward_risk": 2.5, "confirmations": 2, "noise": ["conflict"]}


def test_configure_updates_and_persists():
    calls = []
    ap = AutoPilot(FakeEngine(), _cfg(), bus=SILENT, persist=lambda: calls.append(1))
    st = ap.configure(trade_types=["INTRADAY", "SWING"], min_confidence=0.7, dry_run=True)
    assert st["trade_types"] == ["INTRADAY", "SWING"]
    assert st["min_confidence"] == 0.7 and st["dry_run"] is True
    assert calls, "configure() should persist"


def test_day_mode_active_truth_table():
    ap = AutoPilot(FakeEngine(), _cfg(enabled=False, trade_types=["INTRADAY"]), bus=SILENT)
    assert ap.day_mode_active(market_open=True) is False          # disabled
    ap.configure(enabled=True)
    assert ap.day_mode_active(market_open=True) is True
    assert ap.day_mode_active(market_open=False) is False         # session closed
    ap.configure(trade_types=["SWING"])
    assert ap.day_mode_active(market_open=True) is False          # day trades not enabled
    # live gate: enabled in live without allow_live -> not active
    eng_live = FakeEngine(mode="live")
    ap_live = AutoPilot(eng_live, _cfg(enabled=True, allow_live=False, trade_types=["INTRADAY"]), bus=SILENT)
    assert ap_live.day_mode_active(market_open=True) is False


# --------------------------------------------------------------------------- #
#  orders still working
# --------------------------------------------------------------------------- #
def test_an_entry_still_working_counts_as_a_position_and_so_does_its_late_fill():
    eng = FakeEngine()
    eng.fill_later = True
    ap = AutoPilot(eng, _cfg(max_auto_positions=1), bus=SILENT)
    first = mkplay(sym="AAA")
    _run(ap, first)
    _run(ap, mkplay(sym="BBB"))
    assert eng.approved_ids() == [first.id] and ap.status()["open_auto_positions"] == 1

    # the fill lands after approve_play returned, so its trade only carries the play id
    eng.working.clear()
    eng.repo._open.append({"id": "late", "play_id": first.id, "symbol": "AAA", "strategy": first.strategy,
                           "entry_price": 100.0, "initial_stop_price": 80.0, "quantity": 10})
    _run(ap, mkplay(sym="CCC"))
    assert eng.approved_ids() == [first.id] and ap.status()["open_auto_positions"] == 1


def test_no_entry_while_an_order_for_the_symbol_is_working():
    eng = FakeEngine()
    eng.working.append({"order_id": "o1", "play_id": "someone_elses", "symbol": "AAA",
                        "strategy": "vwap_reclaim", "qty": 10, "risk": 20.0})
    _run(AutoPilot(eng, _cfg(), bus=SILENT), mkplay(sym="AAA"))
    assert eng.approved == []


def test_no_entry_in_a_symbol_the_account_already_holds():
    eng = FakeEngine()
    eng._account.positions.append(Position(symbol="AAA", quantity=500, avg_price=5.0))
    _run(AutoPilot(eng, _cfg(), bus=SILENT), mkplay(sym="AAA"))
    assert eng.approved == []


def test_autopilot_never_puts_more_than_the_account_into_positions():
    eng = FakeEngine(equity=100_000.0)
    eng.gross = 99_500.0                         # positions already use almost the whole account
    ap = AutoPilot(eng, _cfg(max_gross_exposure_pct=100.0), bus=SILENT)
    _run(ap, mkplay(sym="AAA"))
    assert eng.approved == []
    eng.gross = 50_000.0
    p = mkplay(sym="BBB")
    _run(ap, p)
    assert eng.approved_ids() == [p.id]


# --------------------------------------------------------------------------- #
#  noise
# --------------------------------------------------------------------------- #
def test_autopilot_skips_plays_flagged_by_the_noise_checks_switched_on():
    eng = FakeEngine()
    p = mkplay(sym="AAA")
    p.noise = ["against_trend"]
    _run(AutoPilot(eng, _cfg(skip_noise=["against_trend"]), bus=SILENT), p)
    assert eng.approved == []
    q = mkplay(sym="BBB")
    q.noise = ["against_trend"]
    _run(AutoPilot(eng, _cfg(skip_noise=["conflict"]), bus=SILENT), q)
    assert eng.approved_ids() == [q.id]


def test_a_day_trade_setup_must_show_up_twice_before_autopilot_takes_it():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(min_confirmations=2), bus=SILENT)
    p = mkplay()
    _run(ap, p)
    assert eng.approved == []
    p.confirmations = 2
    _run(ap, p)
    assert eng.approved_ids() == [p.id]


def test_counting_confirmations_on_candles_is_a_setting_that_is_remembered():
    ap = AutoPilot(FakeEngine(), _cfg(), bus=SILENT)
    assert ap.confirm_on_new_candle and ap.status()["confirm_on_new_candle"]     # on unless config says otherwise
    ap.configure(confirm_on_new_candle=False)
    assert ap.to_runtime()["confirm_on_new_candle"] is False and not ap.status()["confirm_on_new_candle"]
    other = AutoPilot(FakeEngine(), _cfg(), bus=SILENT)
    other.load_runtime(ap.to_runtime())
    assert other.confirm_on_new_candle is False
    assert AutoPilot(FakeEngine(), _cfg(confirm_on_new_candle=False), bus=SILENT).confirm_on_new_candle is False


def test_the_exposure_ceiling_is_a_share_of_the_trading_capital_margin_included():
    eng = FakeEngine()
    eng.exposure_ceiling = lambda: 340_000.0                     # worth 100k, with margin: 340k all told
    ap = AutoPilot(eng, _cfg(max_gross_exposure_pct=100.0), bus=SILENT)
    assert ap.exposure_ceiling(100_000.0) == 340_000.0          # past the account's value: margin is allowed
    ap.configure(max_gross_exposure_pct=80)
    assert ap.exposure_ceiling(100_000.0) == pytest.approx(272_000.0)   # a buffer under the broker's own limit
    ap.configure(max_gross_exposure_pct=400)                    # the capital has the margin in it already
    assert ap.max_gross_exposure_pct == 100.0
    again = AutoPilot(eng, _cfg(max_gross_exposure_pct=100.0), bus=SILENT)
    again.load_runtime({"max_gross_exposure_pct": 150})          # an older file's value
    assert again.max_gross_exposure_pct == 100.0
    assert AutoPilot(FakeEngine(), _cfg(max_gross_exposure_pct=100.0), bus=SILENT).exposure_ceiling(100_000.0) == 100_000.0


def test_autopilot_takes_only_the_setups_named_and_remembers_them():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(), bus=SILENT)
    assert ap.strategies == [] and ap.status()["strategies"] == []             # none named: every setup
    ap.configure(strategies=["abcd_pattern", "abcd_pattern", " "])
    assert ap.strategies == ["abcd_pattern"]
    other = mkplay()                                                             # an opening range breakout
    assert "setups Autopilot takes" in ap._play_check(*ap._facts(other))
    named = mkplay("BBB")
    named.strategy = "abcd_pattern"
    _run(ap, other, named)
    assert eng.approved_ids() == [named.id]
    again = AutoPilot(FakeEngine(), _cfg(), bus=SILENT)
    again.load_runtime(ap.to_runtime())
    assert again.strategies == ["abcd_pattern"]
    again.load_runtime({"strategies": "abcd_pattern"})                           # not a list: left as it was
    assert again.strategies == ["abcd_pattern"]
    ap.configure(strategies=[])
    assert ap.strategies == [] and ap._play_check(*ap._facts(other)) is None
    assert AutoPilot(FakeEngine(), _cfg(strategies=["abcd_pattern"]), bus=SILENT).strategies == ["abcd_pattern"]


def test_autopilot_only_trades_strategies_the_replay_has_proven():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(require_proven=True, min_replay_trades=30, min_replay_expectancy_r=0.05), bus=SILENT)
    p = mkplay()
    _run(ap, p)
    assert eng.approved == []                                                   # never replayed
    eng.records["opening_range_breakout"] = {"trades": 40, "expectancy_r": -0.10}
    _run(ap, p)
    assert eng.approved == []                                                   # replayed, and it lost
    eng.records["opening_range_breakout"] = {"trades": 40, "expectancy_r": 0.20}
    _run(ap, p)
    assert eng.approved_ids() == [p.id]


def test_autopilot_wants_a_strategy_to_have_made_money_in_the_held_out_sessions_too():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(require_proven=True, min_replay_trades=30, min_replay_expectancy_r=0.05), bus=SILENT)
    p = mkplay()
    record = {"trades": 40, "expectancy_r": 0.20}
    for held in ({"trades": 12, "expectancy_r": -0.10}, {"trades": 4, "expectancy_r": 0.50}):
        eng.records["opening_range_breakout"] = {**record, "out_of_sample": held}
        _run(ap, p)
        assert eng.approved == []
    assert "held-out" in ap.verdict(p)
    eng.records["opening_range_breakout"] = {**record, "out_of_sample": {"trades": 12, "expectancy_r": 0.10}}
    _run(ap, p)
    assert eng.approved_ids() == [p.id]


def test_autopilot_skips_a_statistical_noise_flag_once_the_replay_shows_it_helps():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(), bus=SILENT)
    p = mkplay()
    p.noise = ["not_trending"]
    eng.learned_skips = lambda: ["not_trending"]
    _run(ap, p)
    assert eng.approved == [] and ap.status()["learned_skip_noise"] == ["not_trending"]
    eng.learned_skips = lambda: []
    _run(ap, p)
    assert eng.approved_ids() == [p.id]


def test_autopilot_can_be_told_to_take_pairs_only():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(), bus=SILENT)
    ap.configure(trade_types=["PAIRS", "OPTIONS"])
    assert ap.trade_types == ["PAIRS"]
    _run(ap, mkplay())
    assert eng.approved == []                                                   # plays aren't pairs


def test_a_save_with_no_kind_of_trade_to_take_is_refused_and_changes_nothing():
    calls = []
    ap = AutoPilot(FakeEngine(), _cfg(enabled=False, trade_types=["SWING"]), bus=SILENT,
                   persist=lambda: calls.append(1))
    for none in ([], ["OPTIONS"], "INTRADAY"):
        with pytest.raises(ValueError, match="at least one kind of trade"):
            ap.configure(enabled=True, trade_types=none, min_confidence=0.8)
    assert ap.trade_types == ["SWING"] and not ap.enabled and ap.min_confidence != 0.8 and not calls
    assert ap.configure(trade_types=None)["own_trade_types"] == ["SWING"]        # not named in the save: as it was


# --------------------------------------------------------------------------- #
#  the daily loss stop (Aziz: a daily maximum loss - live to trade another day)
# --------------------------------------------------------------------------- #
def _closed(symbol, pl, broker="paper", timeframe="INTRADAY"):
    return {"id": f"t_{symbol}", "symbol": symbol, "status": "CLOSED", "realized_pl": pl, "broker": broker,
            "session_date": "2000-01-01", "timeframe": timeframe}


def test_the_daily_loss_limit_stops_new_entries_for_the_session():
    eng = FakeEngine(equity=10_000.0)                      # 2% of equity = $200
    eng.repo._closed = [_closed("AAA", -150.0), _closed("BBB", -60.0)]
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    p = mkplay(sym="CCC")
    assert _run(ap, p) == [] and eng.approved == []
    st = ap.status()
    assert st["daily_loss_stop"] and st["realized_today"] == -210.0
    assert "daily limit" in ap.verdict(p)
    # a loss short of the limit, or the limit switched off, changes nothing
    eng2 = FakeEngine(equity=10_000.0)
    eng2.repo._closed = [_closed("AAA", -150.0)]
    ap2 = AutoPilot(eng2, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    assert len(_run(ap2, mkplay(sym="CCC"))) == 1 and not ap2.status()["daily_loss_stop"]
    eng3 = FakeEngine(equity=10_000.0)
    eng3.repo._closed = [_closed("AAA", -900.0)]
    ap3 = AutoPilot(eng3, _cfg(max_daily_loss_pct=0.0), bus=SILENT)
    assert len(_run(ap3, mkplay(sym="CCC"))) == 1


def test_the_daily_loss_counts_only_the_venue_autopilot_trades_on(session_open):
    eng = FakeEngine(equity=10_000.0)
    eng._venue = "ibkr-paper"
    eng.repo._closed = [_closed("AAA", -500.0, broker="paper"), _closed("BBB", -50.0, broker="ibkr-paper")]
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    assert len(_run(ap, mkplay(sym="CCC"))) == 1
    assert ap.status()["realized_today"] == -50.0


def test_the_give_back_rule_stops_the_day_once_a_gain_is_mostly_gone():
    eng = FakeEngine(equity=10_000.0)                      # floor: a peak of at least 0.25% = $25
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=0.0, max_giveback_pct=30.0, giveback_floor_pct=0.25), bus=SILENT)
    eng.repo._closed = [_closed("AAA", 200.0)]
    assert len(_run(ap, mkplay(sym="BBB"))) == 1 and ap.status()["peak_realized"] == 200.0
    ap._realized = (float("-inf"), 0.0)                    # forget the cached figure
    eng.repo._closed = [_closed("AAA", 200.0), _closed("BBB", -50.0)]   # 150 left: 25% given back
    assert len(_run(ap, mkplay(sym="CCC"))) == 1
    ap._realized = (float("-inf"), 0.0)
    eng.repo._closed = [_closed("AAA", 200.0), _closed("BBB", -50.0), _closed("CCC", -20.0)]   # 130 left: 35%
    p = mkplay(sym="DDD")
    assert _run(ap, p) == [] and "give-back" in ap.verdict(p) and ap.status()["daily_loss_stop"]
    assert not ap.decorate_play({"id": "x", "timeframe": "INTRADAY", "confidence": 0.9, "reward_risk": 3,
                                 "kind": "TECHNICAL", "status": "PROPOSED", "noise": [], "confirmations": 5,
                                 "strategy": "opening_range_breakout"})["autopilot"]["eligible"]
    # a small gain that fades is noise, not a give-back
    eng2 = FakeEngine(equity=10_000.0)
    ap2 = AutoPilot(eng2, _cfg(max_daily_loss_pct=0.0, max_giveback_pct=30.0, giveback_floor_pct=0.25), bus=SILENT)
    eng2.repo._closed = [_closed("AAA", 20.0)]
    _run(ap2, mkplay(sym="BBB"))
    ap2._realized = (float("-inf"), 0.0)
    eng2.repo._closed = [_closed("AAA", 20.0), _closed("BBB", -15.0)]
    assert len(_run(ap2, mkplay(sym="CCC"))) == 1


def test_the_daily_loss_limit_is_tunable_and_remembered():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    ap.configure(max_daily_loss_pct=3.5, max_giveback_pct=40)
    assert ap.to_runtime()["max_daily_loss_pct"] == 3.5 and ap.to_runtime()["max_giveback_pct"] == 40.0
    other = AutoPilot(FakeEngine(), _cfg(), bus=SILENT)
    other.load_runtime(ap.to_runtime())
    assert other.max_daily_loss_pct == 3.5 and other.max_giveback_pct == 40.0


def test_a_daily_stop_holds_for_the_rest_of_the_day_when_the_pl_recovers(monkeypatch):
    import datetime as dt

    from autotradebot.execution import autopilot as module

    eng = FakeEngine(equity=10_000.0)                      # 2% of equity = $200
    eng.repo._closed = [_closed("AAA", -250.0)]
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    assert _run(ap, mkplay(sym="BBB")) == [] and ap.status()["daily_loss_stop"]
    ap._realized = (float("-inf"), 0.0)
    eng.repo._closed = [_closed("AAA", -250.0), _closed("SWG", 400.0, timeframe="SWING")]   # back above the limit
    p = mkplay(sym="CCC")
    assert _run(ap, p) == [] and eng.approved == []
    st = ap.status()
    assert st["daily_loss_stop"] and "past the daily limit" in st["daily_loss_reason"]
    assert "past the daily limit" in ap.verdict(p)

    ap.configure(max_giveback_pct=40.0)                    # moving a limit lifts nothing the same day
    assert ap.status()["daily_loss_stop"]
    assert _run(ap, mkplay(sym="DDD")) == [] and eng.approved == []
    tomorrow = module.clock.session_date() + dt.timedelta(days=1)
    monkeypatch.setattr(module.clock, "session_date", lambda ts=None: tomorrow)
    eng.repo._closed = []                                  # a new session starts unstopped
    ap._realized = (float("-inf"), 0.0)
    assert not ap.status()["daily_loss_stop"] and ap._loss_stop_reason == "" and ap._day == tomorrow.isoformat()
    assert len(_run(ap, mkplay(sym="FFF"))) == 1


def test_a_daily_stop_survives_a_restart_the_same_day_only():
    import datetime as dt

    from autotradebot.util import clock

    eng = FakeEngine(equity=10_000.0)
    eng.repo._closed = [_closed("AAA", -250.0)]
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    _run(ap, mkplay(sym="BBB"))
    saved = ap.to_runtime()
    assert saved["loss_stop_day"] == clock.session_date().isoformat()

    eng2 = FakeEngine(equity=10_000.0)                     # the restarted app reads no loss (the record isn't back yet)
    again = AutoPilot(eng2, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    again.load_runtime(saved)
    assert _run(again, mkplay(sym="CCC")) == [] and eng2.approved == []
    assert again.status()["daily_loss_stop"] and "past the daily limit" in again.status()["headline"]["text"]

    yesterday = (clock.session_date() - dt.timedelta(days=1)).isoformat()
    fresh = AutoPilot(eng2, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    fresh.load_runtime({**saved, "day": yesterday, "loss_stop_day": yesterday})
    assert len(_run(fresh, mkplay(sym="DDD"))) == 1 and not fresh.status()["daily_loss_stop"]


def test_a_daily_stop_is_lifted_by_the_next_session_not_by_moving_a_limit_the_switch_or_other_settings(monkeypatch):
    eng = FakeEngine(equity=10_000.0)                      # 2% of equity = $200
    eng.repo._closed = [_closed("AAA", -250.0)]
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0, max_giveback_pct=30.0), bus=SILENT)
    assert _run(ap, mkplay(sym="BBB")) == [] and ap.stopped_for_the_day
    eng.repo._closed = []                                  # however the day reads now
    ap._realized = (float("-inf"), 0.0)
    ap.configure(enabled=True)                             # the on/off switch in the header
    ap.configure(min_confidence=0.7, max_daily_loss_pct=2.0, max_giveback_pct=30.0)   # a save that keeps the limits
    assert ap.stopped_for_the_day and _run(ap, mkplay(sym="CCC")) == [] and eng.approved == []
    ap.configure(max_daily_loss_pct=2.5)                   # nor does moving one: a click in a bad hour lifts no stop
    assert ap.stopped_for_the_day and _run(ap, mkplay(sym="DDD")) == [] and eng.approved == []
    from autotradebot.execution import autopilot as module

    tomorrow = module.clock.next_trading_day(module.clock.session_date())
    monkeypatch.setattr(module.clock, "session_date", lambda ts=None: tomorrow)
    eng.repo._closed = [_closed("AAA", -220.0)]            # the next session is judged by the limit as it is now:
    ap._realized = (float("-inf"), 0.0)                    # 2.5% of equity is $250
    assert len(_run(ap, mkplay(sym="EEE"))) == 1 and not ap.stopped_for_the_day


def test_the_give_back_peak_counts_day_trades_only_and_the_loss_limit_counts_everything():
    eng = FakeEngine(equity=10_000.0)                      # give-back floor $25; daily limit $200
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0, max_giveback_pct=30.0, giveback_floor_pct=0.25), bus=SILENT)
    eng.repo._closed = [_closed("SWG", 500.0, timeframe="SWING")]                   # a swing closed at a profit
    assert len(_run(ap, mkplay(sym="AAA"))) == 1 and ap.status()["peak_realized"] == 0.0
    ap._realized = (float("-inf"), 0.0)
    eng.repo._closed += [_closed("AAA", -180.0)]           # an ordinary day-trade loss isn't giving back the swing's gain
    assert len(_run(ap, mkplay(sym="BBB"))) == 1 and not ap.status()["daily_loss_stop"]

    eng2 = FakeEngine(equity=10_000.0)
    ap2 = AutoPilot(eng2, _cfg(max_daily_loss_pct=2.0, max_giveback_pct=30.0, giveback_floor_pct=0.25), bus=SILENT)
    eng2.repo._closed = [_closed("SWG", 500.0, timeframe="SWING"), _closed("AAA", 200.0)]
    assert len(_run(ap2, mkplay(sym="BBB"))) == 1 and ap2.status()["peak_realized"] == 200.0
    ap2._realized = (float("-inf"), 0.0)
    eng2.repo._closed += [_closed("BBB", -70.0)]           # the day trades kept 130 of 200, whatever the swing made
    p = mkplay(sym="CCC")
    assert _run(ap2, p) == [] and "day trades' realized gain has fallen from 200 to 130" in ap2.verdict(p)

    eng3 = FakeEngine(equity=10_000.0)                     # the loss limit still counts a swing trade's loss
    eng3.repo._closed = [_closed("SWG", -250.0, timeframe="SWING")]
    ap3 = AutoPilot(eng3, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    assert _run(ap3, mkplay(sym="AAA")) == [] and ap3.status()["daily_loss_stop"]


def test_proof_also_asks_whether_the_edge_is_luck_drift_or_eaten_by_costs():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(require_proven=True, min_replay_trades=30, min_replay_expectancy_r=0.05,
                             proof_p_value=0.10), bus=SILENT)
    p = mkplay()
    record = {"trades": 40, "expectancy_r": 0.20, "edge_r": 0.18, "p_adjusted": 0.04, "setups_tested": 20}
    for worse, words in (({"p_adjusted": 0.40}, "could be luck"),              # the best of 20 tries proves little
                         ({"edge_r": 0.01}, "own drift"),                      # long in a rising market isn't an edge
                         ({"cost_share": 0.50}, "speed limit")):               # costs past a third of the edge
        eng.records["opening_range_breakout"] = {**record, **worse}
        _run(ap, p)
        assert eng.approved == [] and words in ap.verdict(p)
    eng.records["opening_range_breakout"] = {**record, "cost_share": 0.2}
    _run(ap, p)
    assert eng.approved_ids() == [p.id] and ap.status()["proof_p_value"] == 0.10
    ap.proof_p_value = 0.0                                                     # the luck test switched off
    eng.records["opening_range_breakout"] = {**record, "p_adjusted": 0.9}
    assert ap.proof_missing("opening_range_breakout") is None


def test_one_entry_per_scan_cycle_means_a_scan_of_the_market_not_a_recheck_of_the_board(monkeypatch):
    from autotradebot.execution import autopilot as module

    eng = FakeEngine()
    eng.entry_pace_seconds = lambda timeframe: 60.0 if timeframe == "INTRADAY" else 300.0
    ap = AutoPilot(eng, _cfg(trade_types=["INTRADAY", "SWING"], max_new_per_cycle=1, max_auto_positions=9), bus=SILENT)
    clock_ = {"t": 1000.0}
    monkeypatch.setattr(module.time, "monotonic", lambda: clock_["t"])
    first, second, day = (mkplay(sym="ONE", tf=Timeframe.SWING), mkplay(sym="TWO", tf=Timeframe.SWING),
                          mkplay(sym="DAY"))
    _run(ap, first, second, day)
    assert eng.approved_ids() == [first.id] and "per scan cycle - the next in" in ap.verdict(second)
    clock_["t"] += 15.0                                                       # the 15-second re-check of the board
    _run(ap, first, second, day)
    assert eng.approved_ids() == [first.id]
    clock_["t"] += 50.0                                                       # a fast cycle on: the day trade may go
    _run(ap, first, second, day)
    assert eng.approved_ids() == [first.id, day.id]
    clock_["t"] += 300.0                                                      # a whole regular cycle since the last entry of any kind
    _run(ap, first, second, day)
    assert eng.approved_ids() == [first.id, day.id, second.id]


def test_no_entries_while_prices_cannot_be_read():
    heard = []
    eng = FakeEngine()
    state = {"why": "the login is active somewhere else"}
    eng.prices_refused = lambda: state["why"]
    ap = AutoPilot(eng, _cfg(), bus=SimpleNamespace(publish=lambda topic, **p: heard.append(topic)))
    p = mkplay()
    _run(ap, p)
    _run(ap, p)
    assert eng.approved == [] and "prices can't be read" in ap.verdict(p) and heard.count("autopilot.blocked") == 1
    state["why"] = ""                                                          # the other session logged out
    _run(ap, p)
    assert eng.approved_ids() == [p.id]


# ---------------------------------------------------------------- its own state unreadable: it fails closed
def test_no_entries_while_autopilots_open_trades_cannot_be_read(caplog):
    """No positions read would let every cap through: the pass is skipped, the plays say why and the log
    warns - and the next pass that reads them enters."""
    import logging

    eng = FakeEngine()
    eng.repo = FailingRepo("open_trades")
    ap = AutoPilot(eng, _cfg(), bus=SILENT)
    p = mkplay()
    with caplog.at_level(logging.WARNING, logger="autotradebot.execution.autopilot"):
        assert _run(ap, p) == []
    assert eng.approved == [] and eng.assess_calls == []
    assert "positions could not be read" in ap.verdict(p)
    assert any("positions could not be read" in r.getMessage() for r in caplog.records if r.levelname == "WARNING")
    assert ap.status()["open_auto_positions"] == 0                             # the strip still draws
    eng.repo.failing.clear()
    _run(ap, p)
    assert eng.approved_ids() == [p.id]


def test_a_read_of_the_open_trades_that_fails_part_way_through_a_pass_ends_the_pass_there():
    eng = FakeEngine()
    eng.repo = FailingRepo()
    approve = eng.approve_play

    def approve_then_fail(pid, operator="operator"):
        out = approve(pid, operator)
        eng.repo.failing.add("open_trades")                                    # the database goes after the first entry
        return out

    eng.approve_play = approve_then_fail
    ap = AutoPilot(eng, _cfg(max_auto_positions=9), bus=SILENT)
    first, second = mkplay(sym="AAA"), mkplay(sym="BBB")
    assert [a["play_id"] for a in _run(ap, first, second)] == [first.id]
    assert eng.approved_ids() == [first.id] and "positions could not be read" in ap.verdict(second)


def test_open_trades_that_go_on_failing_to_read_are_warned_of_once_until_they_read_again(caplog):
    """consider() runs on every scan and every 15 s: a database locked for minutes warns once, not on each pass."""
    import logging

    eng = FakeEngine()
    eng.repo = FailingRepo("open_trades")
    ap = AutoPilot(eng, _cfg(), bus=SILENT)
    p = mkplay()

    def warnings():
        return [r for r in caplog.records
                if r.levelname == "WARNING" and "positions could not be read" in r.getMessage()]

    with caplog.at_level(logging.INFO, logger="autotradebot.execution.autopilot"):
        for _ in range(3):
            assert _run(ap, p) == []
        assert len(warnings()) == 1 and "positions could not be read" in ap.verdict(p)   # still said on the play
        eng.repo.failing.clear()
        assert len(_run(ap, mkplay(sym="BBB"))) == 1
        assert "can read its open trades again" in caplog.text
        eng.repo.failing.add("open_trades")                # failing again is a new episode: warned again
        _run(ap, mkplay(sym="CCC"))
        assert len(warnings()) == 2


def test_a_play_refused_only_for_want_of_room_under_the_open_risk_ceiling_is_taken_once_room_frees():
    """A full ceiling frees as trades close: the play is asked about again on the next pass, not dropped for the
    day like a refusal for any other reason."""
    heard = []
    eng = FakeEngine()
    full = {"on": True}
    assess = eng.assess_play

    def ceiling(pid):
        out = assess(pid)
        if full["on"]:                                     # as engine.assess_play answers with the ceiling full
            out.update(can_execute=False, transient=True, reasons=["the open trades and working entries already "
                                                                   "risk $3,990 of the $4,000 the ceiling allows"])
        return out

    eng.assess_play = ceiling
    ap = AutoPilot(eng, _cfg(), bus=SimpleNamespace(publish=lambda topic, **kw: heard.append(topic)))
    p = mkplay()
    assert _run(ap, p) == [] and "already risk $3,990" in ap.verdict(p)
    assert _run(ap, p) == [] and "autopilot.skipped" not in heard   # asked again, and not reported as refused
    full["on"] = False                                     # a trade stopped out: room again
    assert [a["play_id"] for a in _run(ap, p)] == [p.id]

    other = FakeEngine()
    other.can_execute = False                              # any other refusal: dropped for the day
    ap2 = AutoPilot(other, _cfg(), bus=SILENT)
    q = mkplay()
    _run(ap2, q)
    other.can_execute = True
    assert _run(ap2, q) == [] and other.assess_calls == [q.id]


def test_a_play_whose_last_look_failed_for_want_of_a_connection_is_asked_about_again():
    """IB Gateway gone for a few seconds says nothing about the play: it isn't dropped for the day."""
    eng, heard = FakeEngine(), []
    approve = eng.approve_play
    eng.approve_play = lambda pid, operator="operator": {"ok": False, "transient": True,
                                                         "reason": "no current price for AAA - not entering blind"}
    ap = AutoPilot(eng, _cfg(), bus=SimpleNamespace(publish=lambda topic, **kw: heard.append(topic)))
    p = mkplay()
    assert _run(ap, p) == [] and "not entering blind" in ap.verdict(p)
    assert "autopilot.skipped" not in heard and ap.status()["auto_trades_today"] == 0
    eng.approve_play = approve                             # it is back
    assert [a["play_id"] for a in _run(ap, p)] == [p.id]


def test_a_failed_read_of_todays_trades_keeps_the_last_figures_and_the_stop(monkeypatch):
    """A zero, or a part-sum, would read as a day without its losses: the figures read last stand, and the
    next call reads again. Moving a limit judges the day afresh - on those figures, so the stop holds. A new
    session starts from nothing, not from yesterday's loss."""
    import datetime as dt

    from autotradebot.execution import autopilot as module

    eng = FakeEngine(equity=10_000.0)                                          # 2% of equity = $200
    eng.repo = FailingRepo()
    eng.repo._closed = [_closed("AAA", -250.0), _closed("BBB", 40.0)]
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    assert _run(ap, mkplay(sym="CCC")) == [] and ap.stopped_for_the_day
    tally = ap.status()["today"]

    def part_read(day):                                                        # the read dies after the winner
        yield _closed("BBB", 40.0)
        raise RuntimeError("database is locked")

    eng.repo.trades_on = part_read
    ap._realized = (float("-inf"), ap._realized[1])                            # the cached figure is due a re-read
    ap.configure(max_giveback_pct=40.0)                                        # lifts the stop: the day is judged afresh
    p = mkplay(sym="DDD")
    assert _run(ap, p) == [] and eng.approved == [] and ap.stopped_for_the_day
    assert "past the daily limit" in ap.verdict(p)
    st = ap.status()
    assert st["realized_today"] == -210.0 and st["today"] == tally
    assert ap._realized[0] == float("-inf")                                    # not refreshed: the next call reads again

    def no_read(day):
        raise RuntimeError("database is locked")

    tomorrow = module.clock.session_date() + dt.timedelta(days=1)
    monkeypatch.setattr(module.clock, "session_date", lambda ts=None: tomorrow)
    eng.repo.trades_on = no_read
    st = ap.status()
    assert st["realized_today"] == 0.0 and st["today"] == [] and not st["daily_loss_stop"]
    assert len(_run(ap, mkplay(sym="EEE"))) == 1                               # yesterday's loss stops nothing today


def test_the_gate_refuses_a_play_it_cannot_check_against_the_trades():
    """Already holding the ticker, or cooling off after a loss on it today: when the read that answers
    fails, the play is refused with why - and taken once the read works."""
    eng = FakeEngine()
    eng.repo = FailingRepo("get_open_trade_for_symbol")
    ap = AutoPilot(eng, _cfg(cooldown_after_loss=True), bus=SILENT)
    p = mkplay(sym="AAA")
    assert _run(ap, p) == [] and eng.approved == []
    assert "could not check whether AAA is already held" in ap.verdict(p)
    eng.repo.failing = {"trades_on"}
    assert _run(ap, p) == [] and eng.approved == []
    assert "could not check whether AAA already stopped out today" in ap.verdict(p)
    eng.repo.failing.clear()
    _run(ap, p)
    assert eng.approved_ids() == [p.id]


# ---------------------------------------------------------------- the day / swing split
def _split_pilot(day_pct=70.0, **over):
    eng = FakeEngine()
    eng.effective_day_pct = lambda: day_pct
    cfg = dict(trade_types=["INTRADAY", "SWING"], max_auto_positions=10, max_auto_trades_per_day=10,
               min_swing_confidence=0.5)
    cfg.update(over)
    return eng, AutoPilot(eng, _cfg(**cfg), bus=SILENT)


def test_the_slots_divide_the_way_the_trading_capital_does():
    _, ap = _split_pilot(70.0)
    assert ap.kind_slots(10) == {"INTRADAY": 7, "SWING": 3}
    assert ap.kind_slots(3) == {"INTRADAY": 2, "SWING": 1}
    assert ap.kind_slots(2) == {"INTRADAY": 1, "SWING": 1}                     # a kind with a share keeps a slot
    assert ap.kind_slots(1) == {"INTRADAY": 1, "SWING": 1}                     # one slot: whichever comes first
    assert ap.kind_slots(0) == {"INTRADAY": 0, "SWING": 0}
    ap.engine.effective_day_pct = lambda: 95.0
    assert ap.kind_slots(10) == {"INTRADAY": 9, "SWING": 1}
    ap.engine.effective_day_pct = lambda: 100.0                                # one filter box off: no split
    assert ap.kind_slots(10) == {"INTRADAY": 10, "SWING": 0}
    ap.engine.effective_day_pct = lambda: 0.0
    assert ap.kind_slots(10) == {"INTRADAY": 0, "SWING": 10}
    assert AutoPilot(FakeEngine(), _cfg(), bus=SILENT).kind_slots(10) is None  # an engine that doesn't say: no split


def test_swing_trades_cant_take_the_slots_the_split_keeps_for_day_trades():
    eng, ap = _split_pilot(70.0)
    swings = [mkplay(sym=f"S{i}", tf=Timeframe.SWING) for i in range(6)]
    days = [mkplay(sym=f"D{i}") for i in range(3)]
    _run(ap, *swings)
    assert len(eng.approved) == 3                                              # three of ten, not six
    assert "swing trades hold 3 of the 3 positions" in ap.verdict(swings[-1]) and "70% / 30%" in ap.verdict(swings[-1])
    _run(ap, *swings, *days)
    taken = {eng._plays[pid].symbol for pid in eng.approved_ids()}
    assert {"D0", "D1", "D2"} <= taken and len(eng.approved) == 6              # the day trades still had their room
    card = ap.status()["slots"]
    assert (card["SWING"]["open"], card["SWING"]["max"], card["INTRADAY"]["open"], card["INTRADAY"]["max"]) == (3, 3, 3, 7)
    assert card["SWING"]["taking"] and card["INTRADAY"]["taking"] and card["day_pct"] == 70.0


def test_a_days_entries_divide_the_same_way_and_the_count_survives_a_restart():
    eng, ap = _split_pilot(50.0, max_auto_positions=20, max_auto_trades_per_day=4)
    _run(ap, *[mkplay(sym=f"S{i}", tf=Timeframe.SWING) for i in range(4)])
    assert len(eng.approved) == 2                                              # two of the day's four entries
    saved = ap.to_runtime()
    assert saved["count_today_by_kind"] == {"SWING": 2}
    again = AutoPilot(eng, _cfg(trade_types=["INTRADAY", "SWING"], max_auto_positions=20, max_auto_trades_per_day=4),
                      bus=SILENT)
    again.load_runtime(saved)
    late = mkplay(sym="S9", tf=Timeframe.SWING)
    _run(again, late)
    assert len(eng.approved) == 2 and "2 of the 2 entries a day" in again.verdict(late)
    again.load_runtime({**saved, "count_today_by_kind": "nonsense"})           # an older or damaged file
    assert again._count_by_kind == {}


def test_without_both_kinds_switched_on_nothing_is_divided():
    eng, ap = _split_pilot(0.0)                                                # the Intraday filter box is off
    _run(ap, *[mkplay(sym=f"S{i}", tf=Timeframe.SWING) for i in range(6)])
    assert len(eng.approved) == 6


def test_after_a_restart_autopilot_still_knows_the_positions_it_opened(session_open):
    eng, ap = _split_pilot(70.0)
    eng._venue = "ibkr-paper"
    mine = {"strategy": "s", "timeframe": "SWING", "entry_price": 100.0, "initial_stop_price": 95.0, "quantity": 10,
            "broker": "ibkr-paper", "entry_context": {"by": "autopilot"}}
    eng.repo._open = [{**mine, "id": "t1", "symbol": "AAA"}, {**mine, "id": "t2", "symbol": "BBB"},
                      {**mine, "id": "t3", "symbol": "CCC"},
                      {**mine, "id": "t4", "symbol": "DDD", "entry_context": {"by": "operator"}},     # taken by hand
                      {**mine, "id": "t5", "symbol": "EEE", "pair_id": "p1"},                          # the pair desk's
                      {**mine, "id": "t6", "symbol": "FFF", "broker": "paper"}]                        # another account
    assert [t["id"] for t in ap._open_auto_trades()] == ["t1", "t2", "t3"]
    assert ap.status()["open_auto_positions"] == 3 and ap.status()["slots"]["SWING"]["open"] == 3
    swing = mkplay(sym="NEW", tf=Timeframe.SWING)
    _run(ap, swing)
    assert eng.approved == [] and "swing trades hold 3 of the 3" in ap.verdict(swing)    # its share is full already


def test_entries_an_earlier_run_left_working_count_against_its_caps_again():
    eng, ap = _split_pilot(70.0, max_auto_positions=2)
    eng.working = [{"order_id": "o1", "play_id": "play_mine", "symbol": "AAA", "strategy": "s", "timeframe": "SWING",
                    "qty": 10, "risk": 100.0},
                   {"order_id": "o2", "play_id": "play_hand", "symbol": "BBB", "strategy": "s", "timeframe": "SWING",
                    "qty": 10, "risk": 100.0}]
    eng.repo.get_play = lambda pid: {"play_mine": {"decided_by": "autopilot"}, "play_hand": {"decided_by": "operator"}}.get(pid)
    assert ap._working_auto_entries() == []                                  # a fresh run knows neither
    ap.recognise_entries(["play_mine", "play_hand", "play_gone"])
    assert [w["play_id"] for w in ap._working_auto_entries()] == ["play_mine"]
    assert ap.status()["slots"]["SWING"]["open"] == 1


def test_a_play_refused_for_the_day_gets_another_look_when_a_setting_changes():
    eng, ap = _split_pilot(70.0)
    eng.can_execute = False                                                    # no room in its share, say
    refused, entered = mkplay(sym="REF", tf=Timeframe.SWING), mkplay(sym="ENT")
    _run(ap, refused)
    eng.can_execute = True
    _run(ap, refused, entered)
    assert eng.approved_ids() == [entered.id]                                  # refused once: handled for the day
    ap.settings_changed()                                                      # the slider moved, the capital was raised...
    assert ap.verdict(refused).startswith("passes its checks")
    _run(ap, refused, entered)
    assert eng.approved_ids() == [entered.id, refused.id]                      # ...judged again; what it entered isn't


def test_a_daily_loss_limit_raised_before_it_is_reached_holds_from_then_on():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=1.0), bus=SILENT)
    ap._realized_today = lambda: -900.0                    # under 1% of 100,000
    _run(ap, mkplay())
    assert not ap.status()["daily_loss_stop"] and len(eng.approved) == 1
    ap.configure(max_daily_loss_pct=3.0)                   # no stop reached yet: the new limit is the day's
    ap._realized_today = lambda: -2_000.0
    _run(ap, mkplay(sym="BBB"))
    assert not ap.status()["daily_loss_stop"] and len(eng.approved) == 2
    ap._realized_today = lambda: -3_100.0
    _run(ap, mkplay(sym="CCC"))
    assert ap.status()["daily_loss_stop"] and len(eng.approved) == 2
    ap.configure(max_daily_loss_pct=5.0)                   # reached: raising it now changes nothing today
    _run(ap, mkplay(sym="DDD"))
    assert ap.status()["daily_loss_stop"] and len(eng.approved) == 2


# ---------------------------------------------------------------- the play's bar: would take it now, or waiting
def _row(tf, strategy="opening_range_breakout"):
    return {"id": f"row_{tf}", "timeframe": tf, "confidence": 0.9, "reward_risk": 3, "kind": "TECHNICAL",
            "status": "PROPOSED", "noise": [], "confirmations": 5, "strategy": strategy}


def test_a_play_that_passes_but_finds_its_cap_full_says_what_it_waits_for():
    eng, ap = _split_pilot(70.0)
    free = ap.decorate_play(_row("SWING"))["autopilot"]
    assert free["eligible"] and free["waiting"] is None                          # green: it would go on the next pass
    _run(ap, *[mkplay(sym=f"S{i}", tf=Timeframe.SWING) for i in range(3)])
    ap._room_cache = None
    swing = ap.decorate_play(_row("SWING"))["autopilot"]
    assert swing["eligible"] and "swing trades hold 3 of the 3 positions" in swing["waiting"]
    assert ap.decorate_play(_row("INTRADAY"))["autopilot"]["waiting"] is None  # the day trades' room is still there

    ap.max_per_strategy = 3
    ap._room_cache = None
    assert "already holding 3 of this setup" in ap.decorate_play(_row("INTRADAY"))["autopilot"]["waiting"]
    ap.max_auto_positions = 3
    ap._room_cache = None
    assert "all 3 auto positions are taken" in ap.decorate_play(_row("INTRADAY"))["autopilot"]["waiting"]
    ap._count_today = ap.max_auto_trades_per_day
    assert "auto entries are used" in ap.decorate_play(_row("INTRADAY"))["autopilot"]["waiting"]

    ap.enabled = False                                                           # not taking it at all: no bar
    off = ap.decorate_play(_row("INTRADAY"))["autopilot"]
    assert not off["eligible"] and off["waiting"] is None


# ---------------------------------------------------------------- the play's bar says why not, in the gate's words
def _refused(status=None, noise=(), **over):
    p = mkplay(**over)
    p.noise = list(noise)
    if status is not None:
        p.status = status
    return p


@pytest.mark.parametrize("cfg, play, words", [
    ({}, _refused(status=PlayStatus.REJECTED), "not a fresh proposed play"),
    ({}, _refused(tf=Timeframe.SWING), "swing trades are switched off"),
    ({"min_confidence": 0.8}, _refused(conf=0.7), "confidence 0.70 < 0.80"),
    ({}, _refused(conf=0.5996), "confidence 0.60 < 0.60"),                     # just under: a row rounds it to 0.6
    ({"min_reward_risk": 1.5}, _refused(target=102.4), "reward:risk 1.20 < 1.50"),
    ({}, _refused(target=103.995), "reward:risk 2.00 < 2.00"),                 # 1.9975: a row rounds it to 2.0
    ({}, _refused(kind=StrategyKind.FUNDAMENTAL), "valuation plays"),
    ({"skip_noise": ["against_trend"]}, _refused(noise=["against_trend"]), "noise: against the daily trend"),
    ({"min_confirmations": 2}, _refused(), "seen on 1 of 2 five-minute candles in a row"),
    ({"min_confirmations": 2, "confirm_on_new_candle": False}, _refused(), "seen in 1 of 2 scans in a row"),
    ({"require_proven": True}, _refused(), "isn't proven yet"),
    ({"records": {"opening_range_breakout": {"trades": 40, "expectancy_r": -0.10,
                                             "out_of_sample": {"trades": 12, "expectancy_r": -0.08}}}},
     _refused(), "loses in the replay"),
    ({}, _refused(), None),
])
def test_the_bar_gives_the_gates_own_reason_for_every_check_on_the_play(cfg, play, words):
    eng = FakeEngine()
    eng.records = dict(cfg.pop("records", {}))
    ap = AutoPilot(eng, _cfg(**cfg), bus=SILENT)
    gate = ap._pre_gate(play, 100_000.0)
    bar = ap.decorate_play(play.to_row(), play)["autopilot"]                     # as engine._decorate asks
    assert bar["why_not"] == gate                                                # one set of checks, one wording
    if words is None:
        assert gate is None and bar["eligible"] and bar["waiting"] is None
    else:
        assert words in gate and not bar["eligible"] and bar["waiting"] is None


def test_the_bar_says_when_autopilot_itself_is_why_not():
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(), bus=SILENT)
    ap.enabled = False
    assert ap.decorate_play(_row("INTRADAY"))["autopilot"]["why_not"] == "Autopilot is off"
    ap.enabled = True
    ap._roll_day()
    ap._loss_stop_day = ap._day                                                  # the daily loss limit was reached today
    assert "stopped for the day" in ap.decorate_play(_row("INTRADAY"))["autopilot"]["why_not"]
    live = AutoPilot(FakeEngine(mode="live"), _cfg(allow_live=False), bus=SILENT)
    assert "paper-only" in live.decorate_play(_row("INTRADAY"))["autopilot"]["why_not"]


def test_a_play_the_engine_refused_says_why_on_the_bar_not_a_cap_it_would_wait_for():
    eng = FakeEngine()
    eng.can_execute = False                                                      # the engine's assessment refuses it
    ap = AutoPilot(eng, _cfg(max_auto_trades_per_day=2), bus=SILENT)
    p = mkplay()
    _run(ap, p)
    ap._count_today = ap.max_auto_trades_per_day                                 # and a cap fills up afterwards
    bar = ap.decorate_play(p.to_row(), p)["autopilot"]
    assert bar["acted"] and bar["why_not"] is None and bar["waiting"] is None
    assert bar["reason"] == "not executable in this session"                     # the refusal, not the full cap
    ap.settings_changed()                                                        # judged afresh: the cap shows again
    assert "auto entries are used" in ap.decorate_play(p.to_row(), p)["autopilot"]["waiting"]


def test_the_clock_and_what_is_held_reach_the_bar_as_the_last_passes_reason(monkeypatch):
    from autotradebot.execution import autopilot as module

    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(trade_types=["INTRADAY", "SWING"], min_minutes_to_close=30), bus=SILENT)
    monkeypatch.setattr(module.clock, "minutes_to_close", lambda ts=None: 20.0)
    late, held = mkplay(sym="AAA"), mkplay(sym="BBB", tf=Timeframe.SWING)
    eng.repo.held.add("BBB")
    _run(ap, late, held)
    assert eng.approved == []
    late_bar, held_bar = ap.decorate_play(late.to_row())["autopilot"], ap.decorate_play(held.to_row())["autopilot"]
    assert late_bar["why_not"] is None and "minutes to the close" in late_bar["reason"]
    assert held_bar["why_not"] is None and held_bar["reason"] == "already holding BBB"


def test_a_board_of_plays_reads_each_strategys_record_once_and_the_gate_every_time():
    eng = FakeEngine()
    reads = []
    eng.strategy_record = lambda key: reads.append(key) or eng.records.get(key)
    ap = AutoPilot(eng, _cfg(require_proven=True), bus=SILENT)
    for i in range(5):
        assert "isn't proven yet" in ap.decorate_play({**_row("INTRADAY"), "id": f"row_{i}"})["autopilot"]["why_not"]
    assert reads == ["opening_range_breakout"]                                   # one read for the whole board
    eng.records["opening_range_breakout"] = {"trades": 40, "expectancy_r": 0.30}
    ap.settings_changed()                                                        # a new replay lands here
    assert ap.decorate_play(_row("INTRADAY"))["autopilot"]["eligible"] and len(reads) == 2
    p = mkplay()
    assert ap._pre_gate(p, 100_000.0) is None and ap._pre_gate(p, 100_000.0) is None
    assert len(reads) == 4                                                       # the gate reads it afresh each pass


# ---------------------------------------------------------------- an entry that bought nothing hands its slot back
def _two_a_day(**over):
    eng = FakeEngine()
    eng.fill_later = True                                                   # the entries stay working
    return eng, AutoPilot(eng, _cfg(max_auto_trades_per_day=2, max_auto_positions=9, **over), bus=SILENT)


def test_an_entry_that_bought_nothing_hands_its_days_slot_back_once():
    eng, ap = _two_a_day()
    first, second, third = mkplay(sym="AAA"), mkplay(sym="BBB"), mkplay(sym="CCC")
    _run(ap, first, second, third)
    assert eng.approved_ids() == [first.id, second.id]                     # the day's two
    eng.working = [w for w in eng.working if w["play_id"] != first.id]      # the first timed out, nothing bought
    assert ap.entry_unfilled(first.id) and ap.status()["auto_trades_today"] == 1
    assert not ap.entry_unfilled(first.id)                                  # once
    assert not ap.entry_unfilled("play_by_hand") and ap.status()["auto_trades_today"] == 1
    assert ap.to_runtime()["count_today_by_kind"] == {"INTRADAY": 1}        # its kind's count comes back too
    _run(ap, first, third)
    assert eng.approved_ids() == [first.id, second.id, third.id]           # the slot went to a new setup, not a chase


def test_the_slots_that_can_come_back_survive_a_restart_but_not_the_night():
    import datetime as dt

    from autotradebot.util import clock

    eng, ap = _two_a_day()
    play = mkplay(sym="AAA")
    _run(ap, play)
    saved = ap.to_runtime()
    assert saved["counted_today"] == {play.id: "INTRADAY"} and saved["sent_today"] == 1
    again = AutoPilot(eng, _cfg(max_auto_trades_per_day=2, max_auto_positions=9), bus=SILENT)
    again.load_runtime(saved)
    assert again.entry_unfilled(play.id) and again.status()["auto_trades_today"] == 0
    assert again.to_runtime()["sent_today"] == 1                            # an order went out all the same

    tomorrow = AutoPilot(eng, _cfg(), bus=SILENT)
    tomorrow.load_runtime({**saved, "day": (clock.session_date() - dt.timedelta(days=1)).isoformat()})
    assert not tomorrow.entry_unfilled(play.id)
    damaged = AutoPilot(eng, _cfg(), bus=SILENT)
    damaged.load_runtime({**saved, "counted_today": ["not", "a", "map"], "sent_today": "x"})
    assert damaged._counted == {} and damaged._sent_today == damaged._count_today


def test_an_entry_that_ends_before_approve_returns_still_hands_its_slot_back():
    class _Quick(FakeEngine):
        """The order sync hears the broker cancel it while approve_play is still busy."""

        def approve_play(self, pid, operator="operator"):
            out = super().approve_play(pid, operator)
            ap.entry_unfilled(pid)
            return out

    eng = _Quick()
    eng.fill_later = True
    ap = AutoPilot(eng, _cfg(max_auto_trades_per_day=2, max_auto_positions=9), bus=SILENT)
    _run(ap, mkplay(sym="AAA"))
    assert len(eng.approved) == 1 and ap.status()["auto_trades_today"] == 0 and ap._sent_today == 1


def test_an_entry_the_broker_didnt_answer_in_time_counts_as_sent_and_keeps_its_slot_until_known_unsent():
    eng, ap = _two_a_day()
    eng.approve_play = lambda pid, operator="operator": {"ok": False, "sent_unknown": True,
                                                         "reason": "IBKR didn't answer the order in time"}
    play = mkplay(sym="AAA")
    _run(ap, play)
    assert ap.status()["auto_trades_today"] == 1 and ap._sent_today == 1 and play.id in ap._auto_play_ids
    assert play.id not in ap._refused
    assert ap.entry_unfilled(play.id) and ap.status()["auto_trades_today"] == 0   # it never went out, as it turns out
    assert ap._sent_today == 1


def test_an_approve_that_fails_takes_no_slot_and_one_that_crashes_keeps_it():
    eng, ap = _two_a_day()
    eng.approve_play = lambda pid, operator="operator": {"ok": False, "reason": "size rounds to zero"}
    _run(ap, mkplay(sym="AAA"))
    assert ap.status()["auto_trades_today"] == 0 and ap._counted == {} and ap._sent_today == 0

    def crash(pid, operator="operator"):
        raise RuntimeError("the database went away after the order was sent")

    eng.approve_play = crash
    play = mkplay(sym="BBB")
    with pytest.raises(RuntimeError):
        _run(ap, play)
    assert ap.status()["auto_trades_today"] == 1 and play.id in ap._auto_play_ids   # the order may be out


def test_orders_sent_stop_at_twice_the_daily_cap_even_when_none_of_them_bought_anything():
    eng, ap = _two_a_day()
    for i in range(4):
        play = mkplay(sym=f"S{i}")
        _run(ap, play)
        eng.working.clear()
        assert ap.entry_unfilled(play.id)                                   # refused by the broker, every one
    last = mkplay(sym="S9")
    _run(ap, last)
    assert len(eng.approved) == 4 and "4 entry orders sent today" in ap.verdict(last)
    ap._room_cache = None
    bar = ap.decorate_play(_row("INTRADAY"))["autopilot"]                  # the play's bar says so too: amber, not green
    assert bar["eligible"] and "4 entry orders sent today" in bar["waiting"]
    assert (ap.status()["sent_today"], ap.status()["sent_ceiling"], ap.status()["auto_trades_today"]) == (4, 4, 0)


def test_a_new_session_starts_the_slots_and_the_orders_sent_afresh():
    eng, ap = _two_a_day()
    play = mkplay(sym="AAA")
    _run(ap, play)
    ap._sent_today = 4
    ap._day = "2000-01-03"                                                  # the session has turned over
    assert not ap.entry_unfilled(play.id)                                   # yesterday's entry hands back nothing today
    assert (ap._count_today, ap._sent_today, ap._counted) == (0, 0, {})


# ---------------------------------------------------------------- setups that lose in the replay are skipped in practice too
def _losing(trades=40, r=-0.10, held=12, held_r=-0.08):
    return {"trades": trades, "expectancy_r": r, "out_of_sample": {"trades": held, "expectancy_r": held_r}}


def _practice(record=None, **over):
    eng = FakeEngine()
    if record is not None:
        eng.records["opening_range_breakout"] = record
    return eng, AutoPilot(eng, _cfg(**{"require_proven": False, "trade_types": ["INTRADAY", "SWING"], **over}), bus=SILENT)


def test_a_day_setup_that_loses_in_the_replay_is_skipped_with_proof_off():
    eng, ap = _practice(_losing())
    p = mkplay()
    _run(ap, p)
    assert eng.approved == [] and eng.assess_calls == []
    assert "loses in the replay the way Autopilot takes it: -0.10R a trade over 40 trades, -0.08R over the 12"         in ap.verdict(p)
    assert p.id not in ap._acted                                             # never cached: a new record lifts it
    eng.records["opening_range_breakout"] = _losing(held_r=-0.01)
    _run(ap, p)
    assert eng.approved_ids() == [p.id]


@pytest.mark.parametrize("record, over", [
    (_losing(held_r=-0.01), {}),                                            # the held-out sessions don't lose
    (_losing(trades=29), {}),                                               # not enough trades to say
    (_losing(held=9), {}),                                                  # too few in the held-out sessions to say
    (_losing(), {"skip_replay_losers": "off"}),
])
def test_a_setup_without_evidence_it_loses_is_still_practised(record, over):
    eng, ap = _practice(record, **over)
    p = mkplay()
    _run(ap, p)
    assert eng.approved_ids() == [p.id]


def test_the_loser_bar_is_the_replay_loser_r_setting():
    eng, ap = _practice(_losing(r=-0.08, held_r=-0.06))
    assert "loses in the replay" in ap._pre_gate(mkplay(), 100_000.0)      # past the 0.05R default
    ap.configure(replay_loser_r=0.10)
    assert ap._pre_gate(mkplay(), 100_000.0) is None                        # short of a 0.10R bar


def test_swing_losers_are_skipped_only_when_asked():
    eng, ap = _practice(_losing())
    swing = mkplay(tf=Timeframe.SWING)
    assert ap._pre_gate(swing, 100_000.0) is None                           # 'day' by default
    ap.configure(skip_replay_losers="all")
    assert "loses in the replay" in ap._pre_gate(swing, 100_000.0)


def test_a_setup_losing_in_its_own_trades_is_skipped():
    eng, ap = _practice()
    eng.live["opening_range_breakout"] = {"trades": 10, "expectancy_r": -0.40}
    assert "is losing in the app's own trades" in ap._pre_gate(mkplay(), 100_000.0)
    assert "simulator" in ap._pre_gate(mkplay(), 100_000.0)
    eng.live["opening_range_breakout"] = {"trades": 10, "expectancy_r": -0.30}
    assert "is losing in the app's own trades" in ap._pre_gate(mkplay(), 100_000.0)   # at the bar counts
    eng.live["opening_range_breakout"] = {"trades": 10, "expectancy_r": -0.20}
    assert ap._pre_gate(mkplay(), 100_000.0) is None                        # losing, but short of the bar
    eng.live["opening_range_breakout"] = {"trades": 9, "expectancy_r": -0.40}
    assert ap._pre_gate(mkplay(), 100_000.0) is None


def _one_setup():
    return SimpleNamespace(strategies=[SimpleNamespace(key="opening_range_breakout", timeframe=Timeframe.INTRADAY)])


def test_with_proof_asked_for_the_proof_message_wins():
    eng, ap = _practice(_losing(), require_proven=True)
    eng.scanner = _one_setup()                                              # a setup for the settings' list to name
    assert "averaged -0.10R" in ap._pre_gate(mkplay(), 100_000.0)
    assert ap.status()["replay_losers"] == []
    ap.configure(require_proven=False)
    assert [row["strategy"] for row in ap.status()["replay_losers"]] == ["opening_range_breakout"]
    live = AutoPilot(FakeEngine(mode="live"), _cfg(allow_live=True, require_proven=False), bus=SILENT)
    live.engine.records["opening_range_breakout"] = _losing()
    live.engine.scanner = _one_setup()
    assert "averaged -0.10R" in live._pre_gate(mkplay(), 100_000.0)
    assert live.status()["replay_losers"] == []


def test_the_badge_and_the_settings_name_the_skipped_setup():
    eng, ap = _practice(_losing())
    eng.scanner = SimpleNamespace(strategies=[SimpleNamespace(key="opening_range_breakout", timeframe=Timeframe.INTRADAY),
                                              SimpleNamespace(key="other_setup", timeframe=Timeframe.INTRADAY)])
    bar = ap.decorate_play(mkplay().to_row())["autopilot"]
    assert not bar["eligible"] and "loses in the replay" in bar["why_not"]
    [row] = ap.status()["replay_losers"]
    assert row["strategy"] == "opening_range_breakout" and "loses in the replay" in row["why"]


def test_a_pass_reads_each_record_once():
    eng, ap = _practice(_losing(held_r=-0.01), max_auto_positions=9, max_auto_trades_per_day=9)
    reads = []
    eng.strategy_record = lambda key: reads.append(key) or eng.records.get(key)
    _run(ap, mkplay(sym="AAA"), mkplay(sym="BBB"), mkplay(sym="CCC"))
    assert len(eng.approved) == 3 and reads == ["opening_range_breakout"]


def test_the_loser_settings_are_saved_and_restored():
    eng, ap = _practice()
    assert ap.skip_replay_losers == "day" and ap.replay_loser_r == 0.05
    ap.configure(skip_replay_losers="all", replay_loser_r=0.1)
    ap.configure(skip_replay_losers="nonsense")                             # unknown -> the default scope
    assert ap.skip_replay_losers == "day"
    ap.configure(skip_replay_losers="all")
    saved = ap.to_runtime()
    assert saved["skip_replay_losers"] == "all" and saved["replay_loser_r"] == 0.1
    again = AutoPilot(eng, _cfg(), bus=SILENT)
    again.load_runtime(saved)
    assert again.skip_replay_losers == "all" and again.replay_loser_r == 0.1
    assert again.status()["skip_replay_losers"] == "all"


# ---------------------------------------------------------------- the status strip: what it is doing now and why
@pytest.fixture
def session_open(monkeypatch):
    """The regular session open, hours from the close - the clock-of-day states have a test of their own."""
    from autotradebot.execution import autopilot as module

    monkeypatch.setattr(module.clock, "is_market_open", lambda ts=None: True)
    monkeypatch.setattr(module.clock, "minutes_to_close", lambda ts=None: 300.0)
    return module


def _headline(ap):
    return ap.status()["headline"]


def test_the_strip_says_off_paper_only_blind_and_stopped(session_open):
    assert _headline(AutoPilot(FakeEngine(), _cfg(enabled=False), bus=SILENT))["state"] == "off"
    h = _headline(AutoPilot(FakeEngine(mode="live"), _cfg(), bus=SILENT))
    assert h["state"] == "blocked" and "paper-only" in h["text"]
    eng = FakeEngine()
    eng.prices_refused = lambda: "the login is active somewhere else"
    h = _headline(AutoPilot(eng, _cfg(), bus=SILENT))
    assert h["state"] == "blind" and h["text"].endswith("the login is active somewhere else")
    eng = FakeEngine(equity=10_000.0)
    eng.repo._closed = [_closed("AAA", -250.0)]
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    _run(ap, mkplay(sym="BBB"))
    h = _headline(ap)
    assert h["state"] == "stopped" and "past the daily limit of 2% of equity" in h["text"]
    assert "practice size" not in h["text"]                                  # it won't resume today


def test_when_two_states_hold_the_strip_says_the_one_that_comes_first(session_open, monkeypatch):
    # blind before done: prices refused on a day whose entries are all used
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(max_auto_trades_per_day=2, max_auto_positions=9), bus=SILENT)
    _run(ap, mkplay(sym="AAA"), mkplay(sym="BBB"))
    assert _headline(ap)["state"] == "done"
    eng.prices_refused = lambda: "the login is active somewhere else"
    assert _headline(ap)["state"] == "blind"

    # stopped before full: the daily loss stop while every position is taken
    eng = FakeEngine(equity=10_000.0)                                        # 2% of equity = 200
    eng.repo._closed = [_closed("AAA", -250.0)]
    eng.repo._open = [{"id": "t_BBB", "symbol": "BBB", "strategy": "opening_range_breakout",
                       "timeframe": "INTRADAY", "entry_context": {"by": "autopilot"}}]  # taken before a restart
    ap = AutoPilot(eng, _cfg(max_auto_positions=1, max_daily_loss_pct=2.0), bus=SILENT)
    assert _headline(ap)["state"] == "full"
    _run(ap, mkplay(sym="CCC"))                                              # the gate finds the loss
    assert _headline(ap)["state"] == "stopped"
    eng.prices_refused = lambda: "the login is active somewhere else"       # ...and blind before stopped
    assert _headline(ap)["state"] == "blind"

    # done before full: the day's entries used and every position taken
    ap = AutoPilot(FakeEngine(), _cfg(max_auto_trades_per_day=1, max_auto_positions=1), bus=SILENT)
    _run(ap, mkplay())
    assert _headline(ap)["state"] == "done"
    ap.configure(max_auto_trades_per_day=5)
    assert _headline(ap)["state"] == "full"

    # full before closed: every position taken while day trades wait for the open
    monkeypatch.setattr(session_open.clock, "is_market_open", lambda ts=None: False)
    assert _headline(ap)["state"] == "full"
    ap.configure(max_auto_positions=2)
    assert _headline(ap)["state"] == "closed"


def test_the_strip_says_done_once_the_days_entries_are_used(session_open):
    eng = FakeEngine()
    eng.fill_later = True
    ap = AutoPilot(eng, _cfg(max_auto_trades_per_day=2, max_auto_positions=9), bus=SILENT)
    first, second = mkplay(sym="AAA"), mkplay(sym="BBB")
    _run(ap, first, second)
    assert _headline(ap)["text"].startswith("Done for today: 2 of the 2 entries a day are used")
    assert ap.entry_unfilled(first.id)                                       # it bought nothing: its slot is back
    eng.working = [w for w in eng.working if w["play_id"] != first.id]
    assert _headline(ap)["state"] == "taking"
    _run(ap, mkplay(sym="CCC"))
    h = _headline(ap)
    assert h["state"] == "done" and "(1 more bought nothing and gave their slots back)" in h["text"]


def test_the_strip_counts_the_tries_refused_after_every_check(session_open, monkeypatch):
    """A day whose every entry is refused at the last look before the order says so, and why."""
    eng = FakeEngine()
    real = eng.approve_play
    eng.approve_play = lambda pid, operator="operator": {"ok": False, "reason": "the spread is too dear to cross"}
    ap = AutoPilot(eng, _cfg(max_auto_positions=9), bus=SILENT)
    assert "refused" not in _headline(ap)["text"]
    a, b = mkplay(sym="AAA"), mkplay(sym="BBB")
    _run(ap, a, b)
    assert _headline(ap)["state"] == "taking"
    assert " · 2 tried and refused today, the last: BBB - the spread is too dear to cross" in _headline(ap)["text"]
    assert _run(ap, a, b) == [] and "2 tried" in _headline(ap)["text"]          # not asked again, nor counted twice

    # a price that couldn't be read is no answer about the play: asked again after a while, counted and noted once
    noted, tries = [], []
    eng.repo.note_refusal = lambda play, note: noted.append(play.symbol)

    def unread(pid, operator="operator"):
        tries.append(pid)
        return {"ok": False, "unread": True, "reason": "no current price for CCC - not entering blind"}
    eng.approve_play = unread
    c = mkplay(sym="CCC")
    _run(ap, c)
    _run(ap, c)
    assert tries == [c.id] and "3 tried and refused today, the last: CCC" in _headline(ap)["text"]
    monkeypatch.setattr(ap, "_ask_again", {c.id: 0.0})                          # the while is over
    _run(ap, c)
    assert tries == [c.id, c.id] and noted == ["CCC"] and "3 tried" in _headline(ap)["text"]
    eng.approve_play = real
    monkeypatch.setattr(ap, "_ask_again", {})
    assert [x["play_id"] for x in _run(ap, c)] == [c.id] and "2 tried" in _headline(ap)["text"]
    ap._day = None                                                              # the next session starts from nothing
    ap._roll_day()
    assert "refused" not in _headline(ap)["text"]


def test_the_strip_says_when_none_of_the_ticked_setups_can_enter(session_open):
    eng = FakeEngine()
    ap = AutoPilot(eng, _cfg(max_auto_positions=9, max_per_strategy=1, strategies=["opening_range_breakout"]), bus=SILENT)
    assert _headline(ap)["state"] == "taking"
    _run(ap, mkplay())
    h = _headline(ap)
    assert h["state"] == "full" and "opening_range_breakout holds 1 of its 1 positions" in h["text"]
    ap.configure(strategies=["opening_range_breakout", "vwap_reclaim"])         # one that still can
    assert _headline(ap)["state"] == "taking"
    eng.scanner = SimpleNamespace(strategies=[SimpleNamespace(key="opening_range_breakout")])
    assert "vwap_reclaim is switched off in the Strategies panel" in _headline(ap)["text"]


def test_the_strip_says_full_while_every_position_is_taken(session_open):
    ap = AutoPilot(FakeEngine(), _cfg(max_auto_positions=1, max_auto_trades_per_day=5), bus=SILENT)
    _run(ap, mkplay())
    h = _headline(ap)
    assert h["state"] == "full" and "1 of 1 positions taken" in h["text"]


def test_the_strip_says_which_kind_is_full_under_the_split(session_open):
    eng, ap = _split_pilot(70.0, trade_types=["SWING"])
    _run(ap, *[mkplay(sym=f"S{i}", tf=Timeframe.SWING) for i in range(5)])
    h = _headline(ap)
    assert h["state"] == "kind-full" and h["text"].startswith("Swing trades hold 3 of the 3 positions")
    ap.configure(trade_types=["INTRADAY", "SWING"])                           # the day trades still have room
    h = _headline(ap)
    assert h["state"] == "taking" and h["text"].startswith("Taking day trades")
    assert "swing trades hold 3 of the 3 positions" in h["text"]


def test_the_strip_says_when_the_clock_keeps_day_trades_out(monkeypatch):
    from autotradebot.execution import autopilot as module

    ap = AutoPilot(FakeEngine(), _cfg(min_minutes_to_close=30), bus=SILENT)
    monkeypatch.setattr(module.clock, "is_market_open", lambda ts=None: True)
    monkeypatch.setattr(module.clock, "minutes_to_close", lambda ts=None: 20.0)
    h = _headline(ap)
    assert h["state"] == "late" and h["text"].startswith("No new day trades in the last 30 minutes")
    monkeypatch.setattr(module.clock, "is_market_open", lambda ts=None: False)
    monkeypatch.setattr(module.clock, "minutes_to_close", lambda ts=None: 1e9)
    assert _headline(ap)["state"] == "closed"
    ap.configure(trade_types=["INTRADAY", "SWING"])                           # swing trades don't wait for the open
    h = _headline(ap)
    assert h["state"] == "taking" and h["text"].startswith("Taking swing trades")
    assert "day trades wait for the open" in h["text"]


def test_the_strip_counts_down_to_the_next_entry_without_touching_the_entry_times(session_open, monkeypatch):
    eng = FakeEngine()
    eng.entry_pace_seconds = lambda timeframe: 60.0
    ap = AutoPilot(eng, _cfg(max_new_per_cycle=1, max_auto_positions=9, max_auto_trades_per_day=9), bus=SILENT)
    clock_ = {"t": 10_000.0}
    monkeypatch.setattr(session_open.time, "monotonic", lambda: clock_["t"])
    _run(ap, mkplay(sym="AAA"))
    ap._entries_at.insert(0, clock_["t"] - 7200.0)                           # an old one the gate's own check drops
    before = list(ap._entries_at)
    clock_["t"] += 18.0
    h = _headline(ap)
    assert h["state"] == "pacing" and h["next_entry_in_s"] == 42 and "1 new entry per scan cycle" in h["text"]
    assert ap._entries_at == before                                          # read, never pruned
    clock_["t"] += 45.0
    h = _headline(ap)
    assert h["state"] == "taking" and h["next_entry_in_s"] == 0


def test_the_strip_says_whether_unproven_setups_trade_at_practice_size(session_open):
    ap = AutoPilot(FakeEngine(), _cfg(require_proven=False), bus=SILENT)
    h = _headline(ap)
    assert h["state"] == "taking" and h["practice"] and "unproven setups at practice size" in h["text"]
    assert h["text"].startswith("Taking day trades - 0 of 2 positions, 0 of 3 entries today")
    ap.configure(require_proven=True)
    h = _headline(ap)
    assert h["state"] == "taking" and not h["practice"] and "practice" not in h["text"]


def test_the_strip_names_the_replay_losers_it_skips(session_open):
    eng, ap = _practice(_losing())
    eng.scanner = SimpleNamespace(strategies=[SimpleNamespace(key="opening_range_breakout", timeframe=Timeframe.INTRADAY)])
    h = _headline(ap)
    assert h["skipping"] == ["opening_range_breakout"]
    assert "skipping the replay losers: opening_range_breakout" in h["text"]


def test_todays_tally_groups_the_venues_closed_trades_by_setup():
    eng = FakeEngine()
    eng._venue = "ibkr-paper"

    def closed(sym, strategy, pl, r, broker="ibkr-paper"):
        return {"id": f"t_{sym}", "symbol": sym, "strategy": strategy, "status": "CLOSED", "realized_pl": pl,
                "r_multiple": r, "broker": broker}

    eng.repo._closed = [closed("AAA", "setup_a", 120.0, 1.2), closed("BBB", "setup_a", -50.0, -0.5),
                        closed("CCC", "setup_b", -80.0, -1.0),
                        closed("DDD", "setup_b", -500.0, -1.0, broker="paper"),              # another account
                        {**closed("EEE", "pairs_x", 40.0, None), "pair_id": "p1"},          # one leg of a pair
                        {**closed("FFF", "setup_c", 0.0, None), "status": "OPEN"}]
    reads = []
    trades_on = eng.repo.trades_on
    eng.repo.trades_on = lambda day: reads.append(day) or trades_on(day)
    ap = AutoPilot(eng, _cfg(), bus=SILENT)
    st = ap.status()
    assert st["today"] == [{"strategy": "setup_a", "closed": 2, "wins": 1, "r": 0.7, "pl": 70.0},
                           {"strategy": "setup_b", "closed": 1, "wins": 0, "r": -1.0, "pl": -80.0}]
    assert st["realized_today"] == 30.0                                       # the pair leg still counts in the P/L
    ap.status()
    assert len(reads) == 1                                                   # one read for both, kept 20 s


def test_a_bare_off_in_config_yaml_means_off():
    import yaml

    from autotradebot.config import AutopilotCfg

    cfg = AutopilotCfg(**yaml.safe_load("skip_replay_losers: off"))         # YAML reads a bare off as false
    assert cfg.skip_replay_losers == "off"
    assert AutopilotCfg(**yaml.safe_load("skip_replay_losers: on")).skip_replay_losers == "day"
    eng, ap = _practice(skip_replay_losers=False)
    assert ap.skip_replay_losers == "off"
    ap.configure(skip_replay_losers="day")
    ap.load_runtime({"skip_replay_losers": False})
    assert ap.skip_replay_losers == "off"



def test_a_zero_per_cycle_cap_from_the_files_reads_as_one_and_the_strip_still_draws(session_open):
    eng = FakeEngine()
    eng.entry_pace_seconds = lambda timeframe: 60.0
    ap = AutoPilot(eng, _cfg(max_new_per_cycle=0), bus=SILENT)             # as config.yaml might say
    assert ap.max_new_per_cycle == 1 and ap.status()["headline"]["state"] == "taking"
    ap.load_runtime({"max_new_per_cycle": 0})                                # as runtime.json might say
    assert ap.max_new_per_cycle == 1 and ap.status()["headline"]["state"] == "taking"


from autotradebot.util import clock  # noqa: E402  (the tests above import it where they use it)


# --------------------------------------------------------------------------- #
#  the loss stops count the losses still open
# --------------------------------------------------------------------------- #
@pytest.fixture
def regular_hours(monkeypatch):
    """The regular session is open: the open positions' marks count (outside it they are thin quotes)."""
    from autotradebot.execution import autopilot as module

    monkeypatch.setattr(module.clock, "is_market_open", lambda ts=None: True)
    return module


def test_the_daily_stop_counts_what_the_open_positions_are_losing(regular_hours):
    eng = FakeEngine(equity=10_000.0)                      # 2% of equity = $200
    eng.repo._closed = [_closed("AAA", -120.0)]
    eng.open_losses_usd = lambda: 70.0
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    assert len(_run(ap, mkplay(sym="BBB"))) == 1 and not ap.stopped_for_the_day    # 120 closed + 70 open: under 200
    eng.open_losses_usd = lambda: 90.0                     # 210 with the open losses: past it, with nothing more closed
    assert _run(ap, mkplay(sym="CCC")) == [] and ap.stopped_for_the_day
    st = ap.status()
    assert "closed trades have lost 120" in st["daily_loss_reason"]
    assert "open positions are down 90" in st["daily_loss_reason"] and st["open_losses"] == 90.0
    eng.open_losses_usd = lambda: 0.0                      # the positions recover: the day stays stopped
    assert _run(ap, mkplay(sym="DDD")) == [] and ap.stopped_for_the_day


def test_open_losses_alone_can_stop_the_day_and_the_setting_switches_them_off(regular_hours):
    eng = FakeEngine(equity=10_000.0)
    eng.open_losses_usd = lambda: 250.0                    # nothing closed yet: every trade of the day is still open
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    assert _run(ap, mkplay(sym="BBB")) == [] and ap.stopped_for_the_day
    assert "closed trades have made 0" in ap.status()["daily_loss_reason"]

    closed_only = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0, daily_loss_counts_open=False), bus=SILENT)
    assert len(_run(closed_only, mkplay(sym="CCC"))) == 1 and not closed_only.stopped_for_the_day
    assert closed_only.status()["open_losses"] == 0.0
    closed_only.configure(daily_loss_counts_open=True)     # the dashboard's box
    assert _run(closed_only, mkplay(sym="DDD")) == [] and closed_only.stopped_for_the_day


def test_open_losses_that_cannot_be_read_count_as_none_and_never_break_a_pass(regular_hours):
    eng = FakeEngine(equity=10_000.0)

    def unreadable():
        raise RuntimeError("database is locked")

    eng.open_losses_usd = unreadable
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    assert len(_run(ap, mkplay())) == 1
    eng.open_losses_usd = lambda: None                     # the engine couldn't read its open trades
    assert ap.daily_loss_reason(10_000.0) is None


def test_open_losses_count_only_in_the_regular_session(monkeypatch):
    from autotradebot.execution import autopilot as module

    eng = FakeEngine(equity=10_000.0)
    eng.open_losses_usd = lambda: 900.0                    # a thin quote before the open marks a position far down
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0, trade_types=["INTRADAY", "SWING"]), bus=SILENT)
    monkeypatch.setattr(module.clock, "is_market_open", lambda ts=None: False)
    assert ap.daily_loss_reason(10_000.0) is None and ap.status()["open_losses"] == 0.0
    assert len(_run(ap, mkplay(sym="BBB", tf=Timeframe.SWING))) == 1 and not ap.stopped_for_the_day
    monkeypatch.setattr(module.clock, "is_market_open", lambda ts=None: True)
    assert "open positions are down 900" in ap.daily_loss_reason(10_000.0)


def test_a_position_that_has_just_closed_is_never_counted_as_closed_and_open_at_once(regular_hours):
    eng = FakeEngine(equity=10_000.0)                      # 2% of equity = $200
    book = {"open": 140.0}
    eng.open_losses_usd = lambda: book["open"]
    ap = AutoPilot(eng, _cfg(max_daily_loss_pct=2.0), bus=SILENT)
    assert ap.status()["open_losses"] == 140.0             # the strip's reading, kept for a few seconds
    eng.repo._closed, book["open"] = [_closed("AAA", -140.0)], 0.0             # ...and the position closes at that loss
    ap._realized = (float("-inf"), 0.0)                    # the closed trades are read afresh on the next pass
    assert len(_run(ap, mkplay(sym="BBB"))) == 1 and not ap.stopped_for_the_day   # 140 once, not 280


# --------------------------------------------------------------------------- #
#  the several-session loss stop: it holds until the owner re-arms Autopilot
# --------------------------------------------------------------------------- #
def _rolling(losses=(-90.0, -70.0), equity=10_000.0, **over):
    """An Autopilot whose repository lists these closed trades over the last sessions. Returns the engine, the
    pilot, the (first, last) sessions each read asked for, and the topics it published."""
    eng, asked, heard = FakeEngine(equity=equity), [], []
    eng.rolling = [_closed(f"R{i}", pl) for i, pl in enumerate(losses)]

    def closed_trades_between(first, last):
        asked.append((first, last))
        return list(eng.rolling)

    eng.repo.closed_trades_between = closed_trades_between
    ap = AutoPilot(eng, _cfg(rolling_loss_pct=1.5, rolling_loss_sessions=5, max_daily_loss_pct=0.0, **over),
                   bus=SimpleNamespace(publish=lambda topic, **kw: heard.append(topic)))
    ap.ROLLING_CACHE_S = ap.OPEN_LOSS_CACHE_S = 0.0
    return eng, ap, asked, heard


def test_losses_over_several_sessions_stop_entries_until_autopilot_is_rearmed(monkeypatch):
    from autotradebot.execution import autopilot as module

    eng, ap, asked, heard = _rolling()                     # 160 lost over the sessions: past 1.5% of 10,000 (150)
    p = mkplay()
    assert _run(ap, p) == [] and eng.approved == [] and ap.rolling_stopped
    today = clock.session_date()
    assert asked[-1] == (clock.last_n_sessions(today, 5)[0], today)             # five sessions, today's included
    st = ap.status()
    assert st["rolling_stop"] and "the last 5 sessions have lost 160" in st["rolling_stop_reason"]
    assert "re-arm" in st["rolling_stop_reason"] and st["rolling_stop_day"] == today.isoformat()
    assert st["headline"]["state"] == "rolling-stop" and st["headline"]["text"].startswith("Stopped until you re-arm it")
    assert "re-arm" in ap.verdict(p) and heard.count("autopilot.rolling_loss") == 1
    assert ap.decorate_play({"id": p.id}, p)["autopilot"]["why_not"].startswith("stopped until you re-arm it")

    # nothing but a re-arm lifts it: not the results, the switch, a limit moved, a new session or a restart
    eng.rolling = []
    ap.configure(enabled=False)
    ap.configure(enabled=True, rolling_loss_pct=4.0, max_daily_loss_pct=3.0)
    assert _run(ap, mkplay(sym="BBB")) == [] and ap.rolling_stopped
    later = clock.next_trading_day(clock.next_trading_day(today))
    monkeypatch.setattr(module.clock, "session_date", lambda ts=None: later)
    assert _run(ap, mkplay(sym="CCC")) == [] and ap.rolling_stopped
    again = AutoPilot(eng, _cfg(rolling_loss_pct=1.5), bus=SILENT)
    again.load_runtime(ap.to_runtime())
    assert again.rolling_stopped and _run(again, mkplay(sym="DDD")) == [] and eng.approved == []
    assert heard.count("autopilot.rolling_loss") == 1                           # said once, not on every pass


def test_rearming_on_a_later_day_resumes_at_once_and_counts_the_stop_afresh(monkeypatch):
    from autotradebot.execution import autopilot as module

    eng, ap, asked, _ = _rolling()
    assert _run(ap, mkplay()) == [] and ap.rolling_stopped
    stopped_on = clock.session_date()
    later = clock.next_trading_day(stopped_on)
    monkeypatch.setattr(module.clock, "session_date", lambda ts=None: later)
    out = ap.rearm()
    assert out["ok"] and "Entries resume now" in out["note"] and not ap.rolling_stopped
    assert ap.status()["rolling_from"] == later.isoformat()
    eng.rolling = [_closed("NEW", -40.0)]                  # what closed since: the old losses aren't counted again
    assert len(_run(ap, mkplay(sym="BBB"))) == 1
    assert asked[-1] == (later, later)                     # the count starts with the session it was re-armed in
    eng.rolling = [_closed("NEW", -40.0), _closed("NEWER", -115.0)]
    assert _run(ap, mkplay(sym="CCC")) == [] and ap.rolling_stopped             # 155 since the re-arm: stopped again
    restarted = AutoPilot(eng, _cfg(rolling_loss_pct=1.5), bus=SILENT)
    restarted.load_runtime(ap.to_runtime())
    assert restarted.status()["rolling_from"] == later.isoformat()              # a restart keeps where it counts from


def test_a_rearm_on_a_later_day_leaves_out_what_closed_before_the_click(monkeypatch):
    from autotradebot.execution import autopilot as module

    def closed_at(symbol, pl, minutes):                    # as the repository gives it: naive UTC, as ISO text
        at = clock.now_ny().astimezone(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(minutes=minutes)
        return {**_closed(symbol, pl), "exit_time": at.isoformat()}

    eng, ap, _, _ = _rolling()
    assert _run(ap, mkplay()) == [] and ap.rolling_stopped
    later = clock.next_trading_day(clock.session_date())
    monkeypatch.setattr(module.clock, "session_date", lambda ts=None: later)
    eng.rolling = [closed_at("OLD", -155.0, minutes=-15)]  # a position left open is stopped out that morning
    out = ap.rearm()                                       # ...and the owner, who has seen it, re-arms
    assert out["ok"] and "Entries resume now" in out["note"]
    assert len(_run(ap, mkplay(sym="BBB"))) == 1 and not ap.rolling_stopped    # and so they do
    assert "counts only what closes from now on" in out["note"]
    assert ap._realized_rolling() == 0.0                   # none of the new allowance is used up either

    restarted = AutoPilot(eng, _cfg(rolling_loss_pct=1.5), bus=SILENT)
    restarted.load_runtime(ap.to_runtime())
    assert restarted._realized_rolling() == 0.0            # a restart keeps the moment it counts from
    eng.rolling.append(closed_at("NEW", -150.0, minutes=20))
    assert _run(ap, mkplay(sym="CCC")) == [] and ap.rolling_stopped            # 1.5% lost since the click: stopped
    assert "have lost 150 - past the limit" in ap.status()["rolling_stop_reason"]
    assert "next session" in ap.rearm()["note"]            # re-armed the day it stopped: from the next session on
    later = clock.next_trading_day(later)
    eng.rolling = [closed_at("DAWN", -20.0, minutes=-5)]
    assert ap._realized_rolling() == -20.0                 # ...all of that session, whenever the click was


def test_a_rearm_never_promises_entries_while_the_stop_for_the_day_holds(monkeypatch):
    from autotradebot.execution import autopilot as module

    eng, ap, _, _ = _rolling()
    assert _run(ap, mkplay()) == [] and ap.rolling_stopped
    later = clock.next_trading_day(clock.session_date())
    monkeypatch.setattr(module.clock, "session_date", lambda ts=None: later)
    ap.max_daily_loss_pct = 2.0
    eng.rolling = []
    eng.repo._closed = [_closed("AAA", -210.0)]            # this morning's losses are past the daily limit
    note = ap.rearm()["note"]
    assert not ap.rolling_stopped and "Entries resume now" not in note
    assert "today's closed trades have lost 210" in note and "next session" in note
    assert _run(ap, mkplay(sym="BBB")) == [] and ap.stopped_for_the_day


def test_rearming_on_the_day_it_stopped_resumes_with_the_next_session(monkeypatch):
    from autotradebot.execution import autopilot as module

    eng, ap, asked, _ = _rolling()
    assert _run(ap, mkplay()) == [] and ap.rolling_stopped
    today = clock.session_date()
    nxt = clock.next_trading_day(today)
    out = ap.rearm()
    assert out["ok"] and nxt.isoformat() in out["note"] and "next session" in out["note"]
    p = mkplay(sym="BBB")
    assert _run(ap, p) == [] and eng.approved == []        # not lifted the same day
    assert not ap.rolling_stopped and "entries resume" in ap.status()["rearm_wait"]
    assert ap.status()["headline"]["state"] == "stopped" and "entries resume" in ap.verdict(p)
    monkeypatch.setattr(module.clock, "session_date", lambda ts=None: nxt)
    eng.rolling = []                                       # (the stand-in lists what it is given, whatever the dates)
    assert len(_run(ap, mkplay(sym="CCC"))) == 1 and ap.status()["rearm_wait"] == ""
    assert asked[-1] == (nxt, nxt)                         # the losses that stopped it are not counted again


def test_there_is_nothing_to_rearm_when_the_several_session_stop_has_not_stopped_anything():
    eng, ap, _, _ = _rolling(losses=(-10.0,))
    out = ap.rearm()
    assert not out["ok"] and "nothing to re-arm" in out["reason"]
    assert len(_run(ap, mkplay())) == 1


def test_the_several_session_stop_counts_this_venues_closed_trades_only_and_can_be_off(regular_hours):
    eng, ap, _, _ = _rolling(losses=(-90.0,))
    eng.rolling.append(_closed("OTHER", -500.0, broker="ibkr-paper"))          # another account's loss is not this one's
    eng._venue = "paper"
    assert ap.rolling_loss_reason(10_000.0) is None
    eng.open_losses_usd = lambda: 400.0                    # a loss still open is the daily stop's to count
    assert ap.rolling_loss_reason(10_000.0) is None
    eng.rolling.append(_closed("R9", -70.0))               # 160 closed on this account: past 150
    assert "have lost 160 - past the limit of 1.5% of equity (150)" in ap.rolling_loss_reason(10_000.0)
    off = _rolling(losses=(-900.0,))[1]
    off.rolling_loss_pct = 0.0
    assert off.rolling_loss_reason(10_000.0) is None and len(_run(off, mkplay())) == 1


def test_a_rearm_is_not_undone_by_the_positions_still_open_from_before_it(regular_hours, monkeypatch):
    eng, ap, _, _ = _rolling()                             # 160 closed: stopped
    eng.open_losses_usd = lambda: 120.0                    # and positions from those sessions are still open, down 120
    assert _run(ap, mkplay()) == [] and ap.rolling_stopped
    later = clock.next_trading_day(clock.session_date())
    monkeypatch.setattr(regular_hours.clock, "session_date", lambda ts=None: later)
    assert ap.rearm()["ok"]
    eng.rolling = []                                       # nothing has closed since the re-arm
    assert len(_run(ap, mkplay(sym="BBB"))) == 1 and not ap.rolling_stopped    # the open losses don't stop it again


def test_a_saved_stop_whose_dates_are_not_dates_can_still_be_rearmed_and_never_blocks_for_good():
    ap = AutoPilot(FakeEngine(), _cfg(rolling_loss_pct=1.5), bus=SILENT)
    ap.load_runtime({"rolling_from": "soon", "rolling_stop_day": "", "rolling_stop_reason": "left over"})
    assert ap.status()["rolling_from"] == "" and ap._rearm_wait() == "" and not ap.rolling_stopped
    assert ap._rolling_stop_reason == "" and len(_run(ap, mkplay())) == 1
    odd = AutoPilot(FakeEngine(), _cfg(rolling_loss_pct=1.5), bus=SILENT)
    odd.load_runtime({"rolling_from": 20270104, "rolling_since": "this morning", "rolling_stop_day": "last week"})
    assert odd._rolling_since is None
    assert odd.rolling_stopped and odd._rolling_stop_day == clock.session_date().isoformat()
    assert odd.status()["rolling_from"] == "" and odd.rearm()["ok"] and not odd.rolling_stopped


def test_whatever_else_enters_for_autopilot_can_ask_whether_a_loss_stop_holds(monkeypatch):
    from autotradebot.execution import autopilot as module

    eng, ap, _, _ = _rolling(losses=(-10.0,))
    assert ap.entries_stopped() == ""
    ap._loss_stop_day, ap._loss_stop_reason = ap._day, "today's closed trades have lost 250"
    assert ap.entries_stopped() == "today's closed trades have lost 250"       # the stop for the day
    ap._loss_stop_day = ""
    ap._rolling_stop_day, ap._rolling_stop_reason = ap._day, "the trades closed over the last 5 sessions have lost 160"
    assert "last 5 sessions" in ap.entries_stopped()                            # the several-session stop
    ap.rearm()                                                                  # re-armed the day it stopped
    assert "entries resume" in ap.entries_stopped()
    nxt = clock.next_trading_day(clock.session_date())
    monkeypatch.setattr(module.clock, "session_date", lambda ts=None: nxt)
    assert ap.entries_stopped() == ""


def test_a_failed_read_of_the_last_sessions_keeps_the_last_figure_and_no_read_at_all_stops_nothing():
    eng, ap, _, _ = _rolling(losses=(-100.0,))
    assert ap.rolling_loss_reason(10_000.0) is None        # 100 lost: under 150
    assert ap._realized_rolling() == -100.0

    def locked(first, last):
        raise RuntimeError("database is locked")

    eng.repo.closed_trades_between = locked
    assert ap._realized_rolling() == -100.0                # the figure read last stands
    never = AutoPilot(FakeEngine(equity=10_000.0), _cfg(rolling_loss_pct=1.5), bus=SILENT)
    never.engine.repo.closed_trades_between = locked
    assert never.rolling_loss_reason(10_000.0) is None and len(_run(never, mkplay())) == 1
    plain = AutoPilot(FakeEngine(), _cfg(rolling_loss_pct=1.5), bus=SILENT)     # a repository that can't list them
    assert plain.rolling_loss_reason(100_000.0) is None


# --------------------------------------------------------------------------- #
#  the limits have ranges, and the ceilings come from the config file
# --------------------------------------------------------------------------- #
def test_a_limit_set_past_its_ceiling_is_brought_to_it_and_said():
    ap = AutoPilot(FakeEngine(), _cfg(max_per_strategy=2, max_new_per_cycle=1), bus=SILENT)
    st = ap.configure(max_auto_positions=40, max_auto_trades_per_day=400, max_per_strategy=99, max_new_per_cycle=50)
    assert (st["max_auto_positions"], st["max_auto_trades_per_day"]) == (10, 20)
    assert (st["max_per_strategy"], st["max_new_per_cycle"]) == (10, 10)
    assert len(st["limit_notes"]) == 4 and "open positions of 40 is outside 0-10 - set to 10" in st["limit_notes"][0]
    assert "config.yaml (autopilot.ceilings.max_auto_positions), not from the dashboard" in st["limit_notes"][0]
    assert st["limit_ranges"]["max_auto_positions"] == {"min": 0, "max": 10}
    assert st["limit_ranges"]["max_auto_trades_per_day"] == {"min": 0, "max": 20}
    st = ap.configure(max_auto_positions=3, max_auto_trades_per_day=5)          # inside the range: taken, nothing to say
    assert (st["max_auto_positions"], st["max_auto_trades_per_day"], st["limit_notes"]) == (3, 5, [])
    st = ap.configure(max_auto_positions=-4, max_per_strategy=0, max_new_per_cycle=-1)
    assert (st["max_auto_positions"], st["max_per_strategy"], st["max_new_per_cycle"]) == (0, 1, 1)


def test_the_ceilings_are_the_config_files_and_its_own_value_is_always_allowed():
    tight = SimpleNamespace(max_auto_positions=4, max_auto_trades_per_day=6, max_per_strategy=2, max_new_per_cycle=1,
                            max_daily_loss_pct=1.0, rolling_loss_pct=2.0, rolling_loss_sessions=10)
    ap = AutoPilot(FakeEngine(), _cfg(ceilings=tight, max_per_strategy=2, max_new_per_cycle=1, max_daily_loss_pct=2.0),
                   bus=SILENT)
    st = ap.configure(max_auto_positions=9, max_auto_trades_per_day=9, max_daily_loss_pct=4.0, rolling_loss_sessions=15)
    assert (st["max_auto_positions"], st["max_auto_trades_per_day"]) == (4, 6)
    # the file's own daily stop is 2%, above its ceiling of 1%: the file's word either way, so 2% is the most
    assert st["max_daily_loss_pct"] == 2.0 and st["rolling_loss_sessions"] == 10
    # a limit the file itself sets above the ceiling stays allowed - the dashboard can come back to it, not pass it
    wide = AutoPilot(FakeEngine(), _cfg(max_auto_positions=30), bus=SILENT)
    assert wide.max_auto_positions == 30 and wide.limit_ranges()["max_auto_positions"]["max"] == 30
    assert wide.configure(max_auto_positions=45)["max_auto_positions"] == 30
    assert wide.configure(max_auto_positions=12)["max_auto_positions"] == 12


def test_what_is_not_a_whole_number_is_left_out_of_a_limit():
    ap = AutoPilot(FakeEngine(), _cfg(), bus=SILENT)
    st = ap.configure(max_auto_positions=True, max_auto_trades_per_day="7", max_per_strategy=2.5,
                      max_new_per_cycle=float("nan"), max_daily_loss_pct="3")
    assert (st["max_auto_positions"], st["max_auto_trades_per_day"]) == (2, 3)  # as they were
    assert (st["max_per_strategy"], st["max_new_per_cycle"], st["max_daily_loss_pct"]) == (99, 99, 2.0)
    assert len(st["limit_notes"]) == 5 and "isn't a whole number - it stays 2" in st["limit_notes"][0]
    assert ap.configure(max_auto_positions=4.0)["max_auto_positions"] == 4      # 4.0 is the whole number 4
    assert ap.configure(max_auto_positions=None)["limit_notes"] == []          # not sent: nothing to say


def test_a_setting_that_is_not_a_finite_number_is_left_as_it_was_and_said():
    ap = AutoPilot(FakeEngine(), _cfg(min_reward_risk=2.0, min_confidence=0.5), bus=SILENT)
    ap._roll_day()
    before = ap.to_runtime()
    for bad in (float("inf"), float("-inf"), float("nan"), 10 ** 400, "3", True):
        st = ap.configure(min_reward_risk=bad, min_confidence=bad, min_swing_confidence=bad, max_giveback_pct=bad,
                          max_gross_exposure_pct=bad, replay_loser_r=bad, model_min_p=bad, max_daily_loss_pct=bad)
        assert ap.to_runtime() == before
        assert len(st["limit_notes"]) == 8 and all("isn't a number - it stays" in n for n in st["limit_notes"])
        json.dumps(st, allow_nan=False)                                          # the dashboard's feed can carry it
    st = ap.configure(min_reward_risk=50, min_confidence=0.6, min_swing_confidence=-1)
    assert (st["min_reward_risk"], st["min_confidence"], st["min_swing_confidence"]) == (10.0, 0.6, 0.0)
    assert "minimum reward:risk can't be 50 - set to 10 (its range is 1-10)" in " ".join(st["limit_notes"])
    assert len(st["limit_notes"]) == 2 and ap.configure(min_reward_risk=None)["limit_notes"] == []


def test_a_loss_stop_is_held_to_its_ceiling_and_is_not_switched_off_from_the_dashboard():
    ap = AutoPilot(FakeEngine(), _cfg(max_daily_loss_pct=2.0, rolling_loss_pct=1.5), bus=SILENT)
    st = ap.configure(max_daily_loss_pct=50.0, rolling_loss_pct=9.0)
    assert (st["max_daily_loss_pct"], st["rolling_loss_pct"]) == (5.0, 5.0)
    assert "the daily loss stop of 50% is outside 0.05-5% - set to 5%" in st["limit_notes"][0]
    st = ap.configure(max_daily_loss_pct=0, rolling_loss_pct=0.0)               # "off" is looser than any ceiling
    assert (st["max_daily_loss_pct"], st["rolling_loss_pct"]) == (5.0, 5.0)
    assert "can't be switched off from the dashboard" in st["limit_notes"][0]
    assert ap.configure(max_daily_loss_pct=0.5)["max_daily_loss_pct"] == 0.5    # tighter is always allowed
    assert st["limit_ranges"]["max_daily_loss_pct"] == {"min": 0.05, "max": 5.0}


def test_with_no_ceiling_in_the_file_a_loss_stop_keeps_its_old_range_and_can_be_off():
    none = SimpleNamespace(max_daily_loss_pct=0.0, rolling_loss_pct=0.0)
    ap = AutoPilot(FakeEngine(), _cfg(ceilings=none, max_daily_loss_pct=2.0, rolling_loss_pct=1.5), bus=SILENT)
    st = ap.configure(max_daily_loss_pct=80.0, rolling_loss_pct=0.0)
    assert (st["max_daily_loss_pct"], st["rolling_loss_pct"], st["limit_notes"]) == (50.0, 0.0, [])
    assert ap.configure(max_daily_loss_pct=0.0)["max_daily_loss_pct"] == 0.0
    assert st["limit_ranges"]["max_daily_loss_pct"] == {"min": 0.0, "max": 50.0}
    # a stop the file itself switches off has no ceiling either: the file is the owner's word
    off_in_file = AutoPilot(FakeEngine(), _cfg(max_daily_loss_pct=0.0), bus=SILENT)
    assert off_in_file.configure(max_daily_loss_pct=0.0)["max_daily_loss_pct"] == 0.0
    assert off_in_file.configure(max_daily_loss_pct=12.0)["max_daily_loss_pct"] == 12.0


def test_saved_limits_past_their_ceilings_are_brought_down_at_the_start_and_said(caplog):
    ap = AutoPilot(FakeEngine(), _cfg(max_per_strategy=2, max_new_per_cycle=1, max_daily_loss_pct=2.0), bus=SILENT)
    with caplog.at_level("WARNING"):
        ap.load_runtime({"max_auto_positions": 40, "max_auto_trades_per_day": 40, "max_per_strategy": 3,
                         "max_new_per_cycle": 2, "max_daily_loss_pct": 0.0, "min_confirmations": 99,
                         "min_confidence": 7.0, "min_reward_risk": 0.2})
    assert (ap.max_auto_positions, ap.max_auto_trades_per_day, ap.max_per_strategy, ap.max_new_per_cycle) == (10, 20, 3, 2)
    assert ap.max_daily_loss_pct == 5.0                                         # a saved "off" is not trusted either
    assert (ap.min_confirmations, ap.min_confidence, ap.min_reward_risk) == (10, 1.0, 1.0)
    notes = ap.status()["limit_notes"]
    assert len(notes) == 3 and notes[0].startswith("The saved open positions of 40 is outside 0-10 - set to 10")
    assert sum("autopilot: The saved" in r.message or "autopilot: The daily" in r.message for r in caplog.records) == 3


def test_the_note_that_saved_limits_were_lowered_stays_until_those_limits_are_saved_again():
    ap = AutoPilot(FakeEngine(), _cfg(rolling_loss_pct=1.5), bus=SILENT)
    ap.load_runtime({"max_auto_positions": 40, "max_auto_trades_per_day": 40})
    st = ap.configure(enabled=False)                       # a save that names no limit takes nothing back
    assert len(st["limit_notes"]) == 2 and st["limit_notes"] == st["start_notes"]
    assert "The saved open positions of 40 is outside 0-10 - set to 10" in st["limit_notes"][0]

    again = AutoPilot(FakeEngine(), _cfg(rolling_loss_pct=1.5), bus=SILENT)    # that save wrote 10 and 20
    again.load_runtime(ap.to_runtime())
    assert (again.max_auto_positions, again.max_auto_trades_per_day) == (10, 20)
    assert again.status()["start_notes"] == st["start_notes"]

    st = again.configure(max_auto_positions=8)             # set by the owner now: settled
    assert [n for n in st["start_notes"] if "open positions" in n] == [] and len(st["limit_notes"]) == 1
    st = again.configure(max_auto_positions=30, max_auto_trades_per_day=15)
    assert st["start_notes"] == [] and len(st["limit_notes"]) == 1            # this save's own note
    assert again.configure(enabled=True)["limit_notes"] == []
    last = AutoPilot(FakeEngine(), _cfg(rolling_loss_pct=1.5), bus=SILENT)
    last.load_runtime({**again.to_runtime(), "limit_notes": ["not", "a", "record"]})
    assert last.status()["limit_notes"] == []


# --------------------------------------------------------------------------- #
#  every play keeps the first refusal it met in the session
# --------------------------------------------------------------------------- #
class _NotedRepo(FakeRepo):
    """A repository that keeps the first refusals it is handed - and can lack some rows, as the play log does for
    a play no scan has logged yet."""

    def __init__(self):
        super().__init__()
        self.notes, self.writes, self.unlogged = {}, [], set()

    def note_first_refusals(self, notes):
        self.writes.append(sorted(notes))
        settled = [pid for pid in notes if pid not in self.unlogged]
        for pid in settled:
            if self.notes.get(pid, {}).get("gate") in (None, "unconfirmed", "session"):
                self.notes[pid] = notes[pid]
        return settled


def _noting(**over):
    eng = FakeEngine()
    eng.repo = _NotedRepo()
    return eng, AutoPilot(eng, _cfg(**over), bus=SILENT)


def test_the_first_refusal_of_each_play_is_saved_once_with_its_gate():
    eng, ap = _noting(max_auto_positions=1)
    weak, thin, good, second = (mkplay(sym="WKA", conf=0.4), mkplay(sym="THN", target=101.0), mkplay(sym="GDA"),
                                mkplay(sym="GDB"))
    acts = _run(ap, weak, thin, good, second)
    assert [a["symbol"] for a in acts] == ["GDA"]
    notes = eng.repo.notes
    assert {pid: n["gate"] for pid, n in notes.items()} == {weak.id: "confidence", thin.id: "reward_risk",
                                                            second.id: "positions_full"}
    note = notes[weak.id]
    assert note["reason"] == "confidence 0.40 < 0.60" and note["session"] == clock.session_date().isoformat()
    assert (note["confidence"], note["reward_risk"], note["confirmations"], note["noise"]) == (0.4, 3.0, 1, [])
    assert good.id not in notes and len(eng.repo.writes) == 1                   # one write for the pass
    _run(ap, weak, thin, second)                                                # refused again: nothing new to save
    assert len(eng.repo.writes) == 1 and notes[second.id]["gate"] == "positions_full"


def test_a_play_that_meets_a_pause_is_noted_for_the_check_of_its_own_it_fails():
    eng, ap = _noting(max_daily_loss_pct=1.0)
    ap._realized_today = lambda: -2_000.0                  # stopped for the day before any play is looked at
    weak, good = mkplay(sym="WKA", conf=0.4), mkplay(sym="GDA")
    assert _run(ap, weak, good) == []
    assert eng.repo.notes[weak.id]["gate"] == "confidence"                      # it would have failed anyway
    assert eng.repo.notes[good.id]["gate"] == "daily_stop" and "past the daily limit" in eng.repo.notes[good.id]["reason"]
    assert ap._last_reason[weak.id] == ap._last_reason[good.id]                 # the dashboard still says the stop

    eng, ap = _noting(max_new_per_cycle=1)
    first, paced, weak = mkplay(sym="GDA"), mkplay(sym="GDB"), mkplay(sym="WKA", conf=0.4)
    assert [a["symbol"] for a in _run(ap, first, paced, weak)] == ["GDA"]
    assert {eng.repo.notes[p.id]["gate"] for p in (paced, weak)} == {"pacing", "confidence"}


def test_the_caps_and_the_engines_refusals_are_noted_under_their_own_gates():
    eng, ap = _noting(max_auto_trades_per_day=1, max_auto_positions=5)
    a, b = mkplay(sym="GDA"), mkplay(sym="GDB")
    _run(ap, a, b)
    assert eng.repo.notes[b.id]["gate"] == "day_cap"

    eng, ap = _noting()
    eng.can_execute = False
    p = mkplay(sym="GDC")
    _run(ap, p)
    assert eng.repo.notes[p.id]["gate"] == "assessment"
    assert eng.repo.notes[p.id]["reason"] == "not executable in this session"

    eng, ap = _noting()
    eng.approve_play = lambda pid, operator="operator": {"ok": False, "reason": "the spread is too dear to cross"}
    p = mkplay(sym="GDD")
    _run(ap, p)
    assert eng.repo.notes[p.id]["gate"] == "last_look"

    eng, ap = _noting(cooldown_after_loss=True)
    eng.repo._closed = [_closed("GDE", -50.0)]
    held, cooling = mkplay(sym="HLD"), mkplay(sym="GDE")
    eng.repo.held.add("HLD")
    _run(ap, held, cooling)
    assert (eng.repo.notes[held.id]["gate"], eng.repo.notes[cooling.id]["gate"]) == ("already_held", "cooloff")


def test_a_day_play_still_waiting_to_be_confirmed_is_noted_for_the_check_that_then_turns_it_away():
    for gate, over in (("positions_full", {"max_auto_positions": 0}), ("day_cap", {"max_auto_trades_per_day": 0}),
                       ("daily_stop", {})):
        eng, ap = _noting(min_confirmations=2, **over)
        if gate == "daily_stop":
            ap._realized_today = lambda: -9_000.0          # stopped for the day all along
        p = mkplay(sym="GDA")                              # seen once: not confirmed yet
        _run(ap, p)
        assert eng.repo.notes[p.id]["gate"] == "unconfirmed"
        _run(ap, p)                                        # still waiting: nothing new to save
        assert len(eng.repo.writes) == 1
        for seen in (2, 3):
            p.confirmations = seen
            assert _run(ap, p) == []
        note = eng.repo.notes[p.id]
        assert (note["gate"], note["confirmations"]) == (gate, 2)              # the pass it was confirmed on
        assert len(eng.repo.writes) == 2
        p.confirmations = 1                                # its count starts again: the verdict it met first stands
        _run(ap, p)
        assert eng.repo.notes[p.id]["gate"] == gate and len(eng.repo.writes) == 2


def test_on_ibkr_autopilot_enters_nothing_outside_the_regular_session(monkeypatch):
    session = {"now": clock.Session.PRE}
    monkeypatch.setattr(clock, "current_session", lambda ts=None: session["now"])
    for outside in (clock.Session.PRE, clock.Session.POST, clock.Session.CLOSED):
        for venue in ("ibkr-paper", "ibkr-live"):
            session["now"] = outside
            eng, ap = _noting(trade_types=["INTRADAY", "SWING"], allow_live=True)
            eng._venue = venue
            swing, day, weak = mkplay(sym="GDA", tf=Timeframe.SWING), mkplay(sym="GDB"), mkplay(sym="WKA", conf=0.4)
            assert _run(ap, swing, day, weak) == [] and eng.assess_calls == []
            assert {p.symbol: eng.repo.notes[p.id]["gate"] for p in (swing, day, weak)} == {
                "GDA": "session", "GDB": "session", "WKA": "confidence"}        # its own checks come first
            assert "no stop can act there" in ap.verdict(swing)
            tag = ap.decorate_play({"id": swing.id, "timeframe": "SWING"}, swing)["autopilot"]
            assert tag["eligible"] and "outside the regular session" in tag["waiting"] and not tag["acted"]
            h = _headline(ap)
            assert h["state"] == "closed" and "swing trades wait for the open" in h["text"]
            session["now"] = clock.Session.REGULAR                              # the open: neither was dropped
            assert [a["symbol"] for a in _run(ap, swing, day)] == ["GDA", "GDB"]


def test_on_the_simulator_a_swing_trade_is_still_entered_outside_the_regular_session(monkeypatch):
    monkeypatch.setattr(clock, "current_session", lambda ts=None: clock.Session.PRE)
    for venue in ("paper", None):
        eng = FakeEngine()
        eng._venue = venue
        ap = AutoPilot(eng, _cfg(trade_types=["SWING"]), bus=SILENT)
        assert _headline(ap)["state"] == "taking"
        assert [a["symbol"] for a in _run(ap, mkplay(sym="GDA", tf=Timeframe.SWING))] == ["GDA"]


def test_a_play_that_waited_for_the_session_is_noted_for_the_check_that_then_turns_it_away(monkeypatch):
    session = {"now": clock.Session.PRE}
    monkeypatch.setattr(clock, "current_session", lambda ts=None: session["now"])
    eng, ap = _noting(trade_types=["SWING"], max_auto_positions=0)
    eng._venue = "ibkr-paper"
    p = mkplay(sym="GDA", tf=Timeframe.SWING)
    _run(ap, p)
    _run(ap, p)
    assert eng.repo.notes[p.id]["gate"] == "session" and len(eng.repo.writes) == 1
    session["now"] = clock.Session.REGULAR
    _run(ap, p)
    assert eng.repo.notes[p.id]["gate"] == "positions_full"


def test_a_day_play_that_never_confirms_stays_noted_as_unconfirmed():
    eng, ap = _noting(min_confirmations=2)
    p, bought = mkplay(sym="GDA"), mkplay(sym="GDB")
    for _ in range(3):
        _run(ap, p)
    assert eng.repo.notes[p.id]["gate"] == "unconfirmed" and "not confirmed yet" in eng.repo.notes[p.id]["reason"]
    assert len(eng.repo.writes) == 1 and ap._first_pending == {}
    _run(ap, bought)                                       # one that confirms and is taken met no verdict either
    bought.confirmations = 2
    assert [a["symbol"] for a in _run(ap, bought)] == ["GDB"]
    assert eng.repo.notes[bought.id]["gate"] == "unconfirmed"


def test_a_verdict_is_saved_though_the_note_that_the_play_was_waiting_never_landed():
    eng, ap = _noting(min_confirmations=2, max_auto_positions=0)
    ap.FIRST_SAVE_S = 0.0
    p = mkplay(sym="GDA")
    eng.repo.unlogged.add(p.id)                            # no scan has logged it yet
    for _ in range(ap.FIRST_TRIES - 1):
        _run(ap, p)
    p.confirmations = 2
    _run(ap, p)
    eng.repo.unlogged.clear()
    _run(ap, p)
    assert eng.repo.notes[p.id]["gate"] == "positions_full"


def test_a_note_for_a_play_not_in_the_log_yet_is_tried_again_and_then_dropped():
    eng, ap = _noting()
    ap.FIRST_SAVE_S = 0.0
    p = mkplay(sym="WKA", conf=0.4)
    eng.repo.unlogged.add(p.id)
    _run(ap, p)
    assert eng.repo.writes == [[p.id]] and eng.repo.notes == {}
    eng.repo.unlogged.clear()                              # a scan logs it: the next save lands
    _run(ap, p)
    assert eng.repo.notes[p.id]["gate"] == "confidence" and len(eng.repo.writes) == 2
    _run(ap, p)
    assert len(eng.repo.writes) == 2                       # saved: not written again

    eng, ap = _noting()
    ap.FIRST_SAVE_S = 0.0
    never = mkplay(sym="WKB", conf=0.4)
    eng.repo.unlogged.add(never.id)
    for _ in range(ap.FIRST_TRIES + 3):
        _run(ap, never)
    assert len(eng.repo.writes) == ap.FIRST_TRIES and ap._first_pending == {}  # given up, not asked for ever


def test_a_new_session_notes_each_plays_first_refusal_afresh_and_a_failed_save_costs_nothing(monkeypatch):
    from autotradebot.execution import autopilot as module

    eng, ap = _noting()
    p = mkplay(sym="WKA", conf=0.4)
    _run(ap, p)
    tomorrow = module.clock.next_trading_day(module.clock.session_date())
    monkeypatch.setattr(module.clock, "session_date", lambda ts=None: tomorrow)
    _run(ap, p)
    assert len(eng.repo.writes) == 2 and ap._first_pending == {}

    def locked(notes):
        raise RuntimeError("database is locked")

    eng, ap = _noting()
    eng.repo.note_first_refusals = locked
    good = mkplay(sym="GDA")
    assert len(_run(ap, mkplay(sym="WKB", conf=0.4), good)) == 1                # the pass goes on


# --------------------------------------------------------------------------- #
#  practice size, in the strip's words
# --------------------------------------------------------------------------- #
def test_the_strip_says_what_practice_size_comes_to_in_the_engines_words(session_open):
    eng = FakeEngine()
    eng.practice_note = lambda: "0.25% of the account at risk a trade, 3% of it at most in one position"
    ap = AutoPilot(eng, _cfg(require_proven=False), bus=SILENT)
    text = _headline(ap)["text"]
    assert "unproven setups at practice size (0.25% of the account at risk a trade, 3% of it at most in one position)" in text
    assert ap.status()["practice_note"].startswith("0.25% of the account")
    assert AutoPilot(FakeEngine(), _cfg(), bus=SILENT).status()["practice_note"] == "a quarter of the usual risk"
