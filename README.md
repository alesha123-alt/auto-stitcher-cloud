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

Setiap topik Telegram menyimpan link folder outro-nya sendiri di
Cloudflare Workers KV. Kirim link folder Google Drive ke sebuah topik
untuk menyimpannya, lalu kirim file video utama ke topik yang sama:
sistem mengunduh video tersebut dari Telegram, mengambil satu klip outro
acak dari folder topik itu, menggabungkannya dengan potongan acak tepat
3 detik dari outro (dinormalisasi ke vertikal 1080×1920, 30 fps), lalu
mengirim hasil render kembali ke topik yang sama.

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
| `OUTRO_DRIVE_URL` | (Opsional) Link folder outro default, dipakai hanya bila topik belum menyimpan link sendiri |

Data per-video (`chat_id`, `thread_id`, `file_id`, `hook_text`,
`outro_drive_url`) dikirim lewat `client_payload` dari Worker, bukan dari
secrets. `file_id`, chat ID, dan link outro di-mask di log workflow agar
tidak tampil di log publik.

### 3. Cloudflare Worker

Worker membutuhkan variabel/secrets berikut:

| Variabel | Jenis | Isi |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | secret | Token bot Telegram |
| `GITHUB_OWNER` | var | `alesha123-alt` |
| `BOT_USERNAME` | (Opsional) Username bot tanpa `@`; bila diisi, perintah `@botlain` di grup diabaikan |
| `GITHUB_REPO` | var | `auto-stitcher-cloud` |
| `GITHUB_PAT` | secret | Personal Access Token GitHub yang berizin memicu `repository_dispatch` pada repo ini (classic PAT scope `repo`, atau fine-grained PAT dengan akses Contents read/write pada repo ini) |
| `OUTRO_STORE` | KV binding | KV namespace penyimpan state JSON per topik, key `topic:chat_id:thread_id` (`general` untuk chat tanpa topik) |

Buat KV namespace-nya, isi `id`-nya di `worker/wrangler.toml`, lalu deploy:

```bash
cd worker
npx wrangler kv namespace create OUTRO_STORE
# ganti REPLACE_WITH_KV_NAMESPACE_ID di wrangler.toml dengan id hasilnya
npx wrangler secret put TELEGRAM_BOT_TOKEN
npx wrangler secret put GITHUB_PAT
npx wrangler deploy
```

Lalu arahkan webhook Telegram ke URL Worker:

```
https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook?url=<URL_WORKER>
```

## Cara memakai

Alur per topik:

1. **Simpan folder aset topik** — kirim pesan teks berisi link folder
   Google Drive klip outro ke topik tersebut. Bot membalas
   `✅ Link folder aset untuk topik ini berhasil disimpan! ...`.
   Kirim link baru kapan pun untuk menggantinya; ketik `/cekfolder` untuk
   melihat link yang tersimpan dan `/stok` untuk ringkasan status topik. Topik lain tidak terpengaruh.
2. **Proses video** — kirim **file video** ke topik yang sama, sebagai
   video biasa atau dokumen video. **Caption** pada video dipakai sebagai
   **hook text** — judul yang ditempel hanya pada klip utama, bukan pada
   outro. Tanpa caption, video diproses bersih tanpa teks.

Perintah bot (di grup boleh ditulis dengan akhiran `@username_bot`,
mis. `/start@namabot`): `/start` panduan, `/utama` mengatur folder
Video Utama, `/outro` mengatur folder Video Akhir (Outro),
`/cekfolder` melihat folder tersimpan, `/stok` status stok topik,
`/resetstok` mereset stok terpakai, `/reminder` mengatur pengingat
harian, `/batal` membatalkan penantian input, `/id` menampilkan chat
ID dan thread ID. `/utama` dan `/outro` mendukung alur tanya-jawab 2 langkah:
ketik perintahnya (mis. dari menu grup), bot meminta link, lalu kirim
link folder Drive berikutnya untuk menyimpannya. Cara langsung juga
tetap bisa: `/utama <link>`, `/outro <link>`, mengirim 2 link Drive
sekaligus dalam satu pesan (link ke-1 = Video Utama, link ke-2 =
Outro), atau 1 link tanpa perintah (disimpan sebagai folder outro).
State tiap topik disimpan sebagai JSON di KV dengan key
`topic:<chat_id>:<thread_id|general>` berisi `main_url`, `outro_url`,
`used_files`, `awaiting_field`, `awaiting_count`, `reminder`,
`last_generated_date`, dan `today_count`; menyimpan folder Video Utama
baru mereset `used_files`.

Untuk render batch dari folder, ketik `buatkan video` di topik: bot
memeriksa folder Video Utama dan Outro sudah terisi, lalu meminta
jumlah video (bilangan bulat 1–30) — render tidak pernah berjalan
tanpa angka valid. Bentuk langsung `buatkan video 6` atau
`buatkan 6 video` juga bisa. Balasan bukan angka saat bot menunggu
jumlah akan ditolak dengan peringatan; perintah `/` apa pun
membatalkan penantian jumlah lalu menjalankan perintah itu, dan
`/batal` membatalkan penantian jumlah maupun link. Dispatch batch
mengirim `count`, `main_url`, dan `outro_url` ke GitHub Actions serta
mencatat `last_generated_date` (WIB) dan `today_count` topik.

Pengingat produksi cerdas berjalan pukul 05.00, 12.00, dan 19.00 WIB
(cron UTC `0 22`, `0 5`, `0 12` pada `[triggers]` di `wrangler.toml`,
atau pasang manual di Cloudflare Settings → Trigger Events): topik
yang foldernya lengkap, pengingatnya aktif, dan belum berproduksi hari
ini (berdasarkan `last_generated_date` WIB) menerima pesan pengingat
sesuai jamnya. Atur dengan `/reminder`, `/reminder on`, atau
`/reminder off` per topik. Bila binding KV `OUTRO_STORE`
belum terpasang, perintah tanpa KV (`/start`, `/id`) tetap dibalas
normal, sedangkan perintah yang membutuhkan KV membalas peringatan
jelas; webhook selalu dibalas HTTP 200 agar antrean Telegram tidak
macet.

Bot membalas "⏳ Permintaan diterima! Sedang menyiapkan server untuk
membuat 1 video...", lalu satu pesan status progres di topik yang sama
diperbarui langsung mengikuti tahapan proses (mengunduh bahan, jumlah
stok klip outro ditemukan, merender, mengunggah, selesai) lengkap dengan
status "mengirim video..." saat unggahan berlangsung. Hasil render
dikirim balik ke topik yang sama dengan caption bukti durasi, mis.
`Durasi: 12.0s -> 15.0s`. Bila topik belum menyimpan link dan secret
default juga kosong, bot mengirim pesan error agar link folder dikirim
ke topik itu terlebih dahulu. Pesan teks biasa tanpa link Drive/video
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
- Bila unduhan video utama gagal, ukurannya melebihi 20 MB, link outro
  topik belum diatur, atau folder outro kosong/gagal diunduh, bot
  mengirim pesan error yang jelas ke chat dan workflow berhenti dengan
  status gagal.
