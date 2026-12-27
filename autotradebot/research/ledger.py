"""The ledger of tests: every question asked of the saved sessions, written down before it is answered.

A rule that is tried on the same sessions until it works proves nothing (López de Prado, *Advances in
Financial Machine Learning*, ch. 11: every trial counts against a backtest). So a test has two lines
here, and the file only ever grows:

* a **rule** line, written before the test runs: the question in plain words, a hash of the rule's
  code and settings, the sessions and stocks it will use, a hash of what it will be run on, and how
  many tests those sessions have already carried, this one included;
* a **result** line, written once when it has run: the answer with its range.

An **earlier** line records tests made before the ledger existed, so the count starts honest.

Each line carries the hash of the line before it, and ``ledger.head`` beside the file holds the number
of lines and the hash of the last, which has no line after it to vouch for it. A line that was edited or
removed, the newest included, or an older copy put back, doesn't fit any more, and the ledger then refuses
to be read or written until someone has looked. That catches accidents. It can't stop someone who changes
both files on purpose.

One program at a time reads or writes: ``ledger.lock`` is held meanwhile, or two of them would write the
same number and lose lines. A write that a power cut stopped halfway was never reported as saved, and is
dropped by the next one.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import inspect
import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import (IO, Any, Callable, Dict, Iterable, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Tuple,
                    Union)

from ..config import DATA_DIR

try:
    import msvcrt
except ImportError:                          # not Windows
    msvcrt = None  # type: ignore[assignment]
    import fcntl

Source = Union[str, Path, Callable[..., Any]]

RULE, RESULT, EARLIER = "rule", "result", "earlier"
_FIRST = "0" * 64
_WAIT_S = 30.0                               # how long another program may hold the ledger before this one gives up


class LedgerError(RuntimeError):
    """The ledger said no."""


class NotRegistered(LedgerError):
    """The rule was not written to the ledger before the run."""


class AlreadyRegistered(LedgerError):
    """This exact rule is in the ledger already."""


class AlreadyRun(LedgerError):
    """The rule has its result: a rule runs once."""


class LedgerBroken(LedgerError):
    """A line was edited, removed or cut short."""


def default_path() -> Path:
    return DATA_DIR / "research" / "ledger.jsonl"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def source_text(source: Source) -> str:
    """The text of one piece of a rule's code - a file, or a function's source - with line endings
    made alike, so the same code hashes the same on every machine."""
    if callable(source):
        text = inspect.getsource(source)
    else:
        text = Path(source).read_text(encoding="utf-8")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _source_name(source: Source) -> str:
    if callable(source):
        return f"{getattr(source, '__module__', '?')}.{getattr(source, '__qualname__', repr(source))}"
    return Path(source).name


def code_hashes(sources: Iterable[Source]) -> Dict[str, str]:
    """Each piece of a rule's code by name, with the hash of its text."""
    out: Dict[str, str] = {}
    for source in sources:
        name = _source_name(source)
        if name in out:
            raise LedgerError(f"two pieces of the rule's code are both called {name!r}")
        out[name] = _sha(source_text(source))
    return out


def rule_hash(sources: Iterable[Source], settings: Mapping[str, Any]) -> str:
    """One hash for a rule: its code and everything that was fixed with it. A changed comma in
    either gives a different rule, which the ledger has not seen."""
    return _sha(_canonical({"code": code_hashes(sources), "settings": settings}))


def stocks_hash(stocks: Iterable[str]) -> str:
    return _sha("\n".join(sorted(set(stocks))))


def _iso(day: Union[str, dt.date]) -> str:
    return day if isinstance(day, str) else day.isoformat()


def _take(handle: IO[bytes]) -> bool:
    """Take the lock on an open file, if nobody has it. The system lets go of it when the program
    that holds it ends, however it ends, so no lock is ever left behind."""
    try:
        if msvcrt is not None:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _let_go(handle: IO[bytes]) -> None:
    if msvcrt is not None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle, fcntl.LOCK_UN)


class _End(NamedTuple):
    """Where the ledger ends: how many lines it has, and the hash of the last."""
    lines: int
    last: str


class Ledger:
    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else default_path()
        self.head = self.path.with_suffix(".head")
        self._mutex = threading.RLock()
        self._depth = 0

    @contextmanager
    def _alone(self) -> Iterator[None]:
        """Keep every other reader and writer of this ledger out, in this program and in others."""
        with self._mutex:
            if self._depth:                                    # a write reads first: the lock is held already
                yield
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path.with_suffix(".lock"), "ab") as handle:
                give_up = time.monotonic() + _WAIT_S
                while not _take(handle):
                    if time.monotonic() > give_up:
                        raise LedgerError(f"{self.path.name} has been in use by another program for {_WAIT_S:g} "
                                          "seconds: nothing was read or written")
                    time.sleep(0.02)
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                    _let_go(handle)

    # ---- reading ---------------------------------------------------------- #
    def lines(self) -> List[Dict[str, Any]]:
        """Every line in order, after checking that none was edited, removed or cut short."""
        if not self.path.exists() and not self.head.exists():
            return []                                          # nothing was ever written, so there is nothing to lock
        with self._alone():
            return self._checked()[0]

    def _checked(self) -> Tuple[List[Dict[str, Any]], _End, int]:
        """The lines, where they end, and the size in bytes of what they take up in the file."""
        raw = self.path.read_bytes() if self.path.exists() else b""
        size = raw.rfind(b"\n") + 1                            # a line without its end was never written whole
        out: List[Dict[str, Any]] = []
        prev = _FIRST
        for number, piece in enumerate(raw[:size].split(b"\n")[:-1], 1):
            try:
                text = piece.decode("utf-8").rstrip("\r")
                line = json.loads(text)
            except ValueError as exc:
                raise LedgerBroken(f"{self.path.name}: line {number} is not a whole line") from exc
            if not isinstance(line, dict) or line.get("n") != number or line.get("prev") != prev:
                raise LedgerBroken(f"{self.path.name}: line {number} does not follow the line before it - "
                                   "a line was edited or removed")
            before, prev = prev, _sha(text)
            out.append(line)
        end, head = _End(len(out), prev), self._head()
        if head is None and out:
            raise LedgerBroken(f"{self.head.name} is missing, which says where {self.path.name} ends: put both files "
                               "back from the same copy")
        one_ahead = bool(out) and head == _End(len(out) - 1, before)     # the power went before the line was counted
        if head is not None and head != end and not one_ahead:
            raise LedgerBroken(f"{self.path.name} has {len(out)} lines and does not end where its last write did, at "
                               f"line {head.lines}: the newest line was edited or removed, or an older copy put back")
        return out, end, size

    def _head(self) -> Optional[_End]:
        try:
            noted = json.loads(self.head.read_text(encoding="utf-8"))
            return _End(int(noted["lines"]), str(noted["last"]))
        except FileNotFoundError:
            return None
        except (ValueError, KeyError, TypeError) as exc:
            raise LedgerBroken(f"{self.head.name}, which says where {self.path.name} ends, cannot be read: put both "
                               "files back from the same copy") from exc

    def rule(self, rule: str) -> Optional[Dict[str, Any]]:
        return next((x for x in self.lines() if x["kind"] == RULE and x["rule"] == rule), None)

    def result(self, rule: str) -> Optional[Dict[str, Any]]:
        return next((x for x in self.lines() if x["kind"] == RESULT and x["rule"] == rule), None)

    def tests_on(self, first: Union[str, dt.date], last: Union[str, dt.date]) -> int:
        """How many tests have been written against any session from ``first`` to ``last``: a rule
        counts from the moment it is written down, whether or not it has run, and an earlier line
        counts for every try it stands for."""
        first, last = _iso(first), _iso(last)
        return sum(int(x.get("tries", 1)) for x in self.lines()
                   if x["kind"] in (RULE, EARLIER) and x["first_session"] <= last and x["last_session"] >= first)

    def tests(self) -> List[Dict[str, Any]]:
        """One entry per test: its rule line with ``result`` filled in once it has run."""
        results = {x["rule"]: x for x in self.lines() if x["kind"] == RESULT}
        return [{**x, "result": (results.get(x["rule"]) or {}).get("result")} if x["kind"] == RULE else dict(x)
                for x in self.lines() if x["kind"] in (RULE, EARLIER)]

    # ---- writing ---------------------------------------------------------- #
    def _append(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Add a line. Called with the ledger held (:meth:`_alone`) since before it was looked at."""
        lines, end, size = self._checked()                     # refuses a broken ledger before adding to it
        if self._head() != end:
            self._note_end(end)                                # the first line ever, or a power cut before the count
        line = {"n": len(lines) + 1, "prev": end.last,
                "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), **body}
        text = json.dumps(line, sort_keys=True, default=str)
        with open(self.path, "ab") as handle:
            handle.truncate(size)                              # drops what a write cut short left behind
            handle.write(text.encode("utf-8") + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            self._note_end(_End(len(lines) + 1, _sha(text)))
        except OSError:
            pass                                               # the line is saved: the next write notes where it ended
        return line

    def _note_end(self, end: _End) -> None:
        """Write where the ledger ends, in one move: the old note or the new one, never half of one."""
        new = self.head.with_suffix(".head.tmp")
        with open(new, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(end._asdict()) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        for wait in (0.05, 0.1, 0.2, 0.4, None):
            try:
                os.replace(new, self.head)
                return
            except PermissionError:                            # a backup or a virus scanner is reading it just now
                if wait is None:
                    raise
                time.sleep(wait)

    def write_rule(self, *, question: str, rule: str, code: Mapping[str, str], settings: Mapping[str, Any],
                   first_session: Union[str, dt.date], last_session: Union[str, dt.date],
                   stocks: Sequence[str], inputs: Optional[Mapping[str, str]] = None,
                   files: Optional[Mapping[str, str]] = None, note: str = "") -> Dict[str, Any]:
        """Write a rule down before it is run. ``inputs``: hashes of what it will be run on, which the
        run compares with what it is given. ``files``: hashes of the files those came from, for
        whoever wants to find them again; nothing compares these."""
        if not str(question).strip():
            raise LedgerError("a test needs its question in plain words")
        first, last = _iso(first_session), _iso(last_session)
        if first > last:
            raise LedgerError("the first session is after the last")
        names = sorted(set(stocks))
        with self._alone():                                    # no other test comes between the count and the line
            if self.rule(rule) is not None:
                raise AlreadyRegistered(f"rule {rule[:16]} is in the ledger already")
            return self._append({"kind": RULE, "question": str(question).strip(), "rule": rule, "code": dict(code),
                                 "settings": json.loads(_canonical(settings)), "first_session": first,
                                 "last_session": last, "stocks": {"count": len(names), "hash": stocks_hash(names),
                                                                  "symbols": names},
                                 "inputs": dict(inputs or {}), "files": dict(files or {}), "note": note,
                                 "tests_on_these_sessions": self.tests_on(first, last) + 1})

    def write_result(self, rule: str, result: Mapping[str, Any]) -> Dict[str, Any]:
        """Write a rule's one result. Refuses a rule that was never written down, or that has run."""
        with self._alone():
            written = self.rule(rule)
            if written is None:
                raise NotRegistered(f"rule {rule[:16]} was not written to the ledger first")
            if self.result(rule) is not None:
                raise AlreadyRun(f"rule {rule[:16]} has its result: a rule runs once")
            return self._append({"kind": RESULT, "rule": rule, "question": written["question"],
                                 "result": json.loads(_canonical(result)),
                                 "tests_on_these_sessions": written["tests_on_these_sessions"]})

    def write_earlier(self, *, question: str, first_session: Union[str, dt.date],
                      last_session: Union[str, dt.date], tries: int, result: str,
                      source: str = "") -> Dict[str, Any]:
        """Record tests that were made before the ledger existed, so its count of tests on those
        sessions starts from the truth. ``tries``: how many rules were tried; ``source``: where
        the record of them is kept."""
        first, last = _iso(first_session), _iso(last_session)
        if first > last or int(tries) < 1:
            raise LedgerError("an earlier test needs its sessions in order and at least one try")
        with self._alone():
            return self._append({"kind": EARLIER, "question": str(question).strip(), "first_session": first,
                                 "last_session": last, "tries": int(tries), "result": str(result), "source": source})
