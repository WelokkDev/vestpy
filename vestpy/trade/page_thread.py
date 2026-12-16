"""The one thread that touches the page. Playwright works only on the thread that started it."""

from __future__ import annotations

import queue
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass

from vestpy.session import now_ms

EVERY_S = 0.05  # how often `idle` runs when nothing wakes the thread
SLOW_STEP_MS = 250  # an idle step this slow is told to `on_step`; every job is

# doing, the job, how to fail it unrun, when it was queued (ms)
type _Queued = tuple[str, Callable[[], None], Callable[[BaseException], None], int]
# doing, when queued (None for an idle step), started, ended: this machine's clock in ms
type OnStep = Callable[[str, int | None, int, int], None]


@dataclass(slots=True)
class PageStats:
    """What the thread did since the last `take_stats`."""

    idle_steps: int = 0
    idle_ms: int = 0
    idle_max_ms: int = 0
    jobs: int = 0
    job_wait_max_ms: int = 0
    job_run_max_ms: int = 0


class PageThread:
    """Runs jobs one at a time, and `idle` between them: after each wake, or every `every_s`.

    `busy` says what it is on and for how long, to any thread, without waiting its turn.
    However the thread ends, a job still queued fails rather than waits for it forever.
    """

    def __init__(
        self,
        *,
        every_s: float = EVERY_S,
        clock: Callable[[], float] = time.monotonic,
        wall_ms: Callable[[], int] = now_ms,
    ) -> None:
        self.idle: Callable[[], None] = lambda: None
        self.idle_doing = "idle"  # what `busy` calls the idle step
        self.on_step: OnStep | None = None  # told every job and every slow idle step, on this thread
        self._wall_ms = wall_ms
        self._stats = PageStats()
        self._stats_lock = threading.Lock()
        self._every_s = every_s
        self._clock = clock
        self._jobs: queue.SimpleQueue[_Queued] = queue.SimpleQueue()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._lock = threading.Lock()  # no job is queued once stopping is set
        self._gone: threading.Event | None = None  # set if the running job's caller stopped waiting
        self._on: tuple[str, float] | None = None  # the step running and when it began, written whole
        self._thread = threading.Thread(target=self._run, name="vest-page", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def on_it(self) -> bool:
        return threading.current_thread() is self._thread

    def run[T](self, job: Callable[[], T], *, doing: str = "a call") -> T:
        """Run `job` on the page's thread and wait for it. On that thread already, run it now.

        `doing` names it for `busy`. If the wait is interrupted (Ctrl-C), the job carries on,
        but `abandoned` tells it. RuntimeError if the thread isn't running, or ends first.
        """
        if self.on_it():
            return job()
        done: Future[T] = Future()
        gone = threading.Event()

        def work() -> None:
            self._gone = gone
            try:
                done.set_result(job())
            except BaseException as e:
                done.set_exception(e)
            finally:
                self._gone = None

        with self._lock:
            if not self.running():
                raise RuntimeError("the page thread isn't running")
            self._jobs.put((doing, work, done.set_exception, self._wall_ms()))
        self._wake.set()
        try:
            return done.result()
        except BaseException:
            gone.set()
            raise

    def abandoned(self) -> bool:
        """On the page's thread: the caller of the job now running has stopped waiting for it."""
        gone = self._gone
        return gone is not None and gone.is_set()

    def running(self) -> bool:
        """Whether it still takes jobs: started, not told to stop, and not dead. Takes no lock."""
        return self._thread.is_alive() and not self._stopping.is_set()

    def busy(self) -> tuple[str, float] | None:
        """What the thread is on and for how many seconds, or None between steps. Takes no lock."""
        on = self._on
        return None if on is None else (on[0], self._clock() - on[1])

    def wake(self) -> None:
        self._wake.set()

    def take_stats(self) -> PageStats:
        """What it did since the last call, from any thread."""
        with self._stats_lock:
            stats, self._stats = self._stats, PageStats()
        return stats

    def stop(self, timeout_s: float = 30.0) -> None:
        """Finish the jobs already queued, then end."""
        with self._lock:
            self._stopping.set()
        self._wake.set()
        if self._thread.is_alive() and not self.on_it():
            self._thread.join(timeout_s)

    def _step(self, doing: str, step: Callable[[], None], queued_ms: int | None = None) -> None:
        self._on = (doing, self._clock())
        started = self._wall_ms()
        try:
            step()
        finally:
            self._on = None
            self._timed(doing, queued_ms, started, self._wall_ms())

    def _timed(self, doing: str, queued_ms: int | None, started: int, ended: int) -> None:
        took = ended - started
        with self._stats_lock:
            s = self._stats
            if queued_ms is None:
                s.idle_steps += 1
                s.idle_ms += took
                s.idle_max_ms = max(s.idle_max_ms, took)
            else:
                s.jobs += 1
                s.job_wait_max_ms = max(s.job_wait_max_ms, started - queued_ms)
                s.job_run_max_ms = max(s.job_run_max_ms, took)
        on_step = self.on_step
        if on_step is None or (queued_ms is None and took < SLOW_STEP_MS):
            return
        try:
            on_step(doing, queued_ms, started, ended)
        except Exception as e:  # telling must never stop the page's thread
            print(f"vestpy: the page thread's on_step raised {type(e).__name__}: {e}", file=sys.stderr)

    def _run(self) -> None:
        try:
            self._loop()
        finally:  # stopped or died: nothing will run a job still queued
            self._refuse_the_rest()

    def _refuse_the_rest(self) -> None:
        with self._lock:  # from here `run` refuses, so the queue can only shrink
            self._stopping.set()
        while True:
            try:
                _doing, _work, refuse, _queued = self._jobs.get_nowait()
            except queue.Empty:
                return
            refuse(RuntimeError("the page thread stopped before running this call"))

    def _loop(self) -> None:
        while True:
            self._wake.wait(self._every_s)
            self._wake.clear()
            stopping = self._stopping.is_set()
            while True:
                try:
                    doing, work, _refuse, queued = self._jobs.get_nowait()
                except queue.Empty:
                    break
                self._step(doing, work, queued)
            if stopping:
                return
            try:
                self._step(self.idle_doing, self.idle)
            except Exception as e:  # `idle` handles its own errors; this is the last resort
                print(f"vestpy: the page thread's idle step raised {type(e).__name__}: {e}", file=sys.stderr)
