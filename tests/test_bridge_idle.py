"""长时间离线 / 空转相关回归：BLE 降频重连、websocket 发送超时、读线程异常、开效果结果确认、
main 资源回收、--seconds 全局超时。LedFx / BLE / audiotap 全是假替身，不开端口、不起服务。
运行：.venv-ledfx/bin/python -IB -m unittest discover -s tests -p 'test_bridge_idle.py'"""
import asyncio
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ledfx_bridge as b  # noqa: E402
from bridge_core import StopFlag  # noqa: E402
from bridge_hooks import HookProxy, StatusBoard  # noqa: E402


def offline_api(*a, **k):
    """测试基类默认的 LedFx REST：一律拒绝，保证没打桩的路径（如后台效果巡检）绝不连到真实 8888。"""
    raise ConnectionRefusedError(61, "单测禁止连真实 LedFx")


class Quiet(unittest.TestCase):
    def setUp(self):
        self.said = []
        cfg = tempfile.TemporaryDirectory()             # 读已存效果参数 / 画节拍图都在临时目录，不碰 ledfx_config
        self.addCleanup(cfg.cleanup)
        for p in (mock.patch.object(b, "say", self.said.append),
                  mock.patch.object(b, "CFG_DIR", cfg.name),
                  mock.patch.object(b, "api", offline_api)):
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
            dr = asyncio.ensure_future(asyncio.Event().wait())   # 连接一直没断
            t = time.monotonic()
            with self.assertRaises(TimeoutError):
                await link._pump(HangWS(), dr)
            dr.cancel()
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


# ---------------- ②b 合盖 / 息屏：audiotap 被系统中断不判死 ----------------
class DyingTap:
    """一启动就退出的假 audiotap：returncode = 退出码，_last_err = 最后一行 stderr（可不给）。"""

    def __init__(self, code, err=None):
        self.stdout, self.returncode = self, code
        if err is not None:
            self._last_err = err

    def read(self, n):
        return b""

    def terminate(self):
        pass


class GoodTap:
    def __init__(self):
        self.stdout, self.closed = self, False

    def read(self, n):
        if self.closed:
            return b""
        time.sleep(0.005)
        return (np.full(n // 4, 0.2, "<f4")).tobytes()

    def terminate(self):
        self.closed = True


class TapRecoveryTests(Quiet):
    def run_reader(self, taps):
        async def go():
            loop = asyncio.get_running_loop()
            stop = StopFlag()
            stop.bind(loop)
            board = StatusBoard(lambda s: None)
            link = b.AudioLink(stop, board, HookProxy(None), open_tap=lambda: taps.pop(0))
            link.loop = loop
            reader = asyncio.ensure_future(asyncio.to_thread(link._reader))
            for _ in range(300):                   # 等到恢复推音频、tap 错误清掉，或判死
                await asyncio.sleep(0.01)
                if stop.is_set() or (len(link.q) and "tap" not in board.errors):
                    break
            link.closing.set()
            await reader
            await asyncio.sleep(0.01)              # 让读线程投递的回调跑完
            return stop, board, link
        with mock.patch.object(b, "backoff", lambda *a, **k: 0.01):
            return asyncio.run(go())

    def test_sleep_interruptions_recover(self):
        """连续 6 次退出码 2（SCStream -3815 系统中断）后恢复：不退出，tap 错误清掉。"""
        taps = [DyingTap(2, "抓取停止：Error Domain=SCStreamErrorDomain Code=-3815") for _ in range(6)]
        stop, board, link = self.run_reader(taps + [GoodTap()])
        self.assertFalse(stop.is_set(), stop.reason)
        self.assertNotIn("tap", board.errors)
        self.assertGreater(len(link.q) + link.q.dropped, 0)
        logs = [m for m in self.said if "被系统中断" in m]
        self.assertEqual(len(logs), 2)             # 第 1 次和第 5 次才打
        self.assertIn("-3815", logs[0])

    def test_no_display_recovers(self):
        taps = [DyingTap(1, "没有找到显示器") for _ in range(3)]
        stop, board, _ = self.run_reader(taps + [GoodTap()])
        self.assertFalse(stop.is_set(), stop.reason)
        self.assertNotIn("tap", board.errors)
        self.assertFalse(any("多半是没有录屏权限" in m for m in self.said))

    def test_permission_failure_still_fatal_with_stderr(self):
        taps = [DyingTap(1, "启动失败：用户拒绝了 TCC") for _ in range(3)]
        stop, _, _ = self.run_reader(taps + [GoodTap()])
        self.assertEqual(stop.code, b.EXIT_AUDIO)
        self.assertIn("启动失败：用户拒绝了 TCC", stop.reason)

    def test_unknown_quick_exits_without_stderr(self):
        stop, _, _ = self.run_reader([DyingTap(1), DyingTap(1), DyingTap(1), GoodTap()])
        self.assertEqual(stop.code, b.EXIT_AUDIO)
        self.assertIn("多半是没有录屏权限", stop.reason)

    def test_unexplained_code2_is_bounded(self):
        """退出码 2 但没说原因：不像睡眠，连续 UNKNOWN_CODE2_LIMIT 次就判死，不永远空转。"""
        n = b.AudioLink.UNKNOWN_CODE2_LIMIT
        stop, _, _ = self.run_reader([DyingTap(2) for _ in range(n)] + [GoodTap()])
        self.assertEqual(stop.code, b.EXIT_AUDIO)
        self.assertIn("退出码 2", stop.reason)
        stop, board, _ = self.run_reader([DyingTap(2) for _ in range(n - 1)] + [GoodTap()])
        self.assertFalse(stop.is_set(), stop.reason)
        self.assertNotIn("tap", board.errors)

    def test_explained_sleep_is_unbounded(self):
        n = b.AudioLink.UNKNOWN_CODE2_LIMIT + 5
        stop, _, _ = self.run_reader([DyingTap(2, "Code=-3815") for _ in range(n)] + [GoodTap()])
        self.assertFalse(stop.is_set(), stop.reason)

    def test_unfinished_stderr_is_bounded_recovery_not_permission(self):
        """stderr 0.5 秒没收完（日志卡住）的退出码 1：原因未定，别当成没权限 3 次判死，按有界恢复重试。"""
        class NeverDone:
            """读 stderr 的线程一直没收完（日志卡住）；wait 立刻返回 False，不真等 0.5 秒。"""

            def wait(self, t=None):
                return False

        class Unfinished(DyingTap):
            def __init__(self):
                super().__init__(1)
                self._err_done = NeverDone()

        stop, board, _ = self.run_reader([Unfinished() for _ in range(5)] + [GoodTap()])
        self.assertFalse(stop.is_set(), stop.reason)                  # 5 次也没判死（超过 3 次权限上限）
        self.assertNotIn("tap", board.errors)
        self.assertTrue(any("stderr 没收完" in m for m in self.said))
        self.assertFalse(any("多半是没有录屏权限" in m for m in self.said))
        n = b.AudioLink.UNKNOWN_CODE2_LIMIT
        stop, _, _ = self.run_reader([Unfinished() for _ in range(n)] + [GoodTap()])
        self.assertEqual(stop.code, b.EXIT_AUDIO)                     # 但也有上限，不永远空转
        self.assertIn("stderr 没收完", stop.reason)

    def test_classify(self):
        for code, err in ((2, ""), (1, "没有找到显示器"), (0, "Code=-3815"), (1, "No Display attached")):
            self.assertTrue(b.tap_interrupted(code, err), (code, err))
        for code, err in ((1, "启动失败：…"), (1, None), (None, ""), (3, "x")):
            self.assertFalse(b.tap_interrupted(code, err), (code, err))
        self.assertEqual(b.tap_errors(object()), ("", True))


class StderrBufferTests(Quiet):
    """spawn_audiotap：报错先进缓冲再打日志；日志卡住也不耽误 _reader 判断退出原因。"""

    def spawn(self, lines):
        script = "import sys\n" + "".join(f"sys.stderr.write({ln!r} + '\\n')\n" for ln in lines)

        def fake_spawn(args, **kw):
            return subprocess.Popen([sys.executable, "-IB", "-c", script], **kw)
        with mock.patch.object(b, "spawn_isolated", fake_spawn):
            return b.spawn_audiotap()

    def test_buffer_filled_before_slow_log(self):
        gate = threading.Event()
        with mock.patch.object(b, "say", lambda m: gate.wait(5)):      # 日志卡住
            p = self.spawn(["抓取停止：Code=-3815"])
            p.wait(5)
            t = time.monotonic()
            err, complete = b.tap_errors(p)
            gate.set()
            self.assertTrue(p._err_done.wait(5))          # 读 stderr 的线程收完尾再关管道
        self.assertIn("-3815", err)
        self.assertFalse(complete)                       # 日志卡住：stderr 没收完，如实报告
        self.assertLess(time.monotonic() - t, 1.5)
        p.stdout.close()
        p.stderr.close()

    def test_done_event_waits_for_last_line(self):
        p = self.spawn(["audiotap: 开始抓取系统声音", "启动失败：没权限", "（多半是没有「屏幕与系统录音」权限）"])
        p.wait(5)
        err, complete = b.tap_errors(p)
        self.assertTrue(complete)
        self.assertTrue(p._err_done.is_set())
        self.assertEqual(err, "启动失败：没权限 / （多半是没有「屏幕与系统录音」权限）")
        p.stdout.close()
        p.stderr.close()


# ---------------- ③ 开效果：默认参数、业务失败、回读空 ----------------
class FakeApi:
    def __init__(self, post_reply=None, readback=True, empty_reads=0):
        self.posts, self.post_reply, self.readback = [], post_reply, readback
        self.empty_reads, self.gets = empty_reads, 0      # POST 后前几次 GET 还读不到（LedFx 异步挂效果）

    def __call__(self, method, path, body=None, timeout=5):
        if method == "POST":
            self.posts.append(body)
            return {} if self.post_reply is None else self.post_reply
        self.gets += 1
        if self.gets <= self.empty_reads:
            return {"divoom": {"effect": {}}}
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
        self.assertEqual(fake.posts[1], {"type": "soap2d"})       # 没存过参数：不带 config，用 LedFx 自己的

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

    def test_slow_readback_retried(self):
        fake = FakeApi(empty_reads=2)
        with mock.patch.object(b.Effect, "READBACK_GAP", 0.001):
            ok, e = self.on(fake, "soap2d")
        self.assertTrue(ok)
        self.assertTrue(e.active)
        self.assertEqual(fake.gets, 3)

    def test_readback_gives_up_after_retries(self):
        fake = FakeApi(empty_reads=10)
        with mock.patch.object(b.Effect, "READBACK_GAP", 0.001), self.assertRaises(b.BridgeError):
            self.on(fake, "soap2d")
        self.assertEqual(fake.gets, b.Effect.READBACK_TRIES + 1)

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
                self.connected = True

            def start(self):
                self.ready.set()
                self.task = asyncio.create_task(asyncio.sleep(60))

            async def close(self, timeout=None):
                self.task.cancel()

        class FakeEffect(b.Effect):
            async def on(self):
                self.touched = True
                return True

            async def off(self, timeout=None):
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
                mock.patch.object(b, "ensure_strip", lambda: None), \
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
