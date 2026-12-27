# This file is part of Anura.
# Copyright (C) 2026 D3M-Sudo (Anura)
#
# SPDX-License-Identifier: MIT

from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.usefixtures("mock_ocr_notifications")


class MockWindow:
    def __init__(self):
        self.backend = MagicMock()
        self.portal_banner = MagicMock()

    def register_controller(self, ctrl):
        pass


def test_ocr_controller_window_destroyed_safety(headless_gi_mocks, mock_ocr_notifications):
    """Verify that OcrController handles window destruction gracefully in callbacks."""
    import gc

    from anura.controllers.ocr_controller import OcrController

    window = MockWindow()
    ctrl = OcrController(window)

    # Simulate window destruction
    del window
    gc.collect()

    # Verify that calling _on_shot_done does not crash with ReferenceError
    try:
        ctrl._on_shot_done(MagicMock(), "extracted text", True, MagicMock(), "eng")
    except ReferenceError:
        pytest.fail("ReferenceError raised in _on_shot_done when window was destroyed!")
    mock_ocr_notifications.show.assert_not_called()


def test_ocr_completion_after_teardown_does_not_notify(headless_gi_mocks, mock_ocr_notifications):
    from anura.controllers.ocr_controller import OcrController

    window = MockWindow()
    ctrl = OcrController(window)
    ctrl.teardown()
    ctrl._on_shot_done(MagicMock(), "extracted text", False, MagicMock(), "eng")
    mock_ocr_notifications.show.assert_not_called()
