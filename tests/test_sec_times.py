"""When SEC accepted a filing: the time in a company's submissions file, which can be hours off, against the
filing's own page (made-up companies and filings; a fake EDGAR)."""

from __future__ import annotations

import datetime as dt
import json
import logging
from types import SimpleNamespace

from autotradebot.config import SignalsCfg
from autotradebot.signals import accepted
from autotradebot.signals.accepted import (AcceptanceTimes, header_url, index_url, marked_new_york, only_new_yorks,
                                           page_time, twins, under_the_utc_mark)
from autotradebot.signals.book import SignalBook
from autotradebot.signals.earnings import EarningsCalendar, earnings_times, merged
from autotradebot.signals.edgar import SUBMISSIONS_URL, TICKERS_URL
from autotradebot.signals.news import NewsItem, eight_k_news
from autotradebot.signals.service import SignalService
from autotradebot.signals.store import SignalStore
from autotradebot.util import clock

UTC = dt.timezone.utc
CIK = 4040
#: a Wednesday in summer time, 5 PM in New York
NOW = dt.datetime(2026, 9, 16, 21, 0, tzinfo=UTC)
#: a Wednesday in winter time, 4 PM in New York
WINTER_NOW = dt.datetime(2027, 2, 10, 21, 0, tzinfo=UTC)
LOG = "autotradebot.signals.accepted"


def _at(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text).replace(tzinfo=UTC)


def _file(*filings, cik=CIK):
    """A submissions file of (accession, form, filed, stamp, items) rows, newest first as SEC lists them."""
    return {"cik": str(cik), "filings": {"recent": {
        "accessionNumber": [f[0] for f in filings], "form": [f[1] for f in filings],
        "filingDate": [f[2] for f in filings], "acceptanceDateTime": [f[3] + ".000Z" for f in filings],
        "items": [f[4] for f in filings], "primaryDocument": ["doc.htm" for _ in filings]}}}


def _header(accession: str, wall: str) -> str:
    """A filing's SGML header: the acceptance time on New York's clock, as YYYYMMDDHHMMSS."""
    return (f"<SEC-HEADER>{accession}.hdr.sgml : {wall[:8]}\n<ACCEPTANCE-DATETIME>{wall}\n"
            f"<ACCESSION-NUMBER>{accession}\n<TYPE>8-K\n<ITEMS>2.02\n<FILING-DATE>{wall[:8]}\n")


def _index(accession: str, wall: str) -> str:
    return (f"<div id=\"formHeader\">Form 8-K - SEC Accession No. {accession}</div><div class=\"formGrouping\">\n"
            f"  <div class=\"infoHead\">Filing Date</div>\n  <div class=\"info\">{wall[:10]}</div>\n"
            f"  <div class=\"infoHead\">Accepted</div>\n  <div class=\"info\">{wall}</div>\n</div>")


class Edgar:
    """A fake EDGAR: the pages it has, and every page asked for. A missing page fails like a 404."""

    def __init__(self, pages=None):
        self.pages, self.asked = dict(pages or {}), []

    def __call__(self, url: str) -> str:
        self.asked.append(url)
        return self.pages[url]


def _reader(edgar=None, path=None, now=NOW) -> AcceptanceTimes:
    return AcceptanceTimes(path, edgar, now=lambda: now)


def _keep(folder, symbol, stamps, fetched="2026-09-15"):
    """An earnings history file as an earlier day left it."""
    (folder / f"{symbol}.json").write_text(json.dumps({"fetched": fetched, "accepted": stamps}), encoding="utf-8")


# ---------------------------------------------------------------- the file alone: older filings
def test_a_time_sec_takes_no_filing_at_is_new_yorks_in_summer_and_in_winter():
    doc = _file(("0000004040-27-000001", "8-K", "2027-01-28", "2027-01-28T08:40:15", "2.02,9.01"),   # 3:40 AM as marked
                ("0000004040-26-000007", "8-K", "2026-07-30", "2026-07-30T07:20:15", "2.02,9.01"))   # 3:20 AM as marked
    edgar = Edgar()
    got = _reader(edgar, now=WINTER_NOW).readings(doc)
    # 8:40 AM and 7:20 AM in New York, and nothing else they can be
    assert got == {0: (_at("2027-01-28T13:40:15"), True), 1: (_at("2026-07-30T11:20:15"), True)}
    assert edgar.asked == []                                 # older filings are never asked about
    assert earnings_times(doc, _reader(now=WINTER_NOW)) == ["2026-07-30T11:20:15+00:00", "2027-01-28T13:40:15+00:00"]


def test_a_winter_night_time_fits_a_morning_filing_and_an_evening_one_so_it_isnt_settled():
    doc = _file(("0000004040-27-000002", "8-K", "2027-01-28", "2027-01-28T06:30:00", "2.02,9.01"),   # 1:30 AM as marked
                ("0000004040-26-000008", "8-K", "2026-07-30", "2026-07-30T06:00:00", "5.02"),        # 2 AM, in summer
                ("0000004040-26-000006", "8-K", "2026-07-29", "2026-07-29T06:00:01", "5.02"))
    got = _reader(now=WINTER_NOW).readings(doc)
    # 6:30 AM listed five hours early - by far the commoner, and how it is read - or 8:30 PM listed five hours late
    assert got[0] == (_at("2027-01-28T11:30:00"), False)
    # in summer time only 10 PM sharp, the last moment SEC takes a filing, leaves that doubt
    assert got[1] == (_at("2026-07-30T10:00:00"), False) and got[2] == (_at("2026-07-29T10:00:01"), True)
    # in winter time it ends with a listed 3 AM: an hour later would be a filing after 10 PM
    assert not only_new_yorks(_at("2027-01-28T08:00:00"), WINTER_NOW)
    assert only_new_yorks(_at("2027-01-28T08:00:01"), WINTER_NOW)
    assert not only_new_yorks(_at("2027-01-28T16:05:00"), WINTER_NOW)       # possible as marked: nothing to settle


def test_a_possible_time_in_an_older_filing_is_left_as_marked():
    doc = _file(("0000004040-26-000007", "8-K", "2026-07-30", "2026-07-30T20:05:12", "2.02,9.01"),   # 4:05 PM New York
                ("0000004040-26-000003", "8-K", "2026-04-29", "2026-04-29T16:05:12", "5.02"),        # 12:05 PM
                ("0000004040-26-000002", "8-K", "2026-04-29", "2026-04-29T01:30:00", "8.01"))   # 9:30 PM the day before
    edgar = Edgar()
    assert _reader(edgar).read(doc) == {0: _at("2026-07-30T20:05:12"), 1: _at("2026-04-29T16:05:12"),
                                        2: _at("2026-04-29T01:30:00")}
    assert edgar.asked == []
    assert not any(reading.settled for reading in _reader().readings(doc).values())   # believed, not proved


def test_a_whole_file_of_new_york_times_is_read_as_new_yorks():
    wrong = _file(("0000004040-26-000009", "8-K", "2026-07-30", "2026-07-30T16:05:12", "2.02,9.01"),   # really 4:05 PM
                  ("0000004040-26-000008", "4", "2026-07-21", "2026-07-21T07:15:00", ""),              # only New York's
                  ("0000004040-26-000007", "10-Q", "2026-05-06", "2026-05-06T08:30:00", ""),           # only New York's
                  ("0000004040-26-000006", "EFFECT", "2026-03-02", "2026-03-03T00:15:00", ""),   # SEC's own notice
                  ("0000004040-26-000005", "8-K", "2026-01-29", "2026-01-29T16:10:00", "2.02,9.01"))   # winter: 4:10 PM
    got = _reader().readings(wrong)
    assert got == {0: (_at("2026-07-30T20:05:12"), False), 4: (_at("2026-01-29T21:10:00"), False)}   # a judgement

    right = _file(("0000004040-26-000009", "8-K", "2026-07-30", "2026-07-30T16:05:12", "2.02,9.01"),   # 12:05 PM, truly
                  ("0000004040-26-000008", "4", "2026-07-21", "2026-07-22T01:10:00", ""),   # 9:10 PM: only UTC's
                  ("0000004040-26-000007", "4", "2026-05-06", "2026-05-06T23:40:00", ""),   # 7:40 PM: only UTC's
                  ("0000004040-26-000006", "8-K", "2026-03-02", "2026-03-02T07:30:00", "7.01"))   # a stray New York time
    assert _reader().read(right) == {0: _at("2026-07-30T16:05:12"), 3: _at("2026-03-02T12:30:00")}

    stamps = ["2026-07-21T07:15:00.000Z", "2026-05-06T08:30:00.000Z"]
    assert marked_new_york(stamps, NOW) and not marked_new_york(stamps[:1], NOW)       # one time alone proves nothing
    # a filing is now and then accepted a little after 10 PM: one such doesn't make the file look right
    assert marked_new_york(stamps + ["2026-06-01T22:00:05.000Z", "2026-03-03T00:15:00.000Z", "not a time"], NOW)


def test_a_file_marked_right_keeps_its_times_whatever_stray_new_york_times_it_holds():
    """Its evening filings tell: New York's clock can't explain a time after 10 PM, when SEC has closed."""
    doc = _file(("0000004040-26-000019", "8-K", "2026-07-30", "2026-07-30T16:05:12", "2.02,9.01"),   # 12:05 PM, truly
                ("0000004040-26-000018", "4", "2026-07-21", "2026-07-21T22:20:00", ""),       # 6:20 PM: only UTC's
                ("0000004040-26-000017", "4", "2026-06-11", "2026-06-11T23:10:00", ""),       # 7:10 PM: only UTC's
                ("0000004040-26-000016", "4", "2026-05-06", "2026-05-06T23:45:00", ""),       # 7:45 PM: only UTC's
                ("0000004040-26-000015", "8-K", "2026-03-12", "2026-03-12T07:30:00", "7.01"),   # a stray New York time
                ("0000004040-26-000014", "10-K", "2026-02-19", "2026-02-19T08:15:00", ""))      # and another
    assert _reader().read(doc) == {0: _at("2026-07-30T16:05:12"), 4: _at("2026-03-12T11:30:00")}


def test_young_filings_dont_count_towards_how_the_whole_file_is_marked():
    doc = _file(("0000004040-26-000063", "8-K", "2026-09-16", "2026-09-16T07:15:00", "7.01"),        # 3:15 AM as marked
                ("0000004040-26-000062", "8-K", "2026-09-15", "2026-09-15T08:30:00", "8.01"),        # 4:30 AM as marked
                ("0000004040-26-000061", "8-K", "2026-07-30", "2026-07-30T16:05:12", "2.02,9.01"))   # 12:05 PM, truly
    # two new filings on New York's clock are the slip SEC's list makes with new filings, not a sign of the older ones
    assert _reader().read(doc) == {0: _at("2026-09-16T11:15:00"), 1: _at("2026-09-15T12:30:00"),
                                   2: _at("2026-07-30T16:05:12")}


# ---------------------------------------------------------------- a young filing: its own page
def test_a_young_filings_midday_time_is_settled_by_its_page_once_and_remembered(tmp_path):
    early, late, right = "0000004040-26-000012", "0000004040-26-000011", "0000004040-26-000010"
    doc = _file((early, "8-K", "2026-09-16", "2026-09-16T16:05:31", "2.02,9.01"),      # 12:05 PM as marked - possible
                (late, "8-K", "2026-09-15", "2026-09-15T14:17:20", "5.02"),            # 10:17 AM as marked - possible
                (right, "8-K", "2026-09-14", "2026-09-14T20:10:00", "8.01"),
                ("0000004040-26-000004", "8-K", "2026-07-30", "2026-07-30T20:05:12", "2.02,9.01"))
    edgar = Edgar({header_url(CIK, early): _header(early, "20260916160531"),          # 4:05 PM: the file is 4 h early
                   header_url(CIK, late): _header(late, "20260915061720"),            # 6:17 AM: the file is 4 h late
                   header_url(CIK, right): _header(right, "20260914161000")})         # as the file says
    path = tmp_path / "signals" / "sec_accepted.json"
    reader = _reader(edgar, path)
    want = {0: _at("2026-09-16T20:05:31"), 1: _at("2026-09-15T10:17:20"), 2: _at("2026-09-14T20:10:00"),
            3: _at("2026-07-30T20:05:12")}
    assert reader.read(doc) == want
    assert edgar.asked == [header_url(CIK, early), header_url(CIK, late), header_url(CIK, right)]   # not the old one

    assert reader.read(doc) == want and len(edgar.asked) == 3                         # each page once
    assert [r.settled for r in reader.readings(doc).values()] == [True, True, True, False]   # a page settles it
    corrected = _file((early, "8-K", "2026-09-16", "2026-09-16T20:05:31", "2.02,9.01"))
    offline = Edgar()                                                                 # after a restart, EDGAR down
    assert _reader(offline, path).read(corrected) == {0: want[0]} and offline.asked == []
    assert _reader(offline, path).read(doc)[1] == want[1]                             # whatever the file says by then
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {early, late, right}
    # ten days on the filings aren't young any more, and what their pages said still wins over the file
    assert _reader(offline, path, now=NOW + dt.timedelta(days=10)).read(doc) == want and offline.asked == []


def test_what_a_page_said_is_kept_for_a_month(tmp_path):
    old, new = "0000004040-26-000071", "0000004040-26-000072"
    path = tmp_path / "sec_accepted.json"
    edgar = Edgar({header_url(CIK, old): _header(old, "20260916160531"),
                   header_url(CIK, new): _header(new, "20261016161000")})
    _reader(edgar, path).read(_file((old, "8-K", "2026-09-16", "2026-09-16T16:05:31", "2.02,9.01")))
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {old}

    later = NOW + dt.timedelta(days=accepted.KEEP_DAYS + 2)
    assert _reader(edgar, path, now=later).read(_file((new, "8-K", "2026-10-16", "2026-10-16T16:10:00", "8.01"))) == {
        0: _at("2026-10-16T20:10:00")}
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {new}                 # the older answer has gone


def test_the_index_page_answers_when_the_header_cant_be_read_and_a_failed_page_waits_longer_each_time(
        tmp_path, monkeypatch, caplog):
    listed, other, lost = "0000004040-26-000021", "0000004040-26-000020", "0000004040-26-000019"
    doc = _file((listed, "8-K", "2026-09-16", "2026-09-16T16:05:31", "2.02,9.01"),
                (other, "8-K", "2026-09-15", "2026-09-15T16:20:00", "8.01"),
                (lost, "8-K", "2026-09-15", "2026-09-15T07:30:00", "5.02"))            # 3:30 AM as marked
    edgar = Edgar({index_url(CIK, listed): _index(listed, "2026-09-16 16:05:31"),
                   header_url(CIK, other): _header("0000009999-26-000001", "20260915162000")})   # someone else's page
    ticks = [1000.0]
    monkeypatch.setattr(accepted.time, "monotonic", lambda: ticks[0])
    caplog.set_level(logging.INFO, logger=LOG)
    reader = _reader(edgar, tmp_path / "sec_accepted.json")
    got = reader.readings(doc)
    assert got[0] == (_at("2026-09-16T20:05:31"), True)
    assert edgar.asked[:2] == [header_url(CIK, listed), index_url(CIK, listed)]
    assert got[1] == (_at("2026-09-15T16:20:00"), False)     # no page of its own: as marked, for now - a guess
    assert got[2] == (_at("2026-09-15T11:30:00"), True)      # no page: the file's time can only be New York's
    assert len(edgar.asked) == 6

    assert reader.readings(doc) == got and len(edgar.asked) == 6            # a failed page isn't asked again at once
    edgar.pages[header_url(CIK, other)] = _header(other, "20260915162000")  # 4:20 PM New York
    ticks[0] += accepted.RETRY_S[0] + 1                                     # at the next news poll it is
    assert reader.readings(doc)[1] == (_at("2026-09-15T20:20:00"), True)
    assert edgar.asked[6:] == [header_url(CIK, other), header_url(CIK, lost), index_url(CIK, lost)]
    # three pages couldn't be read by now, but not in a row: one answered in between, so the next is asked as ever
    another = "0000004040-26-000022"
    edgar.pages[header_url(CIK, another)] = _header(another, "20260916121000")
    assert reader.read(_file((another, "8-K", "2026-09-16", "2026-09-16T12:10:00", "7.01"))) == {
        0: _at("2026-09-16T16:10:00")}
    ticks[0] += accepted.RETRY_S[0] + 1                                     # after a second failure, not so soon
    reader.read(doc)
    assert len(edgar.asked) == 10
    ticks[0] += accepted.RETRY_S[1]
    reader.read(doc)
    assert edgar.asked[10:] == [header_url(CIK, lost), index_url(CIK, lost)]
    said = [record.getMessage() for record in caplog.records]
    assert [sum(a in line for line in said) for a in (listed, other, lost)] == [0, 1, 1]   # a guess is said, once


def test_after_a_few_filings_in_a_row_whose_pages_cant_be_read_every_page_is_left_alone_a_while(monkeypatch, caplog):
    filings = [f"0000004040-26-00008{n}" for n in range(6)]
    doc = _file(*[(a, "8-K", "2026-09-16", "2026-09-16T16:05:31", "8.01") for a in filings])
    edgar = Edgar()                                          # EDGAR is down
    ticks = [5000.0]
    monkeypatch.setattr(accepted.time, "monotonic", lambda: ticks[0])
    reader = _reader(edgar)
    with caplog.at_level(logging.INFO, logger=LOG):
        got = reader.readings(doc)
        assert len(got) == 6 and not any(r.settled for r in got.values())   # every time is the list's, for now
        assert len(edgar.asked) == 2 * accepted.GIVE_UP_AFTER               # three filings' header and index page
        reader.read(doc)
        assert len(edgar.asked) == 6                                        # nor are the others asked meanwhile

        ticks[0] += accepted.PAUSE_S + 1
        reader.read(doc)
        assert edgar.asked[6:] == [header_url(CIK, filings[0]), index_url(CIK, filings[0])]   # one try: still down
    assert sum("left alone" in record.getMessage() for record in caplog.records) == 1          # said once

    edgar.pages.update({header_url(CIK, a): _header(a, "20260916160531") for a in filings})   # EDGAR is back
    ticks[0] += accepted.PAUSE_S + 1
    got = reader.readings(doc)
    assert [r.settled for r in got.values()] == [False, True, True, True, True, True]
    assert edgar.asked[8:] == [header_url(CIK, a) for a in filings[1:]]     # the twice-failed one waits its turn
    ticks[0] += accepted.RETRY_S[1]
    assert reader.read(doc) == {i: _at("2026-09-16T20:05:31") for i in range(6)}


def test_without_a_page_reader_every_time_comes_from_the_file():
    doc = _file(("0000004040-26-000031", "8-K", "2026-09-16", "2026-09-16T08:15:00", "2.02,9.01"),   # 4:15 AM as marked
                ("0000004040-26-000030", "8-K", "2026-09-16", "2026-09-16T16:05:31", "5.02"),
                ("0000004040-26-000029", "8-K", "2026-09-16", "2026-09-16T22:30:00", "8.01"))   # yet to come on both clocks
    assert _reader().read(doc) == {0: _at("2026-09-16T12:15:00"), 1: _at("2026-09-16T16:05:31"),
                                   2: _at("2026-09-16T22:30:00")}
    assert _reader().read({"filings": {"recent": {"form": ["8-K", "8-K"], "acceptanceDateTime": ["", None]}}}) == {}


def test_a_page_gives_new_yorks_clock_and_the_two_clocks_differ_by_the_season():
    assert page_time(_header("0000004040-26-000001", "20260916160531")) == _at("2026-09-16T20:05:31")
    assert page_time(_index("0000004040-26-000001", "2026-01-29 16:05:31")) == _at("2026-01-29T21:05:31")
    assert page_time("<html>Not Found</html>") is None
    summer, winter = _at("2026-07-30T20:05:12"), _at("2026-01-29T21:05:12")
    assert twins(summer) == (_at("2026-07-30T16:05:12"), _at("2026-07-31T00:05:12"))
    assert twins(winter) == (_at("2026-01-29T16:05:12"), _at("2026-01-30T02:05:12"))


# ---------------------------------------------------------------- the news and the earnings history
def test_8k_news_carries_the_pages_time_and_filings_dated_well_before_are_not_asked_about():
    fresh, dated_early, old = "0000004040-26-000041", "0000004040-26-000042", "0000004040-26-000040"
    doc = _file((fresh, "8-K", "2026-09-16", "2026-09-16T16:05:31", "2.02,9.01"),
                (dated_early, "8-K", "2026-09-14", "2026-09-16T16:10:00", "5.02"),     # dated two days before it came
                (old, "8-K", "2026-09-10", "2026-09-10T16:00:00", "5.02"))             # young, but long before ``since``
    edgar = Edgar({header_url(CIK, fresh): _header(fresh, "20260916160531"),
                   header_url(CIK, dated_early): _header(dated_early, "20260916161000")})
    since = dt.datetime(2026, 9, 16, 19, 0, tzinfo=UTC)      # 3 PM New York: after the times the file gives
    first, second = eight_k_news("XSEC", doc, since, _reader(edgar))
    assert (first.ref, first.published_at, first.items) == (fresh, _at("2026-09-16T20:05:31"), "2.02,9.01")
    assert (second.ref, second.published_at) == (dated_early, _at("2026-09-16T20:10:00"))
    assert first.time_settled and second.time_settled
    assert edgar.asked == [header_url(CIK, fresh), header_url(CIK, dated_early)]
    assert eight_k_news("XSEC", doc, since) == []            # from the file alone they look older than ``since``
    guess = eight_k_news("XSEC", doc, _at("2026-09-16T16:00:00"), _reader(Edgar()))[0]
    assert (guess.published_at, guess.time_settled) == (_at("2026-09-16T16:05:31"), False)   # no page: the list's time


def test_a_kept_time_gives_way_to_the_right_one_where_it_is_the_likelier_mistake(tmp_path):
    young = "0000004040-26-000009"
    _keep(tmp_path, "XTWN", [
        "2019-05-02T20:11:07+00:00",                         # fell off SEC's list long ago: stays
        "2026-01-29T16:05:00+00:00",                         # 11:05 AM, kept when the list was 5 h early
        "2026-07-30T16:05:12+00:00",                         # 12:05 PM, kept when the list was 4 h early
        "2026-07-30T20:05:12+00:00",                         # and its right twin
        "2026-08-13T02:40:00+00:00",                         # 10:40 PM, kept when the list was 4 h late: SEC has closed
        "2026-09-15T14:17:20+00:00"])                        # 10:17 AM, kept when the list was 4 h late: its page says
    doc = _file((young, "8-K", "2026-09-15", "2026-09-15T10:17:20", "2.02"),
                ("0000004040-26-000008", "8-K", "2026-08-12", "2026-08-12T22:40:00", "2.02,9.01"),   # 6:40 PM
                ("0000004040-26-000007", "8-K", "2026-07-30", "2026-07-30T20:05:12", "2.02,9.01"),
                ("0000004040-26-000002", "8-K", "2026-01-29", "2026-01-29T21:05:00", "2.02,9.01"),
                ("0000004040-26-000001", "8-K", "2026-01-12", "2026-01-12T13:00:00", "5.02"))
    edgar = Edgar({header_url(CIK, young): _header(young, "20260915061720")})         # 6:17 AM New York
    calendar = EarningsCalendar(tmp_path, lambda url: doc, lambda: {"XTWN": CIK}, times=_reader(edgar))
    want = ["2019-05-02T20:11:07+00:00", "2026-01-29T21:05:00+00:00", "2026-07-30T20:05:12+00:00",
            "2026-08-12T22:40:00+00:00", "2026-09-15T10:17:20+00:00"]
    assert calendar.times(["XTWN"], today=dt.date(2026, 9, 16)) == {"XTWN": want}
    kept_now = json.loads((tmp_path / "XTWN.json").read_text(encoding="utf-8"))
    assert kept_now == {"fetched": "2026-09-16", "accepted": want}
    # times that are merely near one of today's are other reports
    assert merged({"2026-07-30T20:05:12+00:00": True}, ["2026-07-30T17:05:12+00:00", "2026-07-30T16:05:13+00:00"]) == [
        "2026-07-30T16:05:13+00:00", "2026-07-30T17:05:12+00:00", "2026-07-30T20:05:12+00:00"]
    # the price of dropping the mistake that is seen: were SEC's list to give an older report hours late after the
    # right time was kept, the right one - the earlier of the two - would go until the list is right again
    assert merged({"2026-08-05T14:17:20+00:00": False}, ["2026-08-05T10:17:20+00:00"]) == ["2026-08-05T14:17:20+00:00"]


def test_a_kept_time_stays_where_secs_list_may_be_the_one_that_is_wrong(tmp_path):
    # SEC's whole list on New York's clock, for a company that reports after the close and files nothing in the
    # morning: nothing in the list shows it, so today's reading is hours early and the right times kept must stay
    right = ["2026-01-29T21:05:00+00:00", "2026-04-29T20:05:00+00:00", "2026-07-30T20:05:12+00:00"]
    _keep(tmp_path, "XAFT", right)
    listed_wrong = _file(("0000004040-26-000007", "8-K", "2026-07-30", "2026-07-30T16:05:12", "2.02,9.01"),
                         ("0000004040-26-000006", "4", "2026-06-02", "2026-06-02T17:30:00", ""),
                         ("0000004040-26-000005", "8-K", "2026-04-29", "2026-04-29T16:05:00", "2.02,9.01"),
                         ("0000004040-26-000002", "8-K", "2026-01-29", "2026-01-29T16:05:00", "2.02,9.01"))
    listed = {"today": listed_wrong}
    calendar = EarningsCalendar(tmp_path, lambda url: listed["today"], lambda: {"XAFT": CIK}, times=_reader())
    got = calendar.times(["XAFT"], today=dt.date(2026, 9, 16))["XAFT"]
    assert set(right) < set(got) and len(got) == 6           # both, as they were kept before times were read this way
    listed["today"] = _file(*[(f"0000004040-26-00000{n}", "8-K", stamp[:10], stamp[:19], "2.02,9.01")
                              for n, stamp in enumerate(reversed(right))])
    assert calendar.times(["XAFT"], today=dt.date(2026, 9, 17)) == {"XAFT": right}     # SEC's list right again

    # a young report whose page can't be read: the list's time is a guess, and the right time kept earlier - by a
    # run whose answers were lost, say - stays beside it
    young = "0000004040-26-000051"
    _keep(tmp_path, "XYNG", ["2026-09-15T20:05:31+00:00"])
    doc = _file((young, "8-K", "2026-09-15", "2026-09-15T16:05:31", "2.02,9.01"))
    edgar = Edgar()
    calendar = EarningsCalendar(tmp_path, lambda url: doc, lambda: {"XYNG": CIK}, times=_reader(edgar))
    assert calendar.times(["XYNG"], today=dt.date(2026, 9, 16)) == {
        "XYNG": ["2026-09-15T16:05:31+00:00", "2026-09-15T20:05:31+00:00"]}
    edgar.pages[header_url(CIK, young)] = _header(young, "20260915160531")             # the page answers: 4:05 PM
    calendar = EarningsCalendar(tmp_path, lambda url: doc, lambda: {"XYNG": CIK}, times=_reader(edgar))
    assert calendar.times(["XYNG"], today=dt.date(2026, 9, 17)) == {"XYNG": ["2026-09-15T20:05:31+00:00"]}


def test_the_earnings_history_asks_a_young_reports_page(tmp_path):
    young = "0000004040-26-000051"
    doc = _file((young, "8-K", "2026-09-16", "2026-09-16T16:05:31", "2.02,9.01"),
                ("0000004040-26-000050", "8-K", "2026-09-16", "2026-09-16T16:01:00", "5.02"))        # not earnings
    edgar = Edgar({header_url(CIK, young): _header(young, "20260916160531")})
    calendar = EarningsCalendar(tmp_path, lambda url: doc, lambda: {"XYNG": CIK}, times=_reader(edgar))
    assert calendar.times(["XYNG"], today=dt.date(2026, 9, 16)) == {"XYNG": ["2026-09-16T20:05:31+00:00"]}
    assert edgar.asked == [header_url(CIK, young)]


def test_a_kept_filing_follows_its_corrected_time_and_other_stories_keep_theirs():
    store = SignalStore()
    early, late = _at("2030-03-05T16:05:31"), _at("2030-03-05T21:05:31")              # 11:05 AM and 4:05 PM New York
    filing = NewsItem("XFLW", "sec", "8-K", "8-K: results of operations (earnings)", early, kind="filing",
                      ref="0000004040-30-000001", items="2.02,9.01")
    story = NewsItem("XFLW", "ibkr", "BRFG", "Follow Test Inc raises its outlook", early, ref="BRFG$77")
    assert store.save_news([filing, story]) == 2
    store.set_sentiment({story.key: (0.6, 0.9)})

    def kept():
        return {r["source"]: r for r in store.news(["XFLW"], since=early - dt.timedelta(days=1))}

    filing.published_at = story.published_at = late          # SEC's list put right: the kept time was the early slip
    assert store.save_news([filing, story]) == 0             # the same two stories
    assert len(kept()) == 2 and kept()["sec"]["published_at"] == "2030-03-05T21:05:31+00:00"
    assert (kept()["ibkr"]["published_at"], kept()["ibkr"]["sentiment"]) == ("2030-03-05T16:05:31+00:00", 0.6)

    filing.published_at = early                              # the list gives the earlier time again: it may be the
    store.save_news([filing])                                # list that is wrong today, so the kept time stays
    assert kept()["sec"]["published_at"] == "2030-03-05T21:05:31+00:00"
    filing.time_settled = True                               # the filing's own page says so: that is followed
    store.save_news([filing])
    assert kept()["sec"]["published_at"] == "2030-03-05T16:05:31+00:00"


def test_the_news_poll_puts_a_kept_filings_time_right(tmp_path):
    accession, last_week = "0000004141-29-000009", "0000004141-29-000008"
    now = dt.datetime(2029, 6, 13, 21, 0, tzinfo=UTC)        # a Wednesday, 5 PM in New York
    true = now - dt.timedelta(minutes=30)
    marked = under_the_utc_mark(true)                        # what SEC's file says: New York's clock marked UTC
    pages = {
        TICKERS_URL: {"0": {"cik_str": 4141, "ticker": "XPUT", "title": "Put Right Test Inc"}},
        SUBMISSIONS_URL.format(cik=4141): _file(
            (accession, "8-K", true.astimezone(clock.NY).date().isoformat(), marked.strftime("%Y-%m-%dT%H:%M:%S"),
             "2.02,9.01"),
            (last_week, "8-K", "2029-06-08", "2029-06-08T20:30:00", "5.02"), cik=4141),   # before the news looks back
        header_url(4141, accession): _header(accession, true.astimezone(clock.NY).strftime("%Y%m%d%H%M%S")),
        header_url(4141, last_week): _header(last_week, "20290608163000"),
    }
    asked = []

    def get(url, timeout=None):
        asked.append((url, timeout))
        return pages[url]

    sec = SimpleNamespace(json=get, text=get)
    store, book = SignalStore(), SignalBook()
    store.save_news([NewsItem("XPUT", "sec", "8-K", "8-K: results of operations (earnings)", marked, kind="filing",
                              ref=accession, items="2.02,9.01")])              # as an earlier version kept it
    service = SignalService(SignalsCfg(sentiment=False), store, book, tmp_path / "signals.json",       # no FinBERT here
                            watched=lambda: ["XPUT"], news_source=lambda: None, con_ids=lambda syms: {},
                            finnhub_key=lambda: "", sec=sec, now=lambda: now,
                            bus=SimpleNamespace(publish=lambda *a, **k: None))
    service.poll_news()
    [row] = store.news(["XPUT"], since=true - dt.timedelta(days=3))
    assert row["published_at"] == true.isoformat() and service.report["news"]["new_stories"] == 0
    assert book.get("XPUT").filings[0]["published_at"] == true.isoformat()

    service.poll_news()
    # the page was read once, and not waited on for long: the poll holds up the other checks meanwhile
    assert [timeout for url, timeout in asked if url == header_url(4141, accession)] == [accepted.PAGE_TIMEOUT_S]
    assert (tmp_path / "sec_accepted.json").exists()
