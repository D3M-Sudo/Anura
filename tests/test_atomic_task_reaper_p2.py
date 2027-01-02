"""Regression tests for releasing an unused process pool and its SyncManager."""

from concurrent.futures import ProcessPoolExecutor
import multiprocessing
from multiprocessing.connection import wait
import multiprocessing.managers
from pathlib import Path
import threading
import time

import pytest
from task_lifecycle_observer import observed_reservations

pytest.importorskip("gi")

from anura.core.atomic_task_manager import AtomicTaskManager
from anura.core.task_record import GenerationState, PoolGeneration, Reaper, SubmissionState


def hold_worker(entered, release):
    entered.set()
    return release.wait(15)


def wait_for_termination(generation, timeout=15):
    deadline = time.monotonic() + timeout
    tick = threading.Event()
    while generation.state != GenerationState.TERMINATED:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"generation remained {generation.state}: {generation.retained_reason}")
        tick.wait(min(0.01, max(0, deadline - time.monotonic())))


def assert_manager_exited(process):
    assert wait([process.sentinel], timeout=10), f"manager PID {process.pid} still running"
    process.join(timeout=1)
    assert process.exitcode == 0
    assert not Path(f"/proc/{process.pid}").exists()


def test_failed_cancellation_map_releases_real_unused_pool(monkeypatch):
    manager = AtomicTaskManager()
    failure = RuntimeError("controlled cancellation map failure")
    observed = {}
    register = manager._reaper.register

    def observe_register(generation):
        observed["generation"] = generation
        observed["executor"] = generation.executor
        observed["workers"] = dict(generation.executor._processes or {})
        register(generation)

    def fail_dict(sync_manager, *args, **kwargs):
        process = sync_manager._process
        observed["manager"] = sync_manager
        observed["process"] = process
        observed["pid"] = process.pid
        observed["alive_before"] = process.is_alive()
        raise failure

    monkeypatch.setattr(manager._reaper, "register", observe_register)
    monkeypatch.setattr(multiprocessing.managers.SyncManager, "dict", fail_dict)
    try:
        with pytest.raises(RuntimeError) as caught:
            manager.execute_isolated(lambda: None)
        assert caught.value is failure
        assert observed["alive_before"]
        generation = observed["generation"]
        assert isinstance(observed["executor"], ProcessPoolExecutor)
        assert not observed["workers"]
        assert not generation.submission_uncertain
        wait_for_termination(generation)
        assert_manager_exited(observed["process"])
        assert generation.executor is None and generation.process_manager is None
        assert generation not in manager._reaper.generations()
        assert len(observed_reservations(manager)) == 1, "expected one failed submission reservation"
        assert all(r.state == SubmissionState.FAILED_SUBMIT for r in observed_reservations(manager).values())
        print(
            f"manager_pid={observed['pid']} alive_before=True exitcode={observed['process'].exitcode} "
            f"generation={generation.state} workers=0 registered=False"
        )
    finally:
        manager.shutdown()
        manager._reaper.stop()
        # If an assertion fails, release the real manager after stopping the reaper.
        process = observed.get("process")
        if process is not None and process.is_alive():
            observed["manager"].shutdown()


def test_already_shutdown_unused_pool_releases_manager():
    ctx = multiprocessing.get_context("spawn")
    sync_manager = ctx.Manager()
    process = sync_manager._process
    executor = ProcessPoolExecutor(max_workers=1, mp_context=ctx)
    reaper = Reaper(object())
    generation = PoolGeneration(state=GenerationState.DRAINING, executor=executor, process_manager=sync_manager)
    try:
        executor.shutdown(wait=False, cancel_futures=True)
        assert executor._processes is None
        reaper.register(generation)
        reaper._teardown_one(generation)
        assert generation.state == GenerationState.TERMINATED
        assert generation not in reaper.generations()
        assert_manager_exited(process)
    finally:
        if process.is_alive():
            sync_manager.shutdown()


def test_shutdown_pool_with_prior_work_retains_unproven_resources():
    ctx = multiprocessing.get_context("spawn")
    sync_manager = ctx.Manager()
    executor = ProcessPoolExecutor(max_workers=1, mp_context=ctx)
    entered, release = sync_manager.Event(), sync_manager.Event()
    reaper = Reaper(object())
    generation = PoolGeneration(state=GenerationState.DRAINING, executor=executor, process_manager=sync_manager)
    manager_thread = None
    try:
        future = executor.submit(hold_worker, entered, release)
        assert entered.wait(10)
        manager_thread = executor._executor_manager_thread
        executor.shutdown(wait=False, cancel_futures=True)
        assert executor._processes is None
        reaper.register(generation)
        reaper._teardown_one(generation)
        assert generation.state == GenerationState.RETAINED
        assert generation.process_manager is sync_manager
        assert sync_manager._process.is_alive()
        assert reaper.generations() == [generation]
        release.set()
        assert future.result(timeout=10)
    finally:
        release.set()
        if manager_thread is not None:
            manager_thread.join(20)
            assert not manager_thread.is_alive()
        executor.shutdown(wait=True)
        sync_manager.shutdown()


pytestmark = pytest.mark.usefixtures("observe_task_lifecycle")
