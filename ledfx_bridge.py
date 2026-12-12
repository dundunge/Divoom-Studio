"""LedFx → Divoom Timebox Evo 桥接：声音律动交给开源的 LedFx，我们只负责"喂声音、推画面"。

    声音：audiotap（系统声音 16 kHz）→ 重采样到 30 kHz、每 1/60 秒一块 → LedFx 网页音频推流（websocket）
    画面：LedFx 把 16×16 画面用 DDP 发到本机 UDP 4048 → 取最新一帧 → BLE 推到屏（约 5 fps）

运行（必须用 .venv-ledfx，需在面板里或终端里运行才有蓝牙权限）：
    .venv-ledfx/bin/python -I ledfx_bridge.py                 # 自动拉起 LedFx，连屏
    .venv-ledfx/bin/python -I ledfx_bridge.py --no-ble --seconds 20   # 不连屏，存 ledfx_preview.gif 自查
    .venv-ledfx/bin/python -I ledfx_bridge.py --effect equalizer2d   # 换效果（LedFx 效果 id）
    .venv-ledfx/bin/python -I ledfx_bridge.py --latency low   # 低延迟：音频读块/队列减半

换效果、调参数：浏览器打开 http://127.0.0.1:8888 （LedFx 自己的界面），设备叫 Divoom。
control.json 里的 brightness / pause 也认（每秒热读）。可选扩展 panel_hooks.py 见 bridge_hooks.py。
退出码：0 正常 / 1 出错 / 2 参数错 / 3 音频故障 / 4 已有桥接在跑或端口被占 / 5 LedFx 起不来。
LedFx 是 GPL-3.0 的独立程序，这里只运行它并通过网络协议对接，不改不抄它的代码。
"""
import argparse
import asyncio
import base64
import contextlib
import functools
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from bridge_core import (DDP, LATENCY, SR_IN, DropQueue, Quantizer, Resampler,  # noqa: E402
                         StopFlag, backoff, colors_arg, race_stop, rms_level, to_pcm16,
                         to_pixels)
from bridge_hooks import IDLE_RENDER_HZ, StatusBoard, load_hooks  # noqa: E402
from bridge_proc import (LogFile, Owned, OwnerRecord, SingleInstance, Tee,  # noqa: E402
                         reap, rotate_if_big, spawn_isolated)
from push import (SEQ_NEAR_END, push_frame, require_address, seq_wrap_mode,  # noqa: E402
                  set_seq_wrap_mode)

API = "http://127.0.0.1:8888/api"
WS = "ws://127.0.0.1:8888/api/websocket"
DDP_PORT = 4048
CLIENT = "divoom-audiotap"
WEB_AUDIO_NAME = f"WEB AUDIO: {CLIENT}"           # LedFx 列出的网页推流输入名（hostapi 名: client）
DEFAULT_EFFECT = "equalizer2d"
CFG_DIR = os.path.join(HERE, "ledfx_config")
CONTROL = os.path.join(HERE, "control.json")
LAST_EFFECT = os.path.join(CFG_DIR, "divoom_last_effect.json")
BRIDGE_LOG = os.path.join(CFG_DIR, "bridge.log")   # 面板窗口里的日志也写一份到这里（限大小轮转）
LEDFX_LOG = os.path.join(CFG_DIR, "ledfx.log")
LOCK = os.path.join(CFG_DIR, "bridge.lock")
OWNER = OwnerRecord(os.path.join(CFG_DIR, "ledfx.owner.json"))
EXIT_ERROR, EXIT_AUDIO, EXIT_BUSY, EXIT_LEDFX = 1, 3, 4, 5
CONNECT_TIMEOUT, PUSH_TIMEOUT = 25.0, 5.0
WS_SEND_TIMEOUT = 5.0                             # 一次 websocket 发送卡这么久 = 连接坏了，走重连
BLE_FAST_TRIES, BLE_MAX_WAIT = 5, 60.0            # 屏幕连不上：前 5 次 1~15 秒重试，之后逐级降到 60 秒一次
DEFAULT_CONFIG = {"filtered": False}              # 新装没存过效果时 equalizer2d 的初始参数
MAX_PREVIEW = 600
BLACK = [(0, 0, 0)] * 256


def say(msg):
    print(msg, flush=True)


def why(msg):
    say(f"【退出原因】{msg}")


class BridgeError(Exception):
    def __init__(self, msg, code=EXIT_ERROR):
        super().__init__(msg)
        self.code = code


class Throttle:
    """同一类提示 every 秒内只打一次。"""

    def __init__(self, every=10.0):
        self.every, self.last = every, {}

    def __call__(self, key, msg):
        now = time.monotonic()
        if now - self.last.get(key, -1e9) >= self.every:
            self.last[key] = now
            say(msg)


# ---------------- LedFx REST（同步；事件循环里一律 asyncio.to_thread 调） ----------------
def api(method, path, body=None, timeout=5):
    req = urllib.request.Request(API + path, method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def ledfx_up():
    try:
        api("GET", "/info", timeout=2)
        return True
    except (OSError, ValueError):
        return False


async def launch_ledfx():
    """LedFx 没在跑就拉起来（只监听本机、独立进程组），返回 Owned；别人开的 LedFx 返回 None、不碰。"""
    if await asyncio.to_thread(ledfx_up):
        pid = OWNER.adopt()
        if pid:
            say("发现上次桥接被强制结束后留下的 LedFx，接管它，退出时一起关")
            return Owned(pid)
        say("LedFx 已在运行（不是本桥接拉起的），退出时不关它")
        return None
    exe = os.path.join(HERE, ".venv-ledfx", "bin", "ledfx")
    rotate_if_big(LEDFX_LOG, 5_000_000)
    # --clear-effects：启动时先不开效果。否则 LedFx 会先打开默认音频输入
    # （本机默认是音箱 Timebox-Evo-audio 的麦克风，会卡住，还可能把蓝牙音箱切到通话模式）
    with open(LEDFX_LOG, "a") as log:
        p = spawn_isolated([exe, "-c", CFG_DIR, "--offline", "--no-tray", "--clear-effects",
                            "--host", "127.0.0.1", "-p", "8888"],
                           stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    OWNER.save(p.pid)
    say("正在启动 LedFx…")
    return Owned(p.pid, p)


async def wait_ledfx(stop, owned, tries=120):
    for _ in range(tries):
        if await asyncio.to_thread(ledfx_up):
            return True
        if not owned.alive():
            raise BridgeError("LedFx 启动失败，看 ledfx_config/ledfx.log", EXIT_LEDFX)
        if await stop.sleep(0.5):
            return False
    raise BridgeError(f"LedFx {tries // 2} 秒没起来，看 ledfx_config/ledfx.log", EXIT_LEDFX)


def saved_effect():
    """上次在 LedFx 界面里选的效果（--clear-effects 会关掉它，配置还在）。"""
    try:
        with open(os.path.join(CFG_DIR, "config.json"), encoding="utf-8") as fp:
            cfg = json.load(fp)
        v = next(v for v in cfg.get("virtuals", []) if v["id"] == "divoom")
        eff = v.get("effect") or v.get("last_effect") or {}
        if isinstance(eff, dict) and eff.get("type"):
            return eff["type"], eff.get("config", {})
        if isinstance(eff, str):
            return eff, v.get("effects", {}).get(eff, {}).get("config", {})
        with open(LAST_EFFECT, encoding="utf-8") as fp:   # 上次退出前关掉的效果
            last = json.load(fp).get("type")
        if last:
            return last, v.get("effects", {}).get(last, {}).get("config", {})
    except (OSError, ValueError, StopIteration, KeyError, AttributeError, TypeError):
        pass
    return None, {}


def stop_effect(vid, tries=2):
    """关效果必须早于断声音推流：效果开着时推流一断，LedFx 会自动回退到默认输入
    = 音箱 Timebox-Evo-audio 的麦克风，蓝牙音箱被切到通话模式，声音突然变响变刺。
    关之前把效果记下来（下次启动照样用它）；读/存失败也一定尝试 DELETE。返回 (type, config) 或 None。
    要知道到底关没关掉用 close_effect。"""
    return close_effect(vid, tries, verify=False)[0]


def close_effect(vid, tries=2, verify=True):
    """同 stop_effect，返回 (原效果 或 None, 关掉了没有)。DELETE 业务失败也回 HTTP 200
    （status=failed），所以要看 status；verify=True 时还要回读 virtual 确认已没有效果才算关掉。"""
    cur = None
    try:
        eff = api("GET", f"/virtuals/{vid}", timeout=3)[vid].get("effect") or {}
        if eff.get("type"):
            cur = (eff["type"], eff.get("config") or {})
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        say(f"读取当前 LedFx 效果失败（照样关）：{e}")
    if cur:
        try:
            with open(LAST_EFFECT, "w", encoding="utf-8") as fp:
                json.dump({"type": cur[0]}, fp)
        except OSError as e:
            say(f"保存上次效果失败（照样关）：{e}")
    for i in range(tries):
        try:
            r = api("DELETE", f"/virtuals/{vid}/effects", timeout=3)
            if isinstance(r, dict) and r.get("status") == "failed":
                raise ValueError(f"LedFx 拒绝：{(r.get('payload') or {}).get('reason')}")
            if not verify:
                return cur, True
            left = (api("GET", f"/virtuals/{vid}", timeout=3)[vid].get("effect") or {}).get("type")
            if not left:
                return cur, True
            raise ValueError(f"回读效果还开着：{left}")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            say(f"关 LedFx 效果失败（第 {i + 1} 次）：{e}")
            if i + 1 < tries:
                time.sleep(0.5)
    return cur, False


class Effect:
    """LedFx 效果开关。断推流时先关、恢复后按原样（类型 + 参数）再开。
    stop 置位（要退出了）后 on() 不再开效果：收尾已经关了效果、马上就断推流。"""

    def __init__(self, vid, wanted=None, saved=(None, {}), stop=None):
        self.vid, self.wanted, self.saved = vid, wanted, saved
        self.stop = stop
        self.resume = None
        self.touched = False                      # 开过（或试图开过）效果，退出时要关
        self.lock = asyncio.Lock()

    async def on(self):
        """开效果；正在退出时不开，返回 False。LedFx 拒绝（HTTP 200 + status=failed）或
        回读没有效果都抛 BridgeError，不报成功。"""
        async with self.lock:
            if self.stop is not None and self.stop.is_set():
                say("正在退出，不再打开 LedFx 效果")
                return False
            typ, conf = self.resume or ((self.wanted, {}) if self.wanted else self.saved)
            typ, conf = typ or DEFAULT_EFFECT, conf or {}
            if typ == DEFAULT_EFFECT and not conf:
                conf = dict(DEFAULT_CONFIG)
            self.touched = True
            r = await asyncio.to_thread(api, "POST", f"/virtuals/{self.vid}/effects",
                                        {"type": typ, "config": conf})
            if isinstance(r, dict) and r.get("status") == "failed":
                raise BridgeError(f"LedFx 拒绝打开效果 {typ}："
                                  f"{(r.get('payload') or {}).get('reason')}")
            cur = await asyncio.to_thread(api, "GET", f"/virtuals/{self.vid}")
            try:
                got = (cur[self.vid].get("effect") or {}).get("type")
            except (KeyError, TypeError, AttributeError):
                got = None
            if not got:
                raise BridgeError(f"打开效果 {typ} 后回读没有效果")
            say(f"LedFx 效果：{got}（换效果：浏览器开 http://127.0.0.1:8888）")
            return True

    async def off(self):
        """关效果并回读确认；返回 True = 确认关掉了。"""
        async with self.lock:
            cur, ok = await asyncio.to_thread(close_effect, self.vid)
            if cur:
                self.resume = cur
            return ok


def ensure_device():
    """确保有一个叫 Divoom 的 16×16 DDP 设备（发到本机），返回它的 virtual id。不开效果。"""
    devs = api("GET", "/devices")["devices"]
    if "divoom" not in devs:
        api("POST", "/devices", {"type": "ddp", "config": {
            "name": "Divoom", "ip_address": "127.0.0.1", "pixel_count": 256,
            "port": DDP_PORT, "refresh_rate": 30}})
        say("已在 LedFx 里新建设备 Divoom（16×16）")
    vid = "divoom"
    v = api("GET", f"/virtuals/{vid}")[vid]
    if v["config"].get("rows") != 16:
        api("POST", "/virtuals", {"id": vid, "config": {**v["config"], "rows": 16}})
    return vid


def select_audio():
    """把 LedFx 的音频输入切到我们的网页推流。PUT 被拒也回 HTTP 200（status=failed，
    如枚举后序号变了），所以要看 status，再 GET 回读当前输入的序号和名字都对上才返回 True。"""
    try:
        devs = api("GET", "/audio/devices")["devices"]
        idx = next((int(k) for k, n in devs.items() if n == WEB_AUDIO_NAME), None)
        if idx is None:
            return False
        r = api("PUT", "/audio/devices", {"audio_device": idx})
        if not isinstance(r, dict) or r.get("status") != "success":
            return False
        cur = api("GET", "/audio/devices")
        return (cur.get("active_device_index") == idx
                and cur.get("active_device_name") == WEB_AUDIO_NAME
                and (cur.get("devices") or {}).get(str(idx)) == WEB_AUDIO_NAME)
    except (KeyError, TypeError, ValueError, AttributeError):   # 回包格式不对：当没切好
        return False


# ---------------- 声音：audiotap → websocket ----------------
class WavTap:
    """自测用：按实时速度读 16 kHz 单声道 float32 原始文件，假装是 audiotap。"""

    def __init__(self, path):
        self.data = np.fromfile(path, "<f4").tobytes()
        self.pos, self.t0 = 0, time.monotonic()
        self.stdout = self
        self.closed = False

    def read(self, n):
        if self.closed:
            return b""
        due = self.t0 + (self.pos + n) / 4 / SR_IN
        time.sleep(max(0.0, due - time.monotonic()))
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def terminate(self):
        self.closed = True


def spawn_audiotap():
    """独立进程组启动 audiotap（面板的 Ctrl+C 打不到它，由桥接回收）。"""
    proc = spawn_isolated([os.path.join(HERE, "audiotap", "audiotap")],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def errs():                                  # audiotap 的报错（如"抓取停止：…"）也进日志
        for line in proc.stderr:
            say("audiotap：" + line.decode("utf-8", "replace").rstrip())
    threading.Thread(target=errs, daemon=True).start()
    return proc


@contextlib.asynccontextmanager
async def aiohttp_ws():
    import aiohttp
    async with aiohttp.ClientSession() as s, \
            s.ws_connect(WS, max_msg_size=0, heartbeat=10) as ws:
        yield ws


class AudioLink:
    """audiotap → 重采样 → 丢旧队列 → LedFx websocket。
    audiotap 掉了自动重启（连续 3 次没撑过 10 秒才放弃）；websocket 断了先关效果、
    有界重连（WS_RETRIES 次），恢复后再开效果；放弃时明确报音频故障退出，不假装在跑。
    结束由 close() 控制：要等效果关掉之后才停推流。"""
    WS_RETRIES = 4
    STABLE_S = 30.0                               # 重连后连续推流这么久，重试计数才清零（防"连上就断"无限循环）

    def __init__(self, stop, board, hooks, latency="balanced", wav=None,
                 on_lost=None, on_back=None, connect_ws=aiohttp_ws, open_tap=None):
        self.stop, self.board, self.hooks = stop, board, hooks
        self.read_n, qmax = LATENCY[latency]
        self.q = DropQueue(qmax)
        self.wav = wav
        self.on_lost, self.on_back = on_lost, on_back
        self.connect_ws = connect_ws
        self.open_tap = open_tap or ((lambda: WavTap(wav)) if wav else spawn_audiotap)
        self.ready = asyncio.Event()
        self.closing = threading.Event()
        self.proc = self.thread = self.task = self.loop = None
        self.mid = 0
        self.sent = 0
        self._tap_err = False

    def start(self):
        self.loop = asyncio.get_running_loop()
        self.thread = threading.Thread(target=self._reader, name="audiotap-reader", daemon=True)
        self.thread.start()
        self.task = asyncio.create_task(self.run())
        return self.task

    # ---- 事件循环这边 ----
    def _fail(self, msg):
        self.board.set(error="fatal")
        self.stop.request(f"音频故障：{msg}", EXIT_AUDIO)

    async def run(self):
        fails, effect_on = 0, True                # effect_on：断流后关过效果、还没重新开 = False
        while not self.closing.is_set():
            up = None
            try:
                async with self.connect_ws() as ws:
                    if not await self._start(ws):
                        return
                    if not effect_on and self.on_back:
                        effect_on = True
                        if await self.on_back() is not False:
                            say("音频推流恢复了，效果已重新打开")
                    self.board.set(ok="ws")
                    self.ready.set()
                    up = time.monotonic()
                    await self._pump(ws)
                    with contextlib.suppress(Exception):
                        await self._send(ws, {"type": "audio_stream_stop", "client": CLIENT})
                    return
            except BridgeError as e:
                self._fail(str(e))
                return
            except Exception as e:
                err = e
            if self.closing.is_set():
                return
            if not self.ready.is_set():
                self._fail(f"连不上 LedFx 音频推流：{type(err).__name__}: {err}")
                return
            if up is not None and time.monotonic() - up >= self.STABLE_S:
                fails = 0                         # 上一次连接稳定推流够久才算真恢复
            fails += 1
            self.board.set(error="ws")
            say(f"LedFx 音频推流断了：{type(err).__name__}: {err}")
            if effect_on:
                effect_on = False
                if self.on_lost:
                    say("先关效果（免得 LedFx 回退去开音箱麦克风），再重连推流…")
                    try:
                        if await self.on_lost() is False:
                            say("关效果没能确认")
                    except Exception as e:
                        say(f"关效果失败：{e}")
            if fails > self.WS_RETRIES:
                self._fail(f"推流重连 {self.WS_RETRIES} 次都没恢复")
                return
            if await self.stop.sleep(backoff(fails, 1, 8)):
                return

    async def _send(self, ws, msg):
        """发一条消息；卡住超过 WS_SEND_TIMEOUT 抛 TimeoutError（按断线处理，不无限等）。"""
        self.mid += 1
        await asyncio.wait_for(ws.send_json({"id": self.mid, **msg}), WS_SEND_TIMEOUT)

    async def _start(self, ws):
        await self._send(ws, {"type": "audio_stream_start", "client": CLIENT})
        for _ in range(20):
            if await self.stop.sleep(0.25) or self.closing.is_set():
                return False
            if await asyncio.to_thread(select_audio):
                say("声音已接到 LedFx")
                return True
        raise BridgeError("没能把 LedFx 音频输入切到推流，不开效果（免得它去开音箱麦克风）")

    async def _pump(self, ws):
        async def drain():                        # 服务器推来的消息读掉；结束 = 连接关了
            async for _ in ws:
                pass
        dr = asyncio.create_task(drain())
        try:
            while not self.closing.is_set():
                if dr.done():
                    raise ConnectionError("LedFx 关闭了音频 websocket")
                try:
                    pcm = await self.q.get(0.25)
                except TimeoutError:
                    continue
                await self._send(ws, {"type": "audio_stream_data_v2", "client": CLIENT,
                                      "data": base64.b64encode(pcm).decode()})
                self.sent += 1
        finally:
            dr.cancel()
            await asyncio.gather(dr, return_exceptions=True)

    async def close(self, timeout=3.0):
        """停推流（发 audio_stream_stop）、停 audiotap、等读线程结束。"""
        self.closing.set()
        p = self.proc
        if p is not None:
            p.terminate()                         # 读线程会从 read() 里出来并回收它
        if self.task:
            done, _ = await asyncio.wait({self.task}, timeout=timeout)
            if not done:
                self.task.cancel()
                await asyncio.wait({self.task}, timeout=1)
        if self.thread:
            await asyncio.to_thread(self.thread.join, 2)
            if self.thread.is_alive():
                await asyncio.to_thread(reap, self.proc, 1.0)

    # ---- 读线程这边 ----
    def _call(self, fn, *args):
        self.loop.call_soon_threadsafe(fn, *args)

    def _fail_threadsafe(self, msg):
        """读线程里报音频故障；事件循环已关也要把停止标志、原因和退出码留下。"""
        try:
            self._call(self._fail, msg)
        except RuntimeError:
            if not self.stop.is_set():
                self.stop.reason, self.stop.code = f"音频故障：{msg}", EXIT_AUDIO
            self.stop.thread.set()

    def _deliver(self, blk):
        if self._tap_err:
            self._tap_err = False
            self._call(functools.partial(self.board.set, ok="tap"))
        self.hooks.audio(rms_level(blk))
        self._call(self.q.put, to_pcm16(blk))

    def _reader(self):
        quick = 0
        want = self.read_n * 4
        try:
            while not self.closing.is_set():
                proc = self.proc = self.open_tap()
                started = time.monotonic()
                rs = Resampler()
                try:
                    while not self.closing.is_set():
                        raw = proc.stdout.read(want)
                        if not raw or len(raw) < want:
                            break
                        for blk in rs.feed(np.frombuffer(raw, "<f4")):
                            self._deliver(blk)
                finally:
                    code = reap(proc, 2.0)
                if self.closing.is_set():
                    return
                if self.wav:
                    self._call(self.stop.request, "--wav 音频播完了")
                    return
                quick = quick + 1 if time.monotonic() - started < 10 else 1
                if quick >= 3:
                    self._call(self._fail, f"audiotap 连续 {quick} 次很快就停了（退出码 {code}；"
                                           f"1 多半是没有录屏权限，2 = 系统中断了录屏/录音）")
                    return
                self._tap_err = True
                self._call(functools.partial(self.board.set, error="tap"))
                say(f"audiotap 停了（退出码 {code}），1 秒后自动重启，屏幕不断")
                if self.closing.wait(1):
                    return
        except Exception as e:                    # 含 RuntimeError（事件循环已关等）
            if not self.closing.is_set():         # 正在收尾才算正常；否则不能静默假运行
                self._fail_threadsafe(f"读音频出错：{type(e).__name__}: {e}")


# ---------------- 画面：DDP → 最新帧 → BLE ----------------
def read_control(last):
    try:
        m = os.path.getmtime(CONTROL)
        if m == last:
            return None, last
        with open(CONTROL, encoding="utf-8") as fp:
            return json.load(fp), m
    except (OSError, ValueError):
        return None, last


def parse_brightness(v):
    """control.json 的 brightness → 0~100 的 int；None = 不改；不合法抛 ValueError。"""
    if v is None:
        return None
    if isinstance(v, bool):
        raise ValueError(f"brightness 不能是 {v}")
    try:
        return max(0, min(100, int(float(v))))
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"brightness 不是数字：{v!r}") from None


class LocalError(BridgeError):
    """本机问题（会话文件不可写、库缺失等），不是蓝牙断线：不重连，直接报错退出。"""


def link_error(e):
    """只有连接异常、通信超时算蓝牙断线（要重连、记断线账）；编码 / 参数等本机异常不算。"""
    if isinstance(e, (OSError, EOFError, TimeoutError)):
        return True
    if isinstance(e, RuntimeError) and "not connected" in str(e):
        return True
    return any(c.__name__.startswith("Bleak") for c in type(e).__mro__)


async def connect_screen():
    try:
        from divoom_protocol import DivoomClient
        client = DivoomClient()                   # 会读写本机会话文件 ~/.divoom-protocol/state.json
    except Exception as e:
        raise LocalError(f"蓝牙客户端初始化失败（本机问题，不是蓝牙断线）：{type(e).__name__}: {e}") from e
    await client.__aenter__()
    try:
        await client.connect(require_address())
        await client.init_session()
    except BaseException:
        await close_screen(client)
        raise
    client._use_write_with_response = True        # 等确认再发下一帧，不丢帧
    return client


async def close_screen(client):
    if client is None:
        return
    try:
        await asyncio.wait_for(client.__aexit__(None, None, None), 3)
    except Exception:                              # 已经断了，关不干净也无所谓
        pass


class Screen:
    """屏幕 BLE 连接：首次连接和断线重连都按 1, 2, 4… 秒退避重试，随时可被停止打断。"""

    def __init__(self, stop, board):
        self.stop, self.board = stop, board
        self.client = None

    async def open(self, reconnect=False):
        self.board.set(link="reconnecting" if reconnect else "connecting")
        n = 0
        while not self.stop.is_set():
            n += 1
            try:
                ok, client = await race_stop(self.stop, connect_screen(), CONNECT_TIMEOUT)
                if not ok:
                    return None
                self.client = client
                self.board.set(link="connected")
                if reconnect:
                    say(f"屏幕重新连上了（第 {n} 次尝试）")
                return client
            except LocalError:
                raise
            except (Exception, asyncio.CancelledError) as e:
                if isinstance(e, asyncio.CancelledError) and asyncio.current_task().cancelling():
                    raise                         # 是我们自己在被取消（收尾），照常退出
                wait = self.wait_after(n)
                if n == 1 or n % 5 == 0 or n == BLE_FAST_TRIES + 1:
                    slow = "（屏幕一直连不上，降低重试频率）" if n > BLE_FAST_TRIES else ""
                    say(f"{'重连' if reconnect else '连接'}屏幕失败（第 {n} 次）："
                        f"{type(e).__name__}: {e}，{wait:.0f} 秒后再试{slow}")
            if await self.stop.sleep(wait):       # 等待期间随时可停
                break
        return None

    @staticmethod
    def wait_after(n):
        """第 n 次失败后等几秒：前 BLE_FAST_TRIES 次 1, 2, 4, 8, 15；之后 32, 60, 60… 封顶 BLE_MAX_WAIT。
        长时间离线时既一直能重连，又不频繁占用蓝牙。"""
        return backoff(n) if n <= BLE_FAST_TRIES else backoff(n, cap=BLE_MAX_WAIT)

    async def close(self):
        client, self.client = self.client, None
        await close_screen(client)


def wrap_verdict(client, w, now):
    """包序号跳回 0x0100 后 5 秒：看设备还回不回包（notify）。跳之前回、跳之后不回 =
    设备不认这一跳、在默默丢画面。返回 'ok' / 'bad' / None（之前就没回包，判断不了）。"""
    nb = list(client._notify_buffer)
    before = sum(1 for t, _ in nb if w - 5 <= t < w)
    after = sum(1 for t, _ in nb if t >= w)
    if after:
        return "ok"
    return "bad" if before else None


async def display_task(ddp, stop, board, hooks, ble=True, seconds=0, preview=False,
                       colors=16, fast=True):
    t0 = time.monotonic()
    frames = []
    screen = Screen(stop, board) if ble else None
    quant = Quantizer(colors)
    note = Throttle()
    can_render = hooks.has("render")
    drops = []                                    # 最近意外断线的时间
    ctl_m, next_ctl, paused, pushed, last_log = None, 0.0, False, 0, t0
    push_s, push_n, last_sent, last_ctl = 0.0, 0, None, None
    bright, blank = None, False                   # 待发给屏幕的亮度 / 暂停黑屏
    seen, next_idle = 0, 0.0                      # 已处理到第几个 DDP 帧 / 下次空闲 render
    wrap_seen = None                              # 已自检过的那次跳号时间

    async def redo(reason):
        """断开重连，返回新 client（要退出时 None）。"""
        nonlocal last_sent, ctl_m, blank
        t = time.monotonic()
        await screen.close()
        client = await screen.open(reconnect=True)
        if client:
            say(f"（{reason}：屏幕停了 {time.monotonic() - t:.1f} 秒）")
        last_sent, ctl_m, blank = None, None, paused    # 重推画面，重新应用亮度/暂停
        return client

    async def ble_failed(e):
        """蓝牙异常（断线、超时）→ 记账并重连；返回 False = 要退出。"""
        nonlocal fast, drops
        say(f"屏幕连接断了：{type(e).__name__}: {e}，正在重连…")
        now = time.monotonic()
        w = getattr(getattr(screen.client, "session", None), "wrapped_at", None)
        if w and now - w < 15 and seq_wrap_mode() != "ok":
            set_seq_wrap_mode("bad", f"跳号后 {now - w:.0f} 秒断线")
            say("刚跳过包序号就断了：设备不认，以后改成快到头时主动重连")
        else:
            drops = [t for t in drops if now - t < 600] + [now]
            if fast and len(drops) >= 2:
                fast = False
                say("10 分钟内断了 2 次，换回每包都等确认的稳妥写法（慢一些）")
        return await redo("意外断线") is not None

    try:
        if screen:
            say("正在连接屏幕…")
            if not await screen.open():
                return
            say("屏幕已连接，放点音乐吧（Ctrl+C 退出）")
        else:
            board.set(link="connected")
        while not stop.is_set():
            now = time.monotonic()
            if seconds and now - t0 > seconds:
                break
            if now - last_log > 5:
                last_log = now
                avg = f"，每帧 {push_s / push_n * 1000:.0f} ms" if push_n else ""
                say(f"[{now - t0:5.0f}s] LedFx 来帧 {ddp.count}，推屏 {pushed}{avg}")
                push_s, push_n = 0.0, 0
            client = screen.client if screen else None

            # 1) control.json：参数错误只提示，不当蓝牙错误
            if now >= next_ctl:
                next_ctl = now + 1.0
                ctl, ctl_m = read_control(ctl_m)
                if ctl is not None and not isinstance(ctl, dict):
                    note("ctl", "control.json 不是 JSON 对象，忽略")
                elif ctl is not None:
                    if ctl != last_ctl:
                        last_ctl = ctl
                        hooks.control(ctl)
                    try:
                        bright = parse_brightness(ctl.get("brightness"))
                    except ValueError as e:
                        note("bright", f"control.json：{e}，忽略")
                    p = bool(ctl.get("pause"))
                    blank = blank or (p and not paused)
                    paused = p
                    board.set(paused=paused)

            # 2) 蓝牙维护：包序号自检、亮度、暂停黑屏
            if client:
                try:
                    s = client.session
                    w = getattr(s, "wrapped_at", None)
                    if w and w != wrap_seen and now - w > 5:
                        wrap_seen = w
                        v = wrap_verdict(client, w, now)
                        if v == "bad":
                            set_seq_wrap_mode("bad", "跳号后设备不再回包")
                            say("包序号跳回后设备不回包了，以后改成快到头时主动重连；现在重连一次")
                            if await redo("跳号不被接受") is None:
                                break
                            continue
                        if v == "ok" and seq_wrap_mode() != "ok":
                            set_seq_wrap_mode("ok", "跳号后设备照常回包")
                        say(f"包序号已跳回 0x0100（第 {s.wraps} 次），设备"
                            + {"ok": "照常回包，没断", None: "之前就不回包，没法自检，没断就算过"}[v])
                    elif not w and s.seq > SEQ_NEAR_END and seq_wrap_mode() == "bad":
                        say("包序号快用完了，主动重连一次（约 30 分钟一次）")
                        if await redo("主动重连") is None:
                            break
                        continue
                    if bright is not None:
                        await asyncio.wait_for(client.set_brightness(bright), PUSH_TIMEOUT)
                        bright = None
                    if blank:
                        await asyncio.wait_for(client.static_image(BLACK), PUSH_TIMEOUT)
                        blank, last_sent = False, None
                except Exception as e:
                    if not link_error(e):         # 本机异常：放弃这次亮度/黑屏，不重连
                        note("local", f"屏幕维护出错（本机问题，不重连）：{type(e).__name__}: {e}")
                        bright, blank = None, False
                    elif not await ble_failed(e):
                        break
                    else:
                        continue
            elif blank:
                blank, last_sent = False, None

            # 3) 暂停优先：不取帧、不 render
            if paused:
                await stop.sleep(0.1)
                continue

            # 4) 取最新帧；有 render 钩子时没新帧也按 IDLE_RENDER_HZ 调一次
            fr = key = None
            if ddp.count != seen:
                seen, key = ddp.count, ddp.frame
                fr = to_pixels(key)
            if can_render and (fr is not None or now >= next_idle):
                next_idle = now + 1 / IDLE_RENDER_HZ
                out = hooks.render(fr, now)
                if out is not None:
                    fr, key = out, None
            if fr is None:
                wait = min(0.1, max(0.0, next_idle - now)) if can_render else 0.1
                await ddp.wait_new(seen, wait)
                continue

            # 5) 压色 + 校验：参数/编码错误跳过这帧，不重连
            try:
                q = quant(fr, key)
            except (ValueError, TypeError) as e:
                note("encode", f"这帧编码不了，跳过：{e}")
                continue
            if q == last_sent:                    # 画面没变（如静音时全黑）就不占蓝牙
                continue

            # 6) 推屏：连接异常 / 超时按蓝牙问题处理，本机异常只跳过这帧
            t1 = time.monotonic()
            if client:
                try:
                    await asyncio.wait_for(push_frame(client, q, fast), PUSH_TIMEOUT)
                except Exception as e:
                    if not link_error(e):         # 编码等本机异常：跳过这帧，不重连、不降速
                        note("encode", f"这帧推不了（本机问题，不重连）：{type(e).__name__}: {e}")
                    elif not await ble_failed(e):
                        break
                    continue
            else:
                if len(frames) < MAX_PREVIEW:
                    frames.append(q)
                if await stop.sleep(0.12):
                    break
            ms = (time.monotonic() - t1) * 1000
            push_s += ms / 1000
            push_n += 1
            last_sent = q
            pushed += 1
            hooks.sent(q, ms)
    finally:
        if screen:
            await screen.close()
        if preview:
            try:
                _save_preview(frames)
            except (OSError, ValueError) as e:
                say(f"存预览失败：{e}")


def _save_preview(frames):
    if frames:
        from PIL import Image
        imgs = []
        for fr in frames:
            im = Image.new("RGB", (16, 16))
            im.putdata(fr)
            imgs.append(im.resize((256, 256), Image.NEAREST))
        out = os.path.join(HERE, "ledfx_preview.gif")
        imgs[0].save(out, save_all=True, append_images=imgs[1:], duration=180, loop=0)
        say(f"预览 {len(imgs)} 帧：{out}")


# ---------------- 编排：启动 / 收尾 ----------------
SIGNALS = ((signal.SIGINT, "收到停止（面板点了停止 / Ctrl+C）"),
           (signal.SIGTERM, "收到 SIGTERM（面板退出）"))


def install_signals(loop, stop):
    """SIGINT / SIGTERM 统一走优雅停止；收尾期间再来信号只记一笔，不打断收尾。"""
    for sig, reason in SIGNALS:
        loop.add_signal_handler(sig, stop.request, reason)


def remove_signals(loop):
    for sig, _ in SIGNALS:
        with contextlib.suppress(Exception):
            loop.remove_signal_handler(sig)


async def finish_task(task, timeout):
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done:
        task.cancel()
        await asyncio.wait({task}, timeout=2)
    if task.done() and not task.cancelled() and task.exception():
        e = task.exception()
        say(f"收尾：{task.get_name()} 出错：{type(e).__name__}: {e}")


async def cleanup(display=None, effect=None, audio=None, transport=None, owned=None):
    """固定顺序，每步出错都不影响后面：停推屏(关 BLE) → 关效果 → 停推流/audiotap → 关 DDP →
    关本桥接拉起的 LedFx（别人开的不关）。
    关效果没确认（出错 / 超时 / 回读还开着）时不能直接断流：自己拉起的 LedFx 先关掉再断流；
    别人开的 LedFx 关不了，明确报错。"""
    async def step(name, aw, timeout):
        try:
            return await asyncio.wait_for(aw, timeout)
        except Exception as e:
            say(f"收尾：{name}失败：{type(e).__name__}: {e}")
            return False

    if display is not None:
        await step("停推屏", finish_task(display, 5), 10)
    ledfx_down = False
    if effect is not None and effect.touched and await step("关效果", effect.off(), 10) is False:
        if owned is not None:
            say("收尾：效果没能确认关掉，先关本桥接拉起的 LedFx 再停推流（免得它回退去开音箱麦克风）")
            await step("关 LedFx", asyncio.to_thread(owned.stop, 5.0), 10)
            ledfx_down = True
        else:
            say("【收尾错误】LedFx 效果没能确认关掉，而这个 LedFx 不是本桥接拉起的、不能替它关；"
                "停推流后它可能回退去开音箱麦克风，请到 http://127.0.0.1:8888 手动关掉 Divoom 的效果")
    if audio is not None:
        await step("停音频", audio.close(), 8)
    if transport is not None:
        transport.close()
    if owned is not None:
        if not ledfx_down:
            await step("关 LedFx", asyncio.to_thread(owned.stop, 5.0), 10)
        if not owned.alive():
            OWNER.clear()


async def run(a, hooks):
    loop = asyncio.get_running_loop()
    stop = StopFlag()
    stop.bind(loop)
    board = StatusBoard(hooks.status)
    board.set()                                   # 先报 connecting
    install_signals(loop, stop)
    # --seconds 是全局超时：从启动算起，屏幕一直找不到、卡在重连等待里也能按时停
    deadline = (loop.call_later(a.seconds, stop.request, "到了 --seconds 设定的时间")
                if a.seconds else None)
    owned = transport = audio = effect = display = None
    try:
        owned = await launch_ledfx()
        if owned is not None and owned.popen is not None and not await wait_ledfx(stop, owned):
            return stop.code
        saved = saved_effect()
        vid = await asyncio.to_thread(ensure_device)
        ddp = DDP()
        try:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: ddp, local_addr=("127.0.0.1", DDP_PORT), family=socket.AF_INET)
        except OSError as e:
            raise BridgeError(f"DDP 端口 {DDP_PORT} 被占用（可能有别的桥接在跑）：{e}", EXIT_BUSY)
        effect = Effect(vid, a.effect, saved, stop=stop)
        audio = AudioLink(stop, board, hooks, a.latency, a.wav, on_lost=effect.off, on_back=effect.on)
        audio.start()
        ok, _ = await race_stop(stop, audio.ready.wait())
        if not ok:
            return stop.code
        await effect.on()
        display = asyncio.create_task(
            display_task(ddp, stop, board, hooks, ble=not a.no_ble, seconds=a.seconds,
                         preview=a.no_ble, colors=a.colors, fast=not a.safe), name="display")
        waiter = asyncio.create_task(stop.wait())
        await asyncio.wait({display, audio.task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        if display.done() and not display.cancelled() and display.exception():
            raise display.exception()
        if audio.task.done() and not stop.is_set():
            raise BridgeError("音频推流意外结束", EXIT_AUDIO)
        if display.done() and not stop.is_set():
            stop.request("到了 --seconds 设定的时间" if a.seconds else "推屏结束")
    except BridgeError as e:
        stop.request(str(e), e.code)
    except Exception as e:
        traceback.print_exc()
        stop.request(f"出错：{type(e).__name__}: {e}", EXIT_ERROR)
    finally:
        if deadline is not None:
            deadline.cancel()
        stop.request()
        board.set(stopping=True)
        await cleanup(display, effect, audio, transport, owned)
        remove_signals(loop)
    return stop.code


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="LedFx 声音律动 → Divoom 16×16")
    ap.add_argument("--no-ble", action="store_true", help="不连屏，录预览 ledfx_preview.gif")
    ap.add_argument("--seconds", type=float, default=0, help="跑多少秒后退出（0 = 一直跑）")
    ap.add_argument("--effect", default=None, help="LedFx 效果 id，如 equalizer2d / noise2d / soap2d")
    ap.add_argument("--colors", type=colors_arg, default=16,
                    help="推屏前压到几种颜色，2~255（越少越快；0 = 不压，超过 255 色仍压到 255）")
    ap.add_argument("--safe", action="store_true",
                    help="每个分包都等确认（老办法，约 180 ms/帧）；快速模式花屏时用")
    ap.add_argument("--latency", choices=sorted(LATENCY), default="balanced",
                    help="balanced = 音频 512 点读块、队列 6 块（默认）；low = 256 点、3 块，延迟更低")
    ap.add_argument("--wav", default=None, help="自测：用 16 kHz float32 原始音频文件代替系统声音")
    return ap.parse_args(argv)


def main(argv=None):
    a = parse_args(argv)
    if not a.no_ble:
        require_address()                         # 没地址立刻报错，免得空地址连到别的设备
    os.makedirs(CFG_DIR, exist_ok=True)           # 新装 / 删过配置目录：日志和锁都放在这里
    log = LogFile(BRIDGE_LOG, max_bytes=2_000_000, backups=2)
    out, err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = Tee(out, log), Tee(err, log)
    try:
        say(f"====== 桥接启动 {time.strftime('%Y-%m-%d %H:%M:%S')}（延迟模式 {a.latency}）======")
        lock = SingleInstance(LOCK)
        if not lock.acquire():
            why("已有一个桥接在运行，不重复启动（不碰它的 LedFx 和效果）")
            return EXIT_BUSY
        hooks = None
        try:
            hooks = load_hooks(say)
            return asyncio.run(run(a, hooks))
        except KeyboardInterrupt:                 # 信号处理装好之前就被打断
            why("收到停止（启动早期）")
            return 130
        finally:
            close_hooks(hooks)
            lock.release()
    finally:                                      # 还原 stdout/stderr 并关日志，多次调用 main 不泄漏
        with contextlib.suppress(Exception):
            sys.stdout.flush()
        sys.stdout, sys.stderr = out, err
        log.close()


def close_hooks(hooks):
    """可选扩展有 close() 就调一次（出错只记日志）。"""
    fn = getattr(getattr(hooks, "impl", None), "close", None)
    if callable(fn):
        try:
            fn()
        except Exception as e:
            say(f"扩展 close() 出错（已忽略）：{type(e).__name__}: {e}")


if __name__ == "__main__":
    sys.exit(main())
