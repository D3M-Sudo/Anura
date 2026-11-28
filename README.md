<h1 align="center">Anura</h1>

<p align="center">
  Jumping from pixels to text in a single leap
</p>

<p align="center">
  <strong>Intuitive text extraction for the Linux desktop.</strong><br>
  OCR · QR/Barcode Decoding · Privacy-first · Native GTK4
</p>

<table align="center">
  <tr>
    <td align="center">
      <img src="data/screenshots/anura-welcome-page.png" alt="Anura welcome page" width="380" /><br>
      <sub>Capture, open, paste or drag an image</sub>
    </td>
    <td align="center">
      <img src="data/screenshots/anura-extracted-page.png" alt="Anura extracted text page" width="380" /><br>
      <sub>OCR results in the built-in editor with smart parsing</sub>
    </td>
  </tr>
  <tr>
    <td align="center">
      <img src="data/screenshots/anura-history-page.png" alt="Anura history page" width="380" /><br>
      <sub>Opt-in local extraction history</sub>
    </td>
    <td align="center">
      <img src="data/screenshots/anura-preferences-page.png" alt="Anura preferences page" width="380" /><br>
      <sub>Appearance, OCR and behaviour preferences</sub>
    </td>
  </tr>
</table>

<p align="center">
  <a href="https://github.com/D3M-Sudo/Anura/releases/latest">
    <img src="https://img.shields.io/github/v/release/D3M-Sudo/Anura?color=4A90D9&logo=github&label=release&style=flat-square" alt="Latest Release" />
  </a>
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/license-MIT-22c55e?style=flat-square" alt="License: MIT" />
  </a>
  <a href="https://hosted.weblate.org/engage/anura/">
    <img src="https://img.shields.io/badge/translations-Weblate-orange?style=flat-square" alt="Translation status" />
  </a>
  <a href="https://github.com/D3M-Sudo/Anura/releases/latest">
    <img src="https://img.shields.io/badge/distribution-Flatpak-4A90D9?style=flat-square&logo=flatpak" alt="Flatpak" />
  </a>
</p>

---

Anura lets you capture any region of your screen and instantly extract the text inside — from videos, screencasts, PDFs, webpages, or photos. The result lands straight in your clipboard, ready to paste.

It also decodes **QR codes and Barcodes** in a single click using **zxing-cpp**, with full system integration on modern GTK-based Linux desktops.

---

## Features

| | |
| --- | --- |
| 📷 **Instant OCR** | Select a screen region — text is copied automatically |
| 🔲 **QR & Barcode Decoding** | Robust recognition via `zxing-cpp` (QR, DataMatrix, UPC, etc.) |
| 🌍 **Multi-language** | Supports 100+ Tesseract models with pooling for simultaneous multi-lang OCR |
| 🔊 **Text-to-Speech** | Read extracted text aloud via gTTS + GStreamer `playbin3` |
| 🎨 **Theme Selector** | Choose between System, Light, or Dark theme via Adw.StyleManager |
| ✏️ **Selection-Aware Actions** | Text statistics and actions based on selection in OCR results |
| ↩️ **Undo/Redo** | Full undo/redo support in ExtractedPage for text editing workflow |
| ✏️ **GtkSourceView Editor** | Native search bar, editor preferences, and "Open in External Editor" handoff in OCR results |
| 🔒 **Privacy-first** | All processing happens locally — no telemetry or tracking |
| 🎨 **Native GTK4** | Designed for GNOME, built with Libadwaita, GtkSourceView and Blueprint |
| 🚀 **Async D&D** | Smooth, non-blocking asynchronous drag-and-drop |
| ♿ **Enhanced Accessibility** | Improved keyboard navigation, tooltips, and screen reader support |
| ✨ **Smart OCR Cleanup** | Adaptive image enhancement and structural layout reconstruction |
| 🛡️ **Architectural Security** | Transactional worker isolation and OOM prevention guards |
| 📜 **Offline Rotary Logs** | Secure, zero-telemetry local logging system |
| ⌨️ **Keyboard Shortcuts** | Modern shortcut overlay with categorized searchable cheat sheet |
| 🔗 **Share Anywhere** | Share to Telegram, Reddit, Mastodon, X, Email, Bluesky, Discord, LinkedIn, Threads |
| 🕘 **Extraction History** | Opt-in local history of recent extractions (JSON, newest-first, with clear action) — see [docs/reference/history-v1.md](docs/reference/history-v1.md) |

---

## Architecture

As of **v0.2.0**, Anura features an **Enterprise Clean Architecture** focused on event-driven decoupling and memory safety:

- **Core Services (`anura/core/`)**: Pure infrastructure logic. Includes `boot` (capability audit), `logger` (rotary logging), `atomic_task_manager` (isolated worker pool), and `resources`.
- **Business Services (`anura/services/`)**: High-level I/O and resource management. Includes `language_manager` (Tessdata coordination), specialized language managers (DownloadManager, CacheManager, LanguageValidator), `screenshot` (multi-provider capture factory), `history_service` (opt-in local JSON history, see [docs/reference/history-v1.md](docs/reference/history-v1.md)), and `settings`.
- **Event-Driven Controllers (`anura/controllers/`)**: Logic-only components that emit GLib signals. `OcrController` (OCR + history recording gate), `TtsController`, and `DndController` are fully decoupled from UI side-effects, which are handled by the main application coordinator.
- **Semantic Transformers (`anura/transformers/`)**: Implements the **Chain of Responsibility** pattern. The `MagicProcessor` dynamically selects the best `ITransformer` for structured data extraction.
- **Memory Safety**: Uses `weakref.proxy` for View-Controller relationships and asynchronous native Gio APIs for non-blocking I/O.

---

## Installation

### Flatpak — Stable Release

Download the `.flatpak` bundle from the [Releases](https://github.com/D3M-Sudo/Anura/releases/latest) page, then install:

```bash
flatpak install --user ~/Downloads/io.github.d3msudo.anura.flatpak
```

### Runtime requirements

Anura captures screenshots through the **XDG Desktop Portal**. The portal frontend is shipped with `xdg-desktop-portal`, but it needs a *backend* matching your desktop session.

| Desktop session | Install command (Ubuntu 24.04+) | Notes |
| --- | --- | --- |
| GNOME / Ubuntu Desktop | already installed | Uses `xdg-desktop-portal-gnome` |
| KDE Plasma / Kubuntu | already installed | Uses `xdg-desktop-portal-kde` |
| **LXQt / Lubuntu** | `sudo apt install xdg-desktop-portal-gtk` | Uses `xdg-desktop-portal-gtk` (legacy) or `xdg-desktop-portal-kde` |
| Xfce / MATE | `sudo apt install xdg-desktop-portal-gnome` | Backend needed for Screenshot interface |
| wlroots (Sway, Hyprland) | `sudo apt install xdg-desktop-portal-wlr` | Requires screencast support |

#### Host screenshot fallback (Flatpak + X11 only)

On **X11 sessions**, if the portal fails, Anura automatically falls back to a **bundled `scrot`** inside the sandbox. This is self-contained and requires no host tools.

---

## Troubleshooting

### Debug Logging

Anura supports configurable logging levels via the `ANURA_LOG_LEVEL` environment variable:

```bash
ANURA_LOG_LEVEL=DEBUG flatpak run io.github.d3msudo.anura
```

Valid levels: `TRACE`, `DEBUG`, `INFO` (default), `WARNING`, `ERROR`, `CRITICAL`

---

## Building from Source

### Prerequisites

| Tool | Version |
| ---- | ------- |
| Meson | ≥ 1.5.0 |
| Python | ≥ 3.12 |
| GTK4 + Libadwaita | latest |
| Tesseract OCR | 5.3.4 |
| zxing-cpp | 3.1.1 |
| Leptonica | 1.87.0 |
| Blueprint Compiler | ≥ 0.16.0 |
| gettext | latest |
| uv | latest |

**Ubuntu / Linux Mint / Debian:**

```bash
sudo apt install meson gettext python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gtksource-5 \
    libgtksourceview-5-dev tesseract-ocr blueprint-compiler libportal-gtk4-dev libxml2-utils \
    leptonica-progs libleptonica-dev gir1.2-notify-0.7 gir1.2-xdp-1.0 \
    gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 python3-gst-1.0 \
    gstreamer1.0-plugins-good gstreamer1.0-pulseaudio tesseract-ocr-eng
```

### Meson *(manual)*

```bash
git clone https://github.com/D3M-Sudo/Anura.git
cd Anura

# Setup and build using uv
uv venv --python /usr/bin/python3 --system-site-packages .venv
uv sync --dev
uv run meson setup builddir
uv run meson compile -C builddir
bash build-aux/setup-gschema.sh

# Run without installing
GSETTINGS_SCHEMA_DIR="$PWD/builddir" uv run python -c \
    'import tomllib; from pathlib import Path; from anura.main import main; raise SystemExit(main(tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]))'
```

The venv uses the system Python so it can load the GTK bindings installed by
`python3-gi`. The resource loader discovers the compiled bundle in
`builddir/data`; no system-wide install or resource symlink is required.

### Windows / WSLg: import a saved screenshot

This workflow runs the **Linux source build**, not a Windows-native app or a
Flatpak. It requires WSL2 with working WSLg, PowerShell 7 on Windows, and the
source-build setup above inside the selected Linux distribution.

WSLg can display Anura without providing a working XDG Screenshot portal.
If capture reports `No such interface org.freedesktop.portal.Screenshot`, use
Windows Snipping Tool to capture the Windows desktop and **save the image**
as PNG or JPEG. The launcher does not capture the screen or read the clipboard.

From Windows PowerShell, open the native image picker:

```powershell
$Launcher = '\\wsl.localhost\kali-linux\home\madmax10\Anura\build-aux\open-image.ps1'
pwsh -STA -NoProfile -ExecutionPolicy Bypass -File $Launcher
```

Or import a specific saved image:

```powershell
pwsh -STA -NoProfile -ExecutionPolicy Bypass -File $Launcher `
    -ImagePath 'C:\Users\wasam\Pictures\saved screenshot.png'
```

These paths are examples. The launcher's defaults are distribution `kali-linux`,
Linux user `madmax10`, and source directory `/home/madmax10/Anura`. For another
checkout, change `$Launcher` and pass the matching `-Distribution`, `-LinuxUser`,
and `-SourceDirectory` arguments. For example:

```powershell
pwsh -STA -NoProfile -ExecutionPolicy Bypass -File $Launcher `
    -Distribution 'Ubuntu' -LinuxUser 'alice' -SourceDirectory '/home/alice/Anura' `
    -ImagePath 'C:\Users\alice\Pictures\saved screenshot.png'
```

The launcher converts the selected path with `wslpath` and passes it to Anura's
existing `--file` OCR flow. Paths are forwarded as separate arguments, including
spaces and punctuation. Extracted text appears in the built-in editor. Closing
the picker without selecting a file does not launch Anura.

`-STA` supports the Windows file picker. `-ExecutionPolicy Bypass` permits this
unsigned local script for that PowerShell process only; it does not change the
persistent execution policy. Review the script before running it.

This workaround does **not** enable native WSL screen capture. The X11/scrot
fallback is disabled while `WAYLAND_DISPLAY` is set, and installing `scrot`
alone does not enable Windows-desktop capture.

---

## Code Quality

Anura uses **Ruff** for linting and **pytest** for testing, managed via **uv**.

```bash
# Run headless unit/security tests
uv run pytest tests/ -m "not gtk" -v

# Run GTK integration tests (requires GTK typelibs + compiled schemas/resources).
# PyGObject is NOT installed in the venv (no wheels on PyPI): use system python3-gi
# via PYTHONPATH, as documented in docs/reference/dependencies.md.
./build-aux/setup-gschema.sh
./tests/setup_resources.sh
SP=$(ls -d .venv/lib/python3.*/site-packages)
PYTHONPATH=".:$SP" GI_TYPELIB_PATH="/usr/lib/x86_64-linux-gnu/girepository-1.0:/usr/lib/girepository-1.0" \
  GSETTINGS_SCHEMA_DIR="builddir/data" /usr/bin/python3 -m pytest tests/ -v
```

The test suite includes headless unit tests (logic without GTK dependencies), integration tests (GTK/GLib environment), security/hardening tests (DoS prevention, URI validation, sanitization), and reliability/enterprise tests (performance benchmarks, concurrency, lifecycle). History V1 behaviour is covered by `tests/test_history_storage.py`, `tests/test_history_controller_integration.py`, `tests/test_history_ui.py`, `tests/test_history_settings.py` (GTK-marked) and `tests/test_preferences_page_resilience.py` (history/TTS wiring regression). Shortcuts overlay consistency is guarded by `tests/test_shortcuts_consistency.py` — see [docs/reference/dependencies.md](docs/reference/dependencies.md) for the headless GTK testing approach.

---

## Documentation

- [docs/README.md](docs/README.md) — documentation index
- [docs/reference/history-v1.md](docs/reference/history-v1.md) — Extraction History V1 (current behaviour)
- [docs/reference/dependencies.md](docs/reference/dependencies.md) — Python/Flatpak dependency workflow (uv.lock, sync, FEDC/certifi)
- [docs/reference/tessdata-integrity.md](docs/reference/tessdata-integrity.md) — tessdata model integrity (checksum manifest, fail-closed verification)
- [AGENTS.md](AGENTS.md) — canonical AI-assistant and architecture guide (`CLAUDE.md` is a thin pointer to it)
- [CONTRIBUTING.md](CONTRIBUTING.md) — contributor and development workflow

---

## Localization

Anura is translated via [Weblate](https://hosted.weblate.org/engage/anura/).

Contributions in any language are welcome.


<p align="center">
 <a href="https://hosted.weblate.org/engage/anura/">
  <img src="https://hosted.weblate.org/widgets/anura/-/horizontal-auto.svg" alt="Translation status" />
 </a>
</p>

**For maintainers** — update translatable strings:

```bash
cd po
./update_potfiles.sh
for f in *.po; do msgmerge -U "$f" io.github.d3msudo.anura.pot --backup=none; done
```

---

## License

Released under the **MIT** license. See [`LICENSE`](LICENSE) for details.
