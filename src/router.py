"""Syncthing-safe atomic NAS routing, POSIX .m3u generation, quarantine, and job orchestration."""

from __future__ import annotations

import ctypes
from dataclasses import replace as dataclass_replace
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import uuid

from src.archive_handler import (
    StagingJobDir,
    check_staging_space,
    classify_multipart_archive,
    extract_archive_to_staging,
    extract_header_preview_to_staging,
    inspect_archive,
    is_archive,
    is_secondary_multipart_volume,
    strip_archive_suffixes,
)
from src.config_loader import ensure_local_directories, try_mount_smb_if_needed
from src.constants import (
    IGNORED_SIDECAR_EXTENSIONS,
    SINGLE_STREAM_ARCHIVE_EXTENSIONS,
    is_ignored_metadata_file,
    is_ignored_sidecar_file,
    is_syncthing_temp as _is_syncthing_temp,
    resolve_bucket_platform_hint,
    resolve_platform_hint_for_path,
)
from src.converter import (
    Switch2Strategy,
    build_dry_run_artifact,
    convert_identified_item,
    effective_rom_stem,
    merge_psx_multidisc_pbp,
    strip_switch_updates_from_donor,
)
from src.identifier import (
    COMPRESSED_SWITCH_EXTENSIONS,
    SWITCH_EXTENSIONS,
    TruncatedPreviewError,
    UNAMBIGUOUS_EXTENSION_MAP,
    _STAGING_DIR_NAME_RE,
    _find_pkg_license_companions,
    _sanitize_wiiu_title,
    extract_folder_disc_number,
    find_cue_sidecar_companions,
    find_structured_game_roots,
    find_wbfs_split_companions,
    identify_directory,
    identify_single_file,
    parse_ccd_companions,
    parse_cue_tracks,
    parse_disc_token_only,
    parse_gdi_tracks,
    parse_mds_companions,
    parse_multidisc_info,
    sanitize_rom_stem,
)
from src.models import (
    ArchiveInspection,
    ArchivePolicy,
    ConversionArtifact,
    DetectionMethod,
    IdentificationResult,
    MissingKeyRequirement,
    PipelineConfig,
    PostProcessAction,
    RoutingOutcome,
    SwitchDowngradePrompt,
)
from src.ctr_decrypt import (
    _resolve_seeddb_path,
    can_convert_cia_game_to_cci,
    can_decrypt_3ds,
    inspect_cia_header,
)
from src.keys_manager import (
    KEY_KIND_CTR_KEYS,
    KEY_KIND_CTR_SEEDDB,
    KEY_KIND_PS3_DKEY,
    KEY_KIND_PSVITA_TSV,
    KEY_KIND_SWITCH,
    import_key_files,
    is_recognized_key_or_tsv_drop,
)
from src.nup_format import (
    NUP_KIND_BASE,
    NupError,
    inspect_main_npdm,
    inspect_nup_file,
    inspect_plaintext_nsp,
)
from src.ps3_decrypt import find_ps3_dkey
from src.switch_bundler import (
    SwitchContentRole,
    _extract_switch_tids_with_source,
    _nup_kind_to_role,
    classify_switch_title_id,
    extract_switch_title_ids_from_file,
    find_nas_switch_family_files,
    group_candidates_with_switch_families,
    has_explicit_addon_only_tag,
    has_explicit_base_tag,
    is_redundant_switch_update,
    is_switch2_title_id,
    probe_switch_source,
    switch_package_sort_key,
)
from src.xdvdfs import inspect_xdvdfs_xex_info, inspect_xex_file


class RoutingError(RuntimeError):
    """Raised when NAS destination transfer, verification, or atomic rename fails."""


M3U_CAPABLE_SYSTEMS: frozenset[str] = frozenset({
    "psx", "ps2", "gc", "wii", "saturn", "dreamcast", "segacd", "pcenginecd",
    "neogeocd", "3do", "cdi",
})

DISC_IMAGE_EXTS_FOR_M3U: frozenset[str] = frozenset({
    ".chd", ".rvz", ".iso", ".cue", ".gdi", ".ciso", ".gcz", ".pbp", ".cdi",
})

COPY_BUFFER_BYTES = 1024 * 1024  # 1 MiB chunks for optimal SMB/LAN throughput


def _clear_windows_hidden_attribute(file_path: Path) -> None:
    """
    Ensure `FILE_ATTRIBUTE_HIDDEN` (`0x02`) is cleared on Windows / Samba SMB shares.

    Linux Samba servers with `hide dot files = yes` + `store dos attributes = yes` stamp
    `FILE_ATTRIBUTE_HIDDEN` into `user.DOSATTRIB` if a file ever starts with `.`, and
    preserve that xattr across `os.replace()`. Using `~syncthing~*.tmp` avoids dotfiles
    entirely, and this call guarantees the final file is never marked hidden.
    """
    if sys.platform != "win32":
        return
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_attrs = kernel32.GetFileAttributesW
        get_attrs.argtypes = [wintypes.LPCWSTR]
        get_attrs.restype = wintypes.DWORD

        set_attrs = kernel32.SetFileAttributesW
        set_attrs.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
        set_attrs.restype = wintypes.BOOL

        attrs = get_attrs(str(file_path))
        invalid_attrs = 0xFFFFFFFF
        hidden_bit = 0x02
        normal_bit = 0x80
        if attrs != invalid_attrs and (attrs & hidden_bit):
            new_attrs = (attrs & ~hidden_bit) or normal_bit
            set_attrs(str(file_path), new_attrs)
    except Exception:
        pass


def atomic_copy_to_destination(
    src_file: Path,
    dest_dir: Path,
    dest_name: str | None = None,
    *,
    overwrite_policy: str = "allow",
    product_serial: str | None = None,
    from_generic_stem: bool = False,
    allow_empty: bool = False,
) -> Path:
    """
    Two-stage Syncthing-safe cross-filesystem commit:
      1. Stream bytes to `<dest_dir>/~syncthing~<dest_name>.tmp` (natively ignored by
         Syncthing on all OSes without triggering Samba dotfile `Hidden` attributes).
      2. Verify destination byte count matches `src_file` and is > 0 (unless `allow_empty=True`
         for quarantine transfers).
      3. Perform same-volume `os.replace()` -> `<dest_dir>/<dest_name>` for instant reveal.

    Overwrite Guard: If `final_path` already exists on the NAS with a different byte size,
    `overwrite_policy != "upgrade"`, and `from_generic_stem` is True, disambiguate using
    `product_serial` (`Game [SLUS-00594].chd`) or numeric suffix rather than clobbering.
    """
    if not src_file.is_file():
        raise RoutingError(f"Source file for routing does not exist: {src_file}")

    expected_size = src_file.stat().st_size
    if expected_size <= 0 and not allow_empty:
        raise RoutingError(f"Refusing to route 0-byte file: {src_file.name}")

    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RoutingError(f"Cannot create/access destination directory `{dest_dir}`: {exc}") from exc

    final_name = dest_name or src_file.name
    final_path = dest_dir / final_name

    if overwrite_policy != "upgrade" and from_generic_stem and final_path.is_file():
        try:
            existing_size = final_path.stat().st_size
        except OSError:
            existing_size = -1
        if existing_size != expected_size:
            if product_serial and product_serial.lower() not in final_path.stem.lower():
                serial_cand = f"{final_path.stem} [{product_serial}]{final_path.suffix}"
                serial_path = dest_dir / serial_cand
                if serial_path.is_file():
                    try:
                        ser_sz = serial_path.stat().st_size
                    except OSError:
                        ser_sz = -1
                    final_name = serial_cand if ser_sz == expected_size else _collision_safe_name(dest_dir, serial_cand)
                else:
                    final_name = serial_cand
            else:
                final_name = _collision_safe_name(dest_dir, final_name)
            final_path = dest_dir / final_name

    tmp_path = dest_dir / f"~syncthing~{final_name}.tmp"

    try:
        with src_file.open("rb") as fsrc, tmp_path.open("wb") as fdst:
            shutil.copyfileobj(fsrc, fdst, length=COPY_BUFFER_BYTES)
            fdst.flush()
            try:
                os.fsync(fdst.fileno())
            except OSError:
                # Some SMB/GVFS FUSE implementations do not support explicit fsync
                pass

        # Best-effort metadata preservation (ignored on Linux GVFS SMB where chmod/utime may fail)
        try:
            shutil.copystat(src_file, tmp_path)
        except OSError:
            pass

        actual_size = tmp_path.stat().st_size
        if actual_size != expected_size or (actual_size <= 0 and not allow_empty):
            raise RoutingError(
                f"Size mismatch after network copy for `{final_name}`: "
                f"expected {expected_size} B, got {actual_size} B."
            )

        os.replace(tmp_path, final_path)
        _clear_windows_hidden_attribute(final_path)
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        if isinstance(exc, RoutingError):
            raise
        raise RoutingError(f"Atomic transfer failed for `{final_name}` -> `{dest_dir}`: {exc}") from exc

    return final_path


def atomic_copy_directory_to_destination(
    src_dir: Path,
    dest_dir: Path,
    dest_name: str | None = None,
) -> Path:
    """
    Atomically copy a structured ROM folder (e.g. Wii U Loadiine `{code, content, meta}`)
    to `dest_dir` via a `~syncthing~*.tmp` folder so Syncthing never syncs partial trees.
    """
    if not src_dir.is_dir():
        raise RoutingError(f"Source directory not found: {src_dir}")

    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RoutingError(f"Cannot create/access destination directory `{dest_dir}`: {exc}") from exc

    final_name = dest_name or src_dir.name
    final_dir = dest_dir / final_name
    tmp_dir = dest_dir / f"~syncthing~{final_name}.tmp"
    backup_dir: Path | None = None

    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)

    try:
        tmp_dir.mkdir(parents=True, exist_ok=True)
        for src_file in sorted(p for p in src_dir.rglob("*") if p.is_file()):
            rel = src_file.relative_to(src_dir)
            dst_file = tmp_dir / rel
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            expected_size = src_file.stat().st_size
            with src_file.open("rb") as fsrc, dst_file.open("wb") as fdst:
                shutil.copyfileobj(fsrc, fdst, length=COPY_BUFFER_BYTES)
                fdst.flush()
            if dst_file.stat().st_size != expected_size:
                raise RoutingError(f"Size mismatch after network copy for `{rel}` inside `{final_name}`.")
            _clear_windows_hidden_attribute(dst_file)

        if final_dir.exists():
            backup_dir = dest_dir / f"~syncthing~old_{uuid.uuid4().hex[:8]}.tmp"
            os.replace(final_dir, backup_dir)
        os.replace(tmp_dir, final_dir)
        _clear_windows_hidden_attribute(final_dir)
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        if backup_dir is not None and backup_dir.exists() and not final_dir.exists():
            try:
                os.replace(backup_dir, final_dir)
            except OSError:
                pass
        if isinstance(exc, RoutingError):
            raise
        raise RoutingError(f"Atomic directory transfer failed for `{final_name}` -> `{dest_dir}`: {exc}") from exc

    return final_dir


def update_m3u_playlist(
    system_dir: Path,
    multidisc_subdir: str,
    base_title: str,
) -> Path:
    """
    Idempotently generate/update `<system_dir>/<base_title>.m3u` using strictly
    POSIX forward-slash relative paths so Android emulators resolve discs cleanly.
    """
    candidates: list[tuple[int, str, str]] = []  # (disc_num, sort_name, posix_rel_path)

    # 1. Scan `_discs/` subfolder (primary home for multi-disc files)
    if multidisc_subdir:
        sub_path = system_dir / multidisc_subdir
        if sub_path.is_dir():
            for f in sub_path.iterdir():
                if not f.is_file() or _is_syncthing_temp(f.name):
                    continue
                if f.suffix.lower() not in DISC_IMAGE_EXTS_FOR_M3U:
                    continue
                parsed = parse_multidisc_info(f.stem)
                if parsed and parsed[0].lower() == base_title.lower():
                    rel_posix = str(PurePosixPath(multidisc_subdir) / f.name)
                    candidates.append((parsed[1], f.name.lower(), rel_posix))

    # 2. Also scan top-level `system_dir` in case an earlier disc was placed there manually
    if system_dir.is_dir():
        for f in system_dir.iterdir():
            if not f.is_file() or _is_syncthing_temp(f.name):
                continue
            if f.suffix.lower() not in DISC_IMAGE_EXTS_FOR_M3U:
                continue
            parsed = parse_multidisc_info(f.stem)
            if parsed and parsed[0].lower() == base_title.lower():
                candidates.append((parsed[1], f.name.lower(), f.name))

    candidates.sort(key=lambda item: (item[0], item[1]))
    playlist_lines = [item[2] for item in candidates]
    content = ("\n".join(playlist_lines) + "\n").encode("utf-8")

    m3u_name = f"{base_title}.m3u"
    m3u_final = system_dir / m3u_name
    m3u_tmp = system_dir / f"~syncthing~{m3u_name}.tmp"

    try:
        m3u_tmp.write_bytes(content)
        os.replace(m3u_tmp, m3u_final)
        _clear_windows_hidden_attribute(m3u_final)
    except OSError as exc:
        m3u_tmp.unlink(missing_ok=True)
        raise RoutingError(f"Failed writing `.m3u` playlist `{m3u_final}`: {exc}") from exc

    return m3u_final


_CIA_FOLDER_GUIDE = """\
WHAT IS THIS FOLDER? (3ds/_cia_install)
========================================
Files in this folder are NOT bad dumps!

A 3DS `.cia` file lands here for one of two reasons:
  1. It is a 3DS Game Update or DLC (these must be installed inside Azahar
     via File -> Install CIA — they are not launched directly).
  2. It is a 3DS eShop Base Game `.cia` that could not be converted to `.cci`
     yet because 3DS keys (`aes_keys.txt` or `boot9.bin`) — or `seeddb.bin` for
     newer (9.6+) eShop games — were not found in Völundr's `tools/3ds/` folder.

What to do:
  - Option A (Play as `.cci` automatically): Open Völundr -> Tools & Keys ->
    Import Keys & .tsv... (or drop your keys right into `drop/`), then drop the
    `.cia` file into `drop/` again to convert it into a standalone `.cci`.
  - Option B (Install directly): Open Azahar -> File -> Install CIA and pick
    this `.cia` file.
"""

_VITA_ADDONS_GUIDE = """\
WHAT IS THIS FOLDER? (psvita/_updates_dlc)
==========================================
Files in this folder are NOT bad dumps!

This folder holds PlayStation Vita Game Updates, DLC packages, and license
sidecars (`work.bin` / `.zrif`) so they stay separate from your main Vita game
list.

What to do:
  - Install your main Vita game `.zip` inside Vita3K first (File -> Install .zip),
    then install any Update/DLC `.zip` files from this folder inside Vita3K.
  - If you see a raw `.pkg` file here without a `.zip`, import `PSV_GAMES.tsv` /
    `PSV_UPDATES.tsv` / `PSV_DLCS.tsv` in Völundr -> Tools & Keys -> Import Keys
    & .tsv... (or drop them into `drop/`).
"""

_PS3_ENCRYPTED_GUIDE = """\
WHAT IS THIS FOLDER? (ps3/_encrypted)
=====================================
Files in this folder are NOT bad dumps!

This folder holds encrypted PlayStation 3 Redump `.iso` disc images that could
not be decrypted yet because no matching 16-byte (32-hex-char) `.dkey` disc key
was found.

What to do:
  1. Obtain the matching `.dkey` file for your disc (named `<Game Title>.dkey`
     or `<DiscSerial>.dkey`, e.g. `BLUS30123.dkey`).
  2. Drop the `.dkey` file into Völundr's `drop/` folder or import it under
     Tools & Keys -> Import Keys & .tsv... (it will be saved in `tools/ps3/dkeys/`).
  3. Move the `.iso` back into `drop/` (or drop the `.iso` and `.dkey` together)
     so Völundr can decrypt it into an emulator-ready image.
"""


def _ensure_folder_guide(folder_path: Path, content: str) -> None:
    """Atomically write `WHAT IS THIS FOLDER.txt` inside `folder_path` if absent."""
    guide_file = folder_path / "WHAT IS THIS FOLDER.txt"
    if guide_file.exists():
        return
    try:
        folder_path.mkdir(parents=True, exist_ok=True)
        tmp_file = folder_path / "~syncthing~WHAT IS THIS FOLDER.txt.tmp"
        tmp_file.write_text(content, encoding="utf-8")
        os.replace(tmp_file, guide_file)
        _clear_windows_hidden_attribute(guide_file)
    except OSError:
        pass


def _derive_user_notices(
    routed_files: list[Path],
    config: PipelineConfig,
) -> tuple[tuple[str, ...], bool]:
    """Build plain-English next-step tips & `action_required` flag for routed outputs."""
    notices: list[str] = []
    action_required = False

    def _add(msg: str, *, needs_action: bool = False) -> None:
        nonlocal action_required
        if needs_action:
            action_required = True
        if msg not in notices:
            notices.append(msg)

    cia_sub = (config.conversion.cia_subdir or "").lower()
    vita_sub = (config.conversion.vita_addons_subdir or "").lower()
    sw_folder = config.systems["switch"].folder.lower() if "switch" in config.systems else "switch"
    vita_folder = config.systems["psvita"].folder.lower() if "psvita" in config.systems else "psvita"
    ctr_folder = config.systems["3ds"].folder.lower() if "3ds" in config.systems else "3ds"
    ps3_folder = config.systems["ps3"].folder.lower() if "ps3" in config.systems else "ps3"

    for rf in routed_files:
        ext = rf.suffix.lower()
        parts_low = [p.lower() for p in rf.parts]
        parent_low = rf.parent.name.lower()

        # 1. 3DS `.cia` routed to `_cia_install/`
        if ext == ".cia" and ctr_folder in parts_low and (not cia_sub or parent_low == cia_sub):
            cia_info = inspect_cia_header(rf) if rf.is_file() else None
            if cia_info is not None and cia_info.category in ("game", "demo"):
                can_conv, conv_reason = can_convert_cia_game_to_cci(rf, config)
                if not can_conv:
                    if config.binaries.ctr_keys is None:
                        _add(
                            "Not a bad dump! Couldn't convert 3DS eShop game to .cci because 3DS keys "
                            "(aes_keys.txt / boot9.bin) aren't imported yet. Open Tools & Keys -> "
                            "Import Keys & .tsv... (or drop them into drop/), or install this .cia inside Azahar.",
                            needs_action=True,
                        )
                    elif "pyctr" in conv_reason.lower() or "pycryptodome" in conv_reason.lower():
                        _add(
                            f"Not a bad dump! Couldn't convert 3DS eShop game to .cci ({conv_reason}). "
                            "Re-run Settings -> Run Setup Wizard (check Python Dependencies), "
                            "or install this .cia inside Azahar.",
                            needs_action=True,
                        )
                    else:
                        _add(
                            f"Not a bad dump! Couldn't convert this encrypted 3DS eShop .cia to .cci ({conv_reason}). "
                            "Import boot9.bin (or a complete aes_keys.txt with slot0x3DKeyX) in Tools & Keys -> "
                            "Import Keys & .tsv..., or install this .cia inside Azahar.",
                            needs_action=True,
                        )
                elif _resolve_seeddb_path(config) is None:
                    _add(
                        "Not a bad dump! This newer 3DS eShop game needs seeddb.bin to convert to .cci. "
                        "Import seeddb.bin in Tools & Keys -> Import Keys & .tsv... (or drop it into drop/), "
                        "or install this .cia inside Azahar.",
                        needs_action=True,
                    )
                else:
                    _add(
                        f"Not a bad dump! Your seeddb.bin doesn't contain a seed for this 3DS eShop game "
                        f"[{cia_info.title_id}]. Update seeddb.bin in Tools & Keys -> Import Keys & .tsv..., "
                        "or install this .cia directly inside Azahar.",
                        needs_action=True,
                    )
            else:
                _add("3DS Update/DLC saved to _cia_install/ — install inside Azahar (File -> Install CIA).")

        # 2. Switch ROM routed while `prod.keys` is missing
        if sw_folder in parts_low and ext in (".nsp", ".xci", ".nsz", ".xcz") and config.binaries.squirrel_keys is None:
            _add(
                "Tip: Import prod.keys in Tools & Keys -> Import Keys & .tsv... (or drop it into drop/) "
                "and drop Switch Base + Update + DLC together to merge into one .xci."
            )

        # 3. PS Vita `.pkg` missing license / pkg2zip OR Vita `.zip` ready to install in Vita3K
        if vita_folder in parts_low:
            if ext == ".pkg":
                _add(
                    "PS Vita .pkg couldn't convert to a Vita3K .zip (needs work.bin or PSV_GAMES.tsv / "
                    "PSV_UPDATES.tsv / PSV_DLCS.tsv, plus pkg2zip). Import your PSV_*.tsv files in "
                    "Tools & Keys -> Import Keys & .tsv... (or drop them into drop/).",
                    needs_action=True,
                )
            elif ext == ".zip" and (not vita_sub or parent_low != vita_sub):
                _add(
                    "Vita3K reminder: Install the .zip once inside Vita3K (File -> Install .zip); "
                    "the .dpt shortcut lets Cocoon FE launch it afterward."
                )
            elif ext == ".zip" and vita_sub and parent_low == vita_sub:
                _add(
                    "Vita3K Update/DLC saved to _updates_dlc/ — install inside Vita3K "
                    "(File -> Install .zip) after installing the base game .zip."
                )

        # 4. Encrypted PlayStation 3 Redump `.iso` routed to `ps3/_encrypted/`
        if ps3_folder in parts_low and ext == ".iso" and parent_low == "_encrypted":
            _add(
                "Not a bad dump! Encrypted PlayStation 3 Redump ISO saved to ps3/_encrypted/ "
                "because no matching .dkey disc key was found. Drop the matching <Serial>.dkey "
                "(or <Game>.dkey) into drop/ or Tools & Keys -> Import Keys & .tsv..., then re-drop the ISO.",
                needs_action=True,
            )

    return tuple(notices), action_required


def route_converted_artifact(
    artifact: ConversionArtifact,
    library_root: Path,
    config: PipelineConfig,
    dry_run: bool = False,
    *,
    overwrite_policy: str = "allow",
) -> tuple[list[Path], list[Path]]:
    """
    Route all output files of a `ConversionArtifact` into `library_root/<system_folder>`
    and generate/update `.m3u` playlists when applicable.

    Returns `(routed_file_paths, m3u_playlist_paths)`.
    """
    sys_cfg = config.systems[artifact.system_id]
    system_dir = library_root / sys_cfg.folder
    routed: list[Path] = []
    playlists: list[Path] = []

    def _copy_file(src_f: Path, dst_dir: Path, dst_name: str) -> Path:
        return atomic_copy_to_destination(
            src_f,
            dst_dir,
            dest_name=dst_name,
            overwrite_policy=overwrite_policy,
            product_serial=artifact.product_serial,
            from_generic_stem=artifact.from_generic_stem,
        )

    for out_idx, out_file in enumerate(artifact.output_files):
        if out_file.is_dir() or (artifact.is_directory and out_file.suffix.lower() != ".dpt"):
            clean_dir_name = sanitize_rom_stem(out_file.name)
            if artifact.system_id == "psvita" and artifact.is_vita_addon and config.conversion.vita_addons_subdir:
                dir_target = system_dir / config.conversion.vita_addons_subdir
            elif artifact.system_id == "xbox360" and artifact.is_xbox360_addon:
                dir_target = system_dir / "_updates_dlc"
            else:
                dir_target = system_dir
            if dry_run:
                routed.append(dir_target / clean_dir_name)
            else:
                routed.append(atomic_copy_directory_to_destination(out_file, dir_target, dest_name=clean_dir_name))
            continue

        if (
            not artifact.converted
            and out_idx == 0
            and sys_cfg.archive_policy != ArchivePolicy.PASSTHROUGH
            and artifact.canonical_stem
            and out_file.suffix.lower() not in (".sbi", ".dpt", ".zrif")
        ):
            clean_stem = artifact.canonical_stem
            out_suffix = out_file.suffix.lower() if out_file.suffix.isupper() else out_file.suffix
        elif sys_cfg.archive_policy == ArchivePolicy.PASSTHROUGH:
            clean_stem = artifact.canonical_stem or sanitize_rom_stem(out_file.stem)
            out_suffix = out_file.suffix.lower() if out_file.suffix.isupper() else out_file.suffix
        else:
            clean_stem = sanitize_rom_stem(out_file.stem)
            out_suffix = out_file.suffix
        clean_name = f"{clean_stem}{out_suffix}"

        # 1a. Install-only 3DS `.cia` updates/DLC -> `3ds/_cia_install/`
        if artifact.system_id == "3ds" and artifact.is_installable_cia and config.conversion.cia_subdir:
            target_dir = system_dir / config.conversion.cia_subdir
            if dry_run:
                routed.append(target_dir / clean_name)
            else:
                routed.append(_copy_file(out_file, target_dir, clean_name))
                _ensure_folder_guide(target_dir, _CIA_FOLDER_GUIDE)
            continue

        # 1a2. Encrypted PS3 Redump `.iso` without `.dkey` -> `ps3/_encrypted/`
        if artifact.system_id == "ps3" and artifact.is_ps3_encrypted:
            target_dir = system_dir / "_encrypted"
            if dry_run:
                routed.append(target_dir / clean_name)
            else:
                routed.append(_copy_file(out_file, target_dir, clean_name))
                _ensure_folder_guide(target_dir, _PS3_ENCRYPTED_GUIDE)
            continue

        # 1b. Standalone PS Vita Updates (`gp`), DLC (`ac`), and license sidecars (`work.bin`/`.zrif`/`zrif.txt`) -> `psvita/_updates_dlc/`
        is_vita_license_sidecar = artifact.system_id == "psvita" and (
            out_file.name.lower() == "work.bin"
            or out_file.name.lower().endswith("_work.bin")
            or out_file.suffix.lower() == ".zrif"
            or out_file.name.lower() == "zrif.txt"
            or out_file.name.lower().endswith(".zrif.txt")
        )
        if (
            artifact.system_id == "psvita"
            and (artifact.is_vita_addon or is_vita_license_sidecar)
            and config.conversion.vita_addons_subdir
        ):
            target_dir = system_dir / config.conversion.vita_addons_subdir
            if dry_run:
                routed.append(target_dir / clean_name)
            else:
                routed.append(_copy_file(out_file, target_dir, clean_name))
                _ensure_folder_guide(target_dir, _VITA_ADDONS_GUIDE)
            continue

        # 1c. Xbox 360 STFS Title Updates & DLC -> `xbox360/_updates_dlc/` (preserve original STFS filename)
        if artifact.system_id == "xbox360" and artifact.is_xbox360_addon:
            target_dir = system_dir / "_updates_dlc"
            stfs_name = out_file.name
            if dry_run:
                routed.append(target_dir / stfs_name)
            else:
                routed.append(_copy_file(out_file, target_dir, stfs_name))
            continue

        # 2. PlayStation Subchannel / LibCrypt sidecars -> `<system>/subchannels/<filename>`
        #    Ensures DuckStation automatically finds subchannel sector replacements while
        #    preventing frontends (Cocoon FE, Daijisho, EmulationStation) from indexing .sbi
        #    files as ghost duplicate game cards in the root library.
        is_sbi = out_file.suffix.lower() == ".sbi"
        if is_sbi and artifact.system_id == "psx":
            sub_dir = system_dir / "subchannels"
            if dry_run:
                routed.append(sub_dir / clean_name)
            else:
                routed.append(_copy_file(out_file, sub_dir, clean_name))
            continue

        # 3. Multi-Disc Optical Games -> `<system>/_discs/` + `<system>/<Title>.m3u`
        #    (Skipped for PSX when `psx_multidisc_pbp` is active, since multi-disc PS1 sets
        #     merge into a single top-level `<Title>.pbp` for standalone DuckStation + Cocoon FE.)
        use_m3u = (
            config.conversion.generate_m3u
            and artifact.system_id in M3U_CAPABLE_SYSTEMS
            and (out_file.suffix.lower() in DISC_IMAGE_EXTS_FOR_M3U or is_sbi)
            and not (artifact.system_id == "psx" and config.conversion.psx_multidisc_pbp)
        )
        disc_info = parse_multidisc_info(clean_stem) if use_m3u else None

        if disc_info is not None:
            base_title, _ = disc_info
            subdir = config.conversion.multidisc_subdir
            disc_dest_dir = (system_dir / subdir) if subdir else system_dir
            if dry_run:
                routed.append(disc_dest_dir / clean_name)
                if not is_sbi:
                    playlists.append(system_dir / f"{base_title}.m3u")
            else:
                routed.append(_copy_file(out_file, disc_dest_dir, clean_name))
                if not is_sbi:
                    playlists.append(update_m3u_playlist(system_dir, subdir, base_title))
            continue

        # 3. Standard single-file destination -> `<system>/<filename>`
        if dry_run:
            routed.append(system_dir / clean_name)
        else:
            routed.append(_copy_file(out_file, system_dir, clean_name))

    return routed, playlists


def route_to_quarantine(
    file_path: Path,
    config: PipelineConfig,
    dry_run: bool = False,
) -> Path:
    """Safely copy an unidentified or encrypted ROM into `quarantine_dir` without collision."""
    q_dir = config.paths.quarantine_dir
    q_dir.mkdir(parents=True, exist_ok=True)
    target_name = _collision_safe_name(q_dir, file_path.name)
    if dry_run:
        return q_dir / target_name
    return atomic_copy_to_destination(
        file_path,
        q_dir,
        dest_name=target_name,
        allow_empty=True,
    )


def _collision_safe_name(directory: Path, desired_name: str) -> str:
    """Return `desired_name` or `<stem>_1<ext>` if `desired_name` already exists in `directory`."""
    if not (directory / desired_name).exists():
        return desired_name
    p = Path(desired_name)
    stem, suffix = p.stem, p.suffix
    idx = 1
    while True:
        cand = f"{stem}_{idx}{suffix}"
        if not (directory / cand).exists():
            return cand
        idx += 1


def _finalize_source_item(
    source_path: Path,
    config: PipelineConfig,
    had_quarantine: bool,
) -> str:
    """Move source item to `processed_dir` or delete it per `config.general.post_process_action`."""
    # Safety guard: never delete/move files that already live inside `library_root` or `quarantine_dir`
    resolved_src = source_path.resolve()
    for protected in (config.paths.library_root, config.paths.quarantine_dir, config.paths.processed_dir):
        try:
            if resolved_src.is_relative_to(protected.resolve()):
                return "kept (source is inside protected library/processed/quarantine path)"
        except OSError:
            pass

    action = config.general.post_process_action
    # Safety override: never auto-delete an item that produced quarantined files
    if had_quarantine and action == PostProcessAction.DELETE:
        action = PostProcessAction.MOVE

    # Gather companion tracks, subchannel sidecars, split WBFS parts, and multi-volume archive parts
    companion_tracks: list[Path] = []
    if source_path.is_file():
        src_ext = source_path.suffix.lower()
        if src_ext == ".cue":
            cue_tracks = parse_cue_tracks(source_path)
            cue_sidecars = list(find_cue_sidecar_companions(source_path, tuple(cue_tracks)))
            companion_tracks = list(dict.fromkeys([*cue_tracks, *cue_sidecars]))
        elif src_ext == ".gdi":
            companion_tracks = parse_gdi_tracks(source_path)
        elif src_ext == ".ccd":
            companion_tracks = parse_ccd_companions(source_path)
        elif src_ext == ".mds":
            companion_tracks = parse_mds_companions(source_path)
        elif src_ext == ".wbfs":
            companion_tracks = list(find_wbfs_split_companions(source_path))
        elif src_ext == ".pkg":
            companion_tracks = list(_find_pkg_license_companions(source_path))

        mp = classify_multipart_archive(source_path)
        if mp is not None:
            _, all_vols = mp
            for vol in all_vols:
                if vol.resolve() != resolved_src and vol not in companion_tracks:
                    companion_tracks.append(vol)

    # Gamarr writes `<dest>.gamarr.json` next to imported ROM files in `drop/<platform>/`
    gamarr_sidecar = source_path.parent / f"{source_path.name}.gamarr.json"
    if gamarr_sidecar.is_file():
        companion_tracks.append(gamarr_sidecar)

    if action == PostProcessAction.MOVE:
        proc_dir = config.paths.processed_dir
        proc_dir.mkdir(parents=True, exist_ok=True)
        safe_name = _collision_safe_name(proc_dir, source_path.name)
        dest = proc_dir / safe_name
        shutil.move(str(source_path), str(dest))
        for trk in companion_tracks:
            if trk.exists():
                trk_safe = _collision_safe_name(proc_dir, trk.name)
                shutil.move(str(trk), str(proc_dir / trk_safe))
        return f"moved source -> {dest}"

    # PostProcessAction.DELETE
    if source_path.is_dir():
        shutil.rmtree(source_path)
    else:
        source_path.unlink(missing_ok=True)
    for trk in companion_tracks:
        trk.unlink(missing_ok=True)
    return "deleted source"


def _resolve_active_library_root(config: PipelineConfig, dry_run: bool) -> Path:
    """Resolve and verify NAS `library_root` (auto-mounting Fedora `smb://` if configured)."""
    if dry_run:
        return config.paths.library_root

    lib_root, smb_err = try_mount_smb_if_needed(config.paths, config.platform_key)
    if not lib_root.exists():
        detail = f" ({smb_err})" if smb_err else ""
        raise RoutingError(
            f"NAS `library_root` is unreachable: `{lib_root}`{detail}. "
            "Ensure your NAS share or library destination is mounted before processing."
        )
    return lib_root


def _can_keep_zip_passthrough(
    arc_path: Path,
    entries_count: int,
    first_ext: str,
    config: PipelineConfig,
) -> str | None:
    """Return `system_id` if archive is a single-ROM `.zip` configured with `ArchivePolicy.KEEP_ZIP`."""
    if arc_path.suffix.lower() != ".zip" or entries_count != 1:
        return None
    # Never bypass binary inspection for `.ngc` (GameCube vs NGPC) or formats requiring normalization
    if first_ext == ".ngc":
        return None
    if first_ext == ".smd" and config.conversion.deinterleave_smd:
        return None
    if first_ext in (".pce", ".sgx") and config.conversion.strip_pce_header:
        return None
    sys_id = UNAMBIGUOUS_EXTENSION_MAP.get(first_ext)
    if not sys_id or sys_id not in config.systems:
        return None
    if sys_id in ("3ds", "switch"):
        return None
    if config.systems[sys_id].archive_policy == ArchivePolicy.KEEP_ZIP:
        return sys_id
    return None


def find_nas_psx_multidisc_files(
    psx_dir: Path,
    multidisc_subdir: str,
    base_title: str,
) -> tuple[dict[int, Path], list[Path]]:
    """
    Scan `psx_dir` and `psx_dir/<multidisc_subdir>` for existing multi-disc PS1 artifacts
    belonging to `base_title`:
      - Returns `(donor_disc_by_number, superseded_nas_files)`.
      - `donor_disc_by_number` maps `disc_num -> Path` (`.chd`/`.cue`/`.iso`) so if Disc 1 was
        routed earlier and Disc 2 arrives later, both can be merged into `<base_title>.pbp`.
      - `superseded_nas_files` includes `<base_title>.m3u` and individual `(Disc N)` files so
        once `<base_title>.pbp` is verified on NAS, obsolete `.m3u`/`_discs/*.chd` are cleaned up.
    """
    donors: dict[int, Path] = {}
    superseded: list[Path] = []
    seen: set[Path] = set()
    target_lower = base_title.lower()

    def _record_superseded(p: Path) -> None:
        if p not in seen:
            seen.add(p)
            superseded.append(p)

    search_dirs: list[Path] = []
    if multidisc_subdir:
        sub_p = psx_dir / multidisc_subdir
        if sub_p.is_dir():
            search_dirs.append(sub_p)
    if psx_dir.is_dir():
        search_dirs.append(psx_dir)

    donor_priority = {".chd": 0, ".cue": 1, ".iso": 2, ".img": 3, ".bin": 4}

    for folder in search_dirs:
        try:
            entries = sorted(folder.iterdir(), key=lambda x: x.name.lower())
        except OSError:
            continue

        for f in entries:
            if not f.is_file() or _is_syncthing_temp(f.name):
                continue
            ext = f.suffix.lower()
            clean_stem = sanitize_rom_stem(f.stem)

            if ext == ".m3u" and clean_stem.lower() == target_lower:
                _record_superseded(f)
                continue

            if ext not in donor_priority:
                continue

            parsed = parse_multidisc_info(clean_stem)
            if parsed is None or parsed[0].lower() != target_lower:
                continue

            disc_num = parsed[1]
            _record_superseded(f)
            if ext == ".cue":
                for trk in parse_cue_tracks(f):
                    _record_superseded(trk)

            existing = donors.get(disc_num)
            if existing is None or donor_priority[ext] < donor_priority.get(existing.suffix.lower(), 99):
                donors[disc_num] = f

    return donors, superseded


def _cleanup_superseded_psx_nas_files(
    psx_dir: Path,
    multidisc_subdir: str,
    routed_pbp_files: list[Path],
    superseded_candidates: list[Path],
) -> list[Path]:
    """Delete superseded `.m3u` and individual `(Disc N)` files once `.pbp` is verified on NAS."""
    if not routed_pbp_files or not all(p.is_file() and p.stat().st_size > 0 for p in routed_pbp_files):
        return []

    protected = {p.resolve() for p in routed_pbp_files}
    removed: list[Path] = []
    for old_file in superseded_candidates:
        try:
            if old_file.exists() and old_file.resolve() not in protected:
                old_file.unlink(missing_ok=True)
                removed.append(old_file)
        except OSError:
            pass

    if multidisc_subdir:
        sub_dir = psx_dir / multidisc_subdir
        try:
            if sub_dir.is_dir() and not any(sub_dir.iterdir()):
                sub_dir.rmdir()
        except OSError:
            pass

    return removed


def _describe_quarantine_reason(item: IdentificationResult, config: PipelineConfig) -> str:
    """Return a concise human-readable reason explaining why `item` was quarantined."""
    if not item.system_id:
        return item.reason or f"Unidentified file ({item.primary_file.name})"
    if item.system_id not in config.systems:
        return f"System `{item.system_id}` is disabled or not configured"
    if item.is_encrypted_3ds and not (item.is_zerokey_3ds or can_decrypt_3ds(item.primary_file, config)):
        return f"Encrypted 3DS ROM ({item.primary_file.name}) — missing boot9.bin / aes_keys.txt"
    if item.is_encrypted_wiiu and config.binaries.cdecrypt is None:
        return f"Encrypted Wii U NUS folder ({item.primary_file.name}) — missing cdecrypt"
    return item.reason or f"Quarantined ({item.primary_file.name})"


def _collect_xbox360_media_ids(
    items: list[IdentificationResult],
    library_root: Path,
    config: PipelineConfig,
    needed_title_ids: set[str],
) -> dict[str, set[str]]:
    """Return `{TITLE_ID: {MEDIA_ID, ...}}` for Xbox 360 base games in `items` and `library_root/xbox360/`."""
    media_map: dict[str, set[str]] = {}
    if not needed_title_ids or "xbox360" not in config.systems:
        return media_map

    def _record(info) -> None:
        if info is not None and info.title_id.upper() in needed_title_ids:
            media_map.setdefault(info.title_id.upper(), set()).add(info.media_id.upper())

    # 1. Inspect any Xbox 360 base games in the current batch
    for it in items:
        if it.system_id != "xbox360" or it.xbox360_stfs_category is not None:
            continue
        p = it.primary_file
        if p.name.lower() == "default.xex" and p.is_file():
            _record(inspect_xex_file(p))
        elif p.suffix.lower() == ".iso" and p.is_file():
            _record(inspect_xdvdfs_xex_info(p))

    # 2. Inspect existing Xbox 360 games in `library_root/xbox360/`
    x360_dir = library_root / config.systems["xbox360"].folder
    if x360_dir.is_dir():
        try:
            entries = list(x360_dir.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            name_low = entry.name.lower()
            if name_low == "_updates_dlc" or _is_syncthing_temp(entry.name) or name_low.startswith("."):
                continue
            if entry.is_dir():
                try:
                    for child in entry.iterdir():
                        if child.is_file() and child.name.lower() == "default.xex":
                            _record(inspect_xex_file(child))
                            break
                except OSError:
                    continue
            elif entry.is_file() and entry.suffix.lower() == ".iso":
                _record(inspect_xdvdfs_xex_info(entry))

    return media_map


def _detect_missing_required_key(
    item: IdentificationResult,
    config: PipelineConfig,
) -> MissingKeyRequirement | None:
    """
    Return a structured `MissingKeyRequirement` when `item` cannot be forged properly
    without a missing console key, seed database, disc key, or NoPayStation `.tsv` license.

    Returns `None` for ROMs that do not require keys or already have all required keys installed.
    """
    primary = item.primary_file
    ext = primary.suffix.lower()

    # 1. PS Vita Base Game / DLC `.pkg` without zRIF or work.bin (Updates `gp` don't need a license)
    if item.system_id == "psvita" and ext == ".pkg" and item.vita_category != "gp":
        has_license = bool(item.vita_zrif)
        if not has_license:
            for comp in item.companion_files:
                if comp.name.lower() == "work.bin" and comp.is_file():
                    has_license = True
                    break
                if comp.suffix.lower() in (".zrif", ".txt") and comp.is_file():
                    try:
                        if comp.read_text(encoding="utf-8", errors="ignore").strip():
                            has_license = True
                            break
                    except OSError:
                        pass
        if not has_license:
            needed_tsv = "PSV_DLCS.tsv" if item.vita_category == "ac" else "PSV_GAMES.tsv"
            vita_tools_dir = config.paths.project_root / "tools" / "psvita"
            tsv_installed = False
            if vita_tools_dir.is_dir():
                try:
                    tsv_installed = any(
                        p.is_file() and p.name.lower() == needed_tsv.lower()
                        for p in vita_tools_dir.iterdir()
                    )
                except OSError:
                    tsv_installed = False
            tid_tag = f" [{item.vita_title_id}]" if item.vita_title_id else ""
            if tsv_installed:
                req_files = f"Updated {needed_tsv} (or work.bin / .zrif)"
                reason = (
                    f"{primary.name}{tid_tag} has no matching zRIF in your installed {needed_tsv} — "
                    f"drop a full/updated {needed_tsv} or a companion work.bin / .zrif."
                )
            else:
                req_files = f"{needed_tsv} (or work.bin / .zrif)"
                reason = (
                    f"{primary.name} requires a PS Vita zRIF license ({needed_tsv} or a companion "
                    "work.bin / .zrif) so Vita3K can decrypt and install it."
                )
            return MissingKeyRequirement(
                key_kind=KEY_KIND_PSVITA_TSV,
                console="PS Vita",
                required_files=req_files,
                reason=reason,
                item_name=primary.name,
            )

    # 2. Nintendo 3DS encrypted `.3ds` / `.cxi` missing `boot9.bin` / `aes_keys.txt`
    if (
        item.system_id == "3ds"
        and item.is_encrypted_3ds
        and not (item.is_zerokey_3ds or can_decrypt_3ds(primary, config))
    ):
        return MissingKeyRequirement(
            key_kind=KEY_KIND_CTR_KEYS,
            console="Nintendo 3DS",
            required_files="boot9.bin or aes_keys.txt",
            reason=f"{primary.name} is an encrypted 3DS ROM and needs boot9.bin or aes_keys.txt to decrypt to .cci.",
            item_name=primary.name,
        )

    # 3. Nintendo 3DS encrypted Base Game / Demo `.cia` (when `cia_games_to_cci` is enabled)
    if (
        item.system_id == "3ds"
        and item.is_installable_cia
        and config.conversion.cia_games_to_cci
        and item.cia_category in ("game", "demo")
    ):
        can_conv, conv_note = can_convert_cia_game_to_cci(primary, config)
        if not can_conv:
            note_low = conv_note.lower()
            if "boot9" in note_low or "aes_keys" in note_low or "slot0x3d" in note_low or "common0" in note_low:
                return MissingKeyRequirement(
                    key_kind=KEY_KIND_CTR_KEYS,
                    console="Nintendo 3DS",
                    required_files="boot9.bin or aes_keys.txt",
                    reason=f"{primary.name} is an encrypted 3DS .cia game and needs boot9.bin or aes_keys.txt to convert to .cci.",
                    item_name=primary.name,
                )

    # 4. PlayStation 3 encrypted Redump `.iso` missing matching `.dkey`
    if item.system_id == "ps3" and item.is_encrypted_ps3:
        dkey_hex, _dkey_src = find_ps3_dkey(
            primary,
            config.paths.project_root,
            product_serial=item.product_serial,
            sibling_dkey=item.ps3_dkey_file,
        )
        if dkey_hex is None:
            serial_hint = f"{item.product_serial}.dkey" if item.product_serial else "<Serial>.dkey"
            return MissingKeyRequirement(
                key_kind=KEY_KIND_PS3_DKEY,
                console="PlayStation 3",
                required_files=f"{serial_hint} (or <Game>.dkey)",
                reason=f"{primary.name} is an encrypted PS3 Redump ISO and needs its matching {serial_hint} disc key.",
                item_name=primary.name,
            )

    # 5. Nintendo Switch compressed `.nsz`/`.xcz` or multi-file bundle missing `prod.keys`
    if item.system_id == "switch" and config.binaries.squirrel_keys is None:
        if item.is_multifile_switch or (item.is_compressed_switch and config.conversion.decompress_nsz):
            return MissingKeyRequirement(
                key_kind=KEY_KIND_SWITCH,
                console="Nintendo Switch",
                required_files="prod.keys",
                reason=f"{primary.name} requires Switch prod.keys to decompress or merge.",
                item_name=primary.name,
            )

    return None


def _process_identified_list(
    items: list[IdentificationResult],
    job_dir: Path,
    library_root: Path,
    config: PipelineConfig,
    dry_run: bool,
    *,
    isolate_errors: bool = False,
    quarantine_reasons: list[str] | None = None,
    skipped_notes: list[str] | None = None,
    hold_on_missing_key: bool = False,
    missing_keys_out: list[MissingKeyRequirement] | None = None,
) -> tuple[list[Path], list[Path], list[Path], list[Path], list[str]]:
    """
    Convert and route a batch of identified items inside `job_dir`.

    When `isolate_errors=True` (multi-item folders/archives), per-item failures are
    recorded in `item_errors` and remaining items continue processing instead of aborting
    the entire batch.

    Returns `(routed_files, m3u_playlists, quarantined_files, superseded_files, item_errors)`.
    """
    routed_all: list[Path] = []
    m3u_all: list[Path] = []
    quarantined_all: list[Path] = []
    superseded_all: list[Path] = []
    item_errors: list[str] = []
    consumed_indices: set[int] = set()

    # 0. Xbox 360 Title Update MediaID filter: when a matching base game (same TitleID) exists
    #    in `library_root/xbox360/` or the current batch, skip TUs for other disc MediaIDs.
    if config.conversion.xbox360_filter_tu_by_media_id and "xbox360" in config.systems:
        tu_indices: list[tuple[int, IdentificationResult]] = [
            (i, it)
            for i, it in enumerate(items)
            if it.system_id == "xbox360"
            and it.xbox360_stfs_category == "title_update"
            and it.product_serial
            and it.xbox360_media_id
        ]
        if tu_indices:
            needed_tids = {it.product_serial.upper() for _, it in tu_indices if it.product_serial}
            known_mids = _collect_xbox360_media_ids(items, library_root, config, needed_tids)
            for idx, it in tu_indices:
                tid = (it.product_serial or "").upper()
                mid = (it.xbox360_media_id or "").upper()
                lib_mids = known_mids.get(tid)
                if lib_mids and mid not in lib_mids:
                    consumed_indices.add(idx)
                    if skipped_notes is not None:
                        expected = ", ".join(sorted(lib_mids))
                        title_lbl = it.internal_title or it.primary_file.name
                        skipped_notes.append(
                            f"Skipped Xbox 360 TU `{title_lbl}` [MediaID {mid}] — "
                            f"library game (TitleID {tid}) uses MediaID {expected}"
                        )

    # 1. Group multi-disc PS1 sets into single `<Base Title>.pbp` packages when configured
    if config.conversion.psx_multidisc_pbp and "psx" in config.systems:
        psx_dir = library_root / config.systems["psx"].folder
        psx_groups: dict[str, tuple[str, list[tuple[int, int, IdentificationResult]]]] = {}

        for idx, item in enumerate(items):
            if item.system_id != "psx" or item.is_encrypted_3ds:
                continue
            if item.primary_file.suffix.lower() in (".pbp", ".m3u"):
                continue
            clean_stem = effective_rom_stem(item)
            parsed = parse_multidisc_info(clean_stem)
            if parsed is None:
                continue
            base_title, disc_num = parsed
            key = base_title.lower()
            if key not in psx_groups:
                psx_groups[key] = (base_title, [])
            psx_groups[key][1].append((idx, disc_num, item))

        for _key, (base_title, indexed_entries) in psx_groups.items():
            staged_disc_nums = {d_num for _, d_num, _ in indexed_entries}
            nas_donors, nas_superseded = find_nas_psx_multidisc_files(
                psx_dir,
                config.conversion.multidisc_subdir,
                base_title,
            )
            missing_donor_nums = sorted(d for d in nas_donors if d not in staged_disc_nums)
            total_discs = len(indexed_entries) + len(missing_donor_nums)

            if total_discs < 2:
                continue

            for idx, _, _ in indexed_entries:
                consumed_indices.add(idx)

            try:
                if dry_run:
                    pred_pbp = job_dir / f"{base_title}.pbp"
                    preview_art = ConversionArtifact(
                        system_id="psx",
                        output_files=(pred_pbp,),
                        converted=True,
                        tool_used="psxpackager",
                    )
                    r_files, m_files = route_converted_artifact(preview_art, library_root, config, dry_run=True)
                    routed_all.extend(r_files)
                    m3u_all.extend(m_files)
                    superseded_all.extend(p for p in nas_superseded if p not in r_files)
                    continue

                combined_disc_entries: list[tuple[int, IdentificationResult]] = [
                    (d_num, it) for _, d_num, it in indexed_entries
                ]

                # Pull any earlier NAS donor discs (`.chd`/`.iso`/`.cue`) into local staging first
                if missing_donor_nums:
                    donor_stage_dir = job_dir / f"_nas_psx_donor_{uuid.uuid4().hex[:6]}"
                    donor_stage_dir.mkdir(parents=True, exist_ok=True)
                    for d_num in missing_donor_nums:
                        nas_disc = nas_donors[d_num]
                        staged_disc = donor_stage_dir / nas_disc.name
                        with nas_disc.open("rb") as fsrc, staged_disc.open("wb") as fdst:
                            shutil.copyfileobj(fsrc, fdst, length=COPY_BUFFER_BYTES)
                        if nas_disc.suffix.lower() == ".cue":
                            for trk in parse_cue_tracks(nas_disc):
                                staged_trk = donor_stage_dir / trk.name
                                with trk.open("rb") as fsrc, staged_trk.open("wb") as fdst:
                                    shutil.copyfileobj(fsrc, fdst, length=COPY_BUFFER_BYTES)
                        donor_id = identify_single_file(
                            staged_disc,
                            chdman_bin=config.binaries.chdman,
                            project_root=config.paths.project_root,
                        )
                        combined_disc_entries.append((d_num, donor_id))

                pbp_artifact = merge_psx_multidisc_pbp(
                    combined_disc_entries,
                    base_title,
                    job_dir,
                    config,
                )
                r_files, m_files = route_converted_artifact(
                    pbp_artifact, library_root, config, dry_run=False, overwrite_policy="upgrade"
                )
                routed_all.extend(r_files)
                m3u_all.extend(m_files)
                superseded_all.extend(
                    _cleanup_superseded_psx_nas_files(
                        psx_dir,
                        config.conversion.multidisc_subdir,
                        r_files,
                        nas_superseded,
                    )
                )
            except Exception as exc:
                if not isolate_errors:
                    raise
                item_errors.append(f"{base_title}: {exc}")

    # 2. Process all remaining individual items
    for idx, item in enumerate(items):
        if idx in consumed_indices:
            continue

        try:
            if hold_on_missing_key and not dry_run:
                missing_req = _detect_missing_required_key(item, config)
                if missing_req is not None:
                    if missing_keys_out is not None:
                        missing_keys_out.append(missing_req)
                    continue

            if (
                not item.system_id
                or item.system_id not in config.systems
                or (
                    item.is_encrypted_3ds
                    and not (item.is_zerokey_3ds or can_decrypt_3ds(item.primary_file, config))
                )
                or (item.is_encrypted_wiiu and config.binaries.cdecrypt is None)
            ):
                q_path = route_to_quarantine(item.primary_file, config, dry_run=dry_run)
                quarantined_all.append(q_path)
                if quarantine_reasons is not None:
                    quarantine_reasons.append(_describe_quarantine_reason(item, config))
                continue

            if dry_run:
                # Preview conversion output filename without invoking external conversion binaries
                preview_art = _build_dry_run_artifact(item, job_dir, config)
                r_files, m_files = route_converted_artifact(preview_art, library_root, config, dry_run=True)
                routed_all.extend(r_files)
                m3u_all.extend(m_files)
                continue

            artifact = convert_identified_item(item, job_dir, config)
            if (
                hold_on_missing_key
                and artifact.system_id == "3ds"
                and artifact.is_installable_cia
                and item.cia_category in ("game", "demo")
                and config.conversion.cia_games_to_cci
                and "seeddb" in artifact.summary.lower()
            ):
                if missing_keys_out is not None:
                    missing_keys_out.append(
                        MissingKeyRequirement(
                            key_kind=KEY_KIND_CTR_SEEDDB,
                            console="Nintendo 3DS",
                            required_files="seeddb.bin",
                            reason=(
                                f"{item.primary_file.name} uses 9.6+ SeedCrypto and needs seeddb.bin "
                                "to convert to decrypted .cci."
                            ),
                            item_name=item.primary_file.name,
                        )
                    )
                continue
            r_files, m_files = route_converted_artifact(artifact, library_root, config, dry_run=False)
            routed_all.extend(r_files)
            m3u_all.extend(m_files)
        except Exception as exc:
            if not isolate_errors:
                raise
            item_errors.append(f"{item.primary_file.name}: {exc}")

    return routed_all, m3u_all, quarantined_all, superseded_all, item_errors


_GENERIC_STEM_RE = re.compile(
    r"^(?:"
    r"eboot|param|game|disc|disk|rom|track(?:\s*0*\d+)?|image|iso|data|bin|dump|backup|"
    r"untitled|download|file|romfile|gamefile|"
    r"(?:cd|disc|disk|dvd|gd|side)[\s\-_]*0*(?:\d+|[a-h]|one|two|three|four)|"
    r"(?:slus|scus|sles|sces|slps|scps|slpm|ulus|ules|ucus|uces|uljm|npjh|npuh|npug|pcs[a-i]|vljm|vljs|"
    r"blus|bles|bljm|blas|bcus|bces|bcjs|npub|npeb|npjb)[_\-\s]?\d{3,5}|"
    r"\d+|"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r")$",
    re.IGNORECASE,
)
_NUMERIC_OR_UUID_RE = re.compile(
    r"^(?:\d+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{12,})$",
    re.IGNORECASE,
)
_REGION_OR_META_TAG_RE = re.compile(
    r"\((?:USA|Europe|Japan|World|UK|France|Germany|Spain|Italy|Korea|China|Australia|Brazil|Asia|"
    r"En(?:,[A-Za-z]{2})*|Rev\s*\d+|v\d+(?:\.\d+)?|Beta|Proto|Unl|eShop|NTSC|PAL)\)",
    re.IGNORECASE,
)
_STRUCTURAL_SUBDIR_NAMES: frozenset[str] = frozenset({
    "code", "content", "meta", "sce_sys", "app", "patch", "addcont",
    "psp_game", "ps3_game", "ps3_update", "sysdir", "usrdir",
})
_ARCADE_SYSTEM_IDS: frozenset[str] = frozenset({"fbneo", "cps1", "cps2", "cps3", "neogeo"})


def _is_generic_stem(stem: str) -> bool:
    s = stem.strip()
    return (not s) or bool(_GENERIC_STEM_RE.fullmatch(s))


def _is_numeric_or_uuid_stem(stem: str) -> bool:
    s = stem.strip()
    return bool(s and _NUMERIC_OR_UUID_RE.fullmatch(s))


def _extract_best_subfolder_name(primary_file: Path, stop_dir: Path | None = None) -> str | None:
    """
    Walk parent folders of `primary_file` strictly inside `stop_dir` (e.g. extracted archive root
    or dropped directory) for a descriptive game folder name. Never walks outside `stop_dir`
    so loose files in `drop/` never inherit `drop` as their game title.
    """
    if stop_dir is None:
        return None
    try:
        stop_res = stop_dir.resolve()
        cur = primary_file.resolve().parent
    except OSError:
        return None
    for _ in range(5):
        if cur == stop_res or not cur.is_relative_to(stop_res):
            break
        name = cur.name
        if not name or _STAGING_DIR_NAME_RE.match(name):
            break
        low = name.lower()
        if (
            low not in _STRUCTURAL_SUBDIR_NAMES
            and parse_disc_token_only(name) is None
            and not _is_generic_stem(name)
            and not _is_numeric_or_uuid_stem(name)
        ):
            cleaned = sanitize_rom_stem(name)
            if cleaned and not _is_generic_stem(cleaned):
                return cleaned
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def _is_single_game_item_set(
    items: list[IdentificationResult],
    staging_root: Path | None = None,
) -> tuple[bool, bool]:
    """
    Classify `items` into `(is_single_game, is_multidisc_single_game)`:
      - 1 identified item -> `(True, False)`
      - 2+ identified items of the same `system_id` that represent discs 1..N of a single game
        (distinct disc numbers via inner stem, subfolder `CD1/`/`CD2/`, or binary disc number,
        sharing either generic stems or the same base title / internal title) -> `(True, True)`
      - Otherwise (2+ distinct games) -> `(False, False)`
    """
    identified = [it for it in items if it.is_identified]
    if len(identified) <= 1:
        return True, False

    sys_ids = {it.system_id for it in identified}
    if len(sys_ids) != 1:
        return False, False

    disc_nums: list[int] = []
    base_keys: set[str] = set()
    internal_keys: set[str] = set()
    all_generic_inner = True

    for it in identified:
        inner_clean = sanitize_rom_stem(it.primary_file.stem, it.companion_files)
        md = parse_multidisc_info(inner_clean)
        f_disc = extract_folder_disc_number(it.primary_file, stop_dir=staging_root)
        b_disc = it.binary_disc_number if ((it.binary_disc_total or 0) >= 2 or (it.binary_disc_number or 0) >= 2) else None
        d_num = (md[1] if md is not None else None) or f_disc or b_disc
        if d_num is None:
            return False, False
        disc_nums.append(d_num)

        if md is not None:
            all_generic_inner = False
            base_keys.add(md[0].lower())
        elif not _is_generic_stem(inner_clean):
            all_generic_inner = False
            base_keys.add(inner_clean.lower())
        if it.internal_title:
            internal_keys.add(_sanitize_wiiu_title(it.internal_title).lower())

    if len(set(disc_nums)) != len(disc_nums):
        return False, False
    if all_generic_inner or len(base_keys) == 1 or (not base_keys and len(internal_keys) == 1):
        return True, True
    return False, False


def resolve_canonical_stem(
    item: IdentificationResult,
    source_path: Path,
    *,
    is_single_game: bool = True,
    is_multidisc_single_game: bool = False,
    staging_root: Path | None = None,
) -> tuple[str, bool]:
    """
    Resolve the clean canonical output stem for `item` using outer-first naming with binary fallback:
      1. Single-game (or multi-disc single-game) archive/folder: prioritize sanitized outer name
         (unless outer is numeric/UUID or inner carries richer region/No-Intro metadata), merging
         `(Disc N)` from inner stem, subfolder (`CD1/`), or `item.binary_disc_number`.
      2. Multi-game pack: preserve each item's sanitized inner stem (or game subfolder name if inner
         stem is generic like `eboot`, `game`, `disc`, `rom`, `track`).
      3. Generic-stem fallback: whenever the chosen stem is still generic (or bare serial `slus_00594`),
         replace with sanitized `item.internal_title` (+ `[item.product_serial]` if still ambiguous).

    Returns `(canonical_stem, from_generic_stem)`.
    """
    inner_clean = sanitize_rom_stem(item.primary_file.stem, item.companion_files)
    inner_is_generic = _is_generic_stem(inner_clean)
    inner_md = parse_multidisc_info(inner_clean)
    folder_disc = extract_folder_disc_number(item.primary_file, stop_dir=staging_root)
    bin_disc = (
        item.binary_disc_number
        if (
            item.binary_disc_number is not None
            and (
                (item.binary_disc_total or 0) >= 2
                or item.binary_disc_number >= 2
                or is_multidisc_single_game
            )
        )
        else None
    )
    disc_num = (inner_md[1] if inner_md is not None else None) or folder_disc or bin_disc

    source_is_dir = source_path.is_dir()
    source_is_arc = (not source_is_dir) and is_archive(source_path)
    source_is_container = source_is_dir or source_is_arc

    outer_raw = source_path.name if source_is_dir else strip_archive_suffixes(source_path.name)
    outer_clean = sanitize_rom_stem(outer_raw) if source_is_container else ""
    outer_usable = (
        bool(outer_clean)
        and not _is_numeric_or_uuid_stem(outer_clean)
        and not _is_generic_stem(outer_clean)
        and not _STAGING_DIR_NAME_RE.match(outer_clean)
    )
    subfolder_clean = _extract_best_subfolder_name(item.primary_file, stop_dir=staging_root)

    if source_is_container and is_single_game:
        if source_is_dir:
            if not inner_is_generic:
                chosen = inner_clean
            elif outer_usable:
                chosen = outer_clean
            elif subfolder_clean:
                chosen = subfolder_clean
            else:
                chosen = inner_clean
        else:
            if not outer_usable:
                chosen = inner_clean if not inner_is_generic else (subfolder_clean or inner_clean)
            elif inner_is_generic:
                chosen = outer_clean
            elif inner_md is not None and inner_md[0].lower() == outer_clean.lower():
                chosen = inner_clean
            elif _REGION_OR_META_TAG_RE.search(inner_clean) and not _REGION_OR_META_TAG_RE.search(outer_clean):
                chosen = inner_clean
            elif (" " in inner_clean) and (" " not in outer_clean):
                chosen = inner_clean
            else:
                chosen = outer_clean
    else:
        if not inner_is_generic:
            chosen = inner_clean
        elif subfolder_clean:
            chosen = subfolder_clean
        else:
            chosen = inner_clean

    # Step 3: Generic-stem fallback -> internal binary header title (+ product serial if still ambiguous)
    if _is_generic_stem(chosen):
        bin_title = _sanitize_wiiu_title(item.internal_title) if item.internal_title else ""
        if bin_title:
            chosen = bin_title
            if (_is_generic_stem(chosen) or len(chosen) <= 3) and item.product_serial:
                chosen = f"{chosen} [{item.product_serial}]"
        elif item.product_serial:
            norm_chosen = chosen.lower().replace("_", "-")
            if norm_chosen != item.product_serial.lower():
                chosen = f"{chosen} [{item.product_serial}]"

    # Step 4: Merge/append `(Disc N)` if known and missing from `chosen`
    if disc_num is not None and parse_multidisc_info(chosen) is None:
        chosen = f"{chosen} (Disc {disc_num})"

    return chosen or inner_clean, inner_is_generic


def _enrich_identified_naming(
    items: list[IdentificationResult],
    source_path: Path,
    staging_root: Path | None = None,
) -> list[IdentificationResult]:
    """
    Apply outer-first naming, folder/binary disc merging, generic-stem binary title fallback,
    and Wii U / PS Vita root title fallbacks across `items`.
    """
    if not items:
        return []

    outer_fallback = sanitize_rom_stem(
        source_path.name if source_path.is_dir() else strip_archive_suffixes(source_path.name)
    )
    is_single_game, is_multidisc_single = _is_single_game_item_set(items, staging_root=staging_root)

    out: list[IdentificationResult] = []
    for it in items:
        if not it.is_identified or it.system_id in _ARCADE_SYSTEM_IDS:
            out.append(it)
            continue

        updated = it
        if updated.system_id == "wiiu" and not updated.wiiu_clean_title and outer_fallback:
            updated = dataclass_replace(updated, wiiu_clean_title=outer_fallback)
        elif updated.system_id == "psvita" and not updated.vita_clean_title and outer_fallback:
            updated = dataclass_replace(updated, vita_clean_title=outer_fallback)

        canon_stem, from_generic = resolve_canonical_stem(
            updated,
            source_path,
            is_single_game=is_single_game,
            is_multidisc_single_game=is_multidisc_single,
            staging_root=staging_root,
        )
        updated = dataclass_replace(
            updated,
            canonical_stem=canon_stem,
            from_generic_stem=from_generic,
        )
        out.append(updated)
    return out


def _normalize_wiiu_root_titles(
    items: list[IdentificationResult],
    source_path: Path,
    staging_root: Path | None = None,
) -> list[IdentificationResult]:
    """Compatibility alias delegating to `_enrich_identified_naming`."""
    return _enrich_identified_naming(items, source_path, staging_root=staging_root)


def _unpack_nested_archives_in_staging(
    root_dir: Path,
    config: PipelineConfig,
    *,
    dry_run: bool,
    logical_sizes: dict[Path, int],
    max_depth: int = 2,
) -> list[IdentificationResult]:
    """
    Bounded recursive archive extraction (`depth <= max_depth`) inside `.staging/`:
      - Unpacks nested `.zip`, `.7z`, `.rar`, `.001`, `.gz`/`.xz`/`.bz2`/`.zst`, and `.ecm` archives.
      - Single-stream wrappers (`.ecm`/`.gz`/`.xz`/`.bz2`/`.zst`) decompress directly into `inner.parent`
        so a companion `.cue` referencing `Game.bin` next to `Game.bin.ecm` resolves immediately.
      - Inner Arcade romsets (`inspect_archive(inner).is_arcade`) are NEVER extracted and are
        returned as `IdentificationResult`s so they pass through cleanly.
    """
    preserved_arcade: list[IdentificationResult] = []
    preserved_paths: set[Path] = set()

    for _depth in range(max_depth):
        structured_roots = find_structured_game_roots(root_dir)
        nested_arcs = sorted(
            (
                rp
                for p in root_dir.rglob("*")
                if p.is_file()
                and is_archive(p)
                and not is_secondary_multipart_volume(p)
                and not is_ignored_metadata_file(p)
                and (rp := p.resolve()) not in preserved_paths
                and not any(rp.is_relative_to(r) for r in structured_roots)
            ),
            key=lambda p: (len(p.parts), str(p).lower()),
        )
        if not nested_arcs:
            break

        unpacked_any = False
        for inner_arc in nested_arcs:
            if not inner_arc.is_file():
                continue

            ext = inner_arc.suffix.lower()
            if dry_run and ext not in SINGLE_STREAM_ARCHIVE_EXTENSIONS:
                log_sz = logical_sizes.get(inner_arc.resolve(), 0)
                try:
                    actual_sz = inner_arc.stat().st_size
                except OSError:
                    actual_sz = 0
                if log_sz > actual_sz > 0:
                    raise TruncatedPreviewError(
                        f"Nested archive `{inner_arc.name}` truncated in preview ({actual_sz}/{log_sz} B)"
                    )

            try:
                inner_info = inspect_archive(inner_arc, config)
            except Exception:
                if dry_run:
                    raise TruncatedPreviewError(f"Failed inspecting nested preview archive `{inner_arc.name}`")
                raise

            if inner_info.is_arcade and inner_info.arcade_system_id in config.systems:
                preserved_paths.add(inner_arc)
                preserved_arcade.append(
                    IdentificationResult(
                        system_id=inner_info.arcade_system_id,
                        method=inner_info.detection_method or DetectionMethod.ARCADE_CHIP_HEURISTIC,
                        confidence="high",
                        reason=inner_info.reason,
                        primary_file=inner_arc,
                        canonical_stem=inner_info.canonical_arcade_name,
                    )
                )
                continue

            # Determine destination inside `root_dir`
            if ext in SINGLE_STREAM_ARCHIVE_EXTENSIONS:
                dest_dir = inner_arc.parent
            else:
                base_sub = sanitize_rom_stem(strip_archive_suffixes(inner_arc.name)) or inner_arc.stem
                dest_dir = inner_arc.parent / base_sub
                suffix_idx = 1
                while dest_dir.exists():
                    dest_dir = inner_arc.parent / f"{base_sub}_{suffix_idx}"
                    suffix_idx += 1

            # Collect multipart sibling parts before extraction so all parts get removed afterward
            mp = classify_multipart_archive(inner_arc)
            parts_to_remove = list(mp[1]) if mp is not None else [inner_arc]

            if dry_run:
                _, sub_sizes = extract_header_preview_to_staging(
                    inner_info,
                    config,
                    target_dir=dest_dir,
                )
                logical_sizes.update(sub_sizes)
            else:
                extract_archive_to_staging(
                    inner_info,
                    config,
                    target_dir=dest_dir,
                )

            for part in parts_to_remove:
                part.unlink(missing_ok=True)
            unpacked_any = True

        if not unpacked_any:
            break

    return preserved_arcade


def _should_quarantine_source_archive_whole(
    items: list[IdentificationResult],
    config: PipelineConfig,
) -> bool:
    """
    Return True when an extracted archive should be quarantined intact as a single file
    instead of exploding extracted temporary entries flat into `quarantine/`.
    """
    if not items:
        return True
    if all(not it.is_identified for it in items):
        return True
    if (
        len(items) == 1
        and items[0].is_encrypted_wiiu
        and config.binaries.cdecrypt is None
    ):
        return True
    return False


def _build_dry_run_artifact(
    item: IdentificationResult,
    job_dir: Path,
    config: PipelineConfig,
) -> ConversionArtifact:
    """Predict output filenames for `--dry-run` without running heavy CPU conversions."""
    return build_dry_run_artifact(item, job_dir, config)


def _stage_and_identify_archive(
    arc_info: ArchiveInspection,
    source_path: Path,
    config: PipelineConfig,
    *,
    dry_run: bool,
    job_dir: Path,
    sub_id: str = "",
    platform_hint: str | None = None,
) -> tuple[Path, list[IdentificationResult]]:
    """
    Stage `arc_info` inside `job_dir` (header-preview with full fallback in `dry_run`,
    or full extraction in live mode), unpack bounded nested archives (`depth <= 2`),
    and return `(staged_dir, enriched_items)`.
    """
    job_rel = f"{job_dir.name}/{sub_id}" if sub_id else job_dir.name
    nested_arcade_items: list[IdentificationResult] = []

    if dry_run:
        preview_target = job_dir / (f"_preview_{sub_id}" if sub_id else "_preview")
        p_dir, logical_sizes = extract_header_preview_to_staging(
            arc_info,
            config,
            target_dir=preview_target,
        )
        try:
            nested_arcade_items = _unpack_nested_archives_in_staging(
                p_dir,
                config,
                dry_run=True,
                logical_sizes=logical_sizes,
                max_depth=2,
            )
            items = identify_directory(
                p_dir,
                logical_sizes=logical_sizes,
                chdman_bin=config.binaries.chdman,
                project_root=config.paths.project_root,
                platform_hint=platform_hint,
            )
            active_dir = p_dir
        except TruncatedPreviewError:
            active_dir = extract_archive_to_staging(arc_info, config, job_id=job_rel)
            nested_arcade_items = _unpack_nested_archives_in_staging(
                active_dir,
                config,
                dry_run=False,
                logical_sizes={},
                max_depth=2,
            )
            items = identify_directory(
                active_dir,
                chdman_bin=config.binaries.chdman,
                project_root=config.paths.project_root,
                platform_hint=platform_hint,
            )
    else:
        active_dir = extract_archive_to_staging(arc_info, config, job_id=job_rel)
        nested_arcade_items = _unpack_nested_archives_in_staging(
            active_dir,
            config,
            dry_run=False,
            logical_sizes={},
            max_depth=2,
        )
        items = identify_directory(
            active_dir,
            chdman_bin=config.binaries.chdman,
            project_root=config.paths.project_root,
            platform_hint=platform_hint,
        )

    combined = [*nested_arcade_items, *items]
    return active_dir, _enrich_identified_naming(combined, source_path, staging_root=active_dir)


def _finalize_sources(
    sources: list[Path],
    config: PipelineConfig,
    *,
    dry_run: bool,
    keep_source: bool,
    has_routed: bool,
    has_quarantined: bool,
    has_errors: bool = False,
    deferred_notes: list[str] | None = None,
    skipped_notes: list[str] | None = None,
    missing_keys: list[MissingKeyRequirement] | None = None,
    downgrade_prompts: list[SwitchDowngradePrompt] | None = None,
) -> str:
    """Finalize one or more source paths (`move` to `processed/` or `delete`) after routing."""
    if dry_run:
        if deferred_notes and not has_routed and not has_quarantined:
            return f"dry-run ({'; '.join(deferred_notes)})"
        if skipped_notes and not has_routed and not has_quarantined:
            return f"dry-run ({'; '.join(skipped_notes)})"
        return "dry-run (source untouched)"
    if missing_keys and not has_routed and not has_quarantined:
        needed = ", ".join(dict.fromkeys(mk.required_files for mk in missing_keys))
        return f"held (missing key: {needed} — left in drop/)"
    if downgrade_prompts and not has_routed and not has_quarantined:
        dp = downgrade_prompts[0]
        return f"held (older Switch update v{dp.incoming_version} < v{dp.nas_version} — confirm downgrade)"
    if keep_source:
        if deferred_notes and not has_routed and not has_quarantined:
            return f"{'; '.join(deferred_notes)}; kept source (--keep-source)"
        if skipped_notes and not has_routed and not has_quarantined:
            return f"{'; '.join(skipped_notes)}; kept source (--keep-source)"
        if not has_routed and not has_quarantined:
            return "skipped (no actionable ROMs found); kept source (--keep-source)"
        return "kept source (--keep-source)"
    if deferred_notes and not has_routed and not has_quarantined:
        return "; ".join(deferred_notes)
    if deferred_notes and has_routed:
        return f"partially forged ({'; '.join(deferred_notes)} — source kept in drop/)"
    if skipped_notes and not has_routed and not has_quarantined:
        notes = [
            _finalize_source_item(s, config, had_quarantine=has_errors)
            for s in sources
        ]
        cleanup = notes[0] if len(notes) == 1 else f"finalized {len(sources)} sources ({notes[0]}; ...)"
        return f"{'; '.join(skipped_notes)}; {cleanup}"
    if has_routed or has_quarantined:
        notes = [
            _finalize_source_item(s, config, had_quarantine=(has_quarantined or has_errors or bool(missing_keys)))
            for s in sources
        ]
        return notes[0] if len(notes) == 1 else f"finalized {len(sources)} sources ({notes[0]}; ...)"
    return "skipped (no actionable ROMs found)"


def _measure_path_bytes(path: Path) -> int:
    """Return total byte size of a file or directory tree (0 on OSError)."""
    try:
        if path.is_file():
            return path.stat().st_size
        if path.is_dir():
            total = 0
            for root, _dirs, files in os.walk(path):
                for fname in files:
                    try:
                        total += (Path(root) / fname).stat().st_size
                    except OSError:
                        pass
            return total
    except OSError:
        pass
    return 0


def _build_routing_outcome(
    sources: list[Path],
    config: PipelineConfig,
    *,
    routed_files: list[Path],
    m3u_files: list[Path],
    quarantined_files: list[Path],
    quarantine_reasons: list[str] | None = None,
    superseded_files: list[Path],
    dry_run: bool,
    keep_source: bool,
    deferred_notes: list[str] | None = None,
    skipped_notes: list[str] | None = None,
    item_errors: list[str] | None = None,
    missing_keys: list[MissingKeyRequirement] | None = None,
    downgrade_prompts: list[SwitchDowngradePrompt] | None = None,
) -> RoutingOutcome:
    """Deduplicate output lists, finalize source(s), and build a `RoutingOutcome`."""
    errs = list(item_errors or ())
    mkeys = list(dict.fromkeys(missing_keys or ()))
    dprompts = list(dict.fromkeys(downgrade_prompts or ()))
    if (
        errs
        and not routed_files
        and not quarantined_files
        and not deferred_notes
        and not skipped_notes
        and not mkeys
        and not dprompts
    ):
        raise RoutingError("; ".join(errs))

    source_bytes = sum(_measure_path_bytes(s) for s in sources)
    output_bytes = 0 if dry_run else sum(_measure_path_bytes(rf) for rf in routed_files)

    unique_m3u = tuple(dict.fromkeys(m3u_files))
    unique_sup = tuple(dict.fromkeys(superseded_files))
    post_note = _finalize_sources(
        sources,
        config,
        dry_run=dry_run,
        keep_source=keep_source,
        has_routed=bool(routed_files),
        has_quarantined=bool(quarantined_files),
        has_errors=bool(errs),
        deferred_notes=deferred_notes,
        skipped_notes=skipped_notes,
        missing_keys=mkeys,
        downgrade_prompts=dprompts,
    )
    notices, action_required = _derive_user_notices(routed_files, config)
    if deferred_notes and routed_files:
        action_required = True
        notices = (*notices, *tuple(dict.fromkeys(deferred_notes)))
    if skipped_notes and routed_files:
        notices = (*notices, *tuple(dict.fromkeys(skipped_notes)))
    if mkeys:
        action_required = True
        key_reasons = tuple(dict.fromkeys(mk.reason for mk in mkeys))
        notices = (*notices, *(r for r in key_reasons if r not in notices))
    if dprompts:
        action_required = True
        dp_reasons = tuple(dict.fromkeys(dp.reason for dp in dprompts))
        notices = (*notices, *(r for r in dp_reasons if r not in notices))
    return RoutingOutcome(
        source_path=sources[0],
        routed_files=tuple(routed_files),
        m3u_playlists=unique_m3u,
        quarantined_files=tuple(quarantined_files),
        quarantine_reasons=tuple(dict.fromkeys(quarantine_reasons or ())),
        post_action_taken=post_note,
        dry_run=dry_run,
        additional_sources=tuple(sources[1:]),
        superseded_files=unique_sup,
        user_notices=notices,
        action_required=action_required,
        item_errors=tuple(errs),
        source_bytes=source_bytes,
        output_bytes=output_bytes,
        missing_keys=tuple(mkeys),
        downgrade_prompts=tuple(dprompts),
    )


def ingest_switch_bundle(
    source_paths: list[Path],
    config: PipelineConfig,
    dry_run: bool = False,
    keep_source: bool = False,
    hold_on_missing_key: bool = False,
    hold_on_switch_downgrade: bool = False,
    allow_switch_downgrade: bool = False,
) -> RoutingOutcome:
    """
    Unified Switch family ingestion supporting:
      - Separate Base + Update + DLC archives/files grouped across `watch_dir` or CLI arguments
      - Folders mixing loose `.nsp`/`.xci` files with nested `.rar`/`.zip`/`.7z` archives
      - Automatic NAS Base donor upgrades when an Update/DLC arrives for an already-routed game
      - Safe deferral when an Update/DLC arrives without its Base game (never builds a DLC-only XCI)
    """
    ensure_local_directories(config)
    if not source_paths:
        raise RoutingError("No source paths provided for Switch bundle ingestion.")

    srcs = [p.expanduser().resolve() for p in source_paths]
    for s in srcs:
        if not s.exists():
            raise RoutingError(f"Source path does not exist: {s}")

    probed_infos = [probe_switch_source(s, config) for s in srcs]
    all_fams: list[str] = []
    combined_roles: set[SwitchContentRole] = set()
    is_switch2_batch = False
    for s_path, info in zip(srcs, probed_infos):
        if resolve_platform_hint_for_path(s_path, config.paths.watch_dir, systems=config.systems) == "switch2":
            is_switch2_batch = True
        if s_path.is_file() and s_path.suffix.lower() == ".nup":
            is_switch2_batch = True
        if info is not None:
            if info.platform == "switch2":
                is_switch2_batch = True
            for f in info.family_ids:
                if f not in all_fams:
                    all_fams.append(f)
            combined_roles.update(info.roles)

    if is_switch2_batch and "switch2" in config.systems:
        target_sys_id = "switch2"
    elif "switch" in config.systems:
        target_sys_id = "switch"
    elif "switch2" in config.systems:
        target_sys_id = "switch2"
    else:
        raise RoutingError("Neither `systems.switch` nor `systems.switch2` is configured in config.toml.")

    library_root = _resolve_active_library_root(config, dry_run=dry_run)
    switch_dest_dir = library_root / config.systems[target_sys_id].folder
    plat_label = "Switch 2" if target_sys_id == "switch2" else "Switch"

    from src.switch_bundler import _normalize_switch_title_key

    primary_raw_name = srcs[0].name if srcs[0].is_dir() else strip_archive_suffixes(srcs[0].name)

    # Fast pre-extraction guard: if sources contain ONLY Updates/DLCs and NAS has no Base donor, defer!
    if (
        all(info is not None for info in probed_infos)
        and len(all_fams) == 1
        and SwitchContentRole.BASE not in combined_roles
    ):
        fam_only = all_fams[0]
        title_hint = sanitize_rom_stem(primary_raw_name)
        nas_donor, _ = find_nas_switch_family_files(
            switch_dest_dir, fam_only, config, game_title_hint=title_hint
        )
        if nas_donor is None:
            return RoutingOutcome(
                source_path=srcs[0],
                additional_sources=tuple(srcs[1:]),
                post_action_taken=(
                    f"deferred ({plat_label} Update/DLC [{fam_only}] waiting for Base game "
                    f"in `{config.paths.watch_dir.name}/` or NAS `{config.systems[target_sys_id].folder}/`)"
                ),
                dry_run=dry_run,
            )

        # Fast duplicate/older update guard: avoid copying a multi-GB NAS donor and re-packing
        # when an Update-only drop carries a version <= what is already merged in `nas_donor`.
        if combined_roles == {SwitchContentRole.UPDATE}:
            redundant, inc_ver, nas_ver = is_redundant_switch_update(srcs, nas_donor, config)
            if redundant:
                is_strictly_older = inc_ver is not None and nas_ver is not None and inc_ver < nas_ver
                if is_strictly_older and allow_switch_downgrade:
                    pass  # Proceed to extraction & 2-step donor strip/downgrade
                elif is_strictly_older and hold_on_switch_downgrade and not dry_run:
                    dp = SwitchDowngradePrompt(
                        family_id=fam_only,
                        incoming_version=inc_ver,
                        nas_version=nas_ver,
                        nas_donor_name=nas_donor.name,
                        source_name=srcs[0].name,
                        reason=(
                            f"Incoming Switch update v{inc_ver} is older than existing v{nas_ver} "
                            f"in `{nas_donor.name}`. Confirm to downgrade (preserves Base game + DLC)."
                        ),
                    )
                    return _build_routing_outcome(
                        srcs,
                        config,
                        routed_files=[],
                        m3u_files=[],
                        quarantined_files=[],
                        superseded_files=[],
                        dry_run=dry_run,
                        keep_source=keep_source,
                        downgrade_prompts=[dp],
                    )
                else:
                    skip_msg = (
                        f"skipped duplicate/older Switch update "
                        f"(v{inc_ver} <= NAS v{nas_ver} in `{nas_donor.name}`)"
                    )
                    return _build_routing_outcome(
                        srcs,
                        config,
                        routed_files=[],
                        m3u_files=[],
                        quarantined_files=[],
                        superseded_files=[],
                        dry_run=dry_run,
                        keep_source=keep_source,
                        skipped_notes=[skip_msg],
                    )

    # Dry-run simulation without extracting multi-GB Switch archives or copying NAS donors
    if dry_run:
        total_pkgs = sum(i.package_count for i in probed_infos if i is not None)
        fam_id = all_fams[0] if len(all_fams) == 1 else None
        nas_donor: Path | None = None
        existing_nas: list[Path] = []
        if fam_id is not None:
            nas_donor, existing_nas = find_nas_switch_family_files(
                switch_dest_dir, fam_id, config, game_title_hint=sanitize_rom_stem(primary_raw_name)
            )
            if SwitchContentRole.BASE not in combined_roles and nas_donor is not None:
                total_pkgs += 1

        if total_pkgs >= 2:
            donor_or_primary = (
                nas_donor
                if (SwitchContentRole.BASE not in combined_roles and nas_donor is not None)
                else srcs[0]
            )
            stem_for_pred = (
                donor_or_primary.name if donor_or_primary.is_dir() else donor_or_primary.stem
            )
            pred_ext = "nup" if target_sys_id == "switch2" else config.conversion.switch_merge_format
            predicted = switch_dest_dir / f"{stem_for_pred} [Merged].{pred_ext}"
            superseded = tuple(p for p in existing_nas if p != predicted)
        else:
            ext = srcs[0].suffix.lower()
            if target_sys_id == "switch2" and srcs[0].is_dir():
                predicted = switch_dest_dir / f"{srcs[0].name} [Merged].nup"
            elif target_sys_id == "switch" and ext in COMPRESSED_SWITCH_EXTENSIONS and config.conversion.decompress_nsz:
                out_ext = ".nsp" if ext == ".nsz" else ".xci"
                predicted = switch_dest_dir / f"{srcs[0].stem}{out_ext}"
            elif ext in SWITCH_EXTENSIONS:
                predicted = switch_dest_dir / srcs[0].name
            else:
                predicted = switch_dest_dir / (f"{srcs[0].stem}.nup" if target_sys_id == "switch2" else f"{srcs[0].stem}.nsp")
            superseded = ()

        return RoutingOutcome(
            source_path=srcs[0],
            routed_files=(predicted,),
            superseded_files=superseded,
            additional_sources=tuple(srcs[1:]),
            post_action_taken="dry-run (source untouched)",
            dry_run=True,
        )

    routed_files: list[Path] = []
    m3u_files: list[Path] = []
    quarantined_files: list[Path] = []
    quarantine_reasons: list[str] = []
    superseded_files: list[Path] = []
    deferred_notes: list[str] = []
    skipped_notes: list[str] = []
    item_errors: list[str] = []
    missing_keys: list[MissingKeyRequirement] = []
    downgrade_prompts: list[SwitchDowngradePrompt] = []

    with StagingJobDir(config, create=True) as job_dir:
        # 1. Inspect all archives in the bundle upfront and verify combined staging space
        archives_to_extract: list[tuple[str, Path]] = []
        loose_candidates: list[Path] = []
        switch2_dump_dirs: list[Path] = []

        for idx, s in enumerate(srcs):
            if s.is_file() and is_archive(s) and not is_secondary_multipart_volume(s):
                archives_to_extract.append((f"src_{idx}", s))
            elif s.is_dir():
                if (s / "exefs" / "main.npdm").is_file() or (s / "base" / "exefs" / "main.npdm").is_file():
                    switch2_dump_dirs.append(s)
                    continue
                for child in sorted(p for p in s.rglob("*") if p.is_file()):
                    if is_secondary_multipart_volume(child) or is_ignored_metadata_file(child):
                        continue
                    if is_archive(child):
                        archives_to_extract.append((f"src_{idx}_arc_{len(archives_to_extract)}", child))
                    else:
                        loose_candidates.append(child)
            elif s.is_file() and not is_secondary_multipart_volume(s):
                loose_candidates.append(s)

        inspected_arcs = [(sub_label, inspect_archive(arc_p, config)) for sub_label, arc_p in archives_to_extract]
        combined_uncompressed = sum(info.total_uncompressed_bytes for _, info in inspected_arcs)
        if combined_uncompressed > 0:
            check_staging_space(combined_uncompressed, config)

        # 2. Extract archives into isolated subdirs of `job_dir` & classify files
        gathered_switch_files: list[Path] = []
        unexpected_other_files: list[Path] = []

        def _collect_candidate_file(f_path: Path) -> None:
            if is_ignored_metadata_file(f_path):
                return
            ext = f_path.suffix.lower()
            if is_ignored_sidecar_file(f_path):
                return
            if ext in SWITCH_EXTENSIONS:
                gathered_switch_files.append(f_path)
            else:
                unexpected_other_files.append(f_path)

        for f_loose in loose_candidates:
            _collect_candidate_file(f_loose)

        for sub_label, arc_info in inspected_arcs:
            extracted_sub = extract_archive_to_staging(
                arc_info,
                config,
                job_id=f"{job_dir.name}/{sub_label}",
            )
            _unpack_nested_archives_in_staging(
                extracted_sub,
                config,
                dry_run=False,
                logical_sizes={},
                max_depth=2,
            )
            for extr_file in sorted(p for p in extracted_sub.rglob("*") if p.is_file()):
                _collect_candidate_file(extr_file)

        # 3. Group Switch / Switch 2 packages by Horizon OS `family_id`
        sw_keys = config.binaries.squirrel_keys
        family_map: dict[str, list[Path]] = {}
        untagged_switch: list[Path] = []
        for dump_dir in switch2_dump_dirs:
            npdm = (
                dump_dir / "exefs" / "main.npdm"
                if (dump_dir / "exefs" / "main.npdm").is_file()
                else dump_dir / "base" / "exefs" / "main.npdm"
            )
            npdm_tid = inspect_main_npdm(npdm)
            if npdm_tid:
                fam_id, _ = classify_switch_title_id(npdm_tid)
                family_map.setdefault(fam_id, []).append(dump_dir)
            else:
                untagged_switch.append(dump_dir)
        for sw_file in gathered_switch_files:
            tids = extract_switch_title_ids_from_file(sw_file, keys_path=sw_keys)
            if tids:
                fam_id, _ = classify_switch_title_id(tids[0])
                family_map.setdefault(fam_id, []).append(sw_file)
            else:
                untagged_switch.append(sw_file)

        if len(family_map) == 1 and untagged_switch:
            sole_fam = next(iter(family_map))
            family_map[sole_fam].extend(untagged_switch)
            untagged_switch.clear()
        elif len(family_map) > 1 and untagged_switch:
            remaining_untagged: list[Path] = []
            for u_pkg in untagged_switch:
                u_key = _normalize_switch_title_key(u_pkg.stem)
                matched_fam: str | None = None
                if u_key:
                    for cand_fam, fam_pkgs in family_map.items():
                        if any(_normalize_switch_title_key(fp.stem) == u_key for fp in fam_pkgs):
                            matched_fam = cand_fam
                            break
                if matched_fam is not None:
                    family_map[matched_fam].append(u_pkg)
                else:
                    remaining_untagged.append(u_pkg)
            untagged_switch = remaining_untagged

        # 4. Convert & atomically route each Switch / Switch 2 family
        for fam_id, pkg_list in family_map.items():
            fam_is_sw2 = (
                (is_switch2_title_id(fam_id) or target_sys_id == "switch2" or any(p.suffix.lower() == ".nup" or p.is_dir() for p in pkg_list))
                and "switch2" in config.systems
            )
            fam_sys_id = "switch2" if fam_is_sw2 else "switch"
            fam_dest_dir = library_root / config.systems[fam_sys_id].folder
            fam_plat_label = "Switch 2" if fam_is_sw2 else "Switch"

            has_base_pkg = False
            for pkg in pkg_list:
                if pkg.is_dir():
                    has_base_pkg = True
                    break
                if pkg.suffix.lower() == ".nup":
                    try:
                        if inspect_nup_file(pkg, verify_toc_hash=False).has_base:
                            has_base_pkg = True
                            break
                        continue
                    except NupError:
                        pass
                if pkg.suffix.lower() == ".nsp":
                    pt = inspect_plaintext_nsp(pkg)
                    if pt.is_plaintext:
                        if pt.kind == NUP_KIND_BASE:
                            has_base_pkg = True
                            break
                        continue
                tids, from_binary = _extract_switch_tids_with_source(pkg, keys_path=sw_keys)
                if from_binary:
                    # Authoritative binary headers (PFS0/HFS0/NCA) NEVER let filename tags override role
                    if any(classify_switch_title_id(t)[1] == SwitchContentRole.BASE for t in tids):
                        has_base_pkg = True
                        break
                    continue
                if has_explicit_addon_only_tag(pkg.name):
                    continue
                if has_explicit_base_tag(pkg.name):
                    has_base_pkg = True
                    break
                if not tids:
                    # Untagged Switch package (e.g. No-Intro `.xci` without TitleID in filename)
                    has_base_pkg = True
                    break
                if any(classify_switch_title_id(t)[1] == SwitchContentRole.BASE for t in tids):
                    has_base_pkg = True
                    break

            nas_donor, existing_nas_files = find_nas_switch_family_files(
                fam_dest_dir,
                fam_id,
                config,
                game_title_hint=sanitize_rom_stem(primary_raw_name),
            )

            is_downgrade_needed = False
            if not has_base_pkg:
                if nas_donor is None:
                    deferred_notes.append(
                        f"deferred [{fam_id}] (waiting for Base game in "
                        f"`{config.paths.watch_dir.name}/` or NAS `{config.systems[fam_sys_id].folder}/`)"
                    )
                    continue

                # Post-extraction duplicate/older update guard (catches updates extracted from
                # archives whose outer filename lacked a `[v...]` tag).
                pkg_roles: set[SwitchContentRole] = set()
                for pkg in pkg_list:
                    if pkg.suffix.lower() == ".nup":
                        try:
                            ni = inspect_nup_file(pkg, verify_toc_hash=False)
                            pkg_roles.update(_nup_kind_to_role(p.kind) for p in ni.packages)
                            continue
                        except NupError:
                            pass
                    if pkg.suffix.lower() == ".nsp":
                        pt = inspect_plaintext_nsp(pkg)
                        if pt.is_plaintext:
                            pkg_roles.add(_nup_kind_to_role(pt.kind))
                            continue
                    pkg_tids = extract_switch_title_ids_from_file(pkg, keys_path=sw_keys)
                    for t in pkg_tids:
                        _, r_pkg = classify_switch_title_id(t)
                        pkg_roles.add(r_pkg)
                if pkg_roles == {SwitchContentRole.UPDATE}:
                    redundant, inc_ver, nas_ver = is_redundant_switch_update(
                        pkg_list, nas_donor, config
                    )
                    if redundant:
                        is_strictly_older = inc_ver is not None and nas_ver is not None and inc_ver < nas_ver
                        if is_strictly_older and allow_switch_downgrade:
                            is_downgrade_needed = True
                        elif is_strictly_older and hold_on_switch_downgrade:
                            downgrade_prompts.append(
                                SwitchDowngradePrompt(
                                    family_id=fam_id,
                                    incoming_version=inc_ver,
                                    nas_version=nas_ver,
                                    nas_donor_name=nas_donor.name,
                                    source_name=srcs[0].name,
                                    reason=(
                                        f"Incoming {fam_plat_label} update v{inc_ver} is older than existing v{nas_ver} "
                                        f"in `{nas_donor.name}`. Confirm to downgrade (preserves Base game + DLC)."
                                    ),
                                )
                            )
                            continue
                        else:
                            skipped_notes.append(
                                f"skipped duplicate/older {fam_plat_label} update [{fam_id}] "
                                f"(v{inc_ver} <= NAS v{nas_ver} in `{nas_donor.name}`)"
                            )
                            continue

                # Check if merging with NAS donor requires prod.keys (Switch 1 only; Switch 2 NUP is unencrypted)
                if not fam_is_sw2 and hold_on_missing_key and sw_keys is None:
                    missing_keys.append(
                        MissingKeyRequirement(
                            key_kind=KEY_KIND_SWITCH,
                            console="Nintendo Switch",
                            required_files="prod.keys",
                            reason=(
                                f"{pkg_list[0].name} needs Switch prod.keys to merge with "
                                f"your existing base game `{nas_donor.name}`."
                            ),
                            item_name=pkg_list[0].name,
                        )
                    )
                    continue

                # Copy NAS Base/Merged donor into local staging so merging runs at local NVMe speed
                donor_dir = job_dir / f"nas_donor_{fam_id}"
                donor_dir.mkdir(parents=True, exist_ok=True)
                staged_donor = donor_dir / nas_donor.name
                with nas_donor.open("rb") as fsrc, staged_donor.open("wb") as fdst:
                    shutil.copyfileobj(fsrc, fdst, length=COPY_BUFFER_BYTES)
                if is_downgrade_needed and not fam_is_sw2:
                    stripped_base_and_dlc = strip_switch_updates_from_donor(
                        staged_donor,
                        donor_dir,
                        config,
                    )
                    pkg_list = [*stripped_base_and_dlc, *pkg_list]
                else:
                    pkg_list = [staged_donor, *pkg_list]

            ordered_pkgs = sorted(pkg_list, key=lambda p: switch_package_sort_key(p, keys_path=sw_keys))
            is_multi = len(ordered_pkgs) >= 2
            has_comp = any(p.suffix.lower() in COMPRESSED_SWITCH_EXTENSIONS for p in ordered_pkgs)
            has_nup = any(p.suffix.lower() == ".nup" for p in ordered_pkgs)
            if (
                not fam_is_sw2
                and not has_nup
                and hold_on_missing_key
                and sw_keys is None
                and (is_multi or (has_comp and config.conversion.decompress_nsz))
            ):
                missing_keys.append(
                    MissingKeyRequirement(
                        key_kind=KEY_KIND_SWITCH,
                        console="Nintendo Switch",
                        required_files="prod.keys",
                        reason=(
                            f"{ordered_pkgs[0].name} requires Switch prod.keys to "
                            f"{'merge Base + Update/DLC' if is_multi else 'decompress .nsz/.xcz'}."
                        ),
                        item_name=ordered_pkgs[0].name,
                    )
                )
                continue
            conv_sub = job_dir / f"conv_{fam_id}"
            conv_sub.mkdir(parents=True, exist_ok=True)

            id_item = IdentificationResult(
                system_id=fam_sys_id,
                method=DetectionMethod.UNAMBIGUOUS_EXTENSION,
                confidence="high",
                reason=f"{fam_plat_label} family [{fam_id}] ({len(ordered_pkgs)} package(s))",
                primary_file=ordered_pkgs[0],
                companion_files=tuple(ordered_pkgs[1:]),
                is_compressed_switch=has_comp,
                is_multifile_switch=is_multi,
            )
            if fam_is_sw2 and is_downgrade_needed:
                artifact = Switch2Strategy().execute(
                    id_item,
                    conv_sub,
                    config,
                    strip_existing_updates_from_first=True,
                )
            else:
                artifact = convert_identified_item(id_item, conv_sub, config)
            r_f, m_f = route_converted_artifact(
                artifact, library_root, config, dry_run=False, overwrite_policy="upgrade"
            )
            routed_files.extend(r_f)
            m3u_files.extend(m_f)

            # Once the newly merged container is verified on NAS, remove superseded split/older family files
            # SAFETY GUARD: Never delete an existing Base or Merged game on NAS if the newly routed
            # package is only an add-on (0G, e.g. `(1U+2D)` or `(5D)`) or lacks a Base game!
            def _is_routed_addon_only(p: Path) -> bool:
                if p.suffix.lower() == ".nup":
                    try:
                        return not inspect_nup_file(p, verify_toc_hash=False).has_base
                    except NupError:
                        pass
                return has_explicit_addon_only_tag(p.name)

            new_is_addon_only = any(_is_routed_addon_only(p) for p in r_f)
            if is_multi and not new_is_addon_only and r_f and all(p.is_file() and p.stat().st_size > 0 for p in r_f):
                routed_resolved = {p.resolve() for p in r_f}
                for old_nas in existing_nas_files:
                    try:
                        if old_nas.exists() and old_nas.resolve() not in routed_resolved:
                            old_nas.unlink(missing_ok=True)
                            superseded_files.append(old_nas)
                    except OSError:
                        pass

        # 5. Handle untagged standalone Switch ROMs (e.g. gamecard `.xci` without TitleID in filename)
        if untagged_switch:
            ordered_untagged = sorted(untagged_switch, key=switch_package_sort_key)
            is_multi_u = len(ordered_untagged) >= 2
            has_comp_u = any(p.suffix.lower() in COMPRESSED_SWITCH_EXTENSIONS for p in ordered_untagged)
            if hold_on_missing_key and sw_keys is None and (is_multi_u or (has_comp_u and config.conversion.decompress_nsz)):
                missing_keys.append(
                    MissingKeyRequirement(
                        key_kind=KEY_KIND_SWITCH,
                        console="Nintendo Switch",
                        required_files="prod.keys",
                        reason=(
                            f"{ordered_untagged[0].name} requires Switch prod.keys to "
                            f"{'merge packages' if is_multi_u else 'decompress .nsz/.xcz'}."
                        ),
                        item_name=ordered_untagged[0].name,
                    )
                )
            else:
                conv_u = job_dir / "conv_untagged"
                conv_u.mkdir(parents=True, exist_ok=True)
                id_u = IdentificationResult(
                    system_id="switch",
                    method=DetectionMethod.UNAMBIGUOUS_EXTENSION,
                    confidence="high",
                    reason="Untagged Switch package(s)",
                    primary_file=ordered_untagged[0],
                    companion_files=tuple(ordered_untagged[1:]),
                    is_compressed_switch=has_comp_u,
                    is_multifile_switch=is_multi_u,
                )
                art_u = convert_identified_item(id_u, conv_u, config)
                r_u, m_u = route_converted_artifact(art_u, library_root, config, dry_run=False)
                routed_files.extend(r_u)
                m3u_files.extend(m_u)

        # 6. Route/quarantine any unexpected non-Switch files that were bundled alongside
        if unexpected_other_files:
            other_items = [
                identify_single_file(
                    p,
                    chdman_bin=config.binaries.chdman,
                    project_root=config.paths.project_root,
                )
                for p in unexpected_other_files
            ]
            r_o, m_o, q_o, s_o, e_o = _process_identified_list(
                other_items,
                job_dir / "conv_other",
                library_root,
                config,
                dry_run=False,
                isolate_errors=True,
                hold_on_missing_key=hold_on_missing_key,
                missing_keys_out=missing_keys,
            )
            routed_files.extend(r_o)
            m3u_files.extend(m_o)
            quarantined_files.extend(q_o)
            superseded_files.extend(s_o)
            item_errors.extend(e_o)

    return _build_routing_outcome(
        srcs,
        config,
        routed_files=routed_files,
        m3u_files=m3u_files,
        quarantined_files=quarantined_files,
        superseded_files=superseded_files,
        dry_run=False,
        keep_source=keep_source,
        deferred_notes=deferred_notes,
        skipped_notes=skipped_notes,
        item_errors=item_errors,
        missing_keys=missing_keys,
        downgrade_prompts=downgrade_prompts,
    )


def probe_multidisc_source_title(path: Path) -> tuple[str, int] | None:
    """
    If `path` carries a `(Disc N)` / `CD N` marker in its stem, return
    `(clean_base_title, disc_number)` so sibling archives/files in `watch_dir`
    can be bundled into a single multi-disc `.pbp` or `.m3u` pass.
    """
    raw_stem = path.name if path.is_dir() else strip_archive_suffixes(path.name)
    return parse_multidisc_info(sanitize_rom_stem(raw_stem))


def group_ingestion_batches(
    candidates: list[Path],
    config: PipelineConfig,
) -> list[tuple[str, list[Path]]]:
    """
    Partition top-level candidates into ordered `(batch_kind, paths)` tuples:
      - `"switch"`    -> Multi-item Switch TitleID family bundle (`ingest_switch_bundle`)
      - `"multidisc"` -> 2+ sibling `(Disc 1..N)` archives/files sharing a title (`ingest_multidisc_bundle`)
      - `"single"`    -> Standalone archive, folder, or ROM (`ingest_target`)
    """
    switch_grouped = group_candidates_with_switch_families(candidates, config)
    multidisc_buckets: dict[str, list[tuple[int, Path]]] = {}
    ordered_slots: list[tuple[str, object]] = []

    for group in switch_grouped:
        if len(group) > 1:
            ordered_slots.append(("switch", group))
            continue

        item = group[0]
        if ("switch" in config.systems or "switch2" in config.systems) and probe_switch_source(item, config) is not None:
            ordered_slots.append(("single", [item]))
            continue

        md_info = probe_multidisc_source_title(item)
        if md_info is not None:
            base_title, disc_num = md_info
            key = base_title.lower()
            if key not in multidisc_buckets:
                multidisc_buckets[key] = []
                ordered_slots.append(("multidisc_slot", key))
            multidisc_buckets[key].append((disc_num, item))
        else:
            ordered_slots.append(("single", [item]))

    final_batches: list[tuple[str, list[Path]]] = []
    for kind, payload in ordered_slots:
        if kind == "multidisc_slot":
            entries = sorted(
                multidisc_buckets[str(payload)],
                key=lambda pair: (pair[0], pair[1].name.lower()),
            )
            paths = [p for _, p in entries]
            if len(paths) >= 2:
                final_batches.append(("multidisc", paths))
            else:
                final_batches.append(("single", paths))
        else:
            final_batches.append((kind, list(payload)))  # type: ignore[arg-type]

    return final_batches


def ingest_multidisc_bundle(
    source_paths: list[Path],
    config: PipelineConfig,
    dry_run: bool = False,
    keep_source: bool = False,
    platform_hint: str | None = None,
    hold_on_missing_key: bool = False,
) -> RoutingOutcome:
    """
    Unified ingestion for 2+ sibling `(Disc 1..N)` archives/files/folders sharing a game title
    so PS1 multi-disc sets merge directly into a single `<Title>.pbp` in one staging pass.
    """
    ensure_local_directories(config)
    if not source_paths:
        raise RoutingError("No source paths provided for multi-disc bundle ingestion.")
    if len(source_paths) == 1:
        return ingest_target(
            source_paths[0],
            config,
            dry_run=dry_run,
            keep_source=keep_source,
            platform_hint=platform_hint,
        )

    srcs = [p.expanduser().resolve() for p in source_paths]
    for s in srcs:
        if not s.exists():
            raise RoutingError(f"Source path does not exist: {s}")

    library_root = _resolve_active_library_root(config, dry_run=dry_run)

    routed_files: list[Path] = []
    m3u_files: list[Path] = []
    quarantined_files: list[Path] = []
    quarantine_reasons: list[str] = []
    superseded_files: list[Path] = []
    item_errors: list[str] = []
    missing_keys: list[MissingKeyRequirement] = []

    with StagingJobDir(config, create=True) as job_dir:
        archives = [(idx, s) for idx, s in enumerate(srcs) if s.is_file() and is_archive(s)]
        inspected = [(idx, inspect_archive(s, config)) for idx, s in archives]
        arc_map = {idx: info for idx, info in inspected}

        if not dry_run:
            total_uncomp = sum(info.total_uncompressed_bytes for _, info in inspected if not info.is_arcade)
            if total_uncomp > 0:
                check_staging_space(total_uncomp, config)

        combined_items: list[IdentificationResult] = []
        for idx, s in enumerate(srcs):
            eff_hint = platform_hint or resolve_platform_hint_for_path(
                s, config.paths.watch_dir, config.systems
            )
            if idx in arc_map:
                arc_info = arc_map[idx]
                if arc_info.is_arcade and arc_info.arcade_system_id in config.systems:
                    r_f, m_f = _convert_and_route_arcade_archive(
                        arc_info, s, job_dir, library_root, config, dry_run=dry_run
                    )
                    routed_files.extend(r_f)
                    m3u_files.extend(m_f)
                else:
                    _, sub_items = _stage_and_identify_archive(
                        arc_info,
                        s,
                        config,
                        dry_run=dry_run,
                        job_dir=job_dir,
                        sub_id=f"src_{idx}",
                        platform_hint=eff_hint,
                    )
                    if _should_quarantine_source_archive_whole(sub_items, config):
                        quarantined_files.append(route_to_quarantine(s, config, dry_run=dry_run))
                        for sub_it in sub_items:
                            quarantine_reasons.append(_describe_quarantine_reason(sub_it, config))
                    else:
                        combined_items.extend(sub_items)
            elif s.is_dir():
                dir_items = identify_directory(
                    s,
                    chdman_bin=config.binaries.chdman,
                    project_root=config.paths.project_root,
                    platform_hint=eff_hint,
                )
                combined_items.extend(_enrich_identified_naming(dir_items, s, staging_root=s))
            else:
                single_it = identify_single_file(
                    s,
                    chdman_bin=config.binaries.chdman,
                    project_root=config.paths.project_root,
                    platform_hint=eff_hint,
                )
                combined_items.extend(_enrich_identified_naming([single_it], s))

        if combined_items:
            r_f, m_f, q_f, s_f, e_f = _process_identified_list(
                combined_items,
                job_dir,
                library_root,
                config,
                dry_run=dry_run,
                isolate_errors=(len(combined_items) > 1),
                quarantine_reasons=quarantine_reasons,
                hold_on_missing_key=hold_on_missing_key,
                missing_keys_out=missing_keys,
            )
            routed_files.extend(r_f)
            m3u_files.extend(m_f)
            quarantined_files.extend(q_f)
            superseded_files.extend(s_f)
            item_errors.extend(e_f)

    return _build_routing_outcome(
        srcs,
        config,
        routed_files=routed_files,
        m3u_files=m3u_files,
        quarantined_files=quarantined_files,
        quarantine_reasons=quarantine_reasons,
        superseded_files=superseded_files,
        dry_run=dry_run,
        keep_source=keep_source,
        item_errors=item_errors,
        missing_keys=missing_keys,
    )


def _convert_and_route_arcade_archive(
    arc_info: ArchiveInspection,
    src: Path,
    job_dir: Path,
    library_root: Path,
    config: PipelineConfig,
    *,
    dry_run: bool,
) -> tuple[list[Path], list[Path]]:
    """Run `ArcadePassthroughStrategy` (canonical rename + `.rar` -> `.zip` repack) and route to NAS."""
    arcade_item = IdentificationResult(
        system_id=arc_info.arcade_system_id,
        method=arc_info.detection_method or DetectionMethod.ARCADE_CHIP_HEURISTIC,
        confidence="high",
        reason=arc_info.reason,
        primary_file=src,
        canonical_stem=arc_info.canonical_arcade_name,
    )
    if dry_run:
        artifact = build_dry_run_artifact(arcade_item, job_dir, config)
    else:
        artifact = convert_identified_item(arcade_item, job_dir, config)
    return route_converted_artifact(artifact, library_root, config, dry_run=dry_run)


def _resolve_nested_platform_hint(path: Path, root_dir: Path, systems: dict) -> str | None:
    """Resolve a platform bucket hint from any parent subfolder of `path` inside `root_dir`."""
    try:
        rel = path.resolve().relative_to(root_dir.resolve())
    except (OSError, ValueError):
        return None
    for part in reversed(rel.parts[:-1]):
        hint = resolve_bucket_platform_hint(part, systems=systems)
        if hint is not None:
            return hint
    return None


def _ingest_archive_source(
    src: Path,
    job_dir: Path,
    library_root: Path,
    config: PipelineConfig,
    dry_run: bool,
    platform_hint: str | None = None,
    quarantine_reasons: list[str] | None = None,
    skipped_notes: list[str] | None = None,
    hold_on_missing_key: bool = False,
    missing_keys_out: list[MissingKeyRequirement] | None = None,
) -> tuple[list[Path], list[Path], list[Path], list[Path], list[str]]:
    """Inspect, extract (if non-arcade/non-keep_zip), convert, and route a single archive source."""
    arc_info = inspect_archive(src, config)

    # 1a. Arcade Trap Prevention: canonical rename + `.rar` -> `.zip` repack via ArcadePassthroughStrategy.
    if arc_info.is_arcade and arc_info.arcade_system_id in config.systems:
        r_f, m_f = _convert_and_route_arcade_archive(
            arc_info, src, job_dir, library_root, config, dry_run=dry_run
        )
        return r_f, m_f, [], [], []

    # 1b. Optional `keep_zip` cartridge policy
    if (
        len(arc_info.file_entries) == 1
        and (
            keep_sys := _can_keep_zip_passthrough(
                src, 1, arc_info.file_entries[0].suffix, config
            )
        )
    ):
        art = ConversionArtifact(
            system_id=keep_sys,
            output_files=(src,),
            converted=False,
        )
        r_f, m_f = route_converted_artifact(art, library_root, config, dry_run=dry_run)
        return r_f, m_f, [], [], []

    # 1c. Console / Disc Archive -> Stage & identify inside `job_dir`
    active_dir, items = _stage_and_identify_archive(
        arc_info,
        src,
        config,
        dry_run=dry_run,
        job_dir=job_dir,
        platform_hint=platform_hint,
    )
    if _should_quarantine_source_archive_whole(items, config) and not (
        hold_on_missing_key
        and not dry_run
        and any(_detect_missing_required_key(sub_it, config) is not None for sub_it in items)
    ):
        if quarantine_reasons is not None:
            for sub_it in items:
                quarantine_reasons.append(_describe_quarantine_reason(sub_it, config))
        return [], [], [route_to_quarantine(src, config, dry_run=dry_run)], [], []

    conv_dir = job_dir if dry_run else active_dir
    return _process_identified_list(
        items,
        conv_dir,
        library_root,
        config,
        dry_run=dry_run,
        isolate_errors=(len(items) > 1),
        quarantine_reasons=quarantine_reasons,
        skipped_notes=skipped_notes,
        hold_on_missing_key=hold_on_missing_key,
        missing_keys_out=missing_keys_out,
    )


def _ingest_directory_source(
    src: Path,
    job_dir: Path,
    library_root: Path,
    config: PipelineConfig,
    dry_run: bool,
    platform_hint: str | None = None,
    quarantine_reasons: list[str] | None = None,
    skipped_notes: list[str] | None = None,
    hold_on_missing_key: bool = False,
    missing_keys_out: list[MissingKeyRequirement] | None = None,
) -> tuple[list[Path], list[Path], list[Path], list[Path], list[str]]:
    """Identify, convert, and route a dropped directory (including any nested archives)."""
    routed_files: list[Path] = []
    m3u_files: list[Path] = []
    quarantined_files: list[Path] = []
    quarantine_reasons: list[str] = []
    superseded_files: list[Path] = []
    item_errors: list[str] = []
    missing_keys: list[MissingKeyRequirement] = []

    job_dir.mkdir(parents=True, exist_ok=True)
    loose_items = _enrich_identified_naming(
        identify_directory(
            src,
            chdman_bin=config.binaries.chdman,
            project_root=config.paths.project_root,
            platform_hint=platform_hint,
        ),
        src,
        staging_root=src,
    )
    structured_roots = find_structured_game_roots(src)
    nested_archives = sorted(
        p for p in src.rglob("*")
        if p.is_file()
        and is_archive(p)
        and not is_secondary_multipart_volume(p)
        and not is_ignored_metadata_file(p)
        and not any(p.resolve().is_relative_to(r) for r in structured_roots)
    )
    isolate_errors = (len(loose_items) + len(nested_archives)) > 1

    if loose_items:
        r_f, m_f, q_f, s_f, e_f = _process_identified_list(
            loose_items,
            job_dir,
            library_root,
            config,
            dry_run=dry_run,
            isolate_errors=isolate_errors,
            quarantine_reasons=quarantine_reasons,
            skipped_notes=skipped_notes,
            hold_on_missing_key=hold_on_missing_key,
            missing_keys_out=missing_keys_out,
        )
        routed_files.extend(r_f)
        m3u_files.extend(m_f)
        quarantined_files.extend(q_f)
        superseded_files.extend(s_f)
        item_errors.extend(e_f)

    # Also process any primary archives nested inside the dropped folder (keep_source=True until parent finishes)
    for b_kind, b_paths in group_ingestion_batches(nested_archives, config):
        sub_hint = platform_hint or _resolve_nested_platform_hint(b_paths[0], src, config.systems)
        try:
            sub_outcome = execute_ingestion_batch(
                b_kind,
                b_paths,
                config,
                dry_run=dry_run,
                keep_source=True,
                platform_hint=sub_hint,
                hold_on_missing_key=hold_on_missing_key,
            )
            routed_files.extend(sub_outcome.routed_files)
            m3u_files.extend(sub_outcome.m3u_playlists)
            quarantined_files.extend(sub_outcome.quarantined_files)
            if quarantine_reasons is not None:
                quarantine_reasons.extend(sub_outcome.quarantine_reasons)
            superseded_files.extend(sub_outcome.superseded_files)
            item_errors.extend(sub_outcome.item_errors)
            if missing_keys_out is not None and sub_outcome.missing_keys:
                missing_keys_out.extend(sub_outcome.missing_keys)
        except Exception as exc:
            if not isolate_errors:
                raise
            item_errors.append(f"{b_paths[0].name}: {exc}")

    return routed_files, m3u_files, quarantined_files, superseded_files, item_errors


def ingest_target(
    source_path: Path,
    config: PipelineConfig,
    dry_run: bool = False,
    keep_source: bool = False,
    platform_hint: str | None = None,
    hold_on_missing_key: bool = False,
    hold_on_switch_downgrade: bool = False,
    allow_switch_downgrade: bool = False,
) -> RoutingOutcome:
    """
    End-to-end atomic ingestion pipeline for a single archive, ROM/disc file, or folder:
      1. Inspect & extract (if non-arcade archive) into `.staging/<job_uuid>/`
      2. Identify target console(s) via binary headers, descriptors, bucket hints, & extension fallback
      3. Convert to optimal format (`.chd`, multi-disc PS1 `.pbp`, `.rvz`, merged Switch `.xci`, `.cci`)
      4. Commit atomically to `library_root` (`~syncthing~*.tmp` -> `os.replace`) + `.m3u`
      5. Clean up `.staging/<job_uuid>/` and move/delete `source_path`
    """
    ensure_local_directories(config)
    src = source_path.expanduser().resolve()
    if not src.exists():
        raise RoutingError(f"Source path does not exist: {src}")

    effective_hint = platform_hint or resolve_platform_hint_for_path(
        src, config.paths.watch_dir, config.systems
    )

    # Auto-install recognized console keys / PS Vita `.tsv` license DBs dropped into `drop/`
    if src.is_file() and is_recognized_key_or_tsv_drop(src, seven_zip_bin=config.binaries.seven_zip):
        if dry_run:
            return RoutingOutcome(
                source_path=src,
                post_action_taken="dry-run (would auto-install key/license into tools/)",
                dry_run=True,
                keys_installed=(src.name,),
                user_notices=(f"Recognized console key/license file `{src.name}` — would install into tools/.",),
            )
        imp = import_key_files(
            [src],
            config.paths.project_root,
            seven_zip_bin=config.binaries.seven_zip,
        )
        if imp.imported:
            installed_labels = tuple(f"{it.label} -> {it.dest_path}" for it in imp.imported)
            post_note = (
                "kept source (--keep-source)"
                if keep_source
                else _finalize_source_item(src, config, had_quarantine=False)
            )
            return RoutingOutcome(
                source_path=src,
                post_action_taken=post_note,
                dry_run=False,
                keys_installed=installed_labels,
                user_notices=(
                    f"Auto-installed {len(imp.imported)} console key/license file(s) into tools/ — ready to use immediately!",
                ),
            )

    # Delegate Switch / Switch 2 packages, archives, and folders to the family-aware bundler
    if ("switch" in config.systems or "switch2" in config.systems) and probe_switch_source(src, config) is not None:
        return ingest_switch_bundle(
            [src],
            config,
            dry_run=dry_run,
            keep_source=keep_source,
            hold_on_missing_key=hold_on_missing_key,
            hold_on_switch_downgrade=hold_on_switch_downgrade,
            allow_switch_downgrade=allow_switch_downgrade,
        )

    library_root = _resolve_active_library_root(config, dry_run=dry_run)

    quarantine_reasons: list[str] = []
    skipped_notes: list[str] = []
    missing_keys: list[MissingKeyRequirement] = []
    with StagingJobDir(config) as job_dir:
        if src.is_file() and is_archive(src):
            routed_files, m3u_files, quarantined_files, superseded_files, item_errors = _ingest_archive_source(
                src,
                job_dir,
                library_root,
                config,
                dry_run=dry_run,
                platform_hint=effective_hint,
                quarantine_reasons=quarantine_reasons,
                skipped_notes=skipped_notes,
                hold_on_missing_key=hold_on_missing_key,
                missing_keys_out=missing_keys,
            )
        elif src.is_dir():
            routed_files, m3u_files, quarantined_files, superseded_files, item_errors = _ingest_directory_source(
                src,
                job_dir,
                library_root,
                config,
                dry_run=dry_run,
                platform_hint=effective_hint,
                quarantine_reasons=quarantine_reasons,
                skipped_notes=skipped_notes,
                hold_on_missing_key=hold_on_missing_key,
                missing_keys_out=missing_keys,
            )
        else:
            job_dir.mkdir(parents=True, exist_ok=True)
            single_item = identify_single_file(
                src,
                chdman_bin=config.binaries.chdman,
                project_root=config.paths.project_root,
                platform_hint=effective_hint,
            )
            enriched = _enrich_identified_naming([single_item], src)
            routed_files, m3u_files, quarantined_files, superseded_files, item_errors = _process_identified_list(
                enriched,
                job_dir,
                library_root,
                config,
                dry_run=dry_run,
                quarantine_reasons=quarantine_reasons,
                skipped_notes=skipped_notes,
                hold_on_missing_key=hold_on_missing_key,
                missing_keys_out=missing_keys,
            )

    return _build_routing_outcome(
        [src],
        config,
        routed_files=routed_files,
        m3u_files=m3u_files,
        quarantined_files=quarantined_files,
        quarantine_reasons=quarantine_reasons,
        superseded_files=superseded_files,
        dry_run=dry_run,
        keep_source=keep_source,
        skipped_notes=skipped_notes or None,
        item_errors=item_errors,
        missing_keys=missing_keys,
    )


def execute_ingestion_batch(
    batch_kind: str,
    batch: list[Path],
    config: PipelineConfig,
    *,
    dry_run: bool = False,
    keep_source: bool = False,
    platform_hint: str | None = None,
    hold_on_missing_key: bool = False,
    hold_on_switch_downgrade: bool = False,
    allow_switch_downgrade: bool = False,
) -> RoutingOutcome:
    """Execute a `(batch_kind, batch)` tuple produced by `group_ingestion_batches`."""
    if batch_kind == "switch" and len(batch) > 1:
        return ingest_switch_bundle(
            batch,
            config,
            dry_run=dry_run,
            keep_source=keep_source,
            hold_on_missing_key=hold_on_missing_key,
            hold_on_switch_downgrade=hold_on_switch_downgrade,
            allow_switch_downgrade=allow_switch_downgrade,
        )
    if batch_kind == "multidisc" and len(batch) > 1:
        return ingest_multidisc_bundle(
            batch,
            config,
            dry_run=dry_run,
            keep_source=keep_source,
            platform_hint=platform_hint,
            hold_on_missing_key=hold_on_missing_key,
        )
    return ingest_target(
        batch[0],
        config,
        dry_run=dry_run,
        keep_source=keep_source,
        platform_hint=platform_hint,
        hold_on_missing_key=hold_on_missing_key,
        hold_on_switch_downgrade=hold_on_switch_downgrade,
        allow_switch_downgrade=allow_switch_downgrade,
    )
