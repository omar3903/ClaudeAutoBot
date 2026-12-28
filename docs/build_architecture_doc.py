"""Build the AutoTradeBot architecture guide: an HTML file with inline-SVG UML diagrams,
rendered to PDF by headless Edge (see build.sh)."""
from __future__ import annotations

import html
import pathlib
import re

OUT = pathlib.Path(__file__).with_name("AutoTradeBot-architecture.html")
ROOT = pathlib.Path(__file__).resolve().parents[1]


def esc(s: str) -> str:
    return html.escape(str(s), quote=True)


# ----------------------------------------------------------------------------------------------
#  A tiny SVG toolkit for UML-style figures
# ----------------------------------------------------------------------------------------------
class Svg:
    FONT = "Segoe UI, Arial, sans-serif"
    MONO = "Consolas, Menlo, monospace"

    def __init__(self, w: int, h: int) -> None:
        self.w, self.h = w, h
        self.parts: list[str] = []

    def rect(self, x, y, w, h, fill="#fff", stroke="#333", rx=3, sw=1, dash=None):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" '
                          f'stroke="{stroke}" stroke-width="{sw}"{d}/>')

    def text(self, x, y, s, size=10, anchor="start", weight="normal", fill="#111", mono=False, italic=False):
        fam = self.MONO if mono else self.FONT
        st = ' font-style="italic"' if italic else ""
        self.parts.append(f'<text x="{x}" y="{y}" font-family="{fam}" font-size="{size}" text-anchor="{anchor}" '
                          f'font-weight="{weight}" fill="{fill}"{st}>{esc(s)}</text>')

    def line(self, x1, y1, x2, y2, stroke="#333", sw=1, dash=None, end=None, start=None):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        me = f' marker-end="url(#{end})"' if end else ""
        ms = f' marker-start="url(#{start})"' if start else ""
        self.parts.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{stroke}" '
                          f'stroke-width="{sw}"{d}{me}{ms}/>')

    def path(self, d, stroke="#333", sw=1, dash=None, end=None, start=None, fill="none"):
        dd = f' stroke-dasharray="{dash}"' if dash else ""
        me = f' marker-end="url(#{end})"' if end else ""
        ms = f' marker-start="url(#{start})"' if start else ""
        self.parts.append(f'<path d="{d}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{dd}{me}{ms}/>')

    # -- a labelled box: bold title, then lines -----------------------------------------------
    def box(self, x, y, w, h, title, lines=(), fill="#fff", stroke="#333", tsize=10.5, lsize=9, mono=False,
            title_fill=None, dash=None, rx=4):
        self.rect(x, y, w, h, fill, stroke, rx=rx, dash=dash)
        if title_fill:
            self.rect(x, y, w, 18, title_fill, stroke, rx=rx)
            self.rect(x, y + 12, w, 6, title_fill, "none", rx=0)
        self.text(x + w / 2, y + 13, title, tsize, "middle", "bold")
        for i, ln in enumerate(lines):
            self.text(x + 7, y + 30 + i * (lsize + 3.5), ln, lsize, mono=mono)
        return (x, y, w, h)

    # -- a UML class box with compartments -----------------------------------------------------
    def uml_class(self, x, y, w, name, attrs=(), methods=(), stereo=None, fill="#fdfdfd", abstract=False):
        ls = 9
        head = 20 if stereo is None else 30
        ha = len(attrs) * (ls + 3) + 6 if attrs else 4
        hm = len(methods) * (ls + 3) + 6 if methods else 4
        h = head + ha + hm
        self.rect(x, y, w, h, fill, "#333", rx=0)
        self.rect(x, y, w, head, "#e8eef8", "#333", rx=0)
        if stereo:
            self.text(x + w / 2, y + 11, f"«{stereo}»", 8.5, "middle", fill="#444")
            self.text(x + w / 2, y + 23, name, 10, "middle", "bold", italic=abstract)
        else:
            self.text(x + w / 2, y + 14, name, 10, "middle", "bold", italic=abstract)
        yy = y + head
        self.line(x, yy, x + w, yy)
        for i, a in enumerate(attrs):
            self.text(x + 5, yy + 12 + i * (ls + 3), a, ls, mono=True)
        yy += ha
        self.line(x, yy, x + w, yy)
        for i, m in enumerate(methods):
            self.text(x + 5, yy + 12 + i * (ls + 3), m, ls, mono=True)
        return (x, y, w, h)

    def label(self, x, y, s, size=8.5, fill="#333", anchor="middle", bg=True):
        if bg:
            tw = len(s) * size * 0.55 + 6
            self.rect(x - tw / 2 if anchor == "middle" else x - 3, y - size, tw, size + 5, "#fff", "none", rx=2)
        self.text(x, y, s, size, anchor, fill=fill)

    def render(self, caption=None, width_pct=100) -> str:
        defs = (
            '<defs>'
            '<marker id="arr" markerWidth="10" markerHeight="8" refX="9" refY="4" orient="auto" markerUnits="strokeWidth">'
            '<path d="M0,0 L10,4 L0,8 z" fill="#333"/></marker>'
            '<marker id="open" markerWidth="10" markerHeight="8" refX="9" refY="4" orient="auto">'
            '<path d="M0,0 L10,4 L0,8" fill="none" stroke="#333"/></marker>'
            '<marker id="tri" markerWidth="12" markerHeight="10" refX="11" refY="5" orient="auto">'
            '<path d="M0,0 L12,5 L0,10 z" fill="#fff" stroke="#333"/></marker>'
            '<marker id="dia" markerWidth="12" markerHeight="8" refX="1" refY="4" orient="auto">'
            '<path d="M1,4 L6,0 L11,4 L6,8 z" fill="#333" stroke="#333"/></marker>'
            '<marker id="odia" markerWidth="12" markerHeight="8" refX="1" refY="4" orient="auto">'
            '<path d="M1,4 L6,0 L11,4 L6,8 z" fill="#fff" stroke="#333"/></marker>'
            '<marker id="crow" markerWidth="12" markerHeight="10" refX="11" refY="5" orient="auto">'
            '<path d="M0,5 L11,0 M0,5 L11,5 M0,5 L11,10" fill="none" stroke="#333"/></marker>'
            '</defs>'
        )
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {self.w} {self.h}" '
               f'width="{width_pct}%" style="max-width:{self.w}px;display:block;margin:0 auto">{defs}'
               + "".join(self.parts) + "</svg>")
        cap = f'<div class="cap">{caption}</div>' if caption else ""
        return f'<div class="fig">{svg}{cap}</div>'


def edge(a, b):
    """Connect two boxes (x, y, w, h) at the closest edge midpoints."""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    acx, acy, bcx, bcy = ax + aw / 2, ay + ah / 2, bx + bw / 2, by + bh / 2
    dx, dy = bcx - acx, bcy - acy
    if abs(dx) * ah > abs(dy) * aw:      # mostly horizontal
        if dx > 0:
            return (ax + aw, acy, bx, bcy)
        return (ax, acy, bx + bw, bcy)
    if dy > 0:
        return (acx, ay + ah, bcx, by)
    return (acx, ay, bcx, by + bh)


def connect(s: Svg, a, b, label=None, dash=None, end="arr", start=None, stroke="#333", offset=0):
    x1, y1, x2, y2 = edge(a, b)
    if abs(x1 - x2) < abs(y1 - y2):
        x1 += offset
        x2 += offset
    else:
        y1 += offset
        y2 += offset
    s.line(x1, y1, x2, y2, stroke, dash=dash, end=end, start=start)
    if label:
        s.label((x1 + x2) / 2, (y1 + y2) / 2 - 3, label)


def elbow(s: Svg, a, b, label=None, dash=None, end="arr", start=None, via="h", stroke="#333", offset=0):
    """A right-angled connector: leave a horizontally (via='h') or vertically (via='v')."""
    x1, y1, x2, y2 = edge(a, b)
    if via == "h":
        y1 += offset
        y2 += offset
        mx = (x1 + x2) / 2
        d = f"M{x1},{y1} L{mx},{y1} L{mx},{y2} L{x2},{y2}"
        lx, ly = mx, (y1 + y2) / 2 - 3
    else:
        x1 += offset
        x2 += offset
        my = (y1 + y2) / 2
        d = f"M{x1},{y1} L{x1},{my} L{x2},{my} L{x2},{y2}"
        lx, ly = (x1 + x2) / 2, my - 3
    s.path(d, stroke, dash=dash, end=end, start=start)
    if label:
        s.label(lx, ly, label)


# ----------------------------------------------------------------------------------------------
#  Figure 1 - the component view
# ----------------------------------------------------------------------------------------------
def fig_components() -> str:
    s = Svg(720, 700)
    # browser
    ui = s.box(20, 15, 680, 58, "Dashboard  (autotradebot/web/  -  index.html, styles.css, 31 ES modules, no build step)",
               ["opens http://127.0.0.1:8787  -  REST calls for actions, a WebSocket for live events (every panel"
                " re-renders from the engine snapshot)"], fill="#f5f9ff", title_fill="#dbe7fb")
    # server
    srv = s.box(20, 100, 680, 58, "FastAPI app  (autotradebot/server/app.py  +  security.py)",
                ["GET/POST /api/*  ->  engine methods           /ws  ->  EventBus queue  ->  JSON events        "
                 "/static  ->  the dashboard files",
                 "same-machine check on every request and on /ws (client, Host, exact Origin, Sec-Fetch-Site, "
                 "X-ATB-Request on writes)"],
                fill="#f5f9ff", title_fill="#dbe7fb")
    connect(s, ui, srv, "HTTP + WebSocket", start=None, end="arr", offset=-120)
    s.line(360 + 120, 158, 360 + 120, 73, end="arr")
    s.label(480, 90, "events, snapshots")

    # engine
    s.rect(20, 185, 680, 300, "#fbfbf6", "#333", rx=6)
    s.text(360, 203, "TradingEngine  (autotradebot/engine/engine.py + mixins)  -  one object, 11 background threads",
           11, "middle", "bold")
    s.text(360, 217, "ResearchOps · JournalOps · PairsOps · CapitalOps · QuitOps  (mixins)      "
                     "EventBus (core/eventbus.py) carries every change to the dashboard", 8.5, "middle", fill="#444")
    cw, ch = 150, 62
    cols = [40, 210, 380, 550]
    r1, r2 = 228, 305
    sc = s.box(cols[0], r1, cw, ch, "Scanner", ["scanner/  full scan 08:30,", "gap check 09:15, cycles 5 min,",
                                              "DayWatchlist, evaluate()"], lsize=8.5)
    bd = s.box(cols[1], r1, cw, ch, "PlayBoard", ["engine/board.py", "the plays on the dashboard,",
                                                "ranked, kept across a restart"], lsize=8.5)
    ap = s.box(cols[2], r1, cw, ch, "AutoPilot", ["execution/autopilot.py", "gates a play, caps, daily",
                                                "loss stop, proof rule"], lsize=8.5)
    ex = s.box(cols[3], r1, cw, ch, "Executor + ExitManager", ["execution/  orders in,",
                                                              "stops / targets / trailing,", "scale-out, EOD flatten"],
               lsize=8.5)
    pr = s.box(cols[0], r2, cw, ch, "PairDesk", ["pairs/  cointegrated pairs,", "z-score bands, both legs"],
               lsize=8.5)
    sg = s.box(cols[1], r2, cw, ch, "SignalService", ["signals/  SEC Form 4, 8-K,", "IBKR / Finnhub news, FinBERT,",
                                                    "X and Reddit (shown only)"], lsize=8.5)
    rp = s.box(cols[2], r2, cw, ch, "ReplayRunner", ["research/  backtest with", "costs + held-out third,",
                                                   "worker processes"], lsize=8.5)
    jn = s.box(cols[3], r2, cw, ch, "Journal + MarketRegime", ["research/journal.py 16:15 review,",
                                                              "movers report; SPY Markov", "switching (calm/turbulent)"],
               lsize=8.5)
    s.text(360, 400, "shared services inside the engine", 8.5, "middle", italic=True, fill="#555")
    md = s.box(40, 408, 200, 62, "MarketData + DailyBarStore", ["data/market_data.py, data/bars.py",
                                                               "daily candles cached as data/bars/*.pkl",
                                                               "5-min candles, quotes, streams, pre-market"], lsize=8.5)
    rep = s.box(260, 408, 200, 62, "Repository  (persistence/)", ["SQLAlchemy ORM: trades, fills, plays,",
                                                                  "reviews, news, pair trades ...",
                                                                  "auto ADD COLUMN migration"], lsize=8.5)
    cn = s.box(480, 408, 200, 62, "Connections + brokers", ["engine/connections.py  ->  brokers/",
                                                            "IbkrBroker (ib_async, own asyncio thread)",
                                                            "PaperBroker (simulator on IBKR prices)"], lsize=8.5)
    connect(s, srv, (20, 185, 680, 300), "method calls / snapshot()", end="arr", offset=-200)

    # below: outside world
    gw = s.box(480, 510, 200, 50, "IB Gateway  (127.0.0.1:4002 / 4001)", ["Interactive Brokers: quotes, candles,",
                                                                          "news, account, orders"], lsize=8.5,
               fill="#fff7e6")
    db = s.box(260, 510, 200, 50, "SQLite  data/autotradebot.sqlite", ["(MySQL if DATABASE_URL is set)",
                                                                       "14 tables - see figure 6"], lsize=8.5,
               fill="#f0fff0")
    fs = s.box(40, 510, 200, 50, "Files under data/", ["bars/, cache/, watchlists/, journal/,",
                                                       "research/, signals/, runtime.json"], lsize=8.5,
               fill="#f0fff0")
    connect(s, cn, gw, "TCP socket (ib_async)")
    connect(s, rep, db, "SQL")
    connect(s, md, fs, "pickle / JSON")
    ext = s.box(40, 590, 640, 82, "External HTTP sources (requests)", [
        "SEC EDGAR: company financials (companyfacts), Form 4 insider trades, 8-K earnings dates      "
        "Nasdaq Trader: the list of US stocks and ADRs",
        "ECB: reference exchange rates (fallback for FX)      Finnhub (optional, with a key): company news, "
        "earnings calendar",
        "ApeWisdom: how often Reddit names a stock      Adanos (optional, with a key): what X and Reddit say about "
        "stocks, and in what tone",
        "Hugging Face (optional): the FinBERT model for headline sentiment, downloaded once"], lsize=8.5,
        fill="#fff")
    s.line(140, 590, 140, 470, end="arr", dash="4,3")
    s.line(310, 590, 310, 367, end="arr", dash="4,3")
    s.label(225, 585, "listings, financials, FX", 8)
    s.label(395, 585, "filings, news, calendar", 8)
    return s.render("Figure 1 - Components: the browser, the FastAPI server, the engine and its services, "
                    "and where data comes from and goes to.")


# ----------------------------------------------------------------------------------------------
#  Figure 2 - the class diagram
# ----------------------------------------------------------------------------------------------
def fig_classes() -> str:
    s = Svg(720, 1010)

    def vtext(x, y, t, size=8):
        s.parts.append(f'<text x="{x}" y="{y}" font-family="{Svg.FONT}" font-size="{size}" fill="#333" '
                       f'text-anchor="middle" transform="rotate(-90 {x} {y})">{esc(t)}</text>')

    eng = s.uml_class(20, 20, 230, "TradingEngine",
                      ["repo: Repository", "md: MarketData", "connections: Connections", "scanner: Scanner",
                       "board: PlayBoard", "autopilot: AutoPilot", "executor: Executor", "exit_manager: ExitManager",
                       "pairs: PairDesk", "signals: SignalService", "replay: ReplayRunner", "journal: Journal",
                       "model: Scorer", "regime: MarketRegime", "mode: paper | live",
                       "filters, strategy_overrides, capital"],
                      ["start() / stop()", "snapshot() -> dict", "request_scan(kind)", "assess_play(id) -> dict",
                       "approve_play(id) / reject_play(id)", "close_position(trade_id)", "set_autopilot(**kw)",
                       "set_filters(...) / set_strategy(key, ...)", "untracked_positions() / close_untracked()"])
    mix = s.box(20, 400, 230, 62, "«mixins»  ResearchOps  JournalOps",
                ["PairsOps  CapitalOps  QuitOps  (engine/*_ops.py)",
                 "start_replay(), strategy_record(), review_session(),",
                 "enter_pair(), set_capital(), begin_quit() ..."], lsize=8.5, fill="#f7f7f7")
    s.line(135, 400, 135, eng[1] + eng[3], end="tri")

    scn = s.uml_class(280, 20, 200, "Scanner",
                      ["md: MarketData", "symbols: SymbolMaster", "listings: UsListings",
                       "fundamentals: SecEdgarFundamentals", "strategies: list[Strategy]", "watchlist: DayWatchlist"],
                      ["run_full(scan) -> ScanResult", "run_cycle(fast) -> ScanResult", "run_gappers()",
                       "run_plays(symbols)"])
    wl = s.uml_class(280, 205, 200, "DayWatchlist",
                     ["session, hot: list[Candidate]", "queues: sector -> [Candidate]", "decisions"],
                     ["build(...)", "next_picks(n, sectors)", "apply_cycle(heat, picks, kept)",
                      "apply_gappers(...)", "save() / load_latest()"])
    strat = s.uml_class(510, 20, 195, "Strategy", ["key, title, thesis", "kind: TECHNICAL | FUNDAMENTAL",
                                                   "timeframe: INTRADAY | SWING", "style, tod_profile",
                                                   "params, weight"],
                        ["generate(ctx) -> list[Play]", "_mk_play(...)  (geometry floors)"], stereo="abstract",
                        abstract=True)
    sub = s.box(510, 175, 195, 50, "23 concrete setups",
                ["technical.py (14)  patterns.py (3)  insider.py (1)", "statistical.py (2)  fundamental.py (3)"], lsize=8.5,
                fill="#f7f7f7")
    s.line(607, 175, 607, strat[1] + strat[3], end="tri")
    ctx = s.uml_class(510, 245, 195, "StrategyContext",
                      ["symbol, intraday, daily: DataFrame", "quote, fundamentals, peers",
                       "activity, signals, market, news", "records, premarket, shared"],
                      ["daily_atr, vwap_series (memo)", "levels(), opening_range(m)",
                       "calibrated_probability(...)"])
    play = s.uml_class(510, 400, 195, "Play", ["symbol, side, strategy, kind", "timeframe, entry, stop, targets",
                                               "confidence, probability, score", "noise: list, confirmations",
                                               "suggested_qty, dollar_risk", "status: PlayStatus, trade_id"],
                       [], stereo="dataclass")
    # the scanner calls the strategies; a strategy reads its context and creates plays (gutter routes)
    s.line(480, 60, 510, 60, end="arr", dash="4,3")
    s.label(495, 52, "generate()", 7.5)
    s.path("M510,100 L490,100 L490,300 L510,300", end="arr", dash="4,3")
    vtext(485, 200, "reads")
    s.path("M510,115 L500,115 L500,440 L510,440", end="arr", dash="4,3")
    vtext(497, 370, "creates")
    # ownership: the diamond sits at the owner
    s.line(280, 90, 250, 90, end="dia")
    s.line(380, 205, 380, scn[1] + scn[3], end="dia")

    ap = s.uml_class(280, 380, 200, "AutoPilot",
                     ["enabled, dry_run, trade_types", "min_confidence, min_reward_risk",
                      "require_proven, min_confirmations", "max_auto_positions / per day",
                      "max_daily_loss_pct, max_giveback_pct",
                      "rolling_loss_pct / sessions"],
                     ["consider(plays) -> actions", "_pre_gate(play) -> reason | None",
                      "proof_missing(strategy)", "daily_loss_reason(equity)", "verdict(play) -> str"])
    exe = s.uml_class(280, 590, 200, "Executor",
                      ["broker: BrokerAdapter", "repo: Repository", "_pending: order -> _Pending"],
                      ["execute_play(play, account)", "close_trade(id, reason, qty)",
                       "sync_open_orders()", "adopt_working_orders()", "close_untracked(symbol)"])
    xm = s.uml_class(280, 760, 200, "ExitManager",
                     ["repo, executor, quote_fn, cfg", "RETRY_DELAYS_S"],
                     ["run_once() -> exits", "_manage(trade) -> exit | None", "_scale_out(...)"])
    s.line(380, ap[1] + ap[3], 380, 590, end="arr", dash="4,3")
    s.text(386, ap[1] + ap[3] + 15, "approve -> execute", 7.5)
    s.line(380, 760, 380, exe[1] + exe[3], end="arr", dash="4,3")
    s.text(386, 752, "close_trade()", 7.5)
    s.line(280, 420, 250, 420, end="dia")
    s.line(250, 400, 250, 420 - 1, stroke="none")

    ba = s.uml_class(510, 590, 195, "BrokerAdapter",
                     ["name, paper: bool", "supports_bracket_native"],
                     ["connect() / close()", "get_account() -> Account", "get_quote(symbol) -> Quote",
                      "place_order(req) -> OrderResult", "place_bracket(...)", "cancel_order(id)",
                      "get_fills(symbol)"], stereo="abstract", abstract=True)
    ib = s.box(510, 790, 92, 62, "IbkrBroker", ["ib_async on its", "own asyncio", "loop thread"], lsize=8.5)
    pb = s.box(613, 790, 92, 62, "PaperBroker", ["simulator,", "fills on IBKR", "prices"], lsize=8.5)
    s.line(556, 790, 556, 770)
    s.line(659, 790, 659, 770)
    s.line(556, 770, 659, 770)
    s.line(607, 770, 607, ba[1] + ba[3], end="tri")
    s.line(480, 650, 510, 650, end="arr", dash="4,3")
    s.label(495, 664, "orders", 7.5)

    repo = s.uml_class(20, 590, 230, "Repository",
                       ["(SQLAlchemy session per call)"],
                       ["record_scan() / record_play()", "open_trade(play, fill, qty, ...)",
                        "reduce_trade(id, qty, price, ...)", "close_trade(id, price, reason, ...)",
                        "open_trades() / trades_on(day)", "save_review() / pnl_summary()",
                        "create_pair_trade() / update_pair_trade()"])
    s.line(280, 640, 250, 640, end="arr", dash="4,3")
    s.label(265, 654, "books", 7.5)
    md = s.uml_class(20, 800, 230, "MarketData",
                     ["source: PriceSource (the broker)", "bars: DailyBarStore"],
                     ["update_daily(symbols, through)", "daily_frame(symbol)", "intraday(symbols) (5-min)",
                      "premarket(symbols)", "quote(symbol)"])
    s.path("M280,120 L262,120 L262,840 L250,840", end="arr", dash="4,3")
    vtext(258, 560, "Scanner reads MarketData")

    bus = s.uml_class(510, 880, 195, "EventBus", ["queues: asyncio.Queue[]"],
                      ["publish(topic, **payload)", "add_queue(q) / remove_queue(q)"])
    sc = s.uml_class(280, 880, 200, "Scorer  (research/model.py)",
                     ["bundle: model + calibrator + columns"],
                     ["score(features) -> {p, id, usable}", "card: the walk-forward verdict"])
    s.text(20, 990, "Notation: a filled diamond = composition (the owner's end); a hollow triangle = inheritance; "
                    "a dashed arrow = a call or dependency.", 8.5, fill="#555")
    return s.render("Figure 2 - Class diagram of the core: the engine and what it owns, the scanner and the "
                    "strategies, the trade path, the broker interface and the persistence layer.")


# ----------------------------------------------------------------------------------------------
#  Figure 3 - the entity-relationship diagram
# ----------------------------------------------------------------------------------------------
def fig_er() -> str:
    s = Svg(720, 790)

    def ent(x, y, w, name, cols, fill="#fff"):
        ls = 8.5
        h = 20 + len(cols) * (ls + 3) + 6
        s.rect(x, y, w, h, fill, "#333", rx=0)
        s.rect(x, y, w, 20, "#e8f5e9", "#333", rx=0)
        s.text(x + w / 2, y + 14, name, 10, "middle", "bold")
        for i, c in enumerate(cols):
            s.text(x + 5, y + 32 + i * (ls + 3), c, ls, mono=True)
        return (x, y, w, h)

    sr = ent(20, 20, 200, "scan_runs", ["id  PK", "kind (full/cycle/fast/wide/close)", "started_at, finished_at",
                                        "universe_size, scanned, n_plays", "hot (JSON), elapsed_s"])
    pl = ent(260, 20, 200, "play_logs", ["id  PK", "scan_run_id  FK -> scan_runs", "symbol, side, strategy, kind",
                                         "timeframe, entry, stop, targets", "reward_risk, confidence, score",
                                         "probability, evidence (JSON)", "noise (JSON), confirmations",
                                         "status, decided_at, decided_by"])
    tr = ent(500, 20, 200, "trades", ["id  PK", "play_id  FK -> play_logs (0..1)", "symbol, side, strategy, kind",
                                      "timeframe, broker (venue), status", "quantity, initial_quantity",
                                      "entry_price, entry_time", "stop_price, target_price, target2",
                                      "initial_stop/target, hwm_price", "managed_exit, expected_exit_at",
                                      "exit_price, exit_time, exit_reason", "fees, realized_pl, r_multiple",
                                      "mae, mfe, mfe_at, banked_pl", "submitted_at, entry_context (JSON)",
                                      "is_day_trade, session_date", "pair_id  (-> pair_trades)",
                                      "account, excluded, excluded_note"])
    fl = ent(500, 312, 200, "fills", ["id  PK (autoincrement)", "trade_id  FK -> trades", "broker_order_id, ts",
                                      "side, leg (ENTRY/EXIT)", "quantity, price, commission"])
    pt = ent(260, 312, 200, "pair_trades", ["id  PK", "pair (FIRST/SECOND), side", "status, venue, by",
                                            "hedge, half_life, entry_z, band_z", "stop_z, exit_z, time_stop_days",
                                            "qty_first, qty_second", "trade_first_id, trade_second_id",
                                            "realized_pl, r_multiple, model"])
    s.line(220, 60, 260, 60, end="crow")
    s.label(240, 52, "1 : n", 8)
    s.line(460, 60, 500, 60, end="arr")
    s.label(480, 52, "1 : 0..1", 8)
    s.line(600, tr[1] + tr[3], 600, 312, end="crow")
    s.label(620, 302, "1 : n", 8)
    s.path("M400,312 L400,190 L500,190", end="arr", dash="4,3")
    s.path("M420,312 L420,205 L500,205", end="arr", dash="4,3")
    s.label(450, 184, "two legs", 8)

    ac = ent(20, 200, 200, "account_snapshots", ["id  PK", "ts, broker", "equity, cash, buying_power",
                                                  "day_trades_5d, open_positions", "unrealized_pl, realized_pl_day"])
    oa = ent(20, 330, 200, "order_audit", ["id  PK", "ts, play_id, trade_id, broker", "action (PLACE/CANCEL/...)",
                                            "request, response (JSON)", "ok, message"])
    dr = ent(20, 445, 200, "daily_reviews", ["session_date  PK", "trades, total_r, realized_pl",
                                              "mistakes, review (JSON)"])
    nw = ent(260, 482, 200, "news_items", ["key  PK", "symbol, source, provider, kind", "headline, url, ref, items",
                                            "published_at", "sentiment, sentiment_conf"])
    it = ent(500, 432, 200, "insider_trades", ["accession + line  PK", "symbol, issuer_*, owner_*",
                                                "role, title, code (P/S)", "trade_date, shares, price",
                                                "planned, direct, offering, filed"])
    fr = ent(500, 567, 200, "filings_read", ["accession  PK", "form, filed, trades, read_at"])
    so = ent(500, 632, 200, "social_readings", ["day + part + source + symbol  PK", "read_at, mentions, spread",
                                                 "tone, bull, bear", "attention, usual"])
    st = ent(20, 560, 200, "sim_trades", ["id  PK, run_id, ran_at", "strategy, symbol, side, timeframe",
                                           "entered_at, exited_at, entry, exit", "r, exit_reason, mfe_r, held_out",
                                           "features (JSON), feature_schema"], fill="#f3f0ff")
    sh = ent(260, 612, 200, "shadow_trades", ["play_id  PK (-> play_logs)", "session_date, symbol, strategy",
                                               "seen_at, passed_checks, filled", "entered_at, exited_at, r, mfe_r",
                                               "exit_reason, features (JSON)"], fill="#f3f0ff")
    s.path(f"M260,640 L245,640 L245,60 L{pl[0]},60", dash="4,3", end="arr")
    s.parts.append(f'<text x="241" y="400" font-family="{Svg.FONT}" font-size="7.5" fill="#333" text-anchor="middle" '
                   'transform="rotate(-90 241 400)">one per play not taken</text>')
    s.text(20, 750, "Money columns use a NUMERIC(20,6) type; JSON columns hold dicts/lists. Missing columns are added "
                    "at start-up (persistence/db.py _add_missing_columns).", 8.5, fill="#555")
    s.text(20, 764, "Shaded: what a model learns from (research/dataset.py) - with trades.entry_context, the three "
                    "populations of the learning guide.", 8.5, fill="#555")
    return s.render("Figure 6 - The database (persistence/models_orm.py): fourteen tables, SQLite by default.")


# ----------------------------------------------------------------------------------------------
#  Figure 4 - the life of a play (sequence diagram)
# ----------------------------------------------------------------------------------------------
def fig_sequence() -> str:
    lifelines = ["scan-loop\n(thread)", "Scanner", "MarketData\n/ IBKR", "Strategy\n(x23)", "PlayBoard",
                 "AutoPilot", "Engine\nassess_play", "Executor", "Broker", "Repository", "sync-loop\nExitManager",
                 "EventBus\n-> browser"]
    n = len(lifelines)
    gap = 58
    x0 = 40
    s = Svg(720, 640)
    xs = [x0 + i * gap for i in range(n)]
    for x, name in zip(xs, lifelines):
        lines = name.split("\n")
        s.rect(x - 26, 10, 52, 30, "#e8eef8", "#333", rx=3)
        for j, ln in enumerate(lines):
            s.text(x, 22 + j * 11 - (5 if len(lines) > 1 else 0), ln, 7.5, "middle", "bold")

    y = [60]

    def msg(a, b, label, dash=None, ret=False):
        yy = y[0]
        xa, xb = xs[a], xs[b]
        if a == b:
            s.path(f"M{xa},{yy} L{xa + 22},{yy} L{xa + 22},{yy + 14} L{xa + 1},{yy + 14}", end="arr",
                   dash="3,2" if dash else None)
            if a >= len(lifelines) - 2:                 # no room on the right: written on the left
                s.label(xa - 78, yy + 10, label, 7.5)
            else:
                s.text(xa + 26, yy + 10, label, 7.5)
            y[0] += 26
            return
        mid = (xa + xb) / 2
        s.label(mid, yy - 4, label, 7.5)                # first: its white backing would hide the arrow
        s.line(xa, yy, xb, yy, end="open" if ret else "arr", dash="3,2" if (dash or ret) else None)
        y[0] += 20

    def note(text, ytop=None):
        yy = y[0]
        s.rect(60, yy - 8, 600, 14, "#fffbe6", "#c9b26b", rx=2)
        s.text(360, yy + 2, text, 7.5, "middle", italic=True)
        y[0] += 18

    note("every 5 s the scan loop asks _due_scan(): full at 08:30, gap check at 09:15, a cycle every 5 min, "
         "a fast hot-list cycle every 60 s, a board refresh every 15 s")
    msg(0, 1, "run_cycle(fast=False)")
    msg(1, 4, "hot list + 2 buffer names per sector", dash=True)
    msg(1, 2, "intraday(symbols) - 5-min candles")
    msg(2, 2, "history_many() cached / IBKR")
    msg(2, 1, "DataFrames", ret=True)
    msg(1, 3, "evaluate(): generate(ctx) for each strategy")
    msg(3, 3, "_mk_play(): entry, stop, targets, odds")
    msg(3, 1, "list[Play]  (+ noise flags, readings, score)", ret=True)
    msg(1, 4, "board.replace(plays)")
    msg(4, 11, "plays.updated, plays.changes")
    msg(4, 9, "record_play() for each new play")
    note("Autopilot runs on every board update (execution/autopilot.py consider())")
    msg(4, 5, "consider(plays) - highest score first")
    msg(5, 5, "loss stops? pacing? _gate(), caps")
    msg(5, 5, "proof_missing(strategy) - the replay record")
    msg(5, 6, "assess_play(id): session, PDT, sizing, R:R")
    msg(6, 6, "size_play(): 1% risk, half-Kelly, caps")
    msg(6, 5, "{ok, can_execute, qty}", ret=True)
    msg(5, 6, "approve_play(id): last look at the quote")
    msg(6, 7, "execute_play(play, account)")
    msg(7, 8, "place_order / place_bracket(entry, target, stop)")
    msg(8, 7, "OrderResult (FILLED or WORKING)", ret=True)
    msg(7, 9, "open_trade(...)  -> trades row + fill")
    msg(7, 11, "autopilot.entered, play.decided")
    note("from here the sync loop (every 4 s, and about 1 s after a streamed tick in regular hours) owns the "
         "position: order sync, then the exit manager")
    msg(10, 8, "get_quote(symbol)")
    msg(10, 10, "_manage(): stop? target? time? trail?")
    msg(10, 7, "close_trade(id, reason[, qty])")
    msg(7, 8, "place_order(exit)")
    msg(7, 9, "close_trade() / reduce_trade()")
    msg(10, 11, "exit.triggered / exit.scaled / trade.closed")
    note("the snapshot loop (30 s) re-reads the account and reconciles records against the broker's positions")
    bottom = y[0] + 6
    for x in xs:
        s.parts.insert(0, f'<line x1="{x}" y1="40" x2="{x}" y2="{bottom}" stroke="#999" stroke-dasharray="4,3"/>')
    s.h = bottom + 6
    return s.render("Figure 4 - Sequence: from a scan cycle to an order and, later, to the exit that closes it.")


# ----------------------------------------------------------------------------------------------
#  Figure 5 - threads and loops
# ----------------------------------------------------------------------------------------------
def fig_threads(journal_s, pairs_s) -> str:
    s = Svg(720, 590)
    s.rect(15, 15, 690, 560, "#fbfbfb", "#333", rx=6)
    s.text(360, 33, "One process:  python run.py  ->  uvicorn (asyncio main thread)  ->  create_app()  ->  "
                    "TradingEngine.start()", 10.5, "middle", "bold")
    main = s.box(30, 48, 320, 60, "Main thread - uvicorn / asyncio",
                 ["FastAPI request handlers (engine calls run in a", "thread pool), the WebSocket fan-out of "
                  "EventBus events"], lsize=8.5, fill="#eef4ff")
    ibt = s.box(370, 48, 320, 60, "IBKR loop thread  (brokers/ibkr_adapter.py _IBSession)",
                ["the only place ib_async runs; other threads call", "session.call(fn, timeout) / run_coro() "
                 "and wait"], lsize=8.5, fill="#fff3e0")
    rows = [
        ("scan-loop", "every 5 s: _due_scan() -> run the scan that is due (full / gappers / close / "
                      "cycle / wide / fast / plays); a scan runs on this thread"),
        ("sync-loop", "every 4 s: executor.sync_open_orders(), exit_manager.run_once(), quit progress; in regular "
                      "hours the exits again ~1 s after a tick"),
        ("snapshot-loop", "every 30 s (10 s while day-trading): connections.refresh(), Gateway watch, "
                          "get_account(), reconcile records, publish account.snapshot"),
        ("orders-loop", "every 5 s: the list of orders working at the broker, for the dashboard"),
        ("signals-loop", "every 15 s: SEC Form 4 feed (3 min), news (15 min), Finnhub calendar (6 h), social media at "
                         "its own times"),
        ("journal-loop", f"every {journal_s:.0f} s: earnings-ahead warnings on positions; the 16:15 review "
                         "when due (+ the movers report)"),
        ("pairs-loop", f"every {pairs_s:.0f} s: refresh the pair list after a new session, watch z-scores, "
                       "manage open pairs"),
        ("stream-loop", "every 5 s, and on a new board or order: IBKR streams on the positions, the plays, then "
                        "the watch tier, within execution.stream_lines"),
        ("price-push", "woken by a streamed tick: the prices that moved, to the dashboard as prices.tick, "
                       "at most once a second"),
        ("candle-loop", "every minute + 0.25 s: close the live candles built from the streamed ticks; queue the "
                        "candle-close check"),
        ("live-scan", "every 60 s in regular hours: IBKR's % gainers / % losers / hot-by-volume scans "
                      "-> the watch tier"),
    ]
    y = 125
    s.text(30, y - 4, "Engine daemon threads (engine.start())", 9.5, weight="bold")
    for name, desc in rows:
        s.rect(30, y + 4, 110, 22, "#e8eef8", "#333", rx=3)
        s.text(85, y + 19, name, 9, "middle", "bold", mono=True)
        s.rect(150, y + 4, 540, 22, "#fff", "#333", rx=3)
        s.text(156, y + 19, desc, 8, fill="#222")
        y += 30
    rp = s.box(30, y + 12, 320, 62, "replay thread (research/runner.py)", [
        "after the morning's full scan, or by hand; ProcessPoolExecutor,", "cpu-2 workers, one job per stock "
        "(day trades: 10 sessions each);", "results -> data/research/replay.json + replay_runs.jsonl"],
        lsize=8.5, fill="#f3f0ff")
    s.box(370, y + 12, 320, 62, "shared state and locks", [
        "_scan_lock, _orders_lock, _quit_lock, _switch_lock (RLock);", "the board and watchlist under their "
        "own locks; each loop sleeps", "on _stop or a wake event, and stop() sets them all"], lsize=8.5)
    return s.render("Figure 3 - Threads: everything runs in one Python process; the engine's loops are "
                    "daemon threads, the replay uses worker processes.")


# ----------------------------------------------------------------------------------------------
#  Figure 6 - state machines
# ----------------------------------------------------------------------------------------------
def fig_states() -> str:
    s = Svg(720, 360)

    def st(x, y, name, w=96, fill="#fff"):
        s.rect(x, y, w, 26, fill, "#333", rx=13)
        s.text(x + w / 2, y + 17, name, 9, "middle", "bold")
        return (x, y, w, 26)

    s.text(20, 22, "Play (core/enums.py PlayStatus)", 10, weight="bold")
    s.parts.append('<circle cx="30" cy="55" r="6" fill="#333"/>')
    a = st(50, 42, "PROPOSED")
    b = st(190, 42, "ACCEPTED")
    c = st(330, 42, "SUBMITTED")
    d = st(470, 42, "WORKING")
    e = st(610, 42, "FILLED", fill="#e8f5e9")
    s.line(36, 55, 50, 55, end="arr")
    s.line(146, 55, 190, 55, end="arr")
    s.label(168, 50, "approve", 7.5)
    s.line(286, 55, 330, 55, end="arr")
    s.label(308, 50, "order sent", 7.5)
    s.line(426, 55, 470, 55, end="arr")
    s.line(566, 55, 610, 55, end="arr")
    s.label(588, 50, "fill", 7.5)
    s.path("M378,42 C420,10 560,10 640,42", end="arr")
    s.label(510, 22, "immediate fill (marketable / simulator)", 7.5)
    r = st(50, 100, "REJECTED", fill="#fdecea")
    x = st(190, 100, "EXPIRED", fill="#fdecea")
    k = st(470, 100, "CANCELED", fill="#fdecea")
    er = st(330, 100, "ERROR", fill="#fdecea")
    s.line(98, 68, 98, 100, end="arr")
    s.label(120, 88, "reject / filters", 7.5)
    s.path("M120,68 L238,100", end="arr")
    s.label(250, 84, "aged out", 7.5)
    s.line(378, 68, 378, 100, end="arr")
    s.label(400, 88, "broker error", 7.5)
    s.line(518, 68, 518, 100, end="arr")
    s.label(545, 88, "cancelled", 7.5)
    s.text(610, 118, "FILLED -> a trades row (OPEN)", 8, fill="#444")

    s.text(20, 165, "Trade (persistence: trades.status) and what the exit manager does to it", 10, weight="bold")
    s.parts.append('<circle cx="30" cy="200" r="6" fill="#333"/>')
    o = st(50, 187, "OPEN", 90)
    p = st(240, 187, "OPEN, reduced", 110, fill="#fff8e1")
    z = st(450, 187, "CLOSED", 90, fill="#e8f5e9")
    s.line(36, 200, 50, 200, end="arr")
    s.line(140, 200, 240, 200, end="arr")
    s.label(190, 194, "target-1: scale out 50%", 7.5)
    s.line(350, 200, 450, 200, end="arr")
    s.label(400, 194, "stop / target / time", 7.5)
    s.path("M95,213 C150,262 400,262 470,213", end="arr")
    s.label(280, 258, "stop, target, trailing-stop, eod-flatten, time-stop, manual, quit", 7.5)
    s.rect(50, 275, 640, 72, "#fffbe6", "#c9b26b", rx=3)
    s.text(60, 290, "While OPEN, every 4 s (_manage): update MFE/MAE and the high-water mark; exit at the stop or "
                    "target; flatten day trades 10 min before the close;", 8)
    s.text(60, 304, "close swings after 10 days; once +1.3R move the stop to lock +0.3R; past +2R trail the stop at "
                    "half the gain. The stop never crosses the current price.", 8)
    s.text(60, 318, "A record whose position disappears at the broker is settled from its fills there, else on a noted "
                    "estimate (_settle_gone), never deleted on a stale answer.", 8)
    s.text(60, 332, "Shares with no record are listed on the blotter and can be closed by hand; an entry that "
                    "filled while the app was off is booked from the broker's executions.", 8)
    s.text(560, 320, "", 1)
    return s.render("Figure 5 - State machines: a play's status and a trade's life under the exit manager.")


# ----------------------------------------------------------------------------------------------
#  Figure 7 - the research loop
# ----------------------------------------------------------------------------------------------
def fig_research() -> str:
    s = Svg(720, 420)
    a = s.box(20, 30, 200, 70, "Replay (backtest)", ["research/replay.py + runner.py",
                                                    "5-bps slippage, IBKR commission,", "latest third held out"],
              lsize=8.5, fill="#f3f0ff")
    b = s.box(260, 30, 200, 70, "Records per strategy", ["trades, win rate, expectancy R,",
                                                        "out_of_sample block,", "learned noise skips"],
              lsize=8.5, fill="#f3f0ff")
    c = s.box(500, 30, 200, 70, "Autopilot proof rule", ["n >= 30, R >= +0.05 net of drift,",
                                                        "held-out R > 0, luck p <= 0.10,", "costs <= 1/3 of the edge"],
              lsize=8.5, fill="#fff3e0")
    d = s.box(20, 170, 200, 70, "Live trades + journal", ["research/journal.py, movers.py",
                                                         "16:15 review: mistakes, shadows,", "lessons, market movers"],
              lsize=8.5, fill="#e8f5e9")
    e = s.box(260, 170, 200, 70, "Evidence weights", ["research/weights.py",
                                                     "multiplier 0.5-1.5 per strategy,", "live trades count double"],
              lsize=8.5, fill="#e8f5e9")
    f = s.box(500, 170, 200, 70, "Calibrated odds + sizing", ["pooled_odds() blends a play's own",
                                                              "odds with the record; half-Kelly", "caps the risk %"],
              lsize=8.5, fill="#e8f5e9")
    connect(s, a, b, "records")
    connect(s, b, c, "proof")
    connect(s, d, e, "live R")
    connect(s, b, e, "replay side", offset=0)
    connect(s, e, f, "weights")
    s.path("M600,170 L600,100", end="arr")
    s.label(640, 140, "records -> odds", 8)
    s.path("M120,170 L120,100", end="arr", dash="4,3")
    s.label(150, 140, "same exit rules", 8)
    g = s.box(20, 300, 200, 70, "Significance", ["research/significance.py: bootstrap,",
                                                "reality check, SQN, marble bag,", "drift and cost per trade"],
              lsize=8.5, fill="#f3f0ff")
    h = s.box(260, 300, 200, 70, "Meta-label model", ["research/model.py: boosted trees,",
                                                    "purged walk-forward verdict,", "retrained nightly, shadow first"],
              lsize=8.5, fill="#e3f2fd")
    i = s.box(500, 300, 200, 70, "Execution quality", ["the quote at the decision, the fill",
                                                     "against it (slippage bps), the", "spread gate, entry time-outs"],
              lsize=8.5, fill="#e3f2fd")
    s.path("M120,300 L120,240", end="none", stroke="none")
    s.path("M60,300 L60,250 L8,250 L8,65 L20,65", end="arr", dash="4,3")
    s.label(40, 270, "judges", 8)
    connect(s, d, h, "rows", offset=0)
    s.path("M360,300 L360,240", end="none", stroke="none")
    s.path("M600,300 L600,240", end="arr", dash="4,3")
    s.label(650, 275, "real costs", 8)
    s.text(20, 400, "Kept in the database, data/research/ and data/journal/; shown in the Strategies panel and on the "
                    "Reports and Results pages.", 8.5, fill="#555")
    return s.render("Figure 7 - The evidence loop: the replay proves a setup, live results re-weight it, "
                    "and both calibrate the odds the live plays state.")


# ----------------------------------------------------------------------------------------------
#  The document
# ----------------------------------------------------------------------------------------------
CSS = """
@page { size: A4; margin: 15mm 14mm 16mm 14mm; }
html, body { margin: 0; padding: 0; }
body { font-family: "Segoe UI", Arial, Helvetica, sans-serif; font-size: 10.5pt; line-height: 1.42; color: #1b1b1b; }
h1 { font-size: 22pt; margin: 0 0 6px 0; color: #1f3a68; }
h2 { font-size: 15pt; color: #1f3a68; border-bottom: 2px solid #1f3a68; padding-bottom: 3px; margin: 0 0 10px 0;
     page-break-before: always; }
h2.first { page-break-before: auto; }
h3 { font-size: 12pt; color: #2b4a7a; margin: 16px 0 6px 0; page-break-after: avoid; }
h4 { font-size: 10.5pt; margin: 12px 0 4px 0; }
p { margin: 0 0 8px 0; }
ul, ol { margin: 0 0 8px 0; padding-left: 22px; }
li { margin-bottom: 3px; }
table { border-collapse: collapse; width: 100%; font-size: 9.2pt; margin: 6px 0 10px 0; page-break-inside: auto; }
th, td { border: 1px solid #b9b9b9; padding: 3px 6px; vertical-align: top; text-align: left; }
th { background: #e8eef8; }
tr { page-break-inside: avoid; }
code { font-family: Consolas, Menlo, monospace; font-size: 9.2pt; background: #f2f2f2; padding: 0 3px; border-radius: 2px; }
pre { font-family: Consolas, Menlo, monospace; font-size: 8.8pt; background: #f6f6f6; border: 1px solid #ddd;
      padding: 6px 8px; white-space: pre-wrap; page-break-inside: avoid; }
.fig { margin: 8px 0 12px 0; page-break-inside: avoid; }
.cap { font-size: 9pt; color: #555; text-align: center; margin-top: 4px; }
.cover { height: 250mm; display: flex; flex-direction: column; justify-content: center; }
.cover .t { font-size: 34pt; font-weight: bold; color: #1f3a68; }
.cover .s { font-size: 15pt; color: #444; margin-top: 8px; }
.cover .m { font-size: 10.5pt; color: #666; margin-top: 40px; }
.box { border: 1px solid #c9b26b; background: #fffbe6; padding: 6px 10px; margin: 8px 0; border-radius: 3px; }
.toc li { margin-bottom: 2px; }
.small { font-size: 9pt; color: #444; }
.kv td:first-child { width: 28%; font-weight: bold; background: #f7f7f7; }
"""


def table(headers, rows, cls=""):
    h = "".join(f"<th>{c}</th>" for c in headers)
    b = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<table class="{cls}"><thead><tr>{h}</tr></thead><tbody>{b}</tbody></table>'


def c(s):  # inline code
    return f"<code>{esc(s)}</code>"


def read_const(path, name, default):
    try:
        m = re.search(rf"^\s*{name}\s*[:=]\s*(?:float\s*=\s*)?([0-9.]+)", (ROOT / path).read_text("utf-8"), re.M)
        return float(m.group(1)) if m else default
    except Exception:
        return default


def build() -> str:
    journal_s = read_const("autotradebot/engine/journal_ops.py", "JOURNAL_POLL_S", 60.0)
    pairs_s = read_const("autotradebot/engine/pairs_ops.py", "PAIRS_POLL_S", 30.0)
    parts = [f"<title>AutoTradeBot Architecture</title><style>{CSS}</style>"]
    A = parts.append

    # ---- cover ------------------------------------------------------------------------------
    A('<div class="cover"><div class="t">AutoTradeBot</div>'
      '<div class="s">How the app works - an architecture guide for a computer scientist</div>'
      '<div class="m">Repository: omar3903/ClaudeAutoBot (master, 27 December 2026)<br>'
      'Python 3.10 · FastAPI · SQLAlchemy · ib_async · pandas/numpy · plain ES-module dashboard<br><br>'
      'Contents: the twenty books · the big picture · the runtime · a play\'s life · the strategies · '
      'the data and the databases · the research loop and the learning storage · the dashboard and the API · '
      'the important functions · a glossary of the trading terms<br><br>'
      'Companion: AutoTradeBot-learning.pdf, the machine-learning plan in detail</div></div>')

    # ---- 1 the books ------------------------------------------------------------------------
    A('<h2 class="first">1. The twenty books the app was trained on</h2>')
    A('<p>The books themselves are not part of this repository. The first four gave the app its trade setups and the way it explains a trade; the next '
      'eight gave it the statistics behind the replay, the noise checks, the volatility model, the market regime '
      'and the pairs desk. The last eight (added 2026-09-18) are about not fooling yourself: whether a record is '
      'luck, what trading really costs, a model that learns which plays pay, and two more books of setups. '
      'The last column says where each idea lives in the code.</p>')
    books = [
        ("How to Day Trade for a Living", "Andrew Aziz", "self-published, 2016",
         "the day-trade setups (opening-range breakout, VWAP, flags, ABCD, reversals), 2:1 reward-to-risk, the 2% "
         "rule, time-of-day weights, the daily maximum loss, gappers watchlist, scaling out at the first target",
         "strategies/technical.py, analysis/levels.py, risk/position_sizing.py, execution/autopilot.py "
         "(daily loss), scanner/heat.py (gappers), execution/exit_manager.py (scale-out)"),
        ("Trading in the Zone", "Mark Douglas", "Prentice Hall 2000 (Wiley 2021 printing)",
         "thinking in probabilities: every play states an edge, its odds, and what invalidates it",
         "strategies/base.py (the explanation, invalidation and odds fields on every Play)"),
        ("Technical Analysis of the Financial Markets", "John J. Murphy", "New York Institute of Finance, 1999",
         "horizontal support and resistance, oscillator divergence, trend reading",
         "analysis/levels.py, indicators/ta.py (rsi_divergence, macd_divergence), the divergence_reversal and "
         "sr_bounce setups"),
        ("Financial Modeling and Valuation: A Practical Guide to Investment Banking and Private Equity, 2nd ed.",
         "Paul Pignataro", "Wiley, 2022",
         "enterprise value, comparable multiples, discounted cash flow, the football-field band",
         "valuation/ (dcf.py, multiples.py, football_field.py, projections.py), strategies/fundamental.py, "
         "data/sec_edgar.py (the financials)"),
        ("Quantitative Trading: How to Build Your Own Algorithmic Trading Business", "Ernest P. Chan",
         "Wiley, 2009",
         "backtests must charge costs, keep a held-out sample, and paper-trade before trusting; half-Kelly sizing",
         "research/replay.py (costs, held-out third), quant/sizing.py, research/weights.py (live trades count "
         "double)"),
        ("Algorithmic Trading: Winning Strategies and Their Rationale", "Ernest P. Chan", "Wiley, 2013",
         "stationarity tests (ADF, Hurst, variance ratio), half-life of mean reversion, buy-on-gap, post-earnings "
         "drift, momentum fails in turbulent markets",
         "quant/stationarity.py, quant/readings.py, scanner/noise.py (not_trending, not_mean_reverting, "
         "turbulent_market), strategies/statistical.py"),
        ("Analysis of Financial Time Series, 3rd ed.", "Ruey S. Tsay", "Wiley, 2010",
         "GARCH(1,1) volatility forecasting, the market model",
         "quant/volatility.py, quant/market_model.py (abnormal moves vs SPY)"),
        ("Applied Econometric Time Series, 4th ed.", "Walter Enders", "Wiley, 2014",
         "the same volatility toolkit (RiskMetrics EWMA) and unit-root testing",
         "quant/volatility.py (ewma_var), quant/stationarity.py"),
        ("Time Series Analysis", "James D. Hamilton", "Princeton University Press, 1994",
         "chapter 22: Markov switching regimes fitted by EM - the calm/turbulent market pill",
         "quant/regime.py, engine/market_regime.py (SPY, 3 years of daily returns)"),
        ("Pairs Trading: Quantitative Methods and Analysis", "Ganapathy Vidyamurthy", "Wiley, 2004",
         "spread construction, the nonparametric band that maximises profit per crossing, holding periods",
         "quant/bands.py, pairs/model.py, pairs/desk.py"),
        ("Likelihood-Based Inference in Cointegrated Vector Autoregressive Models", "Søren Johansen",
         "Oxford University Press, 1995",
         "the Johansen trace test used to confirm a pair is cointegrated",
         "quant/cointegration.py (johansen), pairs/finder.py"),
        ("The Cointegrated VAR Model: Methodology and Applications", "Katarina Juselius",
         "Oxford University Press, 2007",
         "how to read the cointegration rank in practice; Engle-Granger as the first pass",
         "quant/cointegration.py (engle_granger), pairs/finder.py"),
        ("Evidence-Based Technical Analysis", "David R. Aronson", "Wiley, 2006",
         "a rule's record is a hypothesis test: bootstrap the mean against zero, test the best of many rules "
         "against the best that luck makes (White's reality check), and detrend first so being long in a rising "
         "market is not an edge",
         "research/significance.py (luck_test, reality_check), research/replay.py (drift_r on every trade), "
         "execution/autopilot.py (proof_p_value in the proof rule)"),
        ("Advances in Financial Machine Learning", "Marcos López de Prado", "Wiley, 2018",
         "meta-labelling (the setups pick the side, a model decides whether to act and how big), sample weights by "
         "uniqueness with time decay, purged walk-forward folds with an embargo, out-of-sample feature importance, "
         "bet size from the predicted probability",
         "research/model.py (Boosted, sample_weights, importance, bet_size), research/validate.py (the folds)"),
        ("Machine Learning for Algorithmic Trading, 2nd ed.", "Stefan Jansen", "Packt, 2020",
         "gradient boosting on tabular features with gaps, calibrated probabilities, the information coefficient "
         "of a feature, time-series cross-validation",
         "research/model.py (HistGradientBoosting, isotonic calibration, information_coefficients), "
         "scripts/train_model.py"),
        ("Trade Your Way to Financial Freedom, 2nd ed.", "Van K. Tharp", "McGraw-Hill, 2006",
         "R-multiples and expectancy (the app's unit of account), the quality of an R-multiple distribution (the "
         "number he later named SQN), the marble-bag simulation of drawdowns, the percent-risk sizing model",
         "research/significance.py (sqn, marble_bag), risk/position_sizing.py"),
        ("Systematic Trading", "Robert Carver", "Harriman House, 2015",
         "costs are the one number known in advance: a rule that pays more than a third of its pre-cost return "
         "in costs trades too fast (the speed limit)",
         "research/replay.py (cost_r on every trade), research/significance.py (cost_share, SPEED_LIMIT), the "
         "proof rule"),
        ("Trading and Exchanges: Market Microstructure for Practitioners", "Larry Harris",
         "Oxford University Press, 2003",
         "implementation shortfall (the fill against the price at the decision), the spread as the price of "
         "immediacy, why a stale limit order is a free option for someone else",
         "engine.py (_chase_check: spread gate, the quote kept at the decision), execution/executor.py "
         "(expire_entries), trades.entry_slippage_bps / exit_slippage_bps, research/journal.py (execution_quality)"),
        ("The Art and Science of Technical Analysis", "Adam H. Grimes", "Wiley, 2012",
         "market structure tested statistically; the two templates he trades: the failure test (Wyckoff's spring "
         "and upthrust) and the pullback after a momentum thrust, read with a 20-EMA inside 2.25-ATR Keltner channels",
         "strategies/patterns.py (failure_test, trend_pullback)"),
        ("Encyclopedia of Chart Patterns, 2nd ed.", "Thomas N. Bulkowski", "Wiley, 2005",
         "measured statistics for chart patterns: twin bottoms fail 64% of the time until a close confirms them; "
         "confirmed, the projected height is met about two times in three and half throw back first",
         "strategies/patterns.py (double_bottom: confirmation, measure rule, a stop inside the pattern)"),
    ]
    A(table(["Title", "Author", "Edition", "What it contributed", "Where in the code"],
            [(f"<b>{esc(t)}</b>", esc(a), esc(e), esc(w), c(w2)) for t, a, e, w, w2 in books]))
    A('<p class="small">Only Murphy and Hamilton are scanned images; the rest are text PDFs. None of the '
      'statistics needs SciPy or statsmodels: the models in <code>quant/</code> and '
      '<code>research/significance.py</code> are hand-written NumPy (OLS, Nelder-Mead, EM, the bootstrap). Only '
      'the learned model (<code>research/model.py</code>) uses scikit-learn, and the app runs without it. '
      '<code>scripts/r/audit_records.R</code> recomputes the record statistics in base R as an independent '
      'check; nothing live ever waits on R.</p>')

    # ---- 2 big picture --------------------------------------------------------------------------
    A('<h2>2. The big picture</h2>')
    A('<p><b>What it is.</b> AutoTradeBot is a single-process Python application that watches the US stock '
      'market through an Interactive Brokers (IBKR) connection, proposes trades ("plays") from a catalogue of '
      'strategies, optionally enters them on its own ("Autopilot"), always manages the exits, and keeps a '
      'record of everything in a database. A browser dashboard on <code>127.0.0.1:8787</code> shows the state '
      'and takes the operator\'s decisions.</p>')
    A('<p><b>In one sentence per layer:</b></p><ul>'
      '<li><b>Dashboard</b> (<code>autotradebot/web/</code>): static HTML plus ES modules; talks REST for actions '
      'and listens on a WebSocket for events.</li>'
      '<li><b>Server</b> (<code>autotradebot/server/app.py</code>): a FastAPI app whose routes are thin wrappers over '
      'engine methods; <code>/ws</code> streams the event bus.</li>'
      '<li><b>Engine</b> (<code>autotradebot/engine/</code>): the conductor. Owns every service, runs eleven daemon '
      'threads, and is the only writer of the runtime state.</li>'
      '<li><b>Scanner and strategies</b> (<code>scanner/</code>, <code>strategies/</code>): turn candles into '
      'plays on a schedule.</li>'
      '<li><b>Execution</b> (<code>execution/</code>): Autopilot gates, the Executor sends orders, the '
      'ExitManager manages open positions.</li>'
      '<li><b>Research</b> (<code>research/</code>, <code>quant/</code>): the replay (backtest), the daily '
      'journal, the evidence weights, the statistical models, the Results page\'s figures, and an event-study bench '
      'whose rules are written to a ledger before they run.</li>'
      '<li><b>Data and brokers</b> (<code>data/</code>, <code>brokers/</code>, <code>persistence/</code>): '
      'market data with an on-disk cache, the IBKR adapter and a simulator, and the SQL layer.</li></ul>')
    A(fig_components())
    A('<h3>The core classes</h3>')
    A('<p>Figure 2 is the class view of the same thing. The engine is a composition root: it constructs every '
      'service in <code>__init__</code>, hands them what they need (the repository, the market data, the event '
      'bus) and exposes the operator actions the server calls. The mixin classes only split the engine\'s source '
      'into files by topic; at runtime there is one object. Strategies are stateless: a <code>StrategyContext</code> '
      'per stock carries the data and the memoised indicators, and <code>generate()</code> returns plays.</p>')
    A(fig_classes())
    A('<h3>Technology stack</h3>')
    A(table(["Concern", "Choice", "Notes"], [
        ("Language / runtime", "Python 3.10, one process", "Started by <code>run.py</code>, which "
         "refuses a second copy; <code>scripts/start.py</code> opens IB Gateway, logs it in to paper and keeps both up"),
        ("Web server", "FastAPI + uvicorn, WebSocket", "REST routes call the engine in a thread pool; "
         "<code>security.py</code> refuses every request, and the WebSocket, that isn't the dashboard on "
         "this machine; <code>run.py</code> listens on this computer only (unless <code>--allow-network</code>) "
         "and trusts no proxy headers"),
        ("Broker / prices", "ib_async against IB Gateway", "Paper on port 4002, live on 4001; every connection "
         "checks the account behind the port (paper ids start with D). The only price source; delayed data is "
         "accepted"),
        ("Simulator", "<code>brokers/paper_adapter.py</code>", "Fills on IBKR prices; its state is in "
         "<code>data/paper_state.json</code>"),
        ("Database", "SQLAlchemy 2 ORM; SQLite by default", "MySQL/PyMySQL if <code>DATABASE_URL</code> is set; "
         "falls back to SQLite when MySQL is unreachable"),
        ("Numerics", "pandas, numpy", "No TA-Lib, no SciPy: <code>indicators/ta.py</code> and "
         "<code>quant/</code> are vectorised by hand"),
        ("Config", "pydantic-settings", "<code>.env</code> for secrets, <code>config/config.yaml</code> for "
         "defaults, <code>data/runtime.json</code> for dashboard choices (it wins - but Live also needs "
         "<code>account.allow_live_mode</code>)"),
        ("Dashboard", "Vanilla JS ES modules", "No bundler, no framework; <code>state.js</code> is a small "
         "pub/sub store"),
        ("Tests", "pytest, about 1,900 tests in 74 files", "<code>tests/fakes.py</code> fakes the Gateway; "
         "<code>test_page.py</code> runs the dashboard's scripts in node, when it is installed; "
         "<code>-m slow</code> boots the whole engine"),
        ("Optional ML", "transformers + torch (FinBERT)", "Headline sentiment; the app runs without it"),
        ("Optional learning", "scikit-learn", "The meta-label model (<code>research/model.py</code>): boosted "
         "trees and isotonic calibration; the app runs without it, with no model"),
        ("Independent audit", "base R (optional)", "<code>scripts/r/audit_records.R</code> recomputes the record "
         "statistics offline; nothing live waits on R"),
    ]))
    A('<h3>How the repository is laid out</h3>')
    A('<pre>run.py                      boot the engine + dashboard (Ctrl+C follows the quit rules)\n'
      'config/config.yaml          defaults for every panel (config.example.yaml is the template)\n'
      'data/                       everything the app writes (git-ignored): SQLite, candle cache, journal ...\n'
      'autotradebot/\n'
      '  config.py                 .env + config.yaml -> Settings (pydantic)\n'
      '  core/                     enums, dataclasses (Play, Account, OrderRequest ...), EventBus\n'
      '  engine/                   TradingEngine + mixins, board, connections, reconcile, runtime, regime\n'
      '  scanner/                  schedule, heat, watchlist, evaluator, filters, noise, scanner\n'
      '  strategies/               base (StrategyContext, Strategy), technical, patterns, statistical,\n'
      '                            fundamental, insider\n'
      '  execution/                order_builder, executor, protective_stops, exit_manager, autopilot\n'
      '  risk/                     position_sizing, pdt_guard\n'
      '  research/                 replay, runner, history, in_play, significance, weights; journal, movers,\n'
      '                            results; features, dataset, model, validate; event_study, ledger\n'
      '  quant/                    stationarity, cointegration, volatility, regime, bands, sizing, market_model\n'
      '  pairs/                    model, finder, backtest, desk\n'
      '  signals/                  service, store, book, form4, edgar, news, accepted, earnings, finnhub,\n'
      '                            sentiment, calendar, social\n'
      '  data/                     market_data, bars, listings, symbols, sec_edgar, fundamentals, fx, sectors\n'
      '  valuation/                enterprise_value, multiples, dcf, projections, football_field\n'
      '  analysis/                 levels (support/resistance), candles\n'
      '  indicators/ta.py          SMA/EMA/RSI/MACD/ATR/Bollinger/Keltner/ADX/VWAP/opening range/divergence\n'
      '  brokers/                  base (BrokerAdapter), venues, ibkr_adapter, paper_adapter\n'
      '  persistence/              db (engine + migration), models_orm (tables), repository (queries)\n'
      '  server/                   app.py (routes + WebSocket), security.py\n'
      '  startup/                  launcher, gateway (its login), java_windows, saved_login\n'
      '  web/                      index.html, styles.css, js/*.js\n'
      '  util/                     clock (NYSE calendar to 2028), logging, keep_awake, net, file_lock\n'
      'tests/                      pytest (fakes.py = a synthetic Gateway)\n'
      'scripts/                    start.py (one click: Gateway, login, app), init_db.py (MySQL schema),\n'
      '                            ibkr_setup.py (Gateway doctor)</pre>')

    # ---- 3 runtime ------------------------------------------------------------------------------
    A('<h2>3. The runtime: process, threads and loops</h2>')
    A('<p><code>python run.py</code> builds the FastAPI app, which constructs one <code>TradingEngine</code> '
      'and calls <code>start()</code>. Start binds the broker chosen by the routing (<code>brokers/venues.py</code>: '
      'IBKR paper, IBKR live, or the simulator on IBKR prices), reads the account once, and launches the eleven '
      'daemon threads below. Every thread sleeps on the same <code>threading.Event</code>, or on a wake event '
      'that <code>stop()</code> sets as well, so <code>stop()</code> ends them together. Ctrl+C goes through the '
      'quit rules: in paper it calls off the entry orders still working, closes the positions - what those orders '
      'bought included - and exits; in live with a position open or an entry order working, and in either with a '
      'swing trade whose stop rests at the broker, it asks in the dashboard first.</p>')
    A(fig_threads(journal_s, pairs_s))
    A('<h3>The scan schedule (scanner/schedule.py)</h3>')
    A(table(["Scan kind", "When", "What it reads", "What it produces"], [
        ("<b>full</b>", "once a day at 08:30 ET (settable 04:00-09:00); also on start-up if today's is missing",
         "the Nasdaq listing of ~5,700 stocks and ADRs, IBKR contract details, one year of daily candles for "
         "every tradable name (top-ups after the first day), SEC financials for the leaders",
         "a ranked universe by daily heat, the day's hot list (20) and per-sector buffers (25 each), swing plays "
         "for the top 400 names, valuation plays"),
        ("<b>gappers</b>", "09:15 ET (settable 08:00-09:25)", "pre-market 5-minute candles of the hot list and "
         "buffers", "swaps the coolest non-gapping hot names for stocks gapping 2%+ on 50k+ shares"),
        ("<b>cycle</b>", "every 5 minutes while the market is open", "5-minute candles of the hot list + 2 buffer "
         "names per sector", "day-trade and swing plays; adopt / keep / drop decisions on the buffers"),
        ("<b>wide</b>", "every 30 minutes while the market is open (settable 15-120, 0 = off)", "5-minute candles of "
         "every liquid stock the full scan ranked, 100 at a time from the hottest down", "day-trade and swing plays "
         "on stocks the morning's ranking had cold, on the board as each hundred is worked out; the hottest, and the "
         "day's biggest movers, take hot-list slots"),
        ("<b>close</b>", "8 s after each 5-minute candle closes, on real-time data; at once for a stock whose streamed "
         "minute was a big move", "IBKR's newest 5-minute candles of the watch tier: the hot list, IBKR's live-scan "
         "movers and the next buffer names, up to 50", "the same plays seconds after the candle they stand on; it "
         "takes the place of the fast scan due then"),
        ("<b>fast</b>", "every 60 s while Autopilot is day-trading", "the hot list only", "fresh day-trade plays"),
        ("<b>plays</b>", "every 15 s", "the stocks that already have plays on the board", "re-evaluates them so "
         "stale plays leave"),
    ]))
    A('<p>The design is deliberate: a full sweep of the market takes about ten minutes of Gateway time (each '
      'candle request takes the Gateway about half a second whatever its length; twelve in flight read ~17 '
      'stocks/s, and thirty-two time out). So the whole market is ranked once a day, the '
      'day\'s attention goes to a small, sector-diverse list, and the wide scan - two to three minutes of requests '
      'each time, and about as long again for the setups - catches what heats up outside it. Each chunk\'s plays '
      'are on the board at once, and between its chunks it steps aside for a <b>close</b> or '
      '<b>plays</b> check that has come due. Swing setups read daily candles with today\'s partial one on the end, '
      'so one that forms during the session is on the board within the half hour.</p>')

    # ---- 4 a play's life ------------------------------------------------------------------------
    A('<h2>4. The life of a play</h2>')
    A('<p>A <b>play</b> is the app\'s unit of work: a proposed trade with a symbol, a side (LONG or SHORT), an '
      'entry price, a stop (where the idea is wrong), one or two targets, the setup\'s confidence and odds, '
      'noise flags, and a rank score. It is a plain dataclass (<code>core/models.py Play</code>). Figure 4 '
      'follows one from a scan cycle to its exit.</p>')
    A(fig_sequence())
    A('<h3>Step by step</h3><ol>'
      '<li><b>Candles.</b> <code>MarketData.intraday()</code> returns a pandas DataFrame per symbol (5-minute '
      'OHLCV in New York time). Daily candles come from the pickle cache in <code>data/bars/</code>, topped up '
      'from IBKR; a top-up overlaps what is stored, so a stock split since is seen and the older candles are put '
      'on the new scale (<code>data/bars.py joined()</code>).</li>'
      '<li><b>Evaluate.</b> <code>scanner/evaluator.py evaluate()</code> builds a <code>StrategyContext</code> '
      '(candles, quote, activity, signals, market regime, the strategy records) and calls each enabled '
      'strategy\'s <code>generate(ctx)</code>. Expensive series (ATR, VWAP, levels) are memoised on the context '
      'so the twenty-three strategies share one computation.</li>'
      '<li><b>Geometry guard rails.</b> <code>Strategy._mk_play()</code> refuses plays whose stop is too tight '
      '(below 0.6% intraday / 1.5% swing, below 0.9 ATR, or below the GARCH volatility floor) or whose '
      'reward-to-risk is outside 0.4-8. A tightened stop cannot fake a good ratio.</li>'
      '<li><b>Noise and readings.</b> <code>scanner/noise.py</code> flags a play that goes against the trend, '
      'against VWAP, into a gap, on a news-driven move, in a turbulent market, or on a non-trending stock '
      '(ADF/Hurst). Readings (price character, volatility forecast, next earnings) go into <code>evidence</code>.</li>'
      '<li><b>Score.</b> <code>rank_score()</code> = expected value in R units times the strategy weight, plus '
      'small bumps for unusual volume, a gap and enough range.</li>'
      '<li><b>Board.</b> <code>PlayBoard.replace()</code> keeps the top 80, notes what joined and left, and '
      'publishes <code>plays.updated</code>. A day play counts a confirmation only when it is seen on a newer '
      '5-minute candle (<code>evidence.bar_at</code>), whichever scan reads it; a sighting more than two candles '
      'after the last one counted starts the count again. When a day play\'s confirmations first reach '
      'Autopilot\'s minimum it keeps that moment and the play as it stood, readings and all '
      '(<code>evidence.confirmed_at</code>, <code>as_confirmed</code>), which the daily review follows a play not '
      'taken from. The plays it took are '
      'logged to <code>play_logs</code> - not a setup already acted on this session, and never over a row that '
      'was sent, filled or dismissed.</li>'
      '<li><b>Autopilot.</b> <code>AutoPilot.consider()</code> walks the board highest score first and applies '
      'the gates in the next table. The first failing gate is the reason shown on the dashboard: the play\'s own '
      'checks live in one <code>_play_check()</code>, which the gate and the play\'s robot badge both call. '
      'The first refusal a play meets in a session is kept with its row in <code>play_logs</code>.</li>'
      '<li><b>Assessment and sizing.</b> <code>engine.assess_play()</code> checks the session, the pattern-day-'
      'trader rule (live only), and calls <code>risk/position_sizing.py size_play()</code>: risk 1% of equity per '
      'trade times the Position Size factor (0 to 5), '
      'lowered by the strategy\'s half-Kelly (a quarter of the risk until the replay has proven the '
      'strategy), the mid-day factor, the open-risk ceiling (4%, less the risk the open trades, the '
      'pairs and the working '
      'entries already carry - <code>open_risk_usd()</code>; none at all while the open trades can\'t be read), '
      'the per-'
      'position cap (12% of equity; 3%, a quarter of that, while the strategy is unproven - '
      '<code>risk.practice_position_pct</code> - as a day trade\'s tight stop lets this cap, not the risk, decide its '
      'size), the per-symbol cap (15%) and the liquidity cap: one order takes at most 1% of '
      'the stock\'s median daily volume over its last 20 completed sessions (<code>evidence.adv_shares</code>), and '
      'a stock too thin for one share is refused with that reason. The order card lists the caps that bound under '
      '"Size limited by"; each entry keeps which limit decided its share count and what every limit allowed '
      '(<code>sizing</code> in its entry context).</li>'
      '<li><b>Order.</b> <code>Executor.execute_play()</code> builds a limit order - 5 bps beyond the play\'s '
      'entry, or beyond the ask (for a short, the bid) once that has moved past the entry - and, '
      'where the broker supports it, a native bracket with the stop and target attached. An immediate fill opens '
      'the trade; otherwise the order is tracked and <code>sync_open_orders()</code> books the fill later. '
      'A click is refused when the play is no longer the order the panel showed. An order the broker does not answer in '
      'time is not taken for unsent: the next syncs look for it at the broker by its tag, and nothing goes out in its '
      'place until it is found, or the broker has shown it neither working nor filled for half a minute. An entry that '
      'filled while the app was off is looked for in the broker\'s executions after the next start, and gets its record '
      'and its stop then.</li>'
      '<li><b>Exit.</b> The sync loop runs <code>ExitManager.run_once()</code> every 4 s on every open trade '
      'of this venue (figure 5), and in regular hours <code>run_once(only=...)</code> about a second after a '
      'streamed tick on a stock held: the stop and target checks and the stop\'s ratchet, with the note on the '
      'record and the time exits left to the next full pass.</li>'
      '<li><b>A stop that outlives the app.</b> On IBKR the executor also keeps a good-till-cancelled stop order '
      'resting at the broker for every open trade (<code>execution/protective_stops.py</code>), made to match the '
      'trade record on every pass - and cut to the shares held while the account holds fewer than the record; '
      'with two records in one stock, their stops together are kept to the shares the account holds. IBKR triggers '
      'it in the regular session only, and once the price has reached it, it gets 10 seconds to fill before the app '
      'sends an exit of its own. It is '
      'cancelled, and the cancel confirmed, before the app sends any exit of its '
      'own; if it filled first, that fill is booked and nothing else is sent; a stop whose trade is no longer open '
      'is swept away. Beside the stop rests a limit order at the target, in one one-cancels-all group with it (IBKR '
      'reduces the other by what fills): profit is taken at the target on real prices, even on delayed quotes or with '
      'the app off, and the two can never both fill for the whole position.</li>'
      '<li><b>A position that left without the app.</b> When the account no longer shows a position, on two checks in a '
      'row, its record is closed from the broker\'s executions. IBKR lists only the current day\'s, so one that went on '
      'an earlier day is closed on an estimate, and the record\'s note says so: at the price its stop or its target '
      'rested at, whichever the candles since show was reached first (the stop when they don\'t tell), else at its last '
      'exit or its entry price. A trade opened in another IBKR account than the one connected is left alone until that '
      'account is back.</li></ol>')
    A('<h3>The Autopilot gates (execution/autopilot.py)</h3>')
    A(table(["Gate", "Rule", "Setting"], [
        ("switched on, venue ok", "Autopilot on; live trading only when the live checks pass", "enabled"),
        ("several-session stop", "no entries once the trades closed over the last 5 sessions, today's included, lost "
         "1.5% of equity. It holds through new sessions and restarts until the owner clicks Re-arm, then counts afresh; "
         "re-armed on the day it stopped, entries resume with the next session",
         "rolling_loss_pct, rolling_loss_sessions"),
        ("daily stop", "no entries for the rest of the day once today's closed trades and what the open positions lost "
         "today (at the broker's mark, in the regular session; open gains don't offset) come to a loss of 2% of "
         "equity, or the "
         "day trades gave back 30% of their peak gain (after +0.25%)", "max_daily_loss_pct, daily_loss_counts_open, "
         "max_giveback_pct"),
        ("per-cycle / per-day / concurrent caps", "1 new entry per scan cycle, 3 a day, 2 open, 2 per strategy; places "
         "and entries are divided between day and swing trades as the trading capital is; the dashboard can loosen these "
         "and the two loss stops only as far as the ceilings in config.yaml; a "
         "pass that can't read Autopilot's open trades takes nothing",
         "max_new_per_cycle, max_auto_trades_per_day, max_auto_positions, max_per_strategy, ceilings.*"),
        ("trade type, setup", "day and swing trades need both the filter bar and Autopilot's own boxes, pairs their own "
         "box; with setups named, only those are taken", "trade_types, strategies"),
        ("confidence", "the setup's own conviction >= the floor (0.5 by default, set apart for day and swing trades)",
         "min_confidence, min_swing_confidence"),
        ("reward-to-risk", ">= 2.0 (Aziz)", "min_reward_risk"),
        ("kind", "valuation plays are never auto-traded", "-"),
        ("noise", "none of the chosen flags, nor the ones the replay taught it to skip", "skip_noise + learned"),
        ("confirmations", "a day-trade setup must be seen on 2 five-minute candles in a row: a scan reading the same "
         "candle again isn't another sighting, a newer candle counts whichever scan reads it, and more than 2 candles "
         "between sightings starts again (setting off: 2 scans in a row, as before)",
         "min_confirmations, confirm_on_new_candle"),
        ("catalyst", "optional: a news or earnings tag", "require_catalyst"),
        ("already in it", "not holding the symbol, no entry working, not stopped out today (cooldown); a check whose "
         "read fails refuses the play", "-"),
        ("regular session", "on IBKR nothing goes out before the open or after the close, when no stop can act there; "
         "the play is asked again at the open", "-"),
        ("late in the day", "no new day trade with fewer than 30 minutes to the close", "min_minutes_to_close"),
        ("<b>proof</b>", "the strategy's replay record: >= 30 trades at >= +0.05R (also net of the stocks' own "
         "drift), a positive held-out sample of >= 10 trades, a reality-check p-value <= 0.10 across every setup "
         "tried, and costs within a third of the pre-cost edge", "require_proven, proof_p_value"),
        ("replay losers", "only while proof isn't asked for (paper, require_proven off): a day setup whose replay the "
         "way Autopilot takes it averages -0.05R or worse over >= 30 trades and over >= 10 held-out trades, or whose "
         "own closed trades average -0.30R or worse over 10, is skipped; the records are read afresh each pass",
         "skip_replay_losers (off / day / all), replay_loser_r"),
        ("the learned model", "in gate or size mode, and only while its own walk-forward verdict calls it usable: "
         "plays it gives under 55% are refused; shadow (the default) only logs its odds",
         "model_mode, model_min_p"),
        ("engine assessment", "session valid, PDT ok, size > 0, R:R ok, open-risk and gross-exposure ceilings; a "
         "play refused for want of room under the open-risk ceiling alone is asked again on the next pass",
         "risk.*, max_gross_exposure_pct"),
        ("the last look", "at the live quote (a stream's when it ticked in the last 2 s, else a snapshot - the log "
         "says which, and how old): refused when the price is already at or through the stop, live data has no price "
         "on the side the entry pays, the spread is "
         "over 0.10R of the risk or the price it pays (the ask for a buy, the bid for a "
         "short) has run 0.25R past the entry; within that the limit is priced off "
         "that ask or bid - 5 bps beyond it, never past the 0.25R - and judged again there: re-sized at that price "
         "(never above the order preview's shares), "
         "and refused when it sizes to nothing or its reward:risk to the first target, at the ask or bid it pays, "
         "falls under the floor (the "
         "higher of Autopilot's and risk.min_reward_risk for its entries, risk.min_reward_risk for a click); a "
         "day-trade entry unfilled "
         "after 10 minutes is cancelled; any entry filled in part 30 seconds ago and still working has the rest "
         "cancelled, so the shares bought get their record and stop; the first refusal and its quote are kept "
         "with the play (evidence.last_look)", "execution.max_spread_r, max_chase_r, "
         "entry_timeout_min, partial_entry_wait_s"),
    ]))
    A(fig_states())
    A('<h3>Pairs, quitting and switching</h3>')
    A('<p><b>Pairs</b> (<code>pairs/desk.py</code>) go in as two market orders in the regular session. A pair is sized '
      'by the same rules - practice size until the replay proves the pair rules, the Position Size factor, the '
      'per-position cap on each leg - and gets what is left under the open-risk ceiling, where it counts once, at the '
      'risk it was sized at, until neither leg is held. The legs have no stop of their own: the desk closes both '
      'together, and when one leg does not fill it takes the other off again. Autopilot\'s loss stops hold its pairs '
      'too.</p>')
    A('<p><b>Quitting</b> (<code>engine/quit_ops.py</code>) closes every open trade in the connected account, or keeps '
      'the swing trades whose stop rests at the broker and closes the rest. Entry orders still working are cancelled and '
      'followed until the broker says how each ended, entries sent before the last connect are looked for, and what any '
      'of them bought is closed too. Nothing but exits may change meanwhile. With every position out, the app waits at '
      'most 90 seconds more for that word, then shuts down naming the orders that may still be live. Outside the regular '
      'session IBKR can\'t fill an exit, so a quit with positions open then keeps them all or is refused.</p>')
    A('<p><b>Switching</b> between Paper and Live, or between IBKR and the simulator, is refused while the account '
      'orders go to has a position open, an entry order working, or an entry sent before the last connect still being '
      'looked for: nothing would follow them there.</p>')

    # ---- 5 strategies ---------------------------------------------------------------------------
    A('<h2>5. The strategy catalogue</h2>')
    A('<p>A strategy is a class with a <code>key</code>, a <code>kind</code> (technical or fundamental), a '
      '<code>timeframe</code> (INTRADAY = day trade, SWING = multi-day), a <code>style</code> (momentum trades '
      'with the move, reversal fades it, value ignores price action) and a time-of-day profile that scales '
      'confidence by the session hour. Each is switched on and weighted in the Strategies panel; the weight '
      'multiplies the rank score, never the geometry. The registry (<code>strategies/registry.py</code>) builds '
      'them from <code>config.yaml</code> plus the dashboard overrides.</p>')
    A(table(["Key", "Title", "Timeframe", "Style", "Idea in one line", "Book"], [
        ("opening_range_breakout", "Opening-Range Breakout", "day", "momentum", "break of the first N minutes' range "
         "on volume", "Aziz"),
        ("vwap_reclaim", "VWAP Reclaim / Loss", "day", "reversal", "price crosses back over the volume-weighted "
         "average price", "Aziz"),
        ("ema_pullback_trend", "Trend Pullback to Moving Average", "day", "momentum (trend)", "pullback to the "
         "9/20 EMA in a trend", "Aziz"),
        ("gap_and_go", "Gap &amp; Go", "day", "momentum", "a gapper that holds its gap and pushes on", "Aziz"),
        ("abcd_pattern", "ABCD Pattern", "day", "momentum", "the A-B-C-D continuation", "Aziz"),
        ("bull_bear_flag", "Bull / Bear Flag", "day", "momentum (open)", "a pole and a tight flag in the first "
         "hour", "Aziz"),
        ("red_to_green", "Red-to-Green (prior-day close)", "day", "reversal", "crossing yesterday's close", "Aziz"),
        ("intraday_reversal", "Top / Bottom Reversal", "day", "reversal", "an extended move, a reversal candle, "
         "entry on the next candle's new high/low", "Aziz"),
        ("sr_bounce", "Horizontal Support / Resistance", "day", "reversal", "a bounce off a clustered level",
         "Murphy, Aziz"),
        ("rsi2_mean_reversion", "RSI(2) Mean Reversion", "swing", "reversal", "a 2-period RSI extreme in a trend",
         "Chan"),
        ("bollinger_fade", "Bollinger Band Fade", "swing", "reversal", "a close outside the band, fade back to the "
         "mean", "Murphy"),
        ("atr_channel_breakout", "Keltner / ATR Channel Breakout", "swing", "momentum", "a close outside the ATR "
         "channel", "Murphy"),
        ("week52_breakout", "52-Week High/Low Momentum", "swing", "momentum", "a push to a new 52-week high/low on "
         "the last completed session's volume", "Murphy"),
        ("divergence_reversal", "Oscillator Divergence at a Level", "swing", "reversal", "RSI/MACD divergence at "
         "support or resistance", "Murphy"),
        ("failure_test", "Failure Test (spring / upthrust)", "swing", "reversal", "a probe through a swing level "
         "that closes back inside; the stop goes just beyond the test", "Grimes"),
        ("trend_pullback", "Pullback After a Momentum Thrust", "swing", "momentum", "the first shallow, quiet "
         "pullback to the 20-EMA after a close outside the 2.25-ATR Keltner channel", "Grimes"),
        ("double_bottom", "Confirmed Double Bottom / Top", "swing", "momentum", "twin lows 2-7 weeks apart, taken "
         "only on the close beyond the peak between them; the stop sits inside the pattern", "Bulkowski, Murphy"),
        ("gap_reversion", "Gap reversion", "day", "reversal", "buy-on-gap: an overnight gap against the trend "
         "reverts", "Chan (Algorithmic)"),
        ("earnings_drift", "Post-earnings drift", "day", "momentum", "drift after an 8-K earnings surprise",
         "Chan (Algorithmic)"),
        ("relative_value_comps", "Relative Value vs. Peers", "swing", "value", "cheap vs the sector's median "
         "multiples", "Pignataro"),
        ("dcf_fair_value_gap", "DCF Fair-Value Gap", "swing", "value", "price far below a discounted-cash-flow "
         "value", "Pignataro"),
        ("valuation_football_field", "Football-Field Fair-Value Band", "swing", "value", "price outside the band "
         "of all methods", "Pignataro"),
        ("insider_buying", "Insider buying", "swing", "value", "clustered open-market buys by officers (Form 4)",
         "signals"),
    ]))
    A('<p class="small">Twenty-three in all: 19 technical and statistical setups, the insider one and three '
      'valuation ones. Valuation plays are shown but never auto-traded.</p>')
    A('<h3>What every play carries (Play fields you will see in the API and the database)</h3>')
    A(table(["Field", "Meaning"], [
        ("entry, stop, targets", "prices; the stop is the invalidation, targets are where profit is taken (the "
         "first target scales out half if there is a second)"),
        ("reward_risk", "(target - entry) / (entry - stop); Aziz wants >= 2"),
        ("confidence", "the setup's own conviction, 0-1, scaled by time of day"),
        ("probability", "the odds the play pays, calibrated against the strategy's pooled record"),
        ("score", "the rank on the board (expected R times weight plus bumps)"),
        ("noise", "list of flags such as against_trend, news_driven_move, turbulent_market, not_trending"),
        ("confirmations", "how many times in a row this setup has shown: on newer 5-minute candles for a day play "
         "(confirm_on_new_candle), otherwise in scans"),
        ("evidence", "a dict with the numbers behind the play: expected_r, vol_forecast, price_character, "
         "market_regime, next_earnings, a sparkline, the candle a day play was seen on (bar_at) and the stock's "
         "usual daily volume (adv_shares)"),
        ("record", "added when the play is shown, not stored with it: the setup's replayed record over the trades "
         "Autopilot would take, whether it is proven and why not, and its measured record - the average R over every "
         "replayed trade of it, entered on sight (all_trades, all_r). The play's line states the measured record; "
         "expected_r, which counts every win at the full target, goes into the rank"),
        ("suggested_qty, dollar_risk, notional", "the sizing result"),
        ("status, trade_id", "the state machine of figure 6 and the trade it became"),
    ]))

    # ---- 6 data ---------------------------------------------------------------------------------
    A('<h2>6. Data: the database, the files and the configuration</h2>')
    A('<h3>The database</h3>')
    A('<p><code>persistence/db.py</code> builds one SQLAlchemy engine. With no <code>DATABASE_URL</code> in '
      '<code>.env</code> it tries the MySQL URL built from the <code>DB_*</code> settings and, when that is not '
      'reachable, falls back to <b>SQLite at <code>data/autotradebot.sqlite</code></b> - which is what runs today. '
      'A relative SQLite path in <code>DATABASE_URL</code> is read from the project folder. On SQLite every '
      'connection checks foreign keys and waits up to 30 s for another writer (<code>PRAGMA busy_timeout</code>; the '
      'journal mode is left as it is), and the trade writes - <code>open_trade</code>, <code>close_trade</code>, '
      '<code>reduce_trade</code>, <code>update_trade_risk</code> - are tried twice more when it is still locked. '
      '<code>create_all()</code> creates the tables and <code>_add_missing_columns()</code> adds any column the '
      'ORM has and the table lacks, so a new field never needs a manual migration. Every '
      '<code>Repository</code> method opens its own short session (<code>session_scope()</code>) and returns '
      'plain dicts, so the rest of the app never touches ORM objects.</p>')
    A(fig_er())
    A(table(["Table", "One row is", "Written by"], [
        ("scan_runs", "one scan (full, cycle, fast, wide, close) with its timings and counts, and one more for each "
         "hundred stocks of a wide scan; the gap check and the 15-second re-check of the plays leave no row",
         "engine._run_scan -> repo.record_scan"),
        ("play_logs", "one play shown on the board, with its decision (approved, rejected, auto), what became "
         "of it once sent (SUBMITTED, FILLED, CANCELED/ERROR with evidence.entry_outcome) and why Autopilot refused "
         "it at the assessment or the last look (evidence.autopilot_refused), and the first "
         "check or cap that turned it away in the session, by a short key (evidence.autopilot_first_refusal); the "
         "long explanation and the little chart only once it is taken",
         "repo.record_scan / record_play / set_play_status / settle_play / note_refusal / note_first_refusals"),
        ("trades", "one position from entry to exit, including partial exits (banked_pl), the R multiple, the "
         "play's features at the decision (entry_context) and what the fills cost: decision_price, spread_bps, "
         "entry_slippage_bps, exit_decision_price, exit_slippage_bps (slippage only against a live quote); "
         "the broker account it was opened in (account), and the owner's mark that leaves it out of statistics "
         "(excluded, excluded_note)",
         "repo.open_trade / reduce_trade / close_trade / note_account / set_trade_excluded"),
        ("fills", "each broker fill, entry or exit leg, with commission", "executor via the repository"),
        ("account_snapshots", "equity, cash, buying power every snapshot-loop pass", "engine snapshot loop"),
        ("order_audit", "every order request and the broker's answer (JSON)", "executor._audit"),
        ("daily_reviews", "the 16:15 review per session (JSON) plus its headline numbers", "JournalOps"),
        ("news_items", "a headline from IBKR, SEC 8-K or Finnhub, with FinBERT sentiment", "SignalStore"),
        ("insider_trades / filings_read", "Form 4 open-market trades and which filings were parsed", "SignalStore"),
        ("social_readings", "what X and Reddit said about a stock on a day - posts, tone, attention against its usual: "
         "as on the list last read before the open (part pre), on the one last read that day (day), and when the app "
         "asked about it by name because it had a play in it (own; without a count when the service doesn't know the "
         "stock). Shown and kept to be measured; no score or order uses it", "SignalStore"),
        ("pair_trades", "a two-leg pair position with its z-score model and both trade ids", "PairDesk"),
        ("sim_trades", "one simulated trade of a replay run, with the play's features at the signal, a held_out "
         "flag, and what the stock's own drift made (drift_r) and costs took (cost_r) while it was held",
         "the runner's sink -> repo.save_sim_trades"),
        ("shadow_trades", "one play shown and not taken, followed to its outcome on the session's candles, with "
         "its features - from the moment it was confirmed, with the values it had then; an entry sent that never "
         "filled is no fill, and a play the last look refused pays the spread it read",
         "the 16:15 review -> repo.save_shadow_trades"),
    ]))
    A('<p><b>What is kept per account.</b> A trade carries its venue (<code>broker</code>: the simulator, IBKR '
      'paper or IBKR live) and, at IBKR, the account it was opened in; outside the repository only the last four '
      'characters of that account show. Today\'s P/L, the day-trade count, Autopilot\'s loss stops and the positions '
      'its caps count are the connected account\'s alone; the Results page shows each account by itself, and the '
      'trading capital is set for each venue. While another IBKR account is connected, an open record waits: nothing '
      'is booked, sold, protected or deleted for it.</p>')
    A('<p><b>Left out of statistics.</b> <code>excluded</code> is set only by the switch on a trade\'s record. The '
      'record stays, with its fills and orders, but counts toward no average, no setup\'s real-trade record and no '
      'training row. Today\'s P/L, the loss stops and the day-trade count still count it.</p>')
    A('<p>Three of the columns above are the learning storage: <code>trades.entry_context</code> holds the '
      'play\'s features at the fill (with <code>submitted_at</code> and <code>mfe_at</code>), and the two '
      'shaded tables hold the plays not taken and the replay\'s trades with the same features. '
      '<code>research/features.py</code> is the one function that produces them, versioned by '
      '<code>FEATURE_SCHEMA</code>; <code>research/dataset.py</code> joins the three into one training table and '
      '<code>scripts/export_training_set.py</code> writes it as CSV. The learning guide '
      '(<code>docs/AutoTradeBot-learning.pdf</code>) explains what is done with it.</p>')
    A('<h3>Files under data/ and logs/ (git-ignored)</h3>')
    A('<p>Candles, caches and lists are downloaded or worked out again when they are missing. The database, the saved '
      'settings, the simulator\'s state and the ledger of tests can\'t be: those are the ones to keep a copy of.</p>')
    A(table(["Path", "Format", "Holds"], [
        ("bars/&lt;SYMBOL&gt;.pkl", "pickled DataFrame", "one year of daily candles per stock (5,500+ files)"),
        ("research/daily/&lt;SYMBOL&gt;.pkl", "pickled DataFrame", "three years of daily candles (replay.daily_years) "
         "for the stocks the replay runs on; one request per stock the first time, then topped up from bars/"),
        ("research/models/", "joblib + current.json", "the trained meta-label models and the latest model's card"),
        ("cache/", "pickles + JSON", "5-minute candle windows, the Nasdaq listing, SEC financials (7 days)"),
        ("symbols.json", "JSON", "IBKR contract ids, stock types, sectors (the SymbolMaster)"),
        ("watchlists/watchlist_&lt;date&gt;.json", "JSON", "the day's hot list, buffers and decisions (5 days kept)"),
        ("runtime.json", "JSON", "every dashboard choice: mode, filters, strategies, capital, scan settings, "
         "Autopilot settings, its loss stops and the day's counts - wins over config.yaml, except a saved Live, which "
         "starts in Paper unless account.allow_live_mode is on, and a limit above its ceiling"),
        ("runtime.json.bak, runtime-kept-&lt;date-time&gt;.json", "JSON", "the copy written with every save, read when "
         "runtime.json can't be; and a file that couldn't be read, kept aside (engine/runtime.py)"),
        ("day_state.bin", "compressed pickle", "the current session so far: the board's plays, the setups settled, "
         "the gap check's pre-market levels, the last wide scan's time, the last scans' summaries - a restart "
         "picks the day up from it (engine/day_state.py)"),
        ("paper_state.json", "JSON", "the simulator's cash, positions and round trips"),
        ("research/replay.json, replay_runs.jsonl", "JSON", "the latest replay's records and every run's summary"),
        ("research/replay_partial.jsonl", "JSON lines", "the finished jobs of the replay in progress - a restart "
         "resumes the run from it; removed once the run is saved (research/runner.py Checkpoint)"),
        ("research/ledger.jsonl, ledger.head", "JSON lines", "the ledger of event studies: each rule, "
         "written down with hashes of its code, settings and data before it runs, and its one result; every line "
         "holds the hash of the line before, and ledger.head says where the file ends (research/ledger.py)"),
        ("research/training_set.csv", "CSV", "the exported training set (scripts/export_training_set.py)"),
        ("research/intraday/", "pickles", "5-minute history kept for the replay"),
        ("research/benchmark_spy.pkl", "pickle", "SPY daily returns and the fitted regime model"),
        ("journal/&lt;date&gt;.json", "JSON", "the daily review with the movers report"),
        ("signals/state.json, earnings_calendar.json, earnings/", "JSON", "signal service state and earnings dates"),
        ("signals/sec_accepted.json", "JSON", "when SEC accepted each recent 8-K, as the filing's own header "
         "gave it - SEC's list of a company's filings can be hours off (signals/accepted.py; 30 days kept)"),
        ("backups/sec-times-before-repair-&lt;date-time&gt;/", "JSON", "the 8-K times and earnings files "
         "scripts/repair_sec_times.py --apply changed, as they were before"),
        ("pairs/watch.json", "JSON", "the cointegrated pairs being watched"),
        ("logs/autotradebot.log", "text", "the log, beside data/: 5 MB a file, five older ones kept; IBKR account ids "
         "are masked, and a line repeated while the Gateway is away is written every 15 minutes with a count"),
    ]))
    A('<h3>Configuration precedence</h3>')
    A('<ol><li><code>.env</code> (secrets: IBKR host/ports/client id/account, Finnhub and Adanos keys, DATABASE_URL). '
      'Written only through the Connections panel by <code>secrets_store.py</code>, an allow-listed writer.</li>'
      '<li><code>config/config.yaml</code>: defaults for every section (<code>config.py</code> AppConfig: account, '
      'risk, scanner, strategies, valuation, execution, exit_manager, autopilot, noise, replay, journal, pairs, '
      'signals, database, app).</li>'
      '<li><code>data/runtime.json</code>: what you set in the dashboard. Loaded at start and applied over the '
      'YAML, so a slider you moved survives a restart and beats the file. There are two exceptions. Live '
      'needs <code>account.allow_live_mode: true</code>, which only the file can set - without it the dashboard '
      'refuses Live, and a saved Live starts in Paper (saved as Paper, with a quit of the live account dropped). '
      'And <code>autopilot.ceilings</code> cap Autopilot\'s limits (by default 10 positions, 20 entries a day, and '
      '5% of equity on the daily and on the several-session loss stop): a saved limit above its ceiling is brought '
      'down to it at the start, and the dashboard says so.</li></ol>')
    A('<p><b>When the saved settings can\'t be read.</b> Every save also writes <code>runtime.json.bak</code>. A damaged '
      '<code>runtime.json</code> is kept aside under another name and the copy is used. With no readable copy, or '
      'when the file was deleted, the app starts on the YAML\'s settings with Autopilot off. The log says '
      'which.</p>')

    # ---- 7 research -----------------------------------------------------------------------------
    A('<h2>7. The research loop: replay, records, journal</h2>')
    A(fig_research())
    A('<p><b>Replay</b> (<code>research/replay.py</code>). A backtest that walks candles bar by bar and lets the '
      'same strategy code propose plays as if it were live: day trades on 5-minute candles over the last 60 '
      'sessions, swings on three years of daily candles (700 sessions; each setup still sees the 300 it would see '
      'live), fills at the next bar or next open, 5 bps slippage '
      'and 1 bp commission each way plus IBKR\'s $0.005 a share on every order (at least $1, at most 1% of its '
      'value; charged on the shares a nominal $1,000 at risk buys, since the replay counts in R and has no size), '
      'the same exit rules as the exit manager (including scale-out), news flags '
      'from the stored headlines, and the market regime as it was known that day. The replayed plays state '
      'the setups\' own odds: the record that calibrates them live is made from the replay itself, held-out sessions '
      'included, so a run never leans on the result of the one before. At each 5-minute close a day '
      'setup\'s candles end in the one just begun (priced at its open, no volume yet), as they do at the live '
      'candle-close check, so it confirms on the bar that has just closed. The latest third of sessions '
      'is <b>held out</b>: a strategy must also work on data it was not tuned on.</p>')
    A('<p><b>Which stocks, and which way in.</b> Day-trade setups only ever see the morning\'s hot list, so each '
      'past session is replayed on the stocks the scan would have picked <i>that morning</i> '
      '(<code>research/in_play.py</code>: the 40 hottest by daily heat as of the session before, plus the 10 '
      'biggest opening gaps) - not on today\'s hot list, which is hot because of what it has just done and hands '
      'a momentum setup its own hindsight. Each day setup is followed twice: entered on sight '
      '(<code>entry_rule</code> first - the record of all trades) and entered once it has shown two bars in a row '
      '(second - how Autopilot enters when it asks for two candles running), either way once a session per '
      'setup, as the board settles a setup it has acted on; Autopilot\'s record, the one the '
      'proof rule reads, uses the way in it really uses. The replay reads 5-minute candles with flat costs: it '
      'is good at throwing out a setup that loses, and a setup it likes still has to show it on paper.</p>')
    A('<p><b>Runner</b> (<code>research/runner.py</code>). Splits the work into jobs (one stock, or ten sessions '
      'of one stock for day trades), runs them on a <code>ProcessPoolExecutor</code> with every core but two, '
      'and merges the simulated trades into per-strategy records: trade count, win rate, expectancy in R, '
      'profit factor, worst drawdown, and the same block for the held-out sample. It also learns which noise '
      'checks are worth skipping (<code>learned_skips</code>): only one whose removed trades averaged 0.05R or '
      'more worse than the kept ones, with a Welch t of -2 or lower, and worse on the held-out sessions too - '
      'judged among the day trades and among the swing trades separately.</p>')
    A('<p><b>Proof rule.</b> Autopilot, with <code>require_proven</code> on, refuses a strategy whose record '
      'does not show at least 30 trades averaging +0.05R with a positive held-out sample of at least 10. The '
      'average has to hold net of the stocks\' own drift as well, the chance that it is luck, with every setup tried '
      'allowed for, has to be 10% or less, and costs may take a third of the pre-cost edge at most. In <b>Live</b> the '
      'rule is in force whatever the setting says (<code>AutoPilot.proof_required</code>); on paper it is the '
      'user\'s choice, so unproven setups can be practised - at a quarter of the usual risk '
      '(<code>research_ops.PRACTICE_RISK</code>) and in positions of at most a quarter of the per-position cap '
      '(<code>risk.practice_position_pct</code>), with the settings in force kept on every trade. Not proven is '
      'one thing, evidence of losing another: with proof not asked for, a day setup whose replay and held-out '
      'sessions both average -0.05R or worse is still skipped (<code>AutoPilot.replay_loser()</code>, '
      '<code>skip_replay_losers</code>), and each trade keeps the list skipped when it was taken.</p>')
    A('<p><b>Evidence weights</b> (<code>research/weights.py</code>). Each strategy gets a multiplier between '
      '0.5 and 1.5 from its pooled record (live trades count double), applied to the rank score. '
      '<code>pooled_odds()</code> blends a play\'s own stated odds with the record so the probability shown is '
      'calibrated, and <code>quant/sizing.py half_kelly_risk_pct()</code> can only lower the risk per trade.</p>')
    A('<p><b>Journal</b> (<code>research/journal.py</code>, <code>movers.py</code>). At 16:15 the journal loop '
      'builds the day\'s review: the positions opened that session - closed or still open, with where the open '
      'ones stood on the close (<code>opened_rows()</code>) - every closed trade, the mistakes (entered against a '
      'flag, exited early, oversized; an entry is judged the day it is taken), '
      'the shadow outcomes of plays that were shown but not taken, per-strategy tables, and the session\'s '
      'biggest movers with why they moved and whether the bot traded, offered or missed them. Saved to '
      '<code>daily_reviews</code> and <code>data/journal/</code>, shown on the Reports page.</p>')
    A('<p><b>Results</b> (<code>research/results.py</code>, the Results page). What the trading has made, one '
      'account at a time: for each session with a closed trade, the profit before commissions, the commissions (an '
      'estimate at IBKR\'s fixed rate, marked as one, for an IBKR order with none on record) and what was left - as '
      'money, as a share of the account and in R - with the running total. Beside each setup\'s average R stand its '
      'R per dollar risked and its dollars a session, because an average counts every trade alike, whatever it '
      'risked. Two yardsticks run over every session from the first of them to the last, on the same starting '
      'capital: holding the S&amp;P 500 fund (SPY), and the fund bought at each open and sold at each close. Each '
      'session\'s report and the replay\'s show them too.</p>')
    A('<p><b>Left out of statistics.</b> A switch on a trade\'s record (<code>trades.excluded</code>) marks one that '
      'doesn\'t show how its setup trades, such as a test; the app never sets it by itself. The record stays in every '
      'list and counts in no statistic: the Results page (which counts it again when asked to), its setup\'s '
      'real-trade record and what is made from that (the evidence weight, the odds, the half-Kelly size), the '
      'session\'s report - one written before the mark is counted again as it is read - and the training set. '
      'Today\'s P/L, the loss stops, the cooldown and the day-trade count still count it.</p>')
    A('<p><b>The learning storage.</b> Everything above judges strategies as a whole. To judge one play at a '
      'time, the app keeps what every play looked like at the decision next to what happened to it, for three '
      'populations: the trades taken (<code>trades.entry_context</code>), the plays shown and not taken '
      '(<code>shadow_trades</code>, from the review) and the replay\'s simulated trades (<code>sim_trades</code>, '
      'from a sink on the runner). One function, <code>research/features.py play_features()</code>, describes a '
      'play with a fixed, versioned set of keys, and <code>research/dataset.py</code> joins the three. The '
      'companion guide <code>docs/AutoTradeBot-learning.pdf</code> covers the model trained on it, its '
      'validation and how it plugs into the gates.</p>')
    A('<p><b>A test bench for other ideas</b> (<code>research/event_study.py</code>, '
      '<code>research/ledger.py</code>). The replay re-tests the chart setups and nothing else. The bench takes a '
      'table of events - a stock, the moment the information was public, a side, a tag - and follows each on daily '
      'candles: in at the first open after it was public, out at the close of the 1st, 3rd and 5th session, with '
      'SPY\'s move over the same sessions and the costs taken off. A rule passes when its edge is more than luck '
      '(ranges come from resampling runs of four whole weeks), its trades make money after costs, a control group '
      'shows that the tag isn\'t merely standing in for the week, and the edge doesn\'t live in one stock or one '
      'week; too few events is "cannot say". Before it runs, a rule is written to the ledger '
      '(<code>data/research/ledger.jsonl</code>, which only grows) with hashes of its code, settings and inputs. It '
      'runs once, and the k-th test on the same sessions may have a 5%/k chance of luck. Nothing in the running app '
      'imports either module.</p>')
    A('<p><b>Market regime</b> (<code>engine/market_regime.py</code>, <code>quant/regime.py</code>). A two-state '
      'Markov switching model fitted by EM on three years of SPY daily returns gives the probability the market is '
      'in its turbulent state today. It feeds the <code>turbulent_market</code> noise flag and the header pill.</p>')

    # ---- 8 dashboard + API -----------------------------------------------------------------------
    A('<h2>8. The dashboard and the API</h2>')
    A('<p>The browser loads <code>index.html</code>, which imports <code>js/main.js</code>. Each panel is a module '
      'with an <code>init()</code>; <code>state.js</code> holds the shared state and a tiny pub/sub '
      '(<code>on(topic)</code>, <code>emit(topic)</code>); <code>events.js</code> opens the WebSocket, and every '
      'event either patches the state or triggers a fetch. Nothing is computed in the browser that the engine '
      'already knows: the engine\'s <code>snapshot()</code> is the single source of truth.</p>')
    A(table(["Module", "Panel / job"], [
        ("topbar.js, ui.js, tooltips.js", "the header pills (connection, market session, regime, equity), the drawer "
         "and tabs, hover help; and the banners: the Gateway needs you, a record that disagrees with the account's "
         "share count (with its Fix button), open positions of another IBKR account, live but disarmed"),
        ("plays.js, chart.js, sheet.js", "the board of plays, the detail panel with the candle chart and exit routes; "
         "chart.js also draws the trade record's chart (GET /api/trades/{id}/chart: candles, levels, marks, standing) "
         "with a crosshair and a drag that measures a move for the position"),
        ("autopilot.js", "Autopilot on/off, dry run, types, its limits (each held to the range the server "
         "sends); the strip that says what it is doing and why, with Re-arm after the several-session loss stop; the "
         "stopped-for-the-day banner"),
        ("filters.js, strategies.js, settings.js", "the filter bar (sides, timeframes, sectors, and the sliders "
         "for the day / swing split, the position size factor and the most one position may hold), the strategy "
         "catalogue with weights in plain words, the scan schedule"),
        ("blotter.js, orders.js, notes.js", "open and closed trades (each record a panel with its chart, live while "
         "it's open, and a Statistics switch: Leave out, or Count it again), untracked shares, working orders, "
         "Autopilot notes"),
        ("scan.js, watchlist.js", "the scan status bar and the hot list / buffers / decisions"),
        ("reports.js, journal.js, movers.js", "the Reports page: reviews, movers, strategy tables"),
        ("results.js, yardstick.js", "the Results page: one account at a time, session by session - before "
         "commissions, the commissions, after them, in R - beside the S&amp;P 500 fund held, and bought at each open "
         "and sold at each close, over the same sessions"),
        ("signals.js, social.js, pairs.js, connections.js, quit.js", "the Signals page and its social-media "
         "table, the pairs desk, the Connections "
         "drawer (routing, .env), the quit dialog"),
    ]))
    A('<h3>REST routes (server/app.py)</h3>')
    A(table(["Route", "Method", "Engine call"], [
        ("/api/state", "GET", "snapshot(): account, positions, autopilot, filters, market, scan, pnl, venue ..."),
        ("/api/price/{symbol}", "GET", "price_of(): one stock's latest price, pre-market and after-hours included, "
         "with its time and session (asks IBKR at most every 15 s per stock)"),
        ("/api/plays[?full=1], /api/plays/{id}, /api/plays/{id}/assess | approve | reject | chart", "GET/POST",
         "current_plays() (slim rows - what the table shows - unless full=1), play_row() (one play whole, for "
         "the row's hover; 404 once it has left the board), assess_play() (after watch_play(): the play opened "
         "streams ahead of the other plays), approve_play() (the body is the order as the panel drew it - entry, stop, "
         "target, qty - and it is refused when that has changed), reject_play(), play_chart()"),
        ("/api/trades, /api/trades/{id}/close | managed | statistics | record | chart, /api/trades/close-all",
         "GET/POST",
         "trade lists, close_position(), set_trade_managed(), set_trade_excluded() "
         "(leave a record out of statistics, or count it again), trade_record(), trade_chart() (the record's "
         "candles, marks and standing), close_all_positions()"),
        ("/api/positions/untracked/{symbol}/close, /api/positions/mismatch/{symbol}[/fix]", "GET/POST",
         "close_untracked(); mismatch_preview() (the dashboard's header even on this read) and fix_mismatch(), for a "
         "record holding more shares than the account"),
        ("/api/results[?left_out=1]", "GET", "results(): each account's sessions after commissions; left_out=1 counts "
         "the records left out of statistics too"),
        ("/api/orders[/cancel-all], /api/pnl, /api/account/refresh", "GET/POST", "active_orders(), "
         "cancel_working_orders() (all but the stops and targets resting for open positions), pnl_summary(), "
         "refresh_account_now() "
         "(which also calls refresh_prices())"),
        ("/api/autopilot[/rearm], /api/filters, /api/strategies[/{key}|/reset]", "GET/POST",
         "set_autopilot(), rearm_autopilot(), set_filters(), set_strategy(), reset_strategies()"),
        ("/api/scan, /api/settings, /api/watchlist", "GET/POST", "request_scan(kind), set_scan_settings(), "
         "watchlist_state()"),
        ("/api/replay[/history], /api/journal[/{session}[/movers/{symbol}/chart]|/review], /api/signals[...]",
         "GET/POST",
         "start_replay(), replay_state(), journal_review(), mover_chart(), review_session(), "
         "signals_state(), check_signals()"),
        ("/api/pairs, /api/pairs/enter, /api/pairs/trades/{id}/close, /api/pairs/chart", "GET/POST",
         "pairs_state(), enter_pair(), close_pair(), pair_chart()"),
        ("/api/mode, /api/paper/reset, /api/capital[/split|/size_factor|/max_position_pct]", "GET/POST",
         "set_mode(), reset_paper(), capital_state(), set_capital(), set_size_factor(), set_max_position_pct(), "
         "set_capital_split()"),
        ("/api/setup[/secrets|/reconnect|/ibkr/test|/paper-platform], /api/quit[/cancel]", "GET/POST",
         "the dashboard's header even on a read: setup_state(), save_secrets(), reconnect(), probe_ibkr(), "
         "set_paper_platform(), quit_preview(), begin_quit(), cancel_quit()"),
        ("/ws", "WebSocket", "closed with 1008 before accept when the client, Host, Origin or Sec-Fetch-Site "
         "fails the check below; otherwise "
         "a queue on the EventBus; first message is a full snapshot (the account id shows only its end), then "
         "the plays as slim rows, like every later plays push"),
    ]))
    A('<p>Answers over 2 KB go gzipped (FastAPI\'s <code>GZipMiddleware</code>); the WebSocket does not pass '
      'through it.</p>')
    A('<p>Every request passes <code>security.py</code>\'s check first (a refusal is a 403): the client must be '
      'this computer and the <code>Host</code> a name for it; an <code>Origin</code> must be the dashboard\'s '
      'own - http, the same port, 127.0.0.1, localhost or [::1] - so a page another program serves on another '
      'port is refused; on '
      '<code>/api/</code> and <code>/ws</code> a <code>Sec-Fetch-Site</code> other than same-origin or none is '
      'refused; and a write needs <code>X-ATB-Request: 1</code>. There are no generated API docs. Every answer '
      'carries <code>X-Frame-Options: DENY</code>, <code>X-Content-Type-Options: nosniff</code> and a '
      '<code>Content-Security-Policy</code> that runs only the dashboard\'s own script files (no inline script '
      'or <code>onclick=</code>; inline styles are allowed) and lets no other site frame the page.</p>')
    A('<h3>Events on the bus (core/eventbus.py)</h3>')
    A('<p><code>engine.started</code>, <code>account.snapshot</code>, <code>prices.tick</code> (the streamed '
      'prices that moved, at most once a second), <code>plays.updated</code>, '
      '<code>plays.changes</code>, <code>play.decided</code>, <code>scan.started</code> / <code>progress</code> / '
      '<code>completed</code> / <code>failed</code>, <code>signals.updated</code>, '
      '<code>watchlist.updated</code>, <code>orders.updated</code>, <code>orders.adopted</code>, '
      '<code>order.filled</code> / <code>failed</code> / <code>unconfirmed</code> / <code>unbooked</code>, '
      '<code>trade.closed</code> / <code>reduced</code> / <code>overdue</code> / <code>statistics</code>, '
      '<code>trades.removed</code>, <code>exit.triggered</code>, <code>exit.scaled</code>, '
      '<code>exit.stop_moved</code>, <code>exit.failed</code>, <code>exit.not_held</code>, '
      '<code>stop.placed</code> / <code>moved</code> / <code>cut</code> / <code>lost</code> / <code>missing</code> / '
      '<code>failed</code>, <code>target.placed</code>, '
      '<code>autopilot.entered</code>, <code>autopilot.would_enter</code>, <code>autopilot.skipped</code>, '
      '<code>autopilot.blocked</code>, <code>autopilot.daily_loss</code>, <code>autopilot.rolling_loss</code>, '
      '<code>autopilot.config</code>, '
      '<code>broker.connected</code> / <code>disconnected</code> / <code>reconnected</code> / <code>down</code> / '
      '<code>switched</code>, <code>positions.mismatch</code>, <code>positions.drift</code>, '
      '<code>position.earnings_ahead</code>, '
      '<code>journal.updated</code>, <code>replay.started</code> / <code>progress</code> / <code>completed</code> / '
      '<code>failed</code>, <code>model.trained</code>, <code>pairs.updated</code> / <code>entered</code> / '
      '<code>opened</code> / <code>exiting</code> / <code>closed</code> / <code>failed</code> / <code>broken</code>, '
      '<code>capital.updated</code>, '
      '<code>filters.updated</code>, <code>strategies.updated</code>, <code>settings.updated</code>, '
      '<code>quit.requested</code> / <code>started</code> / <code>progress</code> / <code>done</code> / '
      '<code>cancelled</code>, '
      '<code>engine.disarmed</code>.</p>')

    # ---- 9 the important functions ---------------------------------------------------------------
    A('<h2>9. The functions that matter most</h2>')
    A('<p>If you read only part of the code, read these. Paths are relative to <code>autotradebot/</code>.</p>')
    fns = [
        ("engine/engine.py", "TradingEngine.start()", "binds the broker, reads the account, launches the eleven loops"),
        ("engine/engine.py", "_due_scan()", "decides which scan is due (full / gappers / cycle / fast / plays)"),
        ("engine/engine.py", "_run_scan(kind)", "runs it, records the scan_runs row, replaces the board, notes changes, "
         "hands the board to Autopilot"),
        ("engine/engine.py", "snapshot()", "the dict the dashboard renders from; everything else is derived from it"),
        ("engine/engine.py", "assess_play(id)", "session validity, PDT, sizing, arm state, R:R - the yes/no before "
         "any order"),
        ("engine/engine.py", "approve_play(id, shown)", "sends a play's entry: refused when the order is no longer the "
         "one the panel showed, or when its row can't be saved first"),
        ("engine/engine.py", "_chase_check(), _repriced_check()", "the last look at the live quote before an entry "
         "goes out: refused through the stop, on a wide spread or a chase, or with no price; a limit the price has "
         "run past is re-priced off the ask (a short's off the bid), and its reward:risk and size are judged again"),
        ("engine/engine.py", "open_risk_usd(), open_losses_usd()", "the risk already at work, which a new trade's size "
         "leaves room for; and what the open trades have lost today, which the daily loss stop counts"),
        ("engine/engine.py", "_reconcile_open_trades()", "compares records with the broker's positions; settles a "
         "gone position from its fills, or on an estimate the record's notes say is one (_settle_gone, _exit_fill); "
         "reports size mismatches; leaves the records of another IBKR account alone (_other_account)"),
        ("engine/engine.py", "_refresh_account()", "reads the account; keeps the last snapshot when IBKR is slow (a "
         "slow answer never reads as an empty account)"),
        ("scanner/scanner.py", "Scanner.run_full() / run_cycle() / run_gappers()", "the three scans (section 3)"),
        ("scanner/heat.py", "daily_metrics(), rank_by_daily_heat(), intraday_metrics(), rank_gappers()",
         "how a stock earns attention: relative volume, move in ATRs, distance to the 20-day extreme, range, "
         "dollar volume"),
        ("scanner/watchlist.py", "DayWatchlist.apply_cycle()", "adopt a buffer name into the hot list, keep it "
         "waiting, or drop it"),
        ("scanner/evaluator.py", "evaluate()", "context, strategies, noise flags, readings, score, signal nudges"),
        ("strategies/base.py", "StrategyContext", "memoised indicators shared by all setups on one stock"),
        ("strategies/base.py", "Strategy._mk_play()", "builds a Play with the geometry floors and the "
         "Douglas-style explanation"),
        ("strategies/base.py", "calibrated_probability()", "blends the setup's odds with the pooled record"),
        ("scanner/noise.py", "context_flags(), quant_flags(), event_flags()", "the noise checks from the books"),
        ("scanner/filters.py", "expected_r(), rank_score()", "a play's value per unit of risk, and its rank"),
        ("risk/position_sizing.py", "size_play()", "shares from the risk budget, with every cap and its label"),
        ("execution/autopilot.py", "AutoPilot.consider(), _pre_gate(), proof_missing(), daily_loss_reason()",
         "the gates of section 4"),
        ("execution/executor.py", "execute_play(), close_trade(), sync_open_orders(), adopt_working_orders()",
         "orders in and out, fills booked, orders already at the broker followed after a restart"),
        ("execution/exit_manager.py", "ExitManager.run_once() -> _manage()", "stop, target, scale-out, EOD flatten, "
         "time stop, break-even, trailing (figure 5); run_once(only=...) re-checks the stocks a streamed tick moved"),
        ("execution/protective_stops.py", "_protect_positions(), _stand_down(), _watch_stops(), _book_target_fill()",
         "the stop and the target resting at IBKR for each open trade, in one one-cancels-all group: placed, moved with "
         "the record, rebuilt after the scale-out, stood down before the app's own exits, booked when they fill, swept "
         "when their trade is gone"),
        ("execution/protective_stops.py", "_fit_to_shares(), _look_for_unseen_fills()", "stops are cut down to the "
         "shares the account really holds, so they can't sell more than is there; and after a start, what the open "
         "trades' own orders filled while the app was off is booked before anything rests or moves for them"),
        ("execution/order_builder.py", "plan_order(), build_entry_order(), crossing_limit()", "which order type and "
         "session a play may use; the limit that crosses the spread, never beyond the most the entry may pay"),
        ("brokers/ibkr_adapter.py", "IbkrBroker (get_account, history_many, place_order, get_fills, "
         "news_headlines)", "everything IBKR, on one asyncio loop thread with timeouts"),
        ("brokers/paper_adapter.py", "PaperBroker.place_order(), poll()", "the simulator's fills on real prices"),
        ("execution/autopilot.py", "kind_slots(), _kind_full(), settings_changed()", "Autopilot's positions and daily "
         "entries divide between day and swing trades the way the trading capital's slider does; a settings change "
         "hands back the plays it had refused for the day"),
        ("execution/autopilot.py", "decorate_play(), _waiting_for(), _play_check()", "the play's bar: green when "
         "Autopilot would take it on its next pass, amber (with the cap's reason) when it passes the checks but a cap "
         "is full; a play it won't take says why in the gate's own words (_play_check, which _pre_gate calls too), "
         "and one the engine's assessment refused says that refusal"),
        ("execution/autopilot.py", "replay_loser(), replay_losers()", "with proof not asked for, a day setup with "
         "evidence it loses - its replay and held-out sessions, or its own trades - is skipped; listed for the "
         "settings and kept with each trade"),
        ("engine/board.py", "PlayBoard.replace(new_candle=..., min_confirmations=...), MAX_CANDLE_GAP",
         "a day play's confirmation counts only on a newer 5-minute candle (evidence.bar_at), whichever scan reads "
         "it; more than 2 candles between sightings starts the count again; reaching Autopilot's minimum stamps "
         "evidence.confirmed_at"),
        ("risk/position_sizing.py", "liquidity_cap()", "one order's shares are at most risk.max_adv_pct (1%) of the "
         "stock's median daily volume over 20 completed sessions (evidence.adv_shares); under one share the engine "
         "refuses the play as too thin"),
        ("data/market_data.py", "last_seen(), refresh_prices(), price_now()", "the newest price the app holds and "
         "when it's from, with no broker request; one batched fetch of one-minute candles for every play and "
         "position, pre-market and after-hours included, kept apart from the quotes the exits act on"),
        ("engine/engine.py", "refresh_prices(), _marks()", "Refresh prices the board and the positions; a position's "
         "mark is the app's own price when fetched in the last APP_MARK_S (120 s), else the broker's"),
        ("data/streams.py", "StreamManager.sync(), fresh(), prefer(), take_moves()", "the line budget: IBKR streams "
         "for at most execution.stream_lines stocks (80; 0 = none) - the positions and working entries, then the plays "
         "the operator opened in the last 5 minutes, the plays Autopilot would take and the best of the rest, then "
         "the watch tier (Scanner.watch_symbols(): the hot list, IBKR's live-scan movers, kept and next buffer "
         "names, up to execution.stream_watch, 50); quote() serves a stream that ticked in the last 2 s, else a "
         "snapshot as before"),
        ("brokers/ibkr_adapter.py", "IbkrBroker.set_streams(), streamed_quote(), _on_tickers()", "the streams on the "
         "IB loop thread: only on proven real-time data, a stock's quote kept once its bid, ask and last have all "
         "come; a refusal of lines (101) lowers the budget from the tail (the watch tier, then the plays - never the "
         "positions), a stock IBKR won't stream is dropped"),
        ("engine/engine.py", "_stream_loop(), _price_push_loop(), watch_play()", "points the streams at what matters "
         "every 5 s, or at once on a new board, an order or a play opened on the dashboard; sends the streamed "
         "prices that moved as prices.tick, at most once a second"),
        ("engine/engine.py", "_live_scan_once(), _thin_live_names()", "every minute in regular hours IBKR's three "
         "live scans (IbkrBroker.market_scan: one open at a time, always cancelled) put up to scanner.live_scan (10) "
         "movers the morning's ranking missed into the watch tier; one thin on today's dollar volume is left out"),
        ("execution/executor.py", "expire_entries(), _on_unfilled(), on_entry_unfilled", "calls off a day entry "
         "unfilled after 10 minutes and any entry part-filled 30 s ago (the rest cancelled, the part booked); an "
         "entry that bought nothing is saved CANCELED/ERROR with why (_note -> repo.settle_play) and Autopilot is "
         "told; the claim on a finished order is its pop from _pending, so two sync passes never book it twice"),
        ("execution/autopilot.py", "entry_unfilled(), _reserve(), _release(), SENT_CEILING", "a day's entry slot is "
         "taken before the order goes out and handed back, once, when it bought nothing (not when the broker lost "
         "it); the ids that can come back persist as counted_today; at most twice the cap in orders a day"),
        ("execution/autopilot.py", "rolling_loss_reason(), rearm(), limit_ranges()", "the several-session loss stop, "
         "which holds until the owner re-arms Autopilot; and how far the dashboard may set each limit "
         "(autopilot.ceilings in config.yaml)"),
        ("execution/exit_manager.py", "stop_locked(), intraday_time_stop", "a day trade past its setup's window whose "
         "stop isn't at break-even is closed (time-stop); the replay's _step does the same"),
        ("engine/engine.py", "_settle_short()", "a record over the broker's count because one of its own orders sold "
         "shares it never booked (an exit called off part-filled; its stop or target filling while the app wasn't "
         "following it): booked from the fills tagged exit:/stop:/tgt:<trade>, each order at its own price and "
         "reason, past what the record booked, capped at the difference"),
        ("execution/protective_stops.py", "_watch_unprotected(), unprotected()", "a position with no stop at the broker "
         "for 90 s is reported with the reason, and again every 5 minutes; it places nothing"),
        ("engine/engine.py", "_replay_after_full_scan()", "the morning full scan finishing starts the day's replay "
         "(replay.daily): once a session, remembered across a restart"),
        ("persistence/repository.py", "open_trade(), close_trade() - entry_latency_s / exit_latency_s", "the seconds "
         "from an order going out to its fill coming back, kept per trade for the training set and the daily review"),
        ("engine/engine.py", "_settings_changed()", "called by every live setter (split, capital, filters, strategies, "
         "Autopilot, account switch, a finished replay): re-sizes and republishes the plays, publishes Autopilot's "
         "state, pulls the board re-check forward - and never places an order itself"),
        ("engine/day_state.py", "DayStateOps._save_day(), _restore_day()", "saves the board and the scans' state as "
         "the day goes; start() picks up the current session's, never a price"),
        ("engine/reconcile.py", "PositionCheck.gone(), share_counts()", "when a missing position counts as gone "
         "(fresh account, settled connection, grace, two misses)"),
        ("persistence/repository.py", "open_trade(), reduce_trade(), close_trade(), trade_record(), pnl_summary()",
         "the trade ledger and its R multiples"),
        ("research/in_play.py", "metrics_history(), in_play()", "the day-trade replay's stocks: each past session's "
         "hottest by daily heat as of the session before, and its biggest gaps - the morning scan, point in time"),
        ("research/history.py", "IntradayHistory.load(), load_days()", "5-minute candles kept on disk; load_days "
         "fetches only a stock's sessions in play and the four before each"),
        ("research/replay.py", "replay_intraday(), replay_swing(), summarize(), learned_skips()", "the backtest "
         "and its records"),
        ("research/runner.py", "ReplayRunner.start(), replay_job(), session_chunks()", "the parallel replay"),
        ("research/weights.py", "evidence_multiplier(), pooled_odds()", "how records change scores and odds"),
        ("research/features.py", "play_features()", "a play as one flat, versioned row of features - the same "
         "for live, shadow and replayed plays"),
        ("research/dataset.py", "training_rows(), write_csv()", "the training set joined from the three "
         "populations"),
        ("persistence/repository.py", "save_sim_trades(), save_shadow_trades()", "the learning tables' writers"),
        ("research/journal.py", "build_review(), opened_rows(), find_mistakes(), shadow_outcomes(), lessons()",
         "the daily review: positions opened, trades closed, mistakes, plays not taken, lessons"),
        ("research/results.py", "build_results(), session_rows(), yardsticks()", "the Results page: each account's "
         "sessions before and after commissions, beside the market over the same ones; a record marked by "
         "set_trade_excluded() is left out unless the page is asked to count it"),
        ("research/event_study.py", "register(), run(), verdict()", "a rule tested on daily candles around dated "
         "events: written to the ledger first, run once, and judged against a bar that every earlier test on the same "
         "sessions lowers"),
        ("research/ledger.py", "Ledger", "the append-only file of those tests; each line carries the hash of the one "
         "before, and a changed file is refused"),
        ("pairs/desk.py", "PairDesk.refresh(), watch(), enter(), manage(), close()", "the pairs desk: both legs, "
         "the z-score bands, the time stop"),
        ("quant/*", "adf(), hurst(), half_life(), fit_garch11(), fit_markov_switching(), johansen(), best_band()",
         "the books' models in NumPy"),
        ("util/clock.py", "market_status(), current_session(), time_of_day(), next_trading_day()", "the NYSE "
         "calendar and sessions everything is timed by"),
        ("server/app.py", "create_app()", "routes to engine methods; the WebSocket fan-out"),
    ]
    A(table(["File", "Function(s)", "What it does"], [(c(f), c(n), esc(d)) for f, n, d in fns]))

    # ---- 10 glossary --------------------------------------------------------------------------
    A('<h2>10. Trading terms, explained for a computer scientist</h2>')
    A(table(["Term", "Meaning in this app"], [
        ("Candle / bar (OHLCV)", "one time bucket of prices: open, high, low, close and volume. Daily candles for "
         "swings, 5-minute candles for day trades. Stored as pandas DataFrames indexed by New York time."),
        ("Long / short", "long = buy first, profit if the price rises; short = sell borrowed shares first, profit "
         "if it falls. Side.sign is +1 / -1 and every formula multiplies by it."),
        ("Entry, stop, target", "entry: the price the plan wants; stop: the price at which the idea is wrong and the "
         "position is closed; target: where profit is taken. The stop is a sunk-cost guard, not a prediction."),
        ("R (risk unit), R multiple", "R = |entry - stop| per share, the amount risked. A trade that gains 2R made "
         "twice what it risked. Expectancy in R is the average R per trade, the one number that compares "
         "strategies."),
        ("Reward-to-risk (R:R)", "(target - entry) / (entry - stop). Aziz requires >= 2; the ranking uses expected "
         "value instead so a tightened stop cannot game it."),
        ("Position sizing, the 2% rule", "shares = (equity x risk%) / R. Risk 1% per trade here (Aziz allows 2%), "
         "at most 4% open across positions and pairs."),
        ("Half-Kelly", "the Kelly criterion gives the bet fraction that maximises log growth from win rate and "
         "payoff; half of it is the conventional safe version. It can only lower the configured risk %."),
        ("Slippage, commission, bps", "the cost of a fill vs the quoted price, and the broker's fee. 1 bp = 0.01%. "
         "The replay charges 5 bps slippage on a market fill, 1 bp commission on every fill, and IBKR's $0.005 a share "
         "(at least $1, at most 1% of the order) on top."),
        ("Bracket order", "an entry order with a stop order and a target order attached; the broker cancels one "
         "when the other fills. IBKR supports it natively."),
        ("Day trade vs swing", "a day trade opens and closes the same session (and counts against the "
         "pattern-day-trader rule in a small live account); a swing is held days."),
        ("PDT rule", "US rule: under $25k equity, at most 3 day trades in 5 sessions. risk/pdt_guard.py enforces "
         "it in live mode."),
        ("VWAP", "volume-weighted average price since the open: the day's fair price for institutions. Being above "
         "it is bullish context."),
        ("ATR", "average true range: the typical candle range over 14 bars. Used as a volatility yardstick for "
         "stops and floors."),
        ("EMA, RSI, MACD, Bollinger, Keltner, ADX", "standard indicators in indicators/ta.py: smoothed price, "
         "momentum oscillators, volatility bands, a trend-strength measure."),
        ("Support / resistance", "price levels where reversals clustered before (analysis/levels.py clusters "
         "swing highs and lows)."),
        ("Gap, gapper, RVOL", "a gap is today's open far from yesterday's close; a gapper is a stock gapping "
         "pre-market on volume; RVOL is today's volume relative to the average - attention."),
        ("Mean reversion vs momentum", "two regimes of price behaviour. ADF / Hurst / variance-ratio tests "
         "(quant/stationarity.py) say which one a series is in; reversal setups are refused on a trending series "
         "and vice versa."),
        ("Half-life", "for a mean-reverting series, the time for a deviation to halve (from an AR(1) fit). Sets the "
         "expected hold of a reversal trade."),
        ("GARCH(1,1), EWMA", "volatility models where today's variance depends on yesterday's shock and variance. "
         "The forecast sets a stop floor while volatility is rising."),
        ("Regime (Markov switching)", "a hidden two-state model (calm / turbulent) fitted to SPY returns; the "
         "filtered probability of the turbulent state is the market pill."),
        ("Cointegration, pairs, z-score", "two stocks whose price spread is stationary. The spread's z-score says "
         "how stretched it is; enter at the band, exit at the mean, stop past the stop band. Engle-Granger and "
         "Johansen are the tests."),
        ("Held-out (out of sample)", "the latest third of the replay's sessions, judged separately: a setup must "
         "work on data it was not chosen on."),
        ("Expectancy, profit factor, drawdown", "average R per trade; gross wins / gross losses; the worst peak-"
         "to-trough run of losses."),
        ("Paper vs live", "paper = a practice account with real prices and no money (IBKR's, or the built-in "
         "simulator). Live = real money on port 4001."),
        ("Scale-out", "sell half at the first target and move the stop to break-even; let the rest run to the "
         "second target."),
        ("MFE / MAE", "maximum favourable / adverse excursion: the best and worst the trade went while open."),
        ("Form 4, 8-K, EDGAR", "SEC filings: insider trades (Form 4), material events including earnings (8-K "
         "item 2.02), and EDGAR is the SEC's free API for them."),
        ("Yardstick", "what the market gave over the same sessions: holding the S&amp;P 500 fund, or buying it at each "
         "open and selling it at each close - the only part of its move a bot that is flat by every close can have."),
        ("Event study, test ledger", "what stocks did over the sessions after something became known, averaged over "
         "many events with the market's move and the costs taken off. The ledger counts every test made on the same "
         "sessions: the more rules are tried, the luckier the best one looks."),
    ]))
    A('<p class="small">Generated from the code as of 27 December 2026 (master). '
      'When the code changes, the README and this guide should be updated together.</p>')
    return "".join(parts)


if __name__ == "__main__":
    OUT.write_text(build(), encoding="utf-8")
    print("wrote", OUT, OUT.stat().st_size, "bytes")
