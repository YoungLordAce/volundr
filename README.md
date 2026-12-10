# <img src="docs/assets/logo.svg" alt="Völundr icon" width="36" align="absmiddle"> Völundr

[![Documentation](https://img.shields.io/badge/docs-github.io-blue)](https://younglordace.github.io/volundr/)
[![Docker Hub](https://img.shields.io/badge/docker-revenance%2Fvolundr-2496ED?logo=docker&logoColor=white)](https://hub.docker.com/r/revenance/volundr)
[![License: GPL v3](https://img.shields.io/badge/license-GPLv3-blue)](LICENSE)

**Automatic ROM Forge — drop raw ROM archives in → forge clean, compressed, emulator-ready games sorted into your library automatically.**

Völundr uses a **binary-first 4-tier identification engine** (magic bytes, cartridge checksums, optical track/ISO9660/XDVDFS headers, and an offline 8,800+ romset FBNeo CRC32 index) across **50 built-in consoles**, converts games to their optimal emulator format (`.chd`, `.pbp`, `.rvz`, `.xci`, `.cci`, `.wua`, Vita3K `.zip`, decrypted PS3 `.iso`/JB/`.chd`, Xbox 360 `.iso`/XEX, linear `.md`), supports **Custom Forge** in-place optimization for existing ROM libraries with live progress bars and Forge Summaries, and moves everything safely into your local drive or NAS. Available as a **native Desktop App + System Tray (Windows & Linux)** or a lightweight **headless CLI / Docker container + Web UI**.

**Full Documentation:** [younglordace.github.io/volundr](https://younglordace.github.io/volundr/)

![Völundr Desktop GUI — Forge & Activity](docs/assets/gui-watch.png)

<details>
<summary><strong>More Screenshots (Custom Forge, ROM Patcher, Mod Sync, Tools & Keys, Console Keys Importer, Settings, Setup Wizard, & CLI)</strong></summary>

#### Custom Forge (In-Place Library Forging)
![Völundr Desktop GUI — Custom Forge](docs/assets/gui-custom-forge.png)

#### ROM Patcher
![Völundr Desktop GUI — ROM Patcher](docs/assets/gui-patcher.png)

#### Multi-System Mod Sync
![Völundr Desktop GUI — Mod Sync](docs/assets/gui-mod-sync.png)

#### Tools & Keys
![Völundr Desktop GUI — Tools & Keys](docs/assets/gui-doctor.png)

#### Console Keys & `.tsv` Importer
![Völundr Desktop GUI — Console Keys Importer](docs/assets/gui-keys.png)

#### Settings & System Tray
![Völundr Desktop GUI — Settings](docs/assets/gui-settings.png)

#### Built-in First-Time Setup Wizard
![Völundr Desktop GUI — Setup Wizard](docs/assets/gui-wizard.png)

#### Headless CLI Watch Mode
![Völundr CLI Watch Mode](docs/assets/watch.svg)

</details>

---

## Quick Start (Desktop App — Recommended)

Requires **Python 3.11+** ([python.org](https://www.python.org/downloads/) — on Windows you can also run `winget install -e --id Python.Python.3.13`).

### Windows (Easiest — No Git Required)
1. **Download Völundr:**
   - **No Git:** Download **Source code (zip)** from the [latest GitHub Release](https://github.com/YoungLordAce/volundr/releases/latest) and extract the folder *(Right-click `.zip` → Extract All...)*.
   - **With Git:** `git clone https://github.com/YoungLordAce/volundr.git`
2. **Double-click `Start Volundr.bat`** inside the extracted folder.
   - On first launch, it automatically sets up `.venv`, installs all Python + GUI dependencies, and creates a branded **`Volundr.lnk`** shortcut (with Völundr's shield icon and zero CMD flash).
   - The **Setup Wizard** opens automatically to pick your ROM library folder, download the official external CLI tools for the consoles you want, import optional console keys, and optionally add **Desktop & Start Menu** shortcuts *(also available anytime via **Settings → Create Desktop Shortcut**)*.
3. Drag & drop ROMs, archives, or folders straight onto the **Forge & Activity** window — or click **Auto Forge** (or **Forge Now**) and drop them into `./drop`!

### Linux / macOS
```bash
git clone https://github.com/YoungLordAce/volundr.git
cd volundr
chmod +x start_volundr.sh
./start_volundr.sh
```
`start_volundr.sh` automatically creates `.venv`, installs dependencies, and launches the Desktop GUI with the built-in **Setup Wizard** (which downloads prebuilt Linux tools from `volundr-tools`, auto-detects native & Flatpak emulator keys, and can create Application Menu & Desktop `.desktop` launchers).

### Docker / NAS (Unraid, Synology, TrueNAS, Portainer)

Pre-built images with **all 9 external CLI tools** and a **built-in Web UI on port `8787`** are published to **Docker Hub** (`revenance/volundr:latest`) and **GHCR** (`ghcr.io/younglordace/volundr:latest`) — no Git clone or local build required. *(Prefer headless CLI-only mode? Set `VOLUNDR_WEB_ENABLED=false`.)*

Save as `docker-compose.yml` (or copy [`docker/docker-compose.example.yml`](docker/docker-compose.example.yml)) and replace the host paths on the left side of each `:`:

```yaml
services:
  volundr:
    image: revenance/volundr:latest
    container_name: volundr
    restart: unless-stopped
    ports:
      - "8787:8787"      # Web UI — open http://<server-ip>:8787
    environment:
      - PUID=1000        # Unraid: 99 | Linux: run `id`
      - PGID=1000        # Unraid: 100
      - UMASK=002
      - TZ=UTC
    volumes:
      - /path/to/appdata/volundr:/config
      - /path/to/games/drop:/drop
      - /path/to/games/library/roms:/library
      - /path/to/games/processed:/processed
      - /path/to/games/quarantine:/quarantine
      # Optional: mount /staging on an SSD/NVMe cache for faster disc compression
      # - /path/to/cache/volundr-staging:/staging
```

```bash
docker compose up -d
docker exec volundr volundr doctor   # Verify all tools & write permissions
docker logs -f volundr               # Watch live forging output
```

> **Need a tailored setup for Unraid, Synology, or TrueNAS?** Use the **[Interactive Compose Builder & Docker Guide](https://younglordace.github.io/volundr/docker-nas/#interactive-compose-builder)** — enter your paths once to generate a ready-to-paste `docker-compose.yml`, `docker run` command, or Unraid container mapping.

---

## Optional User-Supplied Console Keys

The Setup Wizard downloads free upstream CLI tools (`7z`, `chdman`, `PSXPackager`, `DolphinTool`, `NSC_Builder`, `ZArchive`, `CDecrypt`, `pkg2zip`, `xdelta3`, `PS3Dec`), but Völundr **never** downloads copyrighted keys or license databases. If you ingest these systems, import your own legally dumped files using **Tools & Keys → Import Keys & `.tsv`...** *(1-click **Auto-Detect from Emulators** for Eden, Citron, Sudachi, Yuzu, Ryujinx, Azahar, Citra, and Lime3DS, or drag-and-drop files / `.zip` bundles)* — or simply drop them straight into `./drop/` and Völundr places them into `./tools/` automatically:

| System | Files | Where to Place Them | What It Enables |
| :--- | :--- | :--- | :--- |
| **Nintendo Switch** | `prod.keys` *(or `keys.txt`)* | `tools/nscb/ztools/` *(or `~/.switch/prod.keys`)* | Required by `squirrel` for `.xci` merging & `.nsz` decompression *(auto-synced to `keys.txt`)* |
| **Nintendo 3DS** | `aes_keys.txt` / `boot9.bin` *(+ optional `seeddb.bin`)* | `tools/3ds/` | Auto-decrypts encrypted `.3ds` dumps and converts Base Game `.cia` packages (`00040000...`) to decrypted `.cci` for Azahar & Cocoon *(Updates/DLC stay in `3ds/_cia_install/`)* |
| **PlayStation 3** | `*.dkey` *(or `dkeys.txt`)* | `tools/ps3/dkeys/` *(or alongside `.iso`)* | Decrypts encrypted Redump PS3 `.iso` discs into emulator-ready `.iso`, `PS3_GAME/` JB folders, or `.chd` |
| **PS Vita** | `PSV_GAMES.tsv`, `PSV_DLCS.tsv`, `PSV_UPDATES.tsv` | `tools/psvita/` | Automatic `zRIF`/`work.bin` license generation and title normalization for `.pkg` files |

---

## Updating

- **In the Desktop App (Git or ZIP installs):** Go to **Settings → Check for Updates** (or click the **Update Available** banner) and hit **Update** — Völundr updates via `git pull --ff-only` if cloned with Git, or automatically downloads and overlays the official GitHub Release `.zip` if installed without Git, refreshes dependencies, and restarts while leaving your `config.toml`, `.venv/`, `tools/`, keys, and ROM folders completely untouched.
- **From the CLI:** Run `git pull` inside your `volundr` folder.

---

<details>
<summary><strong>Headless CLI Setup & Everyday Commands</strong></summary>

Prefer running without a GUI? Use the stdlib-only CLI setup script:

```bash
python setup_volundr.py          # Interactive setup (add --dry-run to preview)
```

| Command | What It Does |
| :--- | :--- |
| `python main.py gui [--minimized]` | Launch the Desktop GUI (`--autowatch` / `--no-autowatch` overrides startup mode) |
| `python main.py web [--port 8787]` | Launch the browser Web UI (`requires requirements-web.txt`; supports `--autowatch` / `--no-autowatch`) |
| `python main.py watch` | Continuously monitor `./drop` and ingest dropped ROMs automatically |
| `python main.py scan [--dry-run]` | One-shot pass over everything currently in `./drop` |
| `python main.py patch <rom> <patch> [--output <dir>]` | Apply a ROM patch (`.ips`/`.bps`/`.ups`/`.ppf`/`.xdelta`) and forge to library (or save to folder) |
| `python main.py sync-mods [system] [--repo <slug>] [--dry-run]` | Sync Switch or 3DS community GitHub mod packs for games owned in your library |
| `python main.py inspect <path...>` | Read-only preview showing detected system and planned action |
| `python main.py process <path...> [--dry-run]` | Ingest specific file(s) or folder(s) directly |
| `python main.py doctor` | Check Python deps, external tools, disk space, and `library_root` write access |

</details>

<details>
<summary><strong>External CLI Tools Reference (Auto-Installed by the Setup Wizard)</strong></summary>

Völundr checks both your system `PATH` and `./tools/` automatically. Cartridge/handheld systems (**NES, SNES, N64, GB/GBC/GBA, Virtual Boy, NDS, Genesis/32X/SMS/GG/SG-1000, PC Engine, NGP/NGPC, WonderSwan, Atari/Lynx/Jaguar, ColecoVision, MSX, Vectrex**) and **Arcade** sets (**CPS1/2/3, Neo Geo, FBNeo**) need no conversion tools beyond 7-Zip for `.7z`/`.rar` archives.

| Tool | Needed For | Official Download | Where to Place It |
| :--- | :--- | :--- | :--- |
| **7-Zip** (`7z` / `7zz`) | `.7z`, `.rar`, `.zip` archives | [7-zip.org](https://www.7-zip.org/download.html) / [ip7z/7zip](https://github.com/ip7z/7zip/releases) | **Win:** `tools/7z/7z.exe` *(or Program Files)*<br>**Linux:** `tools/7z/7zz` or `PATH` |
| **chdman** | PS1, PS2, PSP, Saturn, Dreamcast, Sega CD, PCE CD, Neo Geo CD, 3DO, CD-i → `.chd` | [MAME Releases](https://github.com/mamedev/mame/releases) | **Win:** `tools/chdman/chdman.exe`<br>**Linux:** `mame-tools` on `PATH` |
| **PSXPackager** | PS1 multi-disc → single `.pbp` | [PSXPackager Releases](https://github.com/RupertAvery/PSXPackager/releases) | **Win:** `tools/psxpackager/psxpackager.exe`<br>**Linux:** `tools/psxpackager/psxpackager` |
| **DolphinTool** | GameCube & Wii → `.rvz` | [Dolphin Downloads](https://dolphin-emu.org/download/) | **Win:** `tools/dolphin/DolphinTool.exe`<br>**Linux:** `dolphin-emu-tool` on `PATH` |
| **NSC_Builder** / **nsz** | Nintendo Switch → merged `.xci` & `.nsz` | [NSC_BUILDER](https://github.com/julesontheroad/NSC_BUILDER) / [`volundr-tools`](https://github.com/YoungLordAce/volundr-tools) / [nsz](https://github.com/nicoboss/nsz) | **Win:** `tools/nscb/ztools/squirrel.exe`<br>**Linux:** `tools/nscb/ztools/squirrel` *(auto-installed)*, `squirrel.py`, or `nsz` |
| **ZArchive** *(optional)* | Wii U Loadiine → `.wua` | [ZArchive Releases](https://github.com/Exzap/ZArchive/releases) / [`volundr-tools`](https://github.com/YoungLordAce/volundr-tools) | **Win:** `tools/wiiu/zarchive.exe`<br>**Linux:** `tools/wiiu/zarchive` *(auto-installed)* or `PATH` |
| **CDecrypt** *(optional)* | Wii U encrypted WUP/NUS | [CDecrypt Releases](https://github.com/VitaSmith/cdecrypt/releases) / [`volundr-tools`](https://github.com/YoungLordAce/volundr-tools) | **Win:** `tools/wiiu/cdecrypt.exe`<br>**Linux:** `tools/wiiu/cdecrypt` *(auto-installed)* or `PATH` |
| **pkg2zip** *(optional)* | PS Vita `.pkg` → Vita3K `.zip` | [pkg2zip Releases](https://github.com/lusid1/pkg2zip/releases) / [`volundr-tools`](https://github.com/YoungLordAce/volundr-tools) | **Win:** `tools/psvita/pkg2zip.exe`<br>**Linux:** `tools/psvita/pkg2zip` *(auto-installed)* or `PATH` |
| **xdelta3** *(optional)* | ROM Patcher `.xdelta` / `.vcdiff` patches *(IPS/BPS/UPS/PPF built-in)* | [jmacd/xdelta Releases](https://github.com/jmacd/xdelta/releases) / [`volundr-tools`](https://github.com/YoungLordAce/volundr-tools) | **Win:** `tools/xdelta3/xdelta3.exe`<br>**Linux:** `tools/xdelta3/xdelta3` *(auto-installed)* or `PATH` |

</details>

---

## Documentation

Browse the full guide at **[younglordace.github.io/volundr](https://younglordace.github.io/volundr/)**:
- **[Desktop GUI](https://younglordace.github.io/volundr/desktop-gui/):** System tray, Setup Wizard, Advanced Settings, and one-click updater
- **[Supported Consoles](https://younglordace.github.io/volundr/consoles/):** Per-console conversion rules, multi-disc `.pbp`/`.m3u`, CUE healing, Switch donor caching & duplicate update skip, 3DS/Wii U/PS Vita behavior
- **[Docker & NAS](https://younglordace.github.io/volundr/docker-nas/):** 24/7 headless Docker deployment, Syncthing atomic transfers, and ROMarr two-library integration
- **[Configuration](https://younglordace.github.io/volundr/configuration/) & [Architecture](https://younglordace.github.io/volundr/architecture/):** Full `config.toml` reference, `src/` module map, and running tests

---

## Note & Disclaimer

> **Project Status:** Personal homelab project shared as-is under the [GNU General Public License v3.0 (GPLv3)](LICENSE). Pull requests and bug reports are welcome; support is best-effort.
>
> **Disclaimer:** Völundr includes **no** copyrighted ROMs, BIOS files, console decryption keys, license databases, or third-party executables. You must supply your own legal dumps, keys dumped from hardware you own, and third-party CLI tools.
