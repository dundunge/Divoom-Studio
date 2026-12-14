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
import collections
import contextlib
import functools
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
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
# 放射（radial）自己不画，只把一条一维灯条卷成放射状：灯条第 0 格 = 圆心，末端 = 最外圈。
# 源灯条是 LedFx 里一个不连实物的 dummy 设备；scroll 从第 0 格冒新色往外推 = 从圆心一圈圈扩散。
STRIP_VID, STRIP_PIXELS = "divoom-strip", 24
STRIP_EFFECT = ("scroll", {"mirror": False, "speed": 1, "decay": 0.93, "blur": 1.0,
                           "color_lows": "#FF2060", "color_mids": "#00C8FF", "color_high": "#FFD000"})
STRIP_SYNC_S = 3.0                                # 一次源灯条同步（持锁）最多占这么久，免得拖住 off()
# LedFx 开了过渡（transition_time > 0）时 DELETE 后旧效果还在过渡里订阅音频：REST 显示 effect={}，
# 只有 active 还是 True。关效果要轮询到 active=False 才算真关掉。
# LedFx 过渡最长 5 秒：确认关掉最多等 CLOSE_VERIFY_MAX（也受调用方截止时间约束）；过渡期间绝不重发 DELETE，
# 重发会取消 LedFx 的 clear_handle、重新计过渡时间
CLOSE_VERIFY_MAX, CLOSE_POLL_S = 5.5, 0.1
CLOSE_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException)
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


def write_json_atomic(path, obj, **kw):
    """同目录唯一临时文件写完再 os.replace：中途崩了不留半截文件，也不和别人撞同一个 .tmp；
    原文件的权限照旧保留；任何一步失败都删掉临时文件。"""
    try:
        mode = os.stat(path).st_mode & 0o7777
    except FileNotFoundError:
        mode = None
    fp = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=os.path.dirname(path) or ".",
                                     prefix=f".{os.path.basename(path)}.", suffix=".tmp", delete=False)
    try:
        with fp:
            json.dump(obj, fp, **kw)
        if mode is not None:
            os.chmod(fp.name, mode)
        os.replace(fp.name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(fp.name)


def ensure_beat_gif(cfg_dir=None):
    """节拍图素材 assets/divoom_beat.gif 缺了或校验不过（损坏 / 帧数不对）就重画（用 --use 选过的图案）。返回 True = 可用。"""
    cfg_dir = CFG_DIR if cfg_dir is None else cfg_dir
    try:
        from tools import beat_gif
        gif = os.path.join(cfg_dir, "assets", beat_gif.ASSET_NAME)
        if os.path.exists(gif):
            try:
                beat_gif.verify_gif(gif)
                return True
            except Exception as e:  # noqa: BLE001  Pillow 读坏图会抛各种异常
                say(f"节拍图素材校验不过，重新生成：{type(e).__name__}: {e}")
        os.makedirs(os.path.dirname(gif), exist_ok=True)
        beat_gif.save_gif(gif, beat_gif.chosen_style(cfg_dir))    # 按 tools/beat_gif.py --use 记下的图案重画
        return True
    except Exception as e:  # noqa: BLE001
        say(f"节拍图素材没准备好（节拍图会用 LedFx 自带图）：{type(e).__name__}: {e}")
        return False


def apply_effect_defaults(typ, conf, has_strip=True, cfg_dir=None, assets=True):
    """补齐本桥接需要的默认参数，返回新 dict（不改入参，用户已有的字段一律保留）：
    - equalizer2d 空配置 → DEFAULT_CONFIG；
    - 节拍图（keybeat2d）没给图时 LedFx 用自带骷髅 GIF 缩到 16×16，糊成一团：补 tools/beat_gif.py 画的素材
      （assets=False 时不补：别人开的 LedFx 配置目录不一定是 CFG_DIR，给了相对路径它也找不到）；
    - 放射（radial）的源灯条默认是 unknown，取不到像素就黑屏：有源灯条时指到 STRIP_VID。"""
    conf = dict(conf or {})
    if typ == DEFAULT_EFFECT and not conf:
        conf = dict(DEFAULT_CONFIG)
    elif typ == "keybeat2d" and assets and not conf.get("image_location"):
        if ensure_beat_gif(cfg_dir):
            from tools import beat_gif
            conf["image_location"] = beat_gif.ASSET_NAME
            if not conf.get("beat_frames"):       # 用户自己设过关键帧就留着
                conf["beat_frames"] = beat_gif.BEAT_FRAMES
    elif typ == "radial" and has_strip and conf.get("source_virtual") in (None, "", "unknown"):
        conf["source_virtual"] = STRIP_VID
    return conf


def saved_config_for(typ, cfg_dir=None):
    """config.json 里 divoom 已存的 typ 效果参数（先看当前效果，再看 effects 里存的）。
    返回 (found, conf)：found=False = 没存过 / 读不了，这时调用方不该拿 {} 去覆盖 LedFx 里的历史参数。"""
    cfg_dir = CFG_DIR if cfg_dir is None else cfg_dir
    try:
        with open(os.path.join(cfg_dir, "config.json"), encoding="utf-8") as fp:
            cfg = json.load(fp)
        v = next(v for v in cfg.get("virtuals", []) if v.get("id") == "divoom")
        eff = v.get("effect")
        if isinstance(eff, dict) and eff.get("type") == typ and isinstance(eff.get("config"), dict):
            return True, dict(eff["config"])
        conf = ((v.get("effects") or {}).get(typ) or {}).get("config")
        return (True, dict(conf)) if isinstance(conf, dict) else (False, {})
    except (OSError, ValueError, StopIteration, AttributeError, TypeError):
        return False, {}


def prepare_effects(cfg_dir=None):
    """启动 LedFx 前补节拍图 / 放射的默认参数（只在本桥接拉起 LedFx 之前调用，此时没人写 config.json）：
    素材缺了或坏了先重画；effects 里存的和当前效果（异常退出残留）缺默认字段都补上，用户自己的参数不动。
    出错只记一行，不影响启动。"""
    cfg_dir = CFG_DIR if cfg_dir is None else cfg_dir
    try:
        ensure_beat_gif(cfg_dir)
        path = os.path.join(cfg_dir, "config.json")
        try:
            with open(path, encoding="utf-8") as fp:
                cfg = json.load(fp)
        except FileNotFoundError:
            return                                # 首次运行还没有配置：LedFx 建好后下次再补（运行中由 sync_strip 修）
        v = next((v for v in cfg.get("virtuals", []) if v.get("id") == "divoom"), None)
        if v is None:
            return                                # 还没有 divoom 虚拟屏
        effs = v.setdefault("effects", {})
        confs = {typ: [effs.setdefault(typ, {"type": typ, "config": {}}).setdefault("config", {})]
                 for typ in ("keybeat2d", "radial")}
        cur = v.get("effect")
        if isinstance(cur, dict) and cur.get("type") in confs:
            confs[cur["type"]].append(cur.setdefault("config", {}))
        done = []
        for typ, msg in (("keybeat2d", "节拍图已设为内置 16×16 节拍动画"),
                         ("radial", f"放射的源灯条已指到 {STRIP_VID}")):
            changed = False
            for c in confs[typ]:
                new = apply_effect_defaults(typ, c, True, cfg_dir)
                if new != c:
                    c.update(new)
                    changed = True
            if changed:
                done.append(msg)
        if not done:
            return
        write_json_atomic(path, cfg, ensure_ascii=False, sort_keys=True, indent=4)   # 同 LedFx 自己的写法
        for m in done:
            say(m)
    except Exception as e:  # noqa: BLE001
        say(f"效果默认参数没准备好（不影响启动）：{type(e).__name__}: {e}")


async def launch_ledfx():
    """LedFx 没在跑就拉起来（只监听本机、独立进程组），返回 Owned；别人开的 LedFx 返回 None、不碰。"""
    if await asyncio.to_thread(ledfx_up):
        pid = OWNER.adopt()
        if pid:
            say("发现上次桥接被强制结束后留下的 LedFx，接管它，退出时一起关")
            return Owned(pid)
        say("LedFx 已在运行（不是本桥接拉起的），退出时不关它")
        return None
    await asyncio.to_thread(prepare_effects)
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


def _budget(deadline, cap=3.0):
    """单次请求的超时：不超过 cap，也不超过离 deadline 剩下的时间（超时不叠加）；已到时限抛 TimeoutError。"""
    if deadline is None:
        return cap
    left = deadline - time.monotonic()
    if left <= 0.05:
        raise TimeoutError("超过收尾时限")
    return min(cap, left)


def wait_closed(vid, deadline=None):
    """DELETE 之后轮询回读，直到效果为空且 active 明确是 False（过渡期 effect={} 但 active=True；
    缺 active 字段也不算关掉）。最多等 CLOSE_VERIFY_MAX（也不超过 deadline）；单次读失败接着读。
    返回 (状态, 说明)：closed = 关掉了 / on = 效果还挂着（DELETE 没生效，可以重发）/
    fading = 过渡还没完或读不准（不能重发 DELETE）/ unknown = 一次都没读到。"""
    end = time.monotonic() + CLOSE_VERIFY_MAX
    if deadline is not None:
        end = min(end, deadline)
    state, why = "unknown", "回读失败"
    for _ in range(round(CLOSE_VERIFY_MAX / CLOSE_POLL_S) + 1):
        try:
            v = virtual_state(vid, _budget(end))
        except CLOSE_ERRORS as e:
            if isinstance(e, TimeoutError) and time.monotonic() >= end - 0.05:
                break
            why = f"回读失败：{type(e).__name__}: {e}"
        else:
            typ = (v.get("effect") or {}).get("type")
            if typ:
                return "on", typ
            if v.get("active") is False:
                return "closed", None
            state, why = "fading", f"旧效果还在过渡（active={v.get('active')!r}）"
        if time.monotonic() + CLOSE_POLL_S >= end:
            break
        time.sleep(CLOSE_POLL_S)
    return state, why


def close_effect(vid, tries=2, verify=True, remember=True, deadline=None):
    """同 stop_effect，返回 (原效果 或 None, 关掉了没有)。DELETE 业务失败也回 HTTP 200
    （status=failed），所以要看 status；verify=True 时还要轮询回读到没有效果且 active 为 False 才算关掉。
    DELETE 成功后进入过渡就只等不重发；只有回读到效果还挂着才重发 DELETE。
    remember=False（放射的源灯条）不写「上次效果」。deadline（monotonic）：所有请求都在它之前结束。"""
    cur, fading = None, False
    try:
        v = virtual_state(vid, _budget(deadline))
        eff = v.get("effect") or {}
        if eff.get("type"):
            cur = (eff["type"], eff.get("config") or {})
        else:
            fading = v.get("active") is True     # 上一次 DELETE 的过渡还没完（如上次补关超时）
    except CLOSE_ERRORS as e:
        say(f"读取当前 LedFx 效果失败（照样关）：{type(e).__name__}: {e}")
    if fading and verify:                         # 再 DELETE 会重置过渡计时：只等它走完
        state, why = wait_closed(vid, deadline)
        if state == "closed":
            return None, True
        if state == "fading":
            say(f"关 LedFx 效果没在时限内确认（上次的过渡还没完）：{why}")
            return None, False
    if cur and remember:
        try:
            write_json_atomic(LAST_EFFECT, {"type": cur[0]})
        except OSError as e:
            say(f"保存上次效果失败（照样关）：{e}")
    for i in range(tries):
        try:
            r = api("DELETE", f"/virtuals/{vid}/effects", timeout=_budget(deadline))
            if isinstance(r, dict) and r.get("status") == "failed":
                raise ValueError(f"LedFx 拒绝：{(r.get('payload') or {}).get('reason')}")
            if not verify:
                return cur, True
            state, why = wait_closed(vid, deadline)
            if state == "closed":
                return cur, True
            if state == "fading":                 # 过渡中重发 DELETE 会重置过渡：不重发，直接报没确认
                say(f"关 LedFx 效果没在时限内确认：{why}")
                return cur, False
            raise ValueError(f"回读效果还开着：{why}")
        except CLOSE_ERRORS as e:
            say(f"关 LedFx 效果失败（第 {i + 1} 次）：{type(e).__name__}: {e}")
            if i + 1 < tries:
                if deadline is not None and time.monotonic() + 0.5 >= deadline:
                    break
                time.sleep(0.5)
    return cur, False


def virtual_state(vid, timeout=3):
    """virtual 的完整状态（effect / active / config…）。读不到（LedFx 回 failed / 格式不对）抛 ValueError。"""
    r = api("GET", f"/virtuals/{vid}", timeout=timeout)
    v = r.get(vid) if isinstance(r, dict) else None
    if not isinstance(v, dict) or not isinstance(v.get("effect") or {}, dict):
        raise ValueError(f"读不到 {vid} 的效果：{r}")
    return v


def effect_type(vid, timeout=3):
    """virtual 当前效果类型；没有效果返回 None。读不到抛 ValueError。"""
    return (virtual_state(vid, timeout).get("effect") or {}).get("type")


class Effect:
    """LedFx 效果开关。断推流时先关、恢复后按原样（类型 + 参数）再开。
    stop 置位（要退出了）后 on() 不再开效果：收尾已经关了效果、马上就断推流。
    strip = 放射的源灯条：divoom 在放射时由 sync_strip() 开它；off() 连它一起关并回读确认。
    audio_up / gen：推流当前连着没有、连接代次（AudioLink 连上 / 断开时经 mark_audio_up/down 维护，
    不拿锁、立即生效）；on() 和 sync_strip 发请求前后都对一次，代次变了就不开、开了的补关。
    external = LedFx 不是本桥接拉起的：它的配置目录不一定是 CFG_DIR，不拿本地 config.json 的参数覆盖它。"""
    READBACK_TRIES, READBACK_GAP = 3, 0.1         # 开效果后回读为空：再读几次、每次隔几秒
    PATCH_TRIES = 3                               # 自动补默认参数遇到网络错误最多试几次

    def __init__(self, vid, wanted=None, saved=(None, {}), stop=None, strip=None, external=False):
        self.vid, self.wanted, self.saved = vid, wanted, saved
        self.stop = stop
        self.strip = strip
        self.external = external
        self.resume = None
        self.touched = False                      # 开过（或试图开过）效果，退出时要关
        self.active = False                       # on() 成功后 True、off() 置 False：只在这期间开源灯条
        self.audio_up = True                      # 单测直接构造后就 on()：默认算连着
        self.gen = 0
        self.unclosed = []                        # 上次 off() 没确认关掉的：主效果 / 源灯条
        self._patched = set()                     # 补过（或被 LedFx 明确拒绝）的 (效果, 原配置)：不再修
        self._patch_fails = {}                    # 同上，网络出错的次数
        self._write_lock = threading.Lock()
        self._inflight_writes = 0                 # 还在后台线程里没返回的开效果 POST（协程被取消了线程也照跑）
        self._late_fail_seq = 0                   # 迟到写补关没确认的次数（off() 前后对比）
        self._late_failed = set()                 # 迟到写补关没确认、还没被 off() 亲自关掉的 vid
        self.lock = asyncio.Lock()

    def has_inflight_writes(self):
        with self._write_lock:
            return self._inflight_writes > 0

    def _post_effect_sync(self, vid, body, timeout, gen, need_active):
        """开效果 POST 的统一入口，跑在 to_thread 线程里：外层协程被取消，这里照样收尾。
        POST 返回时已断流 / 要退出（need_active 时还要求 active）：在线程里立刻有界补关，绝不放任
        迟到的 POST 把效果留着。返回 (LedFx 回包, 是否已补关)。在途期间 off() 不会宣告关闭成功。"""
        def ok():
            return self._still(gen) if need_active else self._live(gen)
        with self._write_lock:
            self._inflight_writes += 1
        try:                                      # 补关做完才减计数：补关期间 off() 也看得到在途写
            try:
                r = api("POST", f"/virtuals/{vid}/effects", body, timeout)
            except Exception:
                if not ok():                      # 可能已在 LedFx 生效、只是读回包时出错 / 超时：照样补关
                    self._compensate_late_write(vid)
                raise
            if ok():
                return r, False
            self._compensate_late_write(vid)
            return r, True
        finally:
            with self._write_lock:
                self._inflight_writes -= 1

    def _compensate_late_write(self, vid):
        """迟到写的有界补关（线程里调）；没确认关掉就记下来，off() 据此不报关闭成功。"""
        try:
            _, done = close_effect(vid, tries=1, verify=True, remember=False, deadline=time.monotonic() + 2.0)
        except Exception as e:  # noqa: BLE001  兜底：线程里不能再抛
            say(f"迟到的开效果请求补关出错：{type(e).__name__}: {e}")
            done = False
        if done is not True:
            say(f"迟到的开效果请求补关没确认（{vid}），收尾不会宣告已关")
            with self._write_lock:
                self._late_fail_seq += 1
                self._late_failed.add(vid)

    def mark_audio_down(self):
        """推流断了 / 要关效果了：立刻作废正在排队或进行中的开效果 / 开灯条（不等锁）。"""
        self.audio_up = False
        self.active = False
        self.gen += 1

    def mark_audio_up(self):
        self.audio_up = True
        self.gen += 1

    def _stopping(self):
        return self.stop is not None and self.stop.is_set()

    def _live(self, gen):
        """推流还是开始时那次连接、也没在退出：这期间才能开效果。"""
        return self.audio_up and self.gen == gen and not self._stopping()

    def _can_open_strip(self):
        return self.active and self.audio_up and not self._stopping()

    def _still(self, gen):
        return self.active and self._live(gen)

    def _request(self):
        """要发的开效果请求 → (body, 开好后要不要按实际配置补默认)。
        配置可信（断流前从 LedFx 读回的 / 本地 config.json 真读到了）才带 config；否则省略 config，
        让 LedFx 用它自己存的这个效果的历史参数，开好后只补缺的默认字段，不覆写用户参数。"""
        if self.resume:
            typ, conf, known = self.resume[0], self.resume[1], True
        elif self.wanted:
            typ = self.wanted
            known, conf = (False, {}) if self.external else saved_config_for(typ)
        else:
            (typ, conf), known = self.saved, not self.external
        typ = typ or DEFAULT_EFFECT
        if not known:
            return {"type": typ}, True
        return {"type": typ, "config": apply_effect_defaults(typ, conf, bool(self.strip),
                                                            assets=not self.external)}, False

    async def _undo(self, typ):
        """开效果途中断流 / 要退出了：有界补关，不报成功。"""
        _, ok = await asyncio.to_thread(close_effect, self.vid, 1, True, False, time.monotonic() + 3.0)
        say(f"开效果 {typ} 途中推流断了或要退出了，已补关" + ("" if ok else "（没能确认，收尾会再关）"))
        return False

    async def on(self):
        """开效果；正在退出 / 推流没连着时不开，返回 False。LedFx 拒绝（HTTP 200 + status=failed）或
        回读没有效果都抛 BridgeError，不报成功。POST 后到回读完成前推流断了或要退出了：补关、返回 False。"""
        async with self.lock:
            gen = self.gen
            if self._stopping():
                say("正在退出，不再打开 LedFx 效果")
                return False
            if not self._live(gen):
                say("音频推流没连着，先不开 LedFx 效果")
                return False
            body, fill = await asyncio.to_thread(self._request)   # 可能要画节拍图素材
            typ = body["type"]
            if not self._live(gen):
                say("正在退出或推流断了，不再打开 LedFx 效果")
                return False
            self.touched = True
            r, undone = await asyncio.to_thread(self._post_effect_sync, self.vid, body, 5, gen, False)
            if undone:
                say(f"开效果 {typ} 途中推流断了或要退出了，已补关")
                return False
            if not self._live(gen):
                return await self._undo(typ)
            if isinstance(r, dict) and r.get("status") == "failed":
                raise BridgeError(f"LedFx 拒绝打开效果 {typ}："
                                  f"{(r.get('payload') or {}).get('reason')}")
            got, conf = None, {}
            for i in range(self.READBACK_TRIES + 1):  # LedFx 挂效果是异步的：刚 POST 完可能还读不到
                cur = await asyncio.to_thread(api, "GET", f"/virtuals/{self.vid}")
                try:
                    eff = cur[self.vid].get("effect") or {}
                    got, conf = eff.get("type"), eff.get("config") or {}
                except (KeyError, TypeError, AttributeError):
                    got = None
                if not self._live(gen):
                    return await self._undo(typ)
                if got or i == self.READBACK_TRIES:
                    break
                if self.stop is not None:
                    if await self.stop.sleep(self.READBACK_GAP):
                        return await self._undo(typ)
                else:
                    await asyncio.sleep(self.READBACK_GAP)
            if not got:
                raise BridgeError(f"打开效果 {typ} 后回读没有效果")
            if fill:
                await self._fill_defaults(got, conf, gen)
            if not self._live(gen):
                return await self._undo(typ)
            self.active = True
            say(f"LedFx 效果：{got}（换效果：浏览器开 http://127.0.0.1:8888）")
            return True

    async def _fill_defaults(self, typ, conf, gen):
        """省略 config 开的效果：按 LedFx 实际生效的参数，只补缺的默认字段（用户参数原样保留）。"""
        new = await asyncio.to_thread(apply_effect_defaults, typ, conf, bool(self.strip), None,
                                      not self.external)
        if new == conf or not self._live(gen):
            return
        try:                                      # 画素材期间用户在面板换了 / 改了 / 关了：不覆盖、不重新点亮
            v = await asyncio.to_thread(virtual_state, self.vid)
        except CLOSE_ERRORS as e:
            say(f"补 {typ} 默认参数前回读失败，先不补：{type(e).__name__}: {e}")
            return
        eff = v.get("effect") or {}
        if (v.get("active") is not True or eff.get("type") != typ
                or (eff.get("config") or {}) != conf or not self._live(gen)):
            say(f"补 {typ} 默认参数期间效果被换过或关了，放弃修补")
            return
        r, _ = await asyncio.to_thread(self._post_effect_sync, self.vid, {"type": typ, "config": new}, 5, gen, False)
        if isinstance(r, dict) and r.get("status") == "failed":
            say(f"给 {typ} 补默认参数被 LedFx 拒绝（照用它存的参数）：{(r.get('payload') or {}).get('reason')}")
        else:
            say(f"已给 {typ} 补上缺的默认参数（其余沿用 LedFx 里存的）")

    async def off(self, timeout=7.0):
        """关效果（有源灯条连它一起、同一个截止时间并发关）并回读确认；返回 True = 都确认关掉了。
        拿锁之前先 mark_audio_down()：排在锁后面的 on() / sync_strip 不会再开。
        主效果出异常（如 IncompleteRead）也照样关灯条；没关掉的记在 self.unclosed。"""
        self.mark_audio_down()
        with self._write_lock:
            seq0 = self._late_fail_seq
        async with self.lock:
            deadline = time.monotonic() + timeout
            names = ["主效果"] + (["源灯条"] if self.strip else [])
            jobs = [asyncio.to_thread(close_effect, self.vid, deadline=deadline)]
            if self.strip:
                jobs.append(asyncio.to_thread(close_effect, self.strip, remember=False, deadline=deadline))
            self.unclosed = []
            closed = set()                        # 本次亲自确认关掉的 vid
            vids = dict(zip(names, [self.vid, self.strip]))
            for name, r in zip(names, await asyncio.gather(*jobs, return_exceptions=True)):
                if isinstance(r, BaseException):
                    say(f"关{name}出错：{type(r).__name__}: {r}")
                    self.unclosed.append(name)
                    continue
                cur, ok = r
                if cur and name == "主效果":
                    self.resume = cur
                if not ok:
                    say(f"{name}没能确认关掉")
                    self.unclosed.append(name)
                else:
                    closed.add(vids[name])
            with self._write_lock:
                inflight, seq, failed = self._inflight_writes, self._late_fail_seq, set(self._late_failed)
            if inflight > 0:                      # 还有开效果 POST 没返回：它随时可能迟到生效，不能报关掉了
                say("还有开效果的请求没返回（LedFx 卡住），结果不确定，不能宣告效果已关")
                self.unclosed.append("在途的开效果请求")
            if seq != seq0 or failed - closed:    # 迟到写补关失败，且这次没亲自把它关掉
                say("有迟到的开效果请求没能确认补关，不能宣告效果已关")
                self.unclosed.append("迟到的开效果请求")
            if not self.unclosed:
                with self._write_lock:
                    self._late_failed -= closed
            return not self.unclosed

    async def _patch_defaults(self, typ, conf, gen, deadline):
        """面板现选的放射 / 节拍图缺默认参数（首次启动没 config.json、外部 LedFx）：补上后 POST 一次。
        调用方保证 divoom 当前 active 为 True。用户已有的图 / 源灯条不动；发之前再读一次，用户期间换了效果、
        改了参数或关了效果就放弃；POST 成功或被明确拒绝后同一份配置不再修，网络出错最多试 PATCH_TRIES 次。
        返回之后生效的 config。"""
        if typ == "radial" and (not self.strip or conf.get("source_virtual") not in (None, "", "unknown")):
            return conf
        if typ == "keybeat2d" and (self.external or conf.get("image_location")):
            return conf                           # 外部 LedFx 的素材目录对不上，不乱指
        key = (typ, json.dumps(conf, sort_keys=True, default=str))
        if key in self._patched:
            return conf
        new = await asyncio.to_thread(apply_effect_defaults, typ, conf, bool(self.strip))
        if new == conf or not self._still(gen):
            return conf
        try:
            v = await asyncio.to_thread(virtual_state, self.vid, _budget(deadline))
            eff = v.get("effect") or {}
            if (v.get("active") is not True or eff.get("type") != typ
                    or (eff.get("config") or {}) != conf or not self._still(gen)):
                return conf                       # 画素材期间用户换了 / 改了 / 关了：不覆盖
            r, _ = await asyncio.to_thread(self._post_effect_sync, self.vid, {"type": typ, "config": new},
                                           _budget(deadline), gen, True)
        except CLOSE_ERRORS as e:
            n = self._patch_fails[key] = self._patch_fails.get(key, 0) + 1
            if n >= self.PATCH_TRIES:
                self._patched.add(key)
            say(f"自动补 {typ} 默认参数出错（第 {n} 次{'，不再重试' if n >= self.PATCH_TRIES else '，稍后再试'}）："
                f"{type(e).__name__}: {e}")
            return conf
        self._patched.add(key)
        if isinstance(r, dict) and r.get("status") == "failed":
            say(f"自动补 {typ} 默认参数被 LedFx 拒绝（不再重试）：{(r.get('payload') or {}).get('reason')}")
            return conf
        say({"radial": f"放射的源灯条没设，已自动指到 {self.strip}",
             "keybeat2d": "节拍图没选图，已自动用内置 16×16 节拍动画"}[typ])
        return new

    async def sync_strip(self):
        """每秒巡检一次 divoom：面板现选的放射 / 节拍图缺默认参数顺手补上；当前是放射且源灯条指到我们的
        STRIP_VID 就给它开 scroll，换走了就关（省 CPU）。没有源灯条（建不出来 / 被占用）时只做修补。
        和 on/off 同一把锁，且 POST 前后都核对推流代次：off()（断推流 / 退出前）之后、下一次连上并 on()
        之前绝不开灯条，免得 LedFx 回退去开音箱麦克风；POST 途中断了就立刻补关。"""
        async with self.lock:
            gen = self.gen
            deadline = time.monotonic() + STRIP_SYNC_S
            want = False
            if self._can_open_strip():
                v = await asyncio.to_thread(virtual_state, self.vid, _budget(deadline))
                eff = v.get("effect") or {}
                typ, conf = eff.get("type"), eff.get("config") or {}
                on = v.get("active") is True      # 关着的 virtual 绝不去 POST：会把用户关掉的效果重新点亮
                if on and typ in ("radial", "keybeat2d") and self._still(gen):
                    conf = await self._patch_defaults(typ, conf, gen, deadline)
                # 用户给放射指了别的源灯条（或修补被拒还是 unknown）就不开我们的灯条
                want = (bool(self.strip) and on and typ == "radial"
                        and conf.get("source_virtual") == self.strip)
            if not self.strip:
                return
            have = await asyncio.to_thread(effect_type, self.strip, _budget(deadline))
            if want and not have:
                if not self._still(gen):
                    return                        # 查状态期间断流 / 要退出了：不开
                typ, conf = STRIP_EFFECT
                r, undone = await asyncio.to_thread(self._post_effect_sync, self.strip,
                                                    {"type": typ, "config": conf}, _budget(deadline), gen, True)
                if undone or not self._still(gen):   # POST 途中断流 / 要退出了：（线程里已）补关，再放锁
                    ok = True
                    if not undone:
                        _, ok = await asyncio.to_thread(close_effect, self.strip, 1, True, False,
                                                        time.monotonic() + 2.5)
                    say("放射：开源灯条途中推流断了或要退出了，已补关" + ("" if ok else "（没能确认）"))
                    return
                if isinstance(r, dict) and r.get("status") == "failed":
                    raise ValueError(f"LedFx 拒绝：{(r.get('payload') or {}).get('reason')}")
                say("放射：源灯条已打开")
            elif have and not want:
                _, ok = await asyncio.to_thread(close_effect, self.strip, 1, True, False,
                                                time.monotonic() + 2.5)
                if ok:
                    say("放射：已换走，源灯条已关")

    async def watch_strip(self, every=1.0):
        """每秒巡检一次（sync_strip），直到 stop。LedFx 偶尔不回包只记一笔（同样的错不重复记），不影响推屏和音频。"""
        last = None
        while not self.stop.is_set():
            try:
                await self.sync_strip()
                last = None
            except Exception as e:  # noqa: BLE001
                msg = f"{type(e).__name__}: {e}"
                if msg != last:
                    say(f"效果巡检 / 放射源灯条同步失败：{msg}")
                last = msg
            if await self.stop.sleep(every):
                return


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


def ensure_strip():
    """放射的源灯条：LedFx 里一个叫 Divoom Strip 的 dummy 设备（不连实物，只给 radial 取像素）。
    返回它的 virtual id；建不出来返回 None（放射会黑屏，其余效果照常）。不开效果。
    同名设备 / virtual 不是这样的 dummy 灯条（用户自己的实体灯条、像素数不对、缺关键字段）就不接管，
    绝不对它 POST / DELETE。"""
    want_segs = [[STRIP_VID, 0, STRIP_PIXELS - 1, False]]
    try:
        devs = api("GET", "/devices")["devices"]
        if STRIP_VID in devs:
            dev = devs[STRIP_VID] or {}
            px = (dev.get("config") or {}).get("pixel_count")
            if dev.get("type") != "dummy" or px != STRIP_PIXELS:
                return _strip_taken(f"设备类型 {dev.get('type')}、{px} 像素")
        else:
            r = api("POST", "/devices", {"type": "dummy", "config": {
                "name": "Divoom Strip", "pixel_count": STRIP_PIXELS, "refresh_rate": 30}})
            if not isinstance(r, dict) or r.get("status") != "success":
                raise ValueError(f"LedFx 拒绝：{(r.get('payload') or {}).get('reason') if isinstance(r, dict) else r}")
            say("已在 LedFx 里新建放射用的源灯条 Divoom Strip")
        v = virtual_state(STRIP_VID)              # 同名虚拟灯条要读得到，且整条只挂在这个 dummy 设备上
        if v.get("is_device") != STRIP_VID:
            return _strip_taken(f"virtual 属于设备 {v.get('is_device')!r}")
        segs = v.get("segments")
        if not isinstance(segs, list) or [list(x) if isinstance(x, (list, tuple)) else x
                                          for x in segs] != want_segs:
            return _strip_taken(f"virtual 分段是 {segs!r}，不是整条 {want_segs}")
        return STRIP_VID
    except CLOSE_ERRORS as e:
        say(f"放射用的源灯条没准备好（放射会黑屏，其他效果照常）：{e}")
        return None


def _strip_taken(why):
    say(f"【警告】LedFx 里的 {STRIP_VID} 不是本桥接建的 {STRIP_PIXELS} 像素 dummy 灯条（{why}），"
        "不接管也不改它；放射会黑屏，其他效果照常")
    return None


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

    proc._errs = collections.deque(maxlen=3)     # 最近几行非空报错：退出后判断是睡眠中断还是没权限
    proc._last_err = None
    proc._err_done = threading.Event()           # stderr 读到头（进程退了）才置位

    def errs():                                  # audiotap 的报错（如"抓取停止：…"）也进日志
        try:
            for line in proc.stderr:
                text = line.decode("utf-8", "replace").strip()
                if text and not text.startswith("audiotap: 开始抓取"):
                    proc._errs.append(text)      # 先进缓冲再打日志：日志慢也不耽误 _reader 判断
                    proc._last_err = text
                say("audiotap：" + text)
        finally:
            proc._err_done.set()
    threading.Thread(target=errs, daemon=True).start()
    return proc


def tap_errors(proc):
    """audiotap 退出后留下的最近报错（等 stderr 读到头，最多 0.5 秒）。
    返回 (报错文字, 收完没有)：收完 = stderr 已读到头（假进程没有读线程，算收完）。"""
    done = getattr(proc, "_err_done", None)
    complete = True if done is None else done.wait(0.5)
    errs = tuple(getattr(proc, "_errs", None) or ())    # 拷一份快照，不和读 stderr 的线程抢
    text = " / ".join(errs) if errs else (getattr(proc, "_last_err", None) or "")
    return text, complete


def tap_sleeping(err):
    """报错文字明确说是睡眠 / 息屏 / 合盖（SCStream -3815）或暂时没有显示器。"""
    t = (err or "").lower()
    return "-3815" in t or "没有找到显示器" in t or "no display" in t


def tap_interrupted(code, err):
    """系统中断了录屏 / 录音：退出码 2，或报错明确是睡眠 / 无显示器。等系统恢复就好，不是权限问题。
    （只有报错文字明确是睡眠的才无限退避；没说原因的退出码 2 由 _reader 限次。）"""
    return code == 2 or tap_sleeping(err)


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
    结束由 close() 控制：要等效果关掉之后才停推流。
    ready = 第一次连上（一次性）；connected = 当前连着没有。on_up / on_down（同步、不等锁）在连上 /
    断开的当下就调，好让 Effect 立刻作废进行中的开灯条；on_lost（关效果）在 on_down 之后。"""
    WS_RETRIES = 4
    RECLOSE_TRIES = 3                             # 重连后补关旧效果最多试几次，还关不掉就报错退出
    UNKNOWN_CODE2_LIMIT = 10                      # 没说原因的退出码 2 连续这么多次就放弃（不像睡眠，别永远空转）
    STABLE_S = 30.0                               # 重连后连续推流这么久，重试计数才清零（防"连上就断"无限循环）

    def __init__(self, stop, board, hooks, latency="balanced", wav=None,
                 on_lost=None, on_back=None, connect_ws=aiohttp_ws, open_tap=None,
                 on_up=None, on_down=None, ledfx_alive=None):
        self.stop, self.board, self.hooks = stop, board, hooks
        self.read_n, qmax = LATENCY[latency]
        self.q = DropQueue(qmax)
        self.wav = wav
        self.on_lost, self.on_back = on_lost, on_back
        self.on_up, self.on_down = on_up, on_down
        self.ledfx_alive = ledfx_alive            # 本桥接拉起的 LedFx：进程没了就别白等重连
        self.connected = False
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

    def _up(self):
        self.connected = True
        if self.on_up:
            self.on_up()

    def _down(self):
        if self.connected:
            self.connected = False
            if self.on_down:
                self.on_down()

    async def _lost(self):
        """断流后关效果；返回 True = 确认关掉了。没确认不装作没事：重连前再试，退出时由收尾兜底关 LedFx。"""
        try:
            if await self.on_lost() is not False:
                return True
            say("【错误】断流后关效果没能确认，LedFx 可能回退去开音箱麦克风；重连前会再关，退出时兜底关 LedFx")
        except Exception as e:
            say(f"【错误】断流后关效果出错：{type(e).__name__}: {e}；重连前会再关，退出时兜底关 LedFx")
        return False

    async def run(self):
        # effect_on：断流后关过效果、还没重新开 = False；unconfirmed：断流后那次关效果没确认
        fails, effect_on, unconfirmed = 0, True, False
        while not self.closing.is_set():
            up = None
            try:
                async with self.connect_ws() as ws:
                    dr = asyncio.create_task(self._watch(ws))   # 一连上就盯着：断了立刻作废代次
                    try:
                        if not await self._start(ws, dr):
                            return
                        if unconfirmed and self.on_lost:
                            if not await self._reclose(dr):
                                if dr.done():
                                    raise ConnectionError("LedFx 关闭了音频 websocket（补关期间）")
                                self._fail("重连后仍无法确认关闭旧效果，退出以防状态异常")
                                return
                            unconfirmed = False
                        self._check(dr)
                        self._up()
                        if not effect_on and self.on_back:
                            effect_on = True
                            back = await self.on_back()
                            self._check(dr)       # on_back 期间断了：代次已作废，不报恢复，走断流
                            if back is not False:
                                say("音频推流恢复了，效果已重新打开")
                        self.board.set(ok="ws")
                        self.ready.set()
                        up = time.monotonic()
                        await self._pump(ws, dr)
                        with contextlib.suppress(Exception):
                            await self._send(ws, {"type": "audio_stream_stop", "client": CLIENT})
                        return
                    finally:
                        self._down()              # 先于关 websocket、先于 on_lost
                        dr.cancel()
                        await asyncio.gather(dr, return_exceptions=True)
            except BridgeError as e:
                self._fail(str(e))
                return
            except Exception as e:
                err = e
            if self.closing.is_set() or self.stop.is_set():
                return                            # 正在收尾（如关自己的 LedFx 断了连接）：不记断流、不关不重连
            if not self.ready.is_set():
                self._fail(f"连不上 LedFx 音频推流：{type(err).__name__}: {err}")
                return
            if up is not None and time.monotonic() - up >= self.STABLE_S:
                fails = 0                         # 上一次连接稳定推流够久才算真恢复
            fails += 1
            self.board.set(error="ws")
            say(f"LedFx 音频推流断了：{type(err).__name__}: {err}")
            if self.ledfx_alive is not None and not self.ledfx_alive():
                self.board.set(error="fatal")      # 进程都没了：没有效果在开，也连不回来
                self.stop.request("LedFx 进程已退出，不再重连推流（看 ledfx_config/ledfx.log）", EXIT_LEDFX)
                return
            if effect_on or unconfirmed:
                first, effect_on = effect_on, False
                if self.on_lost:
                    say("先关效果（免得 LedFx 回退去开音箱麦克风），再重连推流…" if first
                        else "上次断流后效果没确认关掉，重连前再关一次…")
                    unconfirmed = not await self._lost()
            if fails > self.WS_RETRIES:
                self._fail(f"推流重连 {self.WS_RETRIES} 次都没恢复")
                return
            if await self.stop.sleep(backoff(fails, 1, 8)):
                return

    async def _send(self, ws, msg):
        """发一条消息；卡住超过 WS_SEND_TIMEOUT 抛 TimeoutError（按断线处理，不无限等）。"""
        self.mid += 1
        await asyncio.wait_for(ws.send_json({"id": self.mid, **msg}), WS_SEND_TIMEOUT)

    async def _watch(self, ws):
        """读掉服务器推来的消息；读到头 / 出错 = 连接断了：立刻 _down()（作废 Effect 代次），不等 _pump 发现。"""
        try:
            async for _ in ws:
                pass
        finally:
            self._down()

    @staticmethod
    def _check(dr):
        if dr.done():
            raise ConnectionError("LedFx 关闭了音频 websocket")

    async def _reclose(self, dr):
        """重连上了、但上次断流后关效果没确认：先有界重试补关（最多 RECLOSE_TRIES 次，短退避，
        停止 / 连接又断了随时打断）。返回 True = 确认关掉了，可以重开。"""
        for i in range(self.RECLOSE_TRIES):
            say(f"上次断流后效果没确认关掉：推流已恢复，先补关核验再重开（第 {i + 1} 次）…")
            if await self._lost():
                return True
            if dr.done() or await self.stop.sleep(0.2 * (i + 1)) or dr.done():
                return False
        return False

    async def _start(self, ws, dr=None):
        await self._send(ws, {"type": "audio_stream_start", "client": CLIENT})
        for _ in range(40):                       # 最多等 10 秒：LedFx 刚起来时枚举网页推流输入较慢
            if await self.stop.sleep(0.25) or self.closing.is_set():
                return False
            if dr is not None:
                self._check(dr)                   # 选音期间连接断了：别在死连接上接着选
            if await asyncio.to_thread(select_audio):
                if dr is not None:
                    self._check(dr)
                say("声音已接到 LedFx")
                return True
        raise BridgeError("没能把 LedFx 音频输入切到推流，不开效果（免得它去开音箱麦克风）")

    async def _pump(self, ws, dr):
        while not self.closing.is_set():
            self._check(dr)
            try:
                pcm = await self.q.get(0.25)
            except TimeoutError:
                continue
            await self._send(ws, {"type": "audio_stream_data_v2", "client": CLIENT,
                                  "data": base64.b64encode(pcm).decode()})
            self.sent += 1

    async def close(self, timeout=4.0):
        """停推流（发 audio_stream_stop）、停 audiotap、等读线程结束；timeout 是整体预算。
        返回 True = 推流任务结束了、读线程也退出了（audiotap 已回收）；否则 False（可能留下孤儿 audiotap）。"""
        end = time.monotonic() + timeout

        def rest(cap):
            return max(0.05, min(cap, end - time.monotonic()))
        self.closing.set()
        p = self.proc
        if p is not None:
            p.terminate()                         # 读线程会从 read() 里出来并回收它
        task_ok = thread_ok = True
        if self.task:
            done, _ = await asyncio.wait({self.task}, timeout=rest(timeout * 0.5))
            if not done:
                self.task.cancel()
                await asyncio.wait({self.task}, timeout=rest(1.0))
            task_ok = self.task.done()
        if self.thread:
            await asyncio.to_thread(self.thread.join, rest(2.0))
            if self.thread.is_alive():
                await asyncio.to_thread(reap, self.proc, rest(1.0))
                await asyncio.to_thread(self.thread.join, rest(0.5))
            thread_ok = not self.thread.is_alive()
        proc_ok = True
        p = self.proc
        if p is not None and callable(getattr(p, "poll", None)):
            if p.poll() is None:                  # 读线程退了不等于 audiotap 真没了：再核实一次
                await asyncio.to_thread(reap, p, rest(1.0))
            proc_ok = p.poll() is not None
        if not proc_ok:
            say(f"停音频：audiotap（pid {getattr(p, 'pid', '?')}）还活着，没能回收")
        if not task_ok:
            say("停音频：推流任务没在时限内结束")
        if not thread_ok:
            say("停音频：读 audiotap 的线程没在时限内退出（audiotap 可能还在）")
        return task_ok and thread_ok and proc_ok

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
            self.stop._stamp()
            self.stop.thread.set()

    def _deliver(self, blk):
        if self._tap_err:
            self._tap_err = False
            self._call(functools.partial(self.board.set, ok="tap"))
        self.hooks.audio(rms_level(blk))
        self._call(self.q.put, to_pcm16(blk))

    def _reader(self):
        # quick：连续很快就退（致死计数）；recover：连续系统中断（只退避）；code2：其中没说原因的退出码 2
        quick = recover = code2 = 0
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
                    if code is None:              # 假进程（单测 / WavTap）自己报退出码
                        code = getattr(proc, "returncode", None)
                if self.closing.is_set():
                    return
                if self.wav:
                    self._call(self.stop.request, "--wav 音频播完了")
                    return
                ran = time.monotonic() - started
                err, complete = tap_errors(proc)
                # stderr 没收完（日志卡住）又是 1 / 2：原因未定，别急着当成没权限判死，按没说原因的中断有界重试
                unsure = not complete and code in (1, 2) and not tap_sleeping(err)
                if unsure:
                    err = (err + " / " if err else "") + "（stderr 没收完，原因未定）"
                if tap_interrupted(code, err) or unsure:
                    # 睡眠 / 息屏：屏幕、效果、推流都不动，只按 1, 2, 4… 秒（封顶 60）重启 audiotap
                    if ran >= self.STABLE_S:
                        recover = code2 = 0
                    recover += 1
                    quick = 0
                    code2 = 0 if tap_sleeping(err) else code2 + 1
                    if code2 >= self.UNKNOWN_CODE2_LIMIT:
                        self._call(self._fail, f"audiotap 连续 {code2} 次退出（退出码 {code}）且没说明原因"
                                               f"（不像睡眠 / 息屏{'；最后报错：' + err if err else ''}）")
                        return
                    wait = backoff(recover, 1.0, 60.0)
                    self._tap_err = True
                    self._call(functools.partial(self.board.set, error="tap"))
                    if recover == 1 or recover % 5 == 0:
                        say(f"audiotap 被系统中断（退出码 {code}{'：' + err if err else ''}；多半是合盖 / 息屏 / 睡眠），"
                            f"{wait:.0f} 秒后重试（第 {recover} 次），屏幕和 LedFx 不断")
                    if self.closing.wait(wait):
                        return
                    continue
                recover = 0
                quick = quick + 1 if ran < 10 else 1
                if quick >= 3:
                    detail = f"最后报错：{err}" if err else ("1 多半是没有录屏权限" if code == 1 else "没有报错输出")
                    self._call(self._fail, f"audiotap 连续 {quick} 次很快就停了（退出码 {code}；{detail}）")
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
    raw_key = raw_fr = None                       # 最近一次解码的 DDP 原始数据和像素：静止画面不重复解码
    wrap_seen = None                              # 已自检过的那次跳号时间

    def replay():
        """屏幕上的画面作废了（重连 / 取消暂停）：LedFx 没发新帧也要把最后一帧重新推上去。"""
        nonlocal raw_key, seen
        raw_key = None
        if ddp.frame is not None:
            seen = ddp.count - 1

    async def redo(reason):
        """断开重连，返回新 client（要退出时 None）。"""
        nonlocal last_sent, ctl_m, blank
        t = time.monotonic()
        await screen.close()
        client = await screen.open(reconnect=True)
        if client:
            say(f"（{reason}：屏幕停了 {time.monotonic() - t:.1f} 秒）")
        last_sent, ctl_m, blank = None, None, paused    # 重推画面，重新应用亮度/暂停
        replay()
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
                    if paused and not p:
                        replay()                  # 取消暂停：黑屏换回最后一帧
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
                        await asyncio.wait_for(push_frame(client, BLACK, fast=False), PUSH_TIMEOUT)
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
                if key is not None and key == raw_key:
                    # 同样的画面（静音全黑、静止效果）：已推过的直接跳过，否则复用解码结果（压色也命中缓存）
                    if not can_render and last_sent is not None and quant.peek(key) is last_sent:
                        continue
                    fr = raw_fr
                else:
                    fr = to_pixels(key)
                    raw_key, raw_fr = key, fr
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


CLEANUP_BUDGET = 16.0                             # 收尾总预算，严格低于面板 21 秒后 SIGKILL
AUDIO_RESERVE = 2.5                               # 其中留给停音频的：audiotap 绝不能因为前面超时被一起杀成孤儿


async def cleanup(display=None, effect=None, audio=None, transport=None, owned=None, strip_task=None,
                  budget=CLEANUP_BUDGET, started=None):
    """固定顺序，每步出错都不影响后面：停推屏(关 BLE) → 作废开效果 / 开灯条并等巡检自然结束 → 关效果 →
    关本桥接拉起的 LedFx（别人开的不关）→ 停推流/audiotap → 关 DDP。
    自己拉起的 LedFx 一律在断流之前关：效果已关时 LedFx 还要 5 秒才释放音频源，这期间断流它也可能
    回退去开音箱麦克风。关没关掉以进程确实没了为准。
    全程在 budget 秒内（started = 第一次收到停止的时刻，进收尾之前已经耗掉的时间也算）：前面各步按剩余
    时间（先扣掉 AUDIO_RESERVE）分超时，停音频至少有 AUDIO_RESERVE 秒。
    返回 False = 收尾出了不能自愈的问题（别人开的 LedFx 效果没确认关掉 / 自己的 LedFx 关不掉 /
    audiotap 没停干净），调用方改非零退出码。"""
    end = (started if started is not None else time.monotonic()) + budget

    def left(cap):
        """停音频之前的步骤：不超过 cap，也不吃掉留给停音频的时间。"""
        return max(0.1, min(cap, end - AUDIO_RESERVE - time.monotonic()))

    async def step(name, aw, timeout):
        try:
            return await asyncio.wait_for(aw, timeout)
        except Exception as e:
            say(f"收尾：{name}失败：{type(e).__name__}: {e}")
            return False

    async def stop_ledfx(last, t):
        await step("关 LedFx", asyncio.to_thread(owned.stop, max(0.3, t - 2.5)), t)
        if owned.alive():
            say("【收尾错误】本桥接拉起的 LedFx 进程还在，" +
                ("保留记录，下次启动会接管并关掉它" if last else "停推流后再补关一次"))
            return False
        OWNER.clear()
        return True

    ok = True
    if display is not None:
        t = left(7.0)
        await step("停推屏", finish_task(display, max(0.1, t - 2.0)), t)
    if effect is not None:
        effect.mark_audio_down()
    if strip_task is not None:                    # stop 已置位：它的 sleep 立刻醒，进行中的同步先做完或自己补关
        t = left(6.0)
        await step("停效果巡检", finish_task(strip_task, max(0.1, t - 2.0)), t)
    off_ok = True
    if effect is not None and effect.touched:
        t = left(7.5)
        off_ok = await step("关效果", effect.off(max(0.1, t - 0.5)), t)
    ledfx_down = False
    if owned is not None:
        if off_ok is False:
            say("收尾：效果没能确认关掉，先关本桥接拉起的 LedFx 再停推流（免得它回退去开音箱麦克风）")
        ledfx_down = await stop_ledfx(False, left(7.0))
    elif off_ok is False:
        what = "、".join(getattr(effect, "unclosed", None) or ["效果"])
        say(f"【收尾错误】LedFx 的{what}没能确认关掉，而这个 LedFx 不是本桥接拉起的、不能替它关；"
            "停推流后它可能回退去开音箱麦克风，请到 http://127.0.0.1:8888 手动关掉 Divoom 的效果")
        ok = False
    if audio is not None:
        t = max(AUDIO_RESERVE, end - time.monotonic())
        if await step("停音频", audio.close(t), t + 1.0) is False:
            say("【收尾错误】音频推流 / audiotap 没停干净")
            ok = False
    if transport is not None:
        transport.close()
    if owned is not None and not ledfx_down and not await stop_ledfx(True, max(0.5, end - time.monotonic())):
        ok = False
    return ok


async def start_effect(stop, effect, grace_cap=3.0):
    """启动时开效果，但受停止控制：慢 REST 卡住 on() 时不能拖过面板 21 秒强杀、把 audiotap 留成孤儿。
    stop 先到就只再给 on() 一小段宽限（不超过 grace_cap，也不吃掉收尾里留给停音频的时间）让它自己
    退出 / 补关；还没回来就取消它，标记 touched，交给收尾去关效果（自有 LedFx 直接关掉）。"""
    task = asyncio.create_task(effect.on(), name="effect-on")
    waiter = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()
    if not task.done():
        effect.touched = True                     # 可能已经 POST 出去了：收尾一定要关
        start = stop.requested_at or time.monotonic()
        grace = max(0.1, min(grace_cap, start + CLEANUP_BUDGET - AUDIO_RESERVE - 4.0 - time.monotonic()))
        await asyncio.wait({task}, timeout=grace)
        if not task.done():
            say(f"收到停止时开效果还卡着（{grace:.1f} 秒宽限也没回来），不等了，直接收尾关效果")
            task.cancel()
            await asyncio.wait({task}, timeout=0.5)
            return False
    if task.cancelled():
        return False
    return task.result()                          # BridgeError 等照常往上抛


class _Stopped(Exception):
    """启动途中收到停止：后面的步骤一概不做，直接去收尾。"""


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
    owned = transport = audio = effect = display = strip_task = None

    def go_on():                                  # 每个阻塞步骤之后都看一眼：停了就别再往下（尤其别起 audiotap）
        if stop.is_set():
            raise _Stopped

    try:
        owned = await launch_ledfx()
        go_on()
        if owned is not None and owned.popen is not None:
            await wait_ledfx(stop, owned)
            go_on()
        saved = saved_effect()
        vid = await asyncio.to_thread(ensure_device)
        go_on()
        strip = await asyncio.to_thread(ensure_strip)
        go_on()
        ddp = DDP()
        try:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: ddp, local_addr=("127.0.0.1", DDP_PORT), family=socket.AF_INET)
        except OSError as e:
            raise BridgeError(f"DDP 端口 {DDP_PORT} 被占用（可能有别的桥接在跑）：{e}", EXIT_BUSY)
        go_on()
        effect = Effect(vid, a.effect, saved, stop=stop, strip=strip, external=owned is None)
        audio = AudioLink(stop, board, hooks, a.latency, a.wav, on_lost=effect.off, on_back=effect.on,
                          on_up=effect.mark_audio_up, on_down=effect.mark_audio_down,
                          ledfx_alive=owned.alive if owned is not None else None)
        audio.start()
        ok, _ = await race_stop(stop, audio.ready.wait())
        if not ok:
            raise _Stopped
        if audio.connected:
            await start_effect(stop, effect)
            go_on()
        else:                                     # 刚就绪就断了：重连成功后由 on_back 开
            say("音频推流刚连上就断了，等重连后再开效果")
        # 没有源灯条也要巡检：节拍图运行中缺默认参数靠它补
        strip_task = asyncio.create_task(effect.watch_strip(), name="strip")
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
    except _Stopped:
        pass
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
        if not await cleanup(display, effect, audio, transport, owned, strip_task,
                             started=stop.requested_at) and stop.code == 0:
            why("收尾出错（见上面的【收尾错误】）")
            stop.code = EXIT_ERROR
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
