#!/usr/bin/env python3
"""runner 干跑测试：WS 帧编解码、SESSION_EXPIRED 报错路径、参数校验。
运行：python3 tests/test_runner.py（在扩展根目录）"""
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dell-runner"))
import runner  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
RUNNER = os.path.join(ROOT, "dell-runner", "runner.py")


class TestWSFrames(unittest.TestCase):
    def test_client_frame_masked_roundtrip(self):
        payload = b'{"id":1,"method":"Runtime.evaluate"}'
        frame = runner.ws_encode_frame(payload, mask_key=b"\x01\x02\x03\x04")
        opcode, decoded, consumed, fin = runner.ws_decode_frame(frame)
        self.assertEqual((opcode, decoded, fin), (0x1, payload, True))
        self.assertEqual(consumed, len(frame))

    def test_server_frame_unmasked_and_long(self):
        payload = b"x" * 300  # 触发 126 扩展长度
        frame = bytes([0x81, 126]) + struct.pack(">H", len(payload)) + payload
        opcode, decoded, consumed, fin = runner.ws_decode_frame(frame)
        self.assertEqual(decoded, payload)

    def test_incomplete_frame_returns_none(self):
        self.assertIsNone(runner.ws_decode_frame(b"\x81"))
        self.assertIsNone(runner.ws_decode_frame(bytes([0x81, 10]) + b"short"))


class TestSession(unittest.TestCase):
    def test_missing_sso_file(self):
        url, err = runner.read_sso_url("/nonexistent/sso-url.txt")
        self.assertIsNone(url)
        self.assertEqual(err["error"], "SESSION_EXPIRED")

    def test_empty_sso_file(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            path = f.name
        try:
            url, err = runner.read_sso_url(path)
            self.assertEqual(err["error"], "SESSION_EXPIRED")
        finally:
            os.unlink(path)

    def test_login_detection(self):
        self.assertTrue(runner.is_login_or_error("https://x/errorPage", "", ""))
        self.assertTrue(runner.is_login_or_error("https://x/login", "统一身份认证", ""))
        self.assertFalse(runner.is_login_or_error(
            "https://newtravel.iccec.cn/#/home", "交建通差旅", "我的申请"))


class TestCLI(unittest.TestCase):
    def run_cli(self, *argv):
        return subprocess.run([sys.executable, RUNNER, *argv],
                              capture_output=True, text=True, timeout=30)

    def test_missing_sso_exits_2_with_json(self):
        p = self.run_cli("--tool", "travel-check-page", "--sso-file", "/nonexistent/sso.txt")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(json.loads(p.stdout)["error"], "SESSION_EXPIRED")

    def test_check_config_no_sso(self):
        p = self.run_cli("--check-config", "--sso-file", "/nonexistent/sso.txt")
        self.assertEqual(p.returncode, 2)
        self.assertFalse(json.loads(p.stdout)["sso_file_present"])

    def test_bad_args_json_rejected(self):
        p = self.run_cli("--args-json", "not-json")
        self.assertNotEqual(p.returncode, 0)

    def test_unknown_tool_rejected(self):
        p = self.run_cli("--tool", "travel-submit")  # 提交工具不存在，参数层就拒绝
        self.assertNotEqual(p.returncode, 0)



class TestClickBlacklist(unittest.TestCase):
    def test_submit_blocked(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("runner", "dell-runner/runner.py")
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
        class FakeCDP:
            def call(self, *a): raise AssertionError("should not click")
        with self.assertRaises(RuntimeError):
            mod._cdp_click(FakeCDP(), {"x": 1, "y": 1}, "提交")
        with self.assertRaises(RuntimeError):
            mod._cdp_click(FakeCDP(), {"x": 1, "y": 1}, "确认提交")


if __name__ == "__main__":
    unittest.main(verbosity=2)
