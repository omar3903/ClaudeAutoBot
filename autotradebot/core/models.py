"""Plain in-memory data structures passed between engine layers.

These are deliberately framework-free (`dataclass`, not ORM, not pydantic) so
brokers, strategies and the scanner never import the database or the web layer.
Persistence maps them to SQLAlchemy rows in :mod:`autotradebot.persistence`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .enums import (
    AssetClass,
    OrderType,
    PlayStatus,
    Side,
    StrategyKind,
    Timeframe,
    TimeInForce,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# --------------------------------------------------------------------------- #
#  Market data                                                               #
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: float
    ask: float
    last: float
    volume: float = 0.0
    ts: datetime = field(default_factory=_utcnow)
    #: where the broker's quote came from: "stream" or "snapshot" (empty for a price read off a candle).
    #: Not part of its value: the same prices are the same quote wherever they came from
    source: str = field(default="", compare=False)
    #: the sides nobody quoted, "bid" and / or "ask": filled in around the last price, so that whatever shows or
    #: simulates a price has one. An entry takes them for missing - it can't be filled there (engine._chase_check)
    made_up: Tuple[str, ...] = field(default=(), compare=False)

    @property
    def mid(self) -> float:
        if self.bid and self.ask:
            return (self.bid + self.ask) / 2.0
        return self.last


# --------------------------------------------------------------------------- #
#  Account / positions                                                       #
# --------------------------------------------------------------------------- #
@dataclass
class Position:
    symbol: str
    quantity: float                     # signed: negative = short
    avg_price: float
    market_price: float = 0.0           # 0 = the broker gave no price
    asset_class: AssetClass = AssetClass.EQUITY

    @property
    def side(self) -> Side:
        return Side.LONG if self.quantity >= 0 else Side.SHORT

    @property
    def unrealized_pl(self) -> Optional[float]:
        """None while the broker gives no price: a mark of 0 is no total loss."""
        return (self.market_price - self.avg_price) * self.quantity if self.market_price > 0 else None


@dataclass
class Account:
    account_id: str
    equity: float = 0.0                  # net liquidation value
    cash: float = 0.0
    buying_power: Optional[float] = None    # None = the broker reported none; 0 and below = nothing is left
    day_trade_buying_power: float = 0.0
    is_cash_account: bool = False
    round_trips: int = 0                 # broker-reported day trades in last 5 sessions
    positions: List[Position] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)
    ts: datetime = field(default_factory=_utcnow)
    #: the account's own currency. equity / cash / buying_power above are always
    #: USD, because US stocks are sized in dollars; usd_per_base converts one unit
    #: of the account currency to USD (0.0 = no rate known, nothing gets sized)
    base_currency: str = "USD"
    usd_per_base: float = 1.0

    def position(self, symbol: str) -> Optional[Position]:
        for p in self.positions:
            if p.symbol == symbol:
                return p
        return None


# --------------------------------------------------------------------------- #
#  Orders                                                                    #
# --------------------------------------------------------------------------- #
@dataclass
class OrderRequest:
    symbol: str
    side: Side                  # the order's direction: LONG buys, SHORT sells - exits too
    quantity: float
    order_type: OrderType = OrderType.LIMIT
    limit_price: Optional[float] = None
    stop_price: Optional[float] = None
    tif: TimeInForce = TimeInForce.DAY
    asset_class: AssetClass = AssetClass.EQUITY
    is_entry: bool = True                 # entry vs. exit leg
    #: "REGULAR" (RTH only) | "EXTENDED" (pre/post, limit-only) | "SEAMLESS" (both)
    session: str = "REGULAR"
    # Optional bracket children (attached after entry fills, or as OCO)
    take_profit: Optional[float] = None
    stop_loss: Optional[float] = None
    client_tag: str = ""
    #: a one-cancels-all group at the broker, and how a fill in it treats the others (IBKR: 3 = reduce them)
    oca_group: str = ""
    oca_type: int = 0


@dataclass
class Fill:
    order_id: str
    symbol: str
    side: Side
    quantity: float
    price: float
    ts: datetime = field(default_factory=_utcnow)
    commission: float = 0.0
    #: the order's tag (IBKR's orderRef) - ``exit:<trade>`` for an exit the app sent, so a fill can be
    #: put down to the trade it belongs to; empty when the broker doesn't say
    tag: str = ""


@dataclass
class OrderResult:
    order_id: str
    status: str
    symbol: str
    submitted_qty: float
    filled_qty: float = 0.0
    avg_fill_price: float = 0.0
    fills: List[Fill] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)
    message: str = ""
    side: Optional[Side] = None              # the order's direction, when the broker says
    tag: str = ""                            # what it was sent for: a play id, or exit:<trade id>
    order_type: str = ""                     # MARKET | LIMIT | STOP | STOP_LIMIT ..., when the broker says
    limit_price: Optional[float] = None
    stop_price: Optional[float] = None       # a stop order's trigger
    tif: str = ""                            # time in force: DAY | GTC ...
    #: the fees on what it filled, when the broker says - IBKR's commission reports, which come a moment after the
    #: fill (0 till then: the order sync adds them to the record later, Executor._top_up_fees)
    commission: float = 0.0


# --------------------------------------------------------------------------- #
#  Play                                                                      #
# --------------------------------------------------------------------------- #
@dataclass
class Play:
    """A single actionable idea shown in the dashboard.

    ``explanation`` is what the hover pop-up renders; ``rationale`` is the
    one-liner in the table; ``evidence`` holds the raw numbers behind it.
    """

    symbol: str
    side: Side
    strategy: str                        # registry key, e.g. "vwap_reclaim"
    kind: StrategyKind
    timeframe: Timeframe
    entry: float
    stop: float
    targets: List[float] = field(default_factory=list)
    confidence: float = 0.5              # 0..1 from the strategy itself
    score: float = 0.0                   # blended rank score assigned by the scanner
    rationale: str = ""
    explanation: str = ""
    #: the price/behaviour that voids the idea - "if it gets here, the edge is gone"
    invalidation: str = ""
    #: rough probability this edge resolves in our favour (0..1), NOT a promise
    probability: float = 0.5
    evidence: Dict[str, Any] = field(default_factory=dict)
    tags: List[str] = field(default_factory=list)
    asset_class: AssetClass = AssetClass.EQUITY
    sector: str = ""                     # one of data/sectors.py SECTORS
    #: may this idea be entered in the pre / post-market session too?
    extended_hours_ok: bool = False
    #: expected time to exit (minutes if intraday, trading days if swing)
    expected_hold_typical: float = 0.0
    expected_hold_max: float = 0.0

    # sizing hints (filled by the risk module)
    suggested_qty: int = 0
    risk_per_share: float = 0.0
    dollar_risk: float = 0.0
    notional: float = 0.0

    # lifecycle
    id: str = field(default_factory=lambda: _new_id("play"))
    status: PlayStatus = PlayStatus.PROPOSED
    created_at: datetime = field(default_factory=_utcnow)
    expires_at: Optional[datetime] = None
    scan_run_id: Optional[str] = None
    trade_id: Optional[str] = None          # set once this play becomes a trade
    #: why it's probably noise right now (see scanner/noise.py); empty = no flags
    noise: List[str] = field(default_factory=list)
    #: scans in a row that found this setup - for a day play, 5-minute candles when Autopilot counts those
    #: (autopilot.confirm_on_new_candle; see PlayBoard.replace)
    confirmations: int = 1
    #: set on the two legs of a pair trade (see pairs/desk.py) - the pair desk handles their exits
    pair_id: Optional[str] = None

    # ---- convenience ---------------------------------------------------- #
    @property
    def primary_target(self) -> Optional[float]:
        return self.targets[0] if self.targets else None

    @property
    def reward_risk(self) -> float:
        if not self.targets or self.stop == self.entry:
            return 0.0
        reward = abs(self.targets[0] - self.entry)
        risk = abs(self.entry - self.stop)
        return reward / risk if risk else 0.0

    @property
    def is_day_trade(self) -> bool:
        return self.timeframe is Timeframe.INTRADAY

    def to_row(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "symbol": self.symbol,
            "sector": self.sector,
            "side": self.side.value,
            "strategy": self.strategy,
            "kind": self.kind.value,
            "timeframe": self.timeframe.value,
            "entry": round(self.entry, 4),
            "stop": round(self.stop, 4),
            "targets": [round(t, 4) for t in self.targets],
            "reward_risk": round(self.reward_risk, 2),
            "confidence": round(self.confidence, 3),
            "score": round(self.score, 3),
            "rationale": self.rationale,
            "explanation": self.explanation,
            "invalidation": self.invalidation,
            "probability": round(self.probability, 3),
            "evidence": self.evidence,
            "tags": self.tags,
            "suggested_qty": self.suggested_qty,
            "dollar_risk": round(self.dollar_risk, 2),
            "notional": round(self.notional, 2),
            "extended_hours_ok": self.extended_hours_ok,
            "expected_hold_typical": self.expected_hold_typical,
            "expected_hold_max": self.expected_hold_max,
            "expected_hold_unit": "min" if self.timeframe is Timeframe.INTRADAY else "d",
            "status": self.status.value,
            "trade_id": self.trade_id,
            "noise": list(self.noise),
            "confirmations": self.confirmations,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }
