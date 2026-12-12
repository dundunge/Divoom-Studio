"""LedFx → Divoom Timebox Evo 桥接：声音律动交给开源的 LedFx，我们只负责"喂声音、推画面"。

    声音：audiotap（系统声音 16 kHz）→ 重采样到 30 kHz、每 1/60 秒一块 → LedFx 网页音频推流（websocket）
    画面：LedFx 把 16×16 画面用 DDP 发到本机 UDP 4048 → 取最新一帧 → BLE 推到屏（约 5 fps）

运行（必须用 .venv-ledfx，需在面板里或终端里运行才有蓝牙权限）：
    .venv-ledfx/bin/python -I ledfx_bridge.py                 # 自动拉起 LedFx，连屏
    .venv-ledfx/bin/python -I ledfx_bridge.py --no-ble --seconds 20   # 不连屏，存 ledfx_preview.gif 自查
    .venv-ledfx/bin/python -I ledfx_bridge.py --effect equalizer2d   # 换效果（LedFx 效果 id）

换效果、调参数：浏览器打开 http://127.0.0.1:8888 （LedFx 自己的界面），设备叫 Divoom。
control.json 里的 brightness / pause 也认（每秒热读）。
LedFx 是 GPL-3.0 的独立程序，这里只运行它并通过网络协议对接，不改不抄它的代码。
"""
import argparse
import asyncio
import base64
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from push import (ADDR, SEQ_NEAR_END, push_frame, seq_wrap_mode,  # noqa: E402
                  set_seq_wrap_mode)

API = "http://127.0.0.1:8888/api"
WS = "ws://127.0.0.1:8888/api/websocket"
DDP_PORT = 4048
CLIENT = "divoom-audiotap"
SR_IN, SR_OUT, BLOCK = 16000, 30000, 500     # LedFx：MIC_RATE 30000，每块 1/60 秒
DEFAULT_EFFECT = "equalizer2d"
CONTROL = os.path.join(HERE, "control.json")
LAST_EFFECT = os.path.join(HERE, "ledfx_config", "divoom_last_effect.json")
BRIDGE_LOG = os.path.join(HERE, "ledfx_config", "bridge.log")   # 面板窗口里的日志也写一份到这里


class Tee:
    """stdout/stderr 同时写到 bridge.log（带时间），断了之后能事后查原因。"""

    def __init__(self, stream, fp):
        self.stream, self.fp, self.bol = stream, fp, True

    def write(self, text):
        self.stream.write(text)
        for part in text.splitlines(keepends=True):
            if self.bol:
                self.fp.write(time.strftime("%H:%M:%S "))
            self.fp.write(part)
            self.bol = part.endswith("\n")
        self.fp.flush()
        return len(text)

    def flush(self):
        self.stream.flush()


def why(msg):
    print(f"【退出原因】{msg}", flush=True)


# ---------------- LedFx REST ----------------
def api(method, path, body=None):
    req = urllib.request.Request(API + path, method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read() or b"{}")


def ledfx_up():
    try:
        api("GET", "/info")
        return True
    except OSError:
        return False


def start_ledfx():
    """LedFx 没在跑就拉起来（只监听本机），返回子进程或 None。"""
    if ledfx_up():
        return None
    exe = os.path.join(HERE, ".venv-ledfx", "bin", "ledfx")
    log = open(os.path.join(HERE, "ledfx_config", "ledfx.log"), "a")
    # --clear-effects：启动时先不开效果。否则 LedFx 会先打开默认音频输入
    # （本机默认是音箱 Timebox-Evo-audio 的麦克风，会卡住，还可能把蓝牙音箱切到通话模式）
    p = subprocess.Popen([exe, "-c", os.path.join(HERE, "ledfx_config"), "--offline",
                          "--no-tray", "--clear-effects", "--host", "127.0.0.1", "-p", "8888"],
                         stdout=log, stderr=subprocess.STDOUT)
    print("正在启动 LedFx…", flush=True)
    for _ in range(120):
        if ledfx_up():
            return p
        if p.poll() is not None:
            sys.exit("LedFx 启动失败，看 ledfx_config/ledfx.log")
        time.sleep(0.5)
    sys.exit("LedFx 60 秒没起来，看 ledfx_config/ledfx.log")


def saved_effect():
    """上次在 LedFx 界面里选的效果（--clear-effects 会关掉它，配置还在）。"""
    try:
        with open(os.path.join(HERE, "ledfx_config", "config.json"), encoding="utf-8") as fp:
            cfg = json.load(fp)
        v = next(v for v in cfg.get("virtuals", []) if v["id"] == "divoom")
        eff = v.get("effect") or v.get("last_effect") or {}
        if isinstance(eff, dict) and eff.get("type"):
            return eff["type"], eff.get("config", {})
        if isinstance(eff, str):
            return eff, v.get("effects", {}).get(eff, {}).get("config", {})
        last = json.load(open(LAST_EFFECT, encoding="utf-8")).get("type")   # 上次退出前关掉的效果
        if last:
            return last, v.get("effects", {}).get(last, {}).get("config", {})
    except (OSError, ValueError, StopIteration, KeyError):
        pass
    return None, {}


def set_effect(vid, effect, saved):
    typ, conf = (effect, {}) if effect else saved
    api("POST", f"/virtuals/{vid}/effects", {"type": typ or DEFAULT_EFFECT, "config": conf})


def stop_effect(vid):
    """退出时必须先关效果、再断声音推流：效果开着时推流一断，LedFx 会自动回退到默认输入
    = 音箱 Timebox-Evo-audio 的麦克风，蓝牙音箱被切到通话模式，声音突然变响变刺。
    关之前把效果类型记下来，下次启动照样用它。"""
    try:
        typ = api("GET", f"/virtuals/{vid}")[vid].get("effect", {}).get("type")
        if typ:
            with open(LAST_EFFECT, "w", encoding="utf-8") as fp:
                json.dump({"type": typ}, fp)
        api("DELETE", f"/virtuals/{vid}/effects")
    except (OSError, ValueError, KeyError) as e:
        print(f"关 LedFx 效果失败：{e}", flush=True)


def ensure_device():
    """确保有一个叫 Divoom 的 16×16 DDP 设备（发到本机），返回它的 virtual id。不开效果。"""
    devs = api("GET", "/devices")["devices"]
    if "divoom" not in devs:
        api("POST", "/devices", {"type": "ddp", "config": {
            "name": "Divoom", "ip_address": "127.0.0.1", "pixel_count": 256,
            "port": DDP_PORT, "refresh_rate": 30}})
        print("已在 LedFx 里新建设备 Divoom（16×16）", flush=True)
    vid = "divoom"
    v = api("GET", f"/virtuals/{vid}")[vid]
    if v["config"].get("rows") != 16:
        api("POST", "/virtuals", {"id": vid, "config": {**v["config"], "rows": 16}})
    return vid


def select_audio():
    """把 LedFx 的音频输入切到我们的网页推流。"""
    devs = api("GET", "/audio/devices")["devices"]
    idx = next((int(k) for k, n in devs.items() if CLIENT in n), None)
    if idx is None:
        return False
    api("PUT", "/audio/devices", {"audio_device": idx})
    return True


# ---------------- 声音：audiotap → websocket ----------------
class WavTap:
    """自测用：按实时速度读 16 kHz 单声道 float32 原始文件，假装是 audiotap。"""

    def __init__(self, path):
        self.data = np.fromfile(path, "<f4").tobytes()
        self.pos, self.t0 = 0, time.monotonic()

    def read(self, n):
        due = self.t0 + (self.pos + n) / 4 / SR_IN
        time.sleep(max(0.0, due - time.monotonic()))
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def terminate(self):
        pass


def _audiotap():
    proc = subprocess.Popen([os.path.join(HERE, "audiotap", "audiotap")],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def errs():                                  # audiotap 的报错（如"抓取停止：…"）也进日志
        for line in proc.stderr:
            print("audiotap：" + line.decode("utf-8", "replace").rstrip(), flush=True)
    threading.Thread(target=errs, daemon=True).start()
    return proc


def resample_stream(wav=None, stop=None):
    """读 audiotap，产出 500 点（30 kHz、1/60 秒）的 float32 块。
    audiotap 被系统中断（如录屏被叫停、显示器休眠）就自己重启它，屏幕和 LedFx 不用跟着重来；
    连续 3 次没撑过 10 秒（多半是没权限）才放弃。"""
    step = SR_IN / SR_OUT
    quick = 0
    while True:
        if wav:
            proc = WavTap(wav)
            proc.stdout = proc
        else:
            proc = _audiotap()
        started = time.monotonic()
        buf = np.zeros(0, np.float32)
        pos = 0.0                                # 下一个输出点在输入里的位置
        try:
            while True:
                raw = proc.stdout.read(512 * 4)
                if not raw or len(raw) < 2048:
                    break
                buf = np.concatenate([buf, np.frombuffer(raw, "<f4")])
                while pos + step * BLOCK + 1 < buf.size:
                    x = pos + step * np.arange(BLOCK)
                    yield np.interp(x, np.arange(buf.size), buf).astype(np.float32)
                    pos += step * BLOCK
                cut = int(pos)
                buf, pos = buf[cut:], pos - cut
        finally:
            proc.terminate()
        if wav:
            return
        try:
            code = proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            code = "仍在运行"
        if stop is not None and stop.is_set():
            return
        quick = quick + 1 if time.monotonic() - started < 10 else 1
        if quick >= 3:
            why(f"audiotap 连续 {quick} 次很快就停了（退出码 {code}；1 多半是没有录屏权限，"
                f"2 = 系统中断了录屏/录音）")
            return
        print(f"audiotap 停了（退出码 {code}），1 秒后自动重启，屏幕不断", flush=True)
        time.sleep(1)


async def audio_task(stop, ready, wav=None):
    import aiohttp
    q = asyncio.Queue(maxsize=6)                 # 最多积 0.1 秒
    loop = asyncio.get_running_loop()

    def push(p):                                 # 满了丢最旧的，保证 LedFx 听到的是"现在"
        if q.full():
            q.get_nowait()
        q.put_nowait(p)

    def reader():
        for blk in resample_stream(wav, stop):
            if stop.is_set():
                break
            pcm = (np.clip(blk, -1, 1) * 32767).astype("<i2").tobytes()
            loop.call_soon_threadsafe(push, pcm)
        stop.set()

    threading.Thread(target=reader, daemon=True).start()
    async with aiohttp.ClientSession() as s, s.ws_connect(WS, max_msg_size=0) as ws:
        mid = 1
        await ws.send_json({"id": mid, "type": "audio_stream_start", "client": CLIENT})
        for _ in range(20):
            await asyncio.sleep(0.25)
            if select_audio():
                print("声音已接到 LedFx", flush=True)
                ready.set()
                break
        else:
            print("没能把 LedFx 音频输入切到推流，不开效果（免得它去开音箱麦克风）", flush=True)
            stop.set()

        async def drain():                        # 服务器推来的消息读掉就行
            async for _ in ws:
                pass
        dr = asyncio.create_task(drain())
        while not stop.is_set():
            pcm = await q.get()
            mid += 1
            await ws.send_json({"id": mid, "type": "audio_stream_data_v2", "client": CLIENT,
                                "data": base64.b64encode(pcm).decode()})
        await ws.send_json({"id": mid + 1, "type": "audio_stream_stop", "client": CLIENT})
        dr.cancel()


# ---------------- 画面：DDP → 最新帧 ----------------
class DDP(asyncio.DatagramProtocol):
    """DDP：10 字节头（flags, seq, type, id, offset u32, len u16）+ RGB 数据；flags&1 = 推送。"""

    def __init__(self):
        self.buf = bytearray(256 * 3)
        self.frame = None
        self.count = 0

    def datagram_received(self, data, addr):
        if len(data) < 10:
            return
        off = int.from_bytes(data[4:8], "big")
        n = int.from_bytes(data[8:10], "big")
        hdr = 14 if data[0] & 0x10 else 10       # 带时间码的头多 4 字节
        self.buf[off:off + n] = data[hdr:hdr + n][: max(0, 768 - off)]
        if data[0] & 0x01:
            px = self.buf
            self.frame = [(px[i], px[i + 1], px[i + 2]) for i in range(0, 768, 3)]
            self.count += 1


def reduce_colors(fr, n):
    """压到 n 色。BLE 一帧按 138 字节分包、每包等确认：100 多色要 7 包（约 180 ms），
    16 色只要 4 包，帧率能高不少。黑色保持纯黑。"""
    if not n or len(set(fr)) <= n:
        return fr
    from PIL import Image
    im = Image.new("RGB", (16, 16))
    im.putdata(fr)
    k = n - 1 if (0, 0, 0) in fr else n          # 给纯黑留一个位置
    out = list(im.quantize(colors=k, method=Image.Quantize.MEDIANCUT).convert("RGB").getdata())
    return [(0, 0, 0) if src == (0, 0, 0) or max(c) < 12 else c for src, c in zip(fr, out)]


def read_control(last):
    try:
        m = os.path.getmtime(CONTROL)
        if m == last:
            return None, last
        with open(CONTROL, encoding="utf-8") as fp:
            return json.load(fp), m
    except (OSError, ValueError):
        return None, last


async def connect_screen():
    from divoom_protocol import DivoomClient
    client = DivoomClient()
    await client.__aenter__()
    try:
        await client.connect(ADDR)
        await client.init_session()
    except BaseException:
        await close_screen(client)
        raise
    client._use_write_with_response = True        # 等确认再发下一帧，不丢帧
    return client


async def close_screen(client):
    try:
        await client.__aexit__(None, None, None)
    except Exception:                              # 已经断了，关不干净也无所谓
        pass


async def reconnect_screen(stop):
    """屏幕 BLE 断了（BleakError: disconnected）就一直重连，直到连上或要退出。"""
    n = 0
    while not stop.is_set():
        n += 1
        try:
            client = await connect_screen()
            print(f"屏幕重新连上了（第 {n} 次尝试）", flush=True)
            return client
        except Exception as e:
            if n == 1 or n % 5 == 0:
                print(f"重连屏幕失败（第 {n} 次）：{type(e).__name__}: {e}，3 秒后再试", flush=True)
            await asyncio.sleep(3)
    return None


def wrap_verdict(client, w, now):
    """包序号跳回 0x0100 后 5 秒：看设备还回不回包（notify）。跳之前回、跳之后不回 =
    设备不认这一跳、在默默丢画面。返回 'ok' / 'bad' / None（之前就没回包，判断不了）。"""
    nb = list(client._notify_buffer)
    before = sum(1 for t, _ in nb if w - 5 <= t < w)
    after = sum(1 for t, _ in nb if t >= w)
    if after:
        return "ok"
    return "bad" if before else None


async def display_task(ddp, stop, ble, seconds, preview, colors=16, fast=True):
    t0 = time.monotonic()
    frames = []
    client = None
    drops = []                                    # 最近意外断线的时间
    if ble:
        print("正在连接屏幕…", flush=True)
        client = await connect_screen()
        print("屏幕已连接，放点音乐吧（Ctrl+C 退出）", flush=True)
    ctl_m, next_ctl, paused, pushed, last_log = None, 0.0, False, 0, t0
    push_s, push_n, last_sent = 0.0, 0, None
    wrap_seen = None                              # 已自检过的那次跳号时间

    async def redo(reason):
        """断开重连，返回新 client（要退出时 None）。"""
        nonlocal client, last_sent, ctl_m
        t = time.monotonic()
        await close_screen(client)
        client = await reconnect_screen(stop)
        if client:
            print(f"（{reason}：屏幕停了 {time.monotonic() - t:.1f} 秒）", flush=True)
        last_sent, ctl_m = None, None             # 重推画面，重新应用亮度
        return client

    try:
        while not stop.is_set():
            now = time.monotonic()
            if seconds and now - t0 > seconds:
                break
            if now - last_log > 5:
                last_log = now
                avg = f"，每帧 {push_s / push_n * 1000:.0f} ms" if push_n else ""
                print(f"[{now - t0:5.0f}s] LedFx 来帧 {ddp.count}，推屏 {pushed}{avg}", flush=True)
                push_s, push_n = 0.0, 0
            try:
                if client:
                    s = client.session
                    w = getattr(s, "wrapped_at", None)
                    if w and w != wrap_seen and now - w > 5:
                        wrap_seen = w
                        v = wrap_verdict(client, w, now)
                        if v == "bad":
                            set_seq_wrap_mode("bad", "跳号后设备不再回包")
                            print("包序号跳回后设备不回包了，以后改成快到头时主动重连；现在重连一次",
                                  flush=True)
                            if await redo("跳号不被接受") is None:
                                break
                            continue
                        if v == "ok" and seq_wrap_mode() != "ok":
                            set_seq_wrap_mode("ok", "跳号后设备照常回包")
                        print(f"包序号已跳回 0x0100（第 {s.wraps} 次），设备"
                              + {"ok": "照常回包，没断", None: "之前就不回包，没法自检，没断就算过"}[v],
                              flush=True)
                    elif not w and s.seq > SEQ_NEAR_END and seq_wrap_mode() == "bad":
                        print("包序号快用完了，主动重连一次（约 30 分钟一次）", flush=True)
                        if await redo("主动重连") is None:
                            break
                        continue
                if now >= next_ctl:
                    next_ctl = now + 1.0
                    ctl, ctl_m = read_control(ctl_m)
                    if ctl and client:
                        if ctl.get("brightness") is not None:
                            await client.set_brightness(int(ctl["brightness"]))
                        paused = bool(ctl.get("pause"))
                        if paused:
                            await client.static_image([(0, 0, 0)] * 256)
                            last_sent = None
                if paused or ddp.frame is None:
                    await asyncio.sleep(0.1)
                    continue
                fr = reduce_colors(ddp.frame, colors)
                if fr == last_sent:               # 画面没变（如静音时全黑）就不占蓝牙
                    await asyncio.sleep(0.02)
                    continue
                t1 = time.monotonic()
                if client:
                    await push_frame(client, fr, fast)  # 等最后一包确认，自然限速
                else:
                    frames.append(fr)
                    await asyncio.sleep(0.12)
            except Exception as e:                # 多半是 BleakError: disconnected
                if not client:
                    raise
                print(f"屏幕连接断了：{type(e).__name__}: {e}，正在重连…", flush=True)
                now = time.monotonic()
                w = getattr(client.session, "wrapped_at", None)
                if w and now - w < 15 and seq_wrap_mode() != "ok":
                    set_seq_wrap_mode("bad", f"跳号后 {now - w:.0f} 秒断线")
                    print("刚跳过包序号就断了：设备不认，以后改成快到头时主动重连", flush=True)
                else:
                    drops = [t for t in drops if now - t < 600] + [now]
                    if fast and len(drops) >= 2:
                        fast = False
                        print("10 分钟内断了 2 次，换回每包都等确认的稳妥写法（慢一些）", flush=True)
                if await redo("意外断线") is None:
                    break
                continue
            push_s += time.monotonic() - t1
            push_n += 1
            last_sent = fr
            pushed += 1
    finally:
        stop.set()
        if client:
            await close_screen(client)
    if preview:
        _save_preview(frames)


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
        print(f"预览 {len(imgs)} 帧：{out}", flush=True)


async def main(a):
    saved = saved_effect()
    vid = ensure_device()
    loop = asyncio.get_running_loop()
    ddp = DDP()
    await loop.create_datagram_endpoint(lambda: ddp, local_addr=("127.0.0.1", DDP_PORT),
                                        family=socket.AF_INET)
    stop, ready = threading.Event(), asyncio.Event()
    at = asyncio.create_task(audio_task(stop, ready, a.wav))
    await asyncio.wait([asyncio.create_task(ready.wait()), at], return_when=asyncio.FIRST_COMPLETED)
    if not ready.is_set():
        return
    set_effect(vid, a.effect, saved)
    print(f"LedFx 效果：{api('GET', f'/virtuals/{vid}')[vid]['effect'].get('type')}"
          f"（换效果：浏览器开 http://127.0.0.1:8888）", flush=True)
    try:
        await display_task(ddp, stop, not a.no_ble, a.seconds, a.no_ble, a.colors, not a.safe)
    finally:
        stop_effect(vid)                          # 先关效果，再断推流（见 stop_effect）
        stop.set()
        await asyncio.wait([at], timeout=2)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="LedFx 声音律动 → Divoom 16×16")
    ap.add_argument("--no-ble", action="store_true", help="不连屏，录预览 ledfx_preview.gif")
    ap.add_argument("--seconds", type=float, default=0, help="跑多少秒后退出（0 = 一直跑）")
    ap.add_argument("--effect", default=None, help="LedFx 效果 id，如 equalizer2d / noise2d / soap2d")
    ap.add_argument("--colors", type=int, default=16,
                    help="推屏前压到几种颜色（越少越快；0 = 不压）")
    ap.add_argument("--safe", action="store_true",
                    help="每个分包都等确认（老办法，约 180 ms/帧）；快速模式花屏时用")
    ap.add_argument("--wav", default=None, help="自测：用 16 kHz float32 原始音频文件代替系统声音")
    a = ap.parse_args()
    _logf = open(BRIDGE_LOG, "a", encoding="utf-8")
    sys.stdout, sys.stderr = Tee(sys.stdout, _logf), Tee(sys.stderr, _logf)
    print(f"====== 桥接启动 {time.strftime('%Y-%m-%d %H:%M:%S')} ======", flush=True)
    import signal

    def _term(*_):                               # 面板退出时会发 SIGTERM：按 Ctrl+C 收尾，顺手关掉 LedFx
        _term.fired = True
        why("收到 SIGTERM（面板退出）")
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _term)
    lp = start_ledfx()
    try:
        asyncio.run(main(a))
    except KeyboardInterrupt:
        if not getattr(_term, "fired", False):
            why("收到停止（面板点了停止 / Ctrl+C）")
    except Exception as e:
        why(f"出错：{type(e).__name__}: {e}")
        raise
    finally:
        if lp:
            lp.terminate()
