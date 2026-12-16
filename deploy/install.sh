#!/usr/bin/env bash
# Instalasi KerjaRadar di VM Debian 12 / Ubuntu 24.04 (Proxmox). Aman dijalankan ulang.
#
#   sudo bash install.sh --repo git@github.com:USER/REPO.git
#
# Opsi:
#   --repo URL              URL git repo (SSH untuk repo private, HTTPS untuk repo publik)
#   --branch NAMA           branch yang di-deploy dan dipantau (default: main)
#   --dir PATH              folder instalasi (default: /opt/kerjaradar)
#   --bind-ip IP            IP LAN VM untuk port 6080/8000 (default: dideteksi otomatis)
#   --callback-hosts LIST   isi CALLBACK_ALLOWED_HOSTS, mis. "192.168.1.20" (host n8n)
#
# Kalau dijalankan dari dalam hasil clone (sudo bash deploy/install.sh), --repo boleh
# dikosongkan dan folder clone itu yang dipakai.
#
# Langkahnya: pasang paket dasar dan Docker, siapkan deploy key (repo SSH), clone repo,
# buat .env dengan API_KEY dan VNC_PASSWORD acak, build dan jalankan container, lalu
# pasang timer systemd yang mengecek commit baru setiap 5 menit (deploy/update.sh).
set -euo pipefail

REPO=""
BRANCH=""
APP_DIR=""
BIND_IP=""
CALLBACK_HOSTS=""
KEY_FILE=/root/.ssh/kerjaradar_deploy

log()  { printf '\n==> %s\n' "$*"; }
die()  { printf '\nERROR: %s\n' "$*" >&2; exit 1; }
usage() { sed -n '2,18p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --repo)           REPO="${2:?}"; shift 2 ;;
    --branch)         BRANCH="${2:?}"; shift 2 ;;
    --dir)            APP_DIR="${2:?}"; shift 2 ;;
    --bind-ip)        BIND_IP="${2:?}"; shift 2 ;;
    --callback-hosts) CALLBACK_HOSTS="${2:?}"; shift 2 ;;
    -h|--help)        usage 0 ;;
    *)                printf 'Opsi tidak dikenal: %s\n\n' "$1" >&2; usage 1 ;;
  esac
done

[ "$(id -u)" = 0 ] || die "Jalankan sebagai root: sudo bash $0 ..."
# shellcheck disable=SC1091
. /etc/os-release
case "${ID:-}" in debian|ubuntu) ;; *) die "Installer ini hanya untuk Debian/Ubuntu (terdeteksi: ${ID:-?})." ;; esac

# Dijalankan dari dalam clone: pakai clone itu.
SCRIPT_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." 2>/dev/null && pwd || true)"
if [ -z "$REPO" ] && [ -n "$SCRIPT_REPO" ] && [ -d "$SCRIPT_REPO/.git" ]; then
  APP_DIR="${APP_DIR:-$SCRIPT_REPO}"
  REPO="$(git -C "$SCRIPT_REPO" remote get-url origin 2>/dev/null || true)"
  BRANCH="${BRANCH:-$(git -C "$SCRIPT_REPO" rev-parse --abbrev-ref HEAD)}"
fi
[ -n "$REPO" ] || die "--repo wajib diisi, mis. --repo git@github.com:USER/REPO.git"
APP_DIR="${APP_DIR:-/opt/kerjaradar}"
BRANCH="${BRANCH:-main}"

log "Paket dasar"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq git curl ca-certificates openssl openssh-client jq iproute2 util-linux >/dev/null

log "Docker"
if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  echo "Docker sudah terpasang: $(docker --version)"
else
  # Skrip resmi Docker; ikut memasang plugin compose.
  curl -fsSL https://get.docker.com | sh
fi
systemctl enable --now docker >/dev/null

SSH_CMD=""
case "$REPO" in
  git@*|ssh://*)
    log "Akses repo lewat deploy key"
    if [ ! -f "$KEY_FILE" ]; then
      install -d -m 700 /root/.ssh
      ssh-keygen -q -t ed25519 -N "" -C "kerjaradar-deploy@$(hostname)" -f "$KEY_FILE"
    fi
    SSH_CMD="ssh -i $KEY_FILE -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
    until GIT_SSH_COMMAND="$SSH_CMD" git ls-remote "$REPO" >/dev/null 2>&1; do
      cat <<EOF

Repo belum bisa dibaca dari VM ini. Tambahkan public key berikut di GitHub:
  repo -> Settings -> Deploy keys -> Add deploy key
  (biarkan "Allow write access" TIDAK dicentang; VM hanya perlu membaca)

$(cat "$KEY_FILE.pub")

EOF
      read -r -p "Tekan Enter setelah key ditambahkan (Ctrl+C untuk batal)... " _ </dev/tty \
        || die "Butuh terminal interaktif untuk langkah ini."
    done
    echo "Repo bisa dibaca."
    ;;
esac

log "Kode di $APP_DIR (branch $BRANCH)"
if [ -d "$APP_DIR/.git" ]; then
  echo "Repo sudah ada; update berikutnya diurus timer."
else
  if [ -e "$APP_DIR" ] && [ -n "$(ls -A "$APP_DIR")" ]; then
    die "$APP_DIR sudah ada dan tidak kosong. Pakai --dir lain atau kosongkan dulu."
  fi
  GIT_SSH_COMMAND="${SSH_CMD:-ssh}" git clone --quiet --branch "$BRANCH" "$REPO" "$APP_DIR"
fi
if [ -n "$SSH_CMD" ]; then
  git -C "$APP_DIR" config core.sshCommand "$SSH_CMD"
fi

ENV_FILE="$APP_DIR/.env"
env_get() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1; }
env_set() {
  if grep -q "^$1=" "$ENV_FILE"; then
    sed -i "s|^$1=.*|$1=$2|" "$ENV_FILE"
  else
    printf '%s=%s\n' "$1" "$2" >>"$ENV_FILE"
  fi
}

log "Konfigurasi .env"
if [ -f "$ENV_FILE" ]; then
  echo ".env sudah ada; tidak diubah."
else
  if [ -z "$BIND_IP" ]; then
    BIND_IP="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p')"
  fi
  [ -n "$BIND_IP" ] || die "IP LAN tidak terdeteksi. Ulangi dengan --bind-ip <IP-VM>."
  install -m 600 "$APP_DIR/.env.example" "$ENV_FILE"
  env_set API_KEY "$(openssl rand -hex 24)"
  env_set VNC_PASSWORD "$(openssl rand -hex 4)"   # VNC hanya memakai 8 karakter
  env_set BIND_IP "$BIND_IP"
  env_set PUBLIC_NOVNC_URL "http://$BIND_IP:6080/vnc.html"
  env_set CALLBACK_ALLOWED_HOSTS "$CALLBACK_HOSTS"
  echo ".env dibuat dengan API_KEY dan VNC_PASSWORD acak (mode 600)."
fi
chmod 600 "$ENV_FILE"
BIND_IP="$(env_get BIND_IP)"

log "Build dan jalankan container (build pertama butuh beberapa menit)"
bash "$APP_DIR/deploy/update.sh" --force \
  || die "Build atau start gagal. Cek: cd $APP_DIR && docker compose logs --tail 100"

log "Timer auto-update"
bash "$APP_DIR/deploy/update.sh" --sync-units
systemctl is-active --quiet kerjaradar-update.timer && echo "kerjaradar-update.timer aktif (cek tiap 5 menit)."

cat <<EOF

KerjaRadar terpasang di $APP_DIR, mengikuti origin/$BRANCH.

  API    : http://$BIND_IP:8000    (cek: curl http://$BIND_IP:8000/health)
  noVNC  : http://$BIND_IP:6080/vnc.html
  Rahasia: sudo grep -E '^(API_KEY|VNC_PASSWORD)=' $ENV_FILE

  Auto-update   : git push ke $BRANCH, VM mengikuti dalam +-5 menit.
  Log update    : journalctl -u kerjaradar-update -f
  Update sekarang: sudo systemctl start kerjaradar-update

Langkah berikutnya: login LinkedIn sekali lewat noVNC (lihat README, bagian Deploy).
Jangan buka port 6080 dan 8000 ke internet; batasi lewat firewall Proxmox.
EOF
