# Project Rules — PressPanel

@[DEV Rules](file://F:/DEV/DEV_RULES.md)

## Quy tắc bắt buộc sau mỗi lần sửa code (Auto Version, Commit & Push)
- **Mỗi khi có bất kỳ thay đổi code nào** (tính năng mới, sửa lỗi, chỉnh UI, tối ưu cấu hình...):
  1. **Tăng `PATCH` version** trong file `VERSION` (ví dụ `0.5.207` → `0.5.208`; tăng `MINOR` nếu thêm tính năng lớn).
  2. **Kiểm tra cú pháp** các file đã sửa (ví dụ `python -m py_compile ...`).
  3. **Tự động Commit và Push lên GitHub (`origin/main`)** ngay sau khi hoàn thành thay đổi và kiểm tra cú pháp, kèm `VERSION` trong commit.
  4. **Tự động Deploy lên VPS** (nếu môi trường/công cụ deploy khả dụng) sau khi commit/push, luôn upload kèm file `VERSION` tới `/opt/presspanel/VERSION`, restart/đảm bảo `presspanel.service` ở trạng thái `active`, và báo lại nếu thiếu cấu hình/quyền truy cập VPS.

## Quy tắc Design System & Design Pattern — PressPanel
- **Border-Radius đồng bộ `7px`**: Mọi thành phần giao diện dạng khối/điều khiển trong Panel và website `presspanel.org` (card, modal, table wrapper, tab bar, tab item, toolbar, button, input, select, alert, toast, code block...) **BẮT BUỘC dùng `border-radius: 7px`** (`--radius-sm/md/lg/card/control: 7px`). Ngoại lệ duy nhất: phần tử tròn/viên thuốc hoàn chỉnh (avatar tròn, status dot, switch toggle, pill badge, progress bar) dùng `9999px` / `50%`.
- **Hệ thống Tab chuẩn 3 cấp**:
  1. **Tab ngang chính**: `.ui-tabs-bar` / `.ui-tabs-list` / `.ui-tab` (active nền `var(--color-primary)` chữ `#ffffff`, icon SVG + chữ trên 1 hàng ngang).
  2. **Tab ngang phụ (gạch chân)**: `.ui-subtabs-bar` (thêm `.ui-subtabs-flush` trong modal để căn thẳng lề) / `.ui-subtabs-list` (`overflow-y: hidden`, ẩn scrollbar) / `.ui-subtab` (gạch chân bằng `::after`, không dùng `margin-bottom: -1px`).
  3. **Tab dọc & danh sách chọn tệp/mục** (sidebar modal, Tệp Nhật Ký trong Setting App và Panel Logs): `.ui-vtabs` / `.ui-vtab` (bo góc `7px`, active nền `var(--color-primary)` chữ `#ffffff`, metadata phụ `rgba(255,255,255,0.82)`, không dùng kiểu `border-l-2` mờ).
- **Bố cục Modal có Sidebar Tab**: Không lặp lại tiêu đề/header riêng ở đầu mỗi tab nội dung (header modal + tab sidebar đang chọn đã thể hiện ngữ cảnh); các nút hành động đặt ở header modal hoặc thanh footer.
- **Nút thao tác trên bảng dữ liệu**:
  - **Thao tác thường** (`Modify`, `Vhost`, `Update`, `Setting`, `Install`, `Login`, `Backup`, `Khôi phục`, `Sửa`, `Chi tiết`, ...): **nền xanh dương, chữ trắng** (`ui-btn ui-btn-primary ui-btn-xs`), bo góc `7px`.
  - **Thao tác xóa / gỡ / nguy hiểm** (`Xoá`, `Uninstall`, `Delete`, `Kill`, `Hủy`, `Chặn`, ...): **nền đỏ, chữ trắng** (`ui-btn ui-btn-danger ui-btn-xs`), bo góc `7px`.
- **Icon SVG thống nhất**: Dùng duy nhất Lucide SVG (`<i data-lucide="...">`), tuyệt đối không dùng OS emoji, không đặt `v-if`/`v-else` trực tiếp lên thẻ `<i>` (luôn bọc trong `<span>`).
