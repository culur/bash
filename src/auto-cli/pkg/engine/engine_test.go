package engine

import (
	"encoding/base64"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
	"unicode/utf16"
)

func TestParseEnvContent(t *testing.T) {
	content := `
# Comment line
MAX_ENTER_COUNT=10
ACS_MAX_ENTER="8"
ANOTHER_VAL='hello world'
INVALID_LINE
EMPTY_VAL=
`
	m := ParseEnvContent(content)
	if m["MAX_ENTER_COUNT"] != "10" {
		t.Errorf("expected 10, got %q", m["MAX_ENTER_COUNT"])
	}
	if m["ACS_MAX_ENTER"] != "8" {
		t.Errorf("expected 8, got %q", m["ACS_MAX_ENTER"])
	}
	if m["ANOTHER_VAL"] != "hello world" {
		t.Errorf("expected hello world, got %q", m["ANOTHER_VAL"])
	}
	if _, ok := m["INVALID_LINE"]; ok {
		t.Errorf("expected INVALID_LINE to be omitted")
	}
}

func TestLoadEnvMaxEnter(t *testing.T) {
	tmpDir := t.TempDir()

	// 1. Không có file .env -> trả về default
	if val := LoadEnvMaxEnter(tmpDir, 6); val != 6 {
		t.Errorf("expected default 6, got %d", val)
	}

	// 2. Tạo .env với MAX_ENTER_COUNT=12
	envFile := filepath.Join(tmpDir, ".env")
	if err := os.WriteFile(envFile, []byte("MAX_ENTER_COUNT=12\n"), 0644); err != nil {
		t.Fatalf("failed to write .env: %v", err)
	}
	if val := LoadEnvMaxEnter(tmpDir, 6); val != 12 {
		t.Errorf("expected 12, got %d", val)
	}

	// 3. Ưu tiên ACS_MAX_ENTER nếu MAX_ENTER_COUNT không có
	if err := os.WriteFile(envFile, []byte("ACS_MAX_ENTER=5\n"), 0644); err != nil {
		t.Fatalf("failed to write .env: %v", err)
	}
	if val := LoadEnvMaxEnter(tmpDir, 6); val != 5 {
		t.Errorf("expected 5, got %d", val)
	}

	// 4. Giá trị không hợp lệ (âm hoặc chữ) -> fallback default
	if err := os.WriteFile(envFile, []byte("MAX_ENTER_COUNT=-3\n"), 0644); err != nil {
		t.Fatalf("failed to write .env: %v", err)
	}
	if val := LoadEnvMaxEnter(tmpDir, 6); val != 6 {
		t.Errorf("expected default 6 for invalid negative value, got %d", val)
	}
}

func TestComputeTitle_Stop(t *testing.T) {
	appName := "auto-cli-stop"
	mode := ModeStop

	// 1. Enter lần 1
	if got := ComputeTitle(appName, mode, true, false, 400*time.Millisecond, 1); got != "auto-cli-stop | 🚀 ENTER" {
		t.Errorf("expected 'auto-cli-stop | 🚀 ENTER', got %q", got)
	}

	// 2. Enter lần 2..6
	if got := ComputeTitle(appName, mode, true, false, 400*time.Millisecond, 2); got != "auto-cli-stop | 🚀 ENTER (2)" {
		t.Errorf("expected 'auto-cli-stop | 🚀 ENTER (2)', got %q", got)
	}
	if got := ComputeTitle(appName, mode, true, false, 400*time.Millisecond, 6); got != "auto-cli-stop | 🚀 ENTER (6)" {
		t.Errorf("expected 'auto-cli-stop | 🚀 ENTER (6)', got %q", got)
	}

	// 3. DONE
	if got := ComputeTitle(appName, mode, false, true, 0, 0); got != "auto-cli-stop | 🟢 DONE | ⏸ MANUAL" {
		t.Errorf("expected 'auto-cli-stop | 🟢 DONE | ⏸ MANUAL', got %q", got)
	}

	// 4. AUTO nhàn rỗi < 0.2s
	if got := ComputeTitle(appName, mode, true, false, 100*time.Millisecond, 0); got != "auto-cli-stop | ⏳" {
		t.Errorf("expected 'auto-cli-stop | ⏳', got %q", got)
	}

	// 5. AUTO nhàn rỗi >= 0.2s
	if got := ComputeTitle(appName, mode, true, false, 500*time.Millisecond, 0); got != "auto-cli-stop | ⏳ 0.5s" {
		t.Errorf("expected 'auto-cli-stop | ⏳ 0.5s', got %q", got)
	}

	// 6. MANUAL
	if got := ComputeTitle(appName, mode, false, false, 0, 0); got != "auto-cli-stop | ⏸ MANUAL" {
		t.Errorf("expected 'auto-cli-stop | ⏸ MANUAL', got %q", got)
	}
}

func TestComputeTitle_Infinite(t *testing.T) {
	appName := "auto-cli"
	mode := ModeInfinite

	// 1. Enter ở mode infinite luôn hiển thị "auto-cli | 🚀 ENTER"
	if got := ComputeTitle(appName, mode, true, false, 400*time.Millisecond, 1); got != "auto-cli | 🚀 ENTER" {
		t.Errorf("expected 'auto-cli | 🚀 ENTER', got %q", got)
	}
	if got := ComputeTitle(appName, mode, true, false, 400*time.Millisecond, 5); got != "auto-cli | 🚀 ENTER" {
		t.Errorf("expected 'auto-cli | 🚀 ENTER', got %q", got)
	}

	// 2. AUTO nhàn rỗi
	if got := ComputeTitle(appName, mode, true, false, 100*time.Millisecond, 0); got != "auto-cli | ⏳" {
		t.Errorf("expected 'auto-cli | ⏳', got %q", got)
	}
	if got := ComputeTitle(appName, mode, true, false, 500*time.Millisecond, 0); got != "auto-cli | ⏳ 0.5s" {
		t.Errorf("expected 'auto-cli | ⏳ 0.5s', got %q", got)
	}

	// 3. MANUAL
	if got := ComputeTitle(appName, mode, false, false, 0, 0); got != "auto-cli | ⏸ MANUAL" {
		t.Errorf("expected 'auto-cli | ⏸ MANUAL', got %q", got)
	}
}

func TestEnterCountTransition_Stop(t *testing.T) {
	var autoEnabled int32 = 1
	var waitingPrompt int32 = 0
	var enterCount int32 = 0
	var ptySeq int64 = 100
	var lastEnterSeq int64 = -1
	maxCount := 6

	for i := 1; i <= maxCount; i++ {
		currentEnterCount := int(atomic.LoadInt32(&enterCount))
		if currentEnterCount < maxCount {
			atomic.StoreInt32(&enterCount, int32(currentEnterCount+1))
			lastEnterSeq = ptySeq
		}
		if int(enterCount) != i {
			t.Fatalf("expected enterCount=%d, got %d", i, enterCount)
		}
	}

	// Chuyển sang DONE sau khi đã vượt qua maxCount
	currentEnterCount := int(atomic.LoadInt32(&enterCount))
	if currentEnterCount >= maxCount {
		atomic.StoreInt32(&autoEnabled, 0)
		atomic.StoreInt32(&waitingPrompt, 1)
		atomic.StoreInt32(&enterCount, 0)
		lastEnterSeq = -1
	}
	if autoEnabled != 0 || waitingPrompt != 1 || enterCount != 0 {
		t.Fatalf("expected autoEnabled=0, waitingPrompt=1, enterCount=0, got %d, %d, %d", autoEnabled, waitingPrompt, enterCount)
	}
	if ComputeTitle("auto-cli-stop", ModeStop, false, true, 0, int(enterCount)) != "auto-cli-stop | 🟢 DONE | ⏸ MANUAL" {
		t.Errorf("expected title 'auto-cli-stop | 🟢 DONE | ⏸ MANUAL'")
	}

	// Giả lập ngắt ngang: Nếu đang ở Enter (3) mà PTY có output mới
	atomic.StoreInt32(&autoEnabled, 1)
	atomic.StoreInt32(&waitingPrompt, 0)
	atomic.StoreInt32(&enterCount, 3)
	lastEnterSeq = 200
	newPtySeq := int64(201)
	if enterCount > 0 && newPtySeq != lastEnterSeq {
		atomic.StoreInt32(&enterCount, 0)
		lastEnterSeq = -1
	}
	if enterCount != 0 || lastEnterSeq != -1 {
		t.Fatalf("expected reset on new PTY output, got %d, %d", enterCount, lastEnterSeq)
	}
}

func TestEnterCountTransition_Infinite(t *testing.T) {
	var autoEnabled int32 = 1
	var waitingPrompt int32 = 0
	var enterCount int32 = 0

	// Trong ModeInfinite, enterCount được set = 1 mỗi khi trigger, autoEnabled không bao giờ tự tắt
	for i := 1; i <= 20; i++ {
		atomic.StoreInt32(&enterCount, 1)
		if autoEnabled != 1 || waitingPrompt != 0 {
			t.Fatalf("in infinite mode, autoEnabled must stay 1 and waitingPrompt stay 0")
		}
	}
}

func TestShouldDisableAuto(t *testing.T) {
	if !ShouldDisableAuto([]byte("a")) {
		t.Error("expected 'a' to disable auto")
	}
	if !ShouldDisableAuto([]byte("Z")) {
		t.Error("expected 'Z' to disable auto")
	}

	upArrow := []byte{0x1b, '[', 'A'}
	if !ShouldDisableAuto(upArrow) {
		t.Error("expected Up arrow to disable auto")
	}
	downAppArrow := []byte{0x1b, 'O', 'B'}
	if !ShouldDisableAuto(downAppArrow) {
		t.Error("expected Down app arrow to disable auto")
	}

	if !ShouldDisableAuto([]byte("/")) {
		t.Error("expected '/' to disable auto")
	}
	if !ShouldDisableAuto([]byte(" ")) {
		t.Error("expected space to disable auto")
	}
	if !ShouldDisableAuto([]byte{'\b'}) {
		t.Error("expected backspace (\\b) to disable auto")
	}
	if !ShouldDisableAuto([]byte{0x7f}) {
		t.Error("expected backspace (0x7f) to disable auto")
	}
	if !ShouldDisableAuto([]byte{0x1b}) {
		t.Error("expected Esc to disable auto")
	}
	if !ShouldDisableAuto([]byte{0x1b, 0x1b}) {
		t.Error("expected double Esc to disable auto")
	}
	if ShouldDisableAuto([]byte("123")) {
		t.Error("digits should not disable auto")
	}
}

func TestIsTerminalReport(t *testing.T) {
	cpr := []byte("\x1b[24;80R")
	if !IsTerminalReport(cpr) {
		t.Error("expected CPR report to be recognized")
	}

	f3 := []byte("\x1b[13~")
	if IsTerminalReport(f3) {
		t.Error("F3 key should not be recognized as terminal report")
	}
}

func TestStripTitleSequences(t *testing.T) {
	input := []byte("Hello\x1b]0;Evil Title\x07World")
	expected := "HelloWorld"
	output := string(StripTitleSequences(input))
	if output != expected {
		t.Errorf("expected %q, got %q", expected, output)
	}
}

func TestParseFlags(t *testing.T) {
	args := []string{"--no-noti", "--ps", "arg1"}
	filtered, noNoti := ParseFlags(args)
	if !noNoti {
		t.Errorf("expected noNotify to be true")
	}
	if len(filtered) != 2 || filtered[0] != "--ps" || filtered[1] != "arg1" {
		t.Errorf("unexpected filtered args: %v", filtered)
	}
}

func TestBuildToastScript(t *testing.T) {
	script := BuildToastScript("Title <&>", "Msg <&>", "tag1", "appID1", 3)
	if !strings.Contains(script, "Title &lt;&amp;&gt;") {
		t.Errorf("expected escaped title in script, got %s", script)
	}
}

func TestEncodePowerShellCommand(t *testing.T) {
	raw := "Write-Host 'Hello'"
	encoded := EncodePowerShellCommand(raw)
	data, err := base64.StdEncoding.DecodeString(encoded)
	if err != nil {
		t.Fatalf("base64 decode failed: %v", err)
	}
	u16 := make([]uint16, len(data)/2)
	for i := 0; i < len(u16); i++ {
		u16[i] = uint16(data[i*2]) | (uint16(data[i*2+1]) << 8)
	}
	decoded := string(utf16.Decode(u16))
	if decoded != raw {
		t.Errorf("expected %q, got %q", raw, decoded)
	}
}

func TestCountEnterEvents(t *testing.T) {
	tests := []struct {
		name     string
		input    []byte
		expected int
	}{
		{"Single CR", []byte{'\r'}, 1},
		{"Single LF", []byte{'\n'}, 1},
		{"Windows CRLF", []byte{'\r', '\n'}, 1},
		{"Double CR", []byte{'\r', '\r'}, 2},
		{"Double LF", []byte{'\n', '\n'}, 2},
		{"Double CRLF", []byte{'\r', '\n', '\r', '\n'}, 2},
		{"CRLF followed by CR", []byte{'\r', '\n', '\r'}, 2},
		{"Keypad Enter", []byte{0x1b, 'O', 'M'}, 1},
		{"Double Keypad Enter", []byte{0x1b, 'O', 'M', 0x1b, 'O', 'M'}, 2},
		{"Mixed CRLF and Keypad", []byte{'\r', '\n', 0x1b, 'O', 'M'}, 2},
		{"No Enter", []byte("hello world 123"), 0},
		{"Empty", []byte{}, 0},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := CountEnterEvents(tt.input)
			if got != tt.expected {
				t.Errorf("CountEnterEvents(%v) = %d; expected %d", tt.input, got, tt.expected)
			}
		})
	}
}

func TestLoadEnvDoubleEnterTimeout(t *testing.T) {
	tmpDir := t.TempDir()

	// 1. Không có file .env -> trả về default
	if val := LoadEnvDoubleEnterTimeout(tmpDir, 500*time.Millisecond); val != 500*time.Millisecond {
		t.Errorf("expected default 500ms, got %v", val)
	}

	// 2. DOUBLE_ENTER_TIMEOUT_MS dạng số nguyên mili-giây
	envFile := filepath.Join(tmpDir, ".env")
	if err := os.WriteFile(envFile, []byte("DOUBLE_ENTER_TIMEOUT_MS=300\n"), 0644); err != nil {
		t.Fatalf("failed to write .env: %v", err)
	}
	if val := LoadEnvDoubleEnterTimeout(tmpDir, 500*time.Millisecond); val != 300*time.Millisecond {
		t.Errorf("expected 300ms, got %v", val)
	}

	// 3. DOUBLE_ENTER_MS dạng chuỗi duration của Go
	if err := os.WriteFile(envFile, []byte("DOUBLE_ENTER_MS=800ms\n"), 0644); err != nil {
		t.Fatalf("failed to write .env: %v", err)
	}
	if val := LoadEnvDoubleEnterTimeout(tmpDir, 500*time.Millisecond); val != 800*time.Millisecond {
		t.Errorf("expected 800ms, got %v", val)
	}

	// 4. Giá trị 0 -> trả về 0 (tắt double-enter)
	if err := os.WriteFile(envFile, []byte("DOUBLE_ENTER_TIMEOUT_MS=0\n"), 0644); err != nil {
		t.Fatalf("failed to write .env: %v", err)
	}
	if val := LoadEnvDoubleEnterTimeout(tmpDir, 500*time.Millisecond); val != 0 {
		t.Errorf("expected 0 for disabled double-enter, got %v", val)
	}

	// 5. Giá trị âm hoặc không hợp lệ -> fallback về default
	if err := os.WriteFile(envFile, []byte("DOUBLE_ENTER_TIMEOUT_MS=-100\n"), 0644); err != nil {
		t.Fatalf("failed to write .env: %v", err)
	}
	if val := LoadEnvDoubleEnterTimeout(tmpDir, 500*time.Millisecond); val != 500*time.Millisecond {
		t.Errorf("expected default 500ms for invalid negative value, got %v", val)
	}
}

func TestDoubleEnterHandler_ProcessKeypress(t *testing.T) {
	t0 := time.Now()
	timeout := 500 * time.Millisecond

	// 1. Phím Enter lần 1 trong chế độ MANUAL -> chưa bật AUTO
	h := DoubleEnterHandler{Timeout: timeout}
	act, dis, reset := h.ProcessKeypress([]byte{'\r'}, false, t0)
	if act || dis || reset {
		t.Errorf("1st enter should not activate or disable auto, got act=%v, dis=%v, reset=%v", act, dis, reset)
	}
	if h.LastEnterTime != t0 {
		t.Errorf("expected LastEnterTime to be %v, got %v", t0, h.LastEnterTime)
	}

	// 2. Phím Enter lần 2 trong vòng 200ms -> BẬT AUTO
	t1 := t0.Add(200 * time.Millisecond)
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, t1)
	if !act || dis || !reset {
		t.Errorf("2nd enter within timeout should activate auto, got act=%v, dis=%v, reset=%v", act, dis, reset)
	}
	if !h.LastEnterTime.IsZero() {
		t.Errorf("expected LastEnterTime to be reset after activation")
	}

	// 3. Phím Enter lần 2 quá trễ (> 500ms) -> KHÔNG bật AUTO, đặt lại mốc thời gian mới
	h = DoubleEnterHandler{Timeout: timeout}
	h.ProcessKeypress([]byte{'\r'}, false, t0)
	tLate := t0.Add(600 * time.Millisecond)
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, tLate)
	if act {
		t.Errorf("enter after timeout should not activate auto")
	}
	if h.LastEnterTime != tLate {
		t.Errorf("expected LastEnterTime to be updated to %v, got %v", tLate, h.LastEnterTime)
	}

	// 4. Nhấn Enter lần 1, sau đó gõ chữ 'a' -> tắt và reset LastEnterTime
	h = DoubleEnterHandler{Timeout: timeout}
	h.ProcessKeypress([]byte{'\r'}, false, t0)
	act, dis, reset = h.ProcessKeypress([]byte{'a'}, false, t0.Add(100*time.Millisecond))
	if act || !dis || !reset {
		t.Errorf("letter 'a' should disable auto and reset")
	}
	if !h.LastEnterTime.IsZero() {
		t.Errorf("expected LastEnterTime to be cleared after letter 'a'")
	}

	// 5. Nhấn Enter lần 1, sau đó gõ phím số '9' (không bị ShouldDisableAuto) -> reset LastEnterTime
	h = DoubleEnterHandler{Timeout: timeout}
	h.ProcessKeypress([]byte{'\r'}, false, t0)
	act, dis, reset = h.ProcessKeypress([]byte{'9'}, false, t0.Add(100*time.Millisecond))
	if act || dis || reset {
		t.Errorf("digit key should not activate or disable")
	}
	if !h.LastEnterTime.IsZero() {
		t.Errorf("expected LastEnterTime to be cleared after non-enter key")
	}

	// 6. Nhận 2 lần Enter trong cùng 1 lần đọc buffer (\r\r) -> BẬT AUTO ngay lập tức
	h = DoubleEnterHandler{Timeout: timeout}
	act, dis, reset = h.ProcessKeypress([]byte{'\r', '\r'}, false, t0)
	if !act || dis || !reset {
		t.Errorf("double enter in single read buffer should activate auto immediately")
	}

	// 7. Khi đang ở chế độ AUTO (isAuto=true), người dùng gõ Enter -> giữ nguyên AUTO, resetEnterCount
	h = DoubleEnterHandler{Timeout: timeout}
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, true, t0)
	if act || dis || !reset {
		t.Errorf("enter when already in auto should only reset count, got act=%v, dis=%v, reset=%v", act, dis, reset)
	}

	// 8. Chế độ tương thích fallback 1 Enter (Timeout <= 0) -> Bật AUTO ngay lần 1
	hZero := DoubleEnterHandler{Timeout: 0}
	act, dis, reset = hZero.ProcessKeypress([]byte{'\r'}, false, t0)
	if !act || dis || !reset {
		t.Errorf("single enter in fallback mode (timeout=0) should activate auto immediately")
	}
}

func TestIsLetterKey(t *testing.T) {
	for b := byte('a'); b <= 'z'; b++ {
		if !IsLetterKey(b) {
			t.Errorf("expected %c to be a letter key", b)
		}
	}
	for b := byte('A'); b <= 'Z'; b++ {
		if !IsLetterKey(b) {
			t.Errorf("expected %c to be a letter key", b)
		}
	}
	nonLetters := []byte{'0', '9', ' ', '\t', '\r', '\n', 0x1b, 0x03, '/', '-', '?', '!', '@'}
	for _, b := range nonLetters {
		if IsLetterKey(b) {
			t.Errorf("expected %c (%d) NOT to be a letter key", b, b)
		}
	}
}

func TestIsAlphaNumericKey(t *testing.T) {
	for b := byte('a'); b <= 'z'; b++ {
		if !IsAlphaNumericKey(b) {
			t.Errorf("expected %c to be alphanumeric", b)
		}
	}
	for b := byte('A'); b <= 'Z'; b++ {
		if !IsAlphaNumericKey(b) {
			t.Errorf("expected %c to be alphanumeric", b)
		}
	}
	for b := byte('0'); b <= '9'; b++ {
		if !IsAlphaNumericKey(b) {
			t.Errorf("expected digit %c to be alphanumeric", b)
		}
	}
	nonAlphaNum := []byte{' ', '\t', '\r', '\n', 0x1b, 0x03, '/', '-', '.', '"', '\'', '?', '!', '@'}
	for _, b := range nonAlphaNum {
		if IsAlphaNumericKey(b) {
			t.Errorf("expected %c (%d) NOT to be alphanumeric", b, b)
		}
	}
}

func TestEndsWithLetter(t *testing.T) {
	tests := []struct {
		name     string
		input    []byte
		expected bool
	}{
		{"Single lowercase a", []byte("a"), true},
		{"Single lowercase z", []byte("z"), true},
		{"Single uppercase A", []byte("A"), true},
		{"Single uppercase Z", []byte("Z"), true},
		{"Word ending with letter", []byte("commit"), true},
		{"Phrase ending with letter", []byte("git push"), true},
		{"Empty", []byte{}, false},
		{"Digit 1", []byte("1"), true},
		{"Phrase ending with digit", []byte("git checkout -b branch1"), true},
		{"Space", []byte(" "), true},
		{"Phrase ending with space", []byte("ls -la "), true},
		{"Tab", []byte("\t"), true},
		{"Hyphen", []byte("-"), true},
		{"Phrase ending with hyphen", []byte("git checkout -"), true},
		{"Dot", []byte("."), true},
		{"Phrase ending with dot", []byte("git add ."), true},
		{"Double quote", []byte("\""), true},
		{"Phrase ending with quote", []byte("git commit -m \"fix\""), true},
		{"Single quote", []byte("'"), true},
		{"Slash", []byte("/"), true},
		{"Backslash", []byte("\\"), true},
		{"Asterisk", []byte("*"), true},
		{"Colon", []byte(":"), true},
		{"Semicolon", []byte(";"), true},
		{"Equals", []byte("="), true},
		{"Parenthesis close", []byte(")"), true},
		{"Question mark", []byte("?"), true},
		{"Exclamation mark", []byte("!"), true},
		{"Vietnamese with diacritics", []byte("sửa lỗi"), true},
		{"Backspace 0x08", []byte{0x08}, false},
		{"DEL 0x7f", []byte{0x7f}, false},
		{"Esc key", []byte{0x1b}, false},
		{"Up Arrow CSI", []byte{0x1b, '[', 'A'}, false},
		{"Down Arrow CSI", []byte{0x1b, '[', 'B'}, false},
		{"Right Arrow CSI", []byte{0x1b, '[', 'C'}, false},
		{"Left Arrow CSI", []byte{0x1b, '[', 'D'}, false},
		{"Up Arrow SS3", []byte{0x1b, 'O', 'A'}, false},
		{"Alt+a combo", []byte{0x1b, 'a'}, false},
		{"F1 key", []byte{0x1b, 'O', 'P'}, false},
		{"PageDown", []byte{0x1b, '[', '6', '~'}, false},
		{"Ctrl+C", []byte{0x03}, false},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := EndsWithLetter(tt.input); got != tt.expected {
				t.Errorf("EndsWithLetter(%v) = %v; expected %v", tt.input, got, tt.expected)
			}
		})
	}
}

func TestFirstEnterIndex(t *testing.T) {
	if idx := FirstEnterIndex([]byte("")); idx != -1 {
		t.Errorf("expected -1 for empty, got %d", idx)
	}
	if idx := FirstEnterIndex([]byte("hello")); idx != -1 {
		t.Errorf("expected -1 for no enter, got %d", idx)
	}
	if idx := FirstEnterIndex([]byte{'\r'}); idx != 0 {
		t.Errorf("expected 0 for CR, got %d", idx)
	}
	if idx := FirstEnterIndex([]byte{'\n'}); idx != 0 {
		t.Errorf("expected 0 for LF, got %d", idx)
	}
	if idx := FirstEnterIndex([]byte("abc\r\n")); idx != 3 {
		t.Errorf("expected 3 for 'abc\\r\\n', got %d", idx)
	}
	if idx := FirstEnterIndex([]byte{0x1b, 'O', 'M'}); idx != 0 {
		t.Errorf("expected 0 for keypad enter, got %d", idx)
	}
	if idx := FirstEnterIndex([]byte("y\x1bOM")); idx != 1 {
		t.Errorf("expected 1 for 'y\\x1bOM', got %d", idx)
	}
}

func TestLastEnterEndIndex(t *testing.T) {
	if end := LastEnterEndIndex([]byte("")); end != -1 {
		t.Errorf("expected -1 for empty, got %d", end)
	}
	if end := LastEnterEndIndex([]byte("hello")); end != -1 {
		t.Errorf("expected -1 for no enter, got %d", end)
	}
	if end := LastEnterEndIndex([]byte{'\r'}); end != 1 {
		t.Errorf("expected 1 for CR, got %d", end)
	}
	if end := LastEnterEndIndex([]byte{'\r', '\n'}); end != 2 {
		t.Errorf("expected 2 for CRLF, got %d", end)
	}
	if end := LastEnterEndIndex([]byte("abc\r\ndef")); end != 5 {
		t.Errorf("expected 5 for 'abc\\r\\ndef', got %d", end)
	}
	if end := LastEnterEndIndex([]byte("abc\r\ndef\n")); end != 9 {
		t.Errorf("expected 9 for 'abc\\r\\ndef\\n', got %d", end)
	}
}

func TestDoubleEnterHandler_Case2_LetterThenEnter(t *testing.T) {
	t0 := time.Now()
	timeout := 500 * time.Millisecond

	// 1. Gõ phím 'y' rồi gõ Enter ở buffer kế tiếp -> BẬT AUTO ngay lập tức
	h := DoubleEnterHandler{Timeout: timeout}
	act, dis, reset := h.ProcessKeypress([]byte{'y'}, false, t0)
	if act || !dis || !reset {
		t.Errorf("letter 'y' should disable auto and reset count")
	}
	if !h.LastKeyWasLetter {
		t.Errorf("expected LastKeyWasLetter to be true after 'y'")
	}

	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, t0.Add(300*time.Millisecond))
	if !act || dis || !reset {
		t.Errorf("enter after 'y' should activate auto immediately (Case 2)")
	}
	if h.LastKeyWasLetter {
		t.Errorf("expected LastKeyWasLetter to be reset after Enter")
	}

	// 2. Gõ phím chữ hoa 'A' rồi gõ Enter -> BẬT AUTO
	h = DoubleEnterHandler{Timeout: timeout}
	h.ProcessKeypress([]byte{'A'}, false, t0)
	act, dis, reset = h.ProcessKeypress([]byte{'\r', '\n'}, false, t0.Add(400*time.Millisecond))
	if !act || dis || !reset {
		t.Errorf("CRLF after 'A' should activate auto immediately")
	}

	// 3. Buffer gộp có chữ cái rồi Enter ("commit\r\n") -> BẬT AUTO ngay lập tức
	h = DoubleEnterHandler{Timeout: timeout}
	act, dis, reset = h.ProcessKeypress([]byte("commit\r\n"), false, t0)
	if !act || dis || !reset {
		t.Errorf("combined buffer ending with letter before enter should activate auto immediately")
	}

	// 4. Mũi tên Up (\x1b[A) rồi gõ Enter -> KHÔNG BẬT AUTO (ở MANUAL)
	h = DoubleEnterHandler{Timeout: timeout}
	upArrow := []byte{0x1b, '[', 'A'}
	act, dis, reset = h.ProcessKeypress(upArrow, false, t0)
	if h.LastKeyWasLetter {
		t.Errorf("up arrow must not set LastKeyWasLetter")
	}
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, t0.Add(100*time.Millisecond))
	if act {
		t.Errorf("enter after up arrow should NOT activate auto")
	}
	// Nhưng ấn tiếp Enter lần 2 trong timeout -> BẬT AUTO (Trường hợp 1 - Double Enter)
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, t0.Add(300*time.Millisecond))
	if !act || dis || !reset {
		t.Errorf("second enter within timeout should activate auto via Case 1")
	}

	// 5. Gõ chữ 'a' rồi mũi tên Up rồi gõ Enter -> KHÔNG BẬT AUTO
	h = DoubleEnterHandler{Timeout: timeout}
	h.ProcessKeypress([]byte{'a'}, false, t0)
	h.ProcessKeypress(upArrow, false, t0.Add(50*time.Millisecond))
	if h.LastKeyWasLetter {
		t.Errorf("up arrow after 'a' should clear LastKeyWasLetter")
	}
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, t0.Add(100*time.Millisecond))
	if act {
		t.Errorf("enter after arrow key must not activate auto")
	}

	// 6. Gõ chữ 'a' rồi Backspace rồi gõ Enter -> KHÔNG BẬT AUTO
	h = DoubleEnterHandler{Timeout: timeout}
	h.ProcessKeypress([]byte{'a'}, false, t0)
	h.ProcessKeypress([]byte{'\b'}, false, t0.Add(50*time.Millisecond))
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, t0.Add(100*time.Millisecond))
	if act {
		t.Errorf("enter after backspace must not activate auto")
	}

	// 7. Gõ chữ 'a' rồi Space rồi gõ Enter -> BẬT AUTO (Space được hỗ trợ)
	h = DoubleEnterHandler{Timeout: timeout}
	h.ProcessKeypress([]byte{'a'}, false, t0)
	h.ProcessKeypress([]byte{' '}, false, t0.Add(50*time.Millisecond))
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, t0.Add(100*time.Millisecond))
	if !act || dis || !reset {
		t.Errorf("enter after space should activate auto")
	}

	// 8. Gõ phím số '1' rồi gõ Enter -> BẬT AUTO (Được bổ sung 0-9 vào Trường hợp 2)
	h = DoubleEnterHandler{Timeout: timeout}
	h.ProcessKeypress([]byte{'1'}, false, t0)
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, t0.Add(100*time.Millisecond))
	if !act || dis || !reset {
		t.Errorf("enter after digit '1' should activate auto immediately")
	}

	// 9. Buffer gộp có mũi tên rồi Enter ("\x1b[A\r") -> KHÔNG BẬT AUTO
	h = DoubleEnterHandler{Timeout: timeout}
	act, dis, reset = h.ProcessKeypress([]byte{0x1b, '[', 'A', '\r'}, false, t0)
	if act {
		t.Errorf("combined buffer with arrow then enter should NOT activate auto")
	}

	// 10. Buffer gộp kết thúc bằng số trước Enter ("task 1\r\n") -> BẬT AUTO
	h = DoubleEnterHandler{Timeout: timeout}
	act, dis, reset = h.ProcessKeypress([]byte("task 1\r\n"), false, t0)
	if !act || dis || !reset {
		t.Errorf("combined buffer ending with digit before enter should activate auto immediately")
	}

	// 11. Đang ở AUTO (isAuto=true), người dùng gõ phím 'y' -> tắt về MANUAL, sau đó gõ Enter -> tự động bật lại AUTO
	h = DoubleEnterHandler{Timeout: timeout}
	act, dis, reset = h.ProcessKeypress([]byte{'y'}, true, t0)
	if act || !dis || !reset {
		t.Errorf("typing 'y' while in auto must disable auto")
	}
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, t0.Add(200*time.Millisecond))
	if !act || dis || !reset {
		t.Errorf("pressing enter after 'y' must reactivate auto")
	}

	// 12. Gõ dấu chấm '.' rồi gõ Enter -> BẬT AUTO (hỗ trợ git add .)
	h = DoubleEnterHandler{Timeout: timeout}
	h.ProcessKeypress([]byte{'.'}, false, t0)
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, t0.Add(100*time.Millisecond))
	if !act || dis || !reset {
		t.Errorf("enter after dot '.' should activate auto")
	}

	// 13. Gõ dấu gạch ngang '-' rồi gõ Enter -> BẬT AUTO (hỗ trợ git checkout -)
	h = DoubleEnterHandler{Timeout: timeout}
	h.ProcessKeypress([]byte{'-'}, false, t0)
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, t0.Add(100*time.Millisecond))
	if !act || dis || !reset {
		t.Errorf("enter after hyphen '-' should activate auto")
	}

	// 14. Gõ dấu ngoặc kép '"' rồi gõ Enter -> BẬT AUTO (hỗ trợ commit string)
	h = DoubleEnterHandler{Timeout: timeout}
	h.ProcessKeypress([]byte{'"'}, false, t0)
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, t0.Add(100*time.Millisecond))
	if !act || dis || !reset {
		t.Errorf("enter after quote '\"' should activate auto")
	}

	// 15. Ký tự tiếng Việt có dấu rồi gõ Enter -> BẬT AUTO
	h = DoubleEnterHandler{Timeout: timeout}
	act, dis, reset = h.ProcessKeypress([]byte("hãy sửa lỗi này\r\n"), false, t0)
	if !act || dis || !reset {
		t.Errorf("combined buffer with Vietnamese unicode before enter should activate auto")
	}

	// 16. Phím Tab rồi gõ Enter -> BẬT AUTO
	h = DoubleEnterHandler{Timeout: timeout}
	h.ProcessKeypress([]byte{'\t'}, false, t0)
	act, dis, reset = h.ProcessKeypress([]byte{'\r'}, false, t0.Add(100*time.Millisecond))
	if !act || dis || !reset {
		t.Errorf("enter after tab should activate auto")
	}
}
