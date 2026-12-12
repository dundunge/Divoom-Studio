"""收尾竞态 / 失败判定的离线回归：停止期间不重开效果、关效果要回读确认、选音要核对序号和名字、
推流"连上就断"不能无限重连、本机异常不当蓝牙断线、缺配置目录先建。
LedFx REST / websocket / BLE 全是假的替身（响应格式照 LedFx 源码 api/audio_devices.py、
api/virtual_effects.py），不开端口、不碰真实服务。"""
import asyncio
import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ledfx_bridge as b  # noqa: E402
from bridge_core import DDP, StopFlag  # noqa: E402
from bridge_hooks import HookProxy, StatusBoard  # noqa: E402
from panel_hooks import Hooks  # noqa: E402

WEB = "WEB AUDIO: divoom-audiotap"


class FakeLedFx:
    """最小的 LedFx REST：virtual 效果开关 + 音频输入列表。"""

    def __init__(self, devices=None, put_status="success", active_after_put=None,
                 delete_status="success", delete_clears=True):
        self.effect = {"type": "noise2d", "config": {"speed": 3}}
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
            return {"divoom": {"effect": dict(self.effect)}}
        if path == "/virtuals/divoom/effects":
            if method == "POST":
                self.effect = {"type": body["type"], "config": body["config"]}
                return {"status": "success", "effect": dict(self.effect)}
            if self.delete_status != "success":
                return {"status": "failed", "payload": {"type": "error", "reason": "boom"}}
            if self.delete_clears:
                self.effect = {}
            return {"status": "success", "effect": {}}
        raise AssertionError(path)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.said = []
        for p in (mock.patch.object(b, "say", self.said.append),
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

    def test_stop_effect_legacy_return(self):
        with mock.patch.object(b, "api", FakeLedFx()):
            self.assertEqual(b.stop_effect("divoom"), ("noise2d", {"speed": 3}))


class CleanupOnCloseFailureTests(Base):
    def parts(self, off_result=None, off_exc=None):
        order = []

        class Eff:
            touched = True

            async def off(self):
                order.append("effect")
                if off_exc:
                    raise off_exc
                return off_result

        class Aud:
            async def close(self):
                order.append("audio")

        class Tr:
            def close(self):
                order.append("ddp")

        class Own:
            def stop(self, timeout):
                order.append("ledfx")

            def alive(self):
                return False
        return order, Eff(), Aud(), Tr(), Own()

    def test_owned_ledfx_killed_before_stream_stops(self):
        for kw in ({"off_result": False}, {"off_exc": TimeoutError()}, {"off_exc": OSError("没了")}):
            order, eff, aud, tr, own = self.parts(**kw)
            asyncio.run(b.cleanup(None, eff, aud, tr, own))
            self.assertEqual(order, ["effect", "ledfx", "audio", "ddp"], kw)

    def test_external_ledfx_reports_error(self):
        order, eff, aud, tr, _ = self.parts(off_result=False)
        asyncio.run(b.cleanup(None, eff, aud, tr, None))
        self.assertEqual(order, ["effect", "audio", "ddp"])
        self.assertTrue(any("【收尾错误】" in s for s in self.said))

    def test_confirmed_close_keeps_normal_order(self):
        order, eff, aud, tr, own = self.parts(off_result=True)
        asyncio.run(b.cleanup(None, eff, aud, tr, own))
        self.assertEqual(order, ["effect", "audio", "ddp", "ledfx"])
        self.assertFalse(any("【收尾错误】" in s for s in self.said))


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
    """连上后立刻断。"""

    def __init__(self):
        self.sent = []

    async def send_json(self, obj):
        self.sent.append(obj)

    def __aiter__(self):
        return self

    async def __anext__(self):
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
