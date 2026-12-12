"""极端输入回归：长期断连后的重连退避、压色（含 Pillow getdata 弃用）。
运行：.venv-ledfx/bin/python -I -m unittest discover -s tests -p 'test_extremes.py'"""
import os
import sys
import unittest
import warnings
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge_core import MAX_COLORS, Quantizer, backoff, reduce_colors  # noqa: E402


class BackoffExtremes(unittest.TestCase):
    def test_small_attempts(self):
        self.assertEqual([backoff(a) for a in (0, 1, 2, 3, 4, 5)], [1, 1, 2, 4, 8, 15])

    def test_huge_attempts_do_not_overflow(self):
        for a in (1024, 1025, 1468, 10 ** 6, 10 ** 18):
            self.assertEqual(backoff(a), 15.0, a)

    def test_negative_and_custom_cap(self):
        self.assertEqual(backoff(-5), 1.0)
        self.assertEqual(backoff(1468, base=0.5, cap=30.0), 30.0)


class ReduceColorsExtremes(unittest.TestCase):
    @staticmethod
    def rainbow():
        return [((i * 37) % 256, (i * 91) % 256, (i * 13 + 1) % 256) for i in range(256)]

    def test_no_pillow_deprecation_warning(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            out = reduce_colors(self.rainbow(), 16)
        self.assertEqual(len(out), 256)
        self.assertLessEqual(len(set(out)), 16)
        self.assertTrue(all(isinstance(c, tuple) and len(c) == 3 for c in out))

    def test_auto_limit_and_black_kept(self):
        fr = self.rainbow()
        fr[0] = (0, 0, 0)
        out = reduce_colors(fr, 0)
        self.assertLessEqual(len(set(out)), MAX_COLORS)
        self.assertEqual(out[0], (0, 0, 0))

    def test_two_colors_and_untouched(self):
        self.assertLessEqual(len(set(reduce_colors(self.rainbow(), 2))), 2)
        flat = [(255, 0, 0)] * 256
        self.assertIs(reduce_colors(flat, 2), flat)


    def test_two_colors_keep_lone_bright_pixel(self):
        """大片黑底 + 少数亮色压到 2 色：只量化非黑像素，亮色不能被黑底平均成暗色再压黑。"""
        fr = [(0, 0, 0)] * 255 + [(255, 0, 0)]
        self.assertEqual(set(reduce_colors(fr, 2)), {(0, 0, 0), (255, 0, 0)})
        fr = [(0, 0, 0)] * 250 + [(255, 0, 0), (250, 10, 0), (240, 0, 20)] * 2
        out = reduce_colors(fr, 2)
        self.assertEqual(len(set(out)), 2)
        self.assertEqual(out[:250], [(0, 0, 0)] * 250)
        self.assertTrue(all(max(c) > 200 for c in out[250:]))

    def test_dark_group_spanning_threshold_is_one_color(self):
        """跨 DARK=12 的反例：同一个量化暗色不能按原像素拆成纯黑和它自己两种颜色。"""
        fr = [(8, 8, 8)] * 64 + [(12, 12, 12)] * 32 + [(255, 255, 255)] * 160
        out = reduce_colors(fr, 2)
        self.assertLessEqual(len(set(out)), 2)
        self.assertEqual(len(set(out[:96])), 1)                      # 那一组暗像素映成同一个颜色
        self.assertEqual(set(out[96:]), {(255, 255, 255)})

    def test_all_dark_group_becomes_black_as_a_whole(self):
        fr = [(3, 3, 3)] * 64 + [(9, 9, 9)] * 32 + [(255, 255, 255)] * 100 + [(200, 0, 0)] * 60
        out = reduce_colors(fr, 3)
        self.assertLessEqual(len(set(out)), 3)
        self.assertEqual(set(out[:96]), {(0, 0, 0)})

    def test_limit_one_is_safe(self):
        fr = self.rainbow()
        out = reduce_colors(fr, 1)
        self.assertEqual(len(out), 256)
        self.assertEqual(len(set(out)), 1)
        fr[5] = (0, 0, 0)
        self.assertEqual(set(reduce_colors(fr, 1)), {(0, 0, 0)})

    def test_255_boundary_without_black(self):
        fr = [(i % 16 * 16 + 5, i // 16 * 16 + 5, (i * 7) % 250 + 3) for i in range(256)]
        self.assertEqual(len(set(fr)), 256)
        out = reduce_colors(fr, 0)
        self.assertLessEqual(len(set(out)), MAX_COLORS)
        q = Quantizer(0)
        self.assertLessEqual(len(set(q(fr))), MAX_COLORS)             # 不抛"超过 255 色"、不丢帧

    def test_quantizer_enforces_requested_limit(self):
        q = Quantizer(2)
        with mock.patch("bridge_core.reduce_colors", lambda fr, n: [(i, 0, 0) for i in range(3)] + [(0, 0, 0)] * 253):
            with self.assertRaises(ValueError):
                q(self.rainbow())

    def test_with_black_never_exceeds_limit(self):
        import random
        rnd = random.Random(7)
        for limit in (2, 3, 4, 16):
            for _ in range(60):
                nb = rnd.randint(1, 250)
                fr = [(0, 0, 0)] * nb + [tuple(rnd.randint(0, 255) for _ in range(3)) for _ in range(256 - nb)]
                rnd.shuffle(fr)
                out = reduce_colors(fr, limit)
                self.assertLessEqual(len(set(out)), limit)
                self.assertTrue(all(o == (0, 0, 0) for s, o in zip(fr, out) if s == (0, 0, 0)))

    def test_only_dark_sources_become_black(self):
        fr = [(0, 0, 0)] * 200 + [(5, 5, 5), (8, 8, 8)] * 10 + [(200, 200, 0)] * 18 + [(0, 0, 255)] * 18
        out = reduce_colors(fr, 4)
        self.assertLessEqual(len(set(out)), 4)
        self.assertEqual(out[200:220], [(0, 0, 0)] * 20)            # 本来就极暗的才压黑
        self.assertTrue(all(o != (0, 0, 0) for o in out[220:]))


if __name__ == "__main__":
    unittest.main()
