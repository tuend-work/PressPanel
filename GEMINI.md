# Project Rules — PressPanel

@[DEV Rules](file://F:/DEV/DEV_RULES.md)

## Quy tắc bắt buộc sau mỗi lần sửa code (Auto Version, Commit & Push)
- **Mỗi khi có bất kỳ thay đổi code nào** (tính năng mới, sửa lỗi, chỉnh UI, tối ưu cấu hình...):
  1. **Tăng `PATCH` version** trong file `VERSION` (ví dụ `0.5.207` → `0.5.208`; tăng `MINOR` nếu thêm tính năng lớn).
  2. **Kiểm tra cú pháp** các file đã sửa (ví dụ `python -m py_compile ...`).
  3. **Commit và Push lên GitHub (`origin/main`)** ngay sau khi hoàn thành thay đổi, kèm `VERSION` trong cùng commit (hoặc commit ngay sau đó).
  4. **Nếu deploy lên VPS**: luôn upload kèm file `VERSION` tới `/opt/presspanel/VERSION` và đảm bảo `presspanel.service` đang `active`.
