# This file is part of Anura.
# Copyright (C) 2026 D3M-Sudo (Anura)
#
# SPDX-License-Identifier: MIT

"""Shutdown must not wait for a blocking generation (#506).

``do_shutdown()`` called ``ThreadPoolExecutor.shutdown(wait=True)``, so it
blocked until the TTS generation finished its sequential gTTS requests (up to
~100 requests of 30 s timeout each). Even with ``wait=False`` CPython joins the
pool workers at interpreter exit, so the process could outlive the window.
"""

from importlib.util import find_spec
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest


def _manager_source() -> str:
    return Path("anura/core/atomic_task_manager.py").read_text(encoding="utf-8")


def _method_body(name: str, source: str) -> str:
    start = source.index(f"def {name}")
    rest = source[start:]
    end = rest.find("\n    def ", 1)
    return rest if end == -1 else rest[:end]


def test_tts_runs_on_a_daemon_thread():
    daemon_body = _method_body("execute_daemon", _manager_source())
    tts = Path("anura/controllers/tts_controller.py").read_text(encoding="utf-8")

    assert "daemon=True" in daemon_body
    assert "execute_daemon(" in tts
    # The pooled path would be joined at interpreter exit.
    assert "get_atomic_manager().execute(" not in tts


def test_shutdown_cancels_lanes_without_waiting(monkeypatch):
    if find_spec("gi") is None:
        pytest.skip("PyGObject is unavailable")
    import anura.core.atomic_task_manager as task_module
    from anura.core.atomic_task_manager import AtomicTaskManager

    class Cancellable:
        def __init__(self):
            self.cancelled = threading.Event()

        @classmethod
        def new(cls):
            return cls()

        def cancel(self):
            self.cancelled.set()

        def is_cancelled(self):
            return self.cancelled.is_set()

    # CI injects a generic Gio stub whose is_cancelled() is truthy even
    # before cancellation. Model this one stateful dependency explicitly.
    monkeypatch.setattr(task_module, "Gio", SimpleNamespace(Cancellable=Cancellable))
    manager = AtomicTaskManager()
    monkeypatch.setattr(manager, "_schedule_dispatch", lambda *args: None)
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()

    def work():
        entered.set()
        release.wait()

    def close():
        assert manager.shutdown() is None
        closed.set()

    closer = threading.Thread(target=close)
    try:
        task = manager.execute(work, lane="shutdown")
        assert entered.wait(5)
        with manager._state_lock:
            cancellable = manager._task_records[task].cancellable
        closer.start()
        assert closed.wait(5), "shutdown waited for the blocked worker"
        assert manager.is_cancelled(task)
        assert cancellable.is_cancelled()
    finally:
        release.set()
        if closer.ident is not None:
            closer.join(10)
        manager.shutdown_and_drain(10)
