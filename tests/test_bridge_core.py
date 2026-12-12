"""bridge_core / bridge_hooks 离线单测（不碰网络、蓝牙、子进程）。
运行：.venv-ledfx/bin/python -IB -m unittest discover -s tests -p 'test_bridge*.py'"""
import argparse
import asyncio
import os
import sys
import types
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge_core as core  # noqa: E402
from bridge_hooks import HookProxy, StatusBoard, load_hooks  # noqa: E402


def ddp_packet(off, payload, push=True, n=None, timecode=False):
    flags = (0x01 if push else 0) | (0x10 if timecode else 0)
    n = len(payload) if n is None else n
    hdr = bytes([flags, 0, 1, 1]) + off.to_bytes(4, "big") + n.to_bytes(2, "big")
    return hdr + (b"\0" * 4 if timecode else b"") + payload


def rainbow256():
    """256 个各不相同的颜色。"""
    return [(i, (i * 7) % 256, 255 - i) for i in range(256)]


class DDPTests(unittest.TestCase):
    def test_bad_packets_keep_buffer_length(self):
        d = core.DDP()
        bad = [b"", b"\x01", b"\x01" * 9, ddp_packet(0, b"", timecode=True)[:12],
               ddp_packet(760, b"\xff" * 30),            # 越过末尾
               ddp_packet(10_000, b"\xff" * 30),         # offset 远超
               ddp_packet(0, b"\xaa" * 5, n=1000),       # 声明长度比实际长
               ddp_packet(0xFFFFFFFF, b"\x01" * 3)]
        for pkt in bad:
            d.datagram_received(pkt, None)
            self.assertEqual(len(d.buf), core.FRAME_BYTES)
        self.assertEqual(len(d.frame), core.FRAME_BYTES)
        self.assertEqual(d.buf[760:768], b"\xff" * 8)
        self.assertEqual(d.buf[:5], b"\xaa" * 5)
        self.assertGreaterEqual(d.bad, 3)

    def test_full_frame_and_timecode_header(self):
        d = core.DDP()
        data = bytes(range(256)) * 3
        d.datagram_received(ddp_packet(0, data[:400], push=False), None)
        self.assertEqual(d.count, 0)
        d.datagram_received(ddp_packet(400, data[400:], timecode=True), None)
        self.assertEqual(d.count, 1)
        self.assertEqual(d.frame, data)
        px = core.to_pixels(d.frame)
        self.assertEqual(len(px), 256)
        self.assertEqual(px[1], (3, 4, 5))

    def test_wait_new_wakes_without_polling(self):
        async def go():
            d = core.DDP()
            loop = asyncio.get_running_loop()
            loop.call_later(0.05, d.datagram_received, ddp_packet(0, b"\1" * 768), None)
            t = loop.time()
            got = await d.wait_new(0, 2.0)
            return got, loop.time() - t
        got, dt = asyncio.run(go())
        self.assertTrue(got)
        self.assertLess(dt, 0.5)


class ColorsTests(unittest.TestCase):
    def test_colors_arg(self):
        for ok in ("0", "2", "16", "255"):
            self.assertEqual(core.colors_arg(ok), int(ok))
        for bad in ("1", "-1", "256", "x", "1.5"):
            with self.assertRaises(argparse.ArgumentTypeError):
                core.colors_arg(bad)

    def test_256_colors_safe_with_colors_0(self):
        from divoom_protocol.encoder import encode_image
        fr = rainbow256()
        with self.assertRaises(ValueError):           # 原样 256 色：调色板计数字节溢出
            encode_image(fr)
        q = core.Quantizer(0)
        out = q(fr)
        self.assertLessEqual(len(set(out)), core.MAX_COLORS)
        encode_image(out)                             # 压到 255 色后能编码

    def test_16_colors(self):
        out = core.Quantizer(16)(rainbow256())
        self.assertLessEqual(len(set(out)), 16)

    def test_quantizer_cache_skips_repeat(self):
        q = core.Quantizer(16)
        with mock.patch.object(core, "reduce_colors", wraps=core.reduce_colors) as rc:
            a = q(rainbow256(), b"k1")
            b = q(rainbow256(), b"k1")
            q(rainbow256(), b"k2")
        self.assertIs(a, b)
        self.assertEqual(rc.call_count, 2)
        self.assertEqual((q.runs, q.hits), (2, 1))

    def test_validate_frame(self):
        self.assertEqual(core.validate_frame([[1, 2, 3]] * 256)[0], (1, 2, 3))
        for bad in ([(0, 0, 0)] * 255, [(0, 0, 256)] * 256, [(0, 0)] * 256, None, [(0, 0, "x")] * 256):
            with self.assertRaises(ValueError):
                core.validate_frame(bad)


class AudioTests(unittest.TestCase):
    def test_drop_queue_keeps_newest(self):
        q = core.DropQueue(3)
        for i in range(10):
            q.put(i)
        self.assertEqual(list(q.items), [7, 8, 9])
        self.assertEqual(q.dropped, 7)

    def test_drop_queue_get_timeout(self):
        async def go():
            q = core.DropQueue(2)
            with self.assertRaises(TimeoutError):
                await q.get(0.05)
            asyncio.get_running_loop().call_later(0.02, q.put, "x")
            return await q.get(1)
        self.assertEqual(asyncio.run(go()), "x")

    def test_resampler_independent_of_read_size(self):
        x = np.sin(np.arange(16000 * 2) / 7.0).astype(np.float32)

        def run(chunk):
            rs, out = core.Resampler(), []
            for i in range(0, x.size, chunk):
                out += rs.feed(x[i:i + chunk])
            return out
        a, b = run(512), run(256)
        n = min(len(a), len(b))
        self.assertGreater(n, 100)
        self.assertLessEqual(abs(len(a) - len(b)), 1)
        for u, v in zip(a[:n], b[:n]):
            np.testing.assert_allclose(u, v, atol=1e-6)
        self.assertEqual(a[0].size, core.BLOCK)

    def test_rms_level_bounds(self):
        self.assertEqual(core.rms_level(np.zeros(500)), 0.0)
        self.assertAlmostEqual(core.rms_level(np.full(500, 5.0)), 1.0)
        self.assertEqual(core.rms_level(np.zeros(0)), 0.0)
        self.assertEqual(len(core.to_pcm16(np.zeros(500))), 1000)

    def test_latency_profiles(self):
        self.assertEqual(core.LATENCY["balanced"], (512, 6))
        self.assertEqual(core.LATENCY["low"], (256, 3))


class StopTests(unittest.TestCase):
    def test_first_reason_wins_and_sleep_interrupts(self):
        logs = []

        async def go():
            s = core.StopFlag()
            s.bind(asyncio.get_running_loop())
            asyncio.get_running_loop().call_later(0.05, s.request, "A", 3, logs.append)
            t = asyncio.get_running_loop().time()
            hit = await s.sleep(5)
            s.request("B", 0, logs.append)
            return s, hit, asyncio.get_running_loop().time() - t
        s, hit, dt = asyncio.run(go())
        self.assertTrue(hit)
        self.assertLess(dt, 1)
        self.assertEqual((s.reason, s.code), ("A", 3))
        self.assertEqual(len(logs), 2)

    def test_race_stop_cancels_work(self):
        cancelled = []

        async def work():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.append(1)
                raise

        async def go():
            s = core.StopFlag()
            asyncio.get_running_loop().call_later(0.05, s.request, None)
            return await core.race_stop(s, work())
        self.assertEqual(asyncio.run(go()), (False, None))
        self.assertEqual(cancelled, [1])


class HookTests(unittest.TestCase):
    def test_no_module_is_inert(self):
        with mock.patch.dict(sys.modules, {"panel_hooks": None}):
            h = load_hooks(lambda *_: None)
        self.assertFalse(h.has("render"))
        h.status("connected")
        h.audio(0.5)
        self.assertIsNone(h.render(None, 0.0))

    def test_module_loaded_and_errors_isolated(self):
        logs = []

        class Hooks:
            def status(self, s):
                raise RuntimeError("boom")

            def render(self, fr, now):
                return "garbage"

        mod = types.ModuleType("panel_hooks")
        mod.Hooks = Hooks
        with mock.patch.dict(sys.modules, {"panel_hooks": mod}):
            h = load_hooks(logs.append)
        h.status("connected")
        h.status("paused")                        # 10 秒内同一钩子只记一次
        self.assertIsNone(h.render(None, 0.0))     # 非法帧被丢弃
        self.assertEqual(sum("status" in m for m in logs), 1)
        self.assertTrue(any("render" in m for m in logs))

    def test_render_normalizes(self):
        class Impl:
            def render(self, fr, now):
                return [[1, 2, 3]] * 256
        out = HookProxy(Impl()).render(None, 1.0)
        self.assertEqual(out[0], (1, 2, 3))

    def test_status_board_priority_and_dedupe(self):
        seen = []
        b = StatusBoard(seen.append)
        b.set(link="connecting")
        b.set(link="connected")
        b.set(paused=True)
        b.set(link="reconnecting")
        b.set(link="connected")
        b.set(error="ws")
        b.set(ok="ws")
        b.set(paused=False)
        b.set(paused=False)
        b.set(stopping=True)
        self.assertEqual(seen, ["connecting", "connected", "paused", "reconnecting", "paused",
                                "audio_error", "paused", "connected", "stopping"])


if __name__ == "__main__":
    unittest.main()
