"""The start button: IB Gateway opened and logged in to paper, the app started and kept running, one copy at a time.

The Gateway, its windows and the app are stand-ins here: no Java, no login and no engine is involved."""

from __future__ import annotations

import json
import subprocess
import sys
import time
import types
import uuid

import pytest

from autotradebot.config import get_settings
from autotradebot.startup import gateway, launcher, saved_login
from autotradebot.startup.gateway import Outcome, Report
from autotradebot.startup.java_windows import Control, JavaWindow
from autotradebot.startup.saved_login import Login
from autotradebot.util.file_lock import is_held, only_one

LOGIN = Login("madeup123", "not-a-real-one")
ON, FIELD = frozenset({"enabled", "showing"}), frozenset({"enabled", "showing", "editable"})


# ---- one copy at a time --------------------------------------------------------------------- #
def test_only_one_program_holds_a_lock(tmp_path):
    lock = tmp_path / "deep" / "one.lock"
    assert not is_held(lock)                                                  # nobody ever had it
    with only_one(lock) as mine:
        assert mine and is_held(lock)
        with only_one(lock) as also_mine:
            assert not also_mine
        assert is_held(lock)                                                  # the one refused didn't free it
    assert not is_held(lock)


def test_a_lock_goes_with_the_program_that_held_it(tmp_path):
    lock = tmp_path / "one.lock"
    code = ("import sys, time; from pathlib import Path; from autotradebot.util.file_lock import only_one\n"
            "with only_one(Path(sys.argv[1])) as mine: print(mine, flush=True); time.sleep(60)")
    other = subprocess.Popen([sys.executable, "-c", code, str(lock)], stdout=subprocess.PIPE, text=True,
                             cwd=str(launcher.PROJECT_ROOT))
    try:
        assert other.stdout.readline().strip() == "True"
        assert is_held(lock)
    finally:
        other.kill()                                                          # no goodbye, as in a power cut
        other.wait()
    give_up = time.monotonic() + 20                                           # a virtual environment's python.exe is
    while is_held(lock) and time.monotonic() < give_up:                       # a stub: the real one ends just after it
        time.sleep(0.05)
    assert not is_held(lock)


# ---- the login window ----------------------------------------------------------------------- #
class Gateway:
    """IB Gateway as far as the login goes: its windows, what was typed and pressed, and its API port."""

    def __init__(self, right=LOGIN.password, paper=False, notice="first", extra_field=False, fixed_to_live=False):
        self.right, self.paper, self.notice, self.extra_field = right, paper, notice, extra_field
        self.fixed_to_live = fixed_to_live
        self.typed, self.pressed, self.clock = {}, [], 0.0
        self.port_open, self.dialog, self.logged_in = False, None, False

    # -- the desk's side
    def windows(self):
        out = [] if self.logged_in else [Window(self, "IBKR Gateway", self._login_controls)]
        return out + ([Window(self, *self.dialog)] if self.dialog else [])

    def wait(self, seconds):
        self.clock += seconds

    def connected(self):
        return self.port_open

    def log_in(self, login=LOGIN, **limits):
        return gateway.log_in(self.windows, self.wait, self.connected, login, now=lambda: self.clock, **limits)

    # -- the program's side
    def _login_controls(self):
        filled = self.typed.get("text") and self.typed.get("password text")
        controls = [Control("label", "Trading Mode", ON),
                    Control("toggle button", "FIX CTCI", ON), Control("toggle button", "IB API", ON | {"checked"}),
                    Control("toggle button", "Live Trading", ON if self.paper else ON | {"checked"}),
                    Control("toggle button", "Paper Trading", ON | {"checked"} if self.paper else ON),
                    Control("text", "a remembered name", FIELD), Control("password text", "", FIELD),
                    Control("push button", "Paper Log In" if self.paper else "Log In",
                            ON if filled else frozenset({"showing"}))]
        return controls + ([Control("text", "", FIELD)] if self.extra_field else [])

    def press(self, control):
        self.pressed.append(control.name)
        if control.name == "Paper Trading":
            self.paper = not self.fixed_to_live
        elif control.name in ("Paper Log In", "Log In"):
            self._answer()
        elif control.name == "I understand and accept":
            self.dialog, self.port_open = None, True
        return True

    def _answer(self):
        if self.typed["password text"] != self.right:
            self.dialog = ("Login failed", lambda: [Control("label", f"Unknown password for {self.typed['text']}", ON)])
        elif self.notice == "another session":
            self.dialog = ("Existing session detected",
                           lambda: [Control("label", f"{self.typed['text'].upper()} (DU1234567) is logged in", ON)])
        else:
            self.logged_in, self.port_open = True, self.notice != "first"
            if self.notice != "none":
                self.dialog = ("Warning", lambda: [
                    Control("label", "<html>This is <b>not a brokerage account</b></html>", ON),
                    Control("push button", "I understand and accept", ON)])


class Window(JavaWindow):
    def __init__(self, program, title, controls):
        super().__init__(types.SimpleNamespace(_text=lambda ref: ""), title, (0, 0))
        self._program, self._controls = program, controls

    def controls(self):
        return self._controls()

    def fill(self, control, text):
        self._program.typed[control.role] = text
        return True

    def press(self, control):
        return self._program.press(control)


def test_the_login_is_filled_in_on_paper_and_the_notice_accepted():
    for notice in ("first", "after the port is open"):
        program = Gateway(notice=notice)
        assert program.log_in() == Report(Outcome.CONNECTED)
        assert program.typed == {"text": "madeup123", "password text": "not-a-real-one"}
        # the window stood on Live Trading: it is switched before anything is typed or sent
        assert program.pressed == ["Paper Trading", "Paper Log In", "I understand and accept"], notice
    program = Gateway(paper=True, notice="none")                              # nothing to accept
    assert program.log_in().outcome is Outcome.CONNECTED
    assert program.pressed == ["Paper Log In"]


def test_a_window_that_is_not_as_expected_gets_no_login():
    program = Gateway(fixed_to_live=True)
    assert program.log_in() == Report(Outcome.NOT_FILLED, "the login window doesn't switch to Paper Trading")
    assert program.typed == {} and program.pressed == ["Paper Trading"]       # never the live login
    program = Gateway(extra_field=True)
    assert program.log_in().outcome is Outcome.NOT_FILLED
    assert program.typed == {}
    program = Gateway()
    program.windows = lambda: []
    assert program.log_in(window_s=20) == Report(Outcome.NO_WINDOW)
    assert program.clock == pytest.approx(20, abs=1)


def test_a_refused_login_is_sent_once_and_quoted_without_the_username():
    program = Gateway(right="something else")
    report = program.log_in()
    assert report == Report(Outcome.REFUSED, "Login failed: Unknown password for (your username)")
    assert program.pressed.count("Paper Log In") == 1


def test_a_window_the_button_doesnt_know_is_left_to_the_owner():
    program = Gateway(notice="another session")
    report = program.log_in(ready_s=30)
    assert report == Report(Outcome.WAITING,
                            "Existing session detected: (your username) ((your account)) is logged in")
    assert program.pressed == ["Paper Trading", "Paper Log In"]               # nothing in the dialog
    assert program.clock < 40


def test_what_is_typed_in_a_field_is_never_part_of_a_message():
    window = next(iter(Gateway(paper=True).windows()))
    assert window.words() == "Trading Mode"                                   # not "a remembered name"
    assert "madeup" not in repr(LOGIN) and "real" not in repr(LOGIN)


def test_a_helper_that_ends_without_a_word_reads_as_a_login_without_an_answer(monkeypatch, tmp_path):
    def answers(stdout="", error=None):
        def run(command, **_):
            assert LOGIN.password not in " ".join(command)
            if error:
                raise error
            return types.SimpleNamespace(stdout=stdout)
        monkeypatch.setattr(gateway.subprocess, "run", run)
        return gateway.run_login(tmp_path / "ibgateway.exe", 4002)

    assert answers('{"outcome": "refused", "says": "Login failed"}\n') == Report(Outcome.REFUSED, "Login failed")
    for report in (answers(""), answers("{half"), answers(error=subprocess.TimeoutExpired("python", 240))):
        assert report.outcome is Outcome.WAITING


def test_the_newest_gateway_is_used(monkeypatch, tmp_path):
    monkeypatch.delenv("IB_GATEWAY_EXE", raising=False)
    monkeypatch.setattr(gateway, "HOMES", [tmp_path, tmp_path / "missing"])
    assert gateway.find() is None
    for version in ("990", "1050", "1037"):
        (tmp_path / version).mkdir()
        (tmp_path / version / "ibgateway.exe").touch()
    assert gateway.find().parent.name == "1050"
    monkeypatch.setenv("IB_GATEWAY_EXE", str(tmp_path / "1037" / "ibgateway.exe"))
    assert gateway.find().parent.name == "1037"
    monkeypatch.setenv("IB_GATEWAY_EXE", str(tmp_path / "nowhere.exe"))
    assert gateway.find() is None


def test_a_gateway_is_asked_to_close_before_it_is_ended(monkeypatch, tmp_path):
    asked, clock = [], [0.0]
    monkeypatch.setattr(gateway.subprocess, "run", lambda command, **_: asked.append(command[1:]))
    monkeypatch.setattr(gateway.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(gateway.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    for stubborn, commands in ((False, [["/im", "ibgateway.exe"]]),
                               (True, [["/im", "ibgateway.exe"], ["/f", "/im", "ibgateway.exe"]])):
        asked.clear()
        monkeypatch.setattr(gateway, "is_running", lambda exe: stubborn and len(asked) < 2)
        gateway.close_program(tmp_path / "ibgateway.exe")
        assert asked == commands


@pytest.mark.skipif(not saved_login.supported(), reason="Windows keeps the login")
def test_windows_keeps_the_login_until_it_is_forgotten():
    name = f"AutoTradeBot test {uuid.uuid4()}"                                # never the real entry
    try:
        assert saved_login.load(name) is None
        saved_login.save(Login("madeup123", "pâss wörd €1"), name)
        assert saved_login.load(name) == ("madeup123", "pâss wörd €1")
        saved_login.save(Login("other", "x"), name)                           # saving again replaces it
        assert saved_login.load(name) == ("other", "x")
    finally:
        assert saved_login.forget(name)
    assert saved_login.load(name) is None and not saved_login.forget(name)


# ---- the button ----------------------------------------------------------------------------- #
@pytest.fixture
def button(monkeypatch, tmp_path):
    """The launcher with the Gateway, the saved login, the clock and the app replaced."""
    b = types.SimpleNamespace(said=[], opened=0, closed=0, logins=[], up=False, live_up=False, running=False, now=0.0,
                              report=Report(Outcome.CONNECTED), saved=LOGIN)

    def run_login(exe, port):
        b.logins.append(b.now / 60.0)
        b.up = b.up or b.report.outcome is Outcome.CONNECTED
        return b.report

    def open_program(exe):
        b.opened, b.running = b.opened + 1, True

    def close_program(exe):
        b.closed, b.running = b.closed + 1, False

    def watch(first, last):
        """Look at the Gateway once a minute."""
        for minute in range(first, last):
            b.now = minute * 60.0
            b.keeper.look()

    b.watch = watch
    monkeypatch.setattr(launcher, "say", b.said.append)
    monkeypatch.setattr(launcher, "port_is_open", lambda host, port: b.live_up if port == 4001 else b.up)
    monkeypatch.setattr(launcher.time, "sleep", lambda s: setattr(b, "now", b.now + s))
    monkeypatch.setattr(launcher, "RUNTIME_PATH", tmp_path / "runtime.json")
    monkeypatch.setattr(launcher.time, "monotonic", lambda: b.now)
    monkeypatch.setattr(gateway, "find", lambda: tmp_path / "ibgateway.exe")
    monkeypatch.setattr(gateway, "is_running", lambda exe: b.running)
    monkeypatch.setattr(gateway, "open_program", open_program)
    monkeypatch.setattr(gateway, "close_program", close_program)
    monkeypatch.setattr(gateway, "run_login", run_login)
    monkeypatch.setattr(launcher.java_windows, "supported", lambda java_bin: True)
    monkeypatch.setattr(saved_login, "load", lambda: b.saved)
    b.settings = get_settings().model_copy(deep=True)
    b.keeper = launcher.GatewayKeeper(b.settings)
    b.runtime = tmp_path / "runtime.json"
    return b


def test_the_button_opens_the_gateway_and_logs_in(button):
    button.keeper.bring_up()
    assert (button.opened, button.closed, len(button.logins)) == (1, 0, 1)
    assert button.said[-1] == "IB Gateway is connected."
    button.said.clear()
    button.keeper.bring_up()                                                  # it is there already
    assert button.opened == 1 and button.said == ["IB Gateway is already connected."]


def test_a_gateway_that_isnt_logged_in_is_opened_afresh(button, monkeypatch):
    button.running = True                                                     # opened by hand: it can't be read
    button.keeper.bring_up()
    assert (button.closed, button.opened, len(button.logins)) == (1, 1, 1)
    assert button.logins[0] * 60 >= launcher.PATIENCE_S                       # after the owner's own login had its time
    button.up = False
    monkeypatch.setattr(launcher.time, "sleep", lambda s: setattr(button, "up", True))
    button.keeper.bring_up()                                                  # they were just logging in
    assert (button.closed, button.opened, len(button.logins)) == (1, 1, 1)
    # one that is logged in to live is never closed, nor opened beside
    button.up, button.live_up = False, True
    monkeypatch.setattr(launcher.time, "sleep", lambda s: setattr(button, "now", button.now + s))
    button.keeper.bring_up()
    assert (button.closed, button.opened, len(button.logins)) == (1, 1, 1)
    assert "live account" in button.said[-1]


def test_without_a_saved_login_the_window_is_left_to_the_owner(button):
    button.saved = None
    button.keeper.bring_up()
    assert button.opened == 1 and button.logins == []
    assert "--save-login" in button.said[-1]
    button.now = 10_000
    button.keeper.look()                                                      # ...and later on too
    assert button.logins == []


def test_the_button_only_ever_logs_in_to_paper(button, monkeypatch):
    assert launcher.left_to_you(button.settings) == ""
    button.runtime.write_text(json.dumps({"mode": "live"}), encoding="utf-8")
    assert launcher.left_to_you(button.settings) == ""                        # Live isn't allowed: it starts in Paper
    button.settings.config.account.allow_live_mode = True
    assert "Live" in launcher.left_to_you(button.settings)
    button.keeper.bring_up()
    button.now = 10_000
    button.keeper.look()
    assert button.opened == 0 and button.logins == []
    button.runtime.write_text("[half a file", encoding="utf-8")
    assert launcher.left_to_you(button.settings) == ""

    for name, value, why in (("ibkr_host", "192.168.1.20", "another computer"), ("ibkr_paper_port", 7497, "TWS")):
        s = button.settings.model_copy(update={"secrets": button.settings.secrets.model_copy(update={name: value})})
        assert why in launcher.left_to_you(s), name
    monkeypatch.setattr(launcher.java_windows, "supported", lambda java_bin: False)
    assert "can't be filled in" in launcher.left_to_you(button.settings)
    monkeypatch.setattr(gateway, "find", lambda: None)
    assert "IB_GATEWAY_EXE" in launcher.left_to_you(button.settings)


def test_the_weekly_login_waits_for_the_nightly_restart(button):
    button.running = True                                                     # it stands at IBKR's refusal
    button.watch(0, 3)
    assert button.logins == []                                                # the restart takes a minute or two
    button.watch(3, 30)
    assert button.logins == [3.0] and (button.closed, button.opened) == (1, 1)
    assert button.said[-1] == "IB Gateway is connected."


def test_a_refused_login_is_never_repeated_in_the_same_outage(button):
    button.report = Report(Outcome.REFUSED, "Login failed")
    button.watch(0, 3000)
    assert button.logins == [3.0]
    button.up = True                                                          # the owner logged in
    button.keeper.look()
    assert button.said[-1] == "IB Gateway is connected again."
    button.up = False                                                         # a new outage
    button.watch(3000, 6000)
    assert button.logins == [3.0, 3003.0]


def test_a_login_without_an_answer_is_sent_three_times_at_most(button):
    for outcome in (Outcome.WAITING, Outcome.NO_WINDOW, Outcome.NOT_FILLED):
        button.report = Report(outcome)
        button.keeper = launcher.GatewayKeeper(button.settings)
        button.logins.clear()
        button.watch(0, 3000)
        assert button.logins == [3.0, 63.0, 123.0], outcome                   # an hour apart


class App:
    """The app as a program: it ends with the codes given, one after the other."""

    def __init__(self, monkeypatch, codes):
        self.codes, self.commands, self.naps = list(codes), [], []            # naps: the waits before a new start
        monkeypatch.setattr(launcher.subprocess, "Popen", self.start)
        monkeypatch.setattr(launcher.time, "sleep", self.naps.append)

    def start(self, command, **_):
        self.commands.append(command[2:])
        return self

    def wait(self, timeout):
        code = self.codes.pop(0)
        if code is None:
            raise subprocess.TimeoutExpired("run.py", timeout)
        return code


def test_the_app_is_started_again_after_a_crash_and_not_after_a_quit(button, monkeypatch):
    app = App(monkeypatch, [None, 1, None, 3, 0])
    assert launcher.run_app(["--port", "9000"], button.keeper) == 0
    assert app.commands == [["--port", "9000"], ["--port", "9000", "--no-browser"], ["--port", "9000", "--no-browser"]]
    assert app.naps == [30.0, 30.0]
    assert sum("stopped unexpectedly" in line for line in button.said) == 2
    for code in (0xC000013A, -2, 130):                                        # Ctrl+C while it was still starting
        app = App(monkeypatch, [code])
        assert launcher.run_app([], button.keeper) == 0 and app.naps == []
    app = App(monkeypatch, [2])                                               # refused: starting again won't help
    assert launcher.run_app([], button.keeper) == 2 and app.naps == []


def test_trouble_with_the_gateway_never_stops_the_app(button, monkeypatch):
    app = App(monkeypatch, [None, None, 0])
    monkeypatch.setattr(button.keeper, "look", lambda: 1 / 0)
    assert launcher.run_app([], button.keeper) == 0
    assert len(app.commands) == 1 and sum("ZeroDivisionError" in line for line in button.said) == 2


def test_a_second_click_starts_nothing(button, monkeypatch, tmp_path):
    app, shown = App(monkeypatch, [0, 0]), []
    monkeypatch.setattr(launcher, "BUTTON_LOCK", tmp_path / "start.lock")
    monkeypatch.setattr(launcher, "LOCK_PATH", tmp_path / "app.lock")
    monkeypatch.setattr(launcher.webbrowser, "open", shown.append)
    for lock in (launcher.BUTTON_LOCK, launcher.LOCK_PATH):                   # the button at work; the app by hand
        with only_one(lock):
            assert launcher.main([]) == 0
    assert app.commands == [] and button.logins == [] and shown == []         # its dashboard isn't up yet
    button.up = True
    with only_one(launcher.LOCK_PATH):
        assert launcher.main([]) == 0
    assert shown == ["http://127.0.0.1:8787/"]
    assert launcher.main(["--no-browser"]) == 0                               # nobody has it: everything starts
    assert app.commands == [["--no-browser"]]


def test_the_login_is_typed_by_the_owner_and_saved_whole(button, monkeypatch, capsys):
    saved = []
    monkeypatch.setattr(saved_login, "supported", lambda: True)
    monkeypatch.setattr(saved_login, "save", saved.append)
    typed = {"username": "madeup123 ", "password": "not-a-real-one"}
    monkeypatch.setattr("builtins.input", lambda prompt: typed["username"])
    monkeypatch.setattr(launcher.getpass, "getpass", lambda prompt: typed["password"])
    assert launcher.main(["--save-login"]) == 0
    assert saved == [("madeup123", "not-a-real-one")]
    out = capsys.readouterr().out
    assert "PAPER" in out and "not-a-real-one" not in out
    typed["password"] = ""                                                    # Enter: changed their mind
    assert launcher.main(["--save-login"]) == 1 and len(saved) == 1
    assert button.opened == 0
