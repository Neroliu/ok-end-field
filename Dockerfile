# OK-EF (ok-end-field) Headless Cloud Gaming Container (Linux)
#
# Zero-invasion plugin deployment: runs ok-end-field with Headless Chromium
# against https://endfield.hypergryph.com/cloud and exposes Web Console + REST API on :5076.
#
# Build: docker build -t ok-ef-headless .
# Run:   docker compose up -d --build

FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    OKEF_HOST=0.0.0.0 \
    OKEF_PORT=5076 \
    OKEF_HEADLESS=true \
    OKEF_MUTE_AUDIO=true \
    OKEF_BROWSER_PATH=/usr/bin/chromium \
    TZ=Asia/Shanghai

# System Chromium + CJK fonts (required for Chinese cloud game UI & OCR) + OpenCV/ONNX/OpenVINO libs + tini
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        chromium \
        fonts-noto-cjk \
        libatomic1 \
        libgl1 \
        libglib2.0-0 \
        libgomp1 \
        libnss3 \
        libatk1.0-0 \
        libatk-bridge2.0-0 \
        libcups2 \
        libdrm2 \
        libxkbcommon0 \
        libxcomposite1 \
        libxdamage1 \
        libxfixes3 \
        libxrandr2 \
        libgbm1 \
        libasound2 \
        tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install cross-platform headless dependencies + ok-script==2.0.22 without Windows/Qt GUI packages
COPY plugins/headless_cloud/requirements.txt /tmp/requirements-headless.txt
RUN pip install --no-cache-dir -r /tmp/requirements-headless.txt \
    && pip install --no-cache-dir --no-deps ok-script==2.0.22 \
    && rm -f /tmp/requirements-headless.txt

# Copy repository source, assets (including nav-grid-data), icons, i18n, and headless plugin
COPY main_headless.py ./
COPY src ./src
COPY assets ./assets
COPY icons ./icons
COPY i18n ./i18n
COPY plugins ./plugins

COPY scripts/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# Persistent volumes: task & plugin configs, Chromium login profiles, and logs/screenshots
VOLUME ["/app/configs", "/app/cache/playwright_headless", "/app/logs"]

EXPOSE 5076

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]
