"""节拍图素材：tools/beat_gif.py 出图，ledfx_bridge.prepare_effects 在启动 LedFx 前补素材和默认参数
（节拍图的图、放射的源灯条）。
全部在临时目录里跑，不碰 ledfx_config。"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ledfx_bridge as b  # noqa: E402
from PIL import Image  # noqa: E402
from tools import beat_gif  # noqa: E402


def pixels(im):
    """Pillow 12+ 用 get_flattened_data，老版本回退 getdata（免 DeprecationWarning）。"""
    fn = getattr(im, "get_flattened_data", None) or im.getdata
    return list(fn())


def write_cfg(d, keybeat=None, virtual="divoom", radial=None, current=None):
    v = {"id": virtual, "config": {"rows": 16}}
    if current is not None:
        v["effect"] = current
    if keybeat is not None:
        v.setdefault("effects", {})["keybeat2d"] = {"type": "keybeat2d", "config": keybeat}
    if radial is not None:
        v.setdefault("effects", {})["radial"] = {"type": "radial", "config": radial}
    with open(os.path.join(d, "config.json"), "w", encoding="utf-8") as fp:
        json.dump({"virtuals": [v]}, fp)


def read_current(d):
    with open(os.path.join(d, "config.json"), encoding="utf-8") as fp:
        return json.load(fp)["virtuals"][0].get("effect")


def read_effect(d, typ):
    with open(os.path.join(d, "config.json"), encoding="utf-8") as fp:
        v = json.load(fp)["virtuals"][0]
    return v.get("effects", {}).get(typ, {}).get("config")


def read_keybeat(d):
    return read_effect(d, "keybeat2d")


class BeatGif(unittest.TestCase):
    def test_frames_match_matrix_and_beats(self):
        for style in ("ring", "heart"):
            fs = beat_gif.frames(style)
            self.assertEqual(len(fs), beat_gif.PER_BEAT * len(beat_gif.HUES))
            self.assertTrue(all(f.size == (16, 16) for f in fs))
            first = [max(pixels(fs[int(i)]), key=sum) for i in beat_gif.BEAT_FRAMES.split(",")]
            last = [max(pixels(fs[int(i) + beat_gif.PER_BEAT - 1]), key=sum)
                    for i in beat_gif.BEAT_FRAMES.split(",")]
            for a, z in zip(first, last):              # 打击帧比每拍最后一帧亮
                self.assertGreater(sum(a), sum(z))

    def test_gif_roundtrip(self):
        for style in ("heart", "ring"):
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "x.gif")
                n = beat_gif.save_gif(p, style)
                with Image.open(p) as g:
                    self.assertEqual((g.size, g.n_frames), ((16, 16), n))
                self.assertEqual(beat_gif.verify_gif(p), n)
                self.assertEqual(os.listdir(d), ["x.gif"])         # 临时文件已清掉

    def test_lossy_encode_refused_and_original_kept(self):
        """编码后帧数变少（相邻帧被合并）：读回校验不过，不替换原素材，也不留临时文件。"""
        real = Image.Image.save

        def lossy(im, fp, *a, **k):
            k["append_images"] = k["append_images"][:-1]
            return real(im, fp, *a, **k)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.gif")
            beat_gif.save_gif(p)
            with open(p, "rb") as fp:
                before = fp.read()
            with mock.patch.object(Image.Image, "save", lossy):
                with self.assertRaises(ValueError):
                    beat_gif.save_gif(p, "ring")
            with open(p, "rb") as fp:
                self.assertEqual(fp.read(), before)
            self.assertEqual(os.listdir(d), ["x.gif"])

    def test_verify_rejects_bad_files(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.gif")
            with open(p, "wb") as fp:
                fp.write(b"GIF89a\0\0broken")
            with self.assertRaises(Exception):
                beat_gif.verify_gif(p)
            fs = beat_gif.frames()
            fs[0].save(p, format="GIF", save_all=True, append_images=fs[1:8])
            with self.assertRaises(ValueError):                   # 帧数不对
                beat_gif.verify_gif(p)


class PrepareEffects(unittest.TestCase):
    def run_prepare(self, d):
        said = []
        with mock.patch.object(b, "say", said.append):
            b.prepare_effects(d)
        return said

    def test_sets_default_when_no_image(self):
        with tempfile.TemporaryDirectory() as d:
            write_cfg(d, keybeat={"image_location": "", "blur": 0.0}, radial={"source_virtual": "x"})
            said = self.run_prepare(d)
            c = read_keybeat(d)
            self.assertEqual(c["image_location"], beat_gif.ASSET_NAME)
            self.assertEqual(c["beat_frames"], beat_gif.BEAT_FRAMES)
            self.assertEqual(c["blur"], 0.0)
            self.assertTrue(os.path.exists(os.path.join(d, "assets", beat_gif.ASSET_NAME)))
            self.assertEqual(len(said), 1)

    def test_creates_entry_when_never_used(self):
        with tempfile.TemporaryDirectory() as d:
            write_cfg(d)
            self.assertEqual(len(self.run_prepare(d)), 2)
            self.assertEqual(read_keybeat(d)["image_location"], beat_gif.ASSET_NAME)
            self.assertEqual(read_effect(d, "radial")["source_virtual"], b.STRIP_VID)

    def test_radial_unknown_source_points_to_strip(self):
        with tempfile.TemporaryDirectory() as d:
            write_cfg(d, keybeat={"image_location": "mine.gif"},
                      radial={"source_virtual": "unknown", "edges": 0, "spin": 0.0})
            said = self.run_prepare(d)
            self.assertEqual(read_effect(d, "radial"),
                             {"source_virtual": b.STRIP_VID, "edges": 0, "spin": 0.0})
            self.assertEqual(len(said), 1)
            self.assertIn(b.STRIP_VID, said[0])

    def test_keeps_user_image(self):
        with tempfile.TemporaryDirectory() as d:
            write_cfg(d, keybeat={"image_location": "mine.gif", "beat_frames": "3"},
                      radial={"source_virtual": "my-strip"})
            before = os.stat(os.path.join(d, "config.json")).st_mtime_ns
            self.assertEqual(self.run_prepare(d), [])
            self.assertEqual(read_keybeat(d), {"image_location": "mine.gif", "beat_frames": "3"})
            self.assertEqual(read_effect(d, "radial"), {"source_virtual": "my-strip"})
            self.assertEqual(os.stat(os.path.join(d, "config.json")).st_mtime_ns, before)

    def test_quiet_on_first_run(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.run_prepare(d), [])         # 还没有 config.json
            write_cfg(d, virtual="other")
            self.assertEqual(self.run_prepare(d), [])         # 还没有 divoom 虚拟屏
            self.assertFalse(os.path.exists(os.path.join(d, "config.json.tmp")))

    def test_prepare_keeps_custom_beat_frames(self):
        with tempfile.TemporaryDirectory() as d:
            write_cfg(d, keybeat={"image_location": None, "beat_frames": "1,9"},
                      current={"type": "keybeat2d", "config": {"beat_frames": "2,7"}})
            self.run_prepare(d)
            self.assertEqual(read_keybeat(d), {"image_location": beat_gif.ASSET_NAME, "beat_frames": "1,9"})
            self.assertEqual(read_current(d)["config"],
                             {"image_location": beat_gif.ASSET_NAME, "beat_frames": "2,7"})

    def test_corrupt_gif_regenerated(self):
        with tempfile.TemporaryDirectory() as d:
            gif = os.path.join(d, "assets", beat_gif.ASSET_NAME)
            os.makedirs(os.path.dirname(gif))
            with open(gif, "wb") as fp:
                fp.write(b"not a gif")
            said = self.run_prepare(d)
            self.assertEqual(beat_gif.verify_gif(gif), 32)
            self.assertTrue(any("重新生成" in m for m in said))

    def test_current_effect_patched_too(self):
        """异常退出残留的当前效果也是节拍图 / 放射：一并补齐，不然它会顶掉 effects 里补好的。"""
        with tempfile.TemporaryDirectory() as d:
            write_cfg(d, current={"type": "keybeat2d", "name": "Keybeat2d",
                                  "config": {"image_location": "", "blur": 1.5}})
            self.run_prepare(d)
            cur = read_current(d)
            self.assertEqual(cur["config"]["image_location"], beat_gif.ASSET_NAME)
            self.assertEqual(cur["config"]["blur"], 1.5)
            self.assertEqual(cur["name"], "Keybeat2d")
            self.assertEqual(read_keybeat(d)["image_location"], beat_gif.ASSET_NAME)

    def test_write_keeps_mode_and_no_tmp(self):
        with tempfile.TemporaryDirectory() as d:
            write_cfg(d)
            path = os.path.join(d, "config.json")
            os.chmod(path, 0o640)
            self.run_prepare(d)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)
            self.assertEqual(sorted(os.listdir(d)), ["assets", "config.json"])

    def test_default_cfg_dir_follows_patch(self):
        """cfg_dir 不在导入时绑死：运行时改 CFG_DIR（测试 / 隔离）照样生效。"""
        with tempfile.TemporaryDirectory() as d, mock.patch.object(b, "CFG_DIR", d), \
                mock.patch.object(b, "say", lambda *_: None):
            write_cfg(d)
            b.prepare_effects()
            self.assertEqual(read_effect(d, "radial")["source_virtual"], b.STRIP_VID)

    def test_broken_config_does_not_raise(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "config.json"), "w") as fp:
                fp.write("{坏")
            said = self.run_prepare(d)
            self.assertEqual(len(said), 1)
            self.assertIn("不影响启动", said[0])


class EffectDefaults(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(b, "say", lambda *_: None)
        p.start()
        self.addCleanup(p.stop)

    def test_returns_new_dict_and_keeps_fields(self):
        d = self.tmp.name
        src = {"source_virtual": "unknown", "edges": 2}
        out = b.apply_effect_defaults("radial", src, True, d)
        self.assertEqual(out, {"source_virtual": b.STRIP_VID, "edges": 2})
        self.assertEqual(src["source_virtual"], "unknown")            # 入参不改
        self.assertEqual(b.apply_effect_defaults("radial", {"source_virtual": ""}, False, d),
                         {"source_virtual": ""})                       # 没有源灯条不乱指
        self.assertEqual(b.apply_effect_defaults("equalizer2d", {}, True, d), b.DEFAULT_CONFIG)
        self.assertEqual(b.apply_effect_defaults("equalizer2d", {"filtered": True}, True, d),
                         {"filtered": True})
        kb = b.apply_effect_defaults("keybeat2d", {"blur": 1}, True, d)
        self.assertEqual(kb, {"blur": 1, "image_location": beat_gif.ASSET_NAME,
                              "beat_frames": beat_gif.BEAT_FRAMES})
        self.assertEqual(b.apply_effect_defaults("keybeat2d", {"image_location": "a.gif"}, True, d),
                         {"image_location": "a.gif"})

    def test_saved_config_for(self):
        d = self.tmp.name
        self.assertEqual(b.saved_config_for("radial", d), (False, {}))  # 还没有 config.json
        write_cfg(d, radial={"edges": 1}, current={"type": "radial", "config": {"edges": 9}})
        self.assertEqual(b.saved_config_for("radial", d), (True, {"edges": 9}))
        write_cfg(d, radial={"edges": 1}, current={"type": "flame2d", "config": {}})
        self.assertEqual(b.saved_config_for("radial", d), (True, {"edges": 1}))
        self.assertEqual(b.saved_config_for("keybeat2d", d), (False, {}))   # 没存过 ≠ 存了空参数
        write_cfg(d, keybeat={})
        self.assertEqual(b.saved_config_for("keybeat2d", d), (True, {}))
        with open(os.path.join(d, "config.json"), "w", encoding="utf-8") as fp:
            fp.write("{坏")
        self.assertEqual(b.saved_config_for("radial", d), (False, {}))

    def test_custom_beat_frames_kept(self):
        d = self.tmp.name
        out = b.apply_effect_defaults("keybeat2d", {"image_location": "", "beat_frames": "0,5,9"}, True, d)
        self.assertEqual(out["image_location"], beat_gif.ASSET_NAME)
        self.assertEqual(out["beat_frames"], "0,5,9")                 # 用户自己的关键帧不动
        out = b.apply_effect_defaults("keybeat2d", {"beat_frames": ""}, True, d)
        self.assertEqual(out["beat_frames"], beat_gif.BEAT_FRAMES)    # 空的才补默认

    def test_external_skips_local_asset(self):
        self.assertEqual(b.apply_effect_defaults("keybeat2d", {"blur": 1}, True, self.tmp.name, assets=False),
                         {"blur": 1})


if __name__ == "__main__":
    unittest.main()
