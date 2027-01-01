# This file is part of Anura.
# Copyright (C) 2026 D3M-Sudo (Anura)
#
# SPDX-License-Identifier: MIT

from collections.abc import Callable
from concurrent.futures import CancelledError, ProcessPoolExecutor, ThreadPoolExecutor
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
    CancellationReceipt,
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
_LocalCancellation = tuple[Gio.Cancellable, TaskRecord | None]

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

    __slots__ = ("cancel_requested", "cancellable", "task_id")

    def __init__(self, task_id: str, cancellable: Gio.Cancellable) -> None:
        self.task_id = task_id
        self.cancellable = cancellable
        self.cancel_requested = False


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
    # submit() can enqueue work before raising. Only the submitting process
    # can publish acceptance, and it does so only after submit() returns.
    deadline = time.monotonic() + 30.0
    tick = threading.Event()
    while True:
        admitted = shared_map.get(f"admission:{task_id}")
        if admitted is True:
            break
        if admitted is None or time.monotonic() >= deadline:
            raise CancelledError("Isolated submission was not accepted")
        tick.wait(min(0.01, max(0.0, deadline - time.monotonic())))

    if shared_map.get(task_id, True):
        raise CancelledError("Isolated task was cancelled before execution")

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
        self._isolated_worker = False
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
        self._rejected_submissions_count = 0
        self._last_shutdown_report: ShutdownReport | None = None
        self._reaper_start_error: str | None = None
        self._retained_thread_executors: list[ThreadPoolExecutor] = []
        self._thread_shutdown_pending: set[ThreadPoolExecutor] = set()
        self._thread_shutdown_claimed: set[ThreadPoolExecutor] = set()
        self._thread_shutdown_errors: dict[ThreadPoolExecutor, str] = {}
        self._daemon_threads: dict[str, threading.Thread] = {}
        self._init_lock = threading.Lock()
        # Initialize the reaper that manages retained resources.
        self._reaper = Reaper(owner=self, timeout=5.0)

    def _next_admission_seq(self) -> int:
        self._admission_seq_counter += 1
        return self._admission_seq_counter

    def _transfer_to_reconciler(self, reservation: SubmissionReservation) -> None:
        """Reconcile a reservation once, including from Future completion threads."""
        with self._state_lock:
            self._transfer_to_reconciler_locked(reservation)

    def _transfer_to_reconciler_locked(self, reservation: SubmissionReservation) -> None:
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

    def _prune_record_locked(self, record: TaskRecord) -> None:
        """Release manager ownership only after execution, delivery and reconciliation end."""
        reservation = self._reservations.get(record.task_id)
        if (
            self._task_records.get(record.task_id) is not record
            or reservation is None
            or reservation.reconciliation is not ReconciliationState.RECONCILED
        ):
            return
        failed_submit = reservation.state is SubmissionState.FAILED_SUBMIT
        if not failed_submit:
            if record.callback_reservation.state not in (
                CallbackState.COMPLETED,
                CallbackState.FAILED,
                CallbackState.SUPPRESSED,
            ):
                return
            if record.future is not None and not record.future.done():
                return
            if reservation.expected_executor == "daemon" and not record.worker_finished:
                return
        final_state = reservation.state.value if failed_submit else record.execution.value
        reason = "reconciled" if failed_submit else record.delivery.value
        self._terminal_store.add(record.task_id, record.lane, final_state, reason)
        record.finalized = True
        self._task_records.pop(record.task_id)
        self._reservations.pop(record.task_id)

    def _reject_locked(self, reservation: SubmissionReservation) -> None:
        # Rejections have no worker or callback and need only a bounded tombstone.
        self._rejected_submissions_count += 1
        self._terminal_store.add(reservation.task_id, reservation.lane, "rejected", "admission_closed")

    def _fail_submission_locked(self, reservation: SubmissionReservation, record: TaskRecord, error: Exception) -> None:
        """Record a pre-acceptance failure without masking the original exception.

        The caller holds _state_lock. Reconciliation bookkeeping is completed
        even if recording a terminal-store entry fails.
        """
        reservation.state = SubmissionState.FAILED_SUBMIT
        reservation.error = error
        record.admission = AdmissionState.REJECTED
        record.submission = SubmissionState.FAILED_SUBMIT
        if record.execution not in (
            ExecutionState.EXECUTION_FINISHED,
            ExecutionState.EXECUTION_FAILED,
            ExecutionState.EXECUTION_CANCELLED,
        ):
            record.execution = ExecutionState.EXECUTION_FAILED
            record.error = error
            record.completed_at = time.monotonic()
        try:
            self._transfer_to_reconciler_locked(reservation)
        except Exception:
            logger.exception("AtomicTaskManager: secondary submission reconciliation failure")
            reservation.reconciliation = ReconciliationState.RECONCILED
            if not reservation.counter_decremented:
                reservation.counter_decremented = True
                self._in_flight_count -= 1
        try:
            self._prune_record_locked(record)
        except Exception:
            logger.exception("AtomicTaskManager: secondary failed-submission cleanup failure")

    def _cancel_record_locked(self, record: TaskRecord, signals: list[_LocalCancellation]) -> None:
        """Record cancellation and publish IPC; defer synchronous Gio signals."""
        receipt = record.cancellation_receipt or CancellationReceipt(
            task_id=record.task_id, generation_id=record.generation_id, lane=record.lane
        )
        record.cancellation_receipt = receipt
        receipt.local_requested = True
        if record.cancellable is not None and not record.cancellable.is_cancelled():
            signals.append((record.cancellable, record))
        else:
            receipt.local_signal_sent = record.cancellable is not None
        record.cancellation = CancellationState.CANCEL_REQUESTED
        lane = self._lanes.get(record.lane)
        if lane is not None and lane.task_id == record.task_id:
            lane.cancel_requested = True
        if record.cancellation_map is None or record.execution in (
            ExecutionState.EXECUTION_FINISHED,
            ExecutionState.EXECUTION_FAILED,
            ExecutionState.EXECUTION_CANCELLED,
        ):
            return
        if receipt.ipc_delivery is True:
            return
        try:
            record.cancellation_map[record.task_id] = True
        except Exception as exc:
            receipt.ipc_delivery = False
            receipt.ipc_error = str(exc)
            logger.warning(f"AtomicTaskManager: cancellation IPC failed for {record.task_id}: {exc}")
        else:
            receipt.ipc_delivery = True
            receipt.ipc_error = None

    def _send_local_cancellations(self, signals: list[_LocalCancellation]) -> None:
        """Emit Gio signals without holding the manager lock."""
        for cancellable, record in signals:
            cancellable.cancel()
            if record is not None:
                with self._state_lock:
                    if record.cancellation_receipt is not None:
                        record.cancellation_receipt.local_signal_sent = cancellable.is_cancelled()

    def _commit_supersession(self, lane: str, task_id: str, admission_seq: int) -> list[_LocalCancellation]:
        """Commit supersession only after ACCEPTED. Uses monotonic admission_seq.

        MUST be called with _state_lock already held. Does NOT acquire _state_lock.
        """
        committed_version = self._committed_versions.get(lane, 0) + 1
        signals: list[_LocalCancellation] = []

        # Admission order, not submit completion order, determines lane ownership.
        # An older accepted submission must never replace a newer admission.
        if admission_seq < self._latest_admitted_seq.get(lane, 0):
            task_record = self._task_records.get(task_id)
            if task_record is not None:
                self._cancel_record_locked(task_record, signals)
                task_record.delivery = DeliveryState.SUPERSEDED
            return signals

        self._committed_versions[lane] = committed_version

        # Supersede the previous task in this lane.
        previous = self._lanes.get(lane)
        if (
            previous is not None
            and previous.task_id != task_id
            and hasattr(previous, "cancellable")
            and previous.cancellable is not None
        ):
            # Mark the previous task as superseded in its task record.
            old_record = self._task_records.get(previous.task_id)
            if old_record is not None:
                self._cancel_record_locked(old_record, signals)
                old_record.delivery = DeliveryState.SUPERSEDED
            elif not previous.cancellable.is_cancelled():
                previous.cancel_requested = True
                signals.append((previous.cancellable, None))

        # Commit the new task as the lane owner.
        reservation = self._reservations.get(task_id)
        cancellable = getattr(reservation, "cancellable", None) if reservation else None
        if cancellable is None:
            cancellable = Gio.Cancellable.new()
        self._lanes[lane] = _Lane(task_id, cancellable)
        return signals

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

    def _begin_lane_locked(
        self, lane: str, task_id: str, signals: list[_LocalCancellation]
    ) -> tuple[Gio.Cancellable, str | None]:
        """Start *task_id* in *lane*, cancelling the previous task of that lane.

        MUST be called with ``_state_lock`` held. Returns the new cancellable and
        the superseded task id (if any).
        """
        previous = self._lanes.get(lane)
        superseded: str | None = None
        if previous is not None:
            if not previous.cancellable.is_cancelled():
                previous.cancel_requested = True
                signals.append((previous.cancellable, None))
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
            try:
                self._process_executor = ProcessPoolExecutor(max_workers=1, mp_context=ctx)
                self._process_manager = ctx.Manager()
                self._isolated_cancellation_map = self._process_manager.dict()
            except Exception:
                # The executor or manager may already exist. Transfer any
                # partial resources to the reaper before preserving the error.
                try:
                    self._teardown_process_executor_locked()
                except Exception:
                    logger.exception("AtomicTaskManager: secondary process setup cleanup failure")
                raise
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

    def _teardown_process_executor_locked(self, *, submission_uncertain: bool = False) -> None:
        """Detach the current generation. The reaper performs teardown outside the lock."""
        gen = self._pool_generation
        if gen is None:
            if self._process_executor is None and self._process_manager is None:
                # A previous start attempt may have failed after ownership
                # transferred. Revisit the registry on subsequent shutdowns.
                if self._reaper_start_error is not None and self._reaper.generations():
                    self._start_reaper_locked()
                return
            gen = PoolGeneration(
                executor=self._process_executor,
                process_manager=self._process_manager,
                cancellation_map=self._isolated_cancellation_map,
            )
        gen.state = GenerationState.DRAINING
        gen.owner = self._reaper
        gen.submission_uncertain = gen.submission_uncertain or submission_uncertain
        self._process_executor = None
        self._process_manager = None
        self._isolated_cancellation_map = None
        self._pool_generation = None
        self._reaper.register(gen)
        self._start_reaper_locked()

    def _start_reaper_locked(self) -> None:
        """Keep registered resources owned if the background thread cannot start."""
        try:
            self._reaper.start()
        except (RuntimeError, OSError) as exc:
            self._reaper_start_error = f"Reaper start failed: {exc}"
            logger.exception("AtomicTaskManager: Reaper start failed; resources remain registered")
            for generation in self._reaper.generations():
                if generation.state == GenerationState.DRAINING:
                    generation.state = GenerationState.RETAINED
                    generation.retained_reason = self._reaper_start_error
        else:
            self._reaper_start_error = None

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
            logger.error("AtomicTaskManager: Process pool broken, resetting executor for next task")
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
                self._reject_locked(reservation)
                raise RuntimeError("Task admission is closed")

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
            )
            self._task_records[new_task_id] = task_record

            submitting = False
            try:
                current_cancellable = Gio.Cancellable.new()
                reservation.cancellable = current_cancellable
                task_record.cancellable = current_cancellable
                executor = self._ensure_process_executor_locked()
                shared_map = self._isolated_cancellation_map
                if shared_map is None:
                    raise RuntimeError("Process cancellation channel is unavailable")
                task_record.cancellation_map = shared_map
                if self._pool_generation is not None:
                    task_record.generation_id = self._pool_generation.generation_id
                shared_map[new_task_id] = False
                shared_map[f"admission:{new_task_id}"] = False
                submitting = True
                future = executor.submit(_isolated_process_worker, command, args, new_task_id, shared_map)
            except Exception as exc:
                if shared_map is not None:
                    for key in (f"admission:{new_task_id}", new_task_id):
                        try:
                            shared_map.pop(key, None)
                        except Exception:
                            logger.exception("AtomicTaskManager: secondary cancellation-map cleanup failure")
                if executor is not None and executor is self._process_executor:
                    try:
                        self._teardown_process_executor_locked(submission_uncertain=submitting)
                    except Exception:
                        logger.exception("AtomicTaskManager: secondary process pool cleanup failure")
                self._fail_submission_locked(reservation, task_record, exc)
                logger.exception("AtomicTaskManager: isolated task submission failed")
                raise

            reservation.state = SubmissionState.ACCEPTED
            reservation.executor_ref = executor
            reservation.future = future
            task_record.future = future
            task_record.admission = AdmissionState.ACCEPTED
            task_record.submission = SubmissionState.ACCEPTED
            task_record.execution = ExecutionState.QUEUED
            task_record.submitted_at = time.monotonic()
            try:
                shared_map[f"admission:{new_task_id}"] = True
            except Exception:
                # The backend accepted the Future. If publication failed,
                # the worker's bounded wait will report an execution error.
                logger.exception("AtomicTaskManager: unable to publish isolated admission")
            signals = self._commit_supersession(lane, new_task_id, admission_seq)
            owns_lane = self._lanes.get(lane) is not None and self._lanes[lane].task_id == new_task_id
            if not owns_lane:
                self._cancel_record_locked(task_record, signals)
            # Admission is reconciled here. Future completion repeats this
            # idempotently so every completion path also establishes the invariant.
            self._transfer_to_reconciler_locked(reservation)

        self._send_local_cancellations(signals)
        future.add_done_callback(lambda done: self._on_isolated_done(new_task_id, done))
        logger.debug(f"AtomicTaskManager: Enqueued isolated task {new_task_id} (lane={lane})")
        return new_task_id

    def _on_isolated_done(self, task_id: str, future) -> None:
        """Publish the outcome before releasing this task's IPC entries."""
        broken = False
        try:
            result = future.result()
            error = None
            tb_str = None
        except Exception as exc:
            result = None
            error = exc
            tb_str = traceback.format_exc()
            broken = isinstance(exc, BrokenProcessPool)
        with self._state_lock:
            record = self._task_records.get(task_id)
            reservation = self._reservations.get(task_id)
            if record is None or reservation is None:
                return
            record.execution = (
                ExecutionState.EXECUTION_CANCELLED
                if future.cancelled()
                or (isinstance(error, CancelledError) and record.cancellation is CancellationState.CANCEL_REQUESTED)
                else ExecutionState.EXECUTION_FAILED
                if error is not None
                else ExecutionState.EXECUTION_FINISHED
            )
            record.result_data = result
            record.error = error
            record.traceback_str = tb_str
            record.completed_at = time.monotonic()
            if record.cancellation_map is not None:
                for key in (f"admission:{task_id}", task_id):
                    try:
                        record.cancellation_map.pop(key, None)
                    except Exception:
                        logger.exception("AtomicTaskManager: unable to remove isolated cancellation entry")
                record.cancellation_map = None
            self._transfer_to_reconciler_locked(reservation)
            executor = reservation.executor_ref
        if broken and executor is not None:
            self._handle_broken_pool(executor)
        self._schedule_dispatch(record, record.callback, record.errorback)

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
                self._reject_locked(reservation)
                raise RuntimeError("Task admission is closed")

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
            )
            self._task_records[new_task_id] = task_record

            try:
                current_cancellable = Gio.Cancellable.new()
                reservation.cancellable = current_cancellable
                task_record.cancellable = current_cancellable
                executor = self._executor
                if executor is None:
                    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="AnuraAtomicWorker")
                    self._executor = executor
                reservation.executor_ref = executor
                future = executor.submit(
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
                self._fail_submission_locked(reservation, task_record, exc)
                logger.exception("AtomicTaskManager: thread task submission failed")
                raise

            reservation.state = SubmissionState.ACCEPTED
            reservation.future = future
            task_record.future = future
            task_record.admission = AdmissionState.ACCEPTED
            task_record.submission = SubmissionState.ACCEPTED
            task_record.execution = ExecutionState.QUEUED
            task_record.submitted_at = time.monotonic()
            signals = self._commit_supersession(lane, new_task_id, admission_seq)
            self._transfer_to_reconciler_locked(reservation)

        self._send_local_cancellations(signals)
        future.add_done_callback(lambda done: self._on_thread_done(new_task_id, done))
        logger.debug(f"AtomicTaskManager: Enqueued task {new_task_id} (lane={lane})")
        return new_task_id

    def _on_thread_done(self, task_id: str, future) -> None:
        with self._state_lock:
            record = self._task_records.get(task_id)
            if record is None:
                return
            if future.cancelled():
                record.execution = ExecutionState.EXECUTION_CANCELLED
                record.completed_at = time.monotonic()
            else:
                self._prune_record_locked(record)
                return
        self._schedule_dispatch(record, record.callback, record.errorback)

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
                self._reject_locked(reservation)
                raise RuntimeError("Task admission is closed")

            self._daemon_threads = {key: thread for key, thread in self._daemon_threads.items() if thread.is_alive()}
            reservation = SubmissionReservation(
                task_id=new_task_id,
                lane=lane,
                admission_seq=admission_seq,
                expected_executor="daemon",
            )
            self._reservations[new_task_id] = reservation
            self._in_flight_count += 1
            record = TaskRecord(
                task_id=new_task_id,
                lane=lane,
                admission_seq=admission_seq,
                submission=SubmissionState.SUBMITTING,
                execution=ExecutionState.SUBMITTING,
                callback=callback,
                errorback=errorback,
                on_superseded=on_superseded,
            )
            self._task_records[new_task_id] = record
            reservation.state = SubmissionState.SUBMITTING

            def run_after_admission() -> None:
                # The worker cannot observe a partially committed admission.
                with self._state_lock:
                    accepted = record.admission is AdmissionState.ACCEPTED
                if accepted:
                    try:
                        self._run_task(
                            command, args, new_task_id, lane, cancellable, callback, errorback, on_superseded
                        )
                    finally:
                        with self._state_lock:
                            record.worker_finished = True
                            self._prune_record_locked(record)

            try:
                cancellable = Gio.Cancellable.new()
                reservation.cancellable = cancellable
                record.cancellable = cancellable
                thread = threading.Thread(target=run_after_admission, name=f"AnuraDaemonTask-{lane}", daemon=True)
                thread.start()
            except Exception as exc:
                self._fail_submission_locked(reservation, record, exc)
                logger.exception("AtomicTaskManager: daemon task submission failed")
                raise

            self._daemon_threads[new_task_id] = thread
            reservation.state = SubmissionState.ACCEPTED
            record.admission = AdmissionState.ACCEPTED
            record.submission = SubmissionState.ACCEPTED
            record.execution = ExecutionState.QUEUED
            record.submitted_at = time.monotonic()
            signals = self._commit_supersession(lane, new_task_id, admission_seq)
            record.committed_version = self._committed_versions.get(lane, 0)
            self._transfer_to_reconciler_locked(reservation)

        self._send_local_cancellations(signals)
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
        with self._state_lock:
            record = self._task_records.get(task_id)
            # A failed submit may still have queued work before raising.
            if record is None or record.admission is not AdmissionState.ACCEPTED:
                return
            record.execution = ExecutionState.RUNNING
        try:
            # Check for cancellation before executing the command.
            if cancellable.is_cancelled() or self.is_cancelled(task_id):
                with self._state_lock:
                    record = self._task_records[task_id]
                    record.execution = ExecutionState.EXECUTION_CANCELLED
                    record.completed_at = time.monotonic()
                self._schedule_dispatch(record, callback, errorback)
                return

            # Execute the command.
            result_data = command(*args, task_id=task_id) if pass_task_id else command(*args)

            # Check for cancellation again after command execution.
            if cancellable.is_cancelled() or self.is_cancelled(task_id):
                with self._state_lock:
                    tr = self._task_records.get(task_id)
                    if tr is not None:
                        tr.execution = ExecutionState.EXECUTION_CANCELLED
                        tr.completed_at = time.monotonic()
                with self._state_lock:
                    record = self._task_records[task_id]
                    record.execution = ExecutionState.EXECUTION_CANCELLED
                    record.completed_at = time.monotonic()
                self._schedule_dispatch(record, callback, errorback)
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
            tr = task_record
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
            tr = task_record
            if tr is not None:
                self._schedule_dispatch(tr, None, errorback)
            else:
                GLib.idle_add(self._handle_error, result, errorback, on_superseded)

    def set_isolated_cancellation_map(self, cancellation_map) -> None:
        """Set the shared cancellation map (used by isolated processes)."""
        self._isolated_cancellation_map = cancellation_map
        self._isolated_worker = True

    def _determine_execution(self, future) -> ExecutionState:
        """Determine ExecutionState from a completed Future."""
        try:
            if future.cancelled():
                return ExecutionState.EXECUTION_CANCELLED
            future.result()  # Raise if the future completed with an exception.
            return ExecutionState.EXECUTION_FINISHED
        except Exception:
            return ExecutionState.EXECUTION_FAILED

    def _callback_valid_locked(self, record: TaskRecord) -> bool:
        lane = self._lanes.get(record.lane)
        return (
            self._task_records.get(record.task_id) is record
            and record.delivery not in (DeliveryState.SUPERSEDED, DeliveryState.DELIVERY_SUPPRESSED)
            and self._manager_state is ManagerState.RUNNING
            and lane is not None
            and lane.task_id == record.task_id
            and not lane.cancel_requested
            and not lane.cancellable.is_cancelled()
        )

    def _is_callback_valid(self, task_record: TaskRecord) -> bool:
        with self._state_lock:
            return self._callback_valid_locked(task_record) and task_record.callback_reservation.state not in (
                CallbackState.COMPLETED,
                CallbackState.FAILED,
                CallbackState.SUPPRESSED,
            )

    def _schedule_dispatch(
        self, task_record: TaskRecord, callback: Callable | None, errorback: Callable | None
    ) -> None:
        """Reserve a single dispatch before publishing its GLib source."""
        with self._state_lock:
            if task_record.callback_reservation.state not in (CallbackState.NOT_RESERVED, CallbackState.RESERVED):
                return
            task_record.callback_reservation.state = CallbackState.QUEUED
            task_record.dispatch_source_id = None
        try:
            source = GLib.idle_source_new()
            source.set_callback(self._dispatch_callback, (task_record, callback, errorback))
            source_id = source.attach(GLib.MainContext.default())
        except Exception:
            logger.exception("AtomicTaskManager: Unable to schedule callback")
            source_id = 0
        with self._state_lock:
            if source_id == 0 and task_record.callback_reservation.state == CallbackState.QUEUED:
                task_record.callback_reservation.state = CallbackState.FAILED
                task_record.delivery = DeliveryState.DELIVERY_FAILED
                task_record.dispatch_source_id = None
                self._failed_callbacks_count = getattr(self, "_failed_callbacks_count", 0) + 1
                self._prune_record_locked(task_record)
            elif source_id != 0 and task_record.callback_reservation.state == CallbackState.QUEUED:
                task_record.dispatch_source_id = source_id

    def _dispatch_callback(self, data) -> bool:
        """Claim delivery or supersession atomically, then invoke user code unlocked."""
        record, callback, errorback = data
        with self._state_lock:
            state = record.callback_reservation.state
            if state in (
                CallbackState.STARTED,
                CallbackState.COMPLETED,
                CallbackState.FAILED,
                CallbackState.SUPPRESSED,
            ):
                return GLib.SOURCE_REMOVE
            suppressed = (
                not self._callback_valid_locked(record) or record.execution == ExecutionState.EXECUTION_CANCELLED
            )
            record.callback_reservation.state = CallbackState.STARTED
            record.dispatch_source_id = None
            if suppressed:
                record.delivery = DeliveryState.DELIVERY_SUPPRESSED
                self._suppressed_callbacks_count = getattr(self, "_suppressed_callbacks_count", 0) + 1
            else:
                self._started_callbacks_count = getattr(self, "_started_callbacks_count", 0) + 1

        try:
            if suppressed:
                if record.on_superseded is not None:
                    record.on_superseded(record.task_id)
            elif record.execution == ExecutionState.EXECUTION_FINISHED and callback is not None:
                callback(record.result_data)
            elif record.execution == ExecutionState.EXECUTION_FAILED:
                (errorback or self._default_errorback)(record.error, record.traceback_str)
        except Exception as exc:
            logger.error(f"AtomicTaskManager: Callback failed: {exc}")
            with self._state_lock:
                record.callback_reservation.state = CallbackState.FAILED
                record.delivery = DeliveryState.DELIVERY_FAILED
                self._failed_callbacks_count = getattr(self, "_failed_callbacks_count", 0) + 1
                self._prune_record_locked(record)
            return GLib.SOURCE_REMOVE

        with self._state_lock:
            record.callback_reservation.state = CallbackState.SUPPRESSED if suppressed else CallbackState.COMPLETED
            if not suppressed:
                record.delivery = DeliveryState.DELIVERED
            self._prune_record_locked(record)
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
        if self._isolated_worker and self._isolated_cancellation_map is not None:
            # Missing entries are no longer owned. IPC errors must reach the worker.
            return self._isolated_cancellation_map.get(task_id, True)

        # Check every lane for the task identifier.
        with self._state_lock:
            for state in self._lanes.values():
                if state.task_id == task_id:
                    return state.cancel_requested or state.cancellable.is_cancelled()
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
            return not state.cancel_requested and not state.cancellable.is_cancelled()

    def cancel_lane(self, lane: str) -> None:
        """Cancel the current task of *lane* without starting a replacement.

        Used by watchdogs (TTS generation timeout) and shutdown: the worker may
        not observe the cancellation while blocked in I/O, but its result is
        then discarded as superseded instead of being delivered to a caller that
        already gave up (#508).
        """
        signals: list[_LocalCancellation] = []
        with self._state_lock:
            state = self._lanes.get(lane)
            if state is None:
                return
            record = self._task_records.get(state.task_id)
            if record is not None:
                self._cancel_record_locked(record, signals)
            elif not state.cancellable.is_cancelled():
                state.cancel_requested = True
                signals.append((state.cancellable, None))
        self._send_local_cancellations(signals)

    def cancel_all_lanes(self) -> None:
        """Cancel the current task of every lane (used at shutdown, #506)."""
        with self._state_lock:
            signals = self._cancel_all_locked()
        self._send_local_cancellations(signals)

    def _cancel_all_locked(self) -> list[_LocalCancellation]:
        # Include superseded work that may still be running in an older generation.
        signals: list[_LocalCancellation] = []
        for record in self._task_records.values():
            self._cancel_record_locked(record, signals)
        for lane in self._lanes.values():
            if not lane.cancellable.is_cancelled():
                lane.cancel_requested = True
                if not any(cancellable is lane.cancellable for cancellable, _ in signals):
                    signals.append((lane.cancellable, None))
        return signals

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

    def shutdown(self) -> None:
        """Close admission and request shutdown. Preserve the legacy None return."""
        with self._state_lock:
            self._manager_state = ManagerState.SHUTTING_DOWN
            signals = self._cancel_all_locked()
            thread_executor = self._executor
            self._executor = None
            if thread_executor is not None:
                self._retained_thread_executors.append(thread_executor)
                self._thread_shutdown_pending.add(thread_executor)
            # Claim attempts under the lock so concurrent or reentrant shutdown
            # calls cannot shut down the same executor at the same time.
            attempts = self._thread_shutdown_pending - self._thread_shutdown_claimed
            self._thread_shutdown_claimed.update(attempts)
            self._teardown_process_executor_locked()

        self._send_local_cancellations(signals)
        for executor in attempts:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except (RuntimeError, OSError) as exc:
                with self._state_lock:
                    self._thread_shutdown_errors[executor] = f"Thread executor shutdown failed: {exc}"
                logger.exception("AtomicTaskManager: Thread executor shutdown failed")
            else:
                with self._state_lock:
                    self._thread_shutdown_pending.discard(executor)
                    self._thread_shutdown_errors.pop(executor, None)
            finally:
                with self._state_lock:
                    self._thread_shutdown_claimed.discard(executor)
        self._shutdown_snapshot(0.0, time.monotonic())

    def shutdown_and_drain(self, timeout: float = 0.0) -> ShutdownReport:
        """Request shutdown and observe resources for the given wait budget.

        The timeout bounds observation, not the underlying executor shutdown calls.
        Unresolved process generations remain owned by the reaper.
        """
        self.shutdown()
        return self._shutdown_snapshot(max(0.0, timeout))

    def _shutdown_snapshot(self, timeout: float, started: float | None = None) -> ShutdownReport:
        started = time.monotonic() if started is None else started
        deadline = started + timeout
        # Wait without holding the state lock so completion callbacks can proceed.
        while time.monotonic() < deadline:
            with self._state_lock:
                pending_daemons = any(t.is_alive() for t in self._daemon_threads.values())
                pending_threads = any(
                    any(t.is_alive() for t in getattr(e, "_threads", ())) for e in self._retained_thread_executors
                ) or bool(self._thread_shutdown_pending)
            if not pending_daemons and not pending_threads and not self._reaper.generations():
                break
            threading.Event().wait(min(0.01, max(0.0, deadline - time.monotonic())))

        with self._state_lock:
            self._manager_state = ManagerState.SHUTDOWN
            self._daemon_threads = {k: t for k, t in self._daemon_threads.items() if t.is_alive()}
            released = []
            retained_threads = []
            for executor in self._retained_thread_executors:
                threads = getattr(executor, "_threads", None)
                if (
                    executor not in self._thread_shutdown_pending
                    and threads is not None
                    and all(not t.is_alive() for t in threads)
                ):
                    released.append("thread_executor")
                else:
                    retained_threads.append(executor)
            self._retained_thread_executors = retained_threads
            generations = self._reaper.generations()
            active_futures = sum(1 for r in self._task_records.values() if r.future is not None and not r.future.done())
            daemon_pending = sum(
                1
                for task_id in self._daemon_threads
                if task_id in self._task_records
                and self._task_records[task_id].execution
                in (
                    ExecutionState.QUEUED,
                    ExecutionState.RUNNING,
                    ExecutionState.SUBMITTING,
                )
            )
            pending = [r for r in self._reservations.values() if r.reconciliation is not ReconciliationState.RECONCILED]
            pending_callbacks = sum(
                r.callback_reservation.state in (CallbackState.RESERVED, CallbackState.QUEUED)
                for r in self._task_records.values()
            )
            active_callbacks = sum(
                r.callback_reservation.state == CallbackState.STARTED for r in self._task_records.values()
            )
            # Records remain owned until execution, reconciliation and callback
            # delivery finish. Count each task once even if several are pending.
            pending_ids = set(self._task_records) | {r.task_id for r in pending}
            warnings = list(self._thread_shutdown_errors.values())
            if self._reaper_start_error is not None and generations:
                warnings.append(self._reaper_start_error)
            proven = not generations and not retained_threads and not self._daemon_threads and not active_futures
            report = ShutdownReport(
                manager_state=self._manager_state.value,
                outcome=ShutdownOutcome.CLEAN.value
                if proven and not pending_ids and not warnings
                else ShutdownOutcome.DEGRADED.value,
                pending_tasks=len(pending_ids),
                active_futures=active_futures,
                retained_generations=[g.generation_id for g in generations],
                ipc_released=not any(
                    g.process_manager is not None or g.cancellation_map is not None for g in generations
                ),
                termination_proven=proven,
                started_callbacks=getattr(self, "_started_callbacks_count", 0),
                suppressed_callbacks=getattr(self, "_suppressed_callbacks_count", 0),
                failed_callbacks=getattr(self, "_failed_callbacks_count", 0),
                rejected_submissions=self._rejected_submissions_count,
                unresolved_submissions=sum(
                    r.state in (SubmissionState.RESERVED, SubmissionState.SUBMITTING, SubmissionState.UNRESOLVED)
                    for r in pending
                ),
                daemon_pending=daemon_pending,
                timeout_used=max(0.0, time.monotonic() - started) if timeout > 0 else 0.0,
                resources_released=released,
                warnings=warnings,
                pending_callbacks=pending_callbacks,
                active_callbacks=active_callbacks,
            )
            if proven:
                report.resources_released.append("workers")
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
