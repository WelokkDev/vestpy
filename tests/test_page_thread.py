from __future__ import annotations

import os
import signal
import threading
import time

import pytest

from vestpy.trade.page_thread import PageThread


def _started(every_s: float = 0.05) -> PageThread:
    thread = PageThread(every_s=every_s)
    thread.start()
    return thread


def _boom() -> None:
    raise ValueError("boom")


def test_a_job_runs_on_the_page_thread_and_returns_or_raises_to_the_caller() -> None:
    thread = _started()
    try:
        assert thread.run(threading.current_thread).name == "vest-page"
        with pytest.raises(ValueError, match="boom"):
            thread.run(_boom)
        assert thread.run(lambda: thread.run(lambda: 7)) == 7  # already on it: runs at once
    finally:
        thread.stop()


def test_a_job_whose_caller_gave_up_can_tell() -> None:
    thread = _started()
    started, go, seen = threading.Event(), threading.Event(), list[bool]()

    def job() -> None:
        started.set()
        go.wait(2)
        seen.append(thread.abandoned())

    threading.Thread(target=lambda: started.wait(2) and os.kill(os.getpid(), signal.SIGINT)).start()
    with pytest.raises(KeyboardInterrupt):
        thread.run(job)
    go.set()
    thread.run(lambda: None)
    thread.stop()
    assert seen == [True] and not thread.abandoned()


def test_idle_runs_when_woken() -> None:
    thread = PageThread(every_s=60)
    woken = threading.Event()
    thread.idle = woken.set
    thread.start()
    try:
        thread.wake()
        assert woken.wait(2)
    finally:
        thread.stop()


def test_an_idle_step_that_raises_does_not_end_the_thread(capsys: pytest.CaptureFixture[str]) -> None:
    thread = _started()
    thread.idle = _boom
    try:
        thread.wake()
        assert thread.run(lambda: 5) == 5
        assert thread.run(lambda: 6) == 6
    finally:
        thread.stop()
    assert "idle step raised ValueError: boom" in capsys.readouterr().err


def test_stop_finishes_the_queued_jobs_then_takes_no_more() -> None:
    thread = _started(every_s=60)
    started, release, results = threading.Event(), threading.Event(), list[str]()

    def first() -> str:
        started.set()
        release.wait(2)
        return "first"

    callers = [threading.Thread(target=lambda: results.append(thread.run(first)))]
    callers[0].start()
    assert started.wait(2)
    callers.append(threading.Thread(target=lambda: results.append(thread.run(lambda: "second"))))
    callers[1].start()
    time.sleep(0.1)  # the second job is queued behind the first
    callers.append(threading.Thread(target=thread.stop))
    callers[2].start()
    release.set()
    for caller in callers:
        caller.join(2)
    assert sorted(results) == ["first", "second"]  # the two callers may wake in either order
    with pytest.raises(RuntimeError, match="isn't running"):
        thread.run(lambda: 1)


def test_it_says_what_it_is_on_and_for_how_long() -> None:
    now = [100.0]
    thread = PageThread(every_s=60, clock=lambda: now[0])
    thread.start()
    started, release = threading.Event(), threading.Event()

    def job() -> None:
        started.set()
        release.wait(2)

    caller = threading.Thread(target=lambda: thread.run(job, doing="closing"))
    try:
        assert thread.busy() is None
        caller.start()
        assert started.wait(2)
        now[0] += 7
        assert thread.busy() == ("closing", 7)
    finally:
        release.set()
        caller.join(2)
        thread.stop()
    assert thread.busy() is None


def test_its_idle_step_is_named_too() -> None:
    thread = PageThread(every_s=60, clock=lambda: 0.0)
    thread.idle_doing = "the working entry"
    seen: list[tuple[str, float] | None] = []
    looked = threading.Event()

    def idle() -> None:
        seen.append(thread.busy())
        looked.set()

    thread.idle = idle
    thread.start()
    try:
        thread.wake()
        assert looked.wait(2)
    finally:
        thread.stop()
    assert seen[0] == ("the working entry", 0)


def test_it_says_whether_it_still_takes_jobs() -> None:
    thread = PageThread()
    assert not thread.running()  # not started
    thread.start()
    assert thread.running()
    thread.stop()
    assert not thread.running()


class _Fatal(BaseException):
    """Gets past the idle step's `except Exception`: one way the thread could die."""


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_call_queued_as_the_thread_dies_fails_instead_of_waiting_forever() -> None:
    thread = PageThread(every_s=60)
    in_idle, release = threading.Event(), threading.Event()

    def idle() -> None:
        in_idle.set()
        release.wait(2)
        raise _Fatal("gone")

    thread.idle = idle
    thread.start()
    thread.wake()
    assert in_idle.wait(2)
    failed: list[str] = []

    def call() -> None:
        try:
            thread.run(lambda: 1)
        except RuntimeError as e:
            failed.append(str(e))

    caller = threading.Thread(target=call, daemon=True)
    caller.start()
    time.sleep(0.1)  # the call is queued behind the idle step
    release.set()
    caller.join(2)
    assert not caller.is_alive() and failed == ["the page thread stopped before running this call"]
    thread.stop()  # waits until it has finished dying, so pytest hears why during this test
    with pytest.raises(RuntimeError, match="isn't running"):
        thread.run(lambda: 2)
