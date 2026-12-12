"""ai_status.py 离线测试：只读最少字段、过期/重复/并发、pid 失效、CLI 写状态、hook 事件映射。
全部在临时目录里跑，不碰真实 tmp/ai-jobs。"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import ai_status  # noqa: E402
from ai_status import AIStatus, AIWatcher, Presenter  # noqa: E402


def iso(t):
    return ai_status._iso(t)


class Wall:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


class ScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.wall = Wall()
        self.alive = {}

    def tearDown(self):
        self.tmp.cleanup()

    def job(self, jid, **fields):
        d = os.path.join(self.root, jid)
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "status.json")
        with open(p, "w") as fp:
            json.dump(fields, fp)
        st = os.stat(p)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1000))  # 保证 mtime 变化
        return p

    def st(self):
        s = AIStatus((), wall=self.wall, alive=lambda pid: self.alive.get(pid, False))
        s.roots = [self.root]
        return s

    def test_busy_confirm_counts_and_pid(self):
        s = self.st()
        self.alive[111] = True
        self.job("a-1", state="running", workerPid=111, startedAt=iso(self.wall.t))
        self.job("a-2", state="running", workerPid=222)          # 进程没了 → 过期
        self.job("a-3", state="waiting", updatedAt=iso(self.wall.t))
        self.job("a-4", state="cancelled")
        self.job("_slots", state="running", workerPid=111)       # 下划线目录不算
        busy, confirm, ev = s.scan()
        self.assertEqual((busy, confirm, ev), (1, 1, []))        # 首次扫描只建基线，不提示

    def test_transition_events_once(self):
        s = self.st()
        self.alive[5] = True
        self.job("j1", state="running", workerPid=5)
        self.job("old", state="done", endedAt=iso(self.wall.t - 30))
        self.assertEqual(s.scan()[2], [])                       # 已经结束的旧任务不提示
        self.wall.t += 2
        self.job("j1", state="done", workerPid=5, endedAt=iso(self.wall.t))
        self.assertEqual(s.scan()[2], ["success"])
        self.wall.t += 2
        self.job("j1", state="done", workerPid=5, endedAt=iso(self.wall.t - 2), progress={"x": 1})
        self.assertEqual(s.scan()[2], [])                        # 文件又被改但还是 done：不重复
        self.assertEqual(s.scan()[2], [])

    def test_stale_end_not_shown(self):
        s = self.st()
        s.scan()
        self.job("late", state="failed", endedAt=iso(self.wall.t - 600))
        self.assertEqual(s.scan()[2], [])
        self.job("fresh", state="failed", endedAt=iso(self.wall.t - 5))
        self.assertEqual(s.scan()[2], ["failure"])

    def test_concurrent_events(self):
        s = self.st()
        s.scan()
        self.job("x1", state="done", endedAt=iso(self.wall.t))
        self.job("x2", state="failed", endedAt=iso(self.wall.t))
        self.job("x3", state="needs_input", updatedAt=iso(self.wall.t))
        busy, confirm, ev = s.scan()
        self.assertEqual(sorted(ev), ["confirm", "failure", "success"])
        self.assertEqual(confirm, 1)

    def test_ttl_and_no_pid_busy(self):
        s = self.st()
        self.job("t1", state="running", updatedAt=iso(self.wall.t - 100), ttl=60)
        self.job("t2", state="running", updatedAt=iso(self.wall.t - 100), ttl=600)
        self.job("t3", state="waiting", updatedAt=iso(self.wall.t - 4000))
        self.assertEqual(s.scan()[:2], (1, 0))

    def test_pid_and_ttl_combined(self):
        """pid 活着但写了 ttl 且过期 → 不算在跑；pid 没了即使 ttl 没过也不算；只有 pid 不写 ttl：
        6 小时内算在跑，超过 6 小时没更新不算（防旧 pid 被系统复用后一直转圈）。"""
        s = self.st()
        self.alive[9] = True
        self.job("p1", state="running", workerPid=9, updatedAt=iso(self.wall.t - 100), ttl=60)
        self.job("p2", state="running", workerPid=9, updatedAt=iso(self.wall.t - 10), ttl=60)
        self.job("p3", state="running", workerPid=8, updatedAt=iso(self.wall.t - 10), ttl=60)
        self.job("p4", state="running", workerPid=9, updatedAt=iso(self.wall.t - 7 * 3600))
        self.job("p5", state="running", workerPid=9, updatedAt=iso(self.wall.t - 5 * 3600))
        self.assertEqual(s.scan()[:2], (2, 0))                   # p2 + p5

    def test_reused_pid_without_ttl_expires_after_6h(self):
        s = self.st()
        self.alive[9] = True
        self.job("old", state="running", workerPid=9, updatedAt=iso(self.wall.t - ai_status.BUSY_MAX_AGE - 60))
        self.assertEqual(s.scan()[0], 0)
        self.job("old", state="running", workerPid=9, updatedAt=iso(self.wall.t - 60))
        self.assertEqual(s.scan()[0], 1)

    def test_bad_files_ignored(self):
        s = self.st()
        d = os.path.join(self.root, "bad1")
        os.makedirs(d)
        with open(os.path.join(d, "status.json"), "w") as fp:
            fp.write("{not json")
        d = os.path.join(self.root, "big")
        os.makedirs(d)
        with open(os.path.join(d, "status.json"), "w") as fp:
            fp.write(json.dumps({"state": "running", "pad": "x" * (ai_status.MAX_FILE + 10)}))
        self.job("list", )
        with open(os.path.join(self.root, "list", "status.json"), "w") as fp:
            fp.write("[1, 2]")
        target = tempfile.mkdtemp()
        try:
            with open(os.path.join(target, "status.json"), "w") as fp:
                json.dump({"state": "running", "updatedAt": iso(self.wall.t)}, fp)
            os.symlink(target, os.path.join(self.root, "link"))   # 软链目录不跟
            self.assertEqual(s.scan(), (0, 0, []))
        finally:
            os.unlink(os.path.join(target, "status.json"))
            os.rmdir(target)

    def test_only_minimal_fields(self):
        p = self.job("m", state="running", title="秘密标题", progress={"note": "正文"},
                     workerPid=7, startedAt=iso(self.wall.t))
        rec = ai_status.read_record(p)
        self.assertEqual(set(rec), {"kind", "started", "ended", "updated", "pid", "ttl", "mtime"})
        self.assertNotIn("秘密标题", repr(rec))

    def test_missing_root_ok(self):
        s = self.st()
        s.roots = [os.path.join(self.root, "nope")]
        self.assertEqual(s.scan(), (0, 0, []))

    def test_parse_time(self):
        import datetime as dt
        want = dt.datetime(2026, 12, 12, 10, 4, 30, tzinfo=dt.timezone.utc).timestamp()
        self.assertAlmostEqual(ai_status.parse_time("2026-12-12T10:04:30.000Z"), want)
        self.assertIsNone(ai_status.parse_time("garbage"))
        self.assertIsNone(ai_status.parse_time(True))
        self.assertEqual(ai_status.parse_time(12.5), 12.5)

    def test_real_layout_shape(self):
        """和 tmp/ai-jobs 一样的结构：多余字段、progress、_keys/_slots 目录。"""
        s = self.st()
        os.makedirs(os.path.join(self.root, "_keys"))
        self.alive[42] = True
        self.job("claude-20261212-020240-fb5de0", id="x", seat="claude", state="running",
                 workerPid=42, startedAt=iso(self.wall.t), progress={"note": "..."})
        self.assertEqual(s.scan()[:2], (1, 0))

    def test_watcher_take(self):
        st = self.st()
        w = AIWatcher(status=st, start=False)
        w.poll()
        self.job("w", state="done", endedAt=iso(self.wall.t))
        w.poll()
        self.assertEqual(w.take(), (0, 0, ["success"]))
        self.assertEqual(w.take(), (0, 0, []))
        w.close()

    def test_out_of_range_pid_coexists_with_good_jobs(self):
        """workerPid 超出 pid 范围（会让 os.kill 溢出）只影响它自己，其他任务照常计数。"""
        s = AIStatus([self.root], wall=self.wall, defaults=False)      # 用真的 pid_alive；不扫真实目录
        self.job("huge", state="running", workerPid=2 ** 63, updatedAt=iso(self.wall.t))
        self.job("neg", state="running", workerPid=-5, updatedAt=iso(self.wall.t))
        self.job("ttl", state="running", ttl=10 ** 400, updatedAt=iso(self.wall.t))
        self.job("good", state="running", workerPid=os.getpid(), updatedAt=iso(self.wall.t))
        self.job("ask", state="waiting", updatedAt=iso(self.wall.t))
        busy, confirm, _ = s.scan()
        self.assertEqual(confirm, 1)
        self.assertEqual(busy, 4)                                      # 坏 pid 当没 pid、按时间算；都不崩
        self.assertFalse(ai_status.pid_alive(2 ** 63))
        self.assertFalse(ai_status.pid_alive(0))
        self.assertIsNone(ai_status.read_record(os.path.join(self.root, "huge", "status.json"))["pid"])

    def test_one_bad_record_does_not_zero_others(self):
        s = self.st()
        self.alive[9] = True
        self.job("good", state="running", workerPid=9, updatedAt=iso(self.wall.t))
        self.job("bad", state="running", workerPid=9, updatedAt=iso(self.wall.t))
        real = s._busy_live

        def picky(rec, now):
            if rec["mtime"] == os.stat(os.path.join(self.root, "bad", "status.json")).st_mtime:
                raise OverflowError("坏记录")
            return real(rec, now)
        s._busy_live = picky
        self.assertEqual(s.scan()[0], 1)

    def test_watcher_scan_error_clears_counts(self):
        """scan() 抛异常：计数清零（不把旧的在跑 / 等确认一直挂在屏幕上），不崩，同样的错只记一次。"""
        st = self.st()
        self.alive[9] = True
        self.job("b", state="running", workerPid=9, updatedAt=iso(self.wall.t))
        logs = []
        w = AIWatcher(status=st, start=False, log=logs.append)
        w.poll()
        self.assertEqual(w.take()[:2], (1, 0))

        def boom(*a, **k):
            raise OSError("目录被删了")
        st.scan = boom
        w.poll()
        w.poll()
        self.assertEqual(w.take()[:2], (0, 0))
        self.assertEqual(len(logs), 1)
        self.assertIn("目录被删了", logs[0])
        AIWatcher(status=st, start=False).poll()                   # 不给 log 也不崩
        w.close()

    def test_scan_cost(self):
        s = self.st()
        for i in range(200):
            self.job(f"j{i}", state="done", endedAt=iso(self.wall.t - 3600))
        s.scan()
        t = time.perf_counter()
        s.scan()
        self.assertLess(time.perf_counter() - t, 0.2)


class PresenterTest(unittest.TestCase):
    def test_badges_priority(self):
        p = Presenter()
        self.assertIsNone(p.update(0, 0, 0, []))
        self.assertEqual(p.update(0, 2, 0, []), ("badge", "busy"))
        self.assertEqual(p.update(0, 2, 1, []), ("badge", "confirm"))

    def test_prompt_duration_gap_and_merge(self):
        p = Presenter()
        self.assertEqual(p.update(0, 1, 0, ["success", "failure", "success"]), ("prompt", "failure"))
        self.assertEqual(p.update(1, 1, 0, ["success"]), ("prompt", "failure"))   # 不打断当前提示
        self.assertEqual(p.update(2.6, 1, 0, []), ("badge", "busy"))             # 间隔期
        self.assertEqual(p.update(4.2, 1, 0, []), ("prompt", "success"))
        self.assertEqual(p.update(7.0, 0, 0, []), None)

    def test_pending_expires(self):
        p = Presenter()
        p.update(0, 0, 0, ["success"])
        p.update(0.5, 0, 0, ["failure"])
        self.assertEqual(p.update(30, 0, 0, []), None)       # 排太久的直接丢

    def test_reset(self):
        p = Presenter()
        p.update(0, 0, 0, ["failure"])
        p.reset()
        self.assertIsNone(p.update(0.1, 0, 0, []))


class CLITest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, jid):
        with open(os.path.join(self.root, jid, "status.json")) as fp:
            return json.load(fp)

    def test_set_lifecycle(self):
        ai_status.write_status("s1", "running", self.root, "codex", now=1000)
        r = self.read("s1")
        self.assertEqual(r["state"], "running")
        self.assertEqual(r["ttl"], ai_status.DEFAULT_TTL)
        ai_status.write_status("s1", "done", self.root, now=1010)
        r = self.read("s1")
        self.assertEqual(ai_status.parse_time(r["startedAt"]), 1000)
        self.assertEqual(ai_status.parse_time(r["endedAt"]), 1010)
        self.assertNotIn("ttl", r)
        ai_status.write_status("s1", "running", self.root, now=1020)
        self.assertEqual(ai_status.parse_time(self.read("s1")["startedAt"]), 1020)  # 新一轮
        ai_status.clear_status("s1", self.root)
        self.assertFalse(os.path.exists(os.path.join(self.root, "s1")))

    def test_rejects_bad_ids_and_states(self):
        for bad in ("../x", "a/b", "", ".hidden", "_slots", "x" * 200):
            with self.assertRaises(ValueError):
                ai_status.write_status(bad, "running", self.root)
        with self.assertRaises(ValueError):
            ai_status.write_status("ok", "evil", self.root)
        self.assertEqual(os.listdir(self.root), [])

    def test_map_events(self):
        m = ai_status.map_event
        cid, st = m("claude-code", {"hook_event_name": "UserPromptSubmit", "session_id": "abc",
                                    "prompt": "不该被读"})
        self.assertEqual(st, "running")
        self.assertTrue(cid.startswith("cc-") and "abc" not in cid)
        self.assertEqual(m("claude-code", {"hook_event_name": "Stop", "session_id": "abc"}), (cid, "done"))
        self.assertEqual(m("claude-code", {"hook_event_name": "Notification", "session_id": "abc",
                                           "notification_type": "permission_prompt"}), (cid, "waiting"))
        self.assertIsNone(m("claude-code", {"hook_event_name": "Notification",
                                            "notification_type": "idle_prompt"}))
        self.assertEqual(m("claude-code", {"hook_event_name": "SessionEnd", "session_id": "abc"}), (cid, None))
        self.assertIsNone(m("claude-code", {"hook_event_name": "Whatever"}))
        self.assertIsNone(m("claude-code", "not a dict"))
        xid, st = m("codex", {"type": "agent-turn-complete", "thread-id": "t1", "last-assistant-message": "x"})
        self.assertEqual(st, "done")
        self.assertTrue(xid.startswith("cx-"))
        self.assertIsNone(m("codex", {"type": "other"}))

    def run_cli(self, *args, stdin="", env=None):
        e = {k: v for k, v in os.environ.items() if k != "DIVOOM_AI_ROOTS"}
        e.update(env or {})
        return subprocess.run([sys.executable, "-I", os.path.join(HERE, "ai_status.py"), *args],
                              input=stdin, capture_output=True, text=True, timeout=20, env=e)

    def test_list_all_roots_once_and_only_selected(self):
        with tempfile.TemporaryDirectory() as r2, tempfile.TemporaryDirectory() as other:
            ai_status.write_status("in-one", "running", self.root)
            ai_status.write_status("in-two", "done", r2)
            ai_status.write_status("not-mine", "waiting", other)
            r = self.run_cli("list", "--root", self.root, "--root", r2, env={"DIVOOM_AI_ROOTS": other})
            self.assertEqual(r.returncode, 0, r.stderr)
            lines = r.stdout.splitlines()
            self.assertIn("in-one\tbusy", lines)
            self.assertIn("in-two\tsuccess", lines)
            self.assertNotIn("not-mine", r.stdout)               # 环境变量 / 默认根不混进来
            self.assertEqual(len(lines), 3)                       # 两条任务 + 汇总，各只出现一次
            self.assertEqual(lines[-1], "在跑 1，等确认 0")

    def test_set_clear_refuse_symlinked_job_dir(self):
        with tempfile.TemporaryDirectory() as elsewhere:
            target = os.path.join(elsewhere, "status.json")
            with open(target, "w") as fp:
                fp.write('{"state": "running"}')
            os.symlink(elsewhere, os.path.join(self.root, "evil"))
            with self.assertRaises(ValueError):
                ai_status.write_status("evil", "done", self.root)
            with self.assertRaises(ValueError):
                ai_status.clear_status("evil", self.root)
            with open(target) as fp:
                self.assertEqual(fp.read(), '{"state": "running"}')   # 链接目标原样没动
            self.assertEqual(os.listdir(elsewhere), ["status.json"])
            r = self.run_cli("set", "evil", "done", "--root", self.root)
            self.assertEqual(r.returncode, 2)
            r = self.run_cli("hook", "--source", "codex", "--root", self.root,
                             json.dumps({"type": "agent-turn-complete", "thread-id": "q"}))
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_status_file_symlink_replaced_not_followed(self):
        with tempfile.TemporaryDirectory() as elsewhere:
            target = os.path.join(elsewhere, "keep.json")
            with open(target, "w") as fp:
                fp.write("keep")
            os.makedirs(os.path.join(self.root, "j"))
            os.symlink(target, os.path.join(self.root, "j", "status.json"))
            ai_status.write_status("j", "running", self.root)
            self.assertFalse(os.path.islink(os.path.join(self.root, "j", "status.json")))
            self.assertEqual(self.read("j")["state"], "running")
            os.symlink(target, os.path.join(self.root, "j", "status.json.x"))
            ai_status.clear_status("j", self.root)
            with open(target) as fp:
                self.assertEqual(fp.read(), "keep")

    def test_clear_missing_ok(self):
        ai_status.clear_status("nope", self.root)
        ai_status.clear_status("nope", os.path.join(self.root, "no-root"))

    def test_cli_end_to_end(self):
        r = self.run_cli("set", "job-1", "running", "--root", self.root, "--ttl", "60")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read("job-1")["ttl"], 60)
        r = self.run_cli("hook", "--source", "claude-code", "--root", self.root,
                         stdin=json.dumps({"hook_event_name": "PreToolUse", "session_id": "s",
                                           "tool_input": {"command": "secret"}}))
        self.assertEqual(r.returncode, 0, r.stderr)
        files = [d for d in os.listdir(self.root) if d.startswith("cc-")]
        self.assertEqual(len(files), 1)
        with open(os.path.join(self.root, files[0], "status.json")) as fp:
            self.assertNotIn("secret", fp.read())
        r = self.run_cli("hook", "--source", "claude-code", "--root", self.root, stdin="garbage")
        self.assertEqual(r.returncode, 0)                    # hook 出错也不打断 AI 工具
        r = self.run_cli("set", "../evil", "running", "--root", self.root)
        self.assertEqual(r.returncode, 2)
        r = self.run_cli("hook", "--source", "codex", "--root", self.root,
                         json.dumps({"type": "agent-turn-complete", "thread-id": "q"}))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(any(d.startswith("cx-") for d in os.listdir(self.root)))
        r = self.run_cli("list", "--root", self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("job-1\tbusy", r.stdout)


if __name__ == "__main__":
    unittest.main()
