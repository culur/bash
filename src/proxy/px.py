#!/usr/bin/env python3
"""
px: Switch HTTP proxy profiles stored in configs/proxies.json.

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
import re
import shlex
import shutil
import socket
import struct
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
SUBCOMMANDS = {
    "env",
    "undo",
    "doctor",
    "restart",
    "ssh-setup",
    "init",
    "edit",
    "clean",
    "set",
}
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
SSH_MANAGED = SSH_DIR / "config.d" / "px.conf"
SSH_INCLUDE = "Include config.d/px.conf"
# Names used before the rename to px; `ssh-setup` migrates them.
OLD_SSH_MANAGED = SSH_DIR / "config.d" / "change-proxy.conf"
OLD_SSH_INCLUDE = "Include config.d/change-proxy.conf"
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
CYAN = "\033[36m"
BOLD_MAGENTA = "\033[1;35m"
BOLD_BLUE = "\033[1;94m"
ORANGE = "\033[1;38;5;208m"
ADDR = "\033[38;5;117m"  # light sky blue for IPs, hosts and URLs


def addr(text: str) -> str:
    return f"{ADDR}{text}{RESET}"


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
            "Ghi cấu hình persistent chỉ hỗ trợ Windows. Dùng: px env bash <name>."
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
        raise ProxyError(f"Một px khác đang chạy (lock: {LOCK_FILE}).") from exc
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
        if "system_proxy" in item:
            warn(
                f"Profile '{p['name']}': bỏ 'system_proxy' (px không đụng Windows system proxy)."
            )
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
        for key in ("ssh_proxy_hosts", "ssh_proxy_command"):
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
    """~/.ssh/config.d/px.conf, pulled in by one Include line.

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

    def has_line(self, line: str) -> bool:
        return has_line(self.config_text(), line)

    def has_include(self) -> bool:
        return self.has_line(SSH_INCLUDE)

    def preflight(self, desired: str) -> None:
        text = self.config_text()
        if split_legacy_block(text)[1] is not None or has_line(text, OLD_SSH_INCLUDE):
            raise ProxyError(
                f"{self.config} còn cấu hình của bản cũ (change-proxy). Chạy 'px ssh-setup' trước."
            )
        if desired and not self.has_include():
            raise ProxyError(
                f"{self.config} chưa có dòng '{SSH_INCLUDE}'. Chạy 'px ssh-setup' trước."
            )


def has_line(text: str, line: str) -> bool:
    return any(ln.strip().lower() == line.lower() for ln in text.splitlines())


def drop_lines(text: str, line: str) -> str:
    """Remove every `line` (and one blank line right after it)."""
    out: list[str] = []
    skip_blank = False
    for ln in text.splitlines(keepends=True):
        if ln.strip().lower() == line.lower():
            skip_blank = True
            continue
        if skip_blank and not ln.strip():
            skip_blank = False
            continue
        skip_blank = False
        out.append(ln)
    return "".join(out)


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
        f"# Managed by px (profile: {profile['name']}). Do not edit.\n"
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


def system_proxy_notes() -> list[str]:
    """Report (never change) the Windows system proxy: px does not manage it."""
    if not IS_WINDOWS:
        return []
    inet = read_system_proxy()
    if not inet["enabled"]:
        return []
    return [
        (
            f"Windows system proxy đang BẬT ({inet['server']}). px không quản lý phần này; "
            f"tắt trong Settings nếu không cần: {SETTINGS_HINT}"
        )
    ]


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
        if field == "override" and not (real["server"] or pkg.get("server")):
            # Exceptions mean nothing without a proxy server (Settings keeps
            # "<local>" once the local-bypass box was ticked), so ignore them.
            continue
        if pkg.get(field) or real["enabled"]:
            shadow.append(reg_name)
        else:
            stale.append(reg_name)
    return shadow, stale


def decode_conn_blob(blob: bytes) -> dict[str, Any]:
    """Decode Connections\\DefaultConnectionSettings (flags, server, bypass)."""
    _, counter, flags = struct.unpack_from("<III", blob, 0)
    off = 12
    n = struct.unpack_from("<I", blob, off)[0]
    server = blob[off + 4 : off + 4 + n].decode("ascii", "replace")
    off += 4 + n
    n = struct.unpack_from("<I", blob, off)[0]
    bypass = blob[off + 4 : off + 4 + n].decode("ascii", "replace")
    return {"counter": counter, "flags": flags, "server": server, "bypass": bypass}


def read_conn_blob() -> dict[str, Any] | None:
    path = INET_REG_PATH + r"\Connections"
    with (
        contextlib.suppress(OSError, ValueError, struct.error),
        winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key,
    ):
        return decode_conn_blob(
            winreg.QueryValueEx(key, "DefaultConnectionSettings")[0]
        )
    return None


def log_step(n: int, title: str, shown: str, lines: list[str]) -> None:
    print(f"\n{BOLD}{CYAN}[{n}]{RESET} {BOLD}{title}{RESET}")
    print(f"  {DIM}❯ {shown}{RESET}")
    for ln in lines or ["(không có output)"]:
        print(f"  {DIM}│{RESET} {ln}")


def run_cmd(argv: list[str], timeout: float = 30) -> list[str]:
    exe = shutil.which(argv[0])
    if not exe:
        return [f"(không tìm thấy lệnh {argv[0]})"]
    try:
        proc = subprocess.run(
            [exe, *argv[1:]],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"(lỗi: {exc})"]
    return [
        ln.rstrip() for ln in (proc.stdout + proc.stderr).splitlines() if ln.strip()
    ]


def run_ps(script: str) -> list[str]:
    return run_cmd(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]
    )


def ssh_route_of(lines: list[str]) -> str:
    for ln in lines:
        if ln.lower().startswith("proxycommand") and "-H " in ln:
            return f"proxy {ln.split('-H ', 1)[1].split()[0]}"
    return "direct"


def ssh_g(host: str) -> list[str]:
    keep = ("hostname", "port", "proxycommand")
    return [
        ln for ln in run_cmd(["ssh", "-G", host]) if ln.split(" ", 1)[0].lower() in keep
    ]


def component_state(want: str, have: str) -> str:
    """One proxy type of a profile vs what is set now."""
    if not want:
        return f"{DIM}— không cấu hình{RESET}"
    if have == want:
        return f"{GREEN}✅ đang áp dụng{RESET}"
    if not have:
        return f"{DIM}⚪ chưa áp dụng{RESET}"
    return f"{YELLOW}🔸 máy đang dùng giá trị khác{RESET}"


SITES = (
    ("Lập trình", "GitHub", "github.com"),
    ("Lập trình", "GitHub API", "api.github.com"),
    ("Lập trình", "GitHub raw", "raw.githubusercontent.com"),
    ("Lập trình", "npm", "registry.npmjs.org"),
    ("Lập trình", "PyPI", "pypi.org"),
    ("Lập trình", "PyPI files", "files.pythonhosted.org"),
    ("Lập trình", "Docker Hub", "registry-1.docker.io"),
    ("Lập trình", "Azure DevOps", "dev.azure.com"),
    ("Lập trình", "Microsoft login", "login.microsoftonline.com"),
    ("Lập trình", "VS Code Marketplace", "marketplace.visualstudio.com"),
    ("Lập trình", "Anthropic API", "api.anthropic.com"),
    ("Lập trình", "claude.ai", "claude.ai"),
    ("Lập trình", "OpenAI API", "api.openai.com"),
    ("Lập trình", "Stack Overflow", "stackoverflow.com"),
    ("Mạng xã hội", "YouTube", "www.youtube.com"),
    ("Mạng xã hội", "Facebook", "www.facebook.com"),
)


def check_sites(proxy_url: str) -> list[tuple[str, str, str, bool, str]]:
    """CONNECT through the proxy to every site in parallel.

    Returns (group, name, host, ok, detail) in SITES order.
    """
    from concurrent.futures import ThreadPoolExecutor

    def one(site: tuple[str, str, str]) -> tuple[str, str, str, bool, str]:
        group, name, host = site
        status, detail = test_proxy(proxy_url, (host, 443))
        m = re.search(r"\((\d+) ms\)", detail)
        short = f"{m.group(1)} ms" if m else detail.split(": ", 1)[-1]
        return group, name, host, status == "alive", short

    with ThreadPoolExecutor(max_workers=len(SITES)) as pool:
        return list(pool.map(one, SITES))


def proxy_channel(
    host: str, port: int, ts_peers: dict[str, tuple[str, bool]], lan_prefixes: set[str]
) -> tuple[str, list[str]]:
    """How this machine reaches the proxy host. Returns (summary, raw log lines)."""
    if host in ts_peers:
        name, online = ts_peers[host]
        if not online:
            return f"{BOLD_RED}Tailscale, peer '{name}' OFFLINE{RESET}", []
        log = run_cmd(
            ["tailscale", "ping", "-c", "1", "--timeout", "3s", host], timeout=10
        )
        pong = next((ln for ln in log if ln.startswith("pong")), "")
        m = re.search(r" via (\S+) in (\d+)ms", pong)
        if not m:
            return f"{YELLOW}Tailscale '{name}', không ping được{RESET}", log
        via, ms = m.group(1), m.group(2)
        if via.startswith("DERP"):
            kind = f"{YELLOW}qua trung gian {via}{RESET}"
        else:
            kind = f"{GREEN}direct (P2P){RESET} {addr(via)}"
        return f"Tailscale '{name}', {kind}, ping {BOLD}{ms} ms{RESET}", log
    prefix = ".".join(host.split(".")[:3])
    start = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=TEST_TIMEOUT):
            ms = (time.perf_counter() - start) * 1000
    except OSError as exc:
        return (
            f"{BOLD_RED}không kết nối được {host}:{port} ({exc.__class__.__name__}){RESET}",
            [],
        )
    where = (
        "LAN nội bộ (cùng subnet)"
        if prefix in lan_prefixes
        else "mạng định tuyến (khác subnet)"
    )
    return f"{where}, TCP connect {BOLD}{ms:.0f} ms{RESET}", [
        f"TCP connect {host}:{port} OK ({ms:.0f} ms)"
    ]


def detect_proxy_software(url: str) -> tuple[str, list[str]]:
    """Ask the proxy for a host that cannot exist and read its error-page headers.

    Returns (software name or '', raw header lines). Squid, tinyproxy, Privoxy,
    mitmproxy, 3proxy and CCProxy all reveal themselves in Server/Via/Proxy-Agent.
    """
    hp = proxy_host_port(url)
    if not hp:
        return "", []
    req = (
        "GET http://px-probe.invalid/ HTTP/1.1\r\n"
        "Host: px-probe.invalid\r\nConnection: close\r\n\r\n"
    )
    try:
        with socket.create_connection(hp, timeout=TEST_TIMEOUT) as sock:
            sock.settimeout(TEST_TIMEOUT)
            sock.sendall(req.encode())
            data = b""
            while b"\r\n\r\n" not in data and len(data) < 16384:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
    except OSError as exc:
        return "", [f"(lỗi: {exc.__class__.__name__})"]
    head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1", "replace").splitlines()
    keep = ("server:", "via:", "proxy-agent:", "x-squid-error:", "x-cache:")
    lines = head[:1] + [h for h in head[1:] if h.lower().startswith(keep)]
    name = ""
    for h in lines[1:]:
        key, _, value = h.partition(":")
        if key.lower() in ("server", "proxy-agent") and value.strip():
            name = value.strip()
            break
    if not name:
        for h in lines[1:]:
            if h.lower().startswith("via:"):
                name = h.split(":", 1)[1].strip()  # e.g. "1.1 pc (squid/6.10)"
            elif h.lower().startswith("x-squid-error:"):
                name = name or "squid"
    return name, lines


def print_profile_states(
    profiles: list[dict[str, Any]],
    env: dict[str, str],
    ssh_text: str,
    channels: dict[str, str],
    sites: dict[str, list[tuple[str, str, str, bool, str]]],
    software: dict[str, str],
) -> None:
    """Part 3: per profile (except 'none') applied state, services, channel, sites."""
    print(f"\n{BOLD}{CYAN}🧾 ═══ PHẦN 3: PROFILE ═══{RESET}")
    if not profiles:
        print(f"  {DIM}(chưa có profile nào ngoài none){RESET}")
    for p in profiles:
        try:
            ssh_want = render_ssh(p)
        except ProxyError:
            ssh_want = ""
        want = profile_env(p)
        services = [
            ("HTTP proxy", want["HTTP_PROXY"], env["HTTP_PROXY"], want["HTTP_PROXY"]),
            (
                "HTTPS proxy",
                want["HTTPS_PROXY"],
                env["HTTPS_PROXY"],
                want["HTTPS_PROXY"],
            ),
            ("SSH", ssh_want, ssh_text, ", ".join(p["ssh_proxy_hosts"])),
            ("SOCKS5", "", "", ""),
        ]
        configured = [s for s in services if s[1]]
        active = [s for s in configured if s[2] == s[1]]
        if configured and len(active) == len(configured):
            state = f"{BOLD_GREEN}🟢 đang áp dụng{RESET}"
        elif active:
            state = (
                f"{YELLOW}🟡 áp dụng một phần ({len(active)}/{len(configured)}){RESET}"
            )
        else:
            state = f"{DIM}⚪ chưa áp dụng{RESET} {DIM}(bật: px set {p['name']}){RESET}"
        print(f"\n  {BOLD_BLUE}📦 Profile: {p['name']}{RESET}  {state}")

        print(f"    {BOLD}Dịch vụ{RESET}")
        for label, w, h, shown in services:
            if not w:
                dot = f"{DIM}⚫ chưa có config{RESET}"
            elif h == w:
                dot = f"{GREEN}🟢 active{RESET}"
            elif h:
                dot = f"{YELLOW}🟡 máy đang dùng giá trị khác{RESET}"
            else:
                dot = f"{DIM}⚪ có config, chưa active{RESET}"
            extra = " " + ", ".join(addr(s) for s in shown.split(", ")) if shown else ""
            print(f"      • {label:<12} {dot}{extra}")

        url = p["https_proxy"] or p["http_proxy"]
        hp = proxy_host_port(url)
        if hp:
            print(f"    {BOLD}Kênh kết nối{RESET} {DIM}[16]{RESET}")
            print(
                f"      • máy này → {addr(f'{hp[0]}:{hp[1]}')}: {channels.get(hp[0], '?')}"
            )
            sw = software.get(url, "")
            shown = (
                f"{BOLD_MAGENTA}{sw}{RESET}"
                if sw
                else f"{DIM}không nhận ra (proxy giấu header){RESET}"
            )
            print(f"      • phần mềm proxy: {shown}")

        results = sites.get(url) or []
        if results:
            ok = sum(1 for r in results if r[3])
            print(
                f"    {BOLD}Web proxy truy cập được{RESET} {DIM}({ok}/{len(results)}) [17]{RESET}"
            )
            width = max(len(r[1]) for r in results)
            for group in dict.fromkeys(r[0] for r in results):
                print(f"      {CYAN}{group}{RESET}")
                for _, name, host, good, detail in (
                    r for r in results if r[0] == group
                ):
                    if good:
                        line = f"{GREEN}🟢 {name:<{width}}{RESET}  {DIM}https://{host}{RESET}"
                    else:
                        line = (
                            f"{BOLD_RED}🔴 {name:<{width}}{RESET}  {DIM}https://{host}{RESET}"
                            f"  {BOLD_RED}{detail}{RESET}"
                        )
                    print(f"        {line}")


AZ_TARGETS = (("dev.azure.com", 443), ("login.microsoftonline.com", 443))


def cmd_doctor(fix: bool) -> int:
    _require_windows()
    print(f"{BOLD}{CYAN}🩺 ═══ PHẦN 1: LOG CÁC LỆNH KIỂM TRA (chỉ đọc) ═══{RESET}")

    env = EnvTarget().read()
    ps = (
        "foreach ($n in 'HTTP_PROXY','HTTPS_PROXY','NO_PROXY','ALL_PROXY') "
        '{ "$n=" + [Environment]::GetEnvironmentVariable($n,"User") }'
    )
    log_step(1, "🧩 User env (process mở mới sẽ nhận)", ps, run_ps(ps))

    session = {k: os.environ.get(k, "") for k in ENV_KEYS}
    log_step(
        2,
        "💻 Session env (shell đang chạy px)",
        "$env:HTTP_PROXY; $env:HTTPS_PROXY; $env:NO_PROXY",
        [f"{k}={v}" for k, v in session.items()],
    )

    ssh_text = SshTarget().read() or ""
    log_step(
        3,
        "🔑 SSH: file proxy do px quản lý",
        f"Get-Content {SSH_MANAGED}",
        ssh_text.splitlines() or ["(file không tồn tại)"],
    )
    gh_ssh = ssh_g("github.com")
    log_step(
        4,
        "🐙 SSH: cấu hình ssh dùng cho github.com",
        'ssh -G github.com | Select-String "^(hostname|port|proxycommand) "',
        gh_ssh,
    )
    az_ssh = ssh_g("ssh.dev.azure.com")
    log_step(
        5,
        "🔷 SSH: cấu hình ssh dùng cho Azure DevOps",
        'ssh -G ssh.dev.azure.com | Select-String "^(hostname|port|proxycommand) "',
        az_ssh,
    )

    real = read_system_proxy()
    ps = (
        f"Get-ItemProperty 'HKCU:\\{INET_REG_PATH}' | "
        "Select-Object ProxyEnable,ProxyServer,ProxyOverride,AutoConfigURL | Format-List"
    )
    log_step(6, "🪟 Windows system proxy: value trong HKCU", ps, run_ps(ps))
    blob = read_conn_blob()
    log_step(
        7,
        "🧱 Windows system proxy: blob mà Settings hiển thị",
        f"decode HKCU\\{INET_REG_PATH}\\Connections\\DefaultConnectionSettings",
        [
            f"flags=0x{blob['flags']:02X} (01=direct, 03=proxy, 05=PAC, 09=auto)",
            f"server={blob['server'] or '<trống>'}",
            f"bypass={blob['bypass'] or '<trống>'}",
        ]
        if blob
        else ["(không có blob)"],
    )

    family, running, text = run_in_claude_package(_PKG_READ)
    try:
        pkg = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProxyError(f"Kết quả trong package không đọc được: {text}") from exc
    log_step(
        8,
        "🤖 Claude Desktop: proxy nhìn từ trong package MSIX",
        f"Invoke-CommandInDesktopPackage {family} -> Get-ItemProperty Internet Settings",
        [f"{k}={v}" for k, v in pkg.items()] + [f"app đang chạy={running}"],
    )

    winhttp_log = run_cmd(["netsh", "winhttp", "show", "proxy"])
    log_step(
        9, "🔩 WinHTTP (service hệ thống)", "netsh winhttp show proxy", winhttp_log
    )
    winhttp = ""
    for ln in winhttp_log:
        if "proxy server" in ln.lower() and ":" in ln:
            winhttp = ln.split(":", 1)[1].strip()

    ps = (
        "foreach ($b in 'msedge.exe','chrome.exe') { "
        "$p = @(Get-CimInstance Win32_Process -Filter \"Name='$b'\"); "
        '"$b process: $($p.Count)"; '
        "$p | ForEach-Object { if ($_.CommandLine -match '--proxy-server=\"?([^\"\\s]+)') "
        '{ "$b --proxy-server=$($Matches[1])" } } | Sort-Object -Unique }'
    )
    browser_log = run_ps(ps)
    log_step(
        10, "🧭 Trình duyệt: process Edge, Chrome và cờ --proxy-server", ps, browser_log
    )
    browsers: dict[str, dict[str, Any]] = {
        "msedge.exe": {"count": 0, "flag": ""},
        "chrome.exe": {"count": 0, "flag": ""},
    }
    for ln in browser_log:
        exe, _, rest = ln.partition(" ")
        if exe not in browsers:
            continue
        if rest.startswith("process:"):
            with contextlib.suppress(ValueError):
                browsers[exe]["count"] = int(rest.split(":", 1)[1])
        elif rest.startswith("--proxy-server="):
            browsers[exe]["flag"] = rest.split("=", 1)[1]

    az_log = run_cmd(["az", "--version"], timeout=60)
    az_found = not az_log[0].startswith("(không tìm thấy")
    log_step(
        11,
        "🔵 Azure CLI (az): phiên bản",
        "az --version",
        [ln for ln in az_log if ln.startswith(("azure-cli", "(không", "(lỗi"))]
        or az_log[:1],
    )

    env_proxy = env["HTTPS_PROXY"] or env["HTTP_PROXY"]
    profiles = load_profiles()
    proxies = sorted(
        {p["https_proxy"] or p["http_proxy"] for p in profiles if p["http_proxy"]}
    )
    targets = [
        (TEST_TARGET, "GitHub: gh, git, Claude Code tải plugin"),
        (AZ_TARGETS[0], "Azure DevOps: az devops, git https"),
        (AZ_TARGETS[1], "đăng nhập Microsoft: az login"),
    ]
    names = {
        u: ", ".join(
            p["name"] for p in profiles if (p["https_proxy"] or p["http_proxy"]) == u
        )
        for u in proxies
    }
    reach: list[str] = []  # flat list of failures, for the findings
    reach_log: list[str] = []

    def ms(detail: str) -> str:
        m = re.search(r"\((\d+) ms\)", detail)
        return f"{m.group(1)} ms" if m else ""

    direct_label = "đi thẳng (direct)"
    proxy_labels = {u: f"qua proxy {names[u]} ({u.split('://')[-1]})" for u in proxies}
    width = max([len(direct_label), *map(len, proxy_labels.values())])
    for (host, port), purpose in targets:
        reach_log.append(f"🎯 {host}:{port}  ({purpose})")
        ok, detail = test_direct((host, port))
        mark = "✅" if ok else "❌"
        shown = ms(detail) if ok else detail
        reach_log.append(f"   {mark} {direct_label:<{width}}  {shown}")
        if not ok:
            reach.append(f"{host}:{port} direct: {detail}")
        for u in proxies:
            status, detail = test_proxy(u, (host, port))
            mark = "✅" if status == "alive" else "❌"
            label = proxy_labels[u]
            shown = ms(detail) if status == "alive" else detail
            reach_log.append(f"   {mark} {label:<{width}}  {shown}")
            if status != "alive":
                reach.append(f"{host}:{port} {label}: {detail}")
    log_step(
        12,
        "📡 Kết nối thực tế: mỗi đích thử đi thẳng và đi qua proxy",
        "TCP connect (direct) và HTTP CONNECT (qua proxy) tới từng đích, timeout 3s",
        reach_log,
    )

    vscode_settings = (
        Path(os.environ.get("APPDATA", "")) / "Code" / "User" / "settings.json"
    )
    vscode_found = vscode_settings.exists() or shutil.which("code") is not None
    vscode_lines = (
        [
            ln.strip()
            for ln in vscode_settings.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()
            if '"http.proxy' in ln
        ]
        if vscode_settings.exists()
        else ["(không có settings.json)"]
    )
    log_step(
        13,
        "📝 VS Code: cài đặt http.proxy trong settings.json",
        f'Select-String \'"http.proxy\' "{vscode_settings}"',
        vscode_lines
        or ["(không đặt http.proxy: dùng env lúc mở app, rồi proxy hệ thống)"],
    )
    vscode_proxy = ""
    for ln in vscode_lines:
        if ln.startswith('"http.proxy"') and ":" in ln:
            vscode_proxy = ln.split(":", 1)[1].strip().strip(",").strip('"')

    ps = (
        "Get-NetIPConfiguration | Where-Object { $_.NetAdapter.Status -eq 'Up' } | "
        "ForEach-Object { \"$($_.InterfaceAlias) | IPv4=$($_.IPv4Address.IPAddress -join ',') "
        "| GW=$($_.IPv4DefaultGateway.NextHop -join ',') "
        "| DNS=$($_.DNSServer.ServerAddresses -join ',')\" }"
    )
    ifaces = [ln for ln in run_ps(ps) if " | IPv4=" in ln]
    log_step(14, "🛜 Card mạng đang Up: IP, gateway, DNS", ps, ifaces)

    ts_text = run_cmd(["tailscale", "status"])
    log_step(15, "🔗 Tailscale", "tailscale status", ts_text[:25])
    ts_json: dict[str, Any] = {}
    if shutil.which("tailscale"):
        with contextlib.suppress(json.JSONDecodeError):
            ts_json = json.loads("\n".join(run_cmd(["tailscale", "status", "--json"])))
    ts_peers: dict[str, tuple[str, bool]] = {}
    for peer in (ts_json.get("Peer") or {}).values():
        for ip in peer.get("TailscaleIPs") or []:
            ts_peers[ip] = (peer.get("HostName", "?"), bool(peer.get("Online")))
    if not shutil.which("tailscale"):
        ts_summary = f"{DIM}chưa cài{RESET}"
    elif not ts_json:
        ts_summary = f"{YELLOW}không đọc được trạng thái{RESET}"
    else:
        state = ts_json.get("BackendState", "?")
        me = ts_json.get("Self") or {}
        ips = ", ".join(me.get("TailscaleIPs") or [])
        color = GREEN if state == "Running" else YELLOW
        ips = ", ".join(addr(ip) for ip in me.get("TailscaleIPs") or [])
        ts_summary = f"{color}{state}{RESET}, máy này {me.get('HostName', '?')} ({ips})"

    # Exit node: when set, ALL internet traffic of this machine leaves via that peer.
    exit_node = ""
    for peer in (ts_json.get("Peer") or {}).values():
        if peer.get("ExitNode"):
            ips = peer.get("TailscaleIPs") or ["?"]
            online = "online" if peer.get("Online") else "OFFLINE"
            exit_node = f"{peer.get('HostName', '?')} ({ips[0]}, {online})"
    if not exit_node and ts_json.get("ExitNodeStatus"):
        st = ts_json["ExitNodeStatus"]
        exit_node = f"{(st.get('TailscaleIPs') or ['?'])[0]} ({'online' if st.get('Online') else 'OFFLINE'})"

    # Is each profile's proxy host a Tailscale peer, and is it online?
    proxy_hosts: dict[str, str] = {}
    for p in load_profiles():
        hp = proxy_host_port(p["https_proxy"] or p["http_proxy"])
        if not hp or hp[0] in proxy_hosts:
            continue
        host = hp[0]
        if host in ts_peers:
            name, online = ts_peers[host]
            proxy_hosts[host] = (
                f"{GREEN}peer Tailscale '{name}' online{RESET}"
                if online
                else f"{BOLD_RED}peer Tailscale '{name}' OFFLINE{RESET}"
            )
        elif host.startswith("100."):
            proxy_hosts[host] = (
                f"{YELLOW}IP dải Tailscale nhưng không thấy trong peer{RESET}"
            )
        else:
            proxy_hosts[host] = "không thuộc Tailscale"

    lan_prefixes = set()
    for iface in ifaces:
        for kv in iface.split("|"):
            if kv.strip().startswith("IPv4="):
                for ip in kv.split("=", 1)[1].split(","):
                    if ip.strip():
                        lan_prefixes.add(".".join(ip.strip().split(".")[:3]))
    channels: dict[str, str] = {}
    channel_log: list[str] = []
    sites: dict[str, list[tuple[str, str, str, bool, str]]] = {}
    software: dict[str, str] = {}
    site_log: list[str] = []
    for u in proxies:
        hp = proxy_host_port(u)
        if not hp:
            continue
        if hp[0] not in channels:
            summary, raw = proxy_channel(hp[0], hp[1], ts_peers, lan_prefixes)
            channels[hp[0]] = summary
            channel_log += [f"{hp[0]}: {ln}" for ln in raw] or [
                f"{hp[0]}: {re.sub(r'\x1b\[[0-9;]*m', '', summary)}"
            ]
        sw, sw_lines = detect_proxy_software(u)
        software[u] = sw
        channel_log.append(f"{hp[0]}: GET http://px-probe.invalid/ qua proxy ->")
        channel_log += [f"   {ln}" for ln in sw_lines]
        sites[u] = check_sites(u)
        site_log.append(f"qua {names[u]} ({u.split('://')[-1]}):")
        for group, name, host, good, detail in sites[u]:
            site_log.append(
                f"  {'✅' if good else '❌'} {group:<12} {name:<20} {host:<30} {detail}"
            )
    log_step(
        16,
        "🛰 Kênh kết nối và phần mềm của máy proxy",
        "tailscale ping -c 1 <host> (peer Tailscale) hoặc TCP connect <host>:<port>",
        channel_log or ["(không có profile dùng proxy)"],
    )
    log_step(
        17,
        "🌍 Web truy cập được qua proxy của từng profile",
        "HTTP CONNECT <site>:443 qua proxy, chạy song song, timeout 3s",
        site_log or ["(không có profile dùng proxy)"],
    )

    # ------------------------------------------------------------------ #
    print(f"\n{BOLD}{CYAN}📋 ═══ PHẦN 2: KẾT LUẬN ═══{RESET}")
    active = match_active(profiles, env, ssh_text or None)
    print(
        f"\n🎯 Profile px đang khớp: {BOLD_GREEN if active else YELLOW}{active or '(không khớp profile nào)'}{RESET} {DIM}[1][3]{RESET}"
    )

    def via(enabled: bool, server: str, pac: str = "") -> str:
        if pac:
            return f"PAC {pac}"
        return f"proxy {server}" if enabled and server else "direct"

    env_route = f"proxy {env_proxy}" if env_proxy else "direct"
    if env_proxy and env["NO_PROXY"]:
        env_route += " (trừ NO_PROXY)"
    inet_route = via(real["enabled"], real["server"], real["pac"])

    def browser_route(exe: str) -> str:
        b = browsers[exe]
        if b["flag"]:
            return f"proxy {b['flag']} (cờ --proxy-server, {b['count']} process)"
        if b["count"]:
            return f"{inet_route} (đang chạy {b['count']} process, theo proxy hệ thống)"
        return f"{inet_route} khi mở (đang tắt)"

    pkg_route = via(
        bool(pkg.get("enabled")),
        str(pkg.get("server") or ""),
        str(pkg.get("pac") or ""),
    )
    winhttp_route = (
        f"proxy {winhttp}" if winhttp and "direct" not in winhttp.lower() else "direct"
    )

    # VS Code: http.proxy setting wins, then the env it was started with,
    # then the system proxy (Chromium).
    if not vscode_found:
        vscode_route = "chưa cài"
    elif vscode_proxy:
        vscode_route = f"proxy {vscode_proxy} (http.proxy trong settings.json)"
    elif env_proxy:
        vscode_route = f"proxy {env_proxy} (env, nếu mở app sau lần đổi)"
    else:
        vscode_route = f"{inet_route} (không có http.proxy, env trống)"

    def cli(name: str, exe: str) -> tuple[str, str, str]:
        installed = shutil.which(exe) is not None
        return (name, env_route if installed else "chưa cài", "[1]")

    groups = [
        (
            "🧠 AI agent CLI (đọc HTTPS_PROXY)",
            [
                cli("Claude Code CLI và MCP server con", "claude"),
                cli("agy CLI", "agy"),
                cli("codex CLI", "codex"),
            ],
        ),
        (
            "🧰 CLI dịch vụ (đọc HTTPS_PROXY)",
            [
                cli("gh (GitHub CLI)", "gh"),
                ("az (Azure CLI)", env_route if az_found else "chưa cài", "[1][11]"),
            ],
        ),
        (
            "🔧 Git và công cụ dev",
            [
                ("git qua https, npm, pnpm, pip, uv, curl", env_route, "[1]"),
                ("git qua SSH tới github.com", ssh_route_of(gh_ssh), "[4]"),
                ("git qua SSH tới Azure DevOps", ssh_route_of(az_ssh), "[5]"),
            ],
        ),
        (
            "🚀 Ứng dụng lập trình (desktop)",
            [
                ("Giao diện Claude Desktop", pkg_route, "[8]"),
                ("VS Code", vscode_route, "[1][6][13]"),
            ],
        ),
        (
            "🌐 Trình duyệt",
            [
                ("Edge", browser_route("msedge.exe"), "[6][10]"),
                ("Chrome", browser_route("chrome.exe"), "[6][10]"),
                (
                    "Firefox",
                    "cài đặt proxy riêng (Settings > Network Settings), px không đọc được",
                    "",
                ),
            ],
        ),
        (
            "🪟 Ứng dụng Windows",
            [
                ("Teams, Office", inet_route, "[6]"),
                ("Windows Update, service hệ thống", winhttp_route, "[9]"),
            ],
        ),
    ]

    print(f"\n{BOLD}🌍 Trạng thái mạng:{RESET}")
    for iface in ifaces:
        name, *fields = [x.strip() for x in iface.split("|")]
        kv = dict(f.split("=", 1) for f in fields if "=" in f)
        extra = f", gateway {addr(kv['GW'])}" if kv.get("GW") else ""
        dns = kv.get("DNS", "")
        if dns and not dns.startswith("fec0:"):
            extra += ", DNS " + ", ".join(addr(d) for d in dns.split(","))
        print(f"  • {name}: {addr(kv.get('IPv4') or '-')}{extra} {DIM}[14]{RESET}")
    if not ifaces:
        print(f"  • {YELLOW}không thấy card mạng nào đang Up{RESET} {DIM}[14]{RESET}")
    print(f"  • Tailscale: {ts_summary} {DIM}[15]{RESET}")
    if ts_json:
        if exit_node:
            print(
                f"  • Exit node: {YELLOW}đang dùng {exit_node}{RESET}: toàn bộ traffic Internet "
                f"của máy này đi qua máy đó, kể cả khi px set none {DIM}[15]{RESET}"
            )
            print(f"    Tắt exit node: {BOLD}tailscale set --exit-node={RESET}")
        else:
            print(
                f"  • Exit node: {GREEN}không dùng{RESET} "
                f"(Internet đi thẳng qua card mạng) {DIM}[15]{RESET}"
            )
    for host, state in proxy_hosts.items():
        print(f"  • Proxy host {addr(host)}: {state} {DIM}[12][15]{RESET}")

    # Colour against the active profile: going the way it wants is green,
    # anything else (direct while a proxy is active, or the reverse) is yellow.
    active_p = next((p for p in profiles if p["name"] == active), None)
    want_hp = (
        proxy_host_port(active_p["https_proxy"] or active_p["http_proxy"])
        if active_p
        else None
    )
    expected = f"qua proxy {active}" if want_hp else "đi thẳng (direct)"
    print(f"\n{BOLD}📊 Mỗi công cụ đang đi mạng qua đâu:{RESET}")
    if active:
        print(
            f"  {DIM}Profile '{active}' đang active, mong đợi {expected}: "
            f"🟢 đúng, 🟡 lệch, ⚪ không xác định.{RESET}"
        )
    else:
        print(
            f"  {DIM}Không khớp profile nào: chỉ liệt kê, không đánh giá đúng/lệch.{RESET}"
        )
    if env_proxy and env["NO_PROXY"]:
        print(f"  {DIM}NO_PROXY (đi thẳng): {env['NO_PROXY']}{RESET}")

    def matches(route: str) -> bool | None:
        if not active or not route.startswith(("proxy", "direct")):
            return None
        if route.startswith("direct"):
            return want_hp is None
        if want_hp is None:
            return False
        hp = proxy_host_port(route.split()[1])
        return hp == want_hp

    # Known proxies are shown by profile name; an unknown one by its full URL in orange.
    known = {
        proxy_host_port(p["https_proxy"] or p["http_proxy"]): p["name"]
        for p in profiles
        if p["http_proxy"] or p["https_proxy"]
    }

    def label(route: str, color: str) -> str:
        if not route.startswith("proxy"):
            return f"{color}{route}{RESET}"
        _, url, *rest = route.split(" ", 2)
        note = rest[0].replace("(trừ NO_PROXY)", "").strip() if rest else ""
        note = f" {note}" if note else ""
        name = known.get(proxy_host_port(url))
        if name:
            return f"{color}{name}{note}{RESET}"
        return f"{ORANGE}{url}{RESET}{color}{note}{RESET}"

    for title, rows in groups:
        print(f"\n  {BOLD}{CYAN}{title}{RESET}")
        for tool, route, ref in rows:
            ok = matches(route)
            icon = (
                "🔀 "
                if route.startswith("proxy")
                else "➜ "
                if route.startswith("direct")
                else ""
            )
            if ok is True:
                badge = f"{GREEN}🟢 {icon}{RESET}{label(route, GREEN)}"
            elif ok is False:
                badge = f"{YELLOW}🟡 {icon}{RESET}{label(route, YELLOW)}"
            else:
                badge = f"{DIM}⚪ {icon}{RESET}{label(route, DIM)}"
            print(f"    • {tool}: {badge} {DIM}{ref}{RESET}")

    findings: list[str] = []
    if exit_node:
        findings.append(
            f"Đang dùng Tailscale exit node {exit_node} [15]: mọi kết nối 'direct' ở trên "
            "thực ra đều ra Internet qua máy đó. Tắt: tailscale set --exit-node="
        )
        if "OFFLINE" in exit_node:
            findings.append(
                f"{BOLD_RED}Exit node đang OFFLINE [15]{RESET}: máy sẽ mất Internet. "
                "Tắt ngay: tailscale set --exit-node="
            )
    for host, state in proxy_hosts.items():
        if "OFFLINE" in state or "không thấy" in state:
            findings.append(
                f"Proxy host {host} không truy cập được qua Tailscale [15]: "
                "profile dùng proxy này sẽ mất mạng."
            )
    if (
        ts_json
        and ts_json.get("BackendState") != "Running"
        and any(h.startswith("100.") for h in proxy_hosts)
    ):
        findings.append(
            "Tailscale không ở trạng thái Running [15] trong khi proxy nằm trên Tailscale."
        )
    if any(session[k] != env[k] for k in ENV_KEYS):
        findings.append(
            "Session env khác User env [1][2]: shell này mở trước lần đổi gần nhất. "
            "Mở terminal mới (Culur AI, VS Code: mở lại app)."
        )
    if env_proxy and not ssh_text and any(p["ssh_proxy_hosts"] for p in profiles):
        findings.append(
            "Env đang đi proxy nhưng SSH thì không [1][3]: chạy lại px set <profile>."
        )
    if blob and not blob["flags"] & 0x02 and blob["server"]:
        findings.append(
            "Proxy hệ thống TẮT nhưng blob còn giữ địa chỉ [7]: "
            "Windows cố ý giữ để lần sau bật lại, vô hại."
        )
    if real["enabled"]:
        findings.append(
            f"Proxy hệ thống đang BẬT ({real['server']}) [6]. px không quản lý phần này."
        )
    for line in reach:
        findings.append(f"Không kết nối được: {line} [12].")

    diff, stale = classify_msix_diff(real, pkg)
    if diff:
        findings.append(
            f"{BOLD_RED}Hive MSIX của Claude Desktop đang che {', '.join(diff)} [6][8]{RESET}: "
            "Settings, inetcpl hay reboot không sửa được."
        )
    elif stale:
        findings.append(
            f"HKCU còn sót {', '.join(stale)} dù proxy tắt [6]; "
            "Claude Desktop không thấy chúng [8]."
        )

    print(f"\n{BOLD}🔎 Phát hiện:{RESET}")
    if not findings:
        print(f"  {BOLD_GREEN}🎉 Không có vấn đề.{RESET}")
    for f in findings:
        print(f"  {YELLOW}🔸 {RESET}{f}")

    print_profile_states(profiles, env, ssh_text, channels, sites, software)

    if not diff:
        return 0
    if not fix:
        print(
            f"\nSửa: đóng hẳn Claude Desktop, rồi tự chạy {BOLD}px doctor --fix-msix{RESET}."
        )
        return 1

    guard_agent("px doctor --fix-msix")
    if running:
        raise ProxyError(
            "Claude Desktop đang chạy. Thoát hẳn app (cả khay hệ thống) rồi chạy lại."
        )
    if not confirm(f"Xóa {', '.join(diff)} trong hive riêng của {family}?"):
        print("Đã hủy.")
        return 1
    tmp_backup = Path(tempfile.gettempdir()) / f"px-msix-{os.getpid()}.json"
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
    print(f"{DIM}Mở lại Claude Desktop rồi chạy 'px doctor' để kiểm tra.{RESET}")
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
    which px never writes, so the proxy goes in as a command-line flag.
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
            f"  {DIM}(Chưa có profile. Chạy 'px init' hoặc sửa {PROXIES_FILE}.){RESET}"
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
        for note in system_proxy_notes():
            warn(note)
    print(f"\n{BOLD}SSH{RESET} ({ssh.managed}):")
    if not ssh.has_include():
        print(
            f"  {DIM}(chưa có '{SSH_INCLUDE}' trong {ssh.config}, xem 'px ssh-setup'){RESET}"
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
        raise ProxyError("Cần tên profile: px env bash <name>.")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(newline="\n")  # bash eval must not see \r
    print("\n".join(env_lines(values, shell)))


def cmd_env_refresh() -> int:
    """Load the active User env proxy into the calling pwsh/cmd session."""
    if not IS_WINDOWS:
        raise ProxyError('Dùng: eval "$(px env bash <profile>)".')
    values = EnvTarget().read()
    if not write_session_file(values):
        print(
            'Shell này không nhận env từ px. Git Bash: eval "$(px env bash)".',
            file=sys.stderr,
        )
        return 1
    proxy = values.get("HTTPS_PROXY") or values.get("HTTP_PROXY")
    print(f"{GREEN}✔ Đã nạp env proxy vào terminal: {fmt(proxy)}{RESET}")
    return 0


def cmd_env_doctor() -> int:
    """Compare this terminal's proxy env with User env and test the proxy it uses."""
    user = EnvTarget().read() if IS_WINDOWS else {}
    session = {k: os.environ.get(k, "") for k in ENV_KEYS}
    stale = False
    for key in ENV_KEYS:
        line = f"  {key:<12} {fmt(session[key])}"
        if IS_WINDOWS and session[key] != user[key]:
            stale = True
            line += f"  {BOLD_RED}≠ User: {fmt(user[key])}{RESET}"
        print(line)
    if stale:
        warn("Terminal đang dùng env cũ. Chạy: px env")
    url = session["HTTPS_PROXY"] or session["HTTP_PROXY"]
    if url:
        status, detail = test_proxy(url)
        ok = status == "alive"
    else:
        ok, detail = test_direct()
    print(f"{GREEN if ok else BOLD_RED}{'✔' if ok else '✘'} {detail}{RESET}")
    return 0 if ok and not stale else 1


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
    guard_agent(f"px set {name}")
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
    print(f"{DIM}  Snapshot: {snapshot} (hoàn tác: px undo){RESET}")
    print()
    if session_updated:
        print(f"{DIM}Session shell hiện tại đã được cập nhật.{RESET}")
    else:
        print(
            f'{DIM}Session hiện tại chưa đổi. Git Bash: eval "$(px env bash)".{RESET}'
        )
    print(
        f"{DIM}App/terminal đang chạy (VS Code, MCP server...) phải đóng hẳn và mở lại. "
        f"Claude Desktop: px restart.{RESET}"
    )
    return 0


EXTRA_ENV_KEYS = ("ALL_PROXY",)
MACHINE_ENV_PATH = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
NPMRC = Path.home() / ".npmrc"
NPM_PROXY_KEYS = ("proxy", "https-proxy")


def read_reg_env(root: Any, path: str, keys: tuple[str, ...]) -> dict[str, str]:
    found: dict[str, str] = {}
    with contextlib.suppress(OSError), winreg.OpenKey(root, path) as key:
        for k in keys:
            with contextlib.suppress(FileNotFoundError):
                v = str(winreg.QueryValueEx(key, k)[0])
                if v:
                    found[k] = v
    return found


def git_proxy_config() -> dict[str, str]:
    found: dict[str, str] = {}
    for k in ("http.proxy", "https.proxy"):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            v = subprocess.run(
                ["git", "config", "--global", "--get", k],
                check=False,
                capture_output=True,
                text=True,
            ).stdout.strip()
            if v:
                found[k] = v
    return found


def npm_proxy_lines(text: str) -> list[str]:
    return [
        ln
        for ln in text.splitlines()
        if ln.split("=", 1)[0].strip().lower() in NPM_PROXY_KEYS
    ]


def cmd_clean(force: bool) -> int:
    """Remove every proxy setting px knows about and go back to 'none'."""
    _require_windows()
    guard_agent("px clean")
    env = EnvTarget()
    ssh = SshTarget()
    user = {k: v for k, v in env.read().items() if v}
    extra = read_reg_env(winreg.HKEY_CURRENT_USER, ENV_REG_PATH, EXTRA_ENV_KEYS)
    ssh_now = ssh.read()
    git = git_proxy_config()
    npmrc = NPMRC.read_text(encoding="utf-8") if NPMRC.exists() else ""
    npm = npm_proxy_lines(npmrc)

    todo: list[str] = []
    todo += [f"User env {k}={v}" for k, v in {**user, **extra}.items()]
    if ssh_now:
        todo.append(f"SSH proxy trong {ssh.managed}")
    if OLD_SSH_MANAGED.exists():
        todo.append(f"File cũ {OLD_SSH_MANAGED}")
    todo += [f"git --global {k}={v}" for k, v in git.items()]
    todo += [f"{NPMRC}: {ln.strip()}" for ln in npm]

    # Things px must not or cannot change: report only.
    machine = read_reg_env(
        winreg.HKEY_LOCAL_MACHINE, MACHINE_ENV_PATH, ENV_KEYS + EXTRA_ENV_KEYS
    )
    notes = [
        f"Machine env {k}={v} (cần admin: sửa trong System Properties)"
        for k, v in machine.items()
    ]
    notes += system_proxy_notes()

    if not todo:
        print(f"{GREEN}✔ Không còn proxy nào do px quản lý.{RESET}")
    else:
        print("Sẽ gỡ:")
        for item in todo:
            print(f"  - {item}")
        if not force and not confirm("Tiếp tục?"):
            print("Đã hủy.")
            return 1
        with state_lock():
            snapshot = save_snapshot(
                {"profile": "clean", "env": env.read(), "ssh": ssh_now}
            )
            transact([(env, profile_env(builtin_none())), (ssh, None)])
            if extra:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER, ENV_REG_PATH, 0, winreg.KEY_SET_VALUE
                ) as key:
                    for k in extra:
                        with contextlib.suppress(FileNotFoundError):
                            winreg.DeleteValue(key, k)
                broadcast_env_change()
            if OLD_SSH_MANAGED.exists():
                OLD_SSH_MANAGED.unlink()
            for k in git:
                subprocess.run(
                    ["git", "config", "--global", "--unset-all", k], check=False
                )
            if npm:
                kept = [
                    ln
                    for ln in npmrc.splitlines(keepends=True)
                    if ln.strip() not in {n.strip() for n in npm}
                ]
                atomic_write(NPMRC, "".join(kept))
        write_session_file(profile_env(builtin_none()))
        print(f"{BOLD_GREEN}✔ Đã dọn sạch, profile hiện tại: none.{RESET}")
        print(
            f"{DIM}  Snapshot env/SSH: {snapshot} (px undo). git/npm đã gỡ: xem danh sách trên.{RESET}"
        )
    for note in notes:
        warn(note)
    print(
        f"{DIM}Claude Desktop: kiểm tra bằng 'px doctor'. App đang chạy cần mở lại.{RESET}"
    )
    return 0


def cmd_undo() -> int:
    _require_windows()
    guard_agent("px undo")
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
    guard_agent("px restart")
    profiles = load_profiles()
    active = match_active(profiles, EnvTarget().read(), SshTarget().read())
    if active is None:
        raise ProxyError(
            "Trạng thái hiện tại không khớp profile nào. Chạy 'px set <profile>' trước."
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
    """One-time: add the Include line and migrate change-proxy's old setup."""
    guard_agent("px ssh-setup")
    ssh = SshTarget()
    raw = ssh.config.read_bytes() if ssh.config.exists() else b""
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    eol = "\r\n" if "\r\n" in text else "\n"
    rest, legacy = split_legacy_block(text)
    old_include = has_line(rest, OLD_SSH_INCLUDE)
    old_file = OLD_SSH_MANAGED.exists()
    if ssh.has_include() and legacy is None and not old_include and not old_file:
        print(f"{GREEN}✔ {ssh.config} đã có '{SSH_INCLUDE}'.{RESET}")
        return 0
    rest = drop_lines(rest, OLD_SSH_INCLUDE)
    if not has_line(rest, SSH_INCLUDE):
        rest = f"{SSH_INCLUDE}{eol}{eol}{rest}"
    print(f"Sẽ sửa {ssh.config}:")
    if legacy is not None:
        print("  - gỡ khối inline của bản cũ")
    if old_include:
        print(f"  - gỡ '{OLD_SSH_INCLUDE}'")
    print(f"  - thêm '{SSH_INCLUDE}' ở đầu file")
    if old_file:
        print(f"  - chuyển {OLD_SSH_MANAGED.name} thành {ssh.managed.name}")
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
        if old_file:
            content = OLD_SSH_MANAGED.read_text(encoding="utf-8")
            atomic_write(
                ssh.managed, content.replace("Managed by change-proxy", "Managed by px")
            )
            OLD_SSH_MANAGED.unlink()
    print(f"{BOLD_GREEN}✔ Xong.{RESET} Áp dụng lại profile để ghi {ssh.managed}.")
    return 0


PROFILES_TEMPLATE = """[
  {
    "name": "office",
    "http_proxy": "http://10.0.0.1:3128",
    "https_proxy": "http://10.0.0.1:3128",
    "no_proxy": ["localhost", "127.0.0.1", "::1"],
    "ssh_proxy_hosts": []
  }
]
"""


def editor_command() -> list[str]:
    """$VISUAL, then $EDITOR, then git's core.editor, then notepad / vi."""
    for var in ("VISUAL", "EDITOR"):
        if os.environ.get(var, "").strip():
            return shlex.split(os.environ[var], posix=not IS_WINDOWS)
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        git = subprocess.run(
            ["git", "config", "core.editor"],
            check=False,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if git:
            return shlex.split(git, posix=not IS_WINDOWS)
    return ["notepad.exe"] if IS_WINDOWS else ["vi"]


def cmd_edit() -> int:
    """Open configs/proxies.json in the editor, then validate it."""
    guard_agent("px edit")  # would block the agent waiting for the editor
    if not PROXIES_FILE.exists():
        atomic_write(PROXIES_FILE, PROFILES_TEMPLATE)
        print(f"{DIM}Đã tạo {PROXIES_FILE} từ mẫu.{RESET}")
    cmd = [*editor_command(), str(PROXIES_FILE)]
    exe = shutil.which(cmd[0]) or cmd[0]  # resolves code.cmd etc. on Windows
    try:
        rc = subprocess.run([exe, *cmd[1:]], check=False).returncode
    except OSError as exc:
        raise ProxyError(
            f"Không mở được editor '{cmd[0]}': {exc}. Đặt $EDITOR."
        ) from exc
    if rc != 0:
        warn(f"Editor thoát với mã {rc}.")
    profiles = load_profiles()  # raises on invalid JSON
    for p in profiles:
        validate_profile(p)
    names = ", ".join(p["name"] for p in profiles) or "(trống)"
    print(f"{GREEN}✔ Config hợp lệ: {names}.{RESET}")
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
        prog="px",
        description="Chuyển profile proxy (User env + SSH) từ configs/proxies.json. "
        "Không ghi Windows system proxy.",
        epilog='Ví dụ: px set home | px set none | px clean | px undo | px doctor | eval "$(px env bash)"',
    )
    parser.add_argument(
        "args",
        nargs="*",
        help="set <profile> | env | env doctor | env <pwsh|cmd|bash> [profile] | undo | doctor | restart | ssh-setup | init | edit | clean",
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
        elif cmd == "set":
            if len(ns.args) != 2:
                parser.error("Cú pháp: px set <profile>")
            sys.exit(cmd_apply(ns.args[1], ns.force))
        elif ns.args == ["env", "doctor"]:
            sys.exit(cmd_env_doctor())
        elif cmd == "env" and len(ns.args) == 1:
            sys.exit(cmd_env_refresh())
        elif cmd == "env":
            if len(ns.args) not in (2, 3):
                parser.error("Cú pháp: px env <pwsh|cmd|bash> [profile]")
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
                "edit": cmd_edit,
                "clean": lambda: cmd_clean(ns.force),
            }
            sys.exit(handlers[cmd]())
        elif not ns.args:
            cmd_list()
            print(
                f"\n{DIM}Dùng: px set <profile> | -c | -t [profile] | undo | doctor | restart | edit | clean | env <shell>{RESET}"
            )
        else:
            parser.error(f"Không có lệnh '{cmd}'. Áp dụng profile: px set {cmd}")
    except ProxyError as exc:
        print(f"{BOLD_RED}✖ {exc}{RESET}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nĐã hủy.")
        sys.exit(130)


if __name__ == "__main__":
    main()
