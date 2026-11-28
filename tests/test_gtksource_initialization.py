"""Check native editor template creation in a fresh, unmocked GTK process."""

import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.gtk
def test_editor_template_initializes_in_fresh_process():
    root = Path(__file__).resolve().parents[1]
    if not (root / "builddir/data/io.github.d3msudo.anura.gresource").exists():
        pytest.skip("Compile the source build resources first")
    env = os.environ | {
        "GSETTINGS_SCHEMA_DIR": str(root / "builddir"),
        "GSETTINGS_BACKEND": "memory",
    }
    probe = """
from anura.main import AnuraApplication
from anura.widgets.extracted_page import ExtractedPage
from gi.repository import Adw, GtkSource
Adw.init()
page = ExtractedPage()
assert isinstance(page.text_view, GtkSource.View)
assert isinstance(page.buffer, GtkSource.Buffer)
page.buffer.set_text("Saved screenshot import")
assert page.buffer.get_text(page.buffer.get_start_iter(), page.buffer.get_end_iter(), False) == "Saved screenshot import"
page.teardown_all()
"""
    result = subprocess.run(
        [sys.executable, "-c", probe], cwd=root, env=env, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Invalid object type" not in result.stderr


@pytest.mark.gtk
def test_saved_image_reaches_editor_before_window_is_active(tmp_path):
    root = Path(__file__).resolve().parents[1]
    font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    model = Path("/usr/share/tesseract-ocr/5/tessdata/eng.traineddata")
    if not font.exists() or not model.exists():
        pytest.skip("Requires the Debian English OCR model and DejaVu font")
    if not (root / "builddir/data/io.github.d3msudo.anura.gresource").exists():
        pytest.skip("Compile the source build resources first")
    probe = """
import sys
from PIL import Image, ImageDraw, ImageFont
from anura.main import AnuraApplication
from gi.repository import GLib
path = sys.argv[1]
image = Image.new("RGB", (1200, 220), "white")
font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 54)
ImageDraw.Draw(image).text((40, 60), "ANURA FILE IMPORT TEST", fill="black", font=font)
image.save(path)
app = AnuraApplication("test")
app.set_application_id("io.github.d3msudo.anura.ImportTest")
app.settings.set_string("active-language", "eng")
app.settings.set_boolean("autocopy", False)
result = {"ok": False}
def check():
    win = app.get_active_window()
    if win and win.extracted_page.buffer:
        buf = win.extracted_page.buffer
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        if "ANURA" in text and "IMPORT" in text and win.get_mapped():
            print("IMPORTED_EDITOR_TEXT:", repr(text))
            result["ok"] = True
            app.quit()
            return False
    return True
def stop():
    app.quit()
    return False
GLib.timeout_add(250, check)
GLib.timeout_add_seconds(20, stop)
app.run(["anura-file-test", "--file", path])
assert result["ok"], "The saved image did not reach the mapped editor"
"""
    env = os.environ | {
        "GSETTINGS_SCHEMA_DIR": str(root / "builddir"),
        "GSETTINGS_BACKEND": "memory",
    }
    result = subprocess.run(
        [sys.executable, "-c", probe, str(tmp_path / "saved screenshot's image.png")],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "IMPORTED_EDITOR_TEXT:" in result.stdout
    assert "Invalid object type" not in result.stderr
