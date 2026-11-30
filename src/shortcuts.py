"""Windows branded `.lnk` shortcut creator for Völundr (uses `docs/assets/volundr.ico`)."""

from __future__ import annotations

from pathlib import Path
import sys

from src.runner import run_capture


def _ps_quote(value: str) -> str:
    """Single-quote a string safely for PowerShell."""
    return "'" + value.replace("'", "''") + "'"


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
    """Create branded `Volundr.lnk` shortcuts in the requested Windows locations."""
    if sys.platform != "win32":
        return []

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
