"""Unit tests for src/proxy/px.py. No registry, network or ~/.ssh access.

Run: python -m unittest discover -s tests
"""

from __future__ import annotations

import importlib.util
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

SRC = Path(__file__).resolve().parent.parent / "src" / "proxy" / "px.py"
_spec = importlib.util.spec_from_file_location("px", SRC)
cp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cp)


def profile(**kw):
    return cp.normalize_profile({"name": "p", **kw})


class FakeTarget:
    def __init__(self, name, value, fail_on=None):
        self.name = name
        self.value = value
        self.fail_on = fail_on
        self.writes = []

    def read(self):
        return self.value

    def write(self, value):
        self.writes.append(value)
        if value == self.fail_on:
            self.value = "half-written"
            raise RuntimeError("boom")
        self.value = value
        return "ok"


def serve_once(response: bytes) -> int:
    """Start a one-shot TCP server that answers any request with `response`."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def run():
        conn, _ = srv.accept()
        with conn:
            conn.recv(4096)
            conn.sendall(response)
        srv.close()

    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1]


class TransactTest(unittest.TestCase):
    def test_all_steps_written(self):
        a, b = FakeTarget("a", 1), FakeTarget("b", 2)
        notes = cp.transact([(a, 10), (b, 20)])
        self.assertEqual((a.value, b.value), (10, 20))
        self.assertEqual(notes, [("a", "ok"), ("b", "ok")])

    def test_failure_rolls_back_in_reverse(self):
        a, b = FakeTarget("a", "a-old"), FakeTarget("b", "b-old", fail_on="b-new")
        with self.assertRaises(cp.ProxyError) as ctx:
            cp.transact([(a, "a-new"), (b, "b-new")])
        self.assertEqual((a.value, b.value), ("a-old", "b-old"))
        self.assertEqual(b.writes, ["b-new", "b-old"])
        self.assertIn("Đã rollback", str(ctx.exception))


class LivenessTest(unittest.TestCase):
    def test_connect_200_is_alive(self):
        port = serve_once(b"HTTP/1.1 200 Connection established\r\n\r\n")
        status, _ = cp.test_proxy(f"http://127.0.0.1:{port}", timeout=2)
        self.assertEqual(status, "alive")

    def test_connect_502_is_refused(self):
        port = serve_once(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
        status, detail = cp.test_proxy(f"http://127.0.0.1:{port}", timeout=2)
        self.assertEqual(status, "refused")
        self.assertIn("502", detail)

    def test_closed_port_is_dead(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        status, _ = cp.test_proxy(f"http://127.0.0.1:{port}", timeout=1)
        self.assertEqual(status, "dead")


class GuardTest(unittest.TestCase):
    def test_agent_shell_is_blocked(self):
        with (
            mock.patch.dict(os.environ, {"CLAUDECODE": "1"}),
            self.assertRaises(cp.ProxyError),
        ):
            cp.guard_agent("px x")

    def test_normal_shell_passes(self):
        env = {k: v for k, v in os.environ.items() if k not in cp.AGENT_VARS}
        with mock.patch.dict(os.environ, env, clear=True):
            cp.guard_agent("px x")


class ProfileTest(unittest.TestCase):
    def test_https_scheme_rejected(self):
        with self.assertRaises(cp.ProxyError):
            cp.validate_profile(profile(http_proxy="https://10.0.0.1:3128"))

    def test_none_clears_no_proxy(self):
        env = cp.profile_env(profile(no_proxy=["localhost"]))
        self.assertEqual(env, {"HTTP_PROXY": "", "HTTPS_PROXY": "", "NO_PROXY": ""})

    def test_match_active_needs_env_and_ssh(self):
        p = profile(
            http_proxy="http://10.0.0.1:3128",
            ssh_proxy_hosts=["github.com"],
            ssh_proxy_command="nc -X connect %h %p",
        )
        env = cp.profile_env(p)
        self.assertEqual(cp.match_active([p], env, cp.render_ssh(p)), "p")
        self.assertIsNone(cp.match_active([p], env, None))
        self.assertEqual(
            cp.match_active([p], cp.profile_env(cp.builtin_none()), None), "none"
        )


class EnvLinesTest(unittest.TestCase):
    def test_quoting(self):
        values = {"HTTP_PROXY": "http://u'x@h:1", "NO_PROXY": ""}
        self.assertEqual(
            cp.env_lines(values, "pwsh"),
            [
                "$env:HTTP_PROXY = 'http://u''x@h:1'",
                "Remove-Item Env:NO_PROXY -ErrorAction SilentlyContinue",
            ],
        )
        self.assertIn(
            "export http_proxy='http://u'\\''x@h:1'", cp.env_lines(values, "bash")
        )
        self.assertEqual(cp.env_lines({"A": "50%"}, "cmd"), ['set "A=50%%"'])


class SshTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.ssh = cp.SshTarget(root / "config", root / "config.d" / "px.conf")
        self.p = profile(
            http_proxy="http://10.0.0.1:3128",
            ssh_proxy_hosts=["github.com", "ssh.dev.azure.com"],
            ssh_proxy_command="nc -X connect %h %p",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_render(self):
        text = cp.render_ssh(self.p)
        self.assertIn("Match host github.com,ssh.dev.azure.com\n", text)
        self.assertIn("    ProxyCommand nc -X connect %h %p\n", text)
        self.assertEqual(cp.render_ssh(profile(ssh_proxy_hosts=["github.com"])), "")

    def test_preflight_requires_include(self):
        self.ssh.config.write_text("Host x\n", encoding="utf-8")
        with self.assertRaises(cp.ProxyError):
            self.ssh.preflight(cp.render_ssh(self.p))
        self.ssh.preflight("")  # removing needs no Include
        self.ssh.config.write_text(f"{cp.SSH_INCLUDE}\n\nHost x\n", encoding="utf-8")
        self.ssh.preflight(cp.render_ssh(self.p))

    def test_preflight_rejects_legacy_block(self):
        self.ssh.config.write_text(
            f"{cp.SSH_INCLUDE}\n{cp.LEGACY_BEGIN}\nMatch host a\n{cp.LEGACY_END}\n",
            encoding="utf-8",
        )
        with self.assertRaises(cp.ProxyError):
            self.ssh.preflight("")

    def test_write_and_remove(self):
        text = cp.render_ssh(self.p)
        self.assertEqual(self.ssh.write(text), "đã ghi proxy")
        self.assertEqual(self.ssh.read(), text)
        self.assertEqual(self.ssh.write(text), "không đổi")
        self.assertEqual(self.ssh.write(None), "đã xóa file proxy")
        self.assertIsNone(self.ssh.read())
        self.assertEqual(
            list(self.ssh.managed.parent.iterdir()), []
        )  # no temp leftovers


class OldIncludeTest(unittest.TestCase):
    def test_preflight_rejects_old_include(self):
        with tempfile.TemporaryDirectory() as tmp:
            ssh = cp.SshTarget(Path(tmp) / "config", Path(tmp) / "px.conf")
            ssh.config.write_text(f"{cp.OLD_SSH_INCLUDE}\n\nHost x\n", encoding="utf-8")
            with self.assertRaises(cp.ProxyError):
                ssh.preflight("")

    def test_drop_lines(self):
        text = f"{cp.OLD_SSH_INCLUDE}\n\n# GitHub\nHost x\n"
        self.assertEqual(cp.drop_lines(text, cp.OLD_SSH_INCLUDE), "# GitHub\nHost x\n")


class EditorTest(unittest.TestCase):
    def test_visual_wins_and_args_split(self):
        env = {"VISUAL": "code --wait", "EDITOR": "vim"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(cp.editor_command(), ["code", "--wait"])

    def test_editor_when_no_visual(self):
        env = {k: v for k, v in os.environ.items() if k != "VISUAL"}
        env["EDITOR"] = "nano"
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(cp.editor_command(), ["nano"])


class NpmProxyTest(unittest.TestCase):
    def test_finds_only_proxy_keys(self):
        text = "registry=https://r\nproxy=http://p:1\nhttps-proxy = http://p:1\nstrict-ssl=false\n"
        self.assertEqual(
            cp.npm_proxy_lines(text), ["proxy=http://p:1", "https-proxy = http://p:1"]
        )


class OverrideDiffTest(unittest.TestCase):
    def base(self, **kw):
        d = {"enabled": False, "server": "", "override": "", "pac": ""}
        d.update(kw)
        return d

    def test_override_without_server_is_ignored(self):
        real = self.base(override="<local>")
        self.assertEqual(cp.classify_msix_diff(real, self.base()), ([], []))

    def test_leftover_server_is_stale(self):
        real = self.base(server="10.0.0.1:3128", override="<local>")
        self.assertEqual(
            cp.classify_msix_diff(real, self.base()),
            ([], ["ProxyServer", "ProxyOverride"]),
        )

    def test_package_value_is_shadow(self):
        pkg = self.base(enabled=True, server="10.0.0.1:3128")
        shadow, _ = cp.classify_msix_diff(self.base(), pkg)
        self.assertEqual(shadow, ["ProxyEnable", "ProxyServer"])


class LegacyBlockTest(unittest.TestCase):
    def test_absent(self):
        self.assertEqual(cp.split_legacy_block("Host a\n"), ("Host a\n", None))

    def test_present(self):
        text = f"{cp.LEGACY_BEGIN}\nMatch host a\n{cp.LEGACY_END}\n\nHost b\n"
        rest, body = cp.split_legacy_block(text)
        self.assertEqual((rest, body), ("Host b\n", "Match host a\n"))

    def test_missing_end_is_error(self):
        with self.assertRaises(cp.ProxyError):
            cp.split_legacy_block(f"{cp.LEGACY_BEGIN}\nMatch host a\nHost b\n")


class SnapshotTest(unittest.TestCase):
    def test_rotation_keeps_latest(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(cp, "SNAPSHOT_DIR", Path(tmp)),
        ):
            for i in range(cp.SNAPSHOT_KEEP + 3):
                (Path(tmp) / f"20260101-0000{i:02d}-1.json").write_text(
                    "{}", encoding="utf-8"
                )
            path = cp.save_snapshot({"profile": "x"})
            self.assertEqual(len(list(Path(tmp).glob("*.json"))), cp.SNAPSHOT_KEEP)
            self.assertEqual(cp.latest_snapshot(), path)


class MsixDiffTest(unittest.TestCase):
    REAL_OFF: ClassVar[dict[str, Any]] = {
        "enabled": False,
        "server": "h:3128",
        "override": "<local>",
        "pac": "",
    }

    def test_package_cleaner_than_real_is_stale_not_shadow(self):
        pkg = {"enabled": False, "server": "", "override": "", "pac": ""}
        self.assertEqual(
            cp.classify_msix_diff(self.REAL_OFF, pkg),
            ([], ["ProxyServer", "ProxyOverride"]),
        )

    def test_package_own_value_is_shadow(self):
        real = {"enabled": False, "server": "", "override": "", "pac": ""}
        pkg = {"enabled": True, "server": "h:3128", "override": "", "pac": ""}
        self.assertEqual(
            cp.classify_msix_diff(real, pkg), (["ProxyEnable", "ProxyServer"], [])
        )

    def test_package_hiding_enabled_proxy_is_shadow(self):
        real = {**self.REAL_OFF, "enabled": True}
        pkg = {"enabled": False, "server": "", "override": "", "pac": ""}
        shadow, stale = cp.classify_msix_diff(real, pkg)
        self.assertEqual(shadow, ["ProxyEnable", "ProxyServer", "ProxyOverride"])
        self.assertEqual(stale, [])


class ClaudeLaunchFlagsTest(unittest.TestCase):
    def test_bypass_list_maps_no_proxy(self):
        self.assertEqual(
            cp.chromium_bypass(["localhost", "::1", ".bsr.com.vn", "192.168.0.0/16"]),
            "localhost;[::1];*.bsr.com.vn;192.168.0.0/16;<local>",
        )

    def test_proxy_profile_gets_flags(self):
        p = profile(http_proxy="http://h:3128", no_proxy=[".corp"])
        self.assertEqual(
            cp.claude_launch_flags(p),
            "--proxy-server=http://h:3128 --proxy-bypass-list=*.corp;<local>",
        )

    def test_none_profile_starts_normally(self):
        self.assertEqual(cp.claude_launch_flags(cp.builtin_none()), "")


if __name__ == "__main__":
    unittest.main()
