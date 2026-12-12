"""可选扩展：项目目录下有 panel_hooks.py（提供 Hooks 类）就加载，没有就全部空操作。

约定（全是同步方法，都可以不实现；抛异常只记日志、不影响推屏）：
    status(state)        状态变化时调：connecting / connected / reconnecting / paused / audio_error / stopping
    sent(fr, ms)         每推出一帧：已发的 RGB 列表（256 个元组）、这帧蓝牙耗时毫秒
    audio(rms)           音频线程里每 1/60 秒一次：归一化音量 0~1
    render(fr, now)      fr = LedFx 新帧（RGB 列表）或 None（静音没新帧 / 没 DDP，限频 IDLE_RENDER_HZ），
                         now = time.monotonic()。返回要推的帧（会再压色）；返回 None = 不改（fr 为 None 时就不推）。
                         暂停时不调用。调用频率随推屏/来帧变化，动画请按 now 计时，别按调用次数。
    control(ctl)         control.json 有变化时传整份 dict
"""
import threading
import time

from bridge_core import validate_frame

STATES = ("connecting", "connected", "reconnecting", "paused", "audio_error", "stopping")
IDLE_RENDER_HZ = 10
SLOW_RENDER_S = 0.05                              # render 超过这么久就提醒（它跑在事件循环里）


def load_hooks(log=print):
    try:
        import panel_hooks
    except ModuleNotFoundError as e:
        if e.name != "panel_hooks":
            log(f"panel_hooks 导入失败（缺依赖 {e.name}），不用扩展")
        return HookProxy(None, log)
    except Exception as e:
        log(f"panel_hooks 导入失败，不用扩展：{type(e).__name__}: {e}")
        return HookProxy(None, log)
    try:
        impl = panel_hooks.Hooks()
    except Exception as e:
        log(f"panel_hooks.Hooks() 创建失败，不用扩展：{type(e).__name__}: {e}")
        return HookProxy(None, log)
    log("已加载扩展 panel_hooks")
    return HookProxy(impl, log)


class HookProxy:
    def __init__(self, impl, log=print):
        self.impl, self.log = impl, log
        self._lock = threading.Lock()
        self._last_err = {}

    def has(self, name):
        return callable(getattr(self.impl, name, None))

    def _report(self, name, msg):
        now = time.monotonic()
        with self._lock:                          # 同一个钩子的错误 10 秒内只记一次
            if now - self._last_err.get(name, -1e9) < 10:
                return
            self._last_err[name] = now
        self.log(f"扩展 {name}() 出错（已忽略）：{msg}")

    def _call(self, name, *args):
        fn = getattr(self.impl, name, None)
        if not callable(fn):
            return None
        try:
            return fn(*args)
        except Exception as e:
            self._report(name, f"{type(e).__name__}: {e}")
            return None

    def status(self, state):
        self._call("status", state)

    def sent(self, fr, ms):
        self._call("sent", list(fr), ms)

    def audio(self, rms):
        self._call("audio", rms)

    def control(self, ctl):
        self._call("control", dict(ctl))

    def render(self, fr, now):
        t = time.monotonic()
        out = self._call("render", None if fr is None else list(fr), now)
        if time.monotonic() - t > SLOW_RENDER_S:
            self._report("render", f"太慢（{(time.monotonic() - t) * 1000:.0f} ms），会拖慢推屏")
        if out is None:
            return None
        try:
            return validate_frame(out)
        except ValueError as e:
            self._report("render", e)
            return None


class StatusBoard:
    """把蓝牙连接、暂停、音频故障、退出合成一个状态，变化时才通知 hooks.status。
    优先级：stopping > audio_error > connecting/reconnecting > paused > connected。"""

    def __init__(self, emit):
        self.emit = emit
        self.link = "connecting"
        self.paused = False
        self.errors = set()                       # 音频故障来源：tap / ws / fatal
        self.stopping = False
        self.state = None

    def set(self, link=None, paused=None, stopping=None, error=None, ok=None):
        if link is not None:
            self.link = link
        if paused is not None:
            self.paused = paused
        if stopping is not None:
            self.stopping = stopping
        if error:
            self.errors.add(error)
        if ok:
            self.errors.discard(ok)
        if self.stopping:
            st = "stopping"
        elif self.errors:
            st = "audio_error"
        elif self.link != "connected":
            st = self.link
        else:
            st = "paused" if self.paused else "connected"
        if st != self.state:
            self.state = st
            self.emit(st)
        return st
