#!/bin/sh
# OK-EF Headless Cloud Container Entrypoint
set -eu

cd "${APP_DIR:-/app}"

mkdir -p /app/configs /app/cache/playwright_headless /app/logs

DEVICES_CFG="/app/configs/devices.json"
if [ ! -f "$DEVICES_CFG" ]; then
    echo "[entrypoint] First boot: initializing default browser device config..."
    cat > "$DEVICES_CFG" <<'JSON'
{
  "preferred": "browser",
  "pc_full_path": "",
  "capture": "browser",
  "selected_exe": "",
  "selected_hwnd": 0,
  "interaction": "BrowserInteraction"
}
JSON
fi

echo "[entrypoint] Starting OK-EF Headless Cloud Server on ${OKEF_HOST:-0.0.0.0}:${OKEF_PORT:-5076}..."
exec python main_headless.py --serve --host "${OKEF_HOST:-0.0.0.0}" --port "${OKEF_PORT:-5076}"
