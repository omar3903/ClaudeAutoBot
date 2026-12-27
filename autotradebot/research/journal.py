"""The daily review: learning from each session's trades, mistakes and missed chances.

The trading books the strategies learn from all come back to the same habit. Aziz keeps
a journal of every trade; Douglas wants the rules followed and results judged over many
trades, never one; Chan calls paper and live trading the only true out-of-sample test of
a strategy. After the close the review gathers, for one session:

- **the trades** that closed, each with what it was taken on - its noise flags, the scans
  that confirmed it, the price's character, the volatility forecast, the market's regime -
  kept in the play's evidence when it was approved;
- **the mistakes** - rule breaks and patterns that cost money: a loss well past the planned
  1R, a winner of 1R or more closed at a loss, a trade taken through a noise flag or before
  it was confirmed, going straight back into a stock that had just stopped out;
- **the plays that weren't taken** and how each would have gone, followed on the session's
  5-minute candles exactly the way the replay follows a trade, the way Autopilot enters: from
  the moment its confirmations reached Autopilot's minimum, with the values it had then (one
  never confirmed, from the moment it was on the board with the values it was recorded with).
  An entry sent that never filled is no fill - what it would have made had it filled is kept
  apart - and a play the last look refused pays the spread that look read. Grouped by noise
  flag, so every check is tested on live plays every day, and by whether Autopilot's checks
  passed them;
- **each strategy's real record** over the last 20 sessions against its replay record,
  and the evidence weight that follows (research/weights.py);
- **lessons** - plain sentences drawn from all of it.

A record the owner has marked as left out of statistics (Trade.excluded) stays in the lists, marked, and is
counted in none of the figures: the session's cards, each setup's real-trade record, the fills measured. A
review is written once, so a mark set or lifted afterwards is applied when the review is read (without_left_out).

Reviews are kept in the database (daily_reviews) and as JSON files under data/journal/.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import pandas as pd

from ..core.enums import Side, StrategyKind, Timeframe
from ..core.models import Play
from ..scanner.noise import LABELS as NOISE_LABELS
from ..util import clock
from .features import play_features
from .replay import ReplaySettings, shadow_trade
from .results import dollars_at_risk, money_record, session_of
from .significance import welch_t

log = logging.getLogger(__name__)

NY = "America/New_York"
ROLLING_SESSIONS = 20
MAX_SHADOWS = 150
BEYOND_STOP_R = -1.2              # a loss this deep went past the stop by more than slippage and commission
GAVE_BACK_R = 1.0                 # a trade up this much shouldn't end in a loss
DRIFT_R = 0.3                     # real results this far under the replay's are drifting
MIN_LIVE = 10
MIN_GROUP = 5                     # plays on each side before a comparison is told
NOISE_MARGIN_R = 0.10             # a check helped or cost only when the two sides differ by this much a play
MIN_T = 1.0                       # ... and by a standard error or more (Welch's t), not one lucky play's worth
#: a play whose entry order went out - or was going out - when no trade came of it: it was sent and never filled
SENT_UNFILLED = frozenset({"ACCEPTED", "SUBMITTED", "WORKING", "CANCELED", "ERROR"})
TURBULENT = 0.7
TAKEN = frozenset({"ACCEPTED", "SUBMITTED", "WORKING", "PARTIAL", "FILLED"})
#: what the play board keeps in a play's evidence from one sighting to the next (engine/board.py KEPT_EVIDENCE)
BOARD_NOTES = ("confirmed_at", "as_confirmed", "last_look")
LABELS = {**NOISE_LABELS, "unconfirmed": "seen on only one candle"}


def review_day(now: Optional[dt.datetime] = None, review_at: str = "16:15") -> dt.date:
    """The session a review is due for: today once ``review_at`` (ET) has passed on a trading
    day, otherwise the session before."""
    now = now or clock.now_ny()
    today = now.date()
    try:
        hour, minute = (int(x) for x in str(review_at).split(":"))
        at = dt.time(hour, minute)
    except ValueError:
        at = dt.time(16, 15)
    if clock.is_trading_day(today) and now.time() >= at:
        return today
    return clock.prev_trading_day(today)


# ---------------------------------------------------------------- records
def _stats(values: Iterable[Optional[float]]) -> Dict[str, Any]:
    rs = [float(r) for r in values if r is not None]
    if not rs:
        return {"trades": 0}
    wins = [r for r in rs if r > 0]
    return {"trades": len(rs), "win_rate": round(len(wins) / len(rs), 3), "expectancy_r": round(sum(rs) / len(rs), 3),
            "total_r": round(sum(rs), 2), "best_r": round(max(rs), 2), "worst_r": round(min(rs), 2)}


def counted(trades: Iterable[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """The records that count toward statistics: all but the ones the owner marked as left out of them."""
    return [t for t in trades if not t.get("excluded")]


def live_records(trades: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Each strategy's closed real trades in R, with the R multiples themselves. A record marked as left out of
    statistics isn't one of them - so it is in no evidence weight, no stated odds and no half-Kelly size either,
    which are all made from these."""
    by_strategy: Dict[str, List[float]] = {}
    money: Dict[str, List[Dict[str, Any]]] = {}
    for t in counted(trades):
        if t.get("r_multiple") is not None:
            by_strategy.setdefault(t["strategy"], []).append(round(float(t["r_multiple"]), 4))
            # the money behind the R, as booked (a pair trade's row carries none): see results.money_record
            money.setdefault(t["strategy"], []).append(
                {"pl": t.get("realized_pl"), "risk": dollars_at_risk(t), "session": session_of(t)})
    return {key: {**_stats(rs), "r": rs, **money_record(money[key])} for key, rs in by_strategy.items()}


def _risk_per_share(t: Mapping[str, Any]) -> float:
    stop = t.get("initial_stop_price") or t.get("stop_price")
    return abs(float(t["entry_price"]) - float(stop)) if stop and t.get("entry_price") else 0.0


def _at_entry(t: Mapping[str, Any]) -> Dict[str, Any]:
    return (((t.get("play") or {}).get("evidence") or {}).get("at_entry")) or {}


def _in_r(t: Mapping[str, Any], key: str) -> Optional[float]:
    risk = _risk_per_share(t)
    return round(float(t[key]) / risk, 2) if risk and t.get(key) is not None else None


def _exit_reason(t: Mapping[str, Any]) -> Optional[str]:
    """How a trade ended, saying so when that was only the last of the parts it left in."""
    reason, parts = t.get("exit_reason"), int(t.get("exit_parts") or 0)
    return f"{reason} (last of {parts} exits)" if reason and parts > 1 else reason


def trade_rows(trades: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """The closed trades as the review shows them. A position taken off in parts is shown whole: the
    shares it was entered with, at the size-weighted average of every exit - its exit_price is only the
    last part's - so (exit - entry) x quantity comes to its P/L; a record with no exit fills keeps its own."""
    rows = []
    for t in trades:
        play, average = t.get("play") or {}, t.get("exit_avg_price")
        rows.append({
            "id": t["id"], "symbol": t["symbol"], "side": t["side"], "strategy": t["strategy"],
            "timeframe": t["timeframe"], "venue": t.get("broker"), "entry_time": t.get("entry_time"),
            "exit_time": t.get("exit_time"), "entry": t.get("entry_price"),
            "exit": average if average is not None else t.get("exit_price"),
            "last_exit": t.get("exit_price"), "exit_parts": int(t.get("exit_parts") or 0),
            "quantity": t.get("initial_quantity") or t.get("quantity"), "r": t.get("r_multiple"), "pl": t.get("realized_pl"),
            "exit_reason": _exit_reason(t), "mfe_r": _in_r(t, "mfe"), "mae_r": _in_r(t, "mae"),
            "rationale": play.get("rationale", ""),
            "evidence": {k: v for k, v in (play.get("evidence") or {}).items() if k != "spark"},
            "excluded": bool(t.get("excluded")),        # listed, and counted in none of the session's figures
        })
    return rows


#: the session's figures that closed_stats makes - the ones a mark set or lifted later changes
CLOSED_STATS = ("trades", "win_rate", "expectancy_r", "total_r", "best_r", "worst_r", "realized_pl", "lost_over_1r",
                "by_strategy", "left_out")


def closed_stats(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The session's figures from its closed trades, as trade_rows lists them: the ones marked as left out of
    statistics are counted apart (``left_out``) and are in none of the rest."""
    kept = [r for r in rows if not r.get("excluded")]
    rs = [r.get("r") for r in kept]
    return {**_stats(rs), "realized_pl": round(sum(float(r.get("pl") or 0.0) for r in kept), 2),
            # to the hundredth of an R, as the lessons show it: a loss that reads -1.00R didn't lose more than 1R
            "lost_over_1r": sum(1 for r in rs if r is not None and round(float(r), 2) < -1.0),
            "by_strategy": {k: _stats(r.get("r") for r in kept if r["strategy"] == k)
                            for k in sorted({r["strategy"] for r in kept})},
            "left_out": len(rows) - len(kept)}


def without_left_out(review: Mapping[str, Any], left_out: Iterable[str],
                     rolling: Optional[Sequence[Mapping[str, Any]]] = None) -> Dict[str, Any]:
    """A stored review as it reads with the marks as they stand now. A review is written once, after its
    session; a record marked as left out of statistics afterwards - or counted again - would otherwise keep
    its old place in the session's cards and in each setup's real-trade record for good.

    ``left_out``: the ids of the records marked now; ``rolling``: the closed trades of the review's rolling
    sessions, each with its mark, for the per-setup table (None leaves that table as it was written). The
    session's trades stay listed, each with its mark; the figures made from them are counted again, and a
    sentence at the top of the lessons says so - the other sentences stand as written. A review no mark has
    touched since it was written comes back as it is."""
    marked = set(left_out)
    rows = [dict(r) for r in review.get("trades") or []]
    was = {r.get("id") for r in rows if r.get("excluded")}
    now = {r.get("id") for r in rows if r.get("id") in marked}
    wrote = int((review.get("left_out") or {}).get("window") or 0)
    in_window = sum(1 for t in rolling if t.get("excluded")) if rolling is not None else wrote
    table = None
    if rolling is not None and (in_window or wrote):
        live, table = live_records(rolling), []
        for row in review.get("strategies") or []:
            row = _drift({**row, **_real_columns(live.get(row["strategy"]) or {})})
            if row["live_trades"] or row.get("replay_trades"):
                table.append(row)
        have = {row["strategy"] for row in table}
        # a setup whose only trades were left out when the review was written, and count again now
        table += [_drift({"strategy": key, "title": key, **_real_columns(live[key]), "replay_trades": 0,
                          "replay_r": None, "held_out_r": None, "evidence_weight": 1.0})
                  for key in sorted(set(live) - have)]
        if table == list(review.get("strategies") or []):
            table = None                                  # written with these very marks: nothing to count again
    recount_table = table is not None
    if was == now and not recount_table:
        return dict(review)
    out = dict(review)
    for r in rows:
        r["excluded"] = r.get("id") in now
    out["trades"] = rows
    out["day"] = {**{k: v for k, v in (review.get("day") or {}).items() if k not in CLOSED_STATS}, **closed_stats(rows)}
    if recount_table:
        out["strategies"] = table
    out["left_out"] = {"day": len(now), "window": in_window, "recounted": True}
    # the two sentences made from the closed trades are written again; the rest stand as they were written
    old = review.get("day") or {}
    first, gone = _closed_sentence(old), _left_out_sentence(old)
    kept = [_closed_sentence(out["day"]) if line == first else line
            for line in review.get("lessons") or [] if not (gone and line == gone)]
    note = ((_left_out_sentence(out["day"]) + " " if now else "")
            + "The marks on the records left out of statistics have changed since this report was written: the session's "
            "figures" + (" and each setup's real-trade record" if recount_table else "")
            + " were counted again to match, and the other sentences here stand as they were written.")
    out["lessons"] = [note, *kept]
    return out


def opened_rows(trades: Sequence[Mapping[str, Any]], marks: Mapping[str, float]) -> List[Dict[str, Any]]:
    """The positions opened this session and what each was taken on. For the ones still open,
    ``marks`` (symbol -> the session's close, or the latest price) says where they stood at the
    review, in R and in money; a position opened and closed the same session carries its result."""
    rows = []
    for t in trades:
        play, risk = t.get("play") or {}, _risk_per_share(t)
        still = t.get("status") == "OPEN"
        entry, qty = float(t.get("entry_price") or 0.0), float(t.get("quantity") or 0.0)
        sign = 1.0 if t.get("side") == "LONG" else -1.0
        mark = float(marks[t["symbol"]]) if still and marks.get(t["symbol"]) else None
        rows.append({
            "id": t["id"], "symbol": t["symbol"], "side": t["side"], "strategy": t["strategy"],
            "timeframe": t["timeframe"], "venue": t.get("broker"), "entry_time": t.get("entry_time"),
            "entry": t.get("entry_price"), "quantity": t.get("initial_quantity") or t.get("quantity"),
            "stop": t.get("initial_stop_price") or t.get("stop_price"),
            "target": t.get("initial_target_price") or t.get("target_price"),
            "risk": round(risk * float(t.get("initial_quantity") or qty), 2) if risk else None,
            "still_open": still, "expected_exit_at": t.get("expected_exit_at"),
            "mark": mark, "open_r": round(sign * (mark - entry) / risk, 2) if mark and risk else None,
            "open_pl": round(sign * (mark - entry) * qty + float(t.get("banked_pl") or 0.0), 2) if mark else None,
            "r": None if still else t.get("r_multiple"), "pl": None if still else t.get("realized_pl"),
            "exit_reason": None if still else _exit_reason(t),
            "entry_slippage_bps": t.get("entry_slippage_bps"), "rationale": play.get("rationale", ""),
            "evidence": {k: v for k, v in (play.get("evidence") or {}).items() if k != "spark"},
        })
    return rows


# ---------------------------------------------------------------- mistakes
def find_mistakes(trades: Sequence[Mapping[str, Any]], *, skip_noise: Iterable[str], min_confirmations: int,
                  styles: Mapping[str, str]) -> List[Dict[str, Any]]:
    skip = set(skip_noise)
    out: List[Dict[str, Any]] = []

    def add(kind: str, severity: str, t: Mapping[str, Any], detail: str) -> None:
        out.append({"kind": kind, "severity": severity, "trade_id": t["id"], "symbol": t["symbol"],
                    "strategy": t["strategy"], "r": t.get("r_multiple"), "detail": detail})

    stopped_out: Dict[str, str] = {}
    for t in sorted(trades, key=lambda t: t.get("entry_time") or ""):
        r, entry, mfe_r = t.get("r_multiple"), _at_entry(t), _in_r(t, "mfe")
        if r is not None and r < BEYOND_STOP_R:
            add("loss_beyond_stop", "high", t, f"lost {r:+.2f}R - {-1.0 - r:.2f}R past the planned stop: the stop was "
                                               "gapped or the exit came late")
        # break-even isn't a loss: only a winner that closed below zero gave it back
        if r is not None and r < 0 and mfe_r is not None and mfe_r >= GAVE_BACK_R:
            add("gave_back_winner", "medium", t, f"was up {mfe_r:+.2f}R and still closed at {r:+.2f}R")
        flags = [f for f in entry.get("noise", []) if f in skip]
        if flags:
            add("took_noise", "medium", t, "taken while flagged: " + ", ".join(LABELS.get(f, f) for f in flags))
        if t.get("timeframe") == "INTRADAY" and entry and int(entry.get("confirmations") or 1) < min_confirmations:
            # counted on 5-minute candles once confirm_on_new_candle came in; on scans before
            seen = "candle(s)" if (entry.get("settings") or {}).get("confirm_on_new_candle") else "scan(s)"
            add("unconfirmed", "medium", t, f"taken after {int(entry.get('confirmations') or 1)} {seen}, before the "
                                            f"{min_confirmations} in a row a day trade needs")
        if t["symbol"] in stopped_out and (t.get("entry_time") or "") > stopped_out[t["symbol"]]:
            add("reentered_after_loss", "medium", t, "went back into a stock that had already lost that session")
        if r is not None and r < 0 and t.get("exit_time"):
            stopped_out[t["symbol"]] = min(stopped_out.get(t["symbol"], t["exit_time"]), t["exit_time"])
        turbulent = (entry.get("market_regime") or {}).get("p_turbulent")
        if styles.get(t["strategy"]) == "momentum" and turbulent is not None and turbulent >= TURBULENT:
            add("against_regime", "info", t, f"a momentum setup taken while the market was turbulent "
                                             f"(P {turbulent:.2f})")
        if entry.get("unproven"):
            add("unproven_strategy", "info", t, str(entry["unproven"]))
        if t.get("overdue_notified"):
            add("held_past_plan", "info", t, "held past the time it was expected to take")
        if str(t.get("exit_reason") or "").startswith("manual") and r is not None and -1.0 < r < 0:
            add("closed_by_hand", "info", t, f"closed by hand at {r:+.2f}R, before its stop or target")
    return out


# ---------------------------------------------------------------- plays not taken
def _key(row: Mapping[str, Any]) -> tuple:
    return row.get("symbol"), row.get("strategy"), row.get("side")


def _sent(row: Mapping[str, Any]) -> bool:
    return row.get("status") in SENT_UNFILLED


def _stamped(row: Mapping[str, Any]) -> bool:
    """Whether the row reached Autopilot's confirmations - the board stamped when (engine/board.py)."""
    return bool((row.get("evidence") or {}).get("confirmed_at"))


def _capped(ranked: Sequence[Mapping[str, Any]], limit: Optional[int]) -> List[Mapping[str, Any]]:
    """The ``limit`` highest-scoring of ``ranked``, and every entry sent among the rest: what became of an
    order that went out is worth knowing whatever its score."""
    return list(ranked) if limit is None else [*ranked[:limit], *(p for p in ranked[limit:] if _sent(p))]


def first_sightings(plays: Sequence[Mapping[str, Any]], limit: Optional[int] = MAX_SHADOWS,
                    booked: Iterable[Any] = ()) -> List[Mapping[str, Any]]:
    """Each day-trade setup the first time it was offered, when it was never taken - or, when its
    entry was sent and never filled, the row it was sent from, which holds what it was sent on; else,
    when it first reached Autopilot's confirmations on a later row (a setup that leaves the board and
    comes back is logged again under a new play), that row, which holds the moment and the values.
    The highest-scoring ones when there are too many to follow, and the entries sent past them all the
    same (``limit=None``: every one). A setup was taken when an entry of it filled or a trade was
    booked from one of its rows (``booked``: those play ids) - a row still marked sent with no trade
    booked is an entry sent that never filled, as sent_unfilled counts it."""
    have = set(booked) - {None}
    traded = {_key(p) for p in plays if (p.get("status") in TAKEN and not _sent(p)) or p.get("id") in have}
    chosen: Dict[tuple, Mapping[str, Any]] = {}
    for p in sorted(plays, key=lambda p: p.get("created_at") or ""):
        if p.get("timeframe") != "INTRADAY" or p.get("kind") != "TECHNICAL" or _key(p) in traded:
            continue
        held = chosen.get(_key(p))
        if (held is None or (_sent(p) and not _sent(held))
                or (_stamped(p) and not _stamped(held) and not _sent(held))):
            chosen[_key(p)] = p
    return _capped(sorted(chosen.values(), key=lambda p: -float(p.get("score") or 0.0)), limit)


def sent_unfilled(plays: Sequence[Mapping[str, Any]], booked: Iterable[Any]) -> int:
    """The entries sent that never filled: the play-log rows whose order went out when no trade came of
    them (``booked``: the play ids the session's trades were opened from)."""
    have = set(booked)
    return sum(1 for p in plays if p.get("status") in SENT_UNFILLED and p.get("id") not in have)


def setups_offered(plays: Sequence[Mapping[str, Any]]) -> int:
    """How many setups the plays were: a setup that leaves the board and comes back is written again under
    a new play, so the rows count comebacks as much as setups."""
    return len({(p.get("symbol"), p.get("strategy"), p.get("side"), p.get("timeframe")) for p in plays})


def _play(row: Mapping[str, Any]) -> Optional[Play]:
    try:
        play = Play(symbol=row["symbol"], side=Side(row["side"]), strategy=row["strategy"],
                    kind=StrategyKind(row["kind"]), timeframe=Timeframe(row["timeframe"]), entry=float(row["entry"]),
                    stop=float(row["stop"]), targets=[float(t) for t in (row.get("targets") or [])])
    except (KeyError, TypeError, ValueError):
        return None
    play.noise = list(row.get("noise") or [])
    play.confirmations = int(row.get("confirmations") or 1)
    play.expected_hold_typical, play.expected_hold_max = held_for(row)
    return play if play.targets else None


def held_for(row: Mapping[str, Any]) -> tuple:
    """A play-log row's (typical, longest) hold - (0, 0) for a row written before it was kept."""
    hold = (row.get("evidence") or {}).get("expected_hold") or (0.0, 0.0)
    try:
        return float(hold[0] or 0.0), float(hold[1] or 0.0)
    except (TypeError, ValueError, IndexError):
        return 0.0, 0.0


def _ny(stamp: Any) -> Optional[pd.Timestamp]:
    """A recorded time in New York - one without a zone is UTC, the way the database keeps it."""
    try:
        at = pd.Timestamp(stamp)
    except (TypeError, ValueError):
        return None
    if pd.isna(at):
        return None
    return (at.tz_localize("UTC") if at.tzinfo is None else at).tz_convert(NY)


def _offered_at(row: Mapping[str, Any], seen_at: pd.Timestamp) -> pd.Timestamp:
    """When a play row was on the board with the values it holds. A row keeps the values of the last scan
    that wrote it, and a scan's plays reach the board only when it finishes - a wide scan's with their
    chunk, each a scan of its own on record - so the later of the setup's first sighting and that finish
    (the first sighting alone when the scan wasn't recorded). A row that was sent holds what it was sent
    on, so it starts when it went out."""
    later = [_ny(row.get("scan_finished_at"))]
    if _sent(row):
        later.append(_ny(((row.get("evidence") or {}).get("at_entry") or {}).get("at")))
    return max([seen_at, *(t for t in later if t is not None)])


def _confirmed(row: Mapping[str, Any]) -> Tuple[Optional[pd.Timestamp], Mapping[str, Any]]:
    """When a play row's confirmations first reached Autopilot's minimum - when Autopilot would have taken
    it (engine/board.py stamps it) - and the row with the values the play had then: a row holds the last scan
    that wrote it, and each scan prices the play at its own moment. (None, the row) for a play never confirmed
    or logged before the moment was kept, and for an entry sent - its row holds what it was sent on. Its evidence
    is the play's then too - the readings its features and time stop come from, which a later scan took after
    the entry - with the notes the board keeps on the row (engine/board.py KEPT_EVIDENCE: the last look)."""
    evidence = row.get("evidence") or {}
    at, values = _ny(evidence.get("confirmed_at")), evidence.get("as_confirmed")
    if at is None or not isinstance(values, Mapping) or _sent(row):
        return None, row
    then = values.get("evidence")
    if not isinstance(then, Mapping):                 # stamped before its readings were kept with it
        return at, {**row, **values}
    notes = {k: evidence[k] for k in BOARD_NOTES if k in evidence}
    return at, {**row, **values, "evidence": {**then, **notes}}


def _spread_r(row: Mapping[str, Any], trade: Any, stop: float) -> float:
    """The spread read by the last look that refused the play's entry (engine.approve_play), in R of its
    shadow trade - a fill crosses it, half going in and half coming out, and the candles don't show it. 0 when
    no last look refused it or the look read no spread."""
    look = (row.get("evidence") or {}).get("last_look") or {}
    if trade is None or not look:
        return 0.0
    try:
        bid, ask = float(look.get("bid") or 0.0), float(look.get("ask") or 0.0)
        bps, mid = float(look.get("spread_bps") or 0.0), float(look.get("mid") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    spread = ask - bid if 0 < bid < ask else bps * mid / 1e4
    risk = abs(float(trade.entry) - float(stop))
    return round(spread / risk, 4) if spread > 0 and risk > 0 else 0.0


def _compare(flagged: Sequence[Mapping[str, Any]], rest: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    def avg(rows):
        return round(sum(r["r"] for r in rows) / len(rows), 3) if rows else None
    out = {"flagged": len(flagged), "rest": len(rest), "flagged_avg_r": avg(flagged), "rest_avg_r": avg(rest), "t": None}
    if len(flagged) < MIN_GROUP or len(rest) < MIN_GROUP:
        out["verdict"] = "too few plays to tell"
        return out
    f_rs, r_rs = [r["r"] for r in flagged], [r["r"] for r in rest]
    diff, t = sum(f_rs) / len(f_rs) - sum(r_rs) / len(r_rs), welch_t(f_rs, r_rs)
    out["t"] = round(t, 2) if t is not None else None
    # a few hundredths of an R, or a gap one lucky play could make, is a session's noise, not the check's doing -
    # and only the first is told as the two sides doing about as well: a wide gap that noisy isn't a tie either
    if abs(diff) < NOISE_MARGIN_R:
        out["verdict"] = "no clear difference - the plays it flags did about as well as the rest"
    elif t is not None and abs(t) < MIN_T:
        out["verdict"] = "no clear difference - the gap is within one session's noise"
    elif diff < 0:
        out["verdict"] = "helped - the plays it flags did worse"
    else:
        out["verdict"] = "cost - the plays it flags did better"
    return out


def shadow_outcomes(plays: Sequence[Mapping[str, Any]], bars: Mapping[str, pd.DataFrame], day: dt.date,
                    settings: ReplaySettings, passes: Callable[[Mapping[str, Any]], bool],
                    booked: Iterable[Any] = ()) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    # every setup not taken is counted, so the ones followed are told as the share of them they are
    eligible = first_sightings(plays, limit=None, booked=booked)
    past_cap = 0
    for i, row in enumerate(_capped(eligible, MAX_SHADOWS)):
        seen_at = _ny(row.get("created_at"))
        confirmed_at, row = _confirmed(row)
        frame, play = bars.get(row["symbol"]), _play(row)
        if frame is None or play is None or seen_at is None:
            continue
        past_cap += i >= MAX_SHADOWS                   # an entry sent that scored below the ones followed
        # entered on the next bar after the moment Autopilot would have taken it - its confirmations reached
        # the minimum - with the values it had then; one never confirmed, after it was on the board as recorded.
        # Either way its values, confirmations, features and checks all describe the moment it enters
        offered_at = max(seen_at, confirmed_at) if confirmed_at is not None else _offered_at(row, seen_at)
        session = frame[frame.index.date == day]
        features = play_features(row, now=offered_at)
        trade = shadow_trade(play, session, offered_at, settings, features=features) if len(session) else None
        spread_r = _spread_r(row, trade, play.stop)
        r = round(trade.r - spread_r, 3) if trade else None
        # an entry that went out and never filled made nothing: what it would have made had it filled is apart
        sent = _sent(row)
        took = None if sent else trade
        rows.append({"play_id": row.get("id"), "symbol": play.symbol, "side": play.side.value, "strategy": play.strategy,
                     "timeframe": play.timeframe.value, "seen_at": seen_at.isoformat(),
                     "confirmed_at": confirmed_at.isoformat() if confirmed_at is not None else None,
                     "offered_at": offered_at.isoformat(), "sent": sent, "noise": play.noise,
                     "confirmations": play.confirmations,
                     "score": row.get("score"), "confidence": row.get("confidence"),
                     "reward_risk": row.get("reward_risk"), "passed_checks": bool(passes(row)),
                     "filled": took is not None, "r": r if took else None, "if_filled_r": r if sent else None,
                     "spread_r": spread_r or None, "mfe_r": took.mfe_r if took else None,
                     "entered_at": took.entered_at if took else None, "exited_at": took.exited_at if took else None,
                     "entry": took.entry if took else None, "exit": took.exit if took else None,
                     "exit_reason": (took.exit_reason if took else "no fill - the entry was sent and never filled"
                                     if sent else "no fill - the price had already moved away"),
                     "features": features})
    filled = [r for r in rows if r["filled"]]
    flags = sorted({f for r in filled for f in r["noise"]})
    by_noise = {f: _compare([r for r in filled if f in r["noise"]], [r for r in filled if f not in r["noise"]])
                for f in flags}
    if flags:
        by_noise["all_checks"] = _compare([r for r in filled if r["noise"]], [r for r in filled if not r["noise"]])
    ranked = sorted(filled, key=lambda r: r["r"])
    passed, away = [r for r in filled if r["passed_checks"]], [r for r in filled if not r["passed_checks"]]
    split = _compare(away, passed)                    # the checks "flag" the plays they turn away
    return {
        "eligible": len(eligible), "cap": MAX_SHADOWS if len(eligible) > MAX_SHADOWS else None,
        "sent_past_cap": past_cap,
        "followed": len(rows), "filled": len(filled), "summary": _stats(r["r"] for r in filled),
        "checks": {"passed": _stats(r["r"] for r in passed), "turned_away": _stats(r["r"] for r in away),
                   "verdict": split["verdict"].split(" - ")[0], "t": split["t"]},
        "by_noise": by_noise,
        "by_strategy": {k: _stats(r["r"] for r in filled if r["strategy"] == k) for k in sorted({r["strategy"] for r in filled})},
        "best_missed": [r for r in reversed(ranked) if r["r"] > 0][:5],
        "worst_avoided": [r for r in ranked if r["r"] < 0][:5],
        "plays": rows,
    }


# ---------------------------------------------------------------- strategies
def strategy_table(live: Mapping[str, Mapping[str, Any]], replay: Mapping[str, Mapping[str, Any]],
                   evidence: Mapping[str, Mapping[str, Any]], titles: Mapping[str, str]) -> List[Dict[str, Any]]:
    rows = []
    for key in sorted(set(live) | set(replay)):
        real, replayed = live.get(key) or {}, replay.get(key) or {}
        if not real.get("trades") and not replayed.get("trades"):
            continue
        rows.append(_drift({"strategy": key, "title": titles.get(key, key), **_real_columns(real),
                            "replay_trades": replayed.get("trades", 0), "replay_r": replayed.get("expectancy_r"),
                            "held_out_r": (replayed.get("out_of_sample") or {}).get("expectancy_r"),
                            "evidence_weight": (evidence.get(key) or {}).get("multiplier", 1.0)}))
    return rows


def _real_columns(real: Mapping[str, Any]) -> Dict[str, Any]:
    """A setup's real-trade record (one of live_records) as the table's columns: how many, their average R,
    and beside it the R per dollar risked and the dollars a session, over the sessions that had one."""
    return {"live_trades": real.get("trades", 0), "live_r": real.get("expectancy_r"),
            "live_r_per_dollar": real.get("r_per_dollar"), "live_pl_a_session": real.get("pl_a_session"),
            "live_sessions": real.get("sessions", 0), "live_pl": real.get("pl")}


def with_money(review: Mapping[str, Any], rolling: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """A review written before the per-setup table had its money columns, with them added from the same rolling
    trades - only on the rows whose trade count still matches the records, so a figure is never set beside a
    count it wasn't made from. Nothing else of the review changes."""
    rows = review.get("strategies") or []
    if not any(row.get("live_trades") and "live_pl_a_session" not in row for row in rows):
        return dict(review)
    live = live_records(rolling)
    return {**review, "strategies": [
        {**_real_columns(live[row["strategy"]]), **row}
        if row.get("live_trades") and (live.get(row["strategy"]) or {}).get("trades") == row["live_trades"] else row
        for row in rows]}


def _drift(row: Dict[str, Any]) -> Dict[str, Any]:
    """The table's row with whether its real trades are falling short of its replay."""
    row["drifting"] = bool(row["live_trades"] >= MIN_LIVE and row["replay_trades"]
                           and row["live_r"] < row["replay_r"] - DRIFT_R)
    return row


# ---------------------------------------------------------------- lessons
def _closed_sentence(day: Mapping[str, Any]) -> str:
    """The lessons' first sentence: the session's closed trades, in R."""
    n = day.get("trades", 0)
    if not n:
        return "No trades closed this session."
    return (f"{n} trade{'s' if n != 1 else ''} closed: {day['total_r']:+.2f}R in all, {day['expectancy_r']:+.2f}R "
            f"a trade, {round(100 * day['win_rate'])}% winners.")


def _left_out_sentence(day: Mapping[str, Any]) -> str:
    """The lessons' sentence on the session's records left out of statistics - "" when there are none."""
    left = day.get("left_out", 0)
    if not left:
        return ""
    return (f"{left} closed trade{'s' if left != 1 else ''} of this session {'are' if left != 1 else 'is'} "
            "marked as left out of statistics: listed below, and counted in none of these figures.")


def lessons(day: Mapping[str, Any], mistakes: Sequence[Mapping[str, Any]], shadows: Mapping[str, Any],
            strategies: Sequence[Mapping[str, Any]], regime: Optional[Mapping[str, Any]], titles: Mapping[str, str],
            breakeven_at_r: float) -> List[str]:
    out: List[str] = [line for line in (_closed_sentence(day), _left_out_sentence(day)) if line]
    kinds: Dict[str, List[Mapping[str, Any]]] = {}
    for m in mistakes:
        kinds.setdefault(m["kind"], []).append(m)
    over = day.get("lost_over_1r", 0)
    if over:
        # every loss past 1R is counted; only the ones past the slippage a stop is allowed were jumped
        beyond, slack = len(kinds.get("loss_beyond_stop", [])), -1.0 - BEYOND_STOP_R
        lost = (f"{over} trade{'s' if over != 1 else ''} lost more than the planned 1R "
                f"({'worst ' if over != 1 else ''}{day['worst_r']:+.2f}R)")
        if beyond:
            out.append(f"{lost}; {beyond} went more than {slack:.1f}R past the stop. A stop that gets jumped is a gap or "
                       "liquidity risk - thinner stocks and news days need smaller size.")
        else:
            out.append(f"{lost}, none more than {slack:.1f}R past the stop - within the slippage and commission a stop "
                       "filled at market can cost.")
    if "gave_back_winner" in kinds:
        out.append(f"{len(kinds['gave_back_winner'])} trade(s) were up 1R or more and still closed at a loss. The stop moves "
                   f"to break-even at +{breakeven_at_r:g}R; if this keeps happening, replay an earlier break-even.")
    if "took_noise" in kinds:
        out.append(f"{len(kinds['took_noise'])} trade(s) were taken through noise flags Autopilot skips. The replay's "
                   "noise report says whether those flags earn their place - trading through them is the exception.")
    if "unconfirmed" in kinds:
        out.append(f"{len(kinds['unconfirmed'])} day trade(s) were taken before the setup had shown up enough times in a row.")
    if "reentered_after_loss" in kinds:
        out.append("Going straight back into a stock that just lost turns one loss into chop - let it cool off for the day.")
    if "unproven_strategy" in kinds:
        out.append(f"{len(kinds['unproven_strategy'])} trade(s) came from a strategy the replay hasn't proven.")
    summary, filled = shadows.get("summary") or {}, shadows.get("filled", 0)
    followed = shadows.get("followed", filled)
    if followed:
        # told against every day setup not taken: past the cap only the highest-scoring are followed, and
        # the ones that would have filled are a part of those - never "the plays not taken" themselves
        eligible, cap = shadows.get("eligible", followed), shadows.get("cap")
        lead = f"{eligible} day setups weren't taken" if eligible != 1 else "1 day setup wasn't taken"
        if cap:
            # the entries sent that scored below the cap are followed too, and said apart from the top
            past = shadows.get("sent_past_cap") or 0
            top = followed - past
            also = f" and the {past} entr{'ies' if past != 1 else 'y'} sent below them" if past else ""
            which = (f"the {cap} highest-scoring{also} were followed" if top == cap
                     else f"{top} of the {cap} highest-scoring{also} could be followed")
        elif followed == eligible:
            which = "all were followed" if eligible != 1 else "it was followed"
        else:
            which = f"{followed} could be followed"
        fills = ("none would have filled" if not summary.get("trades") else
                 f"1 would have filled at the next bar's open, making {summary['total_r']:+.2f}R" if filled == 1 else
                 f"{filled} would have filled at the next bar's open, averaging {summary['expectancy_r']:+.2f}R "
                 f"({summary['total_r']:+.2f}R in all)")
        share = f" - the top {100 * cap / eligible:.0f}% by score, not all of them" if cap else ""
        out.append(f"{lead}; {which} on the session's candles and {fills}{share}.")
    sent = shadows.get("sent_unfilled") or 0
    if sent:
        out.append(f"{sent} entr{'ies were' if sent != 1 else 'y was'} sent and never filled.")
    checks = shadows.get("checks") or {}
    passed, away, verdict = checks.get("passed") or {}, checks.get("turned_away") or {}, checks.get("verdict")
    if verdict in ("helped", "cost", "no clear difference"):
        out.append(f"The plays that passed Autopilot's checks would have averaged {passed['expectancy_r']:+.2f}R over "
                   f"{passed['trades']}, the ones its checks turned away {away['expectancy_r']:+.2f}R over {away['trades']} - "
                   + {"helped": "the checks did their job.",
                      "cost": "the checks turned away the better plays today. One session proves little; keep watching it.",
                      "no clear difference": "no clear difference; one session proves little."}[verdict])
    for flag, row in (shadows.get("by_noise") or {}).items():
        # a flag that made no clear difference today stays in the table without a sentence: it says nothing either way
        if flag == "all_checks" or not row["verdict"].startswith(("helped", "cost")):
            continue
        out.append(f"Plays flagged \"{LABELS.get(flag, flag)}\" would have averaged {row['flagged_avg_r']:+.2f}R against "
                   f"{row['rest_avg_r']:+.2f}R for the rest - the check {'helped' if row['verdict'].startswith('helped') else 'cost'} today.")
    best = (shadows.get("best_missed") or [None])[0]
    if best and best["r"] >= 1.0:
        out.append(f"The best play not taken: {best['symbol']} ({titles.get(best['strategy'], best['strategy'])}) would have "
                   f"made {best['r']:+.2f}R.")
    for row in strategies:
        if row["drifting"]:
            out.append(f"{row['title']} is averaging {row['live_r']:+.2f}R over {row['live_trades']} real trades against "
                       f"{row['replay_r']:+.2f}R in the replay - real results falling short of a backtest is the classic "
                       f"warning sign. Its evidence weight is x{row['evidence_weight']:.2f}.")
    if regime and regime.get("p_turbulent") is not None:
        turbulent = regime.get("regime") == "turbulent"
        out.append(f"The market's regime: {regime.get('regime')} (P(turbulent) {regime['p_turbulent']:.2f}). "
                   + ("Momentum setups tend to struggle in turbulent markets while short-term reversals do better."
                      if turbulent else "Calm markets favour momentum setups."))
    return out


# ---------------------------------------------------------------- the review
MIN_FILLS = 5                     # measured fills before the replay's cost assumption is questioned


#: an entry slower than this was a limit waiting for its price, not the broker taking its time - the
#: review's "how the orders filled" measures the broker (the trade keeps its own seconds either way).
#: Exits aren't cut: the app sends them at market, so a slow one was slow at the broker and is told
BROKER_FILL_S = 60.0


def _median(values: Sequence[float]) -> Optional[float]:
    """The middle value - the mean of the two middle ones for an even count: a single slow fill can't skew it."""
    ordered = sorted(values)
    if not ordered:
        return None
    half = len(ordered) // 2
    return round(ordered[half] if len(ordered) % 2 else (ordered[half - 1] + ordered[half]) / 2, 2)


def _wait(seconds: float) -> str:
    """A fill time in words - "40s", "25 min (1,500s)" - so a slow one reads as slow."""
    if seconds < 120:
        return f"{seconds:.0f}s"
    if seconds < 7200:
        return f"{seconds / 60:.0f} min ({seconds:,.0f}s)"
    return f"{seconds / 3600:.1f} h ({seconds:,.0f}s)"


def _ny_day(stamp: Any) -> Optional[dt.date]:
    """The New York day of a stored (UTC) time."""
    if not stamp:
        return None
    try:
        at = pd.Timestamp(stamp)
    except (TypeError, ValueError):
        return None
    return (at.tz_localize("UTC") if at.tzinfo is None else at).tz_convert(NY).date()


def execution_quality(trades: Sequence[Mapping[str, Any]], assumed_bps: float) -> Dict[str, Any]:
    """Harris's implementation shortfall over the rolling sessions: what the fills cost against the
    price at the decision, entries and exits apart, next to what the replay assumes a side costs.
    A replay that charges less than the account really pays proves setups that lose money. Only the
    fills measured against a live quote count: one decided on delayed data has no slippage on record
    (Repository._shortfall, ExitManager.quotes_live) and is left out of the averages and the counts."""
    def mean(key: str) -> Optional[float]:
        values = [float(t[key]) for t in trades if t.get(key) is not None]
        return round(sum(values) / len(values), 2) if values else None

    def timed(key: str) -> List[float]:
        return [float(t[key]) for t in trades if t.get(key) is not None]

    # the fills that measure the broker: an entry that rested longer was a limit waiting for its price;
    # an exit goes out at market, so every one counts, however slow
    went_in = [s for s in timed("entry_latency_s") if s <= BROKER_FILL_S]
    came_out = timed("exit_latency_s")
    # the window the times cover: from the day of the first fill timed
    days = ([_ny_day(t.get("entry_time")) for t in trades if t.get("entry_latency_s") is not None]
            + [_ny_day(t.get("exit_time")) for t in trades if t.get("exit_latency_s") is not None])
    since = min((d for d in days if d), default=None)
    entries = sum(1 for t in trades if t.get("entry_slippage_bps") is not None)
    exits = sum(1 for t in trades if t.get("exit_slippage_bps") is not None)
    out: Dict[str, Any] = {"entries": entries, "exits": exits, "entry_slippage_bps": mean("entry_slippage_bps"),
                           "exit_slippage_bps": mean("exit_slippage_bps"), "spread_bps": mean("spread_bps"),
                           "assumed_bps": round(float(assumed_bps), 2),
                           # how long the broker took to fill, typically, in seconds - and over which fills
                           "entry_latency_s": _median(went_in), "exit_latency_s": _median(came_out),
                           "entry_fills": len(went_in), "exit_fills": len(came_out),
                           "since": since.isoformat() if since else None,
                           "slowest_entry_s": max(went_in, default=None), "slowest_exit_s": max(came_out, default=None),
                           "slow_exits": sum(1 for s in came_out if s > BROKER_FILL_S),
                           "rested_entries": sum(1 for t in trades if t.get("entry_latency_s") is not None
                                                 and float(t["entry_latency_s"]) > BROKER_FILL_S)}
    if went_in or came_out:
        legs, n_in, n_out, slow = [], len(went_in), len(came_out), out["slow_exits"]
        if went_in:
            legs.append(f"{out['entry_latency_s']:,.1f}s going in ({n_in} entr{'y' if n_in == 1 else 'ies'}, "
                        f"slowest {_wait(out['slowest_entry_s'])})")
        if came_out:
            legs.append(f"{out['exit_latency_s']:,.1f}s coming out ({n_out} exit{'' if n_out == 1 else 's'}, "
                        f"slowest {_wait(out['slowest_exit_s'])})")
        out["latency_note"] = ((f"Since {out['since']}, orders" if out["since"] else "Orders")
                               + " typically filled in " + " and ".join(legs)
                               + (f"; {slow} market exit{'' if slow == 1 else 's'} took longer than {BROKER_FILL_S:.0f}s"
                                  if slow else "")
                               + (f"; {out['rested_entries']} limit entr{'y' if out['rested_entries'] == 1 else 'ies'} "
                                  f"rested longer than {BROKER_FILL_S:.0f}s, waiting for the price" if out["rested_entries"] else "")
                               + ". A stop or target resting at the broker isn't counted - it waits for the price.")
    if entries >= MIN_FILLS and exits >= MIN_FILLS:
        worst = max(out["entry_slippage_bps"] or 0.0, out["exit_slippage_bps"] or 0.0)
        verdict = ("more than the replay charges - raise replay.slippage_bps or its records flatter the setups"
                   if worst > assumed_bps * 1.5 else "within what the replay charges")
        out["note"] = (f"Fills over the last {ROLLING_SESSIONS} sessions: entries paid {out['entry_slippage_bps']:+.1f} bps "
                       f"and exits {out['exit_slippage_bps']:+.1f} bps against the price at the decision "
                       f"({entries} and {exits} measured) - {verdict} ({assumed_bps:g} bps a side).")
    return out


def fees_note(trades: Sequence[Mapping[str, Any]], fees_since: Optional[dt.date]) -> Optional[str]:
    """What the records can't say about fees. IBKR keeps only the current day's executions, so the trades at a
    broker booked before the app recorded commissions can't be given theirs: their P/L and R are before fees, and
    the review says so rather than making numbers up. ``fees_since``: the first day a broker's fee is on record
    (Repository.first_fee_day), None while none is. The simulator's trades pay what it charges, and are left out."""
    before = [t for t in trades if (t.get("broker") or "paper") != "paper"
              and (fees_since is None or (_ny_day(t.get("entry_time")) or fees_since) < fees_since)]
    if not before:
        return None
    n = f"{len(before)} trade{'s' if len(before) != 1 else ''}"
    if fees_since is None:
        return (f"No fees are on record for the {n} at the broker over the last {ROLLING_SESSIONS} sessions: "
                f"their P/L and R are before any commissions.")
    return (f"Fees not recorded before {fees_since.isoformat()}: the P/L and R of the {n} entered before then "
            f"(over the last {ROLLING_SESSIONS} sessions) are before commissions.")


def build_review(day: dt.date, *, trades: Sequence[Mapping[str, Any]], plays: Sequence[Mapping[str, Any]],
                 rolling: Sequence[Mapping[str, Any]], replay_records: Mapping[str, Mapping[str, Any]],
                 evidence: Mapping[str, Mapping[str, Any]], regime: Optional[Mapping[str, Any]],
                 bars: Optional[Mapping[str, pd.DataFrame]], settings: ReplaySettings, gates: Mapping[str, Any],
                 passes: Callable[[Mapping[str, Any]], bool], styles: Mapping[str, str],
                 titles: Mapping[str, str], breakeven_at_r: float, opened: Sequence[Mapping[str, Any]] = (),
                 marks: Optional[Mapping[str, float]] = None, fees_since: Optional[dt.date] = None) -> Dict[str, Any]:
    """``bars``: the session's 5-minute candles for the plays not taken - None when they
    couldn't be had, and those plays aren't followed. ``opened``: the trades opened this session,
    closed or not - a session whose entries are all still open is not a session without trades;
    ``marks``: where the open ones' stocks stood at the review. ``gates``: Autopilot's checks in force that
    session (skip_noise, the floors, min_confirmations) and where they were read (``source``). ``fees_since``:
    the first day a broker's fee is on record - the records from before it are before commissions (fees_note)."""
    skip_noise, min_confirmations = list(gates["skip_noise"]), int(gates["min_confirmations"])
    # the records marked as left out of statistics stay in the lists and are counted in no figure
    in_window = sum(1 for t in rolling if t.get("excluded"))
    rolling = counted(rolling)
    entered = opened_rows(opened, marks or {})
    standing = [row["open_r"] for row in entered if row["still_open"] and row["open_r"] is not None]
    day_stats = {**closed_stats(trade_rows(trades)),
                 "opened": len(entered), "still_open": sum(1 for row in entered if row["still_open"]),
                 "open_r": round(sum(standing), 2),
                 "open_pl": round(sum(row["open_pl"] or 0.0 for row in entered if row["still_open"]), 2)}
    # what an entry was taken on is judged the day it is taken, not only the day it closes
    still_open = [t for t in opened if t.get("status") == "OPEN"]
    mistakes = find_mistakes(list(trades) + still_open, skip_noise=skip_noise, min_confirmations=min_confirmations,
                             styles=styles)
    booked = {t.get("play_id") for t in (*trades, *opened)}          # the plays the session's trades came from
    if bars is None:
        shadows: Dict[str, Any] = {"eligible": len(first_sightings(plays, limit=None, booked=booked)), "followed": 0,
                                   "filled": 0, "summary": {"trades": 0},
                                   "note": "IB Gateway wasn't connected, so the plays not taken couldn't be followed."}
    else:
        shadows = shadow_outcomes(plays, bars, day, settings, passes, booked=booked)
    # an entry that went out and bought nothing is told apart, with candles or without
    shadows["sent_unfilled"] = sent_unfilled(plays, booked)
    strategies = strategy_table(live_records(rolling), replay_records, evidence, titles)
    fills = execution_quality(rolling, settings.slippage_bps + settings.commission_bps)
    notes = lessons(day_stats, mistakes, shadows, strategies, regime, titles, breakeven_at_r)
    refused = [(str(r.get("at")), p["symbol"], r.get("reason")) for p in plays
               if (r := (p.get("evidence") or {}).get("autopilot_refused")) and p.get("id") not in booked]
    if refused:
        _, symbol, reason = max(refused, key=lambda row: row[0])
        many = "1 play" if len(refused) == 1 else f"{len(refused)} plays"
        notes.append(f"{many} passed Autopilot's checks and got no order: refused at the last look before it. "
                     f"The last, {symbol}: {reason}.")
    if fills.get("latency_note"):
        notes.append(fills["latency_note"])
    if entered:
        n, left = day_stats["opened"], day_stats["still_open"]
        where = (f"; {left} still open, standing at {day_stats['open_r']:+.2f}R in all at the review" if standing
                 else f"; {left} still open" if left else "")
        notes.insert(1, f"{n} position{'s' if n != 1 else ''} opened this session{where}.")
    if fills.get("note"):
        notes.append(fills["note"])
    unpaid = fees_note(rolling, fees_since)
    if unpaid:
        notes.append(unpaid)
    fills["fees_since"] = fees_since.isoformat() if fees_since else None
    if gates.get("source") == "at the rebuild" and plays:
        notes.append("No Autopilot entry recorded the checks in force this session, so its plays were judged "
                     "on the settings at the rebuild.")
    return {
        "session": day.isoformat(), "created_at": dt.datetime.now(dt.timezone.utc).isoformat(), "regime": regime,
        "day": day_stats, "trades": trade_rows(trades), "opened": entered, "mistakes": mistakes, "shadows": shadows,
        "strategies": strategies, "plays_offered": len(plays), "setups_offered": setups_offered(plays),
        "execution": fills,
        # how many records were left out of statistics when this was written: of the session's, and of the rolling
        # sessions' behind each setup's real-trade record - so a mark lifted later is seen too (without_left_out)
        "left_out": {"day": day_stats["left_out"], "window": in_window},
        "lessons": notes,
        "settings": {**gates, "skip_noise": skip_noise, "min_confirmations": min_confirmations,
                     "costs_bps": {"slippage": settings.slippage_bps, "commission": settings.commission_bps},
                     "rolling_sessions": ROLLING_SESSIONS},
    }


class Journal:
    """Where the reviews are kept: the database, and a JSON file per session."""

    def __init__(self, directory: Path, repo) -> None:
        self.directory = directory
        self.repo = repo

    def save(self, review: Mapping[str, Any]) -> None:
        day = dt.date.fromisoformat(review["session"])
        try:
            self.repo.save_review(day, dict(review))
        except Exception:  # noqa: BLE001
            log.exception("could not save the review for %s in the database", day)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            tmp = self._path(day).with_suffix(".tmp")
            tmp.write_text(json.dumps(review, default=str), encoding="utf-8")
            tmp.replace(self._path(day))
        except OSError:
            log.warning("could not write the review for %s", day, exc_info=True)

    def get(self, day: dt.date) -> Optional[Dict[str, Any]]:
        try:
            found = self.repo.get_review(day)
        except Exception:  # noqa: BLE001
            found = None
        if found is not None:
            return found
        try:
            return json.loads(self._path(day).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def has(self, day: dt.date) -> bool:
        return self._path(day).exists() or self.get(day) is not None

    def days(self, limit: int = 60) -> List[Dict[str, Any]]:
        try:
            return self.repo.list_reviews(limit)
        except Exception:  # noqa: BLE001
            log.debug("could not list the reviews", exc_info=True)
            return []

    def _path(self, day: dt.date) -> Path:
        return self.directory / f"{day.isoformat()}.json"
