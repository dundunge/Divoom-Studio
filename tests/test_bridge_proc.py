"""bridge_proc 离线单测：子进程隔离与回收、单实例锁、LedFx 所有权、限大小日志。
只起无害的 python sleep 子进程，不碰 LedFx / audiotap / 蓝牙。"""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge_proc as bp  # noqa: E402

SLEEPER = [sys.executable, "-IB", "-c", "import time; time.sleep(30)"]
STUBBORN = [sys.executable, "-IB", "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('ready', flush=True); time.sleep(30)"]


class SpawnTests(unittest.TestCase):
    def test_child_has_own_group_and_session(self):
        p = bp.spawn_isolated(SLEEPER)
        try:
            self.assertEqual(os.getpgid(p.pid), p.pid)
            self.assertNotEqual(os.getpgid(p.pid), os.getpgid(0))
            self.assertEqual(os.getsid(p.pid), p.pid)
        finally:
            code = bp.reap(p, 2)
        self.assertIsNotNone(code)
        self.assertIsNotNone(p.poll())

    def test_reap_escalates_to_kill(self):
        p = bp.spawn_isolated(STUBBORN, stdout=subprocess.PIPE)
        p.stdout.readline()
        t = time.monotonic()
        code = bp.reap(p, 0.3)
        p.stdout.close()
        self.assertEqual(code, -9)
        self.assertLess(time.monotonic() - t, 3)

    def test_reap_fake_and_none(self):
        class Fake:
            stopped = False

            def terminate(self):
                self.stopped = True
        f = Fake()
        self.assertIsNone(bp.reap(f))
        self.assertTrue(f.stopped)
        self.assertIsNone(bp.reap(None))

    def test_owned_by_pid(self):
        p = bp.spawn_isolated(SLEEPER)
        o = bp.Owned(p.pid)
        self.assertTrue(o.alive())
        o.stop(2)
        p.wait(2)                                 # 测试里它其实是我们的子进程，替 launchd 回收
        self.assertFalse(o.alive())


    def test_adopted_stubborn_process_really_gone_after_stop(self):
        """接管的遗留进程不理 SIGTERM：SIGKILL 后 stop() 要短等它真走，返回时 alive() 就该是 False。"""
        p = bp.spawn_isolated(STUBBORN, stdout=subprocess.PIPE)
        p.stdout.readline()
        threading.Thread(target=p.wait, daemon=True).start()      # 替 launchd 回收（测试里它是我们的子进程）
        o = bp.Owned(p.pid)
        try:
            o.stop(0.3, kill_wait=2.0)
            self.assertFalse(o.alive())
        finally:
            p.stdout.close()
            bp.reap(p, 1)


class OwnerTests(unittest.TestCase):
    def test_adopt_only_matching_process(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "owner.json")
            p = bp.spawn_isolated(SLEEPER + ["ledfx-test-marker"])
            try:
                rec = bp.OwnerRecord(path)
                rec.save(p.pid)
                self.assertEqual(rec.adopt(), p.pid)
                self.assertIsNone(bp.OwnerRecord(path, marker="not-there").adopt())
                self.assertFalse(os.path.exists(path))   # 对不上就清掉记录
            finally:
                bp.reap(p, 2)
            rec.save(p.pid)                           # 进程已经没了
            self.assertIsNone(rec.adopt())

    def test_adopt_rejects_reused_pid(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "owner.json")
            p = bp.spawn_isolated(SLEEPER + ["ledfx"])
            try:
                with open(path, "w") as fp:
                    fp.write('{"pid": %d, "lstart": "Mon Jan  1 00:00:00 2001"}' % p.pid)
                self.assertIsNone(bp.OwnerRecord(path).adopt())
            finally:
                bp.reap(p, 2)


    def test_save_is_atomic_and_cleans_tmp(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "owner.json")
            rec = bp.OwnerRecord(path)
            with mock.patch.object(bp, "ps_field", lambda pid, f: "Mon Jan  1 00:00:00 2001"):
                rec.save(4321)
                with open(path, encoding="utf-8") as fp:
                    self.assertEqual(fp.read(), '{"pid": 4321, "lstart": "Mon Jan  1 00:00:00 2001"}')
                with mock.patch.object(bp.os, "replace", side_effect=OSError("盘满了")):
                    rec.save(99)                                  # 失败不抛、旧记录不坏
            self.assertEqual(os.listdir(d), ["owner.json"])
            with open(path, encoding="utf-8") as fp:
                self.assertIn("4321", fp.read())


class LockTests(unittest.TestCase):
    def test_single_instance(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "bridge.lock")
            a, b = bp.SingleInstance(path), bp.SingleInstance(path)
            self.assertTrue(a.acquire())
            self.assertFalse(b.acquire())
            a.release()
            self.assertTrue(b.acquire())
            b.release()


class LogTests(unittest.TestCase):
    def test_rotation_bounds_size(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "bridge.log")
            log = bp.LogFile(path, max_bytes=300, backups=2)
            for i in range(100):
                log.write(f"第 {i} 行日志\n")
            log.fp.close()
            self.assertTrue(os.path.exists(path + ".1"))
            self.assertTrue(os.path.exists(path + ".2"))
            self.assertFalse(os.path.exists(path + ".3"))
            for f in (path, path + ".1", path + ".2"):
                self.assertLess(os.path.getsize(f), 400)
            with open(path, encoding="utf-8") as fp:
                last = fp.read().splitlines()[-1]
            self.assertRegex(last, r"^\d\d:\d\d:\d\d 第 99 行日志$")

    def test_rotate_if_big_at_start(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ledfx.log")
            with open(path, "w") as fp:
                fp.write("x" * 100)
            self.assertFalse(bp.rotate_if_big(path, 1000))
            self.assertTrue(bp.rotate_if_big(path, 10))
            self.assertFalse(os.path.exists(path))
            self.assertTrue(os.path.exists(path + ".1"))

    def test_tee_survives_broken_pipe(self):
        class Broken:
            def write(self, _):
                raise BrokenPipeError

            def flush(self):
                raise BrokenPipeError

        with tempfile.TemporaryDirectory() as d:
            log = bp.LogFile(os.path.join(d, "b.log"))
            t = bp.Tee(Broken(), log)
            self.assertEqual(t.write("还在写\n"), 4)
            t.flush()
            log.fp.close()
            with open(os.path.join(d, "b.log"), encoding="utf-8") as fp:
                self.assertIn("还在写", fp.read())


if __name__ == "__main__":
    unittest.main()
