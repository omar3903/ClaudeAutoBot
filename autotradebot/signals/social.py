"""What people say about stocks on social media: how much, and in what tone.

Two services count it:

* ApeWisdom (apewisdom.io, no key): the posts and comments on Reddit's stock forums that name each stock, over the
  last 24 hours and the 24 before. Not how they sound. It hands over its whole list.
* Adanos (adanos.com, a free key): the posts about each stock on X and on Reddit since the UTC day began - 7 or 8 PM
  in New York the evening before - with the people or threads behind them, how many sound bullish and bearish, and an
  attention score from 0 to 100 for today so far and for each of the days before.

Adanos' free plan answers 250 requests a month, and the lists everyone looks at name few of the stocks the app plays.
So its lists are read once a trading day, before the open (``signals.social_times``): the 200 stocks with the most
attention on X and the 100 on Reddit, three requests. Seven more a day (``signals.social_requests``) ask X by name about
stocks the app plays that aren't on its list, ten at a time. That is 230 in the longest month; "Check now" only repeats
one that failed. Adanos learns from the seven which stocks the app is looking at.

Nothing here moves a play's score or an order: it is kept, to be measured on the app's own plays first. The research
finds small effects, before costs, and the tone's edge over the next day gone since January 2021 (Cookson, Lu, Mullins
and Niessner, "The Social Signal", Journal of Financial Economics, 2024). Stored are, for each day, the lists as last
read before the open and as last read that day, and every stock asked about. A play's evidence has what was said at the
last scan that found it - a trade's, at its entry - and each reading has its time: talk may follow a move.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import re
from dataclasses import asdict, dataclass, replace
from functools import cached_property
from statistics import median
from typing import Any, Callable, Collection, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Set, Tuple

import requests

from ..util import clock

log = logging.getLogger(__name__)
UTC = dt.timezone.utc

APEWISDOM_URL = "https://apewisdom.io/api/v1.0/filter/all-stocks/page/{page}"
APEWISDOM_PAGES = 5                          # of 100 stocks, at most
ADANOS_URL = "https://api.adanos.com/{network}/stocks/v1/{what}"
ADANOS_PAGES = {"x": 2, "reddit": 1}         # requests per reading of a list
ADANOS_PAGE = 100                            # stocks on a page, the most it gives
ADANOS_NAMED = 10                            # stocks one request may name
TIMEOUT_S = (5, 30)                          # to connect, and to answer

QUIET = dt.timedelta(hours=4)                # between two readings of the list without a key outside market hours
RETRY = dt.timedelta(minutes=10)             # after a failure - doubled each time in a row that day...
MAX_RETRY = dt.timedelta(hours=3)            # ...up to this
WASTED = 5                                   # answers in a row that nobody can use: they come out of the month's
                                             # requests all the same, so from there on it is one try a day
ASK_GAP = dt.timedelta(minutes=15)           # between two requests about the app's own stocks: more share one
KEEP = dt.timedelta(days=4)                  # a list from before a restart is shown this long
FRESH = dt.timedelta(hours=12)               # and says something about a play this long

MIN_MENTIONS = 10                            # fewer posts than this say nothing about a tone or a change
JUMP = 20.0                                  # points of attention over its usual that make the talk unusual, or a
                                             # third of what is left to 100 where that is less: the score climbs ever
                                             # more slowly, and a third from 80 takes some five times the posts
TIMES = 3.0                                  # ...or, on a list without the score, mentions over those a day earlier
LEAN = 15                                    # points further from bearish than the typical stock that earn a word
PAGE_ROWS = 100                              # stocks the Signals page shows

_STOCK = re.compile(r"[A-Z]{1,5}( [A-Z])?")


@dataclass(frozen=True)
class Source:
    title: str
    site: str
    keyed: bool                              # needs the Adanos key


SOURCES: Dict[str, Source] = {
    "x": Source("X", "adanos.com", True),
    "reddit": Source("Reddit", "adanos.com", True),
    "apewisdom": Source("Reddit mentions", "apewisdom.io", False),
}
KEYED = tuple(source for source, about in SOURCES.items() if about.keyed)
OWN = "own"                                  # what X is asked by name fails and waits apart from X's list


@dataclass(frozen=True)
class SocialRow:
    """What one source says about a stock."""

    symbol: str
    mentions: Optional[int]                  # posts and comments about it; None: the source doesn't know the stock
    spread: Optional[int] = None             # the people (X) or threads (Reddit) they come from
    tone: Optional[float] = None             # their average, from -1 bearish to 1 bullish
    bull: Optional[int] = None               # % that sound bullish...
    bear: Optional[int] = None               # ...and bearish; the rest are neutral
    attention: Optional[float] = None        # the service's own score for the day so far, 0 to 100
    usual: Optional[float] = None            # that of a whole day before - without a score, the mentions the day before
    asked_at: Optional[dt.datetime] = None   # when it was asked about by name; None: it is on the list


@dataclass(frozen=True)
class SocialList:
    """One source's list as it was read, and behind it the stocks asked about by name that day."""

    source: str
    read_at: dt.datetime
    rows: Tuple[SocialRow, ...]

    @cached_property
    def by_symbol(self) -> Dict[str, SocialRow]:
        """A stock asked about that has made the list since is there as the list has it."""
        return {r.symbol: r for r in reversed(self.rows)}

    @cached_property
    def ask_times(self) -> FrozenSet[dt.datetime]:
        """When stocks were asked about by name, a time for each request."""
        return frozenset(r.asked_at for r in self.rows if r.asked_at)

    @cached_property
    def typical(self) -> Optional[float]:
        """How far the bullish posts outnumber the bearish ones for the middle stock of the list, in points. Most stocks
        are talked up, so a tone only says something next to this."""
        net = [r.bull - r.bear for r in self.rows if not r.asked_at and _has_tone(r)]
        return float(median(net)) if net else None

    def reading(self, symbol: str) -> Optional[Dict[str, Any]]:
        """What the source says about the stock, for a play's evidence and the page; None when that isn't known."""
        r = self.by_symbol.get(symbol)
        if r is None or r.mentions is None:
            return None
        out = {k: v for k, v in asdict(r).items() if k not in ("symbol", "asked_at") and v is not None}
        if _has_tone(r) and self.typical is not None:
            out["lean"] = round(r.bull - r.bear - self.typical)
        if _unusual(r):
            out["unusual"] = True
        if r.asked_at:
            out["asked"] = True
        out["read_at"] = (r.asked_at or self.read_at).isoformat()
        return out


def _has_tone(r: SocialRow) -> bool:
    return r.mentions >= MIN_MENTIONS and r.bull is not None and r.bear is not None


def _unusual(r: SocialRow) -> bool:
    """Whether the stock is talked about far more than it usually is."""
    if r.mentions < MIN_MENTIONS or r.usual is None:
        return False
    if r.attention is None:
        return r.mentions >= TIMES * r.usual
    return r.attention >= r.usual + min(JUMP, (100 - r.usual) / 3)


def unusual_note(readings: Mapping[str, Mapping[str, Any]]) -> str:
    """The sources with far more talk about a stock than usual, in words; "" when there is none."""
    said = []
    for source, r in readings.items():
        if not r.get("unusual"):
            continue
        how = (f"attention {r['attention']:.0f} so far, usually {r['usual']:.0f} in a whole day" if "attention" in r
               else f"{r['mentions']} in 24 hours, {r['usual']:.0f} the day before")
        lean = r.get("lean", 0)
        tone = ", more bullish than most" if lean >= LEAN else ", less bullish than most" if lean <= -LEAN else ""
        said.append(f"{SOURCES[source].title}: {how}{tone}")
    return "; ".join(said)


# ---- the services' answers ------------------------------------------------------------- #
def stock_symbol(raw: Any) -> str:
    """A list's ticker as IBKR writes it ("BRK.B" is "BRK B"); "" when it can't be a US stock's."""
    symbol = str(raw or "").strip().upper().replace(".", " ").replace("-", " ")
    return symbol if _STOCK.fullmatch(symbol) else ""


def parse_apewisdom(doc: Any) -> List[SocialRow]:
    """The stocks on one page of ApeWisdom's list. One with neither a count nor a rank for the day before wasn't named
    then; with a rank alone it was, and how often isn't known."""
    out = []
    for r in _dicts(doc.get("results") if isinstance(doc, Mapping) else None):
        symbol, mentions = stock_symbol(r.get("ticker")), _whole(r.get("mentions"), 1)
        if symbol and mentions:
            before = _number(r.get("mentions_24h_ago"), 0)
            out.append(SocialRow(symbol, mentions, usual=0.0 if before is None and not r.get("rank_24h_ago") else before))
    return out


def parse_adanos(rows: Any, days: int = 1, least: int = 1) -> List[SocialRow]:
    """The stocks of one answer of Adanos for the last ``days`` UTC days, those with ``least`` posts. ``trend_history``
    has the attention of each day up to today; the middle one of the days before the period is what is usual for the
    stock."""
    out = []
    for r in _dicts(rows):
        symbol, mentions = stock_symbol(r.get("ticker")), _whole(r.get("mentions"), least)
        if not symbol or mentions is None:
            continue
        attention, history = _number(r.get("buzz_score"), 0, 100), r.get("trend_history")
        before = [v for v in (_number(x, 0, 100) for x in (history[:-days] if isinstance(history, list) else []))
                  if v is not None]
        out.append(SocialRow(
            symbol, mentions, spread=_whole(r.get("unique_authors", r.get("unique_posts")), 0),
            tone=_number(r.get("sentiment_score"), -1, 1), bull=_whole(r.get("bullish_pct"), 0, 100),
            bear=_whole(r.get("bearish_pct"), 0, 100), attention=attention,
            usual=round(median(before), 1) if before and attention is not None else None))
    return out


def _dicts(rows: Any) -> List[Mapping[str, Any]]:
    return [r for r in rows if isinstance(r, Mapping)] if isinstance(rows, list) else []


def _number(raw: Any, low: float, high: float = 1e9) -> Optional[float]:
    """A number from ``low`` to ``high``; None for anything else an answer may hold."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not low <= raw <= high:
        return None
    return float(raw)


def _whole(raw: Any, low: float, high: float = 1e9) -> Optional[int]:
    n = _number(raw, low, high)
    return None if n is None else int(n)


def _readings(lists: Mapping[str, SocialList], symbol: str) -> Dict[str, Dict[str, Any]]:
    found = {source: lists[source].reading(symbol) for source in SOURCES if source in lists}
    return {source: r for source, r in found.items() if r}


def _source_state(found: Optional[SocialList]) -> Dict[str, Any]:
    """A source for the page: when its list was read and how many stocks are on it, when others were last asked about and
    how many."""
    if found is None:
        return {"read_at": None, "stocks": 0, "asked_at": None, "asked": 0, "typical": None}
    return {"read_at": found.read_at.isoformat(), "stocks": sum(not r.asked_at for r in found.rows),
            "asked_at": max(found.ask_times).isoformat() if found.ask_times else None,
            "asked": sum(bool(r.asked_at) for r in found.by_symbol.values()), "typical": found.typical}


def _day(at: dt.datetime) -> dt.date:
    return at.astimezone(clock.NY).date()


def _period(now: dt.datetime) -> Tuple[Dict[str, str], int]:
    """The UTC days Adanos is asked for, and how many: today, and in its first six hours - the evening in New York -
    the day before too."""
    today, start = now.astimezone(UTC).date(), (now.astimezone(UTC) - dt.timedelta(hours=6)).date()
    return {"from": start.isoformat(), "to": today.isoformat()}, (today - start).days + 1


def _detail(answer: Any) -> Mapping[str, Any]:
    """What an error answer says about itself; empty when it says nothing."""
    try:
        detail = answer.json()["detail"]
    except (ValueError, TypeError, LookupError):
        return {}
    return detail if isinstance(detail, Mapping) else {}


class Unanswered(Exception):
    """A service gave no list; the message says why."""


class Refused(Unanswered):
    """...because it doesn't accept the key."""


def _why(error: Exception) -> str:
    """A failed reading in words. An unforeseen error gives its kind alone: its text could hold the request's header."""
    if isinstance(error, Unanswered):
        return str(error)
    if isinstance(error, requests.Timeout):
        return "no answer in time"
    if isinstance(error, requests.ConnectionError):
        return "it couldn't be reached"
    return f"an answer that can't be read ({type(error).__name__})"


# ---- reading them ---------------------------------------------------------------------- #
class SocialFeed:
    """Reads the lists when they are due, asks about the app's own stocks in between, stores what was said and hands it
    to the signal book.

    ``plays``: the stocks to ask about by name - those that call for a request, and those that may fill one up."""

    def __init__(self, cfg: Any, store: Any, book: Any, *,
                 plays: Callable[[], Tuple[Iterable[str], Iterable[str]]] = lambda: ((), ()),
                 key: Callable[[], str] = lambda: os.environ.get("ADANOS_API_KEY", "").strip(),
                 http: Any = None,
                 now: Callable[[], dt.datetime] = lambda: dt.datetime.now(UTC),
                 stopping: Callable[[], bool] = lambda: False) -> None:
        self.cfg, self.store, self.book = cfg, store, book
        self._plays, self._key, self._now, self._stopping = plays, key, now, stopping
        self._http = http or requests.Session()
        self.lists: Dict[str, SocialList] = {}               # replaced whole, never changed: the page reads it meanwhile
        self.errors: Dict[str, str] = {}                     # source or OWN -> why its last reading failed
        self.requests_left: Optional[int] = None             # of Adanos' month, as its last answer said
        self.resets_at: Optional[dt.datetime] = None
        self._used = 0                                       # requests it has answered: they come out of the month
        self._not_before: Dict[str, dt.datetime] = {}        # source or OWN -> when it may be asked again after a failure...
        self._failed: Dict[str, Tuple[dt.date, int]] = {}    # ...how many it has had in a row, and on which day...
        self._wasted: Dict[str, int] = {}                    # ...and how many answers in a row nobody could use
        self._tried: Optional[str] = None                    # the key of the last request...
        self._refused = False                                # ...and whether Adanos turned it down
        self._unsaved: Set[str] = set()                      # sources whose list the database doesn't have yet

    def restore(self) -> None:
        """The lists read before a restart, so that none is asked for a second time."""
        for found in self.store.last_social(self._now() - KEEP):
            self._take(found)

    def due(self, asked: bool = False) -> List[str]:
        """The lists to read now. When someone ``asked`` for it, the one without a key is read in any case, and a failure
        or a refused key isn't waited out. A list behind the key that was read at its time stays: another reading would
        come out of the month's requests."""
        if asked:
            self._not_before.clear()
            self._failed.clear()
            self._refused = False
        now = self._now()
        return [source for source in SOURCES if self._due(source, now, asked)]

    def _due(self, source: str, now: dt.datetime, asked: bool) -> bool:
        last, ny, keyed, key = self.lists.get(source), now.astimezone(clock.NY), SOURCES[source].keyed, self._key()
        if keyed:
            if not key or (self._refused and key == self._tried):
                return False
            if key != self._tried and (last is None or self._tried is not None):
                return True                                  # a key just added or changed is tried at once, any day
        elif asked:
            return True
        if now < self._not_before.get(source, now):
            return False
        failed_today = self._failed.get(source, (None, 0))[0] == ny.date()
        if last is None or (source in self.errors and (asked or failed_today)):
            return True
        trading = clock.is_trading_day(ny.date())
        if not keyed:
            busy = trading and clock.PRE_OPEN <= ny.time() < clock.POST_CLOSE
            return now - last.read_at >= (dt.timedelta(minutes=self.cfg.social_poll_minutes) if busy else QUIET)
        passed = [t for t in self._times() if t <= ny.time()] if trading else []
        return bool(passed) and last.read_at < dt.datetime.combine(ny.date(), max(passed), clock.NY)

    def _times(self) -> List[dt.time]:
        return [dt.time.fromisoformat(t) for t in self.cfg.social_times]

    def _next_time(self, now: dt.datetime) -> dt.datetime:
        """When the lists behind the key are read next. No run of weekends and holidays is longer than the two weeks."""
        times = sorted(self._times()) or [dt.time()]
        days = (_day(now) + dt.timedelta(n) for n in range(15))
        return next(at for day in days if clock.is_trading_day(day)
                    for at in (dt.datetime.combine(day, t, clock.NY) for t in times) if at > now)

    def read(self, sources: Iterable[str]) -> None:
        """Reads the lists of ``sources`` and stores them, with any the database didn't take before. One that can't be
        read leaves the list read before it, with its time."""
        for source in sources:
            if self._stopping():
                break
            now, used = self._now(), self._used
            try:
                rows = self._fetch(source, now)
            except Exception as e:  # noqa: BLE001
                self._missed(source, e, now, self._used > used)
                continue
            before = self.lists[source].rows if source in self.lists else ()
            own = tuple(r for r in before if r.asked_at and _day(r.asked_at) == _day(now))
            self._answered(source, SocialList(source, now.replace(microsecond=0), rows + own))
        self._save()

    def ask(self) -> bool:
        """Asks X by name about the stocks the app plays that its list of the day says nothing about. The ones that
        call for it go first, and the rest of the board fills the request up; what is known of a stock is good for the
        day. Returns whether it asked."""
        now, found = self._now(), self.lists.get("x")
        if found is None or not self._may_ask(found, now):
            return False
        first, others = ([s for s in stocks if s not in found.by_symbol and stock_symbol(s) == s]
                         for stocks in self._plays())
        if not first:
            return False
        used = self._used
        try:
            rows = self._named(list(dict.fromkeys(first + others))[:ADANOS_NAMED], now)
        except Exception as e:  # noqa: BLE001
            self._missed(OWN, e, now, self._used > used)
        else:
            self._answered(OWN, replace(found, rows=found.rows + rows))
            self._save()
        return True

    def _may_ask(self, found: SocialList, now: dt.datetime) -> bool:
        """Whether a request about the app's own stocks may go out: on a trading day until the close, once the day's
        list is read, a while after the last one, and as many a day as the settings give it."""
        key, ny, sent = self._key(), now.astimezone(clock.NY), found.ask_times
        return (bool(key) and not (self._refused and key == self._tried) and now >= self._not_before.get(OWN, now)
                and clock.is_trading_day(ny.date()) and ny.time() < clock.regular_close_time(ny.date())
                and _day(found.read_at) == ny.date()
                and len(sent) < self.cfg.social_requests and (not sent or now - max(sent) >= ASK_GAP))

    def _answered(self, what: str, found: SocialList) -> None:
        """A list with what was just read. X's own puts an end to the failures of asking by name too: the day's requests
        start with it."""
        for done in (what, OWN) if what == "x" else (what,):
            for failures in (self.errors, self._not_before, self._failed, self._wasted):
                failures.pop(done, None)
        self._take(found)
        self._unsaved.add(found.source)

    def _save(self) -> None:
        for source in sorted(self._unsaved):
            self.store.save_social(self.lists[source])       # a busy database raises: the next pass tries again
            self._unsaved.discard(source)

    def _take(self, found: SocialList) -> None:
        self.lists = {**self.lists, found.source: found}
        self.book.set_social(self.lists)

    def _missed(self, what: str, error: Exception, now: dt.datetime, wasted: bool) -> None:
        """Keeps why, and how long to wait: longer each time in a row, from the first again every day. ``wasted``: the
        month has requests less for it."""
        why = _why(error)
        for source in KEYED if isinstance(error, Refused) else (what,):      # the key is both lists'
            if source not in self.errors:                    # once, until it answers again
                log.warning("signals: %s couldn't be read: %s", f"{SOURCES[source].title} ({SOURCES[source].site})"
                            if source in SOURCES else "what X says about the app's own stocks", why)
            self.errors[source] = why
        day, times = self._failed.get(what, (None, 0))
        times = times + 1 if day == _day(now) else 1
        self._failed[what] = (_day(now), times)
        again = now + min(RETRY * 2 ** min(times - 1, 9), MAX_RETRY)
        if wasted:
            self._wasted[what] = self._wasted.get(what, 0) + 1
            if self._wasted[what] >= WASTED:
                again = self._next_time(now)
        if what != "apewisdom" and self.requests_left == 0 and self.resets_at is not None:
            again = max(again, self.resets_at)
        self._not_before[what] = again

    def _fetch(self, source: str, now: dt.datetime) -> Tuple[SocialRow, ...]:
        pages = self._adanos(source, now) if SOURCES[source].keyed else self._apewisdom()
        found = {row.symbol: row for page in pages for row in page}      # one that slips a page between two requests is on both
        if not found:
            raise Unanswered("no stocks in the answer")
        return tuple(found.values())

    def _apewisdom(self) -> Iterator[List[SocialRow]]:
        """Its pages, most mentions first, down to the stocks named only once: one post is no talk."""
        for page in range(1, APEWISDOM_PAGES + 1):
            doc = self._get(APEWISDOM_URL.format(page=page))
            rows = parse_apewisdom(doc)
            yield [r for r in rows if r.mentions > 1]
            if not rows or rows[-1].mentions <= 1 or page >= (_number(doc.get("pages"), 0) or 0):
                return

    def _adanos(self, network: str, now: dt.datetime) -> Iterator[List[SocialRow]]:
        """The stocks with the most attention, most first."""
        period, days = _period(now)
        for page in range(ADANOS_PAGES[network]):
            rows = self._get(ADANOS_URL.format(network=network, what="trending"),
                             {"type": "stock", **period, "limit": ADANOS_PAGE, "offset": page * ADANOS_PAGE}, self._key())
            yield parse_adanos(rows, days)
            if len(rows) < ADANOS_PAGE:
                return

    def _named(self, symbols: List[str], now: dt.datetime) -> Tuple[SocialRow, ...]:
        """What X says about these stocks. No post is an answer too: nobody talks about the stock. Adanos gives one it
        doesn't know no posts either, but no name."""
        period, days = _period(now)
        doc = self._get(ADANOS_URL.format(network="x", what="compare"),
                        {"tickers": ",".join(s.replace(" ", ".") for s in symbols), **period}, self._key())
        answer = _dicts(doc.get("stocks") if isinstance(doc, Mapping) else None)
        told = {r.symbol: r for r in parse_adanos(answer, days, least=0)}
        if not told:
            raise Unanswered("no stocks in the answer")
        with_name = {stock_symbol(r.get("ticker")) for r in answer if r.get("company_name")}
        known = {s: r for s, r in told.items() if r.mentions or s in with_name}
        at = now.replace(microsecond=0)
        return tuple(replace(known.get(s) or SocialRow(s, None), asked_at=at) for s in symbols)

    def _get(self, url: str, params: Optional[Mapping[str, Any]] = None, key: str = "") -> Any:
        """One answer. The key goes in a header, never in the address, and a redirect isn't followed: the header would
        go along to wherever it leads."""
        if key and key != self._tried:                       # another key has a month of its own, and may be accepted
            self._tried, self.requests_left, self.resets_at, self._refused = key, None, None, False
        r = self._http.get(url, params=params, headers={"X-API-Key": key} if key else None, timeout=TIMEOUT_S,
                           allow_redirects=False)
        if key:
            self._count(r.headers.get("X-RateLimit-Remaining-Monthly"), r.headers.get("X-RateLimit-Reset-Monthly"))
            self._refused = r.status_code == 401
            if self._refused:
                raise Refused("the key wasn't accepted - check it in Connections")
            if r.status_code == 429:
                resets = _detail(r).get("reset_at")          # the month's end has one, too many in a minute hasn't
                if resets:
                    self._count(0, resets)
                if self.requests_left == 0:
                    raise Unanswered("this month's requests are used up" + self._until())
        if r.status_code != 200:
            raise Unanswered(f"it answered {r.status_code}")
        self._used += bool(key)
        return r.json()

    def _until(self) -> str:
        at = self.resets_at.astimezone(clock.NY) if self.resets_at else None
        return f" until {at:%B} {at.day}" if at else ""

    def _count(self, left: Any, resets: Any) -> None:
        """The month's requests left and when they start again, as Adanos says with its answers."""
        try:
            self.requests_left = int(left) if left is not None else self.requests_left
            if resets:
                at = dt.datetime.fromisoformat(str(resets).replace("Z", "+00:00"))
                self.resets_at = at if at.tzinfo else at.replace(tzinfo=UTC)
        except ValueError:
            log.debug("signals: Adanos' request count can't be read: %r, %r", left, resets)

    # ---- for the dashboard ------------------------------------------------------------- #
    def readings(self, symbol: str) -> Dict[str, Dict[str, Any]]:
        """What each list read last says about the stock, whatever its age - the reading has its time."""
        return _readings(self.lists, symbol)

    def state(self, followed: Collection[str]) -> Dict[str, Any]:
        """The Signals page's part: each source's state, and the stocks talked about - the unusual ones first, then
        those the app follows, then by attention."""
        lists, followed, now = self.lists, set(followed), self._now()
        rows = []
        for symbol in {r.symbol for found in lists.values() for r in found.rows}:
            readings = _readings(lists, symbol)
            if readings:                                     # none: asked about, and not known there
                rows.append({"symbol": symbol, "readings": readings, "note": unusual_note(readings),
                             "followed": symbol in followed or any(r.get("asked") for r in readings.values())})
        rows.sort(key=lambda r: (not r["note"], not r["followed"],
                                 -max(x.get("attention", 0.0) for x in r["readings"].values()),
                                 -max(x["mentions"] for x in r["readings"].values()), r["symbol"]))
        return {
            "sources": [{"key": source, "title": about.title, "site": about.site, "keyed": about.keyed,
                         **_source_state(lists.get(source)), "error": self.errors.get(source, "")}
                        for source, about in SOURCES.items()],
            "own_error": self.errors.get(OWN, ""), "key": bool(self._key()), "poll_minutes": self.cfg.social_poll_minutes,
            "requests_left": self.requests_left if self.resets_at is None or now < self.resets_at else None,
            "stocks": len(rows), "rows": rows[:PAGE_ROWS],
        }
