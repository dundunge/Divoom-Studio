"""ledfx_bridge 的进程管理：子进程隔离与回收、单实例锁、LedFx 所有权记录、限大小日志。

为什么要隔离：面板用 Process.interrupt() 停桥接，SIGINT 会发给整个进程组。以前 LedFx 和
audiotap 跟桥接同组，一起被打死，桥接收尾时关效果就全是 Connection refused。
现在子进程各自 start_new_session，只由桥接按顺序收尾。"""
import fcntl
import json
import os
import signal
import subprocess
import tempfile
import threading
import time


def spawn_isolated(args, **kw):
    """新会话 / 新进程组启动：收不到面板发给桥接进程组的 Ctrl+C。"""
    return subprocess.Popen(args, start_new_session=True, **kw)


def _signal(pid, sig, group):
    try:
        if group:
            os.killpg(pid, sig)
        else:
            os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def reap(proc, timeout=3.0, group=True):
    """先 SIGTERM，timeout 秒不走再 SIGKILL，并回收僵尸。返回退出码（不是真进程返回 None）。"""
    if proc is None:
        return None
    if not hasattr(proc, "pid"):                  # WavTap 之类的假进程
        proc.terminate()
        return None
    if proc.poll() is None:
        _signal(proc.pid, signal.SIGTERM, group)
        try:
            return proc.wait(timeout)
        except subprocess.TimeoutExpired:
            _signal(proc.pid, signal.SIGKILL, group)
    try:
        return proc.wait(2)
    except subprocess.TimeoutExpired:
        return None


def ps_field(pid, field):
    """ps 查进程信息（lstart = 启动时间，command = 命令行）；查不到返回 None。"""
    try:
        r = subprocess.run(["ps", "-o", f"{field}=", "-p", str(int(pid))],
                           capture_output=True, text=True, timeout=3)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    out = r.stdout.strip()
    return out if r.returncode == 0 and out else None


class Owned:
    """桥接自己拉起（或接管）的进程：退出时由桥接关掉。popen 为 None = 按 pid 接管的遗留进程。"""

    def __init__(self, pid, popen=None):
        self.pid, self.popen = pid, popen

    def alive(self):
        if self.popen is not None:
            return self.popen.poll() is None
        try:
            os.kill(self.pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def stop(self, timeout=5.0, kill_wait=1.0):
        if self.popen is not None:
            return reap(self.popen, timeout)
        _signal(self.pid, signal.SIGTERM, True)
        end = time.monotonic() + timeout
        while self.alive() and time.monotonic() < end:
            time.sleep(0.1)
        if self.alive():
            _signal(self.pid, signal.SIGKILL, True)
            end = time.monotonic() + kill_wait    # SIGKILL 是异步的：短等它真走，免得调用方紧接着 alive() 误判
            while self.alive() and time.monotonic() < end:
                time.sleep(0.05)
        return None


class OwnerRecord:
    """记下"这个 LedFx 是桥接拉起的"（pid + 启动时间防 pid 复用）。桥接被强杀后留下的 LedFx，
    下次启动可据此接管并在退出时关掉；别人自己开的 LedFx 没有记录，不碰。"""

    def __init__(self, path, marker="ledfx"):
        self.path, self.marker = path, marker

    def save(self, pid):
        """同目录唯一临时文件写完再 os.replace：写一半被强杀也不会留下半截记录；失败删掉临时文件。"""
        rec = {"pid": pid, "lstart": ps_field(pid, "lstart")}
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path) or ".",
                                       prefix=f".{os.path.basename(self.path)}.", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                json.dump(rec, fp)
            os.replace(tmp, self.path)
            tmp = None
        except OSError:
            pass
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def clear(self):
        try:
            os.remove(self.path)
        except OSError:
            pass

    def adopt(self):
        """记录里的进程还在、启动时间对得上、命令行像 LedFx → 返回 pid，否则 None（并清掉旧记录）。"""
        try:
            with open(self.path, encoding="utf-8") as fp:
                rec = json.load(fp)
            pid = int(rec["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        start, cmd = ps_field(pid, "lstart"), ps_field(pid, "command") or ""
        if start and start == rec.get("lstart") and self.marker in cmd:
            return pid
        self.clear()
        return None


class SingleInstance:
    """flock 单实例锁：已有桥接在跑就不再启动，免得抢 DDP 端口、关掉别人的效果。
    进程死了锁自动释放；fd 不继承给子进程。"""

    def __init__(self, path):
        self.path, self.fd = path, None

    def acquire(self):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self.fd = fd
        return True

    def release(self):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None


# ---------------- 日志 ----------------
def rotate_if_big(path, max_bytes, backups=1):
    """path 超过 max_bytes 就挪成 path.1（旧的 .1 挪成 .2…，最多 backups 份）。"""
    try:
        if os.path.getsize(path) <= max_bytes:
            return False
    except OSError:
        return False
    for i in range(backups, 0, -1):
        src = path if i == 1 else f"{path}.{i - 1}"
        try:
            os.replace(src, f"{path}.{i}")
        except OSError:
            pass
    return True


class LogFile:
    """每行带时间的日志文件，超过 max_bytes 自动轮转（线程安全，写失败不影响桥接）。"""

    def __init__(self, path, max_bytes=2_000_000, backups=1):
        self.path, self.max_bytes, self.backups = path, max_bytes, backups
        self.lock = threading.Lock()
        self.bol = True
        rotate_if_big(path, max_bytes, backups)
        self.fp = open(path, "a", encoding="utf-8")
        self.size = self.fp.tell()

    def write(self, text):
        with self.lock:
            try:
                for part in text.splitlines(keepends=True):
                    if self.bol:
                        part = time.strftime("%H:%M:%S ") + part
                    self.fp.write(part)
                    self.size += len(part.encode("utf-8", "replace"))
                    self.bol = part.endswith("\n")
                self.fp.flush()
                if self.size > self.max_bytes and self.bol:
                    self.fp.close()
                    rotate_if_big(self.path, 0, self.backups)
                    self.fp = open(self.path, "a", encoding="utf-8")
                    self.size = 0
            except (OSError, ValueError):
                pass

    def close(self):
        with self.lock:
            try:
                self.fp.close()
            except OSError:
                pass


class Tee:
    """stdout/stderr 同时写到日志文件。面板退出后管道断了（BrokenPipe）也不能打断收尾。"""

    def __init__(self, stream, log):
        self.stream, self.log = stream, log

    def write(self, text):
        try:
            self.stream.write(text)
        except (OSError, ValueError):
            pass
        self.log.write(text)
        return len(text)

    def flush(self):
        try:
            self.stream.flush()
        except (OSError, ValueError):
            pass

    def isatty(self):
        return False
