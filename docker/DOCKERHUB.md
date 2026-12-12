# Völundr — Automatic ROM Forge

**Drop raw ROM archives in → forge clean, compressed, emulator-ready games sorted into your library automatically.**

Völundr uses a binary-first 4-tier identification engine across **49 built-in consoles**, converts games into their optimal emulator format (`.chd`, `.pbp`, `.rvz`, `.xci`, `.cci`, `.wua`, Vita3K `.zip`, linear `.md`), and writes everything to your NAS using Syncthing-safe atomic transfers. Includes a **built-in Web UI on port `8787`** (Forge & Activity with drag-and-drop upload, ROM Patcher, Mod Sync, Tools & Keys uploader, Settings) while keeping the headless CLI 100% functional.

- **Full Documentation & Interactive Compose Builder:** [younglordace.github.io/volundr/docker-nas/](https://younglordace.github.io/volundr/docker-nas/)
- **Source Code & Releases:** [github.com/YoungLordAce/volundr](https://github.com/YoungLordAce/volundr)
- **License:** GNU GPLv3

---

## Pre-Installed Tools (Ready Out of the Box)

All 9 external Linux CLI tools come pre-installed and SHA-256 verified inside this image — zero manual tool setup required:
`7zz` (with RAR/RAR5), `chdman`, `psxpackager`, `dolphin-tool`, `squirrel` (NSC_Builder), `zarchive`, `cdecrypt`, `pkg2zip`, and `xdelta3`.

> **Disclaimer:** Völundr **never** includes copyrighted ROMs, BIOS files, console decryption keys, or license databases. For Switch, encrypted 3DS, or PS Vita `.pkg` support, upload your own legally dumped keys in the Web UI (**Tools & Keys**), drop them into `/drop`, or place them in `/config/tools/`.

---

## Quick Start (`docker-compose.yml`)

```yaml
services:
  volundr:
    image: revenance/volundr:latest
    container_name: volundr
    restart: unless-stopped
    ports:
      - "8787:8787"      # Web UI (set VOLUNDR_WEB_ENABLED=false for headless CLI-only)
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

Start the stack and open **`http://<your-server-ip>:8787`**:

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
| `/staging` | *(Optional, recommended on SSD/NVMe)* Temporary extraction & compression workspace. If left unmounted, Völundr automatically redirects staging & `TMPDIR` to a host-mounted volume (`.volundr_staging`) so `docker.img` is never filled. |

---

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PUID` / `PGID` | `1000` / `1000` | File ownership UID/GID (Unraid: `99` / `100`) |
| `UMASK` | `002` | File creation mask |
| `TZ` | `UTC` | Container timezone for logs |
| `VOLUNDR_WEB_ENABLED` | `true` | Serve the built-in Web UI (`false` runs pure headless CLI `watch` mode) |
| `VOLUNDR_PORT` | `8787` | Internal HTTP port for the Web UI |
| `VOLUNDR_AUTO_WATCH` | `true` | Automatically start Auto Forge on container boot |
| `VOLUNDR_WEB_USER` / `VOLUNDR_WEB_PASS` | *(unset)* | Set both to enable HTTP Basic Auth on the Web UI |
| `VOLUNDR_POST_PROCESS_ACTION` | `move` | `move` originals to `/processed` or `delete` after verified arrival |
| `VOLUNDR_SWITCH_MERGE_FORMAT` | `xci` | Switch merged output format (`xci` or `nsp`) |

All `[general]` and `[conversion]` settings can also be edited in the **Web UI → Settings**, edited in `/config/config.toml`, or overridden via `VOLUNDR_*` env vars — see the **[Full Docker & NAS Guide](https://younglordace.github.io/volundr/docker-nas/)** and **[Interactive Compose Builder](https://younglordace.github.io/volundr/docker-nas/#interactive-compose-builder)**.
