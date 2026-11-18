#!/usr/bin/env python3
"""
change-proxy: Switch HTTP proxy profiles stored in configs/proxies.json.
Writes HTTP_PROXY / HTTPS_PROXY / NO_PROXY to the Windows User scope, optionally
syncs the Windows system proxy (WinINET), and refreshes the calling shell
session through the bin/ wrappers.
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import os
import shutil
import socket
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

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
RESERVED_NAMES = {NONE_PROFILE, "env"}
ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
TEST_TIMEOUT = 2.0

ENV_REG_PATH = r"Environment"
INET_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"

# Wrappers set these so the script can hand session updates back to the shell.
SESSION_FILE_VAR = "CHANGE_PROXY_SESSION_FILE"
SESSION_SHELL_VAR = "CHANGE_PROXY_SESSION_SHELL"

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[90m"
CYAN = "\033[36m"
GREEN = "\033[32m"
BOLD_GREEN = "\033[1;32m"
YELLOW = "\033[33m"
BOLD_RED = "\033[1;31m"


class ProxyError(Exception):
    pass


def warn(msg: str) -> None:
    print(f"{YELLOW}⚠ {msg}{RESET}", file=sys.stderr)


# --------------------------------------------------------------------------- #
# Profiles
# --------------------------------------------------------------------------- #
def normalize_profile(item: dict[str, Any]) -> dict[str, Any]:
    http = str(item.get("http_proxy") or "").strip()
    https = str(item.get("https_proxy") or "").strip() or http
    raw_no_proxy = item.get("no_proxy") or []
    if isinstance(raw_no_proxy, str):
        raw_no_proxy = raw_no_proxy.split(",")
    no_proxy = [str(x).strip() for x in raw_no_proxy if str(x).strip()]
    return {
        "name": str(item.get("name", "")).strip(),
        "http_proxy": http,
        "https_proxy": https,
        "no_proxy": no_proxy,
        "system_proxy": bool(item.get("system_proxy", False)),
        "system_override": str(item.get("system_override") or "").strip(),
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
        with open(PROXIES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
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
        seen.add(p["name"])
        profiles.append(p)
    return profiles


def save_profiles(profiles: list[dict[str, Any]]) -> None:
    """Save profiles atomically to configs/proxies.json."""
    CONFIGS_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for p in profiles:
        entry: dict[str, Any] = {
            "name": p["name"],
            "http_proxy": p["http_proxy"],
            "https_proxy": p["https_proxy"],
            "no_proxy": p["no_proxy"],
            "system_proxy": p["system_proxy"],
        }
        for key in ("system_override", "ssh_proxy_hosts", "ssh_proxy_command"):
            if p.get(key):
                entry[key] = p[key]
        out.append(entry)
    tmp_file = PROXIES_FILE.with_suffix(".tmp")
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.write("\n")
    tmp_file.replace(PROXIES_FILE)


def init_profiles_if_missing() -> list[dict[str, Any]]:
    """First run: import the current User proxy state as profile 'default'."""
    if PROXIES_FILE.exists():
        return load_profiles()
    state = read_user_env()
    if not (state["HTTP_PROXY"] or state["HTTPS_PROXY"]):
        return []
    inet = read_system_proxy()
    host_port = proxy_host_port(state["HTTP_PROXY"] or state["HTTPS_PROXY"])
    system = bool(
        inet["enabled"]
        and host_port
        and inet["server"] == f"{host_port[0]}:{host_port[1]}"
    )
    profile = normalize_profile(
        {
            "name": "default",
            "http_proxy": state["HTTP_PROXY"],
            "https_proxy": state["HTTPS_PROXY"],
            "no_proxy": state["NO_PROXY"],
            "system_proxy": system,
        }
    )
    save_profiles([profile])
    print(
        f"{DIM}Đã tạo {PROXIES_FILE} từ cấu hình hiện tại (profile 'default').{RESET}"
    )
    return [profile]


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
    return {
        "HTTP_PROXY": profile["http_proxy"],
        "HTTPS_PROXY": profile["https_proxy"],
        "NO_PROXY": ",".join(profile["no_proxy"]) if profile["http_proxy"] else "",
    }


def match_active(profiles: list[dict[str, Any]], state: dict[str, str]) -> str | None:
    """Return the profile name whose env values equal the given state."""
    if not any(state.values()):
        return NONE_PROFILE
    for p in profiles:
        if profile_env(p) == state:
            return p["name"]
    return None


# --------------------------------------------------------------------------- #
# Proxy URL helpers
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
        if value and not proxy_host_port(value):
            raise ProxyError(
                f"Profile '{profile['name']}': {key} không hợp lệ: {value}"
            )


def test_proxy(url: str) -> tuple[bool, str]:
    """TCP connect to the proxy host:port. Returns (alive, detail)."""
    hp = proxy_host_port(url)
    if not hp:
        return False, "không có proxy"
    start = time.perf_counter()
    try:
        with socket.create_connection(hp, timeout=TEST_TIMEOUT):
            ms = (time.perf_counter() - start) * 1000
            return True, f"{hp[0]}:{hp[1]} alive ({ms:.0f} ms)"
    except OSError as exc:
        return False, f"{hp[0]}:{hp[1]} dead ({exc.__class__.__name__})"


def no_proxy_to_override(no_proxy: list[str]) -> str:
    """Convert NO_PROXY entries to the WinINET ProxyOverride syntax."""
    out: list[str] = []
    has_local = False
    for entry in no_proxy:
        e = entry.strip()
        if not e:
            continue
        if e.lower() in LOCAL_HOSTS:
            has_local = True
            continue
        if e == "*":
            out.append("*")
            continue
        if "/" in e:
            try:
                net = ipaddress.ip_network(e, strict=False)
            except ValueError:
                warn(f"ProxyOverride: bỏ qua '{e}' (CIDR không hợp lệ).")
                continue
            if net.version != 4 or net.prefixlen not in (8, 16, 24, 32):
                warn(
                    f"ProxyOverride: bỏ qua '{e}' (chỉ hỗ trợ IPv4 /8, /16, /24, /32)."
                )
                continue
            octets = str(net.network_address).split(".")[: net.prefixlen // 8]
            out.append(".".join(octets) + (".*" if net.prefixlen < 32 else ""))
            continue
        with contextlib.suppress(ValueError):
            ipaddress.ip_address(e)
            out.append(e)
            continue
        if e.startswith("*."):
            out.append(e)
        elif e.startswith("."):
            out.append(f"*{e}")
        else:
            out.extend([e, f"*.{e}"])
    if has_local:
        out.append("<local>")
    return ";".join(dict.fromkeys(out))


# --------------------------------------------------------------------------- #
# Windows registry: User env + WinINET
# --------------------------------------------------------------------------- #
def _require_windows() -> None:
    if not IS_WINDOWS:
        raise ProxyError(
            "Ghi cấu hình persistent chỉ hỗ trợ Windows. Dùng: change-proxy env bash <name>."
        )


def read_user_env() -> dict[str, str]:
    if not IS_WINDOWS:
        return {k: os.environ.get(k, "") for k in ENV_KEYS}
    state = {k: "" for k in ENV_KEYS}
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ENV_REG_PATH) as key:
        for k in ENV_KEYS:
            with contextlib.suppress(FileNotFoundError):
                state[k] = str(winreg.QueryValueEx(key, k)[0])
    return state


def write_user_env(values: dict[str, str]) -> None:
    _require_windows()
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, ENV_REG_PATH, 0, winreg.KEY_SET_VALUE
    ) as key:
        for k, v in values.items():
            if v:
                winreg.SetValueEx(key, k, 0, winreg.REG_SZ, v)
            else:
                with contextlib.suppress(FileNotFoundError):
                    winreg.DeleteValue(key, k)
    # Tell Explorer (and apps started from it later) that the environment changed.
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
    result = ctypes.c_size_t(0)
    send(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, ctypes.byref(result))


def read_system_proxy() -> dict[str, Any]:
    info: dict[str, Any] = {"enabled": False, "server": "", "override": ""}
    if not IS_WINDOWS:
        return info
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INET_REG_PATH) as key:
        for name, field in (
            ("ProxyEnable", "enabled"),
            ("ProxyServer", "server"),
            ("ProxyOverride", "override"),
        ):
            with contextlib.suppress(FileNotFoundError):
                info[field] = winreg.QueryValueEx(key, name)[0]
    info["enabled"] = bool(info["enabled"])
    return info


def write_system_proxy(
    enabled: bool, server: str | None = None, override: str | None = None
) -> None:
    _require_windows()
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, INET_REG_PATH, 0, winreg.KEY_SET_VALUE
    ) as key:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 1 if enabled else 0)
        if server is not None:
            winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, server)
        if override is not None:
            winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, override)
    # INTERNET_OPTION_SETTINGS_CHANGED (39) + INTERNET_OPTION_REFRESH (37)
    inet_set = ctypes.windll.wininet.InternetSetOptionW
    inet_set.argtypes = [
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    inet_set(None, 39, None, 0)
    inet_set(None, 37, None, 0)


# --------------------------------------------------------------------------- #
# Shell output
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# ~/.ssh/config managed block
# --------------------------------------------------------------------------- #
SSH_CONFIG = Path.home() / ".ssh" / "config"
SSH_BACKUP = SSH_CONFIG.with_name("config.bak-change-proxy")
SSH_BEGIN = "# >>> change-proxy (managed, do not edit) >>>"
SSH_END = "# <<< change-proxy <<<"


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


def ssh_proxy_command(profile: dict[str, Any]) -> str:
    if profile["ssh_proxy_command"]:
        return profile["ssh_proxy_command"]
    hp = proxy_host_port(profile["http_proxy"] or profile["https_proxy"])
    if not hp:
        raise ProxyError(
            f"Profile '{profile['name']}': cần http_proxy để tạo ProxyCommand cho SSH."
        )
    return f'"{find_connect()}" -H {hp[0]}:{hp[1]} %h %p'


def _split_ssh_config(text: str) -> tuple[str, str | None]:
    """Return (text without managed block, managed block body or None)."""
    lines = text.splitlines(keepends=True)
    try:
        start = next(i for i, ln in enumerate(lines) if ln.strip() == SSH_BEGIN)
        end = next(
            i for i in range(start + 1, len(lines)) if lines[i].strip() == SSH_END
        )
    except StopIteration:
        return text, None
    body = "".join(lines[start + 1 : end])
    rest = lines[:start] + lines[end + 1 :]
    # Drop the blank separator line we add after the block.
    if start < len(rest) and not rest[start].strip():
        del rest[start]
    return "".join(rest), body


def read_ssh_block() -> str | None:
    if not SSH_CONFIG.exists():
        return None
    return _split_ssh_config(SSH_CONFIG.read_text(encoding="utf-8-sig"))[1]


def write_ssh_block(hosts: list[str], command: str | None) -> str:
    """Insert/replace (command set) or remove (command None) the managed block.

    Writes in place (no rename) so the file keeps its ACL; Windows OpenSSH
    refuses a config whose permissions were loosened.
    """
    raw = SSH_CONFIG.read_bytes() if SSH_CONFIG.exists() else b""
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    eol = "\r\n" if "\r\n" in text else "\n"
    rest, old = _split_ssh_config(text)

    if command is None:
        if old is None:
            return "không đổi"
        new_text = rest
        note = "đã gỡ khối proxy"
    else:
        block = [
            SSH_BEGIN,
            f"Match host {','.join(hosts)}",
            f"    ProxyCommand {command}",
            SSH_END,
            "",
        ]
        new_text = eol.join(block) + eol + rest
        note = f"proxy cho {', '.join(hosts)}"
        if new_text == text:
            return f"{note} (không đổi)"

    SSH_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    if raw:
        SSH_BACKUP.write_bytes(raw)
    with open(SSH_CONFIG, "wb") as f:
        f.write((b"\xef\xbb\xbf" if bom else b"") + new_text.encode("utf-8"))
    return note


def sync_ssh(profile: dict[str, Any], profiles: list[dict[str, Any]]) -> str:
    if profile["name"] != NONE_PROFILE and profile["ssh_proxy_hosts"]:
        if not (profile["http_proxy"] or profile["ssh_proxy_command"]):
            return write_ssh_block([], None)
        return write_ssh_block(profile["ssh_proxy_hosts"], ssh_proxy_command(profile))
    # Profile without SSH hosts (or 'none'): remove our block if any profile manages SSH.
    if any(p["ssh_proxy_hosts"] for p in profiles) or read_ssh_block() is not None:
        return write_ssh_block([], None)
    return "không đổi"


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
            else:
                if v:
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
# Commands
# --------------------------------------------------------------------------- #
def cmd_list() -> None:
    profiles = init_profiles_if_missing()
    active = match_active(profiles, read_user_env())
    print(f"Proxy profiles ({PROXIES_FILE}):")
    for i, p in enumerate(profiles + [builtin_none()], 1):
        badge = f" {BOLD_GREEN}✔ [active]{RESET}" if p["name"] == active else ""
        target = p["http_proxy"] or f"{DIM}direct{RESET}"
        sys_flag = f" {DIM}[system]{RESET}" if p["system_proxy"] else ""
        print(f"  {i:2d}. {BOLD}{p['name']}{RESET} → {target}{sys_flag}{badge}")
    if not profiles:
        print(f"  {DIM}(Chưa có profile. Thêm entry vào {PROXIES_FILE}.){RESET}")


def cmd_current() -> None:
    profiles = init_profiles_if_missing()
    user = read_user_env()
    session = {k: os.environ.get(k, "") for k in ENV_KEYS}
    active = match_active(profiles, user)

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
        print(f"\n{BOLD}Windows system proxy{RESET} (WinINET):")
        print(f"  ProxyEnable  = {inet['enabled']}")
        print(f"  ProxyServer  = {fmt(inet['server'])}")
        print(f"  ProxyOverride= {fmt(inet['override'])}")
    block = read_ssh_block()
    print(f"\n{BOLD}SSH config{RESET} ({SSH_CONFIG}):")
    if block is None:
        print(f"  {DIM}(không có khối change-proxy){RESET}")
    else:
        for ln in block.splitlines():
            print(f"  {ln}")
    url = user["HTTPS_PROXY"] or user["HTTP_PROXY"]
    if url:
        alive, detail = test_proxy(url)
        color = GREEN if alive else BOLD_RED
        print(f"\n{BOLD}Liveness:{RESET} {color}{detail}{RESET}")


def cmd_test(name: str) -> int:
    profiles = init_profiles_if_missing()
    if name:
        p = find_profile(profiles, name)
        url = p["https_proxy"] or p["http_proxy"]
        label = p["name"]
    else:
        user = read_user_env()
        url = user["HTTPS_PROXY"] or user["HTTP_PROXY"]
        label = "User env"
    if not url:
        print(f"{label}: direct (không có proxy để test).")
        return 0
    alive, detail = test_proxy(url)
    color = GREEN if alive else BOLD_RED
    print(f"{label}: {color}{detail}{RESET}")
    return 0 if alive else 1


def cmd_env(shell: str, name: str) -> None:
    if shell not in ("pwsh", "cmd", "bash"):
        raise ProxyError("Shell phải là một trong: pwsh, cmd, bash.")
    if name:
        values = profile_env(find_profile(load_profiles(), name))
    elif IS_WINDOWS:
        values = read_user_env()
    else:
        raise ProxyError("Cần tên profile: change-proxy env bash <name>.")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(newline="\n")  # bash eval must not see \r
    print("\n".join(env_lines(values, shell)))


def cmd_apply(name: str, force: bool) -> int:
    _require_windows()
    profiles = init_profiles_if_missing()
    profile = find_profile(profiles, name)
    validate_profile(profile)
    values = profile_env(profile)

    url = profile["https_proxy"] or profile["http_proxy"]
    if url:
        alive, detail = test_proxy(url)
        if alive:
            print(f"{GREEN}✔ Proxy {detail}{RESET}")
        else:
            warn(f"Proxy {detail}. Áp dụng profile này sẽ làm mất kết nối ra ngoài.")
            if not force:
                if not sys.stdin.isatty():
                    print(
                        "Dừng. Thêm --force để áp dụng dù proxy không phản hồi.",
                        file=sys.stderr,
                    )
                    return 1
                if input("Vẫn áp dụng? [y/N]: ").strip().lower() not in ("y", "yes"):
                    print("Đã hủy.")
                    return 1

    write_user_env(values)

    sys_note = "không đổi"
    if profile["name"] == NONE_PROFILE:
        if any(p["system_proxy"] for p in profiles):
            write_system_proxy(False)
            sys_note = "tắt (ProxyEnable=0)"
    elif profile["system_proxy"]:
        hp = proxy_host_port(profile["http_proxy"])
        if hp:
            override = profile["system_override"] or no_proxy_to_override(
                profile["no_proxy"]
            )
            write_system_proxy(True, f"{hp[0]}:{hp[1]}", override)
            sys_note = f"bật {hp[0]}:{hp[1]} (override: {override or '<rỗng>'})"
        else:
            write_system_proxy(False)
            sys_note = "tắt (ProxyEnable=0)"

    ssh_note = sync_ssh(profile, profiles)
    session_updated = write_session_file(values)

    print(f"{BOLD_GREEN}✔ Đã chuyển sang profile '{profile['name']}'.{RESET}")
    for k in ENV_KEYS:
        print(f"  {k:<12}= {fmt(values[k])}")
    print(f"  {'System proxy':<12}: {sys_note}")
    print(f"  {'SSH config':<12}: {ssh_note}")
    print()
    if session_updated:
        print(f"{DIM}Session shell hiện tại đã được cập nhật.{RESET}")
    else:
        print(
            f'{DIM}Session hiện tại chưa đổi. Git Bash: eval "$(change-proxy env bash)".{RESET}'
        )
    print(
        f"{DIM}App/terminal đang chạy (VS Code, Claude desktop, MCP server...) phải đóng hẳn và mở lại mới nhận proxy mới.{RESET}"
    )
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="change-proxy",
        description="Chuyển profile proxy (HTTP_PROXY/HTTPS_PROXY/NO_PROXY + Windows system proxy) từ configs/proxies.json.",
        epilog='Ví dụ: change-proxy bsr | change-proxy none | change-proxy -c | eval "$(change-proxy env bash)"',
    )
    parser.add_argument(
        "args",
        nargs="*",
        help="<profile> để áp dụng, hoặc: env <pwsh|cmd|bash> [profile]",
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
        help="Kiểm tra proxy còn sống (TCP connect).",
    )
    parser.add_argument(
        "-f", "--force", action="store_true", help="Áp dụng dù proxy không phản hồi."
    )
    ns = parser.parse_args()

    try:
        if ns.list:
            cmd_list()
        elif ns.current:
            cmd_current()
        elif ns.test is not None:
            sys.exit(cmd_test(ns.test))
        elif ns.args and ns.args[0] == "env":
            if len(ns.args) not in (2, 3):
                parser.error("Cú pháp: change-proxy env <pwsh|cmd|bash> [profile]")
            cmd_env(ns.args[1], ns.args[2] if len(ns.args) == 3 else "")
        elif len(ns.args) == 1:
            sys.exit(cmd_apply(ns.args[0], ns.force))
        elif not ns.args:
            cmd_list()
            print(
                f"\n{DIM}Dùng: change-proxy <profile> | -c | -t [profile] | env <shell>{RESET}"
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
