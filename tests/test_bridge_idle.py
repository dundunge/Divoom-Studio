"""长时间离线 / 空转相关回归：BLE 降频重连、websocket 发送超时、读线程异常、开效果结果确认、
main 资源回收、--seconds 全局超时。LedFx / BLE / audiotap 全是假替身，不开端口、不起服务。
运行：.venv-ledfx/bin/python -IB -m unittest discover -s tests -p 'test_bridge_idle.py'"""
import asyncio
import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ledfx_bridge as b  # noqa: E402
from bridge_core import StopFlag  # noqa: E402
from bridge_hooks import HookProxy, StatusBoard  # noqa: E402


class Quiet(unittest.TestCase):
    def setUp(self):
        self.said = []
        p = mock.patch.object(b, "say", self.said.append)
        p.start()
        self.addCleanup(p.stop)


class CountingStop:
    """假停止标志：记录每次等待的秒数，第 limit 次等待时"收到停止"。"""

    def __init__(self, limit):
        self.waits, self.limit, self._set = [], limit, False

    def is_set(self):
        return self._set

    async def sleep(self, secs):
        self.waits.append(secs)
        self._set = len(self.waits) >= self.limit
        return self._set

    async def wait(self):
        await asyncio.Event().wait()


# ---------------- ① 长时间 BLE 断开 ----------------
class BleOfflineTests(Quiet):
    def test_wait_schedule_slows_to_60s(self):
        self.assertEqual([b.Screen.wait_after(n) for n in range(1, 10)],
                         [1, 2, 4, 8, 15, 32, 60, 60, 60])
        self.assertEqual(b.Screen.wait_after(10 ** 6), b.BLE_MAX_WAIT)

    def test_keeps_retrying_with_slower_waits(self):
        async def never():
            raise OSError("找不到设备")

        stop, states = CountingStop(limit=9), []
        with mock.patch.object(b, "connect_screen", never):
            got = asyncio.run(b.Screen(stop, StatusBoard(states.append)).open(reconnect=True))
        self.assertIsNone(got)
        self.assertEqual(stop.waits, [1, 2, 4, 8, 15, 32, 60, 60, 60])
        self.assertEqual(states, ["reconnecting"])
        self.assertTrue(any("降低重试频率" in m for m in self.said))

    def test_inner_cancel_is_a_failure_not_an_exit(self):
        calls = []

        async def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise asyncio.CancelledError     # 蓝牙库内部取消，不是我们在收尾
            return "client"

        stop = CountingStop(limit=99)
        with mock.patch.object(b, "connect_screen", flaky):
            got = asyncio.run(b.Screen(stop, StatusBoard(lambda s: None)).open())
        self.assertEqual(got, "client")
        self.assertEqual(stop.waits, [1])

    def test_outer_cancel_still_propagates(self):
        async def hang():
            await asyncio.sleep(10)

        async def go():
            t = asyncio.create_task(b.Screen(CountingStop(99), StatusBoard(lambda s: None)).open())
            await asyncio.sleep(0.05)
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
            return t.cancelled()
        with mock.patch.object(b, "connect_screen", hang):
            self.assertTrue(asyncio.run(go()))

    def test_stop_interrupts_slow_wait(self):
        async def never():
            raise OSError("找不到设备")

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            asyncio.get_running_loop().call_later(0.1, stop.request, None)
            t = time.monotonic()
            await b.Screen(stop, StatusBoard(lambda s: None)).open()
            return time.monotonic() - t
        with mock.patch.object(b, "connect_screen", never), \
                mock.patch.object(b, "BLE_FAST_TRIES", 0):     # 第一次就进 60 秒档
            self.assertLess(asyncio.run(go()), 1.5)


# ---------------- ② 音频：发送超时、读线程异常 ----------------
class HangWS:
    def __init__(self):
        self.sent = []

    async def send_json(self, obj):
        self.sent.append(obj["type"])
        await asyncio.sleep(60)

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.sleep(60)
        raise StopAsyncIteration


def make_link(stop, open_tap=None):
    return b.AudioLink(stop, StatusBoard(lambda s: None), HookProxy(None),
                       open_tap=open_tap or (lambda: None))


class AudioRobustTests(Quiet):
    def test_send_timeout_raises_instead_of_hanging(self):
        async def go():
            link = make_link(StopFlag())
            link.q.put(b"\0" * 1000)
            t = time.monotonic()
            with self.assertRaises(TimeoutError):
                await link._pump(HangWS())
            return time.monotonic() - t
        with mock.patch.object(b, "WS_SEND_TIMEOUT", 0.1):
            self.assertLess(asyncio.run(go()), 1)

    def test_hung_ws_leads_to_retry_then_fatal(self):
        @contextlib.asynccontextmanager
        async def connect():
            yield HangWS()

        class Tap:
            stdout = None

            def read(self, n):
                time.sleep(0.01)
                return b"\0" * n

            def terminate(self):
                pass
        Tap.stdout = Tap()

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            lost = []

            async def on_lost():
                lost.append(1)
            link = b.AudioLink(stop, StatusBoard(lambda s: None), HookProxy(None),
                               on_lost=on_lost, connect_ws=connect, open_tap=lambda: Tap.stdout)
            link.start()
            await asyncio.wait_for(stop.wait(), 5)
            await link.close()
            return stop, lost
        with mock.patch.object(b, "WS_SEND_TIMEOUT", 0.05), \
                mock.patch.object(b, "backoff", lambda *a, **k: 0.01):
            stop, lost = asyncio.run(go())
        self.assertEqual(stop.code, b.EXIT_AUDIO)  # 卡死的连接 = 起步就失败，明确报故障

    def test_reader_runtime_error_is_fatal_when_not_closing(self):
        class Boom:
            def read(self, n):
                raise RuntimeError("boom")

            def terminate(self):
                pass
        tap = Boom()
        tap.stdout = tap

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            link = make_link(stop, lambda: tap)
            link.loop = asyncio.get_running_loop()
            await asyncio.to_thread(link._reader)
            await asyncio.sleep(0.01)
            return stop
        stop = asyncio.run(go())
        self.assertEqual(stop.code, b.EXIT_AUDIO)
        self.assertIn("RuntimeError", stop.reason)

    def test_reader_runtime_error_while_closing_is_quiet(self):
        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            link = make_link(stop)

            def tap():
                link.closing.set()
                raise RuntimeError("loop closed")
            link.open_tap = tap
            link.loop = asyncio.get_running_loop()
            await asyncio.to_thread(link._reader)
            await asyncio.sleep(0.01)
            return stop
        self.assertFalse(asyncio.run(go()).is_set())

    def test_fail_after_loop_closed_still_marks_stop(self):
        stop = StopFlag()
        loop = asyncio.new_event_loop()
        stop.bind(loop)
        link = make_link(stop)
        link.loop = loop
        loop.close()
        link._fail_threadsafe("读音频出错")
        self.assertTrue(stop.is_set())
        self.assertEqual(stop.code, b.EXIT_AUDIO)


# ---------------- ③ 开效果：默认参数、业务失败、回读空 ----------------
class FakeApi:
    def __init__(self, post_reply=None, readback=True):
        self.posts, self.post_reply, self.readback = [], post_reply, readback

    def __call__(self, method, path, body=None, timeout=5):
        if method == "POST":
            self.posts.append(body)
            return {} if self.post_reply is None else self.post_reply
        eff = {"type": self.posts[-1]["type"]} if self.readback and self.posts else {}
        return {"divoom": {"effect": eff}}


class EffectOnTests(Quiet):
    def on(self, fake, *args):
        with mock.patch.object(b, "api", fake):
            e = b.Effect("divoom", *args)
            return asyncio.run(e.on()), e

    def test_fresh_install_default_unfiltered(self):
        fake = FakeApi()
        ok, _ = self.on(fake)
        self.assertTrue(ok)
        self.assertEqual(fake.posts[0], {"type": "equalizer2d", "config": {"filtered": False}})

    def test_saved_or_other_config_untouched(self):
        fake = FakeApi()
        self.on(fake, None, ("equalizer2d", {"filtered": True, "gradient": "x"}))
        self.on(fake, "soap2d")
        self.assertEqual(fake.posts[0]["config"], {"filtered": True, "gradient": "x"})
        self.assertEqual(fake.posts[1], {"type": "soap2d", "config": {}})

    def test_status_failed_is_error(self):
        fake = FakeApi(post_reply={"status": "failed", "payload": {"reason": "bad effect"}})
        with self.assertRaises(b.BridgeError) as cm:
            self.on(fake, "soap2d")
        self.assertIn("bad effect", str(cm.exception))

    def test_empty_readback_is_error_and_still_closed_later(self):
        fake = FakeApi(readback=False)
        with mock.patch.object(b, "api", fake):
            e = b.Effect("divoom", "soap2d")
            with self.assertRaises(b.BridgeError):
                asyncio.run(e.on())
        self.assertTrue(e.touched)                 # 退出时照样会去关

    def test_plain_success_reply_tolerated(self):
        ok, _ = self.on(FakeApi(post_reply={"status": "success"}), "soap2d")
        self.assertTrue(ok)


# ---------------- ④ main 资源回收 / --seconds 全局超时 ----------------
class MainCleanupTests(Quiet):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = []
        real = b.LogFile
        logs = self.logs

        class Rec(real):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                logs.append(self)
        for p in (mock.patch.object(b, "LOCK", os.path.join(self.tmp.name, "bridge.lock")),
                  mock.patch.object(b, "BRIDGE_LOG", os.path.join(self.tmp.name, "bridge.log")),
                  mock.patch.object(b, "LogFile", Rec)):
            p.start()
            self.addCleanup(p.stop)

    def run_main(self, impl, run_result=0):
        async def fake_run(a, hooks):
            return run_result
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(b, "run", fake_run), \
                mock.patch.object(b, "load_hooks", lambda log: HookProxy(impl)):
            code = b.main(["--no-ble"])
            self.assertIs(sys.stdout, out)
            self.assertIs(sys.stderr, err)
        return code

    def test_normal_exit_restores_and_closes(self):
        closed = []

        class Impl:
            def close(self):
                closed.append(1)
        self.assertEqual(self.run_main(Impl(), 0), 0)
        self.assertEqual(closed, [1])
        self.assertTrue(self.logs[0].fp.closed)

    def test_hook_close_error_ignored(self):
        class Impl:
            def close(self):
                raise RuntimeError("坏扩展")
        self.assertEqual(self.run_main(Impl(), 3), 3)
        self.assertTrue(self.logs[0].fp.closed)

    def test_busy_path_also_restores(self):
        held = b.SingleInstance(b.LOCK)
        self.assertTrue(held.acquire())
        try:
            self.assertEqual(self.run_main(None), b.EXIT_BUSY)
        finally:
            held.release()
        self.assertTrue(self.logs[0].fp.closed)


class SecondsDeadlineTests(Quiet):
    def test_seconds_stops_while_screen_never_found(self):
        class FakeAudio:
            def __init__(self, stop, *a, **k):
                self.ready = asyncio.Event()

            def start(self):
                self.ready.set()
                self.task = asyncio.create_task(asyncio.sleep(60))

            async def close(self):
                self.task.cancel()

        class FakeEffect(b.Effect):
            async def on(self):
                self.touched = True
                return True

            async def off(self):
                return True

        async def endpoint(self, factory, **kw):
            factory()
            return mock.Mock(), None

        async def never():
            raise OSError("找不到设备")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        args = b.parse_args(["--seconds", "0.3"])
        with mock.patch.object(b, "launch_ledfx", mock.AsyncMock(return_value=None)), \
                mock.patch.object(b, "ensure_device", lambda: "divoom"), \
                mock.patch.object(b, "saved_effect", lambda: (None, {})), \
                mock.patch.object(b, "AudioLink", FakeAudio), \
                mock.patch.object(b, "Effect", FakeEffect), \
                mock.patch.object(b, "connect_screen", never), \
                mock.patch.object(b, "backoff", lambda *a, **k: 30), \
                mock.patch.object(b, "CONTROL", os.path.join(tmp.name, "control.json")), \
                mock.patch.object(asyncio.BaseEventLoop, "create_datagram_endpoint", endpoint):
            t = time.monotonic()
            code = asyncio.run(b.run(args, HookProxy(None)))
        self.assertEqual(code, 0)
        self.assertLess(time.monotonic() - t, 3)


if __name__ == "__main__":
    unittest.main()
