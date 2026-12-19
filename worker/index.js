// Auto-Stitcher Cloud — Cloudflare Worker
// Menerima webhook Telegram:
//   - Perintah /utama dan /outro serta pesan teks berisi link folder
//     Google Drive -> simpan folder Video Utama/Outro milik topik
//     tersebut di Workers KV (binding OUTRO_STORE).
//   - Pesan "buatkan video" + jumlah valid (1-30) -> picu GitHub Actions
//     lewat repository_dispatch (stitch_batch) dengan main_url dan
//     outro_url milik topik tersebut. File video yang dikirim langsung
//     ke chat tidak diproses.
//
// Environment variables / secrets yang dibutuhkan:
//   TELEGRAM_BOT_TOKEN  token bot Telegram
//   TELEGRAM_WEBHOOK_SECRET (opsional, sangat disarankan) secret webhook:
//                       bila dipasang, hanya request Telegram dengan header
//                       X-Telegram-Bot-Api-Secret-Token yang cocok yang
//                       diterima. Pasang nilai yang sama sebagai
//                       secret_token saat memanggil setWebhook. Endpoint
//                       /mark-used tidak memakai secret ini (ia punya
//                       MARK_USED_SECRET sendiri).
//   GITHUB_OWNER        pemilik repo, mis. "alesha123-alt"
//   GITHUB_REPO         nama repo, mis. "auto-stitcher-cloud"
//   GITHUB_PAT          Personal Access Token GitHub untuk repository_dispatch
//   OUTRO_STORE         binding KV namespace state topik (JSON per key
//                       topic:<chat_id>:<thread_id|general>: main_url,
//                       outro_url, used_files, awaiting_utama, awaiting_outro, awaiting_count)
//   BOT_USERNAME        (opsional) username bot tanpa @, mis. "namabot";
//                       bila diisi, perintah berakhiran @botlain diabaikan
//   OUTRO_MIN_SECONDS   (opsional) batas bawah durasi outro bawaan
//                       global dalam detik (bawaan 3)
//   OUTRO_MAX_SECONDS   (opsional) batas atas durasi outro bawaan
//                       global dalam detik (bawaan 5). Rentang dapat
//                       ditimpa per topik lewat perintah /outrodurasi.
//   ALLOWED_CHAT_IDS    (opsional) daftar chat ID grup yang diizinkan,
//                       dipisah koma, mis. "-1005707837092". Kosong =
//                       semua grup diizinkan. Chat pribadi selalu
//                       diizinkan; /id dikecualikan agar ID grup baru
//                       bisa dilihat. Diatur di wrangler.toml [vars]
//                       atau dashboard Cloudflare (Settings > Variables).
//   MARK_USED_SECRET    secret endpoint POST /mark-used (sinkronisasi
//                       used_files dari GitHub Actions; dikirim sebagai
//                       header Authorization: Bearer <secret> atau
//                       X-Mark-Used-Secret)
//
// Endpoint HTTP:
//   GET  /          -> 200 "Auto-Stitcher Worker Active" (health check)
//   POST /          -> webhook Telegram
//   POST /webhook   -> webhook Telegram
//   POST /mark-used -> sinkronisasi used_files dari GitHub Actions

// message_thread_id hanya dikirim bila threadId ada, numerik, dan
// bukan topik General ("general"/1): Telegram menolak thread 1 sebagai
// tujuan eksplisit di sebagian grup forum.
function normalizeThreadId(threadId) {
  if (threadId === undefined || threadId === null) return null;
  const raw = String(threadId).trim();
  if (raw === "" || raw === "general") return null;
  const numeric = Number(raw);
  if (!Number.isFinite(numeric) || numeric === 1) return null;
  return numeric;
}

async function sendTelegramMessage(env, chatId, text, threadId) {
  const token = (env.TELEGRAM_BOT_TOKEN || "").trim();
  if (!token || !chatId) return null;
  const payload = { chat_id: chatId, text };
  const numericThreadId = normalizeThreadId(threadId);
  if (numericThreadId !== null) {
    payload.message_thread_id = numericThreadId;
  }
  const post = async (body) => {
    const res = await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    return res.json().catch(() => null);
  };
  try {
    const resData = await post(payload);
    if (!resData || !resData.ok) {
      console.error("Telegram API Error:", JSON.stringify(resData));
      const description = (resData && resData.description) || "";
      if (
        numericThreadId !== null &&
        description.includes("message thread not found")
      ) {
        // Topik sudah tidak ada/ditolak: kirim ulang ke chat utama
        // tanpa message_thread_id agar pesan tetap sampai.
        const retryPayload = { chat_id: chatId, text };
        const retryData = await post(retryPayload);
        if (!retryData || !retryData.ok) {
          console.error("Telegram API Error:", JSON.stringify(retryData));
        }
        return retryData;
      }
    }
    return resData;
  } catch (err) {
    console.error("Gagal mengirim pesan Telegram:", err);
    return null;
  }
}

// Perbandingan string waktu-konstan agar secret tidak bocor lewat
// perbedaan waktu respons.
function timingSafeEqual(a, b) {
  const enc = new TextEncoder();
  const ba = enc.encode(a || "");
  const bb = enc.encode(b || "");
  if (ba.length !== bb.length) return false;
  let diff = 0;
  for (let i = 0; i < ba.length; i++) diff |= ba[i] ^ bb[i];
  return diff === 0;
}

// Daftar grup yang diizinkan memakai bot (var ALLOWED_CHAT_IDS,
// dipisah koma). Kosong = semua grup diizinkan. Chat pribadi selalu
// diizinkan; perintah /id dikecualikan agar ID grup baru bisa dilihat.
function isChatAllowed(env, chat) {
  const raw = String(env.ALLOWED_CHAT_IDS || "").trim();
  if (!raw) return true;
  const type = chat && chat.type;
  if (type !== "group" && type !== "supergroup") return true;
  const allowed = raw
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
  return allowed.includes(String(chat.id));
}

// Rentang durasi outro efektif: pengaturan topik bila ada, selain
// itu bawaan global dari var OUTRO_MIN_SECONDS/OUTRO_MAX_SECONDS
// (bawaan pabrik 3-5 detik). Nilai tidak valid jatuh ke bawaan.
function outroRange(env, state) {
  const parseEnvSeconds = (value, fallback) => {
    const num = Number(String(value || "").trim().replace(",", "."));
    return Number.isFinite(num) && num > 0 ? num : fallback;
  };
  let min = parseEnvSeconds(env.OUTRO_MIN_SECONDS, 3);
  let max = parseEnvSeconds(env.OUTRO_MAX_SECONDS, 5);
  let source = "bawaan";
  if (
    state &&
    typeof state.outro_min_seconds === "number" &&
    typeof state.outro_max_seconds === "number"
  ) {
    min = state.outro_min_seconds;
    max = state.outro_max_seconds;
    source = "topik";
  }
  if (max < min) [min, max] = [max, min];
  return { min, max, source };
}

function formatSeconds(value) {
  return String(value).replace(".", ",");
}

function topicKey(chatId, threadId) {
  return `topic:${chatId}:${threadId || "general"}`;
}

function legacyTopicKey(chatId, threadId) {
  return `${chatId}:${threadId || "general"}`;
}

function extractDriveLinks(text) {
  const matches =
    (text || "").match(
      /https?:\/\/drive\.google\.com\/[^\s<>"']+|drive\.google\.com\/[^\s<>"']+/g
    ) || [];
  const links = [];
  for (const raw of matches) {
    // Buang tanda baca penutup yang mungkin menempel di akhir link,
    // lalu pastikan skema https:// ada.
    const cleaned = raw.replace(/[)\].,;]+$/, "");
    const url = cleaned.startsWith("http") ? cleaned : `https://${cleaned}`;
    if (!links.includes(url)) links.push(url);
  }
  return links;
}

const KV_MISSING_WARNING =
  "⚠️ Binding KV OUTRO_STORE belum terpasang di Cloudflare, jadi folder " +
  "aset per topik belum dapat disimpan/dibaca. Hubungi admin bot untuk " +
  "memasang binding KV-nya.";

function parseCommand(text, env) {
  const match = (text || "")
    .trim()
    .match(/^\/([a-zA-Z0-9_]+)(?:@([a-zA-Z0-9_]+))?(?=\s|$)/);
  if (!match) return null;
  const suffix = match[2] ? match[2].toLowerCase() : null;
  const botUsername = (env.BOT_USERNAME || "")
    .trim()
    .replace(/^@/, "")
    .toLowerCase();
  if (suffix && botUsername && suffix !== botUsername) {
    // Perintah ditujukan ke bot lain di grup ini; abaikan sepenuhnya.
    return { forOtherBot: true };
  }
  return { name: match[1].toLowerCase() };
}

function defaultTopicState() {
  return {
    main_url: null,
    outro_url: null,
    used_files: [],
    awaiting_utama: false,
    awaiting_outro: false,
    awaiting_count: false,
    // Permintaan utama/outro untuk batch yang sedang menunggu
    // jumlah saja (bukan setting persisten); kosong = bawaan
    // (utama berurutan, outro acak).
    awaiting_main_request: "",
    awaiting_outro_request: "",
    reminder: true,
    last_generated_date: null,
    today_count: 0,
    // Outro terakhir yang dipakai render (untuk anti-ulang outro).
    last_outro_id: null,
    last_outro_start: null,
    last_outro_duration: null,
    // Rentang durasi outro khusus topik (null = pakai bawaan global).
    outro_min_seconds: null,
    outro_max_seconds: null,
    // Produksi terjadwal harian (null = nonaktif).
    schedule_time: null,
    schedule_count: 0,
    schedule_last_run_date: null,
    // Batas waktu render berjalan (epoch ms); 0 = tidak ada render.
    rendering_until: 0,
    // Kode akun untuk nama file hasil render, mis. "INF-A"
    // (null = nama file bawaan). Diatur per topik dengan /kode.
    file_code: null,
  };
}

function parseTopicState(raw) {
  const state = defaultTopicState();
  if (!raw) return state;
  if (typeof raw === "string" && raw.trim().startsWith("{")) {
    try {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object") {
        if (typeof parsed.main_url === "string") state.main_url = parsed.main_url;
        if (typeof parsed.outro_url === "string") state.outro_url = parsed.outro_url;
        if (Array.isArray(parsed.used_files)) state.used_files = parsed.used_files;
        state.awaiting_utama = parsed.awaiting_utama === true;
        state.awaiting_outro = parsed.awaiting_outro === true;
        // Migrasi state lama: awaiting_field "main_url"/"outro_url".
        if (parsed.awaiting_field === "main_url") state.awaiting_utama = true;
        if (parsed.awaiting_field === "outro_url") state.awaiting_outro = true;
        state.awaiting_count = parsed.awaiting_count === true;
        if (typeof parsed.awaiting_main_request === "string") {
          state.awaiting_main_request = parsed.awaiting_main_request.slice(0, 120);
        }
        if (typeof parsed.awaiting_outro_request === "string") {
          state.awaiting_outro_request = parsed.awaiting_outro_request.slice(0, 120);
        }
        state.reminder = parsed.reminder !== false;
        if (typeof parsed.last_generated_date === "string") {
          state.last_generated_date = parsed.last_generated_date;
        }
        if (Number.isInteger(parsed.today_count) && parsed.today_count >= 0) {
          state.today_count = parsed.today_count;
        }
        if (typeof parsed.last_outro_id === "string") {
          state.last_outro_id = parsed.last_outro_id;
        }
        if (
          typeof parsed.last_outro_start === "number" &&
          Number.isFinite(parsed.last_outro_start)
        ) {
          state.last_outro_start = parsed.last_outro_start;
        }
        if (
          typeof parsed.last_outro_duration === "number" &&
          Number.isFinite(parsed.last_outro_duration) &&
          parsed.last_outro_duration > 0
        ) {
          state.last_outro_duration = parsed.last_outro_duration;
        }
        if (
          typeof parsed.outro_min_seconds === "number" &&
          Number.isFinite(parsed.outro_min_seconds) &&
          parsed.outro_min_seconds > 0
        ) {
          state.outro_min_seconds = parsed.outro_min_seconds;
        }
        if (
          typeof parsed.outro_max_seconds === "number" &&
          Number.isFinite(parsed.outro_max_seconds) &&
          parsed.outro_max_seconds > 0
        ) {
          state.outro_max_seconds = parsed.outro_max_seconds;
        }
        if (
          typeof parsed.rendering_until === "number" &&
          Number.isFinite(parsed.rendering_until) &&
          parsed.rendering_until > 0
        ) {
          state.rendering_until = parsed.rendering_until;
        }
        if (
          typeof parsed.schedule_time === "string" &&
          /^\d{2}:\d{2}$/.test(parsed.schedule_time)
        ) {
          state.schedule_time = parsed.schedule_time;
        }
        if (
          Number.isInteger(parsed.schedule_count) &&
          parsed.schedule_count >= 1 &&
          parsed.schedule_count <= 30
        ) {
          state.schedule_count = parsed.schedule_count;
        }
        if (typeof parsed.schedule_last_run_date === "string") {
          state.schedule_last_run_date = parsed.schedule_last_run_date;
        }
        if (
          typeof parsed.file_code === "string" &&
          /^[A-Za-z0-9][A-Za-z0-9-]{0,19}$/.test(parsed.file_code)
        ) {
          state.file_code = parsed.file_code.toUpperCase();
        }
        return state;
      }
    } catch (err) {
      console.error("Gagal parse state topik:", err);
    }
  }
  // Format lama: nilai KV berupa string URL outro polos.
  if (typeof raw === "string" && raw.includes("drive.google.com")) {
    state.outro_url = raw;
  }
  return state;
}

// Indeks daftar key topik. Cron terjadwal membaca indeks ini
// (1 read) alih-alih KV list setiap 5 menit: jatah list gratis
// hanya 1.000/hari se-akun, sedangkan read 100.000/hari.
const TOPIC_INDEX_KEY = "meta:topic_index";

async function readTopicIndex(env) {
  try {
    const raw = await env.OUTRO_STORE.get(TOPIC_INDEX_KEY);
    const parsed = raw ? JSON.parse(raw) : null;
    return Array.isArray(parsed)
      ? parsed.filter((k) => typeof k === "string" && k.startsWith("topic:"))
      : null;
  } catch (err) {
    console.error("Gagal membaca indeks topik:", err);
    return null;
  }
}

async function writeTopicState(env, key, state) {
  await env.OUTRO_STORE.put(key, JSON.stringify(state));
  // Pastikan key tercatat di indeks (tulis hanya bila topik baru).
  try {
    const index = await readTopicIndex(env);
    if (index && !index.includes(key)) {
      index.push(key);
      await env.OUTRO_STORE.put(TOPIC_INDEX_KEY, JSON.stringify(index));
    }
  } catch (err) {
    console.error("Gagal memperbarui indeks topik:", err);
  }
}

async function listTopicKeys(env) {
  const index = await readTopicIndex(env);
  if (index) return index;
  // Bootstrap sekali: indeks belum ada, ambil lewat list lalu simpan.
  const keys = [];
  let cursor;
  do {
    const page = await env.OUTRO_STORE.list({
      prefix: "topic:",
      ...(cursor ? { cursor } : {}),
    });
    for (const entry of page.keys || []) keys.push(entry.name);
    cursor = page.list_complete ? undefined : page.cursor;
  } while (cursor);
  try {
    await env.OUTRO_STORE.put(TOPIC_INDEX_KEY, JSON.stringify(keys));
  } catch (err) {
    console.error("Gagal menyimpan indeks topik:", err);
  }
  return keys;
}

async function readTopicState(env, chatId, threadId) {
  if (!env.OUTRO_STORE) return defaultTopicState();
  const key = topicKey(chatId, threadId);
  try {
    const raw = await env.OUTRO_STORE.get(key);
    if (raw) return parseTopicState(raw);
    // Migrasi format lama: key tanpa awalan "topic:" berisi URL outro polos.
    const legacyRaw = await env.OUTRO_STORE.get(legacyTopicKey(chatId, threadId));
    if (legacyRaw) {
      const state = parseTopicState(legacyRaw);
      await writeTopicState(env, key, state);
      await env.OUTRO_STORE.delete(legacyTopicKey(chatId, threadId));
      return state;
    }
    return defaultTopicState();
  } catch (err) {
    console.error("Gagal membaca OUTRO_STORE:", err);
    return defaultTopicState();
  }
}

function getTodayWIB() {
  return new Date(Date.now() + 7 * 3600 * 1000).toISOString().slice(0, 10);
}

function getHourWIB() {
  return new Date(Date.now() + 7 * 3600 * 1000).getUTCHours();
}

function getMinutesWIB() {
  const now = new Date(Date.now() + 7 * 3600 * 1000);
  return now.getUTCHours() * 60 + now.getUTCMinutes();
}

// "5:00"/"05:00" -> "05:00"; tidak valid -> null.
function parseScheduleTime(text) {
  const match = String(text || "").trim().match(/^(\d{1,2})[:.](\d{2})$/);
  if (!match) return null;
  const hour = Number(match[1]);
  const minute = Number(match[2]);
  if (hour > 23 || minute > 59) return null;
  return `${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}`;
}

function scheduleDue(state) {
  if (!state.schedule_time || !state.schedule_count) return false;
  if (state.schedule_last_run_date === getTodayWIB()) return false;
  const [hour, minute] = state.schedule_time.split(":").map(Number);
  return getMinutesWIB() >= hour * 60 + minute;
}

const COUNT_PROMPT =
  "🎬 Mau dibuatkan berapa video untuk topik ini?\n" +
  "Balas pesan ini dengan angka (misal: 6). Proses tidak akan berjalan " +
  "sebelum Anda memasukkan jumlah video.";

const COUNT_WARNING =
  "⚠️ Jumlah video belum valid. Balas dengan angka antara 1 sampai 30 " +
  "(contoh: 6), atau ketik /batal untuk membatalkan.";

function nextStepAfterMain(state) {
  return state.outro_url
    ? "✅ Folder lengkap! Ketik *buatkan video* untuk mulai memproduksi video."
    : "🎬 Selanjutnya, kirim perintah /outro untuk menyetel folder Google Drive video akhir (outro).";
}

function nextStepAfterOutro(state) {
  return state.main_url
    ? "✅ Folder lengkap! Ketik *buatkan video* untuk mulai memproduksi video."
    : "📂 Selanjutnya, kirim perintah /utama untuk menyetel folder Google Drive video utama.";
}

function parseVideoCount(text) {
  const match = (text || "").trim().match(/^(\d{1,3})(?:\s*video)?$/i);
  if (!match) return null;
  const count = Number.parseInt(match[1], 10);
  return count >= 1 && count <= 30 ? count : null;
}

// PARSER-START: permintaan utama/outro per batch (diuji di tests/).
// Klausa "utama <nama>" dan "outro <nama>" boleh muncul dalam
// urutan mana pun, masing-masing paling banyak sekali, dengan
// titik dua opsional. Nilai boleh mengandung spasi (dinormalisasi
// di Python), tetapi tidak boleh mengandung kata kunci klausa lain.
function parseRequestClauses(rest) {
  const text = String(rest || "").trim();
  if (!text) return { mainRequest: "", outroRequest: "", invalid: false };
  const clausePattern = /(?:^|\s)(utama|outro)(?::|\s+)\s*/gi;
  const clauses = [];
  let match;
  while ((match = clausePattern.exec(text)) !== null) {
    clauses.push({
      kind: match[1].toLowerCase(),
      valueStart: clausePattern.lastIndex,
      clauseStart: match.index,
    });
  }
  if (clauses.length === 0 || clauses[0].clauseStart !== 0) {
    return { mainRequest: "", outroRequest: "", invalid: true };
  }
  const requests = { utama: "", outro: "" };
  for (let i = 0; i < clauses.length; i += 1) {
    const end =
      i + 1 < clauses.length ? clauses[i + 1].clauseStart : text.length;
    const value = text.slice(clauses[i].valueStart, end).trim();
    if (!value || requests[clauses[i].kind]) {
      return { mainRequest: "", outroRequest: "", invalid: true };
    }
    requests[clauses[i].kind] = value.slice(0, 120);
  }
  return {
    mainRequest: requests.utama,
    outroRequest: requests.outro,
    invalid: false,
  };
}

function parseBuatkanVideo(text) {
  const trimmed = (text || "").trim();
  // Permintaan utama/outro opsional per batch, mis.
  // "buatkan video 6 utama bali", "buatkan video 12 utama campur
  // outro metoo", atau urutan terbalik "outro metoo utama campur".
  // Tanpa permintaan: utama berurutan, outro acak (perilaku lama).
  const match =
    trimmed.match(/^buatkan\s+video(?:\s+(\d{1,3}))?(?:\s+(.+?))?\s*$/i) ||
    trimmed.match(/^buatkan\s+(\d{1,3})\s+video(?:\s+(.+?))?\s*$/i);
  if (!match) {
    return {
      matched: false,
      count: null,
      invalid: false,
      mainRequest: "",
      outroRequest: "",
    };
  }
  const clauses = parseRequestClauses(match[2] || "");
  if (clauses.invalid) {
    return {
      matched: true,
      count: null,
      invalid: true,
      mainRequest: "",
      outroRequest: "",
    };
  }
  const { mainRequest, outroRequest } = clauses;
  if (!match[1]) {
    return { matched: true, count: null, invalid: false, mainRequest, outroRequest };
  }
  const count = Number.parseInt(match[1], 10);
  return count >= 1 && count <= 30
    ? { matched: true, count, invalid: false, mainRequest, outroRequest }
    : { matched: true, count: null, invalid: true, mainRequest, outroRequest };
}

function parseCountReply(text) {
  const match = (text || "")
    .trim()
    .match(/^(\d{1,3})(?:\s*video)?(?:\s+(.+?))?\s*$/i);
  if (!match) return null;
  const count = Number.parseInt(match[1], 10);
  if (count < 1 || count > 30) return null;
  const clauses = parseRequestClauses(match[2] || "");
  if (clauses.invalid) return null;
  return {
    count,
    mainRequest: clauses.mainRequest,
    outroRequest: clauses.outroRequest,
  };
}
// PARSER-END

function recordProduction(state, count) {
  const today = getTodayWIB();
  if (state.last_generated_date === today) {
    state.today_count += count;
  } else {
    state.last_generated_date = today;
    state.today_count = count;
  }
}

// Nilai env dari dashboard/secret kadang membawa spasi atau newline
// tersembunyi (hasil copy-paste); trim agar URL dan header
// Authorization tidak gagal karenanya.
function githubConfig(env) {
  return {
    owner: (env.GITHUB_OWNER || "").trim(),
    repo: (env.GITHUB_REPO || "").trim(),
    pat: (env.GITHUB_PAT || "").trim(),
  };
}

async function dispatchRenderBatch(env, clientPayload) {
  const { owner, repo, pat } = githubConfig(env);
  try {
    const response = await fetch(
      `https://api.github.com/repos/${owner}/${repo}/dispatches`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${pat}`,
          Accept: "application/vnd.github+json",
          "User-Agent": "Telegram-Auto-Stitcher-Worker",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          event_type: "stitch_batch",
          client_payload: clientPayload,
        }),
      }
    );
    const ok = response.status >= 200 && response.status < 300;
    return {
      ok,
      status: response.status,
      detail: ok ? "" : await response.text().catch(() => ""),
    };
  } catch (err) {
    console.error("GitHub dispatch error:", err);
    return { ok: false, status: 0, detail: String(err) };
  }
}

// Dispatch satu batch render untuk sebuah topik. Dipakai jalur
// manual ("buatkan video") dan produksi terjadwal. Mengembalikan
// { status: "dispatched" | "busy" | "config" | "failed", detail }.
// State ditulis ulang di sini (produksi tercatat + kunci render);
// kegagalan dispatch mengembalikan catatan produksi seperti semula.
async function dispatchTopicBatch(
  env,
  { chatId, threadId, key, state, count, mainRequest = "", outroRequest = "" }
) {
  if (state.rendering_until > Date.now()) {
    return { status: "busy" };
  }
  const gh = githubConfig(env);
  if (!gh.owner || !gh.repo || !gh.pat) {
    return { status: "config" };
  }
  const previous = {
    last_generated_date: state.last_generated_date,
    today_count: state.today_count,
    rendering_until: state.rendering_until,
  };
  recordProduction(state, count);
  state.awaiting_count = false;
  state.awaiting_main_request = "";
  state.awaiting_outro_request = "";
  state.awaiting_utama = false;
  state.awaiting_outro = false;
  // Kunci render 25 menit (di atas timeout job 20 menit);
  // dibersihkan Python lewat /mark-used batch_done.
  state.rendering_until = Date.now() + 25 * 60 * 1000;
  await writeTopicState(env, key, state);
  const range = outroRange(env, state);
  // GitHub repository_dispatch membatasi client_payload maksimal
  // 10 properti tingkat atas dan total ukuran kiriman (HTTP 422
  // bila lebih), jadi field kecil dikelompokkan dalam satu objek
  // "meta" (total 7 properti) dan daftar used_files TIDAK ikut
  // dikirim — Python mengambilnya dari endpoint /used-files,
  // karena daftar itu tumbuh tanpa batas seiring produksi.
  const result = await dispatchRenderBatch(env, {
    chat_id: String(chatId),
    thread_id: threadId ? String(threadId) : "",
    topic_key: key,
    count: String(count),
    main_url: state.main_url || "",
    outro_url: state.outro_url || "",
    meta: {
      last_outro_id: state.last_outro_id || "",
      last_outro_start:
        state.last_outro_start === null || state.last_outro_start === undefined
          ? ""
          : String(state.last_outro_start),
      last_outro_duration:
        state.last_outro_duration === null ||
        state.last_outro_duration === undefined
          ? ""
          : String(state.last_outro_duration),
      outro_min_seconds: String(range.min),
      outro_max_seconds: String(range.max),
      // Waktu perintah diterima; Python memakainya untuk melaporkan
      // durasi proses total di ringkasan akhir.
      requested_at: String(Date.now()),
      // Kode akun topik ini untuk awalan nama file hasil render
      // (mis. INF-A_20261213_210500_01.mp4); kosong = nama bawaan.
      file_code: state.file_code || "",
      // Permintaan utama batch ini saja (nama grup/pendek tema
      // atau "campur"); kosong = berurutan seperti sebelumnya.
      main_request: String(mainRequest || "").slice(0, 120),
      // Permintaan outro batch ini saja (nama grup/pendek produk
      // atau "campur"); kosong = acak dari seluruh folder outro.
      outro_request: String(outroRequest || "").slice(0, 120),
    },
  });
  if (!result.ok) {
    console.error(
      `GitHub dispatch gagal: HTTP ${result.status} ${result.detail}`
    );
    state.last_generated_date = previous.last_generated_date;
    state.today_count = previous.today_count;
    state.rendering_until = previous.rendering_until;
    await writeTopicState(env, key, state);
    return { status: "failed", httpStatus: result.status, detail: result.detail };
  }
  return { status: "dispatched" };
}

// ---------------------------------------------------------------------------
// Ringkasan stok semua topik/akun (topik RINGKASAN STOK)
// Hemat kuota: KV hanya dibaca saat ringkasan diminta (indeks +
// state tiap topik) dan ditulis hanya saat topik ringkasan dibuat
// (sekali) + penanda tanggal ringkasan harian (1x/hari). Pendataan
// folder Drive dilakukan GitHub Actions (stock_summary), bukan
// Worker, dan tidak memicu render/generate apa pun.
// ---------------------------------------------------------------------------
const SUMMARY_TOPIC_KEY = "meta:summary_topic";
const SUMMARY_LAST_KEY = "meta:summary_last_date";

async function readSummaryTopic(env) {
  if (!env.OUTRO_STORE) return null;
  try {
    const raw = await env.OUTRO_STORE.get(SUMMARY_TOPIC_KEY);
    const parsed = raw ? JSON.parse(raw) : null;
    if (parsed && parsed.chat_id && parsed.thread_id) return parsed;
  } catch (err) {
    console.error("Gagal membaca topik ringkasan:", err);
  }
  return null;
}

async function dispatchStockSummary(env, chatId, threadId) {
  const gh = githubConfig(env);
  if (!gh.owner || !gh.repo || !gh.pat) return { status: "config" };
  try {
    const response = await fetch(
      `https://api.github.com/repos/${gh.owner}/${gh.repo}/dispatches`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${gh.pat}`,
          Accept: "application/vnd.github+json",
          "User-Agent": "Telegram-Auto-Stitcher-Worker",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          event_type: "stock_summary",
          client_payload: {
            chat_id: String(chatId),
            thread_id: threadId ? String(threadId) : "",
            requested_at: String(Date.now()),
          },
        }),
      }
    );
    const ok = response.status >= 200 && response.status < 300;
    return {
      status: ok ? "dispatched" : "failed",
      httpStatus: response.status,
      detail: ok ? "" : await response.text().catch(() => ""),
    };
  } catch (err) {
    console.error("Dispatch ringkasan gagal:", err);
    return { status: "failed", httpStatus: 0, detail: String(err) };
  }
}

// Minta ringkasan: laporan dikirim ke topik ringkasan bila sudah
// dibuat, selain itu ke topik tempat perintah diketik.
async function requestStockSummary(env, chatId, threadId) {
  const summaryTopic = await readSummaryTopic(env);
  const targetChat = summaryTopic ? summaryTopic.chat_id : chatId;
  const targetThread = summaryTopic ? summaryTopic.thread_id : threadId;
  const outcome = await dispatchStockSummary(env, targetChat, targetThread);
  if (outcome.status === "dispatched") {
    await sendTelegramMessage(
      env,
      chatId,
      "📊 Ringkasan stok sedang dihitung (mendata folder semua akun)..." +
        (summaryTopic && String(targetThread) !== String(threadId || "")
          ? " Hasilnya dikirim ke topik RINGKASAN STOK."
          : ""),
      threadId
    );
  } else if (outcome.status === "config") {
    await sendTelegramMessage(
      env,
      chatId,
      "❌ Ringkasan gagal: konfigurasi Worker belum lengkap (GITHUB_OWNER/GITHUB_REPO/GITHUB_PAT). Hubungi admin bot.",
      threadId
    );
  } else {
    await sendTelegramMessage(
      env,
      chatId,
      `❌ Ringkasan gagal dipicu (HTTP ${outcome.httpStatus}). Coba lagi sebentar lagi.`,
      threadId
    );
  }
  return outcome;
}

// Buat topik RINGKASAN STOK di grup ini lewat Bot API. Bot harus
// admin dengan izin mengelola topik; bila ditolak Telegram,
// swwer membuat topik manual lalu mengetik /daftarringkasan di sana.
async function createSummaryTopic(env, chatId, threadId) {
  const existing = await readSummaryTopic(env);
  if (existing) {
    await sendTelegramMessage(
      env,
      chatId,
      "ℹ️ Topik RINGKASAN STOK sudah ada. Ketik /ringkasan untuk memperbarui laporannya.",
      threadId
    );
    return;
  }
  const token = (env.TELEGRAM_BOT_TOKEN || "").trim();
  let data = null;
  try {
    const response = await fetch(
      `https://api.telegram.org/bot${token}/createForumTopic`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ chat_id: chatId, name: "RINGKASAN STOK" }),
      }
    );
    data = await response.json().catch(() => null);
  } catch (err) {
    console.error("createForumTopic gagal:", err);
  }
  if (!data || !data.ok || !data.result || !data.result.message_thread_id) {
    await sendTelegramMessage(
      env,
      chatId,
      [
        "⚠️ Bot belum bisa membuat topik sendiri (perlu jadi admin dengan izin mengelola topik).",
        "Cara manual: buat topik baru bernama RINGKASAN STOK, lalu di dalam topik itu ketik:",
        "/daftarringkasan",
      ].join("\n"),
      threadId
    );
    return;
  }
  const newThreadId = String(data.result.message_thread_id);
  await env.OUTRO_STORE.put(
    SUMMARY_TOPIC_KEY,
    JSON.stringify({ chat_id: String(chatId), thread_id: newThreadId })
  );
  await sendTelegramMessage(
    env,
    chatId,
    [
      "📊 Topik RINGKASAN STOK dibuat.",
      "Di sini muncul total sisa stok utama + outro semua akun.",
      "Ketik /ringkasan kapan pun untuk memperbarui; ringkasan juga dikirim otomatis tiap 05.00 WIB.",
    ].join("\n"),
    newThreadId
  );
  await requestStockSummary(env, chatId, newThreadId);
}

const USAGE_TEXT = [
  "🎬 Auto-Stitcher Cloud",
  "",
  "Setiap topik punya folder Video Utama dan folder Video Akhir (outro) sendiri:",
  "",
  "1️⃣ Atur folder topik ini dengan salah satu cara:",
  "    • Ketik /utama lalu kirim link folder Video Utama, dan /outro",
  "      lalu kirim link folder Video Akhir (alur tanya-jawab 2 langkah).",
  "    • Cara langsung: /utama <link> atau /outro <link>.",
  "    • Kirim 2 link Drive sekaligus dalam satu pesan",
  "      (link ke-1 = Video Utama, link ke-2 = Outro).",
  "    Ketik /cekfolder untuk melihat folder tersimpan dan /stok untuk",
  "    ringkasan status stok topik ini.",
  "",
  "2️⃣ Ketik 'buatkan video' lalu balas dengan jumlah video (1-30)",
  "    untuk mulai produksi dari folder topik ini.",
  "    Utama/outro bisa diminta per batch: 'buatkan video 6 utama bali'",
  "    hanya tema bali, 'buatkan video 12 utama campur outro metoo'",
  "    utama bergiliran antar-tema dan outro bergiliran semua produk",
  "    metoo. Nama pendek cukup: 'outro mw5' = subfolder metoo-mw5.",
  "    Tanpa permintaan: utama berurutan, outro acak.",
  "    Video diproses bersih tanpa teks tambahan. Selama render,",
  "    pesan status progres akan diperbarui langsung di topik ini.",
  "",
  "Catatan: file video yang dikirim langsung ke chat tidak diproses;",
  "klip outro sebaiknya berdurasi lebih dari 3 detik, dan folder Drive",
  "dibagikan dengan akses 'siapa saja yang memiliki link'.",
  "Hasil render (video utama + outro acak 3-5 detik) dikirim balik ke topik ini.",
  "Rentang durasi outro dapat diatur per topik dengan /outrodurasi.",
  "",
  "Perintah (boleh berakhiran @username_bot di grup):",
  "/start — panduan ini",
  "/utama — atur folder Video Utama (lalu kirim linknya)",
  "/outro — atur folder Video Akhir/Outro (lalu kirim linknya)",
  "/cekfolder — lihat folder Video Utama & Outro tersimpan",
  "/stok — ringkasan status stok topik ini",
  "/resetstok — reset stok terpakai topik ini",
  "/reminder — nyala/matikan pengingat produksi 05.00, 12.00, 19.00 WIB",
  "/outrodurasi — atur rentang durasi outro topik ini, mis. /outrodurasi 3 5",
  "/jadwal — produksi terjadwal harian, mis. /jadwal 05:00 6",
  "/kode — kode akun untuk nama file hasil, mis. /kode INF-A",
  "/ringkasan — total sisa stok utama+outro semua akun (topik RINGKASAN STOK)",
  "/buattopikringkasan — buat topik RINGKASAN STOK di grup ini (sekali saja)",
  "/batal — batalkan proses yang sedang menunggu input",
  "/id — tampilkan chat ID dan thread ID chat ini",
].join("\n");

// Daftar perintah menu Telegram (tombol "/" di chat). Worker
// memasangnya sendiri lewat setMyCommands saat versi berubah,
// jadi menu selalu sinkron tanpa perlu BotFather.
const COMMANDS_VERSION = "2026-12-19-ringkasan";
const BOT_COMMANDS = [
  { command: "start", description: "Panduan penggunaan bot" },
  { command: "utama", description: "Atur folder Video Utama topik ini" },
  { command: "outro", description: "Atur folder Video Akhir (Outro) topik ini" },
  { command: "cekfolder", description: "Lihat folder tersimpan topik ini" },
  { command: "stok", description: "Ringkasan status stok topik ini" },
  { command: "resetstok", description: "Reset stok terpakai topik ini" },
  { command: "reminder", description: "Nyala/matikan pengingat produksi harian" },
  { command: "outrodurasi", description: "Atur rentang durasi outro topik ini" },
  { command: "jadwal", description: "Produksi terjadwal harian topik ini" },
  { command: "kode", description: "Kode akun untuk nama file hasil topik ini" },
  { command: "ringkasan", description: "Total sisa stok semua akun" },
  { command: "buattopikringkasan", description: "Buat topik RINGKASAN STOK (sekali)" },
  { command: "batal", description: "Batalkan proses yang sedang menunggu" },
  { command: "id", description: "Lihat ID chat dan topik ini" },
  { command: "help", description: "Panduan penggunaan bot" },
];

async function ensureBotCommands(env) {
  if (!env.OUTRO_STORE || !env.TELEGRAM_BOT_TOKEN) return;
  try {
    const current = await env.OUTRO_STORE.get("meta:commands_version");
    if (current === COMMANDS_VERSION) return;
    const response = await fetch(
      `https://api.telegram.org/bot${(env.TELEGRAM_BOT_TOKEN || "").trim()}/setMyCommands`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ commands: BOT_COMMANDS }),
      }
    );
    const data = await response.json().catch(() => ({}));
    if (data && data.ok) {
      await env.OUTRO_STORE.put("meta:commands_version", COMMANDS_VERSION);
      console.log("Menu perintah Telegram diperbarui:", COMMANDS_VERSION);
    } else {
      console.error("setMyCommands gagal:", JSON.stringify(data));
    }
  } catch (err) {
    // Menu gagal dipasang tidak boleh mengganggu pemrosesan update.
    console.error("ensureBotCommands error:", err);
  }
}

async function handleTelegramUpdate(request, env) {
    let chatId = null;
    let threadId = null;

    try {
      const update = await request.json();
      // Teks dibaca dari message maupun edited_message.
      const msg =
        update.message || update.edited_message || update.channel_post;

      // Update tanpa pesan (mis. callback, reaksi) diabaikan dengan 200
      // agar Telegram tidak mengulang pengiriman webhook.
      if (!msg || !msg.chat) {
        return new Response("OK", { status: 200 });
      }

      // Pastikan menu perintah Telegram sinkron (sekali per versi).
      await ensureBotCommands(env);

      chatId = String(msg.chat.id);
      threadId =
        msg.message_thread_id !== undefined && msg.message_thread_id !== null
          ? String(msg.message_thread_id)
          : null;
      const key = topicKey(chatId, threadId);

      const text = msg.text || "";
      const command = parseCommand(text, env);
      if (command && command.forOtherBot) {
        return new Response("OK", { status: 200 });
      }

      // Grup di luar daftar izin diabaikan diam-diam (kecuali /id).
      if (
        !(command && command.name === "id") &&
        !isChatAllowed(env, msg.chat)
      ) {
        return new Response("OK", { status: 200 });
      }

      if (command) {
        const name = command.name;

        // Perintah apa pun membatalkan penantian jumlah video terlebih
        // dahulu, lalu perintah itu sendiri dijalankan.
        if (name !== "batal" && env.OUTRO_STORE) {
          const pendingState = await readTopicState(env, chatId, threadId);
          if (pendingState.awaiting_count) {
            pendingState.awaiting_count = false;
            pendingState.awaiting_main_request = "";
            pendingState.awaiting_outro_request = "";
            await writeTopicState(env, key, pendingState);
          }
        }

        if (name === "start" || name === "help") {
          await sendTelegramMessage(env, chatId, USAGE_TEXT, threadId);
          return new Response("OK", { status: 200 });
        }

        if (name === "id") {
          await sendTelegramMessage(
            env,
            chatId,
            [
              "🆔 Identitas chat ini",
              `Chat ID: ${chatId}`,
              `Thread/Topik ID: ${threadId || "general (tanpa topik)"}`,
              `Topic key: ${key}`,
              ...(msg.chat.type ? [`Tipe chat: ${msg.chat.type}`] : []),
              ...(msg.from && msg.from.id ? [`User ID: ${msg.from.id}`] : []),
            ].join("\n"),
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        if (name === "utama" || name === "outro") {
          if (!env.OUTRO_STORE) {
            await sendTelegramMessage(env, chatId, KV_MISSING_WARNING, threadId);
            return new Response("OK", { status: 200 });
          }
          const field = name === "utama" ? "main_url" : "outro_url";
          const urls = extractDriveLinks(text);
          const state = await readTopicState(env, chatId, threadId);

          if (urls.length >= 2) {
            state.main_url = urls[0];
            state.outro_url = urls[1];
            state.used_files = [];
            state.awaiting_utama = false;
            state.awaiting_outro = false;
            state.awaiting_count = false;
            await writeTopicState(env, key, state);
            await sendTelegramMessage(
              env,
              chatId,
              [
                "✅ Folder Video Utama dan Folder Video Akhir (Outro) berhasil disimpan.",
                `📂 Video Utama: ${state.main_url}`,
                `🎬 Video Akhir (Outro): ${state.outro_url}`,
                "📦 Stok direset (used_files dikosongkan).",
                nextStepAfterOutro(state),
              ].join("\n"),
              threadId
            );
            return new Response("OK", { status: 200 });
          }

          if (urls.length === 1) {
            state[field] = urls[0];
            if (field === "main_url") state.used_files = [];
            state.awaiting_utama = false;
            state.awaiting_outro = false;
            state.awaiting_count = false;
            await writeTopicState(env, key, state);
            await sendTelegramMessage(
              env,
              chatId,
              field === "main_url"
                ? [
                    "✅ Folder Video Utama berhasil disimpan dan stok direset.",
                    `📂 Video Utama: ${state.main_url}`,
                    "📦 Stok terpakai: 0 (used_files dikosongkan).",
                    nextStepAfterMain(state),
                  ].join("\n")
                : [
                    "✅ Folder Video Akhir (Outro) berhasil disimpan.",
                    `🎬 Video Akhir (Outro): ${state.outro_url}`,
                    nextStepAfterOutro(state),
                  ].join("\n"),
              threadId
            );
            return new Response("OK", { status: 200 });
          }

          // Tanpa URL (mis. diklik dari menu grup): mulai alur 2 langkah.
          state.awaiting_utama = field === "main_url";
          state.awaiting_outro = field === "outro_url";
          state.awaiting_count = false;
          await writeTopicState(env, key, state);
          await sendTelegramMessage(
            env,
            chatId,
            field === "main_url"
              ? "📂 Silakan kirim/tempel link folder Google Drive untuk VIDEO UTAMA di topik ini:"
              : "🎬 Silakan kirim/tempel link folder Google Drive untuk VIDEO AKHIR (OUTRO) di topik ini:",
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        if (name === "cekfolder") {
          if (!env.OUTRO_STORE) {
            await sendTelegramMessage(env, chatId, KV_MISSING_WARNING, threadId);
            return new Response("OK", { status: 200 });
          }
          const state = await readTopicState(env, chatId, threadId);
          await sendTelegramMessage(
            env,
            chatId,
            [
              "📁 Status folder topik ini",
              `📂 Video Utama: ${state.main_url || "(belum diatur)"}`,
              `🎬 Video Akhir (Outro): ${state.outro_url || "(belum diatur)"}`,
              `📦 Stok terpakai: ${state.used_files.length} file`,
              `🗓️ Produksi terakhir: ${state.last_generated_date || "(belum pernah)"}`,
              `⏰ Pengingat harian: ${state.reminder === false ? "OFF" : "ON"}`,
              `🎞️ Durasi outro: acak ${formatSeconds(outroRange(env, state).min)}–${formatSeconds(outroRange(env, state).max)} detik (${outroRange(env, state).source === "topik" ? "pengaturan topik" : "bawaan"}; atur dengan /outrodurasi)`,
              state.schedule_time
                ? `⏰ Produksi terjadwal: ${state.schedule_count} video tiap ${state.schedule_time.replace(":", ".")} WIB (atur dengan /jadwal)`
                : "⏰ Produksi terjadwal: nonaktif (aktifkan dengan /jadwal 05:00 6)",
              state.file_code
                ? `🏷️ Kode nama file: ${state.file_code} (hasil bernama ${state.file_code}_tanggal_jam_nomor.mp4)`
                : "🏷️ Kode nama file: belum diatur (atur dengan /kode INF-A)",
              ...(state.rendering_until > Date.now()
                ? ["🎬 Render sedang berjalan untuk topik ini."]
                : []),
              ...(state.awaiting_utama || state.awaiting_outro
                ? [
                    `⏳ Menunggu link ${state.awaiting_utama ? "Video Utama" : "Video Akhir (Outro)"} — kirim link folder Drive berikutnya.`,
                  ]
                : []),
              "",
              "Ketik /utama atau /outro untuk mengatur folder, atau ketik buatkan video untuk mulai produksi.",
            ].join("\n"),
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        if (name === "stok") {
          if (!env.OUTRO_STORE) {
            await sendTelegramMessage(env, chatId, KV_MISSING_WARNING, threadId);
            return new Response("OK", { status: 200 });
          }
          const state = await readTopicState(env, chatId, threadId);
          await sendTelegramMessage(
            env,
            chatId,
            [
              "📦 Status stok topik ini",
              `📂 Folder Video Utama: ${state.main_url || "belum diatur (ketik /utama)"}`,
              `📦 Stok terpakai: ${state.used_files.length} file`,
              `🎬 Folder Video Akhir (Outro): ${state.outro_url || "belum diatur (ketik /outro)"}`,
              "🎞️ Jumlah klip outro: dihitung dan dilaporkan pada pesan progres saat render berjalan.",
              state.main_url && state.outro_url
                ? "✅ Folder lengkap! Ketik *buatkan video* untuk mulai memproduksi video."
                : "⚠️ Lengkapi folder Video Utama (/utama) dan Outro (/outro) terlebih dahulu.",
            ].join("\n"),
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        if (name === "ringkasan") {
          if (!env.OUTRO_STORE) {
            await sendTelegramMessage(env, chatId, KV_MISSING_WARNING, threadId);
            return new Response("OK", { status: 200 });
          }
          await requestStockSummary(env, chatId, threadId);
          return new Response("OK", { status: 200 });
        }

        if (name === "buattopikringkasan") {
          if (!env.OUTRO_STORE) {
            await sendTelegramMessage(env, chatId, KV_MISSING_WARNING, threadId);
            return new Response("OK", { status: 200 });
          }
          await createSummaryTopic(env, chatId, threadId);
          return new Response("OK", { status: 200 });
        }

        if (name === "daftarringkasan") {
          if (!env.OUTRO_STORE) {
            await sendTelegramMessage(env, chatId, KV_MISSING_WARNING, threadId);
            return new Response("OK", { status: 200 });
          }
          if (!threadId) {
            await sendTelegramMessage(
              env,
              chatId,
              "⚠️ Ketik /daftarringkasan di dalam topik RINGKASAN STOK, bukan di chat utama.",
              threadId
            );
            return new Response("OK", { status: 200 });
          }
          await env.OUTRO_STORE.put(
            SUMMARY_TOPIC_KEY,
            JSON.stringify({ chat_id: String(chatId), thread_id: String(threadId) })
          );
          await sendTelegramMessage(
            env,
            chatId,
            [
              "✅ Topik ini terdaftar sebagai RINGKASAN STOK.",
              "Ketik /ringkasan untuk memperbarui; ringkasan juga dikirim otomatis tiap 05.00 WIB.",
            ].join("\n"),
            threadId
          );
          await requestStockSummary(env, chatId, threadId);
          return new Response("OK", { status: 200 });
        }

        if (name === "resetstok") {
          if (!env.OUTRO_STORE) {
            await sendTelegramMessage(env, chatId, KV_MISSING_WARNING, threadId);
            return new Response("OK", { status: 200 });
          }
          const state = await readTopicState(env, chatId, threadId);
          const usedCount = state.used_files.length;
          state.used_files = [];
          state.awaiting_utama = false;
          state.awaiting_outro = false;
          state.awaiting_count = false;
          await writeTopicState(env, key, state);
          await sendTelegramMessage(
            env,
            chatId,
            [
              "🧹 Stok topik ini berhasil direset.",
              usedCount > 0
                ? `📦 ${usedCount} file terpakai dibersihkan; stok terpakai kembali 0.`
                : "📦 Stok terpakai memang sudah 0.",
              "Folder Video Utama dan Outro tersimpan tidak berubah. Ketik /cekfolder untuk melihatnya.",
            ].join("\n"),
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        if (name === "batal") {
          if (!env.OUTRO_STORE) {
            await sendTelegramMessage(
              env,
              chatId,
              "ℹ️ Tidak ada proses yang sedang menunggu. Ketik buatkan video untuk mulai.",
              threadId
            );
            return new Response("OK", { status: 200 });
          }
          const state = await readTopicState(env, chatId, threadId);
          const wasAwaiting =
            state.awaiting_count || state.awaiting_utama || state.awaiting_outro;
          state.awaiting_count = false;
          state.awaiting_main_request = "";
          state.awaiting_outro_request = "";
          state.awaiting_utama = false;
          state.awaiting_outro = false;
          await writeTopicState(env, key, state);
          await sendTelegramMessage(
            env,
            chatId,
            wasAwaiting
              ? "❌ Dibatalkan. Proses yang menunggu input dihentikan.\nKetik buatkan video untuk mulai lagi."
              : "ℹ️ Tidak ada proses yang sedang menunggu. Ketik buatkan video untuk mulai.",
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        if (name === "reminder") {
          if (!env.OUTRO_STORE) {
            await sendTelegramMessage(env, chatId, KV_MISSING_WARNING, threadId);
            return new Response("OK", { status: 200 });
          }
          const state = await readTopicState(env, chatId, threadId);
          const arg = text.toLowerCase();
          if (/\b(off|mati|nonaktif)\b/.test(arg)) {
            state.reminder = false;
          } else if (/\b(on|nyala|aktif|hidup)\b/.test(arg)) {
            state.reminder = true;
          } else {
            state.reminder = !state.reminder;
          }
          await writeTopicState(env, key, state);
          await sendTelegramMessage(
            env,
            chatId,
            state.reminder
              ? "🔔 Pengingat harian topik ini AKTIF (05.00, 12.00, dan 19.00 WIB) bila hari ini belum ada produksi.\nKetik /reminder off untuk mematikannya."
              : "🔕 Pengingat harian topik ini NONAKTIF.\nKetik /reminder on untuk mengaktifkannya lagi.",
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        if (name === "outrodurasi") {
          if (!env.OUTRO_STORE) {
            await sendTelegramMessage(env, chatId, KV_MISSING_WARNING, threadId);
            return new Response("OK", { status: 200 });
          }
          const state = await readTopicState(env, chatId, threadId);
          const argText = text
            .trim()
            .replace(/^\/outrodurasi(?:@[a-zA-Z0-9_]+)?\s*/i, "")
            .trim();
          const usageLines = [
            "🎞️ Durasi outro topik ini",
            "Atur rentang durasi potongan outro (detik), mis:",
            "/outrodurasi 3 5 — acak antara 3 sampai 5 detik",
            "/outrodurasi 2,5 4 — desimal boleh pakai koma",
            "/outrodurasi reset — kembali ke bawaan global",
            "Pengaturan tersimpan per topik dan berlaku untuk semua render berikutnya.",
          ];
          if (!argText) {
            const range = outroRange(env, state);
            await sendTelegramMessage(
              env,
              chatId,
              [
                `🎞️ Durasi outro saat ini: acak ${formatSeconds(range.min)}–${formatSeconds(range.max)} detik (${range.source === "topik" ? "pengaturan topik ini" : "bawaan global"}).`,
                "",
                ...usageLines.slice(1),
              ].join("\n"),
              threadId
            );
            return new Response("OK", { status: 200 });
          }
          if (/^reset$/i.test(argText)) {
            state.outro_min_seconds = null;
            state.outro_max_seconds = null;
            await writeTopicState(env, key, state);
            const range = outroRange(env, state);
            await sendTelegramMessage(
              env,
              chatId,
              `↩️ Rentang durasi outro topik ini dikembalikan ke bawaan global: acak ${formatSeconds(range.min)}–${formatSeconds(range.max)} detik.`,
              threadId
            );
            return new Response("OK", { status: 200 });
          }
          const parts = argText.split(/\s+/);
          const nums = parts.map((p) => Number(p.replace(",", ".")));
          if (
            parts.length !== 2 ||
            nums.some((n) => !Number.isFinite(n)) ||
            nums[0] < 0.5 ||
            nums[1] > 30 ||
            nums[0] > nums[1]
          ) {
            await sendTelegramMessage(
              env,
              chatId,
              [
                "⚠️ Rentang durasi outro belum valid. Syarat: dua angka, minimal 0,5 detik, maksimal 30 detik, dan angka pertama tidak lebih besar dari angka kedua.",
                "",
                ...usageLines.slice(1),
              ].join("\n"),
              threadId
            );
            return new Response("OK", { status: 200 });
          }
          state.outro_min_seconds = Math.round(nums[0] * 100) / 100;
          state.outro_max_seconds = Math.round(nums[1] * 100) / 100;
          await writeTopicState(env, key, state);
          await sendTelegramMessage(
            env,
            chatId,
            `✅ Rentang durasi outro topik ini diatur: acak ${formatSeconds(state.outro_min_seconds)}–${formatSeconds(state.outro_max_seconds)} detik untuk render berikutnya.`,
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        if (name === "jadwal") {
          if (!env.OUTRO_STORE) {
            await sendTelegramMessage(env, chatId, KV_MISSING_WARNING, threadId);
            return new Response("OK", { status: 200 });
          }
          const state = await readTopicState(env, chatId, threadId);
          const argText = text
            .trim()
            .replace(/^\/jadwal(?:@[a-zA-Z0-9_]+)?\s*/i, "")
            .trim();
          const usageLines = [
            "⏰ Produksi terjadwal topik ini",
            "Bot otomatis membuat video setiap hari pada jam yang diatur (WIB), hanya bila folder Video Utama dan Outro sudah lengkap.",
            "/jadwal 05:00 6 — buat 6 video tiap 05.00 WIB",
            "/jadwal off — matikan produksi terjadwal",
            "/jadwal — lihat jadwal aktif",
          ];
          if (!argText) {
            await sendTelegramMessage(
              env,
              chatId,
              [
                state.schedule_time
                  ? `⏰ Jadwal aktif: ${state.schedule_count} video tiap ${state.schedule_time.replace(":", ".")} WIB.`
                  : "⏰ Produksi terjadwal belum aktif di topik ini.",
                "",
                ...usageLines.slice(1),
              ].join("\n"),
              threadId
            );
            return new Response("OK", { status: 200 });
          }
          if (/^(off|mati|nonaktif)$/i.test(argText)) {
            state.schedule_time = null;
            state.schedule_count = 0;
            state.schedule_last_run_date = null;
            await writeTopicState(env, key, state);
            await sendTelegramMessage(
              env,
              chatId,
              "🔕 Produksi terjadwal topik ini dimatikan. Ketik /jadwal 05:00 6 untuk mengaktifkannya lagi.",
              threadId
            );
            return new Response("OK", { status: 200 });
          }
          const parts = argText.split(/\s+/);
          const time = parts.length === 2 ? parseScheduleTime(parts[0]) : null;
          const count = parts.length === 2 ? parseVideoCount(parts[1]) : null;
          if (!time || !count) {
            await sendTelegramMessage(
              env,
              chatId,
              [
                "⚠️ Format jadwal belum valid. Gunakan jam WIB dan jumlah 1-30, mis. /jadwal 05:00 6.",
                "",
                ...usageLines.slice(1),
              ].join("\n"),
              threadId
            );
            return new Response("OK", { status: 200 });
          }
          state.schedule_time = time;
          state.schedule_count = count;
          // Jika jam jadwal sudah lewat hari ini, tandai hari ini sebagai
          // sudah terlewat agar bot tidak langsung generate saat jadwal
          // baru diatur; produksi pertama mulai besok pada jam tersebut.
          const [schedHour, schedMinute] = time.split(":").map(Number);
          const startsTomorrow =
            getMinutesWIB() >= schedHour * 60 + schedMinute;
          state.schedule_last_run_date = startsTomorrow
            ? getTodayWIB()
            : null;
          await writeTopicState(env, key, state);
          const foldersReady = Boolean(state.main_url && state.outro_url);
          await sendTelegramMessage(
            env,
            chatId,
            [
              `✅ Produksi terjadwal aktif: ${count} video tiap ${time.replace(":", ".")} WIB.`,
              startsTomorrow
                ? `Jam ${time.replace(":", ".")} hari ini sudah lewat, jadi produksi pertama mulai besok.`
                : foldersReady
                  ? "Folder sudah lengkap, jadwal akan berjalan otomatis."
                  : "⚠️ Folder belum lengkap: jadwal baru berjalan setelah /utama dan /outro diatur.",
            ].join("\n"),
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        if (name === "kode") {
          if (!env.OUTRO_STORE) {
            await sendTelegramMessage(env, chatId, KV_MISSING_WARNING, threadId);
            return new Response("OK", { status: 200 });
          }
          const state = await readTopicState(env, chatId, threadId);
          const argText = text
            .trim()
            .replace(/^\/kode(?:@[a-zA-Z0-9_]+)?\s*/i, "")
            .trim();
          const usageLines = [
            "🏷️ Kode nama file topik ini",
            "Hasil render topik ini akan bernama KODE_tanggal_jam_nomor.mp4,",
            "mis. INF-A_20261213_210500_01.mp4 — aplikasi pendamping di HP",
            "memakai awalan kode itu untuk mengelompokkan video per akun.",
            "/kode INF-A — pasang kode INF-A di topik ini",
            "/kode hapus — kembali ke nama file bawaan",
            "/kode — lihat kode aktif",
          ];
          if (!argText) {
            await sendTelegramMessage(
              env,
              chatId,
              [
                state.file_code
                  ? `🏷️ Kode aktif topik ini: ${state.file_code}`
                  : "🏷️ Kode nama file belum diatur di topik ini.",
                "",
                ...usageLines.slice(1),
              ].join("\n"),
              threadId
            );
            return new Response("OK", { status: 200 });
          }
          if (/^(hapus|reset|off)$/i.test(argText)) {
            state.file_code = null;
            await writeTopicState(env, key, state);
            await sendTelegramMessage(
              env,
              chatId,
              "↩️ Kode nama file topik ini dihapus. Hasil render kembali memakai nama bawaan.",
              threadId
            );
            return new Response("OK", { status: 200 });
          }
          if (!/^[A-Za-z0-9][A-Za-z0-9-]{0,19}$/.test(argText)) {
            await sendTelegramMessage(
              env,
              chatId,
              [
                "⚠️ Kode belum valid. Gunakan huruf, angka, dan tanda hubung saja, mis. INF-A.",
                "",
                ...usageLines.slice(1),
              ].join("\n"),
              threadId
            );
            return new Response("OK", { status: 200 });
          }
          state.file_code = argText.toUpperCase();
          await writeTopicState(env, key, state);
          await sendTelegramMessage(
            env,
            chatId,
            [
              `✅ Kode nama file topik ini: ${state.file_code}`,
              `Hasil render berikutnya bernama ${state.file_code}_tanggal_jam_nomor.mp4.`,
            ].join("\n"),
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        // Perintah lain yang tidak dikenal diabaikan.
        return new Response("OK", { status: 200 });
      }

      // File video/dokumen yang dikirim langsung tidak diproses sama
      // sekali: tanpa teks perintah/link, pesan jatuh ke jalur teks
      // di bawah dan diabaikan diam-diam.

      // Pesan tanpa teks (video, foto, stiker, dsb.) diabaikan.
      if (!text.trim()) {
        return new Response("OK", { status: 200 });
      }

      // Di topik RINGKASAN STOK, ketik "ringkasan" saja cukup.
      if (/^ringkasan$/i.test(text.trim()) && env.OUTRO_STORE) {
        const summaryTopic = await readSummaryTopic(env);
        if (
          summaryTopic &&
          String(summaryTopic.chat_id) === String(chatId) &&
          String(summaryTopic.thread_id) === String(threadId || "")
        ) {
          await requestStockSummary(env, chatId, threadId);
          return new Response("OK", { status: 200 });
        }
      }

      // Pesan teks: perintah buatkan video / jumlah video / link Drive
      // mengikuti state awaiting_count, awaiting_utama/awaiting_outro, dan aturan 2 link.
      {
        const buatkan = parseBuatkanVideo(text);
        const countState = env.OUTRO_STORE
          ? await readTopicState(env, chatId, threadId)
          : null;

        const RENDERING_BUSY_TEXT =
          "⏳ Render sebelumnya masih berjalan untuk topik ini. " +
          "Tunggu sampai video selesai terkirim, lalu ketik buatkan video lagi.";

        const dispatchBatch = async (count, mainRequest = "", outroRequest = "") => {
          const outcome = await dispatchTopicBatch(env, {
            chatId,
            threadId,
            key,
            state: countState,
            count,
            mainRequest,
            outroRequest,
          });
          if (outcome.status === "busy") {
            countState.awaiting_count = false;
            countState.awaiting_main_request = "";
            countState.awaiting_outro_request = "";
            await writeTopicState(env, key, countState);
            await sendTelegramMessage(env, chatId, RENDERING_BUSY_TEXT, threadId);
            return;
          }
          if (outcome.status === "config") {
            countState.awaiting_count = true;
            await writeTopicState(env, key, countState);
            await sendTelegramMessage(
              env,
              chatId,
              "❌ Auto-Stitcher: konfigurasi Worker belum lengkap " +
                "(GITHUB_OWNER/GITHUB_REPO/GITHUB_PAT). Hubungi admin bot, " +
                "lalu balas lagi dengan jumlah video.",
              threadId
            );
            return;
          }
          if (outcome.status === "failed") {
            await sendTelegramMessage(
              env,
              chatId,
              `❌ Auto-Stitcher: gagal memicu render di GitHub Actions ` +
                `(HTTP ${outcome.httpStatus}). Detail: ` +
                `${String(outcome.detail || "").trim().slice(0, 300) || "(tanpa detail)"}\n` +
                `Produksi belum tercatat; ketik buatkan video untuk mencoba lagi.`,
              threadId
            );
            return;
          }
          await sendTelegramMessage(
            env,
            chatId,
            [
              `⏳ Permintaan diterima! Render ${count} video sedang berjalan di GitHub Actions...`,
              ...(mainRequest
                ? [`🎞️ Utama diminta: ${mainRequest}`]
                : []),
              ...(outroRequest
                ? [`🎬 Outro diminta: ${outroRequest}`]
                : []),
              `📦 Produksi hari ini: ${countState.today_count} video.`,
              "📡 Pantau pesan status progres berikutnya di topik ini.",
            ].join("\n"),
            threadId
          );
        };

        if (buatkan.matched) {
          if (!countState) {
            await sendTelegramMessage(env, chatId, KV_MISSING_WARNING, threadId);
            return new Response("OK", { status: 200 });
          }
          const missing = [];
          if (!countState.main_url) {
            missing.push("📂 Folder Video Utama belum diatur — ketik /utama untuk mengaturnya.");
          }
          if (!countState.outro_url) {
            missing.push("🎬 Folder Video Akhir (Outro) belum diatur — ketik /outro untuk mengaturnya.");
          }
          if (missing.length > 0) {
            await sendTelegramMessage(
              env,
              chatId,
              [
                "⚠️ Belum bisa membuat video, folder berikut masih kosong:",
                ...missing,
                "Setelah folder lengkap, ketik buatkan video lagi.",
              ].join("\n"),
              threadId
            );
            return new Response("OK", { status: 200 });
          }
          if (buatkan.count) {
            await dispatchBatch(buatkan.count, buatkan.mainRequest, buatkan.outroRequest);
            return new Response("OK", { status: 200 });
          }
          // Tanpa jumlah valid: saat render berjalan, beri tahu sibuk
          // alih-alih meminta jumlah. Jumlah tidak valid tetap
          // mendapat peringatan jumlah seperti biasa.
          if (!buatkan.invalid && countState.rendering_until > Date.now()) {
            await sendTelegramMessage(env, chatId, RENDERING_BUSY_TEXT, threadId);
            return new Response("OK", { status: 200 });
          }
          countState.awaiting_count = true;
          countState.awaiting_main_request = buatkan.mainRequest || "";
          countState.awaiting_outro_request = buatkan.outroRequest || "";
          countState.awaiting_utama = false;
          countState.awaiting_outro = false;
          await writeTopicState(env, key, countState);
          await sendTelegramMessage(
            env,
            chatId,
            buatkan.invalid ? COUNT_WARNING : COUNT_PROMPT,
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        if (countState && countState.awaiting_count) {
          const reply = parseCountReply(text);
          if (reply) {
            await dispatchBatch(
              reply.count,
              reply.mainRequest || countState.awaiting_main_request || "",
              reply.outroRequest || countState.awaiting_outro_request || ""
            );
            return new Response("OK", { status: 200 });
          }
          if (extractDriveLinks(text).length === 0) {
            await sendTelegramMessage(env, chatId, COUNT_WARNING, threadId);
            return new Response("OK", { status: 200 });
          }
          // Pesan berisi URL: lanjut ke penyimpanan folder di bawah,
          // awaiting_count tetap menunggu jumlah video.
        }

        const urls = extractDriveLinks(text);
        if (urls.length === 0) {
          // Pesan teks biasa tanpa link Drive diabaikan diam-diam agar
          // bot tidak membalas setiap obrolan di grup. State awaiting
          // (bila ada) tetap menunggu link berikutnya.
          return new Response("OK", { status: 200 });
        }
        if (!env.OUTRO_STORE) {
          await sendTelegramMessage(
            env,
            chatId,
            KV_MISSING_WARNING,
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        const state = await readTopicState(env, chatId, threadId);

        if (urls.length >= 2) {
          state.main_url = urls[0];
          state.outro_url = urls[1];
          state.used_files = [];
          state.awaiting_utama = false;
          state.awaiting_outro = false;
          await writeTopicState(env, key, state);
          await sendTelegramMessage(
            env,
            chatId,
            [
              "✅ Folder Video Utama dan Folder Video Akhir (Outro) berhasil disimpan.",
              `📂 Video Utama: ${state.main_url}`,
              `🎬 Video Akhir (Outro): ${state.outro_url}`,
              "📦 Stok direset (used_files dikosongkan).",
              nextStepAfterOutro(state),
            ].join("\n"),
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        if (state.awaiting_utama || state.awaiting_outro === "main_url") {
          state.main_url = urls[0];
          state.used_files = [];
          state.awaiting_utama = false;
          state.awaiting_outro = false;
          await writeTopicState(env, key, state);
          await sendTelegramMessage(
            env,
            chatId,
            [
              "✅ Folder Video Utama berhasil disimpan dan stok direset.",
              `📂 Video Utama: ${state.main_url}`,
              "📦 Stok terpakai: 0 (used_files dikosongkan).",
              nextStepAfterMain(state),
            ].join("\n"),
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        if (state.awaiting_outro) {
          state.outro_url = urls[0];
          state.awaiting_utama = false;
          state.awaiting_outro = false;
          await writeTopicState(env, key, state);
          await sendTelegramMessage(
            env,
            chatId,
            [
              "✅ Folder Video Akhir (Outro) berhasil disimpan.",
              `🎬 Video Akhir (Outro): ${state.outro_url}`,
              nextStepAfterOutro(state),
            ].join("\n"),
            threadId
          );
          return new Response("OK", { status: 200 });
        }

        // Cara lama: 1 link tanpa perintah -> folder outro topik ini.
        state.outro_url = urls[0];
        state.awaiting_utama = false;
        state.awaiting_outro = false;
        await writeTopicState(env, key, state);
        await sendTelegramMessage(
          env,
          chatId,
          [
            "✅ Folder Video Akhir (Outro) berhasil disimpan.",
            `🎬 Folder outro: ${state.outro_url}`,
            nextStepAfterOutro(state),
            "",
            "📁 Ringkasan status topik ini",
            `📂 Folder Video Utama: ${state.main_url || "(belum diatur)"}`,
            "ℹ️ Ketik /cekfolder untuk melihat folder tersimpan, /stok untuk status stok, atau /utama dan /outro untuk mengatur folder.",
          ].join("\n"),
          threadId
        );
        return new Response("OK", { status: 200 });
      }

    } catch (err) {
      console.error("Worker error:", err);
      if (chatId) {
        await sendTelegramMessage(
          env,
          chatId,
          "❌ Auto-Stitcher: terjadi error internal saat memproses pesanmu. " +
            "Coba kirim ulang.",
          threadId
        );
      }
      // Tetap balas 200 agar Telegram tidak mengulang webhook tanpa henti.
      return new Response("OK", { status: 200 });
    }
}

function reminderMessageForHour(hourWIB) {
  if (hourWIB < 10) {
    return (
      "⏰ Selamat pagi (05.00 WIB)! Kamu wajib minimal generate 6 video " +
      "hari ini agar bisa produktif.\n\nKetik *buatkan video* di topik ini untuk mulai."
    );
  }
  if (hourWIB < 16) {
    return (
      "☀️ Pengingat Siang (12.00 WIB): Topik ini belum membuat video sama " +
      "sekali hari ini. Yuk minimal generate 6 video agar tetap " +
      "produktif!\n\nKetik *buatkan video* untuk mulai."
    );
  }
  return (
    "🌙 Pengingat Malam (19.00 WIB): Hari ini topik ini masih 0 produksi. " +
    "Sempatkan generate minimal 6 video sebelum hari berganti!\n\n" +
    "Ketik *buatkan video* sekarang."
  );
}

async function handleScheduledTasks(env) {
  if (!env.OUTRO_STORE) return;
  const today = getTodayWIB();
  const hourWIB = getHourWIB();
  const minuteWIB = getMinutesWIB() % 60;
  // Cron berjalan tiap 5 menit; pengingat hanya dikirim pada slot
  // pertama jam 05/12/19 WIB agar tidak berulang.
  const reminderSlot =
    minuteWIB < 5 && [5, 12, 19].includes(hourWIB);
  const message = reminderMessageForHour(hourWIB);
  // Ringkasan stok harian 05.00 WIB ke topik RINGKASAN STOK.
  // Hanya mendata stok, tidak memicu generate; 1 tulisan KV/hari
  // untuk penanda tanggal agar tidak terkirim berulang.
  if (minuteWIB < 5 && hourWIB === 5) {
    try {
      const summaryTopic = await readSummaryTopic(env);
      if (summaryTopic) {
        const last = await env.OUTRO_STORE.get(SUMMARY_LAST_KEY);
        if (last !== today) {
          const outcome = await dispatchStockSummary(
            env,
            summaryTopic.chat_id,
            summaryTopic.thread_id
          );
          if (outcome.status === "dispatched") {
            await env.OUTRO_STORE.put(SUMMARY_LAST_KEY, today);
          }
        }
      }
    } catch (err) {
      console.error("Ringkasan harian gagal:", err);
    }
  }
  const topicKeys = await listTopicKeys(env);
  for (const entryName of topicKeys) {
    const entry = { name: entryName };
    {
      const parts = entry.name.split(":");
      if (parts.length < 3) continue;
      const chatId = Number.isFinite(Number(parts[1]))
        ? Number(parts[1])
        : parts[1];
      const threadId = parts[2] === "general" ? null : parts[2];
      const state = parseTopicState(await env.OUTRO_STORE.get(entry.name));

      // Produksi terjadwal: hanya berjalan bila folder utama dan
      // outro sudah lengkap; folder belum lengkap diberi tahu
      // sekali per hari.
      if (scheduleDue(state)) {
        if (!state.main_url || !state.outro_url) {
          state.schedule_last_run_date = today;
          await writeTopicState(env, entry.name, state);
          await sendTelegramMessage(
            env,
            chatId,
            "⏰ Jadwal produksi hari ini dilewati karena folder belum lengkap. " +
              "Atur folder dengan /utama dan /outro agar jadwal berjalan besok.",
            threadId
          );
        } else if (state.rendering_until > Date.now()) {
          // Render manual sedang berjalan; jadwal dicoba lagi pada
          // putaran cron berikutnya.
        } else {
          const outcome = await dispatchTopicBatch(env, {
            chatId,
            threadId,
            key: entry.name,
            state,
            count: state.schedule_count,
          });
          state.schedule_last_run_date = today;
          await writeTopicState(env, entry.name, state);
          if (outcome.status === "dispatched") {
            await sendTelegramMessage(
              env,
              chatId,
              [
                `⏰ Produksi terjadwal dimulai: render ${state.schedule_count} video sedang berjalan di GitHub Actions...`,
                `📦 Produksi hari ini: ${state.today_count} video.`,
              ].join("\n"),
              threadId
            );
          } else if (outcome.status === "config") {
            await sendTelegramMessage(
              env,
              chatId,
              "❌ Produksi terjadwal gagal: konfigurasi Worker belum lengkap (GITHUB_OWNER/GITHUB_REPO/GITHUB_PAT). Hubungi admin bot.",
              threadId
            );
          } else if (outcome.status === "failed") {
            await sendTelegramMessage(
              env,
              chatId,
              `❌ Produksi terjadwal gagal memicu render (HTTP ${outcome.httpStatus}). Detail: ${String(outcome.detail || "").trim().slice(0, 300) || "(tanpa detail)"}\nKetik buatkan video untuk mencoba manual.`,
              threadId
            );
          }
        }
        continue;
      }

      if (!reminderSlot) continue;
      if (state.reminder === false) continue;
      if (!state.main_url || !state.outro_url) continue;
      if (state.last_generated_date === today) continue;
      await sendTelegramMessage(env, chatId, message, threadId);
    }
  }
}

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

// Daftar file terpakai topik untuk Python di GitHub Actions.
// Dipisah dari client_payload dispatch agar ukuran payload tetap
// kecil berapa pun panjang daftarnya. Auth sama dengan /mark-used.
async function handleUsedFiles(request, env) {
  if (!env.OUTRO_STORE) {
    return jsonResponse({ ok: false, error: "OUTRO_STORE belum terpasang" }, 503);
  }
  if (!env.MARK_USED_SECRET) {
    return jsonResponse(
      { ok: false, error: "MARK_USED_SECRET belum dipasang di Worker" },
      503
    );
  }
  const authHeader = request.headers.get("Authorization") || "";
  const bearerSecret = authHeader.startsWith("Bearer ")
    ? authHeader.slice("Bearer ".length).trim()
    : "";
  const providedSecret =
    bearerSecret || request.headers.get("X-Mark-Used-Secret") || "";
  if (!timingSafeEqual(providedSecret, env.MARK_USED_SECRET)) {
    return jsonResponse({ ok: false, error: "secret tidak valid" }, 401);
  }
  let body;
  try {
    body = await request.json();
  } catch (err) {
    return jsonResponse({ ok: false, error: "body bukan JSON valid" }, 400);
  }
  const topicKeyValue = body && body.topic_key;
  if (typeof topicKeyValue !== "string" || !topicKeyValue.startsWith("topic:")) {
    return jsonResponse({ ok: false, error: "topic_key tidak valid" }, 400);
  }
  const state = parseTopicState(await env.OUTRO_STORE.get(topicKeyValue));
  return jsonResponse({ ok: true, used_files: state.used_files });
}

// Daftar state semua topik untuk skrip ringkasan stok di GitHub
// Actions. Hanya field yang dibutuhkan laporan; auth sama dengan
// /mark-used. KV dibaca hanya saat ringkasan diminta.
async function handleTopicsState(request, env) {
  if (!env.OUTRO_STORE) {
    return jsonResponse({ ok: false, error: "OUTRO_STORE belum terpasang" }, 503);
  }
  if (!env.MARK_USED_SECRET) {
    return jsonResponse(
      { ok: false, error: "MARK_USED_SECRET belum dipasang di Worker" },
      503
    );
  }
  const authHeader = request.headers.get("Authorization") || "";
  const bearerSecret = authHeader.startsWith("Bearer ")
    ? authHeader.slice("Bearer ".length).trim()
    : "";
  const providedSecret =
    bearerSecret || request.headers.get("X-Mark-Used-Secret") || "";
  if (!timingSafeEqual(providedSecret, env.MARK_USED_SECRET)) {
    return jsonResponse({ ok: false, error: "secret tidak valid" }, 401);
  }
  const topicKeys = await listTopicKeys(env);
  const topics = [];
  for (const entryName of topicKeys) {
    const parts = entryName.split(":");
    if (parts.length < 3) continue;
    const state = parseTopicState(await env.OUTRO_STORE.get(entryName));
    topics.push({
      topic_key: entryName,
      chat_id: parts[1],
      thread_id: parts[2] === "general" ? "" : parts[2],
      file_code: state.file_code,
      main_url: state.main_url,
      outro_url: state.outro_url,
      used_files: state.used_files,
      schedule_time: state.schedule_time,
      schedule_count: state.schedule_count,
    });
  }
  return jsonResponse({ ok: true, topics });
}

async function handleMarkUsed(request, env) {
  if (!env.OUTRO_STORE) {
    return jsonResponse({ ok: false, error: "OUTRO_STORE belum terpasang" }, 503);
  }
  if (!env.MARK_USED_SECRET) {
    return jsonResponse(
      { ok: false, error: "MARK_USED_SECRET belum dipasang di Worker" },
      503
    );
  }
  const authHeader = request.headers.get("Authorization") || "";
  const bearerSecret = authHeader.startsWith("Bearer ")
    ? authHeader.slice("Bearer ".length).trim()
    : "";
  const providedSecret =
    bearerSecret || request.headers.get("X-Mark-Used-Secret") || "";
  if (!timingSafeEqual(providedSecret, env.MARK_USED_SECRET)) {
    return jsonResponse({ ok: false, error: "secret tidak valid" }, 401);
  }
  let body;
  try {
    body = await request.json();
  } catch (err) {
    return jsonResponse({ ok: false, error: "body bukan JSON valid" }, 400);
  }
  const topicKeyValue = body && body.topic_key;
  const newlyUsed = body && body.used_files;
  const batchDone = body && body.batch_done === true;
  if (
    typeof topicKeyValue !== "string" ||
    !topicKeyValue.startsWith("topic:") ||
    (newlyUsed !== undefined &&
      (!Array.isArray(newlyUsed) ||
        newlyUsed.some((item) => typeof item !== "string"))) ||
    (newlyUsed === undefined && !batchDone) ||
    (body.outro_id !== undefined && typeof body.outro_id !== "string") ||
    (body.outro_start !== undefined &&
      (typeof body.outro_start !== "number" ||
        !Number.isFinite(body.outro_start))) ||
    (body.outro_duration !== undefined &&
      (typeof body.outro_duration !== "number" ||
        !Number.isFinite(body.outro_duration) ||
        body.outro_duration <= 0))
  ) {
    return jsonResponse(
      { ok: false, error: "topic_key/used_files tidak valid" },
      400
    );
  }
  const state = parseTopicState(await env.OUTRO_STORE.get(topicKeyValue));
  for (const fileId of newlyUsed || []) {
    if (!state.used_files.includes(fileId)) state.used_files.push(fileId);
  }
  // Catat outro terakhir agar render berikutnya menghindarinya.
  if (typeof body.outro_id === "string" && body.outro_id) {
    state.last_outro_id = body.outro_id;
  }
  if (typeof body.outro_start === "number") {
    state.last_outro_start = body.outro_start;
  }
  if (typeof body.outro_duration === "number") {
    state.last_outro_duration = body.outro_duration;
  }
  // Batch selesai: buka kunci render topik ini.
  if (batchDone) {
    state.rendering_until = 0;
  }
  await writeTopicState(env, topicKeyValue, state);
  return jsonResponse({ ok: true, used_files: state.used_files });
}

export default {
  async scheduled(event, env, ctx) {
    try {
      await handleScheduledTasks(env);
    } catch (err) {
      console.error("Scheduled reminder error:", err);
    }
  },

  async fetch(request, env) {
    const pathname = new URL(request.url).pathname;
    if (request.method === "GET" && pathname === "/") {
      return new Response("Auto-Stitcher Worker Active", { status: 200 });
    }
    if (request.method !== "POST") {
      return new Response("Method Not Allowed", { status: 405 });
    }
    if (pathname === "/used-files") {
      try {
        return await handleUsedFiles(request, env);
      } catch (err) {
        console.error("Used-files error:", err);
        return jsonResponse({ ok: false, error: "error internal" }, 500);
      }
    }
    if (pathname === "/topics-state") {
      try {
        return await handleTopicsState(request, env);
      } catch (err) {
        console.error("Topics-state error:", err);
        return jsonResponse({ ok: false, error: "error internal" }, 500);
      }
    }
    if (pathname === "/mark-used") {
      try {
        return await handleMarkUsed(request, env);
      } catch (err) {
        console.error("Mark-used error:", err);
        return jsonResponse({ ok: false, error: "error internal" }, 500);
      }
    }
    if (pathname !== "/" && pathname !== "/webhook") {
      return new Response("Not Found", { status: 404 });
    }
    // Verifikasi asal webhook Telegram. URL Worker bersifat publik,
    // jadi tanpa pemeriksaan ini siapa pun yang menemukan URL-nya
    // dapat mengirim update Telegram palsu (memicu render GitHub
    // Actions, menimpa link folder topik, atau mengacaukan state KV).
    // Bila secret TELEGRAM_WEBHOOK_SECRET dipasang, hanya request
    // yang membawa header X-Telegram-Bot-Api-Secret-Token yang cocok
    // yang diproses; Telegram mengirim header itu bila setWebhook
    // dipanggil dengan secret_token yang sama. Pemeriksaan ini hanya
    // untuk webhook Telegram — endpoint /mark-used di atas sudah
    // ditangani lebih dulu dengan secret-nya sendiri. Tanpa secret
    // terpasang, perilaku lama dipertahankan agar webhook yang sudah
    // berjalan tidak putus.
    if (env.TELEGRAM_WEBHOOK_SECRET) {
      const provided =
        request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
      if (!timingSafeEqual(provided, env.TELEGRAM_WEBHOOK_SECRET)) {
        console.error("Webhook ditolak: secret token tidak cocok.");
        return new Response("Unauthorized", { status: 401 });
      }
    }
    try {
      return await handleTelegramUpdate(request, env);
    } catch (err) {
      // Jaring pengaman terakhir: webhook Telegram tidak boleh menerima
      // 500 agar antrean update tidak macet/diulang tanpa henti.
      console.error("Worker fatal error:", err);
      return new Response("OK", { status: 200 });
    }
  },
};
