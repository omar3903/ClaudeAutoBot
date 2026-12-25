"""scripts/repair_sec_times.py: the SEC filing times kept hours off, in the news rows and the earnings files
(made-up companies and filings; a fake SEC)."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import pathlib
import sys

import pytest

from autotradebot.signals.accepted import GIVE_UP_AFTER, PAGE_TIMEOUT_S, header_url
from autotradebot.signals.edgar import SUBMISSIONS_URL, TICKERS_URL

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "repair_sec_times.py"
#: accession numbers of the made-up 8-K rows
BEFORE_SIX, WINTER, MIDDAY, RIGHT, LATE, NO_PAGE, MORNING, EVENING = (f"0000005151-26-00000{n}" for n in range(1, 9))


class FakeSec:
    """The pages a fake SEC has, what was asked of it and how long each request would wait. A missing page
    fails like a 404."""

    def __init__(self, pages=None):
        self.pages, self.asked, self.waits = dict(pages or {}), [], {}

    def text(self, url, timeout=None):
        self.asked.append(url)
        self.waits[url] = timeout
        return self.pages[url]

    json = text


class NoSec:
    """SEC out of reach: every request fails."""

    def __init__(self):
        self.asked = []

    def text(self, url, timeout=None):
        self.asked.append(url)
        raise ConnectionError("no route to sec.gov")

    json = text


@pytest.fixture
def db(tmp_path):
    """A database of its own - the script looks at every row."""
    from autotradebot.persistence.db import DB

    DB.init(url=f"sqlite:///{(tmp_path / 'repair.sqlite').as_posix()}")
    DB.create_all()
    yield
    DB.engine.dispose()
    DB.init(url=os.environ["DATABASE_URL"])


def _script(monkeypatch, tmp_path, sec=None):
    spec = importlib.util.spec_from_file_location("repair_sec_times", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "init_db", lambda: None)            # stay on the test's database
    monkeypatch.setattr(mod, "EARNINGS_DIR", tmp_path / "earnings")
    monkeypatch.setattr(mod, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(mod, "SEC", sec or FakeSec())            # no test reaches sec.gov
    return mod


def _row(ref, kept, fetched, source="sec", symbol="RPRA"):
    """A news row as an earlier version stored it - times naive UTC."""
    from autotradebot.persistence.db import session_scope
    from autotradebot.persistence.models_orm import NewsLog

    with session_scope() as s:
        s.add(NewsLog(key=ref[-12:] + source, symbol=symbol, source=source, provider="8-K", kind="filing",
                      headline="8-K: results of operations (earnings)", ref=ref, items="2.02,9.01",
                      url=f"https://www.sec.gov/Archives/edgar/data/5151/{ref.replace('-', '')}/rpra-8k.htm",
                      published_at=dt.datetime.fromisoformat(kept), fetched_at=dt.datetime.fromisoformat(fetched)))


def _rows():
    from autotradebot.persistence.db import session_scope
    from autotradebot.persistence.models_orm import NewsLog

    with session_scope() as s:
        return {r.ref if r.source == "sec" else r.source: r.published_at.isoformat() for r in s.query(NewsLog).all()}


def _header(accession, wall):
    return (f"<SEC-HEADER>{accession}.hdr.sgml : {wall[:8]}\n<ACCEPTANCE-DATETIME>{wall}\n"
            f"<ACCESSION-NUMBER>{accession}\n")


def _listed(cik, *filings):
    """SEC's list of a company's earnings 8-Ks today: (accession, filed, stamp) rows."""
    return {"cik": str(cik), "filings": {"recent": {
        "form": ["8-K" for _ in filings], "accessionNumber": [f[0] for f in filings],
        "filingDate": [f[1] for f in filings], "items": ["2.02,9.01" for _ in filings],
        "acceptanceDateTime": [f[2] + ".000Z" for f in filings]}}}


def _store(tmp_path):
    """News rows and earnings files with every kind of wrong time, and some that are right."""
    _row(BEFORE_SIX, "2026-09-15T07:20:15", "2026-09-15T14:00:00")          # 3:20 AM New York as kept: 7:20, really
    _row(WINTER, "2026-11-12T08:40:00", "2026-11-12T14:00:00")              # 3:40 AM in winter time: 8:40 AM
    _row(MIDDAY, "2026-09-16T16:21:40", "2026-09-16T21:00:00")              # 12:21 PM as kept; 4:21 PM, really
    _row(RIGHT, "2026-09-15T20:13:28", "2026-09-16T13:00:00")               # 4:13 PM, and it was
    _row(LATE, "2026-10-08T14:17:20", "2026-10-09T13:00:00")                # 10:17 AM as kept; 6:17 AM, really
    _row(NO_PAGE, "2026-09-15T09:30:00", "2026-09-15T10:00:00")             # 5:30 AM, fetched before 9:30 New York
    # 2:10 and 1:30 AM in winter time: a morning filing kept 5 h early, or the evening before's kept 5 h late?
    _row(MORNING, "2026-11-18T07:10:00", "2026-11-18T13:00:00")             # 7:10 AM, really
    _row(EVENING, "2026-12-09T06:30:00", "2026-12-09T20:00:00")             # 8:30 PM the evening before, really
    _row("BRFG$5", "2026-09-15T07:00:00", "2026-09-15T07:05:00", source="ibkr")   # not a filing: never touched
    folder = tmp_path / "earnings"
    folder.mkdir()
    files = {
        "RPRA": ["2026-04-29T20:05:00+00:00", "2026-07-30T07:20:15+00:00"],            # 3:20 AM: 7:20, really
        "RPRB": ["2026-01-29T07:30:00+00:00", "2026-01-29T12:30:00+00:00",             # 2:30 AM beside its right twin
                 "2026-07-30T08:30:00+00:00", "2026-07-30T12:30:00+00:00"],            # and 4:30 AM beside its own
        "RPRC": ["2026-04-29T20:10:00+00:00", "2026-07-30T16:05:12+00:00", "2026-07-30T20:05:12+00:00"],   # which?
        "RPRD": ["2026-04-29T20:05:00+00:00", "2026-07-30T20:05:12+00:00"],            # nothing wrong
        "RPRE": ["2026-01-28T06:45:00+00:00"],          # 1:45 AM in winter time, nothing beside it: morning or evening?
    }
    for name, stamps in files.items():
        kept = {"fetched": "2026-10-01", "accepted": stamps}
        (folder / f"{name}.json").write_text(json.dumps(kept), encoding="utf-8")
    return files


def _files(tmp_path):
    return {p.stem: json.loads(p.read_text(encoding="utf-8"))["accepted"]
            for p in (tmp_path / "earnings").glob("*.json")}


def test_a_dry_run_changes_nothing_and_apply_backs_up_then_moves_what_the_stored_times_prove(db, tmp_path, monkeypatch,
                                                                                            capsys):
    files = _store(tmp_path)
    sec = FakeSec()
    mod = _script(monkeypatch, tmp_path, sec)
    rows = _rows()

    monkeypatch.setattr(sys, "argv", ["repair_sec_times.py"])
    assert mod.main() == 0
    said = capsys.readouterr().out
    assert _rows() == rows and _files(tmp_path) == files and not (tmp_path / "backups").exists()      # a dry run
    assert sec.asked == []                                                   # and nothing was asked of SEC
    assert f"{BEFORE_SIX}  2026-09-15 03:20:15 -> 2026-09-15 07:20:15 New York" in said
    assert f"{WINTER}  2026-11-12 03:40:00 -> 2026-11-12 08:40:00 New York" in said
    assert MORNING not in said and EVENING not in said                       # they fit two readings: left alone
    assert "would change: 2 of 8 8-K news row(s) moved to the right time; 2 earnings file(s) rewritten" in said
    assert "rewritten - 3 time(s) read as New York's, 0 dropped" in said
    assert "not checked: 6 row(s) whose kept time looks possible - right or not - or, for 2 of them, falls" in said
    assert "1 pair(s) of earnings times" in said and "1 earnings time(s) that fit both readings" in said
    assert "Run with --ask-sec" in said
    assert "RPRA.json" in said and not any(f"{name}.json" in said for name in ("RPRC", "RPRD", "RPRE"))
    assert "run with --apply" in said and "RPRA " not in said               # no symbols beyond the file names

    monkeypatch.setattr(sys, "argv", ["repair_sec_times.py", "--apply"])
    mod.main()
    got = _rows()
    assert (got[BEFORE_SIX], got[WINTER]) == ("2026-09-15T11:20:15", "2026-11-12T13:40:00")
    assert {k: v for k, v in got.items() if k not in (BEFORE_SIX, WINTER)} == \
        {k: v for k, v in rows.items() if k not in (BEFORE_SIX, WINTER)}
    assert _files(tmp_path) == {
        "RPRA": ["2026-04-29T20:05:00+00:00", "2026-07-30T11:20:15+00:00"],
        "RPRB": ["2026-01-29T12:30:00+00:00", "2026-07-30T12:30:00+00:00"],
        "RPRC": files["RPRC"], "RPRD": files["RPRD"], "RPRE": files["RPRE"]}

    [backup] = (tmp_path / "backups").iterdir()
    assert backup.name.startswith("sec-times-before-repair-")
    old = json.loads((backup / "news_items.json").read_text(encoding="utf-8"))
    assert {(r["ref"], r["published_at"]) for r in old} == {(BEFORE_SIX, "2026-09-15T07:20:15"),
                                                             (WINTER, "2026-11-12T08:40:00")}
    assert {p.name: json.loads(p.read_text(encoding="utf-8"))["accepted"] for p in (backup / "earnings").iterdir()} == \
        {"RPRA.json": files["RPRA"], "RPRB.json": files["RPRB"]}

    capsys.readouterr()
    mod.main()                                                               # again: nothing left to change
    assert "changed: 0 of 8 8-K news row(s)" in capsys.readouterr().out
    assert len(list((tmp_path / "backups").iterdir())) == 1


def test_asking_sec_settles_the_possible_times_from_each_filings_header(db, tmp_path, monkeypatch, capsys):
    files = _store(tmp_path)
    sec = FakeSec({
        header_url(5151, MIDDAY): _header(MIDDAY, "20260916162140"),         # 4:21 PM New York: kept 4 h early
        header_url(5151, RIGHT): _header(RIGHT, "20260915161328"),           # as kept
        header_url(5151, LATE): _header(LATE, "20261008061720"),             # 6:17 AM: kept 4 h late
        header_url(5151, MORNING): _header(MORNING, "20261118071000"),       # 7:10 AM: kept 5 h early
        header_url(5151, EVENING): _header(EVENING, "20261208203000"),       # 8:30 PM the evening before: 5 h late
        TICKERS_URL: {"0": {"cik_str": 5153, "ticker": "RPRC", "title": "Repair Test C Inc"},
                      "1": {"cik_str": 5155, "ticker": "RPRE", "title": "Repair Test E Inc"}},
        SUBMISSIONS_URL.format(cik=5153): _listed(5153, ("0000005153-26-000007", "2026-07-30", "2026-07-30T20:05:12"),
                                                  ("0000005153-26-000004", "2026-04-29", "2026-04-29T20:10:00")),
        # SEC lists it at 8:45 PM the evening before: the kept time was that, five hours late
        SUBMISSIONS_URL.format(cik=5155): _listed(5155, ("0000005155-26-000002", "2026-01-27", "2026-01-28T01:45:00")),
    })
    mod = _script(monkeypatch, tmp_path, sec)
    rows = _rows()

    monkeypatch.setattr(sys, "argv", ["repair_sec_times.py", "--ask-sec"])
    mod.main()
    said = capsys.readouterr().out
    assert _rows() == rows and _files(tmp_path) == files and not (tmp_path / "backups").exists()      # still a dry run
    assert f"{MIDDAY}  2026-09-16 12:21:40 -> 2026-09-16 16:21:40 New York (the filing's header)" in said
    assert f"{LATE}  2026-10-08 10:17:20 -> 2026-10-08 06:17:20 New York (the filing's header)" in said
    assert f"{MORNING}  2026-11-18 02:10:00 -> 2026-11-18 07:10:00 New York (the filing's header)" in said
    assert f"{EVENING}  2026-12-09 01:30:00 -> 2026-12-08 20:30:00 New York (the filing's header)" in said
    assert "would change: 6 of 8 8-K news row(s)" in said and "2 dropped for the time SEC lists now" in said
    assert "could not be checked: 1 row(s) whose filing's header couldn't be read; 0 pair(s)" in said
    assert "and 0 earnings time(s) at an hour SEC takes no filing" in said
    assert "Run with --ask-sec" not in said
    headers = [u for u in sec.asked if u.endswith(".hdr.sgml")]
    assert not {header_url(5151, BEFORE_SIX), header_url(5151, WINTER)} & set(headers)       # only the unsettled
    assert {header_url(5151, RIGHT), header_url(5151, MORNING), header_url(5151, EVENING)} <= set(headers)
    # a filing's small page isn't waited on as long as a company's whole list
    assert {sec.waits[u] for u in headers} == {PAGE_TIMEOUT_S} and sec.waits[TICKERS_URL] is None

    monkeypatch.setattr(sys, "argv", ["repair_sec_times.py", "--ask-sec", "--apply"])
    mod.main()
    got = _rows()
    assert (got[MIDDAY], got[LATE], got[RIGHT]) == ("2026-09-16T20:21:40", "2026-10-08T10:17:20", rows[RIGHT])
    assert (got[MORNING], got[EVENING]) == ("2026-11-18T12:10:00", "2026-12-09T01:30:00")
    assert (got[BEFORE_SIX], got[NO_PAGE], got["ibkr"]) == ("2026-09-15T11:20:15", rows[NO_PAGE], rows["ibkr"])
    assert _files(tmp_path)["RPRC"] == ["2026-04-29T20:10:00+00:00", "2026-07-30T20:05:12+00:00"]
    assert _files(tmp_path)["RPRE"] == ["2026-01-28T01:45:00+00:00"]
    [backup] = (tmp_path / "backups").iterdir()
    assert len(json.loads((backup / "news_items.json").read_text(encoding="utf-8"))) == 6
    assert sorted(p.name for p in (backup / "earnings").iterdir()) == ["RPRA.json", "RPRB.json", "RPRC.json",
                                                                       "RPRE.json"]


def test_with_sec_out_of_reach_asking_it_still_repairs_what_the_stored_times_prove(db, tmp_path, monkeypatch, capsys):
    files = _store(tmp_path)
    sec = NoSec()
    mod = _script(monkeypatch, tmp_path, sec)
    rows = _rows()

    monkeypatch.setattr(sys, "argv", ["repair_sec_times.py", "--ask-sec", "--apply"])
    assert mod.main() == 0
    said = capsys.readouterr().out
    assert "SEC's list of companies couldn't be read (ConnectionError)" in said
    assert "changed: 2 of 8 8-K news row(s) moved to the right time; 2 earnings file(s) rewritten" in said
    assert "could not be checked: 6 row(s) whose filing's header couldn't be read; 1 pair(s)" in said
    assert "and 1 earnings time(s) at an hour SEC takes no filing" in said
    got = _rows()
    assert (got[BEFORE_SIX], got[WINTER]) == ("2026-09-15T11:20:15", "2026-11-12T13:40:00")
    assert {k: v for k, v in got.items() if k not in (BEFORE_SIX, WINTER)} == \
        {k: v for k, v in rows.items() if k not in (BEFORE_SIX, WINTER)}
    assert _files(tmp_path) == {
        "RPRA": ["2026-04-29T20:05:00+00:00", "2026-07-30T11:20:15+00:00"],
        "RPRB": ["2026-01-29T12:30:00+00:00", "2026-07-30T12:30:00+00:00"],
        "RPRC": files["RPRC"], "RPRD": files["RPRD"], "RPRE": files["RPRE"]}
    # the list of companies once, then a few filings' pages before it stops asking a SEC that doesn't answer
    assert sec.asked[0] == TICKERS_URL and len(sec.asked) == 1 + 2 * GIVE_UP_AFTER
