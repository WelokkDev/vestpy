# Examples

A `Trader`'s calls block until Vest confirms them. Its events arrive on vestpy's own threads,
and those threads aren't allowed to call the trader. So a bot puts events on a queue and
handles them on its own thread.

## A minimal bot

If your bot can wait a few seconds for each order, a queue is enough:

```python
import queue
from decimal import Decimal as D

from vestpy.prices import Bar
from vestpy.trade import Limits, Refused, Rejected, connect

limits = Limits(account="Account 02 Instant", max_size=D("0.0001"), max_loss=D("0.50"), max_leverage=10)
inbox = queue.Queue()

def over(trader):  # a lost tab isn't the end: vestpy carries on once it's back
    return any(r.state == "broken" and r.code != "tab_gone" for r in trader.health().reasons)

with connect(limits, prices="1m", on_event=inbox.put) as trader:  # a dry run; live=True really sends
    while not over(trader):
        try:
            event = inbox.get(timeout=1)
        except queue.Empty:
            continue
        print(event)  # bars and order updates
        if isinstance(event, Bar) and my_signal(event):
            try:
                trader.market("buy", D("0.0001"), sl=..., tp=...)
            except (Refused, Rejected) as e:  # nothing was sent, or none of it filled
                print(f"no trade: {e}")
```

`market()` returns once Vest has confirmed the fill and its stop. vestpy refuses a new entry
until the account is flat, so this loop stays at one trade at a time without tracking
anything. `Halted` isn't caught, so it stops the program: it means vestpy couldn't make sense
of the account, and you should check the page. For entries that wait for a price, see
`trader.stop()` and `trader.drop()` in `vestpy/trade/trader.py`.

## The broker

Use the broker if your bot can't block while an order is confirmed.

| File | What it is |
|---|---|
| `vest_broker.py` | Runs the `Trader` on a worker thread. You `submit()` bracket orders and read the results with `drain()`. |
| `bracket_bot.py` | A runnable bot that uses the broker, with a demo breakout signal. |

```
your bot ── submit / cancel / flatten ──▶ VestBroker ──▶ vestpy Trader ── clicks ──▶ your Vest page
         ◀──────────── drain() ─────────┘     ▲
vestpy's events (bars, fills, closes) ────────┘
```

The broker doesn't bypass any of vestpy's checks. Every order still goes through your `Limits`
and the form checks, and nothing is sent without `live=True`.

### Running the bot

Start Vest Chrome and open the market's trade page, as in the
[quick start](../README.md#quick-start). The bot has three modes:

1. **Signals only.** No login is needed and nothing is sent. It prints each finished bar and
   the entry it would arm.

   ```sh
   uv run python examples/bracket_bot.py --bars 1m
   ```

   The page's chart must be on that interval. `--bars 10s` builds bars from trades instead.

2. **Dry run.** Log in, then pass the account and its limits. For each entry, vestpy fills in
   the order form and checks it against your limits, but never submits it. An entry that
   reaches its trigger ends as `cancelled (dry run: nothing was sent)`.

   ```sh
   uv run python examples/bracket_bot.py --account "Account 02 Instant" \
       --size 0.0001 --max-loss 0.50 --max-leverage 10
   ```

   While an entry is waiting for its trigger, the form stays filled in. Don't click Buy or
   Sell on the page.

3. **Live.** Add `--live`. Start with the smallest size the market allows, on an account you
   can afford to lose, and keep an eye on it.

Ctrl+C cancels a waiting entry and closes an open trade. If vestpy halts, the bot stops
without closing anything: an open trade stays on Vest with its stop and target. If the tab
closes, the bot waits for it and carries on once the trade page is open again.

The signal is only there to exercise the order path. Each finished bar arms a buy stop one
tick above its high, with the stop loss one tick below its low and the target `--rr` times
that distance above the trigger. An entry that hasn't triggered by the next bar is cancelled.

### Using the broker in your own bot

Copy `vest_broker.py` next to your bot so you can import it.

```python
import queue
from decimal import Decimal as D

from vest_broker import Bracket, VestBroker
from vestpy.prices import Bar
from vestpy.trade import Limits, connect

limits = Limits(account="Account 02 Instant", max_size=D("0.0001"), max_loss=D("0.50"), max_leverage=10)
broker = VestBroker(on_status=print)
inbox = queue.Queue()

def listener(event):  # on vestpy's threads: queue and return
    broker.on_event(event)
    inbox.put(event)

with connect(limits, prices="1m", on_event=listener) as trader:  # a dry run; live=True really sends
    broker.start(trader)
    try:
        while True:
            try:
                event = inbox.get(timeout=0.5)
            except queue.Empty:
                event = None
            for done in broker.drain():
                ...  # entry_fill, protection_placed, stop_fill, target_fill, flatten_fill, cancelled
            if isinstance(event, Bar) and my_signal(event):
                broker.submit(Bracket("long", D("0.0001"), stop_price=..., target_price=...))
    finally:
        broker.close()
```

### How the broker behaves

- A fill always has its stop. Vest takes the stop and target as part of the entry order, and
  vestpy only reports a fill once Vest holds the stop. So `entry_fill` is always followed by
  `protection_placed`, and both levels are fixed when you submit: they can't be based on the
  fill price, and the broker doesn't move them afterwards.
- If vestpy halts, or a send doesn't get a clear answer, the bracket is marked unknown. It
  isn't reported as cancelled, and later entries are refused. `on_status` gets a line starting
  with `CRITICAL`. Check the page, then restart.
- If a position closes while the page is disconnected, Vest doesn't say how. Once the page is
  back you get a `flatten_fill` with `price` and `fee` set to None, and a `CRITICAL` line.
  Look the trade up on the page. New entries are allowed.
- A refused order arrives as a `cancelled` event with the reason. This covers vestpy's own
  checks (your limits, a price off the tick, a trigger already reached), Vest rejecting the
  order, and dry runs.
- Only one bracket runs at a time. A new one is refused while another is waiting, open or
  unknown.
- `flatten()` only closes the position this broker opened, matched by its id. Positions you
  opened by hand are left alone.
- Limit and stop-limit entries are sent as GTC and keep a partial fill (vestpy cancels the
  rest), so `entry_fill.size` can be smaller than you asked for.

## Caveats

- Bars and stop entries use different prices. Vest's chart candles appear to be built from
  the mid price, but a buy stop triggers on the ask and a sell stop on the bid. A trigger one
  tick above a bar's high may already have been reached, and vestpy refuses it in that case.
- Nothing is rounded for you. Prices and sizes must be exact `Decimal`s on the market's grid
  (`trader.instrument.book_step` is the tick), and bar prices aren't always on it. Round them
  before sending: see `levels()` in `bracket_bot.py`.
- Bars can arrive late. After the page reconnects, chart candles are held back until the
  missed ones are filled in, so they stay in order. Compare a bar's `end_ms` with the clock
  before acting on it. The bot skips bars more than 5 s old.
- Only act on `Bar` events. `History` and `Filled` contain bars from the past.
- A waiting stop entry exists only in your program. Nothing is on Vest until it triggers. See
  [Safety](../README.md#safety).

## Tests

`tests/test_examples.py` runs both files against a real `Trader` and a fake order form, so
the tests fail if vestpy's API changes.

```sh
uv run pytest tests/test_examples.py
```
