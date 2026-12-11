# auto-stitcher-cloud

Sistem produksi video otomatis berbasis cloud:

```
Telegram ──► Cloudflare Worker ──► GitHub Actions ──► Telegram
                  │                       │
                  │                       ├─ unduh folder Drive (gdown)
                  │                       ├─ ffmpeg: video utama + outro 3 detik
                  └─ repository_dispatch  └─ sendVideo hasil render
Google Drive ─────────────────────────────┘
```

Kirim satu pesan ke bot Telegram berisi link folder Google Drive klip utama.
Sistem akan mengunduh folder tersebut dan folder outro, menggabungkan setiap
video utama dengan potongan acak tepat 3 detik dari salah satu video outro
(dinormalisasi ke vertikal 1080×1920, 30 fps), lalu mengirim tiap hasil
render kembali ke chat yang sama.

## Struktur repo

| File | Fungsi |
|---|---|
| `scripts/process_videos.py` | Pipeline utama: unduh Drive, render ffmpeg, kirim ke Telegram |
| `.github/workflows/stitcher.yml` | Workflow GitHub Actions, dipicu `repository_dispatch` tipe `render_batch` |
| `worker/index.js` | Cloudflare Worker penerima webhook Telegram |
| `worker/wrangler.toml` | Konfigurasi deploy Worker |

## Persiapan

### 1. Folder Google Drive

- Siapkan **folder utama** berisi klip video yang akan diproses
  (`.mp4`, `.mov`, `.mkv`, `.avi`, `.webm` — subfolder ikut dicari).
- Siapkan **folder outro** berisi klip outro berdurasi **lebih dari 3 detik**.
- Bagikan kedua folder dengan akses **"Siapa saja yang memiliki link"**
  agar `gdown` dapat mengunduhnya tanpa login.

### 2. Secrets GitHub

Di repo ini buka **Settings → Secrets and variables → Actions**, lalu
tambahkan:

| Secret | Isi |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Token bot Telegram (dari @BotFather) |
| `OUTRO_DRIVE_URL` | Link folder Google Drive berisi klip outro |

Data per-batch (`chat_id`, `thread_id`, `main_drive_url`, `hook_text`)
dikirim lewat `client_payload` dari Worker, bukan dari secrets. Link folder
utama dan chat ID di-mask di log workflow agar tidak tampil di log publik.

### 3. Cloudflare Worker

Worker membutuhkan variabel/secrets berikut:

| Variabel | Jenis | Isi |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | secret | Token bot Telegram |
| `GITHUB_OWNER` | var | `alesha123-alt` |
| `GITHUB_REPO` | var | `auto-stitcher-cloud` |
| `GITHUB_PAT` | secret | Personal Access Token GitHub yang berizin memicu `repository_dispatch` pada repo ini (classic PAT scope `repo`, atau fine-grained PAT dengan akses Contents read/write pada repo ini) |

Deploy dengan Wrangler:

```bash
cd worker
npx wrangler secret put TELEGRAM_BOT_TOKEN
npx wrangler secret put GITHUB_PAT
npx wrangler deploy
```

Lalu arahkan webhook Telegram ke URL Worker:

```
https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook?url=<URL_WORKER>
```

## Cara memakai

Kirim pesan ke bot (chat pribadi atau grup/topik forum). Teks apa pun di
luar link akan dipakai sebagai **hook text** — judul yang ditempel hanya
pada klip utama, bukan pada outro.

Contoh format pesan:

```
Judul Hook Video Kamu
https://drive.google.com/drive/folders/XXXX
```

Link saja tanpa teks juga bisa (tanpa judul). Bot membalas bahwa batch
diterima, lalu video hasil dikirim satu per satu ke chat/topik yang sama,
ditutup pesan ringkasan jumlah berhasil/gagal.

## Perilaku render

- Outro dipilih acak per video utama; titik potong 3 detik juga acak.
- Video dinormalisasi ke 1080×1920 (`scale`+`crop`), 30 fps, `yuv420p`;
  audio stereo 44100 Hz. Video tanpa trek audio diberi trek hening agar
  penggabungan tidak error.
- Hook text dibungkus maks. 24 karakter/baris dan ditempel di bagian atas
  klip utama dengan kotak latar semi-transparan. Teks diberikan ke
  `drawtext` lewat `textfile` + `expansion=none` agar karakter khusus
  (`\`, `:`, `'`, `%`) tampil persis dan tidak merusak filtergraph.
- Metadata lama dibuang (`-map_metadata -1`); output MP4 H.264 CRF 23 +
  AAC 128k dengan `+faststart`.
- Bila folder kosong atau unduhan gagal, bot mengirim pesan error ke chat
  dan workflow berhenti dengan status gagal.
