"""把图片推到 Timebox Evo 的 16×16 屏上。

用法（在已授予蓝牙权限的终端或面板里运行；--preview 不连音箱，哪里都能跑）：
    .venv/bin/python -I push.py heart              # 内置图案：pet / oranges / heart / smile / rainbow / checker
    .venv/bin/python -I push.py 某张图片.png        # 任意图片，自动缩到 16×16
    .venv/bin/python -I push.py 图.png --fit contain --colors 32 --brightness 60
    .venv/bin/python -I push.py heart --preview    # 只生成放大预览 PNG，不连音箱
"""
import argparse
import asyncio
import concurrent.futures
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from PIL import Image

LOCAL_CONFIG = Path(__file__).with_name("divoom.local.json")  # 本机私有配置，不进 Git


def _load_address():
    """设备地址：优先环境变量 DIVOOM_ADDRESS，其次 divoom.local.json 的 address；都没有返回空串。"""
    addr = os.environ.get("DIVOOM_ADDRESS", "").strip()
    if addr:
        return addr
    try:
        addr = json.loads(LOCAL_CONFIG.read_text(encoding="utf-8")).get("address")
    except (OSError, ValueError, AttributeError):
        return ""
    return addr.strip() if isinstance(addr, str) else ""    # null / 数字等非字符串都当没配


ADDR = _load_address()  # Timebox-Evo-light 的 CoreBluetooth UUID（兼容旧代码；可能为空串）


def _scan(timeout):
    """扫附近 BLE 设备，返回 [(名字, 地址, 信号强度)]。在独立线程里跑自己的事件循环，调用方有没有循环都行。"""
    def run():
        from bleak import BleakScanner
        found = asyncio.run(BleakScanner.discover(timeout=timeout, return_adv=True))
        return [((adv.local_name or dev.name or ""), dev.address, adv.rssi) for dev, adv in found.values()]
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        return ex.submit(run).result()


def _save_address(addr):
    """记进 divoom.local.json（保留文件里其他字段），原子写。"""
    try:
        cur = json.loads(LOCAL_CONFIG.read_text(encoding="utf-8"))
        if not isinstance(cur, dict):
            cur = {}
    except (OSError, ValueError):
        cur = {}
    cur["address"] = addr
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=LOCAL_CONFIG.parent, prefix=f".{LOCAL_CONFIG.name}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(cur, fp, ensure_ascii=False, indent=2)
        os.replace(tmp, LOCAL_CONFIG)
        tmp = None
        return True
    except OSError:
        return False
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def discover_address(timeout=8.0, scan=None):
    """找附近名字里同时有 timebox 和 light 的设备（Timebox-Evo-light），取信号最强的；找不到返回空串。"""
    print(f"还没记过音箱地址，正在找附近的 Timebox-Evo-light（约 {timeout:.0f} 秒）…", flush=True)
    try:
        found = (scan or _scan)(timeout)
    except Exception as e:                       # 蓝牙没开 / 没授权 / 后端异常
        print(f"找音箱失败：{type(e).__name__}: {e}", flush=True)
        return ""
    hits = sorted((d for d in found if "timebox" in d[0].lower() and "light" in d[0].lower()),
                  key=lambda d: d[2] if isinstance(d[2], (int, float)) else -999, reverse=True)
    if not hits:
        return ""
    name, addr, _ = hits[0]
    if len(hits) > 1:
        print(f"附近有 {len(hits)} 台 Timebox，先连信号最强的一台", flush=True)
    saved = _save_address(addr)
    print(f"找到 {name}{'，已记下地址，下次不用再找' if saved else '（地址没能存下，下次还会再找）'}", flush=True)
    return addr


def require_address():
    """真机连接前调用：没配地址就直接报错，避免空地址被库当成"自动连附近设备"。
    面板启动时带 DIVOOM_DISCOVER=1：没配地址就先自动找一次，找到记进 divoom.local.json。"""
    global ADDR
    if not ADDR and os.environ.get("DIVOOM_DISCOVER", "").strip() == "1":
        ADDR = discover_address()
    if not ADDR:
        raise SystemExit("没找到音箱：请打开 Timebox Evo、放在 Mac 附近，确认已允许本应用使用蓝牙后再试；"
                         "也可以设置环境变量 DIVOOM_ADDRESS，"
                         "或在 divoom.local.json 写 {\"address\": \"...\"}")
    return ADDR
N = 16

# ---------- 包序号防溢出（import 本文件就生效，dance.py / ledfx_bridge.py 都用） ----------
# divoom-protocol 的包序号是 16 位：握手后从 0x0101 往上数，数到 0xFFFF 再 +1 就回到 0x0000。
# 高字节 0 = "还没握手"，设备当场踢掉 BLE 连接。每帧 3 个包，约 21760 帧就到头：
# LedFx 快速推屏（约 12 帧/秒）正好每 30 分钟断一次，bridge.log 里两次断线间隔都是 21762 帧。
# 这里改成数到 0xFFFF 后跳回 0x0100（高字节始终不为 0）。设备认不认这一跳没在真机上确认过，
# 桥接会在跳之后自检；不认就记到 SEQ_STATE，以后改成快到头时主动重连。
SEQ_STATE = Path(__file__).with_name("seq_wrap.json")
SEQ_WRAP_TO = 0x0100
SEQ_NEAR_END = 0xFF00                           # 不让跳时，序号过了这里就该主动重连


def seq_wrap_mode():
    """'try' 没验证过 / 'ok' 设备认 / 'bad' 设备不认（改为主动重连）。"""
    try:
        return json.loads(SEQ_STATE.read_text(encoding="utf-8")).get("wrap", "try")
    except (OSError, ValueError):
        return "try"


def set_seq_wrap_mode(mode, why=""):
    """同目录唯一临时文件 + os.replace 原子写：写一半断电 / 被杀也不会留下半截 JSON；失败删临时文件。"""
    text = json.dumps({"wrap": mode, "why": why, "time": time.strftime("%Y-%m-%d %H:%M:%S")},
                      ensure_ascii=False, indent=2)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=SEQ_STATE.parent, prefix=f".{SEQ_STATE.name}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(text)
        os.replace(tmp, SEQ_STATE)
        tmp = None
    except OSError:
        pass
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _install_seq_guard():
    try:
        from divoom_protocol.session import DivoomSession
    except ImportError:                           # 只做 --preview 时不需要库
        return
    if getattr(DivoomSession, "_seq_guard", False):
        return
    allow = seq_wrap_mode() != "bad"

    def next_seq(self):
        cur = self.seq
        nxt = (cur + 1) & 0xFFFF
        if nxt < SEQ_WRAP_TO and self._authenticated and allow:
            nxt = SEQ_WRAP_TO
            self.wrapped_at = time.monotonic()    # 桥接据此在跳之后自检
            self.wraps = getattr(self, "wraps", 0) + 1
        self.seq = nxt
        return cur

    DivoomSession.next_seq = next_seq
    DivoomSession._seq_guard = True


_install_seq_guard()


async def push_frame(client, fr, fast=True):
    """推一帧，所有推图都走这里，等最后一个分包确认才返回。
    fast：前面的分包不等确认，只有最后一包等——同一特征的写入按顺序发出，最后一包确认了
    说明前面都发完了，队列不会越积越多，每帧比每包都等快不少。fast=False 每包都等确认。
    分包没有独立序号：写失败时设备可能已经收到了这一包，重发会把帧缓冲拼坏。库里的 static_image()
    会对 BleakError 重发单个分包，所以这里自己切分、直接写，不重发，失败直接往上抛，
    由调用方丢掉这半帧、按断线重连 / 下一帧恢复。"""
    ble = getattr(client, "_ble", None)
    if ble is None or not hasattr(client, "session"):
        if fast:
            raise RuntimeError("not connected")  # 和库一致：没连上按蓝牙断线处理
        await client.static_image(fr)          # 只有不带 _ble 的极简替身会走到这里
        return
    from divoom_protocol import commands
    from divoom_protocol.client import CHUNK_SIZE, WRITE_CHAR_UUID
    pkts = commands.static_image(client.session, list(fr))
    chunks = [p[i:i + CHUNK_SIZE] for p in pkts for i in range(0, len(p), CHUNK_SIZE)]
    for i, ch in enumerate(chunks):
        await ble.write_gatt_char(WRITE_CHAR_UUID, ch, response=(not fast or i == len(chunks) - 1))

# ---------- 内置图案 ----------
_HEART = [
    "................",
    "................",
    "..RRR.....RRR...",
    ".RRRRR...RRRRR..",
    "RRRWRRR.RRRRRRR.",
    "RRWRRRRRRRRRRRR.",
    "RRRRRRRRRRRRRRR.",
    "RRRRRRRRRRRRRRR.",
    ".RRRRRRRRRRRRR..",
    "..RRRRRRRRRRR...",
    "...RRRRRRRRR....",
    "....RRRRRRR.....",
    ".....RRRRR......",
    "......RRR.......",
    ".......R........",
    "................",
]
_SMILE = [
    "................",
    ".....YYYYYY.....",
    "...YYYYYYYYYY...",
    "..YYYYYYYYYYYY..",
    ".YYYYYYYYYYYYYY.",
    ".YYYKKYYYYKKYYY.",
    "YYYYKKYYYYKKYYYY",
    "YYYYYYYYYYYYYYYY",
    "YYYYYYYYYYYYYYYY",
    "YYKYYYYYYYYYYKYY",
    ".YYKYYYYYYYYKYY.",
    ".YYYKKYYYYKKYYY.",
    "..YYYYKKKKYYYY..",
    "...YYYYYYYYYY...",
    ".....YYYYYY.....",
    "................",
]
# 原创的 Claude 橙色小宠物（自绘 16×16 像素，用 Claude 品牌橙）
_PET = [
    "................",
    "................",
    "................",
    "..OOOOOOOOOOOO..",
    "..OOOOOOOOOOOO..",
    "..OOOBOOOOBOOO..",
    "OOOOOBOOOOBOOOOO",
    "OOOOOOOOOOOOOOOO",
    "..OOOOOOOOOOOO..",
    "..OOOOOOOOOOOO..",
    "...O.O....O.O...",
    "...O.O....O.O...",
    "...O.O....O.O...",
    "................",
    "................",
    "................",
]
_PALETTE = {".": (0, 0, 0), "R": (230, 20, 40), "W": (255, 255, 255),
            "Y": (255, 200, 0), "K": (60, 30, 0),
            "O": (255, 105, 0), "B": (0, 0, 0)}


def _from_ascii(rows):
    return [_PALETTE[ch] for row in rows for ch in row]


def _rainbow():
    cols = [(255, 0, 0), (255, 127, 0), (255, 255, 0), (0, 255, 0),
            (0, 200, 255), (0, 0, 255), (139, 0, 255), (255, 0, 180)]
    return [cols[y // 2] for y in range(N) for _x in range(N)]


def _oranges():
    # 4 条竖向色带对比橙色：1=(255,60,0) 2=(255,90,0) 3=(255,120,0) 4=(217,119,87) 原品牌色
    cols = [(255, 60, 0), (255, 90, 0), (255, 120, 0), (217, 119, 87)]
    return [cols[x // 4] for _y in range(N) for x in range(N)]


def _checker():
    return [(255, 255, 255) if (x // 2 + y // 2) % 2 else (0, 0, 0)
            for y in range(N) for x in range(N)]


BUILTIN = {"pet": lambda: _from_ascii(_PET), "heart": lambda: _from_ascii(_HEART), "smile": lambda: _from_ascii(_SMILE),
           "rainbow": _rainbow, "oranges": _oranges, "checker": _checker}


# ---------- 图片转 16×16 ----------
def image_to_pixels(path: Path, fit: str, colors: int):
    with Image.open(path) as src:
        src.seek(0)  # GIF 取第一帧
        im = src.convert("RGBA")
    bg = Image.new("RGBA", im.size, (0, 0, 0, 255))  # 透明部分垫黑
    im = Image.alpha_composite(bg, im).convert("RGB")

    w, h = im.size
    if fit == "crop":  # 居中裁成正方形，填满屏幕
        s = min(w, h)
        im = im.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s))
    elif fit == "contain":  # 完整保留，四周补黑边
        s = max(w, h)
        canvas = Image.new("RGB", (s, s), (0, 0, 0))
        canvas.paste(im, ((s - w) // 2, (s - h) // 2))
        im = canvas
    # 原图本身就很小（像素画）用最近邻保持锐利，否则用高质量缩小
    resample = Image.NEAREST if max(im.size) <= 64 else Image.LANCZOS
    im = im.resize((N, N), resample)
    # 设备调色板计数只有 1 个字节，量化到有限颜色数，同时让数据包更小
    im = im.quantize(colors=max(2, min(colors, 128)), method=Image.MEDIANCUT,
                     dither=Image.Dither.NONE).convert("RGB")
    return _pixels(im)


def _pixels(im):
    """逐像素 RGB 列表。Pillow 12.1+ 用 get_flattened_data（getdata 已弃用），旧版退回 getdata。"""
    flat = getattr(im, "get_flattened_data", None)
    return list(flat() if flat else im.getdata())


def save_preview(pixels, out: Path, scale=20):
    im = Image.new("RGB", (N, N))
    im.putdata(pixels)
    im.resize((N * scale, N * scale), Image.NEAREST).save(out)


async def push(pixels, brightness, timeout=15.0):
    """单次推图：每个分包都等设备确认、不重发分包（不再盲等 0.5 秒），整张图 timeout 秒内推不完抛 TimeoutError。"""
    from divoom_protocol import DivoomClient
    async with DivoomClient() as c:
        await c.connect(require_address())
        await c.init_session()
        c._use_write_with_response = True
        if brightness is not None:
            await c.set_brightness(brightness)
        await asyncio.wait_for(push_frame(c, pixels, fast=False), timeout)
    print("已推送到屏幕")


def main():
    ap = argparse.ArgumentParser(description="推 16×16 图到 Timebox Evo")
    ap.add_argument("src", help="图片路径，或内置图案名：" + " / ".join(BUILTIN))
    ap.add_argument("--fit", choices=["crop", "contain", "stretch"], default="crop",
                    help="非正方形图片的处理：crop 居中裁剪（默认）/ contain 补黑边 / stretch 拉伸")
    ap.add_argument("--colors", type=int, default=64, help="最多颜色数，默认 64")
    ap.add_argument("--brightness", type=int, help="顺便设置亮度 0-100")
    ap.add_argument("--preview", action="store_true", help="只生成放大预览 PNG，不连接音箱")
    a = ap.parse_args()

    if a.src in BUILTIN:
        pixels = BUILTIN[a.src]()
    else:
        p = Path(a.src).expanduser()
        if not p.is_file():
            sys.exit(f"找不到图片：{p}（内置图案有：{', '.join(BUILTIN)}）")
        pixels = image_to_pixels(p, a.fit, a.colors)

    assert len(pixels) == 256
    print(f"16×16，共 {len(set(pixels))} 种颜色")
    if a.preview:
        out = Path(__file__).with_name("preview.png")
        save_preview(pixels, out)
        print(f"预览已保存：{out}")
        return
    asyncio.run(push(pixels, a.brightness))


if __name__ == "__main__":
    main()
