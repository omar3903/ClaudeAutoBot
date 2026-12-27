"""The start button: IB Gateway opened and logged in to paper, the app started and kept running, one copy at a time.

The Gateway, its windows and the app are stand-ins here: no Java, no login and no engine is involved."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import types
import uuid

import pytest

from autotradebot.config import get_settings
from autotradebot.startup import gateway, java_windows, launcher, saved_login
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

    account = "DU1234567"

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
                           lambda: [Control("label", f"{self.typed['text'].upper()} ({self.account}) is logged in", ON)])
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
    for account in ("DU1234567", "DUT123456", "U1234567", "F1234567"):         # every form an account number has
        program = Gateway(notice="another session")
        program.account = account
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
    real, started = subprocess.Popen, []

    def answers(code, **limits):
        def start(command, **options):
            assert LOGIN.password not in " ".join(command)
            started.append(real([sys.executable, "-c", code], **options))
            return started[-1]
        monkeypatch.setattr(gateway.subprocess, "Popen", start)
        report = gateway.run_login(tmp_path / "ibgateway.exe", 4002, **limits)
        assert started[-1].poll() is not None                                 # whatever became of it, it is gone
        return report

    assert answers("print('{\"outcome\": \"refused\", \"says\": \"Login failed\"}')") == (Outcome.REFUSED, "Login failed")
    for report in (answers("pass"), answers("print('{half')")):
        assert report == (Outcome.WAITING, "the login helper stopped unexpectedly")
    hangs = "import time; time.sleep(60)"
    assert answers(hangs, window_s=-59.5, ready_s=0) == (Outcome.WAITING, "the login window stopped answering")
    assert answers(hangs, stop=lambda: True).says == "the login was cut short"

    def ctrl_c():
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        answers(hangs, stop=ctrl_c)
    assert started[-1].poll() is not None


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


class Windows:
    """The computer's lists of programs and ports, as Windows' own commands print them."""

    def __init__(self, gateways, stubborn=()):
        self.gateways, self.stubborn, self.ended = dict(gateways), stubborn, []

    def ask(self, command, *options, check=True):
        if command == "tasklist":
            return "\r\n".join(f'"ibgateway.exe","{pid}","Console","1","300,000 K"' for pid in self.gateways) or (
                "INFO: No tasks are running which match the specified criteria.")
        if command == "netstat":
            rows = ["", "Active Connections", "", "  Proto  Local Address    Foreign Address    State    PID",
                    "  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1444",
                    "  UDP    0.0.0.0:5353           *:*                                    12"]
            for pid, port in self.gateways.items():
                rows.append(f"  TCP    127.0.0.1:50{pid}        203.0.113.5:4000       ESTABLISHED     {pid}")
                if port:                                       # the state's name is in Windows' own language
                    rows += [f"  TCP    0.0.0.0:{port}           0.0.0.0:0              ABH\ufffdREN         {pid}",
                             f"  TCP    [::]:{port}              [::]:0                 ABH\ufffdREN         {pid}"]
            return "\r\n".join(rows)
        assert command == "taskkill"
        self.ended.append(options)
        if "/f" in options or int(options[-1]) not in self.stubborn:
            self.gateways.pop(int(options[-1]), None)
        return ""


@pytest.mark.skipif(sys.platform != "win32", reason="asks Windows")
def test_a_gateway_that_is_logged_in_is_never_closed(monkeypatch, tmp_path):
    clock = [0.0]
    monkeypatch.setattr(gateway.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(gateway.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    exe = tmp_path / "ibgateway.exe"
    for stubborn, ended in (((), [("/pid", "12")]), ((12,), [("/pid", "12"), ("/f", "/pid", "12")])):
        pc = Windows({11: 4001, 12: None, 13: 4055}, stubborn)               # live, at its login window, another bot's
        monkeypatch.setattr(gateway, "_ask", pc.ask)
        assert gateway.ports(exe) == {11: {4001}, 12: set(), 13: {4055}}
        gateway.close_waiting(exe)
        assert pc.ended == ended and set(pc.gateways) == {11, 13}
    monkeypatch.setattr(gateway, "_ask", Windows({}).ask)
    assert gateway.ports(exe) == {}
    # one that was logged in while it was being asked to close isn't ended after all
    pc = Windows({12: None}, stubborn=(12,))
    monkeypatch.setattr(gateway, "_ask", pc.ask)
    monkeypatch.setattr(gateway.time, "sleep", lambda s: (clock.__setitem__(0, clock[0] + s),
                                                          pc.gateways.__setitem__(12, 4002)))
    gateway.close_waiting(exe)
    assert pc.ended == [("/pid", "12")] and set(pc.gateways) == {12}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_windows_that_cant_be_read_any_more_are_greeted_again(monkeypatch):
    """Any other Java program that ends takes the bridge's sight of the Gateway with it: a refusal would go unseen."""
    clock, hellos, readable = [0.0], [], [True]
    monkeypatch.setattr(java_windows.time, "monotonic", lambda: clock[0])

    def hello():
        hellos.append(clock[0])
        readable[0] = True

    shown = [7]
    desk = java_windows.JavaDesk.__new__(java_windows.JavaDesk)
    desk._held, desk._settle_s = [], 1.5
    desk._user32 = types.SimpleNamespace(IsWindowVisible=lambda h: True, GetWindowTextW=lambda h, title, n: 0,
                                         EnumWindows=lambda look, _: [look(h, 0) for h in shown])
    desk._bridge = types.SimpleNamespace(Windows_run=hello, releaseJavaObject=lambda *ref: None,
                                         isJavaWindow=lambda h: readable[0],
                                         getAccessibleContextFromHWND=lambda h, vm, ref: True)
    desk._runs = lambda h: "C:/Jts/ibgateway.exe"
    desk.wait = lambda s: clock.__setitem__(0, clock[0] + s)

    def look(seconds):
        counts = []
        for _ in range(int(seconds * 2)):
            desk.wait(0.5)
            counts.append(len(desk.windows(gateway.Path("C:/Jts/ibgateway.exe"))))
        return counts

    desk._greet()
    assert look(30) == [1] * 60 and len(hellos) == 1
    readable[0] = False
    counts = look(10)
    assert len(hellos) == 2 and counts[-1] == 1 and counts.count(0) <= 11     # back within six seconds
    shown.clear()
    look(30)
    assert len(hellos) == 2                                                   # nobody there to greet


def test_the_gateways_own_log_of_what_is_typed_stays_off():
    env = java_windows.environment({"JAVA_ACCESSBRIDGE_LOGDIR": "C:/logs", "JAVA_TOOL_OPTIONS": "-Xmx2g", "OTHER": "1"})
    assert set(env) == {"JAVA_TOOL_OPTIONS", "OTHER"} and env["JAVA_TOOL_OPTIONS"].startswith("-Xmx2g -Djavax")


@pytest.mark.skipif(not saved_login.supported(), reason="Windows keeps the login")
def test_windows_keeps_the_login_until_it_is_forgotten():
    name = f"AutoTradeBot test {uuid.uuid4()}"                                # never the real entry
    try:
        assert saved_login.load(name) is None
        saved_login.save(Login("madeup123", "pâss wörd €1"), name)
        assert saved_login.load(name) == ("madeup123", "pâss wörd €1")
        first = saved_login.saved_at(name)
        time.sleep(0.05)
        saved_login.save(Login("other", "x"), name)                           # saving again replaces it
        assert saved_login.load(name) == ("other", "x")
        assert saved_login.saved_at(name) > first                             # ...and can be told from the one before
    finally:
        assert saved_login.forget(name)
    assert saved_login.load(name) is None and saved_login.saved_at(name) is None and not saved_login.forget(name)


# ---- the button ----------------------------------------------------------------------------- #
@pytest.fixture
def button(monkeypatch, tmp_path):
    """The launcher with the Gateway, the saved login, the clock and the app replaced."""
    b = types.SimpleNamespace(said=[], opened=0, closed=0, logins=[], ports=[], up=False, others={}, waiting=set(),
                              now=0.0, report=Report(Outcome.CONNECTED), saved=1)   # waiting: open, not logged in

    def run_login(exe, port, stop):
        b.logins.append(b.now / 60.0)
        b.ports.append(port)
        b.up = b.up or b.report.outcome is Outcome.CONNECTED
        return b.report

    def open_program(exe):
        b.opened += 1
        b.waiting.add(100 + b.opened)

    def close_waiting(exe):
        b.closed += 1
        b.waiting.clear()

    def watch(first, last):
        """Look at the Gateway once a minute."""
        for minute in range(first, last):
            b.now = minute * 60.0
            b.keeper.look()

    b.watch = watch
    monkeypatch.setattr(launcher, "say", b.said.append)
    monkeypatch.setattr(launcher, "port_is_open", lambda host, port: b.up)
    monkeypatch.setattr(launcher.time, "sleep", lambda s: setattr(b, "now", b.now + s))
    monkeypatch.setattr(launcher, "RUNTIME_PATH", tmp_path / "runtime.json")
    monkeypatch.setattr(launcher, "REFUSED_LOGIN", tmp_path / "refused-login")
    monkeypatch.setattr(launcher, "settings_now", lambda: b.settings)
    monkeypatch.setattr(launcher.time, "monotonic", lambda: b.now)
    monkeypatch.setattr(gateway, "find", lambda: tmp_path / "ibgateway.exe")
    monkeypatch.setattr(gateway, "ports", lambda exe: {**{pid: set() for pid in b.waiting}, **b.others})
    monkeypatch.setattr(gateway, "open_program", open_program)
    monkeypatch.setattr(gateway, "close_waiting", close_waiting)
    monkeypatch.setattr(gateway, "run_login", run_login)
    monkeypatch.setattr(launcher.java_windows, "supported", lambda java_bin: True)
    monkeypatch.setattr(saved_login, "saved_at", lambda: b.saved)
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
    button.waiting = {1}                                                      # opened by hand: it can't be read
    button.keeper.bring_up()
    assert (button.closed, button.opened, len(button.logins)) == (1, 1, 1)
    assert button.logins[0] * 60 >= launcher.PATIENCE_S                       # after the owner's own login had its time
    button.up = False
    monkeypatch.setattr(launcher.time, "sleep", lambda s: setattr(button, "up", True))
    button.keeper.bring_up()                                                  # they were just logging in
    assert (button.closed, button.opened, len(button.logins)) == (1, 1, 1)


@pytest.mark.parametrize("port", [4001, 7496, 4055])
def test_beside_a_gateway_that_is_logged_in_elsewhere_none_is_closed_or_opened(button, port):
    """The live account, on whichever port, or a paper one that another program uses."""
    button.waiting, button.others = {1}, {2: {port}}
    button.keeper.bring_up()
    assert f"logged in on port {port}, not on your paper port 4002" in button.said[-1]
    button.watch(0, 300)
    assert (button.closed, button.opened, button.logins) == (0, 0, [])
    assert len(button.said) == 1                                              # said once, not at every look
    button.others = {}                                                        # closed: hours of waiting used up nothing
    button.watch(300, 310)
    assert (button.closed, button.opened, button.logins) == (1, 1, [300.0])


def test_a_gateway_someone_is_logging_in_to_is_left_alone(button):
    button.watch(0, 2)
    button.waiting = {7}                                                      # opened by hand just before the 3 minutes
    button.watch(2, 5)
    assert button.closed == 0 and button.logins == []
    button.up = True                                                          # they are in
    button.watch(5, 10)
    assert button.closed == 0 and button.logins == []
    button.up, button.waiting = False, {8}
    button.watch(10, 30)
    assert button.closed == 1 and button.logins == [13.0]                     # nobody was: three minutes, then it goes


def test_a_port_changed_in_the_dashboard_is_the_one_looked_after(button):
    changed = button.settings.secrets.model_copy(update={"ibkr_paper_port": 4012})
    button.settings = button.settings.model_copy(update={"secrets": changed})
    button.watch(0, 5)
    assert button.ports == [4012]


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
    button.waiting = {1}                                                      # it stands at IBKR's refusal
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


def test_a_refused_login_isnt_sent_by_the_next_start_either(button):
    button.report = Report(Outcome.REFUSED, "Login failed")
    button.keeper.bring_up()
    for start in range(3):                                                    # clicked again, or Windows started it
        if start < 2:
            button.waiting.clear()
        button.keeper = launcher.GatewayKeeper(button.settings)
        button.said.clear()
        button.keeper.bring_up()
        button.watch(10 * start, 10 * start + 10)
        assert "refused the saved login the last time" in button.said[0] and "--save-login" in button.said[-1]
    assert len(button.logins) == 1 and button.opened == 3                     # its window is there for the owner
    button.saved, button.report = 2, Report(Outcome.CONNECTED)                # another one saved: it has its turn
    button.watch(30, 40)
    assert len(button.logins) == 2 and button.said[-1] == "IB Gateway is connected."
    assert not launcher.REFUSED_LOGIN.exists()


def test_a_login_saved_again_is_tried_without_waiting_for_the_hour(button):
    button.report = Report(Outcome.REFUSED, "Login failed")
    button.watch(0, 10)
    button.saved, button.report = 2, Report(Outcome.CONNECTED)
    button.watch(10, 12)
    assert button.logins == [3.0, 10.0]


def test_a_login_without_an_answer_is_sent_three_times_at_most(button):
    for outcome, at in ((Outcome.WAITING, [3.0, 63.0, 123.0]), (Outcome.NOT_FILLED, [3.0, 63.0, 123.0]),
                        (Outcome.NO_WINDOW, [3.0, 6.0, 9.0])):                # nothing was sent: no need for an hour
        button.report = Report(outcome)
        button.keeper = launcher.GatewayKeeper(button.settings)
        button.logins.clear()
        button.watch(0, 3000)
        assert button.logins == at, outcome


class App:
    """The app as a program: it ends with the codes given, one after the other."""

    def __init__(self, monkeypatch, codes):
        self.codes, self.commands, self.naps = list(codes), [], []            # naps: the waits before a new start
        self.environments = []
        monkeypatch.setattr(launcher.subprocess, "Popen", self.start)
        monkeypatch.setattr(launcher.time, "sleep", self.naps.append)

    def start(self, command, env=None, **_):
        self.commands.append(command[2:])
        self.environments.append(env)
        return self

    def poll(self):
        return self.codes[0]                                                  # None: still running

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
    assert app.environments == [launcher.STARTED_WITH] * 3                    # never this window's own reading of .env
    assert sum("stopped unexpectedly" in line for line in button.said) == 2
    for code in (0xC000013A, -2, 130):                                        # Ctrl+C while it was still starting
        app = App(monkeypatch, [code])
        assert launcher.run_app([], button.keeper) == 0 and app.naps == []
    app = App(monkeypatch, [2])                                               # refused: starting again won't help
    assert launcher.run_app([], button.keeper) == 2 and app.naps == []


def test_trouble_with_the_gateway_never_stops_the_app(button, monkeypatch):
    app = App(monkeypatch, [None, None, 0])
    monkeypatch.setattr(button.keeper, "look", lambda stop: 1 / 0)
    assert launcher.run_app([], button.keeper) == 0
    assert len(app.commands) == 1 and sum("ZeroDivisionError" in line for line in button.said) == 2


def test_a_login_under_way_ends_with_the_app(button, monkeypatch):
    app, stops = App(monkeypatch, [None, None, 1, 0]), []

    def run_login(exe, port, stop):
        stops.append(stop())
        app.codes.pop(0)                                                      # ...and now the app has crashed
        stops.append(stop())
        return Report(Outcome.WAITING, "the login was cut short")

    monkeypatch.setattr(gateway, "run_login", run_login)
    monkeypatch.setattr(launcher, "GONE_S", 0.0)
    button.said.clear()
    assert launcher.run_app([], button.keeper) == 0
    assert stops == [False, True] and len(app.commands) == 2                  # started again, without waiting for it
    assert not any("cut short" in line for line in button.said)


def test_a_gateway_that_cant_be_opened_doesnt_stop_the_app(button, monkeypatch, tmp_path):
    app = App(monkeypatch, [0])
    monkeypatch.setattr(launcher, "BUTTON_LOCK", tmp_path / "start.lock")
    monkeypatch.setattr(launcher, "LOCK_PATH", tmp_path / "app.lock")
    monkeypatch.setattr(gateway, "open_program", lambda exe: open(tmp_path / "missing"))
    assert launcher.main([]) == 0
    assert len(app.commands) == 1 and any("FileNotFoundError" in line for line in button.said)


def test_a_program_beside_the_app_reads_env_as_it_is_now(tmp_path):
    """The button's window lives on while the dashboard changes .env: neither it nor an app it starts again may go on
    with the settings of its own start - read-only switched on since, for one."""
    code = """if True:
        import os, subprocess, sys
        from autotradebot import config
        show = lambda s: print(s.secrets.ibkr_paper_port, s.secrets.ibkr_readonly, s.secrets.ibkr_client_id)
        show(config.get_settings())
        config.ENV_PATH.write_text("IBKR_PAPER_PORT=4012\\nIBKR_READONLY=1\\n", encoding="utf-8")
        show(config.settings_now())
        app = "from autotradebot.config import get_settings as g; s = g().secrets; print(s.ibkr_paper_port, s.ibkr_readonly)"
        subprocess.run([sys.executable, "-c", app], env=config.STARTED_WITH, check=True)"""
    env_file = tmp_path / "my.env"
    env_file.write_text("IBKR_PAPER_PORT=4002\nIBKR_READONLY=0\nIBKR_CLIENT_ID=31\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("IBKR_")}
    env.update(ATB_ENV_PATH=str(env_file), ATB_DATA_DIR=str(tmp_path), ATB_LOG_DIR=str(tmp_path), PYTHONUNBUFFERED="1")
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                          cwd=str(launcher.PROJECT_ROOT), timeout=60)
    default = get_settings().secrets.__class__.model_fields["ibkr_client_id"].default
    assert done.stdout.split("\n")[:3] == ["4002 False 31", f"4012 True {default}", "4012 True"], done.stderr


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
    typed = {"username": "madeup123 ", "password": "not-a-real-one", "again": "not-a-real-one"}
    monkeypatch.setattr("builtins.input", lambda prompt: typed["username"])
    monkeypatch.setattr(launcher.getpass, "getpass", lambda prompt: typed["again" if "again" in prompt else "password"])
    assert launcher.main(["--save-login"]) == 0
    assert saved == [("madeup123", "not-a-real-one")]
    out = capsys.readouterr().out
    assert "PAPER" in out and "not-a-real-one" not in out
    for password, again in (("", ""),                                         # Enter: changed their mind
                            ("not-a-real-one", "not-a-real-0ne"),             # a typo nobody can see
                            ("\x16", "\x16"), ("made-up\x00S", "made-up\x00S")):  # Ctrl+V and Delete, passed on as keys
        typed.update(password=password, again=again)
        assert launcher.main(["--save-login"]) == 1 and len(saved) == 1
        assert "Nothing was saved" in capsys.readouterr().out
    assert button.opened == 0
