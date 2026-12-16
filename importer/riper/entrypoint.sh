#!/bin/sh
# Start the ripper (browser) alongside the importer.
#
# Headed Chromium needs a display. In this headless container we provide one
# with Xvfb, generate a per-boot bearer token for the loopback ripper API,
# start the ripper service, and supervise both the ripper and the Python app.
set -eu

RIPPER_PORT="${RIPPER_PORT:-4535}"
RIPPER_PROFILE="${RIPPER_PROFILE:-/buffer/riper-profile}"
RIPPER_WORK_ROOT="${RIPPER_WORK_ROOT:-/buffer/url}"
if [ -z "${RIPPER_TOKEN:-}" ]; then
    RIPPER_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(24))')"
fi
export RIPPER_PORT RIPPER_PROFILE RIPPER_WORK_ROOT RIPPER_TOKEN
export RIPPER_URL="http://127.0.0.1:${RIPPER_PORT}"

XVFB_PID=""
if [ -z "${DISPLAY:-}" ]; then
    # Clean stale X11 locks left behind if the container was previously killed.
    rm -f /tmp/.X99-lock /tmp/.X11-unix/X99
    Xvfb :99 -screen 0 1366x900x24 -nolisten tcp &
    XVFB_PID=$!
    DISPLAY=:99
    export DISPLAY
    sleep 1
    if ! kill -0 "$XVFB_PID" 2>/dev/null; then
        echo "[entrypoint] Xvfb failed to start" >&2
        exit 1
    fi
fi

node /app/riper/server.js &
RIPPER_PID=$!

# Wait for the ripper to answer (its browser launches lazily on the first rip).
i=0
healthy=0
while [ "$i" -lt 30 ]; do
    if ! kill -0 "$RIPPER_PID" 2>/dev/null; then
        echo "[entrypoint] ripper exited prematurely" >&2
        [ -n "$XVFB_PID" ] && kill "$XVFB_PID" 2>/dev/null || true
        exit 1
    fi
    if curl -sf "${RIPPER_URL}/health" >/dev/null 2>&1; then
        healthy=1
        break
    fi
    i=$((i + 1))
    sleep 1
done

if [ "$healthy" -ne 1 ]; then
    echo "[entrypoint] ripper did not become healthy within 30s" >&2
    kill "$RIPPER_PID" ${XVFB_PID:+"$XVFB_PID"} 2>/dev/null || true
    exit 1
fi

python /app/app.py &
APP_PID=$!

cleanup() {
    kill "$APP_PID" "$RIPPER_PID" ${XVFB_PID:+"$XVFB_PID"} 2>/dev/null || true
    wait 2>/dev/null || true
}
trap 'cleanup; exit 0' TERM INT

while kill -0 "$APP_PID" 2>/dev/null && kill -0 "$RIPPER_PID" 2>/dev/null; do
    sleep 2 &
    wait $! 2>/dev/null || true
done

if ! kill -0 "$APP_PID" 2>/dev/null; then
    echo "[entrypoint] importer app exited; stopping container" >&2
else
    echo "[entrypoint] ripper exited; stopping container" >&2
fi
cleanup
exit 1
