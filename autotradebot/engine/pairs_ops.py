"""Pairs trading from the engine's side: the pairs loop, refreshing the watch list, entering and closing
pairs, Autopilot's pair entries, and the Pairs tab's state.

A mixin of TradingEngine (engine.py): it works on the engine's own attributes and is kept apart
only so each concern reads on its own. Nothing here is instantiated by itself.
"""

from __future__ import annotations

import logging
import json
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Mapping, Optional

from ..research.history import replay_symbols
from ..pairs.desk import decision_window
from ..pairs.finder import FinderSettings
from ..pairs.model import KEY as PAIRS_KEY, PairRules
from ..scanner import schedule
from ..util import clock
from . import capital
from .support import ACCOUNT_UNREAD, attempt

log = logging.getLogger(__name__)


class PairsOps:
    # ------------------------------------------------------------------ #
    #  Pairs trading (pairs/)                                            #
    # ------------------------------------------------------------------ #
    PAIRS_POLL_S = 30.0

    #: the watch list's live prices are read for this long after the Pairs tab asks
    PAIRS_LIVE_S = 120.0

    #: while the stored candles lag the last session, the pairs are looked for again this often
    PAIRS_REFRESH_RETRY_S = 300.0

    def _pairs_loop(self) -> None:
        self._stop.wait(15.0)
        while not self._stop.is_set():
            try:
                self._pairs_pass()
            except Exception:  # noqa: BLE001
                log.exception("pairs pass failed")
            self._stop.wait(self.PAIRS_POLL_S)

    def _pairs_pass(self) -> None:
        cfg = self.settings.config.pairs
        if self.executor is None:
            return
        # with pairs switched off as well: one an earlier run was still entering would never be opened or taken off
        # again, and its risk would count toward the open-risk ceiling for good (open_risk_usd) - and a leg of one that
        # was given up, whose close was refused, would be held for good with no stop
        self.pairs.sync(self.executor)
        if not cfg.enabled:
            # ...and one being closed, or with a leg gone, is finished: with no prices no other pair is judged
            self.pairs.manage(self.executor, {}, self.md.daily_frame, in_window=False)
            return
        self._refresh_pairs()
        now = clock.now_ny()
        window = decision_window(now, cfg)
        watch = (window or time.monotonic() < self._pairs_live_until
                 or clock.minutes_to_close(now) <= float(cfg.window_minutes[0]) + 10)
        prices = self._pair_prices(watch)
        self.pairs.manage(self.executor, prices, self.md.daily_frame, in_window=window, now=now)
        if window and not self.quit_state:
            self._autopilot_pairs(prices)
        view = self.pairs_state(prices=prices)
        signature = json.dumps(view, sort_keys=True, default=str)
        if signature != self._pairs_published:                 # only when something on the Pairs tab changed
            self._pairs_published = signature
            self._publish("pairs.updated", **view)

    def _pair_groups(self) -> Dict[str, str]:
        """The stocks pairs are looked for among - the watchlist's, grouped by IBKR industry -
        plus the ETF pairs in config.yaml."""
        groups: Dict[str, str] = {}
        for symbol in replay_symbols(self.scanner.watchlist)["swing"]:
            info = self.scanner.symbols.get(symbol)
            group = (info.industry or info.sector) if info is not None else ""
            if group:
                groups[symbol] = group
        for pair in self.settings.config.pairs.etf_pairs or []:
            if len(pair) == 2:
                for symbol in pair:
                    groups.setdefault(str(symbol).upper(), "ETF " + "/".join(str(s).upper() for s in pair))
        return groups

    def _refresh_pairs(self) -> None:
        if self.scanner.watchlist is None:
            return
        through = schedule.last_completed_session(clock.now_ny())
        if self.pairs.refreshed_for == through.isoformat() or time.monotonic() < self._pairs_next_refresh:
            return                                     # already fitted on the latest session, or tried a moment ago
        self._pairs_next_refresh = time.monotonic() + self.PAIRS_REFRESH_RETRY_S
        groups = self._pair_groups()
        etfs = [s for s, g in groups.items() if g.startswith("ETF ")]
        if etfs and self.md.attached and self._pair_etfs_on != through:
            try:
                self.md.update_daily(etfs, through)
            except Exception:  # noqa: BLE001
                log.debug("could not bring the ETF pairs' candles up to date", exc_info=True)
            self._pair_etfs_on = through
        frames = {s: f for s in groups if (f := self.md.daily_frame(s)) is not None}
        if frames:
            self.pairs.refresh(frames, groups)

    def _pair_replay_inputs(self) -> Optional[Dict[str, Any]]:
        groups = self._pair_groups()
        if not groups:
            return None
        cfg = self.settings.config
        return {"groups": groups, "finder": FinderSettings.from_config(cfg.pairs),
                "rules": PairRules.from_config(cfg.pairs, cost_bps=cfg.replay.slippage_bps + cfg.replay.commission_bps)}

    def _quotes(self, symbols: List[str]) -> Dict[str, float]:
        """The latest price of each symbol that has one."""
        if not symbols or not self.md.attached:
            return {}

        def one(symbol: str):
            try:
                q = self.md.quote(symbol)
                px = getattr(q, "last", 0.0) or getattr(q, "mid", 0.0)
                return symbol, float(px) if px else None
            except Exception:  # noqa: BLE001
                return symbol, None

        with ThreadPoolExecutor(max_workers=min(8, len(symbols))) as pool:
            return {s: px for s, px in pool.map(one, symbols) if px}

    def _pair_prices(self, watch: bool) -> Dict[str, float]:
        """Live prices for the legs of the pair trades on, and for the watched pairs when asked -
        in the regular session only; outside it the desk works from the closes."""
        if clock.current_session() is not clock.Session.REGULAR:
            return {}
        symbols = {t["symbol"] for t in self._open_trades() if t.get("pair_id")}
        if watch:
            symbols |= {s for m in self.pairs.models for s in (m.first, m.second)}
        return self._quotes(sorted(symbols))

    def pairs_state(self, prices: Optional[Mapping[str, float]] = None, live: bool = False) -> Dict[str, Any]:
        cfg = self.settings.config.pairs
        if live:
            self._pairs_live_until = time.monotonic() + self.PAIRS_LIVE_S
            if prices is None:
                prices = self._pair_prices(watch=True)
        prices = prices or {}
        now = clock.now_ny()
        ap = self.autopilot
        return {
            "enabled": bool(cfg.enabled), "refreshed_for": self.pairs.refreshed_for,
            "window": {"open": decision_window(now, cfg), "minutes": list(cfg.window_minutes),
                       "regular": clock.current_session(now) is clock.Session.REGULAR},
            "watch": self.pairs.watch(self.md.daily_frame, prices),
            "trades": self.pairs.trade_rows(prices, self.md.daily_frame),
            "recent": self.pairs.trade_rows({}, self.md.daily_frame, statuses=["CLOSED", "FAILED"], limit=20),
            "record": self.strategy_record(PAIRS_KEY),
            "autopilot": {"on": bool(ap.enabled and "PAIRS" in ap.trade_types), "proof": ap.proof_missing(PAIRS_KEY) if ap.proof_required else None},
            "limits": {"max_open_pairs": cfg.max_open_pairs, "max_new_per_day": cfg.max_new_per_day,
                       "emergency_loss_r": cfg.emergency_loss_r},
        }

    def enter_pair(self, pair_id: str, operator: str = "operator") -> Dict[str, Any]:
        """Put a watched pair on: both legs at the market, sized off the distance to its stop. The risk follows the
        same rules as any new position's (size_play): the strategy's half-Kelly or practice size, times the position
        size factor, inside what the open-risk ceiling leaves - and each leg stays within the per-position cap, a
        smaller one until the replay has proven the pair rules."""
        cfg = self.settings.config
        with self._switch_lock:
            locked = self._locked()
            if locked:
                return {"ok": False, "reason": locked}
            if not cfg.pairs.enabled:
                return {"ok": False, "reason": "Pairs trading is off (pairs.enabled in config.yaml)."}
            if self.executor is None:
                return {"ok": False, "reason": "No broker to send the orders to."}
            if self.size_factor <= 0:
                return {"ok": False, "reason": "The position size factor is 0, so new positions - a pair too - are "
                                               "sized at nothing. Move the Position Size slider above 0 to enter."}
            self._refresh_account()
            acc = self._account
            if acc is None:
                return {"ok": False, "reason": "no account data"}
            if not self.account_is_current():
                return {"ok": False, "reason": ACCOUNT_UNREAD}
            if self.mode == "live":
                if not self._armed:
                    return {"ok": False, "reason": f"engine not armed - live equity below "
                                                   f"${cfg.account.min_start_equity:,.0f} floor"}
                if cfg.account.cash_account:
                    return {"ok": False, "reason": "A pair shorts one of its stocks, which needs a margin account."}
                if acc.equity < cfg.account.pdt_equity_threshold:
                    return {"ok": False, "reason": (
                        f"Live pairs need ${cfg.account.pdt_equity_threshold:,.0f} in a margin account: both legs can "
                        "close the same day, and under that the pattern-day-trader rule would block them.")}
            if not acc.usd_per_base:
                return {"ok": False, "reason": f"no {acc.base_currency}->USD exchange rate yet, so the pair can't be sized"}
            model = self.pairs.model(pair_id)
            if model is None:
                return {"ok": False, "reason": f"{pair_id} isn't on the pairs watch list."}
            sizing = self.sizing_account(capital.SWING if self._both_kinds() else None) or acc
            holding = ({t["symbol"] for t in self._open_trades() if not t.get("other_account")}
                       | {w["symbol"] for w in self.working_entries()}
                       | {p.symbol for p in acc.positions if abs(p.quantity) > 1e-9})
            cap = float(cfg.risk.max_risk_per_trade_pct)
            kelly = self.strategy_risk_pct(PAIRS_KEY)
            pct = (min(cap, kelly) if kelly is not None else cap) * float(self.size_factor)
            open_risk = self.open_risk_usd()
            if open_risk is None:
                return {"ok": False, "reason": "The open trades couldn't be read, so the risk already open is unknown "
                                               "- a pair isn't sized until they can be."}
            risk_room = sizing.equity * float(cfg.risk.max_open_risk_pct) / 100.0 - open_risk
            if risk_room <= 0:
                return {"ok": False, "reason": self._open_risk_full_reason(open_risk, sizing.equity, cfg.risk)}
            practice = self.practice_position(PAIRS_KEY)
            position_pct = float(cfg.risk.max_position_pct_of_equity) * (1.0 if practice is None else practice)
            buying_power = float(sizing.equity if sizing.buying_power is None else sizing.buying_power)
            if buying_power <= 0:
                # a cap of nothing reads as "no cap" to the pair sizing - so say no here
                return {"ok": False, "reason": "The account has no buying power left - there is no room for this pair."}
            room = (getattr(sizing, "raw", None) or {}).get("capital_room")
            if room is not None and float(room) <= 0:
                return {"ok": False, "reason": "No room left for this pair in the trading capital - swing "
                                               "trades (a pair is one) already hold their share of it."}
            if room is not None:
                buying_power = min(buying_power, max(0.0, float(room)))
            out = attempt(self.pairs.enter,
                pair_id, executor=self.executor, account=acc, prices=self._quotes([model.first, model.second]),
                closes=self.md.daily_frame, risk_dollars=min(sizing.equity * pct / 100.0, risk_room),
                max_leg_value=sizing.equity * position_pct / 100.0,
                buying_power=buying_power, holding=holding, venue=self._venue, by=operator)
        self._refresh_account()
        self._publish("pairs.updated", **self.pairs_state(prices=self._pair_prices(watch=True)))
        return out

    def close_pair(self, pair_trade_id: str, reason: str = "manual") -> Dict[str, Any]:
        """Exit both legs of a pair at the market - allowed while quitting too."""
        if self.executor is None:
            return {"ok": False, "reason": "No broker to send the orders to."}
        out = self.pairs.close(pair_trade_id, self.executor, reason=reason)
        self._refresh_account()
        self._publish("account.snapshot", state=self.snapshot())
        return out

    def pair_chart(self, pair_id: str) -> Dict[str, Any]:
        model = self.pairs.model(pair_id)
        prices = self._pair_prices(watch=False)
        if model is not None and clock.current_session() is clock.Session.REGULAR:
            prices = {**prices, **self._quotes([model.first, model.second])}
        return self.pairs.chart(pair_id, self.md.daily_frame, prices)

    def _autopilot_pairs(self, prices: Mapping[str, float]) -> None:
        """Autopilot's pairs: only with PAIRS among its trade types, only once the replay has proven
        the pair rules (at practice size until then, when it takes unproven setups), a few a day, inside its exposure cap - and never while one of its loss stops holds."""
        ap, cfg = self.autopilot, self.settings.config.pairs
        status = ap.status()
        if not (status["enabled"] and status["effective"] and "PAIRS" in ap.trade_types):
            return
        if ap.entries_stopped() or self.size_factor <= 0:
            return                                          # a loss stop holds, or new positions are sized at nothing
        if ap.proof_required and ap.proof_missing(PAIRS_KEY):
            return
        if self.repo.pair_trades_opened_on(clock.session_date()) >= int(cfg.max_new_per_day):
            return
        # a pair is a swing trade while the day / swing split is on; with one of the two filter boxes off
        # the split is off, and a pair isn't held to a share it can't have
        acc = self.sizing_account(capital.SWING if self._both_kinds() else None)
        if acc is None or (acc.equity and self.gross_exposure() > ap.exposure_ceiling(acc.equity)):
            return
        room = (getattr(acc, "raw", None) or {}).get("capital_room")
        if room is not None and float(room) <= 0:
            return                                          # swing trades already hold their share of the capital
        rows = [r for r in self.pairs.watch(self.md.daily_frame, prices) if r["signal"] and r["live"]]
        for row in sorted(rows, key=lambda r: abs(r["z"] or 0.0) - r["entry_z"], reverse=True):
            if ap.dry_run:
                noted = (clock.session_date().isoformat(), row["id"])
                self._pairs_dry_noted = {n for n in self._pairs_dry_noted if n[0] == noted[0]}
                if noted not in self._pairs_dry_noted:
                    self._pairs_dry_noted.add(noted)
                    log.info("autopilot DRY-RUN would enter pair %s (%s)", row["id"], row["side"])
                return
            out = self.enter_pair(row["id"], operator="autopilot")
            if out.get("ok"):
                log.warning("autopilot ENTERED pair %s: %s", row["id"], out.get("note"))
                return
