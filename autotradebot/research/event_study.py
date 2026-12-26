"""Event studies on daily candles: what a stock did over the sessions after something became known.

The replay re-tests the chart setups and nothing else. This bench takes any table of events - a
stock, the moment the information was public, a side and a tag - and treats every one alike:

* **entry** at the open of the first session that opens after the information was public, never the
  session it came out in. The bench can only go by the time it is given. One that is too late puts
  an event on a later day; one that is too early lets a test trade before the market knew, and
  counts the jump on the news as profit. SEC's list of filings shows new ones four or five hours
  early: read filing times through :mod:`..signals.accepted`, or set ``lead_minutes`` to the most
  they can be early by;
* **exit** at the close of the 1st, 3rd and 5th session, the entry session being the 1st. A stock
  that is halted over an exit is left at its next close, and one that never trades again at its
  last: what happens after the entry can't take a trade out of the count;
* **the market taken out**: SPY's move over the same sessions is subtracted, so a long in a rising
  market earns nothing for being long (Aronson, *Evidence-Based Technical Analysis*, ch. 1);
* **costs**: half a spread and the broker's commission, each way (Carver, *Systematic Trading*,
  ch. 12: costs are the one number known in advance);
* **ranges from runs of whole weeks**: events bunch - earnings seasons, days when the whole market
  moves - and a trade held five sessions is mostly still open the week after, so neighbouring weeks
  share days. Every range and every chance of luck comes from resampling runs of four calendar
  weeks in a row, not single trades and not single weeks.

Daily candles are on today's split scale: IBKR adjusts them for every split up to the day they were
downloaded. What a trade made comes out the same, but a price is not what people saw. A stock that
was 60 cents before it put thirty shares into one has a candle of 18 dollars, so a floor of 5 dollars
lets it in because of a split that had not happened yet - and such splits follow a collapse - and its
commission looks a tenth of what it was. A rule with a price in it needs the price of the day, and
``price_then`` among the events' columns gives it to the commission.

Results are fractions of the position's value: 0.004 is 0.4%.

A real test is an :class:`EventTest`. Its rule is written to the ledger (:mod:`.ledger`) before it
runs, with a hash of the events and prices it is for, once it has been tried on made-up prices.
:func:`run` refuses a rule the ledger has not seen, one that has its result, and other inputs. The
pieces underneath (:func:`outcomes`, :func:`describe`, :func:`compare`, :func:`verdict`) are open,
for made-up data and for recounting a result by another route.
"""

from __future__ import annotations

import bisect
import dataclasses
import datetime as dt
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from ..data.bars import DailyBarStore
from ..util import clock
from .ledger import AlreadyRun, Ledger, LedgerError, NotRegistered, Source, code_hashes, rule_hash, stocks_hash
from .significance import SEED

NY = "America/New_York"
COLUMNS = ("symbol", "known_at", "side", "tag")
SIDES = {1: 1, -1: -1, "long": 1, "short": -1}
PASS, FAIL, CANNOT_SAY = "PASS", "FAIL", "CANNOT SAY"
_LONGEST_WAIT = 5                           # calendar days from the news to the entry; a holiday weekend takes four
_CHUNK = 1000                               # resamples worked out at a time, to stay small in memory
_MOST_DRAWS = 2_000_000                     # the most resamples made for a bar that many earlier tests have lowered


@dataclass(frozen=True)
class Settings:
    horizons: Tuple[int, ...] = (1, 3, 5)   # exits: the close of this many sessions, the entry session included
    half_spread_bps: float = 7.0            # paid on the way in and again on the way out
    commission_per_share: float = 0.005     # IBKR's fixed commission on each order: this much a share...
    commission_min: float = 1.0             # ...at least this much...
    commission_max_pct: float = 1.0         # ...and at most this % of the order's value (0 = no cap)
    position_usd: float = 10_000.0          # the position the commission is worked out on
    lead_minutes: float = 0.0               # how long before an open it must be public: the most a time can be early by
    draws: int = 10_000                     # resamples of the calendar
    block_weeks: int = 4                    # ...in runs of this many weeks in a row: a trade runs on into the next week
    shuffles: int = 1_000                   # reshuffles of the tags, for the "not something else" mark
    seed: int = SEED
    alpha: float = 0.05                     # the chance of luck a first test may have; the k-th test's is alpha / k


@dataclass(frozen=True)
class Decides:
    """What decides a test, fixed with its rule."""
    tag: str                                # the group the question is about
    control: Optional[str] = None           # the group it has to beat (None: it has to beat zero)
    horizon: int = 5                        # the one exit that decides; the others are reported
    strata: Tuple[str, ...] = ()            # event columns the tag must not merely stand in for
    min_events: int = 300                   # fewer than this in a group: "cannot say"
    min_weeks: int = 40                     # nor with events in fewer weeks than this: too few to resample


@dataclass(frozen=True)
class EventTest:
    """One question, with everything that is fixed before it is answered."""
    question: str                           # in plain words
    sources: Tuple[Source, ...]             # the rule's code: the files or functions that build the events
    first_session: dt.date                  # no trade is entered before this session...
    last_session: dt.date                   # ...and no price after this one is read
    stocks: Tuple[str, ...]
    decides: Decides
    settings: Settings = Settings()

    def fixed(self) -> Dict[str, Any]:
        return {"settings": dataclasses.asdict(self.settings), "decides": dataclasses.asdict(self.decides),
                "first_session": self.first_session.isoformat(), "last_session": self.last_session.isoformat(),
                "stocks": stocks_hash(self.stocks)}

    def code(self) -> Tuple[Source, ...]:
        """The rule's own code, and this bench's: a change to how trades are entered, left or
        charged is a change to the rule."""
        return (*self.sources, Path(__file__))

    def rule(self) -> str:
        return rule_hash(self.code(), self.fixed())


# ---- from events to outcomes ---------------------------------------------- #
def week_of(day: dt.date) -> str:
    """The Monday of ``day``'s week: the block that is resampled whole."""
    return (day - dt.timedelta(days=day.weekday())).isoformat()


def daily_candles(directory: Path, symbols: Iterable[str]) -> Dict[str, pd.DataFrame]:
    """The daily candles on disk for ``symbols`` (nothing is downloaded)."""
    return DailyBarStore(Path(directory)).frames(symbols)


def _prices(frame: pd.DataFrame) -> Tuple[Dict[dt.date, int], np.ndarray, np.ndarray]:
    return ({d: i for i, d in enumerate(frame.index.date)}, frame["open"].to_numpy(float),
            frame["close"].to_numpy(float))


def _good(price: float) -> bool:
    return bool(np.isfinite(price) and price > 0)


def _known_at(events: pd.DataFrame) -> pd.DatetimeIndex:
    """When each event was public, in UTC."""
    stamps = [pd.Timestamp(moment) for moment in events["known_at"]]
    if any(moment.tzinfo is None for moment in stamps):
        raise ValueError("known_at needs a time zone: the moment the information was public")
    return pd.DatetimeIndex([moment.tz_convert("UTC") for moment in stamps])


def _way_out(closing: Sequence[dt.date], due: dt.date) -> Tuple[dt.date, str]:
    """The session a trade is left on that is ``due`` out on a certain one, from the days its stock has a close:
    that session, or the next with a close, or the last one when there is none after it."""
    at = bisect.bisect_left(closing, due)
    if at == len(closing):
        return closing[-1], "ended early"
    return closing[at], "" if closing[at] == due else "left late"


def round_trip_cost(entry_price: float, settings: Settings) -> float:
    """What getting in and out costs, as a fraction of the position: half a spread each way and the
    commission on the shares ``position_usd`` buys at ``entry_price``, charged twice. The commission
    goes by the share, so the price has to be the one people paid on the day, not one that a later
    split has rescaled."""
    shares = settings.position_usd / entry_price
    fee = max(shares * settings.commission_per_share, settings.commission_min)
    if settings.commission_max_pct > 0:
        fee = min(fee, settings.position_usd * settings.commission_max_pct / 100.0)
    return 2.0 * (settings.half_spread_bps / 1e4 + fee / settings.position_usd)


def outcomes(events: pd.DataFrame, candles: Mapping[str, pd.DataFrame], market: pd.DataFrame,
             settings: Settings = Settings()) -> Tuple[pd.DataFrame, Dict[str, Dict[str, int]]]:
    """What each event made. ``events``: ``symbol``, ``known_at`` (a time with its zone), ``side``
    (1 / -1 or "long" / "short"), ``tag``; any other column is carried through. ``price_then``, if
    there is such a column, is what a share really cost at the time, for the commission: needed where
    the stock has split since (blank: the candle's open is that price). ``candles``: daily candles by
    symbol; ``market``: SPY's. Returns one row per event that could be entered, and a count of those
    that could not, by tag and reason. Per exit ``h``:

    * ``raw_h``    the move from the entry open to that close, in the trade's direction;
    * ``market_h`` SPY's move over the same sessions, in the trade's direction;
    * ``net_h``    ``raw_h`` less costs;
    * ``edge_h``   ``raw_h`` less the market, less costs - the figure tests are judged on.

    ``market``'s candles are the calendar, so they have to begin before the first event. One that
    was public before they do is left out, as is one whose next session on file is more than
    ``_LONGEST_WAIT`` days off (a hole in them): it would be entered long after the news.

    An event that was entered has every exit, so all of them describe the same trades. When its
    stock has no close on the session an exit is due, it is left at the next close there is, or at
    the last one if it never trades again; ``exit_moved`` then says "left late" or "ended early".
    To leave such a trade out would let what happened after the entry decide what is counted -
    takeovers, halts and collapses - and those follow news. (Candles that were not brought up to
    date look the same, so a result counts its moved exits by tag.)"""
    missing = [c for c in COLUMNS if c not in events.columns]
    if missing:
        raise ValueError(f"the events need these columns: {missing}")
    horizons = tuple(sorted(int(h) for h in settings.horizons))
    if not horizons or horizons[0] < 1:
        raise ValueError("exits are counted in sessions, from 1")
    if settings.lead_minutes < 0:
        raise ValueError("lead_minutes cannot be below zero: it would enter before the information was public")
    known = _known_at(events)
    bad_side = [s for s in pd.unique(events["side"]) if s not in SIDES]
    if bad_side:
        raise ValueError(f"side is 1 / -1 or 'long' / 'short', not {bad_side[:3]}")
    price_then = np.full(len(events), np.nan)
    if "price_then" in events.columns:
        price_then = pd.to_numeric(events["price_then"]).to_numpy(float)
        if ((price_then <= 0) | np.isinf(price_then)).any():
            raise ValueError("price_then is what a share cost at the time: above zero, or blank")
    known_ns = known.asi8 + int(settings.lead_minutes * 60 * 1e9)
    known_days = known.tz_convert(NY).date

    days: List[dt.date] = list(market.index.date)
    opens_ns = np.array([pd.Timestamp(dt.datetime.combine(d, clock.OPEN), tz=NY).value for d in days], dtype="int64")
    market_at, market_open, market_close = _prices(market)
    extra = [c for c in events.columns if c not in COLUMNS]
    dropped: Dict[str, Dict[str, int]] = {}
    books: Dict[str, Tuple[Dict[dt.date, int], np.ndarray, np.ndarray, List[dt.date]]] = {}
    rows: List[Dict[str, Any]] = []

    def drop(reason: str) -> None:
        reasons = dropped.setdefault(str(record["tag"]), {})
        reasons[reason] = reasons.get(reason, 0) + 1

    first_open = np.searchsorted(opens_ns, known_ns, side="right")       # the first open strictly after
    for n, record in enumerate(events.to_dict("records")):
        start = int(first_open[n])
        if start >= len(days):
            drop("public after the last session's open")
            continue
        if start + horizons[-1] - 1 >= len(days):
            drop("the last exit is after the last session")
            continue
        entry_day = days[start]
        if start == 0:
            drop("public before the first session on file")
            continue
        if (entry_day - known_days[n]).days > _LONGEST_WAIT:
            drop("no session on file within five days of it")
            continue
        symbol = record["symbol"]
        if symbol not in books:
            frame = candles.get(symbol)
            at, opens, closes = _prices(frame) if frame is not None and len(frame) else ({}, np.array([]), np.array([]))
            books[symbol] = at, opens, closes, sorted(
                d for d, i in at.items() if _good(closes[i]) and d in market_at and _good(market_close[market_at[d]]))
        at, opens, closes, closing = books[symbol]
        if entry_day not in at or not _good(opens[at[entry_day]]) or not _good(market_open[market_at[entry_day]]):
            drop("no candle on the entry session")
            continue
        if not closing or closing[-1] < entry_day:
            drop("no close after the entry")
            continue
        ways_out = [_way_out(closing, days[start + h - 1]) for h in horizons]
        side = SIDES[record["side"]]
        entry, market_entry = opens[at[entry_day]], market_open[market_at[entry_day]]
        cost = round_trip_cost(entry if np.isnan(price_then[n]) else price_then[n], settings)
        row: Dict[str, Any] = {"symbol": symbol, "known_at": known[n], "side": side, "tag": record["tag"],
                               "entry_day": entry_day, "week": week_of(entry_day), "entry": float(entry),
                               "cost": cost, "exit_moved": min((moved for _, moved in ways_out if moved), default=""),
                               **{c: record[c] for c in extra}}
        for h, (day, _) in zip(horizons, ways_out):
            raw = side * (closes[at[day]] / entry - 1.0)
            with_market = side * (market_close[market_at[day]] / market_entry - 1.0)
            row.update({f"exit_day_{h}": day, f"raw_{h}": raw, f"market_{h}": with_market,
                        f"net_{h}": raw - cost, f"edge_{h}": raw - with_market - cost})
        rows.append(row)
    return pd.DataFrame(rows), dropped


# ---- averages, with ranges from runs of whole weeks ------------------------ #
def _resampled(groups: Sequence[pd.DataFrame], column: str, settings: Settings) -> np.ndarray:
    """The average of ``column`` in each group, over ``settings.draws`` resamples of the calendar -
    the same weeks drawn for every group, so the groups can be compared draw by draw. A draw that
    leaves a group without an event has no average for it (nan).

    The calendar is drawn in runs of ``settings.block_weeks`` weeks in a row, its end joined to its
    start. A trade entered on a Tuesday is still open the next Monday, so two neighbouring weeks
    hold some of the same days, and weeks drawn one by one as if they had nothing in common give a
    range that is too narrow. Weeks without an event keep their place in the calendar.

    Only a few runs fit into a short calendar, and averages of so few spread too little around the
    average of them all, by the factor sqrt(1 - run / weeks); each draw is moved away from it to
    make up for that. Below forty weeks (``Decides.min_weeks``) it isn't enough: on made-up trades
    without an edge, 20 to 26 weeks passed a 5% bar 6 to 9% of the time."""
    monday = [dt.date.fromisoformat(w) for g in groups for w in pd.unique(g["week"])]
    first = min(monday)
    weeks = (max(monday) - first).days // 7 + 1
    out = np.full((settings.draws, len(groups)), np.nan)
    if weeks < 2:
        return out                                                     # one week says nothing about the others
    run = max(1, min(int(settings.block_weeks), weeks // 4))           # a short calendar: at least four runs
    runs = -(-weeks // run)
    last = weeks - (runs - 1) * run                                    # the last run is cut to the calendar's length
    sums = []
    for group in groups:
        at = group["week"].map(lambda w: (dt.date.fromisoformat(w) - first).days // 7).to_numpy()
        total = np.bincount(at, weights=group[column].to_numpy(float), minlength=weeks)
        count = np.bincount(at, minlength=weeks).astype(float)
        ahead = (np.arange(weeks)[:, None] + np.arange(run)) % weeks    # the weeks of the run that starts at each week
        sums.append([(x[ahead].sum(axis=1), x[ahead[:, :last]].sum(axis=1)) for x in (total, count)])
    widen = np.sqrt(weeks / (weeks - run))
    rng = np.random.default_rng(settings.seed)
    for begin in range(0, settings.draws, _CHUNK):
        size = min(_CHUNK, settings.draws - begin)
        starts = rng.integers(0, weeks, size=(size, runs))
        for k, group in enumerate(groups):
            total, count = (whole[starts[:, :-1]].sum(axis=1) + cut[starts[:, -1]] for whole, cut in sums[k])
            with np.errstate(invalid="ignore", divide="ignore"):
                average = total / count
            middle = float(group[column].mean())
            out[begin:begin + size, k] = middle + (average - middle) * widen
    return out


def _chance(draws: np.ndarray) -> float:
    """The share of resamples that were not above zero - how often luck alone would leave nothing.
    Not rounded: after many tests the bar it is held against is smaller than a rounding step."""
    draws = draws[np.isfinite(draws)]
    return float((np.sum(draws <= 0) + 1) / (len(draws) + 1))


def _range(draws: np.ndarray) -> List[float]:
    draws = draws[np.isfinite(draws)]
    return [float(v) for v in np.percentile(draws, [2.5, 97.5])] if len(draws) else [float("nan")] * 2


def describe(table: pd.DataFrame, column: str, settings: Settings = Settings()) -> Dict[str, Any]:
    """One group's average of ``column``, the range the true average is likely in (95%, runs of whole
    weeks resampled) and the chance a true average of zero or less would look like this."""
    if not len(table):
        return {"events": 0}
    values = table[column].to_numpy(float)
    draws = _resampled([table], column, settings)[:, 0]
    return {"events": int(len(table)), "stocks": int(table["symbol"].nunique()),
            "weeks": int(table["week"].nunique()), "average": float(values.mean()), "range": _range(draws),
            "chance_of_luck": _chance(draws), "share_above_zero": float((values > 0).mean())}


def compare(group: pd.DataFrame, control: pd.DataFrame, column: str,
            settings: Settings = Settings()) -> Dict[str, Any]:
    """How far ``group``'s average of ``column`` is above ``control``'s, with its range and the
    chance that luck alone would put it there."""
    if not len(group) or not len(control):
        return {}
    draws = _resampled([group, control], column, settings)
    gap = draws[:, 0] - draws[:, 1]
    return {"gap": float(group[column].mean() - control[column].mean()), "range": _range(gap),
            "chance_of_luck": _chance(gap)}


def without_the_best(group: pd.DataFrame, column: str) -> Dict[str, Any]:
    """The group's average once its best stock and its best week - the ones whose events add up to
    the most - are both taken out. An edge that lives in one name or one week is not an edge."""
    if not len(group):
        return {"events": 0}
    best_stock = group.groupby("symbol")[column].sum().idxmax()
    best_week = group.groupby("week")[column].sum().idxmax()
    rest = group[(group["symbol"] != best_stock) & (group["week"] != best_week)][column]
    return {"events": int(len(rest)), "average": float(rest.mean()) if len(rest) else None,
            "best_stock": best_stock, "best_week": best_week}


def shuffled_gaps(group: pd.DataFrame, control: pd.DataFrame, column: str, strata: Sequence[str] = (),
                  settings: Settings = Settings()) -> np.ndarray:
    """The gap between the two groups when the tags are dealt out again at random among the events
    of the same week (and the same value of every ``strata`` column), ``settings.shuffles`` times.
    If the tag only stands in for the week or for a stratum - bigger moves, say - the shuffled
    gaps come out as large as the real one."""
    both = pd.concat([group, control], ignore_index=True)
    if strata and both[list(strata)].isna().any().any():
        raise ValueError(f"an event has no value in {list(strata)}: it cannot be matched to its like")
    tagged = np.arange(len(both)) < len(group)
    values = both[column].to_numpy(float)
    cell = both.groupby(["week", *strata], sort=False).ngroup().to_numpy()
    by_cell = np.argsort(cell, kind="stable")
    starts = np.r_[0, np.flatnonzero(np.diff(cell[by_cell])) + 1]
    sizes = np.diff(np.r_[starts, len(both)])
    rank = np.arange(len(both)) - np.repeat(starts, sizes)             # each event's place within its cell
    take = rank < np.repeat(np.add.reduceat(tagged[by_cell].astype(int), starts), sizes)
    rng = np.random.default_rng(settings.seed + 1)
    out = np.empty(settings.shuffles)
    for k in range(settings.shuffles):
        order = np.lexsort((rng.random(len(both)), cell))             # cell by cell, each in a random order
        dealt = np.zeros(len(both), dtype=bool)
        dealt[order] = take
        out[k] = values[dealt].mean() - values[~dealt].mean()
    return out


def verdict(table: pd.DataFrame, decides: Decides, settings: Settings = Settings(), tests: int = 1) -> Dict[str, Any]:
    """The marks a test passes or fails, on ``edge`` at the exit that decides.

    1. **More than luck**: the group beats its control (or zero, without one), and the chance of
       luck is no more than ``alpha`` divided by ``tests`` - every test already made on the same
       sessions lowers the bar, because the more rules are tried the luckier the best one looks.
       That is this test's own bar, not a share of one ``alpha`` for all of them: the allowances of
       ten tests add up to 15%, and the chance that one of ten worthless rules meets it is 14%.
    2. **Makes money**: the group's own average is above zero after costs.
    3. **Not something else** (with a control): the gap beats 95% of reshuffles of the tags within
       the same week and strata.
    4. **Not one stock or week**: still above zero without its best stock and its best week.

    Too few events in a group, or events in too few weeks, is "cannot say", which is not a pass. So is
    a test no result could have passed: ``note`` then says why. A bar that many tests have lowered
    is met with more resamples than ``draws``, so that a real edge can still get under it."""
    column = f"edge_{decides.horizon}"
    if column not in table.columns:
        raise ValueError(f"no exit after {decides.horizon} sessions in these outcomes")
    group = table[table["tag"] == decides.tag]
    control = table[table["tag"] == decides.control] if decides.control is not None else None
    bar = settings.alpha / max(1, int(tests))
    # enough resamples for the bar to be worth twenty of them, or the chance of luck is too coarse to be held against it
    finer = dataclasses.replace(settings, draws=max(settings.draws, min(int(np.ceil(20 / bar)), _MOST_DRAWS)))
    own = describe(group, column, settings if control is not None else finer)
    out: Dict[str, Any] = {"decided_on": column, "tag": decides.tag, "control": decides.control, "group": own,
                           "tests_on_these_sessions": int(tests), "bar": bar, "resamples": finer.draws}
    sizes = [len(group)] + ([len(control)] if control is not None else [])
    if min(sizes) == 0:
        return {**out, "note": "a group is empty", "enough_events": False, "verdict": CANNOT_SAY}
    marks: Dict[str, bool] = {}
    cannot: List[str] = []
    if 1.0 / (finer.draws + 1) > bar:
        cannot.append(f"no result could pass after {tests:,} tests on these sessions: the bar is below the smallest "
                      f"chance of luck that {finer.draws:,} resamples can show")
    if control is not None:
        gap = compare(group, control, column, finer)
        shuffled = shuffled_gaps(group, control, column, decides.strata, settings)
        beat = float(np.percentile(shuffled, 95))
        out.update(control_group=describe(control, column, settings), gap=gap, chance_of_luck=gap["chance_of_luck"],
                   shuffled={"95th": beat, "average": float(shuffled.mean()),
                             "share_at_or_above_the_gap": float((shuffled >= gap["gap"]).mean())})
        marks["1 more than luck"] = bool(gap["gap"] > 0 and gap["chance_of_luck"] <= bar)
        marks["2 makes money after costs"] = bool(own["average"] > 0)
        marks["3 not something else"] = bool(gap["gap"] > beat)
        if pd.concat([group, control]).groupby(["week", *decides.strata])["tag"].nunique().max() < 2:
            cannot.append("the two groups share no week and stratum, so the tags cannot be dealt out again")
    else:
        out["chance_of_luck"] = own["chance_of_luck"]
        marks["1 more than luck"] = bool(own["average"] > 0 and own["chance_of_luck"] <= bar)
        marks["2 makes money after costs"] = bool(own["average"] > 0)
    rest = without_the_best(group, column)
    marks["4 not one stock or week"] = bool(rest["events"] > 0 and rest["average"] > 0)
    weeks = min(own["weeks"], out["control_group"]["weeks"] if control is not None else own["weeks"])
    enough = bool(min(sizes) >= decides.min_events)
    if not enough:
        cannot.append(f"a group has {min(sizes)} events, fewer than the {decides.min_events} asked for")
    if weeks < decides.min_weeks:
        cannot.append(f"a group has events in {weeks} weeks, fewer than the {decides.min_weeks} asked for")
    if not rest["events"]:
        cannot.append("nothing is left of the group without its best stock and its best week")
    if cannot:
        out["note"] = "; ".join(cannot)
    out.update(without_the_best=rest, marks=marks, enough_events=enough,
               verdict=CANNOT_SAY if cannot else (PASS if all(marks.values()) else FAIL))
    return out


def every_exit(table: pd.DataFrame, settings: Settings = Settings()) -> Dict[str, Any]:
    """Each tag at each exit: the edge with its range, and beside it the same trades with the
    market left in and before costs. Reported with a result; decides nothing."""
    out: Dict[str, Any] = {}
    for tag, group in table.groupby("tag", sort=True):
        out[str(tag)] = {}
        for h in sorted(settings.horizons):
            out[str(tag)][f"{h} sessions"] = {
                **describe(group, f"edge_{h}", settings), "market_left_in": float(group[f"net_{h}"].mean()),
                "before_costs": float((group[f"edge_{h}"] + group["cost"]).mean())}
    return out


# ---- the one door a real test goes through --------------------------------- #
SideLines = Callable[[pd.DataFrame], Mapping[str, Any]]
CANDLES, SPY, EVENTS = "candles", "SPY", "events"


def _what_it_reads(test: EventTest, events: pd.DataFrame, candles: Mapping[str, pd.DataFrame], market: pd.DataFrame,
                   ) -> Tuple[Dict[str, pd.DataFrame], pd.DataFrame, Dict[str, str]]:
    """The candles a run of ``test`` reads - those of the events' stocks and SPY's, up to the last session - and a
    hash each of the events, the candles and SPY. Of a candle only the day, the open and the close are read."""
    strangers = sorted(set(events["symbol"]) - set(test.stocks))
    if strangers:
        raise LedgerError(f"{len(strangers)} stocks among the events are not in the test: {strangers[:5]}")
    last = pd.Timestamp(test.last_session)
    upto = lambda frame: frame[frame.index.tz_localize(None).normalize() <= last]     # noqa: E731
    read = {s: upto(candles[s]) for s in sorted(set(events["symbol"])) if candles.get(s) is not None}
    spy = upto(market)

    def prices(frames: Mapping[str, pd.DataFrame]) -> str:
        seen = hashlib.sha256()
        for symbol, frame in frames.items():
            seen.update(f"{symbol} {len(frame)}\n".encode("utf-8"))
            seen.update(np.array([d.toordinal() for d in frame.index.date], dtype="<i8").tobytes())
            seen.update(frame[["open", "close"]].to_numpy("<f8").tobytes())
        return seen.hexdigest()

    told = events.assign(known_at=[moment.isoformat() for moment in _known_at(events)])
    text = told[sorted(told.columns)].to_csv(index=False, na_rep="(blank)", lineterminator="\n")
    return read, spy, {EVENTS: hashlib.sha256(text.encode("utf-8")).hexdigest(), CANDLES: prices(read),
                       SPY: prices({SPY: spy})}


def _answer(test: EventTest, settings: Settings, events: pd.DataFrame, candles: Mapping[str, pd.DataFrame],
            market: pd.DataFrame, tests: int) -> Tuple[Dict[str, Any], pd.DataFrame]:
    """The verdict on ``test`` with all that is reported beside it, and the outcomes it was worked out from."""
    table, dropped = outcomes(events, candles, market, settings)
    if len(table) and min(table["entry_day"]) < test.first_session:
        raise LedgerError("an event is entered before the test's first session: nothing was written")
    result = verdict(table, test.decides, settings, tests=tests) if len(table) else {}
    if not result or result.get("note") == "a group is empty":
        raise LedgerError("a group has no events, which only broken inputs cause: nothing was written, "
                          "and the test has not been run")
    moved = table[table["exit_moved"] != ""].groupby("tag")["exit_moved"]
    result.update(events_given=int(len(events)), events_traded=int(len(table)), left_out=dropped,
                  moved_exits={str(tag): how.value_counts().to_dict() for tag, how in moved},
                  every_exit=every_exit(table, settings))
    return result, table


def _reported(side_lines: SideLines, table: pd.DataFrame) -> Dict[str, Any]:
    """What ``side_lines`` says about the outcomes, as it goes into the ledger."""
    return json.loads(json.dumps(dict(side_lines(table)), default=str))


def _made_up(frames: Mapping[str, pd.DataFrame], seed: int) -> Dict[str, pd.DataFrame]:
    """Prices drawn at random on the same days as ``frames``, whose own prices are not looked at."""
    rng = np.random.default_rng(seed)
    out: Dict[str, pd.DataFrame] = {}
    for symbol, frame in frames.items():
        close = 50.0 * np.exp(np.cumsum(rng.normal(0.0, 0.02, len(frame))))
        out[symbol] = pd.DataFrame({"open": np.r_[50.0, close][:len(frame)], "close": close}, index=frame.index)
    return out


def _try_out(test: EventTest, events: pd.DataFrame, candles: Mapping[str, pd.DataFrame], market: pd.DataFrame,
             tests: int, side_lines: Optional[SideLines]) -> None:
    """Refuse a test that could not be run, or could only answer "cannot say", by running it from end to
    end on made-up prices: the real events on their real days, and nothing about what they made."""
    settings, longest = test.settings, max(test.settings.horizons, default=0)
    if type(test.first_session) is not dt.date or type(test.last_session) is not dt.date:
        raise LedgerError("the first and last session are plain dates (datetime.date), without a time")
    if test.first_session > test.last_session:
        raise LedgerError("the first session is after the last")
    if not test.stocks:
        raise LedgerError("the test names no stocks")
    if test.decides.horizon not in settings.horizons:
        raise LedgerError(f"the exit that decides, after {test.decides.horizon} sessions, is not among the exits "
                          f"{list(settings.horizons)}")
    if settings.block_weeks * 5 < 2 * longest:
        raise LedgerError(f"trades held {longest} sessions need resamples in longer runs of weeks than "
                          f"{settings.block_weeks}: twice as long as the trade at least (Settings.block_weeks)")
    quick = dataclasses.replace(settings, draws=min(settings.draws, 200), shuffles=min(settings.shuffles, 20))
    prices, spy = _made_up(candles, settings.seed), _made_up({SPY: market}, settings.seed + 1)[SPY]
    result, table = _answer(test, quick, events, prices, spy, tests)
    if result["verdict"] == CANNOT_SAY:
        raise LedgerError(f"this test could only answer 'cannot say': {result['note']}")
    if side_lines is not None:
        _reported(side_lines, table)


def register(test: EventTest, ledger: Ledger, events: pd.DataFrame, candles: Mapping[str, pd.DataFrame],
             market: pd.DataFrame, side_lines: Optional[SideLines] = None,
             files: Optional[Mapping[str, str]] = None, note: str = "") -> Dict[str, Any]:
    """Write a test's rule to the ledger, with a hash of what it will be run on: give it the same
    inputs as :func:`run`. No result is worked out from them. First the rule is tried on made-up
    prices, side lines and all: a slip found only at the run would have to be put right in the
    rule, and that is another test, which lowers the bar for the one real run."""
    try:
        read, spy, hashes = _what_it_reads(test, events, candles, market)
        _try_out(test, events, read, spy, ledger.tests_on(test.first_session, test.last_session) + 1, side_lines)
    except LedgerError:
        raise
    except Exception as exc:
        raise LedgerError(f"the test cannot be run as it stands ({type(exc).__name__}: {exc}): nothing was written, "
                          "and it has not been counted") from exc
    return ledger.write_rule(question=test.question, rule=test.rule(), code=code_hashes(test.code()),
                             settings=test.fixed(), first_session=test.first_session,
                             last_session=test.last_session, stocks=test.stocks, inputs=hashes, files=files, note=note)


def run(test: EventTest, ledger: Ledger, events: pd.DataFrame, candles: Mapping[str, pd.DataFrame],
        market: pd.DataFrame, side_lines: Optional[SideLines] = None) -> Tuple[Dict[str, Any], pd.DataFrame]:
    """Run a test once and write its result to the ledger; returns the result line and the
    outcomes it was worked out from. Refuses a rule the ledger has not seen - one whose code,
    settings, sessions or stocks differ in any way from what was written down - a rule that has its
    result, and events or prices that are not the ones it was registered with. No price after the
    test's last session is read. ``side_lines``: given the outcomes, returns whatever else is
    reported with the result and decides nothing; it belongs to the rule's code. When it fails, the
    result is written with the error in its place: it can be worked out again from the outcomes."""
    rule = test.rule()
    written = ledger.rule(rule)
    if written is None:
        raise NotRegistered(f"this rule ({rule[:16]}) was not written to the ledger first - or its code, settings, "
                            "sessions or stocks have changed since it was")
    if ledger.result(rule) is not None:
        raise AlreadyRun(f"rule {rule[:16]} has its result: a rule runs once")
    read, spy, hashes = _what_it_reads(test, events, candles, market)
    changed = [name for name, seen in hashes.items() if seen != (written.get("inputs") or {}).get(name)]
    if changed:
        raise LedgerError(f"not what the rule was registered with: {', '.join(changed)}. Nothing was worked out or "
                          "written. Run it on the same events and candles; on others it is another test")
    result, table = _answer(test, test.settings, events, read, spy, written["tests_on_these_sessions"])
    result["inputs"] = hashes
    if side_lines is not None:
        try:
            result["reported, deciding nothing"] = _reported(side_lines, table)
        except Exception as exc:                            # the verdict stands, and the rule has had its one run
            result["reported, deciding nothing"] = {"could not be worked out": f"{type(exc).__name__}: {exc}"}
    return ledger.write_result(rule, result), table
