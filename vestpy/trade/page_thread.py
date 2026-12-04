"""The one thread that touches the page. Playwright works only on the thread that started it."""

from __future__ import annotations

import queue
import sys
import threading
from collections.abc import Callable
from concurrent.futures import Future

EVERY_S = 0.05  # how often `idle` runs when nothing wakes the thread


class PageThread:
    """Runs jobs one at a time, and `idle` between them: after each wake, or every `every_s`."""

    def __init__(self, *, every_s: float = EVERY_S) -> None:
        self.idle: Callable[[], None] = lambda: None
        self._every_s = every_s
        self._jobs: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._lock = threading.Lock()  # no job is queued once stopping is set
        self._gone: threading.Event | None = None  # set if the running job's caller stopped waiting
        self._thread = threading.Thread(target=self._run, name="vest-page", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def on_it(self) -> bool:
        return threading.current_thread() is self._thread

    def run[T](self, job: Callable[[], T]) -> T:
        """Run `job` on the page's thread and wait for it. On that thread already, run it now.

        If the wait is interrupted (Ctrl-C), the job carries on, but `abandoned` tells it.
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
            if self._stopping.is_set() or not self._thread.is_alive():
                raise RuntimeError("the page thread isn't running")
            self._jobs.put(work)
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

    def wake(self) -> None:
        self._wake.set()

    def stop(self, timeout_s: float = 30.0) -> None:
        """Finish the jobs already queued, then end."""
        with self._lock:
            self._stopping.set()
        self._wake.set()
        if self._thread.is_alive() and not self.on_it():
            self._thread.join(timeout_s)

    def _run(self) -> None:
        while True:
            self._wake.wait(self._every_s)
            self._wake.clear()
            stopping = self._stopping.is_set()
            while True:
                try:
                    work = self._jobs.get_nowait()
                except queue.Empty:
                    break
                work()
            if stopping:
                return
            try:
                self.idle()
            except Exception as e:  # `idle` handles its own errors; this is the last resort
                print(f"vestpy: the page thread's idle step raised {type(e).__name__}: {e}", file=sys.stderr)
