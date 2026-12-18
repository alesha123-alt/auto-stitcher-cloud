#!/usr/bin/env python3
"""
Auto-Stitcher Cloud — pipeline render video otomatis (batch Google Drive).

Alur:
  Worker mengirim repository_dispatch stitch_batch berisi folder
  Video Utama (main_url), folder Video Akhir/Outro (outro_url), jumlah
  video (count), daftar file terpakai (used_files), dan outro terakhir
  yang dipakai (last_outro_id/last_outro_start)
    -> daftar isi kedua folder Google Drive tanpa mengunduh semua file
       (gdown skip_download), unduh hanya video terpilih secara paralel
    -> ambil count video utama yang belum terpakai (anti-duplikat)
    -> gabungkan tiap video utama dengan potongan 3 detik outro acak
       (outro tidak sama dua kali berurutan; bila outro yang sama
       terpakai lagi, titik potongnya berbeda minimal 1 detik)
    -> render tanpa trek audio, paralel, kualitas tidak diturunkan
    -> kirim tiap hasil MP4 ke Telegram (sendVideo)
    -> laporkan file baru terpakai + outro terpilih ke Worker
       (POST /mark-used), lalu tandai batch selesai (batch_done) agar
       kunci render topik dibuka

Environment variables:
  TELEGRAM_BOT_TOKEN  (wajib)  token bot Telegram
  CHAT_ID             (wajib)  chat tujuan hasil render
  THREAD_ID           (opsional) message_thread_id topik forum; kosong
                      atau "general" berarti tanpa topik
  MAIN_URL            (wajib)  link folder Google Drive video utama
  OUTRO_URL           (wajib)  link folder Google Drive klip outro
  COUNT               (opsional, default 1) jumlah video, bilangan
                      bulat 1..30
  USED_FILES          (opsional) JSON array nama/path file video utama
                      yang sudah terpakai
  LAST_OUTRO_ID       (opsional) id relatif outro terakhir yang dipakai
  LAST_OUTRO_START    (opsional) titik potong (detik) outro terakhir
  LAST_OUTRO_DURATION (opsional) durasi potongan (detik) outro terakhir
  OUTRO_MIN_SECONDS   (opsional, default 3) batas bawah durasi outro
  OUTRO_MAX_SECONDS   (opsional, default 5) batas atas durasi outro
  MAIN_REQUEST        (opsional) subfolder tema utama yang diminta
                      batch ini (nama grup/pendek, mis. "bali"), atau
                      "campur" untuk rotasi antar-subfolder tingkat
                      pertama; kosong = berurutan seperti sebelumnya
  OUTRO_REQUEST       (opsional) nama subfolder produk outro yang
                      diminta batch ini (nama grup/pendek, mis.
                      "metoo" = semua subfolder metoo*, "mw5" =
                      metoo-mw5), atau "campur" untuk rotasi
                      antar-subfolder; kosong = acak semua outro
  TOPIC_KEY           (opsional) key KV topik untuk sinkronisasi
                      used_files, mis. "topic:-100xxx:123"
  WORKER_URL          (opsional) URL Worker untuk POST /mark-used
  MARK_USED_SECRET    (opsional) secret header Authorization: Bearer
"""

import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import gdown
import requests

# ---------------------------------------------------------------------------
# Konfigurasi
# ---------------------------------------------------------------------------

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
THREAD_ID_RAW = os.environ.get("THREAD_ID", "").strip()
MAIN_URL = os.environ.get("MAIN_URL", "").strip()
OUTRO_URL = os.environ.get("OUTRO_URL", "").strip()
COUNT_RAW = os.environ.get("COUNT", "1").strip()
USED_FILES_RAW = os.environ.get("USED_FILES", "").strip()
LAST_OUTRO_ID = os.environ.get("LAST_OUTRO_ID", "").strip()
LAST_OUTRO_START_RAW = os.environ.get("LAST_OUTRO_START", "").strip()
LAST_OUTRO_DURATION_RAW = os.environ.get("LAST_OUTRO_DURATION", "").strip()
OUTRO_MIN_RAW = os.environ.get("OUTRO_MIN_SECONDS", "").strip()
OUTRO_MAX_RAW = os.environ.get("OUTRO_MAX_SECONDS", "").strip()
TOPIC_KEY = os.environ.get("TOPIC_KEY", "").strip()
REQUESTED_AT_RAW = os.environ.get("REQUESTED_AT", "").strip()
FILE_CODE = os.environ.get("FILE_CODE", "").strip().upper()
MAIN_REQUEST = os.environ.get("MAIN_REQUEST", "").strip()
OUTRO_REQUEST = os.environ.get("OUTRO_REQUEST", "").strip()
SCRIPT_STARTED_AT = time.time()
WORKER_URL = os.environ.get("WORKER_URL", "").strip()
MARK_USED_SECRET = os.environ.get("MARK_USED_SECRET", "").strip()

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}

BASE_DIR = Path("workspace")
MAIN_DIR = BASE_DIR / "main"
OUTRO_DIR = BASE_DIR / "outro"
OUTPUT_DIR = BASE_DIR / "output"

# Bot API hanya dapat mengirim video hingga 50 MB via sendVideo.
MAX_TELEGRAM_SEND_BYTES = 50 * 1024 * 1024

# Tangga kualitas render: preset ultrafast CRF 23 agar render batch
# cepat di GitHub Actions; turun hanya bila hasil render melebihi
# batas kirim Telegram 50 MB. Output tanpa trek audio.
QUALITY_LADDER = [
    {"crf": 23, "preset": "ultrafast"},
    {"crf": 28, "preset": "ultrafast"},
    {"crf": 32, "preset": "ultrafast"},
]

# Rentang durasi potongan outro (detik), dipilih acak per video.
# Nilai efektif datang dari Worker (pengaturan topik /outrodurasi
# atau bawaan global); env kosong/rusak jatuh ke 3-5 detik.
OUTRO_MIN_SECONDS = 3.0
OUTRO_MAX_SECONDS = 5.0
# Bila outro yang sama terpakai lagi, titik potongnya wajib berbeda
# minimal sekian detik dan durasinya berbeda minimal sekian detik
# dari pemakaian sebelumnya (disesuaikan bila rentang sempit).
OUTRO_MIN_START_DIFF = 1.0
OUTRO_MIN_DURATION_DIFF = 0.5
TARGET_WIDTH = 1080
TARGET_HEIGHT = 1920
TARGET_FPS = 30

# Unduhan dan render berjalan paralel dengan batas ini agar runner
# tidak kehabisan CPU/memori.
PARALLEL_WORKERS = 3

TELEGRAM_API_BASE = "https://api.telegram.org"


def thread_id_value():
    """
    Kembalikan THREAD_ID sebagai int, atau None bila kosong/bukan angka.

    Nilai 1 adalah topik General: tidak dikirim sebagai
    message_thread_id karena Telegram menolaknya sebagai tujuan
    eksplisit di sebagian grup forum.
    """
    if THREAD_ID_RAW.isdigit():
        value = int(THREAD_ID_RAW)
        return value if value != 1 else None
    return None


def parse_last_outro_start():
    """Baca LAST_OUTRO_START sebagai float; kosong/rusak -> None."""
    if not LAST_OUTRO_START_RAW:
        return None
    try:
        return float(LAST_OUTRO_START_RAW)
    except (TypeError, ValueError):
        return None


def parse_last_outro_duration():
    """Baca LAST_OUTRO_DURATION sebagai float; kosong/rusak -> None."""
    if not LAST_OUTRO_DURATION_RAW:
        return None
    try:
        value = float(LAST_OUTRO_DURATION_RAW)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def parse_outro_range():
    """Baca rentang durasi outro dari env; tidak valid -> (3.0, 5.0)."""
    def _parse(raw, fallback):
        try:
            value = float(str(raw).replace(",", "."))
        except (TypeError, ValueError):
            return fallback
        return value if value > 0 else fallback

    low = _parse(OUTRO_MIN_RAW, OUTRO_MIN_SECONDS)
    high = _parse(OUTRO_MAX_RAW, OUTRO_MAX_SECONDS)
    if high < low:
        low, high = high, low
    return low, high


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def telegram_payload(extra=None):
    payload = {"chat_id": CHAT_ID}
    thread_id = thread_id_value()
    if thread_id is not None:
        payload["message_thread_id"] = thread_id
    if extra:
        payload.update(extra)
    return payload


def _response_json(response):
    try:
        body = response.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _thread_not_found(response):
    return "message thread not found" in str(
        _response_json(response).get("description", "")
    )


def telegram_post(method, data, timeout=30):
    """
    POST ke Bot API dengan fallback topik General.

    Bila Telegram menolak message_thread_id ("message thread not
    found"), kirim ulang sekali tanpa field tersebut agar pesan tetap
    sampai ke chat utama.
    """
    url = f"{TELEGRAM_API_BASE}/bot{TELEGRAM_BOT_TOKEN}/{method}"
    response = requests.post(url, data=data, timeout=timeout)
    if "message_thread_id" in data and _thread_not_found(response):
        print(
            f"[telegram] {method}: topik ditolak, kirim ulang tanpa "
            "message_thread_id",
            flush=True,
        )
        retry_data = {
            key: value for key, value in data.items() if key != "message_thread_id"
        }
        response = requests.post(url, data=retry_data, timeout=timeout)
    return response


# message_id pesan status progres yang sedang aktif (diisi send_status).
STATUS_MESSAGE_ID = None


def send_status(text):
    """
    Kirim pesan status progres ke Telegram dan kembalikan message_id-nya.

    Mengembalikan int message_id bila berhasil, atau None bila gagal
    (token/chat kosong, HTTP error, respons tidak valid, dsb.) agar
    pemanggil dapat melanjutkan render tanpa pesan status.
    """
    global STATUS_MESSAGE_ID
    if not TELEGRAM_BOT_TOKEN or not CHAT_ID:
        print(f"[status] (tidak terkirim, token/chat kosong) {text}", flush=True)
        return None
    try:
        response = telegram_post(
            "sendMessage", telegram_payload({"text": text}), timeout=30
        )
        if response.status_code != 200:
            print(
                f"[status] sendMessage gagal: HTTP {response.status_code} "
                f"{response.text[:300]}",
                flush=True,
            )
            return None
        message_id = (response.json().get("result") or {}).get("message_id")
        STATUS_MESSAGE_ID = int(message_id) if message_id is not None else None
        return STATUS_MESSAGE_ID
    except Exception as exc:  # status tidak boleh menghentikan render
        print(f"[status] sendMessage error: {exc}", flush=True)
        return None


def edit_status(message_id, text):
    """
    Perbarui isi pesan status via editMessageText.

    Aman dipanggil dengan message_id None/gagal: fungsi ini tidak pernah
    melempar exception (rate-limit, teks sama, pesan terhapus, dsb. hanya
    dicatat), dan mengembalikan True/False.
    """
    if not message_id:
        return False
    if not TELEGRAM_BOT_TOKEN or not CHAT_ID:
        return False
    try:
        response = requests.post(
            f"{TELEGRAM_API_BASE}/bot{TELEGRAM_BOT_TOKEN}/editMessageText",
            data={
                "chat_id": CHAT_ID,
                "message_id": message_id,
                "text": text,
            },
            timeout=30,
        )
        if response.status_code != 200:
            print(
                f"[status] editMessageText gagal: HTTP {response.status_code} "
                f"{response.text[:300]}",
                flush=True,
            )
            return False
        return True
    except Exception as exc:  # status tidak boleh menghentikan render
        print(f"[status] editMessageText error: {exc}", flush=True)
        return False


def send_uploading_action():
    """Tampilkan status 'mengirim video...' di header Telegram."""
    if not TELEGRAM_BOT_TOKEN or not CHAT_ID:
        return False
    try:
        response = telegram_post(
            "sendChatAction",
            telegram_payload({"action": "upload_video"}),
            timeout=30,
        )
        return response.status_code == 200
    except Exception as exc:  # status tidak boleh menghentikan render
        print(f"[status] sendChatAction error: {exc}", flush=True)
        return False


def send_telegram_message(text):
    """Kirim pesan teks ke Telegram. Kegagalan hanya dicatat, tidak fatal."""
    if not TELEGRAM_BOT_TOKEN or not CHAT_ID:
        print(f"[telegram] (tidak terkirim, token/chat kosong) {text}", flush=True)
        return False
    try:
        response = telegram_post(
            "sendMessage", telegram_payload({"text": text}), timeout=30
        )
        if response.status_code != 200:
            print(
                f"[telegram] sendMessage gagal: HTTP {response.status_code} "
                f"{response.text[:300]}",
                flush=True,
            )
            return False
        return True
    except requests.RequestException as exc:
        print(f"[telegram] sendMessage error: {exc}", flush=True)
        return False


def send_telegram_video(video_path, caption=None, duration=None):
    """
    Kirim satu file MP4 hasil render ke Telegram.

    Topik berkode (/kode) dikirim sebagai dokumen: Telegram Android
    mengganti nama unduhan sendVideo menjadi VID_tanggal_jam.mp4,
    sedangkan dokumen mempertahankan nama file persis, dan nama
    berkode itulah yang dipakai aplikasi pendamping di HP untuk
    mengelompokkan antrean per akun. Topik tanpa kode tetap
    sendVideo seperti semula.
    """
    if FILE_CODE:
        data = telegram_payload({})
        endpoint = "sendDocument"
        field = "document"
    else:
        data = telegram_payload(
            {
                "width": TARGET_WIDTH,
                "height": TARGET_HEIGHT,
                "supports_streaming": "true",
            }
        )
        endpoint = "sendVideo"
        field = "video"
    if duration is not None and not FILE_CODE:
        data["duration"] = int(round(duration))
    if caption:
        data["caption"] = caption[:1024]
    def _post_video(payload):
        with open(video_path, "rb") as video_file:
            return requests.post(
                f"{TELEGRAM_API_BASE}/bot{TELEGRAM_BOT_TOKEN}/{endpoint}",
                data=payload,
                files={
                    field: (
                        Path(video_path).name,
                        video_file,
                        "video/mp4",
                    )
                },
                timeout=600,
            )

    # Percobaan ulang untuk kegagalan sesaat (jaringan, HTTP 429/5xx)
    # agar satu gangguan kecil tidak mengurangi jumlah video terkirim.
    response = None
    last_exc = None
    for attempt in range(1, 4):
        try:
            response = _post_video(data)
            last_exc = None
        except requests.RequestException as exc:
            last_exc = exc
            response = None
        if response is not None and response.status_code not in (429,) \
                and response.status_code < 500:
            break
        if attempt < 3:
            wait = 5 * attempt
            print(
                f"[telegram] sendVideo percobaan {attempt} gagal "
                f"({last_exc or ('HTTP ' + str(response.status_code))}); "
                f"coba lagi dalam {wait} detik.",
                flush=True,
            )
            time.sleep(wait)
    if response is None:
        raise RuntimeError(
            f"sendVideo gagal untuk {Path(video_path).name}: {last_exc}"
        )
    if "message_thread_id" in data and _thread_not_found(response):
        print(
            "[telegram] sendVideo: topik ditolak, kirim ulang tanpa "
            "message_thread_id",
            flush=True,
        )
        retry_data = {
            key: value for key, value in data.items() if key != "message_thread_id"
        }
        response = _post_video(retry_data)
    if response.status_code != 200:
        raise RuntimeError(
            f"sendVideo gagal untuk {Path(video_path).name}: "
            f"HTTP {response.status_code} {response.text[:300]}"
        )
    return True


def fail_with_telegram(message):
    """
    Laporkan error ke Telegram lalu keluar dengan kode 1.

    Bila pesan status progres aktif, pesan itu diubah menjadi status
    error agar tidak tertinggal dalam keadaan "sedang memproses";
    bila edit gagal, kirim pesan error baru sebagai cadangan. Kunci
    render topik dibuka (batch_done) agar topik tidak terkunci.
    """
    print(f"[error] {message}", file=sys.stderr, flush=True)
    report_batch_done()
    error_text = f"❌ Auto-Stitcher gagal:\n{message}"
    if not edit_status(STATUS_MESSAGE_ID, error_text):
        send_telegram_message(error_text)
    sys.exit(1)


# ---------------------------------------------------------------------------
# Daftar & unduh selektif folder Drive
# ---------------------------------------------------------------------------

SEND_MAIN_LINK_HINT = (
    "Ketik /utama di topik ini untuk menyetel folder Google Drive "
    "Video Utama terlebih dahulu, lalu ketik buatkan video lagi."
)

SEND_OUTRO_LINK_HINT = (
    "Ketik /outro di topik ini untuk menyetel folder Google Drive "
    "Video Akhir (Outro) terlebih dahulu, lalu ketik buatkan video lagi."
)


def _is_video_name(name):
    return Path(str(name)).suffix.lower() in VIDEO_EXTENSIONS


OUTRO_CACHE_MANIFEST = "outro-cache-manifest.json"


def _load_outro_manifest(output_dir):
    """Baca manifes cache outro; rusak/tidak ada -> dict kosong."""
    try:
        data = json.loads(
            (Path(output_dir) / OUTRO_CACHE_MANIFEST).read_text(encoding="utf-8")
        )
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def write_outro_manifest(output_dir, url, items):
    """Simpan manifes cache outro (url + drive_id per rel_id)."""
    manifest = {
        "outro_url": url,
        "files": {
            item["rel_id"]: item.get("drive_id")
            for item in items
            if item.get("drive_id")
        },
    }
    try:
        (Path(output_dir) / OUTRO_CACHE_MANIFEST).write_text(
            json.dumps(manifest), encoding="utf-8"
        )
    except Exception as exc:  # cache bersifat opsional
        print(f"[cache] Gagal menulis manifes outro: {exc}", flush=True)


def list_drive_videos(url, output_dir, label, hint, preserve_cache=False):
    """
    Daftar video di folder Drive tanpa mengunduh semuanya.

    Mengembalikan list dict {rel_id, drive_id, local_path} terurut
    berdasarkan rel_id (path relatif stabil, mis. 'sub/clip.mp4').
    Bila listing selektif gagal, jatuh ke unduhan folder penuh lalu
    pindai file lokal (drive_id None = sudah terunduh).

    preserve_cache=True (khusus outro): file lokal dari cache antar-run
    dipertahankan bila manifes cocok (url sama dan drive_id sama),
    sehingga unduhan outro yang tidak berubah dilewati.
    """
    manifest = _load_outro_manifest(output_dir) if preserve_cache else {}
    if output_dir.exists():
        if preserve_cache and manifest.get("outro_url") == url:
            pass  # cache outro masih relevan; file divalidasi per item
        else:
            shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"[drive] Mendata folder {label} ...", flush=True)
    listing = None
    try:
        listing = gdown.download_folder(
            url=url,
            output=str(output_dir),
            quiet=True,
            use_cookies=False,
            skip_download=True,
        )
    except Exception as exc:  # gdown dapat melempar berbagai jenis error
        print(
            f"[drive] Listing selektif {label} gagal ({exc}); "
            "jatuh ke unduhan folder penuh.",
            flush=True,
        )
    if listing:
        videos = []
        seen = set()
        manifest_files = manifest.get("files") or {}
        for item in listing:
            rel_id = str(getattr(item, "path", "")).replace("\\", "/")
            if not rel_id or not _is_video_name(rel_id):
                continue
            if rel_id in seen:
                continue
            seen.add(rel_id)
            drive_id = getattr(item, "id", None)
            local_path = output_dir / rel_id
            cached = bool(
                preserve_cache
                and drive_id
                and manifest_files.get(rel_id) == drive_id
                and local_path.exists()
                and local_path.stat().st_size > 0
            )
            if preserve_cache and not cached and local_path.exists():
                # File lama dengan drive_id berbeda: paksa unduh ulang.
                local_path.unlink()
            videos.append(
                {
                    "rel_id": rel_id,
                    "drive_id": drive_id,
                    "local_path": local_path,
                    "cached": cached,
                }
            )
        videos.sort(key=lambda v: v["rel_id"].lower())
        print(
            f"[drive] Folder {label}: {len(videos)} video terdata "
            "(belum diunduh).",
            flush=True,
        )
        return videos
    # Cadangan: unduh seluruh folder lalu pindai file lokal.
    print(f"[download] Mengunduh folder {label} ke {output_dir} ...", flush=True)
    try:
        result = gdown.download_folder(
            url=url,
            output=str(output_dir),
            quiet=True,
            use_cookies=False,
        )
    except Exception as exc:  # gdown dapat melempar berbagai jenis error
        fail_with_telegram(
            f"Gagal mengunduh folder {label} dari Google Drive: {exc}. {hint}"
        )
        return []  # tidak tercapai, untuk penenang linter
    if not result:
        fail_with_telegram(
            f"Folder {label} kosong atau tidak dapat diakses. "
            "Pastikan link folder Google Drive benar dan dibagikan "
            f"dengan akses 'siapa saja yang memiliki link'. {hint}"
        )
    videos = []
    for path in find_videos(output_dir):
        videos.append(
            {
                "rel_id": file_id_for(path, output_dir),
                "drive_id": None,
                "local_path": path,
            }
        )
    return videos


def download_one(item):
    """Unduh satu video terpilih; file yang sudah lokal dilewati."""
    local_path = Path(item["local_path"])
    if local_path.exists() and local_path.stat().st_size > 0:
        return item
    drive_id = item.get("drive_id")
    if not drive_id:
        raise RuntimeError(f"File {item['rel_id']} tidak ditemukan lokal.")
    local_path.parent.mkdir(parents=True, exist_ok=True)
    result = gdown.download(
        url=f"https://drive.google.com/uc?id={drive_id}",
        output=str(local_path),
        quiet=True,
        use_cookies=False,
    )
    if not result or not local_path.exists():
        raise RuntimeError(f"Gagal mengunduh {item['rel_id']} dari Drive.")
    return item


def download_selected(items):
    """Unduh daftar video terpilih secara paralel; gagal -> RuntimeError."""
    if not items:
        return
    print(f"[download] Mengunduh {len(items)} video terpilih ...", flush=True)
    errors = []
    with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as pool:
        futures = {pool.submit(download_one, item): item for item in items}
        for future in as_completed(futures):
            item = futures[future]
            try:
                future.result()
            except Exception as exc:
                errors.append(f"{item['rel_id']}: {exc}")
    if errors:
        raise RuntimeError("Unduhan gagal: " + "; ".join(errors))


def parse_count():
    """Baca COUNT sebagai bilangan bulat 1..30; tidak valid -> error."""
    try:
        count = int(COUNT_RAW)
    except (TypeError, ValueError):
        fail_with_telegram(
            f"Jumlah video (count) tidak valid: {COUNT_RAW!r}. "
            "Jumlah harus bilangan bulat antara 1 sampai 30."
        )
        return 1  # tidak tercapai
    if count < 1 or count > 30:
        fail_with_telegram(
            f"Jumlah video (count) tidak valid: {count}. "
            "Jumlah harus bilangan bulat antara 1 sampai 30."
        )
    return count


def parse_used_files():
    """Baca USED_FILES sebagai set id file; JSON rusak -> set kosong."""
    if not USED_FILES_RAW:
        return set()
    try:
        parsed = json.loads(USED_FILES_RAW)
    except (TypeError, ValueError) as exc:
        print(f"[batch] USED_FILES bukan JSON valid ({exc}); diabaikan.", flush=True)
        return set()
    if not isinstance(parsed, list):
        print("[batch] USED_FILES bukan JSON array; diabaikan.", flush=True)
        return set()
    return {str(item) for item in parsed}


def format_process_duration():
    """
    Durasi total sejak perintah diterima Worker (REQUESTED_AT epoch
    ms) sampai batch selesai, termasuk antre + setup GitHub
    Actions. Tanpa REQUESTED_AT, dihitung sejak skrip mulai.
    """
    started = SCRIPT_STARTED_AT
    try:
        requested_ms = int(REQUESTED_AT_RAW)
        if requested_ms > 0:
            started = requested_ms / 1000
    except (TypeError, ValueError):
        pass
    total = max(0, int(round(time.time() - started)))
    minutes, seconds = divmod(total, 60)
    if minutes:
        return f"{minutes} menit {seconds} detik"
    return f"{seconds} detik"

def fetch_used_files():
    """
    Ambil daftar file terpakai dari Worker (POST /used-files).

    Daftar ini sengaja tidak lagi dikirim lewat client_payload
    dispatch: panjangnya tumbuh tanpa batas dan bisa menabrak
    batas ukuran payload GitHub. Bila Worker tidak terkonfigurasi,
    jatuh ke env USED_FILES (kompatibilitas lama). Bila Worker
    terkonfigurasi tetapi pengambilan gagal, batch dibatalkan —
    melanjutkan tanpa daftar terpakai berisiko mengambil stok
    yang sama dua kali.
    """
    if not WORKER_URL or not TOPIC_KEY:
        return parse_used_files()
    headers = {"Content-Type": "application/json"}
    if MARK_USED_SECRET:
        headers["Authorization"] = f"Bearer {MARK_USED_SECRET}"
    try:
        response = requests.post(
            f"{WORKER_URL.rstrip('/')}/used-files",
            json={"topic_key": TOPIC_KEY},
            headers=headers,
            timeout=30,
        )
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        fail_with_telegram(
            "Gagal mengambil daftar stok terpakai dari Worker "
            f"({exc}). Batch dibatalkan agar tidak ada video yang "
            "terambil dua kali; coba lagi beberapa saat."
        )
    if response.status_code != 200 or not isinstance(data.get("used_files"), list):
        fail_with_telegram(
            "Gagal mengambil daftar stok terpakai dari Worker "
            f"(HTTP {response.status_code}). Batch dibatalkan agar "
            "tidak ada video yang terambil dua kali; coba lagi "
            "beberapa saat."
        )
    return {str(item) for item in data["used_files"]}


def file_id_for(path, root):
    """ID stabil file relatif terhadap root unduhan, mis. 'sub/clip.mp4'."""
    return Path(path).relative_to(root).as_posix()


def _mark_used_post(payload):
    """POST /mark-used; mengembalikan 'ok'/'failed'/'skipped'."""
    if not WORKER_URL or not TOPIC_KEY:
        return "skipped"
    headers = {"Content-Type": "application/json"}
    if MARK_USED_SECRET:
        headers["Authorization"] = f"Bearer {MARK_USED_SECRET}"
    try:
        response = requests.post(
            f"{WORKER_URL.rstrip('/')}/mark-used",
            json=payload,
            headers=headers,
            timeout=30,
        )
        if response.status_code != 200:
            print(
                f"[mark-used] Gagal: HTTP {response.status_code} "
                f"{response.text[:300]}",
                flush=True,
            )
            return "failed"
        return "ok"
    except requests.RequestException as exc:
        print(f"[mark-used] Error: {exc}", flush=True)
        return "failed"


def report_used_files(newly_used, outro_id=None, outro_start=None,
                      outro_duration=None):
    """
    Laporkan file baru terpakai + outro terpilih ke Worker.

    Mengembalikan "ok", "failed", atau "skipped" (WORKER_URL/TOPIC_KEY
    belum dikonfigurasi). Kegagalan sinkronisasi tidak menggagalkan
    render yang sudah terkirim.
    """
    payload = {"topic_key": TOPIC_KEY, "used_files": list(newly_used)}
    if outro_id:
        payload["outro_id"] = outro_id
    if outro_start is not None:
        payload["outro_start"] = outro_start
    if outro_duration is not None:
        payload["outro_duration"] = outro_duration
    return _mark_used_post(payload)


def report_batch_done():
    """Tandai batch selesai agar kunci render topik dibuka Worker."""
    return _mark_used_post({"topic_key": TOPIC_KEY, "batch_done": True})


def find_videos(folder):
    """Cari semua file video secara rekursif, terurut berdasarkan path."""
    videos = [
        path
        for path in folder.rglob("*")
        if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS
    ]
    return sorted(videos, key=lambda p: str(p).lower())


# ---------------------------------------------------------------------------
# ffprobe helpers
# ---------------------------------------------------------------------------

def probe_duration(video_path):
    """Ambil durasi video (detik, float) via ffprobe."""
    result = subprocess.run(
        [
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        return float(result.stdout.strip())
    except (ValueError, AttributeError):
        raise RuntimeError(
            f"ffprobe tidak dapat membaca durasi {Path(video_path).name}: "
            f"{result.stderr.strip()[:300]}"
        )


# ---------------------------------------------------------------------------
# Pemilihan outro anti-ulang
# ---------------------------------------------------------------------------

def pick_outro(outros, prev_outro_id):
    """
    Pilih outro acak yang berbeda dari outro sebelumnya.

    Bila hanya ada satu outro, outro itu dipakai lagi (titik potongnya
    yang dibedakan oleh pick_outro_clip).
    """
    pool = [o for o in outros if o["rel_id"] != prev_outro_id]
    if not pool:
        pool = list(outros)
    return random.choice(pool)


def first_level_folder(item):
    """Subfolder tingkat pertama sebuah item, mis. 'metoo-mw5'.

    Item di root tidak punya subfolder (string kosong). Subfolder
    lebih dalam (mis. utama/bali/batch-1/x.mp4) tetap bagian dari
    tema/produk tingkat pertama yang sama.
    """
    rel_id = str(item.get("rel_id", "")).replace("\\", "/")
    return rel_id.split("/", 1)[0] if "/" in rel_id else ""


def outro_product_name(outro):
    """Nama subfolder produk outro, mis. 'metoo' dari 'metoo/a.mp4'."""
    return first_level_folder(outro)


def main_theme_name(item):
    """Nama subfolder tema utama, mis. 'bali' dari 'bali/a.mp4'."""
    return first_level_folder(item)


def folder_label(name):
    """Label folder aman untuk nama file, mis. 'METOO-MW5'."""
    label = re.sub(r"[^A-Za-z0-9]+", "-", str(name or "")).strip("-").upper()
    return label[:40]


def outro_product_label(outro):
    """Label produk aman untuk nama file, mis. 'METOO' atau 'MEREK-B'."""
    return folder_label(outro_product_name(outro))


def main_theme_label(item):
    """Label tema utama aman untuk nama file, mis. 'BALI'."""
    return folder_label(main_theme_name(item))


def normalize_folder_key(value):
    """Normalisasi nama folder/permintaan: kecil, pemisah jadi strip.

    'Metoo MW5', 'metoo_mw5', dan 'metoo-mw5' semuanya menjadi
    'metoo-mw5'.
    """
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")


def _normalize_outro_key(value):
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def group_by_first_level(items):
    """Kelompokkan item berdasarkan subfolder tingkat pertama."""
    groups = {}
    for item in items:
        groups.setdefault(first_level_folder(item), []).append(item)
    return groups


def group_outros_by_product(outros):
    """Kelompokkan outro berdasarkan subfolder produk tingkat pertama."""
    return group_by_first_level(outros)


def _sorted_folders(groups):
    return sorted(
        (folder for folder in groups if folder),
        key=lambda folder: (normalize_folder_key(folder), folder.lower()),
    )


def resolve_requested_folders(items, request, kind):
    """Selesaikan permintaan nama pendek/grup ke daftar subfolder.

    Aturan nama grup umum (utama dan outro sama):
    - Permintaan yang cocok sebagai grup: folder == permintaan atau
      diawali permintaan + "-" (setelah normalisasi). Semua folder
      itu satu grup; lebih dari satu berarti bergiliran antar-folder
      grup, tepat satu berarti spesifik folder itu. Contoh:
      "metoo" -> metoo, metoo-mouthwash, metoo-mw3, metoo-mw5;
      "bali" -> bali, bali-2; "bali-2" -> bali-2 saja.
    - Bila bukan grup, kata permintaan yang menjadi satu token
      strip di tepat satu folder memilih folder itu ("mw5" ->
      metoo-mw5, "peeling" -> reglow-peeling). Token di lebih dari
      satu folder = ambigu.
    - Tidak cocok / ambigu: ValueError menyebut subfolder yang
      tersedia, sebelum render dan sebelum stok ditandai terpakai.
    """
    groups = group_by_first_level(items)
    folders = _sorted_folders(groups)
    request_key = normalize_folder_key(request)
    if not request_key:
        raise ValueError(f"Permintaan {kind} kosong.")
    group = [
        folder
        for folder in folders
        if normalize_folder_key(folder) == request_key
        or normalize_folder_key(folder).startswith(request_key + "-")
    ]
    if group:
        return group
    token_matches = [
        folder
        for folder in folders
        if request_key in normalize_folder_key(folder).split("-")
    ]
    available_text = ", ".join(folders) if folders else "(tidak ada subfolder)"
    if len(token_matches) == 1:
        return token_matches
    if len(token_matches) > 1:
        raise ValueError(
            f"Permintaan {kind} '{request}' ambigu untuk subfolder: "
            f"{', '.join(token_matches)}. Tulis nama yang lebih spesifik. "
            f"Subfolder {kind} yang tersedia: {available_text}."
        )
    raise ValueError(
        f"{kind.capitalize()} '{request}' tidak ditemukan. Subfolder "
        f"{kind} yang tersedia: {available_text}. Periksa ejaannya."
    )


def _rotate_queues(queues, folders, count, start=0):
    """Ambil bergiliran dari antrean tiap folder sampai count/stok habis."""
    if not folders or count <= 0:
        return []
    order = folders[start % len(folders):] + folders[:start % len(folders)]
    selected = []
    while len(selected) < count:
        progressed = False
        for folder in order:
            if len(selected) >= count:
                break
            if queues[folder]:
                selected.append(queues[folder].pop(0))
                progressed = True
        if not progressed:
            break
    return selected


def plan_main_selection(unused_videos, count, request="", used_count=0,
                        all_videos=None):
    """Pilih video utama untuk satu batch; tidak pernah berulang.

    - Tanpa permintaan: berurutan sesuai jalur file (perilaku lama
      persis, termasuk file di root dan subfolder mana pun).
    - "campur": bergiliran antar-subfolder tingkat pertama; tema
      pembuka bergeser menurut used_count agar batch berikutnya
      tidak selalu dimulai tema yang sama. Satu tema = berurutan.
    - Nama grup/pendek: hanya pool folder hasil resolusi nama;
      grup lebih dari satu folder bergiliran antar-folder grup.
    Stok pool kurang dari count: ambil seadanya yang tersedia,
    tanpa duplikat dan tanpa meminjam tema lain.
    """
    request = str(request or "").strip()
    if count <= 0:
        return []
    if not request:
        return list(unused_videos[:count])
    groups = group_by_first_level(unused_videos)
    if normalize_folder_key(request) == "campur":
        folders = _sorted_folders(groups)
        if len(folders) <= 1:
            # Satu tema (atau hanya root): sama seperti berurutan,
            # tetapi file root di luar tema tidak ikut bila ada tema.
            if folders:
                return list(groups[folders[0]][:count])
            return list(unused_videos[:count])
        queues = {folder: list(groups[folder]) for folder in folders}
        return _rotate_queues(
            queues, folders, count, start=used_count % len(folders)
        )
    # Resolusi nama terhadap seluruh folder (termasuk yang stoknya
    # sudah habis terpakai) agar "utama bali" saat stok bali habis
    # dilaporkan sebagai stok habis, bukan folder tidak ditemukan.
    folders = resolve_requested_folders(
        all_videos if all_videos is not None else unused_videos,
        request,
        "utama",
    )
    if len(folders) == 1:
        return list(groups.get(folders[0], [])[:count])
    queues = {folder: list(groups.get(folder, [])) for folder in folders}
    return _rotate_queues(
        queues, folders, count, start=used_count % len(folders)
    )


class _OutroCycle:
    """Siklus acak tanpa pengulangan sampai pool outro habis.

    Dalam satu batch, outro yang sama tidak dipilih lagi selama
    masih ada outro lain yang belum terpakai di pool yang sama.
    Bila pool habis, siklus baru dimulai dan outro terakhir siklus
    sebelumnya dihindari sebagai pilihan pertama bila memungkinkan.
    """

    def __init__(self, pool, prev_outro_id=None):
        self.pool = list(pool)
        self.prev_outro_id = prev_outro_id
        self.remaining = []

    def _refill(self):
        self.remaining = list(self.pool)
        random.shuffle(self.remaining)
        if len(self.remaining) > 1 and self.prev_outro_id:
            # Jangan mulai siklus dengan outro yang baru saja dipakai
            # (termasuk outro terakhir batch sebelumnya).
            for idx, outro in enumerate(self.remaining):
                if outro["rel_id"] != self.prev_outro_id:
                    self.remaining[0], self.remaining[idx] = (
                        self.remaining[idx],
                        self.remaining[0],
                    )
                    break

    def next(self):
        if not self.remaining:
            self._refill()
        outro = self.remaining.pop(0)
        self.prev_outro_id = outro["rel_id"]
        return outro


def _plan_outro_rotation(outros, count, folders, prev_outro_id=None):
    """Bergiliran antar-folder outro; mulai setelah folder terakhir."""
    groups = group_by_first_level(outros)
    cycles = {
        folder: _OutroCycle(groups[folder], prev_outro_id)
        for folder in folders
    }
    start = 0
    prev_folder = ""
    if prev_outro_id and "/" in str(prev_outro_id):
        prev_folder = str(prev_outro_id).split("/", 1)[0]
    if prev_folder in folders:
        start = (folders.index(prev_folder) + 1) % len(folders)
    else:
        start = random.randrange(len(folders))
    return [
        cycles[folders[(start + idx) % len(folders)]].next()
        for idx in range(count)
    ]


def _resolve_requested_outro_pool(outros, request):
    """Pool outro satu folder/file untuk permintaan spesifik.

    Permintaan grup lebih dari satu folder ditangani
    plan_outro_selection sebagai rotasi; fungsi ini untuk pool
    tunggal, termasuk nama file persis/unik (perilaku lama).
    """
    try:
        folders = resolve_requested_folders(outros, request, "outro")
    except ValueError as folder_error:
        # Nama file persis / nama file unik juga diterima, mis.
        # "metoo/pink.mp4" atau "pink" (perilaku live sebelumnya).
        request_key = _normalize_outro_key(request)
        exact = [
            outro
            for outro in outros
            if outro["rel_id"].lower() == request.lower()
            or Path(outro["rel_id"]).name.lower() == request.lower()
            or _normalize_outro_key(Path(outro["rel_id"]).stem) == request_key
        ]
        if len(exact) == 1:
            return exact
        if len(exact) > 1:
            raise ValueError(
                f"Permintaan outro '{request}' cocok dengan beberapa file. "
                "Tulis jalur subfoldernya, mis. metoo/pink.mp4."
            )
        raise folder_error
    groups = group_by_first_level(outros)
    return list(groups[folders[0]])


def plan_outro_selection(outros, count, request="", prev_outro_id=None):
    """Rencanakan outro untuk satu batch.

    - Tanpa permintaan: acak dari seluruh folder outro.
    - "campur": bergiliran antar-subfolder produk tingkat pertama
      (file di root tidak ikut rotasi bila subfolder produk ada).
    - Nama grup (mis. "metoo"): bergiliran antar-subfolder grup
      itu saja (metoo, metoo-mouthwash, metoo-mw3, metoo-mw5).
    - Kata pembeda unik (mis. "mw5") / nama spesifik / nama file:
      hanya dari pool yang diminta.

    Di semua mode, outro tidak berulang dalam batch selama pool-nya
    cukup; bila pool habis, outro boleh dipakai lagi dengan potongan
    berbeda (diatur ingatan potongan di pemanggil).
    """
    request = str(request or "").strip()
    if normalize_folder_key(request) == "campur":
        groups = group_outros_by_product(outros)
        products = _sorted_folders(groups)
        if not products:
            cycle = _OutroCycle(outros, prev_outro_id)
            return [cycle.next() for _ in range(count)]
        return _plan_outro_rotation(outros, count, products, prev_outro_id)

    if request:
        # Grup lebih dari satu folder = rotasi antar-folder grup.
        # Resolusi folder yang gagal jatuh ke nama file (lama).
        try:
            folders = resolve_requested_folders(outros, request, "outro")
        except ValueError:
            folders = []
        if len(folders) > 1:
            return _plan_outro_rotation(
                outros, count, folders, prev_outro_id
            )

    pool = (
        _resolve_requested_outro_pool(outros, request)
        if request
        else list(outros)
    )
    cycle = _OutroCycle(pool, prev_outro_id)
    return [cycle.next() for _ in range(count)]


def build_output_path(main_item, outro, idx, batch_stamp,
                      file_code="", main_request=""):
    """Nama file hasil dengan label subfolder lengkap asal klip.

    Tanpa permintaan utama, nama berkode persis seperti sebelumnya
    (INF-A_METOO_20261218_101500_01.mp4). Dengan permintaan utama,
    label tema+produk ditaruh SETELAH cap waktu+nomor urut agar
    sortir nama file Worker (kode -> cap waktu -> nomor) tidak
    rusak oleh label yang berbeda antar-video/batch, mis.
    INF-A_20261218_101500_01_BALI-METOO-MW5.mp4.
    """
    theme_label = main_theme_label(main_item)
    product_label = outro_product_label(outro)
    labels = [label for label in (theme_label, product_label) if label]
    if file_code and main_request:
        label_part = f"_{'-'.join(labels)}" if labels else ""
        return OUTPUT_DIR / f"{file_code}_{batch_stamp}_{idx:02d}{label_part}.mp4"
    if file_code:
        label_part = f"{product_label}_" if product_label else ""
        return OUTPUT_DIR / f"{file_code}_{label_part}{batch_stamp}_{idx:02d}.mp4"
    label_part = f"_{'-'.join(labels)}" if labels else ""
    return (
        OUTPUT_DIR
        / f"{Path(main_item['rel_id']).stem}{label_part}_stitched_{idx}.mp4"
    )


def pick_outro_clip(outro_duration, same_as_prev, prev_start, prev_duration,
                    range_low, range_high):
    """
    Pilih (titik mulai, durasi) potongan outro secara acak.

    Durasi acak dalam [range_low, range_high] (dibatasi panjang outro
    itu sendiri); titik mulai acak agar potongan tidak melewati akhir
    outro. Bila outro sama dengan pemakaian sebelumnya, titik mulai
    wajib berbeda minimal OUTRO_MIN_START_DIFF detik dan durasi
    berbeda minimal OUTRO_MIN_DURATION_DIFF detik (target durasi
    mengecil mengikuti lebar rentang bila rentang sempit).
    """
    if outro_duration <= range_low:
        # Outro lebih pendek dari batas bawah: pakai seluruh klip.
        return 0.0, round(max(outro_duration, 0.1), 2)
    high = min(range_high, outro_duration)
    low = min(range_low, high)

    def _random_clip():
        dur = round(random.uniform(low, high), 2)
        start = round(random.uniform(0.0, max(0.0, outro_duration - dur)), 2)
        return start, dur

    start, dur = _random_clip()
    if not same_as_prev or prev_start is None:
        return start, dur
    width = high - low
    target_dur_diff = (
        OUTRO_MIN_DURATION_DIFF if width >= 1.0 else max(0.05, width / 2)
    )
    for _ in range(30):
        dur_ok = (
            prev_duration is None
            or abs(dur - prev_duration) >= target_dur_diff
        )
        if abs(start - prev_start) >= OUTRO_MIN_START_DIFF and dur_ok:
            return start, dur
        start, dur = _random_clip()
    # Rentang terlalu sempit untuk acak: geser paksa sejauh mungkin.
    if prev_duration is not None:
        if prev_duration + target_dur_diff <= high:
            dur = round(prev_duration + target_dur_diff, 2)
        elif prev_duration - target_dur_diff >= low:
            dur = round(prev_duration - target_dur_diff, 2)
    max_start = max(0.0, outro_duration - dur)
    if prev_start + OUTRO_MIN_START_DIFF <= max_start:
        start = round(prev_start + OUTRO_MIN_START_DIFF, 2)
    elif prev_start - OUTRO_MIN_START_DIFF >= 0:
        start = round(prev_start - OUTRO_MIN_START_DIFF, 2)
    else:
        start = round(min(max_start, prev_start), 2)
    return start, dur


# ---------------------------------------------------------------------------
# Render satu pasangan video (tanpa audio)
# ---------------------------------------------------------------------------

VIDEO_NORMALIZE = (
    f"scale={TARGET_WIDTH}:{TARGET_HEIGHT}:force_original_aspect_ratio=increase:flags=lanczos,"
    f"crop={TARGET_WIDTH}:{TARGET_HEIGHT},setsar=1,fps={TARGET_FPS},format=yuv420p,"
    "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709"
)


def probe_color(video_path):
    """Info warna stream video pertama; gagal probe -> dict kosong."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries",
            "stream=color_transfer,color_primaries,color_space",
            "-of", "json", str(video_path),
        ],
        capture_output=True, text=True, check=False,
    )
    try:
        streams = json.loads(result.stdout).get("streams") or []
        return streams[0] if streams else {}
    except (ValueError, AttributeError):
        return {}


_ZSCALE_AVAILABLE = None


def zscale_available():
    global _ZSCALE_AVAILABLE
    if _ZSCALE_AVAILABLE is None:
        try:
            result = subprocess.run(
                ["ffmpeg", "-hide_banner", "-filters"],
                capture_output=True, text=True, check=False, timeout=30,
            )
            _ZSCALE_AVAILABLE = " zscale " in result.stdout
        except Exception:
            _ZSCALE_AVAILABLE = False
    return _ZSCALE_AVAILABLE


def build_normalize_filter(video_path):
    """
    Filter normalisasi per file: konversi warna ke bt709 SDR dulu
    bila perlu, baru scale+crop 1080x1920.

    MOV iPhone sering HDR (HLG/PQ, primaries bt2020) atau wide-gamut
    Display P3. Tanpa konversi, nilai warnanya dibaca player/Telegram
    sebagai bt709 biasa sehingga pink lembut berubah merah menyala.
    """
    color = probe_color(video_path)
    transfer = str(color.get("color_transfer") or "").lower()
    primaries = str(color.get("color_primaries") or "").lower()
    is_hdr = transfer in ("smpte2084", "arib-std-b67")
    is_wide_gamut = primaries in ("bt2020", "smpte432")
    if is_hdr and zscale_available():
        # HDR (PQ/HLG, bt2020) -> linear -> tone-map hable -> bt709 SDR.
        return (
            "zscale=t=linear:npl=100,format=gbrpf32le,"
            "zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
            "zscale=t=bt709:m=bt709:r=tv,"
            f"{VIDEO_NORMALIZE}"
        )
    if is_hdr:
        # Fallback tanpa zscale: konversi colorspace bt2020 -> bt709.
        return f"{VIDEO_NORMALIZE},colorspace=all=bt709:iall=bt2020"
    if is_wide_gamut and zscale_available():
        # SDR wide-gamut (Display P3/bt2020) -> bt709.
        return f"zscale=p=bt709:m=bt709:t=bt709:r=tv,{VIDEO_NORMALIZE}"
    if is_wide_gamut:
        return f"{VIDEO_NORMALIZE},colorspace=all=bt709:iall=bt2020"
    return VIDEO_NORMALIZE


def process_one_video(
    main_path,
    outro_path,
    output_path,
    start_time,
    clip_seconds,
    crf=23,
    preset="ultrafast",
):
    """
    Gabungkan satu video utama dengan potongan outro (clip_seconds).

    Output tanpa trek audio. Kualitas default H.264 preset ultrafast
    CRF 23; parameter crf/preset hanya diturunkan oleh tangga
    fallback ukuran file (lihat render_with_size_guard).

    Mengembalikan dict berisi durasi utama dan titik potong outro.
    Melempar RuntimeError bila ffmpeg gagal.
    """
    main_duration = probe_duration(main_path)

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    filter_complex = ";".join(
        [
            f"[0:v]{build_normalize_filter(main_path)}[v0]",
            f"[1:v]{build_normalize_filter(outro_path)}[v1]",
            "[v0][v1]concat=n=2:v=1:a=0[outv]",
        ]
    )

    command = [
        "ffmpeg",
        "-y",
        "-i", str(main_path),
        "-ss", f"{start_time:.2f}",
        "-t", f"{clip_seconds:.2f}",
        "-i", str(outro_path),
        "-filter_complex", filter_complex,
        "-map", "[outv]",
        "-an",
        "-map_metadata", "-1",
        "-c:v", "libx264",
        "-preset", preset,
        "-crf", str(crf),
        "-profile:v", "high",
        "-level", "4.2",
        "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-colorspace", "bt709",
        "-shortest",
        "-movflags", "+faststart",
        str(output_path),
    ]

    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        tail = "\n".join(result.stderr.strip().splitlines()[-15:])
        raise RuntimeError(
            f"ffmpeg gagal merender {Path(main_path).name}:\n{tail}"
        )

    return {
        "main_duration": main_duration,
        "start_time": start_time,
        "clip_seconds": clip_seconds,
        "crf": crf,
        "preset": preset,
    }


def render_with_size_guard(main_path, outro_path, output_path, start_time,
                           clip_seconds):
    """
    Render dengan preset ultrafast CRF 23, turun tangga kualitas
    hanya bila hasil melebihi batas kirim Telegram 50 MB.

    Mengembalikan info render terakhir yang ukurannya dapat dikirim.
    Melempar RuntimeError bila semua tangga kualitas tetap terlalu besar.
    """
    info = None
    for attempt, quality in enumerate(QUALITY_LADDER, start=1):
        info = process_one_video(
            main_path,
            outro_path,
            output_path,
            start_time,
            clip_seconds,
            **quality,
        )
        size = Path(output_path).stat().st_size
        print(
            f"[render] {Path(main_path).name} percobaan {attempt}: "
            f"CRF {quality['crf']} preset {quality['preset']} "
            f"-> {size / (1024 * 1024):.2f} MB.",
            flush=True,
        )
        if size <= MAX_TELEGRAM_SEND_BYTES:
            info["output_size"] = size
            return info
        print(
            "[render] Hasil melebihi batas kirim Telegram 50 MB; "
            "turun ke tangga kualitas berikutnya.",
            flush=True,
        )
    size_mb = Path(output_path).stat().st_size / (1024 * 1024)
    raise RuntimeError(
        f"Hasil render tetap {size_mb:.1f} MB setelah semua tangga kualitas, "
        "melebihi batas kirim Telegram 50 MB. Potong durasi video utama "
        "di folder Video Utama lalu coba lagi."
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def validate_required_env():
    missing = []
    for name, value in [
        ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
        ("CHAT_ID", CHAT_ID),
        ("MAIN_URL", MAIN_URL),
        ("OUTRO_URL", OUTRO_URL),
    ]:
        if not value:
            missing.append(name)
    if missing:
        # Tanpa token/chat, pesan Telegram tidak dapat dikirim; tetap coba
        # kirim bila memungkinkan, lalu keluar dengan kode 1.
        fail_with_telegram(
            "Environment variable wajib belum terisi: " + ", ".join(missing)
        )


def main():
    validate_required_env()
    count = parse_count()
    used_files = fetch_used_files()

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    status_id = send_status(
        "📥 Memeriksa stok video utama & aset outro di Google Drive..."
    )

    if "drive.google.com" not in MAIN_URL:
        fail_with_telegram(
            "Link folder Video Utama tersimpan bukan link Google Drive. "
            f"{SEND_MAIN_LINK_HINT}"
        )
    if "drive.google.com" not in OUTRO_URL:
        fail_with_telegram(
            "Link folder Video Akhir (Outro) tersimpan bukan link Google "
            f"Drive. {SEND_OUTRO_LINK_HINT}"
        )

    main_videos = list_drive_videos(
        MAIN_URL, MAIN_DIR, "Video Utama (MAIN_URL)", hint=SEND_MAIN_LINK_HINT
    )
    if not main_videos:
        fail_with_telegram(
            "Folder Video Utama tidak berisi video: tidak ditemukan file "
            "video (.mp4/.mov/.mkv/.avi/.webm) di folder tersebut. "
            f"{SEND_MAIN_LINK_HINT}"
        )
    outro_videos = list_drive_videos(
        OUTRO_URL, OUTRO_DIR, "Video Akhir/Outro (OUTRO_URL)",
        hint=SEND_OUTRO_LINK_HINT,
        preserve_cache=True,
    )
    if not outro_videos:
        fail_with_telegram(
            "Folder Video Akhir (Outro) tidak berisi video: tidak "
            "ditemukan file video (.mp4/.mov/.mkv/.avi/.webm) di folder "
            f"tersebut. {SEND_OUTRO_LINK_HINT}"
        )

    # Anti-duplikat: buang yang sudah terpakai, lalu pilih sesuai
    # permintaan utama batch ini (kosong = berurutan seperti lama).
    # Nama utama/outro yang salah/ambigu berhenti di sini, sebelum
    # unduhan/render dan sebelum stok ditandai terpakai;
    # fail_with_telegram membuka kunci batch (batch_done).
    unused_videos = [
        item for item in main_videos if item["rel_id"] not in used_files
    ]
    try:
        selected = plan_main_selection(
            unused_videos,
            count,
            request=MAIN_REQUEST,
            used_count=len(used_files),
            all_videos=main_videos,
        )
    except ValueError as exc:
        fail_with_telegram(str(exc))
    total = len(selected)

    if total == 0:
        if MAIN_REQUEST:
            final_text = (
                f"⚠️ Stok video utama untuk permintaan '{MAIN_REQUEST}' "
                "habis: 0 video belum terpakai di pool itu. Tambahkan "
                "video baru ke subfolder tersebut, minta tema lain, "
                "atau ketik /resetstok di topik ini untuk mengulang stok."
            )
        else:
            final_text = (
                "⚠️ Stok video utama habis: 0 video belum terpakai dari "
                f"{len(main_videos)} file di folder Video Utama. Tambahkan "
                "video baru ke folder tersebut atau ketik /resetstok di "
                "topik ini untuk mengulang stok."
            )
        report_batch_done()
        if not edit_status(status_id, final_text):
            send_telegram_message(final_text)
        return

    if total < count:
        pool_text = (
            f"pool utama '{MAIN_REQUEST}'" if MAIN_REQUEST
            else "video utama"
        )
        send_telegram_message(
            f"⚠️ Stok {pool_text} tersisa {total}, kurang "
            f"dari {count} yang diminta. Memproses {total} video saja "
            "tanpa meminjam tema lain."
        )

    # Rencanakan outro per video sesuai permintaan batch ini.
    try:
        planned_outros = plan_outro_selection(
            outro_videos,
            total,
            request=OUTRO_REQUEST,
            prev_outro_id=LAST_OUTRO_ID or None,
        )
    except ValueError as exc:
        fail_with_telegram(str(exc))
    plans = [
        {"main": item, "outro": outro}
        for item, outro in zip(selected, planned_outros)
    ]

    # Unduh hanya file terpilih (utama + outro yang benar-benar dipakai).
    edit_status(
        status_id,
        f"🔍 Ditemukan {len(unused_videos)} stok video utama belum "
        f"terpakai. Mengunduh {total} video terpilih...",
    )
    needed_outros = {plan["outro"]["rel_id"]: plan["outro"] for plan in plans}
    try:
        download_selected(selected + list(needed_outros.values()))
    except RuntimeError as exc:
        fail_with_telegram(str(exc))
    # Perbarui manifes cache outro agar run berikutnya melewati
    # unduhan outro yang tidak berubah.
    write_outro_manifest(OUTRO_DIR, OUTRO_URL, outro_videos)

    # Tentukan potongan outro (titik mulai + durasi acak dalam
    # rentang; perlu durasi outro terunduh).
    range_low, range_high = parse_outro_range()
    outro_durations = {}
    # Ingatan potongan per file outro dalam batch ini, diisi awal
    # dengan outro terakhir batch sebelumnya. Pemakaian ulang file
    # yang sama wajib beda titik potong/durasi dari pemakaian
    # terakhirnya sendiri, bukan hanya dari video sebelumnya.
    last_cut_by_outro = {}
    if LAST_OUTRO_ID:
        last_cut_by_outro[LAST_OUTRO_ID] = (
            parse_last_outro_start(),
            parse_last_outro_duration(),
        )
    batch_stamp = datetime.now(timezone(timedelta(hours=7))).strftime(
        "%Y%m%d_%H%M%S"
    )
    for idx, plan in enumerate(plans, start=1):
        outro = plan["outro"]
        if outro["rel_id"] not in outro_durations:
            outro_durations[outro["rel_id"]] = probe_duration(
                outro["local_path"]
            )
        prev_start, prev_duration = last_cut_by_outro.get(
            outro["rel_id"], (None, None)
        )
        start, clip_seconds = pick_outro_clip(
            outro_durations[outro["rel_id"]],
            same_as_prev=outro["rel_id"] in last_cut_by_outro,
            prev_start=prev_start,
            prev_duration=prev_duration,
            range_low=range_low,
            range_high=range_high,
        )
        plan["outro_start"] = start
        plan["outro_clip_seconds"] = clip_seconds
        plan["main_theme"] = main_theme_name(plan["main"])
        plan["outro_product"] = outro_product_name(outro)
        plan["output_path"] = build_output_path(
            plan["main"], outro, idx, batch_stamp,
            file_code=FILE_CODE, main_request=MAIN_REQUEST,
        )
        last_cut_by_outro[outro["rel_id"]] = (start, clip_seconds)

    # Render paralel, kirim berurutan agar urutan video terjaga.
    edit_status(
        status_id,
        f"🎬 Merender {total} video (menggabungkan outro acak "
        f"{range_low:g}–{range_high:g} detik)...",
    )
    render_results = {}
    with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as pool:
        futures = {
            pool.submit(
                render_with_size_guard,
                plan["main"]["local_path"],
                plan["outro"]["local_path"],
                plan["output_path"],
                plan["outro_start"],
                plan["outro_clip_seconds"],
            ): idx
            for idx, plan in enumerate(plans)
        }
        for future in as_completed(futures):
            idx = futures[future]
            try:
                render_results[idx] = future.result()
            except Exception as exc:
                render_results[idx] = exc

    newly_used = []
    failures = []
    sync_results = []

    for idx, plan in enumerate(plans, start=1):
        progress_label = f"{idx}/{total}"
        main_item = plan["main"]
        result = render_results[idx - 1]
        if isinstance(result, Exception):
            failures.append((Path(main_item["rel_id"]).name, str(result)))
            print(
                f"[render] Gagal {progress_label} {main_item['rel_id']}: "
                f"{result}",
                file=sys.stderr,
                flush=True,
            )
            continue
        info = result
        output_path = plan["output_path"]
        try:
            dur_main = info["main_duration"]
            dur_out = probe_duration(output_path)
            print(
                f"[render] Selesai {progress_label}: outro "
                f"{plan['outro']['rel_id']} mulai "
                f"{info['start_time']:.2f}s durasi "
                f"{info['clip_seconds']:.2f}s; durasi {dur_main:.1f}s "
                f"-> {dur_out:.1f}s.",
                flush=True,
            )
            send_uploading_action()
            edit_status(
                status_id, f"📤 Mengunggah video {progress_label} ke Telegram..."
            )
            caption_lines = []
            if FILE_CODE:
                caption_lines.append(Path(output_path).name)
            if MAIN_REQUEST and plan.get("main_theme"):
                caption_lines.append(f"🎞️ Utama: {plan['main_theme']}")
            if plan.get("outro_product"):
                caption_lines.append(f"🎬 Outro: {plan['outro_product']}")
            caption_lines.append(
                f"Durasi: {dur_main:.1f}s -> {dur_out:.1f}s"
            )
            send_telegram_video(
                output_path,
                caption="\n".join(caption_lines),
                duration=dur_out,
            )
            newly_used.append(main_item["rel_id"])
            sync_results.append(
                report_used_files(
                    [main_item["rel_id"]],
                    outro_id=plan["outro"]["rel_id"],
                    outro_start=plan["outro_start"],
                    outro_duration=plan["outro_clip_seconds"],
                )
            )
        except SystemExit:
            raise
        except Exception as exc:
            failures.append((Path(main_item["rel_id"]).name, str(exc)))
            print(
                f"[render] Gagal {progress_label} {main_item['rel_id']}: {exc}",
                file=sys.stderr,
                flush=True,
            )

    report_batch_done()

    if not newly_used:
        fail_with_telegram(
            "Semua render batch gagal: "
            + "; ".join(f"{name}: {err}" for name, err in failures)
        )

    sisa_stok = len(unused_videos) - len(newly_used)
    final_lines = [
        f"✅ Selesai! {len(newly_used)} video berhasil dibuat.",
        f"⏱️ Durasi proses: {format_process_duration()}.",
        f"📦 Sisa stok video utama belum terpakai: {sisa_stok} video.",
    ]
    if failures:
        final_lines.append(
            f"⚠️ {len(failures)} video gagal: "
            + ", ".join(name for name, _ in failures)
        )
    if "failed" in sync_results:
        final_lines.append(
            "⚠️ Sinkronisasi used_files ke Worker gagal; file yang baru "
            "terpakai mungkin terpakai ulang di batch berikutnya."
        )
    elif sync_results and all(result == "skipped" for result in sync_results):
        final_lines.append(
            "ℹ️ Sinkronisasi used_files belum dikonfigurasi "
            "(WORKER_URL/MARK_USED_SECRET), jadi stok terpakai di KV "
            "belum ter-update."
        )
    final_text = "\n".join(final_lines)
    # Edit pesan progres menjadi ringkasan, DAN kirim ringkasan
    # sebagai pesan baru di bawah video-video hasil agar langsung
    # terlihat tanpa menggulir ke atas.
    edit_status(status_id, final_text)
    send_telegram_message(final_text)


if __name__ == "__main__":
    main()
