#!/usr/bin/env python3
"""
Auto-Stitcher Cloud — pipeline render video otomatis.

Alur:
  Google Drive (folder utama + folder outro)
    -> unduh dengan gdown
    -> gabungkan tiap video utama dengan potongan acak 3 detik dari outro
    -> kirim hasil MP4 ke Telegram (sendVideo) + pesan ringkasan

Environment variables:
  TELEGRAM_BOT_TOKEN  (wajib)  token bot Telegram
  CHAT_ID             (wajib)  chat tujuan hasil render
  THREAD_ID           (opsional, string angka) message_thread_id topik forum
  MAIN_DRIVE_URL      (wajib)  link folder Google Drive berisi klip utama
  OUTRO_DRIVE_URL     (wajib)  link folder Google Drive berisi klip outro (>3 detik)
  HOOK_TEXT           (opsional) teks judul yang ditempel hanya pada klip utama
"""

import os
import random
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
MAIN_DRIVE_URL = os.environ.get("MAIN_DRIVE_URL", "").strip()
OUTRO_DRIVE_URL = os.environ.get("OUTRO_DRIVE_URL", "").strip()
HOOK_TEXT = os.environ.get("HOOK_TEXT", "").strip()

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}

BASE_DIR = Path("workspace")
MAIN_DIR = BASE_DIR / "main"
OUTRO_DIR = BASE_DIR / "outro"
OUTPUT_DIR = BASE_DIR / "output"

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


def send_telegram_video(video_path, caption=None):
    """Kirim satu file MP4 hasil render ke Telegram via sendVideo."""
    data = telegram_payload({"supports_streaming": "true"})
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
    """Kirim pesan error ke Telegram lalu keluar dengan kode 1."""
    print(f"[error] {message}", file=sys.stderr, flush=True)
    send_telegram_message(f"❌ Auto-Stitcher gagal:\n{message}")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Unduh & pencarian file
# ---------------------------------------------------------------------------

def download_drive_folder(url, output_dir, label):
    """Unduh isi folder Google Drive. Gagal -> error Telegram + exit(1)."""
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
        fail_with_telegram(f"Gagal mengunduh folder {label} dari Google Drive: {exc}")
        return  # tidak tercapai, untuk penenang linter
    if not result:
        fail_with_telegram(
            f"Folder {label} kosong atau tidak dapat diakses. "
            "Pastikan link folder Google Drive benar dan dibagikan "
            "dengan akses 'siapa saja yang memiliki link'."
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
    f"scale={TARGET_WIDTH}:{TARGET_HEIGHT}:force_original_aspect_ratio=increase,"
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


def process_one_video(main_path, outro_path, output_path, hook_text=""):
    """
    Gabungkan satu video utama dengan potongan acak 3 detik dari outro.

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
        "-preset", "veryfast",
        "-crf", "23",
        "-c:a", "aac",
        "-b:a", "128k",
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
        "start_time": start_time,
        "outro_duration": outro_duration,
        "clip_seconds": clip_seconds,
        "main_has_audio": main_has_audio,
        "outro_has_audio": outro_has_audio,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def validate_required_env():
    missing = []
    for name, value in [
        ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
        ("CHAT_ID", CHAT_ID),
        ("MAIN_DRIVE_URL", MAIN_DRIVE_URL),
        ("OUTRO_DRIVE_URL", OUTRO_DRIVE_URL),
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

    download_drive_folder(MAIN_DRIVE_URL, MAIN_DIR, "utama (MAIN_DRIVE_URL)")
    download_drive_folder(OUTRO_DRIVE_URL, OUTRO_DIR, "outro (OUTRO_DRIVE_URL)")

    main_videos = find_videos(MAIN_DIR)
    outro_videos = find_videos(OUTRO_DIR)

    if not main_videos:
        fail_with_telegram(
            "Folder utama kosong: tidak ditemukan file video "
            "(.mp4/.mov/.mkv/.avi/.webm) setelah unduhan."
        )
    if not outro_videos:
        fail_with_telegram(
            "Folder outro kosong: tidak ditemukan file video "
            "(.mp4/.mov/.mkv/.avi/.webm) setelah unduhan."
        )

    print(
        f"[queue] {len(main_videos)} video utama, "
        f"{len(outro_videos)} video outro.",
        flush=True,
    )
    send_telegram_message(
        f"🎬 Auto-Stitcher mulai: {len(main_videos)} video utama "
        f"akan digabung dengan potongan outro 3 detik."
    )

    succeeded = []
    failed = []

    for index, main_path in enumerate(main_videos, start=1):
        outro_path = random.choice(outro_videos)
        output_path = OUTPUT_DIR / f"{main_path.stem}_stitched.mp4"
        print(
            f"[render] ({index}/{len(main_videos)}) {main_path.name} "
            f"+ outro {outro_path.name} -> {output_path.name}",
            flush=True,
        )
        try:
            info = process_one_video(
                main_path, outro_path, output_path, hook_text=HOOK_TEXT
            )
            print(
                f"[render] Selesai: outro mulai {info['start_time']:.2f}s "
                f"dari durasi {info['outro_duration']:.2f}s.",
                flush=True,
            )
            send_telegram_video(output_path, caption=output_path.name)
            succeeded.append(main_path.name)
        except Exception as exc:
            print(f"[error] Gagal memproses {main_path.name}: {exc}", flush=True)
            failed.append((main_path.name, str(exc)))

    summary_lines = [
        "✅ Auto-Stitcher selesai.",
        f"Berhasil: {len(succeeded)}/{len(main_videos)} video terkirim.",
    ]
    if succeeded:
        summary_lines.append("Terkirim: " + ", ".join(succeeded))
    if failed:
        summary_lines.append(f"Gagal: {len(failed)} video.")
        for name, reason in failed:
            first_line = reason.splitlines()[0] if reason else "error tidak diketahui"
            summary_lines.append(f"- {name}: {first_line[:200]}")
    send_telegram_message("\n".join(summary_lines))

    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
