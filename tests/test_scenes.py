"""scenes.py 离线测试：场景选择、大眼睛、时钟可读性、角标不越界、提示帧。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scenes  # noqa: E402
from scenes import BLACK, N  # noqa: E402


def valid(fr):
    return len(fr) == 256 and all(len(p) == 3 and all(0 <= v <= 255 for v in p) for p in fr)


def region(fr, x0, y0, w, h):
    return [fr[y * N + x] for y in range(y0, y0 + h) for x in range(x0, x0 + w)]


class PickTest(unittest.TestCase):
    def test_modes(self):
        p = scenes.pick_scene
        self.assertEqual(p("music", 999), "music")
        self.assertEqual(p("clock", None), "clock")
        self.assertEqual(p("auto", None), "music")
        self.assertEqual(p("auto", 9.9), "music")
        self.assertEqual(p("auto", 10), "eyes")
        self.assertEqual(p("auto", 119), "eyes")
        self.assertEqual(p("auto", 120), "clock")
        self.assertEqual(p("weird", 500), "music")


class EyesTest(unittest.TestCase):
    def test_frames_valid_and_slow(self):
        seen = set()
        for i in range(90):                       # 9 秒一圈，每 0.1 秒取一帧
            fr = scenes.eyes_frame(i * 0.1)
            self.assertTrue(valid(fr))
            seen.add(tuple(fr))
        self.assertLessEqual(len(seen), 6)        # 一圈只有几种姿势：慢、简洁
        self.assertGreaterEqual(len(seen), 3)

    def test_blink_and_sleepy(self):
        open_ = scenes.eyes_frame(1.0)
        blink = scenes.eyes_frame(2.9)
        self.assertLess(sum(p != BLACK for p in blink), sum(p != BLACK for p in open_))
        sleepy = scenes.eyes_frame(1.0, sleepy=True)
        self.assertTrue(valid(sleepy))
        self.assertNotEqual(sleepy, open_)
        self.assertNotIn(scenes.ZZZ_C, scenes.eyes_frame(2.5, sleepy=True))
        self.assertIn(scenes.ZZZ_C, scenes.eyes_frame(0.5, sleepy=True))

    def test_negative_time(self):
        self.assertTrue(valid(scenes.eyes_frame(-5)))


class ClockTest(unittest.TestCase):
    def test_all_times_valid_and_distinct(self):
        seen = set()
        for h in range(24):
            for m in range(60):
                fr = scenes.clock_frame(h, m)
                self.assertTrue(valid(fr))
                seen.add(tuple(fr))
        self.assertEqual(len(seen), 24 * 60)      # 每个时刻画面都不同 → 读得出来

    def test_digits_distinct(self):
        shapes = {tuple(v) for v in scenes.DIGITS.values()}
        self.assertEqual(len(shapes), 10)
        for v in scenes.DIGITS.values():
            self.assertEqual(len(v), 7)
            self.assertTrue(all(len(r) == 5 for r in v))

    def test_layout(self):
        fr = scenes.clock_frame(12, 34, 0)
        top = region(fr, 0, 0, N, 7)
        bottom = region(fr, 0, 8, N, 7)
        self.assertTrue(all(p in (BLACK, scenes.HOUR_C) for p in top))
        self.assertTrue(all(p in (BLACK, scenes.MIN_C) for p in bottom))
        self.assertTrue(all(p == BLACK for p in region(fr, 0, 7, N, 1)))
        self.assertEqual(fr[15 * N], scenes.SEC_C)
        self.assertEqual(scenes.clock_frame(12, 34, 59)[15 * N + 15], scenes.SEC_C)

    def test_out_of_range_wraps(self):
        self.assertEqual(scenes.clock_frame(24, 60), scenes.clock_frame(0, 0))


class BadgeTest(unittest.TestCase):
    def test_badge_only_touches_corner(self):
        base = [(200, 100, 50)] * 256
        for kind in ("busy", "confirm"):
            for t in (0, 0.5, 1.0, 3.3):
                out = scenes.apply_badge(base, kind, t)
                self.assertTrue(valid(out))
                for y in range(N):
                    for x in range(N):
                        if not (x >= scenes.BADGE_X - 1 and y < 4):
                            self.assertEqual(out[y * N + x], base[y * N + x])
        self.assertEqual(base, [(200, 100, 50)] * 256)  # 不改原帧

    def test_busy_animates_confirm_blinks(self):
        base = [BLACK] * 256
        a = scenes.apply_badge(base, "busy", 0)
        b = scenes.apply_badge(base, "busy", 0.5)
        self.assertNotEqual(a, b)
        self.assertEqual(scenes.apply_badge(base, "busy", 0.1), a)   # 半秒内不变：限频
        on = scenes.apply_badge(base, "confirm", 0)
        off = scenes.apply_badge(base, "confirm", 0.5)
        self.assertIn(scenes.CONFIRM_C, on)
        self.assertNotIn(scenes.CONFIRM_C, off)

    def test_clock_badge_uses_bottom_row(self):
        fr = scenes.clock_frame(8, 8, 30)
        out = scenes.apply_badge(fr, "busy", 0, "clock")
        self.assertEqual(out[:15 * N], fr[:15 * N])                  # 数字不被挡
        self.assertIn(scenes.BUSY_C, out[15 * N:])

    def test_eyes_badge_does_not_cover_eyes(self):
        fr = scenes.eyes_frame(1.0)
        out = scenes.apply_badge(fr, "busy", 0, "eyes")
        self.assertEqual(out[4 * N:], fr[4 * N:])


class PromptTest(unittest.TestCase):
    def test_prompts(self):
        frames = {k: scenes.prompt_frame(k) for k in ("success", "failure", "confirm")}
        for k, fr in frames.items():
            self.assertTrue(valid(fr))
            self.assertGreater(sum(p != BLACK for p in fr), 15)
        self.assertIn(scenes.OK_C, frames["success"])
        self.assertIn(scenes.FAIL_C, frames["failure"])
        self.assertIn(scenes.CONFIRM_C, frames["confirm"])
        self.assertEqual(len({tuple(f) for f in frames.values()}), 3)


if __name__ == "__main__":
    unittest.main()
