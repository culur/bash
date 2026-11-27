# change-proxy: các kênh proxy và tool đọc từ đâu

Tài liệu này mô tả `change-proxy` đưa proxy tới từng ứng dụng bằng kênh nào, tool nào đọc kênh nào, và những tool chưa được phủ. Code tham chiếu: [`src/proxy/change-proxy.py`](../src/proxy/change-proxy.py).

## Tóm tắt

- **User env là kênh chính.** Nó phủ gần hết CLI: Claude Code CLI, git HTTPS, az, npm, pip.
- **SSH** có kênh riêng, dùng `ProxyCommand`.
- **Claude Desktop** nhận proxy qua cờ khởi động (`change-proxy restart`).
- **Windows system proxy (WinINET)** chỉ được đọc, không được ghi. Edge và các app Windows cổ điển đi theo kênh này, nên phải chỉnh tay trong Settings.

## Bốn kênh

| # | Kênh | change-proxy làm gì | Ai đọc |
| :-- | :-- | :-- | :-- |
| 1 | **User env** `HKCU\Environment`: `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY` | **Ghi** (`EnvTarget`), rồi broadcast `WM_SETTINGCHANGE`. Wrapper `.ps1`/`.cmd` cập nhật luôn shell đang gọi. Git Bash: `eval "$(change-proxy env bash)"` | Claude Code CLI, git (HTTPS), npm/pnpm, az, pip, uv, mise, `curl.exe`, tool Go/Python, PowerShell 7 |
| 2 | **SSH** `~/.ssh/config.d/change-proxy.conf` (được `Include` từ `~/.ssh/config`) | **Ghi** `Match host ... ProxyCommand connect.exe -H <proxy> %h %p` (`render_ssh`) cho các host trong `ssh_proxy_hosts` | `git` qua SSH tới github.com, Azure DevOps (cả ssh của Git Bash lẫn Windows OpenSSH) |
| 3 | **Cờ khởi động Claude Desktop** | `change-proxy restart` tắt hẳn app (kể cả tray), rồi mở lại với `--proxy-server=<url> --proxy-bypass-list=<NO_PROXY + <local>>` (`claude_launch_flags`) | Chỉ Claude Desktop (Electron/Chromium) |
| 4 | **Windows system proxy** (WinINET, `HKCU\...\Internet Settings`) | **Chỉ đọc và cảnh báo** khi lệch profile (`system_proxy_notes`). `doctor` so sánh với hive MSIX của Claude Desktop | Edge, Windows PowerShell 5.1, winget, Store, Office/Teams |

Lý do không ghi kênh 4: một phiên bản cũ ghi thẳng WinINET từ một phiên chạy bên trong Claude Desktop. Giá trị bị đóng băng trong hive registry riêng (MSIX) của app, nên Settings, `inetcpl` hay reboot đều không gỡ được. Chi tiết ở mục `change-proxy` trong [README](../README.md).

Claude Desktop cần kênh 3 vì Electron trên Windows bỏ qua `HTTP(S)_PROXY` và chỉ đọc system proxy, mà change-proxy lại không ghi system proxy.

## Từng tool lấy proxy từ đâu

| Tool | Kênh | Ghi chú |
| :-- | :-- | :-- |
| **Claude Code CLI** (`claude` trong terminal) | 1 | Đọc `HTTPS_PROXY`. Terminal phải mở **sau** khi đổi profile |
| **Claude Code trong tab Code của Desktop** | Gián tiếp qua 1 hoặc 3 | Nhận env của Desktop tại lúc khởi động, nên phải `restart`. **Chưa kiểm chứng** process CLI con có kế thừa `HTTPS_PROXY` khi Desktop được mở qua `Invoke-CommandInDesktopPackage` hay không. Cách chắc chắn nhất: block `env` trong `~/.claude/settings.json` |
| **git** HTTPS | 1 | libcurl đọc `HTTPS_PROXY` |
| **git** SSH | 2 | Env không có tác dụng với SSH |
| **npm / pnpm** | 1 | Giá trị mặc định của `proxy`/`https-proxy` lấy từ env. Nếu `.npmrc` có `proxy=` thì `.npmrc` thắng |
| **az CLI** | 1 | Python `requests` đọc `HTTPS_PROXY`/`NO_PROXY` |
| pip, uv, mise, tool Go, `curl.exe` | 1 | Đọc env chuẩn |
| PowerShell 7 (`Invoke-WebRequest`) | 1, fallback 4 | .NET (Core) đọc env trước, không có mới dùng system proxy |
| **Edge** | 4 | Không đọc env. Đổi trong Settings > Network & internet > Proxy |
| Windows PowerShell 5.1, winget | 4 | .NET Framework/WinINET, bỏ qua env |

## Chưa được phủ

| Tool | Vì sao lọt | Cách xử lý nếu cần |
| :-- | :-- | :-- |
| **Docker Desktop** (pull image) | Daemon dùng proxy trong Docker Desktop Settings, không đọc env của user | Settings > Resources > Proxies |
| **WSL** | Linux không kế thừa env Windows | `WSLENV`, hoặc bật `autoProxy` (lấy từ system proxy, tức kênh 4) |
| Node `fetch` gốc (script tự viết) | Node chỉ đọc env khi bật `NODE_USE_ENV_PROXY=1` (Node 24+) | Đặt biến này, hoặc dùng `undici` `EnvHttpProxyAgent` |
| Java/Gradle | Bỏ qua env | `-Dhttps.proxyHost=... -Dhttps.proxyPort=...` |
| Process đang chạy (VS Code, MCP server, terminal cũ) | Env chỉ được đọc lúc process khởi động | Đóng hẳn rồi mở lại |

## Bảo mật đoạn client → proxy

HTTP proxy **không mã hoá** đoạn từ client tới proxy. Với site HTTPS, nội dung vẫn được TLS của chính website mã hoá. Hai thứ bị lộ trên đường truyền:

- Hostname đích (dòng `CONNECT` và SNI).
- Credential proxy (`Proxy-Authorization`, dạng base64).

Profile `home` (`100.99.1.183:3128`) đặt proxy sau Tailscale, nên đoạn này đi trong WireGuard và client vẫn dùng scheme `http://` bình thường. `https_proxy` trong profile phải là `http://...`. Scheme `https://` (TLS tới proxy) chỉ một số client hỗ trợ.

## Kiểm tra nhanh

Shell: `powershell`, Working Directory: thư mục repo.

```powershell
change-proxy -c
```

`-c` in ra User env, session env, Windows system proxy (chỉ đọc), file SSH và kiểm tra liveness của proxy.

```powershell
change-proxy doctor
```

`doctor` so sánh system proxy thật với giá trị Claude Desktop nhìn thấy trong package MSIX.
