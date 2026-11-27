#!/usr/bin/env python3
"""
change-proxy: Switch HTTP proxy profiles stored in configs/proxies.json.

Manages HTTP_PROXY / HTTPS_PROXY / NO_PROXY in the Windows User scope, the SSH
ProxyCommand file included from ~/.ssh/config, and the calling shell session
(through the bin/ wrappers).

It never writes the Windows system proxy (WinINET). Direct writes there were
frozen into Claude Desktop's private MSIX registry hive and could not be undone
from outside the package. The system proxy is only read, and `doctor` can
inspect and repair that hive.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote, urlsplit

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    import ctypes
    import winreg
    from ctypes import wintypes

    for _stream in (sys.stdout, sys.stderr, sys.stdin):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    os.system("")  # Enable VT100 / ANSI escape sequence processing

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent.parent
CONFIGS_DIR = REPO_ROOT / "configs"
PROXIES_FILE = CONFIGS_DIR / "proxies.json"

NONE_PROFILE = "none"
SUBCOMMANDS = {"env", "undo", "doctor", "restart", "ssh-setup", "init"}
RESERVED_NAMES = {NONE_PROFILE} | SUBCOMMANDS
ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
TEST_TARGET = ("github.com", 443)
TEST_TIMEOUT = 3.0

ENV_REG_PATH = r"Environment"
INET_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
SETTINGS_HINT = "Start-Process ms-settings:network-proxy"

# Wrappers set these so the script can hand session updates back to the shell.
SESSION_FILE_VAR = "CHANGE_PROXY_SESSION_FILE"
SESSION_SHELL_VAR = "CHANGE_PROXY_SESSION_SHELL"
# Set by Claude Code in every agent shell.
AGENT_VARS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")

SSH_DIR = Path.home() / ".ssh"
SSH_CONFIG = SSH_DIR / "config"
SSH_MANAGED = SSH_DIR / "config.d" / "change-proxy.conf"
SSH_INCLUDE = "Include config.d/change-proxy.conf"
# Inline block written by the previous version; `ssh-setup` migrates it.
LEGACY_BEGIN = "# >>> change-proxy (managed, do not edit) >>>"
LEGACY_END = "# <<< change-proxy <<<"

STATE_DIR = (
    Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "state")
    / "change-proxy"
)
SNAPSHOT_DIR = STATE_DIR / "snapshots"
SNAPSHOT_KEEP = 10
LOCK_FILE = STATE_DIR / "lock"
LOCK_STALE_SECONDS = 120

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[90m"
GREEN = "\033[32m"
BOLD_GREEN = "\033[1;32m"
YELLOW = "\033[33m"
BOLD_RED = "\033[1;31m"


class ProxyError(Exception):
    pass


def warn(msg: str) -> None:
    print(f"{YELLOW}⚠ {msg}{RESET}", file=sys.stderr)


def confirm(question: str) -> bool:
    if not sys.stdin.isatty():
        return False
    return input(f"{question} [y/N]: ").strip().lower() in ("y", "yes")


# --------------------------------------------------------------------------- #
# Guards
# --------------------------------------------------------------------------- #
def _require_windows() -> None:
    if not IS_WINDOWS:
        raise ProxyError(
            "Ghi cấu hình persistent chỉ hỗ trợ Windows. Dùng: change-proxy env bash <name>."
        )


def guard_agent(command: str) -> None:
    """Refuse state changes from an AI agent shell.

    Switching the proxy drops the agent's own connection, and a run from inside
    Claude Desktop is what froze the proxy into its MSIX hive.
    """
    if any(os.environ.get(v) for v in AGENT_VARS):
        raise ProxyError(
            "Đang chạy trong phiên agent (Claude Code), lệnh này bị chặn. "
            f"Hãy tự chạy trong Windows Terminal: {command}"
        )


@contextlib.contextmanager
def state_lock() -> Iterator[None]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        if time.time() - LOCK_FILE.stat().st_mtime > LOCK_STALE_SECONDS:
            LOCK_FILE.unlink()
    try:
        fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise ProxyError(
            f"Một change-proxy khác đang chạy (lock: {LOCK_FILE})."
        ) from exc
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        with contextlib.suppress(FileNotFoundError):
            LOCK_FILE.unlink()


# --------------------------------------------------------------------------- #
# Profiles
# --------------------------------------------------------------------------- #
def normalize_profile(item: dict[str, Any]) -> dict[str, Any]:
    http = str(item.get("http_proxy") or "").strip()
    https = str(item.get("https_proxy") or "").strip() or http
    raw_no_proxy = item.get("no_proxy") or []
    if isinstance(raw_no_proxy, str):
        raw_no_proxy = raw_no_proxy.split(",")
    return {
        "name": str(item.get("name", "")).strip(),
        "http_proxy": http,
        "https_proxy": https,
        "no_proxy": [str(x).strip() for x in raw_no_proxy if str(x).strip()],
        # Only a hint now: apply warns when the Windows system proxy disagrees.
        "system_proxy": bool(item.get("system_proxy", False)),
        "ssh_proxy_hosts": [
            str(x).strip() for x in item.get("ssh_proxy_hosts") or [] if str(x).strip()
        ],
        "ssh_proxy_command": str(item.get("ssh_proxy_command") or "").strip(),
    }


def builtin_none() -> dict[str, Any]:
    return normalize_profile({"name": NONE_PROFILE})


def load_profiles() -> list[dict[str, Any]]:
    """Load profiles from configs/proxies.json (invalid entries are skipped)."""
    if not PROXIES_FILE.exists():
        return []
    try:
        data = json.loads(PROXIES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProxyError(f"Không đọc được {PROXIES_FILE}: {exc}") from exc
    if not isinstance(data, list):
        raise ProxyError(f"{PROXIES_FILE} phải là JSON array.")

    profiles: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        p = normalize_profile(item)
        if not p["name"]:
            continue
        if p["name"].lower() in RESERVED_NAMES:
            warn(f"Bỏ qua profile '{p['name']}': tên này được dành riêng.")
            continue
        if p["name"] in seen:
            warn(f"Bỏ qua profile trùng tên '{p['name']}'.")
            continue
        if "system_override" in item:
            warn(f"Profile '{p['name']}': 'system_override' không còn được dùng.")
        seen.add(p["name"])
        profiles.append(p)
    return profiles


def save_profiles(profiles: list[dict[str, Any]]) -> None:
    CONFIGS_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for p in profiles:
        entry: dict[str, Any] = {
            "name": p["name"],
            "http_proxy": p["http_proxy"],
            "https_proxy": p["https_proxy"],
            "no_proxy": p["no_proxy"],
        }
        for key in ("system_proxy", "ssh_proxy_hosts", "ssh_proxy_command"):
            if p.get(key):
                entry[key] = p[key]
        out.append(entry)
    atomic_write(PROXIES_FILE, json.dumps(out, indent=2, ensure_ascii=False) + "\n")


def find_profile(profiles: list[dict[str, Any]], name: str) -> dict[str, Any]:
    if name.lower() == NONE_PROFILE:
        return builtin_none()
    for p in profiles:
        if p["name"] == name:
            return p
    for p in profiles:
        if p["name"].lower() == name.lower():
            return p
    names = ", ".join([p["name"] for p in profiles] + [NONE_PROFILE])
    raise ProxyError(f"Không có profile '{name}'. Có: {names}")


def profile_env(profile: dict[str, Any]) -> dict[str, str]:
    has_proxy = bool(profile["http_proxy"] or profile["https_proxy"])
    return {
        "HTTP_PROXY": profile["http_proxy"],
        "HTTPS_PROXY": profile["https_proxy"],
        "NO_PROXY": ",".join(profile["no_proxy"]) if has_proxy else "",
    }


# --------------------------------------------------------------------------- #
# Proxy URL helpers and liveness
# --------------------------------------------------------------------------- #
def proxy_host_port(url: str) -> tuple[str, int] | None:
    if not url:
        return None
    parts = urlsplit(url if "://" in url else f"http://{url}")
    if not parts.hostname:
        return None
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None
    return parts.hostname, port


def validate_profile(profile: dict[str, Any]) -> None:
    for key in ("http_proxy", "https_proxy"):
        value = profile[key]
        if not value:
            continue
        if not proxy_host_port(value):
            raise ProxyError(
                f"Profile '{profile['name']}': {key} không hợp lệ: {value}"
            )
        if urlsplit(value).scheme not in ("", "http"):
            raise ProxyError(
                f"Profile '{profile['name']}': {key} phải dùng scheme http:// (kể cả cho HTTPS)."
            )


def test_proxy(
    url: str, target: tuple[str, int] = TEST_TARGET, timeout: float = TEST_TIMEOUT
) -> tuple[str, str]:
    """Open a CONNECT tunnel through the proxy.

    Returns (status, detail) with status 'alive' (200), 'refused' (other HTTP
    status, e.g. 502/407) or 'dead' (no TCP connection / no HTTP answer).
    """
    hp = proxy_host_port(url)
    if not hp:
        return "dead", "không có proxy"
    where = f"{hp[0]}:{hp[1]}"
    dest = f"{target[0]}:{target[1]}"
    request = f"CONNECT {dest} HTTP/1.1\r\nHost: {dest}\r\n"
    parts = urlsplit(url if "://" in url else f"http://{url}")
    if parts.username:
        cred = f"{unquote(parts.username)}:{unquote(parts.password or '')}"
        request += (
            f"Proxy-Authorization: Basic {base64.b64encode(cred.encode()).decode()}\r\n"
        )
    start = time.perf_counter()
    try:
        with socket.create_connection(hp, timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall((request + "\r\n").encode())
            head = b""
            while b"\r\n" not in head and len(head) < 4096:
                chunk = sock.recv(1024)
                if not chunk:
                    break
                head += chunk
    except OSError as exc:
        return "dead", f"{where} dead ({exc.__class__.__name__})"
    ms = (time.perf_counter() - start) * 1000
    status_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    fields = status_line.split()
    if len(fields) < 2 or not fields[0].startswith("HTTP/"):
        return "dead", f"{where} không trả lời HTTP"
    if fields[1] == "200":
        return "alive", f"{where} alive, CONNECT {dest} OK ({ms:.0f} ms)"
    return "refused", f"{where} từ chối CONNECT {dest}: {' '.join(fields[1:])}"


def test_direct(
    target: tuple[str, int] = TEST_TARGET, timeout: float = TEST_TIMEOUT
) -> tuple[bool, str]:
    dest = f"{target[0]}:{target[1]}"
    start = time.perf_counter()
    try:
        with socket.create_connection(target, timeout=timeout):
            ms = (time.perf_counter() - start) * 1000
            return True, f"direct tới {dest} OK ({ms:.0f} ms)"
    except OSError as exc:
        return False, f"direct tới {dest} thất bại ({exc.__class__.__name__})"


# --------------------------------------------------------------------------- #
# File helpers
# --------------------------------------------------------------------------- #
def atomic_write(path: Path, text: str) -> None:
    """Write via a temp file in the same directory, then rename over the target.

    The new file inherits the directory ACL, which is what Windows OpenSSH
    expects for files under ~/.ssh.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


# --------------------------------------------------------------------------- #
# Targets: each one reads its current value and writes a desired one
# --------------------------------------------------------------------------- #
class Target(Protocol):
    name: str

    def read(self) -> Any: ...

    def write(self, value: Any) -> str: ...


class EnvTarget:
    """HTTP_PROXY / HTTPS_PROXY / NO_PROXY in HKCU\\Environment."""

    name = "env"

    def read(self) -> dict[str, str]:
        if not IS_WINDOWS:
            return {k: os.environ.get(k, "") for k in ENV_KEYS}
        state = {k: "" for k in ENV_KEYS}
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ENV_REG_PATH) as key:
            for k in ENV_KEYS:
                with contextlib.suppress(FileNotFoundError):
                    state[k] = str(winreg.QueryValueEx(key, k)[0])
        return state

    def write(self, value: dict[str, str]) -> str:
        _require_windows()
        current = self.read()
        changed = {k: v for k, v in value.items() if current.get(k, "") != v}
        if not changed:
            return "không đổi"
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, ENV_REG_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            for k, v in changed.items():
                if v:
                    winreg.SetValueEx(key, k, 0, winreg.REG_SZ, v)
                else:
                    with contextlib.suppress(FileNotFoundError):
                        winreg.DeleteValue(key, k)
        after = self.read()
        if any(after[k] != value[k] for k in value):
            raise ProxyError("User env đọc lại không khớp giá trị vừa ghi.")
        if not broadcast_env_change():
            warn(
                "Không broadcast được WM_SETTINGCHANGE. App mở mới có thể chưa thấy env mới."
            )
        return f"đổi {', '.join(changed)}"


def broadcast_env_change() -> bool:
    send = ctypes.windll.user32.SendMessageTimeoutW
    send.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPCWSTR,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    send.restype = ctypes.c_ssize_t
    result = ctypes.c_size_t(0)
    # HWND_BROADCAST, WM_SETTINGCHANGE, SMTO_ABORTIFHUNG, 2s per window
    return bool(
        send(0xFFFF, 0x001A, 0, "Environment", 0x0002, 2000, ctypes.byref(result))
    )


class SshTarget:
    """~/.ssh/config.d/change-proxy.conf, pulled in by one Include line.

    OpenSSH restores the Match/Host scope after an Include, so a Match block in
    this file cannot leak into the user's own config.
    """

    name = "ssh"

    def __init__(self, config: Path = SSH_CONFIG, managed: Path = SSH_MANAGED) -> None:
        self.config = config
        self.managed = managed

    def read(self) -> str | None:
        if not self.managed.exists():
            return None
        return self.managed.read_text(encoding="utf-8")

    def write(self, value: str | None) -> str:
        current = self.read()
        if value == current or (not value and not current):
            return "không đổi"
        if value is None:
            self.managed.unlink()
            return "đã xóa file proxy"
        atomic_write(self.managed, value)
        return "đã ghi proxy" if value else "đã gỡ proxy"

    def config_text(self) -> str:
        if not self.config.exists():
            return ""
        return self.config.read_bytes().decode("utf-8-sig")

    def has_include(self) -> bool:
        return any(
            ln.strip().lower() == SSH_INCLUDE.lower()
            for ln in self.config_text().splitlines()
        )

    def preflight(self, desired: str) -> None:
        if split_legacy_block(self.config_text())[1] is not None:
            raise ProxyError(
                f"{self.config} còn khối inline của bản cũ. Chạy 'change-proxy ssh-setup' trước."
            )
        if desired and not self.has_include():
            raise ProxyError(
                f"{self.config} chưa có dòng '{SSH_INCLUDE}'. Chạy 'change-proxy ssh-setup' trước."
            )


def split_legacy_block(text: str) -> tuple[str, str | None]:
    """Return (text without the legacy managed block, block body or None)."""
    lines = text.splitlines(keepends=True)
    starts = [i for i, ln in enumerate(lines) if ln.strip() == LEGACY_BEGIN]
    if not starts:
        return text, None
    start = starts[0]
    ends = [i for i in range(start + 1, len(lines)) if lines[i].strip() == LEGACY_END]
    if len(starts) > 1 or not ends:
        raise ProxyError(
            "Khối change-proxy cũ trong ~/.ssh/config bị hỏng (thiếu hoặc lặp marker). "
            "Sửa tay rồi chạy lại."
        )
    end = ends[0]
    body = "".join(lines[start + 1 : end])
    rest = lines[:start] + lines[end + 1 :]
    if start < len(rest) and not rest[start].strip():
        del rest[start]  # blank separator line written after the block
    return "".join(rest), body


def find_connect() -> str:
    """Locate Git for Windows' connect.exe as an absolute forward-slash path.

    An absolute path works for both Git's ssh (runs ProxyCommand via sh) and
    Windows OpenSSH (does not have Git's bin dirs on PATH).
    """
    candidates: list[Path] = []
    found = shutil.which("connect")
    if found:
        candidates.append(Path(found))
    git = shutil.which("git")
    if git:
        root = Path(git).resolve().parent.parent  # <Git>/cmd/git.exe -> <Git>
        candidates += [
            root / "mingw64" / "bin" / "connect.exe",
            root / "usr" / "bin" / "connect.exe",
        ]
    for c in candidates:
        if c.exists():
            return c.resolve().as_posix()
    raise ProxyError(
        "Không tìm thấy connect.exe (Git for Windows). Đặt 'ssh_proxy_command' trong profile."
    )


def render_ssh(profile: dict[str, Any]) -> str:
    """Content of the managed SSH file for a profile ('' = no SSH proxy)."""
    hosts = profile["ssh_proxy_hosts"]
    if not hosts:
        return ""
    command = profile["ssh_proxy_command"]
    if not command:
        hp = proxy_host_port(profile["http_proxy"] or profile["https_proxy"])
        if not hp:
            return ""
        command = f'"{find_connect()}" -H {hp[0]}:{hp[1]} %h %p'
    return (
        f"# Managed by change-proxy (profile: {profile['name']}). Do not edit.\n"
        f"Match host {','.join(hosts)}\n"
        f"    ProxyCommand {command}\n"
    )


# --------------------------------------------------------------------------- #
# Transaction, snapshots, undo
# --------------------------------------------------------------------------- #
def transact(steps: list[tuple[Target, Any]]) -> list[tuple[str, str]]:
    """Write each (target, desired) in order; on failure restore what was touched."""
    before = [(t, t.read()) for t, _ in steps]
    notes: list[tuple[str, str]] = []
    touched: list[tuple[Target, Any]] = []
    try:
        for (target, desired), (_, old) in zip(steps, before, strict=True):
            touched.append((target, old))
            notes.append((target.name, target.write(desired)))
    except Exception as exc:
        failures = []
        for target, old in reversed(touched):
            try:
                target.write(old)
            except Exception as rb_exc:  # noqa: BLE001 - report every rollback failure
                failures.append(f"{target.name}: {rb_exc}")
        detail = (
            f" Rollback lỗi: {'; '.join(failures)}" if failures else " Đã rollback."
        )
        raise ProxyError(
            f"Áp dụng thất bại ở '{touched[-1][0].name}': {exc}.{detail}"
        ) from exc
    return notes


def save_snapshot(state: dict[str, Any]) -> Path:
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    path = SNAPSHOT_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.json"
    atomic_write(path, json.dumps(state, indent=2, ensure_ascii=False) + "\n")
    for old in sorted(SNAPSHOT_DIR.glob("*.json"))[:-SNAPSHOT_KEEP]:
        old.unlink()
    return path


def latest_snapshot() -> Path | None:
    snaps = sorted(SNAPSHOT_DIR.glob("*.json")) if SNAPSHOT_DIR.exists() else []
    return snaps[-1] if snaps else None


# --------------------------------------------------------------------------- #
# Windows system proxy (read-only) and MSIX doctor
# --------------------------------------------------------------------------- #
def read_system_proxy() -> dict[str, Any]:
    info: dict[str, Any] = {"enabled": False, "server": "", "override": "", "pac": ""}
    if not IS_WINDOWS:
        return info
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INET_REG_PATH) as key:
        for name, field in (
            ("ProxyEnable", "enabled"),
            ("ProxyServer", "server"),
            ("ProxyOverride", "override"),
            ("AutoConfigURL", "pac"),
        ):
            with contextlib.suppress(FileNotFoundError):
                info[field] = winreg.QueryValueEx(key, name)[0]
    info["enabled"] = bool(info["enabled"])
    return info


def system_proxy_notes(profile: dict[str, Any] | None) -> list[str]:
    """Warn when the Windows system proxy disagrees with the profile."""
    if not IS_WINDOWS:
        return []
    inet = read_system_proxy()
    notes: list[str] = []
    if profile is not None:
        wants_proxy = bool(profile["http_proxy"])
        if wants_proxy and profile["system_proxy"] and not inet["enabled"]:
            notes.append("Windows system proxy đang TẮT, profile mong đợi bật.")
        if not wants_proxy and inet["enabled"]:
            notes.append(f"Windows system proxy vẫn BẬT ({inet['server']}).")
    if not inet["enabled"] and inet["server"]:
        notes.append(
            f"ProxyServer còn sót '{inet['server']}' dù proxy đang tắt. "
            "WinHTTP trong app MSIX có thể vẫn dùng nó: xóa ô Address trong Settings."
        )
    if notes:
        notes.append(f"Chỉnh trong Settings > Network > Proxy: {SETTINGS_HINT}")
    return notes


_PKG_READ = r"""
$ErrorActionPreference = 'SilentlyContinue'
$k = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings'
$p = Get-ItemProperty $k
$b = (Get-ItemProperty "$k\Connections").DefaultConnectionSettings
[pscustomobject]@{
  enabled = [bool]$p.ProxyEnable; server = [string]$p.ProxyServer
  override = [string]$p.ProxyOverride; pac = [string]$p.AutoConfigURL
  flags = if ($b) { [int]$b[8] } else { $null }
} | ConvertTo-Json -Compress | Set-Content -LiteralPath '__OUT__' -Encoding UTF8
"""

_PKG_FIX = r"""
$ErrorActionPreference = 'Stop'
$k = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings'
try {
  # reg.exe has no package identity and would export the REAL hive; back up the
  # package view from this (virtualized) PowerShell instead.
  Get-ItemProperty $k | Select-Object ProxyEnable, ProxyServer, ProxyOverride, AutoConfigURL |
    ConvertTo-Json | Set-Content -LiteralPath '__BACKUP__' -Encoding UTF8
  foreach ($n in @(__NAMES__)) { Remove-ItemProperty -Path $k -Name $n -ErrorAction SilentlyContinue }
  'ok' | Set-Content -LiteralPath '__OUT__' -Encoding UTF8
} catch { "error: $_" | Set-Content -LiteralPath '__OUT__' -Encoding UTF8 }
"""

_PKG_RUN = r"""
$ErrorActionPreference = 'Stop'
$pkg = Get-AppxPackage -Name 'Claude*' | Where-Object { $_.SignatureKind -ne 'System' } | Select-Object -First 1
if (-not $pkg) { 'no-package'; exit 0 }
$app = (Get-AppxPackageManifest $pkg).Package.Applications.Application | Select-Object -First 1
$running = [bool](Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "*\WindowsApps\$($pkg.PackageFamilyName.Split('_')[0])*" })
Invoke-CommandInDesktopPackage -PackageFamilyName $pkg.PackageFamilyName -AppId $app.Id `
  -Command 'powershell.exe' -Args '-NoProfile -NonInteractive -EncodedCommand __INNER__'
"$($pkg.PackageFamilyName)|$running"
"""


def _encode_ps(script: str) -> str:
    return base64.b64encode(script.encode("utf-16-le")).decode()


def run_in_claude_package(inner: str, timeout: float = 15.0) -> tuple[str, bool, str]:
    """Run a PowerShell script inside Claude Desktop's MSIX package.

    Returns (package family name, app running, script output). powershell.exe
    started this way sees the package's virtualized registry view.
    """
    # %TEMP% is shared with the package; other AppData paths may be virtualized.
    out = Path(tempfile.gettempdir()) / f"change-proxy-pkg-{os.getpid()}.txt"
    with contextlib.suppress(FileNotFoundError):
        out.unlink()
    inner = inner.replace("__OUT__", str(out))
    outer = _PKG_RUN.replace("__INNER__", _encode_ps(inner))
    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            _encode_ps(outer),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if proc.returncode != 0 or not lines:
        raise ProxyError(
            f"Không chạy được lệnh trong package Claude: {proc.stderr.strip()}"
        )
    if lines[-1] == "no-package":
        raise ProxyError("Không tìm thấy Claude Desktop (MSIX) trên máy.")
    family, _, running = lines[-1].partition("|")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if out.exists() and out.stat().st_size:
            time.sleep(0.2)  # let the writer finish
            text = out.read_text(encoding="utf-8-sig").strip()
            out.unlink()
            return family, running == "True", text
        time.sleep(0.3)
    raise ProxyError("Hết thời gian chờ kết quả từ package Claude.")


MSIX_FIELDS = (
    ("enabled", "ProxyEnable"),
    ("server", "ProxyServer"),
    ("override", "ProxyOverride"),
    ("pac", "AutoConfigURL"),
)


def classify_msix_diff(
    real: dict[str, Any], pkg: dict[str, Any]
) -> tuple[list[str], list[str]]:
    """Split differing values into (shadow, stale).

    shadow: the package hive holds its own value, or hides a proxy the user has
    enabled, so Claude Desktop does not follow the real settings.
    stale: the value is left only in the real hive while the proxy is off; the
    package is already cleaner, so there is nothing to fix inside it.
    """
    shadow: list[str] = []
    stale: list[str] = []
    for field, reg_name in MSIX_FIELDS:
        a, b = (
            str(int(bool(v))) if field == "enabled" else str(v or "")
            for v in (real[field], pkg.get(field))
        )
        if a == b:
            continue
        if pkg.get(field) or real["enabled"]:
            shadow.append(reg_name)
        else:
            stale.append(reg_name)
    return shadow, stale


def cmd_doctor(fix: bool) -> int:
    _require_windows()
    real = read_system_proxy()
    family, running, text = run_in_claude_package(_PKG_READ)
    try:
        pkg = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProxyError(f"Kết quả trong package không đọc được: {text}") from exc

    diff, stale = classify_msix_diff(real, pkg)
    print(f"{BOLD}Windows system proxy:{RESET} HKCU thật vs view của {family}")
    for field, reg_name in MSIX_FIELDS:
        a, b = (
            str(int(bool(v))) if field == "enabled" else str(v or "")
            for v in (real[field], pkg.get(field))
        )
        mark = ""
        if reg_name in diff:
            mark = f"  {BOLD_RED}≠ bị che (shadow){RESET}"
        elif reg_name in stale:
            mark = f"  {DIM}≠ chỉ còn sót ở HKCU thật{RESET}"
        print(f"  {reg_name:<14} thật={fmt(a)}  package={fmt(b)}{mark}")
    flags = pkg.get("flags")
    if flags is not None:
        print(
            f"  {'Blob flags':<14} package=0x{flags:02X} (01=direct, 03=proxy, 05=PAC, 09=auto)"
        )

    if not diff:
        print(
            f"\n{GREEN}✔ Hive MSIX của Claude Desktop không che proxy hệ thống.{RESET}"
        )
        if stale:
            print(
                f"  HKCU thật còn sót {', '.join(stale)} dù proxy đang tắt; "
                "Claude Desktop không dùng.\n"
                f"  Muốn dọn: xóa ô Address/exceptions trong Settings ({SETTINGS_HINT})."
            )
        return 0
    print(
        f"\n{BOLD_RED}✖ Hive MSIX của Claude Desktop đang che {', '.join(diff)}.{RESET}\n"
        "  Đổi trong Settings, inetcpl hay reboot đều không tới được các value này."
    )
    if not fix:
        print(
            f"  Sửa: đóng hẳn Claude Desktop, rồi tự chạy {BOLD}change-proxy doctor --fix-msix{RESET}."
        )
        return 1

    guard_agent("change-proxy doctor --fix-msix")
    if running:
        raise ProxyError(
            "Claude Desktop đang chạy. Thoát hẳn app (cả khay hệ thống) rồi chạy lại."
        )
    if not confirm(f"Xóa {', '.join(diff)} trong hive riêng của {family}?"):
        print("Đã hủy.")
        return 1
    tmp_backup = Path(tempfile.gettempdir()) / f"change-proxy-msix-{os.getpid()}.json"
    names = ",".join(f"'{n}'" for n in diff)
    script = _PKG_FIX.replace("__BACKUP__", str(tmp_backup)).replace("__NAMES__", names)
    _, _, result = run_in_claude_package(script)
    if result != "ok":
        raise ProxyError(f"Sửa thất bại: {result}")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    backup = STATE_DIR / f"claude-msix-inet-{time.strftime('%Y%m%d-%H%M%S')}.json"
    if tmp_backup.exists():
        shutil.move(tmp_backup, backup)
    print(f"{BOLD_GREEN}✔ Đã xóa trong package.{RESET} Backup: {backup}")
    print(
        f"{DIM}Mở lại Claude Desktop rồi chạy 'change-proxy doctor' để kiểm tra.{RESET}"
    )
    return 0


# --------------------------------------------------------------------------- #
# Shell output
# --------------------------------------------------------------------------- #
def env_lines(values: dict[str, str], shell: str) -> list[str]:
    lines: list[str] = []
    for k, v in values.items():
        names = [k, k.lower()] if shell == "bash" else [k]
        for n in names:
            if shell == "pwsh":
                if v:
                    lines.append(f"$env:{n} = '{v.replace(chr(39), chr(39) * 2)}'")
                else:
                    lines.append(f"Remove-Item Env:{n} -ErrorAction SilentlyContinue")
            elif shell == "cmd":
                lines.append(f'set "{n}={v.replace("%", "%%")}"')
            elif v:
                lines.append(
                    f"export {n}='{v.replace(chr(39), chr(39) + chr(92) + chr(39) * 2)}'"
                )
            else:
                lines.append(f"unset {n}")
    return lines


def write_session_file(values: dict[str, str]) -> bool:
    """Write set-commands for the calling wrapper to source. Returns True if written."""
    path = os.environ.get(SESSION_FILE_VAR)
    shell = os.environ.get(SESSION_SHELL_VAR)
    if not path or shell not in ("pwsh", "cmd"):
        return False
    lines = env_lines(values, shell)
    if shell == "pwsh":
        Path(path).write_text("\r\n".join(lines) + "\r\n", encoding="utf-8-sig")
    else:
        Path(path).write_text(
            "@echo off\r\n" + "\r\n".join(lines) + "\r\n", encoding="utf-8"
        )
    return True


def fmt(value: str) -> str:
    return value if value else f"{DIM}<unset>{RESET}"


# --------------------------------------------------------------------------- #
# Claude Desktop restart
# --------------------------------------------------------------------------- #
CLAUDE_STOP_TIMEOUT = 15

# Kills only processes under the package's install dir, so Claude Code CLI
# (also claude.exe) keeps running. /T takes the app's children with it.
_CLAUDE_RESTART = r"""
$ErrorActionPreference = 'Stop'
$pkg = Get-AppxPackage -Name 'Claude*' | Where-Object { $_.SignatureKind -ne 'System' } | Select-Object -First 1
if (-not $pkg) { 'no-package'; exit 0 }
$appId = ((Get-AppxPackageManifest $pkg).Package.Applications.Application | Select-Object -First 1).Id
$exe = Join-Path $pkg.InstallLocation 'app\Claude.exe'
function Get-ClaudeDesktop { @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$($pkg.InstallLocation)\*" }) }
$procs = Get-ClaudeDesktop
foreach ($p in $procs) { & taskkill.exe /F /T /PID $p.Id 2>&1 | Out-Null }
$deadline = (Get-Date).AddSeconds(__TIMEOUT__)
while ((Get-ClaudeDesktop).Count -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 300 }
if ((Get-ClaudeDesktop).Count) { 'still-running'; exit 0 }
$flags = '__FLAGS__'
if ($flags) {
  Invoke-CommandInDesktopPackage -PackageFamilyName $pkg.PackageFamilyName -AppId $appId -Command $exe -Args $flags
} else {
  Start-Process "shell:AppsFolder\$($pkg.PackageFamilyName)!$appId"
}
"ok|$($procs.Count)"
"""


def chromium_bypass(no_proxy: list[str]) -> str:
    """NO_PROXY entries → Chromium --proxy-bypass-list (';'-separated)."""
    rules: list[str] = []
    for item in no_proxy:
        if item.startswith("."):
            item = f"*{item}"
        elif ":" in item and not item.startswith("["):
            item = f"[{item}]"  # IPv6 literal
        rules.append(item)
    rules.append("<local>")
    return ";".join(dict.fromkeys(rules))


def claude_launch_flags(profile: dict[str, Any]) -> str:
    """Chromium flags for Claude Desktop; empty means a normal (direct) start.

    Electron ignores HTTP(S)_PROXY on Windows and reads only the system proxy,
    which change-proxy never writes, so the proxy goes in as a command-line flag.
    """
    url = profile["https_proxy"] or profile["http_proxy"]
    if not url:
        return ""
    return f"--proxy-server={url} --proxy-bypass-list={chromium_bypass(profile['no_proxy'])}"


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def desired_ssh(profile: dict[str, Any]) -> str:
    return render_ssh(profile) if profile["name"] != NONE_PROFILE else ""


def match_active(
    profiles: list[dict[str, Any]], env: dict[str, str], ssh: str | None
) -> str | None:
    """Return the profile whose env AND SSH file both match the current state."""
    for p in [builtin_none(), *profiles]:
        if profile_env(p) != env:
            continue
        try:
            want = desired_ssh(p)
        except ProxyError:
            continue
        if want == (ssh or ""):
            return p["name"]
    return None


def cmd_list() -> None:
    profiles = load_profiles()
    active = match_active(profiles, EnvTarget().read(), SshTarget().read())
    print(f"Proxy profiles ({PROXIES_FILE}):")
    for i, p in enumerate([*profiles, builtin_none()], 1):
        badge = f" {BOLD_GREEN}✔ [active]{RESET}" if p["name"] == active else ""
        target = p["http_proxy"] or f"{DIM}direct{RESET}"
        ssh = f" {DIM}[ssh]{RESET}" if p["ssh_proxy_hosts"] and p["http_proxy"] else ""
        print(f"  {i:2d}. {BOLD}{p['name']}{RESET} → {target}{ssh}{badge}")
    if not profiles:
        print(
            f"  {DIM}(Chưa có profile. Chạy 'change-proxy init' hoặc sửa {PROXIES_FILE}.){RESET}"
        )
    if active is None:
        print(f"  {YELLOW}(Trạng thái hiện tại không khớp profile nào.){RESET}")


def cmd_current() -> None:
    profiles = load_profiles()
    user = EnvTarget().read()
    ssh = SshTarget()
    ssh_content = ssh.read()
    session = {k: os.environ.get(k, "") for k in ENV_KEYS}
    active = match_active(profiles, user, ssh_content)

    print(
        f"{BOLD}Profile đang khớp:{RESET} {BOLD_GREEN}{active}{RESET}"
        if active
        else f"{BOLD}Profile đang khớp:{RESET} {YELLOW}(không khớp profile nào){RESET}"
    )
    print(f"\n{BOLD}User env{RESET} (process mới sẽ nhận):")
    for k in ENV_KEYS:
        print(f"  {k:<12}= {fmt(user[k])}")
    print(f"\n{BOLD}Session env{RESET} (shell hiện tại):")
    for k in ENV_KEYS:
        mark = "" if session[k] == user[k] else f"  {YELLOW}≠ User{RESET}"
        print(f"  {k:<12}= {fmt(session[k])}{mark}")
    if IS_WINDOWS:
        inet = read_system_proxy()
        print(f"\n{BOLD}Windows system proxy{RESET} (chỉ đọc, chỉnh trong Settings):")
        print(f"  ProxyEnable  = {inet['enabled']}")
        print(f"  ProxyServer  = {fmt(inet['server'])}")
        print(f"  ProxyOverride= {fmt(inet['override'])}")
        if inet["pac"]:
            print(f"  AutoConfigURL= {inet['pac']}")
        for note in system_proxy_notes(None):
            warn(note)
    print(f"\n{BOLD}SSH{RESET} ({ssh.managed}):")
    if not ssh.has_include():
        print(
            f"  {DIM}(chưa có '{SSH_INCLUDE}' trong {ssh.config}, xem 'change-proxy ssh-setup'){RESET}"
        )
    if ssh_content:
        for ln in ssh_content.splitlines():
            print(f"  {ln}")
    else:
        print(f"  {DIM}(không có proxy SSH){RESET}")
    url = user["HTTPS_PROXY"] or user["HTTP_PROXY"]
    if url:
        status, detail = test_proxy(url)
        color = GREEN if status == "alive" else BOLD_RED
        print(f"\n{BOLD}Liveness:{RESET} {color}{detail}{RESET}")


def cmd_test(name: str) -> int:
    if name:
        p = find_profile(load_profiles(), name)
        url, label = p["https_proxy"] or p["http_proxy"], p["name"]
    else:
        user = EnvTarget().read()
        url, label = user["HTTPS_PROXY"] or user["HTTP_PROXY"], "User env"
    if not url:
        ok, detail = test_direct()
        print(f"{label}: {GREEN if ok else BOLD_RED}{detail}{RESET}")
        return 0 if ok else 1
    status, detail = test_proxy(url)
    print(f"{label}: {GREEN if status == 'alive' else BOLD_RED}{detail}{RESET}")
    return 0 if status == "alive" else 1


def cmd_env(shell: str, name: str) -> None:
    if shell not in ("pwsh", "cmd", "bash"):
        raise ProxyError("Shell phải là một trong: pwsh, cmd, bash.")
    if name:
        values = profile_env(find_profile(load_profiles(), name))
    elif IS_WINDOWS:
        values = EnvTarget().read()
    else:
        raise ProxyError("Cần tên profile: change-proxy env bash <name>.")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(newline="\n")  # bash eval must not see \r
    print("\n".join(env_lines(values, shell)))


def check_reachability(profile: dict[str, Any], force: bool) -> bool:
    url = profile["https_proxy"] or profile["http_proxy"]
    if url:
        status, detail = test_proxy(url)
        if status == "alive":
            print(f"{GREEN}✔ Proxy {detail}{RESET}")
            return True
        warn(f"Proxy {detail}. Áp dụng profile này có thể làm mất kết nối ra ngoài.")
    else:
        ok, detail = test_direct()
        if ok:
            print(f"{GREEN}✔ {detail}{RESET}")
            return True
        warn(f"{detail}. Mạng hiện tại có thể cần proxy.")
    if force:
        return True
    if not sys.stdin.isatty():
        print("Dừng. Thêm --force để áp dụng dù kiểm tra thất bại.", file=sys.stderr)
        return False
    if confirm("Vẫn áp dụng?"):
        return True
    print("Đã hủy.")
    return False


def cmd_apply(name: str, force: bool) -> int:
    _require_windows()
    guard_agent(f"change-proxy {name}")
    profile = find_profile(load_profiles(), name)

    # Preflight: everything that can fail runs before the first write.
    validate_profile(profile)
    env_values = profile_env(profile)
    ssh = SshTarget()
    ssh_content = desired_ssh(profile)
    ssh.preflight(ssh_content)
    if not check_reachability(profile, force):
        return 1

    env = EnvTarget()
    with state_lock():
        snapshot = save_snapshot(
            {"profile": profile["name"], "env": env.read(), "ssh": ssh.read()}
        )
        notes = transact([(env, env_values), (ssh, ssh_content or None)])
    session_updated = write_session_file(env_values)

    print(f"{BOLD_GREEN}✔ Đã chuyển sang profile '{profile['name']}'.{RESET}")
    for k in ENV_KEYS:
        print(f"  {k:<12}= {fmt(env_values[k])}")
    for target, note in notes:
        print(f"  {target:<12}: {note}")
    print(f"{DIM}  Snapshot: {snapshot} (hoàn tác: change-proxy undo){RESET}")
    for note in system_proxy_notes(profile):
        warn(note)
    print()
    if session_updated:
        print(f"{DIM}Session shell hiện tại đã được cập nhật.{RESET}")
    else:
        print(
            f'{DIM}Session hiện tại chưa đổi. Git Bash: eval "$(change-proxy env bash)".{RESET}'
        )
    print(
        f"{DIM}App/terminal đang chạy (VS Code, MCP server...) phải đóng hẳn và mở lại. "
        f"Claude Desktop: change-proxy restart.{RESET}"
    )
    return 0


def cmd_undo() -> int:
    _require_windows()
    guard_agent("change-proxy undo")
    path = latest_snapshot()
    if path is None:
        raise ProxyError("Không có snapshot để hoàn tác.")
    state = json.loads(path.read_text(encoding="utf-8"))
    env_values = {k: str(state.get("env", {}).get(k, "")) for k in ENV_KEYS}
    with state_lock():
        notes = transact([(EnvTarget(), env_values), (SshTarget(), state.get("ssh"))])
        path.unlink()
    write_session_file(env_values)
    print(
        f"{BOLD_GREEN}✔ Đã khôi phục trạng thái trước khi áp dụng '{state.get('profile')}'.{RESET}"
    )
    for k in ENV_KEYS:
        print(f"  {k:<12}= {fmt(env_values[k])}")
    for target, note in notes:
        print(f"  {target:<12}: {note}")
    return 0


def cmd_restart() -> int:
    """Quit Claude Desktop (tray included) and start it with the active profile."""
    _require_windows()
    guard_agent("change-proxy restart")
    profiles = load_profiles()
    active = match_active(profiles, EnvTarget().read(), SshTarget().read())
    if active is None:
        raise ProxyError(
            "Trạng thái hiện tại không khớp profile nào. Chạy 'change-proxy <profile>' trước."
        )
    flags = claude_launch_flags(find_profile(profiles, active))
    script = _CLAUDE_RESTART.replace("__TIMEOUT__", str(CLAUDE_STOP_TIMEOUT)).replace(
        "__FLAGS__", flags.replace("'", "''")
    )
    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            _encode_ps(script),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=CLAUDE_STOP_TIMEOUT + 45,
    )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    last = lines[-1] if lines else ""
    if last == "no-package":
        raise ProxyError("Không tìm thấy Claude Desktop (MSIX) trên máy.")
    if last == "still-running":
        raise ProxyError(
            f"Claude Desktop vẫn chạy sau {CLAUDE_STOP_TIMEOUT}s, chưa mở lại. Thử lại hoặc đóng bằng Task Manager."
        )
    if proc.returncode != 0 or not last.startswith("ok|"):
        raise ProxyError(
            f"Không khởi động lại được Claude Desktop: {proc.stderr.strip() or last}"
        )

    killed = last.partition("|")[2]
    print(
        f"{BOLD_GREEN}✔ Đã khởi động lại Claude Desktop (đóng {killed} process).{RESET}"
    )
    print(f"  Profile : {active}")
    print(f"  Proxy   : {flags or f'{DIM}direct (mở bình thường){RESET}'}")
    print(
        f"{DIM}  Kiểm tra: dòng [bootPreconnect] mới nhất trong "
        f"%LOCALAPPDATA%\\Claude\\logs\\main.log ghi (proxied) hoặc (direct).{RESET}"
    )
    return 0


def cmd_ssh_setup() -> int:
    """One-time: add the Include line and migrate the legacy inline block."""
    guard_agent("change-proxy ssh-setup")
    ssh = SshTarget()
    raw = ssh.config.read_bytes() if ssh.config.exists() else b""
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    eol = "\r\n" if "\r\n" in text else "\n"
    rest, legacy = split_legacy_block(text)
    if ssh.has_include() and legacy is None:
        print(f"{GREEN}✔ {ssh.config} đã có '{SSH_INCLUDE}'.{RESET}")
        return 0
    if not any(ln.strip().lower() == SSH_INCLUDE.lower() for ln in rest.splitlines()):
        rest = f"{SSH_INCLUDE}{eol}{eol}{rest}"
    print(f"Sẽ sửa {ssh.config}:")
    if legacy is not None:
        print("  - gỡ khối inline của bản cũ")
    print(f"  - thêm '{SSH_INCLUDE}' ở đầu file")
    if not confirm("Tiếp tục?"):
        print("Đã hủy.")
        return 1
    with state_lock():
        if raw:
            backup = ssh.config.with_name(
                f"config.bak-{time.strftime('%Y%m%d-%H%M%S')}"
            )
            backup.write_bytes(raw)
            print(f"{DIM}  Backup: {backup}{RESET}")
        # In place (no rename) so the file keeps its ACL.
        ssh.config.parent.mkdir(parents=True, exist_ok=True)
        with open(ssh.config, "wb") as f:
            f.write((b"\xef\xbb\xbf" if bom else b"") + rest.encode("utf-8"))
    print(f"{BOLD_GREEN}✔ Xong.{RESET} Áp dụng lại profile để ghi {ssh.managed}.")
    return 0


def cmd_init() -> int:
    """Import the current User proxy env as profile 'default'."""
    if PROXIES_FILE.exists():
        raise ProxyError(f"{PROXIES_FILE} đã tồn tại.")
    state = EnvTarget().read()
    if not (state["HTTP_PROXY"] or state["HTTPS_PROXY"]):
        raise ProxyError("User env không có proxy để import.")
    profile = normalize_profile(
        {
            "name": "default",
            "http_proxy": state["HTTP_PROXY"],
            "https_proxy": state["HTTPS_PROXY"],
            "no_proxy": state["NO_PROXY"],
        }
    )
    save_profiles([profile])
    print(f"{GREEN}✔ Đã tạo {PROXIES_FILE} với profile 'default'.{RESET}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="change-proxy",
        description="Chuyển profile proxy (User env + SSH) từ configs/proxies.json. "
        "Không ghi Windows system proxy.",
        epilog="Ví dụ: change-proxy home | change-proxy none | change-proxy undo | "
        'change-proxy doctor | eval "$(change-proxy env bash)"',
    )
    parser.add_argument(
        "args",
        nargs="*",
        help="<profile> | env <pwsh|cmd|bash> [profile] | undo | doctor | restart | ssh-setup | init",
    )
    parser.add_argument("-l", "--list", action="store_true", help="Liệt kê profile.")
    parser.add_argument(
        "-c", "--current", action="store_true", help="In trạng thái proxy hiện tại."
    )
    parser.add_argument(
        "-t",
        "--test",
        nargs="?",
        const="",
        metavar="PROFILE",
        help="Kiểm tra proxy bằng CONNECT (hoặc đường direct nếu không có proxy).",
    )
    parser.add_argument(
        "-f", "--force", action="store_true", help="Áp dụng dù kiểm tra thất bại."
    )
    parser.add_argument(
        "--fix-msix",
        action="store_true",
        help="doctor: xóa value proxy bị che trong package Claude.",
    )
    ns = parser.parse_args()
    cmd = ns.args[0] if ns.args else ""

    try:
        if ns.list:
            cmd_list()
        elif ns.current:
            cmd_current()
        elif ns.test is not None:
            sys.exit(cmd_test(ns.test))
        elif cmd == "env":
            if len(ns.args) not in (2, 3):
                parser.error("Cú pháp: change-proxy env <pwsh|cmd|bash> [profile]")
            cmd_env(ns.args[1], ns.args[2] if len(ns.args) == 3 else "")
        elif cmd in SUBCOMMANDS:
            if len(ns.args) != 1:
                parser.error(f"'{cmd}' không nhận thêm đối số.")
            handlers = {
                "undo": cmd_undo,
                "doctor": lambda: cmd_doctor(ns.fix_msix),
                "restart": cmd_restart,
                "ssh-setup": cmd_ssh_setup,
                "init": cmd_init,
            }
            sys.exit(handlers[cmd]())
        elif len(ns.args) == 1:
            sys.exit(cmd_apply(cmd, ns.force))
        elif not ns.args:
            cmd_list()
            print(
                f"\n{DIM}Dùng: change-proxy <profile> | -c | -t [profile] | undo | doctor | restart | env <shell>{RESET}"
            )
        else:
            parser.error("Chỉ nhận một tên profile.")
    except ProxyError as exc:
        print(f"{BOLD_RED}✖ {exc}{RESET}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nĐã hủy.")
        sys.exit(130)


if __name__ == "__main__":
    main()
