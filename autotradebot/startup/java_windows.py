"""The windows of a Java program, read and pressed through Java's own accessibility interface.

IB Gateway is a Java program, so Windows sees its windows as one blank area: no field or button in them can be
named. Java's Access Bridge - the interface screen readers use - names every control, puts text into a field and
presses a button. Nothing goes through the keyboard or the mouse, so it works behind other windows, and a
password can never land in one of them.

The program has to be started with :func:`environment`, which switches the interface on for that program alone: no
setting on the computer changes. The library that talks to it comes with the program's own Java. Windows only.
"""

from __future__ import annotations

import ctypes
import os
import re
import sys
import time
from pathlib import Path
from typing import Dict, FrozenSet, List, NamedTuple, Optional, Tuple

_SWITCH = "-Djavax.accessibility.assistive_technologies=com.sun.java.accessibility.AccessBridge"
_LIBRARY = "windowsaccessbridge-64.dll"
#: a window's controls are nested about 15 deep; a tree that goes on past these is not one of ours
_MAX_DEPTH, _MAX_CHILDREN = 40, 256
#: how long a program's windows may all be unreadable before the bridge greets it again
_GREET_AGAIN_S = 5.0


def environment(base: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """The environment to start a Java program with, so that its windows can be read. The bridge's own log is left
    out at both ends: switched on, it writes down every text a field is given, a password too."""
    env = dict(os.environ if base is None else base)
    env.pop("JAVA_ACCESSBRIDGE_LOGDIR", None)
    env["JAVA_TOOL_OPTIONS"] = f"{env.get('JAVA_TOOL_OPTIONS', '')} {_SWITCH}".strip()
    return env


def supported(java_bin: Path) -> bool:
    return sys.platform == "win32" and sys.maxsize > 2 ** 32 and (java_bin / _LIBRARY).is_file()


class Control(NamedTuple):
    role: str                          # "push button", "toggle button", "text", "password text", "label"...
    name: str                          # what it says
    states: FrozenSet[str]             # "enabled", "checked", "editable"...
    ref: Tuple[int, int] = (0, 0)      # the program's Java, and the control in it


class JavaWindow:
    def __init__(self, desk: "JavaDesk", title: str, ref: Tuple[int, int]) -> None:
        self._desk, self.title, self._ref = desk, title, ref

    def controls(self) -> List[Control]:
        """What the window shows now, top to bottom. Hidden parts (closed panels, folded lists) are left out."""
        return self._desk._walk(self._ref)

    def fill(self, control: Control, text: str) -> bool:
        return self._desk._fill(control.ref, text)

    def press(self, control: Control) -> bool:
        return self._desk._press(control.ref)

    def words(self) -> str:
        """The window's message, to show it to someone: its labels and texts. A field someone can type in is
        passed over whole: what it holds, and even what it is called, can be a username."""
        said = [(self._desk._text(c.ref) if c.role != "label" else "") or c.name for c in self.controls()
                if c.role in ("label", "text", "editor pane") and "editable" not in c.states]
        plain = (" ".join(re.sub(r"<[^>]*>", " ", s).split()) for s in said)
        return " ".join(dict.fromkeys(s for s in plain if s))


if sys.platform == "win32":
    from ctypes import wintypes as W

    _Ref = ctypes.c_int64

    class _Info(ctypes.Structure):
        _fields_ = [("name", ctypes.c_wchar * 1024), ("description", ctypes.c_wchar * 1024),
                    ("role_local", ctypes.c_wchar * 256), ("role", ctypes.c_wchar * 256),
                    ("states_local", ctypes.c_wchar * 256), ("states", ctypes.c_wchar * 256),
                    ("index", ctypes.c_int), ("children", ctypes.c_int), ("x", ctypes.c_int), ("y", ctypes.c_int),
                    ("width", ctypes.c_int), ("height", ctypes.c_int), ("component", W.BOOL), ("action", W.BOOL),
                    ("selection", W.BOOL), ("text", W.BOOL), ("interfaces", W.BOOL)]

    class _Action(ctypes.Structure):
        _fields_ = [("name", ctypes.c_wchar * 256)]

    class _Actions(ctypes.Structure):
        _fields_ = [("count", ctypes.c_int), ("actions", _Action * 256)]

    class _ToDo(ctypes.Structure):
        _fields_ = [("count", ctypes.c_int), ("actions", _Action * 32)]

    class _TextInfo(ctypes.Structure):
        _fields_ = [("length", ctypes.c_int), ("caret", ctypes.c_int), ("at_point", ctypes.c_int)]

    class JavaDesk:
        """The Java windows on this desktop. Use it from one thread; it lives as long as the process."""

        def __init__(self, java_bin: Path, settle_s: float = 1.5) -> None:
            if not supported(java_bin):
                raise OSError(f"{_LIBRARY} isn't in {java_bin}")
            self._user32 = ctypes.WinDLL("user32", use_last_error=True)
            self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._kernel32.OpenProcess.restype = W.HANDLE
            self._kernel32.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
            self._kernel32.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR,
                                                                 ctypes.POINTER(W.DWORD)]
            self._kernel32.CloseHandle.argtypes = [W.HANDLE]
            b = self._bridge = ctypes.CDLL(str(java_bin / _LIBRARY))
            vm, out = ctypes.c_long, ctypes.POINTER
            for call, returns, takes in (
                    ("isJavaWindow", W.BOOL, [W.HWND]),
                    ("getAccessibleContextFromHWND", W.BOOL, [W.HWND, out(vm), out(_Ref)]),
                    ("getAccessibleContextInfo", W.BOOL, [vm, _Ref, out(_Info)]),
                    ("getAccessibleChildFromContext", _Ref, [vm, _Ref, ctypes.c_int]),
                    ("setTextContents", W.BOOL, [vm, _Ref, ctypes.c_wchar_p]),
                    ("getAccessibleActions", W.BOOL, [vm, _Ref, out(_Actions)]),
                    ("doAccessibleActions", W.BOOL, [vm, _Ref, out(_ToDo), out(ctypes.c_int)]),
                    ("getAccessibleTextInfo", W.BOOL, [vm, _Ref, out(_TextInfo), ctypes.c_int, ctypes.c_int]),
                    ("getAccessibleTextRange", W.BOOL, [vm, _Ref, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p,
                                                        ctypes.c_short]),
                    ("releaseJavaObject", None, [vm, _Ref])):
                getattr(b, call).restype, getattr(b, call).argtypes = returns, takes
            self._held: List[Tuple[int, int]] = []
            self._settle_s = settle_s
            self._greet()

        def _greet(self) -> None:
            self._bridge.Windows_run()                         # says hello to every Java program...
            self.wait(self._settle_s)                          # ...and hears back through this thread's messages
            self._readable_at = time.monotonic()

        def wait(self, seconds: float) -> None:
            """Let time pass. The Java programs' answers arrive as window messages, so they are handled meanwhile."""
            message, until = W.MSG(), time.monotonic() + seconds
            while True:
                while self._user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
                    self._user32.TranslateMessage(ctypes.byref(message))
                    self._user32.DispatchMessageW(ctypes.byref(message))
                left = until - time.monotonic()
                if left <= 0:
                    return
                time.sleep(min(left, 0.02))

        def windows(self, program: Path) -> List[JavaWindow]:
            """The visible windows of one program, told by the file it runs from."""
            for held in self._held:                            # what the last look held on to
                self._bridge.releaseJavaObject(*held)
            self._held.clear()
            found: List[Tuple[int, str]] = []

            @ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
            def look(hwnd, _):
                if self._user32.IsWindowVisible(hwnd) and _same_file(self._runs(hwnd), program):
                    title = ctypes.create_unicode_buffer(256)
                    self._user32.GetWindowTextW(hwnd, title, 256)
                    found.append((hwnd, title.value))
                return True

            self._user32.EnumWindows(look, 0)
            out = []
            for hwnd, title in found:
                vm, ref = ctypes.c_long(), _Ref()
                if self._bridge.isJavaWindow(hwnd) and self._bridge.getAccessibleContextFromHWND(
                        hwnd, ctypes.byref(vm), ctypes.byref(ref)):
                    self._held.append((vm.value, ref.value))
                    out.append(JavaWindow(self, title, (vm.value, ref.value)))
            if out or not found:
                self._readable_at = time.monotonic()
            elif time.monotonic() - self._readable_at > _GREET_AGAIN_S:
                self._greet()                                  # any Java program that ends takes the bridge's sight of
            return out                                         # all the others with it; a new hello brings them back

        def _runs(self, hwnd: int) -> str:
            pid = W.DWORD()
            self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            return _image(self._kernel32, pid.value)

        def _walk(self, ref: Tuple[int, int], depth: int = 0) -> List[Control]:
            info = _Info()
            if depth > _MAX_DEPTH or not self._bridge.getAccessibleContextInfo(*ref, ctypes.byref(info)):
                return []
            states = frozenset(info.states.split(","))
            if depth and "showing" not in states:
                return []
            out = [Control(info.role, info.name.strip(), states, ref)]
            for i in range(min(info.children, _MAX_CHILDREN)):
                child = self._bridge.getAccessibleChildFromContext(*ref, i)
                if child:
                    self._held.append((ref[0], child))
                    out += self._walk((ref[0], child), depth + 1)
            return out

        def _fill(self, ref: Tuple[int, int], text: str) -> bool:
            return bool(self._bridge.setTextContents(*ref, text))

        def _press(self, ref: Tuple[int, int]) -> bool:
            can = _Actions()
            if not self._bridge.getAccessibleActions(*ref, ctypes.byref(can)) or can.count < 1:
                return False
            do, failed = _ToDo(), ctypes.c_int(-1)
            do.count, do.actions[0].name = 1, can.actions[0].name
            return bool(self._bridge.doAccessibleActions(*ref, ctypes.byref(do), ctypes.byref(failed)))

        def _text(self, ref: Tuple[int, int]) -> str:
            info = _TextInfo()
            if not self._bridge.getAccessibleTextInfo(*ref, ctypes.byref(info), 0, 0) or info.length < 1:
                return ""
            length = min(info.length, 1000)
            text = ctypes.create_unicode_buffer(length + 2)
            return text.value if self._bridge.getAccessibleTextRange(*ref, 0, length - 1, text, length + 1) else ""

    def _image(kernel32, pid: int) -> str:
        """The file a process runs from, "" when it can't be told."""
        process = kernel32.OpenProcess(0x1000, False, pid)     # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            return ""
        try:
            size = W.DWORD(1024)
            path = ctypes.create_unicode_buffer(size.value)
            return path.value if kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size)) else ""
        finally:
            kernel32.CloseHandle(process)


def _same_file(a: str, b: Path) -> bool:
    return bool(a) and os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(str(b)))
