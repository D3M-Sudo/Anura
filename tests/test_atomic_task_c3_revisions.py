"""Regression tests for the C3 revision findings."""

from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
import threading
from unittest.mock import MagicMock

import pytest
from task_lifecycle_observer import observed_records, observed_reservations

pytest.importorskip("gi")

from anura.core.atomic_task_manager import AtomicTaskManager
from anura.core.task_record import GenerationState, PoolGeneration, Reaper, ReconciliationState


class BlockingShutdown:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def shutdown(self, **kwargs):
        self.calls += 1
        self.entered.set()
        assert self.release.wait(3)


@pytest.fixture
def manager():
    instance = AtomicTaskManager()
    yield instance
    instance.shutdown()
    instance._reaper.stop()


def test_reaper_claims_generation_exclusively():
    executor = BlockingShutdown()
    reaper = Reaper(object())
    gen = PoolGeneration(state=GenerationState.DRAINING, executor=executor)
    reaper.register(gen)
    worker = threading.Thread(target=reaper._teardown_one, args=(gen,))
    worker.start()
    assert executor.entered.wait(3)
    try:
        reaper._teardown_one(gen)
        assert gen.state == GenerationState.TERMINATING
        assert executor.calls == 1
    finally:
        executor.release.set()
        worker.join(3)
    assert not worker.is_alive()
    assert gen.state == GenerationState.RETAINED


def test_concurrent_teardown_runs_only_once():
    executor = BlockingShutdown()
    reaper = Reaper(object())
    gen = PoolGeneration(state=GenerationState.DRAINING, executor=executor)
    reaper.register(gen)
    barrier = threading.Barrier(3)

    def teardown():
        barrier.wait(3)
        reaper._teardown_one(gen)

    workers = [threading.Thread(target=teardown) for _ in range(2)]
    for worker in workers:
        worker.start()
    barrier.wait(3)
    assert executor.entered.wait(3)
    executor.release.set()
    for worker in workers:
        worker.join(3)
        assert not worker.is_alive()
    assert executor.calls == 1


def test_broken_pool_registers_generation_without_direct_teardown(manager, monkeypatch):
    executor = MagicMock()
    manager._process_executor = executor
    start = MagicMock()
    monkeypatch.setattr(manager._reaper, "start", start)
    teardown = MagicMock()
    monkeypatch.setattr(manager._reaper, "_teardown_one", teardown)
    manager._handle_broken_pool(executor)
    assert len(manager._reaper.generations()) == 1
    assert manager._reaper.generations()[0].executor is executor
    start.assert_called_once()
    teardown.assert_not_called()


def test_reaper_retries_retained_generation_without_concurrent_claim():
    executor = BlockingShutdown()
    executor.release.set()
    reaper = Reaper(object())
    gen = PoolGeneration(state=GenerationState.RETAINED, executor=executor)
    reaper.register(gen)
    reaper._teardown_one(gen)
    reaper._teardown_one(gen)
    assert executor.calls == 1
    assert gen.state == GenerationState.RETAINED
    assert not reaper._claimed


def test_teardown_failure_preserves_exclusive_ownership():
    executor = MagicMock()
    executor.shutdown.side_effect = RuntimeError("controlled failure")
    reaper = Reaper(object())
    gen = PoolGeneration(state=GenerationState.DRAINING, executor=executor)
    reaper.register(gen)
    reaper._teardown_one(gen)
    assert gen.state == GenerationState.RETAINED
    assert reaper.generations() == [gen]
    assert not reaper._claimed


def test_reaper_stop_does_not_discard_claimed_generation():
    executor = BlockingShutdown()
    reaper = Reaper(object(), timeout=0)
    gen = PoolGeneration(state=GenerationState.DRAINING, executor=executor)
    reaper.register(gen)
    reaper.start()
    assert executor.entered.wait(3)
    try:
        reaper.stop()
        assert reaper.generations() == [gen]
        assert gen.generation_id in reaper._claimed
    finally:
        executor.release.set()
        reaper.stop()
        reaper._thread.join(3) if reaper._thread is not None else None


class ControlledPool:
    def __init__(self):
        self.future = Future()

    def submit(self, *args):
        return self.future


@pytest.fixture
def isolated(manager, monkeypatch):
    pool = ControlledPool()
    manager._process_executor = pool
    manager._isolated_cancellation_map = {}
    monkeypatch.setattr(manager, "_ensure_process_executor_locked", lambda: pool)
    monkeypatch.setattr(manager, "_schedule_dispatch", lambda *args: None)
    task = manager.execute_isolated(lambda: None)
    return pool.future, observed_reservations(manager)[task]


def assert_reconciled(manager, reservation):
    assert reservation.reconciliation == ReconciliationState.RECONCILED
    assert reservation.counter_decremented
    assert manager._in_flight_count == 0


def test_isolated_success_reconciles_reservation_once(manager, isolated):
    future, reservation = isolated
    future.set_result("ok")
    assert_reconciled(manager, reservation)
    manager._transfer_to_reconciler(reservation)
    assert_reconciled(manager, reservation)


def test_isolated_failure_reconciles_reservation_once(manager, isolated):
    future, reservation = isolated
    future.set_exception(ValueError("controlled"))
    assert_reconciled(manager, reservation)


def test_isolated_cancelled_future_reconciles_reservation_once(manager, isolated):
    future, reservation = isolated
    assert future.cancel()
    assert_reconciled(manager, reservation)


def test_broken_process_pool_reconciles_reservation(manager, isolated, monkeypatch):
    future, reservation = isolated
    broken = MagicMock()
    monkeypatch.setattr(manager, "_handle_broken_pool", broken)
    future.set_exception(BrokenProcessPool("controlled"))
    broken.assert_called_once()
    assert_reconciled(manager, reservation)


def test_dispatch_failure_does_not_leave_reservation_pending(manager, isolated, monkeypatch):
    future, reservation = isolated

    def fail(*args):
        raise RuntimeError("controlled dispatch failure")

    monkeypatch.setattr(manager, "_schedule_dispatch", fail)
    future.set_result("ok")
    assert_reconciled(manager, reservation)


def test_late_future_completion_during_shutdown_reconciles_once(manager, isolated):
    future, reservation = isolated
    manager.shutdown()
    future.set_result("late")
    assert_reconciled(manager, reservation)


def test_concurrent_reconciliation_decrements_in_flight_once(manager, isolated):
    future, reservation = isolated
    barrier = threading.Barrier(3)

    def reconcile():
        barrier.wait(3)
        manager._transfer_to_reconciler(reservation)

    workers = [threading.Thread(target=reconcile) for _ in range(2)]
    for worker in workers:
        worker.start()
    barrier.wait(3)
    for worker in workers:
        worker.join(3)
        assert not worker.is_alive()
    future.set_result("ok")
    assert_reconciled(manager, reservation)


def test_shutdown_report_timeout_used_measures_elapsed_time(manager, monkeypatch):
    clock = iter([10.0, 10.03])
    from types import SimpleNamespace

    monkeypatch.setattr("anura.core.atomic_task_manager.time", SimpleNamespace(monotonic=lambda: next(clock, 100.0)))
    report = manager._shutdown_snapshot(1.0, started=10.0)
    assert report.timeout_used == pytest.approx(0.03)


def test_shutdown_report_zero_timeout_does_not_claim_wait(manager):
    assert manager.shutdown_and_drain(0).timeout_used == 0


def test_shutdown_report_timeout_expiration_is_observable(manager, monkeypatch):
    gen = PoolGeneration(state=GenerationState.RETAINED)
    manager._reaper.register(gen)
    clock = iter([20.0, 20.0, 20.0, 20.5, 21.0, 21.0])
    from types import SimpleNamespace

    monkeypatch.setattr("anura.core.atomic_task_manager.time", SimpleNamespace(monotonic=lambda: next(clock, 100.0)))
    monkeypatch.setattr(threading.Event, "wait", lambda self, timeout: False)
    report = manager._shutdown_snapshot(1.0, started=20.0)
    assert report.timeout_used == pytest.approx(1.0)
    assert not report.termination_proven


def test_shutdown_report_does_not_claim_termination_after_timeout(manager, monkeypatch):
    manager._reaper.register(PoolGeneration(state=GenerationState.RETAINED))
    clock = iter([30.0, 30.0, 31.0, 31.0])
    from types import SimpleNamespace

    monkeypatch.setattr("anura.core.atomic_task_manager.time", SimpleNamespace(monotonic=lambda: next(clock, 100.0)))
    monkeypatch.setattr(threading.Event, "wait", lambda self, timeout: False)
    report = manager._shutdown_snapshot(1.0, started=30.0)
    assert not report.termination_proven
    assert report.outcome != "clean"


def application_shutdown_method(manager, monkeypatch):
    """Run the actual shutdown method with GTK lifecycle boundaries substituted."""
    import ast
    import contextlib
    from pathlib import Path
    from types import SimpleNamespace

    import anura.core.atomic_task_manager as task_module

    main_path = Path(__file__).resolve().parents[1] / "anura" / "main.py"
    tree = ast.parse(main_path.read_text(encoding="utf-8"), filename=str(main_path))
    application = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AnuraApplication")
    method = next(n for n in application.body if isinstance(n, ast.FunctionDef) and n.name == "do_shutdown")
    module = ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[]))
    finished = threading.Event()
    namespace = {
        "contextlib": contextlib,
        "get_language_manager": lambda: SimpleNamespace(shutdown=lambda: None),
        "logger": MagicMock(),
        "Adw": SimpleNamespace(Application=SimpleNamespace(do_shutdown=lambda _: finished.set())),
    }
    exec(compile(module, str(main_path), "exec"), namespace)
    monkeypatch.setattr(task_module, "get_atomic_manager", lambda: manager)
    app = SimpleNamespace(backend=None, _cleanup_services=lambda: None, teardown_all=lambda: None)
    return lambda: namespace["do_shutdown"](app), finished


def test_application_shutdown_preserves_reaper_ownership(manager, monkeypatch):
    gen = PoolGeneration(state=GenerationState.RETAINED, executor=object())
    manager._reaper.register(gen)
    shutdown, finished = application_shutdown_method(manager, monkeypatch)
    shutdown()
    assert finished.is_set()
    assert gen in manager._reaper.generations()


def test_application_shutdown_does_not_block_gtk_main_context(manager, monkeypatch):
    executor = BlockingShutdown()
    gen = PoolGeneration(state=GenerationState.ACTIVE, owner=manager, executor=executor)
    manager._pool_generation = gen
    manager._process_executor = executor
    shutdown, finished = application_shutdown_method(manager, monkeypatch)
    try:
        shutdown()
        assert finished.is_set()
        assert executor.entered.wait(3)
        assert not executor.release.is_set()
    finally:
        executor.release.set()


def test_application_shutdown_with_retained_generation(manager, monkeypatch):
    ipc = MagicMock()
    gen = PoolGeneration(state=GenerationState.RETAINED, executor=object(), process_manager=ipc)
    manager._reaper.register(gen)
    shutdown, finished = application_shutdown_method(manager, monkeypatch)
    shutdown()
    assert finished.is_set()
    assert gen in manager._reaper.generations()
    ipc.shutdown.assert_not_called()


def test_application_shutdown_does_not_claim_unproven_resource_release(manager, monkeypatch):
    gen = PoolGeneration(state=GenerationState.RETAINED, executor=object(), process_manager=MagicMock())
    manager._reaper.register(gen)
    shutdown, _ = application_shutdown_method(manager, monkeypatch)
    shutdown()
    report = manager.last_shutdown_report()
    assert not report.termination_proven
    assert not report.ipc_released
    assert report.outcome != "clean"


def isolated_add(value, task_id=None, status_callback=None):
    return value + 1


def test_real_spawn_pool_and_syncmanager_release(manager):
    task_id = manager.execute_isolated(isolated_add, args=(41,))
    generation = manager._pool_generation
    ipc_process = generation.process_manager._process
    future = observed_records(manager)[task_id].future
    completed = threading.Event()
    future.add_done_callback(lambda _: completed.set())
    assert future.result(timeout=15) == 42
    assert completed.wait(15)
    report = manager.shutdown_and_drain(10)
    assert generation.state == GenerationState.TERMINATED
    assert generation.executor is None
    assert generation.process_manager is None
    assert not ipc_process.is_alive()
    assert report.ipc_released
    assert report.termination_proven
    assert observed_reservations(manager)[task_id].reconciliation == ReconciliationState.RECONCILED


def test_teardown_retry_preserves_handles_after_partial_shutdown_failure():
    class Handle:
        def is_alive(self):
            return True

    class PartialShutdown:
        def __init__(self):
            self._executor_manager_thread = Handle()
            self._processes = {}
            self.calls = 0

        def shutdown(self, **kwargs):
            self.calls += 1
            self._executor_manager_thread = None
            self._processes = None
            if self.calls == 1:
                raise RuntimeError("partial shutdown")

    executor = PartialShutdown()
    gen = PoolGeneration(state=GenerationState.DRAINING, executor=executor)
    reaper = Reaper(object())
    reaper.register(gen)
    reaper._teardown_one(gen)
    handles = list(gen.executor_handles)
    reaper._teardown_one(gen)
    assert handles and gen.executor_handles == handles
    assert gen.state == GenerationState.RETAINED
    assert gen.executor is executor
    assert executor.calls == 2


def test_reaper_retains_ipc_without_a_proven_owner():
    gen = PoolGeneration(state=GenerationState.DRAINING, cancellation_map={})
    reaper = Reaper(object())
    reaper.register(gen)
    reaper._teardown_one(gen)
    assert gen.state == GenerationState.RETAINED
    assert reaper.generations() == [gen]


def test_reaper_rejects_replacement_of_registered_generation():
    gen = PoolGeneration(state=GenerationState.DRAINING)
    replacement = PoolGeneration(generation_id=gen.generation_id, state=GenerationState.DRAINING)
    reaper = Reaper(object())
    reaper.register(gen)
    with pytest.raises(ValueError):
        reaper.register(replacement)
    assert reaper.generations() == [gen]


def dispatch_record(manager):
    from anura.core.task_record import ExecutionState, TaskRecord

    record = TaskRecord(task_id="dispatch", execution=ExecutionState.EXECUTION_FINISHED)
    observed_records(manager)[record.task_id] = record
    return record


def failing_glib(monkeypatch, stage):
    from types import SimpleNamespace

    source = MagicMock()
    source.attach.return_value = 17
    factory = MagicMock(return_value=source)
    context = MagicMock()
    if stage == "creation":
        factory.side_effect = RuntimeError("source creation failed")
    elif stage == "set_callback":
        source.set_callback.side_effect = RuntimeError("source configuration failed")
    elif stage == "attach":
        source.attach.side_effect = RuntimeError("source attach failed")
    elif stage == "zero":
        source.attach.return_value = 0
    glib = SimpleNamespace(
        idle_source_new=factory, MainContext=SimpleNamespace(default=lambda: context), SOURCE_REMOVE=False
    )
    monkeypatch.setattr("anura.core.atomic_task_manager.GLib", glib)
    return source, factory


def assert_dispatch_failed(manager, record):
    from anura.core.task_record import CallbackState, DeliveryState

    assert record.callback_reservation.state == CallbackState.FAILED
    assert record.delivery == DeliveryState.DELIVERY_FAILED
    assert record.dispatch_source_id is None
    assert manager._failed_callbacks_count == 1


def test_schedule_dispatch_source_creation_failure_marks_callback_failed(manager, monkeypatch):
    record = dispatch_record(manager)
    failing_glib(monkeypatch, "creation")
    manager._schedule_dispatch(record, None, None)
    assert_dispatch_failed(manager, record)


def test_schedule_dispatch_set_callback_failure_marks_callback_failed(manager, monkeypatch):
    record = dispatch_record(manager)
    failing_glib(monkeypatch, "set_callback")
    manager._schedule_dispatch(record, None, None)
    assert_dispatch_failed(manager, record)


def test_schedule_dispatch_attach_exception_marks_callback_failed(manager, monkeypatch):
    record = dispatch_record(manager)
    failing_glib(monkeypatch, "attach")
    manager._schedule_dispatch(record, None, None)
    assert_dispatch_failed(manager, record)


def test_schedule_dispatch_failure_is_counted_exactly_once(manager, monkeypatch):
    record = dispatch_record(manager)
    failing_glib(monkeypatch, "creation")
    manager._schedule_dispatch(record, None, None)
    manager._schedule_dispatch(record, None, None)
    assert_dispatch_failed(manager, record)


def test_schedule_dispatch_zero_id_marks_callback_failed(manager, monkeypatch):
    record = dispatch_record(manager)
    failing_glib(monkeypatch, "zero")
    manager._schedule_dispatch(record, None, None)
    assert_dispatch_failed(manager, record)


@pytest.mark.parametrize("terminal", ["COMPLETED", "SUPPRESSED", "FAILED"])
def test_schedule_dispatch_preserves_terminal_callback(manager, monkeypatch, terminal):
    from anura.core.task_record import CallbackState

    record = dispatch_record(manager)
    record.callback_reservation.state = CallbackState[terminal]
    _, factory = failing_glib(monkeypatch, "creation")
    manager._schedule_dispatch(record, None, None)
    assert record.callback_reservation.state == CallbackState[terminal]
    factory.assert_not_called()
    assert getattr(manager, "_failed_callbacks_count", 0) == 0


def test_schedule_dispatch_concurrent_failure_is_counted_once(manager, monkeypatch):
    record = dispatch_record(manager)
    source, factory = failing_glib(monkeypatch, "creation")
    entered, release = threading.Event(), threading.Event()

    def fail_creation():
        entered.set()
        assert release.wait(3)
        raise RuntimeError("controlled failure")

    factory.side_effect = fail_creation
    worker = threading.Thread(target=manager._schedule_dispatch, args=(record, None, None))
    worker.start()
    assert entered.wait(3)
    try:
        manager._schedule_dispatch(record, None, None)
    finally:
        release.set()
        worker.join(3)
    assert not worker.is_alive()
    assert_dispatch_failed(manager, record)
    assert source.attach.call_count == 0
    factory.assert_called_once()


@pytest.mark.parametrize("attach_raises", [False, True])
def test_schedule_dispatch_does_not_overwrite_callback_during_attach(manager, monkeypatch, attach_raises):
    from anura.core.task_record import CallbackState, DeliveryState

    record = dispatch_record(manager)
    source, _ = failing_glib(monkeypatch, "none")

    def attach(_context):
        manager._dispatch_callback((record, None, None))
        if attach_raises:
            raise RuntimeError("attach reported failure after dispatch")
        return 17

    source.attach.side_effect = attach
    manager._schedule_dispatch(record, None, None)
    assert record.callback_reservation.state == CallbackState.SUPPRESSED
    assert record.delivery == DeliveryState.DELIVERY_SUPPRESSED
    assert record.dispatch_source_id is None
    assert getattr(manager, "_failed_callbacks_count", 0) == 0


def test_schedule_dispatch_failure_preserves_isolated_reconciliation(manager, monkeypatch):
    pool = ControlledPool()
    manager._process_executor = pool
    manager._isolated_cancellation_map = {}
    monkeypatch.setattr(manager, "_ensure_process_executor_locked", lambda: pool)
    task = manager.execute_isolated(lambda: None)
    reservation = observed_reservations(manager)[task]
    failing_glib(monkeypatch, "attach")
    pool.future.set_result("ok")
    assert_reconciled(manager, reservation)
    assert_dispatch_failed(manager, observed_records(manager)[task])


pytestmark = pytest.mark.usefixtures("observe_task_lifecycle")
