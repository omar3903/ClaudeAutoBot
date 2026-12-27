"""Hands-off entry.

The exit side of the bot is *already* fully automatic - :class:`ExitManager`
manages every open trade with no input. ``AutoPilot`` is the piece that also
takes the **entry** without a human click: after each scan it walks the fresh
plays, applies a deliberately strict gate, and for the survivors calls the
exact same ``engine.approve_play`` path the dashboard's "Yes" button uses.

Design intent (Aziz Rule 5 / Rule 10, Douglas "act on your edge without
hesitation, but predefine the risk"):

* **Paper-first.**  Auto-routing a *real* order needs ``autopilot.allow_live:
  true`` in ``config.yaml`` - a stray UI toggle can never spend real money.
* **Narrow by design.**  Only trade types you opted into, only above a
  confidence floor, only >= 2:1 reward:risk, hard caps on concurrent
  positions, per-day count and aggregate open risk.
* **Every decision is an event.**  ``autopilot.entered`` / ``autopilot.skipped``
  / ``autopilot.blocked`` on the bus so the UI and the log can show exactly
  what it did and why.

It holds no broker or DB handles of its own; it drives the engine.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .. import secrets_store
from ..core.eventbus import BUS
from ..persistence.repository import SESSION_WAIT, UNCONFIRMED, WAITING_GATES
from ..scanner.noise import LABELS as NOISE_LABELS
from ..research.journal import DRIFT_R, MIN_LIVE
from ..research.significance import SPEED_LIMIT
from ..util import clock

log = logging.getLogger(__name__)

#: what Autopilot can be told to take: day trades, swing trades, pairs (pairs/desk.py)
TRADE_TYPES = ("INTRADAY", "SWING", "PAIRS")
#: the two kinds the trading capital is split between (engine/capital.py says the same: a day trade is
#: INTRADAY, everything held overnight is a swing trade)
DAY, SWING = "INTRADAY", "SWING"
KINDS = (DAY, SWING)


MODEL_MODES = ("shadow", "gate", "size")
#: which plays the replay-loser check covers (AutoPilot.replay_loser): none, day trades, or swing trades too
LOSER_SCOPES = ("off", "day", "all")


def kind_of(timeframe: Any) -> str:
    return DAY if str(getattr(timeframe, "value", timeframe) or "").upper() == DAY else SWING


def _mode(value: Any) -> str:
    value = str(value or "shadow").lower()
    return value if value in MODEL_MODES else "shadow"


def _exposure_pct(value: Any) -> float:
    """max_gross_exposure_pct, 10-100: a share of the trading capital, which already has any margin in it."""
    try:
        return max(10.0, min(100.0, float(value)))
    except (TypeError, ValueError):
        return 100.0


def _loser_scope(value: Any) -> str:
    if isinstance(value, bool):                 # YAML reads a bare off / on as false / true
        return "day" if value else "off"
    value = str(value or "day").lower()
    return value if value in LOSER_SCOPES else "day"


#: the limits the dashboard may set as whole numbers, each with the least it may be. The most comes from
#: config.yaml (autopilot.ceilings, or the limit's own value there when that is higher) - never from the dashboard
WHOLE_LIMITS = {"max_auto_positions": 0, "max_auto_trades_per_day": 0, "max_per_strategy": 1, "max_new_per_cycle": 1,
                "rolling_loss_sessions": 1}
#: the loss stops, in % of equity: with a ceiling the dashboard can't raise one past it or switch it off (0)
LOSS_LIMITS = ("max_daily_loss_pct", "rolling_loss_pct")
#: the ceilings when the config names none (config.py AutopilotCeilings says the same)
CEILINGS = {"max_auto_positions": 10, "max_auto_trades_per_day": 20, "max_per_strategy": 10, "max_new_per_cycle": 10,
            "max_daily_loss_pct": 5.0, "rolling_loss_pct": 5.0, "rolling_loss_sessions": 20}
#: the widest a loss stop may be with no ceiling (autopilot.ceilings.<name>: 0), in % of equity; 0 = off then
LOSS_PCT_MAX = 50.0
#: the limits by the names the dashboard shows, for the note a value out of range gets
LIMIT_NAMES = {"max_auto_positions": "open positions", "max_auto_trades_per_day": "entries a day",
               "max_per_strategy": "positions per setup", "max_new_per_cycle": "new entries per scan cycle",
               "rolling_loss_sessions": "sessions the several-session stop looks back over",
               "max_daily_loss_pct": "the daily loss stop", "rolling_loss_pct": "the several-session loss stop"}
#: the other numbers a save may name: the least and the most each may be, and what it is called in a note
NUMBERS = {"min_confidence": (0.0, 1.0, "minimum confidence for day trades"),
           "min_swing_confidence": (0.0, 1.0, "minimum confidence for swing trades"),
           "min_reward_risk": (1.0, 10.0, "minimum reward:risk"),
           "max_gross_exposure_pct": (10.0, 100.0, "largest % of the trading capital in positions"),
           "max_giveback_pct": (0.0, 100.0, "% of the day trades' gain that may be given back"),
           "replay_loser_r": (0.0, 1.0, "average loss that marks a setup as losing in the replay"),
           "model_min_p": (0.5, 0.9, "least odds the learned model must give a play")}


def _whole(value: Any) -> Optional[int]:
    """A whole number as the dashboard or a saved file gives it - 3, or 3.0 - or None: true / false, a
    fraction, text and nothing at all are not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf")) or value != int(value)):
        return None
    return int(value)


def _number(value: Any) -> Optional[float]:
    """A finite number, or None (true / false are not numbers here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:                       # a whole number with more digits than a float can hold
        return None
    return value if value == value and value not in (float("inf"), float("-inf")) else None


def _iso_day(value: Any) -> str:
    """A saved session date, as YYYY-MM-DD - "" when it isn't one."""
    try:
        return dt.date.fromisoformat(str(value)).isoformat() if value else ""
    except ValueError:
        return ""


def _moment(value: Any) -> Optional[dt.datetime]:
    """A saved or recorded time (ISO text; naive = UTC, as the database keeps it), aware - None when it isn't one."""
    try:
        at = dt.datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    return at.replace(tzinfo=dt.timezone.utc) if at is not None and at.tzinfo is None else at


def _setup_list(value: Any) -> List[str]:
    """The setups Autopilot may take, by strategy key, each once; not a list = none named (every setup)."""
    if not isinstance(value, (list, tuple)):
        return []
    return list(dict.fromkeys(s for s in (str(v).strip() for v in value) if s))


class AutoPilot:
    def __init__(self, engine: Any, cfg: Any, *, bus: Any = BUS,
                 persist: Optional[Callable[[], None]] = None) -> None:
        self.engine = engine
        self.cfg = cfg                          # AutopilotCfg (mutated live by the UI)
        self.bus = bus
        self._persist = persist or (lambda: None)

        # runtime state (the UI can override the config values below)
        self.enabled: bool = bool(cfg.enabled)
        self.trade_types: List[str] = [t.upper() for t in (cfg.trade_types or ["INTRADAY"])]
        self.strategies: List[str] = _setup_list(getattr(cfg, "strategies", None))   # empty = every setup
        self.min_confidence: float = float(cfg.min_confidence)
        self.min_swing_confidence: float = float(getattr(cfg, "min_swing_confidence", 0.5))
        self.min_reward_risk: float = float(cfg.min_reward_risk)
        self.max_auto_positions: int = int(cfg.max_auto_positions)
        self.max_auto_trades_per_day: int = int(cfg.max_auto_trades_per_day)
        self.max_per_strategy: int = int(getattr(cfg, "max_per_strategy", 2))
        self.max_new_per_cycle: int = max(1, int(getattr(cfg, "max_new_per_cycle", 1)))   # as configure() allows
        self.cooldown_after_loss: bool = bool(getattr(cfg, "cooldown_after_loss", True))
        self.max_daily_loss_pct: float = float(getattr(cfg, "max_daily_loss_pct", 2.0))
        self.daily_loss_counts_open: bool = bool(getattr(cfg, "daily_loss_counts_open", True))
        self.rolling_loss_pct: float = float(getattr(cfg, "rolling_loss_pct", 0.0))
        self.rolling_loss_sessions: int = max(1, int(getattr(cfg, "rolling_loss_sessions", 5)))
        self.max_giveback_pct: float = float(getattr(cfg, "max_giveback_pct", 30.0))
        self.giveback_floor_pct: float = float(getattr(cfg, "giveback_floor_pct", 0.25))
        self.max_gross_exposure_pct: float = _exposure_pct(getattr(cfg, "max_gross_exposure_pct", 100.0))
        self.min_confirmations: int = int(getattr(cfg, "min_confirmations", 2))
        self.confirm_on_new_candle: bool = bool(getattr(cfg, "confirm_on_new_candle", True))
        self.min_minutes_to_close: int = int(getattr(cfg, "min_minutes_to_close", 30))
        self.skip_noise: List[str] = [str(n) for n in getattr(cfg, "skip_noise", list(NOISE_LABELS))]
        self.require_proven: bool = bool(getattr(cfg, "require_proven", True))
        self.min_replay_trades: int = int(getattr(cfg, "min_replay_trades", 30))
        self.min_replay_expectancy_r: float = float(getattr(cfg, "min_replay_expectancy_r", 0.05))
        self.proof_p_value: float = float(getattr(cfg, "proof_p_value", 0.10))
        self.skip_replay_losers: str = _loser_scope(getattr(cfg, "skip_replay_losers", "day"))
        self.replay_loser_r: float = float(getattr(cfg, "replay_loser_r", 0.05))
        self.model_mode: str = _mode(getattr(cfg, "model_mode", "shadow"))
        self.model_min_p: float = float(getattr(cfg, "model_min_p", 0.55))
        self.dry_run: bool = bool(cfg.dry_run)

        self._acted: set[str] = set()          # play ids already handled
        #: the handled ids that were refusals a change of settings could lift (no room in the capital share,
        #: a size of zero, a last look that failed) - settings_changed() hands them back to the next pass
        self._refused: set[str] = set()
        #: today's plays that passed every check here and were refused after it, by id: the stock and why
        self._tried: Dict[str, str] = {}
        #: the plays whose price couldn't be read at the last look, by id: when each is asked about again
        self._ask_again: Dict[str, float] = {}
        self._count_by_kind: Dict[str, int] = {}   # today's entries, day trades and swing trades apart
        #: the entries counted today, by play id, with their kind: one that ends with nothing bought hands
        #: its slot back (entry_unfilled), once
        self._counted: Dict[str, str] = {}
        self._sent_today: int = 0               # entry orders sent today - never handed back (see SENT_CEILING)
        self._count_lock = threading.Lock()     # the counts change on the scan thread and the order sync's
        self._auto_trade_ids: set[str] = set()  # trades this pilot opened (this session)
        self._auto_play_ids: set[str] = set()   # plays it sent entries for - a late fill carries only this
        self._day: str = ""
        self._count_today: int = 0
        self._last_reason: Dict[str, str] = {}  # play_id -> why skipped (for the UI)
        self._blocked_note: str = ""
        self._unread: str = ""                  # what couldn't be read on the last try, in words (_skip_pass)
        self._loss_stop_day: str = ""           # the session the daily loss limit was reached on
        self._loss_stop_reason: str = ""        # ...and why, in the words of daily_loss_reason, for the status strip
        #: the several-session stop: the session it was reached on ("" = not stopped) and why. It holds across
        #: sessions and restarts until the owner re-arms Autopilot (rearm)
        self._rolling_stop_day: str = ""
        self._rolling_stop_reason: str = ""
        #: the first session the several-session stop counts, set by a re-arm ("" = as far back as it looks): the
        #: losses that stopped it are not counted against it again. A re-arm on the day it stopped sets the next
        #: session - no entries before then
        self._rolling_from: str = ""
        #: ...and the moment of a re-arm made on a later day: entries resume at once, so what closed before the click,
        #: that morning's losses too, is part of what the owner has just accepted. None = that whole session counts
        self._rolling_since: Optional[dt.datetime] = None
        self._rolling: tuple = (float("-inf"), 0.0)    # (monotonic time read, realized P/L over the sessions counted)
        self._open_loss: tuple = (float("-inf"), 0.0)  # (monotonic time read, what the open positions lost today)
        #: what that reading couldn't measure as it should, in words (engine.open_losses_note), since when it has said
        #: so (monotonic), and the last one logged
        self._open_loss_note: str = ""
        self._open_loss_seen: tuple = ("", 0.0)
        self._open_loss_said: str = ""
        #: what the last save's limits were brought to, and why - for its answer (engine.set_autopilot) and the
        #: dashboard (status) - and what saved limits were brought to at the start, by limit: those numbers were the
        #: owner's own, so each stays, through restarts too, until the owner saves that limit again
        self._limit_notes: List[str] = []
        self._start_notes: Dict[str, str] = {}
        #: the first refusal of each play this session (gate key, reason, how the play stood), waiting to be saved
        #: on its play row, and the plays whose first refusal is saved or noted already (_note_first)
        self._first_pending: Dict[str, Dict[str, Any]] = {}
        self._first_tries: Dict[str, int] = {}
        self._first_noted: set[str] = set()
        #: the plays noted only as not confirmed yet, or as waiting for the regular session: the first other refusal
        #: takes the place
        self._first_waiting: set[str] = set()
        #: the best the day trades' realized P/L has been today, by the account it was made in (_account_key) - and one
        #: an older version saved without its account, until today's trades say whether it is this one's (_claim_peak)
        self._peaks: Dict[str, float] = {}
        self._peak_unowned: float = 0.0
        self._realized: tuple = (float("-inf"), 0.0)   # (monotonic time read, realized P/L today)
        self._realized_day: float = 0.0         # ...the day trades' part of it, read with it (the give-back rule's)
        #: today's closed trades by setup, read with the realized P/L above (_realized_today)
        self._tally: List[Dict[str, Any]] = []
        #: whose figures all of these are - the venue orders went to and the account connected there, noted with the
        #: first read (_follow_account). The lock: the scan thread's pass and the dashboard's reads each may be the
        #: first to find the account changed, or be reading the trades of the one before as it does
        self._figures_of: Optional[tuple] = None
        self._figures_lock = threading.Lock()
        #: the account the entry being sent was judged for (still_judged_for), while it is
        self._sending_for: Optional[tuple] = None
        self._entries_at: List[float] = []      # monotonic times of the latest entries, for the per-cycle cap
        #: (monotonic time read, {strategy: replayed record}) - the dashboard's rows share one read (_board_record)
        self._record_cache: Optional[tuple] = None
        #: (monotonic time, {strategy: replayed record}, [real records]) - one read per pass of consider()
        self._pass_cache: Optional[tuple] = None

    # ------------------------------------------------------------------ #
    #  Persistable slice (goes into data/runtime.json alongside `mode`)  #
    # ------------------------------------------------------------------ #
    def to_runtime(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "trade_types": self.trade_types,
            "strategies": list(self.strategies),
            "min_confidence": self.min_confidence,
            "min_swing_confidence": self.min_swing_confidence,
            "min_reward_risk": self.min_reward_risk,
            "max_auto_positions": self.max_auto_positions,
            "max_auto_trades_per_day": self.max_auto_trades_per_day,
            "max_per_strategy": self.max_per_strategy,
            "max_new_per_cycle": self.max_new_per_cycle,
            "cooldown_after_loss": self.cooldown_after_loss,
            "max_daily_loss_pct": self.max_daily_loss_pct,
            "daily_loss_counts_open": self.daily_loss_counts_open,
            "rolling_loss_pct": self.rolling_loss_pct,
            "rolling_loss_sessions": self.rolling_loss_sessions,
            "limit_notes": dict(self._start_notes),
            "rolling_stop_day": self._rolling_stop_day,
            "rolling_stop_reason": self._rolling_stop_reason,
            "rolling_from": self._rolling_from,
            "rolling_since": self._rolling_since.isoformat() if self._rolling_since else "",
            "max_giveback_pct": self.max_giveback_pct,
            # the day trades' peak of each account orders went to today - "peak_day_realized" was the key while it was
            # kept without its account: only one of those still waiting to be told whose it is goes back under it
            "day_peaks": dict(self._peaks),
            "peak_day_realized": self._peak_unowned,
            "loss_stop_day": self._loss_stop_day,
            "loss_stop_reason": self._loss_stop_reason,
            "max_gross_exposure_pct": self.max_gross_exposure_pct,
            "min_confirmations": self.min_confirmations,
            "confirm_on_new_candle": self.confirm_on_new_candle,
            "min_minutes_to_close": self.min_minutes_to_close,
            "skip_noise": list(self.skip_noise),
            "require_proven": self.require_proven,
            "skip_replay_losers": self.skip_replay_losers,
            "replay_loser_r": self.replay_loser_r,
            "model_mode": self.model_mode,
            "model_min_p": self.model_min_p,
            "dry_run": self.dry_run,
            "day": self._day,
            **self._counts_saved(),
        }

    def _counts_saved(self) -> Dict[str, Any]:
        with self._count_lock:
            return {"count_today": self._count_today, "count_today_by_kind": dict(self._count_by_kind),
                    "counted_today": dict(self._counted), "sent_today": self._sent_today}

    def load_runtime(self, d: Dict[str, Any]) -> None:
        if not isinstance(d, dict):
            return
        self.enabled = bool(d.get("enabled", self.enabled))
        tt = d.get("trade_types")
        if isinstance(tt, list) and tt:
            self.trade_types = [str(x).upper() for x in tt if str(x).upper() in TRADE_TYPES] or self.trade_types
        if isinstance(d.get("strategies"), list):
            self.strategies = _setup_list(d["strategies"])
        for k in ("min_confidence", "min_swing_confidence", "min_reward_risk", "max_gross_exposure_pct",
                  "max_giveback_pct"):
            if _number(d.get(k)) is not None:
                setattr(self, k, float(d[k]))
        self.min_confidence = max(0.0, min(1.0, self.min_confidence))
        self.min_swing_confidence = max(0.0, min(1.0, self.min_swing_confidence))
        self.min_reward_risk = max(1.0, self.min_reward_risk)
        self.max_giveback_pct = max(0.0, min(100.0, self.max_giveback_pct))
        self.max_gross_exposure_pct = _exposure_pct(self.max_gross_exposure_pct)
        for k in ("min_confirmations", "min_minutes_to_close"):
            if _whole(d.get(k)) is not None:
                setattr(self, k, _whole(d[k]))
        self.min_confirmations = max(1, min(10, self.min_confirmations))
        self.min_minutes_to_close = max(0, min(120, self.min_minutes_to_close))
        # the limits, held to their ranges: a saved value past its ceiling is brought to it, and said - in the log
        # here, and on the dashboard (status: limit_notes) - rather than trusted because a file holds it. The next
        # save of anything writes the lowered value, so what an earlier start said comes back from the file with it
        said, lowered = d.get("limit_notes"), self._set_limits(d, saved=True)
        said = {k: str(v) for k, v in said.items() if k in LIMIT_NAMES} if isinstance(said, dict) else {}
        self._start_notes = {**said, **lowered}
        for note in lowered.values():
            log.warning("autopilot: %s", note)
        if "daily_loss_counts_open" in d:
            self.daily_loss_counts_open = bool(d["daily_loss_counts_open"])
        # the several-session stop holds across sessions and restarts, until it is re-armed
        # (a saved value that isn't a date: the stop still holds - from today, so it can be re-armed - and a
        # "counts from" that can't be read is dropped rather than left to block entries for good)
        stopped_on = str(d.get("rolling_stop_day") or "")
        self._rolling_stop_day = stopped_on and (_iso_day(stopped_on) or clock.session_date().isoformat())
        self._rolling_stop_reason = str(d.get("rolling_stop_reason") or "") if self._rolling_stop_day else ""
        self._rolling_from = _iso_day(d.get("rolling_from"))
        self._rolling_since = _moment(d.get("rolling_since"))
        if isinstance(d.get("skip_noise"), list):
            self.skip_noise = [str(n) for n in d["skip_noise"] if str(n) in NOISE_LABELS]
        if "cooldown_after_loss" in d:
            self.cooldown_after_loss = bool(d["cooldown_after_loss"])
        if "require_proven" in d:
            self.require_proven = bool(d["require_proven"])
        if "confirm_on_new_candle" in d:
            self.confirm_on_new_candle = bool(d["confirm_on_new_candle"])
        if "skip_replay_losers" in d:
            self.skip_replay_losers = _loser_scope(d["skip_replay_losers"])
        if isinstance(d.get("replay_loser_r"), (int, float)):
            self.replay_loser_r = max(0.0, min(1.0, float(d["replay_loser_r"])))
        if "model_mode" in d:
            self.model_mode = _mode(d["model_mode"])
        if isinstance(d.get("model_min_p"), (int, float)):
            self.model_min_p = min(0.9, max(0.5, float(d["model_min_p"])))
        self.dry_run = bool(d.get("dry_run", self.dry_run))
        # only restore the day counter if it is still the same session
        if d.get("day") == clock.session_date().isoformat():
            self._day = d["day"]
            self._count_today = int(d.get("count_today", 0))
            by_kind = d.get("count_today_by_kind")
            self._count_by_kind = ({k: int(v) for k, v in by_kind.items() if k in KINDS}
                                   if isinstance(by_kind, dict) else {})
            counted = d.get("counted_today")
            self._counted = ({str(k): v for k, v in counted.items() if v in KINDS}
                             if isinstance(counted, dict) else {})
            sent = d.get("sent_today")
            self._sent_today = int(sent) if isinstance(sent, int) else self._count_today
            peaks = d.get("day_peaks")
            self._peaks = ({str(k): float(v) for k, v in peaks.items() if _number(v) is not None}
                           if isinstance(peaks, dict) else {})
            self._peak_unowned = _number(d.get("peak_day_realized")) or 0.0
            # stopped for the day stays stopped through a restart
            if d.get("loss_stop_day") == self._day:
                self._loss_stop_day = self._day
                self._loss_stop_reason = str(d.get("loss_stop_reason") or "")

    # ------------------------------------------------------------------ #
    def configure(self, **kw: Any) -> Dict[str, Any]:
        """Update the live knobs from the UI. Unknown keys are ignored. A save that leaves no kind of trade to take
        is refused (ValueError, in words for the owner) before anything changes: keeping the kinds it had would go
        on taking what the owner has just unticked."""
        tt = kw.get("trade_types")
        if tt is not None:
            clean = [str(x).upper() for x in tt if str(x).upper() in TRADE_TYPES] if isinstance(tt, list) else []
            if not clean:
                raise ValueError("Autopilot needs at least one kind of trade to take - day trades, swing trades or "
                                 "pairs. Nothing was changed. To take none, turn Autopilot off.")
            self.trade_types = clean
        if "enabled" in kw:
            self.enabled = bool(kw["enabled"])
        if "dry_run" in kw:
            self.dry_run = bool(kw["dry_run"])
        if isinstance(kw.get("strategies"), list):
            self.strategies = _setup_list(kw["strategies"])
        # the limits, held to their ranges - the ceilings are config.yaml's, never the dashboard's (_set_limits)
        self._limit_notes = list(self._set_limits(kw).values()) + self._set_numbers(kw)
        self._start_notes = {k: v for k, v in self._start_notes.items() if kw.get(k) is None}   # not saved again yet
        if "daily_loss_counts_open" in kw:
            self.daily_loss_counts_open = bool(kw["daily_loss_counts_open"])
        if "cooldown_after_loss" in kw:
            self.cooldown_after_loss = bool(kw["cooldown_after_loss"])
        if "require_proven" in kw:
            self.require_proven = bool(kw["require_proven"])
        # (moving a loss limit lifts no stop already reached: the session it stopped stays stopped, and the new
        # limit is what the next session is judged by - a stop that a click lifts in the heat of a bad day is none)
        if isinstance(kw.get("min_confirmations"), int):
            self.min_confirmations = max(1, min(10, int(kw["min_confirmations"])))
        if "confirm_on_new_candle" in kw:
            self.confirm_on_new_candle = bool(kw["confirm_on_new_candle"])
        if "skip_replay_losers" in kw:
            self.skip_replay_losers = _loser_scope(kw["skip_replay_losers"])
        if isinstance(kw.get("min_minutes_to_close"), int):
            self.min_minutes_to_close = max(0, min(120, int(kw["min_minutes_to_close"])))
        if "model_mode" in kw:
            self.model_mode = _mode(kw["model_mode"])
        if isinstance(kw.get("skip_noise"), list):
            self.skip_noise = [str(n) for n in kw["skip_noise"] if str(n) in NOISE_LABELS]
        self._record_cache = self._pass_cache = None   # the records are over the trades these settings would take
        self._persist()
        self.bus.publish("autopilot.config", **self.status())
        log.info("autopilot reconfigured: %s", self.status())
        return self.status()

    # ---- the limits' ranges ------------------------------------------------ #
    def _ceiling(self, name: str) -> float:
        """The most a limit may be set to from the dashboard or a saved file: autopilot.ceilings in config.yaml - or
        the limit's own value there when that is higher, the file being the owner's word either way. For a loss
        stop, 0 = no ceiling (the stop may be widened to LOSS_PCT_MAX or switched off): the ceiling set to 0, or
        the stop itself off in config.yaml."""
        ceiling = float(getattr(getattr(self.cfg, "ceilings", None), name, CEILINGS[name]) or 0.0)
        own = float(getattr(self.cfg, name, 0.0) or 0.0)
        if name in LOSS_LIMITS and (ceiling <= 0 or (hasattr(self.cfg, name) and own <= 0)):
            return 0.0
        return max(ceiling, own)

    def limit_ranges(self) -> Dict[str, Dict[str, float]]:
        """Each limit's least and most, for the dashboard's form - the server holds every save to them whatever the
        form allows."""
        out: Dict[str, Dict[str, float]] = {}
        for name, least in WHOLE_LIMITS.items():
            out[name] = {"min": least, "max": int(self._ceiling(name))}
        for name in LOSS_LIMITS:
            most = self._ceiling(name)
            out[name] = {"min": 0.05 if most > 0 else 0.0, "max": most or LOSS_PCT_MAX}
        return out

    def _set_limits(self, given: Dict[str, Any], saved: bool = False) -> Dict[str, str]:
        """Take the limits named in ``given`` (a save from the dashboard, or - ``saved`` - the runtime file), each
        held to its range. Returns what was changed on the way and why, in plain words by limit: a value that isn't a
        number is left out, one out of range is brought to the nearest the range allows - for a loss stop asked to be
        off (0) under a ceiling, the ceiling: the loosest it may be."""
        notes: Dict[str, str] = {}
        where = "config.yaml (autopilot.ceilings.{})"
        whose = "The saved" if saved else "The"
        for name, least in WHOLE_LIMITS.items():
            if name not in given or given[name] is None:
                continue
            value, most = _whole(given[name]), int(self._ceiling(name))
            if value is None:
                notes[name] = (f"{whose} value for {LIMIT_NAMES[name]} ({given[name]!r}) isn't a whole number - "
                               f"it stays {getattr(self, name)}")
                continue
            kept = max(least, min(most, value))
            if kept != value:
                notes[name] = (f"{whose} {LIMIT_NAMES[name]} of {value} is outside {least}-{most} - set to {kept}. "
                               f"The most comes from {where.format(name)}, not from the dashboard")
            setattr(self, name, kept)
        for name in LOSS_LIMITS:
            if name not in given or given[name] is None:
                continue
            value, most = _number(given[name]), self._ceiling(name)
            if value is None:
                notes[name] = (f"{whose} value for {LIMIT_NAMES[name]} ({given[name]!r}) isn't a number - "
                               f"it stays {getattr(self, name):g}%")
                continue
            if most <= 0:                       # no ceiling: as wide as LOSS_PCT_MAX, and 0 switches it off
                kept = max(0.0, min(LOSS_PCT_MAX, value))
            elif value <= 0:
                kept = most
                notes[name] = (f"{LIMIT_NAMES[name][0].upper() + LIMIT_NAMES[name][1:]} can't be switched off from "
                               f"the dashboard - set to {most:g}% of equity, the widest {where.format(name)} allows "
                               "(0 there lifts the ceiling)")
            else:
                kept = max(0.05, min(most, value))
                if kept != value:
                    notes[name] = (f"{whose} {LIMIT_NAMES[name]} of {value:g}% is outside 0.05-{most:g}% - set to "
                                   f"{kept:g}%. The most comes from {where.format(name)}, not from the dashboard")
            setattr(self, name, kept)
        return notes

    def _set_numbers(self, given: Dict[str, Any]) -> List[str]:
        """Take the NUMBERS named in a save, each held to its range. Returns what was changed on the way, in plain
        words. A value that isn't a finite number is left out: saved, an infinite one would leave the dashboard's
        state and its live feed impossible to write."""
        notes = []
        for name, (least, most, called) in NUMBERS.items():
            if given.get(name) is None:
                continue
            value = _number(given[name])
            if value is None:
                notes.append(f"The value for the {called} ({given[name]!r}) isn't a number - "
                             f"it stays {getattr(self, name):g}")
                continue
            kept = max(least, min(most, value))
            if kept != value:
                notes.append(f"The {called} can't be {value:g} - set to {kept:g} (its range is {least:g}-{most:g})")
            setattr(self, name, kept)
        return notes

    # ---- the several-session stop: re-armed by the owner -------------------- #
    def rearm(self) -> Dict[str, Any]:
        """The owner's word that Autopilot may take entries again after the several-session loss stop. The losses
        that stopped it are not counted against it again. Re-armed on the day it stopped, entries resume with the
        next session - like the daily stop, it is not lifted the same day - and the stop counts from there; re-armed
        on a later day, at once, and the stop counts what closes after the click: a loss closed earlier that day
        would otherwise stop it again on the next pass, or use up part of the new allowance."""
        self._roll_day()
        if not self._rolling_stop_day:
            return {"ok": False, "reason": "Autopilot isn't stopped by the several-session loss stop - "
                                           "there is nothing to re-arm."}
        today = clock.session_date()
        same_day = self._rolling_stop_day >= today.isoformat()
        start = clock.next_trading_day(today) if same_day else today
        self._rolling_from = start.isoformat()
        self._rolling_since = None if same_day else clock.now_ny()
        self._rolling_stop_day = self._rolling_stop_reason = ""
        self._rolling = (float("-inf"), 0.0)
        self._persist()
        self.publish_status()
        log.warning("autopilot re-armed by the owner after the several-session loss stop - it counts from %s",
                    self._rolling_since or self._rolling_from)
        if same_day:
            note = (f"It stopped today, so entries resume with the next session ({start.isoformat()}); the "
                    f"several-session loss stop counts afresh from {start.isoformat()}.")
        else:
            # today's losses can be past the daily limit as well - a stop of its own, which this doesn't lift
            held = self._loss_stop_reason if self.stopped_for_the_day else self.daily_loss_reason(self._equity())
            note = (("Entries resume now" if not held else
                     f"The stop for the day still holds - {held} - so entries resume with the next session")
                    + "; the several-session loss stop counts only what closes from now on.")
        note = "Autopilot is re-armed. " + note
        return {"ok": True, "note": note}

    @property
    def rolling_stopped(self) -> bool:
        return bool(self._rolling_stop_day)

    def entries_stopped(self) -> str:
        """Why Autopilot takes no entries right now, if a loss stop holds: the several-session stop (until it is
        re-armed, or until the session a same-day re-arm resumes in) or the stop for the day. "" when none does.
        The stops are judged in consider(), after each scan; this only reads where they stand - for whatever
        else enters on Autopilot's behalf (the pair desk)."""
        self._roll_day()
        if self.rolling_stopped:
            return self._rolling_stop_reason or "the several-session loss stop was reached"
        if self.stopped_for_the_day:
            return self._loss_stop_reason or "the daily loss limit or the give-back rule was reached"
        return self._rearm_wait()

    def _rearm_wait(self) -> str:
        """Why no entries yet after a re-arm made on the day the stop was reached, if that still holds."""
        if self._rolling_from and clock.session_date().isoformat() < self._rolling_from:
            return (f"re-armed after the several-session loss stop on the day it was reached - entries resume "
                    f"with the session of {self._rolling_from}")
        return ""

    # ------------------------------------------------------------------ #
    def _roll_day(self) -> None:
        today = clock.session_date().isoformat()
        if today != self._day:
            with self._count_lock:
                if today == self._day:
                    return                      # another thread has just rolled it
                self._day = today
                self._count_today = 0
                self._count_by_kind = {}
                self._counted = {}
                self._sent_today = 0
            self._peaks, self._peak_unowned = {}, 0.0
            # yesterday's figures aren't today's: a read of today's trades that fails keeps the last figures read
            # (_realized_today), and yesterday's loss would stop the new session. The time first: a reader on
            # another thread that finds it reads afresh
            self._realized = (float("-inf"), 0.0)
            self._realized_day, self._tally = 0.0, []
            self._loss_stop_day = self._loss_stop_reason = ""   # a new session starts unstopped
            self._open_loss, self._open_loss_note, self._open_loss_said = (float("-inf"), 0.0), "", ""
            self._acted.clear()
            self._refused.clear()
            self._tried.clear()
            self._ask_again.clear()
            self._last_reason.clear()
            # a new session: every play's first refusal is noted afresh
            self._first_noted.clear()
            self._first_waiting.clear()
            self._first_pending.clear()
            self._first_tries.clear()

    def settings_changed(self) -> None:
        """Something changed while the app runs - the day/swing split, the trading capital, the filters,
        the strategies, Autopilot's own settings, the account orders go to. Every gate reads its setting
        afresh on each pass; what would not follow by itself is a play already refused for the day and
        the reason shown for it. Both are dropped here, so the next pass judges the board on the settings
        as they are now. Plays it entered stay handled. It never enters anything itself."""
        self._acted -= self._refused
        self._refused.clear()
        self._last_reason.clear()
        self._record_cache = self._pass_cache = None   # the rows read the records afresh too - a new replay lands here

    def _follow_account(self) -> tuple:
        """The loss stops are judged on the closed trades of the account orders go to, against its equity, and the
        figures read are kept for up to a minute: orders sent to another account since, they are the money of the
        one before, and are dropped, so the new account's are read. Asked before each of them is, so it doesn't matter
        who asks first after a switch - or in the middle of one. The day's best gain, which the give-back rule
        measures against, is kept by its account (_peaks). A stop already reached stands: it is the owner's to re-arm,
        or the next session's to lift. Returns the account the figures are of now."""
        with self._figures_lock:
            was, here = self._figures_of, self._trading_account()
            if was != here:
                self._figures_of = here
                if was is not None:
                    self._rolling = self._realized = self._open_loss = (float("-inf"), 0.0)
                    self._realized_day, self._tally = 0.0, []
                    self._open_loss_note = self._open_loss_said = ""
            return here

    def _trading_account(self) -> tuple:
        """The venue orders go to, and the account connected there (None: none known yet, or none to tell apart)."""
        venue = getattr(self.engine, "_venue", None)
        return venue, (getattr(getattr(self.engine, "repo", None), "accounts", None) or {}).get(venue)

    def _account_read(self) -> Optional[tuple]:
        """The account orders go to (_trading_account), once the engine's account snapshot is of it. None from a
        switch until the new account has been read: its trades would be judged against the equity of the one before."""
        current = getattr(self.engine, "account_is_current", None)
        return None if callable(current) and not current() else self._trading_account()

    def still_judged_for(self) -> bool:
        """Whether orders still go to the account Autopilot judged the entry it is sending for. The entry waits for a
        switch under way (engine.approve_play), and what it passed - the loss stops, the caps - was the other's."""
        return self._sending_for in (None, self._account_read())

    @staticmethod
    def _account_key(of: tuple) -> str:
        """The name the day's best gain of an account is kept under, in the runtime file too: its venue, and the end
        of its number where one is known."""
        return f"{of[0] or ''} {secrets_store.mask(of[1])}".strip()

    def _best_today(self) -> float:
        """The best the day trades' realized P/L has been today in the account orders go to."""
        return self._peaks.get(self._account_key(self._trading_account()), 0.0)

    def _claim_peak(self, ours: bool) -> None:
        """Settle a best gain saved without its account, once today's closed trades have been read: when they were
        all closed in this account (``ours``) it was made here; otherwise there is no telling whose it is, and it is
        dropped - measured against another account's best, trades that lost nothing would read as giving it back. An
        IBKR account not known yet leaves it waiting."""
        venue, account = here = self._trading_account()
        if not self._peak_unowned or (account is None and str(venue or "").startswith("ibkr")):
            return
        if ours:
            key = self._account_key(here)
            self._peaks[key] = max(self._peaks.get(key, 0.0), self._peak_unowned)
        self._peak_unowned = 0.0

    def publish_status(self) -> None:
        """Tell the dashboard what Autopilot is set to and holds - without saving or logging anything."""
        self.bus.publish("autopilot.config", **self.status())

    def _live_ok(self) -> bool:
        """Real orders only when the config file explicitly allows it. Judged by the venue orders actually go
        to as well as the mode, so the live account is held to the switch however it was reached."""
        live = (getattr(self.engine, "mode", "paper") == "live"
                or getattr(self.engine, "_venue", None) == "ibkr-live")
        return not live or bool(getattr(self.cfg, "allow_live", False))

    def day_mode_active(self, market_open: bool) -> bool:
        """True when the pilot is armed, cleared to act, day-trading is one of
        its enabled types, and the regular session is open. The engine uses
        this to scan (and refresh the account) much more often."""
        return bool(
            self.enabled and self._live_ok() and market_open
            and "INTRADAY" in self.play_types()
        )

    def play_types(self) -> List[str]:
        """The plays Autopilot takes: day trades and swing trades only where both the Intraday / Swing
        filters over the plays and its own day / swing boxes allow them. So the filters can put day-trade
        plays on the board - for the review to follow, say - while Autopilot's own box keeps it from
        taking any. (Pairs keep their own switch in Autopilot's settings.) Without the engine's
        filters, its own trade types."""
        own = [t for t in self.trade_types if t != "PAIRS"]
        kinds = getattr(getattr(self.engine, "filters", None), "timeframes", None)
        if kinds:
            return [t for t in ("INTRADAY", "SWING") if t in kinds and t in own]
        return own

    def effective_trade_types(self) -> List[str]:
        return self.play_types() + (["PAIRS"] if "PAIRS" in self.trade_types else [])

    # ---- the day / swing split ------------------------------------------ #
    def day_share(self) -> Optional[float]:
        """The day-trade share of the trading capital in force, in percent (engine.effective_day_pct) -
        None when the engine doesn't say, and then nothing is divided."""
        share = getattr(self.engine, "effective_day_pct", None)
        if not callable(share):
            return None
        try:
            return max(0.0, min(100.0, float(share())))
        except Exception:  # noqa: BLE001
            return None

    def kind_slots(self, total: int) -> Optional[Dict[str, int]]:
        """``total`` slots - open positions, or entries in a day - divided between day trades and swing
        trades the way the trading capital is: at 70 / 30, seven and three of ten. A kind with a share
        keeps at least one slot, a kind with none gets none, and the two never add up to more than
        ``total``. The split is the owner's statement of how much of the account each kind of trading
        gets; without this, the kind that fires first (swing setups, before the open and after 15:30)
        took every slot and left the other kind's capital idle."""
        pct = self.day_share()
        if pct is None:
            return None
        total = max(0, int(total))
        if pct >= 100.0:
            return {DAY: total, SWING: 0}
        if pct <= 0.0:
            return {DAY: 0, SWING: total}
        if total <= 1:
            return {DAY: total, SWING: total}                 # one slot: whichever kind comes first has it
        day = min(total - 1, max(1, int(total * pct / 100.0 + 0.5)))
        return {DAY: day, SWING: total - day}

    def _held_by_kind(self, opens: Optional[List[Dict[str, Any]]] = None) -> Dict[str, int]:
        """Autopilot's open positions and working entries, day trades and swing trades apart."""
        rows = (self._open_auto_trades() or []) + self._working_auto_entries() if opens is None else opens
        held = {DAY: 0, SWING: 0}
        for t in rows:
            held[kind_of(t.get("timeframe"))] += 1
        return held

    def _slots_card(self) -> Optional[Dict[str, Any]]:
        """The split as the dashboard shows it: per kind, the positions held of the slots it has, today's
        entries of its daily share, and whether Autopilot takes that kind at all right now."""
        positions, entries = self.kind_slots(self.max_auto_positions), self.kind_slots(self.max_auto_trades_per_day)
        if positions is None or entries is None:
            return None
        held, taking = self._held_by_kind(), set(self.play_types())
        return {"day_pct": self.day_share(),
                **{kind: {"open": held[kind], "max": positions[kind], "today": int(self._count_by_kind.get(kind, 0)),
                          "max_today": entries[kind], "taking": kind in taking} for kind in KINDS}}

    # ------------------------------------------------------------------ #
    def status(self) -> Dict[str, Any]:
        self._roll_day()
        opens = (self._open_auto_trades() or []) + self._working_auto_entries()
        losers = self.replay_losers()
        blocked = ""
        if self.enabled and not self._live_ok():
            blocked = ("Autopilot is paper-only until you set  autopilot.allow_live: true  "
                       "in config/config.yaml. It will not route live orders.")
        return {
            "enabled": self.enabled,
            "effective": self.enabled and self._live_ok(),
            "dry_run": self.dry_run,
            "trade_types": self.effective_trade_types(),
            "own_trade_types": list(self.trade_types),
            "strategies": list(self.strategies),
            "min_confidence": round(self.min_confidence, 2),
            "min_swing_confidence": round(self.min_swing_confidence, 2),
            "min_reward_risk": round(self.min_reward_risk, 2),
            "max_auto_positions": self.max_auto_positions,
            "max_auto_trades_per_day": self.max_auto_trades_per_day,
            "max_per_strategy": self.max_per_strategy,
            "max_new_per_cycle": self.max_new_per_cycle,
            "cooldown_after_loss": self.cooldown_after_loss,
            "max_daily_loss_pct": round(self.max_daily_loss_pct, 2),
            "daily_loss_counts_open": self.daily_loss_counts_open,
            "open_losses": round(self._open_losses(), 2),
            "open_losses_note": self._open_loss_note,                # read by the line above
            "rolling_loss_pct": round(self.rolling_loss_pct, 2),
            "rolling_loss_sessions": self.rolling_loss_sessions,
            "rolling_stop": self.rolling_stopped,
            "rolling_stop_reason": self._rolling_stop_reason if self.rolling_stopped else "",
            "rolling_stop_day": self._rolling_stop_day,
            "rolling_from": self._rolling_from,
            "rearm_wait": self._rearm_wait(),
            "limit_ranges": self.limit_ranges(),
            "limit_notes": [*self._start_notes.values(), *self._limit_notes],
            "start_notes": list(self._start_notes.values()),
            "practice_note": self._practice_note(),
            "max_giveback_pct": round(self.max_giveback_pct, 1),
            "realized_today": round(self._realized_today(), 2),
            "realized_day_trades": round(self._realized_day, 2),      # read by the line above
            "peak_realized": round(self._best_today(), 2),            # the day trades' best today
            "daily_loss_stop": self.stopped_for_the_day,
            "daily_loss_reason": self._loss_stop_reason if self.stopped_for_the_day else "",
            "max_gross_exposure_pct": round(self.max_gross_exposure_pct, 1),
            "min_confirmations": self.min_confirmations,
            "confirm_on_new_candle": self.confirm_on_new_candle,
            "min_minutes_to_close": self.min_minutes_to_close,
            "skip_noise": list(self.skip_noise),
            "learned_skip_noise": self._learned_skips(),
            "noise_labels": NOISE_LABELS,
            "require_proven": self.require_proven,
            "proof_required": self.proof_required,          # what is in force: always True in Live
            "proof_forced": self.proof_required and not self.require_proven,
            "min_replay_trades": self.min_replay_trades,
            "min_replay_expectancy_r": self.min_replay_expectancy_r,
            "proof_p_value": self.proof_p_value,
            "skip_replay_losers": self.skip_replay_losers,
            "replay_loser_r": self.replay_loser_r,
            "replay_losers": losers,
            "model_mode": self.model_mode,
            "model_min_p": round(self.model_min_p, 2),
            "model": self._model_card(),
            "open_auto_positions": len(opens),
            "auto_trades_today": self._count_today,
            "sent_today": self._sent_today,
            "sent_ceiling": self.SENT_CEILING * self.max_auto_trades_per_day,
            "slots": self._slots_card(),
            "mode": getattr(self.engine, "mode", "paper"),
            "allow_live": bool(getattr(self.cfg, "allow_live", False)),
            "blocked_note": blocked,
            "headline": self._headline(opens, losers, blocked),
            "today": self._today_by_setup(),
        }

    # ---- the status strip under the dashboard's header ------------------- #
    #: a play whose price couldn't be read at the last look is asked about again after this long
    UNREAD_PRICE_S = 60.0
    #: the states Autopilot comes out of by itself later in the session - the ones the strip's text also
    #: says it trades at practice size, in a dry run, or skips the replay losers
    RESUMING = ("full", "closed", "kind-full", "late", "pacing", "taking")

    def _headline(self, opens: List[Dict[str, Any]], losers: List[Dict[str, str]], blocked: str) -> Dict[str, Any]:
        """What Autopilot is doing right now and why, in one line. The first state that holds wins: off;
        blocked (paper-only in Live); blind (no prices); stopped (the daily loss or give-back rule); done
        (the day's entries used); ceiling (the orders sent); full (every position taken); then, for each
        kind of trade it takes, closed (day trades wait for the open; on IBKR swing trades do too), kind-full
        (the kind's share of the day / swing split) or late (the last minutes before the close) - and while a
        kind is free, pacing
        (the per-cycle cap, with the seconds to the next entry) or taking. It only reads: status() runs on
        the web threads as well as the scan thread, which writes the counts and the entry times."""
        practice = not self.proof_required
        skipping = [row["strategy"] for row in losers]

        def line(state: str, text: str, wait: float = 0.0) -> Dict[str, Any]:
            if state in self.RESUMING:
                tried = list(self._tried.values())
                if tried:
                    text += f" · {len(tried)} tried and refused today, the last: {tried[-1]}"
                text += " · dry run: it places nothing" if self.dry_run else ""
                text += f" · unproven setups at practice size ({self._practice_note()})" if practice else ""
                text += (" · skipping the replay losers: " + ", ".join(skipping)) if skipping else ""
            return {"state": state, "text": text, "next_entry_in_s": math.ceil(wait), "practice": practice,
                    "skipping": skipping}

        if not self.enabled:
            return line("off", "Off - you click every entry; exits stay automatic")
        if blocked:
            return line("blocked", blocked)
        refused = getattr(self.engine, "prices_refused", None)
        blind = refused() if callable(refused) else ""
        if blind:
            return line("blind", "No entries: prices can't be read - " + blind)
        if self.rolling_stopped:
            return line("rolling-stop", "Stopped until you re-arm it: " + (
                self._rolling_stop_reason or "the several-session loss stop was reached"))
        if self.stopped_for_the_day:
            return line("stopped", "Stopped for the day: " + (self._loss_stop_reason or "the daily loss limit or "
                                                               "the give-back rule was reached"))
        waiting_on = self._rearm_wait()
        if waiting_on:
            return line("stopped", waiting_on[:1].upper() + waiting_on[1:])
        cap = self.max_auto_trades_per_day
        if self._count_today >= cap:
            back = self._sent_today - self._count_today
            return line("done", f"Done for today: {self._count_today} of the {cap} entries a day are used"
                        + (f" ({back} more bought nothing and gave their slots back)" if back > 0 else ""))
        if self._sent_today >= self.SENT_CEILING * cap:
            return line("ceiling", f"No more today: {self._sent_today} entry orders sent - {self.SENT_CEILING} times "
                        "the daily cap, counting the ones that bought nothing")
        if len(opens) >= self.max_auto_positions:
            return line("full", f"Full: {len(opens)} of {self.max_auto_positions} positions taken, open or being "
                        "entered - no new entry until one closes")
        waiting, free = [], []                  # (state, why) for each kind it can't take now; the kinds it can
        for tf in self.play_types():
            full = self._kind_full(tf, opens)
            if tf == DAY and not clock.is_market_open():
                waiting.append(("closed", "day trades wait for the open"))
            elif self._session_wait():
                waiting.append(("closed", "swing trades wait for the open - on IBKR no stop can act before it"))
            elif full:
                waiting.append(("kind-full", full))
            elif tf == DAY and self.min_minutes_to_close > 0 and clock.minutes_to_close() < self.min_minutes_to_close:
                waiting.append(("late", f"no new day trades in the last {self.min_minutes_to_close} minutes"))
            else:
                free.append(tf)
        why = "; ".join(w for _, w in waiting)
        if not free:
            if not waiting:
                return line("idle", ("Pairs only - the pair desk enters them; " if "PAIRS" in self.trade_types else "")
                            + "day and swing trades are switched off, in the Intraday / Swing filters or its own boxes")
            state = min((s for s, _ in waiting), key=("closed", "kind-full", "late").index)
            return line(state, why[:1].upper() + why[1:])
        spent = self._ticked_setups_spent(opens)
        if spent:
            return line("full", f"No new entry: {spent}")
        rest = f" · {why}" if why else ""
        wait = min(self._next_entry_in(tf) for tf in free)
        if wait > 0:
            n = self.max_new_per_cycle
            return line("pacing", f"Pacing: {n} new entr{'y' if n == 1 else 'ies'} per scan cycle{rest}", wait)
        kinds = " + ".join("day" if tf == DAY else "swing" for tf in free)
        return line("taking", f"Taking {kinds} trades - {len(opens)} of {self.max_auto_positions} positions, "
                    f"{self._count_today} of {cap} entries today{rest}")

    def _ticked_setups_spent(self, opens: List[Dict[str, Any]]) -> str:
        """Why none of the setups ticked under "Only these setups" can enter now: switched off in the Strategies
        panel, or at positions per setup. "" while one of them can, and when none is ticked."""
        scanned = getattr(getattr(self.engine, "scanner", None), "strategies", None)
        on = {s.key for s in scanned} if scanned else None
        why = []
        for key in self.strategies:
            held = sum(1 for t in opens if t.get("strategy") == key)
            if on is not None and key not in on:
                why.append(f"{key} is switched off in the Strategies panel")
            elif held >= self.max_per_strategy:
                why.append(f"{key} holds {held} of its {self.max_per_strategy} positions (positions per setup)")
            else:
                return ""
        return "; ".join(why)

    def _practice_note(self) -> str:
        """What practice size comes to, in the engine's words (ResearchOps.practice_note)."""
        note = getattr(self.engine, "practice_note", None)
        try:
            return str(note()) if callable(note) else "a quarter of the usual risk"
        except Exception:  # noqa: BLE001
            return "a quarter of the usual risk"

    def _today_by_setup(self) -> List[Dict[str, Any]]:
        """Today's closed trades on the account Autopilot trades on, by setup - taken by hand or by
        Autopilot: how many closed, how many won, their R and their P/L. Read with the realized P/L of the
        day, so once every REALIZED_CACHE_S."""
        self._realized_today()
        return list(self._tally)

    # ------------------------------------------------------------------ #
    def _open_auto_trades(self) -> Optional[List[Dict[str, Any]]]:
        """The open trades Autopilot entered, on the account orders go to: one opened in another IBKR account
        than the one connected (``other_account``) can't be closed from here, so it would hold its place for as
        long as that account is away. The ids it remembers cover this run; after a restart the trade's own
        record says who took it (``entry_context.by``) - otherwise every cap would start from nothing with its
        positions still open. Pair legs are the pair desk's. None when the trades can't be read: an empty list
        would count no positions and let every cap through, so consider() skips the pass instead (the status
        strip shows none)."""
        try:
            opens = self.engine.repo.open_trades()
        except Exception:  # noqa: BLE001
            log.debug("could not read the open trades", exc_info=True)
            return None
        venue = getattr(self.engine, "_venue", None)
        mine = []
        for t in opens:
            if (t.get("pair_id") or t.get("other_account")
                    or (venue is not None and (t.get("broker") or "paper") != venue)):
                continue
            taken_by = (t.get("entry_context") or {}).get("by") if isinstance(t.get("entry_context"), dict) else None
            if t["id"] in self._auto_trade_ids or t.get("play_id") in self._auto_play_ids or taken_by == "autopilot":
                mine.append(t)
        return mine

    def recognise_entries(self, play_ids: List[str]) -> None:
        """Entry orders an earlier run of the app left working, taken back after a restart: the ones
        Autopilot sent are its own again, so every cap counts them - a swing limit can rest all day."""
        for pid in play_ids:
            try:
                row = self.engine.repo.get_play(pid)
            except Exception:  # noqa: BLE001
                continue
            if row and row.get("decided_by") == "autopilot":
                self._auto_play_ids.add(pid)

    #: entry orders sent in a day, as a multiple of the day's entries, after which no more go out - the
    #: slots handed back by entries that bought nothing would otherwise let a broker refusing every order
    #: (they come back cancelled) or a run of entries timing out turn the cap into an order a minute
    SENT_CEILING = 2

    def entry_unfilled(self, play_id: str) -> bool:
        """An entry Autopilot sent ended with nothing bought - timed out, cancelled, refused: the day's
        slot it took comes back, once. The setup itself isn't offered again today (never chase). Called
        by the executor, from the order sync; says whether a slot came back."""
        self._roll_day()
        if not self._release(play_id):
            return False                        # not one it counted today, or already handed back
        self._auto_play_ids.discard(play_id)
        self._room_cache = None
        log.info("autopilot: the entry for %s bought nothing - its slot is back (%d/%d today)",
                 play_id, self._count_today, self.max_auto_trades_per_day)
        try:
            self._persist()
            self.publish_status()
        except Exception:  # noqa: BLE001
            log.debug("saving the handed-back slot failed", exc_info=True)
        return True

    def _reserve(self, play_id: str, kind: str) -> None:
        with self._count_lock:
            self._count_today += 1
            self._count_by_kind[kind] = int(self._count_by_kind.get(kind, 0)) + 1
            self._counted[play_id] = kind

    def _release(self, play_id: str) -> bool:
        with self._count_lock:
            kind = self._counted.pop(play_id, None)
            if kind is None:
                return False
            self._count_today = max(0, self._count_today - 1)
            left = int(self._count_by_kind.get(kind, 0)) - 1
            if left > 0:
                self._count_by_kind[kind] = left
            else:
                self._count_by_kind.pop(kind, None)
            return True

    def _working_auto_entries(self) -> List[Dict[str, Any]]:
        """Auto entries sent but not filled yet - they count against every cap."""
        return [w for w in self.engine.working_entries() if w["play_id"] in self._auto_play_ids]

    def _open_risk_dollars(self, trades: List[Dict[str, Any]], working: List[Dict[str, Any]]) -> float:
        """What Autopilot's ``working`` entries and open ``trades`` (both read by the caller - the entries first, and
        it skips the pass when the trades can't be read) stand to lose at the stops they opened with."""
        total = sum(w["risk"] for w in working)
        for t in trades:
            entry = t.get("entry_price") or 0.0
            stp = t.get("initial_stop_price") or t.get("stop_price") or 0.0
            qty = t.get("quantity") or 0.0
            if entry and stp and qty:
                total += abs(entry - stp) * qty
        return total

    #: why a pass took nothing when Autopilot's open trades couldn't be read, and while orders go to another account
    #: than the one read last
    UNREAD_POSITIONS = "positions could not be read - no entries until they can"
    UNREAD_ACCOUNT = "the account orders go to now hasn't been read yet - no entries until it has"

    def _skip_pass(self, plays: Iterable[Any], why: str) -> None:
        """Autopilot's own state couldn't be read: the rest of the pass is skipped rather than judged on
        nothing, and the plays not yet handled say why. Nothing is marked handled - the next pass tries again.
        The log warns once, when the reads start failing, not on every pass (a scan and every 15 s) while they
        go on failing; consider() logs when they work again."""
        if self._unread != why:
            self._unread = why
            log.warning("autopilot skipped the pass: %s", why)
        for p in plays:
            if p.id not in self._acted:
                self._refuse(p, "unread", why, passwide=True)

    def _note_refusal(self, p: Any, stage: str, reason: str) -> None:
        """A play that passed Autopilot's own checks and was refused at the engine's assessment or at the last look
        (approve_play: the check at the live quote, or an order that didn't go out). Logged, and kept on its play
        row with how it stood then - its confidence, reward:risk, confirmations and noise flags - since the play is
        not looked at again until a setting changes: the row is how a review finds out why a setup that passed
        every check never became a trade."""
        self._tried.pop(p.id, None)                   # the latest refusal comes last
        self._tried[p.id] = f"{p.symbol} - {reason}"
        log.info("autopilot refused %s %s (%s) at the %s: %s", p.side.value, p.symbol, p.strategy, stage, reason)
        note = {"at": clock.now_ny().isoformat(timespec="seconds"), "stage": stage, "reason": reason,
                "confidence": round(float(p.confidence), 3), "reward_risk": round(float(p.reward_risk), 2),
                "confirmations": int(p.confirmations), "noise": list(p.noise or [])}
        try:
            self.engine.repo.note_refusal(p, note)
        except Exception:  # noqa: BLE001
            log.debug("could not save why %s was refused", p.id, exc_info=True)

    # ------------------------------------------------------------------ #
    def consider(self, plays: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Called by the engine right after a scan publishes fresh plays.
        Returns the list of actions taken (for tests / logging)."""
        self._roll_day()
        if not self.enabled:
            return []
        if not self._live_ok():
            if self._blocked_note != "live":
                self._blocked_note = "live"
                self.bus.publish("autopilot.blocked", reason=self.status()["blocked_note"])
            return []
        refused = getattr(self.engine, "prices_refused", None)
        blind = refused() if callable(refused) else ""
        if blind:
            # the scans are reading nothing, so the board is stale, and no quote can be had for a last look
            if self._blocked_note != "blind":
                self._blocked_note = "blind"
                log.warning("autopilot is taking no entries: prices can't be read - %s", blind)
                self.bus.publish("autopilot.blocked", reason="No entries while prices can't be read: " + blind)
            for p in plays.values():
                if p.id not in self._acted:
                    self._refuse(p, "blind", "no entries while prices can't be read - " + blind, passwide=True)
            self._save_first_refusals()
            return []
        self._blocked_note = ""

        # nothing is judged on another account's figures: from here on the pass is this one's, and it ends the moment
        # orders go to another (a switch runs on a web thread, beside it)
        here = self._account_read()
        if here is None:
            self._skip_pass(plays.values(), self.UNREAD_ACCOUNT)
            self._save_first_refusals()
            return []
        # the account as sizing sees it - a trading-capital limit shrinks it
        equity = self._equity()
        actions: List[Dict[str, Any]] = []
        taken = 0                              # new entries opened this cycle

        # the several-session stop first: once reached it holds - across sessions and restarts - until the owner
        # re-arms Autopilot (rearm); nothing the results do afterwards lifts it
        gate = "rolling_stop"
        if self.rolling_stopped:
            stopped = self._rolling_stop_reason or "the several-session loss stop was reached"
        else:
            stopped = self._rearm_wait() or self.rolling_loss_reason(equity)
            if stopped and not self._rearm_wait() and self._account_read() == here:
                self._rolling_stop_reason = stopped
                self._rolling_stop_day = self._day
                self._persist()                    # a restart keeps it
                log.warning("autopilot stopped until it is re-armed: %s", stopped)
                self.bus.publish("autopilot.rolling_loss", reason=stopped, day=self._day)
        # once stopped for the day, stopped until the next session: a later win - a swing closed at a profit, a
        # trade booked late - doesn't reopen the day, and neither does moving a limit (configure)
        if not stopped:
            gate = "daily_stop"
            if self.stopped_for_the_day:
                stopped = self._loss_stop_reason or "the daily loss limit or the give-back rule was reached"
            else:
                stopped = self.daily_loss_reason(equity)
                if stopped and self._account_read() == here:
                    self._loss_stop_reason = stopped    # the reason first: the strip, on a web thread, reads the day
                    self._loss_stop_day = self._day
                    self._persist()                    # a restart keeps it
                    log.warning("autopilot stopped for the day: %s", stopped)
                    self.bus.publish("autopilot.daily_loss", reason=stopped, day=self._day)
        if self._account_read() != here:
            self._skip_pass(plays.values(), self.UNREAD_ACCOUNT)
            self._save_first_refusals()
            return []
        if stopped:
            for p in plays.values():
                if p.id not in self._acted:
                    self._refuse(p, gate, stopped, passwide=True)
            self._save_first_refusals()
            return []
        # the caps count what Autopilot holds: with its open trades unreadable they would count nothing and let
        # every entry through, so the pass is skipped - the next one reads them again
        if self._open_auto_trades() is None:
            self._skip_pass(plays.values(), self.UNREAD_POSITIONS)
            self._save_first_refusals()
            return []
        if self._unread:
            log.info("autopilot %s - entries resume", "can read its open trades again"
                     if self._unread == self.UNREAD_POSITIONS else "has read the account orders go to now")
            self._unread = ""

        # highest-conviction first; the records the checks read are read once for the pass
        self._pass_cache = (time.monotonic(), {}, [])
        ordered = sorted(plays.values(), key=lambda p: getattr(p, "score", 0.0), reverse=True)
        for i, p in enumerate(ordered):
            if p.id in self._acted:
                continue
            if time.monotonic() < self._ask_again.get(p.id, 0.0):
                continue
            if self._account_read() != here:
                self._skip_pass(ordered[i:], self.UNREAD_ACCOUNT)
                break
            wait = self._pace_wait(p.timeframe.value, taken)
            if wait is not None:
                self._refuse(p, "pacing", (f"{self.max_new_per_cycle} new entr{'y' if self.max_new_per_cycle == 1 else 'ies'} "
                                           "per scan cycle" + (f" - the next in {wait:.0f}s" if wait > 0 else "")),
                             passwide=True)
                continue
            failed = self._gate(p, equity)
            if failed is not None:
                self._refuse(p, *failed)
                continue

            # per-day + concurrency caps (re-checked every pass)
            if self._count_today >= self.max_auto_trades_per_day:
                self._refuse(p, "day_cap", f"daily auto-trade cap ({self.max_auto_trades_per_day}) reached")
                continue
            if self._sent_today >= self.SENT_CEILING * self.max_auto_trades_per_day:
                self._refuse(p, "sent_ceiling", (f"{self._sent_today} entry orders sent today - {self.SENT_CEILING} times "
                                                 "the daily cap, counting the ones that bought nothing; no more today"))
                continue
            # orders still working count too - read before the trades, so an entry the order sync books in between
            # counts twice rather than not at all
            working = self._working_auto_entries()
            mine = self._open_auto_trades()
            if mine is None:                          # the read failed part-way through the pass
                self._skip_pass(ordered[i:], self.UNREAD_POSITIONS)
                break
            opens = mine + working
            if len(opens) >= self.max_auto_positions:
                self._refuse(p, "positions_full", f"max concurrent auto positions ({self.max_auto_positions}) reached")
                continue
            full = self._kind_full(p.timeframe.value, opens)
            if full:
                self._refuse(p, "kind_full", full)
                continue
            same_strat = sum(1 for t in opens if t.get("strategy") == p.strategy)
            if same_strat >= self.max_per_strategy:
                self._refuse(p, "setup_cap", (f"already holding {same_strat} auto "
                                              f"'{p.strategy}' (max_per_strategy={self.max_per_strategy})"))
                continue

            # full engine assessment (session validity, PDT, sizing, arm, RR)
            try:
                pre = self.engine.assess_play(p.id)
            except Exception as e:  # noqa: BLE001
                self._refuse(p, "assessment", f"assess failed: {e}")
                continue
            if not pre.get("ok") or not pre.get("can_execute"):
                reason = "; ".join(pre.get("reasons", [])) or pre.get("reason") or "not executable"
                self._refuse(p, "open_risk" if pre.get("transient") else "assessment", reason)
                if pre.get("transient"):
                    # refused for nothing but a full open-risk ceiling, or something it couldn't read yet: room frees
                    # as trades close, so it is asked again on the next pass, like the open-risk check below
                    continue
                self._note_refusal(p, "assessment", reason)
                self.bus.publish("autopilot.skipped", play_id=p.id, symbol=p.symbol,
                                 strategy=p.strategy, reason=reason)
                self._acted.add(p.id)
                self._refused.add(p.id)               # a change of settings may make it executable
                continue

            est_risk = float(pre["order_preview"].get("est_risk", 0.0) or 0.0)
            if equity and self._open_risk_dollars(mine, working) + est_risk > \
                    equity * float(self.cfg.max_open_risk_pct) / 100.0:
                self._refuse(p, "open_risk", (f"would exceed {self.cfg.max_open_risk_pct:.0f}% aggregate open "
                                              f"auto-risk"))
                continue
            est_cost = float(pre["order_preview"].get("est_cost", 0.0) or 0.0)
            if equity and self.engine.gross_exposure() + est_cost > self.exposure_ceiling(equity):
                self._refuse(p, "exposure", (f"would put more than {self.max_gross_exposure_pct:.0f}% of the trading "
                                             "capital into positions"))
                continue

            self._acted.add(p.id)
            if self.dry_run:
                taken += 1
                self._entries_at.append(time.monotonic())
                actions.append({"play_id": p.id, "symbol": p.symbol, "action": "would_enter",
                                "qty": pre["order_preview"]["qty"], "risk": est_risk})
                self.bus.publish("autopilot.would_enter", play_id=p.id, symbol=p.symbol,
                                 strategy=p.strategy, side=p.side.value,
                                 qty=pre["order_preview"]["qty"], est_risk=est_risk,
                                 note="dry-run - no order placed")
                log.info("autopilot DRY-RUN would enter %s %s x%s (risk $%.0f)",
                         p.side.value, p.symbol, pre["order_preview"]["qty"], est_risk)
                continue

            # the slot is taken before the order goes out: the order sync can hear it ended - and hand the
            # slot back - before approve_play returns. Saved first, so a crash errs on a slot taken
            self._reserve(p.id, kind_of(p.timeframe.value))
            self._persist()
            self._sending_for = here
            try:
                out = self.engine.approve_play(p.id, operator="autopilot")
            except Exception:
                # the order may be out already: it keeps its slot and is Autopilot's to count
                self._sent_today += 1
                self._auto_play_ids.add(p.id)
                self._persist()
                raise
            finally:
                self._sending_for = None
            if out.get("account_changed"):
                self._release(p.id)                   # nothing went out, and nothing was decided for this account
                self._persist()
                self._acted.discard(p.id)
                self._skip_pass(ordered[i:], self.UNREAD_ACCOUNT)
                break
            # an entry the broker didn't answer in time (sent_unknown) may be working: counted like one sent, its slot
            # kept - the order syncs look for it, and hand the slot back if it never went out (entry_unfilled)
            if out.get("ok") or out.get("sent_unknown"):
                self._sent_today += 1
                taken += 1
                self._tried.pop(p.id, None)           # refused before for want of a price, and now sent
                self._entries_at.append(time.monotonic())
                self._auto_play_ids.add(p.id)
                tid = out.get("trade_id") or getattr(p, "trade_id", None)
                if tid:
                    self._auto_trade_ids.add(tid)
                self._persist()
                # what went out: the engine's last look re-sizes an entry it re-priced off the quote
                qty = out.get("qty", pre["order_preview"]["qty"])
                est_risk = float(out.get("est_risk", est_risk) or 0.0)
                actions.append({"play_id": p.id, "symbol": p.symbol, "action": "entered",
                                "trade_id": tid, "qty": qty, "risk": est_risk})
                self.bus.publish("autopilot.entered", play_id=p.id, symbol=p.symbol,
                                 strategy=p.strategy, side=p.side.value, trade_id=tid,
                                 qty=qty, est_risk=est_risk,
                                 confidence=round(p.confidence, 2),
                                 reward_risk=round(p.reward_risk, 2),
                                 count_today=self._count_today)
                log.warning("autopilot ENTERED %s %s x%s -> trade %s (risk $%.0f, %d/%d today)",
                            p.side.value, p.symbol, qty, tid,
                            est_risk, self._count_today, self.max_auto_trades_per_day)
            else:
                self._release(p.id)                   # nothing went out
                self._persist()
                self._refuse(p, "last_look", out.get("reason", "execution failed"))
                if out.get("transient"):
                    self._acted.discard(p.id)         # the broker was gone for a moment: asked again on the next pass
                    continue
                if out.get("unread"):                 # no price for a moment: asked again in a while, and noted once
                    self._acted.discard(p.id)
                    self._ask_again[p.id] = time.monotonic() + self.UNREAD_PRICE_S
                    if p.id not in self._tried:
                        self._note_refusal(p, "last look", self._last_reason[p.id])
                    continue
                self._refused.add(p.id)
                self._note_refusal(p, "last look", self._last_reason[p.id])
                self.bus.publish("autopilot.skipped", play_id=p.id, symbol=p.symbol,
                                 strategy=p.strategy, reason=self._last_reason[p.id])

        self._pass_cache = None
        self._save_first_refusals()
        return actions

    # ---- the first refusal of each play, each session ----------------------- #
    #: how long refusals wait before they are saved together when a pass brought no new one, and how many saves a
    #: play row that isn't in the log gets before its note is dropped (a play only the quick re-check saw)
    FIRST_SAVE_S, FIRST_TRIES = 60.0, 5

    def _refuse(self, p: Any, gate: str, reason: str, passwide: bool = False) -> None:
        """Autopilot isn't taking ``p`` on this pass: ``reason`` is what the dashboard shows for it (the last
        pass's), and the first refusal the play meets in a session is kept for its play row - a short ``gate``
        key, the reason and how the play stood - so every cap and check can be studied afterwards, not only the
        two stages _note_refusal keeps. ``passwide``: the refusal is the pass's, not the play's (a stop, the
        pacing, no prices) - the play's own checks are asked first, so a play that fails one is noted for that
        and not for a pause it happened to arrive in. A day trade not seen often enough in a row yet is waiting,
        not turned away - every one of them starts there - so its note stands only until another check, cap or stop
        refuses it; the note of a play that waits for the regular session (_session_wait) gives way the same."""
        self._last_reason[p.id] = reason
        if p.id in self._first_noted:
            return
        self._first_noted.add(p.id)
        try:
            if passwide:
                failed = self._play_gate(*self._facts(p), board=True)
                if failed is not None:
                    gate, reason = failed
            if gate in WAITING_GATES:
                self._first_noted.discard(p.id)            # the first refusal by anything else is still to be noted
                if p.id in self._first_waiting:
                    return
                self._first_waiting.add(p.id)
            self._first_tries.pop(p.id, None)              # a note of its own, with saves of its own
            self._first_pending[p.id] = {
                "at": clock.now_ny().isoformat(timespec="seconds"), "session": self._day, "gate": gate,
                "reason": reason, "confidence": round(float(p.confidence), 3),
                "reward_risk": round(float(p.reward_risk), 2), "confirmations": int(p.confirmations),
                "noise": list(p.noise or [])}
        except Exception:  # noqa: BLE001 - a note must never cost a pass
            log.debug("could not note the first refusal of %s", p.id, exc_info=True)

    def _save_first_refusals(self, force: bool = False) -> None:
        """Write the first refusals noted since the last save onto their play rows, together (one write for a
        pass, not one per play). A play no scan has logged yet has no row: its note waits, and is tried again
        for a few saves."""
        pending = self._first_pending
        save = getattr(getattr(self.engine, "repo", None), "note_first_refusals", None)
        if not pending or not callable(save):
            pending.clear()
            return
        now = time.monotonic()
        fresh = any(pid not in self._first_tries for pid in pending)
        if not (fresh or force) and now - getattr(self, "_first_saved_at", 0.0) < self.FIRST_SAVE_S:
            return
        self._first_saved_at = now
        try:
            saved = set(save(dict(pending)))
        except Exception:  # noqa: BLE001
            log.debug("could not save the first refusals", exc_info=True)
            saved = set()
        for pid in list(pending):
            tries = self._first_tries.get(pid, 0) + 1
            if pid in saved or tries >= self.FIRST_TRIES:
                pending.pop(pid, None)
                self._first_tries.pop(pid, None)
            else:
                self._first_tries[pid] = tries

    def _kind_full(self, timeframe: str, opens: List[Dict[str, Any]]) -> Optional[str]:
        """Why this kind of trade has no slot left under the day/swing split, if it hasn't: its share of
        the open positions, then of the day's entries."""
        kind, pct = kind_of(timeframe), self.day_share()
        positions, entries = self.kind_slots(self.max_auto_positions), self.kind_slots(self.max_auto_trades_per_day)
        if pct is None or positions is None or entries is None:
            return None
        name = "day" if kind == DAY else "swing"
        share = f"{pct:g}% / {100 - pct:g}% day / swing split of the trading capital"
        held = self._held_by_kind(opens)[kind]
        if held >= positions[kind]:
            return (f"{name} trades hold {held} of the {positions[kind]} positions the {share} gives them "
                    f"(of {self.max_auto_positions})")
        today = int(self._count_by_kind.get(kind, 0))
        if today >= entries[kind]:
            return (f"{name} trades have made {today} of the {entries[kind]} entries a day the {share} gives them "
                    f"(of {self.max_auto_trades_per_day})")
        return None

    def _pace_wait(self, timeframe: str, taken: int) -> Optional[float]:
        """Seconds until the per-cycle cap lets another entry through, or None when it does now. A
        cycle is a scan of the market - the engine says how long one lasts for this kind of trade
        (``entry_pace_seconds``: the fast cycle for a day trade, the regular cycle otherwise) - and
        not the 15-second re-check of the board, which would turn "one per cycle" into ten entries
        in three minutes, all the same bet on that moment. Without an engine that says, a cycle is
        one call."""
        window = self._pace_window(timeframe)
        if window <= 0:
            return 0.0 if taken >= self.max_new_per_cycle else None
        now = time.monotonic()
        self._entries_at = [at for at in self._entries_at if now - at < 3600.0]
        return self._next_entry_in(timeframe, window) or None

    def _pace_window(self, timeframe: str) -> float:
        pace = getattr(self.engine, "entry_pace_seconds", None)
        return float(pace(timeframe)) if callable(pace) else 0.0

    def _next_entry_in(self, timeframe: str, window: Optional[float] = None) -> float:
        """Seconds until the per-cycle cap lets the next entry of this kind through - 0 when it would now.
        It only reads the entry times: the status strip asks from the web threads while the scan thread
        appends to them, so dropping the old ones is left to _pace_wait, on the scan thread."""
        window = self._pace_window(timeframe) if window is None else window
        if window <= 0:
            return 0.0
        now, n = time.monotonic(), max(1, self.max_new_per_cycle)
        recent = sorted(at for at in list(self._entries_at) if now - at < window)
        if len(recent) < n:
            return 0.0
        return max(0.0, window - (now - recent[-n]))

    # ------------------------------------------------------------------ #
    #: how long the realized P/L of the day is kept before it is read again
    REALIZED_CACHE_S = 20.0

    def _realized_today(self) -> float:
        """Realized P/L of the trades closed this session on the account Autopilot trades on, by hand or by Autopilot -
        they drain the same account, and those of another IBKR account (``other_account``) don't. The same read tallies
        them by setup for the status strip (_today_by_setup); a pair's legs count in the P/L but not in the tally,
        where two legs with no stop of their own would read as two trades without an R. The day trades' part of the P/L
        is kept beside it (_realized_day), for the give-back rule."""
        here, mono = self._follow_account(), time.monotonic()
        if mono - self._realized[0] < self.REALIZED_CACHE_S:
            return self._realized[1]
        venue = here[0]
        total, day, by_setup, elsewhere = 0.0, 0.0, {}, False
        try:
            for t in self.engine.repo.trades_on(clock.session_date()):
                if t.get("status") != "CLOSED":
                    continue
                if t.get("other_account") or (venue and (t.get("broker") or "paper") != venue):
                    elsewhere = True
                    continue
                pl = float(t.get("realized_pl") or 0.0)
                total += pl
                if t.get("pair_id"):
                    continue
                if t.get("timeframe") == "INTRADAY":
                    day += pl
                row = by_setup.setdefault(t.get("strategy") or "?", {"closed": 0, "wins": 0, "r": 0.0, "pl": 0.0})
                row["closed"] += 1
                row["wins"] += int(pl > 0)
                row["r"] += float(t.get("r_multiple") or 0.0)
                row["pl"] += pl
        except Exception:  # noqa: BLE001
            # the figures read last stand, and their time isn't refreshed, so the next call reads again: a zero or
            # a part-sum would read as a day without its losses, and the daily stop is judged on these
            log.debug("could not read today's closed trades", exc_info=True)
            return self._realized[1]
        with self._figures_lock:
            ours = self._trading_account() == here
            if ours:
                self._claim_peak(ours=bool(by_setup) and not elsewhere)
                # the tally first: a reader on another thread that finds the fresh time finds the fresh tally too
                self._tally = [{"strategy": key, "closed": row["closed"], "wins": row["wins"], "r": round(row["r"], 2),
                                "pl": round(row["pl"], 2)}
                               for key, row in sorted(by_setup.items(), key=lambda kv: (-kv[1]["closed"], kv[0]))]
                self._realized_day = day
                self._realized = (mono, total)
        # orders went to another account while this was read: it is neither's, and the new one's trades are read
        return total if ours else self._realized_today()

    @property
    def stopped_for_the_day(self) -> bool:
        return bool(self._loss_stop_day) and self._loss_stop_day == self._day

    def _open_losses(self, fresh: bool = False) -> float:
        """What the open positions have lost today (engine.open_losses_usd: from the previous close for one carried
        over, from its entry for one opened since), as a positive number of dollars - 0 with the setting
        off, outside the regular session (a mark before the open or after the close is a thin quote, which
        nothing may act on), with an engine that can't say, or when the open trades can't be read (the pass that
        needs them is skipped then anyway: consider). What the engine couldn't measure as it should is kept beside
        it (_open_loss_note) and logged once. ``fresh``: read now - the daily stop asks this way, after
        the closed trades, so a position that has just closed is never counted on both sides; the status strip
        takes a reading up to OPEN_LOSS_CACHE_S old."""
        if not self.daily_loss_counts_open or not clock.is_market_open():
            self._open_loss_note = ""
            return 0.0
        here, mono = self._follow_account(), time.monotonic()
        if not fresh and mono - self._open_loss[0] < self.OPEN_LOSS_CACHE_S:
            return self._open_loss[1]
        losses = getattr(self.engine, "open_losses_usd", None)
        try:
            value = max(0.0, float(losses() or 0.0)) if callable(losses) else 0.0
        except Exception:  # noqa: BLE001
            log.debug("could not read the open losses", exc_info=True)
            value = 0.0
        self._open_loss_note = note = str(getattr(self.engine, "open_losses_note", "") or "")
        if note != self._open_loss_seen[0]:
            self._open_loss_seen = (note, mono)
        if note and note != self._open_loss_said and mono - self._open_loss_seen[1] >= self.OPEN_LOSS_NOTE_S:
            self._open_loss_said = note
            log.warning("autopilot's daily loss stop: %s", note)
        with self._figures_lock:
            if self._trading_account() == here:
                self._open_loss = (mono, value)
        return value

    #: seconds the open losses are kept for the status strip, which asks every second or so
    OPEN_LOSS_CACHE_S = 5.0
    #: seconds something must have gone unmeasured before the log says so: the account drops a stock it has just sold a
    #: moment before its record closes
    OPEN_LOSS_NOTE_S = 10.0

    #: how long the several sessions' realized P/L is kept before it is read again
    ROLLING_CACHE_S = 60.0

    def _realized_rolling(self) -> Optional[float]:
        """Realized P/L of the trades closed over the sessions the several-session stop counts, on the account
        Autopilot trades on (none of another IBKR account's), taken by hand or by Autopilot: the last
        ``rolling_loss_sessions`` sessions, today's included, and none before the session, or the moment, a re-arm set
        (_rolling_from, _rolling_since) - a trade without the time it closed counts. None when it can't be read at all
        - a failed read keeps the last figure read, like today's (_realized_today)."""
        here, mono = self._follow_account(), time.monotonic()
        if mono - self._rolling[0] < self.ROLLING_CACHE_S:
            return self._rolling[1]
        read = getattr(getattr(self.engine, "repo", None), "closed_trades_between", None)
        if not callable(read):
            return None
        today = clock.session_date()
        first = min(clock.last_n_sessions(today, max(1, int(self.rolling_loss_sessions))))
        if self._rolling_from:
            try:
                first = max(first, dt.date.fromisoformat(self._rolling_from))
            except ValueError:
                pass
        if first > today:
            return 0.0
        venue = here[0]
        try:
            since = self._rolling_since
            total = sum(float(t.get("realized_pl") or 0.0) for t in read(first, today)
                        if (not venue or (t.get("broker") or "paper") == venue) and not t.get("other_account")
                        and (since is None or (_moment(t.get("exit_time")) or since) >= since))
        except Exception:  # noqa: BLE001
            log.debug("could not read the last sessions' closed trades", exc_info=True)
            return self._rolling[1] if self._rolling[0] > float("-inf") else None
        with self._figures_lock:
            ours = self._trading_account() == here
            if ours:
                self._rolling = (mono, total)
        return total if ours else self._realized_rolling()          # another account since: its trades, read afresh

    def rolling_loss_reason(self, equity: float) -> Optional[str]:
        """Why the last sessions' results stop new entries until Autopilot is re-armed, if they do: the trades
        closed over the last ``rolling_loss_sessions`` sessions, today's included, have lost ``rolling_loss_pct``
        of equity. The daily stop starts every session clean, so a run of losing days, each inside its limit,
        would never stop anything. Closed trades only: a loss still open is the daily stop's to count, each day's
        part of it on that day (engine.open_losses_usd), and counts here once - whole, from its entry, in the session
        it closes. And a re-arm must not be undone at once by the same open positions that stopped it."""
        if equity <= 0 or self.rolling_loss_pct <= 0:
            return None
        realized = self._realized_rolling()
        if realized is None:
            return None
        limit = equity * self.rolling_loss_pct / 100.0
        if realized > -limit:
            return None
        n = int(self.rolling_loss_sessions)
        span = "this session" if n == 1 else f"the last {n} sessions"
        return (f"the trades closed over {span} have lost {-realized:,.0f} - past the limit of "
                f"{self.rolling_loss_pct:g}% of equity ({limit:,.0f}) over {span}. No entries until you re-arm "
                "Autopilot")

    def daily_loss_reason(self, equity: float) -> Optional[str]:
        """Why today's results stop new entries, if they do. Aziz's daily maximum loss - "live to
        trade another day" - and his give-back rule: he stops once he has lost 30% of what the
        morning made. Chan's version: cut exposure after losses, never add. The loss limit counts
        every trade closed today and, with ``daily_loss_counts_open``, what the open positions have lost
        today (engine.open_losses_usd - from the previous close for one carried over): a loss still open is a loss,
        and a day of trades all still open would otherwise read as a day without one. What couldn't be measured
        that way is said in the reason. The give-back rule counts only the day trades' realized
        gain - the morning's trading it is about. A swing position closed at a profit, by hand or at its
        target, would otherwise make most of the peak, and one ordinary day-trade loss would read as giving
        it back."""
        if equity <= 0:
            return None
        realized = self._realized_today()
        with self._figures_lock:
            day = self._realized_day               # read with it - and of the same account, as its best is
            whose = self._account_key(self._figures_of or self._trading_account())
            before = self._peaks.get(whose, 0.0)
            peak = self._peaks[whose] = max(before, day)
        if peak > before:
            self._persist()                        # a restart measures from it, however the app stopped
        if self.max_daily_loss_pct > 0:
            limit = equity * self.max_daily_loss_pct / 100.0
            open_losses = self._open_losses(fresh=True)    # read after the closed trades: never both sides of a close
            if open_losses > 0 and realized - open_losses <= -limit:
                closed = (f"today's closed trades have lost {-realized:,.0f}" if realized < 0
                          else f"today's closed trades have made {realized:,.0f}")
                note = self._open_loss_note                # an open loss that may not all be today's isn't called so
                return (f"{closed} and the open positions are down {open_losses:,.0f}{'' if note else ' today'} - "
                        f"together past the daily limit of {self.max_daily_loss_pct:g}% of equity ({limit:,.0f}) - "
                        "no more entries this session" + (f" ({note})" if note else ""))
            if realized <= -limit:
                return (f"today's closed trades have lost {-realized:,.0f}, past the daily limit of "
                        f"{self.max_daily_loss_pct:g}% of equity ({limit:,.0f}) - no more entries this session")
        if self.max_giveback_pct > 0 and peak >= equity * self.giveback_floor_pct / 100.0:
            kept = day / peak if peak else 1.0
            if kept <= 1.0 - self.max_giveback_pct / 100.0:
                return (f"today's day trades' realized gain has fallen from {peak:,.0f} to {day:,.0f}, giving back "
                        f"more than {self.max_giveback_pct:g}% of it - no more entries this session "
                        "(Aziz's give-back rule)")
        return None

    def _play_check(self, tf: str, confidence: float, reward_risk: float, kind: str, status: str,
                    noise: Iterable[str], confirmations: int, strategy: str, *, board: bool = False) -> Optional[str]:
        """Why Autopilot won't take a play, from the play itself and Autopilot's settings - None when it
        passes. The gate (_pre_gate) and the dashboard's badge (decorate_play) both ask here, so the reason
        a row shows is the gate's own words, not a second copy of the rules kept by hand. ``board``: for
        the dashboard's rows - the clock is left to the gate, like the other checks that change from pass
        to pass (the model, what is held, the cooling off), and reaches a row as the last pass's reason;
        the replayed records are read once for the whole board."""
        failed = self._play_gate(tf, confidence, reward_risk, kind, status, noise, confirmations, strategy, board=board)
        return failed[1] if failed else None

    def _play_gate(self, tf: str, confidence: float, reward_risk: float, kind: str, status: str,
                   noise: Iterable[str], confirmations: int, strategy: str, *,
                   board: bool = False) -> Optional[Tuple[str, str]]:
        """_play_check's answer with the check that gave it: (a short gate key, the reason) - the key is what a
        play's first refusal is saved under (_refuse), so refusals can be counted by gate."""
        if status != "PROPOSED":
            return "not_proposed", "not a fresh proposed play"
        if tf not in self.play_types():
            return "trade_type_off", (f"{'day' if tf == 'INTRADAY' else tf.lower()} trades are switched off - in the "
                                      "Intraday / Swing filters or in Autopilot's own boxes")
        if self.strategies and strategy not in self.strategies:
            return "setup_not_ticked", (f"not one of the setups Autopilot takes ({', '.join(self.strategies)}) - "
                                        "Autopilot settings")
        floor = self.confidence_floor(tf)
        if confidence < floor:
            return "confidence", f"confidence {confidence:.2f} < {floor:.2f}{'' if tf == 'INTRADAY' else ' (the swing floor)'}"
        if reward_risk < self.min_reward_risk:
            return "reward_risk", f"reward:risk {reward_risk:.2f} < {self.min_reward_risk:.2f}"
        if kind == "FUNDAMENTAL":
            return "valuation", "valuation plays are not day/swing entries - not auto-traded"
        skipped = self.skipped_noise()
        noisy = [n for n in noise if n in skipped]
        if noisy:
            return "noise", "noise: " + ", ".join(NOISE_LABELS.get(n, n) for n in noisy)
        if tf == "INTRADAY" and confirmations < self.min_confirmations:
            seen = "on {} of {} five-minute candles" if self.confirm_on_new_candle else "in {} of {} scans"
            return UNCONFIRMED, f"not confirmed yet - seen {seen.format(confirmations, self.min_confirmations)} in a row"
        if not board and tf == "INTRADAY" and self.min_minutes_to_close > 0:
            left = clock.minutes_to_close()
            if left < self.min_minutes_to_close:
                return "late", (f"{left:.0f} minutes to the close - a day trade needs {self.min_minutes_to_close} "
                                "(Aziz keeps the last half hour for closing, and the exit manager flattens before the bell)")
        unproven = self._unproven(strategy, board=board)
        if unproven:
            return "unproven", unproven
        loser = self._losing(strategy, tf, board)
        if loser:
            return "replay_loser", loser
        return None

    @staticmethod
    def _facts(p: Any) -> tuple:
        """What _play_check reads off a play, unrounded: a play row rounds reward:risk and confidence for
        show, so a 1.996 reads 2.00 there and would pass a 2.0 floor that the gate holds it to."""
        return (p.timeframe.value, p.confidence, p.reward_risk, p.kind.value,
                getattr(p.status, "value", str(p.status)), p.noise, p.confirmations, p.strategy)

    def _pre_gate(self, p: Any, equity: float) -> Optional[str]:
        """Cheap filters before we spend an engine assessment. Returns a reason
        string to skip, or None to proceed. The play's own checks come first (_play_check, which
        the dashboard's badge shares); the ones that change from pass to pass follow."""
        failed = self._gate(p, equity)
        return failed[1] if failed else None

    def _gate(self, p: Any, equity: float) -> Optional[Tuple[str, str]]:
        """_pre_gate's answer with the check that gave it: (a short gate key, the reason)."""
        failed = self._play_gate(*self._facts(p))
        if failed:
            return failed
        doubted = self.model_refusal(p)
        if doubted:
            return "model", doubted
        if self.cfg.require_catalyst and not any(t in ("catalyst", "gap") for t in (p.tags or [])):
            return "no_catalyst", "no catalyst tag (autopilot.require_catalyst is on)"
        # a check whose read fails refuses: passing it would take the play on a guess
        try:
            if self.engine.repo.get_open_trade_for_symbol(p.symbol):
                return "already_held", f"already holding {p.symbol}"
        except Exception:  # noqa: BLE001
            log.debug("could not read the open trade for %s", p.symbol, exc_info=True)
            return "unread", f"could not check whether {p.symbol} is already held - the open trades could not be read"
        if any(w["symbol"] == p.symbol for w in self.engine.working_entries()):
            return "entry_working", f"an entry order for {p.symbol} is still working"
        account = getattr(self.engine, "_account", None)
        pos = account.position(p.symbol) if account is not None else None
        if pos is not None and abs(pos.quantity) > 1e-9:
            return "account_holds", f"the account already holds {abs(pos.quantity):,.0f} {p.symbol} shares"
        # cooldown: a name that already stopped out today is not a re-entry -
        # going straight back in turns one loss into long<->short chop. It goes by the session the trade
        # closed in (trades_on lists the trades opened or closed today), not the one it opened in: a
        # position held overnight and stopped out this morning lost today too.
        if self.cooldown_after_loss:
            try:
                for t in self.engine.repo.trades_on(clock.session_date()):
                    if (t.get("symbol") == p.symbol and t.get("status") == "CLOSED"
                            and float(t.get("realized_pl") or 0.0) < 0):
                        return "cooloff", f"{p.symbol} already stopped out today - cooling off"
            except Exception:  # noqa: BLE001
                log.debug("could not read today's trades for the cooling off", exc_info=True)
                return "unread", (f"could not check whether {p.symbol} already stopped out today - today's trades "
                                  "could not be read")
        # last, so a play that fails a check of its own is refused for that; one that only waits is asked again at
        # the open rather than dropped for the day by an assessment before it
        waits = self._session_wait()
        return (SESSION_WAIT, waits) if waits else None

    def _session_wait(self) -> str:
        """Why Autopilot sends no entry at this hour, or "": orders go to IBKR and the regular session isn't open. A
        swing setup's limit order can fill before the open and after the close, but nothing acts on its stop then:
        IBKR's stop orders trigger in the regular session only, and the app sends it no exit outside that. A click
        can still send one - the order preview says so (order_builder.plan_order). The simulator works its stops in
        any session, so nothing waits there."""
        if clock.is_market_open() or not str(getattr(self.engine, "_venue", None) or "").startswith("ibkr"):
            return ""
        return ("no entries on IBKR outside the regular session - no stop can act there before 09:30, neither IBKR's "
                "own nor the app's")

    def exposure_ceiling(self, equity: float) -> float:
        """The most Autopilot lets the positions hold together, in US dollars: max_gross_exposure_pct of the trading
        capital - with margin, what the positions hold plus the broker's buying power; cash only, the account's
        value; or the set amount (engine.exposure_ceiling). The account's value when the engine can't say."""
        ceiling = getattr(self.engine, "exposure_ceiling", None)
        try:
            capacity = float(ceiling()) if callable(ceiling) else float(equity)
        except Exception:  # noqa: BLE001
            capacity = float(equity)
        return (capacity or float(equity)) * self.max_gross_exposure_pct / 100.0

    def model_refusal(self, p: Any) -> Optional[str]:
        """Why the learned model keeps Autopilot out of a play, if it does: only in gate or size
        mode, and only while the model's own walk-forward judgement calls it usable."""
        score = (getattr(p, "evidence", None) or {}).get("model") or {}
        if self.model_mode == "shadow" or not score.get("usable") or score.get("p") is None:
            return None
        if float(score["p"]) < self.model_min_p:
            return (f"the learned model gives plays like this {float(score['p']):.0%} to pay - under the "
                    f"{self.model_min_p:.0%} it is asked for")
        return None

    def _model_card(self) -> Optional[Dict[str, Any]]:
        card = getattr(self.engine, "model_card", None)
        try:
            return card() if callable(card) else None
        except Exception:  # noqa: BLE001
            return None

    def confidence_floor(self, timeframe: str) -> float:
        """The conviction a play must state: day trades use min_confidence; swing plays their own,
        lower floor - the swing setups state flat, modest confidences, and the replay's proof is
        what really vets them."""
        return self.min_confidence if timeframe == "INTRADAY" else self.min_swing_confidence

    def _equity(self) -> float:
        """The account's value as sizing sees it, which the loss stops are a % of - 0 when it isn't known."""
        sizing = getattr(self.engine, "sizing_account", None)
        acct = sizing() if callable(sizing) else getattr(self.engine, "_account", None)
        return float(getattr(acct, "equity", 0.0) or 0.0)

    def verdict(self, p: Any) -> str:
        """What Autopilot makes of a play, in words, for the dashboard's notes."""
        if not self.enabled:
            return "Autopilot is off"
        if p.id in self._acted:
            return "Autopilot has acted on it"
        gate = self._last_reason.get(p.id) or self._pre_gate(p, self._equity())
        return f"won't take it: {gate}" if gate else "passes its checks - it can take it on the next pass"

    @property
    def proof_required(self) -> bool:
        """With real money Autopilot only trades strategies the replay has proven - always. On paper
        it is the ``require_proven`` setting: practising unproven setups there costs nothing, and
        their trades are what the records and the learned model are built from."""
        return True if getattr(self.engine, "mode", "paper") == "live" else self.require_proven

    def _unproven(self, strategy: str, board: bool = False) -> Optional[str]:
        """Why a strategy's replayed record isn't good enough to auto-trade, if it isn't. ``board``: for the
        dashboard's rows, which share one read of each record (_board_record)."""
        if not self.proof_required:
            return None
        return self.proof_missing(strategy, self._board_record(strategy) if board else None)

    def _board_record(self, strategy: str) -> Dict[str, Any]:
        """A strategy's replayed record for the dashboard's rows: read once for a whole board of plays
        (ROOM_CACHE_S) and afresh after a change of settings or a new replay (settings_changed). The gate
        reads it afresh on every pass."""
        now = time.monotonic()
        cached = self._record_cache
        if cached is None or now - cached[0] > self.ROOM_CACHE_S:
            cached = (now, {})
            self._record_cache = cached
        if strategy not in cached[1]:
            cached[1][strategy] = self.engine.strategy_record(strategy) or {}
        return cached[1][strategy]

    def proof_missing(self, strategy: str, record: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """Why a strategy's replayed record doesn't prove it, whether or not Autopilot asks for proof.
        ``record``: one already read; otherwise it is read now."""
        record = (self.engine.strategy_record(strategy) if record is None else record) or {}
        trades = int(record.get("trades", 0))
        if trades < self.min_replay_trades:
            return (f"{strategy} isn't proven yet: the replay has {trades} of the {self.min_replay_trades} "
                    "trades it needs (Strategies -> Run replay)")
        if record["expectancy_r"] < self.min_replay_expectancy_r:
            return f"{strategy} averaged {record['expectancy_r']:+.2f}R over {trades} replayed trades"
        edge = record.get("edge_r")
        if edge is not None and edge < self.min_replay_expectancy_r:
            return (f"{strategy} averaged {edge:+.2f}R over {trades} replayed trades once the stocks' own drift is "
                    "taken out - being on the right side of the market isn't the setup's edge (Aronson)")
        p = record.get("p_adjusted")
        if self.proof_p_value > 0 and p is not None and p > self.proof_p_value:
            tried = int(record.get("setups_tested") or 1)
            return (f"{strategy}'s {record['expectancy_r']:+.2f}R could be luck: p = {p:.2f} once the {tried} setups "
                    f"tried are allowed for, and proof needs {self.proof_p_value:g} or less (Aronson's reality check)")
        share = record.get("cost_share")
        if share is not None and share > SPEED_LIMIT:
            return (f"costs take {share:.0%} of {strategy}'s pre-cost edge - Carver's speed limit is a third, "
                    "past which a rule is trading too fast for what it earns")
        held = record.get("out_of_sample")
        if held is not None:
            n = int(held.get("trades", 0))
            if n < self.MIN_HELD_OUT_TRADES:
                return (f"{strategy} isn't proven yet: {n} of its replayed trades fall in the held-out "
                        f"sessions and it needs {self.MIN_HELD_OUT_TRADES} there")
            if held["expectancy_r"] <= 0:
                return (f"{strategy} averaged {held['expectancy_r']:+.2f}R over the {n} trades in the "
                        "replay's held-out sessions - its record doesn't hold up out of sample")
        return None

    #: replayed trades a strategy needs in the held-out sessions (Chan: test out of sample)
    MIN_HELD_OUT_TRADES = 10

    def _losing(self, strategy: str, timeframe: str, board: bool) -> Optional[str]:
        """replay_loser, on records read once: for a board of rows (_board_record), or for the pass of
        consider() under way - otherwise read now."""
        if self.skip_replay_losers == "off" or self.proof_required:
            return None                         # asked before anything is read
        if board:
            return self.replay_loser(strategy, timeframe, self._board_record(strategy))
        cached = self._pass_cache
        if cached is None or time.monotonic() - cached[0] > self.ROOM_CACHE_S:
            return self.replay_loser(strategy, timeframe)
        if strategy not in cached[1]:
            cached[1][strategy] = self.engine.strategy_record(strategy) or {}
        if not cached[2]:
            cached[2].append(self._live_stats())
        return self.replay_loser(strategy, timeframe, cached[1][strategy], cached[2][0])

    def replay_loser(self, strategy: str, timeframe: str, record: Optional[Dict[str, Any]] = None,
                     live: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """Why a setup is skipped as a loser, if it is. Only while proof isn't asked for - on paper with
        require_proven off, where unproven setups are practised; proof_missing is stricter anyway. Not
        proven is one thing, evidence that it loses another: its replayed record the way Autopilot takes
        it averages -replay_loser_r (-0.05R) a trade or worse over min_replay_trades, and its held-out
        sessions say the same over MIN_HELD_OUT_TRADES - or its own closed trades (live_stats) average
        DRIFT_R or worse over MIN_LIVE. The records are read afresh, so a replay that recovers lifts it by
        itself. ``skip_replay_losers`` says which plays it covers: day trades by default - in the replay,
        skipping the swing losers left the kept swing trades no better."""
        scope = self.skip_replay_losers
        if scope == "off" or self.proof_required or (scope == "day" and kind_of(timeframe) != DAY):
            return None
        record = (self.engine.strategy_record(strategy) if record is None else record) or {}
        bar = -abs(self.replay_loser_r)
        trades, held = int(record.get("trades", 0)), record.get("out_of_sample") or {}
        n = int(held.get("trades", 0))
        if (trades >= self.min_replay_trades and n >= self.MIN_HELD_OUT_TRADES
                and float(record.get("expectancy_r", 0.0)) <= bar and float(held.get("expectancy_r", 0.0)) <= bar):
            return (f"{strategy} loses in the replay the way Autopilot takes it: {float(record['expectancy_r']):+.2f}R "
                    f"a trade over {trades} trades, {float(held['expectancy_r']):+.2f}R over the {n} in the held-out "
                    "sessions - skipped while that holds (Autopilot settings: skip replay losers)")
        real = ((self._live_stats() if live is None else live) or {}).get(strategy) or {}
        m = int(real.get("trades", 0))
        if m >= MIN_LIVE and float(real.get("expectancy_r", 0.0)) <= -DRIFT_R:
            # live_stats counts the in-app simulator's trades as well as the broker's - said so
            return (f"{strategy} is losing in the app's own trades (the simulator's and the broker's, over the recent "
                    f"sessions): {float(real['expectancy_r']):+.2f}R a trade over its last {m} - skipped while that "
                    "holds (Autopilot settings: skip replay losers)")
        return None

    def replay_losers(self) -> List[Dict[str, str]]:
        """The setups replay_loser skips right now - for the settings, and kept with each trade taken."""
        out: List[Dict[str, str]] = []
        if self.skip_replay_losers == "off" or self.proof_required:
            return out
        live = self._live_stats()
        for s in getattr(getattr(self.engine, "scanner", None), "strategies", None) or []:
            try:
                why = self.replay_loser(s.key, getattr(s.timeframe, "value", s.timeframe), live=live)
            except Exception:  # noqa: BLE001
                continue
            if why:
                out.append({"strategy": s.key, "why": why})
        return out

    def _live_stats(self) -> Dict[str, Any]:
        stats = getattr(self.engine, "live_stats", None)
        try:
            return stats() if callable(stats) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _learned_skips(self) -> List[str]:
        """The checks from the books' statistics that the replay shows are worth skipping."""
        learned = getattr(self.engine, "learned_skips", None)
        try:
            return [c for c in learned() if c not in self.skip_noise] if callable(learned) else []
        except Exception:  # noqa: BLE001
            return []

    def skipped_noise(self) -> List[str]:
        """Every noise flag Autopilot won't trade: the ones chosen, and the ones the replay taught it."""
        return list(self.skip_noise) + self._learned_skips()

    # ------------------------------------------------------------------ #
    def decorate_play(self, row: Dict[str, Any], play: Any = None) -> Dict[str, Any]:
        """Tag a play row so the dashboard can show a '🤖 auto' badge - and, on a play Autopilot won't
        take, why not, in the gate's own words. ``play``: the Play the row was made from, when the caller
        has it - its numbers are the gate's, where the row's are rounded."""
        pid = row.get("id")
        why_not = self._why_not(row, play)
        # a play the engine's assessment refused waits for no cap: the refusal, in reason, is why
        waiting = (self._waiting_for(str(row.get("timeframe") or ""), str(row.get("strategy") or ""))
                   if why_not is None and pid not in self._refused else None)
        row["autopilot"] = {
            "eligible": why_not is None,
            # the first of Autopilot's checks the play fails (_play_check) - None when it passes them all
            "why_not": why_not,
            # it passes Autopilot's checks, but a cap has no room for it right now, or it waits for the open
            "waiting": waiting,
            "acted": pid in self._acted,
            # it tried the play and the engine's assessment or the order was refused (autopilot.skipped) -
            # not tried again today unless a setting changes; the reason below says why
            "skipped": pid in self._refused,
            # what the last pass said - the checks that change from pass to pass reach the row here
            "reason": self._last_reason.get(pid, ""),
        }
        return row

    def _why_not(self, row: Dict[str, Any], play: Any = None) -> Optional[str]:
        """Why Autopilot won't take a play row, if it won't: switched off, stopped for the day - which
        consider() says before any play is looked at - or the play's own checks."""
        if not self.enabled:
            return "Autopilot is off"
        if not self._live_ok():
            return "Autopilot is paper-only until autopilot.allow_live is set in config/config.yaml"
        if self.rolling_stopped:
            return "stopped until you re-arm it - the several-session loss stop was reached"
        if self.stopped_for_the_day:
            return "stopped for the day - the daily loss limit or the give-back rule was reached"
        if self._rearm_wait():
            return self._rearm_wait()
        if play is not None:
            return self._play_check(*self._facts(play), board=True)
        return self._play_check(str(row.get("timeframe") or ""), float(row.get("confidence", 0)),
                                float(row.get("reward_risk", 0)), str(row.get("kind") or ""),
                                str(row.get("status") or ""), row.get("noise") or [],
                                int(row.get("confirmations", 1)), str(row.get("strategy") or ""), board=True)

    #: seconds the caps are read once for a whole board of plays
    ROOM_CACHE_S = 2.0

    def _waiting_for(self, timeframe: str, strategy: str) -> Optional[str]:
        """Which cap keeps Autopilot from taking a play that passes its checks, right now: the day's
        entries, the open positions, the day / swing slots, the setup's own - or the hour, on IBKR
        (_session_wait). None when there is room."""
        if self._session_wait():
            return self._session_wait()
        now = time.monotonic()
        cached = getattr(self, "_room_cache", None)
        if cached is None or now - cached[0] > self.ROOM_CACHE_S:
            opens = (self._open_auto_trades() or []) + self._working_auto_entries()
            cached = (now, opens)
            self._room_cache = cached
        opens = cached[1]
        if self._count_today >= self.max_auto_trades_per_day:
            return f"the day's {self.max_auto_trades_per_day} auto entries are used"
        if self._sent_today >= self.SENT_CEILING * self.max_auto_trades_per_day:
            return (f"{self._sent_today} entry orders sent today, counting the ones that bought nothing - "
                    f"{self.SENT_CEILING} times the daily cap")
        if len(opens) >= self.max_auto_positions:
            return f"all {self.max_auto_positions} auto positions are taken"
        full = self._kind_full(timeframe, opens)
        if full:
            return full
        same = sum(1 for t in opens if t.get("strategy") == strategy)
        if same >= self.max_per_strategy:
            return f"already holding {same} of this setup (max {self.max_per_strategy})"
        return None
