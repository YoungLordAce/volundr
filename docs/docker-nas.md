# Docker, NAS, Unraid, Syncthing & ROMarr

Völundr ships a ready-to-run Docker image (`linux/amd64`) published automatically to **Docker Hub** (`revenance/volundr:latest`) and **GitHub Container Registry** (`ghcr.io/younglordace/volundr:latest`) — **zero `git clone`, zero compiling, a built-in Web UI on port `8787`, and all 9 external CLI tools pre-installed and SHA-256 verified**. *(Prefer pure headless CLI mode? Set `VOLUNDR_WEB_ENABLED=false`.)*

---

## Interactive Compose Builder

Pick your host platform and enter your folders — everything else (console formats, keys, compression) can be adjusted right inside the Web UI.

<div id="volundr-compose-builder" class="vcb-card">
  <style>
    .vcb-card {
      border: 1px solid var(--md-default-fg-color--lightest, rgba(128,128,128,.22));
      border-radius: 10px;
      margin: 0.9rem 0 1.4rem 0;
      background: var(--md-code-bg-color, rgba(128,128,128,.05));
      overflow: hidden;
    }
    .vcb-head {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 0.5rem;
      padding: 0.65rem 0.9rem;
      border-bottom: 1px solid var(--md-default-fg-color--lightest, rgba(128,128,128,.18));
    }
    .vcb-seg {
      display: inline-flex;
      background: var(--md-default-bg-color, rgba(0,0,0,.2));
      border: 1px solid var(--md-default-fg-color--lightest, rgba(128,128,128,.25));
      border-radius: 7px;
      padding: 2px;
      gap: 2px;
    }
    .vcb-seg button {
      cursor: pointer;
      border: none;
      background: transparent;
      color: var(--md-default-fg-color--light, inherit);
      border-radius: 5px;
      padding: 0.28rem 0.62rem;
      font-size: 0.74rem;
      font-weight: 600;
      transition: background 0.14s, color 0.14s;
      white-space: nowrap;
    }
    .vcb-seg button:hover {
      color: var(--md-default-fg-color, inherit);
    }
    .vcb-seg button.active {
      background: var(--md-accent-fg-color, #3b82f6);
      color: #ffffff;
    }
    .vcb-url-pill {
      font-family: var(--md-code-font-family, monospace);
      font-size: 0.72rem;
      padding: 0.22rem 0.55rem;
      border-radius: 999px;
      border: 1px solid var(--md-default-fg-color--lightest, rgba(128,128,128,.25));
      opacity: 0.85;
    }
    .vcb-body {
      padding: 0.8rem 0.9rem 0.75rem 0.9rem;
    }
    .vcb-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 0.6rem 0.85rem;
    }
    .vcb-grid-3 {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 0.55rem 0.75rem;
    }
    @media (max-width: 620px) {
      .vcb-grid, .vcb-grid-3 { grid-template-columns: 1fr; }
    }
    .vcb-field {
      display: flex;
      flex-direction: column;
      gap: 0.2rem;
      min-width: 0;
    }
    .vcb-field label {
      font-size: 0.72rem;
      font-weight: 600;
      opacity: 0.88;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 0.4rem;
    }
    .vcb-mount {
      font-family: var(--md-code-font-family, monospace);
      font-size: 0.68rem;
      opacity: 0.65;
      font-weight: 500;
    }
    .vcb-field input,
    .vcb-field select {
      width: 100%;
      padding: 0.38rem 0.55rem;
      border-radius: 6px;
      border: 1px solid var(--md-default-fg-color--lightest, rgba(128,128,128,.3));
      background: var(--md-default-bg-color, #181c24);
      color: var(--md-default-fg-color, inherit);
      font-size: 0.78rem;
      font-family: var(--md-code-font-family, monospace);
      outline: none;
      box-sizing: border-box;
    }
    .vcb-field input:focus,
    .vcb-field select:focus {
      border-color: var(--md-accent-fg-color, #3b82f6);
    }
    .vcb-adv {
      margin-top: 0.7rem;
      border-top: 1px dashed var(--md-default-fg-color--lightest, rgba(128,128,128,.22));
      padding-top: 0.55rem;
    }
    .vcb-adv > summary {
      cursor: pointer;
      font-size: 0.74rem;
      font-weight: 600;
      opacity: 0.8;
      user-select: none;
      list-style: none;
      display: inline-flex;
      align-items: center;
      gap: 0.35rem;
    }
    .vcb-adv > summary::-webkit-details-marker { display: none; }
    .vcb-adv > summary::before {
      content: "▸";
      display: inline-block;
      transition: transform 0.15s;
    }
    .vcb-adv[open] > summary::before { transform: rotate(90deg); }
    .vcb-adv-inner {
      margin-top: 0.65rem;
      display: flex;
      flex-direction: column;
      gap: 0.6rem;
    }
    .vcb-code-wrap {
      border-top: 1px solid var(--md-default-fg-color--lightest, rgba(128,128,128,.2));
      background: var(--md-default-bg-color, #11151d);
    }
    .vcb-code-bar {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 0.45rem;
      padding: 0.42rem 0.75rem;
      border-bottom: 1px solid var(--md-default-fg-color--lightest, rgba(128,128,128,.16));
      background: var(--md-code-bg-color, rgba(128,128,128,.04));
    }
    .vcb-code-tabs {
      display: inline-flex;
      gap: 0.25rem;
    }
    .vcb-tab-btn {
      cursor: pointer;
      border: none;
      background: transparent;
      color: var(--md-default-fg-color--light, inherit);
      padding: 0.24rem 0.55rem;
      border-radius: 5px;
      font-size: 0.73rem;
      font-weight: 600;
    }
    .vcb-tab-btn.active {
      background: var(--md-accent-fg-color, #3b82f6);
      color: #ffffff;
    }
    .vcb-code-actions {
      display: inline-flex;
      gap: 0.35rem;
    }
    .vcb-act-btn {
      cursor: pointer;
      border: 1px solid var(--md-default-fg-color--lightest, rgba(128,128,128,.3));
      background: var(--md-default-bg-color, transparent);
      color: var(--md-default-fg-color, inherit);
      border-radius: 5px;
      padding: 0.22rem 0.55rem;
      font-size: 0.72rem;
      font-weight: 600;
    }
    .vcb-act-btn:hover {
      border-color: var(--md-accent-fg-color, #3b82f6);
    }
    .vcb-output {
      margin: 0 !important;
      padding: 0.75rem 0.9rem !important;
      background: transparent !important;
      border: none !important;
      font-family: var(--md-code-font-family, monospace);
      font-size: 0.75rem;
      line-height: 1.46;
      overflow-x: auto;
      white-space: pre;
    }
  </style>

  <div class="vcb-head">
    <div class="vcb-seg" role="group" aria-label="Host Preset">
      <button type="button" class="active" data-preset="docker">Docker</button>
      <button type="button" data-preset="unraid">Unraid</button>
      <button type="button" data-preset="synology">Synology</button>
      <button type="button" data-preset="truenas">TrueNAS</button>
    </div>
    <span id="vcb-url-pill" class="vcb-url-pill">Web UI → http://&lt;host&gt;:8787</span>
  </div>

  <div class="vcb-body">
    <div class="vcb-grid">
      <div class="vcb-field">
        <label for="vcb-config">Config / Appdata <span class="vcb-mount">→ /config</span></label>
        <input id="vcb-config" type="text" value="./volundr/config">
      </div>
      <div class="vcb-field">
        <label for="vcb-drop">Drop / Intake Folder <span class="vcb-mount">→ /drop</span></label>
        <input id="vcb-drop" type="text" value="./games/drop">
      </div>
      <div class="vcb-field">
        <label for="vcb-library">ROM Library <span class="vcb-mount">→ /library</span></label>
        <input id="vcb-library" type="text" value="./games/roms">
      </div>
      <div class="vcb-field">
        <label for="vcb-port">Web UI Port <span class="vcb-mount">→ :8787</span></label>
        <input id="vcb-port" type="number" value="8787" min="1" max="65535">
      </div>
    </div>

    <details class="vcb-adv">
      <summary>Advanced options (PUID/PGID, TZ, Auth, SSD Staging, Registry, Headless CLI)</summary>
      <div class="vcb-adv-inner">
        <div class="vcb-grid-3">
          <div class="vcb-field">
            <label for="vcb-puid">PUID</label>
            <input id="vcb-puid" type="number" value="1000" min="0">
          </div>
          <div class="vcb-field">
            <label for="vcb-pgid">PGID</label>
            <input id="vcb-pgid" type="number" value="1000" min="0">
          </div>
          <div class="vcb-field">
            <label for="vcb-tz">Timezone (TZ)</label>
            <input id="vcb-tz" type="text" value="UTC">
          </div>
        </div>
        <div class="vcb-grid-3">
          <div class="vcb-field">
            <label for="vcb-mode">Interface Mode</label>
            <select id="vcb-mode">
              <option value="web" selected>Web UI + Auto Forge</option>
              <option value="headless">Headless CLI Only</option>
            </select>
          </div>
          <div class="vcb-field">
            <label for="vcb-post">Originals After Forge</label>
            <select id="vcb-post">
              <option value="move" selected>Move → /processed</option>
              <option value="delete">Delete</option>
            </select>
          </div>
          <div class="vcb-field">
            <label for="vcb-registry">Image Registry</label>
            <select id="vcb-registry">
              <option value="revenance/volundr:latest" selected>Docker Hub</option>
              <option value="ghcr.io/younglordace/volundr:latest">GHCR</option>
            </select>
          </div>
        </div>
        <div class="vcb-grid-3">
          <div class="vcb-field">
            <label for="vcb-web-user">Basic Auth User (optional)</label>
            <input id="vcb-web-user" type="text" value="" placeholder="blank = open LAN">
          </div>
          <div class="vcb-field">
            <label for="vcb-staging">SSD Staging (optional) <span class="vcb-mount">→ /staging</span></label>
            <input id="vcb-staging" type="text" value="" placeholder="blank = container disk">
          </div>
          <div class="vcb-field">
            <label for="vcb-name">Container Name</label>
            <input id="vcb-name" type="text" value="volundr">
          </div>
        </div>
        <div class="vcb-grid">
          <div class="vcb-field">
            <label for="vcb-processed">Custom Processed Path <span class="vcb-mount">→ /processed</span></label>
            <input id="vcb-processed" type="text" value="" placeholder="auto: sibling of Drop folder">
          </div>
          <div class="vcb-field">
            <label for="vcb-quarantine">Custom Quarantine Path <span class="vcb-mount">→ /quarantine</span></label>
            <input id="vcb-quarantine" type="text" value="" placeholder="auto: sibling of Drop folder">
          </div>
        </div>
      </div>
    </details>
  </div>

  <div class="vcb-code-wrap">
    <div class="vcb-code-bar">
      <div class="vcb-code-tabs">
        <button type="button" class="vcb-tab-btn active" data-tab="compose">docker-compose.yml</button>
        <button type="button" class="vcb-tab-btn" data-tab="run">docker run</button>
        <button type="button" class="vcb-tab-btn" data-tab="unraid">Unraid</button>
      </div>
      <div class="vcb-code-actions">
        <button type="button" class="vcb-act-btn" id="vcb-copy">Copy</button>
        <button type="button" class="vcb-act-btn" id="vcb-download">Download .yml</button>
      </div>
    </div>
    <pre id="vcb-output" class="vcb-output"></pre>
  </div>
</div>

<script>
(function () {
  var root = document.getElementById("volundr-compose-builder");
  if (!root || root.dataset.vcbInit === "1") return;
  root.dataset.vcbInit = "1";

  var PRESETS = {
    docker: {
      puid: "1000", pgid: "1000",
      config: "./volundr/config",
      drop: "./games/drop",
      library: "./games/roms",
      staging: ""
    },
    unraid: {
      puid: "99", pgid: "100",
      config: "/mnt/user/appdata/volundr",
      drop: "/mnt/user/games/drop",
      library: "/mnt/user/games/roms",
      staging: "/mnt/cache/volundr-staging"
    },
    synology: {
      puid: "1026", pgid: "100",
      config: "/volume1/docker/volundr/config",
      drop: "/volume1/games/drop",
      library: "/volume1/games/roms",
      staging: ""
    },
    truenas: {
      puid: "568", pgid: "568",
      config: "/mnt/tank/apps/volundr/config",
      drop: "/mnt/tank/games/drop",
      library: "/mnt/tank/games/roms",
      staging: ""
    }
  };

  var activeTab = "compose";
  var el = function (id) { return document.getElementById(id); };

  try {
    var detectedTz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (detectedTz) el("vcb-tz").value = detectedTz;
  } catch (_) {}

  function val(id, fallback) {
    var v = (el(id).value || "").trim();
    return v || fallback;
  }

  function siblingPath(dropPath, leaf) {
    var clean = dropPath.replace(/[\\/]+$/, "");
    var idx = clean.lastIndexOf("/");
    if (idx <= 0) return "./" + leaf;
    return clean.slice(0, idx) + "/" + leaf;
  }

  function state() {
    var drop = val("vcb-drop", "./games/drop");
    var webEnabled = el("vcb-mode").value !== "headless";
    return {
      image: val("vcb-registry", "revenance/volundr:latest"),
      name: val("vcb-name", "volundr"),
      tz: val("vcb-tz", "UTC"),
      puid: val("vcb-puid", "1000"),
      pgid: val("vcb-pgid", "1000"),
      post: val("vcb-post", "move"),
      config: val("vcb-config", "./volundr/config"),
      drop: drop,
      library: val("vcb-library", "./games/roms"),
      processed: (el("vcb-processed").value || "").trim() || siblingPath(drop, "processed"),
      quarantine: (el("vcb-quarantine").value || "").trim() || siblingPath(drop, "quarantine"),
      staging: (el("vcb-staging").value || "").trim(),
      webEnabled: webEnabled,
      webPort: val("vcb-port", "8787"),
      webUser: (el("vcb-web-user").value || "").trim()
    };
  }

  function buildEnvList(s) {
    var env = [
      ["PUID", s.puid],
      ["PGID", s.pgid],
      ["TZ", s.tz]
    ];
    if (!s.webEnabled) {
      env.push(["VOLUNDR_WEB_ENABLED", "false"]);
    } else if (s.webUser) {
      env.push(["VOLUNDR_WEB_USER", s.webUser]);
      env.push(["VOLUNDR_WEB_PASS", "CHANGE_ME"]);
    }
    if (s.post !== "move") env.push(["VOLUNDR_POST_PROCESS_ACTION", s.post]);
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
    if (s.staging) vols.push([s.staging, "/staging"]);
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
      lines.push("      - \"" + s.webPort + ":8787\"");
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
    if (s.webEnabled) lines.push("  -p " + s.webPort + ":8787 \\");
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
      "Repository: " + s.image,
      "Name:       " + s.name
    ];
    if (s.webEnabled) {
      lines.push("WebUI:      http://[IP]:[PORT:8787]/");
      lines.push("Port:       8787 -> " + s.webPort + " (TCP)");
    }
    lines.push("");
    lines.push("Paths:");
    vols.forEach(function (vp) {
      lines.push("  " + vp[1].padEnd(12) + " <- " + vp[0]);
    });
    lines.push("");
    lines.push("Variables:");
    env.forEach(function (kv) {
      lines.push("  " + kv[0] + "=" + kv[1]);
    });
    return lines.join("\n") + "\n";
  }

  function render() {
    var s = state();
    el("vcb-port").disabled = !s.webEnabled;
    el("vcb-port").style.opacity = s.webEnabled ? "1" : "0.45";
    el("vcb-web-user").disabled = !s.webEnabled;
    el("vcb-url-pill").textContent = s.webEnabled
      ? "Web UI → http://<host>:" + s.webPort
      : "Mode → Headless CLI";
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
      el("vcb-staging").value = p.staging;
      el("vcb-processed").value = "";
      el("vcb-quarantine").value = "";
      if (btn.dataset.preset === "unraid") {
        activeTab = "unraid";
      } else if (activeTab === "unraid") {
        activeTab = "compose";
      }
      root.querySelectorAll("[data-tab]").forEach(function (b) {
        b.classList.toggle("active", b.dataset.tab === activeTab);
      });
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
        setTimeout(function () { el("vcb-copy").textContent = "Copy"; }, 1500);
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

## Built-In Web UI (Port `8787`)

By default, the Docker container launches Völundr's built-in **Web UI** on port `8787` alongside Auto Forge, giving you browser access to all 5 desktop tabs from any PC, phone, or tablet on your LAN:

- **Forge & Activity:** Live status pill, Auto Forge / Pause / Forge Now controls, **browser drag-and-drop ROM uploads** (streamed directly into `/drop` with zero `/tmp` or `docker.img` buffering), Recent Activity table, and real-time color-coded SSE event log.
- **ROM Patcher:** Upload a base ROM or pick directly from your mounted `/library`, upload `.ips`/`.bps`/`.ups`/`.ppf`/`.xdelta` (or `.zip`/`.7z`/`.rar`) patches with live CRC32 inspection, and forge straight to your library.
- **Mod Sync:** Scan owned Switch & 3DS games and sync curated GitHub mod packs into `<library_root>/<system>/_mods/`.
- **Tools & Keys:** Live 4-console key checklist, drag-and-drop browser upload for `prod.keys`, `boot9.bin`, `aes_keys.txt`, `seeddb.bin`, and `PSV_*.tsv` (saved persistently to `/config/tools/`), plus the full Doctor diagnostics table.
- **Settings:** Edit core paths and all Advanced Settings cleanly in `/config/config.toml` — any option controlled by a `VOLUNDR_*` environment variable is clearly badged as `[ENV: ...]` so there are no surprises.

> **Security Note:** By default the Web UI opens without a login prompt for trusted home LANs. Set **both** `VOLUNDR_WEB_USER` and `VOLUNDR_WEB_PASS` to enable HTTP Basic Auth, and avoid exposing port `8787` directly to the public internet without a reverse proxy + authentication.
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
| `/staging` | Temporary extraction & compression workspace — mount on a host SSD/NVMe cache so large Switch/PS2/Wii U jobs never write into `docker.img` | **Strongly Recommended** |

> **Docker / Unraid Disk Space Tip (`docker.img`):** Browser ROM uploads in the Web UI stream directly into your mounted `/drop` volume (never `/tmp`). If `/staging` is left unmounted, Völundr automatically detects that `/staging` is on the container overlay and redirects `VOLUNDR_STAGING_DIR` and `TMPDIR` to `<host_vol>/.volundr_staging` (checking `/processed` → `/quarantine` → `/library` → `/drop`, intentionally excluding `/config`) so `docker.img` is protected. For optimal Switch merge & extraction speed on Unraid, bind-mounting a fast SSD/NVMe cache path (e.g. `/mnt/cache/volundr-staging:/staging`) is still recommended.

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
| `VOLUNDR_PORT` | `8787` | Internal HTTP port for the Web UI |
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
