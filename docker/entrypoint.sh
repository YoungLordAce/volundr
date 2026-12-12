#!/bin/sh
# ==============================================================================
# Völundr Docker Entrypoint
#   - Auto-seeds /config/config.toml on first boot
#   - Applies PUID / PGID / UMASK for Unraid, Synology, TrueNAS & Linux NAS hosts
#   - Launches Web UI on VOLUNDR_PORT (default 8787) or headless `watch` when
#     VOLUNDR_WEB_ENABLED=false, while preserving all CLI subcommands
# ==============================================================================
set -eu

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
UMASK_VAL="${UMASK:-002}"
VOLUNDR_CONFIG="${VOLUNDR_CONFIG:-/config/config.toml}"
VOLUNDR_WEB_ENABLED="${VOLUNDR_WEB_ENABLED:-true}"
VOLUNDR_PORT="${VOLUNDR_PORT:-8787}"
export VOLUNDR_CONFIG VOLUNDR_WEB_ENABLED VOLUNDR_PORT

umask "$UMASK_VAL"

# 1. Ensure runtime directories & first-boot config exist
mkdir -p \
    /config \
    /config/tools/nscb/ztools \
    /config/tools/3ds \
    /config/tools/psvita \
    /config/tools/ps3/dkeys \
    /drop \
    /staging \
    /processed \
    /quarantine \
    /tmp/dotnet_bundle

if [ ! -f "$VOLUNDR_CONFIG" ] && [ -f /app/config.docker.example.toml ]; then
    echo "[volundr] First boot: creating default config at ${VOLUNDR_CONFIG}"
    mkdir -p "$(dirname "$VOLUNDR_CONFIG")"
    cp /app/config.docker.example.toml "$VOLUNDR_CONFIG"
fi

# Keep staging & temporary files off docker.img (especially on Unraid)
ROOT_DEV="$(stat -c %d / 2>/dev/null || true)"
STAGING_DEV="$(stat -c %d /staging 2>/dev/null || true)"
ACTIVE_STAGING="/staging"

if [ -n "${VOLUNDR_STAGING_DIR:-}" ]; then
    ACTIVE_STAGING="$VOLUNDR_STAGING_DIR"
elif [ -n "$ROOT_DEV" ] && [ -n "$STAGING_DEV" ] && [ "$ROOT_DEV" = "$STAGING_DEV" ]; then
    for cand in /processed /quarantine /library /drop; do
        CAND_DEV="$(stat -c %d "$cand" 2>/dev/null || true)"
        if [ -n "$CAND_DEV" ] && [ "$CAND_DEV" != "$ROOT_DEV" ]; then
            ACTIVE_STAGING="${cand}/.volundr_staging"
            VOLUNDR_STAGING_DIR="$ACTIVE_STAGING"
            export VOLUNDR_STAGING_DIR
            echo "[volundr] /staging is not bind-mounted — auto-redirecting staging & TMPDIR to ${ACTIVE_STAGING} to protect docker.img. (Mount a fast SSD/NVMe host folder to /staging for best performance.)"
            break
        fi
    done
    if [ "$ACTIVE_STAGING" = "/staging" ]; then
        echo "[volundr] WARNING: No host-mounted volume found for staging fallback — /staging will use container space (docker.img). Mount a host folder to /staging."
    fi
fi

mkdir -p "${ACTIVE_STAGING}/.tmp/dotnet_bundle"
# Sweep stale PyInstaller `_MEI*` or orphaned temp entries inside `${ACTIVE_STAGING}/.tmp` on boot
for tmp_entry in "${ACTIVE_STAGING}/.tmp"/* "${ACTIVE_STAGING}/.tmp"/.*; do
    base_name="$(basename "$tmp_entry")"
    case "$base_name" in
        .|..|'*'|'.*'|dotnet_bundle)
            continue
            ;;
    esac
    if [ -e "$tmp_entry" ]; then
        rm -rf "$tmp_entry" 2>/dev/null || true
    fi
done

if [ -z "${TMPDIR:-}" ]; then
    TMPDIR="${ACTIVE_STAGING}/.tmp"
    TEMP="$TMPDIR"
    TMP="$TMPDIR"
    DOTNET_BUNDLE_EXTRACT_BASE_DIR="${TMPDIR}/dotnet_bundle"
    export TMPDIR TEMP TMP DOTNET_BUNDLE_EXTRACT_BASE_DIR
fi

# 2. Resolve command arguments
#    - Default CMD `start` (or empty) launches Web UI unless VOLUNDR_WEB_ENABLED=false
#    - Any Völundr CLI subcommand invokes `/usr/local/bin/volundr <subcommand ...>`
if [ "$#" -eq 0 ] || [ "$1" = "start" ]; then
    case "$(printf '%s' "$VOLUNDR_WEB_ENABLED" | tr '[:upper:]' '[:lower:]')" in
        0|false|no|off)
            set -- /usr/local/bin/volundr watch
            ;;
        *)
            set -- /usr/local/bin/volundr web --host 0.0.0.0 --port "$VOLUNDR_PORT"
            ;;
    esac
else
    case "$1" in
        doctor|inspect|process|scan|watch|patch|sync-mods|custom-forge|web|--help|-h|--version)
            set -- /usr/local/bin/volundr "$@"
            ;;
    esac
fi

# 3. Drop privileges to PUID:PGID when started as root (skip if container already runs non-root)
if [ "$(id -u)" -eq 0 ]; then
    # Ensure writable paths are owned by PUID:PGID (never recursively chown /library!)
    chown "${PUID}:${PGID}" \
        /config \
        /config/tools \
        /config/tools/nscb \
        /config/tools/nscb/ztools \
        /config/tools/3ds \
        /config/tools/psvita \
        /config/tools/ps3 \
        /config/tools/ps3/dkeys \
        /drop \
        /staging \
        /processed \
        /quarantine \
        /tmp/dotnet_bundle 2>/dev/null || true

    if [ -d "$ACTIVE_STAGING" ]; then
        chown "${PUID}:${PGID}" \
            "$ACTIVE_STAGING" \
            "${ACTIVE_STAGING}/.tmp" \
            "${ACTIVE_STAGING}/.tmp/dotnet_bundle" 2>/dev/null || true
    fi

    if [ -f "$VOLUNDR_CONFIG" ]; then
        chown "${PUID}:${PGID}" "$VOLUNDR_CONFIG" 2>/dev/null || true
    fi

    # Allow squirrel to auto-sync keys.txt (ztools/) and cache nutdb.json (zconfig/DB/)
    if [ -d /opt/volundr-tools/nscb ]; then
        chown -R "${PUID}:${PGID}" /opt/volundr-tools/nscb 2>/dev/null || true
    fi

    if command -v setpriv >/dev/null 2>&1; then
        exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
    fi
fi

exec "$@"
