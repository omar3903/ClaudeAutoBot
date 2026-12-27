#!/usr/bin/env python
"""Start the dashboard + engine.

    python run.py                 # normal
    python run.py --no-browser
    python run.py --port 9000

The dashboard is only served on this computer's own names (127.0.0.1,
localhost, ::1): any other host is refused unless you pass --allow-network.

Ctrl+C doesn't walk away from open positions, nor from an entry order still
working: in paper it closes them, resets the simulator and exits; in live it
asks you to choose in the dashboard (press Ctrl+C again within 10 s to
force-quit anyway).
"""

from __future__ import annotations

import argparse
import pathlib
import sys
import threading
import time
import webbrowser

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import uvicorn  # noqa: E402

from autotradebot.config import LOCK_PATH, Settings, get_settings  # noqa: E402
from autotradebot.util.file_lock import only_one  # noqa: E402
from autotradebot.util.keep_awake import keep_awake  # noqa: E402
from autotradebot.util.logging_setup import setup_logging  # noqa: E402
from autotradebot.util.net import LOOPBACK, port_is_open  # noqa: E402

#: the app is never behind a proxy, so X-Forwarded-For is never read: no header can stand in for the
#: address a request really came from, which the same-machine check goes by
NO_PROXY_HEADERS = {"proxy_headers": False, "forwarded_allow_ips": ""}
#: the exit code of a refused start: scripts/start.py stops on it instead of starting again every 30 s
REFUSED = 2


def host_problem(host: str, allow_network: bool = False) -> str:
    """Why the dashboard mustn't be served on ``host``, or "" when it may: only on this computer's own
    names, unless --allow-network says the network is meant."""
    if allow_network or host.lower() in LOOPBACK:
        return ""
    return (f"Refusing to serve the dashboard on {host!r}: that opens its port to other devices on your "
            "network (and to the internet, if your router forwards it). The dashboard has no password and "
            "isn't encrypted, and it can place orders on your IBKR account - only its same-machine check "
            "would stand in the way. Keep WEB_HOST=127.0.0.1 in .env (and leave out --host), or pass "
            "--allow-network if you really mean to serve it on the network.")


def taken_problem(alone: bool, host: str, port: int) -> str:
    """Why this copy mustn't start, or "" when it may. The engine starts before the web server claims its
    port, so this has to be asked first: a second engine would trade the same account beside the first."""
    if not alone:
        return ("AutoTradeBot is already running in another window (or still quitting there). A second copy would "
                f"trade the same account beside it. Its dashboard is at http://{host}:{port}/")
    if port_is_open(host, port):
        return (f"Another program already answers on port {port}, where the dashboard belongs. Close that program, or "
                "give the dashboard another port: WEB_PORT in .env, or --port.")
    return ""


def refuse(problem: str) -> None:
    print(f"\n  {problem}\n", file=sys.stderr, flush=True)
    sys.exit(REFUSED)


class GuardedServer(uvicorn.Server):
    """uvicorn server whose Ctrl+C goes through the engine's quit rules."""

    FORCE_WINDOW_S = 10.0

    def __init__(self, config: uvicorn.Config, app) -> None:
        super().__init__(config)
        self.app = app
        self._last_signal = 0.0

    def handle_exit(self, sig, frame) -> None:
        engine = getattr(self.app.state, "engine", None)
        now = time.monotonic()
        if engine is None or self.should_exit:
            return super().handle_exit(sig, frame)
        if now - self._last_signal < self.FORCE_WINDOW_S:
            print("\n  Force quit. Any open positions, and entry orders still working, stay at the broker and are "
                  "NOT managed.\n", flush=True)
            return super().handle_exit(sig, frame)
        self._last_signal = now
        try:
            preview = engine.quit_preview()
        except Exception:  # noqa: BLE001
            return super().handle_exit(sig, frame)

        if preview.get("unread"):
            print("\n  The open positions couldn't be read just now, so the app isn't quitting. Wait 10 s and press "
                  "Ctrl+C to try again (sooner, it force-quits: any open positions stay open and unmanaged).\n",
                  flush=True)
            return None
        entries, looking = ", ".join(preview.get("entries") or []), ", ".join(preview.get("looking") or [])
        if engine.quit_state:
            doing = [f"closing {preview['left']} position(s)"] if preview["left"] or not (entries or looking) else []
            if entries:
                doing.append(f"waiting for the broker to confirm that no entry order is left working ({entries})")
            if looking:
                doing.append(f"looking for the entry orders sent before the app last connected ({looking})")
            print(f"\n  Still {' and '.join(doing)} before quitting. "
                  "Press Ctrl+C again within 10 s to force quit.\n", flush=True)
            return None
        if preview.get("keepable"):
            print(f"\n  {len(preview['keepable'])} swing position(s) have a stop resting at the broker. Choose "
                  "'Keep swing positions & quit' or 'Close all & quit' in the dashboard, or press Ctrl+C again "
                  "within 10 s to force quit (they stay open, protected by those stops).\n", flush=True)
            engine.request_quit_dialog()
            return None
        if preview["paper"]:
            print("\n  Quitting paper: cancelling entry orders, closing open positions"
                  + (" and resetting the simulator" if preview["resets_simulator"] else "")
                  + (f", once the entry orders sent before the app last connected have been looked for ({looking})"
                     if looking else "")
                  + "...\n", flush=True)
            threading.Thread(target=engine.begin_quit,
                             kwargs={"close_all": True, "operator": "console"}, daemon=True).start()
            return None
        if preview["positions"]:
            print(f"\n  {preview['left']} LIVE position(s) are open. Choose 'Exit all & quit' or "
                  "'Cancel' in the dashboard, or press Ctrl+C again within 10 s to force quit "
                  "(the positions stay open and unmanaged).\n", flush=True)
            engine.request_quit_dialog()
            return None
        if entries:
            # it can fill at any moment: only the quit's own wait for the cancel sees what it bought closed
            print(f"\n  A LIVE entry order is still working ({entries}). Choose 'Quit' in the dashboard to cancel it "
                  "first, or press Ctrl+C again within 10 s to force quit (it stays at the broker, and any shares it "
                  "buys are unmanaged).\n", flush=True)
            engine.request_quit_dialog()
            return None
        if looking:
            # one may have filled while the app was off: only the quit's own wait sees what it bought closed
            print(f"\n  A LIVE entry order sent before the app last connected ({looking}) is still being looked for at "
                  "the broker. Choose 'Quit' in the dashboard to wait for it, or press Ctrl+C again within 10 s to "
                  "force quit (any shares it bought are unmanaged).\n", flush=True)
            engine.request_quit_dialog()
            return None
        return super().handle_exit(sig, frame)


def main() -> None:
    s = get_settings()
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=s.secrets.web_host)
    ap.add_argument("--port", type=int, default=s.secrets.web_port)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--reload", action="store_true", help="dev auto-reload (no quit guard)")
    ap.add_argument("--allow-network", action="store_true",
                    help="serve the dashboard on a host other than this computer's own (refused without it)")
    args = ap.parse_args()

    problem = host_problem(args.host, args.allow_network)
    if problem:
        refuse(problem)
    with only_one(LOCK_PATH) as alone:                         # held until the app has quit
        problem = taken_problem(alone, args.host, args.port)
        if problem:
            refuse(problem)
        serve(args, s)


def serve(args: argparse.Namespace, s: Settings) -> None:
    setup_logging(s.config.app.log_level)
    log_level = s.config.app.log_level.lower()

    url = f"http://{args.host}:{args.port}/"
    if not args.no_browser and s.secrets.open_browser_on_start:
        def _open():
            give_up = time.monotonic() + 120                   # the page answers once the engine has started
            while not port_is_open(args.host, args.port) and time.monotonic() < give_up:
                time.sleep(0.2)
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=_open, daemon=True).start()

    print(f"\n  AutoTradeBot -> {url}"
          "\n  To stop it, press Quit on that page (or Ctrl+C here). Closing this window ends it at once, and open "
          "positions\n  are then only watched by the stops that rest at the broker.\n")
    if s.config.app.keep_awake and keep_awake():          # this (main) thread lives as long as the app
        print("  Keeping this computer awake while the app runs (app.keep_awake in config.yaml).\n")
    if args.reload:
        uvicorn.run("autotradebot.server.app:app", host=args.host, port=args.port,
                    reload=True, log_level=log_level, **NO_PROXY_HEADERS)
        return

    from autotradebot.server.app import app

    # uvicorn's messages go through the app's own log, so that a start that fails is in the file too
    server = GuardedServer(uvicorn.Config(app, host=args.host, port=args.port, log_level=log_level, log_config=None,
                                          access_log=False, **NO_PROXY_HEADERS), app)
    app.state.shutdown = lambda: setattr(server, "should_exit", True)
    try:
        server.run()
    except KeyboardInterrupt:                                  # uvicorn hands the Ctrl+C on once all has stopped
        pass


if __name__ == "__main__":
    main()
