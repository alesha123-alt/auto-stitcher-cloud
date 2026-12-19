import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from stock_summary import compute_row, format_report

passed = 0


def check(name, actual, expected):
    global passed
    assert actual == expected, f"{name}: {actual!r} != {expected!r}"
    passed += 1
    print(f"ok - {name}")


topic = {
    "file_code": "INF-A",
    "thread_id": "3",
    "used_files": ["bali/a.mp4", "bali/b.mp4", "hilang.mp4"],
    "schedule_count": 6,
}
row = compute_row(topic, ["bali/a.mp4", "bali/c.mp4", "dubai/d.mp4"], ["metoo/x.mp4"] * 1 + ["y.mp4"])
check("sisa utama hanya yang belum terpakai", row["main_left"], 2)
check("total utama", row["main_total"], 3)
check("pool outro", row["outro_total"], 2)
check("hari dari jadwal", row["days"], 2 / 6)
check("jadwal bukan asumsi", row["daily_assumed"], False)

row2 = compute_row({"file_code": "RDM-A", "used_files": []}, [f"{i}.mp4" for i in range(570)], [])
check("asumsi 6 per hari", (row2["daily"], row2["daily_assumed"], row2["days"]), (6, True, 95.0))

row3 = compute_row({"thread_id": "9", "used_files": []}, None, None)
check("listing gagal", (row3["main_left"], row3["outro_total"]), (None, None))

when = datetime(2026, 12, 19, 17, 47, tzinfo=timezone(timedelta(hours=7)))
report = format_report([row, row2, row3], when)
check("judul + tanggal", report.splitlines()[0:2], ["📊 RINGKASAN STOK SEMUA AKUN", "🗓️ 19-12-2026 17.47 WIB"])
assert "🔴 INF-A: utama sisa 2/3, outro 2, cukup ±0 hari @ 6/hari" in report, report
assert "✅ RDM-A: utama sisa 570/570, outro 0, cukup ±95 hari @ 6/hari (asumsi)" in report, report
assert "⚠️ topik 9: gagal mendata folder Drive" in report, report
assert "📦 Total 2 akun: utama sisa 572, pool outro 2" in report, report
passed += 4
print("ok - format laporan lengkap")

print(f"\n{passed} tes ringkasan stok lolos")
