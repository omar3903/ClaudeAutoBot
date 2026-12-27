"""Enterprise value <-> equity value bridge.

Pignataro Ch. 8 (pp. 280-284):

    Enterprise Value = Market Capitalisation
                     + Net Debt                         (short + long debt - cash)
                     + Non-controlling Interests
                     + Preferred Securities
                     + Capital Lease Obligations
                     + Other Non-operating Liabilities

Cash is subtracted because it is not an operating asset. EV is "a way of
determining the implied value of a company's core operating assets."
"""

from __future__ import annotations

import math

from ..data.fundamentals import Financials


def enterprise_value(
    market_cap: float,
    net_debt: float,
    minority_interest: float = 0.0,
    preferred_equity: float = 0.0,
    capital_leases: float = 0.0,
    other_non_operating: float = 0.0,
) -> float:
    parts = [market_cap, net_debt, minority_interest, preferred_equity,
             capital_leases, other_non_operating]
    return float(sum(0.0 if (p is None or math.isnan(p)) else p for p in parts))


def equity_value(ev: float, fin: Financials) -> float:
    """The way back: what an enterprise value leaves for the common shareholders, once everything the bridge added
    on top of their shares is taken off again."""
    return ev - enterprise_value(0.0, fin.net_debt, fin.minority_interest, fin.preferred_equity, fin.capital_leases)
