"""When SEC accepted a filing.

A company's SEC submissions file gives each filing an ``acceptanceDateTime`` marked as UTC ("Z"), and the mark
isn't always true. The file has given new filings New York's clock time under the UTC mark, four or five hours
early; at times every filing in a company's file that way; and, for a while, some filings a time as many hours
late. SEC puts them right later - mostly within a day, after two or three days at worst as far as was seen. Read
as marked, an earnings release filed after the close looks filed at midday, before anyone could have known it.

So the time is read in one place, :class:`AcceptanceTimes`, for the news and the earnings history alike:

* A filing from the last ``DOUBT_DAYS`` is asked of the filing's own SGML header on EDGAR (about a kilobyte; its
  index page when the header can't be read), which gives the acceptance time on New York's clock. A midday time
  can be wrong without looking wrong, so nothing in the file settles a young filing. Each one is asked once and
  the answer kept on disk: a news poll costs no more requests than the new filings it finds.
* An older filing is believed as marked - SEC has corrected it by then - unless the time can't be right. SEC
  takes filings from 6 AM to 10 PM New York time, so a time outside those hours as marked and inside them on
  New York's clock is read as New York's. A whole file of New York times shows in its older filings: its
  morning filings can only be New York's and next to none can only be UTC's, where a file marked right holds
  evening filings that New York's clock can't explain and no time that only New York's can.
* When a young filing's page can't be read, the same judgement is the best guess. It is kept nowhere and the
  page is asked again: at the next news poll, then less and less often. After a few filings in a row whose
  pages can't be read, every page is left alone for a few minutes, so EDGAR being down doesn't hold up the news.

A reading is *settled* when the filing's page gave it, or when SEC's hours leave no other reading of the listed
time. In winter time a listed 1 to 3 AM isn't settled: it is a 6 to 8 AM filing listed early - by far the
commoner, and how it is read - or an 8 to 10 PM one listed late. Whoever kept a time on an earlier day lets it
give way to a settled reading, and to an unsettled one only where the kept time is the likelier mistake
(:func:`superseded`).
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, Mapping, NamedTuple, Optional, Sequence, Tuple

from ..util import clock
from .edgar import ARCHIVES

log = logging.getLogger(__name__)

UTC = dt.timezone.utc
EIGHT_K = ("8-K", "8-K/A")
#: SEC takes filings on business days from 6 AM to 10 PM New York time
EDGAR_OPENS, EDGAR_CLOSES = dt.time(6, 0), dt.time(22, 0)
DOUBT_DAYS = 7                   # a filing dated within this many days isn't believed from SEC's file
KEEP_DAYS = 30                   # how long a page's answer is kept
CENSUS = 300                     # filings looked at to tell how a whole file is marked
#: a filing whose page couldn't be read is asked again after this long: at the next news poll, then less often
RETRY_S = (300.0, 1800.0, 3600.0, 7200.0)
GIVE_UP_AFTER = 3                # filings in a row whose pages couldn't be read before every page is left alone
PAUSE_S = 300.0                  # ... for this long
PAGE_TIMEOUT_S = 8.0             # a page is about a kilobyte: one that hasn't come by then counts as unreadable

_HEADER_TIME = re.compile(r"<ACCEPTANCE-DATETIME>\s*(\d{14})")
_INDEX_TIME = re.compile(r"Accepted</div>\s*<div[^>]*>\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


class Reading(NamedTuple):
    """When SEC accepted a filing (UTC), and whether that is settled: the filing's own page said so, or SEC's
    hours leave no other reading of the time its list gives. Unsettled, it is the list's time believed."""
    at: dt.datetime
    settled: bool


def as_marked(stamp: str) -> dt.datetime:
    """An ``acceptanceDateTime`` taken at its word."""
    return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(UTC)


def on_new_yorks_clock(at: dt.datetime) -> dt.datetime:
    """The moment ``at``'s UTC clock time shows on New York's clock - what a time marked UTC means when it was
    New York's all along. Four or five hours later than ``at``."""
    return at.astimezone(UTC).replace(tzinfo=clock.NY).astimezone(UTC)


def under_the_utc_mark(at: dt.datetime) -> dt.datetime:
    """The other way round: New York's clock time at ``at`` with the UTC mark on it - what SEC's file showed for a
    filing accepted at ``at``. Four or five hours earlier than ``at``."""
    return at.astimezone(clock.NY).replace(tzinfo=UTC)


def twins(at: dt.datetime) -> Tuple[dt.datetime, dt.datetime]:
    """What the mix-up of the two clocks makes of ``at``: the time hours early and the time hours late."""
    return under_the_utc_mark(at), on_new_yorks_clock(at)


def in_hours(at: dt.datetime) -> bool:
    """Whether ``at`` falls inside the hours SEC takes filings."""
    return EDGAR_OPENS <= at.astimezone(clock.NY).time() <= EDGAR_CLOSES


def possible(at: dt.datetime, now: dt.datetime) -> bool:
    """Whether SEC can have accepted a filing at ``at``: inside its hours, and not later than ``now``."""
    return at <= now and in_hours(at)


def judged(marked: dt.datetime, now: dt.datetime, new_yorks_file: bool = False) -> dt.datetime:
    """A time from SEC's file alone: as marked, unless SEC takes no filing then and does at that time on New
    York's clock - or New York's clock can be right and the whole file is New York's."""
    local = on_new_yorks_clock(marked)
    if possible(local, now) and (new_yorks_file or not possible(marked, now)):
        return local
    return marked


def only_new_yorks(marked: dt.datetime, now: dt.datetime) -> bool:
    """Whether a listed time can only be New York's clock under the UTC mark: SEC takes no filing then, does at
    that time on New York's clock, and the third reading - a filing listed hours late - is ruled out as well.
    A listed 1 to 3 AM in winter time fits both: 6 to 8 AM listed early, or 8 to 10 PM the evening before
    listed late."""
    return (not possible(marked, now) and possible(on_new_yorks_clock(marked), now)
            and not possible(under_the_utc_mark(marked), now))


def superseded(at: dt.datetime, settled: bool) -> Tuple[dt.datetime, ...]:
    """The times that give way to a reading of a filing's time when one of them was kept on an earlier day.

    The time hours early always does: New York's clock under the UTC mark, later put right, is the mistake seen
    in nearly every case - an after-close filing kept as a midday one. The time hours late does when the reading
    is settled, or when SEC takes no filing at that hour. Otherwise it stays: SEC's list may be the one that is
    wrong today - all of it on New York's clock, say - and the kept time the right one."""
    early, late = twins(at)
    return (early, late) if settled or not in_hours(late) else (early,)


def marked_new_york(stamps: Iterable[str], now: dt.datetime) -> bool:
    """Whether a file's times are New York's under the UTC mark: more than one of them can only be New York's,
    and more than can only be UTC's - a filing is now and then accepted a little after 10 PM, so "none" would
    ask too much. SEC's own notices go out a quarter past midnight New York time and very old filings carry
    midnight; in a file of New York times those would pass for UTC's, so the hour after midnight isn't counted."""
    only_new_york = only_utc = 0
    for stamp in itertools.islice(stamps, CENSUS):
        try:
            marked = as_marked(stamp)
        except (AttributeError, ValueError):
            continue
        if marked.hour == 0:
            continue
        utc_can, new_york_can = possible(marked, now), possible(on_new_yorks_clock(marked), now)
        only_utc += utc_can and not new_york_can
        only_new_york += new_york_can and not utc_can
    return only_new_york > max(1, only_utc)


def header_url(cik: int, accession: str) -> str:
    return f"{ARCHIVES}edgar/data/{cik}/{accession.replace('-', '')}/{accession}.hdr.sgml"


def index_url(cik: int, accession: str) -> str:
    return f"{ARCHIVES}edgar/data/{cik}/{accession.replace('-', '')}/{accession}-index.htm"


def page_time(text: str) -> Optional[dt.datetime]:
    """The acceptance time on a filing's SGML header or on its index page, as UTC. Both give New York's clock."""
    found = _HEADER_TIME.search(text)
    if found:
        wall = dt.datetime.strptime(found.group(1), "%Y%m%d%H%M%S")
    else:
        found = _INDEX_TIME.search(text)
        wall = dt.datetime.strptime(found.group(1), "%Y-%m-%d %H:%M:%S") if found else None
    return wall.replace(tzinfo=clock.NY).astimezone(UTC) if wall else None


class AcceptanceTimes:
    """Reads when SEC accepted a company's filings from its submissions file.

    ``fetch_text(url)`` reads a page on EDGAR; without it nothing is asked and every time is judged from the
    file alone. ``path`` keeps what the pages said between runs."""

    def __init__(self, path: Optional[Path] = None, fetch_text: Optional[Callable[[str], str]] = None,
                 now: Callable[[], dt.datetime] = lambda: dt.datetime.now(UTC)) -> None:
        self.path, self._fetch, self._now = path, fetch_text, now
        self._lock = threading.Lock()                         # the news poll and a replay read at the same time
        self._asked: Dict[str, dt.datetime] = self._load()    # accession number -> what the filing's page said
        #: accession number -> (how often its page couldn't be read, when it is asked again)
        self._failed: Dict[str, Tuple[int, float]] = {}
        self._misses = 0                                      # filings in a row whose pages couldn't be read
        self._paused_until = 0.0                              # no page is asked before this

    def read(self, submissions: Mapping, forms: Sequence[str] = EIGHT_K,
             keep: Optional[Callable[[int], bool]] = None) -> Dict[int, dt.datetime]:
        """When SEC accepted each filing of ``forms`` in a submissions file (UTC), by its row. ``keep`` leaves
        rows out before anything is asked about them."""
        return {i: reading.at for i, reading in self.readings(submissions, forms, keep).items()}

    def readings(self, submissions: Mapping, forms: Sequence[str] = EIGHT_K,
                 keep: Optional[Callable[[int], bool]] = None) -> Dict[int, Reading]:
        """The same, each time with whether it is settled."""
        recent = (submissions.get("filings") or {}).get("recent") or {}
        stamps = recent.get("acceptanceDateTime") or []
        filed, accessions = recent.get("filingDate") or [], recent.get("accessionNumber") or []
        cik, now = int(submissions.get("cik") or 0), self._now()
        young_from = (now.astimezone(clock.NY).date() - dt.timedelta(days=DOUBT_DAYS)).isoformat()

        def day(i: int) -> str:
            return str(filed[i]) if i < len(filed) and filed[i] else str(stamps[i])[:10]

        out: Dict[int, Reading] = {}
        to_judge: Dict[int, dt.datetime] = {}                 # row -> its time as marked, where no page answered
        for i, form in enumerate(recent.get("form", [])):
            if form not in forms or i >= len(stamps) or (keep is not None and not keep(i)):
                continue
            try:
                marked = as_marked(stamps[i])
            except (AttributeError, ValueError):
                continue
            accession = str(accessions[i]) if i < len(accessions) else ""
            at = self._asked.get(accession)
            if at is None and day(i) >= young_from:
                at = self.page(cik, accession)
            if at is None:
                to_judge[i] = marked
            else:
                out[i] = Reading(at, True)
        if to_judge:                                          # how the older filings are marked says how the file is
            new_yorks_file = marked_new_york((s for i, s in enumerate(stamps) if day(i) < young_from), now)
            out.update({i: Reading(judged(marked, now, new_yorks_file), only_new_yorks(marked, now))
                        for i, marked in to_judge.items()})
        return dict(sorted(out.items()))

    def page(self, cik: int, accession: str) -> Optional[dt.datetime]:
        """What the filing's own page says, kept from then on: its header, or its index page when the header
        can't be read. None when neither can, when one failed a short while ago, or while every page is left
        alone."""
        if self._fetch is None or not cik or not accession:
            return None
        with self._lock:
            if accession in self._asked:
                return self._asked[accession]
            if time.monotonic() < max(self._paused_until, self._failed.get(accession, (0, 0.0))[1]):
                return None
        for url in (header_url(cik, accession), index_url(cik, accession)):
            try:
                text = self._fetch(url)
                at = page_time(text) if accession in text else None
            except Exception as e:  # noqa: BLE001
                log.debug("SEC filing page %s: %s", url, e)
                continue
            if at is not None:
                self._remember(accession, at)
                return at
        self._missed(accession)
        return None

    def _missed(self, accession: str) -> None:
        """A filing whose page couldn't be read waits longer each time it happens. After a few such filings in a
        row EDGAR is down or its pages have changed, and asking on would only hold up whoever is reading: every
        page waits a while, and the next one that can't be read makes them wait again."""
        with self._lock:
            fails = self._failed.get(accession, (0, 0.0))[0] + 1
            self._failed[accession] = (fails, time.monotonic() + RETRY_S[min(fails, len(RETRY_S)) - 1])
            self._misses += 1
            if self._misses >= GIVE_UP_AFTER:
                self._paused_until = time.monotonic() + PAUSE_S
            misses = self._misses
        if fails == 1:                                        # said once a filing, not at every poll
            log.info("SEC filing %s: its page couldn't be read, so its time is the one SEC's list gives for now",
                     accession)
        if misses == GIVE_UP_AFTER:
            log.info("SEC's filing pages can't be read: they are left alone for %.0f minutes at a time until one "
                     "can, and new filings keep the time SEC's list gives", PAUSE_S / 60)

    def _remember(self, accession: str, at: dt.datetime) -> None:
        with self._lock:
            floor = self._now() - dt.timedelta(days=KEEP_DAYS)
            self._asked = {a: t for a, t in self._asked.items() if t >= floor}
            self._asked[accession] = at
            self._failed.pop(accession, None)
            self._misses = 0
            if self.path is None:
                return
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(json.dumps({a: t.isoformat() for a, t in sorted(self._asked.items())}),
                                     encoding="utf-8")
            except OSError:
                log.debug("could not save the SEC acceptance times", exc_info=True)

    def _load(self) -> Dict[str, dt.datetime]:
        if self.path is None:
            return {}
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
            return {str(a): dt.datetime.fromisoformat(t).astimezone(UTC) for a, t in doc.items()}
        except (AttributeError, OSError, TypeError, ValueError):
            return {}


#: reads every time from the file alone - for callers with no page reader at hand
FILE_ONLY = AcceptanceTimes()
