"""What is said about stocks on social media, from made-up answers of the two services (made-up stocks)."""

from __future__ import annotations

import datetime as dt
import threading
from types import SimpleNamespace

import pytest
import requests
from sqlalchemy import delete, select

from autotradebot import secrets_store
from autotradebot.config import SignalsCfg
from autotradebot.core.enums import Side
from autotradebot.persistence.db import session_scope
from autotradebot.persistence.models_orm import SocialLog
from autotradebot.signals.book import SignalBook
from autotradebot.signals.service import SignalService
from autotradebot.signals.social import (SocialFeed, SocialList, SocialRow, _day, parse_adanos, parse_apewisdom,
                                         stock_symbol, unusual_note)
from autotradebot.signals.store import SignalStore
from autotradebot.util.clock import NY

UTC = dt.timezone.utc
KEY = "sk_live_made_up"
MONDAY, TUESDAY = dt.date(2026, 9, 14), dt.date(2026, 9, 15)
QUIET = {"bull": None, "bear": None, "score": None, "trend_history": [], "sentiment_score": None}      # a stock without posts


def at(hour, minute=0, day=MONDAY):
    return dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=NY)


def buzz(ticker, mentions=50, bull=50, bear=10, score=40.0, usual=40.0, **more):
    """One stock as Adanos lists it: its attention over the last seven days, today last."""
    return {"ticker": ticker, "company_name": "Made Up", "buzz_score": score, "trend": "rising", "mentions": mentions,
            "sentiment_score": 0.2, "bullish_pct": bull, "bearish_pct": bear, "total_upvotes": 3,
            "unique_authors": mentions - 1, "trend_history": [usual] * 6 + [score], **more}


def named(ticker, mentions, before=1, rank=4):
    return {"rank": 1, "ticker": ticker, "name": "Made Up &amp; Co", "mentions": mentions, "upvotes": 2,
            "rank_24h_ago": rank, "mentions_24h_ago": before}


class Web:
    """Stands in for requests: each address answers with what the test put there, and every request is kept. A stock
    asked about by name has ``said`` as its answer - without one, nobody has posted about it. With another ``status``
    Adanos answers with ``detail``."""

    def __init__(self):
        self.asked, self.said = [], {}
        self.lists = {"/x/": [buzz("SOCA", 1204, 62, 8, 71.0, 35.0), buzz("SOCB")], "/reddit/": [buzz("SOCA", 14)],
                      "apewisdom": {"pages": 1, "results": [named("SOCA", 41, 6), named("SOCC", 3), named("SOCD", 1)]}}
        self.status, self.detail = 200, "made up"
        self.headers = {"X-RateLimit-Remaining-Monthly": "240", "X-RateLimit-Reset-Monthly": "2026-10-01T00:00:00Z"}

    def get(self, url, params=None, headers=None, timeout=None, allow_redirects=True):
        self.asked.append(SimpleNamespace(url=url, params=params or {}, headers=headers or {}, timeout=timeout,
                                          allow_redirects=allow_redirects))
        keyed = "adanos" in url
        if keyed and isinstance(self.status, Exception):
            raise self.status
        if keyed and self.status != 200:
            body = {"detail": self.detail}
        elif url.endswith("/compare"):
            body = {"period_days": 1, "stocks": [self.said.get(s) or buzz(s, 0, **QUIET) for s in params["tickers"].split(",")]}
        else:
            body = next(rows for part, rows in self.lists.items() if part in url)
        if keyed and isinstance(body, list):
            body = body[params["offset"]:params["offset"] + params["limit"]]
        return SimpleNamespace(status_code=self.status if keyed else 200, headers=self.headers if keyed else {},
                               json=lambda: body)

    def took(self):
        """The addresses asked since the last call, shortened - and the stocks a request named."""
        asked, self.asked = [a.params.get("tickers") or (a.url.split("/")[3] if "adanos" in a.url else "apewisdom")
                             for a in self.asked], []
        return asked


@pytest.fixture(autouse=True)
def _no_lists_kept():
    with session_scope() as s:
        s.execute(delete(SocialLog))


def feed(web, now, key=KEY, **cfg):
    """A feed whose clock, key and stocks to ask about the test sets."""
    book = SignalBook()
    f = SocialFeed(SignalsCfg(**cfg), SignalStore(), book, plays=lambda: f.plays, key=lambda: f.key, http=web, now=lambda: f.at)
    f.key, f.at, f.plays = key, now, ((), ())
    return f


def kept(source="x"):
    """What the database has of a source: part of the day, stock and mentions."""
    with session_scope() as s:
        return {(r.part, r.symbol, r.mentions) for r in s.scalars(select(SocialLog).where(SocialLog.source == source))}


def run(f, now):
    """What the signals' loop does on a pass at ``now``: what it asked."""
    f.at = now
    f.read(f.due())
    f.ask()
    return f._http.took()


# ---- the answers --------------------------------------------------------------------- #
def test_the_answers_become_rows_and_what_isnt_a_us_stock_is_left_out():
    [a, b] = parse_adanos([buzz("SOCA", 120, 62, 8, 71.0, 35.0), buzz("SOC.B", score=None),
                           buzz("7203"), buzz("SOCX.DE"), {**buzz("SOCE"), "mentions": "many"}, buzz("SOCF", 0), "junk", None])
    assert a == SocialRow("SOCA", 120, spread=119, tone=0.2, bull=62, bear=8, attention=71.0, usual=35.0)
    assert (b.symbol, b.attention, b.usual) == ("SOC B", None, None)       # no score today: nothing to compare it to
    [odd] = parse_adanos([buzz("SOCA", bull=250, bear=True, trend_history="none", sentiment_score=float("nan"),
                               unique_authors=None)])
    assert odd == SocialRow("SOCA", 50, attention=40.0)
    # over two days, today and yesterday both leave what is usual out
    [two] = parse_adanos([buzz("SOCA", trend_history=[10, 20, 30, 40, 50, 90, 90])], days=2)
    assert two.usual == 30.0
    # Reddit counts threads where X counts people
    row = {k: v for k, v in buzz("SOCA").items() if k != "unique_authors"}
    assert parse_adanos([{**row, "unique_posts": 9}])[0].spread == 9

    # without a count for the day before it wasn't named then, unless it had a rank: then nobody says how often
    assert parse_apewisdom({"results": [named("SOCA", 41, 6), named("SOCB", 5, None, rank=None), named("SOCC", 5, None),
                                        named("", 7)]}) == [
        SocialRow("SOCA", 41, usual=6.0), SocialRow("SOCB", 5, usual=0.0), SocialRow("SOCC", 5)]
    for junk in (None, [], {}, {"results": None}, "<html>"):
        assert parse_apewisdom(junk) == [] and parse_adanos(junk) == []
    assert [stock_symbol(s) for s in ("brk.b", "BF-B", " SOCA ", "TOOLONG", "", None, "<b>")] == [
        "BRK B", "BF B", "SOCA", "", "", "", ""]


def test_a_tone_is_set_against_the_typical_stock_and_needs_enough_posts():
    rows = [SocialRow("SOCA", 100, bull=70, bear=5), SocialRow("SOCB", 100, bull=50, bear=10),
            SocialRow("SOCC", 100, bull=30, bear=30), SocialRow("SOCD", 9, bull=100, bear=0), SocialRow("SOCE", 100)]
    found = SocialList("x", at(9, 5), tuple(rows))
    assert found.typical == 40.0                                          # of the three with a tone worth the name
    assert [found.reading(r.symbol).get("lean") for r in rows] == [25, 0, -40, None, None]
    assert found.reading("SOCZ") is None
    assert SocialList("apewisdom", at(9, 5), (SocialRow("SOCA", 100, usual=5.0),)).typical is None


def test_talk_is_unusual_against_the_stocks_own_usual_only():
    def note(source, row):
        return unusual_note({source: SocialList(source, at(9, 5), (row, SocialRow("SOCT", 50, bull=40, bear=10))).reading(row.symbol)})

    assert note("x", SocialRow("SOCA", 120, bull=90, bear=0, attention=71.0, usual=35.0)) == (
        "X: attention 71 so far, usually 35 in a whole day, more bullish than most")
    assert note("apewisdom", SocialRow("SOCA", 41, usual=6.0)) == "Reddit mentions: 41 in 24 hours, 6 the day before"

    def loud(usual, attention, mentions=10):
        return bool(note("x", SocialRow("SOCA", mentions, attention=attention, usual=usual)))

    assert loud(35, 55) and not loud(35, 54.9) and not loud(55, 35) and not loud(None, 90)
    assert not loud(0, 71, mentions=9)                                     # too few posts to say anything
    assert loud(82, 88) and not loud(82, 87.9)                             # near the top a third of what is left is as much
    assert not loud(94, 95, mentions=2000)                                 # and what is always loud isn't unusual

    def counted(mentions, before):
        return bool(note("apewisdom", SocialRow("SOCA", mentions, usual=before)))

    assert counted(18, 6) and not counted(17, 6) and counted(10, 0) and not counted(9, 0) and not counted(41, None)
    said = {"mentions": 50, "attention": 71.0, "usual": 35.0, "unusual": True}
    assert [unusual_note({"x": {**said, "lean": lean}}).partition("day")[2] for lean in (15, 14, -14, -15)] == [
        ", more bullish than most", "", "", ", less bullish than most"]


# ---- when they are read ------------------------------------------------------------------ #
def test_x_and_reddit_are_read_at_the_set_times_and_a_restart_doesnt_read_them_again():
    web, times = Web(), ["09:05", "11:00", "15:30"]
    f = feed(web, at(9, 6), social_times=times)
    f.plays = (["SOCP", "SOCQ"], [])
    assert run(f, at(9, 6)) == ["x", "reddit", "apewisdom", "SOCP,SOCQ"]
    assert run(f, at(10, 59)) == ["apewisdom"] and run(f, at(11, 0)) == ["x", "reddit"]
    assert run(f, at(15, 29)) == ["apewisdom"]
    web.lists["/x/"] = [buzz("SOCP", 700), buzz("SOCE", 60)]               # one asked about has made the list, two have left it
    assert run(f, at(15, 31)) == ["x", "reddit"]

    again = feed(web, at(15, 40), social_times=times)                      # the app started anew
    again.restore()
    assert {s: r.mentions for s, r in again.lists["x"].by_symbol.items()} == {"SOCP": 700, "SOCE": 60, "SOCQ": 0}
    for source, found in f.lists.items():
        assert again.lists[source].read_at == found.read_at and set(again.lists[source].rows) == set(found.rows)
    assert again.book.social_for("SOCP", at(15, 40))["x"]["mentions"] == 700
    assert run(again, at(15, 40)) == []
    assert run(again, at(8, day=TUESDAY)) == ["apewisdom"]                 # the next day, before the first time
    assert run(again, at(9, 5, TUESDAY)) == ["x", "reddit", "apewisdom"]
    late = feed(web, at(13, day=TUESDAY), social_times=times)              # started past a time: read then
    late.restore()
    assert run(late, at(13, day=TUESDAY))[:2] == ["x", "reddit"]


def test_a_restart_brings_back_the_lists_of_the_last_four_days():
    web = Web()
    run(feed(web, at(9, 6)), at(9, 6))
    for days, there in ((4, ["apewisdom", "reddit", "x"]), (5, [])):
        again = feed(web, at(8, day=MONDAY + dt.timedelta(days)))
        again.restore()
        assert sorted(again.lists) == there


def test_days_without_trading_leave_the_monthly_requests_alone():
    web, saturday = Web(), MONDAY - dt.timedelta(2)
    f = feed(web, at(12, day=saturday), key="")
    assert run(f, at(12, day=saturday)) == ["apewisdom"]
    assert run(f, at(15, 59, saturday)) == [] and run(f, at(16, day=saturday)) == ["apewisdom"]   # every four hours
    f.key = KEY                                                            # a key just added is tried at once, any day
    assert run(f, at(16, 1, saturday)) == ["x", "reddit"]
    assert run(f, at(19, day=saturday)) == [] and run(f, at(10, day=saturday + dt.timedelta(1))) == ["apewisdom"]


def test_check_now_repeats_what_failed_and_spends_no_more_of_the_months_requests():
    web = Web()
    f = feed(web, at(9, 6))
    run(f, at(9, 6))
    f.at = at(14)
    assert f.due(asked=True) == ["apewisdom"]                              # X and Reddit were read at their time
    f.plays, web.status = (["SOCP"], []), 503
    assert run(f, at(14)) == ["apewisdom", "SOCP"] and run(f, at(14, 1)) == []
    assert f.due(asked=True) == ["apewisdom"] and f.ask()                  # the request that failed goes out again at once
    for web.status in (503, 401):
        f = feed(web, at(9, 6, TUESDAY))
        run(f, at(9, 6, TUESDAY))
        f.at = at(9, 7, TUESDAY)
        assert f.due() == [] and f.due(asked=True) == ["x", "reddit", "apewisdom"]
    f.key = ""
    assert f.due(asked=True) == ["apewisdom"] and f.state([])["key"] is False


def test_a_list_is_asked_for_page_by_page_and_the_key_travels_in_a_header_only():
    web = Web()
    web.lists["/x/"] = [buzz(f"S{chr(65 + i // 26)}{chr(65 + i % 26)}") for i in range(150)]
    f = feed(web, at(9, 6))
    f.read(f.due())
    assert len(f.lists["x"].rows) == 150
    asked = [a for a in web.asked if "adanos" in a.url]
    assert [(a.url, a.params["offset"]) for a in asked] == [
        ("https://api.adanos.com/x/stocks/v1/trending", 0), ("https://api.adanos.com/x/stocks/v1/trending", 100),
        ("https://api.adanos.com/reddit/stocks/v1/trending", 0)]
    for a in web.asked:
        assert set(a.params) <= {"type", "from", "to", "limit", "offset"} and KEY not in f"{a.url}{a.params}"
        assert a.headers == ({"X-API-Key": KEY} if a in asked else {})     # nobody else gets it, nor a redirect
        assert a.allow_redirects is False and a.url.startswith("https://") and a.timeout
    assert asked[0].params["from"] == asked[0].params["to"] == "2026-09-14"
    web.asked.clear()
    f.at = at(21)                                                          # 1 AM in UTC: its new day has said little yet
    f.read(["x"])
    assert (web.asked[0].params["from"], web.asked[0].params["to"]) == ("2026-09-14", "2026-09-15")


# ---- the stocks the app plays -------------------------------------------------------------- #
def test_x_is_asked_about_the_apps_own_stocks_that_its_list_leaves_out():
    web = Web()
    web.said = {"SOCP": buzz("SOCP", 25, 60, 4, 30.0, 5.0), "SOC.B": buzz("SOC.B", 12)}
    f = feed(web, at(9, 6))
    f.plays = ([], ["SOCM"])
    assert run(f, at(9, 6)) == ["x", "reddit", "apewisdom"]                # only the board: nothing calls for a request
    f.plays = (["SOCA", "7203", "SOCP", "SOC B", "SOCP"], ["SOCM", "SOCA", *(f"SM{chr(65 + i)}" for i in range(12))])
    assert run(f, at(9, 50)) == ["apewisdom", "SOCP,SOC.B,SOCM,SMA,SMB,SMC,SMD,SME,SMF,SMG"]      # ten at a time, the first first
    x = f.lists["x"]
    assert x.reading("SOCP") == {"mentions": 25, "spread": 24, "tone": 0.2, "bull": 60, "bear": 4, "attention": 30.0, "usual": 5.0,
                                 "lean": 9, "unusual": True, "asked": True, "read_at": at(9, 50).isoformat()}
    assert x.reading("SOC B")["mentions"] == 12 and x.reading("SOCM") == {"mentions": 0, "asked": True, "read_at": at(9, 50).isoformat()}
    assert "asked" not in x.reading("SOCA") and x.reading("SOCA")["read_at"] == at(9, 6).isoformat()
    assert f.book.social_for("SOCP", at(9, 51))["x"]["mentions"] == 25      # and the next look at a play finds it
    f.plays = (["SOCA", "SOCP", "SOCM"], ["SMZ"])                          # known for the day, the quiet one too
    assert run(f, at(10, 10)) == []


def test_a_stock_the_service_doesnt_know_isnt_one_nobody_talks_about():
    web = Web()
    web.said["SOCU"] = buzz("SOCU", 0, company_name=None, **QUIET)
    f = feed(web, at(9, 6))
    f.plays = (["SOCU", "SOCQ"], [])
    run(f, at(9, 6))
    x = f.lists["x"]
    assert x.reading("SOCU") is None and x.reading("SOCQ")["mentions"] == 0
    assert "SOCU" not in {r["symbol"] for r in f.state([])["rows"]} and f.book.social_for("SOCU", at(9, 7)) == {}
    assert {("own", "SOCU", None), ("own", "SOCQ", 0)} <= kept()
    again = feed(web, at(9, 30))                                           # asked about once a day, after a restart too
    again.restore()
    again.plays = f.plays
    assert run(again, at(9, 30)) == []


def test_requests_about_the_apps_stocks_are_spaced_out_and_counted_by_the_day():
    web = Web()
    names = [f"S{chr(65 + i)}{chr(65 + j)}" for i in range(20) for j in range(10)]
    f = feed(web, at(9, 6), social_requests=3)
    asked = []
    for minute in range(0, 420):                                           # every minute from 9:06 to 16:05, a new play each
        f.plays = ([names[minute % len(names)]], [])
        asked += [(minute, a) for a in run(f, at(9, 6) + dt.timedelta(minutes=minute)) if a.startswith("S")]
    assert asked == [(0, "SAA"), (15, "SBF"), (30, "SDA")]
    again = feed(web, at(15), social_requests=3)                           # a restart forgets neither the stocks nor the count
    again.restore()
    assert sorted(again.lists["x"].ask_times) == [at(9, 6), at(9, 21), at(9, 36)] and again.lists["x"].read_at == at(9, 6)
    again.plays = (["SNEW"], [])
    assert run(again, at(15)) == []
    again.cfg.social_requests = 4                                          # the next day waits for its own list
    assert run(again, at(9, 4, TUESDAY)) == ["apewisdom"]
    assert run(again, at(9, 5, TUESDAY)) == ["x", "reddit", "SNEW"] and again.lists["x"].ask_times == {at(9, 5, TUESDAY)}


HALF_DAY = dt.date(2026, 11, 27)


@pytest.mark.parametrize("when, cfg, asks", [
    (at(12, day=MONDAY - dt.timedelta(1)), {}, False), (at(15, 59), {}, True), (at(16), {}, False),
    (at(12, 59, HALF_DAY), {}, True), (at(13, day=HALF_DAY), {}, False), (at(12), {"social_requests": 0}, False)])
def test_stocks_are_asked_about_on_a_trading_day_until_its_close(when, cfg, asks):
    f = feed(Web(), when, **cfg)
    f.plays = (["SOCP"], [])
    assert run(f, when) == ["x", "reddit", "apewisdom"] + ["SOCP"] * asks


def test_a_request_that_fails_is_told_and_waits_and_the_list_stays():
    web = Web()
    f = feed(web, at(9, 6))
    run(f, at(9, 6))
    f.plays, web.status = (["SOCP"], []), 503
    assert [m for m in range(60) if "SOCP" in run(f, at(9, 40) + dt.timedelta(minutes=m))] == [0, 10, 30]
    page = f.state([])                                                     # it is no word against the list, read as it should be
    assert page["own_error"] == "it answered 503" and page["sources"][0]["error"] == "" and page["sources"][0]["stocks"] == 2
    assert f.lists["x"].reading("SOCP") is None
    web.status = 200
    web.get, get = lambda url, **kw: SimpleNamespace(status_code=200, headers={}, json=lambda: {"stocks": []}), web.get
    f.at = at(11, 30)
    assert f.ask() and f.errors == {"own": "no stocks in the answer"}       # not ten stocks nobody talks about
    web.get = get
    assert run(f, at(15)) == ["apewisdom", "SOCP"] and f.errors == {} and f.state([])["own_error"] == ""
    f.plays, web.status = (["SOCQ"], []), 503
    assert run(f, at(15, 50)) == ["apewisdom", "SOCQ"] and f.errors
    web.status = 200                                                       # the next day starts afresh
    assert run(f, at(9, 5, TUESDAY)) == ["x", "reddit", "apewisdom", "SOCQ"] and f.errors == {}


@pytest.mark.parametrize("said, status, minutes", [
    (None, 503, [0, 10, 30, 70, 150, 310]), ({"ticker": "?"}, 200, [0, 10, 30, 70, 150])])
def test_asking_by_name_waits_like_a_list_and_longer_after_answers_nobody_can_use(said, status, minutes):
    web = Web()
    f = feed(web, at(9, 6))
    run(f, at(9, 6))
    f.plays, web.said["SOCP"], web.status = (["SOCP"], []), said, status
    assert [m for m in range(0, 360, 5) if "SOCP" in run(f, at(10) + dt.timedelta(minutes=m))] == minutes
    web.said, web.status = {}, 200
    assert "SOCP" in run(f, at(9, 5, TUESDAY))


def test_an_answer_about_the_apps_own_stocks_doesnt_end_the_wait_for_the_list():
    web = Web()
    f = feed(web, at(9, 6), social_times=["09:05", "11:00"])
    run(f, at(9, 6))
    f.plays, web.lists["/x/"] = (["SOCP"], []), []
    assert run(f, at(11)) == ["x", "reddit", "apewisdom", "SOCP"] and f.errors == {"x": "no stocks in the answer"}
    assert run(f, at(11, 9)) == [] and run(f, at(11, 10)) == ["x"]


def test_the_list_ends_the_wait_for_asking_by_name():
    web = Web()
    f = feed(web, at(9, 6), social_times=["09:05", "14:00"])
    run(f, at(9, 6))
    f.plays, web.status = (["SOCP"], []), 503
    assert [m for m in range(0, 230) if "SOCP" in run(f, at(10) + dt.timedelta(minutes=m))] == [0, 10, 30, 70, 150]
    web.status = 200                                                       # the next try would be at 15:10
    assert run(f, at(14)) == ["x", "reddit", "apewisdom", "SOCP"]


def test_the_apps_own_stocks_dont_move_what_is_typical_and_outlast_a_later_list():
    web = Web()
    web.lists["/x/"] = [buzz("SOCA", bull=50, bear=10), buzz("SOCB", bull=50, bear=10)]
    web.said = {s: buzz(s, 80, bull=0, bear=90) for s in ("SOCP", "SOCQ", "SOCR")}
    f = feed(web, at(9, 6), social_times=["09:05", "11:00"])
    f.plays = (["SOCP", "SOCQ", "SOCR"], [])
    run(f, at(9, 6))
    x = f.lists["x"]
    assert x.typical == 40.0 and x.reading("SOCP")["lean"] == -130
    source = f.state([])["sources"][0]
    assert (source["stocks"], source["asked"], source["typical"]) == (2, 3, 40.0)
    assert {r["symbol"] for r in f.state([])["rows"] if r["followed"]} == {"SOCP", "SOCQ", "SOCR"}
    web.lists["/x/"] = [buzz(s, 300) for s in ("SOCA", "SOCP", "SOCQ")]    # two of them have made the list by eleven
    assert run(f, at(11)) == ["x", "reddit", "apewisdom"]                  # and none is asked about again
    x = f.lists["x"]
    assert {s: r.mentions for s, r in x.by_symbol.items()} == {"SOCA": 300, "SOCP": 300, "SOCQ": 300, "SOCR": 80}
    assert "asked" not in x.reading("SOCP") and f.state([])["sources"][0]["asked"] == 1
    assert kept() == {("pre", "SOCA", 50), ("pre", "SOCB", 50), ("own", "SOCP", 80), ("own", "SOCQ", 80), ("own", "SOCR", 80),
                      ("day", "SOCA", 300), ("day", "SOCP", 300), ("day", "SOCQ", 300)}


def test_a_request_counts_for_the_day_when_its_stocks_have_made_the_list_since():
    web = Web()
    f = feed(web, at(9, 6), social_times=["09:05", "11:00"], social_requests=2)
    for minute, symbol in ((6, "SOCP"), (21, "SOCQ")):
        f.plays = ([symbol], [])
        assert symbol in run(f, at(9, minute))
    web.lists["/x/"] = [buzz("SOCP"), buzz("SOCQ")]
    f.plays = (["SOCR"], [])
    assert run(f, at(11)) == ["x", "reddit", "apewisdom"] and f.lists["x"].ask_times == {at(9, 6), at(9, 21)}


def test_a_list_without_a_tone_leaves_a_stock_asked_about_without_a_comparison():
    found = SocialList("x", at(9, 5), (SocialRow("SOCA", 100), SocialRow("SOCP", 100, bull=50, bear=10, asked_at=at(10))))
    assert found.typical is None and "lean" not in found.reading("SOCP")


# ---- when they can't be ------------------------------------------------------------------ #
def test_a_refused_key_waits_for_another_and_the_list_without_a_key_goes_on():
    web = Web()
    web.status = 401
    f = feed(web, at(9, 6))
    assert run(f, at(9, 6)) == ["x", "reddit", "apewisdom"]
    assert f.errors == {s: "the key wasn't accepted - check it in Connections" for s in ("x", "reddit")}
    f.plays = (["SOCP"], [])
    assert run(f, at(11, 5)) == ["apewisdom"] and "apewisdom" in f.lists and not f.state([])["sources"][0]["read_at"]
    f.key = "sk_live_another"                                              # refused as well: the next one is tried at once
    assert run(f, at(11, 6)) == ["x", "reddit"]
    web.status, f.key = 200, "sk_live_a_third"
    assert run(f, at(11, 7)) == ["x", "reddit", "SOCP"] and f.errors == {}
    f.plays, web.status = (["SOCQ"], []), 401                              # and one refused later on, with its lists read
    assert run(f, at(11, 40)) == ["apewisdom", "SOCQ"] and run(f, at(12)) == []
    page = f.state([])                                                     # it is said of both lists: neither will be read again
    assert [bool(s["error"]) for s in page["sources"]] == [True, True, False] and page["own_error"] == ""
    f.key = ""
    assert run(f, at(12, 1)) == []
    f.key, web.status = "sk_live_a_fourth", requests.ConnectionError("down")       # not taken for refused when it isn't heard
    assert run(f, at(12, 2)) == ["x", "reddit", "SOCQ"]
    web.status = 200
    assert run(f, at(12, 13)) == ["x", "reddit", "apewisdom", "SOCQ"] and f.errors == {}


def test_a_month_without_requests_left_waits_for_the_next():
    """As Adanos' specification has it: the headers with the count come with an answer, a refusal says it in its text."""
    web, first = Web(), dt.date(2026, 10, 1)
    f = feed(web, at(9, 6))
    web.status, web.headers = 429, {}
    web.detail = {"error": "Monthly API limit exceeded", "limit": 250, "remaining": 0, "reset_at": "2026-10-01T14:03:00Z"}
    run(f, at(9, 6))
    assert f.errors["x"] == "this month's requests are used up until October 1" and f.state([])["requests_left"] == 0
    assert "x" not in run(f, at(11, 5)) and "x" not in run(f, at(15, 31, dt.date(2026, 9, 30))) + run(f, at(9, 6, first))
    f.at = at(10, 4, first)
    assert f.state([])["requests_left"] is None                            # the new month's count isn't known yet
    web.status, web.headers = 200, {"X-RateLimit-Remaining-Monthly": "249"}
    assert run(f, at(10, 4, first))[:2] == ["x", "reddit"] and f.state([])["requests_left"] is None
    web.headers["X-RateLimit-Reset-Monthly"] = "2026-11-01T14:03:00Z"
    f.read(["x"])
    assert f.state([])["requests_left"] == 249

    web.status, web.headers = 429, {}
    web.detail = {"error": "Burst rate limit exceeded", "limit": 100, "remaining": 0}      # too many in a minute: not the month
    f.read(["x"])
    assert f.errors["x"] == "it answered 429" and f.requests_left == 249


def test_the_list_without_a_key_is_tried_again_whatever_the_month_has_left():
    web = Web()
    web.status, web.headers["X-RateLimit-Remaining-Monthly"], web.lists["apewisdom"] = 429, "0", "<html>"
    f = feed(web, at(9, 6))
    assert [m for m in range(360) if "apewisdom" in run(f, at(9, 6) + dt.timedelta(minutes=m))] == [0, 10, 30, 70, 150, 310]


def test_another_key_has_a_month_of_its_own():
    web = Web()
    f = feed(web, at(9, 6))
    web.status, web.headers["X-RateLimit-Remaining-Monthly"] = 429, "0"
    run(f, at(9, 6))
    assert f.errors["x"] == "this month's requests are used up until September 30"          # midnight in UTC
    f.key, web.status, web.headers = "sk_live_another", 503, {}
    run(f, at(9, 10))
    assert f.errors["x"] == "it answered 503" and f.state([])["requests_left"] is None
    assert "x" in run(f, at(9, 30))                                        # some minutes later, not next month


def tries(f, since, hours, every=5):
    """When each list was asked for, in passes ``every`` five minutes."""
    out = {"x": [], "reddit": []}
    for minute in range(0, hours * 60, every):
        now = since + dt.timedelta(minutes=minute)
        for source in set(run(f, now)) & set(out):
            out[source].append(f"{now:%a %H:%M}")
    return out


def test_answers_nobody_can_use_get_one_try_a_day_after_the_fifth():
    web, friday = Web(), MONDAY - dt.timedelta(3)
    web.lists["/reddit/"] = []                                             # an answer without stocks uses a request too
    f = feed(web, at(9, 5, friday), social_poll_minutes=600)
    asked = tries(f, at(9, 5, friday), 5 * 24)
    assert asked["reddit"] == ["Fri 09:05", "Fri 09:15", "Fri 09:35", "Fri 10:15", "Fri 11:35", "Mon 09:05", "Tue 09:05"]
    assert asked["x"] == ["Fri 09:05", "Mon 09:05", "Tue 09:05"]
    f.read(f.due(asked=True))                                              # someone asks: one more, not five
    assert web.took() == ["reddit", "apewisdom"] and "reddit" not in run(f, at(15, day=TUESDAY))
    web.lists["/reddit/"] = [buzz("SOCA")]
    assert "reddit" in run(f, at(9, 5, dt.date(2026, 9, 16))) and f.errors == {}
    web.lists["/reddit/"] = []                                             # it answered since: five more
    assert len(tries(f, at(9, 5, dt.date(2026, 9, 17)), 14)["reddit"]) == 5
    f = feed(web, at(9, 5), social_times=["09:05", "15:30"])               # with two times a day, one try at each
    assert tries(f, at(9, 5), 34)["reddit"][4:] == ["Mon 11:35", "Mon 15:30", "Tue 09:05", "Tue 15:30"]


def test_a_page_that_fails_after_the_first_came_costs_requests_as_well():
    web = Web()
    web.lists["/x/"] = [buzz(f"S{chr(65 + i // 26)}{chr(65 + i % 26)}") for i in range(150)]
    get = web.get

    def second_page_down(url, params=None, **kw):
        answer = get(url, params=params, **kw)
        return SimpleNamespace(status_code=503, headers={}, json=dict) if (params or {}).get("offset") else answer
    web.get = second_page_down
    f = feed(web, at(9, 5))
    assert len(tries(f, at(9, 5), 14)["x"]) == 5


def test_an_outage_is_waited_out_the_same_day_and_costs_nothing_the_next():
    web, sunday = Web(), MONDAY - dt.timedelta(1)
    web.status = 503
    f = feed(web, at(19, 30, sunday))                                      # a key added in the evening, the service down till six
    assert tries(f, at(19, 30, sunday), 11)["x"] == [
        "Sun 19:30", "Sun 19:40", "Sun 20:00", "Sun 20:40", "Sun 22:00", "Mon 00:40", "Mon 00:50", "Mon 01:10", "Mon 01:50",
        "Mon 03:10", "Mon 05:50"]
    web.status = 200
    assert "x" in tries(f, at(6, 30), 4) and _day(f.lists["x"].read_at) == MONDAY
    web.status = 503                                                       # down all Tuesday morning: three hours apart at most
    assert tries(f, at(9, 5, TUESDAY), 10)["reddit"] == [
        "Tue 09:05", "Tue 09:15", "Tue 09:35", "Tue 10:15", "Tue 11:35", "Tue 14:15", "Tue 17:15"]
    web.status, wednesday = 503, dt.date(2026, 9, 16)                      # and the next day a bad minute is only that
    run(f, at(9, 5, wednesday))
    web.status = 200
    assert tries(f, at(9, 6, wednesday), 1, every=1) == {"x": ["Wed 09:15"], "reddit": ["Wed 09:15"]}


def test_clicking_check_now_through_an_outage_loses_nothing():
    web = Web()
    web.status = 503
    f = feed(web, at(9, 5))
    run(f, at(9, 5))
    for minute in range(6, 13):
        f.at = at(9, minute)
        f.read(f.due(asked=True))
        assert web.took() == ["x", "reddit", "apewisdom"]
    web.status = 200
    assert run(f, at(9, 21)) == [] and run(f, at(9, 22)) == ["x", "reddit"] and f.errors == {}      # ten minutes after the last


def test_a_list_that_couldnt_be_read_is_tried_again_that_day_or_when_someone_asks():
    web, friday = Web(), MONDAY - dt.timedelta(3)
    f = feed(web, at(9, 5, friday))
    run(f, at(9, 5, friday))
    f.key, web.lists["/reddit/"] = "sk_live_another", {}                   # both lists were read that day, now with another key
    assert run(f, at(14, day=friday)) == ["x", "reddit", "apewisdom"] and set(f.errors) == {"reddit"}
    web.lists["/reddit/"] = [buzz("SOCA")]
    assert run(f, at(14, 9, friday)) == [] and run(f, at(14, 10, friday)) == ["reddit"] and f.errors == {}

    web.status, f.key = 503, "sk_live_a_third"
    assert tries(f, at(15, day=friday), 24)["x"] == ["Fri 15:00", "Fri 15:10", "Fri 15:30", "Fri 16:10", "Fri 17:30", "Fri 20:10",
                                                    "Fri 23:10"]
    web.status, f.at = 200, at(15, day=MONDAY - dt.timedelta(2))           # on Saturday only for whoever asks
    assert f.due() == [] and f.due(asked=True) == ["x", "reddit", "apewisdom"]
    f.read(f.due(asked=True))
    assert f.errors == {} and f.due(asked=True) == ["apewisdom"]
    f.key = ""
    f.errors["x"] = "made up"
    assert f.due(asked=True) == ["apewisdom"]                              # without a key nobody is asked


def test_a_list_the_database_didnt_take_is_stored_on_the_next_pass():
    web = Web()
    f = feed(web, at(9, 6))
    save, f.store.save_social = f.store.save_social, lambda found: 1 / 0
    with pytest.raises(ZeroDivisionError):
        f.read(f.due())
    assert web.took() == ["x", "reddit", "apewisdom"] == list(f.lists)     # shown all the same
    f.store.save_social = save
    assert run(f, at(9, 7)) == [] and all(kept(source) for source in f.lists)               # and none is asked for again


def test_failures_are_spaced_out_and_leave_the_list_read_before(caplog):
    web = Web()
    f = feed(web, at(9, 6), social_times=["09:05", "11:00", "15:00"])
    run(f, at(9, 6))
    web.status = requests.ConnectionError("https://api.adanos.com refused")
    with caplog.at_level("WARNING"):
        assert [m for m in range(0, 180) if "x" in run(f, at(11) + dt.timedelta(minutes=m))] == [0, 10, 30, 70, 150]
    assert f.errors["x"] == "it couldn't be reached" and f.lists["x"].read_at == at(9, 6)
    assert len([r for r in caplog.records if "X (adanos.com)" in r.getMessage()]) == 1       # said once
    source = f.state([])["sources"][0]
    assert source["error"] and source["read_at"] and source["stocks"] == 2
    web.status = 200
    f.read(["x"])
    assert "x" not in f.errors and f.lists["x"].read_at > at(11)
    web.status = 503                                                       # it answered since: the waits start from the first
    assert [m for m in range(30) if "x" in run(f, at(15) + dt.timedelta(minutes=m))] == [0, 10]


@pytest.mark.parametrize("failure, says", [
    (requests.ReadTimeout("late"), "no answer in time"), (503, "it answered 503"), (302, "it answered 302"),
    (requests.exceptions.InvalidHeader(f"bad header value: {KEY}"), "an answer that can't be read (InvalidHeader)")])
def test_a_failure_is_told_without_the_key(failure, says, caplog):
    web = Web()
    web.status = failure
    f = feed(web, at(9, 6))
    f.read(["x"])
    assert f.errors["x"] == says and KEY not in caplog.text


def test_an_answer_without_stocks_is_a_failure_not_silence():
    web = Web()
    web.lists.update({"/x/": [], "/reddit/": {"detail": "changed"}, "apewisdom": "<html>"})
    f = feed(web, at(9, 6))
    f.read(f.due())
    assert set(f.errors.values()) == {"no stocks in the answer"} and f.lists == {}
    assert f.state([])["rows"] == []


def test_the_reddit_list_ends_at_the_stocks_named_only_once():
    web = Web()
    pages = {1: [named(f"A{chr(65 + i // 26)}{chr(65 + i % 26)}", 9) for i in range(100)], 2: [named("SOCB", 2), named("SOCC", 1)],
             3: [named("SOCD", 1)]}
    web.get = lambda url, **kw: (web.asked.append(SimpleNamespace(url=url)), SimpleNamespace(
        status_code=200, headers={}, json=lambda: {"pages": 3, "results": pages[int(url.rsplit("/", 1)[1])]}))[1]
    f = feed(web, at(9, 6), key="")
    f.read(f.due())
    assert len(web.asked) == 2 and len(f.lists["apewisdom"].rows) == 101 and "SOCC" not in f.lists["apewisdom"].by_symbol


# ---- what becomes of them ---------------------------------------------------------------- #
def _play(symbol):
    return SimpleNamespace(symbol=symbol, side=Side.LONG, score=0.5, evidence={})


def test_a_play_keeps_what_was_said_and_its_score_stays():
    now = dt.datetime.now(UTC)
    book = SignalBook()
    book.set_social({"x": SocialList("x", now, (SocialRow("SOCA", 120, bull=90, bear=0, attention=71.0, usual=35.0),
                                                SocialRow("SOCB", 50, attention=40.0, usual=40.0))),
                     "apewisdom": SocialList("apewisdom", now - dt.timedelta(hours=13), (SocialRow("SOCA", 41, usual=6.0),))})
    loud, usual, unknown = _play("SOCA"), _play("SOCB"), _play("SOCC")
    for p in (loud, usual, unknown):
        book.apply(p)
        assert p.score == 0.5 and "signal_nudge" not in p.evidence
    assert set(loud.evidence["social"]) == {"x"}                           # the other list is from too long ago
    assert loud.evidence["social"]["x"] == {"mentions": 120, "bull": 90, "bear": 0, "attention": 71.0, "usual": 35.0,
                                            "lean": 0, "unusual": True, "read_at": now.isoformat()}
    assert loud.evidence["social_note"].startswith("X: attention 71 so far, usually 35")
    assert set(usual.evidence) == {"social"} and unknown.evidence == {}


def test_each_list_is_kept_as_last_read_before_the_open_and_as_last_read_that_day():
    store = SignalStore()
    for when, mentions in ((at(8), 10), (at(9, 5), 20), (at(11), 30), (at(15, 30), 40), (at(9, 5, TUESDAY), 50)):
        store.save_social(SocialList("x", when, (SocialRow("SOCA", mentions, 7, 0.1, 60, 10, 44.0, 41.5),)))
    store.save_social(SocialList("reddit", at(9, 5), (SocialRow("SOCB", 5),)))
    with session_scope() as s:
        stored = [(r.day, r.part, r.source, r.symbol, r.mentions) for r in s.scalars(select(SocialLog).order_by(
            SocialLog.day, SocialLog.source, SocialLog.read_at))]
    assert stored == [(MONDAY, "pre", "reddit", "SOCB", 5), (MONDAY, "pre", "x", "SOCA", 20), (MONDAY, "day", "x", "SOCA", 40),
                      (TUESDAY, "pre", "x", "SOCA", 50)]
    last = {found.source: found for found in store.last_social(at(0))}
    assert last["x"] == SocialList("x", at(9, 5, TUESDAY).astimezone(UTC), (SocialRow("SOCA", 50, 7, 0.1, 60, 10, 44.0, 41.5),))
    assert last["reddit"].rows == (SocialRow("SOCB", 5),)
    assert [found.source for found in store.last_social(at(9, 5, TUESDAY))] == ["x"]


# ---- the signals' own loop ---------------------------------------------------------------- #
def serve(f, tmp_path, told=None, **cfg):
    """The signals' service around the feed, its other checks left out."""
    told = [] if told is None else told
    service = SignalService(SignalsCfg(**cfg), SignalStore(), f.book, tmp_path / "signals.json", watched=lambda: ["SOCH"],
                            news_source=lambda: None, con_ids=lambda s: {}, finnhub_key=lambda: "", social=f,
                            bus=SimpleNamespace(publish=lambda topic, **kw: told.append((topic, kw["report"]))))
    service.poll_insiders = service.poll_news = service.poll_calendar = lambda: None
    return service


def one_pass():
    """Stops the loop after its first pass."""
    left = [False]
    return SimpleNamespace(wait=lambda seconds: None, is_set=lambda: not left or left.pop())


def click(service):
    assert service.check_now()["ok"]
    for thread in [t for t in threading.enumerate() if t.name == "signals-check"]:
        thread.join(10)


def test_the_loop_reads_the_lists_and_asks_and_a_restart_reads_nothing_again(tmp_path):
    web = Web()
    f = feed(web, at(9, 6))
    f.plays = (["SOCP"], [])
    serve(f, tmp_path).run(one_pass())
    assert web.took() == ["x", "reddit", "apewisdom", "SOCP"]
    again = feed(web, at(9, 7))
    again.plays = f.plays
    serve(again, tmp_path).run(one_pass())
    assert web.took() == [] and again.lists["x"].reading("SOCP")


def test_check_now_reads_social_media_too_and_switched_off_nobody_is_asked(tmp_path):
    web = Web()
    f = feed(web, at(9, 6))
    click(serve(f, tmp_path))
    assert web.took() == ["x", "reddit", "apewisdom"]
    f.at = at(9, 10)
    click(serve(f, tmp_path))
    assert web.took() == ["apewisdom"]
    f = feed(web, at(9, 6))
    off = serve(f, tmp_path, social=False)
    off.run(one_pass())
    click(off)
    assert web.took() == [] and f.lists == {}
    assert serve(f, tmp_path, enabled=False).state()["social"] is None     # nothing is read: the page doesn't promise it


def test_the_key_typed_into_connections_is_the_one_that_is_sent(monkeypatch):
    [field] = [f for f in secrets_store.SIGNAL_FIELDS if "adanos" in f.help]
    monkeypatch.setenv(field.key, f" {KEY} ")
    web = Web()
    SocialFeed(SignalsCfg(), SignalStore(), SignalBook(), http=web, now=lambda: at(9, 6)).read(["x"])
    assert web.asked[0].headers == {"X-API-Key": KEY}


def test_the_signals_page_lists_the_unusual_first_then_the_followed(tmp_path):
    web, told = Web(), []
    web.lists["/x/"] = [buzz("SOCQ", 900, 40, 10, 94.0, 93.0), buzz("SOCA", 1204, 62, 8, 71.0, 35.0), buzz("SOCH", score=20.0, usual=20.0)]
    f = feed(web, at(9, 6))
    service = serve(f, tmp_path, told)
    service.poll_social()
    assert told == [("signals.updated", {"social": ["x", "reddit", "apewisdom"]})]
    service.poll_social()                                                  # nothing is due: nothing to tell
    assert len(told) == 1

    page = service.state()["social"]
    assert [r["symbol"] for r in page["rows"]] == ["SOCA", "SOCH", "SOCQ", "SOCC"] and page["stocks"] == 4
    assert page["rows"][0]["note"].startswith("X: attention 71") and page["rows"][1]["followed"]
    assert page["key"] and page["requests_left"] == 240
    x = page["sources"][0]
    assert (x["key"], x["stocks"], x["asked"], x["asked_at"], x["typical"], x["error"]) == ("x", 3, 0, None, 40.0, "")
    f.plays, f.at = (["SOCP"], []), at(9, 40)
    service.poll_social()
    f.plays, f.at = (["SOCS"], []), at(9, 55)
    service.poll_social()
    x = service.state()["social"]["sources"][0]                            # its list's own time stays
    assert (x["stocks"], x["read_at"], x["asked"], x["asked_at"]) == (3, at(9, 6).isoformat(), 2, at(9, 55).isoformat())
    assert service.symbol_state("SOCA")["social"]["reddit"]["mentions"] == 14
    assert KEY not in str(service.state())

    service.cfg.social = False
    assert service.state()["social"] is None and service.symbol_state("SOCA")["social"] == {}


def test_the_times_are_checked_when_the_settings_load():
    assert SignalsCfg(social_times=["15:30", " 09:05"]).social_times == ["09:05", "15:30"]
    assert SignalsCfg(social_times=[]).social_times == []
    with pytest.raises(ValueError, match="social_times"):
        SignalsCfg(social_times=["half past nine"])
