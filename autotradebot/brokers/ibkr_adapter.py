"""Interactive Brokers - paper and live accounts, orders and market data, via ``ib_async``.

``ib_async`` talks to a running IB Gateway (or Trader Workstation):

    app          paper port   live port
    IB Gateway   4002         4001
    TWS          7497         7496

There's no token and no expiry: the Gateway login is the authentication, and
the Gateway restarts itself once a day (startup/ logs it in to paper again when
IBKR asks for that). The adapter reconnects with backoff whenever the socket drops.

All ``ib_async`` work runs on one asyncio loop in its own thread
(:class:`_IBSession`); the public methods block, so the rest of the app stays
synchronous.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import math
import re
import threading
import time
from collections import deque
from concurrent.futures import Future, TimeoutError as FutureTimeout
from typing import Any, Callable, Deque, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

import pandas as pd

from ..config import get_settings
from ..core.enums import OrderType, Side, TimeInForce
from ..core.models import Account, Fill, OrderRequest, OrderResult, Position, Quote
from ..secrets_store import mask
from ..util.net import port_is_open
from .base import (DONE_STATUSES, AuthError, BrokerAdapter, BrokerError, OrderInDoubt, OrderNotSent,
                   OrderOutcomeUnknown, OrderRejected, WrongAccount)

log = logging.getLogger(__name__)

_MARKET_DATA_TYPES = {"live": 1, "frozen": 2, "delayed": 3, "delayed-frozen": 4}
# error codes meaning "no real-time data for this login" (354 / 10168: not subscribed; 10197: a competing session)
_DELAYED_ERRS = {10167, 10168, 10197, 10089, 354}
COMPETING_SESSION = 10197
_COMPETING_WORDS = "different ip address"          # error 162: historical data refused for the same reason
_SCAN_CANCELLED = "scanner subscription cancelled"  # error 162 again: IBKR's echo of a market scan's cancel
# error 162 once more: IBKR has no candles for the stock and the time asked about
_NO_CANDLES_WORDS = ("returned no data", "no data of type", "no historical market data for")
#: what the dashboard says about delayed or refused data
COMPETING_REASON = ("IBKR sends no market data to this login while your live account is logged in somewhere else "
                    "(IBKR Mobile, Client Portal, TWS or the web trader) - with market data shared to the paper "
                    "account, only one session gets it. Log out there; the app switches back to real-time data by "
                    "itself within a few minutes.")
NOT_SUBSCRIBED_REASON = ("IBKR says this login has no real-time subscription for US stocks (error {code}). After "
                         "subscribing, or turning on sharing with the paper account, log IB Gateway out and back in; "
                         "the app checks again every few minutes.")
# IB Gateway reached IBKR's servers again (1101: subscriptions lost, 1102: kept)
_SERVERS_BACK = {1101, 1102}
# a data farm reporting OK - after a 2110 outage, that's the all-clear
_FARMS_OK = {2104, 2106, 2158}
# connection chatter, not failures
_INFO_ERRS = {2104, 2106, 2107, 2108, 2158, 2100, 2150, 202}
# part of a stock's real-time data isn't subscribed
_PARTIAL_DATA_ERRS = {10090, 10091}
# a stream refused for its stock (354 / 10089 / 10167 / 10168 not subscribed, 10090 / 10091 partly, 200 no such
# stock): the stock is quoted by snapshot instead, and only a burst of them counts against the login's data
_STREAM_REFUSALS = {354, 10089, 10167, 10168, 200} | _PARTIAL_DATA_ERRS
# the refusals that leave the request running - on part of the data, or on delayed data - and so holding a line
_REFUSED_BUT_OPEN = {10167} | _PARTIAL_DATA_ERRS
# every market-data line in use (101); a cancel of a request IBKR had already dropped (300)
_LINES_FULL, _UNKNOWN_TICKER = 101, 300
# what a new stream clears off a Ticker it shares with earlier requests, so none of their prices is taken for its own
_STREAM_RESET_FIELDS = ("bid", "ask", "last", "close", "bidSize", "askSize", "lastSize", "halted")
# IBKR refusing a cancel: 10148 (it can't be cancelled - the order's state follows) and 161 (not in a cancellable
# state). ib_async marks the order Cancelled for either, though it is still working, or has filled
_CANCEL_REFUSED = frozenset({10148, 161})
# IBKR's word that an order is cancelled
_CANCEL_CONFIRMED = 202
# warnings that answer a modify with no: the order works on as it was (ib_async only marks errors as the order's end)
_MODIFY_REFUSED_WARNINGS = frozenset({105, 110, 321, 329, 434})
# what ib_async takes for a warning on an order (with 2100-2199): the order works on, so it is none of the order's
# errors the audit keeps (_note_order_error) - unless it refuses a modify
_IB_WARNINGS = frozenset({105, 110, 165, 321, 329, 399, 404, 434, 492, 10167})
# an execution whose report came this long after it was made is timed by IBKR's clock, not by when it came (_made_at)
_LATE_REPORT = dt.timedelta(minutes=1)
# the states ib_async counts as an order's end - it sends no change for an order in one
_IB_DONE = frozenset({"Filled", "Cancelled", "ApiCancelled", "Inactive"})


class _QuietDataErrors(logging.Filter):
    """ib_async logs every "not subscribed" reply as an ERROR. _on_error handles
    those and explains them once, so keep them out of the console - and the
    echo of every market scan's cancel (market_scan), which is no error at all."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if msg.startswith("Error 162,") and _SCAN_CANCELLED in msg.lower():
            return False
        return not any(msg.startswith(f"Error {code},") for code in _DELAYED_ERRS | _PARTIAL_DATA_ERRS)


logging.getLogger("ib_async.wrapper").addFilter(_QuietDataErrors())


class _IBSession:
    """One asyncio loop on its own thread, owning the ``ib_async.IB`` client."""

    def __init__(self) -> None:
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self.ib = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="ibkr-loop", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=10):
            raise AuthError("IBKR event loop failed to start")

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            from ib_async import IB

            self.ib = IB()
        except Exception:  # noqa: BLE001
            log.exception("could not create ib_async.IB()")
        finally:
            self._ready.set()
        self._loop.run_forever()

    def run_coro(self, factory: Callable[[Any], Any], timeout: float = 30.0):
        """``factory(ib)`` returns an awaitable; block for its result. One that takes longer than
        ``timeout`` is cancelled on the loop - left running, it would hold its request open with no
        one waiting for the answer."""
        if self._loop is None:
            raise AuthError("IBKR loop not started")
        fut = asyncio.run_coroutine_threadsafe(factory(self.ib), self._loop)
        try:
            return fut.result(timeout=timeout)
        except FutureTimeout:
            fut.cancel()
            raise

    def call(self, fn: Callable[[Any], Any], timeout: float = 15.0, order_ref: Optional[str] = None):
        """``fn(ib)`` is a plain call run on the loop thread.

        One not answered within ``timeout`` is abandoned: if the loop hasn't started it yet, it never will. For a
        call that sends an order (``order_ref``: the order's tag, "" for none) that tells "not sent" from "not
        known": one called off before it started raises OrderNotSent, one that had started raises
        OrderOutcomeUnknown - the order may have reached IBKR, and is looked for there before another goes out.
        Any other call raises the timeout."""
        done: Future = Future()

        def _run() -> None:
            if not done.set_running_or_notify_cancel():
                return                  # its caller gave up waiting before the loop got to it: never run late
            try:
                done.set_result(fn(self.ib))
            except Exception as e:  # noqa: BLE001
                done.set_exception(e)

        self._loop.call_soon_threadsafe(_run)
        try:
            return done.result(timeout=timeout)
        except FutureTimeout:
            if done.cancel():           # not started: called off, so it never runs
                if order_ref is None:
                    raise
                raise OrderNotSent(f"IBKR's connection didn't get to the order within {timeout:g} s - it was not "
                                   "sent") from None
            if done.done():
                return done.result()    # it finished just as the wait ran out
            if order_ref is None:
                raise
            raise OrderOutcomeUnknown(f"IBKR didn't answer the order within {timeout:g} s - it may have reached "
                                      "IBKR all the same", order_ref=order_ref) from None

    def stop(self) -> None:
        try:
            if self.ib is not None and self.ib.isConnected():
                self.call(lambda ib: ib.disconnect(), timeout=5)
        except Exception:  # noqa: BLE001
            pass
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)


def _has_no_candles(code: int, text: str) -> bool:
    """Whether an error that ended a candle request is IBKR's word that it has none: no such stock, or no data for it.
    Any other - asked too fast, its data servers timed out, the login in use elsewhere, no permission for the stock's
    exchange - says nothing about what it has."""
    return code == 200 or (code == 162 and any(words in str(text).lower() for words in _NO_CANDLES_WORDS))


class Candles(dict):
    """history_many's answer, symbol -> candles. ``failed``: the symbols whose request timed out or was answered
    with an error - not the same as IBKR having nothing for them, which it says in one of its own (_has_no_candles)."""

    def __init__(self, *args, failed=(), **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.failed = set(failed)


class _Stream:
    """One stock's real-time stream: its contract, the Ticker ib_async keeps up to date, the request's id,
    when it was asked for, and whether a full quote (bid, ask and a trade) has arrived since - until then the
    Ticker may still hold nothing, or only yesterday's close, which must never pass for a price."""

    __slots__ = ("contract", "ticker", "req_id", "subscribed_at", "ready")

    def __init__(self, contract: Any, ticker: Any, req_id: int) -> None:
        self.contract, self.ticker, self.req_id = contract, ticker, req_id
        self.subscribed_at, self.ready = time.monotonic(), False


class IbkrBroker(BrokerAdapter):
    name = "ibkr"
    # The ExitManager owns exits and sends real close orders. No native bracket
    # is attached at IBKR - two exit managers on one position fight, and a
    # resting child can outlive the position. What rests at IBKR instead is a
    # stand-alone stop the executor keeps in step with the trade record and
    # stands down before any exit of its own (execution/protective_stops.py).
    supports_bracket_native = False
    supports_native_stop = True

    #: candle requests in flight at once. The Gateway takes about half a second over each whatever its
    #: length, so the rate is set by how many are open: 6 ran ~12 a second, 12 runs ~17 (measured over
    #: 700 requests, none refused); 32 timed out
    HISTORY_CONCURRENCY = 12
    DETAILS_CONCURRENCY = 16
    #: how often a Gateway that is away is looked for: a look at its port costs nothing and asks IBKR nothing
    PORT_LOOK_S = 5
    #: waits between connects that failed once it answers (it may still be loading the account), then every 2 min
    RECONNECT_DELAYS_S = (5, 10, 15, 30, 30, 60, 60, 120)
    #: how long IB Gateway may stay up without IBKR's servers before its socket is dropped and made again
    SERVER_OUTAGE_RECONNECT_S = 600.0
    #: seconds the account's open orders may take to arrive before the request is called off - the list is
    #: then unknown, never empty
    OPEN_ORDERS_TIMEOUT_S = 10.0
    #: real-time streams held at most, whatever the settings ask: the account has about 100 market-data lines,
    #: and the snapshots still asked for need some of them
    STREAM_LINES_MAX = 90
    #: lines given back when IBKR says every one is in use (error 101)
    STREAM_BACKOFF = 10
    #: new streams asked for (and contracts looked up) per call: ib_async sends at most 45 messages a second,
    #: and an order would queue behind a longer burst
    STREAM_ADDS_PER_CALL = 20
    #: how long a stock whose stream was refused, or that IBKR has no contract for, is quoted by snapshot instead
    UNSTREAMABLE_S = 1800.0
    #: this many streams refused within this many seconds is the login's data, not a stock or two: the whole app
    #: falls back to delayed data as it would for a refused snapshot
    STREAM_REFUSAL_BURST = 5
    STREAM_REFUSAL_WINDOW_S = 60.0

    def __init__(
        self,
        *,
        host: Optional[str] = None,
        port: Optional[int] = None,
        client_id: Optional[int] = None,
        account_id: Optional[str] = None,
        market_data: Optional[str] = None,
        readonly: Optional[bool] = None,
        mode: str = "live",
        session_factory: Optional[Callable[[], _IBSession]] = None,
        fx_fn: Optional[Callable[[str], Optional[float]]] = None,
    ) -> None:
        s = get_settings().secrets
        self.mode = mode                                  # which IBKR login: paper | live
        self.host = host or s.ibkr_host or "127.0.0.1"
        self.port = int(port or s.ibkr_port_for(mode))
        self.client_id = int(client_id if client_id is not None else s.ibkr_client_id)
        self.account_id = (account_id if account_id is not None else s.ibkr_account_id) or ""
        #: the account was named (IBKR_ACCOUNT_ID) rather than taken from the first login (_do_connect)
        self._account_named = bool(self.account_id)
        self.readonly = bool(s.ibkr_readonly if readonly is None else readonly)
        self._md_pref = (market_data or s.ibkr_market_data or "auto").lower()
        self._data_type = _MARKET_DATA_TYPES.get(self._md_pref, 1)
        self._data_is_delayed = self._data_type in (3, 4)
        self._fx_fn = fx_fn
        self._fx_warned = False

        self._session_factory = session_factory or _IBSession
        self._session: Optional[_IBSession] = None
        self._connected = False
        self._want_connected = False
        self._reconnecting = False
        #: when the connection last came up (time.monotonic) - positions and orders reload after each time
        self.connected_since = 0.0
        #: when it went down, and when IB Gateway lost IBKR's servers while staying up itself (and the code it gave)
        self.down_since: Optional[float] = None
        self._servers_lost_at: Optional[float] = None
        self._servers_lost_code = 0
        self._contracts: Dict[str, Any] = {}              # symbol -> qualified Contract
        self._last_error = ""
        #: the last refusal of real-time data (IBKR's code), how many there have been, and when live data was last
        #: tried again; and when IBKR last refused data because the live account was logged in elsewhere
        self._data_refused_code = 0
        self._data_refusals = 0
        self._live_checked_at = 0.0
        self._competing_at: Optional[float] = None
        self._lock = threading.RLock()
        #: the request for the open orders that is out now, which any other caller waits on (see _open_orders)
        self._orders_lock = threading.Lock()
        self._orders_asked: Optional[Future] = None
        #: the tagged orders the last list of the open ones showed in another account of the login, tag -> that account:
        #: list_orders leaves them out, and a record with no account learns from them which one holds its shares
        self.elsewhere: Dict[str, str] = {}
        #: the orders IBKR has said are cancelled (its 202), and the orders a modify was sent for, with the status
        #: each had then, where the modify sits in its log, when it was sent and the trigger and shares it held
        #: before - see _true_status. Order id -> ...
        self._cancels_confirmed: Dict[str, float] = {}
        self._modifying: Dict[str, Tuple[str, int, float, Tuple[Any, Any]]] = {}
        #: the orders the app asked IBKR to cancel -> when: IBKR's 202 for one of them is its word on that cancel, for
        #: any other a cancel it made itself. And what IBKR said went wrong with the app's orders, till the executor
        #: reads it for the order audit (order_errors) - noted on the loop thread, read on the executor's
        self._cancels_asked: Dict[str, float] = {}
        self._order_errors: Deque[Dict[str, Any]] = deque(maxlen=500)
        #: order id -> IBKR's permId, noted when an order is placed or read. An order that finishes while the
        #: connection is down comes back from IBKR's list of finished orders with no order id, only the permId
        self._perm_ids: Dict[str, int] = {}

        # real-time streams (set_streams). The loop thread changes them; any thread reads them. Everything below
        # is under _stream_lock, which is never held while waiting on the loop or calling on_tick
        self._stream_lock = threading.Lock()
        self._streams: Dict[str, _Stream] = {}           # symbol -> its stream
        self._by_ticker: Dict[Any, str] = {}             # Ticker -> symbol (a Ticker hashes by identity)
        self._stream_reqs: Dict[int, str] = {}           # request id -> symbol
        #: the ids of streams ended lately: IBKR's late answers to them are no news
        self._ended_reqs: Deque[int] = deque(maxlen=512)
        self._latest: Dict[str, Tuple[Quote, float]] = {}   # symbol -> its latest streamed quote, time.monotonic()
        #: the priority order last asked for, and how many streams may be held (lowered by error 101)
        self._stream_order: List[str] = []
        self._stream_cap = self.STREAM_LINES_MAX
        #: how many at the head of that order error 101 never takes: the positions and working entries
        self._stream_protect = 0
        #: request ids below this were sent before the last cut for error 101: their 101s are that same burst
        self._cut_below = -1
        self._unstreamable: Dict[str, float] = {}        # symbol -> when it may be tried again (time.monotonic)
        self._refusals: Deque[float] = deque()           # when streams were refused lately
        #: real-time data proven on this connection: the connect probe went through, or a recheck did
        self._live_verified = False
        self._tick_failed = False
        #: called on the IB loop with the symbols whose streamed quote changed; it must only note them
        self.on_tick: Optional[Callable[[FrozenSet[str]], None]] = None

    # ---- connection --------------------------------------------------- #
    @property
    def _ib(self):
        return self._session.ib if self._session else None

    def connect(self) -> None:
        try:
            import ib_async  # noqa: F401
        except ImportError as e:  # pragma: no cover
            raise AuthError("ib_async is not installed - `pip install ib_async` (Python 3.10+).") from e
        if not port_is_open(self.host, self.port):
            raise AuthError(
                f"nothing is listening on {self.host}:{self.port} - start IB "
                f"{'Gateway' if self.port in (4001, 4002) else 'TWS'} ({self.mode} port {self.port}) "
                "with the API enabled. Guide: python scripts/ibkr_setup.py --guide")
        self._want_connected = True
        if self._session is None:
            self._session = self._session_factory()
            self._session.start()
        try:
            self._do_connect(first=True)
        except Exception:
            self.close()                     # no event loop left running for a connection that never came up
            self._session = None
            raise

    def _do_connect(self, first: bool = False) -> None:
        # nothing streams until this connection's data has been proven real-time (_check_data_entitlement); a
        # new connection has all its lines, and a stock refused on the last one may be covered now
        self._live_verified = False
        with self._stream_lock:
            self._stream_cap, self._cut_below, self._stream_protect = self.STREAM_LINES_MAX, -1, 0
            self._unstreamable.clear()
            self._refusals.clear()
            self._ended_reqs.clear()                  # request ids start again with the connection

        async def _connect(ib):
            await ib.connectAsync(self.host, self.port, clientId=self.client_id, timeout=8,
                                  readonly=self.readonly)
        self._session.run_coro(_connect, timeout=15)
        accounts = self._check_accounts()
        if not self._account_loaded():
            # a restarting Gateway takes connections a little before it has loaded the account; trusting it
            # then would make the open positions look closed
            self._drop_socket()
            raise AuthError("IB Gateway answered but hasn't finished loading the account - trying again shortly")
        if first:
            try:
                self._ib.disconnectedEvent += self._on_disconnect
                self._ib.errorEvent += self._on_error
            except Exception:  # noqa: BLE001
                pass
            try:
                self._ib.pendingTickersEvent += self._on_tickers
            except Exception:  # noqa: BLE001
                pass
        if self._md_pref == "auto":
            # every connection tries real-time data again: a subscription may have been added, or a competing
            # live session logged out, since the last one
            self._data_type, self._data_is_delayed = 1, False
        try:
            self._session.call(lambda ib: ib.reqMarketDataType(self._data_type), timeout=5)
        except Exception:  # noqa: BLE001
            pass
        # connectAsync has already synced account values and positions; give the
        # first portfolio updates a moment to land
        try:
            self._session.run_coro(lambda ib: _sleep(1.0), timeout=5)
        except Exception:  # noqa: BLE001
            pass
        # the time first: no one may see the connection up with an earlier one's time - its re-sync not yet begun
        self.connected_since, self.down_since = time.monotonic(), None
        self._connected = True
        self._servers_lost_at, self._servers_lost_code = None, 0
        if not self.account_id:
            self.account_id = accounts[0]
        self._check_data_entitlement()
        log.info("IBKR connected  %s:%s  account=%s  data=%s", self.host, self.port,
                 mask(self.account_id) or "?", "delayed" if self._data_is_delayed else "live")

    def _check_data_entitlement(self) -> None:
        """One quick live quote at connect. Without a real-time subscription IBKR
        refuses at once, which switches to delayed data (see _on_error), so the
        dashboard's data label is right from the start."""
        if self._md_pref == "auto" and not self._data_is_delayed:
            self._live_checked_at = time.monotonic()
            try:
                probe = self._contract("SPY")             # IBKR only refuses a qualified contract
                self._session.run_coro(lambda ib: ib.reqTickersAsync(probe), timeout=4)
                self._session.run_coro(lambda ib: _sleep(0.3), timeout=2)    # let the refusal land
            except Exception:  # noqa: BLE001
                pass
        # streams wait for this: a refused probe has switched to delayed data by now. Only real-time data
        # streams - a chosen "frozen" or delayed type never does
        if self._data_type == 1 and not self._data_is_delayed:
            self._live_verified = True

    #: how often a login that fell back to delayed data asks for real-time data again
    LIVE_RECHECK_S = 300.0

    def recheck_live_data(self) -> bool:
        """Ask for real-time data again after a refusal; returns whether it's live now. Without this a
        subscription added, or a competing live session logged out, would only count after a restart."""
        self._live_checked_at = time.monotonic()
        if self._md_pref != "auto" or not self._data_is_delayed or not self.is_connected:
            return not self._data_is_delayed
        refused = self._data_refusals
        try:
            probe = self._contract("SPY")
            self._session.call(lambda ib: ib.reqMarketDataType(1), timeout=5)
            self._session.run_coro(lambda ib: ib.reqTickersAsync(probe), timeout=6)
            self._session.run_coro(lambda ib: _sleep(0.5), timeout=3)
        except Exception:  # noqa: BLE001
            refused = -1                                  # couldn't tell: stay on delayed data
        if refused == self._data_refusals:
            self._data_type, self._data_is_delayed, self._data_refused_code = 1, False, 0
            self._live_verified = True
            with self._stream_lock:
                self._unstreamable.clear()               # stocks refused before may be covered now
            log.warning("IBKR: real-time market data is available again")
            return True
        try:
            self._session.call(lambda ib: ib.reqMarketDataType(3), timeout=5)
        except Exception:  # noqa: BLE001
            pass
        return False

    @property
    def market_data_reason(self) -> str:
        """Why IBKR isn't sending real-time data (or any), in words - empty when it is."""
        if self._competing_at is not None and time.monotonic() - self._competing_at < self.LIVE_RECHECK_S * 2:
            return COMPETING_REASON
        if not self._data_is_delayed:
            return ""
        if self._data_refused_code == COMPETING_SESSION:
            return COMPETING_REASON
        if self._data_refused_code:
            return NOT_SUBSCRIBED_REASON.format(code=self._data_refused_code)
        return "Delayed data was chosen in the IBKR settings (IBKR_MARKET_DATA)." if self._md_pref != "auto" else ""

    @property
    def candles_refused(self) -> str:
        """Why IBKR is refusing candles right now, if it is: the login is active somewhere else, and
        until that session ends every price request fails - the app is blind. Empty otherwise."""
        recent = self._competing_at is not None and time.monotonic() - self._competing_at < self.LIVE_RECHECK_S
        return COMPETING_REASON if recent else ""

    @property
    def quotes_from_bars(self) -> bool:
        """Without real-time data a quote is a slow delayed snapshot, so prices
        are read off the latest candles instead."""
        return self._data_is_delayed

    @property
    def is_connected(self) -> bool:
        try:
            return bool(self._connected and self._ib is not None and self._ib.isConnected())
        except Exception:  # noqa: BLE001
            return False

    def close(self) -> None:
        self._want_connected = False
        if self._session is not None:
            self._session.stop()
        self._connected = False

    def _check_accounts(self) -> List[str]:
        """The accounts behind the port, once they are the kind this route is for; otherwise the socket is
        dropped and the connection refused. The port is all that tells paper from live, so a live login on the
        paper port would be traded as paper - past autopilot.allow_live, the equity floor and the day-trade cap.
        IBKR's paper account ids start with D (DU..., DF... for an advisor's), live ones never do. Runs on every
        connection, the nightly reconnect included: the Gateway may have been logged in to another account since.
        ib_async has the list before connectAsync returns - its handshake waits for it."""
        try:
            accounts = [str(a) for a in (self._session.call(lambda ib: ib.managedAccounts(), timeout=5) or [])]
        except Exception:  # noqa: BLE001
            accounts = []
        if not accounts:
            self._drop_socket()
            raise AuthError(f"IB Gateway on port {self.port} didn't say which account it is logged in to - "
                            "trying again shortly")
        live = [a for a in accounts if not a.upper().startswith("D")]
        paper = [a for a in accounts if a.upper().startswith("D")]
        problem = ""
        if self.mode == "paper" and live:
            problem = (f"port {self.port} is logged in to a LIVE account ({mask(live[0])}) - the paper route "
                       "refuses it. Log the paper Gateway in with your paper username (DU...), or point "
                       "IBKR_PAPER_PORT at the Gateway that is.")
        elif self.mode == "live" and paper:
            problem = (f"port {self.port} is logged in to a paper account ({mask(paper[0])}) - the live route "
                       "refuses it. Log the live Gateway in with your live username, or point IBKR_LIVE_PORT "
                       "at the Gateway that is.")
        elif self.account_id and self.account_id not in accounts and self._account_named:
            problem = (f"account {mask(self.account_id)} isn't on the login at port {self.port} (it has "
                       f"{', '.join(mask(a) for a in accounts)}) - set IBKR_ACCOUNT_ID to one of those, or log "
                       "IB Gateway in to that account.")
        elif self.account_id and self.account_id not in accounts:
            # taken from the first login, and the Gateway has been logged in to another account since: the open
            # positions, their stops and the orders are the first one's, so the app keeps to it rather than send
            # their exits to an account that doesn't hold them
            problem = (f"the login at port {self.port} changed account since the app connected (it was "
                       f"{mask(self.account_id)}, now {', '.join(mask(a) for a in accounts)}) - log IB Gateway back "
                       "in to the first, or restart the app to trade the new one.")
        if problem:
            self._drop_socket()
            raise WrongAccount(problem)
        return accounts

    def _account_loaded(self) -> bool:
        """The account's values have arrived - a Gateway that is still starting up connects before they do."""
        try:
            values = self._session.call(lambda ib: ib.accountValues(self.account_id or ""), timeout=5) or []
        except Exception:  # noqa: BLE001
            return False
        return any(getattr(v, "tag", "") == "NetLiquidation" for v in values)

    def _socket_up(self) -> bool:
        try:
            return bool(self._ib is not None and self._ib.isConnected())
        except Exception:  # noqa: BLE001
            return False

    def _drop_socket(self) -> None:
        try:
            self._session.call(lambda ib: ib.disconnect(), timeout=5)
        except Exception:  # noqa: BLE001
            pass

    def _on_disconnect(self) -> None:
        try:
            # the streams went with the socket: forget them without a word to IBKR. ib_async forgets its side
            # just before or just after this, depending on which end closed the socket - either is fine
            self._drop_streams(self._ib, cancel=False)
        except Exception:  # noqa: BLE001
            pass
        self._connected = False
        self.down_since = self.down_since or time.monotonic()
        if self._want_connected:
            log.warning("IBKR session dropped - reconnecting")
            self._start_reconnect()

    def _start_reconnect(self) -> None:
        with self._lock:
            if self._reconnecting:
                return
            self._reconnecting = True
        threading.Thread(target=self._reconnect_loop, name="ibkr-reconnect", daemon=True).start()

    def _reconnect_loop(self) -> None:
        """Until the session is usable again: while IB Gateway is up but has lost IBKR's servers, wait for
        it to reach them by itself (IBKR's nightly maintenance); otherwise - the Gateway restarting, or an
        outage that drags on - connect afresh once its port answers."""
        attempt = 0
        try:
            while self._want_connected and not self.is_connected:
                if self._socket_up():
                    lost = self._servers_lost_at
                    if lost is not None and time.monotonic() - lost < self.SERVER_OUTAGE_RECONNECT_S:
                        time.sleep(5)
                        continue
                    log.warning("IBKR: the Gateway session isn't usable - dropping it and connecting again")
                    self._servers_lost_at, self._servers_lost_code = None, 0
                    self._drop_socket()
                if not port_is_open(self.host, self.port, timeout=2):
                    time.sleep(self.PORT_LOOK_S)
                    continue
                try:
                    self._do_connect()
                    log.info("IBKR reconnected")
                    return
                except Exception as e:  # noqa: BLE001
                    if isinstance(e, WrongAccount) and self._last_error != f"reconnect: {e}":
                        log.warning("IBKR: %s", e)           # once, not at every retry
                    self._last_error = f"reconnect: {e}"
                time.sleep(self.RECONNECT_DELAYS_S[min(attempt, len(self.RECONNECT_DELAYS_S) - 1)])
                attempt += 1
        finally:
            self._reconnecting = False

    def refresh_if_needed(self) -> bool:
        """Nudge a reconnect when the socket has dropped (the daily Gateway restart)."""
        if not self.is_connected and self._want_connected:
            self._start_reconnect()
        elif self._data_is_delayed and time.monotonic() - self._live_checked_at >= self.LIVE_RECHECK_S:
            self.recheck_live_data()
        return self.is_connected

    def session_status(self) -> Dict[str, Any]:
        connected = self.is_connected
        servers_lost = self._servers_lost_at is not None and self._socket_up()
        return {
            "connected": connected,
            "reconnecting": self._reconnecting,
            "host": self.host, "port": self.port, "mode": self.mode,
            "account": self.account_id or None,
            "market_data": "delayed" if self._data_is_delayed else "live",
            "market_data_reason": self.market_data_reason,
            "readonly": self.readonly,
            "servers_lost": servers_lost,
            "down_for_s": round(time.monotonic() - self.down_since) if self.down_since and not connected else 0,
            "message": ("connected" if connected
                        else "IB Gateway is up but has lost IBKR's servers - waiting for them" if servers_lost
                        else "reconnecting - Gateway restarting?" if self._reconnecting
                        else f"IB Gateway not reachable on {self.host}:{self.port}"),
            "last_error": self._last_error,
        }

    def _on_error(self, reqId, errorCode, errorString, contract=None) -> None:  # noqa: ANN001
        try:
            self._note_order_error(reqId, errorCode, errorString)     # first: before the move's note below may go
        except Exception:  # noqa: BLE001 - the audit's note never stands in the way of the error's handling
            log.debug("could not note IBKR's error %s on %s", errorCode, reqId, exc_info=True)
        if errorCode == _CANCEL_CONFIRMED or errorCode in _CANCEL_REFUSED:
            self._cancel_answer(reqId, errorCode, errorString)
            if errorCode in _CANCEL_REFUSED:
                return
        else:
            self._modify_heard(reqId, errorCode)
        if errorCode in _SERVERS_BACK or (errorCode in _FARMS_OK and self._servers_lost_code == 2110):
            self._servers_back(errorCode)
            return
        if errorCode in _INFO_ERRS:
            return
        if errorCode == 162 and _SCAN_CANCELLED in str(errorString).lower():
            return                                   # a market scan's cancel confirmed - every scan sends one
        if self._stream_error(reqId, errorCode, errorString):
            return
        if errorCode in _DELAYED_ERRS:
            self._data_refusals += 1
            self._data_refused_code = errorCode
            if errorCode == COMPETING_SESSION:
                self._competing_at = time.monotonic()
            if not self._data_is_delayed:
                log.warning("IBKR: no real-time market data for this login (%s: %s) - using delayed data",
                            errorCode, errorString)
            self._data_is_delayed = True
            self._data_type = 3
            self._live_verified = False
            try:
                # this runs on the IB loop thread, so call directly: session.call()
                # would wait on this same thread and time out
                self._ib.reqMarketDataType(3)
            except Exception:  # noqa: BLE001
                pass
            self._drop_streams(self._ib, cancel=True)      # delayed prices never stream
            return
        if errorCode in (1100, 2110):
            if self._servers_lost_at is None:
                log.warning("IBKR: IB Gateway lost its connection to IBKR's servers (%s) - waiting for it", errorCode)
                self._servers_lost_at, self._servers_lost_code = time.monotonic(), errorCode
            self.down_since = self.down_since or time.monotonic()
            self._connected = False
            if self._want_connected:
                self._start_reconnect()          # watches for the servers, and starts afresh if they stay away
        elif errorCode == 1300:
            self._connected = False
        elif errorCode == 162 and _COMPETING_WORDS in str(errorString).lower():
            if self._competing_at is None or time.monotonic() - self._competing_at > self.LIVE_RECHECK_S:
                log.warning("IBKR: candles refused - the live account is logged in from another place")
            self._competing_at = time.monotonic()
        self._last_error = f"{errorCode}: {errorString}"
        if errorCode not in (162, 200):        # historical-data / unknown-contract noise
            log.debug("IBKR error %s: %s", errorCode, errorString)

    def _note_order_error(self, req_id: Any, code: int, text: str) -> None:
        """Keep what IBKR says went wrong with one of the app's orders, for the order audit (order_errors): a cancel
        it refused (10148 / 161, with the state it names), a cancel it made without the app asking (a 202 for an
        order no cancel was sent for: a DAY order at the close, its one-cancels-all group, a cancel by hand), a change
        it refused, and any other error on an order - a rejection, or an order it ended. Its warnings (the order
        works on) and the 202 that confirms the app's own cancel are none. An error that isn't on an order this
        session knows is a request's (market data, candles) and is left out. Runs on the loop thread, from _on_error:
        it only notes them - the executor writes them on its next order sync."""
        try:
            oid = int(req_id)
        except (TypeError, ValueError):
            return
        if oid <= 0:
            return
        note = self._modifying.get(str(oid))
        changing = note is not None and time.monotonic() - note[2] <= self.MODIFY_REFUSED_WITHIN_S
        if code == _CANCEL_CONFIRMED:
            if str(oid) in self._cancels_asked:
                return                                   # the app's own cancel, confirmed
            what = "cancelled by the broker, not by the app"
        elif code in _CANCEL_REFUSED:
            what = "cancel refused"
        elif code in _IB_WARNINGS or 2100 <= code < 2200:
            if not (changing and code in _MODIFY_REFUSED_WARNINGS):
                return                                   # a warning: the order works on as it was
            what = "change refused"
        else:
            what = "change refused" if changing else "error"
        trade = next((t for t in self._ib.trades() if str(getattr(t.order, "orderId", "")) == str(oid)), None)
        if trade is None:
            return
        message = " ".join(str(text or "").replace("<br>", " ").split())
        error = {"order_id": str(oid), "code": int(code), "message": message[:300], "what": what,
                 "tag": getattr(trade.order, "orderRef", "") or "",
                 "symbol": getattr(getattr(trade, "contract", None), "symbol", "") or "",
                 "at": dt.datetime.now(dt.timezone.utc)}
        if code in _CANCEL_REFUSED:
            error["state"] = _refused_state(message)
        self._order_errors.append(error)

    def order_errors(self) -> List[Dict[str, Any]]:
        """What IBKR has said went wrong with the app's orders since the last call (_note_order_error), oldest
        first - each told once."""
        out: List[Dict[str, Any]] = []
        while True:
            try:
                out.append(self._order_errors.popleft())
            except IndexError:
                return out

    def _cancel_answer(self, order_id: int, code: int, text: str) -> None:
        """IBKR's answer to a cancel: 202 confirms it; 10148 / 161 refuse it - the order is still working, or has
        filled with the fill on its way - unless the refusal says the order is cancelled already. ib_async logs
        no error on an order it has down as finished, so the 202 that follows a refusal is only heard here.
        Runs on the loop thread, from _on_error."""
        state = _refused_state(text) if code in _CANCEL_REFUSED else ""
        if code == _CANCEL_CONFIRMED or state.lower() in _CANCELLED_STATES:
            _remember(self._cancels_confirmed, str(order_id), time.monotonic())
            if state:
                log.info("IBKR: order %s was already cancelled (%s)", order_id, code)
            return
        log.warning("IBKR refused to cancel order %s (%s, state: %s) - it may still fill, so it reads as working "
                    "until IBKR says it filled or is cancelled", order_id, code, state or "not given")

    def _modify_heard(self, order_id: int, code: int = 0) -> None:
        """An error on an order a modify was sent for. Within MODIFY_REFUSED_WITHIN_S of the modify, one that refuses
        it - an error ib_async took for the order's end, or a warning that says no (_MODIFY_REFUSED_WARNINGS), as
        _modify_answer reads them - is IBKR's answer to it: the order works on as it was (_true_status), its trigger
        and shares put back to what IBKR still holds, so a move refused after modify_stop took IBKR's silence for a
        yes reads as not made. Any other warning (an order message IBKR sends with a change it took - 399, held until
        the open, say) leaves the change made. Later, an error is IBKR's word on the order itself (a stop rejected as
        it triggers, say), and the note goes: what ends the order then must read as its end, not as a refused move.
        (ib_async logs no error on an order it already has down as finished - after a refused move, say - so it is
        only heard here.) Runs on the loop thread, from _on_error."""
        note = self._modifying.get(str(order_id))
        if note is None:
            return
        if time.monotonic() - note[2] > self.MODIFY_REFUSED_WITHIN_S:
            self._modifying.pop(str(order_id), None)
            return
        try:
            trade = next((t for t in self._ib.trades() if str(getattr(t.order, "orderId", "")) == str(order_id)), None)
            if trade is not None and (getattr(trade.orderStatus, "status", "") == "Cancelled"
                                      or code in _MODIFY_REFUSED_WARNINGS):
                trade.order.auxPrice, trade.order.totalQuantity = note[3]
        except Exception:  # noqa: BLE001 - IBKR's own list puts the order right when it is next read
            log.debug("could not put order %s back as IBKR holds it", order_id, exc_info=True)

    def _servers_back(self, code: int) -> None:
        """IB Gateway reached IBKR's servers again. Runs on the loop thread, so it calls ib_async directly."""
        was_lost, self._servers_lost_at, self._servers_lost_code = self._servers_lost_at, None, 0
        if code == 1101:
            # IBKR dropped the market-data lines with its connection (with or without a 1100 first): forget the
            # streams, so the next set_streams asks for them afresh. After 1102 they carry on
            self._drop_streams(self._ib, cancel=True)
        if not self._socket_up() or (self._connected and was_lost is None):
            return
        if code == 1101:
            # the subscriptions were lost with the connection - ask for the account and positions again
            try:
                self._ib.reqMarketDataType(self._data_type)
                self._ib.client.reqAccountUpdates(True, self.account_id or "")
                self._ib.client.reqPositions()
            except Exception:  # noqa: BLE001
                pass
        self.connected_since, self.down_since = time.monotonic(), None
        self._connected = True
        log.warning("IBKR: IB Gateway reached IBKR's servers again (%s)", code)

    # ---- contracts ------------------------------------------------------ #
    def _contract(self, symbol: str):
        contract = self._contracts.get(symbol)
        if contract is not None:
            return contract
        from ib_async import Stock

        stock = Stock(symbol, "SMART", "USD")
        try:
            qualified = self._session.run_coro(lambda ib: ib.qualifyContractsAsync(stock), timeout=10)
            contract = qualified[0] if qualified else stock
        except Exception:  # noqa: BLE001
            contract = stock
        self._contracts[symbol] = contract
        return contract

    @staticmethod
    def _contract_for_history(symbol: str, con_id: Optional[int]):
        from ib_async import Contract, Stock

        return Contract(conId=con_id, exchange="SMART") if con_id else Stock(symbol, "SMART", "USD")

    # ---- account ---------------------------------------------------------- #
    def get_account(self) -> Account:
        """Balances converted to USD - US stocks are priced in dollars - whatever
        the account's own currency (an IBKR Canada account is in CAD). The
        account-currency figures are in ``raw["base"]``; with no exchange rate
        the USD figures are 0, so nothing is sized off a guess."""
        if not self.is_connected:
            raise AuthError("IBKR not connected")
        acct = self.account_id or ""
        # accountValues() is the stream ib_async subscribes to at connect. Not
        # accountSummary(): called on the loop thread it tries to run the loop.
        # A read the loop doesn't answer in time (it is busy with a big download, say) raises,
        # so the caller keeps its last snapshot: an answer of "no values, no positions" would
        # read as an empty account, and positions must never look gone because IBKR was slow.
        try:
            values = list(self._session.call(lambda ib: ib.accountValues(acct), timeout=8) or [])
        except Exception as e:  # noqa: BLE001
            raise BrokerError(f"IBKR didn't answer for the account values in time ({type(e).__name__})") from e
        base = next((v.currency for v in values
                     if v.tag == "NetLiquidation" and v.currency not in ("", "BASE")), "USD")
        summary: Dict[str, str] = {}
        base_per_usd = 0.0
        for v in values:
            if v.currency == base:
                summary[v.tag] = v.value
            elif v.tag == "ExchangeRate" and v.currency == "USD":
                base_per_usd = _num(v.value)             # 1 USD = this many units of base

        def first(*tags: str) -> float:
            return next((x for x in (_num(summary.get(t)) for t in tags) if x), 0.0)

        def reported(*tags: str) -> Optional[float]:
            """The first of these the account reports, a 0 included, or None when it reports none of them: a buying
            power of 0 is no room for a new position, not a figure to look for elsewhere."""
            for t in tags:
                try:
                    x = float(summary[t])
                except (KeyError, TypeError, ValueError):
                    continue
                if math.isfinite(x):
                    return x
            return None

        in_base = {"equity": first("NetLiquidation", "EquityWithLoanValue"),
                   "cash": first("TotalCashValue", "CashBalance", "AvailableFunds"),
                   "buying_power": reported("BuyingPower", "AvailableFunds", "ExcessLiquidity")}
        if base == "USD":
            usd_per_base: Optional[float] = 1.0
        elif base_per_usd > 0:
            usd_per_base = 1.0 / base_per_usd
        else:
            usd_per_base = (self._fx_fn or _default_fx)(base)
        k = float(usd_per_base or 0.0)
        if not k and not self._fx_warned:
            self._fx_warned = True
            log.warning("IBKR account is in %s and no USD exchange rate was found - "
                        "no trade can be sized until there is one", base)

        try:
            portfolio = self._session.call(lambda ib: ib.portfolio(acct), timeout=8) or []
        except Exception as e:  # noqa: BLE001
            raise BrokerError(f"IBKR didn't answer for the positions in time ({type(e).__name__})") from e
        positions = [Position(symbol=getattr(it.contract, "symbol", "?"), quantity=float(it.position),
                              avg_price=float(it.averageCost or 0.0), market_price=float(it.marketPrice or 0.0))
                     for it in portfolio if abs(float(getattr(it, "position", 0.0) or 0.0)) > 1e-9]
        return Account(
            account_id=str(acct or "ibkr"),
            equity=round(in_base["equity"] * k, 2),
            cash=round(in_base["cash"] * k, 2),
            buying_power=None if in_base["buying_power"] is None else round(in_base["buying_power"] * k, 2),
            positions=positions,
            base_currency=base,
            usd_per_base=k,
            raw={"base": in_base, "fx_missing": not k, "delayed_data": self._data_is_delayed},
        )

    # ---- market data ------------------------------------------------------ #
    def get_quote(self, symbol: str) -> Quote:
        if not self.is_connected:
            raise AuthError("IBKR not connected")
        contract = self._contract(symbol)

        async def _quote(ib):
            # a refused snapshot still hands back the stock's one Ticker, with what its stream or an earlier snapshot
            # left on it. ib_async stamps each packet's Tickers with a new time object: the very same one, nothing
            # came for this one. Not an equal or earlier one - a coarse or reset wall clock gives those to new ticks
            before = getattr(ib.ticker(contract), "time", None)
            tickers = await ib.reqTickersAsync(contract)
            if not tickers:
                raise RuntimeError(f"IBKR returned no ticker for {symbol}")
            when = getattr(tickers[0], "time", None)
            if when is None or when is before:
                return None
            # read here, on the loop thread: a stream of the same stock shares the Ticker and writes to it there
            return _quote_from_ticker(symbol, tickers[0], "snapshot")

        q = self._session.run_coro(_quote, timeout=12)
        if q is None:
            raise RuntimeError(f"IBKR has no price for {symbol} "
                               f"({'delayed' if self._data_is_delayed else 'real-time'} data)")
        return q

    # ---- real-time streams ------------------------------------------------ #
    @property
    def can_stream(self) -> bool:
        """Streams are held only on real-time data this connection has proven - never delayed or frozen data,
        and not before the connect probe is through."""
        return self.is_connected and self._data_type == 1 and not self._data_is_delayed and self._live_verified

    def set_streams(self, symbols: Sequence[str], limit: int, protect: int = 0) -> List[str]:
        """Hold real-time streams for the first ``limit`` of ``symbols`` (in priority order) that can stream -
        never more than STREAM_LINES_MAX, or than error 101 has left room for - and end the others; the first
        ``protect`` of them (the positions) are never given back for error 101. Returns the symbols streaming
        now; asking for the same again sends nothing. It waits on the loop, so never call it from the loop
        thread."""
        if not self.is_connected:
            return []                                 # the streams already went with the connection
        if not self.can_stream or limit <= 0:
            with self._stream_lock:
                held = bool(self._streams)
            if held:
                try:
                    self._session.call(lambda ib: self._drop_streams(ib, cancel=True), timeout=10)
                except Exception as e:  # noqa: BLE001
                    log.debug("IBKR streams not ended: %s", e)
            return []
        now = time.monotonic()
        with self._stream_lock:
            self._unstreamable = {s: t for s, t in self._unstreamable.items() if t > now}
            n = min(int(limit), self.STREAM_LINES_MAX, self._stream_cap)
            wanted = [s for s in dict.fromkeys(symbols) if s and s not in self._unstreamable][:n]
        held = set(list(dict.fromkeys(symbols))[:max(0, int(protect))])
        # a stream needs a qualified contract (ib_async keys its Tickers by the contract id): look up the
        # missing ones here, off the loop, most wanted first
        todo = [s for s in wanted if not _qualified(self._contracts.get(s))][:self.STREAM_ADDS_PER_CALL]
        if todo:
            from ib_async import Stock

            stocks = [Stock(s, "SMART", "USD") for s in todo]
            try:
                self._session.run_coro(lambda ib: ib.qualifyContractsAsync(*stocks), timeout=15)
                answered = True
            except Exception as e:  # noqa: BLE001
                log.debug("IBKR contracts for streaming not found: %s", e)
                answered = False
            with self._stream_lock:
                for s, stock in zip(todo, stocks):
                    # a contract is qualified in place; ib_async answers None for one IBKR doesn't know
                    if _qualified(stock):
                        self._contracts[s] = stock
                    elif answered:
                        self._unstreamable[s] = now + self.UNSTREAMABLE_S
        order = [s for s in wanted if _qualified(self._contracts.get(s))]
        # the positions head the order; how many is set on the loop with the order itself - set sooner (before the
        # contract lookups above), a 101 meanwhile would read fewer positions against the order held till then,
        # and a position that is still held but no longer first could lose its stream
        protected = sum(1 for s in order if s in held)
        try:
            return self._session.call(lambda ib: self._sync_streams(ib, order, protected), timeout=10)
        except Exception as e:  # noqa: BLE001
            log.debug("IBKR streams not updated: %s", e)
            with self._stream_lock:
                return [s for s in order if s in self._streams]

    def streamed_quote(self, symbol: str) -> Optional[Tuple[Quote, float]]:
        """The latest streamed quote for ``symbol`` and how many seconds ago it arrived - None when it isn't
        streaming, or the data isn't proven real-time right now."""
        if not self.can_stream:
            return None
        with self._stream_lock:
            got = self._latest.get(symbol)
        if got is None:
            return None
        return got[0], max(0.0, time.monotonic() - got[1])

    def _sync_streams(self, ib, order: List[str], protect: int = 0) -> List[str]:
        """Make the streams held match ``order``, whose first ``protect`` (the positions) error 101 never takes.
        Runs on the loop thread - the one that changes them, and the one _on_error runs on, so a refusal can't
        land between the check below and a request."""
        if not (self.can_stream and ib.isConnected()):
            self._drop_streams(ib, cancel=True)
            return []
        with self._stream_lock:
            self._stream_order = list(order)
            self._stream_protect = max(0, min(int(protect), len(order)))
            keep = set(order)
            gone = [s for s in self._streams if s not in keep]
            new = [s for s in order if s not in self._streams]
        for s in gone:
            self._end_stream(ib, s, cancel=True)
        added = 0
        for s in new:
            if added >= self.STREAM_ADDS_PER_CALL:
                break
            contract = self._contracts.get(s)
            try:
                tk = ib.ticker(contract)
                if tk is not None:
                    if tk in ib.wrapper.ticker2ReqId["snapshot"]:
                        continue              # a snapshot of it is out and would land on the cleared fields: next pass
                    if tk in ib.wrapper.ticker2ReqId["mktData"]:
                        ib.cancelMktData(contract)      # left over: a second request on it would hold a line for good
                    for field in _STREAM_RESET_FIELDS:
                        setattr(tk, field, math.nan)
                tk = ib.reqMktData(contract, "", False, False)
                req_id = ib.wrapper.ticker2ReqId["mktData"][tk]
            except ConnectionError:
                break
            except Exception as e:  # noqa: BLE001
                log.debug("IBKR stream for %s not started: %s", s, e)
                continue
            with self._stream_lock:
                self._streams[s] = _Stream(contract, tk, req_id)
                self._by_ticker[tk] = s
                self._stream_reqs[req_id] = s
            added += 1
        with self._stream_lock:
            return [s for s in order if s in self._streams]

    def _end_stream(self, ib, symbol: str, cancel: bool) -> None:
        """Forget ``symbol``'s stream, and with ``cancel`` tell IBKR to stop it. Without, only ib_async's own
        bookkeeping is closed - for a stream IBKR has already dropped or refused. Runs on the loop thread."""
        with self._stream_lock:
            st = self._streams.pop(symbol, None)
            self._latest.pop(symbol, None)
            if st is None:
                return
            self._by_ticker.pop(st.ticker, None)
            self._stream_reqs.pop(st.req_id, None)
            self._ended_reqs.append(st.req_id)
        try:
            if cancel and ib.isConnected() and st.ticker in ib.wrapper.ticker2ReqId["mktData"]:
                ib.cancelMktData(st.contract)
            else:
                ib.wrapper.endTicker(st.ticker, "mktData")
        except Exception as e:  # noqa: BLE001
            log.debug("IBKR stream for %s not ended cleanly: %s", symbol, e)
        # reqId2Ticker keeps the id: a late tick on an id ib_async doesn't know is logged as an error

    def _drop_streams(self, ib, cancel: bool) -> None:
        """End every stream (see _end_stream). Runs on the loop thread."""
        with self._stream_lock:
            symbols = list(self._streams)
            self._stream_order = []
        for s in symbols:
            self._end_stream(ib, s, cancel)

    def _on_tickers(self, tickers) -> None:
        """ib_async's word that Tickers changed, on the loop thread after each packet: keep each stream's quote.
        It only notes them - on_tick is told once the lock is let go."""
        moved = []
        try:
            with self._stream_lock:
                for tk in tickers:                    # a set ib_async replaces with every packet: never kept
                    symbol = self._by_ticker.get(tk)
                    st = self._streams.get(symbol) if symbol else None
                    if st is None or st.ticker is not tk or getattr(tk, "marketDataType", 1) != 1:
                        continue                      # not a stream, or not real-time data
                    if getattr(tk, "halted", None) in (1, 2):
                        self._latest.pop(symbol, None)       # a halted stock has no price to act on
                        continue
                    if not st.ready:
                        # the first full quote since the request - a close alone is yesterday's price
                        if not (_price(tk.bid) and _price(tk.ask) and _price(tk.last)):
                            continue
                        st.ready = True
                    q = _quote_from_ticker(symbol, tk, "stream")
                    if q is not None:
                        self._latest[symbol] = (q, time.monotonic())
                        moved.append(symbol)
        except Exception:  # noqa: BLE001 - raised to eventkit, it would log a traceback for every packet
            if not self._tick_failed:
                self._tick_failed = True
                log.exception("IBKR: a streamed price couldn't be read (later failures are not logged)")
        listener = self.on_tick
        if moved and listener is not None:
            try:
                listener(frozenset(moved))
            except Exception:  # noqa: BLE001
                log.debug("IBKR: the stream listener failed", exc_info=True)

    def _stream_error(self, req_id: int, code: int, text: str) -> bool:
        """IBKR's errors about the streams; True when handled here. Runs on the loop thread, from _on_error."""
        if code not in _STREAM_REFUSALS and code not in (_LINES_FULL, _UNKNOWN_TICKER):
            return False
        with self._stream_lock:
            symbol = self._stream_reqs.get(req_id)
            ended = req_id in self._ended_reqs
            streaming = bool(self._streams)
        if code == _UNKNOWN_TICKER:
            return symbol is not None or ended        # a cancel of a stream IBKR had already dropped
        if code == _LINES_FULL:
            if symbol is None and not ended and not streaming:
                return False                          # not about streams: as before
            self._lines_full(req_id, symbol)
            return True
        if ended:
            return True                               # a late answer about a stream already given up
        if symbol is None or not self._live_verified:
            return False
        now = time.monotonic()
        with self._stream_lock:
            while self._refusals and now - self._refusals[0] > self.STREAM_REFUSAL_WINDOW_S:
                self._refusals.popleft()
            if code != 200:                           # no such stock says nothing about the login's data
                self._refusals.append(now)
            if len(self._refusals) >= self.STREAM_REFUSAL_BURST:
                return False                          # the login's data, not a stock or two: as before
            self._unstreamable[symbol] = now + self.UNSTREAMABLE_S
        self._end_stream(self._ib, symbol, cancel=code in _REFUSED_BUT_OPEN)
        log.warning("IBKR: no real-time stream for %s (%s: %s) - it's quoted by snapshot for the next %d min",
                    symbol, code, text, self.UNSTREAMABLE_S // 60)
        return True

    def _lines_full(self, req_id: int, symbol: Optional[str]) -> None:
        """Error 101: every market-data line the account has is in use. Give STREAM_BACKOFF of the held streams
        back from the end of the priority order - the watch tier goes first, then the plays; the positions (the
        first ``protect`` set_streams was told of) never - and hold no more than that until the next connection.
        The rest of a burst of 101s - requests sent before the cut - cuts nothing more."""
        ib = self._ib
        if symbol is not None:
            self._end_stream(ib, symbol, cancel=False)    # refused: IBKR holds no line for it
        with self._stream_lock:
            if req_id < self._cut_below:
                return
            self._stream_cap = max(min(self._stream_protect, len(self._streams)),
                                   min(self._stream_cap, len(self._streams) - self.STREAM_BACKOFF))
            keep = set([s for s in self._stream_order if s in self._streams][:self._stream_cap])
            tail = [s for s in self._streams if s not in keep]
            cap = self._stream_cap
            try:
                self._cut_below = int(ib.client._reqIdSeq)     # the id the next request will get
            except Exception:  # noqa: BLE001
                self._cut_below = req_id + 1
        for s in tail:
            self._end_stream(ib, s, cancel=True)
        log.warning("IBKR: every market-data line is in use (error 101) - streaming at most %d stocks "
                    "until the next connection", cap)

    def history_many(self, requests: Mapping[str, Tuple[str, str]],
                     con_ids: Optional[Mapping[str, int]] = None,
                     timeout: float = 30.0, end: Optional[dt.datetime] = None,
                     rth: bool = True) -> Dict[str, pd.DataFrame]:
        """Candles for many symbols at once. ``requests`` maps a symbol to
        (bar size, duration), e.g. ("1 day", "1 Y") or ("5 mins", "5 D"), ending at
        ``end`` (default: now); ``rth`` False includes the pre-market and after-hours
        candles. Symbols IBKR has nothing for are left out of the result; the ones whose request
        timed out or failed are left out too and named in the result's ``failed`` - they may well
        have candles, so a caller that remembers what IBKR lacks mustn't count them. ib_async raises
        nothing for a request IBKR answers with an error: it comes back empty at once, as one with no
        candles does, and only errorEvent says why - before the request's answer is handed on."""
        if not self.is_connected:
            raise AuthError("IBKR not connected")
        if not requests:
            return Candles()
        con_ids = con_ids or {}
        failed: set = set()
        errors: set = set()                              # the ids of the requests answered with an error

        def heard(req_id: int, code: int, text: str, _contract: Any = None) -> None:
            # a warning doesn't end the request: its answer is still to come
            if not (code in _IB_WARNINGS or 2100 <= code < 2200 or _has_no_candles(code, text)):
                errors.add(req_id)

        async def one(ib, gate: asyncio.Semaphore, symbol: str, bar: str, duration: str):
            async with gate:
                asked_at = time.monotonic()
                try:
                    bars = await ib.reqHistoricalDataAsync(
                        self._contract_for_history(symbol, con_ids.get(symbol)), endDateTime=end or "",
                        durationStr=duration, barSizeSetting=bar, whatToShow="TRADES", useRTH=rth,
                        formatDate=2, keepUpToDate=False, timeout=timeout)
                except Exception:  # noqa: BLE001
                    failed.add(symbol)
                    return symbol, None
                if not bars and (time.monotonic() - asked_at >= timeout - 0.5
                                 or getattr(bars, "reqId", None) in errors):
                    failed.add(symbol)                   # ib_async answers a timeout with an empty list too
                return symbol, _bars_to_df(bars) if bars else None

        async def run(ib):
            gate = asyncio.Semaphore(self.HISTORY_CONCURRENCY)
            ib.errorEvent += heard
            try:
                return await asyncio.gather(*(one(ib, gate, s, bar, dur) for s, (bar, dur) in requests.items()))
            finally:
                ib.errorEvent -= heard

        budget = timeout * (len(requests) / self.HISTORY_CONCURRENCY + 1) + 30
        got = self._session.run_coro(run, timeout=budget)
        return Candles({s: f for s, f in got if f is not None and len(f)}, failed=failed)

    def get_fills(self, symbol: Optional[str] = None, timeout: float = 15.0) -> List[Fill]:
        """This session's executions on the account (IBKR keeps the current day's), oldest first.
        They book a record whose position was closed in TWS, or by an exit that filled while the
        app was down. [] only when IBKR answered with none: a read that fails (not connected, an
        error, no answer in time) raises BrokerError - "not known" is never "none", which would
        let a record whose position is gone be deleted rather than booked. The fee is the one on the
        copy ib_async made when it first heard of the execution: IBKR's report comes a moment later
        and goes on that one alone, so the answers to later requests carry none."""
        if not self.is_connected:
            raise BrokerError("IBKR is not connected - its executions can't be read")
        from ib_async import ExecutionFilter

        wanted = ExecutionFilter(symbol=symbol or "", acctCode=self.account_id or "")

        async def run(ib):
            answer = await ib.reqExecutionsAsync(wanted) or []
            return answer, {f.execution.execId: _commission(f.commissionReport) for f in ib.fills()}

        try:
            reported, fees = self._session.run_coro(run, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            log.debug("executions for %s unavailable: %s", symbol or "the account", e)
            raise BrokerError(f"IBKR's executions for {symbol or 'the account'} couldn't be read: {e}") from e
        out: List[Fill] = []
        for item in reported:
            execution, contract = getattr(item, "execution", None), getattr(item, "contract", None)
            if execution is None or contract is None or (symbol and contract.symbol != symbol):
                continue
            shares = float(getattr(execution, "shares", 0.0) or 0.0)
            if shares <= 0:
                continue
            when = getattr(execution, "time", None)
            if not isinstance(when, dt.datetime):
                when = dt.datetime.now(dt.timezone.utc)
            elif when.tzinfo is None:
                when = when.replace(tzinfo=dt.timezone.utc)
            out.append(Fill(order_id=str(getattr(execution, "orderId", "") or getattr(execution, "execId", "")),
                            symbol=contract.symbol,
                            side=Side.LONG if str(getattr(execution, "side", "")).upper().startswith("B") else Side.SHORT,
                            quantity=shares, price=float(execution.price), ts=when,
                            commission=(_commission(getattr(item, "commissionReport", None))
                                        or fees.get(getattr(execution, "execId", ""), 0.0)),
                            tag=str(getattr(execution, "orderRef", "") or "")))
        return sorted(out, key=lambda f: f.ts)

    def contract_details_many(self, symbols: Sequence[str], timeout: float = 20.0) -> Dict[str, Optional[dict]]:
        """Contract id, primary exchange, stock type and IBKR's industry / category
        for each symbol. A symbol IBKR has no stock for maps to None; one whose
        lookup failed is left out, so it's asked about again later."""
        if not self.is_connected:
            raise AuthError("IBKR not connected")
        from ib_async import Stock

        async def one(ib, gate: asyncio.Semaphore, symbol: str):
            async with gate:
                try:
                    found = await asyncio.wait_for(ib.reqContractDetailsAsync(Stock(symbol, "SMART", "USD")), timeout)
                except Exception:  # noqa: BLE001
                    return symbol, None, False
            if not found:
                return symbol, None, True
            d = found[0]
            return symbol, {"con_id": int(d.contract.conId), "exchange": d.contract.primaryExchange or "",
                            "stock_type": d.stockType or "", "industry": d.industry or "",
                            "category": d.category or ""}, True

        async def run(ib):
            gate = asyncio.Semaphore(self.DETAILS_CONCURRENCY)
            return await asyncio.gather(*(one(ib, gate, s) for s in symbols))

        budget = timeout * (len(symbols) / self.DETAILS_CONCURRENCY + 1) + 30
        return {s: d for s, d, answered in self._session.run_coro(run, timeout=budget) if answered}

    def market_scan(self, code: str, rows: int = 50, above_price: float = 3.0, below_price: float = 600.0,
                    timeout: float = 8.0) -> List[str]:
        """The US stocks topping one of IBKR's live market scans (``code``: TOP_PERC_GAIN, TOP_PERC_LOSE,
        HOT_BY_VOLUME...) between ``above_price`` and ``below_price``, in rank order - one answer, then the
        subscription is cancelled, answered or not: IBKR allows 10 open at once, and ib_async's
        reqScannerDataAsync would leave one open on a timeout. No market-data line is used. Empty when not
        connected or when the scan fails."""
        if not self.is_connected:
            return []
        from ib_async import ScannerSubscription

        wanted = ScannerSubscription(instrument="STK", locationCode="STK.US.MAJOR", scanCode=code,
                                     numberOfRows=rows, abovePrice=above_price, belowPrice=below_price)

        async def run(ib):
            data = ib.reqScannerSubscription(wanted)
            try:
                try:
                    await asyncio.wait_for(ib.wrapper.startReq(data.reqId, container=data), timeout)
                except Exception:  # noqa: BLE001 - a timeout or a refusal: whatever rows came are read below
                    pass
            finally:
                ib.cancelScannerSubscription(data)
            ranked = sorted(data, key=lambda row: row.rank)
            return [row.contractDetails.contract.symbol for row in ranked
                    if getattr(row.contractDetails.contract, "secType", "") == "STK"]

        try:
            return list(dict.fromkeys(self._session.run_coro(run, timeout=timeout + 2)))
        except Exception as e:  # noqa: BLE001
            log.debug("IBKR's %s scan failed: %s", code, e)
            return []

    # ---- orders ------------------------------------------------------------ #
    def _guard_orders(self) -> None:
        if self.readonly:
            raise OrderRejected("IBKR adapter is in read-only mode (IBKR_READONLY=1)")
        if not self.is_connected:
            raise AuthError("IBKR not connected")

    def place_order(self, req: OrderRequest) -> OrderResult:
        self._guard_orders()
        from ib_async import LimitOrder, MarketOrder, StopLimitOrder, StopOrder

        contract = self._contract(req.symbol)
        action = "BUY" if req.side is Side.LONG else "SELL"      # the side is the order's direction, exits too
        qty = abs(float(req.quantity))
        if req.order_type is OrderType.STOP:
            if not req.stop_price:
                raise OrderRejected("a stop order needs its trigger price")
            order = StopOrder(action, qty, float(req.stop_price))   # a market order once the price trades through it
        elif req.order_type is OrderType.STOP_LIMIT:
            # a breakout entry: it waits for the price to reach the trigger, then pays no more than the limit - sent
            # as a plain limit it would fill at once, before the breakout it waits for
            if not req.stop_price or not req.limit_price:
                raise OrderRejected("a stop-limit order needs its trigger and limit prices")
            order = StopLimitOrder(action, qty, float(req.limit_price), float(req.stop_price))
        elif req.order_type is OrderType.MARKET or req.order_type is OrderType.LIMIT:
            order = (MarketOrder(action, qty) if req.order_type is OrderType.MARKET or not req.limit_price
                     else LimitOrder(action, qty, float(req.limit_price)))
        else:
            # never sent as some other order than the one asked for
            raise OrderRejected(f"IBKR adapter can't send a {getattr(req.order_type, 'value', req.order_type)} order")
        order.tif = _tif(req.tif)
        order.outsideRth = req.session in ("EXTENDED", "SEAMLESS")
        order.orderRef = req.client_tag            # lets a restarted app recognise its own working orders
        if req.oca_group:
            order.ocaGroup, order.ocaType = req.oca_group, int(req.oca_type or 3)
        if self.account_id:
            order.account = self.account_id
        # an order IBKR doesn't answer in time may still have reached it: OrderOutcomeUnknown, never "not sent"
        trade = self._session.call(lambda ib: ib.placeOrder(contract, order), timeout=10,
                                   order_ref=req.client_tag or "")
        oid = str(getattr(trade.order, "orderId", "") or getattr(trade.order, "permId", ""))
        self._note_perm(oid, trade)                    # IBKR gives the permId a moment later: a read notes it then
        status = getattr(trade.orderStatus, "status", "") or "Submitted"
        return OrderResult(order_id=oid, status=_norm_status(status), symbol=req.symbol,
                           submitted_qty=req.quantity, raw={"tif": order.tif}, side=req.side, tag=req.client_tag)

    #: how long a stop's move waits for IBKR's answer. A refusal comes back as an error on the order, which
    #: ib_async takes for the order's end; one later than this, but within MODIFY_REFUSED_WITHIN_S of the move,
    #: still never makes the order read as cancelled, and puts its trigger and shares back as IBKR holds them - an
    #: error after that is IBKR's word on the order itself. A change IBKR takes on an order it holds until its
    #: trigger (PreSubmitted, as it holds most stops on stocks) leaves no word in the log, so the wait for one is
    #: only MODIFY_QUIET_S: every such move would otherwise hold the order sync for the whole wait
    MODIFY_ANSWER_S, MODIFY_QUIET_S, MODIFY_REFUSED_WITHIN_S = 1.0, 0.25, 10.0

    def modify_stop(self, order_id: str, stop_price: Optional[float] = None,
                    quantity: Optional[float] = None) -> OrderResult:
        """Change a resting stop's trigger and shares in place - IBKR takes the same order id again. With no
        ``quantity`` the size is left as IBKR holds it (a target in the stop's group that filled in part has cut
        it). A change IBKR refuses raises OrderRejected with its reason, and the order goes on reading as the
        working order it still is."""
        self._guard_orders()
        trade = self._find_trade(order_id)
        if trade is None:
            raise OrderRejected(f"IBKR: no live order {order_id} to modify")
        if getattr(trade.orderStatus, "status", "") in _IB_DONE:
            # ib_async sends no change for an order it has down as finished. One whose cancel or last change IBKR
            # refused is still working, as far as IBKR has said - nothing is changed until it says what became of it
            # (its list of open orders puts ib_async right), and the order is no refusal to be replaced for that
            if self._true_status(trade) not in DONE_STATUSES:
                raise OrderInDoubt(f"IBKR: order {order_id} can't be changed until IBKR says what became of it")
            raise OrderRejected(f"IBKR: order {order_id} is finished - nothing to change")
        order = trade.order
        before = (getattr(order, "auxPrice", None), getattr(order, "totalQuantity", None))
        if stop_price is not None:
            order.auxPrice = float(stop_price)
        if quantity is not None:
            order.totalQuantity = abs(float(quantity))
        else:
            # the whole order goes again, its size too: IBKR's order status can show the group's cut a moment
            # before the order's own update does, and the size sent is never more than IBKR shows it holds
            status = trade.orderStatus
            shown = _num(getattr(status, "filled", 0.0)) + _num(getattr(status, "remaining", 0.0))
            if 0 < shown < _num(order.totalQuantity) - 1e-9:
                order.totalQuantity = shown

        def _send(ib):
            # on the loop, so IBKR's answer can't land before the modify is noted: its place in the log is where
            # ib_async writes "Modify", and what follows it is IBKR's word on the change
            entries = getattr(trade, "log", None)
            at = len(entries) if entries is not None else None
            if at is not None:
                _remember(self._modifying, str(order_id),
                          (getattr(trade.orderStatus, "status", "") or "", at, time.monotonic(), before))
            try:
                return ib.placeOrder(trade.contract, order), at
            except Exception:
                self._modifying.pop(str(order_id), None)      # never sent: a later error isn't its answer
                raise

        quiet = getattr(trade.orderStatus, "status", "") == "PreSubmitted"     # IBKR takes a change to it silently
        wait = min(self.MODIFY_QUIET_S, self.MODIFY_ANSWER_S) if quiet else self.MODIFY_ANSWER_S
        try:
            changed, at = self._session.call(_send, timeout=10, order_ref=getattr(order, "orderRef", "") or "")
        except OrderOutcomeUnknown:
            raise                                       # it may have gone out: the order says what was sent
        except Exception:
            # never sent - called off before the loop got to it (OrderNotSent), or turned away on the way out: the
            # order goes back to what IBKR still holds, or it would read as moved (get_order) though it never was
            order.auxPrice, order.totalQuantity = before
            raise
        if at is not None:
            refused = self._modify_answer(changed, str(order_id), at, wait)
            if refused:
                order.auxPrice, order.totalQuantity = before        # what IBKR still holds
                raise OrderRejected(f"IBKR refused to change order {order_id}: {refused}")
        return self._result(changed)

    def _modify_answer(self, trade, order_id: str, at: int, wait: float) -> str:
        """Wait up to ``wait`` seconds for IBKR's word on the modify noted at ``at`` in the order's log: its reason
        when it refused the change, "" when it took it - or said nothing in time, when the modify stays noted, so a
        refusal that comes later, within MODIFY_REFUSED_WITHIN_S, still reads as one (_true_status, _modify_heard)."""
        async def _wait(ib):
            end = time.monotonic() + wait
            while True:
                for entry in list(getattr(trade, "log", None) or [])[at + 1:]:
                    code = int(getattr(entry, "errorCode", 0) or 0)
                    if code and (getattr(entry, "status", "") == "Cancelled" or code in _MODIFY_REFUSED_WARNINGS):
                        return "refused", _log_text(entry) or f"error {code}"
                    if not code:
                        return "taken", ""                # an order status or a fill: the change went through
                if time.monotonic() >= end:
                    return "silent", ""
                await _sleep(0.05)

        try:
            verdict, why = self._session.run_coro(_wait, timeout=wait + 5)
        except Exception:  # noqa: BLE001 - the answer is read off the order later all the same
            return ""
        if verdict == "taken":
            self._modifying.pop(order_id, None)
        return why

    def _find_trade(self, order_id: str):
        """The order by its id. One that finished while the connection was down comes back - ib_async rebuilds it
        from IBKR's list of finished orders - with no order id (0): it is found by the permId noted for it, or by
        its executions, which still carry the order id."""
        oid, perm, me = str(order_id), self._perm_ids.get(str(order_id)), self.client_id

        def _find(ib):
            trades = list(ib.trades())
            hit = next((t for t in trades if str(getattr(t.order, "orderId", "")) == oid), None)
            if hit is None and perm:
                hit = next((t for t in trades if int(getattr(t.order, "permId", 0) or 0) == perm), None)
            if hit is None:
                hit = next((t for t in trades if any(_executed_for(f, oid, me) for f in (t.fills or []))), None)
            return hit
        return self._session.call(_find, timeout=8)

    def cancel_order(self, order_id: str) -> None:
        self._guard_orders()
        trade = self._find_trade(order_id)
        if trade is None:
            raise OrderRejected(f"IBKR: no live order {order_id} to cancel")
        if not int(getattr(trade.order, "orderId", 0) or 0):
            # rebuilt from IBKR's list of finished orders: a cancel would go out for order 0
            raise OrderRejected(f"IBKR: order {order_id} is finished - nothing to cancel")
        # noted before it goes: IBKR's 202 can come back on the loop before this call returns
        asked = str(trade.order.orderId)
        _remember(self._cancels_asked, asked, time.monotonic())
        try:
            self._session.call(lambda ib: ib.cancelOrder(trade.order), timeout=8,
                               order_ref=getattr(trade.order, "orderRef", "") or "")
        except OrderNotSent:
            self._cancels_asked.pop(asked, None)        # it never went: a 202 later is IBKR's own cancel
            raise

    def get_order(self, order_id: str) -> OrderResult:
        if not self.is_connected:
            raise AuthError("IBKR not connected")
        t = self._find_trade(order_id)
        if t is None:
            return OrderResult(order_id=str(order_id), status="UNKNOWN", symbol="?", submitted_qty=0.0)
        return self._result(t, str(order_id))

    def list_orders(self, status: Optional[str] = None) -> List[OrderResult]:
        """The orders of the account connected here. IBKR lists those of every account of the login, each with its
        account: one in another account buys or sells the shares held there, so it is left out and nobody up from here
        can take it for an order of this one. An order that names no account, or that is listed before the account
        connected is known, is kept."""
        if not self.is_connected:
            # no list at all - an empty one would read as "nothing is working" beside a stop that rests
            raise AuthError("IBKR not connected")
        if status in (None, "OPEN", "WORKING"):
            trades = self._open_orders()
            self.elsewhere = {t.order.orderRef: t.order.account for t in trades
                              if self._in_other_account(t) and getattr(t.order, "orderRef", "")}
        else:
            trades = self._session.call(lambda ib: list(ib.trades()), timeout=8) or []
        results = [self._result(t) for t in trades if not self._in_other_account(t)]
        return [r for r in results if not status or status.upper() in (r.status, "OPEN", "WORKING")]

    def _in_other_account(self, t) -> bool:
        """The order's account and the one connected here are both known, and differ."""
        account = str(getattr(t.order, "account", "") or "")
        return bool(account and self.account_id and account != self.account_id)

    def _open_orders(self) -> list:
        """Every open order of the login - of its other accounts too, which list_orders leaves out - including ones
        an earlier run of the app left working.

        One request at a time: ib_async keeps a single slot for it, so a second request sent while the
        first is still being answered leaves the first waiting for an answer that never comes, and can
        cut the second one short. A caller arriving while a request is out waits for that same answer
        instead. A request that takes too long is called off and raises - an unanswered request must
        never read as "no orders"."""
        with self._orders_lock:
            asked, lead = self._orders_asked, self._orders_asked is None
            if lead:
                asked = self._orders_asked = Future()
        if lead:
            try:
                # a few seconds past the request's own limit: time for a busy loop to get to it
                started = time.monotonic()
                answer = self._session.run_coro(self._ask_open_orders, timeout=self.OPEN_ORDERS_TIMEOUT_S + 5)
                self._settle_modifies(answer or [], started)
                asked.set_result(answer)
            except BaseException as e:  # noqa: BLE001 - whatever ended it, every caller waiting hears the same
                asked.set_exception(e)
            finally:
                with self._orders_lock:
                    self._orders_asked = None
        try:
            return asked.result(timeout=self.OPEN_ORDERS_TIMEOUT_S + 10) or []
        except (FutureTimeout, asyncio.TimeoutError) as e:     # asyncio's timeout, or what it becomes crossing threads
            raise BrokerError(f"IBKR's open orders didn't arrive within {self.OPEN_ORDERS_TIMEOUT_S:.0f} s") from e

    def _settle_modifies(self, listed, asked_at: float) -> None:
        """IBKR's full list of the orders it works settles the moves noted before it was asked for (_modifying): an
        order it doesn't list isn't working, so an error that ended it is its end, not a refused move - the note
        goes and the order reads as the cancelled one it is. (One it lists, ib_async has put right from IBKR's own
        order status and prices.)"""
        live = {str(getattr(getattr(t, "order", None), "orderId", "")) for t in listed}
        for oid, note in list(self._modifying.items()):
            if oid not in live and note[2] <= asked_at:    # (the clock moves in steps of a few ms)
                self._modifying.pop(oid, None)

    async def _ask_open_orders(self, ib):
        # reqAllOpenOrdersAsync hands back a future, not a coroutine, so it is awaited in one. Timing out
        # cancels that future; an answer arriving after it finds no one waiting
        return await asyncio.wait_for(ib.reqAllOpenOrdersAsync(), self.OPEN_ORDERS_TIMEOUT_S)

    def news_headlines(self, con_ids: Mapping[str, int], days: int = 3, per_symbol: int = 10,
                       since: Optional[dt.datetime] = None,
                       until: Optional[dt.datetime] = None) -> Dict[str, List[Tuple[dt.datetime, str, str, str]]]:
        """Headlines per stock from every news feed this account can read - the last ``days``, or from
        ``since`` to ``until`` (UTC) - as (time in UTC, provider code, article id, raw headline). Empty when
        not connected."""
        if not self.is_connected or not con_ids:
            return {}
        # ib_async reads a naive time as the computer's local time, so the times carry their zone
        since = since or dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)

        async def run(ib):
            # reqNewsProvidersAsync hands back a future, not a coroutine, so it is awaited in one
            codes = "+".join(p.code for p in (await ib.reqNewsProvidersAsync()) or [])
            out: Dict[str, List[Tuple[dt.datetime, str, str, str]]] = {}
            for symbol, con_id in (con_ids.items() if codes else ()):
                try:
                    found = await asyncio.wait_for(ib.reqHistoricalNewsAsync(con_id, codes, since, until or "", per_symbol), 10)
                except Exception:  # noqa: BLE001
                    continue
                out[symbol] = [(h.time, h.providerCode, h.articleId, h.headline) for h in (found or [])]
            return out

        return self._session.run_coro(run, timeout=15 + 10 * len(con_ids)) or {}

    def _true_status(self, t) -> str:
        """An order's state in the app's words - IBKR's word, not ib_async's guess. ib_async takes any error on
        an order that isn't finished for its end and marks it Cancelled, but IBKR refusing a cancel (10148 / 161)
        leaves the order working - or filled, with the fill on its way - and a modify IBKR refuses leaves it
        working as it was. Such an order reads as working until IBKR's own word comes: its fill (ib_async's
        Filled status, with the shares), or its cancel (202)."""
        status = getattr(t.orderStatus, "status", "") or ""
        if status != "Cancelled":
            return _norm_status(status)
        oid = str(getattr(t.order, "orderId", ""))
        if oid in self._cancels_confirmed:
            return "CANCELED"
        at, entry = _status_entry(t)
        code = int(getattr(entry, "errorCode", 0) or 0) if entry is not None else 0
        if code in _CANCEL_REFUSED:
            # IBKR names the order's state: "... cannot be cancelled, state: PendingCancel." Filled means the
            # fill is on its way - until its shares arrive the order is no more filled than cancelled
            return "CANCELED" if _refused_state(entry.message).lower() in _CANCELLED_STATES else "WORKING"
        modify = self._modifying.get(oid)
        if code and code != _CANCEL_CONFIRMED and modify is not None and at > modify[1]:
            return _norm_status(modify[0])               # the change was refused: the order works on as it was
        return "CANCELED"

    def _cancel_confirmed(self, t) -> bool:
        """IBKR itself said the order is cancelled: its 202, or its own order status - not an error ib_async
        took for the order's end."""
        if str(getattr(t.order, "orderId", "")) in self._cancels_confirmed:
            return True
        _, entry = _status_entry(t)
        # no log at all: ib_async built the order from IBKR's own lists at a connect, its status IBKR's word
        return entry is None or int(getattr(entry, "errorCode", 0) or 0) in (0, _CANCEL_CONFIRMED)

    def _note_perm(self, order_id: str, t) -> None:
        """Note an order's permId under its order id, once IBKR has given it one."""
        perm = int(getattr(t.order, "permId", 0) or 0) or int(getattr(t.orderStatus, "permId", 0) or 0)
        if perm > 0 and order_id and order_id != "0" and self._perm_ids.get(order_id) != perm:
            _remember(self._perm_ids, order_id, perm)

    def _order_id(self, t) -> str:
        """The order id the app knows an order by. One ib_async rebuilt from IBKR's list of finished orders has
        none (0): its id is the one noted for its permId, or the one on its executions."""
        own = getattr(t.order, "orderId", 0) or 0
        if own:
            return str(own)
        perm = int(getattr(t.order, "permId", 0) or 0)
        noted = next((oid for oid, p in list(self._perm_ids.items()) if p == perm), None) if perm else None
        if noted:
            return noted
        executed = next((f.execution for f in (t.fills or []) if _executed_for(f, None, self.client_id)), None)
        return str(executed.orderId) if executed is not None else str(own)

    def _result(self, t, order_id: Optional[str] = None) -> OrderResult:
        o, os_ = t.order, t.orderStatus
        oid = order_id or self._order_id(t)
        self._note_perm(oid, t)
        kind = getattr(o, "orderType", "") or ""
        side = Side.LONG if o.action == "BUY" else Side.SHORT
        fills = [Fill(order_id=oid, symbol=t.contract.symbol, side=side,
                      quantity=float(f.execution.shares), price=float(f.execution.price), ts=_made_at(f),
                      commission=_commission(getattr(f, "commissionReport", None)))
                 for f in (t.fills or [])]
        filled, avg = float(os_.filled or 0.0), float(os_.avgFillPrice or 0.0)
        shares = sum(f.quantity for f in fills)
        if filled <= 0 < shares:
            # IBKR's status carries no count - an order rebuilt from its list of finished orders, or a fill that
            # landed ahead of the status: the executions say what filled, and at what price
            filled, avg = shares, sum(f.quantity * f.price for f in fills) / shares
        status = self._true_status(t)
        return OrderResult(order_id=oid, status=status, symbol=t.contract.symbol,
                           submitted_qty=float(o.totalQuantity or 0.0), filled_qty=filled,
                           avg_fill_price=avg, fills=fills, message=_order_message(t),
                           commission=sum(f.commission for f in fills),
                           side=side, tag=getattr(o, "orderRef", "") or "",
                           order_type=_ORDER_TYPES.get(kind, kind), limit_price=_price(getattr(o, "lmtPrice", None)),
                           stop_price=_price(getattr(o, "trailStopPrice" if kind == "TRAIL" else "auxPrice", None)),
                           tif=getattr(o, "tif", "") or "",
                           raw={"mine": getattr(o, "clientId", None) == self.client_id,
                                "parent_id": str(getattr(o, "parentId", 0) or "") or None,
                                # a cancelled order whose cancel IBKR never confirmed may still fill (_stand_down)
                                "cancel_confirmed": status == "CANCELED" and self._cancel_confirmed(t)})


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _num(v: Any) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if math.isfinite(x) else 0.0


def _made_at(fill: Any) -> dt.datetime:
    """When an execution was made, in UTC: the moment its report came in, by this computer's clock (ib_async's own time
    on the fill) - the clock its order was sent by, so the seconds it took to fill are right. IBKR's time on it, in
    whole seconds, when the report came _LATE_REPORT or more after it - one the Gateway passed on once its link to IBKR
    was back, say. Now, for one that says neither."""
    came, made = _utc(getattr(fill, "time", None)), _utc(getattr(getattr(fill, "execution", None), "time", None))
    if came is None or (made is not None and came - made >= _LATE_REPORT):
        came = made
    return came or dt.datetime.now(dt.timezone.utc)


def _utc(at: Any) -> Optional[dt.datetime]:
    """A time IBKR gave, aware of its zone (one that names none is UTC); None for anything else."""
    if not isinstance(at, dt.datetime):
        return None
    return at if at.tzinfo else at.replace(tzinfo=dt.timezone.utc)


def _commission(report: Any) -> float:
    """The fee on an execution's commission report. IBKR sends the report a moment after the execution - until it
    has, there is none (or ib_async's empty one) - and may put NaN or its huge "unset" number in it: all read 0."""
    x = _num(getattr(report, "commission", None))
    return x if abs(x) < 1e300 else 0.0


def _price(v: Any) -> float:
    """IBKR marks a missing price as NaN or -1."""
    x = _num(v)
    return x if x > 0 else 0.0


def _default_fx(currency: str) -> Optional[float]:
    from ..data.fx import usd_per

    return usd_per(currency)


def _tif(tif: TimeInForce) -> str:
    return {TimeInForce.DAY: "DAY", TimeInForce.GTC: "GTC",
            TimeInForce.IOC: "IOC", TimeInForce.FOK: "FOK"}.get(tif, "DAY")


_ORDER_TYPES = {"LMT": "LIMIT", "MKT": "MARKET", "STP": "STOP", "STP LMT": "STOP_LIMIT", "TRAIL": "TRAILING_STOP",
                "MOC": "MARKET_ON_CLOSE", "LOC": "LIMIT_ON_CLOSE", "MIT": "MARKET_IF_TOUCHED", "LIT": "LIMIT_IF_TOUCHED"}


def _price(value) -> Optional[float]:
    """An order's price, or None where IBKR leaves it unset (zero, or its huge "unset" number)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if 0 < v < 1e300 else None


def _quote_from_ticker(symbol: str, tk: Any, source: str) -> Optional[Quote]:
    """The quote a Ticker holds - the one reading a snapshot and a stream both go through, so the two give the
    same price. Call it on the loop thread, where ib_async writes the Ticker: read from another thread, the
    price could come from one packet and the spread from the next. A side IBKR gives no price for is filled in
    around the last one and marked so (Quote.made_up). None when there is no price to give."""
    last = _price(tk.last) or _price(tk.close) or _price(getattr(tk, "marketPrice", None))
    bid, ask = _price(tk.bid), _price(tk.ask)
    if not last and not (bid and ask):
        return None                   # no price at all, or one side of the book and no trade to make up the other
    made_up = tuple(name for name, side in (("bid", bid), ("ask", ask)) if not side)
    spread = max(0.01, (last or bid or ask) * 0.0005)
    bid = bid or round(last - spread, 2)
    ask = ask or round(last + spread, 2)
    when = getattr(tk, "time", None)
    if not isinstance(when, dt.datetime):
        when = dt.datetime.now(dt.timezone.utc)
    elif when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return Quote(symbol=symbol, bid=bid, ask=ask, last=last or (bid + ask) / 2, volume=_price(tk.volume),
                 ts=when, source=source, made_up=made_up)


def _qualified(contract: Any) -> bool:
    """IBKR knows the contract: it carries IBKR's contract id."""
    try:
        return int(getattr(contract, "conId", 0) or 0) > 0
    except (TypeError, ValueError):
        return False


def _norm_status(s: str) -> str:
    """IBKR's order states in the app's words. Cancelled, ApiCancelled and Inactive
    are final (an order IBKR rejects arrives as Cancelled); ValidationError is only
    a warning on an order that's still working."""
    s = (s or "").upper()
    return {
        "PENDINGSUBMIT": "SUBMITTED", "PRESUBMITTED": "SUBMITTED", "APIPENDING": "PENDING",
        "SUBMITTED": "WORKING", "FILLED": "FILLED", "CANCELLED": "CANCELED",
        "APICANCELLED": "CANCELED", "PENDINGCANCEL": "WORKING", "INACTIVE": "REJECTED",
        "VALIDATIONERROR": "WORKING", "APIUPDATE": "WORKING",
    }.get(s, s or "SUBMITTED")


def _order_message(trade) -> str:
    """IBKR's latest complaint about an order - why it was rejected, say."""
    for entry in reversed(getattr(trade, "log", None) or []):
        if getattr(entry, "errorCode", 0):
            return _log_text(entry)
    return ""


def _log_text(entry) -> str:
    """An order log entry's message in plain words, without ib_async's "Error 201, reqId 7: " in front."""
    text = re.sub(r"^(Error|Warning) -?\d+, reqId -?\d+: ", "", getattr(entry, "message", "") or "")
    return " ".join(text.replace("<br>", " ").split())


# the states a refused cancel can name that mean the order is cancelled after all
_CANCELLED_STATES = frozenset({"cancelled", "apicancelled"})


def _refused_state(message: str) -> str:
    """The state IBKR names when it refuses a cancel ("... cannot be cancelled, state: PendingCancel."), as it
    spells it; "" when it names none."""
    found = re.search(r"state:\s*([A-Za-z]+)", message or "")
    return found.group(1) if found else ""


def _status_entry(trade) -> Tuple[int, Any]:
    """The log entry behind an order's status, and where it sits in the log: the latest that isn't one of its
    fills (ib_async logs each fill under whatever status the order had then). (-1, None) when there's none."""
    entries = list(getattr(trade, "log", None) or [])
    for i in range(len(entries) - 1, -1, -1):
        entry = entries[i]
        if getattr(entry, "errorCode", 0) or not str(getattr(entry, "message", "") or "").startswith("Fill "):
            return i, entry
    return -1, None


def _executed_for(fill, order_id: Optional[str], client_id: int) -> bool:
    """Whether an ib_async fill is an execution of an order this API client placed - of order ``order_id``, when
    given. Order ids are each client's own: another client's order can carry the same number."""
    execution = getattr(fill, "execution", None)
    oid = int(getattr(execution, "orderId", 0) or 0)
    return (oid > 0 and (order_id is None or str(oid) == order_id)
            and getattr(execution, "clientId", client_id) == client_id)


def _remember(book: Dict[str, Any], key: str, value: Any, cap: int = 4096) -> None:
    """Note ``value`` for an order; past ``cap`` orders the older half is forgotten - order ids never come back."""
    book[key] = value
    if len(book) > cap:
        for old in list(book)[:cap // 2]:
            book.pop(old, None)


def _bars_to_df(bars) -> pd.DataFrame:
    """ib_async bars -> an OHLCV frame on a New York DatetimeIndex. Daily bars
    arrive as session dates and sit at midnight New York time; intraday bars
    arrive as UTC times. IBKR reports US stock volume in shares."""
    df = pd.DataFrame([{"date": b.date, "open": float(b.open), "high": float(b.high), "low": float(b.low),
                        "close": float(b.close), "volume": float(getattr(b, "volume", 0.0) or 0.0)}
                       for b in bars])
    if isinstance(bars[0].date, dt.datetime):
        df.index = pd.DatetimeIndex(pd.to_datetime(df["date"], utc=True)).tz_convert("America/New_York")
    else:
        df.index = pd.DatetimeIndex(pd.to_datetime(df["date"])).tz_localize("America/New_York")
    return df[["open", "high", "low", "close", "volume"]].dropna().sort_index()
