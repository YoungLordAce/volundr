# Docker, NAS, Unraid, Syncthing & ROMarr

Völundr ships a ready-to-run Docker image (`linux/amd64`) published automatically to **Docker Hub** (`revenance/volundr:latest`) and **GitHub Container Registry** (`ghcr.io/younglordace/volundr:latest`) — **zero `git clone`, zero compiling, a built-in Web UI on port `8080`, and all 9 external CLI tools pre-installed and SHA-256 verified**. *(Prefer pure headless CLI mode? Set `VOLUNDR_WEB_ENABLED=false`.)*

---

## Interactive Compose Builder

Pick your NAS/host platform, enter your folders, and copy or download a tailored `docker-compose.yml`, `docker run` command, or Unraid container cheat sheet.

<div id="volundr-compose-builder" class="vcb-wrap">
  <style>
    .vcb-wrap {
      border: 1px solid var(--md-default-fg-color--lightest, rgba(128,128,128,.25));
      border-radius: 10px;
      padding: 1.1rem 1.2rem;
      margin: 1rem 0 1.5rem 0;
      background: var(--md-code-bg-color, rgba(128,128,128,.06));
    }
    .vcb-presets {
      display: flex;
      flex-wrap: wrap;
      gap: 0.45rem;
      margin-bottom: 1rem;
      align-items: center;
    }
    .vcb-presets-label {
      font-weight: 600;
      font-size: 0.8rem;
      margin-right: 0.25rem;
      opacity: 0.85;
    }
    .vcb-btn {
      cursor: pointer;
      border: 1px solid var(--md-default-fg-color--lighter, rgba(128,128,128,.35));
      background: var(--md-default-bg-color, transparent);
      color: var(--md-default-fg-color, inherit);
      border-radius: 6px;
      padding: 0.32rem 0.72rem;
      font-size: 0.78rem;
      font-weight: 600;
      transition: background 0.15s, border-color 0.15s, color 0.15s;
    }
    .vcb-btn:hover {
      border-color: var(--md-accent-fg-color, #3b82f6);
    }
    .vcb-btn.active {
      background: var(--md-accent-fg-color, #3b82f6);
      border-color: var(--md-accent-fg-color, #3b82f6);
      color: #ffffff;
    }
    .vcb-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
      gap: 0.75rem 1rem;
      margin-bottom: 0.9rem;
    }
    .vcb-field {
      display: flex;
      flex-direction: column;
      gap: 0.22rem;
    }
    .vcb-field label {
      font-size: 0.74rem;
      font-weight: 600;
      opacity: 0.9;
    }
    .vcb-field input[type="text"],
    .vcb-field input[type="number"],
    .vcb-field select {
      padding: 0.42rem 0.58rem;
      border-radius: 6px;
      border: 1px solid var(--md-default-fg-color--lightest, rgba(128,128,128,.35));
      background: var(--md-default-bg-color, #1e222a);
      color: var(--md-default-fg-color, inherit);
      font-size: 0.8rem;
      font-family: var(--md-code-font-family, monospace);
    }
    .vcb-checks {
      display: flex;
      flex-wrap: wrap;
      gap: 0.65rem 1.2rem;
      margin: 0.5rem 0 1rem 0;
      font-size: 0.78rem;
    }
    .vcb-checks label {
      display: inline-flex;
      align-items: center;
      gap: 0.35rem;
      cursor: pointer;
    }
    .vcb-tabs {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 0.5rem;
      margin-bottom: 0.5rem;
    }
    .vcb-tab-group, .vcb-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 0.4rem;
    }
    .vcb-output {
      margin: 0;
      padding: 0.85rem 1rem;
      border-radius: 8px;
      border: 1px solid var(--md-default-fg-color--lightest, rgba(128,128,128,.25));
      background: var(--md-default-bg-color, #11151d);
      color: var(--md-default-fg-color, inherit);
      font-family: var(--md-code-font-family, monospace);
      font-size: 0.76rem;
      line-height: 1.48;
      overflow-x: auto;
      white-space: pre;
    }
    .vcb-hint {
      font-size: 0.73rem;
      opacity: 0.8;
      margin-top: 0.55rem;
    }
  </style>

  <div class="vcb-presets">
    <span class="vcb-presets-label">Host Preset:</span>
    <button type="button" class="vcb-btn active" data-preset="unraid">Unraid</button>
    <button type="button" class="vcb-btn" data-preset="linux">Linux / Portainer</button>
    <button type="button" class="vcb-btn" data-preset="synology">Synology DSM</button>
    <button type="button" class="vcb-btn" data-preset="truenas">TrueNAS Scale</button>
  </div>

  <div class="vcb-grid">
    <div class="vcb-field">
      <label for="vcb-registry">Image Registry</label>
      <select id="vcb-registry">
        <option value="revenance/volundr:latest" selected>Docker Hub (revenance/volundr:latest)</option>
        <option value="ghcr.io/younglordace/volundr:latest">GHCR (ghcr.io/younglordace/volundr:latest)</option>
      </select>
    </div>
    <div class="vcb-field">
      <label for="vcb-name">Container Name</label>
      <input id="vcb-name" type="text" value="volundr">
    </div>
    <div class="vcb-field">
      <label for="vcb-tz">Timezone (TZ)</label>
      <input id="vcb-tz" type="text" value="UTC" placeholder="e.g. America/New_York">
    </div>
    <div class="vcb-field">
      <label for="vcb-puid">PUID</label>
      <input id="vcb-puid" type="number" value="99" min="0">
    </div>
    <div class="vcb-field">
      <label for="vcb-pgid">PGID</label>
      <input id="vcb-pgid" type="number" value="100" min="0">
    </div>
    <div class="vcb-field">
      <label for="vcb-post">Post-Process Action</label>
      <select id="vcb-post">
        <option value="move" selected>move (keep originals in /processed)</option>
        <option value="delete">delete (remove originals after verified arrival)</option>
      </select>
    </div>
    <div class="vcb-field">
      <label for="vcb-port">Host Web UI Port → <code>:8080</code></label>
      <input id="vcb-port" type="number" value="8080" min="1" max="65535">
    </div>
    <div class="vcb-field">
      <label for="vcb-web-user">Optional Web UI Auth User</label>
      <input id="vcb-web-user" type="text" value="" placeholder="Leave blank for open LAN access">
    </div>
  </div>

  <div class="vcb-grid">
    <div class="vcb-field">
      <label for="vcb-config">Host Config Path → <code>/config</code></label>
      <input id="vcb-config" type="text" value="/mnt/user/appdata/volundr">
    </div>
    <div class="vcb-field">
      <label for="vcb-drop">Host Drop Path → <code>/drop</code></label>
      <input id="vcb-drop" type="text" value="/mnt/user/games/drop">
    </div>
    <div class="vcb-field">
      <label for="vcb-library">Host ROM Library Path → <code>/library</code></label>
      <input id="vcb-library" type="text" value="/mnt/user/games/library/roms">
    </div>
    <div class="vcb-field">
      <label for="vcb-processed">Host Processed Path → <code>/processed</code></label>
      <input id="vcb-processed" type="text" value="/mnt/user/games/processed">
    </div>
    <div class="vcb-field">
      <label for="vcb-quarantine">Host Quarantine Path → <code>/quarantine</code></label>
      <input id="vcb-quarantine" type="text" value="/mnt/user/games/quarantine">
    </div>
    <div class="vcb-field">
      <label for="vcb-staging">Optional Fast SSD Staging → <code>/staging</code></label>
      <input id="vcb-staging" type="text" value="/mnt/cache/volundr-staging">
    </div>
  </div>

  <div class="vcb-checks">
    <label><input id="vcb-web-enabled" type="checkbox" checked> Enable Web UI (port <code>8080</code>)</label>
    <label><input id="vcb-use-staging" type="checkbox" checked> Mount dedicated SSD/cache <code>/staging</code></label>
    <label><input id="vcb-psx-pbp" type="checkbox" checked> PS1 Multi-Disc → <code>.pbp</code></label>
    <label><input id="vcb-psp-chd" type="checkbox" checked> PSP → <code>.chd</code></label>
    <label><input id="vcb-cia-cci" type="checkbox" checked> 3DS Base <code>.cia</code> → <code>.cci</code></label>
    <label><input id="vcb-wiiu-wua" type="checkbox" checked> Wii U → <code>.wua</code></label>
    <label>
      Switch Merge:
      <select id="vcb-switch-fmt" style="padding:0.18rem 0.4rem;border-radius:4px;font-size:0.75rem;">
        <option value="xci" selected>xci</option>
        <option value="nsp">nsp</option>
      </select>
    </label>
  </div>

  <div class="vcb-tabs">
    <div class="vcb-tab-group">
      <button type="button" class="vcb-btn active" data-tab="compose">docker-compose.yml</button>
      <button type="button" class="vcb-btn" data-tab="run">docker run</button>
      <button type="button" class="vcb-btn" data-tab="unraid">Unraid Form Guide</button>
    </div>
    <div class="vcb-actions">
      <button type="button" class="vcb-btn" id="vcb-copy">Copy Output</button>
      <button type="button" class="vcb-btn" id="vcb-download">Download docker-compose.yml</button>
    </div>
  </div>

  <pre id="vcb-output" class="vcb-output"></pre>
  <div class="vcb-hint">
    Everything updates live in your browser (nothing is sent to a server). After starting, run <code>docker exec volundr volundr doctor</code> to verify all 9 tools and folder permissions.
  </div>
</div>

<script>
(function () {
  var root = document.getElementById("volundr-compose-builder");
  if (!root || root.dataset.vcbInit === "1") return;
  root.dataset.vcbInit = "1";

  var PRESETS = {
    unraid: {
      puid: "99", pgid: "100",
      config: "/mnt/user/appdata/volundr",
      drop: "/mnt/user/games/drop",
      library: "/mnt/user/games/library/roms",
      processed: "/mnt/user/games/processed",
      quarantine: "/mnt/user/games/quarantine",
      staging: "/mnt/cache/volundr-staging",
      useStaging: true
    },
    linux: {
      puid: "1000", pgid: "1000",
      config: "/srv/volundr/config",
      drop: "/srv/volundr/drop",
      library: "/mnt/nas/games/library/roms",
      processed: "/srv/volundr/processed",
      quarantine: "/srv/volundr/quarantine",
      staging: "/srv/volundr/staging",
      useStaging: false
    },
    synology: {
      puid: "1026", pgid: "100",
      config: "/volume1/docker/volundr/config",
      drop: "/volume1/games/drop",
      library: "/volume1/games/library/roms",
      processed: "/volume1/games/processed",
      quarantine: "/volume1/games/quarantine",
      staging: "/volume1/docker/volundr/staging",
      useStaging: false
    },
    truenas: {
      puid: "568", pgid: "568",
      config: "/mnt/tank/apps/volundr/config",
      drop: "/mnt/tank/games/drop",
      library: "/mnt/tank/games/library/roms",
      processed: "/mnt/tank/games/processed",
      quarantine: "/mnt/tank/games/quarantine",
      staging: "/mnt/tank/apps/volundr/staging",
      useStaging: false
    }
  };

  var activeTab = "compose";
  var el = function (id) { return document.getElementById(id); };

  function val(id, fallback) {
    var v = (el(id).value || "").trim();
    return v || fallback;
  }

  function state() {
    return {
      image: val("vcb-registry", "revenance/volundr:latest"),
      name: val("vcb-name", "volundr"),
      tz: val("vcb-tz", "UTC"),
      puid: val("vcb-puid", "1000"),
      pgid: val("vcb-pgid", "1000"),
      post: val("vcb-post", "move"),
      config: val("vcb-config", "/path/to/appdata/volundr"),
      drop: val("vcb-drop", "/path/to/games/drop"),
      library: val("vcb-library", "/path/to/games/library/roms"),
      processed: val("vcb-processed", "/path/to/games/processed"),
      quarantine: val("vcb-quarantine", "/path/to/games/quarantine"),
      staging: val("vcb-staging", "/path/to/cache/volundr-staging"),
      webEnabled: el("vcb-web-enabled").checked,
      webPort: val("vcb-port", "8080"),
      webUser: (el("vcb-web-user").value || "").trim(),
      useStaging: el("vcb-use-staging").checked,
      psxPbp: el("vcb-psx-pbp").checked,
      pspChd: el("vcb-psp-chd").checked,
      ciaCci: el("vcb-cia-cci").checked,
      wiiuWua: el("vcb-wiiu-wua").checked,
      switchFmt: val("vcb-switch-fmt", "xci")
    };
  }

  function buildEnvList(s) {
    var env = [
      ["PUID", s.puid],
      ["PGID", s.pgid],
      ["UMASK", "002"],
      ["TZ", s.tz]
    ];
    if (!s.webEnabled) {
      env.push(["VOLUNDR_WEB_ENABLED", "false"]);
    } else if (s.webUser) {
      env.push(["VOLUNDR_WEB_USER", s.webUser]);
      env.push(["VOLUNDR_WEB_PASS", "CHANGE_ME_STRONG_PASSWORD"]);
    }
    if (s.post !== "move") env.push(["VOLUNDR_POST_PROCESS_ACTION", s.post]);
    if (s.switchFmt !== "xci") env.push(["VOLUNDR_SWITCH_MERGE_FORMAT", s.switchFmt]);
    if (!s.psxPbp) env.push(["VOLUNDR_PSX_MULTIDISC_PBP", "false"]);
    if (!s.pspChd) env.push(["VOLUNDR_PSP_TO_CHD", "false"]);
    if (!s.ciaCci) env.push(["VOLUNDR_CIA_GAMES_TO_CCI", "false"]);
    if (!s.wiiuWua) env.push(["VOLUNDR_WIIU_TO_WUA", "false"]);
    return env;
  }

  function buildVolumes(s) {
    var vols = [
      [s.config, "/config"],
      [s.drop, "/drop"],
      [s.library, "/library"],
      [s.processed, "/processed"],
      [s.quarantine, "/quarantine"]
    ];
    if (s.useStaging) vols.push([s.staging, "/staging"]);
    return vols;
  }

  function renderCompose(s) {
    var env = buildEnvList(s);
    var vols = buildVolumes(s);
    var lines = [
      "services:",
      "  volundr:",
      "    image: " + s.image,
      "    container_name: " + s.name,
      "    restart: unless-stopped"
    ];
    if (s.webEnabled) {
      lines.push("    ports:");
      lines.push("      - \"" + s.webPort + ":8080\"");
    }
    lines.push("    environment:");
    env.forEach(function (kv) { lines.push("      - " + kv[0] + "=" + kv[1]); });
    lines.push("    volumes:");
    vols.forEach(function (vp) { lines.push("      - " + vp[0] + ":" + vp[1]); });
    return lines.join("\n") + "\n";
  }

  function renderRun(s) {
    var env = buildEnvList(s);
    var vols = buildVolumes(s);
    var lines = [
      "docker run -d \\",
      "  --name " + s.name + " \\",
      "  --restart unless-stopped \\"
    ];
    if (s.webEnabled) {
      lines.push("  -p " + s.webPort + ":8080 \\");
    }
    env.forEach(function (kv) { lines.push("  -e " + kv[0] + "=" + kv[1] + " \\"); });
    vols.forEach(function (vp) { lines.push("  -v \"" + vp[0] + ":" + vp[1] + "\" \\"); });
    lines.push("  " + s.image);
    return lines.join("\n") + "\n";
  }

  function renderUnraid(s) {
    var env = buildEnvList(s);
    var vols = buildVolumes(s);
    var lines = [
      "Unraid -> Docker -> Add Container",
      "==========================================",
      "Name:         " + s.name,
      "Repository:   " + s.image,
      "Network Type: bridge"
    ];
    if (s.webEnabled) {
      lines.push("WebUI:        http://[IP]:[PORT:8080]/");
      lines.push("");
      lines.push("Port Mapping (Add another Path, Port, Variable -> Config Type: Port):");
      lines.push("------------------------------------------");
      lines.push("  Container Port: 8080          | Host Port: " + s.webPort + " (TCP)");
    }
    lines.push("");
    lines.push("Path Mappings (Config Type: Path):");
    lines.push("------------------------------------------");
    vols.forEach(function (vp) {
      lines.push("  Container Path: " + vp[1].padEnd(13) + " | Host Path: " + vp[0]);
    });
    lines.push("");
    lines.push("Environment Variables (Config Type: Variable):");
    lines.push("------------------------------------------");
    env.forEach(function (kv) {
      lines.push("  Key: " + kv[0].padEnd(30) + " | Value: " + kv[1]);
    });
    lines.push("");
    lines.push("After clicking Apply, open WebUI (if enabled) or run:");
    lines.push("  docker exec " + s.name + " volundr doctor");
    return lines.join("\n") + "\n";
  }

  function render() {
    var s = state();
    el("vcb-staging").disabled = !s.useStaging;
    el("vcb-staging").style.opacity = s.useStaging ? "1" : "0.45";
    el("vcb-port").disabled = !s.webEnabled;
    el("vcb-port").style.opacity = s.webEnabled ? "1" : "0.45";
    el("vcb-web-user").disabled = !s.webEnabled;
    el("vcb-web-user").style.opacity = s.webEnabled ? "1" : "0.45";
    var text = activeTab === "compose" ? renderCompose(s)
             : activeTab === "run" ? renderRun(s)
             : renderUnraid(s);
    el("vcb-output").textContent = text;
  }

  root.querySelectorAll("[data-preset]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var p = PRESETS[btn.dataset.preset];
      if (!p) return;
      root.querySelectorAll("[data-preset]").forEach(function (b) { b.classList.remove("active"); });
      btn.classList.add("active");
      el("vcb-puid").value = p.puid;
      el("vcb-pgid").value = p.pgid;
      el("vcb-config").value = p.config;
      el("vcb-drop").value = p.drop;
      el("vcb-library").value = p.library;
      el("vcb-processed").value = p.processed;
      el("vcb-quarantine").value = p.quarantine;
      el("vcb-staging").value = p.staging;
      el("vcb-use-staging").checked = p.useStaging;
      render();
    });
  });

  root.querySelectorAll("[data-tab]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      activeTab = btn.dataset.tab;
      root.querySelectorAll("[data-tab]").forEach(function (b) { b.classList.remove("active"); });
      btn.classList.add("active");
      render();
    });
  });

  root.querySelectorAll("input, select").forEach(function (ctrl) {
    ctrl.addEventListener("input", render);
    ctrl.addEventListener("change", render);
  });

  el("vcb-copy").addEventListener("click", function () {
    var txt = el("vcb-output").textContent;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).then(function () {
        el("vcb-copy").textContent = "Copied!";
        setTimeout(function () { el("vcb-copy").textContent = "Copy Output"; }, 1600);
      });
    }
  });

  el("vcb-download").addEventListener("click", function () {
    var blob = new Blob([renderCompose(state())], { type: "text/yaml;charset=utf-8" });
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "docker-compose.yml";
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(a.href);
  });

  render();
})();
</script>

---

## Built-In Web UI (Port `8080`)

By default, the Docker container launches Völundr's built-in **Web UI** on port `8080` alongside Auto Forge, giving you browser access to all 5 desktop tabs from any PC, phone, or tablet on your LAN:

- **Forge & Activity:** Live status pill, Auto Forge / Pause / Forge Now controls, **browser drag-and-drop ROM uploads** (streaming atomically into `/drop`), Recent Activity table, and real-time color-coded SSE event log.
- **ROM Patcher:** Upload a base ROM or pick directly from your mounted `/library`, upload `.ips`/`.bps`/`.ups`/`.ppf`/`.xdelta` (or `.zip`/`.7z`/`.rar`) patches with live CRC32 inspection, and forge straight to your library.
- **Mod Sync:** Scan owned Switch & 3DS games and sync curated GitHub mod packs into `<library_root>/<system>/_mods/`.
- **Tools & Keys:** Live 4-console key checklist, drag-and-drop browser upload for `prod.keys`, `boot9.bin`, `aes_keys.txt`, `seeddb.bin`, and `PSV_*.tsv` (saved persistently to `/config/tools/`), plus the full Doctor diagnostics table.
- **Settings:** Edit core paths and all Advanced Settings cleanly in `/config/config.toml` — any option controlled by a `VOLUNDR_*` environment variable is clearly badged as `[ENV: ...]` so there are no surprises.

> **Security Note:** By default the Web UI opens without a login prompt for trusted home LANs. Set **both** `VOLUNDR_WEB_USER` and `VOLUNDR_WEB_PASS` to enable HTTP Basic Auth, and avoid exposing port `8080` directly to the public internet without a reverse proxy + authentication.
>
> **Prefer pure headless CLI mode?** Set `VOLUNDR_WEB_ENABLED=false` (and omit the port mapping) to run only `volundr watch` with zero web server running.

---

## Container Volume Mounts

On first startup, Völundr automatically creates `/config/config.toml` from `config.docker.example.toml` if none exists yet, and creates `/config/tools/` subfolders for optional user-supplied console keys.

| Container Path | Purpose | Required? |
| :--- | :--- | :--- |
| `/config` | Persistent `config.toml`, optional console keys under `/config/tools/`, and `.cache/` | **Yes** |
| `/drop` | Watched intake folder (`watch_dir`) — drop ROMs, archives, or keys here | **Yes** |
| `/library` | Destination ROM library (`library_root` — `psx/`, `switch/`, `gc/`, `3ds/`, etc.) | **Yes** |
| `/processed` | Originals moved here after verified arrival (`post_process_action = "move"`) | Recommended |
| `/quarantine` | Unidentified or encrypted items needing attention | Recommended |
| `/staging` | Temporary extraction & compression workspace — great on an SSD/NVMe cache pool | Optional |

---

## Pre-Installed Tools (All 9 Ready Out of the Box)

The published image is built on pinned **Fedora 42** paired with SHA-256 verified prebuilt Linux `x64` binaries from [`YoungLordAce/volundr-tools`](https://github.com/YoungLordAce/volundr-tools):

- **Distro packages (weak deps disabled):** `python3`, `chdman` (`mame-tools`), headless `dolphin-tool` (`dolphin-emu-tool`), `dotnet-runtime-10.0`
- **SHA-256 verified from `volundr-tools`:** `7zz` (with RAR/RAR5), `psxpackager`, standalone `squirrel` (NSC_Builder), static `zarchive`, static `cdecrypt`, static `pkg2zip`, static `xdelta3`

### Adding Optional Console Keys in Docker
Völundr never bundles copyrighted keys or license databases. To enable Switch merging, 3DS decryption / `.cia` → `.cci`, or PS Vita `.pkg` licensing, either:
1. **Drop them straight into `/drop/`** (even inside a `.zip`) — Völundr detects and installs them into `/config/tools/` automatically!
2. Or place them manually inside your mounted `/config` folder:
   - **Switch:** `/config/tools/nscb/ztools/prod.keys` *(auto-synced to `keys.txt`)*
   - **3DS:** `/config/tools/3ds/aes_keys.txt` or `boot9.bin` *(+ optional `seeddb.bin`)*
   - **PS Vita:** `/config/tools/psvita/PSV_GAMES.tsv`, `PSV_UPDATES.tsv`, `PSV_DLCS.tsv`

---

## Everyday CLI Commands Inside Docker

The image includes a `volundr` wrapper on `PATH` that automatically uses `/config/config.toml`:

```bash
docker exec volundr volundr doctor                  # Check tools, keys, disk space & /library write access
docker exec volundr volundr scan --dry-run          # Preview everything currently sitting in /drop
docker exec volundr volundr inspect /drop/game.zip  # Test binary identification on one file
docker exec volundr volundr sync-mods --system switch --dry-run
docker logs -f volundr                              # Follow live Auto Forge logs
```

---

## Environment Variables (`PUID`/`PGID` & `VOLUNDR_*` Overrides)

You can configure Völundr by editing `/config/config.toml` **or** declaratively via environment variables in Compose / Unraid. Any non-empty `VOLUNDR_*` variable overrides the matching setting in `config.toml` at runtime (and appears in `volundr doctor`).

### Container Runtime Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PUID` | `1000` | Linux UID owning forged files (`99` on Unraid, `1026` on Synology, `568` on TrueNAS) |
| `PGID` | `1000` | Linux GID owning forged files (`100` on Unraid/Synology, `568` on TrueNAS) |
| `UMASK` | `002` | File creation mask (keeps group-writable SMB/Syncthing permissions) |
| `TZ` | `UTC` | Timezone for log timestamps (e.g. `America/New_York`, `Europe/London`) |
| `VOLUNDR_CONFIG` | `/config/config.toml` | Path to the active TOML configuration file |
| `VOLUNDR_WEB_ENABLED` | `true` | Serve the built-in Web UI (`false` runs pure headless CLI `watch` mode) |
| `VOLUNDR_PORT` | `8080` | Internal HTTP port for the Web UI |
| `VOLUNDR_AUTO_WATCH` | `true` | Automatically start Auto Forge when the Web UI boots |
| `VOLUNDR_WEB_USER` | *(unset)* | Optional HTTP Basic Auth username (requires `VOLUNDR_WEB_PASS`) |
| `VOLUNDR_WEB_PASS` | *(unset)* | Optional HTTP Basic Auth password (requires `VOLUNDR_WEB_USER`) |

### Pipeline & Conversion Overrides

| Variable | Config Key | Default |
| :--- | :--- | :--- |
| `VOLUNDR_POST_PROCESS_ACTION` | `general.post_process_action` | `move` (`move` or `delete`) |
| `VOLUNDR_STABILITY_POLL_SECONDS` | `general.stability_poll_seconds` | `2.0` |
| `VOLUNDR_STABILITY_CHECKS_REQUIRED` | `general.stability_checks_required` | `3` |
| `VOLUNDR_MIN_FREE_STAGING_GB` | `general.min_free_staging_gb` | `5.0` |
| `VOLUNDR_AUTO_REGISTER_BUILTIN_SYSTEMS` | `general.auto_register_builtin_systems` | `true` |
| `VOLUNDR_WATCH_DIR` | `paths.watch_dir` | `/drop` |
| `VOLUNDR_STAGING_DIR` | `paths.staging_dir` | `/staging` |
| `VOLUNDR_PROCESSED_DIR` | `paths.processed_dir` | `/processed` |
| `VOLUNDR_QUARANTINE_DIR` | `paths.quarantine_dir` | `/quarantine` |
| `VOLUNDR_LIBRARY_ROOT` | `paths.linux.library_root` | `/library` |
| `VOLUNDR_PSX_MULTIDISC_PBP` | `conversion.psx_multidisc_pbp` | `true` |
| `VOLUNDR_PSX_PBP_COMPRESSION_LEVEL` | `conversion.psx_pbp_compression_level` | `5` (`0`–`9`) |
| `VOLUNDR_PSP_TO_CHD` | `conversion.psp_to_chd` | `true` |
| `VOLUNDR_PSP_HUNK_SIZE` | `conversion.psp_hunk_size` | `2048` |
| `VOLUNDR_RVZ_BLOCK_SIZE` | `conversion.rvz_block_size` | `131072` |
| `VOLUNDR_RVZ_COMPRESSION` | `conversion.rvz_compression` | `zstd` |
| `VOLUNDR_RVZ_COMPRESSION_LEVEL` | `conversion.rvz_compression_level` | `5` |
| `VOLUNDR_SWITCH_MERGE_FORMAT` | `conversion.switch_merge_format` | `xci` (`xci` or `nsp`) |
| `VOLUNDR_DECOMPRESS_NSZ` | `conversion.decompress_nsz` | `true` |
| `VOLUNDR_RENAME_3DS_TO_CCI` | `conversion.rename_3ds_to_cci` | `true` |
| `VOLUNDR_CIA_GAMES_TO_CCI` | `conversion.cia_games_to_cci` | `true` |
| `VOLUNDR_CIA_SUBDIR` | `conversion.cia_subdir` | `_cia_install` |
| `VOLUNDR_GENERATE_M3U` | `conversion.generate_m3u` | `true` |
| `VOLUNDR_MULTIDISC_SUBDIR` | `conversion.multidisc_subdir` | `_discs` |
| `VOLUNDR_WIIU_TO_WUA` | `conversion.wiiu_to_wua` | `true` |
| `VOLUNDR_VITA_REPACK_ZIP` | `conversion.vita_repack_zip` | `true` |
| `VOLUNDR_VITA_ADDONS_SUBDIR` | `conversion.vita_addons_subdir` | `_updates_dlc` |
| `VOLUNDR_DEINTERLEAVE_SMD` | `conversion.deinterleave_smd` | `true` |
| `VOLUNDR_STRIP_PCE_HEADER` | `conversion.strip_pce_header` | `false` |

---

## Syncthing & Samba-Safe Atomic Transfers

Völundr is built to coexist safely with Syncthing and Samba (SMB) shares syncing directly to handhelds:

1. All extractions and conversions happen locally inside lock-protected `/staging/job_<id>/` directories.
2. Finished files stream to `~syncthing~<filename>.tmp` at the destination (ignored by Syncthing so partial transfers are never synced, and avoiding leading-dot filenames that trigger Windows/Samba `Hidden` attributes).
3. Final byte sizes are verified before revealing the file atomically via `os.replace()`.
4. Non-PS1 multi-disc sets store raw discs in `_discs/` and expose a single POSIX `/` `.m3u` playlist at the system root; 3DS `.cia` packages route to `_cia_install/`; PS Vita add-ons route to `_updates_dlc/`.

---

## ROMarr Two-Library Integration

Völundr watches both top-level drops and 1-level platform bucket subdirectories (`/drop/<platform>/<file>`) created by ROMarr's `Folder` library:

1. Set ROMarr's default intake library to your Völundr `/drop` host folder (e.g., `/mnt/user/games/drop`).
2. Add your destination ROM library (`/mnt/user/games/library/roms`) as a second catalog library so ROMarr continues tracking forged `.chd`/`.rvz`/`.pbp`/`.xci`/`.cci`/`.wua`/`.zip` files after Völundr processes `/drop`.

---

<details>
<summary><strong>Advanced: Building the Image Locally from Source</strong></summary>

If you prefer building the Docker image yourself instead of pulling from Docker Hub or GHCR:

```bash
git clone https://github.com/YoungLordAce/volundr.git
cd volundr
docker build -t volundr:local .
```

The build fetches all 7 prebuilt Linux x64 tools from `volundr-tools` (no local C++ compilation) and completes in under a minute.

</details>
