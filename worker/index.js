// Auto-Stitcher Cloud — Cloudflare Worker
// Menerima webhook Telegram berisi file video utama, lalu memicu
// GitHub Actions lewat repository_dispatch (render_batch).
// Klip outro tetap diambil dari folder Google Drive oleh pipeline.
//
// Environment variables / secrets yang dibutuhkan:
//   TELEGRAM_BOT_TOKEN  token bot Telegram
//   GITHUB_OWNER        pemilik repo, mis. "alesha123-alt"
//   GITHUB_REPO         nama repo, mis. "auto-stitcher-cloud"
//   GITHUB_PAT          Personal Access Token GitHub untuk repository_dispatch

// Bot API hanya dapat mengunduh file hingga 20 MB untuk bot.
const MAX_TELEGRAM_FILE_BYTES = 20 * 1024 * 1024;

async function sendTelegramMessage(env, chatId, text, threadId) {
  if (!env.TELEGRAM_BOT_TOKEN || !chatId) return;
  const payload = { chat_id: chatId, text };
  if (threadId !== undefined && threadId !== null && threadId !== "") {
    payload.message_thread_id = Number(threadId);
  }
  try {
    await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  } catch (err) {
    console.error("Gagal mengirim pesan Telegram:", err);
  }
}

function extractVideo(msg) {
  if (msg.video && msg.video.file_id) {
    return { fileId: msg.video.file_id, fileSize: msg.video.file_size };
  }
  if (
    msg.document &&
    msg.document.file_id &&
    typeof msg.document.mime_type === "string" &&
    msg.document.mime_type.startsWith("video/")
  ) {
    return { fileId: msg.document.file_id, fileSize: msg.document.file_size };
  }
  return null;
}

const USAGE_TEXT = [
  "🎬 Auto-Stitcher Cloud",
  "",
  "Kirim file video utama langsung ke chat ini.",
  "Tulis caption pada video bila ingin memakai teks hook;",
  "caption akan ditempel sebagai judul di video utama.",
  "Tanpa caption, video diproses bersih tanpa teks.",
  "",
  "Catatan: ukuran video maks. 20 MB (batas unduhan Bot API).",
  "Hasil render (video utama + outro 3 detik) akan dikirim balik ke chat ini.",
].join("\n");

export default {
  async fetch(request, env) {
    if (request.method !== "POST") {
      return new Response("Method Not Allowed", { status: 405 });
    }

    let chatId = null;
    let threadId = null;

    try {
      const update = await request.json();
      // edited_message sengaja tidak diproses agar edit caption tidak
      // memicu render ganda.
      const msg = update.message || update.channel_post;

      // Update tanpa pesan (mis. callback, reaksi) diabaikan dengan 200
      // agar Telegram tidak mengulang pengiriman webhook.
      if (!msg || !msg.chat) {
        return new Response("OK", { status: 200 });
      }

      chatId = String(msg.chat.id);
      threadId =
        msg.message_thread_id !== undefined && msg.message_thread_id !== null
          ? String(msg.message_thread_id)
          : null;

      const text = msg.text || "";
      if (/^\/(start|help)\b/.test(text.trim())) {
        await sendTelegramMessage(env, chatId, USAGE_TEXT, threadId);
        return new Response("OK", { status: 200 });
      }

      const video = extractVideo(msg);
      if (!video) {
        // Pesan teks biasa / lampiran non-video diabaikan diam-diam agar
        // bot tidak membalas setiap obrolan di grup.
        return new Response("OK", { status: 200 });
      }

      const fileId = video.fileId;
      const hookText = (msg.caption || "").trim();

      if (
        typeof video.fileSize === "number" &&
        video.fileSize > MAX_TELEGRAM_FILE_BYTES
      ) {
        const sizeMb = (video.fileSize / (1024 * 1024)).toFixed(1);
        await sendTelegramMessage(
          env,
          chatId,
          `❌ Video terlalu besar (${sizeMb} MB). Bot API hanya dapat ` +
            `mengunduh file maks. 20 MB. Kompres atau potong videonya ` +
            `lalu kirim ulang.`,
          threadId
        );
        return new Response("OK", { status: 200 });
      }

      if (!env.GITHUB_OWNER || !env.GITHUB_REPO || !env.GITHUB_PAT) {
        await sendTelegramMessage(
          env,
          chatId,
          "❌ Auto-Stitcher: konfigurasi Worker belum lengkap " +
            "(GITHUB_OWNER/GITHUB_REPO/GITHUB_PAT). Hubungi admin bot.",
          threadId
        );
        return new Response("OK", { status: 200 });
      }

      const dispatchResponse = await fetch(
        `https://api.github.com/repos/${env.GITHUB_OWNER}/${env.GITHUB_REPO}/dispatches`,
        {
          method: "POST",
          headers: {
            Authorization: `Bearer ${env.GITHUB_PAT}`,
            Accept: "application/vnd.github+json",
            "User-Agent": "Telegram-Auto-Stitcher-Worker",
            "Content-Type": "application/json",
          },
          body: JSON.stringify({
            event_type: "render_batch",
            client_payload: {
              chat_id: String(msg.chat.id),
              thread_id: msg.message_thread_id
                ? String(msg.message_thread_id)
                : "",
              file_id: fileId,
              hook_text: hookText,
            },
          }),
        }
      );

      if (dispatchResponse.status < 200 || dispatchResponse.status >= 300) {
        const detail = await dispatchResponse.text().catch(() => "");
        console.error(
          `GitHub dispatch gagal: HTTP ${dispatchResponse.status} ${detail}`
        );
        await sendTelegramMessage(
          env,
          chatId,
          `❌ Auto-Stitcher: gagal memicu render di GitHub Actions ` +
            `(HTTP ${dispatchResponse.status}). Coba lagi nanti atau ` +
            `periksa konfigurasi bot.`,
          threadId
        );
        return new Response("OK", { status: 200 });
      }

      await sendTelegramMessage(
        env,
        chatId,
        hookText
          ? `⏳ Video diterima, sedang diproses dengan teks hook: "${hookText.slice(0, 80)}"`
          : "⏳ Video diterima, sedang diproses tanpa teks hook.",
        threadId
      );
      return new Response("OK", { status: 200 });
    } catch (err) {
      console.error("Worker error:", err);
      if (chatId) {
        await sendTelegramMessage(
          env,
          chatId,
          "❌ Auto-Stitcher: terjadi error internal saat memproses videomu. " +
            "Coba kirim ulang videonya.",
          threadId
        );
      }
      // Tetap balas 200 agar Telegram tidak mengulang webhook tanpa henti.
      return new Response("OK", { status: 200 });
    }
  },
};
