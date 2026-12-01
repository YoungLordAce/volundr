"""GitHub release update checker and safe one-click updater (`git pull` or Release ZIP) for Völundr."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

from src import __version__
from src.runner import run_capture

GITHUB_REPO = "YoungLordAce/volundr"
RELEASES_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_ATOM_URL = f"https://github.com/{GITHUB_REPO}/releases.atom"
RELEASES_WEB_URL = f"https://github.com/{GITHUB_REPO}/releases"
RELEASE_ZIP_URL_TEMPLATE = f"https://github.com/{GITHUB_REPO}/archive/refs/tags/v{{version}}.zip"
USER_AGENT = f"Volundr/{__version__} (+https://github.com/{GITHUB_REPO})"

# Top-level user directories & files that ZIP-based in-place updates must NEVER overwrite or delete
_ZIP_PROTECTED_TOP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".venv",
    ".staging",
    ".agents",
    "__pycache__",
    "drop",
    "processed",
    "quarantine",
    "tools",
})
_ZIP_PROTECTED_TOP_FILES: frozenset[str] = frozenset({
    "config.toml",
    "config.docker.toml",
    "agents.md",
    "volundr_startup_error.log",
})

_CACHE_TTL_SECONDS = 300.0
_cached_etag: str | None = None
_cached_result: UpdateCheckResult | None = None
_cached_at: float = 0.0


@dataclass(frozen=True)
class UpdateCheckResult:
    """Result of comparing the local Völundr version against the latest GitHub release."""

    current_version: str
    latest_version: str
    update_available: bool
    release_title: str
    release_notes: str
    release_url: str
    error: str | None = None
    release_notes_is_html: bool = False


@dataclass(frozen=True)
class UpdateApplyResult:
    """Result of applying a one-click `git pull --ff-only` + pip refresh."""

    success: bool
    message: str
    needs_restart: bool = False


def parse_semver(raw: str) -> tuple[int, ...]:
    """Parse `'v0.3.1'` or `'0.3.1-beta'` into `(0, 3, 1)` for reliable version comparison."""
    cleaned = raw.strip().lstrip("vV")
    nums = re.findall(r"\d+", cleaned.split("-", 1)[0])
    if not nums:
        return (0,)
    return tuple(int(n) for n in nums[:3])


def is_newer_version(latest: str, current: str) -> bool:
    """Return True if `latest` is strictly greater than `current`."""
    l_tup = parse_semver(latest)
    c_tup = parse_semver(current)
    max_len = max(len(l_tup), len(c_tup))
    l_pad = l_tup + (0,) * (max_len - len(l_tup))
    c_pad = c_tup + (0,) * (max_len - len(c_tup))
    return l_pad > c_pad


def parse_releases_atom_xml(
    xml_text: str,
    current_version: str = __version__,
) -> UpdateCheckResult | None:
    """Parse GitHub's public `releases.atom` feed (immune to `api.github.com` 60 req/hr rate limits)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None

    ns = {"atom": "http://www.w3.org/2005/Atom"}
    entry = root.find("atom:entry", ns)
    if entry is None:
        return None

    link_el = entry.find("atom:link", ns)
    url = (link_el.attrib.get("href") if link_el is not None else None) or RELEASES_WEB_URL
    url = url.strip()

    title_el = entry.find("atom:title", ns)
    title = (title_el.text or "").strip() if title_el is not None else ""

    # Extract version tag from `/releases/tag/<tag>` URL first, falling back to entry title
    tag_match = re.search(r"/releases/tag/([^/?#]+)", url)
    raw_tag = tag_match.group(1) if tag_match else title
    latest = raw_tag.strip().lstrip("vV") or current_version
    if not title:
        title = raw_tag or f"v{latest}"

    content_el = entry.find("atom:content", ns)
    content = (content_el.text or "").strip() if content_el is not None else ""
    is_html = (content_el.attrib.get("type", "").lower() == "html") if content_el is not None else False

    return UpdateCheckResult(
        current_version=current_version,
        latest_version=latest,
        update_available=is_newer_version(latest, current_version),
        release_title=title,
        release_notes=content,
        release_url=url,
        release_notes_is_html=is_html,
    )


def _check_via_atom_feed(current_version: str, timeout: float) -> UpdateCheckResult | None:
    req = urllib.request.Request(
        RELEASES_ATOM_URL,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/atom+xml, application/xml;q=0.9, */*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            xml_text = resp.read().decode("utf-8", errors="replace")
    except Exception:
        return None
    return parse_releases_atom_xml(xml_text, current_version=current_version)


def clear_update_cache() -> None:
    """Reset the in-memory update check cache and ETag (primarily for tests)."""
    global _cached_etag, _cached_result, _cached_at
    _cached_etag = None
    _cached_result = None
    _cached_at = 0.0


def check_for_updates(
    current_version: str = __version__,
    *,
    timeout: float = 12.0,
    bypass_cache: bool = False,
) -> UpdateCheckResult:
    """
    Query GitHub for the latest published Völundr release.

    Uses `ETag` conditional requests (`304 Not Modified` costs 0 API quota), caches fresh
    results briefly in memory, and automatically falls back to GitHub's public `releases.atom`
    feed if `api.github.com` returns an HTTP 403/429 rate-limit error.
    """
    global _cached_etag, _cached_result, _cached_at

    now = time.monotonic()
    if (
        not bypass_cache
        and _cached_result is not None
        and _cached_result.error is None
        and _cached_result.current_version == current_version
        and (now - _cached_at) < _CACHE_TTL_SECONDS
    ):
        return _cached_result

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"
    if _cached_etag and _cached_result is not None and _cached_result.current_version == current_version:
        headers["If-None-Match"] = _cached_etag

    req = urllib.request.Request(RELEASES_API_URL, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            new_etag = resp.headers.get("ETag")
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 304 and _cached_result is not None:
            _cached_at = now
            return _cached_result
        if exc.code in (403, 429):
            # Fallback to public `releases.atom` feed (does not share `api.github.com` 60/hr limit)
            atom_res = _check_via_atom_feed(current_version, timeout)
            if atom_res is not None:
                _cached_result = atom_res
                _cached_at = now
                return atom_res
            return UpdateCheckResult(
                current_version=current_version,
                latest_version=current_version,
                update_available=False,
                release_title="",
                release_notes="",
                release_url=RELEASES_WEB_URL,
                error="GitHub API rate limit reached (HTTP 403) and Atom feed fallback failed.",
            )
        if exc.code == 404:
            return UpdateCheckResult(
                current_version=current_version,
                latest_version=current_version,
                update_available=False,
                release_title="",
                release_notes="",
                release_url=RELEASES_WEB_URL,
                error="No published GitHub Releases found yet.",
            )
        return UpdateCheckResult(
            current_version=current_version,
            latest_version=current_version,
            update_available=False,
            release_title="",
            release_notes="",
            release_url=RELEASES_WEB_URL,
            error=f"HTTP {exc.code}: {exc.reason}",
        )
    except Exception as exc:
        atom_res = _check_via_atom_feed(current_version, timeout)
        if atom_res is not None:
            _cached_result = atom_res
            _cached_at = now
            return atom_res
        return UpdateCheckResult(
            current_version=current_version,
            latest_version=current_version,
            update_available=False,
            release_title="",
            release_notes="",
            release_url=RELEASES_WEB_URL,
            error=f"Could not reach GitHub: {exc}",
        )

    tag = str(data.get("tag_name") or "").strip()
    latest = tag.lstrip("vV") or current_version
    title = str(data.get("name") or tag or f"v{latest}").strip()
    body = str(data.get("body") or "").strip()
    url = str(data.get("html_url") or RELEASES_WEB_URL).strip()

    result = UpdateCheckResult(
        current_version=current_version,
        latest_version=latest,
        update_available=is_newer_version(latest, current_version),
        release_title=title,
        release_notes=body,
        release_url=url,
        release_notes_is_html=False,
    )
    if new_etag:
        _cached_etag = new_etag
    _cached_result = result
    _cached_at = now
    return result


def _refresh_python_dependencies(project_root: Path) -> str | None:
    """Refresh core & GUI Python dependencies into the active interpreter; returns error string or None."""
    for req_name in ("requirements.txt", "requirements-gui.txt"):
        req_path = project_root / req_name
        if not req_path.is_file():
            continue
        pip_proc = run_capture(
            [sys.executable, "-m", "pip", "install", "-q", "-r", str(req_path)],
            cwd=project_root,
            timeout=180.0,
        )
        if pip_proc.returncode != 0:
            err = ((pip_proc.stderr or pip_proc.stdout or "") if isinstance(pip_proc.stderr, str) else "").strip()
            return f"Code updated, but `pip install -r {req_name}` failed:\n{err}"
    return None


def perform_git_update(project_root: Path) -> UpdateApplyResult:
    """
    Safely fast-forward a Git clone (`git pull --ff-only`) and refresh Python dependencies.

    Refuses to run if tracked files have uncommitted local modifications so user edits are
    never overwritten. Personal `config.toml`, `.venv/`, and `tools/` are gitignored and safe.
    """
    git_bin = shutil.which("git")
    if not git_bin:
        return UpdateApplyResult(
            success=False,
            message="Git is not installed on PATH. Download the latest release manually from GitHub.",
        )

    if not (project_root / ".git").exists():
        return UpdateApplyResult(
            success=False,
            message=(
                "This folder was not installed via `git clone` (no `.git` directory found).\n"
                f"Download the latest release from {RELEASES_WEB_URL}."
            ),
        )

    status_proc = run_capture(
        [git_bin, "status", "--porcelain", "--untracked-files=no"],
        cwd=project_root,
        timeout=30.0,
    )
    if status_proc.returncode != 0:
        err = (status_proc.stderr or status_proc.stdout or "").strip()
        return UpdateApplyResult(
            success=False,
            message=f"`git status` failed: {err}",
        )
    if (status_proc.stdout or "").strip():
        return UpdateApplyResult(
            success=False,
            message=(
                "Uncommitted local edits detected in tracked files.\n"
                "Commit or stash your changes before running one-click update."
            ),
        )

    pull_proc = run_capture(
        [git_bin, "pull", "--ff-only"],
        cwd=project_root,
        timeout=120.0,
    )
    if pull_proc.returncode != 0:
        err = (pull_proc.stderr or pull_proc.stdout or "").strip()
        return UpdateApplyResult(
            success=False,
            message=f"`git pull --ff-only` failed:\n{err}",
        )

    pull_out = (pull_proc.stdout or "").strip()
    if "already up to date" in pull_out.lower():
        return UpdateApplyResult(
            success=True,
            message="Already up to date on your current Git branch.",
            needs_restart=False,
        )

    pip_err = _refresh_python_dependencies(project_root)
    if pip_err is not None:
        return UpdateApplyResult(success=False, message=pip_err, needs_restart=True)

    return UpdateApplyResult(
        success=True,
        message=f"Update applied cleanly!\n\n{pull_out}\n\nRestart Völundr to load the new version.",
        needs_restart=True,
    )


def apply_release_zip_to_directory(zip_path: Path, project_root: Path) -> int:
    """
    Safely overlay a GitHub release source `.zip` onto `project_root` while strictly
    preserving user config, `.venv/`, `tools/`, console keys, ROM folders, and `.lnk` shortcuts.

    Returns the number of files written.
    """
    root_resolved = project_root.resolve()
    updated_files = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        if not infos:
            raise RuntimeError("Downloaded release archive is empty.")

        # Detect single common GitHub top-level wrapper folder (e.g. `volundr-0.4.2/`)
        first_parts: set[str] = set()
        for info in infos:
            norm = info.filename.replace("\\", "/").lstrip("/")
            parts = [p for p in PurePosixPath(norm).parts if p not in ("", ".")]
            if not parts or ".." in parts or ":" in parts[0]:
                raise RuntimeError(f"Unsafe path detected inside release archive: {info.filename}")
            first_parts.add(parts[0])

        strip_prefix = len(first_parts) == 1

        for info in infos:
            norm = info.filename.replace("\\", "/").lstrip("/")
            parts = [p for p in PurePosixPath(norm).parts if p not in ("", ".")]
            rel_parts = parts[1:] if strip_prefix else parts
            if not rel_parts:
                continue

            top_low = rel_parts[0].lower()
            if top_low in _ZIP_PROTECTED_TOP_DIRS:
                continue
            if len(rel_parts) == 1 and (
                top_low in _ZIP_PROTECTED_TOP_FILES or top_low.endswith(".lnk")
            ):
                continue

            dest = (root_resolved / Path(*rel_parts)).resolve()
            if not dest.is_relative_to(root_resolved):
                raise RuntimeError(f"Unsafe target path outside install folder: {info.filename}")

            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_dest = dest.with_name(f".{dest.name}.volundr_upd.tmp")
            try:
                with zf.open(info, "r") as src_fh, tmp_dest.open("wb") as out_fh:
                    shutil.copyfileobj(src_fh, out_fh, length=1024 * 1024)
                os.replace(tmp_dest, dest)
            finally:
                if tmp_dest.exists():
                    tmp_dest.unlink(missing_ok=True)
            updated_files += 1

    return updated_files


def perform_zip_update(
    project_root: Path,
    target_version: str | None = None,
    *,
    timeout: float = 60.0,
) -> UpdateApplyResult:
    """
    Download the latest official GitHub release source `.zip` and update `project_root`
    in place without requiring Git (preserving `config.toml`, `.venv/`, `tools/`, and ROM folders).
    """
    ver = (target_version or "").strip().lstrip("vV")
    if not ver:
        chk = check_for_updates(bypass_cache=True)
        if chk.error:
            return UpdateApplyResult(
                success=False,
                message=f"Could not determine latest release version: {chk.error}",
            )
        ver = chk.latest_version.strip().lstrip("vV")

    if not ver or not re.match(r"^\d+\.\d+(?:\.\d+)?(?:[-+.\w]+)?$", ver):
        return UpdateApplyResult(
            success=False,
            message=f"Invalid release version tag `{ver}`.",
        )

    zip_url = RELEASE_ZIP_URL_TEMPLATE.format(version=ver)
    req = urllib.request.Request(zip_url, headers={"User-Agent": USER_AGENT})

    try:
        with tempfile.TemporaryDirectory(prefix="volundr_upd_") as tmp:
            zip_path = Path(tmp) / f"volundr-v{ver}.zip"
            with urllib.request.urlopen(req, timeout=timeout) as resp, zip_path.open("wb") as out_fh:
                shutil.copyfileobj(resp, out_fh, length=1024 * 1024)
            updated_count = apply_release_zip_to_directory(zip_path, project_root)
    except urllib.error.HTTPError as exc:
        return UpdateApplyResult(
            success=False,
            message=(
                f"Failed downloading v{ver} release archive from GitHub (HTTP {exc.code}).\n"
                f"You can download it manually from {RELEASES_WEB_URL}."
            ),
        )
    except Exception as exc:
        return UpdateApplyResult(
            success=False,
            message=f"ZIP update to v{ver} failed:\n{exc}",
        )

    pip_err = _refresh_python_dependencies(project_root)
    if pip_err is not None:
        return UpdateApplyResult(success=False, message=pip_err, needs_restart=True)

    return UpdateApplyResult(
        success=True,
        message=(
            f"Updated to v{ver} via GitHub Release ZIP ({updated_count} files updated)!\n\n"
            "Your config.toml, .venv, tools/, console keys, and drop/processed folders were preserved.\n\n"
            "Restart Völundr to load the new version."
        ),
        needs_restart=True,
    )


def perform_update(project_root: Path, target_version: str | None = None) -> UpdateApplyResult:
    """
    Update Völundr in one click: uses `git pull --ff-only` when installed via Git with `git`
    on PATH, otherwise downloads and safely overlays the official GitHub Release `.zip`.
    """
    if shutil.which("git") and (project_root / ".git").exists():
        return perform_git_update(project_root)
    return perform_zip_update(project_root, target_version=target_version)
