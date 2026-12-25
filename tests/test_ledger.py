"""The ledger of tests: a rule is written down before it runs, runs once, and nothing is rewritten."""

from __future__ import annotations

import json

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
