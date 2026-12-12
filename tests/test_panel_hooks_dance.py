"""dance.py 接 panel_hooks 的离线测试：假 audiotap 子进程 → 音量进 hooks；退出必回收子进程。
需要 numpy（用 .venv 跑）；不连蓝牙、不起真 audiotap。"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
try:
    import numpy  # noqa: F401
    import dance
except ImportError:                               # pragma: no cover
    dance = None
from panel_hooks import Hooks  # noqa: E402

# 假 audiotap：持续往 stdout 写 float32 正弦波（响）或零（静音），直到被杀
FAKE = r"""
import math, struct, sys, time
loud = sys.argv[1] == "loud"
blk = struct.pack("<512f", *[(0.3 * math.sin(i / 5) if loud else 0.0) for i in range(512)])
out = sys.stdout.buffer
while True:
    out.write(blk); out.flush(); time.sleep(0.005)
"""


@unittest.skipIf(dance is None, "需要 numpy / dance.py")
class DanceHooksTest(unittest.TestCase):
    def spawn(self, mode):
        return subprocess.Popen([sys.executable, "-I", "-c", FAKE, mode], stdout=subprocess.PIPE)

    def test_audio_thread_feeds_hooks_and_reaps(self):
        buf = io.StringIO()
        st = dance.State()
        st.hooks = Hooks(out=buf, enabled=True, ticker=False)
        st.proc = self.spawn("loud")
        th = threading.Thread(target=dance.audio_thread, args=(st,), daemon=True)
        th.start()
        time.sleep(0.8)
        st.alive = False
        dance.stop_audiotap(st.proc)
        th.join(3)
        self.assertFalse(th.is_alive())
        self.assertIsNotNone(st.proc.poll())     # 子进程已回收
        audio = [json.loads(ln[7:]).get("audio") for ln in buf.getvalue().splitlines()]
        self.assertIn("active", audio)

    def test_audiotap_dies_reports_audio_error(self):
        buf = io.StringIO()
        st = dance.State()
        st.hooks = Hooks(out=buf, enabled=True, ticker=False)
        st.proc = subprocess.Popen([sys.executable, "-I", "-c", "pass"], stdout=subprocess.PIPE)
        dance.audio_thread(st)                    # audiotap 自己退了
        self.assertFalse(st.alive)
        self.assertIn('"state":"audio_error"', buf.getvalue())

    def test_stop_audiotap_kills_stubborn(self):
        p = subprocess.Popen([sys.executable, "-I", "-c",
                              "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"],
                             stdout=subprocess.PIPE)
        time.sleep(0.3)
        t = time.monotonic()
        dance.stop_audiotap(p, wait=0.5)
        self.assertIsNotNone(p.poll())
        self.assertLess(time.monotonic() - t, 3)
        dance.stop_audiotap(p)                    # 重复调用安全
        dance.stop_audiotap(None)

    def test_require_address_used(self):
        src = Path(HERE, "dance.py").read_text(encoding="utf-8")
        self.assertIn("require_address()", src)
        self.assertNotIn("connect(ADDR)", src)
        bench = Path(HERE, "bench.py").read_text(encoding="utf-8")
        self.assertIn("connect(require_address())", bench)



@unittest.skipIf(dance is None, "需要 numpy / dance.py")
class DanceControlTest(unittest.TestCase):
    """坏 control.json 不让推屏循环崩；只做容错，不碰编舞 / 画面。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(dance, "CONTROL", os.path.join(self.tmp.name, "control.json"))
        p.start()
        self.addCleanup(p.stop)
        self.out = io.StringIO()
        r = contextlib.redirect_stdout(self.out)
        r.__enter__()
        self.addCleanup(r.__exit__, None, None, None)

    def write(self, text):
        with open(dance.CONTROL, "w", encoding="utf-8") as fp:
            fp.write(text)

    def test_bad_or_non_dict_json_ignored(self):
        for text in ("{坏", "[1, 2]", "3", "null", '"pet"'):
            self.write(text)
            ctl, m = dance.read_control(None)
            self.assertIsNone(ctl, text)
            self.assertIsNotNone(m)
        self.assertIn("不是 JSON 对象", self.out.getvalue())
        self.write('{"pet": "block", "sens": 1.5}')
        ctl, _ = dance.read_control(None)
        self.assertEqual((ctl["pet"], ctl["sens"], ctl["delay"]), ("block", 1.5, 0.0))

    def test_apply_control_validates_and_clamps(self):
        st = dance.State()
        choreo = mock.Mock(pet="eyes")
        ctl = {**dance.DEFAULT_CTL, "pet": "dragon", "sens": "很灵", "delay": 99, "lead": None,
               "brightness": True, "pause": True}
        bright, paused = dance.apply_control(st, choreo, ctl)
        self.assertEqual(choreo.pet, "eyes")                       # 不认识的角色不换
        self.assertEqual(st.sens, 1.0)                              # 非法保持原值
        self.assertEqual(st.delay, dance.DELAY_MAX)                 # 钳到上限
        self.assertEqual(st.lead, dance.LEAD)
        self.assertIsNone(bright)                                   # bool 不当亮度
        self.assertTrue(paused)
        for v, want in ((150, 100), (-5, 0), ("40", 40), (float("nan"), None), ([1], None)):
            self.assertEqual(dance.apply_control(st, choreo, {**dance.DEFAULT_CTL, "brightness": v})[0],
                             want, v)
        dance.apply_control(st, choreo, {**dance.DEFAULT_CTL, "sens": 0.01, "delay": -1, "lead": 0.3})
        self.assertEqual((st.sens, st.delay, st.lead), (0.2, 0.0, 0.3))

    def test_huge_integers_do_not_crash(self):
        st = dance.State()
        choreo = mock.Mock(pet="eyes")
        huge = 10 ** 400
        bright, _ = dance.apply_control(st, choreo, {**dance.DEFAULT_CTL, "sens": huge, "delay": -huge,
                                                     "lead": huge, "brightness": huge})
        self.assertEqual((st.sens, st.delay, st.lead, bright), (1.0, 0.0, dance.LEAD, None))
        self.write('{"brightness": %d}' % huge)                     # 从文件读进来同样不崩
        ctl, _ = dance.read_control(None)
        self.assertIsNone(dance.apply_control(st, choreo, ctl)[0])

    def test_pause_parsed_strictly(self):
        st = dance.State()
        choreo = mock.Mock(pet="eyes")
        for v, cur, want in ((True, False, True), (False, True, False), ("false", True, False),
                             ("TRUE", False, True), (" False ", True, False),
                             (1, False, False), ("yes", True, True), (None, True, True)):
            got = dance.apply_control(st, choreo, {**dance.DEFAULT_CTL, "pause": v}, cur)[1]
            self.assertIs(got, want, (v, cur))
        self.assertIn("pause 只能是", self.out.getvalue())

    def test_cli_delay_clamped_with_notice(self):
        self.assertEqual(dance.clamp_delay(0.3), 0.3)
        self.assertEqual(dance.clamp_delay(5.0), dance.DELAY_MAX)
        self.assertEqual(dance.clamp_delay(-1.0), 0.0)
        self.assertIn("超出 0~0.8 秒", self.out.getvalue())
        src = Path(HERE, "dance.py").read_text(encoding="utf-8")
        self.assertIn("范围 0~{DELAY_MAX}", src)                       # --help 写明了范围

    def test_pending_bounded(self):
        st = dance.State()
        for i in range(1000):
            st.pending.append((i, {}))
        self.assertEqual(len(st.pending), dance.PENDING_MAX)
        self.assertEqual(st.pending[0][0], 1000 - dance.PENDING_MAX)   # 丢的是最旧的


if __name__ == "__main__":
    unittest.main()
