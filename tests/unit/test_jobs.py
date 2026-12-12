"""The background worker: bounded, single-flight, never blocks the caller."""

from __future__ import annotations

import io
import sys
import threading
import time

from cond.errors import ConanError
from cond.jobs import BACKUP, BackgroundWorker
from cond.log import Logger


def _worker(**kwargs) -> BackgroundWorker:
    return BackgroundWorker(Logger("error", stream=io.StringIO()), **kwargs)


def test_job_runs_returns_a_result_and_clears_busy() -> None:
    worker = _worker()
    worker.start()
    try:
        assert worker.submit(BACKUP, lambda: 41 + 1) is True
        assert worker.wait_idle(2.0) is True
        results = worker.poll()
        assert [(result.kind, result.ok, result.value) for result in results] == [(BACKUP, True, 42)]
        assert worker.busy is False
        assert worker.stats()["completed"] == 1
    finally:
        worker.stop(2.0)


def test_second_job_is_refused_while_one_runs() -> None:
    worker = _worker()
    release = threading.Event()
    started = threading.Event()

    def blocking() -> str:
        started.set()
        release.wait(2.0)
        return "first"

    worker.start()
    try:
        assert worker.submit(BACKUP, blocking) is True
        assert started.wait(1.0)
        assert worker.submit(BACKUP, lambda: "second") is False, "single-flight"
        release.set()
        assert worker.wait_idle(2.0)
        assert [result.value for result in worker.poll()] == ["first"]
    finally:
        release.set()
        worker.stop(2.0)


def test_submit_returns_immediately_even_for_a_slow_job() -> None:
    worker = _worker()
    release = threading.Event()
    worker.start()
    try:
        started = time.monotonic()
        assert worker.submit(BACKUP, lambda: release.wait(2.0)) is True
        assert time.monotonic() - started < 0.2, "scheduling must not run the job inline"
        assert worker.busy is True
        release.set()
        assert worker.wait_idle(2.0)
    finally:
        release.set()
        worker.stop(2.0)


def test_errors_are_captured_not_raised_in_the_worker() -> None:
    worker = _worker()
    worker.start()
    try:
        def conan_error() -> None:
            raise ConanError("steam is down")

        assert worker.submit(BACKUP, conan_error) is True
        assert worker.wait_idle(2.0)
        result = worker.poll()[0]
        assert result.ok is False
        assert result.error == "steam is down"

        assert worker.submit(BACKUP, lambda: (_ for _ in ()).throw(RuntimeError("boom"))) is True
        assert worker.wait_idle(2.0)
        assert "RuntimeError" in (worker.poll()[0].error or "")
        assert worker.stats()["failed"] == 2
    finally:
        worker.stop(2.0)


def test_stop_is_bounded_and_refuses_new_work() -> None:
    worker = _worker()
    worker.start()
    assert worker.stop(2.0) is True
    assert worker.submit(BACKUP, lambda: 1) is False


def test_results_are_bounded_and_drop_the_oldest() -> None:
    worker = _worker(max_results=1)
    worker.start()
    try:
        assert worker.submit(BACKUP, lambda: "old") is True
        assert worker.wait_idle(2.0)
        assert worker.submit(BACKUP, lambda: "new") is True
        assert worker.wait_idle(2.0)
        results = worker.poll()
        assert [result.value for result in results] == ["new"]
    finally:
        worker.stop(2.0)


def test_a_job_raising_system_exit_does_not_wedge_the_worker() -> None:
    """A non-Exception escape must still publish a failure and free the slot."""
    worker = _worker()
    worker.start()
    try:
        assert worker.submit(BACKUP, lambda: sys.exit("boom")) is True
        assert worker.wait_idle(2.0) is True, "the in-flight slot must be released"
        results = worker.poll()
        assert results and results[0].ok is False
        assert worker.busy is False
        assert worker.submit(BACKUP, lambda: 7) is True, "the worker must survive the job"
        assert worker.wait_idle(2.0) is True
        assert [result.value for result in worker.poll()] == [7]
    finally:
        worker.stop(2.0)


def test_wait_idle_waits_until_the_result_is_published() -> None:
    """``wait_idle`` covers the clear-then-publish window; the order is checked too."""
    worker = _worker()
    entered = threading.Event()
    release = threading.Event()
    original_push = worker._push

    def blocking_push(result):
        entered.set()
        release.wait(2.0)
        original_push(result)

    worker._push = blocking_push
    worker.start()
    try:
        assert worker.submit(BACKUP, lambda: "done") is True
        assert entered.wait(2.0)
        assert worker.current is None, "the slot is cleared before the result is published"
        assert worker.wait_idle(0.1) is False, "a completion is not idle until it is published"
    finally:
        release.set()
    assert worker.wait_idle(2.0) is True
    assert [result.value for result in worker.poll()] == ["done"]
    worker.stop(2.0)


def test_repeated_stop_start_cycles_do_not_swallow_the_next_job() -> None:
    worker = _worker()
    worker.start()
    assert worker.stop(2.0) is True
    assert worker.stop(2.0) is True, "stop is idempotent"
    worker.start()
    try:
        assert worker.submit(BACKUP, lambda: "after-restart") is True
        assert worker.wait_idle(2.0) is True
        assert [result.value for result in worker.poll()] == ["after-restart"]
    finally:
        worker.stop(2.0)


def test_evicted_results_are_reported_and_logged() -> None:
    stream = io.StringIO()
    dropped: list = []
    worker = BackgroundWorker(
        Logger("info", stream=stream),
        max_results=1,
        on_drop=dropped.append,
    )
    worker.start()
    try:
        for value in ("one", "two", "three"):
            assert worker.submit(BACKUP, lambda value=value: value) is True
            assert worker.wait_idle(2.0) is True
        assert [result.value for result in worker.poll()] == ["three"]
        assert [result.value for result in dropped] == ["one", "two"]
        assert "dropped" in stream.getvalue(), "an evicted result is never silent"
    finally:
        worker.stop(2.0)
