#!/usr/bin/env bash
set -euo pipefail

if [ -z "${VNC_PASSWORD:-}" ]; then
  echo "VNC_PASSWORD wajib diisi (lihat .env.example)." >&2
  exit 1
fi

if [ -z "${API_KEY:-}" ]; then
  echo "API_KEY wajib diisi (lihat .env.example)." >&2
  exit 1
fi

mkdir -p /data/browser-profile /run/kerjaradar
chown -R pwuser:pwuser /data /run/kerjaradar

# Password VNC disimpan di luar /data agar tidak ikut ter-backup bersama profil.
x11vnc -storepasswd "$VNC_PASSWORD" /run/kerjaradar/vncpass >/dev/null
chown pwuser:pwuser /run/kerjaradar/vncpass
chmod 600 /run/kerjaradar/vncpass

# Container yang mati mendadak meninggalkan lock Chromium dan lock profil.
# Saat start belum ada proses browser apa pun, jadi aman dihapus.
rm -f /data/browser-profile/Singleton{Lock,Cookie,Socket} /data/.browser-profile.lock
rm -f /tmp/.X99-lock

exec /usr/bin/supervisord -n -c /etc/supervisor/supervisord.conf
