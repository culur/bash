package engine

import (
	"bytes"
	"encoding/base64"
	"fmt"
	"html"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"time"
	"unicode"
	"unicode/utf16"
	"unicode/utf8"
	"unsafe"

	"github.com/charmbracelet/x/conpty"
	"golang.org/x/sys/windows"
	"golang.org/x/term"
)

var (
	kernel32            = windows.NewLazySystemDLL("kernel32.dll")
	procSetConsoleTitle = kernel32.NewProc("SetConsoleTitleW")
)

const (
	IdleTimeout = 1 * time.Second
)

// NotifyFunc là kiểu hàm gửi thông báo notification
type NotifyFunc func(title, message string, duration time.Duration)

// NotifyFn có thể được thay thế trong unit tests
var NotifyFn NotifyFunc = SendWindowsNotification

// PrintHelp in hướng dẫn sử dụng ra màn hình
func PrintHelp(appName string, mode Mode) {
	fmt.Printf("%s - Tự động gửi phím Enter sau 1 giây nhàn rỗi\n", appName)
	if mode == ModeInfinite {
		fmt.Println("Chế độ: Vòng lặp vô tận (không tự ngưng)")
	} else {
		fmt.Println("Chế độ: Tự dừng (DONE) sau nhiều lần lặp (cấu hình qua .env)")
	}
	fmt.Println()
	fmt.Println("Cách dùng:")
	fmt.Printf("  %-25s Mở Command Prompt (cmd.exe) mặc định - Khởi động tức thì\n", appName)
	fmt.Printf("  %-25s Mở Windows PowerShell (kèm cờ -NoLogo)\n", appName+" --ps, -ps")
	fmt.Printf("  %-25s Mở PowerShell 7 (pwsh.exe) nếu có\n", appName+" --pwsh, -pwsh")
	fmt.Printf("  %-25s Chạy trực tiếp công cụ mục tiêu\n", appName+" [--no-noti] <lệnh>")
	fmt.Printf("  %-25s Hiển thị trợ giúp này\n", appName+" -h, --help")
	fmt.Println()
	fmt.Println("Tùy chọn:")
	fmt.Println("  --no-noti, --no-notify   Tắt thông báo Windows Toast khi tác vụ hoàn thành (DONE)")
}

// ParseFlags tách các cờ của auto-cli (như --no-noti) ra khỏi danh sách tham số lệnh
func ParseFlags(args []string) (filteredArgs []string, noNotify bool) {
	filteredArgs = make([]string, 0, len(args))
	parsingFlags := true
	for _, arg := range args {
		if parsingFlags {
			if strings.EqualFold(arg, "--no-noti") || strings.EqualFold(arg, "--no-notify") {
				noNotify = true
				continue
			}
			if !strings.EqualFold(arg, "--ps") && !strings.EqualFold(arg, "-ps") &&
				!strings.EqualFold(arg, "--pwsh") && !strings.EqualFold(arg, "-pwsh") &&
				!strings.EqualFold(arg, "--cmd") && !strings.EqualFold(arg, "-cmd") &&
				!strings.EqualFold(arg, "--powershell") && !strings.EqualFold(arg, "-powershell") {
				parsingFlags = false
			}
		}
		filteredArgs = append(filteredArgs, arg)
	}
	return filteredArgs, noNotify
}

// EncodePowerShellCommand mã hóa một script sang chuỗi UTF-16LE Base64 để truyền vào powershell -EncodedCommand
func EncodePowerShellCommand(script string) string {
	runes := utf16.Encode([]rune(script))
	b := make([]byte, len(runes)*2)
	for i, r := range runes {
		b[i*2] = byte(r)
		b[i*2+1] = byte(r >> 8)
	}
	return base64.StdEncoding.EncodeToString(b)
}

// BuildToastScript sinh ra mã PowerShell tương tác với WinRT Toast API của Windows
func BuildToastScript(title, message, tag, appID string, durationSec int) string {
	escapedTitle := html.EscapeString(title)
	escapedMsg := html.EscapeString(message)

	return fmt.Sprintf(`[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null

$template = '<toast><visual><binding template="ToastGeneric"><text>%s</text><text>%s</text></binding></visual></toast>'
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($template)
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$toast.Tag = "%s"
$toast.Group = "auto-cli"

$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("%s")
$notifier.Show($toast)

Start-Sleep -Seconds %d

[Windows.UI.Notifications.ToastNotificationManager]::History.Remove("%s", "auto-cli", "%s")
`, escapedTitle, escapedMsg, tag, appID, durationSec, tag, appID)
}

// SendWindowsNotification hiển thị Toast Notification trên Windows và tự động gỡ sau một khoảng thời gian
func SendWindowsNotification(title, message string, duration time.Duration) {
	tag := fmt.Sprintf("ac-done-%d", time.Now().UnixNano())
	appID := "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"
	durationSec := int(duration.Seconds())
	if durationSec <= 0 {
		durationSec = 3
	}

	script := BuildToastScript(title, message, tag, appID, durationSec)
	encoded := EncodePowerShellCommand(script)

	cmd := exec.Command("powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-EncodedCommand", encoded)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	_ = cmd.Run()
}

// ResolveCommand phân giải lệnh cần chạy từ danh sách tham số
func ResolveCommand(args []string, printHelpFn func()) (string, []string, error) {
	if len(args) == 0 {
		cmdPath := os.Getenv("COMSPEC")
		if cmdPath == "" {
			var err error
			cmdPath, err = exec.LookPath("cmd.exe")
			if err != nil {
				cmdPath = "cmd.exe"
			}
		}
		return cmdPath, []string{"cmd.exe"}, nil
	}

	first := args[0]
	switch strings.ToLower(first) {
	case "-h", "--help", "/?", "help":
		if printHelpFn != nil {
			printHelpFn()
		}
		os.Exit(0)
	case "--ps", "-ps", "--powershell", "-powershell":
		psPath, err := exec.LookPath("powershell.exe")
		if err != nil {
			psPath = "powershell.exe"
		}
		return psPath, []string{"powershell.exe", "-NoLogo"}, nil
	case "--pwsh", "-pwsh":
		pwshPath, err := exec.LookPath("pwsh.exe")
		if err != nil {
			return "", nil, fmt.Errorf("không tìm thấy PowerShell 7 (pwsh.exe) trong PATH")
		}
		return pwshPath, []string{"pwsh.exe", "-NoLogo"}, nil
	case "--cmd", "-cmd":
		cmdPath := os.Getenv("COMSPEC")
		if cmdPath == "" {
			cmdPath, _ = exec.LookPath("cmd.exe")
		}
		return cmdPath, []string{"cmd.exe"}, nil
	}

	targetCmd := first
	targetArgs := args

	targetPath, err := exec.LookPath(targetCmd)
	if err != nil {
		cmdPath := os.Getenv("COMSPEC")
		if cmdPath == "" {
			cmdPath, _ = exec.LookPath("cmd.exe")
		}
		fallbackArgs := append([]string{"cmd.exe", "/c"}, args...)
		return cmdPath, fallbackArgs, nil
	}

	ext := strings.ToLower(filepath.Ext(targetPath))
	if ext == ".bat" || ext == ".cmd" {
		cmdPath := os.Getenv("COMSPEC")
		if cmdPath == "" {
			cmdPath, _ = exec.LookPath("cmd.exe")
		}
		cmdArgs := append([]string{"cmd.exe", "/c", targetPath}, args[1:]...)
		return cmdPath, cmdArgs, nil
	}

	return targetPath, targetArgs, nil
}

// SetTitle cập nhật tiêu đề cửa sổ terminal
func SetTitle(title string) {
	fmt.Fprintf(os.Stdout, "\x1b]0;%s\x07", title)

	utf16Title, err := windows.UTF16PtrFromString(title)
	if err == nil {
		_, _, _ = procSetConsoleTitle.Call(uintptr(unsafe.Pointer(utf16Title)))
	}
}

// StripTitleSequences loại bỏ các chuỗi ANSI OSC đặt tiêu đề cửa sổ (OSC 0 và OSC 2)
func StripTitleSequences(data []byte) []byte {
	if len(data) < 4 || !bytes.Contains(data, []byte("\x1b]")) {
		return data
	}

	result := make([]byte, 0, len(data))
	i := 0
	for i < len(data) {
		if i+3 < len(data) && data[i] == 0x1b && data[i+1] == ']' && (data[i+2] == '0' || data[i+2] == '2') && data[i+3] == ';' {
			end := -1
			for j := i + 4; j < len(data); j++ {
				if data[j] == 0x07 {
					end = j + 1
					break
				}
				if data[j] == 0x1b && j+1 < len(data) && data[j+1] == '\\' {
					end = j + 2
					break
				}
			}
			if end != -1 {
				i = end
				continue
			}
		}
		result = append(result, data[i])
		i++
	}
	return result
}

// IsTerminalReport kiểm tra chuỗi phản hồi ngầm từ Terminal Emulator
func IsTerminalReport(data []byte) bool {
	if len(data) < 2 || data[0] != 0x1b {
		return false
	}
	if data[1] == ']' {
		return true
	}
	if len(data) >= 3 && data[1] == '[' {
		if len(data) == 3 && (data[2] == 'I' || data[2] == 'O') {
			return true
		}
		if data[2] == '<' {
			return true
		}
		last := data[len(data)-1]
		if last == 'R' {
			for i := 2; i < len(data)-1; i++ {
				if data[i] == ';' {
					return true
				}
			}
		}
		if last == 'c' || last == 't' || last == 'y' || last == 'n' || last == 'u' {
			return true
		}
	}
	return false
}

// ShouldDisableAuto kiểm tra xem phím gõ có tắt chế độ Auto hay không
func ShouldDisableAuto(data []byte) bool {
	if len(data) == 0 {
		return false
	}

	if data[0] == 0x1b {
		// Phím Esc (đơn lẻ hoặc chuỗi chỉ chứa Esc)
		isOnlyEsc := true
		for _, b := range data {
			if b != 0x1b {
				isOnlyEsc = false
				break
			}
		}
		if isOnlyEsc {
			return true
		}

		if len(data) == 3 && (data[1] == '[' || data[1] == 'O') {
			if data[2] >= 'A' && data[2] <= 'D' {
				return true
			}
		}
		if len(data) >= 5 && data[1] == '[' {
			last := data[len(data)-1]
			if last >= 'A' && last <= 'D' {
				return true
			}
		}
		return false
	}

	for _, b := range data {
		if (b >= 'a' && b <= 'z') || (b >= 'A' && b <= 'Z') || b == '/' || b == ' ' || b == '\b' || b == 0x7f || b == 0x1b {
			return true
		}
	}

	return false
}

// CountEnterEvents đếm số lượng sự kiện phím Enter trong buffer dữ liệu.
// Quy tắc:
// - \r\n được tính là 1 lần Enter (tránh tính đúp trên Windows).
// - Đơn lẻ \r hoặc \n được tính là 1 lần Enter.
// - Chuỗi phím Keypad Enter (\x1bOM) được tính là 1 lần Enter.
func CountEnterEvents(data []byte) int {
	count := 0
	i := 0
	for i < len(data) {
		if i+2 < len(data) && data[i] == 0x1b && data[i+1] == 'O' && data[i+2] == 'M' {
			count++
			i += 3
			continue
		}

		if data[i] == '\r' {
			count++
			if i+1 < len(data) && data[i+1] == '\n' {
				i += 2
			} else {
				i++
			}
			continue
		}

		if data[i] == '\n' {
			count++
			i++
			continue
		}

		i++
	}
	return count
}

// IsLetterKey kiểm tra xem một byte có phải là ký tự chữ cái a-z hoặc A-Z hay không.
func IsLetterKey(b byte) bool {
	return (b >= 'a' && b <= 'z') || (b >= 'A' && b <= 'Z')
}

// IsAlphaNumericKey kiểm tra xem một byte có phải là ký tự chữ cái (a-z, A-Z) hoặc chữ số (0-9) hay không.
func IsAlphaNumericKey(b byte) bool {
	return (b >= 'a' && b <= 'z') || (b >= 'A' && b <= 'Z') || (b >= '0' && b <= '9')
}

// IsAutoTriggerRune kiểm tra xem một rune có phải là ký tự nhập liệu hợp lệ
// (chữ cái a-z/A-Z, chữ số 0-9, dấu câu/ký hiệu CLI như ., -, _, ", ', /, \, *, =, :, ;, ?, !, khoảng trắng Space/Tab, Unicode tiếng Việt...)
// để khi người dùng nhấn Enter ngay sau nó thì sẽ tự động kích hoạt chế độ AUTO.
// Các ký tự điều khiển (Control characters, Escape, Backspace, DEL) sẽ trả về false.
func IsAutoTriggerRune(r rune) bool {
	if r == ' ' || r == '\t' {
		return true
	}
	if unicode.IsControl(r) {
		return false
	}
	if unicode.IsLetter(r) || unicode.IsDigit(r) || unicode.IsNumber(r) {
		return true
	}
	if unicode.IsPunct(r) || unicode.IsSymbol(r) {
		return true
	}
	return unicode.IsPrint(r)
}

// IsAutoTriggerKey kiểm tra xem một byte đơn ASCII có phải là phím hợp lệ để kích hoạt AUTO trước Enter hay không.
func IsAutoTriggerKey(b byte) bool {
	if b < 0x20 || b == 0x7f {
		return b == '\t'
	}
	return true
}

// EndsWithAutoTriggerKey kiểm tra xem chuỗi buffer kết thúc bằng một phím hợp lệ để kích hoạt AUTO trước Enter hay không.
// Các trường hợp đuôi là phím mũi tên (\x1b[A, \x1bOA), phím chức năng hoặc tổ hợp phím (Alt+..., Ctrl+...)
// sẽ được nhận diện và loại trừ, trả về false.
func EndsWithAutoTriggerKey(data []byte) bool {
	if len(data) == 0 {
		return false
	}

	// 1. Loại trừ nếu phần đuôi là một Escape Sequence (như phím mũi tên \x1b[A, F-keys \x1bOP, Alt combo \x1ba...)
	lastEsc := bytes.LastIndexByte(data, 0x1b)
	if lastEsc != -1 {
		seq := data[lastEsc:]
		if len(seq) <= 6 {
			return false
		}
	}

	// 2. Decode rune cuối cùng để hỗ trợ cả ký tự đa byte UTF-8 (tiếng Việt có dấu)
	r, size := utf8.DecodeLastRune(data)
	if r == utf8.RuneError && size <= 1 {
		return false
	}

	return IsAutoTriggerRune(r)
}

// EndsWithAlphaNumeric kiểm tra xem chuỗi buffer kết thúc bằng một phím chữ cái (a-z, A-Z) hoặc chữ số (0-9) hay không.
// Các trường hợp đuôi là phím mũi tên (\x1b[A, \x1bOA), phím chức năng hoặc tổ hợp phím (Alt+a \x1ba)
// có chứa byte chữ cái/số nhưng là một phần của Escape Sequence sẽ trả về false.
func EndsWithAlphaNumeric(data []byte) bool {
	if len(data) == 0 {
		return false
	}
	lastByte := data[len(data)-1]
	if !IsAlphaNumericKey(lastByte) {
		return false
	}
	lastEsc := bytes.LastIndexByte(data, 0x1b)
	if lastEsc != -1 {
		seq := data[lastEsc:]
		if len(seq) <= 6 {
			return false
		}
	}
	return true
}

// EndsWithLetter kiểm tra xem chuỗi buffer kết thúc bằng phím hợp lệ để kích hoạt AUTO trước Enter hay không.
// Giữ hàm này để tương thích hoàn toàn với các unit test và package bên ngoài.
func EndsWithLetter(data []byte) bool {
	return EndsWithAutoTriggerKey(data)
}

// FirstEnterIndex tìm vị trí bắt đầu của phím Enter đầu tiên trong buffer, trả về -1 nếu không có Enter.
func FirstEnterIndex(data []byte) int {
	i := 0
	for i < len(data) {
		if i+2 < len(data) && data[i] == 0x1b && data[i+1] == 'O' && data[i+2] == 'M' {
			return i
		}
		if data[i] == '\r' || data[i] == '\n' {
			return i
		}
		i++
	}
	return -1
}

// LastEnterEndIndex tìm vị trí kết thúc ngay sau phím Enter cuối cùng trong buffer, trả về -1 nếu không có Enter.
func LastEnterEndIndex(data []byte) int {
	lastEnd := -1
	i := 0
	for i < len(data) {
		if i+2 < len(data) && data[i] == 0x1b && data[i+1] == 'O' && data[i+2] == 'M' {
			i += 3
			lastEnd = i
			continue
		}
		if data[i] == '\r' {
			if i+1 < len(data) && data[i+1] == '\n' {
				i += 2
			} else {
				i++
			}
			lastEnd = i
			continue
		}
		if data[i] == '\n' {
			i++
			lastEnd = i
			continue
		}
		i++
	}
	return lastEnd
}

// DoubleEnterHandler quản lý logic chuyển đổi trạng thái khi người dùng nhập phím.
type DoubleEnterHandler struct {
	Timeout          time.Duration
	LastEnterTime    time.Time
	LastKeyWasLetter bool
}

// ProcessKeypress xử lý buffer data từ Stdin tại thời điểm now.
// Trả về:
// - activateAuto: kích hoạt chế độ AUTO (autoEnabled=1, waitingPrompt=0, enterCount=0)
// - disableAuto: tắt chế độ AUTO về MANUAL (autoEnabled=0, enterCount=0)
// - resetEnterCount: reset bộ đếm enterCount về 0
func (h *DoubleEnterHandler) ProcessKeypress(data []byte, isAuto bool, now time.Time) (activateAuto, disableAuto, resetEnterCount bool) {
	enters := CountEnterEvents(data)

	if enters == 0 {
		h.LastEnterTime = time.Time{}
		h.LastKeyWasLetter = EndsWithAutoTriggerKey(data)
		if ShouldDisableAuto(data) {
			return false, true, true
		}
		return false, false, false
	}

	// enters > 0: Có ít nhất 1 lần Enter trong buffer
	firstEnterIdx := FirstEnterIndex(data)
	prevWasTriggerKey := false
	if firstEnterIdx > 0 {
		prevWasTriggerKey = EndsWithAutoTriggerKey(data[:firstEnterIdx])
	} else {
		prevWasTriggerKey = h.LastKeyWasLetter
	}

	// Cập nhật lại LastKeyWasLetter theo các phím sau lần Enter cuối (nếu có)
	lastEnterEnd := LastEnterEndIndex(data)
	if lastEnterEnd != -1 && lastEnterEnd < len(data) {
		h.LastKeyWasLetter = EndsWithAutoTriggerKey(data[lastEnterEnd:])
	} else {
		h.LastKeyWasLetter = false
	}

	// Trường hợp 2: Ký tự gõ ngay trước Enter là ký tự nội dung hợp lệ (chữ, số, ký tự CLI, unicode, space...) -> kích hoạt AUTO ngay lập tức
	if prevWasTriggerKey {
		h.LastEnterTime = time.Time{}
		return true, false, true
	}

	// Trường hợp cấu hình timeout <= 0: tương thích chế độ 1 lần Enter truyền thống
	if h.Timeout <= 0 {
		h.LastEnterTime = time.Time{}
		return true, false, true
	}

	// Trường hợp 1: Nhận được 2 lần Enter trở lên trong cùng 1 lần đọc
	if enters >= 2 {
		h.LastEnterTime = time.Time{}
		return true, false, true
	}

	// enters == 1 và không có chữ cái liền trước
	if isAuto {
		h.LastEnterTime = time.Time{}
		return false, false, true
	}

	// Trường hợp 1: Đang ở MANUAL hoặc DONE: kiểm tra khoảng thời gian với lần gõ Enter trước đó (Double Enter)
	if !h.LastEnterTime.IsZero() && now.Sub(h.LastEnterTime) <= h.Timeout {
		h.LastEnterTime = time.Time{}
		return true, false, true
	}

	h.LastEnterTime = now
	return false, false, false
}

// ComputeTitle tính toán chuỗi tiêu đề phù hợp với trạng thái hiện tại
func ComputeTitle(appName string, mode Mode, isAuto bool, isWaiting bool, idleTime time.Duration, enterCount int) string {
	if isWaiting {
		return fmt.Sprintf("%s | 🟢 DONE | ⏸ MANUAL", appName)
	}
	if !isAuto {
		return fmt.Sprintf("%s | ⏸ MANUAL", appName)
	}

	if mode == ModeInfinite {
		if enterCount >= 1 {
			return fmt.Sprintf("%s | 🚀 ENTER", appName)
		}
	} else {
		if enterCount == 1 {
			return fmt.Sprintf("%s | 🚀 ENTER", appName)
		}
		if enterCount > 1 {
			return fmt.Sprintf("%s | 🚀 ENTER (%d)", appName, enterCount)
		}
	}

	if idleTime < 200*time.Millisecond {
		return fmt.Sprintf("%s | ⏳", appName)
	}
	return fmt.Sprintf("%s | ⏳ 0.5s", appName)
}

// Run khởi chạy vòng lặp chính của engine theo cấu hình đã cung cấp
func Run(cfg Config) {
	if cfg.AppName == "" {
		cfg.AppName = "auto-cli"
	}

	cwd, _ := os.Getwd()
	maxEnterCount := cfg.MaxEnterCount
	if maxEnterCount <= 0 {
		maxEnterCount = LoadEnvMaxEnter(cwd, DefaultMaxEnterCount)
	}
	doubleEnterTimeout := cfg.DoubleEnterTimeout
	if doubleEnterTimeout == 0 {
		doubleEnterTimeout = LoadEnvDoubleEnterTimeout(cwd, DefaultDoubleEnterTimeout)
	}

	filteredArgs, noNotify := ParseFlags(os.Args[1:])
	targetPath, targetArgs, err := ResolveCommand(filteredArgs, func() {
		PrintHelp(cfg.AppName, cfg.Mode)
	})
	if err != nil {
		fmt.Printf("Lỗi: %v\n", err)
		return
	}

	w, h, err := term.GetSize(int(os.Stdout.Fd()))
	if err != nil {
		w, h = 80, 24
	}

	ptmx, err := conpty.New(w, h, 0)
	if err != nil {
		fmt.Printf("Error starting conpty: %v\n", err)
		return
	}
	defer func() { _ = ptmx.Close() }()

	_, handle, err := ptmx.Spawn(
		targetPath,
		targetArgs,
		&syscall.ProcAttr{
			Env: os.Environ(),
		},
	)
	if err != nil {
		fmt.Printf("Error spawning process '%s': %v\n", targetPath, err)
		return
	}

	oldState, err := term.MakeRaw(int(os.Stdin.Fd()))
	if err != nil {
		fmt.Printf("Error setting raw mode: %v\n", err)
		return
	}
	defer func() { _ = term.Restore(int(os.Stdin.Fd()), oldState) }()
	defer SetTitle("")

	// Shared state
	var lastActivityUnixNano int64 = time.Now().UnixNano()
	var autoEnabled int32 = 0
	var ptyActivitySeq int64 = 0
	var waitingPrompt int32 = 0
	var enterCount int32 = 0

	updateActivity := func() {
		atomic.StoreInt64(&lastActivityUnixNano, time.Now().UnixNano())
	}

	done := make(chan struct{})

	// Goroutine 1: Read from Stdin and write to pty
	go func() {
		buf := make([]byte, 1024)
		enterHandler := DoubleEnterHandler{
			Timeout: doubleEnterTimeout,
		}
		for {
			n, err := os.Stdin.Read(buf)
			if err != nil {
				if err != io.EOF {
					fmt.Printf("\r\nError reading stdin: %v\r\n", err)
				}
				break
			}
			if n > 0 {
				data := buf[:n]

				if IsTerminalReport(data) {
					_, _ = ptmx.Write(data)
					continue
				}

				updateActivity()

				isAuto := atomic.LoadInt32(&autoEnabled) == 1
				activateAuto, disableAuto, resetCount := enterHandler.ProcessKeypress(data, isAuto, time.Now())

				if activateAuto {
					atomic.StoreInt32(&autoEnabled, 1)
					atomic.StoreInt32(&waitingPrompt, 0)
					atomic.StoreInt32(&enterCount, 0)
				} else if disableAuto {
					atomic.StoreInt32(&autoEnabled, 0)
					atomic.StoreInt32(&enterCount, 0)
				} else if resetCount {
					atomic.StoreInt32(&enterCount, 0)
				}

				_, _ = ptmx.Write(data)
			}
		}
		close(done)
	}()

	// Goroutine 2: Read from pty and write to Stdout
	go func() {
		buf := make([]byte, 1024)
		for {
			n, err := ptmx.Read(buf)
			if err != nil {
				if err != io.EOF {
					// pty is closed
				}
				break
			}
			if n > 0 {
				atomic.AddInt64(&ptyActivitySeq, 1)
				updateActivity()
				filtered := StripTitleSequences(buf[:n])
				if len(filtered) > 0 {
					_, _ = os.Stdout.Write(filtered)
				}
			}
		}
		close(done)
	}()

	// Goroutine 3: Watcher/Timer & UI (Title Bar)
	go func() {
		ticker := time.NewTicker(100 * time.Millisecond)
		defer ticker.Stop()

		lastW, lastH := w, h
		var lastEnterSeq int64 = -1
		var lastRenderedTitle string
		var lastTitleRenderTime time.Time

		for {
			select {
			case <-done:
				return
			case <-ticker.C:
				lastActivity := time.Unix(0, atomic.LoadInt64(&lastActivityUnixNano))
				idleTime := time.Since(lastActivity)
				isAuto := atomic.LoadInt32(&autoEnabled) == 1
				isWaiting := atomic.LoadInt32(&waitingPrompt) == 1
				currentSeq := atomic.LoadInt64(&ptyActivitySeq)
				currentEnterCount := int(atomic.LoadInt32(&enterCount))

				if !isAuto || (currentEnterCount > 0 && currentSeq != lastEnterSeq) {
					currentEnterCount = 0
					atomic.StoreInt32(&enterCount, 0)
					lastEnterSeq = -1
				}

				if isAuto && idleTime >= IdleTimeout {
					if cfg.Mode == ModeInfinite {
						// Chế độ vô tận (ac): gửi Enter liên tục sau mỗi idleTimeout
						currentEnterCount = 1
						atomic.StoreInt32(&enterCount, 1)
						lastEnterSeq = atomic.LoadInt64(&ptyActivitySeq)
						_, _ = ptmx.Write([]byte{'\r'})
						updateActivity()
					} else {
						// Chế độ tự dừng (acs): đếm tới maxEnterCount
						if currentEnterCount < maxEnterCount {
							currentEnterCount++
							atomic.StoreInt32(&enterCount, int32(currentEnterCount))
							lastEnterSeq = atomic.LoadInt64(&ptyActivitySeq)
							_, _ = ptmx.Write([]byte{'\r'})
							updateActivity()
						} else {
							// Hoàn thành!
							atomic.StoreInt32(&autoEnabled, 0)
							atomic.StoreInt32(&waitingPrompt, 1)
							atomic.StoreInt32(&enterCount, 0)
							currentEnterCount = 0
							lastEnterSeq = -1
							isAuto = false
							isWaiting = true

							if !noNotify {
								go NotifyFn(fmt.Sprintf("%s | Hoàn thành", cfg.AppName), "Tác vụ đã hoàn tất (🟢 DONE)", 3*time.Second)
							}
						}
					}
				}

				title := ComputeTitle(cfg.AppName, cfg.Mode, isAuto, isWaiting, idleTime, currentEnterCount)

				now := time.Now()
				if title != lastRenderedTitle || now.Sub(lastTitleRenderTime) >= time.Second {
					SetTitle(title)
					lastRenderedTitle = title
					lastTitleRenderTime = now
				}

				curW, curH, err := term.GetSize(int(os.Stdout.Fd()))
				if err == nil && (curW != lastW || curH != lastH) {
					_ = ptmx.Resize(curW, curH)
					lastW, lastH = curW, curH
				}
			}
		}
	}()

	_, _ = windows.WaitForSingleObject(windows.Handle(handle), windows.INFINITE)
}
