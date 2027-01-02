"""Test-only observation of lifecycle transitions before records are pruned."""

from collections import ChainMap

import pytest


@pytest.fixture
def observe_task_lifecycle(monkeypatch):
    from anura.core.atomic_task_manager import AtomicTaskManager

    prune = AtomicTaskManager._prune_record_locked

    def observe(manager, record):
        reservation = manager._reservations.get(record.task_id)
        prune(manager, record)
        if record.finalized:
            if not hasattr(manager, "_observed_records"):
                manager._observed_records = {}
                manager._observed_reservations = {}
            manager._observed_records[record.task_id] = record
            if reservation is not None:
                manager._observed_reservations[record.task_id] = reservation

    monkeypatch.setattr(AtomicTaskManager, "_prune_record_locked", observe)


def observed_records(manager):
    return ChainMap(manager._task_records, getattr(manager, "_observed_records", {}))


def observed_reservations(manager):
    return ChainMap(manager._reservations, getattr(manager, "_observed_reservations", {}))
