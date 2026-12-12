"""ledfx_bridge 运行时离线单测：关效果、收尾顺序、推屏循环、BLE 重连、音频推流故障、信号、启动检查。
LedFx REST / websocket / BLE / audiotap 全部用假的替身，不开端口、不起服务。"""
import asyncio
import contextlib
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge_core  # noqa: E402
import ledfx_bridge as b  # noqa: E402
import push  # noqa: E402
from bridge_core import DDP, StopFlag  # noqa: E402
from bridge_hooks import HookProxy, StatusBoard  # noqa: E402

REFUSED = urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))


def offline_api(*a, **k):
    """测试基类默认的 LedFx REST：一律拒绝，保证没打桩的路径（如后台效果巡检）绝不连到真实 8888。"""
    raise ConnectionRefusedError(61, "单测禁止连真实 LedFx")


def quiet():
    return mock.patch.object(b, "say", lambda *_: None)


class TmpPaths(unittest.TestCase):
    """每个用例把 control.json / 上次效果 / owner 记录指到临时目录。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        for p in (mock.patch.object(b, "CFG_DIR", d),
                  mock.patch.object(b, "api", offline_api),
                  mock.patch.object(b, "CONTROL", os.path.join(d, "control.json")),
                  mock.patch.object(b, "LAST_EFFECT", os.path.join(d, "last.json")),
                  mock.patch.object(b, "OWNER", b.OwnerRecord(os.path.join(d, "owner.json"))),
                  mock.patch.object(b, "set_seq_wrap_mode", lambda *a: None),
                  quiet()):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def write_control(self, text):
        with open(b.CONTROL, "w", encoding="utf-8") as fp:
            fp.write(text)


# ---------------- 关效果 ----------------
class StopEffectTests(TmpPaths):
    def fake_api(self, get_exc=None, delete_fail=0):
        calls = []

        def api(method, path, body=None, timeout=5):
            calls.append(method)
            if method == "GET":
                if get_exc:
                    raise get_exc
                return {"divoom": {"effect": {"type": "noise2d", "config": {"speed": 3}}}}
            if method == "DELETE" and calls.count("DELETE") <= delete_fail:
                raise REFUSED
            return {}
        return calls, api

    def test_get_fails_still_deletes(self):
        calls, api = self.fake_api(get_exc=REFUSED)
        with mock.patch.object(b, "api", api):
            self.assertIsNone(b.stop_effect("divoom"))
        self.assertEqual(calls, ["GET", "DELETE"])

    def test_save_fails_still_deletes(self):
        calls, api = self.fake_api()
        with mock.patch.object(b, "api", api), \
                mock.patch.object(b, "LAST_EFFECT", os.path.join(self.tmp.name, "no", "x.json")):
            cur = b.stop_effect("divoom")
        self.assertEqual(cur, ("noise2d", {"speed": 3}))
        self.assertEqual(calls, ["GET", "DELETE"])

    def test_delete_retried(self):
        calls, api = self.fake_api(delete_fail=1)
        with mock.patch.object(b, "api", api), mock.patch.object(b.time, "sleep"):
            b.stop_effect("divoom")
        self.assertEqual(calls, ["GET", "DELETE", "DELETE"])
        with open(b.LAST_EFFECT, encoding="utf-8") as fp:
            self.assertIn("noise2d", fp.read())

    def test_effect_resumes_same_type_and_rest_off_loop(self):
        posts = []

        def api(method, path, body=None, timeout=5):
            time.sleep(0.15)                      # 慢 REST：不能卡住事件循环
            if method == "POST":
                posts.append(body)
            if method == "GET":
                return {"divoom": {"effect": {"type": "noise2d", "config": {"speed": 3}}}}
            return {}

        async def go():
            ticks = 0

            async def ticker():
                nonlocal ticks
                while True:
                    await asyncio.sleep(0.01)
                    ticks += 1
            t = asyncio.create_task(ticker())
            e = b.Effect("divoom", None, ("soap2d", {}))
            await e.on()
            await e.off()
            e.mark_audio_up()                     # 真实流程：推流重连上（AudioLink on_up）才 on_back
            await e.on()
            t.cancel()
            return ticks
        with mock.patch.object(b, "api", api):
            ticks = asyncio.run(go())
        self.assertEqual(posts[0]["type"], "soap2d")
        self.assertEqual(posts[1], {"type": "noise2d", "config": {"speed": 3}})
        self.assertGreater(ticks, 20)


# ---------------- 收尾顺序 ----------------
class CleanupTests(TmpPaths):
    def run_cleanup(self, off_result):
        """off_result：True = 效果确认关掉；异常实例 = 关效果出错。返回各步顺序。"""
        order = []

        class Eff:
            touched = True

            def mark_audio_down(self):
                pass

            async def off(self, timeout=None):
                order.append("effect")
                if isinstance(off_result, BaseException):
                    raise off_result
                return off_result

        class Aud:
            async def close(self, timeout=None):
                order.append("audio")

        class Tr:
            def close(self):
                order.append("ddp")

        class Own:
            def stop(self, timeout):
                order.append("ledfx")

            def alive(self):
                return False

        async def disp():
            try:
                await asyncio.sleep(10)
            finally:
                order.append("display")

        async def _cancel(task):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        async def go():
            t = asyncio.create_task(disp())
            await asyncio.sleep(0)
            with mock.patch.object(b, "finish_task", lambda task, timeout: _cancel(task)):
                await b.cleanup(t, Eff(), Aud(), Tr(), Own())
        asyncio.run(go())
        return order

    def test_effect_off_before_stream_stop(self):
        # 自己拉起的 LedFx 一律在断流前关：效果关了它还要 5 秒才释放音频源，期间断流也会回退开麦克风
        self.assertEqual(self.run_cleanup(True), ["display", "effect", "ledfx", "audio", "ddp"])

    def test_effect_off_failed_owned_ledfx_closed_before_stream_stop(self):
        # 关效果出错也不跳过后续步骤；自己拉起的 LedFx 先关掉再断流
        self.assertEqual(self.run_cleanup(OSError("LedFx 没了")),
                         ["display", "effect", "ledfx", "audio", "ddp"])

    def test_external_ledfx_untouched_and_untouched_effect_not_deleted(self):
        class Eff:
            touched = False

            def mark_audio_down(self):
                pass

            async def off(self, timeout=None):
                raise AssertionError("没开过效果不该关")
        asyncio.run(b.cleanup(None, Eff(), None, None, None))


# ---------------- 推屏循环 ----------------
class FakeSession:
    seq, wrapped_at, wraps = 0x200, None, 0


class FakeClient:
    def __init__(self, log):
        self.session = FakeSession()
        self._notify_buffer = []
        self.log = log

    async def set_brightness(self, v):
        self.log.append(("bright", v))

    async def static_image(self, fr):
        self.log.append(("black", len(set(fr))))


def frame(i):
    return [((i * 40 + k) % 256, k % 256, 0) for k in range(256)]


class RenderHooks:
    def __init__(self, bad=False):
        self.calls, self.sent, self.status, self.ctl = [], [], [], []
        self.bad = bad

    def render(self, fr, now):
        self.calls.append(fr is None)
        if self.bad:
            return [(1, 2)] * 3
        return None if fr is not None else frame(len(self.calls))

    def sent_(self, fr, ms):
        self.sent.append(ms)

    def control(self, ctl):
        self.ctl.append(ctl)


def proxy(h):
    p = HookProxy(h, lambda *_: None)
    p.sent = lambda fr, ms: h.sent.append(ms)
    return p


class DisplayTests(TmpPaths):
    def run_display(self, hooks, seconds=0.6, ble=False, feed=None, before=None):
        states = []

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            ddp = DDP()
            if feed:
                feed(ddp)
            if before:
                before(stop)
            board = StatusBoard(states.append)
            await asyncio.wait_for(
                b.display_task(ddp, stop, board, hooks, ble=ble, seconds=seconds), 10)
            return stop
        return asyncio.run(go()), states

    def test_idle_render_without_ddp(self):
        h = RenderHooks()
        self.run_display(proxy(h))
        self.assertGreaterEqual(len(h.sent), 2)
        self.assertTrue(all(h.calls))            # 全是 render(None, now)：没有 DDP 也在出画面
        self.assertLessEqual(len(h.calls), 0.6 * 10 + 2)   # 限频

    def test_pause_has_priority(self):
        h = RenderHooks()
        self.write_control('{"pause": true, "brightness": 30}')
        _, states = self.run_display(proxy(h), seconds=0.4)
        self.assertEqual(h.calls, [])
        self.assertEqual(h.sent, [])
        self.assertIn("paused", states)
        self.assertEqual(h.ctl, [{"pause": True, "brightness": 30}])

    def test_same_ddp_frame_quantized_once(self):
        def feed(ddp):
            loop = asyncio.get_running_loop()
            pkt = bytes([1, 0, 1, 1, 0, 0, 0, 0, 3, 0]) + bytes(range(256)) * 3
            for k in range(6):
                loop.call_later(0.02 * k, ddp.datagram_received, pkt, None)
        with mock.patch.object(bridge_core, "reduce_colors", wraps=bridge_core.reduce_colors) as rc:
            self.run_display(HookProxy(None), seconds=0.4, feed=feed)
        self.assertEqual(rc.call_count, 1)

    def test_same_ddp_frame_decoded_once(self):
        """连续多帧相同 DDP 数据：to_pixels 只调一次（没有 render 钩子直接跳过，有钩子复用解码结果）。"""
        pkt = bytes([1, 0, 1, 1, 0, 0, 0, 0, 3, 0]) + bytes(range(256)) * 3

        def feed(ddp):
            loop = asyncio.get_running_loop()
            for k in range(6):                                     # 比预览推一帧（0.12 秒）慢，不被合并
                loop.call_later(0.15 * k, ddp.datagram_received, pkt, None)
        for hooks in (HookProxy(None), proxy(RenderHooks())):
            seen = []

            class H(RenderHooks):
                def render(self, fr, now):
                    if fr is not None:
                        seen.append(fr)
                    return None
            if hooks.has("render"):
                hooks = HookProxy(H(), lambda *_: None)
            with mock.patch.object(b, "to_pixels", wraps=b.to_pixels) as tp, \
                    mock.patch.object(bridge_core, "reduce_colors", wraps=bridge_core.reduce_colors) as rc:
                self.run_display(hooks, seconds=1.0, feed=feed)
            self.assertEqual(tp.call_count, 1)
            self.assertEqual(rc.call_count, 1)
            if seen:                                               # 有 render 钩子：每个新帧都照样交给它
                self.assertGreaterEqual(len(seen), 5)
                self.assertTrue(all(f == seen[0] for f in seen))

    def test_changed_ddp_frame_decoded_again(self):
        def pkt(v):
            return bytes([1, 0, 1, 1, 0, 0, 0, 0, 3, 0]) + bytes([v]) * 768

        def feed(ddp):
            loop = asyncio.get_running_loop()
            for k, v in enumerate((10, 10, 20, 20, 10)):
                loop.call_later(0.15 * k, ddp.datagram_received, pkt(v), None)
        with mock.patch.object(b, "to_pixels", wraps=b.to_pixels) as tp:
            self.run_display(HookProxy(None), seconds=0.9, feed=feed)
        self.assertEqual(tp.call_count, 3)

    def test_bad_render_frame_skipped(self):
        h = RenderHooks(bad=True)
        self.run_display(proxy(h), seconds=0.4)
        self.assertEqual(h.sent, [])
        self.assertGreater(len(h.calls), 0)


class BleTests(TmpPaths):
    def setUp(self):
        super().setUp()
        self.log, self.connects = [], 0
        p = mock.patch.object(b, "backoff", lambda *a, **k: 0.02)
        p.start()
        self.addCleanup(p.stop)

    def patch_connect(self, fail_first=0, always_fail=False):
        async def connect():
            self.connects += 1
            if always_fail or self.connects <= fail_first:
                raise OSError("Bluetooth 找不到设备")
            return FakeClient(self.log)
        return mock.patch.object(b, "connect_screen", connect)

    def test_startup_backoff_then_reconnect_after_ble_error(self):
        pushes = []

        async def fake_push(client, fr, fast):
            pushes.append(fast)
            if len(pushes) == 2:
                raise EOFError("disconnected")

        h = RenderHooks()
        with self.patch_connect(fail_first=2), mock.patch.object(b, "push_frame", fake_push):
            _, states = DisplayTests.run_display(self, proxy(h), seconds=1.0, ble=True)
        self.assertEqual(self.connects, 4)        # 失败 2 次 + 连上 + 断线后重连
        self.assertEqual(states[:2], ["connecting", "connected"])
        self.assertIn("reconnecting", states)
        self.assertGreaterEqual(len(h.sent), 2)

    def test_param_and_encoding_errors_do_not_reconnect(self):
        async def fake_push(client, fr, fast):
            pass
        self.write_control('{"brightness": "很亮"}')
        h = RenderHooks(bad=True)
        with self.patch_connect(), mock.patch.object(b, "push_frame", fake_push):
            DisplayTests.run_display(self, proxy(h), seconds=0.5, ble=True)
        self.assertEqual(self.connects, 1)
        self.assertNotIn("bright", [x[0] for x in self.log])

    def test_brightness_clamped_and_pause_blacks_screen(self):
        self.write_control('{"brightness": 250, "pause": true}')
        pf = mock.AsyncMock()
        with self.patch_connect(), mock.patch.object(b, "push_frame", pf):
            DisplayTests.run_display(self, HookProxy(None), seconds=0.4, ble=True)
        self.assertIn(("bright", 100), self.log)
        black = [c for c in pf.await_args_list if c.args[1] == b.BLACK]
        self.assertEqual(len(black), 1)                # 黑屏也走 push_frame（不经库里会重发分包的 static_image）
        self.assertIs(black[0].kwargs.get("fast"), False)
        self.assertNotIn(("black", 1), self.log)

    ONE_FRAME = bytes([1, 0, 1, 1, 0, 0, 0, 0, 3, 0]) + bytes(range(256)) * 3

    def feed_one(self, ddp):
        """LedFx 只发一帧就不再发（静止画面）。"""
        asyncio.get_running_loop().call_later(0.01, ddp.datagram_received, self.ONE_FRAME, None)

    def test_reconnect_replays_last_frame_without_new_ddp(self):
        ok = []

        async def fake_push(client, fr, fast):
            if not ok and not getattr(self, "_failed", False):
                self._failed = True
                raise EOFError("disconnected")
            ok.append(list(fr))
        with self.patch_connect(), mock.patch.object(b, "push_frame", fake_push):
            DisplayTests.run_display(self, HookProxy(None), seconds=0.8, ble=True, feed=self.feed_one)
        self.assertEqual(self.connects, 2)
        self.assertEqual(len(ok), 1)                   # 重连后没有新 DDP 帧也把画面推回去了

    def test_unpause_replays_last_frame_without_new_ddp(self):
        ok = []

        async def fake_push(client, fr, fast):
            ok.append(list(fr))

        def control(text, mtime):
            self.write_control(text)
            os.utime(b.CONTROL, (mtime, mtime))

        def feed(ddp):
            self.feed_one(ddp)
            loop = asyncio.get_running_loop()
            loop.call_later(0.3, control, '{"pause": true}', 1_000_000)
            loop.call_later(1.3, control, '{"pause": false}', 1_000_100)
        with self.patch_connect(), mock.patch.object(b, "push_frame", fake_push):
            DisplayTests.run_display(self, HookProxy(None), seconds=2.6, ble=True, feed=feed)
        frames = [f for f in ok if f != b.BLACK]
        self.assertIn(b.BLACK, ok)                     # 暂停时黑过屏
        self.assertEqual(len(frames), 2)               # 暂停前一次 + 取消暂停后重推一次
        self.assertEqual(frames[0], frames[1])

    def test_stop_interrupts_startup_backoff(self):
        with self.patch_connect(always_fail=True), \
                mock.patch.object(b, "backoff", lambda *a, **k: 30):
            t = time.monotonic()
            DisplayTests.run_display(
                self, HookProxy(None), ble=True,
                before=lambda s: asyncio.get_running_loop().call_later(0.2, s.request, None))
        self.assertLess(time.monotonic() - t, 2)


# ---------------- 音频推流 ----------------
class FakeWS:
    def __init__(self):
        self.sent = []
        self.gone = asyncio.Event()

    async def send_json(self, obj):
        if self.gone.is_set():
            raise ConnectionResetError("closed")
        self.sent.append(obj)

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self.gone.wait()
        raise StopAsyncIteration


class FakeTap:
    def __init__(self, empty=False):
        self.stdout, self.empty, self.closed = self, empty, False

    def read(self, n):
        if self.empty or self.closed:
            return b""
        time.sleep(0.005)
        return b"\0" * n

    def terminate(self):
        self.closed = True


class AudioTests(TmpPaths):
    def setUp(self):
        super().setUp()
        for p in (mock.patch.object(b, "select_audio", lambda: True),
                  mock.patch.object(b, "backoff", lambda *a, **k: 0.01)):
            p.start()
            self.addCleanup(p.stop)

    def make(self, plan, empty=False, latency="balanced", audio_hook=None):
        made, events = [], []

        @contextlib.asynccontextmanager
        async def connect():
            item = plan.pop(0) if plan else "refuse"
            if item == "refuse":
                raise ConnectionRefusedError(61, "Connection refused")
            ws = FakeWS()
            made.append(ws)
            yield ws

        async def lost():
            events.append("lost")

        async def back():
            events.append("back")

        class H:
            def audio(self, rms):
                audio_hook.append((rms, threading.current_thread().name))

        stop = StopFlag()
        stop.bind(asyncio.get_running_loop())
        states = []
        hooks = HookProxy(H() if audio_hook is not None else None)
        link = b.AudioLink(stop, StatusBoard(states.append), hooks, latency, None,
                           on_lost=lost, on_back=back, connect_ws=connect,
                           open_tap=lambda: FakeTap(empty))
        return link, stop, made, events, states

    def test_streams_then_stops_cleanly(self):
        rms = []

        async def go():
            link, stop, made, events, _ = self.make(["ok"], audio_hook=rms)
            link.start()
            await asyncio.wait_for(link.ready.wait(), 3)
            await asyncio.sleep(0.2)
            await link.close()
            return link, stop, made
        link, stop, made = asyncio.run(go())
        kinds = [m["type"] for m in made[0].sent]
        self.assertEqual(kinds[0], "audio_stream_start")
        self.assertEqual(kinds[-1], "audio_stream_stop")
        self.assertIn("audio_stream_data_v2", kinds)
        self.assertFalse(link.thread.is_alive())
        self.assertTrue(link.proc.closed)
        self.assertFalse(stop.is_set())
        self.assertTrue(rms and all(0 <= v <= 1 and n == "audiotap-reader" for v, n in rms))

    def test_ws_closed_bounded_retry_then_fatal(self):
        async def go():
            link, stop, made, events, states = self.make(["ok"])
            link.start()
            await asyncio.wait_for(link.ready.wait(), 3)
            made[0].gone.set()
            await asyncio.wait_for(stop.wait(), 3)
            await link.close()
            return stop, events, states
        stop, events, states = asyncio.run(go())
        self.assertEqual(stop.code, b.EXIT_AUDIO)
        self.assertEqual(events, ["lost"])         # 先关效果
        self.assertEqual(states[-1], "audio_error")

    def test_ws_recovers(self):
        async def go():
            link, stop, made, events, _ = self.make(["ok", "refuse", "ok"])
            link.start()
            await asyncio.wait_for(link.ready.wait(), 3)
            made[0].gone.set()
            for _ in range(100):
                if "back" in events:
                    break
                await asyncio.sleep(0.05)
            await link.close()
            return stop, events, made
        stop, events, made = asyncio.run(go())
        self.assertEqual(events, ["lost", "back"])
        self.assertFalse(stop.is_set())
        self.assertEqual(len(made), 2)

    def test_never_connects_is_fatal(self):
        async def go():
            link, stop, *_ = self.make([])
            link.start()
            await asyncio.wait_for(stop.wait(), 3)
            await link.close()
            return stop, link
        stop, link = asyncio.run(go())
        self.assertEqual(stop.code, b.EXIT_AUDIO)
        self.assertFalse(link.ready.is_set())

    def test_tap_keeps_dying_is_fatal(self):
        async def go():
            link, stop, *_ = self.make(["ok"], empty=True)
            link.start()
            await asyncio.wait_for(stop.wait(), 6)
            await link.close()
            return stop
        stop = asyncio.run(go())
        self.assertEqual(stop.code, b.EXIT_AUDIO)
        self.assertIn("audiotap", stop.reason)

    def test_low_latency_profile(self):
        async def go():
            link, *_ = self.make([], latency="low")
            return link.read_n, link.q.maxsize
        self.assertEqual(asyncio.run(go()), (256, 3))


# ---------------- 编排 / 信号 / 启动检查 ----------------
class RunTests(TmpPaths):
    def test_audio_failure_exits_3_and_effect_off_before_stream_stop(self):
        order = []

        class FakeAudio:
            def __init__(self, stop, board, hooks, latency, wav, on_lost, on_back, **kw):
                self.stop, self.ready, self.connected = stop, asyncio.Event(), True

            def start(self):
                async def life():
                    self.ready.set()
                    await asyncio.sleep(0.1)
                    self.stop.request("音频故障：测试", b.EXIT_AUDIO)
                    await asyncio.sleep(10)
                self.task = asyncio.create_task(life())

            async def close(self, timeout=None):
                order.append("audio")
                self.task.cancel()

        class FakeEffect(b.Effect):
            async def on(self):
                self.touched = True

            async def off(self, timeout=None):
                order.append("effect")

        async def endpoint(self, factory, **kw):
            factory()
            return mock.Mock(close=lambda: order.append("ddp")), None

        async def disp(*a, **k):
            await asyncio.sleep(10)

        args = b.parse_args(["--no-ble"])
        with mock.patch.object(b, "launch_ledfx", mock.AsyncMock(return_value=None)), \
                mock.patch.object(b, "ensure_device", lambda: "divoom"), \
                mock.patch.object(b, "ensure_strip", lambda: None), \
                mock.patch.object(b, "saved_effect", lambda: (None, {})), \
                mock.patch.object(b, "AudioLink", FakeAudio), \
                mock.patch.object(b, "Effect", FakeEffect), \
                mock.patch.object(b, "display_task", disp), \
                mock.patch.object(asyncio.BaseEventLoop, "create_datagram_endpoint", endpoint):
            code = asyncio.run(b.run(args, HookProxy(None)))
        self.assertEqual(code, b.EXIT_AUDIO)
        self.assertEqual(order, ["effect", "audio", "ddp"])

    def test_signals_request_graceful_stop(self):
        async def go():
            loop = asyncio.get_running_loop()
            stop = StopFlag()
            stop.bind(loop)
            b.install_signals(loop, stop)
            try:
                os.kill(os.getpid(), signal.SIGINT)
                await asyncio.wait_for(stop.wait(), 2)
                os.kill(os.getpid(), signal.SIGTERM)   # 收尾中再来信号：不打断
                await asyncio.sleep(0.05)
            finally:
                b.remove_signals(loop)
            return stop
        stop = asyncio.run(go())
        self.assertIn("Ctrl+C", stop.reason)
        self.assertEqual(stop.code, 0)

    def test_no_address_fails_before_anything(self):
        with mock.patch.object(push, "ADDR", ""), \
                mock.patch.object(b, "LogFile") as lf, mock.patch.object(b, "run") as rn:
            with self.assertRaises(SystemExit) as cm:
                b.main([])
        self.assertIn("DIVOOM_ADDRESS", str(cm.exception.code))
        lf.assert_not_called()
        rn.assert_not_called()

    def test_second_bridge_refused(self):
        d = self.tmp.name
        out, err = sys.stdout, sys.stderr
        held = b.SingleInstance(os.path.join(d, "bridge.lock"))
        self.assertTrue(held.acquire())
        try:
            with mock.patch.object(b, "LOCK", os.path.join(d, "bridge.lock")), \
                    mock.patch.object(b, "BRIDGE_LOG", os.path.join(d, "bridge.log")), \
                    mock.patch.object(b, "run") as rn, \
                    open(os.devnull, "w") as null, contextlib.redirect_stdout(null):
                code = b.main(["--no-ble"])
        finally:
            if isinstance(sys.stderr, b.Tee):         # stdout 已被 redirect_stdout 还原
                sys.stderr.log.fp.close()
            sys.stdout, sys.stderr = out, err
            held.release()
        self.assertEqual(code, b.EXIT_BUSY)
        rn.assert_not_called()

    def test_parse_args(self):
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            for bad in (["--colors", "1"], ["--colors", "256"], ["--latency", "ultra"]):
                with self.assertRaises(SystemExit):
                    b.parse_args(bad)
        a = b.parse_args(["--colors", "0", "--latency", "low"])
        self.assertEqual((a.colors, a.latency), (0, "low"))
        self.assertEqual(b.parse_args([]).latency, "balanced")

    def test_parse_brightness(self):
        self.assertIsNone(b.parse_brightness(None))
        self.assertEqual(b.parse_brightness("50"), 50)
        self.assertEqual(b.parse_brightness(-3), 0)
        for bad in ("abc", True, [], float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                b.parse_brightness(bad)


if __name__ == "__main__":
    unittest.main()
