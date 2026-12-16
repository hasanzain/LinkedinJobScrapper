#!/usr/bin/env bash
# Auto-update KerjaRadar dari git. Dijalankan kerjaradar-update.timer tiap 5 menit, sebagai root.
#
#   update.sh               ambil commit terbaru branch ini; kalau berubah, build dan jalankan ulang
#   update.sh --force       build dan jalankan ulang commit yang sekarang, walau tidak ada commit baru
#   update.sh --sync-units  pasang atau perbarui unit systemd saja
#
# Aturan:
# - Update ditunda selama ada run aktif atau login manual (dibaca dari GET /health).
# - Setelah build, /health harus "ok" dalam HEALTH_TIMEOUT detik. Kalau tidak, dan versi lama
#   sebelumnya sehat, kode dikembalikan ke commit lama dan di-build ulang. Commit gagal itu
#   dilewati sampai ada commit baru.
# - .env dan volume data tidak disentuh. Perubahan lokal pada file yang di-track git dibuang:
#   VM hanya mengikuti GitHub.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="${STATE_DIR:-/var/lib/kerjaradar-update}"
LOCK_FILE="${LOCK_FILE:-/run/kerjaradar-update.lock}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-180}"
UNITS=(kerjaradar-update.service kerjaradar-update.timer)

log() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# Baca satu nilai dari .env tanpa men-source file itu.
env_get() { sed -n "s/^$1=//p" "$APP_DIR/.env" 2>/dev/null | tail -n 1; }

health_url() {
  local ip
  ip="$(env_get BIND_IP)"
  case "$ip" in ""|0.0.0.0) ip=127.0.0.1 ;; esac
  printf 'http://%s:8000/health' "$ip"
}

health_json() { curl -fsS --max-time 5 "$(health_url)" 2>/dev/null; }

# is_healthy [VERSI]: /health "ok", dan kalau VERSI diberikan, "version" harus sama.
is_healthy() {
  local h
  h="$(health_json)" || return 1
  [ "$(jq -r '.status // empty' <<<"$h" 2>/dev/null)" = ok ] || return 1
  [ -z "${1:-}" ] || [ "$(jq -r '.version // empty' <<<"$h" 2>/dev/null)" = "$1" ]
}

# Mencetak alasan dan return 0 kalau update harus ditunda.
busy_reason() {
  local h
  h="$(health_json)" || return 1   # API mati: tidak ada run yang perlu ditunggu
  if [ -n "$(jq -r '.active_run // empty' <<<"$h" 2>/dev/null)" ]; then
    echo "ada run aktif"; return 0
  fi
  if [ "$(jq -r '.login_in_progress // false' <<<"$h" 2>/dev/null)" = true ]; then
    echo "login manual sedang berjalan"; return 0
  fi
  return 1
}

wait_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT)) version
  version="$(git rev-parse --short HEAD)"
  while [ "$SECONDS" -lt "$deadline" ]; do
    is_healthy "$version" && return 0
    sleep 3
  done
  return 1
}

# Build dan jalankan commit yang sedang di-checkout. APP_VERSION muncul di /health.
deploy() {
  APP_VERSION="$(git rev-parse --short HEAD)" \
    docker compose up -d --build --remove-orphans
}

sync_units() {
  local unit tmp changed=0
  for unit in "${UNITS[@]}"; do
    tmp="$(mktemp)"
    sed "s|@APP_DIR@|$APP_DIR|g" "$APP_DIR/deploy/systemd/$unit" >"$tmp"
    if ! cmp -s "$tmp" "/etc/systemd/system/$unit"; then
      install -m 644 "$tmp" "/etc/systemd/system/$unit"
      changed=1
    fi
    rm -f "$tmp"
  done
  if [ "$changed" = 1 ]; then
    systemctl daemon-reload
    log "Unit systemd diperbarui."
  fi
  systemctl enable --now kerjaradar-update.timer >/dev/null 2>&1
}

main() {
  local force=0
  case "${1:-}" in
    "")           ;;
    --force)      force=1 ;;
    --sync-units) sync_units; return 0 ;;
    *)            die "Opsi tidak dikenal: $1" ;;
  esac

  [ "$(id -u)" = 0 ] || die "Jalankan sebagai root."
  [ -f "$APP_DIR/.env" ] || die ".env belum ada di $APP_DIR. Jalankan deploy/install.sh dulu."
  cd "$APP_DIR"
  mkdir -p "$STATE_DIR"

  exec 9>"$LOCK_FILE"
  if [ "$force" = 1 ]; then
    flock -w 1800 9 || die "Menunggu update lain terlalu lama."
  else
    flock -n 9 || return 0   # update lain sedang berjalan
  fi

  local branch current target reason was_healthy=0
  branch="$(git rev-parse --abbrev-ref HEAD)"
  [ "$branch" != HEAD ] || die "Repo dalam keadaan detached HEAD; checkout branch dulu."
  git fetch --quiet origin "$branch" || die "git fetch origin $branch gagal."
  current="$(git rev-parse HEAD)"
  target="$(git rev-parse "origin/$branch")"

  if [ "$force" = 0 ]; then
    [ "$current" != "$target" ] || return 0
    # Commit ini sudah pernah gagal; tunggu commit berikutnya.
    [ "$target" != "$(cat "$STATE_DIR/bad-commit" 2>/dev/null || true)" ] || return 0
  fi

  if reason="$(busy_reason)"; then
    if [ "$force" = 0 ]; then
      log "Update ${target:0:7} ditunda: $reason."
      return 0
    fi
    log "Peringatan: $reason, tetap dilanjutkan karena --force. Run aktif akan ditandai interrupted."
  fi

  is_healthy && was_healthy=1

  if [ "$current" != "$target" ]; then
    log "Update ${current:0:7} -> ${target:0:7}: $(git log -1 --format=%s "$target")"
    git reset --hard --quiet "$target"
    sync_units
  else
    log "Build ulang ${current:0:7}."
  fi

  if deploy && wait_healthy; then
    rm -f "$STATE_DIR/bad-commit"
    git rev-parse HEAD >"$STATE_DIR/deployed-commit"
    docker image prune -f >/dev/null 2>&1 || true
    docker builder prune -f --filter until=168h >/dev/null 2>&1 || true
    log "Berhasil: ${target:0:7} berjalan dan /health ok."
    return 0
  fi

  log "GAGAL: ${target:0:7} tidak lolos build atau /health dalam ${HEALTH_TIMEOUT} detik."
  echo "$target" >"$STATE_DIR/bad-commit"

  if [ "$current" != "$target" ] && [ "$was_healthy" = 1 ]; then
    log "Kembali ke ${current:0:7}."
    git reset --hard --quiet "$current"
    sync_units
    if deploy && wait_healthy; then
      log "Rollback berhasil. Perbaiki lalu push commit baru."
    else
      log "ROLLBACK GAGAL. Cek: cd $APP_DIR && docker compose logs --tail 100"
    fi
  fi
  return 1
}

# Seluruh skrip dibaca dulu sebelum main() jalan, jadi aman walau git reset mengganti file ini.
main "$@"; exit $?
