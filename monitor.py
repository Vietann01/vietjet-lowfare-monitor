"""Bot giám sát block lowfare ("Ưu đãi") trên trang chủ vietjetair.com theo từng thị trường.

Hai lệnh:
  python monitor.py check --market VN [--proxy http://127.0.0.1:8801] --out results
  python monitor.py alert --results results --state state/state.json

`check` mở trang bằng Chromium (qua proxy VPN của nước đó), chấm các điều kiện sự cố,
ghi results/<CODE>.json và ảnh results/<CODE>.png.
`alert` đọc mọi kết quả, so với lần chạy trước (state.json) và gửi Telegram khi cần.

Không in IP, mật khẩu hay token ra log: repo này public.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

import requests
import yaml

SITE = "https://www.vietjetair.com"
BOT_UA_SUFFIX = " VietjetLowfareMonitor/1.0"
# Thẻ deal: link đặt vé do widget Leadr sinh ra, có đủ 2 tham số này.
CARD_SELECTOR = 'a[href*="departAirport="][href*="refCode="]'
PRICE_RE = re.compile(r"([\d][\d.,\s]*)\s*([A-Z]{3})\b|([A-Z]{3})\s*([\d][\d.,\s]*)")
LEADR_API = "useleadr.com/api/widget-home"

# Lượt này KHÔNG kiểm tra được website (lỗi VPN hoặc lỗi của chính bot): không kết luận gì về website.
NOT_CHECKED = {"vpn", "bot_error"}
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}
SEVERITY_VI = {"critical": "NGHIÊM TRỌNG", "high": "CAO", "medium": "TRUNG BÌNH", "low": "THẤP"}

ROOT = Path(__file__).resolve().parent


# ---------------------------------------------------------------- config
def load_config(path: Path | None = None) -> dict:
    cfg = yaml.safe_load((path or ROOT / "markets.yml").read_text(encoding="utf-8"))
    defaults = cfg.get("defaults", {})
    markets = {}
    for m in cfg["markets"]:
        merged = {**defaults, **m}
        markets[m["code"]] = merged
    return {"defaults": defaults, "markets": markets}


def parse_price(text: str) -> tuple[float | None, str | None]:
    m = PRICE_RE.search(text or "")
    if not m:
        return None, None
    num, cur = (m.group(1), m.group(2)) if m.group(1) else (m.group(4), m.group(3))
    digits = re.sub(r"[^\d]", "", num)
    # Giá có phần thập phân ("1,234.50 USD"): bỏ 2 số cuối nếu dấu cuối là phân cách thập phân.
    if re.search(r"[.,]\d{2}\s*$", num.strip()) and not re.search(r"[.,]\d{3}\s*$", num.strip()):
        value = float(digits) / 100
    else:
        value = float(digits) if digits else None
    return value, cur


# ---------------------------------------------------------------- check
def exit_country(context) -> list[str]:
    """Quốc gia của IP thoát ra theo vài dịch vụ định vị (qua cùng proxy). Không trả về IP.
    Các dịch vụ có thể không thống nhất (nhất là server "ảo" của NordVPN), nên trả về tất cả."""
    found = []
    for url, key in (("https://ipinfo.io/json", "country"), ("https://ipapi.co/json/", "country_code"),
                     ("https://www.cloudflare.com/cdn-cgi/trace", "loc")):
        try:
            r = context.request.get(url, timeout=15000)
            if not r.ok:
                continue
            if key == "loc":
                m = re.search(r"^loc=([A-Z]{2})$", r.text(), re.M)
                c = m.group(1) if m else ""
            else:
                c = (r.json().get(key) or "").upper()
            if c and c not in found:
                found.append(c)
        except Exception:
            continue
    return found


COOKIE_WORDS = re.compile(r"(accept all|allow all|accept|agree|chấp nhận|đồng ý|すべて.*許可|許可|同意|모두 허용|수락|동의|ยอมรับ|接受|全部允許|允许|принять|souhlas|přijmout)", re.I)


def dismiss_cookies(page) -> None:
    """Đóng banner cookie để không che ảnh bằng chứng: bấm nút "chấp nhận", nếu không được thì ẩn banner."""
    try:
        btns = page.locator("button, a[role=button], [role=button]")
        best = None
        for i in range(min(btns.count(), 200)):
            b = btns.nth(i)
            try:
                if not b.is_visible():
                    continue
                t = (b.inner_text(timeout=500) or "").strip()
            except Exception:
                continue
            if t and len(t) < 40 and COOKIE_WORDS.search(t):
                # Ưu tiên nút "chấp nhận tất cả".
                if best is None or re.search(r"(all|tất cả|すべて|모두|全部)", t, re.I):
                    best = b
        if best is not None:
            best.click(timeout=3000)
            page.wait_for_timeout(500)
    except Exception:
        pass
    # Dự phòng: ẩn các khung cố định có chữ "cookie" (mọi ngôn ngữ phổ biến).
    try:
        _hide_cookie_banners(page)
    except Exception:
        pass


def _hide_cookie_banners(page) -> None:
    page.evaluate(r"""() => {
        const re = /(cookie|クッキー|쿠키|คุกกี้|cookies|файлы cookie)/i;
        for (const el of document.querySelectorAll('body *')) {
            const st = getComputedStyle(el);
            if ((st.position === 'fixed' || st.position === 'sticky') && re.test(el.innerText || '') && el.offsetHeight < innerHeight * 0.8)
                el.style.setProperty('display', 'none', 'important');
        }
    }""")


def scroll_page(page) -> None:
    """Cuộn dần xuống cuối trang rồi lên lại, để các phần tải lười (lazy) như block deal kịp hiện.
    Trang có thể tự chuyển hướng/tải lại giữa chừng (gặp ở TH): chờ trang mới tải xong rồi cuộn lại 1 lần."""
    for attempt in range(2):
        try:
            _scroll(page)
            return
        except Exception:
            if attempt:
                return
            try:
                page.wait_for_load_state("domcontentloaded", timeout=15000)
                page.wait_for_timeout(1500)
            except Exception:
                return


def _scroll(page) -> None:
    page.evaluate("""async () => {
        const step = innerHeight * 0.8;
        for (let y = 0; y < document.body.scrollHeight; y += step) { scrollTo(0, y); await new Promise(r => setTimeout(r, 250)); }
        scrollTo(0, 0);
    }""")


def block_screenshot(page, path: str) -> bool:
    """Chụp vùng block deal giống người xem thấy: tiêu đề + mô tả + các thẻ deal + nút chuyển trang.
    Không dựa vào chữ tiêu đề (mỗi ngôn ngữ một khác) mà dựa vào vị trí quanh các thẻ deal."""
    page.evaluate("() => scrollTo(0, 0)")
    box = page.evaluate("""sel => {
        const cards = [...document.querySelectorAll(sel)].filter(a => a.offsetWidth && a.offsetHeight);
        if (!cards.length) return null;
        // Thẻ deal của trang đầu carousel (đang nằm trong khung nhìn theo chiều ngang).
        const r0 = cards.map(c => c.getBoundingClientRect());
        const shown = r0.filter(r => r.right > 0 && r.left < innerWidth);
        const rs = shown.length ? shown : r0;
        const top = Math.min(...rs.map(r => r.top)), bottom = Math.max(...rs.map(r => r.bottom));
        let left = Math.min(...rs.map(r => r.left)), right = Math.max(...rs.map(r => r.right));
        // Section chứa block: tổ tiên chung của thẻ deal, leo lên tới khi có chữ nằm phía trên thẻ (tiêu đề).
        let sec = cards[0];
        while (sec.parentElement && !cards.every(c => sec.contains(c))) sec = sec.parentElement;
        const hasTitle = el => [...el.querySelectorAll('*')].some(e => e.children.length === 0 &&
              (e.textContent || '').trim().length > 2 && e.getBoundingClientRect().bottom <= top + 2 &&
              e.getBoundingClientRect().height > 0);
        for (let i = 0; i < 6 && sec.parentElement && sec.parentElement !== document.body && !hasTitle(sec); i++) sec = sec.parentElement;
        const s = sec.getBoundingClientRect();
        const y0 = Math.max(s.top, top - 320), y1 = Math.min(Math.max(s.bottom, bottom + 90), bottom + 140);
        left = Math.max(0, Math.min(left, s.left) - 16); right = Math.min(innerWidth, Math.max(right, s.right) + 16);
        // Ẩn header dính, thanh đặt vé nổi, nút cookie... để không che block.
        for (const el of document.querySelectorAll('body *')) {
            const p = getComputedStyle(el).position;
            if ((p === 'fixed' || p === 'sticky') && !el.contains(cards[0])) el.style.setProperty('visibility', 'hidden', 'important');
        }
        return {x: left + scrollX, y: y0 + scrollY, width: right - left, height: y1 - y0};
    }""", CARD_SELECTOR)
    if not box:
        return False
    # Cuộn tới block để ảnh trong thẻ (tải lười) kịp hiện rồi mới chụp.
    page.evaluate("y => scrollTo(0, Math.max(0, y - 100))", box["y"])
    page.wait_for_timeout(2500)
    page.evaluate("""sel => { const c = document.querySelector(sel);
        for (const el of document.querySelectorAll('body *')) {
            const p = getComputedStyle(el).position;
            if ((p === 'fixed' || p === 'sticky') && !(c && el.contains(c))) el.style.setProperty('visibility', 'hidden', 'important');
        } }""", CARD_SELECTOR)
    page.screenshot(path=path, full_page=True, clip=box, quality=85)
    return True


def run_check(market: dict, proxy: str | None, out_dir: Path, headless: bool = True) -> dict:
    from playwright.sync_api import sync_playwright, TimeoutError as PwTimeout

    code = market["code"]
    url = SITE + market.get("path", "/")
    out_dir.mkdir(parents=True, exist_ok=True)
    shot = out_dir / f"{code}.jpg"
    result = {
        "market": code,
        "name": market.get("name", code),
        "url": url,
        "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "expect_lowfare": market.get("expect_lowfare", True),
        "exit_country": None,
        "vpn_ok": None,
        "http_status": None,
        "api": {"calls": 0, "statuses": [], "country_param": None},
        "cards": [],
        "block_seconds": None,
        "issues": [],
        "screenshot": None,
    }

    def issue(kind: str, severity: str, detail: str):
        result["issues"].append({"kind": kind, "severity": severity, "detail": detail})

    launch = {"headless": headless}
    if os.environ.get("CHROME_PATH"):
        launch["executable_path"] = os.environ["CHROME_PATH"]
    if proxy:
        launch["proxy"] = {"server": proxy}

    with sync_playwright() as p:
        browser = p.chromium.launch(**launch)
        probe = browser.new_page()
        base_ua = probe.evaluate("navigator.userAgent").replace("HeadlessChrome", "Chrome")
        probe.close()
        context = browser.new_context(
            user_agent=base_ua + BOT_UA_SUFFIX,
            viewport={"width": 1366, "height": 900},
        )
        try:
            # 1) Xác minh VPN: IP thoát ra phải đúng nước.
            # Nếu các dịch vụ định vị không thấy đúng nước thì vẫn mở trang, rồi tin theo nước mà
            # chính website nhận diện (tham số country của API Leadr) ở bước 3.
            if proxy:
                seen = exit_country(context)
                result["exit_country"] = ",".join(seen) or None
                result["vpn_ok"] = code in seen

            page = context.new_page()
            # Chỉ chặn video cho nhẹ; ảnh/font phải tải để ảnh bằng chứng giống trang thật.
            page.route(re.compile(r".*\.(mp4|webm)(\?.*)?$"), lambda r: r.abort())

            def on_response(resp):
                if LEADR_API in resp.url:
                    result["api"]["calls"] += 1
                    result["api"]["statuses"].append(resp.status)
                    m = re.search(r"[?&]country=([A-Z]{2})", resp.url)
                    if m:
                        result["api"]["country_param"] = m.group(1)
                    # Số deal API trả về: phân biệt "đối tác không trả deal" với "trang không vẽ block".
                    try:
                        def biggest_list(x):
                            if isinstance(x, list):
                                return len(x)
                            if isinstance(x, dict):
                                return max([biggest_list(v) for v in x.values()] or [0])
                            return 0
                        n = biggest_list(resp.json())
                        result["api"]["items"] = n
                    except Exception:
                        n = None
                    q = dict(re.findall(r"[?&](country|currency|locale)=([^&]*)", resp.url))
                    result["api"].setdefault("log", []).append(
                        f"{resp.status} country={q.get('country', '?')} currency={q.get('currency', '?')} locale={q.get('locale', '?')} items={n}")

            page.on("response", on_response)

            t0 = time.monotonic()
            try:
                resp = page.goto(url, wait_until="domcontentloaded", timeout=market["page_timeout_seconds"] * 1000)
                result["http_status"] = resp.status if resp else None
            except PwTimeout:
                issue("page_down", "critical", f"Trang không tải được sau {market['page_timeout_seconds']} giây.")
                return result
            except Exception as e:  # lỗi mạng, DNS...
                msg = re.sub(r"\b\d{1,3}(\.\d{1,3}){3}\b", "x.x.x.x", str(e).splitlines()[0] if str(e) else "")[:120]
                issue("page_down", "critical", f"Lỗi khi mở trang: {type(e).__name__} {msg}".strip() + ".")
                return result

            if result["http_status"] and result["http_status"] >= 400:
                issue("page_down", "critical", f"Trang trả mã HTTP {result['http_status']}.")

            # 2) Đóng banner cookie, cuộn trang cho block tải lười kịp hiện, rồi chờ block deal.
            page.wait_for_timeout(1500)
            dismiss_cookies(page)
            scroll_page(page)
            found = True
            try:
                page.wait_for_selector(CARD_SELECTOR, timeout=20000)
                result["block_seconds"] = round(time.monotonic() - t0, 1)
            except PwTimeout:
                found = False
            # Chờ số thẻ deal ổn định (block có thể render dần), tối đa ~8 giây.
            last, stable = -1, 0
            for _ in range(16):
                page.wait_for_timeout(500)
                n = page.locator(CARD_SELECTOR).count()
                stable = stable + 1 if n == last else 0
                last = n
                if found and stable >= 3:
                    break

            cards = page.eval_on_selector_all(
                CARD_SELECTOR,
                """els => els.map(a => {
                    const u = new URL(a.href);
                    const spans = [...a.querySelectorAll('span')].filter(s => s.children.length === 0).map(s => s.textContent.trim()).filter(Boolean);
                    return {from: u.searchParams.get('departAirport'), to: u.searchParams.get('arrivalAirport'),
                            currency_param: u.searchParams.get('currency'), lang: u.searchParams.get('languageCode'),
                            text: spans.join(' | '), visible: !!(a.offsetWidth || a.offsetHeight)};
                })""",
            )
            for c in cards:
                c["price"], c["price_currency"] = parse_price(c["text"])
            if not cards:
                # Chẩn đoán: block không có thẻ theo selector chuẩn -> đếm các dạng link khác có thể là thẻ deal.
                result["diag"] = page.evaluate("""() => ({
                    depart: document.querySelectorAll('a[href*="departAirport="]').length,
                    refcode: document.querySelectorAll('a[href*="refCode="]').length,
                    leadr: document.querySelectorAll('[class*="leadr" i], [id*="leadr" i]').length,
                    swiper: document.querySelectorAll('.swiper-slide').length,
                    url: location.pathname + location.search.replace(/[?&](token|key)=[^&]*/gi, ''),
                })""")
            result["cards"] = cards
            visible = [c for c in cards if c["visible"]]

            # 3) API Leadr.
            cp = result["api"]["country_param"]
            if proxy and not result["vpn_ok"]:
                if cp == code:
                    result["vpn_ok"] = True  # website nhận đúng nước, dù dịch vụ định vị nói khác
                else:
                    issue("vpn", "low", f"VPN ra nước {result['exit_country'] or 'không rõ'} (website nhận {cp or 'không rõ'}), "
                                        f"không phải {code}. Bỏ qua kiểm tra website lượt này.")
                    return result
            bad = [s for s in result["api"]["statuses"] if s >= 400]
            if bad:
                issue("api_error", "high", f"API Leadr widget-home trả lỗi {sorted(set(bad))}.")
            if cp and cp != code:
                issue("geo_mismatch", "medium", f"Website nhận diện thị trường là {cp}, không phải {code}.")

            # 4) Chấm theo kỳ vọng hiển thị.
            if market.get("expect_lowfare", True):
                if not found or not visible:
                    issue("block_missing", "critical", "Không thấy block lowfare trên trang chủ.")
                elif len(visible) < market["min_cards"]:
                    issue("block_few", "high", f"Block chỉ có {len(visible)} deal (tối thiểu {market['min_cards']}).")
                for c in visible:
                    route = f"{c['from']}-{c['to']}"
                    if c["price"] is None or c["price"] <= 0:
                        issue("price_invalid", "high", f"Chặng {route}: giá không hợp lệ ({c['text'][:80]}).")
                    exp = (market.get("expected_currency") or "").strip()
                    if exp and c["price_currency"] and c["price_currency"] != exp:
                        issue("currency_wrong", "medium", f"Chặng {route}: hiển thị {c['price_currency']}, cần {exp}.")
                    if c["price_currency"] and c["currency_param"] and c["price_currency"] != c["currency_param"]:
                        issue("currency_mismatch", "medium", f"Chặng {route}: giá ghi {c['price_currency']} nhưng link đặt vé dùng {c['currency_param']}.")
                if result["block_seconds"] and result["block_seconds"] > market["slow_seconds"]:
                    issue("slow", "low", f"Block hiện sau {result['block_seconds']} giây (ngưỡng {market['slow_seconds']}).")
            else:
                if visible:
                    issue("shown_restricted", "critical", f"Block lowfare ĐANG HIỆN {len(visible)} deal ở thị trường không được phép hiển thị.")

            if True:  # luôn chụp: dùng cho cảnh báo và cho báo cáo sáng
                # Ảnh bằng chứng: chụp đúng block deal; không có block thì chụp toàn trang.
                dismiss_cookies(page)
                try:
                    ok = block_screenshot(page, str(shot))
                except Exception:
                    ok = False
                if not ok:
                    h = min(page.evaluate("document.documentElement.scrollHeight"), 6000)
                    page.screenshot(path=str(shot), full_page=True, quality=70,
                                    clip={"x": 0, "y": 0, "width": 1366, "height": h})
                result["screenshot"] = str(shot)
        finally:
            context.close()
            browser.close()
    return result


# ---------------------------------------------------------------- alert
def telegram(method: str, data: dict, files: dict | None = None) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print(f"[telegram tắt] {method}: {data.get('text') or data.get('caption') or ''}")
        return True  # đang tắt (benchtest/chạy thử): coi như đã gửi, không thử cách gửi khác
    data = {**data, "chat_id": chat, "parse_mode": "HTML"}
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/{method}", data=data, files=files, timeout=30)
        if not r.ok:
            print(f"Telegram lỗi HTTP {r.status_code}", file=sys.stderr)
        return r.ok
    except requests.RequestException as e:
        print(f"Telegram lỗi: {type(e).__name__}", file=sys.stderr)
        return False


def send(text: str, photo: str | None = None):
    if photo and Path(photo).exists() and len(text) > 1000:
        # Chú thích ảnh tối đa 1024 ký tự: ảnh kèm phần đầu, phần còn lại gửi tin riêng.
        cut = text.rfind("\n", 0, 1000)
        cut = cut if cut > 0 else 1000
        send(text[:cut], photo)
        telegram("sendMessage", {"text": text[cut:].strip(), "disable_web_page_preview": "true"})
        return
    if photo and Path(photo).exists():
        with open(photo, "rb") as f:
            if telegram("sendPhoto", {"caption": text}, {"photo": f}):
                return
        with open(photo, "rb") as f:  # ảnh quá dài/lớn cho sendPhoto: gửi dạng file
            if telegram("sendDocument", {"caption": text}, {"document": f}):
                return
    telegram("sendMessage", {"text": text, "disable_web_page_preview": "true"})


def send_album(items: list[tuple[str, str]]):
    """Gửi nhiều ảnh (đường dẫn, chú thích) thành album Telegram, 10 ảnh mỗi album."""
    for k in range(0, len(items), 10):
        chunk = items[k:k + 10]
        media, files = [], {}
        for j, (path, cap) in enumerate(chunk):
            files[f"p{j}"] = open(path, "rb")
            media.append({"type": "photo", "media": f"attach://p{j}", "caption": cap[:1000]})
        try:
            ok = telegram("sendMediaGroup", {"media": json.dumps(media, ensure_ascii=False)}, files)
        finally:
            for f in files.values():
                f.close()
        if not ok:  # ảnh lỗi (quá lớn...): gửi từng ảnh riêng
            for path, cap in chunk:
                send(esc(cap), path)


def esc(s: str) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def vn_time(iso: str) -> str:
    t = dt.datetime.fromisoformat(iso).astimezone(dt.timezone(dt.timedelta(hours=7)))
    return t.strftime("%H:%M %d/%m")


def site_issues(res: dict) -> list[dict]:
    return [i for i in res["issues"] if i["kind"] not in NOT_CHECKED]


def market_status(r: dict) -> tuple[str, str]:
    """(nhóm, mô tả) của 1 kết quả: nhóm là ok / bad / vpn."""
    if any(i["kind"] in NOT_CHECKED for i in r["issues"]):
        return "vpn", "⚠️ Lỗi VPN/bot, chưa kiểm tra được website"
    det = [i["detail"] for i in site_issues(r)]
    n = len([c for c in r.get("cards", []) if c.get("visible")])
    return ("bad" if det else "ok"), f"{n} deal – " + (("🔴 " + " ".join(det))[:600] if det else "✅ OK")


def routes_lines(r: dict, limit: int = 12) -> list[str]:
    """Các chặng thấy trong block, dạng: "SGN-VII Một chiều | Tp. Hồ Chí Minh | Vinh | 490,000 VND"."""
    cards = [c for c in r.get("cards", []) if c.get("visible")]
    out = [f"✈️ {c.get('from')}-{c.get('to')} {(c.get('text') or '').strip()[:90]}" for c in cards[:limit]]
    if len(cards) > limit:
        out.append(f"… và {len(cards) - limit} chặng khác")
    return out


def report_album(results: list[dict]) -> list[tuple[str, str]]:
    items = []
    for r in results:
        if r.get("screenshot") and Path(r["screenshot"]).exists():
            cap = f"{r['name']} ({r['market']}): {market_status(r)[1]}"
            routes = routes_lines(r)
            if routes:
                cap += "\n" + "\n".join(routes)
            items.append((r["screenshot"], cap[:1000]))
    return items


def run_report(results_dir: Path, requested_by: str = "") -> None:
    """Báo cáo theo yêu cầu (bấm nút trong Telegram): gửi ngay tình trạng + ảnh, không đụng trạng thái cảnh báo."""
    results = [json.loads(f.read_text()) for f in sorted(results_dir.glob("*.json"))]
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=7)))
    groups = {"ok": [], "bad": [], "vpn": []}
    for r in results:
        groups[market_status(r)[0]].append(r)
    lines = [f"📋 <b>Báo cáo kiểm tra lúc {now.strftime('%H:%M %d/%m')}</b> (giờ VN) – báo cáo theo yêu cầu, không phải cảnh báo tự động"
             + (f" – theo yêu cầu của {esc(requested_by)}" if requested_by else ""),
             f"{len(results)} thị trường: ✅ {len(groups['ok'])} OK · 🔴 {len(groups['bad'])} sự cố · ⚠️ {len(groups['vpn'])} lỗi VPN"]
    if groups["bad"]:
        lines.append("\n<b>Cần điều chỉnh:</b>")
        for r in groups["bad"]:
            lines.append(f"🔴 <b>{esc(r['name'])} ({r['market']})</b> – {esc(r['url'])}")
            lines += [f"   • {esc(i['detail'])}" for i in site_issues(r)[:6]]
            lines += [f"   {esc(x)}" for x in routes_lines(r)]
    if groups["ok"]:
        lines.append("\n<b>✅ Bình thường:</b>")
        for r in groups["ok"]:
            n = len([c for c in r.get("cards", []) if c.get("visible")])
            lines.append(f"✅ <b>{esc(r['name'])} ({r['market']})</b> – {n} deal")
            lines += [f"   {esc(x)}" for x in routes_lines(r)]
    if groups["vpn"]:
        lines.append("⚠️ Chưa kiểm tra được (lỗi VPN/bot): " + ", ".join(r["market"] for r in groups["vpn"]))
    msg = ""
    for ln in lines:  # tách theo dòng, mỗi tin < 4096 ký tự
        if len(msg) + len(ln) > 3800:
            telegram("sendMessage", {"text": msg, "disable_web_page_preview": "true"}); msg = ""
        msg += ln + "\n"
    if msg:
        telegram("sendMessage", {"text": msg, "disable_web_page_preview": "true"})
    send_album(report_album(results))


# ---------------------------------------------------------------- cảnh báo tự động (gộp theo lượt)
ALERT_TAG = "CẢNH BÁO TỰ ĐỘNG"
BAR = "━━━━━━━━━━━━━━━━"


def send_lines(lines: list[str]) -> None:
    """Gửi nhiều dòng, tự tách tin dưới giới hạn 4096 ký tự của Telegram."""
    msg = ""
    for ln in lines:
        if msg and len(msg) + len(ln) > 3800:
            telegram("sendMessage", {"text": msg, "disable_web_page_preview": "true"}); msg = ""
        msg += ln + "\n"
    if msg.strip():
        telegram("sendMessage", {"text": msg, "disable_web_page_preview": "true"})


def fmt_minutes(mins: int) -> str:
    return f"{mins // 60} giờ {mins % 60} phút" if mins >= 60 else f"{mins} phút"


def incident_block(res: dict, serious: list[dict], since: str, now: dt.datetime) -> list[str]:
    worst = min(serious, key=lambda i: SEVERITY_ORDER[i["severity"]])["severity"]
    mins = max(0, int((now - dt.datetime.fromisoformat(since)).total_seconds() // 60))
    n = len([c for c in res.get("cards", []) if c.get("visible")])
    out = [f"🔴 <b>{esc(res['name'])} ({res['market']})</b> · mức {SEVERITY_VI[worst]}",
           f"   Từ {vn_time(since)}" + (f" (đã {fmt_minutes(mins)})" if mins else "") + f" · {esc(res['url'])}"]
    out += [f"   • {esc(i['detail'])}" for i in serious[:6]]
    routes = routes_lines(res, limit=6)
    out += [f"   Đang hiện {n} chặng:"] + [f"   {esc(x)}" for x in routes] if routes else ["   Không có chặng nào hiển thị."]
    return out


def send_alerts(now: dt.datetime, new_inc, reminders, recovered, minors, vpn_lost) -> None:
    """Mỗi loại 1 tin (kèm 1 album ảnh), mở đầu bằng nhãn CẢNH BÁO TỰ ĐỘNG để phân biệt với báo cáo theo yêu cầu."""
    when = now.astimezone(dt.timezone(dt.timedelta(hours=7))).strftime("%H:%M %d/%m")
    for items, icon, title, cap_icon in ((new_inc, "🚨🚨🚨", "SỰ CỐ MỚI", "🚨"),
                                         (reminders, "⏰⏰⏰", "CHƯA KHẮC PHỤC", "⏰")):
        if not items:
            continue
        lines = [f"{icon} <b>{ALERT_TAG} – {title}</b> {icon}",
                 f"🕐 {when} (giờ VN) · {len(items)} thị trường: " + ", ".join(r["market"] for r, _, _ in items), BAR]
        for res, serious, since in items:
            lines += incident_block(res, serious, since, now) + [""]
        lines += [BAR, "👉 Đề nghị báo các bên liên quan xử lý. Ảnh bằng chứng ở album ngay dưới."]
        send_lines(lines)
        send_album([(r["screenshot"], f"{cap_icon} {title} – {r['name']} ({r['market']}): "
                     + " ".join(i["detail"] for i in serious[:2]))
                    for r, serious, _ in items if r.get("screenshot") and Path(r["screenshot"]).exists()])
    if recovered:
        lines = [f"✅ <b>{ALERT_TAG} – ĐÃ HỒI PHỤC</b>", f"🕐 {when} (giờ VN)", BAR]
        lines += [f"✅ <b>{esc(r['name'])} ({r['market']})</b>: hiển thị bình thường trở lại, sự cố kéo dài khoảng {fmt_minutes(m)}."
                  for r, m in recovered]
        send_lines(lines)
    if minors:
        lines = [f"ℹ️ <b>{ALERT_TAG} – LƯU Ý NHẸ</b> (không cần xử lý gấp)", f"🕐 {when} (giờ VN)"]
        lines += [f"• {esc(r['name'])} ({r['market']}): {esc(i['detail'])}" for r, i in minors]
        send_lines(lines)
    if vpn_lost:
        send_lines([f"⚠️ <b>{ALERT_TAG} – BOT CHƯA KIỂM TRA ĐƯỢC</b>",
                    "3 lượt liền không kết nối được VPN đúng nước (lỗi phía bot, không phải lỗi website): "
                    + ", ".join(f"{esc(r['name'])} ({r['market']})" for r in vpn_lost)])


# ---------------------------------------------------------------- log trạng thái + báo cáo 8h sáng
VN_TZ = dt.timezone(dt.timedelta(hours=7))
HISTORY_HOURS = 26
KIND_VI = {"block_missing": "Mất block", "page_down": "Trang không tải được", "shown_restricted": "Block hiện ở nước bị cấm",
           "api_error": "API Leadr lỗi", "price_invalid": "Giá không hợp lệ", "currency_wrong": "Sai tiền tệ",
           "currency_mismatch": "Sai tiền tệ", "geo_mismatch": "Website nhận sai thị trường"}


def record_history(state: dict, results_dir: Path, now: dt.datetime) -> None:
    """Mỗi lượt ghi trạng thái từng nước: ok / bad (kèm loại lỗi, số deal) / na (chưa kiểm tra được)."""
    cfg = load_config()
    entry = {"t": now.isoformat(timespec="seconds"), "m": {}}
    for f in sorted(results_dir.glob("*.json")):
        r = json.loads(f.read_text())
        if any(i["kind"] in NOT_CHECKED for i in r["issues"]):
            entry["m"][r["market"]] = {"s": "na"}
            continue
        serious = [i for i in site_issues(r) if SEVERITY_ORDER[i["severity"]] <= SEVERITY_ORDER["medium"]]
        if serious:
            entry["m"][r["market"]] = {"s": "bad", "k": sorted({i["kind"] for i in serious}),
                                       "n": len([c for c in r.get("cards", []) if c.get("visible")]),
                                       "min": cfg["markets"].get(r["market"], {}).get("min_cards", 3)}
        else:
            entry["m"][r["market"]] = {"s": "ok"}
    hist = state.setdefault("history", [])
    hist.append(entry)
    cut = now - dt.timedelta(hours=HISTORY_HOURS)
    state["history"] = [h for h in hist if dt.datetime.fromisoformat(h["t"]) >= cut]


def issue_label(e: dict) -> str:
    if "block_few" in e.get("k", []) and "block_missing" not in e.get("k", []):
        return f"Chỉ có {e.get('n', '?')} deal"
    return ", ".join(dict.fromkeys(KIND_VI.get(k, k) for k in e.get("k", []))) or "Lỗi"


def fmt_span(a: dt.datetime, b: dt.datetime | None, now: dt.datetime) -> str:
    a, end = a.astimezone(VN_TZ), (b or now).astimezone(VN_TZ)
    mins = max(0, int((end - a).total_seconds() // 60))
    dur = fmt_minutes(mins).replace(" 0 phút", "")
    if b is None:
        return f"{a:%H:%M %d/%m} → hiện tại · {dur}"
    if a.date() == end.date():
        return f"{a:%H:%M} → {end:%H:%M %d/%m} · {dur}"
    return f"{a:%H:%M %d/%m} → {end:%H:%M %d/%m} · {dur}"


def market_timeline(hist: list[dict], code: str):
    """Trả về (các khoảng lỗi [(bắt đầu, kết thúc|None, nhãn)], số lượt ok, số lượt na, trạng thái cuối đã biết).
    Lượt "na" (lỗi VPN) không tính là ổn và không cắt khoảng lỗi: chỉ lượt "ok" mới kết thúc khoảng lỗi."""
    spans, cur, ok, na, last = [], None, 0, 0, None
    for h in hist:
        e = h["m"].get(code)
        if not e:
            continue
        t = dt.datetime.fromisoformat(h["t"])
        if e["s"] == "na":
            na += 1
            continue
        last = e["s"]
        if e["s"] == "bad":
            if cur is None:
                cur = [t, None, issue_label(e)]
            else:
                cur[2] = issue_label(e)
        else:
            ok += 1
            if cur is not None:
                cur[1] = t
                spans.append(tuple(cur)); cur = None
    if cur is not None:
        spans.append(tuple(cur))
    return spans, ok, na, last


def daily_report_lines(state: dict, cfg: dict, now: dt.datetime) -> list[str]:
    vn_now = now.astimezone(VN_TZ)
    start = vn_now.replace(hour=8, minute=0, second=0, microsecond=0)
    if start > vn_now:
        start -= dt.timedelta(days=1)
    if (vn_now - start) < dt.timedelta(hours=12):  # báo cáo sáng: khoảng 08:00 hôm trước -> 08:00 hôm nay
        start -= dt.timedelta(days=1)
    hist = [h for h in state.get("history", []) if dt.datetime.fromisoformat(h["t"]) >= start]
    first = dt.datetime.fromisoformat(hist[0]["t"]).astimezone(VN_TZ) if hist else vn_now
    from_txt = f"{start:%H:%M %d/%m}"
    if first - start > dt.timedelta(minutes=70):  # chưa đủ log (ngày đầu triển khai, hoặc bot ngừng chạy)
        from_txt = f"{first:%H:%M %d/%m} (bắt đầu có log)"
    enabled = [c for c, m in cfg["markets"].items() if m.get("enabled", True) and m.get("nord_country")]
    names = {c: cfg["markets"][c].get("name", c) for c in enabled}
    red, yellow, green, grey = [], [], [], []
    for code in enabled:
        spans, ok, na, last = market_timeline(hist, code)
        if last is None:
            grey.append((code, na))
        elif last == "bad":
            red.append((code, spans, na))
        elif spans:
            yellow.append((code, spans, na))
        else:
            green.append((code, na))
    total = len(hist)
    lines = [f"📋 <b>BÁO CÁO TỔNG HỢP 8H SÁNG – {vn_now:%d/%m}</b>",
             f"🕐 Từ {from_txt} đến {vn_now:%H:%M %d/%m} (giờ VN)", BAR,
             f"Theo dõi {len(enabled)} thị trường · {total} lượt kiểm tra",
             f"🔴 Đang lỗi: {len(red)}    🟡 Đã hồi phục: {len(yellow)}",
             f"🟢 Ổn định: {len(green)}    ⚪ Chưa kiểm tra được: {len(grey)}"]
    k = 0
    if red:
        lines += ["", "🔴 <b>ĐANG LỖI – CẦN XỬ LÝ</b>"]
        for code, spans, na in red:
            k += 1
            lines.append(f"{k}. {esc(names[code])} ({code}) – {esc(spans[-1][2])}")
            if len(spans) > 1:
                lines.append(f"   Đã lỗi {len(spans)} lần trong kỳ:")
            lines += [f"   {fmt_span(a, b, now)}" for a, b, _ in spans]
            if na:
                lines.append(f"   ({na} lượt chưa kiểm tra được do lỗi VPN)")
    if yellow:
        lines += ["", "🟡 <b>ĐÃ HỒI PHỤC TRONG KỲ</b>"]
        for code, spans, na in yellow:
            k += 1
            tot = sum(int(((b or now) - a).total_seconds() // 60) for a, b, _ in spans)
            head = f"{k}. {esc(names[code])} ({code}) – {esc(spans[-1][2])}"
            if len(spans) > 1:
                head += f" · {len(spans)} lần, tổng {fmt_minutes(tot).replace(' 0 phút', '')}"
            lines.append(head)
            lines += [f"   {fmt_span(a, b, now)}" for a, b, _ in spans]
    if green:
        lines += ["", "🟢 <b>ỔN ĐỊNH</b>", ", ".join(c for c, _ in green)]
        partial = [f"{c} ({na}/{total})" for c, na in green if na]
        if partial:
            lines.append("Có lượt chưa kiểm tra được (lỗi VPN): " + ", ".join(partial))
    if grey:
        lines += ["", "⚪ <b>CHƯA KIỂM TRA ĐƯỢC</b> (lỗi VPN)"]
        lines += [f"{esc(names[c])} ({c}) – " + (f"{na}/{total} lượt" if na else "chưa có dữ liệu") for c, na in grey]
    lines += [BAR, "👉 Đề nghị các bên liên quan ưu tiên xử lý nhóm 🔴.",
              "⏱ Bot kiểm tra mỗi 60 phút, giờ bắt đầu/kết thúc có thể lệch tới khoảng 1 tiếng."]
    if red:
        lines.append("📷 Ảnh các nước đang lỗi ở album ngay dưới.")
    return lines, [c for c, _, _ in red]


def send_daily(state: dict, cfg: dict, results: list[dict], now: dt.datetime) -> None:
    lines, red = daily_report_lines(state, cfg, now)
    send_lines(lines)
    by = {r["market"]: r for r in results}
    send_album([(by[c]["screenshot"], f"🔴 {by[c]['name']} ({c}): " + " ".join(i["detail"] for i in site_issues(by[c])[:2]))
                for c in red if c in by and by[c].get("screenshot") and Path(by[c]["screenshot"]).exists()])


def run_alert(results_dir: Path, state_path: Path, confirm_runs: int | None = None, remind_minutes: int = 120,
              daily_hour_vn: int = 8, now: dt.datetime | None = None) -> dict:
    cfg = load_config()
    if confirm_runs is None:  # số lượt lỗi liên tiếp mới báo (markets.yml > defaults > confirm_runs)
        confirm_runs = int(cfg["defaults"].get("confirm_runs", 2))
    state = json.loads(state_path.read_text()) if state_path.exists() else {"markets": {}, "last_daily": None}
    now = now or dt.datetime.now(dt.timezone.utc)
    sent = []

    recover_runs = int(cfg["defaults"].get("recover_runs", 2))
    # Gom theo loại để mỗi lượt chỉ gửi 1 tin cho mỗi loại (sự cố mới / chưa khắc phục / hồi phục...).
    new_inc, reminders, recovered, minors, vpn_lost = [], [], [], [], []

    for f in sorted(results_dir.glob("*.json")):
        res = json.loads(f.read_text())
        code = res["market"]
        st = state["markets"].setdefault(code, {"fail_streak": 0, "alerting": False, "since": None,
                                                 "last_alert": None, "kinds": [], "prices": {}, "vpn_fail_streak": 0})
        # VPN hỏng: không kết luận gì về website.
        if any(i["kind"] in NOT_CHECKED for i in res["issues"]):
            st["vpn_fail_streak"] += 1
            st["last_check"] = res["checked_at"]
            # Chỉ báo với thị trường đang bật cảnh báo; nước "chỉ theo dõi" chỉ hiện trong báo cáo sáng.
            if st["vpn_fail_streak"] == 3 and cfg["markets"].get(code, {}).get("alert", True):
                vpn_lost.append(res)
                sent.append(f"vpn:{code}")
            continue
        st["vpn_fail_streak"] = 0

        # Giá nhảy bất thường so với lần trước (cùng chặng).
        issues = site_issues(res)
        new_prices = {}
        for c in res.get("cards", []):
            if c.get("price") and c.get("visible"):
                key = f"{c['from']}-{c['to']}-{c.get('price_currency')}"
                new_prices[key] = c["price"]
                old = st["prices"].get(key)
                lim = cfg["markets"].get(code, {}).get("price_jump_percent", 80)
                if old and abs(c["price"] - old) / old * 100 > lim:
                    issues.append({"kind": "price_jump", "severity": "low",
                                   "detail": f"Chặng {c['from']}-{c['to']}: giá đổi từ {old:,.0f} sang {c['price']:,.0f} {c.get('price_currency') or ''}."})
        st["prices"] = new_prices or st["prices"]
        st["last_check"] = res["checked_at"]

        if not cfg["markets"].get(code, {}).get("alert", True):
            # Thị trường đang ở chế độ "chỉ theo dõi": vẫn có trong báo cáo sáng / báo cáo theo yêu cầu,
            # nhưng không gửi cảnh báo sự cố (chờ xác nhận hiển thị chuẩn của thị trường này).
            st.update({"fail_streak": 0, "alerting": False, "since": None, "kinds": [], "last_alert": None})
            continue
        serious = [i for i in issues if SEVERITY_ORDER[i["severity"]] <= SEVERITY_ORDER["medium"]]
        minor = [i for i in issues if i["severity"] == "low"]
        for i in minor:  # cảnh báo nhẹ: gửi 1 lần, không cần xác nhận
            if i["kind"] not in st.get("minor_sent", []):
                minors.append((res, i))
                st.setdefault("minor_sent", []).append(i["kind"])
        if not minor:
            st["minor_sent"] = []

        if serious:
            st["fail_streak"] += 1
            st["ok_streak"] = 0
            st["kinds"] = sorted({i["kind"] for i in serious})
            st["since"] = st["since"] or res["checked_at"]
            last = dt.datetime.fromisoformat(st["last_alert"]) if st["last_alert"] else None
            due_first = not st["alerting"] and st["fail_streak"] >= confirm_runs
            # Trừ 10 phút dung sai: lịch theo giờ có thể đến sớm vài phút, tránh nhắc trễ thêm 1 giờ.
            due_remind = st["alerting"] and last and (now - last).total_seconds() >= (remind_minutes - 10) * 60
            if due_first or due_remind:
                (new_inc if due_first else reminders).append((res, serious, st["since"]))
                st["alerting"] = True
                st["last_alert"] = now.isoformat(timespec="seconds")
                sent.append(f"{'incident' if due_first else 'remind'}:{code}")
        else:
            if st["alerting"]:
                # Chống "nháy": phải ổn định đủ recover_runs lượt liền mới báo hồi phục.
                st["ok_streak"] = st.get("ok_streak", 0) + 1
                if st["ok_streak"] < recover_runs:
                    continue
                mins = max(0, int((now - dt.datetime.fromisoformat(st["since"])).total_seconds() // 60))
                recovered.append((res, mins))
                sent.append(f"recovered:{code}")
            st.update({"fail_streak": 0, "alerting": False, "since": None, "kinds": [], "last_alert": None, "ok_streak": 0})

    send_alerts(now, new_inc, reminders, recovered, minors, vpn_lost)
    record_history(state, results_dir, now)

    # Mọi thị trường đều mất VPN trong lượt này: báo ngay 1 lần (không chờ 3 lượt), báo lại khi có lại.
    results = [json.loads(f.read_text()) for f in sorted(results_dir.glob("*.json"))]
    all_vpn_bad = bool(results) and all(any(i["kind"] == "vpn" for i in r["issues"]) for r in results)
    if all_vpn_bad and not state.get("all_vpn_down"):
        send(f"⚠️ <b>Lỗi VPN toàn bộ</b>: cả {len(results)} thị trường đều không kết nối được NordVPN. "
             f"Bot chưa kiểm tra được website lượt này. Quản trị viên kiểm tra log hệ thống.")
        state["all_vpn_down"] = True
        sent.append("vpn:all")
    elif results and not all_vpn_bad and state.get("all_vpn_down"):
        send("✅ <b>VPN đã kết nối lại</b>, bot kiểm tra website bình thường.")
        state["all_vpn_down"] = False
        sent.append("vpn:all-ok")

    # Báo cáo tổng hợp 8h sáng (khoảng 08:00 hôm trước -> bây giờ). Gửi ở lượt đầu tiên từ 8h trở đi,
    # để lịch chạy có trễ thì vẫn có báo cáo.
    vn_now = now.astimezone(VN_TZ)
    today = vn_now.date().isoformat()
    force = bool(os.environ.get("FORCE_DAILY"))
    if force or (vn_now.hour >= daily_hour_vn and state.get("last_daily") != today):
        results = [json.loads(f.read_text()) for f in sorted(results_dir.glob("*.json"))]
        send_daily(state, cfg, results, now)
        if not force:
            state["last_daily"] = today
        sent.append("daily")

    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True))
    return {"sent": sent}


# ---------------------------------------------------------------- bench
def run_bench(results_dir: Path, total_seconds: int = 0) -> str:
    """Bảng số đo từng thị trường (in ra log và ghi vào Summary của lượt chạy GitHub)."""
    rows = []
    for f in sorted(results_dir.glob("*.json")):
        r = json.loads(f.read_text())
        b = {}
        bf = f.with_suffix(".bench")
        if bf.exists():
            try:
                b = json.loads(bf.read_text())
            except ValueError:
                pass
        kinds = ",".join(i["kind"] for i in r["issues"]) or "ok"
        vpn = "lỗi" if any(i["kind"] == "vpn" for i in r["issues"]) else "ok"
        if b.get("retried"):
            vpn += " (thử lại)"
        if any(i["kind"] == "bot_error" for i in r["issues"]):
            vpn += " (bot lỗi)"
        rows.append([r["market"], vpn, str(b.get("vpn_tries", "?")), str(b.get("vpn_seconds", "?")),
                     str(b.get("check_seconds", "?")), r.get("exit_country") or "?",
                     (r.get("api") or {}).get("country_param") or "?",
                     str(len([c for c in r.get("cards", []) if c.get("visible")])),
                     str(r.get("block_seconds") or "-"), kinds])
    head = ["Nước", "VPN", "Số server thử", "Nối VPN (s)", "Kiểm tra (s)", "IP định vị", "Website nhận",
            "Deal", "Block hiện (s)", "Kết quả"]
    vpn_ok = sum(1 for x in rows if x[1].startswith("ok"))
    site_ok = sum(1 for x in rows if x[9] == "ok")
    md = [f"### Benchtest: {len(rows)} thị trường, tổng {total_seconds} giây",
          f"VPN ok {vpn_ok}/{len(rows)} · website ok {site_ok}/{len(rows)}", "",
          "| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    md += ["| " + " | ".join(x) + " |" for x in rows]
    text = "\n".join(md)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return text


# ---------------------------------------------------------------- cli
def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--market", required=True)
    c.add_argument("--proxy", default=None)
    c.add_argument("--out", default="results")
    c.add_argument("--headed", action="store_true")
    a = sub.add_parser("alert")
    a.add_argument("--results", default="results")
    a.add_argument("--state", default="state/state.json")
    rp = sub.add_parser("report")
    rp.add_argument("--results", default="results")
    rp.add_argument("--by", default="")
    bp = sub.add_parser("bench")
    bp.add_argument("--results", default="results")
    bp.add_argument("--seconds", type=int, default=0)
    lp = sub.add_parser("list")
    lp.add_argument("--all", action="store_true", help="gồm cả nước đang tắt (khi chạy tay theo tên)")
    sub.add_parser("test-telegram")
    args = ap.parse_args(argv)

    if args.cmd == "test-telegram":
        ok = telegram("sendMessage", {"text": "✅ Bot giám sát lowfare đã kết nối Telegram thành công."})
        print("Telegram OK" if ok else "Telegram LỖI: kiểm tra TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID")
        return 0 if ok else 1

    if args.cmd == "list":
        for code, m in load_config()["markets"].items():
            if (m.get("enabled", True) or args.all) and m.get("nord_country"):
                print(f"{code}\t{m['nord_country']}")
        return 0
    if args.cmd == "check":
        market = load_config()["markets"][args.market]
        res = None
        for attempt in (1, 2):  # lỗi bất ngờ của trình duyệt/trang: thử lại 1 lần
            try:
                res = run_check(market, args.proxy, Path(args.out), headless=not args.headed)
                break
            except Exception as e:
                err = re.sub(r"\b\d{1,3}(\.\d{1,3}){3}\b", "x.x.x.x", f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}")[:200]
                print(f"{args.market}: lỗi khi kiểm tra (lần {attempt}): {err}", file=sys.stderr)
        if res is None:
            # Vẫn ghi kết quả để thị trường không "biến mất" khỏi cảnh báo/báo cáo.
            res = {"market": args.market, "name": market.get("name", args.market), "url": SITE + market.get("path", "/"),
                   "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "exit_country": None,
                   "api": {}, "cards": [], "screenshot": None,
                   "issues": [{"kind": "bot_error", "severity": "low", "detail": f"Bot lỗi khi kiểm tra: {err}"}]}
        Path(args.out, f"{args.market}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1))
        # Log công khai: chỉ in tóm tắt, không in IP.
        kinds = ",".join(i["kind"] for i in res["issues"]) or "ok"
        print(f"{args.market}: {len([c for c in res['cards'] if c['visible']])} deal, {kinds}"
              f" | IP định vị: {res.get('exit_country') or '?'}, website nhận: {res['api'].get('country_param') or '?'}"
              f", API Leadr: {res['api'].get('calls', 0)} lần gọi, mã {res['api'].get('statuses') or '-'}, {res['api'].get('items', '?')} deal")
        for i in res["issues"]:
            print(f"   - {i['kind']}: {i['detail']}")
        for line in (res.get("api") or {}).get("log", []):
            print(f"   ~ API {line}")
        if res.get("diag"):
            print(f"   ~ chẩn đoán trang: {res['diag']}")
        for c in res["cards"]:
            print(f"   * {c['from']}-{c['to']} {'' if c['visible'] else '(ẩn) '}{c['text'][:80]}")
        return 0
    if args.cmd == "bench":
        run_bench(Path(args.results), args.seconds)
        return 0
    if args.cmd == "report":
        run_report(Path(args.results), args.by)
        return 0
    if args.cmd == "alert":
        out = run_alert(Path(args.results), Path(args.state))
        print("Đã gửi:", ", ".join(out["sent"]) or "không có")
        return 0


if __name__ == "__main__":
    sys.exit(main())
