"""Quitting without stranding a position: the preview, the close-out and its progress, resuming a quit
after a restart.

A mixin of TradingEngine (engine.py): it works on the engine's own attributes and is kept apart
only so each concern reads on its own. Nothing here is instantiated by itself.
"""

from __future__ import annotations

import logging
import datetime as dt
import threading
import time
from typing import List, Any, Dict, Optional

from ..brokers.venues import venue_label

log = logging.getLogger(__name__)


class QuitOps:
    # ------------------------------------------------------------------ #
    #  Quitting                                                          #
    # ------------------------------------------------------------------ #
    def _trades_or_none(self) -> Optional[List[Dict[str, Any]]]:
        """The open trade records, or None when they can't be read (the database busy, say): a quit never takes that for
        nothing open, as what is only shown does (_open_trades) - it would shut down with positions still open."""
        try:
            return self.repo.open_trades()
        except Exception as e:  # noqa: BLE001
            log.warning("the open positions couldn't be read: %s", (str(e).splitlines() or [type(e).__name__])[0])
            return None

    def _held_here(self, trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """The ones of ``trades`` held on the venue orders go to now, in the account connected there. One with no account
        on record is taken for that one's, unless others there are another account's and this one is seen not to hold
        it: the position check leaves it waiting with them then (_reconcile_open_trades), and no exit for it can go out
        from here - counted, a quit would never end."""
        there = [t for t in trades if (t.get("broker") or "paper") == self._venue]
        here = [t for t in there if not t.get("other_account")]
        if len(here) == len(there):
            return here
        return [t for t in here if t.get("account") or not self._seen_not_held(t)]

    def _entries_looked_for(self) -> Optional[List[str]]:
        """The stocks of the entries sent before the app last connected that the executor still has to look for at the
        broker (Executor.entries_looked_for), or None when the play log can't be read: that is no "none", either. Never
        any on the simulator, whose reset at the end of a quit wipes whatever they bought."""
        if self.executor is None or self._venue == "paper":
            return []
        try:
            return self.executor.entries_looked_for()
        except Exception as e:  # noqa: BLE001
            log.warning("the entries sent before the last connect couldn't be read: %s",
                        (str(e).splitlines() or [type(e).__name__])[0])
            return None

    def quit_preview(self) -> Dict[str, Any]:
        """What quitting now would do, for the dialog and for Ctrl+C. ``looking``: the stocks of the entries sent before
        the app last connected that are still looked for at the broker - the quit waits for that. ``unread``: the open
        positions or those entries couldn't be read, so the lists here say nothing."""
        # in the order an entry goes through them, so one that moves on in between is found twice, never not at all
        looking = self._entries_looked_for()
        entries = sorted({w["symbol"] for w in self.working_entries()})
        trades = self._trades_or_none()
        held = self._held_here(trades or [])
        keepable, mine = self._keepable_ids(held), {t["id"] for t in held}
        brief = [{"id": t["id"], "symbol": t["symbol"], "side": t["side"], "quantity": t["quantity"],
                  "entry_price": t["entry_price"], "venue": t.get("broker") or "paper",
                  "timeframe": t.get("timeframe"), "keepable": t["id"] in keepable}
                 for t in trades or []]
        here = [b for b in brief if b["id"] in mine]
        return {
            "unread": trades is None or looking is None,
            "keepable": [b for b in here if b["keepable"]],
            "mode": self.mode, "paper": self.mode == "paper",
            "venue": self._venue, "venue_label": venue_label(self._venue),
            "positions": here, "left": len(here), "parked": [b for b in brief if b["id"] not in mine],
            "entries": entries, "looking": [s for s in looking or [] if s not in entries],
            "resets_simulator": self._venue == "paper",
            "reset_cash": self.settings.config.account.paper_start_cash,
            "quitting": bool(self.quit_state),
        }

    def request_quit_dialog(self) -> None:
        """Ask the dashboard to show the quit choices (Ctrl+C with live positions open)."""
        self._publish("quit.requested", **self.quit_preview())

    def _stops_going(self, held: List[Dict[str, Any]]) -> List[str]:
        """The stocks among the swing trades ``held`` whose stop the app has asked the broker to cancel, with no word on
        it yet (Executor.stops_going) - a quit stopped a moment ago, say. Kept now, the position would lose its stop
        once the app is off; closed instead, it would be sold though the owner asked to keep it."""
        if self.executor is None or not self.executor.native_stops_on():
            return []
        swing = [t for t in held if t.get("timeframe") == "SWING" and not t.get("pair_id")]
        going = self.executor.stops_going(swing)
        return sorted({t["symbol"] for t in swing if t["id"] in going})

    def _keepable_ids(self, held: List[Dict[str, Any]]) -> set:
        """Which of the positions ``held`` may stay open while the app is off: swing trades (a day trade must be flat
        by the close), not pair legs (they have no stop of their own), each with its stop order
        resting at the broker right now - that order is what protects it until the app is back. Right
        after a start the app hasn't taken over the stops an earlier run left yet; those count too."""
        executor = self.executor
        if executor is None or not executor.native_stops_on():
            return set()
        swing = [t for t in held if t.get("timeframe") == "SWING" and not t.get("pair_id")]
        return executor.stops_protecting(swing)

    def begin_quit(self, close_all: bool = True, operator: str = "operator", keep: bool = False) -> Dict[str, Any]:
        """Paper: close everything, reset the simulator, shut down. Live: close
        everything and shut down once flat (``close_all=False`` cancels). ``keep``: leave the
        swing positions that have a stop resting at the broker open (_keepable_ids) and close only
        the rest - the app picks them up again when it starts. The entry orders still working are called
        off, and followed until the broker says how each ended: what one bought is closed too. So is what
        one sent before the app last connected bought: just after a start or a Reconnect the quit waits until
        those have been looked for (_entries_left). Until the last position to be closed is out, nothing but
        exits may change."""
        with self._switch_lock:
            if self.quit_state:
                return {"ok": True, "note": "Already closing out before quitting.", "quit": self._quit_status()}
            trades = self._trades_or_none()
            if trades is None:
                return {"ok": False, "reason": "Couldn't read the open positions - try again."}
            if self._entries_looked_for() is None:
                return {"ok": False, "reason": "Couldn't read which entries were sent before - try again."}
            here = self._held_here(trades)
            going = self._stops_going(here) if keep else []
            if going:
                return {"ok": False, "reason": f"The stop order of {', '.join(going)} is being cancelled at the broker, "
                                               "after an exit that was called off. It is placed again in a moment - try "
                                               "again in half a minute."}
            kept = self._keepable_ids(here) if keep else set()
            held = [t for t in here if t["id"] not in kept]
            shut = self._exits_cant_fill()
            if shut and held:
                if not keep:
                    return {"ok": False, "market_closed": True,
                            "reason": shut + " Choose 'Keep them open & quit', or quit when the market is open."}
                # nothing can be closed now: keep every position - the ones without a stop at the broker too,
                # since trying to close them would only lock the app until the next session
                kept, held = {t["id"] for t in here}, []
            if self.mode == "live" and held and not close_all:
                return {"ok": False, "reason": "Quit cancelled - your live positions stay open and managed."}
            # the sync loop checks the quit's progress as soon as it is set: with no retry time set yet it would send a
            # second round of closes beside this one - while the working entries are cancelled, too. (Set again once
            # the closes are out: the wait counts from then)
            self._quit_retry_at = time.monotonic() + self.QUIT_RETRY_S
            self._quit_entries_until = time.monotonic() + self.QUIT_ENTRY_WAIT_S
            self.quit_state = {"started_at": dt.datetime.now(dt.timezone.utc).isoformat(), "mode": self.mode,
                               "venue": self._venue, "by": operator, "reset_sim": self._venue == "paper",
                               "keeping": sorted(kept),
                               "entries": sorted({w["symbol"] for w in self.working_entries()})}
            self._quit_rounds, self._quit_looked = 1, False
            self._save_runtime()
            cancelled = self.executor.cancel_pending_entries() if self.executor else 0
            log.warning("quit by %s: closing %d position(s) on %s, called off %d working entr%s",
                        operator, len(held), self._venue, cancelled, "y" if cancelled == 1 else "ies")
            self._publish("quit.started", quit=self._quit_status())
            results = self._close_all(held, reason="quit")
            self._quit_retry_at = time.monotonic() + self.QUIT_RETRY_S
        self._check_quit_progress()
        failed = [r for r in results if not r["ok"]]
        entries = self._entries_note(self._entries_left() or [])
        if not held and self.quit_state:
            note = ((f"Keeping {len(kept)} swing position(s) open with their stops at the broker. " if kept else "")
                    + (entries or "Checking that nothing is left open.") + " The app shuts down after that.")
        elif not held:
            note = (f"Keeping {len(kept)} swing position(s) open with their stops at the broker - shutting down."
                    if kept else "No open positions - shutting down.")
        elif failed:
            note = (f"Exits sent for {len(held) - len(failed)} of {len(held)} positions; retrying "
                    f"{', '.join(r['symbol'] for r in failed)}. The app stays locked until all are out.")
        else:
            note = f"Exit sent for {len(held)} position(s). Shutting down once they've all closed."
        if held and entries:
            note += " " + entries
        return {"ok": True, "note": note, "results": results, "quit": self._quit_status()}

    def _exits_cant_fill(self) -> Optional[str]:
        executor = self.executor
        return executor._exchange_closed() if executor is not None else None

    def cancel_quit(self, operator: str = "operator") -> Dict[str, Any]:
        """Stop a quit in progress: the positions still open stay open and managed, and the app
        unlocks. For a quit that can't finish - the market closed under it - or a change of mind."""
        with self._switch_lock:
            if not self.quit_state:
                return {"ok": False, "reason": "The app isn't quitting."}
            open_still = self._to_close()
            left = None if open_still is None else len(open_still)
            self.quit_state = None
            self._save_runtime()
            called_off = self.executor.cancel_exits() if self.executor is not None else 0
        log.warning("quit cancelled by %s with %s position(s) still open; %d exit order(s) called off", operator,
                    "?" if left is None else left, called_off)
        self._publish("quit.cancelled", left=left)
        self._publish("account.snapshot", state=self.snapshot())
        still = "every position still open stays" if left is None else f"{left} position(s) stay"
        return {"ok": True, "note": (f"Quit cancelled - {still} open and managed"
                                     + (f"; {called_off} exit order(s) the quit had sent were called off, and their "
                                        "stops go back on at the broker." if called_off else "."))}

    def _quit_status(self) -> Optional[Dict[str, Any]]:
        if not self.quit_state:
            return None
        entries, left = self._entries_left(), self._to_close()
        waiting = ["The open positions can't be read right now - trying again in a few seconds."
                   if left is None or entries is None else self._exits_cant_fill() if left else None,
                   self._entries_note(entries or [])]
        entries, left = entries or [], left or []
        unbooked = [w for w in entries if w["unbooked"]]
        return {**self.quit_state, "left": len(left) + len(unbooked),
                "symbols": sorted({t["symbol"] for t in left} | {w["symbol"] for w in unbooked}),
                "entries": sorted({w["symbol"] for w in entries if not w["unbooked"]}),
                "looking": sorted({w["symbol"] for w in entries if w.get("looked_for")}),
                "waiting": " ".join(w for w in waiting if w) or None}

    def _to_close(self) -> Optional[List[Dict[str, Any]]]:
        """The positions a quit in progress still has to get out of - not the ones it keeps. None when they can't be
        read (_trades_or_none)."""
        keeping, trades = set((self.quit_state or {}).get("keeping") or ()), self._trades_or_none()
        return None if trades is None else [t for t in self._held_here(trades) if t["id"] not in keeping]

    def _entries_left(self) -> Optional[List[Dict[str, Any]]]:
        """The entries a quit in progress still has to hear the end of: the ones it called off, which may have filled
        in part or fill before the cancel lands, and the ones that filled whose booking the database has refused so
        far (``unbooked``). The executor follows both, and books what they bought: until then those shares have no
        record and no stop, so the quit waits for the record and closes it like any other - shut down first, the app
        would leave them behind with nothing to protect them. Entries sent before the app last connected are left until
        the broker's orders and executions have been looked through for them, too (``looked_for``): the ones an earlier
        run left working, or that filled while the app was off, when the quit comes within a minute or so of a start or
        a Reconnect - and the ones the quit itself called off, when one of those comes in the middle of it. Not on the
        simulator, whose reset at the end wipes them. None when they can't be read. Read before the open records
        (_to_close), and what is looked for before what is followed: one that moves on in between is then found in
        both, not in neither."""
        state = self.quit_state
        if not state or state.get("reset_sim"):
            return []
        looked, names = self._entries_looked_for(), state.get("entries")
        if looked is None:
            return None
        if names and self.executor.looking_for_entries(dt.datetime.fromisoformat(state["started_at"])):
            looked = looked + names
        left = self.working_entries()
        followed = {w["symbol"] for w in left}
        return left + [{"symbol": s, "qty": 0.0, "filled": 0.0, "unbooked": False, "calling_off": "looked for",
                        "looked_for": True} for s in sorted(set(looked) - followed)]

    @staticmethod
    def _entries_note(entries: List[Dict[str, Any]]) -> str:
        """What a quit waits for among ``entries`` (_entries_left), in words; "" when nothing."""
        unbooked = ", ".join(sorted({w["symbol"] for w in entries if w["unbooked"]}))
        looked = sorted({w["symbol"] for w in entries if w.get("looked_for")})
        working = sorted({w["symbol"] for w in entries if not w["unbooked"] and not w.get("looked_for")})
        said = []
        if unbooked:
            said.append(f"The {unbooked} entry fill couldn't be saved yet - its position is closed once it is (or exit "
                        f"it under Shares without a record).")
        if working:
            are = "s are" if len(working) != 1 else " is"
            said.append(f"Waiting for the broker to confirm that the {', '.join(working)} entry order{are} cancelled - "
                        f"any shares bought are closed first.")
        if looked:
            sent, they = ("orders", "they") if len(looked) != 1 else ("order", "it")
            said.append(f"Looking at the broker for the {', '.join(looked)} entry {sent} sent before the app last "
                        f"connected, which takes a minute or so - any shares {they} bought are closed first.")
        return " ".join(said)

    def _still_live_note(self, entries: List[Dict[str, Any]]) -> str:
        """What a quit that waited long enough for ``entries`` to end says of them as the app shuts down."""
        names = sorted({w["symbol"] for w in entries if not w.get("looked_for")})
        looked = sorted({w["symbol"] for w in entries if w.get("looked_for")})
        held = ", ".join(f"{w['filled']:,.0f} of {w['qty']:,.0f} {w['symbol']}" for w in entries if w["filled"] > 0)
        where, said = venue_label(self._venue), []
        if names:
            were, they = ("s were", "they") if len(names) != 1 else (" was", "it")
            said.append(f"The broker never confirmed that the {', '.join(names)} entry order{were} cancelled: {they} "
                        f"may still be live at {where}, and fill while the app is off.")
        if looked:
            sent, they = ("orders", "they") if len(looked) != 1 else ("order", "it")
            said.append(f"The broker never said what became of the {', '.join(looked)} entry {sent} sent before the "
                        f"app last connected: {they} may still be live at {where}, or have bought shares that have no "
                        f"trade record and no stop.")
        return (" ".join(said) + " Check in TWS or IBKR Mobile, and cancel there what is still working."
                + (f" Shares bought already, with no trade record and no stop: {held}." if held else ""))

    def _check_quit_progress(self) -> None:
        if not self.quit_state:
            return
        with self._quit_lock:
            if not self.quit_state:
                return
            with self.executor.lock:
                # not beside an order sync: an entry it has just found filled is neither looked for any more nor on
                # record until it is saved
                entries, left = self._entries_left(), self._to_close()
            if left and time.monotonic() >= self._quit_retry_at:
                # a simulator close can only fail on a missing price; after a retry the
                # reset wipes those positions anyway, so don't stay stuck
                if self.quit_state.get("reset_sim") and self._quit_rounds >= 2:
                    left = []
                else:
                    busy = self.executor.pending_exit_trade_ids()
                    retry = [t for t in left if t["id"] not in busy]
                    if retry:
                        self._close_all(retry, reason="quit")
                        self._quit_rounds += 1
                    self._quit_retry_at = time.monotonic() + self.QUIT_RETRY_S
                    left = self._to_close()
            if left is None or entries is None:
                return                                  # not known is not "none left": looked at again on the next pass
            if any(w.get("looked_for") for w in entries):
                self._quit_looked = True
            if any(not w["unbooked"] and not w["calling_off"] for w in entries):
                # taken over after a restart or a reconnect in the middle of the quit: called off like the rest
                self.executor.cancel_pending_entries()
                self._quit_entries_until = time.monotonic() + self.QUIT_ENTRY_WAIT_S
            if left or any(w["unbooked"] for w in entries):
                # the wait for the broker's word on the entries starts once nothing else is left to wait for
                self._quit_entries_until = time.monotonic() + self.QUIT_ENTRY_WAIT_S
                self._publish("quit.progress", quit=self._quit_status())
                return
            if entries and time.monotonic() < self._quit_entries_until:
                self._quit_retry_at = 0.0               # what one bought is closed as soon as it is booked
                self._publish("quit.progress", quit=self._quit_status())
                return
            if self._quit_looked and not entries:
                # an order the broker's list left out while it reloaded after the connect wasn't taken over then, so
                # nothing follows it: looked at once more, and one that works is called off on the next pass
                self.executor.adopt_working_orders()
                self._quit_looked = False
                return

            if self.on_shutdown is not None:
                self._stop.set()                        # the app ends from here on: no scan, and no entry (_locked)
            state, self.quit_state = self.quit_state, None
            keeping = len(state.get("keeping") or ())
            note = ("All positions are closed." if not keeping else
                    f"{keeping} swing position{'s stay' if keeping != 1 else ' stays'} open, each with its stop order "
                    "resting at the broker. The app picks them up again when it starts.")
            if entries:         # never "all closed" while one of them may still fill, or has
                note = self._still_live_note(entries) + (f" {note}" if keeping else "")
            if state.get("reset_sim") and self._venue == "paper":
                cash = self.settings.config.account.paper_start_cash
                self._reset_simulator(cash)
                self.board.clear()
                note += f" Paper account reset to ${cash:,.0f}."
            self._save_runtime()
        log.warning("quit finished: %s", note)
        self._publish("quit.done", note=note, warn=bool(entries))
        if self.on_shutdown is not None:
            threading.Timer(1.5, self.on_shutdown).start()      # let the message reach the browser
