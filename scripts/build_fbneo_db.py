#!/usr/bin/env python3
"""Build and verify Völundr's bundled FBNeo CRC32 arcade romset database (`src/data/fbneo_crc.json.gz`).

Fetches/parses Libretro's official FinalBurn Neo ClrMamePro XML DAT(s), separates
shared BIOS/device/PAL chips from game-identifying ROM chips using explicit BIOS tags
plus cross-family frequency analysis, and compiles a compact gzipped JSON index mapping
romset shortnames and chip CRC32 hashes to Cocoon FE's 5 arcade folders:
  - 0: `fbneo`
  - 1: `cps1`
  - 2: `cps2`
  - 3: `cps3`
  - 4: `neogeo`

Usage:
    python scripts/build_fbneo_db.py --build
    python scripts/build_fbneo_db.py --build --dat-dir /path/to/local/dats
    python scripts/build_fbneo_db.py --verify
"""

from __future__ import annotations

import argparse
import collections
import gzip
import json
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

DEFAULT_OUTPUT_PATH = PROJECT_ROOT / "src" / "data" / "fbneo_crc.json.gz"

SUBSYSTEMS: tuple[str, ...] = ("fbneo", "cps1", "cps2", "cps3", "neogeo")
SUBSYSTEM_TO_CODE: dict[str, int] = {name: idx for idx, name in enumerate(SUBSYSTEMS)}

# Official Libretro FBNeo ClrMamePro XML DAT URLs
FBNEO_DAT_BASE_URL = "https://raw.githubusercontent.com/libretro/FBNeo/master/dats/"
OFFICIAL_ARCADE_DAT_NAME = "FinalBurn Neo (ClrMame Pro XML, Arcade only).dat"
OFFICIAL_NEOGEO_DAT_NAME = "FinalBurn Neo (ClrMame Pro XML, Neogeo only).dat"

# Any CRC appearing in >= this many distinct parent families is treated as a shared
# BIOS / device / PAL chip (e.g. Neo Geo BIOS, PGM BIOS, CPS1 PALs, CPS2 Phoenix key).
SHARED_CHIP_FAMILY_THRESHOLD = 10

# Trivial blank all-0x00 / all-0xFF power-of-2 ROM fills (unprogrammed EEPROMs/NVRAMs)
# must never be treated as unique game-identifying signatures.
TRIVIAL_BLANK_CRCS: frozenset[str] = frozenset(
    f"{zlib.crc32(bytes([fill]) * (1 << exp)) & 0xFFFFFFFF:08x}"
    for fill in (0x00, 0xFF)
    for exp in range(4, 25)  # 16 B .. 16 MiB
)

# Known BIOS/device shortnames (defensive supplement to XML `isbios="yes"` / `isdevice="yes"`).
KNOWN_BIOS_SHORTNAMES: frozenset[str] = frozenset({
    "neogeo",
    "neocdz",
    "qsound",
    "qsound_hle",
    "pgm",
    "skns",
    "ym2608",
    "namcoc69",
    "namcoc70",
    "namcoc75",
    "decocass",
    "isgsm",
    "midssio",
    "bubsys",
    "cchip",
    "atarisy1",
    "nmk004",
    "model1io",
    "model1io2",
    "systemy2",
})


def classify_subsystem(sourcefile: str, shortname: str, default_subsystem: str = "fbneo") -> str:
    """Map an FBNeo XML `sourcefile` attribute to Cocoon FE's 5 arcade buckets."""
    sf = sourcefile.strip().lower().replace("\\", "/")
    if "d_cps1" in sf or "/cps1/" in sf:
        return "cps1"
    if "d_cps2" in sf or "/cps2/" in sf:
        return "cps2"
    if "d_cps3" in sf or "/cps3/" in sf:
        return "cps3"
    if "d_neogeo" in sf or sf.startswith("neogeo/"):
        return "neogeo"
    if shortname.lower() in ("neogeo", "neocdz"):
        return "neogeo"
    return default_subsystem


def _normalize_crc(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip().lower()
    if len(cleaned) > 8:
        return None
    try:
        val = int(cleaned, 16)
    except ValueError:
        return None
    if val == 0:
        return None
    return f"{val:08x}"


def parse_dat_bytes(
    xml_bytes: bytes,
    *,
    default_subsystem: str = "fbneo",
) -> dict[str, dict]:
    """Parse a ClrMamePro / Logiqx XML DAT into intermediate per-romset records."""
    root = ET.fromstring(xml_bytes)
    parsed: dict[str, dict] = {}

    game_elems = list(root.findall("game")) + list(root.findall("machine"))
    for elem in game_elems:
        name = (elem.attrib.get("name") or "").strip().lower()
        if not name:
            continue

        cloneof = (elem.attrib.get("cloneof") or "").strip().lower() or None
        romof = (elem.attrib.get("romof") or "").strip().lower() or None
        sourcefile = (elem.attrib.get("sourcefile") or "").strip()
        comment = (elem.findtext("comment") or "").strip().lower()

        is_bios = (
            elem.attrib.get("isbios", "").lower() == "yes"
            or elem.attrib.get("isdevice", "").lower() == "yes"
            or comment == "bios only"
            or name in KNOWN_BIOS_SHORTNAMES
        )

        subsystem = classify_subsystem(sourcefile, name, default_subsystem=default_subsystem)

        all_crcs: list[str] = []
        own_crcs: list[str] = []
        seen_all: set[str] = set()
        seen_own: set[str] = set()

        for rom in elem.findall("rom"):
            status = (rom.attrib.get("status") or "").strip().lower()
            if status == "nodump":
                continue
            crc = _normalize_crc(rom.attrib.get("crc"))
            if not crc:
                continue
            if crc not in seen_all:
                seen_all.add(crc)
                all_crcs.append(crc)
            # In ClrMamePro XML, `merge="..."` marks ROMs inherited from the parent/BIOS.
            if not rom.attrib.get("merge") and crc not in seen_own:
                seen_own.add(crc)
                own_crcs.append(crc)

        if not all_crcs:
            continue

        parsed[name] = {
            "name": name,
            "subsystem": subsystem,
            "cloneof": cloneof,
            "romof": romof,
            "is_bios": is_bios,
            "all_crcs": all_crcs,
            "own_crcs": own_crcs,
        }

    return parsed


def compile_fbneo_db(
    raw_sets: dict[str, dict],
    *,
    source_label: str = "libretro/FBNeo (ClrMame Pro XML, Arcade only)",
    shared_threshold: int = SHARED_CHIP_FAMILY_THRESHOLD,
) -> dict:
    """
    Compile parsed DAT records into the compact `fbneo_crc.json.gz` schema:
      - `sets`: `{shortname: [subsystem_code, [game_crc_hex, ...], is_bios]}`
        (or `[subsystem_code, [game_crc_hex, ...], is_bios, parent_shortname]` for clones)
      - `bios_crcs`: sorted list of shared BIOS/device/PAL chip CRCs

    The reverse `crc_to_sets` lookup table is materialized in-memory on load (~25 ms)
    so the bundled `.json.gz` stays compact (~445 KB) with 100% coverage of all 8,800+ sets.
    """
    # 1. Mark any romset referenced as a non-clone `romof` dependency as a BIOS/device set.
    romof_bios_names: set[str] = set()
    for rec in raw_sets.values():
        romof = rec["romof"]
        if romof and romof != rec["cloneof"] and romof in raw_sets:
            romof_bios_names.add(romof)

    for bname in romof_bios_names:
        raw_sets[bname]["is_bios"] = True

    # 2. Compute global CRC frequency across distinct parent families (`cloneof or name`).
    crc_families: dict[str, set[str]] = collections.defaultdict(set)
    explicit_bios_crcs: set[str] = set()

    for name, rec in raw_sets.items():
        if rec["is_bios"]:
            explicit_bios_crcs.update(rec["all_crcs"])
            continue
        family = rec["cloneof"] or name
        for crc in rec["all_crcs"]:
            crc_families[crc].add(family)

    shared_crcs: set[str] = set(explicit_bios_crcs)
    for crc, families in crc_families.items():
        if len(families) >= shared_threshold:
            shared_crcs.add(crc)

    excluded_game_crcs: set[str] = shared_crcs | TRIVIAL_BLANK_CRCS

    # 3. Emit compact per-set records.
    sets_out: dict[str, list] = {}

    for name in sorted(raw_sets):
        rec = raw_sets[name]
        sub_code = SUBSYSTEM_TO_CODE[rec["subsystem"]]
        is_bios = bool(rec["is_bios"])
        parent = rec["cloneof"] if (rec["cloneof"] and rec["cloneof"] in raw_sets) else None

        if is_bios:
            # Keep BIOS's own chips so `neogeo.zip`, `pgm.zip`, etc. match cleanly.
            chosen_crcs = list(rec["all_crcs"])
        else:
            # Prefer non-merged distinctive chips for clones so the DB stays tiny while
            # remaining 100% accurate for split, non-merged, and merged romsets.
            if parent is not None:
                candidate = [c for c in rec["own_crcs"] if c not in excluded_game_crcs]
                if not candidate:
                    candidate = [c for c in rec["all_crcs"] if c not in excluded_game_crcs]
            else:
                candidate = [c for c in rec["all_crcs"] if c not in excluded_game_crcs]

            # Safety fallback: never emit a game with 0 CRCs if every chip was flagged shared.
            if not candidate:
                candidate = [c for c in rec["own_crcs"] if c not in explicit_bios_crcs] or list(rec["all_crcs"])

            chosen_crcs = candidate

        if parent is not None and not is_bios:
            sets_out[name] = [sub_code, chosen_crcs, False, parent]
        else:
            sets_out[name] = [sub_code, chosen_crcs, is_bios]

    return {
        "version": 1,
        "source": source_label,
        "subsystems": list(SUBSYSTEMS),
        "bios_crcs": sorted(shared_crcs),
        "sets": sets_out,
    }


def _download_dat(dat_filename: str, timeout: float = 60.0) -> bytes:
    url = FBNEO_DAT_BASE_URL + urllib.parse.quote(dat_filename)
    req = urllib.request.Request(url, headers={"User-Agent": "Volundr-FBNeo-DB-Builder/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def build_database(
    output_path: Path = DEFAULT_OUTPUT_PATH,
    *,
    dat_dir: Path | None = None,
) -> dict:
    """Fetch (or read local) FBNeo XML DATs, compile, and write `fbneo_crc.json.gz`."""
    raw_sets: dict[str, dict] = {}

    if dat_dir is not None:
        dat_files = sorted(dat_dir.glob("*.dat")) + sorted(dat_dir.glob("*.xml"))
        if not dat_files:
            raise FileNotFoundError(f"No .dat/.xml files found in {dat_dir}")
        for dat_file in dat_files:
            low = dat_file.name.lower()
            default_sub = "fbneo"
            if "cps-1" in low or "cps1" in low:
                default_sub = "cps1"
            elif "cps-2" in low or "cps2" in low:
                default_sub = "cps2"
            elif "cps-3" in low or "cps3" in low:
                default_sub = "cps3"
            elif "neogeo" in low or "neo geo" in low:
                default_sub = "neogeo"
            parsed = parse_dat_bytes(dat_file.read_bytes(), default_subsystem=default_sub)
            for k, v in parsed.items():
                if k not in raw_sets or (raw_sets[k]["subsystem"] == "fbneo" and v["subsystem"] != "fbneo"):
                    raw_sets[k] = v
        source_label = f"local DATs ({', '.join(p.name for p in dat_files)})"
    else:
        print(f"Downloading {OFFICIAL_ARCADE_DAT_NAME} from libretro/FBNeo...")
        arcade_xml = _download_dat(OFFICIAL_ARCADE_DAT_NAME)
        raw_sets = parse_dat_bytes(arcade_xml, default_subsystem="fbneo")
        source_label = f"libretro/FBNeo ({OFFICIAL_ARCADE_DAT_NAME})"

    db = compile_fbneo_db(raw_sets, source_label=source_label)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(db, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    with gzip.open(output_path, "wb", compresslevel=9) as gz:
        gz.write(payload)

    sub_counts = collections.Counter(SUBSYSTEMS[v[0]] for v in db["sets"].values())
    bios_count = sum(1 for v in db["sets"].values() if v[2])
    unique_crcs = {c for v in db["sets"].values() for c in v[1]}
    gz_size = output_path.stat().st_size
    print(f"Wrote {output_path} ({gz_size:,} bytes gzipped, {len(payload):,} bytes JSON)")
    print(f"  Total romsets: {len(db['sets']):,} ({bios_count} BIOS/device sets)")
    print(f"  Indexed CRCs:  {len(unique_crcs):,} ({len(db['bios_crcs']):,} shared BIOS/device CRCs)")
    print(f"  Subsystems:    {dict(sorted(sub_counts.items()))}")
    return db


def verify_database(db_path: Path = DEFAULT_OUTPUT_PATH) -> int:
    """Validate structure, index integrity, and iconic romset lookups against `fbneo_crc.json.gz`."""
    if not db_path.is_file():
        print(f"ERROR: Database file not found: {db_path}", file=sys.stderr)
        return 1

    with gzip.open(db_path, "rb") as gz:
        db = json.loads(gz.read().decode("utf-8"))

    errors: list[str] = []
    required_keys = {"version", "subsystems", "bios_crcs", "sets"}
    missing = required_keys - set(db.keys())
    if missing:
        errors.append(f"Missing top-level keys: {sorted(missing)}")

    subsystems = db.get("subsystems", [])
    if tuple(subsystems) != SUBSYSTEMS:
        errors.append(f"Unexpected subsystems list: {subsystems!r}")

    sets_map: dict[str, list] = db.get("sets", {})
    bios_crcs = set(db.get("bios_crcs", []))

    crc_to_sets: dict[str, list[str]] = collections.defaultdict(list)
    for shortname, entry in sets_map.items():
        if not isinstance(entry, list) or len(entry) not in (3, 4):
            errors.append(f"Invalid set entry format for {shortname!r}: {entry!r}")
            break
        sub_code, crcs, is_bios = entry[0], entry[1], entry[2]
        if not (isinstance(sub_code, int) and 0 <= sub_code < len(SUBSYSTEMS)):
            errors.append(f"Invalid subsystem code for {shortname!r}: {sub_code!r}")
            break
        if not crcs:
            errors.append(f"Romset {shortname!r} has empty CRC list")
            break
        for c in crcs:
            crc_to_sets[c].append(shortname)

    if len(sets_map) < 1000:
        errors.append(f"Expected >= 1000 romsets, found {len(sets_map)}")
    if len(crc_to_sets) < 5000:
        errors.append(f"Expected >= 5000 indexed CRCs, found {len(crc_to_sets)}")

    # Spot-check iconic romsets across all 5 Cocoon FE arcade subsystems + BIOS
    expected_spotchecks: dict[str, tuple[str, bool]] = {
        "sf2": ("cps1", False),
        "sf2ce": ("cps1", False),
        "dino": ("cps1", False),
        "kod": ("cps1", False),
        "mvsc": ("cps2", False),
        "ssf2": ("cps2", False),
        "sfiii3": ("cps3", False),
        "jojoba": ("cps3", False),
        "mslug": ("neogeo", False),
        "kof98": ("neogeo", False),
        "neogeo": ("neogeo", True),
        "tmnt": ("fbneo", False),
        "dinorex": ("fbneo", False),
    }
    for name, (exp_sub, exp_bios) in expected_spotchecks.items():
        entry = sets_map.get(name)
        if entry is None:
            errors.append(f"Spot-check romset missing: {name!r}")
            continue
        got_sub = SUBSYSTEMS[entry[0]]
        got_bios = bool(entry[2])
        if got_sub != exp_sub or got_bios != exp_bios:
            errors.append(
                f"Spot-check mismatch for {name!r}: expected ({exp_sub}, bios={exp_bios}), "
                f"got ({got_sub}, bios={got_bios})"
            )

    # Verify Neo Geo shared BIOS chip (`000-lo.lo` -> `5a86cff2`) is in `bios_crcs`
    if "5a86cff2" not in bios_crcs:
        errors.append("Expected Neo Geo BIOS chip `000-lo.lo` (5a86cff2) in `bios_crcs`")

    # Also test live matcher if `src.arcade_db.match_fbneo_crc_db` is available
    try:
        from src.arcade_db import match_fbneo_crc_db
        from src.models import ArchiveEntry

        for name, (exp_sub, _) in expected_spotchecks.items():
            entry = sets_map.get(name)
            if not entry:
                continue
            fake_entries = [
                ArchiveEntry(path=f"chip_{i}.bin", size=65536, is_dir=False, crc32=int(c, 16))
                for i, c in enumerate(entry[1][:4])
            ]
            hit = match_fbneo_crc_db(fake_entries, archive_stem="Renamed Game (romsite.co)")
            if hit is None:
                errors.append(f"Matcher failed to identify synthetic `{name}` archive")
            else:
                got_sub, got_canon, _ = hit
                if got_sub != exp_sub or got_canon != name:
                    # Clones with identical 4-chip prefix are acceptable only if full chip set matches
                    full_entries = [
                        ArchiveEntry(path=f"chip_{i}.bin", size=65536, is_dir=False, crc32=int(c, 16))
                        for i, c in enumerate(entry[1])
                    ]
                    hit_full = match_fbneo_crc_db(full_entries, archive_stem="Renamed Game (romsite.co)")
                    if hit_full is None or hit_full[0] != exp_sub or hit_full[1] != name:
                        errors.append(
                            f"Matcher mismatch for `{name}`: expected ({exp_sub}, {name}), got {hit_full!r}"
                        )
    except ImportError:
        pass

    if errors:
        for err in errors:
            print(f"VERIFY FAIL: {err}", file=sys.stderr)
        return 1

    sub_counts = collections.Counter(SUBSYSTEMS[v[0]] for v in sets_map.values())
    gz_size = db_path.stat().st_size
    print(
        f"VERIFY OK: {db_path.name} ({gz_size:,} bytes) — {len(sets_map):,} romsets, "
        f"{len(crc_to_sets):,} CRCs, {len(bios_crcs):,} BIOS/shared CRCs | {dict(sorted(sub_counts.items()))}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build or verify Völundr's FBNeo CRC32 database.")
    parser.add_argument("--build", action="store_true", help="Build src/data/fbneo_crc.json.gz from FBNeo XML DATs")
    parser.add_argument("--verify", action="store_true", help="Verify src/data/fbneo_crc.json.gz integrity")
    parser.add_argument("--dat-dir", type=Path, default=None, help="Optional local directory of .dat/.xml files")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_PATH, help="Output .json.gz path")
    args = parser.parse_args(argv)

    if not args.build and not args.verify:
        parser.print_help()
        return 2

    if args.build:
        build_database(output_path=args.output, dat_dir=args.dat_dir)

    if args.verify:
        return verify_database(db_path=args.output)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
