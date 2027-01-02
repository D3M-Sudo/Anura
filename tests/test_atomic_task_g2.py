"""G2 submission failures preserve the original exception and lane ownership."""

from concurrent.futures import Future
import threading
from unittest.mock import MagicMock

import pytest
from task_lifecycle_observer import observed_records, observed_reservations

pytest.importorskip("gi")

from anura.core.atomic_task_manager import AtomicTaskManager
from anura.core.task_record import AdmissionState, ExecutionState, ReconciliationState, SubmissionState


class ControlledExecutor:
    def __init__(self):
        self.future = Future()
        self.work = None
        self.failure = None

    def submit(self, fn, *args):
        if self.failure is not None:
            raise self.failure
        self.work = lambda: fn(*args)
        return self.future

    def shutdown(self, **kwargs):
        pass


@pytest.fixture
def manager():
    instance = AtomicTaskManager()
    yield instance
    instance.shutdown()
    instance._reaper.stop()


def install_backend(manager, monkeypatch, method, backend):
    if method == "execute":
        manager._executor = backend
    elif method == "execute_isolated":
        manager._isolated_cancellation_map = {}
        monkeypatch.setattr(manager, "_ensure_process_executor_locked", lambda: backend)


def assert_failed(manager, exc, previous=None):
    failed = [r for r in observed_reservations(manager).values() if r.state == SubmissionState.FAILED_SUBMIT]
    assert len(failed) == 1
    reservation = failed[0]
    assert reservation.error is exc
    assert reservation.reconciliation == ReconciliationState.RECONCILED
    assert reservation.counter_decremented
    record = observed_records(manager)[reservation.task_id]
    assert record.admission == AdmissionState.REJECTED
    assert record.submission == SubmissionState.FAILED_SUBMIT
    assert record.execution == ExecutionState.EXECUTION_FAILED
    assert record.error is exc
    manager._transfer_to_reconciler(reservation)
    assert manager._in_flight_count == 0
    assert all(r.reconciliation == ReconciliationState.RECONCILED for r in observed_reservations(manager).values())
    if previous is not None:
        assert manager._current_lane_task_id("default") == previous
        assert not manager.is_cancelled(previous)


@pytest.mark.parametrize("method", ["execute", "execute_daemon", "execute_isolated"])
def test_submission_failure_propagates_original_and_preserves_lane(manager, monkeypatch, method):
    previous = manager.execute_daemon(lambda: None)
    backend = ControlledExecutor()
    failure = RuntimeError("controlled submission failure")
    backend.failure = failure
    install_backend(manager, monkeypatch, method, backend)
    if method == "execute_daemon":

        def fail_start(_thread):
            raise failure

        monkeypatch.setattr(threading.Thread, "start", fail_start)
    errors = []
    with pytest.raises(RuntimeError) as caught:
        getattr(manager, method)(lambda: None, errorback=lambda *args: errors.append(args))
    assert caught.value is failure
    assert errors == []
    assert_failed(manager, failure, previous)
    if method == "execute_isolated":
        assert manager._isolated_cancellation_map == {}


def test_thread_executor_creation_failure_is_reconciled(manager, monkeypatch):
    failure = RuntimeError("executor construction")

    def fail(**kwargs):
        raise failure

    monkeypatch.setattr("anura.core.atomic_task_manager.ThreadPoolExecutor", fail)
    with pytest.raises(RuntimeError) as caught:
        manager.execute(lambda: None)
    assert caught.value is failure
    assert_failed(manager, failure)


@pytest.mark.parametrize("method", ["execute", "execute_daemon", "execute_isolated"])
def test_cancellable_creation_failure_is_reconciled(manager, monkeypatch, method):
    failure = RuntimeError("cancellable setup")
    gio = MagicMock()
    gio.Cancellable.new.side_effect = failure
    monkeypatch.setattr("anura.core.atomic_task_manager.Gio", gio)
    with pytest.raises(RuntimeError) as caught:
        getattr(manager, method)(lambda: None)
    assert caught.value is failure
    assert_failed(manager, failure)


def test_process_manager_setup_failure_retains_executor_for_cleanup(manager, monkeypatch):
    failure = RuntimeError("manager startup")
    backend = ControlledExecutor()
    shutdown = threading.Event()
    backend.shutdown = lambda **kwargs: shutdown.set()
    context = MagicMock()
    context.Manager.side_effect = failure
    monkeypatch.setattr("anura.core.atomic_task_manager.multiprocessing.get_context", lambda _: context)
    monkeypatch.setattr("anura.core.atomic_task_manager.ProcessPoolExecutor", lambda **kwargs: backend)
    with pytest.raises(RuntimeError) as caught:
        manager.execute_isolated(lambda: None)
    assert caught.value is failure
    assert shutdown.wait(3)
    assert_failed(manager, failure)
    assert any(g.executor is backend for g in manager._reaper.generations())


def test_isolated_map_setup_and_cleanup_failure_preserve_original(manager, monkeypatch):
    failure = RuntimeError("map setup")

    class FailingMap:
        def __setitem__(self, key, value):
            raise failure

        def pop(self, key, default):
            raise ValueError("map cleanup")

    backend = ControlledExecutor()
    monkeypatch.setattr(manager, "_ensure_process_executor_locked", lambda: backend)
    manager._isolated_cancellation_map = FailingMap()
    with pytest.raises(RuntimeError) as caught:
        manager.execute_isolated(lambda: None)
    assert caught.value is failure
    assert_failed(manager, failure)


@pytest.mark.parametrize("partial", [False, True])
def test_secondary_reconciliation_failure_preserves_original(manager, monkeypatch, partial):
    failure = RuntimeError("submit failed")
    backend = ControlledExecutor()
    backend.failure = failure
    manager._executor = backend
    original = manager._transfer_to_reconciler_locked

    def fail_reconcile(reservation):
        if partial:
            original(reservation)
        raise ValueError("secondary reconciliation failure")

    monkeypatch.setattr(manager, "_transfer_to_reconciler_locked", fail_reconcile)
    with pytest.raises(RuntimeError) as caught:
        manager.execute(lambda: None)
    assert caught.value is failure
    monkeypatch.setattr(manager, "_transfer_to_reconciler_locked", original)
    assert_failed(manager, failure)


@pytest.mark.parametrize("method", ["execute", "execute_daemon", "execute_isolated"])
def test_successful_submission_and_execution_error_remain_distinct(manager, monkeypatch, method):
    backend = ControlledExecutor()
    install_backend(manager, monkeypatch, method, backend)
    scheduled = threading.Event()
    monkeypatch.setattr(manager, "_schedule_dispatch", lambda *args: scheduled.set())
    failure = ValueError("execution failed")
    errors = []

    def fail():
        raise failure

    task = getattr(manager, method)(fail, errorback=lambda exc, tb: errors.append(exc))
    record = observed_records(manager)[task]
    assert observed_reservations(manager)[task].state == SubmissionState.ACCEPTED
    if method == "execute":
        backend.work()
    elif method == "execute_isolated":
        backend.future.set_exception(failure)
    assert scheduled.wait(3)
    manager._dispatch_callback((record, None, record.errorback))
    assert errors == [failure]
    assert record.execution == ExecutionState.EXECUTION_FAILED
    assert manager._in_flight_count == 0


@pytest.mark.parametrize("method", ["execute", "execute_daemon", "execute_isolated"])
def test_submission_after_shutdown_raises_without_errorback(manager, method):
    manager.shutdown()
    errors = []
    with pytest.raises(RuntimeError, match="admission is closed"):
        getattr(manager, method)(lambda: None, errorback=lambda *args: errors.append(args))
    assert errors == []
    assert manager._in_flight_count == 0
    assert all(r.reconciliation == ReconciliationState.RECONCILED for r in observed_reservations(manager).values())


def test_submission_failure_serializes_with_shutdown(manager):
    entered, release = threading.Event(), threading.Event()
    shutdown_waiting, shutdown_acquired = threading.Event(), threading.Event()
    failure = RuntimeError("blocked submit")
    errors = []

    class ObservedLock:
        def __init__(self, lock):
            self.lock = lock

        def __enter__(self):
            is_shutdown = threading.current_thread() is closer
            if is_shutdown:
                shutdown_waiting.set()
            self.lock.acquire()
            if is_shutdown:
                shutdown_acquired.set()
            return self

        def __exit__(self, *_args):
            self.lock.release()

    class BlockingFailure(ControlledExecutor):
        def submit(self, *args):
            entered.set()
            assert release.wait(20)
            raise failure

    manager._executor = BlockingFailure()

    def submit():
        try:
            manager.execute(lambda: None)
        except RuntimeError as exc:
            errors.append(exc)

    def shutdown():
        manager.shutdown()

    submitter = threading.Thread(target=submit)
    closer = threading.Thread(target=shutdown)
    manager._state_lock = ObservedLock(manager._state_lock)
    try:
        submitter.start()
        assert entered.wait(10)
        closer.start()
        assert shutdown_waiting.wait(10)
        assert not shutdown_acquired.is_set()
        print("shutdown attempting lock; acquired=False while submitter holds it")
        release.set()
        assert shutdown_acquired.wait(10)
        print("shutdown acquired lock after submitter release")
    finally:
        release.set()
        if submitter.ident is not None:
            submitter.join(10)
        if closer.ident is not None:
            closer.join(10)
    assert not submitter.is_alive() and not closer.is_alive()
    print("submitter and shutdown threads joined")
    assert errors == [failure]
    assert_failed(manager, failure)


def test_failed_submission_does_not_change_latest_wins(manager, monkeypatch):
    first = manager.execute_daemon(lambda: None)
    backend = ControlledExecutor()
    failure = RuntimeError("rejected")
    backend.failure = failure
    manager._executor = backend
    with pytest.raises(RuntimeError):
        manager.execute(lambda: None)
    assert manager._current_lane_task_id("default") == first
    assert not manager.is_cancelled(first)
    backend.failure = None
    latest = manager.execute(lambda: None)
    assert manager._current_lane_task_id("default") == latest
    assert manager.is_cancelled(first)


@pytest.mark.parametrize("method", ["execute", "execute_daemon", "execute_isolated"])
def test_successful_submission_delivers_result(manager, monkeypatch, method):
    backend = ControlledExecutor()
    install_backend(manager, monkeypatch, method, backend)
    scheduled = threading.Event()
    monkeypatch.setattr(manager, "_schedule_dispatch", lambda *args: scheduled.set())
    results, errors = [], []
    task = getattr(manager, method)(lambda: 42, callback=results.append, errorback=lambda *args: errors.append(args))
    if method == "execute":
        backend.work()
    elif method == "execute_isolated":
        backend.future.set_result(42)
    assert scheduled.wait(3)
    record = observed_records(manager)[task]
    manager._dispatch_callback((record, record.callback, record.errorback))
    assert results == [42]
    assert errors == []
    assert observed_reservations(manager)[task].state == SubmissionState.ACCEPTED
    assert manager._in_flight_count == 0


def test_enqueued_work_cannot_run_after_submit_raises(manager):
    failure = RuntimeError("worker startup failed after enqueue")

    class EnqueueThenFail(ControlledExecutor):
        def submit(self, fn, *args):
            self.work = lambda: fn(*args)
            raise failure

    backend = EnqueueThenFail()
    manager._executor = backend
    commands, errors = [], []
    with pytest.raises(RuntimeError) as caught:
        manager.execute(lambda: commands.append("ran"), errorback=lambda *args: errors.append(args))
    assert caught.value is failure
    backend.work()
    assert commands == []
    assert errors == []
    assert_failed(manager, failure)


pytestmark = pytest.mark.usefixtures("observe_task_lifecycle")
