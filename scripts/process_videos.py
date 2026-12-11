#!/usr/bin/env python3
"""
Auto-Stitcher Cloud — pipeline render video otomatis.

Alur:
  Video utama dikirim langsung sebagai file video di Telegram
    -> unduh dari Telegram Bot API (getFile, maks. 20 MB)
  Klip outro diambil dari folder Google Drive (gdown)
    -> gabungkan video utama dengan potongan acak 3 detik dari outro
    -> kirim hasil MP4 kembali ke Telegram (sendVideo)

Environment variables:
  TELEGRAM_BOT_TOKEN  (wajib)  token bot Telegram
  CHAT_ID             (wajib)  chat tujuan hasil render
  THREAD_ID           (opsional, string angka) message_thread_id topik forum
  FILE_ID             (wajib)  file_id video utama dari Telegram
  OUTRO_DRIVE_URL     link folder Google Drive berisi klip outro (>3 detik);
                      berasal dari folder aset topik yang disimpan Worker di
                      KV, atau fallback secret GitHub. Boleh kosong -> skrip
                      mengirim pesan error agar pengguna mengirim link folder
                      Drive ke topik tersebut terlebih dahulu
  HOOK_TEXT           (opsional) caption video; ditempel hanya pada klip utama
                                 bila terisi, dilewati sepenuhnya bila kosong
"""

import os
import random
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import gdown
import requests

# ---------------------------------------------------------------------------
# Konfigurasi
# ---------------------------------------------------------------------------

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
THREAD_ID_RAW = os.environ.get("THREAD_ID", "").strip()
FILE_ID = os.environ.get("FILE_ID", "").strip()
OUTRO_DRIVE_URL = os.environ.get("OUTRO_DRIVE_URL", "").strip()
HOOK_TEXT = os.environ.get("HOOK_TEXT", "").strip()

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}

BASE_DIR = Path("workspace")
MAIN_DIR = BASE_DIR / "main"
MAIN_VIDEO_PATH = MAIN_DIR / "input.mp4"
OUTRO_DIR = BASE_DIR / "outro"
OUTPUT_DIR = BASE_DIR / "output"

# Bot API hanya dapat mengunduh file hingga 20 MB untuk bot.
MAX_TELEGRAM_FILE_BYTES = 20 * 1024 * 1024

# Bot API hanya dapat mengirim video hingga 50 MB via sendVideo.
MAX_TELEGRAM_SEND_BYTES = 50 * 1024 * 1024

# Tangga kualitas render: mulai dari kualitas tertinggi; turun hanya
# bila hasil render melebihi batas kirim Telegram 50 MB.
QUALITY_LADDER = [
    {"crf": 18, "preset": "medium", "audio_bitrate": "192k"},
    {"crf": 23, "preset": "veryfast", "audio_bitrate": "128k"},
    {"crf": 28, "preset": "veryfast", "audio_bitrate": "96k"},
]

OUTRO_CLIP_SECONDS = 3.0
TARGET_WIDTH = 1080
TARGET_HEIGHT = 1920
TARGET_FPS = 30
FONT_FILE = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
HOOK_MAX_CHARS_PER_LINE = 24

TELEGRAM_API_BASE = "https://api.telegram.org"


def thread_id_value():
    """Kembalikan THREAD_ID sebagai int, atau None bila kosong/bukan angka."""
    if THREAD_ID_RAW.isdigit():
        return int(THREAD_ID_RAW)
    return None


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
        response = requests.post(
            f"{TELEGRAM_API_BASE}/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            data=telegram_payload({"text": text}),
            timeout=30,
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
        response = requests.post(
            f"{TELEGRAM_API_BASE}/bot{TELEGRAM_BOT_TOKEN}/sendChatAction",
            data=telegram_payload({"action": "upload_video"}),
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
        response = requests.post(
            f"{TELEGRAM_API_BASE}/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            data=telegram_payload({"text": text}),
            timeout=30,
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
    """Kirim satu file MP4 hasil render ke Telegram via sendVideo."""
    data = telegram_payload(
        {
            "width": TARGET_WIDTH,
            "height": TARGET_HEIGHT,
            "supports_streaming": "true",
        }
    )
    if duration is not None:
        data["duration"] = int(round(duration))
    if caption:
        data["caption"] = caption[:1024]
    with open(video_path, "rb") as video_file:
        response = requests.post(
            f"{TELEGRAM_API_BASE}/bot{TELEGRAM_BOT_TOKEN}/sendVideo",
            data=data,
            files={"video": video_file},
            timeout=600,
        )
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
    bila edit gagal, kirim pesan error baru sebagai cadangan.
    """
    print(f"[error] {message}", file=sys.stderr, flush=True)
    error_text = f"❌ Auto-Stitcher gagal:\n{message}"
    if not edit_status(STATUS_MESSAGE_ID, error_text):
        send_telegram_message(error_text)
    sys.exit(1)


# ---------------------------------------------------------------------------
# Unduh & pencarian file
# ---------------------------------------------------------------------------

SEND_OUTRO_LINK_HINT = (
    "Kirim link folder Google Drive berisi klip outro ke topik ini "
    "terlebih dahulu, lalu kirim ulang videonya."
)


def download_drive_folder(url, output_dir, label):
    """
    Unduh isi folder Google Drive apa pun nama foldernya ke output_dir.

    Isi lama output_dir dibersihkan dulu agar kandidat outro tidak
    tercampur sisa unduhan sebelumnya. Gagal -> error Telegram + exit(1).
    """
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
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
            f"Gagal mengunduh folder {label} dari Google Drive: {exc}. "
            f"{SEND_OUTRO_LINK_HINT}"
        )
        return  # tidak tercapai, untuk penenang linter
    if not result:
        fail_with_telegram(
            f"Folder {label} kosong atau tidak dapat diakses. "
            "Pastikan link folder Google Drive benar dan dibagikan "
            f"dengan akses 'siapa saja yang memiliki link'. {SEND_OUTRO_LINK_HINT}"
        )


def download_main_video_from_telegram():
    """
    Unduh video utama dari Telegram Bot API ke workspace/main/input.mp4.

    Gagal (getFile error, unduhan error, atau ukuran >20 MB) -> pesan
    error jelas ke Telegram lalu keluar dengan sys.exit(1).
    """
    MAIN_DIR.mkdir(parents=True, exist_ok=True)
    print("[download] Meminta file video utama dari Telegram (getFile) ...", flush=True)

    try:
        response = requests.get(
            f"{TELEGRAM_API_BASE}/bot{TELEGRAM_BOT_TOKEN}/getFile",
            params={"file_id": FILE_ID},
            timeout=30,
        )
    except requests.RequestException as exc:
        fail_with_telegram(f"Gagal menghubungi Telegram untuk getFile: {exc}")
        return

    try:
        payload = response.json()
    except ValueError:
        payload = {}

    if response.status_code != 200 or not payload.get("ok"):
        description = str(payload.get("description") or response.text[:200]).strip()
        fail_with_telegram(
            "Telegram menolak permintaan getFile untuk video utama "
            f"(HTTP {response.status_code}: {description}). "
            "Kirim ulang videonya ke bot."
        )
        return

    result = payload.get("result") or {}
    file_path = result.get("file_path")
    file_size = result.get("file_size")
    if not file_path:
        fail_with_telegram(
            "Respons getFile Telegram tidak berisi file_path. Kirim ulang videonya ke bot."
        )
        return

    if isinstance(file_size, int) and file_size > MAX_TELEGRAM_FILE_BYTES:
        size_mb = file_size / (1024 * 1024)
        fail_with_telegram(
            f"Video utama terlalu besar ({size_mb:.1f} MB). Bot API hanya "
            "dapat mengunduh file maks. 20 MB. Kompres atau potong videonya "
            "lalu kirim ulang."
        )
        return

    file_url = f"{TELEGRAM_API_BASE}/file/bot{TELEGRAM_BOT_TOKEN}/{file_path}"
    print("[download] Mengunduh video utama dari Telegram ...", flush=True)
    downloaded = 0
    try:
        with requests.get(file_url, stream=True, timeout=120) as download:
            if download.status_code != 200:
                fail_with_telegram(
                    "Gagal mengunduh video utama dari Telegram "
                    f"(HTTP {download.status_code}). Kirim ulang videonya ke bot."
                )
                return
            content_length = download.headers.get("Content-Length")
            if content_length and content_length.isdigit() and int(content_length) > MAX_TELEGRAM_FILE_BYTES:
                size_mb = int(content_length) / (1024 * 1024)
                fail_with_telegram(
                    f"Video utama terlalu besar ({size_mb:.1f} MB). Bot API hanya "
                    "dapat mengunduh file maks. 20 MB. Kompres atau potong "
                    "videonya lalu kirim ulang."
                )
                return
            with open(MAIN_VIDEO_PATH, "wb") as out_file:
                for chunk in download.iter_content(chunk_size=1024 * 256):
                    if not chunk:
                        continue
                    downloaded += len(chunk)
                    if downloaded > MAX_TELEGRAM_FILE_BYTES:
                        out_file.close()
                        MAIN_VIDEO_PATH.unlink(missing_ok=True)
                        fail_with_telegram(
                            "Video utama melebihi batas unduhan Bot API 20 MB. "
                            "Kompres atau potong videonya lalu kirim ulang."
                        )
                        return
                    out_file.write(chunk)
    except requests.RequestException as exc:
        MAIN_VIDEO_PATH.unlink(missing_ok=True)
        fail_with_telegram(f"Gagal mengunduh video utama dari Telegram: {exc}")
        return

    if downloaded == 0 or not MAIN_VIDEO_PATH.exists():
        fail_with_telegram(
            "Unduhan video utama dari Telegram kosong. Kirim ulang videonya ke bot."
        )
        return

    print(
        f"[download] Video utama tersimpan ({downloaded / (1024 * 1024):.2f} MB).",
        flush=True,
    )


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

def run_probe(args):
    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        check=False,
    )
    return result


def probe_duration(video_path):
    """Ambil durasi video (detik, float) via ffprobe."""
    result = run_probe(
        [
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ]
    )
    try:
        return float(result.stdout.strip())
    except (ValueError, AttributeError):
        raise RuntimeError(
            f"ffprobe tidak dapat membaca durasi {Path(video_path).name}: "
            f"{result.stderr.strip()[:300]}"
        )


def has_audio_stream(video_path):
    """True bila video memiliki setidaknya satu trek audio."""
    result = run_probe(
        [
            "ffprobe",
            "-v", "error",
            "-select_streams", "a",
            "-show_entries", "stream=index",
            "-of", "csv=p=0",
            str(video_path),
        ]
    )
    return bool(result.stdout.strip())


# ---------------------------------------------------------------------------
# Hook text (drawtext)
# ---------------------------------------------------------------------------

def wrap_text(text, max_chars=HOOK_MAX_CHARS_PER_LINE):
    """Bungkus teks otomatis, maksimal `max_chars` karakter per baris."""
    lines = []
    for paragraph in text.splitlines():
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        lines.extend(
            textwrap.wrap(
                paragraph,
                width=max_chars,
                break_long_words=True,
                break_on_hyphens=False,
            )
        )
    return "\n".join(lines)


def write_hook_textfile(hook_text, directory):
    """
    Tulis hook text yang sudah dibungkus ke file teks sementara.

    Teks diberikan ke drawtext lewat opsi textfile (bukan text= inline)
    karena escape inline untuk karakter khusus (\\, :, ', %) terbukti
    rapuh di ffmpeg: \\' di dalam text='...' membuat filtergraph gagal
    diparse, dan teknik tutup-buka kutip menghilangkan tanda petik dari
    hasil render. Lewat textfile, seluruh karakter khusus tampil persis
    seperti aslinya (terverifikasi visual), dan opsi expansion=none
    membuat % diperlakukan literal, bukan sebagai ekspansi drawtext.
    """
    import tempfile

    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        suffix=".txt",
        prefix="hook_",
        dir=str(directory),
        delete=False,
    )
    try:
        handle.write(wrap_text(hook_text))
    finally:
        handle.close()
    return Path(handle.name)


def build_drawtext_filter(hook_textfile):
    # Path textfile dibuat oleh kita sendiri (tanpa karakter khusus);
    # kutip tunggal tetap di-escape untuk keamanan filtergraph.
    safe_path = str(hook_textfile).replace("'", "'\\''")
    return (
        f"drawtext=fontfile='{FONT_FILE}'"
        f":textfile='{safe_path}'"
        f":expansion=none"
        f":fontcolor=white"
        f":fontsize=58"
        f":line_spacing=12"
        f":box=1:boxcolor=black@0.65:boxborderw=24"
        f":x=(w-text_w)/2:y=h*0.18"
    )


# ---------------------------------------------------------------------------
# Render satu pasangan video
# ---------------------------------------------------------------------------

VIDEO_NORMALIZE = (
    f"scale={TARGET_WIDTH}:{TARGET_HEIGHT}:force_original_aspect_ratio=increase:flags=lanczos,"
    f"crop={TARGET_WIDTH}:{TARGET_HEIGHT},setsar=1,fps={TARGET_FPS},format=yuv420p"
)
AUDIO_NORMALIZE = "aformat=sample_rates=44100:channel_layouts=stereo,asetpts=PTS-STARTPTS"


def build_audio_filter(input_index, has_audio, segment_seconds, label):
    """
    Bangun rantai filter audio untuk satu segmen.

    Bila sumber tidak memiliki trek audio, buat trek hening dengan
    anullsrc agar filter concat tidak pernah error. Audio di-pad lalu
    di-trim tepat sepanjang durasi segmen video agar sinkron.
    """
    duration = f"{segment_seconds:.3f}"
    if has_audio:
        return (
            f"[{input_index}:a]{AUDIO_NORMALIZE},apad,atrim=0:{duration}[{label}]"
        )
    return (
        f"anullsrc=r=44100:cl=stereo,{AUDIO_NORMALIZE},"
        f"atrim=0:{duration}[{label}]"
    )


def process_one_video(
    main_path,
    outro_path,
    output_path,
    hook_text="",
    crf=18,
    preset="medium",
    audio_bitrate="192k",
):
    """
    Gabungkan satu video utama dengan potongan acak 3 detik dari outro.

    Kualitas default: H.264 High Profile level 4.2, preset medium,
    CRF 18, audio AAC 192k — tajam dan tidak mudah buram di Telegram.
    Parameter crf/preset/audio_bitrate hanya diturunkan oleh tangga
    fallback ukuran file (lihat render_with_size_guard).

    Mengembalikan dict berisi start_time dan durasi outro yang dipakai.
    Melempar RuntimeError bila ffmpeg gagal.
    """
    main_duration = probe_duration(main_path)
    outro_duration = probe_duration(outro_path)

    max_start = max(0.0, outro_duration - OUTRO_CLIP_SECONDS)
    start_time = round(random.uniform(0.0, max_start), 2)
    clip_seconds = min(OUTRO_CLIP_SECONDS, max(0.0, outro_duration - start_time))

    main_has_audio = has_audio_stream(main_path)
    outro_has_audio = has_audio_stream(outro_path)

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    hook_textfile = None
    main_video_filter = VIDEO_NORMALIZE
    if hook_text:
        hook_textfile = write_hook_textfile(hook_text, output_path.parent)
        main_video_filter = (
            f"{main_video_filter},{build_drawtext_filter(hook_textfile)}"
        )

    filter_complex = ";".join(
        [
            f"[0:v]{main_video_filter}[v0]",
            f"[1:v]{VIDEO_NORMALIZE}[v1]",
            build_audio_filter(0, main_has_audio, main_duration, "a0"),
            build_audio_filter(1, outro_has_audio, clip_seconds, "a1"),
            "[v0][a0][v1][a1]concat=n=2:v=1:a=1[outv][outa]",
        ]
    )

    command = [
        "ffmpeg",
        "-y",
        "-i", str(main_path),
        "-ss", f"{start_time:.2f}",
        "-t", f"{OUTRO_CLIP_SECONDS:.1f}",
        "-i", str(outro_path),
        "-filter_complex", filter_complex,
        "-map", "[outv]",
        "-map", "[outa]",
        "-map_metadata", "-1",
        "-c:v", "libx264",
        "-preset", preset,
        "-crf", str(crf),
        "-profile:v", "high",
        "-level", "4.2",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", audio_bitrate,
        "-shortest",
        "-movflags", "+faststart",
        str(output_path),
    ]

    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    finally:
        if hook_textfile is not None:
            hook_textfile.unlink(missing_ok=True)
    if result.returncode != 0:
        tail = "\n".join(result.stderr.strip().splitlines()[-15:])
        raise RuntimeError(
            f"ffmpeg gagal merender {Path(main_path).name}:\n{tail}"
        )

    return {
        "main_duration": main_duration,
        "start_time": start_time,
        "outro_duration": outro_duration,
        "clip_seconds": clip_seconds,
        "main_has_audio": main_has_audio,
        "outro_has_audio": outro_has_audio,
        "crf": crf,
        "preset": preset,
        "audio_bitrate": audio_bitrate,
    }


def render_with_size_guard(
    main_path, outro_path, output_path, hook_text="", status_id=None
):
    """
    Render dengan kualitas tertinggi (CRF 18), turun tangga kualitas
    hanya bila hasil melebihi batas kirim Telegram 50 MB.

    Mengembalikan info render terakhir yang ukurannya dapat dikirim.
    Melempar RuntimeError bila semua tangga kualitas tetap terlalu besar.
    """
    info = None
    for attempt, quality in enumerate(QUALITY_LADDER, start=1):
        if attempt > 1:
            edit_status(
                status_id,
                "🎬 Merender video 1/1 (menggabungkan outro 3 detik, "
                "menurunkan kualitas agar dapat dikirim ke Telegram)...",
            )
        info = process_one_video(
            main_path,
            outro_path,
            output_path,
            hook_text=hook_text,
            **quality,
        )
        size = Path(output_path).stat().st_size
        print(
            f"[render] Percobaan {attempt}: CRF {quality['crf']} "
            f"preset {quality['preset']} audio {quality['audio_bitrate']} "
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
        "lalu kirim ulang."
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def validate_required_env():
    missing = []
    for name, value in [
        ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
        ("CHAT_ID", CHAT_ID),
        ("FILE_ID", FILE_ID),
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

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    status_id = send_status(
        "📥 Mengunduh video utama dari Telegram & aset outro dari Google Drive..."
    )

    # Video utama: langsung dari Telegram Bot API (maks. 20 MB).
    download_main_video_from_telegram()

    # Klip outro: dari folder aset topik (Worker KV) atau fallback secret.
    if not OUTRO_DRIVE_URL:
        fail_with_telegram(
            "Folder outro untuk topik ini belum diatur. "
            f"{SEND_OUTRO_LINK_HINT}"
        )
    if "drive.google.com" not in OUTRO_DRIVE_URL:
        fail_with_telegram(
            "Link folder outro tersimpan bukan link Google Drive. "
            f"{SEND_OUTRO_LINK_HINT}"
        )
    download_drive_folder(OUTRO_DRIVE_URL, OUTRO_DIR, "outro (OUTRO_DRIVE_URL)")
    outro_videos = find_videos(OUTRO_DIR)
    if not outro_videos:
        fail_with_telegram(
            "Folder outro tidak berisi video: tidak ditemukan file video "
            "(.mp4/.mov/.mkv/.avi/.webm) setelah unduhan. "
            f"{SEND_OUTRO_LINK_HINT}"
        )

    edit_status(
        status_id,
        f"🔍 Ditemukan {len(outro_videos)} stok klip outro siap pakai. "
        "Memulai proses 1 video...",
    )

    outro_path = random.choice(outro_videos)
    output_path = OUTPUT_DIR / f"{MAIN_VIDEO_PATH.stem}_stitched.mp4"
    print(
        f"[render] {MAIN_VIDEO_PATH.name} + outro {outro_path.name} "
        f"-> {output_path.name} "
        f"({'dengan' if HOOK_TEXT else 'tanpa'} teks hook)",
        flush=True,
    )

    try:
        edit_status(
            status_id,
            "🎬 Merender video 1/1 (menggabungkan outro 3 detik)...",
        )
        info = render_with_size_guard(
            MAIN_VIDEO_PATH,
            outro_path,
            output_path,
            hook_text=HOOK_TEXT,
            status_id=status_id,
        )
        dur_main = info["main_duration"]
        dur_out = probe_duration(output_path)
        print(
            f"[render] Selesai: outro mulai {info['start_time']:.2f}s "
            f"dari durasi {info['outro_duration']:.2f}s; "
            f"durasi {dur_main:.1f}s -> {dur_out:.1f}s.",
            flush=True,
        )
        send_uploading_action()
        edit_status(status_id, "📤 Mengunggah video 1/1 ke Telegram...")
        send_telegram_video(
            output_path,
            caption=f"Durasi: {dur_main:.1f}s -> {dur_out:.1f}s",
            duration=dur_out,
        )
        final_text = (
            "✅ Selesai! 1 video berhasil dibuat.\n"
            f"📦 Sisa stok klip outro di folder topik ini: "
            f"{len(outro_videos)} video (dapat dipakai ulang)."
        )
        if not edit_status(status_id, final_text):
            send_telegram_message(final_text)
    except SystemExit:
        raise
    except Exception as exc:
        fail_with_telegram(f"Gagal memproses video utama: {exc}")


if __name__ == "__main__":
    main()
