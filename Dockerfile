# ==============================================================================
# Völundr — Automatic ROM Forge (Lean Production NAS / Unraid Container)
# ==============================================================================
# Uses pinned Fedora 42 for native headless `dolphin-emu-tool`, `mame-tools`,
# and `dotnet-runtime-10.0`, paired with SHA-256 verified prebuilt Linux x64
# binaries from `YoungLordAce/volundr-tools` (zero local C++ compile stage).
# Includes the native Web UI on port 8787 (set VOLUNDR_WEB_ENABLED=false for
# pure headless CLI watch mode).
# ==============================================================================
FROM fedora:42

LABEL org.opencontainers.image.title="Völundr" \
      org.opencontainers.image.description="Automatic ROM Forge — drop raw ROM archives in, forge emulator-ready games automatically." \
      org.opencontainers.image.source="https://github.com/YoungLordAce/volundr" \
      org.opencontainers.image.url="https://younglordace.github.io/volundr/" \
      org.opencontainers.image.licenses="GPL-3.0-only"

ARG VOLUNDR_TOOLS_MANIFEST_URL="https://github.com/YoungLordAce/volundr-tools/releases/latest/download/manifest.json"
ARG TARGETARCH="amd64"

ENV PYTHONUNBUFFERED=1 \
    DOTNET_ROLL_FORWARD=LatestMajor \
    DOTNET_BUNDLE_EXTRACT_BASE_DIR=/tmp/dotnet_bundle \
    HOME=/tmp \
    VOLUNDR_CONFIG=/config/config.toml \
    VOLUNDR_WEB_ENABLED=true \
    VOLUNDR_PORT=8787 \
    VOLUNDR_AUTO_WATCH=true \
    PUID=1000 \
    PGID=1000 \
    UMASK=002

# 1. Lean runtime packages (weak deps disabled to keep image small):
#    - python3 + python3-pip (Völundr runtime + Web UI)
#    - mame-tools (chdman) & dolphin-emu-tool (headless dolphin-tool)
#    - dotnet-runtime-10.0 (for prebuilt PSXPackager)
#    - tzdata (TZ env support) & util-linux (setpriv for PUID/PGID privilege drop)
RUN dnf install -y --setopt=install_weak_deps=False \
        python3 \
        python3-pip \
        mame-tools \
        dolphin-emu-tool \
        dotnet-runtime-10.0 \
        libicu \
        tzdata \
        util-linux \
        ca-certificates \
    && dnf clean all \
    && rm -rf /var/cache/dnf /var/cache/libdnf5

WORKDIR /app

# 2. Fetch & SHA-256 verify prebuilt Linux tools from `volundr-tools`:
#    7zz, psxpackager, squirrel (standalone PyInstaller), zarchive, cdecrypt, pkg2zip, xdelta3, ps3dec
ARG VOLUNDR_TOOLS_BUILD_ID=""
COPY docker/install_tools.py /app/docker/install_tools.py
RUN echo "volundr-tools build: ${VOLUNDR_TOOLS_BUILD_ID:-latest}" \
    && ARCH_KEY="x64"; \
    if [ "$TARGETARCH" = "arm64" ]; then ARCH_KEY="arm64"; fi; \
    python3 /app/docker/install_tools.py \
        --manifest-url "$VOLUNDR_TOOLS_MANIFEST_URL" \
        --arch "$ARCH_KEY" \
        --tools-root /opt/volundr-tools \
        --bin-dir /usr/local/bin \
    && chmod -R a+rX /opt/volundr-tools \
    && chmod -R a+rwX /opt/volundr-tools/nscb

# 3. Install lean Völundr Python + Web UI dependencies into isolated venv
COPY requirements.txt requirements-web.txt /app/
RUN python3 -m venv /app/.venv \
    && /app/.venv/bin/pip install --no-cache-dir --upgrade pip \
    && /app/.venv/bin/pip install --no-cache-dir -r /app/requirements.txt -r /app/requirements-web.txt

# 4. Copy application source, default configs, and Docker entrypoint
COPY main.py config.example.toml config.docker.example.toml /app/
COPY src /app/src
COPY docker/entrypoint.sh /app/docker/entrypoint.sh

# Normalize LF endings (safe even if built from a Windows CRLF checkout) & install `volundr` CLI wrapper
RUN sed -i 's/\r$//' /app/docker/entrypoint.sh \
    && chmod 755 /app/docker/entrypoint.sh \
    && printf '#!/bin/sh\nexec /app/.venv/bin/python /app/main.py "$@"\n' > /usr/local/bin/volundr \
    && chmod 755 /usr/local/bin/volundr \
    && mkdir -p /config /drop /staging /processed /quarantine /library /tmp/dotnet_bundle \
    && chmod 777 /tmp/dotnet_bundle

EXPOSE 8787
VOLUME ["/config", "/drop", "/library", "/processed", "/quarantine"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD /app/.venv/bin/python -c "import os, sys, urllib.request; \
        (sys.exit(0) if os.environ.get('VOLUNDR_WEB_ENABLED','true').strip().lower() in ('0','false','no','off') \
        else urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"VOLUNDR_PORT\",\"8787\")}/api/health', timeout=4))"

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["start"]
