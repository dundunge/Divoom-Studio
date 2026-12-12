#!/usr/bin/env python3
"""AI 任务状态 → 屏幕小图标（control.json 里 "ai_enabled": true 才开，默认关）。

读哪里：每个任务根目录下的 <job_id>/status.json，只取 state / startedAt / endedAt / updatedAt /
workerPid / ttl 这几个字段，不读正文、日志、标题。默认根目录：
    本项目 tmp/ai-jobs/      （ai-team 的任务）
    本项目 tmp/ai-status/    （下面这个 CLI 写的 Claude Code / Codex 本地标准化状态）
另可在 control.json 写 "ai_roots": ["/某个/目录"]，或环境变量 DIVOOM_AI_ROOTS（用 : 分隔）显式追加。

屏幕上：有任务在跑 → 右上角蓝色转圈；有任务等确认 → 琥珀色闪 "!"（优先于转圈）；
任务新完成 / 失败 / 进入等确认 → 整屏对勾 / 叉 / 问号 2.5 秒（同一个事件只提示一次，过期不提示）。

本地写状态 CLI（不碰用户全局 hooks，要用请自己挂到项目级 hooks，示例见 docs/scenes.md）：
    python3 ai_status.py set <id> running|waiting|done|failed|cancelled [--source 名字] [--pid N] [--ttl 秒]
    python3 ai_status.py hook --source claude-code < 事件JSON     # Claude Code hook：stdin 收事件
    python3 ai_status.py hook --source codex '<事件JSON>'          # Codex notify：最后一个参数是事件
    python3 ai_status.py clear <id>
    python3 ai_status.py list [--root 目录 ...]                    # 只打印 id 和状态；给了 --root 只看这些根
"""
import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import sys
import secrets
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOTS = (os.path.join(HERE, "tmp", "ai-jobs"), os.path.join(HERE, "tmp", "ai-status"))
LOCAL_ROOT = DEFAULT_ROOTS[1]

BUSY = {"running", "queued", "pending", "starting", "started", "working", "busy", "in_progress", "active"}
CONFIRM = {"waiting", "needs_input", "needs_confirmation", "awaiting_input", "awaiting_approval",
           "approval", "permission", "blocked", "confirm", "input_required"}
SUCCESS = {"done", "success", "succeeded", "completed", "complete", "finished", "ok"}
FAILURE = {"failed", "failure", "error", "errored", "timeout", "timed_out", "killed", "crashed"}
WRITABLE = ("running", "waiting", "done", "failed", "cancelled")

SCAN_EVERY = 2.0
FRESH_S = 90.0            # 结束超过这么久的不再提示
MAX_AGE = 2 * 86400       # status.json 两天没动过就不看了
BUSY_MAX_AGE = 6 * 3600   # 没有 pid、也没写 ttl 的"在跑"，6 小时没更新算过期
DEFAULT_TTL = 1800        # CLI 写的 running / waiting 默认 30 分钟没刷新就过期
MAX_FILE = 64 * 1024
MAX_ENTRIES = 300
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

PROMPT_S = 2.5
PROMPT_GAP = 1.5          # 两次提示之间至少空这么久
PENDING_MAX_AGE = 20.0    # 排队太久（比如暂停中）的提示直接丢掉
PRIORITY = {"failure": 3, "confirm": 2, "success": 1}


def kind_of(state):
    s = str(state or "").strip().lower().replace("-", "_").replace(" ", "_")
    if s in BUSY:
        return "busy"
    if s in CONFIRM:
        return "confirm"
    if s in SUCCESS:
        return "success"
    if s in FAILURE:
        return "failure"
    return None                                # cancelled 等：不提示


def parse_time(v):
    """ISO 8601（带 Z 也行）或 epoch 秒 → epoch 秒；不认识返回 None。"""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if v > 0 else None
    if isinstance(v, str) and v.strip():
        try:
            d = _dt.datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if d.tzinfo is None:
            d = d.astimezone()
        return d.timestamp()
    return None


PID_MAX = 2 ** 31 - 1                       # pid_t 范围；再大 os.kill 会 OverflowError


def pid_alive(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or not 1 <= pid <= PID_MAX:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    except OverflowError:
        return False
    return True


def env_roots(env=None):
    raw = (os.environ if env is None else env).get("DIVOOM_AI_ROOTS", "")
    return tuple(p for p in raw.split(os.pathsep) if p.strip())


def resolve_roots(extra=(), defaults=True):
    out = []
    base = tuple(DEFAULT_ROOTS) + tuple(env_roots()) if defaults else ()
    for r in base + tuple(extra):
        p = os.path.abspath(os.path.expanduser(str(r)))
        if p not in out:
            out.append(p)
    return out


def read_record(path, dir_fd=None):
    """只读最少必要字段。文件不对（太大、不是普通文件、软链、坏 JSON）返回 None。
    给了 dir_fd 时 path 是相对这个已打开目录的文件名。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as fp:
            st = os.fstat(fp.fileno())
            if not (st.st_mode & 0o170000 == 0o100000) or st.st_size > MAX_FILE:
                return None
            data = json.loads(fp.read(MAX_FILE + 1).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("workerPid")
    pid = pid if isinstance(pid, int) and not isinstance(pid, bool) and 1 <= pid <= PID_MAX else None
    ttl = data.get("ttl")
    try:
        ttl = float(ttl) if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ttl > 0 else None
    except OverflowError:                        # 超大整数 ttl
        ttl = None
    if ttl is not None and (ttl != ttl or ttl == float("inf")):   # NaN / 无穷大不算 ttl
        ttl = None
    return {"kind": kind_of(data.get("state")), "started": parse_time(data.get("startedAt")),
            "ended": parse_time(data.get("endedAt")), "updated": parse_time(data.get("updatedAt")),
            "pid": pid, "ttl": ttl, "mtime": st.st_mtime}


class AIStatus:
    """扫描任务根目录：返回（在跑数，等确认数，新事件列表）。只在 mtime 变了时重读文件。"""

    def __init__(self, roots=(), wall=time.time, alive=pid_alive, defaults=True):
        self.roots = resolve_roots(roots, defaults)
        self.wall, self.alive = wall, alive
        self._cache = {}          # path -> (mtime_ns, size, record)
        self._kinds = {}          # path -> 上一次扫到的类别（只在类别变化时出事件）
        self._baseline = False

    def _entries(self, now):
        for root in self.roots:
            try:
                it = list(os.scandir(root))
            except OSError:
                continue
            got = []
            for e in it:
                if e.name.startswith(("_", ".")) or not ID_RE.match(e.name):
                    continue
                try:
                    if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                        continue
                    p = os.path.join(e.path, "status.json")
                    st = os.lstat(p)
                except OSError:
                    continue
                if now - st.st_mtime > MAX_AGE:
                    continue
                got.append((st.st_mtime_ns, st.st_size, p))
            got.sort(reverse=True)
            yield from got[:MAX_ENTRIES]

    def scan(self, listing=None):
        """listing 给一个列表时，顺带把本轮看到的 (状态文件路径, 类别) 追加进去（CLI list 用，只遍历一次）。"""
        now = self.wall()
        busy = confirm = 0
        events, kinds = [], {}
        for mtime_ns, size, p in self._entries(now):
            try:                                     # 单条记录出任何错都只跳过它，不连累别的任务
                b, c, ev = self._one(p, mtime_ns, size, now, kinds, listing)
            except Exception:
                kinds[p] = (mtime_ns, size, None)
                self._kinds[p] = None
                continue
            busy += b
            confirm += c
            events += ev
        self._cache = kinds
        self._kinds = {p: v for p, v in self._kinds.items() if p in kinds}
        self._baseline = True
        return busy, confirm, events

    def _one(self, p, mtime_ns, size, now, kinds, listing):
        """一条状态文件：返回 (算不算在跑 0/1, 算不算等确认 0/1, 新事件列表)。"""
        c = self._cache.get(p)
        if c and c[0] == mtime_ns and c[1] == size:
            rec = c[2]
        else:
            rec = read_record(p)
        kinds[p] = (mtime_ns, size, rec)
        k = rec["kind"] if rec else None
        prev = self._kinds.get(p)
        self._kinds[p] = k
        if not k:
            return 0, 0, []
        if listing is not None:
            listing.append((p, k))
        touched = rec["updated"] or rec["mtime"]
        if k == "busy":
            return int(bool(self._busy_live(rec, now))), 0, []
        if k == "confirm":
            if now - touched > (rec["ttl"] or DEFAULT_TTL):
                return 0, 0, []
            stamp = touched
        else:
            stamp = rec["ended"] or touched
        # 只在"变成"这个状态时提示一次；启动时已有的、结束太久的都不提示
        ev = [k] if k != prev and self._baseline and now - stamp <= FRESH_S else []
        return 0, int(k == "confirm"), ev

    def _busy_live(self, rec, now):
        if rec["pid"] is not None:
            if not self.alive(rec["pid"]):           # 进程没了 = 过期的"在跑"，不显示
                return False
        # 写了 ttl 的：pid 活着也得按时刷新；只有 pid（ai-team 任务）的进程在也最多算 6 小时，
        # 防旧记录的 pid 被系统复用后一直转圈；两样都没有也按 6 小时算
        touched = rec["updated"] or rec["mtime"]
        return now - touched <= (rec["ttl"] or BUSY_MAX_AGE)


class AIWatcher:
    """后台线程每 2 秒扫一次，render 里只取结果，不做文件 IO，不卡推屏。"""

    def __init__(self, roots=(), every=SCAN_EVERY, status=None, start=True, log=None):
        self.status = status or AIStatus(roots)
        self.every = every
        self.log = log                               # 可选：扫描出错时记一笔（同样的错只记一次）
        self._last_err = None
        self._lock = threading.Lock()
        self._busy = self._confirm = 0
        self._events = []
        self._stop = threading.Event()
        if start:
            threading.Thread(target=self._run, name="ai-status", daemon=True).start()

    def poll(self):
        try:
            busy, confirm, events = self.status.scan()
        except Exception as e:
            with self._lock:                         # 扫不了就当没有：不把旧计数一直挂在屏幕上
                self._busy = self._confirm = 0
            msg = f"{type(e).__name__}: {e}"
            if self.log is not None and msg != self._last_err:
                try:
                    self.log(f"AI 状态扫描出错（已清零）：{msg}")
                except Exception:
                    pass
            self._last_err = msg
            return
        self._last_err = None
        with self._lock:
            self._busy, self._confirm = busy, confirm
            self._events = (self._events + events)[-8:]

    def _run(self):
        while not self._stop.is_set():
            self.poll()
            self._stop.wait(self.every)

    def take(self):
        with self._lock:
            ev, self._events = self._events, []
            return self._busy, self._confirm, ev

    def close(self):
        self._stop.set()


class Presenter:
    """把计数和事件变成画面上要显示的东西：('prompt', kind) / ('badge', busy|confirm) / None。
    同时到来的多个事件合并成一次提示（失败 > 等确认 > 成功），提示之间有间隔，排太久就丢。"""

    def __init__(self):
        self.reset()

    def reset(self):
        self.prompt = None          # (kind, 开始时刻)
        self.pending = None         # (kind, 到达时刻)
        self.next_ok = 0.0

    def update(self, now, busy, confirm, events):
        for k in events:
            if k in PRIORITY and (self.pending is None or PRIORITY[k] >= PRIORITY[self.pending[0]]):
                self.pending = (k, now)
        if self.prompt and now - self.prompt[1] >= PROMPT_S:
            self.prompt = None
            self.next_ok = now + PROMPT_GAP
        if self.pending and now - self.pending[1] > PENDING_MAX_AGE:
            self.pending = None
        if self.prompt is None and self.pending and now >= self.next_ok:
            self.prompt, self.pending = (self.pending[0], now), None
        if self.prompt:
            return ("prompt", self.prompt[0])
        if confirm:
            return ("badge", "confirm")
        if busy:
            return ("badge", "busy")
        return None


# ====================== 本地写状态 CLI ======================
def _iso(t):
    return _dt.datetime.fromtimestamp(t, _dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def safe_id(job_id):
    if not isinstance(job_id, str) or not ID_RE.match(job_id) or job_id.startswith(("_", ".")):
        raise ValueError("id 只能用字母、数字、. _ -，且以字母或数字开头（最长 128）")
    return job_id


def hashed_id(prefix, raw):
    """会话 id 不落盘原文，只存短哈希。"""
    return f"{prefix}-{hashlib.sha256(str(raw).encode('utf-8')).hexdigest()[:12]}"


def _open_job_dir(root, job_id, create):
    """打开任务子目录，返回目录 fd。子目录是软链或不是目录就拒绝，之后的读写都相对这个 fd，
    不会顺着软链改写 / 删除别处的文件。create=False 且目录不存在时返回 None。"""
    d = os.path.join(root, job_id)
    if create:
        os.makedirs(root, mode=0o700, exist_ok=True)
        try:
            os.mkdir(d, 0o700)
        except FileExistsError:
            pass
    try:
        return os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if create:
            raise
        return None
    except OSError:
        if os.path.islink(d) or not os.path.isdir(d):
            raise ValueError(f"任务目录不是普通目录（可能是软链），拒绝改动：{job_id}") from None
        raise


def write_status(job_id, state, root=LOCAL_ROOT, source=None, pid=None, ttl=None, now=None):
    job_id = safe_id(job_id)
    if state not in WRITABLE:
        raise ValueError(f"state 只能是 {'/'.join(WRITABLE)}")
    now = time.time() if now is None else now
    dfd = _open_job_dir(root, job_id, create=True)
    try:
        _write_record(dfd, state, source, pid, ttl, now)
    finally:
        os.close(dfd)
    return os.path.join(root, job_id, "status.json")


def _write_record(dfd, state, source, pid, ttl, now):
    old = read_record("status.json", dir_fd=dfd) or {}
    started = old.get("started") if old.get("kind") in ("busy", "confirm") else None  # 上一轮结束了就是新一轮
    rec = {"state": state, "startedAt": _iso(started or now), "updatedAt": _iso(now)}
    if state in ("done", "failed", "cancelled"):
        rec["endedAt"] = _iso(now)
    if source:
        rec["source"] = str(source)[:32]
    if isinstance(pid, int) and pid > 0:
        rec["workerPid"] = pid
    if state in ("running", "waiting"):
        rec["ttl"] = int(ttl) if ttl and ttl > 0 else DEFAULT_TTL
    tmp = f".status-{os.getpid()}-{secrets.token_hex(6)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(rec, fp, ensure_ascii=False)
        # 原子替换，读的一方不会读到半个文件；status.json 若是软链只会被替换掉，不会写到链接目标
        os.replace(tmp, "status.json", src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except OSError:
            pass
        raise


def clear_status(job_id, root=LOCAL_ROOT):
    job_id = safe_id(job_id)
    dfd = _open_job_dir(root, job_id, create=False)
    if dfd is None:
        return
    try:
        try:
            os.unlink("status.json", dir_fd=dfd)           # 软链本身被删，不碰链接目标
        except FileNotFoundError:
            pass
    finally:
        os.close(dfd)
    try:
        os.rmdir(os.path.join(root, job_id))              # 只删空目录；软链在上面就被拒绝了
    except OSError:
        pass


# Claude Code hook 事件 → 状态（只看事件名和 notification_type，不读提示词/工具参数/对话内容）
CLAUDE_EVENTS = {"UserPromptSubmit": "running", "PreToolUse": "running", "PostToolUse": "running",
                 "PermissionRequest": "waiting", "Notification": "waiting", "Stop": "done",
                 "StopFailure": "failed", "SessionEnd": None}
IGNORED_NOTIFICATIONS = {"idle_prompt", "auth_success"}


def map_event(source, ev):
    """返回 (id, state)；state 为 None 表示删掉记录；整个返回 None 表示不处理。"""
    if not isinstance(ev, dict):
        return None
    if source == "codex":
        if ev.get("type") != "agent-turn-complete":
            return None
        sid = ev.get("thread-id") or ev.get("thread_id") or ev.get("session_id") or "default"
        return hashed_id("cx", sid), "done"
    name = ev.get("hook_event_name")
    if name not in CLAUDE_EVENTS:
        return None
    if name == "Notification" and ev.get("notification_type") in IGNORED_NOTIFICATIONS:
        return None
    return hashed_id("cc", ev.get("session_id") or "default"), CLAUDE_EVENTS[name]


def _read_event(args):
    raw = args.event if args.event is not None else sys.stdin.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def main(argv=None):
    ap = argparse.ArgumentParser(description="写 / 查本地 AI 任务状态（给 Divoom 屏幕显示用）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set", help="写一条状态")
    s.add_argument("id")
    s.add_argument("state", choices=WRITABLE)
    s.add_argument("--source", default=None)
    s.add_argument("--pid", type=int, default=None, help="干活的进程 pid（进程没了就当过期）")
    s.add_argument("--ttl", type=float, default=None, help="running/waiting 多少秒没刷新算过期，默认 1800")
    s.add_argument("--root", default=LOCAL_ROOT)
    h = sub.add_parser("hook", help="从 Claude Code / Codex 的事件 JSON 写状态")
    h.add_argument("--source", choices=("claude-code", "codex"), required=True)
    h.add_argument("--root", default=LOCAL_ROOT)
    h.add_argument("event", nargs="?", default=None, help="事件 JSON（不给就读 stdin）")
    c = sub.add_parser("clear", help="删掉一条状态")
    c.add_argument("id")
    c.add_argument("--root", default=LOCAL_ROOT)
    ls = sub.add_parser("list", help="列出当前状态（只有 id 和状态）")
    ls.add_argument("--root", action="append", default=[])
    a = ap.parse_args(argv)
    try:
        if a.cmd == "set":
            write_status(a.id, a.state, a.root, a.source, a.pid, a.ttl)
        elif a.cmd == "clear":
            clear_status(a.id, a.root)
        elif a.cmd == "hook":
            m = map_event(a.source, _read_event(a))
            if m:                                        # hook 失败也只静默退出 0，不打断 AI 工具
                if m[1] is None:
                    clear_status(m[0], a.root)
                else:
                    write_status(m[0], m[1], a.root, a.source)
        else:
            st = AIStatus(a.root, defaults=not a.root)    # 给了 --root 就只看这些，不混入默认 / 环境变量根
            seen = []
            busy, confirm, _ = st.scan(seen)              # 遍历一次，所有根目录的任务都列出
            for p, k in seen:
                print(f"{os.path.basename(os.path.dirname(p))}\t{k}")
            print(f"在跑 {busy}，等确认 {confirm}")
    except (ValueError, OSError) as e:
        if a.cmd == "hook":
            return 0
        print(f"失败：{e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
