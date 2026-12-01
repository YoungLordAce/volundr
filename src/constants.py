"""Centralized constants, file extension sets, and filename predicates across Völundr."""

from __future__ import annotations

# Supported archive container extensions (`archive_handler.py`)
SUPPORTED_ARCHIVE_EXTENSIONS: frozenset[str] = frozenset({
    ".zip", ".7z", ".rar", ".gz", ".xz", ".bz2", ".zst", ".ecm",
})

# Single-stream compressed wrappers (decompress one inner file directly alongside siblings)
SINGLE_STREAM_ARCHIVE_EXTENSIONS: frozenset[str] = frozenset({
    ".gz", ".xz", ".bz2", ".zst", ".ecm",
})

# Supported ROM patch formats (`patcher.py`)
PATCH_EXTENSIONS: frozenset[str] = frozenset({
    ".ips", ".bps", ".ups", ".ppf", ".xdelta", ".xdelta3", ".vcdiff",
})

# CD subchannel / descriptor sidecar extensions grouped with primary disc tracks
CD_SUBCHANNEL_EXTENSIONS: frozenset[str] = frozenset({
    ".sub", ".ccd", ".mds", ".sbi", ".lsd",
})

# Sidecar readme/artwork files occasionally bundled inside Arcade ROM zips.
# Note: `.sub` is intentionally excluded here because in MAME/FBNeo sets `.sub`
# denotes a sub-CPU ROM chip (`ARCADE_CHIP_EXPLICIT_EXTS`).
ARCADE_IGNORABLE_SIDECAR_EXTENSIONS: frozenset[str] = frozenset({
    ".txt", ".nfo", ".diz", ".md", ".htm", ".html", ".url",
    ".desktop", ".lnk", ".website", ".webloc", ".torrent",
    ".jpg", ".jpeg", ".png", ".ini",
})

# Non-ROM promo, document, checksum, and OS metadata sidecar extensions
NON_ROM_SIDECAR_EXTENSIONS: frozenset[str] = frozenset({
    ".txt", ".nfo", ".diz", ".md", ".htm", ".html", ".url",
    ".desktop", ".lnk", ".website", ".webloc", ".torrent",
    ".jpg", ".jpeg", ".png", ".bmp", ".gif", ".ico",
    ".sfv", ".md5", ".sha1", ".par2", ".ini", ".db", ".ds_store", ".json",
})

# Full sidecar set skipped when scanning extracted console directories/archives
IGNORED_SIDECAR_EXTENSIONS: frozenset[str] = (
    NON_ROM_SIDECAR_EXTENSIONS | CD_SUBCHANNEL_EXTENSIONS
)

# OS placeholder and metadata filenames ignored across watcher, switch bundler, and router
IGNORED_FILENAMES: frozenset[str] = frozenset({
    ".gitkeep",
    ".ds_store",
    "thumbs.db",
    "desktop.ini",
})

# Temporary download extensions created by browsers, torrent clients, and Syncthing
TEMP_DOWNLOAD_SUFFIXES: frozenset[str] = frozenset({
    ".crdownload",  # Chromium / Chrome / Edge / Brave
    ".part",        # Firefox / Linux downloaders
    ".tmp",         # Generic / Syncthing temp
    ".opdownload",  # Opera
    ".!qb",         # qBittorrent incomplete
    ".partial",     # Legacy Edge / IE
    ".download",    # WebKit / Safari
})

# Sibling active-download suffixes checked next to 0-byte placeholder files
SIBLING_TEMP_MARKER_SUFFIXES: tuple[str, ...] = (
    ".part", ".crdownload", ".opdownload", ".tmp", ".!qb",
)

# Syncthing temporary file prefixes
SYNCTHING_TEMP_PREFIXES: tuple[str, ...] = ("~syncthing~", ".syncthing.")

# Default relative candidate paths for Nintendo 3DS decryption keys & eShop seed database
DEFAULT_CTR_KEY_RELPATHS: tuple[str, ...] = (
    "./tools/3ds/aes_keys.txt",
    "./tools/3ds/boot9.bin",
    "./tools/3ds/keys.txt",
)

DEFAULT_CTR_BOOT9_RELPATHS: tuple[str, ...] = (
    "./tools/3ds/boot9.bin",
    "./tools/3ds/boot9_prot.bin",
    "~/AppData/Roaming/3ds/boot9.bin",
    "~/.3ds/boot9.bin",
)

DEFAULT_CTR_SEEDDB_RELPATHS: tuple[str, ...] = (
    "./tools/3ds/seeddb.bin",
    "~/AppData/Roaming/Azahar/sysdata/seeddb.bin",
    "~/AppData/Roaming/Citra/sysdata/seeddb.bin",
    "~/AppData/Roaming/3ds/seeddb.bin",
    "~/.local/share/azahar-emu/sysdata/seeddb.bin",
    "~/.local/share/citra-emu/sysdata/seeddb.bin",
    "~/.3ds/seeddb.bin",
)

# Default candidate paths for Nintendo Switch keys (accepts standard `prod.keys` or NSCB `keys.txt`)
DEFAULT_SWITCH_KEY_RELPATHS: tuple[str, ...] = (
    "./tools/nscb/ztools/keys.txt",
    "./tools/nscb/ztools/prod.keys",
    "./tools/nscb/prod.keys",
    "./tools/switch/prod.keys",
    "~/.switch/prod.keys",
)

# Default candidate paths for optional `xdelta3` ROM patching binary
DEFAULT_XDELTA3_RELPATHS: tuple[str, ...] = (
    "./tools/xdelta3/xdelta3.exe",
    "./tools/xdelta3/xdelta3",
)

# Platform subfolder names created by ROMarr/Gamarr (e.g. `drop/switch/Game.xci`).
# When present directly inside `watch_dir`, their children are processed individually
# instead of treating the entire platform folder as one game unit.
WATCH_PLATFORM_BUCKETS: frozenset[str] = frozenset({
    "psx", "ps1", "ps2", "ps3", "psp", "psvita", "vita", "switch", "switch-2", "gc", "ngc", "gamecube",
    "wii", "wiiu", "3ds", "nds", "n64", "snes", "sfam", "nes", "famicom", "fds", "satellaview", "g-and-w",
    "gba", "gb", "gbc", "virtualboy", "saturn", "dreamcast", "dc", "segacd", "sg1000",
    "pcenginecd", "pcengine", "tg16", "turbografx-cd", "turbografx-16-slash-pc-engine-cd", "turbografx16--1",
    "arcade", "fbneo", "cps1", "cps2", "cps3", "neogeo", "neogeomvs", "neogeoaes", "neo-geo-cd", "neogeocd",
    "genesis", "genesis-slash-megadrive", "megadrive", "gamegear", "sms", "sega32", "sega32x", "3do",
    "xbox", "xbox360", "atari2600", "atari5200", "atari7800", "lynx", "jaguar", "colecovision", "vectrex",
    "cdi", "wonderswan", "wonderswan-color", "wonderswancolor", "msx", "ngp", "ngpc",
})

# Canonical `system_id` mapping for ROMarr/Gamarr `drop/<platform>/` bucket hints (Tier-3 tiebreaker)
WATCH_PLATFORM_BUCKET_SYSTEM_MAP: dict[str, str] = {
    "psx": "psx",
    "ps1": "psx",
    "ps2": "ps2",
    "ps3": "ps3",
    "psp": "psp",
    "psvita": "psvita",
    "vita": "psvita",
    "switch": "switch",
    "gc": "gc",
    "ngc": "gc",
    "gamecube": "gc",
    "wii": "wii",
    "wiiu": "wiiu",
    "3ds": "3ds",
    "nds": "nds",
    "n64": "n64",
    "snes": "snes",
    "sfam": "snes",
    "nes": "nes",
    "famicom": "nes",
    "fds": "nes",
    "gba": "gba",
    "gb": "gb",
    "gbc": "gbc",
    "virtualboy": "virtualboy",
    "saturn": "saturn",
    "dreamcast": "dreamcast",
    "dc": "dreamcast",
    "segacd": "segacd",
    "sg1000": "sg1000",
    "pcenginecd": "pcenginecd",
    "turbografx-cd": "pcenginecd",
    "turbografx-16-slash-pc-engine-cd": "pcenginecd",
    "pcengine": "pcengine",
    "tg16": "pcengine",
    "turbografx16--1": "pcengine",
    "arcade": "fbneo",
    "fbneo": "fbneo",
    "cps1": "cps1",
    "cps2": "cps2",
    "cps3": "cps3",
    "neogeo": "neogeo",
    "neogeomvs": "neogeo",
    "neogeoaes": "neogeo",
    "neo-geo-cd": "neogeocd",
    "neogeocd": "neogeocd",
    "genesis": "genesis",
    "genesis-slash-megadrive": "genesis",
    "megadrive": "genesis",
    "gamegear": "gamegear",
    "sms": "sms",
    "sega32": "sega32x",
    "sega32x": "sega32x",
    "3do": "3do",
    "xbox": "xbox",
    "atari2600": "atari2600",
    "atari5200": "atari5200",
    "atari7800": "atari7800",
    "lynx": "lynx",
    "jaguar": "jaguar",
    "colecovision": "colecovision",
    "vectrex": "vectrex",
    "cdi": "cdi",
    "wonderswan": "wonderswan",
    "wonderswan-color": "wonderswancolor",
    "wonderswancolor": "wonderswancolor",
    "msx": "msx",
    "ngp": "ngp",
    "ngpc": "ngpc",
}


def is_syncthing_temp(filename: str) -> bool:
    """Return True if `filename` is a Syncthing temporary file (`~syncthing~*` or `.syncthing.*`)."""
    return filename.lower().startswith(SYNCTHING_TEMP_PREFIXES)


def resolve_platform_hint_for_path(
    path,
    watch_dir,
    systems: dict | None = None,
) -> str | None:
    """
    If `path` resides inside a 1-level ROMarr/Gamarr platform bucket under `watch_dir`
    (e.g. `drop/psx/Game.chd`, `drop/pcenginecd/Track.zip`), map the bucket folder name
    to a canonical `system_id` Tier-3 hint. Returns `None` if not in a recognized bucket.
    """
    try:
        rel = path.resolve().relative_to(watch_dir.resolve())
    except (OSError, ValueError):
        return None
    if len(rel.parts) < 2:
        return None
    bucket = rel.parts[0].lower()
    mapped = WATCH_PLATFORM_BUCKET_SYSTEM_MAP.get(bucket)
    if mapped:
        return mapped
    if systems:
        if bucket in systems:
            return bucket
        for sys_id, sys_cfg in systems.items():
            if getattr(sys_cfg, "folder", "").lower() == bucket:
                return sys_id
    return None
