#!/bin/sh
# ==============================================================================
# Völundr Docker Entrypoint
#   - Auto-seeds /config/config.toml on first boot
#   - Applies PUID / PGID / UMASK for Unraid, Synology, TrueNAS & Linux NAS hosts
#   - Preserves full CLI functionality (`volundr doctor`, `scan`, `watch`, etc.)
# ==============================================================================
set -eu

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
UMASK_VAL="${UMASK:-002}"
VOLUNDR_CONFIG="${VOLUNDR_CONFIG:-/config/config.toml}"
export VOLUNDR_CONFIG

umask "$UMASK_VAL"

# 1. Ensure runtime directories & first-boot config exist
mkdir -p \
    /config \
    /config/tools/nscb/ztools \
    /config/tools/3ds \
    /config/tools/psvita \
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

# 2. Resolve command arguments
#    - Default CMD `watch` (or empty) runs `volundr watch`
#    - Passing a known Völundr subcommand (doctor, scan, watch, inspect, process, patch, sync-mods, web)
#      invokes `/usr/local/bin/volundr <subcommand ...>`
if [ "$#" -eq 0 ]; then
    set -- watch
fi

case "$1" in
    doctor|inspect|process|scan|watch|patch|sync-mods|web|--help|-h|--version)
        set -- /usr/local/bin/volundr "$@"
        ;;
esac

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
        /drop \
        /staging \
        /processed \
        /quarantine \
        /tmp/dotnet_bundle 2>/dev/null || true

    if [ -f "$VOLUNDR_CONFIG" ]; then
        chown "${PUID}:${PGID}" "$VOLUNDR_CONFIG" 2>/dev/null || true
    fi

    # Allow squirrel to auto-sync keys.txt beside its binary
    if [ -d /opt/volundr-tools/nscb/ztools ]; then
        chown -R "${PUID}:${PGID}" /opt/volundr-tools/nscb/ztools 2>/dev/null || true
    fi

    if command -v setpriv >/dev/null 2>&1; then
        exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
    fi
fi

exec "$@"
