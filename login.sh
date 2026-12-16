#!/usr/bin/env bash
# Buka Chromium (headed) di layar virtual :99 untuk login manual.
# Fallback CLI; cara utama adalah POST /api/session/login/start lalu /finish.
# Lihat jendelanya lewat noVNC (http://<ip>:6080), login, lalu tekan Enter di terminal ini.
set -euo pipefail
cd /app
exec runuser -u pwuser -- env DISPLAY=:99 HOME=/home/pwuser \
  DATA_DIR="${DATA_DIR:-/data}" python -m kerjaradar login
