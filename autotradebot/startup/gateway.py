"""Open IB Gateway and log it in to the paper account.

The login is typed into the Gateway's own window through Java's accessibility interface (java_windows.py), by a
short-lived helper process: ``python -m autotradebot.startup.gateway <ibgateway.exe> <port>``. The rules it keeps:

* paper only: it switches the window to *Paper Trading* and presses nothing but *Paper Log In*;
* one login a time: it reports what became of it, and whoever called decides (launcher.py: never after a refusal);
* everything it doesn't know (another session, a second factor, a new window) is left to the owner, and quoted.
"""

from __future__ import annotations

import enum
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, List, NamedTuple, Optional

from ..util.net import port_is_open
from . import java_windows, saved_login
from .java_windows import Control, JavaWindow
from .saved_login import Login

LOGIN_BUTTON = "Paper Log In"
#: the notice IBKR shows after every paper login; until it is accepted, no program can connect
PAPER_NOTICE, ACCEPT = "not a brokerage account", "I understand and accept"
#: what the windows say that turn a login down
REFUSALS = ("login failed", "login error", "too many failed login attempts", "invalid username or password",
            "unrecognized username or password")
#: where IBKR's installer puts it, one folder per version
HOMES = [Path("C:/Jts/ibgateway"), Path.home() / "Jts" / "ibgateway"]


class Outcome(str, enum.Enum):
    CONNECTED = "connected"            # the API port answers
    NO_WINDOW = "no window"            # no login window that can be read; nothing was sent
    NOT_FILLED = "not filled"          # the window isn't as expected; nothing was sent
    REFUSED = "refused"                # IBKR didn't take the login
    WAITING = "waiting"                # sent, but the Gateway isn't ready: it may want the owner


class Report(NamedTuple):
    outcome: Outcome
    says: str = ""


# ---- the program ---------------------------------------------------------------------------- #
def find() -> Optional[Path]:
    """The installed IB Gateway, the newest version first. IB_GATEWAY_EXE names one that lives elsewhere."""
    named = os.getenv("IB_GATEWAY_EXE")
    if named:
        return Path(named) if Path(named).is_file() else None
    found = [exe for home in HOMES if home.is_dir() for exe in home.glob("*/ibgateway.exe")]
    return max(found, key=lambda exe: (int(exe.parent.name) if exe.parent.name.isdigit() else 0), default=None)


def java_bin(exe: Path) -> Path:
    return exe.parent / "jre" / "bin"


def is_running(exe: Path) -> bool:
    if sys.platform != "win32":
        return False
    listed = subprocess.run(["tasklist", "/fi", f"imagename eq {exe.name}", "/fo", "csv", "/nh"], timeout=30,
                            capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
    return exe.name.lower() in listed.stdout.lower()


def open_program(exe: Path) -> None:
    """Start the Gateway so that its login window can be read. It lives on when this program ends."""
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    subprocess.Popen([str(exe)], cwd=str(exe.parent), env=java_windows.environment(), creationflags=flags,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def close_program(exe: Path) -> None:
    """Close the Gateway: asked first, then ended - one that stands at a message doesn't answer."""
    for force in ([], ["/f"]):
        subprocess.run(["taskkill", *force, "/im", exe.name], timeout=30, capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        give_up = time.monotonic() + 10
        while is_running(exe):
            if time.monotonic() >= give_up:
                break
            time.sleep(0.5)
        else:
            return


# ---- its login window ----------------------------------------------------------------------- #
def _the(controls: List[Control], role: str, name: Optional[str] = None, state: str = "") -> Optional[Control]:
    """The one control of this kind; None when there is none, or more than one to choose from."""
    fits = [c for c in controls if c.role == role and (name is None or c.name == name)
            and (not state or state in c.states)]
    return fits[0] if len(fits) == 1 else None


def is_login_window(window: JavaWindow) -> bool:
    controls = window.controls()
    return bool(_the(controls, "password text", state="editable")
                and _the(controls, "toggle button", "Paper Trading"))


def fill_in(window: JavaWindow, login: Login, wait: Callable[[float], None]) -> str:
    """Fill in the paper login and press *Paper Log In*. Returns why nothing was sent, "" when it was."""
    for choice in ("IB API", "Paper Trading"):
        button = _the(window.controls(), "toggle button", choice)
        if button is not None and "checked" not in button.states:
            window.press(button)
            wait(0.5)
        button = _the(window.controls(), "toggle button", choice)
        if button is None or "checked" not in button.states:
            return f"the login window doesn't switch to {choice}"
    controls = window.controls()
    user, password = _the(controls, "text", state="editable"), _the(controls, "password text", state="editable")
    if user is None or password is None:
        return "the login window doesn't show one username and one password field"
    if not (window.fill(user, login.username) and window.fill(password, login.password)):
        return "the login window didn't take the username and password"
    for _ in range(20):                                        # the button lights up once both fields are filled
        wait(0.25)
        button = _the(window.controls(), "push button", LOGIN_BUTTON, "enabled")
        if button is not None:
            return "" if window.press(button) else f"the {LOGIN_BUTTON} button didn't take the click"
    return f"the login window shows no {LOGIN_BUTTON} button to press"


def log_in(windows: Callable[[], List[JavaWindow]], wait: Callable[[float], None], connected: Callable[[], bool],
           login: Login, window_s: float = 60.0, ready_s: float = 120.0, notice_s: float = 10.0,
           now: Callable[[], float] = time.monotonic) -> Report:
    """Wait for the login window, fill it in once, and follow the Gateway until its API port answers. The paper
    notice can come up after that, so it is looked for ``notice_s`` longer."""
    until = now() + window_s
    while True:
        if connected():
            return Report(Outcome.CONNECTED)
        window = next((w for w in windows() if is_login_window(w)), None)
        if window is not None:
            break
        if now() >= until:
            return Report(Outcome.NO_WINDOW)
        wait(0.5)
    problem = fill_in(window, login, wait)
    if problem:
        return Report(Outcome.NOT_FILLED, problem)
    until, up_since, accepted = now() + ready_s, None, False
    while True:
        up = connected()
        shown = [(w, w.words()) for w in windows()]
        for w, words in shown:
            if not up and any(r in f"{w.title} {words}".lower() for r in REFUSALS):
                return Report(Outcome.REFUSED, _quote(w, words, login))
            button = _the(w.controls(), "push button", ACCEPT)
            if button is not None and not accepted and PAPER_NOTICE in words.lower():
                accepted = w.press(button)
        if up:
            up_since = now() if up_since is None else up_since
            if accepted or now() - up_since >= notice_s:
                return Report(Outcome.CONNECTED)
        elif now() >= until:
            return Report(Outcome.WAITING, " / ".join(_quote(w, words, login) for w, words in shown
                                                      if not is_login_window(w))[:600])
        wait(0.5)


def _quote(window: JavaWindow, words: str, login: Login) -> str:
    """What a window says, in one line, without the username or the account it may name."""
    said = f"{window.title}: {words}" if words else window.title
    if login.username:
        said = re.sub(re.escape(login.username), "(your username)", said, flags=re.IGNORECASE)
    return re.sub(r"\b[DU][A-Z]?\d{5,}\b", "(your account)", said)[:300]


# ---- the helper process --------------------------------------------------------------------- #
def run_login(exe: Path, port: int, window_s: float = 90.0, ready_s: float = 120.0) -> Report:
    """Do :func:`log_in` in a process of its own: a call into the Gateway that never comes back can't hold up
    the caller, and nothing stays attached to the Gateway afterwards. The helper reads the saved login itself."""
    try:
        done = subprocess.run([sys.executable, "-m", __name__, str(exe), str(port), str(window_s), str(ready_s)],
                              cwd=str(Path(__file__).resolve().parents[2]), capture_output=True, text=True,
                              encoding="utf-8", stdin=subprocess.DEVNULL, timeout=window_s + ready_s + 60,
                              creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        answer = json.loads(done.stdout.strip().splitlines()[-1])
        return Report(Outcome(answer["outcome"]), answer["says"])
    except subprocess.TimeoutExpired:
        return Report(Outcome.WAITING, "the login window stopped answering")
    except (OSError, ValueError, IndexError, KeyError):
        # it ended without a word: a login may have been sent, so it reads as one without an answer
        return Report(Outcome.WAITING, "the login helper stopped unexpectedly")


def _helper(exe: str, port: str, window_s: str, ready_s: str) -> Report:
    login = saved_login.load()
    if login is None or not java_windows.supported(java_bin(Path(exe))):
        return Report(Outcome.NOT_FILLED, "no saved login" if login is None else "this Gateway can't be read")
    desk = java_windows.JavaDesk(java_bin(Path(exe)))
    return log_in(lambda: desk.windows(Path(exe)), desk.wait, lambda: port_is_open("127.0.0.1", int(port)), login,
                  float(window_s), float(ready_s))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")                   # type: ignore[union-attr]
    report = _helper(*sys.argv[1:5])
    print(json.dumps({"outcome": report.outcome.value, "says": report.says}))
