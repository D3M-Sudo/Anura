# This file is part of Anura.
# Copyright (C) 2026 D3M-Sudo (Anura)
#
# SPDX-License-Identifier: MIT

from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
import multiprocessing
import multiprocessing.managers
import threading
import time
import traceback
from typing import Any
import uuid

import gi

# Set the GTK version requirements before importing GI modules.
gi.require_version("GLib", "2.0")
gi.require_version("Gio", "2.0")

from gi.repository import Gio, GLib  # noqa: E402
from loguru import logger  # noqa: E402

from anura.core.task_record import (  # noqa: E402
    AdmissionState,
    CallbackState,
    CancellationState,
    DeliveryState,
    ExecutionState,
    GenerationState,
    ManagerState,
    PoolGeneration,
    Reaper,
    ReconciliationState,
    ShutdownOutcome,
    ShutdownReport,
    SubmissionReservation,
    SubmissionState,
    TaskRecord,
    TerminalTaskStore,
)
from anura.utils.singleton import get_instance  # noqa: E402

# Use a default lane for callers that do not need task-specific lanes. Tasks in one lane
# supersede each other; tasks in different lanes never do (#507).
DEFAULT_LANE = "default"

# Keep application workloads in separate lanes so a new screenshot or OCR task cannot cancel TTS
# generation, and a file cleanup must not cancel an OCR task.
OCR_LANE = "ocr"
TTS_LANE = "tts"
CLEANUP_LANE = "cleanup"
# Give clipboard image decoding its own lane so a new paste supersedes
# the previous decode without touching OCR or TTS work (#581).
CLIPBOARD_LANE = "clipboard"
# Keep history exports from superseding OCR, TTS, or clipboard work.
EXPORT_LANE = "export"


class _Lane:
    """The single in-flight task of one lane."""

    __slots__ = ("cancellable", "task_id")

    def __init__(self, task_id: str, cancellable: Gio.Cancellable) -> None:
        self.task_id = task_id
        self.cancellable = cancellable


def _isolated_process_worker(command: "Callable", args: tuple, task_id: str, shared_map) -> object:
    """
    Top-level picklable entry point for ProcessPoolExecutor.

    Must live at module level: local closures (nested functions that capture
    the enclosing scope via ``self``) cannot be pickled by the 'spawn'
    multiprocessing context required for safe GTK/GObject interaction.

    Child-process logging note: with the 'spawn' context, loguru is freshly
    imported inside the worker and re-installs its default DEBUG stderr sink,
    flooding the terminal during every OCR run (e.g. after drag & drop).
    Silence it here: the parent process already owns stderr + rotary file
    logging, and results/errors are reported back via the Future/shared_map.

    Note: cross-process status callbacks via ``GLib.idle_add`` are not
    supported here because ``idle_add`` in a child process targets the
    child's (non-existent) GLib main loop, not the parent's.  Status
    updates from isolated workers must be delivered through the shared
    cancellation map or a dedicated IPC channel.
    """
    mgr = get_atomic_manager()
    logger.remove()  # Silence child's re-imported default DEBUG stderr sink.
    mgr.set_isolated_cancellation_map(shared_map)
    return command(*args, task_id=task_id, status_callback=None)


class AtomicTaskResult:
    """Wrapper for task results with versioning metadata."""

    def __init__(
        self,
        task_id: str,
        lane: str = DEFAULT_LANE,
        data: object = None,
        error: Exception | None = None,
        traceback_str: str | None = None,
    ) -> None:
        self.task_id = task_id
        self.lane = lane
        self.data = data
        self.error = error
        self.traceback_str = traceback_str


class AtomicTaskManager:
    """
    Coordinate background work across independent execution lanes.

    Thread and process executors handle their respective task types; UUID-based
    lane ownership prevents superseded or cancelled work from dispatching stale
    results to the UI.
    """

    def __init__(self) -> None:
        # Keep one slot per lane so a task only supersedes work in its own lane.
        # This prevents OCR, TTS, and cleanup from invalidating one another (#507).
        self._lanes: dict[str, _Lane] = {}
        self._executor: ThreadPoolExecutor | None = None
        self._process_executor: ProcessPoolExecutor | None = None
        self._process_manager: multiprocessing.managers.SyncManager | None = None
        self._isolated_cancellation_map: Any | None = None
        self._state_lock = threading.Lock()
        logger.debug("AtomicTaskManager: Initialized (lazy executors, per-lane slots)")

        # Initialize the extended task lifecycle tracking state.
        self._task_records: dict[str, TaskRecord] = {}
        self._reservations: dict[str, SubmissionReservation] = {}
        self._terminal_store = TerminalTaskStore()
        self._pool_generation: PoolGeneration | None = None
        self._manager_state: ManagerState = ManagerState.RUNNING
        self._admission_seq_counter: int = 0
        self._committed_versions: dict[str, int] = {}
        self._latest_admitted_seq: dict[str, int] = {}
        self._in_flight_count: int = 0
        self._last_shutdown_report: ShutdownReport | None = None
        self._init_lock = threading.Lock()
        # Initialize the reaper that manages retained resources.
        self._reaper = Reaper(owner=self, timeout=5.0)

    def _next_admission_seq(self) -> int:
        self._admission_seq_counter += 1
        return self._admission_seq_counter

    def _transfer_to_reconciler(self, reservation: SubmissionReservation) -> None:
        """Transfer responsibility to reconciler. One-shot, idempotent."""
        if reservation.reconciliation == ReconciliationState.RECONCILED:
            return
        reservation.reconciliation = ReconciliationState.RECONCILED
        if not reservation.counter_decremented:
            reservation.counter_decremented = True
            self._in_flight_count -= 1
        # Record terminal reservations in the terminal store.
        if reservation.state in (SubmissionState.REJECTED, SubmissionState.FAILED_SUBMIT):
            self._terminal_store.add(reservation.task_id, reservation.lane, reservation.state.value, "reconciled")

    def _commit_supersession(self, lane: str, task_id: str, admission_seq: int) -> None:
        """Commit supersession only after ACCEPTED. Uses monotonic admission_seq.

        MUST be called with _state_lock already held. Does NOT acquire _state_lock.
        """
        committed_version = self._committed_versions.get(lane, 0) + 1

        # Admission order, not submit completion order, determines lane ownership.
        # An older accepted submission must never replace a newer admission.
        if admission_seq < self._latest_admitted_seq.get(lane, 0):
            reservation = self._reservations.get(task_id)
            cancellable = getattr(reservation, "cancellable", None) if reservation else None
            if cancellable is not None and not cancellable.is_cancelled():
                cancellable.cancel()
            task_record = self._task_records.get(task_id)
            if task_record is not None:
                task_record.delivery = DeliveryState.SUPERSEDED
                task_record.cancellation = CancellationState.CANCEL_REQUESTED
            return

        self._committed_versions[lane] = committed_version

        # Supersede the previous task in this lane.
        previous = self._lanes.get(lane)
        if (
            previous is not None
            and previous.task_id != task_id
            and hasattr(previous, "cancellable")
            and previous.cancellable is not None
        ):
            if not previous.cancellable.is_cancelled():
                previous.cancellable.cancel()
            # Mark the previous task as superseded in its task record.
            old_record = self._task_records.get(previous.task_id)
            if old_record is not None:
                old_record.delivery = DeliveryState.SUPERSEDED

        # Commit the new task as the lane owner.
        reservation = self._reservations.get(task_id)
        cancellable = getattr(reservation, "cancellable", None) if reservation else None
        if cancellable is None:
            cancellable = Gio.Cancellable.new()
        self._lanes[lane] = _Lane(task_id, cancellable)

    @property
    def _current_task_id(self) -> str | None:
        """Task id of the DEFAULT_LANE (backwards-compatible read-only view)."""
        state = self._lanes.get(DEFAULT_LANE)
        return state.task_id if state is not None else None

    @property
    def _cancellable(self) -> Gio.Cancellable | None:
        """Cancellable of the DEFAULT_LANE (backwards-compatible read-only view)."""
        state = self._lanes.get(DEFAULT_LANE)
        return state.cancellable if state is not None else None

    def _begin_lane_locked(self, lane: str, task_id: str) -> tuple[Gio.Cancellable, str | None]:
        """Start *task_id* in *lane*, cancelling the previous task of that lane.

        MUST be called with ``_state_lock`` held. Returns the new cancellable and
        the superseded task id (if any).
        """
        previous = self._lanes.get(lane)
        superseded: str | None = None
        if previous is not None:
            if not previous.cancellable.is_cancelled():
                previous.cancellable.cancel()
            superseded = previous.task_id

        cancellable = Gio.Cancellable.new()
        self._lanes[lane] = _Lane(task_id, cancellable)
        return cancellable, superseded

    def _get_executor(self) -> ThreadPoolExecutor:
        """Lazy initialization of the thread executor."""
        with self._state_lock:
            if self._executor is None:
                # ThreadPoolExecutor does not support setting daemon=True directly.
                # Lazy initialization ensures these threads only exist when needed.
                self._executor = ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="AnuraAtomicWorker",
                )
            return self._executor

    def _ensure_process_executor_locked(self) -> ProcessPoolExecutor:
        """Initialize or recover the process executor. MUST be called with _state_lock held."""
        if self._process_executor is not None:
            # Detect a broken pool, such as one whose worker was killed by a Tesseract crash.
            # A broken executor raises BrokenProcessPool on every subsequent submit().
            # Tear it down and recreate it before submitting the next task.
            try:
                if self._process_executor._broken:  # type: ignore[attr-defined]
                    logger.warning("AtomicTaskManager: Detected broken process pool — recovering")
                    self._teardown_process_executor_locked()
            except AttributeError:
                # The _broken attribute is a CPython implementation detail.
                # If it is unavailable, result_wrapper handles BrokenProcessPool during submission.
                pass

        if self._process_executor is None:
            # Use one worker for process-isolated OCR tasks to avoid memory
            # pressure while still bypassing the GIL.
            # Use the spawn context to remain safe with GTK and GObject.
            ctx = multiprocessing.get_context("spawn")
            self._process_executor = ProcessPoolExecutor(max_workers=1, mp_context=ctx)
            self._process_manager = ctx.Manager()
            self._isolated_cancellation_map = self._process_manager.dict()
            # Create a pool generation for this executor.
            gen = PoolGeneration(
                state=GenerationState.ACTIVE,
                owner=self,
                executor=self._process_executor,
                process_manager=self._process_manager,
                cancellation_map=self._isolated_cancellation_map,
            )
            self._pool_generation = gen
            logger.info("AtomicTaskManager: Initialized process executor for OCR isolation")
        return self._process_executor

    def _teardown_process_executor_locked(self) -> None:
        """Shut down and discard the broken process executor. MUST be called with _state_lock held."""
        # Update the pool generation state.
        gen = self._pool_generation
        if gen is not None:
            gen.state = GenerationState.DRAINING
        try:
            if self._process_executor:
                # Wait during teardown so worker processes are reaped and do not become orphans.
                self._process_executor.shutdown(wait=True, cancel_futures=True)
        except (RuntimeError, OSError) as e:
            logger.debug(f"AtomicTaskManager: Executor shutdown omitted or failed: {e}")
        try:
            if self._process_manager is not None:
                self._process_manager.shutdown()
        except (RuntimeError, OSError) as e:
            logger.debug(f"AtomicTaskManager: Process manager shutdown omitted or failed: {e}")
        if gen is not None:
            gen.state = GenerationState.TERMINATED
            gen.executor = None
            gen.process_manager = None
            gen.cancellation_map = None
        self._process_executor = None
        self._process_manager = None
        self._isolated_cancellation_map = None
        self._pool_generation = None

    def _handle_broken_pool(self, failed_executor: ProcessPoolExecutor) -> None:
        """Reset the process pool only if it is still the one that failed (#526).

        A stale ``BrokenProcessPool`` callback can run after another submission
        already detected the failure and installed a replacement; tearing down
        unconditionally would kill that healthy pool.
        """
        with self._state_lock:
            if self._process_executor is not failed_executor:
                logger.debug("AtomicTaskManager: broken-pool report from a replaced executor ignored")
                return
            logger.error("AtomicTaskManager: Process pool broken (worker crashed) — resetting executor for next task")
            self._teardown_process_executor_locked()

    def _get_process_executor(self) -> ProcessPoolExecutor:
        """Lazy initialization of the process executor for OCR isolation."""
        with self._state_lock:
            return self._ensure_process_executor_locked()

    def execute_isolated(
        self,
        command: Callable,
        args: tuple = (),
        callback: Callable | None = None,
        errorback: Callable | None = None,
        status_callback: Callable | None = None,
        lane: str = DEFAULT_LANE,
        on_superseded: Callable[[str], None] | None = None,
    ) -> str:
        """Submit process-isolated work and supersede only after acceptance.

        Args:
            command: Callable executed in the isolated worker process.
            args: Positional arguments passed to command.
            callback: Optional callback invoked when the command succeeds.
            errorback: Optional callback invoked when the command fails.
            status_callback: Optional callback for task status updates.
            lane: Execution lane used for latest-wins task ownership.
            on_superseded: Optional callback invoked when this task is superseded.

        Returns:
            The identifier assigned to the submitted task.
        """
        new_task_id = str(uuid.uuid4())
        future = None
        executor = None
        shared_map = None
        old_task_id = None

        # Keep admission, executor selection, submit and lane commit in one
        # critical section. shutdown() therefore cannot detach the executor
        # between admission and submit, and a failed submit cannot cancel the
        # previously committed lane owner.
        with self._state_lock:
            admission_seq = self._next_admission_seq()
            self._latest_admitted_seq[lane] = admission_seq
            if self._manager_state is not ManagerState.RUNNING:
                reservation = SubmissionReservation(
                    task_id=new_task_id,
                    lane=lane,
                    admission_seq=admission_seq,
                    state=SubmissionState.REJECTED,
                    reconciliation=ReconciliationState.RECONCILED,
                    expected_executor="process",
                )
                self._reservations[new_task_id] = reservation
                self._terminal_store.add(new_task_id, lane, "rejected", "admission_closed")
                return new_task_id

            reservation = SubmissionReservation(
                task_id=new_task_id,
                lane=lane,
                admission_seq=admission_seq,
                state=SubmissionState.SUBMITTING,
                reconciliation=ReconciliationState.PENDING,
                expected_executor="process",
            )
            self._reservations[new_task_id] = reservation
            self._in_flight_count += 1

            current_cancellable = Gio.Cancellable.new()
            reservation.cancellable = current_cancellable
            task_record = TaskRecord(
                task_id=new_task_id,
                lane=lane,
                admission_seq=admission_seq,
                admission=AdmissionState.RESERVED,
                submission=SubmissionState.SUBMITTING,
                execution=ExecutionState.SUBMITTING,
                callback=callback,
                errorback=errorback,
                on_superseded=on_superseded,
                cancellable=current_cancellable,
            )
            self._task_records[new_task_id] = task_record

            try:
                executor = self._ensure_process_executor_locked()
                shared_map = self._isolated_cancellation_map
                if shared_map is None:
                    raise RuntimeError("Process cancellation channel is unavailable")
                shared_map[new_task_id] = False
                previous = self._lanes.get(lane)
                old_task_id = previous.task_id if previous is not None else None
                future = executor.submit(_isolated_process_worker, command, args, new_task_id, shared_map)
            except Exception as exc:
                reservation.state = SubmissionState.FAILED_SUBMIT
                reservation.error = exc
                task_record.admission = AdmissionState.REJECTED
                task_record.submission = SubmissionState.FAILED_SUBMIT
                task_record.execution = ExecutionState.EXECUTION_FAILED
                task_record.error = exc
                task_record.completed_at = time.monotonic()
                if shared_map is not None:
                    try:
                        shared_map.pop(new_task_id, None)
                    except (KeyError, BrokenProcessPool, RuntimeError, OSError):
                        pass
                self._transfer_to_reconciler(reservation)
                logger.exception("AtomicTaskManager: isolated task submission failed")
                return new_task_id

            reservation.state = SubmissionState.ACCEPTED
            reservation.executor_ref = executor
            task_record.admission = AdmissionState.ACCEPTED
            task_record.submission = SubmissionState.ACCEPTED
            task_record.execution = ExecutionState.QUEUED
            task_record.submitted_at = time.monotonic()
            self._commit_supersession(lane, new_task_id, admission_seq)
            owns_lane = self._lanes.get(lane) is not None and self._lanes[lane].task_id == new_task_id
            if old_task_id and owns_lane:
                try:
                    shared_map[old_task_id] = True
                except (BrokenProcessPool, RuntimeError, OSError):
                    logger.warning("AtomicTaskManager: unable to propagate supersession to isolated worker")
            if not owns_lane:
                current_cancellable.cancel()
                try:
                    shared_map[new_task_id] = True
                except (BrokenProcessPool, RuntimeError, OSError):
                    logger.warning("AtomicTaskManager: unable to cancel stale isolated submission")
            self._transfer_to_reconciler(reservation)

        def result_wrapper(done_future):
            try:
                if current_cancellable.is_cancelled():
                    GLib.idle_add(self._handle_superseded, new_task_id, on_superseded)
                    return

                result_data = done_future.result()
                if current_cancellable.is_cancelled():
                    GLib.idle_add(self._handle_superseded, new_task_id, on_superseded)
                    return

                with self._state_lock:
                    tr = self._task_records.get(new_task_id)
                    if tr is not None:
                        tr.execution = ExecutionState.EXECUTION_FINISHED
                        tr.result_data = result_data
                        tr.completed_at = time.monotonic()

                result = AtomicTaskResult(task_id=new_task_id, lane=lane, data=result_data)
                GLib.idle_add(self._handle_success, result, callback, on_superseded)
            except BrokenProcessPool as exc:
                self._handle_broken_pool(executor)
                tb_str = traceback.format_exc()
                with self._state_lock:
                    tr = self._task_records.get(new_task_id)
                    if tr is not None:
                        tr.execution = ExecutionState.EXECUTION_FAILED
                        tr.error = exc
                        tr.traceback_str = tb_str
                        tr.completed_at = time.monotonic()
                result = AtomicTaskResult(task_id=new_task_id, lane=lane, error=exc, traceback_str=tb_str)
                GLib.idle_add(self._handle_error, result, errorback, on_superseded)
            except Exception as exc:
                tb_str = traceback.format_exc()
                with self._state_lock:
                    tr = self._task_records.get(new_task_id)
                    if tr is not None:
                        tr.execution = ExecutionState.EXECUTION_FAILED
                        tr.error = exc
                        tr.traceback_str = tb_str
                        tr.completed_at = time.monotonic()
                result = AtomicTaskResult(task_id=new_task_id, lane=lane, error=exc, traceback_str=tb_str)
                GLib.idle_add(self._handle_error, result, errorback, on_superseded)
            finally:
                try:
                    shared_map.pop(new_task_id, None)
                except (BrokenProcessPool, RuntimeError, OSError):
                    pass
                with self._state_lock:
                    self._transfer_to_reconciler(reservation)

        future.add_done_callback(result_wrapper)
        logger.debug(f"AtomicTaskManager: Enqueued isolated task {new_task_id} (lane={lane})")
        return new_task_id

    def execute(
        self,
        command: Callable,
        args: tuple = (),
        callback: Callable | None = None,
        errorback: Callable | None = None,
        pass_task_id: bool = False,
        lane: str = DEFAULT_LANE,
        on_superseded: Callable[[str], None] | None = None,
    ) -> str:
        """Submit thread work atomically with respect to shutdown and lane commit.

        Args:
            command: Callable executed by the thread executor.
            args: Positional arguments passed to command.
            callback: Optional callback invoked when the command succeeds.
            errorback: Optional callback invoked when the command fails.
            pass_task_id: Whether to pass the task identifier to command.
            lane: Execution lane used for latest-wins task ownership.
            on_superseded: Optional callback invoked when this task is superseded.

        Returns:
            The identifier assigned to the submitted task.
        """
        new_task_id = str(uuid.uuid4())

        with self._state_lock:
            admission_seq = self._next_admission_seq()
            self._latest_admitted_seq[lane] = admission_seq
            if self._manager_state is not ManagerState.RUNNING:
                reservation = SubmissionReservation(
                    task_id=new_task_id,
                    lane=lane,
                    admission_seq=admission_seq,
                    state=SubmissionState.REJECTED,
                    reconciliation=ReconciliationState.RECONCILED,
                    expected_executor="thread",
                )
                self._reservations[new_task_id] = reservation
                self._terminal_store.add(new_task_id, lane, "rejected", "admission_closed")
                return new_task_id

            reservation = SubmissionReservation(
                task_id=new_task_id,
                lane=lane,
                admission_seq=admission_seq,
                state=SubmissionState.SUBMITTING,
                reconciliation=ReconciliationState.PENDING,
                expected_executor="thread",
            )
            self._reservations[new_task_id] = reservation
            self._in_flight_count += 1

            current_cancellable = Gio.Cancellable.new()
            reservation.cancellable = current_cancellable
            task_record = TaskRecord(
                task_id=new_task_id,
                lane=lane,
                admission_seq=admission_seq,
                admission=AdmissionState.RESERVED,
                submission=SubmissionState.SUBMITTING,
                execution=ExecutionState.SUBMITTING,
                callback=callback,
                errorback=errorback,
                on_superseded=on_superseded,
                cancellable=current_cancellable,
            )
            self._task_records[new_task_id] = task_record

            executor = self._executor
            if executor is None:
                executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="AnuraAtomicWorker")
                self._executor = executor
            reservation.executor_ref = executor

            try:
                executor.submit(
                    self._run_task,
                    command,
                    args,
                    new_task_id,
                    lane,
                    current_cancellable,
                    callback,
                    errorback,
                    on_superseded,
                    pass_task_id,
                )
            except Exception as exc:
                reservation.state = SubmissionState.FAILED_SUBMIT
                reservation.error = exc
                task_record.admission = AdmissionState.REJECTED
                task_record.submission = SubmissionState.FAILED_SUBMIT
                task_record.execution = ExecutionState.EXECUTION_FAILED
                task_record.error = exc
                task_record.completed_at = time.monotonic()
                self._transfer_to_reconciler(reservation)
                logger.exception("AtomicTaskManager: thread task submission failed")
                return new_task_id

            reservation.state = SubmissionState.ACCEPTED
            task_record.admission = AdmissionState.ACCEPTED
            task_record.submission = SubmissionState.ACCEPTED
            task_record.execution = ExecutionState.QUEUED
            task_record.submitted_at = time.monotonic()
            self._commit_supersession(lane, new_task_id, admission_seq)
            self._transfer_to_reconciler(reservation)

        logger.debug(f"AtomicTaskManager: Enqueued task {new_task_id} (lane={lane})")
        return new_task_id

    def execute_daemon(
        self,
        command: Callable,
        args: tuple = (),
        callback: Callable | None = None,
        errorback: Callable | None = None,
        lane: str = DEFAULT_LANE,
        on_superseded: Callable[[str], None] | None = None,
    ) -> str:
        """Run a command on a dedicated daemon thread instead of the pool.

        This method follows the lane and versioning semantics of execute(),
        but uses a daemon thread. CPython joins ThreadPoolExecutor workers at
        interpreter exit, so a blocking request that cannot be cancelled
        (such as gTTS save()) could otherwise keep the process alive after the
        window closes (#506).

        Args:
            command: Callable executed by the daemon thread.
            args: Positional arguments passed to command.
            callback: Optional callback invoked when the command succeeds.
            errorback: Optional callback invoked when the command fails.
            lane: Execution lane used for latest-wins task ownership.
            on_superseded: Optional callback invoked when this task is superseded.

        Returns:
            The identifier assigned to the submitted task.
        """
        new_task_id = str(uuid.uuid4())

        with self._state_lock:
            admission_seq = self._next_admission_seq()
            self._latest_admitted_seq[lane] = admission_seq
            # Check whether shutdown has closed admission.
            if self._manager_state in (ManagerState.SHUTTING_DOWN, ManagerState.SHUTDOWN):
                reservation = SubmissionReservation(
                    task_id=new_task_id,
                    lane=lane,
                    admission_seq=admission_seq,
                    state=SubmissionState.REJECTED,
                    reconciliation=ReconciliationState.RECONCILED,
                    expected_executor="daemon",
                )
                self._reservations[new_task_id] = reservation
                self._terminal_store.add(new_task_id, lane, "rejected", "admission_closed")
                return new_task_id

            # Reserve the task while admission remains open.
            reservation = SubmissionReservation(
                task_id=new_task_id,
                lane=lane,
                admission_seq=admission_seq,
                state=SubmissionState.RESERVED,
                reconciliation=ReconciliationState.PENDING,
                expected_executor="daemon",
            )
            self._reservations[new_task_id] = reservation
            self._in_flight_count += 1

            # Begin the lane and preserve immediate daemon-task supersession for compatibility.
            current_cancellable, old_task_id = self._begin_lane_locked(lane, new_task_id)

        if old_task_id:
            logger.debug(f"AtomicTaskManager: lane '{lane}' supersedes {old_task_id}")
        logger.debug(f"AtomicTaskManager: Starting daemon task {new_task_id} (lane={lane})")

        with self._state_lock:
            reservation.state = SubmissionState.SUBMITTING
            reservation.executor_ref = None

        try:
            thread = threading.Thread(
                target=self._run_task,
                args=(
                    command,
                    args,
                    new_task_id,
                    lane,
                    current_cancellable,
                    callback,
                    errorback,
                    on_superseded,
                    False,
                ),
                name=f"AnuraDaemonTask-{lane}",
                daemon=True,
            )
            with self._state_lock:
                if self._manager_state is not ManagerState.RUNNING:
                    raise RuntimeError("Task admission closed during daemon submission")
                thread.start()
        except Exception as e:
            with self._state_lock:
                reservation.state = SubmissionState.FAILED_SUBMIT
                reservation.error = e
                self._transfer_to_reconciler(reservation)
            return new_task_id

        with self._state_lock:
            reservation.state = SubmissionState.ACCEPTED
            task_record = TaskRecord(
                task_id=new_task_id,
                lane=lane,
                admission_seq=admission_seq,
                committed_version=self._committed_versions.get(lane, 0),
                admission=AdmissionState.ACCEPTED,
                submission=SubmissionState.ACCEPTED,
                execution=ExecutionState.QUEUED,
                callback=callback,
                errorback=errorback,
                on_superseded=on_superseded,
                cancellable=current_cancellable,
            )
            self._task_records[new_task_id] = task_record
            self._transfer_to_reconciler(reservation)

        return new_task_id

    def _run_task(
        self,
        command: Callable,
        args: tuple,
        task_id: str,
        lane: str,
        cancellable: Gio.Cancellable,
        callback: Callable | None,
        errorback: Callable | None,
        on_superseded: Callable[[str], None] | None,
        pass_task_id: bool = False,
    ) -> None:
        """Execute a task and marshal its outcome to the main thread."""
        try:
            # Check for cancellation before executing the command.
            if cancellable.is_cancelled():
                GLib.idle_add(self._handle_superseded, task_id, on_superseded)
                return

            # Execute the command.
            result_data = command(*args, task_id=task_id) if pass_task_id else command(*args)

            # Check for cancellation again after command execution.
            if cancellable.is_cancelled():
                with self._state_lock:
                    tr = self._task_records.get(task_id)
                    if tr is not None:
                        tr.execution = ExecutionState.EXECUTION_CANCELLED
                        tr.completed_at = time.monotonic()
                GLib.idle_add(self._handle_superseded, task_id, on_superseded)
                return

            # Update the task record's execution state.
            with self._state_lock:
                task_record = self._task_records.get(task_id)
                if task_record is not None:
                    task_record.execution = ExecutionState.EXECUTION_FINISHED
                    task_record.result_data = result_data
                    task_record.completed_at = time.monotonic()

            result = AtomicTaskResult(task_id=task_id, lane=lane, data=result_data)
            # Use GLib.Source-based dispatch instead of GLib.idle_add.
            tr = self._task_records.get(task_id)
            if tr is not None:
                self._schedule_dispatch(tr, callback, errorback)
            else:
                GLib.idle_add(self._handle_success, result, callback, on_superseded)

        except Exception as e:
            tb_str = traceback.format_exc()
            # Update the task record's execution state.
            with self._state_lock:
                task_record = self._task_records.get(task_id)
                if task_record is not None:
                    task_record.execution = ExecutionState.EXECUTION_FAILED
                    task_record.error = e
                    task_record.traceback_str = tb_str
                    task_record.completed_at = time.monotonic()

            result = AtomicTaskResult(task_id=task_id, lane=lane, error=e, traceback_str=tb_str)
            tr = self._task_records.get(task_id)
            if tr is not None:
                self._schedule_dispatch(tr, None, errorback)
            else:
                GLib.idle_add(self._handle_error, result, errorback, on_superseded)

    def set_isolated_cancellation_map(self, cancellation_map) -> None:
        """Set the shared cancellation map (used by isolated processes)."""
        self._isolated_cancellation_map = cancellation_map

    def _determine_execution(self, future) -> ExecutionState:
        """Determine ExecutionState from a completed Future."""
        try:
            if future.cancelled():
                return ExecutionState.EXECUTION_CANCELLED
            future.result()  # Raise if the future completed with an exception.
            return ExecutionState.EXECUTION_FINISHED
        except Exception:
            return ExecutionState.EXECUTION_FAILED

    def _is_callback_valid(self, task_record: TaskRecord) -> bool:
        """Check if a callback is still valid for delivery.

        Considers task identity, lane version, delivery state, and lifecycle.
        """
        with self._state_lock:
            # Confirm that the task record exists.
            if task_record.task_id not in self._task_records:
                return False
            # Confirm that callback delivery has not been suppressed.
            if task_record.delivery in (DeliveryState.SUPERSEDED, DeliveryState.DELIVERY_SUPPRESSED):
                return False
            # Confirm that the manager is not shutting down.
            if self._manager_state in (ManagerState.SHUTTING_DOWN, ManagerState.SHUTDOWN):
                return False
            # Confirm that the callback reservation is not already terminal.
            if task_record.callback_reservation.state in (
                CallbackState.COMPLETED,
                CallbackState.FAILED,
                CallbackState.SUPPRESSED,
            ):
                return False
            # Confirm that the task still owns its lane.
            lane_state = self._lanes.get(task_record.lane)
            if lane_state is None or lane_state.task_id != task_record.task_id:
                return False
            return not lane_state.cancellable.is_cancelled()

    def _schedule_dispatch(
        self, task_record: TaskRecord, callback: Callable | None, errorback: Callable | None
    ) -> None:
        """Schedule callback dispatch via GLib.Source (NOT under lock).

        Creates a GLib.idle_source_new, sets the callback, attaches to
        MainContext, and publishes the source ID under lock.
        """
        # Create the GLib source outside the lock.
        source = GLib.idle_source_new()
        # Set the source callback outside the lock.
        source.set_callback(self._dispatch_callback, (task_record, callback, errorback))
        # Attach the source to the main context outside the lock; attachment returns zero on failure.
        source_id = source.attach(GLib.MainContext.default())
        # Publish the source ID under the lock.
        with self._state_lock:
            task_record.dispatch_source_id = source_id
            task_record.callback_reservation.state = CallbackState.QUEUED
            if source_id == 0:
                # Handle attachment failure when the main context has been destroyed.
                task_record.callback_reservation.state = CallbackState.FAILED
                task_record.delivery = DeliveryState.DELIVERY_FAILED

    def _dispatch_callback(self, data) -> bool:
        """GLib.Source callback executed on MainContext thread.

        Validates callback, executes application callback/errorback,
        and cleans up. Returns GLib.SOURCE_REMOVE (single-shot).
        """
        task_record, callback, errorback = data

        # Validate whether the callback can still be delivered.
        if not self._is_callback_valid(task_record):
            with self._state_lock:
                task_record.callback_reservation.state = CallbackState.SUPPRESSED
                task_record.delivery = DeliveryState.DELIVERY_SUPPRESSED
                task_record.suppressed_callbacks = 1
            return GLib.SOURCE_REMOVE

        # Mark the callback as started while holding the lock.
        with self._state_lock:
            task_record.callback_reservation.state = CallbackState.STARTED
            self._started_callbacks_count = getattr(self, "_started_callbacks_count", 0) + 1

        # Execute the callback outside the lock.
        try:
            if task_record.execution == ExecutionState.EXECUTION_FINISHED and callback is not None:
                callback(task_record.result_data)
            elif task_record.execution == ExecutionState.EXECUTION_FAILED:
                (errorback or self._default_errorback)(task_record.error, task_record.traceback_str)
            elif task_record.execution == ExecutionState.EXECUTION_CANCELLED:
                # The task was cancelled, so do not deliver its callback.
                pass

            with self._state_lock:
                task_record.callback_reservation.state = CallbackState.COMPLETED
                task_record.delivery = DeliveryState.DELIVERED
        except Exception as exc:
            logger.error(f"AtomicTaskManager: Callback failed: {exc}")
            with self._state_lock:
                task_record.callback_reservation.state = CallbackState.FAILED
                task_record.delivery = DeliveryState.DELIVERY_FAILED
                self._failed_callbacks_count = getattr(self, "_failed_callbacks_count", 0) + 1

        # The single-shot source returns SOURCE_REMOVE and is destroyed automatically.
        with self._state_lock:
            task_record.dispatch_source_id = None
            task_record.callback_reservation.state = CallbackState.COMPLETED

        return GLib.SOURCE_REMOVE

    def _on_future_done(self, task_id: str, future) -> None:
        """Idempotent done callback for Future completion.

        Called by ThreadPoolExecutor when Future completes. Registers
        callback dispatch via GLib.Source (outside lock).
        """
        with self._state_lock:
            task_record = self._task_records.get(task_id)
            if task_record is None:
                return
            # Determine the task execution state.
            task_record.execution = self._determine_execution(future)
            task_record.completed_at = time.monotonic()
            # Reserve callback delivery with a compare-and-swap transition.
            if task_record.callback_reservation.state != CallbackState.NOT_RESERVED:
                # The callback is already reserved or has reached a terminal state.
                return
            task_record.callback_reservation.state = CallbackState.RESERVED
            task_record.callback_reservation.reserved_by = threading.get_ident()

        # Schedule callback dispatch outside the lock.
        self._schedule_dispatch(task_record, task_record.callback, task_record.errorback)

    def is_cancelled(self, task_id: str) -> bool:
        """Check if a specific task ID has been cancelled or invalidated."""
        # Check the shared cancellation map for isolated processes.
        # This map is shared between the main process and the worker process via a Manager.
        if (
            hasattr(self, "_isolated_cancellation_map")
            and self._isolated_cancellation_map is not None
            and task_id in self._isolated_cancellation_map
        ):
            # The map value determines whether the task has been cancelled.
            # This check is required because worker processes always see _current_task_id as None.
            return self._isolated_cancellation_map.get(task_id, False)

        # Check every lane for the task identifier.
        with self._state_lock:
            for state in self._lanes.values():
                if state.task_id == task_id:
                    return state.cancellable.is_cancelled()
            # The task is not current in any lane, so it was superseded or never existed.
            return True

    def _current_lane_task_id(self, lane: str) -> str | None:
        """Return the task id currently owning *lane* (thread-safe)."""
        with self._state_lock:
            state = self._lanes.get(lane)
            return state.task_id if state is not None else None

    def _lane_owns(self, lane: str, task_id: str) -> bool:
        """True when *task_id* is still the live, non-cancelled task of *lane*."""
        with self._state_lock:
            state = self._lanes.get(lane)
            if state is None or state.task_id != task_id:
                return False
            return not state.cancellable.is_cancelled()

    def cancel_lane(self, lane: str) -> None:
        """Cancel the current task of *lane* without starting a replacement.

        Used by watchdogs (TTS generation timeout) and shutdown: the worker may
        not observe the cancellation while blocked in I/O, but its result is
        then discarded as superseded instead of being delivered to a caller that
        already gave up (#508).
        """
        with self._state_lock:
            state = self._lanes.get(lane)
            cancellable = state.cancellable if state is not None else None

        if cancellable is not None and not cancellable.is_cancelled():
            logger.debug(f"AtomicTaskManager: cancelling lane '{lane}'")
            cancellable.cancel()

    def cancel_all_lanes(self) -> None:
        """Cancel the current task of every lane (used at shutdown, #506)."""
        with self._state_lock:
            lanes = list(self._lanes)

        for lane in lanes:
            self.cancel_lane(lane)

    def _handle_superseded(self, task_id: str, on_superseded: Callable[[str], None] | None) -> bool:
        """Main thread: report that a task no longer owns its lane (#507)."""
        if on_superseded is None:
            logger.debug(f"AtomicTaskManager: Task {task_id} was superseded; result dropped")
            return GLib.SOURCE_REMOVE

        try:
            on_superseded(task_id)
        except (AttributeError, TypeError, RuntimeError) as e:
            logger.error(f"AtomicTaskManager: Unhandled error in on_superseded callback: {e}")

        return GLib.SOURCE_REMOVE

    def _handle_success(
        self,
        result: AtomicTaskResult,
        callback: Callable | None,
        on_superseded: Callable[[str], None] | None = None,
    ) -> bool:
        """Main thread success handler with lane validation."""
        if not self._lane_owns(result.lane, result.task_id):
            return self._handle_superseded(result.task_id, on_superseded)

        if not callback:
            return GLib.SOURCE_REMOVE

        try:
            callback(result.data)
        except (AttributeError, TypeError, RuntimeError) as e:
            logger.error(f"AtomicTaskManager: Unhandled error in success callback: {e}")

        return GLib.SOURCE_REMOVE

    def _handle_error(
        self,
        result: AtomicTaskResult,
        errorback: Callable | None,
        on_superseded: Callable[[str], None] | None = None,
    ) -> bool:
        """Main thread error handler with lane validation."""
        if not self._lane_owns(result.lane, result.task_id):
            return self._handle_superseded(result.task_id, on_superseded)

        # Use the default error callback when the caller provides none.
        eb = errorback or self._default_errorback
        if result.error is None:
            return GLib.SOURCE_REMOVE
        try:
            eb(result.error, result.traceback_str)
        except (AttributeError, TypeError, RuntimeError) as e:
            logger.error(f"AtomicTaskManager: Unhandled error in error callback: {e}")

        return GLib.SOURCE_REMOVE

    def _default_errorback(self, error: Exception, traceback_str: str | None = None) -> None:
        """Standardized error logging."""
        tb = traceback_str or getattr(error, "__traceback__", None)
        if tb:
            logger.error(f"AtomicTaskManager Error: {tb}")
        else:
            logger.error(f"AtomicTaskManager Error: {error}")

    def shutdown(self) -> ShutdownReport:
        """Shut down the executors cleanly without deadlocking.

        Returns:
            A report describing the shutdown outcome and any resources that
            remain unresolved.

        The method must avoid the following deadlock scenario:
            1. shutdown() acquires _state_lock.
            2. ProcessPoolExecutor.shutdown(wait=True) waits for
               _executor_manager_thread to join.
            3. _executor_manager_thread tries to deliver a future result
               through result_wrapper, which acquires _state_lock.
            4. The lock is still held by step 1, so both threads wait forever.

        Fix: capture the executor references under the lock, clear them so
        no new work can be submitted, then release the lock *before* calling
        .shutdown(). The actual wait happens outside the lock so
        future callbacks can acquire it freely.

        Shutdown does NOT unilaterally transform RESERVED or SUBMITTING
        states into REJECTED. Those states are either ACCEPTED (if submit
        completed) or UNRESOLVED (if budget exhausted during submission).
        """
        # Capture and clear executor references under the lock to prevent new submissions.
        with self._state_lock:
            thread_executor = self._executor
            process_executor = self._process_executor
            process_manager = self._process_manager

            self._executor = None
            self._process_executor = None
            self._process_manager = None
            self._isolated_cancellation_map = None

            self._manager_state = ManagerState.SHUTTING_DOWN

        report = ShutdownReport(
            manager_state=self._manager_state.value,
            started_callbacks=0,
            suppressed_callbacks=0,
            failed_callbacks=0,
            rejected_submissions=0,
            unresolved_submissions=0,
            daemon_pending=0,
            timeout_used=0.0,
        )

        # Shut down executors outside the lock to prevent the deadlock described above.

        # 0. Cancel every lane so cooperative tasks stop at their next check
        #    (#506); a task blocked in I/O still finishes, but its result is
        #    discarded as superseded.
        self.cancel_all_lanes()

        # Reconcile all pending reservations.
        with self._state_lock:
            pending = [r for r in self._reservations.values() if r.reconciliation != ReconciliationState.RECONCILED]
            report.rejected_submissions = sum(1 for r in pending if r.state == SubmissionState.REJECTED)
            report.unresolved_submissions = sum(
                1 for r in pending if r.state in (SubmissionState.RESERVED, SubmissionState.SUBMITTING)
            )
            report.active_futures = sum(
                1 for r in self._reservations.values() if r.future is not None and not r.future.done()
            )
            report.pending_tasks = len(pending)
            # Count pending tasks submitted through execute_daemon().
            report.daemon_pending = sum(
                1
                for r in self._reservations.values()
                if r.expected_executor == "daemon"
                and r.reconciliation == ReconciliationState.RECONCILED
                and r.state == SubmissionState.ACCEPTED
            )
            # Record generations whose resources remain retained.
            if self._pool_generation is not None:
                report.retained_generations.append(self._pool_generation.generation_id)

        for reservation in pending:
            self._transfer_to_reconciler(reservation)

        # Shut down the thread executor for tasks running in the main process.
        if thread_executor is not None:
            try:
                thread_executor.shutdown(wait=False, cancel_futures=True)
            except Exception as e:
                logger.debug(f"AtomicTaskManager: Thread executor shutdown warning: {e}")

        # Shut down the process executor.
        if process_executor is not None:
            try:
                logger.debug("AtomicTaskManager: Shutting down process executor...")
                process_executor.shutdown(wait=False, cancel_futures=True)
                logger.debug("AtomicTaskManager: Process executor shutdown initiated.")
            except (RuntimeError, OSError) as e:
                logger.debug(f"AtomicTaskManager: process executor shutdown failed: {e}")

        # Shut down the process manager.
        if process_manager is not None:
            try:
                logger.debug("AtomicTaskManager: Shutting down process manager...")
                process_manager.shutdown()
                logger.debug("AtomicTaskManager: Process manager shut down.")
            except (RuntimeError, OSError) as e:
                logger.debug(f"AtomicTaskManager: process manager shutdown failed: {e}")

        # Determine the final shutdown outcome.
        if report.unresolved_submissions > 0 or report.rejected_submissions > 0:
            report.outcome = ShutdownOutcome.DEGRADED.value
        else:
            report.outcome = ShutdownOutcome.CLEAN.value

        with self._state_lock:
            self._manager_state = ManagerState.SHUTDOWN

        self._last_shutdown_report = report
        return report

    def last_shutdown_report(self) -> ShutdownReport | None:
        """Return the most recent ShutdownReport, or None if not called."""
        return self._last_shutdown_report


def get_atomic_manager() -> AtomicTaskManager:
    """Get the thread-safe AtomicTaskManager singleton.

    Returns:
        The singleton AtomicTaskManager instance.
    """
    return get_instance(AtomicTaskManager)
