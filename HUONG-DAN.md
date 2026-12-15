# Đăng bài WordPress bằng GitHub Actions — bản v6 (thay n8n)

## Trả lời ngắn: đăng bằng GitHub được không?

Được, nhưng phải phân biệt 2 thứ:

- **GitHub Pages** = đăng website tĩnh (7 website tĩnh hiện tại của Tuấn). Nó
  **không** đăng bài vào WordPress được.
- **GitHub Actions** = máy chạy lịch của GitHub. Nó chạy đoạn code trong gói
  này để gọi AI viết bài rồi đăng vào WordPress qua REST API, đúng việc n8n
  đang làm. WordPress giữ nguyên, Sheet giữ nguyên, chỉ bỏ n8n.

## Vì sao hệ cũ lúc quá tải, lúc rảnh?

1. Cả 24 website dồn vào 3 khung giờ 8h/14h/20h. Ngoài 3 khung đó API rảnh,
   trong khung đó 24 nhánh cùng gọi AI.
2. Mỗi nhánh tự đọc tab `API_Keys`, cùng thấy một key "ít dùng nhất" nên cùng
   chọn key đó. Quota chỉ ghi lại ở cuối bài theo số cũ +1, các nhánh ghi đè
   nhau nên cột "Đã dùng hôm nay" gần như luôn bằng 0 — hệ thống tưởng key
   còn rảnh trong khi key đó đang bị dồn.
3. "Nhóm quota" để trống nên nhóm = tên nhà cung cấp: một lần lỗi 429 là cả
   38 key Gemini bị loại trong lượt đó, chỉ còn 2 key Groq gánh.
4. Giới hạn ghi 1500 request/ngày cho từng key là không đúng thực tế: Google
   tính quota theo **project**, nhiều key cùng project dùng chung một hạn mức.
5. Reset key lúc 7h và 15h xóa sạch số đã dùng giữa ngày, mất dấu vết quota.
6. Dòng tiêu đề không được khóa trước khi viết: hai lượt chạy chồng nhau có
   thể cùng viết một tiêu đề và đăng trùng.

## Bản v6 sửa thế nào?

- **Một hàng đợi trung tâm, một tiến trình duy nhất.** Mỗi giờ GitHub chạy
  một lượt, đăng tối đa 6 bài **tuần tự**, cách nhau 45 giây. 12 lượt
  (8h–19h) × 6 = 72 bài/ngày = 24 website × 3 bài, trải đều cả ngày thay vì
  dồn 3 khung giờ.
- Website được chọn theo vòng: site nào đăng ít nhất hôm nay thì đến lượt
  trước; đủ 3 bài/ngày thì bỏ qua.
- Quota key ghi lại **ngay sau mỗi lần gọi AI**, key tiếp theo luôn chọn theo
  số thật → chia đều, không dồn một key.
- Lỗi 429: bỏ cả nhóm key đó trong lượt, chờ 20–40 giây, chuyển nhà cung cấp
  khác; tối đa 3 key/bài.
- Khóa dòng `DANG_XU_LY + giờ` trước khi viết; kiểm tra slug trên WordPress
  trước khi đăng → retry không bao giờ tạo bài trùng.
- Lỗi ghi `LOI(1)`, `LOI(2)`…; sau 1 giờ tự thử lại, lỗi 3 lần thì dừng để
  Tuấn kiểm tra, không đốt API. Mọi lượt ghi vào tab `LOG_DANG` (tự tạo).
- Báo Telegram cuối mỗi lượt (nếu cấu hình secret).

## Cài đặt (làm một lần, khoảng 15 phút)

1. Tạo repo GitHub mới, ví dụ `tdl-wordpress-auto`, để **Private**.
   Đẩy toàn bộ thư mục này lên repo (giữ nguyên thư mục `.github`).
2. Tạo Google Service Account: vào Google Cloud Console → IAM & Admin →
   Service Accounts → Create → Keys → Add key → JSON. Mở file JSON, lấy
   email dạng `...@....iam.gserviceaccount.com`.
3. Mở Google Sheet "Website hệ thống" → Chia sẻ → thêm email service account
   ở bước 2 với quyền **Người chỉnh sửa**.
4. Trong repo GitHub: Settings → Secrets and variables → Actions → New
   repository secret, tạo:
   - `SHEET_ID`: ID của Sheet (đoạn giữa `/d/` và `/edit` trên thanh địa chỉ)
   - `GOOGLE_SERVICE_ACCOUNT_JSON`: dán toàn bộ nội dung file JSON ở bước 2
   - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_THREAD_ID`
     (không bắt buộc; thread là topic Website tự động nếu muốn)
5. Sửa `sites.json`: điền ID chuyên mục Kiến thức/Tin tức cho WS13–WS24
   (WS01–WS12 đã lấy từ workflow n8n v5).
6. Chạy thử: repo → Actions → "Auto Content WordPress WS01-WS24" →
   Run workflow → `dry_run = true` để xem nó chọn bài nào. Sau đó chạy
   `limit = 1`, `site = WS06` đăng thử 1 bài thật, kiểm tra link + Sheet +
   tab `LOG_DANG`.
7. Ổn rồi mới **tắt 2 workflow n8n** (WS01–WS12 và WS13–WS24). Không chạy
   song song n8n + GitHub, sẽ đăng trùng và lại dồn API.

## Lưu ý vận hành

- **Bảo mật:** file Excel và ảnh chụp Tuấn đã gửi chứa API key, mật khẩu ứng
  dụng WordPress dạng đọc được. Nên đổi (rotate) các key/mật khẩu đã lộ, và
  chỉ chia sẻ Sheet cho đúng người cần. Key mới vẫn điền vào tab `API_Keys`
  như cũ.
- Điền cột **Nhóm quota** cho các key Gemini cùng một project Google (ví dụ
  `gemini-project-1`): khi project hết quota, hệ thống chuyển nhóm khác thay
  vì thử lần lượt từng key cùng project. Giới hạn/ngày nên ghi theo hạn mức
  thật của project, chia cho số key trong nhóm.
- Bỏ lịch reset key 7h/15h trong n8n. Nếu muốn reset "Đã dùng hôm nay" về 0
  mỗi sáng, thêm một workflow nhỏ chạy 00:05 — hoặc đơn giản để nguyên, vì
  bản v6 chọn key theo số ít nhất nên vẫn chia đều; chỉ cần reset khi key
  chạm giới hạn. (Muốn mình thêm workflow reset thì báo.)
- Hàng đợi hiện còn khoảng 240 bài chờ cho 24 website ≈ 3 ngày ở mức
  72 bài/ngày. Cần nhập thêm tiêu đề vào `Du_Lieu` đều đặn (Apps Script phân
  phối sang Website_XX vẫn giữ nguyên, không đụng vào).
- Repo Private miễn phí có 2.000 phút Actions/tháng; lịch hiện tại khoảng
  12 lượt/ngày × ~6 phút ≈ 2.160 phút/tháng — sát giới hạn. Nếu vượt, giảm
  còn 10 lượt/ngày (sửa cron `0 1-10`) hoặc nâng GitHub Pro. Repo Public thì
  không giới hạn phút nhưng code ai cũng xem được (secret vẫn kín).
- GitHub cron có thể trễ vài phút giờ cao điểm — bình thường, hàng đợi tự
  bù ở lượt sau vì chọn theo số bài đã đăng trong ngày.
