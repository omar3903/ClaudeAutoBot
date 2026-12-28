"""The conductor.

Holds the IB Gateway connection and the built-in simulator (connections.py),
the scanner, order execution and the automatic exits, and runs three
background loops:

    scan loop      the daily full scan before the open, the intraday cycles over
                   the hot list and sector buffers, fast hot-list cycles while
                   Autopilot is day-trading (see scanner/schedule.py), and the
                   candle-close check on the watch tier seconds after each
                   5-minute close
    sync loop      every few seconds: fills, automatic exits, quit progress - and in
                   regular hours the exits again within a second of a streamed
                   tick on a stock held
    snapshot loop  every 10-30 s: account, broker-vs-database check, broadcast
    stream loop    points IBKR's real-time streams at the positions, then the plays,
                   then the watch tier (the day's hot list and buffer names)
    price push     the streamed prices that moved, to the dashboard at most once a
                   second (prices.tick)
    candle loop    a moment after each minute: closes the live 1- and 5-minute
                   candles built from the streamed ticks (data/candles.py), and
                   queues the candle-close check or the early movers for the scan
                   loop
    live scan      every minute in regular hours: IBKR's % gainers, % losers and
                   hot-by-volume scans put the movers the morning's ranking missed
                   into the watch tier

Whatever the user changes on the dashboard applies straight away, is
remembered in data/runtime.json (runtime.py) and is broadcast to every tab.

Safety rules: no order without :meth:`approve_play` (or Autopilot, inside its
caps); no venue change while positions are open on the current one, and none
because a connection failed (its orders are refused until it's back); while
quitting with positions open, nothing but exits may change; and an OPEN trade
record is deleted only when a connected broker confirms the position is gone
(reconcile.py).
"""


import dataclasses
import datetime as dt
import itertools
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

from .. import secrets_store
from ..brokers import get_broker
from ..brokers.base import BrokerAdapter
from ..brokers.venues import IBKR_STEPS, PAPER_PLATFORMS, ROUTE_LABELS, normalize_platform, plan_venue, venue_id, venue_label
from ..config import DATA_DIR, RUNTIME_PATH, Secrets, Settings, get_settings
from ..core.enums import PlayStatus, Side, Timeframe
from ..core.eventbus import BUS
from ..core.models import Account, Play
from ..data.bars import DailyBarStore
from ..data.candles import Candle
from ..data.fundamentals import FundamentalsProvider
from ..data.listings import UsListings
from ..data.market_data import INTRADAY_BAR, MarketData, NoDataSource
from ..data.sec_edgar import SecEdgarFundamentals
from ..data.sectors import sector_allowed
from ..data.symbols import SymbolMaster
from ..execution.autopilot import AutoPilot
from ..execution.executor import Executor
from ..execution.exit_manager import ExitManager, scale_out_plan, swing_time_stop_at
from ..execution.order_builder import crossing_limit, plan_order
from ..execution.protective_stops import TAG as STOP_TAG, TARGET_TAG, not_booked, stop_exit_reason
from ..indicators import ta
from ..persistence.db import init_db
from ..persistence.repository import Repository, trade_id_of
from ..risk.pdt_guard import PdtGuard
from ..risk.position_sizing import PRACTICE_POSITION_LABEL, SizingResult, liquidity_cap, size_play
from ..research.features import play_features
from ..research.model import Scorer, risk_factor
from ..research.history import IntradayHistory
from ..research.runner import ReplayRunner
from ..research.journal import Journal
from ..research.results import FeeRate, build_results, session_open
from ..signals.earnings import EarningsCalendar
from ..pairs.desk import PairDesk
from ..signals.book import BoostSettings, SignalBook
from ..signals.service import SignalService
from ..signals.store import SignalStore
from .chart import (INTRADAY_MAX_SESSIONS, TRADE_CANDLES_TTL_S, candle_request, chart_payload,
                    since_session_before, trade_chart_payload, trade_sessions)
from .market_regime import MarketRegime
from ..scanner.noise import LABELS as NOISE_LABELS
from ..scanner import schedule
from ..scanner.evaluator import last_session, prev_close, prev_close_known
from ..scanner.filters import TradeFilters
from ..scanner.scanner import BENCHMARK, Scanner, ScanResult
from ..scanner.schedule import ScanSettings
from ..strategies.registry import REGISTRY, build_strategies, strategy_catalog
from ..util import clock
from ..util.logging_setup import setup_logging
from ..util.net import port_is_open
from . import capital, views
from .board import PlayBoard
from .day_state import DayStateOps
from .research_ops import ResearchOps
from .journal_ops import JournalOps
from .pairs_ops import PairsOps
from .capital_ops import CapitalOps
from .quit_ops import QuitOps
from .connections import Connections, Unreachable
from .reconcile import PositionCheck
from .runtime import (RuntimeFile, load_capital, load_capital_mode, load_day_trade_pct, load_filters,
                      load_position_pct, load_size_factor, load_strategy_overrides)

from .support import _ACTED_ON, ACCOUNT_UNREAD, duration
log = logging.getLogger(__name__)
#: a scan that can't run is tried again every minute: its line is written once a quarter of an hour (RepeatFilter)
SKIPPED = logging.getLogger("autotradebot.engine.scan_skipped")

#: how often the orders working at the broker are re-checked for the dashboard
ORDERS_POLL_S = 5.0
#: how old that list may be before a dashboard request asks the broker again
ORDERS_MAX_AGE_S = 8.0
#: why Live is refused while config.yaml's account.allow_live_mode is off - the dashboard shows it
LIVE_MODE_OFF = ("Live trading is switched off. To allow it, set  account.allow_live_mode: true  in "
                 "config/config.yaml and restart the app - it can't be turned on from the dashboard.")
#: the session a price was traded in, as a stock's price line says it
SESSION_WORDS = {clock.Session.PRE: "pre-market", clock.Session.REGULAR: "regular",
                 clock.Session.POST: "after-hours", clock.Session.CLOSED: "closed"}
#: why a click on a play another click or Autopilot is deciding on is refused (PlayBoard.claim)
DECIDING = "this play is being decided on this moment - try again in a few seconds"
#: how much more an entry may risk, and how many more shares it may be for, than the screen showed when it was
#: clicked, as a share of that (approve_play)
MAX_RISK_OVER_SHOWN = 0.10
#: why an entry is refused while the open trades can't be read (open_risk_usd)
OPEN_RISK_UNREAD = ("the open trades couldn't be read, so the risk already open is unknown - nothing is sized "
                    "until they can be")


def tick_exit_wait(now: float, last_exit: float, deadline: float, gap: float) -> Tuple[float, bool]:
    """Once a streamed tick wakes the sync loop: how long it waits, then whether an exits-only pass follows. That
    comes ``gap`` after the last exit pass at the soonest, and not at all when the full pass is due by then - the
    full pass reads every price afresh anyway, and keeps its turn (``deadline``)."""
    ready = max(now, last_exit + gap)
    if ready >= deadline:
        return max(0.0, deadline - now), False
    return ready - now, True


class _CandlesUnread(Exception):
    """The candles an estimate rests on couldn't be read just now - not the same as there being none."""


#: what a stock's price reached (_bars_since): (when, low, high) for each candle, oldest first - or why it isn't known
_Bars = Union[List[Tuple[dt.datetime, float, float]], _CandlesUnread]


class TradingEngine(ResearchOps, JournalOps, PairsOps, CapitalOps, QuitOps, DayStateOps):
    #: look for the Gateway the switches want this often (less often after a failed connect: it answers a little
    #: before it has loaded the account)
    CONNECT_RETRY_S = 5.0
    CONNECT_RETRY_AFTER_FAIL_S = 15.0
    #: the account's value is saved this often while it can be read
    ACCOUNT_SAVE_S = 300.0
    #: after a scan fails (usually: no Gateway yet), wait this long before the next scheduled one
    SCAN_RETRY_S = 60.0
    #: while quitting, re-send closes that haven't taken this often
    QUIT_RETRY_S = 30.0
    #: ...and wait this long, once every position is out, for the broker to say how the entries it called off ended.
    #: Longer than the minute an entry looked for after a restart takes: the executor leaves the broker's lists that
    #: long to reload after a connect (Executor.RESYNC_GRACE_S)
    QUIT_ENTRY_WAIT_S = 90.0
    #: an exit asked for on the page that the broker keeps waiting is asked for again this many times, this far apart
    EXIT_AGAIN_TRIES, EXIT_AGAIN_S = 4, 2.0
    WEIGHT_RANGE = (0.1, 3.0)
    BOARD_ROWS = 80

    def __init__(self, settings: Optional[Settings] = None, *, data_dir: Optional[Path] = None,
                 runtime_path: Optional[Path] = None,
                 broker_factory: Callable[..., BrokerAdapter] = get_broker,
                 port_check: Callable[[str, int], bool] = port_is_open,
                 listings: Optional[UsListings] = None, fundamentals: Optional[FundamentalsProvider] = None,
                 init_database: bool = True) -> None:
        self.settings = settings or get_settings()
        cfg = self.settings.config
        setup_logging(cfg.app.log_level)
        if init_database:
            init_db()
        self.repo = Repository()
        data_dir = data_dir or DATA_DIR
        self.runtime = RuntimeFile(runtime_path or RUNTIME_PATH)
        self._runtime_lock = threading.Lock()      # the scan, sync and web threads all save it
        saved = self.runtime.read()

        years = max(1, min(5, int(self.settings.config.replay.daily_years or 1)))
        self.md = MarketData(DailyBarStore(data_dir / "bars"),
                             deep=DailyBarStore(data_dir / "research" / "daily", keep_sessions=years * 253 + 10,
                                                full_history=f"{years} Y") if years > 1 else None)
        self.connections = Connections(
            self.settings, self.md, broker_factory=broker_factory, port_check=port_check,
            simulator_state=(data_dir / "paper_state.json") if self.settings.secrets.paper_persist else None)

        # the dashboard's remembered choices win over config.yaml and .env - except Live, which config.yaml must allow
        self.mode: str = saved["mode"] if saved.get("mode") in ("paper", "live") else "paper"
        if self.mode == "live" and not cfg.account.allow_live_mode:
            log.warning("starting in PAPER: Live was saved in %s, but account.allow_live_mode is off in "
                        "config/config.yaml", self.runtime.path.name)
            self.mode = "paper"
            saved = {**saved, "mode": "paper"}
            held = sorted(t["symbol"] for t in self._open_trades() if t.get("broker") == "ibkr-live")
            unfinished = saved.get("quit")
            if isinstance(unfinished, dict) and (unfinished.get("mode") == "live"
                                                 or unfinished.get("venue") == "ibkr-live"):
                # a quit of the live account, resumed from Paper, would close the paper positions and shut down
                del saved["quit"]
                log.warning("dropped the unfinished quit of your live account - it can't run from Paper")
            if held:
                log.warning("%d live position(s) stay open with only their stop orders at the broker - nothing here "
                            "manages them until Live is allowed again: %s", len(held), ", ".join(held))
            # saved at once, so turning the switch on later doesn't reopen Live by itself
            self.runtime.write(saved)
        self.paper_platform = normalize_platform(saved.get("paper_platform") or self.settings.secrets.paper_platform)
        self.filters = load_filters(saved.get("filters"), cfg.scanner.sectors)
        self.strategy_overrides = load_strategy_overrides(saved.get("strategies"))
        #: how much of the account the bot may use, per venue, in the account's currency
        self.capital = load_capital(saved.get("capital"))
        #: with no amount set, what the whole account means, per venue: margin (the default) or cash only
        self.capital_mode = load_capital_mode(saved.get("capital_mode"))
        #: the part of the trading capital day trades may hold; swing trades get the rest (engine/capital.py)
        self.day_trade_pct = load_day_trade_pct(saved.get("capital_split"), cfg.account.day_trade_pct)
        #: every position is the usual size times this, 0-5 (the slider over the plays; CapitalOps.set_size_factor)
        self.size_factor = load_size_factor(saved.get("sizing"))
        #: the most one position may hold, % of the account's value, when set on the dashboard (the slider beside the
        #: size factor) - it then stands in for config.yaml's risk.max_position_pct_of_equity; None leaves that be
        self.position_pct = load_position_pct(saved.get("sizing"))
        if self.position_pct is not None:
            cfg.risk.max_position_pct_of_equity = self.position_pct
        sc = cfg.scanner
        self.scan_settings = ScanSettings.load(saved.get("scan"), ScanSettings(
            premarket_time=sc.premarket_time, gapper_time=sc.gapper_time, cycle_minutes=sc.cycle_minutes,
            hot_list_size=sc.hot_list_size, sector_queue_size=sc.sector_queue_size,
            wide_minutes=sc.wide_minutes, wide_stocks=sc.wide_stocks,
            movers=sc.movers, yesterday_movers=sc.yesterday_movers))

        self.scanner = Scanner(
            self.settings, self.md, SymbolMaster(data_dir / "symbols.json"),
            listings or UsListings(data_dir / "cache" / "listings"),
            fundamentals or SecEdgarFundamentals(data_dir / "cache" / "sec"),
            data_dir / "watchlists", build_strategies(self.settings, self.strategy_overrides))
        self.scanner.filters = self.filters

        # insider trades and company news (see signals/): they nudge play scores and create insider-buying plays
        self.signal_book = SignalBook(BoostSettings.from_config(cfg.signals))
        self.scanner.signals = self.signal_book if cfg.signals.enabled else None
        self.signals = SignalService(cfg.signals, SignalStore(), self.signal_book, data_dir / "signals" / "state.json",
                                     watched=self._signal_watchlist,
                                     news_source=lambda: self.md.source if self.md.attached else None,
                                     con_ids=self.scanner.con_ids, plays=self._stocks_to_ask_about)

        #: set while quitting with positions still open - everything but exits is locked
        self.quit_state: Optional[Dict[str, Any]] = saved["quit"] if isinstance(saved.get("quit"), dict) else None
        #: called once quitting has finished (the server wires it to its own shutdown)
        self.on_shutdown: Optional[Callable[[], None]] = None

        self.board = PlayBoard()
        self._init_day_state(data_dir / "day_state.bin")     # the board and the scans' state outlive a restart
        self.position_check = PositionCheck()
        self.replay = ReplayRunner(data_dir / "research" / "replay.json",
                                   IntradayHistory(data_dir / "research" / "intraday"),
                                   workers=self.settings.config.replay.workers or None,
                                   sink=self._keep_sim_trades)
        self.model = Scorer(data_dir / "research" / "models")      # the meta-label model, in shadow until it earns it
        self._training = threading.Lock()
        #: calm or turbulent, from SPY's daily returns (Hamilton's Markov switching model)
        self.regime = MarketRegime(data_dir / "research" / "benchmark_spy.pkl")
        #: when companies reported earnings (SEC 8-K item 2.02), for the replay
        self.earnings = EarningsCalendar(data_dir / "signals" / "earnings", lambda url: self.signals.sec.json(url),
                                         self.signals.company_ciks, times=self.signals.accepted)
        #: the daily review (research/journal.py)
        self.journal = Journal(data_dir / "journal", self.repo)
        self._journal_checked: Optional[dt.date] = None
        self._movers_retry_at = 0.0
        self._review_lock = threading.Lock()       # the journal loop and the Rebuild button build one at a time
        self._earnings_warned: set = set()
        self._live_stats: Dict[str, Dict[str, Any]] = {}
        self._live_stats_at = float("-inf")
        self._risk_pct: Dict[str, Optional[float]] = {}
        self._risk_pct_for: Optional[tuple] = None
        self._practice: set = set()                        # the strategies sized at practice size
        self._started_at = time.monotonic()
        #: pairs trading (pairs/): the watch list, and both legs of every pair trade
        self.pairs = PairDesk(self.repo, cfg.pairs, data_dir / "pairs" / "watch.json")
        self._pairs_live_until = float("-inf")
        self._pair_etfs_on: Optional[dt.date] = None
        self._pairs_dry_noted: set = set()
        self._pairs_next_refresh = float("-inf")
        self._pairs_published = ""
        self.executor: Optional[Executor] = None
        self.exit_manager: Optional[ExitManager] = None
        self.pdt: Optional[PdtGuard] = None
        self._broker: Optional[BrokerAdapter] = None        # where orders go
        self._venue = "paper"                                # venue id stamped on new trades
        self._broker_since = 0.0
        self._live_blockers: List[str] = []
        self._connect_retry_at = 0.0
        #: IB Gateway as last seen by the snapshot loop (see _watch_gateway)
        self._gateway_up: Optional[bool] = None
        self._gateway_seen_up = False
        self._gateway_down_at: Optional[float] = None
        self._gateway_alerted = False
        #: when (New York time) the Gateway was last seen go down, and the day it was last said to be down still at
        #: scanner.gateway_alert_time (_say_gateway_late)
        self._gateway_down_since: Optional[dt.datetime] = None
        self._gateway_late_on: Optional[dt.date] = None
        self._account: Optional[Account] = None
        self._account_broker: Optional[BrokerAdapter] = None    # the broker it was read from (account_is_current)
        self._account_saved: Tuple[str, float] = ("", 0.0)       # the venue and when its value was last saved
        #: what open_losses_usd couldn't measure as it should on its last reading, in words ("" = nothing)
        self.open_losses_note: str = ""
        self._account_at = 0.0
        self._account_warned_at = float("-inf")     # the last time a failing account read was logged
        # set to have the snapshot loop read the account now rather than at its next turn - after an order
        # sent from the dashboard, whose reply doesn't wait for that read
        self._snapshot_wake = threading.Event()
        # set to have the stream loop point the streams at what changed now - a new position, a new board
        self._stream_wake = threading.Event()
        # the stocks of the plays Autopilot would take, as of the last board push: they stream ahead of the rest
        self._ap_candidates: Tuple[str, ...] = ()
        #: plays whose order never went out and whose row in the play log still says it was on its way: the database
        #: refused to put it back (_back_on_offer)
        self._not_sent: Set[str] = set()
        # a streamed tick on a stock the exits manage: the stocks, and the sync loop's wake (_on_stream_ticks)
        self._exit_wake = threading.Event()
        self._ticked: set = set()
        self._ticked_lock = threading.Lock()
        self._tick_exits_on = False                 # regular hours - each full pass of the sync loop sets it
        self.md.streams.add_listener(self._on_stream_ticks)
        # a streamed tick has the price push send the dashboard what moved (_price_push_loop)
        self._price_wake = threading.Event()
        self.md.streams.add_listener(lambda symbols: self._price_wake.set())
        self._reconciled_at = float("-inf")         # the loop's last position check (see _reconcile_if_due)
        self._away_logged: FrozenSet[str] = frozenset()   # the records of another account logged (_log_other_account)
        self._candles_unread: Dict[str, float] = {}       # trade -> since when its estimate waits (_resting_exit)
        self._armed = False
        self._arm_waits = False                 # the live floor is still to be judged: the account wasn't read yet

        # hands-off entry (exits are always automatic)
        self.autopilot = AutoPilot(self, cfg.autopilot, bus=BUS, persist=self._save_runtime)
        self.autopilot.load_runtime(saved.get("autopilot", {}))
        if self.runtime.lost:
            self.autopilot.enabled = False          # its limits and its list of setups are gone: the user's to check

        self._scan_lock = threading.Lock()
        self._scan_request: Optional[str] = None
        self._scan_wake = threading.Event()
        self._scan_running: Optional[Dict[str, Any]] = None
        self._last_scans: Dict[str, Dict[str, Any]] = {}
        self._gappers_session: Optional[dt.date] = None      # the session the gap check last ran for
        self._replay_session: Optional[dt.date] = None       # the session the daily replay was started for
        self._replay_resumed = False                         # an interrupted replay was looked for (_resume_replay)
        self._last_cycle_at = float("-inf")
        self._last_fast_at = float("-inf")
        self._last_plays_at = float("-inf")
        # the day's first wide scan comes a spacing after the start; after a restart, a spacing after the
        # last one (day_state.py)
        self._last_wide_at = time.monotonic()
        self._noted: Dict[tuple, float] = {}          # Autopilot notes already shown, and when
        self._scan_retry_at = 0.0
        # the candle-close and early-mover checks the candle loop queues for the scan loop (_on_minute). The lock
        # guards the queue only - it is never held across a request, the scanner, the board or Autopilot
        self._close_lock = threading.Lock()
        self._close_due: Optional[Tuple[dt.datetime, float]] = None   # the 5-minute close, and the monotonic time due
        self._close_only: Optional[List[str]] = None       # ...the stocks its second ask is for (None = the whole tier)
        self._movers_due: Dict[str, dt.datetime] = {}      # early movers to check: the minute each was found in
        self._mover_why: Dict[str, str] = {}               # ...and why, for the check's log line
        self._mover_at: Dict[str, float] = {}              # when each stock was last queued as a mover (epoch)
        # scan thread only: when each stock was last asked for its bars by a check, and the last check's context
        self._close_asked: Dict[str, float] = {}
        self._close_ran: Optional[Dict[str, Any]] = None
        # IBKR's live scans (_live_scan_once): the names a close check found too thin on today's volume, left out
        # for the rest of the session, and the session that is
        self._live_thin: set = set()
        self._live_session: Optional[dt.date] = None

        # the orders working at the broker, for the dashboard (see active_orders)
        self._orders: List[Dict[str, Any]] = []
        self._orders_ok = False
        self._orders_at = float("-inf")
        self._orders_checked: Optional[str] = None
        self._orders_lock = threading.Lock()
        # a trade's own 5-minute candles for its record's chart, kept a minute (see trade_chart)
        self._trade_bars: Dict[str, Tuple[float, Any]] = {}

        self._quit_lock = threading.Lock()
        self._fix_lock = threading.Lock()          # a share-count fix books at most once, however many tabs click
        self._quit_retry_at = 0.0
        self._quit_entries_until = 0.0
        self._quit_rounds = 0
        self._quit_looked = False       # the quit waited for the entries sent before the last connect to be looked for
        self._switch_lock = threading.RLock()
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []

    @property
    def broker(self) -> Optional[BrokerAdapter]:
        return self._broker

    def _publish(self, topic: str, **payload: Any) -> None:
        """Publish on the engine's event bus - the mixins go through here, so swapping BUS reaches them."""
        BUS.publish(topic, **payload)

    # ------------------------------------------------------------------ #
    #  Lifecycle                                                         #
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        log.info("engine starting (mode=%s, paper platform=%s)", self.mode, self.paper_platform)
        self._bind()
        self._refresh_account()
        self._check_arm()
        self._restore_day()
        if self.quit_state:
            log.warning("resuming an unfinished quit - closing the remaining positions first")
            self._quit_entries_until = time.monotonic() + self.QUIT_ENTRY_WAIT_S
        self._threads = [threading.Thread(target=loop, name=name, daemon=True) for name, loop in (
            ("scan-loop", self._scan_loop), ("sync-loop", self._sync_loop), ("snapshot-loop", self._snapshot_loop),
            ("orders-loop", self._orders_loop), ("signals-loop", self._signals_loop),
            ("journal-loop", self._journal_loop), ("pairs-loop", self._pairs_loop),
            ("stream-loop", self._stream_loop), ("price-push", self._price_push_loop),
            ("candle-loop", self._candle_loop), ("live-scan", self._live_scan_loop))]
        for t in self._threads:
            t.start()
        self._publish("engine.started", state=self.snapshot())

    def stop(self) -> None:
        self._stop.set()
        self._scan_wake.set()
        self._snapshot_wake.set()
        self._stream_wake.set()
        self._exit_wake.set()
        self._price_wake.set()
        self._day_changed(now=True)
        self.connections.close_all()
        log.info("engine stopped")

    def _save_runtime(self) -> None:
        # read and written under one lock: a save that read the state earlier can't land last
        with self._runtime_lock:
            payload: Dict[str, Any] = {
                "mode": self.mode, "paper_platform": self.paper_platform, "filters": self.filters.as_dict(),
                "strategies": self.strategy_overrides, "capital": self.capital, "capital_mode": self.capital_mode,
                "capital_split": {"day_pct": self.day_trade_pct},
                "sizing": {"factor": self.size_factor,
                           **({"max_position_pct": self.position_pct} if self.position_pct is not None else {})},
                "scan": self.scan_settings.as_dict(),
                "autopilot": self.autopilot.to_runtime(),
            }
            if self.quit_state:
                payload["quit"] = self.quit_state
            self.runtime.write(payload)

    # ------------------------------------------------------------------ #
    #  Where orders go                                                   #
    # ------------------------------------------------------------------ #
    def _bind(self, fall_back: bool = False) -> None:
        """Hold the Gateway connection the switches need and point order handling at the right broker. An IBKR
        account that can't be connected keeps the orders all the same - they are refused until it answers
        (Connections.unreachable) and the background retry connects it, so a failed connect never sends them to the
        simulator, or to paper, in its place. Only a switch to Live (``fall_back``) is undone instead: back to paper."""
        plan = plan_venue(self.mode, self.paper_platform)
        ibkr = self.connections.ensure(plan)
        if self.mode == "live" and ibkr is None:
            self._live_blockers = list(self.connections.blockers)
            if fall_back:
                log.warning("falling back to paper - your live IBKR account isn't reachable: %s",
                            "; ".join(self._live_blockers))
                self.mode = "paper"
                self._bind()
                return
        elif self.mode == "live":
            self._live_blockers = []

        if plan.trade:
            broker, venue = ibkr, venue_id(plan)
            if ibkr is None:
                again = isinstance(self._broker, Unreachable) and self._venue == venue     # a retry that failed
                broker = self.connections.unreachable(plan)
                log.log(logging.DEBUG if again else logging.WARNING,
                        "%s isn't reachable - orders stay pointed at it and are refused until it's back (none go to "
                        "the simulator in its place): %s", venue_label(venue),
                        "; ".join(self.connections.blockers) or "not connected")
        else:
            broker, venue = self.connections.simulator(), "paper"
        if broker is not self._broker:
            self._broker_since = time.monotonic()
        self._broker, self._venue = broker, venue

        cfg = self.settings.config
        self.pdt = PdtGuard(cfg.account, trade_repo=self.repo, paper=self.mode == "paper", venue=venue)
        if self.executor is None:
            self.executor = Executor(broker, self.repo, cfg.execution, bus=BUS, venue=venue)
            self.executor.scale_out = 0.0 < float(getattr(cfg.exit_manager, "scale_out_pct", 0.0) or 0.0) < 100.0
            self.executor.exit_cfg = cfg.exit_manager
            self.executor.on_entry_unfilled = self.autopilot.entry_unfilled
            self.executor.on_entries_adopted = self.autopilot.recognise_entries
        else:
            self.executor.rebind(broker, venue=venue)
        connected_to = str(getattr(broker, "account_id", "") or "")
        if connected_to:
            self.repo.accounts[venue] = connected_to       # the trades opened from here on are this account's
        # before any exit can be sent twice. A broker that can't list its orders now has them taken over by
        # a later order sync; either way Autopilot hears of the entries it sent (on_entries_adopted)
        self.executor.adopt_working_orders()
        self.exit_manager = ExitManager(self.repo, self.executor, quote_fn=self.md.quote,
                                        cfg=cfg.exit_manager, bus=BUS, venue=venue,
                                        quotes_live=lambda: not bool(getattr(self.md, "delayed", True)))
        self.position_check.reset()

    def _retry_connection(self, force: bool = False) -> bool:
        """Connect the account the switches want once it's reachable - IB Gateway
        started after the app, say. Never switches to Live (a live switch that couldn't
        connect already put you back on paper), never moves orders while quitting, and
        never moves orders away from open positions. The account orders already go to,
        refused while it was away (_bind), is connected on Live and while quitting too:
        that moves nothing."""
        plan = plan_venue(self.mode, self.paper_platform)
        if self.connections.holds(plan):
            return False
        waiting = plan.trade and self._venue == venue_id(plan)       # its orders are refused until it's back
        if not waiting and (self.mode == "live" or self.quit_state):
            return False
        now = time.monotonic()
        if not force and now < self._connect_retry_at:
            return False
        self._connect_retry_at = now + self.CONNECT_RETRY_S
        blockers = self.connections.prereqs(plan)
        if blockers:
            self.connections.blockers = blockers          # still unreachable - the pill says why
            return False
        if not self._switch_lock.acquire(blocking=False):
            return False                                  # a switch is running; try next time
        try:
            target = venue_id(plan) if plan.trade else self._venue
            if target == self._venue and not waiting:
                ok = self.connections.ensure(plan) is not None     # prices only - orders stay put
            else:
                blocked = self._switch_blocked(target)             # (none when waiting: the venue doesn't change)
                if blocked:
                    self.connections.blockers = [f"{venue_label(target)} is reachable, but orders can't "
                                                 f"move there yet. {blocked}"]
                    return False
                prev = self.mode
                self._bind()
                ok = self.connections.connected
                if ok:
                    self._after_switch(prev, "auto-connect")
            if not ok:
                self._connect_retry_at = time.monotonic() + self.CONNECT_RETRY_AFTER_FAIL_S
                return False
        finally:
            self._switch_lock.release()
        self._scan_retry_at = 0.0
        where = venue_label(self._venue) if plan.trade else "IBKR prices"
        log.warning("connected to %s once it became reachable", where)
        self._publish("broker.connected", state=self.snapshot(),
                    note=f"Connected to {where} - " + ("orders now go there." if plan.trade
                                                       else "the simulator and the scans use them."))
        return True

    #: after this long without IB Gateway, the dashboard is told what to check
    GATEWAY_DOWN_ALERT_S = 600.0

    def _watch_gateway(self, at: Optional[dt.datetime] = None) -> None:
        """Say when IB Gateway drops and when it's back - its nightly restart, IBKR's maintenance - and,
        once it has been gone a while, what to check; and on a trading day, when it's still gone at
        scanner.gateway_alert_time (_say_gateway_late). Positions are only trusted again once the account
        has settled (see _reconcile_open_trades). ``at``: the time in New York now (tests)."""
        up, now = self.connections.connected, time.monotonic()
        wall = (at or clock.now_ny()).astimezone(clock.NY)
        if self._gateway_up is None or up == self._gateway_up:
            if self._gateway_up is None:
                self._gateway_up, self._gateway_seen_up = up, up
                self._gateway_down_at = None if up else now
                self._gateway_down_since = None if up else wall
            elif (not up and self._gateway_down_at is not None and not self._gateway_alerted
                  and now - self._gateway_down_at >= self.GATEWAY_DOWN_ALERT_S):
                self._gateway_alerted = True
                note = (f"IB Gateway has been unreachable for {duration(now - self._gateway_down_at)}. If it's asking "
                        "you to log in - IBKR wants a full login about once a week - log in again; the app reconnects "
                        "by itself. Until then there are no prices, and no automatic exits.")
                log.warning(note)
                self._publish("broker.down", note=note)
            self._say_gateway_late(up, wall)
            return
        self._gateway_up = up
        if not up:
            self._gateway_down_at, self._gateway_alerted, self._gateway_down_since = now, False, wall
            if self._gateway_seen_up:
                log.warning("IB Gateway disconnected - reconnecting by itself")
                self._publish("broker.disconnected", note=("IB Gateway disconnected - its nightly restart or IBKR's "
                                                         "maintenance. The app reconnects by itself."))
            return
        down_for, self._gateway_down_at, self._gateway_down_since = now - (self._gateway_down_at or now), None, None
        if not self._gateway_seen_up:
            self._gateway_seen_up = True                  # the first connection is announced by _retry_connection
            return
        self.position_check.reset()                       # misses counted before the drop don't carry over
        self._refresh_account()
        log.warning("IB Gateway is back after %s", duration(down_for))
        self._publish("broker.reconnected", state=self.snapshot(),
                    note=f"IB Gateway is back after {duration(down_for)}.")

    def _say_gateway_late(self, up: bool, at: dt.datetime) -> bool:
        """On a trading day, IB Gateway gone since before scanner.gateway_alert_time (ET) and still gone at it - a
        nightly restart that never came back, the weekly login IBKR wants - is said once that day, so it can be put
        right before the full scan needs it. The alert of a drop the night before came while no one was looking;
        one that starts after that time is GATEWAY_DOWN_ALERT_S's to say. Returns whether it was said."""
        raw = self.settings.config.scanner.gateway_alert_time
        day = at.date()
        if (up or not raw or self._gateway_down_since is None or self._gateway_late_on == day
                or not clock.is_trading_day(day)):
            return False
        due = dt.datetime.combine(day, dt.time.fromisoformat(raw), tzinfo=clock.NY)
        if at < due or self._gateway_down_since > due:
            return False
        self._gateway_late_on = day
        scan = self.scan_settings.full_scan_time
        before = f" The full scan is due at {scan:%H:%M}." if at.time() < scan else ""
        note = (f"IB Gateway still isn't connected at {at:%H:%M} ET, on a trading day - it has been gone since "
                f"{self._gateway_down_since:%a %H:%M}.{before} If it's asking you to log in - IBKR wants a full login "
                "about once a week - log in again; the app reconnects by itself. Until then there are no prices, no "
                "scans and no automatic exits.")
        log.warning(note)
        self._publish("broker.down", note=note)
        return True

    def _open_trades(self) -> List[Dict[str, Any]]:
        try:
            return self.repo.open_trades()
        except Exception:  # noqa: BLE001
            return []

    def _positions_here(self) -> List[Dict[str, Any]]:
        """OPEN trades held on the venue orders currently go to, in the account connected there."""
        return [t for t in self._open_trades() if (t.get("broker") or "paper") == self._venue
                and not t.get("other_account")]

    def _other_account(self) -> List[Dict[str, Any]]:
        """OPEN trades opened on this venue in another IBKR account than the one connected now: IB Gateway was logged
        in to another account since, or another Account ID was saved. Their shares are in the first account, so until
        it is connected again nothing is settled, sold or protected for them here."""
        return [t for t in self._open_trades() if (t.get("broker") or "paper") == self._venue
                and t.get("other_account")]

    def _other_account_note(self) -> str:
        """The dashboard's warning while there are such trades, or "" with none. Account ids show only their end."""
        away = self._other_account()
        if not away:
            return ""
        symbols, theirs = ", ".join(sorted({t["symbol"] for t in away})), sorted({t["account"] for t in away})
        here = secrets_store.mask(self.repo.accounts.get(self._venue))
        return (f"{len(away)} open position{'' if len(away) == 1 else 's'} ({symbols}) "
                f"{'was' if len(away) == 1 else 'were'} opened in your IBKR account {' / '.join(theirs)}, but the app "
                f"is connected to {here}. Nothing is sold, booked or removed for "
                f"{'it' if len(away) == 1 else 'them'} meanwhile, and only the stop orders already at IBKR protect "
                f"{'it' if len(away) == 1 else 'them'}. Log IB Gateway back in to that account, or set its Account ID "
                "in Connections, and the app picks up where it left off.")

    def open_positions(self) -> List[Dict[str, Any]]:
        """The OPEN trade records for the Open positions tab, each with ``protection``: the stop and target
        orders the executor keeps resting at the broker for it (Executor.protective_stops / resting_targets -
        the ones it placed and follows, the same the exit manager leaves the target to), and whether this venue
        rests them at all (``native``: IBKR does; on the simulator the app watches the price itself). None for
        a trade held on another venue, or in another account: nothing is placed for it while it's parked. A swing
        trade the time stop will close also has ``time_stop_at``, when it falls due
        (exit_manager.swing_time_stop_at): trading days, which the dashboard can't count without the holiday
        calendar."""
        ex = self.executor
        native = bool(ex is not None and ex.native_stops_on())
        stops = {s["trade_id"]: s for s in ex.protective_stops()} if ex is not None else {}
        targets = {s["trade_id"]: s for s in ex.resting_targets()} if ex is not None else {}
        rules = self.settings.config.exit_manager
        hold = int(rules.max_swing_hold_days or 0) if rules.enabled else 0
        trades = self.repo.open_trades()
        for t in trades:
            here = (t.get("broker") or "paper") == self._venue and not t.get("other_account")
            t["protection"] = ({"native": native, "stop": stops.get(t["id"]), "target": targets.get(t["id"])}
                               if here else None)
            due = (swing_time_stop_at(t.get("entry_time"), hold, float(rules.flatten_intraday_before_close_min or 0))
                   if t.get("timeframe") == "SWING" and t.get("managed_exit", True) else None)
            t["time_stop_at"] = due.isoformat() if due else None
        return trades

    def working_entries(self) -> List[Dict[str, Any]]:
        """Entry orders sent but not filled yet (see Executor.working_entries)."""
        return self.executor.working_entries() if self.executor else []

    def exposure_by_symbol(self) -> Dict[str, float]:
        """Dollars at work per stock on the current account: every position at its
        market price - whether or not the app has a record of it - plus entry
        orders still working."""
        out: Dict[str, float] = {}
        for pos in (self._account.positions if self._account else []):
            out[pos.symbol] = out.get(pos.symbol, 0.0) + abs(pos.quantity * (pos.market_price or pos.avg_price))
        for w in self.working_entries():
            out[w["symbol"]] = out.get(w["symbol"], 0.0) + w["notional"]
        return out

    def gross_exposure(self) -> float:
        return sum(self.exposure_by_symbol().values())

    def open_risk_usd(self) -> Optional[float]:
        """The risk already at work on the account orders go to, in US dollars - what risk.max_open_risk_pct caps,
        so sizing (size_play's open_risk_used) gives a new trade only what's left under that ceiling. An open trade
        risks the distance from its entry to the stop it was opened with, times its shares - a stop moved since
        doesn't hand its risk back; an entry order still working risks what it was sized for. A pair's legs have no
        stop of their own to measure from - the one they are sent with is a placeholder, the desk closes them
        together - so a pair counts once, for the risk it was sized at (its record's dollar_risk), from before its
        legs are sent until neither is held. Nothing held in another account counts, a pair no more than a single
        trade: a pair's own record names no account, its legs' do. A trade's prices are dollars and so is the account
        sizing sees (Account: US stocks are sized in dollars), so nothing needs converting.
        None when the open trades can't be read: no trades read would hand a new trade the whole ceiling, so the
        callers size nothing instead (_risk_used). The working entries are read first: one whose fill the order sync
        books in between is then counted twice - working, and in the records - rather than not at all. The pairs being
        entered are read before the legs held, for the same reason."""
        working = sum(float(w.get("risk") or 0.0) for w in self.working_entries() if not w.get("pair_leg"))
        try:
            pairs = {p["id"]: p for p in self.repo.pair_trades(statuses=["ENTERING"]) if p["venue"] == self._venue}
            held = [t for t in self.repo.open_trades() if (t.get("broker") or "paper") == self._venue]
            opens = [t for t in held if not t.get("other_account")]
            for t in held:
                if t.get("other_account"):
                    pairs.pop(t.get("pair_id"), None)
            # by the legs held, not the pair's status: with the pairs desk off a pair stays OPEN once its legs are out
            for pid in {t["pair_id"] for t in opens if t.get("pair_id")} - set(pairs):
                pairs[pid] = self.repo.get_pair_trade(pid) or {}
        except Exception:  # noqa: BLE001
            log.debug("could not read the open trades for the open risk", exc_info=True)
            return None
        total = sum(float(p.get("dollar_risk") or 0.0) for p in pairs.values())
        for t in opens:
            if t.get("pair_id"):
                continue
            entry = float(t.get("entry_price") or 0.0)
            stop = float(t.get("initial_stop_price") or t.get("stop_price") or 0.0)
            if entry and stop:
                total += abs(entry - stop) * abs(float(t.get("quantity") or 0.0))
        return total + working

    def open_losses_usd(self) -> Optional[float]:
        """What the open trades on the account orders go to have lost today, in US dollars, as a positive number -
        what Autopilot's daily loss stop counts beside the trades already closed (AutoPilot.daily_loss_reason).
        Each record is measured from its own entry when it was opened since the last session's close, and from that
        close when it was carried over: a loss made last week is not today's, and counted from the entry it would
        stop Autopilot every day the position is held. It is measured to the broker's mark for its stock - the
        account's own figure, not the app's last-seen price, which may be a thin print nothing may act on. A record
        that is up on the day counts as nothing - an open gain can still be given back, so it offsets no loss -
        except within a pair, whose two legs are one position and are netted.
        A carried record whose previous close isn't known (scanner/evaluator.py prev_close) counts from its entry,
        a pair with such a leg from both entries: the whole loss, which errs on the side of stopping. One the
        account shows no mark for can't be measured and is left out, a pair with such a leg whole. Both are named in
        ``open_losses_note``, so neither happens in silence. None when the open trades can't be read."""
        try:
            opens = self.repo.open_trades()
        except Exception:  # noqa: BLE001
            log.debug("could not read the open trades for the open losses", exc_info=True)
            self.open_losses_note = ""
            return None
        marks = {pos.symbol: float(pos.market_price or 0.0) for pos in (self._account.positions if self._account else [])}
        day, market = clock.session_date(), self.md.cached_intraday(BENCHMARK)   # its sessions are the market's
        before = last_session(day, market)
        closed_at = dt.datetime.combine(before, clock.regular_close_time(before), tzinfo=clock.NY)
        today: Dict[str, float] = {}                      # per position: its P/L today, and since its entry
        since_entry: Dict[str, float] = {}
        unmarked: set = set()
        no_mark: set = set()                              # the symbols open_losses_note names
        no_close: Dict[str, set] = {}
        for t in opens:
            if (t.get("broker") or "paper") != self._venue or t.get("other_account"):
                continue
            symbol = str(t.get("symbol") or "")
            entry, mark = float(t.get("entry_price") or 0.0), marks.get(symbol, 0.0)
            qty = abs(float(t.get("quantity") or 0.0))
            key = f"pair:{t['pair_id']}" if t.get("pair_id") else str(t.get("id"))
            if entry <= 0 or mark <= 0 or qty <= 0:
                unmarked.add(key)                         # half a pair is no reading of the pair
                if mark <= 0:
                    no_mark.add(symbol)
                continue
            base, entered = entry, _utc(t.get("entry_time"))
            if entered is not None and entered < closed_at:
                close = prev_close(self.md.daily_frame(symbol), self.md.cached_intraday(symbol), day, market)
                if close is None:
                    no_close.setdefault(key, set()).add(symbol)
                base = close or entry
            sign = -1.0 if t.get("side") == "SHORT" else 1.0
            today[key] = today.get(key, 0.0) + (mark - base) * qty * sign
            since_entry[key] = since_entry.get(key, 0.0) + (mark - entry) * qty * sign
        lost = {key: since_entry[key] if key in no_close else pl for key, pl in today.items() if key not in unmarked}
        self.open_losses_note = _unmeasured(no_mark, {s for key in lost for s in no_close.get(key, ())})
        return -sum(pl for pl in lost.values() if pl < 0)

    def _risk_used(self, open_risk: Optional[float], sized_on: Account) -> float:
        """open_risk_usd() as sizing takes it: when the open trades couldn't be read (None), the whole open-risk
        ceiling of ``sized_on`` - no room for a new trade, rather than all of it."""
        if open_risk is not None:
            return open_risk
        return float(sized_on.equity) * float(self.settings.config.risk.max_open_risk_pct) / 100.0

    def active_orders(self, max_age_s: Optional[float] = None) -> Dict[str, Any]:
        """The orders still working at the broker orders go to, and what each is for (see
        Executor.active_orders). The broker is asked again when the last answer is older
        than ``max_age_s`` seconds."""
        if time.monotonic() - self._orders_at >= (ORDERS_MAX_AGE_S if max_age_s is None else max_age_s):
            self._refresh_orders()
        return self._orders_payload()

    def cancel_working_orders(self, operator: str = "operator") -> Dict[str, Any]:
        """Cancel every working order on the venue except the stops protecting open positions."""
        if self.executor is None:
            return {"ok": False, "reason": "no broker is connected"}
        try:
            counts = self.executor.cancel_working_orders()
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "reason": f"the orders couldn't be cancelled: {e}"}
        self._refresh_orders()
        gone = counts["entries"] + counts["exits"] + counts["others"]
        log.warning("%s cancelled %d working order(s)", operator, gone)
        return {"ok": True, "counts": counts,
                "note": (f"Cancelled {gone} working order(s): {counts['entries']} entries, {counts['exits']} exits, "
                         f"{counts['others']} others. {counts['stops_kept']} protective stop(s) stay - they go "
                         "when their position is closed.")}

    def _orders_payload(self) -> Dict[str, Any]:
        return {"orders": list(self._orders), "ok": self._orders_ok, "checked_at": self._orders_checked,
                "venue_label": venue_label(self._venue)}

    def _refresh_orders(self) -> None:
        """Ask the broker for its working orders, and publish orders.updated when they
        changed. When it can't be asked, the last list is kept and marked as not current."""
        if not self._orders_lock.acquire(blocking=False):
            return                                      # another thread is asking right now
        try:
            orders, ok = self._orders, False
            if self.executor and self._broker and self._broker.is_connected:
                try:
                    orders, ok = self.executor.active_orders(), True
                except Exception:  # noqa: BLE001
                    log.debug("could not list the orders working at the broker", exc_info=True)
            changed = (ok, _order_signature(orders)) != (self._orders_ok, _order_signature(self._orders))
            self._orders, self._orders_ok = orders, ok
            self._orders_at, self._orders_checked = time.monotonic(), clock.now_ny().isoformat()
            if changed:
                self._publish("orders.updated", **self._orders_payload())
        finally:
            self._orders_lock.release()

    def _switch_blocked(self, target_venue: str) -> Optional[str]:
        """Refuse to move orders to another venue while positions are open on the
        current one - their automatic exits would go to the wrong account - or while an
        entry order still works there, or one sent before the last connect is still looked for (_move_blocked)."""
        return None if target_venue == self._venue else self._move_blocked()

    def _move_blocked(self, connected: bool = True) -> Optional[str]:
        """Why orders can't be moved away from the account they go to now: an entry order still working there - nothing
        would follow it any more, and the shares it bought would have no record and no stop - or the positions open in
        it. So does an entry sent before the app last connected, while the executor looks for it: it may have bought
        shares that have no record yet. That takes a minute or so, and is left out with the broker not connected, as
        nothing can be found then. ``connected`` False: only the positions with no account on record count (see
        _save_blocked)."""
        entries = sorted({w["symbol"] for w in self.working_entries()}) if connected else []    # before the records:
        if entries:                                                         # one booked meanwhile is found in them
            return (f"An entry order for {', '.join(entries)} is still working on {venue_label(self._venue)}. Wait for "
                    "it to finish, or cancel it (Cancel working orders, under Active orders), before switching.")
        if connected and self._broker is not None and self._broker.is_connected:
            looked = self._entries_looked_for()
            if looked is None:
                return "Couldn't read which entries were sent before, so the switch was cancelled."
            if looked:
                return (f"An entry order for {', '.join(looked)} sent before the app last connected is still being "
                        f"looked for on {venue_label(self._venue)}, as it may have bought shares. Try again in a "
                        "minute.")
        try:
            held = [t for t in self.repo.open_trades() if (t.get("broker") or "paper") == self._venue
                    and not t.get("other_account") and (connected or not t.get("account"))]
        except Exception:  # noqa: BLE001
            return "Couldn't check your open positions, so the switch was cancelled."
        if not held:
            return None
        symbols = ", ".join(sorted({t["symbol"] for t in held}))
        return (f"You have {len(held)} open position(s) on {venue_label(self._venue)} ({symbols}). "
                "Close them, or let their automatic exits finish, before switching.")

    def _locked(self) -> Optional[str]:
        """While quitting with positions open, only exits may happen - and nothing once the quit is done: what is
        bought before the process has ended would be left without a record or a stop."""
        if not self.quit_state:
            return "AutoTradeBot has shut down: nothing new is done any more." if self._stop.is_set() else None
        entries, n = self._entries_note(self._entries_left() or []), len(self._positions_here())
        if entries and not n:
            return f"Quitting: nothing else can change until it's done. {entries}"
        return (f"Quitting: closing {n} open position{'' if n == 1 else 's'} first. "
                "Nothing else can change until they're all closed.")

    def _after_switch(self, prev_mode: str, operator: str) -> None:
        self._save_runtime()
        self._refresh_account()
        self._check_arm()
        self._scan_retry_at = 0.0
        self._settings_changed()                           # another account: other positions, caps and proof rule
        log.warning("routing changed by %s: mode %s -> %s, paper platform %s, orders -> %s",
                    operator, prev_mode, self.mode, self.paper_platform, self._venue)
        self._publish("broker.switched", mode=self.mode, prev=prev_mode, state=self.snapshot())

    def set_mode(self, mode: str, operator: str = "operator") -> Dict[str, Any]:
        mode = (mode or "").lower()
        if mode not in ("paper", "live"):
            return {"ok": False, "reason": "mode must be 'paper' or 'live'"}
        with self._switch_lock:
            locked = self._locked()
            if locked:
                return {"ok": False, "reason": locked}
            if mode == "live" and not self.settings.config.account.allow_live_mode:
                log.warning("Live refused for %s: account.allow_live_mode is off in config/config.yaml", operator)
                return {"ok": False, "reason": LIVE_MODE_OFF}
            if mode == self.mode:
                return {"ok": True, "mode": self.mode, "note": "already in that mode"}
            blocked = self._switch_blocked(venue_id(plan_venue(mode, self.paper_platform)))
            if blocked:
                return {"ok": False, "reason": blocked}
            prev, self.mode = self.mode, mode
            self._bind(fall_back=True)                     # knocks mode back to paper if live isn't reachable
            if mode == "live" and self.mode != "live":
                return {"ok": False, "reason": "Your live IBKR account isn't reachable.",
                        "blockers": self._live_blockers}
            self._after_switch(prev, operator)
            where = venue_label(self._venue)
            return {"ok": True, "mode": self.mode,
                    "note": f"LIVE - orders now go to {where}." if self.mode == "live" else f"Paper - orders go to {where}."}

    def set_paper_platform(self, platform: Optional[str], operator: str = "operator") -> Dict[str, Any]:
        if platform not in PAPER_PLATFORMS:
            return {"ok": False, "reason": f"paper platform must be one of {', '.join(PAPER_PLATFORMS)}"}
        with self._switch_lock:
            locked = self._locked()
            if locked:
                return {"ok": False, "reason": locked}
            if platform == self.paper_platform:
                return {"ok": True, "note": "No change.", "venue": self._venue_state()}
            blocked = self._switch_blocked(venue_id(plan_venue(self.mode, platform)))
            if blocked:
                return {"ok": False, "reason": blocked}
            prev, self.paper_platform = self.mode, platform
            self._bind()
            self._after_switch(prev, operator)
            note = f"{'Live' if self.mode == 'live' else 'Paper'} orders go to {venue_label(self._venue)}."
            if self.connections.blockers:
                note += " Not connected yet: " + "; ".join(self.connections.blockers)
            return {"ok": True, "note": note, "venue": self._venue_state()}

    def reconnect(self, operator: str = "reconnect") -> Dict[str, Any]:
        """Drop and re-open the Gateway connection - after starting the Gateway or
        changing its settings. Allowed while quitting (exits may need it), and while
        an entry order works, which is followed on once connected again - unless that
        turns out to be in another account: the answer says so then (_entries_left_note)."""
        with self._switch_lock:
            prev, was = self.mode, self.repo.accounts.get(self._venue)
            entries = sorted({w["symbol"] for w in self.working_entries()})
            self.connections.close()
            self._bind()
            left = self._entries_left_note(was, entries)
            self._after_switch(prev, operator)
        state = self._venue_state()
        problems = self.connections.blockers or (self._live_blockers if prev != self.mode else [])
        if problems:
            refused = self._venue != "paper" and not self.connections.connected      # orders wait for it (_bind)
            return {"ok": False, "venue": state,
                    "reason": "; ".join(problems) + (" - no order goes out until it's back." if refused else "")}
        return {"ok": True, "venue": state,
                "note": f"Connected - {'live' if self.mode == 'live' else 'paper'} orders go to "
                        f"{venue_label(self._venue)}.{left}"}

    def _entries_left_note(self, was: Optional[str], entries: List[str]) -> str:
        """What a reconnect that landed in another account than ``was`` has to say of the ``entries`` (symbols) it left
        working there, or "": nothing follows them now, and what they buy gets a record and a stop only once that
        account is connected again."""
        here = self.repo.accounts.get(self._venue)
        if not entries or not was or was == here:
            return ""
        note = (f"An entry order for {', '.join(entries)} was still working in your IBKR account "
                f"{secrets_store.mask(was)}, but the app is connected to {secrets_store.mask(here)} now. What it buys "
                "there has no record and no stop until that account is connected again: log IB Gateway back in to it, "
                "or cancel the order in TWS or IBKR Mobile.")
        log.warning(note)
        return " " + note

    def _save_blocked(self, values: Mapping[str, Any]) -> Optional[str]:
        """Refuse to save another account, host or port for the IBKR account orders go to while positions are open in
        it, as a switch is refused (_switch_blocked): the reconnect after the save could land in another account,
        which holds none of them. The other route's port, and everything while the simulator takes the orders, stay
        free - and so does naming the account connected already. While IBKR isn't connected a position whose account
        is on record doesn't stand in the way: the new port may be the only way back to its exits, and nothing is
        settled for it should that lead to another account (_other_account)."""
        account = {"ibkr-paper": "paper", "ibkr-live": "live"}.get(self._venue)
        if account is None:
            return None
        now = self.settings.secrets
        new = Secrets(**{k.lower(): v or Secrets.model_fields[k.lower()].default
                         for k, v in secrets_store.validate(values).items()})
        same_account = new.ibkr_account_id in (now.ibkr_account_id, self.repo.accounts.get(self._venue))
        if (same_account and new.ibkr_host == now.ibkr_host
                and new.ibkr_port_for(account) == now.ibkr_port_for(account)):
            return None
        return self._move_blocked(connected=bool(self._broker and self._broker.is_connected))

    def save_secrets(self, values: Mapping[str, Any]) -> Dict[str, Any]:
        """Write the Gateway settings from the Connections panel to .env, then reconnect. Refused while it would leave
        open positions behind (_save_blocked)."""
        try:
            blocked = self._save_blocked(values or {})
            if blocked:
                return {"ok": False, "reason": blocked}
            changed = secrets_store.write(values or {})
        except ValueError as e:
            return {"ok": False, "reason": str(e)}
        self.settings.secrets = Secrets()             # the same Settings object everyone holds
        out: Dict[str, Any] = {"ok": True, "changed": changed, "fields": secrets_store.describe(),
                               "signal_fields": secrets_store.describe(fields=secrets_store.SIGNAL_FIELDS)}
        if not changed:
            out["note"] = "Nothing changed."
            return out
        log.info("dashboard updated .env: %s", ", ".join(changed))    # names only, never values
        if any(k.startswith("IBKR_") for k in changed):
            r = self.reconnect(operator="settings saved")
            out["venue"] = r["venue"]
            out["note"] = "Saved. " + (r.get("note") or f"Not connected yet: {r.get('reason')}")
        else:
            out["note"] = "Saved."
        return out

    def probe_ibkr(self, account: str = "paper") -> Dict[str, Any]:
        """Read-only IBKR check for the Connections panel. Never places an order."""
        out = self.connections.probe(account)
        if out["ok"] and not self.connections.connected:
            if plan_venue(self.mode, self.paper_platform).account == out["account_type"] \
                    and self._retry_connection(force=True):
                out["note"] += " The app is now connected to it."
        return out

    def setup_state(self) -> Dict[str, Any]:
        """Everything the Connections panel shows. Probes the ports, so it's
        served on demand rather than in every snapshot."""
        sec = self.settings.secrets
        ports = {a: sec.ibkr_port_for(a) for a in ("paper", "live")}
        return {
            "venue": self._venue_state(),
            "fields": secrets_store.describe(),
            "signal_fields": secrets_store.describe(fields=secrets_store.SIGNAL_FIELDS),
            "ibkr": {"host": sec.ibkr_host, "ports": ports,
                     "listening": {a: self.connections.port_open(p) for a, p in ports.items()},
                     "installed": find_spec("ib_async") is not None, "steps": list(IBKR_STEPS)},
        }

    # ------------------------------------------------------------------ #
    #  Background loops                                                  #
    # ------------------------------------------------------------------ #
    def prices_refused(self) -> str:
        """Why no price can be read right now, if none can (MarketData.refused). Autopilot takes
        no entries then: the board is stale and the last look before an order would be blind."""
        return self.md.refused

    def entry_pace_seconds(self, timeframe: str) -> float:
        """How long one scan cycle lasts for Autopilot's new-entries-per-cycle cap: the fast hot-list
        cycle for a day trade, the regular cycle for anything else."""
        if timeframe == "INTRADAY":
            return float(self.settings.config.scanner.fast_cycle_seconds)
        return float(self.scan_settings.cycle_minutes) * 60.0

    def _autopilot_day_active(self) -> bool:
        """Autopilot day-trading an open session -> fast hot-list cycles and a
        tighter account refresh."""
        try:
            return self.autopilot.day_mode_active(clock.is_market_open())
        except Exception:  # noqa: BLE001
            return False

    def _signals_loop(self) -> None:
        if self.settings.config.signals.enabled:
            self.signals.run(self._stop)

    def signals_state(self) -> Dict[str, Any]:
        """The Signals page: the signal service's state, where its news comes from, and whether the
        strategies built on it are switched on."""
        on = {r["key"]: r["enabled"] for r in self.strategy_state()}
        return {**self.signals.state(), "ibkr_news": self.md.attached, "followed": self._signal_watchlist(),
                "strategies": {k: {"enabled": bool(on.get(k)), "title": REGISTRY[k].title}
                               for k in ("insider_buying", "earnings_drift") if k in REGISTRY}}

    def signal_detail(self, symbol: str) -> Dict[str, Any]:
        return self.signals.symbol_state(symbol)

    def check_signals(self) -> Dict[str, Any]:
        return self.signals.check_now()

    def _signal_watchlist(self) -> List[str]:
        """The stocks whose news the signals follow: those held, then the day's hot list."""
        wl = self.scanner.watchlist
        return list(dict.fromkeys([t["symbol"] for t in self._open_trades()] + (wl.hot_symbols() if wl else [])))

    def _stocks_to_ask_about(self) -> Tuple[List[str], List[str]]:
        """For the requests to social media that name stocks: those held, those with a play Autopilot would take and those
        with one of a setup ticked under Only these setups, and then every stock on offer to fill a request up - each best
        play first."""
        offered = [p for p in self.board.ranked() if p.status is PlayStatus.PROPOSED]
        ticked = [p.symbol for p in offered if p.strategy in self.autopilot.strategies]
        return [*(t["symbol"] for t in self._open_trades()), *self._ap_candidates, *ticked], [p.symbol for p in offered]

    def _scan_loop(self) -> None:
        self._stop.wait(2.0)
        while not self._stop.is_set():
            # every other loop guards its body; this one must too - if it stops, no scan runs and Autopilot
            # never takes another entry, with nothing on the dashboard to say so
            kind = None
            try:
                kind = self._due_scan()
                if kind:
                    self._run_scan(kind)
                self._save_day()
                self._resume_replay()
            except Exception:  # noqa: BLE001
                log.exception("scan loop pass failed")
            # a candle-close check due sooner cuts the wait short; one that came due while a scan ran follows it
            # at once - but a pass that ran nothing (quitting, backing off) never spins on it
            wait = self._next_scan_wait()
            self._scan_wake.wait(wait if wait > 0 or kind else 5.0)
            self._scan_wake.clear()

    def _next_scan_wait(self) -> float:
        """How long the scan loop waits before its next pass: 5 s, or until a candle-close check is due if that
        is sooner - so the check starts scanner.close_grace_s after the close (and its second ask CLOSE_RETRY_S
        after it read) without the candle thread sleeping."""
        with self._close_lock:
            due = self._close_due
        return 5.0 if due is None else max(0.0, min(5.0, due[1] - time.monotonic()))

    #: the order sync and a full pass of the exits come this often
    SYNC_S = 4.0
    #: in regular hours a streamed tick on a stock held runs its exits this long after their last pass at the soonest
    EXIT_TICK_GAP_S = 1.0

    def _sync_loop(self) -> None:
        steps = ((self._sync_orders, "order sync"), (self._run_exits, "automatic exits"),
                 (self._check_quit_progress, "quit progress check"))
        while not self._stop.is_set():
            # ticks drive the exits in regular hours only; after-hours prints are read by the full pass, as before
            self._tick_exits_on = clock.current_session() is clock.Session.REGULAR
            self._exit_wake.clear()
            self._take_ticked()                     # the full pass reads every price afresh
            for step, what in steps:
                try:
                    step()
                except Exception:  # noqa: BLE001
                    log.exception("%s failed", what)
            self._exits_on_ticks(time.monotonic())

    def _exits_on_ticks(self, last_exit: float) -> None:
        """Until the next full pass is due, run the exits on the stocks held whose streamed price moved -
        EXIT_TICK_GAP_S apart at the most. Here on the sync thread, so an exit pass never runs beside another
        or beside the order sync."""
        deadline = last_exit + self.SYNC_S
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or self._stop.is_set() or not self._exit_wake.wait(left) or self._stop.is_set():
                return                              # the full pass is due, or the engine is stopping
            self._exit_wake.clear()
            wait, tick_pass = tick_exit_wait(time.monotonic(), last_exit, deadline, self.EXIT_TICK_GAP_S)
            if (wait > 0 and self._stop.wait(wait)) or not tick_pass:
                return
            only = self._take_ticked()
            if only:
                try:
                    self._run_exits(only=only)
                except Exception:  # noqa: BLE001
                    log.exception("automatic exits on ticks failed")
                last_exit = time.monotonic()

    def _on_stream_ticks(self, symbols: FrozenSet[str]) -> None:
        """StreamManager's word that ``symbols`` ticked - on the IB loop thread, so it only notes the stocks the
        exits manage and wakes the sync loop."""
        em = self.exit_manager
        hit = em.watched.intersection(symbols) if em is not None and self._tick_exits_on else frozenset()
        if hit:
            with self._ticked_lock:
                self._ticked |= hit
            self._exit_wake.set()

    def _take_ticked(self) -> FrozenSet[str]:
        with self._ticked_lock:
            hit, self._ticked = frozenset(self._ticked), set()
        return hit

    def _sync_orders(self) -> None:
        if self.executor:
            self.executor.sync_open_orders()

    def _run_exits(self, only: Optional[FrozenSet[str]] = None) -> None:
        """A full pass of the exits, or with ``only`` a tick pass on just those stocks (ExitManager.run_once)."""
        if self.exit_manager and self.exit_manager.run_once(only):
            self._refresh_account()
            self._publish("account.snapshot", state=self.snapshot())

    def _snapshot_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.connections.refresh()
                self._retry_connection()
                self._watch_gateway()
                read = self._refresh_account()
                if read:
                    self._reconcile_if_due()
                state = self.snapshot()
                saved = (self._venue, time.monotonic())
                if read and self.account_is_current() and (
                        saved[0] != self._account_saved[0] or saved[1] - self._account_saved[1] >= self.ACCOUNT_SAVE_S):
                    self._account_saved = saved
                    self.repo.snapshot_account(self._account, self._venue,
                                               realized_day=state["pnl"].get("realized_today", 0.0))
                self._publish("account.snapshot", state=state)
            except Exception:  # noqa: BLE001
                log.exception("snapshot failed")
            self._snapshot_wake.wait(10.0 if self._autopilot_day_active() or not self.connections.connected else 30.0)
            self._snapshot_wake.clear()

    #: the least time between two of the loop's position checks
    RECONCILE_MIN_GAP_S = 8.0

    def _reconcile_if_due(self) -> None:
        """The snapshot loop's position check, at most once per RECONCILE_MIN_GAP_S. A click that wakes the
        loop early gets a fresh account read, but the check waits for its usual turn: a record only counts as
        gone after two checks miss it, and two checks a second apart would let a stop filled at the broker be
        booked as closed outside before the order sync books it as the stop it was."""
        now = time.monotonic()
        if now - self._reconciled_at < self.RECONCILE_MIN_GAP_S:
            return
        self._reconciled_at = now
        self._reconcile_open_trades()

    def _orders_loop(self) -> None:
        """Keeps the dashboard's list of working orders current. It runs on its own, so a
        slow answer from the broker never holds up the automatic exits."""
        self._stop.wait(3.0)
        while not self._stop.is_set():
            try:
                self._refresh_orders()
            except Exception:  # noqa: BLE001
                log.exception("working orders check failed")
            self._stop.wait(ORDERS_POLL_S)

    #: the streams are pointed at the stocks that matter this often, and sooner when the positions or plays change
    STREAM_RESYNC_S = 5.0

    def _stream_loop(self) -> None:
        """Keeps IBKR's real-time streams on the stocks that matter most (see data/streams.py). A thread of its
        own: a resync waits on the Gateway, and must never hold up the exits or a scan."""
        while not self._stop.is_set():
            try:
                self._resync_streams()
            except Exception:  # noqa: BLE001
                log.debug("stream resync failed", exc_info=True)
            self._stream_wake.wait(self.STREAM_RESYNC_S)
            self._stream_wake.clear()

    def _resync_streams(self) -> List[str]:
        """Stream the stocks held, then the plays on offer - the ones the operator opened and the ones
        Autopilot would take first - then the watch tier (the day's hot list, kept and next buffer names, up to
        execution.stream_watch; 0 = none), all within execution.stream_lines (0 = none, and every price is a
        snapshot as before). Returns the symbols streaming now."""
        execution = self.settings.config.execution
        lines = int(execution.stream_lines or 0)
        held, plays = self._stream_wanted() if lines > 0 else ([], [])
        n = int(execution.stream_watch or 0)
        try:
            watch = self.scanner.watch_symbols(n) if lines > 0 and n > 0 else []
        except Exception:  # noqa: BLE001 - the positions and plays still stream; the tier waits for the next pass
            log.debug("the watch tier couldn't be read", exc_info=True)
            watch = []
        return self.md.streams.sync(held, plays, lines, candidates=self._ap_candidates, watch=watch)

    def _stream_wanted(self) -> Tuple[List[str], List[str]]:
        """The stocks to stream, most needed first: those held - this venue's open trades, the entries still
        working, then anything else the account holds - and the stocks of the plays still on offer, best first."""
        held = [t["symbol"] for t in self._positions_here()]
        held += [w["symbol"] for w in self.working_entries()]
        held += [p.symbol for p in (self._account.positions if self._account else [])]
        try:
            plays = [p.symbol for p in self.board.ranked() if p.status is PlayStatus.PROPOSED]
        except Exception:  # noqa: BLE001 - ranked() reads the board without its lock, and a scan may change it then
            plays = []                        # the positions still stream; the plays wait for the next pass
        return list(dict.fromkeys(held)), list(dict.fromkeys(plays))

    #: the dashboard is sent the streamed prices that moved at most this often
    PRICE_PUSH_S = 1.0

    def _price_push_loop(self) -> None:
        """Sends the dashboard the streamed prices that moved (prices.tick), woken by a tick: one message with
        each stock's latest, then PRICE_PUSH_S before the next - so a busy tape costs one message a second,
        and nothing streaming costs none. Only shown: the exits and the entry checks read their own prices."""
        while not self._stop.is_set():
            self._price_wake.wait()
            self._price_wake.clear()
            if self._stop.is_set():
                return
            try:
                self._push_prices()
            except Exception:  # noqa: BLE001
                log.debug("price push failed", exc_info=True)
            self._stop.wait(self.PRICE_PUSH_S)

    def _push_prices(self) -> int:
        """One prices.tick with the streamed prices the dashboard hasn't been sent, in /api/price's words: the
        price, when it's from and the session it traded in. Returns how many went."""
        moved = self.md.streams.take_moves()
        if moved:
            self._publish("prices.tick", prices={
                symbol: {"price": price, "at": at.isoformat(), "session": SESSION_WORDS[clock.current_session(at)]}
                for symbol, (price, at) in moved.items()})
        return len(moved)

    #: the live candles close this long after each minute, so a tick stamped just before it is in first
    CANDLE_ROLL_DELAY_S = 0.25

    def _candle_loop(self) -> None:
        """Closes the live candles (data/candles.py) on the clock, a moment after each minute - so a quiet stock's
        candle closes on time too, not at its next tick. It never asks IBKR for anything, and never touches the
        scanner, the board or Autopilot."""
        while not self._stop.is_set():
            now = time.time()
            minute = (now // 60 + 1) * 60
            if self._stop.wait(minute - now + self.CANDLE_ROLL_DELAY_S):
                return
            try:
                self._on_minute(minute)
            except Exception:  # noqa: BLE001
                log.exception("live candles: the minute roll failed")

    #: a check that can't start within this long of its close is dropped - a long scan held the thread; the fast
    #: cycle and the next close cover it
    CLOSE_STALE_S = 60.0
    #: no stock is asked for its bars by two checks within this long: IBKR refuses identical requests within 15 s
    CLOSE_ASK_GAP_S = 15.0
    #: the stocks whose new bar a check at a close (it starts scanner.close_grace_s after it) didn't find are asked
    #: once more this long after it read - no sooner than IBKR's 15 s rule lets the same request go again
    CLOSE_RETRY_S = 15.0
    #: a stock is queued as an early mover at most this often
    MOVER_EVERY_S = 300.0
    #: a new high or low of the day counts as a move on this many times the stream's mean minute volume...
    MOVER_VOLUME_X = 3.0
    #: ...once the stream holds this many whole minutes of the stock today
    MOVER_MIN_CANDLES = 5

    def _on_minute(self, minute: float) -> Dict[str, Candle]:
        """The minute ending at ``minute`` (epoch seconds) is over: close its live candles, and the 5-minute ones
        on a :00/:05... boundary. Then, in regular hours on real-time data, queue the candle-close check at a
        5-minute close (due scanner.close_grace_s later, over the whole watch tier) or, between closes, the watch
        stocks whose minute was a move (_find_movers), and wake the scan loop. Here on the candle thread it only reads
        and queues: the scan thread fetches the bars, runs the setups and lets Autopilot enter. Returns {symbol:
        the 1-minute candle just closed}."""
        closed = self.md.candles.roll(minute)
        at = dt.datetime.fromtimestamp(minute, clock.NY)
        if not self._close_checks_on(at):
            return closed
        cfg = self.settings.config
        watch = self.scanner.watch_symbols(int(cfg.execution.stream_watch), at)
        if not watch:
            return closed
        # the 09:30 close has only pre-market behind it, and 16:00 none after it
        boundary = at.minute % 5 == 0 and self._in_session(at, 5)
        movers: Dict[str, str] = {}
        if not boundary and cfg.scanner.mover_atr > 0 and self._in_session(at, 1):
            movers = self._find_movers(closed, watch, at)
        queued = boundary
        with self._close_lock:
            if boundary:                                 # it covers the last close's second ask, if still due
                self._close_due = (at, time.monotonic() + float(cfg.scanner.close_grace_s))
                self._close_only = None
            if movers:
                self._mover_at = {s: t for s, t in self._mover_at.items() if minute - t < self.MOVER_EVERY_S}
            for symbol, why in movers.items():
                if symbol in self._mover_at:
                    continue                             # checked as a mover in the last 5 minutes
                self._movers_due[symbol], self._mover_why[symbol], self._mover_at[symbol] = at, why, minute
                queued = True
        if queued:
            self._scan_wake.set()
        return closed

    def _close_checks_on(self, at: dt.datetime) -> bool:
        """Whether the candle-close and early-mover checks run at ``at``: switched on (scanner.close_check, and a
        watch tier to check), connected on real-time data that flows, in regular hours and not while quitting.
        Connected means the Gateway is up, not only attached: while IBKR reconnects by itself the source stays
        attached, and a check queued then would only fail at the scan thread every 5 minutes."""
        cfg = self.settings.config
        return bool(cfg.scanner.close_check and int(cfg.execution.stream_watch or 0) > 0 and self.md.connected
                    and not self.md.delayed and not self.md.refused and not self.quit_state
                    and clock.is_market_open(at))

    @staticmethod
    def _in_session(at: dt.datetime, minutes: int) -> bool:
        """Whether the candle of ``minutes`` that ended at ``at`` lies in the regular session."""
        return clock.is_market_open(at - dt.timedelta(minutes=minutes)) and clock.is_market_open(at)

    def _find_movers(self, closed: Mapping[str, Candle], watch: Sequence[str], at: dt.datetime) -> Dict[str, str]:
        """The watch stocks whose whole 1-minute candle that just closed was a move: (a) its true range spans at
        least scanner.mover_atr of the stock's 5-minute ATRs (IBKR's bars, as cached - no request), or (b) it made
        a new high or low of the day on at least MOVER_VOLUME_X times the stream's mean minute volume today.
        Biggest range first, each with a few words on why. A candle spanning a whole 5-minute ATR is far outside
        a stock's usual minute, and (b) compares the stream with itself, so whether the stream counts shares or
        lots can't skew either. On the candle thread: it only reads."""
        k, midnight = float(self.settings.config.scanner.mover_atr), at.replace(hour=0, minute=0)
        found: List[Tuple[float, str, str]] = []
        for symbol in watch:
            c = closed.get(symbol)
            if c is None or c.partial:
                continue
            frame = self.md.cached_intraday(symbol)
            if frame is None or len(frame) < 15:
                continue
            atr5 = float(ta.atr(frame.tail(30), 14).iloc[-1])
            if not atr5 > 0:
                continue
            last = self.md.candles.closed(symbol, 1, n=2)
            prev = last[0].close if len(last) == 2 and last[1] is c else None
            high, low = (c.high, c.low) if prev is None else (max(c.high, prev), min(c.low, prev))
            span = (high - low) / atr5
            why = [f"1-minute candle {span:.1f} ATRs"] if span >= k else []
            stats = self.md.candles.day_stats(symbol, c.start)
            if (stats is not None and stats[3] >= self.MOVER_MIN_CANDLES and stats[2] > 0
                    and c.volume >= self.MOVER_VOLUME_X * stats[2]):
                # the day's range so far: the stream's whole minutes, and IBKR's bars that had ended by then
                bars = frame[(frame.index >= midnight)
                             & (frame.index <= c.at - dt.timedelta(minutes=5))]
                day_high = max(stats[0], float(bars["high"].max()) if len(bars) else stats[0])
                day_low = min(stats[1], float(bars["low"].min()) if len(bars) else stats[1])
                if c.high > day_high or c.low < day_low:
                    why.append(f"new {'high' if c.high > day_high else 'low'} on {c.volume / stats[2]:.1f}x volume")
            if why:
                found.append((span, symbol, ", ".join(why)))
        return {symbol: why for _, symbol, why in sorted(found, key=lambda f: -f[0])}

    #: IBKR's live market scans run this often in regular hours, one after another on the live-scan thread
    LIVE_SCAN_S = 60.0
    #: ...these three: the biggest % gainers, the biggest % losers and the stocks hottest by volume
    LIVE_SCAN_CODES = ("TOP_PERC_GAIN", "TOP_PERC_LOSE", "HOT_BY_VOLUME")
    #: names the scans bring that the app has never seen are looked up at most this many a round
    LIVE_LOOKUPS = 20

    def _live_scan_loop(self) -> None:
        """Runs IBKR's live market scans every LIVE_SCAN_S (_live_scan_once). A thread of its own: each scan waits
        a couple of seconds on the Gateway, and must never hold up a scan, the streams or the exits."""
        if self._stop.wait(30.0):                    # the connection and the day's watchlist come first
            return
        while not self._stop.is_set():
            try:
                self._live_scan_once()
            except Exception:  # noqa: BLE001
                log.exception("live scan failed")
            self._stop.wait(self.LIVE_SCAN_S)

    def _live_scan_once(self, now: Optional[dt.datetime] = None) -> List[str]:
        """One round of IBKR's live scans (LIVE_SCAN_CODES, one after another): their names interleaved by rank -
        each scan's first, then each one's second... - that SymbolMaster calls ordinary tradable shares, in a sector
        the filters allow, with daily candles (the morning's download covers every tradable listing) that reach the
        last session - or 5-minute candles in hand that do, as the setups would take yesterday's close from them
        (scanner/evaluator.py prev_close_known; the last session is the latest the stock's or the S&P 500 ETF's
        cached 5-minute candles hold before today, the calendar's without them) - not on the hot list already and not found too thin today
        (_thin_live_names). The first scanner.live_scan of them take watch-tier slots right after the hot list
        (Scanner.set_live_names), so a stock too quiet for the morning's ranking is streamed and checked once it
        moves. Names never seen before are looked up first, LIVE_LOOKUPS a round, and kept in symbols.json. Only in
        regular hours on real-time data, with today's watchlist and the watch tier on, and not while quitting -
        otherwise nothing is asked and the names held are let go. Returns the names held now."""
        cfg = self.settings.config
        now = (now or clock.now_ny()).astimezone(clock.NY)
        n, wl = int(cfg.scanner.live_scan or 0), self.scanner.watchlist
        if not (n > 0 and int(cfg.execution.stream_watch or 0) > 0 and self.md.attached and not self.md.delayed
                and not self.md.refused and not self.quit_state and clock.is_market_open(now)
                and wl is not None and wl.session == now.date()):
            if self.scanner.live_names:
                self.scanner.set_live_names([])
                self._stream_wake.set()
            return []
        if self._live_session != now.date():
            self._live_session, self._live_thin = now.date(), set()     # a new session's volume is judged afresh
        scans = []
        for code in self.LIVE_SCAN_CODES:
            if self._stop.is_set():
                return list(self.scanner.live_names)
            scans.append(self.md.market_scan(code))
        if not any(scans):
            # in regular hours IBKR always has movers: nothing at all is the scans failing, and dropping the names
            # held would only end their streams until the next round brings them back
            return list(self.scanner.live_names)
        found = list(dict.fromkeys(s for rank in itertools.zip_longest(*scans) for s in rank if s))
        master = self.scanner.symbols
        unknown = master.unknown(found)[:self.LIVE_LOOKUPS]
        if unknown:
            try:
                master.record(self.md.source.contract_details_many(unknown))
            except Exception as e:  # noqa: BLE001 - the names already known still count; the rest wait a round
                log.debug("live scan: contract details unavailable: %s", e)
        hot, thin, sectors = set(wl.hot_symbols()), set(self._live_thin), self.scanner.filters.sectors
        market = self.md.cached_intraday(BENCHMARK)   # its sessions are the market's: a closure leaves no bars
        names: List[str] = []
        for symbol in master.tradable(found):
            if len(names) >= n:
                break
            if (symbol not in hot and symbol not in thin and sector_allowed(master.sector(symbol), sectors)
                    and (daily := self.md.daily_frame(symbol)) is not None
                    and prev_close_known(daily, self.md.cached_intraday(symbol), now.date(), market)):
                names.append(symbol)
        before = list(self.scanner.live_names)
        if names != before:
            self.scanner.set_live_names(names)
            moved = [f"+{s}" for s in names if s not in before] + [f"-{s}" for s in before if s not in names]
            if moved:
                log.info("live scan: %s", " ".join(moved))
            self._stream_wake.set()                  # the streams follow the watch tier
        return names

    def _thin_live_names(self, result: ScanResult) -> List[str]:
        """After a candle-close check: the live-scan names it read whose dollar volume today is short of the
        morning's liquidity floor (scanner.prefilter's min_dollar_volume, 5,000,000 when unset) pro rata for the
        time of day - max(30, minutes since the open) of 390 - are left out from the live scan's next round, for
        the rest of the session: judged on today's volume, as the morning's ranking judges 20 sessions'. Sizing's
        cap on the median daily volume (risk.max_adv_pct) still limits any order on them. Returns those names."""
        live = set(self.scanner.live_names)
        if not live:
            return []
        least = self.settings.config.scanner.prefilter.get("min_dollar_volume")
        floor = float(5_000_000 if least is None else least) * max(30.0, clock.minutes_since_open()) / 390.0
        stats = self.scanner.live_stats
        thin = [s for s in result.symbols if s in live and s in stats and stats[s][1] < floor]
        if thin:
            self._live_thin.update(thin)
            log.debug("live scan: %s too thin today (under $%.0f so far) - left out from the next round",
                      ", ".join(thin), floor)
        return thin

    # ------------------------------------------------------------------ #
    #  Scans                                                             #
    # ------------------------------------------------------------------ #
    def _due_scan(self) -> Optional[str]:
        """full | gappers | close | cycle | wide | fast | plays | None - see scanner/schedule.py."""
        if self.quit_state:
            return None
        with self._scan_lock:
            requested, self._scan_request = self._scan_request, None
        if requested:
            return requested
        mono = time.monotonic()
        if mono < self._scan_retry_at:
            return None
        now = clock.now_ny()
        wl = self.scanner.watchlist
        if schedule.full_scan_due(now, self.scan_settings, wl.session if wl else None, wl is not None):
            return "full"
        if wl is not None and schedule.gap_check_due(now, self.scan_settings, wl.session, self._gappers_session):
            return "gappers"
        if wl is None or not clock.is_market_open(now):
            return None
        due, waiting = self._close_check_due(mono)
        if due:
            return "close"
        # a candle-close check (or its second ask) starts within seconds (waiting): it stands in for the fast cycle,
        # and the quick re-check waits for it rather than hold it up
        if mono - self._last_cycle_at >= self.scan_settings.cycle_minutes * 60:
            return "cycle"
        if self.scan_settings.wide_on and mono - self._last_wide_at >= self.scan_settings.wide_minutes * 60:
            return "wide"
        if (not waiting and self._autopilot_day_active()
                and mono - self._last_fast_at >= self.settings.config.scanner.fast_cycle_seconds):
            return "fast"
        if not waiting and self._plays_due(mono):
            return "plays"
        return None

    def _close_check_due(self, mono: float) -> Tuple[bool, bool]:
        """(the candle-close or early-mover check _on_minute queued is due now, a 5-minute close's check is queued
        at all) - for _due_scan and the wide scan's pauses (_between_wide_chunks)."""
        with self._close_lock:
            close_due, movers = self._close_due, bool(self._movers_due)
        # the early movers wait for a 5-minute close queued behind them: it covers them, and run now it would read
        # IBKR's bars before scanner.close_grace_s has let IBKR finish them (a close's second ask takes them along)
        due = (close_due is not None and mono >= close_due[1]) or (close_due is None and movers)
        return due, close_due is not None

    def _plays_due(self, mono: float) -> bool:
        """The quick re-check of the plays on the board is due (scanner.plays_refresh_seconds, 0 = off)."""
        refresh = self.settings.config.scanner.plays_refresh_seconds
        return bool(refresh and mono - self._last_plays_at >= refresh and self._board_symbols())

    def _between_wide_chunks(self) -> None:
        """Scanner.run_wide's pause between two chunks, on the scan thread the wide scan holds: a candle-close or
        early-mover check that came due runs now, else the quick re-check of the plays if it is due - each ends in
        Autopilot's pass, so a sweep of minutes holds up neither the check (CLOSE_STALE_S would drop it) nor an
        entry. Only those light checks run here: never a cycle, a full scan or another wide scan, and a scan asked
        for waits for the sweep to end. A failure is logged and the sweep goes on."""
        if self.quit_state or not clock.is_market_open():
            return
        mono = time.monotonic()
        due, waiting = self._close_check_due(mono)
        kind = "close" if due else "plays" if not waiting and self._plays_due(mono) else None
        if kind is None:
            return
        try:
            self._run_scan(kind)
        except Exception:  # noqa: BLE001 - the check's failure, not the sweep's
            log.exception("the %s between the wide scan's chunks failed",
                          "candle-close check" if kind == "close" else "quick re-check")

    def _settings_changed(self) -> None:
        """Called by everything that changes a setting while the app runs - the day/swing split, the
        trading capital, the filters, the strategies, Autopilot's own settings, where orders go, a new
        replay. Autopilot reads every setting afresh on each pass, so its *decisions* already follow;
        this makes the rest follow at once: plays it had refused for the day are handed back, the plays
        are sized again, the dashboard gets the plays (with Autopilot's verdict on each) and Autopilot's
        state, and the quick re-check of the board is pulled forward so the next pass isn't up to a
        cycle away. It enters nothing itself: entries stay on the scan thread, in a scan's own pass -
        a web thread placing orders would race it."""
        self.autopilot.settings_changed()
        self._risk_pct_for = None                          # the half-Kelly shares follow Autopilot's terms
        self._size_plays([p for p in self.board.plays.values() if p.status not in _ACTED_ON])
        self._publish_plays()
        self.autopilot.publish_status()
        self._last_plays_at = float("-inf")
        self._scan_wake.set()

    def _queue_scan(self, kind: str) -> None:
        with self._scan_lock:
            if self._scan_request != "full":           # a queued full scan covers a cycle too
                self._scan_request = kind
        self._scan_wake.set()

    def _run_scan(self, kind: str) -> Optional[ScanResult]:
        """Run the ``kind`` of scan and put what it found on the board, then Autopilot's pass. Returns the result -
        None when it ran nothing or failed, or for the gap check."""
        quick = kind == "plays"                         # the quick re-check of the plays on the board
        # ...and the candle-close check are light: seconds matter, so no lead-in, and a failure is only logged
        light = quick or kind == "close"
        if not light:
            self._scan_running = {"kind": kind, "started_at": clock.now_ny().isoformat()}
            self._publish("scan.started", kind=kind)
        # the candle-close check takes what the candle loop queued before anything can fail: a failure in the
        # lead-in below that left it queued would find it due again at once - the scan loop would spin on it,
        # logging, with every cycle starved behind it
        queued = self._take_close_queue() if kind == "close" else None
        try:
            if not light:
                self._refresh_account()
            self.scanner.account = self.sizing_account()
            if not light:
                self._refresh_regime()
            self.scanner.market = self.regime.context()
            self.scanner.evidence_weights = self.evidence_weights()
            self.scanner.strategy_records = self.strategy_odds()
            if kind == "full":
                result = self.scanner.run_full(self.scan_settings)
            elif kind == "gappers":
                result = self.scanner.run_gappers()
            elif kind == "wide":
                result = self.scanner.run_wide(self.scan_settings.wide_stocks, self.scan_settings.movers,
                                               between=self._between_wide_chunks, found=self._take_plays)
            elif kind == "close":
                result = self._close_check(queued)
                if result is None:
                    return                                 # nothing left to check
            elif quick:
                result = self.scanner.run_plays(self._board_symbols())
            else:
                result = self.scanner.run_cycle(fast=kind == "fast")
        except NoDataSource as e:
            if quick:
                self._last_plays_at = time.monotonic()
            elif kind == "close":
                log.warning("the candle-close check failed: %s", e)
            else:
                self._scan_failed(kind, str(e))
            return
        except Exception as e:  # noqa: BLE001
            if quick:
                log.debug("quick re-check of the plays failed", exc_info=True)
                self._last_plays_at = time.monotonic()
            elif kind == "close":                        # no back-off: the fast cycle and the next close go on
                log.warning("the candle-close check failed: %s", e)
            else:
                if self.md.connected:                    # with the Gateway away the reason says it all
                    log.exception("%s scan failed", kind)
                self._scan_failed(kind, f"The {kind} scan failed: {e}")
            return
        finally:
            if not light:
                self._scan_running = None

        mono = time.monotonic()
        if quick:
            self._last_plays_at = mono
        elif kind == "close":
            # a check at a 5-minute close that read at least half the stocks it asked stood in for the fast cycle:
            # the next one comes fast_cycle_seconds on. One that found most new bars not printed yet leaves the
            # fast cycle due. An early-mover check covered a few stocks only, so it moves no timer
            ran = self._close_ran
            if ran is not None and ran["boundary"] is not None and 2 * len(result.symbols) >= ran["asked"]:
                self._last_fast_at = mono
        else:
            self._scan_retry_at = 0.0
            if kind == "full":
                self._last_cycle_at = float("-inf")     # in the session, a cycle follows straight away
                try:
                    self._replay_after_full_scan()
                except Exception:  # noqa: BLE001 - the Gateway can drop between its checks; the scan goes on
                    log.exception("the day's replay couldn't be started")
            else:
                self._last_fast_at = mono
                if kind == "cycle":
                    self._last_cycle_at = mono
                elif kind == "wide":                     # it covered the hot list and buffers too
                    self._last_wide_at = self._last_cycle_at = mono
                    self._last_wide_done = clock.now_ny()
        if kind == "gappers":                    # it moves names between the lists; the plays are untouched
            wl = self.scanner.watchlist
            self._gappers_session = wl.session if wl else None
            self._last_scans[kind] = result.summary()
            self._day_changed()
            self._publish("watchlist.updated", **self.watchlist_state())
            return
        # a wide scan's plays are on the board and in the log already, each chunk's since it was worked out
        changes = [] if kind == "wide" else self._put_on_board(result, everything=kind == "full", confirm=not quick)
        self._last_scans[kind] = result.summary()
        self._day_changed()
        if not quick:
            self._save_scan(result, [] if kind == "wide" else result.plays)
        if not light:                                      # the light checks make no watchlist decision
            self._publish("watchlist.updated", **self.watchlist_state())
        if not self.quit_state and not self._stop.is_set():
            try:
                self.autopilot.consider(self.board.plays)
            except Exception:  # noqa: BLE001
                log.exception("autopilot pass failed")
        self._publish_plays()                              # after the pass: each play carries Autopilot's verdict on it
        if kind == "close":
            self._log_close_check(result, changes)
            self._thin_live_names(result)
        self._note_changes(changes)
        return result

    def _put_on_board(self, result: ScanResult, everything: bool = False, confirm: bool = True) -> List[Any]:
        """Size and score a scan's plays and put them on the board, for the stocks it read (``everything``: for all).
        Returns what was added and removed."""
        self._size_plays(result.plays)
        # the cycles don't re-check valuation setups, so those stay. A quick re-check isn't a scan confirming
        # a setup - but with confirm_on_new_candle a day play counts candles, not scans, and a newer candle
        # counts whichever scan read it. A day play reaching Autopilot's confirmations is stamped confirmed:
        # the review follows a play not taken from then
        self._score_plays(result.plays)
        return self.board.replace(result.plays, None if everything else result.symbols,
                                  keep=lambda p: p.kind.value == "FUNDAMENTAL", confirm=confirm,
                                  new_candle=self.autopilot.confirm_on_new_candle,
                                  min_confirmations=self.autopilot.min_confirmations)

    def _take_plays(self, part: ScanResult) -> None:
        """One chunk of a wide scan is worked out (Scanner.run_wide): its plays go on the board now, not when the sweep
        ends minutes later, and it is on record as a scan of its own, so the review knows from when they were on
        offer. The light checks between the chunks re-check them like any other, and end in Autopilot's pass."""
        changes = self._put_on_board(part)
        self._save_scan(part, part.plays)
        self._publish_plays()
        self._note_changes(changes)

    def _save_scan(self, result: ScanResult, plays: List[Play]) -> None:
        try:
            self.repo.record_scan(result, keep_rejected=self.settings.config.database.record_rejected_plays,
                                  plays=[p for p in plays if self.board.holds(p)])   # not the setups already acted on
        except Exception:  # noqa: BLE001
            log.exception("could not save the scan")

    def _take_close_queue(self) -> Tuple[Optional[dt.datetime], Dict[str, dt.datetime], Dict[str, str],
                                         Optional[List[str]]]:
        """Take what the candle loop queued (_on_minute): the 5-minute close once it is due - with the stocks it
        is for when it is a close's second ask, None for the whole tier - and the early movers with why. A close
        not due yet stays queued, and the movers with it - it covers them, and IBKR is still finishing its bar
        (scanner.close_grace_s); the scan loop wakes for it when it is due."""
        with self._close_lock:
            due = self._close_due
            if due is not None and time.monotonic() < due[1]:
                return None, {}, {}, None
            movers, why, only = self._movers_due, self._mover_why, self._close_only
            self._close_due, self._movers_due, self._mover_why, self._close_only = None, {}, {}, None
        return (due[0] if due is not None else None), movers, why, (only if due is not None else None)

    def _close_check(self, queued: Optional[Tuple[Optional[dt.datetime], Dict[str, dt.datetime], Dict[str, str],
                                                  Optional[List[str]]]] = None) -> Optional[ScanResult]:
        """The check the candle loop queued (_on_minute), on the scan thread - ``queued`` as _take_close_queue
        took it (taken here when not given): at a 5-minute close the whole watch tier, else the early movers still
        in it, on IBKR's newest 5-minute bars (Scanner.run_close). The stocks whose new bar a close's check didn't
        find are queued for a second ask CLOSE_RETRY_S after it read - once: that ask leaves the rest to the fast
        cycle and the next close. A check that couldn't start within CLOSE_STALE_S of its close is dropped, and no
        stock is asked twice within CLOSE_ASK_GAP_S. None when nothing is left to check."""
        boundary, movers, why, only = queued if queued is not None else self._take_close_queue()
        now = clock.now_ny()
        if boundary is not None and (now - boundary).total_seconds() > self.CLOSE_STALE_S:
            log.debug("the %s ET candle-close check%s is dropped: it couldn't start until %.0f s after the close",
                      boundary.strftime("%H:%M"), "'s second ask" if only is not None else "",
                      (now - boundary).total_seconds())
            boundary = only = None
        movers = {s: m for s, m in movers.items() if (now - m).total_seconds() <= self.CLOSE_STALE_S}
        watch = self.scanner.watch_symbols(int(self.settings.config.execution.stream_watch or 0))
        if boundary is not None:
            # a second ask is for the stocks still in the tier - and any early mover that waited behind it
            again = None if only is None else set(only) | set(movers)
            symbols, since = [s for s in watch if again is None or s in again], boundary
        else:
            tier = set(watch)
            symbols = [s for s in movers if s in tier]
            since = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
        mono = time.monotonic()
        self._close_asked = {s: t for s, t in self._close_asked.items() if mono - t < 60.0}    # long past IBKR's 15 s
        symbols = [s for s in symbols if mono - self._close_asked.get(s, float("-inf")) >= self.CLOSE_ASK_GAP_S]
        if not symbols:
            return None
        self._close_asked.update(dict.fromkeys(symbols, mono))
        self._close_ran = {"boundary": boundary, "asked": len(symbols), "again": only is not None,
                           "minute": max((movers[s] for s in symbols if s in movers), default=since),
                           "why": {s: why[s] for s in symbols if s in why}}
        result = self.scanner.run_close(symbols, since)
        if boundary is not None and only is None:
            # IBKR prints some stocks' new bars later than others: those are asked once more, past its 15 s rule
            read = set(result.symbols)
            late = [s for s in symbols if s not in read]
            with self._close_lock:
                if late and self._close_due is None:       # a newer close queued meanwhile covers them
                    self._close_due, self._close_only = (boundary, time.monotonic() + self.CLOSE_RETRY_S), late
        return result

    def _log_close_check(self, result: ScanResult, changes: List[Any]) -> None:
        """The check's one INFO line: what it read and found, and how long after the close its plays were out."""
        ran = self._close_ran or {}
        now = clock.now_ny()
        n, new = len(result.plays), sum(c.kind == "added" for c in changes)
        plays = f"{n} play{'' if n == 1 else 's'}"
        boundary = ran.get("boundary")
        if boundary is not None:
            log.info("close check %s ET%s: %d of %d stocks read, %s (%d new) - published %.1f s after the candle "
                     "closed (candles %.1f s, setups %.1f s)", boundary.strftime("%H:%M"),
                     " (second ask)" if ran.get("again") else "", len(result.symbols),
                     ran.get("asked", 0), plays, new, (now - boundary).total_seconds(),
                     result.timings.get("intraday_candles", 0.0), result.timings.get("setups", 0.0))
            return
        minute, asked = ran.get("minute") or now, int(ran.get("asked", 0))
        why = "; ".join(f"{s}: {w}" for s, w in (ran.get("why") or {}).items())
        log.info("early-mover check %s ET (%s): %d stock%s, %s - published %.1f s after the minute closed",
                 minute.strftime("%H:%M"), why, asked, "" if asked == 1 else "s", plays,
                 (now - minute).total_seconds())

    def _replay_after_full_scan(self) -> None:
        """The morning's full scan has just built today's watchlist - replay the strategies on it now
        (replay.daily). It is the one moment in the day when that is free: the watchlist is fresh, the
        market is still an hour off, and the replay wants the Gateway for the candles it downloads.
        Once a session, never while one is already running, and never while quitting. A failure is the
        replay's own to report - it only ever refreshes records, and nothing waits on it."""
        if not bool(getattr(self.settings.config.replay, "daily", False)) or self.quit_state:
            return
        session = clock.session_date()
        if self._replay_session == session or self.replay.running:
            return
        if clock.is_market_open():
            # the morning scan is an hour before the open, which is the point of doing it then. A full scan
            # during the session (a fresh start, a widened filter) must not hand the replay's downloads the
            # Gateway while the cycles need it - it waits for the next morning.
            return
        out = self.start_replay()
        if out.get("ok"):
            self._replay_session = session              # done for today - a restart won't start it again
            self._day_changed()
            log.info("the day's replay started by itself after the full scan: %s", out.get("note", ""))
        else:
            # not marked done: the next full scan before the open (a restart, say) tries again
            log.warning("the day's replay didn't start: %s", out.get("reason", ""))
        self._publish("replay.started", auto=True, **{k: out[k] for k in ("ok", "note", "reason") if k in out})

    def _scan_failed(self, kind: str, reason: str) -> None:
        self._scan_retry_at = time.monotonic() + self.SCAN_RETRY_S
        SKIPPED.warning("%s scan skipped: %s", kind, reason)
        self._publish("scan.failed", kind=kind, reason=reason)

    def request_scan(self, kind: str = "cycle") -> Dict[str, Any]:
        locked = self._locked()
        if locked:
            return {"ok": False, "reason": locked}
        if kind not in ("full", "cycle", "gappers", "wide"):
            return {"ok": False, "reason": "scan must be 'full', 'cycle', 'gappers' or 'wide'"}
        if kind != "full" and self.scanner.watchlist is None:
            kind = "full"
        self._queue_scan(kind)
        note = {"full": "Full scan queued: every US stock gets ranked and today's hot list and sector buffers are rebuilt.",
                "cycle": "Rescanning the hot list and the next buffer names.",
                "gappers": "Reading the hot list and buffer names' pre-market candles: the stocks gapping on volume "
                           "join the hot list.",
                "wide": "Wide scan queued: every liquid stock's 5-minute candles, one request each - it takes a few "
                        "minutes, and the setups run on all of them."}[kind]
        running = self._scan_running
        if running:
            note += f" It starts once the {running['kind']} scan that's running finishes."
        return {"ok": True, "kind": kind, "note": note}

    def scan_status(self) -> Dict[str, Any]:
        wl = self.scanner.watchlist
        session = wl.session if wl else None
        cycles = [s for s in (self._last_scans.get("cycle"), self._last_scans.get("fast")) if s]
        return {
            "settings": self.scan_settings.as_dict(),
            "limits": {k: list(v) for k, v in ScanSettings.LIMITS.items()},
            "full_scan_window": [schedule.EARLIEST_FULL_SCAN.strftime("%H:%M"),
                                 schedule.LATEST_FULL_SCAN.strftime("%H:%M")],
            "gap_check_window": [schedule.EARLIEST_GAP_CHECK.strftime("%H:%M"),
                                 schedule.LATEST_GAP_CHECK.strftime("%H:%M")],
            "running": self._scan_running,
            "last_full": self._last_scans.get("full"),
            "last_gappers": self._last_scans.get("gappers"),
            "last_wide": self._last_scans.get("wide"),
            "wide_minimum_minutes": ScanSettings.WIDE_MIN_MINUTES,
            "last_cycle": max(cycles, key=lambda s: s["started_at"]) if cycles else None,
            "watchlist_session": session.isoformat() if session else None,
            "next_full_scan": schedule.next_full_scan_at(clock.now_ny(), self.scan_settings, session).isoformat(),
            "fast": self._autopilot_day_active(),
            "fast_cycle_seconds": self.settings.config.scanner.fast_cycle_seconds,
        }

    def set_scan_settings(self, **changes: Any) -> Dict[str, Any]:
        locked = self._locked()
        if locked:
            return {"ok": False, "reason": locked}
        try:
            new = self.scan_settings.changed(**changes)
        except (TypeError, ValueError, OverflowError) as e:            # an infinite number overflows
            return {"ok": False, "reason": str(e)}
        old = self.scan_settings
        if new == old:
            return {"ok": True, "scan": self.scan_status(), "note": "No change."}
        self.scan_settings = new
        self._save_runtime()
        notes = []
        if new.premarket_time != old.premarket_time:
            notes.append(f"The full scan now runs at {new.premarket_time} ET.")
        if new.gapper_time != old.gapper_time:
            notes.append(f"The pre-open gap check now runs at {new.gapper_time} ET.")
        if new.cycle_minutes != old.cycle_minutes:
            notes.append(f"The hot list and buffers are rescanned every {new.cycle_minutes} minutes.")
        if (new.movers, new.yesterday_movers) != (old.movers, old.yesterday_movers):
            parts = ([f"today's {new.movers} biggest movers after each wide scan"] if new.movers else []) + (
                [f"yesterday's {new.yesterday_movers} from the full scan"] if new.yesterday_movers else [])
            notes.append("Hot-list slots for " + " and ".join(parts) + "." if parts
                         else "Movers no longer hold hot-list slots of their own.")
        if (new.wide_minutes, new.wide_stocks) != (old.wide_minutes, old.wide_stocks):
            which = f"the hottest {new.wide_stocks:,}" if new.wide_stocks else "every liquid stock"
            notes.append(f"The wide scan is off." if not new.wide_on
                         else f"The wide scan reads {which} every {new.wide_minutes} minutes.")
        if (new.hot_list_size, new.sector_queue_size) != (old.hot_list_size, old.sector_queue_size):
            notes.append("List sizes apply from the next full scan - Run full scan now rebuilds today's lists.")
        state = self.scan_status()
        self._publish("settings.updated", scan=state)
        return {"ok": True, "scan": state, "note": " ".join(notes)}

    def watchlist_state(self) -> Dict[str, Any]:
        return {"watchlist": self.scanner.watchlist_state(), "scan": self.scan_status()}

    def _publish_plays(self) -> None:
        records: Dict[str, Dict[str, Any]] = {}                # each setup's record read once for the board
        rows = [self._slim(self._decorate(p, records)) for p in self.board.ranked()[:self.BOARD_ROWS]]
        self._publish("plays.updated", plays=rows)
        # the plays Autopilot would take - its badge's reading: on offer, passing its checks, not tried yet -
        # stream ahead of the rest, so an entry it sends is priced off the stream
        self._ap_candidates = tuple(dict.fromkeys(
            r["symbol"] for r in rows
            if r.get("status") == PlayStatus.PROPOSED.value and (ap := r.get("autopilot") or {}).get("eligible")
            and not ap.get("acted")))
        self._stream_wake.set()                                 # the streams follow the new ranking

    #: stocks the quick re-check looks at, best plays first
    PLAYS_REFRESH_MAX = 25
    #: a setup that flickers in and out isn't announced again for this long
    NOTE_QUIET_S = 600.0

    def _board_symbols(self) -> List[str]:
        """The stocks whose plays are still on offer, best first."""
        offered = (p.symbol for p in self.board.ranked() if p.status is PlayStatus.PROPOSED)
        return list(dict.fromkeys(offered))[:self.PLAYS_REFRESH_MAX]

    def _note_changes(self, changes: List[Any]) -> None:
        """While Autopilot is on, tell the dashboard why plays joined or left the board, and
        what Autopilot makes of a new one."""
        if not changes or not self.autopilot.enabled:
            return
        mono, notes = time.monotonic(), []
        for i, c in enumerate(changes):
            p = c.play
            key = (c.kind, p.symbol, p.strategy, p.side.value, p.timeframe.value)
            if mono - self._noted.get(key, float("-inf")) < self.NOTE_QUIET_S:
                continue
            self._noted[key] = mono
            note = {"id": f"note_{time.time_ns()}_{i}", "at": clock.now_ny().isoformat(), "kind": c.kind,
                    "play_id": p.id, "symbol": p.symbol, "side": p.side.value, "strategy": p.strategy,
                    "timeframe": p.timeframe.value, "why": c.why}
            if c.kind == "added":
                try:
                    note["autopilot"] = self.autopilot.verdict(p)
                except Exception:  # noqa: BLE001
                    log.debug("autopilot verdict failed", exc_info=True)
            notes.append(note)
        self._noted = {k: t for k, t in self._noted.items() if mono - t < self.NOTE_QUIET_S}
        if notes:
            self._publish("plays.changes", notes=notes)

    def play_chart(self, play_id: str) -> Dict[str, Any]:
        """Candles and the ways out of a play on the board (see engine/chart.py)."""
        p = self.board.get(play_id)
        if p is None:
            return {"ok": False, "reason": "That play is no longer on the board."}
        frame, intraday = None, p.timeframe is Timeframe.INTRADAY
        if intraday and self.md.attached:
            try:
                frame = self.md.intraday([p.symbol], self.scanner.con_ids([p.symbol])).get(p.symbol)
            except Exception:  # noqa: BLE001
                log.debug("chart candles for %s failed", p.symbol, exc_info=True)
        if frame is None or not len(frame):
            frame, intraday = self.md.daily_frame(p.symbol), False
        return chart_payload(p, frame, intraday, self.settings.config.exit_manager)

    def trade_chart(self, trade_id: str) -> Dict[str, Any]:
        """The chart behind a trade record - GET /api/trades/{id}/chart: the candles from the session
        before its entry, its levels and marks, and how it stands (see engine/chart.py). The 5-minute
        candles are the scans' cached ones while those cover the trade, else one request of its own kept
        a minute; a trade past the intraday window, open or closed, shows the daily candles on hand."""
        rec = self.repo.trade_record(trade_id)
        if rec is None:
            return {"ok": False, "reason": "That trade record is gone."}
        t = rec["trade"]
        sym, sessions = t["symbol"], trade_sessions(t, clock.session_date())
        intraday = sessions <= INTRADAY_MAX_SESSIONS
        if intraday and not self.md.attached:
            return {"ok": False, "reason": "IB Gateway isn't connected, so there are no candles."}
        frame = None
        if intraday:
            span = candle_request(sessions)
            try:
                frame = (self._trade_bars_for(trade_id, sym, span) if span
                         else self.md.intraday([sym], self.scanner.con_ids([sym])).get(sym))
            except Exception:  # noqa: BLE001
                log.debug("chart candles for %s failed", sym, exc_info=True)
            if frame is not None and len(frame):
                frame = since_session_before(frame, t)
        if frame is None or not len(frame):
            frame, intraday = self.md.daily_frame(sym), False
        mark = self._trade_mark(sym) if t["status"] == "OPEN" else None
        return trade_chart_payload(rec, frame, intraday, self.settings.config.exit_manager, mark)

    def _trade_bars_for(self, trade_id: str, symbol: str, span: str) -> Optional[Any]:
        """A trade's own 5-minute candles over ``span`` (an IBKR duration) - a hold too long for the scans'
        cached window - kept TRADE_CANDLES_TTL_S, so repeated clicks on its record don't each reach IBKR."""
        now = time.monotonic()
        hit = self._trade_bars.get(trade_id)
        if hit and now - hit[0] < TRADE_CANDLES_TTL_S:
            return hit[1]
        frame = self.md.source.history_many({symbol: (INTRADAY_BAR, span)}, self.scanner.con_ids([symbol]),
                                            rth=True).get(symbol)
        self._trade_bars = {k: v for k, v in self._trade_bars.items() if now - v[0] < TRADE_CANDLES_TTL_S}
        self._trade_bars[trade_id] = (now, frame)
        return frame

    def _trade_mark(self, symbol: str) -> Optional[Tuple[float, Optional[str]]]:
        """The price the blotter shows a position at, and when it's from: the app's own when fresh
        (_marks), else the broker's mark, else the newest price the app holds at all."""
        mark = self._marks().get(symbol)
        if mark:
            return mark
        pos = self._account.position(symbol) if self._account else None
        if pos is not None and pos.market_price:
            return (float(pos.market_price), None)
        seen = self.md.last_seen(symbol)
        return (round(seen[0], 4), seen[1].isoformat()) if seen else None

    # ------------------------------------------------------------------ #
    #  Account, arming, broker vs database                              #
    # ------------------------------------------------------------------ #
    #: how often a failing account read is worth a warning in the log
    ACCOUNT_WARN_S = 300.0

    def _refresh_account(self) -> bool:
        """Read the account; when the broker can't answer, keep the last snapshot - it then reads as
        stale, so nothing is deleted or closed on its say-so until a fresh one arrives. An answer that comes once
        orders go to another broker is the account's before, and is let go."""
        broker = self._broker
        try:
            if broker:
                account = broker.get_account()
                if broker is not self._broker:
                    return False
                self._account, self._account_broker = account, broker
                self._account_at = time.monotonic()
                if self._arm_waits:
                    self._check_arm()
                return True
        except Exception as e:  # noqa: BLE001
            now = time.monotonic()
            if now - self._account_warned_at >= self.ACCOUNT_WARN_S:
                self._account_warned_at = now
                log.warning("the account couldn't be read - keeping the last snapshot (%.0f s old): %s",
                            now - self._account_at if self._account_at > 0 else 0.0, e)
            else:
                log.debug("get_account failed: %s", e)
        return False

    def account_is_current(self) -> bool:
        """Whether the account snapshot is of the account orders go to now. From a switch until the new account has
        been read it is the one before's: another equity, and other positions."""
        return self._account_broker in (None, self._broker)

    def _check_arm(self) -> None:
        self._arm_waits = False
        if self.mode == "paper":
            self._armed = True                         # paper has no equity floor
            return
        acc = self._account if self.account_is_current() else None      # another account's equity isn't this one's
        floor = self.settings.config.account.min_start_equity
        self._armed, self._arm_waits = bool(acc and acc.equity >= floor), acc is None
        if acc and not self._armed:
            self._publish("engine.disarmed",
                        reason=(f"no {acc.base_currency}->USD exchange rate yet" if not acc.usd_per_base
                                else f"equity ${acc.equity:,.0f} < ${floor:,.0f} live floor"))

    def _reconcile_open_trades(self, force: bool = False) -> List[Dict[str, Any]]:
        """Delete OPEN trade records whose position no longer exists at the broker
        that holds it, report positions of a different size than their records
        add up to, and shares no record explains (see reconcile.py for when an
        answer is trusted). Records opened in another account than the one
        connected now are left as they are (_other_account)."""
        broker, venue, acc = self._broker, self._venue, self._account
        if broker is None or not broker.is_connected or acc is None or self.executor is None:
            return []
        now = time.monotonic()
        account_age_s, connection_age_s = now - self._account_at, now - self._connected_at()
        at_venue = [t for t in self._open_trades() if (t.get("broker") or "paper") == venue]
        held = {p.symbol: float(p.quantity) for p in acc.positions if abs(p.quantity) > 1e-9}
        self._note_accounts(at_venue, held, acc)
        away = [t for t in at_venue if t.get("other_account")]
        self._log_other_account(away)
        # this account says nothing about a position opened in another one: that it isn't here is no sign it is gone. A
        # record from before the account was kept is taken for this one's - unless others here are another account's:
        # then its shares may be there with theirs, and it waits as they do (nor does a quit wait for it: _held_here)
        mine = [t for t in at_venue if not t.get("other_account") and (t.get("account") or not away)]
        gone = self.position_check.gone(
            venue, mine, held=set(held), busy=self.executor.pending_exit_trade_ids(),
            account_age_s=account_age_s, connection_age_s=connection_age_s, force=force)
        closed, removed = self._settle_gone(gone, force)
        if closed:
            log.warning("closed %d record(s) whose position is gone from %s: %s", len(closed), venue,
                        ", ".join(f"{c['symbol']} at {c['exit_price']} ({c['reason']})" for c in closed))
        if removed:                                      # each said, with why, as it was deleted (_settle_gone)
            self._publish("trades.removed", trades=removed, venue=venue, venue_label=venue_label(venue))

        removed_ids = {r["id"] for r in removed} | {c["id"] for c in closed}
        if account_age_s <= self.position_check.FRESH_ACCOUNT_S and connection_age_s >= self.position_check.SETTLE_S:
            self._settle_short([t for t in mine if t["id"] not in removed_ids], held)
        # an entry that filled whose booking the database keeps refusing is no order in flight here: its shares are
        # held for good, with no record and no stop until the booking takes, and these checks must see them
        flying = self.executor.symbols_in_flight(unbooked=False)
        # what a resting target or stop has sold while it works on has left the account, and comes off its record when
        # the order is done: no difference between the two
        counted = [{**t, "quantity": abs(float(t["quantity"] or 0.0)) - (self.executor.resting_filled(t["id"]) or 0.0)}
                   for t in mine if t["id"] not in removed_ids]
        new = self.position_check.share_counts(
            venue, venue_label(venue), counted, held=held, in_flight=flying,
            account_age_s=account_age_s, connection_age_s=connection_age_s)
        for m in new:
            log.warning("share counts disagree: %s", m["note"])
        if new:
            self._publish("positions.mismatch", mismatches=new)
        # shares no record explains - none at all, or the other way round - once they have stayed so a couple of
        # minutes of the regular session: said, never unwound (the shares' Exit in Open positions is the operator's)
        drift = self.position_check.drift(
            venue, venue_label(venue), [t for t in mine if t["id"] not in removed_ids], held=held,
            in_flight=flying, regular=clock.current_session() is clock.Session.REGULAR,
            account_age_s=account_age_s, connection_age_s=connection_age_s)
        for d in drift:
            log.warning("shares the records don't explain: %s", d["note"])
        if drift:
            self._publish("positions.drift", alerts=drift, urgent=any(d["urgent"] for d in drift))
        return closed + removed

    def _connected_at(self) -> float:
        """When (monotonic) the broker orders go to was connected. The adapter reconnects by itself (the Gateway's
        nightly restart): whichever came last counts."""
        return max(self._broker_since, float(getattr(self._broker, "connected_since", 0.0) or 0.0))

    def _seen_not_held(self, t: Mapping[str, Any]) -> bool:
        """Whether the account connected now is known not to hold the shares of ``t``, the way round they are on record:
        by an account read made once the connection had been up long enough to have reported every position."""
        if self._account is None or self._account_at - self._connected_at() < self.position_check.SETTLE_S:
            return False                                # not known is not "not held"
        pos = self._account.position(t["symbol"])
        return pos is None or pos.quantity * (1.0 if t["side"] == "LONG" else -1.0) <= 0

    def _note_accounts(self, trades: List[Mapping[str, Any]], held: Mapping[str, float], acc: Account) -> None:
        """Put the connected account on the open records of this venue that have none yet - from before it was kept -
        once it is seen to hold their shares, the same way round. Only from an account read of that very account: just
        after a reconnect the last snapshot may still be the one before's."""
        unknown = [t["id"] for t in trades if not t.get("account")
                   and held.get(t["symbol"], 0.0) * (1.0 if t["side"] == "LONG" else -1.0) > 0]
        if not unknown or acc.account_id != self.repo.accounts.get(self._venue):
            return
        try:
            self.repo.note_account(unknown, self._venue)
        except Exception:  # noqa: BLE001 - the database busy, say: noted on a later check
            log.debug("the account of %d open record(s) couldn't be saved", len(unknown), exc_info=True)

    def _log_other_account(self, away: List[Mapping[str, Any]]) -> None:
        """Log the records of another account when there are new ones; the dashboard shows the note while there are any
        (snapshot's ``other_account``)."""
        ids = frozenset(t["id"] for t in away)
        if ids - self._away_logged:
            log.warning("another IBKR account is connected: %s", self._other_account_note())
        self._away_logged = ids

    def _settle_gone(self, gone: List[Mapping[str, Any]],
                     force: bool = False) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Each record whose position is gone: closed at the price the broker's fills say its remaining
        shares went for (_exit_fill), so the journal, the strategy records and the sizing learn its outcome -
        with the reason the orders that sold them give (_gone_reason): "closed-outside" only when an order
        from outside the app sold some of them; one of its own exits - a quit's - is closed as what it was sent
        for, its stop as a stop. One whose fills couldn't be read is left for a later check - its exit may well
        be there, and deleted the trade would be lost.

        Shares no execution accounts for, though the fills were read fine, are closed on an estimate the record's notes
        own up to. IBKR lists only today's executions, so a position entered on an earlier day may have gone while the
        app wasn't listening - to its stop, mostly, and a deleted record would keep that loss out of every result. It
        is closed at the price its stop or target rested at (_resting_exit); when neither is what closed it, at the
        price of its last exit booked, or of its entry with none booked. When today's executions explain a part of the
        shares, the others are priced as that part - or at the target, when that is what sold them on an earlier day
        (_resting_exit too). A record is deleted, the last resort, only
        with no exit booked, and only where that can't have happened: entered today, with no sign that the broker ever
        had an order of it (_ordered), on the simulator, or after a reset of it (``force``).

        Decided and booked under the executor's lock, as _settle_short's are, and
        a trade the order sync is about to book - an exit still working, a fill of its stop or target waiting to be
        saved, or one of a stop or target this run follows - is left to it. A booking the database refuses changes
        nothing and is tried again on a later check (_booking_refused). Returns (closed, removed)."""
        closed: List[Dict[str, Any]] = []
        removed: List[Dict[str, Any]] = []
        ex = self.executor
        if ex is None:
            return closed, removed
        for t, fills, earlier, resting in self._read_gone(gone, force):
            tid, sym = t["id"], t["symbol"]
            row = {"id": tid, "symbol": sym, "side": t["side"], "quantity": t["quantity"]}
            # decided and booked under the executor's lock: the order sync books its own orders' fills, and one of its
            # bookings landing between the read of the record and the close would count those shares twice, or go
            # with a deleted record
            with ex.lock:
                if tid in ex.pending_exit_trade_ids() or ex.fill_unbooked(tid):
                    continue            # the order sync books it: an exit still working, or a fill waiting to be saved
                rec = self.repo.trade_record(tid) or {}
                now = rec.get("trade") or {}
                if now.get("status") != "OPEN":
                    continue            # booked closed meanwhile (the order sync heard its exit): nothing left
                fill = self._exit_fill(now, fills, rec)
                if fill is not None and fill["orders"] & ex.resting_order_ids(tid):
                    continue            # its stop or target this run follows filled: the order sync books it when done
                exits = [f for f in rec.get("fills") or [] if f.get("leg") == "EXIT"]
                holds = abs(float(now.get("quantity") or 0.0))
                if resting is not None and abs(holds - (fill["quantity"] if fill else 0.0) - resting["shares"]) > 1e-9:
                    continue            # some were booked since the estimate was made: made afresh on a later check
                untouched = (not exits and not float(now.get("banked_pl") or 0.0)
                             and abs(abs(float(now.get("initial_quantity") or holds)) - holds) < 1e-9)
                try:
                    if fill is None and untouched and not (earlier and _ordered(rec)):
                        if self.repo.delete_trade(tid, open_only=True):
                            log.warning("TRADE RECORD DELETED  %s (%s): its position is gone from %s and the broker's "
                                        "fills, read fine, show no exit since the entry that the record hasn't booked "
                                        "already%s", sym, tid, venue_label(self._venue),
                                        ", and nothing says the broker ever had an order of it" if earlier else "")
                            removed.append(row)
                        continue
                    basis = ", the price of its fills found"
                    if fill is None:
                        # nothing the broker reports sold these shares: they went on an earlier day
                        price = round(float(exits[-1]["price"] if exits else now["entry_price"]), 4)
                        basis = ", the price of its last exit booked" if exits else ", the price it was entered at"
                        fill = {"price": price, "quantity": 0.0, "fills": 0, "commission": 0.0, "at": None,
                                "order_id": "", "reason": "closed-outside", "orders": set()}
                        if resting is not None:
                            basis = resting["basis"]
                            fill.update({k: resting[k] for k in ("price", "reason", "at")})
                    rest, price, estimate = holds - fill["quantity"], fill["price"], fill["price"]
                    if resting is not None and fill["quantity"]:
                        estimate, basis = resting["price"], resting["basis"]
                        price = round((fill["quantity"] * price + rest * estimate) / holds, 4)
                    note = "" if rest <= 1e-9 else (
                        f"{rest:,.0f} of the shares closed have no execution at the broker (IBKR keeps only today's) - "
                        f"estimated at {estimate:.2f}{basis}")
                    reason = fill["reason"]
                    out = self.repo.close_trade(tid, price, exit_reason=reason,
                                                commission=fill["commission"], exit_time=fill["at"],
                                                broker_order_id=fill["order_id"], note=note)
                except Exception as e:  # noqa: BLE001 - the database busy, say: nothing is changed
                    self._booking_refused(tid, sym, "the deletion" if fill is None else "the close", e)
                    continue
            if out and out.get("status") == "CLOSED":
                ex.forget_open(sym, tid)
                self._candles_unread.pop(tid, None)
                if note:
                    log.warning("%s (%s) closed %s: %s", sym, tid,
                                "from the broker's fills" if fill["fills"] else "on an estimate", note)
                closed.append({**row, "exit_price": price, "fills": fill["fills"], "reason": reason,
                               "estimated": bool(note), "realized_pl": out.get("realized_pl")})
                self._publish("trade.closed", trade=out,
                              reason=("closed outside the app" if reason == "closed-outside" else reason)
                              + (", booked from the broker's fills" if fill["fills"] else "")
                              + (f" ({note})" if note else ""))
        return closed, removed

    def _read_gone(self, gone: List[Mapping[str, Any]],
                   force: bool) -> Iterator[Tuple[Mapping[str, Any], List[Any], bool, Optional[Dict[str, Any]]]]:
        """What the broker says of each record whose position is ``gone``, for _settle_gone to decide on: the record,
        the executions of its stock, whether it was entered on an earlier day than today, and the estimate for the
        shares none of them explains, when an earlier day's, not listed any more, would have to say what sold them
        (_resting_exit; None without one). A record something couldn't be read for is left out: the position check
        hands it back after its next misses, and it is read again then.

        The candles the estimates need are asked for last, in one request for all of them. One IBKR doesn't answer holds
        the check up until it times out, and the account's reads and the dashboard wait with it: that is once a check,
        however many positions are gone."""
        get = getattr(self._broker, "get_fills", None)

        def later(t: Mapping[str, Any], reading: str, e: Exception) -> None:
            log.info("%s's position is gone from %s, but its %s couldn't be read (%s) - the record %s is kept and "
                     "looked at again on a later check", t["symbol"], venue_label(self._venue), reading, e, t["id"])

        look: List[Tuple[Mapping[str, Any], List[Any], Optional[Dict[str, Any]], Dict[str, Any]]] = []
        for t in gone:
            entered, rested = _utc(t.get("entry_time")), None
            # by the calendar day, as IBKR counts its executions: on a Saturday, Friday's are gone
            earlier = (self._venue != "paper" and not force and entered is not None
                       and entered.astimezone(clock.NY).date() < clock.now_ny().date())
            reading = "fills"
            try:
                fills = list(get(t["symbol"]) or []) if callable(get) else []
                if earlier:
                    reading = "orders"
                    known = self.repo.trade_record(t["id"]) or {}
                    fill = self._exit_fill(t, fills, known)
                    if fill is None or fill["quantity"] < abs(float(t.get("quantity") or 0.0)) - 1e-9:
                        rested = self._rested(t, known, fill)
            except Exception as e:  # noqa: BLE001 - the broker couldn't say what closed it: nothing is changed
                later(t, reading, e)
                continue
            if rested is None:
                yield t, fills, earlier, None
            else:
                look.append((t, fills, fill, rested))
        candles = self._bars_since({t["id"]: (t["symbol"], rested["since"]) for t, _, _, rested in look})
        for t, fills, fill, rested in look:
            try:
                resting = self._resting_exit(t, rested, candles[t["id"]], fill)
            except _CandlesUnread as e:
                later(t, "candles", e)
                continue
            yield t, fills, True, resting

    def _rested(self, t: Mapping[str, Any], rec: Mapping[str, Any],
                fill: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """Which of a trade's own orders resting at the broker may have closed a position that went on an earlier day,
        for _resting_exit to say which did: the ``prices`` its stop and target rested at, those that may; the shares
        the target had yet to sell (``part``; 0: not known); the ones among them the candles decide between
        (``judged``); and ``since`` when those rested so, which is what the candles are needed from. The order audit
        (``rec``: the trade's Repository.trade_record) says so. One still among the working orders hasn't filled, and
        nor had one the app called off; and a target whose shares the record has booked sold no others. None when
        neither can have closed it: sold by hand in the broker's app, say. Raises when the broker can't say which
        orders are working.

        A stop sells all it is for at once. When it is known what sold the last of the shares - today's executions
        found some (``fill``: _exit_fill), or the record has booked the stop's - the stop hadn't been reached before,
        and the others can only have gone at the target: it alone is judged, from when it was placed, however the stop
        was moved since. None then without one, or when the executions found are the target's own."""
        tags = {f"{STOP_TAG}{t['id']}": "stop", f"{TARGET_TAG}{t['id']}": "target"}
        rested: Dict[str, Dict[str, Any]] = {}
        for o in rec.get("orders") or []:                                   # oldest first
            req = o.get("request")
            if not o.get("ok") or not isinstance(req, dict):
                continue
            order = tags.get(req.get("tag") or "")
            price = float(req.get("stop" if order == "stop" else "limit") or 0.0)
            if o.get("action") == "CANCEL":
                rested = {k: v for k, v in rested.items() if v["id"] != str(req.get("order_id"))}
            elif o.get("action") in ("PLACE", "MODIFY") and order and price > 0:
                rested[order] = {"id": o.get("order_id") or str(req.get("order_id") or ""), "price": price,
                                 "qty": float(req.get("qty") or 0.0), "since": _utc(o.get("ts"))}
        booked: Dict[str, float] = {}
        for f in rec.get("fills") or []:
            if f.get("leg") == "EXIT" and f.get("broker_order_id"):
                booked[f["broker_order_id"]] = booked.get(f["broker_order_id"], 0.0) + float(f.get("quantity") or 0.0)
        target = rested.get("target")
        if target and target["id"] in booked:
            target["qty"] -= booked[target["id"]]
            if target["qty"] <= 1e-9:
                del rested["target"]
        if not rested or (fill and ("target" not in rested or rested["target"]["id"] in fill["orders"])):
            return None
        working = {tags.get(getattr(o, "tag", "") or "") for o in self._broker.list_orders("WORKING")}
        prices = {k: v["price"] for k, v in rested.items() if k not in working}
        if not prices or (fill and "target" not in prices):
            return None
        judged = prices
        if "target" in prices and (fill or ("stop" in rested and rested["stop"]["id"] in booked)):
            judged = {"target": prices["target"]}
        return {"prices": prices, "judged": judged, "part": rested["target"]["qty"] if "target" in rested else 0.0,
                "since": max(v["since"] for k, v in rested.items() if judged is prices or k in judged)}

    #: how long the candles that decide between a gone position's stop and its target are waited for, from the first
    #: time they couldn't be read
    CANDLES_WAIT_S = 600.0

    def _resting_exit(self, t: Mapping[str, Any], rested: Mapping[str, Any], bars: _Bars,
                      fill: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """The order resting at the broker that most likely closed a position which went on an earlier day, for an
        estimate of its exit: the ``price`` it rested at, the exit ``reason``, ``at``, when (None: not known, booked as
        now), the ``basis`` of the price, as the record's note goes on to say it, and the ``shares`` it is for: those
        the ``fill`` found today, if any, doesn't explain. Of the orders that may have
        (``rested``: _rested) it is the one the candles since (``bars``: _bars_since) show reached first - the stop when
        one candle holds both, or none shows either: IBKR takes the other off when one fills, so that both are gone
        doesn't tell which it was.

        A target may rest for only a part of the shares, those that come off at the first of two. Reached first, it
        sold no more than its part. With the stop gone as well, that is what sold the others later: the price is both
        orders', averaged by their shares, with the stop's reason and time. With the stop still working, nothing shows
        what sold them: all are booked at the target's price, the last exit known, as closed outside the app. With a
        ``fill`` it takes the stop's place: the shares the target didn't sell are priced as it was, all of them when
        the candles don't show the target reached.

        Candles that couldn't be read don't show "neither". When both orders are gone they decide whether the trade won
        or lost, and the estimate is never made again: so their _CandlesUnread is raised, and the record is looked at
        again on a later check - for CANDLES_WAIT_S at most, after which the stop is taken, and the note says why."""
        prices, long, unread = rested["prices"], t["side"] == "LONG", ""
        shares = abs(float(t.get("quantity") or 0.0)) - (fill["quantity"] if fill else 0.0)
        # what sold the shares the target didn't: the price, its basis and the reason. None: nothing shows it
        other = ((fill["price"], "the price of its fills found", fill["reason"]) if fill else
                 (prices["stop"], "the price its stop rested at",
                  stop_exit_reason(t.get("initial_stop_price"), prices["stop"])) if "stop" in prices else None)
        if isinstance(bars, _CandlesUnread):
            if other and "target" in prices:              # (only one of them gone: that one it was)
                now = time.monotonic()
                if now - self._candles_unread.setdefault(t["id"], now) < self.CANDLES_WAIT_S:
                    raise bars
                unread = " - the candles that would say whether its target was reached first couldn't be read"
            bars = []
        order, at = _first_reached(long, rested["judged"], bars)
        if order != "target" and other:
            price, basis, reason = other
            basis = f", {basis}{unread}"
        else:
            price, basis, reason = prices["target"], ", the price its target rested at", "target"
            part = rested["part"]
            if 0 < part < shares - 1e-9:
                if other:
                    if not fill:
                        _, at = _first_reached(long, {"stop": prices["stop"]}, [b for b in bars if b[0] > at])
                    basis = (f": {part:,.0f} at {price:.2f}, the price its target rested at for that many, and "
                             f"{shares - part:,.0f} at {other[0]:.2f}, {other[1]}")
                    price, reason = (part * price + (shares - part) * other[0]) / shares, other[2]
                else:
                    basis += f" for {part:,.0f} of them - nothing shows what sold the rest"
                    reason = "closed-outside"
        return {"price": round(price, 4), "reason": reason, "at": at, "basis": basis, "shares": shares}

    def _bars_since(self, wanted: Mapping[str, Tuple[str, dt.datetime]]) -> Dict[str, _Bars]:
        """For each trade ``wanted`` (its stock, and since when), the stock's candles after that, for what its price
        reached: (when, low, high) each, oldest first - 5-minute candles, or daily ones (at the day's close) once that
        is longer ago than an intraday request goes back. Only before today: a fill of today's would be among the
        broker's executions. An empty list when IBKR has none for the stock; a _CandlesUnread in its place when it
        couldn't say - no answer in time, an error, or prices refused altogether (the login is in use elsewhere).

        All are asked for in one request, which brings each stock's once: as far back as the oldest of its trades
        needs. A younger one that the daily candles this may take are too coarse for is left unread: the next check asks
        for its own, once the older one is settled."""
        if not wanted:
            return {}
        today, out = dt.datetime.combine(clock.now_ny().date(), dt.time(), clock.NY), {}
        try:
            back = {tid: trade_sessions({"entry_time": since.isoformat()}, clock.session_date())
                    for tid, (_, since) in wanted.items()}
            oldest: Dict[str, int] = {}
            for tid, (sym, _) in wanted.items():
                oldest[sym] = max(back[tid], oldest.get(sym, 0))
            requests = {sym: (INTRADAY_BAR, f"{n + 1} D") if n <= INTRADAY_MAX_SESSIONS else ("1 day", "1 Y")
                        for sym, n in oldest.items()}
            got = self.md.source.history_many(requests, self.scanner.con_ids(list(requests)), rth=True)
            for tid, (sym, since) in wanted.items():
                frame, intraday = got.get(sym), requests[sym][0] == INTRADAY_BAR
                if intraday != (back[tid] <= INTRADAY_MAX_SESSIONS):
                    out[tid] = _CandlesUnread(f"another {sym} record's are read first")
                elif frame is not None:
                    out[tid] = [(_utc(bar.Index.to_pydatetime() + dt.timedelta(hours=0 if intraday else 16)), bar.low,
                                 bar.high) for bar in frame[(frame.index > since) & (frame.index < today)].itertuples()]
                elif sym in getattr(got, "failed", ()) or self.md.refused:
                    out[tid] = _CandlesUnread(self.md.refused or "no answer in time, or an error")
                else:
                    out[tid] = []
        except Exception as e:  # noqa: BLE001
            return dict.fromkeys(wanted, _CandlesUnread(str(e) or type(e).__name__))
        return out

    #: seconds before a booking from the broker's fills that the database keeps refusing is said on the dashboard again
    BOOKING_REPEAT_S = 300.0

    def _booking_refused(self, tid: str, symbol: str, what: str, e: BaseException) -> None:
        """A booking from the broker's fills the database refused (busy with another writer past its wait, say):
        nothing was changed, and the next position check tries it again. Logged each time, and the dashboard told
        (order.unbooked) the first time and again every BOOKING_REPEAT_S while it keeps failing."""
        why = (str(e).strip().splitlines() or [type(e).__name__])[0][:200]     # the database's first line, not its SQL
        log.warning("BOOKING FAILED  %s of %s (%s) couldn't be saved: %s - tried again on the next position check",
                    what, symbol, tid, why)
        said, now = self.__dict__.setdefault("_refused_said", {}), time.monotonic()
        if now - said.get(tid, float("-inf")) >= self.BOOKING_REPEAT_S:
            said[tid] = now
            self._publish("order.unbooked", kind="exit", symbol=symbol, reason=why,
                          msg=f"The {symbol} record couldn't be brought in line with the broker's fills ({why}). The "
                              f"app tries again at its next position check.")

    #: what sold the shares _settle_short books, by the kind of the trade's own order, in its log's words
    SHORT_SOURCES = {"exit": "an exit the app sent that was called off after filling in part",
                     "stop": "its stop at the broker, which filled while the app wasn't following it",
                     "target": "its target at the broker, which filled while the app wasn't following it"}

    def _settle_short(self, trades: List[Mapping[str, Any]], held: Mapping[str, float]) -> List[Dict[str, Any]]:
        """A record holding more shares than the broker, the same way round, because one of its own orders sold some
        the app never booked: an exit it sent that filled in part before it was called off - "Stop quitting", an exit
        cancelled - and the app stopped before it heard, or its stop or target at the broker filling while the app
        wasn't following it (it was restarting, say). The part sold is booked from the broker's executions of the
        trade's own orders (``exit:``, ``stop:``, ``tgt:``), oldest first, past the shares the record has booked
        already (not_booked): each order's at its own price, with its own reason - "exit", the stop's (stop or
        trailing-stop) or "target-1" - and never more than the record is over by. Never while an exit for it is
        still working, nor from a stop or target this run follows (the order sync books those when they finish, and
        what they have filled meanwhile comes off what is booked here), nor while a target that got no answer is
        looked for (it is followed once found), and only for a symbol with one record. A
        booking the database refuses is tried again on the next check (_booking_refused). Returns what it booked, a
        row per order."""
        get = getattr(self._broker, "get_fills", None)
        if not callable(get) or self.executor is None:
            return []
        busy, flying = self.executor.pending_exit_trade_ids(), self.executor.symbols_in_flight()
        per_symbol: Dict[str, int] = {}
        for t in trades:
            per_symbol[t["symbol"]] = per_symbol.get(t["symbol"], 0) + 1
        booked: List[Dict[str, Any]] = []
        for t in trades:
            sym, tid = t["symbol"], t["id"]
            if t.get("pair_id") or tid in busy or sym in flying or per_symbol[sym] != 1:
                continue
            record, sign = abs(float(t.get("quantity") or 0.0)), (1.0 if t["side"] == "LONG" else -1.0)
            now_held = float(held.get(sym, 0.0)) * sign                       # positive: held the trade's way round
            short = record - now_held
            if not (0.0 < now_held < record) or short <= 1e-9:
                continue
            seen = self.__dict__.setdefault("_short_checked", {})
            if seen.get(tid) == (record, now_held):
                continue                                 # looked already: the fills don't explain it (sold in TWS, say)
            own = {f"exit:{tid}": "exit", f"{STOP_TAG}{tid}": "stop", f"{TARGET_TAG}{tid}": "target"}
            try:
                fills = [f for f in get(sym) if (getattr(f, "tag", "") or "") in own
                         and (f.side is Side.SHORT) == (t["side"] == "LONG")]
            except Exception:  # noqa: BLE001 - the broker couldn't say: nothing is booked, and it's looked at again
                continue
            # decided and booked under the executor's lock: the order sync books its own orders' fills, and this must
            # neither book one of them at the same moment nor miss one it has booked since the check began - a record
            # changed since then is looked at afresh on the next check
            with self.executor.lock:
                if (tid in self.executor.pending_exit_trade_ids() or sym in self.executor.symbols_in_flight()
                        or self.executor.target_unanswered(tid)):
                    continue
                rec = self.repo.trade_record(tid) or {}
                fresh = rec.get("trade") or {}
                if fresh.get("status") != "OPEN" or abs(abs(float(fresh.get("quantity") or 0.0)) - record) > 1e-9:
                    continue
                seen[tid] = (record, now_held)
                unbooked = not_booked(rec.get("fills") or [], fills)
                # a stop or target this run follows is the order sync's to book when it finishes - and the shares it has
                # sold meanwhile are out of the account already, so they come off what the record may be over by here
                resting = self.executor.resting_order_ids(tid)
                room = short - sum(q for f, q in unbooked if str(f.order_id) in resting)
                parts: Dict[str, List[Any]] = {}             # order id -> [kind, shares, value, fees], oldest first
                taken = 0.0
                for f, qty in unbooked:
                    oid = str(f.order_id)
                    take = min(qty, room - taken)
                    if oid in resting or take <= 1e-9:
                        continue
                    part = parts.setdefault(oid, [own[f.tag], 0.0, 0.0, 0.0])
                    part[1] += take
                    part[2] += take * float(f.price)
                    part[3] += float(f.commission or 0.0) * take / float(f.quantity)
                    taken += take
                for oid, (kind, qty, value, fees) in parts.items():
                    price, after = round(value / qty, 6), {}
                    if kind == "stop":
                        # the stop order rests at the record's stop: moved from where it began, it was a trailing stop
                        rested = float(fresh.get("stop_price") or fresh.get("initial_stop_price") or 0.0)
                        reason = stop_exit_reason(fresh.get("initial_stop_price"), rested)
                    elif kind == "target":
                        # the scale-out's part came off at the first target: the rest gets the plan's stop and target
                        reason = "target-1"
                        plan = scale_out_plan(fresh, self.settings.config.exit_manager)
                        after = dict(plan[1]) if plan else {}
                    else:
                        reason = "exit"
                    try:
                        out = self.repo.reduce_trade(tid, qty, price, exit_reason=reason, commission=round(fees, 6),
                                                     broker_order_id=oid, **after)
                    except Exception as e:  # noqa: BLE001 - the database busy, say: this part isn't booked
                        # not taken as looked at: the next check books it (and the ones after it) - and the rest of
                        # this one's checks of the share counts still run
                        seen.pop(tid, None)
                        self._booking_refused(tid, sym, f"the {reason} part of {qty:,.0f} shares", e)
                        break
                    if not out:
                        break
                    fresh = out
                    booked.append({"id": tid, "symbol": sym, "qty": qty, "price": price, "reason": reason})
                    log.warning("booked %s shares of %s sold by %s (order %s @ %.4f, %s) - the record now holds %s; %s "
                                "holds %s", f"{qty:,.0f}", sym, self.SHORT_SOURCES[kind], oid, price, reason,
                                f"{abs(float(out.get('quantity') or 0.0)):,.0f}", venue_label(self._venue),
                                f"{abs(now_held):,.0f}")
                    self._publish("trade.reduced", trade=out, qty=qty, price=price,
                                  reason=f"{reason}: {self.SHORT_SOURCES[kind]}, booked from the broker's fills")
        return booked

    def _exit_fill(self, t: Mapping[str, Any], fills: Sequence[Any],
                   rec: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """What closed a position outside the app, from the broker's executions of its stock (``fills``): the
        exit-side ones since the trade (``t``, OPEN, as just read) was entered - of its own orders, and of ones from
        outside the app, never another trade's - oldest first, past the shares the record (``rec``: its
        Repository.trade_record) has booked already (not_booked), averaged by size up to the shares it still holds,
        with only those fills' fees. ``order_id`` is the order they came from when there was one (a fee reported
        later goes on it), else ""; ``orders`` every order they came from; ``reason`` the exit reason those orders
        give (_gone_reason). None when the broker reports none the record hasn't booked (IBKR keeps only the
        current session's)."""
        tid, entered = t["id"], _utc(t.get("entry_time"))
        exit_side = Side.SHORT if t["side"] == "LONG" else Side.LONG
        own = {f"{STOP_TAG}{tid}": "stop", f"{TARGET_TAG}{tid}": "target", f"exit:{tid}": "exit"}
        picked = [f for f in fills if f.side == exit_side and float(f.quantity) > 0
                  and (entered is None or _utc(f.ts) >= entered - dt.timedelta(minutes=1))
                  and ((getattr(f, "tag", "") or "") in own
                       or not (getattr(f, "tag", "") or "").startswith((STOP_TAG, TARGET_TAG, "exit:", "unwind:")))]
        holds = abs(float(t.get("quantity") or 0.0))
        qty = value = fees = 0.0
        used: List[Any] = []
        for f, part in not_booked(rec.get("fills") or [], picked):
            take = min(part, holds - qty)
            if take <= 1e-9:
                break
            qty, value = qty + take, value + take * float(f.price)
            fees += float(f.commission or 0.0) * take / float(f.quantity)
            used.append(f)
        if qty <= 1e-9:
            return None
        orders = {str(f.order_id) for f in used}
        return {"price": round(value / qty, 4), "quantity": qty, "fills": len(used), "commission": round(fees, 2),
                "at": max(_utc(f.ts) for f in used), "order_id": next(iter(orders)) if len(orders) == 1 else "",
                "orders": orders, "reason": self._gone_reason(t, rec, used, own)}

    def _gone_reason(self, t: Mapping[str, Any], rec: Mapping[str, Any], used: Sequence[Any],
                     own: Mapping[str, str]) -> str:
        """The exit reason of a record closed from the broker's fills (``used``, oldest first), by the orders that
        sold its shares - their tags: "closed-outside" when an order from outside the app sold any of them; else the
        trade's own order that sold the last of them says - its stop the stop's reason (stop, or trailing-stop once
        it had moved), its target "target", and an exit the app sent the reason it was sent for, as the order audit
        kept it (a quit's exit is "quit"). An exit sent before the audit kept why is "quit" while a quit that is
        closing the trade is under way, else "exit" - an exit of the app's own, whatever sent it."""
        kinds = [own.get(getattr(f, "tag", "") or "", "outside") for f in used]
        if "outside" in kinds:
            return "closed-outside"
        last, kind = used[-1], kinds[-1]
        if kind == "stop":
            # the stop order rests at the record's stop: moved from where it began, it was a trailing stop
            return stop_exit_reason(t.get("initial_stop_price"),
                                    float(t.get("stop_price") or t.get("initial_stop_price") or 0.0))
        if kind == "target":
            return "target"
        tag, filled_at = f"exit:{t['id']}", _utc(last.ts)
        sent = [o for o in rec.get("orders") or [] if o.get("action") == "PLACE"
                and isinstance(o.get("request"), dict) and o["request"].get("tag") == tag]
        mine = next((o for o in sent if o.get("order_id") and o["order_id"] == str(last.order_id)), None)
        if mine is None:
            # its send got no answer in time, so the audit has no order id for it: the last exit sent before it filled
            before = [o for o in sent if filled_at is None or (_utc(o.get("ts")) or filled_at) <= filled_at]
            mine = before[-1] if before else None
        why = str((mine or {}).get("request", {}).get("reason") or "")
        if why:
            return why
        quitting = self.quit_state
        if quitting and t["id"] not in set(quitting.get("keeping") or ()):
            return "quit"
        return "exit"

    def untracked_positions(self) -> List[Dict[str, Any]]:
        """Shares the current venue's account holds beyond what its open-trade records cover:
        opened or changed outside the app, or a fill the app couldn't book. Shown so they can be
        exited - the app doesn't manage their exits. Shares an entry order is still working for
        aren't counted (their record follows the fill) - unless it has filled and the database refuses its booking:
        those shares are held, with no record and no stop until it takes, and are listed meanwhile."""
        acc = self._account
        if acc is None or self._broker is None or not self._broker.is_connected:
            return []
        recorded: Dict[str, float] = {}
        for t in self._positions_here():
            sign = -1.0 if t.get("side") == "SHORT" else 1.0
            recorded[t["symbol"]] = recorded.get(t["symbol"], 0.0) + sign * abs(float(t.get("quantity") or 0.0))
        working = {w["symbol"] for w in self.working_entries() if not w.get("unbooked")}
        out: List[Dict[str, Any]] = []
        for p in acc.positions:
            if abs(p.quantity) < 1e-9 or p.symbol in working:
                continue
            extra = p.quantity - recorded.get(p.symbol, 0.0)
            if abs(extra) < 1e-9 or (recorded.get(p.symbol) and (extra > 0) != (p.quantity > 0)):
                continue                 # fewer than recorded is a mismatch, reported by the position check
            mark = p.market_price or None
            out.append({"symbol": p.symbol, "side": "LONG" if extra > 0 else "SHORT", "qty": abs(extra),
                        "held": p.quantity, "recorded": recorded.get(p.symbol, 0.0),
                        "avg_price": round(p.avg_price, 4), "market_price": round(mark, 4) if mark else None,
                        "unrealized_pl": round((mark - p.avg_price) * extra, 2) if mark else None})
        return out

    def close_untracked(self, symbol: str) -> Dict[str, Any]:
        """Exit the shares of ``symbol`` held without a record, at the market - allowed at any time."""
        row = next((r for r in self.untracked_positions() if r["symbol"] == symbol), None)
        if row is None:
            return {"ok": False, "reason": f"{venue_label(self._venue)} shows no {symbol} shares without a record."}
        out = self.executor.close_untracked(symbol, row["side"], row["qty"])
        self._refresh_account()
        self._publish("account.snapshot", state=self.snapshot())
        if out.get("ok"):
            status = str(out.get("status") or "")
            tail = "" if status == "FILLED" else f" ({status.lower()})"
            out["note"] = f"Exit sent for {out.get('qty', row['qty']):,.0f} {symbol} shares that had no record{tail}."
        return out

    # ------------------------------------------------------------------ #
    #  A share count that disagrees: the warning's Fix button            #
    # ------------------------------------------------------------------ #
    #: what sent an execution a fix can book, in the preview's words
    EXEC_SOURCES = {"stop": "its stop order", "target": "its target order", "exit": "an exit the app sent",
                    "other": "an order from outside the app"}

    def mismatch_preview(self, symbol: str) -> Dict[str, Any]:
        """What the Fix button on a share-count warning shows before anything changes: what the open record and
        the account hold, the broker's executions of the stock no record has booked, the price and reason the
        shares the account no longer holds would be booked at, and whether each fix is allowed now - with the
        reason when it isn't. The account is read afresh: a warning can be minutes old."""
        return self._mismatch(symbol, self._refresh_account())

    def fix_mismatch(self, symbol: str, action: str, expect: Optional[Mapping[str, Any]] = None,
                     operator: str = "operator") -> Dict[str, Any]:
        """One of the Fix button's two choices, for a record holding more shares than the account, the same way
        round. ``match`` books the shares the account no longer holds off the record - at the broker's executions
        of them, or the estimate the preview stated - so the record matches the account, and the next protect
        pass sizes the stop at the broker from it. ``close`` does that, then sends a market exit for what's left;
        the record closes when it fills. The counts are read again first: ``expect`` is what the preview showed
        ({recorded, held}), and when either has changed nothing is done. Only the record is changed."""
        if action not in ("match", "close"):
            return {"ok": False, "reason": "Choose 'match' or 'close'."}
        with self._fix_lock:
            m = self._mismatch(symbol, self._refresh_account())
            if any(expect and expect.get(k) is not None and abs(float(expect[k]) - m[k]) > 1e-6
                   for k in ("recorded", "held")):
                return {"ok": False, "changed": True, "preview": m,
                        "reason": (f"The counts changed since the preview: the record holds {m['recorded']:,.0f} and "
                                   f"{m['venue_label']} {m['held']:,.0f} now. Open Fix again to see them.")}
            allowed = m["actions"][action]
            if not allowed["ok"]:
                return {"ok": False, "reason": allowed["reason"], "preview": m}
            tid, b = m["records"][0]["id"], m["booking"]
            out = self.repo.reduce_trade(tid, b["qty"], b["price"], exit_reason=b["reason"],
                                         commission=b["commission"], **b["after"])
            if not out or out.get("status") != "OPEN":
                return {"ok": False, "reason": "The record couldn't be changed - it may have closed just now."}
            log.warning("share counts fixed by %s (%s): booked %s %s shares off %s at %.4f (%s; %s) - it now holds %s, "
                        "as %s does", operator, action, f"{b['qty']:,.0f}", symbol, tid, b["price"], b["reason"],
                        b["basis"], f"{m['held']:,.0f}", m["venue_label"])
            self._publish("trade.reduced", trade=out, reason=b["reason"], qty=b["qty"], price=b["price"])
            # the warning goes now rather than at the next position check: the counts agree, or an exit is working
            self.position_check.mismatches = [x for x in self.position_check.mismatches if x.get("symbol") != symbol]
            note = (f"Booked {b['qty']:,.0f} {symbol} shares off the record at {b['price']:.2f} ({b['reason']}); "
                    f"it now holds {m['held']:,.0f}, as {m['venue_label']} does")
            res: Dict[str, Any] = {"ok": True, "trade": out,
                                   "booked": {k: b[k] for k in ("qty", "price", "reason", "estimated")}}
            if action == "match":
                res["note"] = note + (", and its stop at the broker follows the record."
                                      if self.executor.native_stops_on() else ".")
            else:
                sent = self.executor.close_trade(tid, reason="manual")
                res["exit"] = sent
                if sent.get("ok"):
                    status = str(sent.get("status") or "")
                    tail = "" if status == "FILLED" else f" ({status.lower()})"
                    res["note"] = note + f". Exit sent for the rest{tail}."
                else:
                    res.update(ok=False, reason=note + ", but the exit wasn't sent: "
                               + (sent.get("reason") or "no reason given"))
                    log.warning("the exit after a share-count fix of %s wasn't sent: %s", symbol, sent.get("reason"))
        self._refresh_account()
        self._publish("account.snapshot", state=self.snapshot())
        return res

    def _mismatch(self, symbol: str, read: bool) -> Dict[str, Any]:
        """The Fix preview for ``symbol``, from the account as last read (``read``: whether that read just worked)."""
        where, acc, ex = venue_label(self._venue), self._account, self.executor
        mine = [t for t in self._positions_here() if t["symbol"] == symbol]
        recorded = sum((1.0 if t["side"] == "LONG" else -1.0) * abs(float(t.get("quantity") or 0.0)) for t in mine)
        pos = acc.position(symbol) if acc is not None else None
        held = float(pos.quantity) if pos is not None else 0.0
        if not mine:
            kind = "no-record"
        elif abs(held - recorded) < 1e-6:
            kind = "agree"
        elif abs(held) < 1e-9:
            kind = "none"
        elif (held > 0) != (recorded > 0):
            kind = "other-side"
        else:
            kind = "more" if abs(held) > abs(recorded) else "fewer"
        t = mine[0] if len(mine) == 1 and kind == "fewer" else None
        missing = abs(recorded) - abs(held) if kind == "fewer" else 0.0
        executions = self._unbooked_exits(t) if t is not None else []
        mark = self._marks().get(symbol)
        last = (mark[0] if mark else 0.0) or (float(pos.market_price or 0.0) if pos is not None else 0.0)
        booking = (self._mismatch_booking(t, missing, executions, last)
                   if t is not None and executions is not None else None)

        # why neither fix may run now - the first reason that applies
        why = ""
        if ex is None or self._broker is None or not self._broker.is_connected:
            why = f"{where} isn't connected, so its count can't be checked."
        elif not read:
            why = f"{where} didn't answer for the account just now - try again in a moment."
        elif self.quit_state:
            why = "The app is quitting - nothing but its exits can change until that's done."
        elif kind == "no-record":
            why = f"The app has no open record of {symbol} on {where}."
        elif kind == "agree":
            why = "The counts agree now - there's nothing to fix."
        elif kind == "none":
            why = (f"{where} shows no {symbol} shares. The position check books the record closed from the broker's "
                   "fills - on an estimate when they went on an earlier day - or removes it, by itself once it has "
                   "seen that twice in a row.")
        elif kind == "other-side":
            why = f"{where} holds {symbol} the other way round - check the position there; the app won't guess."
        elif kind == "more":
            why = (f"{where} holds {abs(held) - abs(recorded):,.0f} shares more than the record. They're listed under "
                   "Shares without a record in Open positions, with their own Exit.")
        elif t is None:
            why = (f"{symbol} has {len(mine)} open records ({', '.join(x['id'] for x in mine)}). The fix works on a "
                   "stock with one - check them in Open positions.")
        elif t.get("pair_id"):
            why = "It's one leg of a pair trade - the pair desk closes both legs together (Pairs tab)."
        elif symbol in ex.symbols_in_flight() or t["id"] in ex.pending_exit_trade_ids():
            why = (f"An order for {symbol} is still working at {where} - its fills change the counts. Try again "
                   "once it's done.")
        elif executions is None:
            why = f"{where} didn't say what it executed just now - try again in a moment."
        else:
            filled = ex.resting_filled(t["id"])
            if filled is None:
                why = f"The stop and target resting at {where} couldn't be checked just now - try again in a moment."
            elif filled > 1e-9:
                why = (f"The stop or target resting at {where} has filled {filled:,.0f} shares and is still working - "
                       "the app books them itself when it finishes.")
            elif booking is None:
                why = (f"There's no price to book the {missing:,.0f} missing shares at: {where} reports no executions "
                       "for them and the app has no last price.")
        shut = "" if why else self._exits_cant_fill()
        close_why = why or ("The market is closed, so an exit can't fill now. Match the record now, and exit what's left "
                            "from Open positions once the regular session opens." if shut else "")
        return {
            "ok": True, "symbol": symbol, "kind": kind, "venue_label": where, "live": self.mode == "live",
            "side": mine[0]["side"] if mine else "", "held_side": "LONG" if held > 0 else "SHORT" if held < 0 else "",
            "recorded": abs(recorded), "held": abs(held), "missing": missing,
            "records": [{k: x.get(k) for k in ("id", "quantity", "entry_price", "stop_price", "target_price")}
                        for x in mine],
            "executions": [{**{k: r[k] for k in ("qty", "price", "at", "source", "order_id")},
                            "label": self.EXEC_SOURCES[r["source"]]} for r in executions or []],
            "booking": booking, "last_price": last or None,
            "actions": {"match": {"ok": not why, "reason": why}, "close": {"ok": not close_why, "reason": close_why}},
        }

    def _unbooked_exits(self, t: Mapping[str, Any]) -> Optional[List[Dict[str, Any]]]:
        """The exit-side executions the broker reports for a record's stock since it was entered that no record
        has booked, oldest first, each with what sent it (EXEC_SOURCES). Another trade's orders and the ones
        closing shares without a record are left out, and the shares the record itself booked off today are
        taken to be the first of its own orders' executions (IBKR reports only today's). None when the broker
        couldn't say."""
        get = getattr(self._broker, "get_fills", None)
        if not callable(get):
            return []
        try:
            fills = list(get(t["symbol"]) or [])
        except Exception:  # noqa: BLE001
            log.debug("fills for %s unavailable", t["symbol"], exc_info=True)
            return None
        tid, entered, today = t["id"], _utc(t.get("entry_time")), clock.session_date()
        exit_side = Side.SHORT if t["side"] == "LONG" else Side.LONG
        own = {f"{STOP_TAG}{tid}": "stop", f"{TARGET_TAG}{tid}": "target", f"exit:{tid}": "exit"}
        booked = sum(float(f.get("quantity") or 0.0) for f in (self.repo.trade_record(tid) or {}).get("fills") or []
                     if f.get("leg") == "EXIT" and _utc(f.get("ts")) and clock.session_date(_utc(f["ts"])) == today)
        out: List[Dict[str, Any]] = []
        for f in sorted(fills, key=lambda f: _utc(f.ts) or dt.datetime.min.replace(tzinfo=dt.timezone.utc)):
            tag, qty, at = getattr(f, "tag", "") or "", float(f.quantity), _utc(f.ts)
            if f.side != exit_side or qty <= 0 or (entered and at and at < entered - dt.timedelta(minutes=1)):
                continue
            source = own.get(tag) or ("" if tag.startswith((STOP_TAG, TARGET_TAG, "exit:", "unwind:")) else "other")
            if not source:
                continue                             # another trade's order, or one closing shares without a record
            fee = float(f.commission or 0.0)
            if source != "other" and booked > 1e-9:
                skip = min(booked, qty)
                booked, fee, qty = booked - skip, fee * (qty - skip) / qty, qty - skip
                if qty <= 1e-9:
                    continue
            out.append({"qty": qty, "price": float(f.price), "commission": fee, "source": source,
                        "order_id": str(f.order_id), "at": at.isoformat() if at else None})
        return out

    def _mismatch_booking(self, t: Mapping[str, Any], missing: float, executions: List[Dict[str, Any]],
                          last: float) -> Optional[Dict[str, Any]]:
        """The price and reason the shares a record holds beyond the account are booked at: the broker's executions
        of them, oldest first, and the last price for any it no longer reports (IBKR keeps only today's) - said
        so. None when some are left with neither."""
        qty = value = fees = 0.0
        sources = set()
        for r in executions:
            take = min(r["qty"], missing - qty)
            if take <= 1e-9:
                break
            qty, value, fees = qty + take, value + take * r["price"], fees + r["commission"] * take / r["qty"]
            sources.add(r["source"])
        rest = max(0.0, missing - qty)
        if rest > 1e-9 and last <= 0:
            return None
        after: Dict[str, float] = {}
        if rest > 1e-9 or len(sources) != 1:
            reason = "closed-outside"
        elif sources == {"stop"}:
            # the stop order rests at the record's stop: moved from where it began, it was a trailing stop
            reason = stop_exit_reason(t.get("initial_stop_price"),
                                      float(t.get("stop_price") or t.get("initial_stop_price") or 0.0))
        elif sources == {"target"}:
            # the scale-out's part came off at the first target: the rest gets the stop and target it would have
            reason = "target-1"
            plan = scale_out_plan(t, self.settings.config.exit_manager)
            after = dict(plan[1]) if plan else {}
        else:
            reason = "closed-outside"
        whose = self.EXEC_SOURCES[next(iter(sources))] if len(sources) == 1 else "several orders"
        if rest <= 1e-9:
            basis = f"the broker's executions: {qty:,.0f} at {value / qty:.2f}, from {whose}"
        elif qty > 0:
            basis = (f"the broker's executions cover {qty:,.0f} at {value / qty:.2f} (from {whose}); the other "
                     f"{rest:,.0f} are estimated at the last price, {last:.2f} - it reports only today's executions")
        else:
            basis = (f"estimated at the last price, {last:.2f} - the broker reports no executions for these shares "
                     "(IBKR keeps only today's)")
        return {"qty": missing, "price": round((value + rest * last) / missing, 4), "commission": round(fees, 2),
                "reason": reason, "after": after, "estimated": rest > 1e-9, "basis": basis}

    def refresh_account_now(self) -> Dict[str, Any]:
        """The dashboard's Refresh. When IB Gateway came up after the app it connects right away
        (the background retry would get there within a minute or two; this doesn't wait), then
        reads the account, positions and orders again and says what happened - a read that
        didn't come back is reported, not passed off as a refresh."""
        connected_now = False
        if not self.connections.connected:
            self.connections.refresh()
            connected_now = self._retry_connection(force=True)
        read = self._refresh_account()
        self._check_arm()
        if self.executor:
            try:
                # never a second pass beside the sync loop's: while it is mid-pass (or an order is going out) this one
                # is skipped - the loop's pass reads the orders all the same, within seconds
                if not self.executor.sync_open_orders(wait=False):
                    log.debug("Refresh: the order sync is mid-pass (or an order is going out) - no second pass")
            except Exception:  # noqa: BLE001
                log.debug("order sync failed", exc_info=True)
        priced = self.refresh_prices() if read else 0
        state = self.snapshot()
        self._publish("account.snapshot", state=state)
        if read and connected_now:
            return {"ok": True, "state": state, "connected": True,
                    "note": f"Connected to {venue_label(self._venue)} and read the account."}
        if read and not self.connections.connected:                 # the simulator answered; IBKR is still away
            why = " ".join(self.connections.blockers) or "the app keeps trying by itself."
            return {"ok": True, "state": state, "connected": False, "warn": True,
                    "note": f"Re-read {venue_label(self._venue)}. IB Gateway isn't reachable yet: {why}"}
        if read:
            return {"ok": True, "state": state, "connected": True,
                    "note": "Account, positions and orders re-read" + (f", and {priced} prices fetched." if priced else ".")}
        if self.connections.connected:
            reason = "IBKR didn't answer in time - keeping the last snapshot; the app tries again by itself."
        elif self.connections.blockers:
            reason = "IB Gateway isn't reachable yet: " + " ".join(self.connections.blockers)
        else:
            reason = "Not connected yet - the app keeps trying by itself."
        return {"ok": False, "state": state, "reason": reason, "connected": self.connections.connected}

    # ------------------------------------------------------------------ #
    #  Plays and positions                                               #
    # ------------------------------------------------------------------ #
    def watch_play(self, play_id: str) -> None:
        """The operator opened a play (the dashboard's assess): its stock streams ahead of the other plays for
        a while (StreamManager.prefer), so an Execute click is priced off the stream. Only the web route calls
        it - Autopilot assesses every play it gets to, and would crowd out the one on the screen. Nothing waits
        for the stream: until it ticks, the entry check asks for a snapshot as before."""
        p = self.board.get(play_id)
        if p is not None and p.status is PlayStatus.PROPOSED:
            self.md.streams.prefer(p.symbol)
            self._stream_wake.set()

    def assess_play(self, play_id: str) -> Dict[str, Any]:
        p = self.board.get(play_id)
        if p is None:
            return {"ok": False, "reason": "play not found (it may have expired)"}
        self._refresh_account()
        acc = self._account
        if acc is None:
            return {"ok": False, "reason": "no account data"}
        cfg = self.settings.config
        acted_on = p.status in _ACTED_ON
        # sized against the trading capital, less the risk already at work (all of it, when that can't be read);
        # the PDT rule and the floor see the real account. A play already sent keeps the size it went out at - the
        # last look may have re-sized it at a re-priced limit, and the dashboard assesses the play it shows again
        # after an approval - so it is sized on a copy
        sized_on, open_risk = self.sizing_account(p.timeframe) or acc, self.open_risk_usd()
        sizing = self._size_entry(dataclasses.replace(p) if acted_on else p, sized_on,
                                  self._risk_used(open_risk, sized_on))
        decision = self.pdt.assess(acc, p)
        session = clock.current_session()
        plan = plan_order(p, session, cfg.execution, venue=self._venue)

        reasons: List[str] = []
        # a refusal that clears by itself - room under the open-risk ceiling frees as trades close, a read that
        # failed is tried again: a play refused for that alone is ``transient``, and Autopilot asks again on its next
        # pass rather than dropping it for the day
        waits = ""
        locked = self._locked()
        if locked:
            reasons.append(locked)
        if acted_on:
            reasons.append(f"already {p.status.value.lower()}" + (f" - trade {p.trade_id}" if p.trade_id else ""))
        if not plan.get("executable", False):
            reasons.append(plan.get("reason", "not executable in this session"))
        if not self._armed:
            reasons.append(f"engine not armed - live equity below ${cfg.account.min_start_equity:,.0f} floor")
        if not decision.allowed:
            reasons.append(decision.reason)
        if not (self.account_is_current() or isinstance(self._broker, Unreachable)):     # (that one refuses it itself)
            waits = ACCOUNT_UNREAD
            reasons.append(waits)
        elif not acc.usd_per_base:
            waits = f"no {acc.base_currency}->USD exchange rate yet, so the trade can't be sized"
            reasons.append(waits)
        elif open_risk is None:
            waits = OPEN_RISK_UNREAD
            reasons.append(waits)
        elif p.suggested_qty <= 0:
            full = (self._open_risk_full_reason(open_risk, sized_on.equity, cfg.risk)
                    if "portfolio open-risk ceiling" in sizing.caps_hit
                    and "risk budget too small for one share" in sizing.caps_hit else "")
            reasons.append("the position size factor is 0, so new positions are sized at nothing"
                           if self.size_factor <= 0
                           # (caps_hit names every cap that cut the count, decided_by the one that took it to nothing)
                           else self._no_buying_power_reason(p, sizing) if sizing.decided_by == "buying_power"
                           else f"{p.symbol} already takes up the {cfg.risk.max_symbol_pct_of_equity:.0f}% of equity "
                           "allowed in one stock" if "max exposure per stock" in sizing.caps_hit
                           else self._too_thin_reason(p, cfg.risk) if liquidity_cap(p, cfg.risk) == 0
                           else self._no_room_reason(p) if "trading capital" in sizing.caps_hit
                           else self._practice_cap_reason(p, sizing)
                           if PRACTICE_POSITION_LABEL in sizing.caps_hit and not sizing.limits["per_position"]["shares"]
                           else full or "position size rounds to zero for this risk budget")
            waits = full if reasons[-1] == full else ""
        if p.reward_risk < cfg.risk.min_reward_risk and p.kind.value != "FUNDAMENTAL":
            reasons.append(f"reward:risk {p.reward_risk:.1f} below minimum")
        filtered = self.filters.refusal(p.side.value, p.timeframe.value, p.sector)
        if filtered:
            reasons.append(filtered)

        hold_unit = "min" if p.timeframe is Timeframe.INTRADAY else "trading days"
        return {
            "ok": True, "can_execute": not reasons, "already_executed": acted_on,
            "reasons": reasons, "transient": bool(waits) and reasons == [waits],
            "mode": self.mode, "session": session.value,
            "noise": [NOISE_LABELS.get(n, n) for n in p.noise],
            "play": self._decorate(p), "pdt": decision.as_dict(), "order_plan": plan,
            "order_preview": {
                "side": p.side.entry_action, "qty": p.suggested_qty, "order_type": plan.get("order_type"),
                "session_label": plan.get("session_label"), "limit_price": plan.get("limit_price"),
                "stop_price": plan.get("stop_price"), "tif": plan.get("tif", "DAY"),
                "bracket_mode": plan.get("bracket_mode"), "take_profit": p.primary_target, "stop_loss": p.stop,
                "exit_manager": bool(cfg.exit_manager.enabled),
                "expected_hold": (f"~{p.expected_hold_typical:.0f} {hold_unit} "
                                  f"(review after {p.expected_hold_max:.0f})"),
                "est_cost": round(p.notional, 2), "est_risk": round(p.dollar_risk, 2),
                "caps": list(sizing.caps_hit), "sizing": self._sizing_record(sizing),
                "note": plan.get("note", ""), "routes_to": ROUTE_LABELS.get(self._venue, self._venue.upper()),
            },
        }

    def _size_entry(self, p: Play, sized_on: Account, open_risk: float) -> SizingResult:
        """size_play as an entry is sized: against ``sized_on`` (the trading capital) less ``open_risk`` (the risk
        already at work), beside what the stock already holds, at the strategy's risk and the size factor. The
        order preview (assess_play) and the last look at a re-priced limit (_repriced_check) both size here, so the
        two never size by different rules."""
        return size_play(p, sized_on, self.settings.config.risk, open_risk_used=open_risk,
                         symbol_notional=self.exposure_by_symbol().get(p.symbol, 0.0),
                         risk_pct=self._play_risk_pct(p), risk_why=self.strategy_risk_why(p.strategy),
                         size_factor=self.size_factor, practice_position=self.practice_position(p.strategy))

    def _sizing_record(self, sizing: SizingResult) -> Dict[str, Any]:
        """How an entry was sized, for the entry context its trade keeps (_entry_context): the shares, their risk
        and cost, the position size factor, the limit the share count stopped at (``decided_by``: the risk budget,
        the open-risk ceiling, the per-position %, the cap on one stock, the slice of its daily volume, buying power
        or the trading capital's room - or, re-sized at the last look, the preview's count: _repriced_check) and
        every limit's value - so a review can tell a trade the risk budget sized
        from one a cap cut down, and by how much."""
        return {"qty": sizing.qty, "est_risk": sizing.dollar_risk, "est_cost": sizing.notional,
                "size_factor": float(self.size_factor), "decided_by": sizing.decided_by,
                "caps": list(sizing.caps_hit), "limits": dict(sizing.limits)}

    def approve_play(self, play_id: str, operator: str = "operator",
                     shown: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """Send a play's entry. ``shown``: the order as the screen drew it when it was clicked (entry, stop, target,
        qty) - refused when it is no longer that order (_changed_since_shown). Autopilot shows nothing."""
        # the play is held on the board until this is over: a scan that finds its setup again while the account and the
        # price are read would put a new play in its place, still on offer once this one is sent
        with self._switch_lock, self.board.claim(play_id) as p:
            locked = self._locked()
            if locked:
                return {"ok": False, "reason": locked}
            if operator == "autopilot" and not self.autopilot.still_judged_for():
                return {"ok": False, "account_changed": True,
                        "reason": "orders went to another account while this entry was on its way"}
            if p is None:
                return {"ok": False, "reason": ("play not found (it may have expired)" if self.board.get(play_id) is None
                                                else DECIDING)}
            if p.status is PlayStatus.REJECTED:
                return {"ok": False, "reason": "this play was dismissed"}
            self._note_sent_before(p)
            if p.status in _ACTED_ON:
                return {"ok": False, "already_executed": True, "trade_id": p.trade_id,
                        "reason": f"already {p.status.value.lower()}" + (f" - trade {p.trade_id}" if p.trade_id else "")}
            pre = self.assess_play(play_id)
            if not pre.get("ok"):
                return pre
            changed = self._changed_since_shown(p, shown)     # after the assessment: it sizes the play as it is now
            if changed:
                return {"ok": False, "changed": True, "reason": changed}
            if not pre["can_execute"]:
                return {"ok": False, "reason": "; ".join(pre["reasons"]) or "not executable"}
            seen: Dict[str, Any] = {}
            # how the entry is sized: the order preview's, unless the last look re-sizes it at a re-priced limit
            sized = dict((pre.get("order_preview") or {}).get("sizing") or {})
            chased = self._chase_check(p, pre["order_plan"], seen, operator=operator, sized=sized)
            unread = bool(seen.pop("unread", False))
            if chased:
                self._keep_last_look(p, chased, seen, operator)
                # with the broker gone for a moment, or a price that couldn't be read, that is no answer about the
                # play: Autopilot asks again
                return {"ok": False, "reason": chased, "unread": unread,
                        "transient": getattr(self._broker, "is_connected", True) is False}

            try:
                p.evidence["at_entry"] = at_entry = self._entry_context(p, operator, sizing=sized or None)
                context = play_features(p, now=clock.now_ny(), market=self.regime.context(), at_entry=at_entry,
                                        by=operator)
                context["sizing"] = at_entry.get("sizing")    # the trade's own record says how it was sized, too
                self.repo.record_play(p)                  # as on offer: only the next write says an order goes out
                self.repo.set_play_status(p.id, PlayStatus.ACCEPTED.value, operator)
            except Exception as e:  # noqa: BLE001 - the database busy, say
                why = (str(e).strip().splitlines() or [type(e).__name__])[0][:200]    # its first line, not its SQL
                log.warning("%s (play %s) couldn't be saved before its order, so none was sent: %s", p.symbol, p.id,
                            why)
                self._back_on_offer(p, operator)
                return {"ok": False, "reason": f"it couldn't be saved first, so no order was sent - try again ({why})"}
            p.status = PlayStatus.ACCEPTED
            self._not_sent.discard(p.id)
            try:
                out = self.executor.execute_play(p, self._account, plan=pre["order_plan"], context=context,
                                                 decision=seen or None)
            except Exception as e:  # noqa: BLE001
                p.status = PlayStatus.ERROR
                self.repo.set_play_status(p.id, p.status.value, operator)
                log.exception("execute_play crashed")
                self._publish("play.decided", play_id=p.id, decision="error", result={"reason": str(e)})
                return {"ok": False, "reason": f"execution error: {e}"}
            if not out.get("ok") and not out.get("sent_unknown"):
                self._back_on_offer(p, operator)          # let them try again once the reason clears
            # (one the broker didn't answer in time may be working: it stays SUBMITTED, as the executor saved it, and
            # is never offered again - the order syncs look for it at the broker)
            # sent: the executor has saved it SUBMITTED (or the fill FILLED) - and the sync loop may already
            # have saved how it ended, which a write here would overwrite
            self._publish("play.decided", play_id=p.id, decision="approved", result=out, play=self._decorate(p))
            self._stream_wake.set()                       # a working entry or a new position streams ahead of the plays
            if operator == "autopilot":
                # on the scan thread: its next play, and the next pass, read the account this order changed
                self._refresh_account()
            else:
                # a click waits for its reply, and the order is out: the snapshot loop reads the account and
                # sends it a moment later - the loop is woken rather than a thread started, so no second read
                # runs alongside its own
                self._snapshot_wake.set()
            self._day_changed(now=True)                   # a restart mustn't offer this setup again today
            # the shares sent and their risk - the last look may have re-sized them at a re-priced limit, so the
            # preview's are not always what went out (a fill's own count, in ``out``, wins)
            return {"ok": out.get("ok", False), "qty": p.suggested_qty, "est_risk": round(p.dollar_risk, 2), **out}

    def _back_on_offer(self, p: Play, operator: str) -> None:
        """Offer a play again whose order never went out. When the database refuses to say so in its row, the play is
        remembered: the row goes on reading as if an order were out for it (_note_sent_before, reject_play)."""
        p.status = PlayStatus.PROPOSED
        try:
            self.repo.set_play_status(p.id, p.status.value, operator)
        except Exception:  # noqa: BLE001
            self._not_sent.add(p.id)
            log.warning("%s (play %s) is on offer again, but its row couldn't be put back", p.symbol, p.id,
                        exc_info=True)

    def _note_sent_before(self, p: Play) -> None:
        """Mark a play the board still offers that went out before - by its trade record, open or closed, or its row in
        the play log (the app stopped before it saved the board again, say) - so it isn't offered again, nor sent: a
        play makes one trade record, so shares bought under its id a second time would get none, and no stop and no
        exit with it."""
        if p.status in _ACTED_ON:
            return
        trade = self.repo.get_trade(trade_id_of(p.id))
        status = PlayStatus.FILLED.value if trade else (self.repo.get_play(p.id) or {}).get("status")
        if trade is None and p.id in self._not_sent:
            return                                        # the row couldn't be put back: nothing went out
        if status in {s.value for s in _ACTED_ON}:
            log.warning("%s (play %s) was sent before - it isn't offered or sent again", p.symbol, p.id)
            p.status, p.trade_id = PlayStatus(status), trade["id"] if trade else p.trade_id

    @staticmethod
    def _changed_since_shown(p: Play, shown: Optional[Mapping[str, Any]]) -> Optional[str]:
        """Why a click is refused because the play is no longer the order the screen showed, if it isn't. A scan that
        finds the setup again keeps the play's id and writes its new entry, stop and targets (engine/board.py), so
        the panel can still show the old ones when Execute is clicked. ``shown`` is what it drew - entry, stop,
        target, qty; anything it leaves out isn't checked, and None checks nothing (Autopilot, a script). The stop
        and the first target must be the ones shown, to the cent as the screen draws them, and the dollars at risk and
        the shares no more than MAX_RISK_OVER_SHOWN above what was shown: the size follows the account, which moves a
        little between the look and the click. An entry moved nearer its stop alone risks no more, but is for more
        shares.

        This is the order before the last look. A price that has run since may still add up to execution.max_chase_r of
        its risk, on top of that tenth (_repriced_check) - not refused here, as the panel, drawn at the play's entry,
        would show the same order again and every click would be refused while the price stays there. The answer says
        what was sent."""
        shown = shown or {}

        def drawn(price: Any) -> str:
            return "none" if price is None else f"{float(price):.2f}"

        for name, now in (("stop", p.stop), ("target", p.primary_target)):
            if name in shown and drawn(now) != drawn(shown[name]):
                return (f"the setup changed since you opened it - the {name} is now {drawn(now)}, not the "
                        f"{drawn(shown[name])} shown. Look again before you send it")
        if all(shown.get(k) is not None for k in ("entry", "stop", "qty")):
            risk = float(shown["qty"]) * abs(float(shown["entry"]) - float(shown["stop"]))
            if not p.dollar_risk <= risk * (1.0 + MAX_RISK_OVER_SHOWN):      # a shown risk that is no number refuses
                return (f"the order changed since you opened it - it now risks ${p.dollar_risk:,.0f}, not the "
                        f"${risk:,.0f} shown. Look again before you send it")
        if shown.get("qty") is not None and not p.suggested_qty <= float(shown["qty"]) * (1.0 + MAX_RISK_OVER_SHOWN):
            return (f"the order changed since you opened it - it is now for {p.suggested_qty:,.0f} shares, not the "
                    f"{float(shown['qty']):,.0f} shown. Look again before you send it")
        return None

    def _keep_last_look(self, p: Play, why: str, seen: Mapping[str, Any], operator: str) -> None:
        """Keep a last look that refused an entry with its play, and the quote it read: the daily review follows
        the setup as if it had been taken, and charges it the spread a fill would have crossed
        (research/journal.py). The first is kept - the look when the entry was first wanted - and the board
        carries it on to the scans that find the setup again (engine/board.py)."""
        if p.status is not PlayStatus.PROPOSED or "last_look" in p.evidence:
            return
        p.evidence["last_look"] = {"at": dt.datetime.now(dt.timezone.utc).isoformat(), "by": operator, "why": why,
                                   **{k: seen.get(k) for k in ("mid", "bid", "ask", "spread_bps")}}
        try:
            self.repo.record_play(p)                      # a setup the next scans don't find again keeps it too
        except Exception:  # noqa: BLE001
            log.debug("could not keep the last look at %s", p.id, exc_info=True)

    @staticmethod
    def _practice_cap_reason(p: Play, sizing: SizingResult) -> str:
        """Why a play sized to nothing under the smaller position cap of a setup at practice size: one share costs
        more than it allows."""
        cap = sizing.limits.get("per_position") or {}
        return (f"one {p.symbol} share costs more than the ${float(cap.get('usd') or 0.0):,.0f} a position of an "
                f"unproven setup may hold - practice size is {float(cap.get('pct') or 0.0):g}% of the trading capital "
                "at most (risk.practice_position_pct)")

    @staticmethod
    def _no_buying_power_reason(p: Play, sizing: SizingResult) -> str:
        """Why a play sized to nothing by the buying power: what is left doesn't pay for one share."""
        left = float((sizing.limits.get("buying_power") or {}).get("usd") or 0.0)
        return f"the buying power left (${left:,.0f}) doesn't cover one {p.symbol} share at ${p.entry:,.2f}"

    @staticmethod
    def _too_thin_reason(p: Play, risk) -> str:
        """Why a play sized to nothing under the liquidity cap: the stock trades too few shares a day."""
        return (f"{p.symbol} is too thin to trade: it usually trades {float(p.evidence['adv_shares']):,.0f} "
                f"shares a day, and the liquidity cap of {float(risk.max_adv_pct):g}% of that "
                "(risk.max_adv_pct) is less than one share")

    @staticmethod
    def _open_risk_full_reason(open_risk: float, equity: float, risk) -> str:
        """Why a play sized to nothing under the open-risk ceiling: the trades and entries already at work risk
        (nearly) all it allows."""
        pct = float(risk.max_open_risk_pct)
        return (f"the open trades and working entries already risk ${open_risk:,.0f} of the "
                f"${equity * pct / 100.0:,.0f} the open-risk ceiling allows ({pct:g}% of the trading capital, "
                "risk.max_open_risk_pct) - too little is left for one share")

    def _no_room_reason(self, p: Play) -> str:
        """Why a play sized to nothing under the trading capital: its kind's share is full, or all of it is."""
        state = self.capital_state() or {}
        split = state.get("split") or {}
        if split.get("on"):
            kind = "day" if capital.kind_of(p.timeframe) == capital.DAY else "swing"
            part = split.get(kind) or {}
            if part.get("available", 1.0) <= 0 < state.get("available", 0.0):
                return (f"{kind} trades already hold their {part.get('pct', 0):g}% share of the trading capital "
                        "(the day / swing split) - no room for another")
        untracked = float(state.get("untracked") or 0.0)
        return ("the trading capital is fully invested - no room for another position"
                + (f" (that counts {capital.money(untracked, state.get('currency') or 'USD')} in shares the account "
                   "holds without a trade record)" if untracked > 0 else ""))

    def _score_plays(self, plays) -> None:
        """The learned model's odds on each fresh play (research/model.py), kept in its evidence so
        they are logged with it - in shadow mode that record is how the model earns trust."""
        try:
            if self.model.card is None:
                return
            now, market = clock.now_ny(), self.regime.context()
            for p in plays:
                score = self.model.score(play_features(p, now=now, market=market))
                if score:
                    p.evidence["model"] = score
        except Exception:  # noqa: BLE001
            log.debug("scoring the plays failed", exc_info=True)

    def model_card(self) -> Optional[Dict[str, Any]]:
        """The trained model's card, trimmed for the dashboard."""
        card = self.model.card
        if not card:
            return None
        return {k: card.get(k) for k in ("id", "trained_at", "rows", "by_source", "usable", "verdict")}

    def _play_risk_pct(self, p: Play) -> Optional[float]:
        """The risk a play is sized with: the strategy's half-Kelly share, scaled by the learned
        model's odds when Autopilot is set to size by them and the model is usable (AFML ch. 10)."""
        pct = self.strategy_risk_pct(p.strategy)
        score = (p.evidence or {}).get("model") or {}
        if self.autopilot.model_mode == "size" and score.get("usable") and score.get("p") is not None:
            base = pct if pct is not None else float(self.settings.config.risk.max_risk_per_trade_pct)
            return round(base * risk_factor(float(score["p"])), 4)
        return pct

    def _chase_check(self, p: Play, plan: Dict[str, Any], seen: Optional[Dict[str, Any]] = None, *,
                     operator: str = "operator", sized: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """The last look before an order goes out, at the live quote. Returns why the entry is
        refused, if it is; ``seen`` is filled with the quote (mid, bid, ask, spread_bps, live), which
        the fill is later measured against - Harris's implementation shortfall.

        * A price already at or through the play's stop: the setup is void - the move it was waiting
          for has failed before the order is sent.
        * Harris: the spread is the price of immediacy, paid going in and again coming out. On live
          quotes an entry is refused when the spread is more than ``execution.max_spread_r`` of the
          distance to the stop.
        * Aziz: never chase. Once the price has run past the play's entry by more than
          ``execution.max_chase_r`` of the distance to the stop, the reward:risk the play was judged
          on is gone. Within that, a limit entry is priced off the quote so it fills now instead of
          waiting for the price to come back through the entry, which is the move failing - and is
          judged again there (_repriced_check): its reward:risk to the first target at the price it
          pays, and its size at the limit, which then replaces the play's. A pullback under the entry
          is not a chase.

          On live quotes the price that counts is the one the entry pays: the ask for a buy, the bid
          for a short (the touch), whenever the quote has both sides - the last trade can sit anywhere
          inside the spread, and a limit priced off it often rests there, fills in part and leaves the
          shares it bought waiting for their stop. So the run is measured at the touch, and the limit
          goes ``limit_offset_bps`` beyond the touch (order_builder.crossing_limit) - never beyond the
          entry plus max_chase_r of the risk. With no price on the side it pays, the entry is refused:
          neither what it would cost nor its spread is known. A side IBKR gave no price for, or a quote
          read off a candle, comes with a made-up one (Quote.made_up), which counts as missing. A quote
          with only the other side missing, or a crossed one, is priced off its last trade, as before -
          and so is every quote on delayed data, whose bid and ask are as old as its last trade and no
          better a guide. The limit goes no further than the same cap then either.

        With no price source attached there is nothing to check (and no plays to take). With one
        attached, an entry whose price can't be read is refused - an order is never sent blind.

        The quote is quote()'s: a stream's latest when it ticked in the last 2 s, else a snapshot - an
        entry never waits for a stream. Where it came from and how old it was are logged, and kept in
        ``seen`` as quote_source / quote_age_ms (the trade record keeps only the mid and the spread).
        ``sized``: the entry's sizing record (_sizing_record), replaced by the re-sized one when a re-priced
        entry passes. ``seen["unread"]``: whether it was refused because the price it pays couldn't be read."""
        cfg = self.settings.config.execution
        risk = abs(float(p.entry) - float(p.stop))
        if risk <= 0 or not self.md.attached:
            return None
        blind = (f"no current price for {p.symbol} - not entering blind"
                 + (f" ({self.md.refused})" if self.md.refused else ""))
        look = seen if seen is not None else {}
        look["unread"] = True                        # until the price this entry pays is known
        try:
            q = self.md.quote(p.symbol)
            px = float(q.last or q.mid or 0.0)
            live = not bool(getattr(self.md, "delayed", True))
        except Exception as e:  # noqa: BLE001
            log.warning("no quote for %s at the entry check (%s) - the entry is refused", p.symbol, e)
            return blind
        if px <= 0:
            return blind
        made_up = getattr(q, "made_up", ())              # a side nobody quoted: no price to trade at, nor a spread
        bid = 0.0 if "bid" in made_up else float(q.bid or 0.0)
        ask = 0.0 if "ask" in made_up else float(q.ask or 0.0)
        two_sided = 0 < bid <= ask                       # (equal: a locked quote, whose spread is zero)
        spread = ask - bid if two_sided else 0.0
        mid = (bid + ask) / 2.0 if two_sided else px
        source, age_ms = _quote_origin(q)
        log.info("entry check for %s on a %s quote %s old: last %.4f, bid %s, ask %s (%s data)", p.symbol,
                 source, f"{age_ms} ms" if age_ms is not None else "of unknown age", px,
                 f"{bid:.4f}" if bid > 0 else "none", f"{ask:.4f}" if ask > 0 else "none",
                 "live" if live else "delayed")
        if seen is not None:
            seen.update(mid=round(mid, 4), bid=bid or None, ask=ask or None, live=live,
                        spread_bps=round(spread / mid * 1e4, 2) if two_sided else None,
                        quote_source=source, quote_age_ms=age_ms)
        sign = 1.0 if p.side is Side.LONG else -1.0
        if (px - float(p.stop)) * sign <= 0:
            look["unread"] = False
            return f"the price ({px:.2f}) is already through the stop {p.stop:.2f} - the setup is void"
        side, pays = ("ask", ask) if p.side is Side.LONG else ("bid", bid)
        if live and pays <= 0:
            return (f"there is no live {side} for {p.symbol} right now (its last price is {px:.2f}), so what this "
                    f"{'buy would pay' if p.side is Side.LONG else 'short sale would get'} isn't known - not entering "
                    f"blind")
        look["unread"] = False
        max_spread = float(getattr(cfg, "max_spread_r", 0.0) or 0.0)
        if live and max_spread > 0 and spread / risk > max_spread:
            return (f"the spread ({bid:.2f} x {ask:.2f}) is {spread / risk:.2f}R of this trade's risk - too dear to "
                    f"cross (execution.max_spread_r {max_spread:g})")
        max_r = float(getattr(cfg, "max_chase_r", 0.0) or 0.0)
        if max_r <= 0:
            return None
        # what a crossing entry pays: the ask for a buy, the bid for a short - with a two-sided live quote
        touch = pays if two_sided and live else 0.0
        at, what = (touch, "ask" if p.side is Side.LONG else "bid") if touch else (px, "price")
        run = (at - float(p.entry)) * sign / risk
        if run > max_r:
            return (f"the {what} ({at:.2f}) has run {run:.2f}R past the entry {p.entry:.2f} - not chasing "
                    f"(execution.max_chase_r {max_r:g})")
        if run > 0 and plan.get("order_type") == "LIMIT" and plan.get("limit_price"):
            offset_bps, cap = float(getattr(cfg, "limit_offset_bps", 5.0)), float(p.entry) + sign * max_r * risk
            if touch:
                limit = crossing_limit(touch, p.side, offset_bps, cap=cap)
                if limit is None:              # (the run check above passed it: a touch off the tick, at the cap)
                    return (f"the {what} ({at:.2f}) can't be crossed within {max_r:g}R of the entry {p.entry:.2f} - "
                            f"not chasing (execution.max_chase_r {max_r:g})")
            else:
                limit = round(sign * min(sign * px * (1 + sign * offset_bps / 1e4), sign * cap), 2)
            refused = self._repriced_check(p, limit, operator, sized, touch=touch)
            if refused:
                return refused
            plan["limit_price"] = limit
        return None

    def _repriced_check(self, p: Play, limit: float, operator: str,
                        sized: Optional[Dict[str, Any]] = None, touch: float = 0.0) -> Optional[str]:
        """A limit entry the last look re-priced off the quote, judged again where the order fills, not at the
        play's entry: the further it runs, the more the risk to the stop and the less the reward to the target.
        Refused when the reward:risk to the first target falls below the floor the entry was judged by
        (risk.min_reward_risk for a click; for Autopilot's entries that or its own, whichever is higher - assess_play
        held them to both). That is measured at ``touch``, the ask a buy pays (the bid a short sells to), when a live
        quote gave one: the limit goes a little beyond it only so the order still fills if the quote ticks away, and
        judged there a setup close to its floor was refused for a cent it would not pay. With none, at the limit.

        The size is the limit's, the most the entry can cost: refused when it - the risk budget over the wider stop
        distance, the per-position cap at the dearer price - comes to nothing. Otherwise the play takes that size,
        never more shares than the order preview sized it at (``decided_by`` "preview" when that count is what held
        it), so the shares sent, and the risk and cost the trade records, are the re-priced entry's - and so is
        ``sized``, the sizing record its entry context keeps. None when it passes."""
        sign = 1.0 if p.side is Side.LONG else -1.0
        pays = touch or limit
        risk = (pays - float(p.stop)) * sign
        target = p.primary_target
        if target is not None and p.kind.value != "FUNDAMENTAL":     # assess_play leaves a valuation play's alone too
            floor, own = float(self.settings.config.risk.min_reward_risk), float(self.autopilot.min_reward_risk)
            whose = "the minimum of {:g} (risk.min_reward_risk)"
            if operator == "autopilot" and own > floor:
                floor, whose = own, "Autopilot's minimum of {:g} (autopilot.min_reward_risk)"
            rr = (float(target) - pays) * sign / risk if risk > 0 else 0.0
            if rr < floor - 1e-9:
                where = (f"at the {'ask' if p.side is Side.LONG else 'bid'} of {touch:.2f}" if touch
                         else f"re-priced to {limit:.2f}")
                return (f"{where}, the entry's reward:risk to the first target {float(target):.2f} is only "
                        f"{max(rr, 0.0):.2f} - below {whose.format(floor)}")
        sized_on = self.sizing_account(p.timeframe) or self._account
        if sized_on is None:
            return f"no account data - the entry re-priced to {limit:.2f} can't be sized"
        open_risk = self.open_risk_usd()
        if open_risk is None:
            return f"re-priced to {limit:.2f}, the entry can't be sized again: {OPEN_RISK_UNREAD}"
        previewed = int(p.suggested_qty or 0)               # the shares the order preview sized it at
        at_limit = dataclasses.replace(p, entry=limit)      # sized on a copy: a refusal leaves the play's size
        sizing = self._size_entry(at_limit, sized_on, open_risk)
        # never more than the preview's shares - what a click confirmed and Autopilot's checks were made on. A short
        # re-priced under its entry would buy more: every dollar cap goes further at the lower price
        qty = min(sizing.qty, previewed)
        if qty <= 0:
            return (f"re-priced to {limit:.2f}, the position sizes to nothing ("
                    f"{', '.join(sizing.caps_hit) or 'risk budget too small for one share'}) - not entering")
        p.suggested_qty, p.risk_per_share = qty, at_limit.risk_per_share
        if qty == sizing.qty:
            p.dollar_risk, p.notional = at_limit.dollar_risk, at_limit.notional
        else:
            p.dollar_risk, p.notional = round(qty * at_limit.risk_per_share, 2), round(qty * limit, 2)
        if sized is not None:
            record = self._sizing_record(sizing)
            if qty < sizing.qty:
                record.update(qty=qty, est_risk=p.dollar_risk, est_cost=p.notional, decided_by="preview")
                record["limits"]["preview"] = {"shares": previewed}
            sized.clear()
            sized.update(record, repriced_to=limit)
        return None

    def reject_play(self, play_id: str, operator: str = "operator") -> Dict[str, Any]:
        with self.board.claim(play_id) as p:              # held, as in approve_play: a scan puts no new play in its place
            if p is None and self.board.get(play_id) is not None:
                return {"ok": False, "reason": DECIDING}
            row = self.repo.get_play(play_id)
            sent = (p is not None and p.status in _ACTED_ON) or (
                row is not None and row.get("status") in {s.value for s in _ACTED_ON} and play_id not in self._not_sent)
            if sent:
                return {"ok": False, "reason": "an order has already gone out for this play - it can't be dismissed"}
            if p:
                p.status = PlayStatus.REJECTED
                if row is None:
                    self.repo.record_play(p)              # found by a quick re-check, which isn't logged
            self.repo.set_play_status(play_id, PlayStatus.REJECTED.value, operator)
        self._day_changed(now=True)
        self._publish("play.decided", play_id=play_id, decision="rejected")
        return {"ok": True}

    def close_position(self, trade_id: str, reason: str = "manual") -> Dict[str, Any]:
        """Exit one position at the market - always allowed, including while quitting."""
        out = self._exit_asked_for(trade_id, reason)
        self._refresh_account()
        self._publish("account.snapshot", state=self.snapshot())
        return out

    def _exit_asked_for(self, trade_id: str, reason: str) -> Dict[str, Any]:
        """An exit asked for on the page. While the answer is only a wait - the broker confirming the cancel of the
        stop, mostly - it is asked for again for some seconds: nobody else sends it, and the stop is on its way out
        already. One that may be working at the broker (``sent_unknown``) is the order syncs' to look for."""
        for left in range(self.EXIT_AGAIN_TRIES, -1, -1):
            out = self.executor.close_trade(trade_id, reason=reason)
            if out.get("ok") or not out.get("wait") or out.get("sent_unknown"):
                return out
            if left == 0 or not self._broker.is_connected:
                break
            time.sleep(self.EXIT_AGAIN_S)
        return {**out, "reason": f"{out['reason'].rstrip('.')} - no exit was sent: ask for it again in a moment."}

    def close_all_positions(self, reason: str = "manual-all") -> Dict[str, Any]:
        """Exit every position held on the account orders go to, at the market. When some exits weren't sent the answer
        is a refusal, whose ``reason`` - what the page shows - says how many went out all the same, and why each of the
        others didn't, or may have (the broker gave no answer in time): taken for "nothing was sent", the same shares
        could be sold again by hand."""
        trades = self._trades_or_none()
        if trades is None:
            return {"ok": False, "reason": "Couldn't read the open positions, so no exit was sent - try again.",
                    "results": []}
        held = self._held_here(trades)
        if not held:
            return {"ok": True, "note": "No open positions to exit.", "results": []}
        results = self._close_all(held, reason=reason, send=self._exit_asked_for)
        failed = [r for r in results if not r["ok"]]
        note = f"Exit sent for {len(held) - len(failed)} of {len(held)} position(s)."
        if not failed:
            return {"ok": True, "note": note, "results": results}
        why: Dict[str, List[str]] = {}                    # one reason often holds for all of them: the market is closed
        for r in failed:
            why.setdefault(str(r["reason"] or "not sent").rstrip("."), []).append(r["symbol"])
        note = " ".join([note] + [f"{', '.join(symbols)}: {text}." for text, symbols in why.items()])
        return {"ok": False, "reason": note, "note": note, "results": results}

    def _close_all(self, trades: List[Dict[str, Any]], reason: str,
                   send: Optional[Callable[[str, str], Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        """Send every close, a thread per position - the executor still sends them one at a
        time (Executor._lock), never beside the order sync or one another. A quit asks once and tries again itself."""
        if not trades:
            return []

        def close(t: Dict[str, Any]) -> Dict[str, Any]:
            try:
                out = send(t["id"], reason) if send else self.executor.close_trade(t["id"], reason=reason)
            except Exception as e:  # noqa: BLE001
                out = {"ok": False, "reason": str(e)}
            return {"trade_id": t["id"], "symbol": t["symbol"], "ok": bool(out.get("ok")),
                    "status": out.get("status"), "reason": out.get("reason", "")}

        with ThreadPoolExecutor(max_workers=min(8, len(trades))) as pool:
            results = list(pool.map(close, trades))
        self._refresh_account()
        self._publish("account.snapshot", state=self.snapshot())
        return results

    def set_trade_managed(self, trade_id: str, on: bool) -> Dict[str, Any]:
        locked = self._locked()
        if locked:
            return {"ok": False, "reason": locked}
        t = self.repo.get_trade(trade_id)
        if t is None or t["status"] != "OPEN":        # its row can still be on the screen; nothing would be managed
            return {"ok": False, "reason": "that trade isn't in the records any more" if t is None
                    else "that trade is closed already"}
        self.repo.update_trade_risk(trade_id, managed_exit=bool(on))
        return {"ok": True, "trade_id": trade_id, "managed_exit": bool(on)}

    def set_trade_excluded(self, trade_id: str, on: bool, note: str = "") -> Dict[str, Any]:
        """The trade record's "left out of statistics" switch - the owner's call, record by record; nothing in
        the app sets it. A record left out counts toward no record and no average: the P/L summary, the Results
        page, its setup's real-trade record and what is made from that - the evidence weight, the stated odds,
        the half-Kelly size. Those are read again at once, so the plays on the board follow. A pair's two legs
        carry the mark together."""
        locked = self._locked()
        if locked:
            return {"ok": False, "reason": locked}
        t = self.repo.set_trade_excluded(trade_id, bool(on), str(note or ""))
        if t is None:
            return {"ok": False, "reason": "trade record not found (it may have been removed)"}
        self._live_stats_at = float("-inf")                # each setup's real trades are read again
        self._settings_changed()                           # ...and the sizes and verdicts made from them
        self._publish("trade.statistics", trade_id=trade_id, excluded=bool(on))
        what = t["symbol"] if not t.get("pair_id") else (
            " and ".join(leg["symbol"] for leg in self.repo.trades_for_pair(t["pair_id"])) + " (both legs of the pair)")
        return {"ok": True, "trade_id": trade_id, "excluded": bool(on),
                "note": (f"{what}: left out of statistics. The record itself is kept as it is." if on
                         else f"{what}: counted in statistics again.")}

    def trade_record(self, trade_id: str) -> Optional[Dict[str, Any]]:
        """The stored record of one trade, plus what the broker holds for it now: nothing for an open trade of
        another account than the one connected (``other_account``) - shares of the stock held there aren't its own."""
        rec = self.repo.trade_record(trade_id)
        if rec is None:
            return None
        t = rec["trade"]
        venue = t.get("broker") or "paper"
        rec["venue_label"] = venue_label(venue)
        held = self.repo.get_trade(trade_id) if t["status"] == "OPEN" else None
        rec["other_account"] = venue == self._venue and bool((held or {}).get("other_account"))
        rec["on_current_venue"] = venue == self._venue and not rec["other_account"]
        rec["broker_position"] = None
        if t["status"] == "OPEN" and rec["on_current_venue"] and self._account is not None:
            pos = self._account.position(t["symbol"])
            if pos is not None:
                pl = pos.unrealized_pl                       # None: the broker gives no price, so neither is shown
                rec["broker_position"] = {"quantity": pos.quantity,
                                          "market_price": None if pl is None else round(pos.market_price, 4),
                                          "unrealized_pl": None if pl is None else round(pl, 2)}
        return rec

    def set_autopilot(self, **kw: Any) -> Dict[str, Any]:
        """Toggle / tune hands-off entry. Exits are automatic either way."""
        locked = self._locked()
        if locked:
            return {"ok": False, "reason": locked}
        want_on = kw.get("enabled")
        try:
            st = self.autopilot.configure(**kw)
        except ValueError as e:                 # refused as a whole, nothing changed
            return {"ok": False, "reason": str(e)}
        self._settings_changed()
        note = ""
        if want_on and self.mode == "live" and not st["allow_live"]:
            note = ("Autopilot will NOT place live orders: set  autopilot.allow_live: true  in "
                    "config/config.yaml first. It is armed for paper only.")
        elif want_on and st["effective"]:
            types = ", ".join(t.lower() for t in st["trade_types"])
            note = (f"Autopilot ON ({types}). It will enter up to {st['max_auto_positions']} positions / "
                    f"{st['max_auto_trades_per_day']} per day at >= {st['min_reward_risk']:.0f}:1 and "
                    f">= {st['min_confidence']:.2f} confidence. Exits stay automatic.")
        elif want_on is False:
            note = "Autopilot OFF - back to click-to-enter. Open trades keep their automatic exits."
        said = [n for n in st["limit_notes"] if n not in st["start_notes"]]
        if said:
            # a limit asked for outside its range: said, with what it was set to instead (not again what the saved
            # ones were brought to at the start - the dashboard keeps those until they are saved)
            note = (note + " " if note else "") + " ".join(said)
        return {"ok": True, "autopilot": st, "note": note}

    def rearm_autopilot(self) -> Dict[str, Any]:
        """The owner re-arms Autopilot after its several-session loss stop (AutoPilot.rearm)."""
        locked = self._locked()
        if locked:
            return {"ok": False, "reason": locked}
        out = self.autopilot.rearm()
        if out.get("ok"):
            self._settings_changed()
        return {**out, "autopilot": self.autopilot.status()}

    def reset_paper(self, cash: Optional[float] = None) -> Dict[str, Any]:
        locked = self._locked()
        if locked:
            return {"ok": False, "reason": locked}
        if self._venue != "paper":
            return {"ok": False, "reason": f"You're trading on {venue_label(self._venue)} - "
                                           "its balance and positions are kept by the broker."}
        amount = self.settings.config.account.paper_start_cash
        try:                                          # before the simulator is touched: a reset can't be undone
            if cash is not None:
                amount = capital.parse_start_cash(cash)
        except ValueError as e:
            return {"ok": False, "reason": str(e)}
        removed = self._reset_simulator(amount)
        dropped = self.capital.get("paper", 0.0) > amount
        if dropped:
            self.capital.pop("paper")
            self._save_runtime()
        self._publish("account.snapshot", state=self.snapshot())
        note = f"Paper account reset to ${amount:,.0f}."
        if removed:
            note += f" Removed {len(removed)} open trade record(s) whose positions were wiped."
        if dropped:
            note += " Your trading capital was more than the new balance, so the bot uses the whole account again."
        return {"ok": True, "cash": round(amount, 2), "removed": removed, "note": note}

    def _reset_simulator(self, amount: float) -> List[Dict[str, Any]]:
        sim = self.connections.simulator()
        if self.executor is not None:
            self.executor.cancel_pending_entries()
        sim.reset(amount)  # type: ignore[attr-defined]
        self.executor.rebind(sim, venue="paper")
        self._refresh_account()
        # the simulator's positions are gone, so their OPEN trade records go too
        return self._reconcile_open_trades(force=True)

    # ------------------------------------------------------------------ #
    #  Filters and strategies (apply at once: board, scanner, execution) #
    # ------------------------------------------------------------------ #
    def set_filters(self, sides: Optional[List[str]] = None, timeframes: Optional[List[str]] = None,
                    sectors: Optional[List[str]] = None) -> Dict[str, Any]:
        locked = self._locked()
        if locked:
            return {"ok": False, "reason": locked}
        cur = self.filters
        try:
            new = TradeFilters.build(cur.sides if sides is None else sides,
                                     cur.timeframes if timeframes is None else timeframes,
                                     cur.sectors if sectors is None else sectors)
        except ValueError as e:
            return {"ok": False, "reason": str(e)}
        if new == cur:
            return {"ok": True, "filters": new.as_dict(), "note": "No change.", "rescanning": False}
        self.filters = self.scanner.filters = new
        self._save_runtime()
        dropped = self.board.drop(new.allows, "the Long/Short, timeframe or sector filters no longer allow it")
        removed = len(dropped)
        self._note_changes(dropped)
        if set(new.timeframes) != set(cur.timeframes):             # the day/swing split turns on or off with them
            self._size_plays([p for p in self.board.plays.values() if p.status not in _ACTED_ON])
            self._publish("capital.updated", capital=self.capital_state())
        self._settings_changed()                           # Autopilot's types and the split follow the filters
        self._publish("filters.updated", filters=new.as_dict())
        # narrowing just trims the board; widening needs a scan to find the new plays
        widened = bool(set(new.sides) - set(cur.sides) or set(new.timeframes) - set(cur.timeframes)
                       or (cur.sectors and (not new.sectors or set(new.sectors) - set(cur.sectors))))
        if widened:
            self._queue_scan("full")
        return {"ok": True, "filters": new.as_dict(), "removed_plays": removed, "rescanning": widened,
                "note": new.describe()}

    def strategy_state(self) -> List[Dict[str, Any]]:
        return strategy_catalog(self.settings, self.strategy_overrides)

    def set_strategy(self, key: str, enabled: Optional[bool] = None, weight: Optional[float] = None) -> Dict[str, Any]:
        locked = self._locked()
        if locked:
            return {"ok": False, "reason": locked}
        if key not in REGISTRY:
            return {"ok": False, "reason": f"unknown strategy '{key}'"}
        override = dict(self.strategy_overrides.get(key, {}))
        if enabled is not None:
            override["enabled"] = bool(enabled)
        if weight is not None:
            try:
                w = float(weight)
            except (TypeError, ValueError):
                return {"ok": False, "reason": "weight must be a number"}
            lo, hi = self.WEIGHT_RANGE
            if not lo <= w <= hi:
                return {"ok": False, "reason": f"weight must be between {lo} and {hi}"}
            override["weight"] = round(w, 2)
        default = next(r for r in strategy_catalog(self.settings) if r["key"] == key)
        if override.get("enabled") == default["default_enabled"]:
            override.pop("enabled")
        if "weight" in override and abs(override["weight"] - default["default_weight"]) < 1e-9:
            override.pop("weight")
        overrides = {k: v for k, v in self.strategy_overrides.items() if k != key}
        if override:
            overrides[key] = override
        rescan = weight is not None or bool(enabled)
        intraday_only = REGISTRY[key].timeframe is Timeframe.INTRADAY and self.scanner.watchlist is not None
        self._apply_strategies(overrides, rescan=("cycle" if intraday_only else "full") if rescan else None)
        row = next(r for r in self.strategy_state() if r["key"] == key)
        return {"ok": True, "strategies": self.strategy_state(), "rescanning": rescan,
                "note": f"{row['title']}: {'on' if row['enabled'] else 'off'}, weight {row['weight']:g}."}

    def reset_strategies(self) -> Dict[str, Any]:
        locked = self._locked()
        if locked:
            return {"ok": False, "reason": locked}
        self._apply_strategies({}, rescan="full")
        return {"ok": True, "strategies": self.strategy_state(), "note": "Strategies reset to config.yaml.",
                "rescanning": True}

    def _apply_strategies(self, overrides: Dict[str, Dict[str, Any]], rescan: Optional[str]) -> None:
        self.strategy_overrides = overrides
        self.scanner.set_strategies(build_strategies(self.settings, overrides))
        self._save_runtime()
        active = {s.key for s in self.scanner.strategies}
        self._note_changes(self.board.drop(lambda p: p.strategy in active, "its strategy was switched off"))
        self._settings_changed()
        self._publish("strategies.updated", strategies=self.strategy_state())
        if rescan:
            self._queue_scan(rescan)

    # ------------------------------------------------------------------ #
    #  Views                                                             #
    # ------------------------------------------------------------------ #
    def _decorate(self, p: Play, records: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
        """A play as the dashboard shows it. ``records``: the setups' records already read for this
        board of plays (_play_record)."""
        row = p.to_row()
        row["executable_hint"] = p.suggested_qty > 0 and self._armed
        seen = self.md.last_seen(p.symbol)
        row["last_price"], row["last_at"] = (round(seen[0], 4), seen[1].isoformat()) if seen else (None, None)
        row["record"] = self._play_record(p.strategy, {} if records is None else records)
        return self.autopilot.decorate_play(row, p)

    #: what the dashboard reads of a play on the board - the table, the notes, the orders, the chart and the
    #: Autopilot strip - and all the board's push and /api/plays send. The explanation and the evidence
    #: behind a play are most of its size and only its hover and the detail panel show them, so those load
    #: the play whole (play_row, assess_play). Autopilot's verdict and the replay record go whole.
    ROW_FIELDS = ("id", "symbol", "sector", "side", "strategy", "kind", "timeframe", "entry", "stop", "targets",
                  "reward_risk", "confidence", "score", "rationale", "suggested_qty", "dollar_risk",
                  "extended_hours_ok", "status", "trade_id", "noise", "confirmations", "created_at", "expires_at",
                  "last_price", "last_at", "autopilot", "record")
    #: the evidence the table reads: the signals' nudge to the score and why, unusual talk about the stock, and the
    #: expected R (the detail panel says what it assumes; the play's line states the setup's measured record
    #: instead, row["record"])
    ROW_EVIDENCE = ("signal_nudge", "signal_reasons", "social_note", "expected_r")

    @classmethod
    def _slim(cls, row: Dict[str, Any]) -> Dict[str, Any]:
        """A decorated play cut to what the board's push sends (ROW_FIELDS)."""
        evidence = row.get("evidence") or {}
        return {**{k: row.get(k) for k in cls.ROW_FIELDS},
                "evidence": {k: evidence[k] for k in cls.ROW_EVIDENCE if k in evidence}}

    def _play_record(self, strategy: str, records: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        """The setup's replayed record over the trades Autopilot would take, for the play's chip: its
        average and trades, the held-out sessions', what its wins average - set beside the play's expected
        R, which counts a win at the full target - and whether it is proven, in proof_missing's words.
        With it, the setup's measured record over every replayed trade of it (``all_trades``, ``all_r``):
        what the play's own line states, where it used to state the expected R. Shown only - the ranking
        and the low-expected-value flag still read the expected R (scanner/filters.py).
        Read once per setup into ``records``, which a whole board of plays shares."""
        if strategy not in records:
            rec = self.strategy_record(strategy) or {}
            held = rec.get("out_of_sample") or {}
            why = self.autopilot.proof_missing(strategy, rec)
            whole = self.replay.all_records().get(strategy) or {}
            records[strategy] = {
                "trades": int(rec.get("trades", 0)), "expectancy_r": rec.get("expectancy_r"),
                "win_rate": rec.get("win_rate"), "avg_win_r": rec.get("avg_win_r"),
                "held_out_trades": int(held.get("trades", 0)), "held_out_r": held.get("expectancy_r"),
                "proven": why is None, "why": why,
                "all_trades": int(whole.get("trades", 0)), "all_r": whole.get("expectancy_r"),
            }
        return records[strategy]

    #: a price the app fetched this recently is newer than the broker's portfolio mark, which IBKR updates
    #: every few minutes; the exit manager keeps every open position's this fresh
    APP_MARK_S = 120.0

    def refresh_prices(self) -> int:
        """A fresh price for every play on the board and every open position, in one batched request -
        the dashboard's Refresh. Pre-market and after-hours trades count, so outside regular hours they
        still move; they're only shown (MarketData.refresh_prices). The plays go out again with them.
        Returns how many came back."""
        if not self.md.attached:
            return 0
        plays = [p.symbol for p in self.board.ranked()[:self.BOARD_ROWS] if p.status not in _ACTED_ON]
        held = [p.symbol for p in (self._account.positions if self._account else [])]
        held += [t["symbol"] for t in self._positions_here()]
        symbols = list(dict.fromkeys(held + plays))                  # the positions first, should the list be cut
        try:
            n = self.md.refresh_prices(symbols, self.scanner.con_ids(symbols))
        except Exception as e:  # noqa: BLE001
            log.warning("prices couldn't be refreshed: %s", e)
            return 0
        self._publish_plays()
        return n

    def price_of(self, symbol: str) -> Dict[str, Any]:
        """One stock's latest price for a panel about it, pre-market and after-hours included, with when
        it's from and the session it traded in - GET /api/price/{symbol}. Fetched when the broker wasn't
        asked for it in the last 15 s (MarketData.price_now). Shown only: nothing the app acts on reads it."""
        if not self.md.attached:
            return {"ok": False, "symbol": symbol, "reason": "IB Gateway isn't connected, so there's no price."}
        seen = self.md.price_now(symbol, self.scanner.con_ids([symbol]).get(symbol))
        if seen is None:
            return {"ok": False, "symbol": symbol, "reason": f"No recent price for {symbol}."}
        price, at, age = seen
        return {"ok": True, "symbol": symbol, "price": round(price, 4), "at": at.isoformat(), "age_s": round(age, 1),
                "session": SESSION_WORDS[clock.current_session(at)]}

    def _marks(self) -> Dict[str, Tuple[float, str]]:
        """The app's own price for each stock held, where it's fresher than the broker's mark."""
        out: Dict[str, Tuple[float, str]] = {}
        for pos in (self._account.positions if self._account else []):
            seen = self.md.last_seen(pos.symbol)
            if seen is not None and seen[2] <= self.APP_MARK_S:
                out[pos.symbol] = (seen[0], seen[1].isoformat())
        return out

    def _venue_state(self) -> Dict[str, Any]:
        plan = plan_venue(self.mode, self.paper_platform)
        status = self.connections.session_status()
        if status:
            # the account id is a secret (the Connections panel shows only its end), and this goes to
            # every open tab in every snapshot: it gets the same
            status = {**status, "account": secrets_store.mask(status.get("account")) or None}
        connected = self.connections.connected
        return {
            "mode": self.mode, "paper_platform": self.paper_platform, "paper_platforms": PAPER_PLATFORMS,
            "trading_on": self._venue, "trading_on_label": venue_label(self._venue),
            "wants": {"account": plan.account, "trade": plan.trade},
            "connected": connected, "blockers": list(self.connections.blockers),
            "live_blockers": list(self._live_blockers), "ibkr_session": status,
            "market_data": (status or {}).get("market_data", "none") if connected else "none",
        }

    def pnl_summary(self) -> Dict[str, Any]:
        """The P/L summary (repo.pnl_summary): today's and the week's, the trades by type and the records left out
        of statistics are those of the account orders go to now."""
        return self.repo.pnl_summary(venue=self._venue)

    def _pnl(self) -> Dict[str, Any]:
        try:
            return self.pnl_summary()
        except Exception:  # noqa: BLE001 - the dashboard shows a dash, never a zero nobody measured
            log.warning("could not read today's profit and loss", exc_info=True)
            return {}

    def results(self, include_left_out: bool = False) -> Dict[str, Any]:
        """The Results page (research/results.py): each account's closed trades session by session - what they
        made before commissions, the commissions (an estimate, marked, where a broker's were never recorded),
        what was left, as a share of the account and in R, and the running total - with the two market yardsticks
        from the first closed trade's session to the last one's, on the same starting capital
        (ResearchOps.yardstick). The account orders go to now comes first. ``include_left_out``: count the records
        marked as left out of statistics too."""
        rate = FeeRate.from_config(self.settings.config.replay)
        return build_results(
            self.repo.closed_trades_with_fills(), rate, labels=venue_label, current=self._venue,
            accounts={venue: secrets_store.mask(account) for venue, account in self.repo.accounts.items()},
            equity_at=lambda venue, day: self.repo.equity_at(venue, session_open(day)),
            fees_since=self.repo.first_fee_day(), include_left_out=include_left_out, yardstick=self.yardstick)

    def snapshot(self) -> Dict[str, Any]:
        acc = self._account
        cfg = self.settings.config
        return {
            "ts": clock.now_ny().isoformat(),
            "mode": self.mode,
            "connected": bool(self._broker and self._broker.is_connected),
            "armed": self._armed,
            "market_open": clock.is_market_open(),
            "market": clock.market_status(),
            "regime": self.regime.reading(),
            "exit_manager": views.exit_rules(cfg.exit_manager),
            "autopilot": self.autopilot.status(),
            "data": views.data_feed(self.md),
            "venue": self._venue_state(),
            "connection": views.connection_pill(self.mode, self.paper_platform, self.connections),
            "filters": self.filters.as_dict(),
            "strategies_on": len(self.scanner.strategies),
            "quit": self._quit_status(),
            "capital": self.capital_state(),
            "account": views.account(acc, cfg.account, paper=self.mode == "paper") if acc else None,
            "positions": views.positions(acc, self._marks()),
            "untracked": self.untracked_positions(),
            "mismatches": self.position_check.mismatches,
            "other_account": self._other_account_note(),
            "day_trades_5d": self.repo.count_day_trades(5, venue=self._venue),
            "day_trade_limit": cfg.account.max_day_trades_under_threshold,
            "pnl": self._pnl(),
            "scan": self.scan_status(),
        }

    def current_plays(self, full: bool = False) -> List[Dict[str, Any]]:
        """The board's plays as the push sends them (_slim), or whole with ``full``."""
        records: Dict[str, Dict[str, Any]] = {}
        rows = [self._decorate(p, records) for p in self.board.ranked()]
        return rows if full else [self._slim(r) for r in rows]

    def play_row(self, play_id: str) -> Optional[Dict[str, Any]]:
        """One play whole - its explanation and all the evidence - for the row's hover. None once it has
        left the board."""
        p = self.board.get(play_id)
        return None if p is None else self._decorate(p)


def _unmeasured(no_mark: set, no_close: set) -> str:
    """TradingEngine.open_losses_usd's note on the stocks it couldn't measure as it should: the ones the account shows
    no price for, and the ones carried over whose previous close isn't known. "" when there are none."""
    said = []
    if no_close:
        names, one = ", ".join(sorted(no_close)), len(no_close) == 1
        said.append(f"{names} {'was' if one else 'were'} carried over from an earlier session and "
                    f"{'its' if one else 'their'} previous close isn't known, so all "
                    f"{'it has' if one else 'they have'} lost since entry is counted")
    if no_mark:
        names, one = ", ".join(sorted(no_mark)), len(no_mark) == 1
        said.append(f"the account shows no price for {names}, so what {'it is' if one else 'they are'} losing isn't "
                    "counted")
    return "; ".join(said)


def _utc(value: Any) -> Optional[dt.datetime]:
    """An aware UTC datetime from an ISO string or a datetime (naive = UTC); None when there isn't one."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, dt.datetime):
        return None
    return value.replace(tzinfo=dt.timezone.utc) if value.tzinfo is None else value.astimezone(dt.timezone.utc)


def _ordered(rec: Mapping[str, Any]) -> bool:
    """Whether a trade's record (Repository.trade_record) shows the broker had a real order of it: one the order audit
    has it take, or the order its entry filled from."""
    return (any(o.get("action") == "PLACE" and o.get("ok") and o.get("order_id") for o in rec.get("orders") or [])
            or any(f.get("leg") == "ENTRY" and f.get("broker_order_id") for f in rec.get("fills") or []))


def _first_reached(long: bool, prices: Mapping[str, float],
                   bars: Sequence[Tuple[dt.datetime, float, float]]) -> Tuple[str, Optional[dt.datetime]]:
    """Which of a trade's ``prices`` (its stop and target, those given) the ``bars`` (when, low, high) reached first -
    the stop when one candle holds both - and when. ("", None) when none shows either."""
    stop, target = prices.get("stop"), prices.get("target")
    for at, low, high in bars:
        if stop and (low <= stop if long else high >= stop):
            return "stop", at
        if target and (high >= target if long else low <= target):
            return "target", at
    return "", None


def _quote_origin(q: Any) -> Tuple[str, Optional[int]]:
    """Where a quote came from - "stream", "snapshot", or "candle" for a price read off a candle (Quote.source
    empty) - and how many milliseconds old it is by its own time; None when it has no time."""
    at = _utc(getattr(q, "ts", None))
    age = None if at is None else max(0, round((dt.datetime.now(dt.timezone.utc) - at).total_seconds() * 1000))
    return getattr(q, "source", "") or "candle", age


def _order_signature(orders: List[Dict[str, Any]]) -> tuple:
    """What has to change for the dashboard to be told about the working orders. A countdown counts when it
    starts or stops, not by its time: the part-fill cut is worked out again at each look, and the first fill
    it runs from can be noted by the order sync after this loop has already sent the fill."""
    keys = ("order_id", "status", "filled", "remaining", "limit_price", "stop_price", "purpose", "trade_id")

    def row(o: Dict[str, Any]) -> tuple:
        clocks = (o.get("expires_at") is not None, o.get("cut_at") is not None, bool(o.get("calling_off")))
        return tuple(o.get(k) for k in keys) + clocks

    return tuple(sorted((row(o) for o in orders), key=lambda r: str(r[0])))
