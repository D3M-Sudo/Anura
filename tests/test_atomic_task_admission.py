"""Regression tests for ANURA-TS-001 C1/C2 admission and lane semantics."""

from concurrent.futures import Future
import threading

import pytest
from task_lifecycle_observer import observed_records, observed_reservations

pytest.importorskip("gi")

from gi.repository import Gio

from anura.core.atomic_task_manager import AtomicTaskManager, _Lane
from anura.core.task_record import (
    AdmissionState,
    DeliveryState,
    ExecutionState,
    GenerationState,
    ManagerState,
    PoolGeneration,
    Reaper,
    ReconciliationState,
    SubmissionReservation,
    SubmissionState,
    TaskRecord,
    TerminalTaskStore,
)


class BlockingExecutor:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def submit(self, *args, **kwargs):
        self.calls += 1
        if self.calls == 1:
            self.entered.set()
            assert self.release.wait(timeout=3)
        return Future()

    def shutdown(self, wait=False, cancel_futures=False):
        return None


class AcceptingExecutor:
    def submit(self, *args, **kwargs):
        return Future()

    def shutdown(self, wait=False, cancel_futures=False):
        return None


class RejectingExecutor:
    def submit(self, *args, **kwargs):
        raise RuntimeError("controlled submit rejection")

    def shutdown(self, wait=False, cancel_futures=False):
        return None


def test_admission_and_submit_are_serialized_against_shutdown():
    manager = AtomicTaskManager()
    executor = BlockingExecutor()
    manager._executor = executor
    submitted = {}

    worker = threading.Thread(target=lambda: submitted.setdefault("task_id", manager.execute(lambda: None)))
    worker.start()
    assert executor.entered.wait(timeout=3)

    shutdown_started = threading.Event()

    def shutdown():
        shutdown_started.set()
        manager.shutdown()

    closer = threading.Thread(target=shutdown)
    closer.start()
    assert shutdown_started.wait(timeout=3)

    # Prove the submit call still owns the admission lock; this avoids relying
    # on thread scheduling to infer that shutdown is blocked behind it.
    acquired = manager._state_lock.acquire(timeout=0.05)
    if acquired:
        manager._state_lock.release()
    assert not acquired
    assert manager._manager_state is ManagerState.RUNNING
    executor.release.set()
    worker.join(timeout=3)
    closer.join(timeout=3)

    assert not worker.is_alive()
    assert not closer.is_alive()
    task_id = submitted["task_id"]
    reservation = observed_reservations(manager)[task_id]
    assert reservation.state is SubmissionState.ACCEPTED
    assert reservation.reconciliation is ReconciliationState.RECONCILED
    assert manager._manager_state is ManagerState.SHUTDOWN
    assert manager._executor is None


def test_stale_accepted_submission_cannot_take_lane_ownership():
    manager = AtomicTaskManager()
    current_id = "current-task"
    stale_id = "stale-task"
    current_cancellable = Gio.Cancellable.new()
    stale_cancellable = Gio.Cancellable.new()
    manager._lanes["ocr"] = _Lane(current_id, current_cancellable)
    manager._latest_admitted_seq["ocr"] = 2
    observed_reservations(manager)[stale_id] = SubmissionReservation(
        task_id=stale_id,
        lane="ocr",
        admission_seq=1,
        state=SubmissionState.ACCEPTED,
    )
    observed_reservations(manager)[stale_id].cancellable = stale_cancellable
    observed_records(manager)[stale_id] = TaskRecord(
        task_id=stale_id,
        lane="ocr",
        admission_seq=1,
        admission=AdmissionState.ACCEPTED,
        submission=SubmissionState.ACCEPTED,
        execution=ExecutionState.QUEUED,
        cancellable=stale_cancellable,
    )

    with manager._state_lock:
        signals = manager._commit_supersession("ocr", stale_id, 1)
    manager._send_local_cancellations(signals)

    assert manager._lanes["ocr"].task_id == current_id
    assert not current_cancellable.is_cancelled()
    assert stale_cancellable.is_cancelled()
    assert observed_records(manager)[stale_id].delivery is DeliveryState.SUPERSEDED
    manager.shutdown()


def test_dispatch_uses_default_errorback_when_none_is_supplied(monkeypatch):
    manager = AtomicTaskManager()
    task_id = "failed-task"
    cancellable = Gio.Cancellable.new()
    error = RuntimeError("controlled task failure")
    record = TaskRecord(
        task_id=task_id,
        lane="ocr",
        admission=AdmissionState.ACCEPTED,
        submission=SubmissionState.ACCEPTED,
        execution=ExecutionState.EXECUTION_FAILED,
        cancellable=cancellable,
        error=error,
        traceback_str="controlled traceback",
    )
    observed_records(manager)[task_id] = record
    manager._lanes["ocr"] = _Lane(task_id, cancellable)
    reported = []
    monkeypatch.setattr(manager, "_default_errorback", lambda exc, tb: reported.append((exc, tb)))

    manager._dispatch_callback((record, None, None))

    assert reported == [(error, "controlled traceback")]
    manager.shutdown()


def test_reaper_retains_generation_when_worker_termination_is_unproven():
    reaper = Reaper(owner=object())
    generation = PoolGeneration(
        state=GenerationState.DRAINING,
        executor=AcceptingExecutor(),
    )

    reaper.register(generation)
    reaper._teardown_one(generation)

    assert generation.state is GenerationState.RETAINED
    assert generation.retained_reason == "executor shutdown requested; worker termination unproven"
    assert reaper._owned[generation.generation_id] is generation


def test_terminal_store_update_does_not_evict_another_tombstone():
    store = TerminalTaskStore(max_entries=2)
    store.add("older", "ocr", "failed")
    store.add("newer", "tts", "failed")

    store.add("newer", "tts", "superseded")

    assert store.get("older") is not None
    assert store.get("newer")["final_state"] == "superseded"


def test_isolated_submit_failure_preserves_previous_lane_owner(monkeypatch):
    manager = AtomicTaskManager()
    current_id = "previous-owner"
    current_cancellable = Gio.Cancellable.new()
    manager._lanes["ocr"] = _Lane(current_id, current_cancellable)
    manager._isolated_cancellation_map = {}
    rejecting = RejectingExecutor()
    monkeypatch.setattr(manager, "_ensure_process_executor_locked", lambda: rejecting)

    with pytest.raises(RuntimeError, match="controlled submit rejection") as failure:
        manager.execute_isolated(lambda: None, lane="ocr")
    (reservation,) = observed_reservations(manager).values()
    new_id = reservation.task_id

    assert manager._lanes["ocr"].task_id == current_id
    assert not current_cancellable.is_cancelled()
    assert reservation.state is SubmissionState.FAILED_SUBMIT
    assert reservation.reconciliation is ReconciliationState.RECONCILED
    assert reservation.error is failure.value
    assert new_id not in manager._isolated_cancellation_map
    manager.shutdown()


def test_concurrent_thread_admissions_commit_in_serialized_order():
    manager = AtomicTaskManager()
    executor = BlockingExecutor()
    manager._executor = executor
    task_ids = {}

    first = threading.Thread(target=lambda: task_ids.setdefault("first", manager.execute(lambda: None, lane="ocr")))
    second = threading.Thread(target=lambda: task_ids.setdefault("second", manager.execute(lambda: None, lane="ocr")))

    first.start()
    assert executor.entered.wait(timeout=3)
    second.start()
    executor.release.set()
    first.join(timeout=3)
    second.join(timeout=3)

    assert not first.is_alive()
    assert not second.is_alive()
    first_record = observed_records(manager)[task_ids["first"]]
    second_record = observed_records(manager)[task_ids["second"]]
    assert first_record.admission_seq < second_record.admission_seq
    assert manager._current_lane_task_id("ocr") == task_ids["second"]
    assert manager.is_cancelled(task_ids["first"])
    manager.shutdown()


def test_isolated_success_supersedes_only_after_executor_accepts(monkeypatch):
    manager = AtomicTaskManager()
    old_id = "previous-isolated-owner"
    old_cancellable = Gio.Cancellable.new()
    manager._lanes["ocr"] = _Lane(old_id, old_cancellable)
    manager._isolated_cancellation_map = {}
    accepting = AcceptingExecutor()
    monkeypatch.setattr(manager, "_ensure_process_executor_locked", lambda: accepting)

    new_id = manager.execute_isolated(lambda: None, lane="ocr")
    reservation = observed_reservations(manager)[new_id]

    assert reservation.state is SubmissionState.ACCEPTED
    assert reservation.reconciliation is ReconciliationState.RECONCILED
    assert manager._current_lane_task_id("ocr") == new_id
    assert old_cancellable.is_cancelled()
    manager.shutdown()


pytestmark = pytest.mark.usefixtures("observe_task_lifecycle")
