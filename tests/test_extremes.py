"""极端输入回归：长期断连后的重连退避、压色（含 Pillow getdata 弃用）。
运行：.venv-ledfx/bin/python -I -m unittest discover -s tests -p 'test_extremes.py'"""
import os
import sys
import unittest
import warnings

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge_core import MAX_COLORS, backoff, reduce_colors  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
