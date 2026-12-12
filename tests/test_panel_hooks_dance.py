"""dance.py 接 panel_hooks 的离线测试：假 audiotap 子进程 → 音量进 hooks；退出必回收子进程。
需要 numpy（用 .venv 跑）；不连蓝牙、不起真 audiotap。"""
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
