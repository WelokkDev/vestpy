"""Place orders through your own logged-in Vest page. Needs Playwright: `uv sync --extra trade`.

    from decimal import Decimal as D
    from vestpy.trade import Limits, connect

    limits = Limits(account="Account 02 Instant", max_size=D("0.0001"), max_loss=D("0.10"), max_leverage=10)
    with connect(limits) as trader:  # a dry run; live=True really sends
        print(trader.health())  # ready, waiting or broken, and why
        trader.market("buy", D("0.0001"), sl=D("27000"), tp=D("27400"))
        waiting = trader.stop("buy", D("0.0001"), D("27250"), sl=D("27200"), tp=D("27350"))
        trader.wait_filled(waiting, 600)

Events (`vestpy.trade.events`) report each step, and what Vest says about the account.
`connect(limits, prices="5m")` adds Vest's live prices to them, "ticks" or bars: see `vestpy.prices`.
"""

from vestpy.trade.connect import connect
from vestpy.trade.health import Health
from vestpy.trade.rules import Entry, Limits, Passed, Refused, Ticket
from vestpy.trade.trader import Halted, Rejected, Trader

__all__ = ["Entry", "Halted", "Health", "Limits", "Passed", "Refused", "Rejected", "Ticket", "Trader", "connect"]
