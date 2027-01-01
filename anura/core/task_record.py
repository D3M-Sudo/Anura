# This file is part of Anura.
# Copyright (C) 2026 D3M-Sudo (Anura)
#
# SPDX-License-Identifier: MIT

"""Task lifecycle data model for ANURA-TS-001 Phase 1.

This module defines the immutable and mutable data structures that track
the lifecycle of asynchronous tasks managed by AtomicTaskManager.

All state enums are StrEnum for easy serialization and comparison.
Dataclasses are frozen where immutability is required (TaskRecord is mutable
because its state evolves; SubmissionReservation is mutable during submission).
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
import enum
import threading
import time
from typing import Any
import uuid

logger: Any
try:
    from loguru import logger as _loguru_logger
except ImportError:
    import logging

    logger = logging.getLogger(__name__)
else:
    logger = _loguru_logger


# ---------------------------------------------------------------------------
# Reaper — manages lifecycle of retained resources
# ---------------------------------------------------------------------------


class Reaper:
    """Manages lifecycle and teardown of retained resources.

    The Reaper is a daemon thread that attempts bounded teardown of
    retained resources. It does not guarantee forced termination of
    worker threads or processes. Resources that cannot be released are
    marked RETAINED and remain tracked.

    The Reaper is a daemon and cannot guarantee cleanup after the
    application process exits. Unresolved generations remain in its registry
    while the process is alive. Stopping the thread preserves that registry.
    """

    def __init__(self, owner: Any, timeout: float = 5.0) -> None:
        """Initialize the reaper.

        Args:
            owner: Object that owns the retained resource generations.
            timeout: Maximum time to wait for the reaper thread to stop.
        """
        self._owner = owner
        self._timeout = timeout
        self._owned: dict[str, Any] = {}
        self._claimed: set[str] = set()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running = False

    def start(self) -> None:
        """Start or resume the background resource teardown loop."""
        with self._lock:
            self._running = True
            if self._thread is not None:
                return
            try:
                self._thread = threading.Thread(target=self._run, name="AnuraReaper", daemon=True)
                self._thread.start()
            except (RuntimeError, OSError):
                self._thread = None
                self._running = False
                raise

    def _run(self) -> None:
        """Attempt teardown while running, keeping unresolved generations registered."""
        while True:
            with self._lock:
                if not self._running or not self._owned:
                    self._running = False
                    self._thread = None
                    return
                items = list(self._owned.values())
            for gen in items:
                with self._lock:
                    if not self._running:
                        break
                self._teardown_one(gen)
            time.sleep(0.5)

    def _teardown_one(self, gen: PoolGeneration) -> None:
        """Claim a registered generation, then release resources outside the lock."""
        with self._lock:
            gen_id = gen.generation_id
            if (
                self._owned.get(gen_id) is not gen
                or gen_id in self._claimed
                or gen.state not in (GenerationState.DRAINING, GenerationState.RETAINED)
            ):
                return
            self._claimed.add(gen_id)
            gen.state = GenerationState.TERMINATING

        terminated = False
        reason = None
        try:
            if gen.executor is not None and not gen.shutdown_requested:
                # CPython clears these references during shutdown. Retain the
                # handles first so a later pass can observe their termination.
                if not gen.shutdown_attempted:
                    manager_thread = getattr(gen.executor, "_executor_manager_thread", None)
                    workers = getattr(gen.executor, "_processes", None)
                    gen.executor_handles = [
                        *([manager_thread] if manager_thread is not None else []),
                        *(workers or {}).values(),
                    ]
                    # shutdown() also clears _processes for a previously used
                    # pool. Only accept None when no work was ever queued.
                    gen.unused_pool_proven = (
                        isinstance(gen.executor, ProcessPoolExecutor)
                        and manager_thread is None
                        and (workers == {} or (workers is None and getattr(gen.executor, "_queue_count", None) == 0))
                        and not gen.submission_uncertain
                    )
                    gen.shutdown_attempted = True
                gen.executor.shutdown(wait=False, cancel_futures=True)
                gen.shutdown_requested = True
                # Preserve the observation across a failed shutdown attempt.
                # CPython may clear its handles during shutdown itself.
                if gen.unused_pool_proven:
                    gen.executor = None

            if gen.executor is not None:
                if not gen.executor_handles or any(h.is_alive() for h in gen.executor_handles):
                    reason = "executor shutdown requested; worker termination unproven"
                    return
                gen.executor = None
                gen.executor_handles = []

            if gen.process_manager is not None:
                gen.process_manager.shutdown()
                gen.process_manager = None
                gen.cancellation_map = None
            elif gen.cancellation_map is not None:
                reason = "IPC owner missing; release unproven"
                return
            terminated = True
        except Exception as exc:
            reason = str(exc)
            logger.error(f"Reaper: teardown failed for {gen_id}: {exc}")
        finally:
            with self._lock:
                if terminated:
                    gen.state = GenerationState.TERMINATED
                    gen.retained_reason = None
                    gen.owner = None
                    self._owned.pop(gen_id, None)
                else:
                    gen.state = GenerationState.RETAINED
                    gen.retained_reason = reason or "resource release unproven"
                self._claimed.discard(gen_id)

    def generations(self) -> list[PoolGeneration]:
        """Return a snapshot of generations whose release remains unproven."""
        with self._lock:
            return list(self._owned.values())

    def register(self, gen: PoolGeneration) -> None:
        """Register a pool generation for reaper management.

        Args:
            gen: Pool generation whose resources the reaper will manage.
        """
        with self._lock:
            existing = self._owned.get(gen.generation_id)
            if existing is not None and existing is not gen:
                raise ValueError("Generation ID already registered to another object")
            self._owned[gen.generation_id] = gen

    def stop(self) -> None:
        """Stop the reaper and wait up to the configured timeout."""
        with self._lock:
            self._running = False
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self._timeout)


# ---------------------------------------------------------------------------
# State enums — eight independent dimensions
# ---------------------------------------------------------------------------


class AdmissionState(enum.Enum):
    RESERVED = "reserved"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class InitializationState(enum.Enum):
    NOT_STARTED = "not_started"
    INITIALIZING = "initializing"
    INITIALIZED = "initialized"
    FAILED_INIT = "failed_init"


class SubmissionState(enum.Enum):
    RESERVED = "reserved"
    SUBMITTING = "submitting"
    ACCEPTED = "accepted"
    FAILED_SUBMIT = "failed_submit"
    REJECTED = "rejected"
    UNRESOLVED = "unresolved"
    RECONCILED = "reconciled"


class ExecutionState(enum.Enum):
    RESERVED = "reserved"
    SUBMITTING = "submitting"
    QUEUED = "queued"
    RUNNING = "running"
    EXECUTION_FINISHED = "execution_finished"
    EXECUTION_FAILED = "execution_failed"
    EXECUTION_CANCELLED = "execution_cancelled"
    EXECUTION_UNKNOWN = "execution_unknown"


class CancellationState(enum.Enum):
    NOT_CANCELLED = "not_cancelled"
    CANCEL_REQUESTED = "cancel_requested"
    COOPERATIVE_CANCELLED = "cooperative_cancelled"
    FUTURE_CANCELLED = "future_cancelled"
    CANCELLATION_UNKNOWN = "cancellation_unknown"


class DeliveryState(enum.Enum):
    PENDING = "pending"
    SUPERSEDED = "superseded"
    DELIVERY_SUPPRESSED = "delivery_suppressed"
    DELIVERED = "delivered"
    DELIVERY_FAILED = "delivery_failed"


class ResourceOwnershipState(enum.Enum):
    OWNED = "owned"
    RELEASING = "releasing"
    RELEASED = "released"
    RETAINED = "retained"
    OWNERSHIP_UNKNOWN = "ownership_unknown"


class ReconciliationState(enum.Enum):
    PENDING = "pending"
    RECONCILED = "reconciled"


class CallbackState(enum.Enum):
    NOT_RESERVED = "not_reserved"
    RESERVED = "reserved"
    QUEUED = "queued"
    STARTED = "started"
    COMPLETED = "completed"
    FAILED = "failed"
    SUPPRESSED = "suppressed"


class GenerationState(enum.Enum):
    INITIALIZING = "initializing"
    ACTIVE = "active"
    DRAINING = "draining"
    TERMINATING = "terminating"
    TERMINATED = "terminated"
    BROKEN = "broken"
    FAILED = "failed"
    RETAINED = "retained"


class ManagerState(enum.Enum):
    RUNNING = "running"
    SHUTTING_DOWN = "shutting_down"
    SHUTDOWN = "shutdown"


class ShutdownOutcome(enum.Enum):
    CLEAN = "clean"
    DEGRADED = "degraded"
    BLOCKED = "blocked"


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class SubmissionReservation:
    """Tracks a submission attempt through its lifecycle.

    The reservation is created during admission (under lock) and survives
    until reconciliation completes. The submitter thread owns the reservation
    during phases 1-4; ownership transfers to the reconciler during shutdown.
    """

    reservation_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    task_id: str = ""
    lane: str = "default"
    admission_seq: int = 0
    state: SubmissionState = SubmissionState.RESERVED
    reserved_at: float = field(default_factory=time.monotonic)
    owner_thread: int = field(default_factory=threading.get_ident)
    expected_executor: str = "thread"  # Executor type: thread, process, or daemon.
    executor_ref: Any = None
    future: Any = None
    cancellable: Any = None  # Gio.Cancellable associated with this reservation.
    error: Exception | None = None
    reconciliation: ReconciliationState = ReconciliationState.PENDING
    counter_decremented: bool = False
    finalized: bool = False


@dataclass
class CallbackReservation:
    """Tracks the right to deliver a callback result.

    Transitions are guarded by CAS (compare-and-swap) to ensure exactly
    one terminal transition per callback.
    """

    reservation_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    task_id: str = ""
    state: CallbackState = CallbackState.NOT_RESERVED
    reserved_at: float = 0.0
    reserved_by: int = 0
    delivery_target: Callable | None = None
    suppression_reason: str | None = None


@dataclass
class CancellationReceipt:
    """Records a cancellation request and its outcome.

    The worker_termination_claimed field remains false until a
    verifiable API proves that the worker has terminated.
    """

    task_id: str = ""
    generation_id: str = ""
    lane: str = "default"
    local_requested: bool = False
    local_signal_sent: bool = False
    ipc_delivery: bool | None = None
    ipc_error: str | None = None
    worker_termination_claimed: bool = False
    delivery_suppressed: bool = False
    final_execution_state: str = ""
    final_delivery_state: str = ""
    receipt_timestamp: float = field(default_factory=time.monotonic)


@dataclass
class TaskRecord:
    """Tracks a task through its full lifecycle across all dimensions."""

    task_id: str = ""
    generation_id: str = ""
    lane: str = "default"
    admission_seq: int = 0
    committed_version: int = 0

    # Dimension states
    admission: AdmissionState = AdmissionState.RESERVED
    initialization: InitializationState = InitializationState.NOT_STARTED
    submission: SubmissionState = SubmissionState.RESERVED
    execution: ExecutionState = ExecutionState.RESERVED
    cancellation: CancellationState = CancellationState.NOT_CANCELLED
    delivery: DeliveryState = DeliveryState.PENDING
    resource_ownership: ResourceOwnershipState = ResourceOwnershipState.OWNED

    # References
    future: Any = None
    callback: Callable | None = None
    errorback: Callable | None = None
    on_superseded: Callable | None = None
    cancellable: Any = None  # Gio.Cancellable

    # Callback reservation
    callback_reservation: CallbackReservation = field(default_factory=CallbackReservation)

    # Timestamps
    created_at: float = field(default_factory=time.monotonic)
    submitted_at: float | None = None
    completed_at: float | None = None

    # Dispatch tracking
    dispatch_source_id: int | None = None

    # Cancellation receipt
    cancellation_receipt: CancellationReceipt | None = None

    # Result data
    result_data: Any = None
    error: Exception | None = None
    traceback_str: str | None = None

    # Finalization
    finalized: bool = False
    worker_finished: bool = False
    cancellation_map: Any = field(default=None, repr=False)


@dataclass
class ShutdownReport:
    """Snapshot of shutdown progress.

    termination_proven describes workers and owned resources, independently
    of callback completion. pending_callbacks counts reserved or queued
    dispatches, and active_callbacks counts callbacks currently executing.
    """

    manager_state: str = "running"
    outcome: str = "clean"  # Possible outcomes: clean, degraded, or blocked.
    pending_tasks: int = 0
    active_futures: int = 0
    retained_generations: list = field(default_factory=list)
    ipc_released: bool = False
    termination_proven: bool = False
    started_callbacks: int = 0
    suppressed_callbacks: int = 0
    failed_callbacks: int = 0
    rejected_submissions: int = 0
    unresolved_submissions: int = 0
    daemon_pending: int = 0
    timeout_used: float = 0.0
    resources_released: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    pending_callbacks: int = 0
    active_callbacks: int = 0


@dataclass
class TerminalTaskStore:
    """Bounded store of diagnostic tombstones for completed tasks.

    Stores only metadata, not strong references to Future/callback/resources.
    """

    max_entries: int = 1024
    ttl_seconds: float = 600.0  # Ten minutes.
    clock: Callable[[], float] = time.monotonic
    _entries: dict = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, task_id: str, lane: str, final_state: str, reason: str = "") -> None:
        with self._lock:
            self._cleanup_expired()
            if len(self._entries) >= self.max_entries and task_id not in self._entries:
                # FIFO eviction only when adding a new key.
                oldest = min(self._entries, key=lambda k: self._entries[k]["timestamp"])
                del self._entries[oldest]
            self._entries[task_id] = {
                "task_id": task_id,
                "lane": lane,
                "final_state": final_state,
                "reason": reason,
                "timestamp": self.clock(),
            }

    def get(self, task_id: str) -> dict | None:
        with self._lock:
            self._cleanup_expired()
            return self._entries.get(task_id)

    def _cleanup_expired(self) -> None:
        now = self.clock()
        expired = [k for k, v in self._entries.items() if now - v["timestamp"] > self.ttl_seconds]
        for k in expired:
            del self._entries[k]

    def __len__(self) -> int:
        with self._lock:
            self._cleanup_expired()
            return len(self._entries)


@dataclass
class PoolGeneration:
    """Manages a generation of pool resources."""

    generation_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    state: GenerationState = GenerationState.INITIALIZING
    owner: Any = None  # AtomicTaskManager or Reaper instance.
    executor: Any = None  # ThreadPoolExecutor or ProcessPoolExecutor instance.
    process_manager: Any = None  # multiprocessing SyncManager instance.
    cancellation_map: Any = None
    created_at: float = field(default_factory=time.monotonic)
    retained_reason: str | None = None
    shutdown_requested: bool = False
    shutdown_attempted: bool = False
    submission_uncertain: bool = False
    executor_handles: list = field(default_factory=list)
    unused_pool_proven: bool = False


# ---------------------------------------------------------------------------
# Lane dataclass (extended from original)
# ---------------------------------------------------------------------------


@dataclass
class Lane:
    """Extended lane tracking with version information."""

    task_id: str = ""
    cancellable: Any = None  # Gio.Cancellable
    version: int = 0
    admission_seq: int = 0


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_LANE = "default"
OCR_LANE = "ocr"
TTS_LANE = "tts"
CLEANUP_LANE = "cleanup"
CLIPBOARD_LANE = "clipboard"
EXPORT_LANE = "export"
TRANSFERRING = "transferring"  # Sentinel used during ownership transfer.
