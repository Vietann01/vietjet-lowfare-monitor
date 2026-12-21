"""Kiểm thử logic cảnh báo (không cần mạng, không gửi Telegram thật).

Chạy: python tests/test_alert.py
Mô phỏng nhiều lượt 20 phút với kết quả giả, kiểm tra: xác nhận 1 hoặc 2 lượt, không gửi trùng,
nhắc lại sau 2 giờ, báo hồi phục, lỗi VPN, báo cáo sáng.
"""
import datetime as dt
import json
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
    assert s.run(result("VN", missing, []), result("JP")) == ["incident:VN"]  # đủ 2h: nhắc lại
    assert any("VẪN CHƯA KHẮC PHỤC" in m for m in SENT)
    assert s.run(result("VN"), result("JP")) == ["recovered:VN"]
    assert s.run(result("VN"), result("JP")) == []


def test_confirm_one_run_hourly():
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    s.run(result("VN"), minutes=60, confirm=1)
    missing = [("block_missing", "critical")]
    assert s.run(result("VN", missing, []), minutes=60, confirm=1) == ["incident:VN"]   # báo ngay lượt đầu
    assert s.run(result("VN", missing, []), minutes=58, confirm=1) == []                # 1 giờ: chưa nhắc
    assert s.run(result("VN", missing, []), minutes=60, confirm=1) == ["incident:VN"]   # ~2 giờ (118'): nhắc lại
    assert s.run(result("VN"), minutes=60, confirm=1) == ["recovered:VN"]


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


def test_observe_market_never_alerts():
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    s.run(result("JP"))  # JP đang để alert: false trong markets.yml
    for _ in range(8):
        assert s.run(result("JP", [("block_few", "high")])) == []


def test_observe_market_vpn_quiet():
    s = Sim(dt.datetime(2026, 12, 21, 3, 0, tzinfo=UTC))
    s.run(result("VN"), result("MY"))
    for _ in range(5):  # MY chỉ theo dõi: mất VPN nhiều lượt cũng không nhắn
        assert s.run(result("VN"), result("MY", [("vpn", "low")], [])) == []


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
