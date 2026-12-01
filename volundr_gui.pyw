#!/usr/bin/env python3
"""
Windowless launcher for the Völundr desktop UI & system tray on Windows.

Double-click `volundr_gui.pyw` (or run with `.venv\\Scripts\\pythonw.exe volundr_gui.pyw`)
to open Völundr without a background console window. If launched with system Python while
a local `.venv` exists, automatically delegates to `.venv`'s `pythonw.exe`.
"""

from __future__ import annotations

from pathlib import Path
import ctypes
import os
import subprocess
import sys
import traceback

ROOT = Path(__file__).resolve().parent


def _show_startup_error_popup(exc: BaseException, log_path: Path) -> None:
    """Display a native Windows error dialog so windowless `pythonw.exe` never fails silently."""
    if sys.platform != "win32":
        return
    detail = f"{type(exc).__name__}: {exc}"
    extra = ""
    low = detail.lower()
    if "dll load failed" in low or "pyside6" in low or "shiboken" in low:
        extra = (
            "\n\nTip: On a fresh Windows PC, PySide6 requires the Microsoft Visual C++ "
            "Redistributable (x64): https://aka.ms/vs/17/release/vc_redist.x64.exe"
        )
    msg = (
        f"Völundr failed to start:\n\n{detail}{extra}\n\n"
        f"Full details were saved to:\n{log_path}"
    )
    try:
        ctypes.windll.user32.MessageBoxW(None, msg, "Völundr — Startup Error", 0x10)
    except Exception:
        pass


def _reexec_in_venv_if_needed() -> bool:
    """Delegate to local `.venv` Python if launched from outside `.venv`."""
    venv_pyw = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    venv_py = ROOT / ".venv" / "bin" / "python"
    target = venv_pyw if sys.platform.startswith("win") else venv_py

    if not target.is_file():
        return False

    cur_prefix = Path(sys.prefix).resolve()
    venv_root = (ROOT / ".venv").resolve()
    if cur_prefix == venv_root:
        return False

    subprocess.Popen([str(target), str(Path(__file__).resolve()), *sys.argv[1:]], cwd=str(ROOT))
    return True


def main() -> int:
    if _reexec_in_venv_if_needed():
        return 0

    # Under windowless `pythonw.exe`, sys.stdout / sys.stderr are None — redirect safely to devnull
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    try:
        import main as cli_main

        return cli_main.main(["gui", *sys.argv[1:]])
    except Exception as exc:
        log_path = ROOT / "volundr_startup_error.log"
        try:
            log_path.write_text(traceback.format_exc(), encoding="utf-8")
        except OSError:
            pass
        _show_startup_error_popup(exc, log_path)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
