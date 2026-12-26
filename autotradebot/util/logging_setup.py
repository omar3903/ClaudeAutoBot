from __future__ import annotations

import logging
import logging.handlers
import re
import sys
import threading
import time
from typing import Callable, Dict, List, Tuple

from ..config import LOG_DIR
from ..secrets_store import mask

_CONFIGURED = False

#: an IBKR account id: U1234567 is a live account, DU1234567 a paper one (F/DF an advisor's, I/DI a broker's);
#: some carry one more letter before the digits (DUT123456)
_ACCOUNT_ID = re.compile(r"\bD?[UFI][A-Z]?\d{5,9}\b")


class _MaskedFormatter(logging.Formatter):
    """Writes every IBKR account id in a line masked (…4567), its traceback included. ib_async's own
    warnings print whole orders and fills - the account with them - when IBKR rejects or cancels an order,
    and the log is a plain file that ends up pasted into an issue or a chat."""

    def format(self, record: logging.LogRecord) -> str:
        return _ACCOUNT_ID.sub(lambda m: mask(m.group()), super().format(record))


class RepeatFilter(logging.Filter):
    """Lets one line in ``every_s`` through for each message said again word for word by one of ``names``, and
    adds how many were held back. A Gateway that is away for a weekend has the same few lines written every
    minute, and a log that keeps 30 MB then holds nothing else. Every other logger's lines - orders, fills,
    exits - always pass, and so does a line that differs in anything, an order's number included."""

    #: how many different messages are remembered; the oldest is forgotten first
    KEEP = 500

    def __init__(self, names: Tuple[str, ...], every_s: float = 900.0,
                 now: Callable[[], float] = time.monotonic) -> None:
        super().__init__()
        self._names, self._every, self._now = names, every_s, now
        self._said: Dict[Tuple[str, int, str], List[float]] = {}         # message -> [when it was written, held back]
        self._lock_said = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        if not record.name.startswith(self._names):
            return True
        decided = getattr(record, "said_once", None)         # the console and the file ask about the same line
        if decided is None:
            decided = record.said_once = self._passes(record)
        return decided

    def _passes(self, record: logging.LogRecord) -> bool:
        key, now = (record.name, record.levelno, record.getMessage()), self._now()
        with self._lock_said:
            said = self._said.get(key)
            if said is not None and now - said[0] < self._every:
                said[1] += 1
                return False
            held = int(said[1]) if said is not None else 0
            self._said.pop(key, None)
            self._said[key] = [now, 0]
            while len(self._said) > self.KEEP:
                self._said.pop(next(iter(self._said)))
        if held:
            record.msg, record.args = f"{key[2]} (said {held} more time(s) since it was last written)", ()
        return True


#: who repeats: ib_async on every retry, and the line a scan that can't run writes each minute
REPEATS = ("ib_async", "autotradebot.engine.scan_skipped")


def setup_logging(level: str = "INFO") -> None:
    global _CONFIGURED
    if _CONFIGURED:
        logging.getLogger().setLevel(level)
        return

    # logs/ unless ATB_LOG_DIR says otherwise - the tests point it at their own folder
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    fmt = _MaskedFormatter(
        "%(asctime)s %(levelname)-7s %(name)-28s %(message)s", "%Y-%m-%d %H:%M:%S"
    )

    # Windows consoles default to cp1252 and choke on stray unicode in logs.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # py3.7+
        except Exception:  # noqa: BLE001
            pass

    root = logging.getLogger()
    root.setLevel(level)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)

    fileh = logging.handlers.RotatingFileHandler(
        LOG_DIR / "autotradebot.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
    )
    fileh.setFormatter(fmt)
    root.addHandler(fileh)
    repeats = RepeatFilter(REPEATS)
    console.addFilter(repeats)
    fileh.addFilter(repeats)

    # third-party noise - ib_async logs every position, execution and order status at INFO
    for noisy in ("httpx", "urllib3", "asyncio", "ib_async"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _CONFIGURED = True
