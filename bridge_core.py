"""ledfx_bridge 的纯逻辑部分：DDP 收帧、压色、音频重采样、丢旧队列、停止信号。
不碰网络 / 蓝牙 / 子进程，方便离线单测（tests/test_bridge*.py）和 bridge_bench.py 对比。"""
import argparse
import asyncio
import collections
import threading

import numpy as np

SR_IN, SR_OUT, BLOCK = 16000, 30000, 500     # LedFx：MIC_RATE 30000，每块 1/60 秒
# --latency：(audiotap 每次读几个采样, 推流队列最多积几块)。balanced = 原来的 512 / 6
LATENCY = {"balanced": (512, 6), "low": (256, 3)}
MAX_COLORS = 255                             # 设备图像的调色板数量只占 1 字节：256 色会编码出错
FRAME_BYTES = 256 * 3


def colors_arg(text):
    """--colors：0 = 不主动压色（超过 255 色时仍压到 255，保证能编码），2~255 = 压到几色。"""
    try:
        n = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"不是整数：{text}") from None
    if n == 0 or 2 <= n <= MAX_COLORS:
        return n
    raise argparse.ArgumentTypeError(f"--colors 只能是 0 或 2~{MAX_COLORS}，收到 {n}")


def backoff(attempt, base=1.0, cap=15.0):
    """第 attempt 次（从 1 起）失败后等几秒：1, 2, 4, 8… 封顶 cap。"""
    exp = min(max(0, attempt - 1), 64)           # 先限指数：长期断连后 2**1024 会 OverflowError
    return min(cap, base * 2 ** exp)


# ---------------- 停止信号 ----------------
class StopFlag:
    """全局"该退出了"：事件循环里用 wait()/sleep()，线程里用 is_set()。只记第一个原因和退出码。"""

    def __init__(self):
        self.thread = threading.Event()
        self._ev = asyncio.Event()
        self.loop = None
        self.reason, self.code = None, 0

    def bind(self, loop):
        self.loop = loop

    def is_set(self):
        return self.thread.is_set()

    def request(self, reason=None, code=0, log=print):
        """只能在事件循环线程里调；别的线程用 request_threadsafe。"""
        if self.thread.is_set():
            if reason:
                log(f"（已在退出中，又收到：{reason}）")
            return
        self.reason, self.code = reason, code
        if reason:
            log(f"【退出原因】{reason}")
        self.thread.set()
        self._ev.set()

    def request_threadsafe(self, reason=None, code=0):
        try:
            self.loop.call_soon_threadsafe(self.request, reason, code)
        except RuntimeError:                      # 事件循环已经关了
            self.thread.set()

    async def wait(self):
        await self._ev.wait()

    async def sleep(self, secs):
        """可被打断的 sleep：返回 True = 期间收到停止。"""
        try:
            await asyncio.wait_for(self._ev.wait(), max(0.0, secs))
            return True
        except TimeoutError:
            return self.is_set()


async def race_stop(stop, aw, timeout=None):
    """跑 aw，stop 先到就取消它。返回 (True, 结果) / (False, None)；超时抛 TimeoutError。"""
    task = asyncio.ensure_future(aw)
    waiter = asyncio.ensure_future(stop.wait())
    try:
        done, _ = await asyncio.wait({task, waiter}, timeout=timeout,
                                     return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            return True, task.result()
        if not done:
            raise TimeoutError
        return False, None
    finally:
        waiter.cancel()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


# ---------------- 画面：DDP → 最新帧 ----------------
class DDP(asyncio.DatagramProtocol):
    """DDP：10 字节头（flags, seq, type, id, offset u32, len u16）+ RGB 数据；flags&1 = 推送。
    坏包（太短、越界、长度对不上）只写合法部分，缓冲区始终 768 字节。"""

    def __init__(self):
        self.buf = bytearray(FRAME_BYTES)
        self.frame = None                         # 最近一帧（bytes，768）
        self.count = 0                            # 收到几帧（推送标志）
        self.bad = 0
        self._new = None

    def datagram_received(self, data, addr):
        hdr = 14 if data[:1] and data[0] & 0x10 else 10   # 带时间码的头多 4 字节
        if len(data) < hdr:
            self.bad += 1
            return
        off = int.from_bytes(data[4:8], "big")
        n = int.from_bytes(data[8:10], "big")
        payload = data[hdr:hdr + n]
        end = min(FRAME_BYTES, off + len(payload))
        if off < end:
            self.buf[off:end] = payload[:end - off]
        elif n:
            self.bad += 1
        if data[0] & 0x01:
            self.frame = bytes(self.buf)
            self.count += 1
            if self._new is not None:
                self._new.set()

    async def wait_new(self, seen, timeout):
        """等到 count 超过 seen（有新帧）或超时；不轮询。"""
        if self._new is None:
            self._new = asyncio.Event()
        if self.count == seen:
            self._new.clear()
            try:
                await asyncio.wait_for(self._new.wait(), max(0.0, timeout))
            except TimeoutError:
                pass
        return self.count != seen


def to_pixels(raw):
    return [tuple(raw[i:i + 3]) for i in range(0, FRAME_BYTES, 3)]


def validate_frame(fr):
    """检查/规整成 256 个 (r, g, b) int 元组；不合法抛 ValueError（不当蓝牙错误处理）。"""
    try:
        out = [(int(r), int(g), int(b)) for r, g, b in fr]
    except (TypeError, ValueError) as e:
        raise ValueError(f"帧格式不对：{e}") from None
    if len(out) != 256:
        raise ValueError(f"帧要 256 个像素，收到 {len(out)}")
    if any(not (0 <= c <= 255) for px in out for c in px):
        raise ValueError("颜色分量超出 0~255")
    return out


def reduce_colors(fr, n):
    """压到 n 色（0 = 不主动压，但最多 255 色）。BLE 一帧按 138 字节分包、每包等确认：
    100 多色要 7 包（约 180 ms），16 色只要 4 包，帧率能高不少。黑色保持纯黑。"""
    limit = min(n or MAX_COLORS, MAX_COLORS)
    if len(set(fr)) <= limit:
        return fr
    from PIL import Image
    im = Image.new("RGB", (16, 16))
    im.putdata(fr)
    k = limit - 1 if (0, 0, 0) in fr else limit   # 给纯黑留一个位置
    q = im.quantize(colors=k, method=Image.Quantize.MEDIANCUT).convert("RGB")
    out = list(q.get_flattened_data() if hasattr(q, "get_flattened_data") else q.getdata())  # Pillow 12.1+ 弃用 getdata
    return [(0, 0, 0) if src == (0, 0, 0) or max(c) < 12 else c for src, c in zip(fr, out)]


class Quantizer:
    """压色 + 校验，同一帧（同一 key）只算一次。"""

    def __init__(self, colors):
        self.colors = colors
        self._key, self._out = object(), None
        self.runs = self.hits = 0

    def __call__(self, fr, key=None):
        key = tuple(fr) if key is None else key
        if key == self._key:
            self.hits += 1
            return self._out
        out = reduce_colors(validate_frame(fr), self.colors)
        if len(set(out)) > MAX_COLORS:            # 兜底：编码器调色板最多 255 色
            raise ValueError("压色后仍超过 255 色")
        self._key, self._out = key, out
        self.runs += 1
        return out


# ---------------- 声音 ----------------
class Resampler:
    """16 kHz → 30 kHz 线性插值，凑满 500 点（1/60 秒）就出一块。"""

    def __init__(self):
        self.step = SR_IN / SR_OUT
        self.buf = np.zeros(0, np.float32)
        self.pos = 0.0                            # 下一个输出点在输入里的位置

    def feed(self, samples):
        self.buf = np.concatenate([self.buf, np.asarray(samples, np.float32)])
        out = []
        while self.pos + self.step * BLOCK + 1 < self.buf.size:
            x = self.pos + self.step * np.arange(BLOCK)
            out.append(np.interp(x, np.arange(self.buf.size), self.buf).astype(np.float32))
            self.pos += self.step * BLOCK
        cut = int(self.pos)
        self.buf, self.pos = self.buf[cut:], self.pos - cut
        return out


def to_pcm16(blk):
    return (np.clip(blk, -1, 1) * 32767).astype("<i2").tobytes()


def rms_level(blk):
    """归一化音量 0~1（样本先限到 ±1，满幅方波 = 1）。"""
    x = np.clip(np.asarray(blk, np.float32), -1, 1)
    return float(min(1.0, np.sqrt(np.mean(x * x)))) if x.size else 0.0


class DropQueue:
    """有界队列，满了丢最旧的，保证 LedFx 听到的是"现在"。get() 只能在事件循环里用。"""

    def __init__(self, maxsize):
        self.items = collections.deque()
        self.maxsize = maxsize
        self.dropped = 0
        self._ev = None

    def put(self, item):
        if len(self.items) >= self.maxsize:
            self.items.popleft()
            self.dropped += 1
        self.items.append(item)
        if self._ev is not None:
            self._ev.set()

    def pop(self):
        return self.items.popleft() if self.items else None

    def __len__(self):
        return len(self.items)

    async def get(self, timeout):
        """取一块；timeout 秒内没有就抛 TimeoutError。"""
        if self._ev is None:
            self._ev = asyncio.Event()
        while not self.items:
            self._ev.clear()
            await asyncio.wait_for(self._ev.wait(), timeout)
        return self.items.popleft()
