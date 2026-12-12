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


if __name__ == "__main__":
    unittest.main()
