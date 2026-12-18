# auto-stitcher-cloud

Sistem produksi video otomatis berbasis cloud:

```
Telegram ──► Cloudflare Worker ──► GitHub Actions ──► Telegram
(buatkan video)   │                       │
                  │                       ├─ unduh folder Video Utama (gdown)
                  │                       ├─ unduh folder outro Drive (gdown)
                  │                       ├─ ffmpeg: video utama + outro 3 detik
                  └─ repository_dispatch  └─ sendVideo hasil render
Google Drive (utama + outro) ─────────────┘
```

Setiap topik Telegram menyimpan folder Video Utama dan folder Video
Akhir (Outro) Google Drive-nya sendiri di Cloudflare Workers KV.
Atur kedua folder dengan `/utama` dan `/outro`, lalu ketik
`buatkan video` dan balas dengan jumlah video (1–30): sistem mengambil
video utama dari folder topik itu, menggabungkannya dengan potongan
acak tepat 3 detik dari klip outro (dinormalisasi ke vertikal
1080×1920, 30 fps), lalu mengirim hasil render kembali ke topik yang
sama. File video yang dikirim langsung ke chat tidak diproses.

## Struktur repo

| File | Fungsi |
|---|---|
| `scripts/process_videos.py` | Pipeline utama: unduh Drive, render ffmpeg, kirim ke Telegram |
| `.github/workflows/stitcher.yml` | Workflow GitHub Actions (timeout job 20 menit, notifikasi Telegram bila gagal/dibatalkan), dipicu `repository_dispatch` tipe `stitch_batch` |
| `worker/index.js` | Cloudflare Worker: `GET /` health check, `POST /` & `POST /webhook` webhook Telegram, `POST /mark-used` sinkronisasi stok |
| `wrangler.toml` | Konfigurasi permanen Worker di root repo (binding KV, vars, cron) untuk Workers Builds & `wrangler deploy` |

## Persiapan

### 1. Folder Google Drive (Video Utama & Outro)

- Siapkan **folder Video Utama** berisi video utama dan **folder outro**
  berisi klip outro berdurasi **lebih dari 3 detik**
  (`.mp4`, `.mov`, `.mkv`, `.avi`, `.webm` — subfolder ikut dicari).
- Bagikan kedua folder tersebut dengan akses **"Siapa saja yang memiliki
  link"** agar `gdown` dapat mengunduhnya tanpa login.
- File video yang dikirim langsung ke chat Telegram **tidak diproses**;
  seluruh produksi berjalan dari kedua folder Drive lewat perintah
  `buatkan video`.

### 2. Secrets GitHub

Di repo ini buka **Settings → Secrets and variables → Actions**, lalu
tambahkan:

| Secret | Isi |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Token bot Telegram (dari @BotFather) |
| `WORKER_URL` | URL Worker (mis. `https://tele-stitcher-bridge.<subdomain>.workers.dev`), tujuan sinkronisasi `used_files` |
| `MARK_USED_SECRET` | Secret bersama endpoint `POST /mark-used`; nilainya sama dengan secret Worker |

Data per-batch (`chat_id`, `thread_id`, `topic_key`, `count`,
`main_url`, `outro_url`, dan objek `meta` berisi
`last_outro_id`, `last_outro_start`, `last_outro_duration`,
`outro_min_seconds`, `outro_max_seconds`, `file_code`,
`main_request`, `outro_request`) dikirim lewat
`client_payload` dari Worker, bukan dari secrets — inilah satu-satunya
kontrak payload antara Worker, workflow, dan skrip Python. Field
kecil dikelompokkan dalam `meta` karena GitHub membatasi
`client_payload` maksimal 10 properti tingkat atas (HTTP 422).
Daftar `used_files` tidak ikut dikirim lewat payload (panjangnya
tumbuh tanpa batas dan bisa menabrak batas ukuran kiriman);
skrip Python mengambilnya dari endpoint Worker `POST /used-files`
dengan secret yang sama seperti `/mark-used`, dan membatalkan
batch bila pengambilan gagal agar tidak ada stok terambil dua kali. Chat ID, topic key, dan
link folder di-mask di log workflow agar tidak tampil di log publik.

### 3. Cloudflare Worker

Worker membutuhkan variabel/secrets berikut:

| Variabel | Jenis | Isi |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | secret | Token bot Telegram |
| `TELEGRAM_WEBHOOK_SECRET` | secret | (Sangat disarankan) Secret verifikasi webhook: Worker hanya menerima request Telegram yang header `X-Telegram-Bot-Api-Secret-Token`-nya cocok. Tanpa ini, siapa pun yang menemukan URL Worker dapat mengirim update palsu. Nilai yang sama dipasang sebagai `secret_token` saat `setWebhook`. Endpoint `/mark-used` tidak memakai secret ini |
| `GITHUB_OWNER` | var | `alesha123-alt` |
| `BOT_USERNAME` | (Opsional) Username bot tanpa `@`; bila diisi, perintah `@botlain` di grup diabaikan |
| `ALLOWED_CHAT_IDS` | var | (Opsional) Daftar chat ID grup yang diizinkan memakai bot, dipisah koma. Grup di luar daftar diabaikan diam-diam (kecuali `/id` untuk melihat ID grup baru); chat pribadi selalu diizinkan. Kosong = semua grup diizinkan. Diatur di `wrangler.toml` bagian `[vars]` atau dashboard Cloudflare Worker → Settings → Variables |
| `OUTRO_MIN_SECONDS` / `OUTRO_MAX_SECONDS` | var | (Opsional) Rentang durasi outro bawaan global dalam detik (bawaan 3 dan 5). Tiap topik dapat menimpanya dari Telegram dengan `/outrodurasi MIN MAX` |
| `GITHUB_REPO` | var | `auto-stitcher-cloud` |
| `GITHUB_PAT` | secret | Personal Access Token GitHub yang berizin memicu `repository_dispatch` pada repo ini (classic PAT scope `repo`, atau fine-grained PAT dengan akses Contents read/write pada repo ini) |
| `MARK_USED_SECRET` | secret | Secret endpoint `POST /mark-used`; samakan dengan secret GitHub `MARK_USED_SECRET` |
| `OUTRO_STORE` | KV binding | KV namespace penyimpan state JSON per topik, key `topic:chat_id:thread_id` (`general` untuk chat tanpa topik) |

Konfigurasi permanen Worker (binding KV `OUTRO_STORE`, vars
`GITHUB_OWNER`/`GITHUB_REPO`, dan cron tiap 5 menit) dikunci di
`wrangler.toml` pada **root repo**, sehingga Cloudflare Workers Builds
(root directory = root repo, deploy command `npx wrangler deploy`)
dan deploy manual memakai konfigurasi yang sama dan tidak tertimpa
pengaturan dashboard. Secret tidak pernah ditulis di file itu.
KV namespace `OUTRO_STORE` sudah dibuat dan `id`-nya sudah terisi di
`wrangler.toml` root (terverifikasi live 2026-12-12), jadi untuk
akun ini tinggal deploy. Untuk akun baru, buat namespace-nya dan
ganti `id` di `wrangler.toml` dengan id hasilnya:

```bash
npx wrangler kv namespace create OUTRO_STORE
npx wrangler secret put TELEGRAM_BOT_TOKEN
npx wrangler secret put TELEGRAM_WEBHOOK_SECRET
npx wrangler secret put GITHUB_PAT
npx wrangler secret put MARK_USED_SECRET
npx wrangler deploy
```

Lalu arahkan webhook Telegram ke URL Worker, sekalian pasang
`secret_token` yang nilainya sama persis dengan secret
`TELEGRAM_WEBHOOK_SECRET` di atas (1–256 karakter, hanya
`A-Z a-z 0-9 _ -`; mis. hasil `openssl rand -hex 32`):

```bash
curl -X POST "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook" \
  -H "Content-Type: application/json" \
  -d '{"url":"<URL_WORKER>","secret_token":"<NILAI_TELEGRAM_WEBHOOK_SECRET>"}'
```

Cek status webhook kapan pun lewat `getWebhookInfo`
(`https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/getWebhookInfo`) —
`last_error_message` menunjukkan bila Telegram gagal menghubungi
Worker, mis. karena secret tidak cocok (HTTP 401). Tanpa
`TELEGRAM_WEBHOOK_SECRET` terpasang, Worker menerima webhook seperti
sebelumnya (field `secret_token` boleh dihilangkan), tetapi URL
Worker yang publik tidak terlindungi dari update palsu.

## Cara memakai

Alur per topik:

1. **Simpan folder topik** — ketik `/utama` lalu kirim link folder Video
   Utama, dan `/outro` lalu kirim link folder Video Akhir (Outro). Bot
   mengonfirmasi tiap folder tersimpan dan menunjukkan langkah
   berikutnya; bila kedua folder lengkap, bot membalas
   `✅ Folder lengkap! Ketik *buatkan video* untuk mulai memproduksi video.`
   Kirim perintah yang sama kapan pun untuk mengganti folder; ketik
   `/cekfolder` untuk melihat folder tersimpan dan `/stok` untuk
   ringkasan status topik. Topik lain tidak terpengaruh.
2. **Produksi video** — ketik `buatkan video` di topik yang sama, lalu
   balas dengan jumlah video (bilangan bulat 1–30). Render tidak pernah
   berjalan tanpa angka valid.

Perintah bot (di grup boleh ditulis dengan akhiran `@username_bot`,
mis. `/start@namabot`): `/start` panduan, `/utama` mengatur folder
Video Utama, `/outro` mengatur folder Video Akhir (Outro),
`/cekfolder` melihat folder tersimpan, stok terpakai, produksi
terakhir, dan status reminder; `/stok` status stok topik,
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
`used_files`, `awaiting_utama`, `awaiting_outro`, `awaiting_count`,
`awaiting_main_request`, `awaiting_outro_request`, `reminder`,
`last_generated_date`, dan `today_count`; menyimpan folder Video Utama
baru mereset `used_files`.

Untuk render batch dari folder, ketik `buatkan video` di topik: bot
memeriksa folder Video Utama dan Outro sudah terisi, lalu meminta
jumlah video (bilangan bulat 1–30) — render tidak pernah berjalan
tanpa angka valid. Bentuk langsung `buatkan video 6` atau
`buatkan 6 video` juga bisa. Outro dapat diminta untuk batch itu
saja, simetris untuk utama dan outro, mis.
`buatkan video 6 utama bali` (utama hanya subfolder tema bali),
`buatkan video 12 utama campur` (utama bergiliran antar-subfolder
tema tingkat pertama), `buatkan video 6 outro mw5` (kata pembeda
unik cukup untuk subfolder `metoo-mw5`), `buatkan video 12 outro
metoo` (outro bergiliran semua subfolder grup metoo), atau
digabung `buatkan video 12 utama campur outro metoo` (urutan
klausa boleh terbalik). Tanpa permintaan, utama diambil berurutan
dan outro dipilih acak dari seluruh folder outro seperti
sebelumnya. Permintaan hanya berlaku batch itu, bukan setting
persisten; produksi terjadwal tanpa permintaan memakai bawaan. Balasan bukan angka saat bot menunggu
jumlah akan ditolak dengan peringatan; perintah `/` apa pun
membatalkan penantian jumlah lalu menjalankan perintah itu, dan
`/batal` membatalkan penantian jumlah maupun link. Dispatch batch
mengirim `count`, `main_url`, dan `outro_url` ke GitHub Actions serta
mencatat `last_generated_date` (WIB) dan `today_count` topik.

Produksi terjadwal per topik diatur dengan `/jadwal 05:00 6` (buat 6
video tiap 05.00 WIB), `/jadwal off` untuk mematikan, dan `/jadwal`
untuk melihat status. Jadwal hanya berjalan bila folder Video Utama
dan Outro topik sudah lengkap; folder belum lengkap diberi tahu
sekali per hari. Status jadwal juga tampil di `/cekfolder`. File
outro di-cache antar-run GitHub Actions (manifes per topik), jadi
unduhan outro yang tidak berubah dilewati.

Pengingat produksi cerdas berjalan pukul 05.00, 12.00, dan 19.00 WIB:
cron Worker berjalan tiap 5 menit (`*/5 * * * *` pada `[triggers]`
di `wrangler.toml`, atau pasang manual di Cloudflare Settings →
Trigger Events) dan pengingat hanya dikirim pada slot pertama jam
tersebut. Topik yang foldernya lengkap, pengingatnya aktif, dan
belum berproduksi hari ini (berdasarkan `last_generated_date` WIB)
menerima pesan pengingat sesuai jamnya. Atur dengan `/reminder`,
`/reminder on`, atau `/reminder off` per topik. Bila binding KV `OUTRO_STORE`
belum terpasang, perintah tanpa KV (`/start`, `/id`) tetap dibalas
normal, sedangkan perintah yang membutuhkan KV membalas peringatan
jelas; webhook selalu dibalas HTTP 200 agar antrean Telegram tidak
macet.

Bot membalas "⏳ Permintaan diterima! Render N video sedang berjalan di
GitHub Actions...", lalu satu pesan status progres di topik yang sama
diperbarui langsung mengikuti tahapan proses (mengunduh bahan, jumlah
stok video utama belum terpakai, merender per video, mengunggah,
selesai) lengkap dengan status "mengirim video..." saat unggahan
berlangsung. Hasil render dikirim balik ke topik yang sama dengan
caption bukti durasi, mis. `Durasi: 12.0s -> 15.0s`. Bila dispatch ke
GitHub gagal, bot mengirim detail error HTTP GitHub ke topik dan
produksi hari itu tidak tercatat. Pengiriman ke topik memakai
`message_thread_id` hanya untuk topik forum selain General; bila
Telegram menolak topik ("message thread not found"), pesan/video
dikirim ulang tanpa `message_thread_id`. Pesan teks biasa tanpa link
Drive diabaikan (kecuali `/start` untuk panduan), dan file video yang
dikirim langsung ke chat tidak diproses sama sekali.

## Perilaku render

- Utama dan outro dipilih per batch dari subfolder tingkat pertama
  (subfolder lebih dalam, mis. `utama/bali/batch-1/`, tetap bagian
  tema/produk yang sama). Tanpa permintaan, utama berurutan sesuai
  jalur file dan outro acak dari seluruh folder outro. Aturan nama
  grup umum: nama dinormalisasi (huruf kecil, spasi/underscore jadi
  strip); permintaan yang cocok sebagai grup memilih semua folder
  bernama persis itu atau diawali permintaan + "-" (`outro metoo`
  = `metoo` + `metoo-mouthwash` + `metoo-mw3` + `metoo-mw5`
  bergiliran; `utama bali` menggabung `bali` + `bali-2`, sedangkan
  `utama bali-2` spesifik). Bila bukan grup, kata pembeda yang
  menjadi satu token di tepat satu folder memilih folder itu
  (`outro mw5` = `metoo-mw5`, `outro peeling` = `reglow-peeling`).
  `utama campur`/`outro campur` bergiliran antar semua subfolder
  tingkat pertama, tema/produk pembuka bergeser antar-batch. Nama
  salah/ambigu berhenti sebelum render dan sebelum stok utama
  ditandai terpakai, dengan daftar subfolder yang tersedia. Stok
  utama tidak diulang dan tidak meminjam tema lain: pool kurang
  dari permintaan dirender seadanya dan dilaporkan kurangnya.
  Dalam satu batch outro tidak berulang selama pool-nya cukup.
  Bila pool habis dan outro yang sama terpakai lagi, titik
  potongnya berbeda minimal 1 detik dan durasinya berbeda minimal
  0,5 detik dari pemakaian terakhir file itu sendiri. Outro
  terakhir (id, titik potong, durasi) dicatat Worker lewat
  `/mark-used`. Label subfolder lengkap asal klip ikut nama file
  dan caption: tanpa permintaan utama nama berkode seperti
  sebelumnya (`INF-A_METOO_20261218_101500_01.mp4`); dengan
  permintaan utama label tema+produk ditaruh setelah cap
  waktu+nomor agar sortir Worker tetap kode → waktu → nomor
  (`INF-A_20261218_101500_01_BALI-METOO-MW5.mp4`).
- Durasi potongan outro acak dalam rentang yang dapat diatur:
  bawaan global 3–5 detik (var `OUTRO_MIN_SECONDS`/`OUTRO_MAX_SECONDS`),
  dan tiap topik dapat menimpanya kapan pun dari Telegram dengan
  `/outrodurasi MIN MAX` (mis. `/outrodurasi 2,5 4`), melihat
  rentang aktif dengan `/outrodurasi`, atau kembali ke bawaan dengan
  `/outrodurasi reset`. Pengaturan tersimpan per topik dan berlaku
  untuk semua render berikutnya; outro yang lebih pendek dari batas
  bawah dipakai utuh.
- Video dinormalisasi ke 1080×1920 (`scale` Lanczos + `crop`), 30 fps,
  `yuv420p`, **tanpa trek audio** (audio sumber dibuang).
- Metadata lama dibuang (`-map_metadata -1`); output MP4 H.264 High
  Profile level 4.2, preset `ultrafast`, CRF 23 dengan
  `+faststart`, dikirim via `sendVideo` dengan `width=1080`,
  `height=1920`, dan `supports_streaming=true` agar Telegram menampilkan
  resolusi penuh. Bila hasil CRF 23 melebihi batas kirim Telegram 50 MB,
  render otomatis turun tangga kualitas (CRF 28, lalu CRF 32) sampai
  dapat dikirim.
- Kecepatan: isi folder Drive didata tanpa mengunduh semua file
  (`gdown` `skip_download`), lalu hanya video terpilih yang diunduh
  (paralel) dan di-render paralel; kualitas encode tidak diturunkan.
  Satu render per topik pada satu waktu: perintah `buatkan video`
  saat render topik yang sama masih berjalan dijawab "masih
  berjalan", dan workflow memakai concurrency per topik.
- Bila folder Video Utama/Outro topik belum diatur atau kosong/gagal
  diunduh, bot mengirim pesan error yang jelas ke chat dan workflow
  berhenti dengan status gagal.

- Batch anti-duplikat: skrip mendata folder Video Utama dan Outro,
  mengecualikan file yang ada di `used_files`, lalu memproses sebanyak
  `count` video belum terpakai (atau sebanyak stok yang tersedia bila
  kurang, dengan peringatan sisa stok; berhenti dengan pesan jelas
  bila stok 0). Setiap video yang selesai terkirim dilaporkan ke
  Worker lewat `POST /mark-used` (header
  `Authorization: Bearer <MARK_USED_SECRET>`) agar `used_files` di KV ter-update
  dan file yang sama tidak terpakai ulang di batch berikutnya. Pesan
  status progres diperbarui per video (`idx/total`) dan ditutup
  ringkasan selesai beserta sisa stok.
