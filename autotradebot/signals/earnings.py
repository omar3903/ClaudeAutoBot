"""When companies reported earnings, from the filings they made with SEC.

A company's SEC submissions file lists its recent filings and the moment SEC accepted each
one. An 8-K carrying item 2.02 ("Results of Operations and Financial Condition") is the
earnings release, and its acceptance time is when the market could first have known. The
post-earnings drift setup (strategies/statistical.py) reads it live from the signal book;
the replay reads the history kept here, one file per stock, refreshed at most once a day.

SEC's file doesn't always mark that time truly (signals/accepted.py), so it is read through
:class:`AcceptanceTimes`. A time kept from an earlier day that is one of today's read on the
other clock gives way when it is the likelier mistake of the two; where SEC's list may be the
one that is wrong today, both are kept, as they always were.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence

from ..data.sec_edgar import sec_ticker
from ..util import clock
from .accepted import FILE_ONLY, AcceptanceTimes, superseded
from .edgar import SUBMISSIONS_URL

log = logging.getLogger(__name__)

EARNINGS_ITEM = "2.02"


def earnings_readings(submissions: Mapping, times: Optional[AcceptanceTimes] = None) -> Dict[str, bool]:
    """When SEC accepted each of a company's recent earnings releases, as UTC ISO times, each with whether it
    is settled. ``times`` reads them (signals/accepted.py) - without it, from the file alone."""
    items = ((submissions.get("filings") or {}).get("recent") or {}).get("items") or []

    def earnings(i: int) -> bool:
        return i < len(items) and EARNINGS_ITEM in {c.strip() for c in str(items[i] or "").split(",")}

    out: Dict[str, bool] = {}
    for reading in (times or FILE_ONLY).readings(submissions, keep=earnings).values():
        stamp = reading.at.isoformat()
        out[stamp] = reading.settled or out.get(stamp, False)
    return dict(sorted(out.items()))


def earnings_times(submissions: Mapping, times: Optional[AcceptanceTimes] = None) -> List[str]:
    """The times alone."""
    return list(earnings_readings(submissions, times))


def merged(fresh: Mapping[str, bool], known: Sequence[str]) -> List[str]:
    """Today's reading of SEC's list - each time with whether it is settled - and the older reports that fell
    off it. A kept time that is one of today's read on the other clock is what SEC's list said on an earlier
    day, and one of the two is wrong: the kept one is left out where it is the likelier mistake
    (accepted.superseded) and stays beside today's where it may be the right one."""
    wrong = {old.isoformat() for stamp, settled in fresh.items()
             for old in superseded(dt.datetime.fromisoformat(stamp), settled)}
    return sorted(set(fresh) | (set(known) - wrong))


class EarningsCalendar:
    def __init__(self, directory: Path, fetch_json: Callable[[str], dict],
                 ciks: Callable[[], Mapping[str, int]], times: Optional[AcceptanceTimes] = None) -> None:
        self.directory = directory
        self._fetch = fetch_json
        self._ciks = ciks
        self._times = times

    def times(self, symbols: Sequence[str], today: Optional[dt.date] = None) -> Dict[str, List[str]]:
        """Each stock's earnings acceptance times: from disk when read today, else from SEC.
        Older reports that fell off SEC's recent list are kept; a time SEC has since put right
        gives way to the right one (:func:`merged`)."""
        today = today or clock.session_date()
        ciks: Optional[Mapping[str, int]] = None
        out: Dict[str, List[str]] = {}
        for symbol in symbols:
            cached = self._read(symbol) or {}
            known = list(cached.get("accepted", []))
            if cached.get("fetched") == today.isoformat():
                out[symbol] = known
                continue
            if ciks is None:
                ciks = self._ciks() or {}
            cik = ciks.get(sec_ticker(symbol))
            if not cik:
                out[symbol] = known
                continue
            try:
                fresh = earnings_readings(self._fetch(SUBMISSIONS_URL.format(cik=cik)), self._times)
            except Exception as e:  # noqa: BLE001
                log.debug("SEC submissions for %s: %s", symbol, e)
                out[symbol] = known
                continue
            out[symbol] = merged(fresh, known)
            self._write(symbol, {"fetched": today.isoformat(), "accepted": out[symbol]})
        return out

    def _path(self, symbol: str) -> Path:
        return self.directory / f"{symbol.replace(' ', '_')}.json"

    def _read(self, symbol: str) -> Optional[dict]:
        try:
            return json.loads(self._path(symbol).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _write(self, symbol: str, data: dict) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._path(symbol).write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            log.debug("could not save %s's earnings dates", symbol, exc_info=True)
