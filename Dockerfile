# ==============================================================================
# Völundr — Automatic ROM Forge (Lean Production NAS / Unraid Container)
# ==============================================================================
# Uses pinned Fedora 42 for native headless `dolphin-emu-tool`, `mame-tools`,
# and `dotnet-runtime-10.0`, paired with SHA-256 verified prebuilt Linux x64
# binaries from `YoungLordAce/volundr-tools` (zero local C++ compile stage).
# ==============================================================================
FROM fedora:42

LABEL org.opencontainers.image.title="Völundr" \
      org.opencontainers.image.description="Automatic ROM Forge — binary-first ROM ingestion, compression, and Syncthing-safe NAS routing across 49 consoles." \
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
    PUID=1000 \
    PGID=1000 \
    UMASK=002

# 1. Lean runtime packages (weak deps disabled to keep image small):
#    - python3 + python3-pip (Völundr runtime)
#    - mame-tools (chdman) & dolphin-emu-tool (headless dolphin-tool)
#    - dotnet-runtime-10.0 (for prebuilt PSXPackager)
#    - tzdata (TZ env support) & util-linux (setpriv for PUID/PGID privilege drop)
RUN dnf install -y --setopt=install_weak_deps=False \
        python3 \
        python3-pip \
        mame-tools \
        dolphin-emu-tool \
        dotnet-runtime-10.0 \
        tzdata \
        util-linux \
        ca-certificates \
    && dnf clean all \
    && rm -rf /var/cache/dnf /var/cache/libdnf5

WORKDIR /app

# 2. Fetch & SHA-256 verify all 7 prebuilt Linux tools from `volundr-tools`:
#    7zz, psxpackager, squirrel (standalone PyInstaller), zarchive, cdecrypt, pkg2zip, xdelta3
COPY docker/install_tools.py /app/docker/install_tools.py
RUN ARCH_KEY="x64"; \
    if [ "$TARGETARCH" = "arm64" ]; then ARCH_KEY="arm64"; fi; \
    python3 /app/docker/install_tools.py \
        --manifest-url "$VOLUNDR_TOOLS_MANIFEST_URL" \
        --arch "$ARCH_KEY" \
        --tools-root /opt/volundr-tools \
        --bin-dir /usr/local/bin \
    && chmod -R a+rX /opt/volundr-tools \
    && chmod -R a+rwX /opt/volundr-tools/nscb/ztools

# 3. Install lean Völundr Python dependencies into isolated venv
COPY requirements.txt /app/requirements.txt
RUN python3 -m venv /app/.venv \
    && /app/.venv/bin/pip install --no-cache-dir --upgrade pip \
    && /app/.venv/bin/pip install --no-cache-dir -r /app/requirements.txt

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

VOLUME ["/config", "/drop", "/library", "/processed", "/quarantine"]

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["watch"]
