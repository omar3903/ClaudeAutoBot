"""Where the signals are kept: insider trades, the SEC filings already read (so none
is fetched twice), company news with its sentiment, and the social-media lists."""

from __future__ import annotations

import datetime as dt
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import delete, func, insert, select

from ..persistence.db import session_scope
from ..persistence.models_orm import FilingRead, InsiderTradeLog, NewsLog, SocialLog
from ..util import clock
from .accepted import UTC, superseded
from .edgar import FilingRef
from .form4 import BUY, InsiderTrade
from .news import NewsItem
from .social import SocialList, SocialRow

_TRADE_FIELDS = ("accession", "line", "symbol", "issuer_cik", "issuer_name", "owner_cik", "owner_name", "role",
                 "title", "code", "trade_date", "shares", "price", "shares_after", "planned", "direct", "offering")
_SOCIAL_FIELDS = ("symbol", "mentions", "spread", "tone", "bull", "bear", "attention", "usual")
_CHUNK = 500                       # keys per IN (...) - SQLite caps a statement's parameters


class SignalStore:
    # ---- insider filings ----------------------------------------------------- #
    def unread(self, refs: Sequence[FilingRef]) -> List[FilingRef]:
        """The filings in ``refs`` that haven't been read yet."""
        done = set()
        keys = list({r.accession for r in refs})
        with session_scope() as s:
            for i in range(0, len(keys), _CHUNK):
                done.update(s.scalars(select(FilingRead.accession).where(FilingRead.accession.in_(keys[i:i + _CHUNK]))))
        return [r for r in refs if r.accession not in done]

    def save_filing(self, ref: FilingRef, trades: Sequence[InsiderTrade]) -> None:
        """A filing's trades, and that it was read - even when it had none."""
        with session_scope() as s:
            for t in trades:
                s.merge(InsiderTradeLog(**{f: getattr(t, f) for f in _TRADE_FIELDS}, filed=ref.filed))
            s.merge(FilingRead(accession=ref.accession, form=ref.form, filed=ref.filed, trades=len(trades)))

    def insider_trades(self, since: dt.date, symbols: Optional[Iterable[str]] = None) -> List[InsiderTrade]:
        q = select(InsiderTradeLog).where(InsiderTradeLog.trade_date >= since)
        with session_scope() as s:
            if symbols is None:
                return [_trade(r) for r in s.scalars(q)]
            wanted = list(dict.fromkeys(symbols))
            return [_trade(r) for i in range(0, len(wanted), _CHUNK)
                    for r in s.scalars(q.where(InsiderTradeLog.symbol.in_(wanted[i:i + _CHUNK])))]

    def insider_filings(self, since: dt.date, symbols: Optional[Iterable[str]] = None,
                        limit: int = 500) -> List[Dict[str, Any]]:
        """Insider trades filed since ``since``, the latest filings first, each with the day it was
        filed - for the dashboard."""
        q = (select(InsiderTradeLog).where(InsiderTradeLog.filed >= since)
             .order_by(InsiderTradeLog.filed.desc(), InsiderTradeLog.trade_date.desc()).limit(limit))
        if symbols is not None:
            q = q.where(InsiderTradeLog.symbol.in_(list(dict.fromkeys(symbols))[:_CHUNK]))
        with session_scope() as s:
            return [{**_trade(r).as_row(), "filed": r.filed.isoformat() if r.filed else None} for r in s.scalars(q)]

    def symbols_traded(self, since: dt.date) -> List[str]:
        """Stocks with insider trades on or after ``since``."""
        with session_scope() as s:
            return sorted(set(s.scalars(select(InsiderTradeLog.symbol).where(InsiderTradeLog.trade_date >= since))))

    def recent_buyers(self, since: dt.date) -> Dict[str, int]:
        """Stocks whose insiders bought since ``since`` - outside 10b5-1 plans and offerings -
        with their companies' CIKs."""
        q = (select(InsiderTradeLog.symbol, InsiderTradeLog.issuer_cik)
             .where(InsiderTradeLog.code == BUY, InsiderTradeLog.planned.is_(False),
                    InsiderTradeLog.offering.is_(False), InsiderTradeLog.trade_date >= since).distinct())
        with session_scope() as s:
            return {symbol: int(cik or 0) for symbol, cik in s.execute(q)}

    # ---- news -------------------------------------------------------------- #
    def save_news(self, items: Sequence[NewsItem]) -> int:
        """Keeps the stories not kept yet; returns how many were new. An SEC filing kept already follows its
        acceptance time where the kept one gives way: SEC's file can give a new filing a wrong time and put it
        right later (signals/accepted.py)."""
        by_key = {i.key: i for i in items}
        if not by_key:
            return 0
        with session_scope() as s:
            have = {row.key: row for row in s.scalars(select(NewsLog).where(NewsLog.key.in_(list(by_key))))}
            for key, i in by_key.items():
                row, published = have.get(key), _naive_utc(i.published_at)
                if row is None:
                    s.add(NewsLog(key=key, symbol=i.symbol, source=i.source, provider=i.provider[:40], kind=i.kind,
                                  headline=i.headline[:500], url=i.url[:500], ref=i.ref[:80], items=i.items[:60],
                                  published_at=published))
                elif i.source == "sec" and _gives_way(row.published_at, i):
                    row.published_at = published
        return len(by_key) - len(have)

    def news(self, symbols: Optional[Iterable[str]], since: dt.datetime,
             limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """Stories about ``symbols`` (every stock: None) published since ``since``, newest first."""
        q = select(NewsLog).where(NewsLog.published_at >= _naive_utc(since)).order_by(NewsLog.published_at.desc())
        if symbols is not None:
            q = q.where(NewsLog.symbol.in_(list(symbols)))
        with session_scope() as s:
            return [_news_row(r) for r in s.scalars(q.limit(limit) if limit else q)]

    def sentiment_counts(self, since: dt.datetime) -> Dict[str, int]:
        """Headlines published since ``since`` and how many of them have a sentiment. Filings aren't
        scored, so they aren't counted."""
        q = select(func.count(), func.count(NewsLog.sentiment)).where(
            NewsLog.published_at >= _naive_utc(since), NewsLog.kind != "filing")
        with session_scope() as s:
            total, scored = s.execute(q).one()
        return {"headlines": int(total or 0), "scored": int(scored or 0)}

    def unscored_news(self, limit: int = 200) -> List[Tuple[str, str]]:
        """(key, headline) of the newest headlines without a sentiment yet. Filings are
        described by their items, not written as prose, so they aren't scored."""
        with session_scope() as s:
            rows = s.scalars(select(NewsLog).where(NewsLog.sentiment.is_(None), NewsLog.kind != "filing")
                             .order_by(NewsLog.published_at.desc()).limit(limit))
            return [(r.key, r.headline) for r in rows]

    def set_sentiment(self, scores: Dict[str, Tuple[float, float]]) -> None:
        """``scores``: key -> (sentiment from -1 to 1, the model's confidence)."""
        with session_scope() as s:
            for key, (score, confidence) in scores.items():
                row = s.get(NewsLog, key)
                if row is not None:
                    row.sentiment, row.sentiment_conf = float(score), float(confidence)

    # ---- social media -------------------------------------------------------- #
    def save_social(self, found: SocialList) -> None:
        """Keeps the list in place of the one read earlier in the same part of the day - before the open, or since -
        and each stock asked about by name, once a day."""
        at = found.read_at.astimezone(clock.NY)
        place = {"day": at.date(), "part": "pre" if at.time() < clock.OPEN else "day", "source": found.source}
        said = [(r, {f: getattr(r, f) for f in _SOCIAL_FIELDS}) for r in found.rows]
        listed = [{**place, "read_at": _naive_utc(found.read_at), **row} for r, row in said if not r.asked_at]
        with session_scope() as s:
            s.execute(delete(SocialLog).filter_by(**place))
            if listed:
                s.execute(insert(SocialLog), listed)
            for r, row in said:
                if r.asked_at:
                    s.merge(SocialLog(**{**place, "part": "own"}, read_at=_naive_utc(r.asked_at), **row))

    def last_social(self, since: dt.datetime) -> List[SocialList]:
        """Each source's last list, if it was read on the day of ``since`` or later, with the stocks asked about by name
        that day."""
        out: List[SocialList] = []
        recent, own = SocialLog.day >= since.astimezone(clock.NY).date(), SocialLog.part == "own"
        with session_scope() as s:
            last = select(SocialLog.source, func.max(SocialLog.read_at)).where(recent, ~own).group_by(SocialLog.source)
            for source, at in s.execute(last).all():
                read_at = at.replace(tzinfo=UTC)
                on = select(SocialLog).where(SocialLog.day == read_at.astimezone(clock.NY).date(), SocialLog.source == source)
                rows = [_social_row(r) for r in s.scalars(on.where(~own, SocialLog.read_at == at))]
                rows += [_social_row(r, r.read_at.replace(tzinfo=UTC)) for r in s.scalars(on.where(own))]
                out.append(SocialList(source, read_at, tuple(rows)))
        return out


def _social_row(r: SocialLog, asked_at: Optional[dt.datetime] = None) -> SocialRow:
    return SocialRow(**{f: getattr(r, f) for f in _SOCIAL_FIELDS}, asked_at=asked_at)


def _trade(r: InsiderTradeLog) -> InsiderTrade:
    row = {f: getattr(r, f) for f in _TRADE_FIELDS}
    row.update(shares=float(r.shares), price=float(r.price), shares_after=float(r.shares_after),
               issuer_cik=int(r.issuer_cik or 0), owner_cik=int(r.owner_cik or 0),
               planned=bool(r.planned), direct=bool(r.direct), offering=bool(r.offering))
    return InsiderTrade(**row)


def _news_row(r: NewsLog) -> Dict[str, Any]:
    return {"key": r.key, "symbol": r.symbol, "source": r.source, "provider": r.provider, "kind": r.kind,
            "headline": r.headline, "url": r.url, "ref": r.ref, "items": r.items,
            "published_at": r.published_at.replace(tzinfo=dt.timezone.utc).isoformat(),
            "sentiment": r.sentiment, "sentiment_conf": r.sentiment_conf}


def _naive_utc(when: dt.datetime) -> dt.datetime:
    return when.astimezone(dt.timezone.utc).replace(tzinfo=None) if when.tzinfo else when


def _gives_way(kept: dt.datetime, filing: NewsItem) -> bool:
    """Whether a filing's kept time (naive UTC) gives way to the one just read: always to a settled one,
    otherwise only where the kept time is the likelier mistake of the two (accepted.superseded)."""
    read = _naive_utc(filing.published_at)
    if kept == read:
        return False
    return filing.time_settled or kept in {_naive_utc(old) for old in superseded(read.replace(tzinfo=UTC), False)}
