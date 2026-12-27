"""One click: open IB Gateway, log it in to the paper account, then run the app in the same terminal.

    python scripts/start.py                  # what the desktop button runs
    python scripts/start.py --save-login     # type your PAPER login once; Windows keeps it for the button
    python scripts/start.py --forget-login   # delete it again
    python scripts/start.py --no-browser     # anything else is passed on to run.py

While the app runs, this window looks after both: the app is started again 30 seconds after it stops
unexpectedly, and IB Gateway is opened afresh and logged in again when it has been gone for a few minutes (IBKR
asks for a full login about once a week). Quitting from the dashboard, or Ctrl+C, ends it for good.

Without IB Gateway, or without a login, the app is started all the same: it connects by itself as soon as the
Gateway answers.
"""

from __future__ import annotations

import argparse
import getpass
import json
import signal
import subprocess
import sys
import time
import webbrowser
from typing import Callable, Dict, List, Optional, Set

from ..config import (DATA_DIR, LOCK_PATH, LOG_DIR, PROJECT_ROOT, RUNTIME_PATH, STARTED_WITH, Settings,
                      get_settings, settings_now)
from ..util.file_lock import is_held, only_one
from ..util.net import LOOPBACK, port_is_open
from . import gateway, java_windows, saved_login
from .gateway import Outcome, Report

#: the button works in one window at a time: a second click must not send a second login
BUTTON_LOCK = DATA_DIR / "start.lock"
#: which saved login IBKR refused (when it was saved): it isn't sent again, by any start, until the Gateway has been
#: connected or another login is saved
REFUSED_LOGIN = DATA_DIR / "start-refused-login"
LOG = LOG_DIR / "start.log"
SAVE_COMMAND = r".venv\Scripts\python.exe scripts\start.py --save-login"
#: run.py's exit codes: quit on purpose, and refused to start (see REFUSED there)
QUIT, REFUSED = 0, 2
#: how a program ends on a Ctrl+C it didn't handle (Windows; a POSIX shell; Python's own way of saying it)
CTRL_C = frozenset({0xC000013A, 130, -int(signal.SIGINT)})
RESTART_S = 30.0
#: how often the Gateway is looked at, and how long it may be gone first: its nightly restart takes a minute or two
LOOK_S, GONE_S = 30.0, 180.0
#: a login that got no answer is sent again after an hour, up to three in one outage; a refused one never is. When
#: no login window came up, nothing was sent, and the next try comes after GONE_S
AGAIN_S, MOST_LOGINS = 3600.0, 3
#: a Gateway the owner is just logging in gets this long before it is taken for one that is stuck
PATIENCE_S = 20.0
TWS_PORT = 7497


def say(text: str) -> None:
    """One line in the terminal, and in logs/start.log for the morning after."""
    print(f"  {text}", flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {text}\n")
    except OSError:                                            # the log is a convenience: never a reason to stop
        pass


# ---- IB Gateway ----------------------------------------------------------------------------- #
def left_to_you(s: Settings) -> str:
    """Why this button keeps its hands off the Gateway, "" when it looks after it."""
    host, port = s.secrets.ibkr_host, s.secrets.ibkr_port_for("paper")
    if s.config.account.allow_live_mode and _saved_mode() == "live":
        return "The app is set to Live, and this button only ever logs in to paper: log in to the live Gateway yourself."
    if host.lower() not in LOOPBACK:
        return f"IB Gateway runs on another computer ({host}): open it and log in there."
    if port == TWS_PORT:
        return f"The app is set to use TWS (port {port}): open TWS and log in there."
    exe = gateway.find()
    if exe is None:
        return ("IB Gateway wasn't found in C:\\Jts\\ibgateway: open it and log in yourself. If it is installed "
                "somewhere else, set IB_GATEWAY_EXE to its ibgateway.exe.")
    if not java_windows.supported(gateway.java_bin(exe)):
        return "This IB Gateway's login window can't be filled in for you: open it and log in yourself."
    return ""


def _saved_mode() -> str:
    try:
        saved = json.loads(RUNTIME_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(saved.get("mode") or "") if isinstance(saved, dict) else ""


class GatewayKeeper:
    """Keeps IB Gateway open and logged in to paper. A login that is refused isn't sent again until the Gateway
    has been connected, not by the next start either: a wrong password, sent over and over, locks the account."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        # in this outage: the logins tried, which saved login went out last, and when the Gateway is looked after next
        self._logins, self._sent = 0, 0
        self._next_at: Optional[float] = None
        self._seen: Set[int] = set()                           # the Gateways that were open at the last look
        self._told: Set[int] = set()                           # the ports of others that were spoken of already

    @property
    def _port(self) -> int:
        return self._settings.secrets.ibkr_port_for("paper")

    def connected(self) -> bool:
        return port_is_open(self._settings.secrets.ibkr_host, self._port)

    def _elsewhere(self, gateways: Dict[int, Set[int]]) -> bool:
        """Whether a Gateway is logged in, but not on the paper port. Another program may be trading through it,
        perhaps on the live account: then none is closed, and none is opened beside it."""
        others = set().union(*gateways.values()) - {self._port}
        if others and others != self._told:
            say(f"An IB Gateway is logged in on port {', '.join(map(str, sorted(others)))}, not on your paper port "
                f"{self._port}: none is closed or opened. If that is your paper account, set its port in the "
                "dashboard under Connections; if not, log in to paper yourself.")
        self._told = others
        return bool(others)

    def bring_up(self) -> None:
        """At the start: have the Gateway connected, or say what is missing."""
        if self.connected():
            self._reset()
            return say("IB Gateway is already connected.")
        reason = left_to_you(self._settings)
        if reason:
            return say(reason)
        exe = gateway.find()
        gateways = gateway.ports(exe)
        if self._elsewhere(gateways):
            return
        login = saved_login.saved_at()
        if login is None or _refused(login):
            if not gateways:
                gateway.open_program(exe)
            if login is not None:
                say("IBKR refused the saved login the last time, so it isn't sent again: repeating a wrong one can "
                    "lock the account.")
            say("Log in at the IB Gateway window, with Paper Trading chosen.")
            return say(("To have that done for you from now on, run this once:  " if login is None else
                        "If the saved login is wrong, save it again:  ") + SAVE_COMMAND)
        if gateways:
            say("IB Gateway is open: waiting for it to connect...")
            give_up = time.monotonic() + PATIENCE_S
            while time.monotonic() < give_up:
                if self.connected():
                    self._reset()
                    return say("IB Gateway is connected.")
                time.sleep(1.0)
        self._log_in()

    def look(self, stop: Callable[[], bool] = lambda: False) -> None:
        """While the app runs: log in again once the Gateway has been gone for a while. A login under way is cut
        short when ``stop`` says so."""
        now = time.monotonic()
        self._settings = settings_now()                        # the port may have been changed in the dashboard since
        if self.connected():
            if self._logins:
                say("IB Gateway is connected again.")
            return self._reset()
        if self._next_at is None:
            self._next_at = now + GONE_S
        login = saved_login.saved_at()
        if login is None or _refused(login) or left_to_you(self._settings):
            return
        if self._logins and login != self._sent:                # saved again since the last one went out: its turn now
            self._logins, self._next_at = 0, now
        if self._logins >= MOST_LOGINS:
            return
        gateways = gateway.ports(gateway.find())
        if set(gateways) - self._seen:                          # just opened: someone may be logging in to it
            self._next_at = max(self._next_at, now + GONE_S)
        self._seen = set(gateways)
        if now < self._next_at or self._elsewhere(gateways):
            return
        say("IB Gateway has been gone for a while: logging in again.")
        self._log_in(stop)

    def _reset(self) -> None:
        self._logins, self._next_at, self._seen, self._told = 0, None, set(), set()
        REFUSED_LOGIN.unlink(missing_ok=True)

    def _log_in(self, stop: Callable[[], bool] = lambda: False) -> None:
        self._logins += 1
        self._sent = saved_login.saved_at() or 0
        exe = gateway.find()
        if gateway.ports(exe):
            # it stands at its login window, or at a message there that nobody answers (what the weekly login leaves
            # behind). A fresh one has neither, and its windows can be read, which one opened by hand doesn't allow
            say("IB Gateway is open but not logged in: closing it, to open it afresh.")
            gateway.close_waiting(exe)
        say("Opening IB Gateway and logging in to your paper account...")
        gateway.open_program(exe)
        report = gateway.run_login(exe, self._port, stop=stop)
        self._next_at = time.monotonic() + (GONE_S if report.outcome is Outcome.NO_WINDOW else AGAIN_S)
        self._seen = set(gateway.ports(exe))
        if stop():
            return
        for line in explain(report):
            say(line)
        if report.outcome is Outcome.REFUSED:
            REFUSED_LOGIN.parent.mkdir(parents=True, exist_ok=True)
            REFUSED_LOGIN.write_text(str(self._sent), encoding="utf-8")
        elif report.outcome is Outcome.CONNECTED:
            self._reset()


def _refused(login: int) -> bool:
    """Whether this saved login is the one IBKR refused last."""
    try:
        return REFUSED_LOGIN.read_text(encoding="utf-8").strip() == str(login)
    except (OSError, ValueError):
        return False


def explain(report: Report) -> List[str]:
    """What came of a login, and what is left to do, in plain words."""
    says = f" It says: {report.says}" if report.says else ""
    if report.outcome is Outcome.CONNECTED:
        return ["IB Gateway is connected."]
    if report.outcome is Outcome.NO_WINDOW:
        return ["IB Gateway hasn't shown a login window that can be filled in. Look at it: it may be waiting for you."]
    if report.outcome is Outcome.NOT_FILLED:
        return [f"No login was sent: {report.says}. Log in at the IB Gateway window yourself."]
    if report.outcome is Outcome.REFUSED:
        return [f"IBKR didn't take the login.{says}",
                "It isn't sent again, not by the next start either, so that the account isn't locked. Log in at the "
                f"IB Gateway window; if the saved login is wrong, save it again:  {SAVE_COMMAND}"]
    return [f"The login was sent, but IB Gateway isn't ready yet.{says}", "Look at its window: it may be waiting for you."]


# ---- the saved login ------------------------------------------------------------------------ #
def save_login() -> int:
    if not saved_login.supported():
        print("\n  Saving the login needs Windows.\n")
        return 1
    print("\n  Your PAPER login for IB Gateway: the button fills it in from now on."
          "\n  Use the paper username and its own password, not your live ones. Client Portal shows both under"
          "\n  Settings -> Paper Trading Account."
          "\n  Windows keeps them in its Credential Manager, encrypted for your Windows user. Any program you run"
          "\n  could still ask Windows for them, which is why the live login doesn't belong here.\n")
    try:
        username = input("  Paper username: ").strip()
        password = getpass.getpass("  Password (nothing shows while you type): ") if username else ""
        again = getpass.getpass("  The same password again: ") if password else ""
    except (EOFError, KeyboardInterrupt):
        username = password = again = ""
    if not (username and password):
        print("\n  Nothing was saved.\n")
        return 1
    if password != again or not password.isprintable():        # Delete, an arrow or Ctrl+V can end up in it unseen
        print("\n  Nothing was saved: the two weren't the same, or a key like Delete or Ctrl+V got into the password."
              "\n  Run it again and type it out both times.\n")
        return 1
    saved_login.save(saved_login.Login(username, password))
    print("\n  Saved. Take it out again any time with:  scripts\\start.py --forget-login\n")
    return 0


def forget_login() -> int:
    print("\n  The saved login is deleted.\n" if saved_login.forget() else "\n  No login was saved.\n")
    return 0


# ---- the app -------------------------------------------------------------------------------- #
def run_app(options: List[str], keeper: GatewayKeeper) -> int:
    """Run the app in this terminal until it quits, starting it again when it stops by itself."""
    command = [sys.executable, str(PROJECT_ROOT / "run.py"), *options]
    while True:
        # Ctrl+C reaches the app too, and its quit rules decide what happens: this window only waits for it
        before = signal.signal(signal.SIGINT, lambda *_: None)
        try:
            app = subprocess.Popen(command, cwd=str(PROJECT_ROOT), env=STARTED_WITH)
            code = _wait(app, keeper)
        finally:
            signal.signal(signal.SIGINT, before)
        if code == QUIT or code in CTRL_C:
            say("AutoTradeBot has quit. IB Gateway stays open.")
            return 0
        if code == REFUSED:
            say("AutoTradeBot refused to start: see the message above.")
            return REFUSED
        say(f"AutoTradeBot stopped unexpectedly (exit code {code}). It starts again in {RESTART_S:g} seconds; close "
            "this window to stop that.")
        time.sleep(RESTART_S)
        if "--no-browser" not in options:                      # the dashboard that is open reconnects by itself
            options = [*options, "--no-browser"]
            command.append("--no-browser")


def _wait(app: subprocess.Popen, keeper: GatewayKeeper) -> int:
    while True:
        try:
            return app.wait(timeout=LOOK_S)
        except subprocess.TimeoutExpired:
            pass
        try:
            keeper.look(stop=lambda: app.poll() is not None)
        except Exception as e:  # noqa: BLE001 - looking after the Gateway must never stop looking after the app
            say(f"IB Gateway couldn't be looked at: {type(e).__name__}")


def _already_running(s: Settings) -> int:
    say("AutoTradeBot is already running in another window.")
    if port_is_open(s.secrets.web_host, s.secrets.web_port):
        webbrowser.open(f"http://{s.secrets.web_host}:{s.secrets.web_port}/")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="start.py", description="Open IB Gateway, log it in to paper, run AutoTradeBot. "
                                 "Any other option is passed on to run.py.")
    ap.add_argument("--save-login", action="store_true", help="type your paper login once; Windows keeps it")
    ap.add_argument("--forget-login", action="store_true", help="delete the saved login")
    args, options = ap.parse_known_args(argv)
    if args.save_login:
        return save_login()
    if args.forget_login:
        return forget_login()
    s = get_settings()
    with only_one(BUTTON_LOCK) as mine:
        if not mine or is_held(LOCK_PATH):
            return _already_running(s)
        keeper = GatewayKeeper(s)
        try:
            try:
                keeper.bring_up()
            except Exception as e:  # noqa: BLE001 - the app is started all the same
                say(f"IB Gateway couldn't be opened for you: {type(e).__name__}. Open it and log in yourself.")
            say("Starting AutoTradeBot...")
            return run_app(options, keeper)
        except KeyboardInterrupt:
            say("Stopped.")
            return 0
