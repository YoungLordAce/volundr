# External Tools & Console Keys

Völundr automatically resolves CLI tools from both your system `PATH` and the local `./tools/` directory. You only need to install the tools for the consoles you actually ingest.

!!! tip "Automatic Download (Windows & Linux)"
    Running `python setup_volundr.py` (or the GUI **Setup Wizard**) automatically downloads and places CLI tools into `./tools/` (skipping anything already installed). Downloads are backed by the SHA-256 verified [`YoungLordAce/volundr-tools`](https://github.com/YoungLordAce/volundr-tools) prebuilt mirror — giving Linux users zero-compiler standalone binaries (`squirrel`, `zarchive`, `cdecrypt`, `pkg2zip`, `xdelta3`) and providing automatic fallback on Windows if GitHub API rate-limits upstream releases (pass `--prefer-mirror` to use the mirror directly).

---

## External Tools Table

| Tool | Needed For (ROMs / Formats) | Official Download / Mirror | Where to Place It |
| :--- | :--- | :--- | :--- |
| **7-Zip** (`7z` / `7zz`) | Extracting & peeking `.7z`, `.rar`, `.zip` archives *(recommended for all systems)* | [7-zip.org](https://www.7-zip.org/download.html) / [ip7z/7zip Releases](https://github.com/ip7z/7zip/releases) | **Win:** `tools/7z/7z.exe` *(or standard `C:\Program Files\7-Zip\` install)*<br>**Linux:** `tools/7z/7zz` *(x64 & arm64; recommended for `.rar`)* or `PATH` |
| **chdman** | **PS1** (single-disc), **PS2**, **PSP**, **Saturn**, **Dreamcast**, **Sega CD**, **PC Engine CD** → `.chd` | [MAME GitHub Releases](https://github.com/mamedev/mame/releases) *(extract `chdman.exe`)* | **Win:** `tools/chdman/chdman.exe`<br>**Linux:** install `mame-tools` on `PATH` |
| **PSXPackager** | **PS1 (multi-disc)** → single `.pbp` with built-in disc switching | [RupertAvery/PSXPackager Releases](https://github.com/RupertAvery/PSXPackager/releases) | **Win:** `tools/psxpackager/psxpackager.exe` (+ `Resources/`)<br>**Linux:** `tools/psxpackager/psxpackager` *(needs `.NET 10` runtime)* |
| **DolphinTool** | **GameCube** & **Wii** → `.rvz` | [Dolphin Downloads](https://dolphin-emu.org/download/) *(included in release `.7z`)* | **Win:** `tools/dolphin/DolphinTool.exe` *(or Dolphin on `PATH`)*<br>**Linux:** install `dolphin-emu-tool` on `PATH` |
| **NSC_Builder** (`squirrel`) / **nsz** | **Nintendo Switch** → merged `.xci` (Base + Update + DLC) & `.nsz`/`.xcz` decompression | [julesontheroad/NSC_BUILDER](https://github.com/julesontheroad/NSC_BUILDER) / [`volundr-tools`](https://github.com/YoungLordAce/volundr-tools) / [nicoboss/nsz](https://github.com/nicoboss/nsz) | **Win:** `tools/nscb/ztools/squirrel.exe`<br>**Linux:** `tools/nscb/ztools/squirrel` *(standalone binary via Setup Wizard)*, `squirrel.py`, or `nsz` |
| **ZArchive** *(optional)* | **Wii U** Loadiine folders → `.wua` *(falls back to clean folders if absent)* | [Exzap/ZArchive Releases](https://github.com/Exzap/ZArchive/releases) / [`volundr-tools`](https://github.com/YoungLordAce/volundr-tools) | **Win:** `tools/wiiu/zarchive.exe`<br>**Linux:** `tools/wiiu/zarchive` *(auto-installed via Setup Wizard)* or `PATH` |
| **CDecrypt** *(optional)* | **Wii U** encrypted WUP/NUS (`title.tmd`) decryption | [VitaSmith/cdecrypt Releases](https://github.com/VitaSmith/cdecrypt/releases) / [`volundr-tools`](https://github.com/YoungLordAce/volundr-tools) | **Win:** `tools/wiiu/cdecrypt.exe`<br>**Linux:** `tools/wiiu/cdecrypt` *(auto-installed via Setup Wizard)* or `PATH` |
| **pkg2zip** *(optional)* | **PS Vita** Sony `.pkg` → Vita3K-installable `.zip` | [lusid1/pkg2zip Releases](https://github.com/lusid1/pkg2zip/releases) / [`volundr-tools`](https://github.com/YoungLordAce/volundr-tools) | **Win:** `tools/psvita/pkg2zip.exe`<br>**Linux:** `tools/psvita/pkg2zip` *(auto-installed via Setup Wizard)* or `PATH` |
| **xdelta3** *(optional)* | **ROM Patcher** `.xdelta` / `.vcdiff` patches *(IPS/BPS/UPS/PPF are built-in)* | [jmacd/xdelta Releases](https://github.com/jmacd/xdelta/releases) / [`volundr-tools`](https://github.com/YoungLordAce/volundr-tools) | **Win:** `tools/xdelta3/xdelta3.exe`<br>**Linux:** `tools/xdelta3/xdelta3` *(auto-installed via Setup Wizard)* or `PATH` |

*Cartridge systems (**NES, SNES, N64, GBA, NDS**) and **Arcade** sets (**CPS1/2/3, Neo Geo, FBNeo**) work out of the box — just 7-Zip if they arrive inside `.7z`/`.rar` archives.*

---

## User-Supplied Console Keys & Databases

Everything inside `tools/` (except `tools/README.md`) is ignored by `.gitignore` and `.dockerignore`. Supply your own files dumped from hardware you own.

!!! tip "Easiest Way to Import Keys & `.tsv` Files"
    In the Desktop GUI, open **Tools & Keys → Import Keys & `.tsv`...** (or Step 4 of the Setup Wizard) to **Auto-Detect from Emulators** (Eden, Citron, Sudachi, Yuzu, Ryujinx, Azahar, Citra, Lime3DS — including Linux **Flatpak** installs under `~/.var/app/`) in one click, drag-and-drop individual files or a `.zip` bundle—or simply drop `prod.keys`, `aes_keys.txt`, `boot9.bin`, `seeddb.bin`, or `PSV_*.tsv` right into your `drop/` folder and Völundr places them into `tools/` automatically.

![Völundr Console Keys & .tsv Importer](assets/gui-keys.png)

| System | Files | Where to Place Them | What It Enables |
| :--- | :--- | :--- | :--- |
| **Nintendo Switch** | `prod.keys` *(or `keys.txt`)* | `tools/nscb/ztools/` *(or `tools/nscb/`, `tools/switch/`, or `~/.switch/prod.keys`)* | Required by `squirrel` for Switch `.xci` merging & `.nsz` decompression. Drop Base + Update + DLC together into `drop/` to bundle into one `.xci`. Völundr automatically copies `prod.keys` → `keys.txt`. |
| **Nintendo 3DS** | `aes_keys.txt` or `boot9.bin` *(+ optional `seeddb.bin`)* | `tools/3ds/` *(also checks native & Flatpak Azahar/Citra `sysdata/` folders)* | Auto-decrypts encrypted `.3ds` cartridge dumps and converts eShop Base Game `.cia` files to `.cci` for Azahar *(add `seeddb.bin` for newer 9.6+ SeedCrypto eShop games)*. |
| **PlayStation Vita** | `PSV_GAMES.tsv`, `PSV_DLCS.tsv`, `PSV_UPDATES.tsv` | `tools/psvita/` | Optional automatic `zRIF` lookup, `work.bin` license injection into Vita3K `.zip` archives, and official game title normalization. |

---

## Expected `tools/` Directory Layout

```text
tools/
├── 7z/
│   ├── 7z.exe                  # Windows (optional if installed in C:\Program Files\7-Zip\)
│   └── 7zz                     # Linux standalone binary (x64 & arm64; enables full .rar support)
├── chdman/
│   └── chdman.exe              # Windows (Linux: install `mame-tools` on PATH)
├── dolphin/
│   └── DolphinTool.exe         # Windows (Linux: install `dolphin-emu-tool` on PATH)
├── psxpackager/
│   ├── psxpackager.exe         # Windows (+ Resources/ folder)
│   └── psxpackager             # Linux x64 CLI (requires dotnet-runtime-10.0)
├── nscb/
│   └── ztools/
│       ├── squirrel.exe        # Windows
│       ├── squirrel            # Linux standalone binary (auto-installed via Setup Wizard; or squirrel.py)
│       └── prod.keys           # User-supplied Switch keys (`prod.keys` or `keys.txt` — auto-synced)
├── 3ds/
│   ├── aes_keys.txt            # User-supplied 3DS keys (or boot9.bin)
│   ├── boot9.bin
│   └── seeddb.bin              # Optional: 9.6+ SeedCrypto eShop .cia -> .cci support
├── wiiu/
│   ├── zarchive[.exe]          # Windows (.exe) or Linux static binary (pre-installed in Docker)
│   └── cdecrypt[.exe]          # Optional: Windows (.exe) or Linux static binary
├── psvita/
│   ├── pkg2zip[.exe]           # Optional: Windows (.exe) or Linux static binary
│   ├── PSV_GAMES.tsv           # Optional: user-supplied Vita license/title DB
│   ├── PSV_DLCS.tsv
│   └── PSV_UPDATES.tsv
└── xdelta3/
    └── xdelta3[.exe]           # Optional: ROM Patcher .xdelta / .vcdiff support (Windows .exe or Linux binary)
```

Run `python main.py doctor` after placing tools to confirm Völundr detects everything cleanly.
