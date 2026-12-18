import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// Ambil blok parser persis dari worker/index.js agar yang diuji
// adalah kode yang sama dengan yang akan di-deploy.
const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const source = readFileSync(join(root, "worker/index.js"), "utf8");
const start = source.indexOf("// PARSER-START");
const end = source.indexOf("// PARSER-END");
assert.ok(start >= 0 && end > start, "blok parser tidak ditemukan");
const parserCode = source.slice(start, end);
const { parseBuatkanVideo, parseCountReply } = new Function(
  `${parserCode}; return { parseBuatkanVideo, parseCountReply };`
)();

let passed = 0;
function check(name, actual, expected) {
  assert.deepEqual(actual, expected, name);
  passed += 1;
  console.log(`ok - ${name}`);
}

check("lama tanpa permintaan", parseBuatkanVideo("buatkan video 6"), {
  matched: true, count: 6, invalid: false, mainRequest: "", outroRequest: "",
});
check("lama outro spesifik", parseBuatkanVideo("buatkan video 6 outro metoo"), {
  matched: true, count: 6, invalid: false, mainRequest: "", outroRequest: "metoo",
});
check("lama outro campur", parseBuatkanVideo("buatkan 12 video outro campur"), {
  matched: true, count: 12, invalid: false, mainRequest: "", outroRequest: "campur",
});
check("utama bali", parseBuatkanVideo("buatkan video 6 utama bali"), {
  matched: true, count: 6, invalid: false, mainRequest: "bali", outroRequest: "",
});
check("utama campur", parseBuatkanVideo("buatkan video 12 utama campur"), {
  matched: true, count: 12, invalid: false, mainRequest: "campur", outroRequest: "",
});
check("outro mw5", parseBuatkanVideo("buatkan video 6 outro mw5"), {
  matched: true, count: 6, invalid: false, mainRequest: "", outroRequest: "mw5",
});
check(
  "gabungan utama campur outro metoo",
  parseBuatkanVideo("buatkan video 12 utama campur outro metoo"),
  { matched: true, count: 12, invalid: false, mainRequest: "campur", outroRequest: "metoo" }
);
check(
  "urutan terbalik outro dulu",
  parseBuatkanVideo("buatkan video 12 outro metoo utama campur"),
  { matched: true, count: 12, invalid: false, mainRequest: "campur", outroRequest: "metoo" }
);
check(
  "tanpa jumlah, permintaan tersimpan",
  parseBuatkanVideo("buatkan video utama bali outro mw5"),
  { matched: true, count: null, invalid: false, mainRequest: "bali", outroRequest: "mw5" }
);
check("titik dua", parseBuatkanVideo("buatkan video 6 utama: bali outro: mw5"), {
  matched: true, count: 6, invalid: false, mainRequest: "bali", outroRequest: "mw5",
});
check("jumlah tidak valid", parseBuatkanVideo("buatkan video 99 utama bali").invalid, true);
check("klausa dobel tidak valid", parseBuatkanVideo("buatkan video 6 utama bali utama dubai").invalid, true);
check("teks biasa tidak cocok", parseBuatkanVideo("halo muse").matched, false);
check("balasan jumlah lama", parseCountReply("6"), {
  count: 6, mainRequest: "", outroRequest: "",
});
check("balasan jumlah + gabungan", parseCountReply("12 utama campur outro metoo"), {
  count: 12, mainRequest: "campur", outroRequest: "metoo",
});
check("balasan jumlah terbalik", parseCountReply("6 outro mw5 utama bali"), {
  count: 6, mainRequest: "bali", outroRequest: "mw5",
});

console.log(`\n${passed} tes parser Worker lolos`);
