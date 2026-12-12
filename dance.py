"""声音律动：抓 Mac 正在播放的声音，分析底鼓/军鼓/频谱/能量，让小宠物在屏幕上跳舞。

运行（需在 Claude 输入框用 ! 运行）：
    .venv/bin/python -I dance.py                 # 正式运行，Ctrl+C 退出
    .venv/bin/python -I dance.py --delay 0.1     # 画面比声音快就调大（秒）
    .venv/bin/python -I dance.py --demo          # 不连音箱：用合成音乐生成预览 demo.gif
    .venv/bin/python -I dance.py --pet block     # 换角色：eyes 大眼睛（默认）/ fox / block
    .venv/bin/python -I dance.py --selftest      # 只测鼓点检测

运行中可热切换：改项目里的 control.json（每秒读一次），字段
    {"pet": "eyes|fox|block", "sens": 1.0, "delay": 0.0, "brightness": null|0~100, "pause": false,
     "lead": 0.15}
    lead：节拍预测的提前量（秒），画面还慢就调大、抢拍就调小；面板保存时会丢掉这个字段，回到默认

画面与编舞见 stage.py；声音来源 audiotap/audiotap（需「屏幕与系统录音」权限）。
"""
import argparse
import asyncio
import collections
import os
import signal
import subprocess
import sys
import threading
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from push import push_frame, require_address  # noqa: E402
from stage import Choreo  # noqa: E402
from panel_hooks import Hooks  # noqa: E402  面板状态 / 预览 / 音量（DIVOOM_PANEL=1 才输出）

SR = 16000          # audiotap 输出采样率
HOP = 512           # 每次分析 32 ms
FRAME_S = 0.18      # 实测每帧约 180 ms（约 5.6 fps）
LEAD = 0.15         # 从开始推一帧到屏幕亮出来大约多久（节拍预测用它提前起跳）
PENDING_MAX = 32    # 待显示的分析结果最多留这么多（约 1 秒）：推屏卡住时不无界增长
DELAY_MAX = 0.8     # --delay / control.json 的 delay 上限：再大待显示队列装不下


# ====================== 音频分析 ======================
class Onset:
    """某个频段的能量突增检测：自适应阈值 + 不应期。"""

    def __init__(self, mask, refractory, min_ratio):
        self.mask = mask
        self.hist = collections.deque(maxlen=int(1.5 * SR / HOP))
        self.prev = 0.0
        self.last = -1.0
        self.peak = 1e-9
        self.refr = refractory
        self.min_ratio = min_ratio

    def feed(self, power, t, silent):
        e = float(np.sum(power[self.mask]))
        flux = max(0.0, e - self.prev)
        self.prev = e
        self.hist.append(flux)
        self.peak = max(self.peak * 0.999, flux)
        if len(self.hist) < 10 or silent:
            return None
        arr = np.fromiter(self.hist, float)
        thr = np.median(arr) + 1.0 * arr.std()
        if flux > thr and flux > self.min_ratio * self.peak and t - self.last > self.refr:
            self.last = t
            return float(min(1.0, flux / self.peak))
        return None


class Analyzer:
    """每 32 ms 一块音频 → 底鼓、军鼓、响度、中频、16 段频谱。"""

    def __init__(self):
        self.win = np.hanning(HOP)
        fr = np.fft.rfftfreq(HOP, 1 / SR)
        self.kick = Onset((fr >= 40) & (fr <= 180), 0.22, 0.15)
        self.snare = Onset((fr >= 1500) & (fr <= 6000), 0.15, 0.25)
        self.mid_mask = (fr >= 300) & (fr <= 2500)
        edges = np.geomspace(60, 7000, 17)
        self.bands = [(fr >= a) & (fr < b) for a, b in zip(edges[:-1], edges[1:])]
        self.band_peak = np.full(16, 1e-9)
        self.rms_peak = 1e-6
        self.mid_peak = 1e-9
        self.silent = True

    def feed(self, block, t):
        rms = float(np.sqrt(np.mean(block ** 2)))
        self.silent = rms < 1e-3
        power = np.abs(np.fft.rfft(block * self.win)) ** 2
        out = {"t": t, "silent": self.silent,
               "beat": self.kick.feed(power, t, self.silent),
               "snare": self.snare.feed(power, t, self.silent)}
        self.rms_peak = max(self.rms_peak * 0.9995, rms)
        out["rms"] = min(1.0, rms / self.rms_peak)
        mid = float(np.sum(power[self.mid_mask]))
        self.mid_peak = max(self.mid_peak * 0.999, mid)
        out["mid"] = min(1.0, (mid / self.mid_peak) ** 0.5)
        be = np.array([float(np.sum(power[m])) for m in self.bands])
        self.band_peak = np.maximum(self.band_peak * 0.998, be)
        v = np.sqrt(be / self.band_peak) if not self.silent else np.zeros(16)
        out["bars"] = [int(min(3, round(x * 4.5 - 0.3))) for x in v]
        return out


class BeatClock:
    """从底鼓时间估计节拍周期和相位，预测下一拍。

    5 fps 下"听到鼓点再画"至少慢 1 帧（约 0.2~0.3 秒，看着就是慢半拍），
    所以节奏稳的时候改成按预测提前起跳，让跳起那一帧正好和鼓点一起亮出来。"""

    PERIODS = np.arange(0.30, 0.751, 0.002)          # 80~200 BPM

    def __init__(self):
        self.onsets = collections.deque(maxlen=12)    # (t, 强度)
        self.period = None
        self.phase = 0.0                              # 拍点 = phase + k·period
        self.conf = 0.0

    def add(self, t, s):
        self.onsets.append((t, s))
        if len(self.onsets) < 6:
            self.period = None
            return
        ts = np.array([o[0] for o in self.onsets])
        ang = 2 * np.pi * ts[None, :] / self.PERIODS[:, None]
        z = np.exp(1j * ang).mean(axis=1)
        r = np.abs(z)
        # 周期的约数（P/2、P/3）也能完美对齐，所以取"够好"里最长的那个
        # （只在局部峰值里挑，不然会挑到峰的边缘，周期偏长）
        peak = np.r_[False, (r[1:-1] >= r[:-2]) & (r[1:-1] >= r[2:]), False]
        ok = np.nonzero(peak & (r >= 0.92 * r.max()))[0]
        if not ok.size:
            self.period = None
            return
        k = ok[-1]
        if r[k] < 0.7 or ts[-1] - ts[0] < 3.5 * self.PERIODS[k]:
            self.period = None
            return
        self.period = float(self.PERIODS[k])
        self.phase = float(np.angle(z[k]) / (2 * np.pi) * self.period)
        self.conf = float(r[k])

    def locked(self, now):
        return (self.period is not None and self.onsets
                and now - self.onsets[-1][0] < max(0.9, 2.2 * self.period))  # 允许漏一拍

    def strength(self):
        return float(np.mean([o[1] for o in self.onsets]))

    def next_after(self, x):
        k = np.ceil((x - self.phase) / self.period)
        return self.phase + k * self.period

    def bpm(self):
        return 60.0 / self.period if self.period else 0.0


def apply_clock(f, clock, now, lat, delay, mem):
    """节奏锁定时：本帧（约 lat 秒后亮出来）若正好对上一个预测拍点，就提前发一个鼓点；
    已经被预测过的真实鼓点不再重复触发。mem 记录上一次预测发出的拍点。"""
    if not clock.locked(now):
        return f
    P = clock.period
    if f["beat"] is not None:                         # 真实鼓点：对到最近的格点
        near = clock.next_after(f["beat_t"] - P / 2)
        if abs(near - mem.get("fired", -9)) < P / 2:
            f = {**f, "beat": None}                   # 这一拍已经提前跳过了
        else:
            mem["fired"] = near                       # 没预测到的拍子照常跳，且不再重复预测
    x = now + lat - delay                             # 这一帧亮出来时对应的音频时刻
    # 下一个还没跳的拍点（帧间隔不是严格 0.18 秒，用固定窗口会漏拍）
    b = clock.next_after(max(mem.get("fired", -9) + P / 2, x - FRAME_S))
    if b < x + FRAME_S / 2:
        mem["fired"] = b
        mem["predicted"] = mem.get("predicted", 0) + 1
        return {**f, "beat": max(f["beat"] or 0, clock.strength())}
    return f


class Merger:
    """把多块分析结果合并成"一帧"的特征：鼓点取最强，电平取最新/最大。"""

    def __init__(self):
        self.reset()
        self.last = {"rms": 0.0, "mid": 0.0, "bars": [0] * 16, "silent": True}

    def reset(self):
        self.beat = None
        self.beat_t = 0.0
        self.snare = None
        self.mid = 0.0

    def add(self, f):
        if f["beat"] is not None:
            if f["beat"] > (self.beat or 0):
                self.beat_t = f["t"]
            self.beat = max(self.beat or 0, f["beat"])
        if f["snare"] is not None:
            self.snare = max(self.snare or 0, f["snare"])
        self.mid = max(self.mid, f["mid"])
        self.last = f

    def take(self):
        out = {"beat": self.beat, "beat_t": self.beat_t, "snare": self.snare, "mid": self.mid,
               "rms": self.last["rms"], "bars": self.last["bars"],
               "silent": self.last["silent"]}
        self.reset()
        return out


# ====================== 实时运行 ======================
class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = collections.deque(maxlen=PENDING_MAX)   # (显示时刻, 特征)；推屏卡住时丢最旧的
        self.alive = True
        self.ready = False                   # 屏幕连上之前不记录
        self.delay = 0.0
        self.sens = 1.0                      # 鼓点灵敏度倍数，越大越容易触发
        self.beats5 = 0                      # 最近 5 秒检出的底鼓数（打印用）
        self.clock = BeatClock()             # 节拍预测（在音频线程里按原始时间喂）
        self.lead = LEAD
        self.proc = None                     # audiotap 子进程，退出时一定回收
        self.hooks = Hooks(scene="music")


CONTROL = os.path.join(HERE, "control.json")
DEFAULT_CTL = {"pet": "eyes", "sens": 1.0, "delay": 0.0, "brightness": None, "pause": False,
               "lead": LEAD}


def read_control(last_mtime):
    """control.json 有改动就返回新内容，否则返回 None。Claude 改这个文件即可热切换。"""
    try:
        m = os.path.getmtime(CONTROL)
    except OSError:
        return None, last_mtime
    if m == last_mtime:
        return None, last_mtime
    try:
        import json
        with open(CONTROL, encoding="utf-8") as fp:
            data = json.load(fp)
    except (OSError, ValueError) as e:
        print(f"control.json 读不了：{e}", flush=True)
        return None, m
    if not isinstance(data, dict):
        print("control.json 不是 JSON 对象，忽略", flush=True)
        return None, m
    return {**DEFAULT_CTL, **data}, m


def _num(ctl, key, lo, hi, cur):
    """control.json 里的一个数字字段：合法就钳到 [lo, hi]，不合法提示后保持 cur。"""
    v = ctl.get(key)
    try:
        if isinstance(v, bool):
            raise TypeError
        x = float(v)
        if x != x or x in (float("inf"), float("-inf")):
            raise ValueError
    except (TypeError, ValueError, OverflowError):     # OverflowError：超大整数（如 1e400 写成整数）
        print(f"control.json：{key} 不是数字（{str(v)[:40]!r}），忽略", flush=True)
        return cur
    return max(lo, min(hi, x))


def _flag(v, cur):
    """pause：只认 true/false（或字符串 "true"/"false"），别的提示后保持 cur（"false" 不能当成真）。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false"):
        return v.strip().lower() == "true"
    print(f"control.json：pause 只能是 true / false（收到 {str(v)[:40]!r}），忽略", flush=True)
    return cur


def clamp_delay(delay):
    """--delay 限在 0~DELAY_MAX 秒：再大待显示队列装不下，鼓点会被挤掉。超范围截断并提示。"""
    out = max(0.0, min(DELAY_MAX, delay))
    if out != delay:
        print(f"--delay {delay} 超出 0~{DELAY_MAX} 秒，按 {out} 秒算", flush=True)
    return out


def apply_control(state, choreo, ctl, paused=False):
    """把 control.json 应用到状态上；坏字段逐项忽略，不让推屏循环崩。
    paused = 当前是否暂停（pause 字段不合法时保持它）。返回 (要设的亮度 或 None, 是否暂停)。"""
    if ctl.get("pet") in ("eyes", "fox", "block"):
        choreo.pet = ctl["pet"]
    state.sens = _num(ctl, "sens", 0.2, 5.0, state.sens)
    state.delay = _num(ctl, "delay", 0.0, DELAY_MAX, state.delay)
    state.lead = _num({"lead": ctl.get("lead", LEAD)}, "lead", 0.0, 1.0, state.lead)
    bright = None
    if ctl.get("brightness") is not None:
        b = _num(ctl, "brightness", 0, 100, None)
        bright = None if b is None else int(b)
    return bright, _flag(ctl.get("pause", False), paused)


def audio_thread(state):
    proc = state.proc
    an = Analyzer()
    nbytes = HOP * 4
    t0 = time.monotonic()
    n = 0
    try:
        while state.alive:
            buf = proc.stdout.read(nbytes)
            if not buf or len(buf) < nbytes:
                break
            t = time.monotonic()
            # 灵敏度：门槛按倍数缩放（sens=1.5 → 门槛变成 1/1.5）
            an.kick.min_ratio = 0.15 / max(0.2, state.sens)
            an.snare.min_ratio = 0.25 / max(0.2, state.sens)
            blk = np.frombuffer(buf, dtype="<f4")
            state.hooks.audio(float(np.sqrt(np.mean(np.clip(blk, -1, 1) ** 2))))
            f = an.feed(blk, t)
            n += 1
            with state.lock:
                if f["beat"] is not None:
                    state.beats5 += 1
                    state.clock.add(t, f["beat"])
                if state.ready:
                    state.pending.append((t + state.delay, f))
            if n % int(SR / HOP * 5) == 0:
                bpm = f"，节拍锁定 {state.clock.bpm():.0f} BPM" if state.clock.locked(t) else "，节拍未锁定"
                print(f"[{t - t0:6.1f}s] 在听…{'（静音）' if an.silent else ''}  "
                      f"5 秒内鼓点 {state.beats5} 个{bpm}", flush=True)
                state.beats5 = 0
    finally:
        if state.alive:                      # 不是我们让它停的：audiotap 自己退了
            print(f"audiotap 停了（退出码 {proc.poll()}），退出", flush=True)
            state.hooks.status("audio_error")
        stop_audiotap(proc)
        state.alive = False


def stop_audiotap(proc, wait=2.0):
    """先 terminate，等不到再 kill，最后 wait 回收，不留僵尸 / 孤儿进程。"""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(wait)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(wait)
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        if proc.stdout:
            proc.stdout.close()
    except OSError:
        pass


async def display_loop(state, stats, pet, addr):
    from divoom_protocol import DivoomClient
    print("正在连接屏幕…", flush=True)
    state.hooks.status("connecting")
    async with DivoomClient() as c:
        await c.connect(addr)
        await c.init_session()
        c._use_write_with_response = True   # 等确认再发下一帧，避免 macOS 发送队列溢出丢帧
        with state.lock:
            state.pending.clear()
            state.ready = True
        print("屏幕已连接，放点音乐吧（Ctrl+C 退出）", flush=True)
        state.hooks.status("connected")
        choreo, merger, mem = Choreo(pet=pet), Merger(), {}
        stats["t0"] = time.monotonic()
        ctl_mtime, next_ctl, paused = None, 0.0, False
        while state.alive:
            now = time.monotonic()
            if now >= next_ctl:                 # 每秒看一次 control.json
                next_ctl = now + 1.0
                ctl, ctl_mtime = read_control(ctl_mtime)
                if ctl:
                    bright, paused = apply_control(state, choreo, ctl, paused)
                    if bright is not None:
                        await c.set_brightness(bright)
                    print(f"切换：角色 {choreo.pet}，灵敏度 {state.sens}，延迟 {state.delay}s，"
                          f"亮度 {bright}，{'暂停' if paused else '运行'}", flush=True)
                    state.hooks.status("paused" if paused else "connected")
                    if paused:
                        await push_frame(c, [(0, 0, 0)] * 256, fast=False)
            if paused:
                with state.lock:
                    state.pending.clear()
                await asyncio.sleep(0.3)
                continue
            with state.lock:
                while state.pending and state.pending[0][0] <= now:
                    merger.add(state.pending.popleft()[1])
                f = apply_clock(merger.take(), state.clock, now, state.lead, state.delay, mem)
            if f["beat"] is not None:
                stats["beats"] += 1
            frame = choreo.step(now, f)
            t1 = time.monotonic()
            await push_frame(c, frame, fast=False)   # 每包等确认、不重发分包；每帧约 180 ms，自然限速
            state.hooks.sent(frame, (time.monotonic() - t1) * 1000)
            stats["frames"] += 1


def run(delay, pet):
    if not os.access(os.path.join(HERE, "audiotap", "audiotap"), os.X_OK):
        sys.exit("找不到 audiotap/audiotap，请先编译")
    addr = require_address()                # 没配地址先退，不白起 audiotap

    def _term(*_):                          # 面板停止会发 SIGTERM：按 Ctrl+C 收尾
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _term)
    state = State()
    stats = {"frames": 0, "beats": 0, "t0": None}
    state.delay = clamp_delay(delay)
    state.proc = subprocess.Popen([os.path.join(HERE, "audiotap", "audiotap")], stdout=subprocess.PIPE)
    th = threading.Thread(target=audio_thread, args=(state,), daemon=True)
    th.start()
    try:
        asyncio.run(display_loop(state, stats, pet, addr))
    except KeyboardInterrupt:
        pass
    finally:
        state.alive = False
        state.hooks.status("stopping")
        stop_audiotap(state.proc)
        th.join(1.0)
        state.hooks.close()
        if stats["t0"]:
            dur = time.monotonic() - stats["t0"]
            print(f"\n运行 {dur:.0f}s：跳了 {stats['beats']} 拍，推了 {stats['frames']} 帧，"
                  f"平均 {stats['frames'] / dur:.1f} fps")


# ====================== 合成音乐 / 预览 / 自测 ======================
def synth_song(seed=0):
    """合成约 40 秒的测试曲：
       0-8s 底鼓+踩镲；8-16s 加军鼓和人声样中频；16-20s 安静间奏；
       20-28s drop 全开；28-40s 静音（看睡觉）。"""
    rng = np.random.default_rng(seed)
    dur, bpm = 40.0, 120
    n = int(dur * SR)
    t = np.arange(n) / SR
    sig = np.zeros(n)
    beat = 60 / bpm

    def add(start, x):
        s = int(start * SR)
        e = min(n, s + x.size)
        if s < n:
            sig[s:e] += x[: e - s]

    tt = np.arange(int(0.15 * SR)) / SR
    kick = np.sin(2 * np.pi * (55 + 90 * np.exp(-tt * 30)) * tt) * np.exp(-tt * 16)
    th = np.arange(int(0.12 * SR)) / SR
    snare = rng.standard_normal(th.size) * np.exp(-th * 25)
    snare = np.convolve(snare, [1, -1], "same")          # 粗略高通
    hat = rng.standard_normal(int(0.03 * SR)) * np.exp(-np.arange(int(0.03 * SR)) / SR * 150)
    hat = np.convolve(hat, [1, -1], "same")

    def section(a, b, k, s, h, vocal):
        x = a
        i = 0
        while x < b - 1e-6:
            add(x, k * kick)
            if s and i % 2 == 1:
                add(x, s * snare)
            if h:
                add(x + beat / 2, h * hat)
            i += 1
            x += beat
        if vocal:
            seg = (t >= a) & (t < b)
            f0 = 440 * 2 ** (np.floor((t[seg] - a) / beat) % 5 / 12)
            sig[seg] += vocal * np.sin(2 * np.pi * f0 * t[seg]) * (0.6 + 0.4 * np.sin(2 * np.pi * 2 * t[seg]))

    section(0, 8, 0.6, 0, 0.15, 0)
    section(8, 16, 0.7, 0.35, 0.15, 0.12)
    seg = (t >= 16) & (t < 20)
    sig[seg] += 0.03 * np.sin(2 * np.pi * 330 * t[seg])   # 安静的长音
    section(20, 28, 1.0, 0.5, 0.25, 0.2)
    return sig.astype(np.float32), dur


def demo(pet):
    from PIL import Image
    sig, dur = synth_song()
    an, merger, choreo = Analyzer(), Merger(), Choreo(pet=pet)
    clock, mem, fired = BeatClock(), {}, 0
    frames, i, next_frame = [], 0, FRAME_S
    while i + HOP <= sig.size:
        t = i / SR
        f = an.feed(sig[i:i + HOP], t)
        if f["beat"] is not None:
            clock.add(t, f["beat"])
        merger.add(f)
        i += HOP
        if t >= next_frame:
            # gif 里每帧立刻显示，所以 lead=0；真机用 LEAD
            ff = apply_clock(merger.take(), clock, t, 0.0, 0.0, mem)
            fired += ff["beat"] is not None
            frames.append(choreo.step(t, ff))
            next_frame += FRAME_S
    scale = 16
    imgs = []
    for fr in frames:
        im = Image.new("RGB", (16, 16))
        im.putdata(fr)
        imgs.append(im.resize((16 * scale, 16 * scale), Image.NEAREST))
    out = os.path.join(HERE, "demo.gif")
    imgs[0].save(out, save_all=True, append_images=imgs[1:], duration=int(FRAME_S * 1000), loop=0)
    # 同时导出一张联系表，方便静态查看
    cols, sc = 16, 8
    rows = (len(frames) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * (16 * sc + 2), rows * (16 * sc + 2)), (50, 50, 50))
    for k, fr in enumerate(frames):
        im = Image.new("RGB", (16, 16))
        im.putdata(fr)
        sheet.paste(im.resize((16 * sc, 16 * sc), Image.NEAREST),
                    ((k % cols) * (16 * sc + 2), (k // cols) * (16 * sc + 2)))
    sheet_path = os.path.join(HERE, "demo_sheet.png")
    sheet.save(sheet_path)
    print(f"共 {len(frames)} 帧（{dur:.0f} 秒），跳了 {fired} 拍，其中按预测提前起跳 "
          f"{mem.get('predicted', 0)} 拍\n预览：{out}\n联系表：{sheet_path}")


def selftest():
    sig, _ = synth_song()
    an = Analyzer()
    kicks, snares = [], []
    for i in range(0, sig.size - HOP, HOP):
        f = an.feed(sig[i:i + HOP], i / SR)
        if f["beat"] is not None:
            kicks.append(round(i / SR, 2))
        if f["snare"] is not None:
            snares.append(round(i / SR, 2))

    def cnt(xs, a, b):
        return sum(a <= x < b for x in xs)

    for name, a, b, ek, es in (("前奏", 0, 8, 16, 0), ("主歌", 8, 16, 16, 8),
                               ("间奏", 16, 20, 0, 0), ("drop", 20, 28, 16, 8),
                               ("静音", 28, 40, 0, 0)):
        print(f"{name:5s} {a:>2}-{b:<2}s  底鼓 {cnt(kicks, a, b):2d}（期望 {ek}）  "
              f"军鼓/镲 {cnt(snares, a, b):2d}（期望约 {es}，踩镲也可能被算进来）")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="小宠物跟着电脑声音跳舞")
    ap.add_argument("--delay", type=float, default=0.0,
                    help=f"画面额外延后秒数，范围 0~{DELAY_MAX}（超出按边界截断），默认 0"
                         "（推一帧本身约 0.18 秒，已大致抵消蓝牙音频延迟）")
    ap.add_argument("--demo", action="store_true", help="用合成音乐生成预览 demo.gif，不连音箱")
    ap.add_argument("--pet", choices=["eyes", "fox", "block"], default="eyes",
                    help="角色：eyes 全屏大眼睛（默认）/ fox 开源小狐狸（CC0 by HDST）/ block 橙色方块")
    ap.add_argument("--selftest", action="store_true", help="只测鼓点检测")
    a = ap.parse_args()
    if a.demo:
        demo(a.pet)
    elif a.selftest:
        selftest()
    else:
        run(a.delay, a.pet)
