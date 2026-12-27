#!/usr/bin/env python
"""Open IB Gateway, log it in to the paper account and run AutoTradeBot, all in this terminal.

    python scripts/start.py                  # or double-click scripts/start.bat
    python scripts/start.py --save-login     # type your PAPER login once; Windows keeps it for the button
    python scripts/start.py --forget-login

See autotradebot/startup/launcher.py.
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from autotradebot.startup.launcher import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
