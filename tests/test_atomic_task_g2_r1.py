"""G2-R1: an isolated submission must be admitted before running its command."""

from concurrent.futures import CancelledError, ProcessPoolExecutor
from pathlib import Path
import threading
import time
from unittest.mock import MagicMock

import pytest
from task_lifecycle_observer import observed_records, observed_reservations

pytest.importorskip("gi")

import anura.core.atomic_task_manager as task_module
from anura.core.atomic_task_manager import AtomicTaskManager, _isolated_process_worker
from anura.core.task_record import GenerationState, ReconciliationState, SubmissionState


def probed_worker(command, args, task_id, shared_map):
    shared_map["worker_probe"].set()
    return _isolated_process_worker(command, args, task_id, shared_map)


def write_marker(path, task_id=None, status_callback=None):
    Path(path).write_text(task_id)
    return 42


def wait_for(predicate, timeout=12):
    deadline = time.monotonic() + timeout
    tick = threading.Event()
    while not predicate():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("condition not reached")
        tick.wait(min(0.01, remaining))


def process_identity(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields = stat[stat.rfind(")") + 2 :].split()
        return (pid, fields[19], fields[0])
    except FileNotFoundError:
        return None


@pytest.fixture
def manager():
    instance = AtomicTaskManager()
    yield instance
    instance.shutdown()
    instance._reaper.stop()


def test_isolated_submit_enqueue_then_raise_does_not_execute_rejected_work(manager, monkeypatch, tmp_path):
    failure = RuntimeError("enqueue failed")
    entered = threading.Event()
    release = threading.Event()
    worker_finished = threading.Event()
    calls = []

    class EnqueueThenRaise:
        def submit(self, fn, command, args, task_id, shared_map):
            def run():
                entered.set()
                assert release.wait(5)
                try:
                    fn(command, args, task_id, shared_map)
                except CancelledError:
                    calls.append("rejected")
                finally:
                    worker_finished.set()

            threading.Thread(target=run, daemon=True).start()
            assert entered.wait(5)
            raise failure

        def shutdown(self, **kwargs):
            pass

    backend = EnqueueThenRaise()
    manager._process_executor = backend
    manager._isolated_cancellation_map = {}
    monkeypatch.setattr(manager, "_ensure_process_executor_locked", lambda: backend)
    marker = tmp_path / "must-not-run"
    try:
        with pytest.raises(RuntimeError) as caught:
            manager.execute_isolated(write_marker, args=(str(marker),))
        assert caught.value is failure
    finally:
        release.set()
    assert worker_finished.wait(5)
    assert calls == ["rejected"]
    assert not marker.exists()
    assert manager._in_flight_count == 0
    assert all(r.reconciliation == ReconciliationState.RECONCILED for r in observed_reservations(manager).values())


def test_isolated_generic_submit_failure_transfers_untrusted_pool_to_reaper(manager, monkeypatch):
    failure = RuntimeError("generic submit failure")
    shutdown = threading.Event()

    class Backend:
        def submit(self, *args):
            raise failure

        def shutdown(self, **kwargs):
            shutdown.set()

    backend = Backend()
    manager._process_executor = backend
    manager._isolated_cancellation_map = {}
    monkeypatch.setattr(manager, "_ensure_process_executor_locked", lambda: backend)
    with pytest.raises(RuntimeError) as caught:
        manager.execute_isolated(lambda: None)
    assert caught.value is failure
    assert shutdown.wait(5)
    (generation,) = manager._reaper.generations()
    assert generation.executor is backend
    assert generation.submission_uncertain
    assert manager._process_executor is None
    assert manager._isolated_cancellation_map is None
    assert manager._in_flight_count == 0


def test_isolated_submit_failure_preserves_original_exception_after_pool_teardown(manager, monkeypatch):
    failure = RuntimeError("original submission error")
    backend = MagicMock()
    backend.submit.side_effect = failure
    manager._process_executor = backend
    manager._isolated_cancellation_map = {}
    monkeypatch.setattr(manager, "_ensure_process_executor_locked", lambda: backend)
    monkeypatch.setattr(manager, "_teardown_process_executor_locked", MagicMock(side_effect=ValueError("cleanup")))
    with pytest.raises(RuntimeError) as caught:
        manager.execute_isolated(lambda: None)
    assert caught.value is failure
    (reservation,) = observed_reservations(manager).values()
    assert reservation.error is failure
    assert reservation.state == SubmissionState.FAILED_SUBMIT
    assert reservation.reconciliation == ReconciliationState.RECONCILED
    assert manager._in_flight_count == 0
    monkeypatch.undo()


def test_real_process_pool_submit_failure_after_worker_received_work(manager, monkeypatch, tmp_path):
    failure = RuntimeError("injected manager-thread startup failure")
    workers = []
    probe = None

    class FailingStartPool(ProcessPoolExecutor):
        def _start_executor_manager_thread(self):
            super()._start_executor_manager_thread()
            workers.extend(self._processes.values())
            assert probe.wait(10), "worker did not receive queued work"
            raise failure

    monkeypatch.setattr(task_module, "ProcessPoolExecutor", FailingStartPool)
    monkeypatch.setattr(task_module, "_isolated_process_worker", probed_worker)
    manager._get_process_executor()
    generation = manager._pool_generation
    ipc = generation.process_manager._process
    probe = generation.process_manager.Event()
    generation.cancellation_map["worker_probe"] = probe
    ipc_identity = process_identity(ipc.pid)
    marker = tmp_path / "rejected-command"
    with pytest.raises(RuntimeError) as caught:
        manager.execute_isolated(write_marker, args=(str(marker),))
    assert caught.value is failure
    assert workers
    worker_identities = [process_identity(p.pid) for p in workers]
    wait_for(lambda: generation.state == GenerationState.TERMINATED)
    assert not marker.exists()
    assert ipc.exitcode == 0 and not ipc.is_alive()
    assert all(p.exitcode is not None and not p.is_alive() for p in workers)
    assert process_identity(ipc.pid) is None
    assert all(process_identity(p.pid) is None for p in workers)
    assert ipc_identity and all(worker_identities)
    assert generation not in manager._reaper.generations()
    assert generation.executor is None and generation.process_manager is None
    assert manager._in_flight_count == 0
    # A fresh generation remains usable after the failed submission.
    monkeypatch.setattr(task_module, "ProcessPoolExecutor", ProcessPoolExecutor)
    monkeypatch.setattr(task_module, "_isolated_process_worker", _isolated_process_worker)
    task = manager.execute_isolated(write_marker, args=(str(tmp_path / "accepted-command"),))
    assert observed_records(manager)[task].future.result(timeout=12) == 42
    assert (tmp_path / "accepted-command").exists()
    report = manager.shutdown_and_drain(12)
    assert report.termination_proven
    assert report.ipc_released


def test_real_process_pool_submit_failure_during_worker_start_is_recoverable(manager, monkeypatch, tmp_path):
    failure = RuntimeError("worker startup failed before process creation")
    queued_counts = []

    class FailingWorkerStartPool(ProcessPoolExecutor):
        def _spawn_process(self):
            queued_counts.append(len(self._pending_work_items))
            raise failure

    monkeypatch.setattr(task_module, "ProcessPoolExecutor", FailingWorkerStartPool)
    manager._get_process_executor()
    generation = manager._pool_generation
    ipc_manager = generation.process_manager
    ipc = ipc_manager._process
    identity = process_identity(ipc.pid)
    marker = tmp_path / "rejected-command"
    try:
        with pytest.raises(RuntimeError) as caught:
            manager.execute_isolated(write_marker, args=(str(marker),))
        assert caught.value is failure
        assert queued_counts == [1]
        wait_for(lambda: generation.state == GenerationState.RETAINED)
        assert generation in manager._reaper.generations()
        assert generation.process_manager is ipc_manager
        assert generation.executor is not None
        assert generation.submission_uncertain
        assert not marker.exists()
        assert identity and process_identity(ipc.pid)
        assert manager._in_flight_count == 0

        monkeypatch.setattr(task_module, "ProcessPoolExecutor", ProcessPoolExecutor)
        task = manager.execute_isolated(write_marker, args=(str(tmp_path / "accepted-command"),))
        replacement = manager._pool_generation
        assert observed_records(manager)[task].future.result(timeout=12) == 42
        assert (tmp_path / "accepted-command").exists()
        assert replacement is not generation
        manager.shutdown()
        wait_for(lambda: replacement.state == GenerationState.TERMINATED)
    finally:
        # The injected _spawn_process never creates a child. The production
        # reaper cannot infer that fact, so it conservatively retains ownership.
        manager._reaper.stop()
        if ipc.is_alive():
            ipc_manager.shutdown()
    assert ipc.exitcode == 0
    assert process_identity(ipc.pid) is None


pytestmark = pytest.mark.usefixtures("observe_task_lifecycle")
