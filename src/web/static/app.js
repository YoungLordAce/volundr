(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(msg, kind = "ok") {
    const el = document.createElement("div");
    el.className = `toast ${kind === "err" ? "toast-err" : "toast-ok"}`;
    el.textContent = msg;
    $("toast-root").appendChild(el);
    setTimeout(() => el.remove(), 3500);
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise((resolve, reject) => {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.top = "-9999px";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      try {
        const ok = document.execCommand("copy");
        document.body.removeChild(ta);
        if (ok) resolve();
        else reject(new Error("Clipboard copy was blocked by the browser."));
      } catch (err) {
        document.body.removeChild(ta);
        reject(err);
      }
    });
  }

  async function apiJson(url, opts = {}) {
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `HTTP ${res.status}`);
    }
    return data;
  }

  // ------------------------------------------------------------------
  // State & Tabs
  // ------------------------------------------------------------------
  let currentWatching = false;
  let activityRows = [];
  let modPresets = {};
  let selectedLibRom = "";
  let libCurSubpath = "";
  let libParentSubpath = null;

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.tab;
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $(`tab-${target}`).classList.add("active");
      if (target === "doctor") loadDoctor();
      if (target === "settings") loadSettings();
      if (target === "mods" && !Object.keys(modPresets).length) loadModPresets();
      if (target === "custom-forge") loadCustomForgeStatus();
    });
  });

  // ------------------------------------------------------------------
  // Live Status, Activity Table & Event Log
  // ------------------------------------------------------------------
  function renderStatus(st) {
    currentWatching = Boolean(st.watching);
    const pill = $("status-pill");
    const txt = $("status-text");
    pill.className = "status-pill";
    const state = st.state || "paused";
    if (state === "watching") {
      pill.classList.add("status-watching");
      txt.textContent = "Auto-Forging";
    } else if (state === "forging") {
      pill.classList.add("status-forging");
      txt.textContent = "Forging…";
    } else if (state === "error") {
      pill.classList.add("status-error");
      txt.textContent = "Error";
    } else {
      pill.classList.add("status-paused");
      txt.textContent = "Paused";
    }

    const label = currentWatching ? "Pause Forge" : "Auto Forge";
    const locked = Boolean(st.custom_forge_locked);
    $("btn-header-toggle").textContent = label;
    $("btn-header-toggle").className = currentWatching ? "btn" : "btn btn-primary";
    $("btn-header-toggle").disabled = locked;
    $("btn-watch-toggle").textContent = currentWatching ? "Pause Auto Forge" : "Start Auto Forge";
    $("btn-watch-toggle").className = currentWatching ? "btn" : "btn btn-primary";
    $("btn-watch-toggle").disabled = locked;
    $("btn-forge-now").disabled = locked;
    $("btn-dry-scan").disabled = locked;
    $("forge-lock-banner").classList.toggle("hidden", !locked);
    $("active-job-label").textContent = st.active_job || "";
    if (st.session_summary) renderSessionSummary(st.session_summary);
    if (st.forge_progress !== undefined) renderForgeProgress(st.forge_progress);
    if (st.held_missing_keys !== undefined) renderHeldMissingKeys(st.held_missing_keys);
    if (st.held_downgrades !== undefined) renderHeldDowngrades(st.held_downgrades);
  }

  function formatBytes(n) {
    let val = Math.max(0, Number(n || 0));
    const units = ["B", "KB", "MB", "GB", "TB"];
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx++;
    }
    return idx === 0 ? `${Math.round(val)} B` : `${val.toFixed(val >= 100 ? 1 : 2)} ${units[idx]}`;
  }

  function renderForgeProgress(p) {
    const wrap = $("forge-progress-wrap");
    if (!p || !p.active) {
      wrap.classList.add("hidden");
      return;
    }
    wrap.classList.remove("hidden");
    const pct = p.overall_percent != null ? Math.min(100, Math.max(0, Number(p.overall_percent))) : 0;
    $("forge-progress-bar").style.width = `${pct.toFixed(1)}%`;
    const det = p.tool_detail ? ` (${p.tool_detail})` : "";
    $("forge-progress-text").textContent = `[${p.current_index || 1}/${p.total_items || 1}] ${p.current_label || ""}${det}`;
  }

  function renderSessionSummary(s) {
    if (!s) return;
    const sizePart =
      s.source_bytes > 0
        ? ` · ${formatBytes(s.source_bytes)} → ${formatBytes(s.output_bytes)} · Saved ${formatBytes(s.bytes_saved)} (${s.percent_saved}%)`
        : "";
    $("session-summary-text").textContent =
      `Session: ${s.forged_count} forged${sizePart} · ${s.quarantined_count} quarantined · ${s.error_count} errors`;
  }

  $("btn-reset-summary").addEventListener("click", async () => {
    try {
      const data = await apiJson("/api/summary/reset", { method: "POST" });
      renderSessionSummary(data.session_summary);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  function renderHeldMissingKeys(items) {
    const banner = $("held-keys-banner");
    const list = $("held-keys-list");
    if (!banner || !list) return;
    if (!Array.isArray(items) || !items.length) {
      banner.classList.add("hidden");
      list.innerHTML = "";
      return;
    }
    banner.classList.remove("hidden");
    list.innerHTML = items
      .map((entry) => {
        const reqs = Array.isArray(entry.requirements) ? entry.requirements : [];
        return reqs
          .map(
            (r) =>
              `<div class="held-key-item">` +
              `<span class="badge badge-warn">${esc(r.console)}</span> ` +
              `<strong>${esc(entry.source_name || r.item_name)}</strong> — ` +
              `<span class="muted">Needs</span> <code>${esc(r.required_files)}</code>` +
              `</div>`
          )
          .join("");
      })
      .join("");
  }

  async function uploadHeldKeyFiles(fileList) {
    if (!fileList || !fileList.length) return;
    const fd = new FormData();
    for (const f of fileList) fd.append("files", f, f.name);
    try {
      const res = await fetch("/api/keys/upload", { method: "POST", body: fd });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      if (data.imported && data.imported.length) {
        const labels = data.imported.map((i) => i.label).join(", ");
        toast(`Imported ${labels} — retrying held ROM(s)…`, "ok");
      } else {
        const msg = (data.skipped && data.skipped[0] && data.skipped[0].reason) || "No recognized key or .tsv file found.";
        toast(msg, "warn");
      }
    } catch (err) {
      toast(err.message, "err");
    }
  }

  if ($("btn-held-keys-upload")) {
    $("btn-held-keys-upload").addEventListener("click", () => $("held-keys-file-input").click());
    $("held-keys-file-input").addEventListener("change", (ev) => {
      uploadHeldKeyFiles(ev.target.files);
      ev.target.value = "";
    });
    $("btn-held-keys-retry").addEventListener("click", async () => {
      try {
        await apiJson("/api/held-keys/retry", { method: "POST" });
        toast("Retrying held ROM(s)…", "ok");
      } catch (err) {
        toast(err.message, "err");
      }
    });
    $("btn-held-keys-dismiss").addEventListener("click", async () => {
      try {
        await apiJson("/api/held-keys/dismiss", { method: "POST" });
      } catch (err) {
        toast(err.message, "err");
      }
    });
    const hkBanner = $("held-keys-banner");
    hkBanner.addEventListener("dragover", (e) => {
      e.preventDefault();
      hkBanner.classList.add("drag-over");
    });
    hkBanner.addEventListener("dragleave", () => hkBanner.classList.remove("drag-over"));
    hkBanner.addEventListener("drop", (e) => {
      e.preventDefault();
      hkBanner.classList.remove("drag-over");
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        uploadHeldKeyFiles(e.dataTransfer.files);
      }
    });
  }

  function renderHeldDowngrades(items) {
    const banner = $("held-downgrades-banner");
    const list = $("held-downgrades-list");
    if (!banner || !list) return;
    if (!Array.isArray(items) || !items.length) {
      banner.classList.add("hidden");
      list.innerHTML = "";
      return;
    }
    banner.classList.remove("hidden");
    list.innerHTML = items
      .map((entry) => {
        const prompts = Array.isArray(entry.prompts) ? entry.prompts : [];
        return prompts
          .map(
            (p) =>
              `<div class="held-key-item">` +
              `<span class="badge badge-warn">Switch</span> ` +
              `<strong>${esc(entry.source_name)}</strong> — ` +
              `<code>v${esc(p.incoming_version)}</code> <span class="muted">→ installed</span> <code>v${esc(p.nas_version)}</code> ` +
              `<span class="muted">(${esc(p.nas_donor_name)})</span>` +
              `</div>`
          )
          .join("");
      })
      .join("");
  }

  if ($("btn-held-dg-confirm")) {
    $("btn-held-dg-confirm").addEventListener("click", async () => {
      try {
        await apiJson("/api/held-downgrades/confirm", { method: "POST" });
        toast("Downgrading Switch ROM (preserving Base & DLC)…", "ok");
      } catch (err) {
        toast(err.message, "err");
      }
    });
    $("btn-held-dg-dismiss").addEventListener("click", async () => {
      try {
        await apiJson("/api/held-downgrades/dismiss", { method: "POST" });
      } catch (err) {
        toast(err.message, "err");
      }
    });
  }

  function statusBadgeClass(status) {
    const s = (status || "").toUpperCase();
    if (s === "FORGED" || s === "KEYS" || s === "OK" || s === "UP_TO_DATE") return "badge-ok";
    if (s === "FORGING..." || s === "NEW") return "badge-blue";
    if (s === "ERROR" || s === "FAIL") return "badge-err";
    if (s === "SKIPPED") return "badge-muted";
    return "badge-warn";
  }

  function renderActivity() {
    const tbody = $("activity-tbody");
    if (!activityRows.length) {
      tbody.innerHTML = '<tr><td colspan="4" class="empty-cell">No activity yet — drop a ROM or click Forge Now.</td></tr>';
      return;
    }
    tbody.innerHTML = activityRows
      .slice(0, 150)
      .map(
        (r) =>
          `<tr>` +
          `<td class="col-time"><code>${esc(r.time)}</code></td>` +
          `<td>${esc(r.source)}</td>` +
          `<td><span class="badge ${statusBadgeClass(r.status)}">${esc(r.status)}</span></td>` +
          `<td>${esc(r.detail)}</td>` +
          `</tr>`
      )
      .join("");
  }

  function appendLog(entry) {
    const box = $("live-log");
    const div = document.createElement("div");
    div.className = `log-line log-${esc(entry.level || "info")}`;
    div.innerHTML = `<span class="log-time">[${esc(entry.time)}]</span>${esc(entry.message)}`;
    box.appendChild(div);
    while (box.childElementCount > 600) {
      box.removeChild(box.firstElementChild);
    }
    box.scrollTop = box.scrollHeight;
  }

  async function toggleWatch() {
    try {
      const endpoint = currentWatching ? "/api/watch/pause" : "/api/watch/start";
      const data = await apiJson(endpoint, { method: "POST" });
      toast(currentWatching ? "Auto Forge paused." : "Auto Forge started.");
      renderStatus({ state: data.state, watching: !currentWatching });
    } catch (err) {
      toast(err.message, "err");
    }
  }

  $("btn-header-toggle").addEventListener("click", toggleWatch);
  $("btn-watch-toggle").addEventListener("click", toggleWatch);

  $("btn-forge-now").addEventListener("click", async () => {
    try {
      const d = await apiJson("/api/scan", { method: "POST" });
      toast(d.started ? "Forge Now scan started." : "Scan already in progress.");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("btn-dry-scan").addEventListener("click", async () => {
    try {
      const d = await apiJson("/api/scan?dry_run=true", { method: "POST" });
      toast(d.started ? "Dry-run scan started (see Live Event Log)." : "Scan already in progress.");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("btn-copy-log").addEventListener("click", () => {
    const txt = $("live-log").innerText;
    if (!txt.trim()) return toast("Log is empty.", "err");
    copyText(txt)
      .then(() => toast("Log copied to clipboard."))
      .catch((err) => toast(`Copy failed: ${err.message}`, "err"));
  });

  $("btn-clear-log").addEventListener("click", async () => {
    try {
      await apiJson("/api/logs/clear", { method: "POST" });
      $("live-log").innerHTML = "";
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // ------------------------------------------------------------------
  // Drag-and-Drop ROM Upload (direct raw streaming into /drop, zero /tmp spool)
  // ------------------------------------------------------------------
  function uploadSingleFileStream(file, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      const url = `/api/upload/stream?filename=${encodeURIComponent(file.name)}&auto_forge=false`;
      xhr.open("POST", url, true);
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable && onProgress) {
          onProgress(ev.loaded, ev.total);
        }
      };
      xhr.onload = () => {
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve(JSON.parse(xhr.responseText || "{}"));
        } else {
          let msg = `Upload failed for ${file.name} (HTTP ${xhr.status})`;
          try { msg = JSON.parse(xhr.responseText).detail || msg; } catch (_) {}
          reject(new Error(msg));
        }
      };
      xhr.onerror = () => reject(new Error(`Network error while uploading ${file.name}.`));
      xhr.send(file);
    });
  }

  async function uploadFilesWithProgress(files) {
    if (!files || !files.length) return;
    const fileList = Array.from(files);
    const totalBytes = fileList.reduce((acc, f) => acc + (f.size || 0), 0);

    const wrap = $("upload-progress-wrap");
    const bar = $("upload-progress-bar");
    const txt = $("upload-progress-text");
    wrap.classList.remove("hidden");
    bar.style.width = "0%";
    txt.textContent = "Uploading… 0%";

    const uploadedNames = [];
    let completedBytes = 0;
    try {
      for (let i = 0; i < fileList.length; i++) {
        const f = fileList[i];
        const prefix = fileList.length > 1 ? `(${i + 1}/${fileList.length}) ` : "";
        const res = await uploadSingleFileStream(f, (loaded, total) => {
          const denom = totalBytes > 0 ? totalBytes : (total || 1);
          const pct = Math.min(100, Math.round(((completedBytes + loaded) / denom) * 100));
          bar.style.width = `${pct}%`;
          txt.textContent = `Uploading ${prefix}${f.name}… ${pct}%`;
        });
        completedBytes += f.size || 0;
        if (res.filename) uploadedNames.push(res.filename);
      }

      if (uploadedNames.length) {
        const forgeRes = await apiJson("/api/upload/forge", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ filenames: uploadedNames }),
        });
        toast(
          forgeRes.forging_started
            ? `Uploaded ${uploadedNames.length} file(s) — forging started!`
            : `Uploaded ${uploadedNames.length} file(s) to drop folder.`
        );
      }
    } catch (err) {
      toast(err.message || "Upload failed.", "err");
    } finally {
      wrap.classList.add("hidden");
    }
  }

  function wireDropzone(zoneEl, inputEl, onFiles) {
    zoneEl.addEventListener("click", () => inputEl.click());
    zoneEl.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); inputEl.click(); }
    });
    inputEl.addEventListener("change", () => {
      if (inputEl.files.length) onFiles(inputEl.files);
      inputEl.value = "";
    });
    ["dragenter", "dragover"].forEach((ev) =>
      zoneEl.addEventListener(ev, (e) => { e.preventDefault(); zoneEl.classList.add("drag-over"); })
    );
    ["dragleave", "drop"].forEach((ev) =>
      zoneEl.addEventListener(ev, (e) => { e.preventDefault(); zoneEl.classList.remove("drag-over"); })
    );
    zoneEl.addEventListener("drop", (e) => {
      if (e.dataTransfer && e.dataTransfer.files.length) onFiles(e.dataTransfer.files);
    });
  }

  wireDropzone($("rom-dropzone"), $("rom-file-input"), uploadFilesWithProgress);

  // ------------------------------------------------------------------
  // Tools & Keys (Doctor + Key Upload)
  // ------------------------------------------------------------------
  function renderKeySlots(slots) {
    $("key-slots-grid").innerHTML = (slots || [])
      .map((s) => {
        const cls = s.state === "ready" ? "badge-ok"
                  : s.state === "partial" ? "badge-warn"
                  : s.state === "missing" ? "badge-err"
                  : "badge-muted";
        return (
          `<div class="key-card">` +
          `<div class="key-card-head">` +
          `<span class="key-card-title">${esc(s.console)}</span>` +
          `<span class="badge ${cls}">${esc(s.badge_text)}</span>` +
          `</div>` +
          `<div class="key-card-detail">${esc(s.detail)}</div>` +
          `<div class="key-card-benefit">${esc(s.benefit)}</div>` +
          `</div>`
        );
      })
      .join("");
  }

  async function loadDoctor() {
    try {
      const data = await apiJson("/api/doctor");
      renderKeySlots(data.key_slots);
      $("doctor-tbody").innerHTML = (data.checks || [])
        .map(
          (c) =>
            `<tr>` +
            `<td>${esc(c.category)}</td>` +
            `<td>${esc(c.item)}</td>` +
            `<td><span class="badge ${statusBadgeClass(c.status)}">${esc(c.status)}</span></td>` +
            `<td>${esc(c.detail)}</td>` +
            `</tr>`
        )
        .join("");
    } catch (err) {
      toast(`Doctor failed: ${err.message}`, "err");
    }
  }

  $("btn-refresh-doctor").addEventListener("click", loadDoctor);

  wireDropzone($("key-dropzone"), $("key-file-input"), async (files) => {
    const fd = new FormData();
    for (const f of files) fd.append("files", f, f.name);
    try {
      const data = await apiJson("/api/keys/upload", { method: "POST", body: fd });
      renderKeySlots(data.key_slots);
      if (data.imported && data.imported.length) {
        toast(`Imported ${data.imported.length} key/TSV file(s)!`);
        loadDoctor();
      } else if (data.skipped && data.skipped.length) {
        toast(`Skipped: ${data.skipped[0].reason}`, "err");
      } else if (data.errors && data.errors.length) {
        toast(`Error: ${data.errors[0].error}`, "err");
      }
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // ------------------------------------------------------------------
  // ROM Patcher + Sandboxed Library Browser
  // ------------------------------------------------------------------
  async function loadLibraryDir(subpath) {
    try {
      const data = await apiJson(`/api/library/browse?subpath=${encodeURIComponent(subpath || "")}`);
      libCurSubpath = data.subpath || "";
      libParentSubpath = data.parent;
      $("lib-modal-path").textContent = "/" + libCurSubpath;
      $("btn-lib-up").disabled = libParentSubpath === null;

      const list = $("lib-modal-list");
      if (!data.entries.length) {
        list.innerHTML = '<div class="empty-cell">Folder is empty.</div>';
        return;
      }
      list.innerHTML = data.entries
        .map((e) => {
          const icon = e.is_dir ? "📁" : "🎮";
          const sz = e.is_dir ? "" : `${(e.size / 1048576).toFixed(1)} MiB`;
          return (
            `<div class="lib-item" data-dir="${e.is_dir ? "1" : "0"}" data-rel="${esc(e.relpath)}">` +
            `<span>${icon} ${esc(e.name)}</span><span class="muted">${esc(sz)}</span>` +
            `</div>`
          );
        })
        .join("");

      list.querySelectorAll(".lib-item").forEach((item) => {
        item.addEventListener("click", () => {
          const rel = item.dataset.rel;
          if (item.dataset.dir === "1") {
            loadLibraryDir(rel);
          } else {
            selectedLibRom = rel;
            $("patch-rom-input").value = "";
            $("selected-lib-rom").textContent = `Library ROM: ${rel}`;
            $("selected-lib-rom").classList.remove("hidden");
            $("btn-clear-lib-rom").classList.remove("hidden");
            $("lib-modal").classList.add("hidden");
          }
        });
      });
    } catch (err) {
      toast(err.message, "err");
    }
  }

  $("btn-pick-lib-rom").addEventListener("click", () => {
    $("lib-modal").classList.remove("hidden");
    loadLibraryDir(libCurSubpath);
  });
  $("btn-close-modal").addEventListener("click", () => $("lib-modal").classList.add("hidden"));
  $("btn-lib-up").addEventListener("click", () => {
    if (libParentSubpath !== null) loadLibraryDir(libParentSubpath);
  });
  $("btn-clear-lib-rom").addEventListener("click", () => {
    selectedLibRom = "";
    $("selected-lib-rom").classList.add("hidden");
    $("btn-clear-lib-rom").classList.add("hidden");
  });
  $("patch-rom-input").addEventListener("change", () => {
    if ($("patch-rom-input").files.length) {
      selectedLibRom = "";
      $("selected-lib-rom").classList.add("hidden");
      $("btn-clear-lib-rom").classList.add("hidden");
    }
  });

  $("patch-file-input").addEventListener("change", async () => {
    const f = $("patch-file-input").files[0];
    $("patch-inspect-box").classList.add("hidden");
    $("patch-entry-wrap").classList.add("hidden");
    if (!f) return;
    const fd = new FormData();
    fd.append("patch_file", f, f.name);
    try {
      const info = await apiJson("/api/patch/inspect", { method: "POST", body: fd });
      const parts = [`Format: ${info.format}`];
      if (info.source_crc32) parts.push(`Expected Source CRC32: ${info.source_crc32}`);
      if (info.description) parts.push(info.description);
      $("patch-inspect-box").textContent = parts.join(" | ");
      $("patch-inspect-box").classList.remove("hidden");
      if (info.is_archive && info.patch_entries && info.patch_entries.length) {
        $("patch-inner-entry").innerHTML = info.patch_entries
          .map((e) => `<option value="${esc(e)}">${esc(e)}</option>`)
          .join("");
        $("patch-entry-wrap").classList.remove("hidden");
      }
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("btn-apply-patch").addEventListener("click", async () => {
    const patchF = $("patch-file-input").files[0];
    const romF = $("patch-rom-input").files[0];
    if (!patchF) return toast("Select a patch file first.", "err");
    if (!romF && !selectedLibRom) return toast("Upload a base ROM or browse one from your library.", "err");

    const fd = new FormData();
    fd.append("patch_file", patchF, patchF.name);
    if (romF) fd.append("rom_file", romF, romF.name);
    fd.append("library_rom_relpath", selectedLibRom);
    fd.append("output_name", $("patch-output-name").value.trim());
    fd.append("append_patched_tag", String($("patch-append-tag").checked));
    fd.append("ignore_checksum", String($("patch-ignore-crc").checked));
    if (!$("patch-entry-wrap").classList.contains("hidden")) {
      fd.append("inner_patch_entry", $("patch-inner-entry").value);
    }

    const btn = $("btn-apply-patch");
    btn.disabled = true;
    $("patch-log").textContent = "Applying patch & forging…";
    try {
      const res = await apiJson("/api/patch/apply", { method: "POST", body: fd });
      $("patch-log").textContent = (res.logs || [res.summary]).join("\n");
      toast(res.summary || "Patched & forged successfully!");
    } catch (err) {
      $("patch-log").textContent = `ERROR: ${err.message}`;
      toast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  // ------------------------------------------------------------------
  // Mod Sync
  // ------------------------------------------------------------------
  function populateModPresets() {
    const sys = $("mod-system").value;
    const list = modPresets[sys] || [];
    $("mod-preset").innerHTML = list
      .map((p) => `<option value="${esc(p.slug)}">${esc(p.label)}</option>`)
      .join("");
  }

  async function loadModPresets() {
    try {
      const data = await apiJson("/api/mods/presets");
      modPresets = data.presets || {};
      populateModPresets();
    } catch (err) {
      toast(err.message, "err");
    }
  }

  $("mod-system").addEventListener("change", populateModPresets);

  $("btn-mod-scan").addEventListener("click", async () => {
    const btn = $("btn-mod-scan");
    btn.disabled = true;
    try {
      const repo = $("mod-custom-repo").value.trim() || $("mod-preset").value;
      const data = await apiJson("/api/mods/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ system_id: $("mod-system").value, repo }),
      });
      $("mod-summary").textContent =
        `Repo: ${data.repo}@${data.branch} | Owned ${data.system_id}: ${data.owned_count} | Matched: ${data.matches.length} -> ${data.target_dir}`;
      $("mod-summary").classList.remove("hidden");

      const tbody = $("mod-tbody");
      if (!data.matches.length) {
        tbody.innerHTML = '<tr><td colspan="5" class="empty-cell">No matching mods found for your owned games in this repo.</td></tr>';
        $("btn-mod-sync").disabled = true;
        return;
      }
      tbody.innerHTML = data.matches
        .map((m) => {
          const checked = m.status === "new" || m.status === "update" ? "checked" : "";
          const badgeCls = m.status === "up_to_date" ? "badge-ok"
                         : m.status === "new" ? "badge-blue"
                         : "badge-warn";
          return (
            `<tr>` +
            `<td><input type="checkbox" class="mod-row-chk" value="${esc(m.title_id)}" ${checked}></td>` +
            `<td>${esc(m.display_name)}</td>` +
            `<td><code>${esc(m.title_id)}</code></td>` +
            `<td><span class="badge ${badgeCls}">${esc(m.status.toUpperCase())}</span></td>` +
            `<td>${esc(m.pack_summary)}</td>` +
            `</tr>`
          );
        })
        .join("");
      $("btn-mod-sync").disabled = false;
    } catch (err) {
      toast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  $("mod-select-all").addEventListener("change", () => {
    const val = $("mod-select-all").checked;
    document.querySelectorAll(".mod-row-chk").forEach((c) => (c.checked = val));
  });

  $("btn-mod-sync").addEventListener("click", async () => {
    const tids = Array.from(document.querySelectorAll(".mod-row-chk:checked")).map((c) => c.value);
    if (!tids.length) return toast("Select at least one game to sync.", "err");
    const btn = $("btn-mod-sync");
    btn.disabled = true;
    try {
      const res = await apiJson("/api/mods/sync", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title_ids: tids,
          layout: $("mod-layout").value,
          skip_ultrawide: $("mod-skip-uw").checked,
          force: $("mod-force").checked,
        }),
      });
      toast(`Synced ${res.synced.length} game(s), skipped ${res.skipped.length}, failed ${res.failed.length}.`);
      $("btn-mod-scan").click();
    } catch (err) {
      toast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  // ------------------------------------------------------------------
  // Settings & Advanced Settings (with VOLUNDR_* env-lock badges)
  // ------------------------------------------------------------------
  const ENV_INPUT_MAP = {
    "paths.watch_dir": "set-watch-dir",
    "paths.library_root": "set-library-root",
    "general.post_process_action": "set-post-action",
    "general.stability_poll_seconds": "adv-poll-sec",
    "general.stability_checks_required": "adv-checks",
    "general.min_free_staging_gb": "adv-min-gb",
    "general.auto_register_builtin_systems": "adv-auto-builtin",
    "conversion.psx_multidisc_pbp": "adv-psx-pbp",
    "conversion.psx_pbp_compression_level": "adv-pbp-lvl",
    "conversion.psp_to_chd": "adv-psp-chd",
    "conversion.generate_m3u": "adv-gen-m3u",
    "conversion.multidisc_subdir": "adv-multidisc-dir",
    "conversion.rvz_compression": "adv-rvz-comp",
    "conversion.rvz_compression_level": "adv-rvz-lvl",
    "conversion.switch_merge_format": "adv-switch-fmt",
    "conversion.decompress_nsz": "adv-decomp-nsz",
    "conversion.rename_3ds_to_cci": "adv-3ds-cci",
    "conversion.cia_games_to_cci": "adv-cia-cci",
    "conversion.cia_subdir": "adv-cia-dir",
    "conversion.wiiu_to_wua": "adv-wiiu-wua",
    "conversion.vita_repack_zip": "adv-vita-zip",
    "conversion.vita_addons_subdir": "adv-vita-addons",
    "conversion.xbox360_format": "adv-xbox360-fmt",
    "conversion.xbox360_strip_system_update": "adv-xbox360-strip-update",
    "conversion.xbox360_filter_tu_by_media_id": "adv-xbox360-filter-tu",
    "conversion.ps3_format": "adv-ps3-fmt",
    "conversion.ps3_decrypt_backend": "adv-ps3-backend",
    "conversion.deinterleave_smd": "adv-deinterleave-smd",
    "conversion.strip_pce_header": "adv-strip-pce",
  };

  function applySettingsToForm(data) {
    const b = data.basic, g = data.general, c = data.conversion;
    $("set-watch-dir").value = b.watch_dir;
    $("set-library-root").value = b.library_root;
    $("set-post-action").value = b.post_process_action;

    $("adv-poll-sec").value = g.stability_poll_seconds;
    $("adv-checks").value = g.stability_checks_required;
    $("adv-min-gb").value = g.min_free_staging_gb;
    $("adv-auto-builtin").checked = g.auto_register_builtin_systems;

    $("adv-psx-pbp").checked = c.psx_multidisc_pbp;
    $("adv-pbp-lvl").value = c.psx_pbp_compression_level;
    $("adv-psp-chd").checked = c.psp_to_chd;
    $("adv-gen-m3u").checked = c.generate_m3u;
    $("adv-multidisc-dir").value = c.multidisc_subdir;
    $("adv-rvz-comp").value = c.rvz_compression;
    $("adv-rvz-lvl").value = c.rvz_compression_level;
    $("adv-switch-fmt").value = c.switch_merge_format;
    $("adv-decomp-nsz").checked = c.decompress_nsz;
    $("adv-3ds-cci").checked = c.rename_3ds_to_cci;
    $("adv-cia-cci").checked = c.cia_games_to_cci;
    $("adv-cia-dir").value = c.cia_subdir;
    $("adv-wiiu-wua").checked = c.wiiu_to_wua;
    $("adv-vita-zip").checked = c.vita_repack_zip;
    $("adv-vita-addons").value = c.vita_addons_subdir;
    $("adv-xbox360-fmt").value = c.xbox360_format || "iso";
    $("adv-xbox360-strip-update").checked = c.xbox360_strip_system_update !== false;
    $("adv-xbox360-filter-tu").checked = c.xbox360_filter_tu_by_media_id !== false;
    $("adv-ps3-fmt").value = c.ps3_format || "iso";
    $("adv-ps3-backend").value = c.ps3_decrypt_backend || "auto";
    $("adv-deinterleave-smd").checked = c.deinterleave_smd;
    $("adv-strip-pce").checked = c.strip_pce_header;

    const locked = data.env_locked || {};
    const lockedKeys = Object.keys(locked);
    if (lockedKeys.length) {
      $("env-lock-banner").textContent =
        `Active environment overrides (${Object.values(locked).join(", ")}) take precedence over config.toml and are locked below.`;
      $("env-lock-banner").classList.remove("hidden");
    } else {
      $("env-lock-banner").classList.add("hidden");
    }

    Object.entries(ENV_INPUT_MAP).forEach(([cfgKey, inputId]) => {
      const envName = locked[cfgKey];
      const inputEl = $(inputId);
      if (inputEl) inputEl.disabled = Boolean(envName);
      const badge = document.querySelector(`[data-env-key="${cfgKey}"]`);
      if (badge) badge.textContent = envName ? `[ENV: ${envName}]` : "";
    });
  }

  async function loadSettings() {
    try {
      const data = await apiJson("/api/settings");
      applySettingsToForm(data);
    } catch (err) {
      toast(err.message, "err");
    }
  }

  $("btn-save-settings").addEventListener("click", async () => {
    const btn = $("btn-save-settings");
    btn.disabled = true;
    try {
      const data = await apiJson("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          watch_dir: $("set-watch-dir").value.trim(),
          library_root: $("set-library-root").value.trim(),
          post_process_action: $("set-post-action").value,
          general: {
            stability_poll_seconds: parseFloat($("adv-poll-sec").value),
            stability_checks_required: parseInt($("adv-checks").value, 10),
            min_free_staging_gb: parseFloat($("adv-min-gb").value),
            auto_register_builtin_systems: $("adv-auto-builtin").checked,
          },
          conversion: {
            psx_multidisc_pbp: $("adv-psx-pbp").checked,
            psx_pbp_compression_level: parseInt($("adv-pbp-lvl").value, 10),
            psp_to_chd: $("adv-psp-chd").checked,
            generate_m3u: $("adv-gen-m3u").checked,
            multidisc_subdir: $("adv-multidisc-dir").value.trim() || "_discs",
            rvz_compression: $("adv-rvz-comp").value,
            rvz_compression_level: parseInt($("adv-rvz-lvl").value, 10),
            switch_merge_format: $("adv-switch-fmt").value,
            decompress_nsz: $("adv-decomp-nsz").checked,
            rename_3ds_to_cci: $("adv-3ds-cci").checked,
            cia_games_to_cci: $("adv-cia-cci").checked,
            cia_subdir: $("adv-cia-dir").value.trim() || "_cia_install",
            wiiu_to_wua: $("adv-wiiu-wua").checked,
            vita_repack_zip: $("adv-vita-zip").checked,
            vita_addons_subdir: $("adv-vita-addons").value.trim() || "_updates_dlc",
            xbox360_format: $("adv-xbox360-fmt").value,
            xbox360_strip_system_update: $("adv-xbox360-strip-update").checked,
            xbox360_filter_tu_by_media_id: $("adv-xbox360-filter-tu").checked,
            ps3_format: $("adv-ps3-fmt").value,
            ps3_decrypt_backend: $("adv-ps3-backend").value,
            deinterleave_smd: $("adv-deinterleave-smd").checked,
            strip_pce_header: $("adv-strip-pce").checked,
          },
        }),
      });
      applySettingsToForm(data);
      $("lbl-watch-dir").textContent = data.basic.watch_dir;
      $("lbl-lib-dir").textContent = data.basic.library_root;
      toast("Settings saved & applied.");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  // ------------------------------------------------------------------
  // Lightweight 3-Step Web Quick Setup Modal
  // ------------------------------------------------------------------
  let wizStep = 1;

  function renderWizardStep() {
    [1, 2, 3].forEach((n) => {
      $(`wiz-pane-${n}`).classList.toggle("hidden", n !== wizStep);
      const pill = document.querySelector(`[data-wiz-step="${n}"]`);
      if (pill) pill.classList.toggle("active", n === wizStep);
    });
    $("btn-wiz-back").classList.toggle("hidden", wizStep === 1);
    $("btn-wiz-next").classList.toggle("hidden", wizStep === 3);
    $("btn-wiz-finish-paused").classList.toggle("hidden", wizStep !== 3);
    $("btn-wiz-finish-watch").classList.toggle("hidden", wizStep !== 3);
  }

  async function openWizard() {
    wizStep = 1;
    renderWizardStep();
    $("wizard-modal").classList.remove("hidden");
    try {
      const [doc, st] = await Promise.all([apiJson("/api/doctor"), apiJson("/api/settings")]);
      const checks = doc.checks || [];
      const libRow = checks.find((c) => c.category === "NAS Target" && c.item.startsWith("library_root"));
      const watchRow = checks.find((c) => c.category === "Local Paths" && c.item === "watch_dir");
      const toolRows = checks.filter(
        (c) => c.category === "Binaries" && !/keys|seeddb|TSV/i.test(c.item)
      );
      const okTools = toolRows.filter((c) => c.status === "OK").length;

      const summaryCards = [
        {
          title: "Drop / Intake Folder",
          status: watchRow ? watchRow.status : "WARN",
          detail: watchRow ? watchRow.detail : "Not verified",
        },
        {
          title: "ROM Library Destination",
          status: libRow ? libRow.status : "WARN",
          detail: libRow
            ? libRow.status === "OK"
              ? libRow.detail
              : `${libRow.detail} — Check your volume mount and PUID/PGID permissions.`
            : "Not configured",
        },
        {
          title: `External CLI Tools (${okTools}/${toolRows.length} Ready)`,
          status: okTools === toolRows.length ? "OK" : "WARN",
          detail:
            okTools === toolRows.length
              ? "All 9 console compression & patching tools are installed and ready."
              : `Missing: ${toolRows.filter((c) => c.status !== "OK").map((c) => c.item).join(", ")}`,
        },
      ];

      $("wiz-checks-list").innerHTML = summaryCards
        .map(
          (item) =>
            `<div class="wiz-check-row">` +
            `<div><div class="key-card-title">${esc(item.title)}</div>` +
            `<div class="key-card-detail">${esc(item.detail)}</div></div>` +
            `<span class="badge ${statusBadgeClass(item.status)}">${esc(item.status)}</span>` +
            `</div>`
        )
        .join("");

      $("wiz-keys-grid").innerHTML = (doc.key_slots || [])
        .map((s) => {
          const cls = s.state === "ready" ? "badge-ok"
                    : s.state === "partial" ? "badge-warn"
                    : s.state === "missing" ? "badge-err"
                    : "badge-muted";
          return (
            `<div class="key-card">` +
            `<div class="key-card-head"><span class="key-card-title">${esc(s.console)}</span>` +
            `<span class="badge ${cls}">${esc(s.badge_text)}</span></div>` +
            `<div class="key-card-detail">${esc(s.detail)}</div></div>`
          );
        })
        .join("");

      $("wiz-post-action").value = st.basic.post_process_action;
      $("wiz-switch-fmt").value = st.conversion.switch_merge_format;
      const locked = st.env_locked || {};
      $("wiz-post-action").disabled = Boolean(locked["general.post_process_action"]);
      $("wiz-switch-fmt").disabled = Boolean(locked["conversion.switch_merge_format"]);
    } catch (err) {
      $("wiz-checks-list").textContent = `Could not run checks: ${err.message}`;
    }
  }

  function closeWizard() {
    try { localStorage.setItem("volundr_web_setup_done", "1"); } catch (_) {}
    $("wizard-modal").classList.add("hidden");
  }

  async function finishWizard(startWatching) {
    try {
      if (!$("wiz-post-action").disabled) {
        await apiJson("/api/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ post_process_action: $("wiz-post-action").value }),
        });
      }
      if (!$("wiz-switch-fmt").disabled) {
        await apiJson("/api/settings/advanced", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ conversion: { switch_merge_format: $("wiz-switch-fmt").value } }),
        });
      }
      if (startWatching && !currentWatching) {
        await apiJson("/api/watch/start", { method: "POST" });
      }
      closeWizard();
      toast(startWatching ? "Setup complete — Auto Forge started!" : "Setup preferences saved.");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  $("btn-open-wizard").addEventListener("click", openWizard);
  $("btn-wizard-skip").addEventListener("click", closeWizard);
  $("btn-wiz-back").addEventListener("click", () => { if (wizStep > 1) { wizStep--; renderWizardStep(); } });
  $("btn-wiz-next").addEventListener("click", () => { if (wizStep < 3) { wizStep++; renderWizardStep(); } });
  $("btn-wiz-finish-paused").addEventListener("click", () => finishWizard(false));
  $("btn-wiz-finish-watch").addEventListener("click", () => finishWizard(true));

  wireDropzone($("wiz-key-dropzone"), $("wiz-key-input"), async (files) => {
    const fd = new FormData();
    for (const f of files) fd.append("files", f, f.name);
    try {
      const data = await apiJson("/api/keys/upload", { method: "POST", body: fd });
      if (data.imported && data.imported.length) {
        toast(`Imported ${data.imported.length} key/TSV file(s)!`);
        openWizard();
        wizStep = 2;
        renderWizardStep();
      } else if (data.skipped && data.skipped.length) {
        toast(`Skipped: ${data.skipped[0].reason}`, "err");
      }
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // ------------------------------------------------------------------
  // Custom Forge Tab
  // ------------------------------------------------------------------
  let cfScanData = null;
  let cfSelectedIds = new Set();
  let cfBrowseTargetInput = null;
  let cfBrowseCurrentPath = "";

  function readCfOptions() {
    return {
      original_policy: $("cf-policy").value,
      backup_root: $("cf-backup-dir").value.trim() || null,
      include_subfolders: $("cf-recursive").checked,
      preserve_filenames: $("cf-opt-preserve").checked,
      process_archives: $("cf-opt-archives").checked,
      process_dlc_updates: $("cf-opt-dlc").checked,
      merge_psx_multidisc: $("cf-opt-psx-pbp").checked,
      generate_m3u: $("cf-opt-m3u").checked,
      merge_switch_bundles: $("cf-opt-switch").checked,
      organize_subfolders: $("cf-opt-subfolders").checked,
      systems_filter: [],
    };
  }

  function renderCfSummaryCard(res) {
    const card = $("cf-summary-card");
    if (!res) {
      card.classList.add("hidden");
      return;
    }
    if (res.error) {
      $("cf-summary-body").innerHTML = `<strong>Custom Forge Error:</strong> ${escapeHtml(res.error)}`;
      card.classList.remove("hidden");
      return;
    }
    const badge = res.cancelled ? "Cancelled" : res.failed_count > 0 ? "Completed with Errors" : "Forge Complete";
    const sysChips = Object.entries(res.per_system_counts || {})
      .map(([k, v]) => `<span class="badge badge-blue">${escapeHtml(k.toUpperCase())}: ${v}</span>`)
      .join(" ");
    const failedHtml = (res.failed_items || []).length
      ? `<details style="margin-top:6px"><summary>${res.failed_items.length} failed item(s)</summary><ul>${res.failed_items
          .map((f) => `<li><code>${escapeHtml(f.name)}</code>: ${escapeHtml(f.error)}</li>`)
          .join("")}</ul></details>`
      : "";
    $("cf-summary-body").innerHTML =
      `<div><strong>${badge}</strong> — ${res.forged_count} forged · ${res.failed_count} failed · ${res.cancelled_count} cancelled (${res.duration_seconds}s)</div>` +
      `<div style="margin-top:4px">${formatBytes(res.total_source_bytes)} → ${formatBytes(res.total_output_bytes)} · <strong>Saved ${formatBytes(res.total_bytes_saved)} (${res.percent_saved}%)</strong></div>` +
      (sysChips ? `<div style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap">${sysChips}</div>` : "") +
      (res.backup_dir ? `<div class="muted" style="margin-top:4px">Backup: <code>${escapeHtml(res.backup_dir)}</code></div>` : "") +
      failedHtml;
    card.classList.remove("hidden");
  }

  function renderCfTable() {
    const tbody = $("cf-tbody");
    if (!cfScanData) {
      tbody.innerHTML = '<tr><td colspan="7" class="empty-cell">No library scanned yet.</td></tr>';
      $("btn-cf-start").disabled = true;
      return;
    }
    $("cf-summary-pills").textContent =
      `${cfScanData.actionable_count} to forge • ${cfScanData.optimal_count} already optimal • ${cfScanData.skipped_count} skipped`;

    const selSys = $("cf-sys-filter");
    const curSys = selSys.value;
    const optsHtml = ['<option value="">All Systems</option>'].concat(
      (cfScanData.systems_present || []).map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s.toUpperCase())}</option>`)
    );
    selSys.innerHTML = optsHtml.join("");
    selSys.value = curSys;

    const est = cfScanData.disk_space || {};
    const warnEl = $("cf-space-warn");
    if (est.warning_message && !est.space_ok) {
      warnEl.textContent = `⚠ Disk Space Warning: ${est.warning_message}`;
      warnEl.classList.remove("hidden");
    } else {
      warnEl.classList.add("hidden");
    }
    if (est.backup_free_bytes) {
      $("cf-backup-free").textContent = `(${formatBytes(est.backup_free_bytes)} free)`;
    }

    const q = $("cf-search").value.trim().toLowerCase();
    const sysFlt = selSys.value.toLowerCase();
    const showAll = $("cf-show-all").checked;
    const filtered = (cfScanData.items || []).filter((it) => {
      if (!showAll && it.status !== "actionable") return false;
      if (sysFlt && (it.system_id || "").toLowerCase() !== sysFlt) return false;
      if (q && !it.display_name.toLowerCase().includes(q) && !it.rel_folder.toLowerCase().includes(q)) return false;
      return true;
    });

    if (!filtered.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="empty-cell">No items match the current filter.</td></tr>';
    } else {
      tbody.innerHTML = filtered
        .map((it) => {
          const isAct = it.status === "actionable";
          const checked = isAct && cfSelectedIds.has(it.item_id) ? "checked" : "";
          const chkHtml = isAct
            ? `<input type="checkbox" class="cf-item-chk" data-id="${escapeHtml(it.item_id)}" ${checked}>`
            : "";
          const badge = it.status === "actionable" ? "badge-blue" : it.status === "optimal" ? "badge-ok" : "badge-muted";
          const actionText = it.status === "skipped" ? it.skip_reason : it.planned_action;
          return (
            `<tr data-cf-row="${escapeHtml(it.item_id)}">` +
            `<td>${chkHtml}</td>` +
            `<td>${escapeHtml(it.display_name)}</td>` +
            `<td class="muted">${escapeHtml(it.rel_folder)}</td>` +
            `<td>${escapeHtml((it.system_id || "—").toUpperCase())}</td>` +
            `<td>${escapeHtml(actionText)}</td>` +
            `<td>${formatBytes(it.source_size_bytes)}</td>` +
            `<td class="cf-status-cell"><span class="badge ${badge}">${escapeHtml(it.status)}</span></td>` +
            `</tr>`
          );
        })
        .join("");

      tbody.querySelectorAll(".cf-item-chk").forEach((el) => {
        el.addEventListener("change", () => {
          const id = el.dataset.id;
          if (el.checked) cfSelectedIds.add(id);
          else cfSelectedIds.delete(id);
          $("btn-cf-start").disabled = cfSelectedIds.size === 0;
          $("btn-cf-start").textContent = cfSelectedIds.size ? `Start Forge (${cfSelectedIds.size})` : "Start Forge";
        });
      });
    }
    $("btn-cf-start").disabled = cfSelectedIds.size === 0;
    $("btn-cf-start").textContent = cfSelectedIds.size ? `Start Forge (${cfSelectedIds.size})` : "Start Forge";
  }

  async function loadCustomForgeStatus() {
    try {
      const st = await apiJson("/api/custom-forge/status");
      if (!$("cf-target-dir").value.trim() && st.default_target) {
        $("cf-target-dir").value = st.default_target;
      }
      if (st.scan) {
        cfScanData = st.scan;
        cfSelectedIds = new Set((st.scan.items || []).filter((i) => i.status === "actionable").map((i) => i.item_id));
        renderCfTable();
      }
      if (st.last_result) renderCfSummaryCard(st.last_result);
    } catch (err) {
      toast(err.message, "err");
    }
  }

  async function replanCustomForge() {
    if (!cfScanData) return;
    try {
      const updated = await apiJson("/api/custom-forge/replan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(readCfOptions()),
      });
      cfScanData = updated;
      cfSelectedIds = new Set((updated.items || []).filter((i) => i.status === "actionable").map((i) => i.item_id));
      renderCfTable();
    } catch (err) {
      toast(err.message, "err");
    }
  }

  async function openCfBrowser(inputEl) {
    cfBrowseTargetInput = inputEl;
    $("cf-browse-modal").classList.remove("hidden");
    await loadCfBrowseDir(inputEl.value.trim());
  }

  async function loadCfBrowseDir(dirPath) {
    try {
      const qs = dirPath ? `?path=${encodeURIComponent(dirPath)}` : "";
      const data = await apiJson(`/api/custom-forge/browse${qs}`);
      cfBrowseCurrentPath = data.path;
      $("cf-browse-path").textContent = data.path;
      $("btn-cf-browse-up").dataset.parent = data.parent || "";
      $("btn-cf-browse-up").disabled = !data.parent;
      const list = $("cf-browse-list");
      list.innerHTML = (data.dirs || []).length
        ? data.dirs
            .map(
              (d) =>
                `<div class="cf-dir-row" data-path="${escapeHtml(d.path)}" style="padding:6px 8px;cursor:pointer;border-bottom:1px solid var(--border)">📁 ${escapeHtml(d.name)}</div>`
            )
            .join("")
        : '<div class="muted" style="padding:8px">No subdirectories.</div>';
      list.querySelectorAll(".cf-dir-row").forEach((row) => {
        row.addEventListener("click", () => loadCfBrowseDir(row.dataset.path));
      });
    } catch (err) {
      toast(err.message, "err");
    }
  }

  $("btn-cf-browse-target").addEventListener("click", () => openCfBrowser($("cf-target-dir")));
  $("btn-cf-browse-backup").addEventListener("click", () => openCfBrowser($("cf-backup-dir")));
  $("btn-cf-browse-close").addEventListener("click", () => $("cf-browse-modal").classList.add("hidden"));
  $("btn-cf-browse-up").addEventListener("click", () => {
    const p = $("btn-cf-browse-up").dataset.parent;
    if (p) loadCfBrowseDir(p);
  });
  $("btn-cf-browse-select").addEventListener("click", () => {
    if (cfBrowseTargetInput && cfBrowseCurrentPath) {
      cfBrowseTargetInput.value = cfBrowseCurrentPath;
      if (cfBrowseTargetInput === $("cf-backup-dir")) replanCustomForge();
    }
    $("cf-browse-modal").classList.add("hidden");
  });

  $("btn-cf-scan").addEventListener("click", async () => {
    $("btn-cf-scan").disabled = true;
    $("btn-cf-cancel-scan").classList.remove("hidden");
    $("cf-progress-text").textContent = "Scanning library…";
    try {
      await apiJson("/api/custom-forge/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          target_dir: $("cf-target-dir").value.trim() || null,
          options: readCfOptions(),
        }),
      });
    } catch (err) {
      $("btn-cf-scan").disabled = false;
      $("btn-cf-cancel-scan").classList.add("hidden");
      toast(err.message, "err");
    }
  });

  $("btn-cf-cancel-scan").addEventListener("click", () => apiJson("/api/custom-forge/cancel", { method: "POST" }).catch(() => {}));
  $("btn-cf-cancel").addEventListener("click", () => apiJson("/api/custom-forge/cancel", { method: "POST" }).catch(() => {}));

  $("btn-cf-select-all").addEventListener("click", () => {
    if (!cfScanData) return;
    cfSelectedIds = new Set((cfScanData.items || []).filter((i) => i.status === "actionable").map((i) => i.item_id));
    renderCfTable();
  });
  $("btn-cf-select-none").addEventListener("click", () => {
    cfSelectedIds.clear();
    renderCfTable();
  });
  ["cf-search", "cf-sys-filter", "cf-group-by", "cf-show-all"].forEach((id) => {
    $(id).addEventListener("input", renderCfTable);
    $(id).addEventListener("change", renderCfTable);
  });
  ["cf-policy", "cf-backup-dir", "cf-opt-preserve", "cf-opt-archives", "cf-opt-dlc", "cf-opt-psx-pbp", "cf-opt-m3u", "cf-opt-switch", "cf-opt-subfolders"].forEach((id) => {
    $(id).addEventListener("change", replanCustomForge);
  });

  $("btn-cf-start").addEventListener("click", async () => {
    const ids = Array.from(cfSelectedIds);
    if (!ids.length) return;
    const opts = readCfOptions();
    let confirmDelete = false;
    if (opts.original_policy === "delete") {
      if (!window.confirm(`Permanently delete ${ids.length} original ROM(s) after verified conversion?`)) return;
      confirmDelete = true;
    }
    $("btn-cf-start").disabled = true;
    $("btn-cf-scan").disabled = true;
    $("btn-cf-cancel").classList.remove("hidden");
    $("cf-summary-card").classList.add("hidden");
    try {
      await apiJson("/api/custom-forge/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ item_ids: ids, options: opts, confirm_delete: confirmDelete }),
      });
    } catch (err) {
      $("btn-cf-start").disabled = false;
      $("btn-cf-scan").disabled = false;
      $("btn-cf-cancel").classList.add("hidden");
      toast(err.message, "err");
    }
  });

  // ------------------------------------------------------------------
  // Bootstrap & SSE Connection
  // ------------------------------------------------------------------
  let sseHadError = false;

  async function syncSnapshot() {
    const snap = await apiJson("/api/status");
    $("app-version").textContent = `v${snap.version}`;
    $("lbl-watch-dir").textContent = snap.paths.watch_dir;
    $("lbl-lib-dir").textContent = snap.paths.library_root;
    activityRows = snap.activity || [];
    renderActivity();
    $("live-log").innerHTML = "";
    (snap.logs || []).forEach(appendLog);
    renderStatus(snap);
    return snap;
  }

  function connectSSE() {
    const es = new EventSource("/api/events");
    es.onopen = () => {
      if (sseHadError) {
        sseHadError = false;
        syncSnapshot().catch(() => {});
      }
    };
    es.addEventListener("state", (ev) => renderStatus(JSON.parse(ev.data)));
    es.addEventListener("forge_progress", (ev) => renderForgeProgress(JSON.parse(ev.data)));
    es.addEventListener("custom_forge_scan_progress", (ev) => {
      const p = JSON.parse(ev.data);
      $("cf-progress-text").textContent = `Scanning… ${p.files_scanned || 0} file(s) (${p.current_file || ""})`;
    });
    es.addEventListener("custom_forge_scan_done", (ev) => {
      const data = JSON.parse(ev.data);
      $("btn-cf-scan").disabled = false;
      $("btn-cf-cancel-scan").classList.add("hidden");
      if (data.error) {
        $("cf-progress-text").textContent = `Scan failed: ${data.error}`;
        toast(data.error, "err");
        return;
      }
      cfScanData = data;
      cfSelectedIds = new Set((data.items || []).filter((i) => i.status === "actionable").map((i) => i.item_id));
      renderCfTable();
      $("cf-progress-text").textContent = `Scan complete — ${data.actionable_count} item(s) ready to forge.`;
    });
    es.addEventListener("custom_forge_progress", (ev) => {
      const p = JSON.parse(ev.data);
      const pct = Math.min(100, Math.max(0, Number(p.overall_percent || 0)));
      $("cf-progress-bar").style.width = `${pct.toFixed(1)}%`;
      const det = p.tool_detail ? ` (${p.tool_detail})` : "";
      $("cf-progress-text").textContent = `${p.current_index || 0}/${p.total_items || 0} · ${p.current_label || ""}${det}`;
      if (p.bytes_saved > 0) {
        $("cf-saved-pill").textContent = `Saved ${formatBytes(p.bytes_saved)}`;
        $("cf-saved-pill").classList.remove("hidden");
      }
    });
    es.addEventListener("custom_forge_item", (ev) => {
      const r = JSON.parse(ev.data);
      const row = document.querySelector(`tr[data-cf-row="${CSS.escape(r.item_id)}"] .cf-status-cell`);
      if (row) {
        const cls = r.status === "forged" ? "badge-ok" : r.status === "failed" ? "badge-err" : "badge-warn";
        const extra = r.status === "forged" && r.bytes_saved > 0 ? ` (-${formatBytes(r.bytes_saved)})` : "";
        row.innerHTML = `<span class="badge ${cls}" title="${escapeHtml(r.error || r.message || "")}">${escapeHtml(r.status + extra)}</span>`;
      }
    });
    es.addEventListener("custom_forge_done", (ev) => {
      const res = JSON.parse(ev.data);
      $("btn-cf-scan").disabled = false;
      $("btn-cf-start").disabled = cfSelectedIds.size === 0;
      $("btn-cf-cancel").classList.add("hidden");
      $("cf-progress-bar").style.width = res.cancelled ? $("cf-progress-bar").style.width : "100%";
      $("cf-progress-text").textContent = res.error ? `Error: ${res.error}` : "Custom Forge finished.";
      renderCfSummaryCard(res);
    });
    es.addEventListener("log", (ev) => appendLog(JSON.parse(ev.data)));
    es.addEventListener("logs_cleared", () => { $("live-log").innerHTML = ""; });
    es.addEventListener("activity", (ev) => {
      activityRows.unshift(JSON.parse(ev.data));
      renderActivity();
    });
    es.addEventListener("activity_update", (ev) => {
      const updated = JSON.parse(ev.data);
      const idx = activityRows.findIndex((r) => r.id === updated.id);
      if (idx >= 0) activityRows[idx] = updated;
      else activityRows.unshift(updated);
      renderActivity();
    });
    es.onerror = () => {
      sseHadError = true;
      es.close();
      setTimeout(connectSSE, 3000);
    };
  }

  async function init() {
    try {
      await syncSnapshot();
      connectSSE();
      try {
        if (!localStorage.getItem("volundr_web_setup_done")) {
          openWizard();
        }
      } catch (_) {}
    } catch (err) {
      toast(`Failed to load status: ${err.message}`, "err");
    }
  }

  init();
})();
