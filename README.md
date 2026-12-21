# Bot giám sát Low Fare Vietjet

Bot kiểm tra block "Ưu đãi" trên trang chủ vietjetair.com, mỗi 60 phút, ở từng thị trường, qua NordVPN. Khi có sự cố, bot báo qua Telegram và gửi kèm ảnh chụp màn hình.

## Cách hoạt động

1. Cloudflare Worker gọi GitHub Actions chạy `run_all.sh` 60 phút/lần (phút :00) (lịch của GitHub chỉ là dự phòng vì hay bị bỏ lượt).
2. Với mỗi nước, bot bật một container [gluetun](https://github.com/qdm12/gluetun) kết nối NordVPN tới nước đó. Container mở một HTTP proxy.
3. `monitor.py check` mở trang bằng Chromium qua proxy đó. Trước tiên bot xác minh IP thoát ra đúng nước, rồi chấm các điều kiện dưới đây.
4. `monitor.py alert` so kết quả với lượt trước (`state/state.json`) rồi gửi Telegram.

| Sự cố | Mức độ |
| --- | --- |
| Trang không tải được, hoặc HTTP ≥ 400 | Nghiêm trọng |
| Không thấy block lowfare (ở nước phải hiện) | Nghiêm trọng |
| Block **đang hiện** ở nước bị cấm (`expect_lowfare: false`, ví dụ KR) | Nghiêm trọng |
| Block có ít hơn `min_cards` deal | Cao |
| API Leadr `widget-home` trả lỗi | Cao |
| Giá bằng 0, âm hoặc không đọc được | Cao |
| Sai tiền tệ, hoặc website nhận sai thị trường | Trung bình |
| Block hiện chậm hơn `slow_seconds`, hoặc giá nhảy quá `price_jump_percent` | Thấp |

Để không spam, bot chỉ báo sự cố khi lỗi xuất hiện đủ `confirm_runs` lượt liên tiếp (mặc định **1 lượt**, đặt trong `markets.yml`), nhắc lại mỗi 2 giờ nếu chưa khắc phục, và báo "đã hồi phục" khi hết lỗi. Mỗi sáng từ 8h (giờ VN), lượt chạy đầu tiên gửi một tin tóm tắt kèm ảnh. Nếu VPN lỗi, bot báo riêng là "Lỗi VPN" và không tính là sự cố website.

## Cài đặt (khoảng 15 phút)

1. **Telegram:** chat với [@BotFather](https://t.me/BotFather), gõ `/newbot` để lấy token. Thêm bot vào nhóm cảnh báo, gửi một tin bất kỳ trong nhóm, rồi mở `https://api.telegram.org/bot<TOKEN>/getUpdates` để lấy `chat.id` của nhóm (là số âm).
2. **NordVPN:** đăng nhập Nord Account, vào NordVPN, chọn *Manual setup* (hoặc *Set up NordVPN manually*), rồi lấy **Service credentials** (username và password). Đây là thông tin riêng cho cấu hình thủ công, không phải email và mật khẩu đăng nhập.
3. **GitHub:** vào repo, chọn *Settings → Secrets and variables → Actions → New repository secret*, rồi tạo 4 secret:
   - `NORDVPN_USER`, `NORDVPN_PASS`
   - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
4. Vào tab *Actions*, chọn **lowfare-monitor**, bấm *Run workflow*, nhập thử `VN KR` để chạy 2 nước trước.

## Chỉnh danh sách thị trường

Sửa trong `markets.yml`. Các cột `expect_lowfare` và `expected_currency` của những nước ngoài VN và KR hiện đang là phỏng đoán, cần kiểm tra lại. Trung Quốc, Nga và Macau đang tắt vì NordVPN không có server ở đó.

## Lưu ý vì repo để public

- Không ghi mật khẩu hay token vào code. Chỉ dùng GitHub Secrets (GitHub tự che giá trị secret trong log).
- Log chỉ in số deal và tên lỗi, không in IP. Ảnh chụp màn hình chỉ gửi qua Telegram, không upload lên GitHub.
- Repo public sẽ bị GitHub tắt lịch chạy nếu 60 ngày không có hoạt động. Workflow commit `state/state.json` sau mỗi lượt nên repo luôn có hoạt động.
- Bot gắn đuôi `VietjetLowfareMonitor/1.0` vào User-Agent, để team IT có thể whitelist trên AWS WAF nếu bot bị chặn.

## Chạy thử trên máy

```bash
pip install -r requirements.txt && python -m playwright install chromium
python monitor.py check --market VN --out results     # không qua VPN
python monitor.py alert --results results --state state/state.json   # thiếu biến TELEGRAM_* thì chỉ in ra màn hình
```

## Menu Telegram (kiểm tra theo yêu cầu)
Xem [telegram-menu/README.md](telegram-menu/README.md): bấm nút trong Telegram để kiểm tra ngay 1 thị trường hoặc tất cả, nhận báo cáo + ảnh.

## Benchtest (chạy thử không gửi Telegram)
Tab *Actions* > **lowfare-monitor** > *Run workflow*, đánh dấu **benchtest**. Lượt chạy kiểm tra đủ các thị trường, in bảng số đo (VPN, thời gian, số deal, lỗi) vào phần Summary, chạy logic cảnh báo trên bản sao trạng thái và chỉ in tin nhắn ra log, không gửi Telegram, không đổi `state/state.json`.

Kiểm thử logic cảnh báo trên máy (không cần mạng): `python tests/test_alert.py`.
