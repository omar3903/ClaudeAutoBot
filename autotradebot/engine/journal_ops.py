"""The daily journal and the session's movers report: the review after the close, the warning about
reports due, the movers' stories and charts, and the Reports page's state.

A mixin of TradingEngine (engine.py): it works on the engine's own attributes and is kept apart
only so each concern reads on its own. Nothing here is instantiated by itself.
"""

from __future__ import annotations

import logging
import datetime as dt
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..research.replay import ReplaySettings
from ..research.journal import (ROLLING_SESSIONS, build_review, closed_stats, counted, first_sightings, review_day,
                                trade_rows, with_money, without_left_out)
from ..research.results import session_of, session_open
from ..research.movers import build_movers, read_session, rolling_capture, session_bounds
from ..signals.calendar import describe as describe_report, next_report, sessions_until
from .chart import candles
from .market_regime import BENCHMARK
from ..scanner.watchlist import DayWatchlist
from ..strategies.registry import REGISTRY
from ..util import clock
from .support import movers_built

log = logging.getLogger(__name__)


def _pairs_sentence(rows: Sequence[Mapping[str, Any]]) -> str:
    """The report's sentence on the pair trades closed that session, with the R of the ones that count: a pair
    left out of statistics is said, and is in no total."""
    kept = counted(rows)
    said = f"{len(rows)} pair trade{'s' if len(rows) != 1 else ''} closed"
    total = f"{sum(float(r.get('r_multiple') or 0.0) for r in kept):+.2f}R"
    if len(kept) == len(rows):
        return f"{said}: {total} in all."
    return f"{said}, left out of statistics." if not kept else (
        f"{said}, {len(rows) - len(kept)} of them left out of statistics: {total} in all for the rest.")


def _pairs_as_marked(review: Dict[str, Any], marked: set) -> Dict[str, Any]:
    """A stored review with its pair trades' marks as they stand now (``marked``: the pairs left out of
    statistics), and the sentence on them written again when one has changed since."""
    was = review.get("pairs") or []
    rows = [{**r, "excluded": r.get("id") in marked} for r in was]
    if all(r["excluded"] == bool(w.get("excluded")) for r, w in zip(rows, was)):
        return review
    said = _pairs_sentence(was)
    return {**review, "pairs": rows,
            "lessons": [_pairs_sentence(rows) if line == said else line for line in review.get("lessons") or []]}


def _unfollowed(review: Optional[Mapping[str, Any]]) -> bool:
    """Whether a review says its plays not taken couldn't be followed: it was written while IB Gateway was away."""
    shadows = (review or {}).get("shadows") or {}
    return bool(shadows.get("note") and shadows.get("eligible"))


class JournalOps:
    # ------------------------------------------------------------------ #
    #  The journal                                                       #
    # ------------------------------------------------------------------ #
    JOURNAL_POLL_S = 60.0

    #: how long after starting the review waits for IB Gateway, to follow the plays not taken
    JOURNAL_GATEWAY_WAIT_S = 600.0

    #: how soon a session's movers, or the plays not taken, are tried again when IB Gateway was away
    MOVERS_RETRY_S = 900.0

    #: a mover's chart: daily candles before the session, and after it once they exist
    MOVER_CHART_BEFORE, MOVER_CHART_AFTER = 60, 10

    def _journal_loop(self) -> None:
        self._stop.wait(20.0)
        while not self._stop.is_set():
            try:
                self._warn_earnings_ahead()
            except Exception:  # noqa: BLE001
                log.exception("the earnings check on open positions failed")
            try:
                self._review_if_due()
            except Exception:  # noqa: BLE001
                log.exception("the daily review failed")
            self._stop.wait(self.JOURNAL_POLL_S)

    def _review_if_due(self) -> None:
        cfg = self.settings.config.journal
        if not cfg.enabled:
            return
        day = review_day(clock.now_ny(), cfg.review_at)
        if self._journal_checked == day or time.monotonic() < self._movers_retry_at:
            return
        review = self.journal.get(day)
        wants_movers = cfg.movers > 0 and not movers_built(review)
        unfollowed = _unfollowed(review)
        if review is not None and not wants_movers and not unfollowed:
            self._journal_checked = day
            return
        only_unfollowed = review is not None and not wants_movers
        if not self.md.attached and (only_unfollowed
                                     or time.monotonic() - self._started_at < self.JOURNAL_GATEWAY_WAIT_S):
            return
        # both read the candles first. A review written while IB Gateway was away is built again once it is there:
        # the plays not taken are followed then, and learned from
        whole = review is None or (unfollowed and self.md.attached)
        out = self.review_session(day) if whole else self.add_movers(day)
        kept = out.get("review")
        if (wants_movers and not movers_built(kept)) or _unfollowed(kept if kept is not None else review):
            self._movers_retry_at = time.monotonic() + self.MOVERS_RETRY_S
        else:
            self._journal_checked = day

    def _warn_earnings_ahead(self) -> None:
        """Say once when a swing position is held into an earnings report due by the next session:
        the report can gap the price straight through its stop (signals/calendar.py)."""
        if not self.settings.config.signals.enabled:
            return
        now = clock.now_ny()
        for t in self._open_trades():
            if t.get("timeframe") != "SWING" or t.get("pair_id"):
                continue
            upcoming = next_report(self.signal_book.earnings_for(t["symbol"]), now)
            if upcoming is None or sessions_until(upcoming, now) > 1 or (t["id"], upcoming["date"]) in self._earnings_warned:
                continue
            self._earnings_warned.add((t["id"], upcoming["date"]))
            note = (f"{t['symbol']} reports earnings {describe_report(upcoming)} and a swing position is open - "
                    "a report can gap the price straight through its stop.")
            log.warning(note)
            self._publish("position.earnings_ahead", symbol=t["symbol"], trade_id=t["id"], report=dict(upcoming), note=note)

    def review_session(self, day: Optional[dt.date] = None) -> Dict[str, Any]:
        """Build one session's review (again, if it exists) and keep it. Its movers are rebuilt from every
        stock's candles for the session, downloaded first when they aren't on disk (after a restart) and
        the market is closed; when they can't be read the ones built before are kept, marked stale."""
        with self._review_lock:
            return self._review_session(day)

    def _review_session(self, day: Optional[dt.date]) -> Dict[str, Any]:
        cfg = self.settings.config
        day = day or review_day(clock.now_ny(), cfg.journal.review_at)
        trades = [t for t in self.repo.closed_trades_between(day, day) if not t.get("pair_id")]
        opened = [t for t in self.repo.trades_opened_between(day, day) if not t.get("pair_id")]
        plays = self.repo.plays_on(day)
        pair_trades = self.repo.pair_trades_closed_between(day, day)
        ready = self._load_market_daily(day)
        if not trades and not opened and not plays and not pair_trades and not ready:
            return {"ok": False, "reason": f"Nothing was offered or traded on {day.isoformat()}."}
        first = min(clock.last_n_sessions(day, ROLLING_SESSIONS))
        earlier = self.journal.get(day) or {}
        gates = self._session_gates(opened, earlier.get("settings"))
        review = build_review(
            day, trades=trades, plays=plays, rolling=self.repo.closed_trades_between(first, day),
            replay_records=self.replay.records(*self._record_terms()), evidence=self.evidence_state(),
            regime=self.regime.reading(),
            bars=self._session_bars(day, plays, booked=[t.get("play_id") for t in (*trades, *opened)]),
            settings=ReplaySettings.from_exit_rules(cfg.exit_manager, cfg.replay, cfg.risk.min_reward_risk),
            gates=gates, passes=lambda row: self._passes_checks(row, gates),
            styles={k: c.style for k, c in REGISTRY.items()}, titles={k: c.title for k, c in REGISTRY.items()},
            breakeven_at_r=float(cfg.exit_manager.breakeven_at_r), opened=opened, marks=self._review_marks(day, opened),
            fees_since=self.repo.first_fee_day())
        if pair_trades:
            review["pairs"] = [{k: r.get(k) for k in ("id", "pair", "side", "opened_at", "closed_at", "entry_z",
                                                   "exit_z_at", "exit_reason", "realized_pl", "r_multiple", "by",
                                                   "excluded")}
                              for r in pair_trades]
            review["lessons"].append(_pairs_sentence(pair_trades))
        if cfg.journal.movers > 0:
            built = earlier.get("movers")
            review["movers"] = self._movers(day, review, plays) or (self._stale_movers(day, built)
                                                                    if movers_built({"movers": built})
                                                                    else self._movers_pending())
            if not trades and not opened and not plays and not pair_trades and not movers_built(review):
                return {"ok": False, "reason": f"Nothing was offered or traded on {day.isoformat()}."}
            if not movers_built(review):
                self._journal_checked, self._movers_retry_at = None, 0.0     # the journal loop adds them
        self.journal.save(review)
        shadows = review["shadows"]
        try:
            # the day's rows are replaced by the ones this build followed - unless IB Gateway was away and it
            # followed none (the note says so), when the rows an earlier build kept are the better record
            kept = 0 if shadows.get("note") else self.repo.save_shadow_trades(day, shadows.get("plays") or [])
            if kept:
                log.info("%d plays not taken on %s followed and kept for learning", kept, day.isoformat())
                self.train_model_soon()                  # the day's rows are in: the model learns from them tonight
        except Exception:  # noqa: BLE001
            log.warning("the shadow trades couldn't be kept", exc_info=True)
        self._live_stats_at = float("-inf")
        self._publish("journal.updated", session=review["session"], mistakes=len(review["mistakes"]),
                    lessons=len(review["lessons"]))
        return {"ok": True, "review": review,
                "note": (f"Reviewed {review['session']}: {review['day'].get('opened', 0)} positions opened, "
                         f"{review['day'].get('trades', 0)} closed trades, "
                         f"{len(review['mistakes'])} things to learn from, {shadows.get('followed', 0)} of "
                         f"{shadows.get('eligible', 0)} day setups not taken followed on the candles "
                         f"({shadows.get('filled', 0)} would have filled).")}

    def _review_marks(self, day: dt.date, opened) -> Dict[str, float]:
        """Where each still-open position's stock stood at the review: the session's close once its
        daily candle is on disk, otherwise - for the session just ended - the latest price."""
        marks: Dict[str, float] = {}
        current = day == clock.session_date()
        for symbol in {t["symbol"] for t in opened if t.get("status") == "OPEN"}:
            try:
                frame = self.md.daily_frame(symbol)
                if frame is not None and len(frame) and (frame.index.date == day).any():
                    marks[symbol] = float(frame["close"][frame.index.date == day].iloc[-1])
                elif current and self.md.attached:
                    q = self.md.quote(symbol)
                    price = float(q.last or q.mid or 0.0)
                    if price > 0:
                        marks[symbol] = price
            except Exception:  # noqa: BLE001 - a missing price leaves that row without a mark
                log.debug("no mark for %s at the review", symbol, exc_info=True)
        return marks

    def add_movers(self, day: dt.date) -> Dict[str, Any]:
        """Add the movers to a session's review written without them."""
        with self._review_lock:
            review = self.journal.get(day)
            if review is None:
                return self._review_session(day)
            self._load_market_daily(day)
            movers = self._movers(day, review, self.repo.plays_on(day))
            if movers is None:
                return {"ok": False, "reason": "The session's movers can't be built yet."}
            review["movers"] = movers
            self.journal.save(review)
            self._publish("journal.updated", session=review["session"], mistakes=len(review["mistakes"]),
                        lessons=len(review["lessons"]))
            return {"ok": True, "review": review}

    def _movers_ready(self, day: dt.date) -> bool:
        have = self.scanner.market_daily
        return self.settings.config.journal.movers > 0 and have is not None and have[0] >= day

    def _load_market_daily(self, day: dt.date) -> bool:
        """Whether every tradable stock's daily candles reach ``day``, downloading them when they don't
        (the app restarted since the evening's download, say). Only while the market is closed: the
        listing and contract lookups for the whole market share IB Gateway with the orders."""
        if self._movers_ready(day):
            return True
        if self.settings.config.journal.movers <= 0 or not self.md.connected or clock.is_market_open():
            return False
        try:
            self.scanner.update_market_daily(day)
        except Exception:  # noqa: BLE001
            log.warning("could not download the session's daily candles for the movers", exc_info=True)
        return self._movers_ready(day)

    def _stale_movers(self, day: dt.date, built: Mapping[str, Any]) -> Dict[str, Any]:
        """The movers an earlier build kept, saying when they were built and why this rebuild couldn't
        refresh them - rather than passing them off as rebuilt. While the market is open the button
        rebuilds the session before; from ``review_at`` it moves on to the new one, hence the window."""
        try:
            at = dt.datetime.fromisoformat(str(built["built_at"])).astimezone(clock.NY).strftime("Built %a %H:%M ET, ")
        except (KeyError, ValueError):
            at = "Built "
        why = ("the movers couldn't be built (see the log). Rebuild to try again." if self._movers_ready(day) else
               "the session's candles aren't downloaded while the market is open (the download shares IB Gateway "
               f"with the orders). Rebuild between the close and {self.settings.config.journal.review_at} ET to "
               "refresh." if clock.is_market_open() else
               "IB Gateway wasn't connected, so the session's candles couldn't be read. Rebuild with it connected "
               "to refresh." if not self.md.attached else
               "the session's candles couldn't be read (see the log). Rebuild to try again.")
        return {**built, "stale": True, "stale_note": f"{at}before this rebuild - {why}"}

    def _movers_pending(self) -> Dict[str, Any]:
        return {"ok": False, "note": "The market's biggest movers are added once every stock's candles for the session "
                                     "are in - a few minutes after the close with IB Gateway connected."
                                     if self.md.attached else
                                     "IB Gateway isn't connected - the market's biggest movers are added once it is."}

    def _movers(self, day: dt.date, review: Mapping[str, Any], plays: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """The session's biggest movers across the market (research/movers.py) - None until every stock's
        candles for the session are on disk."""
        if not self._movers_ready(day):
            return None
        cfg = self.settings.config
        _, tradable = self.scanner.market_daily
        try:
            universe = read_session(((s, self.md.daily_frame(s)) for s in tradable + [BENCHMARK]), day,
                                    sector_of=self.scanner.symbols.sector, prefilter=cfg.scanner.prefilter,
                                    sectors_allowed=self.filters.sectors, benchmark=BENCHMARK)
            ranked = sorted(universe.moves, key=lambda m: -abs(m.change_pct))
            symbols = [m.symbol for m in ranked if m.change_pct > 0][:cfg.journal.movers] + \
                      [m.symbol for m in ranked if m.change_pct < 0][:cfg.journal.movers]
            news, note = self._mover_news(day, symbols)
            if symbols and self.md.attached:                    # the session's 5-minute candles, for the charts
                try:
                    self.replay.history.load(self.md.source, symbols, 1, self.scanner.con_ids(symbols),
                                             today=clock.next_trading_day(day))
                except Exception:  # noqa: BLE001
                    log.debug("could not download the movers' 5-minute candles", exc_info=True)
            return build_movers(universe, per_side=cfg.journal.movers, sector_of=self.scanner.symbols.sector, news=news,
                                trades=self.repo.trades_on(day), plays=plays,
                                shadows=(review.get("shadows") or {}).get("plays") or [],
                                saved_watchlist=DayWatchlist.saved(self.scanner.watchlist_dir, day),
                                hot_size=self.scan_settings.hot_list_size, queue_size=self.scan_settings.sector_queue_size,
                                prefilter=cfg.scanner.prefilter, news_note=note)
        except Exception:  # noqa: BLE001
            log.exception("could not build the movers for %s", day)
            return None

    def _mover_news(self, day: dt.date, symbols: List[str]):
        if not self.settings.config.signals.enabled:
            return None, "News isn't read while the signals are off (signals.enabled in config.yaml)."
        start, _, end = session_bounds(day)
        try:
            news = self.signals.stories_between(symbols, start, end)
        except Exception:  # noqa: BLE001
            log.warning("could not read the movers' news", exc_info=True)
            return None, "The news couldn't be read."
        return news, "" if self.md.attached else "IB Gateway wasn't connected, so IBKR's news feeds weren't read."

    def mover_chart(self, day: dt.date, symbol: str) -> Dict[str, Any]:
        """A mover's daily candles around the session and the session's 5-minute candles, with what the bot
        did and the news - drawn by the Reports page."""
        movers = (self.journal.get(day) or {}).get("movers") or {}
        row = next((r for r in movers.get("gainers", []) + movers.get("losers", []) if r["symbol"] == symbol), None)
        if row is None:
            return {"ok": False, "reason": f"{symbol} isn't among that session's movers."}
        daily = self.md.daily_frame(symbol)
        if daily is not None and len(daily):
            at = int((daily.index.date <= day).sum())
            daily = daily.iloc[max(0, at - self.MOVER_CHART_BEFORE):at + self.MOVER_CHART_AFTER]
        frame = self.replay.history.stored(symbol)
        if (frame is None or not (frame.index.date == day).any()) and self.md.attached:
            try:
                frame = self.replay.history.load(self.md.source, [symbol], 1, self.scanner.con_ids([symbol]),
                                                 today=clock.next_trading_day(day)).get(symbol)
            except Exception:  # noqa: BLE001
                log.debug("chart candles for %s on %s failed", symbol, day, exc_info=True)
        session = frame[frame.index.date == day] if frame is not None else None
        return {"ok": True, "symbol": symbol, "session": day.isoformat(), "row": row,
                "daily": candles(daily, self.MOVER_CHART_BEFORE + self.MOVER_CHART_AFTER),
                "intraday": candles(session, 200)}

    def _session_bars(self, day: dt.date, plays: List[Dict[str, Any]],
                      booked: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        """The session's 5-minute candles for the plays not taken that the review follows - the entries sent
        and never filled among them, whatever their score (kept with the replay's candles). ``booked``: the
        play ids the session's trades were opened from, so the setups taken are the review's own."""
        symbols = list(dict.fromkeys(p["symbol"] for p in first_sightings(plays, booked=booked)))
        if not symbols:
            return {}
        if not self.md.attached:
            return None
        try:
            return self.replay.history.load(self.md.source, symbols, 1, self.scanner.con_ids(symbols),
                                            today=clock.next_trading_day(day))
        except Exception:  # noqa: BLE001
            log.warning("could not download the session's candles for the review", exc_info=True)
            return None

    GATES = ("skip_noise", "min_confidence", "min_swing_confidence", "min_reward_risk", "min_confirmations")

    def _session_gates(self, opened: Sequence[Mapping[str, Any]],
                       earlier: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """The checks Autopilot applied that session, so a rebuild never judges it by flags or floors
        learned afterwards (the evening replay adds skipped flags): the latest Autopilot entry's record
        of them, else the ones an earlier build of the review kept, else today's settings, labelled."""
        entries = [e for t in opened
                   if (e := ((t.get("play") or {}).get("evidence") or {}).get("at_entry") or {}).get("by") == "autopilot"
                   and isinstance(e.get("settings"), Mapping) and "skipped_noise" in e]
        if entries:
            e = max(entries, key=lambda x: str(x.get("at") or ""))
            gates = {"skip_noise": list(e["skipped_noise"]),
                     **{k: e["settings"][k] for k in self.GATES[1:] if k in e["settings"]},
                     "source": "at the last entry"}
            if e["settings"].get("replay_losers") is not None:   # recorded by the builds that turn replay losers away
                gates["replay_losers"] = list(e["settings"]["replay_losers"])
            if all(k in gates for k in self.GATES):
                return gates
        if earlier and all(k in earlier for k in self.GATES):
            return {k: earlier[k] for k in (*self.GATES, "replay_losers", "source") if k in earlier}
        ap = self.autopilot
        return {"skip_noise": ap.skipped_noise(), **{k: getattr(ap, k) for k in self.GATES[1:]},
                "source": "at the rebuild"}

    def _passes_checks(self, row: Mapping[str, Any], gates: Optional[Mapping[str, Any]] = None) -> bool:
        """Whether a recorded play clears Autopilot's checks on the play itself: its confidence floor for
        the timeframe, its reward:risk floor, the skipped flags, the replay losers it turned away (when the
        session recorded them) and, for day trades, the confirmations. ``gates``: the checks in force that
        session (see _session_gates); today's settings without them.
        Not the day / swing boxes or the account's caps - those say what Autopilot may take, not what
        the play was worth, and the review compares the plays its checks would pass against the rest
        whether or not the box for their kind is ticked."""
        ap = self.autopilot
        g = gates or {"skip_noise": ap.skipped_noise(), **{k: getattr(ap, k) for k in self.GATES[1:]}}
        timeframe = str(row.get("timeframe") or "")
        floor = g["min_confidence"] if timeframe == "INTRADAY" else g["min_swing_confidence"]
        return (float(row.get("confidence") or 0) >= float(floor)
                and float(row.get("reward_risk") or 0) >= float(g["min_reward_risk"])
                and not set(g["skip_noise"]).intersection(row.get("noise") or [])
                and str(row.get("strategy") or "") not in (g.get("replay_losers") or ())
                and (timeframe != "INTRADAY" or int(row.get("confirmations") or 1) >= int(g["min_confirmations"])))

    def journal_state(self, limit: int = 60) -> Dict[str, Any]:
        cfg = self.settings.config.journal
        return {"enabled": cfg.enabled, "review_at": cfg.review_at, "days": self._days_as_marked(self.journal.days(limit))}

    def _left_out(self) -> List[Dict[str, Any]]:
        """The closed records the owner marked as left out of statistics - none, when they can't be read."""
        try:
            return self.repo.excluded_trades()
        except Exception:  # noqa: BLE001
            log.debug("could not read the records left out of statistics", exc_info=True)
            return []

    def _days_as_marked(self, days: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """The Reports list with the records marked as left out of statistics taken out of each session's
        closed trades, R and P/L. A review keeps the figures it was written with; a mark set afterwards is
        applied here, from the trade records, to the sessions it touches, and a session whose review was written
        without a marked record is counted again too - its mark may be lifted since. The rest stay as written."""
        marked = {str(session_of(t)) for t in self._left_out() if not t.get("pair_id")}
        out = []
        for row in days:
            if row["session"] in marked or row.get("wrote_left_out"):
                try:
                    day = dt.date.fromisoformat(row["session"])
                    stats = closed_stats(trade_rows([t for t in self.repo.closed_trades_between(day, day)
                                                     if not t.get("pair_id")]))
                    row = {**row, "trades": stats["trades"], "total_r": stats.get("total_r", 0.0),
                           "realized_pl": stats["realized_pl"], "left_out": stats["left_out"]}
                except Exception:  # noqa: BLE001 - the row stays as it was written
                    log.debug("could not recount %s for the Reports list", row["session"], exc_info=True)
            out.append(row)
        return out

    def _as_marked(self, day: dt.date, review: Dict[str, Any]) -> Dict[str, Any]:
        """A stored review with the marks as they stand now (research/journal.py without_left_out)."""
        marked = self._left_out()
        review = _pairs_as_marked(review, {t["pair_id"] for t in marked if t.get("pair_id")})
        touched = marked or any((review.get("left_out") or {}).get(k) for k in ("day", "window"))
        # a review from before the per-setup table had its money columns gets them from the same trades
        bare = any(row.get("live_trades") and "live_pl_a_session" not in row for row in review.get("strategies") or [])
        if not touched and not bare:
            return review                                  # nothing is marked, and nothing was when it was written
        try:
            first = min(clock.last_n_sessions(day, ROLLING_SESSIONS))
            rolling = self.repo.closed_trades_between(first, day)
            if touched:
                review = without_left_out(review, {t["id"] for t in marked}, rolling)
            return with_money(review, rolling)
        except Exception:  # noqa: BLE001 - the review as written is better than none
            log.debug("could not recount the review of %s", day, exc_info=True)
            return review

    def _session_yardstick(self, day: dt.date, review: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """The two market yardsticks for one session's report (ResearchOps.yardstick), on what the account its
        trades were made at was worth when the session opened - the account orders go to now, for a session
        without trades. Worked out as the report is read, so the reports written before it have it too."""
        venues = [t.get("venue") or "paper" for t in (*(review.get("trades") or []), *(review.get("opened") or []))]
        venue = max(sorted(set(venues)), key=venues.count) if venues else self._venue
        try:
            capital = self.repo.equity_at(venue, session_open(day))
        except Exception:  # noqa: BLE001 - the percentages still stand without the account's value
            capital = None
        return self.yardstick(day, day, capital)

    def journal_review(self, day: dt.date) -> Optional[Dict[str, Any]]:
        review = self.journal.get(day)
        if review is not None:
            review = self._as_marked(day, review)
            review["yardstick"] = self._session_yardstick(day, review)
        if movers_built(review):
            sessions = [d["session"] for d in self.journal.days(3 * ROLLING_SESSIONS) if d["session"] <= day.isoformat()]
            review["capture"] = rolling_capture(r for s in sessions if (r := self.journal.get(dt.date.fromisoformat(s))))
        return review
