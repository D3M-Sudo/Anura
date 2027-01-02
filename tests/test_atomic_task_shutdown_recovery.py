"""Regression tests for partial shutdown and callback lifecycle reporting."""

import multiprocessing
from multiprocessing.connection import wait
import threading
import time

import pytest

pytest.importorskip("gi")

from gi.repository import GLib

from anura.core.atomic_task_manager import AtomicTaskManager
from anura.core.task_record import CallbackState, GenerationState, PoolGeneration, Reaper


def pump_until(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    context = GLib.MainContext.default()
    tick = threading.Event()
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError("GLib dispatch deadline")
        if context.pending():
            context.iteration(False)
        else:
            tick.wait(0.001)


@pytest.mark.parametrize("failure_type", [RuntimeError, OSError])
def test_reaper_start_failure_preserves_shutdown_and_can_retry(monkeypatch, failure_type):
    manager = AtomicTaskManager()
    entered, release = threading.Event(), threading.Event()
    real_start = threading.Thread.start
    attempts = []

    def start(thread):
        if thread.name == "AnuraReaper":
            attempts.append(thread)
            if len(attempts) <= 2:
                raise failure_type("controlled reaper start failure")
        return real_start(thread)

    def work():
        entered.set()
        release.wait(10)

    try:
        manager._get_process_executor()
        generation = manager._pool_generation
        process = generation.process_manager._process
        task = manager.execute(work, lane="blocked")
        record = manager._task_records[task]
        assert entered.wait(5)
        monkeypatch.setattr(threading.Thread, "start", start)
        assert manager.shutdown() is None
        assert record.cancellable.is_cancelled()
        assert record.cancellation_receipt.local_signal_sent
        assert generation in manager._reaper.generations()
        assert generation.state is GenerationState.RETAINED
        assert generation.process_manager is not None and process.is_alive()
        report = manager.last_shutdown_report()
        assert not report.termination_proven
        assert any("controlled reaper start failure" in w for w in report.warnings)
        manager.shutdown()
        assert generation.state is GenerationState.RETAINED
        assert not manager.last_shutdown_report().termination_proven
        manager.shutdown()
        deadline = time.monotonic() + 10
        tick = threading.Event()
        while generation.state is not GenerationState.TERMINATED and time.monotonic() < deadline:
            tick.wait(min(0.01, max(0, deadline - time.monotonic())))
        assert generation.state is GenerationState.TERMINATED
        assert not manager._reaper.generations()
        assert wait([process.sentinel], timeout=5)
        assert process.exitcode == 0
        assert len(attempts) == 3
    finally:
        release.set()
        manager.shutdown_and_drain(10)
        manager._reaper.stop()
        pump_until(lambda: not manager._task_records)


def test_shutdown_report_distinguishes_running_callback_from_workers():
    manager = AtomicTaskManager()
    entered, release = threading.Event(), threading.Event()
    reports = []

    def callback(_value):
        entered.set()
        release.wait(10)

    def close():
        if entered.wait(5):
            try:
                reports.append(manager.shutdown_and_drain(2))
            finally:
                release.set()

    task = manager.execute(lambda: 42, callback=callback)
    record = manager._task_records[task]
    record.future.result(5)
    closer = threading.Thread(target=close)
    closer.start()
    try:
        pump_until(lambda: task not in manager._task_records)
    finally:
        release.set()
        closer.join(10)
        manager.shutdown_and_drain(10)
    assert not closer.is_alive() and reports
    report = reports[0]
    assert report.termination_proven
    assert report.active_callbacks == 1
    assert report.pending_tasks == 1
    assert report.outcome != "clean"
    assert record.callback_reservation.state is CallbackState.COMPLETED
    final = manager.shutdown_and_drain()
    assert final.active_callbacks == 0 and final.pending_tasks == 0
    assert final.outcome == "clean"


def test_thread_executor_shutdown_failure_is_retried(monkeypatch):
    manager = AtomicTaskManager()
    entered, release = threading.Event(), threading.Event()
    attempts = []
    shutdown = None

    def work():
        entered.set()
        release.wait(10)

    try:
        manager.execute(work)
        assert entered.wait(5)
        executor = manager._executor
        shutdown = executor.shutdown

        def fail_once(**kwargs):
            attempts.append(kwargs)
            if len(attempts) == 1:
                raise RuntimeError("controlled thread shutdown failure")
            return shutdown(**kwargs)

        monkeypatch.setattr(executor, "shutdown", fail_once)
        assert manager.shutdown() is None
        assert not manager.last_shutdown_report().termination_proven
        assert any("controlled thread shutdown failure" in w for w in manager.last_shutdown_report().warnings)
        assert manager.shutdown() is None
        assert len(attempts) == 2
        release.set()
        assert manager.shutdown_and_drain(10).termination_proven
    finally:
        release.set()
        if manager._executor is not None:
            manager._executor.shutdown(wait=True)
        elif shutdown is not None:
            shutdown(wait=True)
        pump_until(lambda: not manager._task_records)


def test_concurrent_shutdown_claims_thread_executor_once(monkeypatch):
    manager = AtomicTaskManager()
    entered, release = threading.Event(), threading.Event()
    manager.execute(lambda: None)
    executor = manager._executor
    shutdown = executor.shutdown
    attempts = []

    def blocked_shutdown(**kwargs):
        attempts.append(kwargs)
        entered.set()
        assert release.wait(5)
        return shutdown(**kwargs)

    monkeypatch.setattr(executor, "shutdown", blocked_shutdown)
    closer = threading.Thread(target=manager.shutdown)
    closer.start()
    try:
        assert entered.wait(5)
        assert manager.shutdown() is None
        assert len(attempts) == 1
        assert not manager.last_shutdown_report().termination_proven
    finally:
        release.set()
        closer.join(10)
        shutdown(wait=True)
    assert not closer.is_alive()
    assert manager.shutdown_and_drain(10).termination_proven
    pump_until(lambda: not manager._task_records)


def test_shutdown_report_counts_queued_callback(monkeypatch):
    manager = AtomicTaskManager()
    queued = threading.Event()
    schedule = manager._schedule_dispatch

    def observe_schedule(*args):
        schedule(*args)
        queued.set()

    monkeypatch.setattr(manager, "_schedule_dispatch", observe_schedule)
    task = manager.execute(lambda: 42, callback=lambda _value: None)
    try:
        assert queued.wait(5)
        report = manager.shutdown_and_drain(0)
        assert report.pending_callbacks == 1
        assert report.active_callbacks == 0
        assert report.pending_tasks == 1
        assert report.outcome != "clean"
        pump_until(lambda: task not in manager._task_records)
        final = manager.shutdown_and_drain(10)
        assert final.pending_callbacks == 0 and final.pending_tasks == 0
        assert final.outcome == "clean"
    finally:
        manager.shutdown_and_drain(10)


@pytest.mark.parametrize("fail_after_shutdown", [False, True])
def test_reaper_retries_failed_unused_executor_shutdown(monkeypatch, fail_after_shutdown):
    from concurrent.futures import ProcessPoolExecutor

    ctx = multiprocessing.get_context("spawn")
    sync_manager = ctx.Manager()
    process = sync_manager._process
    executor = ProcessPoolExecutor(max_workers=1, mp_context=ctx)
    shutdown = executor.shutdown
    attempts = []

    def fail_once(**kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            if fail_after_shutdown:
                shutdown(**kwargs)
            raise RuntimeError("controlled process shutdown failure")
        return shutdown(**kwargs)

    monkeypatch.setattr(executor, "shutdown", fail_once)
    reaper = Reaper(object())
    generation = PoolGeneration(
        state=GenerationState.DRAINING, owner=reaper, executor=executor, process_manager=sync_manager
    )
    try:
        reaper.register(generation)
        reaper._teardown_one(generation)
        assert generation.state is GenerationState.RETAINED
        assert generation in reaper.generations() and process.is_alive()
        reaper._teardown_one(generation)
        assert generation.state is GenerationState.TERMINATED
        assert not reaper.generations()
        assert wait([process.sentinel], timeout=5)
        assert process.exitcode == 0
        assert len(attempts) == 2
    finally:
        shutdown(wait=True)
        if process.is_alive():
            sync_manager.shutdown()
