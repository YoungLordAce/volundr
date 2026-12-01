# Changelog

All notable changes to Völundr are documented in this file.
Versioning follows [Semantic Versioning](https://semver.org/) (`MAJOR.MINOR.PATCH`).

## [Unreleased]

### Added
- **Dolphin `.gcz` Binary Sniffer (`src/identifier.py`):** Added `_sniff_gcz()` to parse Dolphin's `0xB10BC001` `GCZHeader`, decompress block 0 (handling both zlib-compressed and bit-63 uncompressed blocks) to verify Wii (`0x5D1C9EA3`) vs GameCube (`0xC2339F3D`) magic, and fall back to `sub_type`/`data_size` on truncated previews.
- **CHD v5 Pure-Python Metadata Walker & Data-Track `-isb` Seeking (`src/identifier.py`):** `_sniff_chd()` now walks CHD v5's uncompressed metadata linked list in pure Python — immediately identifying Dreamcast GD-ROMs via `CHGD` even without `chdman` installed, and computing exact 4-frame-aligned byte offsets from `CHT2`/`CHTR`/`CHCD` tags so `chdman extractraw -isb` jumps straight past leading CD-DA audio tracks on PC Engine CD and mixed-mode discs.
- **Automatic 512-Byte SNES Copier Header Normalization (`src/patcher.py`):** Applying `BPS` or `UPS` patches now automatically strips an extra 512-byte copier header (or prepends 512 zero bytes) in memory with a log notice whenever doing so matches the patch's expected source CRC32.
- **Binary-First Tier-1 Identification Pipeline & Internal Metadata Extraction (`src/binary_headers.py`, `src/identifier.py`, `src/models.py`):** Promoted deterministic binary header and container verification ahead of `UNAMBIGUOUS_EXTENSION_MAP` for all non-descriptor files — immediately quarantining HTML/XML/JSON error pages and DOOM `IWAD`/`PWAD` files, rejecting corrupt strict-magic files (`.3ds`/`.cci`/`.cxi`/`.cfa`/`.3dsx`/`.cia`/`.wad`/`.wux`/`.wuhb`/`.wua`/`.wud`), adding `.cxi`/`.cfa`/`.srl`/`.zso` recognition, disambiguating PS2 vs PSP `.cso`/`.zso` via pure-Python `CisoSectorReader` Sector 16 decompression, and attaching extracted `internal_title`, `product_serial`, `binary_disc_number`, and `binary_disc_total` onto `IdentificationResult`.
- **Full Switch `.xci`/`.xcz` `HFS0`/NCA Binary TitleID Extraction & `.7z`/`.rar` Peeking (`src/switch_bundler.py`, `src/mod_sync.py`):** Added `extract_title_ids_from_xci()` to seek directly to the `secure` `HFS0` partition (bypassing large `update` partitions) for `.tik` and `cnmt.xml` TitleIDs, with optional `prod.keys` (`header_key`) Nintendo AES-128-XTS Sector 1 decryption of `.cnmt.nca`/`.nca` headers for pure retail cartridge dumps; unified `mod_sync.py` to use it and added `stream_stdout_slice` `.nsp`/`.xci` header peeking for `.7z`/`.rar` Switch archives.
- **Outer-First Watermark-Stripped Naming, Binary Title Fallback & Overwrite Guard (`src/router.py`, `src/converter.py`, `src/identifier.py`):** Generalized `_normalize_wiiu_root_titles()` into `_enrich_identified_naming()` + `resolve_canonical_stem()` — prioritizing sanitized outer archive/folder names for single-game & multi-disc drops, preserving multi-game pack individuality (with subfolder fallback for generic filenames like `EBOOT.PBP`, `game.iso`, `track01.bin`), merging folder (`CD1/`) and binary disc numbers, falling back to internal binary header titles (`PARAM.SFO`, `meta.xml`, disc/cart headers) when outer & inner names are numeric/generic, and disambiguating NAS collisions by product serial (`Game [SLUS-00594].chd`) in `atomic_copy_to_destination()` rather than clobbering unrelated games.
- **Multi-Volume Split Archives, Single-Stream Compression, Pure-Python `un-ECM` & Bounded Recursive Extraction (`src/archive_handler.py`, `src/watcher.py`, `src/router.py`):** Added `classify_multipart_archive()` (`.part01.rar`/`.part02.rar`, `.rar`+`.r00`..`.r99`, `.7z.001`/`.zip.001`/`.rar.001`) with cross-volume exclusive lock polling and unified post-process cleanup, added `.gz`/`.xz`/`.bz2`/`.zst` single-stream support and pure-Python Neill Corlett `unecm_stream()` (Mode 1 & Mode 2 XA EDC/ECC reconstruction) for `.bin.ecm`/`.img.ecm`, and added bounded (`depth <= 2`) recursive nested-archive extraction inside `.staging/` while keeping inner Arcade romsets intact.
- **Companion Descriptor Claiming (`.ccd`/`.mds`/`.wbf1`..`.wbf9`/`.sub`/`.sbi`), `drop/<platform>/` Bucket Hints & PSP/PS2 `.cso`/`.zso` → `.chd` Conversion (`src/identifier.py`, `src/watcher.py`, `src/converter.py`, `src/constants.py`):** Added CloneCD `.ccd` (`.img`+`.sub`) and Alcohol 120% `.mds` (`.mdf`) descriptor parsing and `.wbf1`..`.wbf9` / `.sbi` / `.sub` companion tracking across identifier, watcher, and post-process cleanup; propagated `drop/<platform>/` ROMarr bucket names as Tier-3 `PLATFORM_BUCKET_HINT` tiebreakers (never overriding Tier-1 binary magic or corruption checks); and added streaming `CisoSectorReader` decompression for PSP/PS2 `.cso`/`.zso` → `.chd` conversion.
- **Bundled FBNeo Chip-CRC32 Database, Canonical Arcade Auto-Renaming & `.rar` → `.zip` Repacking (`scripts/build_fbneo_db.py`, `src/data/fbneo_crc.json.gz`, `src/arcade_db.py`, `src/archive_handler.py`, `src/converter.py`, `src/router.py`):** Added zero-extraction `ArchiveEntry.crc32` parsing from `.zip` central headers and `7z l -slt` listings, compiled a compact ~445 KB gzipped FBNeo CRC32 index covering 8,837 official romsets across `cps1`/`cps2`/`cps3`/`neogeo`/`fbneo` (separating shared BIOS/device/PAL chips and blank EEPROM fills from game-identifying chips), routed matched arcade archives under their canonical emulator shortname (e.g. `Street Fighter II (CoolROM.com).zip` → `sf2.zip`), stripped ROM-site watermarks on unlisted heuristic arcade zips, and automatically repacked `.rar` arcade archives into bootable `<shortname>.zip` files inside `.staging/`.

### Fixed
- **Hardened Arcade Fallback Heuristics (`src/arcade_db.py`):** Disqualified cue-less multi-track CD-ROM patterns (`Track 01.bin`, `Track 02.bin`) from Arcade matching and replaced unsafe `startswith` shortname prefix checks (`"dino"`, `"sf2"`, `"kod"`) with exact FBNeo DB / shortname set lookups so titles like `dinorex` and `sf2049` stay in `fbneo` instead of misrouting to `cps1`.
- **Expanded ROM-Site Watermark Sanitizer, Multi-Disc Subtitle Normalization & 3DS `.3ds` → `.cci` Rename (`src/identifier.py`, `src/converter.py`):** Broadened `_PROMO_TAG_RE`, `_LEADING_DOMAIN_RE`, and trailing domain/`by <site>` stripping across common TLDs (`.co`, `.cc`, `.ru`, `.games`, `.fun`, etc.) while preserving version tags like `(v1.04)` and blocking `.staging/job_*` UUID leaks; extended `parse_multidisc_info()` for `(Disc A..D)`, `(Side A/B)`, `(DVD N)`, `(GD N)`, `(Disc One..Four)`, and disc-specific subtitle normalization (`(Leon)`/`(Claire)`, `(Arcade Disc)`/`(Evolution Disc)`, `(Arcade Mode)`/`(Simulation Mode)`, `(GDI)`/`(Nod)`); and fixed `Ctr3dsStrategy.execute()` to use `effective_rom_stem()` when renaming decrypted `.3ds` → `.cci`.
- **Switch Cross-Game NAS Donor Deletion & Add-On Keyword Overrides (`src/switch_bundler.py`, `src/watcher.py`):** Removed the `" - "` title-key truncation (so No-Intro subtitles like *Breath of the Wild* vs *Tears of the Kingdom* never collide), tightened trailing scene-tag stripping, added hard TitleID conflict vetoes before any title fallback, tracked binary vs filename TitleID provenance so filename tags can never mutate authoritative `PFS0` roles, and tightened `_ADDON_KEYWORD_RE`/`_UPDATE_KEYWORD_RE` to avoid matching bare title words like *Patch Quest* or *DLC Quest*.
- **Multi-Track Optical `.cue`/`.gdi` Identification & Header Previews (`src/identifier.py`, `src/archive_handler.py`):** Added `CueTrack`/`parse_cue_sheet()`/`parse_gdi_sheet()` with `SectorReader(base_byte_offset=...)` to sniff non-audio data tracks (including single-`.bin` multi-track images, Audio-Track-1 PC Engine CDs, and Dreamcast GD-ROM Track 3), fixed `extract_header_preview_to_staging()` to extract `.cue`/`.gdi` descriptors first and stream previews for all data tracks while zero-touching only confirmed `AUDIO` tracks, returned `UNIDENTIFIED` for broken `.gdi` sheets with zero tracks, resolved sole `.bin` siblings unconditionally for desynced single-FILE `.cue`s, and hardened ISO9660 Sector 16–31 PVD scanning, Sega CD (`SEGADATADISC` / `SEGA MEGA DRIVE`), and PS2 `< 750 MiB` non-UDF CD detection.
- **Multi-Bin CD Patching (`src/patcher.py`):** `_pick_rom_file_from_dir()` now parses `.cue`/`.gdi` descriptors to pick the first data track instead of the largest file (preventing audio tracks from being patched), copies/hardlinks companion audio tracks into `patched/`, and rewrites only the patched track's `FILE` directive across double-quoted, single-quoted, and unquoted `.cue` syntax.
- **Offline `mod_sync` Mocking & Cross-Platform GUI Test (`src/mod_sync.py`, `tests/test_gui.py`):** Deferred `_http_get` binding to call time (`http_get: Callable | None = None`) in `fetch_repo_tree()` and `sync_selected_mods()`, and updated `test_gui.py` to use `resolve_local_path()` for Linux/Windows parity.

## [0.4.3] - 2026-12-01

### Changed
- **Prioritized `boot9.bin` in 3DS Key Setup & Honest `Partial (.3ds only)` Status (`src/keys_manager.py`):** Recommended `boot9.bin` as the primary Nintendo 3DS key file (preferred first during **Auto-Detect from Emulators**) and updated the Keys Manager to show **`Partial (.3ds only)`** when an imported `aes_keys.txt` lacks eShop `.cia` ticket keys (`slot0x3DKeyX` / `common0`) instead of a misleading green `Ready ✓`.

### Fixed
- **Byte-Accurate 3DS ExeFS Split Decryption & NCSD Card Info Header (`src/ctr_decrypt.py`):** Fixed 7.x+/SeedCrypto ExeFS decryption to use exact unpadded per-entry byte ranges for all non-`icon`/`banner` files (eliminating trailing-padding byte corruption after `.code` so decrypted NCCH partitions match `pyctr` `FullDecrypted` byte-for-byte with 0 diffs), and corrected `_build_ncsd_header()` `InitialData` (`0x1000` TitleID LE, `0x1100` NCCH header copy without RSA signature) and `CardDevice` flags (`0x18B`/`0x18F`).

## [0.4.2] - 2026-12-01

### Added
- **No-Git One-Click In-App Updates (`src/gui/updater.py`):** **Settings → Check for Updates → Update** now works for **both** Git clones (`git pull --ff-only`) and GitHub Release `.zip` installs (no Git required), safely downloading and overlaying the official release archive while strictly protecting `config.toml`, `.venv/`, `tools/`, console keys, ROM folders, and `.lnk` shortcuts.
- **Branded Windows Shortcuts (`docs/assets/volundr.ico` & `src/shortcuts.py`):** Added a multi-resolution Windows icon (`16`–`256` px) and automatic branded `Volundr.lnk` shortcut creation (on first run of `Start Volundr.bat`, via a Desktop & Start Menu checkbox in Setup Wizard Step 4, and via **Settings → Create Desktop Shortcut**) for zero-CMD-flash launching with Völundr's shield icon.
- **Windows Launcher Crash & Guardrail Reporting (`volundr_gui.pyw` & `Start Volundr.bat`):** Added a native Windows error popup + `volundr_startup_error.log` so windowless `pythonw.exe` launches never fail silently, plus an un-extracted `.zip` guard and post-install `PySide6` load verification (with Visual C++ Redistributable hint) in `Start Volundr.bat`.

### Changed
- **Forged Status & Color-Coded Event Log:** Updated GUI status badges, desktop notifications, CLI output, and Live Event Log messages from `ROUTED` / `Routed` to **`FORGED`** / **`Forged`**, color-coded Live Event Log lines (**blue** for `ℹ Tip:`, **amber** for `⚠ Action Needed` / `Quarantined`, **green** for `✔ Forged` / `🔑 Installed`, **red** for `✖ ERROR`), and added a helpful Vita3K install tip for updates/DLC routed to `psvita/_updates_dlc/`.

### Fixed
- **Encrypted 3DS Base Game `.cia` Conversion with `aes_keys.txt` & Accurate Fallback Notices:** `convert_cia_to_cci()` and `can_convert_cia_game_to_cci()` now support CIA-encrypted eShop `.cia` games using **`aes_keys.txt`** (`slot0x3DKeyX` or `common0`–`common5`) in addition to `boot9.bin`—fixing users who had `aes_keys.txt` + `seeddb.bin` without `boot9.bin`—and fixed post-conversion `CCIReader` verification (`load_contents=False`) so it never crashes looking for `boot9.bin`. Also fixed `src/router.py`'s `Action Needed` notice so it reports the true fallback cause (missing `slot0x3DKeyX`/`boot9.bin`, missing `pyctr`, missing `seeddb.bin`, or missing Title ID seed inside an existing `seeddb.bin`) instead of blaming `seeddb.bin` unconditionally.

## [0.4.1] - 2026-11-30

### Added
- **Beginner-Friendly Console Keys & `.tsv` Importer (`src/keys_manager.py` & `src/gui/keys_panel.py`):** Added an interactive drag-and-drop key & license manager (embedded directly in **Setup Wizard Step 4** and opened via **Tools & Keys → Import Keys & `.tsv`...**) with **1-click Auto-Detect from Emulators** (Eden, Citron, Sudachi, Yuzu, Ryujinx, Azahar, Citra, Lime3DS), multi-file and `.zip` bundle import, automatic `prod.keys` → `keys.txt` syncing, a **`What are these?`** plain-English guide, and a live 4-slot readiness checklist (with honest **`Ready ✓`**, **`Partial (x/3)`**, and **`Optional`** badges across Switch `prod.keys`, 3DS `aes_keys.txt`/`boot9.bin`, 3DS `seeddb.bin`, and PS Vita `PSV_GAMES`/`UPDATES`/`DLCS.tsv`).
- **Automatic `drop/` Key & `.tsv` Installation:** Dropping `prod.keys`, `aes_keys.txt`, `boot9.bin`, `seeddb.bin`, `PSV_*.tsv`, or a key-only `.zip` directly into `drop/` now validates and installs them cleanly into `tools/` (and reloads config mid-batch so ROMs dropped alongside them benefit immediately) instead of quarantining them.
- **Plain-English `Action Needed` Notices & Explorer Folder Guides:** Added friendly, zero-jargon next-step tips in `Forge & Activity` (replacing silent green `Routed` rows with amber **`Action Needed`** badges when a 3DS eShop `.cia` or PS Vita `.pkg` falls back due to missing keys/licenses, plus helpful Switch & Vita3K tips) and automatically writes a concise `WHAT IS THIS FOLDER.txt` guide inside `3ds/_cia_install/` and `psvita/_updates_dlc/`.

### Changed
- **Renamed `Doctor & Tools` Tab to `Tools & Keys`:** Simplified the desktop tab name and controls (`Import Keys & .tsv...`, `Refresh Status`) so first-time users can immediately find where console keys, `.tsv` files, and external tools are managed (CLI `python main.py doctor` remains unchanged).
- **Streamlined Setup Wizard Step 2:** Dynamically switches **`Run Setup`** to **`Next`** when no tools or Python dependencies are checked, quietly saving `config.toml` and jumping straight to Step 4 (`Console Keys & Finish`) without running an empty install step.

### Fixed
- **Setup Wizard Label Ampersand:** Escaped `ZArchive & CDecrypt` properly in Qt checkboxes so the `&` is no longer swallowed as a mnemonic.

## [0.4.0] - 2026-11-29

### Added
- **Built-In ROM Patcher (`ROM Patcher` GUI Tab & `main.py patch` CLI):** Non-destructive ROM patching supporting **IPS / IPS32**, **BPS**, **UPS**, and streaming **PPF (v1/v2/v3)** in pure Python (with live CRC32 verification and SNES 512-byte copier header detection), plus optional **`xdelta3`** (`.xdelta` / `.xdelta3` / `.vcdiff`) auto-installed via `setup_volundr.py` / Setup Wizard and checked in Doctor & Tools.
- **Direct Archive & Library Disc Patching:** Select archived base ROMs or multi-patch archives (`.zip`/`.7z`/`.rar`), or patch compressed **`.chd` / `.rvz`** games straight from your existing ROM library (transparently unpacked in `.staging/`, patched, defaulted to the base ROM filename for seamless atomic in-place updates without rescraping with an opt-in `Append "(Patched)"` toggle, and either forged & routed straight into your library or saved to a chosen folder).
- **Multi-System Mod Sync (`Mod Sync` GUI Tab & `main.py sync-mods` CLI):** Scans your owned **Nintendo Switch** (`.xci`/`.xcz`/`.nsp`/`.nsz`) and **Nintendo 3DS** (`.cci`/`.3ds`/`.cia`) library Title IDs and matches them against community GitHub mod repositories via an `ETag`-cached Tree API index (5 built-in Switch presets including `Fl4sh9174/Switch-Emulator-Ultrawide-FPS-Mods`, `Kenji-NX`, `theboy181`, `StevensND`, and `ChanseyIsTheBest`, 1 3DS preset `Reshiban/60FPS-AR-CHEATS-3DS`, plus custom GitHub repo URLs). Downloads only owned games, recursively extracts nested archives, normalizes `exefs/` folders atomically into `<library_root>/<system>/_mods/` (with per-system remembered custom Sync Folders, Readable vs. Direct `load/` layout options, SHA manifest update tracking, and an optional `Skip non-16:9 / ultrawide mods` aspect-ratio filter).

### Changed
- **Desktop GUI Layout Sizing:** Increased default main window size to `1080×780` (minimum `900×680`) and locked input group sizing so all five tabs display comfortably without clipping on high-DPI displays.

## [0.3.1] - 2026-11-28

### Added
- **One-Click Windows Launcher (`Start Volundr.bat`):** Auto-bootstraps `.venv`, installs core and GUI dependencies on first run, and launches Völundr windowless via `pythonw.exe`.
- **3DS Base Game `.cia` → Decrypted `.cci` Conversion & `seeddb.bin` Support:** Automatically reads `.cia` TMD Title IDs to convert Base Games (`00040000...`) and Demos (`00040002...`) into standalone decrypted `.cci` files in `roms/3ds/` for Azahar & Cocoon FE (including 9.6+ SeedCrypto eShop games via optional `tools/3ds/seeddb.bin`), while keeping Updates (`0004000e...`) and DLC (`0004008c...`) in `3ds/_cia_install/`. Added `cia_games_to_cci` toggle in `config.toml` / Advanced Settings and `3DS seeddb` check in Doctor & Tools.

### Changed
- **Automatic ROM Forge Theme & UI Copy:** Updated Völundr's tagline to **Automatic ROM Forge** and refreshed desktop GUI labels (`Auto Forge` / `Pause Forge`, `Forge Now`, `Forge & Activity`, `Auto-Forging` / `Forging...` status states, tray menu/toast, and Setup Wizard/log flavour text).
- **GUI-First Documentation:** Streamlined `README.md`, `docs/getting-started.md`, and `docs/desktop-gui.md` to guide newcomers directly to the Desktop GUI and `Start Volundr.bat`, moving CLI commands and manual tool tables into collapsible reference sections.

### Fixed
- **Windowless `pythonw.exe` Subprocess Execution:** Fixed `'NoneType' object has no attribute 'isatty'` when running conversions under windowless `pythonw.exe` (via `Start Volundr.bat` / `volundr_gui.pyw`), redirected `None` `stdout`/`stderr` safely to `os.devnull`, and added `CREATE_NO_WINDOW` on Windows so child CLI tools no longer flash console windows.
- **Dolphin & PS Vita `pkg2zip` Auto-Installers:** Switched `setup_volundr.py` Dolphin discovery to Dolphin's official JSON update API (`dolphin-emu.org/update/latest/beta`), fixed HTTP 403 error attribution for non-GitHub hosts, and updated `lusid1/pkg2zip` asset matching for `pkg2zip.zip`.
- **Readable Monospace Code Pills in GUI Dialogs:** Restyled inline code snippets in the Setup Wizard and Check for Updates dialogs to use smooth antialiased Consolas pills instead of Qt's fallback bitmap Courier font.

## [0.3.0] - 2026-11-26

### Added
- **Optional PySide6 (Qt 6) Desktop GUI & System Tray (`main.py gui` / `volundr_gui.pyw`):** Full dark-themed native desktop UI with a live **Watch & Activity** dashboard, **Doctor & Tools** diagnostics tab, **Settings** & **Advanced Settings** dialogs, system tray icon with live watching/paused status dot, desktop notifications, and windowless Windows launcher (`volundr_gui.pyw`). Kept strictly optional via `requirements-gui.txt` so CLI & Docker builds stay lean.
- **Graphical First-Time Setup Wizard (`SetupWizardDialog`):** 4-step guided setup dialog powered by `setup_volundr.py` that auto-detects missing/partial CLI tools and Python dependencies, streams download/install progress live, configures `config.toml` without losing comments, and can be reopened anytime from **Settings → Run Setup Wizard...**.
- **One-Click GitHub Updater (`UpdateDialog`):** Startup update check pill + formatted release notes dialog with safe `git pull --ff-only` update & restart, `ETag` conditional caching, and automatic `releases.atom` fallback when GitHub's unauthenticated API rate limit is hit.
- **Dedicated Windows Taskbar Icon & Völundr Brand Shield (`docs/assets/logo.svg`):** Sets a dedicated Windows `AppUserModelID` and renders multi-resolution (`16`–`256` px) icons so the Windows taskbar displays Völundr's icon instead of Python's default icon.
- **Default Paused GUI Startup:** Desktop GUI now opens in **Paused** state by default, with a persistent Settings toggle (*Start watching automatically when Völundr launches*) and `--autowatch` / `--no-autowatch` CLI flags.

### Fixed
- **Live Doctor Refresh & Runtime Module Cache:** Added `clear_module_cache()` (`importlib.invalidate_caches()` + `has_module.cache_clear()`) and live config re-resolution inside `refresh_doctor()` so newly installed Python dependencies (`pycryptodome`, `pyctr`) or newly placed console keys/tools turn green immediately without restarting the GUI.
- **Clean Terminal Exit on GUI Close:** Explicitly exits the Qt event loop when closing without tray-minimize and handles `Ctrl+C` (`SIGINT`) cleanly via a Qt timer so launching terminals never hang.

## [0.2.0] - 2026-11-25

### Added
- **Guided Setup Script (`setup_volundr.py`):** Stdlib-only interactive installer that creates `.venv`, generates `config.toml` with your `library_root`, downloads official upstream CLI tools into `tools/` (with `--dry-run`, `--yes`, and per-tool selection), and runs `main.py doctor`. Made the default Quick Start method in `README.md`.
- **Automatic Switch `prod.keys` → `keys.txt` Sync:** Auto-discovers standard Switch `prod.keys` (in `tools/nscb/ztools/`, `tools/nscb/`, `tools/switch/`, or `~/.switch/prod.keys`) and automatically copies/refreshes it to `keys.txt` for `NSC_Builder` (`squirrel`) without modifying the original `prod.keys`.
- **Duplicate/Older Switch Update Guard:** Update-only Switch drops with a numeric version `<=` the version already merged in the library donor now skip copying and rebuilding, saving multi-GB network/disk I/O while safely cleaning up the dropped file.
- **Zensical Documentation Site:** Added `zensical.toml`, `docs/`, and `.github/workflows/docs.yml` for automated GitHub Pages deployment.

### Fixed
- **Untagged No-Intro Switch `.xci` Pairing in `watch` Mode:** Pairs untagged Switch Base archives with sibling TitleID-bearing Updates/DLCs in `drop/` by normalized game title and passes `game_title_hint` when checking the library for an untagged Base donor.
- **Mis-Tagged Switch `[BASE]` Filenames:** Recognizes explicit `[BASE]` / `(BASE)` tags even when an archive filename accidentally carries an Update TitleID (`...800`).
- **Colons in Zip Entry Names:** Tightened Zip-Slip validation (`validate_safe_entries`) to block real Windows drive prefixes (`C:...`) while allowing colons inside game titles (e.g. `The Legend of Zelda: Breath of the Wild`), and sanitized Windows-illegal characters in stdlib zip preview/fallback paths.
- **Terminal Version Tag Display:** Escaped Rich markup in `watch` logs and routing summaries so bracketed version tags like `[v262144]` render verbatim.

## [0.1.0] - 2026-11-23

### Added
- Initial release of Völundr: cross-platform automated ROM ingestion pipeline for Windows, Linux, and Docker (`doctor`, `inspect`, `process`, `scan`, `watch`).
- Zero-extraction 5-way arcade classification (`cps1`, `cps2`, `cps3`, `neogeo`, `fbneo`) and binary header / ISO9660 disc sniffing.
- Format conversion & routing for PS1 (`.chd` / multi-disc `.pbp` + `.sbi`), PS2/PSP/Sega/PCE CD (`.chd`), GameCube/Wii (`.rvz`), Nintendo Switch (merged `.xci` + `.nsz` decompression), 3DS (streaming AES-CTR decryption + `.cci` + `_cia_install`), Wii U (`.wua` / `cdecrypt` / Loadiine fallback), and PS Vita (`param.sfo`, Vita3K `.zip`, `.pkg` + `pkg2zip`, Cocoon FE `.dpt` tags).
- Syncthing- and Samba-safe atomic transfers (`~syncthing~*.tmp` → byte verification → `os.replace()`), ROMarr two-library platform bucket support, example TOML templates, friendly missing-config guidance, and MIT License.
