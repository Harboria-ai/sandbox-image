# syntax=docker/dockerfile:1@sha256:4edf897a3ffa55b89f906fc8cc78afdb3f1834cc9c7083565e611a8a7d5fe99e
ARG UBUNTU_IMAGE=ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd
FROM ${UBUNTU_IMAGE} AS assets
ARG TARGETARCH
ARG APT_REFRESH
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends ca-certificates curl xz-utils \
    && rm -rf /var/lib/apt/lists/*
COPY downloads.env install-assets.sh /build/
RUN sh /build/install-assets.sh "$TARGETARCH"

FROM assets AS browser
ENV PATH=/opt/node/bin:$PATH PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts \
    && node node_modules/playwright/cli.js install --only-shell chromium \
    && npm prune --omit=dev --ignore-scripts \
    && node -e "require('sharp'); require('esbuild').transformSync('1')"

# Keep venv creation and its wheel bootstrap packages out of the runtime.
FROM ${UBUNTU_IMAGE} AS python
ARG APT_REFRESH
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends ca-certificates python3-venv \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /usr/local/share/sandbox/requirements.txt
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --require-hashes --only-binary=:all: -r /usr/local/share/sandbox/requirements.txt \
    && /opt/venv/bin/pip check \
    && /opt/venv/bin/python -m pip uninstall -y pip setuptools wheel

FROM ${UBUNTU_IMAGE} AS runtime
ARG APT_REFRESH
ARG TARGETARCH
ENV PATH=/opt/venv/bin:$PATH \
    LANG=C.UTF-8 \
    MPLBACKEND=Agg \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HYPERFRAMES_BROWSER_PATH=/usr/local/bin/chromium \
    HYPERFRAMES_NO_TELEMETRY=1 \
    HYPERFRAMES_NO_UPDATE_CHECK=1 \
    HYPERFRAMES_NO_AUTO_INSTALL=1 \
    HYPERFRAMES_NO_OPTIONAL_INSTALL=1 \
    HYPERFRAMES_SKIP_SKILLS=1 \
    DO_NOT_TRACK=1 \
    AGENT_BROWSER_EXECUTABLE_PATH=/usr/local/bin/chromium \
    AGENT_BROWSER_SKILLS_DIR=/opt/agent-browser-skills \
    AGENT_BROWSER_CONTENT_BOUNDARIES=1 \
    AGENT_BROWSER_MAX_OUTPUT=50000 \
    AGENT_BROWSER_CONFIRM_ACTIONS=eval,download \
    AGENT_BROWSER_DOWNLOAD_PATH=/tmp/downloads \
    AGENT_BROWSER_IDLE_TIMEOUT_MS=300000
RUN --mount=type=bind,source=install-ffmpeg.sh,target=/build/install-ffmpeg.sh \
    --mount=type=bind,source=downloads.env,target=/build/downloads.env \
    sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/ubuntu.sources \
    && apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    ca-certificates python3 poppler-utils fontconfig \
    curl wget jq file unzip zip xz-utils bzip2 sqlite3 netcat-openbsd \
    ripgrep fd-find zstd xxd bsdextrautils less tree patch bc bind9-dnsutils iproute2 \
    fonts-liberation fonts-crosextra-carlito fonts-dejavu-core fonts-noto-core \
    fonts-noto-color-emoji fonts-noto-cjk \
    libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 \
    libcairo2 libcups2t64 libdbus-1-3 libdrm2 libgbm1 libglib2.0-0t64 \
    libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 \
    libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2 \
    && ln -s /usr/bin/fdfind /usr/local/bin/fd \
    && sh /build/install-ffmpeg.sh "$TARGETARCH" \
    && rm -rf /var/lib/apt/lists/*
# Chromium's headless dependencies from the pinned playwright-core 1.64.0.
# Its install-deps also adds Xvfb and desktop fonts, which are not needed here.
# Keep npm, Corepack and Playwright's installer out of the runtime.
COPY --from=assets /opt/node/bin/node /usr/local/bin/node
COPY --from=assets /opt/node/LICENSE /usr/local/share/licenses/node/LICENSE
COPY requirements.txt /usr/local/share/sandbox/requirements.txt
COPY --from=python /opt/venv /opt/venv
COPY --from=browser /build/node_modules /opt/hyperframes/node_modules
COPY package.json package-lock.json /opt/hyperframes/
# Headless Shell excludes the proprietary Widevine CDM bundled with full Chrome for Testing.
COPY --from=browser /opt/playwright/chromium_headless_shell-1248 /opt/chromium
COPY --from=assets /usr/local/bin/agent-browser /usr/local/libexec/agent-browser
COPY --from=assets /opt/agent-browser-skills /opt/agent-browser-skills
COPY --from=assets /usr/local/share/licenses/agent-browser /usr/local/share/licenses/agent-browser
# OpenSandbox starts the processes itself. Ubuntu's Pebble supervisor is unused.
RUN rm -f /usr/bin/pebble \
    && chrome="$(find /opt/chromium -type f -name chrome-headless-shell -print -quit)" \
    && test -n "$chrome" && ln -s "$chrome" /usr/local/bin/chromium \
    && ln -s /opt/hyperframes/node_modules/.bin/hyperframes /usr/local/libexec/hyperframes \
    && groupadd --gid 10001 sandbox && useradd --uid 10001 --gid sandbox --create-home sandbox \
    && mkdir -p /opt/skill /opt/skills /tmp/downloads \
    && chown sandbox:sandbox /opt/skill /opt/skills /tmp/downloads
# /tmp is the conversation volume. Scope TMPDIR to the two browser launchers
# so interrupted renders and sessions leave their profiles in the container.
RUN install -d -m 0700 -o sandbox -g sandbox /opt/browser-tmp \
    && for tool in agent-browser hyperframes; do \
        printf '#!/bin/sh\nexport TMPDIR=/opt/browser-tmp\nexec /usr/local/libexec/%s "$@"\n' "$tool" \
          > "/usr/local/bin/$tool" && chmod 0755 "/usr/local/bin/$tool" || exit 1; \
    done \
    && dpkg-query -W -f='${Package}\t${Version}\n' > /usr/local/share/sandbox/os-packages.tsv \
    && fc-cache -f
ARG IMAGE_VERSION=0.5.0
RUN --network=none --mount=type=bind,source=build-capabilities.py,target=/build/capabilities.py \
    python3 -I /build/capabilities.py "$IMAGE_VERSION" "$TARGETARCH" > /usr/local/share/sandbox/capabilities.json
COPY --chmod=0755 sandbox-info /usr/local/bin/sandbox-info
ARG SOURCE_REVISION
LABEL org.opencontainers.image.source="https://github.com/Harboria-ai/sandbox-image" \
      org.opencontainers.image.title="Harboria agent sandbox" \
      org.opencontainers.image.version="${IMAGE_VERSION}" \
      org.opencontainers.image.revision="${SOURCE_REVISION}" \
      keep-on-prune="true"
USER sandbox
WORKDIR /tmp
CMD ["/bin/sh"]
