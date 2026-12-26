"""The ledger of tests: a rule is written down before it runs, runs once, and nothing is rewritten."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from autotradebot.research import ledger as lg


def _rule(ledger, rule="r1", first="2021-01-04", last="2021-06-30", stocks=("AAA", "BBB")):
    return ledger.write_rule(question="Do made-up stocks keep going after a made-up event?", rule=rule,
                             code={"rule.py": "abc"}, settings={"horizon": 5}, first_session=first,
                             last_session=last, stocks=stocks)


def test_a_rule_is_written_first_and_its_result_once(tmp_path):
    ledger = lg.Ledger(tmp_path / "research" / "ledger.jsonl")
    assert ledger.lines() == [] and ledger.rule("r1") is None            # no file yet is an empty ledger
    with pytest.raises(lg.NotRegistered):
        ledger.write_result("r1", {"gap": 0.01})                         # no result for a rule nobody wrote down
    line = _rule(ledger)
    assert line["n"] == 1 and line["tests_on_these_sessions"] == 1
    assert line["stocks"] == {"count": 2, "hash": lg.stocks_hash(["BBB", "AAA"]), "symbols": ["AAA", "BBB"]}
    with pytest.raises(lg.AlreadyRegistered):
        _rule(ledger)
    done = ledger.write_result("r1", {"gap": 0.004, "range": [-0.001, 0.009], "verdict": "FAIL"})
    assert done["n"] == 2 and done["tests_on_these_sessions"] == 1 and done["question"] == line["question"]
    with pytest.raises(lg.AlreadyRun):
        ledger.write_result("r1", {"gap": 0.02})                         # a rule runs once
    (test,) = ledger.tests()                                             # one entry per test, its result filled in
    assert test["rule"] == "r1" and test["result"]["range"] == [-0.001, 0.009]
    assert ledger.result("r1")["result"]["verdict"] == "FAIL"


def test_a_test_needs_a_question_and_sessions_in_order(tmp_path):
    ledger = lg.Ledger(tmp_path / "ledger.jsonl")
    with pytest.raises(lg.LedgerError):
        ledger.write_rule(question="  ", rule="r", code={}, settings={}, first_session="2021-01-04",
                          last_session="2021-02-01", stocks=["AAA"])
    with pytest.raises(lg.LedgerError):
        _rule(ledger, first="2021-06-30", last="2021-01-04")
    assert ledger.lines() == []


def test_every_test_on_the_same_sessions_is_counted(tmp_path):
    ledger = lg.Ledger(tmp_path / "ledger.jsonl")
    ledger.write_earlier(question="Conditions tried by hand before the ledger", first_session="2021-03-01",
                         last_session="2021-04-30", tries=40, result="none held", source="notes")
    assert _rule(ledger, "r1", "2021-01-04", "2021-02-26")["tests_on_these_sessions"] == 1     # other sessions
    assert _rule(ledger, "r2", "2021-02-01", "2021-03-01")["tests_on_these_sessions"] == 42    # r1, the 40, itself
    assert _rule(ledger, "r3", "2021-05-03", "2021-06-30")["tests_on_these_sessions"] == 1
    assert ledger.tests_on("2021-01-04", "2021-06-30") == 43             # a rule counts before it has run
    with pytest.raises(lg.LedgerError):
        ledger.write_earlier(question="q", first_session="2021-01-04", last_session="2021-01-05", tries=0, result="")


def test_an_edited_removed_or_cut_line_stops_the_ledger(tmp_path):
    path = tmp_path / "ledger.jsonl"
    ledger = lg.Ledger(path)
    _rule(ledger, "r1")
    ledger.write_result("r1", {"gap": -0.002, "verdict": "FAIL"})
    _rule(ledger, "r2")
    good = path.read_text(encoding="utf-8")
    assert len(ledger.lines()) == 3

    path.write_text(good.replace('"FAIL"', '"PASS"'), encoding="utf-8", newline="\n")      # a result improved by hand
    with pytest.raises(lg.LedgerBroken):
        ledger.lines()
    with pytest.raises(lg.LedgerBroken):
        _rule(ledger, "r3")                                              # and nothing is added to a broken ledger

    lines = good.splitlines()
    path.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8", newline="\n")  # a failed test removed
    with pytest.raises(lg.LedgerBroken):
        ledger.lines()

    path.write_text(good[:-20], encoding="utf-8", newline="\n")          # the last line cut short
    with pytest.raises(lg.LedgerBroken):
        ledger.lines()

    path.write_text(good, encoding="utf-8", newline="\n")
    assert [x["n"] for x in ledger.lines()] == [1, 2, 3]
    assert all(json.loads(text)["prev"] for text in good.splitlines())


def test_the_newest_line_is_guarded_like_the_others(tmp_path):
    """No line comes after the last one to vouch for it, and the last one is always the result just written."""
    path = tmp_path / "ledger.jsonl"
    ledger = lg.Ledger(path)
    _rule(ledger, "r1")
    ledger.write_result("r1", {"gap": -0.002, "verdict": "FAIL"})
    good = path.read_text(encoding="utf-8")
    first = good.splitlines()[0] + "\n"
    for changed in (good.replace('"FAIL"', '"PASS"'),                    # the result improved by hand
                    first,                                               # or taken off, to run the rule again
                    ""):                                                 # or the test never made
        path.write_text(changed, encoding="utf-8", newline="\n")
        with pytest.raises(lg.LedgerBroken):
            ledger.lines()
        with pytest.raises(lg.LedgerBroken):
            ledger.write_result("r1", {"gap": 0.02, "verdict": "PASS"})
        with pytest.raises(lg.LedgerBroken):
            _rule(ledger, "r2")
    path.unlink()                                                        # the whole ledger gone
    with pytest.raises(lg.LedgerBroken):
        ledger.lines()
    path.write_text(good, encoding="utf-8", newline="\n")
    assert ledger.result("r1")["result"]["verdict"] == "FAIL"
    (tmp_path / "ledger.head").unlink()                                  # nothing left to say where it ends
    with pytest.raises(lg.LedgerBroken):
        ledger.lines()


def test_a_write_the_power_cut_short_does_not_stop_the_ledger(tmp_path):
    path, head = tmp_path / "ledger.jsonl", tmp_path / "ledger.head"
    ledger = lg.Ledger(path)
    _rule(ledger, "r1")
    before = head.read_text(encoding="utf-8")
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write('{"n": 2, "prev": "abc", "kind": "resu')            # half a line: nobody was told it was saved
    assert [x["n"] for x in ledger.lines()] == [1] and ledger.result("r1") is None
    ledger.write_result("r1", {"verdict": "FAIL"})
    assert [x["kind"] for x in ledger.lines()] == ["rule", "result"]
    head.write_text(before, encoding="utf-8")                            # the line is whole, and not counted yet
    assert ledger.result("r1")["result"]["verdict"] == "FAIL"
    _rule(ledger, "r2")
    assert [x["n"] for x in ledger.lines()] == [1, 2, 3]
    head.write_text(before, encoding="utf-8")                            # two lines behind is no power cut
    with pytest.raises(lg.LedgerBroken):
        ledger.lines()


def test_two_threads_writing_at_once_lose_no_line(tmp_path):
    path, start, failed = tmp_path / "ledger.jsonl", threading.Event(), []

    def write(name):
        ledger = lg.Ledger(path)
        start.wait()
        for n in range(20):
            try:
                _rule(ledger, f"{name}{n}")
            except Exception as exc:                                     # noqa: BLE001 - any refusal is a lost line
                failed.append(exc)

    threads = [threading.Thread(target=write, args=(name,)) for name in "ab"]
    for thread in threads:
        thread.start()
    start.set()
    for thread in threads:
        thread.join()
    lines = lg.Ledger(path).lines()
    assert failed == [] and [x["n"] for x in lines] == list(range(1, 41))
    assert [x["tests_on_these_sessions"] for x in lines] == list(range(1, 41))   # each rule counted the ones before it


def test_two_programs_writing_at_once_lose_no_line(tmp_path):
    script = ("import sys; from autotradebot.research.ledger import Ledger; ledger = Ledger(sys.argv[1])\n"
              "for n in range(20):\n"
              "    ledger.write_rule(question='q', rule=sys.argv[2] + str(n), code={}, settings={},\n"
              "                      first_session='2021-01-04', last_session='2021-01-05', stocks=['AAA'])\n")
    path, root = tmp_path / "ledger.jsonl", Path(lg.__file__).parents[2]
    programs = [subprocess.Popen([sys.executable, "-c", script, str(path), name], cwd=root) for name in "ab"]
    assert [program.wait(timeout=120) for program in programs] == [0, 0]
    assert [x["n"] for x in lg.Ledger(path).lines()] == list(range(1, 41))


def test_a_ledger_held_by_another_program_is_waited_for_and_then_refused(tmp_path, monkeypatch):
    path = tmp_path / "ledger.jsonl"
    _rule(lg.Ledger(path), "r1")
    monkeypatch.setattr(lg, "_WAIT_S", 0.2)
    with lg.Ledger(path)._alone():
        with pytest.raises(lg.LedgerError, match="ledger"):
            lg.Ledger(path).lines()
    assert len(lg.Ledger(path).lines()) == 1


def test_a_rule_hash_follows_the_code_and_the_settings_and_nothing_else(tmp_path):
    def rule_a(x):
        return x + 1

    def rule_b(x):
        return x + 2

    unix, windows = tmp_path / "a" / "rule.py", tmp_path / "b" / "rule.py"
    unix.parent.mkdir(), windows.parent.mkdir()
    unix.write_bytes(b"MOVE = 2.0\nITEMS = ('1.01',)\n")
    windows.write_bytes(b"MOVE = 2.0\r\nITEMS = ('1.01',)\r\n")
    settings = {"horizon": 5, "costs": {"half_spread_bps": 7.0}}
    base = lg.rule_hash([unix, rule_a], settings)
    assert base == lg.rule_hash([windows, rule_a], {"costs": {"half_spread_bps": 7.0}, "horizon": 5})   # same rule
    assert base != lg.rule_hash([unix, rule_b], settings)                # other code
    assert base != lg.rule_hash([unix, rule_a], {**settings, "horizon": 3})
    unix.write_bytes(b"MOVE = 2.5\nITEMS = ('1.01',)\n")
    assert base != lg.rule_hash([unix, rule_a], settings)                # the file was edited
    with pytest.raises(lg.LedgerError):
        lg.code_hashes([unix, windows])                                  # two pieces under one name
