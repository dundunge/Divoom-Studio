"""收尾竞态 / 失败判定的离线回归：停止期间不重开效果、关效果要回读确认、选音要核对序号和名字、
推流"连上就断"不能无限重连、本机异常不当蓝牙断线、缺配置目录先建。
LedFx REST / websocket / BLE 全是假的替身（响应格式照 LedFx 源码 api/audio_devices.py、
api/virtual_effects.py），不开端口、不碰真实服务。"""
import asyncio
import contextlib
import http.client
import io
import time
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ledfx_bridge as b  # noqa: E402
from bridge_core import DDP, StopFlag  # noqa: E402
from bridge_hooks import HookProxy, StatusBoard  # noqa: E402
from panel_hooks import Hooks  # noqa: E402

WEB = "WEB AUDIO: divoom-audiotap"


def offline_api(*a, **k):
    """测试基类默认的 LedFx REST：一律拒绝，保证没打桩的路径（如后台效果巡检）绝不连到真实 8888。"""
    raise ConnectionRefusedError(61, "单测禁止连真实 LedFx")


class FakeLedFx:
    """最小的 LedFx REST：virtual 效果开关 + 音频输入列表。"""

    def __init__(self, devices=None, put_status="success", active_after_put=None,
                 delete_status="success", delete_clears=True, transition_gets=0):
        self.effect = {"type": "noise2d", "config": {"speed": 3}}
        self.transition_gets = transition_gets    # DELETE 后这么多次 GET 仍是 effect={} + active=True（LedFx 过渡期）
        self.in_transition = 0
        self.devices = devices if devices is not None else {"0": "Core Audio: MacBook 麦克风", "3": WEB}
        self.active = (0, self.devices.get("0", ""))
        self.put_status, self.active_after_put = put_status, active_after_put
        self.delete_status, self.delete_clears = delete_status, delete_clears
        self.calls = []

    def __call__(self, method, path, body=None, timeout=5):
        self.calls.append((method, path))
        if path == "/audio/devices":
            if method == "GET":
                return {"active_device_index": self.active[0], "active_device_name": self.active[1],
                        "devices": dict(self.devices)}
            if self.put_status != "success":
                return {"status": "failed", "payload": {"type": "error",
                                                        "reason": f"Invalid device index [{body['audio_device']}]"}}
            idx = body["audio_device"]
            self.active = self.active_after_put or (idx, self.devices.get(str(idx), ""))
            return {"status": "success"}
        if path == "/virtuals/divoom":
            active = bool(self.effect) or self.in_transition > 0
            self.in_transition = max(0, self.in_transition - 1)
            return {"divoom": {"effect": dict(self.effect), "active": active}}
        if path == "/virtuals/divoom/effects":
            if method == "POST":
                self.effect = {"type": body["type"], "config": body.get("config", {})}
                return {"status": "success", "effect": dict(self.effect)}
            if self.delete_status != "success":
                return {"status": "failed", "payload": {"type": "error", "reason": "boom"}}
            if self.delete_clears:
                self.effect = {}
                self.in_transition = self.transition_gets
            return {"status": "success", "effect": {}}
        raise AssertionError(path)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.said = []
        for p in (mock.patch.object(b, "say", self.said.append),
                  mock.patch.object(b, "CFG_DIR", self.tmp.name),
                  mock.patch.object(b, "api", offline_api),
                  mock.patch.object(b, "LAST_EFFECT", os.path.join(self.tmp.name, "last.json")),
                  mock.patch.object(b, "OWNER", b.OwnerRecord(os.path.join(self.tmp.name, "o.json"))),
                  mock.patch.object(b, "set_seq_wrap_mode", lambda *a: None),
                  mock.patch.object(b.time, "sleep", lambda s: None)):
            p.start()
            self.addCleanup(p.stop)


# ---------------- P0-1：停止期间不重开效果 ----------------
class EffectStopRaceTests(Base):
    def test_on_refused_once_stopping(self):
        fake = FakeLedFx()

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            e = b.Effect("divoom", None, ("soap2d", {}), stop=stop)
            stop.request("测试停止")
            return await e.on()
        with mock.patch.object(b, "api", fake):
            self.assertIs(asyncio.run(go()), False)
        self.assertNotIn(("POST", "/virtuals/divoom/effects"), fake.calls)

    def test_on_back_waiting_behind_cleanup_off_does_not_reopen(self):
        """重连的 on_back 卡在锁上 → 收尾关效果 → on_back 拿到锁：已在退出，不能再 POST。"""
        fake = FakeLedFx()

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            e = b.Effect("divoom", None, ("soap2d", {}), stop=stop)
            await e.lock.acquire()                # 模拟收尾正持锁关效果
            back = asyncio.create_task(e.on())
            await asyncio.sleep(0.05)
            stop.request("用户停止")
            e.lock.release()
            await e.off()
            return await back
        with mock.patch.object(b, "api", fake):
            self.assertIs(asyncio.run(go()), False)
        self.assertEqual(fake.effect, {})
        self.assertNotIn("POST", [m for m, _ in fake.calls])

    def test_default_effect_still_opens_without_stop(self):
        fake = FakeLedFx()
        with mock.patch.object(b, "api", fake):
            self.assertIs(asyncio.run(b.Effect("divoom", "soap2d").on()), True)
        self.assertEqual(fake.effect["type"], "soap2d")


# ---------------- P0-2：关效果要明确结果 + 回读 ----------------
class VirtualClock:
    """替换 ledfx_bridge.time：sleep 只拨快虚拟时钟，monotonic 读它。"""

    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += max(0.0, s)

    def strftime(self, *a):
        return time.strftime(*a)


class CloseEffectTests(Base):
    def test_success_verified_by_readback(self):
        fake = FakeLedFx()
        with mock.patch.object(b, "api", fake):
            cur, ok = b.close_effect("divoom")
        self.assertTrue(ok)
        self.assertEqual(cur, ("noise2d", {"speed": 3}))
        self.assertEqual([m for m, _ in fake.calls], ["GET", "DELETE", "GET"])

    def test_http200_status_failed_is_failure(self):
        fake = FakeLedFx(delete_status="failed")
        with mock.patch.object(b, "api", fake):
            _, ok = b.close_effect("divoom")
        self.assertFalse(ok)
        self.assertEqual([m for m, _ in fake.calls].count("DELETE"), 2)

    def test_readback_still_on_is_failure(self):
        fake = FakeLedFx(delete_clears=False)
        with mock.patch.object(b, "api", fake):
            self.assertFalse(b.close_effect("divoom")[1])

    def test_effect_off_returns_result_and_keeps_resume(self):
        fake = FakeLedFx(delete_clears=False)

        async def go():
            e = b.Effect("divoom")
            return await e.off(), e.resume
        with mock.patch.object(b, "api", fake):
            ok, resume = asyncio.run(go())
        self.assertFalse(ok)
        self.assertEqual(resume, ("noise2d", {"speed": 3}))

    def test_transition_polled_until_inactive(self):
        fake = FakeLedFx(transition_gets=2)
        with mock.patch.object(b, "api", fake):
            _, ok = b.close_effect("divoom")
        self.assertTrue(ok)
        self.assertEqual([m for m, _ in fake.calls], ["GET", "DELETE", "GET", "GET", "GET"])

    def test_transition_never_ends_is_failure_and_bounded(self):
        fake = FakeLedFx(transition_gets=10 ** 6)
        with mock.patch.object(b, "api", fake):
            _, ok = b.close_effect("divoom")
        self.assertFalse(ok)
        self.assertLess(len(fake.calls), 70)                         # 只 1 次 DELETE + 有界轮询

    def test_timeouts_capped_by_deadline(self):
        seen = []

        def api(method, path, body=None, timeout=5):
            seen.append(timeout)
            raise TimeoutError("卡住")
        with mock.patch.object(b, "api", api):
            t = time.monotonic()
            _, ok = b.close_effect("divoom", deadline=time.monotonic() + 0.4)
        self.assertFalse(ok)
        self.assertTrue(seen and all(x <= 0.4 for x in seen), seen)
        self.assertLess(time.monotonic() - t, 1)

    def test_incomplete_read_is_retried_not_raised(self):
        n = []
        fake = FakeLedFx()

        def api(method, path, body=None, timeout=5):
            if method == "DELETE" and not n:
                n.append(1)
                raise http.client.IncompleteRead(b"{")
            return fake(method, path, body, timeout)
        with mock.patch.object(b, "api", api):
            _, ok = b.close_effect("divoom")
        self.assertTrue(ok)

    def test_last_effect_written_atomically(self):
        with mock.patch.object(b, "api", FakeLedFx()):
            b.close_effect("divoom")
        with open(b.LAST_EFFECT, encoding="utf-8") as fp:
            self.assertEqual(fp.read(), '{"type": "noise2d"}')
        self.assertEqual([f for f in os.listdir(self.tmp.name) if f.endswith(".tmp")], [])

    def fade(self, seconds, active_field=True, deadline=None):
        """真实过渡：DELETE 后 seconds 秒内 effect={} + active=True（虚拟时钟加速，不真等）。"""
        clock = VirtualClock()
        calls = []
        state = {"effect": {"type": "noise2d", "config": {}}, "deleted": None}

        def api(method, path, body=None, timeout=5):
            calls.append(method)
            if method == "DELETE":
                state["effect"], state["deleted"] = {}, clock.t
                return {"status": "success", "effect": {}}
            v = {"effect": dict(state["effect"])}
            if active_field:
                fading = state["deleted"] is not None and clock.t - state["deleted"] < seconds
                v["active"] = bool(state["effect"]) or fading
            return {"divoom": v}
        with mock.patch.object(b, "api", api), mock.patch.object(b, "time", clock):
            _, ok = b.close_effect("divoom", deadline=None if deadline is None else clock.t + deadline)
        return ok, calls, clock

    def test_long_transitions_wait_without_redelete(self):
        for secs in (3.0, 5.0):
            ok, calls, clock = self.fade(secs)
            self.assertTrue(ok, secs)
            self.assertEqual(calls.count("DELETE"), 1, secs)            # 过渡中绝不重发 DELETE
            self.assertGreaterEqual(clock.t, secs)                       # 真等到过渡结束

    def test_transition_longer_than_budget_fails_with_single_delete(self):
        ok, calls, _ = self.fade(5.0, deadline=2.0)
        self.assertFalse(ok)
        self.assertEqual(calls.count("DELETE"), 1)

    def test_second_close_during_transition_sends_no_delete(self):
        """前一次补关 2.5 秒就超时，5 秒过渡还没完；下一次进来首读已是 effect={} + active=True：
        0 次 DELETE（重发会重置过渡计时），直接轮询等到 active=False。"""
        clock = VirtualClock()
        calls = []
        state = {"effect": {"type": "noise2d", "config": {}}, "deleted": None}

        def api(method, path, body=None, timeout=5):
            calls.append(method)
            if method == "DELETE":
                state["effect"], state["deleted"] = {}, clock.t
                return {"status": "success", "effect": {}}
            fading = state["deleted"] is not None and clock.t - state["deleted"] < 5.0
            return {"divoom": {"effect": dict(state["effect"]), "active": bool(state["effect"]) or fading}}
        with mock.patch.object(b, "api", api), mock.patch.object(b, "time", clock):
            _, first = b.close_effect("divoom", 1, True, False, clock.t + 2.5)
            n = calls.count("DELETE")
            cur, second = b.close_effect("divoom")
        self.assertFalse(first)
        self.assertEqual(n, 1)
        self.assertTrue(second)
        self.assertEqual(calls.count("DELETE"), 1)                   # 第二次一次都没发
        self.assertIsNone(cur)

    def test_missing_active_field_not_confirmed(self):
        ok, calls, _ = self.fade(0.0, active_field=False)
        self.assertFalse(ok)
        self.assertEqual(calls.count("DELETE"), 1)

    def test_stop_effect_legacy_return(self):
        with mock.patch.object(b, "api", FakeLedFx()):
            self.assertEqual(b.stop_effect("divoom"), ("noise2d", {"speed": 3}))


class CleanupOnCloseFailureTests(Base):
    def parts(self, off_result=None, off_exc=None):
        order = []

        class Eff:
            touched = True

            def mark_audio_down(self):
                order.append("down")

            async def off(self, timeout=None):
                order.append("effect")
                if off_exc:
                    raise off_exc
                return off_result

        class Aud:
            result = None

            async def close(self, timeout=None):
                order.append("audio")
                return self.result

        class Tr:
            def close(self):
                order.append("ddp")

        class Own:
            alive_after = False

            def stop(self, timeout):
                order.append("ledfx")

            def alive(self):
                return self.alive_after
        return order, Eff(), Aud(), Tr(), Own()

    def test_audio_close_failure_makes_cleanup_false(self):
        order, eff, aud, tr, own = self.parts(off_result=True)
        aud.result = False
        self.assertIs(asyncio.run(b.cleanup(None, eff, aud, tr, own)), False)
        self.assertTrue(any("audiotap 没停干净" in s for s in self.said))

    def test_budget_reserves_time_for_audio(self):
        """前面步骤卡死也要给停音频留足 AUDIO_RESERVE 秒，总时长不超预算太多。"""
        order, eff, aud, tr, own = self.parts(off_result=True)
        got = []

        async def hang(timeout=None):
            order.append("effect")
            await asyncio.sleep(60)
        eff.off = hang

        async def close(timeout=None):
            got.append(timeout)
            order.append("audio")
        aud.close = close
        t = time.monotonic()
        asyncio.run(b.cleanup(None, eff, aud, tr, own, budget=3.0))
        self.assertLess(time.monotonic() - t, 4.5)
        self.assertGreaterEqual(got[0], b.AUDIO_RESERVE)

    def test_owned_ledfx_survives_stop_keeps_record(self):
        with open(b.OWNER.path, "w", encoding="utf-8") as fp:
            fp.write('{"pid": 1}')
        order, eff, aud, tr, own = self.parts(off_result=True)
        own.alive_after = True
        self.assertIs(asyncio.run(b.cleanup(None, eff, aud, tr, own)), False)
        self.assertEqual(order, ["down", "effect", "ledfx", "audio", "ddp", "ledfx"])   # 断流后再补关一次
        self.assertTrue(os.path.exists(b.OWNER.path))             # 进程还在：不清记录，下次启动接管
        self.assertEqual(sum("【收尾错误】" in s for s in self.said), 2)

    def test_owned_ledfx_killed_before_stream_stops(self):
        for kw in ({"off_result": False}, {"off_exc": TimeoutError()}, {"off_exc": OSError("没了")}):
            order, eff, aud, tr, own = self.parts(**kw)
            asyncio.run(b.cleanup(None, eff, aud, tr, own))
            self.assertEqual(order, ["down", "effect", "ledfx", "audio", "ddp"], kw)

    def test_external_ledfx_reports_error(self):
        order, eff, aud, tr, _ = self.parts(off_result=False)
        self.assertIs(asyncio.run(b.cleanup(None, eff, aud, tr, None)), False)
        self.assertEqual(order, ["down", "effect", "audio", "ddp"])
        self.assertTrue(any("【收尾错误】" in s for s in self.said))

    def test_confirmed_close_still_stops_ledfx_before_stream(self):
        order, eff, aud, tr, own = self.parts(off_result=True)
        self.assertIs(asyncio.run(b.cleanup(None, eff, aud, tr, own)), True)
        self.assertEqual(order, ["down", "effect", "ledfx", "audio", "ddp"])
        self.assertFalse(any("【收尾错误】" in s for s in self.said))


class RunExitCodeTests(Base):
    def run_bridge(self, off_result, connected=True):
        opened = []

        class FakeAudio:
            def __init__(self, stop, *a, **k):
                self.stop, self.ready, self.connected = stop, asyncio.Event(), connected

            def start(self):
                async def life():
                    self.ready.set()
                    await asyncio.sleep(0.05)
                    self.stop.request("测试停止", log=lambda *_: None)
                    await asyncio.sleep(10)
                self.task = asyncio.create_task(life())

            async def close(self, timeout=None):
                self.task.cancel()

        class FakeEffect(b.Effect):
            async def on(self):
                opened.append(1)
                self.touched = True
                return True

            async def off(self, timeout=6.0):
                self.unclosed = ["源灯条"]
                return off_result

        async def endpoint(self, factory, **kw):
            factory()
            return mock.Mock(), None

        async def disp(ddp, stop, *a, **k):            # 随停止结束，不拖 finish_task 的 5 秒
            await stop.wait()
        with mock.patch.object(b, "launch_ledfx", mock.AsyncMock(return_value=None)), \
                mock.patch.object(b, "ensure_device", lambda: "divoom"), \
                mock.patch.object(b, "ensure_strip", lambda: None), \
                mock.patch.object(b, "saved_effect", lambda: (None, {})), \
                mock.patch.object(b, "AudioLink", FakeAudio), \
                mock.patch.object(b, "Effect", FakeEffect), \
                mock.patch.object(b, "display_task", disp), \
                mock.patch.object(asyncio.BaseEventLoop, "create_datagram_endpoint", endpoint):
            code = asyncio.run(b.run(b.parse_args(["--no-ble"]), HookProxy(None)))
        return code, opened

    def test_external_close_failure_exits_nonzero(self):
        code, _ = self.run_bridge(False)
        self.assertEqual(code, b.EXIT_ERROR)
        self.assertTrue(any("【收尾错误】" in s and "源灯条" in s for s in self.said))

    def test_confirmed_close_exits_zero(self):
        self.assertEqual(self.run_bridge(True)[0], 0)

    def test_no_first_on_when_stream_dropped_at_ready(self):
        _, opened = self.run_bridge(True, connected=False)
        self.assertEqual(opened, [])


class CleanupDeadlineTests(Base):
    """收尾总预算从第一次 stop.request() 算起；audiotap 真没死要如实报失败。"""

    def test_stop_flag_records_first_request(self):
        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            self.assertIsNone(stop.requested_at)
            t = time.monotonic()
            stop.request("一", log=lambda *_: None)
            first = stop.requested_at
            await asyncio.sleep(0.02)
            stop.request("二", log=lambda *_: None)
            return t, first, stop.requested_at
        t, first, again = asyncio.run(go())
        self.assertGreaterEqual(first, t)
        self.assertEqual(first, again)                                # 只记第一次
        stop = StopFlag()
        loop = asyncio.new_event_loop()
        stop.bind(loop)
        loop.close()
        stop.request_threadsafe("循环已关")
        self.assertIsNotNone(stop.requested_at)

    def run_hanging(self, started):
        seen = {}

        class Eff:
            touched = True

            def mark_audio_down(self):
                pass

            async def off(self, timeout=None):
                seen["off"] = timeout
                await asyncio.sleep(60)

        class Aud:
            async def close(self, timeout=None):
                seen["audio"] = timeout
                return True
        t = time.monotonic()
        asyncio.run(b.cleanup(None, Eff(), Aud(), None, None, started=started))
        return time.monotonic() - t, seen

    def test_budget_counts_time_since_first_stop(self):
        took, seen = self.run_hanging(started=time.monotonic() - 12.0)   # 进收尾前已经耗了 12 秒
        self.assertLessEqual(seen["off"], 16.0 - 12.0 - b.AUDIO_RESERVE)
        self.assertGreaterEqual(seen["audio"], b.AUDIO_RESERVE)
        self.assertLess(took, 3.5)

    def test_audio_close_false_when_child_survives(self):
        class Undead:
            """真子进程的样子（有 poll），但 reap 后还活着。没有 pid：reap 只会 terminate 它。"""
            terminated = 0

            def poll(self):
                return None

            def terminate(self):
                self.terminated += 1

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            link = b.AudioLink(stop, StatusBoard(lambda s: None), HookProxy(None))
            link.proc = Undead()
            alone = await link.close(1.0)
            link2 = b.AudioLink(stop, StatusBoard(lambda s: None), HookProxy(None))
            link2.proc = Undead()
            whole = await b.cleanup(None, None, link2, None, None)
            return alone, whole, link.proc.terminated
        alone, whole, n = asyncio.run(go())
        self.assertIs(alone, False)
        self.assertIs(whole, False)
        self.assertGreaterEqual(n, 1)
        self.assertTrue(any("还活着" in s for s in self.said))


class StartupStopTests(Base):
    """启动途中收到停止：后面的步骤一概不做，绝不起 audiotap；收尾失败的退出码照样带回来。"""

    def run_startup(self, owned=None, stop_in="ensure_device"):
        flags, started = [], []

        class Flag(StopFlag):
            def __init__(self):
                super().__init__()
                flags.append(self)

        def stopper(name, ret):
            def fn(*a, **k):
                if name == stop_in:
                    flags[0].request("测试：启动中停止", log=lambda *_: None)
                return ret
            return fn

        class NoAudio:
            def __init__(self, *a, **k):
                started.append("constructed")

            def start(self):
                started.append("start")

        async def launch():
            if stop_in == "launch":
                flags[0].request("测试：启动中停止", log=lambda *_: None)
            return owned
        with mock.patch.object(b, "StopFlag", Flag), \
                mock.patch.object(b, "launch_ledfx", launch), \
                mock.patch.object(b, "ensure_device", stopper("ensure_device", "divoom")), \
                mock.patch.object(b, "ensure_strip", stopper("ensure_strip", None)), \
                mock.patch.object(b, "saved_effect", lambda: (None, {})), \
                mock.patch.object(b, "AudioLink", NoAudio):
            code = asyncio.run(b.run(b.parse_args(["--no-ble"]), HookProxy(None)))
        return code, started

    def test_stop_during_startup_never_starts_audio(self):
        for where in ("launch", "ensure_device", "ensure_strip"):
            code, started = self.run_startup(stop_in=where)
            self.assertEqual(started, [], where)
            self.assertEqual(code, 0, where)

    def test_stuck_owned_ledfx_gives_nonzero_exit(self):
        class Stuck:
            popen = None

            def alive(self):
                return True

            def stop(self, timeout=5.0):
                pass
        code, started = self.run_startup(owned=Stuck())
        self.assertEqual(started, [])
        self.assertEqual(code, b.EXIT_ERROR)
        self.assertTrue(any("【收尾错误】" in s for s in self.said))


class StartEffectStopTests(Base):
    """启动阶段 effect.on() 被慢 HTTP 卡死时收到停止：短时间内进收尾、照样回收 audiotap、关自有 LedFx / 报错。"""

    def run_stuck(self, owned=None):
        order, flags = [], []

        class Flag(StopFlag):
            def __init__(self):
                super().__init__()
                flags.append(self)

        class FakeAudio:
            def __init__(self, stop, *a, **k):
                self.stop, self.ready, self.connected = stop, asyncio.Event(), True

            def start(self):
                self.ready.set()
                self.task = asyncio.create_task(asyncio.sleep(60))
                asyncio.get_running_loop().call_later(
                    0.2, self.stop.request, "测试：开效果卡住时停止", 0, lambda *_: None)

            async def close(self, timeout=None):
                order.append("audio")
                self.task.cancel()
                return True

        class StuckEffect(b.Effect):
            async def on(self):
                order.append("on")
                await asyncio.sleep(60)            # 慢 HTTP：永远不回来

            async def off(self, timeout=None):
                order.append("off")
                return False                       # 没确认关掉

        async def endpoint(self, factory, **kw):
            factory()
            return mock.Mock(close=lambda: order.append("ddp")), None
        with mock.patch.object(b, "StopFlag", Flag), \
                mock.patch.object(b, "launch_ledfx", mock.AsyncMock(return_value=owned)), \
                mock.patch.object(b, "ensure_device", lambda: "divoom"), \
                mock.patch.object(b, "ensure_strip", lambda: None), \
                mock.patch.object(b, "saved_effect", lambda: (None, {})), \
                mock.patch.object(b, "AudioLink", FakeAudio), \
                mock.patch.object(b, "Effect", StuckEffect), \
                mock.patch.object(asyncio.BaseEventLoop, "create_datagram_endpoint", endpoint):
            t = time.monotonic()
            code = asyncio.run(b.run(b.parse_args(["--no-ble"]), HookProxy(None)))
        return code, order, time.monotonic() - t

    def test_external_ledfx_stuck_on_exits_nonzero_and_reaps_audio(self):
        code, order, took = self.run_stuck()
        self.assertLess(took, 6.0)                                   # 宽限 ≤3 秒后就进收尾，不卡死
        self.assertEqual(order[:2], ["on", "off"])                    # 卡住的 on 也算 touched：收尾去关
        self.assertIn("audio", order)
        self.assertEqual(code, b.EXIT_ERROR)                          # 效果没确认关掉 → 非零退出
        self.assertTrue(any("开效果还卡着" in s for s in self.said))

    def test_owned_ledfx_stuck_on_stops_ledfx_before_audio(self):
        stopped = []

        class Own:
            popen = None

            def alive(self):
                return not stopped

            def stop(self, timeout=5.0):
                stopped.append(1)
        code, order, took = self.run_stuck(owned=Own())
        self.assertLess(took, 6.0)
        self.assertEqual(stopped, [1])
        self.assertIn("audio", order)
        self.assertEqual(code, 0)


class LatePostTests(Base):
    """启动 POST 真卡在后台线程（threading.Event，取消协程也停不了它）时收到停止：
    宽限后立刻收尾、回收 audiotap、绝不宣告已关；迟到的 POST 返回后线程里自动补关，最后没有残留效果。"""

    def run_late(self, owned=None):
        gate = threading.Event()
        log = []
        state = {"effect": {}}

        def api(method, path, body=None, timeout=5):
            if path == "/virtuals/divoom/effects" and method == "POST":
                log.append("POST 发出")
                gate.wait(20)                      # 慢 HTTP：真线程阻塞
                state["effect"] = {"type": body["type"], "config": body.get("config", {})}
                log.append("POST 生效")
                return {"status": "success", "effect": dict(state["effect"])}
            if path == "/virtuals/divoom/effects" and method == "DELETE":
                state["effect"] = {}
                log.append("DELETE")
                return {"status": "success", "effect": {}}
            if path == "/virtuals/divoom":
                return {"divoom": {"effect": dict(state["effect"]), "active": bool(state["effect"])}}
            raise ConnectionRefusedError(61, "离线")

        class FakeAudio:
            def __init__(self, stop, *a, **k):
                self.stop, self.ready, self.connected = stop, asyncio.Event(), True

            def start(self):
                self.ready.set()
                self.task = asyncio.create_task(asyncio.sleep(60))
                asyncio.get_running_loop().call_later(
                    0.2, self.stop.request, "测试：POST 卡住时停止", 0, lambda *_: None)

            async def close(self, timeout=None):
                log.append("audio")
                self.task.cancel()
                threading.Timer(0.3, gate.set).start()   # 收尾回收 audiotap 之后，迟到的 POST 才返回
                return True

        async def endpoint(self, factory, **kw):
            factory()
            return mock.Mock(), None
        with mock.patch.object(b, "api", api), \
                mock.patch.object(b, "launch_ledfx", mock.AsyncMock(return_value=owned)), \
                mock.patch.object(b, "ensure_device", lambda: "divoom"), \
                mock.patch.object(b, "ensure_strip", lambda: None), \
                mock.patch.object(b, "saved_effect", lambda: ("soap2d", {"speed": 1})), \
                mock.patch.object(b, "AudioLink", FakeAudio), \
                mock.patch.object(asyncio.BaseEventLoop, "create_datagram_endpoint", endpoint):
            t = time.monotonic()
            code = asyncio.run(b.run(b.parse_args(["--no-ble"]), HookProxy(None)))
            took_to_audio = time.monotonic() - t
            for _ in range(100):                   # 等迟到线程里的补关做完
                if log[-1:] == ["DELETE"] and "POST 生效" in log:
                    break
                time.sleep(0.05)
        return code, log, state, took_to_audio

    def test_external_late_post_never_reported_closed_and_is_compensated(self):
        code, log, state, took = self.run_late()
        self.assertLess(took, 8.0)
        self.assertIn("audio", log)
        self.assertLess(log.index("audio"), log.index("POST 生效"))   # 先回收了 audiotap，POST 才迟到
        self.assertEqual(code, b.EXIT_ERROR)                          # 有在途写：绝不宣告关闭成功
        self.assertTrue(any("【收尾错误】" in s and "在途" in s for s in self.said))
        self.assertGreater(log.index("DELETE", log.index("POST 生效")), log.index("POST 生效"))  # 迟到后线程内补关
        self.assertEqual(state["effect"], {})                         # 最终没有残留效果

    def late_api(self, post_raises=None, delete_fails=lambda: False):
        """POST 在 LedFx 生效的同时推流断了（作废代次）；post_raises = 生效后读回包时抛的异常。"""
        log, state, box = [], {"effect": {}}, {}

        def api(method, path, body=None, timeout=5):
            if method == "POST":
                state["effect"] = {"type": body["type"], "config": body.get("config", {})}
                log.append("POST 生效")
                box["e"].mark_audio_down()          # 回包到达前断流 / 要退出
                if post_raises:
                    raise post_raises
                return {"status": "success", "effect": dict(state["effect"])}
            if method == "DELETE":
                log.append("DELETE")
                if delete_fails():
                    return {"status": "failed", "payload": {"type": "error", "reason": "忙"}}
                state["effect"] = {}
                return {"status": "success", "effect": {}}
            return {"divoom": {"effect": dict(state["effect"]), "active": bool(state["effect"])}}
        return api, log, state, box

    def test_late_post_read_error_still_compensated(self):
        for err in (http.client.IncompleteRead(b"{"), TimeoutError("读回包超时")):
            api, log, state, box = self.late_api(post_raises=err)

            async def go():
                e = box["e"] = b.Effect("divoom", None, ("soap2d", {}))
                with self.assertRaises(type(err)):
                    await e.on()
                return e
            with mock.patch.object(b, "api", api):
                e = asyncio.run(go())
            self.assertEqual(log, ["POST 生效", "DELETE"], err)       # 抛异常也在线程里补关了
            self.assertEqual(state["effect"], {}, err)                 # 没有残留效果
            self.assertEqual(e._inflight_writes, 0)

    def test_failed_compensation_blocks_off_success(self):
        failing = [True]
        api, log, state, box = self.late_api(delete_fails=lambda: failing[0])

        async def go():
            e = box["e"] = b.Effect("divoom", None, ("soap2d", {}))
            opened = await e.on()
            first = await e.off()                                     # DELETE 还在失败：亲自也关不掉
            reason = list(e.unclosed)
            failing[0] = False
            second = await e.off()                                    # 这次亲自确认关掉了：才算干净
            return opened, first, reason, second, e
        with mock.patch.object(b, "api", api):
            opened, first, reason, second, e = asyncio.run(go())
        self.assertIs(opened, False)
        self.assertEqual(e._late_fail_seq, 1)
        self.assertIs(first, False)
        self.assertIn("迟到的开效果请求", reason)
        self.assertIs(second, True)
        self.assertEqual(e._late_failed, set())
        self.assertEqual(state["effect"], {})

    def test_failure_during_off_blocks_success(self):
        """off() 进行期间有迟到写补关失败（序号变了）：即使自己关成功也不报 True。"""
        api, _, _, _ = self.late_api()

        async def go():
            e = b.Effect("divoom", None, ("soap2d", {}))
            real = b.close_effect

            def close(*a, **k):
                with e._write_lock:
                    e._late_fail_seq += 1
                    e._late_failed.add("divoom")
                return real(*a, **k)
            with mock.patch.object(b, "close_effect", close):
                return await e.off()
        with mock.patch.object(b, "api", api):
            self.assertIs(asyncio.run(go()), False)

    def test_owned_late_post_forces_ledfx_stop(self):
        stopped = []

        class Own:
            popen = None

            def alive(self):
                return not stopped

            def stop(self, timeout=5.0):
                stopped.append(1)
        code, log, state, _ = self.run_late(owned=Own())
        self.assertEqual(stopped, [1])
        self.assertTrue(any("效果没能确认关掉，先关本桥接拉起的 LedFx" in s for s in self.said))
        self.assertEqual(state["effect"], {})


class AudioCloseTests(Base):
    def test_close_reports_stuck_reader(self):
        gate = threading.Event()

        class StuckTap:
            def __init__(self):
                self.stdout = self

            def read(self, n):
                gate.wait(5)                       # 不理 terminate，一直卡在 read
                return b""

            def terminate(self):
                pass

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            link = b.AudioLink(stop, StatusBoard(lambda s: None), HookProxy(None), open_tap=StuckTap)
            link.loop = asyncio.get_running_loop()
            link.thread = threading.Thread(target=link._reader, daemon=True)
            link.thread.start()
            await asyncio.sleep(0.05)
            t = time.monotonic()
            ok = await link.close(0.6)
            took = time.monotonic() - t
            gate.set()
            link.thread.join(2)
            return ok, took
        ok, took = asyncio.run(go())
        self.assertIs(ok, False)
        self.assertLess(took, 2.0)

    def test_close_clean_returns_true(self):
        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            link = b.AudioLink(stop, StatusBoard(lambda s: None), HookProxy(None), open_tap=FakeTap)
            link.loop = asyncio.get_running_loop()
            link.thread = threading.Thread(target=link._reader, daemon=True)
            link.thread.start()
            await asyncio.sleep(0.05)
            return await link.close(2.0)
        self.assertIs(asyncio.run(go()), True)


class AudioLinkDownTests(Base):
    """断流时先 on_down（作废开灯条）再 on_lost；正在退出时断流不关不重连；关效果没确认要再试。"""

    def run_link(self, plan, lost_results, trigger, ledfx_alive=None):
        events, made = [], []

        class WS(FlakyWS):
            def __init__(self):
                super().__init__()
                self.gone = asyncio.Event()

            async def __anext__(self):
                await self.gone.wait()
                raise StopAsyncIteration

        @contextlib.asynccontextmanager
        async def connect():
            if (plan.pop(0) if plan else "refuse") == "refuse":
                raise ConnectionRefusedError(61, "Connection refused")
            ws = WS()
            made.append(ws)
            yield ws

        async def lost():
            events.append("lost")
            return lost_results.pop(0) if lost_results else True

        async def back():
            events.append("back")

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            link = b.AudioLink(stop, StatusBoard(lambda s: None), HookProxy(None), "balanced", None,
                               on_lost=lost, on_back=back, connect_ws=connect, open_tap=FakeTap,
                               on_up=lambda: events.append("up"), on_down=lambda: events.append("down"),
                               ledfx_alive=ledfx_alive)
            link.start()
            await asyncio.wait_for(link.ready.wait(), 3)
            await trigger(stop, made, events, link)
            await link.close()
            link.stopped = stop
            return link
        with mock.patch.object(b, "select_audio", lambda: True), \
                mock.patch.object(b, "backoff", lambda *a, **k: 0.01):
            link = asyncio.run(go())
        return events, made, link

    def test_drop_while_stopping_is_quiet(self):
        async def trig(stop, made, events, link):
            stop.request("用户停止", log=lambda *_: None)
            made[0].gone.set()
            await asyncio.sleep(0.2)
        events, made, link = self.run_link(["ok", "ok"], [], trig)
        self.assertEqual(events, ["up", "down"])
        self.assertEqual(len(made), 1)                            # 没重连
        self.assertFalse(link.connected)
        self.assertFalse(any("推流断了" in s for s in self.said))

    def test_reconnect_ok_but_unconfirmed_closes_before_reopen(self):
        async def trig(stop, made, events, link):
            made[0].gone.set()
            for _ in range(100):
                if "back" in events:
                    break
                await asyncio.sleep(0.02)
        events, *_ = self.run_link(["ok", "ok"], [False, True], trig)
        i = events.index("back")
        self.assertEqual(events[:i + 1], ["up", "down", "lost", "lost", "up", "back"])   # 先补关确认，再重开

    def test_reconnect_reclose_retried_then_reopens(self):
        """重连后第 1 次补关失败、第 2 次成功：确认干净后恢复 on_back()。"""
        async def trig(stop, made, events, link):
            made[0].gone.set()
            for _ in range(100):
                if "back" in events:
                    break
                await asyncio.sleep(0.02)
        events, _, link = self.run_link(["ok", "ok"], [False, False, True], trig)
        i = events.index("back")
        self.assertEqual(events[:i + 1], ["up", "down", "lost", "lost", "lost", "up", "back"])
        self.assertFalse(link.stopped.is_set())

    def test_reconnect_reclose_keeps_failing_exits(self):
        """重连后补关一直确认不了：报错退出，绝不清掉错误后黑屏空跑。"""
        async def trig(stop, made, events, link):
            made[0].gone.set()
            await asyncio.wait_for(stop.wait(), 5)
        events, made, link = self.run_link(["ok", "ok"], [False] * 10, trig)
        self.assertEqual(link.stopped.code, b.EXIT_AUDIO)
        self.assertIn("重连后仍无法确认关闭旧效果", link.stopped.reason)
        self.assertNotIn("back", events)
        self.assertEqual(events.count("lost"), 1 + b.AudioLink.RECLOSE_TRIES)
        self.assertEqual(events.count("up"), 1)                     # 没在新连接上报"连上"
        self.assertFalse(any("音频推流恢复了" in s for s in self.said))

    def test_ws_drop_during_on_back_invalidates_at_once(self):
        """on_back() 执行期间连接断了：on_down 立刻触发（代次作废），不在死连接上报告恢复成功。"""
        events, made = [], []

        class WS(FlakyWS):
            def __init__(self):
                super().__init__()
                self.gone = asyncio.Event()

            async def __anext__(self):
                await self.gone.wait()
                raise StopAsyncIteration
        plan = ["ok", "ok", "ok"]

        @contextlib.asynccontextmanager
        async def connect():
            if not plan:
                raise ConnectionRefusedError(61, "Connection refused")
            plan.pop(0)
            ws = WS()
            made.append(ws)
            yield ws

        async def lost():
            events.append("lost")
            return True

        async def back():
            events.append("back")
            if len(made) == 2:                     # 第二条连接：恢复期间又断了
                made[1].gone.set()
                await asyncio.sleep(0.05)
                events.append("back-end")
            return True

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            link = b.AudioLink(stop, StatusBoard(lambda s: None), HookProxy(None), "balanced", None,
                               on_lost=lost, on_back=back, connect_ws=connect, open_tap=FakeTap,
                               on_up=lambda: events.append("up"), on_down=lambda: events.append("down"))
            link.start()
            await asyncio.wait_for(link.ready.wait(), 3)
            made[0].gone.set()
            for _ in range(150):
                if len(made) == 3 and events.count("back") == 2:
                    break
                await asyncio.sleep(0.02)
            await link.close()
        with mock.patch.object(b, "select_audio", lambda: True), \
                mock.patch.object(b, "backoff", lambda *a, **k: 0.01):
            asyncio.run(go())
        i = events.index("back-end")
        self.assertEqual(events[i - 2:i + 1], ["back", "down", "back-end"])   # 断的当下就作废，不等 on_back 返回
        self.assertEqual(sum("音频推流恢复了" in s for s in self.said), 1)     # 只有第三条连接报恢复
        self.assertEqual(len(made), 3)

    def test_dead_ledfx_stops_reconnect_at_once(self):
        async def trig(stop, made, events, link):
            made[0].gone.set()
            await asyncio.wait_for(stop.wait(), 2)
        t = time.monotonic()
        events, made, link = self.run_link(["ok", "ok"], [], trig, ledfx_alive=lambda: False)
        self.assertLess(time.monotonic() - t, 2)
        self.assertEqual(link.stopped.code, b.EXIT_LEDFX)
        self.assertIn("LedFx 进程已退出", link.stopped.reason)
        self.assertEqual(len(made), 1)                            # 不白等重连
        self.assertNotIn("lost", events)

    def test_live_ledfx_keeps_reconnecting(self):
        async def trig(stop, made, events, link):
            made[0].gone.set()
            for _ in range(100):
                if len(made) == 2:
                    break
                await asyncio.sleep(0.02)
        _, made, link = self.run_link(["ok", "ok"], [], trig, ledfx_alive=lambda: True)
        self.assertEqual(len(made), 2)
        self.assertFalse(link.stopped.is_set())

    def test_unconfirmed_close_retried_before_reconnect(self):
        async def trig(stop, made, events, link):
            self.assertTrue(link.connected)
            made[0].gone.set()
            for _ in range(100):
                if "back" in events:
                    break
                await asyncio.sleep(0.02)
        events, *_ = self.run_link(["ok", "refuse", "ok"], [False, True], trig)
        self.assertEqual(events, ["up", "down", "lost", "lost", "up", "back", "down"])   # 末尾 down = close()
        self.assertTrue(any("【错误】断流后关效果没能确认" in s for s in self.said))


# ---------------- P0-3：选音要核对 status、序号和名字 ----------------
class SelectAudioTests(Base):
    def test_ok_when_index_and_name_match(self):
        fake = FakeLedFx()
        with mock.patch.object(b, "api", fake):
            self.assertTrue(b.select_audio())
        self.assertEqual(fake.active, (3, WEB))

    def test_put_rejected_with_http200(self):
        with mock.patch.object(b, "api", FakeLedFx(put_status="failed")):
            self.assertFalse(b.select_audio())

    def test_readback_index_or_name_mismatch(self):
        for after in ((0, "Core Audio: MacBook 麦克风"), (3, "Core Audio: MacBook 麦克风"), (4, WEB)):
            with mock.patch.object(b, "api", FakeLedFx(active_after_put=after)):
                self.assertFalse(b.select_audio(), after)

    def test_device_list_must_name_exactly(self):
        devs = {"0": "Core Audio: MacBook 麦克风", "5": "WEB AUDIO: divoom-audiotap-old"}
        fake = FakeLedFx(devices=devs)
        with mock.patch.object(b, "api", fake):
            self.assertFalse(b.select_audio())
        self.assertNotIn("PUT", [m for m, _ in fake.calls])

    def test_garbled_reply_is_false(self):
        with mock.patch.object(b, "api", lambda *a, **k: {"devices": None}):
            self.assertFalse(b.select_audio())


# ---------------- P1-4：推流"连上就断"有上限；面板音频错误分开管 ----------------
class FlakyWS:
    """连上、推出第一块音频后立刻断（"连上就断"）。"""

    def __init__(self):
        self.sent = []

    async def send_json(self, obj):
        self.sent.append(obj)

    def __aiter__(self):
        return self

    async def __anext__(self):
        while not any(m.get("type") == "audio_stream_data_v2" for m in self.sent):
            await asyncio.sleep(0.005)
        raise StopAsyncIteration


class FakeTap:
    def __init__(self):
        self.stdout, self.closed = self, False

    def read(self, n):
        import time
        time.sleep(0.005)
        return b"" if self.closed else b"\0" * n

    def terminate(self):
        self.closed = True


class AudioFlapTests(Base):
    def run_link(self, stable_s):
        events, made = [], []

        @contextlib.asynccontextmanager
        async def connect():
            ws = FlakyWS()
            made.append(ws)
            yield ws

        async def lost():
            events.append("lost")
            return True

        async def back():
            events.append("back")
            return True

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            link = b.AudioLink(stop, StatusBoard(lambda s: None), HookProxy(None), "balanced", None,
                               on_lost=lost, on_back=back, connect_ws=connect, open_tap=FakeTap)
            link.STABLE_S = stable_s
            link.start()
            ok = True
            try:
                await asyncio.wait_for(stop.wait(), 3)
            except TimeoutError:
                ok = False
            await link.close()
            return ok, stop
        with mock.patch.object(b, "select_audio", lambda: True), \
                mock.patch.object(b, "backoff", lambda *a, **k: 0.01):
            ok, stop = asyncio.run(go())
        return ok, stop, events, made

    def test_connect_then_drop_is_bounded(self):
        ok, stop, events, made = self.run_link(stable_s=30.0)
        self.assertTrue(ok, "连上就断必须在重试上限后放弃")
        self.assertEqual(stop.code, b.EXIT_AUDIO)
        self.assertEqual(len(made), b.AudioLink.WS_RETRIES + 1)
        self.assertEqual(events[:4], ["lost", "back", "lost", "back"])   # 每次重开后断了都要再关
        self.assertEqual(events[-1], "lost")

    def test_stable_stream_resets_counter(self):
        ok, _, events, made = self.run_link(stable_s=0.0)
        self.assertFalse(ok, "每次都稳定推流够久就不该判死")
        self.assertGreater(len(made), b.AudioLink.WS_RETRIES + 1)


class PanelAudioErrorTests(unittest.TestCase):
    def make(self):
        buf = io.StringIO()
        return Hooks(out=buf, enabled=True, ticker=False), buf

    @staticmethod
    def audio_words(buf):
        import json
        return [json.loads(ln[7:]).get("audio") for ln in buf.getvalue().splitlines()
                if "audio" in json.loads(ln[7:])]

    def test_local_capture_does_not_clear_ws_error(self):
        h, buf = self.make()
        h.status("connected")
        h.status("audio_error")
        for _ in range(20):
            h.audio(0.5)
        self.assertEqual(self.audio_words(buf)[-1], "error")

    def test_cleared_when_bridge_reports_recovered(self):
        h, buf = self.make()
        h.status("audio_error")
        h.audio(0.0)
        h.status("connected")
        self.assertEqual(self.audio_words(buf)[-1], "silent")

    def test_stopping_keeps_error(self):
        h, buf = self.make()
        h.status("audio_error")
        h.status("stopping")
        self.assertEqual(self.audio_words(buf)[-1], "error")


# ---------------- P1-5：本机异常不当蓝牙断线 ----------------
class LinkErrorTests(Base):
    def test_classify(self):
        class BleakError(Exception):
            pass
        for e in (EOFError(), TimeoutError(), OSError("x"), ConnectionResetError(),
                  RuntimeError("not connected"), BleakError("gatt")):
            self.assertTrue(b.link_error(e), e)
        for e in (ValueError("expected 256 pixels"), TypeError(), KeyError("x"),
                  RuntimeError("other"), ZeroDivisionError()):
            self.assertFalse(b.link_error(e), e)

    def test_session_file_unwritable_is_local_and_not_retried(self):
        tries = []

        class Boom:
            def __init__(self, *a):
                tries.append(1)
                raise PermissionError(13, "Permission denied")
        fake_mod = mock.Mock(DivoomClient=Boom)

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            return await b.Screen(stop, StatusBoard(lambda s: None)).open()
        with mock.patch.dict(sys.modules, {"divoom_protocol": fake_mod}), \
                mock.patch.object(b, "backoff", lambda *a, **k: 0.01):
            with self.assertRaises(b.LocalError):
                asyncio.run(asyncio.wait_for(go(), 3))
        self.assertEqual(len(tries), 1)

    def run_display(self, push_exc):
        connects, pushes = [], []

        class Client:
            def __init__(self):
                self.session = mock.Mock(seq=0x200, wrapped_at=None, wraps=0)
                self._notify_buffer = []

        async def connect():
            connects.append(1)
            return Client()

        async def push(client, fr, fast):
            pushes.append(fast)
            raise push_exc

        def frame(i):
            return [((i * 40 + k) % 256, k % 256, 0) for k in range(256)]

        class H:
            n = 0

            def render(self, fr, now):
                H.n += 1
                return frame(H.n)

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            await asyncio.wait_for(b.display_task(DDP(), stop, StatusBoard(lambda s: None),
                                                  HookProxy(H(), lambda *_: None), ble=True,
                                                  seconds=0.5), 10)
        with mock.patch.object(b, "connect_screen", connect), mock.patch.object(b, "push_frame", push), \
                mock.patch.object(b, "backoff", lambda *a, **k: 0.01), \
                mock.patch.object(b, "CONTROL", os.path.join(self.tmp.name, "none.json")):
            asyncio.run(go())
        return connects, pushes

    def test_encode_error_skips_frame_without_reconnect_or_slowdown(self):
        connects, pushes = self.run_display(ValueError("expected 256 pixels (16x16), got 3"))
        self.assertEqual(len(connects), 1)
        self.assertGreater(len(pushes), 1)
        self.assertTrue(all(pushes))              # 没被降成稳妥写法

    def test_ble_error_still_reconnects(self):
        connects, _ = self.run_display(EOFError("disconnected"))
        self.assertGreater(len(connects), 1)


# ---------------- 缺配置目录先建 ----------------
class MainMkdirTests(Base):
    def test_missing_cfg_dir_created_before_log_and_lock(self):
        d = os.path.join(self.tmp.name, "fresh", "ledfx_config")
        out, err = sys.stdout, sys.stderr
        try:
            with mock.patch.object(b, "CFG_DIR", d), \
                    mock.patch.object(b, "BRIDGE_LOG", os.path.join(d, "bridge.log")), \
                    mock.patch.object(b, "LOCK", os.path.join(d, "bridge.lock")), \
                    mock.patch.object(b, "load_hooks", lambda say: None), \
                    mock.patch.object(b, "run", mock.AsyncMock(return_value=0)), \
                    open(os.devnull, "w") as null, contextlib.redirect_stdout(null):
                code = b.main(["--no-ble"])
        finally:
            for s in (sys.stdout, sys.stderr):
                if isinstance(s, b.Tee):
                    s.log.fp.close()
            sys.stdout, sys.stderr = out, err
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(os.path.join(d, "bridge.log")))


if __name__ == "__main__":
    unittest.main()
