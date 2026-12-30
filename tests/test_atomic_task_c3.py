"""Regression coverage for C3 task lifecycle and shutdown."""

from concurrent.futures import Future
import threading

import pytest
from task_lifecycle_observer import observed_records, observed_reservations

pytest.importorskip("gi")

from gi.repository import Gio

from anura.core.atomic_task_manager import AtomicTaskManager, _Lane
from anura.core.task_record import (
    CallbackState,
    ExecutionState,
    GenerationState,
    ManagerState,
    PoolGeneration,
    Reaper,
    SubmissionReservation,
    TaskRecord,
)


class Executor:
    def __init__(self):
        self._executor_manager_thread = None
        self._processes = {}
        self.entered = threading.Event()
        self.release = threading.Event()

    def shutdown(self, wait=False, cancel_futures=False):
        self.entered.set()
        assert self.release.wait(3)


class Resource:
    def __init__(self):
        self.closed = False

    def shutdown(self):
        self.closed = True


class Handle:
    def __init__(self):
        self.alive = True

    def is_alive(self):
        return self.alive


@pytest.fixture
def manager():
    instance = AtomicTaskManager()
    yield instance
    instance.shutdown()
    instance._reaper.stop()


def install_generation(manager, executor, ipc=None):
    gen = PoolGeneration(state=GenerationState.ACTIVE, owner=manager, executor=executor, process_manager=ipc)
    manager._pool_generation = gen
    manager._process_executor = executor
    manager._process_manager = ipc
    return gen


def test_process_executor_teardown_does_not_hold_state_lock(manager):
    executor = Executor()
    install_generation(manager, executor)
    with manager._state_lock:
        manager._teardown_process_executor_locked()
    assert executor.entered.wait(3)
    try:
        assert manager._state_lock.acquire(timeout=1)
        manager._state_lock.release()
    finally:
        executor.release.set()


def test_submission_rejected_for_generation_in_teardown(manager):
    executor = Executor()
    gen = install_generation(manager, executor)
    with manager._state_lock:
        manager._teardown_process_executor_locked()
        assert manager._process_executor is None
        assert gen.state != GenerationState.ACTIVE
    executor.release.set()


def test_new_generation_can_be_created_during_old_generation_teardown(manager, monkeypatch):
    from unittest.mock import MagicMock

    executor = Executor()
    old = install_generation(manager, executor)
    context = MagicMock()
    context.Manager.return_value.dict.return_value = {}
    new_executor = MagicMock()
    new_executor._broken = False
    monkeypatch.setattr("anura.core.atomic_task_manager.multiprocessing.get_context", lambda _: context)
    monkeypatch.setattr("anura.core.atomic_task_manager.ProcessPoolExecutor", lambda **_: new_executor)
    with manager._state_lock:
        manager._teardown_process_executor_locked()
    assert executor.entered.wait(3)
    try:
        assert manager._get_process_executor() is new_executor
        assert manager._pool_generation is not old
        assert manager._pool_generation.state == GenerationState.ACTIVE
    finally:
        executor.release.set()
        with manager._state_lock:
            manager._pool_generation = None
            manager._process_executor = None
            manager._process_manager = None
            manager._isolated_cancellation_map = None


def test_process_teardown_failure_preserves_generation_ownership():
    class Failing:
        def shutdown(self, **kwargs):
            raise RuntimeError("controlled failure")

    reaper = Reaper(object())
    gen = PoolGeneration(state=GenerationState.DRAINING, executor=Failing())
    reaper.register(gen)
    reaper._teardown_one(gen)
    assert gen.state == GenerationState.RETAINED
    assert reaper.generations() == [gen]
    assert gen.executor is not None


def test_reaper_registers_generation():
    reaper = Reaper(object())
    gen = PoolGeneration(state=GenerationState.DRAINING)
    reaper.register(gen)
    assert reaper.generations() == [gen]


def test_manager_transfers_generation_ownership_to_reaper(manager):
    executor = Executor()
    gen = install_generation(manager, executor)
    with manager._state_lock:
        manager._teardown_process_executor_locked()
    assert gen.owner is manager._reaper
    executor.release.set()


def test_reaper_retains_generation_when_executor_is_active():
    handle = Handle()
    gen = PoolGeneration(
        state=GenerationState.DRAINING, executor=object(), shutdown_requested=True, executor_handles=[handle]
    )
    reaper = Reaper(object())
    reaper.register(gen)
    reaper._teardown_one(gen)
    assert gen.state == GenerationState.RETAINED
    assert gen.executor is not None


def test_reaper_releases_process_manager_after_executor_termination():
    handle = Handle()
    handle.alive = False
    ipc = Resource()
    gen = PoolGeneration(
        state=GenerationState.RETAINED,
        executor=object(),
        shutdown_requested=True,
        executor_handles=[handle],
        process_manager=ipc,
    )
    reaper = Reaper(object())
    reaper.register(gen)
    reaper._teardown_one(gen)
    assert ipc.closed
    assert gen.state == GenerationState.TERMINATED
    assert not reaper.generations()


def test_reaper_does_not_report_terminated_without_proof():
    gen = PoolGeneration(state=GenerationState.DRAINING, executor=object())
    reaper = Reaper(object())
    reaper.register(gen)
    reaper._teardown_one(gen)
    assert gen.state == GenerationState.RETAINED
    assert reaper.generations() == [gen]


def test_reaper_stop_preserves_unresolved_generation_ownership():
    reaper = Reaper(object())
    gen = PoolGeneration(state=GenerationState.RETAINED, executor=object())
    reaper.register(gen)
    reaper.stop()
    assert reaper.generations() == [gen]


def test_daemon_record_exists_before_worker_starts(manager, monkeypatch):
    original = threading.Thread.start
    seen = []

    def start(thread):
        if thread.name.startswith("AnuraDaemonTask"):
            seen.append(bool(observed_records(manager)))
        original(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    manager.execute_daemon(lambda: None)
    assert seen == [True]


def test_daemon_thread_start_failure_preserves_previous_lane_owner(manager, monkeypatch):
    previous = manager.execute(lambda: None)

    def fail(_thread):
        raise RuntimeError("controlled start failure")

    monkeypatch.setattr(threading.Thread, "start", fail)
    with pytest.raises(RuntimeError, match="controlled start failure"):
        manager.execute_daemon(lambda: None)
    assert manager._current_lane_task_id("default") == previous


def test_daemon_thread_start_failure_reconciles_reservation(manager, monkeypatch):
    def fail(_thread):
        raise RuntimeError("controlled start failure")

    monkeypatch.setattr(threading.Thread, "start", fail)
    with pytest.raises(RuntimeError, match="controlled start failure"):
        manager.execute_daemon(lambda: None)
    (task,) = observed_reservations(manager)
    assert observed_reservations(manager)[task].counter_decremented
    assert observed_records(manager)[task].execution == ExecutionState.EXECUTION_FAILED
    assert manager._in_flight_count == 0


def test_daemon_successful_admission_supersedes_previous_owner(manager):
    previous = manager.execute(lambda: None)
    task = manager.execute_daemon(lambda: None)
    assert manager.is_cancelled(previous)
    assert manager._current_lane_task_id("default") == task


def test_daemon_concurrent_submission_preserves_lane_consistency(manager):
    barrier = threading.Barrier(3)
    tasks = []

    def submit():
        barrier.wait(3)
        tasks.append(manager.execute_daemon(lambda: None))

    threads = [threading.Thread(target=submit) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait(3)
    for thread in threads:
        thread.join(3)
        assert not thread.is_alive()
    assert manager._current_lane_task_id("default") in tasks
    assert sum(not manager.is_cancelled(t) for t in tasks) == 1


def callback_record(manager, **kwargs):
    record = TaskRecord(task_id="task", execution=ExecutionState.EXECUTION_FINISHED, **kwargs)
    observed_records(manager)["task"] = record
    return record


def test_superseded_callback_notifies_when_glib_dispatch_is_suppressed(manager):
    seen = []
    record = callback_record(manager, on_superseded=seen.append)
    manager._dispatch_callback((record, None, None))
    assert seen == ["task"]
    assert record.callback_reservation.state == CallbackState.SUPPRESSED


def test_on_superseded_is_invoked_exactly_once(manager):
    seen = []
    record = callback_record(manager, on_superseded=seen.append)
    for _ in range(2):
        manager._dispatch_callback((record, None, None))
    assert seen == ["task"]


def test_callback_delivery_and_supersession_are_mutually_exclusive(manager):
    seen = []
    record = callback_record(manager, on_superseded=lambda _: seen.append("superseded"))
    manager._lanes["default"] = _Lane("task", Gio.Cancellable.new())
    manager._dispatch_callback((record, lambda _: seen.append("delivered"), None))
    manager._lanes.clear()
    manager._dispatch_callback((record, None, None))
    assert seen == ["delivered"]


def test_callback_exception_is_recorded(manager):
    record = callback_record(manager)

    def fail(_):
        raise ValueError("controlled")

    record.on_superseded = fail
    manager._dispatch_callback((record, None, None))
    assert record.callback_reservation.state == CallbackState.FAILED
    assert manager._failed_callbacks_count == 1


def test_shutdown_report_excludes_completed_daemon_tasks(manager):
    task = manager.execute_daemon(lambda: None)
    manager._daemon_threads[task].join(3)
    assert manager.shutdown_and_drain().daemon_pending == 0


def test_shutdown_report_counts_running_daemon_tasks(manager):
    entered, release = threading.Event(), threading.Event()

    def run():
        entered.set()
        release.wait(3)

    manager.execute_daemon(run)
    assert entered.wait(3)
    try:
        assert manager.shutdown_and_drain().daemon_pending == 1
    finally:
        release.set()


def test_shutdown_report_separates_unreconciled_reservations(manager):
    observed_reservations(manager)["pending"] = SubmissionReservation(task_id="pending")
    report = manager.shutdown_and_drain()
    assert report.unresolved_submissions == 1
    assert report.daemon_pending == 0


def test_shutdown_report_counts_cancelled_and_failed_tasks_correctly(manager):
    for state in (ExecutionState.EXECUTION_CANCELLED, ExecutionState.EXECUTION_FAILED):
        observed_records(manager)[state.value] = TaskRecord(execution=state)
    assert manager.shutdown_and_drain().daemon_pending == 0


def test_shutdown_report_counts_active_futures(manager):
    future = Future()
    callback_record(manager, future=future)
    assert manager.shutdown_and_drain().active_futures == 1
    future.cancel()


def test_shutdown_report_callback_counters_match_observed_events(manager):
    record = callback_record(manager)
    manager._dispatch_callback((record, None, None))
    assert manager.shutdown_and_drain().suppressed_callbacks == 1


def test_shutdown_report_timeout_reflects_actual_timeout(manager):
    report = manager.shutdown_and_drain(0.125)
    assert 0.0 <= report.timeout_used < 0.125


def test_shutdown_report_does_not_report_clean_with_retained_resources(manager):
    gen = PoolGeneration(state=GenerationState.RETAINED, executor=object())
    manager._reaper.register(gen)
    report = manager.shutdown_and_drain()
    assert report.outcome != "clean"
    assert not report.termination_proven
    assert report.retained_generations == [gen.generation_id]


def test_shutdown_report_manager_state_is_final_state(manager):
    assert manager.shutdown_and_drain().manager_state == ManagerState.SHUTDOWN.value


def test_shutdown_report_resource_flags_require_positive_evidence(manager):
    gen = PoolGeneration(state=GenerationState.RETAINED, executor=object(), process_manager=Resource())
    manager._reaper.register(gen)
    report = manager.shutdown_and_drain()
    assert not report.ipc_released
    assert not report.termination_proven
    assert not report.resources_released


def test_shutdown_preserves_legacy_none_return(manager):
    assert manager.shutdown() is None


def test_existing_shutdown_callers_remain_compatible(manager):
    manager.shutdown()
    manager.shutdown()
    assert manager.last_shutdown_report().manager_state == "shutdown"


def test_shutdown_and_drain_returns_report_if_introduced(manager):
    report = manager.shutdown_and_drain()
    assert manager.last_shutdown_report() is report


def test_real_process_pool_releases_ipc_after_termination(manager):
    from concurrent.futures import ProcessPoolExecutor
    import multiprocessing

    executor = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
    ipc = Resource()
    try:
        assert executor.submit(abs, -7).result(timeout=10) == 7
        gen = install_generation(manager, executor, ipc)
        report = manager.shutdown_and_drain(5)
        assert gen.state == GenerationState.TERMINATED
        assert ipc.closed
        assert report.ipc_released
        assert report.termination_proven
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


pytestmark = pytest.mark.usefixtures("observe_task_lifecycle")
