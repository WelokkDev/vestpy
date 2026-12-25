"""HealthChanged when `Trader.health()` changes: see `vestpy.trade.health` for what health says.

`HealthWatch` looks every WATCH_EVERY_S, on its own thread, and emits HealthChanged when
the state or its reasons change (the price stream's too), never because a number grew. It
tells a waiting reason only once it has lasted WAITING_HOLD_S, since in a quiet market the
price can sit still for a few seconds; a broken reason, or one clearing, it tells at once. When one wait
gives way to another it tells the new one at once, since "ready" would be wrong.
`health()` itself holds nothing back.
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable
from dataclasses import replace

from vestpy.trade.events import Emitter, HealthChanged
from vestpy.trade.health import Code, Health, Reason, State

WATCH_EVERY_S = 1.0
WAITING_HOLD_S = 5.0  # how long a waiting reason lasts before the watch tells it


class HealthWatch:
    """Looks at health every `every_s` on its own thread, and emits HealthChanged when the state
    or its reasons change. The first look is always told, as it is.

    A waiting reason counts only once every look for `hold_s` has seen it, so a price that sits
    still for a moment isn't news, alone or beside a wait already told. A broken reason counts
    at once, and so does a reason clearing.
    """

    def __init__(
        self,
        health: Callable[[], Health],
        emit: Emitter,
        *,
        every_s: float = WATCH_EVERY_S,
        hold_s: float = WAITING_HOLD_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._health = health
        self._emit = emit
        self._every_s = every_s
        self._hold_s = hold_s
        self._clock = clock
        self._since: dict[Code, float] = {}  # each waiting reason, and since when every look has seen it
        self._told: tuple[State, tuple[Code, ...], tuple[Code, ...]] | None = None
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, name="vest-health", daemon=True)

    def check(self) -> None:
        """Look once, and tell what changed. It looks in its turn among the other events, so
        HealthChanged never contradicts an event told before it: it can't say ready after a halt."""

        def changed() -> HealthChanged | None:
            health = self._lasting(self._health())
            seen = (health.state, health.codes, health.prices_codes)
            if seen == self._told:
                return None
            self._told = seen
            return HealthChanged(health)

        self._emit.emit_if(changed)

    def _lasting(self, health: Health) -> Health:
        """`health` without the waiting reasons that haven't lasted `hold_s` yet. At the first look
        nothing is held back."""
        now = self._clock()
        new = now - self._hold_s if self._told is None else now
        waits = [r for r in (*health.reasons, *health.prices) if r.state == "waiting"]
        self._since = {r.code: self._since.get(r.code, new) for r in waits}

        def held(r: Reason) -> bool:
            return r.state != "waiting" or now - self._since[r.code] >= self._hold_s

        prices = tuple(r for r in health.prices if held(r))
        if health.state != "waiting":
            return replace(health, prices=prices)
        lasted = tuple(r for r in health.reasons if held(r))
        if not lasted and self._told is not None and self._told[0] != "ready":
            lasted = health.reasons
        return replace(health, state="waiting" if lasted else "ready", reasons=lasted, prices=prices)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(5)

    def _run(self) -> None:
        while True:
            try:
                self.check()
            except Exception as e:  # health reads plain values; this is the last resort
                print(f"vestpy: the health watch raised {type(e).__name__}: {e}", file=sys.stderr)
            if self._stopping.wait(self._every_s):
                return
