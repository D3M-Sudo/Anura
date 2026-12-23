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

    The Reaper does not guarantee that cleanup will complete. If its
    thread exits, retained resources remain tracked in the owner's
    retained_generations list.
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
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running = False

    def start(self) -> None:
        """Start the background resource teardown loop."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, name="AnuraReaper", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        """Reaper main loop: attempt teardown of owned resources."""
        while self._running:
            with self._lock:
                items = list(self._owned.items())
            for gen_id, gen in items:
                try:
                    self._teardown_one(gen)
                except Exception as exc:
                    logger.debug(f"Reaper: teardown failed for {gen_id}: {exc}")
                    # Mark the generation as retained.
                    if hasattr(gen, "state"):
                        gen.state = GenerationState.RETAINED
                    if hasattr(gen, "retained_reason"):
                        gen.retained_reason = str(exc)
            # Pause briefly before the next teardown cycle.
            time.sleep(0.5)

    def _teardown_one(self, gen: PoolGeneration) -> None:
        """Attempt teardown of a single generation."""
        if gen.state != GenerationState.DRAINING:
            return
        gen.state = GenerationState.TERMINATING
        # Allow teardown failures to propagate to _run(), which records the
        # generation as RETAINED with the failure reason. Do not mark a
        # partially released generation as TERMINATED.
        if gen.executor is not None:
            gen.executor.shutdown(wait=False, cancel_futures=True)
            # Calling shutdown(wait=False) only requests shutdown; it does not prove
            # that already-running worker threads have terminated.
            gen.state = GenerationState.RETAINED
            gen.retained_reason = "executor shutdown requested; worker termination unproven"
            return
        if gen.process_manager is not None:
            gen.process_manager.shutdown()
        gen.state = GenerationState.TERMINATED
        with self._lock:
            self._owned.pop(gen.generation_id, None)

    def register(self, gen: PoolGeneration) -> None:
        """Register a pool generation for reaper management.

        Args:
            gen: Pool generation whose resources the reaper will manage.
        """
        with self._lock:
            self._owned[gen.generation_id] = gen

    def stop(self) -> None:
        """Stop the reaper and wait up to the configured timeout."""
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=self._timeout)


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
    cancellable: Any = None  # Gio.Cancellable used to request cancellation. used to request cancellation. associated with this reservation.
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


@dataclass
class ShutdownReport:
    """Report produced by shutdown() describing what was accomplished."""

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
