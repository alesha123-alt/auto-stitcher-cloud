#!/usr/bin/env python3
"""Ringkasan stok semua topik auto-stitcher.

Dipicu Worker lewat repository_dispatch `stock_summary` (perintah
/ringkasan di Telegram atau jadwal harian 05.00 WIB). Skrip ini:
  1. Mengambil daftar topik + folder + used_files dari Worker
     (endpoint /topics-state, auth MARK_USED_SECRET yang sama).
  2. Mendata isi folder utama/outro tiap topik di Google Drive
     TANPA mengunduh file (gdown skip_download, sama seperti render).
  3. Menghitung sisa utama = total video utama - yang sudah terpakai,
     perkiraan cukup berapa hari, lalu mengirim laporan ke topik
     ringkasan di Telegram.

Outro dipakai bergiliran/berulang, jadi yang dilaporkan jumlah
pool-nya, bukan sisa yang habis. Kuota Cloudflare: Worker hanya
membaca KV saat ringkasan diminta (indeks + state tiap topik);
skrip ini tidak menulis KV sama sekali.
"""

import os
import sys
from datetime import datetime, timedelta, timezone

import requests

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
DEFAULT_DAILY = 6  # asumsi video/hari bila topik tidak punya /jadwal
LOW_DAYS = 30

CHAT_ID = os.environ.get("CHAT_ID", "").strip()
THREAD_ID = os.environ.get("THREAD_ID", "").strip()
WORKER_URL = os.environ.get("WORKER_URL", "").strip().rstrip("/")
MARK_USED_SECRET = os.environ.get("MARK_USED_SECRET", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()


def now_wib():
    return datetime.now(timezone(timedelta(hours=7)))


def is_video_name(name):
    return os.path.splitext(str(name))[1].lower() in VIDEO_EXTENSIONS


def list_drive_video_ids(url):
    """Daftar rel_id video di folder Drive tanpa mengunduh file."""
    import gdown

    listing = gdown.download_folder(
        url=url,
        output="/tmp/stock-summary-listing",
        quiet=True,
        use_cookies=False,
        skip_download=True,
    )
    ids = []
    seen = set()
    for item in listing or []:
        rel_id = str(getattr(item, "path", "")).replace("\\", "/")
        if not rel_id or not is_video_name(rel_id) or rel_id in seen:
            continue
        seen.add(rel_id)
        ids.append(rel_id)
    return ids


def compute_row(topic, main_ids, outro_ids):
    """Hitung satu baris ringkasan. main_ids/outro_ids None = listing gagal."""
    used = set(topic.get("used_files") or [])
    daily = topic.get("schedule_count") or DEFAULT_DAILY
    row = {
        "label": topic.get("file_code") or f"topik {topic.get('thread_id') or 'general'}",
        "daily": daily,
        "daily_assumed": not topic.get("schedule_count"),
        "used": len(used),
        "main_total": None,
        "main_left": None,
        "outro_total": None,
        "days": None,
        "error": None,
    }
    if main_ids is not None:
        row["main_total"] = len(main_ids)
        row["main_left"] = sum(1 for rel_id in main_ids if rel_id not in used)
        row["days"] = row["main_left"] / daily if daily else None
    if outro_ids is not None:
        row["outro_total"] = len(outro_ids)
    return row


def format_report(rows, when=None):
    when = when or now_wib()
    lines = [
        "📊 RINGKASAN STOK SEMUA AKUN",
        f"🗓️ {when.strftime('%d-%m-%Y %H.%M')} WIB",
        "",
    ]
    total_left = 0
    total_outro = 0
    counted = 0
    for row in rows:
        if row["main_left"] is None and row["outro_total"] is None:
            lines.append(f"⚠️ {row['label']}: gagal mendata folder Drive")
            continue
        counted += 1
        if row["main_left"] is not None:
            total_left += row["main_left"]
        if row["outro_total"] is not None:
            total_outro += row["outro_total"]
        days = row["days"]
        if days is None:
            days_text = "cukup ? hari"
            mark = "⚠️"
        else:
            days_text = f"cukup ±{int(days)} hari"
            mark = "🔴" if days < 7 else ("⚠️" if days < LOW_DAYS else "✅")
        main_text = (
            f"utama sisa {row['main_left']}/{row['main_total']}"
            if row["main_left"] is not None
            else "utama gagal didata"
        )
        outro_text = (
            f"outro {row['outro_total']}"
            if row["outro_total"] is not None
            else "outro gagal didata"
        )
        assumed = " (asumsi)" if row["daily_assumed"] else ""
        lines.append(
            f"{mark} {row['label']}: {main_text}, {outro_text}, "
            f"{days_text} @ {row['daily']}/hari{assumed}"
        )
    lines += [
        "",
        f"📦 Total {counted} akun: utama sisa {total_left}, pool outro {total_outro}",
        f"⚠️ = stok utama di bawah {LOW_DAYS} hari, 🔴 = di bawah 7 hari.",
        "Outro dipakai bergiliran, jadi angkanya jumlah pool, bukan sisa habis.",
        "Ketik /ringkasan untuk memperbarui.",
    ]
    return "\n".join(lines)


def fetch_topics():
    response = requests.post(
        f"{WORKER_URL}/topics-state",
        headers={"Authorization": f"Bearer {MARK_USED_SECRET}"},
        json={},
        timeout=30,
    )
    response.raise_for_status()
    data = response.json()
    if not data.get("ok") or not isinstance(data.get("topics"), list):
        raise RuntimeError(f"Respons /topics-state tidak valid: {data}")
    return data["topics"]


def send_telegram(text):
    payload = {"chat_id": CHAT_ID, "text": text}
    if THREAD_ID and THREAD_ID not in ("general", "1"):
        try:
            payload["message_thread_id"] = int(THREAD_ID)
        except ValueError:
            pass
    response = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
        json=payload,
        timeout=30,
    )
    data = response.json()
    if not data.get("ok"):
        # Topik ringkasan mungkin sudah dihapus: kirim ke chat utama.
        if "message_thread_id" in payload:
            payload.pop("message_thread_id")
            response = requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                json=payload,
                timeout=30,
            )
            data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram menolak laporan: {data}")
    return data


def main():
    missing = [
        name
        for name, value in [
            ("CHAT_ID", CHAT_ID),
            ("WORKER_URL", WORKER_URL),
            ("MARK_USED_SECRET", MARK_USED_SECRET),
            ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
        ]
        if not value
    ]
    if missing:
        print(f"Env belum lengkap: {', '.join(missing)}", file=sys.stderr)
        return 1
    topics = fetch_topics()
    # Hanya topik akun (punya folder utama/outro); topik ringkasan
    # sendiri tidak punya folder dan dilewati.
    topics = [t for t in topics if t.get("main_url") or t.get("outro_url")]
    topics.sort(key=lambda t: (t.get("file_code") or "zzz", str(t.get("thread_id"))))
    rows = []
    for topic in topics:
        label = topic.get("file_code") or topic.get("thread_id")
        main_ids = outro_ids = None
        if topic.get("main_url"):
            try:
                main_ids = list_drive_video_ids(topic["main_url"])
            except Exception as exc:
                print(f"[ringkasan] listing utama {label} gagal: {exc}", flush=True)
        if topic.get("outro_url"):
            try:
                outro_ids = list_drive_video_ids(topic["outro_url"])
            except Exception as exc:
                print(f"[ringkasan] listing outro {label} gagal: {exc}", flush=True)
        rows.append(compute_row(topic, main_ids, outro_ids))
        print(f"[ringkasan] {label}: {rows[-1]}", flush=True)
    report = format_report(rows)
    print(report, flush=True)
    send_telegram(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
