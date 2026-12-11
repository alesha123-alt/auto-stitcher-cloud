// Auto-Stitcher Cloud — Cloudflare Worker
// Menerima webhook Telegram, mengekstrak link folder Google Drive + teks hook,
// lalu memicu GitHub Actions lewat repository_dispatch (render_batch).
//
// Environment variables / secrets yang dibutuhkan:
//   TELEGRAM_BOT_TOKEN  token bot Telegram
//   GITHUB_OWNER        pemilik repo, mis. "alesha123-alt"
//   GITHUB_REPO         nama repo, mis. "auto-stitcher-cloud"
//   GITHUB_PAT          Personal Access Token GitHub untuk repository_dispatch

const DRIVE_LINK_REGEX = /https:\/\/drive\.google\.com\/[^\s]+/;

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

function extractDriveLink(text) {
  const match = text.match(DRIVE_LINK_REGEX);
  if (!match) return null;
  // Buang tanda baca penutup yang mungkin menempel di akhir link.
  return match[0].replace(/[)\].,;]+$/, "");
}

function extractHookText(text, driveLink) {
  return text
    .replace(driveLink, "")
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line.length > 0)
    .join("\n")
    .trim();
}

const USAGE_TEXT = [
  "🎬 Auto-Stitcher Cloud",
  "",
  "Kirim pesan berisi link folder Google Drive klip utama.",
  "Teks lain di luar link akan dipakai sebagai judul (hook) di video.",
  "",
  "Contoh:",
  "Judul Hook Video Kamu",
  "https://drive.google.com/drive/folders/XXXX",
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
      const msg = update.message || update.edited_message || update.channel_post;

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

      const text = msg.text || msg.caption || "";

      if (/^\/(start|help)\b/.test(text.trim())) {
        await sendTelegramMessage(env, chatId, USAGE_TEXT, threadId);
        return new Response("OK", { status: 200 });
      }

      const mainDriveUrl = extractDriveLink(text);
      if (!mainDriveUrl) {
        // Bukan pesan perintah render; abaikan diam-diam agar bot tidak
        // membalas setiap obrolan biasa di grup.
        return new Response("OK", { status: 200 });
      }

      const hookText = extractHookText(text, mainDriveUrl);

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
              chat_id: chatId,
              thread_id: threadId ?? "",
              main_drive_url: mainDriveUrl,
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
        "⏳ Batch diterima. Render dimulai di GitHub Actions — " +
          "video hasil akan dikirim ke chat ini satu per satu.",
        threadId
      );
      return new Response("OK", { status: 200 });
    } catch (err) {
      console.error("Worker error:", err);
      if (chatId) {
        await sendTelegramMessage(
          env,
          chatId,
          "❌ Auto-Stitcher: terjadi error internal saat memproses pesanmu. " +
            "Coba kirim ulang link folder Google Drive-nya.",
          threadId
        );
      }
      // Tetap balas 200 agar Telegram tidak mengulang webhook tanpa henti.
      return new Response("OK", { status: 200 });
    }
  },
};
