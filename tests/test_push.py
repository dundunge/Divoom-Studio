"""push.py 离线单测：所有推图路径都自己切分包、写失败不重发（分包没序号，重发会拼坏帧；
库里的 static_image 会重发，所以绝不能经过它）、单次推图每包等确认且整体有超时、
seq_wrap.json 原子写。BLE 客户端全是假的替身，不连蓝牙、不碰真实 seq_wrap.json / divoom.local.json。"""
import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import push  # noqa: E402

PKTS = [bytes(range(256)) + bytes(44)]          # 300 字节 = 3 个分包（CHUNK_SIZE 138）


class BleakError(Exception):
    pass


class FakeBle:
    def __init__(self, fail=None, record_then_raise=False, hang=False):
        self.fail = fail or {}                      # 第几次写（从 0 起）→ 要抛的异常
        self.record_then_raise = record_then_raise  # 先算写出去了再抛（设备可能已收到）
        self.hang = hang
        self.writes, self.n = [], 0

    async def write_gatt_char(self, uuid, data, response=False):
        i, self.n = self.n, self.n + 1
        if self.hang:
            await asyncio.sleep(60)
        e = self.fail.get(i)
        if e is not None and not self.record_then_raise:
            raise e
        self.writes.append((bytes(data), response))
        if e is not None:
            raise e


class FakeClient:
    """带真实形状 _ble + session 的客户端；static_image（库里会重发分包的那条路）一调就算错。"""

    def __init__(self, **kw):
        self.session = object()
        self._ble = FakeBle(**kw)
        self._use_write_with_response = False
        self.log = []

    async def static_image(self, fr):
        raise AssertionError("不该走库里会重发分包的 static_image")


def frame():
    return [(i, 0, 0) for i in range(256)]


def run_push_frame(client, **kw):
    with mock.patch("divoom_protocol.commands.static_image", lambda s, px: list(PKTS)):
        asyncio.run(push.push_frame(client, frame(), **kw))


class PushFrameTests(unittest.TestCase):
    def test_fast_only_last_chunk_waits_for_ack(self):
        c = FakeClient()
        run_push_frame(c)
        self.assertEqual([r for _, r in c._ble.writes], [False, False, True])
        self.assertEqual(b"".join(d for d, _ in c._ble.writes), PKTS[0])

    def test_safe_mode_acks_every_chunk_without_library(self):
        c = FakeClient()
        run_push_frame(c, fast=False)
        self.assertEqual([r for _, r in c._ble.writes], [True, True, True])
        self.assertEqual(b"".join(d for d, _ in c._ble.writes), PKTS[0])

    def test_failed_chunk_not_resent(self):
        for fast in (True, False):
            for err in (BleakError("gatt 忙"), TimeoutError(), OSError("抖了一下")):
                c = FakeClient(fail={1: err})
                with self.assertRaises(type(err)):
                    run_push_frame(c, fast=fast)
                self.assertEqual(c._ble.n, 2, (fast, err))          # 第 2 包失败就停，不重发、不接着发
                self.assertEqual(len(c._ble.writes), 1, (fast, err))

    def test_written_then_raised_not_duplicated(self):
        """写出去了才报错（设备可能已收到）：同一分包绝不再写第二遍。"""
        for fast in (True, False):
            c = FakeClient(fail={1: BleakError("回包丢了")}, record_then_raise=True)
            with self.assertRaises(BleakError):
                run_push_frame(c, fast=fast)
            datas = [d for d, _ in c._ble.writes]
            self.assertEqual(len(datas), 2, fast)
            self.assertEqual(len(set(datas)), 2, fast)

    def test_minimal_client_fallback(self):
        class Bare:
            def __init__(self):
                self.log = []

            async def static_image(self, fr):
                self.log.append("static_image")
        c = Bare()
        asyncio.run(push.push_frame(c, frame(), fast=False))
        self.assertEqual(c.log, ["static_image"])
        with self.assertRaises(RuntimeError):                         # 没连上：按断线处理
            asyncio.run(push.push_frame(Bare(), frame(), fast=True))


def fake_divoom(made, **ble):
    class Client(FakeClient):
        def __init__(self):
            super().__init__(**ble)
            made.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            self.log.append("closed")

        async def connect(self, addr):
            self.log.append(("connect", addr))

        async def init_session(self):
            self.log.append("init")

        async def set_brightness(self, v):
            self.log.append(("bright", v))
    return Client


class PushTests(unittest.TestCase):
    def run_push(self, brightness=40, **kw):
        made = []
        ble = {k: kw.pop(k) for k in ("fail", "record_then_raise", "hang") if k in kw}
        with mock.patch("divoom_protocol.DivoomClient", fake_divoom(made, **ble)), \
                mock.patch("divoom_protocol.commands.static_image", lambda s, px: list(PKTS)), \
                mock.patch.object(push, "ADDR", "FAKE-ADDR"), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                asyncio.run(push.push(frame(), brightness, **kw))
            finally:
                self.client = made[0]
        return made[0]

    def test_push_acks_every_chunk_without_sleep(self):
        sleep = mock.AsyncMock()
        with mock.patch.object(push.asyncio, "sleep", sleep):
            c = self.run_push()
        sleep.assert_not_awaited()                                     # 不再盲等
        self.assertEqual([r for _, r in c._ble.writes], [True, True, True])
        self.assertEqual(c.log[-1], "closed")                          # 确认完才断开
        self.assertIn(("bright", 40), c.log)

    def test_push_chunk_error_not_resent(self):
        with self.assertRaises(BleakError):
            self.run_push(fail={0: BleakError("gatt 忙")})
        self.assertEqual(self.client._ble.n, 1)
        self.assertEqual(self.client._ble.writes, [])

    def test_push_times_out(self):
        with self.assertRaises(TimeoutError):
            self.run_push(brightness=None, hang=True, timeout=0.05)


class SeqWrapTests(unittest.TestCase):
    def test_atomic_write_no_tmp_left(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(push, "SEQ_STATE", Path(d) / "seq_wrap.json"):
            push.set_seq_wrap_mode("bad", "测试")
            self.assertEqual(push.seq_wrap_mode(), "bad")
            push.set_seq_wrap_mode("ok")
            self.assertEqual(json.loads((Path(d) / "seq_wrap.json").read_text("utf-8"))["wrap"], "ok")
            self.assertEqual(os.listdir(d), ["seq_wrap.json"])

    def test_replace_failure_cleans_tmp(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(push, "SEQ_STATE", Path(d) / "seq_wrap.json"), \
                mock.patch.object(push.os, "replace", side_effect=OSError("盘满了")):
            push.set_seq_wrap_mode("bad")                             # 失败不抛
            self.assertEqual(os.listdir(d), [])


class DiscoverTests(unittest.TestCase):
    """没配地址时自动找音箱：扫描是替身，不碰蓝牙，也不碰真实 divoom.local.json。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Path(self.tmp.name, "divoom.local.json")
        p = mock.patch.object(push, "LOCAL_CONFIG", self.cfg)
        p.start()
        self.addCleanup(p.stop)

    def quiet(self, fn, *a, **k):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            return fn(*a, **k), out.getvalue()

    def test_picks_strongest_light_and_saves(self):
        self.cfg.write_text(json.dumps({"keep": 1}), encoding="utf-8")
        found = [("Timebox-Evo-audio", "A", -30), ("Timebox-Evo-light", "B", -80),
                 ("TIMEBOX-EVO-LIGHT", "C", -50), ("Other", "D", -10), ("Timebox-Evo-light", "E", None)]
        addr, out = self.quiet(push.discover_address, 1, scan=lambda t: found)
        self.assertEqual(addr, "C")
        self.assertEqual(json.loads(self.cfg.read_text(encoding="utf-8")), {"keep": 1, "address": "C"})
        self.assertIn("信号最强", out)
        self.assertEqual([p.name for p in self.cfg.parent.iterdir()], ["divoom.local.json"])  # 不留临时文件

    def test_bad_existing_file_is_replaced(self):
        self.cfg.write_text("[1, 2]", encoding="utf-8")
        addr, _ = self.quiet(push.discover_address, 1, scan=lambda t: [("Timebox-Evo-light", "B", -60)])
        self.assertEqual(addr, "B")
        self.assertEqual(json.loads(self.cfg.read_text(encoding="utf-8")), {"address": "B"})

    def test_nothing_found_or_scan_error(self):
        addr, _ = self.quiet(push.discover_address, 1, scan=lambda t: [("Timebox-Evo-audio", "A", -30)])
        self.assertEqual(addr, "")
        self.assertFalse(self.cfg.exists())

        def boom(t):
            raise RuntimeError("Bluetooth device is turned off")
        addr, out = self.quiet(push.discover_address, 1, scan=boom)
        self.assertEqual(addr, "")
        self.assertIn("turned off", out)

    def test_require_address_discovers_only_when_asked(self):
        with mock.patch.object(push, "ADDR", ""), \
                mock.patch.object(push, "discover_address", return_value="FOUND") as d, \
                mock.patch.dict(os.environ, {"DIVOOM_DISCOVER": "1"}):
            self.assertEqual(push.require_address(), "FOUND")
            self.assertEqual(push.ADDR, "FOUND")
            self.assertEqual(push.require_address(), "FOUND")
            d.assert_called_once()
        env = {k: v for k, v in os.environ.items() if k != "DIVOOM_DISCOVER"}
        with mock.patch.object(push, "ADDR", ""), \
                mock.patch.object(push, "discover_address") as d, \
                mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(SystemExit) as cm:
                push.require_address()
            d.assert_not_called()
        self.assertIn("DIVOOM_ADDRESS", str(cm.exception.code))
        with mock.patch.object(push, "ADDR", ""), \
                mock.patch.object(push, "discover_address", return_value="") as d, \
                mock.patch.dict(os.environ, {"DIVOOM_DISCOVER": "1"}):
            with self.assertRaises(SystemExit):
                push.require_address()
            d.assert_called_once()


if __name__ == "__main__":
    unittest.main()
