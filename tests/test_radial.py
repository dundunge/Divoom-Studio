"""放射（radial）的源灯条：ensure_strip 建 dummy 设备，Effect.sync_strip 跟着 divoom 的效果开关灯条，
off() 连灯条一起关并回读。LedFx REST 全部用假的替身，不开端口、不碰真机和真实服务。"""
import asyncio
import http.client
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ledfx_bridge as b  # noqa: E402
from bridge_core import StopFlag  # noqa: E402
from tools import beat_gif  # noqa: E402

S = b.STRIP_VID


class FakeApi:
    """只实现 /devices、/virtuals/{id}、/virtuals/{id}/effects；失败照 LedFx 回 200 + status=failed。
    回包字段照真实 LedFx：virtual 带 active / is_device / segments，dummy 设备带 pixel_count；
    POST 不带 config 时用 LedFx 自己存的这个效果的历史参数（server_cfg）。"""

    def __init__(self, strip=True, strip_delete_fails=False, device_post_fails=False,
                 main_post_fails=False):
        self.eff = {"divoom": None}
        self.devices = {"divoom": {"type": "ddp"}}
        if strip:
            self.eff[S] = None
            self.devices[S] = {"type": "dummy", "config": {"pixel_count": b.STRIP_PIXELS}}
        self.server_cfg = {}                      # LedFx 里存的各效果历史参数
        self.strip_delete_fails = strip_delete_fails
        self.device_post_fails = device_post_fails
        self.main_post_fails = main_post_fails
        self.vinfo = {}                           # GET /virtuals/{id} 额外回的字段（is_device / segments / active）
        self.hooks = {}                           # (method, path) → 处理前先调（可抛异常 / 模拟途中断流）
        self.calls = []

    def __call__(self, method, path, body=None, timeout=5):
        self.calls.append((method, path, body))
        hook = self.hooks.get((method, path))
        if hook:
            hook()
        failed = {"status": "failed", "payload": {"type": "error", "reason": "nope"}}
        if path == "/devices":
            if method == "GET":
                return {"devices": dict(self.devices)}
            if self.device_post_fails:
                return failed
            self.devices[S] = {"type": body["type"], "config": body["config"]}
            self.eff[S] = None
            return {"status": "success"}
        vid = path.split("/")[2]
        if vid not in self.eff:
            return failed
        if path.endswith("/effects"):
            if method == "POST" and vid == "divoom" and self.main_post_fails:
                return failed
            if method == "POST":
                conf = body["config"] if "config" in body else dict(self.server_cfg.get(body["type"], {}))
                self.eff[vid] = {"type": body["type"], "config": conf}
                self.server_cfg[body["type"]] = dict(conf)
                return {"status": "success", "effect": dict(self.eff[vid])}
            if vid == S and self.strip_delete_fails:
                return failed
            self.eff[vid] = None
            return {"status": "success", "effect": {}}
        base = {"effect": dict(self.eff[vid] or {}), "active": bool(self.eff[vid])}
        if vid == S:
            base.update(is_device=S, segments=[[S, 0, b.STRIP_PIXELS - 1, False]])
        return {vid: {**base, **self.vinfo.get(vid, {})}}

    def posts(self, vid):
        return [c for c in self.calls if c[0] == "POST" and c[1] == f"/virtuals/{vid}/effects"]

    def writes(self):
        return [c for c in self.calls if c[0] in ("POST", "DELETE")]


def offline_api(*a, **k):
    """测试基类默认的 LedFx REST：一律拒绝，保证没打桩的路径（如后台效果巡检）绝不连到真实 8888。"""
    raise ConnectionRefusedError(61, "单测禁止连真实 LedFx")


def quiet(said=None):
    return mock.patch.object(b, "say", (said.append if said is not None else (lambda *_: None)))


class StripBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        for p in (mock.patch.object(b, "LAST_EFFECT", os.path.join(self.tmp.name, "last.json")),
                  mock.patch.object(b, "CFG_DIR", self.tmp.name),
                  mock.patch.object(b, "api", offline_api)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        s = mock.patch.object(b.time, "sleep")            # close_effect 重试间隔不真等
        s.start()
        self.addCleanup(s.stop)

    def run_with(self, fake, coro_fn, said=None):
        with mock.patch.object(b, "api", fake), quiet(said):
            return asyncio.run(coro_fn())


class SyncStrip(StripBase):
    def test_radial_opens_strip_without_mirror(self):
        fake = FakeApi()

        async def go():
            e = b.Effect("divoom", saved=("radial", {"source_virtual": S}), strip=S)
            await e.on()
            await e.sync_strip()
            await e.sync_strip()                          # 已开着：不重复 POST
        self.run_with(fake, go)
        self.assertEqual(fake.eff[S]["type"], "scroll")
        self.assertIs(fake.eff[S]["config"]["mirror"], False)   # 镜像会让波纹从半径中间冒出来
        self.assertEqual(len(fake.posts(S)), 1)

    def test_switch_away_closes_strip(self):
        fake = FakeApi()
        said = []

        async def go():
            e = b.Effect("divoom", saved=("radial", {}), strip=S)
            await e.on()
            await e.sync_strip()
            fake.eff["divoom"] = {"type": "flame2d", "config": {}}   # 面板换了效果
            await e.sync_strip()
        self.run_with(fake, go, said)
        self.assertIsNone(fake.eff[S])
        self.assertTrue(any("源灯条已关" in m for m in said))

    def test_other_effect_never_opens_strip(self):
        fake = FakeApi()

        async def go():
            e = b.Effect("divoom", saved=("flame2d", {}), strip=S)
            await e.on()
            await e.sync_strip()
        self.run_with(fake, go)
        self.assertEqual(fake.posts(S), [])

    def test_not_after_off_or_stop(self):
        """off() 之后（断推流期间）就算面板又开了放射，也不开灯条；要退出了也不开。"""
        fake = FakeApi()

        async def go():
            stop = StopFlag()
            stop.bind(asyncio.get_running_loop())
            e = b.Effect("divoom", saved=("radial", {}), strip=S, stop=stop)
            await e.on()
            await e.off()
            fake.eff["divoom"] = {"type": "radial", "config": {}}
            await e.sync_strip()
            self.assertEqual(fake.posts(S), [])
            await e.on()
            stop.request(log=lambda *_: None)
            await e.sync_strip()
        self.run_with(fake, go)
        self.assertEqual(fake.posts(S), [])

    def test_no_strip_is_noop(self):
        fake = FakeApi(strip=False)

        async def go():
            e = b.Effect("divoom", saved=("radial", {}))
            await e.on()
            await e.sync_strip()
            return await e.off()
        self.assertTrue(self.run_with(fake, go))
        self.assertFalse(any(S in c[1] for c in fake.calls if c[1] != "/devices"))


class OffClosesStrip(StripBase):
    def test_off_closes_both_and_remembers_main_only(self):
        fake = FakeApi()

        async def go():
            e = b.Effect("divoom", saved=("radial", {}), strip=S)
            await e.on()
            await e.sync_strip()
            return await e.off(), e.resume
        ok, resume = self.run_with(fake, go)
        self.assertTrue(ok)
        self.assertEqual((fake.eff["divoom"], fake.eff[S]), (None, None))
        self.assertEqual(resume[0], "radial")
        with open(b.LAST_EFFECT, encoding="utf-8") as fp:
            self.assertEqual(json.load(fp), {"type": "radial"})   # 灯条的 scroll 不能顶掉上次效果

    def test_off_fails_when_strip_not_closed(self):
        """灯条关不掉 = 不能直接断推流：off() 必须报 False，收尾才会先关 LedFx。"""
        fake = FakeApi(strip_delete_fails=True)

        async def go():
            e = b.Effect("divoom", saved=("radial", {}), strip=S)
            await e.on()
            await e.sync_strip()
            return await e.off()
        self.assertFalse(self.run_with(fake, go))
        self.assertIsNone(fake.eff["divoom"])

    def test_off_waits_for_inflight_sync(self):
        """同步正查状态时来了 off()：off() 拿锁前就作废了这次同步，灯条不会再开；off() 之后灯条一定是关的。"""
        fake = FakeApi()

        async def go():
            e = b.Effect("divoom", saved=("radial", {}), strip=S)
            await e.on()
            _, ok = await asyncio.gather(e.sync_strip(), e.off())
            return ok
        self.assertTrue(self.run_with(fake, go))
        self.assertEqual(fake.posts(S), [])
        self.assertIsNone(fake.eff[S])


class WatchStrip(StripBase):
    def test_same_error_logged_once_and_stops(self):
        said = []

        async def go():
            loop = asyncio.get_running_loop()
            stop = StopFlag()
            stop.bind(loop)
            e = b.Effect("divoom", strip=S, stop=stop)
            n = 0

            async def boom():
                nonlocal n
                n += 1
                if n >= 4:
                    stop.request(log=lambda *_: None)
                raise ValueError("LedFx 不回包")
            e.sync_strip = boom
            await asyncio.wait_for(e.watch_strip(every=0.01), 5)
            return n
        with quiet(said):
            n = asyncio.run(go())
        self.assertGreaterEqual(n, 4)
        self.assertEqual(sum("源灯条同步失败" in m for m in said), 1)


class EnsureStrip(StripBase):
    def test_creates_dummy_device(self):
        fake = FakeApi(strip=False)
        with mock.patch.object(b, "api", fake), quiet():
            self.assertEqual(b.ensure_strip(), S)
        post = [c for c in fake.calls if c[:2] == ("POST", "/devices")]
        self.assertEqual(len(post), 1)
        self.assertEqual(post[0][2]["type"], "dummy")
        self.assertEqual(post[0][2]["config"]["pixel_count"], b.STRIP_PIXELS)

    def test_existing_device_not_recreated(self):
        fake = FakeApi()
        with mock.patch.object(b, "api", fake), quiet():
            self.assertEqual(b.ensure_strip(), S)
        self.assertFalse(any(c[:2] == ("POST", "/devices") for c in fake.calls))

    def test_failure_returns_none(self):
        said = []
        with mock.patch.object(b, "api", FakeApi(strip=False, device_post_fails=True)), quiet(said):
            self.assertIsNone(b.ensure_strip())
        self.assertTrue(any("放射会黑屏" in m for m in said))

        def down(*a, **k):
            raise ConnectionRefusedError(61, "Connection refused")
        with mock.patch.object(b, "api", down), quiet():
            self.assertIsNone(b.ensure_strip())


class StripRaces(StripBase):
    """sync_strip 每一步之间都可能来停止 / 断流：POST 前作废，POST 途中的补关。"""

    def race(self, when, how):
        """when：在哪个请求处理前触发；how：'stop' = 要退出了，'down' = websocket 断流。"""
        fake = FakeApi()
        stop = mock.Mock()
        stopping = []
        stop.is_set = lambda: bool(stopping)

        async def go():
            e = b.Effect("divoom", saved=("radial", {"source_virtual": S}), strip=S, stop=stop)
            await e.on()
            fake.hooks[when] = (lambda: stopping.append(1)) if how == "stop" else e.mark_audio_down
            await e.sync_strip()
        self.run_with(fake, go)
        return fake

    def test_stop_during_main_get_no_post(self):
        fake = self.race(("GET", "/virtuals/divoom"), "stop")
        self.assertEqual(fake.posts(S), [])

    def test_audio_down_during_strip_get_no_post(self):
        fake = self.race(("GET", f"/virtuals/{S}"), "down")
        self.assertEqual(fake.posts(S), [])
        self.assertIsNone(fake.eff[S])

    def test_inflight_post_then_stop_or_down_is_compensated(self):
        for how in ("stop", "down"):
            said = []
            fake = FakeApi()
            stop = mock.Mock()
            stopping = []
            stop.is_set = lambda: bool(stopping)

            async def go():
                e = b.Effect("divoom", saved=("radial", {"source_virtual": S}), strip=S, stop=stop)
                await e.on()
                fake.hooks[("POST", f"/virtuals/{S}/effects")] = (
                    (lambda: stopping.append(1)) if how == "stop" else e.mark_audio_down)
                await e.sync_strip()
            self.run_with(fake, go, said)
            self.assertEqual(len(fake.posts(S)), 1, how)          # POST 确实发出去了
            self.assertIsNone(fake.eff[S], how)                   # 但最后灯条是关的
            self.assertIn(("DELETE", f"/virtuals/{S}/effects", None), fake.calls, how)
            self.assertTrue(any("已补关" in m for m in said), how)

    def test_off_main_incomplete_read_still_closes_strip(self):
        fake = FakeApi()

        def boom():
            raise http.client.IncompleteRead(b"")

        async def go():
            e = b.Effect("divoom", saved=("radial", {"source_virtual": S}), strip=S)
            await e.on()
            await e.sync_strip()
            fake.hooks[("GET", "/virtuals/divoom")] = boom
            fake.hooks[("DELETE", "/virtuals/divoom/effects")] = boom
            return await e.off(), e.unclosed
        ok, unclosed = self.run_with(fake, go)
        self.assertFalse(ok)
        self.assertEqual(unclosed, ["主效果"])
        self.assertIsNone(fake.eff[S])                             # 灯条照样关了

    def test_off_marks_down_before_lock(self):
        """off() 排在锁后面时，进行中的同步也已经看得到断流。"""
        fake = FakeApi()

        async def go():
            e = b.Effect("divoom", saved=("radial", {}), strip=S)
            await e.on()
            await e.lock.acquire()
            t = asyncio.create_task(e.off())
            await asyncio.sleep(0.01)
            seen = (e.audio_up, e.active)
            e.lock.release()
            await t
            return seen
        self.assertEqual(self.run_with(fake, go), (False, False))


class StripOwnership(StripBase):
    def test_custom_source_virtual_keeps_our_strip_off(self):
        fake = FakeApi()

        async def go():
            e = b.Effect("divoom", saved=("radial", {"source_virtual": "my-other-strip"}), strip=S)
            await e.on()
            await e.sync_strip()
        self.run_with(fake, go)
        self.assertEqual(fake.posts(S), [])
        self.assertEqual(len(fake.posts("divoom")), 1)            # 也不去「修」用户的源灯条
        self.assertEqual(fake.eff["divoom"]["config"]["source_virtual"], "my-other-strip")

    def test_inactive_divoom_keeps_strip_off(self):
        fake = FakeApi()
        fake.vinfo["divoom"] = {"active": False}

        async def go():
            e = b.Effect("divoom", saved=("radial", {"source_virtual": S}), strip=S)
            await e.on()
            await e.sync_strip()
        self.run_with(fake, go)
        self.assertEqual(fake.posts(S), [])

    def test_ensure_strip_refuses_foreign_device(self):
        for dev, vinfo in (({"type": "ddp", "config": {"pixel_count": 24}}, {}),
                           ({"type": "dummy", "config": {"pixel_count": 300}}, {}),
                           ({"type": "dummy"}, {"is_device": "my-led"}),
                           ({"type": "dummy"}, {"is_device": S, "segments": [["my-led", 0, 23, False]]})):
            fake = FakeApi()
            fake.devices[S] = dev
            fake.vinfo[S] = vinfo
            said = []
            with mock.patch.object(b, "api", fake), quiet(said):
                self.assertIsNone(b.ensure_strip(), (dev, vinfo))
            self.assertEqual(fake.writes(), [], (dev, vinfo))     # 绝不 POST / DELETE 用户的设备
            self.assertTrue(any("不接管" in m for m in said))

    def test_ensure_strip_accepts_own_dummy(self):
        fake = FakeApi()
        fake.devices[S] = {"type": "dummy", "config": {"pixel_count": b.STRIP_PIXELS}}
        fake.vinfo[S] = {"is_device": S, "segments": [[S, 0, b.STRIP_PIXELS - 1, False]]}
        with mock.patch.object(b, "api", fake), quiet():
            self.assertEqual(b.ensure_strip(), S)


class PanelPicksDefaults(StripBase):
    """首次启动 / 外部 LedFx：面板运行中选放射、节拍图，缺的默认参数由 sync_strip 补上，用户参数不动。"""

    def run_panel(self, fake, eff, rounds=2):
        async def go():
            e = b.Effect("divoom", saved=("flame2d", {}), strip=S)
            await e.on()
            fake.eff["divoom"] = eff
            for _ in range(rounds):
                await e.sync_strip()
        self.run_with(fake, go)

    def test_radial_unknown_source_patched_and_strip_opened(self):
        fake = FakeApi()
        self.run_panel(fake, {"type": "radial", "config": {"source_virtual": "unknown", "edges": 3}})
        posts = fake.posts("divoom")
        self.assertEqual(len(posts), 2)                            # on() 一次 + 修补一次，不重复修
        self.assertEqual(posts[1][2], {"type": "radial", "config": {"source_virtual": S, "edges": 3}})
        self.assertEqual(fake.eff[S]["type"], "scroll")

    def test_keybeat_empty_image_patched_keeps_other_fields(self):
        fake = FakeApi()
        self.run_panel(fake, {"type": "keybeat2d", "config": {"image_location": "", "blur": 2.0}})
        conf = fake.posts("divoom")[1][2]["config"]
        self.assertEqual(conf, {"image_location": beat_gif.ASSET_NAME, "beat_frames": beat_gif.BEAT_FRAMES,
                                "blur": 2.0})
        gif = os.path.join(self.tmp.name, "assets", beat_gif.ASSET_NAME)
        self.assertEqual(beat_gif.verify_gif(gif), 32)
        self.assertEqual(fake.posts(S), [])

    def test_user_values_never_overwritten(self):
        for eff in ({"type": "keybeat2d", "config": {"image_location": "mine.gif"}},
                    {"type": "radial", "config": {"source_virtual": S, "edges": 1}}):
            fake = FakeApi()
            self.run_panel(fake, eff)
            self.assertEqual(len(fake.posts("divoom")), 1, eff)

    def test_rejected_patch_not_retried(self):
        fake = FakeApi(main_post_fails=True)
        said = []

        async def go():
            e = b.Effect("divoom", saved=("flame2d", {}), strip=S)
            e.active = True                                        # on() 被拒也假装开着，只测修补
            fake.eff["divoom"] = {"type": "radial", "config": {"source_virtual": ""}}
            for _ in range(3):
                await e.sync_strip()
        self.run_with(fake, go, said)
        self.assertEqual(len(fake.posts("divoom")), 1)
        self.assertEqual(sum("不再重试" in m for m in said), 1)


class PatchSafety(StripBase):
    """自动补默认参数：不覆盖用户期间的切换、不点亮已关闭的 virtual、网络错误有限重试、被拒不开灯条。"""

    def effect(self, fake, strip=S):
        e = b.Effect("divoom", saved=("flame2d", {}), strip=strip)
        e.active = True
        return e

    def test_user_switches_while_gif_is_drawn(self):
        fake = FakeApi()
        fake.eff["divoom"] = {"type": "keybeat2d", "config": {"image_location": ""}}
        real = b.apply_effect_defaults

        def slow_defaults(*a, **k):                                    # 画素材期间用户在面板换了效果
            fake.eff["divoom"] = {"type": "flame2d", "config": {"x": 1}}
            return real(*a, **k)

        async def go():
            with mock.patch.object(b, "apply_effect_defaults", slow_defaults):
                await self.effect(fake).sync_strip()
        self.run_with(fake, go)
        self.assertEqual(fake.posts("divoom"), [])
        self.assertEqual(fake.eff["divoom"], {"type": "flame2d", "config": {"x": 1}})

    def test_inactive_virtual_never_patched_or_lit(self):
        for vinfo in ({"active": False}, {"active": None}):
            fake = FakeApi()
            fake.eff["divoom"] = {"type": "radial", "config": {"source_virtual": "unknown"}}
            fake.vinfo["divoom"] = vinfo

            async def go():
                await self.effect(fake).sync_strip()
            self.run_with(fake, go)
            self.assertEqual(fake.writes(), [], vinfo)

    def test_transient_error_retried_then_given_up(self):
        fake = FakeApi()
        fake.eff["divoom"] = {"type": "radial", "config": {"source_virtual": ""}}
        n = []

        def flaky():
            n.append(1)
            raise ConnectionResetError("抖了一下")
        fake.hooks[("POST", "/virtuals/divoom/effects")] = flaky
        said = []

        async def go():
            e = self.effect(fake)
            for _ in range(5):
                await e.sync_strip()
        self.run_with(fake, go, said)
        self.assertEqual(len(n), b.Effect.PATCH_TRIES)                   # 试满 3 次就不再试
        self.assertEqual(fake.posts(S), [])                               # 还是没指到灯条：不开
        self.assertTrue(any("不再重试" in m for m in said))

    def test_transient_error_then_success(self):
        fake = FakeApi()
        fake.eff["divoom"] = {"type": "radial", "config": {"source_virtual": "unknown", "edges": 2}}
        n = []

        def once():
            if not n:
                n.append(1)
                raise TimeoutError("慢")
        fake.hooks[("POST", "/virtuals/divoom/effects")] = once

        async def go():
            e = self.effect(fake)
            await e.sync_strip()
            await e.sync_strip()
        self.run_with(fake, go)
        self.assertEqual(fake.eff["divoom"]["config"], {"source_virtual": S, "edges": 2})
        self.assertEqual(fake.eff[S]["type"], "scroll")

    def test_rejected_radial_patch_keeps_strip_off(self):
        fake = FakeApi(main_post_fails=True)
        fake.eff["divoom"] = {"type": "radial", "config": {"source_virtual": "unknown"}}

        async def go():
            e = self.effect(fake)
            for _ in range(2):
                await e.sync_strip()
        self.run_with(fake, go)
        self.assertEqual(fake.posts(S), [])

    def test_keybeat_patched_without_strip(self):
        """源灯条建不出来也照样巡检：节拍图缺图照补。"""
        fake = FakeApi(strip=False)
        fake.eff["divoom"] = {"type": "keybeat2d", "config": {"image_location": None}}

        async def go():
            await self.effect(fake, strip=None).sync_strip()
        self.run_with(fake, go)
        self.assertEqual(fake.eff["divoom"]["config"]["image_location"], beat_gif.ASSET_NAME)

    def test_external_ledfx_keybeat_not_patched(self):
        fake = FakeApi()
        fake.eff["divoom"] = {"type": "keybeat2d", "config": {"image_location": ""}}

        async def go():
            e = self.effect(fake)
            e.external = True
            await e.sync_strip()
        self.run_with(fake, go)
        self.assertEqual(fake.posts("divoom"), [])

    def test_ensure_strip_missing_fields_rejected(self):
        for dev, vinfo in (({"type": "dummy", "config": {}}, {}),              # 缺 pixel_count
                           ({"type": "dummy", "config": {"pixel_count": 24}}, {"is_device": None}),
                           ({"type": "dummy", "config": {"pixel_count": 24}}, {"segments": None}),
                           ({"type": "dummy", "config": {"pixel_count": 24}},
                            {"segments": [[S, 0, 11, False], [S, 12, 23, False]]}),
                           ({"type": "dummy", "config": {"pixel_count": 24}}, {"segments": [[S, 0, 23, True]]})):
            fake = FakeApi()
            fake.devices[S] = dev
            fake.vinfo[S] = vinfo
            with mock.patch.object(b, "api", fake), quiet():
                self.assertIsNone(b.ensure_strip(), (dev, vinfo))
            self.assertEqual(fake.writes(), [], (dev, vinfo))

    def test_ensure_strip_http_exception_is_handled(self):
        def boom(*a, **k):
            raise http.client.IncompleteRead(b"")
        with mock.patch.object(b, "api", boom), quiet():
            self.assertIsNone(b.ensure_strip())


class WantedEffectConfig(StripBase):
    """--effect radial / keybeat2d：先用 config.json 里已存的参数，再补默认，绝不发空 {} 覆盖。"""

    def write_saved(self, effects, current=None):
        v = {"id": "divoom", "config": {"rows": 16},
             "effects": {t: {"type": t, "config": c} for t, c in effects.items()}}
        if current:
            v["effect"] = current
        with open(os.path.join(self.tmp.name, "config.json"), "w", encoding="utf-8") as fp:
            json.dump({"virtuals": [v]}, fp)

    def open_wanted(self, typ, external=False, server=None):
        """返回 (第一次 POST 的 body, LedFx 最后生效的 config)。server = LedFx 里已存的历史参数。"""
        fake = FakeApi()
        fake.server_cfg.update(server or {})

        async def go():
            await b.Effect("divoom", typ, strip=S, external=external).on()
        self.run_with(fake, go)
        return fake.posts("divoom")[0][2], fake.eff["divoom"]["config"]

    def test_saved_params_kept(self):
        self.write_saved({"radial": {"source_virtual": "my", "edges": 5},
                          "keybeat2d": {"image_location": "mine.gif", "beat_frames": "3"}})
        self.assertEqual(self.open_wanted("radial")[1], {"source_virtual": "my", "edges": 5})
        self.assertEqual(self.open_wanted("keybeat2d")[1], {"image_location": "mine.gif", "beat_frames": "3"})

    def test_current_effect_preferred_and_defaults_filled(self):
        self.write_saved({"radial": {"edges": 1}},
                         current={"type": "radial", "config": {"edges": 7, "spin": 0.5}})
        self.assertEqual(self.open_wanted("radial")[1], {"edges": 7, "spin": 0.5, "source_virtual": S})

    def test_never_saved_omits_config_then_fills_defaults(self):
        """本地没存过：先不带 config 开（LedFx 用它自己的历史参数），开好后只补缺的默认字段。"""
        body, conf = self.open_wanted("radial", server={"radial": {"edges": 4}})
        self.assertEqual(body, {"type": "radial"})
        self.assertEqual(conf, {"edges": 4, "source_virtual": S})
        body, conf = self.open_wanted("keybeat2d")
        self.assertEqual(body, {"type": "keybeat2d"})
        self.assertEqual(conf["image_location"], beat_gif.ASSET_NAME)

    def test_external_ledfx_never_overwrites_server_params(self):
        """外部 LedFx：本地 config.json 不是它的配置，不拿来覆盖；也不把本地素材路径写给节拍图。"""
        self.write_saved({"radial": {"source_virtual": "local", "edges": 9},
                          "keybeat2d": {"image_location": "local.gif"}})
        body, conf = self.open_wanted("radial", external=True, server={"radial": {"edges": 2, "spin": 1}})
        self.assertEqual(body, {"type": "radial"})
        self.assertEqual(conf, {"edges": 2, "spin": 1, "source_virtual": S})
        body, conf = self.open_wanted("keybeat2d", external=True, server={"keybeat2d": {"blur": 3}})
        self.assertEqual(body, {"type": "keybeat2d"})
        self.assertEqual(conf, {"blur": 3})                         # 没补本地素材路径

    def test_unreadable_config_omits_config(self):
        with open(os.path.join(self.tmp.name, "config.json"), "w", encoding="utf-8") as fp:
            fp.write("{坏")
        body, conf = self.open_wanted("radial", server={"radial": {"source_virtual": "user", "edges": 6}})
        self.assertEqual(body, {"type": "radial"})
        self.assertEqual(conf, {"source_virtual": "user", "edges": 6})   # 服务端参数一点没动


class FillDefaultsGuard(StripBase):
    """省略 config 开效果后补默认：准备素材期间面板换了 / 关了效果，放弃 POST，不覆盖、不重新点亮。"""

    def run_fill(self, change):
        fake = FakeApi()
        fake.server_cfg["keybeat2d"] = {"blur": 2}
        real = b.apply_effect_defaults

        def slow(*a, **k):
            change(fake)
            return real(*a, **k)
        said = []

        async def go():
            e = b.Effect("divoom", "keybeat2d", strip=S)            # 本地没存过 → 省略 config 开
            with mock.patch.object(b, "apply_effect_defaults", slow):
                await e.on()
        self.run_with(fake, go, said)
        return fake, said

    def test_user_switched_effect_not_overwritten(self):
        fake, said = self.run_fill(lambda f: f.eff.__setitem__("divoom", {"type": "flame2d", "config": {"x": 1}}))
        self.assertEqual(len(fake.posts("divoom")), 1)                # 只有最初那次，没发修补
        self.assertEqual(fake.eff["divoom"], {"type": "flame2d", "config": {"x": 1}})
        self.assertTrue(any("放弃修补" in m for m in said))

    def test_user_closed_effect_not_relit(self):
        fake, _ = self.run_fill(lambda f: f.eff.__setitem__("divoom", None))
        self.assertEqual(len(fake.posts("divoom")), 1)
        self.assertIsNone(fake.eff["divoom"])

    def test_user_changed_params_not_overwritten(self):
        fake, _ = self.run_fill(lambda f: f.eff.__setitem__("divoom", {"type": "keybeat2d", "config": {"blur": 9}}))
        self.assertEqual(len(fake.posts("divoom")), 1)
        self.assertEqual(fake.eff["divoom"]["config"], {"blur": 9})

    def test_untouched_gets_filled(self):
        fake, _ = self.run_fill(lambda f: None)
        self.assertEqual(len(fake.posts("divoom")), 2)
        self.assertEqual(fake.eff["divoom"]["config"]["blur"], 2)
        self.assertEqual(fake.eff["divoom"]["config"]["image_location"], beat_gif.ASSET_NAME)


class OnGenerationGuard(StripBase):
    """主效果 POST / 回读期间断流或要退出：补关、active 不置 True、返回 False。"""

    def test_down_or_stop_during_main_post(self):
        for when, how in ((("POST", "/virtuals/divoom/effects"), "down"),
                          (("POST", "/virtuals/divoom/effects"), "stop"),
                          (("GET", "/virtuals/divoom"), "down")):
            fake = FakeApi()
            stop = mock.Mock()
            stopping = []
            stop.is_set = lambda: bool(stopping)
            said = []

            async def go():
                e = b.Effect("divoom", saved=("radial", {"source_virtual": S}), strip=S, stop=stop)
                fake.hooks[when] = (lambda: stopping.append(1)) if how == "stop" else e.mark_audio_down
                return await e.on(), e
            ok, e = self.run_with(fake, go, said)
            self.assertIs(ok, False, (when, how))
            self.assertFalse(e.active, (when, how))
            self.assertIsNone(fake.eff["divoom"], (when, how))           # 补关了
            self.assertTrue(any("已补关" in m for m in said), (when, how))

    def test_not_opened_while_stream_down(self):
        fake = FakeApi()

        async def go():
            e = b.Effect("divoom", saved=("radial", {}), strip=S)
            e.mark_audio_down()
            return await e.on()
        self.assertIs(self.run_with(fake, go), False)
        self.assertEqual(fake.posts("divoom"), [])

if __name__ == "__main__":
    unittest.main()
