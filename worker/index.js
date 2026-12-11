// Auto-Stitcher Cloud — Cloudflare Worker
// Menerima webhook Telegram:
//   - Pesan teks berisi link folder Google Drive -> simpan sebagai folder
//     aset (outro) milik topik tersebut di Workers KV (binding OUTRO_STORE).
//   - Pesan video -> picu GitHub Actions lewat repository_dispatch
//     (render_batch) dengan outro_drive_url milik topik tersebut.
//
// Environment variables / secrets yang dibutuhkan:
//   TELEGRAM_BOT_TOKEN  token bot Telegram
//   GITHUB_OWNER        pemilik repo, mis. "alesha123-alt"
//   GITHUB_REPO         nama repo, mis. "auto-stitcher-cloud"
//   GITHUB_PAT          Personal Access Token GitHub untuk repository_dispatch
//   OUTRO_STORE         binding KV namespace untuk link folder per topik

// Bot API hanya dapat mengunduh file hingga 20 MB untuk bot.
const MAX_TELEGRAM_FILE_BYTES = 20 * 1024 * 1024;

const DRIVE_LINK_REGEX = /(?:https?:\/\/)?drive\.google\.com\/[^\s]+/;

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

function topicKey(chatId, threadId) {
  return `${chatId}:${threadId || "general"}`;
}

function extractDriveLink(text) {
  const match = (text || "").match(DRIVE_LINK_REGEX);
  if (!match) return null;
  // Buang tanda baca penutup yang mungkin menempel di akhir link,
  // lalu pastikan skema https:// ada.
  const cleaned = match[0].replace(/[)\].,;]+$/, "");
  return cleaned.startsWith("http") ? cleaned : `https://${cleaned}`;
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

async function kvGetOutro(env, key) {
  if (!env.OUTRO_STORE) return null;
  try {
    return await env.OUTRO_STORE.get(key);
  } catch (err) {
    console.error("Gagal membaca OUTRO_STORE:", err);
    return null;
  }
}

const USAGE_TEXT = [
  "🎬 Auto-Stitcher Cloud",
  "",
  "Setiap topik punya folder aset (outro) sendiri:",
  "",
  "1️⃣ Kirim link folder Google Drive berisi klip outro ke topik ini",
  "    untuk menyimpan folder aset topik ini. Kirim link baru kapan pun",
  "    untuk menggantinya. Ketik /cekfolder untuk melihat link tersimpan",
  "    dan /stok untuk ringkasan status topik ini.",
  "",
  "2️⃣ Kirim file video utama ke topik ini untuk memproses render.",
  "    Tulis caption pada video bila ingin memakai teks hook;",
  "    tanpa caption, video diproses bersih tanpa teks. Selama render,",
  "    pesan status progres akan diperbarui langsung di topik ini.",
  "",
  "Catatan: ukuran video maks. 20 MB (batas unduhan Bot API),",
  "klip outro sebaiknya berdurasi lebih dari 3 detik, dan folder Drive",
  "dibagikan dengan akses 'siapa saja yang memiliki link'.",
  "Hasil render (video utama + outro 3 detik) dikirim balik ke topik ini.",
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
      // edited_message sengaja tidak diproses agar edit pesan tidak
      // memicu render/simpan ganda.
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
      const key = topicKey(chatId, threadId);

      const text = msg.text || "";
      if (/^\/(start|help)\b/.test(text.trim())) {
        await sendTelegramMessage(env, chatId, USAGE_TEXT, threadId);
        return new Response("OK", { status: 200 });
      }

      if (/^\/(cekfolder|outro)\b/.test(text.trim())) {
        const saved = await kvGetOutro(env, key);
        await sendTelegramMessage(
          env,
          chatId,
          saved
            ? [
                "📁 Status folder aset topik ini",
                `🔗 Link tersimpan: ${saved}`,
                "✅ Status: tersimpan dan siap dipakai render.",
                "",
                "Kirim link folder Drive baru untuk menggantinya, atau kirim video untuk mulai render.",
              ].join("\n")
            : [
                "📁 Status folder aset topik ini",
                "🔗 Link tersimpan: (belum ada)",
                "⚠️ Status: belum diatur.",
                "",
                "Kirim link folder Google Drive berisi klip outro ke topik ini untuk menyimpannya.",
              ].join("\n"),
          threadId
        );
        return new Response("OK", { status: 200 });
      }

      if (/^\/stok\b/.test(text.trim())) {
        const saved = await kvGetOutro(env, key);
        await sendTelegramMessage(
          env,
          chatId,
          saved
            ? [
                "📦 Status stok topik ini",
                `📁 Folder outro: tersimpan (${saved})`,
                "🎞️ Jumlah klip outro: dihitung dan dilaporkan pada pesan progres saat render berjalan.",
                "✅ Siap render: kirim file video ke topik ini.",
              ].join("\n")
            : [
                "📦 Status stok topik ini",
                "📁 Folder outro: belum tersimpan.",
                "🎞️ Jumlah klip outro: belum dapat dihitung.",
                "⚠️ Kirim link folder Google Drive berisi klip outro ke topik ini terlebih dahulu.",
              ].join("\n"),
          threadId
        );
        return new Response("OK", { status: 200 });
      }

      const video = extractVideo(msg);

      // Pesan bukan video yang mengandung link Drive -> simpan sebagai
      // folder aset topik ini.
      if (!video) {
        const driveUrl = extractDriveLink(msg.text || msg.caption || "");
        if (!driveUrl) {
          // Pesan teks biasa tanpa link Drive diabaikan diam-diam agar
          // bot tidak membalas setiap obrolan di grup.
          return new Response("OK", { status: 200 });
        }
        if (!env.OUTRO_STORE) {
          await sendTelegramMessage(
            env,
            chatId,
            "❌ Auto-Stitcher: binding KV OUTRO_STORE belum dipasang di Worker, " +
              "jadi link folder belum dapat disimpan. Hubungi admin bot.",
            threadId
          );
          return new Response("OK", { status: 200 });
        }
        await env.OUTRO_STORE.put(key, driveUrl);
        await sendTelegramMessage(
          env,
          chatId,
          [
            "✅ Link folder aset untuk topik ini berhasil disimpan! Sekarang silakan kirim video (dengan atau tanpa caption teks) di topik ini.",
            "",
            "📁 Ringkasan status topik ini",
            `🔗 Folder outro: ${driveUrl}`,
            "✅ Status: siap render.",
            "ℹ️ Ketik /cekfolder untuk melihat link tersimpan, /stok untuk status stok, atau kirim link baru untuk mengganti folder.",
          ].join("\n"),
          threadId
        );
        return new Response("OK", { status: 200 });
      }

      // Pesan video -> proses render dengan folder aset topik ini.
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

      const savedOutroUrl = await kvGetOutro(env, key);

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
              outro_drive_url: savedOutroUrl || "",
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

      const hookNote = hookText
        ? `dengan teks hook: "${hookText.slice(0, 80)}"`
        : "tanpa teks hook";
      const outroNote = savedOutroUrl
        ? "Memakai folder aset topik ini."
        : "Topik ini belum menyimpan folder aset, memakai folder default bila tersedia.";
      await sendTelegramMessage(
        env,
        chatId,
        [
          "⏳ Permintaan diterima! Sedang menyiapkan server untuk membuat 1 video...",
          `🎬 Video diproses ${hookNote}. ${outroNote}`,
          "📡 Pantau pesan status progres berikutnya di topik ini.",
        ].join("\n"),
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
            "Coba kirim ulang.",
          threadId
        );
      }
      // Tetap balas 200 agar Telegram tidak mengulang webhook tanpa henti.
      return new Response("OK", { status: 200 });
    }
  },
};
