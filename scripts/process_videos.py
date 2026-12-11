#!/usr/bin/env python3
"""
Auto-Stitcher Cloud — pipeline render video otomatis (batch Google Drive).

Alur:
  Worker mengirim repository_dispatch render_batch berisi folder
  Video Utama (main_url), folder Video Akhir/Outro (outro_url), jumlah
  video (count), dan daftar file terpakai (used_files)
    -> unduh kedua folder Google Drive (gdown)
    -> ambil count video utama yang belum terpakai (anti-duplikat)
    -> gabungkan tiap video utama dengan potongan acak 3 detik outro
    -> kirim tiap hasil MP4 ke Telegram (sendVideo)
    -> laporkan file baru terpakai ke Worker (POST /mark-used) agar
       used_files di KV ter-update

Environment variables:
  TELEGRAM_BOT_TOKEN  (wajib)  token bot Telegram
  CHAT_ID             (wajib)  chat tujuan hasil render
  THREAD_ID           (opsional) message_thread_id topik forum; kosong
                      atau "general" berarti tanpa topik
  MAIN_URL            (wajib)  link folder Google Drive video utama
  OUTRO_URL           (wajib)  link folder Google Drive klip outro
                      (fallback: OUTRO_DRIVE_URL)
  COUNT               (opsional, default 1) jumlah video, bilangan
                      bulat 1..30
  USED_FILES          (opsional) JSON array nama/path file video utama
                      yang sudah terpakai
  TOPIC_KEY           (opsional) key KV topik untuk sinkronisasi
                      used_files, mis. "topic:-100xxx:123"
  WORKER_URL          (opsional) URL Worker untuk POST /mark-used
  MARK_USED_SECRET    (opsional) secret header X-Mark-Used-Secret
  HOOK_TEXT           (opsional) teks hook; ditempel hanya pada klip
                      utama bila terisi, dilewati bila kosong
"""

import json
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
MAIN_URL = (
    os.environ.get("MAIN_URL", "").strip()
    or os.environ.get("MAIN_DRIVE_URL", "").strip()
)
OUTRO_URL = (
    os.environ.get("OUTRO_URL", "").strip()
    or os.environ.get("OUTRO_DRIVE_URL", "").strip()
)
COUNT_RAW = os.environ.get("COUNT", "1").strip()
USED_FILES_RAW = os.environ.get("USED_FILES", "").strip()
TOPIC_KEY = os.environ.get("TOPIC_KEY", "").strip()
WORKER_URL = os.environ.get("WORKER_URL", "").strip()
MARK_USED_SECRET = os.environ.get("MARK_USED_SECRET", "").strip()
HOOK_TEXT = os.environ.get("HOOK_TEXT", "").strip()

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}

BASE_DIR = Path("workspace")
MAIN_DIR = BASE_DIR / "main"
OUTRO_DIR = BASE_DIR / "outro"
OUTPUT_DIR = BASE_DIR / "output"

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

SEND_MAIN_LINK_HINT = (
    "Ketik /utama di topik ini untuk menyetel folder Google Drive "
    "Video Utama terlebih dahulu, lalu ketik buatkan video lagi."
)

SEND_OUTRO_LINK_HINT = (
    "Ketik /outro di topik ini untuk menyetel folder Google Drive "
    "Video Akhir (Outro) terlebih dahulu, lalu ketik buatkan video lagi."
)


def download_drive_folder(url, output_dir, label, hint=SEND_OUTRO_LINK_HINT):
    """
    Unduh isi folder Google Drive apa pun nama foldernya ke output_dir.

    Isi lama output_dir dibersihkan dulu agar kandidat tidak tercampur
    sisa unduhan sebelumnya. Gagal -> error Telegram + exit(1).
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
            f"Gagal mengunduh folder {label} dari Google Drive: {exc}. {hint}"
        )
        return  # tidak tercapai, untuk penenang linter
    if not result:
        fail_with_telegram(
            f"Folder {label} kosong atau tidak dapat diakses. "
            "Pastikan link folder Google Drive benar dan dibagikan "
            f"dengan akses 'siapa saja yang memiliki link'. {hint}"
        )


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


def file_id_for(path, root):
    """ID stabil file relatif terhadap root unduhan, mis. 'sub/clip.mp4'."""
    return Path(path).relative_to(root).as_posix()


def report_used_files(newly_used):
    """
    Laporkan file baru terpakai ke Worker (POST /mark-used).

    Mengembalikan "ok", "failed", atau "skipped" (WORKER_URL/TOPIC_KEY
    belum dikonfigurasi). Kegagalan sinkronisasi tidak menggagalkan
    render yang sudah terkirim.
    """
    if not WORKER_URL or not TOPIC_KEY:
        return "skipped"
    headers = {"Content-Type": "application/json"}
    if MARK_USED_SECRET:
        headers["X-Mark-Used-Secret"] = MARK_USED_SECRET
    try:
        response = requests.post(
            f"{WORKER_URL.rstrip('/')}/mark-used",
            json={"topic_key": TOPIC_KEY, "used_files": list(newly_used)},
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
    main_path,
    outro_path,
    output_path,
    hook_text="",
    status_id=None,
    progress_label="1/1",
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
                f"🎬 Merender video {progress_label} (menggabungkan outro "
                "3 detik, menurunkan kualitas agar dapat dikirim ke "
                "Telegram)...",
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
    used_files = parse_used_files()

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    status_id = send_status(
        "📥 Mengunduh bahan video utama & aset outro dari Google Drive..."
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

    download_drive_folder(
        MAIN_URL, MAIN_DIR, "Video Utama (MAIN_URL)", hint=SEND_MAIN_LINK_HINT
    )
    download_drive_folder(
        OUTRO_URL, OUTRO_DIR, "Video Akhir/Outro (OUTRO_URL)",
        hint=SEND_OUTRO_LINK_HINT,
    )

    main_videos = find_videos(MAIN_DIR)
    if not main_videos:
        fail_with_telegram(
            "Folder Video Utama tidak berisi video: tidak ditemukan file "
            "video (.mp4/.mov/.mkv/.avi/.webm) setelah unduhan. "
            f"{SEND_MAIN_LINK_HINT}"
        )
    outro_videos = find_videos(OUTRO_DIR)
    if not outro_videos:
        fail_with_telegram(
            "Folder Video Akhir (Outro) tidak berisi video: tidak "
            "ditemukan file video (.mp4/.mov/.mkv/.avi/.webm) setelah "
            f"unduhan. {SEND_OUTRO_LINK_HINT}"
        )

    unused_videos = [
        path
        for path in main_videos
        if file_id_for(path, MAIN_DIR) not in used_files
    ]
    selected_videos = unused_videos[:count]
    total = len(selected_videos)

    edit_status(
        status_id,
        f"🔍 Ditemukan {len(unused_videos)} stok video utama belum "
        f"terpakai. Memulai proses {total} video...",
    )

    if total == 0:
        final_text = (
            "⚠️ Stok video utama habis: 0 video belum terpakai dari "
            f"{len(main_videos)} file di folder Video Utama. Tambahkan "
            "video baru ke folder tersebut atau ketik /resetstok di "
            "topik ini untuk mengulang stok."
        )
        if not edit_status(status_id, final_text):
            send_telegram_message(final_text)
        return

    if len(unused_videos) < count:
        send_telegram_message(
            f"⚠️ Stok video utama tersisa {len(unused_videos)}, kurang "
            f"dari {count} yang diminta. Memproses {total} video saja."
        )

    newly_used = []
    failures = []
    sync_results = []

    for idx, main_path in enumerate(selected_videos, start=1):
        progress_label = f"{idx}/{total}"
        outro_path = random.choice(outro_videos)
        output_path = OUTPUT_DIR / f"{main_path.stem}_stitched_{idx}.mp4"
        print(
            f"[render] {progress_label} {main_path.name} + outro "
            f"{outro_path.name} -> {output_path.name} "
            f"({'dengan' if HOOK_TEXT else 'tanpa'} teks hook)",
            flush=True,
        )
        try:
            edit_status(
                status_id,
                f"🎬 Merender video {progress_label} (menggabungkan "
                "outro 3 detik)...",
            )
            info = render_with_size_guard(
                main_path,
                outro_path,
                output_path,
                hook_text=HOOK_TEXT,
                status_id=status_id,
                progress_label=progress_label,
            )
            dur_main = info["main_duration"]
            dur_out = probe_duration(output_path)
            print(
                f"[render] Selesai {progress_label}: outro mulai "
                f"{info['start_time']:.2f}s dari durasi "
                f"{info['outro_duration']:.2f}s; durasi {dur_main:.1f}s "
                f"-> {dur_out:.1f}s.",
                flush=True,
            )
            send_uploading_action()
            edit_status(
                status_id, f"📤 Mengunggah video {progress_label} ke Telegram..."
            )
            send_telegram_video(
                output_path,
                caption=f"Durasi: {dur_main:.1f}s -> {dur_out:.1f}s",
                duration=dur_out,
            )
            used_id = file_id_for(main_path, MAIN_DIR)
            newly_used.append(used_id)
            sync_results.append(report_used_files([used_id]))
        except SystemExit:
            raise
        except Exception as exc:
            failures.append((main_path.name, str(exc)))
            print(
                f"[render] Gagal {progress_label} {main_path.name}: {exc}",
                file=sys.stderr,
                flush=True,
            )

    if not newly_used:
        fail_with_telegram(
            "Semua render batch gagal: "
            + "; ".join(f"{name}: {err}" for name, err in failures)
        )

    sisa_stok = len(unused_videos) - len(newly_used)
    final_lines = [
        f"✅ Selesai! {len(newly_used)} video berhasil dibuat.",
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
    if not edit_status(status_id, final_text):
        send_telegram_message(final_text)


if __name__ == "__main__":
    main()
