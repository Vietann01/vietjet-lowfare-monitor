# Menu kiểm tra thị trường trong Telegram

Gõ `/menu` trong chat với bot để hiện bảng nút có tất cả thị trường:

- Bấm **một thị trường** để bot kiểm tra ngay thị trường đó. Sau khoảng 3–5 phút, bot gửi báo cáo kèm ảnh block "Ưu đãi giá tốt mỗi ngày".
- Bấm **🔎 Kiểm tra tất cả + báo cáo** để bot kiểm tra mọi thị trường (khoảng 10–15 phút). Báo cáo gồm danh sách "Cần điều chỉnh", có lỗi cụ thể từng thị trường, kèm album ảnh bằng chứng.
- Gõ `/all` để kiểm tra tất cả, gõ `/id` để xem Chat ID.

Lượt kiểm tra bấm từ menu **không ảnh hưởng** cảnh báo tự động 60 phút/lần, kể cả bộ đếm lỗi và việc nhắc lại sau 2 giờ.

## Cách hoạt động (miễn phí, không cần server)

```
Telegram (bấm nút) ──► Cloudflare Worker (miễn phí) ──► GitHub Actions (workflow_dispatch, on_demand=true)
                                                         └─► kiểm tra qua NordVPN ──► gửi báo cáo + ảnh về Telegram
```

## Cài đặt (làm 1 lần, khoảng 15 phút)

### 1. Tạo GitHub token chỉ có quyền chạy workflow
1. Vào GitHub, chọn Settings > Developer settings > Personal access tokens > **Fine-grained tokens** > Generate new token.
2. Ở **Repository access**, chọn *Only select repositories* rồi chọn `vietjet-lowfare-monitor`.
3. Ở **Permissions**, mục Repository permissions, đặt **Actions** thành *Read and write*. Các quyền khác để mặc định.
4. Đặt thời hạn (ví dụ 1 năm), bấm Generate rồi copy token.

### 2. Tạo Cloudflare Worker
1. Đăng ký hoặc đăng nhập https://dash.cloudflare.com (gói Free).
2. Vào **Workers & Pages** > Create > Create Worker, đặt tên `lowfare-menu`, rồi bấm Deploy.
3. Bấm **Edit code**, xóa hết code mẫu, dán toàn bộ nội dung file `telegram-menu/worker.js`, rồi bấm Deploy.
4. Vào **Settings > Variables and Secrets**, thêm 4 biến, chọn loại **Secret**:

| Tên | Giá trị |
|---|---|
| `TELEGRAM_BOT_TOKEN` | token bot (giống secret trên GitHub) |
| `GITHUB_TOKEN` | token vừa tạo ở bước 1 |
| `ALLOWED_CHAT_IDS` | Chat ID được phép bấm, cách nhau dấu phẩy (ví dụ giá trị `TELEGRAM_CHAT_ID` hiện tại) |
| `WEBHOOK_SECRET` | chuỗi tự đặt, chỉ gồm chữ, số, `_` hoặc `-` (ví dụ `vj_menu_2026_x7k`) |

### 3. Nối bot với Worker
Mở trình duyệt và vào địa chỉ sau (thay tên miền Worker của anh và chuỗi secret):

```
https://lowfare-menu.<tên-tài-khoản>.workers.dev/setup?key=<WEBHOOK_SECRET>
```

Nếu trang hiện `setWebhook: {"ok":true,...}` là đã xong. Vào Telegram, gõ `/menu` để thử.

> Nếu muốn dùng menu trong một nhóm Telegram: thêm bot vào nhóm, gõ `/id` trong nhóm để lấy Chat ID (thường bắt đầu bằng `-100`), rồi thêm Chat ID đó vào `ALLOWED_CHAT_IDS`.

### 4. Bật nhịp kiểm tra 60 phút/lần (BẮT BUỘC trước khi vận hành)
Lịch tự chạy của GitHub rất hay bị bỏ lượt (đo được: có ngày chỉ 3–4 lượt thay vì 72 lượt), nên Worker này làm "đồng hồ" chính:
1. Trong Worker `lowfare-menu`, vào **Settings > Triggers > Cron Triggers** (hoặc *Trigger Events*), bấm **Add**.
2. Nhập biểu thức `0 * * * *` (đầu mỗi giờ) rồi lưu.
3. Kiểm tra: sau mốc đầu giờ kế tiếp, tab *Actions* trên GitHub có lượt `lowfare-monitor` mới (sự kiện `workflow_dispatch`).

Lịch của GitHub vẫn giữ làm dự phòng: chạy lệch sang phút :30, tự bỏ qua nếu vừa có lượt kiểm tra trong 50 phút gần nhất.

## Bảo mật
- Chỉ những chat có trong `ALLOWED_CHAT_IDS` mới bấm chạy được. Người lạ sẽ bị từ chối.
- Telegram phải gửi kèm `WEBHOOK_SECRET` thì Worker mới chấp nhận yêu cầu.
- GitHub token chỉ có quyền Actions trên đúng một repo này.
