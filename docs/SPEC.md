# KerjaRadar API: spesifikasi

Status: **terimplementasi** (langkah 1–9 di §12). Uji end-to-end di Proxmox (§13) belum dijalankan.
Tanggal: 2026-12-16.

## 1. Tujuan

Layanan mandiri yang berjalan di container Proxmox. Fungsinya mencari lowongan LinkedIn berdasarkan **kata kunci dan lokasi**, menyimpan hasilnya, memberi skor, dan menyediakan **HTTP API yang dipanggil dari n8n**. n8n memegang jadwal, logika lanjutan, dan pengiriman email.

Ini proyek baru yang terpisah dari `LinkedinScrapper/jobradar`. Logika jobradar boleh **disalin dan disesuaikan** (lihat §11), tapi tidak di-import dan tidak di-mount.

### Di luar cakupan

- UI review seperti KerjaRadar. Review dan tindak lanjut dikerjakan di n8n atau email.
- Auto-apply, mengirim pesan, atau aksi tulis apa pun ke LinkedIn.
- Scraping tanpa login lewat URL guest LinkedIn. Dari jaringan pengembang, URL itu dibalas 429 dengan tantangan JavaScript anti-bot.
- Stealth, rotasi proxy, bypass CAPTCHA, atau bypass verifikasi.
- Scheduler internal. Jadwal sepenuhnya dipegang n8n.

## 2. Gambaran arsitektur

```text
Proxmox (LAN)
├── CT n8n ──────────── HTTP (X-API-Key) ─────────────┐
│     ▲                                                │
│     └──── callback (resume URL / webhook) ◄──┐       │
│                                              │       ▼
└── CT kerjaradar (Docker)                     │   :8000  FastAPI  (kerjaradar.api)
      ├── :6080 noVNC ◄── browser Anda          │      │
      │      └─ x11vnc (localhost:5900)         │      ├── runner (1 run aktif, antrean serial)
      ├── Xvfb :99 ◄── Chromium headed (login)  │      │     └── collector (Playwright, headless)
      ├── /data/browser-profile  (sesi login)   │      ├── store (SQLite, satu writer)
      └── /data/kerjaradar.sqlite3              └──────┴── scoring
```

Proses di dalam container dijalankan oleh supervisord: Xvfb, fluxbox, x11vnc, websockify/noVNC, dan uvicorn (API).

## 3. Stack

| Bagian | Pilihan | Alasan |
|---|---|---|
| Bahasa | Python 3.12 | Sama dengan jobradar, sehingga logika mudah disalin |
| Browser | Playwright (Chromium), persistent context | Sesi login tersimpan di profil |
| API | FastAPI + uvicorn | Validasi body, OpenAPI otomatis di `/docs` yang memudahkan konfigurasi node HTTP n8n |
| Data | SQLite (WAL), stdlib `sqlite3` | Cukup untuk satu pengguna, tanpa server DB |
| Test | `unittest` (stdlib) dan `fastapi.testclient` | |
| Base image | `python:3.12-slim-bookworm` | Hanya Chromium yang dipasang (`playwright install --with-deps chromium`), tanpa Firefox dan WebKit |

## 4. Konsep data

| Entitas | Arti |
|---|---|
| **search** | Pencarian tersimpan: nama, kata kunci, lokasi, filter, dan preferensi skor. Bisa aktif atau nonaktif |
| **run** | Satu eksekusi scraping untuk satu atau beberapa search, atau satu pencarian ad-hoc |
| **run_item** | Hasil per search di dalam satu run: status, jumlah ditemukan, jumlah baru, error |
| **job** | Satu lowongan unik, diidentifikasi oleh LinkedIn job id (`/jobs/view/<id>`) |
| **sighting** | Job terlihat oleh search tertentu di run tertentu, beserta skor dan alasan saat itu |

Aturan penting:

- `job.first_seen_at` diisi **sekali saja**, saat job pertama kali terlihat dari search mana pun. Job dianggap "baru" kalau `first_seen_at` berada di dalam run tersebut. Run ulang tidak boleh membuat job lama muncul lagi sebagai baru. Ini kesalahan jobradar yang tidak boleh diulang.
- Skor disimpan per sighting, bersama `score_version`. Daftar job tidak boleh mengurutkan campuran versi skor.
- Semua timestamp disimpan dalam UTC (ISO-8601). Batas waktu proses memakai monotonic timer.

### Skema SQLite (awal)

```sql
CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);  -- schema_version
CREATE TABLE searches (
  id TEXT PRIMARY KEY, name TEXT NOT NULL,
  keywords TEXT NOT NULL, location TEXT NOT NULL DEFAULT '',
  geo_id TEXT,                         -- opsional, lebih presisi daripada teks lokasi
  posted_within TEXT NOT NULL DEFAULT 'day',   -- day|week|month|any
  work_modes TEXT NOT NULL DEFAULT '[]',       -- ["onsite","remote","hybrid"]
  experience_levels TEXT NOT NULL DEFAULT '[]',-- ["internship","entry","associate","mid_senior","director","executive"]
  max_results INTEGER NOT NULL DEFAULT 10,     -- 1..10
  preferences_json TEXT NOT NULL DEFAULT '{}', -- lihat §7
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE runs (
  id TEXT PRIMARY KEY, status TEXT NOT NULL, trigger TEXT NOT NULL,   -- api|adhoc
  callback_url TEXT, error TEXT,
  callback_status TEXT, callback_attempts INTEGER NOT NULL DEFAULT 0, callback_error TEXT,
  created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT
);
CREATE TABLE run_items (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
  position INTEGER NOT NULL,                   -- urutan eksekusi
  search_id TEXT REFERENCES searches(id),      -- NULL untuk ad-hoc
  label TEXT NOT NULL DEFAULT '',              -- nama tampilan untuk ad-hoc
  search_url TEXT NOT NULL, max_results INTEGER NOT NULL DEFAULT 10,
  preferences_json TEXT NOT NULL DEFAULT '{}', -- snapshot preferensi saat run dibuat
  status TEXT NOT NULL,
  found INTEGER NOT NULL DEFAULT 0, new INTEGER NOT NULL DEFAULT 0,
  error TEXT, started_at TEXT, finished_at TEXT
);
CREATE TABLE jobs (
  id TEXT PRIMARY KEY,                          -- LinkedIn job id
  url TEXT NOT NULL, title TEXT NOT NULL, company TEXT NOT NULL,
  location TEXT NOT NULL DEFAULT '', work_mode TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '', salary_min REAL, posted_at TEXT,
  content_hash TEXT NOT NULL,
  first_seen_at TEXT NOT NULL, first_seen_run_id TEXT NOT NULL,  -- keduanya ditulis sekali
  last_seen_at TEXT NOT NULL
);
CREATE TABLE sightings (
  id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
  run_item_id TEXT NOT NULL REFERENCES run_items(id),
  search_id TEXT, rank INTEGER NOT NULL,
  is_new INTEGER NOT NULL, score INTEGER, score_version TEXT,
  reasons_json TEXT NOT NULL DEFAULT '[]', seen_at TEXT NOT NULL,
  UNIQUE(run_item_id, job_id)
);
CREATE TABLE session_state (
  id INTEGER PRIMARY KEY CHECK (id = 1), state TEXT NOT NULL, checked_at TEXT, detail TEXT
);
```

Migrasi skema berikutnya harus transaksional, menaikkan `schema_version`, dan mem-backup file DB sebelum berjalan (`kerjaradar.sqlite3.v<N>.<waktu>.bak`). Implementasinya ada di `MIGRATIONS` di `kerjaradar/store.py`. DB dengan versi skema lebih baru dari kode ditolak.

Job baru di sebuah run ditentukan oleh `first_seen_run_id`: sighting bertanda `is_new` kalau job itu pertama kali dimasukkan di run yang sama. Data detail yang kosong di sighting berikutnya tidak menimpa deskripsi, mode kerja, atau gaji yang sudah tersimpan.

## 5. Status

**Status run dan run_item:**

| Nilai | Arti |
|---|---|
| `queued` | Menunggu giliran |
| `running` | Sedang diproses |
| `completed` | Selesai. Untuk run: semua item selesai, meskipun ada item `no_results` |
| `partial` | Sebagian item gagal, sebagian berhasil (hanya untuk run) |
| `no_results` | Halaman terbuka, tapi tidak ada kartu lowongan (hanya untuk item) |
| `needs_login` | Sesi habis. Run dihentikan dan item sisanya ditandai `skipped` |
| `challenge` | LinkedIn meminta verifikasi. Run dihentikan dan item sisanya `skipped` |
| `timeout` | Item melewati batas waktu per search |
| `failed` | Error lain. Pesan error disimpan |
| `skipped` | Tidak dijalankan karena run berhenti lebih awal |
| `interrupted` | Container restart saat run berjalan. Ditandai saat startup |
| `cancelled` | Dibatalkan lewat `/api/runs/{id}/cancel`. Untuk run dan item yang sedang berjalan saat itu |

Aturan: `needs_login` dan `challenge` menghentikan seluruh run. Error lain hanya menghentikan **item itu**, lalu run lanjut ke item berikutnya.

Status akhir run: `completed` kalau semua item `completed`/`no_results`; `partial` kalau sebagian item `failed`/`timeout`; `failed` kalau tidak ada item yang berhasil atau browser gagal dibuka. Item `timeout` tetap menyimpan job yang sudah terkumpul sebelum batas waktu.

Sebelum membuka halaman pencarian, runner memastikan profil punya cookie sesi LinkedIn (`li_at`; hanya nama cookie yang dibaca). Tanpa cookie itu item langsung `needs_login`, sehingga halaman guest tidak pernah di-scrape.

**Status sesi:** `authenticated`, `needs_login`, `challenge`, `login_in_progress`, `unknown`.

## 6. API

Semua endpoint di bawah `/api` mewajibkan header `X-API-Key: <API_KEY>`, yang diatur lewat env. `/health` tidak memerlukan key. Respons memakai JSON. Error berformat `{"error": {"code": "...", "message": "..."}}`.

### 6.1 Sistem

| Method | Path | Fungsi |
|---|---|---|
| GET | `/health` | `{"status":"ok","version":"<APP_VERSION>","active_run":null\|"<run_id>","login_in_progress":false}`. Dipakai `deploy/update.sh`: update ditunda selama `active_run` terisi atau `login_in_progress` true, dan versi baru dianggap sehat kalau `status` = `ok` |
| GET | `/docs` | OpenAPI (FastAPI) |

### 6.2 Sesi LinkedIn

| Method | Path | Fungsi |
|---|---|---|
| GET | `/api/session` | Status sesi terakhir yang tersimpan, tanpa membuka browser |
| POST | `/api/session/check` | Membuka `https://www.linkedin.com/feed/` secara headless, lalu menjalankan `assert_authenticated` dan memperbarui status. Membalas 409 kalau ada run aktif |
| POST | `/api/session/login/start` | Membuka Chromium **headed** di Xvfb pada halaman login. Status menjadi `login_in_progress`. Respons berisi `novnc_url`. Membalas 409 kalau ada run aktif |
| POST | `/api/session/login/finish` | Menutup browser login, lalu menjalankan pengecekan seperti `/check`. Respons berisi status sesi akhir |

Dengan alur ini, login ulang bisa dilakukan sepenuhnya dari browser tanpa SSH. Langkahnya: panggil `login/start` (dari n8n atau curl), buka noVNC, login, lalu panggil `login/finish`. Profil dikunci satu pemilik: run dan login tidak boleh berjalan bersamaan.

### 6.3 Searches

| Method | Path | Fungsi |
|---|---|---|
| GET | `/api/searches?active=true` | Daftar search |
| POST | `/api/searches` | Buat search baru |
| GET | `/api/searches/{id}` | Detail search |
| PATCH | `/api/searches/{id}` | Ubah sebagian field |
| DELETE | `/api/searches/{id}` | Nonaktifkan (soft delete, `active=0`) |

Body `POST`:

```json
{
  "name": "Backend Jakarta",
  "keywords": "backend engineer python",
  "location": "Jakarta, Indonesia",
  "posted_within": "day",
  "work_modes": ["hybrid", "remote"],
  "experience_levels": ["mid_senior"],
  "max_results": 10,
  "preferences": {
    "preferred_roles": ["backend"],
    "related_roles": ["platform"],
    "required_skills": ["python", "sql", "docker"],
    "seniority": "senior",
    "preferred_locations": ["jakarta"],
    "preferred_work_modes": ["hybrid", "remote"],
    "salary_floor": null,
    "hard_exclusions": ["intern", "sales"]
  }
}
```

Validasi:
- `keywords` wajib.
- `max_results` bernilai 1..10.
- `posted_within` harus salah satu dari `day|week|month|any`.
- Enum yang tidak dikenal ditolak dengan 422.

**Pembentukan URL pencarian** (fungsi murni, wajib diuji):

```
https://www.linkedin.com/jobs/search/?keywords=<kw>&location=<loc>[&geoId=<id>]
  [&f_TPR=r86400|r604800|r2592000]   # posted_within: day|week|month
  [&f_WT=1,2,3]                       # onsite=1, remote=2, hybrid=3
  [&f_E=1..6]                         # internship=1 entry=2 associate=3 mid_senior=4 director=5 executive=6
```

Saat implementasi, verifikasi kode parameter ini terhadap LinkedIn yang sedang login. Simpan fixture HTML-nya.

### 6.4 Runs

| Method | Path | Fungsi |
|---|---|---|
| POST | `/api/runs` | Mulai run. Membalas **202** `{run}`. Membalas **409** `{error, active_run}` kalau masih ada run aktif, atau `login_in_progress` kalau login manual sedang terbuka. Membalas **429** (dengan header `Retry-After`) kalau belum lewat `MIN_RUN_INTERVAL_MINUTES` sejak `started_at` run terakhir. Run yang berakhir `needs_login`, `challenge`, atau `interrupted` tidak dihitung |
| GET | `/api/runs?limit=20` | Riwayat run |
| GET | `/api/runs/{id}` | Detail run beserta `items[]` |
| POST | `/api/runs/{id}/cancel` | Minta pembatalan. Item yang sedang berjalan dihentikan di checkpoint berikutnya |

Body `POST /api/runs`, pilih **salah satu** sumber:

```json
{ "search_ids": ["…", "…"] }                         // search tertentu
{ }                                                   // semua search aktif
{ "adhoc": { "keywords": "data engineer", "location": "Bandung", "posted_within": "week" } }
{ "url": "https://www.linkedin.com/jobs/search/?keywords=…&location=…" }  // URL dari browser
```

Field opsional `"callback_url": "<url>"`. Saat run selesai dengan status akhir apa pun, layanan mengirim `POST` ke URL itu dengan body ringkasan run (§6.6). Host tujuan harus ada di `CALLBACK_ALLOWED_HOSTS` untuk mencegah SSRF. Pengiriman dicoba ulang 3× dengan backoff, dan kegagalannya dicatat.

Untuk `url`: hanya diterima kalau skemanya `https`, host-nya `www.linkedin.com`, dan path diawali `/jobs/search`. Yang lain ditolak dengan 422. Parameter `start` (paginasi) dibuang.

Tanpa body (atau `{}`), run memakai semua search aktif. Kalau tidak ada search aktif, atau jumlahnya melebihi `MAX_SEARCHES_PER_RUN`, permintaan ditolak dengan 422.

Respons `GET /api/runs/{id}`:

```json
{
  "id": "…", "status": "completed", "trigger": "api",
  "created_at": "…", "started_at": "…", "finished_at": "…", "error": null,
  "totals": { "found": 18, "new": 5 },
  "items": [
    { "search_id": "…", "search_name": "Backend Jakarta", "status": "completed",
      "found": 10, "new": 3, "error": null, "search_url": "https://www.linkedin.com/jobs/search/?…" }
  ]
}
```

### 6.5 Jobs

| Method | Path | Fungsi |
|---|---|---|
| GET | `/api/jobs` | Daftar job dengan filter |
| GET | `/api/jobs/{id}` | Detail job, termasuk `description` dan riwayat sighting |

Query `GET /api/jobs`:

| Param | Arti |
|---|---|
| `run_id` | Hanya job dari run ini |
| `search_id` | Hanya job dari search ini |
| `only_new=true` | Hanya sighting dengan `is_new=1` |
| `since` | `first_seen_at >= since` (ISO-8601) |
| `min_score` | Skor minimal |
| `limit` | Default 20, maksimal 100 |
| `include_description=false` | Default false agar payload ringan |

Hasilnya satu baris per job, memakai sighting dengan skor tertinggi yang cocok dengan filter, diurutkan berdasarkan skor lalu `first_seen_at`:

```json
{
  "count": 1,
  "jobs": [{
    "id": "4012345678", "url": "https://www.linkedin.com/jobs/view/4012345678/",
    "title": "Senior Backend Engineer", "company": "PT Contoh",
    "location": "Jakarta", "work_mode": "Hybrid", "salary_min": null,
    "posted_at": null, "first_seen_at": "…", "is_new": true,
    "score": 78, "score_version": "score-v1",
    "reasons": ["+ Preferred role matches", "+ Skills match 2/3", "? Salary unavailable"],
    "search_id": "…", "search_name": "Backend Jakarta"
  }]
}
```

### 6.6 Callback

`POST <callback_url>` berisi body yang sama dengan `GET /api/runs/{id}`, ditambah field berikut:

```json
{ "event": "run.finished", "jobs_url": "/api/jobs?run_id=<id>&only_new=true" }
```

## 7. Skor

Salin `scoring.py` dari jobradar (versi `score-v1`). Fungsi skornya murni dan deterministik, dan alasannya bisa dijelaskan.

| Fitur | Bobot | Nilai |
|---|---|---|
| role (preferred=1, related=0.5) | 0.25 | |
| skills (proporsi cocok) | 0.25 | 0.5 kalau tidak dikonfigurasi |
| seniority | 0.15 | |
| lokasi dan mode kerja | 0.15 | |
| gaji ≥ `salary_floor` | 0.10 | 0.5 kalau tidak diketahui |
| kebaruan | 0.10 | |

Kalau ada `hard_exclusions` yang cocok, skor menjadi 0 dengan alasan "Excluded". Preferensi diambil dari `search.preferences` (snapshot saat run dibuat). Untuk run ad-hoc dan `url`, pakai preferensi kosong (semua bernilai netral).

Perbedaan dari jobradar: kalau `preferred_roles` dan `related_roles` sama-sama kosong, fitur role bernilai 0.5 ("? Roles not configured"), bukan 0, supaya preferensi kosong benar-benar netral. `preferred_work_modes` memakai enum API (`onsite`/`remote`/`hybrid`) dan juga cocok dengan label LinkedIn berbahasa Indonesia (Di Kantor/Jarak Jauh/Hibrida).

## 8. Batas dan aturan keamanan

| Aturan | Nilai default (env) |
|---|---|
| Maks hasil per search | 10 (`MAX_RESULTS`, hard cap 10) |
| Maks halaman detail per search | 5 (`MAX_DETAIL_PAGES`) |
| Batas waktu per search | 180 dtk (`SEARCH_TIMEOUT_SECONDS`) |
| Maks search per run | 10 (`MAX_SEARCHES_PER_RUN`) |
| Jeda minimum antar run | 30 menit (`MIN_RUN_INTERVAL_MINUTES`) |
| Run paralel | Tidak ada. Hanya satu run aktif, dan profil browser dikunci |
| Halaman per search | Hanya 1 (tanpa paginasi) |

Aturan lain:
- Tidak ada aksi tulis ke LinkedIn, auto-apply, stealth, proxy, atau bypass CAPTCHA. Kalau terdeteksi challenge, run berhenti dan pengguna menyelesaikannya manual lewat noVNC.
- Path profil, cookie, dan isi sesi tidak boleh muncul di log maupun respons API.
- `API_KEY` wajib diisi. Container menolak start kalau kosong, sama seperti `VNC_PASSWORD`.
- Port hanya di-bind ke `BIND_IP` (LAN).
- Saat startup, run yang masih `running` atau `queued` ditandai `interrupted`, lalu lock profil yang basi dibersihkan.

## 9. Konfigurasi (env)

| Var | Wajib | Default | Keterangan |
|---|---|---|---|
| `API_KEY` | ya | – | Untuk header `X-API-Key` |
| `VNC_PASSWORD` | ya | – | Password noVNC (maks 8 karakter dipakai) |
| `BIND_IP` | | `0.0.0.0` | Isi dengan IP LAN container |
| `PUBLIC_NOVNC_URL` | | `http://<BIND_IP>:6080/vnc.html` | Dikirim di respons `login/start` |
| `CALLBACK_ALLOWED_HOSTS` | | (kosong = callback ditolak) | Daftar host dipisah koma, misalnya `n8n.lan,192.168.1.20` |
| `DATA_DIR` | | `/data` | |
| `TZ` | | `Asia/Jakarta` | Hanya untuk log. Data tetap disimpan dalam UTC |
| `MAX_RESULTS`, `MAX_DETAIL_PAGES`, `SEARCH_TIMEOUT_SECONDS`, `MAX_SEARCHES_PER_RUN`, `MIN_RUN_INTERVAL_MINUTES` | | lihat §8 | |
| `LOGIN_TIMEOUT_MINUTES` | | `15` | Browser login manual ditutup otomatis setelah selang ini, supaya run tidak terblokir selamanya |
| `PLAYWRIGHT_VERSION` | | `1.55.0` | Versi paket Playwright saat build |
| `APP_VERSION` | | `dev` | Diisi `deploy/update.sh` dengan commit git pendek. Dikembalikan di `/health` sebagai `version`. Jangan diisi di `.env` |

## 10. Struktur proyek (target)

```text
KerjaRadarBrowser/
├── CLAUDE.md
├── README.md
├── requirements.txt          # fastapi, uvicorn, playwright (versi dipin sesuai image)
├── Dockerfile
├── docker-compose.yml
├── entrypoint.sh
├── supervisord.conf
├── login.sh                  # fallback CLI login (tanpa API)
├── .env.example
├── .gitattributes            # paksa LF (skrip shell dikerjakan di Windows, dijalankan di Linux)
├── .dockerignore
├── deploy/
│   ├── install.sh            # instalasi VM: Docker, deploy key, clone, .env, timer
│   ├── update.sh             # auto-update: git fetch, tunda kalau sibuk, build, cek /health, rollback
│   └── systemd/              # kerjaradar-update.service + .timer (tiap 5 menit)
├── kerjaradar/
│   ├── __init__.py
│   ├── __main__.py           # python -m kerjaradar {serve|login|check}
│   ├── config.py             # baca env, validasi
│   ├── api.py                # FastAPI app, auth X-API-Key, routes
│   ├── models.py             # Pydantic schema request/response
│   ├── store.py              # SQLite, satu writer, migrasi
│   ├── browser.py            # BrowserSession, ProfileLock, assert_authenticated
│   ├── session.py            # check / login start / finish
│   ├── urls.py               # pembentukan URL pencarian (§6.3)
│   ├── collector.py          # ekstraksi kartu + detail, batas waktu
│   ├── scoring.py            # score-v1
│   ├── runner.py             # antrean run serial, status, cancel
│   ├── worker.py             # satu thread pemilik semua objek Playwright
│   ├── services.py           # wiring store + worker + runner + session
│   └── callbacks.py          # kirim callback + retry + allowlist
├── tests/
│   └── fixtures/             # HTML LinkedIn yang disanitasi
├── n8n/
│   ├── daily-digest.json     # workflow siap import (lihat docs/n8n.md)
│   └── adhoc-search.json
└── docs/
    ├── SPEC.md               # dokumen ini
    └── n8n.md
```

## 11. Bagian jobradar yang boleh disalin

Salin dari `F:\Hasan\SANDBOX\LinkedinScrapper\jobradar\`, lalu sesuaikan. Jangan import langsung.

| Sumber | Ke | Catatan |
|---|---|---|
| `browser.py` (`ProfileLock`, `assert_authenticated`, `BrowserSession`) | `kerjaradar/browser.py` | Tambahkan mode headed untuk login di `DISPLAY=:99` |
| `collector.py` (selector semantic dan klasik, parser gaji, work mode, filter noise) | `kerjaradar/collector.py` | Pisahkan dari store: collector **mengembalikan** daftar job, dan runner yang menyimpannya |
| `scoring.py`, `models.py` (`Job`, `Preferences`, `ScoreResult`) | `kerjaradar/scoring.py` | Pertahankan `score-v1` |
| `tests/test_collector*.py`, `tests/test_scoring.py` beserta fixture | `tests/` | Sesuaikan import |

Kesalahan jobradar yang **tidak boleh** diulang:
1. Search version baru di setiap run, yang membuat job lama muncul lagi sebagai baru.
2. URL pencarian dibentuk hanya dari keywords, sehingga lokasi diabaikan.
3. Error satu kategori menghentikan semua kategori.
4. Status run hanya di memori, sehingga hilang saat restart.
5. Run ganda dibalas 400, padahal seharusnya 409.

## 12. Rencana implementasi

Setiap langkah disertai test dan diakhiri dengan `python -m unittest discover -s tests -v` yang hijau.

1. **Kerangka:** `config.py`, `store.py` dengan skema §4 dan migrasi awal, `__main__.py`, serta `requirements.txt`.
2. **`urls.py`:** pembentukan URL dari search, plus validasi `url` ad-hoc.
3. **Salin `browser.py`, `collector.py`, `scoring.py`:** test collector memakai fixture HTML dan Chromium headless (seperti test jobradar).
4. **`runner.py`:** antrean serial, status per item, aturan stop (`needs_login`/`challenge`) versus lanjut, pembatalan, jeda minimum, dan pemulihan saat startup. Test memakai collector palsu.
5. **`api.py`:** semua endpoint §6, auth key, dan kode HTTP (202/409/422/429). Test memakai `TestClient`.
6. **`session.py`:** check, login start, dan finish.
7. **`callbacks.py`:** POST, retry, dan allowlist host. Test memakai server HTTP lokal.
8. **Docker:** sesuaikan Dockerfile dan supervisord (uvicorn `kerjaradar.api:app`). Push ke GitHub, lalu pasang di VM Proxmox dengan `deploy/install.sh`.
9. **Workflow n8n:** `n8n/daily-digest.json` dan `n8n/adhoc-search.json` sesuai `docs/n8n.md`.
10. **Uji end-to-end** sesuai §13.

## 13. Checklist uji end-to-end (di Proxmox)

- [ ] `sudo bash install.sh --repo …` di VM baru selesai tanpa error. `supervisorctl status` menunjukkan semua proses RUNNING, dan `systemctl status kerjaradar-update.timer` aktif.
- [ ] Push commit kecil. Dalam ±5 menit `/health` menampilkan `version` commit itu.
- [ ] Push saat run aktif. Log `journalctl -u kerjaradar-update` mencatat "ditunda", lalu update jalan setelah run selesai.
- [ ] Push commit yang membuat `/health` gagal. VM kembali ke commit sebelumnya, dan commit gagal itu tidak dicoba ulang sampai ada commit baru.
- [ ] `GET /health` mengembalikan ok. `GET /api/searches` tanpa key mengembalikan 401.
- [ ] Jalankan `POST /api/session/login/start`, login di noVNC, lalu `POST /api/session/login/finish`. Status sesi menjadi `authenticated`.
- [ ] Buat search "Backend Jakarta". Jalankan `POST /api/runs` dan tunggu sampai `completed`. `GET /api/jobs?run_id=…` berisi paling banyak 10 job.
- [ ] Run kedua yang langsung dijalankan mendapat 429 (jeda minimum). Run saat run lain aktif mendapat 409.
- [ ] Ulangi run setelah jeda. Job yang sama tidak lagi bertanda `is_new`.
- [ ] Restart container di tengah run. Run berubah `interrupted`, dan run baru bisa dimulai.
- [ ] Ganti nama folder profil sementara. Run menghasilkan `needs_login`, dan n8n mengirim email login ulang.
- [ ] Workflow n8n `daily-digest` mengirim email. `adhoc-search` mengembalikan hasil ke form.
