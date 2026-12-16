# KerjaRadar API

Layanan mandiri untuk container Proxmox. Fungsinya mencari lowongan LinkedIn berdasarkan **kata kunci dan lokasi** memakai sesi login manual, menyimpan dan memberi skor pada hasilnya, lalu menyediakan **HTTP API untuk n8n**.

> Status: **terimplementasi.** Uji end-to-end di Proxmox (SPEC §13) belum dijalankan.
> Spesifikasi lengkap ada di [docs/SPEC.md](docs/SPEC.md), dan flow n8n di [docs/n8n.md](docs/n8n.md).

## Pengembangan lokal

```bash
pip install -r requirements.txt playwright httpx
python -m playwright install chromium
python -m unittest discover -s tests -v
API_KEY=dev DATA_DIR=./data python -m kerjaradar serve --port 8000   # buka http://localhost:8000/docs
```

## Cara kerja singkat

```text
n8n (jadwal/form) ──X-API-Key──► POST /api/runs ──► Chromium headless (sesi login) ──► LinkedIn jobs search
        ▲                                   │
        └──── callback saat run selesai ◄───┘──► GET /api/jobs?run_id=…&only_new=true ──► email
```

- **Search:** pencarian tersimpan (kata kunci, lokasi, filter waktu, mode kerja, level, preferensi skor).
- **Run:** satu eksekusi scraping. Sumbernya bisa search tersimpan, pencarian ad-hoc, atau URL pencarian LinkedIn.
- **Login:** dilakukan manual lewat **noVNC** (`http://<ip>:6080`), dipicu dari API `POST /api/session/login/start`, lalu `.../finish`.

## Deploy di Proxmox

Kode disimpan di GitHub. VM menarik sendiri setiap commit baru, jadi setelah instalasi Anda cukup `git push`.

1. **Siapkan VM** Debian 12 atau Ubuntu 24.04 dengan minimal 2 vCPU, 4 GB RAM, dan disk 20 GB. Network device VM memakai bridge LAN (`vmbr0`). Beri VM IP tetap (statis atau DHCP reservation). LXC dengan `nesting=1` juga bisa, tetapi Chromium di dalam Docker di LXC lebih rawan bermasalah.

2. **Jalankan installer** di VM. Ambil file `deploy/install.sh` dari repo:
   - Repo publik: `curl -fsSLO https://raw.githubusercontent.com/USER/REPO/main/deploy/install.sh`
   - Repo private: salin dari PC, mis. `scp deploy/install.sh user@IP-VM:~`

   ```bash
   sudo bash install.sh --repo git@github.com:USER/REPO.git --callback-hosts IP-N8N
   ```

   Untuk repo SSH, installer membuat deploy key, menampilkan public key-nya, lalu menunggu sampai key itu Anda tambahkan di GitHub (**repo → Settings → Deploy keys**, tanpa write access). Setelah itu installer:
   - memasang Docker, git, dan jq,
   - meng-clone repo ke `/opt/kerjaradar`,
   - membuat `.env` dengan `API_KEY` dan `VNC_PASSWORD` acak, serta `BIND_IP` = IP VM,
   - menjalankan `docker compose up -d --build`,
   - memasang timer `kerjaradar-update` (cek GitHub tiap 5 menit).

   Installer aman dijalankan ulang. `.env` yang sudah ada tidak diubah. Lihat rahasianya dengan `sudo grep -E '^(API_KEY|VNC_PASSWORD)=' /opt/kerjaradar/.env`.

3. **Login LinkedIn sekali:**
   1. Panggil `POST /api/session/login/start`.
   2. Buka noVNC dan login di jendela Chromium.
   3. Panggil `POST /api/session/login/finish`.

   Cara alternatif lewat CLI: `docker compose exec kerjaradar kerjaradar-login`, login lewat noVNC, lalu tekan Enter di terminal.

4. **Import workflow n8n** dari folder `n8n/` dan isi node Config. Lihat [docs/n8n.md](docs/n8n.md).

### Update otomatis

Push ke branch `main` (atau branch yang dipakai saat instalasi). Dalam sekitar 5 menit, `deploy/update.sh` di VM akan:

1. menjalankan `git fetch`; kalau tidak ada commit baru, tidak ada yang dilakukan,
2. **menunda** update selama ada run aktif atau login manual (dibaca dari `/health`),
3. menjalankan `git reset --hard` ke commit baru, build ulang, lalu menunggu `/health` = ok,
4. kalau build atau `/health` gagal, **kembali ke commit sebelumnya**. Commit yang gagal dilewati sampai ada commit baru.

`.env` dan volume `kerjaradar-data` tidak pernah disentuh. Perubahan manual pada file yang di-track git di VM akan ditimpa, jadi ubah lewat GitHub saja.

```bash
journalctl -u kerjaradar-update -f            # log update
sudo systemctl start kerjaradar-update         # cek sekarang, tanpa menunggu timer
sudo bash /opt/kerjaradar/deploy/update.sh --force   # build ulang commit saat ini
curl http://IP-VM:8000/health                  # field "version" = commit yang berjalan
```

Matikan auto-update dengan `sudo systemctl disable --now kerjaradar-update.timer`.

## Keamanan

- Port 6080 (noVNC) dan 8000 (API) memberi akses ke sesi LinkedIn Anda. **Jangan buka ke internet.** Isi `BIND_IP` dengan IP LAN dan batasi lewat firewall Proxmox.
- `API_KEY` dan `VNC_PASSWORD` wajib diisi. Container menolak start kalau salah satunya kosong.
- Volume `kerjaradar-data` berisi sesi login. Perlakukan backup-nya seperti password.

## Batasan yang disengaja

Proyek ini tidak melakukan auto-apply, tidak mengirim pesan, tidak memakai stealth atau proxy, tidak mem-bypass CAPTCHA, dan tidak scraping tanpa login.

Scraping juga dibatasi supaya aktivitas akun tetap wajar:
- maksimal 10 hasil per search,
- maksimal 5 halaman detail per search,
- maksimal 3 menit per search,
- satu run dalam satu waktu,
- jeda minimum antar run.
