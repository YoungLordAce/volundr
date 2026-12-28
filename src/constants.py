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

# Non-ROM promo, document, checksum, and OS metadata sidecar extensions.
# Note: `.md` is intentionally NOT unconditionally ignored here because Sega Genesis /
# Mega Drive ROMs use `.md`; Markdown docs (`README.md`, `CHANGELOG.md`, small plain-text
# `.md` files) are filtered via `is_ignored_sidecar_file()`.
NON_ROM_SIDECAR_EXTENSIONS: frozenset[str] = frozenset({
    ".txt", ".nfo", ".diz", ".htm", ".html", ".url",
    ".desktop", ".lnk", ".website", ".webloc", ".torrent",
    ".jpg", ".jpeg", ".png", ".bmp", ".gif", ".ico", ".webp",
    ".mp4", ".pdf",
    ".sfv", ".md5", ".sha1", ".par2", ".ini", ".db", ".ds_store", ".json",
})

# Common Markdown documentation stems that should always be treated as non-ROM sidecars
MARKDOWN_DOC_STEMS: frozenset[str] = frozenset({
    "readme", "read_me", "read-me", "read me",
    "license", "licence", "changelog", "changes", "history",
    "notes", "info", "install", "credits", "instructions",
    "manual", "faq", "todo", "contributing", "notice", "copying",
})

# Full sidecar set skipped when scanning extracted console directories/archives
IGNORED_SIDECAR_EXTENSIONS: frozenset[str] = (
    NON_ROM_SIDECAR_EXTENSIONS | CD_SUBCHANNEL_EXTENSIONS
)


def is_ignored_sidecar_file(path) -> bool:
    """
    Return True if `path` is a non-ROM sidecar (text/image/checksum/subchannel or Markdown doc).
    Carefully distinguishes Markdown docs (`README.md`, small UTF-8 text `.md`) from binary
    Sega Genesis / Mega Drive `.md` ROMs.
    """
    ext = path.suffix.lower()
    if ext in IGNORED_SIDECAR_EXTENSIONS:
        return True
    if ext != ".md":
        return False

    stem_low = path.stem.strip().lower()
    try:
        if path.is_file():
            size = path.stat().st_size
            with path.open("rb") as fh:
                head = fh.read(min(max(size, 0), 0x200))
            # Never ignore a binary Sega Genesis / Mega Drive / 32X ROM
            if len(head) >= 0x110 and (
                head[0x100:0x105] == b"SEGA "
                or b"SEGA MEGA DRIVE" in head[0x100:0x120]
                or b"SEGA GENESIS" in head[0x100:0x120]
                or b"SEGA 32X" in head[0x100:0x110]
            ):
                return False
            if stem_low in MARKDOWN_DOC_STEMS:
                return True
            # Small plain-text UTF-8 `.md` file without NUL bytes -> Markdown doc sidecar
            if 0 < size < 32768 and b"\x00" not in head:
                try:
                    text = head.decode("utf-8")
                    printable = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t")
                    if text and (printable / len(text)) >= 0.95:
                        return True
                except UnicodeDecodeError:
                    pass
            return False
    except OSError:
        pass
    return stem_low in MARKDOWN_DOC_STEMS

# OS, sync, and frontend placeholder/metadata filenames ignored across watcher, identifier, switch bundler, and router
IGNORED_FILENAMES: frozenset[str] = frozenset({
    ".gitkeep",
    ".ds_store",
    "thumbs.db",
    "desktop.ini",
    ".nomedia",
    ".stignore",
    ".stignore_shared",
    ".stfolder",
    ".gitignore",
    ".volundr_staging",
    "gamelist.xml",
    "systeminfo.txt",
    "metadata.pegasus.txt",
})


def is_ignored_metadata_name(name: str) -> bool:
    """Return True if `name` is an OS/sync/frontend metadata filename, macOS `._*` AppleDouble, or `.gamarr.json`."""
    low = name.lower()
    return (
        low in IGNORED_FILENAMES
        or low.startswith("._")
        or low.endswith(".gamarr.json")
    )


def is_ignored_metadata_file(path) -> bool:
    """
    Return True for OS/sync/frontend metadata junk files (`.nomedia`, `.DS_Store`, `Thumbs.db`,
    `gamelist.xml`, `systeminfo.txt`, `metadata.pegasus.txt`, macOS `._*`, `.gamarr.json`),
    as well as any 0-byte dotfile placeholder.
    """
    name = path.name
    if is_ignored_metadata_name(name):
        return True
    if name.startswith("."):
        try:
            if path.is_file() and path.stat().st_size == 0:
                return True
        except OSError:
            pass
    return False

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

# Conservative ignore sets used by Custom Forge (`src/library_forge.py`) when walking live
# emulator ROM libraries (ES-DE, RetroArch, Daijisho, LaunchBox, Batocera, OnionOS, etc.)
LIBRARY_IGNORED_DIR_NAMES: frozenset[str] = frozenset({
    "media",
    "images",
    "videos",
    "manuals",
    "marquees",
    "miximages",
    "screenshots",
    "covers",
    "boxart",
    "wheel",
    "downloaded_images",
    "downloaded_media",
    "saves",
    "states",
    "savestates",
    "cheats",
    "bios",
    "shaders",
    "overlays",
    "mods",
    "_mods",
    "exefs",
    "romfs",
    "textures",
    "texture_packs",
    "hd_textures",
    "load",
    "subchannels",
    "custom_forge_backups",
    ".git",
    "@eadir",
    "#recycle",
})

LIBRARY_IGNORED_EXTENSIONS: frozenset[str] = (
    frozenset({
        ".srm", ".sav", ".state",
        ".st0", ".st1", ".st2", ".st3", ".st4", ".st5", ".st6", ".st7", ".st8", ".st9",
        ".mcr", ".mcd", ".ps2", ".vmp", ".eep", ".fla", ".rtc",
        ".cht", ".m3u", ".xml", ".cfg", ".opt", ".slp", ".dpt",
        ".bak", ".orig", ".log", ".savestate",
    })
    | PATCH_EXTENSIONS
    | NON_ROM_SIDECAR_EXTENSIONS
    | TEMP_DOWNLOAD_SUFFIXES
)


def is_library_ignored_dir(path) -> bool:
    """Return True if directory `path` should be pruned during a Custom Forge library scan."""
    name = path.name
    low = name.lower()
    if not name or name.startswith(".") or is_syncthing_temp(name):
        return True
    return low in LIBRARY_IGNORED_DIR_NAMES


def is_library_ignored_file(path) -> bool:
    """Return True if file `path` is emulator save/metadata/artwork/patch/sidecar and should be skipped."""
    if is_ignored_metadata_file(path) or is_syncthing_temp(path.name):
        return True
    ext = path.suffix.lower()
    if ext in LIBRARY_IGNORED_EXTENSIONS:
        return True
    if ext == ".md":
        return is_ignored_sidecar_file(path)
    return False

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

# PS3 Redump disc key extensions
PS3_DKEY_EXTENSIONS: frozenset[str] = frozenset({".dkey", ".key"})

# Built-in default relative tool paths merged into `config_loader.load_config()` so
# existing user `config.toml` files automatically discover tools installed into `./tools/`.
DEFAULT_TOOL_RELPATHS: dict[str, dict[str, tuple[str, ...]]] = {
    "windows": {
        "seven_zip": ("./tools/7z/7z.exe",),
        "chdman": ("./tools/chdman/chdman.exe",),
        "dolphin_tool": ("./tools/dolphin/DolphinTool.exe",),
        "squirrel": ("./tools/nscb/ztools/squirrel.exe",),
        "psxpackager": ("./tools/psxpackager/psxpackager.exe",),
        "zarchive": ("./tools/wiiu/zarchive.exe",),
        "cdecrypt": ("./tools/wiiu/cdecrypt.exe",),
        "pkg2zip": ("./tools/psvita/pkg2zip.exe",),
        "xdelta3": ("./tools/xdelta3/xdelta3.exe",),
        "ps3dec": ("./tools/ps3/PS3Dec.exe", "./tools/ps3/ps3dec.exe"),
    },
    "linux": {
        "seven_zip": ("./tools/7z/7zz",),
        "chdman": ("./tools/chdman/chdman",),
        "dolphin_tool": ("./tools/dolphin/dolphin-tool", "./tools/dolphin/DolphinTool"),
        "squirrel": (
            "./tools/nscb/ztools/squirrel",
            "./tools/nscb/ztools/squirrel.py",
            "./tools/nscb/py/ztools/squirrel.py",
        ),
        "psxpackager": ("./tools/psxpackager/psxpackager",),
        "zarchive": ("./tools/wiiu/zarchive",),
        "cdecrypt": ("./tools/wiiu/cdecrypt",),
        "pkg2zip": ("./tools/psvita/pkg2zip",),
        "xdelta3": ("./tools/xdelta3/xdelta3",),
        "ps3dec": ("./tools/ps3/PS3Dec", "./tools/ps3/ps3dec"),
    },
}

# Platform subfolder names created by ROMarr/Gamarr (e.g. `drop/switch/Game.xci`).
# When present directly inside `watch_dir`, their children are processed individually
# instead of treating the entire platform folder as one game unit.
WATCH_PLATFORM_BUCKETS: frozenset[str] = frozenset({
    "psx", "ps1", "ps2", "ps3", "psp", "psvita", "vita", "switch", "switch-2", "switch2", "nsw2", "gc", "ngc", "gamecube",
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
    "switch-2": "switch2",
    "switch2": "switch2",
    "nsw2": "switch2",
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
    "xbox360": "xbox360",
    "x360": "xbox360",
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

# All built-in console/platform defaults: `system_id -> (default_folder, default_archive_policy)`.
# Merged into `PipelineConfig.systems` by `load_config()` whenever
# `[general].auto_register_builtin_systems` is enabled (default True), allowing existing
# user `config.toml` files to support all 49 platforms without manual copy-pasting.
DEFAULT_BUILTIN_SYSTEMS: dict[str, tuple[str, str]] = {
    # Arcade (5-way FBNeo split)
    "cps1": ("cps1", "passthrough"),
    "cps2": ("cps2", "passthrough"),
    "cps3": ("cps3", "passthrough"),
    "neogeo": ("neogeo", "passthrough"),
    "fbneo": ("fbneo", "passthrough"),
    # Sony
    "psx": ("psx", "extract"),
    "ps2": ("ps2", "extract"),
    "ps3": ("ps3", "extract"),
    "psp": ("psp", "extract"),
    "psvita": ("psvita", "extract"),
    # Nintendo home & optical
    "nes": ("nes", "extract"),
    "snes": ("snes", "extract"),
    "n64": ("n64", "extract"),
    "gc": ("gc", "extract"),
    "wii": ("wii", "extract"),
    "wiiu": ("wiiu", "extract"),
    "switch": ("switch", "extract"),
    "switch2": ("switch-2", "extract"),
    # Nintendo handhelds
    "gb": ("gb", "extract"),
    "gbc": ("gbc", "extract"),
    "gba": ("gba", "extract"),
    "virtualboy": ("virtualboy", "extract"),
    "nds": ("nds", "extract"),
    "3ds": ("3ds", "extract"),
    # Sega
    "sg1000": ("sg1000", "extract"),
    "sms": ("sms", "extract"),
    "gamegear": ("gamegear", "extract"),
    "genesis": ("genesis", "extract"),
    "sega32x": ("sega32x", "extract"),
    "segacd": ("segacd", "extract"),
    "saturn": ("saturn", "extract"),
    "dreamcast": ("dreamcast", "extract"),
    # NEC
    "pcengine": ("pcengine", "extract"),
    "pcenginecd": ("pcenginecd", "extract"),
    # SNK & Bandai
    "neogeocd": ("neogeocd", "extract"),
    "ngp": ("ngp", "extract"),
    "ngpc": ("ngpc", "extract"),
    "wonderswan": ("wonderswan", "extract"),
    "wonderswancolor": ("wonderswancolor", "extract"),
    # Atari
    "atari2600": ("atari2600", "extract"),
    "atari5200": ("atari5200", "extract"),
    "atari7800": ("atari7800", "extract"),
    "lynx": ("lynx", "extract"),
    "jaguar": ("jaguar", "extract"),
    # Classic / Other
    "colecovision": ("colecovision", "extract"),
    "msx": ("msx", "extract"),
    "vectrex": ("vectrex", "extract"),
    "3do": ("3do", "extract"),
    "cdi": ("cdi", "extract"),
    "xbox": ("xbox", "extract"),
    "xbox360": ("xbox360", "extract"),
}


def is_syncthing_temp(filename: str) -> bool:
    """Return True if `filename` is a Syncthing temporary file (`~syncthing~*` or `.syncthing.*`)."""
    return filename.lower().startswith(SYNCTHING_TEMP_PREFIXES)


def resolve_bucket_platform_hint(
    folder_name: str,
    systems: dict | None = None,
) -> str | None:
    """Map a recognized platform folder name (e.g. `psx`, `gba`, `megadrive`) to a canonical `system_id`."""
    bucket = folder_name.strip().lower()
    if not bucket:
        return None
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
    return resolve_bucket_platform_hint(rel.parts[0], systems=systems)
