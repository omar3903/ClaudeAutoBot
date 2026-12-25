#!/usr/bin/env python
"""Put right the SEC filing times stored before the app read them properly (autotradebot/signals/accepted.py).

    python scripts/repair_sec_times.py                 # say what it would change, from what is stored
    python scripts/repair_sec_times.py --ask-sec       # check the rest against SEC too - still changes nothing
    python scripts/repair_sec_times.py --apply         # change it (with --ask-sec, those as well)

SEC's list of a company's filings has given acceptance times hours off - New York's clock time marked as UTC,
four or five hours early, and for a while times as many hours late - and the app kept them as they came.

* **8-K filings kept as news** (table ``news_items``, source ``sec``). SEC takes filings from 6 AM to 10 PM New
  York time. A kept time outside those hours that falls inside them on New York's clock, no later than the
  moment the app fetched it, and that can't be a filing listed late instead, was New York's all along: the row
  is moved to it. The other wrong times can't be told from what is stored - an after-close filing kept as a
  midday one looks possible, and a kept 1 to 3 AM in winter time fits a morning filing listed early as well as
  an evening one listed late - and only the filing can tell: with ``--ask-sec`` every remaining row is checked
  against its filing's own header on EDGAR (one small request a row, one a second) and moved when the header
  says otherwise.
* **Earnings times for the replay** (``data/signals/earnings/*.json``). A time that can only be New York's is
  read as New York's, and so is one that fits both readings when the file already holds the right time beside
  it; it is then kept once. Two times that are each other read on the other clock, both possible, and a time
  that fits both readings with nothing beside it, are left for ``--ask-sec``: the company's filing list is read
  from SEC again and the file follows what it says now. The app does the same by itself the next time it
  refreshes a stock's file.

Before ``--apply`` changes anything, the old time of every row it will move and a copy of every file it will
rewrite go to ``data/backups/sec-times-before-repair-<date-time>/``. Each change is made at most once, so it is
safe to run again. Accession numbers, file names and times are printed - nothing else.

Without ``--apply`` no row and no file is changed. Like the app at its start, the script does add any table or
column its version of the app expects and the database lacks, on every run.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import re
import shutil
import sys
from typing import Callable, Dict, List, Optional, Tuple

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from autotradebot.config import DATA_DIR  # noqa: E402
from autotradebot.data.sec_edgar import sec_ticker  # noqa: E402
from autotradebot.data.sec_http import SecHttp  # noqa: E402
from autotradebot.persistence.db import init_db, session_scope  # noqa: E402
from autotradebot.persistence.models_orm import NewsLog  # noqa: E402
from autotradebot.signals.accepted import (PAGE_TIMEOUT_S, UTC, AcceptanceTimes, judged,  # noqa: E402
                                           on_new_yorks_clock, only_new_yorks)
from autotradebot.signals.earnings import earnings_readings, merged  # noqa: E402
from autotradebot.signals.edgar import SUBMISSIONS_URL, TICKERS_URL, company_tickers  # noqa: E402
from autotradebot.util import clock  # noqa: E402

EARNINGS_DIR = DATA_DIR / "signals" / "earnings"
BACKUP_DIR = DATA_DIR / "backups"
#: one request a second: the app may be reading SEC at the same moment, at up to eight a second of the ten SEC
#: allows one address
SEC = SecHttp(min_gap_s=1.0)
_CIK = re.compile(r"/data/(\d+)/")

#: (row, the time it moves to, why)
Move = Tuple[NewsLog, dt.datetime, str]


def _aware(at: Optional[dt.datetime]) -> Optional[dt.datetime]:
    """A stored (naive UTC) time with its zone."""
    return at.replace(tzinfo=UTC) if at is not None and at.tzinfo is None else at


def _ny(at: dt.datetime) -> str:
    return at.astimezone(clock.NY).strftime("%Y-%m-%d %H:%M:%S")


def fits_both(at: dt.datetime, now: dt.datetime) -> bool:
    """Whether SEC takes no filing at ``at`` and two readings fit it: a filing hours later listed early, and
    one hours earlier listed late. Only the filing itself, or SEC's list today, says which."""
    return judged(at, now) != at and not only_new_yorks(at, now)


def news_moves(rows: List[NewsLog], ask: Optional[Callable[[int, str], Optional[dt.datetime]]],
               now: dt.datetime) -> Tuple[List[Move], int, int]:
    """The 8-K rows whose time is wrong, how many couldn't be checked, and how many of those fit two readings.
    ``ask(cik, accession)`` reads a filing's own header; without it only the times that can be nothing but New
    York's are found."""
    moves: List[Move] = []
    unchecked = both = 0
    for row in rows:
        stored, fetched = _aware(row.published_at), _aware(row.fetched_at) or now
        found = _CIK.search(row.url or "")
        if only_new_yorks(stored, fetched):
            moves.append((row, on_new_yorks_clock(stored), "SEC takes no filing at the time kept"))
            continue
        said = ask(int(found.group(1)), row.ref) if ask is not None and found and row.ref else None
        if said is None:
            unchecked, both = unchecked + 1, both + fits_both(stored, fetched)
        elif said != stored:
            moves.append((row, said, "the filing's header"))
    return moves, unchecked, both


def earnings_repair(stamps: List[str], now: dt.datetime) -> Tuple[List[str], int]:
    """A file's times with those that can only be New York's read that way, and how many were. A time that
    fits a filing listed late as well is read as New York's only when the file holds that time beside it."""
    have, out, moved = set(stamps), set(), 0
    for stamp in stamps:
        at = dt.datetime.fromisoformat(stamp)
        local = on_new_yorks_clock(at).isoformat()
        sure = only_new_yorks(at, now) or (fits_both(at, now) and local in have)
        moved += sure
        out.add(local if sure else stamp)
    return sorted(out), moved


def unsettled(stamps: List[str], now: dt.datetime) -> int:
    """How many of a file's times fit two readings."""
    return sum(1 for stamp in stamps if fits_both(dt.datetime.fromisoformat(stamp), now))


def twin_pairs(stamps: List[str]) -> int:
    """How many of a file's times are also there read on the other clock - one of each pair is wrong."""
    have = set(stamps)
    return sum(1 for stamp in have if on_new_yorks_clock(dt.datetime.fromisoformat(stamp)).isoformat() in have)


def companies() -> Dict[str, int]:
    """SEC's list of companies, by ticker (none when it can't be read)."""
    try:
        return company_tickers(SEC.json(TICKERS_URL))
    except Exception as e:  # noqa: BLE001
        print(f"SEC's list of companies couldn't be read ({type(e).__name__}): the earnings times are settled "
              "from what is stored only")
        return {}


def listed_now(path: pathlib.Path, ciks: Dict[str, int], pages: AcceptanceTimes) -> Dict[str, bool]:
    """The earnings times SEC lists today for the stock a file is kept for, each with whether it is settled
    (none when the list can't be read)."""
    cik = ciks.get(sec_ticker(path.stem.replace("_", " ")))
    try:
        return earnings_readings(SEC.json(SUBMISSIONS_URL.format(cik=cik)), pages) if cik else {}
    except Exception as e:  # noqa: BLE001
        print(f"  {path.name}: SEC's list couldn't be read ({type(e).__name__})")
        return {}


def _back_up(folder: pathlib.Path, moves: List[Move], files: List[pathlib.Path]) -> None:
    """What is about to change, as it was."""
    (folder / "earnings").mkdir(parents=True)
    old = [{"key": row.key, "ref": row.ref, "published_at": row.published_at.isoformat()} for row, _, _ in moves]
    (folder / "news_items.json").write_text(json.dumps(old, indent=1), encoding="utf-8")
    for path in files:
        shutil.copy2(path, folder / "earnings" / path.name)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true",
                    help="change the rows and files (default: only say what it would change)")
    ap.add_argument("--ask-sec", action="store_true",
                    help="check what the stored times alone can't settle against SEC (reads from sec.gov)")
    args = ap.parse_args()
    init_db()
    now = dt.datetime.now(UTC)
    pages = (AcceptanceTimes(fetch_text=lambda url: SEC.text(url, timeout=PAGE_TIMEOUT_S)) if args.ask_sec
             else None)

    files: Dict[pathlib.Path, dict] = {}                 # file -> what it will hold
    moved = pairs = dropped = unsure = 0
    ciks: Optional[Dict[str, int]] = None
    for path in sorted(EARNINGS_DIR.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            before = list(doc.get("accepted", []))
            after, read_as_local = earnings_repair(before, now)
        except (AttributeError, OSError, TypeError, ValueError):
            continue
        if (twin_pairs(after) or unsettled(after, now)) and pages is not None:
            ciks = companies() if ciks is None else ciks
            settled = merged(listed_now(path, ciks, pages), after)
            after, dropped = settled, dropped + len(set(after) - set(settled))
        moved, pairs, unsure = moved + read_as_local, pairs + twin_pairs(after), unsure + unsettled(after, now)
        if after != sorted(before):
            files[path] = {**doc, "accepted": after}
            print(f"  {path.name}: {len(before)} time(s) -> {len(after)}, {read_as_local} read as New York's")

    with session_scope() as s:
        rows: List[NewsLog] = s.execute(select(NewsLog).where(NewsLog.source == "sec")
                                        .order_by(NewsLog.published_at, NewsLog.key)).scalars().all()
        moves, unchecked, both = news_moves(rows, pages.page if pages is not None else None, now)
        for row, at, why in moves:
            print(f"  {row.ref}  {_ny(_aware(row.published_at))} -> {_ny(at)} New York ({why})")
        if args.apply and (moves or files):
            folder = BACKUP_DIR / f"sec-times-before-repair-{now.astimezone():%Y-%m-%d-%H%M%S}"
            _back_up(folder, moves, list(files))
            print(f"the old times and files are in {folder}")
            for row, at, _ in moves:
                row.published_at = at.astimezone(UTC).replace(tzinfo=None)
            for path, doc in files.items():
                path.write_text(json.dumps(doc), encoding="utf-8")
        if not args.apply:
            s.rollback()

    did = "changed" if args.apply else "would change"
    print(f"{did}: {len(moves)} of {len(rows)} 8-K news row(s) moved to the right time; {len(files)} earnings file(s) "
          f"rewritten - {moved} time(s) read as New York's, {dropped} dropped for the time SEC lists now")
    if (unchecked or pairs or unsure) and args.ask_sec:
        print(f"could not be checked: {unchecked} row(s) whose filing's header couldn't be read; {pairs} pair(s) of "
              f"earnings times that are each other on the other clock and {unsure} earnings time(s) at an hour SEC "
              "takes no filing, which SEC's list of recent filings didn't settle")
    elif unchecked or pairs or unsure:
        print(f"not checked: {unchecked} row(s) whose kept time looks possible - right or not - or, for {both} of "
              "them, falls at an hour SEC takes no filing and fits a filing listed late as well as one listed "
              f"early; {pairs} pair(s) of earnings times that are each other on the other clock; {unsure} earnings "
              "time(s) that fit both readings the same way. Run with --ask-sec to check them against SEC")
    if not args.apply and (moves or files):
        print("run with --apply to change them")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
