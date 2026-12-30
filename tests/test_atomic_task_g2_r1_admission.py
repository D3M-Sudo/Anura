"""G2-R1 admission publication failures using a real spawn executor and IPC."""

from concurrent.futures import CancelledError
from pathlib import Path
import threading
import time

import pytest
from task_lifecycle_observer import observed_records, observed_reservations

pytest.importorskip("gi")

from gi.repository import GLib

import anura.core.atomic_task_manager as task_module
from anura.core.atomic_task_manager import AtomicTaskManager, _isolated_process_worker
from anura.core.task_record import (
    AdmissionState,
    CallbackState,
    DeliveryState,
    ExecutionState,
    ReconciliationState,
    SubmissionState,
)


class PublicationMap:
    """Forward real IPC operations, injecting a lost or unapplied response."""

    def __init__(self, proxy, mode, worker_entered, command_started):
        self.proxy = proxy
        self.mode = mode
        self.worker_entered = worker_entered
        self.command_started = command_started

    def __setitem__(self, key, value):
        if self.mode != "normal" and key.startswith("admission:") and value is True:
            assert self.worker_entered.wait(12), "worker never received the submission"
            if self.mode == "before":
                raise OSError("publication failed before write")
            self.proxy[key] = value
            assert self.command_started.wait(12), "accepted command never started"
            raise OSError("publication response lost after write")
        self.proxy[key] = value

    def get(self, key, default=None):
        return self.proxy.get(key, default)

    def pop(self, key, default=None):
        return self.proxy.pop(key, default)


def observed_worker(command, args, task_id, shared_map):
    shared_map.worker_entered.set()
    return _isolated_process_worker(command, args, task_id, shared_map)


def controlled_command(started, release, marker, task_id=None, status_callback=None):
    Path(marker).write_text(task_id)
    started.set()
    assert release.wait(20), "command release deadline"
    return "completed"


def pump_until(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    context = GLib.MainContext.default()
    tick = threading.Event()
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError("dispatch deadline")
        if context.pending():
            context.iteration(False)
        else:
            tick.wait(0.01)


@pytest.fixture
def setup_manager(monkeypatch):
    manager = AtomicTaskManager()
    manager._get_process_executor()
    generation = manager._pool_generation
    ipc = generation.process_manager
    entered, started, release = ipc.Event(), ipc.Event(), ipc.Event()
    monkeypatch.setattr(task_module, "_isolated_process_worker", observed_worker)
    yield manager, generation, entered, started, release
    release.set()
    report = manager.shutdown_and_drain(15)
    assert report.termination_proven and report.ipc_released


def install_map(manager, mode, entered, started):
    proxy = manager._isolated_cancellation_map
    manager._isolated_cancellation_map = PublicationMap(proxy, mode, entered, started)


def assert_accepted_once(manager, task):
    reservation = observed_reservations(manager)[task]
    record = observed_records(manager)[task]
    assert reservation.state == SubmissionState.ACCEPTED
    assert record.admission == AdmissionState.ACCEPTED
    assert reservation.reconciliation == ReconciliationState.RECONCILED
    assert reservation.counter_decremented
    manager._transfer_to_reconciler(reservation)
    assert manager._in_flight_count == 0
    return record


@pytest.mark.timeout(60)
def test_admission_publication_failure_before_write(setup_manager, tmp_path):
    # The real worker waits up to 30 seconds for admission=False to resolve.
    # Give this test additional time for worker completion and GLib callback delivery;
    # the workflow-wide pytest timeout is otherwise also 30 seconds.
    manager, generation, entered, started, release = setup_manager
    install_map(manager, "before", entered, started)
    successes, errors = [], []
    marker = tmp_path / "must-not-run"
    task = manager.execute_isolated(
        controlled_command,
        args=(started, release, str(marker)),
        callback=successes.append,
        errorback=lambda exc, tb: errors.append((exc, tb)),
    )
    record = assert_accepted_once(manager, task)
    pump_until(lambda: record.callback_reservation.state == CallbackState.COMPLETED, timeout=45)
    assert entered.is_set()
    assert record.future.done()
    assert isinstance(record.future.exception(), CancelledError)
    assert isinstance(record.error, CancelledError)
    assert record.execution == ExecutionState.EXECUTION_FAILED
    assert not started.is_set() and not marker.exists()
    assert len(errors) == 1 and errors[0][0] is record.error
    assert successes == []
    assert record.delivery == DeliveryState.DELIVERED
    manager._schedule_dispatch(record, record.callback, record.errorback)
    assert len(errors) == 1
    assert_accepted_once(manager, task)
    assert manager._pool_generation is generation


def test_admission_publication_response_lost_after_write(setup_manager, tmp_path):
    manager, generation, entered, started, release = setup_manager
    install_map(manager, "after", entered, started)
    successes, errors = [], []
    marker = tmp_path / "executed"
    task = manager.execute_isolated(
        controlled_command,
        args=(started, release, str(marker)),
        callback=successes.append,
        errorback=lambda exc, tb: errors.append((exc, tb)),
    )
    record = assert_accepted_once(manager, task)
    assert started.is_set() and marker.read_text() == task
    assert not record.future.done()
    release.set()
    pump_until(lambda: record.callback_reservation.state == CallbackState.COMPLETED)
    assert record.future.result(timeout=5) == "completed"
    assert record.execution == ExecutionState.EXECUTION_FINISHED
    assert record.delivery == DeliveryState.DELIVERED
    assert successes == ["completed"] and errors == []
    manager._schedule_dispatch(record, record.callback, record.errorback)
    assert successes == ["completed"] and errors == []
    assert_accepted_once(manager, task)
    assert manager._pool_generation is generation


def test_lost_publication_response_preserves_latest_wins(setup_manager, tmp_path):
    manager, generation, entered, started, release = setup_manager
    install_map(manager, "after", entered, started)
    successes, errors, superseded = [], [], []
    first = manager.execute_isolated(
        controlled_command,
        args=(started, release, str(tmp_path / "first")),
        callback=successes.append,
        errorback=lambda exc, tb: errors.append(exc),
        on_superseded=superseded.append,
    )
    manager._isolated_cancellation_map.mode = "normal"
    ipc = generation.process_manager
    next_started = ipc.Event()
    second = manager.execute_isolated(
        controlled_command,
        args=(next_started, release, str(tmp_path / "second")),
        callback=successes.append,
        errorback=lambda exc, tb: errors.append(exc),
    )
    assert manager._current_lane_task_id("default") == second
    release.set()
    first_record = observed_records(manager)[first]
    second_record = observed_records(manager)[second]
    pump_until(
        lambda: (
            first_record.callback_reservation.state == CallbackState.SUPPRESSED
            and second_record.callback_reservation.state == CallbackState.COMPLETED
        )
    )
    assert first_record.future.result(timeout=5) == "completed"
    assert second_record.future.result(timeout=5) == "completed"
    assert (tmp_path / "first").read_text() == first
    assert (tmp_path / "second").read_text() == second
    assert first_record.delivery == DeliveryState.DELIVERY_SUPPRESSED
    assert second_record.delivery == DeliveryState.DELIVERED
    assert successes == ["completed"] and errors == [] and superseded == [first]
    assert_accepted_once(manager, first)
    assert_accepted_once(manager, second)


pytestmark = pytest.mark.usefixtures("observe_task_lifecycle")
