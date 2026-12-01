"""
Multi-System Community Mod Sync Engine for Völundr.

Scans your existing ROM library (`library_root/switch/`, `library_root/3ds/`) for owned
game Title IDs, queries GitHub mod repositories via a single ETag-cached GitHub Tree API
request, matches only the games you own, and downloads/extracts Eden- and Azahar-ready mod
folders using Syncthing-safe atomic directory commits.

Zero PySide6 dependencies — safe for headless CLI, Docker, and desktop GUI alike.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen
import zipfile

from src.archive_handler import (
    ArchiveEntry,
    ArchiveError,
    extract_archive_to_staging,
    inspect_archive,
    is_archive,
    validate_safe_entries,
)
from src.constants import IGNORED_FILENAMES, SYNCTHING_TEMP_PREFIXES
from src.converter import sanitize_rom_stem
from src.ctr_decrypt import inspect_cia_header
from src.models import PipelineConfig
from src.router import (
    StagingJobDir,
    atomic_copy_directory_to_destination,
    atomic_copy_to_destination,
)
from src.switch_bundler import (
    SWITCH_PACKAGE_EXTENSIONS,
    classify_switch_title_id,
    extract_switch_title_ids_from_file,
)

USER_AGENT = "Volundr-ModSync/1.0 (+https://github.com/YoungLordAce/volundr)"
MANIFEST_FILENAME = "volundr-mod-manifest.json"
DEFAULT_MODS_SUBDIR = "_mods"
HTTP_TIMEOUT_SECONDS = 30.0

_SWITCH_TID_RE = re.compile(r"(?<![0-9A-Fa-f])(01[0-9A-Fa-f]{14})(?![0-9A-Fa-f])")
_CTR_TID_RE = re.compile(r"(?<![0-9A-Fa-f])(00040000[0-9A-Fa-f]{8})(?![0-9A-Fa-f])", re.IGNORECASE)
_HFS0_TIK_RE = re.compile(r"(01[0-9A-Fa-f]{14})[0-9A-Fa-f]{16}\.tik", re.IGNORECASE)
_HFS0_XML_TID_RE = re.compile(rb"<Id>\s*0x(01[0-9A-Fa-f]{14})\s*</Id>", re.IGNORECASE)

_ULTRAWIDE_FOLDER_RE = re.compile(
    r"(?:(?:16\s*[.:x_\-/]\s*10|18\s*[.:x_\-/]\s*9|19\.5\s*[.:x_\-/]\s*9|"
    r"20\s*[.:x_\-/]\s*9|21\s*[.:x_\-/]\s*9|32\s*[.:x_\-/]\s*9|48\s*[.:x_\-/]\s*9)|"
    r"\bultrawide\b|\bsuperwide\b)",
    re.IGNORECASE,
)
_RESOLUTION_WH_RE = re.compile(r"(?<!\d)(\d{3,5})\s*[xX×]\s*(\d{3,5})(?!\d)")
_SWITCH_TITLE_STRIP_RE = re.compile(
    r"\s*(?:\[[^\]]+\]|\(\s*\d+\s*G(?:\s*\+\s*\d+\s*[UD])*\s*\)|\(\s*v\d+(?:\.\d+)*\s*\))",
    re.IGNORECASE,
)
_SUPPORTED_SYSTEMS: tuple[str, ...] = ("switch", "3ds")
SYSTEM_DISPLAY_NAMES: dict[str, str] = {
    "switch": "Nintendo Switch",
    "3ds": "Nintendo 3DS",
}


class ModSyncError(RuntimeError):
    """Raised when GitHub indexing, archive extraction, or mod syncing fails."""


@dataclass(frozen=True, slots=True)
class ModRepoPreset:
    """Built-in or custom GitHub mod repository descriptor."""

    system_id: str
    owner: str
    repo: str
    branch: str | None
    label: str
    description: str

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def repo_key(self) -> str:
        return f"{self.owner.lower()}/{self.repo.lower()}"


BUILTIN_MOD_REPOS: tuple[ModRepoPreset, ...] = (
    # Nintendo Switch (5 verified community repositories)
    ModRepoPreset(
        system_id="switch",
        owner="Fl4sh9174",
        repo="Switch-Emulator-Ultrawide-FPS-Mods",
        branch="main",
        label="Fl4sh9174 — Ultrawide, FPS & Graphics Mods",
        description="117 Switch titles with 60/120 FPS, resolution, graphics & ultrawide packs (.zip)",
    ),
    ModRepoPreset(
        system_id="switch",
        owner="Kenji-NX",
        repo="switch-pchtxt-mods",
        branch="main",
        label="Kenji-NX — Switch pchtxt FPS & Resolution Mods",
        description="Curated 60 FPS & 1080p/2K/4K ExeFS .pchtxt mods ready for Eden/Ryujinx",
    ),
    ModRepoPreset(
        system_id="switch",
        owner="theboy181",
        repo="switch-ptchtxt-mods",
        branch="main",
        label="theboy181 — Switch Graphics, Resolution & FPS Mods",
        description="Large multi-version collection of dynamic-res, 60 FPS & visual tweaks",
    ),
    ModRepoPreset(
        system_id="switch",
        owner="StevensND",
        repo="switch-port-mods",
        branch="main",
        label="StevensND — Switch 60 FPS & Port Mods",
        description="60 FPS patches, resolution tweaks & cheat files for Switch titles",
    ),
    ModRepoPreset(
        system_id="switch",
        owner="ChanseyIsTheBest",
        repo="NX-60FPS-RES-GFX-Cheats",
        branch="main",
        label="ChanseyIsTheBest — 60 FPS / Res / GFX Cheats",
        description="Atmosphere/Eden cheat files for 60 FPS, resolution & graphics tweaks",
    ),
    # Nintendo 3DS (1 verified community repository)
    ModRepoPreset(
        system_id="3ds",
        owner="Reshiban",
        repo="60FPS-AR-CHEATS-3DS",
        branch="master",
        label="Reshiban — 3DS 60 FPS Action Replay Cheats",
        description="60 FPS cheat files for Azahar / Citra keyed by 3DS Title ID",
    ),
)


@dataclass(frozen=True, slots=True)
class OwnedGame:
    """An owned ROM discovered inside the user's `library_root/<system>/` folder."""

    system_id: str
    title_id: str          # Uppercase 16-hex Base Family Title ID (Switch) or Title ID (3DS)
    display_name: str      # Clean human-readable title
    source_path: Path
    normalized_title: str = ""


@dataclass(frozen=True, slots=True)
class RepoModBlob:
    """A single file entry inside a GitHub mod repository tree."""

    path: str
    sha: str
    size: int


@dataclass(frozen=True, slots=True)
class MatchedModPack:
    """A matched game's mod files in a GitHub repository + sync status."""

    system_id: str
    owned_game: OwnedGame
    repo_slug: str
    branch: str
    blobs: tuple[RepoModBlob, ...]
    content_sha: str
    total_bytes: int
    status: str  # "new" | "update" | "up_to_date"
    pack_summary: str
    installed_path: Path | None = None


@dataclass(frozen=True, slots=True)
class ModSyncResult:
    """Summary returned after syncing selected mod packs."""

    synced_games: tuple[str, ...]
    skipped_games: tuple[str, ...]
    failed_games: tuple[tuple[str, str], ...]
    destination_dir: Path


def presets_for_system(system_id: str) -> tuple[ModRepoPreset, ...]:
    """Return built-in repository presets for `system_id` (`switch` or `3ds`)."""
    sys_norm = system_id.strip().lower()
    return tuple(p for p in BUILTIN_MOD_REPOS if p.system_id == sys_norm)


def default_mods_dir(config: PipelineConfig, system_id: str) -> Path:
    """Return the default Syncthing-safe `_mods` destination for `system_id`."""
    sys_norm = system_id.strip().lower()
    sys_cfg = config.systems.get(sys_norm)
    folder = sys_cfg.folder if sys_cfg is not None else sys_norm
    return config.paths.library_root / folder / DEFAULT_MODS_SUBDIR


def parse_github_repo_spec(raw_spec: str, system_id: str = "switch") -> ModRepoPreset:
    """
    Parse a GitHub repository input such as:
      - `Fl4sh9174/Switch-Emulator-Ultrawide-FPS-Mods`
      - `https://github.com/Fl4sh9174/Switch-Emulator-Ultrawide-FPS-Mods`
      - `owner/repo@branch`
    """
    text = raw_spec.strip()
    if not text:
        raise ModSyncError("Please enter a GitHub repository (e.g. `owner/repo`).")

    branch: str | None = None
    if text.lower().startswith(("http://", "https://")):
        parsed = urlparse(text)
        if parsed.netloc.lower() not in ("github.com", "www.github.com"):
            raise ModSyncError(f"Unsupported repository host `{parsed.netloc}` (expected `github.com`).")
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if len(parts) < 2:
            raise ModSyncError(f"Invalid GitHub repository URL: `{text}`")
        owner, repo = parts[0], parts[1]
        if len(parts) >= 4 and parts[2] == "tree":
            branch = parts[3]
    else:
        if "@" in text:
            text, branch = text.split("@", 1)
            branch = branch.strip() or None
        parts = [p for p in text.strip("/").split("/") if p]
        if len(parts) != 2:
            raise ModSyncError(f"Expected `owner/repo` or a GitHub URL, got: `{raw_spec}`")
        owner, repo = parts[0], parts[1]

    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if not re.match(r"^[A-Za-z0-9_.-]+$", owner) or not re.match(r"^[A-Za-z0-9_.-]+$", repo):
        raise ModSyncError(f"Invalid GitHub owner/repo characters: `{owner}/{repo}`")

    sys_norm = system_id.strip().lower()
    for preset in BUILTIN_MOD_REPOS:
        if preset.owner.lower() == owner.lower() and preset.repo.lower() == repo.lower():
            if branch is None:
                return ModRepoPreset(
                    system_id=sys_norm,
                    owner=preset.owner,
                    repo=preset.repo,
                    branch=preset.branch,
                    label=preset.label,
                    description=preset.description,
                )

    return ModRepoPreset(
        system_id=sys_norm,
        owner=owner,
        repo=repo,
        branch=branch,
        label=f"{owner}/{repo}",
        description="Custom GitHub mod repository",
    )


# ------------------------------------------------------------------------------
# Library Owned-Game Scanners (Switch & 3DS)
# ------------------------------------------------------------------------------
def _is_ignored_dir(name: str) -> bool:
    low = name.lower()
    return (
        low.startswith("_")
        or low.startswith(".")
        or any(low.startswith(pref) for pref in SYNCTHING_TEMP_PREFIXES)
        or low == "mods"
    )


def _clean_display_title(stem: str) -> str:
    cleaned = _SWITCH_TITLE_STRIP_RE.sub("", stem)
    cleaned = sanitize_rom_stem(cleaned)
    return cleaned or sanitize_rom_stem(stem) or stem


def _normalize_title_key(text: str) -> str:
    return re.sub(r"\s{2,}", " ", re.sub(r"[^a-z0-9]+", " ", text.lower())).strip()


def _extract_switch_tids_from_xci_hfs0(file_path: Path) -> tuple[str, ...]:
    """Lightweight pure-Python fallback to sniff Switch Title IDs from an `.xci` header/HFS0."""
    try:
        with file_path.open("rb") as fh:
            head = fh.read(262144)
    except OSError:
        return ()

    found: list[str] = []
    # Check embedded XML `<Id>0x01...</Id>` or `<rights_id>.tik` strings in first 256 KiB
    for m in _HFS0_XML_TID_RE.finditer(head):
        tid = m.group(1).decode("ascii", errors="ignore").upper()
        if tid not in found:
            found.append(tid)
    if found:
        return tuple(found)

    text_ascii = head.decode("ascii", errors="ignore")
    for m in _HFS0_TIK_RE.finditer(text_ascii):
        tid = m.group(1).upper()
        if tid not in found:
            found.append(tid)
    return tuple(found)


def _extract_3ds_title_id(file_path: Path) -> str | None:
    """
    Extract the uppercase 16-hex 3DS Title ID (`00040000XXXXXXXX`) from `.cci`, `.3ds`, or `.cia`
    without needing decryption keys.
    """
    ext = file_path.suffix.lower()
    if ext == ".cia":
        info = inspect_cia_header(file_path)
        if info is not None and info.title_id:
            return info.title_id.upper()
    elif ext in (".cci", ".3ds"):
        try:
            with file_path.open("rb") as fh:
                head = fh.read(0x200)
            if len(head) >= 0x110 and head[0x100:0x104] in (b"NCSD", b"NCCH"):
                tid_int = int.from_bytes(head[0x108:0x110], "little")
                if tid_int > 0:
                    return f"{tid_int:016X}"
        except OSError:
            pass

    m = _CTR_TID_RE.search(file_path.name)
    return m.group(1).upper() if m else None


def scan_owned_games(system_id: str, config: PipelineConfig) -> list[OwnedGame]:
    """
    Scan `library_root/<system_folder>/` and return deduplicated `OwnedGame` entries
    keyed by Base Title ID.
    """
    sys_norm = system_id.strip().lower()
    if sys_norm not in _SUPPORTED_SYSTEMS:
        raise ModSyncError(f"Unsupported Mod Sync system: `{system_id}`.")

    sys_cfg = config.systems.get(sys_norm)
    sys_dir = config.paths.library_root / (sys_cfg.folder if sys_cfg is not None else sys_norm)
    if not sys_dir.is_dir():
        return []

    by_tid: dict[str, OwnedGame] = {}

    def _iter_rom_files(root: Path):
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            name_low = entry.name.lower()
            if name_low in IGNORED_FILENAMES or any(name_low.startswith(p) for p in SYNCTHING_TEMP_PREFIXES):
                continue
            if entry.is_dir():
                if not _is_ignored_dir(entry.name):
                    yield from _iter_rom_files(entry)
            elif entry.is_file():
                yield entry

    if sys_norm == "switch":
        for f in _iter_rom_files(sys_dir):
            if f.suffix.lower() not in SWITCH_PACKAGE_EXTENSIONS:
                continue
            tids = extract_switch_title_ids_from_file(f)
            if not tids and f.suffix.lower() in (".xci", ".xcz"):
                tids = _extract_switch_tids_from_xci_hfs0(f)
            for raw_tid in tids:
                try:
                    family_id, _role = classify_switch_title_id(raw_tid)
                except ValueError:
                    continue
                if family_id not in by_tid:
                    disp = _clean_display_title(f.stem)
                    by_tid[family_id] = OwnedGame(
                        system_id="switch",
                        title_id=family_id,
                        display_name=disp,
                        source_path=f,
                        normalized_title=_normalize_title_key(disp),
                    )
    elif sys_norm == "3ds":
        for f in _iter_rom_files(sys_dir):
            if f.suffix.lower() not in (".cci", ".3ds", ".cia"):
                continue
            tid = _extract_3ds_title_id(f)
            if not tid:
                continue
            if tid not in by_tid:
                disp = _clean_display_title(f.stem)
                by_tid[tid] = OwnedGame(
                    system_id="3ds",
                    title_id=tid,
                    display_name=disp,
                    source_path=f,
                    normalized_title=_normalize_title_key(disp),
                )

    return sorted(by_tid.values(), key=lambda g: g.display_name.lower())


# ------------------------------------------------------------------------------
# ETag-Cached GitHub Tree Indexer
# ------------------------------------------------------------------------------
def _http_get(
    url: str,
    *,
    etag: str | None = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> tuple[int, bytes, str | None]:
    """Perform a GET request returning `(status_code, body_bytes, response_etag)`."""
    headers = {"User-Agent": USER_AGENT}
    if "api.github.com" in url:
        headers["Accept"] = "application/vnd.github+json"
    if etag:
        headers["If-None-Match"] = etag

    req = Request(url, headers=headers)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read(), resp.headers.get("ETag")
    except HTTPError as exc:
        if exc.code == 304:
            return 304, b"", etag
        if exc.code == 403 and "rate limit" in (exc.reason or "").lower():
            raise ModSyncError(
                "GitHub API rate limit reached (60 unauthenticated requests/hour). "
                "Wait a few minutes and try again."
            ) from exc
        if exc.code == 404:
            raise ModSyncError(f"GitHub resource not found (404): {url}") from exc
        raise ModSyncError(f"GitHub HTTP {exc.code} fetching {url}: {exc.reason}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ModSyncError(f"Network error contacting GitHub: {exc}") from exc


def fetch_repo_tree(
    preset: ModRepoPreset,
    cache_dir: Path,
    *,
    http_get: Callable[..., tuple[int, bytes, str | None]] | None = None,
) -> tuple[str, list[RepoModBlob], bool]:
    """
    Fetch all file blobs from `preset` using GitHub's recursive Tree API with `ETag` caching.

    Returns `(resolved_branch, blobs, used_cache)`.
    """
    getter = http_get or _http_get
    cache_dir.mkdir(parents=True, exist_ok=True)
    safe_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{preset.owner}__{preset.repo}")
    cache_file = cache_dir / f"{safe_key}.json"

    cached: dict | None = None
    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cached = None

    branch = preset.branch or (cached.get("branch") if isinstance(cached, dict) else None)
    if not branch:
        meta_url = f"https://api.github.com/repos/{preset.owner}/{preset.repo}"
        _st, meta_raw, _et = getter(meta_url)
        try:
            meta_json = json.loads(meta_raw.decode("utf-8"))
            branch = str(meta_json.get("default_branch") or "main")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ModSyncError(f"Could not parse GitHub metadata for {preset.slug}.") from exc

    cached_etag = (
        str(cached.get("etag"))
        if isinstance(cached, dict) and cached.get("branch") == branch and cached.get("etag")
        else None
    )

    tree_url = f"https://api.github.com/repos/{preset.owner}/{preset.repo}/git/trees/{quote(branch, safe='')}?recursive=1"
    try:
        status, body, new_etag = getter(tree_url, etag=cached_etag)
    except ModSyncError:
        # Graceful offline/rate-limit fallback if we already have a cached index
        if isinstance(cached, dict) and cached.get("branch") == branch and isinstance(cached.get("blobs"), list):
            blobs = [
                RepoModBlob(path=str(b["path"]), sha=str(b["sha"]), size=int(b.get("size", 0)))
                for b in cached["blobs"]
            ]
            return branch, blobs, True
        raise

    if status == 304 and isinstance(cached, dict) and isinstance(cached.get("blobs"), list):
        blobs = [
            RepoModBlob(path=str(b["path"]), sha=str(b["sha"]), size=int(b.get("size", 0)))
            for b in cached["blobs"]
        ]
        return branch, blobs, True

    try:
        tree_json = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModSyncError(f"Invalid GitHub tree JSON for {preset.slug}.") from exc

    raw_tree = tree_json.get("tree", [])
    blobs: list[RepoModBlob] = [
        RepoModBlob(
            path=str(item["path"]),
            sha=str(item["sha"]),
            size=int(item.get("size", 0)),
        )
        for item in raw_tree
        if item.get("type") == "blob" and item.get("path") and item.get("sha")
    ]

    cache_payload = {
        "repo": preset.slug,
        "branch": branch,
        "etag": new_etag,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "blobs": [{"path": b.path, "sha": b.sha, "size": b.size} for b in blobs],
    }
    try:
        tmp_cache = cache_file.with_suffix(".json.tmp")
        tmp_cache.write_text(json.dumps(cache_payload, indent=2), encoding="utf-8")
        os.replace(tmp_cache, cache_file)
    except OSError:
        pass

    return branch, blobs, False


# ------------------------------------------------------------------------------
# TitleID Indexing, Manifest Persistence & Matching
# ------------------------------------------------------------------------------
def _extract_repo_path_title_ids(blob_path: str, system_id: str) -> list[str]:
    """Extract normalized Title IDs embedded anywhere in a GitHub blob path."""
    found: list[str] = []
    if system_id == "switch":
        for m in _SWITCH_TID_RE.finditer(blob_path):
            raw_tid = m.group(1).upper()
            try:
                fam_id, _ = classify_switch_title_id(raw_tid)
            except ValueError:
                continue
            if fam_id not in found:
                found.append(fam_id)
    elif system_id == "3ds":
        for m in _CTR_TID_RE.finditer(blob_path):
            tid = m.group(1).upper()
            if tid not in found:
                found.append(tid)
    return found


def _compute_pack_sha(blobs: list[RepoModBlob]) -> str:
    h = hashlib.sha256()
    for b in sorted(blobs, key=lambda item: item.path):
        h.update(f"{b.path}:{b.sha}\n".encode("utf-8"))
    return h.hexdigest()[:16]


def load_mod_manifest(dest_dir: Path) -> dict:
    """Read `<dest_dir>/volundr-mod-manifest.json` (returning `{}` if absent or invalid)."""
    mf = dest_dir / MANIFEST_FILENAME
    if not mf.is_file():
        return {}
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_mod_manifest(dest_dir: Path, manifest: dict) -> None:
    """Atomically write `<dest_dir>/volundr-mod-manifest.json` using a Syncthing-safe temp name."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    mf = dest_dir / MANIFEST_FILENAME
    tmp = dest_dir / f"~syncthing~{MANIFEST_FILENAME}.tmp"
    try:
        tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, mf)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise ModSyncError(f"Failed saving mod manifest `{mf}`: {exc}") from exc


def _summarize_blobs(blobs: list[RepoModBlob]) -> str:
    if len(blobs) == 1:
        return PurePosixPath(blobs[0].path).name
    archives = [b for b in blobs if PurePosixPath(b.path).suffix.lower() in (".zip", ".rar", ".7z")]
    if len(archives) == len(blobs):
        return f"{len(archives)} mod archives"
    return f"{len(blobs)} mod files"


def match_repo_mods(
    owned_games: list[OwnedGame],
    blobs: list[RepoModBlob],
    preset: ModRepoPreset,
    branch: str,
    dest_dir: Path,
) -> list[MatchedModPack]:
    """Cross-reference owned Title IDs with `blobs` and compute `new` / `update` / `up_to_date` status."""
    grouped: dict[str, list[RepoModBlob]] = {}
    for b in blobs:
        low_path = b.path.lower()
        if low_path.startswith(".github/") or PurePosixPath(b.path).name.lower() in (
            ".gitignore", ".gitattributes", "funding.yml", "license",
        ):
            continue
        tids = _extract_repo_path_title_ids(b.path, preset.system_id)
        for tid in tids:
            grouped.setdefault(tid, []).append(b)

    manifest = load_mod_manifest(dest_dir)
    repo_records = manifest.get(preset.repo_key, {}) if isinstance(manifest.get(preset.repo_key), dict) else {}

    matches: list[MatchedModPack] = []
    for game in owned_games:
        game_blobs = grouped.get(game.title_id)
        if not game_blobs:
            continue
        sorted_blobs = sorted(game_blobs, key=lambda item: item.path)
        pack_sha = _compute_pack_sha(sorted_blobs)
        total_bytes = sum(b.size for b in sorted_blobs)

        prev = repo_records.get(game.title_id)
        installed_path: Path | None = None
        if isinstance(prev, dict):
            rel_target = prev.get("target")
            if isinstance(rel_target, str) and rel_target:
                cand = dest_dir / rel_target
                if cand.exists():
                    installed_path = cand
            if installed_path is not None and prev.get("content_sha") == pack_sha:
                status = "up_to_date"
            elif installed_path is not None:
                status = "update"
            else:
                status = "new"
        else:
            status = "new"

        matches.append(
            MatchedModPack(
                system_id=preset.system_id,
                owned_game=game,
                repo_slug=preset.slug,
                branch=branch,
                blobs=tuple(sorted_blobs),
                content_sha=pack_sha,
                total_bytes=total_bytes,
                status=status,
                pack_summary=_summarize_blobs(sorted_blobs),
                installed_path=installed_path,
            )
        )

    return sorted(matches, key=lambda m: m.owned_game.display_name.lower())


# ------------------------------------------------------------------------------
# Extraction, Eden/Azahar Normalization & Atomic Sync
# ------------------------------------------------------------------------------
def _is_ultrawide_only_name(name: str) -> bool:
    """
    Return True if a mod folder name explicitly targets ultrawide / non-16:9 aspect ratios
    (`21:9`, `32:9`, `20:9`, `16:10`, `Ultrawide`) OR specifies a pixel resolution (`WxH`)
    whose aspect ratio is outside standard 16:9 (e.g. `2580x1080`, `3440x1440`, `1920x804`,
    `1920x1200`), while preserving standard 16:9 resolutions (`1920x1080`, `2560x1440`,
    `3840x2160`, `7680x4320`, `2208x1240`).
    """
    if _ULTRAWIDE_FOLDER_RE.search(name):
        return True
    for m in _RESOLUTION_WH_RE.finditer(name):
        w, h = int(m.group(1)), int(m.group(2))
        if w >= 640 and h >= 360:
            ratio = w / h
            # Standard 16:9 is 1.778 (tolerance 1.68..1.88 keeps 16:9 variants like 2208x1240)
            if ratio >= 1.88 or ratio <= 1.68:
                return True
    return False


def _extract_nested_archives(stage_dir: Path, config: PipelineConfig, *, max_depth: int = 2) -> None:
    """
    Recursively extract nested `.zip`/`.rar`/`.7z` files inside `stage_dir`
    (e.g. `SONIC X SHADOW GENERATIONS` bundling `Shadow Generations.zip` + `Sonic Generations.zip`)
    into subfolders named after each archive stem, removing the intermediate archive file.
    """
    for _depth in range(max_depth):
        nested = sorted(
            p for p in stage_dir.rglob("*")
            if p.is_file() and p.suffix.lower() in (".zip", ".rar", ".7z")
        )
        if not nested:
            break
        for arc_path in nested:
            stem = sanitize_rom_stem(arc_path.stem) or "Mod"
            target_dir = arc_path.parent / stem
            if target_dir.exists():
                target_dir = arc_path.parent / f"{stem}_extracted"
            if arc_path.suffix.lower() == ".zip":
                _safe_extract_zip(arc_path, target_dir)
            else:
                insp = inspect_archive(arc_path, config)
                extract_archive_to_staging(insp, config, target_dir=target_dir)
            _strip_single_wrapper_dir(target_dir)
            arc_path.unlink(missing_ok=True)


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    """Validate every Zip entry against Zip-Slip and extract cleanly into `dest_dir`."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        entries = tuple(
            ArchiveEntry(
                path=info.filename.replace("\\", "/"),
                size=info.file_size,
                is_dir=info.is_dir(),
            )
            for info in zf.infolist()
            if info.filename.strip("/")
        )
        validate_safe_entries(entries, dest_dir)
        for info in zf.infolist():
            norm = info.filename.replace("\\", "/").strip("/")
            if not norm:
                continue
            parts = tuple(
                re.sub(r'[<>:"|?*]', "_", p).rstrip(" .") or "_"
                for p in PurePosixPath(norm).parts
            )
            out_path = dest_dir / Path(*parts)
            if info.is_dir():
                out_path.mkdir(parents=True, exist_ok=True)
            else:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as fin, out_path.open("wb") as fout:
                    shutil.copyfileobj(fin, fout, length=1024 * 1024)


def _strip_single_wrapper_dir(directory: Path) -> None:
    """
    If `directory` contains only a single subdirectory (e.g. `ModName/ModName/exefs/`),
    unless that single directory IS `exefs`/`romfs`/`cheats`/`atmosphere`, flatten one level.
    """
    keep_names = {"exefs", "romfs", "cheats", "atmosphere", "exefs_patches", "contents"}
    while True:
        children = [p for p in directory.iterdir() if p.name.lower() != "__macosx"]
        if len(children) != 1 or not children[0].is_dir():
            break
        only = children[0]
        if only.name.lower() in keep_names:
            break
        # Move grandchildren up one level via temporary rename to avoid name collisions
        tmp_move = directory / f"__flatten_{only.name}__"
        only.rename(tmp_move)
        for item in tmp_move.iterdir():
            shutil.move(str(item), str(directory / item.name))
        shutil.rmtree(tmp_move, ignore_errors=True)


def _normalize_switch_exefs_layout(game_stage_dir: Path) -> None:
    """
    Ensure loose `.pchtxt` files inside a mod folder sit under `<Mod>/exefs/*.pchtxt`
    so Eden / Yuzu / Ryujinx recognize them immediately.
    """
    for pch in list(game_stage_dir.rglob("*.pchtxt")):
        if not pch.is_file():
            continue
        if pch.parent.name.lower() == "exefs":
            continue
        exefs_dir = pch.parent / "exefs"
        exefs_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(pch), str(exefs_dir / pch.name))


def _prune_ultrawide_subfolders(game_stage_dir: Path) -> list[str]:
    """Recursively remove ultrawide / non-16:9 mod directories inside `game_stage_dir`."""
    removed: list[str] = []
    # Walk deepest-first so nested game packs (e.g. Sonic x Shadow Generations) are pruned cleanly
    all_dirs = sorted(
        (p for p in game_stage_dir.rglob("*") if p.is_dir()),
        key=lambda p: len(p.parts),
        reverse=True,
    )
    for folder in all_dirs:
        if not folder.exists():
            continue
        if folder.name.lower() in ("exefs", "romfs", "cheats", "atmosphere", "contents"):
            continue
        if _is_ultrawide_only_name(folder.name):
            shutil.rmtree(folder, ignore_errors=True)
            removed.append(folder.name)
    return removed


def _relative_mod_path_after_tid(blob_path: str, title_id: str) -> PurePosixPath:
    """Strip repo path segments up to and including the segment containing `title_id`."""
    parts = PurePosixPath(blob_path).parts
    tid_low = title_id.lower()
    for idx, part in enumerate(parts):
        if tid_low in part.lower():
            tail = parts[idx + 1 :]
            if tail:
                return PurePosixPath(*tail)
            return PurePosixPath(parts[-1])
    return PurePosixPath(parts[-1])


def _stage_single_game_mods(
    match: MatchedModPack,
    job_dir: Path,
    config: PipelineConfig,
    *,
    layout: str,
    skip_ultrawide: bool,
    http_get: Callable[..., tuple[int, bytes, str | None]],
    log: Callable[[str], None],
) -> tuple[Path | None, str]:
    """
    Download, extract, and normalize all blobs for `match` inside `job_dir`.

    Returns `(staged_path_or_none, destination_relative_name)`:
      - For directory installs: `(staged_dir, "<Game> [<TID>]")` or `(staged_dir, "<TID>")`
      - For 3DS direct cheat installs: `(staged_file, "cheats/<TID>.txt")`
      - Returns `(None, "")` if `skip_ultrawide` filtered out every mod in the pack.
    """
    game = match.owned_game
    owner, repo = match.repo_slug.split("/", 1)
    dl_dir = job_dir / f"dl_{game.title_id}"
    stage_dir = job_dir / f"stage_{game.title_id}"
    dl_dir.mkdir(parents=True, exist_ok=True)
    stage_dir.mkdir(parents=True, exist_ok=True)

    # Special fast-path: 3DS single cheat `.txt` in `titleid` (direct Azahar/Citra `cheats/`) layout
    is_3ds_cheat_only = (
        match.system_id == "3ds"
        and len(match.blobs) == 1
        and PurePosixPath(match.blobs[0].path).suffix.lower() == ".txt"
    )

    for blob in match.blobs:
        raw_url = (
            f"https://raw.githubusercontent.com/{owner}/{repo}/"
            f"{quote(match.branch, safe='')}/{quote(blob.path, safe='/')}"
        )
        _st, payload, _et = http_get(raw_url)
        b_name = PurePosixPath(blob.path).name
        b_ext = PurePosixPath(blob.path).suffix.lower()

        if is_3ds_cheat_only and layout == "titleid":
            out_txt = stage_dir / f"{game.title_id}.txt"
            out_txt.write_bytes(payload)
            return out_txt, f"cheats/{game.title_id}.txt"

        if b_ext in (".zip", ".rar", ".7z"):
            dl_arc = dl_dir / re.sub(r'[<>:"|?*]', "_", b_name)
            dl_arc.write_bytes(payload)

            # Multi-mod root game pack (e.g. `Game [TID][mods].zip`) extracts directly into stage_dir;
            # per-mod nested archives (e.g. `Game/[TID]/1.0.0/60fps.rar`) extract into their own subfolder.
            rel_after = _relative_mod_path_after_tid(blob.path, game.title_id)
            is_root_game_pack = len(match.blobs) == 1 and len(rel_after.parts) == 1
            if is_root_game_pack:
                extract_target = stage_dir
            else:
                ver_prefix = " - ".join(rel_after.parts[:-1])
                mod_folder = sanitize_rom_stem(f"{ver_prefix} - {PurePosixPath(b_name).stem}" if ver_prefix else PurePosixPath(b_name).stem)
                extract_target = stage_dir / (mod_folder or "Mod")

            if b_ext == ".zip":
                _safe_extract_zip(dl_arc, extract_target)
            else:
                insp = inspect_archive(dl_arc, config)
                extract_archive_to_staging(insp, config, target_dir=extract_target)

            if not is_root_game_pack:
                _strip_single_wrapper_dir(extract_target)
        else:
            rel_after = _relative_mod_path_after_tid(blob.path, game.title_id)
            # Switch root cheat `.txt` (`ChanseyIsTheBest`: `titles/<TID>/GAME.txt`) -> `cheats/<GAME>.txt`
            if (
                match.system_id == "switch"
                and len(rel_after.parts) == 1
                and b_ext == ".txt"
                and b_name.lower() not in ("readme.txt", "mod info.txt", "info.txt")
            ):
                rel_after = PurePosixPath("cheats") / rel_after.name

            safe_parts = tuple(
                re.sub(r'[<>:"|?*]', "_", p).rstrip(" .") or "_"
                for p in rel_after.parts
            )
            out_file = stage_dir / Path(*safe_parts)
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_bytes(payload)

    # Extract any nested archives inside community multi-game packs (e.g. Sonic x Shadow Generations)
    _extract_nested_archives(stage_dir, config)

    # Remove macOS junk if present inside community archives
    for macosx_dir in list(stage_dir.rglob("__MACOSX")):
        if macosx_dir.is_dir():
            shutil.rmtree(macosx_dir, ignore_errors=True)

    if match.system_id == "switch":
        _normalize_switch_exefs_layout(stage_dir)
        if skip_ultrawide:
            pruned = _prune_ultrawide_subfolders(stage_dir)
            if pruned:
                log(f"  Skipped {len(pruned)} ultrawide subfolder(s) for `{game.display_name}`")

    # Verify at least one meaningful mod file/folder remains
    remaining_files = [
        p for p in stage_dir.rglob("*")
        if p.is_file() and p.name.lower() not in ("mod info.txt", "readme.md", "readme.txt", ".ds_store")
    ]
    if not remaining_files:
        return None, ""

    if layout == "titleid":
        folder_name = game.title_id
    else:
        folder_name = f"{sanitize_rom_stem(game.display_name)} [{game.title_id}]"

    return stage_dir, folder_name


def sync_selected_mods(
    matches: list[MatchedModPack],
    preset: ModRepoPreset,
    dest_dir: Path,
    config: PipelineConfig,
    *,
    layout: str = "readable",
    skip_ultrawide: bool = False,
    http_get: Callable[..., tuple[int, bytes, str | None]] | None = None,
    on_log: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> ModSyncResult:
    """
    Download, extract, normalize, and atomically commit each `MatchedModPack` into `dest_dir`,
    updating `volundr-mod-manifest.json` after each successful game.
    """
    getter = http_get or _http_get
    log = on_log or (lambda _m: None)
    dest_root = dest_dir.expanduser().resolve()
    dest_root.mkdir(parents=True, exist_ok=True)

    manifest = load_mod_manifest(dest_root)
    repo_records = manifest.setdefault(preset.repo_key, {})
    if not isinstance(repo_records, dict):
        repo_records = {}
        manifest[preset.repo_key] = repo_records

    synced: list[str] = []
    skipped: list[str] = []
    failed: list[tuple[str, str]] = []
    total = len(matches)

    with StagingJobDir(config) as job_dir:
        job_dir.mkdir(parents=True, exist_ok=True)
        for idx, match in enumerate(matches, start=1):
            game_label = f"{match.owned_game.display_name} [{match.owned_game.title_id}]"
            if on_progress:
                on_progress(idx - 1, total)
            log(f"[{idx}/{total}] Syncing `{game_label}` ({match.pack_summary})...")
            try:
                staged, target_rel = _stage_single_game_mods(
                    match,
                    job_dir,
                    config,
                    layout=layout,
                    skip_ultrawide=skip_ultrawide,
                    http_get=getter,
                    log=log,
                )
                if staged is None:
                    log(f"  Skipped `{game_label}` (no non-ultrawide mods remaining after filter)")
                    skipped.append(game_label)
                    continue

                if staged.is_dir():
                    final_path = atomic_copy_directory_to_destination(staged, dest_root, dest_name=target_rel)
                else:
                    target_file_rel = Path(target_rel)
                    final_path = atomic_copy_to_destination(
                        staged,
                        dest_root / target_file_rel.parent,
                        dest_name=target_file_rel.name,
                    )

                repo_records[match.owned_game.title_id] = {
                    "game": match.owned_game.display_name,
                    "content_sha": match.content_sha,
                    "target": target_rel,
                    "layout": layout,
                    "skip_ultrawide": skip_ultrawide,
                    "synced_at": datetime.now(timezone.utc).isoformat(),
                }
                save_mod_manifest(dest_root, manifest)
                synced.append(game_label)
                log(f"  ✔ Installed -> `{final_path}`")
            except (ModSyncError, ArchiveError, OSError, Exception) as exc:
                failed.append((game_label, str(exc)))
                log(f"  ✖ Failed `{game_label}`: {exc}")

    if on_progress:
        on_progress(total, total)

    return ModSyncResult(
        synced_games=tuple(synced),
        skipped_games=tuple(skipped),
        failed_games=tuple(failed),
        destination_dir=dest_root,
    )
