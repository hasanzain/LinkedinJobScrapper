# Flow n8n untuk KerjaRadar API

Dokumen ini menjelaskan workflow n8n yang memanggil KerjaRadar API. Kontrak API lengkapnya ada di [SPEC.md](SPEC.md) §6.
File workflow siap-import: `n8n/daily-digest.json` dan `n8n/adhoc-search.json`. Setelah import, isi node **Config** (`baseUrl`, `novncUrl`, dan untuk digest `emailTo`, `emailFrom`, `minScore`), lalu pilih credential **KerjaRadar API** di setiap node HTTP dan credential **SMTP** di setiap node Send Email. Kedua file belum diuji di instance n8n; kalau import menolak versi node, buat ulang node itu mengikuti tabel di bawah.

## Persiapan di n8n

1. **Credential "Header Auth"** bernama `KerjaRadar API`: Name `X-API-Key`, Value = `API_KEY` dari `.env` KerjaRadar.
2. **Credential email:** SMTP atau Gmail OAuth.
3. **Env n8n `WEBHOOK_URL`** diisi alamat LAN n8n, misalnya `http://192.168.1.20:5678/`. Tujuannya agar `$execution.resumeUrl` bisa dijangkau dari container KerjaRadar.
4. Di KerjaRadar, isi `CALLBACK_ALLOWED_HOSTS` dengan host n8n (misalnya `192.168.1.20`).
5. **Workflow Settings → Timezone** diisi `Asia/Jakarta`.

## Flow 1: Digest harian (utama)

Memakai callback ke resume URL, sehingga tidak perlu polling.

```text
[Schedule Trigger 07:00]
        │
        ▼
[Set: Config]  baseUrl, minScore=60, emailTo, novncUrl
        │
        ▼
[HTTP: POST /api/runs]  body {"callback_url": "{{$execution.resumeUrl}}"}
        │  (Never Error ON, Include Status ON)
        ▼
[Switch: statusCode]
   ├── 202 ──────────────► [Wait: On Webhook Call, timeout 40 mnt]
   │                              │ (body callback = ringkasan run)
   │                              ▼
   │                       [Switch: $json.body.status]
   │                          ├── completed / partial ─► [HTTP: GET /api/jobs?run_id=…&only_new=true&min_score=60]
   │                          │                                │
   │                          │                                ▼
   │                          │                         [IF count > 0] ─ tidak ─► (opsional) email "tidak ada lowongan baru"
   │                          │                                │ ya
   │                          │                                ▼
   │                          │                         [Code: susun HTML] ─► [Send Email: digest]
   │                          ├── needs_login / challenge ─► [Send Email: login ulang]
   │                          └── lainnya ─► [Send Email: run gagal + error per item]
   │                   (timeout Wait) ─► [Send Email: run tidak selesai]
   ├── 409 (run lain aktif) ─► [Send Email: dilewati] / stop
   ├── 429 (terlalu cepat)   ─► stop
   └── lainnya / koneksi gagal ─► [Send Email: server tidak bisa dihubungi]
```

Detail node:

| Node | Setting |
|---|---|
| Schedule Trigger | Interval harian, jam 7 |
| Set "Config" | `baseUrl`=`http://<ip-kerjaradar>:8000`, `minScore`=60, `emailTo`, `novncUrl`=`http://<ip-kerjaradar>:6080/vnc.html` |
| HTTP "Start run" | POST `{{$('Config').item.json.baseUrl}}/api/runs`. Authentication: Generic → Header Auth → `KerjaRadar API`. Body JSON `{"callback_url": "{{ $execution.resumeUrl }}"}`. Options → Response: *Include Response Headers and Status* ON dan *Never Error* ON |
| Wait | Resume: *On Webhook Call*, HTTP Method POST. *Limit Wait Time* ON, 40 menit |
| HTTP "Jobs" | GET `/api/jobs`. Query: `run_id`=`{{$json.body.id}}`, `only_new`=`true`, `min_score`=`{{$('Config').item.json.minScore}}`, `limit`=`20` |
| Code "HTML" | Lihat contoh di bawah |
| Send Email | To `{{$('Config').item.json.emailTo}}`, Subject dan HTML dari node Code |

Batas waktu Wait = `MAX_SEARCHES_PER_RUN × SEARCH_TIMEOUT_SECONDS` ditambah margin. Untuk 10 × 3 menit, nilai 40 menit sudah aman.

`minScore`=60 hanya masuk akal kalau search punya `preferences`. Tanpa preferensi, semua fitur bernilai netral dan job baru mendapat skor 55, sehingga tidak ada yang lolos filter. Isi preferensi di setiap search, atau turunkan `minScore`.

### Alternatif tanpa callback (polling)

Gunakan ini kalau n8n tidak bisa dijangkau dari container KerjaRadar.

```text
POST /api/runs {} → [Wait 30 dtk] → [GET /api/runs/{id}]
   → [IF status ∈ {queued,running} AND $runIndex < 80] ─ ya ─► kembali ke Wait
   → tidak ─► Switch status (sama seperti di atas)
```

### Contoh Code node "HTML"

```javascript
const jobs = $json.jobs || [];
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const rows = jobs.map(j => `
  <tr>
    <td style="text-align:center"><b>${j.score}</b></td>
    <td><a href="${esc(j.url)}">${esc(j.title)}</a><br><small>${esc(j.company)}</small></td>
    <td>${esc(j.location)}${j.work_mode ? ' · ' + esc(j.work_mode) : ''}</td>
    <td><small>${(j.reasons || []).filter(r => r.startsWith('+')).slice(0, 3).map(r => esc(r.slice(2))).join('<br>')}</small></td>
    <td><small>${esc(j.search_name)}</small></td>
  </tr>`).join('');
const date = $now.setZone('Asia/Jakarta').toFormat('dd LLL yyyy');
return [{ json: {
  subject: `KerjaRadar: ${jobs.length} lowongan baru (${date})`,
  html: `<table border="1" cellpadding="6" cellspacing="0" style="border-collapse:collapse;font-family:sans-serif;font-size:13px">
    <tr><th>Skor</th><th>Posisi</th><th>Lokasi</th><th>Alasan</th><th>Search</th></tr>${rows}</table>`
}}];
```

### Email "login ulang"

```text
Subject: KerjaRadar: sesi LinkedIn perlu login ulang
1. Buka {{novncUrl}} dan masukkan password VNC.
2. Jalankan workflow "KerjaRadar login" (atau curl POST /api/session/login/start).
3. Login LinkedIn di jendela Chromium yang muncul di noVNC.
4. Jalankan POST /api/session/login/finish, lalu pastikan status = authenticated.
```

## Flow 2: Pencarian ad-hoc lewat form

```text
[n8n Form Trigger]  field: Kata kunci (wajib), Lokasi, Diposting dalam (day/week/month/any)
        │
        ▼
[HTTP: POST /api/runs]  {"adhoc": {...}, "callback_url": "{{$execution.resumeUrl}}"}
        │
        ▼
[Wait: On Webhook Call, 10 mnt]
        │
        ▼
[HTTP: GET /api/jobs?run_id=…&min_score=0&limit=10]
        │
        ▼
[Form Ending / Respond]  tampilkan tabel hasil
```

Kalau API membalas 409 atau 429, tampilkan pesan "scraping lain sedang berjalan atau baru saja selesai, coba lagi nanti".

Variasi: field "URL pencarian LinkedIn" → body `{"url": "<url>"}`. URL bisa disalin dari browser setelah filter diatur di LinkedIn.

## Flow 3: Bantuan login (opsional)

Workflow kecil dengan Manual Trigger atau Form, terdiri dari dua cabang:

- **Mulai:** `POST /api/session/login/start`, lalu tampilkan `novnc_url`.
- **Selesai:** `POST /api/session/login/finish`, lalu tampilkan status sesi.

## Kelola search dari n8n

Search dibuat atau diubah lewat HTTP Request ke `/api/searches`, atau langsung dari halaman `/docs` (OpenAPI). Bisa juga dibuatkan workflow form untuk menambah search baru.
