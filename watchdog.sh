#!/bin/bash
# Watchdog for tt-explorer server — restarts on crash
cd /home/user/snippet
while true; do
    echo "[$(date)] Starting tt-explorer on port 8088..."
    python3 server.py 8088 >> /tmp/tt-explorer.log 2>&1
    echo "[$(date)] Server exited, restarting in 3s..."
    sleep 3
done
