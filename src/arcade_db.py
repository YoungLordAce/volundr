"""Arcade detection (FBNeo CRC32 DB + hardened heuristics) and 5-way sub-platform classification.

Routes MAME / FinalBurn Neo ROM archives into Cocoon FE's five arcade folders:
  - `cps1`   (Capcom Play System I & CPS-1.5 QSound)
  - `cps2`   (Capcom Play System II)
  - `cps3`   (Capcom Play System III)
  - `neogeo` (SNK Neo Geo MVS / AES)
  - `fbneo`  (All other arcade hardware supported by FinalBurn Neo)

Primary identification tier uses zero-extraction chip CRC32 hashes from `.zip` central
directories and `7z l -slt` listings against the bundled `src/data/fbneo_crc.json.gz`
index (~8,800+ official FBNeo romsets), enabling canonical emulator shortname renaming
(e.g. `Street Fighter II (romsite.co).zip` -> `sf2.zip`). Unlisted romhacks/homebrew
fall back to hardened chip-layout and exact shortname heuristics.
"""

from __future__ import annotations

import collections
import functools
import gzip
import json
import re
from dataclasses import dataclass
from pathlib import Path

from src.constants import (
    ARCADE_IGNORABLE_SIDECAR_EXTENSIONS as IGNORABLE_SIDECAR_EXTENSIONS,
    MARKDOWN_DOC_STEMS,
)
from src.models import ArchiveEntry, DetectionMethod

DEFAULT_FBNEO_CRC_DB_PATH = Path(__file__).resolve().parent / "data" / "fbneo_crc.json.gz"

# Any archive containing even ONE of these console/disc/document extensions is NOT an arcade set.
NON_ARCADE_EXTENSIONS: frozenset[str] = frozenset({
    # Disc images & descriptors
    ".iso", ".cue", ".gdi", ".ccd", ".mds", ".mdf", ".chd", ".rvz",
    ".wbfs", ".gcm", ".gcz", ".ciso", ".m3u", ".nrg", ".ecm", ".cdi",
    # Nintendo handhelds & consoles
    ".nes", ".fds", ".unf", ".unif", ".sfc", ".smc", ".fig", ".swc",
    ".gb", ".sgb", ".gbc", ".cgb", ".vb", ".vboy", ".gba", ".agb", ".nds", ".dsi", ".ids", ".srl",
    ".3ds", ".cci", ".cxi", ".cfa", ".zcci", ".cia", ".3dsx",
    ".n64", ".z64", ".v64", ".ndd",
    ".wad", ".wux", ".wua", ".wud", ".wuhb", ".rpx",
    ".app", ".h3", ".tmd", ".tik", ".cert",
    ".nsp", ".xci", ".nsz", ".xcz",
    # Sony handhelds & consoles
    ".cso", ".zso", ".pbp", ".pkg", ".vpk", ".dpt", ".sfo", ".suprx", ".skprx", ".self", ".psarc",
    # Sega / NEC / Other consoles
    ".md", ".smd", ".gen", ".32x", ".sms", ".gg", ".sg",
    ".pce", ".sgx", ".ws", ".wsc", ".ngp", ".ngc",
    ".a26", ".a52", ".a78", ".lnx", ".lyx", ".j64", ".jag", ".col", ".int", ".mx1", ".mx2", ".vec",
    # Common PC / non-ROM archive payloads
    ".exe", ".msi", ".dll", ".bat", ".sh", ".apk", ".ipa",
    ".pdf", ".epub", ".mp3", ".flac", ".ogg", ".wav", ".mp4", ".mkv", ".avi",
    ".zip", ".7z", ".rar",
})

# Cue-less multi-track CD-ROM patterns (e.g. `Track 01.bin`, `Game (Track 2).bin`) must NEVER match Arcade.
_CD_TRACK_FILENAME_RE = re.compile(r"(?:\btrack[\s._-]*\d+\b|\(track\s*\d+\))", re.IGNORECASE)
_CD_TRACK_EXTS: frozenset[str] = frozenset({".bin", ".img", ".raw", ".iso", ".wav"})

# Explicit arcade chip extensions & board-socket suffixes (e.g. .rom, .ic12, .7f, .p1, .q01)
ARCADE_CHIP_EXPLICIT_EXTS: frozenset[str] = frozenset({
    ".rom", ".bin", ".pal", ".chr", ".prg", ".key", ".nv", ".nvram", ".eeprom",
    ".snd", ".cpu", ".gfx", ".sub", ".main", ".bios", ".sfix", ".lo", ".sp1",
    ".p1", ".p2", ".p3", ".c1", ".c2", ".c3", ".c4", ".c5", ".c6", ".c7", ".c8",
    ".s1", ".m1", ".v1", ".v2", ".v3", ".v4",
})

# Matches IC/U socket suffixes (.ic1, .u24), board coordinates (.7f, .10d, .1a), or split banks (.01, .q02, .m01)
_CHIP_EXT_RE = re.compile(
    r"^\.(?:ic\d+[a-z]?|u\d+[a-z]?|[0-9]{1,3}[a-z]{0,2}|[a-z][0-9]{1,3}[a-z]?)$",
    re.IGNORECASE,
)

# Matches classic EPROM/mask-ROM filenames even when extensionless (e.g. epr-12345, mpr-15398, 201-p1, 10, sf2_23a)
_CHIP_NAME_RE = re.compile(
    r"^(?:(?:epr|mpr|opr|fpr|gpr|tpr)[-_]?\d+|[0-9]{2,3}|[0-9a-z]{2,8}[-_][0-9a-z]{1,5})$",
    re.IGNORECASE,
)

# SNK Neo Geo chip nomenclature: e.g. `201-p1.p1`, `265-c1.bin`, `052-s1.s1`, `096-m1.m1`, `242-v1.v1`
_NEOGEO_CHIP_RE = re.compile(
    r"^(?:[0-9]{3}|ng[0-9a-z]+)-[pcsmv][1-9]",
    re.IGNORECASE,
)
_NEOGEO_BIOS_FILES: frozenset[str] = frozenset({
    "000-lo.lo", "sfix.sfix", "sm1.sm1", "sp-s2.sp1", "sp-s.sp1", "sp-u2.sp1", "uni-bios.rom",
})

# CPS3 SIMM bank filenames inside CPS3 zips
_CPS3_SIMM_NAMES: frozenset[str] = frozenset({
    "10", "11", "20", "21", "30", "31", "40", "41", "50", "51", "60", "61",
})

# CPS2 QSound + encrypted program split naming
_CPS2_PROG_RE = re.compile(r"\.(?:0[3-9][a-z]?|10[a-z]?)$", re.IGNORECASE)
_CPS2_QSOUND_RE = re.compile(r"\.(?:q0[1-9][a-z]?|m0[1-9][a-z]?)$", re.IGNORECASE)

# ------------------------------------------------------------------------------
# Exact Fallback Shortname Sets (used only when CRC DB does not match AND DB
# shortname lookup does not contain the stem — replaces unsafe `startswith`
# prefixes like `"dino"` -> `dinorex` and `"sf2"` -> `sf2049`).
# ------------------------------------------------------------------------------
CPS3_EXACT_SHORTNAMES: frozenset[str] = frozenset({
    "cps3boot", "sfiii", "sfiiin", "sfiii2", "sfiii2n", "sfiii3", "sfiii3n", "sfiii3nr1", "sfiii3u",
    "jojo", "jojon", "jojoba", "jojoban", "jojobanr1", "redearth", "redearthn", "warzard", "warzardr1",
})

CPS2_EXACT_SHORTNAMES: frozenset[str] = frozenset({
    "qsound", "qsound_hle", "ssf2", "ssf2t", "ssf2tu", "ssf2xj", "hsf2", "hsf2a", "hsf2j",
    "xmcota", "xmcotau", "msh", "mshu", "nwarr", "vhunt2", "vsav", "vsavu", "vsav2",
    "cybots", "cybotsu", "sfa", "sfau", "sfa2", "sfa2u", "sfa3", "sfa3u", "sfz", "sfz2", "sfz3",
    "xmvsf", "xmvsfu", "mshvsf", "mshvsfu", "mvsc", "mvscu", "dstlk", "ringdest", "armwar",
    "avsp", "avspu", "ddtod", "ddtodu", "ddsom", "ddsomu", "ecofghtr", "gigawing", "mmatrix",
    "mpang", "progear", "progearu", "pzloop2", "puzzloop2", "spf2t", "sgemf", "pfghtj",
    "csclub", "dimahoo", "gmahou", "19xx", "1944", "batcir", "choko", "jyangoku",
    "megaman2", "megamn2", "rockman2", "rmancp2",
})

CPS1_EXACT_SHORTNAMES: frozenset[str] = frozenset({
    "forgottn", "lostwrld", "ghouls", "ghoulsu", "daimakai", "strider", "strideru", "dynwar",
    "tenchi", "willow", "unsquad", "area88", "ffight", "ffightu", "1941", "mercs",
    "senjo", "mtwins", "chikij", "msword", "mswordu", "cawing", "usnavy", "nemo",
    "sf2", "sf2ce", "sf2ceua", "sf2ceub", "sf2ceuc", "sf2hf", "sf2hfu", "sf2t", "sf2ue", "sf2ua", "sf2ub",
    "sf2j", "sf2rb", "sf2red", "sf2koryu", "sf2m1", "sf2m2", "sf2m3", "sf2m4", "sf2m5", "sf2m6", "sf2m7",
    "3wonders", "wonder3", "kod", "kodu", "kodj", "kodb", "captcomm", "captcommu",
    "knights", "knightsu", "varth", "varthu", "cworld2j", "qad", "qtono2",
    "wof", "wofu", "wofj", "dino", "dinou", "dinoj", "cadillac", "punisher", "punisheru",
    "slammast", "mbomber", "mbombrd", "pnickj", "pang3", "megaman", "rockmanj",
    "ganbare", "pokonyan", "sfzch", "fcrash",
})

NEOGEO_EXACT_SHORTNAMES: frozenset[str] = frozenset({
    "neogeo", "neocdz", "mslug", "mslug2", "mslug2t", "mslugx", "mslug3", "mslug3h", "mslug4", "mslug5",
    "kof94", "kof95", "kof96", "kof97", "kof98", "kof99", "kof2000", "kof2001", "kof2002", "kof2003",
    "samsho", "samsho2", "samsho3", "samsho4", "samsho5", "samsh5sp",
    "fatfury1", "fatfury2", "fatfury3", "fatfursp", "rbff1", "rbff2", "rbffspec", "garou",
    "aof", "aof2", "aof3", "lastblad", "lastbld2", "shocktro", "shocktr2",
    "blazstar", "pulstar", "viewpoin", "wjammers", "windjamm", "turfmast", "twinspri",
    "spinmast", "nam1975", "maglord", "cyberlip", "sengoku", "sengoku2", "sengoku3",
    "wh1", "wh2", "wh2j", "whp", "svc", "matrim", "rotd", "nitd", "sonicwi2", "sonicwi3",
    "zedblade", "wakuwak7", "kabukikl", "karnovr", "breakers", "breakrev", "ninjamas",
    "ragnagrd", "overtop", "neodrift", "neobombe", "neomrdo", "panicbom", "pbobblen", "pbobbl2n",
    "magdrop2", "magdrop3", "miexchng", "moneyidp", "ghostlop", "tophuntr", "mutnat", "roboarmy",
    "eightman", "burningf", "crsword", "thrashr", "alpham2", "androdun", "lresort", "preisle2",
    "s1945p", "zupapa", "bangbead", "flipshot", "ganryu", "goalx3", "gowcaizr", "gururin",
    "janshin", "joyjoy", "kotm", "kotm2", "lbowling", "legendos", "puzzledp", "puzzldpr",
    "savagere", "kizuna", "sdodgeb", "socbrawl", "ssideki", "ssideki2", "ssideki3", "ssideki4",
    "stakwin", "stakwin2", "strhoop", "superspy", "3countb", "2020bb", "fbfrenzy", "ridhero",
})

MAX_SINGLE_ARCADE_CHIP_BYTES = 128 * 1024 * 1024  # 128 MiB ceiling per ROM chip


# ------------------------------------------------------------------------------
# Bundled FBNeo CRC32 Index Loader & Matcher
# ------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class FbneoCrcIndex:
    """In-memory index materialized from `src/data/fbneo_crc.json.gz`."""

    subsystems: tuple[str, ...]
    bios_crcs: frozenset[str]
    sets: dict[str, tuple[int, frozenset[str], bool, str | None]]
    crc_to_sets: dict[str, tuple[str, ...]]


def _build_index_from_dict(raw: dict) -> FbneoCrcIndex:
    subsystems = tuple(raw["subsystems"])
    bios_crcs = frozenset(c.lower() for c in raw.get("bios_crcs", ()))
    sets_parsed: dict[str, tuple[int, frozenset[str], bool, str | None]] = {}
    rev_lists: dict[str, list[str]] = collections.defaultdict(list)

    for shortname, entry in raw.get("sets", {}).items():
        sub_code = int(entry[0])
        crcs = frozenset(c.lower() for c in entry[1])
        is_bios = bool(entry[2])
        parent = str(entry[3]) if len(entry) >= 4 and entry[3] else None
        sets_parsed[shortname] = (sub_code, crcs, is_bios, parent)
        for c in crcs:
            rev_lists[c].append(shortname)

    crc_to_sets = {c: tuple(names) for c, names in rev_lists.items()}
    return FbneoCrcIndex(
        subsystems=subsystems,
        bios_crcs=bios_crcs,
        sets=sets_parsed,
        crc_to_sets=crc_to_sets,
    )


@functools.lru_cache(maxsize=4)
def load_fbneo_crc_db(db_path: Path | None = None) -> FbneoCrcIndex | None:
    """Lazily load and cache the bundled FBNeo CRC32 index (returns `None` if unavailable)."""
    target = db_path or DEFAULT_FBNEO_CRC_DB_PATH
    if not target.is_file():
        return None
    try:
        with gzip.open(target, "rb") as gz:
            raw = json.loads(gz.read().decode("utf-8"))
        return _build_index_from_dict(raw)
    except Exception:
        return None


def match_fbneo_crc_db(
    entries: tuple[ArchiveEntry, ...] | list[ArchiveEntry],
    archive_stem: str = "",
    *,
    db: FbneoCrcIndex | None = None,
) -> tuple[str, str, str] | None:
    """
    Match archive entries' CRC32 hashes against the bundled FBNeo romset database.

    Requires `>= 1` non-BIOS game-chip CRC match for game romsets, or `>= 1` BIOS-chip
    match when the archive contains exclusively shared BIOS chips (e.g. `neogeo.zip`).

    Returns `(subsystem_id, canonical_shortname, reason)` or `None` if no match.
    """
    index = db if db is not None else load_fbneo_crc_db()
    if index is None:
        return None

    candidate_files = [
        e for e in entries
        if not e.is_dir and e.suffix not in IGNORABLE_SIDECAR_EXTENSIONS
    ]
    if not candidate_files:
        return None

    archive_crcs: set[str] = set()
    for e in candidate_files:
        if e.crc32 is not None and e.crc32 != 0:
            archive_crcs.add(f"{e.crc32 & 0xFFFFFFFF:08x}")

    if not archive_crcs:
        return None

    stem_low = archive_stem.strip().lower()
    game_crcs = archive_crcs - index.bios_crcs
    bios_hit_crcs = archive_crcs & index.bios_crcs

    # 1. Primary path: archive has >= 1 non-BIOS game-identifying chip CRC
    if game_crcs:
        candidate_names: set[str] = set()
        for c in game_crcs:
            for name in index.crc_to_sets.get(c, ()):
                if not index.sets[name][2]:  # Exclude BIOS sets when game chips are present
                    candidate_names.add(name)

        if candidate_names:
            # First pass: determine which candidate parent sets achieved 100% own-CRC coverage
            # (used so merged archives containing parent + clones pick the parent rather than a clone).
            full_own_parents: set[str] = set()
            stats: dict[str, tuple[int, int, int, int, str | None]] = {}
            for name in candidate_names:
                sub_code, own_crcs, _is_bios, parent = index.sets[name]
                own_hits = len(game_crcs & own_crcs)
                if own_hits <= 0:
                    continue
                own_total = len(own_crcs)
                full_own = 1 if own_hits == own_total else 0
                if parent is None and full_own:
                    full_own_parents.add(name)
                if parent is not None and parent in index.sets:
                    parent_crcs = index.sets[parent][1]
                    combined_hits = len(game_crcs & (own_crcs | parent_crcs))
                else:
                    combined_hits = own_hits
                stats[name] = (sub_code, own_hits, own_total, combined_hits, parent)

            if stats:
                best_name: str | None = None
                best_key: tuple | None = None
                total_archive_game_crcs = len(game_crcs)

                for name, (_sub_code, own_hits, own_total, combined_hits, parent) in stats.items():
                    full_own = 1 if own_hits == own_total else 0
                    stem_exact = 1 if (stem_low == name) else 0
                    is_parent = 1 if parent is None else 0
                    subsumed_by_parent = (
                        1 if (parent is not None and parent in full_own_parents and not stem_exact) else 0
                    )
                    archive_cov = round(combined_hits / total_archive_game_crcs, 6)
                    own_recall = round(own_hits / own_total, 6)

                    rank_key = (
                        1 - subsumed_by_parent,
                        full_own,
                        archive_cov,
                        combined_hits,
                        own_recall,
                        stem_exact,
                        is_parent,
                        own_hits,
                        -len(name),
                    )
                    if best_key is None or rank_key > best_key:
                        best_key = rank_key
                        best_name = name

                if best_name is not None:
                    sub_code, own_hits, own_total, combined_hits, _parent = stats[best_name]
                    # Guard single-file archives (e.g. a single raw console `.bin`) against accidental
                    # 1-chip CRC32 collisions with large multi-chip arcade boards unless the romset
                    # itself expects <= 2 signature chips (e.g. split 1-chip clone) or stem matches.
                    if (
                        len(candidate_files) == 1
                        and (own_hits / own_total) < 0.5
                        and stem_low != best_name
                    ):
                        best_name = None

                if best_name is not None:
                    sub_code, own_hits, own_total, combined_hits, _parent = stats[best_name]
                    subsystem = index.subsystems[sub_code]
                    reason = (
                        f"Matched FBNeo CRC32 DB romset `{best_name}` -> {subsystem} "
                        f"({combined_hits}/{total_archive_game_crcs} game chips matched, "
                        f"{own_hits}/{own_total} signature CRCs)"
                    )
                    return subsystem, best_name, reason

    # 2. BIOS archive path: archive contains BIOS chips and zero game-identifying DB matches
    if bios_hit_crcs:
        bios_candidates: set[str] = set()
        for c in bios_hit_crcs:
            for name in index.crc_to_sets.get(c, ()):
                if index.sets[name][2]:
                    bios_candidates.add(name)

        # Only treat as a BIOS archive when the archive is predominantly BIOS chips
        # (not an unlisted homebrew game that merely bundles 1 shared PAL/BIOS chip).
        if bios_candidates and (len(bios_hit_crcs) / len(archive_crcs) >= 0.5):
            best_bios: str | None = None
            best_bios_key: tuple | None = None
            best_hits = 0
            best_total = 0

            for name in bios_candidates:
                _sub_code, own_crcs, _is_bios, _parent = index.sets[name]
                hits = len(bios_hit_crcs & own_crcs)
                if hits <= 0:
                    continue
                stem_exact = 1 if (stem_low == name) else 0
                rank_key = (
                    round(hits / len(bios_hit_crcs), 6),
                    hits,
                    round(hits / len(own_crcs), 6),
                    stem_exact,
                    -len(name),
                )
                if best_bios_key is None or rank_key > best_bios_key:
                    best_bios_key = rank_key
                    best_bios = name
                    best_hits = hits
                    best_total = len(own_crcs)

            if best_bios is not None:
                sub_code = index.sets[best_bios][0]
                subsystem = index.subsystems[sub_code]
                reason = (
                    f"Matched FBNeo CRC32 DB BIOS set `{best_bios}` -> {subsystem} "
                    f"({best_hits}/{best_total} BIOS chips matched)"
                )
                return subsystem, best_bios, reason

    return None


def _has_multitrack_cd_pattern(candidate_chips: list[ArchiveEntry]) -> str | None:
    """Return offending filename if entries resemble a cue-less multi-track CD dump (`Track 01.bin`)."""
    for entry in candidate_chips:
        if entry.suffix in _CD_TRACK_EXTS and _CD_TRACK_FILENAME_RE.search(entry.filename):
            return entry.filename
    return None


def _match_shortname(archive_stem: str) -> str | None:
    """Match normalized archive stem against exact FBNeo DB / fallback shortname sets (no unsafe prefixes)."""
    stem = archive_stem.strip().lower()
    if not stem or " " in stem:
        # Full human-readable titles ("Street Fighter II (USA)") rely on CRC DB / chip heuristics
        return None

    # 1. Exact lookup in the bundled 8,800+ FBNeo DB (eliminates prefix collisions like `dinorex` -> `fbneo`)
    db = load_fbneo_crc_db()
    if db is not None and stem in db.sets:
        return db.subsystems[db.sets[stem][0]]

    # 2. Exact curated fallback sets (when DB is absent or for unlisted clone stems)
    if stem in CPS3_EXACT_SHORTNAMES:
        return "cps3"
    if stem in CPS2_EXACT_SHORTNAMES:
        return "cps2"
    if stem in CPS1_EXACT_SHORTNAMES:
        return "cps1"
    if stem in NEOGEO_EXACT_SHORTNAMES:
        return "neogeo"
    return None


def _is_arcade_chip_entry(entry: ArchiveEntry) -> bool:
    """Return True if an archive entry looks like an arcade IC/PROM/EPROM dump."""
    if entry.size <= 0 or entry.size > MAX_SINGLE_ARCADE_CHIP_BYTES:
        return False

    ext = entry.suffix
    fname = entry.filename.lower()

    if ext in ARCADE_CHIP_EXPLICIT_EXTS:
        return True
    if ext and _CHIP_EXT_RE.match(ext):
        return True
    if not ext and (_CHIP_NAME_RE.match(fname) or fname in _CPS3_SIMM_NAMES):
        return True
    return False


def _detect_subplatform_by_chips(chip_entries: list[ArchiveEntry]) -> tuple[str | None, str]:
    """Inspect internal chip filenames/sizes to pinpoint `cps3`, `cps2`, or `neogeo`."""
    filenames = [e.filename.lower() for e in chip_entries]

    # 1. Neo Geo: `NNN-p1`, `NNN-c1`, `sfix.sfix`, `000-lo.lo`, etc.
    ng_hits = sum(
        1 for fn in filenames
        if _NEOGEO_CHIP_RE.match(fn) or fn in _NEOGEO_BIOS_FILES or fn.startswith("uni-bios")
    )
    if ng_hits >= 2 or any(fn in _NEOGEO_BIOS_FILES for fn in filenames):
        return "neogeo", f"Matched SNK Neo Geo MVS/AES chip layout ({ng_hits} chip hits)"

    # 2. CPS3: SIMM bank files (`10`, `20`, `30`, ...) or `cps3boot`
    simm_hits = sum(1 for fn in filenames if fn in _CPS3_SIMM_NAMES or "simm" in fn)
    if simm_hits >= 2:
        return "cps3", f"Matched Capcom CPS-3 SIMM ROM banks ({simm_hits} banks)"

    # 3. CPS2: 20-byte `.key` encryption file or QSound `.q0*`/`.m0*` + `.03*`/`.04*`
    has_cps2_key = any(e.suffix == ".key" and e.size <= 64 for e in chip_entries)
    if has_cps2_key:
        return "cps2", "Found Capcom CPS-2 encryption `.key` chip"

    has_cps2_prog = any(_CPS2_PROG_RE.search(fn) for fn in filenames)
    has_cps2_qsnd = any(_CPS2_QSOUND_RE.search(fn) for fn in filenames)
    if has_cps2_prog and has_cps2_qsnd:
        return "cps2", "Matched Capcom CPS-2 program + QSound ROM layout"

    return None, ""


def classify_arcade_archive(
    archive_stem: str,
    entries: tuple[ArchiveEntry, ...] | list[ArchiveEntry],
) -> tuple[bool, str | None, str | None, DetectionMethod | None, str]:
    """
    Determine whether an archive is an Arcade ROM set and classify its sub-platform.

    Returns `(is_arcade, system_id, canonical_arcade_name, detection_method, reason)`.
    If `is_arcade` is False, returns `(False, None, None, None, reason)`.
    """
    files = [e for e in entries if not e.is_dir]
    if not files:
        return False, None, None, None, "Archive contains no files"

    # Gate 1: Any unambiguous console/disc/non-ROM extension immediately disqualifies Arcade
    # (Allow tiny Markdown docs like `README.md` inside arcade zips without confusing them with Genesis `.md` ROMs.)
    for entry in files:
        if entry.suffix in NON_ARCADE_EXTENSIONS:
            if (
                entry.suffix == ".md"
                and entry.size < 32768
                and Path(entry.filename).stem.strip().lower() in MARKDOWN_DOC_STEMS
            ):
                continue
            return (
                False,
                None,
                None,
                None,
                f"Contains console/non-arcade file '{entry.filename}' ({entry.suffix})",
            )

    # Filter out harmless sidecar text/readme files
    candidate_chips = [e for e in files if e.suffix not in IGNORABLE_SIDECAR_EXTENSIONS]
    if not candidate_chips:
        return False, None, None, None, "Archive contains only sidecar text/image files"

    # Gate 1b: Disqualify cue-less multi-track CD dumps (`Track 01.bin`, `Track 02.bin`, ...)
    cd_track_hit = _has_multitrack_cd_pattern(candidate_chips)
    if cd_track_hit is not None:
        return (
            False,
            None,
            None,
            None,
            f"Contains multi-track CD-ROM pattern ('{cd_track_hit}'), not an arcade chip set",
        )

    # Gate 2: Directory depth check (MAME/FBNeo sets are flat or max 1 clone/wrapper subfolder deep)
    max_depth = max(e.path.count("/") for e in candidate_chips)
    if max_depth > 1:
        return False, None, None, None, f"Internal directory depth ({max_depth}) exceeds arcade set layout"

    # Primary Tier (Tier 2): Zero-extraction FBNeo chip CRC32 DB lookup
    if not any(e.size > MAX_SINGLE_ARCADE_CHIP_BYTES for e in candidate_chips):
        crc_hit = match_fbneo_crc_db(candidate_chips, archive_stem=archive_stem)
        if crc_hit is not None:
            crc_sys, canon_name, crc_reason = crc_hit
            return (
                True,
                crc_sys,
                canon_name,
                DetectionMethod.ARCADE_CRC_DB,
                crc_reason,
            )

    # Fallback Heuristic Tier (unlisted romhacks / homebrew):
    # Gate 3: Protect single-file `.bin` console ROMs (e.g. Sega Genesis or raw single-track CD)
    shortname_hit = _match_shortname(archive_stem)
    if len(candidate_chips) == 1:
        only = candidate_chips[0]
        if shortname_hit is None or only.size > 16 * 1024 * 1024:
            return (
                False,
                None,
                None,
                None,
                f"Single-file archive ('{only.filename}') treated as console/raw image, not multi-chip arcade",
            )

    # Gate 4: Chip pattern ratio check
    chip_matches = sum(1 for e in candidate_chips if _is_arcade_chip_entry(e))
    chip_ratio = chip_matches / len(candidate_chips)
    if chip_ratio < 0.6 or any(e.size > MAX_SINGLE_ARCADE_CHIP_BYTES for e in candidate_chips):
        return (
            False,
            None,
            None,
            None,
            f"Chip heuristic ratio too low ({chip_matches}/{len(candidate_chips)} matched)",
        )

    # Confirmed Arcade Set via heuristic! Determine Cocoon FE target (`cps1`, `cps2`, `cps3`, `neogeo`, `fbneo`)
    chip_sys, chip_reason = _detect_subplatform_by_chips(candidate_chips)
    if chip_sys is not None:
        return (
            True,
            chip_sys,
            None,
            DetectionMethod.ARCADE_CHIP_HEURISTIC,
            f"{chip_reason} ({len(candidate_chips)} ROM chips)",
        )

    if shortname_hit is not None:
        return (
            True,
            shortname_hit,
            None,
            DetectionMethod.ARCADE_SHORTNAME,
            f"Matched FBNeo/MAME shortname '{archive_stem.lower()}' -> {shortname_hit} ({len(candidate_chips)} ROM chips)",
        )

    return (
        True,
        "fbneo",
        None,
        DetectionMethod.ARCADE_CHIP_HEURISTIC,
        f"Matched multi-chip Arcade ROM pattern ({chip_matches}/{len(candidate_chips)} chips) -> fbneo",
    )
