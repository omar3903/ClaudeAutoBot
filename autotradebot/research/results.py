"""The Results page: what the trading has really made, session by session, one account at a time.

The P/L summary used to add every closed trade of every account into one total, before commissions.
This reads the same trade records and says, for each account apart - the IBKR paper account is not
the built-in simulator, nor another IBKR paper account - and for each session a trade closed in:

* how many trades closed, and what they made **before** commissions (gross);
* the commissions: the ones on record, and - for an order at a broker with none on record - an
  **estimate** at IBKR's fixed rate, marked as an estimate wherever it is shown. IBKR keeps only the
  current day's executions, so a fee the app didn't record at the time can't be had afterwards;
* what was left **after** them (net), as money, as a percentage of what the account was worth when
  the session opened, and in R;
* the running total.

Under the sessions, each setup's trades at that account: their average R, and beside it what an
average R leaves out - the R per dollar risked and the dollars a session (money_record).

And two yardsticks to hold any result against, on the same starting capital (yardsticks): holding
the S&P 500 fund, and the fund bought at each open and sold at each close. They go on the Results
page - over every session from an account's first closed trade to its last, the ones in between
without one too - on each session's report and on the replay's.

A record the owner marked as left out of statistics is counted in none of it; each session says how
many it leaves out and what they came to, and the page can count them again.

Everything here is arithmetic on rows the caller read: nothing reaches the database or a broker.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..util import clock

#: the built-in simulator's venue: its trades pay what it charges, so none of its fees is ever an estimate
SIMULATOR = "paper"


@dataclass(frozen=True)
class FeeRate:
    """IBKR's fixed commission on one order of US stock: so much a share, at least so much an order, and at
    most a percentage of the order's value - the cap wins even over the minimum. The replay charges the same
    (research/replay.py _commission), from the same settings."""
    per_share: float = 0.005
    minimum: float = 1.0
    max_pct: float = 1.0

    @classmethod
    def from_config(cls, costs: Any) -> "FeeRate":
        """``costs``: the replay's settings (config.replay), which hold the rate the app assumes."""
        return cls(per_share=float(costs.commission_per_share), minimum=float(costs.commission_min),
                   max_pct=float(costs.commission_max_pct))

    def order(self, shares: float, price: float) -> float:
        shares, price = abs(float(shares or 0.0)), float(price or 0.0)
        if shares <= 0 or price <= 0 or self.per_share <= 0:
            return 0.0
        fee = max(shares * self.per_share, self.minimum)
        if self.max_pct > 0:
            fee = min(fee, shares * price * self.max_pct / 100.0)
        return fee


def _shares(t: Mapping[str, Any]) -> float:
    """The shares the position was entered with - a record's quantity shrinks as parts come off."""
    return abs(float(t.get("initial_quantity") or t.get("quantity") or 0.0))


def estimated_fees(t: Mapping[str, Any], rate: FeeRate) -> float:
    """What a trade's orders with no commission on record would have cost at ``rate``: one order for each such
    fill (the entry, and every exit - a position taken off in parts paid for each part), or the entry and one exit
    when the record has no fills on file. A trade can have the fee of one order and not of another: shares found
    gone on a later session are booked with none. Fees kept on the trade and on none of its fills can't be put
    down to an order, so they count as the whole of them: nothing is estimated."""
    fills, fees = t.get("fills") or [], float(t.get("fees") or 0.0)
    if abs(fees - sum(float(f.get("commission") or 0.0) for f in fills)) > 0.005:
        return 0.0
    if fills:
        return sum(rate.order(f.get("quantity") or 0.0, f.get("price") or 0.0) for f in fills
                   if not f.get("commission"))
    exit_price = t.get("exit_avg_price") or t.get("exit_price") or 0.0
    return rate.order(_shares(t), t.get("entry_price") or 0.0) + rate.order(_shares(t), exit_price)


def dollars_at_risk(t: Mapping[str, Any]) -> float:
    """What the trade stood to lose at its original stop: the shares entered with times the distance from the
    entry to that stop. 0 for a record with no stop of its own (a pair's leg)."""
    stop = t.get("initial_stop_price") or t.get("stop_price")
    if not stop or not t.get("entry_price"):
        return 0.0
    return abs(float(t["entry_price"]) - float(stop)) * _shares(t)


def costed(t: Mapping[str, Any], rate: FeeRate) -> Dict[str, Any]:
    """One closed trade's money: before commissions, the commissions, and after them. A record's P/L is kept
    after the fees on record, so they are added back for the gross. An order at a broker with no fee on record
    gets an estimate (``fees_est``), which comes off the net and the R the way a recorded fee would have."""
    pl, fees = float(t.get("realized_pl") or 0.0), float(t.get("fees") or 0.0)
    venue = t.get("broker") or SIMULATOR
    estimate = estimated_fees(t, rate) if venue != SIMULATOR else 0.0
    risk, r = dollars_at_risk(t), t.get("r_multiple")
    return {"gross": pl + fees, "fees": fees, "fees_est": estimate, "net": pl - estimate, "risk": risk,
            "r": None if r is None else float(r) - (estimate / risk if risk else 0.0)}


def session_of(t: Mapping[str, Any]) -> Optional[dt.date]:
    """The session a closed trade belongs to: the one its exit was booked in - a close booked on a weekend or a
    holiday belongs to the session before it, as the P/L summary has it."""
    stamp = t.get("exit_time")
    if not stamp:
        return None
    at = stamp if isinstance(stamp, dt.datetime) else dt.datetime.fromisoformat(str(stamp))
    return clock.session_date(at.replace(tzinfo=dt.timezone.utc) if at.tzinfo is None else at)


def session_open(day: dt.date) -> dt.datetime:
    """09:30 New York on ``day``, as the naive UTC the tables store."""
    return dt.datetime.combine(day, clock.OPEN, tzinfo=clock.NY).astimezone(dt.timezone.utc).replace(tzinfo=None)


def _tally() -> Dict[str, Any]:
    return {"trades": 0, "winners": 0, "gross": 0.0, "fees": 0.0, "fees_est": 0.0, "net": 0.0, "r": 0.0,
            "r_trades": 0, "estimated": 0, "left_out": 0, "left_out_net": 0.0}


def _add(tally: Dict[str, Any], money: Mapping[str, Any]) -> None:
    tally["trades"] += 1
    tally["winners"] += int(money["net"] > 0)
    for key in ("gross", "fees", "fees_est", "net"):
        tally[key] += money[key]
    tally["estimated"] += int(money["fees_est"] > 0)
    if money["r"] is not None:
        tally["r"] += money["r"]
        tally["r_trades"] += 1


def _rounded(tally: Mapping[str, Any]) -> Dict[str, Any]:
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in tally.items()}


def session_rows(trades: Sequence[Mapping[str, Any]], rate: FeeRate,
                 equity_at: Optional[Callable[[dt.date], Optional[float]]] = None,
                 include_left_out: bool = False) -> List[Dict[str, Any]]:
    """One account's closed trades as one row per session, oldest first, with the running total of what was
    left after commissions. ``equity_at``: what the account was worth when a session opened, for the percentage
    (None, or no reading: no percentage). A record marked as left out of statistics is counted apart
    (``left_out``, ``left_out_net``) unless ``include_left_out``; a session with nothing but such records keeps
    its row, at zero, so it is seen to be left out rather than missing."""
    by_day: Dict[dt.date, Dict[str, Any]] = {}
    for t in trades:
        day = session_of(t)
        if day is None or t.get("realized_pl") is None:
            continue
        row, money = by_day.setdefault(day, _tally()), costed(t, rate)
        if t.get("excluded") and not include_left_out:
            row["left_out"] += 1
            row["left_out_net"] += money["net"]
        else:
            _add(row, money)
    out, running = [], 0.0
    for day in sorted(by_day):
        row = by_day[day]
        running += row["net"]
        equity = equity_at(day) if equity_at is not None else None
        equity = float(equity) if equity and float(equity) > 0 else None
        out.append({"session": day.isoformat(), **_rounded(row), "equity": None if equity is None else round(equity, 2),
                    "pct": None if equity is None else round(100.0 * row["net"] / equity, 3),
                    "running": round(running, 2)})
    return out


def totals(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The rows added up: the money, the R, how many sessions ended up and down, and what they came to as a
    percentage of the account - of what it was worth when the first session opened, and a session on average."""
    total = _tally()
    for row in rows:
        for key in total:
            total[key] += row[key]
    traded = [row for row in rows if row["trades"]]
    pcts = [row["pct"] for row in traded if row["pct"] is not None]
    start = next((row["equity"] for row in traded if row["equity"]), None)
    return {**_rounded(total), "sessions": len(traded), "up": sum(1 for row in traded if row["net"] > 0),
            "down": sum(1 for row in traded if row["net"] < 0),
            "first": traded[0]["session"] if traded else None, "last": traded[-1]["session"] if traded else None,
            "start_equity": start, "pct": round(100.0 * total["net"] / start, 3) if start else None,
            "pct_a_session": round(sum(pcts) / len(pcts), 3) if pcts else None,
            "r_a_trade": round(total["r"] / total["r_trades"], 3) if total["r_trades"] else None}


def yardsticks(daily: Any, first: dt.date, last: dt.date, capital: Optional[float] = None,
               symbol: str = "SPY") -> Optional[Dict[str, Any]]:
    """Two yardsticks for a result over the sessions ``first`` .. ``last``, on the same starting ``capital``:

    * ``held`` - holding the S&P 500 fund: from the close before the first session to the last session's close
      (from the first session's open, when the candles start there: ``from_close`` says which);
    * ``day`` - the fund bought at each session's open and sold at its close, the money carried from one session
      to the next. A bot that is flat by every close can only ever earn this part of the market's move.

    ``daily``: the fund's daily candles (a frame with ``open`` and ``close``, indexed by time, oldest first).
    Price only: no dividends, no commissions, no spread. The dates and the number of sessions are the ones the
    candles really cover. None when they cover none of the sessions."""
    if daily is None or not len(daily) or last < first:
        return None
    rows = [(day, float(o), float(c)) for day, o, c in zip(daily.index.date, daily["open"], daily["close"])]
    rows = [row for row in rows if row[1] > 0 and row[2] > 0]            # a candle with no price (NaN) is no candle
    inside = [row for row in rows if first <= row[0] <= last]
    if not inside:
        return None
    before = [row for row in rows if row[0] < first]
    held = inside[-1][2] / (before[-1][2] if before else inside[0][1]) - 1.0
    day = 1.0
    for _, opened, closed in inside:
        day *= closed / opened
    day -= 1.0

    def money(share: float) -> Optional[float]:
        return round(float(capital) * share, 2) if capital else None

    return {"symbol": symbol, "first": inside[0][0].isoformat(), "last": inside[-1][0].isoformat(),
            "sessions": len(inside), "from_close": bool(before), "capital": round(float(capital), 2) if capital else None,
            "held_pct": round(100.0 * held, 3), "held_pl": money(held),
            "day_pct": round(100.0 * day, 3), "day_pl": money(day)}


def money_record(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """What an average R leaves out, for a group of closed trades given as ``{"pl", "risk", "session"}`` rows:

    * ``r_per_dollar`` - R per dollar risked: the total profit over the total dollars at risk. An average R counts
      every trade alike, whatever it risked; when the size differs from trade to trade (a tight stop hits the
      position cap and risks less) the two can even point opposite ways, and this is the one the account felt.
      Over the trades with a stop of their own; None when none has one.
    * ``pl_a_session`` - the total profit over the sessions that had a closed trade of the group (``sessions``).
    """
    rows = [row for row in rows if row.get("pl") is not None]
    risked = [row for row in rows if row.get("risk")]
    risk = sum(float(row["risk"]) for row in risked)
    total = sum(float(row["pl"]) for row in rows)
    sessions = len({row["session"] for row in rows if row.get("session") is not None})
    return {"pl": round(total, 2), "risk": round(risk, 2), "sessions": sessions,
            "r_per_dollar": round(sum(float(row["pl"]) for row in risked) / risk, 3) if risk > 0 else None,
            "pl_a_session": round(total / sessions, 2) if sessions else None}


def setup_rows(trades: Sequence[Mapping[str, Any]], rate: FeeRate, include_left_out: bool = False) -> List[Dict[str, Any]]:
    """One account's closed trades by setup, the most traded first: how many, their average R, and beside it the
    R per dollar risked and the dollars a session (money_record) - all after commissions, estimated ones included
    (``estimated``: how many of the setup's trades carry an estimate)."""
    by_setup: Dict[str, List[Dict[str, Any]]] = {}
    for t in trades:
        if t.get("realized_pl") is None or (t.get("excluded") and not include_left_out):
            continue
        money = costed(t, rate)
        by_setup.setdefault(t.get("strategy") or "?", []).append(
            {"pl": money["net"], "risk": money["risk"], "session": session_of(t), "r": money["r"],
             "estimated": money["fees_est"] > 0})
    out = []
    for key, rows in by_setup.items():
        rs = [row["r"] for row in rows if row["r"] is not None]
        out.append({"strategy": key, "trades": len(rows), "winners": sum(1 for row in rows if row["pl"] > 0),
                    "r_a_trade": round(sum(rs) / len(rs), 3) if rs else None,
                    "estimated": sum(1 for row in rows if row["estimated"]), **money_record(rows)})
    return sorted(out, key=lambda row: (-row["trades"], row["strategy"]))


def build_results(trades: Sequence[Mapping[str, Any]], rate: FeeRate = FeeRate(), *,
                  equity_at: Optional[Callable[[str, dt.date], Optional[float]]] = None,
                  labels: Optional[Callable[[str], str]] = None, current: Optional[str] = None,
                  accounts: Optional[Mapping[str, str]] = None,
                  fees_since: Optional[dt.date] = None, include_left_out: bool = False,
                  yardstick: Optional[Callable[[dt.date, dt.date, Optional[float]], Optional[Dict[str, Any]]]] = None,
                  ) -> Dict[str, Any]:
    """The Results page's data. ``trades``: every closed trade, each with its ``fills``; ``equity_at``: what an
    account (by venue) was worth when a session opened; ``labels``: a venue's name in words; ``current``: the
    venue orders go to now, listed first; ``accounts``: the account connected at a venue, by the last characters
    its trades name it with - two accounts at one venue are never added together, a trade that names none goes with
    the connected one (with none known, the latest trade's), and the label names an account that isn't alone or
    isn't the connected one; ``fees_since``: the first day a broker's fee is on record
    (Repository.first_fee_day) - trades at a broker from before it were booked before commissions;
    ``yardstick``: the two market yardsticks (yardsticks) over given sessions on a given capital - each account
    gets them over every session from its first closed trade's to its last one's, on what it was worth when the
    first one opened."""
    latest = {t.get("broker") or SIMULATOR: t["account"] for t in trades if t.get("account")}
    connected = {venue: (accounts or {}).get(venue) or last for venue, last in latest.items()}
    by_account: Dict[Tuple[str, str], List[Mapping[str, Any]]] = {}
    for t in trades:
        venue = t.get("broker") or SIMULATOR
        by_account.setdefault((venue, t.get("account") or connected.get(venue, "")), []).append(t)

    def is_current(key: Tuple[str, str]) -> bool:
        return key[0] == current and key[1] == connected.get(key[0], "")

    venues = []
    for key in sorted(by_account, key=lambda k: (not is_current(k), -len(by_account[k]), k)):
        venue, account = key
        if account == connected.get(venue) and sum(1 for v, _ in by_account if v == venue) == 1:
            account = ""                                # the only one there: the venue's name says enough
        rows = session_rows(by_account[key], rate, include_left_out=include_left_out,
                            equity_at=(lambda day, v=venue: equity_at(v, day)) if equity_at is not None else None)
        total = totals(rows)
        market = (yardstick(dt.date.fromisoformat(total["first"]), dt.date.fromisoformat(total["last"]),
                            total["start_equity"]) if yardstick is not None and total["first"] else None)
        label = labels(venue) if labels is not None else venue
        venues.append({"venue": venue, "account": account, "label": f"{label} {account}".strip(),
                       "current": is_current(key), "simulator": venue == SIMULATOR, "rows": rows,
                       "total": total, "setups": setup_rows(by_account[key], rate, include_left_out),
                       "yardstick": market})
    return {"venues": venues, "rate": asdict(rate), "include_left_out": bool(include_left_out),
            "fees_since": fees_since.isoformat() if fees_since else None}
