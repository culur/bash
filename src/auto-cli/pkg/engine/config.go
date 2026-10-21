package engine

import (
	"bufio"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// Mode định nghĩa chế độ hoạt động của engine.
type Mode int

const (
	// ModeInfinite: ac - lặp Enter mãi mãi sau mỗi 1s nhàn rỗi, không dừng.
	ModeInfinite Mode = iota
	// ModeStop: acs - lặp Enter và tự dừng (DONE) sau MaxEnterCount lần.
	ModeStop
)

const (
	// DefaultMaxEnterCount là số lần lặp Enter mặc định cho acs trước khi dừng.
	DefaultMaxEnterCount = 6

	// DefaultDoubleEnterTimeout là khoảng thời gian tối đa giữa 2 lần nhấn Enter để bật AUTO mode.
	DefaultDoubleEnterTimeout = 500 * time.Millisecond
)

// Config chứa các tham số cấu hình cho engine.
type Config struct {
	Mode               Mode
	AppName            string
	MaxEnterCount      int
	DoubleEnterTimeout time.Duration
}

// ParseEnvContent phân tích chuỗi nội dung file .env thành map key-value.
func ParseEnvContent(content string) map[string]string {
	result := make(map[string]string)
	scanner := bufio.NewScanner(strings.NewReader(content))
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		parts := strings.SplitN(line, "=", 2)
		if len(parts) == 2 {
			key := strings.TrimSpace(parts[0])
			val := strings.TrimSpace(parts[1])
			// Bỏ dấu ngoặc kép hoặc ngoặc đơn nếu có
			if (strings.HasPrefix(val, "\"") && strings.HasSuffix(val, "\"")) ||
				(strings.HasPrefix(val, "'") && strings.HasSuffix(val, "'")) {
				if len(val) >= 2 {
					val = val[1 : len(val)-1]
				}
			}
			result[key] = val
		}
	}
	return result
}

// LoadEnvMaxEnter đọc giá trị giới hạn số lần Enter từ file .env.
// Kiểm tra thư mục runDir (cwd) trước, nếu không có thì kiểm tra thư mục chứa file thực thi.
// Các key được hỗ trợ: MAX_ENTER_COUNT, ACS_MAX_ENTER, MAX_ENTER.
func LoadEnvMaxEnter(runDir string, defaultVal int) int {
	candidates := make([]string, 0, 2)
	if runDir != "" {
		candidates = append(candidates, filepath.Join(runDir, ".env"))
	}
	exePath, err := os.Executable()
	if err == nil {
		exeDir := filepath.Dir(exePath)
		if exeDir != runDir {
			candidates = append(candidates, filepath.Join(exeDir, ".env"))
		}
	}

	for _, envFile := range candidates {
		data, err := os.ReadFile(envFile)
		if err != nil {
			continue
		}
		envMap := ParseEnvContent(string(data))
		for _, key := range []string{"MAX_ENTER_COUNT", "ACS_MAX_ENTER", "MAX_ENTER"} {
			if valStr, ok := envMap[key]; ok {
				if val, err := strconv.Atoi(valStr); err == nil && val > 0 {
					return val
				}
			}
		}
	}

	return defaultVal
}

// LoadEnvDoubleEnterTimeout đọc khoảng thời gian timeout giữa 2 lần gõ Enter từ file .env.
// Kiểm tra thư mục runDir (cwd) trước, nếu không có thì kiểm tra thư mục chứa file thực thi.
// Các key được hỗ trợ: DOUBLE_ENTER_TIMEOUT_MS, DOUBLE_ENTER_MS, DOUBLE_ENTER_INTERVAL_MS.
// Hỗ trợ số nguyên mili-giây (ví dụ: 500) hoặc chuỗi duration của Go (ví dụ: 500ms, 1s).
// Trả về 0 nếu người dùng cấu hình = 0 (tắt cơ chế double-enter, bật Auto ngay khi nhấn 1 Enter).
func LoadEnvDoubleEnterTimeout(runDir string, defaultVal time.Duration) time.Duration {
	candidates := make([]string, 0, 2)
	if runDir != "" {
		candidates = append(candidates, filepath.Join(runDir, ".env"))
	}
	exePath, err := os.Executable()
	if err == nil {
		exeDir := filepath.Dir(exePath)
		if exeDir != runDir {
			candidates = append(candidates, filepath.Join(exeDir, ".env"))
		}
	}

	for _, envFile := range candidates {
		data, err := os.ReadFile(envFile)
		if err != nil {
			continue
		}
		envMap := ParseEnvContent(string(data))
		for _, key := range []string{"DOUBLE_ENTER_TIMEOUT_MS", "DOUBLE_ENTER_MS", "DOUBLE_ENTER_INTERVAL_MS"} {
			if valStr, ok := envMap[key]; ok {
				// Thử parse dạng số nguyên mili-giây trước
				if ms, err := strconv.Atoi(valStr); err == nil {
					if ms >= 0 {
						return time.Duration(ms) * time.Millisecond
					}
					continue
				}
				// Thử parse dạng duration string (vd: "500ms", "0.5s")
				if d, err := time.ParseDuration(valStr); err == nil {
					if d >= 0 {
						return d
					}
					continue
				}
			}
		}
	}

	return defaultVal
}
