# Desktop GUI & System Tray

Völundr includes an optional native **PySide6 (Qt 6)** desktop application and system tray controller for Windows and Linux. Because `PySide6` is kept in a separate `requirements-gui.txt` file and lazy-loaded only when launching the UI, headless servers and Docker images stay completely lean.

![Völundr Desktop GUI — Forge & Activity](assets/gui-watch.png)

---

## Installing & Launching

### Windows (One-Click Launcher — Easiest)
Double-click **`Start Volundr.bat`** in your `volundr` folder. On first run it automatically creates `.venv`, installs `requirements.txt` + `requirements-gui.txt`, creates a branded **`Volundr.lnk`** shortcut using `docs/assets/volundr.ico`, and launches Völundr windowless (with the built-in **Setup Wizard** guiding you through folders, external tools, console keys, and optional **Desktop & Start Menu** shortcuts).

*(You can also create or refresh Desktop, Start Menu, and local shortcuts anytime via **Settings → Setup & Maintenance → Create Desktop Shortcut**, or launch directly via `volundr_gui.pyw` / `.\.venv\Scripts\python.exe main.py gui`.)*

### Linux / macOS (One-Command Launcher)
```bash
chmod +x start_volundr.sh
./start_volundr.sh
```
On first run, `start_volundr.sh` automatically creates `.venv`, installs `requirements.txt` + `requirements-gui.txt`, and launches the Desktop GUI. On Linux, the **Setup Wizard** (and **Settings → Setup & Maintenance → Create Desktop Shortcut**) can create Freedesktop **`.desktop`** launchers in `~/.local/share/applications/volundr.desktop` (and `~/Desktop/Volundr.desktop` if present) with the Völundr SVG icon and Wayland `StartupWMClass=volundr` dock matching.

*(Or run manually inside an existing venv via `./.venv/bin/python main.py gui`.)*

### Launch Flags

| Flag | Description |
| :--- | :--- |
| `--minimized` | Start hidden directly in the system tray |
| `--autowatch` | Start Watch mode immediately on launch (overrides your saved Settings preference) |
| `--no-autowatch` | Open in Paused state (overrides your saved Settings preference) |

---

## Interface Tour

### Forge & Activity
- **Live Glowing Status Indicator:** Shows **Auto-Forging** (green), **Forging...** (blue), **Paused** (amber), or **Error** (red).
- **Quick Controls & Drag-and-Drop Forging:** Toggle **Auto Forge / Pause Forge**, trigger a one-shot **Forge Now**, open your **Drop** and **Library** folders directly in Explorer/Files, or drag and drop ROM files, archives, multi-disc sets, or folders anywhere onto **Forge & Activity** to forge them immediately (originals outside `drop/` are kept untouched).
- **Recent Activity & Color-Coded Live Event Log:** Track every **FORGED**, **ACTION NEEDED**, **SKIPPED**, **DEFERRED**, or **QUARANTINED** item alongside a real-time dark console log with color-coded lines (**green** for `✔ Forged` / `🔑 Installed`, **blue** for `ℹ Tip:`, **amber** for `⚠ Action Needed` / `Quarantined`, **red** for `✖ ERROR`), plus one-click **Copy Log** and **Clear Log** buttons for easy issue reporting.
- **System Tray:** Closing the window optionally minimizes Völundr to the system tray (with a live green/amber status dot on the tray icon, desktop notifications, and a right-click quick menu). On Linux desktops without a system tray (such as GNOME without an AppIndicator extension), the *Hide to system tray* option is automatically disabled and closing the window exits Völundr cleanly.

### ROM Patcher
Apply fan translations, bugfixes, and ROM hacks directly without touching the drop folder or modifying your originals:
- **Built-in Formats:** **IPS / IPS32**, **BPS**, **UPS**, and streaming **PPF (v1/v2/v3)** work out of the box with live CRC32 verification (and automatic 512-byte SNES copier header mismatch detection).
- **Disc & NDS Patches:** Supports **`.xdelta` / `.xdelta3` / `.vcdiff`** via optional `xdelta3` (installable right from the Setup Wizard).
- **Archive & Library-Source Support:** Drag-and-drop raw ROMs, `.zip`/`.7z`/`.rar` archives (including multi-patch archives), or even already-forged `.chd` / `.rvz` games straight from your library — Völundr unpacks in `.staging/`, applies the patch, keeps your base ROM filename by default (for seamless atomic in-place updates without rescraping, with an opt-in **`Append "(Patched)"`** toggle when you want to keep both), and either **Forges & Routes to Library** or saves to a folder you choose.

![Völundr Desktop GUI — ROM Patcher](assets/gui-patcher.png)

### Mod Sync
Scan your existing **Nintendo Switch** and **Nintendo 3DS** library folders by Title ID and sync community FPS, resolution, graphics, and cheat mods from GitHub **only for the games you actually own**:
- **Verified Built-In Presets + Custom GitHub URLs:** Includes 5 curated Switch mod repositories (`Fl4sh9174`, `Kenji-NX`, `theboy181`, `StevensND`, `ChanseyIsTheBest`) and 1 Nintendo 3DS 60 FPS cheat repository (`Reshiban`), plus support for pasting any TitleID-tagged `owner/repo` URL.
- **Eden & Azahar Ready:** Automatically extracts `.zip`/`.rar`/`.7z` packs into clean folders (normalizing loose `.pchtxt` files into `exefs/`), with a choice between **Readable (`<Game> [<TitleID>]/<Mod>/`)** for Eden's Android folder picker or **Direct (`<TitleID>/<Mod>/`)** for desktop emulator `load/` folders.
- **Syncthing-Safe & Handheld Friendly:** Defaults to `<library_root>/<system>/_mods/` (keeping any device-local `Mods` folder untouched and preventing ghost frontend entries), uses ETag caching + SHA manifest tracking (`New` / `Update Available` / `Up to Date ✓`), and includes an optional **`Skip ultrawide-only mods (21:9 / 32:9)`** toggle for 16:9 handhelds.

![Völundr Desktop GUI — Mod Sync](assets/gui-mod-sync.png)

### Tools & Keys
Run non-blocking read-only status checks on your Python dependencies, disk space, NAS write/atomic-rename permissions, external CLI tools, and console keys—with a one-click **Import Keys & `.tsv`...** manager (supporting **Auto-Detect from Emulators**, drag-and-drop multi-file/`.zip` import, and a live 4-console readiness checklist), an **Open `tools/` Folder** shortcut, and live **Refresh Status**. You can also drop `prod.keys`, `aes_keys.txt`, `boot9.bin`, `seeddb.bin`, or `PSV_*.tsv` directly into `drop/` anytime and Völundr installs them automatically.

![Völundr Desktop GUI — Tools & Keys](assets/gui-doctor.png)

![Völundr Desktop GUI — Console Keys Importer](assets/gui-keys.png)

### Settings & Advanced Settings
Configure `watch_dir`, `library_root`, and `post_process_action` safely (preserving all comments and formatting in `config.toml`), customize desktop/tray behavior (default startup state is **Paused**, toggleable with *Start Auto Forge automatically when Völundr launches*), create branded Desktop & Start/Application Menu shortcuts on Windows and Linux (**Create Desktop Shortcut**), and open **Advanced Settings...** for stability polling, staging headroom, PS1 PBP compression, Switch merge format, 3DS `.cia` → `.cci`, and Wii U `.wua` options.

![Völundr Desktop GUI — Settings](assets/gui-settings.png)

### Guided Setup Wizard
Opens automatically on first launch (or whenever `config.toml` is missing) and can be reopened anytime from **Settings → Setup & Maintenance → Run Setup Wizard...**. It auto-detects which external CLI tools and Python dependencies are missing or partial (dynamically switching **Run Setup** to **Next** when nothing needs installing, and showing a one-click copyable distro package command banner on Linux for `chdman` & `dolphin-tool`), downloads official upstream & `volundr-tools` mirror releases via `setup_volundr.py` with live log streaming, embeds the **Console Keys & `.tsv` Importer** plus a Windows/Linux Desktop & Menu shortcut option on Step 4, and refreshes **Tools & Keys** automatically when finished.

![Völundr Desktop GUI — Setup Wizard](assets/gui-wizard.png)

### One-Click Updater
Völundr checks GitHub Releases on startup (toggleable in Settings) and provides a **Check for Updates** dialog with formatted release notes and a safe one-click **Update** button — working for **both Git clones (`git pull --ff-only`) and no-Git ZIP installs** (downloading and safely overlaying the official GitHub Release `.zip` while preserving `config.toml`, `.venv/`, `tools/`, keys, and ROM folders), followed by a dependency refresh and clean app restart. Uses `ETag` conditional caching and an automatic `releases.atom` fallback so update checks remain reliable even when GitHub's unauthenticated API rate limit is hit.

### Custom Forge (In-Place Library Forging)
Available as the **Custom Forge** tab in both the Desktop GUI and Web UI (as well as `python main.py custom-forge [target] [--apply]` on the CLI):
- **Read-only preview first:** Point Völundr at any existing ROM library folder to scan and group items by folder or system, skipping saves (`.srm`, `.sav`), artwork (`media/`, `images/`), metadata (`gamelist.xml`, `.m3u`), and multi-ROM archives automatically.
- **"Leave It As You Found It" safe defaults:** Preserves original filename stems and leaves outputs in the exact folder where each ROM was found; structural moves (`_discs/`, `_updates_dlc/`), PS1 `.pbp` merging, Switch merging, `.m3u` generation, and DLC/Update processing are opt-in toggles with instant in-memory preview updates.
- **Original-file policies & rollback manifest:** Defaults to moving originals into a dated backup folder (`<backup_root>/<YYYY-MM-DD_HHMMSS>_<job_id>/`) with an incremental `manifest.json` rollback ledger; also supports verified post-forge deletion (with explicit confirmation) or keeping originals alongside.
- **Mutual exclusion & Forge Summaries:** Automatically pauses **Auto Forge** while Custom Forge runs (resuming on finish/cancel) and displays a post-run **Forge Summary** card (forged/failed counts, per-system breakdown, before → after size, space saved, and elapsed time).

![Völundr Desktop GUI — Custom Forge](assets/gui-custom-forge.png)
