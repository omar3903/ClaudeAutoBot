"""Daily candles for the whole universe, kept on disk and topped up incrementally.

A stock's past daily bars change only when it splits, so each symbol is downloaded
in full once (a year of history) and afterwards only the sessions it's missing - one
small request per symbol per trading day, and none when it's already current. IBKR
restates every earlier price and volume at a split; each top-up overlaps what is stored,
which shows it, and the stored sessions are put on the new scale (joined).
Only completed sessions are stored; today's partial bar is built from intraday
candles when a strategy needs it.

Only recently used frames stay in memory; for the rest just the date of the
last stored session is remembered.
"""

from __future__ import annotations

import datetime as dt
import logging
import pickle
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Dict, Iterable, Optional

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

FULL_HISTORY = "1 Y"
KEEP_SESSIONS = 300           # enough for a 200-day average and a 52-week range
_FRAMES_IN_MEMORY = 800       # the hot list, the buffers and the swing leaders
#: after this many days away the whole year is asked for again: a request costs the same whatever it covers
_ANEW_DAYS = 30
_PRICES = ["open", "high", "low", "close"]
#: a stock symbol as IBKR writes it ("AAA", "BBB B"). Only these name a candle file: a symbol can
#: come from outside data (an insider filing), and one holding a drive letter or backslashes would
#: point the read at a file elsewhere - and reading a pickle runs whatever code it carries.
_SYMBOL = re.compile(r"[A-Z0-9]{1,6}( [A-Z0-9]{1,3})?")


def symbol_path(directory: Path, symbol: str, suffix: str) -> Path:
    """The file in ``directory`` named after ``symbol`` ("BBB B" -> BBB_B.pkl). Raises ValueError
    for anything that isn't a stock symbol, so it gets no file. The check is on the text alone:
    resolving the path to compare folders would itself open a network path on Windows."""
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
        raise ValueError(f"not a stock symbol: {symbol!r}")
    return directory / f"{symbol.replace(' ', '_')}{suffix}"


def rescaled(frame: pd.DataFrame, factor) -> pd.DataFrame:
    """Candles with every price times ``factor`` (one number, or one per candle) and the volume divided by it."""
    out = frame.copy()
    out[_PRICES] = out[_PRICES].mul(factor, axis=0)
    out["volume"] = out["volume"] / factor
    return out


def joined(old: Optional[pd.DataFrame], new: pd.DataFrame) -> pd.DataFrame:
    """The ``old`` daily candles with the ``new`` ones added; the new one counts where both have a session.
    When the first two sessions they share have closes apart by the same factor, the stock has split since
    the old ones were downloaded, and the sessions before those are put on the new scale."""
    if old is None:
        old = new.iloc[:0]
    both = old.index.intersection(new.index)[:2]
    ratio = (new.loc[both, "close"] / old.loc[both, "close"]).to_numpy(dtype=float)
    if (len(both) == 2 and np.isfinite(ratio).all() and (ratio > 0).all()
            and abs(np.log(ratio[0])) > 0.04 and abs(np.log(ratio[1] / ratio[0])) < 0.02):
        old = rescaled(old, float(ratio.mean()))
    added = pd.concat([old, new]) if len(old) else new
    return added[~added.index.duplicated(keep="last")].sort_index()


class DailyBarStore:
    def __init__(self, directory: Path, keep_sessions: int = KEEP_SESSIONS, full_history: str = FULL_HISTORY) -> None:
        """``keep_sessions`` / ``full_history``: how much of each stock is kept and asked for the
        first time. The live store keeps a year of every listing; the research store beside it
        (data/research/daily) keeps several years of the stocks the replay runs on."""
        self.directory = directory
        self.keep_sessions = int(keep_sessions)
        self.full_history = str(full_history)
        self._frames: "OrderedDict[str, pd.DataFrame]" = OrderedDict()
        self._last: Dict[str, Optional[dt.date]] = {}
        self._lock = threading.Lock()

    def frame(self, symbol: str) -> Optional[pd.DataFrame]:
        with self._lock:
            if symbol in self._frames:
                self._frames.move_to_end(symbol)
                return self._frames[symbol]
        try:
            frame = _on_session_dates(pd.read_pickle(self._path(symbol)))
        except (OSError, ValueError, EOFError, pickle.UnpicklingError):
            self._last[symbol] = None
            return None
        self._remember(symbol, frame)
        return frame

    def frames(self, symbols: Iterable[str]) -> Dict[str, pd.DataFrame]:
        return {s: f for s in symbols if (f := self.frame(s)) is not None and len(f)}

    def last_session(self, symbol: str) -> Optional[dt.date]:
        if symbol not in self._last:
            self.frame(symbol)
        return self._last.get(symbol)

    def duration_needed(self, symbol: str, through: dt.date) -> Optional[str]:
        """The IBKR duration that brings ``symbol`` up to ``through``, or None if it's current."""
        last = self.last_session(symbol)
        if last is None:
            return self.full_history
        if last >= through:
            return None
        gap_days = (through - last).days
        return self.full_history if gap_days > _ANEW_DAYS else f"{gap_days + 3} D"

    def merge(self, symbol: str, bars: pd.DataFrame, through: dt.date) -> pd.DataFrame:
        """Add freshly downloaded bars (dropping any session after ``through``) and save."""
        new = bars[bars.index.date <= through]
        combined = joined(self.frame(symbol), new).tail(self.keep_sessions)
        try:
            path = self._path(symbol)
        except ValueError:
            return combined                       # not a stock symbol: nothing saved, the download goes on
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        combined.to_pickle(tmp)
        tmp.replace(path)
        self._remember(symbol, combined)
        return combined

    def _remember(self, symbol: str, frame: pd.DataFrame) -> None:
        with self._lock:
            self._frames[symbol] = frame
            self._frames.move_to_end(symbol)
            while len(self._frames) > _FRAMES_IN_MEMORY:
                self._frames.popitem(last=False)
            self._last[symbol] = frame.index[-1].date() if len(frame) else None

    def _path(self, symbol: str) -> Path:
        return symbol_path(self.directory, symbol, ".pkl")


def _on_session_dates(frame: pd.DataFrame) -> pd.DataFrame:
    """Candles saved before daily bar dates were read correctly sit at 8 pm New
    York time the evening before their session; put them back on the session."""
    index = frame.index
    if not len(index) or (index.hour == 0).all():
        return frame
    fixed = frame.copy()
    fixed.index = index.tz_convert("UTC").normalize().tz_localize(None).tz_localize(index.tz)
    return fixed
