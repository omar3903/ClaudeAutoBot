"""Orders resting at the broker for every open position - protection, and profit-taking, that outlive the app.

The exit manager watches prices and sends its own exits, which is no protection at all while the
app, the computer or the connection is down, and a slow one on delayed quotes. On a venue that can
hold them (``supports_native_stop``), the executor keeps at the broker, for each open trade:

* a good-till-cancelled **STOP** at the trade's working stop, for exactly the shares it holds;
* a good-till-cancelled **LIMIT at the target** (``execution.native_target``) - for the part that
  comes off at the first target when the position scales out, for all of it otherwise.

The two share a **one-cancels-all group** at the broker (IBKR's OCA type 3: when one fills, the
other is reduced by the shares filled). So the target taking half off shrinks the stop to the
other half, the stop filling cancels the target, and the two can never both fill for the whole
position. The broker works them on real prices, which is what makes the target worth having on
delayed quotes: the app would see the price fifteen minutes late.

Resting orders bring two dangers, and the rules here exist for them:

* **Two exits on one position.** Before the app sends any exit of its own it *stands the resting
  orders down*: cancels them and waits for the broker to confirm. If one filled first, that fill
  is booked, and if it closed the position no second exit goes out. If the broker can't confirm in
  time, no exit goes out on this pass - the exit manager tries again in seconds. A cancel the broker
  refused (IBKR's 10148: the stop is already filling) is no confirmation, nor is an order the app
  asked to cancel that reads cancelled without the broker's word on it (waited for, pass after pass,
  for ``CANCEL_UNCONFIRMED_S``). While an exit stands a trade's orders down - and while a cancel it
  asked for awaits the broker's word - the order sync leaves them alone; and the sync holds a trade's
  orders itself while it places, moves or books one. (Both take their turn under the executor's
  lock, and a resting order that is done is taken out of its book before its fill is booked, so it
  is booked once.) An exit in the minute after a start, before the first
  pass has taken over what an earlier run left, takes that run's orders for the trade over and stands
  them down the same way; while the broker's orders can't be read (the connection down too), or are
  still reloading after a connect with none found, the exit waits - until a full list has shown
  nothing of an earlier run's for the trade (or this run opened it). A close that waited for a trade's
  orders while another caller had them reads the record and the exits working again first. While a
  target rests at the broker the exit manager leaves the target to it, and a part it would take off
  beside one is never sent; a stop crossed while it rests (``stop_resting``: the price reaching it
  where it rests at the broker, in the regular session) gets ``broker_stop_grace_s`` to fill before
  the exit manager sends an exit of its own.
* **Shares sold twice.** A resting order that filled while the app was off is done: it isn't among the
  broker's working orders to be taken over, and the trade's record still holds the shares it sold. So
  before anything is sold for a trade this run didn't open - and before anything rests or moves for it -
  the broker's executions are looked through for what the trade's own orders filled, and what the record
  hasn't booked is booked, each fill once by its order's id (``_book_unseen_fills``) - or, of a target that
  filled on an earlier day, by the shares it took off the stop (``_book_what_cut_the_stop``). In the minute after a
  connect, while the broker's lists reload, what isn't among them yet may have happened all the same: a
  part of the position (the first target) waits that minute out, as does a whole exit when the stock has two
  records and shares of theirs are missing - but never one at the stop (``_too_soon`` says what waits and why).
* **An order that outlives its position** would open a position the other way when it triggers.
  Orders are only placed while the broker shows the shares and its order list could be read for
  certain - the shares left once the orders resting for the stock's other records are counted, so
  two records in one stock never rest stops for more shares than the account holds
  (``_covered_for_others``); when shares leave without the app (sold in the broker's own window, say) the stops
  already resting are brought down to the shares held, the newest record's first, once two passes in a row have
  seen it (``_fit_to_shares``); every pass cancels a tracked order whose trade record is no longer open; and a sweep
  cancels any ``stop:<trade id>`` / ``tgt:<trade id>`` order at the broker whose trade isn't open,
  or that duplicates another. Before placing, the broker's working orders are searched for orders
  an earlier run left - they are adopted, never doubled. One that filled while the app was off has
  what it filled booked first, and is replaced by a fresh pair for what the record then holds. One
  the broker no longer knows at all is looked for in its executions before it is given up, or stood
  down for an exit: what it filled (the connection down as it finished, say) is booked like a fill
  heard live. A fill the database refuses to save (BookingFailed: busy, say) puts the order back in
  its book: the next pass books it, and until then nothing else is done for the trade - no exit of
  the app's own, no move, no fresh pair.

The trade record is the single source of truth: each pass compares the record's shares, stop and
target with the orders at the broker. The stop's price is moved in place (the break-even and
trailing ratchets), at most once every ``STOP_MOVE_S``, leaving its size as the broker holds it: a
target that filled in part has already taken its shares off the stop. A resize (a scale-out booked)
asks for the record's shares less what the target has filled, and grows the stop past what the broker
holds only with no target resting and for shares the account shows. While the account holds fewer shares
than the record, its stop is smaller than the record - never bigger - and rests alone: the app works the
target itself until the counts agree. Anything structural - no target resting
where one belongs, a target for the wrong shares or price, the scale-out just taken - has the pair
stood down and placed afresh in a new group, because an order can't change its group (only once the
broker's orders have been read: never a stop cancelled that can't be replaced). A broker that refuses
the pair gets a plain stop, and the app works the target itself as before. A move the broker can't
make until it says what became of the stop (OrderInDoubt) leaves the stop resting where it is. A stop,
target or move the broker doesn't answer in time is no refusal either: the order may rest all the same,
so it is looked for among the broker's orders by its tag before another is placed, and taken over if
it is there. An exit of the app's takes such a target over too, and stands it down with the stop; while the
broker doesn't show it yet, nor that it filled, the exit waits (half a minute at most, once the orders can be read) -
but for one at the stop, which goes at once: the target is cancelled as soon as it shows.

Every stop and target placed, every cancel and every move asked of the broker here is a row of the order audit
(PLACE, CANCEL, MODIFY - see executor.py), failed with why when the broker refused it or didn't answer in time.
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..brokers.base import OUTCOME_UNKNOWN, DONE_STATUSES, BrokerError, OrderInDoubt, OrderNotSent
from ..core.enums import OrderType, Side, TimeInForce
from ..core.models import OrderRequest, OrderResult
from ..util import clock
from .exit_manager import _utc, scale_out_plan

log = logging.getLogger(__name__)

TAG = "stop:"
TARGET_TAG = "tgt:"
OCA_REDUCE = 3                     # IBKR: the others are reduced by what fills, no routing block
PROTECTIVE = ("stop", "trailing-stop")      # the reasons of an exit sent because the price is through the stop
UNREAD: Any = object()             # the broker's executions weren't asked for (None: they couldn't be read)


class BookingFailed(Exception):
    """The database refused to save a fill the broker reported (busy with another writer, say). Raised by the
    executor's bookings (_open_trade, _book_exit) once they have logged it and told the dashboard: whoever followed
    the order keeps following it - or puts it back where it was followed - so the next pass books the fill again,
    and it is never lost."""


@dataclass
class _Stop:
    """One order resting at the broker: a stop (``price`` is its trigger) or a target (its limit)."""
    order_id: str
    trade_id: str
    symbol: str
    qty: float
    price: float
    moved_at: float = 0.0
    unseen: int = 0
    group: str = ""                # the one-cancels-all group it was placed in; "" = on its own
    unbooked: bool = False         # done, and its fill couldn't be saved: back in its book until it is (_book_resting)


def stop_tag(trade_id: str) -> str:
    return f"{TAG}{trade_id}"


def target_tag(trade_id: str) -> str:
    return f"{TARGET_TAG}{trade_id}"


def tick(price: float) -> float:
    """US stocks quote in cents from a dollar up, and in hundredths of a cent below."""
    return 0.01 if price >= 1.0 else 0.0001


def on_tick(price: float) -> float:
    return round(float(price), 2 if price >= 1.0 else 4)


def _unconfirmed_cancel(res: OrderResult) -> bool:
    """The order reads cancelled, but the broker never said it cancelled it (IBKR's 202, or its own order
    status) - an error read as the order's end. Brokers that don't say count as having confirmed."""
    return res.status == "CANCELED" and (res.raw or {}).get("cancel_confirmed") is False


def shares_and_price(fills: List[Any]) -> Tuple[float, float]:
    """The shares the executions in ``fills`` add up to, and their average price; (0, 0) for none."""
    qty = sum(float(f.quantity) for f in fills)
    return (qty, sum(float(f.price) * float(f.quantity) for f in fills) / qty) if qty > 1e-9 else (0.0, 0.0)


def fees_of(fills: List[Any]) -> float:
    """The fees the executions in ``fills`` paid, as far as the broker has reported them (IBKR's commission report
    comes a moment after the execution)."""
    return sum(float(getattr(f, "commission", 0.0) or 0.0) for f in fills)


def filled_at(fills: Optional[List[Any]], shares: float = 0.0) -> Optional[dt.datetime]:
    """When the last of the executions in ``fills`` was made, in UTC: what a trade is entered or closed at, however
    late the app hears of it. None for none - or when they add up to fewer than ``shares``, the count the broker
    gives: the last of them isn't among them, so the fill is as good as now."""
    fills = [f for f in fills or [] if isinstance(getattr(f, "ts", None), dt.datetime)]
    if not fills or (shares and sum(float(f.quantity) for f in fills) < float(shares) - 1e-9):
        return None
    return max(f.ts if f.ts.tzinfo else f.ts.replace(tzinfo=dt.timezone.utc) for f in fills)


def order_fees(res: Any) -> float:
    """The fees on what an order filled: the broker's figure for the order, else its fills' own."""
    return float(getattr(res, "commission", 0.0) or 0.0) or fees_of(getattr(res, "fills", None) or [])


def not_booked(booked: Sequence[Mapping[str, Any]], executions: Sequence[Any]) -> List[Tuple[Any, float]]:
    """The broker's ``executions`` (of one stock, the exit side) that a record hasn't booked, oldest first, each with
    its shares not booked yet. ``booked`` is the record's own fills (Repository.trade_record): as many shares of an
    order as the record booked from it - its fills keep the order's id - are skipped, and then the first shares of the
    rest for what it booked off today with no order's id (a booking from before the ids were kept, or one a
    share-count fix made). Its earlier days' bookings aren't among the executions: IBKR reports only today's. Nor is
    one of today with an id they don't carry: a target's that filled on an earlier day, booked only now."""
    reported, today = {str(f.order_id) for f in executions}, clock.session_date()
    by_order: Dict[str, float] = {}
    loose = 0.0
    for b in booked:
        if b.get("leg") != "EXIT":
            continue
        qty, oid, at = float(b.get("quantity") or 0.0), str(b.get("broker_order_id") or ""), _utc(b.get("ts"))
        if oid and oid in reported:
            by_order[oid] = by_order.get(oid, 0.0) + qty
        elif not oid and at is not None and clock.session_date(at) == today:
            loose += qty
    out: List[Tuple[Any, float]] = []
    for f in sorted(executions, key=lambda f: _utc(f.ts) or dt.datetime.min.replace(tzinfo=dt.timezone.utc)):
        take, oid = float(f.quantity), str(f.order_id)
        skip = min(by_order.get(oid, 0.0), take)
        if skip > 0:
            by_order[oid], take = by_order[oid] - skip, take - skip
        skip = min(loose, take)
        loose, take = loose - skip, take - skip
        if take > 1e-9:
            out.append((f, take))
    return out


def stop_exit_reason(initial_stop: Optional[float], trigger: float) -> str:
    """A stop that filled is booked "stop" if it was still where the trade began, "trailing-stop" once
    it had been moved. The order rests at the initial stop rounded to the tick, so the two are compared
    on the tick: a difference of less than half a tick is the rounding, not a move."""
    if not initial_stop:
        return "stop"
    moved = abs(on_tick(float(initial_stop)) - float(trigger)) >= tick(float(trigger)) / 2
    return "trailing-stop" if moved else "stop"


class ProtectiveStops:
    """Mixed into the Executor (it uses its broker, repo, bus, venue and booking)."""

    #: seconds between moves of one stop's price - a trailing stop would otherwise send an order a tick
    STOP_MOVE_S = 15.0
    #: seconds between sweeps of the broker's orders for resting orders without an open trade
    SWEEP_S = 60.0
    #: how long a stand-down waits for the broker to confirm the cancel, and how often it asks
    STAND_DOWN_S, STAND_DOWN_POLL_S = 3.0, 0.25
    #: seconds an order the app asked to cancel, that reads cancelled without the broker's word on it, is still
    #: waited for like one working - a fill racing the cancel is heard well within it
    CANCEL_UNCONFIRMED_S = 30.0
    #: seconds before a stop that couldn't be placed, or was lost, is tried again
    STOP_RETRY_S = 30.0
    #: a position with no stop at the broker for this long is reported, and again every UNPROTECTED_REPEAT_S
    UNPROTECTED_WARN_S = 90.0
    UNPROTECTED_REPEAT_S = 300.0
    #: ...and when the broker's share count is only catching up with a fill: some of its shares are there, or none yet
    #: and the position has been without a stop for less than SHARES_LAND_S
    SHARES_RETRY_S, SHARES_LAND_S = 5.0, 60.0
    #: seconds before a target that couldn't be placed, or was lost, is tried again
    TARGET_RETRY_S = 300.0
    #: a pair the broker finishes unfilled this soon after placing it was refused, not lost
    REFUSED_WITHIN_S = 20.0
    #: seconds the two passes that find the account short of a stock's records must lie apart (_fit_to_shares): a
    #: Refresh right behind the order sync is no second look, and a fill still landing settles well within it
    SHORTFALL_S = 3.0
    #: seconds before the look for fills nothing here followed is tried again, when the broker's orders or executions
    #: couldn't be read (_look_for_unseen_fills)
    UNSEEN_RETRY_S = 30.0
    #: seconds a look for them may wait for IBKR's executions, which mostly answer in well under one: it runs under the
    #: executor's lock, and a Gateway slow to answer must not hold an exit up for long
    UNSEEN_READ_TIMEOUT_S = 3.0

    def _init_stops(self) -> None:
        self._stops: Dict[str, _Stop] = {}
        self._targets: Dict[str, _Stop] = {}
        self._stop_retry: Dict[str, float] = {}
        self._target_retry: Dict[str, float] = {}
        self._stop_notes: Dict[str, str] = {}
        self._bare_since: Dict[str, float] = {}      # when each position was first seen with no stop at the broker
        self._bare_warned: Dict[str, float] = {}
        self._plain: set = set()          # trades whose one-cancels-all pair the broker refused: a stop alone
        #: trades whose target got no answer in time (OrderOutcomeUnknown) -> the order as it was sent (``moved_at``:
        #: when the call gave up; no id until it is seen at the broker). It may rest there all the same: it is looked
        #: for each pass and before an exit (_unknown_target_in), and no other is placed for the trade meanwhile
        self._targets_unknown: Dict[str, _Stop] = {}
        self._group_seq = getattr(self, "_group_seq", 0)
        self._swept_at = 0.0
        self._cancels_sent: Dict[str, float] = {}   # order id -> when a stand-down first asked the broker to cancel it
        self._replacing: set = set()                # trades whose stop the app cancels to place it afresh (_rebuild)
        #: trades whose resting orders an exit (or a rebuild) is standing down right now - the order sync leaves
        #: them alone meanwhile; a manual close or a quit can run beside it on another thread (_claim_resting)
        self._standing_down: set = set()
        self._claims_lock = getattr(self, "_claims_lock", None) or threading.Lock()
        #: trades whose orders an earlier run may have left have been looked for in the broker's full order list (past
        #: the re-sync after a connect), or that this run opened: an exit for one no longer waits on a list that can't
        #: be read - nothing this run doesn't follow can rest for it (_take_over_for_exit)
        self._left_looked: set = set()
        #: trades none of whose own orders can have filled unheard of: the broker's executions have been looked through
        #: for the fills of the ones an earlier run left that were done before this one followed them, or this run
        #: opened the trade (_book_unseen_fills), and none has been let go since with its fate unknown (_look_again) -
        #: and when that look may next be tried (monotonic)
        self._fills_looked: set = set()
        self._unseen_retry_at = 0.0
        #: stocks whose account holds fewer shares than their records -> when that was first seen (monotonic), the
        #: shares held then, and what the records held and their targets had filled (_fit_to_shares)
        self._short_seen: Dict[str, Tuple[float, float, tuple]] = {}
        self._fewer: Dict[str, float] = {}          # ...and those this pass takes it as settled for -> the shares held
        #: trades whose stop covers less than their record because the account holds fewer shares: no target rests for
        #: them meanwhile (_target_plan)
        self._cut: set = set()
        self._cut_said: Dict[str, float] = {}       # ...and the size the dashboard was last told of (_say_cut)

    def native_stops_on(self) -> bool:
        return bool(getattr(self.cfg, "native_stop", True)) and bool(getattr(self.broker, "supports_native_stop", False))

    def native_targets_on(self) -> bool:
        """A target rests at the broker only beside a stop, and only once the engine has said how
        positions scale out (``exit_cfg``) - the shares a target covers depend on it."""
        return (self.native_stops_on() and bool(getattr(self.cfg, "native_target", True))
                and getattr(self, "exit_cfg", None) is not None)

    def protective_stops(self) -> List[Dict[str, Any]]:
        """The stops resting at the broker, for the dashboard and the tests. (Read from a copy: the dashboard
        asks from its own thread while a sync pass may be placing or dropping one.)"""
        return [{"trade_id": s.trade_id, "symbol": s.symbol, "order_id": s.order_id, "qty": s.qty, "stop_price": s.price}
                for s in list(self._stops.values())]

    def stops_protecting(self, trades: List[Dict[str, Any]]) -> set:
        """The ids of ``trades`` that a stop order resting at the broker protects: one this run follows, or - in
        the minute after a start, before the first pass has taken them over - one an earlier run left, tagged
        for the trade and still working for all its shares. The broker is asked only when a trade isn't
        followed yet; when it can't be asked, only the followed ones count. Not one the app has asked the broker to
        cancel (stops_going)."""
        going = self.stops_going(trades)
        trades = [t for t in trades if t["id"] not in going]
        ids = {t["id"] for t in trades}
        protected = {s["trade_id"] for s in self.protective_stops()} & ids
        rest = [t for t in trades if t["id"] not in protected]
        if not rest:
            return protected
        working = self._orders_for_certain() or []
        for t in rest:
            need = abs(float(t.get("quantity") or 0.0))
            closing = Side.SHORT if t.get("side") == "LONG" else Side.LONG
            if need > 0 and any(o.tag == stop_tag(t["id"]) and (o.side is None or o.side is closing)
                                and float(o.submitted_qty or 0.0) - float(o.filled_qty or 0.0) >= need - 1e-9
                                for o in working):
                protected.add(t["id"])
        return protected

    def stops_going(self, trades: List[Dict[str, Any]]) -> set:
        """The ids of ``trades`` with an order the app has asked the broker to cancel, its word on it still to come:
        their stop may be gone a moment from now, and is placed again then."""
        return {t["id"] for t in trades if self._cancel_asked(t["id"])}

    def resting_targets(self) -> List[Dict[str, Any]]:
        return [{"trade_id": s.trade_id, "symbol": s.symbol, "order_id": s.order_id, "qty": s.qty, "limit_price": s.price}
                for s in list(self._targets.values())]

    def target_unanswered(self, trade_id: str) -> bool:
        """Whether a target placed for this trade got no answer in time and is still looked for at the broker."""
        return trade_id in self._targets_unknown

    def target_resting(self, trade_id: str) -> bool:
        """Whether the broker is working this trade's target - the exit manager then leaves it to it."""
        return trade_id in self._targets

    def stop_resting(self, trade_id: str, price: Optional[float] = None, side: Optional[str] = None) -> bool:
        """Whether a stop rests at the broker for this trade, with the broker there to fill it: stops kept at the
        broker, the broker connected, and a stop followed for the trade that is still working - no exit has asked for
        its cancel, nor is a fill of it waiting to be saved. Given a ``price`` and the trade's ``side`` (LONG or
        SHORT), also whether that price reaches the stop where it rests: one still at an older, looser trigger (a
        ratchet not sent yet - a move goes at most every STOP_MOVE_S) can't fill there. On a stop cross the exit
        manager gives a stop that would fill a moment to do so before it sends an exit of its own
        (``broker_stop_grace_s``)."""
        st = self._stops.get(trade_id)
        if (st is None or st.unbooked or not self.native_stops_on()
                or getattr(self.broker, "is_connected", True) is False or self._cancel_asked(trade_id)):
            return False
        if price is None:
            return True
        half = tick(st.price) / 2                        # (the trigger rests on the tick: less is the rounding)
        return price <= st.price + half if side == "LONG" else price >= st.price - half

    def fill_unbooked(self, trade_id: str) -> bool:
        """Whether this trade's stop or target filled and the database refused the booking: it is followed again until
        the next pass books it, and meanwhile nothing else is done for the trade - no exit, no move, no fresh pair."""
        return any(o is not None and o.unbooked for o in (self._stops.get(trade_id), self._targets.get(trade_id)))

    def resting_filled(self, trade_id: str) -> Optional[float]:
        """Shares the stop and target resting for a trade have filled while still working. They are booked when
        the order finishes (_watch_stops), so nothing else may book them first. None when the broker can't say."""
        filled = 0.0
        for book in (self._stops, self._targets):
            o = book.get(trade_id)
            if o is None:
                continue
            try:
                filled += float(self.broker.get_order(o.order_id).filled_qty or 0.0)
            except Exception:  # noqa: BLE001
                return None
        return filled

    def resting_order_ids(self, trade_id: str) -> set:
        """The broker's ids of the stop and target this run follows for a trade - one done whose fill waits to be saved
        too. The order sync books what each filled when it finishes, so nothing else may book its executions."""
        return {o.order_id for o in (self._stops.get(trade_id), self._targets.get(trade_id)) if o is not None}

    # ------------------------------------------------------------------ #
    #  Each sync pass                                                    #
    # ------------------------------------------------------------------ #
    def _watch_stops(self) -> None:
        """Book what the broker filled; notice what it cancelled, rejected or lost. Targets first:
        a target that closed the position takes the stop with it, which is no stop lost."""
        for book, fill in ((self._targets, self._book_target_fill), (self._stops, self._book_stop_fill)):
            for tid, o in list(book.items()):
                if book.get(tid) is not o or not self._claim_resting(tid):
                    continue                             # booked or dropped meanwhile, or an exit is standing it down
                try:
                    self._watch_one(book, fill, o)
                except BookingFailed:
                    pass                                 # back in its book: its fill is booked again on the next pass
                finally:
                    self._release_resting(tid)

    def _watch_one(self, book: Dict[str, _Stop], fill, o: _Stop) -> None:
        """One resting order's pass, while the sync holds its trade's orders: an exit on another thread neither
        books what it filled a second time nor stands it down meanwhile."""
        if book.get(o.trade_id) is not o:
            return                                       # an exit booked or dropped it just before the claim
        try:
            res = self.broker.get_order(o.order_id)
        except Exception:  # noqa: BLE001
            return
        if res.status == "FILLED":
            if self._take_resting(book, o):              # its fill is booked once, by whoever takes it out of its book
                fill(o, res)
        elif _unconfirmed_cancel(res) and self._cancel_unconfirmed(o.order_id):
            # an exit asked for its cancel and the broker never said it went through: the stand-down settles it,
            # pass after pass, and until then it is followed like one working - it may yet fill
            return
        elif res.status in DONE_STATUSES:
            if not self._take_resting(book, o):
                return                                   # another caller has taken it, to book or drop it
            if float(res.filled_qty or 0.0) > 0:
                fill(o, res)
            self._lose(book, o, f"the broker {res.status.lower()} it: {res.message or 'no reason given'}")
        elif res.status == "UNKNOWN":
            if self._broker_resyncing():
                return
            o.unseen += 1
            if o.unseen >= self.LOST_AFTER_POLLS and not (seen := self._filled_unseen(book, fill, o)):
                if seen is None or book is self._targets:
                    # what it filled is booked once the executions can be read - or, for a target that filled on an
                    # earlier day, whose execution is gone, from the shares it took off the stop beside it
                    self._look_again(o.trade_id)
                self._lose(book, o, "the broker no longer knows it")
        else:
            o.unseen = 0
            if book is self._stops:
                self._in_step(o, res)

    @staticmethod
    def _in_step(st: _Stop, res: OrderResult) -> None:
        """Bring a followed stop's trigger and shares in step with what the broker holds. A move the broker refused
        after the app took it for done (IBKR's late word on a stop it holds until its trigger) leaves the order as
        it was: the stop reads where it really rests, and the next pass sends the move again."""
        held_price, held_qty = float(res.stop_price or 0.0), float(res.submitted_qty or 0.0)
        if held_price > 0 and abs(held_price - st.price) >= tick(held_price) / 2:
            st.price = held_price
        if held_qty > 0:
            st.qty = held_qty

    def _filled_unseen(self, book: Dict[str, _Stop], fill, o: _Stop) -> Optional[bool]:
        """Before a resting order the broker no longer knows is given up: whether the broker's executions show it
        filled while the app wasn't following it (the connection was down when it finished, say). What they show
        is booked as the order's own fill would have been - one still in its book is taken out of it first, so it is
        booked once (_take_resting). Only the executions of this order count - every stop a trade has had carries the
        same tag. False when they show none (or the record is closed already), None when they can't be read."""
        t = self.repo.get_trade(o.trade_id)
        if not t or t.get("status") == "CLOSED":
            return False
        executions = self._executions(o.symbol)
        if executions is None:
            return None
        tag = stop_tag(o.trade_id) if book is self._stops else target_tag(o.trade_id)
        exit_side = Side.SHORT if t["side"] == "LONG" else Side.LONG
        mine = [f for f in executions
                if str(f.order_id) == str(o.order_id) and f.side is exit_side and (getattr(f, "tag", "") or tag) == tag]
        qty, price = shares_and_price(mine)
        if qty <= 1e-9:
            return False
        if book.get(o.trade_id) is o and not self._take_resting(book, o):
            return True                                  # another caller took it out of its book just now, to book it
        log.warning("%s AT BROKER FILLED UNSEEN  %s order %s is no longer known to the broker, but its executions "
                    "show %s shares @ %.4f - booked", "STOP" if book is self._stops else "TARGET", o.symbol,
                    o.order_id, qty, price)
        fill(o, OrderResult(order_id=o.order_id, status="FILLED", symbol=o.symbol, submitted_qty=o.qty,
                            filled_qty=qty, avg_fill_price=price, commission=fees_of(mine), fills=mine))
        return True

    def _executions(self, symbol: Optional[str], timeout: Optional[float] = None) -> Optional[List[Any]]:
        """The broker's executions this session - of ``symbol``, or the whole account's - oldest first; None when
        the read failed (IBKR's raises then: here "none" must mean none). One that keeps no executions at all
        answers [], as the base adapter's does - it will never say more. ``timeout``: how long IBKR's read may take,
        when not its own default."""
        get = getattr(self.broker, "get_fills", None)
        if not callable(get):
            return []
        try:
            return list((get(symbol) if timeout is None else get(symbol, timeout=timeout)) or [])
        except Exception:  # noqa: BLE001
            log.debug("executions for %s unavailable", symbol or "the account", exc_info=True)
            return None

    # ------------------------------------------------------------------ #
    #  Fills nothing here followed                                        #
    # ------------------------------------------------------------------ #
    def _look_for_unseen_fills(self) -> None:
        """Book what the open trades' own orders filled while the app was off, for every trade an earlier run left:
        once after each start, before anything rests or moves for them - and again for one of whose orders the
        broker's last word is out (_look_again). It waits until the broker is past its reload
        after the connect - an empty answer before that is no "none" - and is tried again every UNSEEN_RETRY_S while
        the broker's orders or executions can't be read; an exit in the meantime looks for itself
        (_unseen_fills_first)."""
        now = time.monotonic()
        if (not getattr(self.broker, "supports_native_stop", False) or now < self._unseen_retry_at
                or getattr(self.broker, "is_connected", True) is False or self._broker_resyncing()):
            return
        due = [t for t in self.repo.open_trades() if t["id"] not in self._fills_looked and not t.get("pair_id")
               and (t.get("broker") or "paper") == self.venue and not t.get("other_account")]
        if not due:
            return
        self._unseen_retry_at = now + self.UNSEEN_RETRY_S
        working = self._orders_for_certain()
        executions = self._executions(None, timeout=self.UNSEEN_READ_TIMEOUT_S) if working is not None else None
        if executions is None:
            return
        for t in due:
            try:
                self._book_unseen_fills(t, working, executions)
            except BookingFailed:
                pass                                     # (said as it failed) looked for again, and booked then
        if all(t["id"] in self._fills_looked for t in due):
            self._unseen_retry_at = 0.0

    def _book_unseen_fills(self, t: Dict[str, Any], working: List[OrderResult], executions: List[Any]) -> bool:
        """Book what a trade's own orders filled that nothing here heard of. Its target filled while the app was off,
        say: that order is done, so it is no longer among the broker's ``working`` orders to be taken over
        (_follow_left), and only the broker's ``executions`` still tell of it, by the tag its stop, target and exits
        carry. Unbooked, the record holds shares the account doesn't: at the target the app would sell that part a
        second time, and its stop would rest for shares that are gone.

        A fill is booked once: the shares the record has booked from an order already are skipped by the order's id
        (not_booked) - executions are listed all day, those booked live too - and an order still working, or followed
        here, is left to whoever follows it, who books all it filled once it is done. Each order comes off at its own
        price, fees and time, the first to fill first. The account isn't asked: an execution with the trade's own tag
        is a fact, while the share count is still loading in the first minute after a connect. In that minute the
        orders may not have loaded yet either, and one missing from the list may still be working: nothing is booked
        before the list shows an order of the trade's - its stop, say - or the minute is over. IBKR lists only today's
        executions: of a target that filled on an earlier day the stop it cut tells (_book_what_cut_the_stop).

        Returns whether anything was booked. The trade counts as looked for (``_fills_looked``) once the answer can't
        change any more: the broker's orders read for certain, past its reload, and none of the trade's own still
        working there unfollowed, nor a target still looked for that got no answer as it was placed. Of that one a
        part filled isn't booked: it may work on, though the list doesn't show it yet. Raises BookingFailed when the
        database refuses. Under the executor's lock."""
        tid = t["id"]
        if tid in self._fills_looked or f"exit:{tid}" in self._unknown:
            return False                                 # (an exit that got no answer is _look_for_unknown's to book)
        kinds = {target_tag(tid): "target", stop_tag(tid): "stop", f"exit:{tid}": "exit"}
        followed = self.resting_order_ids(tid) | set(self._pending)
        listed = {o.order_id for o in working if o.tag in kinds}
        if self._broker_resyncing() and not listed:
            return False
        unfollowed = listed - followed

        def tag(f: Any) -> str:
            return getattr(f, "tag", "") or ""

        sold = self._sales_of(t, executions)
        orders: Dict[str, List[Tuple[Any, float]]] = {}      # order id -> its executions and their shares not booked
        if any(tag(f) in kinds and str(f.order_id) not in followed | unfollowed for f in sold):
            record = self._record_of(t)
            for f, shares in not_booked(record.get("fills") or [], sold):
                if tag(f) in kinds and str(f.order_id) not in followed | unfollowed:
                    orders.setdefault(str(f.order_id), []).append((f, shares))
            for order_id, fills in list(orders.items()):
                kind = kinds[tag(fills[0][0])]
                unknown = self._targets_unknown.get(tid) if kind == "target" else None
                if unknown is not None and sum(q for _, q in fills) < unknown.qty - 1e-9:
                    del orders[order_id]                 # booked once it is found, or taken as done
                    continue
                self._book_unseen(t, kind, order_id, fills, record)
                if unknown is not None:
                    del self._targets_unknown[tid]       # that was the target that got no answer: it is done
        if self._broker_resyncing():
            return bool(orders)
        cut = self._book_what_cut_the_stop(t, working)
        if not unfollowed and cut is not None and tid not in self._targets_unknown:
            self._fills_looked.add(tid)
        return bool(orders) or bool(cut)

    @staticmethod
    def _sales_of(t: Mapping[str, Any], executions: Sequence[Any]) -> List[Any]:
        """The ``executions`` that may have come off a trade's record: its own orders', by the tag its stop, target and
        exits carry - and the sales from outside the app since it was entered: shares a share-count fix booked off
        under no order's id are theirs (not_booked)."""
        tid, exit_side = t["id"], Side.SHORT if t["side"] == "LONG" else Side.LONG
        own, entered = (stop_tag(tid), target_tag(tid), f"exit:{tid}"), _utc(t.get("entry_time"))
        return [f for f in executions if f.symbol == t["symbol"] and f.side is exit_side
                and ((getattr(f, "tag", "") or "") in own
                     or (not getattr(f, "tag", "") and (entered is None or _utc(f.ts) >= entered)))]

    def _sold_unbooked(self, t: Mapping[str, Any], executions: Sequence[Any]) -> float:
        """The shares on a trade's record that the ``executions`` show its own orders to have sold already: they are out
        of the account, whether the order still works or its booking is yet to come. Raises BookingFailed when what is
        booked already can't be read."""
        sales = self._sales_of(t, executions)
        if not any(getattr(f, "tag", "") for f in sales):
            return 0.0
        unbooked = not_booked(self._record_of(t).get("fills") or [], sales)
        return min(abs(float(t.get("quantity") or 0.0)), sum(q for f, q in unbooked if getattr(f, "tag", "")))

    def _look_again(self, trade_id: str) -> None:
        """One of a trade's resting orders is let go, or never came to be followed, with the broker's last word on it
        still out: it may have filled, or may yet before its cancel lands. The executions are looked through again
        before anything is sold for the trade."""
        self._fills_looked.discard(trade_id)

    def _record_of(self, t: Dict[str, Any]) -> Dict[str, Any]:
        """A trade's Repository.trade_record: the fills booked for it, each with the id of its order, and the orders
        sent. Raises BookingFailed when it can't be read (the database busy, say): what is booked already isn't known
        then, and nothing may be booked on top of it."""
        try:
            return self.repo.trade_record(t["id"]) or {}
        except Exception as e:  # noqa: BLE001
            raise BookingFailed(f"the fills booked for the {t['symbol']} trade couldn't be read: {e}") from e

    def _book_unseen(self, t: Dict[str, Any], kind: str, order_id: str, fills: List[Tuple[Any, float]],
                     record: Mapping[str, Any]) -> None:
        """Book one order's fills (each with its shares not booked yet) that nothing here followed, as they would have
        been live: a stop's with the reason its trigger gives, a target's part as the scale-out, with the stop and
        target the rest then gets, and an exit's with the reason it was sent for (the order audit in ``record``: the
        trade's Repository.trade_record). ``t`` is the trade as it was while the orders rested."""
        fresh = self.repo.get_trade(t["id"])
        if not fresh or fresh.get("status") == "CLOSED":
            return
        on_record, shares = abs(float(fresh.get("quantity") or 0.0)), sum(q for _, q in fills)
        price = sum(float(f.price) * q for f, q in fills) / shares
        fees = sum(float(getattr(f, "commission", 0.0) or 0.0) * q / float(f.quantity) for f, q in fills)
        take = min(shares, on_record)
        partial = take < on_record - 1e-9
        decision: Optional[float] = None
        if kind == "stop":
            decision = self._record_stop(t)
            reason = stop_exit_reason(t.get("initial_stop_price"), decision)
        elif kind == "target":
            decision, reason = t.get("target_price"), "target-1" if partial else "target"
        else:
            sent = next((o["request"] for o in record.get("orders") or [] if o.get("action") == "PLACE"
                         and str(o.get("order_id") or "") == order_id and isinstance(o.get("request"), dict)), {})
            reason = str(sent.get("reason") or "exit")
        plan = scale_out_plan(fresh, getattr(self, "exit_cfg", None)) if partial and reason == "target-1" else None
        log.warning("%s FILLED WHILE NOTHING HERE FOLLOWED IT  %s %s: order %s, %s shares @ %.4f (%s) - booked from "
                    "the broker's executions", kind.upper(), t["symbol"], t["id"], order_id, f"{take:,.0f}", price,
                    reason)
        self._book_exit(t["symbol"], t["id"], price, take, reason, partial,
                        (plan[1] if plan else {}) if partial else None, decision, commission=fees * take / shares,
                        order_id=order_id, exit_time=filled_at([f for f, _ in fills]))

    def _book_what_cut_the_stop(self, t: Dict[str, Any], working: List[OrderResult]) -> Optional[bool]:
        """Book the part of a trade that its first target sold on an earlier day, unseen (the app was off, or the
        Gateway down over the change of day): that execution is gone from the broker's list, but the stop beside it
        still works for fewer shares than the app last asked it to (the order audit says), and only the group the two
        share takes shares off a stop on its own - the ones the target sold. They are booked at the target's limit,
        which a limit order fills at or better, and the record's notes say so. Never more than the records hold beyond
        the account, nor what is booked from that target already.
        A stop the app cut itself (_fit_to_shares) was asked for that size, and shares sold by hand cut no stop: both
        are left to the share-count warning. A target this run follows cut it on this very day, if one did: its fill is
        its follower's to book (_book_target_fill). Returns whether anything was booked, None when the account can't
        be read."""
        tid, symbol = t["id"], t["symbol"]
        if tid in self._targets:
            return False                                 # one just filled no longer works, and may not be booked yet
        fresh, tags = self.repo.get_trade(tid), (stop_tag(tid), target_tag(tid))
        resting = {o.tag: o for o in working if o.tag in tags}
        stop = resting.get(stop_tag(tid))
        if stop is None or len(resting) > 1 or not fresh or fresh.get("status") == "CLOSED":
            return False                                 # (what a target still working has filled is its follower's)
        on_record, left = abs(float(fresh.get("quantity") or 0.0)), float(stop.submitted_qty or 0.0)
        if not 0 < left < on_record - 1e-9:
            return False
        record = self._record_of(t)
        asked, target = 0.0, None                        # the stop's shares as last asked for, and the target beside it
        for o in record.get("orders") or []:             # oldest first
            req = o.get("request") if isinstance(o.get("request"), dict) else {}
            qty = float(req.get("qty") or 0.0)
            if o.get("action") == "MODIFY" and str(req.get("order_id")) == str(stop.order_id) and qty > 0:
                asked = qty if o.get("ok") else min(asked, qty)     # (one that got no answer may have been taken)
            elif o.get("action") == "PLACE" and o.get("ok") and str(o.get("order_id")) == str(stop.order_id):
                asked, target = qty, None
            elif o.get("action") == "PLACE" and o.get("ok") and req.get("tag") == target_tag(tid):
                target = {**req, "order_id": str(o.get("order_id") or "")}
        limit = float(target.get("limit") or 0.0) if target else 0.0
        if not limit:
            return False
        booked = sum(float(f.get("quantity") or 0.0) for f in record.get("fills") or []
                     if f.get("leg") == "EXIT" and str(f.get("broker_order_id") or "") == target["order_id"])
        sold = min(asked - left, float(target["qty"] or 0.0)) - booked
        if sold <= 1e-9:
            return False
        beyond = self._beyond_the_account(fresh)
        if beyond is None:
            return None
        take = min(sold, beyond, on_record - left)
        if take <= 1e-9:
            return False
        plan = scale_out_plan(fresh, getattr(self, "exit_cfg", None))
        log.warning("TARGET FILLED ON AN EARLIER DAY  %s %s: its stop is down to %s of %s shares - %s booked at the "
                    "target's %.2f", symbol, tid, f"{left:,.0f}", f"{asked:,.0f}", f"{take:,.0f}", limit)
        self._book_exit(symbol, tid, limit, take, "target-1", True, plan[1] if plan else {}, limit,
                        order_id=target["order_id"])
        try:
            self.repo.update_trade_risk(tid, note_append=(
                f"{take:,.0f} shares sold by the target on an earlier day have no execution at the broker (IBKR keeps "
                f"only today's) - booked at its limit, {limit:.2f}"))
        except Exception:  # noqa: BLE001 - the booking stands without its note
            log.debug("the note on %s's estimated exit couldn't be saved", tid, exc_info=True)
        return True

    def _unseen_fills_first(self, t: Dict[str, Any], working: Optional[List[OrderResult]],
                            qty: Optional[float]) -> Tuple[Dict[str, Any], Any, str]:
        """Before an exit sells any of a trade's shares, what the trade's own orders filled that nothing here heard of
        comes off its record (_book_unseen_fills): an exit sized from a record that still holds those shares would
        sell them again. Returns the record as it is then, the executions read for it (UNREAD: none were needed; None:
        they, or the ``working`` orders, couldn't be) and why the exit must wait - "" when it may go on. A whole exit
        goes on in the same call, for what the record then holds. A part of the position (``qty``: the first target's)
        waits for its next try once something was booked: its size, and the stop and target it leaves the rest with,
        were worked out from the record as it was. What the stock's other records' orders filled is booked along with
        it: whether shares on record are missing from the account is asked of all of them together (_too_soon)."""
        tid = t["id"]
        if (tid in self._fills_looked or t.get("pair_id")
                or not getattr(self.broker, "supports_native_stop", False)):
            return t, UNREAD, ""
        part = qty is not None and 0 < float(qty) < abs(float(t["quantity"])) - 1e-9
        executions = (self._executions(t["symbol"], timeout=self.UNSEEN_READ_TIMEOUT_S) if working is not None
                      else None)
        if executions is None:
            return t, None, ""
        for other in self.repo.open_trades():
            if (other["symbol"] == t["symbol"] and other["id"] != tid and not other.get("pair_id")
                    and (other.get("broker") or "paper") == self.venue and not other.get("other_account")):
                try:
                    self._book_unseen_fills(other, working, executions)
                except BookingFailed:
                    pass                                 # (said as it failed) booked on a later look; this one goes on
        if self._book_unseen_fills(t, working, executions):
            t = self.repo.get_trade(tid) or t
            if part:
                return t, executions, ("An order of this position filled while the app wasn't following it - booked. "
                                       "What is left to sell is decided afresh.")
        return t, executions, ""

    def _too_soon(self, t: Dict[str, Any], part: bool, reason: str, executions: Any) -> str:
        """Why an exit must wait until it is sure which of the position's shares are still there, "" when it may go.
        In the minute after a connect the broker's orders, executions and share count are still reloading: a fill
        missing among them may have happened all the same, and an exit sent then sells on a guess. What waits:

        * a ``part`` of the position (the first target) waits that minute out, whatever the lists show, and after it for
          as long as the ``executions`` can't be read (None) and the account doesn't show every share on record. That
          part may have gone already, and nothing caps a second one: it would take the shares that were to run on.
          Only profit waits on it (a time exit due meanwhile goes for the whole: ExitManager._manage);
        * a whole exit that isn't protective (a target, the end of the day, a close by hand) waits within that minute
          when its stock has another record and the account shows fewer shares than the two hold: nothing says yet
          whose were sold, and it could sell the other's. With one record there is nothing to guess: all that is left
          of the position goes, whatever sold the rest.

        A protective exit - the price is through the stop - never waits here: it goes for what the record holds, capped
        by the shares the account shows. A stop missed is worse than a fill booked a minute late. (Nor does a pair's
        leg wait: the pair desk closes both together, and rests no orders for them.)"""
        reloading = self._broker_resyncing()
        if t.get("pair_id") or (reason in PROTECTIVE and not part):
            return ""
        if part and reloading:
            return ("The broker has only just connected and is still reloading its orders, fills and shares - this "
                    "part waits to be sure it wasn't sold meanwhile.")
        if part:
            unsure = executions is None                  # (the minute is over)
        else:
            unsure = reloading and any(x["symbol"] == t["symbol"] and x["id"] != t["id"]
                                       for x in self.repo.open_trades())
        if unsure and not self._shares_all_there(t):
            return ("The account shows fewer shares than are on record, and the broker's executions don't say yet "
                    "which were sold - waiting to be sure they weren't this position's.")
        return ""

    def _shares_all_there(self, t: Dict[str, Any]) -> bool:
        """Whether the account shows every share the stock's records on this side hold, but for those the trade's own
        resting orders have filled while still working (they come off its record once the order is done)."""
        beyond = self._beyond_the_account(t)
        return beyond is not None and beyond <= (self.resting_filled(t["id"]) or 0.0) + 1e-9

    def _beyond_the_account(self, t: Dict[str, Any]) -> Optional[float]:
        """The shares that the stock's records on a trade's side hold beyond what the account shows (negative: it shows
        more). None when the account can't be read."""
        held = self._held_quantity(t["symbol"])
        if held is None:
            return None
        recorded = sum(abs(float(x.get("quantity") or 0.0)) for x in self.repo.open_trades()
                       if x["symbol"] == t["symbol"] and x["side"] == t["side"] and not x.get("other_account")
                       and (x.get("broker") or "paper") == self.venue)
        return recorded - max(0.0, held if t["side"] == "LONG" else -held)

    def _protect_positions(self) -> None:
        """Make the broker's resting orders match the trade records: place, resize, move, cancel."""
        if not self.native_stops_on() or getattr(self.broker, "is_connected", True) is False:
            return
        # one opened in another account than the one connected now rests nothing here - and keeps what rests there: a
        # stop of its that the broker lists without naming its account stays among the open trades' (open_ids). Nor is
        # it weighed against the shares this account holds (_fit_to_shares)
        records, away = self._open_by_account()
        trades = [t for t in records if not t.get("pair_id")]
        open_ids = {t["id"] for t in trades + away if not t.get("pair_id")}
        self._cut &= open_ids
        self._replacing &= open_ids
        for tid in [k for k in self._cut_said if k not in open_ids]:
            del self._cut_said[tid]
        for book in (self._stops, self._targets):
            for tid in [k for k in book if k not in open_ids]:
                # the record closed some other way (by hand in TWS, by the position check): nothing may outlive it
                gone = book.pop(tid)
                self._cancel_quietly(gone.order_id, "its trade record closed some other way", gone)
        # a trade whose exit is working, or whose orders an exit is standing down this moment - or asked the broker to
        # cancel on an earlier try, with its word on that still to come - is the exit's
        exiting = self.pending_exit_trade_ids() | self._claimed()
        self._look_for_unknown_targets(open_ids - exiting)
        now, working, placed, unreadable = time.monotonic(), None, False, False
        self._fit_to_shares(trades, records, exiting, now)
        # the records giving way to the shares held go first: another's pair placed afresh finds the room they leave
        for t in sorted(trades, key=lambda t: t["id"] not in self._cut):
            tid, qty, price = t["id"], abs(float(t.get("quantity") or 0.0)), self._record_stop(t)
            if tid in exiting or qty <= 0 or not price or self._cancel_asked(tid) or self.fill_unbooked(tid):
                continue                                 # (an order that filled is never moved or replaced unbooked)
            if (tid in self._cut and tid in self._stops and tid not in self._targets
                    and self._stops[tid].qty >= qty - 1e-9):
                # the stop covers all the record holds again - it grew back, or the record was put right: the pair next
                self._whole_again(tid)
                self._target_retry.pop(tid, None)
            if tid in self._stops and self._pair_is_wrong(t, now):
                # a pair is stood down only once the broker's orders have been read for its fresh one: never a stop
                # cancelled that can't be placed afresh (the list is read again next pass)
                if working is None and not unreadable:
                    working = self._orders_for_certain()
                    unreadable = working is None
                if unreadable:
                    continue
                if self._coverable(t, qty, working)[0] > 0:
                    self._target_retry[tid] = now + self.TARGET_RETRY_S     # one try per while, whatever comes of it
                    placed = self._rebuild(t, working) or placed         # (it holds the trade's orders itself)
                    continue
                # stood down now, no stop could be placed again (the account doesn't show the shares, or not for sure
                # yet): what rests is left resting, its price still kept up below
            # the pass holds the trade's orders while it places or moves them: a manual close or a quit on another
            # thread waits meanwhile - and one that came and went since the pass began is seen here
            if not self._claim_resting(tid):
                continue
            try:
                if tid in self.pending_exit_trade_ids():
                    continue
                st = self._stops.get(tid)
                if st is None:
                    if unreadable or now < self._stop_retry.get(tid, 0.0) or self._broker_resyncing():
                        continue                         # just (re)connected: its order list is still loading
                    if working is None:
                        working = self._orders_for_certain()
                    if working is None:
                        unreadable = True                # the broker couldn't be asked: never place blind
                        continue
                    fresh = self.repo.get_trade(tid)
                    if not fresh or fresh.get("status") == "CLOSED":
                        continue                         # an exit that filled at once, since the pass began
                    self._place_stop(t, qty, price, working)
                    placed = True
                    continue
                if abs(st.qty - qty) > 1e-9:
                    # the record's shares changed (a scale-out booked) - or the target's group took some off at the broker
                    size = self._stop_size(st, qty, t["side"])
                    if size is not None and abs(size - st.qty) > 1e-9:
                        self._move_stop(st, price, size)
                        continue
                if abs(st.price - price) >= tick(price) and now - st.moved_at >= self.STOP_MOVE_S:
                    self._move_stop(st, price)           # the price alone: the size stays as the broker holds it
            finally:
                self._release_resting(tid)
        self._watch_unprotected(trades, exiting, now, unreadable)
        if unreadable:
            return                                       # the sweep reads the list again next pass
        if now - self._swept_at >= self.SWEEP_S:
            self._swept_at = now
            # a list read before this pass placed or cancelled anything is stale: read the broker's orders again
            self._sweep_stops(open_ids, working if working is not None and not placed else self._working_at_broker())

    def _fit_to_shares(self, trades: List[Dict[str, Any]], records: List[Dict[str, Any]], exiting: set,
                       now: float) -> None:
        """Where the account holds fewer shares than a stock's records add up to - some sold in the broker's own
        window, say - bring the stops resting for them down to the shares held: all of them triggering would sell more
        than is there, and open a position the other way. A stop is only ever made smaller than its record here, never
        bigger (_stop_size grows it back when the shares come back), and the shares still held keep theirs.

        A shortfall counts once two passes in a row, SHORTFALL_S apart, have seen it (``_fewer``, which also lets
        _place_stop rest a stop for the shares that are there): a fill reaches the account and its order's report at
        slightly different moments, and a rising share count is an entry still landing. Nothing is concluded while the
        positions can't be read or are reloading after a connect, while an entry or an exit of the app's is out for
        the stock, once one of its stops has begun to fill, nor for a stock with records both ways, of which the
        account shows only the difference. What a target has filled while it works on is out of the account before its
        record hears of it: that is no shortfall.

        The newest record gives way first, so the older one keeps its stop whole. A stop alone is cut in place. One
        with a target beside it is only marked here (``_cut``), as the target could sell more than is there too: this
        pass stands the pair down and rests a stop alone for the shares held (_rebuild)."""
        self._fewer = {}
        before, self._short_seen = self._short_seen, {}
        if not trades or self._broker_resyncing():
            return
        try:
            account = self.broker.get_account()
        except Exception:  # noqa: BLE001 - the positions can't be read: nothing is known, so nothing changes
            return
        stocks: Dict[str, List[Dict[str, Any]]] = {}
        for t in trades:
            stocks.setdefault(t["symbol"], []).append(t)
        flying = self.symbols_in_flight()
        for symbol, mine in stocks.items():
            position = account.position(symbol)
            signed = float(position.quantity) if position is not None else 0.0
            held = max(0.0, signed if mine[0]["side"] == "LONG" else -signed)
            recorded = sum(abs(float(t.get("quantity") or 0.0)) for t in mine)
            if (recorded <= held + 1e-9 or symbol in flying
                    or len({r["side"] for r in records if r["symbol"] == symbol}) > 1
                    or any(t["id"] in exiting or self._cancel_asked(t["id"]) or self.fill_unbooked(t["id"])
                           for t in mine)):
                continue
            sold = self._targets_have_sold(mine)
            if sold is None or recorded - sum(sold) <= held + 1e-9:
                continue
            state = tuple((t["id"], t.get("quantity"), part) for t, part in zip(mine, sold))
            since, shares, was = before.get(symbol) or (now, held, None)
            if was != state or held > shares + 1e-9:
                since = now                              # the first look, or something landed since the last one
            self._short_seen[symbol] = (since, held, state)
            if was != state or held > shares + 1e-9 or now - since < self.SHORTFALL_S:
                continue
            self._fewer[symbol] = held
            over = sum(self._stops[t["id"]].qty for t in mine if t["id"] in self._stops) - held
            for t in sorted(mine, key=lambda t: (str(t.get("entry_time") or ""), t["id"]), reverse=True):
                if over <= 1e-9:
                    break
                st = self._stops.get(t["id"])
                if st is not None:
                    left = float(int(max(0.0, st.qty - over) + 1e-9))     # whole shares, never more than are left
                    over -= st.qty - left
                    self._cut_stop(t, st, left)

    def _targets_have_sold(self, trades: List[Dict[str, Any]]) -> Optional[List[float]]:
        """For each of ``trades``, the shares its resting target has filled while still working. None when the broker
        can't say, or a stop resting for one of them has begun to fill: its shares are leaving the account now."""
        sold: List[float] = []
        try:
            for t in trades:
                st, tg = self._stops.get(t["id"]), self._targets.get(t["id"])
                if st is not None and float(self.broker.get_order(st.order_id).filled_qty or 0.0) > 0:
                    return None
                sold.append(float(self.broker.get_order(tg.order_id).filled_qty or 0.0) if tg is not None else 0.0)
        except Exception:  # noqa: BLE001
            return None
        return sold

    def _cut_stop(self, t: Dict[str, Any], st: _Stop, left: float) -> None:
        """Bring one record's stop down to ``left`` shares, those the account still holds for it (_fit_to_shares): in
        place when it rests alone, marked for the rebuild later in this pass when a target rests beside it - and
        cancelled, with its target, when none are left for it."""
        tid = t["id"]
        if left > 0 and tid in self._targets:
            self._cut.add(tid)
            return
        if not self._claim_resting(tid):
            return                                       # an exit is standing them down this moment
        try:
            if left > 0:
                done = self._move_stop(st, st.price, left)
            else:
                # the broker's word on the cancel is waited for, and one that filled meanwhile is booked instead
                done = self._stand_down(tid, "the account no longer holds the shares it covered") == "cancelled"
                if done:
                    self._stop_retry[tid] = time.monotonic() + self.SHARES_RETRY_S
            if done:
                self._cut.add(tid)
                self._say_cut(t, left)
        finally:
            self._release_resting(tid)

    def _whole_again(self, trade_id: str) -> None:
        """The stop for a trade covers all its record holds once more: its target may rest beside it again."""
        self._cut.discard(trade_id)
        self._cut_said.pop(trade_id, None)

    def _covered(self, t: Dict[str, Any], qty: float, working: List[OrderResult]) -> float:
        """The shares of a record's ``qty`` that its stop may cover: all of them, or the fewer the account holds for it
        (less those the stock's other records' orders cover) - what a part exit leaves its stop comes off these. Asked
        of the account each time: that a stop was cut to the shares held (``_cut``) is forgotten in a restart, and one
        not cut yet covers too many. With no word on the shares held, no more than the stop rests for."""
        st = self._stops.get(t["id"])
        if st is None:
            return qty
        held, long = self._held_quantity(t["symbol"]), t["side"] == "LONG"
        if held is None:
            return min(qty, st.qty)
        others = self._covered_for_others(t["id"], t["symbol"], t["side"], Side.SHORT if long else Side.LONG, working)
        return max(0.0, min(qty, (held if long else -held) - others))

    def _say_cut(self, t: Dict[str, Any], left: float) -> None:
        """Say, once for each size, that a record's stop covers ``left`` shares because the account holds fewer than
        its records (0: that it was cancelled)."""
        tid, symbol, held = t["id"], t["symbol"], self._fewer.get(t["symbol"], 0.0)
        if self._cut_said.get(tid) == left:
            return
        self._cut_said[tid] = left
        qty = abs(float(t.get("quantity") or 0.0))
        more = "buy back more than was sold short" if t.get("side") == "SHORT" else "sell more than is there"
        if left > 0:
            what = (f"the stop at the broker now covers {left:,.0f} of the {qty:,.0f} on this record, as a bigger one "
                    f"could {more}. It grows again if the shares come back")
        elif held > 0:
            what = (f"the stop for one of its records ({qty:,.0f} shares) was cancelled - the stock's other stop "
                    f"covers what is held, and the two together could {more}")
        else:
            what = (f"the stop for its record ({qty:,.0f} shares) was cancelled, as it could only have opened a "
                    f"position the other way")
        there = f"only {held:,.0f}" if held > 0 else "none"
        reason = (f"{symbol}: the account holds {there} of the shares on record - {what}. Check the position at the "
                  f"broker")
        log.warning("STOP CUT TO THE SHARES HELD  %s", reason)
        self.bus.publish("stop.cut", trade_id=tid, symbol=symbol, qty=left, recorded=qty, held=held, reason=reason)

    def _watch_unprotected(self, trades: List[Dict[str, Any]], exiting: set, now: float,
                           unreadable: bool = False) -> None:
        """Say so - in the log and on the dashboard, and again every few minutes - when a position has
        had no stop at the broker for a while. It places nothing: the reason is always one where an
        order would be unsafe or impossible (the broker shows no shares, or fewer than the record; its
        orders couldn't be read - ``unreadable``, this pass; it refused the stop), and while the app runs its
        exit manager still watches the price and sends the exit itself. What it can't do is protect it while
        the app is off - nor, while the orders can't be read, send the exit of a trade never looked for in a
        full list (_take_over_for_exit holds it back: an earlier run's stop may rest), which it says too."""
        bare = set()
        for t in trades:
            tid = t["id"]
            if tid in exiting or tid in self._stops or not abs(float(t.get("quantity") or 0.0)) or not self._record_stop(t):
                continue
            bare.add(tid)
            since = self._bare_since.setdefault(tid, now)
            if (self._broker_resyncing() or now - since < self.UNPROTECTED_WARN_S
                    or now - self._bare_warned.get(tid, float("-inf")) < self.UNPROTECTED_REPEAT_S):
                continue
            self._bare_warned[tid] = now
            minutes = (now - since) / 60.0
            reason = self._stop_notes.get(tid) or (
                f"{t['symbol']}: the broker's working orders couldn't be read, so none could be placed" if unreadable
                else f"{t['symbol']}: the broker hasn't taken one yet")
            held = unreadable and tid not in self._left_looked
            log.warning("NO STOP AT THE BROKER  %s has had none for %.1f min - %s. %s", t["symbol"], minutes, reason,
                        "Its exit waits too, until the broker's orders can be read - an earlier run's stop may rest "
                        "there" if held else "The app still watches the price and exits it itself while it runs")
            self.bus.publish("stop.missing", trade_id=tid, symbol=t["symbol"], minutes=round(minutes, 1), reason=reason,
                             exit_held=held)
        for book in (self._bare_since, self._bare_warned):
            for tid in [k for k in book if k not in bare]:
                del book[tid]

    def unprotected(self) -> List[str]:
        """The open trades with no stop at the broker right now (after the first pass has looked)."""
        return sorted(self._bare_since)

    def _pair_is_wrong(self, t: Dict[str, Any], now: float) -> bool:
        """Whether what rests for a trade has the wrong *shape* - something a price move can't fix:
        no target where one belongs, or a target for other shares or another price."""
        tid = t["id"]
        tg = self._targets.get(tid)
        plan = self._target_plan(t)
        if plan is None:
            return tg is not None                        # a target rests that the record no longer has
        if tg is None:
            return now >= self._target_retry.get(tid, 0.0) and not self._broker_resyncing()
        return abs(tg.qty - plan[0]) > 1e-9 or abs(tg.price - plan[1]) >= tick(plan[1])

    def _target_plan(self, t: Dict[str, Any]) -> Optional[Tuple[float, float]]:
        """The shares and the price of the target that should rest for a trade: the part that
        comes off at the first target when it scales out, all of it otherwise. None when no target
        rests for it - none on the record, targets off, a broker that refused the pair, an account that holds
        fewer shares than the record (``_cut``: the app works the target itself, for the shares that are there), or
        one that got no answer as it was placed and may rest there (``_targets_unknown``)."""
        if (not self.native_targets_on() or t["id"] in self._plain or t["id"] in self._cut
                or t["id"] in self._targets_unknown or not t.get("target_price")):
            return None
        qty = abs(float(t.get("quantity") or 0.0))
        if qty <= 0:
            return None
        part = scale_out_plan(t, self.exit_cfg)
        return (part[0] if part else qty), on_tick(float(t["target_price"]))

    def _orders_for_certain(self) -> Optional[List[OrderResult]]:
        """The broker's working orders, or None when it couldn't be asked - an empty answer must mean
        "nothing is resting", or a second order gets placed beside one that is. A broker that isn't
        connected isn't asked: it can say nothing of its orders then."""
        if getattr(self.broker, "is_connected", True) is False:
            return None
        try:
            return [o for o in self.broker.list_orders("WORKING") if o.status not in DONE_STATUSES]
        except Exception:  # noqa: BLE001
            log.debug("could not list the broker's orders before placing a stop", exc_info=True)
            return None

    @staticmethod
    def _record_stop(t: Dict[str, Any]) -> float:
        price = t.get("stop_price") or t.get("initial_stop_price")
        return on_tick(float(price)) if price else 0.0

    # ------------------------------------------------------------------ #
    #  Placing, moving, losing                                           #
    # ------------------------------------------------------------------ #
    def _coverable(self, t: Dict[str, Any], qty: float, working: List[OrderResult]) -> Tuple[float, str, bool]:
        """The shares of a record's ``qty`` a stop may be placed for now: all of them when the account shows them,
        those that are there once it has been found to hold fewer for good (_fit_to_shares), else none. With it, why
        when it is none, and whether the account holds some (a fill may still be landing). An account that can't be
        read doesn't hold a stop back."""
        symbol, long = t["symbol"], t["side"] == "LONG"
        exit_side = Side.SHORT if long else Side.LONG
        held = self._held_quantity(symbol)
        if held is None:
            return qty, "", False
        # shares other closing orders are selling this moment - the close of shares without a record, an exit of
        # another record or one sent by hand - are no cover: a stop beside them could sell the same shares twice
        selling = self._closing_quantity(symbol, exit_side, working)
        # ...nor are the shares the stock's other records' resting orders already cover: each record is checked
        # against the whole account, so two records could otherwise rest stops for more shares than it holds
        others = self._covered_for_others(t["id"], symbol, t["side"], exit_side, working)
        room = abs(held) - selling - others if (held > 0) == long else 0.0
        if room >= qty - 1e-9:
            return qty, "", True
        there = float(int(max(0.0, room) + 1e-9))        # whole shares
        if there > 0 and symbol in self._fewer:
            return there, "", True
        # never rest an order the account can't cover - triggered, it would open a position the other way
        return 0.0, (f"{symbol}: no stop placed - the broker shows {held:,.0f} shares"
                     + (f", {selling:,.0f} of them being sold by orders working there" if selling else "")
                     + (f", {others:,.0f} of them covered by the orders resting for the stock's other "
                        "record(s)" if others else "")
                     + f", the record {qty:,.0f}"), (held > 0) == long and abs(held) > 0

    def _place_stop(self, t: Dict[str, Any], qty: float, price: float, working: List[OrderResult]) -> None:
        """Rest the stop for a trade - and, in one one-cancels-all group with it, its target. A stop alone, for the
        shares that are there, while the account holds fewer than the record (_coverable)."""
        tid, symbol = t["id"], t["symbol"]
        if self._follow_left(t, working, qty, price):    # an earlier run's orders: follow them, never double them
            return
        size, why, arriving = self._coverable(t, qty, working)
        if size <= 0:
            now = time.monotonic()
            bare_s = now - self._bare_since.get(tid, now)
            if bare_s < self.SHARES_RETRY_S and tid not in self._cut_said:
                return                                   # the account hears of a fill a moment late: look next pass
            if tid in self._cut_said:
                self._stop_notes[tid] = why              # the dashboard has heard that its stop was let go
            else:
                self._note_once(tid, why)
            # a fill the account may only be about to show, whole or in pieces: look again soon
            arriving = arriving or bare_s < self.SHARES_LAND_S
            self._stop_retry[tid] = now + (self.SHARES_RETRY_S if arriving else self.STOP_RETRY_S)
            return
        if size < qty - 1e-9:
            self._cut.add(tid)
        else:
            self._whole_again(tid)
        qty = size
        long = t["side"] == "LONG"
        exit_side = Side.SHORT if long else Side.LONG
        plan = self._target_plan(t)
        self._group_seq += 1                             # a group's name is never used twice: a finished one can't take orders
        group = f"oca:{tid}:{int(time.time())}:{self._group_seq}" if plan else ""
        req = OrderRequest(symbol=symbol, side=exit_side, quantity=qty, order_type=OrderType.STOP, stop_price=price,
                           tif=TimeInForce.GTC, is_entry=False, client_tag=stop_tag(tid), oca_group=group,
                           oca_type=OCA_REDUCE if group else 0)
        sent_at = dt.datetime.now(dt.timezone.utc)
        try:
            res = self.broker.place_order(req)
        except (OrderNotSent,) + OUTCOME_UNKNOWN as e:
            # no refusal: it never went out, or may rest at the broker all the same - the next try, in a few seconds,
            # first looks for it among the broker's orders by its tag and takes it over (_follow_left), never doubles it
            self._audit("PLACE", req, {"error": str(e), "outcome": "not sent" if isinstance(e, OrderNotSent)
                                       else "unknown"}, ok=False, trade_id=tid, msg=str(e), ts=sent_at)
            if not isinstance(e, OrderNotSent):
                # ...nor does an exit go out beside it before the broker's orders have been read (_take_over_for_exit),
                # or what it filled by then has been booked
                self._left_looked.discard(tid)
                self._look_again(tid)
            self._stop_retry[tid] = time.monotonic() + self.SHARES_RETRY_S
            log.warning("PROTECTIVE STOP  %s: the stop got no answer from the broker in time (%s) - looked for there "
                        "before another is placed", symbol, e)
            return
        except BrokerError as e:
            self._audit("PLACE", req, {"error": str(e)}, ok=False, trade_id=tid, msg=str(e), ts=sent_at)
            self._stop_retry[tid] = time.monotonic() + self.STOP_RETRY_S
            if group:
                self._refused_pair(tid, symbol, str(e))
            else:
                self._note_once(tid, f"{symbol}: the broker refused the protective stop: {e}")
            return
        self._audit("PLACE", req, res, ok=True, trade_id=tid, msg="protective stop", ts=sent_at)
        self._stops[tid] = _Stop(res.order_id, tid, symbol, qty, price, moved_at=time.monotonic(), group=group)
        self._stop_notes.pop(tid, None)
        log.info("STOP AT BROKER  %s %s x%s @ %.2f (order %s)", symbol, "sell" if long else "buy", qty, price, res.order_id)
        self.bus.publish("stop.placed", trade_id=tid, symbol=symbol, qty=qty, stop_price=price, order_id=res.order_id)
        if tid in self._cut:
            self._say_cut(t, qty)
        if plan:
            self._place_target(tid, symbol, exit_side, min(plan[0], qty), plan[1], group)

    def _covered_for_others(self, trade_id: str, symbol: str, side: str, exit_side: Side,
                            working: Optional[List[OrderResult]] = None, unfilled: bool = False) -> float:
        """Shares of ``symbol`` that the orders resting for the stock's *other* open records can still sell (or buy
        back). A stop is placed, or grown, only for shares these leave: with two records in one stock and an
        account holding fewer shares than the two add up to (some sold in the broker's own window, say), every
        stop passed the check against the whole position, and both triggering would have left the account short.
        An exit leaves them too (Executor._send_exit): ``unfilled`` counts those stops for what the broker holds them
        for this moment, less what they have filled, as that is out of the account. A stop placed or grown counts them
        whole: the account may hear of the fill a moment later, and the stop would get shares just being sold.

        Per record, its stop's shares: a stop and its target share a group, and the broker cuts the stop by what
        the target fills, so the stop is what the pair can still close. A target with no stop beside it counts for
        what it has left to fill. The orders this run follows are counted as it holds them (a size changed earlier in
        this pass included); of the broker's list (``working``), only the ``stop:`` / ``tgt:`` orders of other records
        that this run doesn't follow - an earlier run's, not taken over yet. A record on the other side of the stock
        is no claim on these shares, nor is one opened in another account (the broker's list leaves out that account's
        orders, but for one that names no account); one that can't be read is counted, the cautious way."""
        stops: Dict[str, float] = {}
        targets: Dict[str, float] = {}

        def left(o: _Stop) -> float:
            """What an order this run follows has still to fill."""
            try:
                res = self.broker.get_order(o.order_id)
            except Exception:  # noqa: BLE001 - the broker can't say: all of it, the cautious way
                return float(o.qty or 0.0)
            if res.status in DONE_STATUSES and not _unconfirmed_cancel(res):
                return 0.0
            return max(0.0, float(res.submitted_qty or o.qty or 0.0) - float(res.filled_qty or 0.0))

        for other, st in list(self._stops.items()):
            if other != trade_id and st.symbol == symbol:
                stops[other] = left(st) if unfilled else float(st.qty or 0.0)
        for other, tg in list(self._targets.items()):
            if other != trade_id and tg.symbol == symbol and other not in stops:
                targets[other] = left(tg)                # a target alone
        followed = {o.order_id for book in (self._stops, self._targets) for o in list(book.values())}
        for o in working or []:
            tag = o.tag or ""
            is_stop = tag.startswith(TAG)
            other = tag[len(TAG):] if is_stop else tag[len(TARGET_TAG):] if tag.startswith(TARGET_TAG) else ""
            if (not other or other == trade_id or o.symbol != symbol or o.status in DONE_STATUSES
                    or o.order_id in followed or other in self._stops
                    or (o.side is not None and o.side is not exit_side)):
                continue
            book = stops if is_stop else targets
            book[other] = max(book.get(other, 0.0), float(o.submitted_qty or 0.0) - float(o.filled_qty or 0.0))
        total = 0.0
        for other in {*stops, *targets}:
            shares = stops[other] if other in stops else targets[other]
            if shares <= 0:
                continue
            try:
                record = self.repo.get_trade(other)
            except Exception:  # noqa: BLE001
                record = None
            if record and record.get("side") and record["side"] != side:
                continue                                 # a record the other way: its orders close other shares
            if record and record.get("other_account"):
                continue                                 # opened in another account: they sell the shares held there
            total += shares
        return total

    def _follow_left(self, t: Dict[str, Any], working: List[OrderResult], qty: float, price: float,
                     target_alone: bool = False, executions: Any = UNREAD) -> str:
        """Take over the stop - and the target - an earlier run left resting at the broker for a trade. Returns
        "followed" (they are this run's now), "booked" (one had filled while the app was off: what it filled is
        booked, and the pair is cancelled, to be placed afresh once the cancels have landed) or "" (nothing was
        left). With ``target_alone`` a target left without its stop is taken over too - for an exit about to go
        out, which must stand it down; a pass that places stops leaves it to the sweep once the fresh pair rests.
        ``executions``: the broker's, when the caller has read them (None: they couldn't be)."""
        tid, symbol = t["id"], t["symbol"]
        left = [o for o in working if o.tag == stop_tag(tid)]
        targets = [o for o in working if o.tag == target_tag(tid)]
        if not left and not (target_alone and targets):
            if not targets:
                self._looked_for_left(tid)               # nothing an earlier run left rests for it
            return ""
        keep = left[0] if left else None
        if self._book_filled_while_off(t, keep, targets[0] if targets else None, executions):
            # one that has filled isn't followed - finishing, it would report the shares just booked again: the
            # pair is cancelled and, once the cancels have landed, placed afresh for what the record now holds
            self._left_looked.discard(tid)               # until the cancels show in a full list (see _drop_resting)
            for oid, o in {o.order_id: o for o in left + targets}.items():
                self._cancel_quietly(oid, "filled while the app was off - placed afresh for what the record holds", o)
            self._stop_retry[tid] = time.monotonic() + self.SHARES_RETRY_S
            log.info("the order(s) resting at the broker for %s filled while the app was off: booked, and "
                     "replaced by a fresh pair for what the record holds", tid)
            return "booked"
        if keep is not None:
            self._stops[tid] = _Stop(keep.order_id, tid, symbol, float(keep.submitted_qty or qty),
                                     float(keep.stop_price or price), group="adopted" if targets else "")
        if targets:
            first = targets[0]
            self._targets[tid] = _Stop(first.order_id, tid, symbol, float(first.submitted_qty or 0.0),
                                       float(first.limit_price or 0.0), group="adopted")
            self._targets_unknown.pop(tid, None)
        kept = ({keep.order_id} if keep is not None else set()) | ({targets[0].order_id} if targets else set())
        extras = [o for o in left[1:] + targets[1:] if o.order_id not in kept]   # one listed twice is no second one
        for extra in extras:
            self._cancel_quietly(extra.order_id, "a second copy of the trade's resting order", extra)
        if not extras:
            self._looked_for_left(tid)                   # all an earlier run left for it is this run's now
        followed = ([f"stop {keep.order_id}"] if keep is not None else []) + \
            ([f"target {targets[0].order_id}"] if targets else [])
        log.info("following the order(s) already resting at the broker for %s: %s", tid, ", ".join(followed))
        return "followed"

    def _looked_for_left(self, trade_id: str) -> None:
        """Note that the broker's order list - a full one, past the re-sync after a connect - holds nothing for a trade
        that this run doesn't follow: no exit for it waits on a list that can't be read from here on."""
        if not self._broker_resyncing():
            self._left_looked.add(trade_id)

    def _take_over_for_exit(self, t: Dict[str, Any], working: Optional[List[OrderResult]],
                            executions: Any = UNREAD, reason: str = "") -> str:
        """Before the app's own exit for a trade this run follows no resting order for - the minute after a start,
        before the first pass has taken over what an earlier run left: a ``stop:``/``tgt:`` order for it in the
        broker's ``working`` orders is taken over, so the stand-down cancels it (and books any fill) like one of
        this run's. Returns "" when the exit may go on, or why it must wait. It waits when one of them filled
        while the app was off (booked here; the rest is being cancelled), and - for a trade that would have a stop
        at the broker - when nothing was found but the order list couldn't be read (``working`` None) or the
        broker is still reloading it after a connect: never a market exit blind beside a stop that may rest. A list
        that can't be read no longer holds back the exit of a trade this run has looked for an earlier run's orders
        for already, or opened itself: whatever rests for it is this run's own (it goes out capped by the shares
        held, as before there were resting orders). ``executions``: the broker's, as the exit has just read them.

        A target of this run's own that got no answer as it was placed may rest there too (``_targets_unknown``), and
        is taken over from the list the same way. While the list can't be read, or doesn't show it yet, the exit
        waits, or both could sell the shares - unless its ``reason`` is the stop: a missed stop is worse, and the
        target, on the other side of the price, is cancelled when it shows (_look_for_unknown_targets)."""
        tid = t["id"]
        if tid in self._targets_unknown:
            found = self._unknown_target_in(tid, working) if working is not None else None
            if found is not None and tid in self._stops:
                self._follow_unknown_target(tid, found)
            elif tid in self._targets_unknown and reason not in PROTECTIVE:
                return ("The target sent for this position got no answer from the broker in time - it is looked for "
                        "there before the exit goes out.")
        if tid in self._stops or tid in self._targets:
            return ""                                    # this run's own: the stand-down sees to them
        if working is not None:
            qty, price = abs(float(t.get("quantity") or 0.0)), self._record_stop(t)
            taken = self._follow_left(t, working, qty, price, target_alone=True, executions=executions)
            if taken == "booked":
                return ("An order resting at the broker for this position filled while the app was off - booked; "
                        "waiting for the broker to cancel the rest before sending the exit.")
            if taken:
                return ""
        guarded = self.native_stops_on() and not t.get("pair_id") and bool(self._record_stop(t))
        if not guarded or tid in self._left_looked:
            return ""
        if working is None:
            return ("The broker's working orders couldn't be read - waiting to be sure no stop is resting for this "
                    "position before sending the exit.")
        if self._broker_resyncing():
            return ("The broker has only just connected and is still reloading its orders - waiting to be sure no "
                    "stop is resting for this position before sending the exit.")
        return ""

    def _place_target(self, tid: str, symbol: str, exit_side: Side, qty: float, price: float, group: str) -> None:
        req = OrderRequest(symbol=symbol, side=exit_side, quantity=qty, order_type=OrderType.LIMIT, limit_price=price,
                           tif=TimeInForce.GTC, is_entry=False, client_tag=target_tag(tid), oca_group=group,
                           oca_type=OCA_REDUCE)
        sent_at = dt.datetime.now(dt.timezone.utc)
        try:
            res = self.broker.place_order(req)
        except (OrderNotSent,) + OUTCOME_UNKNOWN as e:
            # no refusal: it never went out, or may rest at the broker in the stop's group - the next passes look for it
            # there by its tag before the pair is placed afresh (_look_for_unknown_targets)
            unknown = not isinstance(e, OrderNotSent)
            self._audit("PLACE", req, {"error": str(e), "outcome": "unknown" if unknown else "not sent"}, ok=False,
                        trade_id=tid, msg=str(e), ts=sent_at)
            if unknown:
                self._targets_unknown[tid] = _Stop("", tid, symbol, qty, price, moved_at=time.monotonic(), group=group)
                self._look_again(tid)
            self._target_retry[tid] = time.monotonic() + self.SHARES_RETRY_S
            log.warning("TARGET AT BROKER  %s: the target got no answer from the broker in time (%s) - looked for "
                        "there before another is placed", symbol, e)
            return
        except BrokerError as e:
            self._audit("PLACE", req, {"error": str(e)}, ok=False, trade_id=tid, msg=str(e), ts=sent_at)
            self._target_retry[tid] = time.monotonic() + self.TARGET_RETRY_S
            log.warning("TARGET AT BROKER refused for %s: %s - the app works the target itself", symbol, e)
            return
        self._audit("PLACE", req, res, ok=True, trade_id=tid, msg="resting target", ts=sent_at)
        self._targets[tid] = _Stop(res.order_id, tid, symbol, qty, price, moved_at=time.monotonic(), group=group)
        log.info("TARGET AT BROKER  %s %s x%s @ %.2f (order %s, one-cancels-all with the stop)", symbol,
                 "sell" if exit_side is Side.SHORT else "buy", qty, price, res.order_id)
        self.bus.publish("target.placed", trade_id=tid, symbol=symbol, qty=qty, limit_price=price, order_id=res.order_id)

    def _look_for_unknown_targets(self, free: set) -> None:
        """Look for the targets whose placing got no answer in time (OrderOutcomeUnknown) among the broker's working
        orders. One found in the group of the stop it went out with, which still rests, is followed from here, never
        doubled by a fresh pair. One found with that stop gone, or for a trade not in ``free`` - closed since, or with
        an exit out for it, as one at the stop doesn't wait for this look (_take_over_for_exit) - is cancelled, pass
        after pass until the broker no longer lists it: nothing of its trade's is left for it to sell. Nothing is
        decided while the orders can't be read, or are reloading after a connect."""
        if not self._targets_unknown or self._broker_resyncing():
            return
        working = self._orders_for_certain()
        if working is None:
            return
        for tid, sent in list(self._targets_unknown.items()):
            found, st = self._unknown_target_in(tid, working), self._stops.get(tid)
            if found is None:
                continue
            if tid in free and st is not None and st.group == sent.group:
                self._follow_unknown_target(tid, found)
            else:
                sent.order_id = found.order_id           # (seen: it is gone once the list no longer shows it)
                self._targets_unknown[tid] = sent
                self._look_again(tid)                    # what it filled before the cancel lands is booked
                self._cancel_quietly(found.order_id, "a target that got no answer as it was placed, no longer wanted",
                                     found)

    def _unknown_target_in(self, trade_id: str, working: List[OrderResult]) -> Optional[OrderResult]:
        """The trade's target that got no answer as it was placed, when the broker's ``working`` orders show it: it is
        looked for no longer, and the caller sees to it. None while they don't. One not among them UNKNOWN_GIVE_UP_S
        after the call is taken as never sent, and the pair is placed afresh as for any missing target - or it is done,
        and its executions tell what it filled (_book_unseen_fills). One seen there before is done at once."""
        found = next((o for o in working if o.tag == target_tag(trade_id) and o.status not in DONE_STATUSES), None)
        sent = self._targets_unknown[trade_id]
        over = bool(sent.order_id) or time.monotonic() - sent.moved_at >= self.UNKNOWN_GIVE_UP_S
        if found is not None or (over and not self._broker_resyncing()):
            del self._targets_unknown[trade_id]
        return found

    def _follow_unknown_target(self, trade_id: str, found: OrderResult) -> None:
        """Follow a target that got no answer as it was placed, now that the broker shows it resting."""
        self._targets[trade_id] = _Stop(found.order_id, trade_id, found.symbol, float(found.submitted_qty or 0.0),
                                        float(found.limit_price or 0.0), moved_at=time.monotonic(),
                                        group=self._stops[trade_id].group)
        log.info("the target for %s that got no answer in time rests at the broker after all (order %s) - followed",
                 trade_id, found.order_id)

    def _rebuild(self, t: Dict[str, Any], working: List[OrderResult]) -> bool:
        """Stand down what rests for a trade and place the pair afresh, in a new group - an order
        can't change the group it is in. ``working``: the broker's orders, read before the stand-down
        (so nothing is stood down that can't be replaced). Returns whether anything was placed."""
        tid = t["id"]
        if not self._claim_resting(tid):
            return False                                 # an exit is standing them down this moment
        try:
            if tid in self.pending_exit_trade_ids():
                return False                             # an exit came and went since the pass began: it is the exit's
            gone = {o.order_id for o in (self._stops.get(tid), self._targets.get(tid)) if o is not None}
            stood = self._stand_down(tid, "stood down to be placed afresh")
            if stood == "busy":
                self._replacing.add(tid)                 # the cancel lands later: no stop lost then (_lose)
                return False
            self._replacing.discard(tid)
            if stood == "filled":
                return False
            fresh = self.repo.get_trade(tid)
            if not fresh or fresh.get("status") == "CLOSED":
                return False
            qty, price = abs(float(fresh.get("quantity") or 0.0)), self._record_stop(fresh)
            if qty <= 0 or not price:
                return False
            # the orders just cancelled no longer rest, though the list read before the stand-down still shows them
            self._place_stop(fresh, qty, price, [o for o in working if o.order_id not in gone])
            return True
        finally:
            self._release_resting(tid)

    def _move_stop(self, st: _Stop, price: float, qty: Optional[float] = None) -> bool:
        """Change the resting stop's trigger - and its shares, when ``qty`` is given. Without it the size
        is left as the broker holds it: a target in the stop's group that filled in part has already taken
        those shares off the stop, and resending the app's count would put them back. A broker that can't
        modify an order, or refuses the change, has it cancelled; the next pass places a fresh one. One that
        can't change it until it says what became of it (OrderInDoubt: a change it refused a moment after
        seeming to take it, say) leaves it resting where it is - it may well still protect the position - and
        its full order list, which settles it, is read on this pass: the move goes again after STOP_MOVE_S. So does a
        move the broker didn't answer in time: the stop rests, moved or not, and the next pass reads where. Each
        change asked for is audited (MODIFY): ok with what the broker holds the stop at, failed with why."""
        req = {"order_id": st.order_id, "symbol": st.symbol, "type": OrderType.STOP.value, "qty": qty, "stop": price,
               "from_stop": st.price, "tag": stop_tag(st.trade_id)}
        asked_at = dt.datetime.now(dt.timezone.utc)
        try:
            res = self.broker.modify_stop(st.order_id, stop_price=price, quantity=qty)
        except (OrderInDoubt, OrderNotSent) + OUTCOME_UNKNOWN as e:
            outcome = ("in doubt" if isinstance(e, OrderInDoubt) else "not sent" if isinstance(e, OrderNotSent)
                       else "unknown")
            self._audit("MODIFY", req, {"error": str(e), "outcome": outcome}, ok=False, trade_id=st.trade_id,
                        msg=f"the stop rests where it is meanwhile: {e}", ts=asked_at)
            log.info("the stop for %s isn't moved yet (%s) - it rests where it is meanwhile", st.trade_id, e)
            st.moved_at = time.monotonic()
            self._swept_at = 0.0
            return False
        except Exception as e:  # noqa: BLE001 - no modify on this venue, or the broker refused
            self._audit("MODIFY", req, {"error": str(e), "outcome": "refused"}, ok=False, trade_id=st.trade_id,
                        msg=f"refused - the stop is placed afresh: {e}", ts=asked_at)
            log.warning("could not move the stop for %s (%s) - replacing it", st.trade_id, e)
            self._drop_resting(st.trade_id, "its move was refused - placed afresh")
            self._stop_retry[st.trade_id] = time.monotonic() + 5.0      # let the cancel land before looking again
            return False
        self._audit("MODIFY", req, res, ok=True, trade_id=st.trade_id,
                    msg="protective stop moved" if qty is None else "protective stop resized", ts=asked_at)
        moved = abs(st.price - price) >= tick(price)
        held = float(getattr(res, "submitted_qty", 0.0) or 0.0)
        st.qty = float(qty) if qty is not None else (held or st.qty)  # in step with what the broker now holds
        st.price, st.moved_at = price, time.monotonic()
        if moved:
            self.bus.publish("stop.moved", trade_id=st.trade_id, symbol=st.symbol, qty=st.qty, stop_price=price)
        return True

    def _stop_size(self, st: _Stop, qty: float, side: Optional[str] = None) -> Optional[float]:
        """The shares a trade's stop should hold for ``qty`` shares on the record: those less what its resting
        target has filled while still working (the broker's group has already taken them off the stop; the record
        hears of them only when the target finishes), and no more than the broker holds the stop for now. Reading
        the stop brings ``st.qty`` in step with the broker. None when the broker can't say, or nothing would be
        left for the stop.

        A stop is grown back past what the broker holds - one shrunk for a part exit that never went, or cut to the
        shares held (_fit_to_shares) - only given the trade's ``side``, with no target resting (its group may have cut
        the stop further than the target's fill read here shows) and only as far as the account shows the shares, less
        those the stock's other records' resting orders already cover (_covered_for_others) and those an exit of
        another record is selling: never an order the account can't cover."""
        try:
            held = float(self.broker.get_order(st.order_id).submitted_qty or 0.0)
            tg = self._targets.get(st.trade_id)
            filled = float(self.broker.get_order(tg.order_id).filled_qty or 0.0) if tg is not None else 0.0
        except Exception:  # noqa: BLE001
            return None
        size = qty - filled
        if held > 0:
            st.qty = held
            if size > held + 1e-9:
                resting = tg is not None or st.trade_id in self._targets_unknown      # (one that may rest counts too)
                account = self._held_quantity(st.symbol) if side and not resting else None
                if account is None or (account > 0) != (side == "LONG"):
                    size = held
                else:
                    exit_side = Side.SHORT if side == "LONG" else Side.LONG
                    room = (abs(account) - self._exits_left(st.symbol)
                            - self._covered_for_others(st.trade_id, st.symbol, side, exit_side))
                    size = max(held, min(size, float(int(max(0.0, room) + 1e-9))))
        return size if size > 1e-9 else None

    def _drop_resting(self, trade_id: str, why: str = "its position closed") -> None:
        """Cancel and forget whatever rests for a trade - until a full order list shows it gone, an exit that finds the
        list unreadable waits for it (_take_over_for_exit): the cancel may not land."""
        self._left_looked.discard(trade_id)
        self._look_again(trade_id)
        for book in (self._targets, self._stops):
            o = book.pop(trade_id, None)
            if o is not None:
                self._cancel_quietly(o.order_id, why, o)

    def _lose(self, book: Dict[str, _Stop], o: _Stop, why: str) -> None:
        book.pop(o.trade_id, None)
        now = time.monotonic()
        if book is self._targets:
            # the app works the target itself meanwhile - nothing is unprotected, so this is no alarm
            self._target_retry[o.trade_id] = now + self.TARGET_RETRY_S
            log.info("the target order for %s is gone (%s)", o.symbol, why)
            return
        if o.trade_id in self._replacing and self._cancels_sent.pop(o.order_id, None) is not None:
            self._replacing.discard(o.trade_id)          # the app's own cancel, confirmed late: placed afresh now
            return
        if o.group and o.group != "adopted" and now - o.moved_at < self.REFUSED_WITHIN_S:
            self._refused_pair(o.trade_id, o.symbol, why)
            self._stop_retry[o.trade_id] = now + self.SHARES_RETRY_S
            return
        self._stop_retry[o.trade_id] = now + self.STOP_RETRY_S
        log.warning("STOP AT BROKER LOST  %s (order %s): %s - it will be placed again", o.symbol, o.order_id, why)
        self.bus.publish("stop.lost", trade_id=o.trade_id, symbol=o.symbol, order_id=o.order_id, reason=why)

    def _refused_pair(self, tid: str, symbol: str, why: str) -> None:
        """The broker wouldn't take the one-cancels-all pair: from here this trade gets a stop on
        its own, and the app works its target itself, as before there were resting targets."""
        self._plain.add(tid)
        target = self._targets.pop(tid, None)
        if target is not None:
            self._left_looked.discard(tid)               # its cancel may not land: see _drop_resting
            self._look_again(tid)
            self._cancel_quietly(target.order_id, "the broker refused the stop-and-target pair", target)
        self._note_once(tid, f"{symbol}: the broker refused the stop-and-target pair ({why}) - resting a stop alone")

    def _note_once(self, tid: str, note: str) -> None:
        if self._stop_notes.get(tid) != note:
            self._stop_notes[tid] = note
            log.warning("PROTECTIVE STOP  %s", note)
            self.bus.publish("stop.failed", trade_id=tid, reason=note)

    def _sweep_stops(self, open_ids: set, working: List[OrderResult]) -> None:
        """Cancel every resting order of the app's at the broker that has no open trade, or doubles one."""
        tracked = {o.order_id for book in (self._stops, self._targets) for o in book.values()}
        for o in working:
            prefix, book = (TAG, self._stops) if o.tag.startswith(TAG) else (TARGET_TAG, self._targets)
            if not o.tag.startswith(prefix) or o.order_id in tracked:
                continue
            tid = o.tag[len(prefix):]
            if tid not in open_ids or tid in book:
                why = "its trade is no longer open" if tid not in open_ids else "the trade already has one"
                log.warning("cancelling the resting order %s (%s): %s", o.order_id, o.symbol, why)
                self._cancel_quietly(o.order_id, why, o)

    # ------------------------------------------------------------------ #
    #  Before the app's own exits                                        #
    # ------------------------------------------------------------------ #
    def _claim_resting(self, trade_id: str, wait_s: float = 0.0) -> bool:
        """Take a trade's resting orders for an exit (or a rebuild) about to stand them down - False when another
        caller has them (still, after ``wait_s`` seconds). While claimed, the order sync neither moves, places, books
        nor loses them: a move the broker refused there would drop the stop from under the stand-down, which would
        then take it for cancelled. The sync holds them itself only for the moment it places, moves or books one.

        A claim is only ever taken under the executor's lock (Executor._lock: the order sync, an exit), and let go
        before it: the lock always comes first, so the two can't deadlock - and while a caller holds the lock, no
        other thread holds a claim."""
        deadline = time.monotonic() + wait_s
        while True:
            with self._claims_lock:
                if trade_id not in self._standing_down:
                    self._standing_down.add(trade_id)
                    return True
            if time.monotonic() >= deadline or self.STAND_DOWN_POLL_S <= 0:
                return False
            time.sleep(self.STAND_DOWN_POLL_S)

    def _release_resting(self, trade_id: str) -> None:
        with self._claims_lock:
            self._standing_down.discard(trade_id)

    def _claimed(self) -> set:
        with self._claims_lock:
            return set(self._standing_down)

    def _take_resting(self, book: Dict[str, _Stop], o: _Stop) -> bool:
        """Take a resting order that is done out of its book, before what it filled is booked: True for the one
        caller that takes it - the order sync's watch or an exit's stand-down - so a fill is booked once. False when
        it is no longer there (another caller has taken it, to book or drop it), and then nothing else - another
        order placed for the trade since - is touched."""
        with self._claims_lock:
            if book.get(o.trade_id) is not o:
                return False
            book.pop(o.trade_id, None)
            return True

    def _stand_down(self, trade_id: str, why: str = "stood down for the app's own exit") -> str:
        """Take a trade's resting orders out of the way of an exit the app is about to send.
        Returns "none" (nothing rested), "cancelled" (the way is clear), "filled" (one of them got
        there first and closed the position: send nothing) or "busy" (the broker hasn't confirmed:
        send nothing yet). A fill that left part of the position open is booked, and the way is
        cleared for the rest.

        A cancel asked for counts only once the broker confirms it: IBKR refusing it (the stop
        already filling) reads as working, and an order the app asked to cancel that reads cancelled
        without IBKR's word on it (``cancel_confirmed`` False) is waited for like one still working -
        on the next stand-down too, for up to ``CANCEL_UNCONFIRMED_S``. The orders it began with are
        read by their ids until each is done: one gone from the books meanwhile is no more cancelled
        for that. A done one is taken out of its book before what it filled is booked (_take_resting): one
        another caller took out first is theirs to book, and the exit waits for its next try. One the
        broker no longer knows at all is looked for in its executions (_filled_unseen):
        what it filled is booked, and while they can't be read the exit waits. And before the way is
        called clear, each order found cancelled is read once more, for a fill that landed just behind
        the cancel."""
        books = ((self._targets, self._book_target_fill), (self._stops, self._book_stop_fill))
        left: List[Tuple[Dict[str, _Stop], Any, _Stop]] = [     # the orders still to see done: book, booking, order
            (book, fill, o) for book, fill in books for o in [book.get(trade_id)] if o is not None]
        if not left:
            return "none"
        deadline = time.monotonic() + self.STAND_DOWN_S
        asked: set = set()
        cleared: List[Tuple[Dict[str, _Stop], Any, _Stop]] = []     # the orders found cancelled
        while True:
            just_asked, still = False, []
            for i, (book, fill, o) in enumerate(left):
                try:
                    res = self.broker.get_order(o.order_id)
                except Exception:  # noqa: BLE001
                    return self._still_resting(trade_id, still + left[i:])
                done = res.status in DONE_STATUSES or (res.status == "UNKNOWN" and not self._broker_resyncing())
                if done and _unconfirmed_cancel(res) and self._cancel_unconfirmed(o.order_id):
                    done = False                         # the broker never said the cancel went through: it may fill
                if done and res.status == "UNKNOWN":
                    seen = self._filled_unseen(book, fill, o)      # one the broker no longer knows may have filled
                    if seen is None:
                        return self._still_resting(trade_id, still + left[i:])   # not known: the exit waits
                    if seen:
                        self._cancels_sent.pop(o.order_id, None)
                        t = self.repo.get_trade(trade_id)
                        if not t or t.get("status") == "CLOSED":
                            self._drop_resting(trade_id)
                            return "filled"
                        continue                         # booked (popped from the books); the rest of it is gone
                if done or res.status == "FILLED":
                    self._cancels_sent.pop(o.order_id, None)
                    if not self._take_resting(book, o):
                        # another caller took it out of its book, to book what it filled or to drop it: theirs, never
                        # booked twice. The exit waits for its next try, by when the record says what was booked
                        t = self.repo.get_trade(trade_id)
                        if not t or t.get("status") == "CLOSED":
                            self._drop_resting(trade_id)
                            return "filled"
                        return self._still_resting(trade_id, still + left[i + 1:])
                if res.status == "FILLED" or (done and float(res.filled_qty or 0.0) > 0):
                    fill(o, res)
                    t = self.repo.get_trade(trade_id)
                    if not t or t.get("status") == "CLOSED":
                        self._drop_resting(trade_id)
                        return "filled"
                    continue
                if done:
                    cleared.append((book, fill, o))
                    continue
                if o.order_id not in asked:
                    self._cancel_quietly(o.order_id, why, o)
                    asked.add(o.order_id)
                    self._cancels_sent.setdefault(o.order_id, time.monotonic())
                    just_asked = True
                still.append((book, fill, o))
            left = still
            if not left:
                return self._last_look(trade_id, cleared)
            if not just_asked and time.monotonic() >= deadline:
                return self._still_resting(trade_id, left)
            if self.STAND_DOWN_POLL_S > 0:
                time.sleep(self.STAND_DOWN_POLL_S)

    def _cancel_unconfirmed(self, order_id: str) -> bool:
        """Whether an order that reads cancelled without the broker's word on it is still to be waited for: the app
        asked for its cancel, less than ``CANCEL_UNCONFIRMED_S`` ago. One cancelled with no ask of the app's (IBKR
        rejecting it, say) is done; so is one whose fill would have been heard by now."""
        asked_at = self._cancels_sent.get(order_id)
        return asked_at is not None and time.monotonic() - asked_at < self.CANCEL_UNCONFIRMED_S

    def _cancel_asked(self, trade_id: str) -> bool:
        """Whether an exit's stand-down has asked the broker to cancel an order resting for the trade, with its word on
        that still to come (``_cancel_unconfirmed``): the order sync then leaves them to the exit's next try - a move
        sent to one the broker took for cancelled would drop it from under the stand-down."""
        return any(o is not None and self._cancel_unconfirmed(o.order_id)
                   for o in (self._stops.get(trade_id), self._targets.get(trade_id)))

    def _still_resting(self, trade_id: str, left: List[Tuple[Dict[str, _Stop], Any, _Stop]]) -> str:
        """A stand-down that couldn't see its orders done: they stay followed - one dropped from the books meanwhile
        is followed again - and the exit waits."""
        for book, _, o in left:
            book.setdefault(trade_id, o)
        return "busy"

    def _last_look(self, trade_id: str, cleared: List[Tuple[Dict[str, _Stop], Any, _Stop]]) -> str:
        """One more read of the orders a stand-down found cancelled, before the way is called clear: a fill
        that landed just behind the cancel is booked - "filled" if it closed the position - and an order that
        reads as working again, or can't be read, is followed again and the exit waits ("busy"). One the broker no
        longer knows is looked for in its executions first, as in the stand-down."""
        booked: set = set()
        for book, fill, o in cleared:
            try:
                res = self.broker.get_order(o.order_id)
            except Exception:  # noqa: BLE001
                res = None
            seen: Optional[bool] = False
            if res is not None and res.status == "UNKNOWN":
                # (not while the broker is reloading its orders: it may know it again in a moment)
                seen = None if self._broker_resyncing() else self._filled_unseen(book, fill, o)
            if seen or (res is not None and (res.status == "FILLED" or float(res.filled_qty or 0.0) > 0)):
                if not seen:                             # (what its executions showed is booked already)
                    fill(o, res)
                booked.add(o.order_id)
                t = self.repo.get_trade(trade_id)
                if not t or t.get("status") == "CLOSED":
                    self._drop_resting(trade_id)
                    return "filled"
                continue
            if res is None or seen is None or (res.status not in DONE_STATUSES and res.status != "UNKNOWN"):
                for again, _, order in cleared:
                    if order.order_id not in booked:      # what was booked here is never booked twice
                        again.setdefault(trade_id, order)
                return "busy"
        return "cancelled"

    def _shrink_stop(self, trade_id: str, remaining: float) -> bool:
        """Before the app takes part of a position off itself: the stop covers only what will remain."""
        st = self._stops.get(trade_id)
        if st is None or remaining >= st.qty - 1e-9:
            return True
        size = self._stop_size(st, remaining)
        if size is None:
            return False                                 # not known what the broker holds: no exit beside it yet
        if size >= st.qty - 1e-9:
            return True                                  # the broker's group has already cut it that far
        return self._move_stop(st, st.price, size)

    # ------------------------------------------------------------------ #
    #  Booking what the broker filled                                    #
    # ------------------------------------------------------------------ #
    def _book_resting(self, book: Dict[str, _Stop], o: _Stop, *booking: Any, **paid: Any) -> None:
        """Book what a resting order that is done filled (_book_exit with ``booking``, and ``paid``: its fees, its order
        id and when it filled). A booking the database refuses puts the order back in its book, marked ``unbooked``,
        before BookingFailed goes on: the next pass reads it again and books its fill then, and until it has, the trade
        is left as it is (fill_unbooked)."""
        try:
            self._book_exit(*booking, **paid)
        except BookingFailed:
            o.unbooked = True
            book.setdefault(o.trade_id, o)
            raise

    def _record_to_book(self, book: Dict[str, _Stop], o: _Stop) -> Optional[Dict[str, Any]]:
        """The record a resting order that is done books its fill on. The order is out of its book by now
        (_take_resting), so a read the database refuses (busy, say) is handled as a booking it refuses (_book_resting):
        the order goes back, marked ``unbooked``, and BookingFailed goes on - or nothing would ever book its fill."""
        try:
            return self.repo.get_trade(o.trade_id)
        except Exception as e:  # noqa: BLE001
            o.unbooked = True
            book.setdefault(o.trade_id, o)
            raise self._booking_failed(f"exit:{o.trade_id}", o.symbol, "exit", e) from e

    def _book_stop_fill(self, st: _Stop, res: OrderResult) -> None:
        self._stops.pop(st.trade_id, None)
        t = self._record_to_book(self._stops, st)
        if not t or t.get("status") == "CLOSED":
            return
        price = float(res.avg_fill_price or (res.fills[-1].price if res.fills else 0.0) or st.price)
        filled = float(res.filled_qty or st.qty)
        reason = stop_exit_reason(t.get("initial_stop_price"), st.price)
        partial = filled < abs(float(t["quantity"])) - 1e-9
        log.warning("STOP AT BROKER FILLED  %s x%s @ %.4f (%s)", st.symbol, filled, price, reason)
        self._book_resting(self._stops, st, st.symbol, st.trade_id, price, filled, reason, partial,
                           {} if partial else None, st.price, commission=order_fees(res),
                           order_id=res.order_id or st.order_id, exit_time=filled_at(res.fills, filled))
        if not partial:
            target = self._targets.pop(st.trade_id, None)       # the broker cancels it with the stop; make sure
            if target is not None:
                self._cancel_quietly(target.order_id, "the stop filled", target)

    def _book_target_fill(self, tg: _Stop, res: OrderResult) -> None:
        """The broker filled the target: the scale-out when part of the position is left - the
        record gets the stop and target the rest now has, and the pair is placed afresh for it -
        or the whole exit."""
        self._targets.pop(tg.trade_id, None)
        t = self._record_to_book(self._targets, tg)
        if not t or t.get("status") == "CLOSED":
            return
        price = float(res.avg_fill_price or (res.fills[-1].price if res.fills else 0.0) or tg.price)
        filled = float(res.filled_qty or tg.qty)
        partial = filled < abs(float(t["quantity"])) - 1e-9
        log.warning("TARGET AT BROKER FILLED  %s x%s @ %.4f (%s)", tg.symbol, filled, price,
                    "part of the position" if partial else "the whole position")
        paid = {"commission": order_fees(res), "order_id": res.order_id or tg.order_id,
                "exit_time": filled_at(res.fills, filled)}
        if partial:
            plan = scale_out_plan(t, getattr(self, "exit_cfg", None))
            self._book_resting(self._targets, tg, tg.symbol, tg.trade_id, price, filled, "target-1", True,
                               plan[1] if plan else {}, tg.price, **paid)
            st = self._stops.get(tg.trade_id)
            if st is not None:
                # the broker's group has already shrunk the stop to what the position has left - some of it maybe
                # seen already, when a move read the stop while the target was still filling
                st.qty = min(st.qty, max(0.0, abs(float(t["quantity"])) - filled))
            self._target_retry.pop(tg.trade_id, None)    # the rest gets its own pair on the next pass
            return
        self._book_resting(self._targets, tg, tg.symbol, tg.trade_id, price, filled, "target", False, None, tg.price,
                           **paid)
        st = self._stops.pop(tg.trade_id, None)          # the broker cancels it with the target; make sure
        if st is not None:
            self._cancel_quietly(st.order_id, "the target filled", st)

    def _book_filled_while_off(self, t: Dict[str, Any], stop: Optional[OrderResult],
                               target: Optional[OrderResult], executions: Any = UNREAD) -> bool:
        """Whether the stop or target an earlier run left working at the broker has filled any shares (one that is
        done is no longer working: _book_unseen_fills). A resting order's
        fills are booked once it is done, so what one still working has filled came while the app was off: it is
        booked here, before the orders are judged against the record - the target first, from IBKR's executions
        of each order (or the order's own count, where the executions don't reach back that far), and never more
        than the records hold beyond what the account shows, so nothing is booked twice. The record then matches
        the account. When the executions or the account can't be read nothing is booked and False is returned:
        the orders are followed as before, and the share-count warning says what disagrees.

        One that has shares on the record already - booked on an earlier look, its cancel still to land, or
        while the broker's list of orders didn't show it yet - is never followed either (True): done, it would report
        those shares again. Only the rest of them is booked here."""
        tid, symbol = t["id"], t["symbol"]
        if executions is UNREAD:
            executions = self._executions(symbol)
        if executions is None:
            return False
        long = t["side"] == "LONG"
        exit_side = Side.SHORT if long else Side.LONG
        found = []
        for o, tag in ((target, target_tag(tid)), (stop, stop_tag(tid))):
            if o is None:
                continue
            mine = [f for f in executions if str(f.order_id) == str(o.order_id) and f.side is exit_side
                    and (getattr(f, "tag", "") or tag) == tag]
            shares = sum(float(f.quantity) for f in mine)
            qty = max(shares, float(o.filled_qty or 0.0))
            if qty <= 1e-9:
                continue
            if shares >= qty - 1e-9:
                price, fee = sum(float(f.price) * float(f.quantity) for f in mine) / shares, fees_of(mine)
            else:
                price = float(o.avg_fill_price or 0.0) or float(o.stop_price or o.limit_price or 0.0)
                fee = order_fees(o)
            found.append((o, tag, qty, price, fee, filled_at(mine, qty)))
        if not found:
            return False
        booked: Dict[str, float] = {}                    # order id -> its shares on the record already
        for b in self._record_of(t).get("fills") or []:
            if b.get("leg") == "EXIT":
                oid = str(b.get("broker_order_id") or "")
                booked[oid] = booked.get(oid, 0.0) + float(b.get("quantity") or 0.0)
        held = self._held_quantity(symbol)
        if held is None or self._broker_resyncing():
            # nothing to check a booking against: change nothing
            return any(booked.get(str(o.order_id), 0.0) > 1e-9 for o, *_ in found)
        recorded = sum(abs(float(x.get("quantity") or 0.0)) for x in self._open_here()
                       if x["symbol"] == symbol and x["side"] == t["side"])
        over = recorded - max(0.0, held if long else -held)       # shares on record that the account no longer holds
        for o, tag, qty, price, fee, when in found:
            fresh = self.repo.get_trade(tid)
            if not fresh or fresh.get("status") == "CLOSED":
                break
            on_record = abs(float(fresh.get("quantity") or 0.0))
            take = min(qty - booked.get(str(o.order_id), 0.0), over, on_record)
            if take <= 1e-9:
                continue
            partial = take < on_record - 1e-9
            if tag == stop_tag(tid):
                decision = float(o.stop_price or 0.0) or self._record_stop(fresh)
                reason, after = stop_exit_reason(fresh.get("initial_stop_price"), decision), {}
            else:
                plan = scale_out_plan(fresh, getattr(self, "exit_cfg", None)) if partial else None
                decision, reason, after = o.limit_price, ("target-1" if partial else "target"), (plan[1] if plan else {})
            log.warning("%s AT BROKER FILLED WHILE THE APP WAS OFF  %s x%s @ %.4f (%s)",
                        "STOP" if tag == stop_tag(tid) else "TARGET", symbol, take, price, reason)
            # the order's fees on the shares booked from it
            self._book_exit(symbol, tid, price, take, reason, partial, after if partial else None, decision,
                            commission=fee * take / qty, order_id=o.order_id, exit_time=when)
            over -= take
        return True
