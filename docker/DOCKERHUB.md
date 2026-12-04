# Völundr — Automatic ROM Forge

**Drop raw ROM archives in → forge clean, compressed, emulator-ready games sorted into your library automatically.**

Völundr uses a binary-first 4-tier identification engine across **49 built-in consoles**, converts games into their optimal emulator format (`.chd`, `.pbp`, `.rvz`, `.xci`, `.cci`, `.wua`, Vita3K `.zip`, linear `.md`), and writes everything to your NAS using Syncthing-safe atomic transfers.

- **Full Documentation & Interactive Compose Builder:** [younglordace.github.io/volundr/docker-nas/](https://younglordace.github.io/volundr/docker-nas/)
- **Source Code & Releases:** [github.com/YoungLordAce/volundr](https://github.com/YoungLordAce/volundr)
- **License:** GNU GPLv3

---

## Pre-Installed Tools (Ready Out of the Box)

All 9 external Linux CLI tools come pre-installed and SHA-256 verified inside this image — zero manual tool setup required:
`7zz` (with RAR/RAR5), `chdman`, `psxpackager`, `dolphin-tool`, `squirrel` (NSC_Builder), `zarchive`, `cdecrypt`, `pkg2zip`, and `xdelta3`.

> **Disclaimer:** Völundr **never** includes copyrighted ROMs, BIOS files, console decryption keys, or license databases. For Switch, encrypted 3DS, or PS Vita `.pkg` support, drop your own legally dumped keys (`prod.keys`, `aes_keys.txt`/`boot9.bin`/`seeddb.bin`, `PSV_*.tsv`) directly into `/drop` (or place them inside `/config/tools/`).

---

## Quick Start (`docker-compose.yml`)

```yaml
services:
  volundr:
    image: revenance/volundr:latest
    container_name: volundr
    restart: unless-stopped
    environment:
      - PUID=1000        # Unraid: 99
      - PGID=1000        # Unraid: 100
      - UMASK=002
      - TZ=UTC
    volumes:
      - /path/to/appdata/volundr:/config
      - /path/to/games/drop:/drop
      - /path/to/games/library/roms:/library
      - /path/to/games/processed:/processed
      - /path/to/games/quarantine:/quarantine
      # Optional fast SSD/NVMe cache for temporary disc conversions:
      # - /path/to/cache/volundr-staging:/staging
```

Start the stack and verify everything with `volundr doctor`:

```bash
docker compose up -d
docker exec volundr volundr doctor
docker logs -f volundr
```

---

## Container Paths

| Container Path | Purpose |
| :--- | :--- |
| `/config` | Persistent `config.toml` (auto-created on first boot) & `/config/tools/` for optional console keys |
| `/drop` | Watched intake folder (supports top-level drops and ROMarr `<platform>/` subfolders) |
| `/library` | Destination ROM library (`psx/`, `switch/`, `gc/`, `3ds/`, etc.) |
| `/processed` | Originals moved here after verified arrival (`post_process_action = "move"`) |
| `/quarantine` | Unidentified or encrypted items needing attention |
| `/staging` | *(Optional)* Temporary extraction & compression workspace (great on SSD/NVMe cache) |

---

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PUID` / `PGID` | `1000` / `1000` | File ownership UID/GID (Unraid: `99` / `100`) |
| `UMASK` | `002` | File creation mask |
| `TZ` | `UTC` | Container timezone for logs |
| `VOLUNDR_POST_PROCESS_ACTION` | `move` | `move` originals to `/processed` or `delete` after verified arrival |
| `VOLUNDR_SWITCH_MERGE_FORMAT` | `xci` | Switch merged output format (`xci` or `nsp`) |
| `VOLUNDR_PSX_MULTIDISC_PBP` | `true` | Merge multi-disc PS1 sets into a single `.pbp` |
| `VOLUNDR_PSP_TO_CHD` | `true` | Compress PSP `.iso`/`.cso` to `.chd` |
| `VOLUNDR_CIA_GAMES_TO_CCI` | `true` | Convert 3DS base game `.cia` to decrypted `.cci` |
| `VOLUNDR_WIIU_TO_WUA` | `true` | Pack Wii U games into `.wua` |

All `[general]` and `[conversion]` settings can also be edited directly in `/config/config.toml` or overridden via `VOLUNDR_*` env vars — see the **[Full Docker & NAS Guide](https://younglordace.github.io/volundr/docker-nas/)** and **[Interactive Compose Builder](https://younglordace.github.io/volundr/docker-nas/#interactive-compose-builder)**.
