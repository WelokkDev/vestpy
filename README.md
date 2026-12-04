# vestpy

> **Work in progress.** Early and incomplete: commands, file formats and the
> Python API can change without notice. Don't rely on it for live trading.

[Vest Markets](https://next.vestmarkets.com) from Python, through a Vest page open in your
own Chrome: record the prices it receives, and place orders by filling in its form.

Unofficial, and not affiliated with Vest. Check Vest's terms before using it.

## Quick start

Needs macOS, Google Chrome and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/WelokkDev/vestpy.git
cd vestpy
uv sync
uv run python -m vestpy.chrome              # opens a separate Chrome window
# open an NQ chart on next.vestmarkets.com in that window, then:
uv run python -m vestpy.record --minutes 2  # record
uv run python -m vestpy.record.show         # show what today's recordings hold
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

## Layout

| | |
|---|---|
| `vestpy/record/` | Record prices to raw drop files, and read them back |
| `vestpy/trade/` | Rules, the order form, the account feed and the trader |
| `vestpy/` | What both use: Chrome, message formats, markets, paths |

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
- Vest has no stop entries, so vestpy holds them and clicks at the trigger. Until
  then nothing is on Vest: if your program or Chrome stops, the entry is missed.

## Development

```sh
uv run ruff check
uv run pyright
uv run pytest
uv run pytest -m browser  # the order form, in a throwaway Chrome (about a minute)
```

## License

[MIT](LICENSE)
