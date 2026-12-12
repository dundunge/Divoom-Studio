"""panel_hooks.Hooks 离线测试：DIVOOM 行协议、限频、fps 归零、音量防抖、场景切换、睡眠醒来、线程安全。
运行：.venv/bin/python -I -m unittest discover -s tests -p 'test_*.py'（在项目目录下）"""
import base64
import io
import json
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import panel_hooks  # noqa: E402
import scenes  # noqa: E402
from panel_hooks import Hooks  # noqa: E402

RED = [(255, 0, 0)] * 256
BLUE = [(0, 0, 255)] * 256


class Clock:
    def __init__(self, t=1000.0, wall=1_700_000_000.0):
        self.t, self.w = t, wall

    def mono(self):
        return self.t

    def wall(self):
        return self.w

    def step(self, dt):
        self.t += dt
        self.w += dt


def lines(buf):
    out = []
    for ln in buf.getvalue().splitlines():
        assert ln.startswith("DIVOOM "), ln
        out.append(json.loads(ln[len("DIVOOM "):]))
    return out


def make(enabled=True, **kw):
    c = Clock()
    buf = io.StringIO()
    h = Hooks(out=buf, enabled=enabled, clock=c.mono, wall=c.wall, ticker=False, **kw)
    return h, c, buf


def feed(h, c, rms, seconds, dt=1 / 60):
    for _ in range(int(round(seconds / dt))):
        c.step(dt)
        h.audio(rms)


class ProtocolTest(unittest.TestCase):
    def test_disabled_writes_nothing(self):
        h, c, buf = make(enabled=False)
        h.status("connected")
        h.sent(RED, 80)
        h.audio(0.5)
        self.assertEqual(buf.getvalue(), "")

    def test_env_switch(self):
        self.assertTrue(panel_hooks.panel_enabled({"DIVOOM_PANEL": "1"}))
        self.assertFalse(panel_hooks.panel_enabled({"DIVOOM_PANEL": "0"}))
        self.assertFalse(panel_hooks.panel_enabled({}))

    def test_status_incremental(self):
        h, c, buf = make()
        h.status("connecting")
        h.status("connecting")
        h.status("connected")
        h.status("bogus")
        ls = lines(buf)
        self.assertEqual(ls[0]["state"], "connecting")
        self.assertEqual(ls[0]["scene"], "music")
        self.assertEqual([x.get("state") for x in ls], ["connecting", "connected"])
        h.status("audio_error")
        self.assertEqual(lines(buf)[-1], {"state": "audio_error", "audio": "error"})  # fps 早已是 0，不重发

    def test_frame_base64_and_rate_limit(self):
        h, c, buf = make()
        h.status("connected")
        for i in range(12):                       # 12 帧/秒推 1 秒
            c.step(1 / 12)
            h.sent(RED if i % 2 else BLUE, 80.0)
        frames = [x["frame"] for x in lines(buf) if "frame" in x]
        self.assertLessEqual(len(frames), 5)      # 预览最多 4 次/秒（+首帧）
        raw = base64.b64decode(frames[0])
        self.assertEqual(len(raw), 768)
        stats = [x for x in lines(buf) if "fps" in x and "ms" in x]
        self.assertTrue(stats)
        self.assertAlmostEqual(stats[0]["ms"], 80.0)

    def test_same_frame_not_resent(self):
        h, c, buf = make()
        for _ in range(10):
            c.step(0.5)
            h.sent(RED, 50)
        self.assertEqual(sum("frame" in x for x in lines(buf)), 1)

    def test_pending_preview_flushed_by_tick(self):
        h, c, buf = make()
        c.step(1)
        h.sent(RED, 50)
        c.step(0.05)
        h.sent(BLUE, 50)                          # 在限频窗口里，先挂起
        c.step(0.5)
        h._tick(c.t)
        h._emit(h._due(c.t, stats=False))
        last = [x["frame"] for x in lines(buf) if "frame" in x][-1]
        self.assertEqual(base64.b64decode(last)[:3], bytes([0, 0, 255]))

    def test_fps_and_idle_zero(self):
        h, c, buf = make()
        h.status("connected")
        for _ in range(30):
            c.step(0.2)
            h.sent(RED, 180)
        fps = [x["fps"] for x in lines(buf) if "fps" in x and x["fps"] > 0]
        self.assertAlmostEqual(fps[-1], 5.0, delta=0.3)
        c.step(2.0)
        h.audio(0.0)                              # 任何调用都会检查空闲
        self.assertEqual(lines(buf)[-1].get("fps"), 0.0)

    def test_bad_inputs_never_raise(self):
        h, c, buf = make()
        h.sent(None, "x")
        h.sent([(1, 2)] * 256, float("nan"))
        h.sent([(999, -5, 3)] * 256, 10)          # 越界会被夹到 0~255
        h.audio(float("nan"))
        h.audio("loud")
        h.audio(-3)
        h.control(None)
        h.control({"scene": 5, "ai_enabled": "maybe", "ai_roots": "nope"})
        self.assertIsNone(h.render([(0, 0, 0)] * 3, c.t))
        for x in lines(buf):
            json.dumps(x, allow_nan=False)

    def test_heartbeat_resends(self):
        h, c, buf = make()
        h.status("connected")
        n = len(lines(buf))
        c.step(panel_hooks.HEARTBEAT_S + 1)
        h.audio(0.0)
        self.assertGreater(len(lines(buf)), n)
        self.assertIn("state", lines(buf)[-1])

    def test_broken_pipe_disables(self):
        class Bad:
            def write(self, s):
                raise BrokenPipeError

            def flush(self):
                pass
        c = Clock()
        h = Hooks(out=Bad(), enabled=True, clock=c.mono, wall=c.wall, ticker=False)
        h.status("connected")
        h.status("paused")
        self.assertFalse(h._enabled)

    def test_thread_safety(self):
        buf = io.StringIO()
        h = Hooks(out=buf, enabled=True, ticker=True)
        stop = time.monotonic() + 0.5
        errs = []

        def worker(fn):
            try:
                while time.monotonic() < stop:
                    fn()
            except Exception as e:                # pragma: no cover
                errs.append(e)
        ts = [threading.Thread(target=worker, args=(f,)) for f in (
            lambda: h.audio(0.2), lambda: h.sent(RED, 10), lambda: h.render(BLUE, time.monotonic()),
            lambda: h.status("connected"), lambda: h.control({"scene": "auto"}))]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        h.close()
        self.assertEqual(errs, [])
        for ln in buf.getvalue().splitlines():   # 每行都是完整的一行 JSON
            json.loads(ln[len("DIVOOM "):])


class AudioDebounceTest(unittest.TestCase):
    def test_active_then_silent(self):
        h, c, buf = make()
        feed(h, c, 0.0, 0.5)
        self.assertEqual(lines(buf)[-1]["audio"], "silent")
        feed(h, c, 0.2, 0.1)
        self.assertFalse(h._active)               # 0.1 秒还不算
        feed(h, c, 0.2, 0.3)
        self.assertTrue(h._active)
        self.assertEqual(lines(buf)[-1]["audio"], "active")
        feed(h, c, 0.0, 0.5)
        self.assertTrue(h._active)                # 1 秒内的安静不算静音
        feed(h, c, 0.0, 0.7)
        self.assertFalse(h._active)

    def test_dips_inside_music_ok(self):
        h, c, _ = make()
        for _ in range(20):                       # 每 0.1 秒有 0.05 秒掉下去
            feed(h, c, 0.2, 0.05)
            feed(h, c, 0.0, 0.05)
        self.assertTrue(h._active)

    def test_stale_audio_counts_as_silent(self):
        h, c, _ = make()
        feed(h, c, 0.3, 1.0)
        self.assertTrue(h._active)
        c.step(panel_hooks.AUDIO_STALE + 0.5)
        h.render(None, c.t)
        self.assertFalse(h._active)

    def test_blip_keeps_silence_clock(self):
        h, c, _ = make()
        h.control({"scene": "auto"})
        feed(h, c, 0.0, 130)
        self.assertEqual(scenes.pick_scene("auto", h.silent_for(c.t)), "clock")
        feed(h, c, 0.3, 0.5)                      # 提示音
        self.assertIsNone(h.silent_for(c.t))
        feed(h, c, 0.0, 1.2)
        self.assertGreater(h.silent_for(c.t), 120)


class SceneTest(unittest.TestCase):
    def test_music_mode_passthrough(self):
        h, c, _ = make()
        feed(h, c, 0.0, 200)
        self.assertIs(h.render(RED, c.t), RED)
        self.assertIsNone(h.render(None, c.t))

    def test_auto_eyes_clock_and_back(self):
        h, c, buf = make(localtime=lambda t: time.struct_time((2026, 12, 12, 9, 41, 7, 5, 346, 0)))
        h.control({"scene": "auto"})
        feed(h, c, 0.3, 2)
        self.assertIs(h.render(RED, c.t), RED)
        feed(h, c, 0.0, 12)
        out = h.render(RED, c.t)
        self.assertNotEqual(out, RED)
        self.assertEqual(lines(buf)[-1].get("scene"), "eyes")
        # fr 不为 None 时必须一直给自己的帧（不然桥接会推 LedFx 原帧）
        self.assertIsNotNone(h.render(RED, c.t + 0.01))
        self.assertIsNone(h.render(None, c.t + 0.02))   # 没变化、没新帧就不用推
        feed(h, c, 0.0, 110)
        out = h.render(None, c.t)
        self.assertEqual(out, scenes.clock_frame(9, 41, 7))
        self.assertEqual(lines(buf)[-1].get("scene"), "clock")
        feed(h, c, 0.3, 0.3)                      # 音乐回来：立即回律动
        self.assertIs(h.render(RED, c.t), RED)
        self.assertEqual(lines(buf)[-1].get("scene"), "music")

    def test_music_back_without_new_frame_shows_last(self):
        h, c, _ = make()
        h.control({"scene": "auto"})
        h.render(BLUE, c.t)
        feed(h, c, 0.0, 15)
        h.render(None, c.t)
        feed(h, c, 0.3, 0.3)
        self.assertEqual(h.render(None, c.t), BLUE)

    def test_clock_mode_and_reconnect_repush(self):
        h, c, _ = make()
        h.control({"scene": "clock"})
        feed(h, c, 0.5, 1)
        self.assertIsNotNone(h.render(None, c.t))
        self.assertIsNone(h.render(None, c.t))
        h.status("reconnecting")
        h.status("connected")
        self.assertIsNotNone(h.render(None, c.t))  # 重连后要重推

    def test_paused_returns_none(self):
        h, c, _ = make()
        h.status("paused")
        self.assertIsNone(h.render(RED, c.t))

    def test_sleep_wake(self):
        h, c, _ = make()
        h.control({"scene": "auto"})
        feed(h, c, 0.0, 15)
        self.assertEqual(scenes.pick_scene("auto", h.silent_for(c.t)), "eyes")
        c.w += 3600                               # 合盖一小时：墙钟走了，单调时钟没走
        h.render(None, c.t)
        self.assertEqual(scenes.pick_scene("auto", h.silent_for(c.t)), "clock")
        h2, c2, _ = make()
        h2.control({"scene": "auto"})
        feed(h2, c2, 0.3, 2)
        c2.w += 3600
        h2.render(RED, c2.t)
        self.assertFalse(h2._active)              # 睡前在放歌，醒来先当静音，重新计时
        self.assertLess(h2.silent_for(c2.t), 1)
        feed(h2, c2, 0.3, 0.3)
        self.assertTrue(h2._active)

    def test_render_fast(self):
        h, c, _ = make()
        h.control({"scene": "auto"})
        feed(h, c, 0.0, 15)
        t = time.perf_counter()
        for i in range(200):
            h.render(RED, c.t + i * 0.1)
        self.assertLess((time.perf_counter() - t) / 200, 0.005)


class AIIntegrationTest(unittest.TestCase):
    class FakeWatcher:
        def __init__(self):
            self.busy = self.confirm = 0
            self.events = []
            self.closed = False

        def take(self):
            ev, self.events = self.events, []
            return self.busy, self.confirm, ev

        def close(self):
            self.closed = True

    def test_ai_off_by_default_and_toggle(self):
        made = []

        def factory(roots):
            made.append(roots)
            return self.FakeWatcher()
        h, c, buf = make(ai_factory=factory)
        h.control({"scene": "music"})
        self.assertEqual(made, [])
        h.control({"scene": "music", "ai_enabled": True, "ai_roots": ["/x"]})
        self.assertEqual(made, [("/x",)])
        w = h._ai
        w.busy = 1
        out = h.render(RED, c.t)
        self.assertNotEqual(out, RED)
        self.assertEqual(out[11], (0, 0, 0))       # 角标左边的黑边
        self.assertEqual(out[16 * 8], RED[0])     # 角标以外不动
        w.events = ["success"]
        out = h.render(RED, c.t + 0.1)
        self.assertEqual(out, scenes.prompt_frame("success"))
        self.assertEqual(lines(buf)[-1].get("scene"), "ai")
        out = h.render(RED, c.t + 3.0)
        self.assertNotEqual(out, scenes.prompt_frame("success"))
        self.assertEqual(lines(buf)[-1].get("scene"), "music")
        h.control({"scene": "music", "ai_enabled": False})
        self.assertTrue(w.closed)
        self.assertIs(h.render(RED, c.t + 4), RED)


if __name__ == "__main__":
    unittest.main()
