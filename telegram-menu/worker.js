// Menu kiểm tra thị trường trong Telegram – chạy trên Cloudflare Workers (gói miễn phí).
//
// Luồng: người dùng gõ /menu -> bot gửi bảng nút các thị trường.
//        Bấm 1 thị trường hoặc "Kiểm tra tất cả" -> Worker gọi GitHub Actions (workflow_dispatch)
//        -> khoảng 3–5 phút sau bot gửi báo cáo + ảnh block vào đúng nhóm/chat đó.
//
// Biến cần đặt trong Worker (Settings > Variables and Secrets, loại Secret):
//   TELEGRAM_BOT_TOKEN  token của bot (giống secret trên GitHub)
//   GITHUB_TOKEN        Fine-grained token chỉ cho repo vietjet-lowfare-monitor, quyền "Actions: Read and write"
//   ALLOWED_CHAT_IDS    các chat được phép bấm, cách nhau dấu phẩy (ví dụ: 123456789,-1001234567890)
//   WEBHOOK_SECRET      chuỗi ngẫu nhiên tự đặt (chỉ chữ, số, _ và -), dùng để xác thực Telegram và trang /setup
// Tùy chọn: GITHUB_REPO (mặc định Vietann01/vietjet-lowfare-monitor)

const DEFAULT_REPO = "Vietann01/vietjet-lowfare-monitor";
const WORKFLOW = "monitor.yml";

export default {
  // Nhịp chính của bot: Cloudflare Cron Trigger (0 * * * *, mỗi giờ) gọi lượt kiểm tra định kỳ.
  // Lịch "schedule" của GitHub rất hay bị bỏ/trễ hàng giờ nên chỉ dùng làm dự phòng.
  async scheduled(event, env, ctx) {
    const repo = env.GITHUB_REPO || DEFAULT_REPO;
    const r = await dispatch(env, repo, {});
    if (r.status !== 204) console.log("Cron dispatch lỗi", r.status, (await r.text()).slice(0, 300));
  },

  async fetch(request, env) {
    const url = new URL(request.url);
    const repo = env.GITHUB_REPO || DEFAULT_REPO;

    // Mở 1 lần trên trình duyệt: https://<worker>/setup?key=<WEBHOOK_SECRET>
    if (url.pathname === "/setup") {
      if (url.searchParams.get("key") !== env.WEBHOOK_SECRET) return new Response("Sai key", { status: 403 });
      const hook = await tg(env, "setWebhook", {
        url: `${url.origin}/telegram`, secret_token: env.WEBHOOK_SECRET,
        allowed_updates: ["message", "callback_query"], drop_pending_updates: true,
      });
      await tg(env, "setMyCommands", { commands: [
        { command: "menu", description: "Chọn thị trường để kiểm tra ngay" },
        { command: "all", description: "Kiểm tra tất cả thị trường" },
        { command: "id", description: "Xem Chat ID của cuộc trò chuyện này" },
      ] });
      return new Response(`setWebhook: ${JSON.stringify(hook)}`, { headers: { "content-type": "text/plain; charset=utf-8" } });
    }

    if (url.pathname !== "/telegram" || request.method !== "POST") return new Response("OK");
    if (request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.WEBHOOK_SECRET) return new Response("Forbidden", { status: 403 });

    const update = await request.json();
    try {
      if (update.message?.text) await onMessage(env, repo, update.message);
      else if (update.callback_query) await onButton(env, repo, update.callback_query);
    } catch (e) {
      console.log("Lỗi:", e && e.stack || e);
    }
    return new Response("OK"); // luôn trả 200 để Telegram không gửi lại
  },
};

function allowed(env, chatId) {
  return (env.ALLOWED_CHAT_IDS || "").split(",").map(s => s.trim()).filter(Boolean).includes(String(chatId));
}

async function onMessage(env, repo, msg) {
  const chatId = msg.chat.id;
  const cmd = msg.text.trim().split(/[\s@]/)[0].toLowerCase();
  if (cmd === "/id") return send(env, chatId, `Chat ID: <code>${chatId}</code>`);
  if (!["/menu", "/start", "/kiemtra", "/all"].includes(cmd)) return;
  if (!allowed(env, chatId)) return send(env, chatId, `⛔ Chat này chưa được phép dùng bot. Chat ID: <code>${chatId}</code>`);
  if (cmd === "/all") return startCheck(env, repo, chatId, "ALL", who(msg.from));
  const markets = await loadMarkets(repo);
  await send(env, chatId,
    "🛫 <b>Kiểm tra block \"Ưu đãi giá tốt mỗi ngày\"</b>\nBấm 1 thị trường để kiểm tra ngay, hoặc kiểm tra tất cả.\nKết quả + ảnh bằng chứng sẽ gửi vào đây sau khoảng 3–5 phút.",
    keyboard(markets));
}

async function onButton(env, repo, q) {
  const chatId = q.message?.chat?.id;
  if (!chatId || !allowed(env, chatId)) {
    return tg(env, "answerCallbackQuery", { callback_query_id: q.id, text: "Chat này chưa được phép dùng bot.", show_alert: true });
  }
  const m = /^chk:([A-Z]{2}|ALL)$/.exec(q.data || "");
  if (!m) return tg(env, "answerCallbackQuery", { callback_query_id: q.id });
  await tg(env, "answerCallbackQuery", { callback_query_id: q.id, text: m[1] === "ALL" ? "Đang kiểm tra tất cả…" : `Đang kiểm tra ${m[1]}…` });
  await startCheck(env, repo, chatId, m[1], who(q.from));
}

function dispatch(env, repo, inputs) {
  return fetch(`https://api.github.com/repos/${repo}/actions/workflows/${WORKFLOW}/dispatches`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`, Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "lowfare-telegram-menu",
    },
    body: JSON.stringify({ ref: "main", inputs }),
  });
}

async function startCheck(env, repo, chatId, code, by) {
  const r = await dispatch(env, repo, {
    markets: code === "ALL" ? "" : code, on_demand: "true", reply_chat: String(chatId), requested_by: by,
  });
  if (r.status === 204) {
    const what = code === "ALL" ? "<b>tất cả thị trường</b> (khoảng 10–15 phút)" : `<b>${code}</b> (khoảng 3–5 phút)`;
    return send(env, chatId, `⏳ Đã bắt đầu kiểm tra ${what}. Nếu bot đang có lượt kiểm tra định kỳ thì sẽ chờ lượt đó xong trước (thêm tối đa ~15 phút). Báo cáo kèm ảnh sẽ gửi tại đây.`);
  }
  console.log("Dispatch lỗi", r.status, (await r.text()).slice(0, 300)); // chỉ hiện trong log Cloudflare
  return send(env, chatId, `❌ Chưa bắt đầu kiểm tra được (mã lỗi ${r.status}). Vui lòng báo quản trị viên.`);
}

// Đọc danh sách thị trường từ markets.yml trong repo (public), để menu luôn khớp cấu hình.
async function loadMarkets(repo) {
  const r = await fetch(`https://raw.githubusercontent.com/${repo}/main/markets.yml`, { cf: { cacheTtl: 300 } });
  const text = await r.text();
  const out = [];
  for (const line of text.split("\n")) {
    if (!/^\s*-\s*\{.*code:/.test(line)) continue;
    const get = k => {
      const m = new RegExp(`\\b${k}:\\s*(?:"([^"]*)"|([^,}]*))`).exec(line);
      return m ? (m[1] ?? m[2] ?? "").trim() : "";
    };
    const code = get("code"), name = get("name"), nord = get("nord_country"), enabled = get("enabled");
    if (code && enabled !== "false" && nord) out.push({ code, name });
  }
  return out;
}

function keyboard(markets) {
  const rows = [];
  for (let i = 0; i < markets.length; i += 3) {
    rows.push(markets.slice(i, i + 3).map(m => ({ text: `${flag(m.code)} ${m.name}`, callback_data: `chk:${m.code}` })));
  }
  rows.push([{ text: "🔎 Kiểm tra tất cả + báo cáo", callback_data: "chk:ALL" }]);
  return { inline_keyboard: rows };
}

const flag = cc => String.fromCodePoint(...[...cc].map(c => 0x1f1e6 + c.charCodeAt(0) - 65));
const who = u => (u && ([u.first_name, u.last_name].filter(Boolean).join(" ") || u.username)) || "";
const esc = s => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

function send(env, chatId, text, reply_markup) {
  return tg(env, "sendMessage", { chat_id: chatId, text, parse_mode: "HTML", disable_web_page_preview: true, ...(reply_markup ? { reply_markup } : {}) });
}

async function tg(env, method, body) {
  const r = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
  });
  return r.json();
}
