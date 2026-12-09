# PressPanel Design System & UX/UI Design Patterns

Tài liệu trích xuất toàn bộ **Design Tokens**, **Core CSS Classes**, **Component Library**, **Layout Architecture** và **UX/UI Design Patterns** từ PressPanel để tái sử dụng cho các dự án web app / admin panel khác.

---

## 1. Triết lý & Nguyên tắc cốt lõi

1. **Enterprise Compact Density**: Nền tảng hướng tới dashboard/control panel mật độ thông tin cao nhưng gọn gàng (`html { font-size: 14.4px }`, bảng `12px`, control cao `32px–38px`).
2. **Unified `7px` Radius**: Toàn bộ khối chứa và điều khiển (`card`, `modal`, `table wrap`, `tab`, `toolbar`, `button`, `input`, `select`, `alert`, `toast`, `code block`) **bắt buộc dùng `border-radius: 7px`**. Ngoại lệ duy nhất là phần tử tròn/viên thuốc hoàn chỉnh (`avatar`, `status dot`, `switch toggle`, `badge`, `progress bar` dùng `9999px` / `50%`).
3. **Dual Theme (Dark-First + Light Semantic)**: Hỗ trợ chuyển đổi mượt qua class `html.dark` / `html.light` (mặc định Dark) bằng CSS Variables, không hardcode màu trong component.
4. **Unified Open-Source SVG Icons (Lucide)**: Dùng duy nhất 1 bộ icon SVG (**Lucide**, `stroke-width: 1.75`), **tuyệt đối không dùng OS emoji** (`🚀`, `✅`, `⚠️`, ...) trong giao diện. Khi dùng Vue `v-if`/`v-else` với `<i data-lucide="...">`, luôn bọc trong `<span>` để tránh lỗi DOM patching của Vue khi Lucide thay `<i>` thành `<svg>`.
5. **No-Build Friendly**: Thiết kế tương thích cả hệ thống có bundler (Vite/Webpack) lẫn mô hình no-build (Tailwind CDN + CSS Variables + Vue 3 Global).

---

## 2. Design Tokens (`tokens.css`)

### 2.1. Bảng màu Semantic (Light & Dark)

| Nhóm | Token | Light (`html.light`) | Dark (`html.dark`) | Mục đích |
| :--- | :--- | :--- | :--- | :--- |
| **Canvas & Surface** | `--bg-canvas` | `#f8fafc` | `#0b0f17` | Nền trang chính (`<main>`) |
| | `--bg-surface` | `#ffffff` | `#111827` | Nền Card, Modal, Header, Table |
| | `--bg-surface-subtle` | `#f1f5f9` | `#0f1522` | Nền Input, Footer, Sub-header |
| | `--bg-surface-hover` | `#e2e8f0` | `#182234` | Trạng thái hover của control/surface |
| | `--bg-table-head` | `#f8fafc` | `#0d1421` | Header bảng dữ liệu |
| | `--bg-table-row-hover` | `rgba(37, 99, 235, 0.055)` | `rgba(59, 130, 246, 0.08)` | Hover dòng bảng |
| | `--bg-tab-hover` | `rgba(15, 23, 42, 0.055)` | `rgba(148, 163, 184, 0.10)` | Hover tab chưa active |
| **Sidebar (Fixed Dark)** | `--bg-sidebar` | `#0d1624` | `#0d1624` | Nền sidebar (giữ tối ở cả 2 theme) |
| | `--bg-sidebar-subtle` | `#0a111c` | `#0a111c` | Header logo trong sidebar |
| | `--bg-sidebar-hover` | `#152236` | `#152236` | Hover item sidebar |
| **Brand & Action** | `--color-primary` | `#2563eb` | `#3b82f6` | Nút chính, tab active, focus ring |
| | `--color-primary-hover` | `#1d4ed8` | `#2563eb` | Hover nút chính |
| | `--color-primary-soft` | `rgba(37, 99, 235, 0.1)` | `rgba(59, 130, 246, 0.14)` | Nền icon badge, soft button |
| | `--color-secondary` | `#475569` | `#64748b` | Hành động phụ |
| **Text** | `--text-primary` | `#0f172a` | `#f1f5f9` | Tiêu đề, nội dung chính |
| | `--text-secondary` | `#475569` | `#cbd5e1` | Nhãn, mô tả phụ |
| | `--text-muted` | `#64748b` | `#94a3b8` | Caption, placeholder, metadata |
| | `--text-inverse` | `#ffffff` | `#ffffff` | Chữ trên nền solid (Primary/Danger) |
| **Borders** | `--border-default` | `#e2e8f0` | `#1f293d` | Viền card, bảng, input |
| | `--border-strong` | `#cbd5e1` | `#334155` | Viền hover, empty state dashed |
| **Status** | `--color-success` / `-soft` | `#059669` / `rgba(5,150,105,0.1)` | `#10b981` / `rgba(16,185,129,0.14)` | Thành công / Active |
| | `--color-warning` / `-soft` | `#d97706` / `rgba(217,119,6,0.1)` | `#f59e0b` / `rgba(245,158,11,0.14)` | Cảnh báo |
| | `--color-error` / `-soft` | `#dc2626` / `rgba(220,38,38,0.1)` | `#ef4444` / `rgba(239,68,68,0.14)` | Lỗi / Xóa / Danger |
| | `--color-info` / `-soft` | `#0284c7` / `rgba(2,132,199,0.1)` | `#0ea5e9` / `rgba(14,165,233,0.14)` | Thông tin |

### 2.2. Typography, Shape, Elevation, Z-Index & Motion

```css
:root {
  /* Fonts */
  --font-sans: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
  --font-mono: 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;

  /* Shape — Đồng bộ 7px */
  --radius-sm: 7px;
  --radius-md: 7px;
  --radius-lg: 7px;
  --radius-card: 7px;
  --radius-control: 7px;
  --radius-full: 9999px;

  /* Z-Index Scale */
  --z-base: 0;
  --z-sticky: 20;
  --z-header: 30;
  --z-dropdown: 40;
  --z-drawer: 50;
  --z-modal: 60;
  --z-toast: 70;

  /* Motion */
  --duration-fast: 150ms;
  --duration-normal: 200ms;
  --ease-standard: cubic-bezier(0.4, 0, 0.2, 1);
  --ease-out-expo: cubic-bezier(0.16, 1, 0.3, 1);
}
```

**Typography Scale (`components.css`)**:
- `.ui-h1`: `1.125rem` / `1.5rem`, weight `700`, tracking `-0.015em`
- `.ui-h2`: `1rem` / `1.4rem`, weight `600`, tracking `-0.01em`
- `.ui-h3`: `0.875rem` / `1.25rem`, weight `600`
- `.ui-body`: `0.8125rem` / `1.25rem`
- `.ui-small`: `0.75rem` / `1.125rem`, color `var(--text-secondary)`
- `.ui-caption`: `0.6875rem` / `1rem`, weight `500`, color `var(--text-muted)`
- `.brand-wordmark`: `'Black Ops One'`, weight `400`, letter-spacing `0.025em` (chỉ dùng cho logo wordmark).

---

## 3. Hệ thống Thành phần UI (Component System)

### 3.1. Page Header (`.ui-page-header`)
Cấu trúc đầu trang chuẩn gồm:
- **Trái**: Breadcrumb (tùy chọn) + `.ui-page-icon` (`34px × 34px`, nền `--color-primary-soft`, icon `--color-primary`) + Title (`.ui-h1`) + Badge (`.ui-badge-info`, tùy chọn) + Description (`.ui-page-desc`).
- **Phải**: `.ui-page-header-actions` chứa các nút hành động chính của trang.

### 3.2. Buttons (`.ui-btn`)
- **Kích thước**:
  - `.ui-btn-xs`: `h: 1.75rem (28px)`, `px: 0.625rem`, `font: 0.71875rem` (dùng cho nút thao tác trong bảng).
  - `.ui-btn-sm`: `h: 2rem (32px)`, `px: 0.75rem`, `font: 0.75rem` (dùng cho toolbar, header action).
  - `.ui-btn-md`: `h: 2.25rem (36px)`, `px: 1rem`, `font: 0.875rem`.
  - `.ui-btn-lg`: `h: 2.5rem (40px)`, `px: 1.25rem`, `font: 0.875rem`.
- **Biến thể (Variants)**:
  - Solid: `.ui-btn-primary` (xanh dương, chữ `#fff`), `.ui-btn-danger` (đỏ, chữ `#fff`).
  - Neutral: `.ui-btn-secondary` (nền subtle, có viền), `.ui-btn-outline` (trong suốt, có viền), `.ui-btn-ghost` (trong suốt, không viền).
  - Soft: `.ui-btn-soft-primary`, `.ui-btn-soft-danger`, `.ui-btn-soft-warning`, `.ui-btn-soft-success`.
- **Trạng thái tương tác**:
  - `:active:not(:disabled)` -> `transform: scale(0.98)` (micro-feedback).
  - `.ui-btn-loading` / `button.is-auto-loading` -> `opacity: 0.68`, `cursor: wait`, `pointer-events: none`, hiển thị `.pp-auto-spinner`.

### 3.3. Hệ thống Tab chuẩn 3 cấp

| Cấp | Class | Kiểu hiển thị | Trạng thái Active | Vị trí dùng |
| :--- | :--- | :--- | :--- | :--- |
| **1. Tab ngang chính** | `.ui-tabs-bar` > `.ui-tabs-list` > `.ui-tab` | Thanh ngang bo `7px`, có thể kèm `.ui-tab-count` | Nền `var(--color-primary)`, chữ `#fff`, shadow nhẹ | Đầu trang phân loại lớn (VD: Tất cả / PHP / App Hệ Thống) |
| **2. Tab ngang phụ** | `.ui-subtabs-bar` > `.ui-subtabs-list` > `.ui-subtab` | Thanh gạch chân, `overflow-y: hidden`, ẩn scrollbar | Chữ `var(--color-primary)`, gạch chân `2px` bằng `::after` | Chuyển sub-section trong trang hoặc trong modal (thêm `.ui-subtabs-flush` trong modal) |
| **3. Tab dọc / Danh sách** | `.ui-vtabs` > `.ui-vtab` | Cột dọc, icon + label bên trái, `.ui-vtab-meta` (mono) bên phải | Nền `var(--color-primary)`, chữ `#fff`, metadata `rgba(255,255,255,0.82)` | Sidebar trong Modal cấu hình, danh sách chọn tệp nhật ký (Logs) |

### 3.4. Toolbar & Stat Card
- `.ui-toolbar`: Thanh công cụ ngang (`flex-wrap`, `justify-between`, `padding: 0.75rem 1rem`, nền `--bg-surface`, viền `--border-default`, bo `7px`). Bên trái đặt nút tạo mới/lọc nhanh; bên phải đặt ô tìm kiếm & nút refresh.
- `.ui-stat-card`: Khối KPI (`padding: 1rem`, nền `--bg-surface`, viền `--border-default`, bo `7px`, `--shadow-sm`).

### 3.5. Form Controls
- **Label**: `.ui-label` (`0.75rem`, `font-weight: 600`, `--text-secondary`, `mb: 0.375rem`).
- **Input / Select / Textarea**: `.ui-input`, `.ui-select`, `.ui-textarea`
  - Chiều cao mặc định: `2.375rem (38px)` (`-sm`: `32px`, `-lg`: `44px`).
  - Nền `--bg-surface-subtle`, khi `:focus` chuyển nền `--bg-surface`, viền `--color-primary`, ring `0 0 0 3px var(--color-primary-soft)`.
  - Trạng thái lỗi: `.ui-input-error` + thông báo `.ui-field-error`.
- **Switch (`.ui-switch`)**: Viên thuốc `36px × 20px`, `data-checked="true"` đổi nền `--color-primary` và trượt thumb `1rem`.

### 3.6. Data Display (Card, Table, Badge, Avatar)
- **Card (`.ui-card`)**: Nền `--bg-surface`, viền `--border-default`, bo `7px`. Dùng `.ui-card-hover` cho card có thể click.
- **Table (`.ui-table-wrap` > `.ui-table`)**:
  - `thead th`: Nền `--bg-table-head`, chữ `--text-muted`, `0.6875rem (11px)`, `uppercase`, `letter-spacing: 0.04em`.
  - `tbody td`: Padding `0.6875rem 0.75rem`, cell đầu/cuối `1rem`, `vertical-align: middle`.
  - Hover dòng: `--bg-table-row-hover`.
  - Tích hợp trạng thái `loading` (Skeleton), `empty` (EmptyState) và phân trang ở footer bảng (`ui-table`).
- **Badge (`.ui-badge`)**: Pill `9999px`, `0.75rem`, weight `600`, có 5 variant (`neutral`, `success`, `warning`, `error`, `info`), hỗ trợ `dot` trạng thái phía trước.

### 3.7. Overlays & Feedback
- **Modal (`.ui-modal-backdrop` + `.ui-modal-panel`)**:
  - Backdrop `rgba(0,0,0,0.6)`, `max-height: 90vh`, flex column (`header` cố định, `body` cuộn `.custom-scrollbar`, `footer` nền `--bg-surface-subtle` căn phải).
  - Animation vào: `uiModalIn` (`200ms cubic-bezier(0.16, 1, 0.3, 1)`). Hỗ trợ đóng bằng phím `Escape` và click backdrop.
  - Kích thước chuẩn: `sm` (`max-w-md`), `md` (`max-w-xl`), `lg` (`max-w-3xl`), `xl` (`max-w-5xl`).
- **Drawer (`UiDrawer`)**: Trượt từ cạnh phải (`fixed inset-0 z-50 flex justify-end`), chiều rộng mặc định `max-w-lg`.
- **SweetAlert2 Alignment**:
  - Popup chuẩn hóa chiều rộng compact enterprise `24.5rem` (`~392px`), nền `--bg-surface`, viền `--border-default`, bo `7px`.
  - Thay thế hoàn toàn `alert()`/`confirm()` gốc của trình duyệt bằng `uiToast(msg, type)`, `uiAlert(msg, type)`, `uiConfirm({ title, message, confirmText, cancelText, variant })`.

---

## 4. Layout Shell & UX/UI Patterns

### 4.1. App Shell (Sidebar + Sticky Header + Canvas)
1. **Sidebar (`<aside>`)**:
   - Cố định dark (`#0d1624`), rộng `w-60 (240px)` trên desktop, drawer trượt `w-64 (256px)` trên mobile (`z-drawer: 50`).
   - Trên cùng là Brand Header cao `h-14 (56px)` nền `#0a111c`, logo `34×34px` bo `7px`, wordmark + badge `PRO` + tagline.
   - Menu phân nhóm rõ ràng bằng section label `10px uppercase tracking-wider text-slate-500` (VD: `Tổng Quan`, `Website & Dữ Liệu`, `Hệ Thống`).
2. **Top Header (`<header>`)**:
   - Cao `h-14 (56px)`, `sticky top-0 z-header`, nền `--bg-surface`, viền dưới `--border-default`.
   - Chứa nút toggle sidebar (mobile), breadcrumb/ngữ cảnh hiện tại, công cụ nhanh (theme toggle, thông báo, user menu).
3. **Main Content (`<main>`)**:
   - `flex-1 p-4 sm:p-5 overflow-y-auto custom-scrollbar bg-canvas`.
   - Nội dung trang luôn giới hạn `max-w-7xl mx-auto space-y-4` để tránh dòng quá dài trên màn hình siêu rộng.

### 4.2. Pattern Bảng Dữ Liệu & Nút Thao Tác (Table Action Policy)
- **Phân tầng màu nút trong cột Actions của bảng**:
  - **Thao tác thường** (`Assign`, `Modify`, `Setting`, `Update`, `Login`, `Backup`, `Khôi phục`, `Chi tiết`...): luôn dùng `ui-btn ui-btn-primary ui-btn-xs` (nền xanh dương, chữ trắng).
  - **Thao tác xóa / nguy hiểm** (`Xoá`, `Delete`, `Uninstall`, `Kill`, `Hủy`, `Chặn`...): luôn dùng `ui-btn ui-btn-danger ui-btn-xs` (nền đỏ, chữ trắng).
- **Thông tin phụ dưới tên chính trong bảng**: Đặt 1 dòng mô tả nhỏ `text-[11px] text-muted` ngay dưới tên item (VD: dưới `db_name` hiển thị Web App đang gán hoặc trạng thái `Chưa gán Web App`).

### 4.3. Pattern Modal có Sidebar Tab
- Khi modal có nhiều nhóm cấu hình phức tạp: dùng layout 2 cột (`aside` bên trái chứa `.ui-vtabs` + `.ui-vtab`, bên phải là vùng nội dung cuộn).
- **Không lặp lại tiêu đề/header riêng** ở đầu mỗi tab nội dung bên phải vì Header Modal + Tab Sidebar đang active đã thể hiện đầy đủ ngữ cảnh.
- Các nút hành động (`Hủy`, `Lưu`) đặt ở header modal hoặc footer modal cố định.

### 4.4. Pattern Phản hồi Tác vụ & Chống Click Đúp
- Mọi nút gọi API bất đồng bộ nên chuyển sang trạng thái loading (`disabled`, `opacity: 0.68`, spinner `.pp-auto-spinner`) trong suốt quá trình xử lý.
- Thành công -> đóng modal (nếu có) + `uiToast('...', 'success')` ở góc `bottom-end` (tự tắt sau `2.6s`).
- Thất bại -> giữ modal mở để người dùng không mất dữ liệu đang nhập, hiển thị `uiAlert` hoặc lỗi inline `.ui-field-error`.
- Thao tác phá hủy (Xóa, Gỡ, Reset) -> bắt buộc qua `uiConfirm({ variant: 'danger', reverseButtons: true })` trước khi thực thi.

---

## 5. Checklist Áp Dụng Cho Dự Án Mới

1. **Copy `tokens.css` & `components.css`**: Giữ nguyên toàn bộ CSS variables (`--bg-*`, `--color-*`, `--text-*`, `--border-*`, `--radius-*`), chỉ đổi `--color-primary` nếu dự án có màu thương hiệu khác.
2. **Cấu hình Tailwind (nếu dùng)**: Map `borderRadius` tất cả về `'7px'` và map `colors` trỏ vào CSS variables để dùng chung class tiện ích như `bg-surface`, `text-main`, `border-default`.
3. **Cài Lucide Icons**: Dùng `<i data-lucide="...">` thống nhất `stroke-width="1.75"`, tuyệt đối không chèn OS emoji vào UI.
4. **Dùng đúng 3 cấp Tab & chuẩn nút bảng**: `.ui-tabs-bar` / `.ui-subtabs-bar` / `.ui-vtabs` và `.ui-btn-primary.ui-btn-xs` vs `.ui-btn-danger.ui-btn-xs`.
5. **Thay `alert`/`confirm` mặc định**: Dùng wrapper SweetAlert2 (`uiToast`, `uiAlert`, `uiConfirm`) đã style đồng bộ Dark/Light và bo góc `7px`.
