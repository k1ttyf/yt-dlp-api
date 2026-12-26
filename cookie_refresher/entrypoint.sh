#!/bin/sh
set -eu

export DISPLAY="${DISPLAY:-:99}"
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 2>/dev/null || true

# 1. Start virtual desktop display so Chromium runs in real headed GUI mode
Xvfb "${DISPLAY}" -screen 0 1280x800x24 -ac +extension GLX +render -noreset >/dev/null 2>&1 &
sleep 1

# 2. Lightweight window manager for proper window focus and sizing
fluxbox >/dev/null 2>&1 &

# 3. Local-only VNC + noVNC web viewer (bound on host to 127.0.0.1:6080 for SSH tunnel use)
x11vnc -display "${DISPLAY}" -forever -shared -nopw -rfbport 5900 -localhost >/dev/null 2>&1 &
websockify --web=/usr/share/novnc/ 0.0.0.0:6080 127.0.0.1:5900 >/dev/null 2>&1 &

# 4. Run the cookie refresher API & scheduler
exec python -m uvicorn cookie_refresher.server:app --host 0.0.0.0 --port "${REFRESHER_PORT:-8085}"
