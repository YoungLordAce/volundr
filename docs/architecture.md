# Architecture & Testing

## Module Overview (`src/`)

| Module | Responsibility |
| :--- | :--- |
| `src/constants.py` | Archive extensions, ignored sidecar/metadata sets, temp download markers, Syncthing temp prefixes, default key paths, and ROMarr platform bucket names |
| `src/runner.py` | Unified external process execution (`run_capture`, `run_streaming`, `run_psxpackager`, `stream_stdout_slice`) with `rich` spinners, tail error ring-buffers, and Linux `.NET` bundle environment handling |
| `src/config_loader.py` | TOML configuration parser, friendly missing-config guidance (`MissingConfigError`), cross-platform binary/key resolver, cached `7z` RAR capability probe, and Linux GNOME GVFS `smb://` mount resolver |
| `src/archive_handler.py` | Cached zero-extraction archive listing, 5-way arcade classification (`arcade_db.py`), lock-protected `StagingJobDir` context manager, Zip-Slip validation, and 16 MiB header-preview streaming |
| `src/identifier.py` | 6-pass directory & binary header sniffer (Wii U Loadiine & WUP/NUS trees, PS Vita `sce_sys/param.sfo` & `.pkg` + TSV lookup, Switch family bundles, `.cue`/`.gdi` optical descriptors, and standalone magic-byte/ISO9660 inspection) |
| `src/ctr_decrypt.py` | Pure-Python streaming 3DS NCSD/NCCH AES-CTR decryptor and `inspect_3ds_header()` (`NoCrypto` vs `ZeroKey` vs keyslot `0x2C`/`0x25`/`0x18`/`0x1B`) |
| `src/ps3_decrypt.py` | PlayStation 3 Redump `.iso` encryption detection (sector-0 region table + `LIC.DAT`/`EBOOT.BIN`), `.dkey` resolution, pluggable decryption backends (`tonyp7/PS3Dec`, `Redrrx/ps3dec`, pure-Python `pycryptodome`), and pure-Python ISO9660 → JB extraction |
| `src/library_forge.py` | Shared Custom Forge in-place library forging engine (`scan_library`, `replan_items`, `estimate_disk_space`, `execute_custom_forge`) with dated backup `manifest.json` rollback ledger |
| `src/switch_bundler.py` | Horizon OS TitleID (`16-hex`) family grouping, PFS0 `.tik` inspection, duplicate/older update detection, explicit `[BASE]` / add-on tag classification, and library Base donor discovery backed by bounded `@lru_cache(maxsize=4096)` |
| `src/converter.py` | Unified `ConversionStrategy` registry (`CONVERSION_STRATEGIES`) driving live conversion, `--dry-run` prediction, `inspect` planning, Switch `prod.keys` → `keys.txt` sync, CUE healing, and PSX `.sbi` sidecar staging |
| `src/router.py` | Syncthing-safe atomic file & directory transfers (`~syncthing~<name>.tmp` → byte verification → `os.replace()`), POSIX `.m3u` generation, `WHAT IS THIS FOLDER.txt` folder guides, quarantine routing, and batch orchestration |
| `src/watcher.py` | Watchdog event listener, Win32 `CreateFileW(dwShareMode=0)` / POSIX `flock` lock verifier, ROMarr platform-bucket expansion, multi-disc & Switch family coalescing, and sequential worker queue |
| `src/keys_manager.py` | Console key & PS Vita `.tsv` validation, `.zip` bundle extraction, 1-click emulator auto-detection (Eden/Citron/Sudachi/Yuzu/Ryujinx/Azahar/Citra/Lime3DS), and `drop/` auto-install integration |
| `src/patcher.py` | Pure-Python non-destructive IPS/IPS32, BPS, UPS, and streaming PPF (v1–v3) ROM patcher with CRC32 verification, SNES copier header detection, optional `xdelta3`, and archive/library `.chd`/`.rvz` round-tripping |
| `src/mod_sync.py` | Switch & 3DS library Title ID scanner, `ETag`-cached GitHub Tree API index, SHA manifest diffing, recursive mod archive extraction, `exefs/` normalization, and non-16:9 / ultrawide mod filtering |
| `src/shortcuts.py` | Windows branded `Volundr.lnk` shortcut creator (`docs/assets/volundr.ico`) with OneDrive-aware Desktop and Start Menu folder resolution |
| `src/gui/` | Isolated PySide6 (Qt 6) desktop UI (`app.py`, `patcher_tab.py`, `mod_sync_tab.py`, `keys_panel.py`, `setup_wizard.py`, `dialogs.py`, `updater.py`, `theme.py`) — lazy-imported only for `main.py gui` |

---

## Running the Unit Test Suite

All tests run self-contained against `config.example.toml` and `config.docker.example.toml` (no personal `config.toml` or network access required):

```bash
# Windows
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# Linux / macOS
./.venv/bin/python -m unittest discover -s tests -v
```

---

## Building This Docs Site Locally

To preview the Zensical documentation locally before pushing:

```bash
pip install zensical
zensical serve
```

GitHub Actions (`.github/workflows/docs.yml`) automatically runs `zensical build --clean` and publishes to GitHub Pages on every push to `main`.
