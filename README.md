# auto-stitcher-cloud

Sistem produksi video otomatis berbasis cloud:

```
Telegram ──► Cloudflare Worker ──► GitHub Actions ──► Telegram
(file video)      │                       │
                  │                       ├─ unduh video utama (Bot API getFile)
                  │                       ├─ unduh folder outro Drive (gdown)
                  │                       ├─ ffmpeg: video utama + outro 3 detik
                  └─ repository_dispatch  └─ sendVideo hasil render
Google Drive (outro) ─────────────────────┘
```

Kirim file video utama langsung ke bot Telegram. Sistem mengunduh video
tersebut dari Telegram, mengambil satu klip outro acak dari folder Google
Drive, menggabungkannya dengan potongan acak tepat 3 detik dari outro
(dinormalisasi ke vertikal 1080×1920, 30 fps), lalu mengirim hasil render
kembali ke chat yang sama.

## Struktur repo

| File | Fungsi |
|---|---|
| `scripts/process_videos.py` | Pipeline utama: unduh Drive, render ffmpeg, kirim ke Telegram |
| `.github/workflows/stitcher.yml` | Workflow GitHub Actions, dipicu `repository_dispatch` tipe `render_batch` |
| `worker/index.js` | Cloudflare Worker penerima webhook Telegram |
| `worker/wrangler.toml` | Konfigurasi deploy Worker |

## Persiapan

### 1. Folder Google Drive (outro)

- Siapkan **folder outro** berisi klip outro berdurasi **lebih dari 3 detik**
  (`.mp4`, `.mov`, `.mkv`, `.avi`, `.webm` — subfolder ikut dicari).
- Bagikan folder tersebut dengan akses **"Siapa saja yang memiliki link"**
  agar `gdown` dapat mengunduhnya tanpa login.
- Video utama **tidak** lewat Drive: video dikirim langsung sebagai file
  video di Telegram (maks. **20 MB**, batas unduhan Bot API).

### 2. Secrets GitHub

Di repo ini buka **Settings → Secrets and variables → Actions**, lalu
tambahkan:

| Secret | Isi |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Token bot Telegram (dari @BotFather) |
| `OUTRO_DRIVE_URL` | Link folder Google Drive berisi klip outro |

Data per-video (`chat_id`, `thread_id`, `file_id`, `hook_text`) dikirim
lewat `client_payload` dari Worker, bukan dari secrets. `file_id` dan chat
ID di-mask di log workflow agar tidak tampil di log publik.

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

Kirim **file video** ke bot (chat pribadi atau grup/topik forum), sebagai
video biasa atau dokumen video. **Caption** pada video dipakai sebagai
**hook text** — judul yang ditempel hanya pada klip utama, bukan pada
outro. Tanpa caption, video diproses bersih tanpa teks.

Contoh: lampirkan video, isi caption `Judul Hook Video Kamu`, kirim.

Bot membalas bahwa video sedang diproses (dengan atau tanpa teks hook),
lalu hasil render dikirim balik ke chat/topik yang sama dengan caption
bukti durasi, mis. `Durasi: 12.0s -> 15.0s`. Pesan teks biasa tanpa video
diabaikan (kecuali `/start` untuk panduan).

## Perilaku render

- Outro dipilih acak per video utama; titik potong 3 detik juga acak.
- Video dinormalisasi ke 1080×1920 (`scale` Lanczos + `crop`), 30 fps,
  `yuv420p`; audio stereo 44100 Hz. Video tanpa trek audio diberi trek
  hening agar penggabungan tidak error.
- Hook text dibungkus maks. 24 karakter/baris dan ditempel di bagian atas
  klip utama dengan kotak latar semi-transparan. Teks diberikan ke
  `drawtext` lewat `textfile` + `expansion=none` agar karakter khusus
  (`\`, `:`, `'`, `%`) tampil persis dan tidak merusak filtergraph.
- Metadata lama dibuang (`-map_metadata -1`); output MP4 H.264 High
  Profile level 4.2, preset `medium`, CRF 18 + AAC 192k dengan
  `+faststart`, dikirim via `sendVideo` dengan `width=1080`,
  `height=1920`, dan `supports_streaming=true` agar Telegram menampilkan
  resolusi penuh. Bila hasil CRF 18 melebihi batas kirim Telegram 50 MB,
  render otomatis turun tangga kualitas (CRF 23, lalu CRF 28) sampai
  dapat dikirim.
- Bila unduhan video utama gagal, ukurannya melebihi 20 MB, atau folder
  outro kosong/gagal diunduh, bot mengirim pesan error yang jelas ke chat
  dan workflow berhenti dengan status gagal.
