# External Tools & Keys (`tools/`)

Everything inside `tools/` except this file is ignored by `.gitignore` — no third-party binaries, decryption keys, or license databases are tracked in Git.

Run `python setup_volundr.py` (or the GUI **Setup Wizard**) to automatically download and install CLI tools into `./tools/` (backed by the SHA-256 verified [`YoungLordAce/volundr-tools`](https://github.com/YoungLordAce/volundr-tools) prebuilt mirror for Linux and fallback on Windows). See the **[External Tools Table in `README.md`](../README.md)** for official download links and **[`docs/tools-and-keys.md`](../docs/tools-and-keys.md)** for full details.

## Expected Directory Layout

Only populate the folders for the consoles you actually ingest (tools already on your system `PATH` do not need to be copied here):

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
    └── xdelta3[.exe]           # Optional: ROM Patcher .xdelta / .vcdiff support
```

Run `python main.py doctor` after placing tools to confirm Völundr detects everything cleanly.
