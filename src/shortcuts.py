"""Branded desktop shortcut creators for Völundr (Windows `.lnk` and Linux `.desktop`)."""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys

from src.runner import run_capture


def _ps_quote(value: str) -> str:
    """Single-quote a string safely for PowerShell."""
    return "'" + value.replace("'", "''") + "'"


def _desktop_exec_quote(value: str) -> str:
    """Quote a path argument safely for Freedesktop `.desktop` `Exec=` fields."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return f'"{escaped}"'


def _resolve_linux_desktop_dir() -> Path | None:
    """
    Resolve the user's Linux Desktop directory via `XDG_DESKTOP_DIR`,
    `~/.config/user-dirs.dirs`, or `~/Desktop`, returning it only if it exists.
    """
    env_dir = os.environ.get("XDG_DESKTOP_DIR", "").strip()
    if env_dir:
        candidate = Path(os.path.expandvars(env_dir)).expanduser()
        if candidate.is_dir():
            return candidate

    user_dirs_file = (
        Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
        / "user-dirs.dirs"
    )
    if user_dirs_file.is_file():
        try:
            text = user_dirs_file.read_text(encoding="utf-8", errors="replace")
            m = re.search(r'^\s*XDG_DESKTOP_DIR\s*=\s*"([^"]+)"', text, flags=re.MULTILINE)
            if m:
                raw = m.group(1).replace("$HOME", str(Path.home()))
                candidate = Path(raw).expanduser()
                if candidate.is_dir():
                    return candidate
        except OSError:
            pass

    fallback = Path.home() / "Desktop"
    return fallback if fallback.is_dir() else None


def create_linux_desktop_entry(project_root: Path, dest_desktop: Path) -> Path:
    """
    Create (or update) a Freedesktop `.desktop` launcher entry for Völundr using
    `docs/assets/logo.svg` and `StartupWMClass=volundr` for Wayland/X11 docks.
    """
    root = project_root.resolve()
    desktop_path = dest_desktop.expanduser().resolve()
    desktop_path.parent.mkdir(parents=True, exist_ok=True)

    venv_py = root / ".venv" / "bin" / "python"
    main_py = root / "main.py"
    sh_entry = root / "start_volundr.sh"
    icon_svg = root / "docs" / "assets" / "logo.svg"

    if venv_py.is_file() and main_py.is_file():
        exec_line = f"{_desktop_exec_quote(str(venv_py))} {_desktop_exec_quote(str(main_py))} gui"
    elif sh_entry.is_file():
        exec_line = _desktop_exec_quote(str(sh_entry))
    else:
        exec_line = f"python3 {_desktop_exec_quote(str(main_py))} gui"

    icon_value = str(icon_svg) if icon_svg.is_file() else "volundr"

    lines = [
        "[Desktop Entry]",
        "Type=Application",
        "Version=1.0",
        "Name=Völundr",
        "Comment=Automatic ROM Forge",
        f"Exec={exec_line}",
        f"Path={root}",
        f"Icon={icon_value}",
        "Terminal=false",
        "Categories=Game;Utility;",
        "StartupWMClass=volundr",
        "StartupNotify=true",
    ]
    with desktop_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")

    if os.name != "nt":
        try:
            os.chmod(desktop_path, 0o755)
        except OSError:
            pass
    return desktop_path


def _resolve_special_folder(kind: str) -> Path | None:
    """
    Resolve Windows Desktop or Start Menu Programs folder accurately (including
    OneDrive-redirected Desktop folders) via `.NET [Environment]::GetFolderPath`.
    """
    if sys.platform != "win32":
        return None
    enum_name = "Desktop" if kind == "desktop" else "Programs"
    proc = run_capture(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            f"[Environment]::GetFolderPath('{enum_name}')",
        ],
        timeout=10.0,
    )
    if proc.returncode == 0 and isinstance(proc.stdout, str):
        raw = proc.stdout.strip()
        if raw:
            return Path(raw)
    return None


def create_windows_shortcut(project_root: Path, dest_lnk: Path) -> Path:
    """
    Create (or update) a Windows `.lnk` shortcut at `dest_lnk` that launches Völundr
    windowless with `docs/assets/volundr.ico`.
    """
    if sys.platform != "win32":
        raise RuntimeError("Windows `.lnk` shortcuts can only be created on Windows.")

    root = project_root.resolve()
    lnk_path = dest_lnk.expanduser().resolve()
    lnk_path.parent.mkdir(parents=True, exist_ok=True)

    pyw = root / ".venv" / "Scripts" / "pythonw.exe"
    gui_entry = root / "volundr_gui.pyw"
    bat_entry = root / "Start Volundr.bat"
    ico_path = root / "docs" / "assets" / "volundr.ico"

    if pyw.is_file() and gui_entry.is_file():
        target = str(pyw)
        args = f'"{gui_entry}"'
        window_style = 1
    else:
        target = str(bat_entry)
        args = ""
        window_style = 7  # Minimized

    lines = [
        "$ws = New-Object -ComObject WScript.Shell",
        f"$sc = $ws.CreateShortcut({_ps_quote(str(lnk_path))})",
        f"$sc.TargetPath = {_ps_quote(target)}",
        f"$sc.Arguments = {_ps_quote(args)}",
        f"$sc.WorkingDirectory = {_ps_quote(str(root))}",
        "$sc.Description = 'Völundr — Automatic ROM Forge'",
        f"$sc.WindowStyle = {window_style}",
    ]
    if ico_path.is_file():
        lines.append(f"$sc.IconLocation = {_ps_quote(f'{ico_path},0')}")
    lines.append("$sc.Save()")

    proc = run_capture(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", "; ".join(lines)],
        timeout=15.0,
    )
    if proc.returncode != 0 or not lnk_path.is_file():
        detail = ((proc.stderr or proc.stdout or "") if isinstance(proc.stderr, str) else "").strip()
        raise RuntimeError(f"Failed creating shortcut `{lnk_path}`: {detail or f'exit {proc.returncode}'}")
    return lnk_path


def create_volundr_shortcuts(
    project_root: Path,
    *,
    desktop: bool = True,
    start_menu: bool = True,
    local_folder: bool = False,
) -> list[Path]:
    """Create branded Völundr shortcuts (Windows `.lnk` or Linux `.desktop`) in the requested locations."""
    if sys.platform == "win32":
        created: list[Path] = []
        targets: list[Path] = []
        if desktop:
            desk = _resolve_special_folder("desktop")
            if desk is not None:
                targets.append(desk / "Volundr.lnk")
        if start_menu:
            programs = _resolve_special_folder("start_menu")
            if programs is not None:
                targets.append(programs / "Volundr.lnk")
        if local_folder:
            targets.append(project_root.resolve() / "Volundr.lnk")

        for lnk in targets:
            created.append(create_windows_shortcut(project_root, lnk))
        return created

    if sys.platform.startswith("linux"):
        created = []
        targets = []
        if start_menu:
            xdg_data = Path(
                os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))
            )
            targets.append(xdg_data / "applications" / "volundr.desktop")
        if desktop:
            desk = _resolve_linux_desktop_dir()
            if desk is not None:
                targets.append(desk / "Volundr.desktop")
        if local_folder:
            targets.append(project_root.resolve() / "Volundr.desktop")

        for entry_path in targets:
            created.append(create_linux_desktop_entry(project_root, entry_path))
        return created

    return []
