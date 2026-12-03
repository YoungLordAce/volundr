#!/usr/bin/env bash
set -euo pipefail

# Völundr — Linux/macOS One-Command Bootstrap & GUI Launcher
# Mirrors `Start Volundr.bat` on Windows: creates `.venv` on first run,
# installs core + GUI dependencies, and launches `main.py gui`.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [ ! -f "$SCRIPT_DIR/requirements.txt" ]; then
    echo "[ERROR] Missing Völundr project files (requirements.txt not found)." >&2
    echo "Please extract the entire archive first and run ./start_volundr.sh from the project folder." >&2
    exit 1
fi

VENV_DIR="$SCRIPT_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"

find_python311() {
    for candidate in python3 python3.13 python3.12 python3.11; do
        if command -v "$candidate" >/dev/null 2>&1; then
            if "$candidate" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1; then
                printf '%s\n' "$candidate"
                return 0
            fi
        fi
    done
    return 1
}

if [ ! -x "$VENV_PY" ]; then
    echo "========================================================================"
    echo " Völundr - First-Time Bootstrap"
    echo "========================================================================"
    echo

    SYS_PY="$(find_python311 || true)"
    if [ -z "$SYS_PY" ]; then
        echo "[ERROR] Python 3.11 or newer was not found on your system." >&2
        echo >&2
        echo "Install Python 3.11+ using your system package manager, e.g.:" >&2
        echo "  Fedora:        sudo dnf install python3" >&2
        echo "  Ubuntu/Debian: sudo apt install python3 python3-venv" >&2
        echo "  Arch Linux:    sudo pacman -S python" >&2
        exit 1
    fi

    echo "[1/3] Creating virtual environment (.venv)..."
    if ! "$SYS_PY" -m venv "$VENV_DIR"; then
        echo "[ERROR] Failed to create virtual environment in $VENV_DIR." >&2
        echo "On Debian/Ubuntu, make sure python3-venv is installed: sudo apt install python3-venv" >&2
        exit 1
    fi

    echo "[2/3] Installing core dependencies (requirements.txt)..."
    "$VENV_PY" -m pip install --upgrade pip >/dev/null 2>&1 || true
    "$VENV_PY" -m pip install -r "$SCRIPT_DIR/requirements.txt"

    echo "[3/3] Installing desktop GUI dependencies (requirements-gui.txt)..."
    "$VENV_PY" -m pip install -r "$SCRIPT_DIR/requirements-gui.txt"

    echo
    echo "Bootstrap complete! Launching Völundr..."
else
    if ! "$VENV_PY" -c "import watchdog, rich" >/dev/null 2>&1; then
        echo "Installing missing core dependencies (requirements.txt)..."
        "$VENV_PY" -m pip install -r "$SCRIPT_DIR/requirements.txt"
    fi

    if ! "$VENV_PY" -c "import PySide6" >/dev/null 2>&1; then
        echo "Installing desktop GUI dependencies (requirements-gui.txt)..."
        "$VENV_PY" -m pip install -r "$SCRIPT_DIR/requirements-gui.txt"
        if ! "$VENV_PY" -c "import PySide6" >/dev/null 2>&1; then
            echo >&2
            echo "[ERROR] PySide6 is installed but could not load." >&2
            echo "On minimal Linux installs, ensure Qt/XCB/Wayland libraries (such as libEGL, libGL, libxkbcommon, libxcb-cursor0) are installed." >&2
            exit 1
        fi
    fi
fi

exec "$VENV_PY" "$SCRIPT_DIR/main.py" gui "$@"
