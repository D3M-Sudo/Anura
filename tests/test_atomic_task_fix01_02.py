"""Process cancellation and bounded lifecycle ownership regressions."""

from concurrent.futures import CancelledError
import gc
import threading
import time
import weakref

import pytest

pytest.importorskip("gi")

from gi.repository import GLib

from anura.core.atomic_task_manager import AtomicTaskManager, get_atomic_manager
from anura.core.task_record import CallbackState, TerminalTaskStore


def observe_cancellation(entered, release, task_id=None, status_callback=None):
    """Run in the spawned worker and inspect the actual shared channel."""
    entered.set()
    if not release.wait(15):
        raise TimeoutError("worker release")
    return get_atomic_manager().is_cancelled(task_id)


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


@pytest.fixture
def manager():
    instance = AtomicTaskManager()
    yield instance
    report = instance.shutdown_and_drain(15)
    instance._reaper.stop()
    assert report.termination_proven and report.ipc_released
    pump_until(lambda: not instance._task_records)


@pytest.fixture
def ipc(manager):
    manager._get_process_executor()
    return manager._pool_generation.process_manager


def submit_observer(manager, ipc, lane):
    entered, release = ipc.Event(), ipc.Event()
    task = manager.execute_isolated(observe_cancellation, (entered, release), lane=lane)
    record = manager._task_records[task]
    return task, record, entered, release


@pytest.mark.parametrize("operation", ["lane", "all", "supersede"])
def test_spawn_cancellation_and_lane_isolation(manager, ipc, operation):
    first, first_record, entered, release = submit_observer(manager, ipc, "first")
    assert entered.wait(12)
    second, second_record, second_entered, second_release = submit_observer(manager, ipc, "other")
    third_record = None
    try:
        if operation == "lane":
            manager.cancel_lane("first")
        elif operation == "all":
            manager.cancel_all_lanes()
        else:
            _, third_record, _, third_release = submit_observer(manager, ipc, "first")
        assert first_record.cancellation_receipt.ipc_delivery is True
        assert manager._isolated_cancellation_map[first] is True
        assert manager._isolated_cancellation_map[second] is (operation == "all")
        release.set()
        assert first_record.future.result(12) is True
        if operation == "all":
            with pytest.raises(CancelledError):
                second_record.future.result(12)
            assert not second_entered.is_set()
        else:
            assert second_entered.wait(12)
            second_release.set()
            assert second_record.future.result(12) is False
        if third_record is not None:
            third_release.set()
            assert third_record.future.result(12) is False
    finally:
        release.set()
        second_release.set()
        if third_record is not None:
            third_release.set()


def test_shutdown_keeps_ipc_until_running_worker_observes_cancel(manager, ipc):
    _, record, entered, release = submit_observer(manager, ipc, "shutdown")
    assert entered.wait(12)
    generation = manager._pool_generation
    released = False
    try:
        assert manager.shutdown() is None
        assert generation.cancellation_map is not None
        assert record.cancellation_receipt.ipc_delivery is True
        assert not manager.shutdown_and_drain(0).termination_proven
        release.set()
        released = True
        assert record.future.result(12) is True
        report = manager.shutdown_and_drain(15)
        assert report.termination_proven and report.ipc_released
    finally:
        if not released:
            release.set()


def test_ipc_failure_is_recorded_and_can_be_retried(manager, ipc):
    _, record, entered, release = submit_observer(manager, ipc, "failure")
    assert entered.wait(12)
    original = record.cancellation_map

    class Unavailable:
        def __setitem__(self, key, value):
            raise OSError("channel unavailable")

    try:
        record.cancellation_map = Unavailable()
        manager.cancel_lane("failure")
        assert record.cancellable.is_cancelled()
        assert record.cancellation_receipt.ipc_delivery is False
        assert record.cancellation_receipt.ipc_error == "channel unavailable"
        record.cancellation_map = original
        manager.cancel_lane("failure")
        assert record.cancellation_receipt.ipc_delivery is True
        assert record.cancellation_receipt.ipc_error is None
        release.set()
        assert record.future.result(12) is True
    finally:
        record.cancellation_map = original
        release.set()


def test_thread_superseding_process_uses_original_ipc(manager, ipc):
    task, record, entered, release = submit_observer(manager, ipc, "shared")
    assert entered.wait(12)
    try:
        replacement = manager.execute(lambda: 42, lane="shared")
        assert manager._current_lane_task_id("shared") == replacement
        assert record.cancellation_receipt.ipc_delivery is True
        assert manager._isolated_cancellation_map[task] is True
        release.set()
        assert record.future.result(12) is True
    finally:
        release.set()


def test_process_cancellation_publishes_ipc_before_reentrant_signal(manager, ipc):
    task, record, entered, release = submit_observer(manager, ipc, "process")
    assert entered.wait(12)
    observed = []

    def on_cancel():
        unlocked = manager._state_lock.acquire(timeout=1)
        if not unlocked:
            observed.append("locked")
            return
        manager._state_lock.release()
        observed.append((manager.is_cancelled(task), manager._isolated_cancellation_map[task]))

    record.cancellable.connect(on_cancel)
    try:
        manager.cancel_lane("process")
        assert observed == [(True, True)]
        release.set()
        assert record.future.result(12) is True
    finally:
        release.set()


def test_submission_cancel_shutdown_are_serialized(manager, ipc, monkeypatch):
    executor = manager._process_executor
    submit = executor.submit
    entered, allow_submit, closing, cancelling = (threading.Event() for _ in range(4))
    worker_entered, worker_release = ipc.Event(), ipc.Event()
    tasks, errors = [], []

    def blocked_submit(*args, **kwargs):
        future = submit(*args, **kwargs)
        entered.set()
        assert allow_submit.wait(12)
        return future

    monkeypatch.setattr(executor, "submit", blocked_submit)

    def start():
        try:
            tasks.append(manager.execute_isolated(observe_cancellation, (worker_entered, worker_release), lane="race"))
        except Exception as exc:
            errors.append(exc)

    def close():
        closing.set()
        manager.shutdown()

    def cancel():
        cancelling.set()
        manager.cancel_lane("race")

    submitter = threading.Thread(target=start)
    closer = threading.Thread(target=close)
    canceller = threading.Thread(target=cancel)
    released = False
    submitter.start()
    try:
        assert entered.wait(12)
        closer.start()
        canceller.start()
        assert closing.wait(3)
        assert cancelling.wait(3)
        allow_submit.set()
        submitter.join(12)
        closer.join(12)
        canceller.join(12)
        assert not submitter.is_alive() and not closer.is_alive() and not canceller.is_alive() and not errors
        record = manager._task_records[tasks[0]]
        if record.future.cancelled():
            released = True
        else:
            released = True
            try:
                worker_release.set()
            except (EOFError, OSError):
                if not record.future.done():
                    raise
            try:
                result = record.future.result(12)
            except CancelledError:
                pass  # Cancellation arrived before the command started.
            else:
                assert result is True
    finally:
        allow_submit.set()
        if not released:
            worker_release.set()
        submitter.join(12)
        if closer.ident is not None:
            closer.join(12)
        if canceller.ident is not None:
            canceller.join(12)


def test_thousand_completed_tasks_release_records_and_bound_metadata(manager):
    manager._terminal_store = TerminalTaskStore(max_entries=32)
    for _ in range(1000):
        task = manager.execute(lambda: 42)
        record = manager._task_records[task]
        record.future.result(timeout=5)
        pump_until(lambda task=task: task not in manager._task_records)
    assert not manager._task_records and not manager._reservations
    assert len(manager._terminal_store) == 32
    assert manager._in_flight_count == 0
    report = manager.shutdown_and_drain(10)
    assert report.termination_proven and report.active_futures == 0
    assert report.pending_tasks == 0 and report.rejected_submissions == 0


def test_pending_callback_keeps_record_then_releases_heavy_references(manager):
    class Payload:
        pass

    class Callback:
        def __call__(self, value):
            assert isinstance(value, Payload)

    payload, callback = Payload(), Callback()
    payload_ref, callback_ref = weakref.ref(payload), weakref.ref(callback)
    task = manager.execute(lambda value=payload: value, callback=callback)
    record = manager._task_records[task]
    record.future.result(timeout=5)
    del payload, callback
    gc.collect()
    assert task in manager._task_records
    assert payload_ref() is not None and callback_ref() is not None
    del record
    pump_until(lambda: task not in manager._task_records)
    gc.collect()
    assert payload_ref() is None and callback_ref() is None


def test_failed_task_releases_exception_and_errorback(manager):
    class TaskError(Exception):
        pass

    class Errorback:
        def __call__(self, error, _traceback):
            assert isinstance(error, TaskError)

    error, errorback = TaskError("controlled"), Errorback()
    error_ref, errorback_ref = weakref.ref(error), weakref.ref(errorback)

    def fail(exception=error):
        raise exception

    task = manager.execute(fail, errorback=errorback)
    record = manager._task_records[task]
    record.future.result(5)
    del record, fail, error, errorback
    pump_until(lambda: task not in manager._task_records)
    gc.collect()
    assert error_ref() is None and errorback_ref() is None


def test_failed_and_rejected_submissions_leave_only_metadata(manager, monkeypatch):
    class FailingExecutor:
        def __init__(self):
            self._threads = set()

        def submit(self, *args):
            raise ValueError("submit failed")

        def shutdown(self, **kwargs):
            pass

    monkeypatch.setattr(manager, "_executor", FailingExecutor())
    with pytest.raises(ValueError, match="submit failed"):
        manager.execute(lambda: None)
    assert not manager._task_records and not manager._reservations
    manager.shutdown()
    for _ in range(3):
        with pytest.raises(RuntimeError, match="admission is closed"):
            manager.execute(lambda: None)
    report = manager.shutdown_and_drain()
    assert report.rejected_submissions == 3 and report.unresolved_submissions == 0
    assert len(manager._terminal_store) == 4


def test_terminal_store_ttl_and_capacity():
    now = [0.0]
    store = TerminalTaskStore(max_entries=2, ttl_seconds=5, clock=lambda: now[0])
    store.add("a", "lane", "done")
    now[0] = 1
    store.add("b", "lane", "done")
    now[0] = 2
    store.add("c", "lane", "done")
    assert store.get("a") is None and len(store) == 2
    now[0] = 8
    assert store.get("c") is None and len(store) == 0


def test_shutdown_during_started_callback_does_not_prune_early(manager):
    entered, release = threading.Event(), threading.Event()
    reports = []

    def callback(_value):
        entered.set()
        assert release.wait(5)

    task = manager.execute(lambda: 42, callback=callback)
    record = manager._task_records[task]
    record.future.result(5)

    def shutdown():
        try:
            assert entered.wait(5)
            reports.append(manager.shutdown_and_drain(2))
            assert task in manager._task_records
            assert record.callback_reservation.state is CallbackState.STARTED
        finally:
            release.set()

    closer = threading.Thread(target=shutdown)
    closer.start()
    try:
        pump_until(lambda: task not in manager._task_records)
    finally:
        release.set()
        closer.join(5)
    assert not closer.is_alive() and reports
    assert reports[0].active_futures == 0


@pytest.mark.parametrize("operation", ["lane", "all", "shutdown", "thread", "daemon"])
def test_gio_cancellation_signal_can_reenter_manager(manager, operation):
    entered, release = threading.Event(), threading.Event()
    observations = []

    def work():
        entered.set()
        assert release.wait(10)

    task = manager.execute_daemon(work)
    assert entered.wait(5)
    record = manager._task_records[task]

    def on_cancel():
        # Bound the failure path so a regression cannot hang the test runner.
        unlocked = manager._state_lock.acquire(timeout=1)
        if not unlocked:
            observations.append("locked")
            return
        manager._state_lock.release()
        observations.append(manager.is_cancelled(task))
        manager.cancel_lane("missing")

    record.cancellable.connect(on_cancel)
    try:
        if operation == "lane":
            manager.cancel_lane("default")
        elif operation == "all":
            manager.cancel_all_lanes()
        elif operation == "shutdown":
            assert manager.shutdown() is None
        elif operation == "thread":
            manager.execute(lambda: 42)
        else:
            manager.execute_daemon(lambda: 42)
        assert observations == [True]
        assert record.cancellation_receipt.local_signal_sent
    finally:
        release.set()
