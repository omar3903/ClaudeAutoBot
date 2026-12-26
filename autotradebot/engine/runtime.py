"""The dashboard's remembered choices (``data/runtime.json``).

Mode, paper platform, filters, strategies, trading capital, scan settings,
Autopilot and an unfinished quit are saved here whenever they change, and win
over config.yaml on the next start. A value that makes no sense falls back to its
default rather than stopping the app. A file that can't be read at all is not
passed over: the copy kept beside it (``runtime.json.bak``) is used instead and
the log says so. With no copy either, or when the file was deleted, the app starts
on config.yaml's settings with Autopilot off.
"""

from __future__ import annotations

import json
import logging
import math
import shutil
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple

from ..scanner.filters import TradeFilters
from ..strategies.registry import REGISTRY

log = logging.getLogger(__name__)


class RuntimeFile:
    #: another program (a backup, a sync) can hold the file for a moment: how often it is tried, and how far apart
    READ_TRIES = 3
    READ_WAIT_S = 0.2

    def __init__(self, path: Path) -> None:
        self.path = path
        self.backup = path.with_name(path.name + ".bak")
        #: there were saved settings and the last read came back without them
        self.lost = False

    def read(self) -> Dict[str, Any]:
        """The saved settings; {} when nothing was ever saved. A file that can't be read is kept aside under
        another name - the next save would write over it - and its copy is read in its place."""
        self.lost = False
        found, why = self._load(self.path)
        if found is not None:
            return found
        if not why:
            if self.backup.exists():                     # deleted, to start over or by mistake: either way, said
                self.lost = True
                log.warning("your saved settings (%s) are gone. The app starts on config.yaml's settings with "
                            "Autopilot off - check them before you switch it on%s", self.path,
                            self._set_aside(self.backup, "The last ones saved are"))
            return {}
        aside = self._set_aside(self.path, "The unreadable file is")
        found, _ = self._load(self.backup)
        if found is not None:
            log.error("your saved settings (%s) could not be read: %s. The copy saved with them is used instead%s",
                      self.path, why, aside)
            return found
        self.lost = True
        log.error("your saved settings (%s) could not be read: %s, and there is no readable copy. The app starts on "
                  "config.yaml's settings with Autopilot off - check them before you switch it on%s", self.path, why,
                  aside)
        return {}

    def _load(self, path: Path) -> Tuple[Optional[Dict[str, Any]], str]:
        """The settings in ``path``, or None and why not ("" when there is no such file)."""
        why = ""
        for attempt in range(self.READ_TRIES):
            if attempt:
                time.sleep(self.READ_WAIT_S)
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None, ""
            except OSError as e:
                why = str(e)                             # held by another program: tried again
                continue
            except ValueError as e:
                return None, f"not valid JSON ({e})"
            return (data, "") if isinstance(data, dict) else (None, "it holds no settings")
        return None, why

    def _set_aside(self, path: Path, what: str) -> str:
        """Copy ``path`` to a name no save writes over. What to add to the message about it."""
        kept = self.path.with_name(f"{self.path.stem}-kept-{time.strftime('%Y%m%d-%H%M%S')}.json")
        try:
            shutil.copy2(path, kept)
        except OSError:
            return ""
        return f". {what} kept as {kept.name}"

    def write(self, payload: Dict[str, Any]) -> None:
        text = json.dumps(payload, indent=2)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            for path in (self.path, self.backup):
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(text, encoding="utf-8")
                tmp.replace(path)
        except OSError:
            log.warning("could not save %s", self.path, exc_info=True)


def load_filters(saved: Any, default_sectors: Iterable[str]) -> TradeFilters:
    f = saved if isinstance(saved, dict) else {}
    sectors = f.get("sectors", list(default_sectors))
    try:
        return TradeFilters.build(f.get("sides"), f.get("timeframes"), sectors)
    except ValueError:
        return TradeFilters.build(sectors=sectors)


def load_strategy_overrides(saved: Any) -> Dict[str, Dict[str, Any]]:
    """Only known setups, and only an on/off flag and a numeric weight."""
    out: Dict[str, Dict[str, Any]] = {}
    for key, override in (saved.items() if isinstance(saved, dict) else ()):
        if key not in REGISTRY or not isinstance(override, dict):
            continue
        clean: Dict[str, Any] = {}
        if isinstance(override.get("enabled"), bool):
            clean["enabled"] = override["enabled"]
        if isinstance(override.get("weight"), (int, float)):
            clean["weight"] = float(override["weight"])
        if clean:
            out[key] = clean
    return out


def load_day_trade_pct(saved: Any, default: float) -> float:
    """The part of the trading capital day trades may hold, in percent (see engine/capital.py)."""
    value = saved.get("day_pct") if isinstance(saved, dict) else None
    ok = isinstance(value, (int, float)) and math.isfinite(value) and 0 <= value <= 100
    return float(value) if ok else float(default)


def load_size_factor(saved: Any, default: float = 1.0) -> float:
    """The position size factor, 0-5: every position is the usual size times this (engine/capital.py)."""
    value = saved.get("factor") if isinstance(saved, dict) else None
    ok = (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
          and 0 <= value <= 5)
    return float(value) if ok else float(default)


def load_position_pct(saved: Any) -> Optional[float]:
    """The most one position may hold (% of the account's value, 1-100) set on the dashboard, or None: config.yaml's."""
    value = saved.get("max_position_pct") if isinstance(saved, dict) else None
    ok = (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
          and 1 <= value <= 100)
    return float(value) if ok else None


def load_capital_mode(saved: Any) -> Dict[str, str]:
    """What the whole account means, per venue: "margin" (its buying power) or "cash" (only the money in it)."""
    return {str(venue): str(mode) for venue, mode in (saved.items() if isinstance(saved, dict) else ())
            if mode in ("margin", "cash")}


def load_capital(saved: Any) -> Dict[str, float]:
    """Trading capital per venue - positive, finite amounts only."""
    return {str(venue): float(amount)
            for venue, amount in (saved.items() if isinstance(saved, dict) else ())
            if isinstance(amount, (int, float)) and math.isfinite(amount) and amount > 0}
