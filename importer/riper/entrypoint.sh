#!/bin/sh
# Start the ripper (browser) alongside the importer.
#
# Headed Chromium needs a display. In this headless container we provide one
# with Xvfb, then start the ripper service on loopback and hand off to the
# importer, which calls the ripper over http://127.0.0.1:4535.

RIPPER_PORT="${RIPPER_PORT:-4535}"
RIPPER_PROFILE="${RIPPER_PROFILE:-/buffer/riper-profile}"
export RIPPER_PORT RIPPER_PROFILE RIPPER_URL="http://127.0.0.1:${RIPPER_PORT}"

if [ -z "${DISPLAY:-}" ]; then
    Xvfb :99 -screen 0 1366x900x24 -nolisten tcp &
    DISPLAY=:99
    export DISPLAY
    sleep 1
fi

node /app/riper/server.js &
RIPPER_PID=$!

# Wait for the ripper to answer (its browser launches lazily on the first rip).
i=0
while [ "$i" -lt 30 ]; do
    if curl -sf "${RIPPER_URL}/health" >/dev/null 2>&1; then
        break
    fi
    i=$((i + 1))
    sleep 1
done

exec python /app/app.py
