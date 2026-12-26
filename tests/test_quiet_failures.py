"""What the app says when something it relies on isn't there: its saved settings, its database, today's profit."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from autotradebot.config import PROJECT_ROOT, Secrets, absolute_sqlite_url
from autotradebot.engine.runtime import RuntimeFile
from autotradebot.util.logging_setup import RepeatFilter


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(RuntimeFile, "READ_WAIT_S", 0.0)
    return RuntimeFile(tmp_path / "runtime.json")


def test_a_first_start_has_no_settings_and_nothing_to_say(runtime, caplog):
    assert runtime.read() == {} and not runtime.lost and not caplog.records


def test_a_settings_file_broken_by_hand_is_replaced_by_its_copy_and_kept(runtime, caplog):
    runtime.write({"sizing": {"factor": 0.5}})
    runtime.path.write_text('{"sizing": {"factor": 0.5,}', encoding="utf-8")       # a hand edit gone wrong
    assert runtime.read() == {"sizing": {"factor": 0.5}} and not runtime.lost
    [said] = caplog.records
    assert said.levelno == logging.ERROR and "not valid JSON" in said.getMessage()
    [kept] = runtime.path.parent.glob("runtime-kept-*.json")
    assert kept.read_text(encoding="utf-8").endswith("0.5,}") and kept.name in said.getMessage()


@pytest.mark.parametrize("broken", ["", "[1, 2]", "not json"])
def test_with_no_readable_copy_either_the_settings_are_lost_and_the_log_says_so(runtime, caplog, broken):
    runtime.write({"mode": "paper"})
    runtime.path.write_text(broken, encoding="utf-8")
    runtime.backup.write_text("{", encoding="utf-8")
    assert runtime.read() == {} and runtime.lost
    assert "Autopilot off" in caplog.text


def test_a_deleted_settings_file_starts_over_and_keeps_the_last_settings(runtime, caplog):
    runtime.write({"mode": "paper", "capital": {"paper": 5000.0}})
    runtime.path.unlink()
    assert runtime.read() == {} and runtime.lost and "are gone" in caplog.text
    runtime.write({"mode": "paper"})                                               # the next save, of the defaults
    [kept] = runtime.path.parent.glob("runtime-kept-*.json")
    assert json.loads(kept.read_text(encoding="utf-8"))["capital"] == {"paper": 5000.0}


def test_a_file_another_program_holds_for_a_moment_is_tried_again(runtime, monkeypatch, caplog):
    runtime.write({"mode": "paper"})
    real, tries = Path.read_text, []

    def held_twice(self, *a, **kw):
        tries.append(self.name)
        if len(tries) < 3:
            raise PermissionError("the file is in use")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", held_twice)
    assert runtime.read() == {"mode": "paper"} and not runtime.lost and not caplog.records


def test_an_app_that_lost_its_settings_starts_with_autopilot_off(tmp_path, monkeypatch):
    import fakes
    from autotradebot.config import get_settings
    from autotradebot.engine.engine import TradingEngine
    from autotradebot.persistence.db import DB

    monkeypatch.setattr(RuntimeFile, "READ_WAIT_S", 0.0)
    monkeypatch.setattr(get_settings().config.autopilot, "enabled", True)           # what config.yaml starts it on
    DB.init(url=f"sqlite:///{(tmp_path / 'engine.sqlite').as_posix()}")
    DB.create_all()
    path = tmp_path / "runtime.json"

    def started(text):
        path.write_text(text, encoding="utf-8")
        path.with_name("runtime.json.bak").unlink(missing_ok=True)
        gateway = fakes.FakeGateway(fakes.SYMBOLS)
        return TradingEngine(data_dir=tmp_path / "data", runtime_path=path, broker_factory=fakes.broker_factory(gateway),
                             port_check=lambda host, port: False, listings=fakes.FakeListings(fakes.SYMBOLS),
                             fundamentals=fakes.NoFundamentals(), init_database=False)

    assert started("{}").autopilot.enabled is True
    assert started("{").autopilot.enabled is False


def test_a_relative_database_path_is_read_from_the_project_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                                                    # started from somewhere else
    want = "sqlite:///" + (PROJECT_ROOT / "data" / "autotradebot.sqlite").as_posix()
    assert absolute_sqlite_url("sqlite:///data/autotradebot.sqlite") == want
    assert Secrets(database_url="sqlite:///data/autotradebot.sqlite").resolved_database_url() == want
    for url in (want, "sqlite://", "sqlite:///:memory:", "mysql+pymysql://user:pw@host/db"):
        assert absolute_sqlite_url(url) == url


def test_a_line_repeated_word_for_word_is_written_once_a_quarter_hour_with_a_count():
    clock = [0.0]
    f = RepeatFilter(("ib_async",), every_s=900.0, now=lambda: clock[0])

    def say(text, name="ib_async.wrapper", *args):
        record = logging.LogRecord(name, logging.ERROR, __file__, 1, text, args, None)
        passed = [f.filter(record), f.filter(record)]                              # the console, then the file
        assert passed[0] == passed[1]
        return record.getMessage() if passed[0] else None

    assert say("connected from a different IP") == "connected from a different IP"
    for _ in range(5):
        clock[0] += 60.0
        assert say("connected from a different IP") is None
    assert say("order %s cancelled", "ib_async.wrapper", 7) == "order 7 cancelled"
    assert say("order %s cancelled", "ib_async.wrapper", 8) == "order 8 cancelled"  # another order: another line
    for _ in range(2):                                                             # an order's own lines always pass
        assert say("ENTRY FILLED", "autotradebot.execution.executor") == "ENTRY FILLED"
    clock[0] = 901.0
    assert say("connected from a different IP") == ("connected from a different IP (said 5 more time(s) since it was "
                                                    "last written)")
