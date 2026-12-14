"""节拍图像素包：tools/beat_gif.py 的新图案、混搭、--use 换图（LedFx 全部用假 api 替身，不碰 8888），
以及桥接重画素材时照 --use 记下的图案画。全部在临时目录里跑，不碰 ledfx_config。"""
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ledfx_bridge as b  # noqa: E402
from tools import beat_gif as g  # noqa: E402


def brightest(im):
    fn = getattr(im, "get_flattened_data", None) or im.getdata
    return max(sum(p) for p in fn())


def digest(style):
    return hashlib.md5(b"".join(f.tobytes() for f in g.frames(style))).hexdigest()


class FakeApi:
    """假 LedFx：GET 返回给定的 divoom 状态，POST 记下来。down=True 模拟没开。"""

    def __init__(self, virtual=None, down=False):
        self.virtual, self.down, self.posts = virtual, down, []

    def __call__(self, method, path, body=None, timeout=3):
        if self.down:
            raise ConnectionRefusedError("8888 没开")
        if method == "GET":
            return {g.VID: self.virtual} if self.virtual is not None else {"status": "failed"}
        self.posts.append((path, body))
        return {"status": "success"}


class Styles(unittest.TestCase):
    def test_every_style_is_4_beats_of_8_frames(self):
        for s in g.ALL_STYLES:
            fs = g.frames(s)
            self.assertEqual(len(fs), g.BEATS * g.PER_BEAT, s)
            self.assertTrue(all(f.size == (16, 16) for f in fs), s)
            for i in range(1, len(fs)):                    # 相同的相邻帧会被 GIF 合并，关键帧就错位
                self.assertNotEqual(fs[i].tobytes(), fs[i - 1].tobytes(), f"{s} 第 {i} 帧")
            for k in range(0, len(fs), g.PER_BEAT):       # 打击帧比这一拍最后一帧亮
                self.assertGreater(brightest(fs[k]), brightest(fs[k + g.PER_BEAT - 1]), f"{s} 第 {k} 帧")

    def test_every_style_survives_gif_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            for s in g.ALL_STYLES:
                p = os.path.join(d, f"{s}.gif")
                self.assertEqual(g.save_gif(p, s), 32)
                self.assertEqual(g.verify_gif(p), 32)
            self.assertEqual(len(os.listdir(d)), len(g.ALL_STYLES))   # 没留临时文件

    def test_old_styles_unchanged(self):
        """真机已看过、用户选过的心跳 / 光环逐像素不变。"""
        self.assertEqual(digest("heart"), "6872210cdf9b28753cab6148930202f5")
        self.assertEqual(digest("ring"), "0723aed10701c3ef3bbcc91beca4d009")

    def test_mix_takes_one_beat_from_each(self):
        for mix, (_, parts) in g.MIXES.items():
            fs = g.frames(mix)
            for i, part in enumerate(parts):
                draw, pal = g.STYLES[part][1], g.STYLES[part][2]
                want = draw(pal[0], 0).round().astype("uint8").tobytes()
                self.assertEqual(fs[i * g.PER_BEAT].tobytes(), want, f"{mix} 第 {i} 拍")

    def test_unknown_style_refused(self):
        with self.assertRaises(ValueError):
            g.frames("dragon")
        with tempfile.TemporaryDirectory() as d, self.assertRaises(ValueError):
            g.use_style("dragon", d, api=FakeApi(down=True))

    def test_sheet_and_preview(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as d:
            g.save_sheet(os.path.join(d, "all.png"), "all", px=2)
            with Image.open(os.path.join(d, "all.png")) as im:
                self.assertEqual(im.size[1], len(g.STYLES) * (32 + 2) + 2)
            g.save_preview(os.path.join(d, "p.gif"), "cat", px=2)
            with Image.open(os.path.join(d, "p.gif")) as im:
                self.assertEqual((im.size, im.n_frames), ((32, 32), 32))


class UseStyle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = self.tmp.name
        self.gif = os.path.join(self.d, "assets", g.ASSET_NAME)

    def kb(self, active=True, **conf):
        return {"active": active, "effect": {"type": "keybeat2d", "config": conf}}

    def test_writes_asset_and_choice_when_ledfx_down(self):
        self.assertEqual(g.use_style("cat", self.d, api=FakeApi(down=True)), "saved")
        self.assertEqual(g.verify_gif(self.gif), 32)
        self.assertEqual(g.chosen_style(self.d), "cat")
        with open(self.gif, "rb") as fp:
            g.save_gif(os.path.join(self.d, "ref.gif"), "cat")
            with open(os.path.join(self.d, "ref.gif"), "rb") as ref:
                self.assertEqual(fp.read(), ref.read())
        self.assertEqual(sorted(os.listdir(self.d)), ["assets", g.STYLE_FILE, "ref.gif"])

    def test_reloads_when_keybeat_active_with_our_asset(self):
        api = FakeApi(self.kb(image_location=g.ASSET_NAME, beat_frames="0,8,16,24", blur=0.5))
        self.assertEqual(g.use_style("star", self.d, api=api), "reloaded")
        self.assertEqual(api.posts, [(f"/virtuals/{g.VID}/effects", {"type": "keybeat2d", "config": {
            "image_location": g.ASSET_NAME, "beat_frames": g.BEAT_FRAMES, "blur": 0.5}})])

    def test_reloads_when_keybeat_has_no_image(self):
        api = FakeApi(self.kb(image_location=""))
        self.assertEqual(g.use_style("note", self.d, api=api), "reloaded")
        self.assertEqual(api.posts[0][1]["config"]["image_location"], g.ASSET_NAME)

    def test_keeps_user_image(self):
        api = FakeApi(self.kb(image_location="mine.gif"))
        self.assertEqual(g.use_style("bolt", self.d, api=api), "custom")
        self.assertEqual(api.posts, [])
        self.assertEqual(g.chosen_style(self.d), "bolt")             # 素材照换，选「节拍图」默认图时生效

    def test_no_post_when_other_effect_or_off(self):
        for v in ({"active": True, "effect": {"type": "flame2d", "config": {}}},
                  self.kb(active=False, image_location=g.ASSET_NAME),
                  {"active": True, "effect": {}}, None):
            api = FakeApi(v)
            self.assertEqual(g.use_style("burst", self.d, api=api), "saved", v)
            self.assertEqual(api.posts, [])

    def test_no_reload_flag(self):
        api = FakeApi(self.kb(image_location=g.ASSET_NAME))
        self.assertEqual(g.use_style("tunnel", self.d, reload=False, api=api), "saved")
        self.assertEqual(api.posts, [])

    def test_post_error_reported_as_saved(self):
        class Boom(FakeApi):
            def __call__(self, method, path, body=None, timeout=3):
                if method == "POST":
                    raise TimeoutError("超时")
                return super().__call__(method, path, body, timeout)
        self.assertEqual(g.use_style("cat", self.d, api=Boom(self.kb())), "saved")

    def test_failed_write_keeps_old_asset_and_choice(self):
        g.use_style("cat", self.d, api=FakeApi(down=True))
        with open(self.gif, "rb") as fp:
            before = fp.read()
        with mock.patch.object(g, "verify_gif", side_effect=ValueError("坏")):
            with self.assertRaises(ValueError):
                g.use_style("star", self.d, api=FakeApi(down=True))
        with open(self.gif, "rb") as fp:
            self.assertEqual(fp.read(), before)
        self.assertEqual(g.chosen_style(self.d), "cat")

    def test_chosen_style_fallbacks(self):
        self.assertEqual(g.chosen_style(self.d), g.DEFAULT_STYLE)
        for junk in ("{坏", '["star"]', '{"style": "dragon"}'):
            with open(os.path.join(self.d, g.STYLE_FILE), "w", encoding="utf-8") as fp:
                fp.write(junk)
            self.assertEqual(g.chosen_style(self.d), g.DEFAULT_STYLE, junk)

    def test_cli_use_and_list(self):
        out = io.StringIO()
        with mock.patch.object(g, "CFG_DIR", self.d), mock.patch.object(g, "_api", FakeApi(down=True)), \
                redirect_stdout(out):
            self.assertEqual(g.main(["--use", "mix_cute"]), 0)
            self.assertEqual(g.main(["--list"]), 0)
        text = out.getvalue()
        self.assertIn("可爱混搭", text)
        self.assertIn("* mix_cute", text)
        self.assertEqual(g.chosen_style(self.d), "mix_cute")


class BridgeRegen(unittest.TestCase):
    def test_bridge_redraws_with_chosen_style(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(b, "say", lambda *_: None):
            with open(os.path.join(d, g.STYLE_FILE), "w", encoding="utf-8") as fp:
                json.dump({"style": "cat"}, fp)
            self.assertTrue(b.ensure_beat_gif(d))
            gif = os.path.join(d, "assets", g.ASSET_NAME)
            g.save_gif(os.path.join(d, "ref.gif"), "cat")
            with open(gif, "rb") as a, open(os.path.join(d, "ref.gif"), "rb") as r:
                self.assertEqual(a.read(), r.read())

    def test_bridge_keeps_valid_asset(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(b, "say", lambda *_: None):
            g.use_style("star", d, api=FakeApi(down=True))
            gif = os.path.join(d, "assets", g.ASSET_NAME)
            before = os.stat(gif).st_mtime_ns
            os.unlink(os.path.join(d, g.STYLE_FILE))     # 记录丢了也不重画好好的素材
            self.assertTrue(b.ensure_beat_gif(d))
            self.assertEqual(os.stat(gif).st_mtime_ns, before)


if __name__ == "__main__":
    unittest.main()
