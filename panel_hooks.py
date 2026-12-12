"""面板 ↔ Python 的接口：ledfx_bridge.py / dance.py 调 Hooks，面板从 stdout 读 "DIVOOM " 行。

    from panel_hooks import Hooks
    hooks = Hooks()
    hooks.status("connecting")          # connecting/connected/reconnecting/paused/audio_error/stopping
    hooks.audio(rms)                    # 音频线程里调，rms 为 0~1 的原始均方根
    fr = hooks.render(ddp_frame_or_None, time.monotonic())   # 返回要推的 RGB 帧（量化前）或 None
    hooks.sent(fr, ms)                  # 推屏成功后调：256 个 RGB tuple + 这一帧耗时毫秒
    hooks.control(ctl_dict)             # control.json 有变动时把整份 dict 传进来

方法都是同步的、线程安全、不抛异常（出错只会让这一次调用什么也不做）。
只有环境变量 DIVOOM_PANEL=1 时才往 stdout 写 DIVOOM 行，每行一个 JSON，只带变了的字段：
    state  上面 6 种之一        audio  active / silent / error
    frame  768 字节 RGB 的 base64（预览，限频）
    ms     最近 1 秒平均每帧毫秒  fps  最近 2 秒推屏帧率（停推 1.5 秒归零）
    scene  music / eyes / clock / ai（dance.py 报 music）
DIVOOM 行直接写到原始 stdout（sys.__stdout__），不经过桥接的 Tee，不进 bridge.log。
场景（scene=auto|clock）与 AI 状态图标只在 render() 里生效，所以只对 LedFx 桥接有效。详见 docs/scenes.md。
"""
import base64
import collections
import json
import math
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

PREFIX = "DIVOOM "
STATES = ("connecting", "connected", "reconnecting", "paused", "audio_error", "stopping")
SCENE_MODES = ("music", "auto", "clock")

PREVIEW_EVERY = 0.25      # 预览帧最多 4 次/秒
STATS_EVERY = 1.0         # ms / fps 最多 1 次/秒
IDLE_S = 1.5              # 这么久没推屏，fps 报 0
FPS_WINDOW = 2.0
HEARTBEAT_S = 1.5         # 定期把 state/audio/scene/fps 全量重发一次，面板漏行也能自愈
TICK_S = 0.5              # 后台小线程多久检查一次（只在 DIVOOM_PANEL=1 时启动）

# 音量防抖：响到 RMS_ON 以上持续 ACTIVE_HOLD 秒算"有声音"，低于 RMS_OFF 持续 SILENT_HOLD 秒算"静音"
RMS_ON, RMS_OFF = 0.0015, 0.001
ACTIVE_HOLD = 0.25
DIP_S = 0.15              # 有声音时中间短暂掉下去不算断
SILENT_HOLD = 1.0
BLIP_S = 2.0              # 静音中冒出来不到 2 秒的声音（提示音、点击声）不重置静音计时
AUDIO_STALE = 3.0         # 这么久收不到音频数据，当作静音
WAKE_JUMP = 10.0          # 墙钟比单调时钟多走这么多秒，认为电脑睡眠后醒来


def panel_enabled(env=None):
    return (os.environ if env is None else env).get("DIVOOM_PANEL", "").strip() == "1"


def encode_frame(fr):
    """256 个 RGB → 768 字节 → base64 字符串；格式不对返回 None。"""
    try:
        if fr is None or len(fr) != 256:
            return None
        raw = bytes(max(0, min(255, int(v))) for p in fr for v in p)
        if len(raw) != 768:
            return None
        return base64.b64encode(raw).decode("ascii")
    except Exception:
        return None


def _finite(x, lo=None, hi=None):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def _truthy(v):
    return v is True or v == 1 or (isinstance(v, str) and v.strip().lower() in ("1", "true", "on", "yes"))


def _default_ai_factory(roots):
    import ai_status
    return ai_status.AIWatcher(roots)


class Hooks:
    def __init__(self, out=None, enabled=None, clock=time.monotonic, wall=time.time,
                 localtime=time.localtime, scene="music", ticker=True, ai_factory=None):
        self._lock = threading.RLock()
        self._enabled = panel_enabled() if enabled is None else bool(enabled)
        self._out = out if out is not None else sys.__stdout__
        if self._out is None:
            self._enabled = False
        self._clock, self._wall, self._localtime = clock, wall, localtime
        now = clock()
        # ---- 面板输出 ----
        self._shown = {}                     # 已经发出去的字段值
        self._last_b64 = None
        self._pending = None                 # 限频期间到达的最新预览帧
        self._next_preview = self._next_stats = 0.0
        self._next_beat = now + HEARTBEAT_S
        self._sends = collections.deque(maxlen=64)
        self._ms_acc = []
        self._last_send = None
        self._state = None
        self._scene = scene
        # ---- 音量 / 静音计时 ----
        self._active = False
        self._audio_seen = False
        self._audio_err = False
        self._audio_t = None
        self._loud_since = self._last_loud = self._quiet_since = None
        self._active_since = None
        self._prev_silent = None
        self._silent_since = now             # 刚启动当作刚开始静音
        self._offset = wall() - now          # 墙钟 - 单调时钟，用来发现睡眠
        # ---- 场景 / AI ----
        self._mode = "music"
        self._ai_enabled = False
        self._ai_roots = None
        self._ai = None
        self._ai_factory = ai_factory or _default_ai_factory
        self._presenter = None
        self._last_music = None
        self._last_out = None
        self._last_scene_drawn = None
        self._eyes_t0 = now
        self._closed = threading.Event()
        if self._enabled and ticker:
            threading.Thread(target=self._ticker, name="panel-hooks", daemon=True).start()

    # ================= 对外方法 =================
    def status(self, state):
        try:
            if state not in STATES:
                return
            now = self._clock()
            with self._lock:
                self._state = state
                fields = {"state": state}
                if state == "audio_error":
                    self._audio_err = True
                    fields["audio"] = "error"
                elif state != "stopping" and self._audio_err:
                    # 桥接只在采集和推流都恢复后才报别的状态；本地采集有数据不代表推流好了
                    self._audio_err = False
                    fields["audio"] = self._audio_word()
                if state != "connected":     # 暂停、重连、退出时立即把 fps 归零
                    self._sends.clear()
                    self._ms_acc.clear()
                    fields["fps"] = 0.0
                if "scene" not in self._shown:
                    fields["scene"] = self._scene
                self._last_out = None        # 连接状态变了，下一次 render 一定给帧（重连后要重推）
                self._tick(now)
                self._emit(fields)
        except Exception:
            pass

    def audio(self, rms):
        try:
            v = _finite(rms, 0.0, 1.0) or 0.0
            now = self._clock()
            with self._lock:
                self._feed_audio(v, now)
                self._tick(now)
        except Exception:
            pass

    def sent(self, fr, ms):
        try:
            now = self._clock()
            ms = _finite(ms, 0.0, 600000.0)
            with self._lock:
                self._sends.append(now)
                self._last_send = now
                if ms is not None and len(self._ms_acc) < 1000:
                    self._ms_acc.append(ms)
                if not self._enabled:
                    return
                try:
                    self._pending = list(fr)
                except TypeError:
                    self._pending = None
                self._tick(now)
                self._emit(self._due(now))
        except Exception:
            pass

    def control(self, ctl):
        try:
            if not isinstance(ctl, dict):
                return
            mode = ctl.get("scene", "music")
            mode = mode if mode in SCENE_MODES else "music"
            ai_on = _truthy(ctl.get("ai_enabled", False))
            roots = ctl.get("ai_roots")
            roots = tuple(str(r) for r in roots[:8] if isinstance(r, str) and r.strip()) \
                if isinstance(roots, list) else ()
            with self._lock:
                if mode != self._mode:
                    self._mode = mode
                    self._last_out = None
                if ai_on and (not self._ai_enabled or roots != self._ai_roots):
                    self._stop_ai()
                    self._ai = self._ai_factory(roots)
                    from ai_status import Presenter
                    self._presenter = Presenter()
                elif not ai_on and self._ai_enabled:
                    self._stop_ai()
                self._ai_enabled, self._ai_roots = ai_on, roots
        except Exception:
            pass

    def render(self, fr, now=None):
        """fr：LedFx 最新一帧（或 None = 没有新帧）。返回要推的帧，或 None = 这次不用推。"""
        try:
            now = self._clock() if now is None else float(now)
            with self._lock:
                self._tick(now)
                if fr is not None:
                    if len(fr) != 256:
                        fr = None
                    else:
                        self._last_music = fr
                if self._state == "paused":
                    return None
                return self._compose(fr, now)
        except Exception:
            return fr if fr is not None and len(fr) == 256 else None

    def close(self):
        self._closed.set()
        with self._lock:
            self._stop_ai()

    # ================= 场景 =================
    def silent_for(self, now=None):
        """静音了多少秒（有声音时返回 None）。"""
        now = self._clock() if now is None else now
        with self._lock:
            if self._active or self._silent_since is None:
                return None
            return max(0.0, now - self._silent_since)

    def _compose(self, fr, now):
        import scenes
        silent = None if self._active or self._silent_since is None else max(0.0, now - self._silent_since)
        scene = scenes.pick_scene(self._mode, silent)
        overlay = None
        if self._presenter is not None and self._ai is not None:
            busy, confirm, events = self._ai.take()
            overlay = self._presenter.update(now, busy, confirm, events)
        shown = "ai" if overlay and overlay[0] == "prompt" else scene
        changed = shown != self._last_scene_drawn
        if changed:
            if scene == "eyes" and self._last_scene_drawn not in ("eyes", "ai"):
                self._eyes_t0 = now
            self._last_scene_drawn = shown
            self._last_out = None
            self._set_scene(shown)
        if shown == "ai":
            out = scenes.prompt_frame(overlay[1])
        else:
            if scene == "music":
                base = fr if fr is not None else (self._last_music if (changed or overlay) else None)
                if base is None:
                    return None
            elif scene == "eyes":
                base = scenes.eyes_frame(now - self._eyes_t0, sleepy=silent is not None
                                         and silent >= scenes.SLEEPY_AFTER)
            else:
                lt = self._localtime(self._wall())
                base = scenes.clock_frame(lt.tm_hour, lt.tm_min, lt.tm_sec)
            out = scenes.apply_badge(base, overlay[1], now, scene) if overlay else base
        if fr is None and out == self._last_out:
            return None
        self._last_out = out
        return out

    def _set_scene(self, name):
        self._scene = name
        self._emit({"scene": name})

    def _stop_ai(self):
        if self._ai is not None:
            try:
                self._ai.close()
            except Exception:
                pass
        self._ai = self._presenter = None

    # ================= 音量防抖 =================
    def _feed_audio(self, v, now):
        self._audio_t = now
        first = not self._audio_seen
        self._audio_seen = True
        if v >= RMS_ON or (self._active and v >= RMS_OFF):
            if self._loud_since is None or (self._last_loud is not None and now - self._last_loud > DIP_S):
                self._loud_since = now
            self._last_loud = now
            self._quiet_since = None
            if not self._active and now - self._loud_since >= ACTIVE_HOLD:
                self._active = True
                self._active_since = self._loud_since
                self._prev_silent, self._silent_since = self._silent_since, None
                self._last_out = None
        else:
            if self._quiet_since is None:
                self._quiet_since = now
            if self._last_loud is not None and now - self._last_loud > DIP_S:
                self._loud_since = None
            if self._active and now - self._quiet_since >= SILENT_HOLD:
                self._go_silent(self._quiet_since)
        if first or self._shown.get("audio") != self._audio_word():
            self._emit({"audio": self._audio_word()})

    def _go_silent(self, since):
        self._active = False
        started = since if self._active_since is None else self._active_since
        if self._prev_silent is not None and since - started < BLIP_S:
            self._silent_since = self._prev_silent      # 短暂的声音不打断原来的静音计时
        else:
            self._silent_since = since
        self._prev_silent = None
        self._loud_since = None

    def _audio_word(self):
        if self._audio_err:
            return "error"
        return "active" if self._active else "silent"

    # ================= 定时检查 =================
    def _ticker(self):
        while not self._closed.wait(TICK_S):
            try:
                now = self._clock()
                with self._lock:
                    self._tick(now)
                    self._emit(self._due(now, stats=False))
            except Exception:
                pass

    def _tick(self, now):
        # 睡眠醒来：单调时钟（macOS 上睡眠时不走）和墙钟拉开了
        offset = self._wall() - now
        jump = offset - self._offset
        self._offset = offset
        if abs(jump) > WAKE_JUMP:
            self._sends.clear()
            self._ms_acc.clear()
            self._last_out = None
            if self._presenter is not None:
                self._presenter.reset()
            if self._active:
                self._active = False
                self._silent_since = now
            elif self._silent_since is not None and jump > 0:
                self._silent_since -= jump          # 睡着这段也一直是静音
            self._loud_since = self._quiet_since = self._prev_silent = None
            self._audio_t = now
        # 太久没收到音频数据：当作静音
        if self._active and self._audio_t is not None and now - self._audio_t > AUDIO_STALE:
            self._go_silent(self._audio_t)
            self._emit({"audio": self._audio_word()})
        if not self._enabled:
            return
        if self._last_send is not None and now - self._last_send > IDLE_S and self._shown.get("fps") != 0.0:
            self._sends.clear()
            self._emit({"fps": 0.0})
        if now >= self._next_beat:
            self._next_beat = now + HEARTBEAT_S
            full = {k: self._shown[k] for k in ("state", "audio", "scene", "fps") if k in self._shown}
            self._emit(full, force=True)

    def _due(self, now, stats=True):
        """到点的预览帧和统计数字。"""
        fields = {}
        if self._pending is not None and now >= self._next_preview:
            b64 = encode_frame(self._pending)
            self._pending = None
            if b64 is not None and b64 != self._last_b64:
                self._last_b64 = b64
                fields["frame"] = b64
                self._next_preview = now + PREVIEW_EVERY
        if stats and now >= self._next_stats and self._sends:
            self._next_stats = now + STATS_EVERY
            if self._ms_acc:
                fields["ms"] = round(sum(self._ms_acc) / len(self._ms_acc), 1)
                self._ms_acc.clear()
            fields["fps"] = round(self._fps(now), 1)
        return fields

    def _fps(self, now):
        ts = [t for t in self._sends if now - t <= FPS_WINDOW]
        if len(ts) < 2 or ts[-1] <= ts[0]:
            return 0.0
        return (len(ts) - 1) / (ts[-1] - ts[0])

    # ================= 写 stdout =================
    def _emit(self, fields, force=False):
        if not self._enabled or not fields:
            return
        d = {}
        for k, v in fields.items():
            if k == "frame":
                d[k] = v
            elif force or self._shown.get(k) != v:
                d[k] = v
                self._shown[k] = v
        if not d:
            return
        try:
            self._out.write(PREFIX + json.dumps(d, separators=(",", ":"), allow_nan=False) + "\n")
            self._out.flush()
        except (OSError, ValueError, AttributeError):
            self._enabled = False               # 面板关了 / 管道断了：之后不再写
