"""Kiểm thử logic cảnh báo (không cần mạng, không gửi Telegram thật).

Chạy: python tests/test_alert.py
Mô phỏng nhiều lượt 20 phút với kết quả giả, kiểm tra: xác nhận 1 hoặc 2 lượt, không gửi trùng,
nhắc lại sau 2 giờ, báo hồi phục, lỗi VPN, báo cáo sáng.
"""
import datetime as dt
import json
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import monitor  # noqa: E402

SENT: list[str] = []


def fake_telegram(method, data, files=None):
    SENT.append(f"{method}: {data.get('text') or data.get('caption') or data.get('media', '')[:60]}")
    return True


monitor.telegram = fake_telegram
UTC = dt.timezone.utc


def card(fr, to, price, cur="VND"):
    return {"from": fr, "to": to, "price": price, "price_currency": cur, "currency_param": cur,
            "text": f"{fr} | {to} | {price:,.0f} {cur}", "visible": True}


OK_CARDS = [card("SGN", "HAN", 490000), card("HAN", "DAD", 90000), card("SGN", "BKK", 480000)]


def result(code, issues=(), cards=OK_CARDS):
    return {"market": code, "name": code, "url": f"https://x/{code}", "checked_at": "2026-12-21T00:00:00+00:00",
            "issues": [{"kind": k, "severity": s, "detail": f"{k} {code}"} for k, s in issues], "cards": list(cards)}


class Sim:
    def __init__(self, start):
        self.dir = Path(tempfile.mkdtemp())
        self.state = self.dir / "state.json"
        self.res = self.dir / "results"
        self.now = start

    def run(self, *results, minutes=20, confirm=2):
        self.res.mkdir(exist_ok=True)
        for f in self.res.glob("*.json"):
            f.unlink()
        for r in results:
            r = {**r, "checked_at": self.now.isoformat(timespec="seconds")}
            (self.res / f"{r['market']}.json").write_text(json.dumps(r))
        SENT.clear()
        out = monitor.run_alert(self.res, self.state, confirm_runs=confirm, now=self.now)["sent"]
        self.now += dt.timedelta(minutes=minutes)
        return out


def test_incident_lifecycle():
    # 10:00 VN = 03:00 UTC, đã qua giờ báo cáo sáng -> lượt đầu có "daily".
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    assert s.run(result("VN"), result("JP")) == ["daily"]
    assert s.run(result("VN"), result("JP")) == []                       # không có gì mới
    missing = [("block_missing", "critical")]
    assert s.run(result("VN", missing, []), result("JP")) == []           # lượt 1: chờ xác nhận
    assert s.run(result("VN", missing, []), result("JP")) == ["incident:VN"]  # lượt 2: báo
    for _ in range(5):                                                    # 20' x 5 = 100' < 2h: không gửi lại
        assert s.run(result("VN", missing, []), result("JP")) == []
    assert s.run(result("VN", missing, []), result("JP")) == ["remind:VN"]  # đủ 2h: nhắc lại
    assert any("CHƯA KHẮC PHỤC" in m for m in SENT)
    assert s.run(result("VN"), result("JP")) == []                 # 1 lượt ổn: chưa báo hồi phục (chống nháy)
    assert s.run(result("VN"), result("JP")) == ["recovered:VN"]   # 2 lượt ổn liền: báo hồi phục
    assert s.run(result("VN"), result("JP")) == []


def test_confirm_one_run_hourly():
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    s.run(result("VN"), minutes=60, confirm=1)
    missing = [("block_missing", "critical")]
    assert s.run(result("VN", missing, []), minutes=60, confirm=1) == ["incident:VN"]   # báo ngay lượt đầu
    assert s.run(result("VN", missing, []), minutes=58, confirm=1) == []                # 1 giờ: chưa nhắc
    assert s.run(result("VN", missing, []), minutes=60, confirm=1) == ["remind:VN"]   # ~2 giờ (118'): nhắc lại
    assert s.run(result("VN"), minutes=60, confirm=1) == []
    assert s.run(result("VN"), minutes=60, confirm=1) == ["recovered:VN"]


def test_flapping_market_one_incident():
    # CZ lúc lỗi lúc không: chỉ 1 tin sự cố, không báo hồi phục/sự cố liên tục.
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    s.run(result("CZ"), minutes=60, confirm=1)
    bad = result("CZ", [("block_missing", "critical")], [])
    out = []
    for r in [bad, result("CZ"), bad, result("CZ"), bad]:
        out += s.run(r, minutes=60, confirm=1)
    assert out.count("incident:CZ") == 1 and "recovered:CZ" not in out, out


def test_grouped_messages():
    # 3 nước lỗi cùng lượt: 1 tin sự cố gộp (không phải 3 tin), có nhãn CẢNH BÁO TỰ ĐỘNG.
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    s.run(result("VN"), result("JP"), result("AU"))
    bad = [("block_missing", "critical")]
    s.run(result("VN", bad, []), result("JP", bad, []), result("AU", bad, []), confirm=1)
    texts = [m for m in SENT if m.startswith("sendMessage")]
    assert len(texts) == 1 and "CẢNH BÁO TỰ ĐỘNG – SỰ CỐ MỚI" in texts[0], SENT


def test_flap_no_alert():
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    s.run(result("TH"))
    for _ in range(4):  # lỗi 1 lượt rồi hết, lặp lại: không bao giờ báo
        assert s.run(result("TH", [("block_missing", "critical")], [])) == []
        assert s.run(result("TH")) == []


def test_vpn_failures_not_incident():
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    s.run(result("VN"), result("AU"))
    vpn = result("AU", [("vpn", "low")], [])
    assert s.run(result("VN"), vpn) == []
    assert s.run(result("VN"), vpn) == []
    assert s.run(result("VN"), vpn) == ["vpn:AU"]          # 3 lượt liền: báo 1 lần
    assert s.run(result("VN"), vpn) == []                  # không lặp
    # mọi nước mất VPN: báo ngay 1 lần, có lại thì báo
    assert s.run(result("VN", [("vpn", "low")], []), vpn) == ["vpn:all"]
    assert s.run(result("VN", [("vpn", "low")], []), vpn) == []
    assert s.run(result("VN"), result("AU")) == ["vpn:all-ok"]


def test_bot_error_not_incident():
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    s.run(result("VN"))
    err = result("VN", [("bot_error", "low")], [])
    assert s.run(err) == [] and s.run(err) == []
    assert s.run(err) == ["vpn:VN"]          # 3 lượt liền: báo quản trị 1 lần, không phải sự cố website
    assert s.run(err) == []


def observe(code):
    orig = monitor.load_config
    def patched(path=None):
        cfg = orig(path)
        cfg["markets"].setdefault(code, {})["alert"] = False
        return cfg
    monitor.load_config = patched
    return orig


def test_observe_market_never_alerts():
    orig = observe("JP")
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    s.run(result("JP"))  # JP đang để alert: false trong markets.yml
    for _ in range(8):
        assert s.run(result("JP", [("block_few", "high")])) == []
    monitor.load_config = orig


def test_observe_market_vpn_quiet():
    orig = observe("MY")
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    s.run(result("VN"), result("MY"))
    for _ in range(5):  # MY chỉ theo dõi: mất VPN nhiều lượt cũng không nhắn
        assert s.run(result("VN"), result("MY", [("vpn", "low")], [])) == []
    monitor.load_config = orig


def test_daily_report_once_and_late():
    # Lượt đầu lúc 07:40 VN: chưa tới giờ.
    s = Sim(dt.datetime(2026, 12, 21, 0, 40, tzinfo=UTC))
    assert s.run(result("VN"), minutes=20) == []
    # Lịch trễ: lượt kế tiếp 09:15 VN vẫn phải gửi báo cáo sáng, đúng 1 lần.
    s.now = dt.datetime(2026, 12, 21, 2, 15, tzinfo=UTC)
    assert s.run(result("VN")) == ["daily"]
    assert s.run(result("VN")) == []
    s.now = dt.datetime(2026, 12, 22, 1, 0, tzinfo=UTC)   # 08:00 hôm sau
    assert s.run(result("VN")) == ["daily"]


def test_daily_report_timeline():
    # Bắt đầu ghi log 10:00 22/12 (03:00 UTC), báo cáo lúc 08:00 23/12.
    s = Sim(dt.datetime(2026, 12, 22, 3, 0, tzinfo=UTC))
    s.state.write_text(json.dumps({"markets": {}, "last_daily": "2026-12-22"}))
    miss, few = [("block_missing", "critical")], [("block_few", "high")]
    for h in range(22):  # 10:00 22/12 -> 07:00 23/12
        cz = result("CZ", miss, []) if h in (4, 5, 6, 11, 12) else result("CZ")
        s.run(result("VN"), result("ID", miss, []), cz, result("MM", [("vpn", "low")], []),
              result("JP", few, [card("KIX", "HAN", 15946, "JPY")]), minutes=60, confirm=1)
    s.now = dt.datetime(2026, 12, 23, 1, 0, tzinfo=UTC)
    s.run(result("VN"), result("ID", miss, []), result("CZ"), result("MM", [("vpn", "low")], []),
          result("JP", few, [card("KIX", "HAN", 15946, "JPY")]), confirm=1)
    report = next(m for m in SENT if "BÁO CÁO TỔNG HỢP" in m)
    print(re.sub(r"</?b>", "", report))
    assert "bắt đầu có log" in report and "Séc (CZ)" in report and "2 lần" in report
    assert "Indonesia (ID) – Mất block" in report and "Chỉ có 1 deal" in report
    assert "Myanmar (MM) – 23/23" in report


def test_minor_once():
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    s.run(result("VN"))
    slow = result("VN", [("slow", "low")])
    assert s.run(slow) == []                 # minor không vào danh sách "sent"
    n1 = len(SENT)
    s.run(slow)
    assert len(SENT) == 0 and n1 == 1         # chỉ gửi 1 lần khi lặp lại


def test_price_jump():
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    s.run(result("VN"))
    jumped = [card("SGN", "HAN", 2_000_000), card("HAN", "DAD", 90000), card("SGN", "BKK", 480000)]
    s.run(result("VN", (), jumped))
    assert any("giá đổi" in m for m in SENT)


if __name__ == "__main__":
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as e:
                fails += 1
                import traceback
                print(f"FAIL {name}"); traceback.print_exc()
    sys.exit(1 if fails else 0)
