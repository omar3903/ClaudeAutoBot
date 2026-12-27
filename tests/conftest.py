"""Every test run gets its own database, .env, data folder, log folder and runtime
file, so nothing a test does can touch yours - and the settings of config.example.yaml,
so nothing in your own config.yaml changes how a test ends."""

from __future__ import annotations

import atexit
import logging
import os
import shutil
import tempfile

import pytest

_RUN_DIR = tempfile.mkdtemp(prefix="atb-tests-")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(_RUN_DIR, "tests.sqlite").replace("\\", "/")
os.environ["ATB_ENV_PATH"] = os.path.join(_RUN_DIR, "tests.env")
os.environ["ATB_DATA_DIR"] = os.path.join(_RUN_DIR, "data")
os.environ["ATB_RUNTIME_PATH"] = os.path.join(_RUN_DIR, "runtime.json")
os.environ["ATB_LOG_DIR"] = os.path.join(_RUN_DIR, "logs")    # an engine started in a test logs here, not logs/
os.environ["ATB_CONFIG_DIR"] = os.path.join(_RUN_DIR, "config")
os.makedirs(os.environ["ATB_CONFIG_DIR"])
shutil.copy(os.path.join(os.path.dirname(__file__), "..", "config", "config.example.yaml"), os.environ["ATB_CONFIG_DIR"])
os.environ["OPEN_BROWSER_ON_START"] = "0"
os.environ["PAPER_PERSIST"] = "0"
os.environ["SIGNALS_ENABLED"] = "0"            # no test reaches SEC, IBKR news or Finnhub


@atexit.register
def _tidy() -> None:
    from autotradebot.persistence.db import DB
    logging.shutdown()                         # Windows keeps a file that is still open
    if DB.engine is not None:
        DB.engine.dispose()
    shutil.rmtree(_RUN_DIR, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _db():
    from autotradebot.persistence.db import DB
    DB.init(url=os.environ["DATABASE_URL"])
    DB.create_all()
    yield


@pytest.fixture(autouse=True)
def _regular_session(monkeypatch):
    """The executor refuses exits while the exchange is closed, and the exit manager moves stops only in the
    regular session; the tests run at any hour, so for them the session is open unless a test says otherwise."""
    from autotradebot.execution.executor import Executor
    from autotradebot.execution.exit_manager import ExitManager
    from autotradebot.util import clock
    monkeypatch.setattr(Executor, "_session_now", staticmethod(lambda: clock.Session.REGULAR))
    monkeypatch.setattr(ExitManager, "_session_now", staticmethod(lambda: clock.Session.REGULAR))


@pytest.fixture
def repo():
    from autotradebot.persistence.repository import Repository
    return Repository()


@pytest.fixture
def paper():
    from fakes import fixed_quote
    from autotradebot.brokers.paper_adapter import PaperBroker
    broker = PaperBroker(quote=fixed_quote(), starting_cash=5000.0)
    broker.connect()
    return broker


@pytest.fixture
def synth_frames():
    import fakes
    intraday = fakes.intraday_bars("TESTX")
    return intraday, fakes.daily_bars("TESTX"), fakes.quote_from_price("TESTX", float(intraday["close"].iloc[-1]))
