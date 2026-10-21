# Auto-CLI: `ac` & `acs`

Bộ đôi công cụ dòng lệnh (CLI tools) viết bằng **Go**, được thiết kế để chạy bọc (wrap) một tiến trình terminal hoặc bất kỳ lệnh nào trên Windows qua Windows ConPTY API.

Dự án cung cấp 2 lệnh độc lập ngay từ lúc build:
1. **`ac` (Auto-CLI)**: Vòng lặp gửi phím Enter **vô tận** sau mỗi 1 giây nhàn rỗi, không tự ngắt cho đến khi người dùng chuyển sang `MANUAL` hoặc tắt terminal.
2. **`acs` (Auto-CLI-Stop)**: Tự động gửi phím Enter và **tự động dừng (DONE)** sau nhiều lần lặp lại, hỗ trợ cấu hình số lần qua file `.env` và phát Windows Toast notification khi hoàn tất.

Cả 2 lệnh được xây dựng độc lập từ thư mục `cmd/ac` và `cmd/acs`, chia sẻ 100% core engine trong `pkg/engine` (zero code duplication).

---

## ⚡ So sánh `ac` và `acs`

| Đặc điểm | `ac` (Auto-CLI) | `acs` (Auto-CLI-Stop) |
| :--- | :--- | :--- |
| **Cơ chế lặp** | Gửi Enter **mãi mãi** sau mỗi 1s nhàn rỗi (Vô tận) | Gửi Enter và đếm từ `1` đến ngưỡng giới hạn |
| **Cơ chế tự ngắt (DONE)** | ❌ Không tự ngắt | ✅ Tự ngắt sang `🟢 DONE \| ⏸ MANUAL` khi hết số lần thử |
| **Cấu hình file `.env`** | Không cần | ✅ Đọc `MAX_ENTER_COUNT` trong file `.env` tại thư mục chạy lệnh |
| **Windows Toast Notification** | Không (do không có trạng thái DONE) | ✅ Tự động bắn thông báo và dọn dẹp sau 3s (tùy chọn `--no-noti`) |
| **Mục đích sử dụng** | Tác vụ dài, cần tự xác nhận liên tục không dừng | Tác vụ cần tự ngưng khi AI/chương trình đã hoàn thành xong việc |

---

## ✨ Tính năng nổi bật

- **Khởi động siêu tốc & Bọc Terminal Native:** Mặc định sử dụng `cmd.exe` (~25ms) thông qua Windows ConPTY API (`github.com/charmbracelet/x/conpty`), loại bỏ hoàn toàn độ trễ khởi động của .NET CLR.
- **Linh hoạt Shell & Chạy trực tiếp:**
  - `ac` / `acs`: Khởi động Command Prompt (`cmd.exe`) tức thì.
  - `ac --ps` / `acs --ps`: Mở Windows PowerShell (`powershell.exe -NoLogo`).
  - `ac --pwsh` / `acs --pwsh`: Mở PowerShell 7 (`pwsh.exe -NoLogo`).
  - `ac <lệnh>` / `acs <lệnh>`: Chạy trực tiếp công cụ/chương trình mục tiêu (ví dụ: `ac agy`, `acs codex`, `ac python app.py`), không tốn tài nguyên cho shell trung gian.
- **Cơ chế Chuyển Trạng thái Thông minh (Smart Auto Toggle):**
  - **Bật AUTO (2 trường hợp):**
    1. **Double-Enter:** Nhấn phím **Enter 2 lần liên tiếp** trong khoảng thời gian rất ngắn (mặc định `<= 500ms`, có thể tùy chỉnh qua `.env`), công cụ sẽ kích hoạt chế độ Auto để tự động bấm Enter cho các bước xác nhận kế tiếp sau 1 giây nhàn rỗi.
    2. **Gõ ký tự nội dung (chữ cái, chữ số, dấu câu CLI, ký hiệu, khoảng trắng, tiếng Việt) + Enter:** Khi phím vừa gõ ngay trước đó là một ký tự nội dung hợp lệ (chữ cái `a-z`/`A-Z`, số `0-9`, dấu câu/ký hiệu CLI như `.`, `-`, `_`, `"`, `'`, `/`, `\`, `*`, `=`, `:`, `;`, `?`, `!`, khoảng trắng `Space`/`Tab`, hoặc tiếng Việt có dấu) và bạn nhấn `Enter` (ví dụ: `y`, `yes`, `1`, `task1`, `git add .`, `git commit -m "fix"`, `npm run dev `, prompt tiếng Việt...), công cụ sẽ **tự động kích hoạt AUTO ngay lập tức**. *(Các phím điều hướng như 4 phím mũi tên ↑ ↓ ← →, phím chức năng F1-F12, phím xóa Backspace/Delete, phím Esc hoặc phím tắt Ctrl/Alt rồi ấn Enter sẽ không kích hoạt, giữ nguyên chế độ `MANUAL`).*
  - **Tắt sang MANUAL:** Khi bạn gõ **các phím chữ cái `a-z` (hoặc `A-Z`)**, **4 phím mũi tên (↑, ↓, ←, →)**, phím `Esc`, phím `/`, phím cách (Space) hoặc phím xóa (Backspace), chế độ Auto sẽ **ngay lập tức tắt**, đảm bảo bạn thoải mái soạn thảo prompt mà không lo bị tự động gửi phím Enter khi dừng tay suy nghĩ. Các phím khác (như số, ký tự đặc biệt khác...) sẽ không làm tắt trạng thái Auto.
- **Giao diện Không Xâm lấn & Chống Chớp giật (Anti-Flicker Title Bar UI):**
  - Trạng thái hoạt động và bộ đếm thời gian được hiển thị trực tiếp lên **Title Bar** (Thanh tiêu đề), hoàn toàn không làm ảnh hưởng đến giao diện (TUI) của ứng dụng bên trong.
  - **Quy tắc chống chớp giật:** Trong khoảng 0 -> 0.2s (khi terminal đang chạy xuất dữ liệu liên tục), tiêu đề chỉ hiển thị biểu tượng tĩnh `⏳`. Từ 0.2s -> 1.0s (khi bắt đầu nhàn rỗi), tiêu đề chuyển sang `⏳ 0.5s`.

---

## ⚙️ Cấu hình `.env` cho `ac` & `acs`

Cả `ac` và `acs` đều hỗ trợ đọc file cấu hình `.env` đặt tại **thư mục hiện tại đang chạy lệnh (run directory)** hoặc thư mục chứa file thực thi (`bin/`):

Tạo file `.env` cùng thư mục bạn gõ lệnh:
```env
# 1. Thời gian tối đa (mili-giây) giữa 2 lần gõ Enter để bật AUTO (mặc định: 500ms)
# Đặt = 0 nếu muốn quay về chế độ kích hoạt ngay sau 1 lần Enter
DOUBLE_ENTER_TIMEOUT_MS=500

# 2. Số lần lặp lại Enter tối đa trước khi acs báo DONE (chỉ áp dụng cho acs, mặc định: 6)
MAX_ENTER_COUNT=10
```

*(Các tên biến thời gian được hỗ trợ: `DOUBLE_ENTER_TIMEOUT_MS`, `DOUBLE_ENTER_MS`, `DOUBLE_ENTER_INTERVAL_MS`).*
*(Các tên biến số lần Enter được hỗ trợ: `MAX_ENTER_COUNT`, `ACS_MAX_ENTER`, `MAX_ENTER`).*

---

## 📦 Hướng dẫn Biên dịch (Build)

### Cách 1: Tự động qua Wrapper trong `bin/` của Repo (Khuyên dùng)
Khi thư mục `bin/` ở gốc repo `@culur/bash` đã có trong `PATH`, lần đầu bạn chạy `ac` hoặc `acs`, wrapper sẽ tự động gọi `go build` để biên dịch `src/auto-cli/bin/ac.exe` và `src/auto-cli/bin/acs.exe`.

### Cách 2: Sử dụng script build có sẵn trong `src/auto-cli/`
Dự án có sẵn script 1-click để build cả 2 file thực thi vào thư mục `src/auto-cli/bin/`:

- Trên Command Prompt:
  ```cmd
  .\build.bat
  ```
- Trên PowerShell:
  ```powershell
  .\build.ps1
  ```

### Cách 3: Sử dụng lệnh `go build` trực tiếp
```bash
go build -o bin/ac.exe ./cmd/ac
go build -o bin/acs.exe ./cmd/acs
```

---

## 🎮 Hướng dẫn sử dụng

### 1. Dùng `ac` (Vòng lặp Enter vô tận)
```bash
ac                     # Mở CMD với auto-enter vô tận
ac --ps                # Mở PowerShell với auto-enter vô tận
ac agy                 # Chạy trực tiếp lệnh agy
```

### 2. Dùng `acs` (Auto-stop & Báo DONE)
```bash
acs                    # Mở CMD với auto-enter tự dừng (mặc định 6 lần)
acs --ps               # Mở PowerShell
acs --no-noti agy      # Chạy agy và tắt toast notification khi DONE
```

---

## ⚙️ Cấu hình hiển thị tiêu đề trong VS Code

Mặc định, VS Code chỉ hiển thị tên tiến trình gốc (`cmd` hoặc `powershell`) trên tab terminal và bỏ qua các tín hiệu cập nhật tiêu đề từ ứng dụng. Để tab terminal của VS Code hiển thị được trạng thái của `ac` và `acs`:

Thêm cấu hình sau vào file `settings.json` của VS Code (User Settings hoặc file `.vscode/settings.json` của workspace):

```json
{
  "terminal.integrated.tabs.title": "${sequence}"
}
```
