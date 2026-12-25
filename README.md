# vestpy

> **Version 0.1.** Commands, file formats and the Python API can still change
> without notice.

Vest's prop accounts ([Vest Capital](https://docs.vestmarkets.com/vest-capital/overview)) have
no API, in the evaluation or once funded. vestpy lets a Python program trade on one through a
[Vest Markets](https://next.vestmarkets.com) page open in your own Chrome: it streams or
records the prices the page receives, and places orders by filling in the page's order form.


Unofficial, and not affiliated with Vest. Check Vest's terms before using it.

## Quick start

Needs macOS or Windows, Google Chrome and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/WelokkDev/vestpy.git
cd vestpy
uv sync
uv run python -m vestpy.chrome              # opens a separate Chrome window
# on macOS, open an NQ chart on next.vestmarkets.com in that window (Windows opens it), then:
uv run python -m vestpy.record --minutes 2  # record
uv run python -m vestpy.record.show         # show what today's recordings hold
uv run python -m vestpy.prices --bars 5m    # or --ticks: live prices in the terminal, nothing saved
```

Recordings go to `~/.vestpy/drop`. To change that, copy `vestpy.example.toml` to
`vestpy.toml`, or set `VESTPY_DATA_PATH`.

From Python:

```python
from datetime import datetime, timedelta

from vestpy.paths import data_path
from vestpy.record import read_drop, record
from vestpy.session import ET

done = record(["NDX-USD-PERP"], data_path(), until=datetime.now(ET) + timedelta(minutes=2))
lines, damaged = read_drop(done.path)
```

Vest's page sends prints only while its **Trades** tab is open, so leave it open.

### Markets

Name the market as the page shows it: `market="NAS100-PERP"` (the default) or `"BTC-PERP"`,
with its tab open at `/trade/<name>`. vestpy reads the rest (Vest's symbol, the price tick,
the size step, the fee) from the market list the page downloads when the tab is refreshed,
read back from Chrome, so nothing about a market is typed into vestpy, and it makes no extra
requests to Vest. It refuses if no tab is on that market or Vest lists no such market.

### Orders

Log in to Vest in that window, then name the account and what an order may risk:

```python
from decimal import Decimal as D

from vestpy.trade import Limits, connect

limits = Limits(account="Account 02 Instant", max_size=D("0.0001"), max_loss=D("0.10"), max_leverage=10)
with connect(limits) as trader:  # a dry run; live=True really sends
    print(trader.health())  # ready, waiting or broken, and why
    print(trader.market("buy", D("0.0001"), sl=D("27000"), tp=D("27400")))
```

Without `live=True` vestpy fills the form, checks it against what you asked and against your
limits, then clears it: nothing is sent. Live, `market()` returns once Vest has confirmed the
fill and holds its stop. The levels above are placeholders: put the stop and the target either
side of the current price, on the market's tick, or vestpy refuses the order and says why.

`limit()`, `stop()` and `stop_limit()` take the same stop and target. One entry works at a
time, and only from flat. The `uv sync` above installs Playwright, which drives the page; a
plain install needs the `trade` extra. For a bot, see [`examples/`](examples/README.md).

### Live prices

Off by default, and nothing is saved. One setting picks what comes, as events:

| Setting | Events | Needs on the page |
|---|---|---|
| `"ticks"` | `Quote` on every bid/ask change, `TapePrint` on every trade | Trades tab (clicked for you) |
| `"1m"` `"5m"` … `"1d"` | `History` first (the ~500 candles the chart loads), then `Bar`: Vest's own chart candles, as the chart finishes them | The chart on that interval |
| `"1s"` `"10s"` `"2m"` … | `Bar`: built from trades, whole intervals only | Trades tab (clicked for you) |

```python
from vestpy.prices import watch            # prices only: no login, no orders
with watch("5m", market="BTC-PERP", on_event=inbox.put):
    ...

from vestpy.trade import connect           # or beside the trader
with connect(limits, prices="5m", on_event=inbox.put) as trader:
    ...
```

The history is read back from Chrome as the page loads, so vestpy makes no extra requests to Vest.
Both refresh the tab once to read the market list; `connect` refreshes it once more anyway,
and `watch` only with `history=True` (`--history` in the terminal). Someone else's refresh
could land in the middle of a trader's click, so a trader holds its tab for as long as it is
connected: `watch` and a second `connect` on that tab refuse instead of refreshing it. Get
prices beside a trader from `connect(prices=...)`. Vest has no history for bars built from trades.

When the page reconnects, what went unheard is filled where Vest keeps it, and reported where
it doesn't. Chart candles missed while the chart's channel was off come as one `Filled`, from
the chart's next candle download; the candles after them wait for it, so bars stay in order.
If the page doesn't load the chart's candles again by itself within 5 s, `connect` refreshes
the tab once, only once the account is checked; candles still not loaded within a minute are
reported as `Missing`, and the bars carry on. It never refreshes with an entry working, a
position or order open, or the trader halted, and `watch` never refreshes: then the hole is
reported as `Missing` after 5 s. Trades, and bars built from them, can't be had again: they
come as `Missing`, naming the span that went unheard.

Health (`HealthChanged`, `trader.health()`) says when prices stop and why: the Trades tab
closed (vestpy clicks it again, never while an entry is working), the chart on another
interval (set it yourself), or the page left the trade page. The stream's own troubles sit
apart, in `health.prices`, so they never hide the trader's. Listeners hear ticks on the
thread that keeps the bid/ask, so queue them; `connect`'s default printer leaves them out. Vest's chart candles look built
from the mid price, not from trades.

## Layout

| | |
|---|---|
| `vestpy/prices/` | Live prices as events: ticks, chart candles, or bars built from trades |
| `vestpy/record/` | Record prices to raw drop files, and read them back |
| `vestpy/trade/` | Rules, the order form, the account feed and the trader |
| `vestpy/` | What both use: Chrome, message formats, markets, paths |
| [`examples/`](examples/README.md) | A bracket-order broker over the trader, and a bot to run on it |

## Before trading live

Test your strategy on a small account first. vestpy works through a browser page, so its
speed depends on your machine, and that affects your fills.

On a MacBook Pro (M5 Pro), prices arrived a median of 13 to 26 ms after Vest stamped them,
and an order took about 2 s from decision to confirmed fill. Latency varies from machine to
machine, so measure it on yours: `connect(timing=True)` reports how long each trader call
takes.

## Safety

- **Chrome's debugging port has no password.** While that window is open, any
  program on your computer can control it. Prices load without logging in, so
  record logged out and close the window afterwards.
- The recorder saves public prices only and drops account messages. It stops
  listening to a tab that leaves Vest. It sends nothing to Vest, except refreshing
  a tab once if it receives nothing.
- Placing orders needs you logged in, so use that window for nothing else and log
  out afterwards. Nothing is sent without `live=True`, every entry carries a stop,
  and anything unexplained halts it. It can still lose money.
- **Vest changes its page without notice**, and vestpy's tests run against a saved
  copy of it. When a button or a message is no longer what vestpy expects, it stops
  instead of guessing: the order isn't sent, and the trader halts. That can happen
  in the middle of a session, so don't leave it unwatched.
- Vest has no stop entries, so vestpy holds them and clicks at the trigger. Until
  then nothing is on Vest: if your program or Chrome stops, the entry is missed. If
  the page reconnects meanwhile, the entry waits; once the account is checked, a fresh
  price past the trigger drops it, never sent late (`Passed`), and one short of it
  keeps it armed (`StillArmed`). A trigger crossed and crossed back while the page was
  disconnected can't be seen.
- If the tab closes or crashes, or Chrome restarts, nothing is watched or clicked
  until there is a tab again; stops and targets already on Vest stay there. Reopen
  the market's page yourself, or vestpy opens it, or reloads a crashed one, once Chrome
  has been running without it for 10 s. Once the page shows the trader's account, vestpy
  refreshes it, checks positions against what Vest lists (`Resynced`) and carries on. If
  the page is on another account, also after that refresh, vestpy waits until you switch
  it back. Health is `waiting` for the first minute (`tab_lost`), then `broken`
  (`tab_gone`) until the tab is back. An armed stop entry waits as above, however long
  that takes; to give up on it sooner, call `drop`, which works without a tab (`flatten`
  drops it too, and refuses the rest). A limit resting on Vest halts the trader, since
  its fill would go unseen. `watch` doesn't look for a lost tab.
- A computer that sleeps drops the page's connections: nothing is watched or
  clicked until it wakes. So on macOS and
  Windows `connect()` keeps it from idle-sleeping, as `caffeinate -i` does on a
  Mac (the display may still turn off). Closing the lid still sleeps a Mac: keep
  it open, and plugged in. A Windows laptop sleeps on a closed lid too, unless
  Power Options say "When I close the lid: Do nothing".

## Development

```sh
uv run ruff check
uv run pyright
uv run pytest
uv run pytest -m browser  # the order form, in a throwaway Chrome (about a minute)
```

## License

[MIT](LICENSE)
